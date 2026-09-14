//! Small owned-buffer C interface to the Rerun logging SDK.
use re_sdk::{RecordingStream, RecordingStreamBuilder, TimeCell};
use re_sdk_types::{archetypes as ar, components as co, datatypes as dt};
use std::ffi::{CStr, c_char};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::time::Duration;

mod preview;
pub struct IRRecording {
    recording: RecordingStream,
    preview: Option<preview::Preview>,
}
impl IRRecording {
    fn log(
        &self,
        path: &str,
        data: &impl re_sdk::AsComponents,
    ) -> std::result::Result<(), re_sdk::RecordingStreamError> {
        self.recording.log(path, data)?;
        if let Some(preview) = &self.preview {
            preview.log(path, data, None, false);
        }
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
) -> Result<(&'a IRRecording, &'a str)> {
    let context = unsafe { handle.as_ref() }.ok_or("Recording is closed")?;
    let path = unsafe { string(path) }?;
    context
        .recording
        .set_time("video", TimeCell::from_duration_nanos(time));
    context
        .recording
        .set_time("source", TimeCell::from_duration_nanos(source));
    if let Some(preview) = &context.preview {
        preview
            .recording
            .set_time("video", TimeCell::from_duration_nanos(time));
        preview
            .recording
            .set_time("source", TimeCell::from_duration_nanos(source));
    }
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
    preview: *const c_char,
    error: *mut c_char,
    capacity: usize,
) -> *mut IRRecording {
    let mut output = std::ptr::null_mut();
    boundary(error, capacity, || {
        let live = if preview.is_null() || unsafe { string(preview) }?.is_empty() {
            None
        } else {
            Some(preview::Preview::new(
                unsafe { string(application) }?,
                &format!("{}-preview", unsafe { string(recording) }?),
                unsafe { string(preview) }?,
            )?)
        };
        let rec = RecordingStreamBuilder::new(
            re_sdk::ApplicationId::try_new(unsafe { string(application) }?)
                .map_err(|e| e.to_string())?,
        )
        .recording_id(unsafe { string(recording) }?.to_owned())
        .enabled(true)
        .save(unsafe { string(path) }?)
        .map_err(|e| e.to_string())?;
        output = Box::into_raw(Box::new(IRRecording {
            recording: rec,
            preview: live,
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
        if let Some(preview) = &c.preview {
            preview.log(p, &data, Some(keyframe != 0), false);
        }
        Ok(())
    })
}
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_depth_png(
    handle: *mut IRRecording,
    path: *const c_char,
    time: i64,
    source: i64,
    data: *const u8,
    len: usize,
    error: *mut c_char,
    capacity: usize,
) -> i32 {
    boundary(error, capacity, || {
        let (c, p) = unsafe { context(handle, path, time, source) }?;
        c.log(
            p,
            &ar::EncodedDepthImage::new(unsafe { bytes(data, len) }?)
                .with_media_type("image/png")
                .with_meter(1000.0)
                .with_colormap(co::Colormap::Turbo)
                .with_depth_range([0.0, 5000.0]),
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
        c.log(
            p,
            &ar::SegmentationImage::new(
                unsafe { bytes(data, len) }?,
                co::ImageFormat::segmentation([width, height], dt::ChannelDatatype::U8),
            ),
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
        // The live view needs the latest calibration even after reconnect/backlog discard.
        // The archive retains the full timestamped calibration history.
        if let Some(preview) = &c.preview {
            preview.log(p, &data, None, true);
        }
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
        if let Some(preview) = &c.preview {
            preview.log(path, &data, None, true);
        }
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

#[repr(C)]
#[derive(Default)]
pub struct IRStats {
    pub preview_bytes: u64,
    pub preview_dropped: u64,
    pub preview_queued_bytes: u64,
    pub preview_connected: u64,
    pub preview_dropped_video_frames: u64,
    pub preview_error: u64,
}
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_stats(handle: *const IRRecording, output: *mut IRStats) {
    if let (Some(context), Some(output)) = (unsafe { handle.as_ref() }, unsafe { output.as_mut() })
    {
        *output = IRStats::default();
        if let Some(preview) = &context.preview {
            use std::sync::atomic::Ordering::Relaxed;
            output.preview_bytes = preview.metrics.bytes.load(Relaxed);
            output.preview_dropped = preview.metrics.dropped.load(Relaxed);
            output.preview_queued_bytes = preview.metrics.queued.load(Relaxed);
            output.preview_connected = preview.metrics.connected.load(Relaxed);
            output.preview_error = preview.metrics.error.load(Relaxed);
            output.preview_dropped_video_frames =
                preview.metrics.dropped_video_frames.load(Relaxed);
        }
    }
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
