from iphone_rerun.v1 import pose_pb2 as _pose_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class Mat4(_message.Message):
    __slots__ = ("values",)
    VALUES_FIELD_NUMBER: _ClassVar[int]
    values: _containers.RepeatedScalarFieldContainer[float]
    def __init__(self, values: _Optional[_Iterable[float]] = ...) -> None: ...

class CameraCalibration(_message.Message):
    __slots__ = ("stream_id", "intrinsics", "parent_stream_id", "parent_from_camera", "calibration_id")
    STREAM_ID_FIELD_NUMBER: _ClassVar[int]
    INTRINSICS_FIELD_NUMBER: _ClassVar[int]
    PARENT_STREAM_ID_FIELD_NUMBER: _ClassVar[int]
    PARENT_FROM_CAMERA_FIELD_NUMBER: _ClassVar[int]
    CALIBRATION_ID_FIELD_NUMBER: _ClassVar[int]
    stream_id: str
    intrinsics: _pose_pb2.CameraIntrinsics
    parent_stream_id: str
    parent_from_camera: Mat4
    calibration_id: int
    def __init__(self, stream_id: _Optional[str] = ..., intrinsics: _Optional[_Union[_pose_pb2.CameraIntrinsics, _Mapping]] = ..., parent_stream_id: _Optional[str] = ..., parent_from_camera: _Optional[_Union[Mat4, _Mapping]] = ..., calibration_id: _Optional[int] = ...) -> None: ...

class CalibrationReport(_message.Message):
    __slots__ = ("node_id", "session_id", "stream_epoch", "cameras")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    STREAM_EPOCH_FIELD_NUMBER: _ClassVar[int]
    CAMERAS_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    session_id: str
    stream_epoch: int
    cameras: _containers.RepeatedCompositeFieldContainer[CameraCalibration]
    def __init__(self, node_id: _Optional[str] = ..., session_id: _Optional[str] = ..., stream_epoch: _Optional[int] = ..., cameras: _Optional[_Iterable[_Union[CameraCalibration, _Mapping]]] = ...) -> None: ...
