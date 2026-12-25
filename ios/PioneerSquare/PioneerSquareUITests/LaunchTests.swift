import XCTest

final class LaunchTests: XCTestCase {
    @MainActor
    func testSignedOutNavigation() {
        let app = XCUIApplication()
        app.launchEnvironment["PIONEER_BACKEND_URL"] = "https://ui-tests.invalid"
        app.launch()

        let signIn = app.buttons["Go to sign-in"]
        XCTAssertTrue(signIn.waitForExistence(timeout: 10))
        signIn.tap()
        XCTAssertTrue(app.buttons["Sign in with GitHub"].waitForExistence(timeout: 5))
        app.tabBars.buttons["Work"].tap()
        XCTAssertTrue(signIn.waitForExistence(timeout: 5))
        XCTAssertTrue(app.tabBars.buttons["Work"].isSelected)
    }

    @MainActor
    func testNetworkDiagnostics() {
        let app = XCUIApplication()
        app.launchEnvironment["PIONEER_BACKEND_URL"] = "https://ui-tests.invalid"
        app.launch()
        app.tabBars.buttons["More"].tap()
        app.buttons["Server details"].tap()
        app.buttons["Check connection"].tap()
        let failure = app.staticTexts.matching(
            NSPredicate(format: "label CONTAINS 'Could not read the server'"))
        XCTAssertTrue(failure.firstMatch.waitForExistence(timeout: 15))
        app.navigationBars.buttons["More"].tap()
        app.buttons["Network diagnostics"].tap()
        XCTAssertTrue(app.staticTexts["GET ui-tests.invalid/.well-known/agent-card.json"].exists)
        let screenshot = XCTAttachment(screenshot: app.screenshot())
        screenshot.name = "Network diagnostics"
        screenshot.lifetime = .keepAlways
        add(screenshot)
        app.buttons["Clear"].tap()
        XCTAssertTrue(app.staticTexts["No network calls"].exists)
    }

    @MainActor
    func testInvalidBackendShowsConfigurationError() {
        let app = XCUIApplication()
        app.launchEnvironment["PIONEER_BACKEND_URL"] = "http://ui-tests.invalid"
        app.launch()

        let error = app.staticTexts.matching(NSPredicate(format: "label CONTAINS 'PIONEER_BACKEND_URL'"))
        XCTAssertTrue(error.firstMatch.waitForExistence(timeout: 10))
        XCTAssertFalse(app.tabBars.firstMatch.exists)
    }
}
