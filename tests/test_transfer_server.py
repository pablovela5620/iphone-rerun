"""Behavioral tests for durable V4 segment transfer."""

import hashlib
import os
import stat
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import grpc
import pytest
from mcap_protobuf.writer import Writer

from iphone_rerun.node_health import NodeHealth
from iphone_rerun.server import CoordinatorServer
from iphone_rerun.transfer_server import (
    SegmentCheckpoint,
    TransferRegistry,
    TransferServicer,
    VerifiedSegment,
)
from iphone_rerun.v1 import common_pb2, transfer_pb2, transfer_pb2_grpc, video_pb2


def _segment(path: Path) -> bytes:
    """Write and return one structurally valid protobuf MCAP segment."""
    with path.open("wb") as output:
        writer: Writer = Writer(output, compression=None)
        writer.write_message(
            "/video",
            video_pb2.VideoSample(
                identity=common_pb2.SampleIdentity(
                    node_id="phone", stream_id="video.ultrawide", session_id="session",
                    stream_epoch=1, sequence=1, capture_id=1,
                    source_timestamp_ns=1, clock_domain_id="clock",
                ),
                keyframe=True, payload=b"frame",
            ),
            log_time=1,
            publish_time=1,
            sequence=1,
        )
        writer.finish()
    return path.read_bytes()


@pytest.mark.anyio
async def test_upload_resumes_from_durable_offset_after_server_restart(tmp_path: Path) -> None:
    """Inventory reports only bytes durably acknowledged before interruption."""
    payload: bytes = _segment(tmp_path / "source.mcap")
    digest: str = hashlib.sha256(payload).hexdigest()
    root: Path = tmp_path / "transfer"
    inventory: transfer_pb2.TransferInventory = transfer_pb2.TransferInventory(
        node_id="phone", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-000001", index=1,
            byte_size=len(payload), sha256=digest,
            state=transfer_pb2.SEGMENT_STATE_SEALED,
        )],
    )

    async def run_server(first: bool) -> transfer_pb2.TransferPlan:
        server: CoordinatorServer = CoordinatorServer(
            host="127.0.0.1", port=0, transfer_root=root,
        )
        await server.start()
        channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"127.0.0.1:{server.port}")
        stub: transfer_pb2_grpc.TransferServiceStub = transfer_pb2_grpc.TransferServiceStub(channel)
        try:
            plan: transfer_pb2.TransferPlan = await stub.ReportInventory(inventory)
            if first:
                async def chunks() -> AsyncIterator[transfer_pb2.SegmentChunk]:
                    yield transfer_pb2.SegmentChunk(
                        node_id="phone", recording_id="recording",
                        segment_id="segment-000001", total_size=len(payload), sha256=digest,
                        offset=0, data=payload[:64],
                    )
                acknowledgements = [ack async for ack in stub.UploadSegment(chunks())]
                assert acknowledgements[-1].durable_offset == 64
            return plan
        finally:
            await channel.close()
            await server.stop()

    await run_server(first=True)
    resumed: transfer_pb2.TransferPlan = await run_server(first=False)
    assert resumed.segments[0].next_offset == 64


@pytest.mark.anyio
async def test_inventory_completes_checkpoint_already_at_eof(tmp_path: Path) -> None:
    """A crash after checkpointing the last byte completes during inventory."""
    payload: bytes = _segment(tmp_path / "source.mcap")
    digest: str = hashlib.sha256(payload).hexdigest()
    root: Path = tmp_path / "store"
    service: TransferServicer = TransferServicer(root)
    inventory = transfer_pb2.TransferInventory(
        node_id="phone", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-1", index=1,
            byte_size=len(payload), sha256=digest,
            state=transfer_pb2.SEGMENT_STATE_SEALED,
        )],
    )
    await service.ReportInventory(inventory, object())

    async def upload() -> AsyncIterator[transfer_pb2.SegmentChunk]:
        yield transfer_pb2.SegmentChunk(
            node_id="phone", recording_id="recording", segment_id="segment-1",
            total_size=len(payload), sha256=digest, offset=0, data=payload,
        )

    original_complete = service._complete
    service._complete = lambda _part, _checkpoint: (_ for _ in ()).throw(RuntimeError("crash"))  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="crash"):
        [ack async for ack in service.UploadSegment(upload(), object())]
    service._complete = original_complete  # type: ignore[method-assign]

    plan = await service.ReportInventory(inventory, object())

    assert plan.segments[0].verified
    assert (root / "accepted" / "recording" / "segment-1.mcap").is_file()
    assert not (root / "staging" / "recording" / "segment-1.checkpoint.json").exists()


