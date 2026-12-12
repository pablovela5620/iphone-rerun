#!/bin/bash
set -euo pipefail
root="$(cd "$(dirname "$0")" && pwd)/target"
src="$root/aom-3.12.1"
if [[ ! -f "$src/CMakeLists.txt" ]]; then
    git clone --depth 1 --branch v3.12.1 https://aomedia.googlesource.com/aom "$src"
fi
cmake -S "$src" -B "$root/aom-build" \
    -DCMAKE_TOOLCHAIN_FILE="$src/build/cmake/toolchains/arm64-ios.cmake" \
    -DCMAKE_OSX_DEPLOYMENT_TARGET=18.0 -DCMAKE_BUILD_TYPE=Release \
    -DENABLE_DOCS=0 -DENABLE_TESTS=0 -DENABLE_EXAMPLES=0 -DENABLE_TOOLS=0 \
    -DCONFIG_AV1_HIGHBITDEPTH=1 -DCMAKE_INSTALL_PREFIX="$AOM_IOS"
cmake --build "$root/aom-build" --parallel 6 --target install
