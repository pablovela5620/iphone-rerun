import AVFoundation
import Foundation
import Observation
import UIKit

enum CaptureMode: String, CaseIterable, Identifiable {
    case ultraWide = "Ultra-wide"
    case arkit = "ARKit"

    var id: String { rawValue }
}

/// Wires discovery/connection to the selected capture source and exposes
/// read-only diagnostics to the UI. The lifecycle is automatic; the mode
/// picker is the single operational control.
@Observable
@MainActor
final class StreamModel {
    private(set) var clientState: ClientState = .discovering
    private(set) var cameraGranted: Bool?
    private(set) var framesCaptured = 0
    private(set) var samplesEncoded = 0
    private(set) var samplesSent = 0
    private(set) var reconnectCount = 0
    private(set) var lastError: String?

    var mode: CaptureMode = .ultraWide {
        didSet {
            guard mode != oldValue else { return }
            appLog.info("model: mode -> \(mode.rawValue)")
            restartActiveSource()
        }
    }

    private var client: CoordinatorClient?
    private let ultraWideSource = CaptureEncoder()
    private let arkitSource = ARKitSource()
    private var streamingActive = false
    private var sourceRetryPending = false

    func start() async {
        guard client == nil else { return }
        if let modeArgument = Self.launchModeOverride() {
            mode = modeArgument
        }
        let granted = await AVCaptureDevice.requestAccess(for: .video)
        cameraGranted = granted
        guard granted else {
            lastError = "camera permission denied"
            appLog.error("model: camera permission denied")
            return
        }

        let deviceID = UIDevice.current.identifierForVendor?.uuidString ?? "unknown-device"
        let client = CoordinatorClient(
            deviceID: deviceID,
            model: UIDevice.current.model,
            camera: "rear-ultra-wide+arkit"
        )
        self.client = client

        client.onStateChange = { [weak self] state in
            Task { @MainActor in self?.clientState = state }
        }
        client.onStreamingStarted = { [weak self] in
            Task { @MainActor in
                guard let self else { return }
                self.streamingActive = true
                self.activeSource().start()
            }
        }
        client.onStreamingStopped = { [weak self] in
            Task { @MainActor in
                guard let self else { return }
                self.streamingActive = false
                self.stopAllSources()
            }
        }
        client.onReconnect = { [weak self] in
            Task { @MainActor in self?.reconnectCount += 1 }
        }
        client.onSampleSent = { [weak self] count in
            Task { @MainActor in self?.samplesSent = count }
        }

        ultraWideSource.onEncodedSample = { [weak client, weak self] ptsNs, keyframe, data in
            client?.sendVideoSample(ptsNs: ptsNs, keyframe: keyframe, payload: data)
            Task { @MainActor in self?.samplesEncoded += 1 }
        }
        arkitSource.onEncodedSample = { [weak client, weak self] ptsNs, keyframe, data, pose in
            client?.sendVideoSample(ptsNs: ptsNs, keyframe: keyframe, payload: data, arkit: pose)
            Task { @MainActor in self?.samplesEncoded += 1 }
        }
        let onCounters: @Sendable (Int) -> Void = { [weak self] captured in
            Task { @MainActor in self?.framesCaptured = captured }
        }
        let onError: @Sendable (String) -> Void = { [weak self] message in
            Task { @MainActor in
                guard let self else { return }
                self.lastError = message
                self.scheduleSourceRetry()
            }
        }
        ultraWideSource.onCounters = onCounters
        ultraWideSource.onError = onError
        arkitSource.onCounters = onCounters
        arkitSource.onError = onError

        appLog.info("model: starting client, device=\(deviceID), mode=\(mode.rawValue)")
        client.start()
    }

    private func activeSource() -> any CaptureSource {
        mode == .ultraWide ? ultraWideSource : arkitSource
    }

    private func stopAllSources() {
        ultraWideSource.stop()
        arkitSource.stop()
    }

    private func restartActiveSource() {
        stopAllSources()
        framesCaptured = 0
        guard streamingActive else { return }
        activeSource().start()
    }

    /// A capture-source failure (e.g. an ARKit runtime error) would otherwise
    /// halt samples for good while the connection stays up; retry the active
    /// source on a fixed pace for as long as streaming is wanted.
    private func scheduleSourceRetry() {
        guard streamingActive, !sourceRetryPending else { return }
        sourceRetryPending = true
        Task { @MainActor in
            try? await Task.sleep(for: .seconds(5))
            self.sourceRetryPending = false
            guard self.streamingActive else { return }
            appLog.info("model: retrying capture source after error")
            self.restartActiveSource()
        }
    }

    private static func launchModeOverride() -> CaptureMode? {
        let arguments = ProcessInfo.processInfo.arguments
        guard let index = arguments.firstIndex(of: "--mode"),
              arguments.indices.contains(index + 1) else { return nil }
        switch arguments[index + 1] {
        case "arkit": return .arkit
        case "ultrawide": return .ultraWide
        default: return nil
        }
    }
}

/// Common start/stop surface of the two capture sources.
protocol CaptureSource: AnyObject {
    func start()
    func stop()
}

extension CaptureEncoder: CaptureSource {}
extension ARKitSource: CaptureSource {}
