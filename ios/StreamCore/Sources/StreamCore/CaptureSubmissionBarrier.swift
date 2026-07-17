import Foundation
import Synchronization

final class CaptureSubmissionBarrier: @unchecked Sendable {
    private let condition = NSCondition()
    private var accepting = false
    private var inFlight = 0

    func activate() {
        condition.lock()
        accepting = true
        condition.unlock()
    }

    func begin() -> Bool {
        condition.lock()
        defer { condition.unlock() }
        guard accepting else { return false }
        inFlight += 1
        return true
    }

    func end() {
        condition.lock()
        inFlight -= 1
        if inFlight == 0 { condition.broadcast() }
        condition.unlock()
    }

    func stopAndWait() {
        condition.lock()
        accepting = false
        while inFlight > 0 { condition.wait() }
        condition.unlock()
    }
}

struct SenderTeardown {
    let finish: () -> Void
    let cancel: () -> Void
    let waitForResult: () async -> Void
}

private final class SenderTeardownWaiter: Sendable {
    private let continuation: Mutex<CheckedContinuation<Void, Never>?>

    init(_ continuation: CheckedContinuation<Void, Never>) {
        self.continuation = Mutex(continuation)
    }

    func resume() {
        let pending = continuation.withLock { continuation in
            defer { continuation = nil }
            return continuation
        }
        pending?.resume()
    }
}

func waitForSenderResult(
    _ task: Task<Void, Never>?,
    timeout: Duration = .seconds(2)
) async {
    guard let task else { return }
    await withCheckedContinuation { continuation in
        let waiter = SenderTeardownWaiter(continuation)
        Task {
            _ = await task.result
            waiter.resume()
        }
        Task {
            try? await Task.sleep(for: timeout)
            waiter.resume()
        }
    }
}
