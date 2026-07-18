import Darwin

public enum NodeClock {
    public static let clockDomainID = "mach_absolute"

    /// Monotonic nanoseconds in the mach absolute/uptime clock domain used by
    /// AVFoundation `CMSampleBuffer` presentation timestamps.
    public static func nowNanoseconds() -> Int64 {
        Int64(clock_gettime_nsec_np(CLOCK_UPTIME_RAW))
    }
}
