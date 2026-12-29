import AppKit
import FreefallCore
import SwiftUI

/// `freefall-client conductor-overlay`: the Conductor's on-screen layer.
///
/// The Conductor (src/freefall/conductor/overlay.py) runs this and writes one JSON object per
/// line on stdin. Each names a tile (a task's window, which the Conductor placed, so no screen
/// reading and no permission is needed):
///
///     {"op":"tile","id":"web1","x":0,"y":40,"w":640,"h":480,"shot_w":1000,"shot_h":750}
///         where the window's page is on screen (global points, top-left origin) and the size
///         of the screenshots the task's planner sees (its draw lines use those pixels)
///     {"op":"status","id":"web1","state":"running","text":"Search for ...","turn":3,"max":12}
///         the status strip along the tile's bottom edge
///     {"op":"progress","id":"web1","name":"export","value":0.42,"label":"Exporting"}
///         a progress bar in the strip (value < 0 removes it)
///     {"op":"draw","id":"web1","line":"box 10 10 200 40 \"here\" @x keep"}
///         a Freefall draw line (docs in src/freefall/draw.py), placed on the tile
///     {"op":"clear","id":"web1"}   {"op":"remove","id":"web1"}   {"op":"quit"}
///
/// Each line answers on stdout: `ok` or `error <why>`. Clicks pass through everything.
public enum ConductorOverlay {
    public static func run() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let model = ConductorOverlayModel()
        let drawing = DrawOverlayController()
        drawing.setVisibleToModel(false) // never in a screenshot of the screen
        drawing.show()
        let strips = StripPanels(model: model)
        strips.show()

        let timer = Timer(timeInterval: 1.0 / 60.0, repeats: true) { _ in
            let mainH = CGDisplayBounds(CGMainDisplayID()).height
            let m = NSEvent.mouseLocation
            drawing.step(pointer: CGPoint(x: m.x, y: mainH - m.y), now: BuddyModel.now)
        }
        RunLoop.main.add(timer, forMode: .common)
        NotificationCenter.default.addObserver(forName: NSApplication.didChangeScreenParametersNotification,
                                               object: nil, queue: .main)
        { _ in
            drawing.show()
            strips.show()
        }

        Thread.detachNewThread {
            while let line = readLine() {
                let reply = DispatchQueue.main.sync { handle(line, model: model, store: drawing.store) }
                print(reply)
                fflush(stdout)
                if reply == "bye" { break }
            }
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
        app.run()
    }

    /// One input line; the reply to print.
    static func handle(_ line: String, model: ConductorOverlayModel, store: DrawingStore) -> String {
        guard let data = line.data(using: .utf8),
              let o = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let op = o["op"] as? String else { return "error not a JSON object with op" }
        if op == "quit" { return "bye" }
        guard let id = o["id"] as? String, !id.isEmpty else { return "error no id" }
        func num(_ k: String) -> Double? {
            (o[k] as? NSNumber)?.doubleValue
        }
        switch op {
        case "tile":
            guard let x = num("x"), let y = num("y"), let w = num("w"), let h = num("h"), w > 0, h > 0 else {
                return "error tile needs x y w h"
            }
            let old = model.tiles[id]
            let tile = ConductorTile(id: id, rect: CGRect(x: x, y: y, width: w, height: h),
                                     shotW: Int(num("shot_w") ?? w), shotH: Int(num("shot_h") ?? h))
            model.tiles[id] = tile
            if let old, old.rect.origin != tile.rect.origin { // drawings follow a moved window
                for item in store.items where item.name?.hasPrefix(prefix(id)) == true {
                    var place = item.place
                    let dx = tile.rect.minX - old.rect.minX, dy = tile.rect.minY - old.rect.minY
                    place.rect = place.rect.offsetBy(dx: dx, dy: dy)
                    place.points = place.points.map { CGPoint(x: $0.x + dx, y: $0.y + dy) }
                    place.anchor = CGPoint(x: place.anchor.x + dx, y: place.anchor.y + dy)
                    store.setPlace(id: item.id, place)
                }
            }
            return "ok"
        case "status":
            var s = model.status[id] ?? ConductorStatus()
            if let v = o["state"] as? String { s.state = v }
            if let v = o["text"] as? String { s.text = String(v.prefix(160)) }
            if let v = num("turn") { s.turn = Int(v) }
            if let v = num("max") { s.maxTurns = Int(v) }
            model.status[id] = s
            return "ok"
        case "progress":
            guard let name = o["name"] as? String, let v = num("value") else { return "error progress needs name and value" }
            var bars = model.progress[id] ?? []
            bars.removeAll { $0.name == name }
            if v >= 0 {
                bars.append(ConductorProgress(name: name, value: min(1, v), label: (o["label"] as? String).map { String($0.prefix(60)) } ?? name))
            }
            model.progress[id] = Array(bars.suffix(3))
            return "ok"
        case "draw":
            guard let tile = model.tiles[id] else { return "error unknown tile \(id)" }
            guard let text = o["line"] as? String else { return "error draw needs line" }
            return draw(text, on: tile, store: store)
        case "clear":
            clear(id, store: store)
            model.progress[id] = nil
            return "ok"
        case "remove":
            clear(id, store: store)
            model.tiles[id] = nil
            model.status[id] = nil
            model.progress[id] = nil
            return "ok"
        default:
            return "error unknown op \(op)"
        }
    }

