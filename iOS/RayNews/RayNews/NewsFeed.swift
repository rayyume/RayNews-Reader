import SwiftUI

struct FeedFilter: Hashable {
    var category = ""
    var source = ""
    var date = ""
    var search = ""
    var fullText = false

    var key: String {
        [category, source, date, search, String(fullText)].joined(separator: "\u{1f}")
    }

    @MainActor func page(_ number: Int, cursor: String?, reader: ReaderSession, size: Int = 30, after: String? = nil) async throws -> NewsPage {
        let privateSearch = !search.isEmpty && reader.canUseAccount
        var query = [
            URLQueryItem(name: "page", value: String(number)),
            URLQueryItem(name: "size", value: String(size))
        ]
        for (name, value) in [("category", category), ("source", source), ("date", date), ("q", search)] where !value.isEmpty {
            query.append(URLQueryItem(name: name, value: value))
        }
        if search.isEmpty, let cursor {
            query.append(URLQueryItem(name: "cursor", value: cursor))
        }
        if search.isEmpty, let after { query.append(URLQueryItem(name: "after", value: after)) }
        if privateSearch { query.append(URLQueryItem(name: "mode", value: fullText ? "full" : "smart")) }
        return try await reader.api.get(privateSearch ? "ai/search" : "api/news", query: query)
    }
}

@MainActor @Observable final class FeedStore {
    var items: [Article] = []
    var next: Int? = 1
    var loading = false
    var error: String?
    private(set) var pendingCount = 0
    private(set) var pendingIsMinimum = false
    private var lastCheck = Date.distantPast
    private var checking = false
    var cachedAt: Date?
    var atTop = true
    var position: Int?
    var localSearch = false
    private var cursor: String? = "start"
    private var serial = 0
    private var failedPage = 1

    // Lazy stacks estimate offscreen heights. Prefer the article's position
    // within the viewport and keep the absolute offset for older histories.
    @ObservationIgnored var savedY: CGFloat = 0
    @ObservationIgnored var savedRowTop: CGFloat?
    private(set) var restoration = 0
    var scroll = ScrollPosition(idType: Int.self)

    func start(_ filter: FeedFilter, reader: ReaderSession) async {
        if !items.isEmpty {
            restorePosition()
            if filter.search.isEmpty && Date().timeIntervalSince(lastCheck) >= 60 {
                await check(filter, reader: reader, visible: false)
            }
            return
        }
        if filter.search.isEmpty, let saved = reader.library.feed(filter.key) {
            items = saved.articles.filter { !reader.deleted.contains($0.id) }
            cachedAt = saved.updated
            let defaults = UserDefaults.standard
            if defaults.object(forKey: "restoreReading") == nil || defaults.bool(forKey: "restoreReading"),
               let id = reader.library.history.positions[filter.key], items.contains(where: { $0.id == id }) {
                position = id
                savedY = reader.library.history.offsets?[filter.key] ?? 0
                savedRowTop = reader.library.history.rowTops?[filter.key].map { CGFloat($0) }
                atTop = id == items.first?.id && savedY < 5
                restorePosition()
            }
            if !atTop, !items.isEmpty {
                // Keep the full cached range. A fresh page may no longer contain the anchor.
                if !reader.offline { await check(filter, reader: reader, visible: true) }
                return
            }
        }
        if reader.offline && filter.search.isEmpty {
            if items.isEmpty { error = "暂无离线内容，请联网后重试。" }
            return
        }
        await load(filter, reader: reader, page: 1)
    }

    func restorePosition() {
        guard !atTop else { return }
        restoration += 1
        if let position { scroll.scrollTo(id: position, anchor: .top) }
    }

