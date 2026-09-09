from iphone_rerun.v1 import common_pb2 as _common_pb2
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class DepthEncoding(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    DEPTH_ENCODING_UNSPECIFIED: _ClassVar[DepthEncoding]
    DEPTH_ENCODING_UINT16_MILLIMETERS_LE: _ClassVar[DepthEncoding]
    DEPTH_ENCODING_FLOAT32_METERS_LE: _ClassVar[DepthEncoding]
    DEPTH_ENCODING_PNG_UINT16_MILLIMETERS: _ClassVar[DepthEncoding]
DEPTH_ENCODING_UNSPECIFIED: DepthEncoding
DEPTH_ENCODING_UINT16_MILLIMETERS_LE: DepthEncoding
DEPTH_ENCODING_FLOAT32_METERS_LE: DepthEncoding
DEPTH_ENCODING_PNG_UINT16_MILLIMETERS: DepthEncoding

class DepthSample(_message.Message):
    __slots__ = ("identity", "width", "height", "row_stride_bytes", "encoding", "unit_scale", "invalid_value", "data")
    IDENTITY_FIELD_NUMBER: _ClassVar[int]
    WIDTH_FIELD_NUMBER: _ClassVar[int]
    HEIGHT_FIELD_NUMBER: _ClassVar[int]
    ROW_STRIDE_BYTES_FIELD_NUMBER: _ClassVar[int]
    ENCODING_FIELD_NUMBER: _ClassVar[int]
    UNIT_SCALE_FIELD_NUMBER: _ClassVar[int]
    INVALID_VALUE_FIELD_NUMBER: _ClassVar[int]
    DATA_FIELD_NUMBER: _ClassVar[int]
    identity: _common_pb2.SampleIdentity
    width: int
    height: int
    row_stride_bytes: int
    encoding: DepthEncoding
    unit_scale: float
    invalid_value: int
    data: bytes
    def __init__(self, identity: _Optional[_Union[_common_pb2.SampleIdentity, _Mapping]] = ..., width: _Optional[int] = ..., height: _Optional[int] = ..., row_stride_bytes: _Optional[int] = ..., encoding: _Optional[_Union[DepthEncoding, str]] = ..., unit_scale: _Optional[float] = ..., invalid_value: _Optional[int] = ..., data: _Optional[bytes] = ...) -> None: ...

class ConfidenceSample(_message.Message):
    __slots__ = ("identity", "width", "height", "row_stride_bytes", "data")
    IDENTITY_FIELD_NUMBER: _ClassVar[int]
    WIDTH_FIELD_NUMBER: _ClassVar[int]
    HEIGHT_FIELD_NUMBER: _ClassVar[int]
    ROW_STRIDE_BYTES_FIELD_NUMBER: _ClassVar[int]
    DATA_FIELD_NUMBER: _ClassVar[int]
    identity: _common_pb2.SampleIdentity
    width: int
    height: int
    row_stride_bytes: int
    data: bytes
    def __init__(self, identity: _Optional[_Union[_common_pb2.SampleIdentity, _Mapping]] = ..., width: _Optional[int] = ..., height: _Optional[int] = ..., row_stride_bytes: _Optional[int] = ..., data: _Optional[bytes] = ...) -> None: ...

class DepthStreamSummary(_message.Message):
    __slots__ = ("received_count",)
    RECEIVED_COUNT_FIELD_NUMBER: _ClassVar[int]
    received_count: int
    def __init__(self, received_count: _Optional[int] = ...) -> None: ...

class ConfidenceStreamSummary(_message.Message):
    __slots__ = ("received_count",)
    RECEIVED_COUNT_FIELD_NUMBER: _ClassVar[int]
    received_count: int
    def __init__(self, received_count: _Optional[int] = ...) -> None: ...
