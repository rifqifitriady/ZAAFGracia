//! The caller of a request: who the validated credential says it is, and the
//! few facts about it that an `authorization` policy may read.
//!
//! Only the JWT method produces an identity today; the other methods of the
//! credentials design (API key, introspection, client certificate) are named
//! here so that a consumer is always qualified by the method that produced
//! it (`jwt:alice` and `api_key:alice` are two different callers).

use std::fmt;
use std::sync::Arc;

use gateway_config::{
    DEFAULT_INTROSPECTION_SCOPE_CLAIMS, DEFAULT_SCOPE_CLAIMS, DEFAULT_TENANT, JwtIdentity,
};
pub use gateway_config::{is_consumer_id, is_slug};
use serde_json::{Map, Value};

/// Most scope values, role values and retained claims one identity holds.
pub const MAX_VALUES: usize = 64;
/// Longest scope, role, tenant or claim value, in bytes.
pub const MAX_VALUE_BYTES: usize = 128;

/// How the caller was authenticated.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum AuthMethod {
    ApiKey,
    Jwt,
    Introspection,
    ClientCert,
}

impl AuthMethod {
    /// The method name, also the prefix of a qualified consumer.
    pub fn as_str(self) -> &'static str {
        match self {
            AuthMethod::ApiKey => "api_key",
            AuthMethod::Jwt => "jwt",
            AuthMethod::Introspection => "introspection",
            AuthMethod::ClientCert => "client_cert",
        }
    }

    /// The method named by the part of `consumer` before its first colon.
    pub fn of_consumer(consumer: &str) -> Option<AuthMethod> {
        let (prefix, _) = consumer.split_once(':')?;
        [
            AuthMethod::ApiKey,
            AuthMethod::Jwt,
            AuthMethod::Introspection,
            AuthMethod::ClientCert,
        ]
        .into_iter()
        .find(|m| m.as_str() == prefix)
    }
}

/// The validated caller of a request. Request-scoped: it is never stored
/// beyond the request. The shared fields are `Arc`s, so handing the identity
/// from one step to the next copies pointers, not values.
#[derive(Clone, PartialEq, Eq)]
pub struct Identity {
    /// The policy that authenticated the request.
    pub policy_id: String,
    pub method: AuthMethod,
    /// The token's `sub` (without control characters, at most 256 bytes).
    pub subject: String,
    /// `<method>:<sub>` (`jwt:alice`, `introspection:alice`) when `sub` is a
    /// consumer id (`is_consumer_id`), else none: a consumer rule then matches
    /// nothing.
    pub consumer: Option<Arc<str>>,
    pub tenant: Arc<str>,
    /// Sorted, without duplicates.
    pub scopes: Arc<[String]>,
    /// Sorted, without duplicates.
    pub roles: Arc<[String]>,
    /// The claims `identity.claims` names, as `(name, value)` in that order.
    pub claims: Arc<[(String, String)]>,
    /// The credential's own id (an API key's lookup id); none for a JWT.
    pub credential_id: Option<Arc<str>>,
    /// The policy asked for the identity to be sent upstream as
    /// `x-zaaf-auth-*` headers (`identity.forward`).
    pub forward: bool,
    /// The policy lets the caller's own credential (the `Authorization`
    /// header of a JWT) reach the upstream. True unless the policy says
    /// `forward_credential: false`; the proxy removes the header otherwise.
    pub forward_credential: bool,
}

/// Scopes, roles and claims are the caller's data: the printed form of an
/// identity carries their counts, never their values, so that a stray
/// `{:?}` cannot put them in a log.
impl fmt::Debug for Identity {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Identity")
            .field("policy_id", &self.policy_id)
            .field("method", &self.method)
            .field("scopes", &self.scopes.len())
            .field("roles", &self.roles.len())
            .field("claims", &self.claims.len())
            .finish_non_exhaustive()
    }
}

impl Identity {
    /// What this identity holds in memory, estimated from the lengths of what
    /// it stores: the text of every field, a `String` header (24 bytes) for
    /// each scope, role and claim part, and a fixed allowance for the
    /// structure, the shared-pointer headers and the table slot that holds it.
    /// A bound worked out from the lengths, not a measurement; it is used to
    /// bound a cache by bytes.
    pub fn retained_bytes(&self) -> usize {
        const FIXED: usize = 400;
        const STRING_HEADER: usize = 24;
        let list = |values: &[String]| {
            values
                .iter()
                .map(|v| STRING_HEADER + v.len())
                .sum::<usize>()
        };
        FIXED
            + self.policy_id.len()
            + self.subject.len()
            + self.consumer.as_ref().map_or(0, |c| c.len())
            + self.tenant.len()
            + list(&self.scopes)
            + list(&self.roles)
            + self
                .claims
                .iter()
                .map(|(name, value)| 2 * STRING_HEADER + name.len() + value.len())
                .sum::<usize>()
            + self.credential_id.as_ref().map_or(0, |c| c.len())
    }

