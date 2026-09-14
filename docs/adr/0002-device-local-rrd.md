# ADR 0002: Record RRD directly on each iPhone

Status: Accepted by the user, 2026-09-08. Supersedes ADR 0001.

Each iPhone logs sensor data through Rerun 0.37.1. Its local RRD is the canonical recording. A bounded preview path sends the same Rerun data to the coordinator's viewer. The Python coordinator no longer converts sensor messages or re-encodes depth.

The Swift capture sources remain native. A small C ABI exposes the Rust SDK to Swift. This is a project-tested iOS build, not a claim of official iOS support. Embedding Python through mobile-forge would add another runtime without removing the native camera boundary.

## Archive and preview

Rerun's stock multi-sink dispatch can wait on the network sink. That does not meet the requirement that preview failure must not block the archive. The bridge therefore owns an archive recording stream and a separate bounded, cancellable preview stream. Both use the same entity paths and mapped timestamps. Canonical files use the capture ID; all preview streams use that ID with a `-preview` suffix. The official Gradio component opens sources additively, so distinct IDs prevent preview samples from merging into canonical playback. The preview transport uses Rerun's own protocol; the former application sensor gRPC services and schemas are removed.

Preview is enabled by default and fixed for the duration of a capture. A full queue can drop preview data and wait for a new video keyframe. Local capture continues. This protects the archive from network failure, not from disk failure, process termination, or capture-source failure. An SDK flush is not a claim of power-loss durability.

## Coordination

A small WebSocket JSON channel carries Start, Stop, clock probes, readiness, and transfer commands. Rerun data is not used as a remote command bus. One to four selected phones must be connected and clock-ready before Start. Membership is fixed until Stop. Phones retain source timestamps and log the shared clock mapping on the video timeline.

Each phone records capture statistics and diagnostics in its RRD, including during a network outage. The blueprint includes a recording statistics tab. Transfer progress remains coordinator state because it occurs after the phone file has closed.

Stop closes each local RRD. HTTP transfers each file to the coordinator, which verifies its declared byte count and SHA-256 before exposing it as downloaded. Interrupted captures or transfers are reported explicitly. Phone files remain until the user explicitly deletes a verified copy.

A shared blueprint sidecar opens with live preview and downloaded files in one viewer. It preserves the camera, depth, world, and IMU layout without changing the canonical file hashes. Distinct phone coordinate frames are not a calibrated spatial alignment.

## Validation

Release acceptance requires physical-device capture, verified file downloads, decoded RRD contents, Chrome/Playwright viewer pixel evidence, and a visible TV timing probe. Network isolation is also tested through the bridge's public ABI against unavailable and stalled receivers. A successful process exit alone is not viewer validation.

## Viewer lifecycle

Use the official `gradio-rerun==0.37.1` component in Gradio. Keep it mounted across capture transitions; update its sources rather than navigating an iframe. The live proxy stays connected across captures and uses a 512 MiB memory limit; distinct session IDs separate recordings without restarting the connection. Retain the portable blueprint and its HTTP-loadable RRD wrapper. Preview and archive remain distinct recordings in the same viewer.
