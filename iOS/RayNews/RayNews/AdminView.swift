import SwiftUI

private struct SiteStats: Decodable {
    struct Counts: Decodable { let articles, users, favorites, cachedImages: Int }
    struct Storage: Decodable { let newsDb, appDb, imageCacheFiles, dataDirTotal: Int }
    let counts: Counts
    let storage: Storage
    let serverDate: String
}

private struct GenerationSettings: View {
    @Environment(ReaderSession.self) private var reader
    @State private var original: [String: Bool] = [:]
    @State private var flags: [String: Bool] = [:]
    @State private var failure: String?
    @State private var confirm = false
    @State private var saving = false

    var body: some View {
        Form {
            if !flags.isEmpty {
                Section {
                    flag("文章摘要", key: "auto_summary_enabled")
                    flag("精简标题", key: "auto_title_summary_enabled")
                    flag("翻译标题", key: "auto_translate_title")
                    flag("翻译正文", key: "auto_translate_content")
                } footer: {
                    Text("这些选项控制网站后台生成任务，可能产生模型调用费用。个人显示偏好可在「我的 → AI 设置」修改。")
                }
                Button("保存设置") { confirm = true }.disabled(flags == original || saving)
            } else if let failure { RetryView(message: failure) { await request() } }
            else { ProgressView() }
        }
        .task { await request() }
        .navigationTitle("AI 自动生成")
        .confirmationDialog("更新全站生成设置？", isPresented: $confirm, titleVisibility: .visible) {
            Button("确认更新") { Task { await request(save: true) } }
        }
        .modifier(AdminOnly())
    }

    private func flag(_ title: String, key: String) -> some View {
        Toggle(isOn: Binding(get: { flags[key] == true }, set: { flags[key] = $0 })) {
            AIServiceLabel(title: title, service: key)
        }
    }

    private func request(save: Bool = false) async {
        guard !saving else { return }
        saving = true
        defer { saving = false }
        do {
            let changes = flags.filter { original[$0.key] != $0.value }
            original = try await reader.api.call("admin/ai-generation", method: save ? "PUT" : "GET",
                                                 json: save ? changes : nil)
            flags = original
            failure = nil
        } catch {
            failure = error.localizedDescription
            if save { reader.alert = failure }
        }
    }
}

private struct BroadcastEditor: View {
    @Environment(ReaderSession.self) private var reader
    @Environment(\.dismiss) private var dismiss
    @State private var title = ""
    @State private var message = ""
    @State private var email = false
    @State private var markdown = false
    @State private var confirm = false
    @State private var busy = false
    @State private var operation = UUID().compact
    @State private var attempted = false
    @State private var error: String?

    var body: some View {
        Form {
            Section("发给网站所有用户") {
                TextField("标题", text: $title)
                TextField("正文", text: $message, axis: .vertical).lineLimit(5...16)
                Toggle("Markdown 格式", isOn: $markdown)
                Toggle("同时发送邮件", isOn: $email)
            }.disabled(attempted)
            Section("预览") {
                Text(title).font(.headline)
                Text(markdown ? plainMarkdown(message) : AttributedString(message))
            }
            if let error {
                Text(error).foregroundStyle(.red)
                Text("操作结果不确定。请先检查收件箱，重试会沿用本次发布编号。").font(.footnote)
            }
            Button(attempted ? "重试发布" : "发布通知") { confirm = true }
                .disabled(title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || title.count > 200 ||
                          message.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || message.unicodeScalars.count > 20000)
        }
        .disabled(busy)
        .navigationTitle("发布通知")
        .confirmationDialog(email ? "向所有用户发布站内通知并发送邮件？" : "向所有用户发布站内通知？",
                            isPresented: $confirm, titleVisibility: .visible) {
            Button("确认发布", role: .destructive) {
                Task {
                    guard !busy else { return }
                    busy = true
                    attempted = true
                    defer { busy = false }
                    do {
                        let _: Confirmation = try await reader.api.call("admin/notifications/broadcast", method: "POST", json: [
                            "broadcast_id": operation, "title": title, "body": message,
                            "format": markdown ? "markdown" : "plain", "email": email
                        ])
                        await reader.loadInbox()
                        dismiss()
                        reader.alert = "站内通知已发布。"
                    } catch {
                        self.error = error.localizedDescription
                        if case ReaderError.response(400, _, _) = error {
                            attempted = false
                            operation = UUID().compact
                        }
                    }
                }
            }
        } message: { Text("\(reader.site.url.absoluteString)\n\(title)") }
        .modifier(AdminOnly())
    }
}

