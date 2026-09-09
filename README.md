# iphone-rerun

Capture from one to four iPhones into one Rerun viewer. Each phone records its own canonical RRD with Rerun 0.37.1 and can send a live preview. The coordinator controls capture, synchronizes clocks, receives finished files, and supplies the shared viewer blueprint.

## Data flow

```mermaid
flowchart LR
    Cameras[ARKit or dual cameras] --> Encoder[H.264 video + UInt16 PNG depth]
    Motion[Pose and IMU] --> SDK[Rerun SDK on iPhone]
    Encoder --> SDK
    SDK --> File[Local RRD]
    SDK --> Preview[Bounded preview]
    Preview --> Viewer[One Rerun viewer]
    File -->|After Stop: verified HTTP transfer| Downloads[Coordinator RRD files]
    Downloads --> Viewer
    Control[Python coordinator] <-->|Start / Stop / clock probes| Phone[iPhone control]
    Blueprint[Shared blueprint] --> Viewer
```

Sensor samples are logged on the phone. The coordinator does not decode and re-log them. Video stays H.264; depth is encoded once on the phone as a 16-bit PNG. Confidence is off by default. The depth display has an explicit 0–5 m range.

Each phone uses its node ID in entity paths. Canonical files share the capture's recording ID; live previews share that ID with a `-preview` suffix, so preview rows cannot merge into archive playback. Original device timestamps remain on the `source` timeline; mapped timestamps use `video`. Clock synchronization aligns timestamps; it does not provide hardware-triggered exposure or calibrated spatial alignment between phones.

## Capture

1. Run the coordinator and open its UI in Chrome.
2. Open the app on the phones. Bonjour discovers the coordinator on the local network.
3. Select one to four ready, synchronized phones. Set preview and confidence before Start.
4. Start capture. Membership and settings remain fixed until Stop.
5. Stop capture. Each phone closes its RRD, then transfers it. The UI reports download status and exposes files only after byte-count and SHA-256 verification.

Preview is on by default. If the network fails, phones keep recording locally. A disconnected phone receives a pending Stop when it reconnects. A failed phone marks the session incomplete; healthy phones can still finish. If a transfer fails, the GUI retains its error and offers **Retry download**; the phone keeps the finalized file. Phone recordings remain after download. The explicit delete action requires a verified coordinator copy and waits for acknowledgement from the phone.

Gradio is pinned to 6.20.0: a minimal browser test with 6.26.0 repeatedly remounted the official component. The official `gradio-rerun==0.37.1` component stays mounted while new preview and archive sources are opened. The viewer blueprint preserves the shared world, per-phone camera/depth views, and IMU plots. A **Recording statistics** tab shows bandwidth, dropped preview frames, file growth, clock uncertainty, and errors. These statistics are recorded on each phone even without a network connection. File-transfer progress is coordinator state because transfer happens after the phone file closes.

The same `.rbl` blueprint opens with live preview and downloaded RRDs. Download it with the RRD files to retain the layout when opening them elsewhere. It does not change the phone file hashes.

## Development

All dependencies use Pixi. The coordinator runs on macOS and Linux (including ARM64/DGX Spark). Xcode on a Mac and a paired physical iPhone are needed only to build and install the phone app.

```sh
pixi install
bash ios/RerunBridge/build.sh all
pixi run swift-test
pixi run test
pixi run app
```

The UI binds to `127.0.0.1:7860`. Bonjour advertises the control service on port 50051. The phone connects to that service over WebSocket and uses HTTP for finished-file transfer. Rerun preview uses Rerun's own transport on port 9876. The web viewer assets and browser preview traffic are proxied through the UI origin.

On Linux, run `pixi install --locked` and `pixi run app`; the environment includes Avahi clients and the host must have an active `avahi-daemon`. If another service owns the preview port, use `pixi run app --grpc-port 9877`. The selected port is used by both the phones and the browser proxy. Run only one advertising coordinator on the LAN; stop the old one before switching hosts. The UI can be reached remotely through an existing private reverse proxy to loopback port 7860.

The phone UI has a recording status, color preview with a depth inset, one capture-mode picker, and collapsed capture details. The mode picker is disabled during capture. Start and Stop remain coordinator controls.

Generate the Xcode project with `xcodegen generate` from `ios/`, then build the `iPhoneRerun` scheme. The capture mode can be selected with `--capture-mode arkit` or `--capture-mode dual` when launching the app. Device helper commands are listed in `pixi.toml`.

## Code map

- `ios/iPhoneRerun/`: native capture sources, hardware video encoder, and phone UI.
- `ios/StreamCore/`: clock mapping, PNG encoding, capture logging, and control/file-transfer lifecycle.
- `ios/RerunBridge/`: Rerun Rust SDK behind a small C ABI.
- `src/iphone_rerun/rrd_control.py`: selected-phone sessions, clock probes, and verified downloads.
- `src/iphone_rerun/rrd_app.py`: controls and the shared web viewer.
- `src/iphone_rerun/rrd_blueprint.py`: capture and recording-statistics tabs.
- `scripts/sync_probe.py`: physical flash timing analysis from downloaded RRDs.

## Archive isolation

The stock SDK multi-sink dispatch can wait on a network sink. The bridge uses separate archive and bounded preview recording streams so a stalled receiver cannot block local recording. Preview may drop data and recover at a video keyframe. This uses Rerun's protocol; there is no separate application sensor protocol.

Local recording is protected from preview failure, not from disk failure or process termination. The file-growth metric samples an open file; the verified download size is the final byte count. Preview bandwidth measures data submitted to the Rerun transport, not physical Wi-Fi traffic or acknowledged delivery.

This iOS SDK build is tested by this project and is not an official Rerun iOS support claim. See [ADR 0002](docs/adr/0002-device-local-rrd.md) for the decision. The earlier pipeline is preserved at commit `6fafd8539a2f82fef3e064336f99aed3fd895481` on `v5/multi-node`.

## Validation

Run the Python network tests, Swift capture tests, and Rust bridge tests. Release validation also requires real phone captures, verified RRD downloads, decoded sensor contents, and Chrome/Playwright pixel evidence of the Rerun viewer. Use a visible TV flash/clock test for cross-phone timing; successful file parsing is not proof of correct rendering or synchronization.
