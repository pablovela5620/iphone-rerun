import SwiftUI

@main
struct IPhoneRerunApp: App {
    var body: some Scene {
        WindowGroup {
            BootstrapView()
        }
    }
}

/// Diagnostic-only screen: shows check state, offers no controls.
struct BootstrapView: View {
    @State private var model = BootstrapModel()

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("iphone-rerun bootstrap")
                .font(.title2.bold())
            checkRow("Camera permission", model.cameraPermission)
            checkRow("Ultra-wide camera", model.ultraWide)
            checkRow("Frame capture", model.frames)
            checkRow("Coordinator reachability", model.network)
            Spacer()
            if model.allPassed {
                Text("READY")
                    .font(.title.bold())
                    .foregroundStyle(.green)
                    .accessibilityIdentifier("bootstrap-ready")
            } else if model.anyFailed {
                Text("FAILED")
                    .font(.title.bold())
                    .foregroundStyle(.red)
                    .accessibilityIdentifier("bootstrap-failed")
            }
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .task {
            UIApplication.shared.isIdleTimerDisabled = true
            await model.run()
        }
    }

    private func checkRow(_ title: String, _ state: CheckState) -> some View {
        HStack(alignment: .top) {
            Text(state.symbol)
            VStack(alignment: .leading) {
                Text(title).font(.headline)
                Text(state.detail).font(.caption).foregroundStyle(.secondary)
            }
        }
    }
}
