//! Opaque-token introspection on the request path: the async step that runs
//! between authentication and authorization.
//!
//! `gateway-policy` owns the pure parts (token gate, response checks, cache,
//! in-flight bound, miss limiter). This module orders them around the one
//! thing that waits: the call to the endpoint. Only the request that leads a
//! call is charged to the miss limiter.
//!
//! ```text
//! token gate -> cache hit? -> singleflight -> miss limiter -> in-flight place
//!            -> ONE call under ONE deadline -> response checks -> cache
//! ```
//!
//! Every failure of the call refuses the request (fail closed). A cached
//! answer is the only thing that outlives an outage, and only until its own
//! expiry: there is no stale-while-error.

use std::collections::HashMap;
use std::fmt;
use std::net::IpAddr;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use async_trait::async_trait;
use gateway_policy::{
    Admission, Bearer, Cached, Identity, Introspection, Now, Permit, PolicySet, Rejection,
    TokenRefusal, Verdict, opaque_bearer,
};
use serde_json::json;
use tokio::sync::watch;

use crate::events::{self, Level};

/// The `outcome` label of `gatewayd_introspection_requests_total`: a closed
/// set, so the series count is bounded by policies times ten.
pub mod outcome {
    /// An answer from the cache (active or inactive).
    pub const HIT: &str = "hit";
    /// The endpoint said the token is active.
    pub const ACTIVE: &str = "active";
    /// The endpoint said the token is not active (or not for this policy).
    pub const INACTIVE: &str = "inactive";
    /// An active answer whose identity claims cannot be read safely.
    pub const UNREADABLE: &str = "unreadable";
    /// Transport failure, deadline, redirect, status, content type, oversize or a body that
    /// is not an introspection answer.
    pub const UNAVAILABLE: &str = "unavailable";
    /// `max_in_flight` calls were already running.
    pub const OVERLOADED: &str = "overloaded";
    /// The client's miss bucket was empty; no call was made.
    pub const RATE_LIMITED: &str = "rate_limited";
    /// The token failed the gate; no call was made.
    pub const MALFORMED: &str = "malformed";
    /// No single Bearer credential; no call was made.
    pub const MISSING: &str = "missing";
    /// Another request was already asking about the same token; this one shared its answer.
    pub const COALESCED: &str = "coalesced";
}

/// Why a call did not produce a body. Short fixed reasons, safe for events.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CallError {
    Dns,
    Connect,
    Tls,
    Timeout,
    Redirect,
    Status,
    ContentType,
    TooLarge,
    Io,
}

impl CallError {
    pub fn as_str(self) -> &'static str {
        match self {
            CallError::Dns => "dns",
            CallError::Connect => "connect",
            CallError::Tls => "tls",
            CallError::Timeout => "timeout",
            CallError::Redirect => "redirect",
            CallError::Status => "status",
            CallError::ContentType => "content_type",
            CallError::TooLarge => "too_large",
            CallError::Io => "io",
        }
    }
}

/// One call to the introspection endpoint: the body of an HTTP 200 JSON
/// response of at most `MAX_RESPONSE_BYTES`, or why there is none. The
/// implementation does not follow redirects and does not apply a deadline of
/// its own beyond socket timeouts: the caller wraps it in the one deadline of
/// the call.
#[async_trait]
pub trait Transport: Send + Sync + fmt::Debug {
    async fn introspect(&self, token: &str) -> Result<Vec<u8>, CallError>;

    /// The value of the `Authorization` header this transport sends, for tests
    /// that check which credential a generation was built with.
    #[cfg(test)]
    fn authorization_header(&self) -> Option<Vec<u8>> {
        None
    }
}

/// What a request learned about its token.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Answer {
    pub result: Result<Identity, Rejection>,
    /// A value of `outcome`.
    pub outcome: &'static str,
    /// How long the call took, for the requests that made one.
    pub call: Option<Duration>,
    /// Entries in the policy's cache after the request, for the gauge.
    pub cache_entries: usize,
}

impl Answer {
    /// What the policy made of the credential, for the decision of the route
    /// (`PolicySet::decide_with_keys_and_bearer`): no Bearer credential at all is
    /// `Absent`, anything else that did not verify is `Failed`.
    pub fn bearer(&self) -> Bearer {
        match &self.result {
            Ok(identity) => Bearer::Verified(Box::new(identity.clone())),
            Err(Rejection::MissingToken) => Bearer::Absent,
            Err(rejection) => Bearer::Failed(*rejection),
        }
    }
}

type Shared = Result<Identity, Rejection>;

/// What the one call of a token came to, as every request waiting for it sees it.
#[derive(Debug, Clone)]
struct Settled {
    result: Shared,
    /// A value of `outcome`, as the request that made the call reports it.
    outcome: &'static str,
    /// How long the call took, when one was made and ended.
    call: Option<Duration>,
}

type Flights = HashMap<gateway_policy::TokenHash, watch::Sender<Option<Settled>>>;

/// One policy's introspection client: the shared pure state, the transport and
/// the calls in progress.
pub struct Client {
    core: Arc<Introspection>,
    transport: Arc<dyn Transport>,
    flights: Mutex<Flights>,
    /// When `introspection_unavailable` was last written: one line per 10 s.
    last_event: Mutex<Option<Instant>>,
    /// How many requests took the lead of a call, for the tests that check who does.
    #[cfg(test)]
    led: std::sync::atomic::AtomicUsize,
    /// Every reason `unavailable` was told, before the once-per-window limit.
    #[cfg(test)]
    reported: Mutex<Vec<&'static str>>,
}

impl fmt::Debug for Client {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Client")
            .field("policy_id", &self.core.policy_id())
            .field("transport", &self.transport)
            .finish_non_exhaustive()
    }
}

/// The call of one token while it is in progress. It lives in the task that
/// makes the call, not in a request, so a request that stops waiting never
/// ends it. It removes the call from `flights` when it ends:
///
/// - `finish` hands every waiter the answer;
/// - `abandon` hands them none, and each of them asks again (a call that was
///   never made);
/// - dropped before either (the task panicked or was torn down with its
///   runtime), it gives the miss charge back, unless `call` had settled it
///   already (it clears the charge where it refunds or keeps it), and hands
///   every waiter the failure answer, so nobody waits for a call that will
///   never end.
struct Flight {
    client: Arc<Client>,
    hash: gateway_policy::TokenHash,
    /// The miss charge to give back if the call does not end properly.
    charged: Option<(Option<IpAddr>, Instant)>,
    done: bool,
}

