import Foundation
import Observation

/// Keep public corrections separate from permission-dependent title variants.
/// Cursors are for this live session only. Cached feeds remain usable offline.
@MainActor @Observable final class ArticleUpdates {
    private struct Change: Decodable {
        let id: Int
        let title: String?
    }
    private struct Changes: Decodable {
        let cursor: String
        let items: [Change]
        let hasMore: Bool?
        let reset: Bool?
        let access: Access?
    }

    private var publicCursor = ""
    private var privateCursor = ""
    private var serial = 0
    private(set) var versions: [Int: Int] = [:]

    func clearPrivate() {
        serial += 1
        privateCursor = ""
        versions.removeAll()
    }

    func pollPublic(_ reader: ReaderSession) async {
        // Limit the catch-up work in one refresh. The next refresh resumes the cursor.
        for _ in 0..<4 {
            let before = publicCursor
            let query = [URLQueryItem(name: "since", value: before)]
            guard let changes: Changes = try? await reader.api.get("api/news/title-updates", query: query),
                  !reader.api.closed, !Task.isCancelled, before == publicCursor else { return }
            publicCursor = changes.cursor
            if !changes.items.isEmpty {
                var updates: [Int: String] = [:]
                for item in changes.items {
                    if let title = item.title, !title.isEmpty, !reader.deleted.contains(item.id) {
                        updates[item.id] = title
                    }
                }
                reader.library.applyTitles(updates)
            }
            if changes.items.count < 500 || changes.cursor == before { break }
        }
    }

    func pollPrivate(_ reader: ReaderSession) async {
        guard reader.canUseAccount, let access = reader.access, access.viewSummary || access.viewTranslation ||
                access.viewTitleTranslation || access.viewTitleShortening else { return }
        let version = serial
        for _ in 0..<4 {
            let before = privateCursor
            let query = [URLQueryItem(name: "since", value: before)]
            guard let changes: Changes = try? await reader.api.get("ai/result-updates", query: query),
                  reader.canUseAccount, !Task.isCancelled, version == serial, before == privateCursor else { return }
            guard changes.access == access else { await reader.loadPreferences(); return }
            privateCursor = changes.cursor
            let ids = changes.reset == true ? Array(reader.titles.keys) : changes.items.map(\.id)
            for id in ids { versions[id, default: 0] += 1 }
            await reader.invalidateTitles(Set(ids))
            if changes.hasMore != true || changes.cursor == before { break }
        }
    }
}
