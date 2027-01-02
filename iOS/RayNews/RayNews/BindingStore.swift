import Foundation
import Security

struct BindingRecord: Codable {
    let site: Site
    var login: String
    let installation: String
    var operation: String
    var session: LoginResult?
    var boundAccount: Int?

    var accountID: Int? { boundAccount ?? session?.user.id }

    init(site: Site, login: String) throws {
        self.site = site
        self.login = login
        var bytes = [UInt8](repeating: 0, count: 32)
        guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
            throw ReaderError.message("无法生成设备凭据，请重试。")
        }
        installation = bytes.map { String(format: "%02x", $0) }.joined()
        operation = UUID().compact
    }
}

extension UUID {
    var compact: String { uuidString.lowercased().replacingOccurrences(of: "-", with: "") }
}

// One device-local record keeps the site, account and retry proof atomic.
@MainActor enum BindingStore {
    private static var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: (Bundle.main.bundleIdentifier ?? "RayNews") + ".binding",
         kSecAttrAccount as String: "active"]
    }

    static func load() throws -> BindingRecord? {
        var request = query
        request[kSecReturnData as String] = true
        var item: CFTypeRef?
        let status = SecItemCopyMatching(request as CFDictionary, &item)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = item as? Data else { throw keychainError(status) }
        return try JSONDecoder().decode(BindingRecord.self, from: data)
    }

    static func save(_ record: BindingRecord) throws {
        let attributes: [String: Any] = [
            kSecValueData as String: try JSONEncoder().encode(record),
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        ]
        var status = SecItemUpdate(query as CFDictionary, attributes as CFDictionary)
        if status == errSecItemNotFound {
            status = SecItemAdd(query.merging(attributes) { _, new in new } as CFDictionary, nil)
        }
        guard status == errSecSuccess else { throw keychainError(status) }
    }

    static func remove() throws {
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw keychainError(status) }
    }

    private static func keychainError(_ status: OSStatus) -> ReaderError {
        .message("无法访问钥匙串（\(status)），请解锁设备后重试。")
    }
}
