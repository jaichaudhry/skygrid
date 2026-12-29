import AVFoundation
import AppKit
import Foundation
@preconcurrency import ScreenCaptureKit

/// Films windows, each into its own movie, whatever lies over them: the `film` and `film_stop` requests of
/// `freefall-client conductor-window`. In that process because screen captures from two processes at once hang.
///   {"op":"film","name":"notes","path":"/…/notes.mov","pid":1,"rect":[x,y,w,h]}         an app: all its windows at that place
///   {"op":"film","name":"web","path":"/…/web.mov","pid":1,"rect":[x,y,w,h],"one":true}  that single window (one browser, many tasks)
///   {"op":"film_stop"}   closes the movies: {"stopped":[each one's frames, start time and length]}
enum ConductorRecord {
    static let pickers: Set<String> = ["com.apple.appkit.xpc.openAndSavePanelService"]  // file dialogs are drawn by this one

    final class Movie: NSObject, SCStreamOutput, SCStreamDelegate, @unchecked Sendable {
        let name: String, pid: pid_t, rect: CGRect, one: Bool
        let writer: AVAssetWriter, input: AVAssetWriterInput, queue: DispatchQueue
        var stream: SCStream?, apps: Set<pid_t> = [], frames = 0, began = 0.0, first = CMTime.invalid, last = CMTime.invalid, error = ""
        private(set) var begun = false

        init(name: String, path: String, pid: pid_t, rect: CGRect, one: Bool) throws {
            self.name = name; self.pid = pid; self.rect = rect; self.one = one
            queue = DispatchQueue(label: "record.\(name)")
            let url = URL(fileURLWithPath: path)
            writer = try AVAssetWriter(outputURL: url, fileType: .mov)  // refuses a file that is there already
            writer.movieFragmentInterval = CMTime(seconds: 5, preferredTimescale: 600)  // a crash loses seconds, not the run
            let w = Int(rect.width) * 2, h = Int(rect.height) * 2
            input = AVAssetWriterInput(mediaType: .video, outputSettings: [
                AVVideoCodecKey: AVVideoCodecType.hevc, AVVideoWidthKey: w, AVVideoHeightKey: h,
                AVVideoCompressionPropertiesKey: [AVVideoQualityKey: 0.72, AVVideoExpectedSourceFrameRateKey: 15]])
            input.expectsMediaDataInRealTime = true
            writer.add(input)
        }

        func filter(_ c: SCShareableContent) throws -> SCContentFilter {
            if one {
                let near = c.windows.filter { $0.owningApplication?.processID == pid && $0.windowLayer == 0 }.min { off($0.frame) < off($1.frame) }
                guard let near, off(near.frame) < 24 else { throw Failure("no window at that place") }
                return SCContentFilter(desktopIndependentWindow: near)
            }
            guard let d = c.displays.first(where: { $0.frame.contains(CGPoint(x: rect.midX, y: rect.midY)) }) else { throw Failure("no display") }
            let its = c.applications.filter { $0.processID == pid || ConductorRecord.pickers.contains($0.bundleIdentifier) }
            guard its.contains(where: { $0.processID == pid }) else { throw Failure("the app has no window") }
            apps = Set(its.map(\.processID))
            return SCContentFilter(display: d, including: its, exceptingWindows: [])
        }

        private func off(_ f: CGRect) -> Double {
            abs(f.minX - rect.minX) + abs(f.minY - rect.minY) + abs(f.width - rect.width) + abs(f.height - rect.height)
        }

        func start() async throws {
            let c = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            let cfg = SCStreamConfiguration()
            cfg.width = Int(rect.width) * 2
            cfg.height = Int(rect.height) * 2
            cfg.minimumFrameInterval = CMTime(value: 1, timescale: 15)
            cfg.showsCursor = false
            cfg.queueDepth = 5
            cfg.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
            if one { cfg.ignoreShadowsSingleWindow = true } else {
                guard let d = c.displays.first(where: { $0.frame.contains(CGPoint(x: rect.midX, y: rect.midY)) }) else { throw Failure("no display") }
                cfg.sourceRect = rect.offsetBy(dx: -d.frame.minX, dy: -d.frame.minY)
            }
            let s = SCStream(filter: try filter(c), configuration: cfg, delegate: self)
            try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
            guard writer.startWriting() else { throw writer.error ?? Failure("cannot write") }
            try await s.startCapture()
            stream = s
        }

