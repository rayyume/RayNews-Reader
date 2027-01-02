import XCTest

@MainActor
final class ReaderUITests: XCTestCase {
    private let app = XCUIApplication()

    override func setUpWithError() throws {
        try XCTSkipUnless(ProcessInfo.processInfo.environment["RAYNEWS_LOCAL_FIXTURES"] == "1")
        continueAfterFailure = false
    }

    private func screenshot(_ name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    private func field(_ id: String, value: String, secure: Bool = false) {
        let input = secure ? app.secureTextFields[id] : app.textFields[id]
        XCTAssertTrue(input.waitForExistence(timeout: 12), id)
        input.tap()
        input.typeText(value)
    }

    private func tap(_ element: XCUIElement, timeout: TimeInterval = 12,
                     file: StaticString = #filePath, line: UInt = #line) {
        XCTAssertTrue(element.waitForExistence(timeout: timeout), "\(element)", file: file, line: line)
        element.tap()
    }

    private func launchPublic(_ extra: [String] = [], returnToTop: Bool = false) {
        app.launchArguments = ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN",
                               "-newsSite", "https://localhost:18444"] + extra
        app.launch()
        // Each test can start after a previous run saved a scrolled feed.
        // Return to the first item without disabling article progress.
        if returnToTop { tap(app.buttons["home"], timeout: 20) }
        XCTAssertTrue(app.buttons["article-75"].firstMatch.waitForExistence(timeout: 25))
    }

    func testPublicPosterPreview() {
        launchPublic(["-restoreReading", "NO"])
        tap(app.buttons["article-75"].firstMatch)
        tap(app.navigationBars.buttons["分享"])
        tap(app.buttons["生成分享图"])
        XCTAssertTrue(app.buttons["保存图片"].waitForExistence(timeout: 10))
        XCTAssertTrue(app.buttons["分享图片"].exists)
        screenshot("ShareCard")
        tap(app.buttons["完成"])
        XCTAssertTrue(app.navigationBars.buttons["分享"].waitForExistence(timeout: 8))
    }

    func testAccessiblePublicReading() {
        launchPublic(["-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryAccessibilityL",
                      "-restoreReading", "NO"])
        screenshot("LargeText")
        for id in ["home", "每日总结", "通知", "分类与来源"] {
            XCTAssertTrue(app.buttons[id].isHittable, id)
        }
        let item = app.buttons["article-75"].firstMatch
        XCTAssertTrue(item.isHittable)
        tap(item)
        XCTAssertTrue(app.staticTexts["站点 B · 测试新闻 75"].firstMatch.waitForExistence(timeout: 12))
        XCTAssertTrue(app.navigationBars.buttons["阅读设置"].isHittable)
        screenshot("LargeArticle")
        XCTAssertFalse(app.buttons["翻译"].exists)
        XCTAssertFalse(app.buttons["朗读"].exists)
    }

