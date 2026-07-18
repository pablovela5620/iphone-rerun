import SwiftUI

@main
struct IPhoneRerunApp: App {
    var body: some Scene {
        WindowGroup {
            StreamView()
        }
    }
}

/// Diagnostic-only screen: shows connection state and counters, no controls.
struct StreamView: View {
    @State private var model = StreamModel()

    var body: some View {
        @Bindable var model = model
        VStack(alignment: .leading, spacing: 14) {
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
            Spacer()
            if model.clientState.isStreaming {
                Text("STREAMING")
                    .font(.title.bold())
                    .foregroundStyle(.green)
                    .accessibilityIdentifier("stream-active")
            }
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .task {
            UIApplication.shared.isIdleTimerDisabled = true
            await model.start()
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
