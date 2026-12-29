import Foundation
@testable import FreefallClient
import FreefallCore
import Testing

struct HandsFreeListenerTests {
    @Test func aSentenceEndsAfterAPauseOnlyWhenSomethingWasSaid() {
        let t0 = Date()
        #expect(!HandsFreeListener.sentenceOver(text: "", lastChange: t0, now: t0.addingTimeInterval(5)))
        #expect(!HandsFreeListener.sentenceOver(text: "ask ChatGPT", lastChange: t0, now: t0.addingTimeInterval(0.8)))
        #expect(HandsFreeListener.sentenceOver(text: "ask ChatGPT", lastChange: t0, now: t0.addingTimeInterval(1.25)))
    }

    @Test func aHeardSentenceIsSentAsLiveText() throws {
        let m = InputTextAppend(text: "spotify volume 30", live: true)
        let json = try #require(String(data: JSONEncoder().encode(m), encoding: .utf8))
        #expect(json.contains(#""live":true"#) && json.contains("spotify volume 30"))
    }
}
