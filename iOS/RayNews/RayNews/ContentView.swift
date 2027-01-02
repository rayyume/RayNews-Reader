import SwiftUI

struct ContentView: View {
    @State private var app = AppState()
    @Environment(\.scenePhase) private var phase

    var body: some View {
        Group {
            if let reader = app.reader {
                ReaderTabs()
                    .id(reader.id)
                    .environment(reader)
                    .preferredColorScheme(scheme(reader.preferences?.themePreference))
                    .task { await reader.refresh() }
                    .onChange(of: phase) { _, value in
                        if value == .active { Task { await reader.refresh() } }
                    }
            } else {
                LoginView()
            }
        }
        .environment(app)
        .onAppear { app.restore() }
    }

    private func scheme(_ value: String?) -> ColorScheme? {
        switch value {
        case "dark": .dark
        case "light": .light
        default: nil
        }
    }
}

struct Brand: View {
    var size: CGFloat = 32
    var body: some View {
        Image(.rayNewsLogo).renderingMode(.original)
            .resizable()
            .frame(width: size, height: size)
            .clipShape(.rect(cornerRadius: size * 0.24, style: .continuous))
            .accessibilityHidden(true)
    }
}

private struct LoginView: View {
    @Environment(AppState.self) private var app
    @State private var password = ""
    @State private var confirmRemoval = false
    @FocusState private var focus: Field?
    private enum Field { case site, login, password }

    var body: some View {
        @Bindable var app = app
        let locked = app.record?.accountID != nil
        NavigationStack {
            Form {
                Section {
                    VStack(spacing: 12) {
                        Brand(size: 78)
                        Text("RayNews").font(.largeTitle.bold())
                    }
                    .frame(maxWidth: .infinity)
                    .listRowBackground(Color.clear)
                }
                Section {
                    TextField("RayNews 首页地址", text: $app.address)
                        .textContentType(.URL)
                        .keyboardType(.URL)
                        .focused($focus, equals: .site)
                        .submitLabel(.next)
                        .onSubmit { focus = .login }
                        .disabled(locked)
                        .accessibilityIdentifier("site")
                    TextField("用户名或邮箱", text: $app.login)
                        .textContentType(.username)
                        .focused($focus, equals: .login)
                        .submitLabel(.next)
                        .onSubmit { focus = .password }
                        .disabled(locked)
                        .accessibilityIdentifier("login")
                    SecureField("密码", text: $password)
                        .textContentType(.password)
                        .focused($focus, equals: .password)
                        .submitLabel(.go)
                        .onSubmit(submit)
                        .accessibilityIdentifier("password")
                } footer: {
                    if let site = try? Site(app.address) {
                        Text("将连接 \(site.url.absoluteString)")
                    } else {
                        Text("输入自托管网站地址，例如 https://news.example.com")
                    }
                }
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                if let message = app.message {
                    Text(message).foregroundStyle(.red).font(.callout).listRowBackground(Color.clear)
                }
                Section {
                    Button(action: submit) {
                        Group {
                            if app.connecting { ProgressView() }
                            else { Text(locked ? "重新登录" : "登录并绑定").fontWeight(.semibold) }
                        }.frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.glassProminent)
                    .controlSize(.large)
                    .disabled(!app.started || app.address.isEmpty || app.login.isEmpty || password.isEmpty)
                    .accessibilityIdentifier("bind")
                    .listRowBackground(Color.clear)
                    .listRowInsets(EdgeInsets())
                } footer: {
                    Text("首次绑定后，网站会发送站内通知。若已配置邮件服务，还会提醒你的注册邮箱。")
                }
                if !app.started {
                    Button("重试读取钥匙串") { app.restore() }
                } else if locked {
                    Button("清除本机绑定", role: .destructive) { confirmRemoval = true }
                } else {
                    Button("查看公开新闻") {
                        password = ""
                        app.browse()
                    }
                    .disabled(app.address.isEmpty)
                    .accessibilityIdentifier("guest")
                    Text("公开阅读显示原文。AI 摘要、翻译和每日总结需登录后按账号权限查看。")
                        .font(.footnote).foregroundStyle(.secondary)
                        .listRowBackground(Color.clear)
                }
            }
            .disabled(app.connecting)
            .scrollDismissesKeyboard(.interactively)
            .confirmationDialog("仅清除本机凭据和缓存，网站端仍需在账号设置中撤销设备。", isPresented: $confirmRemoval,
                                titleVisibility: .visible) {
                Button("清除本机数据", role: .destructive) { app.clearLocal() }
            }
        }
    }

