import SwiftUI

struct FavoritesView: View {
    @Environment(ReaderSession.self) private var reader
    @State private var local = false
    @State private var destination: Article?
    @State private var removal: Article?
    @State private var ordered: [Article] = []

    private var articles: [Article] {
        if !local { return reader.favorites }
        return reader.favorites.filter { reader.library.hasArticle($0.id) }
    }

    var body: some View {
        Group {
            if !reader.signedIn {
                SignInPrompt(title: "登录后同步网站收藏")
            } else {
                let items = articles
                List {
                    Picker("收藏范围", selection: $local) {
                        Text("全部收藏").tag(false)
                        Text("本机可读").tag(true)
                    }
                    .pickerStyle(.segmented).listRowSeparator(.hidden)
                    if reader.offline { Text("当前离线，显示最近同步的收藏。").font(.footnote).foregroundStyle(.secondary) }
                    if items.isEmpty {
                        ContentUnavailableView(local ? "暂无离线收藏" : "暂无收藏", systemImage: local ? "arrow.down.circle" : "star",
                                               description: Text(local ? "可在全部收藏中下载文章" : "在文章页轻点星标即可收藏"))
                            .listRowSeparator(.hidden)
                    }
                    ForEach(items) { article in
                        VStack(spacing: 0) {
                            ArticleButton(article: article) {
                                ordered = items
                                destination = article
                            }
                            downloadBar(article)
                        }
                        .listRowInsets(EdgeInsets())
                        .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                            Button("取消收藏", systemImage: "star.slash", role: .destructive) {
                                Task { await reader.toggleFavorite(article) }
                            }.disabled(!reader.canUseAccount)
                            if reader.library.hasArticle(article.id) {
                                Button("移除下载", systemImage: "trash") { removal = article }.tint(.orange)
                            }
                        }
                    }
                }
                .listStyle(.plain)
                .refreshable { await reader.refresh() }
                .task { await reader.loadFavorites() }
            }
        }
        .navigationTitle("收藏")
        .navigationDestination(item: $destination) { ArticleReader(initial: $0, articles: ordered) }
        .confirmationDialog("移除本机下载后仍保留网站收藏和阅读进度。",
                            isPresented: Binding(get: { removal != nil }, set: { if !$0 { removal = nil } }),
                            titleVisibility: .visible, presenting: removal) { article in
            Button("移除本机下载", role: .destructive) {
                reader.cancelDownload(article.id)
                reader.library.deleteArticle(article.id)
            }
        }
    }

    private func downloadBar(_ article: Article) -> some View {
        let state = reader.library.history.downloads[article.id]
        let readable = reader.library.hasArticle(article.id)
        return HStack(spacing: 6) {
            if state == .loading { ProgressView().controlSize(.small) }
            if let state {
                Text(state == .waiting && readable ? "正文可读，图片等待 Wi-Fi" : state.label)
            } else if readable {
                Text("已缓存原文")
            }
            if article.hasFullContent == 0 { Text("仅节选") }
            Spacer()
            if state == .loading || state == .waiting {
                Button("取消下载") { reader.cancelDownload(article.id) }
            }
            if state != .saved && state != .loading {
                let retry = state == .failed || state == .partial || state == .needsSpace
                Button(retry ? "重试" : "立即下载", systemImage: retry ? "arrow.clockwise" : "arrow.down.circle") {
                    reader.download(article.id)
                }.disabled(!reader.canUseAccount)
            } else if state == .saved {
                Button("移除下载") { removal = article }
            }
        }
        .buttonStyle(.borderless).font(.caption).foregroundStyle(.secondary)
        .padding(.horizontal, 17).padding(.bottom, 12)
    }
}

struct SearchView: View {
    @Environment(ReaderSession.self) private var reader
    @State private var query = ""
    @State private var fullText = false
    @State private var filter: FeedFilter?
    @State private var model = FeedStore()
    @State private var destination: Article?

