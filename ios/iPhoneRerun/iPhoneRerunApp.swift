import SwiftUI
import os

let appLog = AppLog()

/// Mirrors os_log to stdout because `devicectl launch --console` only surfaces stdout.
struct AppLog {
    private let logger = Logger(subsystem: "com.emve.iphonererun", category: "stream")
    func info(_ m: String) { logger.info("\(m, privacy: .public)"); print("[stream] \(m)") }
    func error(_ m: String) { logger.error("\(m, privacy: .public)"); print("[stream:error] \(m)") }
}

@main
struct IPhoneRerunApp: App {
    var body: some Scene { WindowGroup { StreamView() } }
}
