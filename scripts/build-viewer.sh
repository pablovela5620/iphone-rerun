#!/bin/bash
set -euo pipefail
root=$(pwd)
depth=$(realpath "${1:?depth-seg-lerobot checkout}")
robo=$(realpath "${2:?robocap-pure-rerun checkout}")
stock=$(realpath "${3:?stock 0.44 viewer containing npm/index.js}")
build="$root/ios/RerunBridge/target/web-build"
mkdir -p "$build"
# The depth branch supplies segmentation and its dependency graph. RoboCap supplies
# the zero-copy renderer and the matching patch preparation tool.
git -C "$depth" archive 5399e9cdb packages/{depth-video-viewer,gsplat-rust-renderer,canonical-viewer/rust,canonical-viewer/tools} | tar xf - -C "$build"
git -C "$robo" archive 5cfe57282 packages/canonical-viewer/{patches,canonical_viewer} | tar xf - -C "$build"
cd "$build/packages/canonical-viewer"
export PYTHONPATH=$PWD
pixi run --manifest-path "$depth/pixi.toml" -e canonical-viewer-web --frozen python "$PWD/tools/build_web.py" --stock-dir "$stock" --out-dir "$build/viewer"
mkdir -p "$root/ios/viewer/npm"
cp "$build/viewer/npm/"{index.js,re_viewer.js,re_viewer_bg.wasm} "$root/ios/viewer/npm/"
