import AVFoundation
import Foundation
import Observation
import UIKit

/// Wires discovery/connection to capture/encoding and exposes read-only
/// diagnostics to the UI. The whole lifecycle is automatic; there are no
/// operational controls anywhere.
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

    private var client: CoordinatorClient?
    private let encoder = CaptureEncoder()

    func start() async {
        guard client == nil else { return }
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
            camera: "rear-ultra-wide"
        )
        self.client = client

        client.onStateChange = { [weak self] state in
            Task { @MainActor in self?.clientState = state }
        }
        client.onStreamingStarted = { [weak self] in
            self?.encoder.start()
        }
        client.onStreamingStopped = { [weak self] in
            self?.encoder.stop()
        }
        client.onReconnect = { [weak self] in
            Task { @MainActor in self?.reconnectCount += 1 }
        }
        client.onSampleSent = { [weak self] count in
            Task { @MainActor in self?.samplesSent = count }
        }
        encoder.onEncodedSample = { [weak client, weak self] ptsNs, keyframe, data in
            client?.sendVideoSample(ptsNs: ptsNs, keyframe: keyframe, payload: data)
            Task { @MainActor in self?.samplesEncoded += 1 }
        }
        encoder.onCounters = { [weak self] captured, _ in
            Task { @MainActor in self?.framesCaptured = captured }
        }
        encoder.onError = { [weak self] message in
            Task { @MainActor in self?.lastError = message }
        }

        appLog.info("model: starting client, device=\(deviceID)")
        client.start()
    }
}
