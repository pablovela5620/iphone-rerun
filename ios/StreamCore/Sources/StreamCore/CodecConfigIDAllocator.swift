import Synchronization

/// Process-local allocator shared by every encoder owned by one sensor node.
public final class CodecConfigIDAllocator: Sendable {
    private let nextID = Mutex<UInt32>(0)

    public init() {}

    /// Returns a nonzero identifier that is newer than every prior allocation.
    public func allocate() -> UInt32 {
        nextID.withLock { nextID in
            precondition(nextID < UInt32.max, "codec configuration identifiers exhausted")
            nextID += 1
            return nextID
        }
    }
}
