import Foundation
import libxml2

nonisolated struct ArticleBlock: Sendable {
    enum Style: Equatable {
        case paragraph, heading, quote, list, caption, code, table, image
    }
    let style: Style
    var text: AttributedString
    var image: String?

    var plain: String { String(text.characters) }
}

// Parse untrusted markup as a tree without running scripts, loading resources or
// passing the document through a browser. Only HTTP(S) links become tappable.
nonisolated struct ArticleContent {
    private var blocks: [ArticleBlock] = []
    private var run = AttributedString()
    private var style: ArticleBlock.Style = .paragraph
    private var listNumber: Int?
    private var link: URL?
    private var emphasis: InlinePresentationIntent = []
    private let baseURL: URL?

    static func parse(_ html: String, baseURL: URL?) -> [ArticleBlock] {
        guard !html.isEmpty, html.utf8.count <= Int(Int32.max) else { return [] }
        let options = HTML_PARSE_NONET.rawValue | HTML_PARSE_NOERROR.rawValue |
            HTML_PARSE_NOWARNING.rawValue | HTML_PARSE_RECOVER.rawValue
        let doc = html.withCString {
            htmlReadMemory($0, Int32(html.utf8.count), nil, "UTF-8", Int32(options))
        }
        guard let doc else { return [] }
        defer { xmlFreeDoc(doc) }
        var parser = ArticleContent(baseURL: baseURL)
        parser.visit(xmlDocGetRootElement(doc))
        parser.flush()
        return parser.blocks
    }

    private mutating func flush() {
        if !String(run.characters).trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            blocks.append(ArticleBlock(style: style, text: run))
        }
        run = AttributedString()
    }

    private mutating func append(_ value: String) {
        var part = AttributedString(value)
        part.link = link
        if !emphasis.isEmpty { part.inlinePresentationIntent = emphasis }
        run.append(part)
    }

    private func attribute(_ node: xmlNodePtr, _ name: String) -> String? {
        guard let value = xmlGetProp(node, name) else { return nil }
        defer { xmlFree(value) }
        return String(cString: value).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private mutating func visit(_ first: xmlNodePtr?) {
        var cursor = first
        while let node = cursor {
            cursor = node.pointee.next
            if node.pointee.type == XML_TEXT_NODE, let value = node.pointee.content {
                let text = String(cString: value)
                append(style == .code ? text : text.replacingOccurrences(of: #"\s+"#, with: " ", options: .regularExpression))
                continue
            }
            guard node.pointee.type == XML_ELEMENT_NODE, let name = node.pointee.name else { continue }
            let tag = String(cString: name).lowercased()
            switch tag {
            case "script", "style", "head", "template", "noscript", "iframe", "svg", "object", "form", "video", "audio":
                continue
            case "br":
                append("\n")
            case "img":
                flush()
                let alt = attribute(node, "alt") ?? ""
                if let src = attribute(node, "src") ?? attribute(node, "data-src"), !src.isEmpty {
                    blocks.append(ArticleBlock(style: .image, text: AttributedString(alt), image: src))
                } else if !alt.isEmpty {
                    append(alt)
                }
            case "a":
                let old = link
                if let raw = attribute(node, "href"),
                   let url = URL(string: raw, relativeTo: baseURL)?.absoluteURL, url.isWebLink {
                    link = url
                }
                visit(node.pointee.children)
                link = old
            case "strong", "b", "em", "i", "code":
                let old = emphasis
                if tag == "code" { emphasis.insert(.code) }
                else if tag == "em" || tag == "i" { emphasis.insert(.emphasized) }
                else { emphasis.insert(.stronglyEmphasized) }
                visit(node.pointee.children)
                emphasis = old
            case "ol", "ul":
                flush()
                let old = listNumber
                listNumber = tag == "ol" ? 1 : nil
                visit(node.pointee.children)
                listNumber = old
            case "th", "td":
                if !run.characters.isEmpty { append("    │    ") }
                visit(node.pointee.children)
            case "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li",
                 "blockquote", "figcaption", "pre", "tr", "section", "article", "figure":
                let previous = style
                if previous != .list && previous != .table { flush() }
                switch tag {
                case "h1", "h2", "h3", "h4", "h5", "h6": style = .heading
                case "blockquote": style = .quote
                case "figcaption": style = .caption
                case "pre": style = .code
                case "tr": style = .table
                case "li":
                    style = .list
                    if let n = listNumber {
                        append("\(n). ")
                        listNumber = n + 1
                    } else {
                        append("• ")
                    }
                default: break
                }
                visit(node.pointee.children)
                flush()
                style = previous
            default:
                visit(node.pointee.children)
            }
        }
    }
}