@pytest.mark.anyio
async def test_hash_failure_resets_staging_and_allows_retry(tmp_path: Path) -> None:
    """A corrupt completed upload returns an error and a fresh zero offset."""
    payload: bytes = _segment(tmp_path / "source.mcap")
    digest: str = hashlib.sha256(payload).hexdigest()
    service: TransferServicer = TransferServicer(tmp_path / "store")
    inventory = transfer_pb2.TransferInventory(
        node_id="phone", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-1", index=1,
            byte_size=len(payload), sha256=digest, state=transfer_pb2.SEGMENT_STATE_SEALED,
        )],
    )
    await service.ReportInventory(inventory, object())

    async def corrupt() -> AsyncIterator[transfer_pb2.SegmentChunk]:
        changed: bytes = bytes([payload[0] ^ 0xFF]) + payload[1:]
        yield transfer_pb2.SegmentChunk(
            node_id="phone", recording_id="recording", segment_id="segment-1",
            total_size=len(payload), sha256=digest, offset=0, data=changed,
        )

    acknowledgements = [ack async for ack in service.UploadSegment(corrupt(), object())]
    assert "SHA-256" in acknowledgements[-1].error
    retried = await service.ReportInventory(inventory, object())
    assert retried.segments[0].next_offset == 0


@pytest.mark.anyio
async def test_inventory_identity_change_quarantines_retained_prefix(tmp_path: Path) -> None:
    """A tuple change preserves stale bytes under a quarantine name."""
    service: TransferServicer = TransferServicer(tmp_path / "store")
    first = transfer_pb2.TransferInventory(
        node_id="phone", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-1", index=1,
            byte_size=100, sha256="a" * 64, state=transfer_pb2.SEGMENT_STATE_SEALED,
        )],
    )
    await service.ReportInventory(first, object())

    async def prefix() -> AsyncIterator[transfer_pb2.SegmentChunk]:
        yield transfer_pb2.SegmentChunk(
            node_id="phone", recording_id="recording", segment_id="segment-1",
            total_size=100, sha256="a" * 64, offset=0, data=b"prefix",
        )

    [ack async for ack in service.UploadSegment(prefix(), object())]
    changed = transfer_pb2.TransferInventory()
    changed.CopyFrom(first)
    changed.segments[0].sha256 = "b" * 64
    plan = await service.ReportInventory(changed, object())
    assert plan.segments[0].next_offset == 0
    assert list((tmp_path / "store" / "staging" / "recording").glob("*.quarantine-*"))


@pytest.mark.anyio
async def test_part_ahead_of_checkpoint_truncates_to_durable_prefix(tmp_path: Path) -> None:
    """A crash between data fsync and checkpoint write resumes, not restarts.

    The server appends chunk bytes before persisting the advanced checkpoint,
    so a coordinator crash routinely leaves the part one chunk longer than the
    checkpoint. The durable prefix is still intact: inventory must truncate to
    it and resume from there instead of quarantining the whole prefix.
    """
    payload: bytes = _segment(tmp_path / "source.mcap")
    digest: str = hashlib.sha256(payload).hexdigest()
    service: TransferServicer = TransferServicer(tmp_path / "store")
    inventory = transfer_pb2.TransferInventory(
        node_id="phone", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-1", index=1,
            byte_size=len(payload), sha256=digest, state=transfer_pb2.SEGMENT_STATE_SEALED,
        )],
    )
    await service.ReportInventory(inventory, object())

    async def prefix() -> AsyncIterator[transfer_pb2.SegmentChunk]:
        yield transfer_pb2.SegmentChunk(
            node_id="phone", recording_id="recording", segment_id="segment-1",
            total_size=len(payload), sha256=digest, offset=0, data=payload[:64],
        )

    [ack async for ack in service.UploadSegment(prefix(), object())]
    part: Path = tmp_path / "store" / "staging" / "recording" / "segment-1.part"
    with part.open("ab") as output:
        output.write(payload[64:96])

    plan = await service.ReportInventory(inventory, object())
    assert plan.segments[0].next_offset == 64
    assert part.stat().st_size == 64
    assert not list((tmp_path / "store" / "staging" / "recording").glob("*.quarantine-*"))


