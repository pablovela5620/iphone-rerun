import Foundation
import SensorProto

public struct LiveTransferMetrics: Sendable, Equatable {
    public var oldestLiveAgeNs: UInt64
    public var videoQueueDepth: Int

    public init(oldestLiveAgeNs: UInt64 = 0, videoQueueDepth: Int = 0) {
        self.oldestLiveAgeNs = oldestLiveAgeNs
        self.videoQueueDepth = videoQueueDepth
    }

    public var shouldPause: Bool { oldestLiveAgeNs > 500_000_000 || videoQueueDepth > 10 }
}

public protocol TransferTransport: Sendable {
    func reportInventory(_ inventory: IphoneRerun_V1_TransferInventory) async throws
        -> IphoneRerun_V1_TransferPlan
    func upload(_ chunks: TransferChunkSource) async throws
        -> IphoneRerun_V1_SegmentAck
}

public actor TransferChunkSource {
    private let nodeID: String
    private let recordingID: String
    private let descriptor: IphoneRerun_V1_SegmentDescriptor
    private let data: Data
    private let metrics: @Sendable () -> LiveTransferMetrics
    private let pace: Duration
    private var cursor: Int

    init(
        nodeID: String, recordingID: String, descriptor: IphoneRerun_V1_SegmentDescriptor,
        data: Data, offset: UInt64, pace: Duration,
        metrics: @escaping @Sendable () -> LiveTransferMetrics
    ) {
        self.nodeID = nodeID
        self.recordingID = recordingID
        self.descriptor = descriptor
        self.data = data
        self.cursor = Int(min(offset, UInt64(data.count)))
        self.pace = pace
        self.metrics = metrics
    }

    public func next() async throws -> IphoneRerun_V1_SegmentChunk? {
        guard cursor < data.count else { return nil }
        while metrics().shouldPause { try await Task.sleep(for: .milliseconds(25)) }
        if pace > .zero { try await Task.sleep(for: pace) }
        let end = min(data.count, cursor + TransferAgent.maximumChunkBytes)
        var chunk = IphoneRerun_V1_SegmentChunk()
        chunk.nodeID = nodeID
        chunk.recordingID = recordingID
        chunk.segmentID = descriptor.segmentID
        chunk.totalSize = UInt64(data.count)
        chunk.sha256 = descriptor.sha256
        chunk.offset = UInt64(cursor)
        chunk.data = data[cursor..<end]
        cursor = end
        return chunk
    }
}

public struct TransferSegment: Sendable, Equatable {
    public var descriptor: IphoneRerun_V1_SegmentDescriptor
    public var fileURL: URL

    public init(descriptor: IphoneRerun_V1_SegmentDescriptor, fileURL: URL) {
        self.descriptor = descriptor
        self.fileURL = fileURL
    }
}

private struct DurableTransferState: Codable {
    var offsets: [String: UInt64] = [:]
}

