# iphone-rerun

One iPhone autonomously live-streams its rear ultra-wide camera as H264 into a
[Rerun](https://rerun.io) viewer embedded in a Gradio coordinator. The phone
discovers the coordinator over Bonjour, connects, and streams — no buttons, no
host entry; it reconnects on its own through coordinator restarts and app
relaunches.

```
iPhone (Swift)                          Mac coordinator (Python)
NWBrowser → NWConnection  ── TCP ──▶    asyncio ingest :9911
AVCapture ultra-wide 720p30             └─ rr.VideoStream (H264)
└─ VideoToolbox → Annex-B                  └─ binary tee → gradio-rerun viewer
```

## Run

```sh
pixi run app                 # coordinator + web UI on 0.0.0.0:7861 (run unsandboxed)
pixi run ios-build           # xcodegen + xcodebuild for the dev phone
pixi run ios-install         # devicectl install
pixi run ios-launch          # devicectl launch with console attached
pixi run test                # python protocol/ingest/discovery tests
pixi run swift-test          # StreamCore framing/backoff/Annex-B tests
pixi run synthetic-client    # phone-free H264 test stream
pixi run python scripts/soak.py 6   # unattended restart/reconnect soak
```

Wire protocol v1: `u32be header_len | JSON header | u32be payload_len | payload`
with message types `hello` and `video_sample`. Live ingest state is mirrored to
`/tmp/iphone-rerun-status.json` every second for automation.

Notable operational constraints (hard-won): ingest uses port 9911 because 9877
is Rerun's own default; the dev phones are network-paired CoreDevice only, so
phone diagnostics come from a stdout mirror via `devicectl launch --console`
(libimobiledevice cannot see them); the coordinator must run unsandboxed or
mDNS resolution and inbound TCP silently fail.
