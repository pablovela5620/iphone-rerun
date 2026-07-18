import Foundation
import Synchronization

// MCAPWriter is not thread-safe and RecorderActor.record is reentrant across
// its await points, so samples flow through a single drain task: strictly
// sequential and in submission order. Fanning out one Task per sample crashes
// the writer (concurrent Data mutation) and reorders streams.
public final class RecorderIngress: Sendable {
    private struct State: ~Copyable {
        var queuedBytes = 0
        var failed = false
    }

    // Mutex is ~Copyable; the drain task and the ingress share it via a box.
    private final class Shared: Sendable {
        let state = Mutex(State())
    }

    private let shared: Shared
    private let capacity: Int
    private let recorder: RecorderActor
    private let intake: AsyncStream<RecordedSample>.Continuation
    private let drainTask: Task<Void, Never>

    public init(recorder: RecorderActor, capacity: Int = 16 * 1024 * 1024) {
        let shared = Shared()
        let (samples, continuation) = AsyncStream.makeStream(of: RecordedSample.self)
        self.shared = shared
        self.capacity = capacity
        self.recorder = recorder
        self.intake = continuation
        drainTask = Task {
            for await sample in samples {
                await recorder.record(sample)
                shared.state.withLock { $0.queuedBytes -= sample.byteCost }
            }
        }
    }

    deinit { intake.finish() }

    @discardableResult
    public func submit(_ sample: RecordedSample) -> Bool {
        let accepted = shared.state.withLock { state -> Bool in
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
        intake.yield(sample)
        return true
    }

    /// Stop intake and wait until every queued sample has been recorded.
    /// Call before `RecorderActor.finish()` so no sample lands after sealing.
    public func close() async {
        intake.finish()
        await drainTask.value
    }
}
