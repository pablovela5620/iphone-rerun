"""Length-prefixed wire protocol for iPhone video ingest."""

import json
import struct
from dataclasses import dataclass
from typing import Any, Final, TypeAlias

MAX_HEADER_LENGTH: Final[int] = 64 * 1024
MAX_PAYLOAD_LENGTH: Final[int] = 8 * 1024 * 1024
PROTOCOL_VERSION: Final[int] = 1
DEFAULT_INGEST_PORT: Final[int] = 9911
"""Coordinator TCP port (9877 would collide with Rerun's own default)."""


class ProtocolError(Exception):
    """Raised when bytes do not conform to wire protocol v1."""


@dataclass(slots=True, frozen=True)
class Hello:
    """A device greeting sent before video samples."""

    device_id: str
    """Stable identifier for the sending device."""
    model: str | None = None
    """Optional device model supplied for display."""
    camera: str | None = None
    """Optional camera name supplied for display."""


@dataclass(slots=True, frozen=True)
class ArkitPose:
    """ARKit camera pose and pinhole calibration."""

    translation: tuple[float, float, float]
    """Camera translation in the ARKit world, in meters."""
    quaternion_xyzw: tuple[float, float, float, float]
    """Camera rotation quaternion in xyzw order."""
    intrinsics_fx_fy_cx_cy: tuple[float, float, float, float]
    """Pinhole focal lengths and principal point, in pixels."""
    resolution_wh: tuple[int, int]
    """Capture resolution as width and height."""


@dataclass(slots=True, frozen=True)
class VideoSample:
    """One encoded video sample and its timing metadata."""

    device_id: str
    """Stable identifier for the sending device."""
    pts_ns: int
    """Presentation timestamp in nanoseconds."""
    keyframe: bool
    """Whether the sample is independently decodable."""
    payload: bytes
    """Encoded video sample bytes."""
    pose: ArkitPose | None = None
    """ARKit camera pose and calibration, when streaming in ARKit mode."""


Message: TypeAlias = Hello | VideoSample


def _encode_frame(header: dict[str, object], payload: bytes) -> bytes:
    """Encode one length-prefixed frame.

    Args:
        header: JSON-compatible message header.
        payload: Message payload bytes.

    Returns:
        Serialized wire frame.

    Raises:
        ProtocolError: If the encoded frame exceeds protocol limits.
    """
    header_bytes: bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    header_length: int = len(header_bytes)
    payload_length: int = len(payload)
    if header_length > MAX_HEADER_LENGTH:
        raise ProtocolError(f"header length {header_length} exceeds {MAX_HEADER_LENGTH}")
    if payload_length > MAX_PAYLOAD_LENGTH:
        raise ProtocolError(f"payload length {payload_length} exceeds {MAX_PAYLOAD_LENGTH}")
    return (
        struct.pack(">I", header_length)
        + header_bytes
        + struct.pack(">I", payload_length)
        + payload
    )


def encode_hello(
    device_id: str,
    model: str | None = None,
    camera: str | None = None,
) -> bytes:
    """Serialize a hello message.

    Args:
        device_id: Stable identifier for the sending device.
        model: Optional device model.
        camera: Optional camera name.

    Returns:
        Serialized hello frame.
    """
    header: dict[str, object] = {
        "version": PROTOCOL_VERSION,
        "type": "hello",
        "device_id": device_id,
        "payload_size": 0,
    }
    if model is not None:
        header["model"] = model
    if camera is not None:
        header["camera"] = camera
    return _encode_frame(header, b"")


def encode_video_sample(
    device_id: str,
    pts_ns: int,
    keyframe: bool,
    payload: bytes,
    *,
    pose: ArkitPose | None = None,
) -> bytes:
    """Serialize a video sample message.

    Args:
        device_id: Stable identifier for the sending device.
        pts_ns: Presentation timestamp in nanoseconds.
        keyframe: Whether the sample is independently decodable.
        payload: Encoded video sample bytes.
        pose: Optional ARKit camera pose and calibration.

    Returns:
        Serialized video sample frame.
    """
    payload_length: int = len(payload)
    header: dict[str, object] = {
        "version": PROTOCOL_VERSION,
        "type": "video_sample",
        "device_id": device_id,
        "pts_ns": pts_ns,
        "keyframe": keyframe,
        "payload_size": payload_length,
    }
    if pose is not None:
        header["arkit"] = {
            "t": list(pose.translation),
            "q": list(pose.quaternion_xyzw),
            "k": list(pose.intrinsics_fx_fy_cx_cy),
            "res": list(pose.resolution_wh),
        }
    return _encode_frame(header, payload)


