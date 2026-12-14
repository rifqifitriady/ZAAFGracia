//! Background JWKS refresh for every JWT policy of a snapshot.
//!
//! One named thread runs a small tokio runtime. Each JWT policy has a task
//! that fetches its `jwks_url` over HTTPS through Pingora's client (OpenSSL,
//! certificate and hostname verification on, system trust store), parses it
//! and stores the keys in the policy's `JwksCache`. Requests only read that
//! cache: nothing on the request path waits for a fetch. A fetch is due when
//! nothing has been fetched yet, `refresh_seconds` have passed, or a token
//! named an unknown `kid`; one task per policy means concurrent triggers
//! collapse into one fetch. A failed fetch is retried after
//! `min(refresh_seconds, 5 s)` while the last good keys stay usable until
//! `max_stale_seconds`.

use std::net::SocketAddr;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use gateway_config::JwksUrl;
use gateway_policy::{JwksSource, KeySet, MAX_JWKS_BYTES};
use pingora::connectors::http::Connector;
use pingora::http::RequestHeader;
use pingora::protocols::ALPN;
use pingora::upstreams::peer::HttpPeer;
use serde_json::json;

use crate::events::{self, Level};

/// Name of the refresh thread.
pub const JWKS_REFRESH_THREAD: &str = "jwks-refresh";
/// How often each task checks whether a fetch is due.
const TICK: Duration = Duration::from_millis(250);
const FAILURE_RETRY: Duration = Duration::from_secs(5);
const CONNECT_TIMEOUT: Duration = Duration::from_secs(3);
const READ_TIMEOUT: Duration = Duration::from_secs(5);
/// Bound on one whole fetch: DNS, every address tried, TLS, request, body.
const FETCH_TIMEOUT: Duration = Duration::from_secs(10);

/// Handle to the refresh thread of one snapshot's policies. Dropping it, or
/// calling `stop`, ends the thread within one tick.
pub struct JwksRefresher {
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl JwksRefresher {
    /// Starts refreshing `sources` right away. Returns `None` when there is
    /// nothing to refresh.
    pub fn start(sources: Vec<JwksSource>) -> Option<Self> {
        if sources.is_empty() {
            return None;
        }
        let stop = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&stop);
        let thread = std::thread::Builder::new()
            .name(JWKS_REFRESH_THREAD.into())
            .spawn(move || run(sources, flag))
            .expect("spawn JWKS refresh thread");
        Some(Self {
            stop,
            thread: Some(thread),
        })
    }

    pub fn stop(mut self) {
        self.shutdown();
    }

    fn shutdown(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

impl Drop for JwksRefresher {
    fn drop(&mut self) {
        self.shutdown();
    }
}

fn run(sources: Vec<JwksSource>, stop: Arc<AtomicBool>) {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("build JWKS refresh runtime");
    runtime.block_on(async move {
        let connector = Arc::new(Connector::new(None));
        for source in sources {
            tokio::spawn(refresh_loop(
                source,
                Arc::clone(&connector),
                Arc::clone(&stop),
            ));
        }
        while !stop.load(Ordering::SeqCst) {
            tokio::time::sleep(TICK).await;
        }
    });
}

async fn refresh_loop(source: JwksSource, connector: Arc<Connector>, stop: Arc<AtomicBool>) {
    let mut next_attempt = Instant::now();
    while !stop.load(Ordering::SeqCst) {
        let now = Instant::now();
        if now >= next_attempt && source.cache.refresh_due(now) {
            // A panic inside one fetch ends that task only, not the thread.
            let fetch = tokio::spawn(fetch(Arc::clone(&connector), source.url.clone()));
            let outcome = bounded(fetch, FETCH_TIMEOUT).await;
            match outcome {
                Ok(keys) => {
                    let count = keys.len();
                    source.cache.store(keys, Instant::now());
                    log(
                        Level::Info,
                        "jwks_refreshed",
                        &source,
                        json!({ "keys": count }),
                    );
                }
                Err(reason) => {
                    next_attempt = Instant::now() + source.refresh.min(FAILURE_RETRY);
                    log(
                        Level::Warn,
                        "jwks_refresh_failed",
                        &source,
                        json!({ "reason": reason }),
                    );
                }
            }
            source.cache.clear_early_request();
        }
        tokio::time::sleep(TICK).await;
    }
}

/// Waits for `task` at most `limit`. A task that overruns is aborted:
/// dropping a `JoinHandle` only detaches the task, which would leave the
/// fetch (and its socket) running, so overlapping fetches would pile up.
async fn bounded<T>(
    mut task: tokio::task::JoinHandle<Result<T, &'static str>>,
    limit: Duration,
) -> Result<T, &'static str> {
    match tokio::time::timeout(limit, &mut task).await {
        Ok(Ok(outcome)) => outcome,
        Ok(Err(_)) => Err("internal"),
        Err(_) => {
            task.abort();
            Err("timeout")
        }
    }
}

/// One event per fetch outcome, filtered by `telemetry.log_level` like
/// every other line. Never includes the URL, keys or bodies.
fn log(level: Level, event: &str, source: &JwksSource, extra: serde_json::Value) {
    let mut fields = json!({ "policy_id": source.policy_id });
    if let (Some(fields), Some(extra)) = (fields.as_object_mut(), extra.as_object()) {
        fields.extend(extra.clone());
    }
    events::emit(level, event, fields);
}

/// Fetches and parses the JWKS, trying each resolved address in order.
/// Errors are short fixed reasons for the log.
async fn fetch(connector: Arc<Connector>, url: JwksUrl) -> Result<KeySet, &'static str> {
    let addresses: Vec<SocketAddr> = tokio::net::lookup_host((url.host.as_str(), url.port))
        .await
        .map_err(|_| "dns")?
        .collect();
    let mut last = "dns";
    for address in addresses {
        match fetch_from(&connector, &url, address).await {
            Ok(keys) => return Ok(keys),
            // Not connected (refused, unreachable, TLS refused): try the next address.
            Err(Failure::Connect(reason)) => last = reason,
            Err(Failure::Response(reason)) => return Err(reason),
        }
    }
    Err(last)
}