impl Flight {
    fn finish(mut self, settled: Settled) {
        self.done = true;
        let sender = self.client.flights().remove(&self.hash);
        if let Some(sender) = sender {
            sender.send_replace(Some(settled));
        }
    }

    fn abandon(mut self) {
        self.done = true;
        self.client.flights().remove(&self.hash);
    }
}

impl Drop for Flight {
    fn drop(&mut self) {
        if self.done {
            return;
        }
        if let Some((client_ip, at)) = self.charged {
            self.client.core.refund_miss(client_ip, at);
        }
        // Dropped while the thread unwinds: the call panicked. Waiters see the plain
        // failure answer; the event is what tells the operator why.
        if std::thread::panicking() {
            self.client.unavailable("panic");
        }
        let sender = self.client.flights().remove(&self.hash);
        if let Some(sender) = sender {
            sender.send_replace(Some(Settled {
                result: Err(Rejection::IntrospectionUnavailable),
                outcome: outcome::UNAVAILABLE,
                call: None,
            }));
        }
    }
}

enum Joined {
    /// The flag says whether the lead was paid for already.
    Leader(Flight, watch::Receiver<Option<Settled>>, bool),
    Follower(watch::Receiver<Option<Settled>>),
}

/// The answer of the call, or `None` when its flight ended without one.
async fn settled(mut receiver: watch::Receiver<Option<Settled>>) -> Option<Settled> {
    receiver
        .wait_for(|settled| settled.is_some())
        .await
        .ok()
        .map(|settled| settled.clone().expect("waited for an answer"))
}

impl Client {
    pub fn new(core: Arc<Introspection>, transport: Arc<dyn Transport>) -> Self {
        Self {
            core,
            transport,
            flights: Mutex::new(HashMap::new()),
            last_event: Mutex::new(None),
            #[cfg(test)]
            led: std::sync::atomic::AtomicUsize::new(0),
            #[cfg(test)]
            reported: Mutex::new(Vec::new()),
        }
    }

    pub fn policy_id(&self) -> &str {
        self.core.policy_id()
    }

    /// The credential header this client's transport sends.
    #[cfg(test)]
    pub(crate) fn authorization_header(&self) -> Option<Vec<u8>> {
        self.transport.authorization_header()
    }

    fn flights(&self) -> std::sync::MutexGuard<'_, Flights> {
        self.flights.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Takes the lead of the call of `hash`, or joins the one in progress. With `pay`
    /// (a request that asks again), the lead is paid for first, to the miss bucket of
    /// that client: one that is over budget gets `Err` and takes nothing, so it does
    /// not wake the others a second time. It pays only when there is no call to join.
    /// The bucket lock is taken under the one of `flights`, and never the other way
    /// round.
    fn join(
        self: &Arc<Self>,
        hash: gateway_policy::TokenHash,
        pay: Option<(Option<IpAddr>, Instant)>,
    ) -> Result<Joined, u64> {
        let mut flights = self.flights();
        if let Some(sender) = flights.get(&hash) {
            return Ok(Joined::Follower(sender.subscribe()));
        }
        if let Some((client_ip, at)) = pay
            && let Admission::Limited { retry_after_secs } = self.core.charge_miss(client_ip, at)
        {
            return Err(retry_after_secs);
        }
        let (sender, receiver) = watch::channel(None);
        flights.insert(hash, sender);
        #[cfg(test)]
        self.led.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        Ok(Joined::Leader(
            Flight {
                client: Arc::clone(self),
                hash,
                charged: None,
                done: false,
            },
            receiver,
            pay.is_some(),
        ))
    }

    fn answer(&self, result: Shared, outcome: &'static str, call: Option<Duration>) -> Answer {
        Answer {
            result,
            outcome,
            call,
            cache_entries: self.core.cache_len(),
        }
    }

    /// The identity of the caller whose `Authorization` header values are
    /// `authorization`, or why the request is refused.
    ///
    /// The call to the endpoint runs as a task of its own, so a request that
    /// stops waiting for it (its total deadline passes, or its client goes
    /// away) does not cancel it: the call ends within its own `timeout_ms`,
    /// caches its answer and hands it to every request waiting for it.
    pub async fn authenticate(
        self: &Arc<Self>,
        authorization: &[&str],
        client_ip: Option<IpAddr>,
        now: Now,
    ) -> Answer {
        let token = match opaque_bearer(authorization) {
            Ok(token) => token,
            Err(TokenRefusal::Missing) => {
                return self.answer(Err(Rejection::MissingToken), outcome::MISSING, None);
            }
            Err(TokenRefusal::Malformed) => {
                return self.answer(Err(Rejection::MalformedToken), outcome::MALFORMED, None);
            }
        };
        let hash = self.core.hash(token);
        // Set once a call this request waited for ended without an answer (its leader was
        // over budget): the request asks again, and pays for the call it may then lead
        // before it takes the lead, so that one that is over budget itself leaves at once
        // and a request that can join a new call joins it for free.
        let mut retrying = false;
        loop {
            match self.core.lookup(&hash, now.monotonic) {
                Some(Cached::Active(identity)) => {
                    return self.answer(Ok(identity), outcome::HIT, None);
                }
                Some(Cached::Inactive) => {
                    return self.answer(Err(Rejection::InactiveToken), outcome::HIT, None);
                }
                None => {}
            }
            let pay = retrying.then_some((client_ip, now.monotonic));
            match self.join(hash, pay) {
                Err(retry_after_secs) => {
                    return self.answer(
                        Err(Rejection::IntrospectionLimited { retry_after_secs }),
                        outcome::RATE_LIMITED,
                        None,
                    );
                }
                Ok(Joined::Follower(receiver)) => match settled(receiver).await {
                    Some(settled) => {
                        return self.answer(settled.result, outcome::COALESCED, None);
                    }
                    // The call was never made (its leader was over budget): ask again.
                    None => retrying = true,
                },
                Ok(Joined::Leader(flight, receiver, charged)) => {
                    if let Err(refusal) = self.start(flight, hash, token, client_ip, now, charged) {
                        return *refusal;
                    }
                    return match settled(receiver).await {
                        Some(settled) => self.answer(settled.result, settled.outcome, settled.call),
                        None => self.answer(
                            Err(Rejection::IntrospectionUnavailable),
                            outcome::UNAVAILABLE,
                            None,
                        ),
                    };
                }
            }
        }
    }

