#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -f target/rerun/crates/utils/re_quota_channel/src/async_broadcast_channel.rs ]]; then
    mkdir -p target
    GIT_LFS_SKIP_SMUDGE=1 git clone --depth 1 --branch 0.44.0 https://github.com/rerun-io/rerun.git target/rerun
    test "$(git -C target/rerun rev-parse HEAD)" = f346ba2728b9f55afdfd5afdb2b976fecb98dcdd
    git -C target/rerun apply "$PWD/rerun-0.44.0-proxy-slow-reader.patch"
fi
grep -q SLOW_RECEIVER_TIMEOUT target/rerun/crates/utils/re_quota_channel/src/async_broadcast_channel.rs
