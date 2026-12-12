use iphone_rerun_bridge::{ir_close, ir_log_scalar, ir_open};
use std::ffi::CString;
#[test]
fn archive_is_finalized_through_the_public_c_boundary() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("capture.rrd");
    let cpath = CString::new(path.to_str().unwrap()).unwrap();
    let app = c"iphone-rerun";
    let recording = c"bridge-public-boundary-test";
    let mut error = [0i8; 1024];
    unsafe {
        let handle = ir_open(
            cpath.as_ptr(),
            app.as_ptr(),
            recording.as_ptr(),
            0,
            error.as_mut_ptr(),
            error.len(),
        );
        assert!(!handle.is_null());
        assert_eq!(
            ir_log_scalar(
                handle,
                c"imu/test/accel/x".as_ptr(),
                1_000_000_000,
                123_000_000_000,
                9.81,
                error.as_mut_ptr(),
                error.len()
            ),
            0
        );
        assert_eq!(ir_close(handle, error.as_mut_ptr(), error.len()), 0);
    }
    assert_eq!(scalar_rows(&path), 1);
    let contents = std::fs::read(path).unwrap();
    assert!(contents.starts_with(b"RRF2"));
    assert!(contents.len() > 100);
}

fn scalar_rows(path: &std::path::Path) -> usize {
    use re_sdk::log::LogMsg;
    let input = std::io::BufReader::new(std::fs::File::open(path).unwrap());
    re_log_encoding::rrd::DecoderApp::decode_eager(input)
        .unwrap()
        .map(|message| match message.unwrap() {
            LogMsg::ArrowMsg(_, arrow) => {
                if arrow
                    .batch
                    .schema()
                    .fields()
                    .iter()
                    .any(|field| field.name().contains("Scalars"))
                {
                    arrow.batch.num_rows()
                } else {
                    0
                }
            }
            _ => 0,
        })
        .sum()
}
#[test]
fn archive_reaches_disk_while_capture_is_open() {
    use std::time::{Duration, Instant};
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("incremental.rrd");
    let cpath = CString::new(path.to_str().unwrap()).unwrap();
    let mut error = [0i8; 1024];
    unsafe {
        let handle = ir_open(
            cpath.as_ptr(),
            c"iphone-rerun".as_ptr(),
            c"incremental-test".as_ptr(),
            0,
            error.as_mut_ptr(),
            error.len(),
        );
        assert!(!handle.is_null());
        for time in 0..1000 {
            assert_eq!(
                ir_log_scalar(
                    handle,
                    c"imu/test/accel/x".as_ptr(),
                    time,
                    time,
                    9.81,
                    error.as_mut_ptr(),
                    error.len()
                ),
                0
            );
        }
        // No explicit flush or close: the archive's normal batch timer must reach disk.
        let deadline = Instant::now() + Duration::from_secs(3);
        while std::fs::metadata(&path).unwrap().len() < 10_000 {
            assert!(
                Instant::now() < deadline,
                "archive remained buffered while open"
            );
            std::thread::sleep(Duration::from_millis(25));
        }
        assert_eq!(scalar_rows(&path), 1000);
        assert_eq!(ir_close(handle, error.as_mut_ptr(), error.len()), 0);
    }
}

#[test]
fn capture_error_text_survives_rrd_readback() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("error.rrd");
    let cpath = CString::new(path.to_str().unwrap()).unwrap();
    let mut error = [0i8; 1024];
    unsafe {
        let handle = ir_open(
            cpath.as_ptr(),
            c"iphone-rerun".as_ptr(),
            c"error-text-test".as_ptr(),
            0,
            error.as_mut_ptr(),
            error.len(),
        );
        assert!(!handle.is_null());
        assert_eq!(
            iphone_rerun_bridge::ir_log_text(
                handle,
                c"node/recording_statistics/errors".as_ptr(),
                200,
                100,
                c"Preview disabled; archive continues".as_ptr(),
                c"ERROR".as_ptr(),
                error.as_mut_ptr(),
                error.len()
            ),
            0
        );
        assert_eq!(ir_close(handle, error.as_mut_ptr(), error.len()), 0);
    }
    let input = std::io::BufReader::new(std::fs::File::open(path).unwrap());
    let mut texts = Vec::new();
    for message in re_log_encoding::rrd::DecoderApp::decode_eager(input).unwrap() {
        if let re_sdk::log::LogMsg::ArrowMsg(_, arrow) = message.unwrap() {
            for (field, column) in arrow
                .batch
                .schema()
                .fields()
                .iter()
                .zip(arrow.batch.columns())
            {
                if field.name().contains("TextLog:text") {
                    use re_sdk::external::arrow::array::{ListArray, StringArray};
                    let lists = column.as_any().downcast_ref::<ListArray>().unwrap();
                    let values = lists
                        .values()
                        .as_any()
                        .downcast_ref::<StringArray>()
                        .unwrap();
                    texts.extend(values.iter().map(|value| value.unwrap().to_owned()));
                }
            }
        }
    }
    assert_eq!(texts, ["Preview disabled; archive continues"]);
}

#[test]
fn live_reader_can_connect_while_depth_and_confidence_reach_file() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("live.rrd");
    let file = CString::new(path.to_str().unwrap()).unwrap();
    let mut error = [0i8; 1024];
    let addr = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    unsafe {
        let handle = ir_open(
            file.as_ptr(),
            c"iphone-rerun".as_ptr(),
            c"capture".as_ptr(),
            addr.port(),
            error.as_mut_ptr(),
            error.len(),
        );
        assert!(!handle.is_null());
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
        let _reader = loop {
            if let Ok(reader) = std::net::TcpStream::connect(addr) {
                break reader;
            }
            assert!(std::time::Instant::now() < deadline);
            std::thread::sleep(std::time::Duration::from_millis(10));
        };
        let depth = [4u8; 64 * 64 * 2];
        let labels = [2u8; 64 * 64];
        assert_eq!(
            iphone_rerun_bridge::ir_log_depth(
                handle,
                c"pro/depth".as_ptr(),
                1,
                1,
                depth.as_ptr(),
                depth.len(),
                64,
                64,
                128,
                error.as_mut_ptr(),
                error.len()
            ),
            0
        );
        assert_eq!(
            iphone_rerun_bridge::ir_log_confidence(
                handle,
                c"pro/confidence".as_ptr(),
                1,
                1,
                labels.as_ptr(),
                labels.len(),
                64,
                64,
                error.as_mut_ptr(),
                error.len()
            ),
            0
        );
        assert_eq!(ir_close(handle, error.as_mut_ptr(), error.len()), 0);
    }
    let mut fields = Vec::new();
    for message in re_log_encoding::rrd::DecoderApp::decode_eager(std::io::BufReader::new(
        std::fs::File::open(path).unwrap(),
    ))
    .unwrap()
    {
        if let re_sdk::log::LogMsg::ArrowMsg(_, arrow) = message.unwrap() {
            fields.extend(
                arrow
                    .batch
                    .schema()
                    .fields()
                    .iter()
                    .map(|f| f.name().clone()),
            );
        }
    }
    for expected in [
        "DepthVideoStream:sample",
        "DepthVideoStream:codec",
        "DepthVideoStream:meter",
        "EncodedSegmentationImage:blob",
    ] {
        assert!(fields.iter().any(|f| f.contains(expected)), "{fields:?}");
    }
}
