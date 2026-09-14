# Final RRD migration code-quality review

Reviewed the migration from checkpoint `6fafd8539a2f82fef3e064336f99aed3fd895481`, including the native bridge and preview worker, Swift capture/control ownership, Python capture coordinator, Gradio lifecycle, blueprint, dependencies, and tests.

## Findings resolved

- Readiness and clock acceptance were duplicated in Start, health reporting, and the GUI. `Phone.synchronized` and `Phone.ready` now own those rules. Session completion was also duplicated; `Session.finished` now owns it for release, health, and archive selection. No new state machine or service layer was added.
- A phone-copy deletion request could return HTTP 200 after the WebSocket send failed. It now returns HTTP 409, matching retry behavior. A regression test at the HTTP/ASGI transport boundary failed with 200 before the fix and passes after it. The test retains the verified Mac file.

## Structure retained deliberately

- Swift owns camera callbacks and serialized logging. Python owns membership, clock exchange, and verified downloads; it does not translate sensor payloads.
- The native preview worker remains necessary for bounded, disposable network delivery and keyframe recovery. Replacing it with stock multi-sink dispatch would remove the tested network-isolation guarantee. RRD is the only recording format; Rerun's own network protocol still uses gRPC internally.
- The official Gradio component remains mounted. The review adds no custom viewer adapter, frontend fork, per-capture server restart, or activation workaround.
- No handwritten production source exceeds 1,000 lines. The largest is the existing 740-line MultiCamSource.swift; the coordinator is 540 lines. Splitting these solely to lower line counts would move complexity rather than remove it.

## Validation

61 Python tests passed; one optional mDNS soak was skipped. Existing native and Swift validation remains applicable because this review changes only Python control rules. A fresh Chrome/Playwright two-phone session, `170893f0e43341c6a50a5444cdad19b0`, exercised UI Start and Stop after deployment. Both archives verified, no capture or transfer failures were reported, and live/archive pixels showed both RGB/depth streams and the shared world. Chrome reported no console errors. Evidence is local at `/tmp/fleet-artifacts/iphone-rerun/final-review-live.png` and `final-review-archive.png`.

The earlier intermittent stale-frame delay is not claimed fixed by this review. Four physical phones were not available. No new high-confidence blocking finding remains in the reviewed paths; this is not a proof against all runtime or device failures.

## Code reduction

Comparison against the saved MCAP checkpoint counts physical UTF-8 source lines, including blanks and comments. Generated bindings and tests are separate from handwritten production code. Source extensions counted: Python/stubs, Swift, Rust, C/C++ headers/sources, shell, protobuf, JavaScript/TypeScript, and HTML. Binary assets, documentation, configuration and dependency lockfiles are excluded from the table. New bridge, tests and validation scripts are included, so these are net reductions rather than gross deletions.

| Category | Before | After review | Net removed |
|---|---:|---:|---:|
| Handwritten production source | 19,808 | 9,409 | 10,399 (52.5%) |
| Generated sensor bindings | 7,880 | 0 | 7,880 |
| Test source | 12,857 | 2,455 | 10,402 |
| Total source | 40,545 | 11,864 | 28,681 (70.7%) |

The reduction covers the whole RRD migration: MCAP recording/replay, custom sensor transport and generated bindings, server-side translation, and obsolete tests. It cannot be attributed solely to removing the MCAP library dependency.
