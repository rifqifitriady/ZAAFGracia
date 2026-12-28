/// Re-exec child tests run with the gateway's panic hook installed, which
/// logs a panic without its message (and may exit 3). A failed check in a
/// child therefore prints its message to stdout first; the parent test shows
/// the child's stdout when it fails.
#[cfg(test)]
macro_rules! child_fail {
    ($($msg:tt)+) => {{
        let message = format!($($msg)+);
        println!("CHILD CHECK FAILED: {message}");
        panic!("{message}")
    }};
}

/// `assert!` for re-exec child tests (see `child_fail`).
#[cfg(test)]
macro_rules! child_check {
    ($cond:expr, $($msg:tt)+) => {
        if !$cond {
            child_fail!($($msg)+)
        }
    };
}

mod admin;
mod admin_client;
mod check;
mod cli;
mod config_file;
mod exit;
mod explain;
mod harden;
mod managed;
mod output;
mod sd_notify;
mod secret_pins;
mod serve;
mod sighup;

use std::process::ExitCode;

use clap::Parser;

use crate::cli::{Cli, Command};

/// Sets `SSL_CERT_FILE` and `SSL_CERT_DIR` for OpenSSL, while this is the only thread.
///
/// Pingora does the same when it creates its first TLS connector, from whatever thread that is, on
/// the assumption that no other thread reads the environment. OpenSSL reads these variables with
/// `getenv` on any thread that creates a TLS context, and glibc's `setenv` can free the array
/// another thread is walking: gatewayd died from SIGSEGV at start-up, before its `starting` line,
/// in a few runs of the Linux end-to-end suite. `openssl-probe` sets a variable only when its value
/// changes, so once this has run, Pingora's later call changes nothing.
fn certificate_environment() {
    // SAFETY: called first in `main`, before any thread has been started.
    unsafe { openssl_probe::init_openssl_env_vars() };
}

fn main() -> ExitCode {
    certificate_environment();
    let cli = Cli::parse();
    let serving = matches!(cli.command, Command::Serve(_));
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
    if serving {
        // A server has runtime threads that are still running (see `exit::now`).
        exit::now(code);
    }
    ExitCode::from(code)
}
