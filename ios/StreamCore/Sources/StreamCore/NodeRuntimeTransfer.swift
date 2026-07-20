import Foundation
import GRPCCore
import LocalRecorder
import SensorProto

extension NodeRuntime {
    func startTransfer(client: GRPCClient<Transport>) {
        let previous = transferTask
        previous?.cancel()
        let recorder = recorder
        var schedule = transferBackoff
        let attemptLimit = transferAttemptLimit
        transferTask = Task {
            _ = await previous?.result
            var lastWrittenError: String?
            for attempt in 1...attemptLimit {
                do {
                    try Task.checkCancellation()
                    try await self.transfer(recorder: recorder, client: client)
                    if let written = lastWrittenError {
                        self.metrics.withLock {
                            if $0.lastError == written { $0.lastError = "" }
                        }
                    }
                    return
                } catch {
                    guard !Task.isCancelled else { return }
                    let written = String(describing: error)
                    lastWrittenError = written
                    self.metrics.withLock { $0.lastError = written }
                    guard attempt < attemptLimit else { return }
                    do {
                        try await Task.sleep(for: .seconds(schedule.nextDelay()))
                    } catch {
                        return
                    }
                }
            }
        }
    }

    func transfer(recorder: RecorderActor?, client: GRPCClient<Transport>) async throws {
        var recordings: [(RecordingManifest, URL)] = []
        var firstError: (any Error)?
        let currentDirectory = await recorder?.directory
        if let recorder, let currentDirectory {
            let currentManifest = await recorder.currentManifest()
            recordings.append((currentManifest, currentDirectory))
        }
        if let root = recordingStorageRoot {
            let directories = try FileManager.default.contentsOfDirectory(
                at: root, includingPropertiesForKeys: [.isDirectoryKey]
            )
            for directory in directories.sorted(by: { $0.lastPathComponent < $1.lastPathComponent })
            where directory.standardizedFileURL != currentDirectory?.standardizedFileURL {
                let manifestURL = directory.appendingPathComponent("manifest.json")
                guard FileManager.default.fileExists(atPath: manifestURL.path) else { continue }
                do {
                    let data = try Data(contentsOf: manifestURL)
                    let manifest = try JSONDecoder().decode(RecordingManifest.self, from: data)
                    recordings.append((manifest, directory))
                } catch {
                    if firstError == nil { firstError = error }
                }
            }
        }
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
            metrics: { [weak self] in self?.currentTransferMetrics() ?? LiveTransferMetrics() },
            onSegmentTransfer: { [weak self] fileURL in
                await self?.setInFlightTransferSegment(fileURL)
            }
        )
        try await agent.synchronize(recordingID: manifest.recordingID, segments: segments)
    }

    private func setInFlightTransferSegment(_ fileURL: URL?) {
        inFlightTransferSegmentURL = fileURL
    }
}
