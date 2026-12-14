use std::path::PathBuf;

use clap::{Args, Parser, Subcommand, ValueEnum};

/// ZAAF Gracia API Gateway data plane.
#[derive(Parser)]
#[command(name = "gatewayd", version, about)]
pub struct Cli {
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Subcommand)]
pub enum Command {
    /// Validate a configuration file without opening any socket.
    Check(CheckArgs),
    /// Show which route a request would select, without contacting upstreams.
    Explain(ExplainArgs),
    /// Validate the configuration, then proxy traffic until SIGTERM or SIGINT.
    Serve(ServeArgs),
    /// Reload the configuration of a running gateway through its admin socket.
    Reload(AdminArgs),
    /// Show the state of a running gateway through its admin socket.
    Status(AdminArgs),
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, ValueEnum)]
pub enum Output {
    #[default]
    Text,
    Json,
}

#[derive(Args)]
pub struct CheckArgs {
    /// Path to the native JSON configuration.
    #[arg(long)]
    pub config: PathBuf,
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
pub struct ServeArgs {
    /// Path to the native JSON configuration.
    #[arg(long)]
    pub config: PathBuf,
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