private struct Episode: Decodable, Identifiable {
    let digestDate: String
    let state: String
    let error: String?
    let revision: Int
    let title: String?
    let transcript: String?
    var id: String { digestDate }
    var label: String {
        switch state {
        case "published": "已发布"
        case "failed": "失败"
        case "needs_review": "待审核"
        case "ready": "待发布"
        case "waiting": "等待中"
        case "retry": "将重试"
        case "pending", "queued": "排队中"
        default: "处理中"
        }
    }
}

private struct ManageEpisodes: View {
    private struct Episodes: Decodable { let episodes: [Episode] }
    @Environment(ReaderSession.self) private var reader
    @State private var episodes: [Episode] = []
    @State private var failure: String?
    @State private var loading = true

    var body: some View {
        List {
            if loading { ProgressView() }
            else if let failure { RetryView(message: failure, retry: load) }
            else if episodes.isEmpty { ContentUnavailableView("暂无节目", systemImage: "waveform") }
            ForEach(episodes) { episode in
                NavigationLink { EpisodeDetails(day: episode.digestDate) } label: {
                    LabeledContent(episode.digestDate, value: episode.label)
                }
            }
        }.navigationTitle("播客管理").task { await load() }.refreshable { await load() }
            .modifier(AdminOnly())
    }

    private func load() async {
        defer { loading = false }
        do {
            let result: Episodes = try await reader.api.get("admin/podcast/episodes")
            episodes = result.episodes
            failure = nil
        } catch { failure = error.localizedDescription }
    }
}

private struct EpisodeDetails: View {
    let day: String
    @Environment(ReaderSession.self) private var reader
    @State private var episode: Episode?
    @State private var message: String?
    @State private var action: String?
    @State private var busy = false

    var body: some View {
        List {
            if let episode {
                Section {
                    if let title = episode.title { Text(title).font(.headline) }
                    LabeledContent("状态", value: episode.label)
                    LabeledContent("版本", value: String(episode.revision))
                    if let error = episode.error, !error.isEmpty { Text(error).font(.footnote).foregroundStyle(.red) }
                    if episode.state == "ready" {
                        Button("发布到公开订阅源") { action = "publish" }
                    } else if ["failed", "needs_review", "waiting", "retry"].contains(episode.state) {
                        Button("重试生成") { action = "retry" }
                    }
                }
                if let transcript = episode.transcript { Section("文稿") { Text(transcript).textSelection(.enabled) } }
            }
            if let message { RetryView(message: message) { await request() } }
            if busy { ProgressView() }
        }
        .navigationTitle(day).disabled(busy)
        .task { await request() }.refreshable { await request() }
        .confirmationDialog(action == "publish" ? "公开发布本期播客？" : "重试本期生成？可能产生费用。",
                            isPresented: Binding(get: { action != nil }, set: { if !$0 { action = nil } }),
                            titleVisibility: .visible, presenting: action) { value in
            Button("确认", role: .destructive) { Task { await request(value) } }
        }
        .modifier(AdminOnly())
    }

    private func request(_ action: String? = nil) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        do {
            episode = try await reader.api.call("admin/podcast/episodes/" + day, method: action == nil ? "GET" : "POST",
                                                json: action.map { ["action": $0] })
            message = nil
        } catch { message = error.localizedDescription }
    }
}

private struct AdminOnly: ViewModifier {
    @Environment(ReaderSession.self) private var reader

    func body(content: Content) -> some View {
        if reader.canUseAccount && reader.user?.role == "admin" {
            content
        } else {
            ContentUnavailableView("需要管理员权限", systemImage: "lock")
        }
    }
}

struct AdminView: View {
    @Environment(ReaderSession.self) private var reader
    @State private var stats: SiteStats?
    @State private var failure: String?