@pytest.mark.anyio
async def test_verified_reupload_is_idempotent(tmp_path: Path) -> None:
    """An exact verified tuple is skipped by inventory and accidental upload."""
    payload: bytes = _segment(tmp_path / "source.mcap")
    digest: str = hashlib.sha256(payload).hexdigest()
    service: TransferServicer = TransferServicer(tmp_path / "store")
    inventory = transfer_pb2.TransferInventory(
        node_id="phone", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-1", index=1,
            byte_size=len(payload), sha256=digest, state=transfer_pb2.SEGMENT_STATE_SEALED,
        )],
    )
    await service.ReportInventory(inventory, object())

    async def upload() -> AsyncIterator[transfer_pb2.SegmentChunk]:
        yield transfer_pb2.SegmentChunk(
            node_id="phone", recording_id="recording", segment_id="segment-1",
            total_size=len(payload), sha256=digest, offset=0, data=payload,
        )

    first = [ack async for ack in service.UploadSegment(upload(), object())]
    assert first[-1].verified
    plan = await service.ReportInventory(inventory, object())
    assert plan.segments[0].verified
    repeated = [ack async for ack in service.UploadSegment(upload(), object())]
    assert repeated[-1].verified


@pytest.mark.anyio
async def test_verified_segment_cannot_be_overwritten_by_changed_tuple(tmp_path: Path) -> None:
    """Inventory omits and completion refuses a changed immutable segment."""
    root: Path = tmp_path / "store"
    service: TransferServicer = TransferServicer(root)
    accepted: Path = root / "accepted" / "recording" / "segment-1.mcap"
    accepted.parent.mkdir(parents=True)
    accepted.write_bytes(b"authoritative")
    original: VerifiedSegment = VerifiedSegment(
        node_id="phone", recording_id="recording", segment_id="segment-1", index=1,
        byte_size=len(b"authoritative"), sha256=hashlib.sha256(b"authoritative").hexdigest(),
        path="accepted/recording/segment-1.mcap", disposition="sealed",
    )
    service._save_registry(TransferRegistry(segments=[original]))
    changed_payload: bytes = _segment(tmp_path / "changed.mcap")
    changed_digest: str = hashlib.sha256(changed_payload).hexdigest()
    inventory = transfer_pb2.TransferInventory(
        node_id="phone", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-1", index=1,
            byte_size=len(changed_payload), sha256=changed_digest,
            state=transfer_pb2.SEGMENT_STATE_SEALED,
        )],
    )

    plan = await service.ReportInventory(inventory, object())

    assert list(plan.segments) == []
    assert not (root / "staging" / "recording" / "segment-1.checkpoint.json").exists()
    part: Path = root / "staging" / "recording" / "segment-1.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(changed_payload)
    checkpoint = SegmentCheckpoint(
        node_id="phone", recording_id="recording", segment_id="segment-1", index=1,
        total_size=len(changed_payload), sha256=changed_digest,
        durable_offset=len(changed_payload), prefix_sha256=changed_digest, disposition="sealed",
    )
    with pytest.raises(ValueError, match="immutable"):
        service._complete(part, checkpoint)
    assert accepted.read_bytes() == b"authoritative"


