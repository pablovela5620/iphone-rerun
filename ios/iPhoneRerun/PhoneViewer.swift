import Foundation
import Network
import SwiftUI
import WebKit

/// Loopback 127.0.0.1 HTTP server serving bundled `viewer/` and Application Support `phone.rbl`
/// so WKWebView gets a secure context for WebCodecs/WebGL.
fileprivate final class LocalViewerServer: @unchecked Sendable {
    private static let mime = ["html": "text/html; charset=utf-8", "js": "application/javascript; charset=utf-8", "wasm": "application/wasm"]
    private let queue = DispatchQueue(label: "iphone.local-viewer-server", qos: .userInitiated), rootDir: URL
    private var listener: NWListener?
    private var startCont: CheckedContinuation<UInt16, Error>?
    deinit { listener?.cancel() }

    init?() {
        guard let url = Bundle.main.resourceURL?.appendingPathComponent("viewer", isDirectory: true) else { return nil }
        rootDir = url
    }

    func start() async throws -> UInt16 {
        let params = NWParameters.tcp
        params.requiredLocalEndpoint = .hostPort(host: .ipv4(.loopback), port: .any)
        let listener = try NWListener(using: params)
        self.listener = listener
        let port: UInt16 = try await withCheckedThrowingContinuation { cont in
            self.startCont = cont
            listener.stateUpdateHandler = { [weak self] state in
                guard let self, let c = self.startCont else { return }
                if case .ready = state { self.startCont = nil; c.resume(returning: listener.port?.rawValue ?? 0) }
                else if case .failed(let err) = state { self.startCont = nil; c.resume(throwing: err) }
            }
            listener.newConnectionHandler = { [weak self] in self?.serve($0) }
            listener.start(queue: queue)
        }
        print("LocalViewerServer: http=127.0.0.1:\(port) root=\(rootDir.path)")
        return port
    }

    private func serve(_ conn: NWConnection) {
        conn.start(queue: queue)
        conn.receive(minimumIncompleteLength: 1, maximumLength: 16384) { [weak self] data, _, _, err in
            guard let self, err == nil, let data,
                  let parts = String(data: data, encoding: .utf8)?.split(separator: "\r\n").first?.split(separator: " "),
                  parts.count >= 2 else { conn.cancel(); return }
            let raw = String(parts[1]).split(separator: "?", maxSplits: 1).first.map(String.init) ?? ""
            let rel = (raw.isEmpty || raw == "/" ? "viewer.html" : raw).trimmingCharacters(in: CharacterSet(charactersIn: "/"))
            let file = rel == "phone.rbl" ? URL.applicationSupportDirectory.appendingPathComponent(rel) : rootDir.appendingPathComponent(rel)
            let (status, mime, body): (String, String, Data) =
                rel.contains("..") ? ("403 Forbidden", "text/plain", Data("forbidden".utf8)) :
                (try? Data(contentsOf: file)).map { ("200 OK", Self.mime[file.pathExtension.lowercased()] ?? "application/octet-stream", $0) }
                ?? ("404 Not Found", "text/plain", Data("not found".utf8))
            let hdr = "HTTP/1.1 \(status)\r\nContent-Type: \(mime)\r\nContent-Length: \(body.count)\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n"
            conn.send(content: Data(hdr.utf8) + body, completion: .contentProcessed { _ in conn.cancel() })
        }
    }
}

struct PhoneViewer: UIViewRepresentable {
    @Environment(\.scenePhase) private var phase

    final class Coordinator: NSObject, WKNavigationDelegate, WKScriptMessageHandler {
        fileprivate let server = LocalViewerServer()
        var backgroundedAt: Date?
        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { webView.reload() }
        func userContentController(_ c: WKUserContentController, didReceive m: WKScriptMessage) {
            if let line = m.body as? String { appLog.info("viewer: \(line)") }
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        // Desktop content mode suppresses Rerun's mobile warning banner on iPhone.
        config.defaultWebpagePreferences.preferredContentMode = .desktop
        config.allowsInlineMediaPlayback = true
        config.mediaTypesRequiringUserActionForPlayback = []
        config.userContentController.add(context.coordinator, name: "app")
        let view = WKWebView(frame: .zero, configuration: config)
        view.navigationDelegate = context.coordinator
        view.scrollView.bounces = false; view.scrollView.isScrollEnabled = false; view.scrollView.contentInsetAdjustmentBehavior = .never
        view.isOpaque = false
        if let server = context.coordinator.server {
            Task { @MainActor [weak view] in
                do {
                    let port = try await server.start()
                    if let url = URL(string: "http://127.0.0.1:\(port)/viewer.html") {
                        // Below iOS 27 WebKit WebGPU fails view queue.submit validation, leaving views black.
                        let target = ProcessInfo.processInfo.operatingSystemVersion.majorVersion < 27
                            ? url.appending(queryItems: [URLQueryItem(name: "backend", value: "webgl")]) : url
                        view?.load(URLRequest(url: target))
                    }
                } catch { appLog.error("Viewer failed: \(error)") }
            }
        }
        return view
    }

    func updateUIView(_ view: WKWebView, context: Context) {
        if phase == .background { context.coordinator.backgroundedAt = Date() }
        else if phase == .active, let since = context.coordinator.backgroundedAt {
            context.coordinator.backgroundedAt = nil
            view.evaluateJavaScript("window.__robocapResume(\(Date().timeIntervalSince(since))); true") { [weak view] _, err in
                if err != nil { view?.reload() }
            }
        }
    }
}
