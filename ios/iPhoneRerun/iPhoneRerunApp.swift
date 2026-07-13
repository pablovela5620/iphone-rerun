import SwiftUI

@main
struct IPhoneRerunApp: App {
    var body: some Scene {
        WindowGroup {
            StreamView()
        }
    }
}

/// Diagnostic screen with one operational control: the capture-mode picker.
struct StreamView: View {
    @State private var model = StreamModel()

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("iphone-rerun")
                .font(.title2.bold())
            Picker("Mode", selection: $model.mode) {
                ForEach(CaptureMode.allCases) { mode in
                    Text(mode.rawValue).tag(mode)
                }
            }
            .pickerStyle(.segmented)
            row("State", model.clientState.label)
            row("Camera", model.cameraGranted.map { $0 ? "granted" : "denied" } ?? "…")
            row("Frames captured", "\(model.framesCaptured)")
            row("Samples encoded", "\(model.samplesEncoded)")
            row("Samples sent", "\(model.samplesSent)")
            row("Reconnects", "\(model.reconnectCount)")
            if let error = model.lastError {
                Text(error)
                    .font(.caption)
                    .foregroundStyle(.red)
            }
            Spacer()
            if case .streaming = model.clientState {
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
