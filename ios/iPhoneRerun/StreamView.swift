import SwiftUI

/// The coordinator owns Start and Stop; this screen monitors the phone.
struct StreamView: View {
    @State private var model = StreamModel()
    @Environment(\.verticalSizeClass) private var verticalSizeClass
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    private let accent = Color(red: 1, green: 0.43, blue: 0.23)
    private let surface = Color(red: 0.085, green: 0.095, blue: 0.105)

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 24) {
                if verticalSizeClass == .compact && !dynamicTypeSize.isAccessibilitySize {
                    HStack(alignment: .top, spacing: 24) {
                        previewPanel.frame(maxWidth: .infinity)
                        VStack(alignment: .leading, spacing: 24) {
                            header
                            controls
                        }.frame(maxWidth: .infinity)
                    }
                } else {
                    header
                    previewPanel
                    controls
                }
            }
            .padding(24)
            .frame(maxWidth: 1000)
            .frame(maxWidth: .infinity)
        }
        .background(Color(red: 0.035, green: 0.043, blue: 0.05))
        .preferredColorScheme(.dark)
        .tint(accent)
        .task {
            UIApplication.shared.isIdleTimerDisabled = true
            await model.start()
        }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 24) {
            HStack(spacing: 10) {
                Image(systemName: "viewfinder")
                    .font(.title2.weight(.medium))
                    .foregroundStyle(accent)
                    .accessibilityHidden(true)
                Text("rerun").font(.title2.weight(.bold))
                Spacer()
                Text("CAPTURE").font(.caption2.weight(.semibold))
                    .tracking(2).foregroundStyle(.secondary)
            }
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Circle().fill(statusColor).frame(width: 9, height: 9)
                        .accessibilityHidden(true)
                    Text(statusTitle).font(.largeTitle.weight(.semibold)).tracking(-1)
                        .accessibilityIdentifier(model.captureActive ? "stream-active" : "capture-status")
                }
                Text(statusDetail).font(.subheadline).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private var previewPanel: some View {
        VStack(spacing: 0) {
            HStack {
                Label("Camera", systemImage: "camera")
                Spacer()
                Text(model.depthPreviewHasFrame ? "RGB + DEPTH" : "RGB")
                    .font(.caption2.monospaced().weight(.medium)).foregroundStyle(.secondary)
            }
            .font(.caption.weight(.medium)).padding(16)
            ZStack {
                CameraPreviewView(model: model, showsDepth: model.depthPreviewHasFrame)
                    .aspectRatio(verticalSizeClass == .compact ? 1.25 : (model.previewHasFrame ? 0.75 : 1.25), contentMode: .fit)
                if !model.previewHasFrame {
                    VStack(spacing: 14) {
                        Image(systemName: "viewfinder")
                            .font(.system(size: 36, weight: .ultraLight))
                            .foregroundStyle(accent.opacity(0.8))
                        Text("Your next perspective.").font(.headline)
                        Text("The preview appears when capture starts.")
                            .font(.caption).foregroundStyle(.secondary).multilineTextAlignment(.center)
                    }
                    .padding(24).frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(surface).allowsHitTesting(false)
                }
            }
            .padding([.horizontal, .bottom], 8)
        }
        .background(surface, in: RoundedRectangle(cornerRadius: 24))
        .overlay(RoundedRectangle(cornerRadius: 24).strokeBorder(.white.opacity(0.07)))
    }

    private var controls: some View {
        @Bindable var model = model
        return VStack(alignment: .leading, spacing: 24) {
            VStack(alignment: .leading, spacing: 12) {
                Text("Capture mode").font(.subheadline.weight(.semibold))
                Picker("Capture mode", selection: $model.mode) {
                    ForEach(CaptureMode.allCases) { mode in Text(mode.rawValue).tag(mode) }
                }
                .pickerStyle(.segmented).disabled(model.captureActive)
                .accessibilityIdentifier("capture-mode")
                Text(model.mode == .arkit ? "Color, LiDAR depth and camera motion." : "Wide and ultra-wide cameras, with depth.")
                    .font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let error = model.lastError {
                Label(error, systemImage: "exclamationmark.triangle")
                    .font(.callout).foregroundStyle(.orange).padding(16)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(.orange.opacity(0.08), in: RoundedRectangle(cornerRadius: 16))
            }
            DisclosureGroup {
                VStack(spacing: 12) {
                    detail("Connection", model.clientState.label)
                    detail("Camera access", model.cameraGranted.map { $0 ? "Allowed" : "Denied" } ?? "Checking")
                    detail("Frames captured", model.framesCaptured.formatted())
                    detail("Samples logged", model.samplesSent.formatted())
                    detail("Preview frames dropped", model.drops.formatted())
                    detail("Reconnects", model.reconnectCount.formatted())
                }.padding(.top, 12)
            } label: {
                Label("Capture details", systemImage: "waveform.path")
                    .font(.subheadline).foregroundStyle(.secondary)
            }
            .padding(16).background(surface, in: RoundedRectangle(cornerRadius: 18))
        }
    }

    private func detail(_ title: String, _ value: String) -> some View {
        LabeledContent {
            Text(value).monospacedDigit().multilineTextAlignment(.trailing)
        } label: { Text(title).foregroundStyle(.secondary) }
        .font(.caption)
    }

    private var statusTitle: String {
        if model.cameraGranted == false { return "Camera access needed" }
        if case .runtime(.error) = model.clientState { return "Needs attention" }
        if model.captureActive { return "Recording" }
        switch model.clientState {
        case .runtime(.ready): return "Ready to capture"
        case .runtime(.reconnecting): return "Reconnecting"
        default: return "Finding coordinator"
        }
    }

    private var statusDetail: String {
        if model.cameraGranted == false { return "Allow camera access in Settings to use this phone." }
        if case .runtime(.error(let message)) = model.clientState { return message }
        if model.captureActive {
            if case .runtime(.reconnecting) = model.clientState {
                return "Recording on this iPhone. Reconnecting to your computer."
            }
            return "Saving on this iPhone. Stop capture from your computer."
        }
        switch model.clientState {
        case .runtime(.ready): return "Start capture from your computer. Keep this app open."
        case .runtime(.reconnecting): return "Looking for the capture coordinator. Keep this app open."
        default: return "Connect to the same network as your computer."
        }
    }

    private var statusColor: Color {
        if model.cameraGranted == false { return .orange }
        if case .runtime(.error) = model.clientState { return .orange }
        if model.captureActive { return accent }
        return model.clientState == .runtime(.ready) ? .green : .secondary
    }
}
