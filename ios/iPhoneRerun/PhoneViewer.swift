import SwiftUI
import WebKit

struct PhoneViewer: UIViewRepresentable {
    @Environment(\.scenePhase) private var phase

    final class Coordinator: NSObject, WKNavigationDelegate, WKScriptMessageHandler {
        let server = LocalViewerServer()
        var backgroundedAt: Date?

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            webView.reload()
        }

        func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
            if let line = message.body as? String { appLog.info("viewer: \(line)") }
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.defaultWebpagePreferences.preferredContentMode = .desktop
        config.allowsInlineMediaPlayback = true
        config.mediaTypesRequiringUserActionForPlayback = []
        config.userContentController.add(context.coordinator, name: "app")
        let view = WKWebView(frame: .zero, configuration: config)
        view.scrollView.bounces = false
        view.navigationDelegate = context.coordinator
        view.scrollView.contentInsetAdjustmentBehavior = .never
        view.scrollView.isScrollEnabled = false
        view.isOpaque = false
        if let server = context.coordinator.server {
            Task { @MainActor [weak view] in
                do {
                    let port = try await server.start()
                    if let url = URL(string: "http://127.0.0.1:\(port)/viewer.html") {
                        let target = ProcessInfo.processInfo.operatingSystemVersion.majorVersion < 27 ? url.appending(queryItems: [URLQueryItem(name: "backend", value: "webgl")]) : url
                        view?.load(URLRequest(url: target))
                    }
                } catch { appLog.error("Viewer failed: \(error)") }
            }
        }
        return view
    }

    func updateUIView(_ view: WKWebView, context: Context) {
        if phase == .background {
            context.coordinator.backgroundedAt = Date()
        } else if phase == .active, let since = context.coordinator.backgroundedAt {
            context.coordinator.backgroundedAt = nil
            let away = Date().timeIntervalSince(since)
            view.evaluateJavaScript("window.__robocapResume(\(away)); true") { [weak view] _, error in
                if error != nil { view?.reload() }
            }
        }
    }
}
