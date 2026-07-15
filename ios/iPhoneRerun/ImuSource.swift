import CoreMotion
import Foundation
import Synchronization

/// Thin iOS-only CoreMotion adapter. StreamCore owns identity, buffering, and I/O.
final class ImuSource: @unchecked Sendable {
    typealias SampleCallback = @Sendable (
        _ timestampNs: Int64,
        _ accel: (x: Double, y: Double, z: Double),
        _ gyro: (x: Double, y: Double, z: Double)
    ) -> Void

    private struct State: ~Copyable {
        var callback: SampleCallback?
        var latestGyro: (x: Double, y: Double, z: Double)?
        var generation: UInt64 = 0
        var active = false
    }

    private let manager = CMMotionManager()
    private let queue: OperationQueue = {
        let queue = OperationQueue()
        queue.name = "com.emve.iphonererun.imu"
        queue.maxConcurrentOperationCount = 1
        queue.qualityOfService = .userInteractive
        return queue
    }()
    private let state = Mutex(State())

    var isAvailable: Bool {
        manager.isAccelerometerAvailable && manager.isGyroAvailable
    }

    var onSample: SampleCallback? {
        get { state.withLock { $0.callback } }
        set { state.withLock { $0.callback = newValue } }
    }

    func start() {
        guard isAvailable, !manager.isAccelerometerActive else { return }
        let generation = state.withLock { state in
            state.generation &+= 1
            state.active = true
            state.latestGyro = nil
            let generation = state.generation
            return generation
        }
        manager.accelerometerUpdateInterval = 0.01
        manager.gyroUpdateInterval = 0.01
        manager.startGyroUpdates(to: queue) { [weak self] data, _ in
            guard let self, let rotation = data?.rotationRate else { return }
            self.state.withLock { state in
                guard state.active, state.generation == generation else { return }
                state.latestGyro = (rotation.x, rotation.y, rotation.z)
            }
        }
        manager.startAccelerometerUpdates(to: queue) { [weak self] data, _ in
            guard let self, let data else { return }
            self.state.withLock { state in
                guard
                    state.active,
                    state.generation == generation,
                    let callback = state.callback,
                    let gyro = state.latestGyro
                else { return }
                callback(
                    Int64((data.timestamp * 1_000_000_000).rounded()),
                    (data.acceleration.x, data.acceleration.y, data.acceleration.z),
                    gyro
                )
            }
        }
    }

    func stop() {
        state.withLock { state in
            state.active = false
            state.generation &+= 1
            state.latestGyro = nil
        }
        manager.stopAccelerometerUpdates()
        manager.stopGyroUpdates()
    }
}