    /// Charges the call to the client's miss bucket (unless `charged`: the request
    /// paid already), takes a place for it and starts it as a task of its own.
    /// Only the request that leads a call is charged: a request that shares a call
    /// in progress costs the endpoint nothing. The refusal is the answer of the
    /// request, when no call is made.
    fn start(
        self: &Arc<Self>,
        mut flight: Flight,
        hash: gateway_policy::TokenHash,
        token: &str,
        client_ip: Option<IpAddr>,
        now: Now,
        charged: bool,
    ) -> Result<(), Box<Answer>> {
        // A leader over budget drops its flight without an answer; its followers
        // (other clients, asking about the same token) wake and one of them leads a
        // call of its own, charged to its own address. A follower over budget itself
        // answers 429 without taking the lead (see `authenticate`).
        if !charged
            && let Admission::Limited { retry_after_secs } =
                self.core.charge_miss(client_ip, now.monotonic)
        {
            flight.abandon();
            return Err(Box::new(self.answer(
                Err(Rejection::IntrospectionLimited { retry_after_secs }),
                outcome::RATE_LIMITED,
                None,
            )));
        }
        flight.charged = Some((client_ip, now.monotonic));
        // A place for the call. There is no queue: beyond `max_in_flight` the
        // request is refused at once, and the charge is given back because no
        // call was made. The permit lives until the call ends.
        let Some(permit) = self.core.acquire() else {
            self.core.refund_miss(client_ip, now.monotonic);
            let result = Err(Rejection::IntrospectionUnavailable);
            flight.finish(Settled {
                result: result.clone(),
                outcome: outcome::OVERLOADED,
                call: None,
            });
            self.unavailable("overloaded");
            return Err(Box::new(self.answer(result, outcome::OVERLOADED, None)));
        };
        // The call outlives the request that started it. It stays bounded: one
        // task per token at a time, at most `max_in_flight` of them, each ended by
        // `timeout_ms`.
        let client = Arc::clone(self);
        let token = token.to_owned();
        tokio::spawn(async move {
            client
                .call(flight, permit, hash, token, client_ip, now)
                .await;
        });
        Ok(())
    }

    /// The call itself: runs to its end whatever happens to the requests
    /// waiting for it, stores what it learned and hands it to them.
    async fn call(
        self: Arc<Self>,
        mut flight: Flight,
        permit: Permit,
        hash: gateway_policy::TokenHash,
        token: String,
        client_ip: Option<IpAddr>,
        now: Now,
    ) {
        let started = Instant::now();
        let deadline = self.core.settings().timeout;
        // One deadline for the whole call: DNS, connect, TLS, request, response.
        let body = match tokio::time::timeout(deadline, self.transport.introspect(&token)).await {
            Ok(Ok(body)) => Ok(body),
            Ok(Err(error)) => Err(error),
            Err(_) => Err(CallError::Timeout),
        };
        drop(token);
        drop(permit);
        let call = started.elapsed();
        let verdict = body
            .map_err(CallError::as_str)
            .and_then(|body| self.core.read(&body, now.wall).map_err(|_| "response"));
        let (result, label) = match verdict {
            Err(reason) => {
                // The endpoint did not answer, or answered with something that is not an
                // answer: the charge is given back, so that an outage moves the clients
                // behind one address to 503 and never to 429.
                self.core.refund_miss(client_ip, now.monotonic);
                // Settled: a panic after this point must not give it back a second time.
                flight.charged = None;
                self.unavailable(reason);
                (
                    Err(Rejection::IntrospectionUnavailable),
                    outcome::UNAVAILABLE,
                )
            }
            Ok(verdict) => {
                // The endpoint answered: the charge is kept, and a panic after this point must
                // not give it back. A panic while the body was read (above) still does.
                flight.charged = None;
                // The time to live was worked out from the start of the request, so the
                // entry is anchored there too: it ends by `exp` however long the call took.
                self.core.store(hash, &verdict, now.monotonic);
                match verdict {
                    Verdict::Active { identity, .. } => (Ok(identity), outcome::ACTIVE),
                    Verdict::Inactive => (Err(Rejection::InactiveToken), outcome::INACTIVE),
                    // An answer whose identity cannot be read is refused like an inactive
                    // token. It is never cached, so the next request asks again.
                    Verdict::Unreadable => (Err(Rejection::InactiveToken), outcome::UNREADABLE),
                }
            }
        };
        flight.finish(Settled {
            result,
            outcome: label,
            call: Some(call),
        });
    }

    /// `introspection_unavailable`, at most once per 10 seconds per policy, so
    /// an endpoint that is down cannot flood the event queue. Never carries
    /// the token, the endpoint URL or a credential.
    fn unavailable(&self, reason: &'static str) {
        #[cfg(test)]
        self.reported
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .push(reason);
        let mut last = self.last_event.lock().unwrap_or_else(|e| e.into_inner());
        if event_due(&mut last, Instant::now()) {
            emit_unavailable(self.core.policy_id(), reason);
        }
    }
}

const EVENT_INTERVAL: Duration = Duration::from_secs(10);

/// Whether the event is due at `now`; when it is, `last` is moved to `now`.
fn event_due(last: &mut Option<Instant>, now: Instant) -> bool {
    if last.is_some_and(|at| now.duration_since(at) < EVENT_INTERVAL) {
        return false;
    }
    *last = Some(now);
    true
}

fn emit_unavailable(policy_id: &str, reason: &'static str) {
    events::emit(
        Level::Warn,
        "introspection_unavailable",
        json!({ "policy_id": policy_id, "reason": reason }),
    );
}

/// `introspection_unavailable` for a route whose policy has no bound client (a
/// snapshot that was never given its secrets), at most once per 10 seconds for
/// the process: a fault in the binding is not allowed to flood the event queue
/// either.
pub(crate) fn report_unbound(policy_id: &str) {
    static LAST: Mutex<Option<Instant>> = Mutex::new(None);
    let mut last = LAST.lock().unwrap_or_else(|e| e.into_inner());
    if event_due(&mut last, Instant::now()) {
        emit_unavailable(policy_id, "unbound");
    }
}

