"""Shared fixtures for the coordinator test suite."""

from collections.abc import AsyncIterator

import grpc
import pytest

from iphone_rerun.server import CoordinatorServer
from iphone_rerun.v1 import service_pb2_grpc


@pytest.fixture
async def coordinator() -> AsyncIterator[CoordinatorServer]:
    """Yield a started loopback coordinator, stopped on teardown."""
    server: CoordinatorServer = CoordinatorServer(host="127.0.0.1", port=0)
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
async def coordinator_stub(
    coordinator: CoordinatorServer,
) -> AsyncIterator[service_pb2_grpc.CoordinatorServiceStub]:
    """Yield a stub connected to the ``coordinator`` fixture."""
    channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"127.0.0.1:{coordinator.port}")
    yield service_pb2_grpc.CoordinatorServiceStub(channel)
    await channel.close()
