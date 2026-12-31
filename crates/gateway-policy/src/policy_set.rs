//! Runtime state of every configured policy, and the per-route evaluation:
//! JWT first, then rate limits in the order the route lists them.

use std::collections::HashMap;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::net::IpAddr;
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime};

use gateway_config::{
    CredentialSetDecl, JwksUrl, JwtPolicy, Policy, RateLimitKey, TokenProfile, parse_jwks_url,
};

use crate::api_key;
use crate::authorization::Authorization;
use crate::client_cert::{ClientCertEvidence, ClientCertReason, ClientCertRules, SetFailure};
use crate::decision::{KeyReason, Rejection};
use crate::identity::{AuthMethod, Identity, IdentityRules};
use crate::introspection::{Bearer, Introspection, TokenRefusal, opaque_bearer};
use crate::jwks::JwksCache;
use crate::jwt::{JwtError, JwtRules, bearer_token, validate_verified};
use crate::rate_limit::{Admission, RateLimiter};
use crate::registry::{
    Availability, CredentialRegistry, KeySetHandle, Posture, credential_registry,
};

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
    /// An `authorization` policy: stateless, evaluated after the route's
    /// authenticators and before its rate limits.
    Authorization(Authorization),
    /// An `introspection` policy: the answer cache, the in-flight bound and
    /// the miss limiter. The call is made by the runtime before the decision,
    /// which receives its result (`decide_with_keys_and_bearer`).
    Introspection(Arc<Introspection>),
    /// An `api_key` policy. The key set is not owned here: `set` is the
    /// process-level handle the control-plane channel writes to.
    ApiKey {
        header: String,
        set: Arc<KeySetHandle>,
        forward_credential: bool,
        forward: bool,
        no_claims: Arc<[(String, String)]>,
    },
    /// `ip_access` and `cors` (E1a): stateless and evaluated by the
    /// runtime's own steps, so `evaluate` skips them. Present so a bound
    /// policy id is known (an unknown id fails closed).
    Native,
}

impl PolicyState {
    /// An authenticator whose answer depends on a key set a node may not hold
    /// yet: an `api_key` policy, or a `client_cert` policy that names one.
    fn reads_key_set(&self) -> bool {
        match self {
            PolicyState::ApiKey { .. } => true,
            PolicyState::ClientCert(rules) => rules.set().is_some(),
            _ => false,
        }
    }
}

/// The values of one request header an `api_key` policy reads. Every value
/// line counts: two lines are two values, and two values are a refusal.
#[derive(Clone, Copy)]
pub struct KeyHeader<'a> {
    pub name: &'a str,
    pub values: &'a [&'a str],
}

