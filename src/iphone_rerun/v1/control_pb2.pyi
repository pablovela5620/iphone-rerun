from iphone_rerun.v1 import calibration_pb2 as _calibration_pb2
from iphone_rerun.v1 import capability_pb2 as _capability_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ProtocolVersion(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    PROTOCOL_VERSION_UNSPECIFIED: _ClassVar[ProtocolVersion]
    PROTOCOL_VERSION_1: _ClassVar[ProtocolVersion]
    PROTOCOL_VERSION_2: _ClassVar[ProtocolVersion]
    PROTOCOL_VERSION_3: _ClassVar[ProtocolVersion]
    PROTOCOL_VERSION_4: _ClassVar[ProtocolVersion]
    PROTOCOL_VERSION_5: _ClassVar[ProtocolVersion]
    PROTOCOL_VERSION_6: _ClassVar[ProtocolVersion]

class NodeState(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    NODE_STATE_UNSPECIFIED: _ClassVar[NodeState]
    NODE_STATE_READY: _ClassVar[NodeState]
    NODE_STATE_STREAMING: _ClassVar[NodeState]
    NODE_STATE_ERROR: _ClassVar[NodeState]

class CommandType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    COMMAND_TYPE_UNSPECIFIED: _ClassVar[CommandType]
    COMMAND_TYPE_START: _ClassVar[CommandType]
    COMMAND_TYPE_STOP: _ClassVar[CommandType]
    COMMAND_TYPE_DELETE_RECORDINGS: _ClassVar[CommandType]
PROTOCOL_VERSION_UNSPECIFIED: ProtocolVersion
PROTOCOL_VERSION_1: ProtocolVersion
PROTOCOL_VERSION_2: ProtocolVersion
PROTOCOL_VERSION_3: ProtocolVersion
PROTOCOL_VERSION_4: ProtocolVersion
PROTOCOL_VERSION_5: ProtocolVersion
PROTOCOL_VERSION_6: ProtocolVersion
NODE_STATE_UNSPECIFIED: NodeState
NODE_STATE_READY: NodeState
NODE_STATE_STREAMING: NodeState
NODE_STATE_ERROR: NodeState
COMMAND_TYPE_UNSPECIFIED: CommandType
COMMAND_TYPE_START: CommandType
COMMAND_TYPE_STOP: CommandType
COMMAND_TYPE_DELETE_RECORDINGS: CommandType

class NodeHello(_message.Message):
    __slots__ = ("protocol_version", "node_id", "model", "camera", "capabilities", "recording")
    PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    MODEL_FIELD_NUMBER: _ClassVar[int]
    CAMERA_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    RECORDING_FIELD_NUMBER: _ClassVar[int]
    protocol_version: ProtocolVersion
    node_id: str
    model: str
    camera: str
    capabilities: _capability_pb2.NodeCapabilities
    recording: RecordingState
    def __init__(self, protocol_version: _Optional[_Union[ProtocolVersion, str]] = ..., node_id: _Optional[str] = ..., model: _Optional[str] = ..., camera: _Optional[str] = ..., capabilities: _Optional[_Union[_capability_pb2.NodeCapabilities, _Mapping]] = ..., recording: _Optional[_Union[RecordingState, _Mapping]] = ...) -> None: ...

class RecordingState(_message.Message):
    __slots__ = ("recording_id", "active", "segment_index", "incomplete", "detail")
    RECORDING_ID_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_FIELD_NUMBER: _ClassVar[int]
    SEGMENT_INDEX_FIELD_NUMBER: _ClassVar[int]
    INCOMPLETE_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    recording_id: str
    active: bool
    segment_index: int
    incomplete: bool
    detail: str
    def __init__(self, recording_id: _Optional[str] = ..., active: _Optional[bool] = ..., segment_index: _Optional[int] = ..., incomplete: _Optional[bool] = ..., detail: _Optional[str] = ...) -> None: ...

class Welcome(_message.Message):
    __slots__ = ("protocol_version", "session_id")
    PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    protocol_version: ProtocolVersion
    session_id: str
    def __init__(self, protocol_version: _Optional[_Union[ProtocolVersion, str]] = ..., session_id: _Optional[str] = ...) -> None: ...

class Command(_message.Message):
    __slots__ = ("command_id", "type")
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    command_id: str
    type: CommandType
    def __init__(self, command_id: _Optional[str] = ..., type: _Optional[_Union[CommandType, str]] = ...) -> None: ...

class CommandAck(_message.Message):
    __slots__ = ("command_id", "applied_state", "error")
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    APPLIED_STATE_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    command_id: str
    applied_state: NodeState
    error: str
    def __init__(self, command_id: _Optional[str] = ..., applied_state: _Optional[_Union[NodeState, str]] = ..., error: _Optional[str] = ...) -> None: ...

class NodeStatus(_message.Message):
    __slots__ = ("state", "stream_epoch", "last_sequence", "local_drops", "last_capture_to_send_ns", "last_error", "streams", "thermal_state", "battery_level", "applied_configuration", "recording")
    STATE_FIELD_NUMBER: _ClassVar[int]
    STREAM_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LAST_SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    LOCAL_DROPS_FIELD_NUMBER: _ClassVar[int]
    LAST_CAPTURE_TO_SEND_NS_FIELD_NUMBER: _ClassVar[int]
    LAST_ERROR_FIELD_NUMBER: _ClassVar[int]
    STREAMS_FIELD_NUMBER: _ClassVar[int]
    THERMAL_STATE_FIELD_NUMBER: _ClassVar[int]
    BATTERY_LEVEL_FIELD_NUMBER: _ClassVar[int]
    APPLIED_CONFIGURATION_FIELD_NUMBER: _ClassVar[int]
    RECORDING_FIELD_NUMBER: _ClassVar[int]
    state: NodeState
    stream_epoch: int
    last_sequence: int
    local_drops: int
    last_capture_to_send_ns: int
    last_error: str
    streams: _containers.RepeatedCompositeFieldContainer[_capability_pb2.StreamTelemetry]
    thermal_state: _capability_pb2.ThermalState
    battery_level: float
    applied_configuration: _capability_pb2.AppliedConfiguration
    recording: RecordingState
    def __init__(self, state: _Optional[_Union[NodeState, str]] = ..., stream_epoch: _Optional[int] = ..., last_sequence: _Optional[int] = ..., local_drops: _Optional[int] = ..., last_capture_to_send_ns: _Optional[int] = ..., last_error: _Optional[str] = ..., streams: _Optional[_Iterable[_Union[_capability_pb2.StreamTelemetry, _Mapping]]] = ..., thermal_state: _Optional[_Union[_capability_pb2.ThermalState, str]] = ..., battery_level: _Optional[float] = ..., applied_configuration: _Optional[_Union[_capability_pb2.AppliedConfiguration, _Mapping]] = ..., recording: _Optional[_Union[RecordingState, _Mapping]] = ...) -> None: ...

class Configure(_message.Message):
    __slots__ = ("command_id", "request")
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    REQUEST_FIELD_NUMBER: _ClassVar[int]
    command_id: str
    request: _capability_pb2.ConfigurationRequest
    def __init__(self, command_id: _Optional[str] = ..., request: _Optional[_Union[_capability_pb2.ConfigurationRequest, _Mapping]] = ...) -> None: ...

class ConfigureAck(_message.Message):
    __slots__ = ("command_id", "applied")
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    APPLIED_FIELD_NUMBER: _ClassVar[int]
    command_id: str
    applied: _capability_pb2.AppliedConfiguration
    def __init__(self, command_id: _Optional[str] = ..., applied: _Optional[_Union[_capability_pb2.AppliedConfiguration, _Mapping]] = ...) -> None: ...

class TimePing(_message.Message):
    __slots__ = ("ping_id", "coordinator_send_ns")
    PING_ID_FIELD_NUMBER: _ClassVar[int]
    COORDINATOR_SEND_NS_FIELD_NUMBER: _ClassVar[int]
    ping_id: str
    coordinator_send_ns: int
    def __init__(self, ping_id: _Optional[str] = ..., coordinator_send_ns: _Optional[int] = ...) -> None: ...

class TimePong(_message.Message):
    __slots__ = ("ping_id", "coordinator_send_ns", "node_receive_ns", "node_send_ns")
    PING_ID_FIELD_NUMBER: _ClassVar[int]
    COORDINATOR_SEND_NS_FIELD_NUMBER: _ClassVar[int]
    NODE_RECEIVE_NS_FIELD_NUMBER: _ClassVar[int]
    NODE_SEND_NS_FIELD_NUMBER: _ClassVar[int]
    ping_id: str
    coordinator_send_ns: int
    node_receive_ns: int
    node_send_ns: int
    def __init__(self, ping_id: _Optional[str] = ..., coordinator_send_ns: _Optional[int] = ..., node_receive_ns: _Optional[int] = ..., node_send_ns: _Optional[int] = ...) -> None: ...

class NodeMessage(_message.Message):
    __slots__ = ("hello", "ack", "status", "configure_ack", "calibration", "time_pong")
    HELLO_FIELD_NUMBER: _ClassVar[int]
    ACK_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    CONFIGURE_ACK_FIELD_NUMBER: _ClassVar[int]
    CALIBRATION_FIELD_NUMBER: _ClassVar[int]
    TIME_PONG_FIELD_NUMBER: _ClassVar[int]
    hello: NodeHello
    ack: CommandAck
    status: NodeStatus
    configure_ack: ConfigureAck
    calibration: _calibration_pb2.CalibrationReport
    time_pong: TimePong
    def __init__(self, hello: _Optional[_Union[NodeHello, _Mapping]] = ..., ack: _Optional[_Union[CommandAck, _Mapping]] = ..., status: _Optional[_Union[NodeStatus, _Mapping]] = ..., configure_ack: _Optional[_Union[ConfigureAck, _Mapping]] = ..., calibration: _Optional[_Union[_calibration_pb2.CalibrationReport, _Mapping]] = ..., time_pong: _Optional[_Union[TimePong, _Mapping]] = ...) -> None: ...

class CoordinatorMessage(_message.Message):
    __slots__ = ("welcome", "command", "configure", "time_ping")
    WELCOME_FIELD_NUMBER: _ClassVar[int]
    COMMAND_FIELD_NUMBER: _ClassVar[int]
    CONFIGURE_FIELD_NUMBER: _ClassVar[int]
    TIME_PING_FIELD_NUMBER: _ClassVar[int]
    welcome: Welcome
    command: Command
    configure: Configure
    time_ping: TimePing
    def __init__(self, welcome: _Optional[_Union[Welcome, _Mapping]] = ..., command: _Optional[_Union[Command, _Mapping]] = ..., configure: _Optional[_Union[Configure, _Mapping]] = ..., time_ping: _Optional[_Union[TimePing, _Mapping]] = ...) -> None: ...
