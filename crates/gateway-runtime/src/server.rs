use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

use async_trait::async_trait;
use pingora::apps::HttpServerOptions;
use pingora::listeners::tls::TlsSettings;
use pingora::proxy::ProxyServiceBuilder;
#[cfg(unix)]
use pingora::server::UnixShutdownSignalWatch;
use pingora::server::configuration::ServerConf;
use pingora::server::{RunArgs, Server, ShutdownSignal, ShutdownSignalWatch};

use gateway_telemetry::Metrics;
use pingora::services::ServiceWithDependents;

use crate::access_log::AccessLog;
use crate::events::{NoTelemetry, Telemetry};
use crate::limits::InFlight;
use crate::proxy::GatewayProxy;
use crate::snapshot::SnapshotStore;

/// Seconds the gateway keeps serving in-flight requests after SIGTERM before
/// runtimes are stopped. Together with `SHUTDOWN_TIMEOUT_SECONDS` this
/// bounds shutdown to 60 seconds.
pub const GRACE_PERIOD_SECONDS: u64 = 55;
pub const SHUTDOWN_TIMEOUT_SECONDS: u64 = 5;

/// What `serve` plugs into the server besides the listeners: the telemetry
/// sink every proxy reports to, the metrics registry (for the in-flight
/// gauge), and any extra Pingora services.
pub struct ServerHooks {
    pub telemetry: Arc<dyn Telemetry>,
    pub metrics: Option<Arc<Metrics>>,
    pub extra_services: Vec<Box<dyn ServiceWithDependents>>,
}

impl Default for ServerHooks {
    fn default() -> Self {
        Self {
            telemetry: Arc::new(NoTelemetry),
            metrics: None,
            extra_services: Vec::new(),
        }
    }
}

/// Builds a Pingora server with one proxy service per configured listener.
/// `tls` comes from `listener_tls` (same order as the listeners; `Some` for
/// HTTPS listeners). Sockets are bound when the server runs.
pub fn build_server(
    store: Arc<SnapshotStore>,
    log: AccessLog,
    tls: Vec<Option<TlsSettings>>,
    hooks: ServerHooks,
) -> Server {
    let threads = std::thread::available_parallelism().map_or(1, |n| n.get());
    let conf = ServerConf {
        threads,
        grace_period_seconds: Some(GRACE_PERIOD_SECONDS),
        graceful_shutdown_timeout_seconds: Some(SHUTDOWN_TIMEOUT_SECONDS),
        // At most two tries per request: the one stale-connection retry
        // (`proxy::stale_reuse_retry`). A fail-safe; the proxy also counts.
        max_retries: 2,
        ..ServerConf::default()
    };
    let mut server = Server::new_with_opt_and_conf(None, conf);
    server.bootstrap();

    let snapshot = store.load();
    let in_flight = InFlight::new();
    if let Some(metrics) = &hooks.metrics {
        let gauge = Arc::clone(&in_flight);
        metrics.register_gauge("in_flight", "Requests being handled.", move || {
            gauge.current() as f64
        });
    }
    assert_eq!(
        tls.len(),
        snapshot.config().listeners.len(),
        "one TLS entry per listener"
    );
    for (listener, tls) in snapshot.config().listeners.iter().zip(tls) {
        let proxy = GatewayProxy::new(
            listener.id.clone(),
            Arc::clone(&store),
            Arc::clone(&in_flight),
            log.clone(),
            Arc::clone(&hooks.telemetry),
        );
        let mut options = HttpServerOptions::default();
        // HTTPS listeners negotiate h2 through ALPN instead.
        options.h2c = listener.http2 && tls.is_none();
        let mut service = ProxyServiceBuilder::new(&server.configuration, proxy)
            .name(format!("listener {}", listener.id))
            .server_options(options)
            .build();
        let address = listener.address.to_string();
        match tls {
            Some(settings) => service.add_tls_with_settings(&address, None, settings),
            None => service.add_tcp(&address),
        }
        server.add_service(service);
    }
    server.add_services(hooks.extra_services);
    server
}

