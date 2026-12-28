//! What the gateway's cache design assumes about Pingora 0.9.1's cache phases.
//!
//! Each test is one of the open items V1 to V14 of the E4 design, run against a
//! small proxy built only from Pingora's own cache hooks and a deliberately
//! simple, non-streaming, unbounded store. Nothing here is gateway code: the
//! file tells whoever changes the Pingora version, or the design, whether a
//! stated assumption still holds. A test that fails after an upgrade means the
//! design has to be reconsidered, not that the test is stale.

use std::collections::HashMap;
use std::io::{Read, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime};

use async_trait::async_trait;
use bytes::Bytes;
use pingora::cache::key::{CacheHashKey, HashBinary};
use pingora::cache::lock::{CacheKeyLockImpl, CacheLock};
use pingora::cache::predictor::{CacheablePredictor, Predictor};
use pingora::cache::storage::{
    HandleHit, HandleMiss, HitHandler, MissFinishType, MissHandler, PurgeOutcome, PurgeTarget,
    PurgeType, Storage,
};
use pingora::cache::trace::SpanHandle;
use pingora::cache::{
    CacheKey, CacheMeta, CacheOptionOverrides, CachePhase, ForcedFreshness, NoCacheReason,
    RespCacheable,
};
use pingora::http::{RequestHeader, ResponseHeader};
use pingora::proxy::{ProxyHttp, Session, http_proxy_service};
use pingora::server::Server;
use pingora::upstreams::peer::HttpPeer;
use pingora::{Error, ErrorType, Result};

// ---------------------------------------------------------------------------
// A store that does not stream partial writes (the design's D17).

type Stored = (Vec<u8>, Vec<u8>, Bytes);

struct SpikeStore {
    entries: Mutex<HashMap<HashBinary, Stored>>,
    /// The primary key text (`port|target`) of every committed fill.
    committed: Mutex<Vec<String>>,
    updates: AtomicUsize,
    purges: AtomicUsize,
}

impl SpikeStore {
    /// Commits made for the upstream on `port`; tests run side by side, so a
    /// global count would mix them.
    fn commits_for(&self, port: u16) -> usize {
        let prefix = format!("{port}|");
        self.committed
            .lock()
            .unwrap()
            .iter()
            .filter(|k| k.starts_with(&prefix))
            .count()
    }
}

struct SpikeHit {
    body: Option<Bytes>,
}

struct SpikeMiss {
    key: HashBinary,
    primary: String,
    meta: (Vec<u8>, Vec<u8>),
    body: Vec<u8>,
    store: &'static SpikeStore,
}

#[async_trait]
impl HandleHit for SpikeHit {
    async fn read_body(&mut self) -> Result<Option<Bytes>> {
        Ok(self.body.take())
    }
    async fn finish(
        self: Box<Self>,
        _storage: &'static (dyn Storage + Sync),
        _key: &CacheKey,
        _trace: &SpanHandle,
    ) -> Result<()> {
        Ok(())
    }
    fn as_any(&self) -> &(dyn std::any::Any + Send + Sync) {
        self
    }
    fn as_any_mut(&mut self) -> &mut (dyn std::any::Any + Send + Sync) {
        self
    }
}

#[async_trait]
impl HandleMiss for SpikeMiss {
    async fn write_body(&mut self, data: Bytes, _eof: bool) -> Result<()> {
        self.body.extend_from_slice(&data);
        Ok(())
    }
    async fn finish(self: Box<Self>) -> Result<MissFinishType> {
        let size = self.body.len();
        self.store
            .committed
            .lock()
            .unwrap()
            .push(self.primary.clone());
        self.store
            .entries
            .lock()
            .unwrap()
            .insert(self.key, (self.meta.0, self.meta.1, Bytes::from(self.body)));
        Ok(MissFinishType::Created(size))
    }
}

#[async_trait]
impl Storage for SpikeStore {
    async fn lookup(
        &'static self,
        key: &CacheKey,
        _trace: &SpanHandle,
    ) -> Result<Option<(CacheMeta, HitHandler)>> {
        let map = self.entries.lock().unwrap();
        let Some((internal, header, body)) = map.get(&key.combined_bin()) else {
            return Ok(None);
        };
        let meta = CacheMeta::deserialize(internal, header)?;
        let hit: HitHandler = Box::new(SpikeHit {
            body: Some(body.clone()),
        });
        Ok(Some((meta, hit)))
    }

    async fn get_miss_handler(
        &'static self,
        key: &CacheKey,
        meta: &CacheMeta,
        _trace: &SpanHandle,
    ) -> Result<MissHandler> {
        Ok(Box::new(SpikeMiss {
            key: key.combined_bin(),
            primary: String::from_utf8_lossy(key.primary_key()).to_string(),
            meta: meta.serialize()?,
            body: Vec::new(),
            store: self,
        }))
    }