/// The clients of one generation, by policy id. Built after the generation was
/// prepared, once the secrets are known.
#[derive(Debug, Default)]
pub struct IntrospectionSet {
    clients: HashMap<String, Arc<Client>>,
}

impl IntrospectionSet {
    pub fn new(clients: Vec<Client>) -> Self {
        Self {
            clients: clients
                .into_iter()
                .map(|c| (c.policy_id().to_string(), Arc::new(c)))
                .collect(),
        }
    }

    /// The client of the introspection policy a route binds.
    pub fn for_route(&self, policies: &PolicySet, policy_ids: &[String]) -> Option<&Arc<Client>> {
        let core = policies.introspection_for(policy_ids)?;
        self.clients.get(core.policy_id())
    }

    /// The client of the policy `id`.
    #[cfg(test)]
    pub(crate) fn client(&self, id: &str) -> Option<&Arc<Client>> {
        self.clients.get(id)
    }

    pub fn len(&self) -> usize {
        self.clients.len()
    }

    pub fn is_empty(&self) -> bool {
        self.clients.is_empty()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::IntrospectionPolicy;
    use serde_json::{Value, json};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::time::UNIX_EPOCH;
    use tokio::sync::Notify;

    const NOW: u64 = 1_800_000_000;

    #[test]
    fn the_unavailable_event_is_due_once_per_interval() {
        let start = Instant::now();
        let mut last = None;
        assert!(event_due(&mut last, start));
        assert!(!event_due(&mut last, start + Duration::from_secs(9)));
        assert!(event_due(&mut last, start + EVENT_INTERVAL));
        assert!(!event_due(
            &mut last,
            start + EVENT_INTERVAL + Duration::from_secs(1)
        ));
    }

    fn policy(extra: Value) -> IntrospectionPolicy {
        let mut base = json!({
            "id": "intro", "endpoint": "https://idp.example.test/introspect",
            "issuer": "https://idp.example.test", "audience": "orders",
            "client_auth": {"type": "bearer", "token_ref": "idp-token"},
            "identity": {}
        });
        for (key, value) in extra.as_object().unwrap() {
            base[key] = value.clone();
        }
        serde_json::from_value(base).unwrap()
    }

    fn active_body() -> Vec<u8> {
        serde_json::to_vec(&json!({
            "active": true, "iss": "https://idp.example.test", "aud": "orders",
            "sub": "alice", "exp": NOW + 300, "scope": "orders:read"
        }))
        .unwrap()
    }

    /// A transport that counts calls and answers from a script.
    struct Fake {
        calls: AtomicUsize,
        reply: Mutex<Box<dyn FnMut(usize) -> Reply + Send>>,
        gate: Option<Arc<Notify>>,
    }

    enum Reply {
        Body(Vec<u8>),
        Fail(CallError),
        Stall,
        /// The body, after the transport has taken this long.
        Slow(Duration, Vec<u8>),
        /// The transport itself fails (a bug, not an error it reports).
        Panic,
    }

    impl fmt::Debug for Fake {
        fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
            f.write_str("Fake")
        }
    }

    impl Fake {
        fn new(reply: impl FnMut(usize) -> Reply + Send + 'static) -> Arc<Self> {
            Arc::new(Self {
                calls: AtomicUsize::new(0),
                reply: Mutex::new(Box::new(reply)),
                gate: None,
            })
        }

        fn gated(gate: Arc<Notify>) -> Arc<Self> {
            Self::gated_with(gate, |_| Reply::Body(active_body()))
        }

        /// A transport that answers from the script once the gate is opened.
        fn gated_with(
            gate: Arc<Notify>,
            reply: impl FnMut(usize) -> Reply + Send + 'static,
        ) -> Arc<Self> {
            Arc::new(Self {
                calls: AtomicUsize::new(0),
                reply: Mutex::new(Box::new(reply)),
                gate: Some(gate),
            })
        }

        fn calls(&self) -> usize {
            self.calls.load(Ordering::SeqCst)
        }
    }

    #[async_trait]
    impl Transport for Fake {
        async fn introspect(&self, _token: &str) -> Result<Vec<u8>, CallError> {
            let n = self.calls.fetch_add(1, Ordering::SeqCst);
            if let Some(gate) = &self.gate {
                gate.notified().await;
            }
            let reply = (self.reply.lock().unwrap())(n);
            match reply {
                Reply::Body(body) => Ok(body),
                Reply::Fail(error) => Err(error),
                Reply::Stall => std::future::pending().await,
                Reply::Panic => panic!("the transport failed"),
                Reply::Slow(after, body) => {
                    tokio::time::sleep(after).await;
                    Ok(body)
                }
            }
        }
    }

    fn client(extra: Value, transport: Arc<Fake>) -> Arc<Client> {
        let core = Arc::new(Introspection::new(&policy(extra)));
        Arc::new(Client::new(core, transport))
    }

    fn now() -> Now {
        Now {
            monotonic: Instant::now(),
            wall: UNIX_EPOCH + Duration::from_secs(NOW),
        }
    }

    fn ip(last: u8) -> Option<IpAddr> {
        Some(IpAddr::from([192, 0, 2, last]))
    }

    async fn ask(client: &Arc<Client>, token: &str, from: u8) -> Answer {
        let header = format!("Bearer {token}");
        client.authenticate(&[&header], ip(from), now()).await
    }

    #[tokio::test]
    async fn an_active_answer_is_cached_and_asked_for_once() {
        let fake = Fake::new(|_| Reply::Body(active_body()));
        let client = client(json!({}), fake.clone());
        let first = ask(&client, "tok", 1).await;
        assert_eq!(first.outcome, outcome::ACTIVE);
        assert_eq!(
            first.result.unwrap().consumer.as_deref(),
            Some("introspection:alice")
        );
        let second = ask(&client, "tok", 1).await;
        assert_eq!(second.outcome, outcome::HIT);
        assert_eq!(fake.calls(), 1);
        assert_eq!(second.cache_entries, 1);
    }

