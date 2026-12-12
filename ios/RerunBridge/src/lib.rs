//! Small owned-buffer C interface to the Rerun logging SDK.
use re_sdk::{RecordingStream, RecordingStreamBuilder, TimeCell};
use re_sdk_types::{archetypes as ar, components as co, datatypes as dt};
use std::ffi::{CStr, c_char};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::time::Duration;

use re_types_core::DynamicArchetype;
use std::ffi::c_void;
unsafe extern "C" {
    fn depth_new(w: u32, h: u32) -> *mut c_void;
    fn depth_free(d: *mut c_void);
    fn depth_encode(d: *mut c_void, src: *const u8, stride: u32, size: *mut usize) -> *const u8;
}

pub struct IRRecording {
    recording: RecordingStream,
    depth: *mut c_void,
    resolution: (u32, u32),
    annotated: bool,
}
impl Drop for IRRecording {
    fn drop(&mut self) {
        unsafe {
            depth_free(self.depth);
        }
    }
}
impl IRRecording {
    fn log(
        &self,
        path: &str,
        data: &impl re_sdk::AsComponents,
    ) -> std::result::Result<(), re_sdk::RecordingStreamError> {
        self.recording.log(path, data)?;
        Ok(())
    }
}
type Result<T> = std::result::Result<T, String>;

unsafe fn string<'a>(value: *const c_char) -> Result<&'a str> {
    if value.is_null() {
        return Err("Missing string".into());
    }
    unsafe { CStr::from_ptr(value) }
        .to_str()
        .map_err(|e| e.to_string())
}
unsafe fn write_error(error: *mut c_char, capacity: usize, message: &str) {
    if !error.is_null() && capacity > 0 {
        let n = message.len().min(capacity - 1);
        unsafe {
            std::ptr::copy_nonoverlapping(message.as_ptr(), error.cast(), n);
            *error.add(n) = 0;
        }
    }
}
fn boundary(error: *mut c_char, capacity: usize, action: impl FnOnce() -> Result<()>) -> i32 {
    let outcome =
        catch_unwind(AssertUnwindSafe(action)).unwrap_or_else(|_| Err("Rerun bridge panic".into()));
    match outcome {
        Ok(()) => 0,
        Err(e) => {
            unsafe {
                write_error(error, capacity, &e);
            }
            -1
        }
    }
}
unsafe fn context<'a>(
    handle: *mut IRRecording,
    path: *const c_char,
    time: i64,
    source: i64,
) -> Result<(&'a mut IRRecording, &'a str)> {
    let context = unsafe { handle.as_mut() }.ok_or("Recording is closed")?;
    let path = unsafe { string(path) }?;
    context
        .recording
        .set_time("video", TimeCell::from_duration_nanos(time));
    context
        .recording
        .set_time("source", TimeCell::from_duration_nanos(source));
    Ok((context, path))
}
unsafe fn bytes(value: *const u8, len: usize) -> Result<Vec<u8>> {
    if value.is_null() || len == 0 {
        return Err("Empty image/video data".into());
    }
    Ok(unsafe { std::slice::from_raw_parts(value, len) }.to_vec())
}

