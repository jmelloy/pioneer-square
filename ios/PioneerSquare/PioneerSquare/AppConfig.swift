import Foundation

enum AppConfig {
    static var backendURL: URL? {
        guard let raw = Bundle.main.object(forInfoDictionaryKey: "PIONEER_BACKEND_URL") as? String
        else { return nil }
        return origin(raw)
    }

    static func origin(_ raw: String) -> URL? {
        guard let parts = URLComponents(string: raw),
            parts.scheme?.lowercased() == "https",
            let host = parts.host, !host.isEmpty,
            parts.user == nil, parts.password == nil,
            parts.query == nil, parts.fragment == nil,
            parts.path.isEmpty || parts.path == "/"
        else { return nil }
        return parts.url
    }
}
