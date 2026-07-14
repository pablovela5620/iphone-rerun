"""Wire round-trip coverage for every V1 protobuf message."""

import pytest
from google.protobuf.message import Message

from iphone_rerun.v1 import common_pb2, control_pb2, video_pb2


@pytest.mark.parametrize(
    "message",
    [
        common_pb2.SampleIdentity(
            node_id="node", stream_id="video/rear", session_id="session",
            stream_epoch=2**64 - 1, sequence=2**63, capture_id=2**64 - 2,
            source_timestamp_ns=-(2**63), clock_domain_id="mach_absolute",
        ),
        control_pb2.NodeHello(protocol_version=1, node_id="node", model="model", camera="camera"),
        control_pb2.Welcome(protocol_version=1, session_id="session"),
        control_pb2.Command(command_id="command", type=control_pb2.COMMAND_TYPE_START),
        control_pb2.CommandAck(command_id="command", applied_state=control_pb2.NODE_STATE_STREAMING, error=""),
        control_pb2.NodeStatus(
            state=control_pb2.NODE_STATE_ERROR, stream_epoch=2**64 - 1,
            last_sequence=2**63, local_drops=7, last_capture_to_send_ns=-9, last_error="failure",
        ),
        control_pb2.NodeMessage(status=control_pb2.NodeStatus(state=control_pb2.NODE_STATE_READY)),
        control_pb2.CoordinatorMessage(welcome=control_pb2.Welcome(protocol_version=1, session_id="s")),
        video_pb2.VideoSample(
            identity=common_pb2.SampleIdentity(source_timestamp_ns=-5), keyframe=True,
            codec_config_id=2**32 - 1, send_timestamp_ns=2**63 - 1, payload=b"\x00\x01",
        ),
        video_pb2.VideoStreamSummary(received_count=2**64 - 1),
    ],
)
def test_v1_message_round_trip_preserves_values(message: Message) -> None:
    parsed: Message = type(message)()
    parsed.ParseFromString(message.SerializeToString())
    assert parsed == message
