import XCTest
import CoreImage
@testable import RayNews

@MainActor
final class ReaderTests: XCTestCase {
    #if DEBUG
    func testCanvasExamplesUseLocalArticleAndDigest() async throws {
        let reader = ReaderPreview.sampleSession()
        defer { reader.close(); reader.library.erase() }
        XCTAssertEqual(reader.site.url.host, "canvas.invalid")
        await reader.refresh()
        XCTAssertTrue(reader.canUseAccount)
        let article = try await reader.article(1)
        let ai: AIResult = try await reader.api.get("ai/result/1")
        XCTAssertEqual(ai.access, reader.access)
        XCTAssertTrue(ai.summary?.contains("图书馆") == true)
        XCTAssertNotNil(ai.translatedHTML)
        XCTAssertNotEqual(ai.title(for: article, access: reader.access), article.title)
        XCTAssertTrue(reader.digest?.summary?.contains("示例") == true)
        let matches = await reader.library.search("图书馆")
        XCTAssertTrue(matches.isEmpty)
    }
    #endif

    private func article(id: Int = 75, title: String = "本机新闻") throws -> Article {
        let data = try JSONSerialization.data(withJSONObject: [
            "id": id, "title": title, "source": "科技", "date": "2027-01-01",
            "body_html": "<p>只有正文有的关键词</p>", "timestamp": 100
        ])
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(Article.self, from: data)
    }

    func testSiteNormalizationAndRouting() throws {
        let site = try Site(" \nEXAMPLE.TEST:8843/read/新闻///?token=ignored#something  ")
        XCTAssertEqual(site.url.scheme, "https")
        XCTAssertEqual(site.url.host, "example.test")
        XCTAssertEqual(site.url.port, 8843)
        XCTAssertNil(site.url.query)
        XCTAssertNil(site.url.fragment)
        XCTAssertEqual(site.endpoint("api/news").path, "/read/新闻/api/news")
        XCTAssertEqual(site.permalink(try article()).fragment, "/article/27-01-01-75")
        let cpp = site.endpoint("api/news", query: [URLQueryItem(name: "q", value: "C++ & Swift")])
        XCTAssertTrue(cpp.absoluteString.contains("q=C%2B%2B%20%26%20Swift"))
        let remote = "https://images.example.test/picture+small?size=2&source=x+y"
        let proxy = try XCTUnwrap(site.imageURL(remote))
        XCTAssertEqual(proxy.host, "example.test")
        XCTAssertEqual(proxy.path, "/read/新闻/img-cache")
        XCTAssertEqual(URLComponents(url: proxy, resolvingAgainstBaseURL: false)?.queryItems?.first?.value, remote)
        XCTAssertFalse(proxy.absoluteString.contains("+"))
        for item in ["http://example.test", "https://someone:password@example.test",
                     "https://example.test:99999", "ftp://example.test", "file:///tmp/a",
                     "https://example.test\\evil", "https://", "  "] {
            XCTAssertThrowsError(try Site(item), item)
        }
        for image in ["javascript:alert(1)", "file:///a", "https://person:token@evil.test/img", "data:text/plain;base64,abc"] {
            XCTAssertNil(site.imageURL(image))
        }
    }

    func testPodcastFeedRecognizesCDATAAndFiltersInvalidEpisodes() throws {
        let xml = """
        <rss><channel><title>节目</title>
        <item><title><![CDATA[早间 & 科技]]></title><enclosure url="https://media.example.test/a.mp3"/></item>
        <item><title>重复</title><enclosure url="https://media.example.test/a.mp3"/></item>
        <item><title>缺少音频</title></item>
        <item><title>图片</title><enclosure url="https://media.example.test/a.png" type="image/png"/></item>
        <item><title>明文</title><enclosure url="http://media.example.test/b.mp3"/></item>
        <item><title>包含凭据</title><enclosure url="https://x:y@example.test/a.mp3"/></item>
        </channel></rss>
        """
        let tracks = try PodcastFeed.read(Data(xml.utf8))
        XCTAssertEqual(tracks.count, 1)
        XCTAssertEqual(tracks.first?.title, "早间 & 科技")
        XCTAssertEqual(tracks.first?.url?.absoluteString, "https://media.example.test/a.mp3")
        XCTAssertThrowsError(try PodcastFeed.read(Data("<rss>".utf8)))
    }

