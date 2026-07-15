# iphone-rerun

One iPhone live-streams hardware H264 into a [Rerun](https://rerun.io) viewer
embedded in a Gradio coordinator. The app has two capture modes: Dual camera
(wide + ultra-wide), which is the default, and ARKit (video + pose). The phone
discovers the coordinator over Bonjour and connects one gRPC/HTTP2 channel;
capture begins only from the coordinator's **Start capture** control and it
reconnects on its own through coordinator restarts and app relaunches.

```
iPhone Sensor Node (Swift)                 Coordinator (Python)
NWBrowser (discovery only)                 grpc.aio server :50051
NodeRuntime ── one gRPC channel ──▶        ├─ Control (bidi): hello/welcome,
├─ Control RPC: commands/acks/status       │    Start/Stop commands, acks, status
└─ StreamVideo RPC: one Annex-B            └─ StreamVideo: identity checks,
   access unit per message                      sequence-gap drop accounting
Dual AVCapture wide + ultra-wide                └─ rr.VideoStream (H264, no
└─ VideoToolbox H264 → bounded                     decode) → bounded fan-out →
   drop-oldest queue (60)                          gradio-rerun viewer :7860
```

In ARKit mode (V2) the phone additionally streams camera pose and pinhole
intrinsics from the exact same `ARFrame` as each video sample, associated
only by a shared capture id (`docs/arkit-conventions.md` pins every
convention); the coordinator renders the camera frustum, trajectory, and
posed video under a node-local `world`.

In V4 the phone is the recorder of record: every captured sample is written
on-device into chunked, CRC'd protobuf MCAP segments (official Swift writer;
schemas carry the committed `FileDescriptorSet`), independent of the network.
The live gRPC path stays disposable — freshness first, drops allowed — while
sealed segments transfer to the coordinator with durable, fsync-checkpointed
resume, whole-file SHA-256 verification, and structural MCAP verification
before acceptance. Interrupted partials are frozen, uploaded as recovery
candidates, and recovered with the official `mcap` CLI (truthfully marked
lossy when bytes were lost). `pixi run replay` derives a fresh `.rrd` from
accepted segments only, and a reconciliation report quantifies exactly what
the live path missed (`docs/adr/0001-mcap-local-master.md` records the
format decision and the writer spike results).

The wire contract is the authoritative proto tree in `proto/iphone_rerun/v1/`
(one protocol version; mismatches fail the handshake loudly). Swift and
Python bindings are generated from it and committed; `pixi run codegen`
regenerates, CI rejects drift. Every video sample carries node, stream,
coordinator session, stream epoch, per-epoch sequence, capture id, source
monotonic timestamp, clock-domain id, keyframe flag, and codec config id;
the coordinator records receive time separately. Live freshness comes from a
fixed-capacity drop-oldest queue on the phone — capture never waits on the
network, and drops surface as visible sequence gaps.

## Run

```sh
pixi run app                 # coordinator + web UI on 0.0.0.0:7860 (run unsandboxed)
pixi run ios-build           # xcodegen + xcodebuild for the dev phone
# macOS prerequisite: XcodeGen generates the .xcodeproj and is the one
# tool pixi cannot deliver on macOS today: `brew install xcodegen`.
pixi run ios-install         # devicectl install (update-in-place)
pixi run ios-launch          # devicectl launch with console attached
pixi run ios-launch-arkit    # launch in ARKit mode (pose+intrinsics streams)
pixi run ios-launch-dual     # launch in the default dual-camera mode
pixi run test                # python server/discovery/fanout/recovery tests
pixi run swift-test          # StreamCore runtime/queue/Annex-B tests
pixi run synthetic-client    # phone-free gRPC sensor node (full lifecycle)
pixi run soak -- --cycles 6  # unattended restart/reconnect soak
pixi run codegen             # regenerate protobuf/gRPC bindings (both languages)
pixi run fetch-mcap-cli      # pinned official mcap CLI into .tools/ (recovery/doctor)
pixi run replay -- --recording-id <id> --output out.rrd   # derived RRD from accepted MCAP
```

The dev phone is discovered automatically (`scripts/select_device.py`); set
`IPHONE_RERUN_DEVICE_UDID` to pin one. Coordinator state is mirrored to
`/tmp/iphone-rerun-status.json` once per second (schema 7: state, session,
epoch, sequence, rate, local/observed drops, capture-to-send and
receive-to-viewer latency components, and viewer recording id). For unattended
automation only, `IPHONE_RERUN_AUTO_START=1 pixi run app` restores
handshake-triggered capture.

Supported coordinator platforms: macOS ARM64, Linux x86_64, Linux ARM64
(pixi-declared and exercised in CI). Linux discovery requires avahi-utils
plus a running avahi-daemon; `IPHONE_RERUN_NO_ADVERTISE=1` is the explicit
synthetic/CI opt-out — advertising is never silently disabled. The gated
mDNS regression soak runs with `IPHONE_RERUN_MDNS_SOAK=1`.

Notable operational constraints (hard-won): the dev phones are
network-paired CoreDevice only, so phone diagnostics come from a stdout
mirror via `devicectl launch --console` (libimobiledevice cannot see them);
the coordinator must run unsandboxed or mDNS registration and inbound
connections silently fail; mDNS registration goes through the OS daemon
(`dns-sd`/`avahi-publish`, supervised) because python-zeroconf stopped
answering queries after ~2 minutes.
