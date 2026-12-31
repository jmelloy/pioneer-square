import XCTest

final class ConversationContextTests: XCTestCase {
    @MainActor
    private func launch(_ scenario: String, largeText: Bool = false) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchEnvironment["CONTROLS_SCENARIO"] = scenario
        app.launchArguments = [
            "-UIPreferredContentSizeCategoryName",
            largeText ? "UICTContentSizeCategoryAccessibilityXXXL" : "UICTContentSizeCategoryL",
        ]
        app.launch()
        return app
    }

    @MainActor
    private func openContext(_ app: XCUIApplication) {
        let context = app.buttons["Conversation context"]
        XCTAssertTrue(context.waitForExistence(timeout: 15))
        context.tap()
        XCTAssertTrue(app.navigationBars["Conversation context"].waitForExistence(timeout: 5))
    }

    @MainActor
    private func text(_ value: String, in app: XCUIApplication) -> XCUIElement {
        app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", value)).firstMatch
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
        XCTAssertTrue(text("42", in: app).exists)
        XCTAssertTrue(text("Active", in: app).exists)
        XCTAssertTrue(app.staticTexts["Input tokens"].waitForExistence(timeout: 5))
        XCTAssertTrue(text("1,234", in: app).exists)
        XCTAssertTrue(app.staticTexts["Output tokens"].exists)
        XCTAssertTrue(app.staticTexts["Cache read tokens"].exists)
        XCTAssertTrue(app.staticTexts["Cache write tokens"].exists)
        XCTAssertTrue(
            text("Unavailable · pricing missing or usage incomplete", in: app).exists,
            app.debugDescription)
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
        XCTAssertTrue(text("another-user", in: app).waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts["Input tokens"].waitForExistence(timeout: 5))
        app.swipeUp()
        XCTAssertTrue(app.staticTexts["None scheduled"].exists)
        XCTAssertFalse(app.buttons["Manage Foreman check-in"].exists)
    }

    @MainActor
    func testLargeText() {
        let app = launch("context", largeText: true)
        openContext(app)
        let input = text("Input tokens", in: app)
        let form = app.collectionViews.firstMatch
        // Short drags avoid skipping the target row on smaller iPhones at large text sizes.
        for _ in 0..<28 {
            if input.exists && input.isHittable { break }
            form.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.75))
                .press(forDuration: 0.05, thenDragTo:
                    form.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.6)))
        }
        XCTAssertTrue(input.exists && input.isHittable, app.debugDescription)
        XCTAssertTrue(app.buttons["Done"].isHittable)
    }

    @MainActor
    func testNewConversationHasNoContext() {
        let app = launch("context-new")
        XCTAssertTrue(app.textFields["Message the Foreman"].waitForExistence(timeout: 15))
        XCTAssertFalse(app.buttons["Conversation context"].exists)
    }
}
