import SwiftUI

enum AIStyle {
    static let colors: [Color] = [
        Color(red: 0.23, green: 0.68, blue: 1), .indigo, .purple,
        Color(red: 0.96, green: 0.34, blue: 0.67), .orange
    ]
    static let spectrum = LinearGradient(colors: colors, startPoint: .topLeading, endPoint: .bottomTrailing)
    static let rim = AngularGradient(colors: [.orange, .pink, .blue, .purple, .pink, .purple, .cyan, .indigo, .orange],
                                     center: .center, angle: .degrees(-55))
}

struct AIBadge: View {
    var title = "AI"

    var body: some View {
        Text(title).font(.caption2.weight(.bold))
            .foregroundStyle(.primary)
            .padding(.horizontal, 5).padding(.vertical, 2)
            .overlay { RoundedRectangle(cornerRadius: 6).strokeBorder(AIStyle.spectrum, lineWidth: 1.1) }
            .fixedSize()
    }
}

struct AIButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.subheadline.weight(.medium))
            .labelStyle(AILabelStyle())
            .foregroundStyle(.primary)
            .padding(.horizontal, 13).padding(.vertical, 8)
            .background(AIStyle.spectrum.opacity(configuration.isPressed ? 0.22 : 0.065), in: Capsule())
            .overlay { Capsule().strokeBorder(AIStyle.spectrum.opacity(0.65), lineWidth: 1) }
            .frame(minHeight: 44)
            .contentShape(Rectangle())
    }
}

struct AILabelStyle: LabelStyle {
    func makeBody(configuration: Configuration) -> some View {
        HStack(spacing: 6) {
            configuration.icon.foregroundStyle(AIStyle.spectrum)
            configuration.title
        }
    }
}

struct AIServiceLabel: View {
    let title: String
    let service: String

    private var symbol: String {
        switch service {
        case "summary", "auto_summary_enabled": "text.alignleft"
        case "title_shortening", "auto_title_summary_enabled": "textformat.size.smaller"
        case "view_title_translation", "auto_translate_title": "character.bubble"
        case "translation", "auto_translate_content": "translate"
        case "daily_digest": "sparkles.rectangle.stack.fill"
        case "tts": "waveform"
        default: "sparkles"
        }
    }

    var body: some View {
        Label(title, systemImage: symbol).labelStyle(AILabelStyle())
    }
}

struct AICard<Content: View>: View {
    @ViewBuilder var content: Content
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 20, style: .continuous)
        VStack(alignment: .leading, spacing: 12) { content }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(17)
            .background {
                shape.fill(.background)
                shape.fill(AIStyle.spectrum.opacity(scheme == .dark ? 0.10 : 0.035))
                shape.strokeBorder(AIStyle.rim, lineWidth: 2.8).blur(radius: 6).opacity(0.48)
                shape.strokeBorder(AIStyle.rim, lineWidth: 1.25)
            }
    }
}
