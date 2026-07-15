import CoreMotion
import Foundation
import StreamCore
import Synchronization

/// Thin iOS-only CoreMotion adapter. StreamCore owns identity, buffering, and I/O.
final class ImuSource: @unchecked Sendable {
    typealias SampleCallback = @Sendable (
        _ timestampNs: Int64,
        _ accel: (x: Double, y: Double, z: Double),
        _ gyro: (x: Double, y: Double, z: Double)
    ) -> Void
    typealias AttitudeCallback = @Sendable (
        _ timestampNs: Int64,
        _ quaternion: (x: Double, y: Double, z: Double, w: Double)
    ) -> Void

    private struct State: ~Copyable {
        var callback: SampleCallback?
        var attitudeCallback: AttitudeCallback?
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

    var isAttitudeAvailable: Bool { manager.isDeviceMotionAvailable }

    var onSample: SampleCallback? {
        get { state.withLock { $0.callback } }
        set { state.withLock { $0.callback = newValue } }
    }

    var onAttitude: AttitudeCallback? {
        get { state.withLock { $0.attitudeCallback } }
        set { state.withLock { $0.attitudeCallback = newValue } }
    }

    func start(includeAttitude: Bool = false) {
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
        manager.deviceMotionUpdateInterval = 1.0 / 30.0
        manager.startGyroUpdates(to: queue) { [weak self] data, _ in
            guard let self, let rotation = data?.rotationRate else { return }
            self.state.withLock { state in
                guard CaptureLifecycleGuard.isCurrent(
                    active: state.active,
                    generation: state.generation,
                    callbackGeneration: generation
                ) else { return }
                state.latestGyro = (rotation.x, rotation.y, rotation.z)
            }
        }
        manager.startAccelerometerUpdates(to: queue) { [weak self] data, _ in
            guard let self, let data else { return }
            self.state.withLock { state in
                guard
                    CaptureLifecycleGuard.isCurrent(
                        active: state.active,
                        generation: state.generation,
                        callbackGeneration: generation
                    ),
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
        if includeAttitude, manager.isDeviceMotionAvailable {
            manager.startDeviceMotionUpdates(
                using: .xArbitraryZVertical,
                to: queue
            ) { [weak self] motion, _ in
                guard let self, let motion else { return }
                self.state.withLock { state in
                    guard
                        CaptureLifecycleGuard.isCurrent(
                            active: state.active,
                            generation: state.generation,
                            callbackGeneration: generation
                        ),
                        let callback = state.attitudeCallback
                    else { return }
                    let quaternion = motion.attitude.quaternion
                    callback(
                        Int64((motion.timestamp * 1_000_000_000).rounded()),
                        (quaternion.x, quaternion.y, quaternion.z, quaternion.w)
                    )
                }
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
        manager.stopDeviceMotionUpdates()
    }
}