enum Failure {
    Connect(&'static str),
    Response(&'static str),
}

async fn fetch_from(
    connector: &Connector,
    url: &JwksUrl,
    address: SocketAddr,
) -> Result<KeySet, Failure> {
    // A non-empty SNI is what makes Pingora verify the certificate chain and
    // the host name; `parse_jwks_url` guarantees a DNS host.
    let mut peer = HttpPeer::new(address, true, url.host.clone());
    peer.options.connection_timeout = Some(CONNECT_TIMEOUT);
    peer.options.read_timeout = Some(READ_TIMEOUT);
    peer.options.write_timeout = Some(READ_TIMEOUT);
    peer.options.alpn = ALPN::H1;
    let (mut session, _) = connector.get_http_session(&peer).await.map_err(|e| {
        Failure::Connect(match e.etype() {
            pingora::ErrorType::TLSHandshakeFailure
            | pingora::ErrorType::InvalidCert
            | pingora::ErrorType::HandshakeError => "tls",
            _ => "connect",
        })
    })?;
    let response = |_| Failure::Response("http");
    let mut request =
        RequestHeader::build("GET", url.path_and_query.as_bytes(), None).map_err(response)?;
    let host = if url.port == 443 {
        url.host.clone()
    } else {
        format!("{}:{}", url.host, url.port)
    };
    request.insert_header("host", host).map_err(response)?;
    request
        .insert_header("accept", "application/jwk-set+json, application/json")
        .map_err(response)?;
    request
        .insert_header("user-agent", "zaaf-gracia-gatewayd")
        .map_err(response)?;
    session
        .write_request_header(Box::new(request))
        .await
        .map_err(response)?;
    session.finish_request_body().await.map_err(response)?;
    session.read_response_header().await.map_err(response)?;
    if session.response_header().map(|r| r.status.as_u16()) != Some(200) {
        return Err(Failure::Response("status"));
    }
    let mut body = Vec::new();
    while let Some(chunk) = session.read_response_body().await.map_err(response)? {
        if body.len() + chunk.len() > MAX_JWKS_BYTES {
            return Err(Failure::Response("too_large"));
        }
        body.extend_from_slice(&chunk);
    }
    KeySet::parse(&body).map_err(|_| Failure::Response("invalid_jwks"))
}

#[cfg(test)]
mod tests {
    use super::*;

    struct DropFlag(Arc<AtomicBool>);

    impl Drop for DropFlag {
        fn drop(&mut self) {
            self.0.store(true, Ordering::SeqCst);
        }
    }

    fn runtime() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("test runtime")
    }

    #[test]
    fn a_task_that_overruns_is_aborted_not_detached() {
        runtime().block_on(async {
            let dropped = Arc::new(AtomicBool::new(false));
            let guard = DropFlag(Arc::clone(&dropped));
            let task = tokio::spawn(async move {
                let _guard = guard;
                std::future::pending::<()>().await;
                Ok::<(), &'static str>(())
            });
            // Let the task start so it owns the guard.
            tokio::task::yield_now().await;
            let outcome = bounded(task, Duration::from_millis(50)).await;
            assert_eq!(outcome, Err("timeout"));
            tokio::task::yield_now().await;
            assert!(
                dropped.load(Ordering::SeqCst),
                "the timed-out task must be cancelled"
            );
        });
    }

    #[test]
    fn a_task_that_finishes_in_time_returns_its_outcome() {
        runtime().block_on(async {
            let ok = tokio::spawn(async { Ok::<u8, &'static str>(7) });
            assert_eq!(bounded(ok, Duration::from_secs(5)).await, Ok(7));
            let failed = tokio::spawn(async { Err::<u8, &'static str>("http") });
            assert_eq!(bounded(failed, Duration::from_secs(5)).await, Err("http"));
        });
    }

    #[test]
    fn a_panicking_task_is_reported_as_internal() {
        runtime().block_on(async {
            let task = tokio::spawn(async {
                if true {
                    panic!("fetch panicked");
                }
                Ok::<(), &'static str>(())
            });
            assert_eq!(bounded(task, Duration::from_secs(5)).await, Err("internal"));
        });
    }
}
