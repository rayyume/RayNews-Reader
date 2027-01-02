import SwiftUI

private struct PlaybackCover: View {
    let track: AudioPlayer.Track
    let size: CGFloat
    @Environment(ReaderSession.self) private var reader
    @State private var artwork: UIImage?

    var body: some View {
        Group {
            if let artwork {
                let cover = Image(uiImage: artwork).resizable().scaledToFill()
                cover.frame(width: size, height: size).background {
                    // A site may supply an icon with transparent corners as its thumbnail.
                    if let alpha = artwork.cgImage?.alphaInfo,
                       ![.none, .noneSkipFirst, .noneSkipLast].contains(alpha) {
                        cover.scaleEffect(1.3).blur(radius: size * 0.04)
                    }
                }
            } else {
                Image(.rayNewsLogo).renderingMode(.original).resizable().scaledToFill()
            }
        }
        .frame(width: size, height: size)
        .clipped()
        .accessibilityHidden(true)
        .task(id: track.id) {
            artwork = nil
            guard let article = track.article, let url = reader.site.imageURL(article.thumb) else { return }
            let image = try? await reader.library.image(url, id: article.id, pixels: size < 50 ? 350 : 800)
            if !Task.isCancelled { artwork = image }
        }
    }
}

struct MiniPlayer: View {
    @Environment(ReaderSession.self) private var reader
    @State private var expanded = false

    var body: some View {
        let player = reader.player
        HStack(spacing: 0) {
            Button { expanded = true } label: {
                HStack(spacing: 10) {
                    if let track = player.current {
                        PlaybackCover(track: track, size: 30)
                            .clipShape(Circle())
                            .padding(3)
                            .overlay {
                                Circle().stroke(.secondary.opacity(0.18), lineWidth: 2)
                                Circle().trim(from: 0, to: player.duration > 0 ? min(1, player.elapsed / player.duration) : 1)
                                    .stroke(AIStyle.rim, style: StrokeStyle(lineWidth: 2, lineCap: .round))
                                    .rotationEffect(.degrees(-90))
                            }
                    }
                    Text(player.waitingForService ? player.loadingTitle : player.title)
                        .font(.subheadline.weight(.semibold)).lineLimit(1)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .accessibilityHint("打开播放器")
            .accessibilityIdentifier("now-playing")
            if player.loading {
                ProgressView().frame(width: 44, height: 44).accessibilityLabel(player.loadingTitle)
            } else {
                control(player.playing ? "暂停" : "播放", player.playing ? "pause.fill" : "play.fill", player.toggle)
            }
            control("关闭", "xmark", player.stop).foregroundStyle(.secondary)
        }
        .padding(.leading, 12).padding(.trailing, 6).buttonStyle(.plain)
        .sheet(isPresented: $expanded) {
            NavigationStack {
                PlaybackPanel()
                    .toolbar {
                        ToolbarItem(placement: .confirmationAction) { Button("完成") { expanded = false } }
                    }
            }
            .presentationDragIndicator(.visible)
            .onChange(of: player.visible) { if !player.visible { expanded = false } }
        }
    }

    private func control(_ title: String, _ icon: String, _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: icon).frame(width: 44, height: 44).contentShape(Rectangle())
        }
        .accessibilityLabel(title)
    }
}

private struct PlaybackPanel: View {
    @Environment(ReaderSession.self) private var reader
    @Environment(\.dynamicTypeSize) private var typeSize
    @AppStorage("continuousPlay") private var continuous = false
    private var player: AudioPlayer { reader.player }

    private func time(_ seconds: Double) -> String {
        let value = Duration.seconds(max(0, seconds.rounded(.down)))
        return value.formatted(.time(pattern: player.duration >= 3600 ? .hourMinuteSecond : .minuteSecond))
    }

    var body: some View {
        ScrollView {
            if let track = player.current {
                VStack(spacing: 21) {
                    PlaybackCover(track: track, size: typeSize.isAccessibilitySize ? 126 : 204)
                        .clipShape(.rect(cornerRadius: 26))
                        .overlay { RoundedRectangle(cornerRadius: 26).strokeBorder(.white.opacity(0.26)) }
                        .background { RoundedRectangle(cornerRadius: 26).fill(AIStyle.spectrum).blur(radius: 22).opacity(0.46) }
                        .padding(.vertical, 14)
                    VStack(spacing: 7) {
                        Text(track.title).font(.title2.bold()).multilineTextAlignment(.center)
                        if let article = track.article {
                            HStack {
                                SourceBadge(article: article)
                                Text(article.published).font(.footnote).foregroundStyle(.secondary)
                            }
                        } else {
                            Label(track.url == nil ? "RayNews 每日总结" : "RayNews 播客", systemImage: "waveform")
                                .font(.subheadline.weight(.medium)).labelStyle(AILabelStyle())
                        }
                    }
                    progress
                    controls
                    options
                }
                .padding(.horizontal, 24).padding(.bottom, 24)
                .frame(maxWidth: 540).frame(maxWidth: .infinity)
            }
        }
        .background {
            AIStyle.spectrum.opacity(0.14)
                .mask(LinearGradient(colors: [.white, .clear], startPoint: .top, endPoint: .bottom))
                .ignoresSafeArea()
        }
        .navigationTitle(player.loading ? "准备播放" : (player.playing ? "正在播放" : "已暂停"))
        .navigationBarTitleDisplayMode(.inline)
    }