    var body: some View {
        List {
            Section {
                NavigationLink { ManageUsers() } label: { Label("用户和权限", systemImage: "person.2") }
                NavigationLink { ManageSources() } label: { Label("订阅源", systemImage: "antenna.radiowaves.left.and.right") }
                NavigationLink { GenerationSettings() } label: { Label("AI 自动生成", systemImage: "sparkles").labelStyle(AILabelStyle()) }
                NavigationLink { BroadcastEditor() } label: { Label("发布站内通知", systemImage: "megaphone") }
                NavigationLink { ManageEpisodes() } label: { Label("播客管理", systemImage: "waveform") }
            }
            if let stats {
                Section("站点统计") {
                    LabeledContent("文章", value: stats.counts.articles.formatted())
                    LabeledContent("用户", value: stats.counts.users.formatted())
                    LabeledContent("收藏", value: stats.counts.favorites.formatted())
                    LabeledContent("图片", value: stats.counts.cachedImages.formatted())
                }
                Section("存储与维护") {
                    LabeledContent("服务器日期", value: stats.serverDate)
                    LabeledContent("新闻数据库", value: bytes(stats.storage.newsDb))
                    LabeledContent("账号数据库", value: bytes(stats.storage.appDb))
                    LabeledContent("图片缓存", value: bytes(stats.storage.imageCacheFiles))
                    LabeledContent("合计", value: bytes(stats.storage.dataDirTotal))
                    NavigationLink {
                        MaintenanceView(serverDate: stats.serverDate)
                    } label: { Label("调度与清理预览", systemImage: "calendar.badge.clock") }
                }
            } else if let failure { RetryView(message: failure, retry: load) }
            else { ProgressView() }
        }
        .navigationTitle("网站管理")
        .task { await load() }
        .refreshable { await load() }
        .modifier(AdminOnly())
    }

    private func bytes(_ count: Int) -> String {
        ByteCountFormatter.string(fromByteCount: Int64(count), countStyle: .file)
    }

    private func load() async {
        do { stats = try await reader.api.get("admin/server-stats"); failure = nil }
        catch { failure = error.localizedDescription }
    }
}

private struct MaintenanceView: View {
    private struct Schedule: Decodable {
        let running, dailySummaryEnabled: Bool
        let serverTime, timezoneHint, dailySummarySendTime: String
        let dailySummarySentUserIdsToday: [Int]
    }
    private struct Preview: Decodable {
        let ok, dryRun: Bool
        let beforeDate: String
        let matched, favoritesExcluded, toDelete, skippedInvalidDates, deleted: Int
    }

    @Environment(ReaderSession.self) private var reader
    @State private var status: Schedule?
    @State private var statusError: String?
    @State private var preview: Preview?
    @State private var previewError: String?
    @State private var busy = false
    @State private var cutoff: Date
    private let today: Date?
    private let formatter: DateFormatter

    init(serverDate: String) {
        // Keep dates as calendar days. The server may be a day ahead of the phone.
        let format = DateFormatter()
        format.locale = Locale(identifier: "en_US_POSIX")
        format.dateFormat = "yyyy-MM-dd"
        formatter = format
        let last = format.date(from: serverDate)
        today = last
        _cutoff = State(initialValue: last ?? .now)
    }

    var body: some View {
        Form {
            Section("网站任务") {
                if let status {
                    LabeledContent("调度器", value: status.running ? "运行中" : "已停止")
                    LabeledContent("服务器时间", value: status.serverTime)
                    LabeledContent("每日总结", value: status.dailySummaryEnabled ? "已开启" : "已关闭")
                    if status.dailySummaryEnabled {
                        LabeledContent("生成时间", value: status.dailySummarySendTime)
                        LabeledContent("时区", value: status.timezoneHint)
                        LabeledContent("本期已发送人数", value: status.dailySummarySentUserIdsToday.count.formatted())
                    }
                } else if let statusError {
                    RetryView(message: statusError, retry: loadStatus)
                } else { ProgressView() }
            }
            Section {
                if let today {
                    DatePicker("截止日期", selection: $cutoff, in: ...today, displayedComponents: .date)
                        .onChange(of: cutoff) { preview = nil; previewError = nil }
                    Button(busy ? "正在统计…" : "预览清理范围") { Task { await estimate() } }
                    if let previewError { Text(previewError).foregroundStyle(.red) }
                    if let preview {
                        LabeledContent("符合日期的文章", value: preview.matched.formatted())
                        LabeledContent("收藏保护", value: preview.favoritesExcluded.formatted())
                        LabeledContent("可清理文章", value: preview.toDelete.formatted())
                        if preview.skippedInvalidDates > 0 {
                            LabeledContent("跳过无效日期", value: preview.skippedInvalidDates.formatted())
                        }
                    }
                } else { Text("无法确认服务器日期，请刷新网站统计。") }
            } header: {
                Text("历史文章")
            } footer: {
                Text("仅统计截止日期当天及之前的文章。任何用户的收藏均受保护。实际删除需在网站上操作。")
            }.disabled(busy)
        }
        .navigationTitle("调度与清理预览")
        .task { await loadStatus() }
        .refreshable { await loadStatus() }
        .modifier(AdminOnly())
    }

