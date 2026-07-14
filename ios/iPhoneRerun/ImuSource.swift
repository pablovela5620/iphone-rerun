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
        manager.accelerometerUpdateInterval = 0.01
        manager.gyroUpdateInterval = 0.01
        manager.startGyroUpdates(to: queue) { [weak self] data, _ in
            guard let self, let rotation = data?.rotationRate else { return }
            self.state.withLock { $0.latestGyro = (rotation.x, rotation.y, rotation.z) }
        }
        manager.startAccelerometerUpdates(to: queue) { [weak self] data, _ in
            guard let self, let data else { return }
            let values = self.state.withLock { state in
                (state.callback, state.latestGyro)
            }
            guard let callback = values.0, let gyro = values.1 else { return }
            callback(
                Int64((data.timestamp * 1_000_000_000).rounded()),
                (data.acceleration.x, data.acceleration.y, data.acceleration.z),
                gyro
            )
        }
    }

    func stop() {
        manager.stopAccelerometerUpdates()
        manager.stopGyroUpdates()
        state.withLock { $0.latestGyro = nil }
    }
}
