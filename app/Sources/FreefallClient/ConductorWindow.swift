import AppKit
import CoreGraphics
import Foundation
import FreefallCore
import ScreenCaptureKit

/// `freefall-client conductor-window`: the native app windows of a Conductor fleet, driven
/// without the real cursor.
///
/// One process serves every window: screen captures from two processes at once hang (two
/// helpers, each fine alone, both timed out together). JSON lines on stdin; each request
/// carries an "id" (echoed in its reply) and its window ("app", "pid", "wid"), and runs on its
/// own thread, so input to different windows happens at the same time; captures take turns.
/// Points are in the window, from its top-left (a screenshot of it, in points). A window that
/// is gone is found again by its process (a new project opens a new window): every reply
/// carries the "wid" it used.
///
///   {"op":"find","app":"CapCut"}            -> {"ok":true,"pid":..,"wid":..,"x","y","w","h","title"}
///   {"op":"capture","max":1440}             -> {"ok":true,"jpeg":"<base64>","pw","ph","w","h"}
///   {"op":"mouse","kind":"click|double|right|move|drag|scroll","x","y",["x2","y2","dx","dy"],"real":false}
///   {"op":"key","keys":["cmd","="]}   {"op":"text","text":"hi"}
///   {"op":"text_of"}                        -> {"ok":true,"text":"..."} (Accessibility, best effort)
///   {"op":"names"}                          -> {"ok":true,"names":[..]} (its buttons, toolbars, ...)
///   {"op":"info"}   {"op":"quit"}   {"op":"film"}, {"op":"film_stop"}: see ConductorRecord
///   {"op":"place","x","y","w","h"}          -> its frame now: an app stops at its own smallest size
///
/// Background input is an NSEvent built for the window's number, posted to its process: the
/// window gets clicks and drags at exact points while the real cursor and the front app stay
/// put. No "you are active" event: it made CapCut bring itself to the front. `"real":true`
/// is the fallback, a short turn on the real cursor: it moves there, acts, and goes back,
/// and the app that was in front is put back in front.
public enum ConductorWindow {
    /// The window one request is about.
    struct Win {
        var app: String
        var pid: pid_t
        var wid: CGWindowID
        /// A screen area to see and act in instead of the window's own rectangle: the app's window
        /// and the dialog over it, while a dialog is worked in front.
        var area: CGRect? = nil
    }

    struct Failure: Error, CustomStringConvertible {
        let description: String
        init(_ s: String) {
            description = s
        }
    }

    static let output = NSLock()
    static let captures = NSLock() // one capture at a time
    nonisolated(unsafe) static var handles: [CGWindowID: SCWindow] = [:]

    public static func run() {
        setvbuf(stdout, nil, _IOLBF, 0)
        Thread.detachNewThread {
            while let line = readLine() {
                guard let data = line.data(using: .utf8),
                      let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
                else {
                    reply(["ok": false, "error": "not JSON"])
                    continue
                }
                let id = obj["id"] ?? NSNull()
                if obj["op"] as? String == "quit" {
                    reply(["ok": true, "id": id])
                    exit(0)
                }
                DispatchQueue.global(qos: .userInitiated).async {
                    var r: [String: Any]
                    do { r = try handle(obj) } catch { r = ["ok": false, "error": "\(error)"] }
                    r["id"] = id
                    reply(r)
                }
            }
            _ = try? ConductorRecord.stop() // the Conductor is gone: close its movies properly
            exit(0)
        }
        dispatchMain()
    }

