from iphone_rerun.v1 import common_pb2 as _common_pb2
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class VideoSample(_message.Message):
    __slots__ = ("identity", "keyframe", "codec_config_id", "send_timestamp_ns", "payload")
    IDENTITY_FIELD_NUMBER: _ClassVar[int]
    KEYFRAME_FIELD_NUMBER: _ClassVar[int]
    CODEC_CONFIG_ID_FIELD_NUMBER: _ClassVar[int]
    SEND_TIMESTAMP_NS_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    identity: _common_pb2.SampleIdentity
    keyframe: bool
    codec_config_id: int
    send_timestamp_ns: int
    payload: bytes
    def __init__(self, identity: _Optional[_Union[_common_pb2.SampleIdentity, _Mapping]] = ..., keyframe: _Optional[bool] = ..., codec_config_id: _Optional[int] = ..., send_timestamp_ns: _Optional[int] = ..., payload: _Optional[bytes] = ...) -> None: ...

class VideoStreamSummary(_message.Message):
    __slots__ = ("received_count",)
    RECEIVED_COUNT_FIELD_NUMBER: _ClassVar[int]
    received_count: int
    def __init__(self, received_count: _Optional[int] = ...) -> None: ...
