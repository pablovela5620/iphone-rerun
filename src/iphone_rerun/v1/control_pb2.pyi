from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ProtocolVersion(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    PROTOCOL_VERSION_UNSPECIFIED: _ClassVar[ProtocolVersion]
    PROTOCOL_VERSION_1: _ClassVar[ProtocolVersion]
    PROTOCOL_VERSION_2: _ClassVar[ProtocolVersion]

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
PROTOCOL_VERSION_UNSPECIFIED: ProtocolVersion
PROTOCOL_VERSION_1: ProtocolVersion
PROTOCOL_VERSION_2: ProtocolVersion
NODE_STATE_UNSPECIFIED: NodeState
NODE_STATE_READY: NodeState
NODE_STATE_STREAMING: NodeState
NODE_STATE_ERROR: NodeState
COMMAND_TYPE_UNSPECIFIED: CommandType
COMMAND_TYPE_START: CommandType
COMMAND_TYPE_STOP: CommandType

class NodeHello(_message.Message):
    __slots__ = ("protocol_version", "node_id", "model", "camera")
    PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    MODEL_FIELD_NUMBER: _ClassVar[int]
    CAMERA_FIELD_NUMBER: _ClassVar[int]
    protocol_version: ProtocolVersion
    node_id: str
    model: str
    camera: str
    def __init__(self, protocol_version: _Optional[_Union[ProtocolVersion, str]] = ..., node_id: _Optional[str] = ..., model: _Optional[str] = ..., camera: _Optional[str] = ...) -> None: ...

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
    __slots__ = ("state", "stream_epoch", "last_sequence", "local_drops", "last_capture_to_send_ns", "last_error")
    STATE_FIELD_NUMBER: _ClassVar[int]
    STREAM_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LAST_SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    LOCAL_DROPS_FIELD_NUMBER: _ClassVar[int]
    LAST_CAPTURE_TO_SEND_NS_FIELD_NUMBER: _ClassVar[int]
    LAST_ERROR_FIELD_NUMBER: _ClassVar[int]
    state: NodeState
    stream_epoch: int
    last_sequence: int
    local_drops: int
    last_capture_to_send_ns: int
    last_error: str
    def __init__(self, state: _Optional[_Union[NodeState, str]] = ..., stream_epoch: _Optional[int] = ..., last_sequence: _Optional[int] = ..., local_drops: _Optional[int] = ..., last_capture_to_send_ns: _Optional[int] = ..., last_error: _Optional[str] = ...) -> None: ...

class NodeMessage(_message.Message):
    __slots__ = ("hello", "ack", "status")
    HELLO_FIELD_NUMBER: _ClassVar[int]
    ACK_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    hello: NodeHello
    ack: CommandAck
    status: NodeStatus
    def __init__(self, hello: _Optional[_Union[NodeHello, _Mapping]] = ..., ack: _Optional[_Union[CommandAck, _Mapping]] = ..., status: _Optional[_Union[NodeStatus, _Mapping]] = ...) -> None: ...

class CoordinatorMessage(_message.Message):
    __slots__ = ("welcome", "command")
    WELCOME_FIELD_NUMBER: _ClassVar[int]
    COMMAND_FIELD_NUMBER: _ClassVar[int]
    welcome: Welcome
    command: Command
    def __init__(self, welcome: _Optional[_Union[Welcome, _Mapping]] = ..., command: _Optional[_Union[Command, _Mapping]] = ...) -> None: ...
