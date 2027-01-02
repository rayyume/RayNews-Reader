import CryptoKit
import Foundation
import ImageIO
import Observation
import UIKit

nonisolated extension String {
    var cacheName: String {
        SHA256.hash(data: Data(utf8)).map { String(format: "%02x", $0) }.joined()
    }
}

enum DownloadState: String, Codable {
    case waiting, loading, partial, saved, failed, needsSpace

    var label: String {
        switch self {
        case .waiting: "等待 Wi-Fi"
        case .loading: "正在下载"
        case .partial: "正文可读，部分图片待下载"
        case .saved: "已离线保存"
        case .failed: "下载失败"
        case .needsSpace: "空间不足，已暂停下载"
        }
    }
}

struct ReadingHistory: Codable {
    var read: Set<Int> = []
    var paragraphs: [String: Int] = [:]
    var fractions: [String: Double]?
    var positions: [String: Int] = [:]
    var offsets: [String: Double]?
    var rowTops: [String: Double]?
    var downloads: [Int: DownloadState] = [:]
    var lastDigest: String?
}

nonisolated struct StoredFeed: Codable, Sendable {
    let articles: [Article]
    let updated: Date
}

@MainActor @Observable final class ReadingLibrary {
    private let root: URL
    private let site: Site
    private let availableCapacity: () -> Int64?
    private let images: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.urlCache = nil
        config.timeoutIntervalForRequest = 20
        return URLSession(configuration: config)
    }()
    private let fileManager = FileManager.default
    private var closed = false
    private var generation = 0
    private(set) var removedByServer = Set<Int>()
    private var storedIDs = Set<Int>()
    private var correctedTitles: [Int: String] = [:]
    private var pendingImages: [URL: Task<Data, Error>] = [:]
    private var imageCache = NSCache<NSString, UIImage>()
    private var lastTrim = Date.distantPast
    private var bytesSinceTrim = 0
    var history: ReadingHistory {
        didSet { save(history, at: root.appending(path: "history.json")) }
    }
    var storageError: String?

    init(site: Site, accountID: Int?, availableCapacity: @escaping () -> Int64? = {
        try? URL.applicationSupportDirectory.resourceValues(
            forKeys: [.volumeAvailableCapacityForImportantUsageKey]
        ).volumeAvailableCapacityForImportantUsage
    }) {
        self.site = site
        self.availableCapacity = availableCapacity
        let scope = site.url.absoluteString + "|" + (accountID.map(String.init) ?? "guest")
        root = URL.applicationSupportDirectory.appending(path: "RayNews/" + scope.cacheName)
        let saved = root.appending(path: "history.json")
        history = (try? JSONDecoder().decode(ReadingHistory.self, from: Data(contentsOf: saved))) ?? ReadingHistory()
        imageCache.totalCostLimit = 40 * 1024 * 1024
        for (id, state) in history.downloads where state == .loading {
            history.downloads[id] = .waiting
        }
        trim()
        for (id, state) in history.downloads where (state == .saved || state == .partial) && !storedIDs.contains(id) {
            history.downloads[id] = .waiting
        }
    }

    // A synchronous owner (including XCTest and UIKit) can release this store
    // outside a Swift task. Session invalidation needs no actor hop.
    nonisolated deinit {
        images.invalidateAndCancel()
    }

    // Keep working space for metadata and the atomic replacement of the history file.
    func hasDownloadSpace(for bytes: Int = 0) -> Bool {
        guard !closed else { return false }
        guard let capacity = availableCapacity() else { return true }
        if capacity < 16 * 1024 * 1024 + Int64(bytes) {
            storageError = "设备剩余空间不足，已暂停下载。请清理普通缓存或移除不需要的下载。"
            return false
        }
        storageError = nil
        return true
    }

    private func articleDirectory(_ id: Int) -> URL {
        root.appending(path: "articles/\(id)")
    }

    private func prepare(_ folder: URL) throws {
        guard !closed else { throw CancellationError() }
        try fileManager.createDirectory(at: folder, withIntermediateDirectories: true)
        var directory = root
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try directory.setResourceValues(values)
    }

    @discardableResult
    private func save<T: Encodable>(_ value: T, at target: URL) -> Bool {
        guard !closed else { return false }
        do {
            try prepare(target.deletingLastPathComponent())
            let bytes = try JSONEncoder().encode(value)
            try bytes.write(to: target, options: [.atomic, .completeFileProtection])
            bytesSinceTrim += bytes.count
            return true
        } catch {
            storageError = "无法写入离线内容，请检查设备剩余空间。"
            return false
        }
    }

    private func load<T: Decodable>(_ type: T.Type, at target: URL) -> T? {
        guard !closed, let data = try? Data(contentsOf: target) else { return nil }
        return try? JSONDecoder().decode(type, from: data)
    }

    private func listPath(_ key: String) -> URL {
        root.appending(path: key == "favorites" ? "favorites.json" : "lists/" + key.cacheName)
    }

    // An older response can arrive after a title update or an offline cleanup.
    // Apply the latest public title to every new copy of a row.
    func corrected(_ item: Article) -> Article {
        guard let title = correctedTitles[item.id] else { return item }
        var copy = item
        copy.title = title
        return copy
    }

    func rememberFeedPosition(_ id: Int?, offset: CGFloat, rowTop: CGFloat? = nil, key: String) {
        guard !closed else { return }
        let anchor = offset >= 5 ? id : nil
        if let anchor, removedByServer.contains(anchor) { return }
        let y = anchor == nil ? nil : Double(offset)
        let top = anchor == nil ? nil : rowTop.map { Double($0) }
        guard history.positions[key] != anchor || history.offsets?[key] != y || history.rowTops?[key] != top else { return }
        var record = history
        record.positions[key] = anchor
        var offsets = record.offsets ?? [:]
        offsets[key] = y
        record.offsets = offsets
        var rowTops = record.rowTops ?? [:]
        rowTops[key] = top
        record.rowTops = rowTops
        history = record
    }

    func storeFeed(_ articles: [Article], key: String) {
        let limit = key == "favorites" ? articles.count : 150
        let rows = articles.lazy.filter { !self.removedByServer.contains($0.id) }.prefix(limit)
        save(StoredFeed(articles: rows.map { corrected($0.metadata) }, updated: Date()), at: listPath(key))
        trim()
    }

    func feed(_ key: String) -> StoredFeed? {
        load(StoredFeed.self, at: listPath(key))
    }

    func saveCatalog(_ catalog: SourceCatalog) {
        save(catalog, at: root.appending(path: "lists/sources"))
    }

    var catalog: SourceCatalog? {
        load(SourceCatalog.self, at: root.appending(path: "lists/sources"))
    }

    func saveArticle(_ article: Article) {
        guard !closed, !Task.isCancelled, !removedByServer.contains(article.id) else { return }
        if save(corrected(article), at: articleDirectory(article.id).appending(path: "article.json")) {
            storedIDs.insert(article.id)
        }
        trim()
    }

    func cachedArticle(_ id: Int) -> Article? {
        let folder = articleDirectory(id)
        guard let article = load(Article.self, at: folder.appending(path: "article.json")) else { return nil }
        try? fileManager.setAttributes([.modificationDate: Date()], ofItemAtPath: folder.path)
        return article
    }

    func hasArticle(_ id: Int) -> Bool {
        !closed && storedIDs.contains(id)
    }

    func deleteArticle(_ id: Int, removedByServer: Bool = false) {
        guard !closed else { return }
        let directory = articleDirectory(id)
        for (path, task) in pendingImages where path.deletingLastPathComponent().path == directory.path {
            task.cancel()
        }
        imageCache.removeAllObjects()
        storedIDs.remove(id)
        history.downloads[id] = nil
        try? fileManager.removeItem(at: directory)
        if removedByServer {
            self.removedByServer.insert(id)
            correctedTitles[id] = nil
            var record = history
            record.read.remove(id)
            for key in ["\(id)-original", "\(id)-translation"] {
                record.paragraphs[key] = nil
                record.fractions?[key] = nil
            }
            for (key, position) in record.positions where position == id {
                record.positions[key] = nil
                record.offsets?[key] = nil
                record.rowTops?[key] = nil
            }
            history = record
            for list in listFiles() + [listPath("favorites")] {
                guard let feed = load(StoredFeed.self, at: list), feed.articles.contains(where: { $0.id == id }) else { continue }
                save(StoredFeed(articles: feed.articles.filter { $0.id != id }, updated: feed.updated), at: list)
            }
        }
    }

    private func listFiles() -> [URL] {
        (try? fileManager.contentsOfDirectory(at: root.appending(path: "lists"),
                                              includingPropertiesForKeys: [.contentModificationDateKey, .fileSizeKey])) ?? []
    }

    func applyTitles(_ changes: [Int: String]) {
        guard !closed, !changes.isEmpty else { return }
        correctedTitles.merge(changes) { _, latest in latest }
        for (id, title) in changes where storedIDs.contains(id) {
            let folder = articleDirectory(id)
            let file = folder.appending(path: "article.json")
            guard var item = load(Article.self, at: file), item.title != title else { continue }
            item.title = title
            save(item, at: file)
        }
        for file in listFiles() + [listPath("favorites")] {
            guard let feed = load(StoredFeed.self, at: file),
                  feed.articles.contains(where: { changes[$0.id] != nil }) else { continue }
            let items = feed.articles.map { item in
                var copy = item
                if let title = changes[item.id] { copy.title = title }
                return copy
            }
            save(StoredFeed(articles: items, updated: feed.updated), at: file)
        }
    }

    func search(_ query: String) async -> [Article] {
        let path = root.appending(path: "articles")
        let lists = listFiles() + [listPath("favorites")]
        let results = await Task.detached(priority: .userInitiated) {
            let folders = (try? FileManager.default.contentsOfDirectory(at: path, includingPropertiesForKeys: nil)) ?? []
            let decoder = JSONDecoder()
            var matches: [Int: Article] = [:]
            for file in lists {
                guard let data = try? Data(contentsOf: file),
                      let feed = try? decoder.decode(StoredFeed.self, from: data) else { continue }
                for item in feed.articles where item.title.localizedCaseInsensitiveContains(query) { matches[item.id] = item }
            }
            for folder in folders {
                guard let data = try? Data(contentsOf: folder.appending(path: "article.json")),
                      let article = try? decoder.decode(Article.self, from: data) else { continue }
                let body = ArticleContent.parse(article.bodyHtml ?? article.summary ?? "", baseURL: article.original)
                if article.title.localizedCaseInsensitiveContains(query) ||
                    body.contains(where: { $0.plain.localizedCaseInsensitiveContains(query) }) {
                    matches[article.id] = article.metadata
                }
            }
            return matches.values.sorted { ($0.timestamp ?? 0, $0.id) > ($1.timestamp ?? 0, $1.id) }
        }.value
        return closed ? [] : results
    }

    private func fetchImage(_ url: URL) async throws -> Data {
        let (data, response) = try await images.data(from: url)
        try Task.checkCancellation()
        guard !closed else { throw CancellationError() }
        guard (response as? HTTPURLResponse)?.statusCode == 200,
              data.count < 32 * 1024 * 1024,
              CGImageSourceCreateWithData(data as CFData, nil) != nil else {
            throw ReaderError.message("图片不可用。")
        }
        return data
    }

    private func imageData(_ url: URL, id: Int, cacheable: Bool = true) async throws -> Data {
        guard !closed else { throw CancellationError() }
        guard !removedByServer.contains(id) else { throw CancellationError() }
        if !cacheable { return try await fetchImage(url) }
        let folder = articleDirectory(id)
        let path = folder.appending(path: url.absoluteString.cacheName)
        if let data = try? Data(contentsOf: path, options: .mappedIfSafe) { return data }
        if let task = pendingImages[path] { return try await task.value }
        let version = generation
        let task = Task {
            let data = try await fetchImage(url)
            guard version == generation || history.downloads[id] != nil else { throw CancellationError() }
            guard hasDownloadSpace(for: data.count) else { throw CocoaError(.fileWriteOutOfSpace) }
            try prepare(folder)
            try data.write(to: path, options: [.atomic, .completeFileProtection])
            bytesSinceTrim += data.count
            trim()
            return data
        }
        pendingImages[path] = task
        defer { pendingImages[path] = nil }
        return try await task.value
    }

    func image(_ url: URL, id: Int, pixels: Int, cacheable: Bool = true) async throws -> UIImage {
        let key = "\(id)-\(pixels)-\(url.absoluteString)" as NSString
        if cacheable, let cached = imageCache.object(forKey: key) { return cached }
        let data = try await imageData(url, id: id, cacheable: cacheable)
        let decoded = await Task.detached(priority: .userInitiated) {
            guard let source = CGImageSourceCreateWithData(data as CFData, nil) else { return nil as CGImage? }
            let options: [CFString: Any] = [
                kCGImageSourceCreateThumbnailFromImageAlways: true,
                kCGImageSourceCreateThumbnailWithTransform: true,
                kCGImageSourceThumbnailMaxPixelSize: pixels,
                kCGImageSourceShouldCacheImmediately: true
            ]
            return CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary)
        }.value
        try Task.checkCancellation()
        guard !closed, let decoded else { throw URLError(.cannotDecodeContentData) }
        let image = UIImage(cgImage: decoded)
        if cacheable { imageCache.setObject(image, forKey: key, cost: decoded.bytesPerRow * decoded.height) }
        return image
    }

    func saveImages(for article: Article) async throws -> Bool {
        guard hasArticle(article.id) else { throw ReaderError.message("请检查设备剩余空间。") }
        let blocks = await Task.detached {
            ArticleContent.parse(article.bodyHtml ?? "", baseURL: article.original)
        }.value
        let urls = Set(([article.thumb] + blocks.map(\.image)).compactMap { site.imageURL($0) })
        var complete = true
        for url in urls {
            try Task.checkCancellation()
            do { _ = try await imageData(url, id: article.id) }
            catch let error as CocoaError where error.code == .fileWriteOutOfSpace { throw error }
            catch { complete = false }
        }
        try Task.checkCancellation()
        return complete && hasArticle(article.id)
    }

    private struct Entry {
        let folder: URL
        let date: Date
        let bytes: Int
        let pinned: Bool
    }

    private func entries() -> [Entry] {
        let folders = (try? fileManager.contentsOfDirectory(at: root.appending(path: "articles"),
                                                           includingPropertiesForKeys: [.contentModificationDateKey])) ?? []
        let articles = folders.compactMap { folder -> Entry? in
            guard let id = Int(folder.lastPathComponent) else { return nil }
            let date = try? folder.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate
            let files = (try? fileManager.contentsOfDirectory(at: folder, includingPropertiesForKeys: [.fileSizeKey])) ?? []
            let bytes = files.reduce(0) { $0 + ((try? $1.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0) }
            return Entry(folder: folder, date: date ?? .distantPast, bytes: bytes, pinned: history.downloads[id] != nil)
        }
        let lists = listFiles().compactMap { file -> Entry? in
            guard let info = try? file.resourceValues(forKeys: [.contentModificationDateKey, .fileSizeKey]) else { return nil }
            return Entry(folder: file, date: info.contentModificationDate ?? .distantPast,
                         bytes: info.fileSize ?? 0, pinned: false)
        }
        return articles + lists
    }

    func usage() -> (normal: Int, pinned: Int) {
        let entries = entries()
        return (entries.filter { !$0.pinned }.reduce(0) { $0 + $1.bytes },
                entries.filter(\.pinned).reduce(0) { $0 + $1.bytes })
    }

    func trim(clear: Bool = false) {
        guard !closed, clear || Date().timeIntervalSince(lastTrim) > 300 || bytesSinceTrim >= 12_000_000 else { return }
        let initial = lastTrim == .distantPast
        lastTrim = Date()
        bytesSinceTrim = 0
        if clear {
            generation += 1
            imageCache.removeAllObjects()
        }
        let all = entries()
        if initial {
            storedIDs = Set(all.compactMap { entry in
                guard let id = Int(entry.folder.lastPathComponent),
                      fileManager.fileExists(atPath: entry.folder.appending(path: "article.json").path) else { return nil }
                return id
            })
        }
        let normal = all.filter { !$0.pinned }.sorted { $0.date < $1.date }
        var total = normal.reduce(0) { $0 + $1.bytes }
        for entry in normal where clear || entry.date.timeIntervalSinceNow < -604800 || total > 500_000_000 {
            if let id = Int(entry.folder.lastPathComponent) { storedIDs.remove(id) }
            try? fileManager.removeItem(at: entry.folder)
            total -= entry.bytes
        }
    }

    func close() {
        closed = true
        images.invalidateAndCancel()
        pendingImages.values.forEach { $0.cancel() }
        imageCache.removeAllObjects()
    }

    func erase() {
        close()
        try? fileManager.removeItem(at: root)
    }
}