    func testTranslationFormats() throws {
        func html(_ value: String) throws -> String? {
            let json = try JSONSerialization.data(withJSONObject: ["translation": value])
            return try JSONDecoder().decode(AIResult.self, from: json).translatedHTML
        }
        XCTAssertEqual(try html("  <p>旧版译文</p>"), "<p>旧版译文</p>")
        XCTAssertEqual(try html(#"{"html":"<p>译文</p>"}"#), "<p>译文</p>")
        XCTAssertNil(try html(#"{"title":"只有标题"}"#))
        XCTAssertNil(try html("invalid"))
    }

    func testDigestSectionsSourcesAndArticleRouting() throws {
        let site = try Site("https://news.example.test:8443/reader")
        let blocks = SummaryBlock.parse("""
            ## 要闻
            1. **标题：** 一段正文。　来源：[报社](/#/article/27-01-02-75) · [原文](https://example.test)

            - 第二条
            ### 科技
            1. [详情](#/article/27-01-02-76) [无效](javascript:alert)
            """, site: site, digest: true)
        XCTAssertEqual(blocks.map(\.kind), [.heading, .number(1), .number(2), .heading, .number(1)])
        XCTAssertEqual(String(blocks[1].text.characters), "标题： 一段正文。")
        XCTAssertTrue(blocks[1].text.runs.contains { $0.inlinePresentationIntent?.contains(.stronglyEmphasized) == true })
        let sources = try XCTUnwrap(blocks[1].sources).runs.compactMap(\.link)
        XCTAssertEqual(sources.count, 2)
        XCTAssertEqual(sources.compactMap(site.articleID), [75])
        let links = blocks[4].text.runs.compactMap(\.link)
        XCTAssertEqual(links.count, 1)
        XCTAssertEqual(links.compactMap(site.articleID), [76])
        XCTAssertEqual(site.articleID(for: site.permalink(try article())), 75)
        for bad in ["https://news.example.test/#/article/27-01-02-75",
                    "https://other.test:8443/#/article/27-01-02-75",
                    "https://news.example.test:8443/other/#/article/27-01-02-75",
                    "https://news.example.test:8443/#/article/27-01-02-75extra",
                    "https://news.example.test:8443/#/article/0"] {
            XCTAssertNil(site.articleID(for: try XCTUnwrap(URL(string: bad))))
        }
    }

    func testParserKeepsTextAndOnlyWebLinks() {
        let input = """
        <h2>标题 &amp; 提要</h2><p>甲 <strong>乙</strong></p><script>bad()</script>
        <blockquote><p>引文</p></blockquote><ol><li>日</li><li>月</li></ol>
        <img src="https://example.test/cover.png" alt="配图">
        <a href="/source">详情</a><a href="javascript:alert(1)">安全文本</a>
        <unknown>保留文本</unknown><table><tr><td>一</td><td>二</td></tr></table>
        """
        let blocks = ArticleContent.parse(input, baseURL: URL(string: "https://example.test/article"))
        XCTAssertEqual(blocks.first?.style, .heading)
        XCTAssertEqual(blocks.first?.plain, "标题 & 提要")
        let text = blocks.map(\.plain).joined()
        XCTAssertFalse(text.contains("bad()"))
        XCTAssertTrue(text.contains("保留文本"))
        XCTAssertTrue(text.contains("2. 月"))
        XCTAssertTrue(blocks.contains { $0.style == .quote && $0.plain == "引文" })
        XCTAssertEqual(blocks.compactMap(\.image), ["https://example.test/cover.png"])
        XCTAssertEqual(blocks.flatMap { $0.text.runs.compactMap(\.link) }.map(\.absoluteString), ["https://example.test/source"])
        XCTAssertTrue(blocks.contains { $0.style == .table && $0.plain.contains("二") })
    }

    func testOfflineVisibilityAndErasure() async throws {
        let first = try Site("\(UUID().compact).example.test")
        let second = try Site("\(UUID().compact).example.test")
        let a = ReadingLibrary(site: first, accountID: 1)
        let b = ReadingLibrary(site: second, accountID: 1)
        let other = ReadingLibrary(site: first, accountID: 2)
        let anonymous = ReadingLibrary(site: first, accountID: nil)
        defer { a.erase(); b.erase(); other.erase(); anonymous.erase() }
        let item = try article()
        a.saveArticle(item)
        a.storeFeed([item], key: "all")
        a.history.read.insert(item.id)
        a.history.paragraphs["75-original"] = 12
        a.history.paragraphs["75-translation"] = 4
        a.history.downloads[item.id] = .saved
        for library in [b, other, anonymous] {
            XCTAssertNil(library.cachedArticle(75))
            XCTAssertNil(library.feed("all"))
            XCTAssertFalse(library.history.read.contains(75))
            XCTAssertTrue(library.history.paragraphs.isEmpty)
        }
        let matches = await a.search("关键词")
        XCTAssertEqual(matches.map(\.id), [75])
        let restart = ReadingLibrary(site: first, accountID: 1)
        XCTAssertEqual(restart.history.paragraphs["75-original"], 12)
        XCTAssertEqual(restart.history.paragraphs["75-translation"], 4)
        XCTAssertEqual(restart.cachedArticle(75)?.title, item.title)
        restart.saveArticle(try article(id: 8))
        restart.trim(clear: true)
        XCTAssertTrue(restart.hasArticle(75))
        XCTAssertFalse(restart.hasArticle(8))
        XCTAssertTrue(restart.history.read.contains(75))
        restart.deleteArticle(75)
        XCTAssertFalse(restart.hasArticle(75))
        XCTAssertEqual(restart.history.paragraphs["75-original"], 12)
        restart.erase()
        restart.saveArticle(item)
        let empty = ReadingLibrary(site: first, accountID: 1)
        defer { empty.erase() }
        XCTAssertNil(empty.cachedArticle(75))
        XCTAssertTrue(empty.history.read.isEmpty)
    }

    func testFeedPositionIsScopedAndClearedAtTheTop() throws {
        let site = try Site("\(UUID().compact).example.test")
        let library = ReadingLibrary(site: site, accountID: nil)
        defer { library.erase() }
        library.rememberFeedPosition(72, offset: 302, rowTop: -23.5, key: "home")
        library.rememberFeedPosition(63, offset: 140, rowTop: -5, key: "tech")
        library.rememberFeedPosition(72, offset: 302, rowTop: -7, key: "home")
        let reopened = ReadingLibrary(site: site, accountID: nil)
        defer { reopened.close() }
        XCTAssertEqual(reopened.history.positions["home"], 72)
        XCTAssertEqual(reopened.history.offsets?["home"], 302)
        XCTAssertEqual(reopened.history.rowTops?["home"], -7)
        reopened.rememberFeedPosition(75, offset: 0, rowTop: 0, key: "home")
        XCTAssertNil(reopened.history.positions["home"])
        XCTAssertNil(reopened.history.offsets?["home"])
        XCTAssertNil(reopened.history.rowTops?["home"])
        XCTAssertEqual(reopened.history.rowTops?["tech"], -5)
    }

    func testCorrectionsAndServerDeletionWinOverLateWrites() async throws {
        let site = try Site("\(UUID().compact).example.test")
        let library = ReadingLibrary(site: site, accountID: 99)
        defer { library.erase() }
        let first = try article()
        let second = try article(id: 5, title: "仍可阅读")
        library.storeFeed([first, second], key: "home")
        library.storeFeed([first], key: "favorites")
        library.saveArticle(first)
        library.history.read.insert(first.id)
        library.rememberFeedPosition(first.id, offset: 123, rowTop: -8, key: "home")
        library.history.paragraphs["75-original"] = 6
        library.history.downloads[75] = .saved
        library.applyTitles([75: "网站更正后的标题"])
        library.storeFeed([first, second], key: "home")
        library.saveArticle(first)
        XCTAssertEqual(library.cachedArticle(75)?.title, "网站更正后的标题")
        XCTAssertEqual(library.feed("home")?.articles.first?.title, "网站更正后的标题")
        let matches = await library.search("网站更正")
        XCTAssertEqual(matches.map(\.id), [75])

        library.deleteArticle(75, removedByServer: true)
        library.saveArticle(first)
        library.storeFeed([first, second], key: "home")
        XCTAssertFalse(library.hasArticle(75))
        XCTAssertNil(library.history.positions["home"])
        XCTAssertNil(library.history.offsets?["home"])
        XCTAssertNil(library.history.rowTops?["home"])
        XCTAssertNil(library.history.paragraphs["75-original"])
        XCTAssertNil(library.history.downloads[75])
        XCTAssertFalse(library.history.read.contains(75))
        let reopened = ReadingLibrary(site: site, accountID: 99)
        defer { reopened.close() }
        XCTAssertNil(reopened.cachedArticle(75))
        XCTAssertTrue(reopened.feed("favorites")?.articles.isEmpty == true)
        XCTAssertEqual(reopened.feed("home")?.articles.map(\.id), [5])
        let removed = await reopened.search("网站更正")
        XCTAssertTrue(removed.isEmpty)
    }

    func testReaderReleasesSynchronouslyAfterClosing() throws {
        weak var released: ReaderSession?
        let site = try Site("\(UUID().compact).example.test")
        do {
            let reader = ReaderSession(site: site, login: nil, monitor: nil)
            released = reader
            reader.close()
            reader.library.erase()
        }
        XCTAssertNil(released)
    }

    func testLowSpacePreservesPinnedArticles() throws {
        let site = try Site("\(UUID().compact).example.test")
        var capacity: Int64 = 500_000_000
        let library = ReadingLibrary(site: site, accountID: 20, availableCapacity: { capacity })
        defer { library.erase() }
        library.saveArticle(try article())
        library.history.downloads[75] = .saved
        XCTAssertTrue(library.hasDownloadSpace())
        capacity = 8_000_000
        XCTAssertFalse(library.hasDownloadSpace())
        XCTAssertNotNil(library.storageError)
        library.trim(clear: true)
        XCTAssertTrue(library.hasArticle(75))
        XCTAssertEqual(library.history.downloads[75], .saved)
        capacity = 60_000_000
        XCTAssertTrue(library.hasDownloadSpace())
        XCTAssertNil(library.storageError)
    }

    func testPosterQRPointsOnlyAtTheRequestedArticle() throws {
        let site = try Site("https://example.test:8443/read?secret=discarded#old")
        let story = try article(title: "用户分享的新闻")
        let poster = ArticleShareCard(article: story, site: site)
        let rendered = try XCTUnwrap(poster.rendered())
        let detector = try XCTUnwrap(CIDetector(ofType: CIDetectorTypeQRCode,
                                                context: CIContext(options: [.useSoftwareRenderer: true]),
                                                options: [CIDetectorAccuracy: CIDetectorAccuracyHigh]))
        let image = CIImage(cgImage: try XCTUnwrap(rendered.cgImage))
        let links = detector.features(in: image).compactMap { ($0 as? CIQRCodeFeature)?.messageString }
        XCTAssertEqual(links, ["https://example.test:8443/read#/article/27-01-01-75"])
    }

    func testTitlePreferenceAndFavoritesCoding() throws {
        let raw = Data(#"{"article_id":75,"title":"原题","display_source_key":"来源"}"#.utf8)
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let item = try decoder.decode(Article.self, from: raw)
        XCTAssertEqual(item.id, 75)
        let data = try JSONEncoder().encode(item)
        XCTAssertEqual(try JSONDecoder().decode(Article.self, from: data), item)
        let ai = AIResult(summary: nil, translation: nil, titleSummary: "简", titleTranslation: "译",
                          translatedTitleSummary: "译简", hasSummary: nil, hasTranslation: nil, access: nil)
        for (short, translate, expected) in [(false, false, "原题"), (true, false, "简"),
                                            (false, true, "译"), (true, true, "译简")] {
            let access = Access(permissions: [:], services: [:], viewSummary: false, viewTranslation: false,
                                viewTitleTranslation: translate, viewTitleShortening: short, viewDailyDigest: false, viewTts: false)
            XCTAssertEqual(ai.title(for: item, access: access), expected)
        }
        XCTAssertEqual(ai.title(for: item, access: nil), "原题")
    }

    func testInstallationProofIsRandomAndContainsNoPassword() throws {
        let site = try Site("example.test")
        let records = try (0..<10).map { _ in try BindingRecord(site: site, login: "reader") }
        XCTAssertEqual(Set(records.map(\.installation)).count, 10)
        XCTAssertEqual(Set(records.map(\.operation)).count, 10)
        for record in records {
            XCTAssertEqual(record.installation.count, 64)
            XCTAssertEqual(record.operation.count, 32)
            XCTAssertFalse(String(decoding: try JSONEncoder().encode(record), as: UTF8.self).contains("password"))
        }
    }
}
