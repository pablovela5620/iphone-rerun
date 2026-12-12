# iPhone Rerun

Capture into one Rerun recording from up to four iPhones. Each phone owns one RRD and a live gRPC server. The in-app viewer uses loopback. The desktop viewer opens each selected phone as a source in one WebViewer. Both use the same canonical Rerun 0.44.0 web bundle. The Python coordinator handles discovery, time sync, capture commands, transfers and optional catalog registration.

## Build once

Install Pixi, then run these commands from the repository root. Supply the local examples-monorepo checkouts for the depth and RoboCap branches and a stock Rerun 0.44.0 web directory containing `npm/index.js`. The build script extracts pinned revisions and uses the depth checkout's `canonical-viewer-web` environment. The combined build is necessary for AV1 depth and PNG segmentation.

```sh
pixi install --locked
pixi run viewer-build "$DEPTH_CHECKOUT" "$ROBOCAP_CHECKOUT" "$STOCK_VIEWER"
pixi run ui-install
pixi run ui-build
```

To reuse a build, copy the generated `ios/viewer/npm/` directory to the same location on both build hosts. This directory and `web/dist/` are ignored by Git. Node and npm come from Pixi.

The phone build requires Apple Silicon, Xcode, XcodeGen, a signing team and a paired iPhone with Developer Mode. The bridge task prepares the pinned Rust SDK with the slow-reader patch and builds libaom 3.12.1 for ARM64 iOS. To reuse an existing high-bit-depth device build, set `AOM_IOS` to its install prefix. The XCFramework includes Mac and physical iPhone slices.

```sh
export IPHONE_RERUN_DEVICE_UDID="<paired phone identifier>"
pixi run ios-build
pixi run ios-install
pixi run ios-launch-arkit
```

Repeat for the second phone. In Xcode use launch arguments `--capture-mode arkit -phoneName Pro12` and `--capture-mode arkit -phoneName Mini12` to give the two phones short, distinct entity roots. Without a name the app uses the vendor identifier. Names may contain letters, digits, hyphens and underscores.

## Capture

Run one coordinator on a trusted LAN. Bonjour must work between the devices. Allow TCP 50051 on the coordinator and TCP 9877 on each phone. Linux needs a running Avahi daemon. The UI listens on loopback only. Live phone servers use plaintext gRPC and have no authentication.

```sh
pixi run app --relay-lan
```

Open [the coordinator](http://127.0.0.1:7860/) on that machine. The relay flag forwards each browser connection to its phone when Chrome cannot reach local devices. Omit it for direct LAN access.

1. Open the app in landscape. Allow camera, local network and motion access. Choose **ARKit** for tracked colour and, on LiDAR devices, depth and confidence. **Dual camera** uses wide and ultra-wide cameras where supported.
2. Select both phones and wait for **Ready**. Choose **Confidence** and click **Start capture**. The phone view shows its colour stream next to sensor tabs. Use the arrow in the tab bar to reach the IMU plots. The desktop view shows both local ARKit poses with a tab for each phone and a shared IMU tab.
3. Keep the apps in the foreground. Backgrounding interrupts the camera. A coordinator outage leaves local recording running. Reconnect before stopping.
4. Click **Stop capture** and leave the apps open until transfer completes. The coordinator checks byte counts and SHA-256. Use **Retry download** if a transfer fails. Phone copies remain until explicitly deleted.
5. Select the session from the **Live** menu to replay both verified files. The files and layouts are under `recordings/<session-id>/`. The common `video` timeline starts at the coordinator's session origin. `source` preserves each phone's monotonic time. The clocks are synchronized in software. Camera exposures are independent, and each phone has its own local ARKit world origin (the two phones are not spatially aligned).

## Catalog

Add `--catalog-url rerun+http://127.0.0.1:51235` to the app command when the catalog can read the coordinator's paths and the browser can reach the catalog. The coordinator indexes completed sessions in `iphone-captures` as one segment per session and one layer per phone.

For a separate catalog host, copy the session directory and `recordings/catalog.json` to durable storage on that host. Run the following there. Keep the original session directory name and retain the files after registration.

```sh
pixi run register-copy --directory "$SESSION_DIR" --manifest "$MANIFEST" --catalog-url "$CATALOG_URL"
```

## Validation

Run `pixi run test`, `pixi run bridge-test` and `pixi run ui-build`. On a Mac, `pixi run check-macos` includes Swift tests. See [the investigation](INVESTIGATION.md) for device results, codec limits, the shared clock and restart evidence.
