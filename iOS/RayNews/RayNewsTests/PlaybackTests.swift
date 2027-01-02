import AVFAudio
import MediaPlayer
import XCTest
@testable import RayNews

@MainActor
final class PlaybackTests: XCTestCase {
    override func setUpWithError() throws {
        try XCTSkipUnless(ProcessInfo.processInfo.environment["RAYNEWS_LOCAL_FIXTURES"] == "1")
    }

    private func fixture(_ name: String, port: Int = 18443) async throws -> ReaderSession {
        let site = try Site("https://localhost:\(port)")
        let api = RayAPI(site: site)
        defer { api.close() }
        let proof = try BindingRecord(site: site, login: name)
        let session: LoginResult = try await api.call("auth/ios/bind", method: "POST", json: [
            "login": name, "password": "local-test-password",
            "installation_secret": proof.installation, "operation_id": proof.operation
        ])
        let reader = ReaderSession(site: site, login: session)
        await reader.refresh()
        XCTAssertTrue(reader.canUseAccount)
        return reader
    }

    private func waitFor(_ reader: ReaderSession, until ready: () -> Bool,
                         file: StaticString = #filePath, line: UInt = #line) async throws {
        for _ in 0..<160 {
            if ready() { return }
            if reader.alert != nil { break }
            try await Task.sleep(for: .milliseconds(100))
        }
        XCTFail(reader.alert ?? "Playback did not reach the expected state", file: file, line: line)
        throw CancellationError()
    }

    func testBusyJobResumesAndPlaysThroughHandoff() async throws {
        let reader = try await fixture("narrator")
        defer { reader.close() }
        let article = try await reader.article(73)
        let player = reader.player
        player.play(articles: [article], start: article.id, reader: reader)
        try await waitFor(reader) { player.waitingForService }
        try await waitFor(reader) { player.streaming && player.playing && player.elapsed > 0 }
        XCTAssertFalse(player.waitingForService)
        let streamed = player.elapsed
        try await waitFor(reader) { player.duration > 10 && player.playing && player.elapsed > streamed + 1 }
        player.stop()
        player.play(articles: [article], start: article.id, reader: reader)
        try await waitFor(reader) { player.duration > 10 && player.elapsed > 0 && player.playing }
    }

    func testCancelBusySpeechAndReportDisabledService() async throws {
        let reader = try await fixture("narrator", port: 18444)
        defer { reader.close() }
        let player = reader.player
        let waiting = try await reader.article(73)
        player.play(articles: [waiting], start: waiting.id, reader: reader)
        try await waitFor(reader) { player.waitingForService }
        player.stop()
        XCTAssertFalse(player.waitingForService)
        try await Task.sleep(for: .milliseconds(3400))
        XCTAssertFalse(player.visible)
        XCTAssertNil(reader.alert)
        let disabled = try await reader.article(72)
        player.play(articles: [disabled], start: disabled.id, reader: reader)
        try await waitFor(reader) { reader.alert != nil }
        XCTAssertTrue(reader.alert?.contains("语音朗读") == true)
        XCTAssertFalse(player.visible)
    }