class FrameParser:
    """Incrementally parses arbitrary chunks of protocol bytes."""

    def __init__(self) -> None:
        """Create an empty parser."""
        self._buffer: bytearray = bytearray()

    def feed(self, data: bytes) -> list[Message]:
        """Buffer bytes and return every newly completed message.

        Args:
            data: Next arbitrary chunk from the TCP byte stream.

        Returns:
            Completed messages in wire order.

        Raises:
            ProtocolError: If a complete frame is malformed.
        """
        self._buffer.extend(data)
        messages: list[Message] = []
        view: memoryview = memoryview(self._buffer)
        offset: int = 0
        try:
            while len(self._buffer) - offset >= 4:
                header_length: int = struct.unpack_from(">I", view, offset)[0]
                if header_length > MAX_HEADER_LENGTH:
                    raise ProtocolError(
                        f"header length {header_length} exceeds {MAX_HEADER_LENGTH}"
                    )
                frame_prefix_length: int = 4 + header_length + 4
                if len(self._buffer) - offset < frame_prefix_length:
                    break
                header_bytes: bytes = bytes(view[offset + 4 : offset + 4 + header_length])
                payload_length: int = struct.unpack_from(
                    ">I", view, offset + 4 + header_length
                )[0]
                if payload_length > MAX_PAYLOAD_LENGTH:
                    raise ProtocolError(
                        f"payload length {payload_length} exceeds {MAX_PAYLOAD_LENGTH}"
                    )
                frame_length: int = frame_prefix_length + payload_length
                if len(self._buffer) - offset < frame_length:
                    break
                payload: bytes = bytes(
                    view[offset + frame_prefix_length : offset + frame_length]
                )
                offset += frame_length
                header: dict[str, Any] = self._decode_header(header_bytes)
                messages.append(self._build_message(header, payload_length, payload))
        finally:
            view.release()
            if offset:
                del self._buffer[:offset]
        return messages

    @staticmethod
    def _decode_header(header_bytes: bytes) -> dict[str, Any]:
        """Decode a JSON object header.

        Args:
            header_bytes: UTF-8 JSON header bytes.

        Returns:
            Decoded JSON object.

        Raises:
            ProtocolError: If the header is not valid UTF-8 JSON object data.
        """
        try:
            decoded: Any = json.loads(header_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ProtocolError(f"malformed JSON header: {error}") from error
        if not isinstance(decoded, dict):
            raise ProtocolError("JSON header must be an object")
        return decoded

    @staticmethod
    def _build_message(
        header: dict[str, Any], payload_length: int, payload: bytes
    ) -> Message:
        """Validate a decoded header and construct its public message.

        Args:
            header: Decoded JSON header object.
            payload_length: Length from the binary payload prefix.
            payload: Complete payload bytes.

        Returns:
            Validated public message.

        Raises:
            ProtocolError: If any header field or payload invariant is invalid.
        """
        version: Any = header.get("version")
        if type(version) is not int or version != PROTOCOL_VERSION:
            raise ProtocolError(f"unsupported protocol version: {version!r}")
        message_type: Any = header.get("type")
        if message_type not in ("hello", "video_sample"):
            raise ProtocolError(f"unknown message type: {message_type!r}")
        device_id: Any = header.get("device_id")
        if not isinstance(device_id, str):
            raise ProtocolError("device_id must be a string")
        payload_size: Any = header.get("payload_size")
        if type(payload_size) is not int or payload_size != payload_length:
            raise ProtocolError("payload_size does not match payload length")
        if message_type == "hello":
            if payload_length != 0:
                raise ProtocolError("hello payload must be empty")
            model: Any = header.get("model")
            camera: Any = header.get("camera")
            if model is not None and not isinstance(model, str):
                raise ProtocolError("model must be a string")
            if camera is not None and not isinstance(camera, str):
                raise ProtocolError("camera must be a string")
            return Hello(device_id=device_id, model=model, camera=camera)
        pts_ns: Any = header.get("pts_ns")
        keyframe: Any = header.get("keyframe")
        if type(pts_ns) is not int:
            raise ProtocolError("pts_ns must be an integer")
        if not isinstance(keyframe, bool):
            raise ProtocolError("keyframe must be a boolean")
        pose: ArkitPose | None = None
        if "arkit" in header:
            arkit: Any = header["arkit"]
            if not isinstance(arkit, dict):
                raise ProtocolError("arkit must be an object")
            if set(arkit) != {"t", "q", "k", "res"}:
                raise ProtocolError("arkit must contain exactly t, q, k, and res")
            translation: Any = arkit["t"]
            quaternion: Any = arkit["q"]
            intrinsics: Any = arkit["k"]
            resolution: Any = arkit["res"]
            float_fields: tuple[tuple[str, Any, int], ...] = (
                ("t", translation, 3),
                ("q", quaternion, 4),
                ("k", intrinsics, 4),
            )
            field_name: str
            values: Any
            expected_length: int
            for field_name, values, expected_length in float_fields:
                if not isinstance(values, list) or len(values) != expected_length:
                    raise ProtocolError(
                        f"arkit.{field_name} must be an array of length {expected_length}"
                    )
                if any(type(value) not in (int, float) for value in values):
                    raise ProtocolError(f"arkit.{field_name} values must be numbers")
            if (
                not isinstance(resolution, list)
                or len(resolution) != 2
                or any(type(value) is not int for value in resolution)
            ):
                raise ProtocolError("arkit.res must be an array of two integers")
            pose = ArkitPose(
                translation=(
                    float(translation[0]),
                    float(translation[1]),
                    float(translation[2]),
                ),
                quaternion_xyzw=(
                    float(quaternion[0]),
                    float(quaternion[1]),
                    float(quaternion[2]),
                    float(quaternion[3]),
                ),
                intrinsics_fx_fy_cx_cy=(
                    float(intrinsics[0]),
                    float(intrinsics[1]),
                    float(intrinsics[2]),
                    float(intrinsics[3]),
                ),
                resolution_wh=(resolution[0], resolution[1]),
            )
        return VideoSample(
            device_id=device_id,
            pts_ns=pts_ns,
            keyframe=keyframe,
            payload=payload,
            pose=pose,
        )
