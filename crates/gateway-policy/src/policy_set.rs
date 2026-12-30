//! Runtime state of every configured policy, and the per-route evaluation:
//! JWT first, then rate limits in the order the route lists them.

use std::collections::HashMap;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::net::IpAddr;
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime};

use gateway_config::{JwksUrl, JwtPolicy, Policy, RateLimitKey, parse_jwks_url};

use crate::authorization::Authorization;
use crate::client_cert::{ClientCertEvidence, ClientCertReason, ClientCertRules};
use crate::decision::Rejection;
use crate::identity::{AuthMethod, Identity, IdentityRules};
use crate::jwks::JwksCache;
use crate::jwt::{JwtError, JwtRules, bearer_token, validate_verified};
use crate::rate_limit::{Admission, RateLimiter};

/// One configured JWT policy's JWKS source, for the refresher.
#[derive(Debug, Clone)]
pub struct JwksSource {
    pub policy_id: String,
    pub url: JwksUrl,
    pub refresh: Duration,
    pub cache: Arc<JwksCache>,
}

/// One policy's runtime state and the fingerprint of the settings it was
/// built from. A reload keeps (shares) the state of a policy whose id and
/// fingerprint are unchanged and rebuilds the others; see
/// `PolicySet::carry_over`.
#[derive(Debug)]
struct Prepared {
    fingerprint: u64,
    /// The fingerprint of the settings that decide which keys a JWT policy
    /// trusts; the identity fields are left out. Equal to `fingerprint` for
    /// every other kind.
    keys_fingerprint: u64,
    state: Arc<PolicyState>,
}

#[derive(Debug)]
enum PolicyState {
    Jwt {
        rules: JwtRules,
        /// Carries the policy's `forward_credential` as well.
        identity: IdentityRules,
        source: JwksSource,
    },
    RateLimit {
        key: RateLimitKey,
        limiter: RateLimiter,
    },
    /// A `client_cert` policy: the mapping of a verified certificate.
    ClientCert(ClientCertRules),
    /// An `authorization` policy (E2b1): stateless, evaluated after the
    /// route's JWT policy and before its rate limits.
    Authorization(Authorization),
    /// `ip_access` and `cors` (E1a): stateless and evaluated by the
    /// runtime's own steps, so `evaluate` skips them. Present so a bound
    /// policy id is known (an unknown id fails closed).
    Native,
}

/// Facts about one request that policies may read.
#[derive(Debug, Clone, Copy)]
pub struct RequestFacts<'a> {
    /// Every `Authorization` header value, in order.
    pub authorization: &'a [&'a str],
    /// The resolved client IP (E1a): the TCP peer, or the client a trusted
    /// proxy reported through the listener's `client_ip` header. `None`
    /// only for non-IP sockets.
    pub client_ip: Option<IpAddr>,
    /// What the connection's TLS handshake found in the client certificate;
    /// `None` when no certificate was presented.
    pub client_cert: Option<&'a ClientCertEvidence>,
}

/// The time a request is evaluated at: monotonic for freshness and buckets,
/// wall clock for token claims.
#[derive(Debug, Clone, Copy)]
pub struct Now {
    pub monotonic: Instant,
    pub wall: SystemTime,
}

impl Now {
    pub fn current() -> Self {
        Self {
            monotonic: Instant::now(),
            wall: SystemTime::now(),
        }
    }
}

/// Runtime state of every policy of one configuration, keyed by policy id.
/// Built by `PolicySet::new` (the prepare step, no I/O) and then published as
/// part of a snapshot; nothing here is process-global.
#[derive(Debug, Default)]
pub struct PolicySet {
    by_id: HashMap<String, Prepared>,
}

/// Deterministic hash of a policy's settings (its canonical JSON form).
/// `DefaultHasher` is stable within one build, which is all an in-process
/// reload comparison needs; its algorithm may change between Rust releases,
/// so the value must not be persisted or compared across binaries.
pub fn policy_fingerprint(policy: &Policy) -> u64 {
    let mut hasher = DefaultHasher::new();
    serde_json::to_string(policy)
        .unwrap_or_default()
        .hash(&mut hasher);
    hasher.finish()
}

