#if DEBUG
import SwiftUI

/// Canvas exercises the real reader without touching a website or the Keychain.
struct ReaderPreview: View {
    enum Page { case article, digest }
    let page: Page
    @State private var reader = sampleSession()
    @State private var article: Article?
    @State private var failure: String?

    static func sampleSession() -> ReaderSession {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [CanvasProtocol.self]
        let login = LoginResult(
            token: "canvas", expiresAt: Date.distantFuture.timeIntervalSince1970,
            user: Account(id: 1, email: "reader@example.invalid", nickname: "示例读者", role: "user", avatarUrl: nil),
            binding: DeviceBinding(id: "canvas", createdAt: "", emailStatus: "unconfigured")
        )
        return ReaderSession(site: try! Site("https://canvas.invalid"), login: login,
                             monitor: nil, configuration: config)
    }

    var body: some View {
        NavigationStack {
            if let failure {
                Text(failure)
            } else if let article {
                ArticleReader(initial: article, articles: [article])
            } else if page == .digest, reader.digest != nil {
                DigestView()
            } else {
                ProgressView()
            }
        }
        .environment(reader)
        .task {
            await reader.refresh()
            guard reader.access != nil else { failure = "未能载入示例"; return }
            if page == .article {
                do { article = try await reader.article(1) }
                catch { failure = error.localizedDescription }
            } else if reader.digest == nil { failure = "未能载入示例" }
        }
    }
}

private final class CanvasProtocol: URLProtocol, @unchecked Sendable {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        guard let url = request.url, url.host == "canvas.invalid", request.httpMethod == "GET",
              let payload = response(for: url.path),
              let data = try? JSONSerialization.data(withJSONObject: payload),
              let reply = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil) else {
            client?.urlProtocol(self, didFailWithError: URLError(.unsupportedURL))
            return
        }
        client?.urlProtocol(self, didReceive: reply, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }

    private func response(for path: String) -> [String: Any]? {
        let access: [String: Any] = [
            "permissions": [:], "services": [:], "view_summary": true, "view_translation": true,
            "view_title_translation": true, "view_title_shortening": false, "view_daily_digest": true,
            "view_tts": false
        ]
        switch path {
        case "/auth/me":
            return ["id": 1, "email": "reader@example.invalid", "nickname": "示例读者", "role": "user"]
        case "/settings":
            return ["access": access, "theme_preference": "system", "daily_summary_enabled": true,
                    "daily_summary_inapp_enabled": true]
        case "/api/news/1":
            return ["id": 1, "title": "A second life for the old station", "source": "RayNews 示例",
                    "date": "2027-01-02", "time": "08:30", "has_full_content": 1,
                    "body_html": "<p>The old railway station has reopened as a public library. Where passengers once waited for trains, readers can now browse the shelves until ten at night.</p><p>The wooden benches and station clock have stayed in place. A small gallery displays tickets and photographs donated by local residents.</p>"]
        case "/ai/result/1":
            return ["access": access, "title_translation": "老车站重新开放，候车厅变身社区图书馆",
                    "summary": "老车站改造为公共图书馆，每晚开放至十点。候车厅保留了旧木椅和站钟，居民捐赠的车票和照片也将展出。",
                    "translation": #"{"html":"<p>老火车站改造为公共图书馆，重新向市民开放。曾经等车的地方，如今可以读书到晚上十点。</p><p>木椅和站钟仍留在原处。一旁的小展厅陈列着当地居民捐赠的车票和照片。</p>"}"#]
        case "/ai/daily-summary/today":
            return ["status": "completed", "date": "2027-01-02",
                    "article_count": 12,
                    "summary": "## 今日要闻 · 示例\n1. **老车站重新开放：** 社区图书馆晚间开放至十点，旧候车厅同步展出铁路老照片。　来源：[社区新闻](/#/article/27-01-02-1)\n## 城市出行\n1. **河岸接驳车**将在闭馆十五分钟后从站前广场发车。"]
        case "/sources/public": return ["categories": [], "category_names": [:], "sources": []]
        case "/notifications": return ["items": [], "unread": 0]
        case "/favorites", "/auth/ios/bindings": return ["items": []]
        case "/ai/result-updates", "/api/news/title-updates": return ["items": [], "cursor": "1", "access": access]
        default: return nil
        }
    }
}
#endif