public actor TransferAgent {
    public static let maximumChunkBytes = 256 * 1024

    private let nodeID: String
    private let stateURL: URL
    private let transport: any TransferTransport
    private let metrics: @Sendable () -> LiveTransferMetrics
    private let onSegmentTransfer: @Sendable (URL?) async -> Void
    private let pace: Duration
    private var durable: DurableTransferState

    public init(
        nodeID: String,
        stateURL: URL,
        transport: any TransferTransport,
        pace: Duration = .milliseconds(10),
        metrics: @escaping @Sendable () -> LiveTransferMetrics = { LiveTransferMetrics() },
        onSegmentTransfer: @escaping @Sendable (URL?) async -> Void = { _ in }
    ) throws {
        self.nodeID = nodeID
        self.stateURL = stateURL
        self.transport = transport
        self.pace = pace
        self.metrics = metrics
        self.onSegmentTransfer = onSegmentTransfer
        if let data = try? Data(contentsOf: stateURL) {
            durable = (try? JSONDecoder().decode(DurableTransferState.self, from: data)) ?? .init()
        } else {
            durable = .init()
        }
    }

    public func synchronize(recordingID: String, segments: [TransferSegment]) async throws {
        var inventory = IphoneRerun_V1_TransferInventory()
        inventory.nodeID = nodeID
        inventory.recordingID = recordingID
        inventory.segments = segments.map(\.descriptor)
        let plan = try await transport.reportInventory(inventory)
        guard plan.recordingID.isEmpty || plan.recordingID == recordingID else {
            throw TransferError.identityMismatch
        }
        let byID = Dictionary(uniqueKeysWithValues: segments.map { ($0.descriptor.segmentID, $0) })
        var firstError: (any Error)?
        for item in plan.segments {
            guard let segment = byID[item.segmentID], !item.verified else { continue }
            // A zero-byte candidate cannot be chunked and has nothing to
            // preserve; the manifest already records the interruption.
            guard segment.descriptor.byteSize > 0 else { continue }
            let start = min(segment.descriptor.byteSize, item.nextOffset)
            await onSegmentTransfer(segment.fileURL)
            do {
                try await upload(segment, recordingID: recordingID, startingAt: start, mayRestart: true)
                await onSegmentTransfer(nil)
            } catch {
                await onSegmentTransfer(nil)
                // One rejected or unreadable segment must not strand the
                // sealed segments and candidates queued behind it.
                if firstError == nil { firstError = error }
            }
        }
        if let firstError { throw firstError }
    }

    private func upload(
        _ segment: TransferSegment,
        recordingID: String,
        startingAt offset: UInt64,
        mayRestart: Bool
    ) async throws {
        let data = try Data(contentsOf: segment.fileURL, options: .mappedIfSafe)
        let chunks = TransferChunkSource(
            nodeID: nodeID, recordingID: recordingID, descriptor: segment.descriptor,
            data: data, offset: offset, pace: pace, metrics: metrics
        )
        let ack = try await transport.upload(chunks)
        guard ack.segmentID == segment.descriptor.segmentID else { throw TransferError.identityMismatch }
        if !ack.error.isEmpty {
            durable.offsets[segment.descriptor.segmentID] = 0
            try persist()
            guard mayRestart else { throw TransferError.rejected(ack.error) }
            var inventory = IphoneRerun_V1_TransferInventory()
            inventory.nodeID = nodeID
            inventory.recordingID = recordingID
            inventory.segments = [segment.descriptor]
            let plan = try await transport.reportInventory(inventory)
            guard plan.recordingID.isEmpty || plan.recordingID == recordingID else {
                throw TransferError.identityMismatch
            }
            guard let restart = plan.segments.first(where: {
                $0.segmentID == segment.descriptor.segmentID
            }) else {
                throw TransferError.rejected(ack.error)
            }
            if restart.verified {
                durable.offsets[segment.descriptor.segmentID] = segment.descriptor.byteSize
                try persist()
                return
            }
            try await upload(
                segment, recordingID: recordingID,
                startingAt: min(segment.descriptor.byteSize, restart.nextOffset),
                mayRestart: false
            )
            return
        }
        durable.offsets[segment.descriptor.segmentID] = ack.durableOffset
        try persist()
        if ack.durableOffset < segment.descriptor.byteSize && !ack.verified {
            try await upload(
                segment, recordingID: recordingID,
                startingAt: ack.durableOffset, mayRestart: mayRestart
            )
        }
    }

    private func persist() throws {
        try FileManager.default.createDirectory(
            at: stateURL.deletingLastPathComponent(), withIntermediateDirectories: true
        )
        let temporary = stateURL.appendingPathExtension("tmp")
        try JSONEncoder().encode(durable).write(to: temporary, options: .atomic)
        if FileManager.default.fileExists(atPath: stateURL.path) {
            _ = try FileManager.default.replaceItemAt(stateURL, withItemAt: temporary)
        } else {
            try FileManager.default.moveItem(at: temporary, to: stateURL)
        }
    }
}

public enum TransferError: Error, Equatable {
    case identityMismatch
    case rejected(String)
}
