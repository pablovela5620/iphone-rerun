import Foundation
import Network
import StreamCore

enum ClientState: Equatable {
    case discovering
    case connecting(String)
    case streaming(String)
    case reconnecting(delay: Double)
    case failed(String)

    var label: String {
        switch self {
        case .discovering: "discovering"
        case .connecting(let endpoint): "connecting to \(endpoint)"
        case .streaming(let endpoint): "streaming to \(endpoint)"
        case .reconnecting(let delay): String(format: "reconnecting in %.1fs", delay)
        case .failed(let message): "failed: \(message)"
        }
    }
}

/// Owns Bonjour discovery and the single TCP connection to the coordinator.
/// Lifecycle is fully automatic: browse -> connect -> hello -> stream;
/// on any failure, bounded exponential backoff and reconnect, forever.
/// All state mutation happens on `queue`.
final class CoordinatorClient: @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.emve.iphonererun.client")
    private let deviceID: String
    private let model: String
    private let camera: String

    private var browser: NWBrowser?
    private var connection: NWConnection?
    private var latestEndpoint: NWEndpoint?
    private var backoff = BackoffSchedule()
    private var reconnectPending = false
    private var generation = 0
    private var sentCount = 0

    var onStateChange: (@Sendable (ClientState) -> Void)?
    var onStreamingStarted: (@Sendable () -> Void)?
    var onStreamingStopped: (@Sendable () -> Void)?
    var onSampleSent: (@Sendable (Int) -> Void)?
    var onReconnect: (@Sendable () -> Void)?

    init(deviceID: String, model: String, camera: String) {
        self.deviceID = deviceID
        self.model = model
        self.camera = camera
    }

    func start() {
        queue.async { self.startBrowser() }
    }

    func sendVideoSample(ptsNs: Int64, keyframe: Bool, payload: Data, arkit: ArkitPoseHeader? = nil) {
        queue.async {
            guard let connection = self.connection, connection.state == .ready else { return }
            let frame = MessageFraming.encodeVideoSample(
                deviceID: self.deviceID, ptsNs: ptsNs, keyframe: keyframe, payload: payload,
                arkit: arkit
            )
            let generation = self.generation
            connection.send(content: frame, completion: .contentProcessed { [weak self] error in
                guard let self else { return }
                self.queue.async {
                    guard generation == self.generation else { return }
                    if let error {
                        appLog.error("client: send failed: \(error)")
                        self.handleConnectionLost()
                    } else {
                        self.sentCount += 1
                        self.onSampleSent?(self.sentCount)
                    }
                }
            })
        }
    }

    // MARK: - Discovery

    private func startBrowser() {
        guard browser == nil else { return }
        let parameters = NWParameters()
        parameters.includePeerToPeer = false
        let browser = NWBrowser(
            for: .bonjour(type: "_iphone-rerun._tcp", domain: nil),
            using: parameters
        )
        self.browser = browser
        onStateChange?(.discovering)
        appLog.info("client: browsing for _iphone-rerun._tcp")
        browser.browseResultsChangedHandler = { [weak self] results, _ in
            guard let self else { return }
            self.queue.async {
                guard let result = results.first else {
                    self.latestEndpoint = nil
                    return
                }
                self.latestEndpoint = result.endpoint
                if self.connection == nil && !self.reconnectPending {
                    self.openConnection(to: result.endpoint)
                }
            }
        }
        browser.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            self.queue.async {
                if case .failed(let error) = state {
                    appLog.error("client: browser failed: \(error), restarting")
                    self.browser?.cancel()
                    self.browser = nil
                    self.startBrowser()
                }
            }
        }
        browser.start(queue: queue)
    }

    // MARK: - Connection

    private func openConnection(to endpoint: NWEndpoint) {
        connection?.cancel()
        generation += 1
        let generation = self.generation
        let connection = NWConnection(to: endpoint, using: .tcp)
        self.connection = connection
        onStateChange?(.connecting("\(endpoint)"))
        appLog.info("client: connecting to \(endpoint)")
        connection.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            self.queue.async {
                guard generation == self.generation else { return }
                switch state {
                case .ready:
                    self.backoff.reset()
                    self.sentCount = 0
                    let hello = MessageFraming.encodeHello(
                        deviceID: self.deviceID, model: self.model, camera: self.camera
                    )
                    connection.send(content: hello, completion: .contentProcessed { [weak self] error in
                        guard let self, let error else { return }
                        self.queue.async {
                            guard generation == self.generation else { return }
                            appLog.error("client: hello send failed: \(error)")
                            self.handleConnectionLost()
                        }
                    })
                    appLog.info("client: connected, hello sent")
                    self.onStateChange?(.streaming("\(endpoint)"))
                    self.onStreamingStarted?()
                case .failed(let error):
                    appLog.error("client: connection failed: \(error)")
                    self.handleConnectionLost()
                case .waiting(let error):
                    // A refused connect (coordinator briefly down) parks the
                    // connection here waiting for a path change that never
                    // comes when the server returns on the same path. Treat
                    // it as a failure and retry on our own backoff.
                    appLog.info("client: waiting (\(error)), retrying via backoff")
                    self.handleConnectionLost()
                case .cancelled:
                    break
                default:
                    break
                }
            }
        }
        // Watchdog: a connect that neither succeeds nor fails within 10s is
        // abandoned and retried through the backoff path.
        queue.asyncAfter(deadline: .now() + 10) { [weak self] in
            guard let self else { return }
            guard generation == self.generation, let current = self.connection,
                  current === connection, current.state != .ready else { return }
            appLog.info("client: connect watchdog fired, retrying")
            self.handleConnectionLost()
        }
        // Detect server-side close: a read completing with EOF or error.
        connection.receive(minimumIncompleteLength: 1, maximumLength: 1) { [weak self] _, _, isComplete, error in
            guard let self else { return }
            self.queue.async {
                guard generation == self.generation else { return }
                if isComplete || error != nil {
                    appLog.info("client: server closed connection")
                    self.handleConnectionLost()
                }
            }
        }
        connection.start(queue: queue)
    }

    private func handleConnectionLost() {
        guard !reconnectPending else { return }
        connection?.cancel()
        connection = nil
        generation += 1
        onStreamingStopped?()
        onReconnect?()
        reconnectPending = true
        let delay = backoff.nextDelay()
        onStateChange?(.reconnecting(delay: delay))
        appLog.info(String(format: "client: reconnecting in %.2fs", delay))
        queue.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self else { return }
            self.reconnectPending = false
            if let endpoint = self.latestEndpoint {
                self.openConnection(to: endpoint)
            } else {
                self.onStateChange?(.discovering)
            }
        }
    }
}