    func check(_ filter: FeedFilter, reader: ReaderSession, visible: Bool) async {
        guard !loading, !checking, !reader.offline, filter.search.isEmpty else { return }
        checking = true
        defer { checking = false }
        if items.isEmpty || (visible && atTop) {
            await load(filter, reader: reader, page: 1, preserve: true)
            return
        }
        let version = serial
        guard let first = items.first else { return }
        let existing = Set(items.map(\.id))
        var seen = Set<Int>()
        var boundary: String? = "start"
        let lower = first.timestamp.map { "\($0):\(first.id)" }
        let size = 100
        // Current sites can count matching rows in one indexed query. Legacy sites
        // ignore the lower bound. Limit catch-up reads there and show a lower bound.
        for page in 1...10 {
            guard let result = try? await filter.page(page, cursor: boundary, reader: reader, size: size, after: lower),
                  !Task.isCancelled, serial == version, result.page == page else { return }
            if let lower, result.after == lower {
                pendingCount = max(0, result.total)
                pendingIsMinimum = false
                break
            }
            let previous = seen.count
            var reachedAnchor = false
            for item in result.items {
                if existing.contains(item.id) || (item.timestamp ?? 0, item.id) <= (first.timestamp ?? 0, first.id) {
                    reachedAnchor = true
                    break
                }
                seen.insert(item.id)
            }
            let hasNext = result.nextCursor.map { !$0.isEmpty } ?? (page * size < result.total)
            let done = reachedAnchor || !hasNext || result.items.isEmpty
            let stalled = seen.count == previous || (boundary != nil && boundary == result.nextCursor)
            if done || stalled || page == 10 {
                pendingCount = seen.count
                pendingIsMinimum = !done
                break
            }
            boundary = result.nextCursor
        }
        lastCheck = Date()
        if cachedAt != nil {
            if let last = items.last, let stamp = last.timestamp {
                cursor = "\(stamp):\(last.id)"
            } else { cursor = nil }
            next = items.count / 30 + 1
            cachedAt = nil
        }
        await reader.loadTitles(for: Array(items.prefix(150)))
    }

    func removeDeleted(_ ids: Set<Int>) {
        if let anchor = position, ids.contains(anchor), let index = items.firstIndex(where: { $0.id == anchor }) {
            items.removeAll { ids.contains($0.id) }
            position = items.isEmpty ? nil : items[min(index, items.count - 1)].id
            savedY = 0
            savedRowTop = nil
            restorePosition()
        } else { items.removeAll { ids.contains($0.id) } }
    }

    func retry(_ filter: FeedFilter, reader: ReaderSession) async {
        if reader.offline { await reader.refresh() }
        await load(filter, reader: reader, page: failedPage)
    }

    func load(_ filter: FeedFilter, reader: ReaderSession, page: Int, preserve: Bool = false) async {
        guard !loading || page == 1 else { return }
        serial += 1
        let version = serial
        loading = true
        error = nil
        defer { if version == serial { loading = false } }
        do {
            if reader.offline { throw URLError(.notConnectedToInternet) }
            let result = try await filter.page(page, cursor: page == 1 ? "start" : cursor, reader: reader)
            guard version == serial, result.page == page else { return }
            var combined = page == 1 ? [] : items
            var seen = Set(combined.map(\.id))
            combined += result.items.filter { !reader.deleted.contains($0.id) && seen.insert($0.id).inserted }
            if preserve && !atTop && !items.isEmpty {
                // The reader scrolled while a background refresh was in flight.
                let existing = Set(items.map(\.id))
                let newer = combined.prefix { !existing.contains($0.id) }
                pendingCount = max(pendingCount, newer.count)
                pendingIsMinimum = newer.count == 30 && result.total > 30
                return
            }
            if preserve, page == 1, items.count > 30, cachedAt == nil,
               items.prefix(combined.count).map(\.id) == combined.map(\.id), !combined.isEmpty {
                items.replaceSubrange(0..<combined.count, with: combined)
                await reader.loadTitles(for: combined)
                return
            }
            items = combined
            cursor = result.nextCursor
            let more = result.nextCursor.map { !$0.isEmpty } ?? (page * 30 < result.total)
            next = !result.items.isEmpty && more ? page + 1 : nil
            if page == 1 {
                pendingCount = 0
                pendingIsMinimum = false
                lastCheck = Date()
                if !preserve {
                    position = items.first?.id
                    savedY = 0
                    savedRowTop = nil
                    atTop = true
                    scroll.scrollTo(edge: .top)
                    if filter.search.isEmpty {
                        reader.library.rememberFeedPosition(nil, offset: 0, key: filter.key)
                    }
                }
            }
            cachedAt = nil
            localSearch = false
            if filter.search.isEmpty { reader.library.storeFeed(items, key: filter.key) }
            loading = false
            await reader.loadTitles(for: result.items)
        } catch {
            guard version == serial, !Task.isCancelled, !reader.api.closed else { return }
            if !filter.search.isEmpty, error is URLError, page == 1 {
                let matches = await reader.library.search(filter.search)
                guard version == serial, !Task.isCancelled else { return }
                items = matches
                next = nil
                localSearch = true
            } else {
                if reader.offline && items.isEmpty {
                    self.error = "暂无离线内容，请联网后重试。"
                } else {
                    self.error = error.localizedDescription
                }
                failedPage = page
            }
        }
    }
}