    /// The consumer as the rate limiter keys it: the qualified consumer, or
    /// the method and subject when the subject is not a consumer id, so that a
    /// caller without a consumer still has its own bucket.
    pub fn rate_limit_principal(&self) -> String {
        match &self.consumer {
            Some(consumer) => consumer.to_string(),
            None => format!("{}:{}", self.method.as_str(), self.subject),
        }
    }
}

/// A token whose identity claims cannot be read safely: wrong type, an
/// oversize list or value, a tenant that is not a slug. The request is
/// refused (401), because dropping a value could drop one a `deny` rule needs.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IdentityInvalid;

/// Where the identity of a JWT comes from, with the defaults resolved.
#[derive(Debug, Clone)]
pub struct IdentityRules {
    /// The method of the identities this builds: `Jwt`, or `Introspection` for
    /// an `introspection` policy.
    method: AuthMethod,
    scope_claims: Vec<String>,
    role_path: Vec<String>,
    tenant_claim: Option<String>,
    claims: Vec<String>,
    forward: bool,
    forward_credential: bool,
    default_tenant: Arc<str>,
    empty: Arc<[String]>,
    no_claims: Arc<[(String, String)]>,
}

impl IdentityRules {
    /// No `identity` block: nothing is read from the claims.
    pub fn disabled() -> Self {
        Self::build(Vec::new(), Vec::new(), None, Vec::new(), false)
    }

    pub fn from_config(identity: &JwtIdentity) -> Self {
        Self::build(
            identity
                .scope_claims
                .clone()
                .unwrap_or_else(|| DEFAULT_SCOPE_CLAIMS.iter().map(|s| s.to_string()).collect()),
            identity.role_claim.clone().unwrap_or_default(),
            identity.tenant_claim.clone(),
            identity.claims.clone(),
            identity.forward.unwrap_or(false),
        )
    }

    /// The rules of an `introspection` policy: the same block as a `jwt`
    /// policy, read from the introspection response, with `scope` alone as the
    /// default scope claim (RFC 7662 has no `scp`) and the method
    /// `introspection`.
    pub fn for_introspection(identity: Option<&JwtIdentity>) -> Self {
        let mut rules = match identity {
            None => Self::disabled(),
            Some(identity) => Self::build(
                identity.scope_claims.clone().unwrap_or_else(|| {
                    DEFAULT_INTROSPECTION_SCOPE_CLAIMS
                        .iter()
                        .map(|s| s.to_string())
                        .collect()
                }),
                identity.role_claim.clone().unwrap_or_default(),
                identity.tenant_claim.clone(),
                identity.claims.clone(),
                identity.forward.unwrap_or(false),
            ),
        };
        rules.method = AuthMethod::Introspection;
        rules
    }

    fn build(
        scope_claims: Vec<String>,
        role_path: Vec<String>,
        tenant_claim: Option<String>,
        claims: Vec<String>,
        forward: bool,
    ) -> Self {
        Self {
            method: AuthMethod::Jwt,
            scope_claims,
            role_path,
            tenant_claim,
            claims,
            forward,
            forward_credential: true,
            default_tenant: Arc::from(DEFAULT_TENANT),
            empty: Arc::from(Vec::new()),
            no_claims: Arc::from(Vec::new()),
        }
    }

    /// Whether the identities this extracts say the caller's own credential
    /// goes on to the upstream. The default is `true`, the behaviour before
    /// the setting existed.
    pub fn with_forward_credential(mut self, forward_credential: bool) -> Self {
        self.forward_credential = forward_credential;
        self
    }

    /// The identity of a token whose signature and claims were validated
    /// (`claims` is the claim set of a `Verified` token), or of an active
    /// introspection response.
    pub fn extract(
        &self,
        policy_id: &str,
        subject: String,
        claims: &Map<String, Value>,
    ) -> Result<Identity, IdentityInvalid> {
        let scopes = self.scopes(claims)?;
        let roles = self.roles(claims)?;
        let tenant = self.tenant(claims)?;
        let retained = self.retained(claims)?;
        Ok(Identity {
            policy_id: policy_id.to_string(),
            method: self.method,
            consumer: is_consumer_id(&subject)
                .then(|| Arc::from(format!("{}:{subject}", self.method.as_str()))),
            subject,
            tenant,
            scopes,
            roles,
            claims: retained,
            credential_id: None,
            forward: self.forward,
            forward_credential: self.forward_credential,
        })
    }

