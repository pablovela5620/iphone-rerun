import Synchronization

/// A synchronous, bounded FIFO for capture paths which must never suspend.
public final class BoundedSampleQueue<Element: Sendable>: Sendable {
    private struct State: ~Copyable {
        var elements: [Element] = []
        var waiters: [CheckedContinuation<Element?, Never>] = []
        var dropCount: UInt64 = 0
        var finished = false
    }

    public let capacity: Int
    private let state: Mutex<State>

    public init(capacity: Int) {
        precondition(capacity > 0, "queue capacity must be positive")
        self.capacity = capacity
        self.state = Mutex(State())
    }

    public var count: Int {
        state.withLock { $0.elements.count }
    }

    public var dropCount: UInt64 {
        state.withLock { $0.dropCount }
    }

    /// Enqueues immediately. If full, the oldest unsent element is evicted.
    public func enqueue(_ element: Element) {
        let waiter = state.withLock { state -> CheckedContinuation<Element?, Never>? in
            guard !state.finished else { return nil }
            if !state.waiters.isEmpty {
                return state.waiters.removeFirst()
            }
            if state.elements.count == capacity {
                state.elements.removeFirst()
                state.dropCount += 1
            }
            state.elements.append(element)
            return nil
        }
        waiter?.resume(returning: element)
    }

    /// Suspends until an element is available, or returns nil after finish().
    public func next() async -> Element? {
        await withCheckedContinuation { continuation in
            let result = state.withLock { state -> Element?? in
                if !state.elements.isEmpty {
                    return .some(state.elements.removeFirst())
                }
                if state.finished {
                    return .some(nil)
                }
                state.waiters.append(continuation)
                return nil
            }
            if let result {
                continuation.resume(returning: result)
            }
        }
    }

    /// Removes all currently queued elements and returns how many were discarded.
    @discardableResult
    public func discardAll() -> Int {
        state.withLock { state in
            let discarded = state.elements.count
            state.elements.removeAll(keepingCapacity: true)
            return discarded
        }
    }

    /// Ends pending/future dequeues. Enqueue becomes a no-op.
    public func finish() {
        let waiters = state.withLock { state in
            state.finished = true
            let waiters = state.waiters
            state.waiters.removeAll()
            return waiters
        }
        for waiter in waiters {
            waiter.resume(returning: nil)
        }
    }
}