    async fn purge(
        &'static self,
        target: PurgeTarget<'_>,
        _purge_type: PurgeType,
        _trace: &SpanHandle,
    ) -> Result<PurgeOutcome> {
        self.purges.fetch_add(1, Ordering::SeqCst);
        let hash = target.key().combined_bin();
        let removed = self.entries.lock().unwrap().remove(&hash).is_some();
        Ok(if removed {
            PurgeOutcome::Purged(None)
        } else {
            PurgeOutcome::NotFound
        })
    }

    async fn update_meta(
        &'static self,
        key: &CacheKey,
        meta: &CacheMeta,
        _trace: &SpanHandle,
    ) -> Result<bool> {
        self.updates.fetch_add(1, Ordering::SeqCst);
        let mut map = self.entries.lock().unwrap();
        match map.get_mut(&key.combined_bin()) {
            Some(entry) => {
                let (internal, header) = meta.serialize()?;
                entry.0 = internal;
                entry.1 = header;
                Ok(true)
            }
            None => Ok(false),
        }
    }

    fn as_any(&self) -> &(dyn std::any::Any + Send + Sync + 'static) {
        self
    }
}

// ---------------------------------------------------------------------------
// A proxy that is only Pingora's cache hooks.

const MAX_BODY: usize = 1024;
const LOCK_AGE: Duration = Duration::from_millis(600);

/// Facts the proxy records for the test to read.
#[derive(Default)]
struct Facts {
    /// `(upstream port, path, cache phase at logging time)`
    phases: Mutex<Vec<(u16, String, &'static str)>>,
    /// `(upstream port, reason)` for every `response_cache_filter` verdict that was a refusal.
    refusals: Mutex<Vec<(u16, &'static str)>>,
}

struct SpikeProxy {
    store: &'static SpikeStore,
    lock: &'static CacheKeyLockImpl,
    predictor: &'static (dyn CacheablePredictor + Sync),
    facts: &'static Facts,
}

#[derive(Default)]
struct Ctx {
    upstream: u16,
    /// Bytes of the upstream body seen so far (the mitigation of V3).
    body_seen: usize,
}

fn header<'a>(request: &'a RequestHeader, name: &str) -> Option<&'a str> {
    request.headers.get(name).and_then(|v| v.to_str().ok())
}

#[async_trait]
impl ProxyHttp for SpikeProxy {
    type CTX = Ctx;

    fn new_ctx(&self) -> Ctx {
        Ctx::default()
    }

    async fn upstream_peer(&self, session: &mut Session, ctx: &mut Ctx) -> Result<Box<HttpPeer>> {
        let port = header(session.req_header(), "x-spike-upstream")
            .and_then(|v| v.parse::<u16>().ok())
            .ok_or_else(|| Error::explain(ErrorType::InternalError, "no upstream"))?;
        ctx.upstream = port;
        Ok(Box::new(HttpPeer::new(
            ("127.0.0.1", port),
            false,
            String::new(),
        )))
    }

    fn request_cache_filter(&self, session: &mut Session, ctx: &mut Ctx) -> Result<()> {
        ctx.upstream = header(session.req_header(), "x-spike-upstream")
            .and_then(|v| v.parse().ok())
            .unwrap_or(0);
        let method = session.req_header().method.as_str().to_string();
        let mut overrides = CacheOptionOverrides::default();
        overrides.wait_timeout = Some(LOCK_AGE * 3);
        match method.as_str() {
            "GET" => {
                session.cache.enable(
                    self.store,
                    None,
                    Some(self.predictor),
                    Some(self.lock),
                    Some(overrides),
                );
                session.cache.set_max_file_size_bytes(MAX_BODY);
            }
            // V4: no lock at all, no predictor.
            "HEAD" => session.cache.enable(self.store, None, None, None, None),
            _ => {}
        }
        Ok(())
    }

    fn cache_key_callback(&self, session: &Session, ctx: &mut Ctx) -> Result<CacheKey> {
        let uri = session.req_header().uri.to_string();
        Ok(CacheKey::new(format!("{}|{uri}", ctx.upstream), ""))
    }

    fn cache_miss(&self, session: &mut Session, _ctx: &mut Ctx) {
        if session.req_header().method == pingora::http::Method::HEAD {
            session.cache.disable(NoCacheReason::Custom("head_miss"));
        } else {
            session.cache.cache_miss();
        }
    }