/// The values are live credentials: the printed form carries the header
/// name and the number of values, never the text.
impl std::fmt::Debug for KeyHeader<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("KeyHeader")
            .field("name", &self.name)
            .field("values", &self.values.len())
            .finish()
    }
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
/// part of a snapshot. Nothing here is process-global except the credential
/// sets an `api_key` policy points at: they live in the registry of
/// `registry.rs` and this set holds handles to them.
#[derive(Debug, Default)]
pub struct PolicySet {
    by_id: HashMap<String, Prepared>,
    /// Freshness posture per declared key set (`spec.credential_sets`).
    postures: HashMap<String, Posture>,
    /// Every declared key set's handle, so a set no policy binds yet still
    /// counts as used by this generation.
    sets: Vec<Arc<KeySetHandle>>,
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
/// what is read from, or required of, a verified token (`identity`,
/// `allow_any_authenticated`, `forward_credential`, `token_profile`,
/// `required_claims`). Changing them leaves the JWKS cache valid.
fn keys_fingerprint(policy: &Policy) -> u64 {
    match policy {
        Policy::Jwt(jwt) => {
            let mut keys_only = jwt.clone();
            keys_only.identity = None;
            keys_only.allow_any_authenticated = None;
            keys_only.forward_credential = None;
            // The profile and the required claims decide what a verified token must
            // carry, not which keys are trusted.
            keys_only.token_profile = None;
            keys_only.required_claims = None;
            policy_fingerprint(&Policy::Jwt(keys_only))
        }
        other => policy_fingerprint(other),
    }
}

/// A policy whose runtime state a reload rebuilt because its settings
/// changed. `kind` is `rate_limit`, `jwks` or `introspection`.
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

/// The rules that decide which tokens of a `jwt` policy are valid.
fn jwt_rules(jwt: &JwtPolicy) -> JwtRules {
    JwtRules {
        issuer: jwt.issuer.clone(),
        audience: jwt.audience.clone(),
        clock_skew: Duration::from_secs(jwt.clock_skew_seconds),
        profile: jwt.token_profile.unwrap_or(TokenProfile::Generic),
        required_claims: jwt.required_claims.clone().unwrap_or_default(),
    }
}

/// Fresh runtime state for one policy; `None` when its `jwks_url` does not
/// parse (`compile_config` rejects those, so this is defensive).
fn build_state(policy: &Policy, registry: &CredentialRegistry) -> Option<PolicyState> {
    Some(match policy {
        Policy::Jwt(jwt) => jwt_state(
            jwt,
            jwt_rules(jwt),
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
        Policy::ApiKey(key) => PolicyState::ApiKey {
            header: key.header_name().to_string(),
            set: registry.attach(&key.credential_set),
            forward_credential: key.forward_credential.unwrap_or(false),
            forward: key
                .identity
                .as_ref()
                .and_then(|i| i.forward)
                .unwrap_or(false),
            no_claims: Arc::from(Vec::new()),
        },
        Policy::ClientCert(c) => {
            PolicyState::ClientCert(ClientCertRules::from_config_in(c, registry))
        }
        Policy::IpAccess(_) | Policy::Cors(_) | Policy::ResponseCache(_) => PolicyState::Native,
        Policy::Introspection(i) => PolicyState::Introspection(Arc::new(Introspection::new(i))),
    })
}

impl PolicySet {
    /// Builds state for every policy of a compiled configuration (whose
    /// `jwks_url`s and route bindings `compile_config` already validated).
    pub fn new(policies: &[Policy]) -> Self {
        Self::carry_over(policies, None).0
    }

    /// Records the freshness posture of the declared key sets and holds a
    /// handle to each, for `spec.credential_sets` of the document.
    pub fn with_credential_sets(
        mut self,
        declared: &[CredentialSetDecl],
        registry: &CredentialRegistry,
    ) -> Self {
        for decl in declared {
            self.postures.insert(
                decl.id.clone(),
                Posture {
                    max_stale: Duration::from_secs(decl.max_stale_seconds()),
                    accept_last_known: decl.accepts_last_known(),
                    grace: Duration::from_secs(decl.stale_grace_seconds()),
                },
            );
            self.sets.push(registry.attach(&decl.id));
        }
        self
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
        Self::carry_over_in(policies, previous, credential_registry())
    }

    /// `carry_over` with the registry the key sets are taken from (the
    /// process registry in production, a private one in tests).
    pub fn carry_over_in(
        policies: &[Policy],
        previous: Option<&PolicySet>,
        registry: &CredentialRegistry,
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
                // Only the identity fields, the profile or the required claims of a `jwt`
                // policy changed: the keys and the JWKS cache stay, so an edit of what is
                // read from or required of a token cannot leave the route without keys
                // while the issuer is slow. The rules are rebuilt from the new policy.
                if prev.keys_fingerprint == keys_fingerprint
                    && let (Policy::Jwt(jwt), PolicyState::Jwt { source, .. }) =
                        (policy, prev.state.as_ref())
                {
                    let state = jwt_state(jwt, jwt_rules(jwt), source.clone());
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
                    | Policy::ResponseCache(_)
                    | Policy::ApiKey(_) => None,
                    Policy::Introspection(_) => Some("introspection"),
                };
                if let Some(kind) = kind {
                    resets.push(StateReset {
                        kind,
                        policy_id: id.clone(),
                    });
                }
            }
            if let Some(state) = build_state(policy, registry) {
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
        (
            Self {
                by_id,
                ..Self::default()
            },
            resets,
        )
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
                | PolicyState::ApiKey { .. }
                | PolicyState::Introspection(_)
                | PolicyState::Native => None,
            })
            .collect()
    }

