//! Lua plugins on the request path: loading the bound bundles at startup and
//! running a route's plugins after routing (and after the policy step).

use std::collections::HashMap;
use std::fmt;
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use gateway_config::{CompiledConfig, CompiledRoute, Problem};
use gateway_lua::{
    Bundle, BundleError, BundleErrorKind, ExecutorConfig, HeaderMutation, LuaExecutor, MutationOp,
    PluginFailure, PluginInput, check_config, load_bundle, resolve_root,
};
use pingora::http::RequestHeader;

/// A bundle or plugin config is not acceptable (exit 1).
pub const PLUGIN_INVALID: &str = "PLUGIN_INVALID";
/// A bundle file or the plugin root cannot be read, or the executor cannot
/// start (exit 3).
pub const PLUGIN_UNAVAILABLE: &str = "PLUGIN_UNAVAILABLE";

/// The plugins bound by one configuration's routes, with their executor.
/// Built by `prepare` before it is published with a snapshot, so a later
/// reload can prepare a new set while the old one keeps serving.
pub struct PluginSet {
    executor: LuaExecutor,
    plugins: HashMap<String, BoundPlugin>,
    /// `(bundle id, fingerprint)` in executor index order.
    bundles: Vec<(String, u64)>,
}

struct BoundPlugin {
    bundle: usize,
    config: Arc<serde_json::Value>,
}

impl fmt::Debug for PluginSet {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("PluginSet")
            .field("plugins", &self.plugins.len())
            .field("bundles", &self.bundles)
            .finish_non_exhaustive()
    }
}

impl PluginSet {
    /// Loads every plugin that a route binds: resolves `plugin_root` against
    /// `config_dir` (the configuration file's directory), loads each bundle
    /// once, checks each plugin's config against its bundle schema, and
    /// starts the executor from `lua_executor`. `Ok(None)` when no route
    /// binds a plugin. Blocking: call before serving.
    pub fn prepare(config: &CompiledConfig, config_dir: &Path) -> Result<Option<Self>, Problem> {
        let spec = &config.native.spec;
        let bound: Vec<usize> = spec
            .plugins
            .iter()
            .enumerate()
            .filter(|(_, p)| config.routes.iter().any(|r| r.plugin_ids.contains(&p.id)))
            .map(|(i, _)| i)
            .collect();
        if bound.is_empty() {
            return Ok(None);
        }
        let root = spec.plugin_root.as_deref().ok_or_else(|| {
            Problem::new(
                PLUGIN_INVALID,
                "/spec/plugin_root",
                "required when plugins are bound",
            )
        })?;
        let root = resolve_root(&config_dir.join(root))
            .map_err(|e| problem(e, "/spec/plugin_root".into()))?;

        let mut bundles: Vec<Bundle> = Vec::new();
        let mut by_name: HashMap<String, usize> = HashMap::new();
        let mut plugins = HashMap::new();
        for i in bound {
            let plugin = &spec.plugins[i];
            let index = match by_name.get(&plugin.bundle) {
                Some(&index) => index,
                None => {
                    let bundle = load_bundle(&root, &plugin.bundle)
                        .map_err(|e| problem(e, format!("/spec/plugins/{i}/bundle")))?;
                    bundles.push(bundle);
                    by_name.insert(plugin.bundle.clone(), bundles.len() - 1);
                    bundles.len() - 1
                }
            };
            check_config(&bundles[index], &plugin.config).map_err(|(message, pointer)| {
                Problem::new(
                    PLUGIN_INVALID,
                    format!("/spec/plugins/{i}/config{pointer}"),
                    message,
                )
            })?;
            plugins.insert(
                plugin.id.clone(),
                BoundPlugin {
                    bundle: index,
                    config: Arc::new(serde_json::Value::Object(plugin.config.clone())),
                },
            );
        }

        let lua = spec.lua_executor.ok_or_else(|| {
            Problem::new(
                PLUGIN_INVALID,
                "/spec/lua_executor",
                "required when plugins are bound",
            )
        })?;
        let executor_config = ExecutorConfig {
            threads: lua.threads as usize,
            queue_capacity: lua.queue_capacity as usize,
            queue_timeout: Duration::from_millis(lua.queue_timeout_ms),
        };
        let executor = LuaExecutor::start(executor_config, &bundles)
            .map_err(|message| Problem::new(PLUGIN_UNAVAILABLE, "/spec/lua_executor", message))?;
        Ok(Some(Self {
            executor,
            plugins,
            bundles: bundles
                .iter()
                .map(|b| (b.id().to_string(), b.fingerprint))
                .collect(),
        }))
    }

