//! The authorization decision: whether a validated identity may use the
//! route. It reads the identity and nothing else and fails closed: a
//! `require` side that sets no condition, or only conditions that nothing can
//! satisfy (an empty list), refuses everyone, and a `deny` side like that
//! matches nobody.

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

    /// One answer per field the rule sets: whether the identity satisfies
    /// that field. Every field has the same test on both sides, except
    /// `claims`: under `require` every entry has to match, under `deny` one
    /// entry is enough. An empty list, an empty `claims` list and an entry
    /// with an empty `one_of` are never satisfied, so a rule built without
    /// validation still fails closed (`require` refuses, `deny` matches
    /// nobody).
    ///
    /// `self` is taken apart without `..`: a field added to `Rule` cannot be
    /// left out of the evaluation without the compiler saying so.
    fn checks(&self, identity: &Identity, side: Side) -> impl Iterator<Item = bool> + use<> {
        let Rule {
            scopes_all,
            scopes_any,
            roles_any,
            tenants_any,
            consumers_any,
            claims,
        } = self;
        [
            scopes_all
                .as_ref()
                .map(|want| !want.is_empty() && want.iter().all(|s| has(&identity.scopes, s))),
            scopes_any
                .as_ref()
                .map(|any| any.iter().any(|s| has(&identity.scopes, s))),
            roles_any
                .as_ref()
                .map(|any| any.iter().any(|r| has(&identity.roles, r))),
            tenants_any
                .as_ref()
                .map(|any| contains(any, &identity.tenant)),
            consumers_any.as_ref().map(|any| consumer_in(any, identity)),
            claims.as_ref().map(|claims| match side {
                Side::Require => !claims.is_empty() && claims.iter().all(|c| claim_in(c, identity)),
                Side::Deny => claims.iter().any(|c| claim_in(c, identity)),
            }),
        ]
        .into_iter()
        .flatten()
    }

    /// `require`: the rule sets at least one condition and every condition it
    /// sets holds.
    fn all_hold(&self, identity: &Identity) -> bool {
        let mut any = false;
        for holds in self.checks(identity, Side::Require) {
            if !holds {
                return false;
            }
            any = true;
        }
        any
    }

    /// `deny`: at least one condition the rule sets holds. Each condition is
    /// the same test as under `require`, so `scopes_all` here holds only when
    /// the identity has every listed scope: it denies the caller that holds
    /// all of them together, not the caller that holds one.
    fn any_holds(&self, identity: &Identity) -> bool {
        self.checks(identity, Side::Deny).any(|holds| holds)
    }
}

/// Which side of the policy a rule is on.
#[derive(Clone, Copy)]
enum Side {
    Require,
    Deny,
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

    fn rule_of(value: Value) -> AuthorizationRule {
        serde_json::from_value(value).expect("rule")
    }

    fn with_sides(require: Option<Value>, deny: Option<Value>) -> Authorization {
        Authorization {
            require: require.map(|v| Rule::from_config(&rule_of(v))),
            deny: deny.map(|v| Rule::from_config(&rule_of(v))),
        }
    }

    #[test]
    fn a_rule_that_sets_nothing_refuses_under_require_and_matches_nobody_under_deny() {
        let nothing = Rule::default();
        assert!(!nothing.all_hold(&alice()));
        assert!(!nothing.any_holds(&alice()));
        let require = Authorization {
            require: Some(Rule::default()),
            deny: None,
        };
        assert!(!require.allows(&alice()));
        let deny = Authorization {
            require: None,
            deny: Some(Rule::default()),
        };
        assert!(deny.allows(&alice()));
        assert!(deny.allows(&identity("bob", json!({}))));
    }

    #[test]
    fn an_empty_list_is_never_satisfied_on_either_side() {
        // `deny.scopes_all: []` used to hold for everyone and so refused every caller.
        for field in [
            "scopes_all",
            "scopes_any",
            "roles_any",
            "tenants_any",
            "consumers_any",
            "claims",
        ] {
            let rule = json!({ field: [] });
            assert!(
                !with_sides(Some(rule.clone()), None).allows(&alice()),
                "require.{field}: []"
            );
            assert!(
                with_sides(None, Some(rule)).allows(&alice()),
                "deny.{field}: []"
            );
        }
        // A claims entry without a value to match is not satisfied either.
        let empty_one_of = json!({"claims": [{"name": "dept", "one_of": []}]});
        assert!(!with_sides(Some(empty_one_of.clone()), None).allows(&alice()));
        assert!(with_sides(None, Some(empty_one_of)).allows(&alice()));
    }

    #[test]
    fn an_empty_list_next_to_a_satisfied_field_still_refuses_under_require() {
        let rule = json!({"scopes_any": ["orders:read"], "roles_any": []});
        assert!(!with_sides(Some(rule), None).allows(&alice()));
    }

    /// Every field the schema allows in a rule, each with an identity that
    /// satisfies it and one that does not.
    fn field_table() -> Vec<(&'static str, Value, Identity, Identity)> {
        let other = identity(
            "zed",
            json!({"scope": "x", "roles": ["x"], "tid": "other", "dept": "hr"}),
        );
        vec![
            (
                "scopes_all",
                json!(["orders:read", "orders:write"]),
                alice(),
                other.clone(),
            ),
            ("scopes_any", json!(["orders:read"]), alice(), other.clone()),
            ("roles_any", json!(["ops"]), alice(), other.clone()),
            ("tenants_any", json!(["acme"]), alice(), other.clone()),
            (
                "consumers_any",
                json!(["jwt:alice"]),
                alice(),
                other.clone(),
            ),
            (
                "claims",
                json!([{"name": "dept", "one_of": ["billing"]}]),
                alice(),
                other,
            ),
        ]
    }

    #[test]
    fn both_sides_honour_every_field() {
        for (field, value, matching, other) in field_table() {
            let rule = json!({ field: value });
            let require = with_sides(Some(rule.clone()), None);
            assert!(require.allows(&matching), "require.{field} allows a match");
            assert!(!require.allows(&other), "require.{field} refuses a miss");
            let deny = with_sides(None, Some(rule));
            assert!(!deny.allows(&matching), "deny.{field} refuses a match");
            assert!(deny.allows(&other), "deny.{field} allows a miss");
        }
    }

    #[test]
    fn the_field_table_names_every_field_of_the_schema() {
        let schema: Value = serde_json::from_str(include_str!(
            "../../../contracts/config/native-v1alpha1.schema.json"
        ))
        .unwrap();
        let branch = schema["$defs"]["policy"]["oneOf"]
            .as_array()
            .unwrap()
            .iter()
            .find(|b| b["properties"]["kind"]["const"] == "authorization")
            .expect("authorization branch");
        for side in ["require", "deny"] {
            let mut in_schema: Vec<&str> = branch["properties"][side]["properties"]
                .as_object()
                .unwrap()
                .keys()
                .map(String::as_str)
                .collect();
            in_schema.sort_unstable();
            let mut in_table: Vec<&str> = field_table().iter().map(|(f, ..)| *f).collect();
            in_table.sort_unstable();
            assert_eq!(in_table, in_schema, "{side}");
        }
    }
}
