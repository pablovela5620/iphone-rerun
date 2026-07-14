import Foundation
import GRPCCore
import GRPCNIOTransportHTTP2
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

    public init(
        onStartCapture: @escaping @Sendable () async throws -> Void = {},
        onStopCapture: @escaping @Sendable () async -> Void = {},
        onStateChange: @escaping @Sendable (NodeRuntimeSnapshot) -> Void = { _ in }
    ) {
        self.onStartCapture = onStartCapture
        self.onStopCapture = onStopCapture
        self.onStateChange = onStateChange
    }
}

private struct CaptureState: ~Copyable {
    var active = false
    var nodeID = ""
    var sessionID = ""
    var epoch: UInt64 = 0
    var nextVideoSequence: UInt64 = 1
    var nextPoseSequence: UInt64 = 1
    var nextCaptureID: UInt64 = 1
    var videoQueue: BoundedSampleQueue<IphoneRerun_V1_VideoSample>?
    var poseQueue: BoundedSampleQueue<IphoneRerun_V1_PoseSample>?
}

private struct RuntimeMetrics: ~Copyable {
    var samplesSent: UInt64 = 0
    var discardedDrops: UInt64 = 0
    var poseDiscardedDrops: UInt64 = 0
    var lastSequence: UInt64 = 0
    var poseLastSequence: UInt64 = 0
    var lastCaptureToSendNs: Int64 = 0
    var lastError = ""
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
    public static var poseStreamID: String { "pose/arkit" }

    /// Logical identity of this node's video stream, named for the camera
    /// that actually captures it (e.g. "video/ultrawide", "video/wide").
    public let videoStreamID: String

    private let identity: NodeIdentity
    private let callbacks: NodeRuntimeCallbacks
    private let epochStore: any EpochStore
    private let transportFactory: @Sendable () async throws -> Transport
    private let videoCapacity: Int
    private let poseCapacity: Int
    private let statusInterval: Duration
    private let slowRetryDelay: Double
    private let captureState: Mutex<CaptureState>
    private let metrics = Mutex(RuntimeMetrics())

    private var state: NodeRuntimeState = .connecting
    private var sessionID = ""
    private var epoch: UInt64 = 0
    private var streaming = false
    private var stopping = false
    private var welcomed = false
    private var backoff: BackoffSchedule
    private var client: GRPCClient<Transport>?
    private var lifecycleTask: Task<Void, Never>?
    private var connectionRunner: Task<Void, Error>?
    private var videoTask: Task<Void, Never>?
    private var poseTask: Task<Void, Never>?
    private var controlContinuation: AsyncStream<IphoneRerun_V1_NodeMessage>.Continuation?

    public init(
        identity: NodeIdentity,
        videoStreamID: String = "video/ultrawide",
        videoCapacity: Int = NodeRuntime.defaultVideoCapacity,
        poseCapacity: Int = NodeRuntime.defaultPoseCapacity,
        statusInterval: Duration = .seconds(1),
        slowRetryDelay: Double = 30,
        backoff: BackoffSchedule = BackoffSchedule(),
        epochStore: (any EpochStore)? = nil,
        callbacks: NodeRuntimeCallbacks = NodeRuntimeCallbacks(),
        transportFactory: @escaping @Sendable () async throws -> Transport
    ) {
        self.identity = identity
        self.videoStreamID = videoStreamID
        self.videoCapacity = videoCapacity
        self.poseCapacity = poseCapacity
        self.statusInterval = statusInterval
        self.slowRetryDelay = slowRetryDelay
        self.backoff = backoff
        self.epochStore = epochStore ?? UserDefaultsEpochStore(
            key: "StreamCore.lastUsedEpoch.\(identity.nodeID).\(videoStreamID)"
        )
        self.callbacks = callbacks
        self.transportFactory = transportFactory
        self.captureState = Mutex(CaptureState(nodeID: identity.nodeID))
    }

    public func start() {
        guard lifecycleTask == nil else { return }
        stopping = false
        transition(to: .connecting)
        lifecycleTask = Task { await self.connectionLoop() }
    }

