#!/bin/bash
set -euo pipefail
repo_root="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$repo_root"
mode="${1:-all}"
manifest="ios/RerunBridge/Cargo.toml"
bridge_root="$repo_root/ios/RerunBridge"
artifact_root="$repo_root/ios/StreamCore/Artifacts"
bash "$bridge_root/prepare.sh"
export AOM_IOS="${AOM_IOS:-$bridge_root/target/aom-ios}"
if [[ "$mode" != host && ! -f "$AOM_IOS/lib/libaom.a" ]]; then
    bash "$bridge_root/aom-ios.sh"
fi
case "$mode" in
  host) pixi run cargo build --locked --release --manifest-path "$manifest" ;;
  device) IPHONEOS_DEPLOYMENT_TARGET=18.0 pixi run cargo build --locked --release --manifest-path "$manifest" --target aarch64-apple-ios ;;
  all)
    bash "$0" host
    bash "$0" device
    mkdir -p "$artifact_root"
    staging_root="$(mktemp -d "$artifact_root/.bridge-build.XXXXXX")"
    trap 'rm -rf "$staging_root"' EXIT
    xcodebuild -create-xcframework \
      -library "$bridge_root/target/release/libiphone_rerun_bridge.a" -headers "$bridge_root/include" \
      -library "$bridge_root/target/aarch64-apple-ios/release/libiphone_rerun_bridge.a" -headers "$bridge_root/include" \
      -output "$staging_root/RerunBridge.xcframework"
    rm -rf "$artifact_root/RerunBridge.xcframework"
    mv "$staging_root/RerunBridge.xcframework" "$artifact_root/RerunBridge.xcframework"
    ;;
  *) echo "Usage: $0 [host|device|all]" >&2; exit 2 ;;
esac
