import AVFoundation
import Foundation
import Observation
import StreamCore
import UIKit

enum ClientState: Equatable {
    case discovering
    case runtime(NodeRuntimeState)

    var label: String {
        switch self {
        case .discovering: "discovering"
        case .runtime(.connecting): "connecting"
        case .runtime(.ready): "ready"
        case .runtime(.streaming): "streaming"
        case .runtime(.reconnecting(let delay)): String(format: "reconnecting in %.1fs", delay)
        case .runtime(.error(let message)): "error: \(message)"
        }
    }

    var isStreaming: Bool {
        self == .runtime(.streaming)
    }
}

/// Wires Bonjour discovery to the gRPC runtime and capture pipeline.
@Observable
@MainActor
final class StreamModel {
    private(set) var clientState: ClientState = .discovering
    private(set) var cameraGranted: Bool?
    private(set) var framesCaptured = 0
    private(set) var samplesEncoded = 0
    private(set) var samplesSent: UInt64 = 0
    private(set) var reconnectCount = 0
    private(set) var epoch: UInt64 = 0
    private(set) var drops: UInt64 = 0
    private(set) var sequence: UInt64 = 0
    private(set) var lastError: String?

    private var discovery: DiscoveryClient?
    private var runtime: NetworkNodeRuntime?
    private var currentTarget: NodeTarget?
    private let encoder = CaptureEncoder()
    private var previousState: NodeRuntimeState?
    private var transitionGeneration = 0

    func start() async {
        guard discovery == nil else { return }
        let granted = await AVCaptureDevice.requestAccess(for: .video)
        cameraGranted = granted
        guard granted else {
            lastError = "camera permission denied"
            appLog.error("model: camera permission denied")
            return
        }

        encoder.onCounters = { [weak self] captured in
            Task { @MainActor in self?.framesCaptured = captured }
        }
        encoder.onError = { [weak self] message in
            Task { @MainActor in self?.lastError = message }
        }

        let discovery = DiscoveryClient()
        self.discovery = discovery
        discovery.onResolved = { [weak self] host, port in
            Task { @MainActor in await self?.connect(host: host, port: port) }
        }
        discovery.onLost = { [weak self] in
            Task { @MainActor in await self?.coordinatorLost() }
        }
        discovery.start()
    }

    private func connect(host: String, port: Int) async {
        let target = NodeTarget(host: host, port: port)
        guard target != currentTarget || runtime == nil else { return }
        transitionGeneration += 1
        let generation = transitionGeneration
        let previousRuntime = runtime
        currentTarget = nil
        if let previousRuntime {
            await previousRuntime.stop()
            guard generation == transitionGeneration else { return }
            if runtime === previousRuntime {
                runtime = nil
            }
        }

        let deviceID = UIDevice.current.identifierForVendor?.uuidString ?? "unknown-device"
        let runtime = NetworkNodeRuntime(
            target: target,
            identity: NodeIdentity(
                nodeID: deviceID,
                model: UIDevice.current.model,
                camera: "rear-ultra-wide"
            ),
            callbacks: NodeRuntimeCallbacks(
                onStartCapture: { [encoder] in try await encoder.start() },
                onStopCapture: { [encoder] in await encoder.stop() },
                onStateChange: { [weak self] snapshot in
                    Task { @MainActor in
                        guard self?.transitionGeneration == generation else { return }
                        self?.apply(snapshot)
                    }
                }
            )
        )
        guard generation == transitionGeneration else { return }
        self.runtime = runtime
        currentTarget = target
        encoder.onEncodedSample = { [weak runtime, weak self] ptsNs, keyframe, codecConfigID, data in
            runtime?.submitVideoSample(
                sourceTimestampNs: ptsNs,
                keyframe: keyframe,
                codecConfigId: codecConfigID,
                payload: data
            )
            Task { @MainActor in self?.samplesEncoded += 1 }
        }
        appLog.info("model: starting gRPC runtime at \(host):\(port), device=\(deviceID)")
        await runtime.start()
        guard generation == transitionGeneration else {
            await runtime.stop()
            return
        }
    }

    private func coordinatorLost() async {
        transitionGeneration += 1
        let generation = transitionGeneration
        currentTarget = nil
        let lostRuntime = runtime
        if let lostRuntime {
            await lostRuntime.stop()
            guard generation == transitionGeneration else { return }
            if runtime === lostRuntime {
                runtime = nil
            }
        }
        guard generation == transitionGeneration else { return }
        encoder.onEncodedSample = nil
        clientState = .discovering
    }

    private func apply(_ snapshot: NodeRuntimeSnapshot) {
        if case .reconnecting = snapshot.state, previousState != snapshot.state {
            reconnectCount += 1
        }
        previousState = snapshot.state
        clientState = .runtime(snapshot.state)
        samplesSent = snapshot.samplesSent
        epoch = snapshot.epoch
        drops = snapshot.drops
        sequence = snapshot.lastSequence
        if case .error(let message) = snapshot.state { lastError = message }
    }
}
