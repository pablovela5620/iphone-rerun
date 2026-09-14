import Foundation
import Network
import StreamCore

/// Discovers the coordinator over Bonjour and resolves service endpoints to
/// the concrete host/port required by the control connection.
final class DiscoveryClient: @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.emve.iphonererun.discovery")
    private var browser: NWBrowser?
    private var resolver: NWConnection?
    private var selectedEndpoint: NWEndpoint?
    private var latestEndpoint: NWEndpoint?
    private var retryPending = false
    private var backoff = BackoffSchedule()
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
            self.latestEndpoint = nil
            self.retryPending = false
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
            latestEndpoint = nil
            if selectedEndpoint != nil {
                generation += 1
                selectedEndpoint = nil
                resolver?.cancel()
                resolver = nil
                retryPending = false
                onLost?()
            }
            return
        }
        latestEndpoint = endpoint
        guard endpoint != selectedEndpoint else { return }
        selectedEndpoint = endpoint
        resolve(endpoint)
    }

    /// Renders a resolved host in a form the control client accepts. Network
    /// framework attaches the resolving interface as a "%en0" scope suffix,
    /// which is meaningless for same-subnet IPv4 routing and unparseable as
    /// a DNS target.
    static func dialableHost(_ host: NWEndpoint.Host) -> String {
        switch host {
        case .ipv4(let address):
            address.rawValue.map(String.init).joined(separator: ".")
        case .name(let name, _):
            name
        default:
            String(describing: host)
        }
    }

    private func resolve(_ endpoint: NWEndpoint) {
        resolver?.cancel()
        retryPending = false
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
                        self.resolutionFailed(
                            connection: connection,
                            generation: generation,
                            reason: "resolved connection has no host/port"
                        )
                        return
                    }
                    self.backoff.reset()
                    let hostString = Self.dialableHost(host)
                    appLog.info("discovery: resolved \(endpoint) to \(hostString):\(port.rawValue)")
                    self.onResolved?(hostString, Int(port.rawValue))
                    connection.cancel()
                    self.resolver = nil
                case .failed(let error):
                    self.resolutionFailed(
                        connection: connection,
                        generation: generation,
                        reason: "resolution failed: \(error)"
                    )
                case .waiting(let error):
                    self.resolutionFailed(
                        connection: connection,
                        generation: generation,
                        reason: "resolution waiting: \(error)"
                    )
                default:
                    break
                }
            }
        }
        connection.start(queue: queue)
        queue.asyncAfter(deadline: .now() + 10) { [weak self, weak connection] in
            guard let self, let connection else { return }
            guard generation == self.generation,
                  self.resolver === connection,
                  connection.state != .ready else { return }
            self.resolutionFailed(
                connection: connection,
                generation: generation,
                reason: "resolution watchdog fired"
            )
        }
    }

    private func resolutionFailed(
        connection: NWConnection,
        generation: Int,
        reason: String
    ) {
        guard generation == self.generation, resolver === connection else { return }
        appLog.error("discovery: \(reason)")
        connection.cancel()
        resolver = nil
        selectedEndpoint = nil
        self.generation += 1
        scheduleRetry(generation: self.generation)
    }

    private func scheduleRetry(generation: Int) {
        guard !retryPending else { return }
        retryPending = true
        let delay = backoff.nextDelay()
        appLog.info(String(format: "discovery: retrying resolution in %.2fs", delay))
        queue.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self, generation == self.generation else { return }
            self.retryPending = false
            guard let latestEndpoint = self.latestEndpoint else { return }
            self.selectedEndpoint = latestEndpoint
            self.resolve(latestEndpoint)
        }
    }
}
