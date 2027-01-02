import SwiftUI

struct ArticleReader: View {
    let initial: Article
    let articles: [Article]
    var prefetched = false
    @Environment(ReaderSession.self) private var reader
    @State private var selected: Article?

    var body: some View {
        let article = selected ?? initial
        if reader.deleted.contains(article.id) {
            ContentUnavailableView("这篇文章已删除", systemImage: "doc.badge.minus",
                                   description: Text("本机副本已移除，请返回列表继续阅读。"))
                .toolbar(.visible, for: .navigationBar)
                .toolbar(.hidden, for: .tabBar)
        } else {
            let available = articles.filter { !reader.deleted.contains($0.id) }
            let index = available.firstIndex { $0.id == article.id }
            ArticlePage(initial: article, articles: available, index: index, prefetched: prefetched && selected == nil) { offset in
                guard let index, available.indices.contains(index + offset) else { return }
                selected = available[index + offset]
            }
            .id(article.id)
            .toolbar(.hidden, for: .tabBar)
            .navigationBarTitleDisplayMode(.inline)
        }
    }
}

private struct GallerySelection: Identifiable {
    let id: Int
    let urls: [URL]
}

/// Positions are public block numbers and proportions, never excerpts of protected text.
@MainActor private final class ParagraphTracker {
    var y: CGFloat = 0
    var scrolling = false
    var frames: [Int: CGRect] = [:]
    var pending: (index: Int, fraction: Double)?

    var anchor: (index: Int, fraction: Double)? {
        guard y > 0, let item = frames.filter({ $0.value.minY <= y + 1 })
            .max(by: { $0.value.minY < $1.value.minY }) else { return nil }
        let fraction = (y - item.value.minY) / max(item.value.height, 1)
        return (item.key, max(0, min(0.99, fraction)))
    }
}

private struct ArticlePage: View {
    let initial: Article
    let articles: [Article]
    let index: Int?
    let prefetched: Bool
    let navigate: (Int) -> Void

    @Environment(ReaderSession.self) private var reader
    @Environment(\.scenePhase) private var phase
    @Environment(\.colorScheme) private var scheme
    @AppStorage("articleMargin") private var margin = 20.0
    @AppStorage("articleSize") private var fontSize = 18.0
    @AppStorage("articleSpacing") private var spacing = 7.0
    @AppStorage("articleFont") private var fontName = "default"
    @AppStorage("articleBackground") private var paper = "system"
    @AppStorage("restoreReading") private var restoreReading = true
    @ScaledMetric(relativeTo: .body) private var fontScale = 1.0
    @State private var detail: Article?
    @State private var original: [ArticleBlock] = []
    @State private var publicImages = Set<URL>()
    @State private var translated: [ArticleBlock] = []
    @State private var result: AIResult?
    @State private var showSummary = true
    @State private var translating = false
    @State private var prefersOriginal = false
    @State private var loading = true
    @State private var failure: String?
    @State private var gallery: GallerySelection?
    @State private var scroll = ScrollPosition(idType: Int.self)
    @State private var tracker = ParagraphTracker()
    @State private var restoration = 0
    @State private var hideTools = false
    @State private var lastOffset: CGFloat = 0
    @State private var settings = false
    @State private var shareCard = false
    @State private var attempt = 0