    private func loadStatus() async {
        do {
            status = try await reader.api.get("admin/scheduler/status")
            statusError = nil
        } catch {
            status = nil
            statusError = error.localizedDescription
        }
    }

    private func estimate() async {
        guard !busy, today != nil, reader.canUseAccount, reader.user?.role == "admin" else { return }
        busy = true
        preview = nil
        previewError = nil
        defer { busy = false }
        let day = formatter.string(from: cutoff)
        do {
            let result: Preview = try await reader.api.call("admin/articles/purge", method: "POST",
                                                           json: ["before_date": day, "dry_run": true])
            guard result.ok, result.dryRun, result.deleted == 0, result.beforeDate == day else {
                throw ReaderError.message("无法核实清理预览，请在网站查看。")
            }
            preview = result
        } catch { previewError = error.localizedDescription }
    }
}

private struct Member: Decodable, Identifiable {
    let id: Int
    let nickname: String
    let email: String
    let role: String
    let aiPermissions: [String: Bool]
    let lastSeenAt: String?
    var isAdmin: Bool { role == "admin" }
}

private struct ManageUsers: View {
    private struct Members: Decodable { let users: [Member] }
    @Environment(ReaderSession.self) private var reader
    @State private var members: [Member] = []
    @State private var query = ""
    @State private var failure: String?

    var body: some View {
        List {
            if let failure { RetryView(message: failure, retry: load) }
            ForEach(members.filter { query.isEmpty || $0.nickname.localizedCaseInsensitiveContains(query)
                || $0.email.localizedCaseInsensitiveContains(query) }) { member in
                NavigationLink {
                    ManageMember(member: member)
                } label: {
                    VStack(alignment: .leading, spacing: 6) {
                        HStack {
                            Text(member.nickname).font(.headline)
                            if member.isAdmin { Text("管理员").font(.caption).foregroundStyle(.tint) }
                        }
                        Text(member.email).font(.subheadline).foregroundStyle(.secondary)
                    }
                }
            }
        }
        .navigationTitle("用户和权限")
        .searchable(text: $query, prompt: "昵称或邮箱")
        .task { await load() }
        .refreshable { await load() }
        .modifier(AdminOnly())
    }

    private func load() async {
        do {
            let response: Members = try await reader.api.get("auth/users")
            members = response.users
            failure = nil
        } catch { failure = error.localizedDescription }
    }
}

private struct ManageMember: View {
    let member: Member
    @Environment(ReaderSession.self) private var reader
    @Environment(\.dismiss) private var dismiss
    @State private var grants: [String: Bool] = [:]
    @State private var action: Operation?
    @State private var busy = false

    private enum Operation: String, Identifiable {
        case revoke = "使此账号在所有设备上退出"
        case promote = "设为管理员"
        case demote = "改为普通用户"
        case grants = "保存 AI 权限"
        case remove = "永久删除账号"
        var id: String { rawValue }
        var detail: String {
            switch self {
            case .promote: "将获得全站账号管理、权限调整及内容发布能力。原会话立即失效。"
            case .demote: "将失去站点管理权限。原会话立即失效。"
            case .revoke: "该用户需重新登录 App 和网页。"
            case .grants: "撤销权限会同时关闭该账号对应的 AI 显示设置。"
            case .remove: "账号、绑定和个人数据将永久删除。此操作无法撤回。"
            }
        }
    }