    async fn cache_hit_filter(
        &self,
        session: &mut Session,
        _meta: &CacheMeta,
        _hit: &mut HitHandler,
        is_fresh: bool,
        _ctx: &mut Ctx,
    ) -> Result<Option<ForcedFreshness>> {
        if !is_fresh && session.req_header().method == pingora::http::Method::HEAD {
            return Ok(Some(ForcedFreshness::ForceMiss));
        }
        Ok(None)
    }

    fn response_cache_filter(
        &self,
        _session: &Session,
        resp: &ResponseHeader,
        ctx: &mut Ctx,
    ) -> Result<RespCacheable> {
        if resp.status.as_u16() != 200 {
            self.facts
                .refusals
                .lock()
                .unwrap()
                .push((ctx.upstream, "status"));
            return Ok(RespCacheable::Uncacheable(NoCacheReason::Custom("status")));
        }
        let ttl = resp
            .headers
            .get("x-ttl")
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.parse::<u64>().ok())
            .unwrap_or(60);
        let now = SystemTime::now();
        let mut meta = CacheMeta::new(now + Duration::from_secs(ttl), now, 0, 0, resp.clone());
        // V5: the reference epoch moves back by the age the response already had.
        if let Some(age) = resp
            .headers
            .get("age")
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.parse::<u64>().ok())
        {
            meta.set_epoch_override(now - Duration::from_secs(age));
        }
        Ok(RespCacheable::Cacheable(meta))
    }

    /// The mitigation of V3: Pingora's own size check runs after this hook and
    /// ends in a storage error, which releases the waiters one writer after
    /// another. Counting here and disabling with `ResponseTooLarge` first
    /// releases them together.
    fn upstream_response_body_filter(
        &self,
        session: &mut Session,
        body: &mut Option<Bytes>,
        _end_of_stream: bool,
        ctx: &mut Ctx,
    ) -> Result<Option<Duration>> {
        if header(session.req_header(), "x-spike-mitigate").is_none() {
            return Ok(None);
        }
        ctx.body_seen += body.as_ref().map_or(0, |b| b.len());
        if ctx.body_seen > MAX_BODY && session.cache.enabled() {
            session
                .cache
                .response_became_uncacheable(NoCacheReason::ResponseTooLarge);
            session.cache.disable(NoCacheReason::ResponseTooLarge);
        }
        Ok(None)
    }

    fn should_serve_stale(
        &self,
        _session: &mut Session,
        _ctx: &mut Ctx,
        _error: Option<&Error>,
    ) -> bool {
        false
    }

    async fn logging(&self, session: &mut Session, _e: Option<&Error>, ctx: &mut Ctx) {
        let path = session.req_header().uri.path().to_string();
        self.facts.phases.lock().unwrap().push((
            ctx.upstream,
            path,
            phase_name(session.cache.phase()),
        ));
    }
}

fn phase_name(phase: CachePhase) -> &'static str {
    phase.as_str()
}

struct Rig {
    port: u16,
    store: &'static SpikeStore,
    facts: &'static Facts,
}

/// One proxy for the whole test binary; each test uses its own upstream port,
/// which is part of the cache key.
fn rig() -> &'static Rig {
    static RIG: OnceLock<Rig> = OnceLock::new();
    RIG.get_or_init(|| {
        let store: &'static SpikeStore = Box::leak(Box::new(SpikeStore {
            entries: Mutex::new(HashMap::new()),
            committed: Mutex::new(Vec::new()),
            updates: AtomicUsize::new(0),
            purges: AtomicUsize::new(0),
        }));
        let lock: &'static CacheKeyLockImpl = Box::leak(CacheLock::new_boxed(LOCK_AGE));
        let predictor: &'static (dyn CacheablePredictor + Sync) =
            Box::leak(Box::new(Predictor::<16>::new(128, None)));
        let facts: &'static Facts = Box::leak(Box::new(Facts::default()));
        let port = {
            let l = TcpListener::bind("127.0.0.1:0").unwrap();
            l.local_addr().unwrap().port()
        };
        std::thread::spawn(move || {
            let mut server = Server::new(None).unwrap();
            server.bootstrap();
            let mut service = http_proxy_service(
                &server.configuration,
                SpikeProxy {
                    store,
                    lock,
                    predictor,
                    facts,
                },
            );
            service.add_tcp(&format!("127.0.0.1:{port}"));
            server.add_service(service);
            server.run_forever();
        });
        for _ in 0..100 {
            if TcpStream::connect(("127.0.0.1", port)).is_ok() {
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        Rig { port, store, facts }
    })
}

// ---------------------------------------------------------------------------
// An upstream and a client, both blocking and one connection per request.

#[derive(Clone, Debug)]
struct Seen {
    method: String,
    target: String,
    headers: Vec<(String, String)>,
}

