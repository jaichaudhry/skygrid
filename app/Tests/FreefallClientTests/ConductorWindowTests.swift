import CoreGraphics
@testable import FreefallClient
import Testing

struct ConductorWindowTests {
    /// While an action runs, a pointer resting over the window waits outside it, on its display.
    @Test func thePointerWaitsOutsideTheWindow() throws {
        let display = CGRect(x: 0, y: 0, width: 1728, height: 1117)
        let window = CGRect(x: 0, y: 33, width: 1728, height: 1084)
        let spot = try #require(ConductorWindow.asideSpot(over: window, display: display))
        #expect(!window.contains(spot))
        #expect(display.contains(spot))
        #expect(spot.x > 100) // not a screen corner: those can trigger things
        #expect(ConductorWindow.asideSpot(over: display, display: display) == nil) // full screen: no room
    }

    /// Modal alerts sit on their own layer above normal windows; floating tips are not worked.
    @Test func modalAlertsAreWorkable() {
        #expect(ConductorWindow.isWorkable(0))
        #expect(ConductorWindow.isWorkable(8))
        #expect(!ConductorWindow.isWorkable(3))
        #expect(!ConductorWindow.isWorkable(nil))
    }
}
