import Foundation
import Synchronization

public final class RecorderIngress: Sendable {
    private struct State: ~Copyable {
        var queuedBytes = 0
        var failed = false
    }

    private let state = Mutex(State())
    private let capacity: Int
    private let recorder: RecorderActor

    public init(recorder: RecorderActor, capacity: Int = 16 * 1024 * 1024) {
        self.recorder = recorder
        self.capacity = capacity
    }

    @discardableResult
    public func submit(_ sample: RecordedSample) -> Bool {
        let accepted = state.withLock { state -> Bool in
            guard !state.failed, state.queuedBytes + sample.byteCost <= capacity else {
                state.failed = true
                return false
            }
            state.queuedBytes += sample.byteCost
            return true
        }
        guard accepted else {
            Task { await recorder.recordOverflow([sample]) }
            return false
        }
        Task {
            await recorder.record(sample)
            state.withLock { $0.queuedBytes -= sample.byteCost }
        }
        return true
    }
}
