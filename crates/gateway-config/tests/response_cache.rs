//! The `response_cache` policy and `response_cache_store` (E4a): parsing,
//! ranges, defaults and the cross-field rules of the design (section 5.3).

mod common;

use gateway_config::{
    CachePartition, CompileContext, ConfigError, ENTRY_OVERHEAD_BYTES, Policy, codes,
    compile_config, parse_config,
};
use serde_json::{Value, json};

/// The minimal document with a store, one `response_cache` policy and the
/// echo route bound to it.
fn cached() -> Value {
    let mut doc = common::minimal();
    doc["spec"]["response_cache_store"] = json!({});
    doc["spec"]["policies"] = json!([{ "id": "catalog-cache", "kind": "response_cache" }]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache"]);
    doc
}

fn parse(doc: &Value) -> Result<gateway_config::NativeConfig, ConfigError> {
    parse_config(&common::bytes(doc))
}

fn compile(doc: &Value) -> Result<gateway_config::CompiledConfig, ConfigError> {
    compile_config(
        parse(doc).expect("document must parse"),
        &CompileContext::standalone(),
    )
}

fn refused(err: ConfigError) -> Vec<(&'static str, String)> {
    err.problems
        .into_iter()
        .map(|p| (p.code, p.pointer))
        .collect()
}

#[test]
fn defaults_are_resolved_by_compilation() {
    let config = compile(&cached()).unwrap();
    let store = config.cache_store.unwrap();
    assert_eq!(
        (
            store.max_total_bytes,
            store.max_entries,
            store.max_fill_bytes,
            store.fill_timeout_ms
        ),
        (67_108_864, 10_000, 16_777_216, 2_000)
    );
    let cache = config.routes[0].cache.as_ref().unwrap();
    assert_eq!(cache.policy_id, "catalog-cache");
    assert_eq!(
        (
            cache.default_ttl_seconds,
            cache.max_ttl_seconds,
            cache.negative_max_seconds
        ),
        (None, 300, 0)
    );
    assert_eq!(
        (cache.max_body_bytes, cache.max_head_bytes, cache.revision),
        (1_048_576, 16_384, 0)
    );
    assert_eq!(cache.partition, CachePartition::None);
    assert!(!cache.route_binds_cors);
}

#[test]
fn a_small_store_lowers_the_default_fill_budget() {
    let mut doc = cached();
    doc["spec"]["response_cache_store"] = json!({ "max_total_bytes": 8_388_608 });
    doc["spec"]["policies"][0]["max_body_bytes"] = json!(262_144);
    let store = compile(&doc).unwrap().cache_store.unwrap();
    assert_eq!(store.max_fill_bytes, 8_388_608);
}

#[test]
fn a_route_that_binds_cors_says_so() {
    let mut doc = cached();
    doc["spec"]["policies"].as_array_mut().unwrap().push(json!({
        "id": "open", "kind": "cors", "allow_origins": ["*"], "allow_methods": ["GET"]
    }));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache", "open"]);
    assert!(
        compile(&doc).unwrap().routes[0]
            .cache
            .as_ref()
            .unwrap()
            .route_binds_cors
    );
}

#[test]
fn a_route_names_the_headers_that_carry_its_api_keys() {
    let mut doc = cached();
    doc["spec"]["credential_sets"] = json!([{ "id": "partners", "kind": "api_key" }]);
    doc["spec"]["policies"].as_array_mut().unwrap().extend([
        json!({
            "id": "partner-key", "kind": "api_key", "credential_set": "partners",
            "allow_any_authenticated": true
        }),
        json!({
            "id": "other-key", "kind": "api_key", "credential_set": "partners",
            "header": "x-partner-token", "allow_any_authenticated": true
        }),
    ]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache", "partner-key"]);
    let config = compile(&doc).unwrap();
    let cache = config.routes[0].cache.as_ref().unwrap();
    assert_eq!(cache.credential_headers, ["x-api-key"]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache", "other-key"]);
    let config = compile(&doc).unwrap();
    let cache = config.routes[0].cache.as_ref().unwrap();
    assert_eq!(cache.credential_headers, ["x-partner-token"]);
    // A route without a key policy has none.
    doc["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache"]);
    let config = compile(&doc).unwrap();
    assert!(
        config.routes[0]
            .cache
            .as_ref()
            .unwrap()
            .credential_headers
            .is_empty()
    );
}

#[test]
fn the_policy_round_trips_through_the_model() {
    let mut doc = cached();
    doc["spec"]["policies"][0] = json!({
        "id": "catalog-cache", "kind": "response_cache",
        "ttl": { "default_seconds": 60, "max_seconds": 300, "negative_max_seconds": 30 },
        "max_body_bytes": 1048576, "max_head_bytes": 16384, "max_bytes": 33554432,
        "vary": ["accept-language"], "ignore_request_headers": ["x-trace-flags"],
        "bypass_request_headers": [], "bypass_query_params": ["session"],
        "revision": 3, "partition": "none"
    });
    let config = parse(&doc).unwrap();
    let Policy::ResponseCache(policy) = &config.spec.policies[0] else {
        panic!("not a response_cache policy");
    };
    assert_eq!(policy.revision, Some(3));
    let back: Value = serde_json::from_slice(&serde_json::to_vec(&config).unwrap()).unwrap();
    assert_eq!(
        back["spec"]["policies"][0]["vary"],
        json!(["accept-language"])
    );
    assert!(
        back["spec"]["policies"][0]
            .get("bypass_request_headers")
            .is_none()
    );
}

#[test]
fn unknown_keys_and_values_are_refused_at_parse_time() {
    let mut doc = cached();
    doc["spec"]["policies"][0]["extra"] = json!(1);
    assert_eq!(
        refused(parse(&doc).unwrap_err()),
        [(codes::UNKNOWN_FIELD, "/spec/policies/0/extra".into())]
    );
    let mut doc = cached();
    doc["spec"]["response_cache_store"]["nope"] = json!(1);
    assert_eq!(
        refused(parse(&doc).unwrap_err()),
        [(
            codes::UNKNOWN_FIELD,
            "/spec/response_cache_store/nope".into()
        )]
    );
    let mut doc = cached();
    doc["spec"]["policies"][0]["partition"] = json!("everyone");
    assert_eq!(
        refused(parse(&doc).unwrap_err())[0],
        (codes::INVALID_VALUE, "/spec/policies/0/partition".into())
    );
}

#[test]
fn every_range_is_enforced_with_its_own_pointer() {
    let cases = [
        (
            "/spec/response_cache_store/max_total_bytes",
            json!(1_048_575),
        ),
        ("/spec/response_cache_store/max_entries", json!(15)),
        ("/spec/response_cache_store/max_fill_bytes", json!(65_535)),
        ("/spec/response_cache_store/fill_timeout_ms", json!(199)),
        ("/spec/policies/0/ttl/default_seconds", json!(0)),
        ("/spec/policies/0/ttl/max_seconds", json!(86_401)),
        ("/spec/policies/0/ttl/negative_max_seconds", json!(3_601)),
        ("/spec/policies/0/max_body_bytes", json!(0)),
        ("/spec/policies/0/max_head_bytes", json!(1_023)),
        ("/spec/policies/0/max_bytes", json!(1_048_575)),
        ("/spec/policies/0/revision", json!(2_147_483_648u64)),
    ];
    for (pointer, bad) in cases {
        let mut doc = cached();
        if pointer.contains("/ttl/") {
            doc["spec"]["policies"][0]["ttl"] = json!({});
        }
        doc.pointer_mut(pointer.rsplit_once('/').unwrap().0)
            .unwrap()[pointer.rsplit_once('/').unwrap().1] = bad;
        let problems = refused(parse(&doc).unwrap_err());
        assert!(
            problems.contains(&(codes::SCHEMA_VIOLATION, pointer.to_string())),
            "{pointer}: {problems:?}"
        );
    }
}

#[test]
fn header_and_query_lists_are_bounded_lowercase_and_unique() {
    let mut doc = cached();
    doc["spec"]["policies"][0]["vary"] = json!(["Accept-Language", "x-a", "x-a"]);
    let problems = refused(parse(&doc).unwrap_err());
    assert!(problems.contains(&(codes::SCHEMA_VIOLATION, "/spec/policies/0/vary/0".into())));
    assert!(problems.contains(&(codes::SCHEMA_VIOLATION, "/spec/policies/0/vary/2".into())));
    let mut doc = cached();
    doc["spec"]["policies"][0]["vary"] =
        json!((0..9).map(|i| format!("x-v-{i}")).collect::<Vec<_>>());
    assert!(
        refused(parse(&doc).unwrap_err())
            .contains(&(codes::SCHEMA_VIOLATION, "/spec/policies/0/vary".into()))
    );
    let mut doc = cached();
    doc["spec"]["policies"][0]["bypass_query_params"] = json!(["a", "a"]);
    assert!(refused(parse(&doc).unwrap_err()).contains(&(
        codes::SCHEMA_VIOLATION,
        "/spec/policies/0/bypass_query_params/1".into()
    )));
    // The schema's `queryName` refuses these characters; so must the binary,
    // or a name the console rejects would pass `gatewayd check` and never match.
    for bad in ["a=b", "a&b", "a#b", "a\"b", "a<b", "a b", ""] {
        let mut doc = cached();
        doc["spec"]["policies"][0]["bypass_query_params"] = json!([bad]);
        assert!(
            refused(parse(&doc).unwrap_err()).contains(&(
                codes::SCHEMA_VIOLATION,
                "/spec/policies/0/bypass_query_params/0".into()
            )),
            "{bad:?}"
        );
    }
}

/// Every problem of a document the compiler refuses, as `(code, pointer)`.
fn compile_problems(doc: &Value) -> Vec<(&'static str, String)> {
    refused(compile_config(parse(doc).unwrap(), &CompileContext::standalone()).unwrap_err())
}

/// A named document and the exact problems compiling it must give.
type Case<'a> = (&'a str, Value, Vec<(&'static str, &'a str)>);

#[test]
fn cross_field_rules_have_their_codes_and_pointers() {
    let mut cases: Vec<Case> = Vec::new();
    let mut doc = cached();
    doc["spec"]["policies"][0]["ttl"] = json!({ "default_seconds": 400, "max_seconds": 300 });
    cases.push((
        "default above max",
        doc,
        vec![(codes::INVALID_VALUE, "/spec/policies/0/ttl/default_seconds")],
    ));
    let mut doc = cached();
    doc["spec"]["policies"][0]["ttl"] = json!({ "negative_max_seconds": 400, "max_seconds": 300 });
    cases.push((
        "negative above max",
        doc,
        vec![(
            codes::INVALID_VALUE,
            "/spec/policies/0/ttl/negative_max_seconds",
        )],
    ));
    let mut doc = cached();
    doc["spec"]["response_cache_store"] = json!({ "max_total_bytes": 4_194_304 });
    cases.push((
        "object above a quarter",
        doc,
        vec![(codes::INVALID_VALUE, "/spec/policies/0/max_body_bytes")],
    ));
    let mut doc = cached();
    doc["spec"]["response_cache_store"] = json!({ "max_fill_bytes": 1_048_576 });
    cases.push((
        "fill cannot fit",
        doc,
        vec![(codes::INVALID_VALUE, "/spec/policies/0/max_body_bytes")],
    ));
    let mut doc = cached();
    doc["spec"]["response_cache_store"] =
        json!({ "max_total_bytes": 1_048_576, "max_fill_bytes": 2_097_152 });
    doc["spec"]["policies"][0]["max_body_bytes"] = json!(65_536);
    cases.push((
        "fill above total",
        doc,
        vec![(
            codes::INVALID_VALUE,
            "/spec/response_cache_store/max_fill_bytes",
        )],
    ));
    let mut doc = cached();
    doc["spec"]["policies"][0]["max_bytes"] = json!(134_217_728);
    cases.push((
        "share above total",
        doc,
        vec![(codes::INVALID_VALUE, "/spec/policies/0/max_bytes")],
    ));
    let mut doc = cached();
    doc["spec"]["policies"][0]["vary"] = json!(["authorization"]);
    cases.push((
        "vary of a credential",
        doc,
        vec![(codes::INVALID_VALUE, "/spec/policies/0/vary/0")],
    ));
    let mut doc = cached();
    doc["spec"]["policies"][0]["ignore_request_headers"] = json!(["if-none-match"]);
    cases.push((
        "ignored precondition",
        doc,
        vec![(
            codes::INVALID_VALUE,
            "/spec/policies/0/ignore_request_headers/0",
        )],
    ));
    let mut doc = cached();
    doc["spec"]["policies"][0]["vary"] = json!(["x-a"]);
    doc["spec"]["policies"][0]["ignore_request_headers"] = json!(["x-a"]);
    cases.push((
        "one header in two lists",
        doc,
        vec![(
            codes::CONFLICTING_POLICIES,
            "/spec/policies/0/ignore_request_headers/0",
        )],
    ));
    let mut doc = cached();
    doc["spec"]["response_cache_store"] = json!({ "fill_timeout_ms": 6_000 });
    cases.push((
        "three fills in half the deadline",
        doc,
        vec![(
            codes::INVALID_VALUE,
            "/spec/response_cache_store/fill_timeout_ms",
        )],
    ));
    let mut doc = cached();
    doc["spec"]
        .as_object_mut()
        .unwrap()
        .remove("response_cache_store");
    cases.push((
        "no store",
        doc,
        vec![(codes::MISSING_DEPENDENCY, "/spec/routes/0/policy_ids/0")],
    ));
    let mut doc = cached();
    doc["spec"]["policies"]
        .as_array_mut()
        .unwrap()
        .push(json!({ "id": "second", "kind": "response_cache" }));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache", "second"]);
    cases.push((
        "two cache policies",
        doc,
        vec![(codes::CONFLICTING_POLICIES, "/spec/routes/0/policy_ids")],
    ));
    let mut doc = cached();
    doc["spec"]["plugin_root"] = json!("/etc/gateway/plugins");
    doc["spec"]["lua_executor"] =
        json!({ "threads": 1, "queue_capacity": 8, "queue_timeout_ms": 5 });
    doc["spec"]["plugins"] = json!([{ "id": "p", "bundle": "p", "config": {} }]);
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["p"]);
    cases.push((
        "plugins on a cached route",
        doc,
        vec![(codes::CONFLICTING_PLUGINS, "/spec/routes/0/plugin_ids")],
    ));
    for (name, doc, expected) in cases {
        let expected: Vec<(&'static str, String)> = expected
            .into_iter()
            .map(|(code, pointer)| (code, pointer.to_string()))
            .collect();
        assert_eq!(compile_problems(&doc), expected, "{name}");
    }
}

#[test]
fn values_exactly_on_a_limit_compile() {
    // An object of exactly a quarter of the store: body + head + the per-entry
    // overhead = 1 MiB in a 4 MiB store.
    let body_in_a_quarter = 1_048_576 - 16_384 - ENTRY_OVERHEAD_BYTES;
    let mut doc = cached();
    doc["spec"]["response_cache_store"] = json!({ "max_total_bytes": 4_194_304 });
    doc["spec"]["policies"][0]["max_body_bytes"] = json!(body_in_a_quarter);
    compile(&doc).unwrap();
    doc["spec"]["policies"][0]["max_body_bytes"] = json!(body_in_a_quarter + 1);
    assert_eq!(
        compile_problems(&doc),
        [(
            codes::INVALID_VALUE,
            "/spec/policies/0/max_body_bytes".into()
        )]
    );
    // A quarter of the policy's own share.
    let mut doc = cached();
    let share_for_a_quarter = 4 * (1_048_576 + 16_384 + ENTRY_OVERHEAD_BYTES);
    doc["spec"]["policies"][0]["max_bytes"] = json!(share_for_a_quarter);
    doc["spec"]["policies"][0]["max_body_bytes"] = json!(1_048_576);
    doc["spec"]["policies"][0]["max_head_bytes"] = json!(16_384);
    compile(&doc).unwrap();
    doc["spec"]["policies"][0]["max_bytes"] = json!(share_for_a_quarter - 1);
    assert_eq!(
        compile_problems(&doc),
        [(
            codes::INVALID_VALUE,
            "/spec/policies/0/max_body_bytes".into()
        )]
    );
    // Default ttl and negative ttl equal to the maximum.
    let mut doc = cached();
    doc["spec"]["policies"][0]["ttl"] =
        json!({ "default_seconds": 300, "max_seconds": 300, "negative_max_seconds": 300 });
    compile(&doc).unwrap();
    // 2 * body + head equal to max_fill_bytes.
    let mut doc = cached();
    doc["spec"]["response_cache_store"] = json!({ "max_fill_bytes": 65_536 });
    doc["spec"]["policies"][0]["max_body_bytes"] = json!(30_000);
    doc["spec"]["policies"][0]["max_head_bytes"] = json!(5_536);
    compile(&doc).unwrap();
    doc["spec"]["policies"][0]["max_body_bytes"] = json!(30_001);
    assert_eq!(
        compile_problems(&doc),
        [(
            codes::INVALID_VALUE,
            "/spec/policies/0/max_body_bytes".into()
        )]
    );
    // max_fill_bytes and max_bytes equal to max_total_bytes.
    let mut doc = cached();
    doc["spec"]["response_cache_store"] =
        json!({ "max_total_bytes": 1_048_576, "max_fill_bytes": 1_048_576 });
    doc["spec"]["policies"][0]["max_body_bytes"] = json!(65_536);
    doc["spec"]["policies"][0]["max_bytes"] = json!(1_048_576);
    compile(&doc).unwrap();
    // Three fill timeouts equal to half of the total timeout.
    let mut doc = cached();
    doc["spec"]["routes"][0]["total_timeout_ms"] = json!(12_000);
    doc["spec"]["response_cache_store"] = json!({ "fill_timeout_ms": 2_000 });
    compile(&doc).unwrap();
}

#[test]
fn the_cache_decides_these_headers_so_vary_and_ignore_refuse_them() {
    for name in [
        "x-forwarded-for",
        "x-forwarded-host",
        "origin",
        "range",
        "x-zaaf-auth",
        "x-zaaf-auth-user",
        "x-http-method",
        "x-http-method-override",
        "x-method-override",
        "cookie2",
        "if-range",
        "authorization",
        "host",
    ] {
        for field in ["vary", "ignore_request_headers"] {
            let mut doc = cached();
            doc["spec"]["policies"][0][field] = json!([name]);
            assert_eq!(
                compile_problems(&doc),
                [(codes::INVALID_VALUE, format!("/spec/policies/0/{field}/0"))],
                "{field}: {name}"
            );
        }
    }
    // A header the cache does not decide is fine in both lists.
    let mut doc = cached();
    doc["spec"]["policies"][0]["vary"] = json!(["accept-language"]);
    doc["spec"]["policies"][0]["ignore_request_headers"] = json!(["x-trace-flags"]);
    compile(&doc).unwrap();
}

#[test]
fn a_header_in_bypass_and_in_vary_or_ignore_is_a_conflict() {
    let mut doc = cached();
    doc["spec"]["policies"][0]["vary"] = json!(["x-a"]);
    doc["spec"]["policies"][0]["bypass_request_headers"] = json!(["x-a"]);
    assert_eq!(
        compile_problems(&doc),
        [(
            codes::CONFLICTING_POLICIES,
            "/spec/policies/0/bypass_request_headers/0".into()
        )]
    );
    let mut doc = cached();
    doc["spec"]["policies"][0]["ignore_request_headers"] = json!(["x-b"]);
    doc["spec"]["policies"][0]["bypass_request_headers"] = json!(["x-c", "x-b"]);
    assert_eq!(
        compile_problems(&doc),
        [(
            codes::CONFLICTING_POLICIES,
            "/spec/policies/0/bypass_request_headers/1".into()
        )]
    );
    // A decided header in vary and in bypass: both rules report it.
    let mut doc = cached();
    doc["spec"]["policies"][0]["vary"] = json!(["origin"]);
    doc["spec"]["policies"][0]["bypass_request_headers"] = json!(["origin"]);
    assert_eq!(
        compile_problems(&doc),
        [
            (codes::INVALID_VALUE, "/spec/policies/0/vary/0".into()),
            (
                codes::CONFLICTING_POLICIES,
                "/spec/policies/0/bypass_request_headers/0".into()
            )
        ]
    );
}

#[test]
fn bypass_request_headers_may_name_a_header_the_cache_decides() {
    let mut doc = cached();
    doc["spec"]["policies"][0]["bypass_request_headers"] = json!(["authorization", "x-debug"]);
    compile(&doc).unwrap();
}

#[test]
fn a_store_without_a_policy_compiles() {
    let mut doc = common::minimal();
    doc["spec"]["response_cache_store"] = json!({});
    assert!(compile(&doc).unwrap().routes[0].cache.is_none());
}
