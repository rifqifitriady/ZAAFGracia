mod admin;
mod admin_client;
mod check;
mod cli;
mod config_file;
mod exit;
mod explain;
mod managed;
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
        Command::Check(args) => match (&args.config, &args.managed) {
            (Some(config), None) => check::run(&args, config),
            (None, Some(bootstrap)) => managed::check(bootstrap, args.output),
            _ => exit::USAGE,
        },
        Command::Explain(args) => explain::run(&args),
        Command::Serve(args) => match (&args.config, &args.managed) {
            (Some(config), None) => serve::run(&args, config),
            (None, Some(bootstrap)) => managed::run(&args, bootstrap),
            _ => exit::USAGE,
        },
        Command::Reload(args) => admin_client::run(&args, "POST", "/v1/reload"),
        Command::Status(args) => admin_client::run(&args, "GET", "/v1/status"),
    };
    ExitCode::from(code)
}
