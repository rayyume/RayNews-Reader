import AVFoundation
import MediaPlayer
import SwiftUI

@MainActor @Observable final class AudioPlayer {
    struct Track: Identifiable {
        let title: String
        let path: String
        var url: URL?
        var publishedAt: Date?
        var length: Int?
        var id: String { path }
    }

    private struct Job: Decodable {
        let id: String
        let status: String
        let error: String?
    }

    private(set) var tracks: [Track] = []
    private(set) var index = 0
    private(set) var loading = false
    private(set) var waitingForService = false
    var loadingTitle: String { waitingForService ? "语音服务繁忙，正在等待…" : "正在准备音频…" }
    private(set) var playing = false
    private(set) var elapsed = 0.0
    private(set) var duration = 0.0
    private(set) var rate = UserDefaults.standard.double(forKey: "audioRate")
    private var speech: AVAudioPlayer?
    private var podcast: AVPlayer?
    private var stream: SpeechStream?
    private let controls = PlaybackControls()
    private var task: Task<Void, Never>?
    private var clock: Task<Void, Never>?
    private var releasing: Task<Void, Never>?
    private var listener: String?
    private var interrupted = false
    private var wantsPlayback = false
    private weak var reader: ReaderSession?
    var visible: Bool { tracks.indices.contains(index) }
    var current: Track? { visible ? tracks[index] : nil }
    var title: String { current?.title ?? "" }
    var hasPrevious: Bool { index > 0 }
    var hasNext: Bool { index + 1 < tracks.count }
    var streaming: Bool { stream?.buffered == true && !loading }
    var isSpeech: Bool { visible && tracks[index].url == nil }

    init() {
        if !(0.75...2).contains(rate) { rate = 1 }
    }

    func play(articles: [Article], start: Int, reader: ReaderSession) {
        let list = articles.map {
            let article = reader.library.corrected($0)
            return Track(title: reader.titles[$0.id]?.title(for: article, access: reader.access) ?? article.title,
                         path: "ai/tts/\($0.id)")
        }
        play(list, from: articles.firstIndex { $0.id == start } ?? 0, reader: reader)
    }

    func play(digest: String, reader: ReaderSession) {
        play([Track(title: "\(digest) 每日总结", path: "ai/tts/daily-summary/" + digest)], from: 0, reader: reader)
    }

    func play(_ queue: [Track], from start: Int, reader: ReaderSession) {
        guard queue.indices.contains(start), !reader.api.closed else { return }
        let track = queue[start]
        if let url = track.url {
            guard url.isWebLink, url.scheme == "https" else { return }
        } else {
            guard reader.canUseAccount, reader.access?.viewTts == true, track.path.hasPrefix("ai/tts/") else { return }
        }
        stop()
        self.reader = reader
        tracks = queue
        index = start
        loading = true
        wantsPlayback = true
        controls.install(self)
        task = Task {
            do {
                if let url = track.url {
                    podcast = AVPlayer(url: url)
                } else {
                    await releasing?.value
                    try Task.checkCancellation()
                    let audio = try await generate(track, reader: reader)
                    try Task.checkCancellation()
                    guard reader.canUseAccount, reader.access?.viewTts == true else { throw CancellationError() }
                    let voice: AVAudioPlayer
                    do {
                        voice = try AVAudioPlayer(data: audio, fileTypeHint: AVFileType.mp3.rawValue)
                    } catch {
                        throw ReaderError.message("无法解码朗读音频，请检查站点的 MP3 输出。")
                    }
                    voice.enableRate = true
                    guard voice.prepareToPlay() else { throw ReaderError.message("无法解码朗读音频。") }
                    endStream()
                    duration = voice.duration
                    voice.currentTime = min(duration, elapsed)
                    speech = voice
                }
                loading = false
                try applyPlayback()
                startClock()
            } catch {
                if !Task.isCancelled { fail(error) }
            }
        }
    }

