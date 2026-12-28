//! Process hardening that needs no privilege. A node holds private keys in
//! memory (spec 9.4), so the process asks the kernel not to dump its memory
//! on a crash or to a debugger of the same user. A core size limit is a
//! separate setting of the service unit and is not touched here.

/// Clears the dumpable flag. Returns `false` when the kernel refused (the
/// caller logs it). On a platform without the call the function does nothing
/// and returns `true`. The test below also reads `/proc/self/fd` afterwards,
/// because the `process_open_fds` gauge reads that directory at scrape time.
pub(crate) fn process() -> bool {
    #[cfg(target_os = "linux")]
    {
        // SAFETY: prctl with PR_SET_DUMPABLE takes plain integers and has no pointers.
        unsafe {
            libc::prctl(
                libc::PR_SET_DUMPABLE,
                0 as libc::c_ulong,
                0 as libc::c_ulong,
                0 as libc::c_ulong,
                0 as libc::c_ulong,
            ) == 0
        }
    }
    #[cfg(not(target_os = "linux"))]
    {
        true
    }
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    /// The flag is process-wide, so the check runs in a child process: the
    /// test binary that runs every other test keeps its own flag.
    #[test]
    fn the_process_is_not_dumpable_afterwards() {
        if std::env::var_os("HARDEN_CHILD").is_some() {
            assert!(super::process());
            // SAFETY: PR_GET_DUMPABLE takes no pointers.
            let flag = unsafe {
                libc::prctl(
                    libc::PR_GET_DUMPABLE,
                    0 as libc::c_ulong,
                    0 as libc::c_ulong,
                    0 as libc::c_ulong,
                    0 as libc::c_ulong,
                )
            };
            assert_eq!(flag, 0);
            // The `process_open_fds` gauge reads this directory at scrape time (`metrics.rs`).
            assert!(
                std::fs::read_dir("/proc/self/fd").is_ok(),
                "a node that is not dumpable can no longer count its own descriptors"
            );
            return;
        }
        let exe = std::env::current_exe().unwrap();
        let status = std::process::Command::new(exe)
            .args([
                "--exact",
                "harden::tests::the_process_is_not_dumpable_afterwards",
            ])
            .env("HARDEN_CHILD", "1")
            .status()
            .unwrap();
        assert!(status.success());
    }
}
