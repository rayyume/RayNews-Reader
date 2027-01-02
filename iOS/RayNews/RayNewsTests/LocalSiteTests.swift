import XCTest
import UIKit
@testable import RayNews

/// Only run on a disposable simulator with iOS/Tests/fixture_server.py.
/// The opt-in is deliberately separate from the default unit test suite.
@MainActor
final class LocalSiteTests: XCTestCase {
    private let origin = "https://localhost:18443"

    override func setUpWithError() throws {
        try XCTSkipUnless(ProcessInfo.processInfo.environment["RAYNEWS_LOCAL_FIXTURES"] == "1")
    }

    func testDiscoveryNeverFollowsRedirects() async throws {
        for (suffix, expected) in [("legacy", 404), ("redirect", 307)] {
            let api = RayAPI(site: try Site(origin + "/" + suffix))
            defer { api.close() }
            do {
                try await api.checkBindingSupport()
                XCTFail("An unsupported or redirecting site was accepted")
            } catch ReaderError.unsupported { XCTAssertEqual(expected, 404) }
            catch ReaderError.response(let status, _, _) { XCTAssertEqual(status, expected) }
        }
    }

    func testProfilePictureAndNicknameConflict() async throws {
        let site = try Site(origin)
        let api = RayAPI(site: site)
        defer { api.close() }
        let proof = try BindingRecord(site: site, login: "manager@example.test")
        let session: LoginResult = try await api.call("auth/ios/bind", method: "POST", json: [
            "login": proof.login, "password": "local-test-password",
            "installation_secret": proof.installation, "operation_id": proof.operation
        ])
        let reader = ReaderSession(site: site, login: session)
        defer { reader.close() }
        await reader.refresh()
        let oldAvatar = reader.user?.avatarUrl
        let image = try XCTUnwrap(UIImage(resource: .rayNewsLogo).jpegData(compressionQuality: 0.8))
        do {
            try await reader.changeProfile(name: "reader", image: image)
            XCTFail("A duplicate username must prevent upload")
        } catch {
            XCTAssertTrue(error.localizedDescription.contains("昵称"))
        }
        let unchanged: Account = try await reader.api.get("auth/me")
        XCTAssertEqual(unchanged.avatarUrl, oldAvatar)
        try await reader.changeProfile(name: "临时测试昵称", image: image)
        XCTAssertEqual(reader.user?.nickname, "临时测试昵称")
        XCTAssertTrue(reader.user?.avatarUrl?.hasPrefix("/avatars/") == true)
        let photo = try XCTUnwrap(reader.avatar)
        XCTAssertEqual(photo.tabIcon.renderingMode, .alwaysOriginal)
        XCTAssertEqual(photo.tabIcon.size, CGSize(width: 25, height: 25))
        try await reader.changeProfile(name: "manager", image: nil)
        await reader.refresh()
        XCTAssertNotNil(reader.avatar)
        XCTAssertEqual(reader.user?.nickname, "manager")
        _ = try await reader.api.bytes("auth/ios/bindings/" + session.binding.id, method: "DELETE")
    }

