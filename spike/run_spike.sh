#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
OUT_DIR=/tmp/mcap-spike
MCAP="$REPO_DIR/.tools/mcap"

mkdir -p "$OUT_DIR"
rm -f "$OUT_DIR/spike-10s.mcap" "$OUT_DIR/spike.mcap" \
    "$OUT_DIR/crashed.mcap" "$OUT_DIR/recovered.mcap" \
    "$OUT_DIR/normal-10s.log" "$OUT_DIR/normal-60s.log" \
    "$OUT_DIR/crash.log" "$OUT_DIR/recovered-count.log"

cd "$SCRIPT_DIR"
swift build --disable-sandbox -c release
SPIKE="$SCRIPT_DIR/.build/release/McapSpike"

echo "== 10 second memory/throughput run =="
"$SPIKE" --duration 10 --output "$OUT_DIR/spike-10s.mcap" | tee "$OUT_DIR/normal-10s.log"
"$MCAP" doctor "$OUT_DIR/spike-10s.mcap"

echo "== 60 second normal run =="
"$SPIKE" --duration 60 --output "$OUT_DIR/spike.mcap" | tee "$OUT_DIR/normal-60s.log"
"$MCAP" doctor "$OUT_DIR/spike.mcap"

echo "== crash at 30 seconds of synthetic data =="
set +e
"$SPIKE" --crash --duration 60 --output "$OUT_DIR/crashed.mcap" >"$OUT_DIR/crash.log" 2>&1
CRASH_STATUS=$?
set -e
cat "$OUT_DIR/crash.log"
if [ "$CRASH_STATUS" -ne 9 ]; then
    echo "expected crash exit status 9, got $CRASH_STATUS" >&2
    exit 1
fi

"$MCAP" recover "$OUT_DIR/crashed.mcap" -o "$OUT_DIR/recovered.mcap"
"$MCAP" doctor "$OUT_DIR/recovered.mcap"
"$SPIKE" --count "$OUT_DIR/recovered.mcap" | tee "$OUT_DIR/recovered-count.log"

value() {
    awk -v key="$1" '$1 == key { print $2; exit }' "$2"
}

MBPS_10=$(value WRITE_MBPS "$OUT_DIR/normal-10s.log")
MBPS_60=$(value WRITE_MBPS "$OUT_DIR/normal-60s.log")
RSS_10=$(value PEAK_RSS_BYTES "$OUT_DIR/normal-10s.log")
RSS_60=$(value PEAK_RSS_BYTES "$OUT_DIR/normal-60s.log")
WRITTEN_VIDEO=$(value WRITTEN_VIDEO_MESSAGES "$OUT_DIR/crash.log")
WRITTEN_IMU=$(value WRITTEN_IMU_MESSAGES "$OUT_DIR/crash.log")
WRITTEN_BYTES=$(value WRITTEN_PROTOBUF_BYTES "$OUT_DIR/crash.log")
RECOVERED_VIDEO=$(value COUNTED_VIDEO_MESSAGES "$OUT_DIR/recovered-count.log")
RECOVERED_IMU=$(value COUNTED_IMU_MESSAGES "$OUT_DIR/recovered-count.log")
RECOVERED_BYTES=$(value COUNTED_PROTOBUF_BYTES "$OUT_DIR/recovered-count.log")

LOSS_VIDEO=$((WRITTEN_VIDEO - RECOVERED_VIDEO))
LOSS_IMU=$((WRITTEN_IMU - RECOVERED_IMU))
LOSS_BYTES=$((WRITTEN_BYTES - RECOVERED_BYTES))
LOSS_VIDEO_MS=$(awk -v count="$LOSS_VIDEO" 'BEGIN { printf "%.1f", count * 1000 / 30 }')
LOSS_IMU_MS=$(awk -v count="$LOSS_IMU" 'BEGIN { printf "%.1f", count * 1000 / 100 }')
RSS_DELTA=$((RSS_60 - RSS_10))
RSS_LIMIT=$((RSS_10 + 16 * 1024 * 1024))
CRASH_LIMIT=$((1024 * 1024 + 20 * 1024))

THROUGHPUT_PASS=$(awk -v a="$MBPS_10" -v b="$MBPS_60" 'BEGIN { print (a >= 2 && b >= 2) ? "PASS" : "FAIL" }')
if [ "$RSS_60" -le "$RSS_LIMIT" ]; then MEMORY_PASS=PASS; else MEMORY_PASS=FAIL; fi
if [ "$LOSS_BYTES" -le "$CRASH_LIMIT" ]; then CRASH_PASS=PASS; else CRASH_PASS=FAIL; fi
if [ "$THROUGHPUT_PASS" = PASS ] && [ "$MEMORY_PASS" = PASS ] && [ "$CRASH_PASS" = PASS ]; then
    OVERALL=PASS
else
    OVERALL=FAIL
fi

echo "== FINAL SUMMARY =="
echo "10s throughput: $MBPS_10 MB/s; peak RSS: $RSS_10 bytes"
echo "60s throughput: $MBPS_60 MB/s; peak RSS: $RSS_60 bytes; delta: $RSS_DELTA bytes"
echo "Crash loss video: $LOSS_VIDEO messages ($LOSS_VIDEO_MS ms)"
echo "Crash loss IMU: $LOSS_IMU messages ($LOSS_IMU_MS ms)"
echo "Crash loss protobuf bytes: $LOSS_BYTES (limit: $CRASH_LIMIT)"
echo "Throughput criterion: $THROUGHPUT_PASS"
echo "Bounded-memory criterion: $MEMORY_PASS"
echo "Crash-loss criterion: $CRASH_PASS"
echo "OVERALL: $OVERALL"
