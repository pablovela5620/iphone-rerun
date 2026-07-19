import Foundation
import GRPCCore
import GRPCNIOTransportHTTP2
import LocalRecorder
import SensorProto
import Synchronization

public struct NodeTarget: Sendable, Equatable {
    public var host: String
    public var port: Int

    public init(host: String, port: Int) {
        self.host = host
        self.port = port
    }
}

public struct NodeIdentity: Sendable, Equatable {
    public var nodeID: String
    public var model: String
    public var camera: String

    public init(nodeID: String, model: String, camera: String) {
        self.nodeID = nodeID
        self.model = model
        self.camera = camera
    }
}

public enum NodeRuntimeState: Sendable, Equatable {
    case connecting
    case ready
    case streaming
    case reconnecting(delay: Double)
    case error(String)
}

public enum NodeThermalState: Sendable, Equatable {
    case nominal, fair, serious, critical

    var protobuf: IphoneRerun_V1_ThermalState {
        switch self {
        case .nominal: .nominal
        case .fair: .fair
        case .serious: .serious
        case .critical: .critical
        }
    }
}

public struct NodeRuntimeSnapshot: Sendable, Equatable {
    public var state: NodeRuntimeState
    public var samplesSent: UInt64
    public var drops: UInt64
    public var epoch: UInt64
    public var lastSequence: UInt64
    public var poseDrops: UInt64
    public var poseLastSequence: UInt64

    public init(
        state: NodeRuntimeState,
        samplesSent: UInt64,
        drops: UInt64,
        epoch: UInt64,
        lastSequence: UInt64,
        poseDrops: UInt64 = 0,
        poseLastSequence: UInt64 = 0
    ) {
        self.state = state
        self.samplesSent = samplesSent
        self.drops = drops
        self.epoch = epoch
        self.lastSequence = lastSequence
        self.poseDrops = poseDrops
        self.poseLastSequence = poseLastSequence
    }
}

public struct NodeRuntimeCallbacks: Sendable {
    public var onStartCapture: @Sendable () async throws -> Void
    public var onStopCapture: @Sendable () async -> Void
    public var onStateChange: @Sendable (NodeRuntimeSnapshot) -> Void
    public var onConfigurationChange: @Sendable (IphoneRerun_V1_AppliedConfiguration) async -> Void
    public var onRequestKeyframe: @Sendable () -> Void
    public var onProvideCalibration: @Sendable () async -> [IphoneRerun_V1_CameraCalibration]

    public init(
        onStartCapture: @escaping @Sendable () async throws -> Void = {},
        onStopCapture: @escaping @Sendable () async -> Void = {},
        onStateChange: @escaping @Sendable (NodeRuntimeSnapshot) -> Void = { _ in },
        onConfigurationChange: @escaping @Sendable (
            IphoneRerun_V1_AppliedConfiguration
        ) async -> Void = { _ in },
        onRequestKeyframe: @escaping @Sendable () -> Void = {},
        onProvideCalibration: @escaping @Sendable () async -> [IphoneRerun_V1_CameraCalibration] = { [] }
    ) {
        self.onStartCapture = onStartCapture
        self.onStopCapture = onStopCapture
        self.onStateChange = onStateChange
        self.onConfigurationChange = onConfigurationChange
        self.onRequestKeyframe = onRequestKeyframe
        self.onProvideCalibration = onProvideCalibration
    }
}

struct RuntimeMetrics: ~Copyable {
    var samplesSent: UInt64 = 0
    var lastCaptureToSendNs: Int64 = 0
    var lastError = ""
    var epochStartedNs: Int64 = 0
    var lastLiveSubmitNs: Int64 = 0
}

struct RuntimeHealth: ~Copyable {
    var thermalState: NodeThermalState = .nominal
    var batteryLevel: Float = -1
}

struct SenderTeardownResult {
    let streamID: String
    let discardedDrops: UInt64
    let sender: SenderTeardown
}

private enum NodeRuntimeError: Error, CustomStringConvertible {
    case connectionEnded
    case expectedWelcome
    case versionMismatch(String)

    var description: String {
        switch self {
        case .connectionEnded: "control RPC ended"
        case .expectedWelcome: "coordinator did not send Welcome first"
        case .versionMismatch(let message): message
        }
    }
}

