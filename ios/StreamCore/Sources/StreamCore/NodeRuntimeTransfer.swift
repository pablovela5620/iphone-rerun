import Foundation
import GRPCCore
import LocalRecorder
import SensorProto

extension NodeRuntime {
    func startTransfer(client: GRPCClient<Transport>) {
        guard !stopping else { return }
        let previous = transferTask
        previous?.cancel()
        let recorder = recorder
        let configuredBackoff = transferBackoff
        transferTask = Task {
            _ = await previous?.result
            var backoff = configuredBackoff
            for attempt in 0..<Self.maxTransferAttempts {
                do {
                    try await self.transfer(recorder: recorder, client: client)
                    self.metrics.withLock { $0.lastError = "" }
                    return
                } catch {
                    guard !Task.isCancelled else { return }
                    self.metrics.withLock { $0.lastError = String(describing: error) }
                    guard attempt < Self.maxTransferAttempts - 1 else { return }
                    do {
                        try await Task.sleep(for: .seconds(backoff.nextDelay()))
                    } catch {
                        return
                    }
                }
            }
        }
    }

    func shutdownTransfer() async {
        let activeTransfer = transferTask
        transferTask = nil
        activeTransfer?.cancel()
        _ = await activeTransfer?.result
    }

    func transfer(recorder: RecorderActor?, client: GRPCClient<Transport>) async throws {
        try Task.checkCancellation()
        var recordings: [(RecordingManifest, URL)] = []
        var currentDirectory: URL?
        if let recorder {
            let directory = await recorder.directory
            recordings.append((await recorder.currentManifest(), directory))
            currentDirectory = directory
        }
        var firstError: (any Error)?
        if let root = recordingStorageRoot {
            var isDirectory: ObjCBool = false
            if FileManager.default.fileExists(atPath: root.path, isDirectory: &isDirectory),
               isDirectory.boolValue {
                do {
                    let directories = try FileManager.default.contentsOfDirectory(
                        at: root, includingPropertiesForKeys: [.isDirectoryKey]
                    )
                    for directory in directories.sorted(by: {
                        $0.lastPathComponent < $1.lastPathComponent
                    }) where directory.standardizedFileURL
                        != currentDirectory?.standardizedFileURL {
                        let manifestURL = directory.appendingPathComponent("manifest.json")
                        // Entries without a manifest are not recordings; only
                        // unreadable or corrupt manifests are surfaced.
                        guard FileManager.default.fileExists(atPath: manifestURL.path) else {
                            continue
                        }
                        do {
                            let data = try Data(contentsOf: manifestURL)
                            let manifest = try JSONDecoder().decode(
                                RecordingManifest.self, from: data
                            )
                            recordings.append((manifest, directory))
                        } catch {
                            if firstError == nil { firstError = error }
                        }
                    }
                } catch {
                    firstError = error
                }
            }
        }
        for (manifest, recordingDirectory) in recordings {
            do {
                try Task.checkCancellation()
                try await synchronize(
                    manifest: manifest, recordingDirectory: recordingDirectory, client: client
                )
            } catch {
                guard !Task.isCancelled else { throw CancellationError() }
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