enum Reply {
    Full {
        status: u16,
        headers: Vec<(&'static str, String)>,
        body: Vec<u8>,
    },
    /// Chunked body, `gap` between chunks.
    Chunked {
        headers: Vec<(&'static str, String)>,
        chunks: Vec<Vec<u8>>,
        gap: Duration,
    },
}

fn full(headers: &[(&'static str, &str)], body: &[u8]) -> Reply {
    Reply::Full {
        status: 200,
        headers: headers.iter().map(|(n, v)| (*n, v.to_string())).collect(),
        body: body.to_vec(),
    }
}

struct Upstream {
    port: u16,
    seen: Arc<Mutex<Vec<Seen>>>,
}

impl Upstream {
    fn count(&self, method: &str) -> usize {
        self.seen
            .lock()
            .unwrap()
            .iter()
            .filter(|s| s.method == method)
            .count()
    }
}

fn spawn_upstream(handler: impl Fn(&Seen, usize) -> Reply + Send + Sync + 'static) -> Upstream {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let seen: Arc<Mutex<Vec<Seen>>> = Arc::default();
    let handler = Arc::new(handler);
    let log = Arc::clone(&seen);
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { return };
            let handler = Arc::clone(&handler);
            let log = Arc::clone(&log);
            std::thread::spawn(move || {
                let mut head = Vec::new();
                let mut byte = [0u8; 1];
                while !head.ends_with(b"\r\n\r\n") {
                    if stream.read(&mut byte).unwrap_or(0) == 0 {
                        return;
                    }
                    head.push(byte[0]);
                }
                let text = String::from_utf8_lossy(&head).to_string();
                let mut lines = text.split("\r\n");
                let request_line = lines.next().unwrap_or_default();
                let mut parts = request_line.split(' ');
                let method = parts.next().unwrap_or_default().to_string();
                let target = parts.next().unwrap_or_default().to_string();
                let headers = lines
                    .filter_map(|l| l.split_once(':'))
                    .map(|(n, v)| (n.trim().to_ascii_lowercase(), v.trim().to_string()))
                    .collect();
                let seen_one = Seen {
                    method: method.clone(),
                    target,
                    headers,
                };
                let index = {
                    let mut log = log.lock().unwrap();
                    log.push(seen_one.clone());
                    log.len() - 1
                };
                let reply = handler(&seen_one, index);
                let _ = write_reply(&mut stream, reply, method == "HEAD");
                let _ = stream.shutdown(Shutdown::Both);
            });
        }
    });
    Upstream { port, seen }
}

fn write_reply(stream: &mut TcpStream, reply: Reply, head_only: bool) -> std::io::Result<()> {
    match reply {
        Reply::Full {
            status,
            headers,
            body,
        } => {
            let mut out = format!("HTTP/1.1 {status} X\r\nconnection: close\r\n");
            for (n, v) in &headers {
                out.push_str(&format!("{n}: {v}\r\n"));
            }
            if !headers
                .iter()
                .any(|(n, _)| n.eq_ignore_ascii_case("content-length"))
            {
                out.push_str(&format!("content-length: {}\r\n", body.len()));
            }
            out.push_str("\r\n");
            stream.write_all(out.as_bytes())?;
            if !head_only {
                stream.write_all(&body)?;
            }
        }
        Reply::Chunked {
            headers,
            chunks,
            gap,
        } => {
            let mut out = String::from(
                "HTTP/1.1 200 X\r\nconnection: close\r\ntransfer-encoding: chunked\r\n",
            );
            for (n, v) in &headers {
                out.push_str(&format!("{n}: {v}\r\n"));
            }
            out.push_str("\r\n");
            stream.write_all(out.as_bytes())?;
            for chunk in chunks {
                stream.write_all(format!("{:x}\r\n", chunk.len()).as_bytes())?;
                stream.write_all(&chunk)?;
                stream.write_all(b"\r\n")?;
                stream.flush()?;
                std::thread::sleep(gap);
            }
            stream.write_all(b"0\r\n\r\n")?;
        }
    }
    stream.flush()
}

#[derive(Debug)]
struct Answer {
    status: u16,
    headers: Vec<(String, String)>,
    body: Vec<u8>,
}

impl Answer {
    fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(n, _)| n == name)
            .map(|(_, v)| v.as_str())
    }
}

fn get(upstream: &Upstream, method: &str, path: &str, extra: &[(&str, &str)]) -> Answer {
    request(upstream.port, method, path, extra, None)
}

