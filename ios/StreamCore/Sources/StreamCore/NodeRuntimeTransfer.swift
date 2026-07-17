import Foundation
import GRPCCore
import LocalRecorder
import SensorProto

extension NodeRuntime {
    func startTransfer(client: GRPCClient<Transport>) {
        let previous = transferTask
        previous?.cancel()
        guard let recorder else { return }
        transferTask = Task {
            _ = await previous?.result
            try? await self.transfer(recorder: recorder, client: client)
        }
    }

    func transfer(recorder: RecorderActor, client: GRPCClient<Transport>) async throws {
        let currentManifest = await recorder.currentManifest()
        let currentDirectory = await recorder.directory
        var recordings: [(RecordingManifest, URL)] = [(currentManifest, currentDirectory)]
        if let root = recordingStorageRoot,
           let directories = try? FileManager.default.contentsOfDirectory(
               at: root, includingPropertiesForKeys: [.isDirectoryKey]
           ) {
            for directory in directories.sorted(by: { $0.lastPathComponent < $1.lastPathComponent })
            where directory.standardizedFileURL != currentDirectory.standardizedFileURL {
                let manifestURL = directory.appendingPathComponent("manifest.json")
                guard let data = try? Data(contentsOf: manifestURL),
                      let manifest = try? JSONDecoder().decode(RecordingManifest.self, from: data)
                else { continue }
                recordings.append((manifest, directory))
            }
        }
        var firstError: (any Error)?
        for (manifest, recordingDirectory) in recordings {
            do {
                try await synchronize(
                    manifest: manifest, recordingDirectory: recordingDirectory, client: client
                )
            } catch {
                if firstError == nil { firstError = error }
            }
        }
        if let firstError { throw firstError }
    }

    private func synchronize(
        manifest: RecordingManifest,
        recordingDirectory: URL,
        client: GRPCClient<Transport>
    ) async throws {
        let segments: [TransferSegment] = manifest.segments.compactMap { segment in
            let state: IphoneRerun_V1_SegmentState
            let filename: String
            switch segment.state {
            case .sealed, .uploadPartial, .verified:
                state = .sealed
                filename = "\(segment.segmentID).mcap"
            case .recoveryNeeded where manifest.complete:
                state = .recoveryCandidate
                filename = "\(segment.segmentID).mcap.recovery"
            default:
                return nil
            }
            var descriptor = IphoneRerun_V1_SegmentDescriptor()
            descriptor.recordingID = manifest.recordingID
            descriptor.segmentID = segment.segmentID
            descriptor.index = segment.index
            descriptor.byteSize = segment.byteSize
            descriptor.sha256 = segment.sha256
            descriptor.state = state
            return TransferSegment(
                descriptor: descriptor,
                fileURL: recordingDirectory.appendingPathComponent(filename)
            )
        }
        guard !segments.isEmpty else { return }
        let agent = try TransferAgent(
            nodeID: identity.nodeID,
            stateURL: recordingDirectory.appendingPathComponent("transfer-state.json"),
            transport: GRPCTransferTransport(client: client),
            metrics: { [weak self] in self?.currentTransferMetrics() ?? LiveTransferMetrics() }
        )
        try await agent.synchronize(recordingID: manifest.recordingID, segments: segments)
    }
}
