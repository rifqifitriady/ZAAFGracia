mod admin;
mod check;
mod cli;
mod config_file;
mod exit;
mod explain;
mod output;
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
    };
    ExitCode::from(code)
}