@pytest.mark.anyio
async def test_verified_lookup_requires_matching_node(tmp_path: Path) -> None:
    """A second node is rejected from another node's recording id."""
    payload: bytes = _segment(tmp_path / "source.mcap")
    digest: str = hashlib.sha256(payload).hexdigest()
    service: TransferServicer = TransferServicer(tmp_path / "store")
    entry = VerifiedSegment(
        node_id="phone-a", recording_id="recording", segment_id="segment-1", index=1,
        byte_size=len(payload), sha256=digest,
        path="accepted/recording/segment-1.mcap", disposition="sealed",
    )
    service._save_registry(TransferRegistry(segments=[entry]))
    inventory = transfer_pb2.TransferInventory(
        node_id="phone-b", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-1", index=1,
            byte_size=len(payload), sha256=digest, state=transfer_pb2.SEGMENT_STATE_SEALED,
        )],
    )

    with pytest.raises(RuntimeError, match="owned by node 'phone-a'"):
        await service.ReportInventory(inventory, object())


@pytest.mark.anyio
async def test_first_inventory_owns_recording_and_collision_surfaces_error(
    tmp_path: Path,
) -> None:
    """Ownership is durable from inventory time and collisions call on_error."""
    errors: list[tuple[str, str]] = []
    service: TransferServicer = TransferServicer(
        tmp_path / "store",
        on_error=lambda node_id, message: errors.append((node_id, message)),
    )
    first = transfer_pb2.TransferInventory(node_id="phone-a", recording_id="shared")
    second = transfer_pb2.TransferInventory(node_id="phone-b", recording_id="shared")

    await service.ReportInventory(first, object())
    with pytest.raises(RuntimeError, match="owned by node 'phone-a'"):
        await service.ReportInventory(second, object())

    assert service._load_registry().recording_owners == {"shared": "phone-a"}
    assert errors and errors[0][0] == "phone-b"


@pytest.mark.anyio
async def test_cross_node_recording_collision_is_a_loud_grpc_error(
    tmp_path: Path,
) -> None:
    """The network boundary returns ALREADY_EXISTS for owner collisions."""
    service: TransferServicer = TransferServicer(tmp_path / "store")
    server: grpc.aio.Server = grpc.aio.server()
    transfer_pb2_grpc.add_TransferServiceServicer_to_server(service, server)
    port: int = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    stub: transfer_pb2_grpc.TransferServiceStub = transfer_pb2_grpc.TransferServiceStub(
        channel
    )
    try:
        await stub.ReportInventory(
            transfer_pb2.TransferInventory(node_id="phone-a", recording_id="shared")
        )
        with pytest.raises(grpc.aio.AioRpcError) as raised:
            await stub.ReportInventory(
                transfer_pb2.TransferInventory(
                    node_id="phone-b",
                    recording_id="shared",
                )
            )
        assert raised.value.code() == grpc.StatusCode.ALREADY_EXISTS
        assert "phone-a" in raised.value.details()
    finally:
        await channel.close()
        await server.stop(grace=0.0)


@pytest.mark.anyio
async def test_cross_node_collision_reaches_node_health_last_error(
    tmp_path: Path,
) -> None:
    """The coordinator status surface retains the rejected node's error."""
    coordinator: CoordinatorServer = CoordinatorServer(
        transfer_root=tmp_path / "store"
    )
    coordinator._health_by_node["phone-b"] = NodeHealth(
        session_id=coordinator.session_id,
        node_id="phone-b",
    )
    await coordinator.transfer.ReportInventory(
        transfer_pb2.TransferInventory(node_id="phone-a", recording_id="shared"),
        object(),
    )

    with pytest.raises(RuntimeError, match="owned by node 'phone-a'"):
        await coordinator.transfer.ReportInventory(
            transfer_pb2.TransferInventory(
                node_id="phone-b",
                recording_id="shared",
            ),
            object(),
        )

    assert "phone-a" in coordinator.health.nodes["phone-b"].last_error


