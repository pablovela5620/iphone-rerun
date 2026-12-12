use re_sdk::{RecordingStream, RecordingStreamBuilder, TimeCell};
use re_sdk_types::{archetypes as ar, components as co, datatypes as dt};
use re_types_core::DynamicArchetype;
use std::ffi::{CStr, c_char, c_void};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::time::Duration;

unsafe extern "C" {
    fn depth_new(w: u32, h: u32) -> *mut c_void;
    fn depth_free(d: *mut c_void);
    fn depth_encode(d: *mut c_void, src: *const u8, stride: u32, size: *mut usize) -> *const u8;
}

type Res<T> = std::result::Result<T, Box<dyn std::error::Error>>;

pub struct IRRecording { rec: RecordingStream, depth: *mut c_void, resolution: (u32, u32), annotated: bool }
impl Drop for IRRecording { fn drop(&mut self) { unsafe { depth_free(self.depth); } } }

unsafe fn cstr<'a>(p: *const c_char) -> Res<&'a str> {
    if p.is_null() { return Err("Missing string".into()); }
    Ok(unsafe { CStr::from_ptr(p) }.to_str()?)
}

fn boundary(err: *mut c_char, cap: usize, f: impl FnOnce() -> Res<()>) -> i32 {
    match catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| Err("Rerun bridge panic".into())) {
        Ok(()) => 0,
        Err(e) => {
            if !err.is_null() && cap > 0 {
                let m = e.to_string();
                let n = m.len().min(cap - 1);
                unsafe { std::ptr::copy_nonoverlapping(m.as_ptr(), err.cast(), n); *err.add(n) = 0; }
            }
            -1
        }
    }
}

unsafe fn bytes(p: *const u8, len: usize) -> Res<Vec<u8>> {
    if p.is_null() || len == 0 { return Err("Empty image/video data".into()); }
    Ok(unsafe { std::slice::from_raw_parts(p, len) }.to_vec())
}

