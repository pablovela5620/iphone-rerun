# V4 Swift MCAP Writer Spike Results

Date: 2026-07-14  
Verdict: **PASS**

## Configuration exercised

- Official `foxglove/mcap` Swift writer at revision `bb46eee0c0566c9f4800f6b5e33bed8cc0fdda0f`.
- Chunked output with `useChunks: true`, `compressChunk: nil`, the default 1 MiB chunk target, and default CRC/index/statistics options.
- Two protobuf schemas, `iphone_rerun.v1.VideoSample` and `iphone_rerun.v1.ImuSample`. Each schema record contains the committed `FileDescriptorSet`; both channels use `message_encoding = protobuf`.
- Synthetic monotonic timestamps beginning at zero. Video is 30 Hz with 16,600-byte random payloads and a 20,000-byte keyframe every 30 frames. IMU is 100 Hz.
- Release build using Apple Swift 6.3.2 on arm64 macOS. Recovery/validation used `mcap 0.2.0` (`mcap-rust 0.25.0`).

## Normal write and readback

| Synthetic duration | File bytes | Messages | Wall time | Sustained write | Peak RSS |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 10 s | 5,305,627 | 1,300 | 0.004264 s | 1,244.235 MB/s | 12,091,392 B (11.53 MiB) |
| 60 s | 31,673,129 | 7,800 | 0.032356 s | 978.882 MB/s | 14,450,688 B (13.78 MiB) |

The 60-second file contains exactly 1,800 video messages and 6,000 IMU messages. Swift reader readback returned the same per-channel counts and the same 31,267,840 total protobuf bytes. `mcap doctor` passed both the 10-second and 60-second files. `mcap info` reported 31 uncompressed chunks, no overlaps, a maximum uncompressed chunk size of 1.05 MB, and a 59.99-second data span.

Peak RSS increased by 2,359,296 bytes (2.25 MiB) while duration and output size increased by 6x. This small fixed allocator/high-water variation is treated as bounded: it is far below the script's conservative stability allowance of 16 MiB and does not scale with the additional 50 seconds of data.

## Crash and recovery

The crash process called `_exit(9)` immediately before the first message at the 30-second mark and did not call `MCAPWriter.end()`.

| Metric | Before crash | Recovered | Loss | Data time represented by loss |
| --- | ---: | ---: | ---: | ---: |
| Video messages | 900 | 899 | 1 | 33.3 ms at 30 Hz |
| IMU messages | 3,000 | 2,994 | 6 | 60.0 ms at 100 Hz |
| Total messages | 3,900 | 3,893 | 7 | — |
| Protobuf bytes | 15,631,578 | 15,613,893 | 17,685 | — |

The lost video protobuf data was 16,719 bytes, or about 501.6 bytes/ms over its 33.3 ms interval. The lost IMU protobuf data was 966 bytes, or 16.1 bytes/ms over its 60.0 ms interval. The aggregate lost protobuf data was 17,685 bytes. The incomplete input was 15,810,421 bytes; the recovered, finalized MCAP was 15,832,757 bytes and passed `mcap doctor`.

The crash bound used by `run_spike.sh` is one 1 MiB chunk plus one maximum payload allowance of 20 KiB: 1,069,056 bytes. The measured 17,685-byte protobuf loss is 1.65% of that bound.

## Acceptance verdict

| Criterion | Threshold | Result | Verdict |
| --- | --- | --- | --- |
| Sustained throughput | At least 2 MB/s | 978.882 MB/s on the 60 s run | **PASS** |
| Bounded memory | 60 s peak RSS no more than 16 MiB above 10 s peak | +2.25 MiB | **PASS** |
| Crash loss | No more than current 1 MiB chunk plus one in-flight message | 17,685 protobuf bytes; 1 video + 6 IMU messages | **PASS** |

Overall: **PASS**. The official Swift MCAP writer met the V4 spike reconsideration criteria under this synthetic workload.

## Reproduction

From the repository root:

```sh
spike/run_spike.sh
```

Artifacts and machine-readable logs are written under `/tmp/mcap-spike/`.
