import Foundation

/// Framework-neutral facts needed to capability-gate the LiDAR dual-camera leg.
public struct DualCameraDepthCandidate: Sendable, Equatable {
    public let isLidar: Bool
    public let pairedWithUltraWide: Bool
    public let width: Int
    public let height: Int
    public let supports30FPS: Bool
    public let isMultiCamSupported: Bool
    public let depthFloat16PixelCounts: [Int]

    public init(
        isLidar: Bool,
        pairedWithUltraWide: Bool,
        width: Int,
        height: Int,
        supports30FPS: Bool,
        isMultiCamSupported: Bool,
        depthFloat16PixelCounts: [Int]
    ) {
        self.isLidar = isLidar
        self.pairedWithUltraWide = pairedWithUltraWide
        self.width = width
        self.height = height
        self.supports30FPS = supports30FPS
        self.isMultiCamSupported = isMultiCamSupported
        self.depthFloat16PixelCounts = depthFloat16PixelCounts
    }
}

public enum DualCameraDepthPolicy {
    /// Returns whether an already-running capture needs its depth output wired.
    public static func shouldWireDepthOutput(
        depthEnabled: Bool,
        sessionRunning: Bool,
        lidarActive: Bool,
        hasDepthOutput: Bool
    ) -> Bool {
        depthEnabled && sessionRunning && lidarActive && !hasDepthOutput
    }

    /// LiDAR is eligible only for the exact supported-set and video/depth format contract.
    public static func eligible(_ candidate: DualCameraDepthCandidate?) -> Bool {
        guard let candidate else { return false }
        return candidate.isLidar
            && candidate.pairedWithUltraWide
            && candidate.width == 1_280
            && candidate.height == 720
            && candidate.supports30FPS
            && candidate.isMultiCamSupported
            && !candidate.depthFloat16PixelCounts.isEmpty
    }

    /// Returns the largest available Float16 depth format by pixel count.
    public static func largestDepthFormatIndex(pixelCounts: [Int]) -> Int? {
        pixelCounts.indices.max { pixelCounts[$0] < pixelCounts[$1] }
    }
}