    func testStreamRemoteControlsAndAccessWithdrawal() async throws {
        let reader = try await fixture("narrator")
        let admin = try await fixture("manager")
        defer { reader.close(); admin.close() }
        let id = try XCTUnwrap(reader.user?.id)
        let access = "auth/users/\(id)/ai-permissions"
        _ = try await admin.api.bytes(access, method: "PUT", json: ["tts": true])
        try await reader.updatePreferences(["view_tts": true])
        XCTAssertEqual(reader.access?.viewTts, true)
        do {
            _ = try await reader.api.bytes("admin/server-stats")
            XCTFail("Ordinary reader was able to open server statistics")
        } catch ReaderError.response(let code, _, _) { XCTAssertEqual(code, 403) }
        let a = try await reader.article(75)
        let b = try await reader.article(74)
        let player = reader.player
        let oldRate = player.rate
        defer { player.changeRate(oldRate) }
        player.play(articles: [a, b], start: a.id, reader: reader)
        try await waitFor(reader) { player.streaming && player.playing && player.elapsed > 0 }
        let center = MPNowPlayingInfoCenter.default()
        XCTAssertEqual(center.nowPlayingInfo?[MPMediaItemPropertyTitle] as? String, a.title)
        XCTAssertTrue(MPRemoteCommandCenter.shared().nextTrackCommand.isEnabled)
        player.handle(.interrupted)
        XCTAssertFalse(player.playing)
        player.handle(.interruptionEnded(true))
        XCTAssertTrue(player.playing)
        player.changeRate(1.25)
        player.handle(.disconnected)
        XCTAssertFalse(player.playing)
        try await waitFor(reader) { player.duration > 10 }
        XCTAssertFalse(player.playing, "Receiving the rest of the audio must not undo a pause")
        player.handle(.seek(3.5))
        XCTAssertEqual(player.elapsed, 3.5, accuracy: 0.1)
        player.handle(.play)
        player.handle(.interrupted)
        player.handle(.pause)
        player.handle(.interruptionEnded(true))
        XCTAssertFalse(player.playing)
        player.handle(.play)
        player.handle(.interrupted)
        player.handle(.interruptionEnded(false))
        XCTAssertFalse(player.playing)
        player.handle(.next)
        XCTAssertEqual(player.title, b.title)
        try await waitFor(reader) { player.playing }
        // Withdraw permission from a different, authorized account mid-stream.
        _ = try await admin.api.bytes(access, method: "PUT", json: ["tts": false])
        await reader.loadPreferences()
        XCTAssertEqual(reader.access?.viewTts, false)
        XCTAssertFalse(player.visible)
        XCTAssertFalse(player.playing)
        XCTAssertNil(center.nowPlayingInfo)
        try await Task.sleep(for: .milliseconds(450))
        XCTAssertFalse(player.visible)
        player.play(articles: [a], start: a.id, reader: reader)
        XCTAssertFalse(player.visible)
    }

    func testPodcastFeedAndAnonymousMediaPlayback() async throws {
        let reader = try await fixture("manager")
        defer { reader.close() }
        let data = try await reader.api.bytes("podcast/feed.xml")
        let episodes = try PodcastFeed.read(data)
        XCTAssertEqual(episodes.map(\.title), ["第 2 期 · 科技 & 阅读", "第 1 期 · 科技 & 阅读"])
        XCTAssertEqual(episodes.first?.length, 20)
        XCTAssertNotNil(episodes.first?.publishedAt)
        let player = reader.player
        player.play(episodes, from: 0, reader: reader)
        try await waitFor(reader) { player.playing && player.duration > 16 && player.elapsed > 0 }
        XCTAssertFalse(player.isSpeech)
        XCTAssertTrue(player.hasNext)
        player.handle(.pause)
        player.seek(5)
        player.handle(.play)
        try await waitFor(reader) { player.playing && player.elapsed > 5.1 }
        player.handle(.next)
        try await waitFor(reader) { player.playing && player.elapsed > 0 }
        XCTAssertEqual(player.title, episodes[1].title)
        XCTAssertTrue(player.hasPrevious)
        XCTAssertFalse(player.hasNext)
        reader.close()
        XCTAssertFalse(player.visible)
        XCTAssertNil(MPNowPlayingInfoCenter.default().nowPlayingInfo)
    }

    func testUnavailableStreamFallsBackToFullFile() async throws {
        let reader = try await fixture("narrator", port: 18444)
        defer { reader.close() }
        let day = try XCTUnwrap(reader.digest?.date)
        let player = reader.player
        player.play(digest: day, reader: reader)
        try await waitFor(reader) { player.playing && player.duration > 10 }
        XCTAssertFalse(player.streaming)
        player.handle(.skip(15))
        XCTAssertEqual(player.elapsed, player.duration, accuracy: 0.05)
        player.stop()
        XCTAssertFalse(player.visible)
        XCTAssertFalse(player.playing)
    }
}
