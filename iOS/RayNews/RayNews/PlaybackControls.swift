import AVFAudio
import MediaPlayer

/// Keep all system integrations scoped to the current queue, even if an old
/// remote event takes a run-loop turn to reach the main actor.
@MainActor final class PlaybackControls {
    enum Action: Sendable {
        case play, pause, toggle, next, previous, stop
        case seek(TimeInterval), skip(TimeInterval)
        case interrupted, interruptionEnded(Bool), disconnected
    }

    private var commands: [(MPRemoteCommand, Any)] = []
    private var observers: [NSObjectProtocol] = []
    private weak var player: AudioPlayer?
    private var generation = 0
    private let center = MPRemoteCommandCenter.shared()

    func install(_ player: AudioPlayer) {
        guard self.player == nil else { return }
        self.player = player
        let version = generation
        let deliver: @Sendable (Action) -> Void = { [weak self] action in
            Task { @MainActor [weak self] in
                guard let self, self.generation == version else { return }
                self.player?.handle(action)
            }
        }
        func register(_ command: MPRemoteCommand, action: @escaping @Sendable (MPRemoteCommandEvent) -> Action?) {
            let token = command.addTarget { @Sendable event in
                guard let requested = action(event) else { return .commandFailed }
                deliver(requested)
                return .success
            }
            command.isEnabled = true
            commands.append((command, token))
        }
        register(center.playCommand) { _ in .play }
        register(center.pauseCommand) { _ in .pause }
        register(center.togglePlayPauseCommand) { _ in .toggle }
        register(center.stopCommand) { _ in .stop }
        register(center.nextTrackCommand) { _ in .next }
        register(center.previousTrackCommand) { _ in .previous }
        register(center.changePlaybackPositionCommand) { event in
            (event as? MPChangePlaybackPositionCommandEvent).map { .seek($0.positionTime) }
        }
        center.skipBackwardCommand.preferredIntervals = [15]
        center.skipForwardCommand.preferredIntervals = [15]
        register(center.skipForwardCommand) { event in
            (event as? MPSkipIntervalCommandEvent).map { .skip($0.interval) }
        }
        register(center.skipBackwardCommand) { event in
            (event as? MPSkipIntervalCommandEvent).map { .skip(-$0.interval) }
        }

        let events = NotificationCenter.default
        let session = AVAudioSession.sharedInstance()
        observers.append(events.addObserver(forName: AVAudioSession.interruptionNotification,
                                            object: session, queue: nil) { notification in
            guard let raw = notification.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                  let type = AVAudioSession.InterruptionType(rawValue: raw) else { return }
            if type == .began {
                deliver(.interrupted)
            } else if type == .ended {
                let flags = notification.userInfo?[AVAudioSessionInterruptionOptionKey] as? UInt ?? 0
                deliver(.interruptionEnded(AVAudioSession.InterruptionOptions(rawValue: flags).contains(.shouldResume)))
            }
        })
        observers.append(events.addObserver(forName: AVAudioSession.routeChangeNotification,
                                            object: session, queue: nil) { notification in
            guard let reason = notification.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt,
                  AVAudioSession.RouteChangeReason(rawValue: reason) == .oldDeviceUnavailable else { return }
            deliver(.disconnected)
        })
        observers.append(events.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification,
                                            object: session, queue: nil) { _ in deliver(.stop) })
    }

    func update() {
        guard let player else { return }
        center.nextTrackCommand.isEnabled = player.hasNext
        center.previousTrackCommand.isEnabled = player.hasPrevious
        center.playCommand.isEnabled = !player.playing
        center.pauseCommand.isEnabled = player.playing
        let seekable = player.duration > 0
        center.changePlaybackPositionCommand.isEnabled = seekable
        center.skipForwardCommand.isEnabled = seekable
        center.skipBackwardCommand.isEnabled = seekable
        var info: [String: Any] = [
            MPMediaItemPropertyTitle: player.title, MPMediaItemPropertyArtist: "RayNews",
            MPNowPlayingInfoPropertyElapsedPlaybackTime: player.elapsed,
            MPNowPlayingInfoPropertyPlaybackRate: player.playing ? player.rate : 0,
            MPNowPlayingInfoPropertyDefaultPlaybackRate: player.rate,
            MPNowPlayingInfoPropertyPlaybackQueueIndex: player.index,
            MPNowPlayingInfoPropertyPlaybackQueueCount: player.tracks.count
        ]
        if seekable { info[MPMediaItemPropertyPlaybackDuration] = player.duration }
        MPNowPlayingInfoCenter.default().nowPlayingInfo = info
    }

    func remove() {
        guard !commands.isEmpty else { return }
        generation += 1
        for (command, token) in commands {
            command.removeTarget(token)
            command.isEnabled = false
        }
        commands.removeAll()
        observers.forEach { NotificationCenter.default.removeObserver($0) }
        observers.removeAll()
        player = nil
        MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
    }
}
