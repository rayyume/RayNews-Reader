import Foundation
import Network
import Observation
import UIKit

@MainActor @Observable final class ReaderSession: Identifiable {
    let id = UUID()
    let api: RayAPI
    let library: ReadingLibrary
    let expiresAt: TimeInterval?
    private(set) var user: Account?
    private(set) var binding: DeviceBinding?
    private(set) var preferences: Preferences?
    private(set) var catalog: SourceCatalog?
    private(set) var inbox = Inbox(items: [], unread: 0)
    private(set) var favorites: [Article]
    private(set) var digest: DailyDigest?
    private(set) var titles: [Int: AIResult] = [:]
    private(set) var pendingFavorites: Set<Int> = []
    private(set) var offline = false
    private(set) var verified = false
    private(set) var refreshVersion = 0
    private(set) var lastError: String?
    private(set) var avatar: UIImage?
    var alert: String?
    var access: Access? { preferences?.access }
    var site: Site { api.site }
    var signedIn: Bool { user != nil }
    var canUseAccount: Bool { signedIn && verified && !offline }
    var digestUnread: Bool { digest?.status == "completed" && library.history.lastDigest != digest?.date }
    let player = AudioPlayer()
    let updates = ArticleUpdates()
    var deleted: Set<Int> { library.removedByServer }
    private var lastFullRefresh = Date.distantPast

    private let monitor: NWPathMonitor?
    private var networkAvailable = true
    private var networkRevision = 0
    private var refreshOnReconnect = false
    private var wifi = false
    private var accountVersion = 0
    private var favoriteVersion = 0
    private var inboxVersion = 0
    private var syncing = false
    private var downloads: [Int: Task<Void, Never>] = [:]
    private var automaticDownloads: Set<Int> = []
    private var autoDownloadAllowed: Bool {
        wifi || UserDefaults.standard.bool(forKey: "allowCellularDownload")
    }

    init(site: Site, login: LoginResult?, monitor: NWPathMonitor? = NWPathMonitor(),
         configuration: URLSessionConfiguration = .ephemeral) {
        self.monitor = monitor
        api = RayAPI(site: site, token: login?.token, configuration: configuration)
        library = ReadingLibrary(site: site, accountID: login?.user.id)
        user = login?.user
        binding = login?.binding
        expiresAt = login?.expiresAt
        catalog = library.catalog
        favorites = library.feed("favorites")?.articles ?? []
        api.denied = { [weak self] in
            Task { await self?.loadPreferences() }
        }
        monitor?.pathUpdateHandler = { [weak self] path in
            let wifi = path.usesInterfaceType(.wifi) || path.usesInterfaceType(.wiredEthernet)
            let online = path.status == .satisfied
            Task { @MainActor in await self?.connectivityChanged(online: online, wifi: wifi) }
        }
        monitor?.start(queue: DispatchQueue(label: "RayNews.Connection"))
    }

    func connectivityChanged(online: Bool, wifi: Bool) async {
        guard !api.closed else { return }
        let wasOffline = offline
        let gainedWifi = !self.wifi && wifi
        self.wifi = online && wifi
        if online != networkAvailable { networkRevision += 1 }
        networkAvailable = online
        offline = !online
        if !online {
            clearPrivateResults()
        } else if wasOffline {
            if syncing {
                refreshOnReconnect = true
                return
            }
            await refresh()
            resumeDownloads(retryIncomplete: true)
        } else {
            resumeDownloads(retryIncomplete: gainedWifi)
        }
    }

    func close() {
        monitor?.cancel()
        downloads.values.forEach { $0.cancel() }
        downloads.removeAll()
        automaticDownloads.removeAll()
        player.stop()
        api.close()
        library.close()
    }

    private func clearPrivateResults() {
        for id in Array(downloads.keys) { pauseDownload(id) }
        verified = false
        accountVersion += 1
        preferences = nil
        titles.removeAll()
        updates.clearPrivate()
        inbox.items = []
        digest = nil
        player.stop()
    }

