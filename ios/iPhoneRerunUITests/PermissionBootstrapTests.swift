import XCTest

/// Launches the app, auto-taps any permission alerts (normally none — grants
/// persist for this bundle ID), and waits for live streaming to begin.
/// Note: UI testing over Wi-Fi pairing is flaky on this setup; the primary
/// verification loop is coordinator-side. This test is for USB/CI use.
final class PermissionBootstrapTests: XCTestCase {
    @MainActor
    func testReachesStreamingState() throws {
        let app = XCUIApplication()
        app.launch()

        let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        let allowLabels = ["Allow", "OK", "Allow While Using App", "Allow Full Access"]
        let streaming = app.staticTexts["stream-active"]

        let deadline = Date().addingTimeInterval(90)
        while Date() < deadline {
            if streaming.exists { break }
            var tapped = false
            for label in allowLabels {
                let button = springboard.buttons[label]
                if button.exists {
                    button.tap()
                    tapped = true
                    break
                }
            }
            if !tapped {
                RunLoop.current.run(until: Date().addingTimeInterval(1))
            }
        }
        XCTAssertTrue(streaming.waitForExistence(timeout: 10), "app never reached streaming state")
    }
}
