import Foundation
import GeneratedAPI

func checkGeneratedResponseRequirements() throws {
    let decoder = JSONDecoder()
    func requires<T: Decodable>(_ type: T.Type, json: String, fields: [String]) throws {
        let data = Data(json.utf8)
        _ = try decoder.decode(type, from: data)
        let complete = try JSONSerialization.jsonObject(with: data) as! [String: Any]
        for field in fields {
            var incomplete = complete
            incomplete.removeValue(forKey: field)
            do {
                _ = try decoder.decode(
                    type, from: JSONSerialization.data(withJSONObject: incomplete))
                fatalError("Generated \(type) must reject missing \(field)")
            } catch DecodingError.keyNotFound(let key, _) {
                precondition(key.stringValue == field)
            }
        }
    }

    // These fields were ignored by the handwritten DTOs; older sparse responses now fail.
    try requires(
        Guild.self,
        json: #"{"id":"abc123","name":null,"created_at":"2026-01-01T00:00:00.123456Z","agent_count":0}"#,
        fields: ["id", "created_at", "agent_count"])
    try requires(
        Conversation.self,
        json: #"{"id":1,"guild_id":1,"name":null,"user_id":null,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","status":"active"}"#,
        fields: ["id", "guild_id", "created_at", "updated_at", "status"])
    try requires(
        Components.Schemas.ConversationMessageOut.self,
        json: #"{"id":"00000000000000000000000009","conversationId":1,"content":"Review this","createdAt":"2026-01-01T00:00:01.123456Z"}"#,
        fields: ["id", "conversationId", "content", "createdAt"])

    let login = try decoder.decode(
        NativeLogin.self,
        from: Data(#"{"url":"https://github.com/login/oauth/authorize?state=test","state":"test"}"#.utf8))
    let authorizationURL = try login.authorizationURL
    precondition(login.url == authorizationURL.absoluteString)
    for url in [
        "http://github.com/login/oauth/authorize", "https://evil.invalid/login/oauth/authorize",
        "https://github.com/other", "https://user:password@github.com/login/oauth/authorize",
        "not a URL",
    ] {
        precondition((try? NativeLogin(state: "test", url: url).authorizationURL) == nil)
    }
    precondition((try? NativeLogin(state: "", url: login.url).authorizationURL) == nil)
}