    func refresh(periodic: Bool = false) async {
        guard !syncing, networkAvailable, !api.closed else { return }
        let revision = networkRevision
        syncing = true
        defer {
            syncing = false
            if refreshOnReconnect && networkAvailable && !api.closed {
                refreshOnReconnect = false
                Task {
                    await refresh()
                    resumeDownloads(retryIncomplete: true)
                }
            }
        }
        lastError = nil
        let initial = lastFullRefresh == .distantPast
        let full = !periodic || Date().timeIntervalSince(lastFullRefresh) > 300
        if signedIn {
            if let expiresAt, expiresAt <= Date().timeIntervalSince1970 {
                api.unauthorized?(false)
                return
            }
            do {
                let account: Account = try await api.get("auth/me")
                guard revision == networkRevision else { return }
                guard account.id == user?.id else {
                    api.unauthorized?(true)
                    return
                }
                user = account
                verified = true
                offline = false
                await loadPreferences()
                guard canUseAccount else { return }
                let refreshDevices = full || binding?.emailStatus == "pending"
                async let devices: Void = refreshDevices ? loadBinding() : ()
                async let notices: Void = loadInbox()
                async let saved: Void = full ? loadFavorites() : ()
                async let daily: Void = loadDigest()
                async let photo: Void = full ? loadAvatar() : ()
                async let changed: Void = updates.pollPrivate(self)
                _ = await (devices, notices, saved, daily, photo, changed)
            } catch {
                if api.closed || Task.isCancelled || revision != networkRevision { return }
                clearPrivateResults()
                offline = error is URLError
                lastError = error.localizedDescription
                return
            }
        }
        guard revision == networkRevision, !api.closed else { return }
        if full || catalog == nil || offline {
            do {
                let result: SourceCatalog = try await api.get("sources/public")
                guard revision == networkRevision else { return }
                catalog = result
                library.saveCatalog(result)
                offline = false
                lastFullRefresh = Date()
            } catch {
                if revision == networkRevision && error is URLError && !Task.isCancelled {
                    offline = true
                    clearPrivateResults()
                }
            }
        }
        guard revision == networkRevision else { return }
        if !offline { await updates.pollPublic(self) }
        if !api.closed { refreshVersion += 1 }
        resumeDownloads(retryIncomplete: initial)
    }

    func loadPreferences() async {
        guard canUseAccount else { return }
        let version = accountVersion
        do {
            let result: Preferences = try await api.get("settings")
            guard version == accountVersion else { return }
            apply(result)
            lastError = nil
        } catch {
            guard version == accountVersion, !Task.isCancelled else { return }
            lastError = error.localizedDescription
            apply(nil)
        }
    }

    private func apply(_ value: Preferences?) {
        if value?.access != access {
            titles.removeAll()
            updates.clearPrivate()
            digest = nil
            if player.isSpeech { player.stop() }
            accountVersion += 1
        }
        preferences = value
    }

    func updatePreferences(_ changes: [String: Any]) async throws {
        let updated: Preferences = try await api.call("settings", method: "PUT", json: changes)
        guard canUseAccount else { return }
        apply(updated)
        await loadDigest()
        await loadInbox()
        refreshVersion += 1
    }

    private func loadBinding() async {
        if let list: Items<DeviceBinding> = try? await api.get("auth/ios/bindings"),
           let current = list.items.first(where: { $0.id == binding?.id }) {
            binding = current
        }
    }

    func loadAvatar() async {
        guard let path = user?.avatarUrl, path.hasPrefix("/avatars/"),
              let parts = URLComponents(string: path), !parts.path.contains("..") else {
            avatar = nil
            return
        }
        let request = site.endpoint(String(parts.path.dropFirst()), query: parts.queryItems ?? [])
        let publicSession = URLSession(configuration: .ephemeral)
        defer { publicSession.finishTasksAndInvalidate() }
        guard let (data, _) = try? await publicSession.data(from: request), user?.avatarUrl == path,
              !api.closed else { return }
        avatar = UIImage(data: data)
    }

