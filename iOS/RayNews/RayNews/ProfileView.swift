import SwiftUI
import PhotosUI

struct ProfileView: View {
    @Environment(AppState.self) private var app
    @Environment(ReaderSession.self) private var reader
    @State private var logout = false
    @State private var refresh = false
    @State private var refreshing = false

    var body: some View {
        List {
            Section {
                if let account = reader.user {
                    NavigationLink {
                        EditProfile(account: account)
                    } label: {
                        HStack(spacing: 14) {
                            Avatar(image: reader.avatar, size: 60)
                            VStack(alignment: .leading, spacing: 5) {
                                Text(account.name).font(.title3.weight(.semibold))
                                Text(account.email).font(.subheadline).foregroundStyle(.secondary)
                            }
                        }.padding(.vertical, 6)
                    }.disabled(!reader.canUseAccount)
                    NavigationLink { DevicesView() } label: { Label("已绑定的网站", systemImage: "link") }
                } else {
                    HStack(spacing: 15) {
                        Brand(size: 54)
                        VStack(alignment: .leading, spacing: 4) {
                            Text("公开阅读").font(.headline)
                            Text(reader.site.url.absoluteString).font(.subheadline).foregroundStyle(.secondary)
                        }
                    }.padding(.vertical, 6)
                    Button("登录或更换网站", systemImage: "person.crop.circle") { app.requireLogin() }
                }
                if reader.offline || reader.lastError != nil {
                    RetryView(message: reader.offline ? "当前离线，保留本机阅读记录。" : (reader.lastError ?? "")) {
                        await reader.refresh()
                    }
                }
            }
            Section {
                NavigationLink { ReadingSettings() } label: { Label("阅读设置", systemImage: "textformat.size") }
                NavigationLink { AudioSettings() } label: { Label("播放设置", systemImage: "headphones") }
                NavigationLink { PodcastView() } label: { Label("播客", systemImage: "waveform") }
                NavigationLink { StorageSettings() } label: { Label("缓存管理", systemImage: "internaldrive") }
            }
            if reader.signedIn {
                Section {
                    NavigationLink { AccountSettings(page: .ai) } label: { Label("AI 设置", systemImage: "sparkles").labelStyle(AILabelStyle()) }
                    NavigationLink { AccountSettings(page: .notifications) } label: { Label("通知设置", systemImage: "bell") }
                    NavigationLink { AccountSettings(page: .appearance) } label: { Label("外观", systemImage: "circle.lefthalf.filled") }
                }.disabled(!reader.canUseAccount)
                Section {
                    Button(refreshing ? "正在提交…" : "刷新新闻源", systemImage: "arrow.clockwise") { refresh = true }
                        .disabled(refreshing || !reader.canUseAccount)
                    if reader.user?.role == "admin" && reader.canUseAccount {
                        NavigationLink { AdminView() } label: { Label("网站管理", systemImage: "gearshape.2") }
                    }
                }
                Button("退出登录", role: .destructive) { logout = true }
            }
        }
        .labelStyle(.titleAndIcon)
        .navigationTitle("我的")
        .refreshable { await reader.refresh() }
        .confirmationDialog("退出后需重新登录，保留当前设备绑定和离线数据。", isPresented: $logout, titleVisibility: .visible) {
            Button("退出登录", role: .destructive) { app.requireLogin(explicit: true) }
        }
        .confirmationDialog("这会让网站抓取所有订阅源。只需查看已有新闻时，可在首页下拉刷新。",
                            isPresented: $refresh, titleVisibility: .visible) {
            Button("开始抓取") {
                Task {
                    refreshing = true
                    defer { refreshing = false }
                    do {
                        _ = try await reader.api.bytes("auth/refresh", method: "POST")
                        reader.alert = "网站已收到抓取请求。可稍后下拉更新首页。"
                    } catch { reader.alert = error.localizedDescription }
                }
            }
        }
    }
}

private struct Avatar: View {
    let image: UIImage?
    let size: CGFloat

    var body: some View {
        Group {
            if let image {
                Image(uiImage: image).resizable().scaledToFill()
            } else {
                Image(systemName: "person.crop.circle.fill").resizable().foregroundStyle(.secondary)
            }
        }
        .frame(width: size, height: size).clipShape(Circle()).accessibilityHidden(true)
    }
}

private struct EditProfile: View {
    let account: Account
    @Environment(ReaderSession.self) private var reader
    @Environment(\.dismiss) private var dismiss
    @State private var name = ""
    @State private var photo: PhotosPickerItem?
    @State private var preview: UIImage?
    @State private var preparing = false
    @State private var saving = false
    @State private var failure: String?