@pytest.mark.anyio
async def test_path_components_and_error_quarantine_cannot_escape_root(tmp_path: Path) -> None:
    """Pure-dot and absolute identifiers never reach quarantine path joins."""
    service: TransferServicer = TransferServicer(tmp_path / "store")
    for component in (".", "..", "..."):
        inventory = transfer_pb2.TransferInventory(
            node_id="phone", recording_id=component,
            segments=[transfer_pb2.SegmentDescriptor(segment_id="segment-1")],
        )
        with pytest.raises(ValueError, match="recording_id"):
            await service.ReportInventory(inventory, object())

    victim: Path = tmp_path / "victim.part"
    victim.write_bytes(b"keep")

    async def invalid() -> AsyncIterator[transfer_pb2.SegmentChunk]:
        yield transfer_pb2.SegmentChunk(
            node_id="phone", recording_id="recording", segment_id=str(victim.with_suffix("")),
            total_size=1, sha256="a" * 64, offset=0, data=b"x",
        )

    acknowledgements = [ack async for ack in service.UploadSegment(invalid(), object())]
    assert acknowledgements[-1].error == "invalid segment_id"
    assert victim.read_bytes() == b"keep"


def test_completed_rename_fsyncs_destination_directory(tmp_path: Path) -> None:
    """Promotion synchronizes the directory containing the accepted rename."""
    synchronized_directories: list[int] = []

    def metadata_fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synchronized_directories.append(fd)

    payload: bytes = _segment(tmp_path / "source.mcap")
    digest: str = hashlib.sha256(payload).hexdigest()
    service: TransferServicer = TransferServicer(
        tmp_path / "store", metadata_fsync=metadata_fsync,
    )
    part: Path = tmp_path / "store" / "staging" / "recording" / "segment-1.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(payload)
    checkpoint = SegmentCheckpoint(
        node_id="phone", recording_id="recording", segment_id="segment-1", index=1,
        total_size=len(payload), sha256=digest, durable_offset=len(payload),
        prefix_sha256=digest, disposition="sealed",
    )

    service._complete(part, checkpoint)

    assert synchronized_directories


@pytest.mark.anyio
async def test_data_is_fsynced_before_checkpoint_and_ack(tmp_path: Path) -> None:
    """The observable synchronization order is data then checkpoint metadata."""
    calls: list[str] = []
    service: TransferServicer = TransferServicer(
        tmp_path / "store",
        data_fsync=lambda _fd: calls.append("data"),
        metadata_fsync=lambda _fd: calls.append("checkpoint"),
    )
    inventory = transfer_pb2.TransferInventory(
        node_id="phone", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-1", index=1,
            byte_size=10, sha256="a" * 64, state=transfer_pb2.SEGMENT_STATE_SEALED,
        )],
    )
    await service.ReportInventory(inventory, object())
    calls.clear()

    async def prefix() -> AsyncIterator[transfer_pb2.SegmentChunk]:
        yield transfer_pb2.SegmentChunk(
            node_id="phone", recording_id="recording", segment_id="segment-1",
            total_size=10, sha256="a" * 64, offset=0, data=b"12345",
        )

    acknowledgements = [ack async for ack in service.UploadSegment(prefix(), object())]
    assert acknowledgements[-1].durable_offset == 5
    assert calls[0] == "data"
    assert calls[1:] == ["checkpoint", "checkpoint"]


