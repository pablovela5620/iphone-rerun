#!/bin/bash
set -euo pipefail
repo_root="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$repo_root"
mode="${1:-all}"
manifest="ios/RerunBridge/Cargo.toml"
bridge_root="$repo_root/ios/RerunBridge"
artifact_root="$repo_root/ios/StreamCore/Artifacts"
case "$mode" in
  host) pixi run cargo build --locked --release --manifest-path "$manifest" ;;
  device) IPHONEOS_DEPLOYMENT_TARGET=18.0 pixi run cargo build --locked --release --manifest-path "$manifest" --target aarch64-apple-ios ;;
  simulator) IPHONEOS_DEPLOYMENT_TARGET=18.0 pixi run cargo build --locked --release --manifest-path "$manifest" --target aarch64-apple-ios-sim ;;
  all)
    "$0" host
    "$0" device
    "$0" simulator
    mkdir -p "$artifact_root"
    staging_root="$(mktemp -d "$artifact_root/.bridge-build.XXXXXX")"
    trap 'rm -rf "$staging_root"' EXIT
    xcodebuild -create-xcframework \
      -library "$bridge_root/target/release/libiphone_rerun_bridge.a" -headers "$bridge_root/include" \
      -library "$bridge_root/target/aarch64-apple-ios/release/libiphone_rerun_bridge.a" -headers "$bridge_root/include" \
      -library "$bridge_root/target/aarch64-apple-ios-sim/release/libiphone_rerun_bridge.a" -headers "$bridge_root/include" \
      -output "$staging_root/RerunBridge.xcframework"
    rm -rf "$artifact_root/RerunBridge.xcframework"
    mv "$staging_root/RerunBridge.xcframework" "$artifact_root/RerunBridge.xcframework"
    ;;
  *) echo "Usage: $0 [host|device|simulator|all]" >&2; exit 2 ;;
esac
