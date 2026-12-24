import Foundation
import Security

protocol SessionStorage {
    func read() throws -> String?
    func save(_ token: String) throws
    func remove() throws
}

struct SessionKeychain: SessionStorage {
    let origin: URL

    private var query: [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: "com.jmelloy.PioneerSquare.session",
            kSecAttrAccount as String: origin.absoluteString,
        ]
    }

    func read() throws -> String? {
        var request = query
        request[kSecReturnData as String] = true
        var result: CFTypeRef?
        let status = SecItemCopyMatching(request as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        try check(status)
        guard let data = result as? Data, let token = String(data: data, encoding: .utf8),
            !token.isEmpty
        else { throw Failure() }
        return token
    }

    func save(_ token: String) throws {
        var item = query
        item[kSecValueData as String] = Data(token.utf8)
        #if os(iOS)
            item[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        #endif
        try check(SecItemAdd(item as CFDictionary, nil))
    }

    func remove() throws {
        let status = SecItemDelete(query as CFDictionary)
        if status != errSecItemNotFound { try check(status) }
    }

    struct Failure: Error {}

    private func check(_ status: OSStatus) throws {
        guard status == errSecSuccess else { throw Failure() }
    }
}
