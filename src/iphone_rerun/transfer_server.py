"""Durable V4 MCAP segment transfer service."""

import hashlib
import os
import re
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, TypeAlias

import serde
import grpc
from mcap.reader import make_reader
from mcap.exceptions import McapError
from serde.json import from_json

from iphone_rerun.atomic_json import write_json_atomic
from iphone_rerun.v1 import transfer_pb2, transfer_pb2_grpc

SegmentDisposition: TypeAlias = Literal["sealed", "recovery_candidate"]
RecoveryStatus: TypeAlias = Literal["not_applicable", "recovered", "failed", "cli_missing"]
SAFE_COMPONENT: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._-]+$")
MAX_CHUNK_BYTES: Final[int] = 256 * 1024


@serde.serde
@dataclass(frozen=True, slots=True)
class SegmentCheckpoint:
    """Durable identity and byte offset for one staged segment."""

    node_id: str
    """Node that owns the segment."""
    recording_id: str
    """Recording containing the segment."""
    segment_id: str
    """Stable segment identifier."""
    index: int
    """Ordering index from the inventory."""
    total_size: int
    """Expected complete byte length."""
    sha256: str
    """Expected lowercase whole-file SHA-256."""
    durable_offset: int
    """Prefix length synchronized to disk."""
    prefix_sha256: str
    """SHA-256 of the synchronized retained prefix."""
    disposition: SegmentDisposition
    """Normal sealed segment or frozen recovery candidate."""


@serde.serde
@dataclass(frozen=True, slots=True)
class VerifiedSegment:
    """Durable registry entry for one accepted immutable segment."""

    node_id: str
    """Node that supplied the segment."""
    recording_id: str
    """Recording containing the segment."""
    segment_id: str
    """Stable segment identifier."""
    index: int
    """Ordering index supplied in inventory."""
    byte_size: int
    """Original byte length."""
    sha256: str
    """Original whole-file SHA-256."""
    path: str
    """Path relative to the transfer root."""
    disposition: SegmentDisposition
    """Normal accepted segment or preserved recovery candidate."""
    recovery_status: RecoveryStatus = "not_applicable"
    """Outcome of official CLI recovery."""
    recovered_path: str = ""
    """Derived recovered file relative to the transfer root, when available."""
    recovered_sha256: str = ""
    """Hash of the derived recovered file."""
    lossy: bool = False
    """Whether recovery produced fewer bytes than the original candidate."""


@serde.serde
@dataclass(frozen=True, slots=True)
class TransferRegistry:
    """Coordinator-owned durable accepted-segment registry."""

    segments: list[VerifiedSegment] = field(default_factory=list)
    """Verified or preserved immutable segments."""
    recording_owners: dict[str, str] = field(default_factory=dict)
    """First-seen node owner keyed by recording identifier."""


def _safe_component(value: str, label: str) -> str:
    """Validate one path component received over the network."""
    if not value or not value.strip(".") or SAFE_COMPONENT.fullmatch(value) is None:
        raise ValueError(f"invalid {label}")
    return value


