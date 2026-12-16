import XCTest

final class KeyboardTests: XCTestCase {
    @MainActor
    func testDismissDecimalPadAndKeepLimit() {
        let app = XCUIApplication()
        app.launch()
        let limit = app.textFields["最终大小上限（MiB）"]
        XCTAssertTrue(limit.waitForExistence(timeout: 12))
        if !limit.isHittable { app.swipeUp() }
        limit.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        limit.typeText("2")
        let edited = limit.value as? String
        XCTAssertTrue(edited?.contains("2") == true)
        let done = app.buttons["完成"].firstMatch
        XCTAssertTrue(done.waitForExistence(timeout: 3))
        done.tap()
        let dismissed = NSPredicate(format: "exists == false")
        let noButton = expectation(for: dismissed, evaluatedWith: done)
        let noKeyboard = expectation(for: dismissed, evaluatedWith: app.keyboards.firstMatch)
        wait(for: [noButton, noKeyboard], timeout: 4)
        XCTAssertEqual(limit.value as? String, edited)
        XCTAssertTrue(app.buttons["开始处理"].exists)
    }
}