struct NewsFeed: View {
    let active: Bool
    @Environment(ReaderSession.self) private var reader
    @Environment(\.dynamicTypeSize) private var typeSize
    @ScaledMetric(relativeTo: .subheadline) private var categoryCharacterWidth: CGFloat = 15
    @State private var filter = FeedFilter()
    @State private var stores: [FeedFilter: FeedStore] = [:]
    @State private var current = FeedStore()
    @State private var destination: Article?
    @Binding var panel: Panel?
    @State private var date = Date()
    @State private var reset = 0
    enum Panel: String, Identifiable {
        case filters, digest, inbox
        var id: String { rawValue }
    }

    var body: some View {
        VStack(spacing: 0) {
            homeHeader
            categories
            FeedList(filter: filter, model: current, destination: $destination)
                .id(filter)
                .simultaneousGesture(DragGesture(minimumDistance: 30).onEnded { value in
                    let delta = value.translation
                    guard abs(delta.width) > 75, abs(delta.width) > abs(delta.height) * 2,
                          filter.source.isEmpty, filter.date.isEmpty else { return }
                    let categories = [""] + (reader.catalog?.categories ?? [])
                    guard let index = categories.firstIndex(of: filter.category) else { return }
                    let target = index + (delta.width < 0 ? 1 : -1)
                    guard categories.indices.contains(target) else { return }
                    select(FeedFilter(category: categories[target]))
                })
                .overlay(alignment: .top) {
                    if current.pendingCount > 0 && panel == nil && active && destination == nil {
                        Button {
                            Task { await current.load(filter, reader: reader, page: 1) }
                        } label: {
                            Label("\(current.pendingCount)\(current.pendingIsMinimum ? "+" : "") 条更新", systemImage: "arrow.up")
                                .font(.subheadline.weight(.medium))
                        }
                        .buttonStyle(.glass)
                        .padding(.top, 8)
                    }
                }
        }
        .toolbar(.hidden, for: .navigationBar)
        .navigationDestination(item: $destination) { selected in
            ArticleReader(initial: selected, articles: current.items)
        }
        .sheet(item: $panel) { choice in
            NavigationStack {
                Group {
                    switch choice {
                    case .filters: filterMenu
                    case .digest: DigestView()
                    case .inbox: InboxView()
                    }
                }
                .toolbar {
                    ToolbarItem(placement: .confirmationAction) {
                        Button("完成") { panel = nil }
                    }
                }
            }
        }
        .task(id: reset) {
            if reset > 0 { await current.load(filter, reader: reader, page: 1) }
        }
        .onChange(of: reader.refreshVersion) {
            let visible = active && destination == nil && panel == nil
            Task { await current.check(filter, reader: reader, visible: visible) }
        }
        .onChange(of: reader.deleted) { _, ids in
            current.removeDeleted(ids)
            for store in stores.values where store !== current { store.removeDeleted(ids) }
        }
        .onAppear { stores[filter] = current }
    }

