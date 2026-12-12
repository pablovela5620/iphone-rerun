import SwiftUI

struct StreamView: View {
    @State private var model = StreamModel()
    private let accent = Color(red: 1, green: 0.43, blue: 0.23)

    var body: some View {
        Group {
            if model.captureActive {
                VStack(spacing: 0) {
                    HStack {
                        Label("Recording", systemImage: "record.circle").foregroundStyle(.red).accessibilityIdentifier("stream-active")
                        Spacer()
                        Text(model.clientState.label)
                    }.font(.caption.bold()).padding(10)
                    PhoneViewer()
                }.preferredColorScheme(.dark)
            } else {
                ScrollView {
                    VStack(alignment: .leading, spacing: 24) {
                        HStack(spacing: 10) {
                            Image(systemName: "viewfinder").font(.title2.weight(.medium)).foregroundStyle(accent).accessibilityHidden(true)
                            Text("rerun").font(.title2.weight(.bold))
                            Spacer()
                            Text("CAPTURE").font(.caption2.weight(.semibold)).tracking(2).foregroundStyle(.secondary)
                        }
                        VStack(alignment: .leading, spacing: 8) {
                            HStack(alignment: .firstTextBaseline, spacing: 10) {
                                Circle().fill(status.color).frame(width: 9, height: 9).accessibilityHidden(true)
                                Text(status.title).font(.largeTitle.weight(.semibold)).tracking(-1).accessibilityIdentifier("capture-status")
                            }
                            Text(status.detail).font(.subheadline).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                        }
                        controls
                    }.padding(24).frame(maxWidth: 1000).frame(maxWidth: .infinity)
                }.background(Color(red: 0.035, green: 0.043, blue: 0.05)).preferredColorScheme(.dark).tint(accent)
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: UIApplication.didBecomeActiveNotification)) { _ in model.resumeCapture() }
        .task { UIApplication.shared.isIdleTimerDisabled = true; await model.start() }
    }

    private var controls: some View {
        @Bindable var model = model
        return VStack(alignment: .leading, spacing: 24) {
            VStack(alignment: .leading, spacing: 12) {
                Text("Capture mode").font(.subheadline.weight(.semibold))
                Picker("Capture mode", selection: $model.mode) {
                    ForEach(CaptureMode.allCases) { Text($0.rawValue).tag($0) }
                }.pickerStyle(.segmented).disabled(model.captureActive).accessibilityIdentifier("capture-mode")
                Text(model.mode == .arkit ? "Color, LiDAR depth and camera motion." : "Wide and ultra-wide cameras, with depth.")
                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            if let error = model.lastError {
                Label(error, systemImage: "exclamationmark.triangle").font(.callout).foregroundStyle(.orange)
                    .padding(16).frame(maxWidth: .infinity, alignment: .leading)
                    .background(.orange.opacity(0.08), in: RoundedRectangle(cornerRadius: 16))
            }
            DisclosureGroup {
                VStack(spacing: 12) {
                    detail("Connection", model.clientState.label)
                    detail("Camera access", model.cameraGranted.map { $0 ? "Allowed" : "Denied" } ?? "Checking")
                    detail("Frames captured", model.framesCaptured.formatted())
                    detail("Samples logged", model.samplesSent.formatted())
                    detail("Reconnects", model.reconnectCount.formatted())
                }.padding(.top, 12)
            } label: { Label("Capture details", systemImage: "waveform.path").font(.subheadline).foregroundStyle(.secondary) }
            .padding(16).background(Color(red: 0.085, green: 0.095, blue: 0.105), in: RoundedRectangle(cornerRadius: 18))
        }
    }

    private func detail(_ title: String, _ value: String) -> some View {
        LabeledContent { Text(value).monospacedDigit().multilineTextAlignment(.trailing) }
            label: { Text(title).foregroundStyle(.secondary) }.font(.caption)
    }

    private var status: (title: String, detail: String, color: Color) {
        if model.cameraGranted == false { return ("Camera access needed", "Allow camera access in Settings to use this phone.", .orange) }
        if case .runtime(.error(let m)) = model.clientState { return ("Needs attention", m, .orange) }
        return switch model.clientState {
        case .runtime(.ready): ("Ready to capture", "Start capture from your computer. Keep this app open.", .green)
        case .runtime(.reconnecting): ("Reconnecting", "Looking for the capture coordinator. Keep this app open.", .secondary)
        default: ("Finding coordinator", "Connect to the same network as your computer.", .secondary)
        }
    }
}
