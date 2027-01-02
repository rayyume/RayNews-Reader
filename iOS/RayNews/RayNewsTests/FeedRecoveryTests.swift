import XCTest
@testable import RayNews

/// Control connectivity at the boundary normally driven by NWPathMonitor. All
/// successful requests still go through the simulator's TLS and the real APIs.
@MainActor
final class FeedRecoveryTests: XCTestCase {
    private let origin = "https://localhost:18444"

    override func setUpWithError() throws {
        try XCTSkipUnless(ProcessInfo.processInfo.environment["RAYNEWS_LOCAL_FIXTURES"] == "1")
    }

    func testPendingUpdatesKeepPositionOnCurrentAndLegacySites() async throws {
        for suffix in ["", "/legacy"] {
            let reader = ReaderSession(site: try Site(origin + suffix), login: nil, monitor: nil)
            defer { reader.close(); reader.library.erase() }
            let filter = FeedFilter(source: "RayNews")
            let all = try await filter.page(1, cursor: "start", reader: reader, size: 100)
            let store = FeedStore()
            store.items = Array(all.items.suffix(12))
            store.atTop = false
            store.position = 8
            store.savedY = 360
            await store.check(filter, reader: reader, visible: true)
            XCTAssertEqual(store.pendingCount, 63)
            XCTAssertFalse(store.pendingIsMinimum)
            XCTAssertEqual(store.items.first?.id, 12)
            XCTAssertEqual(store.position, 8)
            XCTAssertEqual(store.savedY, 360)
            await store.check(filter, reader: reader, visible: false)
            XCTAssertEqual(store.pendingCount, 63, "Polling twice must not double count an article")
            await reader.connectivityChanged(online: false, wifi: false)
            await store.load(filter, reader: reader, page: 1)
            XCTAssertEqual(store.pendingCount, 63)
            XCTAssertEqual(store.items.first?.id, 12)
            XCTAssertEqual(store.position, 8)
            await reader.connectivityChanged(online: true, wifi: true)
            await store.retry(filter, reader: reader)
            XCTAssertNil(store.error)
            XCTAssertEqual(store.pendingCount, 0)
            XCTAssertEqual(store.items.first?.id, 75)
            XCTAssertEqual(store.savedY, 0)
        }
    }

    func testTransientImagesStayOutOfOfflineStorage() async throws {
        let site = try Site(origin)
        let library = ReadingLibrary(site: site, accountID: 304)
        defer { library.erase() }
        let url = try XCTUnwrap(site.imageURL("https://example.test/translation-only.png"))
        let baseline = library.usage().normal
        let temporary = try await library.image(url, id: 75, pixels: 150, cacheable: false)
        XCTAssertGreaterThan(temporary.size.width, 0)
        XCTAssertEqual(library.usage().normal, baseline)
        _ = try await library.image(url, id: 75, pixels: 150)
        XCTAssertGreaterThan(library.usage().normal, baseline)
    }

    func testReconnectRepairsIncompleteImageAndPreservesPublicProgress() async throws {
        let site = try Site(origin)
        let binding = try BindingRecord(site: site, login: "offline")
        let client = RayAPI(site: site)
        defer { client.close() }
        let login: LoginResult = try await client.call("auth/ios/bind", method: "POST", json: [
            "login": "offline", "password": "local-test-password",
            "installation_secret": binding.installation, "operation_id": binding.operation
        ])
        let defaults = UserDefaults.standard
        let oldValue = defaults.object(forKey: "allowCellularDownload")
        defaults.set(false, forKey: "allowCellularDownload")
        defer { defaults.set(oldValue, forKey: "allowCellularDownload") }

        let first = ReaderSession(site: site, login: login, monitor: nil)
        defer { first.close() }
        await first.connectivityChanged(online: true, wifi: false)
        await first.refresh()
        XCTAssertTrue(first.canUseAccount)
        let news = FeedStore()
        await news.start(FeedFilter(), reader: first)
        let article = try XCTUnwrap(news.items.first { $0.id == 72 })
        if first.isFavorite(72) { await first.toggleFavorite(article) }
        await first.toggleFavorite(article)
        XCTAssertTrue(first.isFavorite(72))
        XCTAssertEqual(first.library.history.downloads[72], .waiting)
        await first.connectivityChanged(online: true, wifi: true)
        try await waitForDownload(in: first, expected: .partial)
        XCTAssertTrue(first.library.hasArticle(72))
        XCTAssertTrue(first.library.history.read.isEmpty)
        first.library.history.paragraphs["72-original"] = 10
        first.library.history.fractions = ["72-original": 0.625]
        first.library.rememberFeedPosition(69, offset: 445, rowTop: -12, key: FeedFilter().key)
        let unread = first.inbox.unread
        XCTAssertFalse(first.inbox.items.isEmpty)
        await first.connectivityChanged(online: false, wifi: false)
        XCTAssertTrue(first.offline)
        XCTAssertNil(first.preferences)
        XCTAssertNil(first.digest)
        XCTAssertTrue(first.titles.isEmpty)
        XCTAssertTrue(first.inbox.items.isEmpty)
        XCTAssertEqual(first.inbox.unread, unread)
        first.close()

        let restarted = ReaderSession(site: site, login: login, monitor: nil)
        defer { restarted.close(); restarted.library.erase() }
        await restarted.connectivityChanged(online: false, wifi: false)
        let restored = FeedStore()
        await restored.start(FeedFilter(), reader: restarted)
        XCTAssertEqual(restored.position, 69)
        XCTAssertEqual(restored.savedY, 445)
        XCTAssertEqual(restored.savedRowTop, -12)
        XCTAssertEqual(restarted.library.history.paragraphs["72-original"], 10)
        XCTAssertEqual(restarted.library.history.fractions?["72-original"], 0.625)
        let offlineArticle = try await restarted.article(72)
        XCTAssertEqual(offlineArticle.title, article.title)
        do {
            _ = try await restarted.article(71)
            XCTFail("A title-only article was treated as a downloaded body.")
        } catch let error as URLError { XCTAssertEqual(error.code, .notConnectedToInternet) }
        let search = FeedStore()
        await search.start(FeedFilter(search: "山茶花"), reader: restarted)
        XCTAssertTrue(search.localSearch)
        XCTAssertEqual(search.items.map(\.id), [72])
        let protected = await restarted.library.search("仅授权用户")
        XCTAssertTrue(protected.isEmpty)

        await restarted.connectivityChanged(online: true, wifi: true)
        try await waitForDownload(in: restarted, expected: .saved)
        XCTAssertTrue(restarted.canUseAccount)
        XCTAssertEqual(restarted.access?.viewTranslation, true)
        XCTAssertEqual(restarted.favorites.filter { $0.id == 72 }.count, 1)
        restarted.library.trim(clear: true)
        XCTAssertTrue(restarted.library.hasArticle(72))
        await restarted.toggleFavorite(article)
        XCTAssertNil(restarted.library.history.downloads[72])
        restarted.library.trim(clear: true)
        XCTAssertFalse(restarted.library.hasArticle(72))
        XCTAssertEqual(restarted.library.history.paragraphs["72-original"], 10)
    }

    private func waitForDownload(in reader: ReaderSession, expected: DownloadState,
                                 file: StaticString = #filePath, line: UInt = #line) async throws {
        for _ in 0..<100 {
            if reader.library.history.downloads[72] == expected { return }
            try await Task.sleep(for: .milliseconds(80))
        }
        XCTAssertEqual(reader.library.history.downloads[72], expected, file: file, line: line)
    }
}
