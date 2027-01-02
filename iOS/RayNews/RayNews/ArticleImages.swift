import SwiftUI
import Photos

struct ArticleImage: View {
    let url: URL
    let articleID: Int
    let caption: String
    var cacheable = true
    let expand: () -> Void
    @Environment(ReaderSession.self) private var reader
    @State private var image: UIImage?
    @State private var failed = false
    @State private var attempt = 0

    var body: some View {
        Group {
            if let image {
                Button(action: expand) {
                    Image(uiImage: image)
                        .resizable().scaledToFit()
                        .clipShape(.rect(cornerRadius: 10))
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(caption.isEmpty ? "查看大图" : caption)
            } else if failed {
                Button("重新加载图片", systemImage: "arrow.clockwise") { attempt += 1 }
                    .font(.callout).frame(maxWidth: .infinity, minHeight: 56)
            } else {
                ProgressView().frame(maxWidth: .infinity, minHeight: 100)
            }
        }
        .task(id: "\(url.absoluteString):\(attempt)") {
            failed = false
            image = nil
            do { image = try await reader.library.image(url, id: articleID, pixels: 1600, cacheable: cacheable) }
            catch { if !Task.isCancelled { failed = true } }
        }
    }
}

struct ImageGallery: View {
    let urls: [URL]
    let publicImages: Set<URL>
    let articleID: Int
    @State var index: Int
    @Environment(ReaderSession.self) private var reader
    @Environment(\.dismiss) private var dismiss
    @State private var loaded: (index: Int, image: UIImage)?
    private var currentImage: UIImage? { loaded?.index == index ? loaded?.image : nil }
    @State private var error: String?
    @State private var status: String?
    @State private var retry = 0

    var body: some View {
        NavigationStack {
            TabView(selection: $index) {
                ForEach(urls.indices, id: \.self) { page in
                    Group {
                        if page == index, let currentImage {
                            ZoomableImage(image: currentImage).id(page)
                        } else if page == index, let error {
                            RetryView(message: error) { retry += 1 }
                        } else {
                            ProgressView()
                        }
                    }.tag(page)
                }
            }
            .tabViewStyle(.page(indexDisplayMode: .never))
            .background(Color.black.ignoresSafeArea())
            .navigationTitle("\(index + 1) / \(urls.count)")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("关闭", systemImage: "xmark") { dismiss() }
                }
                ToolbarItemGroup(placement: .primaryAction) {
                    if let currentImage, urls.indices.contains(index), publicImages.contains(urls[index]) {
                        Button("保存到照片", systemImage: "square.and.arrow.down") {
                            Task { status = await PhotoWriter.save(currentImage) }
                        }
                        ShareLink(item: Image(uiImage: currentImage),
                                  preview: SharePreview("RayNews", image: Image(uiImage: currentImage)))
                    }
                }
            }
            .task(id: "\(index):\(retry)") {
                loaded = nil
                error = nil
                guard urls.indices.contains(index) else { return }
                do {
                    let page = index
                    let url = urls[page]
                    let image = try await reader.library.image(url, id: articleID, pixels: 4096,
                                                               cacheable: publicImages.contains(url))
                    if !Task.isCancelled && index == page { loaded = (page, image) }
                }
                catch { if !Task.isCancelled { self.error = "暂时无法打开这张图片。" } }
            }
            .alert(status ?? "", isPresented: Binding(get: { status != nil }, set: { if !$0 { status = nil } })) {
                Button("好", role: .cancel) {}
            }
        }
        .preferredColorScheme(.dark)
    }

}

enum PhotoWriter {
    static func save(_ image: UIImage) async -> String {
        let permission = await PHPhotoLibrary.requestAuthorization(for: .addOnly)
        guard permission == .authorized || permission == .limited else {
            return "请在系统设置中允许 RayNews 添加照片。"
        }
        do {
            try await PHPhotoLibrary.shared().performChanges {
                PHAssetChangeRequest.creationRequestForAsset(from: image)
            }
            return "已保存到照片"
        } catch { return "保存失败，请稍后重试。" }
    }
}

private struct ZoomableImage: UIViewRepresentable {
    let image: UIImage

    final class Coordinator: NSObject, UIScrollViewDelegate {
        let picture = UIImageView()
        func viewForZooming(in scrollView: UIScrollView) -> UIView? { picture }

        @objc func zoom(_ gesture: UITapGestureRecognizer) {
            guard let scroll = gesture.view as? UIScrollView else { return }
            if scroll.zoomScale > 1 {
                scroll.setZoomScale(1, animated: true)
            } else {
                let point = gesture.location(in: picture)
                let width = scroll.bounds.width / 2.5
                let height = scroll.bounds.height / 2.5
                scroll.zoom(to: CGRect(x: point.x - width / 2, y: point.y - height / 2, width: width, height: height),
                            animated: true)
            }
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> UIScrollView {
        let scroll = UIScrollView()
        scroll.delegate = context.coordinator
        scroll.maximumZoomScale = 5
        scroll.contentInsetAdjustmentBehavior = .never
        scroll.showsVerticalScrollIndicator = false
        scroll.showsHorizontalScrollIndicator = false
        let picture = context.coordinator.picture
        picture.image = image
        picture.contentMode = .scaleAspectFit
        picture.translatesAutoresizingMaskIntoConstraints = false
        scroll.addSubview(picture)
        NSLayoutConstraint.activate([
            picture.leadingAnchor.constraint(equalTo: scroll.contentLayoutGuide.leadingAnchor),
            picture.topAnchor.constraint(equalTo: scroll.contentLayoutGuide.topAnchor),
            picture.trailingAnchor.constraint(equalTo: scroll.contentLayoutGuide.trailingAnchor),
            picture.bottomAnchor.constraint(equalTo: scroll.contentLayoutGuide.bottomAnchor),
            picture.widthAnchor.constraint(equalTo: scroll.frameLayoutGuide.widthAnchor),
            picture.heightAnchor.constraint(equalTo: scroll.frameLayoutGuide.heightAnchor)
        ])
        let gesture = UITapGestureRecognizer(target: context.coordinator, action: #selector(Coordinator.zoom))
        gesture.numberOfTapsRequired = 2
        scroll.addGestureRecognizer(gesture)
        return scroll
    }

    func updateUIView(_ scroll: UIScrollView, context: Context) {}
}