/// `policy_fingerprint` without the fields of a `jwt` policy that only decide
/// what is read from a verified token (`identity`, `allow_any_authenticated`,
/// `forward_credential`). Changing them leaves the JWKS cache valid.
fn keys_fingerprint(policy: &Policy) -> u64 {
    match policy {
        Policy::Jwt(jwt) => {
            let mut keys_only = jwt.clone();
            keys_only.identity = None;
            keys_only.allow_any_authenticated = None;
            keys_only.forward_credential = None;
            policy_fingerprint(&Policy::Jwt(keys_only))
        }
        other => policy_fingerprint(other),
    }
}

/// A policy whose runtime state a reload rebuilt because its settings
/// changed. `kind` is `rate_limit` or `jwks`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StateReset {
    pub kind: &'static str,
    pub policy_id: String,
}

/// The state of a `jwt` policy: the rules that decide which tokens are valid,
/// what is read from a valid token (and whether the credential is forwarded),
/// and the key source. One place builds it, for a new policy and for one whose
/// identity fields alone changed.
fn jwt_state(jwt: &JwtPolicy, rules: JwtRules, source: JwksSource) -> PolicyState {
    PolicyState::Jwt {
        rules,
        identity: jwt
            .identity
            .as_ref()
            .map_or_else(IdentityRules::disabled, IdentityRules::from_config)
            .with_forward_credential(jwt.forward_credential.unwrap_or(true)),
        source,
    }
}

/// Fresh runtime state for one policy; `None` when its `jwks_url` does not
/// parse (`compile_config` rejects those, so this is defensive).
fn build_state(policy: &Policy) -> Option<PolicyState> {
    Some(match policy {
        Policy::Jwt(jwt) => jwt_state(
            jwt,
            JwtRules {
                issuer: jwt.issuer.clone(),
                audience: jwt.audience.clone(),
                clock_skew: Duration::from_secs(jwt.clock_skew_seconds),
            },
            JwksSource {
                policy_id: jwt.id.clone(),
                url: parse_jwks_url(&jwt.jwks_url)?,
                refresh: Duration::from_secs(jwt.refresh_seconds),
                cache: Arc::new(JwksCache::new(jwt.refresh_seconds, jwt.max_stale_seconds)),
            },
        ),
        Policy::LocalRateLimit(limit) => PolicyState::RateLimit {
            key: limit.key,
            limiter: RateLimiter::new(limit.rate_per_second, limit.burst),
        },
        Policy::Authorization(a) => PolicyState::Authorization(Authorization::from_config(a)),
        Policy::ClientCert(c) => PolicyState::ClientCert(ClientCertRules::from_config(c)),
        Policy::IpAccess(_) | Policy::Cors(_) | Policy::ResponseCache(_) => PolicyState::Native,
    })
}

impl PolicySet {
    /// Builds state for every policy of a compiled configuration (whose
    /// `jwks_url`s and route bindings `compile_config` already validated).
    pub fn new(policies: &[Policy]) -> Self {
        Self::carry_over(policies, None).0
    }

