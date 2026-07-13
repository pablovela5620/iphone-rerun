import Foundation
import os

let appLog = AppLog()

/// Logs to os_log and mirrors to stdout, because the network-paired dev
/// phone is invisible to libimobiledevice: `devicectl launch --console`
/// only surfaces stdout.
struct AppLog {
    private let logger = Logger(subsystem: "com.emve.iphonererun", category: "stream")

    func info(_ message: String) {
        logger.info("\(message, privacy: .public)")
        print("[stream] \(message)")
    }

    func error(_ message: String) {
        logger.error("\(message, privacy: .public)")
        print("[stream:error] \(message)")
    }
}
