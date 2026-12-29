import AVFoundation
@testable import FreefallClient
import Foundation
import Testing

struct ConductorRecordTests {
    /// The first pictures of a movie can be dropped (the encoder is not ready yet). The movie begins once all the
    /// same: AVAssetWriter ends the process on a second startSession.
    @Test func aMovieBeginsOnceEvenWhenItsFirstPictureIsDropped() throws {
        let path = FileManager.default.temporaryDirectory.appendingPathComponent("record-\(UUID().uuidString).mov").path
        defer { try? FileManager.default.removeItem(atPath: path) }
        let m = try ConductorRecord.Movie(name: "t", path: path, pid: 1, rect: CGRect(x: 0, y: 0, width: 64, height: 64), one: true)
        #expect(m.writer.startWriting())
        let first = CMTime(seconds: 10, preferredTimescale: 600)
        m.begin(at: first)
        #expect(m.frames == 0) // that picture was dropped
        m.begin(at: CMTime(seconds: 11, preferredTimescale: 600))
        #expect(m.first == first)
        m.writer.cancelWriting()
    }
}