    private var article: Article { reader.library.corrected(detail ?? initial) }
    private var translationVisible: Bool { translating && reader.access?.viewTranslation == true && !translated.isEmpty }
    private var blocks: [ArticleBlock] { translationVisible ? translated : original }
    private var summary: String? {
        guard reader.access?.viewSummary == true, let value = result?.summary, !value.isEmpty else { return nil }
        return value
    }
    private var title: String {
        (result ?? reader.titles[initial.id])?.title(for: article, access: reader.access) ?? article.title
    }
    private var pageColor: Color {
        switch paper {
        case "cream": scheme == .dark ? Color(red: 0.14, green: 0.13, blue: 0.10) : Color(red: 0.99, green: 0.97, blue: 0.91)
        case "green": scheme == .dark ? Color(red: 0.10, green: 0.15, blue: 0.12) : Color(red: 0.91, green: 0.96, blue: 0.90)
        default: Color(uiColor: .systemBackground)
        }
    }
    private var design: Font.Design {
        switch fontName {
        case "serif": .serif
        case "rounded": .rounded
        default: .default
        }
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 17) {
                header
                if let summary, showSummary {
                    AICard {
                        Label("AI 摘要", systemImage: "sparkles")
                            .font(.headline).labelStyle(AILabelStyle())
                        SummaryText(raw: summary)
                    }
                }
                if let failure {
                    RetryView(message: failure) { attempt += 1 }
                }
                if reader.offline && detail != nil {
                    Label("正在阅读离线原文", systemImage: "wifi.slash").font(.footnote).foregroundStyle(.secondary)
                }
                // A translation may omit an inline photo. Do not move it above the text on toggle.
                if detail != nil, let cover = reader.site.imageURL(article.thumb),
                   !original.contains(where: { reader.site.imageURL($0.image) == cover }),
                   !translated.contains(where: { reader.site.imageURL($0.image) == cover }) {
                    ArticleImage(url: cover, articleID: initial.id, caption: "封面") { expand(cover) }
                }
                if loading && detail == nil { ProgressView().frame(maxWidth: .infinity) }
                if detail != nil && blocks.isEmpty && !loading {
                    Text("本站暂无正文，请打开原文阅读。").foregroundStyle(.secondary)
                }
                LazyVStack(alignment: .leading, spacing: 15) {
                    ForEach(Array(blocks.enumerated()), id: \.offset) { offset, block in
                        content(block)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .onGeometryChange(for: CGRect.self) { geometry in
                                geometry.frame(in: .named("readingContent"))
                            } action: { frame in
                                tracker.frames[offset] = frame
                            }
                            .onAppear {
                                if detail != nil && !reader.library.history.read.contains(initial.id) {
                                    reader.library.history.read.insert(initial.id)
                                }
                            }
                            .id(offset)
                    }
                }
                .scrollTargetLayout()
                if let originalURL = article.original {
                    Link(destination: originalURL) { Label("打开原文", systemImage: "arrow.up.right.square") }
                        .font(.callout.weight(.medium))
                }
                if let index, articles.count > 1 {
                    Divider()
                    HStack {
                        Button("上一篇", systemImage: "chevron.left") { navigate(-1) }.disabled(index == 0)
                        Spacer()
                        Button("下一篇", systemImage: "chevron.right") { navigate(1) }
                            .labelStyle(.titleAndIcon).disabled(index + 1 >= articles.count)
                    }
                    .font(.subheadline.weight(.medium)).padding(.vertical, 12)
                }
            }
            .padding(.horizontal, margin).padding(.vertical, 16)
            .coordinateSpace(name: "readingContent")
            .containerRelativeFrame(.horizontal, alignment: .leading) { width, _ in min(780, width) }
            .frame(maxWidth: .infinity)
        }
        .background(pageColor.ignoresSafeArea())
        .scrollPosition($scroll)
        .onScrollPhaseChange { _, phase in
            tracker.scrolling = phase == .interacting || phase == .decelerating
            if phase == .interacting {
                tracker.pending = nil
                lastOffset = tracker.y
            }
        }
        .onScrollGeometryChange(for: CGFloat.self) { value in
            value.contentOffset.y + value.contentInsets.top
        } action: { _, y in
            tracker.y = y
            // Late covers and summaries can change content height. Only a reader's
            // scroll should hide navigation, never restoring or switching languages.
            guard y < 4 || (tracker.scrolling && abs(y - lastOffset) > 64) else { return }
            let hide = y > 140 && y > lastOffset
            lastOffset = y
            if hide != hideTools { withAnimation(.easeOut(duration: 0.2)) { hideTools = hide } }
        }
        .simultaneousGesture(DragGesture(minimumDistance: 30).onEnded { value in
            let movement = value.translation
            guard value.startLocation.x > 36, abs(movement.width) > 80,
                  abs(movement.width) > abs(movement.height) * 2, gallery == nil else { return }
            navigate(movement.width < 0 ? 1 : -1)
        })
        // The two bodies can have unrelated paragraph numbers. Retaining the same
        // scroll view makes SwiftUI anchor the new paragraph 0 at the viewport origin.
        .id(translationVisible)
        .toolbar(hideTools ? .hidden : .visible, for: .navigationBar)
        .toolbar { tools }
        .fullScreenCover(item: $gallery) { selected in
            ImageGallery(urls: selected.urls, publicImages: publicImages, articleID: initial.id, index: selected.id)
        }
        .sheet(isPresented: $settings) { NavigationStack { ReadingSettings() }.presentationDetents([.medium, .large]) }
        .sheet(isPresented: $shareCard) { ShareCardView(article: article, site: reader.site) }
        .task(id: attempt) { await load() }
        .task(id: restoration) { await alignPosition() }
        .task(id: reader.updates.versions[initial.id]) { await loadAI() }
        .onChange(of: reader.access) {
            if translating { gallery = nil }
            let returnToOriginal = translating
            if returnToOriginal { savePosition() }
            translated = []
            translating = false
            result = nil
            if returnToOriginal {
                tracker.frames.removeAll()
                restorePosition()
            }
            if reader.access != nil { Task { await loadAI() } }
        }
        .onChange(of: reader.offline) { _, offline in
            if !offline { attempt += 1 }
        }
        .onChange(of: [fontSize, spacing, margin]) { savePosition(); restorePosition() }
        .onChange(of: fontName) { savePosition(); restorePosition() }
        .onChange(of: phase) { if phase != .active { savePosition() } }
        .onDisappear { savePosition() }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 13) {
            Text(title).font(.title.bold()).textSelection(.enabled)
            if title != article.title { Text(article.title).font(.subheadline).foregroundStyle(.secondary) }
            HStack {
                ViewThatFits(in: .horizontal) {
                    HStack { SourceBadge(article: article); Text(article.published).fixedSize() }
                    VStack(alignment: .leading) { SourceBadge(article: article); Text(article.published) }
                }
                if !translated.isEmpty && reader.access?.viewTranslation == true {
                    AIBadge(title: "AI 译文")
                        .opacity(translationVisible ? 1 : 0)
                        .accessibilityHidden(!translationVisible)
                }
            }
            .font(.footnote).foregroundStyle(.secondary)
            if article.hasFullContent == 0 {
                Text("本站仅提供节选").font(.footnote).foregroundStyle(.secondary)
            }
            ScrollView(.horizontal) {
                HStack {
                    if reader.access?.viewTts == true {
                        Button("朗读", systemImage: "speaker.wave.2") {
                            reader.player.play(articles: articles.isEmpty ? [article] : articles,
                                               start: initial.id, reader: reader)
                        }
                    }
                    if summary != nil {
                        Button(showSummary ? "收起摘要" : "摘要", systemImage: "sparkles") { showSummary.toggle() }
                    }
                    if reader.access?.viewTranslation == true && !translated.isEmpty {
                        Button(translationVisible ? "原文" : "翻译", systemImage: "translate") {
                            savePosition()
                            tracker.frames.removeAll()
                            prefersOriginal = translationVisible
                            translating.toggle()
                            restorePosition()
                        }
                    }
                }.buttonStyle(AIButtonStyle())
            }.scrollIndicators(.hidden)
            if reader.signedIn && reader.offline {
                Text("翻译、摘要和朗读需要联网。").font(.footnote).foregroundStyle(.secondary)
            }
        }
    }

    @ToolbarContentBuilder private var tools: some ToolbarContent {
        ToolbarItemGroup(placement: .topBarTrailing) {
            Button("阅读设置", systemImage: "textformat.size") { settings = true }
            let saved = reader.isFavorite(initial.id)
            Button(saved ? "取消收藏" : "收藏", systemImage: saved ? "star.fill" : "star") {
                Task { await reader.toggleFavorite(article) }
            }.disabled(reader.pendingFavorites.contains(initial.id))
            Menu {
                ShareLink(item: reader.site.permalink(article), subject: Text(article.title)) {
                    Label("分享文章链接", systemImage: "link")
                }
                Button("生成分享图", systemImage: "photo") { shareCard = true }
                if let url = article.original {
                    ShareLink(item: url) { Label("分享原文链接", systemImage: "arrow.up.right.square") }
                }
            } label: { Label("分享", systemImage: "square.and.arrow.up") }
        }
    }

    @ViewBuilder private func content(_ block: ArticleBlock) -> some View {
        if block.style == .image, let url = reader.site.imageURL(block.image) {
            ArticleImage(url: url, articleID: initial.id, caption: block.plain,
                         cacheable: publicImages.contains(url)) { expand(url) }
        } else if block.style == .code || block.style == .table {
            ScrollView(.horizontal) {
                Text(block.text).font(.system(.callout, design: .monospaced)).textSelection(.enabled).padding(12)
            }.background(Color.secondary.opacity(0.08), in: .rect(cornerRadius: 10))
        } else {
            let caption = block.style == .caption
            let quote = block.style == .quote
            let heading = block.style == .heading
            Text(block.text)
                .font(.system(size: (fontSize + (heading ? 3 : (caption ? -3 : 0))) * fontScale,
                              weight: heading ? .bold : .regular, design: design))
                .lineSpacing(spacing).foregroundStyle(quote || caption ? Color.secondary : Color.primary)
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.leading, quote ? 13 : 0)
                .overlay(alignment: .leading) { if quote { Capsule().fill(.quaternary).frame(width: 3) } }
                .padding(.top, heading ? 6 : 0)
        }
    }

    private func expand(_ url: URL) {
        var urls: [URL] = []
        for candidate in [article.thumb] + blocks.map(\.image) {
            if let next = reader.site.imageURL(candidate), !urls.contains(next) { urls.append(next) }
        }
        gallery = GallerySelection(id: urls.firstIndex(of: url) ?? 0, urls: urls)
    }

    private var positionKey: String { "\(initial.id)" + (translating ? "-translation" : "-original") }

    private func savePosition() {
        guard restoreReading, !reader.api.closed, !reader.deleted.contains(initial.id),
              !blocks.isEmpty, tracker.pending == nil else { return }
        var history = reader.library.history
        let current = tracker.anchor
        history.paragraphs[positionKey] = current?.index
        var fractions = history.fractions ?? [:]
        fractions[positionKey] = current?.fraction
        history.fractions = fractions
        reader.library.history = history
    }

    private func restorePosition() {
        hideTools = false
        tracker.pending = nil
        restoration += 1
        scroll = ScrollPosition(idType: Int.self)
        guard restoreReading, !blocks.isEmpty,
              let oldIndex = reader.library.history.paragraphs[positionKey] else { return }
        let index = min(max(oldIndex, 0), blocks.count - 1)
        let fraction = reader.library.history.fractions?[positionKey] ?? 0
        tracker.pending = (index, fraction)
        scroll.scrollTo(id: index, anchor: .top)
    }

    // Lazy rows have estimated heights until the saved paragraph appears.
    // Recheck after text reflow and late cover layout. A touch cancels this
    // immediately, so a delayed image cannot pull the reader back.
    private func alignPosition() async {
        guard let anchor = tracker.pending else { return }
        let ticket = restoration
        defer { if ticket == restoration { tracker.pending = nil } }
        var requested: CGFloat?
        for delay in [20, 60, 120, 260] {
            do { try await Task.sleep(for: .milliseconds(delay)) } catch { return }
            guard ticket == restoration, tracker.pending != nil, !Task.isCancelled else { return }
            guard let frame = tracker.frames[anchor.index], frame.height > 0 else { continue }
            let y = frame.minY + anchor.fraction * frame.height
            let delta = y - tracker.y
            guard abs(delta) > 1 else { continue }
            let next = max(0, (requested ?? tracker.y) + delta)
            requested = next
            scroll.scrollTo(y: next)
        }
    }

    private func render(_ value: Article) async {
        let html = value.bodyHtml?.isEmpty == false ? value.bodyHtml! : (value.summary ?? "")
        let parsed = await Task.detached(priority: .userInitiated) {
            ArticleContent.parse(html, baseURL: value.original)
        }.value
        guard !Task.isCancelled, !reader.api.closed else { return }
        let first = detail == nil
        detail = value
        original = parsed
        publicImages = Set(([value.thumb] + parsed.map(\.image)).compactMap { reader.site.imageURL($0) })
        if first && !translationVisible && reader.library.history.paragraphs[positionKey] != nil { restorePosition() }
    }

    private func load() async {
        failure = nil
        loading = true
        defer { loading = false }
        if prefetched && detail == nil && attempt == 0 {
            await render(initial)
            return
        }
        if detail == nil, let cached = reader.library.cachedArticle(initial.id) { await render(cached) }
        if reader.offline {
            if detail == nil { failure = "这篇文章尚未下载。" }
            return
        }
        do {
            let value = try await reader.article(initial.id)
            if value != detail { await render(value) }
        } catch {
            if Task.isCancelled { return }
            if !reader.library.hasArticle(initial.id) {
                original = []
                detail = nil
                result = nil
                translated = []
            }
            if detail == nil { failure = error is URLError ? "这篇文章尚未下载，请联网重试。" : error.localizedDescription }
        }
    }

    private func loadAI() async {
        guard reader.canUseAccount, let access = reader.access,
              access.viewSummary || access.viewTranslation || access.viewTitleShortening || access.viewTitleTranslation else { return }
        do {
            let ai: AIResult = try await reader.api.get("ai/result/\(initial.id)")
            guard access == ai.access else { await reader.loadPreferences(); return }
            let url = article.original
            let html = ai.translatedHTML ?? ""
            let translatedBlocks = await Task.detached { ArticleContent.parse(html, baseURL: url) }.value
            guard reader.access == access, !Task.isCancelled, !reader.api.closed else { return }
            result = ai
            updateTranslation(access.viewTranslation ? translatedBlocks : [])
        } catch {
            if !Task.isCancelled {
                result = nil
                updateTranslation([])
            }
        }
    }

    private func updateTranslation(_ newBlocks: [ArticleBlock]) {
        let shouldTranslate = !prefersOriginal && !newBlocks.isEmpty
        let changed = translating != shouldTranslate
        if changed {
            // A late AI response must not overwrite a saved original position before layout.
            if tracker.anchor != nil { savePosition() }
            tracker.frames.removeAll()
        }
        translated = newBlocks
        translating = shouldTranslate
        if changed { restorePosition() }
    }
}
