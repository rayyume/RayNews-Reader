import SwiftUI

/// RayNews publishes one RSS item per episode. Keep feed requests anonymous even when signed in.
final class PodcastFeed: NSObject, XMLParserDelegate {
    private var tracks: [AudioPlayer.Track] = []
    private var links = Set<URL>()
    private var fields: [String: String]?
    private var field: String?
    private var url: URL?
    private let formatter: DateFormatter = {
        let value = DateFormatter()
        value.locale = Locale(identifier: "en_US_POSIX")
        value.dateFormat = "EEE, dd MMM yyyy HH:mm:ss zzz"
        return value
    }()

    static func read(_ data: Data) throws -> [AudioPlayer.Track] {
        let visitor = PodcastFeed()
        let parser = XMLParser(data: data)
        parser.shouldResolveExternalEntities = false
        parser.delegate = visitor
        guard parser.parse() else { throw ReaderError.message("播客订阅源格式异常。") }
        return visitor.tracks
    }

    func parser(_ parser: XMLParser, didStartElement elementName: String, namespaceURI: String?,
                qualifiedName qName: String?, attributes attributeDict: [String: String]) {
        switch elementName {
        case "item":
            fields = [:]
            url = nil
        case "title", "pubDate", "itunes:duration":
            if fields != nil { field = elementName }
        case "enclosure":
            if fields != nil, let raw = attributeDict["url"], let address = URL(string: raw),
               address.isWebLink, address.scheme?.lowercased() == "https",
               attributeDict["type"]?.lowercased().hasPrefix("audio/") != false {
                url = address
            }
        default: break
        }
    }

    func parser(_ parser: XMLParser, foundCharacters string: String) {
        if let field { fields?[field, default: ""] += string }
    }

    func parser(_ parser: XMLParser, foundCDATA CDATABlock: Data) {
        self.parser(parser, foundCharacters: String(decoding: CDATABlock, as: UTF8.self))
    }

    func parser(_ parser: XMLParser, didEndElement elementName: String, namespaceURI: String?, qualifiedName qName: String?) {
        if elementName == field { field = nil }
        guard elementName == "item", let values = fields else { return }
        fields = nil
        guard let url, let title = values["title"]?.trimmingCharacters(in: .whitespacesAndNewlines),
              !title.isEmpty, links.insert(url).inserted else { return }
        let date = values["pubDate"].flatMap(formatter.date)
        let length = values["itunes:duration"].flatMap(Int.init).flatMap { (1...604800).contains($0) ? $0 : nil }
        tracks.append(.init(title: title, path: url.absoluteString, url: url, publishedAt: date, length: length))
    }
}

struct PodcastView: View {
    @Environment(ReaderSession.self) private var reader
    @State private var tracks: [AudioPlayer.Track] = []
    @State private var failure: String?
    @State private var loading = true

    var body: some View {
        let player = reader.player
        List {
            ForEach(Array(tracks.enumerated()), id: \.element.id) { index, track in
                let selected = player.current?.id == track.id
                let playing = selected && player.playing
                Button {
                    if selected { player.toggle() }
                    else { player.play(tracks, from: index, reader: reader) }
                } label: {
                    HStack(spacing: 14) {
                        Image(systemName: playing ? "pause.circle.fill" : "play.circle")
                            .font(.title).foregroundStyle(.tint).accessibilityHidden(true)
                        VStack(alignment: .leading, spacing: 5) {
                            Text(track.title).font(.headline).multilineTextAlignment(.leading)
                            HStack {
                                if let date = track.publishedAt { Text(date, style: .date) }
                                if let length = track.length {
                                    Text(Duration.seconds(length).formatted(.time(pattern: length >= 3600 ? .hourMinuteSecond : .minuteSecond)))
                                        .monospacedDigit()
                                }
                            }.font(.subheadline).foregroundStyle(.secondary)
                        }
                    }.padding(.vertical, 6)
                }
                .buttonStyle(.plain)
                .accessibilityValue(playing ? "正在播放" : selected ? "已暂停" : "")
                .accessibilityHint(playing ? "暂停本期" : "播放本期")
            }
        }
        .listStyle(.plain)
        .overlay {
            if loading && tracks.isEmpty { ProgressView() }
            else if let failure, tracks.isEmpty { RetryView(message: failure, retry: load) }
            else if tracks.isEmpty { ContentUnavailableView("暂无已发布的播客", systemImage: "headphones") }
        }
        .navigationTitle("播客").task { await load() }.refreshable { await load() }
    }

    private func load() async {
        loading = true
        defer { loading = false }
        do {
            let data = try await reader.api.bytes("podcast/feed.xml")
            tracks = try PodcastFeed.read(data)
            failure = nil
        } catch ReaderError.response(404, _, _) {
            tracks = []
            failure = "本站尚未发布播客。"
        } catch {
            if !Task.isCancelled {
                failure = error.localizedDescription
                if !tracks.isEmpty { reader.alert = failure }
            }
        }
    }
}