    public func stop() async {
        guard !stopping else {
            _ = await lifecycleTask?.result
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
        connectionRunner = nil
        videoTask = nil
        poseTask = nil
        client = nil
    }

    public func snapshot() -> NodeRuntimeSnapshot {
        makeSnapshot()
    }

    /// Accepts a captured access unit synchronously; capture never waits on I/O.
    public nonisolated func submitVideoSample(
        sourceTimestampNs: Int64,
        keyframe: Bool,
        codecConfigId: UInt32,
        payload: Data
    ) {
        captureState.withLock { state in
            guard state.active, let queue = state.videoQueue else { return }
            let sequence = state.nextVideoSequence
            let captureID = state.nextCaptureID
            state.nextVideoSequence += 1
            state.nextCaptureID += 1

            var identity = IphoneRerun_V1_SampleIdentity()
            identity.nodeID = state.nodeID
            identity.streamID = videoStreamID
            identity.sessionID = state.sessionID
            identity.streamEpoch = state.epoch
            identity.sequence = sequence
            identity.captureID = captureID
            identity.sourceTimestampNs = sourceTimestampNs
            identity.clockDomainID = NodeClock.clockDomainID

            var sample = IphoneRerun_V1_VideoSample()
            sample.identity = identity
            sample.keyframe = keyframe
            sample.codecConfigID = codecConfigId
            sample.payload = payload
            queue.enqueue(sample)
        }
    }

    /// Enqueues video and pose from one ARFrame with one shared capture id.
    /// Each logical stream advances and drops independently.
    public nonisolated func submitArkitFrame(
        sourceTimestampNs: Int64,
        keyframe: Bool,
        codecConfigId: UInt32,
        payload: Data,
        pose: IphoneRerun_V1_CameraPose,
        intrinsics: IphoneRerun_V1_CameraIntrinsics
    ) {
        captureState.withLock { state in
            guard state.active,
                  let videoQueue = state.videoQueue,
                  let poseQueue = state.poseQueue else { return }
            let captureID = state.nextCaptureID
            let videoSequence = state.nextVideoSequence
            let poseSequence = state.nextPoseSequence
            state.nextCaptureID += 1
            state.nextVideoSequence += 1
            state.nextPoseSequence += 1

            let videoIdentity = Self.sampleIdentity(
                state: state,
                streamID: videoStreamID,
                sequence: videoSequence,
                captureID: captureID,
                sourceTimestampNs: sourceTimestampNs
            )
            var video = IphoneRerun_V1_VideoSample()
            video.identity = videoIdentity
            video.keyframe = keyframe
            video.codecConfigID = codecConfigId
            video.payload = payload

            var poseIdentity = videoIdentity
            poseIdentity.streamID = Self.poseStreamID
            poseIdentity.sequence = poseSequence
            var poseSample = IphoneRerun_V1_PoseSample()
            poseSample.identity = poseIdentity
            poseSample.pose = pose
            poseSample.intrinsics = intrinsics

            videoQueue.enqueue(video)
            poseQueue.enqueue(poseSample)
        }
    }

    private nonisolated static func sampleIdentity(
        state: borrowing CaptureState,
        streamID: String,
        sequence: UInt64,
        captureID: UInt64,
        sourceTimestampNs: Int64
    ) -> IphoneRerun_V1_SampleIdentity {
        var identity = IphoneRerun_V1_SampleIdentity()
        identity.nodeID = state.nodeID
        identity.streamID = streamID
        identity.sessionID = state.sessionID
        identity.streamEpoch = state.epoch
        identity.sequence = sequence
        identity.captureID = captureID
        identity.sourceTimestampNs = sourceTimestampNs
        identity.clockDomainID = NodeClock.clockDomainID
        return identity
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
        hello.protocolVersion = .protocolVersion2
        hello.nodeID = identity.nodeID
        hello.model = identity.model
        hello.camera = identity.camera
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
                    self.emitStatus()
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
            guard welcome.protocolVersion == .protocolVersion2 else {
                throw NodeRuntimeError.versionMismatch(
                    "protocol version mismatch: node=2 coordinator=\(welcome.protocolVersion.rawValue)"
                )
            }
            welcomed = true
            sessionID = welcome.sessionID
            backoff.reset()
            metrics.withLock { $0.lastError = "" }
            transition(to: .ready)
        case .command(let command):
            guard welcomed else { throw NodeRuntimeError.expectedWelcome }
            await apply(command: command, client: client)
        case nil:
            break
        }
    }

