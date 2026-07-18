from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ThermalState(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    THERMAL_STATE_UNSPECIFIED: _ClassVar[ThermalState]
    THERMAL_STATE_NOMINAL: _ClassVar[ThermalState]
    THERMAL_STATE_FAIR: _ClassVar[ThermalState]
    THERMAL_STATE_SERIOUS: _ClassVar[ThermalState]
    THERMAL_STATE_CRITICAL: _ClassVar[ThermalState]
THERMAL_STATE_UNSPECIFIED: ThermalState
THERMAL_STATE_NOMINAL: ThermalState
THERMAL_STATE_FAIR: ThermalState
THERMAL_STATE_SERIOUS: ThermalState
THERMAL_STATE_CRITICAL: ThermalState

class StreamCapability(_message.Message):
    __slots__ = ("stream_id", "supported", "detail")
    STREAM_ID_FIELD_NUMBER: _ClassVar[int]
    SUPPORTED_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    stream_id: str
    supported: bool
    detail: str
    def __init__(self, stream_id: _Optional[str] = ..., supported: _Optional[bool] = ..., detail: _Optional[str] = ...) -> None: ...

class NodeCapabilities(_message.Message):
    __slots__ = ("streams",)
    STREAMS_FIELD_NUMBER: _ClassVar[int]
    streams: _containers.RepeatedCompositeFieldContainer[StreamCapability]
    def __init__(self, streams: _Optional[_Iterable[_Union[StreamCapability, _Mapping]]] = ...) -> None: ...

class StreamConfigRequest(_message.Message):
    __slots__ = ("stream_id", "enabled")
    STREAM_ID_FIELD_NUMBER: _ClassVar[int]
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    stream_id: str
    enabled: bool
    def __init__(self, stream_id: _Optional[str] = ..., enabled: _Optional[bool] = ...) -> None: ...

class ConfigurationRequest(_message.Message):
    __slots__ = ("streams",)
    STREAMS_FIELD_NUMBER: _ClassVar[int]
    streams: _containers.RepeatedCompositeFieldContainer[StreamConfigRequest]
    def __init__(self, streams: _Optional[_Iterable[_Union[StreamConfigRequest, _Mapping]]] = ...) -> None: ...

class AppliedStreamConfig(_message.Message):
    __slots__ = ("stream_id", "enabled", "supported", "detail")
    STREAM_ID_FIELD_NUMBER: _ClassVar[int]
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    SUPPORTED_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    stream_id: str
    enabled: bool
    supported: bool
    detail: str
    def __init__(self, stream_id: _Optional[str] = ..., enabled: _Optional[bool] = ..., supported: _Optional[bool] = ..., detail: _Optional[str] = ...) -> None: ...

class AppliedConfiguration(_message.Message):
    __slots__ = ("streams",)
    STREAMS_FIELD_NUMBER: _ClassVar[int]
    streams: _containers.RepeatedCompositeFieldContainer[AppliedStreamConfig]
    def __init__(self, streams: _Optional[_Iterable[_Union[AppliedStreamConfig, _Mapping]]] = ...) -> None: ...

class StreamTelemetry(_message.Message):
    __slots__ = ("stream_id", "stream_epoch", "last_sequence", "local_drops", "queue_depth", "rate_hz")
    STREAM_ID_FIELD_NUMBER: _ClassVar[int]
    STREAM_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LAST_SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    LOCAL_DROPS_FIELD_NUMBER: _ClassVar[int]
    QUEUE_DEPTH_FIELD_NUMBER: _ClassVar[int]
    RATE_HZ_FIELD_NUMBER: _ClassVar[int]
    stream_id: str
    stream_epoch: int
    last_sequence: int
    local_drops: int
    queue_depth: int
    rate_hz: float
    def __init__(self, stream_id: _Optional[str] = ..., stream_epoch: _Optional[int] = ..., last_sequence: _Optional[int] = ..., local_drops: _Optional[int] = ..., queue_depth: _Optional[int] = ..., rate_hz: _Optional[float] = ...) -> None: ...