/// Wraps a shutdown watcher so it never asks for a graceful upgrade (SIGQUIT
/// is a plain graceful terminate here: no fd handoff), and raises
/// `shutting_down` as soon as any shutdown signal arrives, so the admin
/// socket reports not-ready for the whole grace period.
///
/// Pingora's default Unix watcher maps SIGQUIT to `GracefulUpgrade`, which
/// sends the listening sockets to `ServerConf::upgrade_sock` (a
/// world-reachable `/tmp/pingora_upgrade.sock` by default). This gateway has
/// no upgrade handoff.
pub struct NoUpgradeShutdown<W> {
    pub inner: W,
    pub shutting_down: Arc<AtomicBool>,
}

#[async_trait]
impl<W: ShutdownSignalWatch + Send + Sync> ShutdownSignalWatch for NoUpgradeShutdown<W> {
    async fn recv(&self) -> ShutdownSignal {
        let signal = match self.inner.recv().await {
            ShutdownSignal::GracefulUpgrade => ShutdownSignal::GracefulTerminate,
            other => other,
        };
        self.shutting_down.store(true, Ordering::SeqCst);
        signal
    }
}

/// Run arguments for `Server::run`: SIGTERM and SIGQUIT terminate gracefully,
/// SIGINT shuts down fast, nothing hands file descriptors over, and
/// `shutting_down` is raised on any of them.
pub fn run_args(shutting_down: Arc<AtomicBool>) -> RunArgs {
    #[cfg(unix)]
    {
        RunArgs {
            shutdown_signal: Box::new(NoUpgradeShutdown {
                inner: UnixShutdownSignalWatch,
                shutting_down,
            }),
        }
    }
    #[cfg(not(unix))]
    {
        let _ = shutting_down;
        RunArgs::default()
    }
}

#[cfg(test)]
mod tests {
    use std::future::Future;
    use std::task::{Context, Poll, Waker};

    use super::*;

    struct Fixed(fn() -> ShutdownSignal);

    #[async_trait]
    impl ShutdownSignalWatch for Fixed {
        async fn recv(&self) -> ShutdownSignal {
            (self.0)()
        }
    }

    fn recv(signal: fn() -> ShutdownSignal) -> (ShutdownSignal, bool) {
        let flag = Arc::new(AtomicBool::new(false));
        let watch = NoUpgradeShutdown {
            inner: Fixed(signal),
            shutting_down: Arc::clone(&flag),
        };
        let mut future = std::pin::pin!(watch.recv());
        match future
            .as_mut()
            .poll(&mut Context::from_waker(Waker::noop()))
        {
            Poll::Ready(signal) => (signal, flag.load(Ordering::SeqCst)),
            Poll::Pending => panic!("stub watcher is always ready"),
        }
    }

    #[test]
    fn graceful_upgrade_becomes_graceful_terminate() {
        let (signal, flagged) = recv(|| ShutdownSignal::GracefulUpgrade);
        assert!(matches!(signal, ShutdownSignal::GracefulTerminate));
        assert!(flagged);
    }

    #[test]
    fn other_signals_pass_through() {
        let (signal, flagged) = recv(|| ShutdownSignal::GracefulTerminate);
        assert!(matches!(signal, ShutdownSignal::GracefulTerminate));
        assert!(flagged);
        let (signal, flagged) = recv(|| ShutdownSignal::FastShutdown);
        assert!(matches!(signal, ShutdownSignal::FastShutdown));
        assert!(flagged);
    }

    #[test]
    fn the_flag_stays_down_until_a_signal_arrives() {
        let flag = Arc::new(AtomicBool::new(false));
        let _watch = NoUpgradeShutdown {
            inner: Fixed(|| ShutdownSignal::GracefulTerminate),
            shutting_down: Arc::clone(&flag),
        };
        assert!(!flag.load(Ordering::SeqCst));
    }
}
