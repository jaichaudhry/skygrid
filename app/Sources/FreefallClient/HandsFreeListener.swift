import AVFoundation
import Foundation
import Speech

/// Live mode with Claude: the mic stays open and Apple's speech recognizes on this Mac as you
/// talk. When you pause, the sentence so far is handed on (`onSentence`), and recognition
/// starts again for the next one. Your voice never leaves the Mac: only that text goes on, to
/// the Conductor, where Claude decides whether it was said to the assistant.
/// Used from the main thread (its timer and recognition answers run there).
public final class HandsFreeListener: @unchecked Sendable {
    /// A pause this long ends a sentence.
    public static let pause: TimeInterval = 1.2

    public var onSentence: ((String) -> Void)?
    public var onPartial: ((String) -> Void)?

    private let locale: Locale
    private var recognizer: SFSpeechRecognizer?
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var task: SFSpeechRecognitionTask?
    private var generation = 0
    private var text = ""
    private var lastChange = Date()
    private var timer: Timer?
    private let lock = NSLock()

    public init(locale: Locale) {
        self.locale = locale
    }

    /// Whether a sentence heard so far is over: words heard, then quiet for `pause`.
    public static func sentenceOver(text: String, lastChange: Date, now: Date, pause: TimeInterval = pause) -> Bool {
        !text.trimmingCharacters(in: .whitespaces).isEmpty && now.timeIntervalSince(lastChange) >= pause
    }

    /// False when this Mac cannot recognize the language on device (nothing is sent to Apple).
    public func start() -> Bool {
        guard let r = SFSpeechRecognizer(locale: locale), r.supportsOnDeviceRecognition else { return false }
        recognizer = r
        begin()
        timer = Timer.scheduledTimer(withTimeInterval: 0.15, repeats: true) { [weak self] _ in
            self?.tick()
        }
        return true
    }

    /// 24 kHz mono PCM16 from the mic.
    public func append(_ pcm: Data) {
        guard let buffer = AppleOnDeviceSpeech.buffer(pcm) else { return }
        lock.lock()
        let r = request
        lock.unlock()
        r?.append(buffer)
    }

    public func stop() {
        timer?.invalidate()
        timer = nil
        end()
        recognizer = nil
    }

    private func begin() {
        guard let recognizer else { return }
        let req = AppleOnDeviceSpeech.request()
        req.shouldReportPartialResults = true
        generation += 1
        let gen = generation
        text = ""
        lastChange = Date()
        lock.lock()
        request = req
        lock.unlock()
        task = recognizer.recognitionTask(with: req) { [weak self] result, error in
            let heard = result?.bestTranscription.formattedString
            let final = result?.isFinal ?? false
            let failed = error != nil
            DispatchQueue.main.async {
                self?.update(gen, heard: heard, final: final, failed: failed)
            }
        }
    }

    private func end() {
        lock.lock()
        request?.endAudio()
        request = nil
        lock.unlock()
        task?.cancel()
        task = nil
    }

    private func update(_ gen: Int, heard: String?, final: Bool, failed: Bool) {
        guard gen == generation, recognizer != nil else { return } // a late answer for an earlier sentence
        if let heard, heard != text {
            text = heard
            lastChange = Date()
            onPartial?(heard)
        }
        // Apple ends a request by itself (about a minute, or an error): hand on what was heard, go on.
        if failed && text.trimmingCharacters(in: .whitespaces).isEmpty {
            // Nothing heard and an error (silence, a busy recognizer): start again shortly, not in a loop.
            end()
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { [weak self] in
                guard let self, self.recognizer != nil, self.request == nil else { return }
                self.begin()
            }
            return
        }
        if final || failed { finish() }
    }

    private func tick() {
        if Self.sentenceOver(text: text, lastChange: lastChange, now: Date()) { finish() }
    }

    private func finish() {
        let sentence = text.trimmingCharacters(in: .whitespacesAndNewlines)
        end()
        begin()
        if !sentence.isEmpty { onSentence?(sentence) }
    }
}
