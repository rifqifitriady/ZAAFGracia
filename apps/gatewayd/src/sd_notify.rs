//! systemd readiness notification (the `sd_notify` datagram protocol) without
//! a libsystemd dependency. `Type=notify` units wait for `READY=1`.

use std::ffi::OsStr;
use std::io;
use std::os::unix::net::UnixDatagram;
use std::path::Path;

const READY: &[u8] = b"READY=1";

/// Sends `READY=1` to `socket`, the value of `NOTIFY_SOCKET`.
///
/// Returns `Ok(false)` when no socket is configured (not started by systemd).
/// An absolute path is a filesystem socket; a leading `@` names a Linux
/// abstract socket. Anything else is rejected.
pub fn notify_ready(socket: Option<&OsStr>) -> io::Result<bool> {
    let Some(socket) = socket.filter(|s| !s.is_empty()) else {
        return Ok(false);
    };
    let datagram = UnixDatagram::unbound()?;
    let bytes = socket.as_encoded_bytes();
    if let Some(name) = bytes.strip_prefix(b"@") {
        send_abstract(&datagram, name)?;
    } else if bytes.first() == Some(&b'/') {
        datagram.send_to(READY, Path::new(socket))?;
    } else {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "NOTIFY_SOCKET is neither an absolute path nor an abstract name",
        ));
    }
    Ok(true)
}

#[cfg(target_os = "linux")]
fn send_abstract(datagram: &UnixDatagram, name: &[u8]) -> io::Result<()> {
    use std::os::linux::net::SocketAddrExt;
    let address = std::os::unix::net::SocketAddr::from_abstract_name(name)?;
    datagram.send_to_addr(READY, &address).map(|_| ())
}

#[cfg(not(target_os = "linux"))]
fn send_abstract(_: &UnixDatagram, _: &[u8]) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "abstract NOTIFY_SOCKET names exist only on Linux",
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    fn receiver() -> (tempdir::Dir, UnixDatagram) {
        let dir = tempdir::Dir::new();
        let socket = UnixDatagram::bind(dir.path().join("notify.sock")).unwrap();
        socket
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        (dir, socket)
    }

    #[test]
    fn no_socket_means_not_under_systemd() {
        assert!(!notify_ready(None).unwrap());
        assert!(!notify_ready(Some(OsStr::new(""))).unwrap());
    }

    #[test]
    fn sends_ready_to_a_path_socket() {
        let (dir, socket) = receiver();
        let path = dir.path().join("notify.sock");
        assert!(notify_ready(Some(path.as_os_str())).unwrap());
        let mut buf = [0u8; 64];
        let n = socket.recv(&mut buf).unwrap();
        assert_eq!(&buf[..n], READY);
    }

    #[test]
    fn rejects_a_relative_path() {
        let err = notify_ready(Some(OsStr::new("notify.sock"))).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::InvalidInput);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn sends_ready_to_an_abstract_socket() {
        use std::os::linux::net::SocketAddrExt;
        let name = format!("zaaf-gracia-notify-test-{}", std::process::id());
        let address = std::os::unix::net::SocketAddr::from_abstract_name(name.as_bytes()).unwrap();
        let socket = UnixDatagram::bind_addr(&address).unwrap();
        socket
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        assert!(notify_ready(Some(OsStr::new(&format!("@{name}")))).unwrap());
        let mut buf = [0u8; 64];
        let n = socket.recv(&mut buf).unwrap();
        assert_eq!(&buf[..n], READY);
    }

    /// Minimal self-cleaning temp dir (no new dev-dependency).
    mod tempdir {
        use std::path::{Path, PathBuf};
        pub struct Dir(PathBuf);
        impl Dir {
            pub fn new() -> Self {
                use std::sync::atomic::{AtomicUsize, Ordering};
                static N: AtomicUsize = AtomicUsize::new(0);
                // Short path: sockaddr_un paths are limited to about 100 bytes.
                let path = std::env::temp_dir().join(format!(
                    "zg-sdn-{}-{}",
                    std::process::id(),
                    N.fetch_add(1, Ordering::SeqCst)
                ));
                std::fs::create_dir_all(&path).unwrap();
                Dir(path)
            }
            pub fn path(&self) -> &Path {
                &self.0
            }
        }
        impl Drop for Dir {
            fn drop(&mut self) {
                let _ = std::fs::remove_dir_all(&self.0);
            }
        }
    }
}
