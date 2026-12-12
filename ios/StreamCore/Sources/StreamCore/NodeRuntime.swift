import CryptoKit
import Foundation
import simd

public actor NetworkNodeRuntime {
    private let identity: NodeIdentity, callbacks: NodeRuntimeCallbacks, directory: URL
    private var host: String, port: Int, socket: URLSessionWebSocketTask?
    private var connectionTask, statusTask, statsTask, uploadTask: Task<Void, Never>?
    private var sessionID = "", captureError = "", originNs: Int64 = 0, captureGen: UInt64 = 0, recording = false, stopped = false
    private var finalized: [String: RecordingFile] = [:]
    nonisolated let writer: CaptureWriter

    public init(host: String, port: Int, identity: NodeIdentity, callbacks: NodeRuntimeCallbacks) {
        self.host = host; self.port = port; self.identity = identity; self.callbacks = callbacks
        directory = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("rrd-recordings", isDirectory: true)
        writer = CaptureWriter(nodeID: identity.nodeID)
    }

    public func start() async {
        guard connectionTask == nil else { return }
        stopped = false
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        // Reload finalized manifests so interrupted uploads retry across app relaunches.
        for file in (try? FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)) ?? [] where file.pathExtension == "json" {
            if let data = try? Data(contentsOf: file), let item = try? JSONDecoder().decode(RecordingFile.self, from: data) {
                finalized[item.sessionID] = item
            }
        }
        connectionTask = Task { await self.connectLoop() }
    }

    public func stop() async {
        stopped = true
        captureGen &+= 1
        connectionTask?.cancel(); connectionTask = nil
        statusTask?.cancel(); statusTask = nil
        socket?.cancel(with: .goingAway, reason: nil)
        await stopCapture()
    }

    public func updateTarget(host: String, port: Int) { self.host = host; self.port = port }
    public func reportCalibration() async { writer.calibrate(await callbacks.onProvideCalibration()) }
    public nonisolated func submitVideo(camera: String, sourceNs: Int64, keyframe: Bool, payload: Data) { writer.video(camera: camera, source: sourceNs, data: payload, keyframe: keyframe) }
    public nonisolated func submitArkitFrame(sourceNs: Int64, keyframe: Bool, payload: Data, world: WorldPose, depth: ArkitDepthFrame?) { writer.arkit(source: sourceNs, data: payload, keyframe: keyframe, world: world, depth: depth) }
    public nonisolated func submitDepth(sourceNs: Int64, packed: PackedDepthBuffer) { writer.depth(source: sourceNs, packed: packed) }
    public nonisolated func submitImu(sourceNs: Int64, accel: (Double, Double, Double), gyro: (Double, Double, Double)) { writer.imu(source: sourceNs, accel: accel, gyro: gyro) }
    public nonisolated func submitAttitude(sourceNs: Int64, quaternion: simd_quatf) { writer.attitude(source: sourceNs, quaternion: quaternion) }

    private func endpoint(_ path: String, scheme: String = "http") -> URL {
        var c = URLComponents(); c.scheme = scheme; c.host = host; c.port = port; c.path = path
        return c.url!
    }

    private func connectLoop() async {
        while !stopped && !Task.isCancelled {
            let ws = URLSession.shared.webSocketTask(with: endpoint("/control", scheme: "ws"))
            socket = ws; ws.resume()
            do {
                try await send(["type": "hello", "protocol": 1, "node_id": identity.nodeID, "name": identity.model,
                                "has_depth": identity.hasDepth, "camera": identity.camera,
                                "state": recording ? "recording" : "ready", "session_id": sessionID])
                statusTask?.cancel()
                statusTask = Task { while !Task.isCancelled { try? await self.sendStatus(); try? await Task.sleep(for: .seconds(1)) } }
                while !Task.isCancelled {
                    let msg = try await ws.receive()
                    let received = NodeClock.nowNanoseconds()
                    let data: Data
                    switch msg { case .data(let b): data = b; case .string(let s): data = Data(s.utf8); @unknown default: continue }
                    if let dict = try JSONSerialization.jsonObject(with: data) as? [String: Any] { try await handle(dict, received: received) }
                }
            } catch { if !stopped { publish(.reconnecting(delay: 1)) } }
            statusTask?.cancel(); statusTask = nil
            ws.cancel(with: .goingAway, reason: nil)
            // Local recording intentionally survives coordinator restarts.
            if !stopped { try? await Task.sleep(for: .seconds(1)) }
        }
    }

    private func handle(_ msg: [String: Any], received: Int64) async throws {
        switch msg["type"] as? String {
        case "welcome":
            publish(recording ? .streaming : .ready)
            for item in finalized.values { try await announce(item) }
        case "ping":
            try await send(["type": "pong", "ping_id": msg["ping_id"] ?? "", "t0_ns": msg["t0_ns"] ?? 0,
                            "t1_ns": received, "t2_ns": NodeClock.nowNanoseconds()])
        case "sync":
            writer.setClock(try decodeClock(msg))
        case "start":
            guard !recording, let id = msg["session_id"] as? String else { break }
            captureGen &+= 1
            let myGen = captureGen
            sessionID = id; originNs = msg["origin_ns"] as? Int64 ?? 0; captureError = ""
            do {
                guard let sync = msg["sync"] as? [String: Any] else { throw RuntimeError("missing clock mapping") }
                writer.setClock(try decodeClock(sync))
                if let layout = msg["layout"] as? String, let data = Data(base64Encoded: layout) {
                    try data.write(to: URL.applicationSupportDirectory.appendingPathComponent("phone.rbl"), options: .atomic)
                }
                try writer.open(file: directory.appendingPathComponent(id + ".rrd"),
                                recordingID: msg["recording_id"] as? String ?? id,
                                port: (msg["preview_enabled"] as? Bool ?? true) ? 9877 : 0,
                                confidence: msg["confidence_enabled"] as? Bool ?? false)
                recording = true
                statsTask = Task { while !Task.isCancelled { self.writer.recordStatistics(); try? await Task.sleep(for: .seconds(1)) } }
                try await callbacks.onStartCapture()
                // Guard against actor reentrancy if stop() ran while awaiting camera startup.
                guard myGen == captureGen, !stopped else { await callbacks.onStopCapture(); return }
                callbacks.onRequestKeyframe()
                Task { await self.reportCalibration() }
                publish(.streaming)
                try? await sendStatus()
            } catch {
                statsTask?.cancel(); statsTask = nil
                await callbacks.onStopCapture(); recording = false; try? writer.close()
                captureError = String(describing: error); publish(.error(captureError))
                try await send(["type": "status", "state": "error", "session_id": id, "error": captureError])
            }
        case "stop":
            guard let id = msg["session_id"] as? String else { break }
            if recording && id == sessionID { await stopCapture() }
            else if finalized[id] == nil {
                // Unblock coordinator recovery if this phone never started or lost its unfinalized session.
                try? await send(["type": "status", "state": "error", "session_id": id, "error": "Recording not found on phone"])
            }
        case "delete_archive":
            guard let id = msg["session_id"] as? String, !(recording && sessionID == id) else { break }
            let file = directory.appendingPathComponent(id + ".rrd")
            let manifest = directory.appendingPathComponent(id + ".json")
            if finalized[id] != nil {
                if FileManager.default.fileExists(atPath: file.path) { try FileManager.default.removeItem(at: file) }
                try FileManager.default.removeItem(at: manifest)
                finalized.removeValue(forKey: id)
                try await send(["type": "archive_deleted", "session_id": id])
            } else if !FileManager.default.fileExists(atPath: file.path) && !FileManager.default.fileExists(atPath: manifest.path) {
                // Idempotent ack when a previous archive_deleted message was lost in transit.
                try await send(["type": "archive_deleted", "session_id": id])
            }
        case "upload":
            if let id = msg["session_id"] as? String, let item = finalized[id], let url = msg["url"] as? String {
                let prev = uploadTask
                uploadTask = Task { await prev?.value; await self.upload(item, destination: url) }
            }
        default: break
        }
    }

    private func decodeClock(_ value: [String: Any]) throws -> CaptureClock {
        var m = try JSONDecoder().decode(CaptureClock.self, from: JSONSerialization.data(withJSONObject: value))
        m.offset_ns -= originNs; m.anchor_coordinator_ns -= originNs
        return m
    }

    private func stopCapture() async {
        guard recording else { return }
        captureGen &+= 1
        await callbacks.onStopCapture()
        statsTask?.cancel(); statsTask = nil; writer.recordStatistics(); recording = false
        do {
            try writer.close()
            let file = try FileHandle(forReadingFrom: directory.appendingPathComponent(sessionID + ".rrd"))
            defer { try? file.close() }
            var hash = SHA256(), count: Int64 = 0
            while let data = try file.read(upToCount: 1 << 20), !data.isEmpty { hash.update(data: data); count += Int64(data.count) }
            let item = RecordingFile(sessionID: sessionID, sha256: hash.finalize().map { String(format: "%02x", $0) }.joined(), byteCount: count)
            try JSONEncoder().encode(item).write(to: directory.appendingPathComponent(sessionID + ".json"), options: .atomic)
            finalized[sessionID] = item
            publish(.ready)
        } catch {
            captureError = "RRD finalization: \(error)"; publish(.error(captureError))
        }
        try? await sendStatus()
        if let item = finalized[sessionID] { try? await announce(item) }
    }

    private func announce(_ item: RecordingFile) async throws {
        try await send(["type": "finalized", "session_id": item.sessionID, "sha256": item.sha256, "byte_count": item.byteCount])
    }

    private func upload(_ item: RecordingFile, destination: String) async {
        do {
            guard let url = URL(string: destination, relativeTo: endpoint("/")) else { return }
            var req = URLRequest(url: url); req.httpMethod = "POST"
            req.setValue(item.sha256, forHTTPHeaderField: "X-Content-SHA256")
            req.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
            let (_, resp) = try await URLSession.shared.upload(for: req, fromFile: directory.appendingPathComponent(item.sessionID + ".rrd"))
            guard (resp as? HTTPURLResponse)?.statusCode == 200 else { throw RuntimeError("RRD upload rejected") }
        } catch {
            let msg = "RRD transfer: \(error)"; publish(.error(msg))
            try? await send(["type": "transfer_failed", "session_id": item.sessionID, "error": msg])
        }
    }

    private func send(_ value: [String: Any]) async throws {
        guard let socket else { throw RuntimeError("control disconnected") }
        try await socket.send(.data(try JSONSerialization.data(withJSONObject: value)))
    }

    private func sendStatus() async throws {
        let stats = writer.snapshot(), error = captureError.isEmpty ? stats.error : captureError
        try await send(["type": "status", "state": recording ? "recording" : "ready", "session_id": sessionID, "archive_bytes": stats.archiveBytes, "error": error])
        publish(error.isEmpty ? (recording ? .streaming : .ready) : .error(error))
    }

    private func publish(_ state: NodeRuntimeState) { callbacks.onStateChange(state, writer.snapshot().samples) }
}

private struct RecordingFile: Codable, Sendable { let sessionID, sha256: String; let byteCount: Int64 }