    static func prefix(_ tile: String) -> String {
        "\(tile)/"
    }

    static func clear(_ tile: String, store: DrawingStore) {
        for item in store.items where item.name?.hasPrefix(prefix(tile)) == true {
            store.dismiss(id: item.id, byUser: false)
        }
    }

    /// A Freefall draw line in the tile's screenshot pixels, drawn where the tile is on screen.
    static func draw(_ text: String, on tile: ConductorTile, store: DrawingStore) -> String {
        guard let parsed = CommandParser.parse(text, width: tile.shotW, height: tile.shotH) else { return "error not a draw line" }
        let command: Command
        switch parsed.result {
        case let .rejected(why): return "error \(why)"
        case let .command(c): command = c
        }
        if case .clearInk = command {
            clear(tile.id, store: store)
            return "ok"
        }
        guard case var .draw(spec) = command else { return "error not a draw line" }
        // Every tile's drawings are its own: names are per tile, and an unnamed drawing gets one
        // so `clear` for that tile finds it.
        spec.id = prefix(tile.id) + (spec.id ?? UUID().uuidString)
        let display = DisplayGeometry(id: 0, x: tile.rect.minX, y: tile.rect.minY, widthPt: tile.rect.width,
                                      heightPt: tile.rect.height, scale: 1)
        let mapping = Mapping(shotW: tile.shotW, shotH: tile.shotH, display: display)
        if spec.shape == .erase {
            if !spec.nums.isEmpty, let p = DrawGeometry.place(spec, mapping: mapping) {
                _ = store.erase(touching: p.rect)
            } else {
                _ = store.erase(name: spec.id!)
            }
            return "ok"
        }
        // An answer card without a place goes on the tile's upper part.
        let place = DrawGeometry.place(spec, mapping: mapping, bounds: tile.rect)
            ?? DrawPlacement(rect: tile.rect.insetBy(dx: tile.rect.width * 0.1, dy: tile.rect.height * 0.1))
        do {
            try store.add(DrawItem(spec: spec, place: place, start: BuddyModel.now))
        } catch {
            return "error \(error)"
        }
        return "ok"
    }
}

struct ConductorTile: Equatable {
    var id: String
    var rect: CGRect
    var shotW: Int
    var shotH: Int
}

struct ConductorStatus: Equatable {
    var state = "waiting"
    var text = ""
    var turn = 0
    var maxTurns = 0
}

struct ConductorProgress: Equatable, Identifiable {
    var name: String
    var value: Double
    var label: String
    var id: String {
        name
    }
}

final class ConductorOverlayModel: ObservableObject {
    @Published var tiles: [String: ConductorTile] = [:]
    @Published var status: [String: ConductorStatus] = [:]
    @Published var progress: [String: [ConductorProgress]] = [:]

