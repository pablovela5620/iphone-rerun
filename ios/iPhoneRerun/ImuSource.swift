import CoreMotion
import Foundation
import Synchronization
import simd

final class ImuSource: @unchecked Sendable {
    private struct State: ~Copyable {
        var onSample: (@Sendable (Int64, (Double, Double, Double), (Double, Double, Double)) -> Void)?
        var onAttitude: (@Sendable (Int64, simd_quatf) -> Void)?
        var latestGyro: (Double, Double, Double)?
        var generation: UInt64 = 0, active = false
    }
    private let manager = CMMotionManager(), state = Mutex(State())
    private let queue: OperationQueue = {
        let q = OperationQueue(); q.name = "com.emve.iphonererun.imu"; q.maxConcurrentOperationCount = 1; q.qualityOfService = .userInteractive; return q
    }()

    func setCallbacks(sample: (@Sendable (Int64, (Double, Double, Double), (Double, Double, Double)) -> Void)?,
                      attitude: (@Sendable (Int64, simd_quatf) -> Void)?) {
        state.withLock { $0.onSample = sample; $0.onAttitude = attitude }
    }

    func start(includeAttitude: Bool = false) {
        guard manager.isAccelerometerAvailable, manager.isGyroAvailable, !manager.isAccelerometerActive else { return }
        let gen: UInt64 = state.withLock { $0.generation &+= 1; $0.active = true; $0.latestGyro = nil; return $0.generation }
        manager.accelerometerUpdateInterval = 0.01; manager.gyroUpdateInterval = 0.01; manager.deviceMotionUpdateInterval = 1.0 / 30.0
        manager.startGyroUpdates(to: queue) { [weak self] data, _ in
            guard let self, let r = data?.rotationRate else { return }
            self.state.withLock { if $0.active && $0.generation == gen { $0.latestGyro = (r.x, r.y, r.z) } }
        }
        manager.startAccelerometerUpdates(to: queue) { [weak self] data, _ in
            guard let self, let data else { return }
            self.state.withLock { s in
                guard s.active, s.generation == gen, let cb = s.onSample, let g = s.latestGyro else { return }
                cb(Int64((data.timestamp * 1e9).rounded()), (data.acceleration.x, data.acceleration.y, data.acceleration.z), g)
            }
        }
        if includeAttitude, manager.isDeviceMotionAvailable {
            manager.startDeviceMotionUpdates(using: .xArbitraryZVertical, to: queue) { [weak self] m, _ in
                guard let self, let m else { return }
                self.state.withLock { s in
                    guard s.active, s.generation == gen, let cb = s.onAttitude else { return }
                    let q = m.attitude.quaternion
                    cb(Int64((m.timestamp * 1e9).rounded()), simd_quatf(ix: Float(q.x), iy: Float(q.y), iz: Float(q.z), r: Float(q.w)))
                }
            }
        }
    }

    func stop() {
        state.withLock { $0.active = false; $0.generation &+= 1; $0.latestGyro = nil }
        manager.stopAccelerometerUpdates(); manager.stopGyroUpdates(); manager.stopDeviceMotionUpdates()
    }
}
