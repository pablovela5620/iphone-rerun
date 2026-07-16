import AVFoundation
import StreamCore
import SwiftUI
import Synchronization
import UIKit

final class SampleBufferDisplayView: UIView {
    override class var layerClass: AnyClass { AVSampleBufferDisplayLayer.self }

    var displayLayer: AVSampleBufferDisplayLayer {
        layer as! AVSampleBufferDisplayLayer
    }

    override init(frame: CGRect) {
        super.init(frame: frame)
        backgroundColor = .black
        displayLayer.videoGravity = .resizeAspect
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError("init(coder:) is unavailable") }
}

final class CameraPreviewContainerView: UIView {
    let displayView = SampleBufferDisplayView()

    override init(frame: CGRect) {
        super.init(frame: frame)
        backgroundColor = .black
        clipsToBounds = true
        addSubview(displayView)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError("init(coder:) is unavailable") }

    override func layoutSubviews() {
        super.layoutSubviews()
        updateDisplayGeometry()
    }

    func updateDisplayGeometry() {
        let orientation = window?.windowScene?.interfaceOrientation ?? .portrait
        let previewOrientation: PreviewInterfaceOrientation
        switch orientation {
        case .portrait: previewOrientation = .portrait
        case .landscapeRight: previewOrientation = .landscapeRight
        case .landscapeLeft: previewOrientation = .landscapeLeft
        case .portraitUpsideDown: previewOrientation = .portraitUpsideDown
        default: previewOrientation = .portrait
        }

        let quarterTurn = orientation == .portrait || orientation == .portraitUpsideDown
        displayView.bounds = CGRect(
            origin: .zero,
            size: quarterTurn
                ? CGSize(width: bounds.height, height: bounds.width)
                : bounds.size
        )
        displayView.center = CGPoint(x: bounds.midX, y: bounds.midY)
        // UIInterfaceOrientation describes the home-indicator edge. With the
        // measured sensor-native image upright when the port is on the right,
        // moving that edge from right to bottom (portrait) requires +90° in
        // UIKit's y-down coordinate system.
        displayView.layer.setAffineTransform(
            CGAffineTransform(rotationAngle: previewOrientation.rotationRadians)
        )
    }
}

/// Serializes every interaction with AVSampleBufferVideoRenderer. The mutex
/// invalidates stale generations before queued renderer work can run.
final class PreviewRendererExecutor: @unchecked Sendable {
    private struct SendableSampleBuffer: @unchecked Sendable {
        let value: CMSampleBuffer
    }

    private let queue = DispatchQueue(
        label: "com.emve.iphonererun.preview-renderer",
        qos: .userInteractive
    )
    private let currentGeneration = Mutex<UInt64?>(nil)
    private weak var displayLayer: AVSampleBufferDisplayLayer?
    private weak var model: StreamModel?
    private var firstFrameGeneration: UInt64?

    init(displayLayer: AVSampleBufferDisplayLayer, model: StreamModel) {
        self.displayLayer = displayLayer
        self.model = model
    }

    func activate(generation: UInt64) {
        currentGeneration.withLock { $0 = generation }
        queue.async { [weak self] in
            self?.firstFrameGeneration = nil
        }
    }

    func enqueue(_ sampleBuffer: CMSampleBuffer, generation: UInt64) {
        let sample = SendableSampleBuffer(value: sampleBuffer)
        queue.async { [weak self] in
            guard let self,
                  self.currentGeneration.withLock({ $0 == generation }),
                  let displayLayer = self.displayLayer else { return }
            let renderer = displayLayer.sampleBufferRenderer
            guard renderer.isReadyForMoreMediaData else { return }
            renderer.enqueue(sample.value)
            if renderer.status == .failed {
                appLog.error("preview: renderer FAILED \(String(describing: renderer.error))")
                renderer.flush(removingDisplayedImage: true, completionHandler: nil)
                return
            }
            guard self.firstFrameGeneration != generation else { return }
            self.firstFrameGeneration = generation
            DispatchQueue.main.async { [weak self] in
                guard let self,
                      self.currentGeneration.withLock({ $0 == generation }) else { return }
                self.model?.previewDidDisplayFirstFrame(generation: generation)
            }
        }
    }

    func flush(invalidatedBy generation: UInt64) {
        currentGeneration.withLock { storedGeneration in
            if let activeGeneration = storedGeneration,
               activeGeneration < generation {
                storedGeneration = nil
            }
        }
        queue.async { [weak self] in
            guard let self, let displayLayer = self.displayLayer else { return }
            self.firstFrameGeneration = nil
            let renderer = displayLayer.sampleBufferRenderer
            renderer.flush(removingDisplayedImage: true) { [weak self] in
                DispatchQueue.main.async {
                    self?.model?.previewDidFlush(generation: generation)
                }
            }
        }
    }

    func teardown() {
        queue.async { [weak self] in self?.displayLayer = nil }
    }
}

struct CameraPreviewView: UIViewRepresentable {
    final class Coordinator {
        var executor: PreviewRendererExecutor?
        var installationToken: UInt64?
        weak var model: StreamModel?
    }

    let model: StreamModel

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> CameraPreviewContainerView {
        let view = CameraPreviewContainerView()
        let executor = PreviewRendererExecutor(
            displayLayer: view.displayView.displayLayer,
            model: model
        )
        context.coordinator.executor = executor
        context.coordinator.model = model
        context.coordinator.installationToken = model.installPreviewTargets(
            activate: { generation in executor.activate(generation: generation) },
            enqueue: { sampleBuffer, generation in
                executor.enqueue(sampleBuffer, generation: generation)
            },
            flush: { generation in executor.flush(invalidatedBy: generation) }
        )
        return view
    }

    func updateUIView(_ uiView: CameraPreviewContainerView, context: Context) {
        uiView.updateDisplayGeometry()
    }

    static func dismantleUIView(
        _ uiView: CameraPreviewContainerView,
        coordinator: Coordinator
    ) {
        guard let token = coordinator.installationToken else { return }
        coordinator.installationToken = nil
        coordinator.model?.uninstallPreviewTargets(token: token)
        coordinator.executor?.teardown()
        coordinator.executor = nil
        coordinator.model = nil
    }
}