    /// Nothing is drawn by default: a window shows a strip only for a status (--strips) or a
    /// progress bar a task was asked to show.
    func showsStrip(_ id: String) -> Bool {
        status[id] != nil || !(progress[id] ?? []).isEmpty
    }
}

/// One click-through panel per display holding the tiles' status strips.
final class StripPanels {
    let model: ConductorOverlayModel
    var panels: [NSPanel] = []

    init(model: ConductorOverlayModel) {
        self.model = model
    }

    func show() {
        panels.forEach { $0.orderOut(nil) }
        let mainH = CGDisplayBounds(CGMainDisplayID()).height
        panels = Displays.all().map { d in
            let p = NSPanel(contentRect: OverlayGeometry.appKitFrame(of: d, mainHeight: mainH),
                            styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
            p.level = NSWindow.Level(rawValue: NSWindow.Level.screenSaver.rawValue - 2)
            p.isOpaque = false
            p.backgroundColor = .clear
            p.hasShadow = false
            p.ignoresMouseEvents = true
            p.isReleasedWhenClosed = false
            p.hidesOnDeactivate = false
            p.sharingType = .none // never in a screenshot of the screen
            p.collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
            p.contentView = NSHostingView(rootView: StripsView(model: model, display: OverlayGeometry.frame(of: d)))
            p.orderFrontRegardless()
            return p
        }
    }
}

struct StripsView: View {
    @ObservedObject var model: ConductorOverlayModel
    let display: CGRect

    var body: some View {
        ZStack(alignment: .topLeading) {
            Color.clear
            // A strip only when one was asked for: a status sent (--strips) or a progress bar.
            ForEach(model.tiles.values.filter { $0.rect.intersects(display) && model.showsStrip($0.id) }
                .sorted { $0.id < $1.id }, id: \.id) { tile in
                StripView(tile: tile, status: model.status[tile.id] ?? ConductorStatus(),
                          bars: model.progress[tile.id] ?? [])
                    .frame(width: max(120, tile.rect.width - 12), alignment: .leading)
                    .offset(x: tile.rect.minX - display.minX + 6,
                            y: tile.rect.maxY - display.minY - 6 - StripView.height(bars: (model.progress[tile.id] ?? []).count))
            }
        }
        .frame(width: display.width, height: display.height, alignment: .topLeading)
    }
}

struct StripView: View {
    let tile: ConductorTile
    let status: ConductorStatus
    let bars: [ConductorProgress]

    static func height(bars: Int) -> CGFloat {
        26 + CGFloat(bars) * 20
    }

    var color: Color {
        switch status.state {
        case "running", "planning": return .blue
        case "waiting", "watching": return .teal
        case "needs-approval": return .orange
        case "done": return .green
        case "failed": return .red
        default: return .gray
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Circle().fill(color).frame(width: 8, height: 8)
                Text(tile.id).font(.system(size: 11, weight: .semibold))
                Text(status.state == "needs-approval" ? "needs your approval" : status.state)
                    .font(.system(size: 11)).foregroundStyle(color)
                Text(status.text).font(.system(size: 11)).lineLimit(1).truncationMode(.tail).foregroundStyle(.secondary)
                Spacer(minLength: 4)
                if status.maxTurns > 0 {
                    Text("turn \(status.turn)/\(status.maxTurns)").font(.system(size: 10).monospacedDigit())
                        .foregroundStyle(.secondary)
                }
            }
            ForEach(bars) { bar in
                HStack(spacing: 6) {
                    Text(bar.label).font(.system(size: 10)).lineLimit(1).frame(maxWidth: 140, alignment: .leading)
                    ProgressView(value: bar.value).progressViewStyle(.linear).tint(color)
                    Text("\(Int((bar.value * 100).rounded()))%").font(.system(size: 10).monospacedDigit())
                        .frame(width: 32, alignment: .trailing)
                }
            }
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 5)
        .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(color.opacity(0.6), lineWidth: 1))
        .environment(\.colorScheme, .dark)
    }
}
