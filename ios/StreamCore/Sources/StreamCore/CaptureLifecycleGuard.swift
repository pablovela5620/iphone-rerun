public enum CaptureLifecycleGuard {
    public static func isCurrent(
        active: Bool,
        generation: UInt64,
        callbackGeneration: UInt64
    ) -> Bool {
        active && generation == callbackGeneration
    }
}