    /// Builds state for `policies`, sharing the state of every policy whose
    /// id and settings fingerprint are unchanged in `previous` (buckets and
    /// JWKS caches survive the reload, and old and new generations use the
    /// same ones). A changed policy gets fresh state and one `StateReset`.
    /// New policies start fresh without a reset; removed ones are dropped.
    pub fn carry_over(
        policies: &[Policy],
        previous: Option<&PolicySet>,
    ) -> (Self, Vec<StateReset>) {
        let mut resets = Vec::new();
        let mut by_id = HashMap::new();
        for policy in policies {
            let id = policy.id().to_string();
            let fingerprint = policy_fingerprint(policy);
            let keys_fingerprint = keys_fingerprint(policy);
            if let Some(prev) = previous.and_then(|p| p.by_id.get(&id)) {
                if prev.fingerprint == fingerprint {
                    by_id.insert(
                        id,
                        Prepared {
                            fingerprint,
                            keys_fingerprint,
                            state: Arc::clone(&prev.state),
                        },
                    );
                    continue;
                }
                // Only the identity fields of a `jwt` policy changed: the keys and the
                // JWKS cache stay, so an edit of what is read from a token cannot
                // leave the route without keys while the issuer is slow.
                if prev.keys_fingerprint == keys_fingerprint
                    && let (Policy::Jwt(jwt), PolicyState::Jwt { rules, source, .. }) =
                        (policy, prev.state.as_ref())
                {
                    let state = jwt_state(jwt, rules.clone(), source.clone());
                    by_id.insert(
                        id,
                        Prepared {
                            fingerprint,
                            keys_fingerprint,
                            state: Arc::new(state),
                        },
                    );
                    continue;
                }
                // A stateless policy has nothing to reset.
                let kind = match policy {
                    Policy::Jwt(_) => Some("jwks"),
                    Policy::LocalRateLimit(_) => Some("rate_limit"),
                    Policy::IpAccess(_)
                    | Policy::Cors(_)
                    | Policy::Authorization(_)
                    | Policy::ClientCert(_)
                    | Policy::ResponseCache(_) => None,
                };
                if let Some(kind) = kind {
                    resets.push(StateReset {
                        kind,
                        policy_id: id.clone(),
                    });
                }
            }
            if let Some(state) = build_state(policy) {
                by_id.insert(
                    id,
                    Prepared {
                        fingerprint,
                        keys_fingerprint,
                        state: Arc::new(state),
                    },
                );
            }
        }
        (Self { by_id }, resets)
    }

    /// Every JWT policy's JWKS source.
    pub fn jwks_sources(&self) -> Vec<JwksSource> {
        self.by_id
            .values()
            .filter_map(|prepared| match prepared.state.as_ref() {
                PolicyState::Jwt { source, .. } => Some(source.clone()),
                PolicyState::RateLimit { .. }
                | PolicyState::Authorization(_)
                | PolicyState::ClientCert(_)
                | PolicyState::Native => None,
            })
            .collect()
    }

    /// The settings fingerprint the state of policy `id` was built from.
    pub fn fingerprint(&self, id: &str) -> Option<u64> {
        self.by_id.get(id).map(|p| p.fingerprint)
    }

    /// Evaluates the policies a route binds. `Ok` carries the validated
    /// identity when the route has a JWT policy. Unknown ids fail closed.
    /// Rate limits are checked in the order the route lists them, and each
    /// spends its token before the next is checked: a request refused by a
    /// later limit has still spent a token of the earlier ones.
    pub fn evaluate(
        &self,
        policy_ids: &[String],
        request: RequestFacts<'_>,
        now: Now,
    ) -> Result<Option<Identity>, Rejection> {
        let Evaluation {
            identity,
            rejection,
            ..
        } = self.decide(policy_ids, request, now);
        match rejection {
            Some(rejection) => Err(rejection),
            None => Ok(identity),
        }
    }