    var body: some View {
        let photoPreview = preview ?? reader.avatar
        let nickname = name.trimmingCharacters(in: .whitespacesAndNewlines)
        Form {
            Section {
                PhotosPicker(selection: $photo, matching: .images) {
                    VStack(spacing: 10) {
                        Avatar(image: photoPreview, size: 90)
                        if preparing { ProgressView() } else { Text("选择头像") }
                    }.frame(maxWidth: .infinity).padding()
                }
                TextField("昵称", text: $name).textInputAutocapitalization(.never).autocorrectionDisabled()
                LabeledContent("邮箱", value: account.email)
            } footer: {
                Text("昵称也用作登录名。更新后仍可用邮箱登录。")
            }
            if let failure { Text(failure).foregroundStyle(.red) }
        }
        .disabled(saving)
        .onAppear { name = account.nickname }
        .task(id: photo) {
            guard let photo else { return }
            preparing = true
            preview = nil
            defer { if !Task.isCancelled { preparing = false } }
            guard let data = try? await photo.loadTransferable(type: Data.self), let image = UIImage(data: data),
                  let small = await image.byPreparingThumbnail(ofSize: CGSize(width: 480, height: 480)) else {
                if !Task.isCancelled { failure = "无法读取照片，请重新选择。" }
                return
            }
            guard !Task.isCancelled else { return }
            failure = nil
            preview = small
        }
        .navigationTitle("个人资料")
        .toolbar {
            Button("保存") {
                Task {
                    saving = true
                    defer { saving = false }
                    do {
                        let image = preview?.jpegData(compressionQuality: 0.82)
                        if preview != nil && image == nil { throw ReaderError.message("头像转换失败，请重新选择。") }
                        try await reader.changeProfile(name: nickname, image: image)
                        dismiss()
                    } catch { failure = error.localizedDescription }
                }
            }.disabled(!reader.canUseAccount || saving || preparing || nickname.isEmpty ||
                       (nickname == account.nickname && preview == nil))
        }
    }
}

private struct DevicesView: View {
    @Environment(AppState.self) private var app
    @Environment(ReaderSession.self) private var reader
    @State private var devices: [DeviceBinding] = []
    @State private var target: DeviceBinding?
    @State private var localOnly = false
    @State private var failure: String?
    @State private var pending = false

    var body: some View {
        Form {
            Section("当前设备") {
                LabeledContent("站点", value: reader.site.url.absoluteString)
                LabeledContent("账号", value: reader.user?.email ?? "")
                if let binding = reader.binding {
                    LabeledContent("设备编号", value: binding.shortID)
                    LabeledContent("绑定时间", value: binding.localDate)
                    Text(binding.mailDescription).font(.footnote).foregroundStyle(.secondary)
                    Button("解除绑定", role: .destructive) { target = binding }.disabled(!reader.canUseAccount)
                }
            }
            if reader.canUseAccount {
                Section("账号安全 · 其他已绑定设备") {
                    let others = devices.filter { $0.id != reader.binding?.id }
                    if others.isEmpty && failure == nil { Text("暂无其他设备").foregroundStyle(.secondary) }
                    ForEach(others) { device in
                        VStack(alignment: .leading, spacing: 6) {
                            Label("iOS · \(device.shortID)", systemImage: "iphone")
                            Text(device.localDate).font(.footnote).foregroundStyle(.secondary)
                            Button("撤销此设备", role: .destructive) { target = device }
                        }
                    }
                    if let failure { RetryView(message: failure, retry: load) }
                }
            }
            Section {
                Button("仅清除本机数据", role: .destructive) { localOnly = true }
            } footer: {
                Text("仅清除本机数据后，网站端的绑定仍然有效。可在网站「账号 → 已绑定设备」中撤销。")
            }
        }
        .disabled(pending)
        .navigationTitle("已绑定的网站")
        .task { await load() }.refreshable { await load() }
        .confirmationDialog("确认解除绑定？", isPresented: Binding(get: { target != nil }, set: { if !$0 { target = nil } }),
                            titleVisibility: .visible, presenting: target) { device in
            Button("确认解除绑定", role: .destructive) {
                Task {
                    pending = true
                    defer { pending = false }
                    do {
                        if device.id == reader.binding?.id {
                            try await app.unbind()
                        } else {
                            let _: Confirmation = try await reader.api.call("auth/ios/bindings/" + device.id, method: "DELETE")
                            await load()
                        }
                    } catch { reader.alert = error.localizedDescription }
                }
            }
        } message: { device in
            Text(device.id == reader.binding?.id ? "停止播放并清除这台设备上的账号、缓存和阅读记录。" : "该设备联网后将退出登录。")
        }
        .confirmationDialog("仅清除本机数据？网站端不会撤销绑定。", isPresented: $localOnly, titleVisibility: .visible) {
            Button("清除本机数据", role: .destructive) { app.clearLocal() }
        }
    }

    private func load() async {
        guard reader.canUseAccount else { return }
        do {
            let response: Items<DeviceBinding> = try await reader.api.get("auth/ios/bindings")
            devices = response.items
            failure = nil
        } catch { failure = error.localizedDescription }
    }
}
