//! The JSON access-log line and `telemetry.log_level` filtering.

use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{Map, Value, json};

use crate::observation::Observation;
use crate::redaction::log_path;

/// `telemetry.log_level`, most to least severe.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum LogLevel {
    Error,
    Warn,
    Info,
    Debug,
}

/// Whether a request is logged at `level`:
/// `error` logs gateway-generated 5xx only; `warn` also logs every response
/// outside 2xx/3xx and requests without a response; `info` and `debug` log
/// every request.
pub fn should_log(level: LogLevel, obs: &Observation<'_>) -> bool {
    let gateway_5xx = obs.error.is_some() && obs.status.is_some_and(|s| s >= 500);
    match level {
        LogLevel::Error => gateway_5xx,
        LogLevel::Warn => gateway_5xx || !obs.status.is_some_and(|s| (200..400).contains(&s)),
        LogLevel::Info | LogLevel::Debug => true,
    }
}

/// The access-log line for `obs`, or `None` when `level` filters it out.
/// Schema version 1. Never contains the query, headers or body.
pub fn access_line(level: LogLevel, obs: &Observation<'_>) -> Option<Value> {
    if !should_log(level, obs) {
        return None;
    }
    let (path, path_truncated) = log_path(obs.path);
    let ms = |d: std::time::Duration| d.as_secs_f64() * 1000.0;
    let mut line = json!({
        "schema": 1,
        "ts_ms": SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis()).unwrap_or(0),
        "request_id": obs.request_id,
        "generation": obs.generation,
        "listener_id": obs.listener_id,
        "protocol": obs.protocol,
        "tls": obs.tls,
        "client_ip": obs.client_ip.map(|ip| ip.to_string()),
        "peer_ip": obs.peer_ip.map(|ip| ip.to_string()),
        "method": obs.method,
        "path": path,
        "route_id": obs.route_id,
        "backend_id": obs.backend_id,
        "upstream": obs.upstream.map(|a| a.to_string()),
        "status": obs.status,
        "upstream_status": obs.upstream_status,
        "error": obs.error,
        "duration_ms": ms(obs.duration),
        "upstream_ms": obs.upstream_time.map(ms),
        "stage_ms": { "pre_upstream": obs.pre_upstream.map(ms) },
        "bytes_in": obs.bytes_in,
        "bytes_out": obs.bytes_out,
        "jwt_policy": obs.jwt_policy,
        "policy": obs.policy.map(|p| p.as_str()),
        "plugin": obs.plugin.map(|p| p.as_str()),
        "deadline_exceeded": obs.deadline_exceeded,
    });
    let map: &mut Map<String, Value> = line.as_object_mut().expect("object literal");
    if path_truncated {
        map.insert("path_truncated".into(), Value::Bool(true));
    }
    if obs.retried {
        map.insert("retried".into(), Value::Bool(true));
    }
    if let Some(reason) = obs.client_ip_fallback {
        map.insert("client_ip_fallback".into(), Value::from(reason));
    }
    // Why a JWT was refused with 401: `missing`, `invalid` (it failed validation) or `identity` (it is
    // genuine, its identity claims cannot be read safely). Only for that outcome.
    // The credential reasons (`unavailable`, `stale_set`) are written the same way.
    if let Some(
        crate::observation::PolicyOutcome::AuthRejected { reason }
        | crate::observation::PolicyOutcome::CredentialsUnavailable { reason },
    ) = obs.policy
    {
        map.insert("auth_reason".into(), Value::from(reason));
    }
    if let Some(policy) = obs.auth_policy {
        map.insert("auth_policy".into(), Value::from(policy));
    }
    if let Some(credential) = obs.credential_id {
        map.insert("credential_id".into(), Value::from(credential));
    }
    // Who was authenticated, for every request a `jwt` policy accepted, with or without an `identity`
    // block, also when a later policy refused it.
    if let Some(method) = obs.auth_method {
        map.insert("auth_method".into(), Value::from(method));
    }
    if let Some(consumer) = obs.consumer_id {
        map.insert("consumer_id".into(), Value::from(consumer));
    }
    if obs.identity_headers_dropped > 0 {
        map.insert(
            "identity_headers_dropped".into(),
            Value::from(obs.identity_headers_dropped),
        );
    }
    if let Some(cors) = obs.cors {
        map.insert("cors".into(), Value::from(cors.as_str()));
    }
    if let Some(cache) = obs.cache {
        map.insert("cache".into(), Value::from(cache.result));
        if let Some(reason) = cache.reason {
            map.insert("cache_reason".into(), Value::from(reason));
        }
        if let Some(age) = cache.age_seconds {
            map.insert("cache_age_seconds".into(), Value::from(age));
        }
        if let Some(wait) = cache.wait {
            map.insert("cache_wait_ms".into(), Value::from(ms(wait)));
        }
    }
    if let Some(id) = obs.plugin_id {
        map.insert("plugin_id".into(), Value::from(id));
    }
    if let Some(error) = obs.plugin_error {
        map.insert("plugin_error".into(), Value::from(error.as_str()));
    }
    if let Some(stage) = obs.plugin_stage
        && let Some(stages) = map.get_mut("stage_ms").and_then(Value::as_object_mut)
    {
        stages.insert("plugin".into(), Value::from(ms(stage)));
    }
    if let Some(rewrite) = obs.rewrite {
        for (key, value) in [
            ("original_path", rewrite.original_path),
            ("effective_path", rewrite.effective_path),
        ] {
            let (logged, cut) = log_path(value);
            map.insert(key.into(), Value::from(logged));
            if cut {
                map.insert(format!("{key}_truncated"), Value::Bool(true));
            }
        }
        if let Some(host) = rewrite.effective_host {
            map.insert("effective_host".into(), Value::from(host));
        }
    }
    if level == LogLevel::Debug {
        map.insert("stream".into(), Value::Bool(obs.stream));
    }
    Some(line)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::observation::{
        CacheObservation, PluginError, PluginOutcome, PythonCall, RewriteObservation,
    };

    fn obs(status: Option<u16>, error: Option<&'static str>) -> Observation<'static> {
        Observation {
            status,
            error,
            path: "/api/x",
            ..Observation::default()
        }
    }

    #[test]
    fn error_level_keeps_only_gateway_5xx() {
        assert!(should_log(
            LogLevel::Error,
            &obs(Some(502), Some("upstream_unavailable"))
        ));
        assert!(!should_log(LogLevel::Error, &obs(Some(500), None)));
        assert!(!should_log(
            LogLevel::Error,
            &obs(Some(404), Some("no_route"))
        ));
        assert!(!should_log(
            LogLevel::Error,
            &obs(None, Some("client_closed"))
        ));
    }

    #[test]
    fn warn_level_adds_every_non_success() {
        assert!(should_log(
            LogLevel::Warn,
            &obs(Some(404), Some("no_route"))
        ));
        assert!(should_log(LogLevel::Warn, &obs(Some(500), None)));
        assert!(should_log(
            LogLevel::Warn,
            &obs(None, Some("client_closed"))
        ));
        assert!(!should_log(LogLevel::Warn, &obs(Some(200), None)));
        assert!(!should_log(LogLevel::Warn, &obs(Some(304), None)));
    }

    #[test]
    fn info_logs_everything() {
        assert!(should_log(LogLevel::Info, &obs(Some(200), None)));
    }

    #[test]
    fn lines_have_schema_1_and_no_debug_fields_at_info() {
        let line = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
        assert_eq!(line["schema"], 1);
        assert_eq!(line["path"], "/api/x");
        assert!(line.get("stream").is_none());
        assert!(line.get("path_truncated").is_none());
    }

    #[test]
    fn retried_is_present_only_when_the_request_was_retried() {
        let plain = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
        assert!(plain.get("retried").is_none());
        let retried = Observation {
            retried: true,
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &retried).unwrap();
        assert_eq!(line["retried"], true);
        assert_eq!(line["schema"], 1);
    }

    #[test]
    fn cache_fields_are_written_only_when_the_route_has_a_cache() {
        let plain = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
        for field in [
            "cache",
            "cache_reason",
            "cache_age_seconds",
            "cache_wait_ms",
        ] {
            assert!(plain.get(field).is_none(), "{field}");
        }
        let hit = Observation {
            cache: Some(CacheObservation {
                result: "hit",
                reason: None,
                age_seconds: Some(7),
                wait: Some(std::time::Duration::from_millis(12)),
            }),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &hit).unwrap();
        assert_eq!(line["cache"], "hit");
        assert_eq!(line["cache_age_seconds"], 7);
        assert_eq!(line["cache_wait_ms"], 12.0);
        assert!(line.get("cache_reason").is_none());
        let bypass = Observation {
            cache: Some(CacheObservation {
                result: "bypass",
                reason: Some("authorization"),
                age_seconds: None,
                wait: None,
            }),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &bypass).unwrap();
        assert_eq!(line["cache"], "bypass");
        assert_eq!(line["cache_reason"], "authorization");
    }

    #[test]
    fn client_ip_fields_and_cors_are_written_only_when_due() {
        let plain = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
        assert_eq!(plain["peer_ip"], Value::Null);
        assert!(plain.get("client_ip_fallback").is_none());
        assert!(plain.get("cors").is_none());
        let resolved = Observation {
            client_ip: Some("203.0.113.7".parse().unwrap()),
            peer_ip: Some("10.0.0.5".parse().unwrap()),
            client_ip_fallback: Some("too_many_hops"),
            cors: Some(crate::observation::CorsOutcome::PreflightDenied),
            policy: Some(crate::observation::PolicyOutcome::IpDenied),
            ..obs(Some(403), Some("ip_denied"))
        };
        let line = access_line(LogLevel::Info, &resolved).unwrap();
        assert_eq!(line["schema"], 1);
        assert_eq!(line["client_ip"], "203.0.113.7");
        assert_eq!(line["peer_ip"], "10.0.0.5");
        assert_eq!(line["client_ip_fallback"], "too_many_hops");
        assert_eq!(line["cors"], "preflight_denied");
        assert_eq!(line["policy"], "ip_denied");
    }

    #[test]
    fn who_was_authenticated_is_written_only_when_there_is_someone() {
        let known = Observation {
            auth_method: Some("jwt"),
            consumer_id: Some("jwt:alice"),
            policy: Some(crate::observation::PolicyOutcome::Forbidden),
            ..obs(Some(403), Some("forbidden"))
        };
        let line = access_line(LogLevel::Info, &known).unwrap();
        assert_eq!(line["auth_method"], "jwt");
        assert_eq!(line["consumer_id"], "jwt:alice");
        assert_eq!(line["policy"], "forbidden");
        // A subject that is not a consumer id has a method and no consumer.
        let odd = Observation {
            auth_method: Some("jwt"),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &odd).unwrap();
        assert_eq!(line["auth_method"], "jwt");
        assert!(line.get("consumer_id").is_none());
        let nobody = access_line(LogLevel::Info, &obs(Some(401), Some("unauthorized"))).unwrap();
        assert!(nobody.get("auth_method").is_none() && nobody.get("consumer_id").is_none());
    }

    #[test]
    fn a_refused_token_says_why_and_no_other_line_has_the_field() {
        use crate::observation::PolicyOutcome;
        for reason in ["missing", "invalid", "identity"] {
            let refused = Observation {
                policy: Some(PolicyOutcome::AuthRejected { reason }),
                ..obs(Some(401), Some("unauthorized"))
            };
            let line = access_line(LogLevel::Info, &refused).unwrap();
            assert_eq!(line["policy"], "auth_rejected");
            assert_eq!(line["auth_reason"], reason);
        }
        for policy in [
            None,
            Some(PolicyOutcome::Allowed),
            Some(PolicyOutcome::RateLimited),
        ] {
            let line = access_line(
                LogLevel::Info,
                &Observation {
                    policy,
                    ..obs(Some(200), None)
                },
            )
            .unwrap();
            assert!(line.get("auth_reason").is_none());
        }
    }

    #[test]
    fn credential_fields_and_reasons_are_written() {
        let unavailable = Observation {
            auth_policy: Some("partners-key"),
            policy: Some(crate::observation::PolicyOutcome::CredentialsUnavailable {
                reason: "stale_set",
            }),
            ..obs(Some(503), Some("credentials_stale"))
        };
        let line = access_line(LogLevel::Info, &unavailable).unwrap();
        assert_eq!(line["auth_reason"], "stale_set");
        assert_eq!(line["auth_policy"], "partners-key");
        assert_eq!(line["policy"], "unavailable");
        let verified = Observation {
            auth_policy: Some("partners-key"),
            auth_method: Some("api_key"),
            consumer_id: Some("api_key:acme"),
            credential_id: Some("AAAAAAAAAAAAAAAA"),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &verified).unwrap();
        assert_eq!(line["credential_id"], "AAAAAAAAAAAAAAAA");
        assert_eq!(line["consumer_id"], "api_key:acme");
        assert!(line.get("auth_reason").is_none());
    }

    #[test]
    fn identity_fields_are_written_only_for_an_authenticated_request() {
        let plain = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
        for key in ["auth_method", "consumer_id", "identity_headers_dropped"] {
            assert!(plain.get(key).is_none(), "{key}");
        }
        let refused = Observation {
            jwt_policy: Some("jwt"),
            auth_method: Some("jwt"),
            consumer_id: Some("jwt:alice"),
            identity_headers_dropped: 1,
            policy: Some(crate::observation::PolicyOutcome::Forbidden),
            ..obs(Some(403), Some("forbidden"))
        };
        let line = access_line(LogLevel::Info, &refused).unwrap();
        assert_eq!(line["auth_method"], "jwt");
        assert_eq!(line["consumer_id"], "jwt:alice");
        assert_eq!(line["identity_headers_dropped"], 1);
        assert_eq!(line["policy"], "forbidden");
        assert_eq!(line["error"], "forbidden");
    }

    #[test]
    fn rewrite_fields_are_written_only_when_the_route_rewrites() {
        let plain = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
        for key in ["original_path", "effective_path", "effective_host"] {
            assert!(plain.get(key).is_none(), "{key}");
        }
        let rewritten = Observation {
            path: "/v1/orders/7",
            rewrite: Some(RewriteObservation {
                original_path: "/v1/orders/7",
                effective_path: "/orders/7",
                effective_host: None,
            }),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &rewritten).unwrap();
        assert_eq!(line["path"], "/v1/orders/7");
        assert_eq!(line["original_path"], "/v1/orders/7");
        assert_eq!(line["effective_path"], "/orders/7");
        assert!(line.get("effective_host").is_none());
        assert!(line.get("original_path_truncated").is_none());
        assert!(line.get("effective_path_truncated").is_none());

        let hosted = Observation {
            rewrite: Some(RewriteObservation {
                original_path: "/a",
                effective_path: "/a",
                effective_host: Some("orders.internal"),
            }),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &hosted).unwrap();
        assert_eq!(line["effective_host"], "orders.internal");
        assert_eq!(line["effective_path"], "/a");
    }

    #[test]
    fn rewritten_paths_are_cut_and_marked_on_their_own() {
        let long = format!("/api/{}", "x".repeat(600));
        let long: &'static str = Box::leak(long.into_boxed_str());
        let o = Observation {
            path: long,
            rewrite: Some(RewriteObservation {
                original_path: long,
                effective_path: "/short",
                effective_host: None,
            }),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &o).unwrap();
        assert_eq!(line["path_truncated"], true);
        assert_eq!(line["original_path_truncated"], true);
        assert_eq!(line["original_path"].as_str().unwrap().len(), 512);
        assert!(line.get("effective_path_truncated").is_none());
        assert_eq!(line["effective_path"], "/short");

        let o = Observation {
            rewrite: Some(RewriteObservation {
                original_path: "/short",
                effective_path: long,
                effective_host: None,
            }),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &o).unwrap();
        assert!(line.get("original_path_truncated").is_none());
        assert_eq!(line["effective_path_truncated"], true);
        assert_eq!(line["effective_path"].as_str().unwrap().len(), 512);
    }

    #[test]
    fn a_query_never_reaches_any_logged_path() {
        let o = Observation {
            path: "/a?x=secret",
            rewrite: Some(RewriteObservation {
                original_path: "/v1/orders/7?token=abc",
                effective_path: "/orders/7?token=abc",
                effective_host: None,
            }),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &o).unwrap();
        assert_eq!(line["path"], "/a");
        assert_eq!(line["original_path"], "/v1/orders/7");
        assert_eq!(line["effective_path"], "/orders/7");
        let text = line.to_string();
        for leak in ["secret", "token", "abc", "?"] {
            assert!(!text.contains(leak), "{leak} in {text}");
        }
    }

    #[test]
    fn rewritten_paths_are_escaped_and_cut_on_a_char_boundary() {
        let nasty = "/a\"b\\c%0a\u{1}\u{e9}";
        let o = Observation {
            rewrite: Some(RewriteObservation {
                original_path: "/a",
                effective_path: nasty,
                effective_host: None,
            }),
            ..obs(Some(200), None)
        };
        let text = access_line(LogLevel::Info, &o).unwrap().to_string();
        assert!(!text.contains('\n') && !text.contains('\u{1}'));
        let back: Value = serde_json::from_str(&text).unwrap();
        assert_eq!(back["effective_path"], nasty);

        let long: &'static str = Box::leak(format!("/{}\u{e9}", "x".repeat(510)).into_boxed_str());
        assert_eq!(long.len(), 513);
        let o = Observation {
            rewrite: Some(RewriteObservation {
                original_path: "/a",
                effective_path: long,
                effective_host: None,
            }),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &o).unwrap();
        assert_eq!(line["effective_path_truncated"], true);
        assert_eq!(line["effective_path"].as_str().unwrap().len(), 511);
    }

    #[test]
    fn debug_adds_diagnostics() {
        let line = access_line(LogLevel::Debug, &obs(Some(200), None)).unwrap();
        assert_eq!(line["stream"], false);
    }

    #[test]
    fn long_paths_are_marked_truncated() {
        let long = format!("/api/{}", "x".repeat(600));
        let o = Observation {
            path: Box::leak(long.into_boxed_str()),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &o).unwrap();
        assert_eq!(line["path_truncated"], true);
        assert_eq!(line["path"].as_str().unwrap().len(), 512);
    }

    #[test]
    fn a_python_plugin_outcome_adds_its_fields_and_the_stage() {
        let calls = [PythonCall {
            plugin_id: "tier-enrich".into(),
            duration: std::time::Duration::from_millis(3),
        }];
        let line = access_line(
            LogLevel::Info,
            &Observation {
                plugin: Some(PluginOutcome::Bypassed {
                    code: "plugin_timeout",
                }),
                plugin_id: Some("tier-enrich"),
                plugin_error: Some(PluginError::Timeout),
                plugin_stage: Some(std::time::Duration::from_millis(7)),
                python_calls: &calls,
                ..obs(Some(200), None)
            },
        )
        .unwrap();
        assert_eq!(line["plugin"], "bypassed");
        assert_eq!(line["plugin_id"], "tier-enrich");
        assert_eq!(line["plugin_error"], "timeout");
        assert!((line["stage_ms"]["plugin"].as_f64().unwrap() - 7.0).abs() < 1e-6);
        let rejected = access_line(
            LogLevel::Info,
            &Observation {
                plugin: Some(PluginOutcome::Rejected),
                error: Some("plugin_rejected"),
                ..obs(Some(403), Some("plugin_rejected"))
            },
        )
        .unwrap();
        assert_eq!(rejected["plugin"], "rejected");
        assert_eq!(rejected["error"], "plugin_rejected");
    }

    #[test]
    fn a_request_without_a_python_plugin_has_none_of_the_new_fields() {
        let line = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
        let map = line.as_object().unwrap();
        assert!(!map.contains_key("plugin_id") && !map.contains_key("plugin_error"));
        assert!(!line["stage_ms"].as_object().unwrap().contains_key("plugin"));
    }

    #[test]
    fn the_calls_of_a_request_never_reach_the_access_line() {
        let calls = [PythonCall {
            plugin_id: "canary-plugin-id".into(),
            duration: std::time::Duration::from_millis(3),
        }];
        let with = access_line(
            LogLevel::Info,
            &Observation {
                python_calls: &calls,
                ..obs(Some(200), None)
            },
        )
        .unwrap();
        let without = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
        let mut a = with.clone();
        let mut b = without.clone();
        // Only the timestamp differs between two lines.
        a.as_object_mut().unwrap().remove("ts_ms");
        b.as_object_mut().unwrap().remove("ts_ms");
        assert_eq!(a, b);
        assert!(!with.to_string().contains("canary-plugin-id"));
        assert!(with.get("python_calls").is_none());
    }

    #[test]
    fn every_plugin_error_is_written_as_its_spec_string() {
        for error in PluginError::ALL {
            let line = access_line(
                LogLevel::Info,
                &Observation {
                    plugin_error: Some(error),
                    ..obs(Some(500), Some("plugin_failed"))
                },
            )
            .unwrap();
            assert_eq!(line["plugin_error"], error.as_str());
        }
    }
}