    private func apply(command: IphoneRerun_V1_Command, client: GRPCClient<Transport>) async {
        switch command.type {
        case .start:
            if !streaming {
                epoch = epochStore.next()
                let queue = BoundedSampleQueue<IphoneRerun_V1_VideoSample>(capacity: videoCapacity)
                let poseQueue = BoundedSampleQueue<IphoneRerun_V1_PoseSample>(capacity: poseCapacity)
                metrics.withLock { metrics in
                    metrics.lastSequence = 0
                    metrics.lastCaptureToSendNs = 0
                    metrics.discardedDrops = 0
                    metrics.poseDiscardedDrops = 0
                    metrics.poseLastSequence = 0
                }
                captureState.withLock { state in
                    state.active = true
                    state.sessionID = sessionID
                    state.epoch = epoch
                    state.nextVideoSequence = 1
                    state.nextPoseSequence = 1
                    state.nextCaptureID = 1
                    state.videoQueue = queue
                    state.poseQueue = poseQueue
                }
                do {
                    try await callbacks.onStartCapture()
                } catch {
                    captureState.withLock { state in
                        state.active = false
                        state.videoQueue = nil
                        state.poseQueue = nil
                    }
                    queue.finish()
                    poseQueue.finish()
                    let message = String(describing: error)
                    metrics.withLock { $0.lastError = message }
                    transition(to: .ready)
                    sendAck(commandID: command.commandID, state: .ready, error: message)
                    return
                }
                streaming = true
                startVideoSender(client: client, queue: queue)
                if identity.camera == "arkit-rgb" {
                    startPoseSender(client: client, queue: poseQueue)
                }
                transition(to: .streaming)
            }
            sendAck(commandID: command.commandID, state: .streaming)
        case .stop:
            await stopStreamingIfNeeded(countDiscardedAsDrops: true)
            transition(to: .ready)
            sendAck(commandID: command.commandID, state: .ready)
        case .unspecified, .UNRECOGNIZED:
            sendAck(commandID: command.commandID, state: streaming ? .streaming : .ready, error: "unsupported command")
        }
    }

    private func startPoseSender(
        client: GRPCClient<Transport>,
        queue: BoundedSampleQueue<IphoneRerun_V1_PoseSample>
    ) {
        poseTask?.cancel()
        poseTask = startSender(
            client: client,
            queue: queue,
            stream: { coordinator, producer in
                _ = try await coordinator.streamPoses(requestProducer: producer)
            },
            prepareSample: { sample in
                self.metrics.withLock { $0.poseLastSequence = sample.identity.sequence }
                return (sample, {})
            }
        )
    }

    private func startVideoSender(
        client: GRPCClient<Transport>,
        queue: BoundedSampleQueue<IphoneRerun_V1_VideoSample>
    ) {
        videoTask?.cancel()
        videoTask = startSender(
            client: client,
            queue: queue,
            stream: { coordinator, producer in
                _ = try await coordinator.streamVideo(requestProducer: producer)
            },
            prepareSample: { queued in
                var sample = queued
                let now = NodeClock.nowNanoseconds()
                sample.sendTimestampNs = max(now, sample.identity.sourceTimestampNs)
                let latency = max(0, sample.sendTimestampNs - sample.identity.sourceTimestampNs)
                self.metrics.withLock { metrics in
                    metrics.lastSequence = sample.identity.sequence
                    metrics.lastCaptureToSendNs = latency
                }
                return (sample, { self.metrics.withLock { $0.samplesSent += 1 } })
            }
        )
    }

