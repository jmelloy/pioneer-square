import Foundation

enum AppConfig {
    #if DEBUG
        static let configurationError =
            "Set PIONEER_BACKEND_URL to an HTTPS origin or a local URL such as http://localhost:8000."
    #else
        static let configurationError =
            "Set PIONEER_BACKEND_URL to an HTTPS origin in Xcode Build Settings."
    #endif

    static var backendURL: URL? {
        #if DEBUG
            if let override = ProcessInfo.processInfo.environment["PIONEER_BACKEND_URL"] {
                return origin(override)
            }
        #endif
        guard let raw = Bundle.main.object(forInfoDictionaryKey: "PIONEER_BACKEND_URL") as? String
        else { return nil }
        return origin(raw)
    }

    static func origin(_ raw: String) -> URL? {
        guard let parts = URLComponents(string: raw),
            let host = parts.host, !host.isEmpty,
            (1...65535).contains(parts.port ?? 443),
            parts.user == nil, parts.password == nil,
            parts.query == nil, parts.fragment == nil,
            parts.path.isEmpty || parts.path == "/"
        else { return nil }
        #if DEBUG
            if parts.scheme?.lowercased() == "http",
                ["localhost", "127.0.0.1", "[::1]"].contains(host.lowercased())
            {
                return parts.url
            }
        #endif
        return parts.scheme?.lowercased() == "https" ? parts.url : nil
    }
}
