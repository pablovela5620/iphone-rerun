# iphone-rerun

Record one to four iPhones into a shared Rerun viewer. Each phone saves its own RRD; optional live preview goes to a macOS or Linux coordinator. Rerun is pinned to **0.37.1**.

## Run the coordinator

Prerequisites: [Pixi](https://pixi.sh), phones with the app installed, an existing Rerun catalog server that can read the coordinator’s recording files, and a local network that allows Bonjour/mDNS between the phones and coordinator. Linux also needs an active system `avahi-daemon`; Pixi supplies the Avahi client tools.

From the repository root:

```sh
pixi install --locked
pixi run app --catalog-url rerun+http://dgx-spark:9988
```

Open **http://localhost:7860/** in Chrome **on that computer**. From another device, use the coordinator's private reverse-proxy URL, if configured—for example, `https://<coordinator-magicdns-name>:7860/`. `localhost` on another device does not reach the coordinator. The UI listens only on loopback.

If the default preview port is occupied:

```sh
pixi run app --grpc-port 9877
```

The app connects to the supplied catalog server; it does not start or stop one. The default catalog URL is `rerun+http://127.0.0.1:9988`. The catalog server must be able to read the recording paths (run on the same host or use shared storage).

Only one coordinator should advertise on the LAN. To switch from the Mac to Linux or back, finish capture and downloads, stop the old coordinator with **Ctrl+C**, then start the new one. Allow a few seconds for discovery to update; reopen the phone app if it keeps reconnecting to the old host.

## Capture

1. Open the app on each phone. Allow **Camera**, **Local Network**, and **Motion** access when requested. Keep the app open.
2. Choose **ARKit** for color, LiDAR depth, and tracked camera motion, or **Dual camera** for wide/ultra-wide capture. Hardware support varies; the tested phones are iPhone 12 Pro devices. Mode changes are disabled during capture.
3. In the browser, select **one to four phones**. Wait for them to be ready and clock-synchronized; **Start capture** then becomes available.
4. Set **Live preview** (default on) and **Include confidence** (default off), then click **Start capture**. Membership and settings stay fixed during capture. Start and Stop are browser controls, not phone controls.
5. Click **Stop capture**. Keep the phones connected while their local RRD files close and transfer. Download links appear after byte-count and SHA-256 verification. Wait until the session is finished before starting another.
6. Select a **Saved capture** and click **View saved capture** to replay verified files through the Rerun catalog. **View live** selects the running preview. Stop leaves the last preview visible until you choose a saved capture.
7. Use **Capture** in the viewer for cameras, depth, world, and IMU. **Recording statistics** contains recorded bandwidth, preview drops, file growth, clock uncertainty, and errors.

## Files and playback

- The `iphone-captures` dataset contains one segment per capture and one layer per phone. Its shared blueprint covers the recorded phones and modes. Verified local files are re-registered after an app restart; phone-local recording sinks stay independent.
- The coordinator stores files at `recordings/<session-id>/<phone-id>.rrd`, relative to the directory where you launched it. Switching hosts does not move earlier recordings.
- **Download … RRD** saves a browser copy. **Download viewer layout** saves the `.rbl` blueprint.
- For standalone replay, open all phone RRDs from the same session and its `.rbl` together in Rerun 0.37.1 or newer. The shared recording ID and `video` timeline align the phone streams.
- Phone copies remain after transfer. **Delete a verified phone copy** requires explicit confirmation and an existing verified coordinator copy.

Live preview can drop frames; the phone's local RRD is the canonical recording. Network failure does not stop local capture. A pending Stop is delivered after reconnection. For a failed transfer, reconnect the phone and use **Retry download**. Capture failures remain visible even if a partial archive arrives.

## Troubleshooting

- **No phones / Start disabled:** check permissions, keep the apps open, use the same LAN, and allow mDNS plus TCP **50051** (control/transfers) and **9876** (preview, or your override). On Linux, check `systemctl is-active avahi-daemon`.
- **Another coordinator is advertising:** stop the old instance and wait for its advertisement to expire. Do not bypass the check for normal capture.
- **Remote page cannot load:** use the configured coordinator URL, not `localhost`. The private reverse proxy must forward to `127.0.0.1:7860`; MagicDNS alone does not expose a loopback service.
- **Recording continues after disconnect:** this is intentional. Reconnect the phone so Stop and file transfer can finish. Do not force-quit an active recording.

## Build the phone app (Mac only)

Xcode, XcodeGen, a development signing team, and a paired iPhone with Developer Mode are required. Building the phone app is separate from running the coordinator on Linux.

```sh
pixi install --locked
pixi run bridge-build
cd ios
xcodegen generate
open iPhoneRerun.xcodeproj
```

In Xcode, select the `iPhoneRerun` scheme, your signing team, and the paired phone, then **Run**. Repeat for each phone. CLI build/install/launch helpers are listed in [pixi.toml](pixi.toml).

## Development and limits

Run `pixi run test` for Python checks; on macOS, `pixi run check-macos` also runs Swift and Rust checks. See the [validation record](docs/validation-2026-09-08.md) for physical capture and Chrome pixel evidence, including Linux ARM64/DGX Spark.

The phone encodes H.264 video and 16-bit PNG depth and logs directly through a Swift-to-Rust bridge. There is no MCAP or custom sensor gRPC schema. Rerun's own transport uses gRPC; a small WebSocket channel handles control and clock probes. Separate archive and bounded preview streams protect recording from network stalls. See [the architecture decision](docs/adr/0002-device-local-rrd.md).

Clock alignment is not hardware-triggered exposure or spatial calibration. Only two physical phones have been field-tested; four-phone coordination has automated coverage. Disk failure or process termination can still damage a capture. The iOS Rerun build is project-tested, not an official SDK support claim. Keep the locked Gradio versions: 6.26.0 caused repeated viewer remounts in testing; the project uses 6.20.0 with `gradio-rerun==0.37.1`.
