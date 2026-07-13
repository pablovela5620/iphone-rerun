import Foundation

/// Bounded exponential backoff with jitter for reconnect pacing:
/// 0.5s, 1s, 2s, 4s, 8s, 8s, ... each ±jitterFraction, forever.
public struct BackoffSchedule {
    private let base: Double
    private let cap: Double
    private let jitterFraction: Double
    private let random: (ClosedRange<Double>) -> Double
    private var attempt: Int = 0

    public init(
        base: Double = 0.5,
        cap: Double = 8.0,
        jitterFraction: Double = 0.2,
        random: @escaping (ClosedRange<Double>) -> Double = { Double.random(in: $0) }
    ) {
        self.base = base
        self.cap = cap
        self.jitterFraction = jitterFraction
        self.random = random
    }

    public mutating func nextDelay() -> Double {
        let raw = min(base * pow(2.0, Double(attempt)), cap)
        attempt += 1
        let jitter = raw * jitterFraction
        return max(0, random(-jitter...jitter) + raw)
    }

    public mutating func reset() {
        attempt = 0
    }
}