        /// A file dialog's process starts later than the app: taken in when it shows up.
        func refresh(_ c: SCShareableContent) async {
            guard !one, let s = stream else { return }
            let now = Set(c.applications.filter { $0.processID == pid || ConductorRecord.pickers.contains($0.bundleIdentifier) }.map(\.processID))
            if now.contains(pid), now != apps, let f = try? filter(c) { try? await s.updateContentFilter(f) }
        }

        func stream(_ s: SCStream, didOutputSampleBuffer b: CMSampleBuffer, of type: SCStreamOutputType) {
            guard type == .screen, b.isValid,
                  let info = (CMSampleBufferGetSampleAttachmentsArray(b, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]])?.first,
                  let raw = info[.status] as? Int, SCFrameStatus(rawValue: raw) == .complete else { return }
            let t = b.presentationTimeStamp
            begin(at: t)
            if input.isReadyForMoreMediaData, input.append(b) { frames += 1; last = t }
        }

        /// Once per movie, even when the first pictures are dropped: a second startSession ends the process.
        func begin(at t: CMTime) {
            guard !begun else { return }
            begun = true
            writer.startSession(atSourceTime: t)
            first = t
            began = Date().timeIntervalSince1970 - (CMClockGetTime(CMClockGetHostTimeClock()) - t).seconds
        }

        func stream(_ s: SCStream, didStopWithError e: Error) { queue.async { self.error = "\(e.localizedDescription)" } }

        func stop() async -> [String: Any] {
            try? await stream?.stopCapture()
            await withCheckedContinuation { k in queue.async { k.resume() } }
            guard frames > 0 else { writer.cancelWriting(); return ["name": name, "ok": false, "error": error.isEmpty ? "no picture came" : error] }
            let end = CMClockGetTime(CMClockGetHostTimeClock())
            writer.endSession(atSourceTime: end > last ? end : last)  // a window that stood still keeps its last picture
            input.markAsFinished()
            await writer.finishWriting()
            return ["name": name, "ok": writer.status == .completed, "frames": frames, "began": began, "seconds": (end - first).seconds,
                    "error": writer.error.map { "\($0.localizedDescription)" } ?? error]
        }
    }

    struct Failure: LocalizedError { let m: String; init(_ m: String) { self.m = m }; var errorDescription: String? { m } }

    static let movies = NSLock()
    nonisolated(unsafe) static var all: [Movie] = []
    nonisolated(unsafe) static var watch: Task<Void, Never>?

    /// Runs async work from a request's own thread, which waits for it.
    private static func wait<T>(_ seconds: Double, _ work: @escaping @Sendable () async throws -> T) throws -> T {
        let done = DispatchSemaphore(value: 0)
        nonisolated(unsafe) var out: Result<T, Error>?
        Task {
            do { out = .success(try await work()) } catch { out = .failure(error) }
            done.signal()
        }
        guard done.wait(timeout: .now() + seconds) == .success, let out else { throw Failure("took over \(Int(seconds)) s") }
        return try out.get()
    }

    static func film(_ o: [String: Any]) throws -> [String: Any] {
        guard let name = o["name"] as? String, let path = o["path"] as? String, let pid = o["pid"] as? Int,
              let r = o["rect"] as? [Double], r.count == 4, r[2] >= 16, r[3] >= 16 else { throw Failure("film needs name, path, pid, rect") }
        _ = CGMainDisplayID() // connects to the window server; a filter made before that aborts the process
        let m = try Movie(name: name, path: path, pid: pid_t(pid), rect: CGRect(x: r[0], y: r[1], width: r[2], height: r[3]),
                          one: o["one"] as? Bool ?? false)
        ConductorWindow.captures.lock()
        defer { ConductorWindow.captures.unlock() }
        try wait(15) { try await m.start() }
        movies.withLock {
            all.append(m)
            if watch == nil {
                watch = Task {
                    while !Task.isCancelled {
                        try? await Task.sleep(for: .milliseconds(700))
                        guard let c = try? await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true) else { continue }
                        for m in movies.withLock({ all }) { await m.refresh(c) }
                    }
                }
            }
        }
        return ["ok": true, "name": name]
    }

    static func stop() throws -> [String: Any] {
        let its = movies.withLock { () -> [Movie] in
            watch?.cancel()
            watch = nil
            defer { all = [] }
            return all
        }
        nonisolated(unsafe) var done: [[String: Any]] = []
        try wait(40) { for m in its { done.append(await m.stop()) } }
        return ["ok": true, "stopped": done]
    }
}
