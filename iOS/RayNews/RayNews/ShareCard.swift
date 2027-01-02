import SwiftUI
import CoreImage
import CoreImage.CIFilterBuiltins

/// Compose the public version locally. A reader's session, translated titles
/// and private AI results never become part of the image or its QR payload.
struct ArticleShareCard: View {
    let article: Article
    let site: Site

    private var excerpt: String {
        let raw = article.summary?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        guard !raw.isEmpty else { return "" }
        return ArticleContent.parse(String(raw.prefix(2400)), baseURL: nil)
            .filter { $0.style != .image }.map(\.plain).joined(separator: " ")
    }

    private func code(_ link: URL) -> CGImage? {
        let filter = CIFilter.qrCodeGenerator()
        filter.message = Data(link.absoluteString.utf8)
        filter.correctionLevel = "M"
        guard let code = filter.outputImage else { return nil }
        return CIContext().createCGImage(code, from: code.extent)
    }

    private var poster: some View {
        let link = site.permalink(article)
        let text = excerpt
        return VStack(alignment: .leading, spacing: 22) {
            HStack(spacing: 10) {
                Brand(size: 32)
                Text("RayNews").font(.system(size: 22, weight: .bold, design: .rounded))
                Spacer()
            }
            Rectangle().fill(Color.indigo.opacity(0.16)).frame(height: 1)
            VStack(alignment: .leading, spacing: 14) {
                Text(article.title)
                    .font(.system(size: 26, weight: .bold))
                    .lineSpacing(5).lineLimit(9).fixedSize(horizontal: false, vertical: true)
                HStack(spacing: 8) {
                    SourceBadge(article: article)
                    Text(article.published).font(.caption).foregroundStyle(.secondary)
                        .fixedSize(horizontal: true, vertical: false)
                }
                if !text.isEmpty {
                    Text(text).font(.body).foregroundStyle(Color(white: 0.28))
                        .lineSpacing(6).lineLimit(7).fixedSize(horizontal: false, vertical: true)
                        .padding(.top, 4)
                }
            }
            Rectangle().fill(Color.indigo.opacity(0.16)).frame(height: 1)
            HStack(spacing: 8) {
                VStack(alignment: .leading, spacing: 7) {
                    Text(link.fragment == nil ? "扫码打开站点" : "扫码阅读文章").font(.headline)
                    Text(site.url.host() ?? site.url.absoluteString)
                        .font(.subheadline).foregroundStyle(.secondary).lineLimit(2)
                }
                Spacer(minLength: 6)
                if let code = code(link) {
                    Image(decorative: code, scale: 1)
                        .interpolation(.none).resizable().frame(width: 76, height: 76)
                        .padding(10).background(.white)
                } else {
                    Text(link.absoluteString).font(.caption2)
                }
            }
        }
        .padding(26)
        .frame(width: 360, alignment: .leading)
        .background(Color.white)
        .overlay(alignment: .top) {
            LinearGradient(colors: [.indigo, .blue, .cyan], startPoint: .leading, endPoint: .trailing)
                .frame(height: 5)
        }
    }

    var body: some View {
        poster.environment(\.colorScheme, .light).dynamicTypeSize(.large)
    }

    func rendered() -> UIImage? {
        let renderer = ImageRenderer(content: self)
        renderer.scale = 3
        renderer.isOpaque = true
        return renderer.uiImage
    }
}

struct ShareCardView: View {
    let article: Article
    let site: Site
    @Environment(\.dismiss) private var dismiss
    @State private var rendered: UIImage?
    @State private var failed = false
    @State private var status: String?

    var body: some View {
        NavigationStack {
            ScrollView {
                if let rendered {
                    Image(uiImage: rendered).resizable().scaledToFit()
                        .accessibilityLabel("分享图，\(article.title)，\(article.label)，\(article.published)")
                        .clipShape(.rect(cornerRadius: 16))
                        .shadow(color: .black.opacity(0.08), radius: 10, y: 5)
                        .frame(maxWidth: 440).padding()
                    HStack(spacing: 12) {
                        Button("保存图片", systemImage: "square.and.arrow.down") {
                            Task { status = await PhotoWriter.save(rendered) }
                        }.buttonStyle(.glass)
                        ShareLink(item: Image(uiImage: rendered), preview: SharePreview(article.title, image: Image(uiImage: rendered))) {
                            Label("分享图片", systemImage: "square.and.arrow.up")
                        }.buttonStyle(.glassProminent)
                    }.controlSize(.large)
                } else if failed {
                    RetryView(message: "分享图生成失败。") { render() }
                } else {
                    ProgressView("正在生成分享图…").padding()
                }
            }
            .background(Color(uiColor: .systemGroupedBackground))
            .navigationTitle("分享图").navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("完成") { dismiss() } }
            .task { render() }
            .alert(status ?? "", isPresented: Binding(get: { status != nil }, set: { if !$0 { status = nil } })) {
                Button("好", role: .cancel) {}
            }
        }
    }

    private func render() {
        rendered = ArticleShareCard(article: article, site: site).rendered()
        failed = rendered == nil
    }
}
