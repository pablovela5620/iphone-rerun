# ARKit pose and intrinsics conventions (V2)

Authoritative reference for every field in `proto/iphone_rerun/v1/pose.proto`
and for the coordinator's Rerun mapping. When code and this document
disagree, fix the code.

## Matrix memory order

`ARCamera.transform` is a `simd_float4x4` with **column-major** memory
order: `columns.3` is the translation column; the upper-left 3×3 (columns
0–2) is the rotation. The wire quaternion is extracted from that rotation
via `simd_quatf(_:)` and serialized in **xyzw** order.

## Transform direction

The transform is **camera-to-world** (`world_from_camera`): it maps points
in the camera frame into the ARKit world frame. Translation is the camera
position in world coordinates.

## World frame (node-local)

`ARWorldTrackingConfiguration.worldAlignment = .gravity`:

- right-handed, **+Y up** (opposite gravity);
- origin at the device position when the session started;
- yaw (heading) is arbitrary, fixed at session start;
- **node-local only** — no shared world, no cross-device spatial
  relationship exists in V2. Every entity the coordinator logs lives under
  that one node's local frame.

A new ARKit session (capture restart, tracking reset) creates a new world
origin; this coincides with a new stream epoch, and samples from different
epochs are never associated or compared spatially.

## Camera local frame

ARKit camera convention: **+X right, +Y up, +Z toward the viewer** (the
camera looks along **−Z**). This is Rerun's `RUB` view convention, and the
coordinator logs the pinhole with `camera_xyz=RUB`.

## Units

Translation: meters. Intrinsics and principal point: pixels. Timestamps:
nanoseconds (`ARFrame.timestamp` seconds × 1e9, same `mach_absolute` uptime
clock domain as the V1 video path).

## Intrinsics and image dimensions

`ARCamera.intrinsics` is the pinhole matrix `[[fx, 0, cx], [0, fy, cy],
[0, 0, 1]]` in pixels, principal point measured from the **top-left** of the
image. The `width`/`height` fields carry `ARCamera.imageResolution` — the
exact resolution of the captured (and encoded) frame, so the intrinsics
apply 1:1 to decoded video pixels. Autofocus jitters fx/fy by sub-pixel
amounts every frame; the coordinator deduplicates Pinhole logging on
whole-pixel-rounded values.

## Depth millimeter rounding

Float32 depth meters are multiplied by Float32 `1000`. The result rounds to
the nearest integer with exact half-millimeter ties going to the even integer
(IEEE nearest-even, Swift's native `.toNearestOrEven`). Rounded values outside
`1...65535`, along with nonpositive and nonfinite inputs, encode as invalid zero.

## Association

RGB, pose, and intrinsics from the **same `ARFrame`** share one
`capture_id` (with the same `node_id` and `stream_epoch`). That triple is
the only association key — never arrival order, never nearest timestamp.
Pose and video travel as independent streams with independent sequences and
bounded queues, so dropping one can never mis-attach the other.

## Rerun mapping (coordinator)

- `{node_id}/world` — `ViewCoordinates.RIGHT_HAND_Y_UP` (static).
- `{node_id}/world/camera` — `Transform3D(translation, quaternion)` per pose sample.
- `{node_id}/world/camera/pinhole` — `Pinhole(image_from_camera, resolution,
  camera_xyz=RUB)`, deduped on rounded intrinsics; re-logged for late-join
  viewers.
- `{node_id}/world/camera/pinhole/video` — every H.264 `VideoStream` access
  unit for ARKit mode, logged immediately without waiting for pose association.
- `{node_id}/world/trajectory` — accumulated camera translations (bounded history)
  so the path is visible alongside the live frustum.

Dual-camera video remains under `video/{node_id}/wide` and
`video/{node_id}/ultrawide`. Late-join replay is complete and node-scoped:
coordinates, latest transform, pinhole, and current trajectory are re-logged
at that node's latest time. Switching away from ARKit clears the node's replay
snapshot so stale calibration cannot leak into dual-camera mode.

## CoreMotion orientation-only dual rig

Dual mode logs `pose/motion` attitude on `video/{node_id}` without a
translation component or trajectory. CoreMotion supplies
`reference_from_device` in `.xArbitraryZVertical` coordinates (+Z opposite
gravity, arbitrary/drifting yaw). The coordinator composes
`B_yup_from_zup * reference_from_device * C_device_from_rig`.

`B_yup_from_zup` maps `(x, y, z)` to `(x, z, -y)`. The named
`C_DEVICE_FROM_RIG_XYZW` constant accounts for the AVFoundation rear sensor's
native landscape-right 1280x720 buffer retained by `MultiCamSource`: rig +X
(image right) maps to device +Y, rig +Y (image up) maps to device -X, and the
RUB rig +Z maps to device +Z. This isolated constant is the one place to apply
an empirical sign correction after physical verification.
