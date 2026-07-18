import Foundation
import Synchronization

public protocol EpochStore: Sendable {
    func load() -> UInt64
    func store(_ epoch: UInt64)
}

private let epochAllocationLock = Mutex<Void>(())

public extension EpochStore {
    /// Persists the next epoch before returning it to a capture session.
    func next() -> UInt64 {
        epochAllocationLock.withLock { _ in
            let lastUsed = load()
            precondition(lastUsed < UInt64.max, "stream epoch exhausted")
            let nextEpoch = lastUsed + 1
            store(nextEpoch)
            return nextEpoch
        }
    }
}

public final class UserDefaultsEpochStore: EpochStore, @unchecked Sendable {
    private let defaults: UserDefaults
    private let key: String

    public init(defaults: UserDefaults = .standard, key: String = "StreamCore.lastUsedEpoch") {
        self.defaults = defaults
        self.key = key
    }

    public func load() -> UInt64 {
        (defaults.object(forKey: key) as? NSNumber)?.uint64Value ?? 0
    }

    public func store(_ epoch: UInt64) {
        defaults.set(NSNumber(value: epoch), forKey: key)
        defaults.synchronize()
    }
}

public final class InMemoryEpochStore: EpochStore, Sendable {
    private let value: Mutex<UInt64>

    public init(lastUsedEpoch: UInt64 = 0) {
        self.value = Mutex(lastUsedEpoch)
    }

    public func load() -> UInt64 {
        value.withLock { $0 }
    }

    public func store(_ epoch: UInt64) {
        value.withLock { $0 = epoch }
    }
}
