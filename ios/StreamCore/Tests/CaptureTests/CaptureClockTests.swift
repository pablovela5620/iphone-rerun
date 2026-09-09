import Testing
@testable import StreamCore

@Test func affineClockPreservesKnownProbeMapping() throws {
    var clock = CaptureClock()
    clock.offset_ns = 10_000_000
    clock.anchor_coordinator_ns = 1_000_000_000
    clock.drift_ppm = 20
    #expect(clock.map(990_000_000) == 1_000_000_000)
    #expect(clock.map(1_990_000_000) == 2_000_020_000)
}
