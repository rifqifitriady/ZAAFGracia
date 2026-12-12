use std::io::Write;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{SyncSender, sync_channel};

use serde_json::Value;

/// Name of the writer thread; `gatewayd serve` treats a panic on it as fatal.
pub const ACCESS_LOG_THREAD: &str = "access-log";

/// One JSON line per request on stderr, written by a dedicated thread so the
/// request path never blocks on output. When the queue is full, entries are
/// dropped and counted instead of slowing traffic down.
#[derive(Clone)]
pub struct AccessLog {
    tx: SyncSender<String>,
    dropped: Arc<AtomicU64>,
}

impl AccessLog {
    pub fn start(capacity: usize) -> Self {
        let (tx, rx) = sync_channel::<String>(capacity);
        std::thread::Builder::new()
            .name(ACCESS_LOG_THREAD.into())
            .spawn(move || {
                for line in rx {
                    let mut err = std::io::stderr().lock();
                    let _ = writeln!(err, "{line}");
                }
            })
            .expect("spawn access log thread");
        Self {
            tx,
            dropped: Arc::new(AtomicU64::new(0)),
        }
    }

    pub fn record(&self, entry: &Value) {
        if self.tx.try_send(entry.to_string()).is_err() {
            self.dropped.fetch_add(1, Ordering::Relaxed);
        }
    }

    pub fn dropped(&self) -> u64 {
        self.dropped.load(Ordering::Relaxed)
    }
}
