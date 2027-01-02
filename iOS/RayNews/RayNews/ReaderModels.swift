import Foundation

nonisolated struct Article: Identifiable, Codable, Hashable, Sendable {
    let id: Int
    var title: String
    let source: String?
    let displaySource: String?
    let displaySourceKey: String?
    let groupSource: String?
    let feedSource: String?
    let date: String?
    let time: String?
    let timestamp: Int?
    let thumb: String?
    let hasFullContent: Int?
    let telegraphUrl: String?
    let summary: String?
    private(set) var bodyHtml: String?

    var metadata: Article {
        var copy = self
        copy.bodyHtml = nil
        return copy
    }

    var label: String {
        [displaySource, groupSource, source, feedSource].compactMap { $0 }.first { !$0.isEmpty } ?? ""
    }

    var original: URL? {
        guard let telegraphUrl, let url = URL(string: telegraphUrl), url.isWebLink else { return nil }
        return url
    }

    var published: String { [date, time].compactMap { $0 }.joined(separator: " ") }

    // The favorites endpoint uses article_id. Use one public model throughout the reader.
    enum CodingKeys: String, CodingKey {
        case id, title, source, displaySource, displaySourceKey, groupSource, feedSource
        case date, time, timestamp, thumb, hasFullContent, telegraphUrl, summary, bodyHtml
    }

    init(from decoder: Decoder) throws {
        enum FavoriteKey: String, CodingKey { case articleId }
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        id = try fields.decodeIfPresent(Int.self, forKey: .id)
            ?? decoder.container(keyedBy: FavoriteKey.self).decode(Int.self, forKey: .articleId)
        title = try fields.decodeIfPresent(String.self, forKey: .title) ?? "无标题"
        source = try fields.decodeIfPresent(String.self, forKey: .source)
        displaySource = try fields.decodeIfPresent(String.self, forKey: .displaySource)
        displaySourceKey = try fields.decodeIfPresent(String.self, forKey: .displaySourceKey)
        groupSource = try fields.decodeIfPresent(String.self, forKey: .groupSource)
        feedSource = try fields.decodeIfPresent(String.self, forKey: .feedSource)
        date = try fields.decodeIfPresent(String.self, forKey: .date)
        time = try fields.decodeIfPresent(String.self, forKey: .time)
        timestamp = try fields.decodeIfPresent(Int.self, forKey: .timestamp)
        thumb = try fields.decodeIfPresent(String.self, forKey: .thumb)
        hasFullContent = try fields.decodeIfPresent(Int.self, forKey: .hasFullContent)
        telegraphUrl = try fields.decodeIfPresent(String.self, forKey: .telegraphUrl)
        summary = try fields.decodeIfPresent(String.self, forKey: .summary)
        bodyHtml = try fields.decodeIfPresent(String.self, forKey: .bodyHtml)
    }
}

struct NewsPage: Decodable {
    let items: [Article]
    let page: Int
    let total: Int
    let nextCursor: String?
    let after: String?
}

struct SourceCatalog: Codable {
    struct Source: Codable, Identifiable {
        let source: String
        let label: String?
        let category: String?
        var id: String { source }
        var name: String { label?.isEmpty == false ? label! : source }
    }
    let categories: [String]
    let categoryNames: [String: String]
    let sources: [Source]
}

struct Account: Codable, Identifiable {
    let id: Int
    let email: String
    let nickname: String
    let role: String
    let avatarUrl: String?
    var name: String { nickname.isEmpty ? email : nickname }
}

struct DeviceBinding: Codable, Identifiable {
    let id: String
    let createdAt: String
    let emailStatus: String

    var shortID: String { String(id.prefix(8)) }
    var localDate: String {
        guard let date = try? Date(createdAt, strategy: .iso8601) else { return createdAt }
        return date.formatted(date: .abbreviated, time: .shortened)
    }

    var mailDescription: String {
        switch emailStatus {
        case "pending": "安全邮件待发送"
        case "accepted": "邮件服务已接受发送请求"
        case "failed": "安全邮件发送失败"
        case "unconfigured": "站点尚未配置邮件服务"
        default: "安全邮件发送状态待确认"
        }
    }
}

struct LoginResult: Codable {
    let token: String
    let expiresAt: TimeInterval
    var user: Account
    var binding: DeviceBinding
}

struct Items<Element: Decodable>: Decodable {
    let items: [Element]
}

struct Confirmation: Decodable {
    let ok: Bool
}

struct InboxItem: Decodable, Identifiable {
    let id: Int
    let title: String
    let body: String
    let format: String?
    let createdAt: String
    var readAt: String?
}

struct Inbox: Decodable {
    var items: [InboxItem]
    var unread: Int
}

struct Access: Decodable, Equatable {
    let permissions: [String: Bool]
    let services: [String: Bool]
    let viewSummary: Bool
    let viewTranslation: Bool
    let viewTitleTranslation: Bool
    let viewTitleShortening: Bool
    let viewDailyDigest: Bool
    let viewTts: Bool
}

struct Preferences: Decodable {
    let access: Access
    let themePreference: String
    let dailySummaryEnabled: Bool
    let dailySummaryInappEnabled: Bool
    let notificationConfig: NoticeSettings?

    struct NoticeSettings: Decodable {
        struct Sender: Decodable { let toEmail: String? }
        let resend: Sender?
    }
}

struct DailyDigest: Decodable {
    let status: String
    let date: String?
    let summary: String?
    let updatedAt: String?
    let articleCount: Int?
    let generateAt: String?
    let timezone: String?
    let error: String?
}

struct AIResult: Decodable {
    let summary: String?
    let translation: String?
    let titleSummary: String?
    let titleTranslation: String?
    let translatedTitleSummary: String?
    let hasSummary: Bool?
    let hasTranslation: Bool?
    let access: Access?

    var translatedHTML: String? {
        struct Translation: Decodable { let html: String }
        guard let translation = translation?.trimmingCharacters(in: .whitespacesAndNewlines) else { return nil }
        if translation.hasPrefix("<") { return translation } // Older sites stored the sanitized HTML directly.
        guard let value = try? JSONDecoder().decode(Translation.self, from: Data(translation.utf8)),
              !value.html.isEmpty else { return nil }
        return value.html
    }

    func title(for article: Article, access: Access?) -> String {
        guard let access else { return article.title }
        if access.viewTitleTranslation, access.viewTitleShortening,
           let translatedTitleSummary, !translatedTitleSummary.isEmpty { return translatedTitleSummary }
        if access.viewTitleTranslation, let titleTranslation, !titleTranslation.isEmpty { return titleTranslation }
        if access.viewTitleShortening, let titleSummary, !titleSummary.isEmpty { return titleSummary }
        return article.title
    }
}