def _sha256(path: Path) -> str:
    """Return the lowercase SHA-256 for a file."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while block := source.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _find_verified(
    registry: TransferRegistry,
    node_id: str,
    recording_id: str,
    segment_id: str,
    byte_size: int,
    sha256: str,
    disposition: SegmentDisposition | None = None,
) -> VerifiedSegment | None:
    """Return the registry entry matching one immutable segment tuple."""
    return next(
        (
            entry for entry in registry.segments
            if entry.node_id == node_id
            and entry.recording_id == recording_id
            and entry.segment_id == segment_id
            and entry.byte_size == byte_size
            and entry.sha256 == sha256
            and (disposition is None or entry.disposition == disposition)
        ),
        None,
    )


class TransferServicer(transfer_pb2_grpc.TransferServiceServicer):
    """Resumable segment transfer registered beside the coordinator service."""

    def __init__(
        self,
        root: Path,
        *,
        data_fsync: Callable[[int], None] = os.fsync,
        metadata_fsync: Callable[[int], None] = os.fsync,
        mcap_cli: Path | None = None,
        on_error: Callable[[str, str], None] | None = None,
    ) -> None:
        """Create a transfer store rooted below ``root``.

        Args:
            root: Durable transfer storage root.
            data_fsync: File-data synchronization boundary.
            metadata_fsync: Metadata synchronization boundary.
            mcap_cli: Optional official MCAP recovery executable.
            on_error: Callback surfacing node-scoped transfer errors.
        """
        self.root: Path = root
        self._data_fsync: Callable[[int], None] = data_fsync
        self._metadata_fsync: Callable[[int], None] = metadata_fsync
        self._mcap_cli: Path = mcap_cli or Path(".tools/mcap")
        self._on_error: Callable[[str, str], None] = on_error or (
            lambda _node_id, _message: None
        )

    async def _guard_recording_owner(
        self,
        registry: TransferRegistry,
        node_id: str,
        recording_id: str,
        context: object,
    ) -> TransferRegistry:
        """Persist first ownership or abort a cross-node recording collision."""
        owner: str | None = registry.recording_owners.get(recording_id)
        inferred_owner: bool = False
        if owner is None:
            owner = next(
                (
                    segment.node_id
                    for segment in registry.segments
                    if segment.recording_id == recording_id
                ),
                None,
            )
            inferred_owner = owner is not None
        if owner is None:
            owners: dict[str, str] = dict(registry.recording_owners)
            owners[recording_id] = node_id
            updated: TransferRegistry = TransferRegistry(
                segments=list(registry.segments),
                recording_owners=owners,
            )
            self._save_registry(updated)
            return updated
        if owner == node_id:
            if not inferred_owner:
                return registry
            owners = dict(registry.recording_owners)
            owners[recording_id] = node_id
            updated = TransferRegistry(
                segments=list(registry.segments),
                recording_owners=owners,
            )
            self._save_registry(updated)
            return updated
        message: str = (
            f"recording_id {recording_id!r} is owned by node {owner!r}; "
            f"node {node_id!r} is rejected"
        )
        self._on_error(node_id, message)
        abort = getattr(context, "abort", None)
        if callable(abort):
            await abort(grpc.StatusCode.ALREADY_EXISTS, message)
        raise RuntimeError(message)

    def _checkpoint_path(self, recording_id: str, segment_id: str) -> Path:
        return self.root / "staging" / recording_id / f"{segment_id}.checkpoint.json"

    def _part_path(self, recording_id: str, segment_id: str) -> Path:
        return self.root / "staging" / recording_id / f"{segment_id}.part"

    def _load_checkpoint(self, recording_id: str, segment_id: str) -> SegmentCheckpoint | None:
        path: Path = self._checkpoint_path(recording_id, segment_id)
        try:
            return from_json(SegmentCheckpoint, path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _load_registry(self) -> TransferRegistry:
        try:
            return from_json(TransferRegistry, (self.root / "registry.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, KeyError):
            return TransferRegistry()

    def _save_registry(self, registry: TransferRegistry) -> None:
        write_json_atomic(self.root / "registry.json", registry, self._metadata_fsync)

    def _quarantine(self, recording_id: str, segment_id: str) -> None:
        timestamp: int = time.time_ns()
        for path in (
            self._part_path(recording_id, segment_id),
            self._checkpoint_path(recording_id, segment_id),
        ):
            if path.exists():
                path.replace(path.with_name(f"{path.name}.quarantine-{timestamp}"))

    async def ReportInventory(
        self,
        request: transfer_pb2.TransferInventory,
        context: object,
    ) -> transfer_pb2.TransferPlan:
        """Return durable resume state bound to each inventory tuple."""
        node_id: str = _safe_component(request.node_id, "node_id")
        recording_id: str = _safe_component(request.recording_id, "recording_id")
        registry: TransferRegistry = self._load_registry()
        registry = await self._guard_recording_owner(
            registry,
            node_id,
            recording_id,
            context,
        )
        plans: list[transfer_pb2.SegmentPlan] = []
        for descriptor in request.segments:
            segment_id: str = _safe_component(descriptor.segment_id, "segment_id")
            if descriptor.recording_id and descriptor.recording_id != recording_id:
                raise ValueError("segment recording_id does not match inventory")
            expected_disposition: SegmentDisposition = (
                "recovery_candidate"
                if descriptor.state == transfer_pb2.SEGMENT_STATE_RECOVERY_CANDIDATE
                else "sealed"
            )
            existing: VerifiedSegment | None = next(
                (
                    entry for entry in registry.segments
                    if entry.recording_id == recording_id and entry.segment_id == segment_id
                ),
                None,
            )
            if existing is not None and (
                existing.byte_size != descriptor.byte_size or existing.sha256 != descriptor.sha256
            ):
                continue
            verified: VerifiedSegment | None = _find_verified(
                registry, request.node_id, recording_id, segment_id,
                descriptor.byte_size, descriptor.sha256, expected_disposition,
            )
            if verified is not None:
                plans.append(transfer_pb2.SegmentPlan(segment_id=segment_id, verified=True, next_offset=descriptor.byte_size))
                continue
            checkpoint: SegmentCheckpoint | None = self._load_checkpoint(recording_id, segment_id)
            part: Path = self._part_path(recording_id, segment_id)
            identity_matches: bool = (
                checkpoint is not None
                and checkpoint.node_id == request.node_id
                and checkpoint.total_size == descriptor.byte_size
                and checkpoint.sha256 == descriptor.sha256
                and checkpoint.disposition == expected_disposition
            )
            if (
                identity_matches
                and checkpoint is not None
                and part.is_file()
                and part.stat().st_size > checkpoint.durable_offset
            ):
                # UploadSegment appends data before persisting the advanced
                # checkpoint, so a crash routinely leaves the part longer than
                # the checkpoint. The checkpointed prefix is still durable:
                # cut back to it instead of discarding the whole prefix.
                with part.open("rb+") as staged:
                    staged.truncate(checkpoint.durable_offset)
                    staged.flush()
                    self._data_fsync(staged.fileno())
            matches: bool = (
                identity_matches
                and checkpoint is not None
                and part.is_file()
                and part.stat().st_size == checkpoint.durable_offset
                and _sha256(part) == checkpoint.prefix_sha256
            )
            if checkpoint is not None or part.exists():
                if not matches:
                    self._quarantine(recording_id, segment_id)
                    checkpoint = None
            if checkpoint is None:
                checkpoint = SegmentCheckpoint(
                    node_id=request.node_id,
                    recording_id=recording_id,
                    segment_id=segment_id,
                    index=descriptor.index,
                    total_size=descriptor.byte_size,
                    sha256=descriptor.sha256,
                    durable_offset=0,
                    prefix_sha256=hashlib.sha256(b"").hexdigest(),
                    disposition=expected_disposition,
                )
                write_json_atomic(self._checkpoint_path(recording_id, segment_id), checkpoint, self._metadata_fsync)
            elif checkpoint.durable_offset == checkpoint.total_size:
                accepted: VerifiedSegment = self._complete(part, checkpoint)
                remaining: list[VerifiedSegment] = [
                    entry for entry in registry.segments
                    if not (entry.recording_id == recording_id and entry.segment_id == segment_id)
                ]
                registry = TransferRegistry(
                    segments=[*remaining, accepted],
                    recording_owners=dict(registry.recording_owners),
                )
                self._save_registry(registry)
                self._checkpoint_path(recording_id, segment_id).unlink(missing_ok=True)
                plans.append(transfer_pb2.SegmentPlan(
                    segment_id=segment_id,
                    verified=True,
                    next_offset=checkpoint.total_size,
                ))
                continue
            plans.append(transfer_pb2.SegmentPlan(segment_id=segment_id, next_offset=checkpoint.durable_offset))
        return transfer_pb2.TransferPlan(recording_id=recording_id, segments=plans)

    async def UploadSegment(
        self,
        request_iterator: AsyncIterator[transfer_pb2.SegmentChunk],
        context: object,
    ) -> AsyncIterator[transfer_pb2.SegmentAck]:
        """Append ordered chunks and acknowledge only synchronized state."""
        # Incremental prefix hash: one seed read per RPC, one 256 KiB update
        # per chunk. Re-hashing the whole part per chunk is quadratic and
        # widens the crash window between data fsync and checkpoint write.
        prefix_digest: hashlib._Hash | None = None
        hashed_offset: int = 0
        # One segment per RPC and only this RPC can verify it, so the
        # registry cannot change what already_verified returns mid-stream.
        rpc_registry: TransferRegistry | None = None
        async for chunk in request_iterator:
            segment_id: str = chunk.segment_id
            try:
                recording_id: str = _safe_component(chunk.recording_id, "recording_id")
                _safe_component(segment_id, "segment_id")
                if rpc_registry is None:
                    rpc_registry = self._load_registry()
                    rpc_registry = await self._guard_recording_owner(
                        rpc_registry,
                        _safe_component(chunk.node_id, "node_id"),
                        recording_id,
                        context,
                    )
                already_verified: VerifiedSegment | None = _find_verified(
                    rpc_registry, chunk.node_id, recording_id, segment_id,
                    chunk.total_size, chunk.sha256,
                )
                if already_verified is not None:
                    yield transfer_pb2.SegmentAck(
                        segment_id=segment_id,
                        durable_offset=chunk.total_size,
                        verified=True,
                    )
                    continue
                if not chunk.data or len(chunk.data) > MAX_CHUNK_BYTES:
                    raise ValueError("chunk data must contain at most 256 KiB")
                checkpoint: SegmentCheckpoint | None = self._load_checkpoint(recording_id, segment_id)
                if checkpoint is None:
                    raise ValueError("segment was not reported in inventory")
                if (
                    checkpoint.node_id != chunk.node_id
                    or checkpoint.total_size != chunk.total_size
                    or checkpoint.sha256 != chunk.sha256
                ):
                    raise ValueError("segment identity mismatch")
                if chunk.offset != checkpoint.durable_offset:
                    raise ValueError(f"expected offset {checkpoint.durable_offset}")
                if chunk.offset + len(chunk.data) > chunk.total_size:
                    raise ValueError("chunk exceeds total size")
                part: Path = self._part_path(recording_id, segment_id)
                part.parent.mkdir(parents=True, exist_ok=True)
                if prefix_digest is None or hashed_offset != chunk.offset:
                    prefix_digest = hashlib.sha256()
                    hashed_offset = 0
                    if part.is_file():
                        with part.open("rb") as staged:
                            while block := staged.read(1024 * 1024):
                                prefix_digest.update(block)
                                hashed_offset += len(block)
                with part.open("ab") as output:
                    if output.tell() != chunk.offset or hashed_offset != chunk.offset:
                        raise ValueError("staged prefix length mismatch")
                    output.write(chunk.data)
                    output.flush()
                    self._data_fsync(output.fileno())
                prefix_digest.update(chunk.data)
                hashed_offset = chunk.offset + len(chunk.data)
                advanced: SegmentCheckpoint = SegmentCheckpoint(
                    node_id=checkpoint.node_id,
                    recording_id=checkpoint.recording_id,
                    segment_id=checkpoint.segment_id,
                    index=checkpoint.index,
                    total_size=checkpoint.total_size,
                    sha256=checkpoint.sha256,
                    durable_offset=chunk.offset + len(chunk.data),
                    prefix_sha256=prefix_digest.hexdigest(),
                    disposition=checkpoint.disposition,
                )
                write_json_atomic(self._checkpoint_path(recording_id, segment_id), advanced, self._metadata_fsync)
                if advanced.durable_offset < advanced.total_size:
                    yield transfer_pb2.SegmentAck(segment_id=segment_id, durable_offset=advanced.durable_offset)
                    continue
                accepted: VerifiedSegment = self._complete(part, advanced)
                registry: TransferRegistry = self._load_registry()
                remaining: list[VerifiedSegment] = [
                    entry for entry in registry.segments
                    if not (entry.recording_id == recording_id and entry.segment_id == segment_id)
                ]
                self._save_registry(TransferRegistry(
                    segments=[*remaining, accepted],
                    recording_owners=dict(registry.recording_owners),
                ))
                self._checkpoint_path(recording_id, segment_id).unlink(missing_ok=True)
                yield transfer_pb2.SegmentAck(
                    segment_id=segment_id,
                    durable_offset=advanced.total_size,
                    verified=True,
                )
            except (OSError, ValueError) as error:
                try:
                    safe_recording_id: str = _safe_component(chunk.recording_id, "recording_id")
                    safe_segment_id: str = _safe_component(segment_id, "segment_id")
                except ValueError:
                    pass
                else:
                    self._quarantine(safe_recording_id, safe_segment_id)
                yield transfer_pb2.SegmentAck(segment_id=segment_id, error=str(error))
                return

    def _complete(self, part: Path, checkpoint: SegmentCheckpoint) -> VerifiedSegment:
        """Verify and atomically promote a completed staged segment."""
        existing: VerifiedSegment | None = next(
            (
                entry for entry in self._load_registry().segments
                if entry.recording_id == checkpoint.recording_id
                and entry.segment_id == checkpoint.segment_id
            ),
            None,
        )
        if existing is not None and existing.sha256 != checkpoint.sha256:
            raise ValueError("immutable verified segment SHA-256 differs")
        if part.stat().st_size != checkpoint.total_size:
            raise ValueError("completed segment length mismatch")
        if _sha256(part) != checkpoint.sha256:
            raise ValueError("completed segment SHA-256 mismatch")
        if checkpoint.disposition == "sealed":
            try:
                with part.open("rb") as source:
                    list(make_reader(source).iter_messages())
            except (OSError, ValueError, EOFError, McapError) as error:
                raise ValueError(f"MCAP structural verification failed: {error}") from error
            destination: Path = self.root / "accepted" / checkpoint.recording_id / f"{checkpoint.segment_id}.mcap"
            destination.parent.mkdir(parents=True, exist_ok=True)
            part.replace(destination)
            self._fsync_directory(destination.parent)
            return VerifiedSegment(
                node_id=checkpoint.node_id, recording_id=checkpoint.recording_id,
                segment_id=checkpoint.segment_id, index=checkpoint.index,
                byte_size=checkpoint.total_size, sha256=checkpoint.sha256,
                path=str(destination.relative_to(self.root)), disposition="sealed",
            )
        original: Path = self.root / "recovery" / checkpoint.recording_id / f"{checkpoint.segment_id}.mcap"
        original.parent.mkdir(parents=True, exist_ok=True)
        part.replace(original)
        self._fsync_directory(original.parent)
        return self._recover(original, checkpoint)

    def _fsync_directory(self, directory: Path) -> None:
        """Synchronize a directory after promoting a staged file into it."""
        descriptor: int = os.open(directory, os.O_RDONLY)
        try:
            self._metadata_fsync(descriptor)
        finally:
            os.close(descriptor)

    def _recover(self, original: Path, checkpoint: SegmentCheckpoint) -> VerifiedSegment:
        """Preserve a candidate and derive an official-CLI recovered MCAP."""
        base: VerifiedSegment = VerifiedSegment(
            node_id=checkpoint.node_id, recording_id=checkpoint.recording_id,
            segment_id=checkpoint.segment_id, index=checkpoint.index,
            byte_size=checkpoint.total_size, sha256=checkpoint.sha256,
            path=str(original.relative_to(self.root)), disposition="recovery_candidate",
            recovery_status="cli_missing",
        )
        if not self._mcap_cli.is_file():
            return base
        recovered: Path = original.with_name(f"{checkpoint.segment_id}.recovered.mcap")
        result: subprocess.CompletedProcess[str] = subprocess.run(
            [str(self._mcap_cli), "recover", str(original), "--output", str(recovered)],
            check=False, capture_output=True, text=True,
        )
        if result.returncode != 0 or not recovered.is_file():
            return VerifiedSegment(
                node_id=base.node_id, recording_id=base.recording_id,
                segment_id=base.segment_id, index=base.index,
                byte_size=base.byte_size, sha256=base.sha256, path=base.path,
                disposition=base.disposition, recovery_status="failed",
            )
        original_structurally_valid: bool = True
        try:
            with original.open("rb") as source:
                list(make_reader(source).iter_messages())
        except (OSError, ValueError, EOFError, McapError):
            original_structurally_valid = False
        return VerifiedSegment(
            node_id=base.node_id, recording_id=base.recording_id,
            segment_id=base.segment_id, index=base.index,
            byte_size=base.byte_size, sha256=base.sha256, path=base.path,
            disposition=base.disposition, recovery_status="recovered",
            recovered_path=str(recovered.relative_to(self.root)),
            recovered_sha256=_sha256(recovered),
            lossy=not original_structurally_valid,
        )