/// Owns the node's single gRPC channel and coordinator-authorized lifecycle.
public actor NodeRuntime<Transport: ClientTransport> {
    public static var defaultVideoCapacity: Int { 60 }
    public static var defaultPoseCapacity: Int { 60 }
    public static var defaultImuCapacity: Int { 512 }
    public static var poseStreamID: String { NodeRuntimeStream.pose }
    public static var imuStreamID: String { NodeRuntimeStream.imu }
    public static var depthStreamID: String { NodeRuntimeStream.depth }
    public static var confidenceStreamID: String { NodeRuntimeStream.confidence }

    /// Logical identities of all advertised video streams, in capability order.
    public nonisolated let videoStreamIDs: [String]
    /// The first advertised video stream, used by ARKit capture submission.
    public nonisolated let primaryVideoStreamID: String
    /// Advertised depth stream for this capture mode.
    public nonisolated let activeDepthStreamID: String
    /// Advertised pose stream for this capture mode.
    public nonisolated let activePoseStreamID: String

    let identity: NodeIdentity
    private let capabilities: NodeCapabilities
    let callbacks: NodeRuntimeCallbacks
    private let epochStore: any EpochStore
    private let transportFactory: @Sendable () async throws -> Transport
    private let videoCapacity: Int
    private let poseCapacity: Int
    private let imuCapacity: Int
    private let statusInterval: Duration
    private let slowRetryDelay: Double
    let captureState: Mutex<CaptureState<Transport>>
    let captureSubmissionBarrier = CaptureSubmissionBarrier()
    let metrics = Mutex(RuntimeMetrics())
    let health = Mutex(RuntimeHealth())
    let recordingStorageRoot: URL?
    private let recordingDefaults: UserDefaults?

    var state: NodeRuntimeState = .connecting
    var sessionID = ""
    var epoch: UInt64 = 0
    var streaming = false
    private var stopping = false
    private var captureGeneration: UInt64 = 0
    private var captureStartTask: Task<Void, Error>?
    var calibrationTask: Task<Void, Never>?
    var welcomed = false
    var appliedConfiguration: IphoneRerun_V1_AppliedConfiguration
    private var backoff: BackoffSchedule
    let transferBackoff: BackoffSchedule
    let transferAttemptLimit: Int
    private var client: GRPCClient<Transport>?
    private var lifecycleTask: Task<Void, Never>?
    private var connectionRunner: Task<Void, Error>?
    var controlContinuation: AsyncStream<IphoneRerun_V1_NodeMessage>.Continuation?
    var transferTask: Task<Void, Never>?
    var inFlightTransferSegmentURL: URL?
    var recorder: RecorderActor?
    nonisolated(unsafe) var recorderIngress: RecorderIngress?

    public init(
        identity: NodeIdentity,
        capabilities: NodeCapabilities? = nil,
        videoCapacity: Int = NodeRuntime.defaultVideoCapacity,
        poseCapacity: Int = NodeRuntime.defaultPoseCapacity,
        imuCapacity: Int = NodeRuntime.defaultImuCapacity,
        statusInterval: Duration = .seconds(1),
        slowRetryDelay: Double = 30,
        backoff: BackoffSchedule = BackoffSchedule(),
        transferBackoff: BackoffSchedule = BackoffSchedule(base: 1, cap: 8),
        transferAttemptLimit: Int = 5,
        epochStore: (any EpochStore)? = nil,
        callbacks: NodeRuntimeCallbacks = NodeRuntimeCallbacks(),
        recordingStorageRoot: URL? = nil,
        recordingDefaults: UserDefaults? = nil,
        transportFactory: @escaping @Sendable () async throws -> Transport
    ) {
        precondition(transferAttemptLimit > 0, "transferAttemptLimit must be positive")
        self.identity = identity
        let defaultCapabilities = NodeCapabilities(streams: [
            NodeStreamCapability(streamID: NodeRuntimeStream.videoUltraWide, supported: true),
            NodeStreamCapability(
                streamID: Self.poseStreamID,
                supported: identity.camera == "arkit-rgb",
                detail: identity.camera == "arkit-rgb" ? "" : "requires ARKit capture mode"
            ),
        ])
        let resolvedCapabilities = capabilities ?? defaultCapabilities
        let videoStreamIDs = resolvedCapabilities.videoStreamIDs
        let primaryVideoStreamID = videoStreamIDs.first ?? NodeRuntimeStream.videoUltraWide
        let supportedPoseStreams = resolvedCapabilities.streams.filter {
            $0.supported && $0.streamID.hasPrefix(NodeRuntimeStream.posePrefix)
        }
        precondition(
            supportedPoseStreams.count <= 1,
            "capture mode advertised multiple supported pose streams"
        )
        let activePoseStreamID = supportedPoseStreams.first?.streamID
            ?? (identity.camera == "rear-dual" ? NodeRuntimeStream.poseMotion : NodeRuntimeStream.pose)
        let supportedDepthStreams = resolvedCapabilities.streams.filter {
            $0.supported && $0.streamID.hasPrefix(NodeRuntimeStream.depthPrefix)
        }
        precondition(
            supportedDepthStreams.count <= 1,
            "capture mode advertised multiple supported depth streams"
        )
        let activeDepthStreamID = supportedDepthStreams.first?.streamID
            ?? NodeRuntimeStream.depth
        self.capabilities = resolvedCapabilities
        self.appliedConfiguration = resolvedCapabilities.initialAppliedConfiguration()
        self.videoStreamIDs = videoStreamIDs
        self.primaryVideoStreamID = primaryVideoStreamID
        self.activeDepthStreamID = activeDepthStreamID
        self.activePoseStreamID = activePoseStreamID
        self.videoCapacity = videoCapacity
        self.poseCapacity = poseCapacity
        self.imuCapacity = imuCapacity
        self.statusInterval = statusInterval
        self.slowRetryDelay = slowRetryDelay
        self.backoff = backoff
        self.transferBackoff = transferBackoff
        self.transferAttemptLimit = transferAttemptLimit
        self.epochStore = epochStore ?? UserDefaultsEpochStore(
            key: "StreamCore.lastUsedEpoch.\(identity.nodeID)",
            migratingLegacyKeys: [
                NodeRuntimeStream.videoWide,
                NodeRuntimeStream.videoUltraWide,
            ].map {
                "StreamCore.lastUsedEpoch.\(identity.nodeID).\($0)"
            }
        )
        self.callbacks = callbacks
        self.recordingStorageRoot = recordingStorageRoot
        self.recordingDefaults = recordingDefaults
        self.transportFactory = transportFactory
        let videoChannels = Dictionary(uniqueKeysWithValues: videoStreamIDs.map { streamID in
            (streamID, StreamChannel<IphoneRerun_V1_VideoSample, Transport>(
                streamID: streamID,
                capacity: videoCapacity,
                rpc: { coordinator, producer in
                    _ = try await coordinator.streamVideo(requestProducer: producer)
                }
            ))
        })
        let poseChannel = StreamChannel<IphoneRerun_V1_PoseSample, Transport>(
            streamID: activePoseStreamID,
            capacity: poseCapacity,
            rpc: { coordinator, producer in
                _ = try await coordinator.streamPoses(requestProducer: producer)
            }
        )
        let imuChannel = StreamChannel<IphoneRerun_V1_ImuSample, Transport>(
            streamID: Self.imuStreamID,
            capacity: imuCapacity,
            rpc: { coordinator, producer in
                _ = try await coordinator.streamImu(requestProducer: producer)
            }
        )
        let depthChannel = StreamChannel<IphoneRerun_V1_DepthSample, Transport>(
            streamID: activeDepthStreamID,
            capacity: poseCapacity,
            rpc: { coordinator, producer in
                _ = try await coordinator.streamDepth(requestProducer: producer)
            }
        )
        let confidenceChannel = StreamChannel<IphoneRerun_V1_ConfidenceSample, Transport>(
            streamID: Self.confidenceStreamID,
            capacity: poseCapacity,
            rpc: { coordinator, producer in
                _ = try await coordinator.streamConfidence(requestProducer: producer)
            }
        )
        self.captureState = Mutex(CaptureState(
            nodeID: identity.nodeID,
            videoChannels: videoChannels,
            poseChannel: poseChannel,
            imuChannel: imuChannel,
            depthChannel: depthChannel,
            confidenceChannel: confidenceChannel
        ))
    }

    public func start() {
        guard lifecycleTask == nil else { return }
        stopping = false
        transition(to: .connecting)
        lifecycleTask = Task { await self.connectionLoop() }
    }

    public func appliedConfigurationSnapshot() -> IphoneRerun_V1_AppliedConfiguration {
        appliedConfiguration
    }

    public func stop() async {
        guard !stopping else {
            _ = await lifecycleTask?.result
            transferTask?.cancel()
            _ = await transferTask?.result
            transferTask = nil
            return
        }
        stopping = true
        let lifecycleTask = lifecycleTask
        lifecycleTask?.cancel()
        connectionRunner?.cancel()
        controlContinuation?.finish()
        client?.beginGracefulShutdown()
        await stopStreamingIfNeeded(countDiscardedAsDrops: true)
        _ = await lifecycleTask?.result
        self.lifecycleTask = nil
        transferTask?.cancel()
        _ = await transferTask?.result
        transferTask = nil
        connectionRunner = nil
        client = nil
    }

    public func snapshot() -> NodeRuntimeSnapshot {
        makeSnapshot()
    }

    public nonisolated func updateHealth(
        thermalState: NodeThermalState,
        batteryLevel: Float
    ) {
        health.withLock {
            $0.thermalState = thermalState
            $0.batteryLevel = (0...1).contains(batteryLevel) ? batteryLevel : -1
        }
    }

    private func connectionLoop() async {
        var firstAttempt = true
        while !stopping && !Task.isCancelled {
            if firstAttempt {
                firstAttempt = false
                transition(to: .connecting)
            }
            do {
                let transport = try await transportFactory()
                let client = GRPCClient(transport: transport)
                self.client = client
                let runner = Task { try await client.runConnections() }
                connectionRunner = runner
                do {
                    try await runControlSession(client: client)
                    if !stopping { throw NodeRuntimeError.connectionEnded }
                } catch {
                    if stopping || Task.isCancelled {
                        client.beginGracefulShutdown()
                        runner.cancel()
                        _ = await runner.result
                        return
                    }
                    await disconnected(error)
                    client.beginGracefulShutdown()
                    _ = await runner.result
                    connectionRunner = nil
                    let versionMismatch = String(describing: error).contains("protocol version mismatch")
                    let delay = versionMismatch ? slowRetryDelay : backoff.nextDelay()
                    if versionMismatch {
                        transition(to: .error(String(describing: error)))
                    } else {
                        transition(to: .reconnecting(delay: delay))
                    }
                    try await Task.sleep(for: .seconds(delay))
                }
            } catch is CancellationError {
                return
            } catch {
                if stopping { return }
                await disconnected(error)
                let delay = backoff.nextDelay()
                transition(to: .reconnecting(delay: delay))
                try? await Task.sleep(for: .seconds(delay))
            }
        }
    }

    private func runControlSession(client: GRPCClient<Transport>) async throws {
        welcomed = false
        let pair = AsyncStream<IphoneRerun_V1_NodeMessage>.makeStream()
        controlContinuation = pair.continuation
        var hello = IphoneRerun_V1_NodeHello()
        hello.protocolVersion = .protocolVersion6
        hello.nodeID = identity.nodeID
        hello.model = identity.model
        hello.camera = identity.camera
        hello.capabilities = capabilities.protobuf
        hello.recording = await recorder?.state().protobuf ?? IphoneRerun_V1_RecordingState()
        var helloMessage = IphoneRerun_V1_NodeMessage()
        helloMessage.hello = hello
        pair.continuation.yield(helloMessage)

        // Counter-bearing UI snapshots ride the same cadence: per-sample
        // callbacks would spawn a Task and take several locks 60x/sec for
        // data the UI reads coarsely. State *transitions* still publish
        // immediately via transition(to:).
        let statusTask = Task {
            while !Task.isCancelled {
                try? await Task.sleep(for: statusInterval)
                if !Task.isCancelled {
                    await self.emitStatus()
                    self.publishSnapshot()
                }
            }
        }
        defer {
            statusTask.cancel()
            pair.continuation.finish()
            controlContinuation = nil
        }

        let coordinator = IphoneRerun_V1_CoordinatorService.Client(wrapping: client)
        try await coordinator.control { writer in
            for await message in pair.stream {
                try await writer.write(message)
            }
        } onResponse: { response in
            for try await message in response.messages {
                try await self.handleCoordinatorMessage(message, client: client)
            }
        }
    }

    private func handleCoordinatorMessage(
        _ message: IphoneRerun_V1_CoordinatorMessage,
        client: GRPCClient<Transport>
    ) async throws {
        switch message.msg {
        case .welcome(let welcome):
            guard !welcomed else { return }
            guard welcome.protocolVersion == .protocolVersion6 else {
                throw NodeRuntimeError.versionMismatch(
                    "protocol version mismatch: node=6 coordinator=\(welcome.protocolVersion.rawValue)"
                )
            }
            welcomed = true
            sessionID = welcome.sessionID
            backoff.reset()
            metrics.withLock { $0.lastError = "" }
            transition(to: .ready)
            startTransfer(client: client)
        case .command(let command):
            guard welcomed else { throw NodeRuntimeError.expectedWelcome }
            await apply(command: command, client: client)
        case .configure(let configure):
            guard welcomed else { throw NodeRuntimeError.expectedWelcome }
            await apply(configure: configure)
        case .timePing(let ping):
            let nodeReceiveNs = NodeClock.nowNanoseconds()
            guard welcomed else { throw NodeRuntimeError.expectedWelcome }
            var pong = IphoneRerun_V1_TimePong()
            pong.pingID = ping.pingID
            pong.coordinatorSendNs = ping.coordinatorSendNs
            pong.nodeReceiveNs = nodeReceiveNs
            pong.nodeSendNs = NodeClock.nowNanoseconds()
            var pongMessage = IphoneRerun_V1_NodeMessage()
            pongMessage.timePong = pong
            controlContinuation?.yield(pongMessage)
        case nil:
            break
        }
    }

    private func apply(configure: IphoneRerun_V1_Configure) async {
        let previous = appliedConfiguration
        var updated = previous
        for request in configure.request.streams {
            guard let index = updated.streams.firstIndex(where: { $0.streamID == request.streamID }) else {
                continue
            }
            let capability = capabilities.capability(for: request.streamID)
            updated.streams[index].supported = capability?.supported ?? false
            updated.streams[index].detail = capability?.detail ?? "unknown stream"
            let isRequiredCaptureStream = videoStreamIDs.contains(request.streamID)
                || request.streamID == activePoseStreamID
            updated.streams[index].enabled = (isRequiredCaptureStream || request.enabled)
                && (capability?.supported ?? false)
            if isRequiredCaptureStream, capability?.supported == true {
                updated.streams[index].detail = "required capture stream; not runtime configurable"
            }
        }
        if !updated.streamEnabled(activeDepthStreamID),
           let confidence = updated.streams.firstIndex(where: { $0.streamID == Self.confidenceStreamID }) {
            updated.streams[confidence].enabled = false
            if updated.streams[confidence].supported {
                updated.streams[confidence].detail = "requires depth/arkit to be enabled"
            }
        }
        let changed = updated != appliedConfiguration
        captureState.withLock { state in
            state.imuEnabled = updated.streamEnabled(Self.imuStreamID)
            state.depthEnabled = updated.streamEnabled(activeDepthStreamID)
            state.confidenceEnabled = state.depthEnabled && updated.streamEnabled(Self.confidenceStreamID)
        }
        if changed { await reconfigureOptionalSenders(from: previous, to: updated) }
        appliedConfiguration = updated
        if changed { await callbacks.onConfigurationChange(updated) }

        var ack = IphoneRerun_V1_ConfigureAck()
        ack.commandID = configure.commandID
        ack.applied = updated
        var message = IphoneRerun_V1_NodeMessage()
        message.configureAck = ack
        controlContinuation?.yield(message)
    }

    private func reconfigureOptionalSenders(
        from previous: IphoneRerun_V1_AppliedConfiguration,
        to updated: IphoneRerun_V1_AppliedConfiguration
    ) async {
        guard streaming, let client else { return }
        let optionalChannels: [(String, StreamChannelID)] = [
            (Self.imuStreamID, .imu),
            (activeDepthStreamID, .depth),
            (Self.confidenceStreamID, .confidence),
        ]
        for (streamID, channelID) in optionalChannels {
            let wasEnabled = previous.streamEnabled(streamID)
            let isEnabled = updated.streamEnabled(streamID)
            if !wasEnabled, isEnabled {
                startSender(client: client, channelID: channelID)
            } else if wasEnabled, !isEnabled,
                      let teardown = captureState.withLock({ state in
                          switch channelID {
                          case .imu: state.imuChannel.replaceQueueForReconfiguration()
                          case .depth: state.depthChannel.replaceQueueForReconfiguration()
                          case .confidence: state.confidenceChannel.replaceQueueForReconfiguration()
                          case .video, .pose: nil
                          }
                      }) {
                teardown.sender.finish()
                teardown.sender.cancel()
                await teardown.sender.waitForResult()
            }
        }
    }

    private func apply(command: IphoneRerun_V1_Command, client: GRPCClient<Transport>) async {
        switch command.type {
        case .start:
            let hadRecorder = recorder != nil
            await startRecorderIfNeeded()
            if recordingStorageRoot != nil, recorder == nil {
                let detail = metrics.withLock { $0.lastError }
                transition(to: .ready)
                sendAck(
                    commandID: command.commandID, state: .ready,
                    error: detail.isEmpty ? "recorder failed to start" : detail
                )
                return
            }
            // The welcome-time transfer scans stored recordings without opening
            // a recorder. Kick again after recorder creation so its live
            // manifest is included in transfer synchronization.
            if !hadRecorder, recorder != nil { startTransfer(client: client) }
            if !streaming {
                let captureAlreadyActive = captureState.withLock { $0.active }
                epoch = epochStore.next()
                metrics.withLock { metrics in
                    metrics.lastCaptureToSendNs = 0
                    metrics.epochStartedNs = NodeClock.nowNanoseconds()
                }
                captureSubmissionBarrier.activate()
                captureState.withLock { state in
                    state.active = true
                    state.poseEnabled = appliedConfiguration.streamEnabled(activePoseStreamID)
                    state.imuEnabled = appliedConfiguration.streamEnabled(Self.imuStreamID)
                    state.depthEnabled = appliedConfiguration.streamEnabled(activeDepthStreamID)
                    state.confidenceEnabled = state.depthEnabled
                        && appliedConfiguration.streamEnabled(Self.confidenceStreamID)
                    state.sessionID = sessionID
                    state.epoch = epoch
                    state.nextPoseCaptureID = 1
                    state.nextCaptureID = 1
                    state.nextImuCaptureID = 1
                    state.resetChannels()
                }
                captureGeneration &+= 1
                let startGeneration = captureGeneration
                let startTask: Task<Void, Error>? = if captureAlreadyActive {
                    nil
                } else {
                    Task { try await callbacks.onStartCapture() }
                }
                captureStartTask = startTask
                do {
                    if let startTask { try await startTask.value }
                } catch {
                    if captureGeneration != startGeneration || stopping { return }
                    captureStartTask = nil
                    captureSubmissionBarrier.stopAndWait()
                    let teardowns = captureState.withLock { state in
                        state.active = false
                        return state.detachAllChannels(countDiscardedAsDrops: false)
                    }
                    teardowns.forEach { $0.sender.finish() }
                    let message = String(describing: error)
                    metrics.withLock { $0.lastError = message }
                    await recorderIngress?.close()
                    await recorder?.finish()
                    transferTask?.cancel()
                    _ = await transferTask?.result
                    transferTask = nil
                    recorder = nil
                    recorderIngress = nil
                    recordingDefaults?.removeObject(forKey: recordingDefaultsKey)
                    transition(to: .ready)
                    sendAck(commandID: command.commandID, state: .ready, error: message)
                    return
                }
                guard captureGeneration == startGeneration, !stopping,
                      captureState.withLock({ $0.active }) else { return }
                captureStartTask = nil
                streaming = true
                for streamID in videoStreamIDs {
                    startSender(client: client, channelID: .video(streamID))
                }
                if appliedConfiguration.streamEnabled(activePoseStreamID) {
                    startSender(client: client, channelID: .pose)
                }
                if appliedConfiguration.streamEnabled(Self.imuStreamID) {
                    startSender(client: client, channelID: .imu)
                }
                if appliedConfiguration.streamEnabled(activeDepthStreamID) {
                    startSender(client: client, channelID: .depth)
                    if appliedConfiguration.streamEnabled(Self.confidenceStreamID) {
                        startSender(client: client, channelID: .confidence)
                    }
                }
                transition(to: .streaming)
            }
            sendAck(commandID: command.commandID, state: .streaming)
            // Report after EVERY streaming ack, not just a fresh epoch: an
            // idempotent START (e.g. issued by a coordinator that restarted
            // mid-capture) reaches a session that has never seen the rig.
            // The coordinator dedupes identical epoch-scoped reports.
            startCalibrationReporting()
        case .stop:
            await stopStreamingIfNeeded(countDiscardedAsDrops: true)
            await recorderIngress?.close()
            await recorder?.finish()
            let activeTransfer = transferTask
            activeTransfer?.cancel()
            _ = await activeTransfer?.result
            transferTask = nil
            let finalManifest: RecordingManifest? = if let recorder {
                await recorder.currentManifest()
            } else {
                nil
            }
            if let recorder { try? await transfer(recorder: recorder, client: client) }
            recorder = nil
            recorderIngress = nil
            if finalManifest?.complete == true {
                recordingDefaults?.removeObject(forKey: recordingDefaultsKey)
            }
            transition(to: .ready)
            sendAck(commandID: command.commandID, state: .ready)
        case .deleteRecordings:
            do {
                try await deleteStoredRecordings()
                sendAck(commandID: command.commandID, state: currentProtobufState)
            } catch {
                sendAck(
                    commandID: command.commandID,
                    state: currentProtobufState,
                    error: String(describing: error)
                )
            }
        case .unspecified, .UNRECOGNIZED:
            sendAck(commandID: command.commandID, state: streaming ? .streaming : .ready, error: "unsupported command")
        }
    }

    private func startSender(client: GRPCClient<Transport>, channelID: StreamChannelID) {
        captureState.withLock { state in
            switch channelID {
            case .video(let streamID):
                guard let channel = state.videoChannels[streamID] else { return }
                startChannelSender(client: client, channel: channel) { queued in
                    var sample = queued
                    let now = NodeClock.nowNanoseconds()
                    sample.sendTimestampNs = max(now, sample.identity.sourceTimestampNs)
                    let latency = max(0, sample.sendTimestampNs - sample.identity.sourceTimestampNs)
                    channel.recordSentSequence(sample.identity.sequence)
                    self.metrics.withLock { $0.lastCaptureToSendNs = latency }
                    return (sample, { self.metrics.withLock { $0.samplesSent += 1 } })
                }
            case .pose:
                startIdentitySender(client: client, channel: state.poseChannel) { $0.identity }
            case .imu:
                startIdentitySender(client: client, channel: state.imuChannel) { $0.identity }
            case .depth:
                startIdentitySender(client: client, channel: state.depthChannel) { $0.identity }
            case .confidence:
                startIdentitySender(client: client, channel: state.confidenceChannel) { $0.identity }
            }
        }
    }

    private func startIdentitySender<Sample: Sendable>(
        client: GRPCClient<Transport>,
        channel: StreamChannel<Sample, Transport>,
        identity: @escaping @Sendable (Sample) -> IphoneRerun_V1_SampleIdentity
    ) {
        startChannelSender(client: client, channel: channel) { sample in
            channel.recordSentSequence(identity(sample).sequence)
            return (sample, {})
        }
    }

    private func startChannelSender<Sample: Sendable>(
        client: GRPCClient<Transport>,
        channel: StreamChannel<Sample, Transport>,
        prepareSample: @escaping @Sendable (Sample) -> (Sample, @Sendable () -> Void)
    ) {
        channel.senderTask?.cancel()
        guard let queue = channel.queue else { return }
        channel.senderTask = Task {
            let coordinator = IphoneRerun_V1_CoordinatorService.Client(wrapping: client)
            do {
                try await channel.rpc(coordinator) { writer in
                    while let queued = await queue.next() {
                        if Task.isCancelled { return }
                        let (sample, didWrite) = prepareSample(queued)
                        try await writer.write(sample)
                        didWrite()
                    }
                }
            } catch {
                if self.streaming && !self.stopping { self.senderFailed(error) }
            }
        }
    }

    private func senderFailed(_ error: Error) {
        metrics.withLock { $0.lastError = String(describing: error) }
        connectionRunner?.cancel()
    }

    private func stopStreamingIfNeeded(countDiscardedAsDrops: Bool) async {
        let captureActive = captureState.withLock { $0.active }
        guard streaming || captureStartTask != nil || captureActive else { return }
        captureGeneration &+= 1
        let startTask = captureStartTask
        captureStartTask = nil
        startTask?.cancel()
        _ = await startTask?.result
        let calibrationTask = calibrationTask
        self.calibrationTask = nil
        calibrationTask?.cancel()
        _ = await calibrationTask?.result
        streaming = false
        captureState.withLock { $0.active = false }
        captureSubmissionBarrier.stopAndWait()
        let teardowns = captureState.withLock { state in
            state.active = false
            return state.detachAllChannels(countDiscardedAsDrops: countDiscardedAsDrops)
        }
        for teardown in teardowns { teardown.sender.finish() }
        for teardown in teardowns { teardown.sender.cancel() }
        for teardown in teardowns { await teardown.sender.waitForResult() }
        await callbacks.onStopCapture()
    }

    private func disconnected(_ error: Error) async {
        let activeTransfer = transferTask
        activeTransfer?.cancel()
        _ = await activeTransfer?.result
        transferTask = nil
        metrics.withLock { $0.lastError = String(describing: error) }
        if recorder != nil {
            await stopLiveSendersPreservingCapture()
        } else {
            await stopStreamingIfNeeded(countDiscardedAsDrops: true)
        }
        welcomed = false
        controlContinuation?.finish()
        controlContinuation = nil
    }

    private func sendAck(
        commandID: String,
        state: IphoneRerun_V1_NodeState,
        error: String = ""
    ) {
        var ack = IphoneRerun_V1_CommandAck()
        ack.commandID = commandID
        ack.appliedState = state
        ack.error = error
        var message = IphoneRerun_V1_NodeMessage()
        message.ack = ack
        controlContinuation?.yield(message)
    }

    private var recordingDefaultsKey: String { "StreamCore.activeRecording.\(identity.nodeID)" }

    private var currentProtobufState: IphoneRerun_V1_NodeState {
        if streaming { return .streaming }
        if case .error = state { return .error }
        return .ready
    }

    private func deleteStoredRecordings() async throws {
        guard let root = recordingStorageRoot,
              FileManager.default.fileExists(atPath: root.path) else { return }
        let activeDirectory = await recorder?.directory.standardizedFileURL
        let protectedSegment = inFlightTransferSegmentURL?.standardizedFileURL
        let entries = try FileManager.default.contentsOfDirectory(
            at: root,
            includingPropertiesForKeys: [.isDirectoryKey]
        )
        for entry in entries {
            let standardizedEntry = entry.standardizedFileURL
            if standardizedEntry == activeDirectory { continue }
            if protectedSegment?.deletingLastPathComponent() == standardizedEntry {
                let recordingFiles = try FileManager.default.contentsOfDirectory(
                    at: entry,
                    includingPropertiesForKeys: nil
                )
                for file in recordingFiles
                where file.standardizedFileURL != protectedSegment {
                    try FileManager.default.removeItem(at: file)
                }
            } else {
                try FileManager.default.removeItem(at: entry)
            }
        }
        if activeDirectory == nil {
            recordingDefaults?.removeObject(forKey: recordingDefaultsKey)
        }
    }

    private func startRecorderIfNeeded() async {
        guard recorder == nil, let root = recordingStorageRoot else { return }
        do {
            let id = recordingDefaults?.string(forKey: recordingDefaultsKey)
                ?? UUID().uuidString.lowercased()
            recordingDefaults?.set(id, forKey: recordingDefaultsKey)
            let value = try RecorderActor(
                storageRoot: root, recordingID: id, nodeID: identity.nodeID,
                appliedConfiguration: (try? appliedConfiguration.jsonString()) ?? "{}",
                capabilities: "{}", clockID: NodeClock.clockDomainID,
                configuration: RecorderConfiguration(requestKeyframe: callbacks.onRequestKeyframe)
            )
            try await value.start()
            recorder = value
            recorderIngress = RecorderIngress(recorder: value)
        } catch {
            metrics.withLock { $0.lastError = "recorder: \(error)" }
        }
    }

    private func stopLiveSendersPreservingCapture() async {
        guard streaming else { return }
        streaming = false
        let teardowns = captureState.withLock { state in
            // Keep per-stream sequences alive while the recorder continues
            // through a transient control disconnect. Finished live queues
            // reject new enqueues until the reconnect starts a new epoch.
            state.stopSendersPreservingVideoQueues()
        }
        teardowns.forEach { $0.finish() }
        teardowns.forEach { $0.cancel() }
        for teardown in teardowns { await teardown.waitForResult() }
    }

    nonisolated func currentTransferMetrics() -> LiveTransferMetrics {
        let (active, depth) = captureState.withLock { state in
            (state.active, state.videoChannels.values.reduce(0) { $0 + ($1.queue?.count ?? 0) })
        }
        // With capture stopped there is no live path to protect, and the
        // frozen last-submit timestamp would otherwise pause the stop-time
        // transfer forever.
        guard active else { return LiveTransferMetrics() }
        let last = metrics.withLock { $0.lastLiveSubmitNs }
        let age = last == 0 ? 0 : UInt64(max(0, NodeClock.nowNanoseconds() - last))
        return LiveTransferMetrics(oldestLiveAgeNs: age, videoQueueDepth: depth)
    }
}

extension NodeRuntime where Transport == HTTP2ClientTransport.Posix {
    public init(
        target: NodeTarget,
        identity: NodeIdentity,
        capabilities: NodeCapabilities? = nil,
        videoCapacity: Int = NodeRuntime.defaultVideoCapacity,
        poseCapacity: Int = NodeRuntime.defaultPoseCapacity,
        epochStore: (any EpochStore)? = nil,
        callbacks: NodeRuntimeCallbacks = NodeRuntimeCallbacks()
    ) {
        self.init(
            identity: identity,
            capabilities: capabilities,
            videoCapacity: videoCapacity,
            poseCapacity: poseCapacity,
            epochStore: epochStore,
            callbacks: callbacks,
            recordingStorageRoot: FileManager.default.urls(
                for: .applicationSupportDirectory, in: .userDomainMask
            )[0].appendingPathComponent("recordings", isDirectory: true),
            recordingDefaults: .standard
        ) {
            try HTTP2ClientTransport.Posix(
                target: .dns(host: target.host, port: target.port),
                transportSecurity: .plaintext
            )
        }
    }
}

public typealias NetworkNodeRuntime = NodeRuntime<HTTP2ClientTransport.Posix>
