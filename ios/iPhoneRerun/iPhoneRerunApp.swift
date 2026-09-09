import SwiftUI

@main
struct IPhoneRerunApp: App {
    var body: some Scene {
        WindowGroup {
#if DEBUG
            if let probeMode = CameraConcurrencyProbe.launchMode() {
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
