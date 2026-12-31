import Foundation

// Synthesized optional encoding omits the key; cancellation requires explicit JSON null.
public struct RequiredCheckInUpdate: Codable, Hashable, Sendable {
    public var nextCheckAt: String?

    public init(nextCheckAt: String?) {
        self.nextCheckAt = nextCheckAt
    }

    enum CodingKeys: String, CodingKey {
        case nextCheckAt = "next_check_at"
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(nextCheckAt, forKey: .nextCheckAt)
    }
}
