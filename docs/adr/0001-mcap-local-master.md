# ADR 0001: MCAP is the device-local master recording format

**Status:** Superseded by [ADR 0002](0002-device-local-rrd.md) on 2026-09-08. Retained as historical context.

## Context

V4 records an authoritative device-local master while live-streaming a
disposable 720p proxy. Candidates: MCAP, VRS, RRD, MP4+sidecars, custom
length-delimited protobuf. Full comparison: "Prove Continuous Local
Capture" (vault). Key constraints: pure-Swift iPhone boundary (no
Objective-C++/Rust core), one application schema (our versioned Protobuf
domain messages), append-oriented durability with recovery tooling, strong
Rerun ingestion for replay.

## Decision

- **MCAP is canonical** for devices we control. The iPhone writes
  segmented MCAP via the official Swift writer plus a small SwiftProtobuf
  adapter.
- Schema records: name = fully qualified Protobuf message name; encoding =
  `protobuf`; data = a `FileDescriptorSet` generated with imports.
  Channels: `message_encoding = protobuf`. Message bytes are SwiftProtobuf
  `serializedData()`.
- The full authoritative sequence stays inside the Protobuf payload (MCAP's
  native sequence field is only uint32).
- Chunked writing with compression disabled initially (`useChunks = true`,
  `compressChunk = nil`, default CRC behavior); `chunkSize` tuned from a
  measured memory/crash-loss budget, separately from segment size.
- `log_time` uses one comparable recorder-local monotonic UInt64-ns domain,
  declared in metadata; original capture timestamps + clock ids live
  untouched inside the messages. Device uptime is never interpreted as
  Unix time.
- **VRS is an import/preservation format** for sources that already produce
  it (Aria-class); the iPhone never writes VRS.
- **RRD is derived output** of replay, never the master.

## Reconsideration criteria

Reopen this decision only if the spike/production measurements show:
sustained write throughput below 2× the live data rate, unbounded writer
memory, or crash recovery losing more than the current in-memory chunk +
largest in-flight message + unsynchronized filesystem data. In that case,
finish V1–V3 and stop V4 with the evidence — do not silently switch to VRS
or add an unapproved C++ bridge on iOS.

## Consequences

- One schema system (Protobuf) end to end; MCAP supplies container
  durability (chunk CRCs, `mcap recover`), indexes, and broad tooling.
- The coordinator's Protobuf→Rerun mapper is reused for replay, so live
  and authoritative visualization cannot diverge.
- Segment rotation, manifests, hashing, and transfer state are our
  responsibility (MCAP prescribes none of them) — specified in V4.