    var body: some View {
        VStack(spacing: 0) {
            if reader.canUseAccount {
                Picker("搜索模式", selection: $fullText) {
                    Text("智能搜索").tag(false)
                    Text("全文搜索").tag(true)
                }
                .pickerStyle(.segmented).padding(.horizontal).padding(.bottom, 10)
                .onChange(of: fullText) { if filter != nil { search() } }
            }
            if let filter {
                FeedList(filter: filter, model: model, destination: $destination).id(modelIdentity)
            } else {
                ContentUnavailableView {
                    Label("搜索新闻", systemImage: "magnifyingglass")
                } description: {
                    Text(reader.offline ? "仅搜索已缓存内容" : (reader.canUseAccount ? "可搜索标题、来源和已授权的 AI 内容" : "搜索本站的公开新闻"))
                }
            }
        }
        .navigationTitle("搜索")
        .searchable(text: $query, placement: .navigationBarDrawer(displayMode: .always), prompt: "输入关键词")
        .onSubmit(of: .search, search)
        .onChange(of: query) { if query.isEmpty { filter = nil; model = FeedStore() } }
        .onChange(of: reader.access) { if filter != nil { search() } }
        .onChange(of: reader.offline) { if filter != nil { search() } }
        .onChange(of: reader.deleted) { _, ids in model.removeDeleted(ids) }
        .navigationDestination(item: $destination) { ArticleReader(initial: $0, articles: model.items) }
    }

    private var modelIdentity: ObjectIdentifier { ObjectIdentifier(model) }

    private func search() {
        let text = query.trimmingCharacters(in: .whitespacesAndNewlines)
        filter = text.isEmpty ? nil : FeedFilter(search: text, fullText: fullText && reader.canUseAccount)
        model = FeedStore()
    }
}

func plainMarkdown(_ raw: String, base: URL? = nil) -> AttributedString {
    let options = AttributedString.MarkdownParsingOptions(interpretedSyntax: .inlineOnlyPreservingWhitespace)
    guard var value = try? AttributedString(markdown: raw, options: options, baseURL: base) else { return AttributedString(raw) }
    for run in value.runs {
        if let link = run.link, !link.isWebLink { value[run.range].link = nil }
    }
    return value
}

struct InboxView: View {
    @Environment(ReaderSession.self) private var reader
    @State private var removal: InboxItem?

    var body: some View {
        Group {
            if !reader.signedIn {
                SignInPrompt(title: "登录后查看站内通知")
            } else if !reader.canUseAccount {
                RetryView(message: "联网验证账号后可查看通知。") { await reader.refresh() }
            } else {
                List {
                    if reader.inbox.unread > 0 {
                        HStack {
                            Text("\(reader.inbox.unread) 条未读").foregroundStyle(.secondary)
                            Spacer()
                            Button("全部已读") { Task { await reader.updateInbox("read-all") } }
                        }
                    }
                    ForEach(reader.inbox.items) { item in
                        NavigationLink {
                            MessageView(id: item.id)
                        } label: {
                            HStack(alignment: .firstTextBaseline, spacing: 9) {
                                if item.readAt == nil {
                                    Circle().fill(.tint).frame(width: 8, height: 8).accessibilityLabel("未读")
                                }
                                VStack(alignment: .leading, spacing: 7) {
                                    Text(item.title).font(.headline)
                                    Text(item.body).font(.subheadline).foregroundStyle(.secondary).lineLimit(2)
                                    Text(item.createdAt).font(.caption).foregroundStyle(.tertiary)
                                }.padding(.vertical, 5)
                            }
                        }
                        .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                            Button("删除", systemImage: "trash", role: .destructive) { removal = item }
                            if item.readAt == nil {
                                Button("已读", systemImage: "envelope.open") {
                                    Task { await reader.updateInbox("\(item.id)/read") }
                                }.tint(.blue)
                            }
                        }
                    }
                }
                .listStyle(.plain)
                .overlay { if reader.inbox.items.isEmpty { ContentUnavailableView("暂无通知", systemImage: "bell") } }
                .refreshable { await reader.loadInbox() }
                .task { await reader.loadInbox() }
            }
        }
        .navigationTitle("通知")
        .confirmationDialog("删除后网站上也会移除这条通知。", isPresented: Binding(
            get: { removal != nil }, set: { if !$0 { removal = nil } }
        ), titleVisibility: .visible, presenting: removal) { item in
            Button("删除通知", role: .destructive) { Task { await reader.updateInbox("\(item.id)", delete: true) } }
        }
    }
}