    private func startClock() {
        guard clock == nil else { return }
        clock = Task { [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .milliseconds(400)) } catch { return }
                guard let self else { return }
                do { try tick() } catch { fail(error); return }
            }
        }
    }

    private func tick() throws {
        guard !loading else { return }
        if let stream {
            try stream.fill()
            elapsed = max(elapsed, stream.position)
        } else if let speech {
            if playing && !speech.isPlaying && !interrupted { finish(); return }
            elapsed = speech.currentTime
        } else if let podcast {
            if podcast.currentItem?.status == .failed { throw ReaderError.message("无法播放该播客。") }
            if let seconds = podcast.currentItem?.duration.seconds, seconds.isFinite, seconds != duration {
                duration = seconds
                controls.update()
            }
            let time = podcast.currentTime().seconds
            if time.isFinite { elapsed = time }
            if playing && duration > 0 && elapsed >= duration - 0.1 { finish() }
        }
    }

    private func requestJob(_ track: Track, reader: ReaderSession, key: String) async throws -> Job {
        // A previous listener may still occupy the account's synthesis slot.
        // Reuse this playback's listener so stopping cancels even a late POST.
        let deadline = ContinuousClock.now + .seconds(720)
        while true {
            try Task.checkCancellation()
            guard listener == key, reader.canUseAccount, reader.access?.viewTts == true else {
                throw CancellationError()
            }
            do {
                let job: Job = try await reader.api.call(track.path, method: "POST", listener: key)
                try Task.checkCancellation()
                waitingForService = false
                return job
            } catch ReaderError.response(429, "TTS_BUSY", let retryAfter) {
                try Task.checkCancellation()
                let delay = max(3, retryAfter ?? 3)
                guard delay <= 720, ContinuousClock.now + .seconds(delay) < deadline else {
                    throw ReaderError.message("语音服务持续繁忙，请稍后重新朗读。")
                }
                waitingForService = true
                try await Task.sleep(for: .seconds(delay))
            }
        }
    }

    private func generate(_ track: Track, reader: ReaderSession) async throws -> Data {
        guard reader.canUseAccount, reader.access?.viewTts == true else { throw CancellationError() }
        let key = UUID().compact
        listener = key
        var job = try await requestJob(track, reader: reader, key: key)
        let id = job.id
        guard id.count == 32, id.allSatisfy(\.isHexDigit) else { throw ReaderError.message("语音任务编号无效。") }
        if job.status == "queued" || job.status == "generating" {
            do {
                let decoder = try SpeechStream()
                stream = decoder
                try await reader.api.streamSpeech(id) { [weak self] block in
                    guard let self, self.stream === decoder, !Task.isCancelled, reader.canUseAccount,
                          reader.access?.viewTts == true else { throw CancellationError() }
                    try decoder.append(block)
                    if self.loading && decoder.readyToStart {
                        self.loading = false
                        try self.applyPlayback()
                        self.startClock()
                    }
                }
                // A truncated chunked response may look like EOF. Check final status and
                // access again before making the buffered file seekable.
                job = try await reader.api.get("ai/tts/jobs/" + id)
                if job.status == "ready" && decoder.buffered { return decoder.data }
            } catch {
                try Task.checkCancellation()
                if error is CancellationError { throw error }
                if case ReaderError.response(let status, _, _) = error, [401, 403, 410, 429].contains(status) {
                    throw error
                }
                if case SpeechStream.StreamError.tooLarge = error { throw ReaderError.message("朗读文件过大。") }
            }
            endStream()
            loading = true
            playing = false
            controls.update()
        }
        let deadline = ContinuousClock.now + .seconds(720)
        while ContinuousClock.now < deadline {
            if job.status == "ready" { return try await reader.api.bytes("ai/tts/audio/" + id) }
            if job.status == "failed" { throw ReaderError.message(job.error ?? "语音生成失败。") }
            try await Task.sleep(for: .seconds(2))
            job = try await reader.api.get("ai/tts/jobs/" + id)
        }
        throw ReaderError.message("语音生成超时，请稍后重试。")
    }

    private func endStream() {
        if let stream {
            elapsed = max(elapsed, stream.position)
            stream.close()
            self.stream = nil
        }
    }

    private func applyPlayback() throws {
        guard visible && !loading else { return }
        if wantsPlayback && !interrupted {
            let session = AVAudioSession.sharedInstance()
            try session.setCategory(.playback, mode: .spokenAudio)
            try session.setActive(true)
            try stream?.start(rate: rate)
            if let speech {
                speech.rate = Float(rate)
                guard speech.play() else { throw ReaderError.message("无法开始播放，请稍后重试。") }
            }
            podcast?.playImmediately(atRate: Float(rate))
            playing = true
        } else {
            stream?.pause()
            speech?.pause()
            podcast?.pause()
            playing = false
        }
        controls.update()
    }

    func handle(_ action: PlaybackControls.Action) {
        guard visible else { return }
        switch action {
        case .play: wantsPlayback = true
        case .pause, .disconnected: wantsPlayback = false
        case .toggle: wantsPlayback.toggle()
        case .next: move(1); return
        case .previous: move(-1); return
        case .stop: stop(); return
        case .seek(let time): seek(time); return
        case .skip(let delta): seek(elapsed + delta); return
        case .interrupted: interrupted = true
        case .interruptionEnded(let resume):
            guard interrupted else { return }
            interrupted = false
            wantsPlayback = wantsPlayback && resume
        }
        do { try applyPlayback() } catch { fail(error) }
    }

    func toggle() { handle(.toggle) }

    func seek(_ seconds: Double) {
        guard seconds.isFinite, duration > 0 else { return }
        elapsed = min(duration, max(0, seconds))
        speech?.currentTime = elapsed
        podcast?.seek(to: CMTime(seconds: elapsed, preferredTimescale: 600))
        controls.update()
    }

    func changeRate(_ value: Double) {
        guard (0.75...2).contains(value) else { return }
        rate = value
        UserDefaults.standard.set(value, forKey: "audioRate")
        stream?.changeRate(value)
        if playing { speech?.rate = Float(value); podcast?.rate = Float(value) }
        controls.update()
    }

    func move(_ offset: Int) {
        guard let reader else { return }
        play(tracks, from: index + offset, reader: reader)
    }

    func removeArticle(_ id: Int) {
        guard let target = tracks.firstIndex(where: { $0.path == "ai/tts/\(id)" }) else { return }
        if target == index { stop(); return }
        tracks.remove(at: target)
        if target < index { index -= 1 }
        controls.update()
    }

    private func finish() {
        if hasNext && UserDefaults.standard.bool(forKey: "continuousPlay") { move(1) }
        else { stop() }
    }

    private func fail(_ error: Error) {
        if !(error is CancellationError) { reader?.alert = error.localizedDescription }
        stop()
    }

    func stop() {
        task?.cancel()
        task = nil
        clock?.cancel()
        clock = nil
        if let listener, let api = reader?.api {
            releasing = Task { _ = try? await api.bytes("ai/tts/listeners/" + listener, method: "DELETE") }
        }
        listener = nil
        controls.remove()
        endStream()
        speech?.stop()
        speech = nil
        podcast?.pause()
        podcast = nil
        if visible { try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation) }
        reader = nil
        tracks.removeAll()
        waitingForService = false
        wantsPlayback = false
        interrupted = false
        playing = false
        loading = false
        index = 0
        elapsed = 0
        duration = 0
    }
}

