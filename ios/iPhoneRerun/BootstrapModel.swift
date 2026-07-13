import AVFoundation
import Foundation
import Network
import Observation
import os

let bootstrapLog = BootstrapLogger()

/// Logs to os_log and mirrors to stdout, because the network-paired dev
/// phone is invisible to libimobiledevice: `devicectl launch --console`
/// only surfaces stdout.
struct BootstrapLogger {
    private let logger = Logger(subsystem: "com.emve.iphonererun", category: "bootstrap")

    func info(_ message: String) {
        logger.info("\(message, privacy: .public)")
        print("[bootstrap] \(message)")
    }

    func error(_ message: String) {
        logger.error("\(message, privacy: .public)")
        print("[bootstrap:error] \(message)")
    }
}

/// Compile-time probe target used only by the bootstrap check; the real app
/// discovers the coordinator via Bonjour.
enum BootstrapConfig {
    static let probeHost = "pablos-Mac-mini.local"
    static let probePort: UInt16 = 9911
    static let requiredFrameCount = 30
}

enum CheckState: Equatable {
    case pending
    case running
    case passed(String)
    case failed(String)

    var symbol: String {
        switch self {
        case .pending: "…"
        case .running: "⏳"
        case .passed: "✅"
        case .failed: "❌"
        }
    }

    var detail: String {
        switch self {
        case .pending: "pending"
        case .running: "running"
        case .passed(let detail): detail
        case .failed(let detail): detail
        }
    }
}

/// Runs the four device-readiness checks sequentially and publishes their state.
@Observable
@MainActor
final class BootstrapModel {
    var cameraPermission: CheckState = .pending
    var ultraWide: CheckState = .pending
    var frames: CheckState = .pending
    var network: CheckState = .pending

    var allPassed: Bool {
        for check in [cameraPermission, ultraWide, frames, network] {
            guard case .passed = check else { return false }
        }
        return true
    }

    var anyFailed: Bool {
        for check in [cameraPermission, ultraWide, frames, network] {
            if case .failed = check { return true }
        }
        return false
    }

    func run() async {
        bootstrapLog.info("bootstrap: starting checks")
        await checkCameraPermission()
        checkUltraWide()
        await checkFrames()
        await checkNetwork()
        bootstrapLog.info("bootstrap: done allPassed=\(self.allPassed)")
    }

    private func checkCameraPermission() async {
        cameraPermission = .running
        let granted = await AVCaptureDevice.requestAccess(for: .video)
        cameraPermission = granted ? .passed("granted") : .failed("denied")
        bootstrapLog.info("bootstrap: camera permission granted=\(granted)")
    }

    private func checkUltraWide() {
        ultraWide = .running
        guard let device = AVCaptureDevice.default(
            .builtInUltraWideCamera, for: .video, position: .back
        ) else {
            ultraWide = .failed("no rear ultra-wide camera on this device")
            bootstrapLog.error("bootstrap: ultra-wide camera missing")
            return
        }
        ultraWide = .passed(device.localizedName)
        bootstrapLog.info("bootstrap: ultra-wide found: \(device.localizedName)")
    }

    private func checkFrames() async {
        guard case .passed = cameraPermission, case .passed = ultraWide else {
            frames = .failed("skipped: camera unavailable")
            return
        }
        frames = .running
        let counter = FrameCounter()
        do {
            let count = try await counter.countFrames(
                target: BootstrapConfig.requiredFrameCount, timeoutSeconds: 10
            )
            frames = .passed("\(count) frames from ultra-wide")
            bootstrapLog.info("bootstrap: captured \(count) frames")
        } catch {
            frames = .failed(String(describing: error))
            bootstrapLog.error("bootstrap: frame capture failed: \(String(describing: error))")
        }
    }

    private func checkNetwork() async {
        network = .running
        let host = BootstrapConfig.probeHost
        let port = BootstrapConfig.probePort
        bootstrapLog.info("bootstrap: probing \(host):\(port)")
        do {
            try await TCPProbe.connect(host: host, port: port, timeoutSeconds: 20)
            network = .passed("reached \(host):\(port)")
            bootstrapLog.info("bootstrap: network probe succeeded")
        } catch {
            network = .failed(String(describing: error))
            bootstrapLog.error("bootstrap: network probe failed: \(String(describing: error))")
        }
    }
}

enum ProbeError: Error {
    case timeout
    case connectionFailed(String)
}

/// One-shot TCP connect used to trigger the local-network permission prompt
/// and prove phone→Mac reachability.
enum TCPProbe {
    static func connect(host: String, port: UInt16, timeoutSeconds: UInt64) async throws {
        let connection = NWConnection(
            host: NWEndpoint.Host(host),
            port: NWEndpoint.Port(rawValue: port)!,
            using: .tcp
        )
        defer { connection.cancel() }
        try await withThrowingTaskGroup(of: Void.self) { group in
            group.addTask {
                try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
                    let resumed = OSAllocatedUnfairLock(initialState: false)
                    connection.stateUpdateHandler = { state in
                        let alreadyResumed = resumed.withLock { done in
                            if done { return true }
                            switch state {
                            case .ready, .failed:
                                done = true
                                return false
                            default:
                                return true
                            }
                        }
                        guard !alreadyResumed else { return }
                        switch state {
                        case .ready:
                            connection.send(
                                content: Data("iphone-rerun bootstrap probe\n".utf8),
                                completion: .contentProcessed { _ in cont.resume() }
                            )
                        case .failed(let error):
                            cont.resume(throwing: ProbeError.connectionFailed(String(describing: error)))
                        default:
                            break
                        }
                    }
                    connection.start(queue: .global(qos: .userInitiated))
                }
            }
            group.addTask {
                try await Task.sleep(nanoseconds: timeoutSeconds * 1_000_000_000)
                throw ProbeError.timeout
            }
            try await group.next()
            group.cancelAll()
        }
    }
}
