from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional

DESCRIPTOR: _descriptor.FileDescriptor

class SampleIdentity(_message.Message):
    __slots__ = ("node_id", "stream_id", "session_id", "stream_epoch", "sequence", "capture_id", "source_timestamp_ns", "clock_domain_id")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    STREAM_ID_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    STREAM_EPOCH_FIELD_NUMBER: _ClassVar[int]
    SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    CAPTURE_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_TIMESTAMP_NS_FIELD_NUMBER: _ClassVar[int]
    CLOCK_DOMAIN_ID_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    stream_id: str
    session_id: str
    stream_epoch: int
    sequence: int
    capture_id: int
    source_timestamp_ns: int
    clock_domain_id: str
    def __init__(self, node_id: _Optional[str] = ..., stream_id: _Optional[str] = ..., session_id: _Optional[str] = ..., stream_epoch: _Optional[int] = ..., sequence: _Optional[int] = ..., capture_id: _Optional[int] = ..., source_timestamp_ns: _Optional[int] = ..., clock_domain_id: _Optional[str] = ...) -> None: ...