@pytest.mark.anyio
async def test_recovery_candidate_preserves_original_and_derives_recovered_file(tmp_path: Path) -> None:
    """The official CLI recovers a truncated candidate without replacing it."""
    cli: Path = Path(".tools/mcap")
    if not cli.is_file():
        pytest.skip("official mcap CLI is unavailable")
    complete: bytes = _segment(tmp_path / "complete.mcap")
    truncated: bytes = complete[:-64]
    digest: str = hashlib.sha256(truncated).hexdigest()
    service: TransferServicer = TransferServicer(tmp_path / "store", mcap_cli=cli)
    inventory = transfer_pb2.TransferInventory(
        node_id="phone", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-1", index=1,
            byte_size=len(truncated), sha256=digest,
            state=transfer_pb2.SEGMENT_STATE_RECOVERY_CANDIDATE,
        )],
    )
    await service.ReportInventory(inventory, object())

    async def upload() -> AsyncIterator[transfer_pb2.SegmentChunk]:
        yield transfer_pb2.SegmentChunk(
            node_id="phone", recording_id="recording", segment_id="segment-1",
            total_size=len(truncated), sha256=digest, offset=0, data=truncated,
        )

    acknowledgements = [ack async for ack in service.UploadSegment(upload(), object())]
    assert acknowledgements[-1].verified
    recovery: Path = tmp_path / "store" / "recovery" / "recording"
    assert (recovery / "segment-1.mcap").read_bytes() == truncated
    assert (recovery / "segment-1.recovered.mcap").is_file()
    registry = service._load_registry()
    assert registry.segments[0].recovery_status == "recovered"
    assert registry.segments[0].lossy is True


@pytest.mark.anyio
@pytest.mark.parametrize("failure_stage", ["data", "checkpoint"])
async def test_fsync_failure_never_acknowledges_unsafe_bytes(
    tmp_path: Path,
    failure_stage: str,
) -> None:
    """Injected data or checkpoint sync failure resets resumable progress."""
    fail_metadata: list[bool] = [False]

    def data_fsync(_fd: int) -> None:
        if failure_stage == "data":
            raise OSError("injected data fsync failure")

    def metadata_fsync(_fd: int) -> None:
        if failure_stage == "checkpoint" and fail_metadata[0]:
            raise OSError("injected checkpoint fsync failure")

    service: TransferServicer = TransferServicer(
        tmp_path / "store", data_fsync=data_fsync, metadata_fsync=metadata_fsync,
    )
    inventory = transfer_pb2.TransferInventory(
        node_id="phone", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-1", index=1,
            byte_size=10, sha256="a" * 64, state=transfer_pb2.SEGMENT_STATE_SEALED,
        )],
    )
    await service.ReportInventory(inventory, object())
    fail_metadata[0] = True

    async def prefix() -> AsyncIterator[transfer_pb2.SegmentChunk]:
        yield transfer_pb2.SegmentChunk(
            node_id="phone", recording_id="recording", segment_id="segment-1",
            total_size=10, sha256="a" * 64, offset=0, data=b"12345",
        )

    acknowledgements = [ack async for ack in service.UploadSegment(prefix(), object())]
    assert acknowledgements[-1].durable_offset == 0
    assert "injected" in acknowledgements[-1].error


@pytest.mark.anyio
async def test_malformed_checkpoint_is_quarantined_and_restarted(tmp_path: Path) -> None:
    """Torn checkpoint JSON is tolerated without trusting retained bytes."""
    staging: Path = tmp_path / "store" / "staging" / "recording"
    staging.mkdir(parents=True)
    (staging / "segment-1.part").write_bytes(b"unsafe")
    (staging / "segment-1.checkpoint.json").write_text("{")
    service: TransferServicer = TransferServicer(tmp_path / "store")
    inventory = transfer_pb2.TransferInventory(
        node_id="phone", recording_id="recording",
        segments=[transfer_pb2.SegmentDescriptor(
            recording_id="recording", segment_id="segment-1", index=1,
            byte_size=10, sha256="a" * 64, state=transfer_pb2.SEGMENT_STATE_SEALED,
        )],
    )

    plan = await service.ReportInventory(inventory, object())

    assert plan.segments[0].next_offset == 0
    assert list(staging.glob("*.quarantine-*"))


def test_official_cli_doctor_accepts_python_mcap(tmp_path: Path) -> None:
    """Official tooling validates the same protobuf MCAP accepted in transfer."""
    cli: Path = Path(".tools/mcap")
    if not cli.is_file():
        pytest.skip("official mcap CLI is unavailable")
    segment: Path = tmp_path / "segment.mcap"
    _segment(segment)

    result: subprocess.CompletedProcess[str] = subprocess.run(
        [str(cli), "doctor", str(segment)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
