//! Process exit codes. These are part of the CLI contract.

/// Success.
pub const OK: u8 = 0;
/// The configuration is invalid or uses an unavailable capability.
pub const CONFIG: u8 = 1;
/// Invalid command-line arguments or request description.
pub const USAGE: u8 = 2;
/// I/O, permission or runtime failure.
pub const IO: u8 = 3;

/// Ends the process now, without running the C library's exit handlers.
///
/// `serve` ends through Pingora's quick shutdown (SIGINT), which does not wait for the threads of
/// its runtimes. A normal exit would run OpenSSL's exit handler, `OPENSSL_cleanup`, while one of
/// those threads still frees a TLS context or reads OpenSSL's tables, and the process dies from
/// SIGSEGV instead of exiting with 0. Nothing the handlers do matters to a process that is
/// ending: the kernel closes its sockets, and the admin socket file was removed by its owner
/// before this is called.
pub fn now(code: u8) -> ! {
    use std::io::Write;
    let _ = std::io::stdout().flush();
    let _ = std::io::stderr().flush();
    // SAFETY: `_exit` takes an integer and does not return.
    unsafe { libc::_exit(i32::from(code)) }
}

#[cfg(all(test, unix))]
mod tests {
    extern "C" fn exit_handler() {
        // An exit handler that leaves a trace on stdout, as OpenSSL's cleanup would run.
        println!("EXIT HANDLER RAN");
    }

    /// `now` must end the process with the given code and without running exit handlers. The check
    /// runs in a child process, because the call ends the process that makes it.
    #[test]
    fn now_skips_the_exit_handlers_and_keeps_the_code() {
        if let Some(code) = std::env::var_os("EXIT_NOW_CHILD") {
            // SAFETY: `exit_handler` is an `extern "C" fn()` that lives for the whole process.
            assert_eq!(unsafe { libc::atexit(exit_handler) }, 0);
            super::now(code.to_str().unwrap().parse().unwrap());
        }
        let exe = std::env::current_exe().unwrap();
        for code in [0u8, 3] {
            let output = std::process::Command::new(&exe)
                .args([
                    "--exact",
                    "exit::tests::now_skips_the_exit_handlers_and_keeps_the_code",
                    "--nocapture",
                ])
                .env("EXIT_NOW_CHILD", code.to_string())
                .output()
                .unwrap();
            assert_eq!(output.status.code(), Some(i32::from(code)));
            let stdout = String::from_utf8_lossy(&output.stdout);
            assert!(
                !stdout.contains("EXIT HANDLER RAN"),
                "an exit handler ran: {stdout}"
            );
        }
    }

    /// The control: a normal exit does run the handler, so the test above can fail.
    #[test]
    fn a_normal_exit_runs_the_exit_handlers() {
        if std::env::var_os("EXIT_NORMAL_CHILD").is_some() {
            // SAFETY: as above.
            assert_eq!(unsafe { libc::atexit(exit_handler) }, 0);
            std::process::exit(0);
        }
        let exe = std::env::current_exe().unwrap();
        let output = std::process::Command::new(exe)
            .args([
                "--exact",
                "exit::tests::a_normal_exit_runs_the_exit_handlers",
                "--nocapture",
            ])
            .env("EXIT_NORMAL_CHILD", "1")
            .output()
            .unwrap();
        assert!(String::from_utf8_lossy(&output.stdout).contains("EXIT HANDLER RAN"));
    }
}
