import Foundation
@testable import FreefallClient
@testable import FreefallCore
import Testing

/// The Conductor's overlay (ConductorOverlay.swift): its stdin lines, offline (nothing is shown).
@MainActor struct ConductorOverlayTests {
    func line(_ o: [String: Any]) -> String {
        String(data: try! JSONSerialization.data(withJSONObject: o), encoding: .utf8)!
    }

    @Test func drawingsLandOnTheirTileAndBelongToIt() throws {
        let model = ConductorOverlayModel(), store = DrawingStore()
        func send(_ o: [String: Any]) -> String {
            ConductorOverlay.handle(line(o), model: model, store: store)
        }

        #expect(send(["op": "draw", "id": "web1", "line": "box 0 0 10 10"]).hasPrefix("error unknown tile"))
        #expect(send(["op": "tile", "id": "web1", "x": 100, "y": 200, "w": 500, "h": 400, "shot_w": 1000, "shot_h": 800]) == "ok")
        #expect(send(["op": "tile", "id": "web2", "x": 700, "y": 200, "w": 500, "h": 400, "shot_w": 1000, "shot_h": 800]) == "ok")
        #expect(send(["op": "draw", "id": "web1", "line": "box 100 100 200 100 \"here\" @a keep"]) == "ok")
        #expect(send(["op": "draw", "id": "web2", "line": "box 100 100 200 100 @a keep"]) == "ok")
        #expect(store.items.count == 2) // the same name on two windows: two drawings
        let a = try #require(store.items.first { $0.name == "web1/a" })
        // Screenshot pixels to points: half size, offset by the tile.
        #expect(abs(a.place.rect.minX - 150) < 1 && abs(a.place.rect.minY - 250) < 1)
        #expect(abs(a.place.rect.width - 100) < 1 && abs(a.place.rect.height - 50) < 1)

        // The window moved: its drawings move with it.
        #expect(send(["op": "tile", "id": "web1", "x": 140, "y": 260, "w": 500, "h": 400, "shot_w": 1000, "shot_h": 800]) == "ok")
        let moved = try #require(store.items.first { $0.name == "web1/a" })
        #expect(abs(moved.place.rect.minX - 190) < 1 && abs(moved.place.rect.minY - 310) < 1)

        #expect(send(["op": "draw", "id": "web1", "line": "erase @a"]) == "ok")
        #expect(store.items.map(\.name) == ["web2/a"])
        #expect(send(["op": "clear", "id": "web2"]) == "ok")
        #expect(store.items.isEmpty)
    }

    @Test func notADrawingIsRefused() {
        let model = ConductorOverlayModel(), store = DrawingStore()
        func send(_ o: [String: Any]) -> String {
            ConductorOverlay.handle(line(o), model: model, store: store)
        }
        _ = send(["op": "tile", "id": "t", "x": 0, "y": 0, "w": 100, "h": 100])
        #expect(send(["op": "draw", "id": "t", "line": "click 5 5"]) == "error not a draw line")
        #expect(send(["op": "nope", "id": "t"]).hasPrefix("error unknown op"))
        #expect(ConductorOverlay.handle("not json", model: model, store: store).hasPrefix("error"))
        #expect(send(["op": "quit"]) == "bye")
    }

    @Test func statusAndProgress() {
        let model = ConductorOverlayModel(), store = DrawingStore()
        func send(_ o: [String: Any]) -> String {
            ConductorOverlay.handle(line(o), model: model, store: store)
        }
        #expect(send(["op": "status", "id": "t", "state": "running", "text": "Search", "turn": 3, "max": 12]) == "ok")
        #expect(model.status["t"] == ConductorStatus(state: "running", text: "Search", turn: 3, maxTurns: 12))
        #expect(send(["op": "progress", "id": "t", "name": "export", "value": 0.4, "label": "Exporting"]) == "ok")
        #expect(send(["op": "progress", "id": "t", "name": "export", "value": 1.7]) == "ok")
        #expect(model.progress["t"]?.map(\.value) == [1.0]) // one bar per name, capped at 100%
        #expect(send(["op": "progress", "id": "t", "name": "export", "value": -1]) == "ok")
        #expect(model.progress["t"]?.isEmpty == true)
        #expect(send(["op": "remove", "id": "t"]) == "ok" && model.status["t"] == nil)
    }
}

@MainActor @Test func aWindowShowsNoStripUntilOneIsAskedFor() {
    let model = ConductorOverlayModel()
    let store = DrawingStore()
    #expect(ConductorOverlay.handle(#"{"op":"tile","id":"a","x":0,"y":0,"w":400,"h":300}"#,
                                    model: model, store: store) == "ok")
    #expect(!model.showsStrip("a"))  // a window alone draws nothing
    _ = ConductorOverlay.handle(#"{"op":"progress","id":"a","name":"Exporting","value":0.4}"#,
                                model: model, store: store)
    #expect(model.showsStrip("a"))
    _ = ConductorOverlay.handle(#"{"op":"status","id":"b","state":"running"}"#, model: model, store: store)
    #expect(model.showsStrip("b"))
}
