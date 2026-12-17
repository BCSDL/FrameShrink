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
        // On a loaded runner a single snapshot of the software keyboard can
        // take several seconds. Give each independent assertion its own budget.
        XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: 15))
        XCTAssertTrue(done.waitForNonExistence(timeout: 15))
        XCTAssertEqual(limit.value as? String, edited)
        let start = app.buttons["开始处理"]
        if !start.exists { app.swipeUp() }
        XCTAssertTrue(start.waitForExistence(timeout: 6))
    }
}
