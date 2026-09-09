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
            std::ptr::null(),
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

#[test]
fn unreachable_preview_does_not_block_archive_or_close() {
    use std::time::{Duration, Instant};
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("offline.rrd");
    let cpath = CString::new(path.to_str().unwrap()).unwrap();
    let mut error = [0i8; 1024];
    let start = Instant::now();
    unsafe {
        let handle = ir_open(
            cpath.as_ptr(),
            c"iphone-rerun".as_ptr(),
            c"offline-test".as_ptr(),
            c"http://127.0.0.1:1".as_ptr(),
            error.as_mut_ptr(),
            error.len(),
        );
        assert!(
            !handle.is_null(),
            "{}",
            std::ffi::CStr::from_ptr(error.as_ptr()).to_string_lossy()
        );
        for time in 0..10_000 {
            assert_eq!(
                ir_log_scalar(
                    handle,
                    c"imu/test/accel/x".as_ptr(),
                    time,
                    time + 100,
                    9.81,
                    error.as_mut_ptr(),
                    error.len()
                ),
                0
            );
        }
        assert_eq!(ir_close(handle, error.as_mut_ptr(), error.len()), 0);
    }
    assert!(start.elapsed() < Duration::from_secs(5));
    assert_eq!(scalar_rows(&path), 10_000);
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
fn silent_peer_cannot_hold_close_open() {
    use std::net::TcpListener;
    use std::time::{Duration, Instant};
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let endpoint = CString::new(format!("http://{}", listener.local_addr().unwrap())).unwrap();
    let (release, wait) = std::sync::mpsc::channel();
    let peer = std::thread::spawn(move || {
        let (_socket, _) = listener.accept().unwrap();
        let _ = wait.recv_timeout(Duration::from_secs(5));
    });
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("silent.rrd");
    let cpath = CString::new(path.to_str().unwrap()).unwrap();
    let mut error = [0i8; 1024];
    unsafe {
        let handle = ir_open(
            cpath.as_ptr(),
            c"iphone-rerun".as_ptr(),
            c"silent-test".as_ptr(),
            endpoint.as_ptr(),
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
        std::thread::sleep(Duration::from_millis(100));
        let start = Instant::now();
        assert_eq!(ir_close(handle, error.as_mut_ptr(), error.len()), 0);
        assert!(start.elapsed() < Duration::from_secs(1));
    }
    let _ = release.send(());
    peer.join().unwrap();
    assert_eq!(scalar_rows(&path), 1000);
}

#[test]
#[ignore = "requires an isolated official Rerun message proxy"]
fn samples_round_trip_through_official_proxy() {
    use re_log_encoding::ToApplication;
    use re_protos::sdk_comms::v1alpha1::{
        ReadMessagesRequest, message_proxy_service_client::MessageProxyServiceClient,
    };
    let endpoint = std::env::var("RERUN_BRIDGE_TEST_PROXY").expect("isolated proxy URL");
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("wire.rrd");
    let cpath = CString::new(path.to_str().unwrap()).unwrap();
    let url = CString::new(endpoint.clone()).unwrap();
    let mut error = [0i8; 1024];
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    unsafe {
        let handle = ir_open(
            cpath.as_ptr(),
            c"iphone-rerun".as_ptr(),
            c"official-proxy-test".as_ptr(),
            url.as_ptr(),
            error.as_mut_ptr(),
            error.len(),
        );
        assert!(!handle.is_null());
        // Initial connection may discard the pre-connect preview queue; wait for its ready flag.
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        let mut stats = iphone_rerun_bridge::IRStats::default();
        loop {
            iphone_rerun_bridge::ir_stats(handle, &mut stats);
            if stats.preview_connected == 1 {
                break;
            }
            assert!(
                std::time::Instant::now() < deadline,
                "preview did not connect"
            );
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        for time in 0..10 {
            assert_eq!(
                ir_log_scalar(
                    handle,
                    c"imu/wire/accel/x".as_ptr(),
                    time,
                    time + 100,
                    9.81,
                    error.as_mut_ptr(),
                    error.len()
                ),
                0
            );
        }
        let rows = runtime.block_on(async {
            let channel = tonic::transport::Endpoint::from_shared(endpoint)
                .unwrap()
                .connect()
                .await
                .unwrap();
            let mut client = MessageProxyServiceClient::new(channel);
            let mut stream = client
                .read_messages(ReadMessagesRequest {})
                .await
                .unwrap()
                .into_inner();
            let mut cache = re_log_encoding::CachingApplicationIdInjector::default();
            let mut rows = 0;
            tokio::time::timeout(std::time::Duration::from_secs(5), async {
                while rows < 10 {
                    let response = stream.message().await.unwrap().unwrap();
                    let message = response
                        .log_msg
                        .unwrap()
                        .to_application((&mut cache, None))
                        .unwrap();
                    if let re_sdk::log::LogMsg::ArrowMsg(store_id, arrow) = message {
                        if arrow
                            .batch
                            .schema()
                            .fields()
                            .iter()
                            .any(|field| field.name().contains("Scalars"))
                        {
                            assert_eq!(
                                store_id.recording_id().to_string(),
                                "official-proxy-test-preview"
                            );
                            rows += arrow.batch.num_rows();
                        }
                    }
                }
            })
            .await
            .expect("preview scalar rows did not arrive");
            rows
        });
        assert_eq!(rows, 10);
        assert_eq!(ir_close(handle, error.as_mut_ptr(), error.len()), 0);
    }
    assert_eq!(scalar_rows(&path), 10);
    let input = std::io::BufReader::new(std::fs::File::open(&path).unwrap());
    let mut archive_batches = 0;
    for message in re_log_encoding::rrd::DecoderApp::decode_eager(input).unwrap() {
        if let re_sdk::log::LogMsg::ArrowMsg(store_id, _) = message.unwrap() {
            assert_eq!(store_id.recording_id().to_string(), "official-proxy-test");
            archive_batches += 1;
        }
    }
    assert!(archive_batches > 0);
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
            std::ptr::null(),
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
            std::ptr::null(),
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
