//! The authorization decision: whether a validated identity may use the
//! route. It reads the identity and nothing else, allocates nothing, and
//! fails closed: a rule that cannot be evaluated refuses.

use gateway_config::{AuthorizationPolicy, AuthorizationRule};

use crate::identity::Identity;

/// One side of an authorization policy with its lists sorted, so each lookup
/// is a binary search over at most 32 entries.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
struct Rule {
    scopes_all: Option<Vec<String>>,
    scopes_any: Option<Vec<String>>,
    roles_any: Option<Vec<String>>,
    tenants_any: Option<Vec<String>>,
    consumers_any: Option<Vec<String>>,
    claims: Option<Vec<(String, Vec<String>)>>,
}

fn sorted(values: &Option<Vec<String>>) -> Option<Vec<String>> {
    values.as_ref().map(|v| {
        let mut v = v.clone();
        v.sort_unstable();
        v
    })
}

impl Rule {
    fn from_config(rule: &AuthorizationRule) -> Self {
        Self {
            scopes_all: sorted(&rule.scopes_all),
            scopes_any: sorted(&rule.scopes_any),
            roles_any: sorted(&rule.roles_any),
            tenants_any: sorted(&rule.tenants_any),
            consumers_any: sorted(&rule.consumers_any),
            claims: rule.claims.as_ref().map(|claims| {
                claims
                    .iter()
                    .map(|c| {
                        let mut one_of = c.one_of.clone();
                        one_of.sort_unstable();
                        (c.name.clone(), one_of)
                    })
                    .collect()
            }),
        }
    }

    /// `require`: every condition the rule sets holds.
    fn all_hold(&self, identity: &Identity) -> bool {
        self.scopes_all
            .as_ref()
            .is_none_or(|want| want.iter().all(|s| has(&identity.scopes, s)))
            && self
                .scopes_any
                .as_ref()
                .is_none_or(|any| any.iter().any(|s| has(&identity.scopes, s)))
            && self
                .roles_any
                .as_ref()
                .is_none_or(|any| any.iter().any(|r| has(&identity.roles, r)))
            && self
                .tenants_any
                .as_ref()
                .is_none_or(|any| contains(any, &identity.tenant))
            && self
                .consumers_any
                .as_ref()
                .is_none_or(|any| consumer_in(any, identity))
            && self
                .claims
                .as_ref()
                .is_none_or(|claims| claims.iter().all(|c| claim_in(c, identity)))
    }

    /// `deny`: at least one condition the rule sets holds. Each condition is
    /// the same test as under `require`, so `scopes_all` here holds only when
    /// the identity has every listed scope: it denies the caller that holds
    /// all of them together, not the caller that holds one.
    fn any_holds(&self, identity: &Identity) -> bool {
        self.scopes_all
            .as_ref()
            .is_some_and(|want| want.iter().all(|s| has(&identity.scopes, s)))
            || self
                .scopes_any
                .as_ref()
                .is_some_and(|any| any.iter().any(|s| has(&identity.scopes, s)))
            || self
                .roles_any
                .as_ref()
                .is_some_and(|any| any.iter().any(|r| has(&identity.roles, r)))
            || self
                .tenants_any
                .as_ref()
                .is_some_and(|any| contains(any, &identity.tenant))
            || self
                .consumers_any
                .as_ref()
                .is_some_and(|any| consumer_in(any, identity))
            || self
                .claims
                .as_ref()
                .is_some_and(|claims| claims.iter().any(|c| claim_in(c, identity)))
    }
}

/// `values` is sorted (identity sets are sorted when built).
fn has(values: &[String], wanted: &str) -> bool {
    values.binary_search_by(|v| v.as_str().cmp(wanted)).is_ok()
}

fn contains(sorted: &[String], wanted: &str) -> bool {
    sorted.binary_search_by(|v| v.as_str().cmp(wanted)).is_ok()
}

/// An identity without a consumer (its `sub` is not a consumer id) matches no
/// consumer rule: neither a `require` nor a `deny` can name it.
fn consumer_in(sorted: &[String], identity: &Identity) -> bool {
    identity
        .consumer
        .as_deref()
        .is_some_and(|consumer| contains(sorted, consumer))
}