    private var progress: some View {
        VStack(spacing: 3) {
            if player.duration > 0 {
                Slider(value: Binding(get: { min(max(0, player.elapsed), player.duration) }, set: player.seek),
                       in: 0...player.duration)
                    .tint(.indigo)
                    .accessibilityLabel("播放进度")
                    .accessibilityValue("\(time(player.elapsed))，共 \(time(player.duration))")
                HStack {
                    Text(time(player.elapsed))
                    Spacer()
                    Text(time(player.duration))
                }
                .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                .accessibilityHidden(true)
            } else {
                HStack {
                    if player.loading { ProgressView().controlSize(.small) }
                    else { Image(systemName: "waveform").foregroundStyle(AIStyle.spectrum) }
                    Text(player.loading ? player.loadingTitle : (player.streaming ? "正在生成朗读" : "正在载入音频"))
                    Spacer()
                    Text(time(player.elapsed)).monospacedDigit()
                }
                .font(.subheadline).foregroundStyle(.secondary).frame(minHeight: 44)
            }
        }
    }

    private var controls: some View {
        HStack(spacing: 0) {
            transport("上一篇", "backward.end.fill") { player.move(-1) }.disabled(!player.hasPrevious)
            Spacer(minLength: 0)
            transport("后退 15 秒", "gobackward.15") { player.handle(.skip(-15)) }.disabled(player.duration <= 0)
            Spacer(minLength: 0)
            Button(action: player.toggle) {
                Image(systemName: player.playing ? "pause.fill" : "play.fill")
                    .font(.system(size: 26, weight: .bold))
                    .frame(width: 68, height: 68)
                    .foregroundStyle(.white)
                    .background(LinearGradient(colors: [.indigo, .purple], startPoint: .topLeading, endPoint: .bottomTrailing),
                                in: Circle())
                    .shadow(color: .indigo.opacity(0.28), radius: 9, y: 5)
            }
            .accessibilityLabel(player.playing ? "暂停" : "播放")
            .disabled(player.loading)
            Spacer(minLength: 0)
            transport("前进 15 秒", "goforward.15") { player.handle(.skip(15)) }.disabled(player.duration <= 0)
            Spacer(minLength: 0)
            transport("下一篇", "forward.end.fill") { player.move(1) }.disabled(!player.hasNext)
        }
        .buttonStyle(.plain)
    }

    private func transport(_ label: String, _ symbol: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: symbol).font(.system(size: 22, weight: .medium))
                .frame(width: 44, height: 44).contentShape(Rectangle())
        }
        .accessibilityLabel(label)
    }

    private var options: some View {
        VStack(spacing: 12) {
            HStack {
                PlaybackRate()
                Spacer()
                Toggle("连续播放", isOn: $continuous).toggleStyle(.button).tint(.indigo)
            }
            .buttonStyle(.bordered).buttonBorderShape(.capsule)
            Divider()
            HStack {
                if let article = player.current?.article {
                    NavigationLink {
                        ArticleReader(initial: article, articles: player.tracks.compactMap(\.article))
                    } label: {
                        Label("查看文章", systemImage: "doc.text")
                    }
                }
                Spacer()
                Button("停止播放", role: .destructive, action: player.stop)
            }
            .frame(minHeight: 44)
        }
        .font(.subheadline.weight(.medium))
    }
}

private struct PlaybackRate: View {
    @Environment(ReaderSession.self) private var reader

    var body: some View {
        let player = reader.player
        Picker("播放速度", selection: Binding(get: { player.rate }, set: player.changeRate)) {
            ForEach([0.75, 1, 1.25, 1.5, 1.75, 2], id: \.self) { rate in
                Text("\(rate.formatted())×").tag(rate)
            }
        }
    }
}

struct AudioSettings: View {
    @Environment(ReaderSession.self) private var reader
    @AppStorage("continuousPlay") private var continuous = false

    var body: some View {
        if reader.player.visible {
            PlaybackPanel()
        } else {
            Form {
                PlaybackRate()
                Toggle("连续播放", isOn: $continuous)
            }.navigationTitle("播放设置")
        }
    }
}