/// # Safety
/// Strings must be valid NUL-terminated UTF-8; error points to capacity writable bytes.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_open(
    path: *const c_char,
    application: *const c_char,
    recording: *const c_char,
    port: u16,
    error: *mut c_char,
    capacity: usize,
) -> *mut IRRecording {
    let mut output = std::ptr::null_mut();
    boundary(error, capacity, || {
        let mut sinks: Vec<Box<dyn re_sdk::sink::LogSink>> = vec![Box::new(
            re_sdk::sink::FileSink::new(unsafe { string(path) }?).map_err(|e| e.to_string())?,
        )];
        if port != 0 {
            let options = re_sdk::ServerOptions {
                playback_behavior: re_sdk::PlaybackBehavior::NewestFirst,
                memory_limit: re_sdk::MemoryLimit::from_bytes(16 * 1024 * 1024),
                cors_allowed_origins: Vec::new(),
            };
            sinks.push(Box::new(
                re_sdk::grpc_server::GrpcServerSink::new("0.0.0.0", port, options)
                    .map_err(|e| e.to_string())?,
            ));
        }
        let rec = RecordingStreamBuilder::new(
            re_sdk::ApplicationId::try_new(unsafe { string(application) }?)
                .map_err(|e| e.to_string())?,
        )
        .recording_id(unsafe { string(recording) }?.to_owned())
        .enabled(true)
        .batcher_config(re_sdk::log::ChunkBatcherConfig {
            flush_tick: Duration::from_millis(100),
            ..Default::default()
        })
        .set_sinks(sinks)
        .map_err(|e| e.to_string())?;
        output = Box::into_raw(Box::new(IRRecording {
            recording: rec,
            depth: std::ptr::null_mut(),
            resolution: (0, 0),
            annotated: false,
        }));
        Ok(())
    });
    output
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_scalar(
    handle: *mut IRRecording,
    path: *const c_char,
    time: i64,
    source: i64,
    value: f64,
    error: *mut c_char,
    capacity: usize,
) -> i32 {
    boundary(error, capacity, || {
        let (c, p) = unsafe { context(handle, path, time, source) }?;
        c.log(p, &ar::Scalars::new([value]))
            .map_err(|e| e.to_string())
    })
}
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_video(
    handle: *mut IRRecording,
    path: *const c_char,
    time: i64,
    source: i64,
    data: *const u8,
    len: usize,
    keyframe: u8,
    error: *mut c_char,
    capacity: usize,
) -> i32 {
    boundary(error, capacity, || {
        let (c, p) = unsafe { context(handle, path, time, source) }?;
        let data = ar::VideoStream::new(co::VideoCodec::H264)
            .with_sample(unsafe { bytes(data, len) }?)
            .with_is_keyframe(keyframe != 0);
        c.recording.log(p, &data).map_err(|e| e.to_string())?;
        Ok(())
    })
}
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_depth(
    handle: *mut IRRecording,
    path: *const c_char,
    time: i64,
    source: i64,
    data: *const u8,
    len: usize,
    width: u32,
    height: u32,
    stride: u32,
    error: *mut c_char,
    capacity: usize,
) -> i32 {
    boundary(error, capacity, || {
        let (c, p) = unsafe { context(handle, path, time, source) }?;
        if data.is_null()
            || width == 0
            || height == 0
            || width > stride / 2
            || stride as u64 * height as u64 > len as u64
        {
            return Err("Invalid depth dimensions".into());
        }
        if c.resolution != (width, height) {
            unsafe {
                depth_free(c.depth);
                c.depth = depth_new(width, height);
            }
            if c.depth.is_null() {
                return Err("AV1 initialization failed".into());
            }
            c.resolution = (width, height);
            c.recording
                .log_static(
                    p,
                    &DynamicArchetype::new("rerun.archetypes.DepthVideoStream")
                        .with_component::<co::VideoCodec>("codec", [co::VideoCodec::AV1])
                        .with_component::<co::DepthMeter>("meter", [125.0f32]),
                )
                .map_err(|e| e.to_string())?;
        }
        let mut size = 0;
        let packet = unsafe { depth_encode(c.depth, data, stride, &mut size) };
        c.log(
            p,
            &DynamicArchetype::new("rerun.archetypes.DepthVideoStream")
                .with_component::<co::VideoSample>("sample", [unsafe { bytes(packet, size) }?]),
        )
        .map_err(|e| e.to_string())
    })
}
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_confidence(
    handle: *mut IRRecording,
    path: *const c_char,
    time: i64,
    source: i64,
    data: *const u8,
    len: usize,
    width: u32,
    height: u32,
    error: *mut c_char,
    capacity: usize,
) -> i32 {
    boundary(error, capacity, || {
        let (c, p) = unsafe { context(handle, path, time, source) }?;
        if u64::from(width) * u64::from(height) != len as u64 {
            return Err("Invalid confidence dimensions".into());
        }
        if !c.annotated {
            c.recording
                .log_static(
                    p,
                    &ar::AnnotationContext::new([
                        (0, "Low", dt::Rgba32::from_rgb(236, 77, 64)),
                        (1, "Medium", dt::Rgba32::from_rgb(255, 203, 74)),
                        (2, "High", dt::Rgba32::from_rgb(51, 187, 152)),
                    ]),
                )
                .map_err(|e| e.to_string())?;
            c.annotated = true;
        }
        let mut png = Vec::new();
        let mut encoder = png::Encoder::new(&mut png, width, height);
        encoder.set_compression(png::Compression::Fast);
        encoder
            .write_header()
            .map_err(|e| e.to_string())?
            .write_image_data(&unsafe { bytes(data, len) }?)
            .map_err(|e| e.to_string())?;
        c.log(
            p,
            &DynamicArchetype::new("rerun.archetypes.EncodedSegmentationImage")
                .with_component::<co::Blob>("blob", [png])
                .with_component::<co::MediaType>("media_type", ["image/png"]),
        )
        .map_err(|e| e.to_string())
    })
}
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_transform(
    handle: *mut IRRecording,
    path: *const c_char,
    time: i64,
    source: i64,
    translation: *const f32,
    quaternion: *const f32,
    error: *mut c_char,
    capacity: usize,
) -> i32 {
    boundary(error, capacity, || {
        let (c, p) = unsafe { context(handle, path, time, source) }?;
        if translation.is_null() || quaternion.is_null() {
            return Err("Missing transform".into());
        }
        let t: [f32; 3] = unsafe { std::slice::from_raw_parts(translation, 3) }
            .try_into()
            .unwrap();
        let q: [f32; 4] = unsafe { std::slice::from_raw_parts(quaternion, 4) }
            .try_into()
            .unwrap();
        c.log(
            p,
            &ar::Transform3D::from_translation_rotation(t, dt::Quaternion::from_xyzw(q)),
        )
        .map_err(|e| e.to_string())
    })
}
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_pinhole(
    handle: *mut IRRecording,
    path: *const c_char,
    time: i64,
    source: i64,
    fx: f32,
    fy: f32,
    cx: f32,
    cy: f32,
    width: u32,
    height: u32,
    error: *mut c_char,
    capacity: usize,
) -> i32 {
    boundary(error, capacity, || {
        let (c, p) = unsafe { context(handle, path, time, source) }?;
        let data = ar::Pinhole::new([[fx, 0.0, 0.0], [0.0, fy, 0.0], [cx, cy, 1.0]])
            .with_resolution([width as f32, height as f32])
            .with_camera_xyz(co::ViewCoordinates::RUB)
            .with_image_plane_distance(0.3);
        c.recording.log(p, &data).map_err(|e| e.to_string())?;
        Ok(())
    })
}
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_world(
    handle: *mut IRRecording,
    path: *const c_char,
    error: *mut c_char,
    capacity: usize,
) -> i32 {
    boundary(error, capacity, || {
        let c = unsafe { handle.as_ref() }.ok_or("Recording is closed")?;
        let path = unsafe { string(path) }?;
        let data = ar::ViewCoordinates::new(co::ViewCoordinates::RIGHT_HAND_Y_UP);
        c.recording
            .log_static(path, &data)
            .map_err(|e| e.to_string())?;
        Ok(())
    })
}
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_flush(
    handle: *mut IRRecording,
    error: *mut c_char,
    capacity: usize,
) -> i32 {
    boundary(error, capacity, || {
        let c = unsafe { handle.as_ref() }.ok_or("Recording is closed")?;
        c.recording
            .flush_with_timeout(Duration::from_secs(5))
            .map_err(|e| e.to_string())
    })
}
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_close(
    handle: *mut IRRecording,
    error: *mut c_char,
    capacity: usize,
) -> i32 {
    boundary(error, capacity, || {
        if handle.is_null() {
            return Ok(());
        }
        let c = unsafe { Box::from_raw(handle) };
        c.recording
            .flush_with_timeout(Duration::from_secs(5))
            .map_err(|e| e.to_string())
    })
}

/// Log a diagnostic event on the same source and session timelines as capture data.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_text(
    handle: *mut IRRecording,
    path: *const c_char,
    time: i64,
    source: i64,
    text: *const c_char,
    level: *const c_char,
    error: *mut c_char,
    capacity: usize,
) -> i32 {
    boundary(error, capacity, || {
        let (context, path) = unsafe { context(handle, path, time, source) }?;
        let message = ar::TextLog::new(unsafe { string(text) }?.to_owned())
            .with_level(unsafe { string(level) }?.to_owned());
        context
            .log(path, &message)
            .map_err(|error| error.to_string())
    })
}
