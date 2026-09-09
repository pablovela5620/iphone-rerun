# Direct RRD validation — 2026-09-08

Environment: Mac mini M4, two physical iPhone 12 Pro devices, Rerun 0.37.1. Chrome used hardware rendering (ANGLE Metal, Apple M4). Recordings and camera media remain local and are not part of this commit.

## Automated checks

`pixi run check-macos` passed: 57 Python tests, 29 Swift tests, and 5 Rust integration tests. The optional mDNS soak and opt-in official-proxy test are skipped by the default run. The final transfer-retry change also passed the expanded Python suite (58 passed, 1 skipped), including an HTTP rejection followed by retry over the same control connection and a verified download. Device and Apple Silicon Simulator builds passed. Intel Simulator is not included.

## Physical capture and viewer evidence

- Two-phone ARKit session `78aae8b7f0304c8791a487b25f88998a`: both canonical RRD downloads passed size and SHA-256 verification. Chrome rendered both RGB streams, depth, shared world, IMU, and recorded statistics. A Playwright video includes live capture, Stop, and archive playback.
- TV timing session `91bcad03951a4cd59720320753181214`: 600 decoded frames per phone over 20 seconds, 10 flash transitions. Maximum observed offset 7.89 ms; conservative uncertainty-adjusted bound 16.22 ms, within the 33 ms target. This does not prove hardware-triggered exposure or sub-10 ms accuracy.
- Coordinator outage session `8e3f5b027c1e465bbfdea909c2658018`: all coordinator ports closed for 10.135 seconds. Each phone saved 304 decoded video frames during that interval. Maximum frame gaps across the recordings were 33.93 and 34.20 ms. Each statistics series retained 10 outage samples. Preview drops increased while archive capture continued. Both files downloaded and verified after reconnect and Stop.
- Preview-disabled single-phone session `4fc4ac8cb2284ec7adb48ccca08653fa`: 283 decoded frames over 9.401 seconds, maximum gap 33.339 ms. All 11 archived statistics samples reported zero preview bytes and bitrate. Archive playback rendered RGB, depth, world, and IMU.
- Single-phone dual-camera session `59ccf773867f410b9365ad4b9ed781fb`: Chrome archive playback rendered wide, ultrawide, depth, world, and IMU.

Viewer notifications inspected in two-phone and preview-disabled replay contained only the native-viewer performance recommendation, not video decoding errors. Browser console checks passed for these replays. Transport disconnect messages during Stop and the deliberate outage are not evidence of damaged canonical video.

Final installed-app smoke session `47a73c593f464fb4af99441b3720c41f` passed after the transfer-retry fix: both downloads verified, no capture or transfer errors, and Chrome rendered live sensors and saved statistics. A 22.8-second Playwright video records this run. Both phones were left idle in ARKit mode, preview on and confidence off.

## Limits

Only two physical phones were available; four-phone behavior is covered by the coordinator design and tests, not a four-device field test. Live following can show different arrival latency per phone; archive playback uses the common timeline. Spatial calibration between phones remains outside this migration. Preview byte statistics measure transport submissions, not Wi-Fi airtime or acknowledged delivery.


## Persistent official Gradio viewer

Restored `gradio-rerun==0.37.1` and removed the separate viewer asset server and iframe UI. Gradio is pinned to 6.20.0: an isolated official-component probe repeatedly remounted on 6.26.0, while the same probe on 6.20.0 retained one canvas. The Rerun SDK remains 0.37.1.

The final Python suite passed: 60 passed, 1 optional mDNS soak skipped. Five native integration tests passed, and the opt-in official-proxy test verified separate preview and canonical recording IDs. Preview streams use the session ID with a `-preview` suffix; canonical files retain the session ID. This prevents preview samples from being merged into canonical playback by the component's additive source loading.

Chrome/Playwright validation covered three physical two-phone captures. The official component emitted one mount and one ready event throughout, retained the same canvas, and had zero canvas removals or browser console errors. One proxy ReadMessages connection served the first two capture cycles. Both phones' archives downloaded and verified. Pixels showed both RGB/depth views, shared world, IMU, and saved recording statistics. The third capture visibly advanced the TV clock automatically during live preview, without playback intervention.

The second cycle initially displayed stale frames before switching correctly. The third cycle did not reproduce this delay; its cause remains unproven. No speculative activation workaround was added. Viewer notifications contained only the native-viewer performance recommendation, not decoding errors.

Local evidence: `/tmp/fleet-artifacts/iphone-rerun/gradio-persistent-two-cycles.webm` (68 seconds), `gradio-final-canonical.png`, `gradio-cycle2-statistics.png`, and `/tmp/rrd-gradio-two-cycles-proof.json`. Both phones were left idle, preview on and confidence off, with phone copies retained.