    /// The state of every `introspection` policy, for the runtime to bind a
    /// client to.
    pub fn introspections(&self) -> Vec<Arc<Introspection>> {
        self.by_id
            .values()
            .filter_map(|prepared| match prepared.state.as_ref() {
                PolicyState::Introspection(state) => Some(Arc::clone(state)),
                _ => None,
            })
            .collect()
    }

    /// The `introspection` policy a route binds (`compile_config` allows at
    /// most one bearer-type policy per route).
    pub fn introspection_for(&self, policy_ids: &[String]) -> Option<Arc<Introspection>> {
        policy_ids.iter().find_map(|id| {
            match self.by_id.get(id).map(|prepared| prepared.state.as_ref()) {
                Some(PolicyState::Introspection(state)) => Some(Arc::clone(state)),
                _ => None,
            }
        })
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
        self.decide_with(policy_ids, request, &[], now)
    }

    /// `decide` for a route that may bind an `api_key` policy: `keys` holds
    /// the values of the header of each such policy (`api_key_headers`).
    ///
    /// Several authenticators on one route (spec 7.2): every credential the
    /// client presents must verify, and at least one must be presented. A
    /// credential that is absent is not a failure while another route
    /// authenticator verifies; one that is present and wrong always is (a
    /// valid key beside an invalid token is a refusal). The identity is the
    /// first verified policy in `policy_ids` order.
    pub fn decide_with(
        &self,
        policy_ids: &[String],
        request: RequestFacts<'_>,
        keys: &[KeyHeader<'_>],
        now: Now,
    ) -> Evaluation {
        self.decide_with_keys_and_bearer(policy_ids, request, keys, None, now)
    }

    /// `decide_with`, for a route that may also bind an `introspection`
    /// policy: `bearer` is what that policy made of the request's credential.
    /// It is one more authenticator under the rule above: a credential that
    /// was presented and refused (`Bearer::Failed`) refuses the request at once,
    /// also when another authenticator would have vouched for it; one that was
    /// not presented (`Bearer::Absent`) leaves the request to the route's other
    /// authenticators and is `MissingToken` when there are none. `Absent`, and
    /// no `bearer` at all (the runtime did not ask), are both checked against
    /// the request's headers: a presented Bearer credential is refused
    /// (`IntrospectionUnavailable`), so a step that forgot to ask or misread the
    /// headers cannot let a request through; a request that presents none is
    /// `Absent`. This is the one entry the runtime calls: it carries the key
    /// headers and the verdict together.
    pub fn decide_with_keys_and_bearer(
        &self,
        policy_ids: &[String],
        request: RequestFacts<'_>,
        keys: &[KeyHeader<'_>],
        bearer: Option<&Bearer>,
        now: Now,
    ) -> Evaluation {
        let mut identity: Option<Identity> = None;
        let mut attempt: Option<Attempt> = None;
        let mut authenticators = 0;
        let mut drop_authorization = false;
        let mut other_authenticator = false;
        let mut unavailable: Option<Rejection> = None;
        // With nothing presented the 401 carries the challenge of every bound
        // method that has one (`response_headers`). A client certificate has
        // none: a route that binds only `client_cert` policies answers with
        // the certificate's own `missing` refusal.
        let mut challenge_bound = false;
        for id in policy_ids {
            let Some(prepared) = self.by_id.get(id) else {
                return Evaluation::refused(None, None, Rejection::InvalidToken);
            };
            let (method, found) = match prepared.state.as_ref() {
                PolicyState::Jwt {
                    rules,
                    identity: identity_rules,
                    source,
                } => (
                    AuthMethod::Jwt,
                    match check_jwt(id, rules, identity_rules, source, request, now) {
                        // The identity rules carry the policy's
                        // `forward_credential`.
                        Ok(found) => Presented::Verified(Box::new(found)),
                        Err(Rejection::MissingToken) => Presented::Absent,
                        Err(rejection) => Presented::Failed(rejection),
                    },
                ),
                PolicyState::ApiKey { .. } => (
                    AuthMethod::ApiKey,
                    self.check_api_key(id, prepared, keys, now),
                ),
                PolicyState::Introspection(_) => (
                    AuthMethod::Introspection,
                    match bearer {
                        Some(Bearer::Verified(found)) => Presented::Verified(found.clone()),
                        Some(Bearer::Failed(rejection)) => Presented::Failed(*rejection),
                        // `Absent` is the runtime's word that no Bearer credential was
                        // presented, and it is checked against the headers: a runtime
                        // that misread them must not let a request through beside
                        // another authenticator.
                        Some(Bearer::Absent) | None => match opaque_bearer(request.authorization) {
                            Err(TokenRefusal::Missing) => Presented::Absent,
                            _ => Presented::Failed(Rejection::IntrospectionUnavailable),
                        },
                    },
                ),
                PolicyState::ClientCert(rules) => (
                    AuthMethod::ClientCert,
                    self.check_client_cert(id, rules, request, now),
                ),
                _ => continue,
            };
            authenticators += 1;
            // Only a policy that reads a key set can be unavailable: any
            // other authenticator of the route has an answer of its own.
            // One that reads a usable set and was shown nothing has one too
            // (the `Absent` arm below).
            other_authenticator |= !prepared.state.reads_key_set();
            challenge_bound |= method != AuthMethod::ClientCert;
            let this = Attempt {
                policy_id: id.clone(),
                method,
            };
            match found {
                Presented::Absent => {
                    other_authenticator = true;
                    attempt.get_or_insert(this);
                }
                Presented::AbsentUnavailable(rejection) => {
                    unavailable.get_or_insert(rejection);
                    attempt.get_or_insert(this);
                }
                Presented::Verified(found) => {
                    drop_authorization |=
                        matches!(found.method, AuthMethod::Jwt | AuthMethod::Introspection)
                            && !found.forward_credential;
                    if identity.is_none() {
                        identity = Some(*found);
                        attempt = Some(this);
                    }
                }
                Presented::Failed(rejection) => {
                    return Evaluation::refused(None, Some(this), rejection);
                }
            }
        }
        if authenticators > 0 && identity.is_none() {
            // A route where no bound authenticator holds a usable key set
            // answers that, not a challenge for a credential nobody can
            // check. One usable authenticator is enough for the 401.
            if let Some(rejection) = unavailable.filter(|_| !other_authenticator) {
                return Evaluation::refused(None, attempt, rejection);
            }
            let missing = if challenge_bound {
                Rejection::MissingToken
            } else {
                Rejection::ClientCert(ClientCertReason::Missing)
            };
            return Evaluation::refused(None, attempt, missing);
        }
        for id in policy_ids {
            if let Some(PolicyState::Authorization(authorization)) =
                self.by_id.get(id).map(|p| p.state.as_ref())
            {
                // compile_config guarantees an authenticating policy on the
                // route; a route without an identity is refused all the same.
                let allowed = identity
                    .as_ref()
                    .is_some_and(|identity| authorization.allows(identity));
                if !allowed {
                    return Evaluation::refused(identity, attempt, Rejection::Forbidden);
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
                    // compile_config guarantees an authenticating policy on the
                    // route. The subject is scoped by the policy that validated it,
                    // so equal `sub` values of different issuers never share
                    // a bucket. Policy ids cannot contain NUL.
                    RateLimitKey::JwtSubject => match identity.as_ref() {
                        Some(i) => format!("{}\u{0}{}", i.policy_id, i.subject),
                        None => return Evaluation::refused(None, attempt, Rejection::InvalidToken),
                    },
                    // The qualified consumer, scoped by the authenticating
                    // policy as the subject is. A subject that is not a slug
                    // has no consumer and is keyed by its method and subject,
                    // so such a caller still gets a bucket of its own.
                    RateLimitKey::Consumer => match identity.as_ref() {
                        Some(i) => format!("{}\u{0}{}", i.policy_id, i.rate_limit_principal()),
                        None => return Evaluation::refused(None, attempt, Rejection::InvalidToken),
                    },
                };
                if let Admission::Limited { retry_after_secs } = limiter.check(&key, now.monotonic)
                {
                    return Evaluation::refused(
                        identity,
                        attempt,
                        Rejection::RateLimited { retry_after_secs },
                    );
                }
            }
        }
        Evaluation {
            identity,
            rejection: None,
            attempt,
            drop_authorization,
        }
    }

    /// A `client_cert` policy: the static rows, or the key set it names.
    fn check_client_cert(
        &self,
        policy_id: &str,
        rules: &ClientCertRules,
        request: RequestFacts<'_>,
        now: Now,
    ) -> Presented {
        let unix = unix_seconds(now.wall);
        let Some(set) = rules.set() else {
            return match rules.authenticate(policy_id, request.client_cert, unix) {
                Ok(found) => Presented::Verified(Box::new(found)),
                Err(ClientCertReason::Missing) => Presented::Absent,
                Err(reason) => Presented::Failed(Rejection::ClientCert(reason)),
            };
        };
        let posture = self.postures.get(set.id()).copied().unwrap_or_default();
        let availability = set.availability(&posture, now.monotonic);
        let presented = matches!(
            request.client_cert,
            Some(evidence) if *evidence != ClientCertEvidence::Refused(ClientCertReason::Missing)
        );
        let unusable = |rejection: Rejection| {
            // With no certificate the set is still reported, so a route that
            // binds only this set answers 503 and not a challenge nobody
            // could answer (the same rule as for API keys).
            if presented {
                Presented::Failed(rejection)
            } else {
                Presented::AbsentUnavailable(rejection)
            }
        };
        match rules.authenticate_with_set(policy_id, request.client_cert, unix, availability) {
            Ok(found) => {
                if availability == Availability::StaleAccepted {
                    set.count_stale_accept();
                }
                Presented::Verified(Box::new(found))
            }
            Err(SetFailure::Refused(ClientCertReason::Missing)) => Presented::Absent,
            Err(SetFailure::Refused(reason)) => Presented::Failed(Rejection::ClientCert(reason)),
            Err(SetFailure::Unavailable) => unusable(Rejection::CredentialsUnavailable),
            Err(SetFailure::Stale) => unusable(Rejection::CredentialsStale),
        }
    }

    fn check_api_key(
        &self,
        policy_id: &str,
        prepared: &Prepared,
        keys: &[KeyHeader<'_>],
        now: Now,
    ) -> Presented {
        let PolicyState::ApiKey {
            header,
            set,
            forward_credential,
            forward,
            no_claims,
        } = prepared.state.as_ref()
        else {
            return Presented::Absent;
        };
        // Every value of the bound header counts, whichever entry of `keys`
        // carries it: a repeated header is never hidden by taking the first.
        let mut values = keys
            .iter()
            .filter(|k| k.name.eq_ignore_ascii_case(header))
            .flat_map(|k| k.values.iter().copied());
        let first = values.next();
        if first.is_some() && values.next().is_some() {
            // A duplicate is a refusal, never "first wins".
            return Presented::Failed(Rejection::InvalidKey(KeyReason::Malformed));
        }
        let posture = self.postures.get(set.id()).copied().unwrap_or_default();
        let availability = set.availability(&posture, now.monotonic);
        let Some(value) = first else {
            // Nothing presented. The set being unavailable is still reported,
            // so a route that binds only key policies can answer 503 instead
            // of a challenge no key could answer.
            return match availability {
                Availability::Pending => {
                    Presented::AbsentUnavailable(Rejection::CredentialsUnavailable)
                }
                Availability::Stale => Presented::AbsentUnavailable(Rejection::CredentialsStale),
                Availability::StaleAccepted | Availability::Fresh => Presented::Absent,
            };
        };
        match availability {
            Availability::Pending => return Presented::Failed(Rejection::CredentialsUnavailable),
            Availability::Stale => return Presented::Failed(Rejection::CredentialsStale),
            Availability::StaleAccepted | Availability::Fresh => {}
        }
        let stale_accepted = matches!(availability, Availability::StaleAccepted);
        let Some(key) = api_key::parse(value) else {
            return Presented::Failed(Rejection::InvalidKey(KeyReason::Malformed));
        };
        // A wall clock before the epoch is a broken clock: it must not make
        // an expired key look valid, so every key reads as expired.
        let unix = now
            .wall
            .duration_since(SystemTime::UNIX_EPOCH)
            .map_or(i64::MAX, |d| i64::try_from(d.as_secs()).unwrap_or(i64::MAX));
        match set.verify(&key, unix) {
            Ok(verified) => {
                // Only a key that a stale set actually accepted counts: a
                // refused key says nothing about how far the stated
                // trade-off was used.
                if stale_accepted {
                    set.count_stale_accept();
                }
                Presented::Verified(Box::new(Identity {
                    policy_id: policy_id.to_string(),
                    method: AuthMethod::ApiKey,
                    subject: verified.credential_id.to_string(),
                    consumer: Some(Arc::clone(&verified.consumer.qualified)),
                    tenant: verified.consumer.tenant,
                    scopes: verified.consumer.scopes,
                    roles: verified.consumer.roles,
                    claims: Arc::clone(no_claims),
                    credential_id: Some(verified.credential_id),
                    forward: *forward,
                    forward_credential: *forward_credential,
                }))
            }
            Err(failure) => Presented::Failed(Rejection::InvalidKey(failure.into())),
        }
    }

    /// The header names of the `api_key` policies a route binds, so the
    /// caller can collect their values (`decide_with`).
    pub fn api_key_headers(&self, policy_ids: &[String]) -> Vec<&str> {
        policy_ids
            .iter()
            .filter_map(|id| match self.by_id.get(id)?.state.as_ref() {
                PolicyState::ApiKey { header, .. } => Some(header.as_str()),
                _ => None,
            })
            .collect()
    }

    /// The key headers the gateway removes before the upstream sees the
    /// request: those of bound policies that do not forward the credential.
    pub fn hidden_key_headers(&self, policy_ids: &[String]) -> Vec<&str> {
        policy_ids
            .iter()
            .filter_map(|id| match self.by_id.get(id)?.state.as_ref() {
                PolicyState::ApiKey {
                    header,
                    forward_credential: false,
                    ..
                } => Some(header.as_str()),
                _ => None,
            })
            .collect()
    }

    /// The response headers of a refusal on a route: one `WWW-Authenticate`
    /// challenge per bound method when nothing was presented, the challenge
    /// of the failing method otherwise. The key challenge names the header,
    /// never a value.
    pub fn response_headers(
        &self,
        policy_ids: &[String],
        rejection: Rejection,
    ) -> Vec<(&'static str, String)> {
        let key_challenges: Vec<String> = self
            .api_key_headers(policy_ids)
            .into_iter()
            .map(|h| format!("ApiKey header=\"{h}\""))
            .collect();
        let has_bearer = policy_ids.iter().any(|id| {
            matches!(
                self.by_id.get(id).map(|p| p.state.as_ref()),
                Some(PolicyState::Jwt { .. } | PolicyState::Introspection(_))
            )
        });
        let challenge = |value: String| ("www-authenticate", value);
        match rejection {
            Rejection::MissingToken => {
                let mut out = Vec::new();
                if has_bearer {
                    out.push(challenge("Bearer".into()));
                }
                out.extend(key_challenges.into_iter().map(challenge));
                out
            }
            Rejection::InvalidKey(_) => key_challenges.into_iter().map(challenge).collect(),
            other => other.headers(),
        }
    }

    /// Per declared key set: how this node's copy stands (`/v1/status`).
    pub fn credential_status(&self, now: Instant) -> Vec<CredentialStatus> {
        let mut out: Vec<CredentialStatus> = self
            .sets
            .iter()
            .map(|handle| {
                let posture = self.postures.get(handle.id()).copied().unwrap_or_default();
                let status = handle.status(now);
                let state = match handle.availability(&posture, now) {
                    Availability::Pending => "pending",
                    Availability::Fresh => "fresh",
                    Availability::StaleAccepted | Availability::Stale => "stale",
                };
                CredentialStatus {
                    key_set: status.key_set,
                    state,
                    epoch: status.epoch,
                    generation: status.generation,
                    entries: status.entries,
                    age_seconds: status.age.map(|a| a.as_secs()),
                    stale_accepts: handle.stale_accepts(),
                    answered: handle.answered(),
                }
            })
            .collect();
        out.sort_by(|a, b| a.key_set.cmp(&b.key_set));
        out
    }
}

/// How one declared key set stands on this node.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CredentialStatus {
    pub key_set: String,
    /// `pending` (nothing received), `fresh` or `stale`.
    pub state: &'static str,
    pub epoch: u64,
    pub generation: u64,
    pub entries: usize,
    pub age_seconds: Option<u64>,
    pub stale_accepts: u64,
    /// Messages answered: `[full ack, full nack, delta ack, delta nack]`.
    pub answered: [u64; 4],
}

/// What one authenticator found in the request.
enum Presented {
    /// Nothing of this method was presented.
    Absent,
    /// Nothing was presented and the key set that could verify it is not
    /// usable (pending, or stale and refusing). Only a route with no other
    /// authenticator answers it; the others keep the presence rules.
    AbsentUnavailable(Rejection),
    Verified(Box<Identity>),
    Failed(Rejection),
}

/// The authenticator a request was evaluated by, for the access log and the
/// `gatewayd_auth_total` metric: the one that verified it, the one that
/// refused it, or the first bound one when nothing was presented.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Attempt {
    pub policy_id: String,
    pub method: AuthMethod,
}

/// What `PolicySet::decide` found: the identity when authentication
/// succeeded, and the refusal when a later step refused the request.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Evaluation {
    pub identity: Option<Identity>,
    pub rejection: Option<Rejection>,
    /// The authenticator the request met, when the route binds one.
    pub attempt: Option<Attempt>,
    /// A JWT or introspection policy that verified this request says
    /// `forward_credential: false`: the `Authorization` header must not reach
    /// the upstream. This is a fact about that policy, not about the identity:
    /// when a key and a token are both presented and verified, the identity is
    /// the first of them and this flag still follows the token. An `api_key`
    /// or a certificate identity alone never sets it.
    pub drop_authorization: bool,
}

