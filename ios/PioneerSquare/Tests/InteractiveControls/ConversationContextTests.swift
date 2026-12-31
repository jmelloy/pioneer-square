import XCTest

final class ConversationContextTests: XCTestCase {
    @MainActor
    private func launch(_ scenario: String, largeText: Bool = false) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchEnvironment["CONTROLS_SCENARIO"] = scenario
        if largeText {
            app.launchArguments = [
                "-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryAccessibilityXXXL",
            ]
        }
        app.launch()
        return app
    }

    @MainActor
    private func openContext(_ app: XCUIApplication) {
        let context = app.buttons["Conversation context"]
        XCTAssertTrue(context.waitForExistence(timeout: 15))
        context.tap()
        XCTAssertTrue(app.navigationBars["Conversation context"].waitForExistence(timeout: 5))
        // Expand the medium sheet so the form has room at larger text sizes too.
        app.navigationBars["Conversation context"].swipeUp()
    }

    @MainActor
    func testUsageDetailsAndDraftSurviveDismissal() {
        let app = launch("context")
        let draft = app.textFields["Message the Foreman"]
        XCTAssertTrue(draft.waitForExistence(timeout: 15))
        draft.tap()
        draft.typeText("Retained draft")
        openContext(app)
        XCTAssertTrue(app.staticTexts["Context fixture"].firstMatch.exists)
        XCTAssertTrue(app.staticTexts["42"].exists)
        XCTAssertTrue(app.staticTexts["Active"].exists)
        XCTAssertTrue(app.staticTexts["Input tokens"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts["1,234"].exists)
        XCTAssertTrue(app.staticTexts["Output tokens"].exists)
        XCTAssertTrue(app.staticTexts["Cache read tokens"].exists)
        XCTAssertTrue(app.staticTexts["Cache write tokens"].exists)
        XCTAssertTrue(app.staticTexts["Unavailable · pricing missing or usage incomplete"].exists)
        app.swipeUp()
        XCTAssertTrue(app.staticTexts["Usage incomplete · totals may increase."].exists)
        XCTAssertTrue(app.buttons["Manage Foreman check-in"].exists)
        let screenshot = XCTAttachment(screenshot: app.screenshot())
        screenshot.name = "ios-conversation-context"
        screenshot.lifetime = .keepAlways
        add(screenshot)
        app.buttons["Manage Foreman check-in"].tap()
        XCTAssertTrue(app.navigationBars["Foreman check-in"].waitForExistence(timeout: 5))
        app.buttons["Close"].tap()
        app.buttons["Done"].tap()
        XCTAssertEqual(draft.value as? String, "Retained draft")
        XCTAssertFalse(app.staticTexts["Input tokens"].exists)
    }

    @MainActor
    func testLoading() {
        let app = launch("context-loading")
        openContext(app)
        XCTAssertTrue(app.staticTexts["Loading conversation"].exists)
        XCTAssertTrue(app.staticTexts["Loading usage"].exists)
        XCTAssertTrue(app.staticTexts["Context fixture"].firstMatch.waitForExistence(timeout: 10))
        XCTAssertTrue(app.staticTexts["Input tokens"].waitForExistence(timeout: 10))
    }

    @MainActor
    func testUnavailableAndRetry() {
        let app = launch("context-failure")
        openContext(app)
        let retry = app.buttons["Retry conversation"]
        XCTAssertTrue(retry.waitForExistence(timeout: 5))
        retry.tap()
        XCTAssertTrue(app.staticTexts["Context fixture"].firstMatch.waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts["Couldn’t load usage. No total is available."].exists)
        app.buttons["Retry usage"].tap()
        XCTAssertTrue(app.staticTexts["Input tokens"].waitForExistence(timeout: 5))
    }

    @MainActor
    func testReadOnlyConversation() {
        let app = launch("context-viewer")
        openContext(app)
        XCTAssertTrue(app.staticTexts["another-user"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts["Input tokens"].waitForExistence(timeout: 5))
        app.swipeUp()
        XCTAssertTrue(app.staticTexts["None scheduled"].exists)
        XCTAssertFalse(app.buttons["Manage Foreman check-in"].exists)
    }

    @MainActor
    func testLargeText() {
        let app = launch("context", largeText: true)
        openContext(app)
        for _ in 0..<5 {
            if app.staticTexts["Input tokens"].isHittable { break }
            app.swipeUp()
        }
        XCTAssertTrue(app.staticTexts["Input tokens"].isHittable)
        XCTAssertTrue(app.buttons["Done"].isHittable)
    }

    @MainActor
    func testNewConversationHasNoContext() {
        let app = launch("context-new")
        XCTAssertTrue(app.textFields["Message the Foreman"].waitForExistence(timeout: 15))
        XCTAssertFalse(app.buttons["Conversation context"].exists)
    }
}
