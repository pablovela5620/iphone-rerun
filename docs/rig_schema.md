# iPhone Rerun rig schema

Each capture writes every connected phone into one shared Rerun world using the
COLMAP-style rig model owned by `simplecv.rig`. Rig indices are assigned in
recording join order; the stable phone identity is metadata, never part of an
entity path.

```text
/world
  /board
  /rig_00
    /cam_00/pinhole/video
    /cam_00/pinhole_lowres/depth
    /cam_00/pinhole_lowres/confidence
    /cam_01/pinhole/video
    /imu_00/gyro
    /imu_00/accel
```

The coordinator uses `simplecv.rig.Rig`, `RigCalibration`, `CameraSensor`, and
`RigPoseStream` together with `simplecv.camera_parameters.PinholeParameters`,
`Intrinsics`, and `Extrinsics` as its in-memory calibration model. The recording
keeps `/world` in `RIGHT_HAND_Y_UP`; camera pinholes use the existing RUB camera
coordinates.

At each rig root, static `AnyValues` contain:

- `schema_version="iphone-rerun-rig:v1"`
- `node_id`, the stable phone identity
- `mode`, the active capture mode
- `reference="cam_00"`
- `num_cameras`

In ARKit mode, `cam_00` is the reference camera and has identity `rig_T_cam`.
The temporal transform on the rig root is `world_T_rig`. Before board alignment
this is the raw ARKit VIO pose. Once alignment freezes, the coordinator logs

```text
world_T_rig(t) = world_T_vioworld @ vioworld_T_rig(t)
```

directly on the same rig entity. Previously logged samples are not rewritten;
the capture is rebased at the freeze instant.

In dual-camera mode, `cam_00` is wide and is the reference. `cam_01` is
ultrawide and carries the factory `rig_T_cam` from the wire calibration. Before
alignment the rig is implicitly stationary at the world origin. After alignment
the frozen `world_T_rig` is logged once at the freeze time.

## Deliberate deviations

ARKit's low-resolution LiDAR calibration differs from its video calibration, so
depth and confidence live below `cam_00/pinhole_lowres` beside the full-resolution
`cam_00/pinhole/video`. Dual-camera LiDAR follows the same convention below the
wide camera.

The extra rig-root metadata fields and schema version above are specific to
iphone-rerun. They preserve stable phone identity while retaining recording-local
rig indices.

`simplecv.rerun_log_utils.log_pinhole` accepts a concrete Rerun recording stream,
while the coordinator logs through a small `RecordingSink` protocol so the hot
path and its tests can use alternate sinks. The coordinator therefore uses the
canonical simplecv geometry types but emits the equivalent `Pinhole` and
`Transform3D` archetypes through its own sink calls.