struct MiniPlayer: View {
    @Environment(ReaderSession.self) private var reader
    @State private var expanded = false

    var body: some View {
        let player = reader.player
        HStack(spacing: 0) {
            Button { expanded = true } label: {
                HStack {
                    Image(systemName: "waveform").accessibilityHidden(true)
                    Text(player.waitingForService ? player.loadingTitle : player.title)
                        .font(.subheadline.weight(.medium)).lineLimit(1)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .accessibilityHint("打开播放设置")
            .accessibilityIdentifier("now-playing")
            if player.loading {
                ProgressView().frame(width: 44, height: 44).accessibilityLabel(player.loadingTitle)
            } else {
                control(player.playing ? "暂停" : "播放", player.playing ? "pause.fill" : "play.fill", player.toggle)
            }
            control("关闭", "xmark", player.stop)
        }
        .padding(.leading, 16).padding(.trailing, 6).buttonStyle(.plain)
        .sheet(isPresented: $expanded) {
            NavigationStack {
                AudioSettings()
                    .toolbar {
                        ToolbarItem(placement: .confirmationAction) { Button("完成") { expanded = false } }
                    }
            }.presentationDetents([.medium, .large])
        }
    }

    private func control(_ title: String, _ icon: String, _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: icon).frame(width: 44, height: 44).contentShape(Rectangle())
        }
        .accessibilityLabel(title)
    }
}

struct AudioSettings: View {
    @Environment(ReaderSession.self) private var reader
    @AppStorage("continuousPlay") private var continuous = false

    private func time(_ seconds: Double) -> String {
        let value = Duration.seconds(max(0, seconds.rounded(.down)))
        return value.formatted(.time(pattern: reader.player.duration >= 3600 ? .hourMinuteSecond : .minuteSecond))
    }

    var body: some View {
        let player = reader.player
        Form {
            if player.visible {
                Section {
                    Text(player.title).font(.headline)
                    if player.loading { ProgressView(player.loadingTitle) }
                    else if player.duration > 0 {
                        VStack(spacing: 4) {
                            Slider(value: Binding(get: { min(max(0, player.elapsed), player.duration) }, set: player.seek),
                                   in: 0...player.duration)
                                .accessibilityLabel("播放进度")
                                .accessibilityValue("\(time(player.elapsed))，共 \(time(player.duration))")
                            HStack {
                                Text(time(player.elapsed))
                                Spacer()
                                Text(time(player.duration))
                            }
                            .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                            .accessibilityHidden(true)
                        }
                    } else if player.streaming {
                        LabeledContent("正在生成朗读", value: time(player.elapsed)).monospacedDigit()
                    }
                    HStack {
                        Button("上一篇", systemImage: "backward.end.fill") { player.move(-1) }.disabled(!player.hasPrevious)
                        Spacer()
                        Button(player.playing ? "暂停" : "播放", systemImage: player.playing ? "pause.fill" : "play.fill",
                               action: player.toggle).disabled(player.loading)
                        Spacer()
                        Button("下一篇", systemImage: "forward.end.fill") { player.move(1) }.disabled(!player.hasNext)
                    }.labelStyle(.iconOnly).buttonStyle(.borderless).font(.title2)
                    Button("停止播放", action: player.stop)
                }
            }
            Section {
                Picker("播放速度", selection: Binding(get: { player.rate }, set: player.changeRate)) {
                    ForEach([0.75, 1, 1.25, 1.5, 1.75, 2], id: \.self) { rate in
                        Text("\(rate.formatted())×").tag(rate)
                    }
                }
                Toggle("连续播放", isOn: $continuous)
            }
        }.navigationTitle("播放设置")
    }
}
