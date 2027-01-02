import SwiftUI

struct ReadingSettings: View {
    @AppStorage("articleMargin") private var margin = 20.0
    @AppStorage("articleSize") private var fontSize = 18.0
    @AppStorage("articleSpacing") private var spacing = 7.0
    @AppStorage("articleFont") private var fontName = "default"
    @AppStorage("articleBackground") private var paper = "system"
    @AppStorage("dimRead") private var dimRead = true
    @AppStorage("restoreReading") private var restore = true

    var body: some View {
        Form {
            Section("文章排版") {
                Picker("字体", selection: $fontName) {
                    Text("系统").tag("default")
                    Text("衬线").tag("serif")
                    Text("圆体").tag("rounded")
                }
                Stepper("字号  \(Int(fontSize))", value: $fontSize, in: 14...32)
                Stepper("行距  \(Int(spacing))", value: $spacing, in: 2...16)
                Stepper("页边距  \(Int(margin))", value: $margin, in: 12...40, step: 2)
                Picker("阅读背景", selection: $paper) {
                    Text("跟随外观").tag("system")
                    Text("暖白").tag("cream")
                    Text("浅绿").tag("green")
                }
            }
            Section("本机阅读记录") {
                Toggle("淡化已读标题", isOn: $dimRead)
                Toggle("恢复阅读位置", isOn: $restore)
            }
            Button("恢复默认排版") {
                margin = 20
                fontSize = 18
                spacing = 7
                fontName = "default"
                paper = "system"
            }
        }.navigationTitle("阅读设置").navigationBarTitleDisplayMode(.inline)
    }
}

struct StorageSettings: View {
    @Environment(ReaderSession.self) private var reader
    @AppStorage("allowCellularDownload") private var allowCellular = false
    @State private var space = (normal: 0, pinned: 0)
    @State private var clear = false

    var body: some View {
        Form {
            Section {
                LabeledContent("普通缓存", value: bytes(space.normal))
                LabeledContent("收藏下载", value: bytes(space.pinned))
                Button("清理普通缓存", role: .destructive) { clear = true }
            } footer: {
                Text("普通缓存最多保留 7 天或 500 MB。清理时保留收藏下载和阅读记录。单篇下载可在「收藏」中移除。")
            }
            Section {
                Toggle("允许蜂窝网络自动下载", isOn: $allowCellular)
                    .onChange(of: allowCellular) { reader.resumeDownloads() }
            } footer: {
                Text("新收藏默认等待 Wi-Fi。你也可以在收藏页立即下载单篇文章。")
            }
            if let failure = reader.library.storageError {
                Section {
                    Text(failure).foregroundStyle(.red)
                    Button("重试下载") { reader.resumeDownloads(retryIncomplete: true) }
                }
            }
        }
        .navigationTitle("缓存管理")
        .task { space = reader.library.usage() }
        .confirmationDialog("清理普通缓存？", isPresented: $clear, titleVisibility: .visible) {
            Button("清理", role: .destructive) {
                reader.library.trim(clear: true)
                reader.resumeDownloads(retryIncomplete: true)
                space = reader.library.usage()
            }
        }
    }

    private func bytes(_ value: Int) -> String {
        ByteCountFormatter.string(fromByteCount: Int64(value), countStyle: .file)
    }
}

struct AccountSettings: View {
    enum Page: String { case ai = "AI 设置", notifications = "通知设置", appearance = "外观" }
    let page: Page
    @Environment(ReaderSession.self) private var reader
    @State private var email = ""
    @State private var busy = false
    @State private var failure: String?

    var body: some View {
        Form {
            if let preferences = reader.preferences, reader.canUseAccount {
                switch page {
                case .ai: ai(preferences.access)
                case .notifications: notifications(preferences)
                case .appearance:
                    Picker("网站与 App 外观", selection: Binding(get: { preferences.themePreference },
                            set: { save(["theme_preference": $0]) })) {
                        Text("跟随系统").tag("system")
                        Text("浅色").tag("light")
                        Text("深色").tag("dark")
                    }.pickerStyle(.inline)
                }
                if busy { ProgressView() }
                if let failure { Text(failure).foregroundStyle(.red) }
            } else {
                RetryView(message: "暂时无法读取网站设置。") { await reader.refresh() }
            }
        }
        .disabled(busy)
        .navigationTitle(page.rawValue)
        .onAppear { email = reader.preferences?.notificationConfig?.resend?.toEmail ?? "" }
    }

    private func ai(_ access: Access) -> some View {
        Section {
            preference("文章摘要", "view_summary", access.viewSummary, service: "summary")
            preference("标题精简", "view_title_shortening", access.viewTitleShortening, service: "title_shortening")
            preference("标题翻译", "view_title_translation", access.viewTitleTranslation, service: "translation")
            preference("正文翻译", "view_translation", access.viewTranslation, service: "translation")
            preference("每日总结", "view_daily_digest", access.viewDailyDigest, service: "daily_digest")
            preference("语音朗读", "view_tts", access.viewTts, service: "tts")
        } footer: {
            Text("与网站同步。灰色选项需要管理员授权或配置相应服务。")
        }
    }

    private func preference(_ label: String, _ key: String, _ value: Bool, service: String) -> some View {
        Toggle(isOn: Binding(get: { value }, set: { save([key: $0]) })) {
            AIServiceLabel(title: label, service: key == "view_title_translation" ? key : service)
        }
        .disabled(reader.access?.permissions[service] != true || reader.access?.services[service] != true)
    }

    private func notifications(_ settings: Preferences) -> some View {
        Section {
            Toggle("每日总结站内通知", isOn: Binding(get: { settings.dailySummaryInappEnabled },
                                               set: { save(["daily_summary_inapp_enabled": $0]) }))
            TextField("接收邮箱", text: $email).textContentType(.emailAddress).keyboardType(.emailAddress)
                .textInputAutocapitalization(.never).autocorrectionDisabled()
            Button("保存邮箱") { save([:], destination: email) }
            Toggle("每日总结邮件", isOn: Binding(get: { settings.dailySummaryEnabled },
                                            set: { save(["daily_summary_enabled": $0], destination: $0 ? email : nil) }))
                .disabled(email.isEmpty && !settings.dailySummaryEnabled)
        } footer: {
            Text("接收邮箱仅用于每日总结。设备绑定提醒发送至账号注册邮箱。")
        }
        .disabled(!settings.access.viewDailyDigest)
    }

    private func save(_ values: [String: Any], destination: String? = nil) {
        guard !busy else { return }
        busy = true
        failure = nil
        Task {
            defer { busy = false }
            do {
                var changes = values
                if let destination {
                    // Keep notification providers unknown to this client intact.
                    let current = try await reader.api.bytes("settings")
                    let data = try JSONSerialization.jsonObject(with: current) as? [String: Any]
                    guard var config = data?["notification_config"] as? [String: Any] else {
                        throw ReaderError.message("无法读取通知配置。")
                    }
                    var resend = config["resend"] as? [String: Any] ?? [:]
                    resend["to_email"] = destination.trimmingCharacters(in: .whitespacesAndNewlines)
                    config["resend"] = resend
                    changes["notification_config"] = config
                }
                try await reader.updatePreferences(changes)
                if destination != nil { email = reader.preferences?.notificationConfig?.resend?.toEmail ?? "" }
            } catch ReaderError.response(400, _, _) {
                failure = "请检查接收邮箱和设置。"
            } catch { failure = error.localizedDescription }
        }
    }
}