    private var homeHeader: some View {
        HStack(spacing: 10) {
            Button {
                select(FeedFilter())
                reset += 1
            } label: {
                HStack(spacing: 9) {
                    Brand(size: 32)
                    Text("RayNews").font(.title2.bold())
                }
                .frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("RayNews，回到全部并刷新")
            .accessibilityIdentifier("home")
            Spacer()
            HStack(spacing: 2) {
                Button { panel = .digest } label: {
                    Image(systemName: "sparkles.rectangle.stack.fill")
                        .foregroundStyle(AIStyle.spectrum)
                        .overlay(alignment: .topTrailing) {
                            if reader.digestUnread { Indicator() }
                            else if reader.digest?.status == "failed" { Indicator(color: .orange) }
                            else if ["generating", "retrying"].contains(reader.digest?.status ?? "") {
                                ProgressView().controlSize(.mini).offset(x: 5, y: -5)
                            }
                        }
                        .frame(width: 44, height: 44).contentShape(Rectangle())
                }
                .accessibilityLabel("每日总结")
                Button { panel = .inbox } label: {
                    Image(systemName: "bell")
                        .overlay(alignment: .topTrailing) { if reader.inbox.unread > 0 { Indicator() } }
                        .frame(width: 44, height: 44).contentShape(Rectangle())
                }
                .accessibilityLabel("通知")
                .accessibilityValue("\(reader.inbox.unread) 条未读")
            }
            .buttonStyle(.plain)
            .font(.title3.weight(.medium))
            .padding(.horizontal, 4)
            .glassEffect()
        }
        .padding(.horizontal, 17)
        .padding(.vertical, 6)
    }

    private var categories: some View {
        HStack(spacing: 0) {
            Button { panel = .filters } label: {
                Image(systemName: "line.3.horizontal.decrease")
                    .frame(width: 44, height: 44).contentShape(Rectangle())
            }
            .accessibilityLabel("分类与来源")
            .foregroundStyle(filter.date.isEmpty && filter.source.isEmpty ? Color.primary : Color.accentColor)
            ScrollViewReader { proxy in
                ScrollView(.horizontal) {
                    HStack(spacing: 0) {
                        ForEach(Array(([""] + (reader.catalog?.categories ?? [])).enumerated()), id: \.element) { index, category in
                            let selected = filter.category == category && filter.source.isEmpty && filter.date.isEmpty
                            Button { select(FeedFilter(category: category)) } label: {
                                Text(category.isEmpty ? "全部" : (reader.catalog?.categoryNames[category] ?? category))
                                    .font(.subheadline.weight(selected ? .bold : .regular))
                                    .foregroundStyle(selected ? Color.accentColor : Color.secondary)
                                    .lineLimit(typeSize.isAccessibilitySize ? 2 : 1)
                                    .minimumScaleFactor(0.68)
                                    .frame(maxWidth: .infinity, minHeight: 44)
                                    .contentShape(Rectangle())
                            }
                            .overlay(alignment: .bottom) {
                                if selected { Capsule().fill(.tint).frame(width: 32, height: 3) }
                            }
                            .padding(.horizontal, 2)
                            .containerRelativeFrame(.horizontal) { width, _ in
                                // “全部” is two characters shorter than the default categories.
                                // Distribute the spare space equally around the visible text.
                                let difference = typeSize.isAccessibilitySize ? 0 : 2 * categoryCharacterWidth
                                let first = max(48, (width - 4 * difference) / 5)
                                // Repeat the five-slot pattern so a swipe always ends on
                                // complete labels at both edges, including the final group.
                                return index.isMultiple(of: 5) ? first : (width - first) / 4
                            }
                            .accessibilityAddTraits(selected ? .isSelected : [])
                            .id(category)
                        }
                    }.scrollTargetLayout()
                }
                .accessibilityIdentifier("categories")
                .scrollTargetBehavior(.viewAligned)
                .scrollIndicators(.hidden)
                .onChange(of: filter.category) { _, key in
                    // Keep the first four categories in place until the user swipes.
                    withAnimation { proxy.scrollTo(key) }
                }
                .onChange(of: reset) { withAnimation { proxy.scrollTo("", anchor: .leading) } }
            }
        }
        .padding(.horizontal, 6)
        .overlay(alignment: .bottom) { Divider() }
    }

    private var filterMenu: some View {
        List {
            Button("全部新闻") { select(FeedFilter()) }
            Section("按日期定位") {
                DatePicker("日期", selection: $date, in: ...Date(), displayedComponents: .date)
                Button("查看这一天") {
                    let formatter = DateFormatter()
                    formatter.locale = Locale(identifier: "en_US_POSIX")
                    formatter.dateFormat = "yyyy-MM-dd"
                    select(FeedFilter(date: formatter.string(from: date)))
                }
            }
            if let catalog = reader.catalog {
                ForEach(catalog.categories, id: \.self) { category in
                    Section(catalog.categoryNames[category] ?? category) {
                        ForEach(catalog.sources.filter { $0.category == category }) { source in
                            Button(source.name) { select(FeedFilter(source: source.source)) }
                        }
                    }
                }
            } else {
                Button("重新加载分类与来源") { Task { await reader.refresh() } }
            }
        }.navigationTitle("分类与来源")
    }

    private func select(_ newValue: FeedFilter) {
        panel = nil
        guard newValue != filter else { return }
        stores[filter] = current
        filter = newValue
        current = stores[newValue] ?? FeedStore()
    }
}

private struct Indicator: View {
    var color: Color = .red
    var body: some View {
        Circle().fill(color).frame(width: 8, height: 8).offset(x: 3, y: -2)
    }
}

// Keep geometry updates local. Scrolling shouldn't invalidate all the news rows.
@MainActor private final class FeedViewport {
    var y: CGFloat = 0
    var frames: [Int: CGRect] = [:]
    var tracking = false
    var interacted = false
}

struct FeedList: View {
    let filter: FeedFilter
    @Bindable var model: FeedStore
    @Binding var destination: Article?
    @Environment(ReaderSession.self) private var reader
    @Environment(\.scenePhase) private var phase
    @State private var viewport = FeedViewport()

