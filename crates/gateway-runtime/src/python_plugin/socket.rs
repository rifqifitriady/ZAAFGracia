//! The Unix socket of a plugin server: path and peer checks (D13, spec §5.2),
//! the connection, and close detection.

use std::future::Future;
use std::io;
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::path::Path;
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::Duration;

use gateway_config::CompiledPluginServer;
use hyper_util::rt::TokioIo;
use serde_json::json;
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
use tokio::net::UnixStream;
use tokio::sync::oneshot;
use tonic::codegen::http::Uri;
use tonic::transport::{Channel, Endpoint};

use crate::events::{Level, emit};

/// Why a socket could not be used.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Fault {
    /// A D13 check failed: symlink, not a socket, world access, writable
    /// parent, or a peer that is not the expected uid.
    Unsafe,
    /// No socket there, or nobody accepted.
    Unreachable,
    /// The connect or the handshake did not finish in time.
    TimedOut,
}

impl Fault {
    /// The `reason` of `plugin_server_disconnected`.
    pub fn reason(self) -> &'static str {
        match self {
            Fault::Unsafe => "socket_unsafe",
            Fault::Unreachable => "reset",
            Fault::TimedOut => "timeout",
        }
    }

    /// The `last_error_code` of `/v1/status`.
    pub fn error(self) -> &'static str {
        match self {
            Fault::Unsafe => "socket_unsafe",
            Fault::Unreachable => "unreachable",
            Fault::TimedOut => "timeout",
        }
    }
}

fn io_fault(error: &io::Error) -> Fault {
    match error.kind() {
        io::ErrorKind::TimedOut => Fault::TimedOut,
        _ => Fault::Unreachable,
    }
}

/// The D13 checks on the path: the parent directory is a real directory that
/// is neither group- nor world-writable, and the socket is a real socket (not
/// a symlink) without any world access. Returns the socket owner's uid.
pub fn check_path(path: &Path) -> Result<u32, Fault> {
    let parent = path.parent().ok_or(Fault::Unsafe)?;
    let dir = std::fs::symlink_metadata(parent).map_err(|e| io_fault(&e))?;
    if dir.file_type().is_symlink() || !dir.is_dir() || dir.mode() & 0o022 != 0 {
        return Err(Fault::Unsafe);
    }
    let meta = std::fs::symlink_metadata(path).map_err(|e| io_fault(&e))?;
    if meta.file_type().is_symlink() || !meta.file_type().is_socket() || meta.mode() & 0o007 != 0 {
        return Err(Fault::Unsafe);
    }
    Ok(meta.uid())
}

/// The peer must run as `peer_uid`, or as the socket owner when none is set.
pub fn peer_allowed(actual: u32, expected: Option<u32>, owner: u32) -> bool {
    actual == expected.unwrap_or(owner)
}

/// What to do with a connected peer.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PeerVerdict {
    /// The peer's uid is acceptable.
    pub allowed: bool,
    /// An accepted peer runs as root: allowed, but worth a warning. Never set
    /// for a refused peer.
    pub warn_root: bool,
}

/// Decides on a peer's uid. Root is refused like any other uid unless it is
/// the configured `peer_uid` or, without one, the socket owner.
pub fn judge_peer(actual: u32, expected: Option<u32>, owner: u32) -> PeerVerdict {
    let allowed = peer_allowed(actual, expected, owner);
    PeerVerdict {
        allowed,
        warn_root: allowed && actual == 0,
    }
}

/// Runs a connect and maps its outcome: no answer within `limit` is
/// `TimedOut`, any other failure is judged by `io_fault`.
async fn bounded<F>(limit: Duration, connect: F) -> Result<UnixStream, Fault>
where
    F: Future<Output = io::Result<UnixStream>>,
{
    tokio::time::timeout(limit, connect)
        .await
        .map_err(|_| Fault::TimedOut)?
        .map_err(|e| io_fault(&e))
}

/// Checks the path, connects within `connect_timeout_ms` and checks the
/// peer's credentials. A peer running as root is accepted but warned about.
pub async fn open(def: &CompiledPluginServer) -> Result<UnixStream, Fault> {
    let owner = check_path(Path::new(&def.socket_path))?;
    let limit = Duration::from_millis(u64::from(def.connect_timeout_ms));
    let stream = bounded(limit, UnixStream::connect(&def.socket_path)).await?;
    let cred = stream.peer_cred().map_err(|_| Fault::Unsafe)?;
    let verdict = judge_peer(cred.uid(), def.peer_uid, owner);
    if !verdict.allowed {
        return Err(Fault::Unsafe);
    }
    if verdict.warn_root {
        emit(
            Level::Warn,
            "plugin_server_root_peer",
            json!({ "server": def.id }),
        );
    }
    Ok(stream)
}