    private func startSender<Sample: Sendable>(
        client: GRPCClient<Transport>,
        queue: BoundedSampleQueue<Sample>,
        stream: @escaping @Sendable (
            IphoneRerun_V1_CoordinatorService.Client<Transport>,
            @escaping @Sendable (RPCWriter<Sample>) async throws -> Void
        ) async throws -> Void,
        prepareSample: @escaping @Sendable (Sample) -> (Sample, @Sendable () -> Void)
    ) -> Task<Void, Never> {
        Task {
            let coordinator = IphoneRerun_V1_CoordinatorService.Client(wrapping: client)
            do {
                try await stream(coordinator) { writer in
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
        guard streaming else { return }
        streaming = false
        let videoTask = videoTask
        let poseTask = poseTask
        self.videoTask = nil
        self.poseTask = nil
        let result = captureState.withLock { state -> (
            BoundedSampleQueue<IphoneRerun_V1_VideoSample>?, Int,
            BoundedSampleQueue<IphoneRerun_V1_PoseSample>?, Int
        ) in
            state.active = false
            let videoQueue = state.videoQueue
            let poseQueue = state.poseQueue
            state.videoQueue = nil
            state.poseQueue = nil
            return (
                videoQueue, videoQueue?.discardAll() ?? 0,
                poseQueue, poseQueue?.discardAll() ?? 0
            )
        }
        if countDiscardedAsDrops {
            metrics.withLock {
                $0.discardedDrops += UInt64(result.1)
                $0.poseDiscardedDrops += UInt64(result.3)
            }
        }
        result.0?.finish()
        result.2?.finish()
        videoTask?.cancel()
        poseTask?.cancel()
        _ = await videoTask?.result
        _ = await poseTask?.result
        await callbacks.onStopCapture()
    }

    private func disconnected(_ error: Error) async {
        metrics.withLock { $0.lastError = String(describing: error) }
        await stopStreamingIfNeeded(countDiscardedAsDrops: true)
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

    private func emitStatus() {
        guard welcomed else { return }
        let values = metrics.withLock { metrics in
            (metrics.lastSequence, metrics.lastCaptureToSendNs, metrics.lastError)
        }
        var status = IphoneRerun_V1_NodeStatus()
        status.state = streaming ? .streaming : .ready
        status.streamEpoch = epoch
        status.lastSequence = values.0
        status.localDrops = currentDrops() + currentPoseDrops()
        status.lastCaptureToSendNs = values.1
        status.lastError = values.2
        var message = IphoneRerun_V1_NodeMessage()
        message.status = status
        controlContinuation?.yield(message)
    }

    private func transition(to newState: NodeRuntimeState) {
        state = newState
        callbacks.onStateChange(makeSnapshot())
    }

    private func publishSnapshot() {
        callbacks.onStateChange(makeSnapshot())
    }

    private func currentDrops() -> UInt64 {
        let queueDrops = captureState.withLock { $0.videoQueue?.dropCount ?? 0 }
        return metrics.withLock { $0.discardedDrops } + queueDrops
    }

    private func currentPoseDrops() -> UInt64 {
        let queueDrops = captureState.withLock { $0.poseQueue?.dropCount ?? 0 }
        return metrics.withLock { $0.poseDiscardedDrops } + queueDrops
    }

    private func makeSnapshot() -> NodeRuntimeSnapshot {
        let values = metrics.withLock { ($0.samplesSent, $0.lastSequence, $0.poseLastSequence) }
        return NodeRuntimeSnapshot(
            state: state,
            samplesSent: values.0,
            drops: currentDrops(),
            epoch: epoch,
            lastSequence: values.1,
            poseDrops: currentPoseDrops(),
            poseLastSequence: values.2
        )
    }
}

extension NodeRuntime where Transport == HTTP2ClientTransport.Posix {
    public init(
        target: NodeTarget,
        identity: NodeIdentity,
        videoStreamID: String = "video/ultrawide",
        videoCapacity: Int = NodeRuntime.defaultVideoCapacity,
        poseCapacity: Int = NodeRuntime.defaultPoseCapacity,
        epochStore: (any EpochStore)? = nil,
        callbacks: NodeRuntimeCallbacks = NodeRuntimeCallbacks()
    ) {
        self.init(
            identity: identity,
            videoStreamID: videoStreamID,
            videoCapacity: videoCapacity,
            poseCapacity: poseCapacity,
            epochStore: epochStore,
            callbacks: callbacks
        ) {
            try HTTP2ClientTransport.Posix(
                target: .dns(host: target.host, port: target.port),
                transportSecurity: .plaintext
            )
        }
    }
}

public typealias NetworkNodeRuntime = NodeRuntime<HTTP2ClientTransport.Posix>