    static func reply(_ obj: [String: Any]) {
        guard let d = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: d, encoding: .utf8) else { return }
        output.lock()
        print(s)
        output.unlock()
    }

    static func handle(_ o: [String: Any]) throws -> [String: Any] {
        var w = Win(app: o["app"] as? String ?? "", pid: pid_t(o["pid"] as? Int ?? 0), wid: CGWindowID(o["wid"] as? Int ?? 0))
        if let a = o["area"] as? [Double], a.count == 4, a[2] > 0, a[3] > 0 {
            w.area = CGRect(x: a[0], y: a[1], width: a[2], height: a[3])
        }
        let op = o["op"] as? String ?? ""
        if op == "find" {
            guard try find(&w, launch: o["launch"] as? Bool ?? true) else { throw Failure("no window of \(w.app)") }
            return try info(w)
        }
        if op == "film" { return try ConductorRecord.film(o) }
        if op == "film_stop" { return try ConductorRecord.stop() }
        try ensureWindow(&w)
        var r: [String: Any]
        switch op {
        case "capture": r = try capture(w, max: o["max"] as? Double ?? 1440, screen: o["screen"] as? Bool ?? false)
        case "top": r = top(w)
        case "front":
            fronts.withLock { _ = inFront.insert(w.pid); epoch[w.pid, default: 0] += 1 }
            let prev = frontPid()
            if prev != w.pid {
                bringForward(NSRunningApplication(processIdentifier: w.pid))
                for _ in 0 ..< 100 where !isFront(w.pid) {
                    usleep(20000)
                }
            }
            r = ["ok": isFront(w.pid), "prev": Int(prev ?? 0)]
        case "unfront":
            fronts.withLock { _ = inFront.remove(w.pid) }
            if let prev = o["prev"] as? Int, prev > 0, pid_t(prev) != w.pid {
                bringForward(NSRunningApplication(processIdentifier: pid_t(prev)))
            }
            r = ["ok": true]
        case "mouse", "key", "text":
            let real = o["real"] as? Bool ?? false
            let before = real ? nil : frontPid()
            // Real input brings the app forward on purpose: no watch may push it back meanwhile.
            if real { fronts.withLock { epoch[w.pid, default: 0] += 1 } } // any watch on it ends
            let marked = real && fronts.withLock { inFront.insert(w.pid).inserted }
            defer { if marked { fronts.withLock { _ = inFront.remove(w.pid) } } }
            // A real mouse action moves the pointer itself; everything else needs it out of the way.
            let aside = !(real && op == "mouse") && stepAside(w)
            defer { if aside { stepBack() } }
            if op == "mouse" { try mouse(w, o) }
            else if op == "key" { try keys(w, (o["keys"] as? [String]) ?? [], real: real) }
            else { try text(w, o["text"] as? String ?? "", real: real) }
            if let b = before, b != w.pid { keepBehind(w.pid, giveBackTo: b) }
            r = ["ok": true]
        case "text_of": r = ["ok": true, "text": axText(w, limit: o["limit"] as? Int ?? 20000)]
        case "names": r = ["ok": true, "names": axText(w, limit: 40000, only: controls).components(separatedBy: "\n")]
        case "elements": r = try ["ok": true, "elements": elements(w, limit: o["limit"] as? Int ?? 300)]
        case "info": r = try info(w)
        case "place": r = try place(w, o)
        case "covered": r = try covered(w, o)
        default: throw Failure("unknown op")
        }
        r["wid"] = Int(w.wid)
        return r
    }

    /// Apps worked in front on purpose right now (a dialog's session): never pushed back.
    nonisolated(unsafe) static var inFront = Set<pid_t>()
    nonisolated(unsafe) static var watching = Set<pid_t>()
    nonisolated(unsafe) static var epoch: [pid_t: Int] = [:] // bumped by real input: a watch from before ends
    static let fronts = NSLock()

    /// Some apps bring themselves forward on input sent in the background: the ChatGPT app does on
    /// cmd+n (new chat), and then sat over the app you were in (2026-12-18). For a moment after
    /// background input, if the app takes the front, the front goes back to the app you were in.
    /// The app is worked in front on purpose right now (a dialog's session).
    static func heldInFront(_ pid: pid_t) -> Bool { fronts.withLock { inFront.contains(pid) } }

    static func keepBehind(_ pid: pid_t, giveBackTo prev: pid_t) {
        guard fronts.withLock({ watching.insert(pid).inserted }) else { return }
        let start = fronts.withLock { epoch[pid, default: 0] }
        DispatchQueue.global(qos: .userInitiated).async {
            defer { fronts.withLock { _ = watching.remove(pid) } }
            for _ in 0 ..< 100 { // 5 s: CapCut came forward a few seconds after a drag
                usleep(50000)
                if fronts.withLock({ inFront.contains(pid) || epoch[pid, default: 0] != start }) { return }
                if frontPid() == pid, !heldInFront(pid) {
                    bringForward(NSRunningApplication(processIdentifier: prev))
                    return
                }
            }
        }
    }

    // MARK: the pointer out of the way

    /// Apps read where the real pointer is even for input sent in the background: with it resting
    /// over CapCut's timeline, cmd+b cut the music at the pointer (0:09), not at the playhead
    /// (0:20), five times over (2026-12-22). So while an action runs, a pointer resting over the
    /// window waits just above it, then goes back. One you are moving is left alone.
    static let pointer = NSLock()
    nonisolated(unsafe) static var asideCount = 0
    nonisolated(unsafe) static var asideHome = CGPoint.zero
    nonisolated(unsafe) static var asideSpot = CGPoint.zero
    static let pointerRestS = 0.5 // still this long: resting, not in use

    /// Where the pointer waits: just above the window, on the same display. Nil: no room there.
    static func asideSpot(over r: CGRect, display d: CGRect) -> CGPoint? {
        let y = max(d.minY + 3, r.minY - 12)
        return y < r.minY - 1 ? CGPoint(x: min(max(r.midX, d.minX + 20), d.maxX - 20), y: y) : nil
    }

    static func stepAside(_ w: Win) -> Bool {
        pointer.lock()
        defer { pointer.unlock() }
        if asideCount > 0 { asideCount += 1; return true } // another window's action has it aside already
        guard let r = try? current(w), let at = CGEvent(source: nil)?.location, r.contains(at) else { return false }
        for t in [CGEventType.mouseMoved, .leftMouseDragged, .scrollWheel, .leftMouseDown] {
            if CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: t) < pointerRestS { return false }
        }
        var display = CGDirectDisplayID(0), n: UInt32 = 0
        guard CGGetDisplaysWithPoint(at, 1, &display, &n) == .success, n > 0,
              let spot = asideSpot(over: r, display: CGDisplayBounds(display)) else { return false }
        asideHome = at
        asideSpot = spot
        asideCount = 1
        movePointer(to: spot)
        usleep(60000) // the app sees it leave
        return true
    }

    static func stepBack() {
        pointer.lock()
        defer { pointer.unlock() }
        asideCount -= 1
        guard asideCount == 0 else { return }
        // Only from where it was put: if you took the mouse meanwhile, it stays with you.
        if let at = CGEvent(source: nil)?.location, hypot(at.x - asideSpot.x, at.y - asideSpot.y) < 3 {
            CGWarpMouseCursorPosition(asideHome)
        }
    }

    static func movePointer(to p: CGPoint) {
        let e = CGEvent(mouseEventSource: CGEventSource(stateID: .privateState), mouseType: .mouseMoved,
                        mouseCursorPosition: p, mouseButton: .left)
        e?.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
        e?.post(tap: .cghidEventTap)
    }

    // MARK: the window

    /// A window the task may have to work: a normal one, or a modal alert, which macOS puts on its own
    /// layer above. CapCut's "create a new project?" box was on layer 8 with the app in front, was
    /// never seen, and the planner waited at a dimmed window for 12 turns (2026-12-22).
    static func isWorkable(_ layer: Int?) -> Bool {
        layer == Int(CGWindowLevelForKey(.normalWindow)) || layer == Int(CGWindowLevelForKey(.modalPanelWindow))
    }

    static func windows(of p: pid_t) -> [[String: Any]] {
        let all = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        return all.filter { ($0[kCGWindowOwnerPID as String] as? pid_t) == p && isWorkable($0[kCGWindowLayer as String] as? Int) }
    }

    static func bounds(_ w: [String: Any]) -> CGRect {
        let b = w[kCGWindowBounds as String] as? [String: CGFloat] ?? [:]
        return CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
    }

    /// The app's largest normal window; launched without coming to the front if it is not running.
    static func find(_ w: inout Win, launch: Bool) throws -> Bool {
        let name = w.app
        var app = NSWorkspace.shared.runningApplications.first { $0.localizedName == name || $0.bundleIdentifier == name }
        if app == nil, w.pid > 0, let known = NSRunningApplication(processIdentifier: w.pid), !known.isTerminated {
            // The workspace's list may not have an app launched after this helper started (it is
            // updated on the main run loop): CapCut's new project window was never found, and the
            // task failed with "CapCut has no window open" (2026-12-21).
            app = known
        }
        if app == nil, launch {
            guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: name)
                ?? NSWorkspace.shared.fullPath(forApplication: name).map(URL.init(fileURLWithPath:))
            else { throw Failure("no app named \(name)") }
            let cfg = NSWorkspace.OpenConfiguration()
            cfg.activates = false
            let done = DispatchSemaphore(value: 0)
            NSWorkspace.shared.openApplication(at: url, configuration: cfg) { a, _ in
                app = a
                done.signal()
            }
            _ = done.wait(timeout: .now() + 30)
        }
        guard let a = app else { return false }
        w.pid = a.processIdentifier
        // Apps built on web technology (ChatGPT, Claude, Slack) build their full Accessibility tree
        // only when asked: without it the ChatGPT app showed 41 characters of text, with it its answers.
        let ax = AXUIElementCreateApplication(w.pid)
        AXUIElementSetAttributeValue(ax, "AXManualAccessibility" as CFString, kCFBooleanTrue)
        if a.isHidden { _ = a.unhide() } // a hidden app's windows are not on screen to see (Reminders)
        for i in 0 ..< 60 { // a launching app shows its window in a moment
            if launch, i == 4, windows(of: w.pid).isEmpty, let id = a.bundleIdentifier {
                // Running with no window open (the Claude app): ask for one, in the background.
                let p = Process()
                p.executableURL = URL(fileURLWithPath: "/usr/bin/open")
                p.arguments = ["-g", "-b", id]
                try? p.run()
            }
            if launch, i == 10, windows(of: w.pid).isEmpty {
                // Still none (Reminders opens no window for a background launch or a reopen): its
                // own menu item for the main window, pressed through Accessibility.
                openMainWindow(ax, appName: a.localizedName ?? name)
            }
            let area = { (x: [String: Any]) in bounds(x).width * bounds(x).height }
            if let best = windows(of: w.pid).max(by: { area($0) < area($1) }), bounds(best).width > 120,
               let id = best[kCGWindowNumber as String] as? CGWindowID
            {
                w.wid = id
                return true
            }
            usleep(500_000)
        }
        return false
    }

    static func openMainWindow(_ ax: AXUIElement, appName: String) {
        func kids(_ e: AXUIElement) -> [AXUIElement] {
            var v: CFTypeRef?
            AXUIElementCopyAttributeValue(e, kAXChildrenAttribute as CFString, &v)
            return v as? [AXUIElement] ?? []
        }
        func title(_ e: AXUIElement) -> String {
            var v: CFTypeRef?
            AXUIElementCopyAttributeValue(e, kAXTitleAttribute as CFString, &v)
            return v as? String ?? ""
        }
        var bar: CFTypeRef?
        guard AXUIElementCopyAttributeValue(ax, kAXMenuBarAttribute as CFString, &bar) == .success, let bar else { return }
        var items: [AXUIElement] = []
        for menu in kids(bar as! AXUIElement) {
            for m in kids(menu) {
                items += kids(m)
            }
        }
        let wanted = [appName, "New Window", "Show Main Window", "Main Window"]
        for want in wanted {
            if let it = items.first(where: { title($0) == want }) {
                AXUIElementPerformAction(it, kAXPressAction as CFString)
                return
            }
        }
    }

    /// The window still there, or the process's largest window now (a new project replaced it).
    static func ensureWindow(_ w: inout Win) throws {
        if w.wid != 0, windows(of: w.pid).contains(where: { ($0[kCGWindowNumber as String] as? CGWindowID) == w.wid }) { return }
        guard try find(&w, launch: false) else { throw Failure("\(w.app) has no window open") }
    }

    static func current(_ w: Win) throws -> CGRect {
        if let a = w.area { return a }
        guard let i = windows(of: w.pid).first(where: { ($0[kCGWindowNumber as String] as? CGWindowID) == w.wid }) else {
            throw Failure("window gone")
        }
        return bounds(i)
    }

    static func info(_ w: Win) throws -> [String: Any] {
        let r = try current(w)
        let title = windows(of: w.pid).first { ($0[kCGWindowNumber as String] as? CGWindowID) == w.wid }?[kCGWindowName as String] as? String
        return ["ok": true, "pid": Int(w.pid), "wid": Int(w.wid), "x": r.minX, "y": r.minY, "w": r.width, "h": r.height,
                "title": title ?? ""]
    }

    /// Moves and sizes the window through Accessibility, in the background. The reply is the frame
    /// it took: CapCut, asked for less, stays 1268x650. Kept on the display when it is wider than asked.
    static func place(_ w: Win, _ o: [String: Any]) throws -> [String: Any] {
        guard let x = o["x"] as? Double, let y = o["y"] as? Double, let ww = o["w"] as? Double, let hh = o["h"] as? Double else {
            throw Failure("place needs x, y, w, h")
        }
        guard let e = axRoot(w, AXUIElementCreateApplication(w.pid)) else { throw Failure("\(w.app)'s window can't be moved") }
        func frame() -> CGRect {
            var p = CGPoint.zero, s = CGSize.zero
            let got = attrs(e, [kAXPositionAttribute, kAXSizeAttribute])
            if let v = got.first ?? nil { AXValueGetValue(v as! AXValue, .cgPoint, &p) }
            if let v = got.last ?? nil { AXValueGetValue(v as! AXValue, .cgSize, &s) }
            return CGRect(origin: p, size: s)
        }
        func move(_ to: CGPoint) {
            var p = to
            if let v = AXValueCreate(.cgPoint, &p) { AXUIElementSetAttributeValue(e, kAXPositionAttribute as CFString, v) }
        }
        func resize(_ to: CGSize) {
            var s = to
            if let v = AXValueCreate(.cgSize, &s) { AXUIElementSetAttributeValue(e, kAXSizeAttribute as CFString, v) }
        }
        // Place, then size: a size is cut to what fits where the window is now. Again while it is not
        // what was asked: Notes, going from small to full screen, took only part of it the first time.
        var last = frame()
        let want = CGRect(x: x, y: y, width: ww, height: hh)
        for _ in 0 ..< 3 where last != want {
            move(want.origin)
            resize(want.size)
            var still = 0
            for _ in 0 ..< 30 where still < 4 { // some apps animate to the new size
                usleep(50000)
                let now = frame()
                still = now == last ? still + 1 : 0
                last = now
            }
        }
        let d = CGDisplayBounds(CGMainDisplayID())
        let spot = CGPoint(x: max(d.minX, min(x, d.maxX - last.width)), y: max(d.minY, min(y, d.maxY - last.height)))
        if spot != last.origin { move(spot); usleep(50000); last = frame() }
        return ["ok": true, "x": last.minX, "y": last.minY, "w": last.width, "h": last.height]
    }

    // MARK: seeing it

    /// Just this window, even when other windows cover it.
    /// The app's frontmost window (front to back, layer 0, not tiny): a file picker, a dialog or an
    /// alert it opened on top of its main window.
    static func top(_ w: Win) -> [String: Any] {
        let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        // Is the window the task had still open? CapCut closes its home window when a project
        // opens, and the task, holding the closed one, failed with "no window open" (2026-12-21).
        let mainOpen = list.contains { ($0[kCGWindowNumber as String] as? Int) == Int(w.wid) }
        for info in list {
            guard (info[kCGWindowOwnerPID as String] as? Int).map({ pid_t($0) }) == w.pid,
                  isWorkable(info[kCGWindowLayer as String] as? Int),
                  let b = info[kCGWindowBounds as String] as? [String: Any],
                  let ww = b["Width"] as? Double, let hh = b["Height"] as? Double, ww >= 200, hh >= 100,
                  let wid = info[kCGWindowNumber as String] as? Int else { continue }
            var out: [String: Any] = ["ok": true, "top": wid, "w": ww, "h": hh, "title": info[kCGWindowName as String] as? String ?? "",
                                      "main_open": mainOpen]
            // What kind of window: a new main window (CapCut's new project, AXStandardWindow, not
            // modal) is followed; a dialog (AXDialog, a sheet, modal) is worked in front.
            if let x = b["X"] as? Double, let y = b["Y"] as? Double {
                let kind = axKind(w.pid, CGRect(x: x, y: y, width: ww, height: hh))
                out["subrole"] = kind.subrole
                out["modal"] = kind.modal
            }
            return out
        }
        return ["ok": true, "top": 0, "main_open": mainOpen]
    }

    static func axKind(_ pid: pid_t, _ r: CGRect) -> (subrole: String, modal: Bool) {
        let app = AXUIElementCreateApplication(pid)
        func attr(_ e: AXUIElement, _ k: String) -> CFTypeRef? {
            var v: CFTypeRef?
            return AXUIElementCopyAttributeValue(e, k as CFString, &v) == .success ? v : nil
        }
        for e in attr(app, kAXWindowsAttribute) as? [AXUIElement] ?? [] {
            guard let p = attr(e, kAXPositionAttribute), let s = attr(e, kAXSizeAttribute) else { continue }
            var pt = CGPoint.zero, sz = CGSize.zero
            AXValueGetValue(p as! AXValue, .cgPoint, &pt)
            AXValueGetValue(s as! AXValue, .cgSize, &sz)
            guard abs(pt.x - r.minX) < 2, abs(pt.y - r.minY) < 2, abs(sz.width - r.width) < 2 else { continue }
            return (attr(e, kAXSubroleAttribute) as? String ?? "", attr(e, kAXModalAttribute) as? Bool ?? false)
        }
        return ("", false)
    }

    static func capture(_ win: Win, max edge: Double, screen: Bool = false) throws -> [String: Any] {
        captures.lock()
        defer { captures.unlock() }
        let r = try current(win)
        let done = DispatchSemaphore(value: 0)
        nonisolated(unsafe) var image: CGImage?
        nonisolated(unsafe) var failure: Error?
        let target = win.wid
        Task {
            do {
                let cfg = SCStreamConfiguration()
                let scale = min(2.0, edge / Double(max(r.width, r.height)))
                cfg.width = Int(Double(r.width) * scale)
                cfg.height = Int(Double(r.height) * scale)
                cfg.showsCursor = false
                if screen {
                    // A system file picker or dialog: drawn by another process, so a capture of its
                    // window shows the app's main window instead. With the app in front, the screen
                    // where it sits shows it.
                    let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
                    guard let d = content.displays.first(where: { $0.frame.contains(CGPoint(x: r.midX, y: r.midY)) })
                        ?? content.displays.first else { throw Failure("no display") }
                    cfg.sourceRect = CGRect(x: r.minX - d.frame.minX, y: r.minY - d.frame.minY, width: r.width, height: r.height)
                    image = try await SCScreenshotManager.captureImage(contentFilter: SCContentFilter(display: d, excludingWindows: []),
                                                                       configuration: cfg)
                } else {
                    var w = handles[target]
                    if w == nil {
                        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
                        w = content.windows.first(where: { $0.windowID == target })
                        handles[target] = w
                    }
                    guard let w else { throw Failure("window not capturable") }
                    cfg.ignoreShadowsSingleWindow = true
                    let filter = SCContentFilter(desktopIndependentWindow: w)
                    // A small window attached to this one and sticking out (CapCut's EditPilot bubble) is
                    // fitted into the picture too, which shrank it by 2%: clicks near the right edge fell
                    // 30 points short, off the box aimed at (2026-12-24). Then the window's own place on
                    // the screen is asked for. Refused with nothing attached: the plain picture is right.
                    let shown = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
                    if shown.contains(where: { // at any level: the bubble floats above normal windows
                        let b = bounds($0)
                        return ($0[kCGWindowOwnerPID as String] as? pid_t) == win.pid && ($0[kCGWindowNumber as String] as? CGWindowID) != target
                            && b.intersects(r) && !r.contains(b)
                    }) {
                        cfg.sourceRect = r
                        image = try? await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)
                        cfg.sourceRect = .zero
                    }
                    if image == nil { image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg) }
                }
            } catch { failure = error }
            done.signal()
        }
        if done.wait(timeout: .now() + 20) == .timedOut { throw Failure("capture timed out") }
        if let f = failure { throw f }
        guard let img = image else { throw Failure("no image") }
        let rep = NSBitmapImageRep(cgImage: img)
        guard let jpeg = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.7]) else { throw Failure("jpeg") }
        return ["ok": true, "jpeg": jpeg.base64EncodedString(), "w": img.width, "h": img.height, "pw": r.width, "ph": r.height]
    }

    /// An Accessibility walk stops after this long with what it has: Reminders with a long list
    /// took over 25 s and the window's task failed at its start (TimeoutError, 2026-12-21).
    static let walkSeconds: TimeInterval = 8

    /// How deep both walks go. The text walk stopped at 30, the controls walk at 40: the ChatGPT
    /// app's message box was in one and not the other, so text typed into it "did not show" and was
    /// typed again on the real keyboard, which failed the task (2026-12-21).
    static let axDepth = 40

    /// The Accessibility window that is this window: the one with the same frame, not whichever
    /// window of the app has the focus.
    static func axRoot(_ w: Win, _ app: AXUIElement) -> AXUIElement? {
        func attr(_ e: AXUIElement, _ k: String) -> CFTypeRef? {
            var v: CFTypeRef?
            return AXUIElementCopyAttributeValue(e, k as CFString, &v) == .success ? v : nil
        }
        let wins = attr(app, kAXWindowsAttribute) as? [AXUIElement] ?? []
        if let r = try? current(w), let mine = wins.first(where: { e in
            guard let p = attr(e, kAXPositionAttribute) else { return false }
            var pt = CGPoint.zero
            AXValueGetValue(p as! AXValue, .cgPoint, &pt)
            return abs(pt.x - r.minX) < 2 && abs(pt.y - r.minY) < 2
        }) { return mine }
        return attr(app, kAXFocusedWindowAttribute).map { $0 as! AXUIElement } ?? wins.first
    }

    /// Several attributes of one element in one message to its app. One message each made a list
    /// of 60 reminders take over 8 s to read, before every step (2026-12-23). Missing ones are nil.
    static func attrs(_ e: AXUIElement, _ names: [String]) -> [CFTypeRef?] {
        var v: CFArray?
        guard AXUIElementCopyMultipleAttributeValues(e, names as CFArray, AXCopyMultipleAttributeOptions(rawValue: 0), &v) == .success,
              let a = v as? [CFTypeRef], a.count == names.count else { return names.map { _ in nil } }
        return a.map { x in
            if CFGetTypeID(x) == CFNullGetTypeID() { return nil }
            if CFGetTypeID(x) == AXValueGetTypeID(), AXValueGetType(x as! AXValue) == .axError { return nil }
            return x
        }
    }

    /// What names itself without being something the window says.
    static let controls: Set<String> = [kAXButtonRole, kAXCheckBoxRole, kAXRadioButtonRole, kAXPopUpButtonRole, kAXMenuButtonRole,
                                        kAXMenuItemRole, kAXToolbarRole, kAXSliderRole, kAXDisclosureTriangleRole]

    static func axText(_ w: Win, limit: Int, only: Set<String>? = nil) -> String {
        let app = AXUIElementCreateApplication(w.pid)
        AXUIElementSetMessagingTimeout(app, 1.0)
        let deadline = Date().addingTimeInterval(walkSeconds)
        var out: [String] = []
        var count = 0, length = 0
        func walk(_ e: AXUIElement, _ depth: Int) {
            guard depth < axDepth, count < 5000, length < limit, Date() < deadline else { return }
            count += 1
            let got = attrs(e, [kAXValueAttribute, kAXTitleAttribute, kAXDescriptionAttribute, kAXChildrenAttribute, kAXRoleAttribute])
            for v in got.prefix(only.map { $0.contains(got[4] as? String ?? "") } ?? true ? 3 : 0) {
                // Long text kept, cut at 6000: a 500-character cap dropped every paragraph of a long
                // answer (the Claude app's 4-beat script reached Flow as "Stop-motion claymation,
                // about 8 seconds.", 2026-12-21).
                if let s = v as? String, !s.isEmpty {
                    let kept = s.count > 6000 ? String(s.prefix(6000)) : s
                    out.append(kept)
                    length += kept.count
                }
            }
            (got[3] as? [AXUIElement])?.forEach { walk($0, depth + 1) }
        }
        if let root = axRoot(w, app) { walk(root, 0) }
        return String(out.joined(separator: "\n").prefix(limit))
    }

    /// The window's controls with their boxes (window points, from its top-left), from
    /// Accessibility: what the planner aims at. CapCut lists each timeline clip with its exact
    /// box (the planner's trim drag began 16 pt inside a clip's edge, guessing from pixels).
    static func elements(_ w: Win, limit: Int) throws -> [[String: Any]] {
        let r = try current(w)
        let app = AXUIElementCreateApplication(w.pid)
        AXUIElementSetMessagingTimeout(app, 1.0)
        let deadline = Date().addingTimeInterval(walkSeconds)
        func attr(_ e: AXUIElement, _ k: String) -> CFTypeRef? {
            var v: CFTypeRef?
            return AXUIElementCopyAttributeValue(e, k as CFString, &v) == .success ? v : nil
        }
        func frame(_ e: AXUIElement) -> CGRect? {
            guard let p = attr(e, kAXPositionAttribute), let s = attr(e, kAXSizeAttribute) else { return nil }
            var pt = CGPoint.zero, sz = CGSize.zero
            AXValueGetValue(p as! AXValue, .cgPoint, &pt)
            AXValueGetValue(s as! AXValue, .cgSize, &sz)
            return CGRect(origin: pt, size: sz)
        }
        // The AX window that is this window: the one with the same frame.
        let wins = attr(app, kAXWindowsAttribute) as? [AXUIElement] ?? []
        guard let root = wins.first(where: { f in frame(f).map { abs($0.minX - r.minX) < 2 && abs($0.minY - r.minY) < 2 } ?? false })
            ?? wins.first else { return [] }
        var out: [[String: Any]] = []
        var visited = 0
        func walk(_ e: AXUIElement, _ depth: Int) {
            visited += 1
            guard depth < axDepth, visited < 5000, out.count < limit, Date() < deadline else { return }
            let got = attrs(e, [kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXTitleAttribute, kAXDescriptionAttribute,
                                kAXIdentifierAttribute, kAXValueAttribute, kAXEnabledAttribute, kAXChildrenAttribute])
            let role = got[0] as? String ?? ""
            var box: CGRect?
            if let p = got[1], let z = got[2], CFGetTypeID(p) == AXValueGetTypeID(), CFGetTypeID(z) == AXValueGetTypeID() {
                var pt = CGPoint.zero, sz = CGSize.zero
                if AXValueGetValue(p as! AXValue, .cgPoint, &pt), AXValueGetValue(z as! AXValue, .cgSize, &sz) {
                    box = CGRect(origin: pt, size: sz)
                }
            }
            // A row scrolled out of view: nothing in it can be aimed at.
            if role == "AXRow" || role == "AXCell", let f = box, f.width >= 2, f.height >= 2, !f.intersects(r) { return }
            if let f = box, f.width >= 2, f.height >= 2, f.intersects(r),
               f.width * f.height < r.width * r.height * 0.5
            {
                var el: [String: Any] = ["role": role, "x": Int((f.minX - r.minX).rounded()), "y": Int((f.minY - r.minY).rounded()),
                                         "w": Int(f.width.rounded()), "h": Int(f.height.rounded())]
                for (key, i) in [("title", 3), ("label", 4), ("id", 5), ("value", 6)] {
                    if let v = got[i] as? String, !v.isEmpty { el[key] = String(v.prefix(200)) }
                }
                if let en = got[7] as? Bool, !en { el["enabled"] = false }
                if el.count > 5 || role.hasSuffix("Button") || role.hasSuffix("Field") || role == "AXSlider" { out.append(el) }
            }
            (got[8] as? [AXUIElement])?.forEach { walk($0, depth + 1) }
        }
        walk(root, 0)
        return out
    }

    // MARK: acting on it

    static let setWindowLocation: (@convention(c) (CGEvent, CGPoint) -> Void)? = {
        guard let h = dlopen("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics", RTLD_NOW),
              let f = dlsym(h, "CGEventSetWindowLocation") else { return nil }
        return unsafeBitCast(f, to: (@convention(c) (CGEvent, CGPoint) -> Void).self)
    }()

    /// One mouse event for the window at a point in it, posted to its process only.
    static func post(_ w: Win, _ type: NSEvent.EventType, _ p: CGPoint, in r: CGRect, clicks: Int = 1) throws {
        let pressure: Float = [.leftMouseUp, .rightMouseUp, .mouseMoved].contains(type) ? 0 : 1
        guard let e = NSEvent.mouseEvent(with: type, location: NSPoint(x: p.x, y: r.height - p.y), modifierFlags: [],
                                         timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: Int(w.wid), context: nil,
                                         eventNumber: 0, clickCount: clicks, pressure: pressure)?.cgEvent
        else { throw Failure("could not make a \(type) event") }
        e.location = CGPoint(x: r.minX + p.x, y: r.minY + p.y)
        e.setIntegerValueField(CGEventField(rawValue: 91)!, value: Int64(w.wid))
        e.setIntegerValueField(CGEventField(rawValue: 92)!, value: Int64(w.wid))
        e.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
        setWindowLocation?(e, p)
        e.postToPid(w.pid)
    }

    /// The same gesture through the real cursor: it goes there, acts, and comes back.
    /// The app in front now. NSWorkspace's frontmostApplication only updates on a run loop, which
    /// this helper's threads do not run: it stayed on the app in front at launch, so a press
    /// was refused with CapCut in front (2026-12-18). Accessibility answers live.
    /// The app is in front, or a system panel working for it is: the file picker is its own
    /// process, "Open and Save Panel Service (CapCut)", and real keys typed into it were stopped as
    /// going to another app (CapCut's Import, 2026-12-21).
    static func isFront(_ pid: pid_t) -> Bool {
        guard let f = frontPid() else { return false }
        if f == pid { return true }
        guard let front = NSRunningApplication(processIdentifier: f), let mine = NSRunningApplication(processIdentifier: pid),
              let name = mine.localizedName, let frontName = front.localizedName else { return false }
        return (front.bundleIdentifier ?? "").hasPrefix("com.apple.appkit.xpc.") && frontName.hasSuffix("(\(name))")
    }

    static func frontPid() -> pid_t? {
        var v: CFTypeRef?
        if AXUIElementCopyAttributeValue(AXUIElementCreateSystemWide(), kAXFocusedApplicationAttribute as CFString, &v) == .success,
           let el = v
        {
            var pid: pid_t = 0
            if AXUIElementGetPid(el as! AXUIElement, &pid) == .success { return pid }
        }
        // The AX question fails while the app in front is busy answering it (the ChatGPT app just
        // brought forward: "nothing is" in front three times running, 2026-12-18). The window
        // server's order says it as well: the owner of the topmost normal window.
        return topWindowPid()
    }

    /// Another app's window over one of these points of ours ({"points":[[x,y],...]}): an app looks for
    /// a drop's target by what is on top there, so a text dropped on CapCut's timeline under the
    /// Reminders window went nowhere (2026-12-24).
    static func covered(_ w: Win, _ o: [String: Any]) throws -> [String: Any] {
        let r = try current(w)
        let points = (o["points"] as? [[Double]] ?? []).filter { $0.count == 2 }.map { CGPoint(x: r.minX + $0[0], y: r.minY + $0[1]) }
        let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        for info in list where (info[kCGWindowLayer as String] as? Int) == 0 {
            if (info[kCGWindowNumber as String] as? Int) == Int(w.wid) { break } // front to back: the rest is behind
            guard (info[kCGWindowOwnerPID as String] as? pid_t) != w.pid, (info[kCGWindowAlpha as String] as? Double ?? 1) > 0,
                  points.contains(where: { bounds(info).contains($0) }) else { continue }
            return ["ok": true, "by": info[kCGWindowOwnerName as String] as? String ?? "another window"]
        }
        return ["ok": true, "by": ""]
    }

    static func topWindowPid() -> pid_t? {
        guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]]
        else { return nil }
        for w in list where (w[kCGWindowLayer as String] as? Int) == 0 {
            if let b = w[kCGWindowBounds as String] as? [String: Any],
               let wd = b["Width"] as? Double, let ht = b["Height"] as? Double, wd < 50 || ht < 50 { continue }
            if let pid = w[kCGWindowOwnerPID as String] as? pid_t { return pid }
        }
        return nil
    }

    static func frontApp() -> NSRunningApplication? {
        frontPid().flatMap { NSRunningApplication(processIdentifier: $0) }
    }

    /// Bring an app forward the way the Dock does (`open -b`): `activate()` from this background
    /// helper is ignored by macOS (CapCut did not come forward in 2 s, 2026-12-18).
    static func bringForward(_ app: NSRunningApplication?) {
        guard let app else { return }
        if let id = app.bundleIdentifier {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/open")
            p.arguments = ["-b", id]
            if (try? p.run()) != nil { p.waitUntilExit(); return }
        }
        app.activate()
    }

    /// Every real key or click goes through here: posted only while the app it is for is in front,
    /// checked event by event. Checked once at the start, a path being typed went on into VS Code
    /// when the front changed mid-way, and its Return sent it as a message (2026-12-18).
    static func postReal(_ e: CGEvent?, _ pid: pid_t) throws {
        guard let e else { return }
        guard isFront(pid) else {
            let who = frontPid().flatMap { NSRunningApplication(processIdentifier: $0)?.localizedName } ?? "nothing"
            throw Failure("the app is no longer in front (\(who) is): real input stopped")
        }
        e.post(tap: .cghidEventTap)
    }

    static func real(_ w: Win, _ steps: [(CGEventType, CGPoint, Int)], scroll: (Int32, Int32)? = nil) throws {
        let home = CGEvent(source: nil)?.location ?? .zero
        let front = frontApp()
        var held: (CGEventType, CGPoint)? // a button pressed and not yet released
        defer {
            // Cut off mid-drag: release the button anyway, or it stays held down for you.
            if let (up, p) = held, let e = CGEvent(mouseEventSource: nil, mouseType: up, mouseCursorPosition: p,
                                                   mouseButton: up == .rightMouseUp ? .right : .left)
            {
                e.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
                e.post(tap: .cghidEventTap)
            }
            CGWarpMouseCursorPosition(home)
            // In a dialog's session the app stays in front: given back after each click, the next
            // look showed VS Code instead of CapCut's update dialog (2026-12-21).
            if let f = front, f.processIdentifier != w.pid, !heldInFront(w.pid) { bringForward(f) }
        }
        // A click on a background app's window is spent bringing it forward: forward first.
        if front?.processIdentifier != w.pid {
            bringForward(NSRunningApplication(processIdentifier: w.pid))
            for _ in 0 ..< 50 where !isFront(w.pid) {
                usleep(20000)
            }
        }
        let src = CGEventSource(stateID: .privateState)
        if let (dy, dx) = scroll, let p = steps.first?.1 {
            CGWarpMouseCursorPosition(p)
            usleep(30000)
            let e = CGEvent(scrollWheelEvent2Source: src, units: .pixel, wheelCount: 2, wheel1: dy, wheel2: dx, wheel3: 0)
            e?.location = p
            e?.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
            try postReal(e, w.pid)
            usleep(60000)
            return
        }
        for (type, p, clicks) in steps {
            let button: CGMouseButton = [.rightMouseDown, .rightMouseUp].contains(type) ? .right : .left
            guard let e = CGEvent(mouseEventSource: src, mouseType: type, mouseCursorPosition: p, mouseButton: button) else { continue }
            e.setIntegerValueField(.mouseEventClickState, value: Int64(clicks))
            e.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
            try postReal(e, w.pid)
            switch type {
            case .leftMouseDown: held = (.leftMouseUp, p)
            case .rightMouseDown: held = (.rightMouseUp, p)
            case .leftMouseDragged: held = (.leftMouseUp, p)
            case .leftMouseUp, .rightMouseUp: held = nil
            default: break
            }
            usleep(type == .leftMouseDragged ? 16000 : 40000)
        }
        usleep(60000)
    }

    static func mouse(_ w: Win, _ o: [String: Any]) throws {
        let r = try current(w)
        let p = CGPoint(x: o["x"] as? Double ?? 0, y: o["y"] as? Double ?? 0)
        let q = CGPoint(x: o["x2"] as? Double ?? p.x, y: o["y2"] as? Double ?? p.y)
        let kind = o["kind"] as? String ?? "click"
        let screen = { (pt: CGPoint) in CGPoint(x: r.minX + pt.x, y: r.minY + pt.y) }
        let steps = max(4, min(60, Int(hypot(q.x - p.x, q.y - p.y) / 12)))
        let along = { (i: Int) in CGPoint(x: p.x + (q.x - p.x) * CGFloat(i) / CGFloat(steps), y: p.y + (q.y - p.y) * CGFloat(i) / CGFloat(steps)) }
        if o["real"] as? Bool == true {
            switch kind {
            case "click", "double":
                var s: [(CGEventType, CGPoint, Int)] = [(.mouseMoved, screen(p), 0)]
                for c in 1 ... (kind == "double" ? 2 : 1) {
                    s += [(.leftMouseDown, screen(p), c), (.leftMouseUp, screen(p), c)]
                }
                try real(w, s)
            case "right": try real(w, [(.mouseMoved, screen(p), 0), (.rightMouseDown, screen(p), 1), (.rightMouseUp, screen(p), 1)])
            case "move": try real(w, [(.mouseMoved, screen(p), 0)])
            case "drag":
                var s: [(CGEventType, CGPoint, Int)] = [(.mouseMoved, screen(p), 0), (.leftMouseDown, screen(p), 1)]
                for i in 1 ... steps {
                    s.append((.leftMouseDragged, screen(along(i)), 1))
                }
                s.append((.leftMouseUp, screen(q), 1))
                try real(w, s)
            case "scroll":
                try real(w, [(.mouseMoved, screen(p), 0)], scroll: (Int32(o["dy"] as? Double ?? 0), Int32(o["dx"] as? Double ?? 0)))
            default: throw Failure("unknown mouse kind \(kind)")
            }
            return
        }
        switch kind {
        case "click", "double":
            try post(w, .mouseMoved, p, in: r)
            for c in 1 ... (kind == "double" ? 2 : 1) {
                try post(w, .leftMouseDown, p, in: r, clicks: c)
                usleep(30000)
                try post(w, .leftMouseUp, p, in: r, clicks: c)
                usleep(40000)
            }
        case "right":
            try post(w, .rightMouseDown, p, in: r)
            usleep(30000)
            try post(w, .rightMouseUp, p, in: r)
        case "move":
            try post(w, .mouseMoved, p, in: r)
        case "drag":
            try post(w, .mouseMoved, p, in: r)
            usleep(20000)
            try post(w, .leftMouseDown, p, in: r)
            usleep(60000)
            for i in 1 ... steps {
                try post(w, .leftMouseDragged, along(i), in: r)
                usleep(16000)
            }
            usleep(60000)
            try post(w, .leftMouseUp, q, in: r)
        case "scroll":
            guard let e = CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 2,
                                  wheel1: Int32(o["dy"] as? Double ?? 0), wheel2: Int32(o["dx"] as? Double ?? 0), wheel3: 0)
            else { throw Failure("scroll") }
            e.location = screen(p)
            e.setIntegerValueField(CGEventField(rawValue: 91)!, value: Int64(w.wid))
            e.setIntegerValueField(CGEventField(rawValue: 92)!, value: Int64(w.wid))
            setWindowLocation?(e, p)
            e.postToPid(w.pid)
        default:
            throw Failure("unknown mouse kind \(kind)")
        }
        usleep(30000)
    }

    static let modifiers: [String: CGEventFlags] = [
        "cmd": .maskCommand, "command": .maskCommand, "shift": .maskShift, "alt": .maskAlternate,
        "option": .maskAlternate, "opt": .maskAlternate, "ctrl": .maskControl, "control": .maskControl, "fn": .maskSecondaryFn,
    ]

    /// A chord (["cmd", "="]) to the app's key window only.
    static func keyStroke(_ names: [String], pid: pid_t) throws {
        var flags: CGEventFlags = []
        var mains: [String] = []
        for n in names.map({ $0.lowercased() }) {
            if let f = modifiers[n] { flags.insert(f) } else { mains.append(n) }
        }
        for k in mains {
            guard let stroke = KeyboardLayout.shared.resolveStroke(k == "backspace" ? "delete" : k) else { throw Failure("unknown key \(k)") }
            for down in [true, false] {
                guard let e = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(stroke.code), keyDown: down) else { continue }
                e.flags = CGEventFlags(rawValue: flags.rawValue | stroke.flags)
                e.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
                try postReal(e, pid)
                usleep(12000)
            }
        }
    }

    static func keys(_ w: Win, _ names: [String], real: Bool = false) throws {
        let front = real ? frontApp() : nil
        // Put the front app back however this ends, a refused press included (CapCut came forward
        // late and stayed in front, 2026-12-18).
        defer {
            if real, let f = front, f.processIdentifier != w.pid, !heldInFront(w.pid) { usleep(60000); bringForward(f) }
        }
        if real {
            // The fallback: CapCut ignores Delete and cmd+z sent to it in the background. Bring the
            // app forward, press, put the front app back. Never press unless it really is in front:
            // a key must not land in whatever app you are in.
            if front?.processIdentifier != w.pid {
                bringForward(NSRunningApplication(processIdentifier: w.pid))
                // CapCut takes up to about a second to come forward.
                for _ in 0 ..< 100 where !isFront(w.pid) {
                    usleep(20000)
                }
            }
            guard isFront(w.pid) else {
                throw Failure("\(w.app) did not come to the front: key not pressed")
            }
            usleep(120_000)
        }
        var flags: CGEventFlags = []
        var mains: [String] = []
        for n in names.map({ $0.lowercased() }) {
            if let f = modifiers[n] { flags.insert(f) } else { mains.append(n) }
        }
        for k in mains {
            guard let stroke = KeyboardLayout.shared.resolveStroke(k == "backspace" ? "delete" : k) else { throw Failure("unknown key \(k)") }
            for down in [true, false] {
                guard let e = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(stroke.code), keyDown: down) else { continue }
                e.flags = CGEventFlags(rawValue: flags.rawValue | stroke.flags)
                e.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
                if real { try postReal(e, w.pid) } else { e.postToPid(w.pid) }
                usleep(12000)
            }
        }
    }

    /// The unshifted key for each shifted symbol (US layout; the event also carries the character).
    static let shiftedSymbols: [Character: String] = [
        "~": "`", "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
        "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\", ":": ";", "\"": "'", "<": ",", ">": ".", "?": "/",
    ]

    /// `real`: typed on the real keyboard, into the app in front, which must be this one (the
    /// caller brought it forward): a system file picker takes no keys sent in the background.
    static func text(_ w: Win, _ s: String, real: Bool = false) throws {
        // Asked a few times: the app just brought forward can take a moment to answer as the
        // front one (ChatGPT, 2026-12-21).
        if real, !(0..<5).contains(where: { i in
            if i > 0 { usleep(100_000) }
            return isFront(w.pid)
        }) {
            let f = frontPid()
            let name = f.flatMap { NSRunningApplication(processIdentifier: $0)?.localizedName } ?? "nothing"
            throw Failure("\(w.app) is not in front (\(name) is): nothing typed")
        }
        for ch in s {
            if ch == "\n" {
                if real {
                    try keyStroke(["return"], pid: w.pid)
                } else {
                    try? keys(w, ["return"])
                }
                continue
            }
            // On the real keyboard, each character as the key that types it: a system file picker
            // ignored unicode-string key events (its "Go to" box kept the old path).
            // The layout lookup is by the unshifted character: a capital or a shifted symbol needs
            // Shift added, or "~/Movies/MyClips" came out as "/movies/myclips".
            var base = String(ch), shift = false
            if ch.isUppercase, ch.isLetter {
                base = base.lowercased(); shift = true
            } else if let b = shiftedSymbols[ch] {
                base = b; shift = true
            }
            if real, let stroke = KeyboardLayout.shared.resolveStroke(base) {
                let units = Array(String(ch).utf16)
                for down in [true, false] {
                    guard let e = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(stroke.code), keyDown: down) else { continue }
                    e.flags = CGEventFlags(rawValue: stroke.flags | (shift ? CGEventFlags.maskShift.rawValue : 0))
                    units.withUnsafeBufferPointer { e.keyboardSetUnicodeString(stringLength: units.count, unicodeString: $0.baseAddress) }
                    e.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
                    try postReal(e, w.pid)
                    usleep(8000)
                }
                continue
            }
            // In the background too, each character as its own key: sent as the "a" key carrying
            // another letter, Reminders dropped some ("and pay" came out "Nd pay", 2026-12-18).
            let stroke = KeyboardLayout.shared.resolveStroke(base)
            let units = Array(String(ch).utf16)
            for down in [true, false] {
                guard let e = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(stroke?.code ?? 0), keyDown: down) else { continue }
                if let stroke { e.flags = CGEventFlags(rawValue: stroke.flags | (shift ? CGEventFlags.maskShift.rawValue : 0)) }
                units.withUnsafeBufferPointer { e.keyboardSetUnicodeString(stringLength: units.count, unicodeString: $0.baseAddress) }
                e.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
                if real { try postReal(e, w.pid) } else { e.postToPid(w.pid) }
                usleep(12000)
            }
        }
    }
}