/// How a tracked connection ended, as far as the stream could tell: the peer
/// closed it cleanly (also what a local close looks like), or an I/O error
/// ended it. These are the `eof` and `reset` reasons of
/// `plugin_server_disconnected`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Closed {
    Eof,
    Reset,
}

impl Closed {
    pub fn reason(self) -> &'static str {
        match self {
            Closed::Eof => "eof",
            Closed::Reset => "reset",
        }
    }
}

/// A unix stream that tells when it is dropped: hyper drops its connection
/// on eof, reset or error, which is how the manager learns the server is gone.
pub struct Tracked {
    inner: UnixStream,
    closed: Option<oneshot::Sender<Closed>>,
    /// The first end of the stream that was seen: a read of zero bytes or an
    /// I/O error. Without one, the connection was closed from this side.
    ended: Option<Closed>,
}

impl Tracked {
    fn watch<T>(&mut self, poll: Poll<io::Result<T>>) -> Poll<io::Result<T>> {
        if matches!(poll, Poll::Ready(Err(_))) {
            self.ended.get_or_insert(Closed::Reset);
        }
        poll
    }
}

impl Drop for Tracked {
    fn drop(&mut self) {
        if let Some(tx) = self.closed.take() {
            let _ = tx.send(self.ended.unwrap_or(Closed::Eof));
        }
    }
}

impl AsyncRead for Tracked {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let room = buf.remaining() > 0;
        let before = buf.filled().len();
        let poll = Pin::new(&mut self.inner).poll_read(cx, buf);
        if room && matches!(poll, Poll::Ready(Ok(()))) && buf.filled().len() == before {
            self.ended.get_or_insert(Closed::Eof);
        }
        self.watch(poll)
    }
}

impl AsyncWrite for Tracked {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        let poll = Pin::new(&mut self.inner).poll_write(cx, buf);
        self.watch(poll)
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        let poll = Pin::new(&mut self.inner).poll_flush(cx);
        self.watch(poll)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        let poll = Pin::new(&mut self.inner).poll_shutdown(cx);
        self.watch(poll)
    }

    fn poll_write_vectored(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bufs: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        let poll = Pin::new(&mut self.inner).poll_write_vectored(cx, bufs);
        self.watch(poll)
    }

    fn is_write_vectored(&self) -> bool {
        self.inner.is_write_vectored()
    }
}

