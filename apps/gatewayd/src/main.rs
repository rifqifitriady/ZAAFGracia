mod admin;
mod admin_client;
mod check;
mod cli;
mod config_file;
mod exit;
mod explain;
mod output;
mod sd_notify;
mod serve;
mod sighup;

use std::process::ExitCode;

use clap::Parser;

use crate::cli::{Cli, Command};

fn main() -> ExitCode {
    let cli = Cli::parse();
    let code = match cli.command {
        Command::Check(args) => check::run(&args),
        Command::Explain(args) => explain::run(&args),
        Command::Serve(args) => serve::run(&args),
        Command::Reload(args) => admin_client::run(&args, "POST", "/v1/reload"),
        Command::Status(args) => admin_client::run(&args, "GET", "/v1/status"),
    };
    ExitCode::from(code)
}