    var body: some View {
        ScrollView {
            if !filter.source.isEmpty || !filter.date.isEmpty {
                let source = reader.catalog?.sources.first(where: { $0.source == filter.source })
                Text(filter.date.isEmpty ? (source?.name ?? filter.source) : filter.date)
                    .font(.headline).frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal)
            }
            if model.localSearch { Text("仅搜索已缓存内容").font(.caption).foregroundStyle(.secondary) }
            // Online validation removes cachedAt asynchronously. Inserting a
            // transient caption above the rows would shift the restored anchor.
            if reader.offline, let updated = model.cachedAt {
                Text("上次更新 \(updated.formatted())").font(.caption).foregroundStyle(.secondary)
            }
            LazyVStack(spacing: 0) {
                ForEach(Array(model.items.enumerated()), id: \.element.id) { index, article in
                    VStack(spacing: 0) {
                        if index > 0 && model.items.indices.contains(index - 1) && article.date != model.items[index - 1].date {
                            Text(article.date ?? "").font(.caption.weight(.medium)).foregroundStyle(.secondary)
                                .padding(.vertical, 8).frame(maxWidth: .infinity)
                                .background(Color(uiColor: .secondarySystemBackground))
                        }
                        ArticleButton(article: article) { destination = article }
                        Divider().padding(.horizontal)
                    }
                    .id(article.id)
                    .onGeometryChange(for: CGRect.self) { geometry in
                        geometry.frame(in: .scrollView(axis: .vertical))
                    } action: { frame in
                        viewport.frames[article.id] = frame
                    }
                    .onDisappear { viewport.frames[article.id] = nil }
                    .onAppear {
                        if index >= model.items.count - 5, let page = model.next,
                           !reader.offline, !model.loading, model.error == nil, model.cachedAt == nil {
                            Task { await model.load(filter, reader: reader, page: page) }
                        }
                    }
                }
            }
            .scrollTargetLayout()
            if model.loading {
                ProgressView("正在加载…").padding()
            } else if let failure = model.error {
                RetryView(message: failure) { await model.retry(filter, reader: reader) }
            } else if model.items.isEmpty {
                ContentUnavailableView(filter.search.isEmpty ? "暂无新闻" : "没有搜索结果",
                                       systemImage: filter.search.isEmpty ? "newspaper" : "magnifyingglass",
                                       description: Text("下拉刷新或更换筛选条件"))
            } else if reader.offline && filter.search.isEmpty {
                Text("仅显示已缓存的新闻").font(.footnote).foregroundStyle(.secondary).padding()
            } else if model.next == nil {
                Text("已浏览全部新闻").font(.footnote).foregroundStyle(.secondary).padding()
            } else if let page = model.next {
                Button("加载更多") { Task { await model.load(filter, reader: reader, page: page) } }
                    .padding()
            }
        }
        .scrollPosition($model.scroll, anchor: .top)
        .onScrollPhaseChange { _, phase, context in
            if phase == .interacting {
                viewport.interacted = true
                viewport.tracking = true
            } else if phase == .idle && viewport.tracking {
                recordOffset(context.geometry.contentOffset.y + context.geometry.contentInsets.top)
                savePosition()
                viewport.tracking = false
            }
        }
        .onScrollGeometryChange(for: CGFloat.self) { geometry in
            geometry.contentOffset.y + geometry.contentInsets.top
        } action: { _, y in
            // During navigation SwiftUI can transiently report a zero offset.
            // Only a user scroll should replace the position we are restoring.
            viewport.y = y
            if viewport.tracking { recordOffset(y) }
        }
        .refreshable { await model.load(filter, reader: reader, page: 1) }
        .task { await model.start(filter, reader: reader) }
        .task(id: model.restoration) { await alignFeed() }
        .onDisappear { savePosition() }
        .onChange(of: phase) { if phase != .active { savePosition() } }
    }