/// An HTTP/2 channel over exactly this stream. The connector hands the stream
/// out once, so tonic can never reconnect behind the manager's back: when the
/// connection ends, calls fail and the manager builds a new channel.
pub async fn channel(
    stream: UnixStream,
    limit: Duration,
) -> Result<(Channel, oneshot::Receiver<Closed>), Fault> {
    let (tx, closed) = oneshot::channel();
    let slot = Arc::new(Mutex::new(Some(Tracked {
        inner: stream,
        closed: Some(tx),
        ended: None,
    })));
    let connector = tower::service_fn(move |_: Uri| {
        let taken = slot.lock().unwrap_or_else(|e| e.into_inner()).take();
        async move {
            taken
                .map(TokioIo::new)
                .ok_or_else(|| io::Error::from(io::ErrorKind::NotConnected))
        }
    });
    let channel = tokio::time::timeout(
        limit,
        Endpoint::from_static("http://plugin.invalid").connect_with_connector(connector),
    )
    .await
    .map_err(|_| Fault::TimedOut)?
    .map_err(|_| Fault::Unreachable)?;
    Ok((channel, closed))
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
    use std::os::unix::net::UnixListener;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicUsize, Ordering};

    use super::*;

    static N: AtomicUsize = AtomicUsize::new(0);

    /// A private directory with a bound socket `s.sock` of the given mode.
    struct Sock {
        dir: PathBuf,
        path: PathBuf,
        _listener: UnixListener,
    }

    fn sock(dir_mode: u32, sock_mode: u32) -> Sock {
        let dir = PathBuf::from(format!(
            "/tmp/zaaf-sock-{}-{}",
            std::process::id(),
            N.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::DirBuilder::new().mode(0o700).create(&dir).unwrap();
        let path = dir.join("s.sock");
        let listener = UnixListener::bind(&path).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(sock_mode)).unwrap();
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(dir_mode)).unwrap();
        Sock {
            dir,
            path,
            _listener: listener,
        }
    }

    impl Drop for Sock {
        fn drop(&mut self) {
            let _ = std::fs::set_permissions(&self.dir, std::fs::Permissions::from_mode(0o700));
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn def(path: &Path, peer_uid: Option<u32>) -> CompiledPluginServer {
        CompiledPluginServer {
            id: "s".into(),
            socket_path: path.to_string_lossy().into_owned(),
            max_in_flight: 64,
            queue_capacity: 128,
            queue_timeout_ms: 5,
            max_request_bytes: 32768,
            max_response_bytes: 16384,
            connect_timeout_ms: 200,
            circuit_failure_threshold: 5,
            circuit_open_ms: 10000,
            peer_uid,
        }
    }

    #[test]
    fn a_private_socket_in_a_private_directory_passes_and_reports_its_owner() {
        let s = sock(0o750, 0o660);
        let owner = std::fs::metadata(&s.dir).unwrap().uid();
        assert_eq!(check_path(&s.path), Ok(owner));
    }

    #[test]
    fn world_access_to_the_socket_is_unsafe() {
        for mode in [0o666, 0o662, 0o661, 0o664] {
            let s = sock(0o750, mode);
            assert_eq!(check_path(&s.path), Err(Fault::Unsafe), "{mode:o}");
        }
    }

    #[test]
    fn a_group_or_world_writable_parent_is_unsafe() {
        for mode in [0o770, 0o777, 0o730, 0o703] {
            let s = sock(mode, 0o660);
            assert_eq!(check_path(&s.path), Err(Fault::Unsafe), "{mode:o}");
        }
    }

    #[test]
    fn a_symlink_a_regular_file_and_a_symlinked_parent_are_unsafe() {
        let s = sock(0o750, 0o660);
        let link = s.dir.join("link.sock");
        std::os::unix::fs::symlink(&s.path, &link).unwrap();
        assert_eq!(check_path(&link), Err(Fault::Unsafe));
        let file = s.dir.join("plain");
        std::fs::write(&file, b"x").unwrap();
        assert_eq!(check_path(&file), Err(Fault::Unsafe));
        let dir_link = PathBuf::from(format!("{}-link", s.dir.display()));
        std::os::unix::fs::symlink(&s.dir, &dir_link).unwrap();
        let through = dir_link.join("s.sock");
        let result = check_path(&through);
        std::fs::remove_file(&dir_link).unwrap();
        assert_eq!(result, Err(Fault::Unsafe));
    }

    #[test]
    fn a_missing_socket_or_directory_is_unreachable() {
        let s = sock(0o750, 0o660);
        assert_eq!(
            check_path(&s.dir.join("absent.sock")),
            Err(Fault::Unreachable)
        );
        assert_eq!(
            check_path(&s.dir.join("no/such/dir/s.sock")),
            Err(Fault::Unreachable)
        );
    }

    #[test]
    fn a_regular_file_as_the_parent_directory_is_unsafe() {
        // The parent exists but is not a directory: refused as unsafe, not
        // reported as a missing socket.
        let s = sock(0o750, 0o660);
        let file = s.dir.join("plain");
        std::fs::write(&file, b"x").unwrap();
        assert_eq!(check_path(&file.join("s.sock")), Err(Fault::Unsafe));
    }

    #[test]
    fn a_root_peer_is_accepted_only_as_the_configured_uid_or_the_owner() {
        // (actual, configured, owner) -> (allowed, warn)
        let cases = [
            // Root as the socket owner or as the configured uid: allowed, warned.
            (0, None, 0, true, true),
            (0, Some(0), 0, true, true),
            (0, Some(0), 1000, true, true),
            // Root against a non-root owner or another configured uid: refused,
            // and no warning for a refused peer.
            (0, None, 1000, false, false),
            (0, Some(1000), 1000, false, false),
            (0, Some(1000), 0, false, false),
            // A non-root peer never warns.
            (1000, None, 1000, true, false),
            (1000, Some(1000), 0, true, false),
            (1000, Some(0), 1000, false, false),
            (1001, None, 1000, false, false),
        ];
        for (actual, expected, owner, allowed, warn_root) in cases {
            assert_eq!(
                judge_peer(actual, expected, owner),
                PeerVerdict { allowed, warn_root },
                "peer {actual}, configured {expected:?}, owner {owner}"
            );
            assert_eq!(peer_allowed(actual, expected, owner), allowed);
        }
        assert!(peer_allowed(0, None, 0));
    }

    #[test]
    fn only_a_timeout_error_is_a_timeout() {
        assert_eq!(
            io_fault(&io::Error::from(io::ErrorKind::TimedOut)),
            Fault::TimedOut
        );
        for kind in [
            io::ErrorKind::ConnectionRefused,
            io::ErrorKind::NotFound,
            io::ErrorKind::WouldBlock,
            io::ErrorKind::PermissionDenied,
        ] {
            assert_eq!(
                io_fault(&io::Error::from(kind)),
                Fault::Unreachable,
                "{kind:?}"
            );
        }
    }

    #[tokio::test]
    async fn a_connect_that_never_answers_times_out_within_the_limit() {
        // A connect that never completes stands in for a listener whose
        // backlog is full: that case is EAGAIN or ECONNREFUSED depending on
        // the OS, so it cannot pin the timeout branch deterministically.
        let started = std::time::Instant::now();
        let result = bounded(Duration::from_millis(30), std::future::pending()).await;
        assert_eq!(result.unwrap_err(), Fault::TimedOut);
        let took = started.elapsed();
        assert!(took >= Duration::from_millis(25), "{took:?}");
        assert!(took < Duration::from_secs(2), "{took:?}");
    }

    #[tokio::test]
    async fn a_connect_that_fails_is_unreachable_not_a_timeout() {
        let refused = async { Err(io::Error::from(io::ErrorKind::ConnectionRefused)) };
        assert_eq!(
            bounded(Duration::from_secs(5), refused).await.unwrap_err(),
            Fault::Unreachable
        );
        let slow = async { Err(io::Error::from(io::ErrorKind::TimedOut)) };
        assert_eq!(
            bounded(Duration::from_secs(5), slow).await.unwrap_err(),
            Fault::TimedOut
        );
    }

    #[test]
    fn the_peer_must_be_the_configured_uid_or_the_socket_owner() {
        assert!(peer_allowed(1000, None, 1000));
        assert!(!peer_allowed(0, None, 1000));
        assert!(peer_allowed(0, Some(0), 1000));
        assert!(!peer_allowed(1000, Some(1001), 1000));
    }

    #[test]
    fn faults_have_a_disconnect_reason_and_an_error_code() {
        assert_eq!(
            [Fault::Unsafe, Fault::Unreachable, Fault::TimedOut].map(Fault::reason),
            ["socket_unsafe", "reset", "timeout"]
        );
        assert_eq!(
            [Fault::Unsafe, Fault::Unreachable, Fault::TimedOut].map(Fault::error),
            ["socket_unsafe", "unreachable", "timeout"]
        );
    }

    #[tokio::test]
    async fn open_connects_to_a_private_socket_and_refuses_a_foreign_peer_uid() {
        let s = sock(0o750, 0o660);
        let owner = std::fs::metadata(&s.dir).unwrap().uid();
        assert!(open(&def(&s.path, None)).await.is_ok());
        assert!(open(&def(&s.path, Some(owner))).await.is_ok());
        assert_eq!(
            open(&def(&s.path, Some(owner + 1))).await.unwrap_err(),
            Fault::Unsafe
        );
        let unsafe_mode = sock(0o750, 0o666);
        assert_eq!(
            open(&def(&unsafe_mode.path, None)).await.unwrap_err(),
            Fault::Unsafe
        );
        assert_eq!(
            open(&def(&s.dir.join("absent.sock"), None))
                .await
                .unwrap_err(),
            Fault::Unreachable
        );
    }

    fn tracked(stream: UnixStream) -> (Tracked, oneshot::Receiver<Closed>) {
        let (tx, rx) = oneshot::channel();
        let tracked = Tracked {
            inner: stream,
            closed: Some(tx),
            ended: None,
        };
        (tracked, rx)
    }

    #[tokio::test]
    async fn dropping_the_tracked_stream_fires_the_close_signal() {
        // Closed from this side: reported as a clean close.
        let (a, _b) = UnixStream::pair().unwrap();
        let (tracked, rx) = tracked(a);
        drop(tracked);
        assert_eq!(rx.await, Ok(Closed::Eof));
    }

    #[tokio::test]
    async fn a_peer_that_closes_ends_the_stream_with_eof() {
        use tokio::io::AsyncReadExt;
        let (a, b) = UnixStream::pair().unwrap();
        let (mut tracked, rx) = tracked(a);
        drop(b);
        let mut buf = [0u8; 8];
        assert_eq!(tracked.read(&mut buf).await.unwrap(), 0);
        drop(tracked);
        assert_eq!(rx.await, Ok(Closed::Eof));
    }

    #[tokio::test]
    async fn an_io_error_ends_the_stream_with_a_reset() {
        use tokio::io::AsyncWriteExt;
        let (a, b) = UnixStream::pair().unwrap();
        let (mut tracked, rx) = tracked(a);
        drop(b);
        // Writing to a peer that is gone fails (broken pipe).
        let mut failed = false;
        for _ in 0..8 {
            if tracked.write_all(&[0u8; 1024]).await.is_err() {
                failed = true;
                break;
            }
        }
        assert!(failed, "a write to a closed peer fails");
        drop(tracked);
        assert_eq!(rx.await, Ok(Closed::Reset));
    }

    #[test]
    fn closed_streams_have_a_disconnect_reason() {
        assert_eq!(
            [Closed::Eof, Closed::Reset].map(Closed::reason),
            ["eof", "reset"]
        );
    }
}