    fn scopes(&self, claims: &Map<String, Value>) -> Result<Arc<[String]>, IdentityInvalid> {
        let mut values = Vec::new();
        for name in &self.scope_claims {
            match claims.get(name) {
                None => {}
                Some(Value::String(text)) => {
                    for token in text.split(' ').filter(|t| !t.is_empty()) {
                        values.push(value(token)?);
                    }
                }
                Some(Value::Array(items)) => strings(items, &mut values)?,
                Some(_) => return Err(IdentityInvalid),
            }
        }
        self.set(values)
    }

    fn roles(&self, claims: &Map<String, Value>) -> Result<Arc<[String]>, IdentityInvalid> {
        let Some((last, parents)) = self.role_path.split_last() else {
            return Ok(Arc::clone(&self.empty));
        };
        let mut object = claims;
        for name in parents {
            match object.get(name) {
                None => return Ok(Arc::clone(&self.empty)),
                Some(Value::Object(next)) => object = next,
                Some(_) => return Err(IdentityInvalid),
            }
        }
        let mut values = Vec::new();
        match object.get(last) {
            None => {}
            Some(Value::Array(items)) => strings(items, &mut values)?,
            Some(_) => return Err(IdentityInvalid),
        }
        self.set(values)
    }

    fn tenant(&self, claims: &Map<String, Value>) -> Result<Arc<str>, IdentityInvalid> {
        let Some(name) = &self.tenant_claim else {
            return Ok(Arc::clone(&self.default_tenant));
        };
        match claims.get(name) {
            None => Ok(Arc::clone(&self.default_tenant)),
            Some(Value::String(tenant)) if is_slug(tenant) => Ok(Arc::from(tenant.as_str())),
            Some(_) => Err(IdentityInvalid),
        }
    }

    fn retained(
        &self,
        claims: &Map<String, Value>,
    ) -> Result<Arc<[(String, String)]>, IdentityInvalid> {
        if self.claims.is_empty() {
            return Ok(Arc::clone(&self.no_claims));
        }
        let mut kept = Vec::new();
        for name in &self.claims {
            match claims.get(name) {
                None => {}
                Some(Value::String(text)) => kept.push((name.clone(), value(text)?)),
                Some(_) => return Err(IdentityInvalid),
            }
        }
        Ok(kept.into())
    }

    /// Sorted and without duplicates; the bound of `MAX_VALUES` counts the
    /// distinct values that remain, so a token that repeats one scope many
    /// times is not refused for it.
    fn set(&self, mut values: Vec<String>) -> Result<Arc<[String]>, IdentityInvalid> {
        if values.is_empty() {
            return Ok(Arc::clone(&self.empty));
        }
        values.sort_unstable();
        values.dedup();
        if values.len() > MAX_VALUES {
            return Err(IdentityInvalid);
        }
        Ok(values.into())
    }
}

fn strings(items: &[Value], out: &mut Vec<String>) -> Result<(), IdentityInvalid> {
    for item in items {
        let Value::String(text) = item else {
            return Err(IdentityInvalid);
        };
        out.push(value(text)?);
    }
    Ok(())
}

