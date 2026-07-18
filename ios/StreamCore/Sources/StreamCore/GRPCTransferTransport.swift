import GRPCCore
import LocalRecorder
import SensorProto

public struct GRPCTransferTransport<Transport: ClientTransport>: TransferTransport {
    private let client: GRPCClient<Transport>

    public init(client: GRPCClient<Transport>) { self.client = client }

    public func reportInventory(
        _ inventory: IphoneRerun_V1_TransferInventory
    ) async throws -> IphoneRerun_V1_TransferPlan {
        let transfer = IphoneRerun_V1_TransferService.Client(wrapping: client)
        return try await transfer.reportInventory(inventory)
    }

    public func upload(
        _ chunks: TransferChunkSource
    ) async throws -> IphoneRerun_V1_SegmentAck {
        let transfer = IphoneRerun_V1_TransferService.Client(wrapping: client)
        return try await transfer.uploadSegment { writer in
            while let chunk = try await chunks.next() { try await writer.write(chunk) }
        } onResponse: { response in
            var latest = IphoneRerun_V1_SegmentAck()
            for try await ack in response.messages { latest = ack }
            return latest
        }
    }
}