    var body: some View {
        Form {
            Section {
                LabeledContent("邮箱", value: member.email)
                LabeledContent("角色", value: member.isAdmin ? "管理员" : "普通用户")
                if let last = member.lastSeenAt { LabeledContent("最近访问", value: last) }
            }
            if !member.isAdmin {
                Section("AI 访问权限") {
                    permission("摘要", key: "summary")
                    permission("翻译", key: "translation")
                    permission("标题精简", key: "title_shortening")
                    permission("每日总结", key: "daily_digest")
                    permission("语音朗读", key: "tts")
                    Button("保存 AI 权限") { action = .grants }.disabled(grants == member.aiPermissions)
                }
            }
            if reader.user?.id != member.id {
                Section {
                    Button(member.isAdmin ? "改为普通用户" : "设为管理员") { action = member.isAdmin ? .demote : .promote }
                    Button("强制退出所有会话", role: .destructive) { action = .revoke }
                    Button("删除账号", role: .destructive) { action = .remove }
                }
            }
        }
        .disabled(busy)
        .onAppear { grants = member.aiPermissions }
        .navigationTitle(member.nickname)
        .confirmationDialog(action?.rawValue ?? "", isPresented: Binding(get: { action != nil },
                                     set: { if !$0 { action = nil } }), titleVisibility: .visible, presenting: action) { value in
            Button(value.rawValue, role: .destructive) { submit(value) }
        } message: { value in
            Text("\(member.email)\n\(value.detail)")
        }
        .modifier(AdminOnly())
    }

    private func permission(_ label: String, key: String) -> some View {
        Toggle(isOn: Binding(get: { grants[key] == true }, set: { grants[key] = $0 })) {
            AIServiceLabel(title: label, service: key)
        }
    }

    private func submit(_ operation: Operation) {
        guard !busy, reader.canUseAccount, reader.user?.role == "admin" else { return }
        busy = true
        let endpoint = "auth/users/\(member.id)"
        Task {
            defer { busy = false }
            do {
                switch operation {
                case .promote, .demote:
                    _ = try await reader.api.bytes(endpoint + "/role", method: "PUT",
                                                   json: ["role": operation == .promote ? "admin" : "user"])
                case .grants:
                    let changed = grants.filter { member.aiPermissions[$0.key] != $0.value }
                    _ = try await reader.api.bytes(endpoint + "/ai-permissions", method: "PUT", json: changed)
                case .revoke:
                    _ = try await reader.api.bytes(endpoint + "/revoke-tokens", method: "POST")
                case .remove:
                    _ = try await reader.api.bytes(endpoint, method: "DELETE")
                }
                dismiss()
            } catch { reader.alert = error.localizedDescription }
        }
    }
}

private struct ManageSources: View {
    @Environment(ReaderSession.self) private var reader
    @State private var query = ""

    var body: some View {
        List {
            if let catalog = reader.catalog {
                ForEach(catalog.sources.filter { query.isEmpty || $0.name.localizedCaseInsensitiveContains(query) ||
                    $0.source.localizedCaseInsensitiveContains(query) }) { source in
                    NavigationLink {
                        EditSource(source: source, catalog: catalog)
                    } label: {
                        LabeledContent(source.name, value: catalog.categoryNames[source.category ?? ""] ?? "待分类")
                    }
                }
            } else { RetryView(message: "暂时无法获取订阅源。") { await reader.refresh() } }
        }
        .searchable(text: $query, prompt: "搜索订阅源")
        .navigationTitle("订阅源")
        .refreshable { await reader.refresh() }
        .modifier(AdminOnly())
    }
}

private struct EditSource: View {
    let source: SourceCatalog.Source
    let catalog: SourceCatalog
    @Environment(ReaderSession.self) private var reader
    @Environment(\.dismiss) private var dismiss
    @State private var label = ""
    @State private var category = ""
    @State private var confirm = false
    @State private var busy = false

    var body: some View {
        Form {
            LabeledContent("来源", value: source.source)
            TextField("显示名称", text: $label)
            Picker("分类", selection: $category) {
                ForEach(catalog.categories, id: \.self) { key in Text(catalog.categoryNames[key] ?? key).tag(key) }
            }
            Button("保存更改") { confirm = true }
                .disabled(label.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || category.isEmpty ||
                          (label == source.name && category == source.category))
        }
        .onAppear {
            label = source.name
            category = source.category ?? catalog.categories.first ?? ""
        }
        .disabled(busy)
        .navigationTitle("编辑订阅源")
        .confirmationDialog("更改会影响整站。与已有来源同名时，网站可能合并来源。", isPresented: $confirm,
                            titleVisibility: .visible) {
            Button("确认保存", role: .destructive) {
                Task {
                    busy = true
                    defer { busy = false }
                    do {
                        _ = try await reader.api.bytes("sources", method: "PUT",
                                                       json: ["source": source.source, "label": label, "category": category])
                        await reader.refresh()
                        dismiss()
                    } catch { reader.alert = error.localizedDescription }
                }
            }
        }
        .modifier(AdminOnly())
    }
}