    #[tokio::test]
    async fn an_inactive_answer_is_refused_and_remembered_briefly() {
        let fake = Fake::new(|_| Reply::Body(br#"{"active":false}"#.to_vec()));
        let client = client(json!({}), fake.clone());
        assert_eq!(
            ask(&client, "tok", 1).await.result,
            Err(Rejection::InactiveToken)
        );
        let again = ask(&client, "tok", 1).await;
        assert_eq!(
            (again.result, again.outcome),
            (Err(Rejection::InactiveToken), outcome::HIT)
        );
        assert_eq!(fake.calls(), 1);
    }

    #[tokio::test]
    async fn every_failure_of_the_call_is_a_503_and_nothing_is_cached() {
        for failure in [
            CallError::Dns,
            CallError::Connect,
            CallError::Tls,
            CallError::Redirect,
            CallError::Status,
            CallError::ContentType,
            CallError::TooLarge,
            CallError::Io,
        ] {
            let fake = Fake::new(move |_| Reply::Fail(failure));
            let client = client(json!({}), fake.clone());
            let a = ask(&client, "tok", 1).await;
            assert_eq!(
                a.result,
                Err(Rejection::IntrospectionUnavailable),
                "{failure:?}"
            );
            assert_eq!(a.outcome, outcome::UNAVAILABLE);
            assert_eq!(a.cache_entries, 0);
            // The next request asks again: a failure is never remembered.
            ask(&client, "tok", 1).await;
            assert_eq!(fake.calls(), 2, "{failure:?}");
        }
    }

    #[tokio::test]
    async fn a_body_that_is_not_an_answer_is_a_503_not_a_401() {
        for body in [
            &b"<html>"[..],
            b"[]",
            br#"{"sub":"alice"}"#,
            br#"{"active":"yes"}"#,
        ] {
            let fake = Fake::new(move |_| Reply::Body(body.to_vec()));
            let client = client(json!({}), fake);
            let a = ask(&client, "tok", 1).await;
            assert_eq!(a.result, Err(Rejection::IntrospectionUnavailable));
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_stalled_endpoint_is_cut_at_the_deadline_and_the_place_is_returned() {
        let fake = Fake::new(|_| Reply::Stall);
        let client = client(json!({"timeout_ms": 200, "max_in_flight": 1}), fake.clone());
        let started = tokio::time::Instant::now();
        let a = ask(&client, "tok", 1).await;
        assert_eq!(a.result, Err(Rejection::IntrospectionUnavailable));
        assert_eq!(started.elapsed(), Duration::from_millis(200));
        assert_eq!(client.core.in_flight(), 0);
        // The place is free again: the next call is made, not refused as overloaded.
        let b = ask(&client, "tok2", 1).await;
        assert_eq!(b.outcome, outcome::UNAVAILABLE);
        assert_eq!(fake.calls(), 2);
    }

    #[tokio::test]
    async fn requests_for_one_token_share_one_call() {
        let gate = Arc::new(Notify::new());
        let fake = Fake::gated(Arc::clone(&gate));
        let client = client(json!({}), fake.clone());
        let mut tasks = Vec::new();
        for i in 0..8u8 {
            let client = Arc::clone(&client);
            tasks.push(tokio::spawn(
                async move { ask(&client, "same", i + 1).await },
            ));
        }
        // Let every request reach the flight, then answer the one call.
        for _ in 0..50 {
            tokio::task::yield_now().await;
        }
        assert_eq!(fake.calls(), 1);
        gate.notify_one();
        let mut outcomes = Vec::new();
        for task in tasks {
            let answer = task.await.unwrap();
            assert!(answer.result.is_ok());
            outcomes.push(answer.outcome);
        }
        outcomes.sort();
        assert_eq!(
            outcomes.iter().filter(|o| **o == outcome::ACTIVE).count(),
            1
        );
        assert_eq!(
            outcomes
                .iter()
                .filter(|o| **o == outcome::COALESCED)
                .count(),
            7
        );
        assert_eq!(fake.calls(), 1);
    }

    #[tokio::test]
    async fn beyond_max_in_flight_a_call_is_refused_at_once_without_a_queue() {
        let gate = Arc::new(Notify::new());
        let fake = Fake::gated(Arc::clone(&gate));
        let client = client(json!({"max_in_flight": 2}), fake.clone());
        let mut tasks = Vec::new();
        for i in 0..2u8 {
            let client = Arc::clone(&client);
            tasks.push(tokio::spawn(async move {
                ask(&client, &format!("t{i}"), 1).await
            }));
        }
        for _ in 0..50 {
            tokio::task::yield_now().await;
        }
        assert_eq!(client.core.in_flight(), 2);
        let third = ask(&client, "t2", 1).await;
        assert_eq!(third.result, Err(Rejection::IntrospectionUnavailable));
        assert_eq!(third.outcome, outcome::OVERLOADED);
        assert_eq!(fake.calls(), 2, "the refused request made no call");
        gate.notify_waiters();
        for task in tasks {
            assert!(task.await.unwrap().result.is_ok());
        }
        assert_eq!(client.core.in_flight(), 0);
    }

    #[tokio::test]
    async fn the_miss_limiter_refuses_before_any_call_and_cache_hits_are_free() {
        let fake = Fake::new(|_| Reply::Body(active_body()));
        let client = client(json!({"miss_limit_per_ip": 2}), fake.clone());
        for token in ["a", "b"] {
            assert_eq!(ask(&client, token, 9).await.outcome, outcome::ACTIVE);
        }
        let limited = ask(&client, "c", 9).await;
        assert!(matches!(
            limited.result,
            Err(Rejection::IntrospectionLimited { .. })
        ));
        assert_eq!(limited.outcome, outcome::RATE_LIMITED);
        assert_eq!(fake.calls(), 2, "the limited request made no call");
        // Cached tokens still pass for the limited address.
        assert_eq!(ask(&client, "a", 9).await.outcome, outcome::HIT);
        // Another address has its own bucket.
        assert_eq!(ask(&client, "c", 10).await.outcome, outcome::ACTIVE);
    }

    #[tokio::test]
    async fn only_the_leader_of_a_call_is_charged_to_the_miss_bucket() {
        // One call for one token, asked eight times from one address with a budget of one:
        // the leader spends it, the seven followers cost the endpoint nothing and are free.
        let gate = Arc::new(Notify::new());
        let fake = Fake::gated(Arc::clone(&gate));
        let client = client(json!({"miss_limit_per_ip": 1}), fake.clone());
        let mut tasks = Vec::new();
        for _ in 0..8 {
            let client = Arc::clone(&client);
            tasks.push(tokio::spawn(async move { ask(&client, "same", 9).await }));
        }
        for _ in 0..50 {
            tokio::task::yield_now().await;
        }
        gate.notify_one();
        for task in tasks {
            assert!(task.await.unwrap().result.is_ok());
        }
        assert_eq!(fake.calls(), 1);
        // The budget is spent: another token from the same address is limited.
        let next = ask(&client, "other", 9).await;
        assert_eq!(next.outcome, outcome::RATE_LIMITED);
    }

    #[tokio::test]
    async fn a_waiter_that_is_over_budget_itself_answers_429_without_taking_the_lead() {
        // The leader of "same" is over budget and drops the flight without an answer. Six
        // requests from the same address wait for it, with an empty bucket of their own,
        // and one request from another address. Only the other address leads the call.
        let fake = Fake::new(|_| Reply::Body(active_body()));
        let client = client(json!({"miss_limit_per_ip": 1}), fake.clone());
        assert_eq!(ask(&client, "burn", 9).await.outcome, outcome::ACTIVE);
        let hash = client.core.hash("same");
        let Ok(Joined::Leader(flight, _receiver, _)) = client.join(hash, None) else {
            panic!("the first request leads");
        };
        let mut limited = Vec::new();
        for _ in 0..6 {
            let client = Arc::clone(&client);
            limited.push(tokio::spawn(async move { ask(&client, "same", 9).await }));
        }
        let other = {
            let client = Arc::clone(&client);
            tokio::spawn(async move { ask(&client, "same", 10).await })
        };
        for _ in 0..50 {
            tokio::task::yield_now().await;
        }
        assert_eq!(fake.calls(), 1, "nothing but the first call so far");
        flight.abandon();
        for task in limited {
            let answer = tokio::time::timeout(Duration::from_secs(5), task)
                .await
                .expect("the request ends")
                .unwrap();
            // Over budget it is refused; once the other address leads a call it shares that
            // call for nothing. Either way it never leads.
            match answer.outcome {
                outcome::RATE_LIMITED => assert!(matches!(
                    answer.result,
                    Err(Rejection::IntrospectionLimited { .. })
                )),
                outcome::COALESCED => assert!(answer.result.is_ok()),
                other => panic!("unexpected outcome {other}"),
            }
        }
        let answer = tokio::time::timeout(Duration::from_secs(5), other)
            .await
            .expect("the request ends")
            .unwrap();
        assert_eq!(answer.outcome, outcome::ACTIVE);
        assert_eq!(fake.calls(), 2, "one call for \"burn\", one for \"same\"");
        // The leader of "burn", the stand-in leader of "same" and the request of the other
        // address: the six that were over budget never took the lead.
        assert_eq!(client.led.load(Ordering::SeqCst), 3);
    }

    #[tokio::test]
    async fn a_waiter_that_can_share_the_new_call_of_its_own_address_is_not_refused() {
        let fake = Fake::new(|_| Reply::Body(active_body()));
        let client = client(json!({"miss_limit_per_ip": 1}), fake.clone());
        let hash = client.core.hash("same");
        let Ok(Joined::Leader(flight, _receiver, _)) = client.join(hash, None) else {
            panic!("the first request leads");
        };
        let waiters: Vec<_> = (0..3)
            .map(|_| {
                let client = Arc::clone(&client);
                tokio::spawn(async move { ask(&client, "same", 9).await })
            })
            .collect();
        for _ in 0..50 {
            tokio::task::yield_now().await;
        }
        flight.abandon();
        for waiter in waiters {
            let answer = tokio::time::timeout(Duration::from_secs(5), waiter)
                .await
                .expect("the request ends")
                .unwrap();
            assert!(answer.result.is_ok());
        }
        assert_eq!(fake.calls(), 1);
        // Only the one that led the new call paid: the budget of one is spent.
        assert_eq!(ask(&client, "next", 9).await.outcome, outcome::RATE_LIMITED);
    }

    #[tokio::test]
    async fn a_failed_call_gives_its_charge_back_so_an_outage_is_503_and_never_429() {
        let fake = Fake::new(|_| Reply::Fail(CallError::Connect));
        let client = client(json!({"miss_limit_per_ip": 2}), fake.clone());
        for n in 0..20 {
            let a = ask(&client, &format!("t{n}"), 9).await;
            assert_eq!(a.result, Err(Rejection::IntrospectionUnavailable), "{n}");
            assert_eq!(a.outcome, outcome::UNAVAILABLE);
        }
        assert_eq!(fake.calls(), 20);
    }

    #[tokio::test]
    async fn a_call_that_was_never_made_for_lack_of_a_place_gives_its_charge_back() {
        let gate = Arc::new(Notify::new());
        let fake = Fake::gated(Arc::clone(&gate));
        let client = client(
            json!({"max_in_flight": 1, "miss_limit_per_ip": 1}),
            fake.clone(),
        );
        let holder = {
            let client = Arc::clone(&client);
            tokio::spawn(async move { ask(&client, "held", 1).await })
        };
        for _ in 0..50 {
            tokio::task::yield_now().await;
        }
        // The address 9 has a budget of one: this request is refused for lack of a place...
        let refused = ask(&client, "t1", 9).await;
        assert_eq!(refused.outcome, outcome::OVERLOADED);
        gate.notify_one();
        assert!(holder.await.unwrap().result.is_ok());
        // ...and did not spend it: the same request, asked again, is made.
        gate.notify_one();
        let again = ask(&client, "t1", 9).await;
        assert_eq!(again.outcome, outcome::ACTIVE);
    }

    #[tokio::test]
    async fn an_answer_of_any_kind_keeps_its_charge() {
        // An inactive token, an unreadable identity and an active one are answers of the
        // endpoint: each costs the budget. Only a call that failed is given back.
        let fake = Fake::new(|n| match n {
            0 => Reply::Body(br#"{"active":false}"#.to_vec()),
            1 => Reply::Body(
                serde_json::to_vec(&json!({
                    "active": true, "iss": "https://idp.example.test", "aud": "orders",
                    "exp": NOW + 300
                }))
                .unwrap(),
            ),
            _ => Reply::Body(active_body()),
        });
        let client = client(json!({"miss_limit_per_ip": 3}), fake.clone());
        assert_eq!(ask(&client, "a", 9).await.outcome, outcome::INACTIVE);
        assert_eq!(ask(&client, "b", 9).await.outcome, outcome::UNREADABLE);
        assert_eq!(ask(&client, "c", 9).await.outcome, outcome::ACTIVE);
        assert_eq!(ask(&client, "d", 9).await.outcome, outcome::RATE_LIMITED);
        assert_eq!(fake.calls(), 3);
    }

    #[tokio::test]
    async fn an_answer_whose_identity_cannot_be_read_is_an_inactive_token_and_is_not_cached() {
        // An active answer without a subject.
        let fake = Fake::new(|_| {
            Reply::Body(
                serde_json::to_vec(&json!({
                    "active": true, "iss": "https://idp.example.test", "aud": "orders",
                    "exp": NOW + 300
                }))
                .unwrap(),
            )
        });
        let client = client(json!({}), fake.clone());
        let first = ask(&client, "tok", 1).await;
        assert_eq!(first.result, Err(Rejection::InactiveToken));
        assert_eq!(first.outcome, outcome::UNREADABLE);
        assert_eq!(first.cache_entries, 0);
        assert_eq!(first.bearer(), Bearer::Failed(Rejection::InactiveToken));
        // Nothing was remembered: the next request asks the endpoint again.
        let second = ask(&client, "tok", 1).await;
        assert_eq!(second.outcome, outcome::UNREADABLE);
        assert_eq!(fake.calls(), 2);
    }

    #[tokio::test]
    async fn what_the_policy_made_of_the_credential_is_absent_verified_or_failed() {
        let fake = Fake::new(|_| Reply::Body(active_body()));
        let client = client(json!({}), fake);
        let absent = client.authenticate(&[], ip(1), now()).await;
        assert_eq!(absent.bearer(), Bearer::Absent);
        let other_scheme = client.authenticate(&["Basic dTpw"], ip(1), now()).await;
        assert_eq!(other_scheme.bearer(), Bearer::Absent);
        let malformed = client.authenticate(&["Bearer a b"], ip(1), now()).await;
        assert_eq!(
            malformed.bearer(),
            Bearer::Failed(Rejection::MalformedToken)
        );
        let verified = ask(&client, "tok", 1).await;
        assert!(matches!(verified.bearer(), Bearer::Verified(_)));
    }

    #[tokio::test]
    async fn a_flood_of_distinct_tokens_from_one_address_makes_a_bounded_number_of_calls() {
        let fake = Fake::new(|_| Reply::Body(br#"{"active":false}"#.to_vec()));
        let client = client(json!({"miss_limit_per_ip": 5}), fake.clone());
        for n in 0..500 {
            ask(&client, &format!("flood{n}"), 3).await;
        }
        assert_eq!(fake.calls(), 5);
    }

    #[tokio::test]
    async fn a_token_that_fails_the_gate_makes_no_call() {
        let fake = Fake::new(|_| Reply::Body(active_body()));
        let client = client(json!({}), fake.clone());
        let long = format!("Bearer {}", "a".repeat(4097));
        for header in [long.as_str(), "Bearer a b", "Bearer a,b"] {
            let a = client.authenticate(&[header], ip(1), now()).await;
            assert_eq!(a.result, Err(Rejection::MalformedToken), "{header:.20}");
        }
        let none = client.authenticate(&[], ip(1), now()).await;
        assert_eq!(none.result, Err(Rejection::MissingToken));
        assert_eq!(fake.calls(), 0);
    }

    #[tokio::test]
    async fn a_cached_answer_survives_an_outage_until_its_own_expiry_and_no_longer() {
        // The first call answers; every later call fails.
        let fake = Fake::new(|n| {
            if n == 0 {
                Reply::Body(active_body())
            } else {
                Reply::Fail(CallError::Connect)
            }
        });
        let client = client(json!({"cache_ttl_seconds": 30}), fake.clone());
        let start = now();
        let header = "Bearer tok";
        assert!(
            client
                .authenticate(&[header], ip(1), start)
                .await
                .result
                .is_ok()
        );
        let during = Now {
            monotonic: start.monotonic + Duration::from_secs(29),
            ..start
        };
        let hit = client.authenticate(&[header], ip(1), during).await;
        assert_eq!((hit.outcome, hit.result.is_ok()), (outcome::HIT, true));
        // Past the entry's expiry the endpoint is asked, and its failure refuses the request.
        let after = Now {
            monotonic: start.monotonic + Duration::from_secs(31),
            ..start
        };
        let late = client.authenticate(&[header], ip(1), after).await;
        assert_eq!(late.result, Err(Rejection::IntrospectionUnavailable));
        assert_eq!(fake.calls(), 2);
    }

    #[tokio::test]
    async fn an_active_answer_is_never_served_past_the_token_expiry_however_long_the_call_took() {
        // The token expires 2 s after the request started; the call takes 0.5 s. The
        // entry must end 2 s after the start of the request, not 2 s after the call.
        let body = serde_json::to_vec(&json!({
            "active": true, "iss": "https://idp.example.test", "aud": "orders",
            "sub": "alice", "exp": NOW + 2
        }))
        .unwrap();
        let fake = Fake::new(move |_| Reply::Slow(Duration::from_millis(500), body.clone()));
        let client = client(json!({"cache_ttl_seconds": 30}), fake.clone());
        let start = now();
        let header = "Bearer tok";
        assert!(
            client
                .authenticate(&[header], ip(1), start)
                .await
                .result
                .is_ok()
        );
        let at = |millis: u64| Now {
            monotonic: start.monotonic + Duration::from_millis(millis),
            ..start
        };
        let before = client.authenticate(&[header], ip(1), at(1900)).await;
        assert_eq!(
            (before.outcome, before.result.is_ok()),
            (outcome::HIT, true)
        );
        // 2.25 s after the start the token has expired: the answer is not served from
        // the cache, and the endpoint is asked again.
        let after = client.authenticate(&[header], ip(1), at(2250)).await;
        assert_ne!(after.outcome, outcome::HIT);
        assert_eq!(fake.calls(), 2);
    }

    async fn settle() {
        for _ in 0..50 {
            tokio::task::yield_now().await;
        }
    }

    #[tokio::test]
    async fn a_leader_that_goes_away_does_not_cancel_the_call_its_follower_is_waiting_for() {
        let gate = Arc::new(Notify::new());
        let fake = Fake::gated(Arc::clone(&gate));
        let client = client(json!({}), fake.clone());
        let leader = {
            let client = Arc::clone(&client);
            tokio::spawn(async move { ask(&client, "same", 1).await })
        };
        settle().await;
        let follower = {
            let client = Arc::clone(&client);
            tokio::spawn(async move { ask(&client, "same", 2).await })
        };
        settle().await;
        leader.abort();
        let _ = leader.await;
        settle().await;
        // The call goes on: the follower did not start one of its own.
        assert_eq!(fake.calls(), 1);
        assert_eq!(client.core.in_flight(), 1);
        gate.notify_one();
        let answer = within(follower).await.unwrap();
        assert!(answer.result.is_ok());
        assert_eq!(answer.outcome, outcome::COALESCED);
        assert_eq!(fake.calls(), 1);
        assert_eq!(client.core.in_flight(), 0);
        // And the answer was kept for later requests.
        assert_eq!(ask(&client, "same", 3).await.outcome, outcome::HIT);
        assert_eq!(fake.calls(), 1);
    }

    #[tokio::test(start_paused = true)]
    async fn a_request_that_runs_out_of_time_leaves_the_call_to_finish_and_cache_its_answer() {
        use crate::deadline::Deadline;
        let gate = Arc::new(Notify::new());
        let fake = Fake::gated(Arc::clone(&gate));
        let client = client(
            json!({"timeout_ms": 5000, "miss_limit_per_ip": 1}),
            fake.clone(),
        );
        // The leader gives up at its total deadline; the endpoint has not answered yet.
        let cut = Deadline::start(Instant::now(), 1000)
            .bound(ask(&client, "same", 1))
            .await;
        assert!(cut.is_none());
        assert_eq!(fake.calls(), 1);
        assert_eq!(client.core.in_flight(), 1, "the call is still running");
        assert_eq!(client.core.cache_len(), 0);
        // A follower arrives and shares that very call.
        let follower = {
            let client = Arc::clone(&client);
            tokio::spawn(async move { ask(&client, "same", 2).await })
        };
        settle().await;
        assert_eq!(fake.calls(), 1);
        gate.notify_one();
        let answer = within(follower).await.unwrap();
        assert!(answer.result.is_ok());
        assert_eq!(answer.outcome, outcome::COALESCED);
        assert_eq!(fake.calls(), 1, "one call served both");
        assert_eq!(client.core.in_flight(), 0);
        // Later requests are cache hits, from the leader's address too.
        for from in [1, 3] {
            let later = ask(&client, "same", from).await;
            assert_eq!(later.outcome, outcome::HIT);
            assert_eq!(later.cache_entries, 1);
        }
        assert_eq!(fake.calls(), 1);
        // The cut leader's charge stays spent: the call was made and answered.
        assert_eq!(
            ask(&client, "other", 1).await.outcome,
            outcome::RATE_LIMITED
        );
    }

    #[tokio::test]
    async fn a_failing_call_releases_every_waiter_with_the_failure_and_gives_the_charge_back() {
        let gate = Arc::new(Notify::new());
        let fake = Fake::gated_with(Arc::clone(&gate), |n| {
            if n == 0 {
                Reply::Fail(CallError::Io)
            } else {
                Reply::Body(active_body())
            }
        });
        let client = client(json!({"miss_limit_per_ip": 1}), fake.clone());
        let asks = waiters(&client).await;
        gate.notify_one();
        assert_all_refused_as_unavailable(asks).await;
        assert_eq!(fake.calls(), 1);
        assert_eq!(client.core.in_flight(), 0);
        assert_eq!(client.core.cache_len(), 0);
        // The charge of address 1 was given back (a budget of one): it can ask again.
        gate.notify_one();
        assert_eq!(
            within(ask(&client, "other", 1)).await.outcome,
            outcome::ACTIVE
        );
    }

    #[tokio::test]
    async fn a_panic_in_the_call_releases_every_waiter_with_the_failure_and_gives_the_charge_back()
    {
        let gate = Arc::new(Notify::new());
        let fake = Fake::gated_with(Arc::clone(&gate), |n| {
            if n == 0 {
                Reply::Panic
            } else {
                Reply::Body(active_body())
            }
        });
        let client = client(json!({"miss_limit_per_ip": 1}), fake.clone());
        let asks = waiters(&client).await;
        gate.notify_one();
        assert_all_refused_as_unavailable(asks).await;
        assert_eq!(fake.calls(), 1);
        assert_eq!(client.core.in_flight(), 0, "the place was returned");
        assert_eq!(client.core.cache_len(), 0);
        // The charge was given back and the token is not stuck behind a dead call.
        gate.notify_one();
        assert_eq!(
            within(ask(&client, "same", 1)).await.outcome,
            outcome::ACTIVE
        );
        // The panic is told as an event reason, once per window like the others.
        let reported = client.reported.lock().unwrap().clone();
        assert_eq!(reported, vec!["panic"]);
    }

    /// A leader (address 1) and three followers of one token, all waiting for the one call.
    async fn waiters(client: &Arc<Client>) -> Vec<tokio::task::JoinHandle<Answer>> {
        let mut asks = Vec::new();
        for from in 1..=4u8 {
            let client = Arc::clone(client);
            asks.push(tokio::spawn(
                async move { ask(&client, "same", from).await },
            ));
            settle().await;
        }
        asks
    }

    /// `future`, or a failure of the test when it does not end: a guard that stopped
    /// sending would otherwise hang the suite.
    async fn within<T>(future: impl std::future::Future<Output = T>) -> T {
        tokio::time::timeout(Duration::from_secs(10), future)
            .await
            .expect("the request ended")
    }

    async fn assert_all_refused_as_unavailable(asks: Vec<tokio::task::JoinHandle<Answer>>) {
        let mut outcomes = Vec::new();
        for ask in asks {
            let answer = within(ask).await.unwrap();
            assert_eq!(answer.result, Err(Rejection::IntrospectionUnavailable));
            outcomes.push(answer.outcome);
        }
        assert_eq!(outcomes[0], outcome::UNAVAILABLE);
        assert!(outcomes[1..].iter().all(|o| *o == outcome::COALESCED));
    }
}