    /// `(bundle id, fingerprint)` of every loaded bundle.
    pub fn bundles(&self) -> &[(String, u64)] {
        &self.bundles
    }

    /// Lua invocations waiting for an executor thread.
    pub fn queue_depth(&self) -> usize {
        self.executor.queue_depth()
    }

    /// Lets queued and running invocations finish, then stops the executor
    /// threads. Blocking; dropping the set does the same.
    pub fn shutdown(self) {
        self.executor.shutdown();
    }
}

fn problem(error: BundleError, pointer: String) -> Problem {
    let code = match error.kind {
        BundleErrorKind::Unavailable => PLUGIN_UNAVAILABLE,
        BundleErrorKind::Invalid => PLUGIN_INVALID,
    };
    Problem::new(code, pointer, error.message)
}

/// Runs the route's plugins in `plugin_ids` order. Each sees the original
/// request; their mutations apply in the same order. On failure returns the
/// status and error code for the client: 503 `plugin_overloaded` when the
/// executor could not take the call, 500 `plugin_failed` otherwise.
pub(crate) async fn run(
    plugins: Option<&PluginSet>,
    route: &CompiledRoute,
    request: &RequestHeader,
    request_id: &str,
) -> Result<Vec<HeaderMutation>, (u16, &'static str)> {
    if route.plugin_ids.is_empty() {
        return Ok(Vec::new());
    }
    let failed = (500, "plugin_failed");
    let set = plugins.ok_or(failed)?;
    let input = PluginInput::new(
        request.method.as_str(),
        request.uri.path(),
        &route.id,
        request_id,
        request
            .headers
            .iter()
            .filter_map(|(name, value)| Some((name.as_str(), value.to_str().ok()?))),
    );
    let mut mutations = Vec::new();
    for id in &route.plugin_ids {
        let plugin = set.plugins.get(id).ok_or(failed)?;
        let call = set
            .executor
            .call(plugin.bundle, input.clone(), Arc::clone(&plugin.config));
        match call.result().await {
            Ok(m) => mutations.extend(m),
            Err(PluginFailure::Overloaded) => return Err((503, "plugin_overloaded")),
            Err(_) => return Err(failed),
        }
    }
    Ok(mutations)
}

/// Applies validated mutations to the request sent upstream.
pub(crate) fn apply(
    request: &mut RequestHeader,
    mutations: &[HeaderMutation],
) -> pingora::Result<()> {
    for m in mutations {
        match m.op {
            MutationOp::Set => {
                request.remove_header(m.name.as_str());
                for value in &m.values {
                    request.append_header(m.name.clone(), value.as_str())?;
                }
            }
            MutationOp::Append => {
                for value in &m.values {
                    request.append_header(m.name.clone(), value.as_str())?;
                }
            }
            MutationOp::Remove => {
                request.remove_header(m.name.as_str());
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn m(op: MutationOp, name: &str, values: &[&str]) -> HeaderMutation {
        HeaderMutation {
            op,
            name: name.into(),
            values: values.iter().map(|v| v.to_string()).collect(),
        }
    }

    #[test]
    fn mutations_apply_in_order() {
        let mut request = RequestHeader::build("GET", b"/api", None).unwrap();
        request.append_header("x-a", "old1").unwrap();
        request.append_header("x-a", "old2").unwrap();
        request.append_header("x-b", "keep").unwrap();
        request.append_header("x-c", "gone").unwrap();
        apply(
            &mut request,
            &[
                m(MutationOp::Set, "x-a", &["new"]),
                m(MutationOp::Append, "x-b", &["more", "again"]),
                m(MutationOp::Remove, "x-c", &[]),
                m(MutationOp::Append, "x-d", &["d"]),
            ],
        )
        .unwrap();
        let all = |name: &str| -> Vec<String> {
            request
                .headers
                .get_all(name)
                .iter()
                .map(|v| v.to_str().unwrap().to_string())
                .collect()
        };
        assert_eq!(all("x-a"), ["new"]);
        assert_eq!(all("x-b"), ["keep", "more", "again"]);
        assert!(all("x-c").is_empty());
        assert_eq!(all("x-d"), ["d"]);
    }
}
