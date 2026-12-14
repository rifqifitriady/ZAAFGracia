use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::task::Poll;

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
    /// Managed mode only: raised by `gatewayd`'s own SIGTERM/SIGINT handler,
    /// which runs from startup. The Unix watcher registers its handlers only
    /// on its first poll (when `Server::run` reaches its main loop), so a
    /// stop between the first-snapshot hand-over and that poll reaches only
    /// this flag. It is read once, right after that first poll: if set, the
    /// server shuts down at once (`FastShutdown`; it has served for
    /// milliseconds at most, like a stop while waiting for a snapshot).
    /// Every later signal reaches the inner watcher. A signal that lands
    /// between that first poll and the flag read raises both; the flag is
    /// then read first and the result is `FastShutdown`. `None` in
    /// standalone.
    pub early_stop: Option<Arc<AtomicBool>>,
}

impl<W: ShutdownSignalWatch + Send + Sync> NoUpgradeShutdown<W> {
    async fn watch(&self) -> ShutdownSignal {
        let mut inner = self.inner.recv();
        if let Some(early) = &self.early_stop {
            let first = std::future::poll_fn(|cx| Poll::Ready(inner.as_mut().poll(cx))).await;
            if let Poll::Ready(signal) = first {
                return signal;
            }
            if early.load(Ordering::SeqCst) {
                return ShutdownSignal::FastShutdown;
            }
        }
        inner.await
    }
}

#[async_trait]
impl<W: ShutdownSignalWatch + Send + Sync> ShutdownSignalWatch for NoUpgradeShutdown<W> {
    async fn recv(&self) -> ShutdownSignal {
        let signal = match self.watch().await {
            ShutdownSignal::GracefulUpgrade => ShutdownSignal::GracefulTerminate,
            other => other,
        };
        self.shutting_down.store(true, Ordering::SeqCst);
        signal
    }
}

/// Run arguments for `Server::run`: SIGTERM and SIGQUIT terminate gracefully,
/// SIGINT shuts down fast, nothing hands file descriptors over, and
/// `shutting_down` is raised on any of them. `early_stop`: see
/// `NoUpgradeShutdown::early_stop` (`None` in standalone).
pub fn run_args(shutting_down: Arc<AtomicBool>, early_stop: Option<Arc<AtomicBool>>) -> RunArgs {
    #[cfg(unix)]
    {
        RunArgs {
            shutdown_signal: Box::new(NoUpgradeShutdown {
                inner: UnixShutdownSignalWatch,
                shutting_down,
                early_stop,
            }),
        }
    }
    #[cfg(not(unix))]
    {
        let _ = (shutting_down, early_stop);
        RunArgs::default()
    }
}

#[cfg(test)]
mod tests {
    use std::task::{Context, Waker};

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
            early_stop: None,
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
            early_stop: None,
        };
        assert!(!flag.load(Ordering::SeqCst));
    }

    /// Like `UnixShutdownSignalWatch`: registers on its first poll, then
    /// waits (here forever: no signal reaches it).
    struct Registers(Arc<AtomicBool>);

    #[async_trait]
    impl ShutdownSignalWatch for Registers {
        async fn recv(&self) -> ShutdownSignal {
            self.0.store(true, Ordering::SeqCst);
            std::future::pending().await
        }
    }

    fn poll_early(early: bool) -> (Poll<ShutdownSignal>, bool, bool) {
        let registered = Arc::new(AtomicBool::new(false));
        let flag = Arc::new(AtomicBool::new(false));
        let watch = NoUpgradeShutdown {
            inner: Registers(Arc::clone(&registered)),
            shutting_down: Arc::clone(&flag),
            early_stop: Some(Arc::new(AtomicBool::new(early))),
        };
        let mut future = std::pin::pin!(watch.recv());
        let poll = future
            .as_mut()
            .poll(&mut Context::from_waker(Waker::noop()));
        (
            poll,
            registered.load(Ordering::SeqCst),
            flag.load(Ordering::SeqCst),
        )
    }

    #[test]
    fn a_stop_raised_before_the_watcher_registered_shuts_down_at_once() {
        let (poll, registered, flagged) = poll_early(true);
        assert!(matches!(poll, Poll::Ready(ShutdownSignal::FastShutdown)));
        assert!(registered, "the inner watcher is registered first");
        assert!(flagged);
    }

    #[test]
    fn without_an_early_stop_the_inner_watcher_decides() {
        let (poll, registered, flagged) = poll_early(false);
        assert!(poll.is_pending());
        assert!((registered, flagged) == (true, false));

        // A signal the inner watcher already reports at its first poll: its
        // kind wins over the flag. (A signal that lands after that poll but
        // before the flag is read is seen through the flag instead, so it
        // gives `FastShutdown`; the stop is honoured either way.)
        let flag = Arc::new(AtomicBool::new(false));
        let watch = NoUpgradeShutdown {
            inner: Fixed(|| ShutdownSignal::GracefulTerminate),
            shutting_down: Arc::clone(&flag),
            early_stop: Some(Arc::new(AtomicBool::new(true))),
        };
        let mut future = std::pin::pin!(watch.recv());
        assert!(matches!(
            future
                .as_mut()
                .poll(&mut Context::from_waker(Waker::noop())),
            Poll::Ready(ShutdownSignal::GracefulTerminate)
        ));
        assert!(flag.load(Ordering::SeqCst));
    }
}
