import SwiftUI

extension Site {
    /// RayNews publishes /#/article/YY-MM-DD-ID, sometimes without the origin.
    func articleID(for link: URL) -> Int? {
        guard link.isWebLink, link.scheme?.lowercased() == url.scheme?.lowercased(),
              link.host?.lowercased() == url.host?.lowercased(), (link.port ?? 443) == (url.port ?? 443),
              link.path.isEmpty || link.path == "/" || link.path == url.path,
              let fragment = link.fragment,
              let match = fragment.wholeMatch(of: #/\/article\/(?:[0-9]{2}-[0-9]{2}-[0-9]{2}-)?([0-9]+)/#),
              let id = Int(match.1), id > 0 else { return nil }
        return id
    }
}

struct SummaryBlock {
    enum Kind: Equatable {
        case heading, paragraph, number(Int), bullet, quote, divider
    }
    let kind: Kind
    let text: AttributedString
    let sources: AttributedString?

    // Keep the server's section structure. Older digests also use bullets or
    // restart numbering after blank lines, so count within each heading like the PWA.
    static func parse(_ raw: String, site: Site, digest: Bool) -> [Self] {
        var index = 0
        var result: [Self] = []
        for line in raw.split(whereSeparator: \.isNewline) {
            let value = line.trimmingCharacters(in: .whitespaces)
            guard !value.isEmpty else { continue }
            let kind: Kind
            let content: String
            if let match = value.wholeMatch(of: #/#{1,6}\s*(.+?)(?:\s+#+)?/#) {
                kind = .heading
                content = String(match.1)
            } else if digest, value.hasPrefix("**"), value.hasSuffix("**"), value.count > 4,
                      !value.dropFirst(2).dropLast(2).contains("**") {
                kind = .heading
                content = value
            } else if ["---", "***", "___"].contains(value) {
                kind = .divider
                content = ""
            } else if let match = value.wholeMatch(of: #/(?:([-*+•])\s+|([0-9]+)[.)、]\s+)(.+)/#) {
                index += 1
                kind = digest ? .number(index) : (match.2.flatMap { Int($0) }.map(Kind.number) ?? .bullet)
                content = String(match.3)
            } else if value.hasPrefix(">") {
                kind = .quote
                content = String(value.dropFirst()).trimmingCharacters(in: .whitespaces)
            } else {
                kind = .paragraph
                content = value
            }
            if kind == .heading { index = 0 }
            let source = content.range(of: "　来源：")
            let body = source.map { String(content[..<$0.lowerBound]) } ?? content
            let sources = source.map { plainMarkdown(String(content[$0.upperBound...]), base: site.url) }
            result.append(Self(kind: kind, text: plainMarkdown(body, base: site.url), sources: sources))
        }
        return result
    }
}

struct SummaryText: View {
    let raw: String
    var digest = false
    @Environment(ReaderSession.self) private var reader

    var body: some View {
        let blocks = SummaryBlock.parse(raw, site: reader.site, digest: digest)
        VStack(alignment: .leading, spacing: digest ? 15 : 9) {
            ForEach(blocks.indices, id: \.self) { index in
                let block = blocks[index]
                switch block.kind {
                case .heading:
                    HStack(spacing: 9) {
                        Capsule().fill(AIStyle.spectrum).frame(width: 4, height: 19)
                        Text(block.text).font(.title3.bold())
                    }
                    .padding(.top, index == 0 ? 0 : 9)
                    .accessibilityAddTraits(.isHeader)
                case .divider:
                    Divider()
                default:
                    HStack(alignment: .firstTextBaseline, spacing: 9) {
                        switch block.kind {
                        case .number(let n):
                            Text(String(n)).font(.subheadline.bold().monospacedDigit())
                                .foregroundStyle(.indigo).frame(minWidth: 23, minHeight: 23)
                                .background(AIStyle.spectrum.opacity(0.13), in: Circle())
                        case .bullet:
                            Image(systemName: "circle.fill").font(.system(size: 7))
                                .foregroundStyle(AIStyle.spectrum).accessibilityHidden(true)
                        case .quote:
                            Image(systemName: "quote.opening").foregroundStyle(AIStyle.spectrum)
                        default: EmptyView()
                        }
                        VStack(alignment: .leading, spacing: 7) {
                            Text(block.text).font(.callout).lineSpacing(6)
                            if let sources = block.sources {
                                HStack(alignment: .firstTextBaseline, spacing: 5) {
                                    Image(systemName: "link").accessibilityLabel("来源")
                                    Text(sources).lineSpacing(4)
                                }
                                .font(.footnote.weight(.medium)).foregroundStyle(.secondary)
                            }
                        }
                    }
                }
            }
        }
        .textSelection(.enabled)
    }
}

/// Scope link interception to the summary, never the reader's “打开原文” action.
struct SummaryLinks: ViewModifier {
    @Environment(ReaderSession.self) private var reader
    @State private var articleID: Int?

    func body(content: Content) -> some View {
        content
            .environment(\.openURL, OpenURLAction { url in
                guard let id = reader.site.articleID(for: url) else {
                    return url.isWebLink ? .systemAction : .discarded
                }
                articleID = id
                return .handled
            })
            .navigationDestination(item: $articleID) { id in
                LinkedArticle(id: id)
            }
    }
}

private struct LinkedArticle: View {
    let id: Int
    @Environment(ReaderSession.self) private var reader
    @State private var article: Article?
    @State private var failure: String?

    var body: some View {
        Group {
            if let article {
                ArticleReader(initial: article, articles: [article], prefetched: true)
            } else if let failure {
                RetryView(message: failure) { await load() }
            } else {
                ProgressView("正在载入文章…")
            }
        }
        .task(id: id) { if article == nil { await load() } }
    }

    private func load() async {
        failure = nil
        do { article = try await reader.article(id) }
        catch { if !Task.isCancelled { failure = error.localizedDescription } }
    }
}