    private func recordOffset(_ y: CGFloat) {
        model.savedY = max(y, 0)
        model.atTop = y < 5
        if model.atTop {
            model.position = model.items.first?.id
            model.savedRowTop = nil
        }
    }

    private func alignFeed() async {
        guard !model.atTop, model.savedY > 0 else { return }
        viewport.interacted = false
        let y = model.savedY
        let id = model.position
        let top = model.savedRowTop
        var requested: CGFloat?
        for delay in [30, 70, 130, 230] {
            do { try await Task.sleep(for: .milliseconds(delay)) } catch { return }
            guard !viewport.interacted, !model.atTop, model.savedY == y, model.position == id else { return }
            if let id, let top {
                guard let frame = viewport.frames[id] else { continue }
                let delta = frame.minY - top
                guard abs(delta) > 1 else { continue }
                let next = max(0, (requested ?? viewport.y) + delta)
                requested = next
                model.scroll.scrollTo(y: next)
            } else {
                model.scroll.scrollTo(y: y)
            }
        }
    }

    private func savePosition() {
        if viewport.tracking, !model.atTop,
           let first = viewport.frames.lazy.filter({ $0.value.maxY > 1 })
            .min(by: { $0.value.minY < $1.value.minY }) {
            model.position = first.key
            model.savedRowTop = first.value.minY
        }
        guard filter.search.isEmpty, let id = model.position else { return }
        reader.library.rememberFeedPosition(id, offset: model.savedY, rowTop: model.savedRowTop, key: filter.key)
    }
}