    func changeProfile(name: String, image: Data?) async throws {
        guard canUseAccount else { throw ReaderError.message("请联网后再更新个人资料。") }
        if let image, image.count > 500 * 1024 { throw ReaderError.message("头像过大，请选择较小的图片。") }
        let changingName = user?.nickname != name
        if changingName {
            do {
                user = try await api.call("auth/me", method: "PUT", json: ["nickname": name])
            } catch ReaderError.response(404, _, _) {
                throw ReaderError.message("昵称可能已被使用，请换一个昵称后重试。")
            }
        }
        guard let image else { return }
        do {
            struct Avatar: Decodable { let avatarUrl: String }
            let _: Avatar = try await api.call("auth/me/avatar", method: "PUT",
                                               json: ["image": "data:image/jpeg;base64," + image.base64EncodedString()])
            user = try await api.get("auth/me")
            await loadAvatar()
        } catch {
            if changingName && !api.closed {
                throw ReaderError.message("昵称已保存，未能确认头像更新。请刷新后重试。")
            }
            throw error
        }
    }

    func loadTitles(for articles: [Article]) async {
        let missing = articles.map(\.id).filter { titles[$0] == nil }
        await loadTitleIDs(missing)
    }

    func invalidateTitles(_ ids: Set<Int>) async {
        let changed = ids.filter { titles.removeValue(forKey: $0) != nil }
        await loadTitleIDs(Array(changed))
    }

    private func loadTitleIDs(_ articleIDs: [Int]) async {
        guard canUseAccount, let access, access.viewTitleShortening || access.viewTitleTranslation ||
                access.viewSummary || access.viewTranslation, !articleIDs.isEmpty else { return }
        struct Batch: Decodable { let items: [String: AIResult]; let access: Access }
        let version = accountVersion
        let ids = articleIDs.prefix(200).map(String.init).joined(separator: ",")
        let versions = updates.versions
        do {
            let response: Batch = try await api.get("ai/results", query: [
                URLQueryItem(name: "ids", value: ids), URLQueryItem(name: "fields", value: "titles")
            ])
            guard version == accountVersion, canUseAccount else { return }
            guard response.access == access else {
                await loadPreferences()
                return
            }
            for (id, value) in response.items {
                if let id = Int(id), updates.versions[id] == versions[id] { titles[id] = value }
            }
        } catch {
            if case ReaderError.response(403, _, _) = error { titles.removeAll() }
        }
    }

    func loadDigest() async {
        guard canUseAccount, access?.viewDailyDigest == true else { digest = nil; return }
        let version = accountVersion
        do {
            let result: DailyDigest = try await api.get("ai/daily-summary/today")
            if version == accountVersion { digest = result }
        } catch {
            if version == accountVersion { digest = nil }
        }
    }

    func loadInbox() async {
        guard canUseAccount else { return }
        inboxVersion += 1
        let version = inboxVersion
        do {
            let result: Inbox = try await api.get("notifications")
            if version == inboxVersion && canUseAccount { inbox = result }
        } catch {
            if version == inboxVersion && !Task.isCancelled { lastError = error.localizedDescription }
        }
    }

    func updateInbox(_ path: String, delete: Bool = false) async {
        do {
            let _: Confirmation = try await api.call("notifications/" + path, method: delete ? "DELETE" : "POST")
            await loadInbox()
        } catch { alert = error.localizedDescription }
    }

    func loadFavorites() async {
        guard canUseAccount, pendingFavorites.isEmpty else { return }
        favoriteVersion += 1
        let version = favoriteVersion
        do {
            let saved: Items<Article> = try await api.get("favorites")
            guard favoriteVersion == version, canUseAccount else { return }
            favorites = saved.items.filter { !deleted.contains($0.id) }
            let ids = Set(favorites.map(\.id))
            for id in library.history.downloads.keys where !ids.contains(id) { cancelDownload(id) }
            library.storeFeed(favorites, key: "favorites")
            await loadTitles(for: favorites)
        } catch {
            if !Task.isCancelled { lastError = error.localizedDescription }
        }
    }

    func isFavorite(_ id: Int) -> Bool { favorites.contains { $0.id == id } }

