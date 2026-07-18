from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class SegmentState(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    SEGMENT_STATE_UNSPECIFIED: _ClassVar[SegmentState]
    SEGMENT_STATE_SEALED: _ClassVar[SegmentState]
    SEGMENT_STATE_RECOVERY_CANDIDATE: _ClassVar[SegmentState]
SEGMENT_STATE_UNSPECIFIED: SegmentState
SEGMENT_STATE_SEALED: SegmentState
SEGMENT_STATE_RECOVERY_CANDIDATE: SegmentState

class SegmentDescriptor(_message.Message):
    __slots__ = ("recording_id", "segment_id", "index", "byte_size", "sha256", "state")
    RECORDING_ID_FIELD_NUMBER: _ClassVar[int]
    SEGMENT_ID_FIELD_NUMBER: _ClassVar[int]
    INDEX_FIELD_NUMBER: _ClassVar[int]
    BYTE_SIZE_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    recording_id: str
    segment_id: str
    index: int
    byte_size: int
    sha256: str
    state: SegmentState
    def __init__(self, recording_id: _Optional[str] = ..., segment_id: _Optional[str] = ..., index: _Optional[int] = ..., byte_size: _Optional[int] = ..., sha256: _Optional[str] = ..., state: _Optional[_Union[SegmentState, str]] = ...) -> None: ...

class TransferInventory(_message.Message):
    __slots__ = ("node_id", "recording_id", "segments")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    RECORDING_ID_FIELD_NUMBER: _ClassVar[int]
    SEGMENTS_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    recording_id: str
    segments: _containers.RepeatedCompositeFieldContainer[SegmentDescriptor]
    def __init__(self, node_id: _Optional[str] = ..., recording_id: _Optional[str] = ..., segments: _Optional[_Iterable[_Union[SegmentDescriptor, _Mapping]]] = ...) -> None: ...

class SegmentPlan(_message.Message):
    __slots__ = ("segment_id", "verified", "next_offset")
    SEGMENT_ID_FIELD_NUMBER: _ClassVar[int]
    VERIFIED_FIELD_NUMBER: _ClassVar[int]
    NEXT_OFFSET_FIELD_NUMBER: _ClassVar[int]
    segment_id: str
    verified: bool
    next_offset: int
    def __init__(self, segment_id: _Optional[str] = ..., verified: _Optional[bool] = ..., next_offset: _Optional[int] = ...) -> None: ...

class TransferPlan(_message.Message):
    __slots__ = ("recording_id", "segments")
    RECORDING_ID_FIELD_NUMBER: _ClassVar[int]
    SEGMENTS_FIELD_NUMBER: _ClassVar[int]
    recording_id: str
    segments: _containers.RepeatedCompositeFieldContainer[SegmentPlan]
    def __init__(self, recording_id: _Optional[str] = ..., segments: _Optional[_Iterable[_Union[SegmentPlan, _Mapping]]] = ...) -> None: ...

class SegmentChunk(_message.Message):
    __slots__ = ("node_id", "recording_id", "segment_id", "total_size", "sha256", "offset", "data")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    RECORDING_ID_FIELD_NUMBER: _ClassVar[int]
    SEGMENT_ID_FIELD_NUMBER: _ClassVar[int]
    TOTAL_SIZE_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    OFFSET_FIELD_NUMBER: _ClassVar[int]
    DATA_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    recording_id: str
    segment_id: str
    total_size: int
    sha256: str
    offset: int
    data: bytes
    def __init__(self, node_id: _Optional[str] = ..., recording_id: _Optional[str] = ..., segment_id: _Optional[str] = ..., total_size: _Optional[int] = ..., sha256: _Optional[str] = ..., offset: _Optional[int] = ..., data: _Optional[bytes] = ...) -> None: ...

class SegmentAck(_message.Message):
    __slots__ = ("segment_id", "durable_offset", "verified", "error")
    SEGMENT_ID_FIELD_NUMBER: _ClassVar[int]
    DURABLE_OFFSET_FIELD_NUMBER: _ClassVar[int]
    VERIFIED_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    segment_id: str
    durable_offset: int
    verified: bool
    error: str
    def __init__(self, segment_id: _Optional[str] = ..., durable_offset: _Optional[int] = ..., verified: _Optional[bool] = ..., error: _Optional[str] = ...) -> None: ...