    func testBindingRecoveryAndWebsiteRevocation() async throws {
        let site = try Site(origin)
        #if targetEnvironment(simulator)
        // Allow a previous interrupted fixture run to be repeated on the same disposable device.
        if let old = try BindingStore.load(), [origin, "https://localhost:18444"].contains(old.site.url.absoluteString),
           ["reader", "reader@example.test", "manager", "manager@example.test", "narrator", "narrator@example.test"].contains(old.login) {
            let previous = AppState()
            previous.restore()
            previous.clearLocal()
        }
        #endif
        let original = try BindingStore.load()
        try XCTSkipUnless(original == nil, "Requires a clean QA simulator")
        let app = AppState()
        app.restore()
        try XCTSkipUnless(app.reader == nil, "Requires a clean QA simulator")
        app.address = origin
        app.login = "reader"
        await app.bind(password: "invalid")
        XCTAssertNil(app.reader)
        let pending = try XCTUnwrap(try BindingStore.load())
        XCTAssertNil(pending.session)
        await app.bind(password: "local-test-password")
        let first = try XCTUnwrap(app.reader, app.message ?? "")
        await first.refresh()
        XCTAssertTrue(first.canUseAccount)
        XCTAssertEqual(first.user?.role, "user")
        XCTAssertEqual(first.site, site)
        XCTAssertEqual(first.binding?.id, app.record?.session?.binding.id)
        XCTAssertEqual(first.inbox.unread, 1)
        XCTAssertEqual(first.inbox.items.first?.title, "你的 RayNews 账号已绑定 iOS App")
        let notice = try XCTUnwrap(first.inbox.items.first)
        XCTAssertEqual(first.digest?.status, "completed")
        XCTAssertEqual(first.access?.viewSummary, true)
        XCTAssertEqual(first.access?.viewTts, false)
        let page = FeedStore()
        let all = FeedFilter()
        await page.start(all, reader: first)
        XCTAssertEqual(page.items.count, 30)
        await page.load(all, reader: first, page: 2)
        await page.load(all, reader: first, page: 3)
        XCTAssertEqual(page.items.map(\.id), Array((1...75).reversed()))
        XCTAssertNil(page.next)
        XCTAssertTrue(first.library.history.read.isEmpty)
        let article = try await first.article(75)
        XCTAssertEqual(article.title, "站点 A · 测试新闻 75")
        let ai: AIResult = try await first.api.get("ai/result/75")
        XCTAssertNotNil(ai.translatedHTML)
        XCTAssertTrue(ai.summary?.contains("授权") == true)
        let results = await first.library.search("授权用户")
        XCTAssertTrue(results.isEmpty)
        let search = try await FeedFilter(search: "山茶花", fullText: true).page(1, cursor: nil, reader: first)
        XCTAssertEqual(search.total, 75)
        await first.toggleFavorite(article)
        first.download(75)
        for _ in 0..<60 where first.library.history.downloads[75] == .loading {
            try await Task.sleep(for: .milliseconds(100))
        }
        XCTAssertEqual(first.library.history.downloads[75], .saved)
        first.library.history.paragraphs["75-original"] = 20
        first.library.trim(clear: true)
        XCTAssertTrue(first.library.hasArticle(75))
        try await first.updatePreferences(["theme_preference": "dark"])
        XCTAssertEqual(first.preferences?.themePreference, "dark")
        XCTAssertEqual(first.access?.viewSummary, true)

        // A normal web session sees the same notice and revokes only the app.
        struct WebLogin: Decodable { let token: String }
        var request = URLRequest(url: site.endpoint("auth/login"))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: ["login": "reader", "password": "local-test-password"])
        let (data, _) = try await URLSession(configuration: .ephemeral).data(for: request)
        let login = try JSONDecoder().decode(WebLogin.self, from: data)
        let browser = RayAPI(site: site, token: login.token)
        defer { browser.close() }
        let notices: Inbox = try await browser.get("notifications")
        XCTAssertEqual(notices.items.first?.id, notice.id)
        await first.updateInbox("\(notice.id)/read")
        let afterRead: Inbox = try await browser.get("notifications")
        XCTAssertEqual(afterRead.unread, 0)
        let saved: Items<Article> = try await browser.get("favorites")
        XCTAssertEqual(saved.items.first?.id, 75)
        first.close()

        let reopened = AppState()
        reopened.restore()
        let session = try XCTUnwrap(reopened.reader)
        XCTAssertEqual(session.binding?.id, first.binding?.id)
        XCTAssertEqual(session.library.history.paragraphs["75-original"], 20)
        await session.refresh()
        XCTAssertTrue(session.isFavorite(75))
        XCTAssertEqual(session.inbox.unread, 0)
        await session.toggleFavorite(article)
        XCTAssertFalse(session.isFavorite(75))
        XCTAssertNil(session.library.history.downloads[75])
        XCTAssertTrue(session.library.hasArticle(75))
        reopened.requireLogin(explicit: true)
        XCTAssertNil(try BindingStore.load()?.session)
        let loggedOut = AppState()
        loggedOut.restore()
        XCTAssertNil(loggedOut.reader)
        await loggedOut.bind(password: "local-test-password")
        let relogin = try XCTUnwrap(loggedOut.reader)
        await relogin.refresh()
        XCTAssertEqual(relogin.binding?.id, session.binding?.id)
        XCTAssertEqual(relogin.inbox.items.count, 1)
        let devices: Items<DeviceBinding> = try await browser.get("auth/ios/bindings")
        XCTAssertEqual(devices.items.count, 1)
        let device = try XCTUnwrap(devices.items.first)
        XCTAssertEqual(device.emailStatus, "accepted")
        let revoked: Confirmation = try await browser.call("auth/ios/bindings/" + device.id, method: "DELETE")
        XCTAssertTrue(revoked.ok)
        await relogin.refresh()
        XCTAssertNil(loggedOut.reader)
        XCTAssertNil(try BindingStore.load())
        let empty = ReadingLibrary(site: site, accountID: first.user?.id)
        defer { empty.erase() }
        XCTAssertFalse(empty.hasArticle(75))
        XCTAssertTrue(empty.history.paragraphs.isEmpty)
        let webAccount: Account = try await browser.get("auth/me")
        XCTAssertEqual(webAccount.id, first.user?.id)

        let second = AppState()
        second.restore()
        second.address = "https://localhost:18444"
        second.login = "reader"
        await second.bind(password: "local-test-password")
        let b = try XCTUnwrap(second.reader)
        XCTAssertNil(b.library.cachedArticle(75))
        let sameID = try await b.article(75)
        XCTAssertEqual(sameID.title, "站点 B · 测试新闻 75")
        try await second.unbind()
        XCTAssertNil(second.reader)
        XCTAssertNil(try BindingStore.load())
    }
}
