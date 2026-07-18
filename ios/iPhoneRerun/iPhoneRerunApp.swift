import SwiftUI

@main
struct IPhoneRerunApp: App {
    var body: some Scene {
        WindowGroup {
#if DEBUG
            if CalibrationProbe.isLaunchMode() {
                CalibrationProbeView()
            } else if let probeMode = CameraConcurrencyProbe.launchMode() {
                ProbeView(mode: probeMode)
            } else {
                StreamView()
            }
#else
            StreamView()
#endif
        }
    }
}

#if DEBUG
/// Diagnostic screen for `--calibration-probe`: runs the sequential GDC
/// calibration dump once and then remains visible for console collection.
struct CalibrationProbeView: View {
    @State private var probe = CalibrationProbe()
    @State private var finished = false

    var body: some View {
        VStack(spacing: 12) {
            Text("calibration probe")
                .font(.title3.bold())
            Text(finished ? "done (see stdout)" : "running…")
                .foregroundStyle(finished ? .green : .secondary)
        }
        .task {
            UIApplication.shared.isIdleTimerDisabled = true
            await probe.run()
            finished = true
        }
    }
}

/// Diagnostic screen for `--camera-probe <mode>` launches: runs one
/// dual-camera concurrency probe and reports through the console log.
struct ProbeView: View {
    let mode: CameraConcurrencyProbe.Mode
    @State private var probe = CameraConcurrencyProbe()
    @State private var finished = false

    var body: some View {
        VStack(spacing: 12) {
            Text("camera probe: \(mode.rawValue)")
                .font(.title3.bold())
            Text(finished ? "done (see console log)" : "running…")
                .foregroundStyle(finished ? .green : .secondary)
        }
        .task {
            UIApplication.shared.isIdleTimerDisabled = true
            await probe.run(mode: mode)
            finished = true
        }
    }
}
#endif

/// Diagnostic-only screen: shows connection state and counters, no controls.
struct StreamView: View {
    @State private var model = StreamModel()
    @Environment(\.verticalSizeClass) private var verticalSizeClass

    var body: some View {
        ScrollView {
            if verticalSizeClass == .compact {
                HStack(alignment: .top, spacing: 12) {
                    previewPanel
                        .frame(maxWidth: .infinity)
                    infoColumn(spacing: 8)
                        .frame(maxWidth: .infinity)
                }
            } else {
                VStack(alignment: .leading, spacing: 14) {
                    previewPanel
                    infoColumn(spacing: 14)
                }
            }
        }
        .padding(verticalSizeClass == .compact ? 12 : 24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .task {
            UIApplication.shared.isIdleTimerDisabled = true
            await model.start()
        }
    }

    private var previewPanel: some View {
        ZStack(alignment: .bottomLeading) {
            CameraPreviewView(model: model, showsDepth: model.depthPreviewHasFrame)
                .aspectRatio(model.depthPreviewHasFrame ? 0.75 : 16 / 9, contentMode: .fit)
            if !model.previewHasFrame {
                Text("preview appears during capture")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
            if model.clientState.isStreaming {
                Text("STREAMING")
                    .font(.headline.bold())
                    .foregroundStyle(.green)
                    .padding(10)
                    .accessibilityIdentifier("stream-active")
            }
        }
        .background(.black)
        .clipShape(RoundedRectangle(cornerRadius: 12))
    }

    private func infoColumn(spacing: CGFloat) -> some View {
        @Bindable var model = model
        return VStack(alignment: .leading, spacing: spacing) {
            Text("iphone-rerun")
                .font(.title2.bold())
            row("State", model.clientState.label)
            row("Camera", model.cameraGranted.map { $0 ? "granted" : "denied" } ?? "…")
            Picker("Capture mode", selection: $model.mode) {
                ForEach(CaptureMode.allCases) { mode in
                    Text(mode.rawValue).tag(mode)
                }
            }
            .pickerStyle(.segmented)
            .accessibilityIdentifier("capture-mode")
            row("Frames captured", "\(model.framesCaptured)")
            row("Samples encoded", "\(model.samplesEncoded)")
            row("Samples sent", "\(model.samplesSent)")
            row("Epoch", "\(model.epoch)")
            row("Queue drops", "\(model.drops)")
            row("Last sequence", "\(model.sequence)")
            row("Reconnects", "\(model.reconnectCount)")
            if let error = model.lastError {
                Text(error)
                    .font(.caption)
                    .foregroundStyle(.red)
            }
        }
    }

    private func row(_ title: String, _ value: String) -> some View {
        HStack {
            Text(title).font(.subheadline).foregroundStyle(.secondary)
            Spacer()
            Text(value).font(.subheadline.monospacedDigit())
        }
    }
}