/// A value of 1 to 128 visible ASCII characters (no space, no control).
fn value(text: &str) -> Result<String, IdentityInvalid> {
    if (1..=MAX_VALUE_BYTES).contains(&text.len())
        && text.bytes().all(|b| (b'!'..=b'~').contains(&b))
    {
        Ok(text.to_string())
    } else {
        Err(IdentityInvalid)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn claims(value: Value) -> Map<String, Value> {
        value.as_object().cloned().expect("an object")
    }

    fn rules(identity: serde_json::Value) -> IdentityRules {
        let identity: JwtIdentity = serde_json::from_value(identity).expect("identity block");
        IdentityRules::from_config(&identity)
    }

    fn extract(rules: &IdentityRules, claims: Value) -> Result<Identity, IdentityInvalid> {
        rules.extract("jwt", "alice".to_string(), &claims_of(claims))
    }

    fn claims_of(value: Value) -> Map<String, Value> {
        claims(value)
    }

    #[test]
    fn a_policy_without_an_identity_block_reads_nothing() {
        let id = IdentityRules::disabled()
            .extract(
                "jwt",
                "alice".into(),
                &claims(json!({"scope": "orders:read", "roles": ["admin"], "tenant": "acme"})),
            )
            .expect("identity");
        assert!(id.scopes.is_empty() && id.roles.is_empty() && id.claims.is_empty());
        assert_eq!(&*id.tenant, "default");
    }

    #[test]
    fn the_forward_flag_follows_the_identity_block() {
        assert!(
            !IdentityRules::disabled()
                .extract("jwt", "a".into(), &Map::new())
                .unwrap()
                .forward
        );
        for (block, expected) in [
            (json!({}), false),
            (json!({"forward": false}), false),
            (json!({"forward": true}), true),
        ] {
            let id = rules(block.clone())
                .extract("jwt", "a".into(), &Map::new())
                .unwrap();
            assert_eq!(id.forward, expected, "{block}");
        }
    }

    #[test]
    fn scopes_come_from_scope_and_scp_by_default_sorted_and_without_duplicates() {
        let id = extract(
            &rules(json!({})),
            json!({"scope": "b a  b", "scp": ["c", "a"]}),
        )
        .expect("identity");
        assert_eq!(&*id.scopes, ["a", "b", "c"]);
    }

    #[test]
    fn scope_claims_can_be_narrowed_and_an_empty_list_reads_none() {
        let narrow = rules(json!({"scope_claims": ["scp"]}));
        let id = extract(&narrow, json!({"scope": "a", "scp": "b"})).expect("identity");
        assert_eq!(&*id.scopes, ["b"]);
        let none = rules(json!({"scope_claims": []}));
        let id = extract(&none, json!({"scope": "a"})).expect("identity");
        assert!(id.scopes.is_empty());
    }

    #[test]
    fn roles_follow_a_nested_path_and_a_missing_key_is_no_roles() {
        let nested = rules(json!({"role_claim": ["realm_access", "roles"]}));
        let id = extract(
            &nested,
            json!({"realm_access": {"roles": ["viewer", "admin"]}}),
        )
        .expect("identity");
        assert_eq!(&*id.roles, ["admin", "viewer"]);
        let id = extract(&nested, json!({"other": 1})).expect("identity");
        assert!(id.roles.is_empty());
    }

    #[test]
    fn a_claim_of_the_wrong_shape_refuses_the_token() {
        let all = rules(json!({
            "role_claim": ["roles"], "tenant_claim": "tid", "claims": ["dept"]
        }));
        for bad in [
            json!({"scope": 7}),
            json!({"scope": ["a", 1]}),
            json!({"roles": "admin"}),
            json!({"roles": [1]}),
            json!({"tid": 5}),
            json!({"tid": "Not A Slug"}),
            json!({"dept": ["a"]}),
            json!({"scope": "has\u{7f}control"}),
        ] {
            assert_eq!(extract(&all, bad.clone()), Err(IdentityInvalid), "{bad}");
        }
    }

    #[test]
    fn a_role_path_through_a_non_object_refuses_the_token() {
        let nested = rules(json!({"role_claim": ["a", "roles"]}));
        assert_eq!(extract(&nested, json!({"a": [1]})), Err(IdentityInvalid));
    }

    #[test]
    fn too_many_or_too_long_values_refuse_the_token() {
        // The bounds are part of the contract (spec 6.2), not only of this code.
        assert_eq!((MAX_VALUES, MAX_VALUE_BYTES), (64, 128));
        let defaults = rules(json!({}));
        let many: Vec<String> = (0..=MAX_VALUES).map(|n| format!("s{n}")).collect();
        assert_eq!(
            extract(&defaults, json!({ "scp": many })),
            Err(IdentityInvalid)
        );
        let at_limit: Vec<String> = (0..MAX_VALUES).map(|n| format!("s{n}")).collect();
        assert!(extract(&defaults, json!({ "scp": at_limit })).is_ok());
        let long = "x".repeat(MAX_VALUE_BYTES + 1);
        assert_eq!(
            extract(&defaults, json!({ "scp": [long] })),
            Err(IdentityInvalid)
        );
    }

    #[test]
    fn the_tenant_defaults_and_must_be_a_slug() {
        let tenant = rules(json!({"tenant_claim": "tid"}));
        let id = extract(&tenant, json!({"tid": "acme"})).expect("identity");
        assert_eq!(&*id.tenant, "acme");
        let id = extract(&tenant, json!({})).expect("identity");
        assert_eq!(&*id.tenant, "default");
        // Upper case, a leading digit (the one place a tenant differs from a consumer id), a
        // space and an empty string are not slugs.
        for bad in ["Acme", "1acme", "a b", ""] {
            assert_eq!(
                extract(&tenant, json!({"tid": bad})),
                Err(IdentityInvalid),
                "{bad:?}"
            );
        }
    }

    #[test]
    fn the_value_bound_counts_distinct_values_after_the_duplicates_are_removed() {
        let defaults = rules(json!({}));
        let distinct: Vec<String> = (0..=MAX_VALUES).map(|n| format!("s{n}")).collect();
        assert_eq!(
            extract(&defaults, json!({ "scp": distinct })),
            Err(IdentityInvalid)
        );
        // Two hundred copies of one scope are one value.
        let repeated = vec!["s0"; 200];
        let id = extract(&defaults, json!({ "scp": repeated })).expect("identity");
        assert_eq!(&*id.scopes, ["s0"]);
        // Two claims that name the same scopes are unioned before the count.
        let id =
            extract(&defaults, json!({ "scope": "a b", "scp": ["b", "c"] })).expect("identity");
        assert_eq!(&*id.scopes, ["a", "b", "c"]);
    }

    #[test]
    fn a_malformed_claim_is_ignored_when_the_policy_reads_none() {
        let id = IdentityRules::disabled()
            .extract(
                "jwt",
                "alice".into(),
                &claims(json!({"scope": 5, "scp": {"a": 1}, "tid": 7, "roles": "x"})),
            )
            .expect("identity");
        assert!(id.scopes.is_empty() && id.roles.is_empty() && id.claims.is_empty());
        assert_eq!(&*id.tenant, "default");
    }

    #[test]
    fn retained_claims_keep_the_configured_order() {
        let keep = rules(json!({"claims": ["dept", "tier"]}));
        let id = extract(&keep, json!({"tier": "gold", "dept": "ops"})).expect("identity");
        assert_eq!(
            &*id.claims,
            [
                ("dept".into(), "ops".into()),
                ("tier".into(), "gold".into())
            ]
        );
    }

    #[test]
    fn the_consumer_is_qualified_by_the_method_and_only_for_a_consumer_id_subject() {
        let r = IdentityRules::disabled();
        let id = r.extract("jwt", "alice".into(), &Map::new()).expect("id");
        assert_eq!(id.consumer.as_deref(), Some("jwt:alice"));
        assert_eq!(id.rate_limit_principal(), "jwt:alice");
        assert_eq!(AuthMethod::of_consumer("jwt:alice"), Some(AuthMethod::Jwt));
        assert_eq!(AuthMethod::of_consumer("alice"), None);
        // A leading digit is allowed: a lower-case UUID subject has a consumer.
        for sub in [
            "9lives",
            "0",
            "123e4567-e89b-12d3-a456-426614174000",
            "a-b-1",
        ] {
            let id = r.extract("jwt", sub.into(), &Map::new()).expect("id");
            assert_eq!(
                id.consumer.as_deref(),
                Some(format!("jwt:{sub}").as_str()),
                "{sub}"
            );
        }
        // Everything else of the grammar is unchanged: upper case, other characters, a leading
        // hyphen, empty and too long still have no consumer, and fall back to `method:subject`.
        for sub in [
            "Alice",
            "123E4567-E89B-12D3-A456-426614174000",
            "a@b.example",
            "a_b",
            "-a",
            "",
            "a b",
        ] {
            let id = r.extract("jwt", sub.into(), &Map::new()).expect("id");
            assert_eq!(id.consumer, None, "{sub}");
            assert_eq!(id.rate_limit_principal(), format!("jwt:{sub}"));
        }
        assert!(is_consumer_id(&"a".repeat(63)) && !is_consumer_id(&"a".repeat(64)));
        assert!(is_consumer_id(&"7".repeat(63)) && !is_consumer_id(&"7".repeat(64)));
        // Tenants are still slugs: a leading digit is not one.
        assert!(is_slug("acme-1") && !is_slug("1acme"));
    }

    #[test]
    fn the_printed_form_never_carries_a_scope_a_role_or_a_claim() {
        let keep = rules(json!({"role_claim": ["roles"], "claims": ["dept"]}));
        let id = extract(
            &keep,
            json!({"scope": "secret-scope", "roles": ["secret-role"], "dept": "secret-dept"}),
        )
        .expect("identity");
        let printed = format!("{id:?}");
        for needle in ["secret-scope", "secret-role", "secret-dept"] {
            assert!(!printed.contains(needle), "{printed}");
        }
        assert!(printed.contains("scopes: 1"));
    }
}
