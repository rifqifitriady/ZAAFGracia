//! Python plugin servers (C4b): a persistent gRPC client over a Unix domain
//! socket with an in-flight cap, a queue, a deadline, a circuit breaker and
//! output validation. The request path only spawns calls on the dedicated
//! `plugin-client` runtime and awaits them; nothing here blocks a Pingora
//! worker.

use std::future::Future;
use std::sync::OnceLock;

use tokio::runtime::{Builder, Handle, Runtime};

pub mod circuit;
pub mod client;
pub mod describe;
pub mod error;
pub mod gate;
pub mod output;
pub mod request;
pub mod socket;

/// Generated client for `gateway.plugin.v1` (`cargo run -p proto-gen`).
#[allow(clippy::all, clippy::pedantic, missing_docs)]
pub mod plugin_proto {
    include!("proto/gateway.plugin.v1.rs");
}

/// Name of the runtime's threads.
pub const RUNTIME_THREAD: &str = "plugin-client";

static RUNTIME: OnceLock<Runtime> = OnceLock::new();

/// The plugin client runtime: two worker threads named `plugin-client`,
/// created by the first caller (spec §9.1).
pub fn runtime() -> &'static Handle {
    RUNTIME
        .get_or_init(|| {
            Builder::new_multi_thread()
                .worker_threads(2)
                .thread_name(RUNTIME_THREAD)
                .enable_all()
                .build()
                .expect("the plugin client runtime starts")
        })
        .handle()
}

/// Runs `fut` on the plugin runtime and blocks the calling thread until it
/// finishes. Unlike `Handle::block_on` it is safe to call from a thread that
/// is itself inside another runtime (the future runs on a plugin worker).
///
/// Do not call it from a `plugin-client` worker thread: that would block one of
/// the runtime's two workers while it waits for work on the same runtime, and
/// two such calls could deadlock it.
///
/// # Panics
///
/// If `fut` panics, the result never arrives and this panics too, with the
/// message "the plugin runtime outlives the process", which hides the real
/// cause; the original panic is printed by the runtime's panic hook.
pub fn block_on<T: Send + 'static>(fut: impl Future<Output = T> + Send + 'static) -> T {
    let (tx, rx) = std::sync::mpsc::channel();
    runtime().spawn(async move {
        let _ = tx.send(fut.await);
    });
    rx.recv().expect("the plugin runtime outlives the process")
}