    func toggleFavorite(_ article: Article) async {
        let id = article.id
        guard canUseAccount else { alert = "请联网登录后再修改收藏。"; return }
        guard pendingFavorites.insert(id).inserted else { return }
        favoriteVersion += 1
        defer { pendingFavorites.remove(id) }
        let adding = !isFavorite(id)
        do {
            if adding {
                let _: Confirmation = try await api.call("favorites", method: "POST", json: ["article_id": id])
            } else {
                let _: Confirmation = try await api.call("favorites/\(id)", method: "DELETE")
            }
        } catch {
            struct Status: Decodable { let favorited: Bool }
            guard let status: Status = try? await api.get("favorites/\(id)/status"), status.favorited == adding else {
                alert = error.localizedDescription
                return
            }
        }
        guard !api.closed else { return }
        if adding {
            favorites.insert(article.metadata, at: 0)
            library.history.downloads[id] = .waiting
            resumeDownloads()
        } else {
            favorites.removeAll { $0.id == id }
            cancelDownload(id)
        }
        library.storeFeed(favorites, key: "favorites")
    }

    func article(_ id: Int) async throws -> Article {
        guard !api.closed else { throw CancellationError() }
        if offline {
            if let cached = library.cachedArticle(id) { return cached }
            throw URLError(.notConnectedToInternet)
        }
        let data = try await api.bytes("api/news/\(id)")
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        struct Problem: Decodable { let error: String }
        if let problem = try? decoder.decode(Problem.self, from: data) {
            if problem.error == "not found" {
                cancelDownload(id)
                player.removeArticle(id)
                favorites.removeAll { $0.id == id }
                titles.removeValue(forKey: id)
                library.deleteArticle(id, removedByServer: true)
                throw ReaderError.message("这篇文章已删除。")
            }
            throw ReaderError.message("正文暂时无法读取。")
        }
        let article = try decoder.decode(Article.self, from: data)
        guard article.id == id else { throw ReaderError.message("文章编号不匹配。") }
        guard !deleted.contains(id) else { throw ReaderError.message("这篇文章已删除。") }
        library.saveArticle(article)
        return article
    }

    private func pauseDownload(_ id: Int) {
        downloads.removeValue(forKey: id)?.cancel()
        automaticDownloads.remove(id)
        library.history.downloads[id] = .waiting
    }

    func cancelDownload(_ id: Int) {
        downloads.removeValue(forKey: id)?.cancel()
        automaticDownloads.remove(id)
        library.history.downloads[id] = nil
    }

    func resumeDownloads(retryIncomplete: Bool = false) {
        guard canUseAccount else { return }
        guard autoDownloadAllowed else {
            for id in automaticDownloads { pauseDownload(id) }
            return
        }
        if retryIncomplete {
            for (id, state) in library.history.downloads where state == .partial || state == .needsSpace {
                library.history.downloads[id] = .waiting
            }
        }
        for (id, state) in library.history.downloads where state == .waiting && downloads.count < 2 {
            if isFavorite(id) { download(id, automatic: true) }
        }
    }

    func download(_ id: Int, automatic: Bool = false) {
        guard canUseAccount, isFavorite(id), downloads[id] == nil else { return }
        guard library.hasDownloadSpace() else {
            library.history.downloads[id] = .needsSpace
            return
        }
        if automatic { automaticDownloads.insert(id) }
        library.history.downloads[id] = .loading
        downloads[id] = Task {
            defer {
                if !Task.isCancelled {
                    downloads[id] = nil
                    automaticDownloads.remove(id)
                    resumeDownloads()
                }
            }
            do {
                let detail: Article
                if let cached = library.cachedArticle(id) { detail = cached }
                else { detail = try await article(id) }
                let ready = try await library.saveImages(for: detail)
                try Task.checkCancellation()
                library.history.downloads[id] = ready ? .saved : .partial
            } catch {
                guard !Task.isCancelled, !api.closed else { return }
                if (error as? CocoaError)?.code == .fileWriteOutOfSpace || !library.hasDownloadSpace() {
                    library.history.downloads[id] = .needsSpace
                } else {
                    library.history.downloads[id] = library.hasArticle(id) ? .partial : .failed
                }
            }
        }
    }
}
