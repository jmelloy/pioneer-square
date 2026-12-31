import CryptoKit
import Foundation
import GeneratedAPI

typealias NativeLogin = Components.Schemas.NativeLoginOut

extension NativeLogin {
    static let scheme = "pioneersquare"

    var authorizationURL: URL {
        get throws {
            guard let url = URL(string: url), url.scheme == "https", url.host == "github.com",
                url.path == "/login/oauth/authorize", url.user == nil, url.password == nil,
                !state.isEmpty
            else { throw URLError(.badServerResponse) }
            return url
        }
    }

    static func newVerifier() -> String {
        SymmetricKey(size: .bits256).withUnsafeBytes { base64URL(Data($0)) }
    }

    static func challenge(for verifier: String) -> String {
        base64URL(Data(SHA256.hash(data: Data(verifier.utf8))))
    }

    private static func base64URL(_ data: Data) -> String {
        data.base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }

    func handoffCode(from callback: URL) throws -> String {
        guard let parts = URLComponents(url: callback, resolvingAgainstBaseURL: false),
            parts.scheme == Self.scheme, parts.host == "oauth", parts.path == "/callback",
            parts.user == nil, parts.password == nil, parts.port == nil, parts.fragment == nil,
            let items = parts.queryItems, items.count == 2,
            items.contains(URLQueryItem(name: "state", value: state)),
            let code = items.first(where: { $0.name == "code" })?.value, !code.isEmpty
        else { throw URLError(.userAuthenticationRequired) }
        return code
    }
}