/// Sends the request and reads the answer; with `hang_up_after`, closes the
/// connection that long after sending, without reading.
fn request(
    upstream_port: u16,
    method: &str,
    path: &str,
    extra: &[(&str, &str)],
    hang_up_after: Option<Duration>,
) -> Answer {
    let mut stream = TcpStream::connect(("127.0.0.1", rig().port)).unwrap();
    stream
        .set_read_timeout(Some(Duration::from_secs(20)))
        .unwrap();
    let mut head = format!(
        "{method} {path} HTTP/1.1\r\nhost: spike\r\nconnection: close\r\nx-spike-upstream: {upstream_port}\r\n"
    );
    for (n, v) in extra {
        head.push_str(&format!("{n}: {v}\r\n"));
    }
    head.push_str("\r\n");
    stream.write_all(head.as_bytes()).unwrap();
    if let Some(after) = hang_up_after {
        std::thread::sleep(after);
        let _ = stream.shutdown(Shutdown::Both);
        return Answer {
            status: 0,
            headers: vec![],
            body: vec![],
        };
    }
    let mut raw = Vec::new();
    let _ = stream.read_to_end(&mut raw);
    parse_answer(&raw, method == "HEAD")
}

fn parse_answer(raw: &[u8], head_only: bool) -> Answer {
    let split = raw
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .unwrap_or_else(|| panic!("no head in {:?}", String::from_utf8_lossy(raw)));
    let text = String::from_utf8_lossy(&raw[..split]).to_string();
    let mut lines = text.split("\r\n");
    let status = lines
        .next()
        .and_then(|l| l.split(' ').nth(1))
        .and_then(|s| s.parse().ok())
        .unwrap_or(0);
    let headers: Vec<(String, String)> = lines
        .filter_map(|l| l.split_once(':'))
        .map(|(n, v)| (n.trim().to_ascii_lowercase(), v.trim().to_string()))
        .collect();
    let mut body = raw[split + 4..].to_vec();
    let chunked = headers
        .iter()
        .any(|(n, v)| n == "transfer-encoding" && v.contains("chunked"));
    if chunked && !head_only {
        body = unchunk(&body);
    }
    Answer {
        status,
        headers,
        body,
    }
}

fn unchunk(mut data: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    loop {
        let Some(end) = data.windows(2).position(|w| w == b"\r\n") else {
            return out;
        };
        let size =
            usize::from_str_radix(std::str::from_utf8(&data[..end]).unwrap_or("0").trim(), 16)
                .unwrap_or(0);
        data = &data[end + 2..];
        if size == 0 || data.len() < size {
            return out;
        }
        out.extend_from_slice(&data[..size]);
        data = &data[(size + 2).min(data.len())..];
    }
}

fn phases_of(upstream: &Upstream) -> Vec<&'static str> {
    rig()
        .facts
        .phases
        .lock()
        .unwrap()
        .iter()
        .filter(|(port, _, _)| *port == upstream.port)
        .map(|(_, _, phase)| *phase)
        .collect()
}