fn with_ctx(h: *mut IRRecording, path: *const c_char, time: i64, source: i64, err: *mut c_char, cap: usize, f: impl FnOnce(&mut IRRecording, &str) -> Res<()>) -> i32 {
    boundary(err, cap, || {
        let c = unsafe { h.as_mut() }.ok_or("Recording is closed")?;
        let p = unsafe { cstr(path) }?;
        c.rec.set_time("video", TimeCell::from_duration_nanos(time));
        c.rec.set_time("source", TimeCell::from_duration_nanos(source));
        f(c, p)
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_open(path: *const c_char, app: *const c_char, recording: *const c_char, port: u16, err: *mut c_char, cap: usize) -> *mut IRRecording {
    let mut out = std::ptr::null_mut();
    boundary(err, cap, || {
        let mut sinks: Vec<Box<dyn re_sdk::sink::LogSink>> = vec![Box::new(re_sdk::sink::FileSink::new(unsafe { cstr(path) }?)?)];
        if port != 0 {
            let opts = re_sdk::ServerOptions { playback_behavior: re_sdk::PlaybackBehavior::NewestFirst, memory_limit: re_sdk::MemoryLimit::from_bytes(16 << 20), cors_allowed_origins: Vec::new() };
            sinks.push(Box::new(re_sdk::grpc_server::GrpcServerSink::new("0.0.0.0", port, opts)?));
        }
        let rec = RecordingStreamBuilder::new(re_sdk::ApplicationId::try_new(unsafe { cstr(app) }?)?)
            .recording_id(unsafe { cstr(recording) }?.to_owned()).enabled(true)
            .batcher_config(re_sdk::log::ChunkBatcherConfig { flush_tick: Duration::from_millis(100), ..Default::default() })
            .set_sinks(sinks)?;
        out = Box::into_raw(Box::new(IRRecording { rec, depth: std::ptr::null_mut(), resolution: (0, 0), annotated: false }));
        Ok(())
    });
    out
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_scalar(h: *mut IRRecording, p: *const c_char, t: i64, s: i64, v: f64, e: *mut c_char, n: usize) -> i32 {
    with_ctx(h, p, t, s, e, n, |c, p| { c.rec.log(p, &ar::Scalars::new([v]))?; Ok(()) })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_video(h: *mut IRRecording, p: *const c_char, t: i64, s: i64, data: *const u8, len: usize, kf: u8, e: *mut c_char, n: usize) -> i32 {
    with_ctx(h, p, t, s, e, n, |c, p| {
        c.rec.log(p, &ar::VideoStream::new(co::VideoCodec::H264).with_sample(unsafe { bytes(data, len) }?).with_is_keyframe(kf != 0))?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_depth(h: *mut IRRecording, p: *const c_char, t: i64, s: i64, data: *const u8, len: usize, w: u32, ht: u32, stride: u32, e: *mut c_char, n: usize) -> i32 {
    with_ctx(h, p, t, s, e, n, |c, p| {
        if data.is_null() || w == 0 || ht == 0 || w > stride / 2 || stride as u64 * ht as u64 > len as u64 { return Err("Invalid depth dimensions".into()); }
        if c.depth.is_null() || c.resolution != (w, ht) {
            // Allocate replacement before freeing the old encoder so failure never leaves a null pointer with a cached resolution.
            let next = unsafe { depth_new(w, ht) };
            if next.is_null() { return Err("AV1 initialization failed".into()); }
            unsafe { depth_free(c.depth); }
            c.depth = next;
            c.resolution = (w, ht);
            c.rec.log_static(p, &DynamicArchetype::new("rerun.archetypes.DepthVideoStream")
                .with_component::<co::VideoCodec>("codec", [co::VideoCodec::AV1]).with_component::<co::DepthMeter>("meter", [125.0f32]))?;
        }
        let mut size = 0;
        let pkt = unsafe { depth_encode(c.depth, data, stride, &mut size) };
        c.rec.log(p, &DynamicArchetype::new("rerun.archetypes.DepthVideoStream").with_component::<co::VideoSample>("sample", [unsafe { bytes(pkt, size) }?]))?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_confidence(h: *mut IRRecording, p: *const c_char, t: i64, s: i64, data: *const u8, len: usize, w: u32, ht: u32, e: *mut c_char, n: usize) -> i32 {
    with_ctx(h, p, t, s, e, n, |c, p| {
        if u64::from(w) * u64::from(ht) != len as u64 { return Err("Invalid confidence dimensions".into()); }
        if !c.annotated {
            c.rec.log_static(p, &ar::AnnotationContext::new([(0, "Low", dt::Rgba32::from_rgb(236, 77, 64)), (1, "Medium", dt::Rgba32::from_rgb(255, 203, 74)), (2, "High", dt::Rgba32::from_rgb(51, 187, 152))]))?;
            c.annotated = true;
        }
        let mut png = Vec::new();
        let mut enc = png::Encoder::new(&mut png, w, ht);
        enc.set_compression(png::Compression::Fast);
        enc.write_header()?.write_image_data(&unsafe { bytes(data, len) }?)?;
        c.rec.log(p, &DynamicArchetype::new("rerun.archetypes.EncodedSegmentationImage").with_component::<co::Blob>("blob", [png]).with_component::<co::MediaType>("media_type", ["image/png"]))?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_transform(h: *mut IRRecording, p: *const c_char, t: i64, s: i64, tr: *const f32, q: *const f32, e: *mut c_char, n: usize) -> i32 {
    with_ctx(h, p, t, s, e, n, |c, p| {
        if tr.is_null() || q.is_null() { return Err("Missing transform".into()); }
        let tv: [f32; 3] = unsafe { std::slice::from_raw_parts(tr, 3) }.try_into()?;
        let qv: [f32; 4] = unsafe { std::slice::from_raw_parts(q, 4) }.try_into()?;
        c.rec.log(p, &ar::Transform3D::from_translation_rotation(tv, dt::Quaternion::from_xyzw(qv)))?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_pinhole(h: *mut IRRecording, p: *const c_char, t: i64, s: i64, fx: f32, fy: f32, cx: f32, cy: f32, w: u32, ht: u32, e: *mut c_char, n: usize) -> i32 {
    with_ctx(h, p, t, s, e, n, |c, p| {
        let data = ar::Pinhole::new([[fx, 0.0, 0.0], [0.0, fy, 0.0], [cx, cy, 1.0]]).with_resolution([w as f32, ht as f32]).with_camera_xyz(co::ViewCoordinates::RUB).with_image_plane_distance(0.3);
        c.rec.log(p, &data)?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_world(h: *mut IRRecording, p: *const c_char, e: *mut c_char, n: usize) -> i32 {
    boundary(e, n, || {
        let c = unsafe { h.as_ref() }.ok_or("Recording is closed")?;
        c.rec.log_static(unsafe { cstr(p) }?, &ar::ViewCoordinates::new(co::ViewCoordinates::RIGHT_HAND_Y_UP))?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_log_text(h: *mut IRRecording, p: *const c_char, t: i64, s: i64, text: *const c_char, level: *const c_char, e: *mut c_char, n: usize) -> i32 {
    with_ctx(h, p, t, s, e, n, |c, p| {
        c.rec.log(p, &ar::TextLog::new(unsafe { cstr(text) }?.to_owned()).with_level(unsafe { cstr(level) }?.to_owned()))?;
        Ok(())
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_flush(h: *mut IRRecording, e: *mut c_char, n: usize) -> i32 {
    boundary(e, n, || { unsafe { h.as_ref() }.ok_or("Recording is closed")?.rec.flush_with_timeout(Duration::from_secs(5))?; Ok(()) })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn ir_close(h: *mut IRRecording, e: *mut c_char, n: usize) -> i32 {
    boundary(e, n, || { if !h.is_null() { unsafe { Box::from_raw(h) }.rec.flush_with_timeout(Duration::from_secs(5))?; } Ok(()) })
}