    private func visibleParagraphs() -> [String] {
        // The navigation bar hides while scrolling and reappears on relaunch.
        // Compare the first full paragraph below the actual visible chrome.
        let window = app.windows.firstMatch.frame
        let navigation = app.navigationBars.firstMatch
        let top = navigation.exists ? max(64, navigation.frame.maxY) : 64
        let screen = window.insetBy(dx: 10, dy: 0).intersection(
            CGRect(x: 0, y: top, width: window.width, height: window.height - top - 44)
        )
        return app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "第 ")).allElementsBoundByIndex
            .filter { screen.contains($0.frame) }.map(\.label)
    }

    func testGuestReadingProgressAfterRelaunch() {
        launchPublic(["-articleSize", "18"], returnToTop: true)
        tap(app.buttons["article-71"].firstMatch)
        let first = app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", "第 1 段")).firstMatch
        if !app.staticTexts["站点 B · 测试新闻 71"].firstMatch.isHittable {
            for _ in 0..<4 where !first.isHittable { app.swipeDown() }
        }
        XCTAssertTrue(first.waitForExistence(timeout: 12))
        for _ in 0..<3 { app.swipeUp(velocity: .slow) }
        screenshot("ProgressBefore")
        let before = visibleParagraphs()
        XCTAssertFalse(before.isEmpty)
        XCTAssertFalse(before.contains { $0.hasPrefix("第 1 段") })
        XCUIDevice.shared.press(.home)
        app.terminate()
        launchPublic(["-articleSize", "24"])
        tap(app.buttons["article-71"].firstMatch)
        let anchor = app.staticTexts[before[0]].firstMatch
        XCTAssertTrue(anchor.waitForExistence(timeout: 12))
        screenshot("ProgressAfter")
        let after = visibleParagraphs()
        XCTAssertEqual(after.first, before.first)
    }

    func testCategoryBarShowsAllAndFourUntilSwiped() {
        launchPublic(["-restoreReading", "NO"])
        let bar = app.scrollViews["categories"].firstMatch
        XCTAssertTrue(bar.waitForExistence(timeout: 10))
        let fourth = bar.buttons["其他信息"]
        let fifth = bar.buttons["待分类"]
        XCTAssertTrue(fourth.waitForExistence(timeout: 12))
        let bounds = bar.frame
        func checkFirstPage() {
            let all = bar.buttons["全部"].frame
            let first = bar.buttons["政经新闻"].frame
            XCTAssertGreaterThanOrEqual(all.width, 44)
            XCTAssertEqual(first.width - all.width, 30, accuracy: 6)
            for title in ["全部", "政经新闻", "科技动态", "商业聚焦", "其他信息"] {
                let button = bar.buttons[title]
                XCTAssertTrue(button.isHittable, title)
                XCTAssertGreaterThanOrEqual(button.frame.minX, bounds.minX - 1, title)
                XCTAssertLessThanOrEqual(button.frame.maxX, bounds.maxX + 1, title)
            }
            if fifth.exists {
                XCTAssertGreaterThanOrEqual(fifth.frame.minX, bounds.maxX - 1)
                XCTAssertFalse(fifth.isHittable)
            }
        }
        screenshot("FirstCategories")
        checkFirstPage()
        fourth.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
        XCTAssertTrue(fourth.wait(for: \.isSelected, toEqual: true, timeout: 5))
        checkFirstPage()
        bar.swipeLeft()
        XCTAssertTrue(fifth.waitForExistence(timeout: 5))
        XCTAssertTrue(fifth.isHittable)
        XCTAssertLessThanOrEqual(fifth.frame.maxX, bounds.maxX + 1)
        XCTAssertGreaterThanOrEqual(bar.buttons["政经新闻"].frame.minX, bounds.minX - 1)
        screenshot("MoreCategories")
        tap(fifth)
        XCTAssertTrue(fifth.wait(for: \.isSelected, toEqual: true, timeout: 5))
        tap(app.buttons["home"])
        XCTAssertTrue(bar.buttons["全部"].wait(for: \.isSelected, toEqual: true, timeout: 5))
        checkFirstPage()
    }

    func testFeedPositionAcrossNavigationAndRestart() throws {
        launchPublic(["-restoreReading", "NO"])
        app.swipeUp(velocity: .slow)
        app.swipeUp(velocity: .slow)
        let center = app.windows.firstMatch.frame.midY
        let rows = app.buttons.matching(NSPredicate(format: "identifier BEGINSWITH 'article-'"))
        let sample = try XCTUnwrap(rows.allElementsBoundByAccessibilityElement.min {
            abs($0.frame.midY - center) < abs($1.frame.midY - center)
        })
        let id = sample.identifier
        let top = sample.frame.minY
        XCTAssertNotEqual(id, "article-75")
        let row = app.buttons[id].firstMatch
        XCTAssertTrue(row.isHittable)
        screenshot("FeedBefore")

        func check(_ name: String, line: UInt = #line) {
            let visible = row.wait(for: \.isHittable, toEqual: true, timeout: 6)
            screenshot(name)
            XCTAssertTrue(visible, name, line: line)
            XCTAssertEqual(row.frame.minY, top, accuracy: 6, name, line: line)
        }

        tap(row)
        XCTAssertTrue(app.navigationBars.buttons["分享"].waitForExistence(timeout: 8))
        let left = app.coordinate(withNormalizedOffset: CGVector(dx: 0.004, dy: 0.55))
        let right = app.coordinate(withNormalizedOffset: CGVector(dx: 0.85, dy: 0.55))
        left.press(forDuration: 0.08, thenDragTo: right)
        check("FeedAfterBack")
        tap(app.tabBars.buttons["收藏"])
        tap(app.tabBars.buttons["首页"])
        check("FeedAfterTab")
        app.swipeLeft()
        let category = app.buttons["政经新闻"].firstMatch
        XCTAssertTrue(category.wait(for: \.isSelected, toEqual: true, timeout: 8))
        tap(app.buttons["全部"].firstMatch)
        check("FeedAfterCategory")

        XCUIDevice.shared.press(.home)
        app.terminate()
        app.launchArguments = ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN",
                               "-newsSite", "https://localhost:18444", "-restoreReading", "YES"]
        app.launch()
        XCTAssertTrue(app.buttons["home"].waitForExistence(timeout: 20))
        check("FeedAfterRestart")
        tap(app.buttons["home"])
        XCTAssertTrue(app.buttons["article-75"].firstMatch.wait(for: \.isHittable, toEqual: true, timeout: 8))
    }

    func testSearchTabSelection() {
        app.launchArguments = ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN",
                               "-newsSite", "https://localhost:18443"]
        app.launch()
        let tabs = app.tabBars.firstMatch
        tap(tabs.buttons["收藏"], timeout: 30)
        tap(tabs.buttons["搜索"])
        let field = app.searchFields.firstMatch
        let available = field.waitForExistence(timeout: 7)
        screenshot("SearchTab")
        XCTAssertTrue(available)
        XCTAssertTrue(tabs.buttons["搜索"].isSelected)
    }

    private func signIn(as user: String, port: Int = 18443) {
        // Override a remembered guest site only for this launch. Never touch a saved binding.
        app.launchArguments = ["-AppleLanguages", "(zh-Hans)", "-AppleLocale", "zh_CN", "-newsSite", ""]
        app.launch()
        XCTAssertTrue(app.textFields["site"].waitForExistence(timeout: 15), "Use a fresh QA simulator.")
        if user == "reader" { screenshot("Login") }
        field("site", value: "https://localhost:\(port)")
        field("login", value: user)
        field("password", value: "local-test-password", secure: true)
        tap(app.buttons["bind"])
        XCTAssertTrue(app.buttons["home"].waitForExistence(timeout: 25))
    }

    private func unbind() {
        tap(app.staticTexts["已绑定的网站"])
        tap(app.buttons["解除绑定"])
        tap(app.buttons["确认解除绑定"])
        XCTAssertTrue(app.textFields["site"].waitForExistence(timeout: 15))
    }

    func testSpeechWhileReadingAndReturningToFeed() {
        signIn(as: "narrator", port: 18444)
        XCTAssertTrue(app.buttons["article-75"].firstMatch.waitForExistence(timeout: 15))
        screenshot("AvatarFeed")
        tap(app.buttons["article-75"].firstMatch)
        tap(app.buttons["朗读"])
        let pause = app.buttons["暂停"].firstMatch
        XCTAssertTrue(pause.waitForExistence(timeout: 16) && pause.isHittable)
        screenshot("SpeechArticle")
        pause.tap()
        tap(app.navigationBars.buttons.element(boundBy: 0))
        let playback = app.buttons["播放"].firstMatch
        XCTAssertTrue(playback.waitForExistence(timeout: 5) && playback.isHittable)
        screenshot("SpeechList")
        tap(app.buttons["now-playing"].firstMatch)
        XCTAssertTrue(app.sliders["播放进度"].waitForExistence(timeout: 8))
        screenshot("Playback")
        tap(app.buttons["完成"])
        tap(app.buttons["关闭"].firstMatch)
        tap(app.buttons["每日总结"])
        XCTAssertTrue(app.staticTexts["今日要闻"].firstMatch.waitForExistence(timeout: 8))
        screenshot("DailySummary")
        tap(app.descendants(matching: .any).matching(NSPredicate(format: "label == %@", "城市日报")).firstMatch)
        XCTAssertTrue(app.staticTexts["站点 B · 测试新闻 74"].firstMatch.waitForExistence(timeout: 8))
        screenshot("DigestArticle")
        tap(app.navigationBars.buttons.element(boundBy: 0))
        tap(app.buttons["朗读"])
        tap(app.buttons["暂停"].firstMatch, timeout: 16)
        XCTAssertTrue(playback.waitForExistence(timeout: 5) && playback.isHittable)
        screenshot("Digest")
        tap(app.buttons["now-playing"].firstMatch)
        XCTAssertTrue(app.sliders["播放进度"].waitForExistence(timeout: 8))
        let appearance = XCUIDevice.shared.appearance
        defer { XCUIDevice.shared.appearance = appearance }
        for dark in [false, true] {
            XCUIDevice.shared.appearance = dark ? .dark : .light
            XCTAssertTrue(app.buttons["完成"].firstMatch.waitForExistence(timeout: 5))
            screenshot(dark ? "DefaultDark" : "DefaultLight")
        }
        tap(app.buttons["完成"].firstMatch)
        tap(app.buttons["关闭"].firstMatch)
        tap(app.buttons["完成"])
        XCTAssertFalse(app.buttons["now-playing"].exists)
        tap(app.tabBars.buttons["我的"])
        screenshot("AvatarProfile")
        unbind()
    }

    func testRoleBasedAdministration() {
        signIn(as: "manager")
        tap(app.tabBars.buttons["我的"])
        let manage = app.staticTexts["网站管理"]
        XCTAssertTrue(manage.waitForExistence(timeout: 10))
        if !manage.isHittable { app.swipeUp() }
        tap(manage)
        XCTAssertTrue(app.staticTexts["新闻数据库"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.staticTexts["AI 自动生成"].exists)
        XCTAssertTrue(app.staticTexts["播客管理"].exists)
        screenshot("Administration")
        let maintenance = app.staticTexts["调度与清理预览"]
        if !maintenance.isHittable { app.swipeUp() }
        tap(maintenance)
        XCTAssertTrue(app.staticTexts["调度器"].waitForExistence(timeout: 12))
        tap(app.buttons["预览清理范围"])
        XCTAssertTrue(app.staticTexts["收藏保护"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.staticTexts["可清理文章"].exists)
        XCTAssertFalse(app.buttons["删除"].exists)
        screenshot("Maintenance")
        tap(app.navigationBars.buttons.element(boundBy: 0))
        if !app.staticTexts["用户和权限"].isHittable { app.swipeDown() }
        tap(app.staticTexts["用户和权限"])
        tap(app.staticTexts["reader@example.test"])
        XCTAssertTrue(app.switches["语音朗读"].waitForExistence(timeout: 10))
        screenshot("Member")
        for _ in 0..<3 { tap(app.navigationBars.buttons.element(boundBy: 0)) }
        if !app.staticTexts["已绑定的网站"].isHittable { app.swipeDown() }
        unbind()
    }

    func testReaderJourney() {
        signIn(as: "reader")
        let first = app.buttons["article-75"].firstMatch
        XCTAssertTrue(first.waitForExistence(timeout: 25))
        let tabs = app.tabBars.firstMatch
        for title in ["首页", "收藏", "搜索", "我的"] { XCTAssertTrue(tabs.buttons[title].exists, title) }
        XCTAssertTrue(app.buttons["home"].exists)
        screenshot("Home")
        tap(first)
        let translation = app.staticTexts["仅授权用户能看到的译文。"].firstMatch
        XCTAssertTrue(translation.waitForExistence(timeout: 15) && translation.isHittable)
        XCTAssertFalse(tabs.exists && tabs.isHittable)
        let translatedFrame = translation.frame
        let title = app.staticTexts["站点 A · 测试新闻 75"].firstMatch
        let header = title.frame
        screenshot("Article")
        tap(app.buttons["原文"])
        let original = app.staticTexts["站点 A 原文 75"].firstMatch
        XCTAssertTrue(original.waitForExistence(timeout: 8) && original.isHittable)
        screenshot("Original")
        XCTAssertEqual(original.frame.minX, translatedFrame.minX, accuracy: 1)
        XCTAssertEqual(title.frame.minY, header.minY, accuracy: 1)
        tap(app.buttons["翻译"])
        XCTAssertTrue(translation.waitForExistence(timeout: 8))
        XCTAssertEqual(translation.frame.minX, translatedFrame.minX, accuracy: 1)
        XCTAssertEqual(translation.frame.minY, translatedFrame.minY, accuracy: 1)
        tap(app.navigationBars.buttons["收藏"])
        XCTAssertTrue(app.navigationBars.buttons["取消收藏"].waitForExistence(timeout: 10))
        app.swipeLeft()
        XCTAssertTrue(app.staticTexts["站点 A · 测试新闻 74"].firstMatch.waitForExistence(timeout: 8))
        tap(app.navigationBars.buttons.element(boundBy: 0))
        tap(tabs.buttons["收藏"])
        XCTAssertTrue(first.waitForExistence(timeout: 10))
        screenshot("Favorites")
        tap(tabs.buttons["搜索"])
        let search = app.searchFields.firstMatch
        tap(search)
        search.typeText("RayNews\n")
        XCTAssertTrue(first.waitForExistence(timeout: 15))
        screenshot("Search")
        tap(tabs.buttons["我的"])
        XCTAssertTrue(app.staticTexts["已绑定的网站"].waitForExistence(timeout: 10))
        XCTAssertFalse(app.staticTexts["网站管理"].exists)
        screenshot("Profile")
        app.terminate()
        app.launch()
        XCTAssertTrue(first.waitForExistence(timeout: 20))
        tap(app.buttons["通知"])
        XCTAssertTrue(app.staticTexts["你的 RayNews 账号已绑定 iOS App"].firstMatch.waitForExistence(timeout: 12))
        screenshot("Inbox")
        tap(app.buttons["完成"])
        tap(tabs.buttons["我的"])
        unbind()
    }
}
