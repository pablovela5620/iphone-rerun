//! Disposable transport: bounded enqueue, explicit cancellation, and IDR recovery.
use prost::Message;
use re_log_encoding::{ToTransport, rrd::Compression};
use re_protos::sdk_comms::v1alpha1::{
    WriteMessagesRequest, message_proxy_service_client::MessageProxyServiceClient,
};
use re_sdk::{RecordingStream, RecordingStreamBuilder, SizeBytes, log::LogMsg};
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, AtomicU64, Ordering},
};
use std::thread::JoinHandle;
use std::time::Duration;
use tokio::sync::{mpsc, watch};

const MAX_QUEUED_BYTES: u64 = 8 * 1024 * 1024;
#[derive(Default)]
pub struct Metrics {
    pub bytes: AtomicU64,
    pub dropped: AtomicU64,
    pub dropped_video_frames: AtomicU64,
    pub queued: AtomicU64,
    pub connected: AtomicU64,
    /// Zero: healthy; one: local SDK callback flush timed out and preview was disabled.
    pub error: AtomicU64,
}
pub struct Preview {
    pub recording: RecordingStream,
    pub metrics: Arc<Metrics>,
    generation: watch::Sender<u64>,
    emission_epoch: Arc<AtomicU64>,
    disabled: AtomicBool,
    video_epochs: Mutex<std::collections::HashMap<String, u64>>,
    shutdown: watch::Sender<bool>,
    thread: Option<JoinHandle<()>>,
}
struct Pending {
    generation: u64,
    size: u64,
    video_frames: u64,
    message: LogMsg,
}
fn reset(generation: &watch::Sender<u64>) {
    generation.send_modify(|v| *v = v.wrapping_add(1));
}
impl Preview {
    pub fn new(application: &str, recording_id: &str, uri: &str) -> Result<Self, String> {
        let url = uri
            .replace("rerun+http://", "http://")
            .replace("rerun+https://", "https://");
        let origin = url.strip_suffix("/proxy").unwrap_or(&url).to_owned();
        let endpoint = tonic::transport::Endpoint::from_shared(origin)
            .map_err(|e| e.to_string())?
            .connect_timeout(Duration::from_secs(2));
        let (tx, rx) = mpsc::channel::<Pending>(64);
        let (generation, _) = watch::channel(0u64);
        let (shutdown, shutdown_rx) = watch::channel(false);
        let metrics = Arc::new(Metrics::default());
        let emission_epoch = Arc::new(AtomicU64::new(0));
        let store_info = Arc::new(Mutex::new(
            std::collections::HashMap::<String, LogMsg>::new(),
        ));
        let recording = RecordingStreamBuilder::new(
            re_sdk::ApplicationId::try_new(application).map_err(|e| e.to_string())?,
        )
        .recording_id(recording_id.to_owned())
        .enabled(true)
        .send_properties(false)
        .batcher_config(re_sdk::log::ChunkBatcherConfig::LOW_LATENCY)
        .buffered()
        .map_err(|e| e.to_string())?;
        let callback_metrics = metrics.clone();
        let callback_generation = generation.clone();
        let callback_info = store_info.clone();
        let callback_epoch = emission_epoch.clone();
        recording.set_sink(Box::new(re_sdk::sink::CallbackSink::new(move |messages| {
            for message in messages {
                let bootstrap = match message {
                    LogMsg::SetStoreInfo(_) => true,
                    LogMsg::ArrowMsg(_, arrow) => {
                        !arrow.batch.schema().fields().iter().any(|field| {
                            field
                                .metadata()
                                .get("rerun:kind")
                                .is_some_and(|kind| kind == "index")
                        })
                    }
                    _ => false,
                };
                if bootstrap {
                    let key = match message {
                        LogMsg::SetStoreInfo(_) => "__store_info".to_owned(),
                        LogMsg::ArrowMsg(_, arrow) => re_sdk::log::Chunk::from_arrow_msg(arrow)
                            .map(|chunk| {
                                format!(
                                    "{}:{:?}",
                                    chunk.entity_path(),
                                    arrow
                                        .batch
                                        .schema()
                                        .fields()
                                        .iter()
                                        .map(|field| field.name())
                                        .collect::<Vec<_>>()
                                )
                            })
                            .unwrap_or_default(),
                        _ => String::new(),
                    };
                    let mut cache = callback_info.lock().unwrap();
                    if (cache.len() < 64 || cache.contains_key(&key))
                        && message.total_size_bytes() < 64 * 1024
                    {
                        cache.insert(key, message.clone());
                    }
                }
                let video_frames = match message {
                    LogMsg::ArrowMsg(_, arrow)
                        if arrow
                            .batch
                            .schema()
                            .fields()
                            .iter()
                            .any(|field| field.name().contains("VideoStream:sample")) =>
                    {
                        arrow.batch.num_rows() as u64
                    }
                    _ => 0,
                };
                let size = message.total_size_bytes();
                let current = callback_metrics.queued.fetch_add(size, Ordering::Relaxed);
                if current + size > MAX_QUEUED_BYTES {
                    callback_metrics.queued.fetch_sub(size, Ordering::Relaxed);
                    callback_metrics.dropped.fetch_add(1, Ordering::Relaxed);
                    callback_metrics
                        .dropped_video_frames
                        .fetch_add(video_frames, Ordering::Relaxed);
                    reset(&callback_generation);
                    continue;
                }
                let value = Pending {
                    generation: callback_epoch.load(Ordering::Acquire),
                    size,
                    video_frames,
                    message: message.clone(),
                };
                if tx.try_send(value).is_err() {
                    callback_metrics.queued.fetch_sub(size, Ordering::Relaxed);
                    callback_metrics.dropped.fetch_add(1, Ordering::Relaxed);
                    callback_metrics
                        .dropped_video_frames
                        .fetch_add(video_frames, Ordering::Relaxed);
                    reset(&callback_generation);
                }
            }
        })));
        let worker_metrics = metrics.clone();
        let worker_generation = generation.clone();
        let thread = std::thread::Builder::new()
            .name("rerun-preview".into())
            .spawn(move || {
                let runtime = tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                    .expect("preview runtime");
                runtime.block_on(run(
                    endpoint,
                    rx,
                    shutdown_rx,
                    worker_generation,
                    worker_metrics,
                    store_info,
                ));
            })
            .map_err(|e| e.to_string())?;
        Ok(Self {
            recording,
            metrics,
            generation,
            emission_epoch,
            disabled: AtomicBool::new(false),
            video_epochs: Mutex::new(Default::default()),
            shutdown,
            thread: Some(thread),
        })
    }
    /// The owner serializes calls. Each epoch remains fixed until the local callback is drained.
    /// This flush never waits for network IO: CallbackSink only performs bounded try_send.
    pub fn log(
        &self,
        path: &str,
        data: &impl re_sdk::AsComponents,
        video_keyframe: Option<bool>,
        is_static: bool,
    ) {
        if self.disabled.load(Ordering::Relaxed) {
            if video_keyframe.is_some() {
                self.metrics
                    .dropped_video_frames
                    .fetch_add(1, Ordering::Relaxed);
            }
            return;
        }
        let epoch = *self.generation.borrow();
        if let Some(keyframe) = video_keyframe {
            let mut epochs = self.video_epochs.lock().unwrap();
            if keyframe {
                epochs.insert(path.to_owned(), epoch);
            }
            if epochs.get(path) != Some(&epoch) {
                self.metrics
                    .dropped_video_frames
                    .fetch_add(1, Ordering::Relaxed);
                return;
            }
        }
        self.emission_epoch.store(epoch, Ordering::Release);
        let result = if is_static {
            self.recording.log_static(path, data)
        } else {
            self.recording.log(path, data)
        };
        if result.is_err() {
            self.metrics.dropped.fetch_add(1, Ordering::Relaxed);
            if video_keyframe.is_some() {
                self.metrics
                    .dropped_video_frames
                    .fetch_add(1, Ordering::Relaxed);
            }
            reset(&self.generation);
        }
        if self
            .recording
            .flush_with_timeout(Duration::from_millis(250))
            .is_err()
        {
            // Never overwrite the emission epoch while an old batch can still reach the callback.
            self.disabled.store(true, Ordering::Relaxed);
            self.metrics.error.store(1, Ordering::Relaxed);
            self.shutdown.send_replace(true);
        }
    }
}
impl Drop for Preview {
    fn drop(&mut self) {
        self.shutdown.send_replace(true);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}
async fn run(
    endpoint: tonic::transport::Endpoint,
    rx: mpsc::Receiver<Pending>,
    mut shutdown: watch::Receiver<bool>,
    generation: watch::Sender<u64>,
    metrics: Arc<Metrics>,
    store_info: Arc<Mutex<std::collections::HashMap<String, LogMsg>>>,
) {
    let rx = Arc::new(tokio::sync::Mutex::new(rx));
    loop {
        if *shutdown.borrow() {
            break;
        }
        let channel = tokio::select! {
            _ = shutdown.changed() => break,
            result = endpoint.connect() => match result { Ok(channel) => channel, Err(_) => {
                tokio::select! { _ = shutdown.changed() => break, _ = tokio::time::sleep(Duration::from_millis(250)) => {} }
                continue;
            } }
        };
        // Drain before publishing the new epoch: a fresh IDR must never be admitted
        // into the new epoch and then discarded as disconnected backlog.
        for _ in 0..64 {
            let Ok(pending) = rx.lock().await.try_recv() else {
                break;
            };
            metrics.queued.fetch_sub(pending.size, Ordering::Relaxed);
            metrics.dropped.fetch_add(1, Ordering::Relaxed);
            metrics
                .dropped_video_frames
                .fetch_add(pending.video_frames, Ordering::Relaxed);
        }
        let mut changes = generation.subscribe();
        reset(&generation);
        let epoch = *changes.borrow_and_update();
        metrics.connected.store(1, Ordering::Relaxed);
        let mut info = store_info
            .lock()
            .unwrap()
            .iter()
            .map(|(key, value)| (key.clone(), value.clone()))
            .collect::<Vec<_>>();
        info.sort_by_key(|(key, _)| if key == "__store_info" { 0 } else { 1 });
        let stream_metrics = metrics.clone();
        let stream_rx = rx.clone();
        let stream_generation = generation.clone();
        let stream = async_stream::stream! {
            for (_,info) in info { if let Ok(message) = info.to_transport(Compression::LZ4) {
                yield WriteMessagesRequest { log_msg: Some(message.into()) };
            } }
            while let Some(pending) = stream_rx.lock().await.recv().await {
                stream_metrics.queued.fetch_sub(pending.size, Ordering::Relaxed);
                if pending.generation != epoch { stream_metrics.dropped.fetch_add(1, Ordering::Relaxed); stream_metrics.dropped_video_frames.fetch_add(pending.video_frames, Ordering::Relaxed); continue; }
                if let Ok(message) = pending.message.to_transport(Compression::LZ4) {
                    let request = WriteMessagesRequest { log_msg: Some(message.into()) };
                    stream_metrics.bytes.fetch_add(request.encoded_len() as u64 + 5, Ordering::Relaxed);
                    yield request;
                } else { stream_metrics.dropped.fetch_add(1, Ordering::Relaxed); stream_metrics.dropped_video_frames.fetch_add(pending.video_frames, Ordering::Relaxed); reset(&stream_generation); break; }
            }
        };
        let mut client = MessageProxyServiceClient::new(channel);
        tokio::select! {
            _ = shutdown.changed() => break,
            _ = changes.changed() => {},
            _ = client.write_messages(stream) => { reset(&generation); },
        }
        metrics.connected.store(0, Ordering::Relaxed);
    }
    metrics.connected.store(0, Ordering::Relaxed);
}
