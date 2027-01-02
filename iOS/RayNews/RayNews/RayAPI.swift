import Foundation

enum ReaderError: LocalizedError {
    case message(String)
    case response(Int, String?, Int?)
    case invalidSite
    case unsupported

    var errorDescription: String? {
        switch self {
        case .invalidSite: return "请输入可信的 HTTPS 首页地址，可保留端口和部署路径。"
        case .unsupported: return "站点尚未支持 iOS 绑定，未发送密码。请升级网站服务端，或先查看公开新闻。"
        case .message(let message): return message
        case .response(let status, let code, let wait):
            switch code {
            case "TTS_DISABLED": return "请在「我的 → AI 设置」中开启语音朗读。"
            case "TTS_UNAVAILABLE": return "站点尚未配置或开启语音服务，请联系管理员。"
            case "TTS_EXPIRED": return "朗读内容或语音设置已更新，请重新点朗读。"
            case "TTS_EMPTY_CONTENT", "TTS_DIGEST_NOT_FOUND": return "当前内容暂无可供朗读的正文。"
            case "TTS_TEXT_TOO_LONG": return "文章过长，站点暂时无法生成完整语音。"
            case "TTS_BUSY": return "语音服务繁忙，请稍后重试。"
            case "TTS_TIMEOUT": return "站点生成语音超时，请稍后重试。"
            case "TTS_UPSTREAM_ERROR": return "站点无法从语音服务获取音频，请联系管理员检查服务。"
            case "TTS_INVALID_AUDIO": return "语音服务返回的 MP3 无法播放，请联系管理员。"
            default: break
            }
            switch status {
            case 401 where code == "binding_revoked": return "此设备的绑定已撤销。"
            case 401: return "请检查账号和密码，或重新登录。"
            case 403: return "当前账号无权使用该功能。"
            case 404: return "未找到内容，请检查站点地址或刷新列表。"
            case 409 where code == "binding_revoked": return "绑定已撤销，请重新绑定。"
            case 429: return "操作过于频繁，请在 \(wait ?? 60) 秒后重试。"
            case 300...399: return "网站要求跳转，请核对并输入最终站点的 HTTPS 地址。"
            default: return "请求失败（HTTP \(status)），请稍后重试。"
            }
        }
    }
}

nonisolated struct Site: Hashable, Codable, Sendable {
    let url: URL

    init(_ input: String) throws {
        let text = input.trimmingCharacters(in: .whitespacesAndNewlines)
        let value = text.contains("://") ? text : "https://" + text
        guard !text.isEmpty, !text.contains("\\"),
              var parts = URLComponents(string: value),
              let host = parts.host, !host.isEmpty,
              parts.user == nil, parts.password == nil,
              (1...65535).contains(parts.port ?? 443) else { throw ReaderError.invalidSite }
        guard parts.scheme?.lowercased() == "https" else { throw ReaderError.invalidSite }
        parts.host = host.lowercased()
        parts.scheme = parts.scheme?.lowercased()
        parts.query = nil
        parts.fragment = nil
        while parts.percentEncodedPath.hasSuffix("/") { parts.percentEncodedPath.removeLast() }
        guard let base = parts.url?.standardized else { throw ReaderError.invalidSite }
        url = base
    }

    func endpoint(_ path: String, query: [URLQueryItem] = []) -> URL {
        let target = url.appending(path: path)
        guard !query.isEmpty, var parts = URLComponents(url: target, resolvingAgainstBaseURL: false) else { return target }
        parts.queryItems = query
        // Flask and the public API both parse form-style queries. Keep literal
        // plus signs in search strings and signed image URLs intact.
        let encoded = parts.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        parts.percentEncodedQuery = encoded
        return parts.url ?? target.appending(queryItems: query)
    }

    func imageURL(_ source: String?) -> URL? {
        guard let source, !source.isEmpty else { return nil }
        if source.hasPrefix("/img-cache?") || source.hasPrefix("/img-proxy?") {
            guard let parts = URLComponents(string: source),
                  let value = parts.queryItems?.first(where: { $0.name == "url" })?.value else { return nil }
            return proxyImage(value)
        }
        return proxyImage(source)
    }

    private func proxyImage(_ source: String) -> URL? {
        guard let remote = URL(string: source), remote.isWebLink else { return nil }
        return endpoint("img-cache", query: [URLQueryItem(name: "url", value: remote.absoluteString)])
    }

    func permalink(_ article: Article) -> URL {
        var parts = URLComponents(url: url, resolvingAgainstBaseURL: false)
        if let date = article.date, date.count == 10 {
            parts?.fragment = "/article/\(date.dropFirst(2))-\(article.id)"
        }
        return parts?.url ?? url
    }
}

extension URL {
    nonisolated var isWebLink: Bool {
        ["https", "http"].contains(scheme?.lowercased()) && host != nil && user == nil && password == nil
    }
}

