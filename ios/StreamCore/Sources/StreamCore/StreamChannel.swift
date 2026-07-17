import GRPCCore
import SensorProto

typealias StreamRPC<Sample: Sendable, Transport: ClientTransport> = @Sendable (
    IphoneRerun_V1_CoordinatorService.Client<Transport>,
    @escaping @Sendable (RPCWriter<Sample>) async throws -> Void
) async throws -> Void

final class StreamChannel<Sample: Sendable, Transport: ClientTransport>: @unchecked Sendable {
    let streamID: String
    let capacity: Int
    let rpc: StreamRPC<Sample, Transport>
    var queue: BoundedSampleQueue<Sample>?
    var senderTask: Task<Void, Never>?
    var nextSequence: UInt64 = 1
    var lastSequence: UInt64 = 0
    var discardedDrops: UInt64 = 0

    init(streamID: String, capacity: Int, rpc: @escaping StreamRPC<Sample, Transport>) {
        self.streamID = streamID
        self.capacity = capacity
        self.rpc = rpc
    }

    func reset() -> BoundedSampleQueue<Sample> {
        let queue = BoundedSampleQueue<Sample>(capacity: capacity)
        self.queue = queue
        senderTask = nil
        nextSequence = 1
        lastSequence = 0
        discardedDrops = 0
        return queue
    }

    func detach(countDiscardedAsDrops: Bool) -> SenderTeardownResult {
        let queue = queue
        let task = senderTask
        let discarded = UInt64(queue?.dropCount ?? 0) + UInt64(queue?.discardAll() ?? 0)
        if countDiscardedAsDrops { discardedDrops += discarded }
        self.queue = nil
        senderTask = nil
        return SenderTeardownResult(
            streamID: streamID,
            discardedDrops: discarded,
            sender: SenderTeardown(
                finish: { queue?.finish() },
                cancel: { task?.cancel() },
                waitForResult: { await waitForSenderResult(task) }
            )
        )
    }

    func replaceQueueForReconfiguration() -> SenderTeardownResult {
        let result = detach(countDiscardedAsDrops: true)
        queue = BoundedSampleQueue(capacity: capacity)
        return result
    }

    func stopSenderPreservingQueue() -> SenderTeardown {
        let queue = queue
        let task = senderTask
        senderTask = nil
        return SenderTeardown(
            finish: { queue?.finish() },
            cancel: { task?.cancel() },
            waitForResult: { await waitForSenderResult(task) }
        )
    }

    func stopSenderRemovingQueue() -> SenderTeardown {
        let teardown = stopSenderPreservingQueue()
        queue = nil
        return teardown
    }

    var drops: UInt64 { discardedDrops + (queue?.dropCount ?? 0) }

    var snapshot: StreamChannelSnapshot {
        StreamChannelSnapshot(
            streamID: streamID,
            lastSequence: lastSequence,
            drops: drops,
            queueDepth: queue?.count ?? 0,
            senderActive: senderTask != nil
        )
    }
}

enum StreamChannelID: Hashable {
    case video(String)
    case pose
    case imu
    case depth
    case confidence
}

struct StreamChannelSnapshot: Sendable {
    let streamID: String
    let lastSequence: UInt64
    let drops: UInt64
    let queueDepth: Int
    let senderActive: Bool
}

struct CaptureState<Transport: ClientTransport>: ~Copyable {
    var active = false
    var poseEnabled = false
    var imuEnabled = false
    var depthEnabled = false
    var confidenceEnabled = false
    var nodeID = ""
    var sessionID = ""
    var epoch: UInt64 = 0
    var nextPoseCaptureID: UInt64 = 1
    var nextImuCaptureID: UInt64 = 1
    var nextCaptureID: UInt64 = 1
    var videoChannels: [String: StreamChannel<IphoneRerun_V1_VideoSample, Transport>]
    var poseChannel: StreamChannel<IphoneRerun_V1_PoseSample, Transport>
    var imuChannel: StreamChannel<IphoneRerun_V1_ImuSample, Transport>
    var depthChannel: StreamChannel<IphoneRerun_V1_DepthSample, Transport>
    var confidenceChannel: StreamChannel<IphoneRerun_V1_ConfidenceSample, Transport>

    mutating func resetChannels() {
        for channel in videoChannels.values { _ = channel.reset() }
        _ = poseChannel.reset()
        _ = imuChannel.reset()
        _ = depthChannel.reset()
        _ = confidenceChannel.reset()
    }

    mutating func detachAllChannels(countDiscardedAsDrops: Bool) -> [SenderTeardownResult] {
        videoChannels.values.map { $0.detach(countDiscardedAsDrops: countDiscardedAsDrops) } + [
            poseChannel.detach(countDiscardedAsDrops: countDiscardedAsDrops),
            imuChannel.detach(countDiscardedAsDrops: countDiscardedAsDrops),
            depthChannel.detach(countDiscardedAsDrops: countDiscardedAsDrops),
            confidenceChannel.detach(countDiscardedAsDrops: countDiscardedAsDrops),
        ]
    }

    mutating func stopSendersPreservingQueues() -> [SenderTeardown] {
        videoChannels.values.map { $0.stopSenderPreservingQueue() } + [
            poseChannel.stopSenderRemovingQueue(),
            imuChannel.stopSenderRemovingQueue(),
            depthChannel.stopSenderRemovingQueue(),
            confidenceChannel.stopSenderRemovingQueue(),
        ]
    }

    func channelSnapshot(for streamID: String) -> StreamChannelSnapshot? {
        if let video = videoChannels[streamID] { return video.snapshot }
        if poseChannel.streamID == streamID { return poseChannel.snapshot }
        if imuChannel.streamID == streamID { return imuChannel.snapshot }
        if depthChannel.streamID == streamID { return depthChannel.snapshot }
        if confidenceChannel.streamID == streamID { return confidenceChannel.snapshot }
        return nil
    }

    var channelSnapshots: [StreamChannelSnapshot] {
        videoChannels.values.map(\.snapshot) + [
            poseChannel.snapshot,
            imuChannel.snapshot,
            depthChannel.snapshot,
            confidenceChannel.snapshot,
        ]
    }
}
