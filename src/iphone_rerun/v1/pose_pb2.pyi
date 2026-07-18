from iphone_rerun.v1 import common_pb2 as _common_pb2
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class WorldPose(_message.Message):
    __slots__ = ("translation_x", "translation_y", "translation_z", "quaternion_x", "quaternion_y", "quaternion_z", "quaternion_w", "intrinsics")
    TRANSLATION_X_FIELD_NUMBER: _ClassVar[int]
    TRANSLATION_Y_FIELD_NUMBER: _ClassVar[int]
    TRANSLATION_Z_FIELD_NUMBER: _ClassVar[int]
    QUATERNION_X_FIELD_NUMBER: _ClassVar[int]
    QUATERNION_Y_FIELD_NUMBER: _ClassVar[int]
    QUATERNION_Z_FIELD_NUMBER: _ClassVar[int]
    QUATERNION_W_FIELD_NUMBER: _ClassVar[int]
    INTRINSICS_FIELD_NUMBER: _ClassVar[int]
    translation_x: float
    translation_y: float
    translation_z: float
    quaternion_x: float
    quaternion_y: float
    quaternion_z: float
    quaternion_w: float
    intrinsics: CameraIntrinsics
    def __init__(self, translation_x: _Optional[float] = ..., translation_y: _Optional[float] = ..., translation_z: _Optional[float] = ..., quaternion_x: _Optional[float] = ..., quaternion_y: _Optional[float] = ..., quaternion_z: _Optional[float] = ..., quaternion_w: _Optional[float] = ..., intrinsics: _Optional[_Union[CameraIntrinsics, _Mapping]] = ...) -> None: ...

class CameraIntrinsics(_message.Message):
    __slots__ = ("fx", "fy", "cx", "cy", "width", "height")
    FX_FIELD_NUMBER: _ClassVar[int]
    FY_FIELD_NUMBER: _ClassVar[int]
    CX_FIELD_NUMBER: _ClassVar[int]
    CY_FIELD_NUMBER: _ClassVar[int]
    WIDTH_FIELD_NUMBER: _ClassVar[int]
    HEIGHT_FIELD_NUMBER: _ClassVar[int]
    fx: float
    fy: float
    cx: float
    cy: float
    width: int
    height: int
    def __init__(self, fx: _Optional[float] = ..., fy: _Optional[float] = ..., cx: _Optional[float] = ..., cy: _Optional[float] = ..., width: _Optional[int] = ..., height: _Optional[int] = ...) -> None: ...

class DeviceAttitude(_message.Message):
    __slots__ = ("quaternion_x", "quaternion_y", "quaternion_z", "quaternion_w")
    QUATERNION_X_FIELD_NUMBER: _ClassVar[int]
    QUATERNION_Y_FIELD_NUMBER: _ClassVar[int]
    QUATERNION_Z_FIELD_NUMBER: _ClassVar[int]
    QUATERNION_W_FIELD_NUMBER: _ClassVar[int]
    quaternion_x: float
    quaternion_y: float
    quaternion_z: float
    quaternion_w: float
    def __init__(self, quaternion_x: _Optional[float] = ..., quaternion_y: _Optional[float] = ..., quaternion_z: _Optional[float] = ..., quaternion_w: _Optional[float] = ...) -> None: ...

class PoseSample(_message.Message):
    __slots__ = ("identity", "world", "attitude")
    IDENTITY_FIELD_NUMBER: _ClassVar[int]
    WORLD_FIELD_NUMBER: _ClassVar[int]
    ATTITUDE_FIELD_NUMBER: _ClassVar[int]
    identity: _common_pb2.SampleIdentity
    world: WorldPose
    attitude: DeviceAttitude
    def __init__(self, identity: _Optional[_Union[_common_pb2.SampleIdentity, _Mapping]] = ..., world: _Optional[_Union[WorldPose, _Mapping]] = ..., attitude: _Optional[_Union[DeviceAttitude, _Mapping]] = ...) -> None: ...

class PoseStreamSummary(_message.Message):
    __slots__ = ("received_count",)
    RECEIVED_COUNT_FIELD_NUMBER: _ClassVar[int]
    received_count: int
    def __init__(self, received_count: _Optional[int] = ...) -> None: ...
