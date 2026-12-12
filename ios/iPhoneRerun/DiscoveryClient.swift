import Foundation
import Network
import StreamCore

final class DiscoveryClient: @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.emve.iphonererun.discovery")
    private var browser: NWBrowser?, resolver: NWConnection?
    private var selected, latest: NWEndpoint?
    private var retryPending = false, backoff = BackoffSchedule(), generation = 0
    var onResolved: (@Sendable (String, Int) -> Void)?
    var onLost: (@Sendable () -> Void)?

    func start() { queue.async { self.startBrowser() } }
    func stop() {
        queue.async {
            self.generation += 1; self.resolver?.cancel(); self.browser?.cancel()
            self.resolver = nil; self.browser = nil; self.selected = nil; self.latest = nil; self.retryPending = false
        }
    }

    private func startBrowser() {
        guard browser == nil else { return }
        let b = NWBrowser(for: .bonjour(type: "_iphone-rerun._tcp", domain: nil), using: .tcp)
        browser = b
        b.browseResultsChangedHandler = { [weak self] results, _ in
            guard let self else { return }
            self.queue.async { self.update(results) }
        }
        b.stateUpdateHandler = { [weak self] state in
            guard let self, case .failed(let err) = state else { return }
            self.queue.async { appLog.error("discovery: browser failed: \(err), restarting"); self.browser?.cancel(); self.browser = nil; self.startBrowser() }
        }
        appLog.info("discovery: browsing for _iphone-rerun._tcp")
        b.start(queue: queue)
    }

    private func update(_ results: Set<NWBrowser.Result>) {
        guard let endpoint = results.first?.endpoint else {
            latest = nil
            if selected != nil {
                generation += 1; selected = nil; resolver?.cancel(); resolver = nil; retryPending = false; onLost?()
            }
            return
        }
        latest = endpoint
        guard endpoint != selected else { return }
        selected = endpoint
        resolve(endpoint)
    }

    private func resolve(_ endpoint: NWEndpoint) {
        resolver?.cancel(); retryPending = false; generation += 1
        let params = NWParameters.tcp
        (params.defaultProtocolStack.internetProtocol as? NWProtocolIP.Options)?.version = .v4
        let gen = generation, conn = NWConnection(to: endpoint, using: params)
        resolver = conn
        conn.stateUpdateHandler = { [weak self, weak conn] state in
            guard let self, let conn else { return }
            self.queue.async {
                guard gen == self.generation else { return }
                switch state {
                case .ready:
                    guard case .hostPort(let host, let port) = conn.currentPath?.remoteEndpoint else {
                        self.fail(conn, gen, "resolved connection has no host/port"); return
                    }
                    self.backoff.reset()
                    // Strip interface scope suffix (%en0) that Network attaches to IPv4 endpoints.
                    let hostStr: String = switch host {
                    case .ipv4(let a): a.rawValue.map(String.init).joined(separator: ".")
                    case .name(let n, _): n
                    default: String(describing: host)
                    }
                    appLog.info("discovery: resolved \(endpoint) to \(hostStr):\(port.rawValue)")
                    self.onResolved?(hostStr, Int(port.rawValue))
                    conn.cancel(); self.resolver = nil
                case .failed(let err): self.fail(conn, gen, "resolution failed: \(err)")
                case .waiting(let err): self.fail(conn, gen, "resolution waiting: \(err)")
                default: break
                }
            }
        }
        conn.start(queue: queue)
        queue.asyncAfter(deadline: .now() + 10) { [weak self, weak conn] in
            guard let self, let conn, gen == self.generation, self.resolver === conn, conn.state != .ready else { return }
            self.fail(conn, gen, "resolution watchdog fired")
        }
    }

    private func fail(_ conn: NWConnection, _ gen: Int, _ reason: String) {
        guard gen == generation, resolver === conn else { return }
        appLog.error("discovery: \(reason)")
        conn.cancel(); resolver = nil; selected = nil; generation += 1
        guard !retryPending else { return }
        retryPending = true
        let retryGen = generation, delay = backoff.nextDelay()
        appLog.info(String(format: "discovery: retrying resolution in %.2fs", delay))
        queue.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self, retryGen == self.generation else { return }
            self.retryPending = false
            if let ep = self.latest { self.selected = ep; self.resolve(ep) }
        }
    }
}
