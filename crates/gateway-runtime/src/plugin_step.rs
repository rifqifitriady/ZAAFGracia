//! Lua plugins on the request path: loading the bound bundles at startup and
//! running a route's plugins after routing (and after the policy step).

use std::collections::HashMap;
use std::fmt;
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use gateway_config::{CompiledConfig, CompiledRoute, LuaPlugin, Problem};
use gateway_lua::{
    Bundle, BundleError, BundleErrorKind, ExecutorConfig, HeaderMutation, LuaExecutor, MutationOp,
    PluginFailure, PluginInput, check_config, load_bundle, resolve_root,
};
use pingora::http::RequestHeader;

use crate::rewrite::{self, Rewrite};

/// A bundle or plugin config is not acceptable (exit 1).
pub const PLUGIN_INVALID: &str = "PLUGIN_INVALID";
/// A bundle file or the plugin root cannot be read, or the executor cannot
/// start (exit 3).
pub const PLUGIN_UNAVAILABLE: &str = "PLUGIN_UNAVAILABLE";

/// The plugins bound by one configuration's routes, with their executor.
/// Built by `prepare` before it is published with a snapshot, so a later
/// reload can prepare a new set while the old one keeps serving.
pub struct PluginSet {
    /// Shared with the next generation's set when neither the bundles nor
    /// `executor_config` changed (V6b). The executor stops, and its threads
    /// are joined, when the last set holding it drops; the generation
    /// tracker makes that drop happen on the janitor thread.
    executor: Arc<LuaExecutor>,
    executor_config: ExecutorConfig,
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
        Self::prepare_after(config, config_dir, None).map(|(set, _)| set)
    }

    /// Like `prepare`, for a reload: when `previous` ran the same bundles
    /// (ids and fingerprints, in the same order, so the same scripts and
    /// limits) on an equal `ExecutorConfig`, the new set shares its executor
    /// instead of starting another one. The bundles are always loaded and
    /// every plugin config checked against the new schemas, so the new set
    /// never trusts the previous one for anything but the executor itself.
    /// The `bool` is true when a previous executor existed and is not
    /// carried over (`lua_pool` reset). Blocking.
    pub fn prepare_after(
        config: &CompiledConfig,
        config_dir: &Path,
        previous: Option<&PluginSet>,
    ) -> Result<(Option<Self>, bool), Problem> {
        let spec = &config.native.spec;
        // Lua entries only: a Python entry is served by its plugin server,
        // never by this set (C4). `unavailable_capabilities` refuses a bound
        // Python entry before a set is prepared, and the fail-closed `run`
        // stays as the safety net for a route that binds one anyway.
        let bound: Vec<(usize, &LuaPlugin)> = spec
            .plugins
            .iter()
            .enumerate()
            .filter_map(|(i, p)| Some((i, p.as_lua()?)))
            .filter(|(_, p)| config.routes.iter().any(|r| r.plugin_ids.contains(&p.id)))
            .collect();
        if bound.is_empty() {
            return Ok((None, previous.is_some()));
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
        for (i, plugin) in bound {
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
        let fingerprints: Vec<(String, u64)> = bundles
            .iter()
            .map(|b| (b.id().to_string(), b.fingerprint))
            .collect();
        let reusable =
            previous.filter(|p| p.bundles == fingerprints && p.executor_config == executor_config);
        let replaced = previous.is_some() && reusable.is_none();
        let executor =
            match reusable {
                Some(previous) => Arc::clone(&previous.executor),
                None => Arc::new(LuaExecutor::start(executor_config, &bundles).map_err(
                    |message| Problem::new(PLUGIN_UNAVAILABLE, "/spec/lua_executor", message),
                )?),
            };
        Ok((
            Some(Self {
                executor,
                executor_config,
                plugins,
                bundles: fingerprints,
            }),
            replaced,
        ))
    }

    /// True when both sets run on the same executor (V6b reuse).
    pub fn shares_executor_with(&self, other: &PluginSet) -> bool {
        Arc::ptr_eq(&self.executor, &other.executor)
    }

    /// `(bundle id, fingerprint)` of every loaded bundle.
    pub fn bundles(&self) -> &[(String, u64)] {
        &self.bundles
    }

    /// Lua invocations waiting for a thread of this set's executor. A shared
    /// executor has one queue, so the count includes calls queued by older
    /// generations that share it; read it from one set (the active one) to
    /// count a shared executor once.
    pub fn queue_depth(&self) -> usize {
        self.executor.queue_depth()
    }

    /// Releases this set's hold on the executor. The executor stops (queued
    /// and running invocations finish, then its threads are joined) when the
    /// last set sharing it drops. Blocking in that case; dropping the set
    /// does the same.
    pub fn shutdown(self) {
        drop(self);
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
    rewrite: Option<&Rewrite>,
) -> Result<Vec<HeaderMutation>, (u16, &'static str)> {
    if route.plugin_ids.is_empty() {
        return Ok(Vec::new());
    }
    let failed = (500, "plugin_failed");
    let set = plugins.ok_or(failed)?;
    // The effective path and the headers after the route's request header
    // modifier (E1b); the request as received when the route has no filters.
    let (path, headers) = rewrite::plugin_view(route, rewrite, request);
    let input = PluginInput::new(
        request.method.as_str(),
        &path,
        &route.id,
        request_id,
        headers
            .iter()
            .map(|(name, value)| (name.as_str(), value.as_str())),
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

    use std::path::PathBuf;
    use std::sync::atomic::{AtomicUsize, Ordering};

    use gateway_config::{CompileContext, compile_config, parse_config};
    use serde_json::json;

    /// A private, empty plugin root that is removed on drop.
    struct Root(PathBuf);

    impl Root {
        fn new(test: &str) -> Self {
            static NEXT: AtomicUsize = AtomicUsize::new(0);
            let dir = std::env::temp_dir().join(format!(
                "gw-plugin-step-{}-{}-{test}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::SeqCst)
            ));
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }

        fn path(&self) -> &Path {
            &self.0
        }

        /// Writes (or replaces) bundle `id`, whose plugin sets header `x-tag`
        /// to `tag`.
        fn bundle(&self, id: &str, tag: &str) {
            let dir = self.0.join(id);
            std::fs::create_dir_all(&dir).unwrap();
            std::fs::write(
                dir.join("manifest.json"),
                json!({
                    "id": id, "version": "0.1.0", "sdk_version": "gateway.lua/v1",
                    "entrypoint": "plugin.lua", "hooks": ["before_upstream"],
                    "capabilities": ["request.headers.write"],
                    "limits": {"max_instructions": 100000, "max_memory_bytes": 8388608,
                               "max_execution_ms": 10},
                    "config_schema": {"type": "object"}
                })
                .to_string(),
            )
            .unwrap();
            std::fs::write(
                dir.join("plugin.lua"),
                format!(
                    "return {{ before_upstream = function() return {{ request_header_mutations = \
                     {{ {{ op = 'set', name = 'x-tag', values = {{ '{tag}' }} }} }} }} end }}"
                ),
            )
            .unwrap();
        }
    }

    impl Drop for Root {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    /// A compiled configuration whose route binds one plugin per entry of
    /// `bundles` (plugin `p-<bundle>`), with `threads` executor threads.
    fn config_with(root: &Root, bundles: &[&str], threads: u32) -> CompiledConfig {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        let spec = &mut doc["spec"];
        spec["plugin_root"] = json!(root.path());
        spec["lua_executor"] =
            json!({"threads": threads, "queue_capacity": 16, "queue_timeout_ms": 1000});
        spec["plugins"] = bundles
            .iter()
            .map(|b| json!({"id": format!("p-{b}"), "bundle": b, "config": {}}))
            .collect();
        spec["routes"][0]["plugin_ids"] = bundles.iter().map(|b| format!("p-{b}")).collect();
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    fn prepared(root: &Root, bundles: &[&str], threads: u32) -> PluginSet {
        PluginSet::prepare(&config_with(root, bundles, threads), root.path())
            .unwrap()
            .unwrap()
    }

    /// The `x-tag` value plugin `p-<bundle>` of `set` produces.
    fn tag(set: &PluginSet, bundle: &str) -> String {
        let plugin = &set.plugins[&format!("p-{bundle}")];
        let mutations = set
            .executor
            .call(
                plugin.bundle,
                PluginInput::new("GET", "/api", "r", "req-1", []),
                Arc::clone(&plugin.config),
            )
            .blocking_result()
            .unwrap();
        mutations[0].values[0].clone()
    }

    #[test]
    fn an_unchanged_bundle_list_and_executor_config_share_the_executor() {
        let root = Root::new("share");
        root.bundle("tagger", "v1");
        let first = prepared(&root, &["tagger"], 4);
        let (same, replaced) = PluginSet::prepare_after(
            &config_with(&root, &["tagger"], 4),
            root.path(),
            Some(&first),
        )
        .unwrap();
        assert!(!replaced);
        assert!(same.unwrap().shares_executor_with(&first));

        let (other, replaced) = PluginSet::prepare_after(
            &config_with(&root, &["tagger"], 2),
            root.path(),
            Some(&first),
        )
        .unwrap();
        assert!(replaced, "a different thread count is a different executor");
        assert!(!other.unwrap().shares_executor_with(&first));
    }

    #[test]
    fn a_changed_bundle_script_gets_a_new_executor_that_runs_the_new_code() {
        let root = Root::new("script");
        root.bundle("tagger", "v1");
        let first = prepared(&root, &["tagger"], 1);
        assert_eq!(tag(&first, "tagger"), "v1");
        root.bundle("tagger", "v2");
        let (second, replaced) = PluginSet::prepare_after(
            &config_with(&root, &["tagger"], 1),
            root.path(),
            Some(&first),
        )
        .unwrap();
        let second = second.unwrap();
        assert!(replaced);
        assert!(!second.shares_executor_with(&first));
        assert_eq!(tag(&second, "tagger"), "v2", "the new bundle code runs");
        assert_eq!(tag(&first, "tagger"), "v1", "the old set keeps its own");
    }

    #[test]
    fn a_different_bundle_list_replaces_the_executor() {
        let root = Root::new("list");
        root.bundle("a", "a");
        root.bundle("b", "b");
        let first = prepared(&root, &["a"], 1);
        for bundles in [&["a", "b"][..], &["b"][..], &["b", "a"][..]] {
            let (next, replaced) = PluginSet::prepare_after(
                &config_with(&root, bundles, 1),
                root.path(),
                Some(&first),
            )
            .unwrap();
            assert!(replaced, "{bundles:?}");
            assert!(!next.unwrap().shares_executor_with(&first), "{bundles:?}");
        }
    }

    #[test]
    fn dropping_one_sharer_leaves_the_executor_running_for_the_others() {
        let root = Root::new("drop");
        root.bundle("tagger", "v1");
        let first = prepared(&root, &["tagger"], 1);
        let config = config_with(&root, &["tagger"], 1);
        let second = PluginSet::prepare_after(&config, root.path(), Some(&first))
            .unwrap()
            .0
            .unwrap();
        drop(first);
        assert_eq!(tag(&second, "tagger"), "v1", "the shared executor is alive");
        assert_eq!(Arc::strong_count(&second.executor), 1);
    }

    #[test]
    fn a_reload_that_binds_no_plugin_reports_the_previous_executor_as_replaced() {
        let root = Root::new("none");
        root.bundle("tagger", "v1");
        let first = prepared(&root, &["tagger"], 1);
        let none = config_with(&root, &[], 1);
        let (set, replaced) = PluginSet::prepare_after(&none, root.path(), Some(&first)).unwrap();
        assert!(set.is_none());
        assert!(replaced);
        let (set, replaced) = PluginSet::prepare_after(&none, root.path(), None).unwrap();
        assert!(set.is_none());
        assert!(!replaced, "nothing was replaced when nothing ran before");
    }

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