private struct MessageView: View {
    let id: Int
    @Environment(ReaderSession.self) private var reader

    var body: some View {
        if reader.canUseAccount, let item = reader.inbox.items.first(where: { $0.id == id }) {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    Text(item.title).font(.title2.bold())
                    Text(item.createdAt).font(.caption).foregroundStyle(.secondary)
                    if item.format == "markdown" {
                        SummaryText(raw: item.body).modifier(SummaryLinks())
                    } else {
                        Text(item.body).lineSpacing(6).textSelection(.enabled)
                    }
                    if item.readAt == nil {
                        Button("标为已读", systemImage: "envelope.open") {
                            Task { await reader.updateInbox("\(id)/read") }
                        }.buttonStyle(.borderedProminent)
                    }
                }.frame(maxWidth: .infinity, alignment: .leading).padding()
            }
        } else { ContentUnavailableView("通知暂不可用", systemImage: "bell.slash") }
    }
}

struct DigestView: View {
    @Environment(ReaderSession.self) private var reader

    var body: some View {
        Group {
            if !reader.signedIn {
                SignInPrompt(title: "登录后查看每日总结")
            } else if !reader.canUseAccount || reader.preferences == nil {
                RetryView(message: "需要联网验证账号和权限。") { await reader.refresh() }
            } else if reader.access?.viewDailyDigest != true {
                let granted = reader.access?.permissions["daily_digest"] == true
                ContentUnavailableView(granted ? "尚未启用每日总结" : "账号暂无每日总结权限", systemImage: "sparkles",
                                       description: Text(granted ? "可在「我的 → AI 设置」中启用" : "请联系网站管理员"))
            } else if let digest = reader.digest {
                ScrollView {
                    VStack(alignment: .leading, spacing: 16) {
                        HStack {
                            Image(systemName: "sparkles").font(.title2).foregroundStyle(AIStyle.spectrum)
                                .accessibilityHidden(true)
                            VStack(alignment: .leading, spacing: 3) {
                                if let date = digest.date { Text(date).font(.headline.monospacedDigit()) }
                                if let count = digest.articleCount, digest.status == "completed" {
                                    Text("基于 \(count) 篇文章生成").font(.caption).foregroundStyle(.secondary)
                                }
                            }
                            Spacer()
                            if digest.status == "completed", digest.summary != nil,
                               let date = digest.date, reader.access?.viewTts == true {
                                Button("朗读", systemImage: "waveform") { reader.player.play(digest: date, reader: reader) }
                                    .buttonStyle(AIButtonStyle())
                            }
                        }
                        if digest.status == "completed", let summary = digest.summary {
                            AICard { SummaryText(raw: summary, digest: true) }
                                .modifier(SummaryLinks())
                                .onAppear { reader.library.history.lastDigest = digest.date }
                        } else if ["generating", "retrying"].contains(digest.status) {
                            ProgressView("正在生成每日总结…").frame(maxWidth: .infinity)
                        } else if digest.status == "scheduled" {
                            Text("计划于 \(digest.generateAt ?? "") 生成").font(.headline)
                            if let zone = digest.timezone { Text(zone).font(.footnote).foregroundStyle(.secondary) }
                        } else {
                            RetryView(message: digest.status == "failed" ? "今天的总结生成失败。" : "暂无每日总结。") {
                                await reader.loadDigest()
                            }
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading).padding()
                }.refreshable { await reader.loadDigest() }
            } else {
                RetryView(message: "暂时无法读取每日总结。") { await reader.loadDigest() }
            }
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            if reader.player.visible {
                MiniPlayer().frame(height: 52).glassEffect().padding(.horizontal).padding(.bottom, 8)
            }
        }
        .navigationTitle("每日总结").navigationBarTitleDisplayMode(.inline).task { await reader.loadDigest() }
        .alert("RayNews", isPresented: Binding(get: { reader.alert != nil }, set: { if !$0 { reader.alert = nil } })) {
            Button("好", role: .cancel) {}
        } message: { Text(reader.alert ?? "") }
    }
}
