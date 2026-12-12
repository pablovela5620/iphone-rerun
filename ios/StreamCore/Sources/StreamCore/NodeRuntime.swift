import Foundation
import CryptoKit
import Synchronization

/// JSON control only. Sensor samples go directly to the local Rerun bridge.
public actor NetworkNodeRuntime {
    private let target: NodeTarget
    private let identity: NodeIdentity
    private let capabilities: NodeCapabilities
    private let callbacks: NodeRuntimeCallbacks
    private var socket: URLSessionWebSocketTask?
    private var connectionTask: Task<Void, Never>?
    private var statusTask: Task<Void, Never>?
    private var recordingStatisticsTask: Task<Void, Never>?
    private var uploadTask: Task<Void, Never>?
    private var sessionID = ""
    private var originNs: Int64 = 0
    private var recording = false
    private var captureError = ""
    private var stopped = false
    private var finalized: [String: RecordingFile] = [:]
    private var epoch: UInt64 = 0
    private let directory: URL
    nonisolated let writer: CaptureWriter

    public init(target: NodeTarget, identity: NodeIdentity, capabilities: NodeCapabilities, callbacks: NodeRuntimeCallbacks) {
        self.target = target; self.identity = identity
        self.capabilities = capabilities; self.callbacks = callbacks
        directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("rrd-recordings", isDirectory: true)
        writer = CaptureWriter(nodeID: identity.nodeID)
    }
    public func start() async {
        guard connectionTask == nil else { return }
        stopped = false
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        // Finalized manifests survive relaunch and allow interrupted uploads to retry.
        if let files = try? FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil) {
            for file in files where file.pathExtension == "json" {
                if let data = try? Data(contentsOf: file), let item = try? JSONDecoder().decode(RecordingFile.self, from: data) {
                    finalized[item.sessionID] = item
                }
            }
        }
        connectionTask = Task { await self.connectLoop() }
    }
    public func stop() async {
        stopped = true
        connectionTask?.cancel(); connectionTask = nil
        statusTask?.cancel(); statusTask = nil
        socket?.cancel(with: .goingAway, reason: nil)
        await stopCapture()
    }
    public func appliedConfigurationSnapshot() -> AppliedConfiguration {
        AppliedConfiguration(enabled: Set(capabilities.streams.filter { $0.supported && $0.streamID != NodeRuntimeStream.confidence }.map(\.streamID)))
    }
    private func endpoint(_ path: String, scheme: String = "http") -> URL {
        var parts = URLComponents(); parts.scheme = scheme; parts.host = target.host; parts.port = target.port; parts.path = path
        return parts.url!
    }
    private func connectLoop() async {
        while !stopped && !Task.isCancelled {
            let ws = URLSession.shared.webSocketTask(with: endpoint("/control", scheme: "ws"))
            socket = ws; ws.resume()
            do {
                try await send(["type":"hello", "protocol":1, "node_id":identity.nodeID, "name":identity.model,
                                "has_depth":capabilities.streams.contains { $0.supported && $0.streamID.hasPrefix("depth") }, "camera":identity.camera, "state":recording ? "recording" : "ready", "session_id":sessionID])
                statusTask?.cancel()
                statusTask = Task {
                    while !Task.isCancelled {
                        await self.sendStatus()
                        try? await Task.sleep(for: .seconds(1))
                    }
                }
                while !Task.isCancelled {
                    let message = try await ws.receive()
                    let received = NodeClock.nowNanoseconds()
                    let data: Data
                    switch message { case .data(let bytes): data = bytes; case .string(let text): data = Data(text.utf8); @unknown default: continue }
                    guard let value = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
                    try await handle(value, received: received)
                }
            } catch {
                if !stopped { publish(.reconnecting(delay: 1)) }
            }
            statusTask?.cancel(); statusTask = nil
            ws.cancel(with: .goingAway, reason: nil)
            // Capture intentionally survives a failed control/preview connection.
            if !stopped { try? await Task.sleep(for: .seconds(1)) }
        }
    }
    private func handle(_ message: [String: Any], received: Int64) async throws {
        switch message["type"] as? String {
        case "welcome":
            publish(recording ? .streaming : .ready)
            for item in finalized.values { try await announce(item) }
        case "ping":
            try await send(["type":"pong", "ping_id":message["ping_id"] ?? "", "t0_ns":message["t0_ns"] ?? 0,
                            "t1_ns":received, "t2_ns":NodeClock.nowNanoseconds()])
        case "sync":
            writer.setClock(try decodeClock(message))
        case "start":
            guard !recording, let id = message["session_id"] as? String else { break }
            sessionID = id
            originNs = message["origin_ns"] as? Int64 ?? 0
            captureError = ""
            do {
                guard let sync = message["sync"] as? [String: Any] else { throw RuntimeError("missing clock mapping") }
                writer.setClock(try decodeClock(sync))
                var enabled = Set(capabilities.streams.filter(\.supported).map(\.streamID))
                let confidence = message["confidence_enabled"] as? Bool ?? false
                if !confidence { enabled.remove(NodeRuntimeStream.confidence) }
                await callbacks.onConfigurationChange(AppliedConfiguration(enabled: enabled))
                if let layout = message["layout"] as? String, let data = Data(base64Encoded: layout) {
                    try data.write(to: URL.applicationSupportDirectory.appendingPathComponent("phone.rbl"), options: .atomic)
                }
                try writer.open(file: directory.appendingPathComponent(id + ".rrd"), recordingID: message["recording_id"] as? String ?? id,
                                port: (message["preview_enabled"] as? Bool ?? true) ? 9877 : 0,
                                confidence: confidence)
                recording = true; epoch += 1
                recordingStatisticsTask = Task {
                    while !Task.isCancelled {
                        self.writer.recordStatistics()
                        try? await Task.sleep(for: .seconds(1))
                    }
                }
                try await callbacks.onStartCapture()
                callbacks.onRequestKeyframe()
                Task { await self.reportCalibration() }
                publish(.streaming)
                // A failed acknowledgement must not stop a running local capture.
                try? await sendStatusThrowing()
            } catch {
                recordingStatisticsTask?.cancel(); recordingStatisticsTask = nil
                await callbacks.onStopCapture(); recording = false
                try? writer.close()
                captureError = String(describing: error)
                publish(.error(captureError))
                try await send(["type":"status", "state":"error", "session_id":id, "error":String(describing:error)])
            }
        case "stop":
            if message["session_id"] as? String == sessionID { await stopCapture() }
        case "delete_archive":
            if let id = message["session_id"] as? String, let item = finalized[id],
               !(recording && sessionID == id) {
                // Only finalized local manifests can name files for deletion.
                let file = directory.appendingPathComponent(item.sessionID + ".rrd")
                let manifest = directory.appendingPathComponent(item.sessionID + ".json")
                if FileManager.default.fileExists(atPath: file.path) {
                    try FileManager.default.removeItem(at: file)
                }
                try FileManager.default.removeItem(at: manifest)
                finalized.removeValue(forKey: id)
                try await send(["type":"archive_deleted", "session_id":id])
            }
        case "upload":
            if let id = message["session_id"] as? String, let item = finalized[id], let url = message["url"] as? String {
                let previousUpload = uploadTask
                uploadTask = Task {
                    await previousUpload?.value
                    await self.upload(item, destination: url)
                }
            }
        default: break
        }
    }
    private func decodeClock(_ value: [String: Any]) throws -> CaptureClock {
        var mapping = try JSONDecoder().decode(CaptureClock.self, from: JSONSerialization.data(withJSONObject: value))
        mapping.offset_ns -= originNs
        mapping.anchor_coordinator_ns -= originNs
        return mapping
    }
    private func stopCapture() async {
        guard recording else { return }
        await callbacks.onStopCapture()
        recordingStatisticsTask?.cancel(); recordingStatisticsTask = nil
        writer.recordStatistics()
        recording = false
        do {
            try writer.close()
            let url = directory.appendingPathComponent(sessionID + ".rrd")
            let file = try FileHandle(forReadingFrom: url)
            defer { try? file.close() }
            var hash = SHA256(); var count: Int64 = 0
            while let data = try file.read(upToCount: 1024 * 1024), !data.isEmpty { hash.update(data: data); count += Int64(data.count) }
            let item = RecordingFile(sessionID: sessionID, sha256: hash.finalize().map { String(format:"%02x",$0) }.joined(), byteCount: count)
            try JSONEncoder().encode(item).write(to: directory.appendingPathComponent(sessionID + ".json"), options: .atomic)
            finalized[sessionID] = item
            publish(.ready)
        } catch {
            captureError = "RRD finalization: \(error)"
            publish(.error(captureError))
        }
        // A disconnected coordinator cannot invalidate a closed local file.
        try? await sendStatusThrowing()
        if let item = finalized[sessionID] { try? await announce(item) }
    }
    private func announce(_ item: RecordingFile) async throws {
        try await send(["type":"finalized", "session_id":item.sessionID, "sha256":item.sha256, "byte_count":item.byteCount])
    }
    private func upload(_ item: RecordingFile, destination: String) async {
        do {
            guard let url = URL(string:destination, relativeTo:endpoint("/")) else { return }
            var request = URLRequest(url:url); request.httpMethod = "POST"
            request.setValue(item.sha256, forHTTPHeaderField:"X-Content-SHA256")
            request.setValue("application/octet-stream", forHTTPHeaderField:"Content-Type")
            let (_, response) = try await URLSession.shared.upload(for:request, fromFile:directory.appendingPathComponent(item.sessionID + ".rrd"))
            guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw RuntimeError("RRD upload rejected") }
        } catch {
            // Keep the manifest and report a nonfatal, explicitly retryable transfer error.
            let message = "RRD transfer: \(error)"
            publish(.error(message))
            try? await send(["type":"transfer_failed", "session_id":item.sessionID, "error":message])
        }
    }
    private func send(_ value: [String: Any]) async throws {
        guard let socket else { throw RuntimeError("control disconnected") }
        let bytes = try JSONSerialization.data(withJSONObject:value)
        try await socket.send(.data(bytes))
    }
    private func sendStatus() async { try? await sendStatusThrowing() }
    private func sendStatusThrowing() async throws {
        let stats = writer.snapshot()
        let error = captureError.isEmpty ? stats.error : captureError
        try await send(["type":"status", "state":recording ? "recording" : "ready", "session_id":sessionID,
                        "archive_bytes":stats.archiveBytes, "error":error])
        publish(error.isEmpty ? (recording ? .streaming : .ready) : .error(error))
    }
    private func publish(_ state: NodeRuntimeState) {
        let stats = writer.snapshot()
        callbacks.onStateChange(NodeRuntimeSnapshot(state:state, samplesSent:stats.samples, drops:0, epoch:epoch, lastSequence:stats.samples))
    }
    public func reportCalibration() async {
        let values = await callbacks.onProvideCalibration()
        writer.calibrate(values)
    }
}
private struct RecordingFile: Codable, Sendable {
    let sessionID: String
    let sha256: String
    let byteCount: Int64
}
struct RuntimeError: Error, CustomStringConvertible {
    let description: String
    init(_ description: String) { self.description = description }
}
