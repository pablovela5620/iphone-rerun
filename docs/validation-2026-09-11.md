# Catalog replay and persistent Gradio viewer — 2026-09-11

The official gradio-rerun component remains mounted. Start opens the session's
preview; Stop leaves the last frame visible. Saved capture / View saved capture
opens a Rerun catalog segment. View live reselects the active preview.

Each verified phone RRD is registered as a distinct layer of the shared capture
ID. All captures are segments in the shared `iphone-captures` dataset. Phone files
remain distinct layers. Its shared blueprint covers the union of recorded phones
and camera modes. The app connects to the existing catalog at
`rerun+http://dgx-spark:9988`; it no longer owns a catalog server. Phone-local recording and bounded preview
sinks are unchanged. No RRD is rewritten or compacted by registration.

## Findings and fixes

- SO100 uses explicit recording selection/following and a low-latency proxy flush
  interval. This app retains Gradio and sets the proxy's default flush tick to
  8 ms (an explicit environment setting still wins).
- In Chrome, Rerun 0.37.1 accepted open() URLs but an idle canvas did not process
  them until an input event. A standard canvas focus event woke it. Gradio now
  focuses once after a source transition, with preventScroll; there is no
  private viewer API, synthetic click, polling focus loop, or remount.
- A timer response could restore an obsolete phone checkbox selection. Idle
  refreshes now update choices/readiness without setting the selected value.
- Catalog replay uses same-origin RerunCloudService requests over the existing
  private HTTPS gateway; no new externally exposed port is required.

## Evidence

- Python regression suite: 62 passed, 1 skipped (opt-in mDNS soak) on macOS ARM64
  and Linux ARM64 / DGX Spark. Catalog tests verify both phone entities and a
  default blueprint after catalog restart, including repeated registration.
- Chrome uses ANGLE Metal / Apple M4. Existing two-phone archives render RGB,
  depth, world, IMU, and the saved Capture / Recording statistics layout.
- Physical Spark capture 4e934d68954841bbb2d8f8ff0b39186c: one connected iPhone,
  preview enabled, confidence disabled, verified transfer, no capture or transfer
  failures. Start and replay rendered without an extra click inside the viewer.
- A second replay → capture → Stop → replay cycle produced verified capture
  67396d3dc0eb4859a64b220703cf4499. Both cycles retained canvas identity and
  ended without browser errors. Cycle-two screenshots show live and saved data.
- Local evidence: /tmp/catalog-spark-live.png, /tmp/catalog-spark-saved.png,
  /tmp/catalog-rendered.png, /tmp/catalog-spark-validated.webm.

## Limits

The second phone was offline for this run. Two-phone replay was validated using
existing recordings; this is not a new two-phone synchronization measurement.
The live viewer still reported roughly 2 seconds of latency in one sample. The
idle-canvas fix is not proof that all end-to-end streaming latency is removed.

## Shared dataset correction

The initial per-capture datasets were removed by shutting down the old app-owned
catalog. Original RRD files were retained and registered on the existing server.
Regression coverage now requires two captures in one dataset across client
recreation. The live-preview proxy remains because the existing catalog server
returns HTTP 404 for MessageProxyService/ReadMessages.

Verified on the existing 0.37.0 server at port 9988: `iphone-captures` contains
four capture segments; all 11 pre-existing datasets remain. Chrome replay of
`a4c23570a34f4991a67bd38441c62a49` shows both phone images, depth, world, and IMU
with no browser errors. Screenshot: /tmp/shared-dataset-two-phones.png.
