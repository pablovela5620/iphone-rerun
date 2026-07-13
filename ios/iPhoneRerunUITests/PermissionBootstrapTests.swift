import XCTest

/// Launches the app and auto-taps the one-time camera and local-network
/// permission alerts from springboard, so no human touches the phone.
final class PermissionBootstrapTests: XCTestCase {
    @MainActor
    func testBootstrapReadyWithAutoGrantedPermissions() throws {
        let app = XCUIApplication()
        app.launch()

        let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        let allowLabels = ["Allow", "OK", "Allow While Using App", "Allow Full Access"]
        let ready = app.staticTexts["bootstrap-ready"]
        let failed = app.staticTexts["bootstrap-failed"]

        let deadline = Date().addingTimeInterval(120)
        while Date() < deadline {
            if ready.exists || failed.exists { break }
            var tappedThisPass = false
            for label in allowLabels {
                let button = springboard.buttons[label]
                if button.exists {
                    button.tap()
                    tappedThisPass = true
                    break
                }
            }
            if !tappedThisPass {
                RunLoop.current.run(until: Date().addingTimeInterval(1))
            }
        }

        if failed.exists {
            XCTFail("bootstrap reported FAILED — see idevicesyslog for details")
        }
        XCTAssertTrue(ready.waitForExistence(timeout: 10), "bootstrap never reached READY")
    }
}
