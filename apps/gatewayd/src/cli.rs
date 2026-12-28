use std::path::PathBuf;

use clap::{ArgGroup, Args, Parser, Subcommand, ValueEnum};

/// ZAAF Gracia API Gateway data plane.
#[derive(Parser)]
#[command(name = "gatewayd", version, about)]
pub struct Cli {
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Subcommand)]
pub enum Command {
    /// Validate a configuration file, or a managed bootstrap and its identity,
    /// without opening any socket.
    Check(CheckArgs),
    /// Show which route a request would select, without contacting upstreams.
    Explain(ExplainArgs),
    /// Validate the configuration (or connect to the control plane with
    /// `--managed`), then proxy traffic until SIGTERM or SIGINT.
    Serve(ServeArgs),
    /// Reload the configuration of a running gateway through its admin socket.
    Reload(AdminArgs),
    /// Show the state of a running gateway through its admin socket.
    Status(AdminArgs),
}

/// Which source a checked configuration is meant for. The Kubernetes source
/// may send an empty route and backend table; every other source may not.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, ValueEnum)]
pub enum CheckContext {
    #[default]
    Standalone,
    Kubernetes,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, ValueEnum)]
pub enum Output {
    #[default]
    Text,
    Json,
}

#[derive(Args)]
#[command(group(ArgGroup::new("source").required(true).args(["config", "managed"])))]
pub struct CheckArgs {
    /// Path to the native JSON configuration.
    #[arg(long)]
    pub config: Option<PathBuf>,
    /// Path to a managed bootstrap file; checks it and loads the identity,
    /// with no network access.
    #[arg(long)]
    pub managed: Option<PathBuf>,
    /// Also connect to the plugin servers that routes bind and run the
    /// handshake (needs the sockets to exist; plain `check` opens none).
    #[arg(long, conflicts_with = "managed")]
    pub probe_plugins: bool,
    /// The source the configuration is meant for: `kubernetes` accepts an
    /// empty route and backend table, as the Kubernetes controller sends
    /// for a Gateway without routes.
    #[arg(long, value_enum, default_value_t, conflicts_with = "managed")]
    pub context: CheckContext,
    #[arg(long, value_enum, default_value_t)]
    pub output: Output,
}

#[derive(Args)]
pub struct ExplainArgs {
    /// Path to the native JSON configuration.
    #[arg(long)]
    pub config: PathBuf,
    /// Request host; a port is ignored.
    #[arg(long)]
    pub host: String,
    /// Request method, for example GET.
    #[arg(long)]
    pub method: String,
    /// Origin-form request target, for example /api/orders?id=7.
    #[arg(long)]
    pub path: String,
    /// Request header as `Name: Value`; repeat for more headers.
    #[arg(long = "header")]
    pub headers: Vec<String>,
    /// Only consider routes attached to this listener ID.
    #[arg(long)]
    pub listener: Option<String>,
    #[arg(long, value_enum, default_value_t)]
    pub output: Output,
}

#[derive(Args)]
#[command(group(ArgGroup::new("source").required(true).args(["config", "managed"])))]
pub struct ServeArgs {
    /// Path to the native JSON configuration.
    #[arg(long)]
    pub config: Option<PathBuf>,
    /// Path to a managed bootstrap file: routes and listeners come from the
    /// control plane.
    #[arg(long)]
    pub managed: Option<PathBuf>,
    /// Format of startup errors.
    #[arg(long, value_enum, default_value_t)]
    pub output: Output,
}

#[derive(Args)]
pub struct AdminArgs {
    /// The gateway's admin socket (`spec.admin.socket_path`).
    #[arg(long)]
    pub socket: PathBuf,
    #[arg(long, value_enum, default_value_t)]
    pub output: Output,
}
