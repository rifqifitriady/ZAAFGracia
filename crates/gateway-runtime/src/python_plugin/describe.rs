//! The handshake checks of spec §9.6: what `Describe` must say about the
//! entries a server is bound to.

use gateway_config::{CompiledPythonPlugin, Problem};
use serde_json::{Map, Value};

use crate::plugin_step::PLUGIN_INVALID;
use crate::python_plugin::plugin_proto::{DescribeResponse, Phase};

/// `DescribeResponse.protocol_version`.
pub const PROTOCOL_VERSION: &str = "gateway.plugin/v1";
/// `PluginInfo.sdk_version` of a Python plugin.
pub use crate::python_plugin::request::SDK_VERSION;

/// A bound entry and its index in `spec.plugins` (the problem pointer).
#[derive(Debug, Clone, Copy)]
pub struct Bound<'a> {
    pub spec_index: usize,
    pub binding: &'a CompiledPythonPlugin,
}

/// Checks `info` against every entry bound to the server. Problems are
/// `PLUGIN_INVALID`, pointing at `/spec/plugins/<i>/plugin` or
/// `/spec/plugins/<i>/config`; no message includes a configuration value.
pub fn check_bindings(info: &DescribeResponse, bound: &[Bound<'_>]) -> Vec<Problem> {
    let mut problems = Vec::new();
    if info.protocol_version != PROTOCOL_VERSION
        && let Some(first) = bound.first()
    {
        problems.push(Problem::new(
            PLUGIN_INVALID,
            format!("/spec/plugins/{}/plugin", first.spec_index),
            format!("the plugin server speaks a protocol other than {PROTOCOL_VERSION}"),
        ));
        return problems;
    }
    for b in bound {
        let at = |leaf: &str| format!("/spec/plugins/{}/{leaf}", b.spec_index);
        let Some(plugin) = info.plugins.iter().find(|p| p.name == b.binding.plugin) else {
            problems.push(Problem::new(
                PLUGIN_INVALID,
                at("plugin"),
                format!(
                    "the plugin server does not list the plugin {:?}",
                    b.binding.plugin
                ),
            ));
            continue;
        };
        if plugin.sdk_version != SDK_VERSION {
            problems.push(Problem::new(
                PLUGIN_INVALID,
                at("plugin"),
                format!("the plugin does not use the SDK {SDK_VERSION}"),
            ));
            continue;
        }
        if !plugin.hooks.contains(&(Phase::BeforeUpstream as i32)) {
            problems.push(Problem::new(
                PLUGIN_INVALID,
                at("plugin"),
                "the plugin has no BEFORE_UPSTREAM hook",
            ));
            continue;
        }
        if let Err(message) = check_config(&plugin.config_schema_json, &b.binding.config_json) {
            problems.push(Problem::new(PLUGIN_INVALID, at("config"), message));
        }
    }
    problems
}

fn check_config(schema_json: &[u8], config_json: &[u8]) -> Result<(), String> {
    let schema: Map<String, Value> = if schema_json.is_empty() {
        Map::new()
    } else {
        match serde_json::from_slice(schema_json) {
            Ok(Value::Object(map)) => map,
            _ => return Err("the plugin's config schema is not a JSON object".into()),
        }
    };
    gateway_lua::check_config_schema(&schema).map_err(|_| {
        "the plugin's config schema uses an unsupported JSON Schema feature".to_string()
    })?;
    let config: Value =
        serde_json::from_slice(config_json).map_err(|_| "the config is not JSON".to_string())?;
    gateway_lua::validate_config_schema(&schema, &config)
}

#[cfg(test)]
mod tests {
    use gateway_config::FailureMode;

    use super::*;
    use crate::python_plugin::plugin_proto::PluginInfo;

    fn binding(plugin: &str, config: &str) -> CompiledPythonPlugin {
        CompiledPythonPlugin {
            id: "p".into(),
            server: "s".into(),
            server_index: 0,
            plugin: plugin.into(),
            config_json: config.as_bytes().to_vec(),
            input_headers: vec![],
            owned_headers: vec!["x-tier".into()],
            deadline_ms: 20,
            failure_mode: FailureMode::Closed,
            allow_reject: false,
        }
    }

    fn info(schema: &str) -> DescribeResponse {
        DescribeResponse {
            protocol_version: PROTOCOL_VERSION.into(),
            server_version: "t".into(),
            plugins: vec![PluginInfo {
                name: "enrich".into(),
                version: "1".into(),
                sdk_version: SDK_VERSION.into(),
                config_schema_json: schema.as_bytes().to_vec(),
                hooks: vec![Phase::BeforeUpstream as i32],
            }],
        }
    }

    fn pointers(problems: &[Problem]) -> Vec<String> {
        problems
            .iter()
            .map(|p| format!("{} {}", p.code, p.pointer))
            .collect()
    }

    #[test]
    fn a_matching_server_has_no_problem() {
        let b = binding("enrich", "{}");
        assert!(
            check_bindings(
                &info(""),
                &[Bound {
                    spec_index: 2,
                    binding: &b
                }]
            )
            .is_empty()
        );
        assert!(
            check_bindings(
                &info("{}"),
                &[Bound {
                    spec_index: 2,
                    binding: &b
                }]
            )
            .is_empty()
        );
    }

    #[test]
    fn a_wrong_protocol_is_reported_once_at_the_first_entry() {
        let b = binding("enrich", "{}");
        let mut other = info("");
        other.protocol_version = "gateway.plugin/v2".into();
        let bound = [
            Bound {
                spec_index: 4,
                binding: &b,
            },
            Bound {
                spec_index: 5,
                binding: &b,
            },
        ];
        assert_eq!(
            pointers(&check_bindings(&other, &bound)),
            ["PLUGIN_INVALID /spec/plugins/4/plugin"]
        );
    }

    #[test]
    fn a_missing_plugin_a_wrong_sdk_and_a_missing_hook_point_at_the_plugin_field() {
        let missing = binding("absent", "{}");
        let ok = binding("enrich", "{}");
        let bound = [
            Bound {
                spec_index: 1,
                binding: &missing,
            },
            Bound {
                spec_index: 3,
                binding: &ok,
            },
        ];
        assert_eq!(
            pointers(&check_bindings(&info(""), &bound)),
            ["PLUGIN_INVALID /spec/plugins/1/plugin"]
        );
        let mut sdk = info("");
        sdk.plugins[0].sdk_version = "gateway.python/v0".into();
        assert_eq!(
            pointers(&check_bindings(&sdk, &bound[1..])),
            ["PLUGIN_INVALID /spec/plugins/3/plugin"]
        );
        let mut hook = info("");
        hook.plugins[0].hooks.clear();
        assert_eq!(
            pointers(&check_bindings(&hook, &bound[1..])),
            ["PLUGIN_INVALID /spec/plugins/3/plugin"]
        );
    }

    #[test]
    fn a_config_the_plugins_schema_refuses_points_at_config_without_the_value() {
        let schema = r#"{"type":"object","required":["k"],"properties":{"k":{"type":"integer"}}}"#;
        let b = binding("enrich", r#"{"k":"canary-value"}"#);
        let problems = check_bindings(
            &info(schema),
            &[Bound {
                spec_index: 7,
                binding: &b,
            }],
        );
        assert_eq!(
            pointers(&problems),
            ["PLUGIN_INVALID /spec/plugins/7/config"]
        );
        assert!(!problems[0].message.contains("canary-value"));
        let good = binding("enrich", r#"{"k":1}"#);
        assert!(
            check_bindings(
                &info(schema),
                &[Bound {
                    spec_index: 7,
                    binding: &good
                }]
            )
            .is_empty()
        );
    }

    #[test]
    fn a_schema_outside_the_subset_is_a_problem() {
        let b = binding("enrich", "{}");
        let problems = check_bindings(
            &info(r#"{"oneOf":[]}"#),
            &[Bound {
                spec_index: 0,
                binding: &b,
            }],
        );
        assert_eq!(
            pointers(&problems),
            ["PLUGIN_INVALID /spec/plugins/0/config"]
        );
    }
}
