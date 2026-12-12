use std::sync::Arc;

use pingora::apps::HttpServerOptions;
use pingora::proxy::ProxyServiceBuilder;
use pingora::server::Server;
use pingora::server::configuration::ServerConf;

use crate::access_log::AccessLog;
use crate::limits::InFlight;
use crate::proxy::GatewayProxy;
use crate::snapshot::SnapshotStore;

/// Seconds the gateway keeps serving in-flight requests after SIGTERM before
/// runtimes are stopped. Together with `SHUTDOWN_TIMEOUT_SECONDS` this
/// bounds shutdown to 60 seconds.
pub const GRACE_PERIOD_SECONDS: u64 = 55;
pub const SHUTDOWN_TIMEOUT_SECONDS: u64 = 5;

/// Builds a Pingora server with one proxy service per configured listener.
/// Sockets are bound when the server runs.
pub fn build_server(store: Arc<SnapshotStore>, log: AccessLog) -> Server {
    let threads = std::thread::available_parallelism().map_or(1, |n| n.get());
    let conf = ServerConf {
        threads,
        grace_period_seconds: Some(GRACE_PERIOD_SECONDS),
        graceful_shutdown_timeout_seconds: Some(SHUTDOWN_TIMEOUT_SECONDS),
        ..ServerConf::default()
    };
    let mut server = Server::new_with_opt_and_conf(None, conf);
    server.bootstrap();

    let snapshot = store.load();
    let in_flight = InFlight::new(snapshot.config().native.spec.limits.max_in_flight);
    for listener in &snapshot.config().listeners {
        let proxy = GatewayProxy::new(
            listener.id.clone(),
            Arc::clone(&store),
            Arc::clone(&in_flight),
            log.clone(),
        );
        let mut options = HttpServerOptions::default();
        options.h2c = listener.http2;
        let mut service = ProxyServiceBuilder::new(&server.configuration, proxy)
            .name(format!("listener {}", listener.id))
            .server_options(options)
            .build();
        service.add_tcp(&listener.address.to_string());
        server.add_service(service);
    }
    server
}