impl Evaluation {
    fn refused(identity: Option<Identity>, attempt: Option<Attempt>, rejection: Rejection) -> Self {
        Self {
            identity,
            rejection: Some(rejection),
            attempt,
            drop_authorization: false,
        }
    }
}

/// Whole seconds since the Unix epoch, for the expiry of a client
/// certificate; a clock before it reads as the far future, so everything
/// reads as expired (the same as for API keys).
fn unix_seconds(wall: SystemTime) -> i64 {
    wall.duration_since(SystemTime::UNIX_EPOCH)
        .map_or(i64::MAX, |d| i64::try_from(d.as_secs()).unwrap_or(i64::MAX))
}

/// True for an `Authorization` value that is empty or names a scheme other
/// than `Bearer`. The scheme ends at the first space or tab, so a Bearer
/// credential with a tab after the scheme still counts as presented (and is
/// then refused as malformed). Leading spaces and tabs are skipped, because
/// an upstream reads the value without them (HTTP/2 keeps them on the wire):
/// a Bearer credential behind them is presented, and refused as malformed.
pub(crate) fn not_bearer(value: &str) -> bool {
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
/// `Authorization` header that is not Bearer. Leading spaces and tabs are
/// skipped before the scheme is read, because an upstream reads the value
/// without them (HTTP/2 keeps them on the wire).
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
    let raw = &raw[start..];
    let scheme_end = raw
        .iter()
        .position(|b| matches!(b, b' ' | b'\t'))
        .unwrap_or(raw.len());
    if raw[..scheme_end].eq_ignore_ascii_case(b"bearer") {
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
        // another one on the same route (a key, a client certificate) may
        // still authenticate the request.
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
