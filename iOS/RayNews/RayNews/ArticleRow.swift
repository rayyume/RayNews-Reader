import SwiftUI

struct SourceBadge: View {
    let article: Article
    @Environment(\.colorScheme) private var scheme
    @Environment(\.colorSchemeContrast) private var contrast

    // Match the website's 32-bit hash over JavaScript UTF-16 code units.
    nonisolated static func rgb(for name: String) -> Int {
        let palette = [0xf59e0b, 0x22c55e, 0x3b82f6, 0xa855f7, 0xec4899,
                       0xf97316, 0x14b8a6, 0x26a5e4, 0xef4444, 0x06b6d4,
                       0xd946ef, 0x84cc16, 0xeab308, 0x0ea5e9, 0x8b5cf6]
        let hash = name.utf16.reduce(UInt32(0)) { $0 &* 31 &+ UInt32($1) }
        return palette[Int(hash) % palette.count]
    }

    var body: some View {
        let rgb = Self.rgb(for: article.displaySourceKey ?? article.label)
        let color = Color(red: Double(rgb >> 16) / 255, green: Double(rgb >> 8 & 255) / 255,
                          blue: Double(rgb & 255) / 255)
        if !article.label.isEmpty {
            Text(article.label)
                .lineLimit(1)
                .font(.caption.weight(.semibold))
                .foregroundStyle(color.mix(with: scheme == .light ? .black : .white,
                                           by: contrast == .increased ? 0.6 : (scheme == .light ? 0.32 : 0.23)))
                .padding(.horizontal, 8).padding(.vertical, 3)
                .background(color.opacity(scheme == .light ? 0.12 : 0.18), in: Capsule())
        }
    }
}

// The feed also accepts a horizontal drag to change categories. A full-width
// Button's default release-inside behavior can open an article after that drag.
private struct ArticleTapStyle: PrimitiveButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .onTapGesture { configuration.trigger() }
            .accessibilityElement(children: .combine)
            .accessibilityAddTraits(.isButton)
            .accessibilityAction { configuration.trigger() }
    }
}

struct ArticleButton: View {
    let article: Article
    let action: () -> Void
    @Environment(ReaderSession.self) private var reader
    @Environment(\.dynamicTypeSize) private var typeSize
    @AppStorage("dimRead") private var dimRead = true
    @State private var thumbnail: UIImage?
    @State private var failed = false
    @State private var attempt = 0

    var body: some View {
        let article = reader.library.corrected(self.article)
        let ai = reader.titles[article.id]
        let read = reader.library.history.read.contains(article.id)
        let url = reader.site.imageURL(article.thumb)
        let showCover = url != nil && !failed && !typeSize.isAccessibilitySize
        let coverHeight: CGFloat = 72
        let hasAI = (reader.access?.viewSummary == true && ai?.hasSummary == true)
            || (reader.access?.viewTranslation == true && ai?.hasTranslation == true)
        Button(action: action) {
            HStack(alignment: .top, spacing: 13) {
                if showCover {
                    ZStack {
                        Color(uiColor: .secondarySystemBackground)
                        if let thumbnail { Image(uiImage: thumbnail).resizable().scaledToFill() }
                    }
                    .frame(width: 102, height: coverHeight)
                    .clipShape(.rect(cornerRadius: 10))
                    .accessibilityHidden(true)
                }
                VStack(alignment: .leading, spacing: 0) {
                    Text(ai?.title(for: article, access: reader.access) ?? article.title)
                        .font(.body.weight(.semibold))
                        .foregroundStyle(read && dimRead ? Color.secondary : Color.primary)
                        .multilineTextAlignment(.leading)
                        .lineLimit(typeSize.isAccessibilitySize ? nil : 4)
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 7)
                    HStack(alignment: .bottom, spacing: 6) {
                        ViewThatFits(in: .horizontal) {
                            HStack(spacing: 7) {
                                SourceBadge(article: article)
                                metadata
                            }
                            VStack(alignment: .leading, spacing: 5) {
                                SourceBadge(article: article)
                                metadata
                            }
                        }
                        if hasAI {
                            Spacer(minLength: 0)
                            AIBadge().accessibilityLabel("有 AI 内容")
                        }
                    }
                }
                .frame(maxWidth: .infinity, minHeight: showCover ? coverHeight : 0, alignment: .leading)
            }
            .padding(.horizontal, 17)
            .padding(.vertical, 14)
            .contentShape(Rectangle())
        }
        .buttonStyle(ArticleTapStyle())
        .accessibilityIdentifier("article-\(article.id)")
        .contextMenu {
            Button(read ? "标为未读" : "标为已读", systemImage: read ? "circle" : "checkmark.circle") {
                if read { reader.library.history.read.remove(article.id) }
                else { reader.library.history.read.insert(article.id) }
            }
            if reader.signedIn {
                let saved = reader.isFavorite(article.id)
                Button(saved ? "取消收藏" : "收藏", systemImage: saved ? "star.slash" : "star") {
                    Task { await reader.toggleFavorite(article) }
                }.disabled(!reader.canUseAccount || reader.pendingFavorites.contains(article.id))
            }
            ShareLink(item: reader.site.permalink(article), subject: Text(article.title)) {
                Label("分享", systemImage: "square.and.arrow.up")
            }
            if failed {
                Button("重新加载图片", systemImage: "arrow.clockwise") { attempt += 1 }
            }
        }
        .task(id: "\(attempt):\(url?.absoluteString ?? "")") {
            thumbnail = nil
            failed = false
            guard let url else { return }
            do { thumbnail = try await reader.library.image(url, id: article.id, pixels: 350) }
            catch { if !Task.isCancelled { failed = true } }
        }
    }

    private var metadata: some View {
        HStack(spacing: 7) {
            if let time = article.time { Text(time) }
            if article.hasFullContent == 1 { Text("全文") }
            if reader.isFavorite(article.id) {
                Image(systemName: "star.fill").foregroundStyle(.orange).accessibilityLabel("已收藏")
            }
        }
        .font(.caption)
        .foregroundStyle(.secondary)
        .lineLimit(1)
    }
}
