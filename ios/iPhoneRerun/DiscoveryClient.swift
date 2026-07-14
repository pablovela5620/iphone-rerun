import Foundation
import Network

/// Discovers the coordinator over Bonjour and resolves service endpoints to
/// the concrete host/port required by the gRPC transport.
final class DiscoveryClient: @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.emve.iphonererun.discovery")
    private var browser: NWBrowser?
    private var resolver: NWConnection?
    private var selectedEndpoint: NWEndpoint?
    private var generation = 0

    var onResolved: (@Sendable (_ host: String, _ port: Int) -> Void)?
    var onLost: (@Sendable () -> Void)?

    func start() {
        queue.async { self.startBrowser() }
    }

    func stop() {
        queue.async {
            self.generation += 1
            self.resolver?.cancel()
            self.browser?.cancel()
            self.resolver = nil
            self.browser = nil
            self.selectedEndpoint = nil
        }
    }

    private func startBrowser() {
        guard browser == nil else { return }
        let browser = NWBrowser(
            for: .bonjour(type: "_iphone-rerun._tcp", domain: nil),
            using: .tcp
        )
        self.browser = browser
        browser.browseResultsChangedHandler = { [weak self] results, _ in
            guard let self else { return }
            self.queue.async { self.update(results: results) }
        }
        browser.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            self.queue.async {
                if case .failed(let error) = state {
                    appLog.error("discovery: browser failed: \(error), restarting")
                    self.browser?.cancel()
                    self.browser = nil
                    self.startBrowser()
                }
            }
        }
        appLog.info("discovery: browsing for _iphone-rerun._tcp")
        browser.start(queue: queue)
    }

    private func update(results: Set<NWBrowser.Result>) {
        guard let endpoint = results.first?.endpoint else {
            if selectedEndpoint != nil {
                selectedEndpoint = nil
                resolver?.cancel()
                resolver = nil
                onLost?()
            }
            return
        }
        guard endpoint != selectedEndpoint else { return }
        selectedEndpoint = endpoint
        resolve(endpoint)
    }

    private func resolve(_ endpoint: NWEndpoint) {
        resolver?.cancel()
        generation += 1
        let generation = generation
        let connection = NWConnection(to: endpoint, using: .tcp)
        resolver = connection
        connection.stateUpdateHandler = { [weak self, weak connection] state in
            guard let self, let connection else { return }
            self.queue.async {
                guard generation == self.generation else { return }
                switch state {
                case .ready:
                    guard let remote = connection.currentPath?.remoteEndpoint,
                          case .hostPort(let host, let port) = remote else {
                        appLog.error("discovery: resolved connection has no host/port")
                        connection.cancel()
                        return
                    }
                    let hostString = String(describing: host)
                    appLog.info("discovery: resolved \(endpoint) to \(hostString):\(port.rawValue)")
                    self.onResolved?(hostString, Int(port.rawValue))
                    connection.cancel()
                    self.resolver = nil
                case .failed(let error):
                    appLog.error("discovery: resolution failed: \(error)")
                    connection.cancel()
                    self.resolver = nil
                case .waiting(let error):
                    appLog.info("discovery: resolution waiting: \(error)")
                default:
                    break
                }
            }
        }
        connection.start(queue: queue)
    }
}
