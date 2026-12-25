import Foundation

struct Request: Encodable {
    var `do`: String
    var lat: Double?
    var lon: Double?
    var points: [[Double]]?
    var speed: Double?
    var pairing = Pairing.file.path
    var address = ""
}

struct Failure: LocalizedError {
    let code: String
    let message: String
    var errorDescription: String? { message }
}

enum Core {
    private struct Reply: Decodable {
        let ok: Bool
        let boot: String?
        let code: String?
        let message: String?
    }

    /// Sends one command to this iPhone's own location service. Returns an id that changes when the phone restarts.
    static func run(_ request: Request) async throws -> String? {
        guard let address = wifiAddress() else {
            throw Failure(code: "wifi", message: "Join a Wi-Fi network first. Any one works, even without internet.")
        }
        var request = request
        request.address = address
        let json = String(decoding: try JSONEncoder().encode(request), as: UTF8.self)
        let data = await Task.detached(priority: .userInitiated) {
            guard let reply = json.withCString({ hmi_run($0) }) else { return Data() }
            defer { hmi_free(reply) }
            return Data(String(cString: reply).utf8)
        }.value
        let reply = try JSONDecoder().decode(Reply.self, from: data)
        guard reply.ok else {
            throw Failure(code: reply.code ?? "device", message: reply.message ?? "Something went wrong.")
        }
        return reply.boot
    }

    private static func wifiAddress() -> String? {
        var first: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&first) == 0, let first else { return nil }
        defer { freeifaddrs(first) }
        for entry in sequence(first: first, next: { $0.pointee.ifa_next }) {
            let interface = entry.pointee
            guard let address = interface.ifa_addr,
                  address.pointee.sa_family == UInt8(AF_INET), String(cString: interface.ifa_name) == "en0"
            else { continue }
            var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            let length = socklen_t(address.pointee.sa_len)
            if getnameinfo(address, length, &host, socklen_t(host.count), nil, 0, NI_NUMERICHOST) == 0 {
                return String(cString: host)
            }
        }
        return nil
    }
}

/// The trust record a computer made for this iPhone. It opens the phone's developer services, so it lives outside the
/// folder that Files and computers can read, and stays out of backups.
enum Pairing {
    static let file = URL.applicationSupportDirectory.appending(path: "pairing.plist")
    /// where the desktop app drops it
    private static let inbox = URL.documentsDirectory.appending(path: "pairing.plist")

    static var exists: Bool { FileManager.default.fileExists(atPath: file.path) }

    static func collect() {
        guard let data = try? Data(contentsOf: inbox) else { return }
        if (try? save(data)) != nil { try? FileManager.default.removeItem(at: inbox) }
    }

    static func save(_ data: Data) throws {
        guard let record = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any],
              record["HostID"] != nil, record["HostPrivateKey"] != nil
        else { throw Failure(code: "pairing", message: "That isn't a pairing file.") }
        try FileManager.default.createDirectory(at: .applicationSupportDirectory, withIntermediateDirectories: true)
        try data.write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        var url = file
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try url.setResourceValues(values)
    }
}