// The API never follows redirects, including same-site 307s carrying a password.
private final class DirectRequest: NSObject, URLSessionTaskDelegate {
    nonisolated func urlSession(_ session: URLSession, task: URLSessionTask,
                                willPerformHTTPRedirection response: HTTPURLResponse,
                                newRequest request: URLRequest,
                                completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

@MainActor final class RayAPI {
    let site: Site
    private let token: String?
    private let session: URLSession
    private var speechSession: URLSession?

    private func streamingSession() -> URLSession {
        if let speechSession { return speechSession }
        // A live response spans the whole synthesis job. Keep the normal
        // timeout for settings, login and other short requests.
        let config = session.configuration
        config.timeoutIntervalForRequest = 60
        config.timeoutIntervalForResource = 720
        let transport = URLSession(configuration: config, delegate: DirectRequest(), delegateQueue: nil)
        speechSession = transport
        return transport
    }
    private(set) var closed = false
    var unauthorized: ((Bool) -> Void)?
    var denied: (() -> Void)?

    init(site: Site, token: String? = nil, configuration: URLSessionConfiguration = .ephemeral) {
        self.site = site
        self.token = token
        let config = configuration
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.urlCache = nil
        config.timeoutIntervalForRequest = 20
        config.timeoutIntervalForResource = 120
        session = URLSession(configuration: config, delegate: DirectRequest(), delegateQueue: nil)
    }

    func close() {
        closed = true
        session.invalidateAndCancel()
        speechSession?.invalidateAndCancel()
    }

    func get<T: Decodable>(_ path: String, query: [URLQueryItem] = []) async throws -> T {
        try await call(path, query: query)
    }

    func call<T: Decodable>(_ path: String, method: String = "GET",
                            query: [URLQueryItem] = [], json: [String: Any]? = nil,
                            listener: String? = nil) async throws -> T {
        let data = try await bytes(path, method: method, query: query, json: json, listener: listener)
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        do {
            return try decoder.decode(T.self, from: data)
        } catch {
            throw ReaderError.message("站点返回的数据格式异常，请确认 RayNews 版本和地址。")
        }
    }

    func bytes(_ path: String, method: String = "GET", query: [URLQueryItem] = [],
               json: [String: Any]? = nil, listener: String? = nil) async throws -> Data {
        let request = try makeRequest(path, method: method, query: query, json: json, listener: listener)
        let (data, response) = try await session.data(for: request)
        try validate(response, body: data, request: request, path: path)
        return data
    }

    private func makeRequest(_ path: String, method: String = "GET", query: [URLQueryItem] = [],
                             json: [String: Any]? = nil, listener: String? = nil) throws -> URLRequest {
        guard !closed else { throw CancellationError() }
        let isPublic = path.hasPrefix("api/") || path == "sources/public" ||
            path == "auth/ios/capabilities" || path == "auth/ios/bind" || path == "podcast/feed.xml"
        guard isPublic || token != nil else { throw ReaderError.message("请先登录并绑定网站。") }
        guard !path.contains(".."), !path.contains(":"), !path.hasPrefix("/") else {
            throw ReaderError.invalidSite
        }
        var request = URLRequest(url: site.endpoint(path, query: query))
        request.httpMethod = method
        if !isPublic, let token {
            request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        }
        if let listener { request.setValue(listener, forHTTPHeaderField: "X-TTS-Listener") }
        if let json {
            request.httpBody = try JSONSerialization.data(withJSONObject: json)
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        return request
    }

    private func validate(_ response: URLResponse, body data: Data, request: URLRequest, path: String) throws {
        let isPublic = request.value(forHTTPHeaderField: "Authorization") == nil
        try Task.checkCancellation()
        guard !closed else { throw CancellationError() }
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        guard (200...299).contains(http.statusCode) else {
            let message = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
            let code = message?["code"] as? String
            if !isPublic && http.statusCode == 401 { unauthorized?(code == "binding_revoked") }
            if !isPublic && http.statusCode == 403 && path != "settings" { denied?() }
            throw ReaderError.response(http.statusCode, code, message?["retry_after"] as? Int)
        }
    }

    /// Use only a local API path. No tokens in URLs, redirect requests or media players.
    func streamSpeech(_ job: String, receive: @escaping @MainActor @Sendable (Data) throws -> Void) async throws {
        let path = "ai/tts/stream/" + job
        var request = try makeRequest(path)
        request.setValue("audio/mpeg", forHTTPHeaderField: "Accept")
        let (bytes, response) = try await streamingSession().bytes(for: request)
        var errorBody = Data()
        if (response as? HTTPURLResponse)?.statusCode != 200 {
            for try await byte in bytes.prefix(4096) { errorBody.append(byte) }
        }
        try validate(response, body: errorBody, request: request, path: path)
        guard response.mimeType == "audio/mpeg" else { throw URLError(.cannotDecodeContentData) }
        try await Self.deliver(bytes, receive: receive)
    }

    @concurrent private static func deliver(_ bytes: URLSession.AsyncBytes,
                                            receive: @MainActor @Sendable (Data) throws -> Void) async throws {
        var block = Data()
        for try await byte in bytes {
            block.append(byte)
            if block.count >= 4_096 {
                try Task.checkCancellation()
                try await receive(block)
                block.removeAll(keepingCapacity: true)
            }
        }
        try Task.checkCancellation()
        if !block.isEmpty { try await receive(block) }
    }

    func checkBindingSupport() async throws {
        guard site.url.scheme == "https" else { throw ReaderError.invalidSite }
        struct Capabilities: Decodable {
            let product: String
            let protocolVersion: Int
            let capabilities: [String]
        }
        do {
            let info: Capabilities = try await get("auth/ios/capabilities")
            guard info.product == "RayNews", info.protocolVersion == 1,
                  info.capabilities.contains("bind"), info.capabilities.contains("revoke") else {
                throw ReaderError.unsupported
            }
        } catch ReaderError.response(404, _, _) {
            throw ReaderError.unsupported
        } catch ReaderError.message {
            throw ReaderError.unsupported
        }
    }
}
