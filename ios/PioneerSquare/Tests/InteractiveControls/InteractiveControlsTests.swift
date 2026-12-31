import XCTest

final class InteractiveControlsTests: XCTestCase {
    @MainActor
    private func open(_ scenario: String) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchEnvironment["CONTROLS_SCENARIO"] = scenario
        app.launch()
        XCTAssertTrue(
            app.staticTexts["Interactive session"].firstMatch.waitForExistence(timeout: 15))
        app.staticTexts["Interactive fixture"].firstMatch.tap()
        let stream = app.buttons["Interactive session"]
        XCTAssertTrue(stream.waitForExistence(timeout: 10))
        stream.tap()
        let controls = app.buttons["interactive-task-controls"]
        XCTAssertTrue(controls.waitForExistence(timeout: 10))
        controls.tap()
        XCTAssertTrue(app.navigationBars["Task controls"].waitForExistence(timeout: 10))
        return app
    }

    @MainActor
    private func capture(_ app: XCUIApplication, _ name: String) {
        let screenshot = XCTAttachment(screenshot: app.screenshot())
        screenshot.name = name
        screenshot.lifetime = .keepAlways
        add(screenshot)
    }

    @MainActor
    func testWorkingMessageAndCancellation() {
        let app = open("working")
        XCTAssertFalse(app.collectionViews.buttons["Send message"].isEnabled)
        XCTAssertTrue(app.buttons["Close session"].exists)
        capture(app, "ios-interactive-working")
        let input = app.collectionViews.textFields.firstMatch
        input.tap()
        input.typeText("Fixture instructions")
        app.buttons["Done"].tap()
        XCTAssertEqual(app.textFields.firstMatch.value as? String, "Fixture instructions")
        app.buttons["Pause display"].tap()
        app.buttons["interactive-task-controls"].tap()
        XCTAssertEqual(input.value as? String, "Fixture instructions")
        app.collectionViews.buttons["Send message"].tap()
        XCTAssertTrue(app.staticTexts["Request accepted."].waitForExistence(timeout: 10))
        XCTAssertEqual(input.value as? String, "Message the worker…")
        app.buttons["Close session"].tap()
        XCTAssertTrue(app.alerts.firstMatch.waitForExistence(timeout: 5))
        capture(app, "ios-interactive-confirmation")
        app.alerts.buttons["Keep task"].tap()
        XCTAssertTrue(app.buttons["Close session"].exists)
        app.buttons["Close session"].tap()
        app.alerts.buttons["Cancel task"].tap()
        XCTAssertTrue(app.staticTexts["Task cancelled"].waitForExistence(timeout: 10))
    }

    @MainActor
    func testPausedResumeAndStateChange() {
        let app = open("paused")
        XCTAssertTrue(app.buttons["Resume session"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.buttons["Resume session"].isEnabled)
        XCTAssertTrue(app.buttons["Mark done"].exists)
        XCTAssertFalse(app.buttons["Send message"].exists)
        capture(app, "ios-interactive-paused")
        app.textFields.firstMatch.tap()
        app.textFields.firstMatch.typeText("Fixture instructions")
        app.buttons["Resume session"].tap()
        XCTAssertTrue(app.buttons["Send message"].waitForExistence(timeout: 10))
        XCTAssertFalse(app.buttons["Resume session"].exists)
        capture(app, "ios-interactive-resumed")
    }

    @MainActor
    func testDisconnectedWorker() {
        let app = open("disconnected")
        XCTAssertTrue(app.buttons["Mark done"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.buttons["Resume session"].exists)
        XCTAssertFalse(app.buttons["Send message"].exists)
        app.buttons["Mark done"].tap()
        let noControls = app.staticTexts.matching(
            NSPredicate(format: "label BEGINSWITH 'No controls available.'")
        ).firstMatch
        XCTAssertTrue(noControls.waitForExistence(timeout: 10))
        capture(app, "ios-interactive-completed")
    }

    @MainActor
    func testViewer() {
        let app = open("viewer")
        let noControls = app.staticTexts.matching(
            NSPredicate(format: "label BEGINSWITH 'No controls available.'")
        ).firstMatch
        XCTAssertTrue(noControls.waitForExistence(timeout: 10))
        XCTAssertFalse(app.buttons["Close session"].exists)
        capture(app, "ios-interactive-viewer")
    }

    @MainActor
    func testRefreshControls() {
        let app = open("failure")
        let refresh = app.buttons["Refresh task controls"]
        XCTAssertTrue(refresh.waitForExistence(timeout: 10))
        capture(app, "ios-interactive-unavailable")
        refresh.tap()
        XCTAssertTrue(app.buttons["Close session"].waitForExistence(timeout: 10))
    }
}
