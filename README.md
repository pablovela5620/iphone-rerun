# iphone-rerun

An iPhone live-streams its sensors — hardware-encoded H.264 video, poses,
IMU, LiDAR depth — into a [Rerun](https://rerun.io) viewer embedded in a
Gradio coordinator, while simultaneously recording everything on-device
into MCAP as the authoritative master. The phone discovers the coordinator
over Bonjour, connects one gRPC/HTTP2 channel, and reconnects on its own
through coordinator restarts and app relaunches; capture starts and stops
only from the coordinator's UI.

| iPhone 12 mini — ARKit (world, camera, IMU) | iPhone 12 mini — dual (rig, wide, ultrawide) |
| --- | --- |
| ![arkit live](https://github.com/pablovela5620/iphone-rerun/blob/evidence/v45-thermo/mini1-arkit-live.png?raw=true) | ![dual live](https://github.com/pablovela5620/iphone-rerun/blob/evidence/v45-thermo/mini1-dual-live.png?raw=true) |

| iPhone 16 Pro — ARKit + LiDAR depth + confidence | iPhone 16 Pro — dual + LiDAR depth |
| --- | --- |
| ![arkit depth](https://github.com/pablovela5620/iphone-rerun/blob/evidence/v45-thermo/16pro-arkit-depth-live.png?raw=true) | ![dual lidar](https://github.com/pablovela5620/iphone-rerun/blob/evidence/v45-thermo/16pro-dual-lidar-live.png?raw=true) |

## Architecture

```mermaid
flowchart LR
  subgraph Phone["iPhone sensor node (Swift)"]
    direction TB
    SRC["CaptureSource<br/>(ARKitSource | MultiCamSource)"]
    ENC["H264Encoders + IMU<br/>+ optional depth"]
    RT["NodeRuntime<br/>one StreamChannel per stream"]
    PRE["on-screen previews<br/>(camera + turbo depth)"]
    REC["LocalRecorder<br/>MCAP segments + manifest"]
    TA["TransferAgent<br/>resumable upload"]
    SRC --> ENC --> RT
    SRC --> PRE
    RT --> REC --> TA
  end

  subgraph Coordinator["Coordinator (Python)"]
    direction TB
    ADV["mDNS advertiser<br/>single-coordinator election"]
    GRPC["CoordinatorServer :50051"]
    ADM["admission ledger<br/>+ sample validation"]
    LOGQ["bounded logging queue"]
    RR["VideoLogger facade<br/>(arkit | dual loggers, blueprints)"]
    UI["Gradio UI + embedded viewer :7860"]
    ACC["accepted/ recording store"]
    ST["health → status.json (1 Hz)"]
    GRPC --> ADM --> LOGQ --> RR --> UI
    GRPC --> ST
    GRPC --> ACC
  end

  ADV -. "Bonjour _iphone-rerun._tcp" .-> SRC
  RT <--> |"Control (bidi): hello/welcome, Start/Stop,<br/>Configure, status, calibration report"| GRPC
  RT --> |"5 sample-stream RPCs:<br/>video · pose · imu · depth · confidence"| GRPC
  TA --> |"ReportInventory + UploadSegment"| GRPC
```

- **The wire contract is the proto tree** (`proto/iphone_rerun/v1/`, protocol
  version 5, no negotiation — mismatches fail the handshake loudly). Bindings
  for both languages are generated and committed; `pixi run codegen`
  regenerates and CI rejects drift.
- **Every sample carries a full identity**: node, stream, coordinator session,
  stream epoch, per-epoch sequence, capture id, monotonic source timestamp,
  clock domain. Poses are honest at the schema level — `PoseSample` is a
  `oneof` of `WorldPose` (translation + quaternion + exact-frame intrinsics)
  or `DeviceAttitude` (quaternion only). Camera calibrations travel once per
  epoch on Control: pinhole intrinsics per stream plus an optional `Mat4`
  factory extrinsic — absent when the device cannot vouch for one.
- **Live is disposable, the recording is not.** The live path uses bounded
  drop-oldest queues so capture never waits on the network, and drops surface
  as visible sequence gaps. The on-device MCAP recorder sits before those
  queues and misses nothing that was captured.

## Capture modes

ARKit and any second capture session evict each other at the OS level
(probed on-device, both start orders — `docs/v4.5-dual-camera-probe.md`),
so poses and dual-camera capture are a per-capture choice:

| | **Dual camera** (default) | **ARKit** |
| --- | --- | --- |
| video | `video/wide` + `video/ultrawide`, 720p30 each | `video/wide` (from the ARKit frame) |
| pose | `pose/motion` — gravity-referenced attitude, 30 Hz (yaw arbitrary, no translation) | `pose/arkit` — full 6-DoF world pose + per-frame intrinsics |
| depth | `depth/lidar` on LiDAR hardware (optional) | `depth/arkit` scene depth (optional) |
| confidence | — (AVFoundation exposes none) | `confidence/arkit` per-pixel classes (optional) |
| imu | `imu/motion`, 100 Hz | `imu/motion`, 100 Hz |
| calibration | intrinsics per camera + factory wide→ultrawide extrinsic (`Mat4`) | intrinsics ride each pose |
| viewer | gravity-aligned rig with calibrated frustums | world view, trajectory, posed video |

Video, pose, depth, and confidence from one ARKit frame share a capture id,
so they associate exactly — never by timestamp. In dual mode the wide leg
upgrades to the LiDAR depth camera when the hardware supports pairing it
with the ultra-wide, and depth geometry comes exclusively from the
`AVDepthData` calibration on the wire; uncalibrated depth logs 2D-only.
Offline pose derivation for dual captures (VIO on wide + IMU) is future
work; the recorded master carries everything it needs.

The phone's screen shows the live wide camera and, when depth flows, a
turbo-colorized depth pane — both fed through one-slot latest-frame handoffs
strictly after encoder submission, so a slow display can only drop preview
frames, never stall capture:

| camera preview | depth pane |
| --- | --- |
| ![camera preview](https://github.com/pablovela5620/iphone-rerun/blob/evidence/v45-phone-preview/02-demo-frames-rendering.png?raw=true) | ![depth preview](https://github.com/pablovela5620/iphone-rerun/blob/evidence/v45-depth-preview/01-depth-pane-simulator.png?raw=true) |

## Recording, transfer, replay

The phone is the recorder of record: every captured sample is written
on-device into chunked, CRC'd protobuf MCAP segments (official Swift writer;
each schema embeds the `FileDescriptorSet` that wrote it), independent of
the network.

```mermaid
flowchart LR
  CAP["capture<br/>(new epoch per Start)"] --> ING["RecorderIngress<br/>ordered, byte-bounded"]
  ING --> SEG["MCAP .partial segment<br/>video gated to first keyframe"]
  SEG --> SEAL["seal at ~30 s / 256 MiB:<br/>fsync · magic check · SHA-256"]
  SEAL --> UP["TransferAgent: resume from<br/>durable offset, yields to live"]
  UP --> VER["coordinator verifies size,<br/>SHA-256, MCAP structure"]
  VER --> OK["accepted recording store"]
  OK --> REP["pixi run replay"]
  REP --> RRD["derived .rrd"]
  REP --> RECON["reconciliation.json:<br/>authoritative vs live"]
```

Interrupted partials are frozen, uploaded as recovery candidates once the
recording completes, and recovered with the official `mcap` CLI (truthfully
marked lossy when bytes were lost). Replay reads accepted segments only —
including recordings made by older builds, decoded through their embedded
schema descriptors — and the reconciliation report quantifies exactly what
the disposable live path missed. `docs/adr/0001-mcap-local-master.md`
records the format decision.

## Using it

```sh
pixi run app                 # coordinator + web UI on 0.0.0.0:7860 (run unsandboxed)
pixi run ios-build           # xcodegen + xcodebuild for the dev phone
pixi run ios-install         # devicectl install (update-in-place)
pixi run ios-launch          # launch with console attached (default: dual mode)
pixi run ios-launch-arkit    # launch in ARKit mode
pixi run ios-launch-dual     # launch in dual-camera mode
pixi run ios-terminate       # stop the app (launch fails silently if it's already running)
pixi run replay -- --recording-id <id> --output out.rrd   # derived RRD from accepted MCAP
pixi run sync-probe serve --port 8765                     # fullscreen flash-pattern page
pixi run sync-probe analyze --accepted coordinator-recordings/accepted --json sync-probe.json
pixi run check               # portable CI gate: codegen drift + python tests
pixi run check-macos         # + swift tests and full two-language codegen check
pixi run synthetic-client    # phone-free gRPC sensor node (full lifecycle)
pixi run soak -- --cycles 6  # unattended restart/reconnect soak
pixi run fetch-mcap-cli      # pinned official mcap CLI into .tools/ (recovery/doctor)
```

macOS prerequisite: `brew install xcodegen` (the one tool pixi cannot
deliver on macOS today). The dev phone is discovered automatically
(`scripts/select_device.py`); set `IPHONE_RERUN_DEVICE_UDID` to pin one.

**Workflow.** Start the coordinator, launch the app on the phone (the mode
is fixed per launch), and open `http://localhost:7860`. Phones connect on
their own and remain visible in the **Nodes** table across disconnects.
**Start capture** and **Stop capture** are session-scoped broadcasts to all
participating nodes. Every Start opens a fresh viewer recording under an
application id derived from the sorted node-mode multiset (for example,
`iphone-rerun-arkit+dual`), preserving a layout compatible with that exact
capture composition.

Coordinator state mirrors to `/tmp/iphone-rerun-status.json` once per
second. Schema 8 has top-level `session_id`, `capture`,
`viewer_recording_id`, and persistent `nodes`; each node carries lifecycle,
per-stream rates/drops/ages, latency, capabilities/configuration,
thermal/battery, recording state, calibrations, and clock-sync quality.
Protocol v6 adds periodic `TimePing`/`TimePong` exchange; the node list shows
the resulting offset and uncertainty. Each accepted recording also receives
a `sync_report.json` with the capture/session ids, per-node affine mapping
history, drift and uncertainty, freshness, and flagged quality failures.

For an optical cross-check, serve the sync-probe page fullscreen, capture it
with at least two nodes, then run `sync-probe analyze` over the accepted
tree. Analysis applies the mapping valid at each flash, reports unmatched
coverage, and gates the observed delta plus mapping/exposure uncertainty at
33 ms while reporting the 10 ms target separately.

For unattended automation only,
`IPHONE_RERUN_AUTO_START=1 pixi run app` restores handshake-triggered
capture (note: the embedded live view still attaches on the UI's Start).

## Platforms & operational notes

Supported coordinator platforms: macOS ARM64, Linux x86_64, Linux ARM64
(pixi-declared and exercised in CI). Linux discovery requires avahi-utils
plus a running avahi-daemon; `IPHONE_RERUN_NO_ADVERTISE=1` is the explicit
synthetic/CI opt-out — advertising is never silently disabled. A second
coordinator on the same network refuses to start (owner-election over
mDNS, best-effort); `IPHONE_RERUN_ALLOW_MULTIPLE_COORDINATORS=1` overrides.

Hard-won constraints: the dev phones are network-paired CoreDevice only,
so phone diagnostics come from a stdout mirror via `devicectl launch
--console` (libimobiledevice cannot see them); the coordinator must run
unsandboxed or mDNS registration and inbound connections silently fail;
mDNS registration goes through the OS daemon (`dns-sd`/`avahi-publish`,
supervised) because python-zeroconf stopped answering queries after ~2
minutes.

Deeper docs: `docs/arkit-conventions.md` (every ARKit frame/axis
convention, pinned), `docs/v4.5-dual-camera-probe.md` (why ARKit + a second
session is impossible, measured), `docs/adr/0001-mcap-local-master.md`
(recording format decision).

### Live viewer batching

The live Rerun recording uses `ChunkBatcherConfig.LOW_LATENCY()` (about an 8 ms
flush tick), including after capture rotation. The coordinator polls available
RRD bytes every 8 ms without forcing a flush while holding the logging lock.
This favors prompt viewer updates over large, compact chunks; live RRD streams
can therefore contain more chunks and incur more metadata/transport overhead.
This is a batching interval, not a guarantee of end-to-end display latency.

Phone MCAP masters retain their existing recording format and segmentation.
Offline MCAP-to-RRD replay retains Rerun's default batching. If saving a copy of
the live RRD stream, compact that derived file afterward with `rerun rrd optimize`
when storage efficiency matters. The source pattern is the
[SO100 live server](https://github.com/rerun-io/so100-hackathon/blob/main/tools/apps/so100_server.py)
and its [post-recording compaction](https://github.com/rerun-io/so100-hackathon/blob/main/src/so100_hackathon/takes.py).

### Depth transport and confidence

The iPhone converts depth to UInt16 millimeters and encodes it as lossless
16-bit grayscale PNG using ImageIO before recording or sending it. The same
encoded sample goes to local MCAP and live gRPC. The coordinator passes PNG
bytes directly to `rr.EncodedDepthImage` with `meter=1000`; it does not decode
and recompress them. This preserves the UInt16 values, including invalid zero.
The earlier conversion from floating-point meters to integer millimeters still
rounds depth values. If PNG encoding fails, the phone falls back to raw UInt16.

Confidence defaults off. **Send confidence (include all streams)** enables it
for every connected phone and future connections; video, depth, pose, and IMU
remain enabled. The choice affects both live transmission and local MCAP.
Protocol V7 is required on both the coordinator and phone apps.
