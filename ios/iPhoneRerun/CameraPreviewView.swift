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

final class PreviewPairContainerView: UIView {
    let cameraPreview = CameraPreviewContainerView()
    let depthPreview = CameraPreviewContainerView()
    private var showsDepth = false

    override init(frame: CGRect) {
        super.init(frame: frame)
        backgroundColor = .clear
        cameraPreview.layer.cornerRadius = 12
        depthPreview.layer.cornerRadius = 12
        depthPreview.isAccessibilityElement = true
        depthPreview.accessibilityIdentifier = "depth-preview"
        addSubview(cameraPreview)
        addSubview(depthPreview)
        setDepthVisible(false)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError("init(coder:) is unavailable") }

    override func layoutSubviews() {
        super.layoutSubviews()
        if showsDepth {
            let spacing: CGFloat = 12
            let availableHeight = max(0, bounds.height - spacing)
            let cameraHeight = min(bounds.width * 9 / 16, availableHeight)
            cameraPreview.frame = CGRect(x: 0, y: 0, width: bounds.width, height: cameraHeight)
            depthPreview.frame = CGRect(
                x: 0,
                y: cameraHeight + spacing,
                width: bounds.width,
                height: max(0, availableHeight - cameraHeight)
            )
        } else {
            cameraPreview.frame = bounds
            depthPreview.frame = .zero
        }
        cameraPreview.updateDisplayGeometry()
        depthPreview.updateDisplayGeometry()
    }

    func setDepthVisible(_ visible: Bool) {
        showsDepth = visible
        depthPreview.isHidden = !visible
        setNeedsLayout()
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
    private var firstFrameGeneration: UInt64?
    private let didDisplayFirstFrame: @MainActor @Sendable (UInt64) -> Void
    private let didFlush: @MainActor @Sendable (UInt64) -> Void

    init(
        displayLayer: AVSampleBufferDisplayLayer,
        didDisplayFirstFrame: @escaping @MainActor @Sendable (UInt64) -> Void,
        didFlush: @escaping @MainActor @Sendable (UInt64) -> Void
    ) {
        self.displayLayer = displayLayer
        self.didDisplayFirstFrame = didDisplayFirstFrame
        self.didFlush = didFlush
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
                self.didDisplayFirstFrame(generation)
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
                    self?.didFlush(generation)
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
        var cameraExecutor: PreviewRendererExecutor?
        var depthExecutor: PreviewRendererExecutor?
        var installationToken: UInt64?
        weak var model: StreamModel?
    }

    let model: StreamModel
    let showsDepth: Bool

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> PreviewPairContainerView {
        let view = PreviewPairContainerView()
        let cameraExecutor = PreviewRendererExecutor(
            displayLayer: view.cameraPreview.displayView.displayLayer,
            didDisplayFirstFrame: { [weak previewPane = model.previewPane] generation in
                previewPane?.didDisplayFirstFrame(generation: generation)
            },
            didFlush: { [weak previewPane = model.previewPane] generation in
                previewPane?.didFlush(generation: generation)
            }
        )
        let depthExecutor = PreviewRendererExecutor(
            displayLayer: view.depthPreview.displayView.displayLayer,
            didDisplayFirstFrame: { [weak depthPreviewPane = model.depthPreviewPane] generation in
                depthPreviewPane?.didDisplayFirstFrame(generation: generation)
            },
            didFlush: { [weak depthPreviewPane = model.depthPreviewPane] generation in
                depthPreviewPane?.didFlush(generation: generation)
            }
        )
        context.coordinator.cameraExecutor = cameraExecutor
        context.coordinator.depthExecutor = depthExecutor
        context.coordinator.model = model
        context.coordinator.installationToken = model.installPreviewTargets(
            camera: PreviewRenderTargets(
                activate: { generation in cameraExecutor.activate(generation: generation) },
                enqueue: { sampleBuffer, generation in
                    cameraExecutor.enqueue(sampleBuffer, generation: generation)
                },
                flush: { generation in cameraExecutor.flush(invalidatedBy: generation) }
            ),
            depth: PreviewRenderTargets(
                activate: { generation in depthExecutor.activate(generation: generation) },
                enqueue: { sampleBuffer, generation in
                    depthExecutor.enqueue(sampleBuffer, generation: generation)
                },
                flush: { generation in depthExecutor.flush(invalidatedBy: generation) }
            )
        )
        view.setDepthVisible(showsDepth)
        return view
    }

    func updateUIView(_ uiView: PreviewPairContainerView, context: Context) {
        uiView.setDepthVisible(showsDepth)
        uiView.setNeedsLayout()
    }

    static func dismantleUIView(
        _ uiView: PreviewPairContainerView,
        coordinator: Coordinator
    ) {
        guard let token = coordinator.installationToken else { return }
        coordinator.installationToken = nil
        coordinator.model?.uninstallPreviewTargets(token: token)
        coordinator.cameraExecutor?.teardown()
        coordinator.depthExecutor?.teardown()
        coordinator.cameraExecutor = nil
        coordinator.depthExecutor = nil
        coordinator.model = nil
    }
}
