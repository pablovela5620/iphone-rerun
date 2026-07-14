"""Regenerate Protobuf/gRPC bindings from the authoritative proto tree.

Python bindings are generated with ``grpc_tools.protoc`` (pinned through
pixi) into ``src/iphone_rerun/v1``. Swift bindings are generated with the
SwiftPM-pinned ``protoc-gen-swift`` and ``protoc-gen-grpc-swift-2`` plugins
into ``ios/StreamCore/Sources/SensorProto/Generated`` (macOS only, since the
Swift toolchain is required to build the plugins).

``--check`` regenerates everything and fails if the committed files differ,
keeping generated bindings reproducible in CI.
"""

import argparse
import subprocess
import sys
from pathlib import Path

REPO_ROOT: Path = Path(__file__).resolve().parent.parent
PROTO_ROOT: Path = REPO_ROOT / "proto"
PYTHON_OUT: Path = REPO_ROOT / "src"
SWIFT_PACKAGE: Path = REPO_ROOT / "ios" / "StreamCore"
SWIFT_OUT: Path = SWIFT_PACKAGE / "Sources" / "SensorProto" / "Generated"

GENERATED_PATHS: tuple[str, ...] = (
    "src/iphone_rerun/v1",
    "ios/StreamCore/Sources/SensorProto/Generated",
    "ios/StreamCore/Sources/SensorProto/Resources",
)


def proto_files() -> list[str]:
    """Return every .proto path relative to the proto root.

    Returns:
        Sorted relative proto paths.
    """
    return sorted(
        str(path.relative_to(PROTO_ROOT)) for path in PROTO_ROOT.rglob("*.proto")
    )


def generate_python() -> None:
    """Generate Python message and gRPC bindings.

    Raises:
        SystemExit: If protoc fails.
    """
    args: list[str] = [
        sys.executable,
        "-m",
        "grpc_tools.protoc",
        f"--proto_path={PROTO_ROOT}",
        f"--python_out={PYTHON_OUT}",
        f"--pyi_out={PYTHON_OUT}",
        f"--grpc_python_out={PYTHON_OUT}",
        # FileDescriptorSet with imports: embedded as the MCAP schema record
        # so any MCAP reader can reflect our messages (V4).
        f"--descriptor_set_out={PYTHON_OUT / 'iphone_rerun' / 'v1' / 'descriptor_set.binpb'}",
        "--include_imports",
        *proto_files(),
    ]
    subprocess.run(args, check=True, cwd=REPO_ROOT)
    package_marker: Path = PYTHON_OUT / "iphone_rerun" / "v1" / "__init__.py"
    package_marker.write_text(
        '"""Generated protocol bindings (pixi run codegen); do not edit."""\n'
    )
    descriptor_copy: Path = (
        SWIFT_PACKAGE / "Sources" / "SensorProto" / "Resources" / "descriptor_set.binpb"
    )
    descriptor_copy.parent.mkdir(parents=True, exist_ok=True)
    descriptor_copy.write_bytes(
        (PYTHON_OUT / "iphone_rerun" / "v1" / "descriptor_set.binpb").read_bytes()
    )


def build_swift_plugin(product: str) -> Path:
    """Build one SwiftPM codegen plugin executable.

    Args:
        product: SwiftPM product name to build.

    Returns:
        Path to the built executable.

    Raises:
        SystemExit: If the build fails.
    """
    subprocess.run(
        ["swift", "build", "-c", "release", "--product", product],
        check=True,
        cwd=SWIFT_PACKAGE,
    )
    binary_path: subprocess.CompletedProcess[str] = subprocess.run(
        ["swift", "build", "-c", "release", "--show-bin-path"],
        check=True,
        cwd=SWIFT_PACKAGE,
        capture_output=True,
        text=True,
    )
    return Path(binary_path.stdout.strip()) / product


def generate_swift() -> None:
    """Generate Swift message and gRPC bindings (macOS only).

    Raises:
        SystemExit: If plugin builds or protoc fail.
    """
    protoc_gen_swift: Path = build_swift_plugin("protoc-gen-swift")
    protoc_gen_grpc: Path = build_swift_plugin("protoc-gen-grpc-swift-2")
    SWIFT_OUT.mkdir(parents=True, exist_ok=True)
    for existing in SWIFT_OUT.glob("*.swift"):
        existing.unlink()
    args: list[str] = [
        sys.executable,
        "-m",
        "grpc_tools.protoc",
        f"--proto_path={PROTO_ROOT}",
        f"--plugin=protoc-gen-swift={protoc_gen_swift}",
        f"--plugin=protoc-gen-grpc-swift-2={protoc_gen_grpc}",
        f"--swift_out={SWIFT_OUT}",
        "--swift_opt=Visibility=Public",
        "--swift_opt=FileNaming=PathToUnderscores",
        f"--grpc-swift-2_out={SWIFT_OUT}",
        "--grpc-swift-2_opt=Visibility=Public",
        "--grpc-swift-2_opt=FileNaming=PathToUnderscores",
        *proto_files(),
    ]
    subprocess.run(args, check=True, cwd=REPO_ROOT)


def check_clean() -> None:
    """Fail when regeneration changed any committed generated file.

    Raises:
        SystemExit: If generated bindings differ from the committed ones.
    """
    diff: subprocess.CompletedProcess[str] = subprocess.run(
        ["git", "diff", "--exit-code", "--stat", "--", *GENERATED_PATHS],
        cwd=REPO_ROOT,
    )
    if diff.returncode != 0:
        print("codegen: committed bindings are stale; run `pixi run codegen`", file=sys.stderr)
        raise SystemExit(1)
    untracked: subprocess.CompletedProcess[str] = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "--", *GENERATED_PATHS],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    if untracked.stdout.strip():
        print(
            f"codegen: untracked generated files:\n{untracked.stdout}", file=sys.stderr
        )
        raise SystemExit(1)


def main() -> None:
    """Run code generation, optionally verifying reproducibility."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail if regeneration changes committed files",
    )
    parser.add_argument(
        "--skip-swift",
        action="store_true",
        help="generate only Python bindings (Swift needs a macOS toolchain)",
    )
    arguments = parser.parse_args()
    generate_python()
    if not arguments.skip_swift and sys.platform == "darwin":
        generate_swift()
    if arguments.check:
        check_clean()


if __name__ == "__main__":
    main()