fn wait_until(what: &str, mut ready: impl FnMut() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline {
        if ready() {
            return;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    panic!("timed out waiting for {what}");
}

fn concurrently(n: usize, work: impl Fn(usize) -> Answer + Send + Sync + 'static) -> Vec<Answer> {
    let work = Arc::new(work);
    let handles: Vec<_> = (0..n)
        .map(|i| {
            let work = Arc::clone(&work);
            std::thread::spawn(move || work(i))
        })
        .collect();
    handles.into_iter().map(|h| h.join().unwrap()).collect()
}

// ---------------------------------------------------------------------------
// V3: oversize.

/// 20 clients ask for one cold key whose answer is chunked, 3200 bytes against
/// a cap of 1024. Returns the answers, how long the whole herd took, and the
/// upstream's port.
fn oversize_herd(
    path: &'static str,
    extra: &'static [(&'static str, &'static str)],
) -> (Vec<Answer>, Duration, u16) {
    let chunk = vec![b'x'; 400];
    let upstream = spawn_upstream(move |_, _| Reply::Chunked {
        headers: vec![("x-ttl", "60".into())],
        chunks: vec![chunk.clone(); 8],
        gap: Duration::from_millis(100),
    });
    let port = upstream.port;
    let started = Instant::now();
    let answers = concurrently(20, move |_| request(port, "GET", path, extra, None));
    (answers, started.elapsed(), port)
}

/// A chunked response above the cap reaches every client whole and stores
/// nothing, with or without the hook. Without it the waiters are released one
/// writer after another (the writer and two retries); with it they are released
/// together, so the herd finishes sooner. Every waiter goes upstream in both
/// cases, because the object cannot be cached: the difference is the wait.
#[test]
fn v3_the_hook_releases_oversize_waiters_together() {
    let (plain, plain_time, plain_port) = oversize_herd("/big", &[]);
    let (hooked, hooked_time, hooked_port) =
        oversize_herd("/big-hook", &[("x-spike-mitigate", "1")]);
    for answer in plain.iter().chain(&hooked) {
        assert_eq!(answer.status, 200);
        assert_eq!(answer.body.len(), 3200, "every client gets the whole body");
    }
    assert_eq!(rig().store.commits_for(plain_port), 0, "nothing stored");
    assert_eq!(rig().store.commits_for(hooked_port), 0, "nothing stored");
    eprintln!("V3 herd of 20: without the hook {plain_time:?}, with the hook {hooked_time:?}");
    assert!(
        plain_time >= hooked_time + Duration::from_millis(150),
        "the hook should save about two failed fills: {plain_time:?} against {hooked_time:?}"
    );
}

/// A known `Content-Length` above the cap is not buffered at all.
#[test]
fn v3_oversize_by_content_length_is_not_stored() {
    let upstream = spawn_upstream(|_, _| full(&[("x-ttl", "60")], &vec![b'y'; 2000]));
    let first = get(&upstream, "GET", "/len", &[]);
    let second = get(&upstream, "GET", "/len", &[]);
    assert_eq!((first.body.len(), second.body.len()), (2000, 2000));
    assert_eq!(upstream.count("GET"), 2);
}

// ---------------------------------------------------------------------------
// V4: HEAD reads, never fills, never takes the lock.

#[test]
fn v4_head_miss_goes_upstream_as_head_and_a_head_hit_needs_no_lock() {
    let upstream = spawn_upstream(|_, _| full(&[("x-ttl", "60"), ("etag", "\"a\"")], b"hello"));
    let head = get(&upstream, "HEAD", "/h", &[]);
    assert_eq!(head.status, 200);
    assert_eq!(
        upstream.seen.lock().unwrap()[0].method,
        "HEAD",
        "stays HEAD upstream"
    );
    // The HEAD did not fill: a GET is a miss and goes upstream as GET.
    let first = get(&upstream, "GET", "/h", &[]);
    assert_eq!(first.body, b"hello");
    assert_eq!(upstream.count("GET"), 1);
    // Now the entry exists: HEAD is a hit without a lock and without a body.
    let head = get(&upstream, "HEAD", "/h", &[]);
    assert_eq!(head.status, 200);
    assert!(head.body.is_empty());
    assert_eq!(
        upstream.seen.lock().unwrap().len(),
        2,
        "HEAD hit made no upstream request"
    );
    let phases = phases_of(&upstream);
    assert_eq!(phases.last().copied(), Some("hit"));
}

// ---------------------------------------------------------------------------
// V5: Age on a hit.

#[test]
fn v5_a_hit_carries_age_from_the_epoch_override() {
    let upstream = spawn_upstream(|_, _| full(&[("x-ttl", "60"), ("age", "30")], b"aged"));
    let _miss = get(&upstream, "GET", "/age", &[]);
    let hit = get(&upstream, "GET", "/age", &[]);
    let age: u64 = hit.header("age").expect("a hit has Age").parse().unwrap();
    assert!((30..=32).contains(&age), "Age was {age}");
    assert_eq!(upstream.count("GET"), 1);
}

// ---------------------------------------------------------------------------
// V8: the lock. One writer, waiters released together, the age timeout wakes them.

#[test]
fn v8_one_fill_serves_all_waiters() {
    let upstream = spawn_upstream(|_, _| {
        std::thread::sleep(Duration::from_millis(150));
        full(&[("x-ttl", "60")], b"coalesced")
    });
    let port = upstream.port;
    let answers = concurrently(30, move |_| request(port, "GET", "/c", &[], None));
    assert!(answers.iter().all(|a| a.body == b"coalesced"));
    assert_eq!(upstream.count("GET"), 1);
}

/// A writer slower than the lock age: waiters compete again after the age
/// timeout (twice at most), then go upstream uncached. Nobody fails, and the
/// upstream sees at most one request per client, which is what it would see
/// without a cache: the cache never adds upstream requests, it only fails to
/// remove them. It is NOT limited to three upstream requests.
#[test]
fn v8_a_slow_writer_lets_waiters_recompete_at_most_twice() {
    let upstream = spawn_upstream(|_, _| {
        std::thread::sleep(Duration::from_millis(1500));
        full(&[("x-ttl", "60")], b"slow")
    });
    let port = upstream.port;
    let times = Arc::new(Mutex::new(Vec::new()));
    let seen = Arc::clone(&times);
    let answers = concurrently(12, move |_| {
        let started = Instant::now();
        let answer = request(port, "GET", "/slow", &[], None);
        seen.lock().unwrap().push(started.elapsed());
        answer
    });
    assert!(answers.iter().all(|a| a.status == 200 && a.body == b"slow"));
    let n = upstream.count("GET");
    let slowest = times.lock().unwrap().iter().max().copied().unwrap();
    eprintln!("V8 slow writer: {n} upstream requests for 12 clients, slowest {slowest:?}");
    // The time bound is what the design relies on instead of a count: some
    // client waited for the lock (past the 1.5 s the upstream takes) and then
    // went upstream itself, and none waited longer than `wait_timeout`
    // (3 x the lock age) plus one upstream answer, with margin.
    // The design's first claim was "at most three upstream requests". It is
    // false on 0.9.1: past the lock age the waiters do not stay behind one
    // writer, so more than three reach the upstream. The test pins that, so a
    // Pingora version that does cap the herd shows up as a failure here and
    // lets the design (A10, A11, D17) be reconsidered. It is never more than
    // one request per client.
    assert!(n > 3, "{n} upstream requests: the herd is capped after all");
    assert!(n <= 12, "{n}");
    assert!(
        slowest >= Duration::from_millis(1800),
        "{slowest:?}: nobody waited behind the lock"
    );
    assert!(
        slowest <= LOCK_AGE * 3 + Duration::from_millis(1500) + Duration::from_millis(1700),
        "{slowest:?}: a waiter waited longer than 3 x the lock age plus an upstream answer"
    );
}

// ---------------------------------------------------------------------------
// V2: the client of a miss goes away.

#[test]
fn v2_a_client_that_hangs_up_during_a_miss_leaves_no_entry_and_one_waiter_takes_over() {
    let upstream = spawn_upstream(|_, index| {
        if index == 0 {
            Reply::Chunked {
                headers: vec![("x-ttl", "60".into())],
                chunks: vec![vec![b'a'; 100]; 6],
                gap: Duration::from_millis(100),
            }
        } else {
            full(&[("x-ttl", "60")], b"second")
        }
    });
    let port = upstream.port;
    let writer = std::thread::spawn(move || {
        request(
            port,
            "GET",
            "/cancel",
            &[],
            Some(Duration::from_millis(150)),
        )
    });
    // The writer is the request the upstream saw first; only then does the waiter start.
    wait_until("the writer's upstream request", || {
        upstream.count("GET") == 1
    });
    let waiter = std::thread::spawn(move || request(port, "GET", "/cancel", &[], None));
    writer.join().unwrap();
    let answer = waiter.join().unwrap();
    assert_eq!(answer.status, 200);
    assert!(upstream.count("GET") <= 2, "{}", upstream.count("GET"));
    // The hung-up writer's fill was dropped; only the waiter's own fill is stored.
    wait_until("the waiter's fill", || rig().store.commits_for(port) == 1);
    assert_eq!(rig().store.commits_for(port), 1);
    assert_eq!(get(&upstream, "GET", "/cancel", &[]).body, b"second");
    assert!(upstream.count("GET") <= 2);
}

// ---------------------------------------------------------------------------
// V7: a 304 during revalidation.

#[test]
fn v7_revalidation_sends_the_stored_validator_and_a_304_refreshes_the_entry() {
    let upstream = spawn_upstream(|seen, index| {
        let conditional = seen.headers.iter().any(|(n, _)| n == "if-none-match");
        if index == 0 {
            full(
                &[
                    ("x-ttl", "1"),
                    ("etag", "\"v1\""),
                    ("x-marker", "first"),
                    ("cache-control", "max-age=1"),
                ],
                b"body",
            )
        } else if conditional {
            // A 304 that carries a new `cache-control` and a header of its own.
            Reply::Full {
                status: 304,
                headers: vec![
                    ("etag", "\"v1\"".into()),
                    ("x-ttl", "60".into()),
                    ("x-marker", "from-the-304".into()),
                    ("cache-control", "max-age=77".into()),
                ],
                body: vec![],
            }
        } else {
            full(&[("x-ttl", "60"), ("etag", "\"v2\"")], b"other")
        }
    });
    let first = get(&upstream, "GET", "/reval", &[]);
    assert_eq!(first.body, b"body");
    assert_eq!(first.header("x-marker"), Some("first"));
    std::thread::sleep(Duration::from_millis(1100));
    let second = get(&upstream, "GET", "/reval", &[("if-none-match", "\"zzz\"")]);
    assert_eq!(
        second.body, b"body",
        "the stored body answered after the 304"
    );
    assert_eq!(upstream.seen.lock().unwrap()[1].target, "/reval");
    let seen = upstream.seen.lock().unwrap().clone();
    assert_eq!(seen.len(), 2);
    let validators: Vec<&str> = seen[1]
        .headers
        .iter()
        .filter(|(n, _)| n == "if-none-match")
        .map(|(_, v)| v.as_str())
        .collect();
    assert_eq!(
        validators,
        vec!["\"v1\""],
        "the client's validator is replaced by the stored one"
    );
    // Pingora merges `cache-control`, `expires`, `cache-tag`, `cdn-cache-control`
    // and `etag` from the 304 into the stored head and nothing else: the
    // answer has the 304's `cache-control` and the stored `x-marker`. This is
    // why the gateway keeps the raw 304 itself and decides from that.
    assert_eq!(second.header("cache-control"), Some("max-age=77"));
    assert_eq!(second.header("x-marker"), Some("first"));
    // The entry was refreshed: the next request is a hit and the upstream is
    // not asked again (a stale entry would have been revalidated a third time).
    let third = get(&upstream, "GET", "/reval", &[]);
    assert_eq!(third.body, b"body");
    assert_eq!(third.header("x-marker"), Some("first"));
    assert_eq!(
        upstream.seen.lock().unwrap().len(),
        2,
        "the refreshed entry answered without the upstream"
    );
    assert_eq!(phases_of(&upstream).last().copied(), Some("hit"));
    assert!(
        rig().store.updates.load(Ordering::SeqCst) >= 1,
        "the 304 updated the stored head"
    );
}

// ---------------------------------------------------------------------------
// V9: the predictor remembers only what it is told to.

#[test]
fn v9_a_marked_key_skips_the_lookup_and_a_cacheable_answer_clears_the_mark() {
    let predictor = Predictor::<4>::new(16, Some(|reason| reason == "status"));
    let key = CacheKey::new("k", "");
    assert!(predictor.cacheable_prediction(&key));
    // The skip function returns true for "status": not remembered.
    assert_eq!(
        predictor.mark_uncacheable(&key, NoCacheReason::Custom("status")),
        None
    );
    assert!(predictor.cacheable_prediction(&key));
    // Any other custom reason is remembered.
    assert_eq!(
        predictor.mark_uncacheable(&key, NoCacheReason::Custom("set_cookie")),
        Some(true)
    );
    assert!(!predictor.cacheable_prediction(&key));
    // `mark_cacheable` returns false when it removed a mark and true when there
    // was none (the reverse of its documentation); the design ignores the value.
    assert!(!predictor.mark_cacheable(&key));
    assert!(predictor.cacheable_prediction(&key));
    assert!(predictor.mark_cacheable(&key));
}

// ---------------------------------------------------------------------------
// V11: the serialised head.

#[test]
fn v11_the_stored_head_keeps_duplicates_and_obs_text_and_fails_late_when_too_large() {
    let mut head = ResponseHeader::build(200, None).unwrap();
    head.append_header("x-dup", "one").unwrap();
    head.append_header("x-dup", "two").unwrap();
    head.insert_header("x-obs", &b"caf\xe9"[..]).unwrap();
    let now = SystemTime::now();
    let meta = CacheMeta::new(now + Duration::from_secs(5), now, 0, 0, head);
    let (internal, header) = meta.serialize().unwrap();
    let back = CacheMeta::deserialize(&internal, &header).unwrap();
    let dups: Vec<&[u8]> = back
        .headers()
        .get_all("x-dup")
        .iter()
        .map(|v| v.as_bytes())
        .collect();
    assert_eq!(dups, vec![&b"one"[..], &b"two"[..]]);
    assert_eq!(back.headers().get("x-obs").unwrap().as_bytes(), b"caf\xe9");

    // 300 headers serialise, and the failure appears when the meta is read.
    let mut big = ResponseHeader::build(200, None).unwrap();
    for i in 0..300 {
        big.append_header(format!("x-h-{i}"), "v").unwrap();
    }
    let meta = CacheMeta::new(now + Duration::from_secs(5), now, 0, 0, big);
    let wrote = meta.serialize();
    // The admission cap of the design: 128 headers still read back.
    let mut cap = ResponseHeader::build(200, None).unwrap();
    for i in 0..128 {
        cap.append_header(format!("x-h-{i}"), "v".repeat(100))
            .unwrap();
    }
    let cap_meta = CacheMeta::new(now + Duration::from_secs(5), now, 0, 0, cap);
    let (cap_internal, cap_header) = cap_meta.serialize().unwrap();
    assert!(CacheMeta::deserialize(&cap_internal, &cap_header).is_ok());
    let read = wrote
        .as_ref()
        .ok()
        .map(|(i, h)| CacheMeta::deserialize(i, h).is_ok());
    // It fails late: writing succeeds and reading does not, so an entry that
    // was stored cannot be read back. The gateway therefore refuses a head with
    // more than 128 lines when it is stored and drops an unreadable entry.
    assert!(wrote.is_ok(), "300 headers serialise");
    assert_eq!(read, Some(false), "and cannot be read back");
}