fn claim_in((name, one_of): &(String, Vec<String>), identity: &Identity) -> bool {
    identity
        .claims
        .iter()
        .any(|(n, v)| n == name && contains(one_of, v))
}

/// The compiled form of an `authorization` policy.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Authorization {
    require: Option<Rule>,
    deny: Option<Rule>,
}

impl Authorization {
    pub fn from_config(policy: &AuthorizationPolicy) -> Self {
        Self {
            require: policy.require.as_ref().map(Rule::from_config),
            deny: policy.deny.as_ref().map(Rule::from_config),
        }
    }

    /// Allowed when no `deny` condition holds and every `require` condition
    /// does. `deny` is checked first, so it wins.
    pub fn allows(&self, identity: &Identity) -> bool {
        if self.deny.as_ref().is_some_and(|d| d.any_holds(identity)) {
            return false;
        }
        self.require.as_ref().is_none_or(|r| r.all_hold(identity))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::identity::{AuthMethod, IdentityRules};
    use gateway_config::JwtIdentity;
    use serde_json::{Map, Value, json};

    fn identity(sub: &str, claims: Value) -> Identity {
        let rules: JwtIdentity = serde_json::from_value(json!({
            "role_claim": ["roles"], "tenant_claim": "tid", "claims": ["dept", "tier"]
        }))
        .unwrap();
        let claims: Map<String, Value> = claims.as_object().cloned().unwrap();
        IdentityRules::from_config(&rules)
            .extract("jwt", sub.to_string(), &claims)
            .expect("identity")
    }

    fn policy(value: Value) -> Authorization {
        let mut doc = value;
        doc["id"] = json!("authz");
        Authorization::from_config(&serde_json::from_value(doc).expect("policy"))
    }

    fn alice() -> Identity {
        identity(
            "alice",
            json!({
                "scope": "orders:read orders:write", "roles": ["ops", "viewer"],
                "tid": "acme", "dept": "billing", "tier": "gold"
            }),
        )
    }

    #[test]
    fn require_is_an_and_of_the_conditions_it_sets() {
        let all = policy(json!({"require": {
            "scopes_all": ["orders:read", "orders:write"], "roles_any": ["ops"], "tenants_any": ["acme"]
        }}));
        assert!(all.allows(&alice()));
        let missing_scope = policy(json!({"require": {
            "scopes_all": ["orders:read", "orders:delete"], "roles_any": ["ops"]
        }}));
        assert!(!missing_scope.allows(&alice()));
        let wrong_tenant = policy(json!({"require": {
            "scopes_all": ["orders:read"], "tenants_any": ["globex"]
        }}));
        assert!(!wrong_tenant.allows(&alice()));
    }

    #[test]
    fn a_list_field_is_an_or_within_itself() {
        let any = policy(json!({"require": {"scopes_any": ["nope", "orders:read"]}}));
        assert!(any.allows(&alice()));
        let none = policy(json!({"require": {"scopes_any": ["nope", "other"]}}));
        assert!(!none.allows(&alice()));
        let roles = policy(json!({"require": {"roles_any": ["admin", "viewer"]}}));
        assert!(roles.allows(&alice()));
    }

    #[test]
    fn deny_is_an_or_and_wins_over_require() {
        let both = policy(json!({
            "require": {"scopes_any": ["orders:read"]},
            "deny": {"roles_any": ["viewer"], "tenants_any": ["globex"]}
        }));
        // Alice satisfies `require` and holds a denied role.
        assert!(!both.allows(&alice()));
        let other = identity("bob", json!({"scope": "orders:read", "tid": "acme"}));
        assert!(both.allows(&other));
    }

    #[test]
    fn deny_scopes_all_matches_only_when_every_listed_scope_is_present() {
        let deny = policy(json!({"deny": {"scopes_all": ["orders:read", "orders:delete"]}}));
        // Alice holds one of the two: not denied.
        assert!(deny.allows(&alice()));
        let both = identity("bob", json!({"scope": "orders:read orders:delete"}));
        assert!(!deny.allows(&both));
        // `scopes_any` under deny is the one-of form.
        let any = policy(json!({"deny": {"scopes_any": ["orders:read", "orders:delete"]}}));
        assert!(!any.allows(&alice()));
    }

    #[test]
    fn a_lower_case_uuid_subject_has_a_consumer_a_deny_can_name() {
        let uuid = "123e4567-e89b-12d3-a456-426614174000";
        let id = identity(uuid, json!({}));
        assert_eq!(id.consumer.as_deref(), Some(format!("jwt:{uuid}").as_str()));
        let deny = policy(json!({"deny": {"consumers_any": [format!("jwt:{uuid}")]}}));
        assert!(!deny.allows(&id));
        assert!(deny.allows(&alice()));
        // An upper-case spelling of the same UUID is not a consumer: no rule can name it.
        let upper = identity(&uuid.to_uppercase(), json!({}));
        assert_eq!(upper.consumer, None);
        assert!(deny.allows(&upper));
    }

    #[test]
    fn a_deny_only_policy_allows_everyone_it_does_not_name() {
        let deny = policy(json!({"deny": {"consumers_any": ["jwt:mallory"]}}));
        assert!(deny.allows(&alice()));
        assert!(!deny.allows(&identity("mallory", json!({}))));
    }

    #[test]
    fn claims_match_by_name_and_value() {
        let require = policy(json!({"require": {"claims": [
            {"name": "dept", "one_of": ["billing", "ops"]}, {"name": "tier", "one_of": ["gold"]}
        ]}}));
        assert!(require.allows(&alice()));
        let wrong_value = policy(json!({"require": {"claims": [
            {"name": "dept", "one_of": ["billing"]}, {"name": "tier", "one_of": ["silver"]}
        ]}}));
        assert!(!wrong_value.allows(&alice()));
        // In `deny` the entries are an OR.
        let deny = policy(json!({"deny": {"claims": [
            {"name": "dept", "one_of": ["hr"]}, {"name": "tier", "one_of": ["gold"]}
        ]}}));
        assert!(!deny.allows(&alice()));
        // A claim the token did not carry matches nothing.
        let absent = identity("carol", json!({}));
        assert!(!require.allows(&absent));
    }

    #[test]
    fn a_subject_without_a_consumer_matches_no_consumer_rule() {
        let odd = identity("Not A Slug", json!({}));
        assert_eq!(odd.consumer, None);
        let require = policy(json!({"require": {"consumers_any": ["jwt:alice"]}}));
        assert!(!require.allows(&odd));
        // A deny that names consumers cannot catch it either: the rule has
        // no consumer to compare, so it does not apply.
        let deny = policy(json!({"deny": {"consumers_any": ["jwt:alice"]}}));
        assert!(deny.allows(&odd));
    }

    #[test]
    fn the_consumer_is_qualified_by_the_method() {
        let require = policy(json!({"require": {"consumers_any": ["api_key:alice"]}}));
        // The same slug authenticated with a JWT is a different consumer.
        assert!(!require.allows(&alice()));
        let jwt = policy(json!({"require": {"consumers_any": ["jwt:alice"]}}));
        assert!(jwt.allows(&alice()));
        assert_eq!(alice().method, AuthMethod::Jwt);
    }

    #[test]
    fn an_identity_without_scopes_roles_or_claims_is_refused_by_require() {
        let bare = identity("dave", json!({}));
        for rule in [
            json!({"scopes_any": ["orders:read"]}),
            json!({"scopes_all": ["orders:read"]}),
            json!({"roles_any": ["ops"]}),
            json!({"tenants_any": ["acme"]}),
            json!({"claims": [{"name": "dept", "one_of": ["billing"]}]}),
        ] {
            assert!(
                !policy(json!({"require": rule.clone()})).allows(&bare),
                "{rule}"
            );
        }
    }

    #[test]
    fn the_tenant_default_is_a_tenant_like_any_other() {
        let tenants = policy(json!({"require": {"tenants_any": ["default"]}}));
        assert!(tenants.allows(&identity("erin", json!({}))));
        assert!(!tenants.allows(&alice()));
    }
}