    /// `evaluate`, keeping the identity of a request that was authenticated
    /// and then refused (by authorization or a rate limit), so the access log
    /// can say who was refused. Order: authentication, authorization, rate
    /// limits. A refusal by an authorization policy spends no rate-limit
    /// token.
    pub fn decide(&self, policy_ids: &[String], request: RequestFacts<'_>, now: Now) -> Evaluation {
        let mut identity = None;
        let mut drop_authorization = false;
        // Every credential the client presents has to verify, and one has to
        // be presented (spec 7.2): a credential that is absent is not a
        // failure while another route authenticator verifies; one that is
        // present and wrong always is. The identity is the first verified
        // authenticator's, in `policy_ids` order.
        let mut missing: Option<Rejection> = None;
        for id in policy_ids {
            let Some(prepared) = self.by_id.get(id) else {
                return Evaluation::refused(None, Rejection::InvalidToken);
            };
            let checked = match prepared.state.as_ref() {
                PolicyState::Jwt {
                    rules,
                    identity: identity_rules,
                    source,
                } => check_jwt(id, rules, identity_rules, source, request, now),
                PolicyState::ClientCert(rules) => rules
                    .authenticate(id, request.client_cert, unix_seconds(now.wall))
                    .map_err(Rejection::ClientCert),
                _ => continue,
            };
            match checked {
                Ok(found) => {
                    // Each verified authenticator keeps its own forwarding
                    // rule, whichever identity wins: a JWT policy that does
                    // not forward the token never has it forwarded.
                    drop_authorization |=
                        found.method == AuthMethod::Jwt && !found.forward_credential;
                    identity.get_or_insert(found);
                }
                Err(
                    rejection @ (Rejection::MissingToken
                    | Rejection::ClientCert(ClientCertReason::Missing)),
                ) => {
                    // With nothing presented the 401 carries the challenge of
                    // every bound method that has one (spec 7.2). A client
                    // certificate has none, so a refusal that carries a
                    // challenge is kept, whatever the order of `policy_ids`.
                    if missing.is_none_or(|kept| kept.headers().is_empty()) {
                        missing = Some(rejection);
                    }
                }
                Err(rejection) => return Evaluation::refused(None, rejection),
            }
        }
        if identity.is_none()
            && let Some(rejection) = missing
        {
            return Evaluation::refused(None, rejection);
        }
        for id in policy_ids {
            if let Some(PolicyState::Authorization(authorization)) =
                self.by_id.get(id).map(|p| p.state.as_ref())
            {
                // compile_config guarantees an authenticator (a JWT or a
                // client_cert policy) on the route; a route without an
                // identity is refused all the same.
                let allowed = identity
                    .as_ref()
                    .is_some_and(|identity| authorization.allows(identity));
                if !allowed {
                    return Evaluation::refused(identity, Rejection::Forbidden);
                }
            }
        }
        for id in policy_ids {
            if let Some(PolicyState::RateLimit { key, limiter }) =
                self.by_id.get(id).map(|p| p.state.as_ref())
            {
                let key = match key {
                    RateLimitKey::ClientIp => request
                        .client_ip
                        .map_or_else(|| "unknown".to_string(), |ip| ip.to_string()),
                    // compile_config guarantees an authenticator (a JWT or a
                    // client_cert policy) on the route.
                    // The subject is scoped by the policy that validated it,
                    // so equal `sub` values of different issuers never share
                    // a bucket. Policy ids cannot contain NUL.
                    RateLimitKey::JwtSubject => match identity.as_ref() {
                        Some(i) => format!("{}\u{0}{}", i.policy_id, i.subject),
                        None => return Evaluation::refused(None, Rejection::InvalidToken),
                    },
                    // The qualified consumer, scoped by the authenticating
                    // policy as the subject is. A subject that is not a slug
                    // has no consumer and is keyed by its method and subject,
                    // so such a caller still gets a bucket of its own.
                    RateLimitKey::Consumer => match identity.as_ref() {
                        Some(i) => format!("{}\u{0}{}", i.policy_id, i.rate_limit_principal()),
                        None => return Evaluation::refused(None, Rejection::InvalidToken),
                    },
                };
                if let Admission::Limited { retry_after_secs } = limiter.check(&key, now.monotonic)
                {
                    return Evaluation::refused(
                        identity,
                        Rejection::RateLimited { retry_after_secs },
                    );
                }
            }
        }
        Evaluation {
            identity,
            rejection: None,
            drop_authorization,
        }
    }
}

/// What `PolicySet::decide` found: the identity when authentication
/// succeeded, and the refusal when a later step refused the request.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Evaluation {
    pub identity: Option<Identity>,
    pub rejection: Option<Rejection>,
    /// A JWT policy that verified this request says `forward_credential:
    /// false`: the `Authorization` header must not reach the upstream. This
    /// is a fact about the JWT policy, not about the identity: when a token
    /// and a certificate both verify, the identity is the first of them and
    /// this flag still follows the token. A certificate identity alone never
    /// sets it.
    pub drop_authorization: bool,
}