    private func submit() {
        guard !app.connecting, !password.isEmpty else { return }
        focus = nil
        let value = password
        password = ""
        Task { await app.bind(password: value) }
    }
}

private struct ReaderTabs: View {
    @Environment(ReaderSession.self) private var reader
    @Environment(\.scenePhase) private var phase
    @State private var selected = 0
    @State private var feedPanel: NewsFeed.Panel?
    private enum SyncMode { case active, backgroundAudio, suspended }

    var body: some View {
        let mode: SyncMode = phase == .active ? .active : (reader.player.isSpeech ? .backgroundAudio : .suspended)
        TabView(selection: $selected) {
            Tab("首页", systemImage: "newspaper", value: 0) {
                NavigationStack { NewsFeed(active: selected == 0, panel: $feedPanel) }
            }
            Tab("收藏", systemImage: "star", value: 1) {
                NavigationStack { FavoritesView() }
            }
            Tab("搜索", systemImage: "magnifyingglass", value: 2) {
                NavigationStack { SearchView() }
            }
            Tab(value: 3) {
                NavigationStack { ProfileView() }
            } label: {
                if let avatar = reader.avatar {
                    Label {
                        Text("我的")
                    } icon: {
                        Image(uiImage: avatar.tabIcon)
                    }
                } else {
                    Label("我的", systemImage: "person.crop.circle")
                }
            }
        }
        .modifier(PlayerAccessory(visible: reader.player.visible && feedPanel != .digest))
        .alert("RayNews", isPresented: Binding(get: { feedPanel != .digest && reader.alert != nil }, set: { if !$0 { reader.alert = nil } })) {
            Button("好", role: .cancel) {}
        } message: { Text(reader.alert ?? "") }
        .task(id: mode) {
            guard mode != .suspended else { return }
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(60)) } catch { return }
                if mode == .active {
                    await reader.refresh(periodic: true)
                } else if reader.player.isSpeech {
                    // Background TTS must follow website revocations as well.
                    await reader.loadPreferences()
                }
            }
        }
    }
}

private struct PlayerAccessory: ViewModifier {
    let visible: Bool
    func body(content: Content) -> some View {
        if #available(iOS 26.1, *) {
            content.tabViewBottomAccessory(isEnabled: visible) { MiniPlayer() }
        } else {
            content.overlay(alignment: .bottom) {
                if visible {
                    MiniPlayer().frame(height: 50).glassEffect().padding(.horizontal, 16).padding(.bottom, 66)
                }
            }
        }
    }
}

extension UIImage {
    var tabIcon: UIImage {
        let size = CGSize(width: 25, height: 25)
        return UIGraphicsImageRenderer(size: size).image { _ in
            let rect = CGRect(origin: .zero, size: size)
            UIBezierPath(ovalIn: rect).addClip()
            guard self.size.width > 0, self.size.height > 0 else { return }
            let scale = max(size.width / self.size.width, size.height / self.size.height)
            let width = self.size.width * scale
            let height = self.size.height * scale
            draw(in: CGRect(x: (size.width - width) / 2, y: (size.height - height) / 2,
                            width: width, height: height))
        }.withRenderingMode(.alwaysOriginal)
    }
}

struct SignInPrompt: View {
    @Environment(AppState.self) private var app
    let title: String
    var body: some View {
        ContentUnavailableView {
            Label(title, systemImage: "person.crop.circle")
        } actions: {
            Button("登录并绑定") { app.requireLogin() }.buttonStyle(.borderedProminent)
        }
    }
}

struct RetryView: View {
    let message: String
    let retry: () async -> Void
    var body: some View {
        VStack(spacing: 10) {
            Text(message).font(.callout).foregroundStyle(.secondary).multilineTextAlignment(.center)
            Button("重试") { Task { await retry() } }
                .buttonStyle(.bordered)
        }
        .padding()
        .frame(maxWidth: .infinity)
    }
}

#Preview("公开新闻") {
    let reader = ReaderSession(site: try! Site("https://news.rayyu.me"), login: nil)
    ReaderTabs().environment(reader).environment(AppState())
        .task { await reader.refresh() }
}

#Preview("登录并绑定") {
    ContentView()
}

#if DEBUG
#Preview("AI 摘要与翻译 · 示例") {
    ReaderPreview(page: .article)
}

#Preview("每日总结 · 示例") {
    ReaderPreview(page: .digest)
}
#endif