impl Evaluation {
    fn refused(identity: Option<Identity>, rejection: Rejection) -> Self {
        Self {
            identity,
            rejection: Some(rejection),
            drop_authorization: false,
        }
    }
}

/// Whole seconds since the Unix epoch; a clock before it reads as 0.
fn unix_seconds(wall: SystemTime) -> i64 {
    wall.duration_since(SystemTime::UNIX_EPOCH)
        .map_or(0, |d| i64::try_from(d.as_secs()).unwrap_or(i64::MAX))
}

/// True for an `Authorization` value that is empty or names a scheme other
/// than `Bearer`. Leading spaces and tabs are skipped, because an upstream
/// reads the value without them (HTTP/2 keeps them on the wire). The scheme
/// then ends at the first space or tab, so a Bearer credential with a tab
/// after the scheme still counts as presented (and is then refused as
/// malformed).
fn not_bearer(value: &str) -> bool {
    let value = value.trim_start_matches([' ', '\t']);
    let scheme = value
        .split_once([' ', '\t'])
        .map_or(value, |(scheme, _)| scheme);
    scheme.is_empty() || !scheme.eq_ignore_ascii_case("bearer")
}

/// What stands in for an `Authorization` value that is not visible ASCII but
/// names the `Bearer` scheme: presented, and never a well-formed credential.
pub const UNREADABLE_BEARER: &str = "Bearer \u{fffd}";

/// The text of one raw `Authorization` header value, as `RequestFacts` wants
/// it. A value that is not visible ASCII cannot be read as text. When it
/// names the `Bearer` scheme it was presented and is malformed, so it is
/// returned as `UNREADABLE_BEARER`: a broken credential must never read as
/// "not presented" and let another authenticator admit the request. A value
/// of another scheme stays an empty string, which counts as an
/// `Authorization` header that is not Bearer.
pub fn authorization_text(raw: &[u8]) -> &str {
    let visible = |b: &u8| (0x20..0x7f).contains(b) || *b == b'\t';
    if raw.iter().all(visible)
        && let Ok(text) = std::str::from_utf8(raw)
    {
        return text;
    }
    let start = raw
        .iter()
        .position(|b| !matches!(b, b' ' | b'\t'))
        .unwrap_or(raw.len());
    let rest = &raw[start..];
    let scheme_end = rest
        .iter()
        .position(|b| matches!(b, b' ' | b'\t'))
        .unwrap_or(rest.len());
    if rest[..scheme_end].eq_ignore_ascii_case(b"bearer") {
        UNREADABLE_BEARER
    } else {
        ""
    }
}

fn check_jwt(
    policy_id: &str,
    rules: &JwtRules,
    identity_rules: &IdentityRules,
    source: &JwksSource,
    request: RequestFacts<'_>,
    now: Now,
) -> Result<Identity, Rejection> {
    let token = match request.authorization {
        [] => return Err(Rejection::MissingToken),
        // One header of another scheme (or an empty one) is not a Bearer
        // credential: nothing was presented to this authenticator, and
        // another one on the same route may still authenticate the request.
        [one] if not_bearer(one) => return Err(Rejection::MissingToken),
        // A Bearer credential that is malformed, too long or sent on two
        // lines was presented and is refused, whatever else the request
        // carries.
        values => bearer_token(values).ok_or(Rejection::InvalidToken)?,
    };
    let keys = source
        .cache
        .keys(now.monotonic)
        .ok_or(Rejection::KeysUnavailable)?;
    match validate_verified(token, rules, &keys, now.wall) {
        // An identity that cannot be read safely refuses the token: see
        // `IdentityInvalid`. Its own rejection, so the log can tell it from
        // a token that failed validation.
        Ok(verified) => identity_rules
            .extract(policy_id, verified.subject, &verified.claims)
            .map_err(|_| Rejection::InvalidIdentity),
        Err(JwtError::UnknownKeyId) => {
            // The issuer may have rotated keys: fetch early, but never wait.
            source.cache.request_early_refresh(now.monotonic);
            Err(Rejection::InvalidToken)
        }
        Err(_) => Err(Rejection::InvalidToken),
    }
}
