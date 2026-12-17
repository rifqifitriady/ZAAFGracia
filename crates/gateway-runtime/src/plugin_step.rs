//! Lua plugins on the request path: loading the bound bundles at startup and
//! running a route's plugins after routing (and after the policy step).

use std::collections::HashMap;
use std::fmt;
use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};

use gateway_config::{CompiledConfig, CompiledRoute, FailureMode, LuaPlugin, Problem};
use gateway_lua::{
    Bundle, BundleError, BundleErrorKind, ExecutorConfig, HeaderMutation, LuaExecutor, MutationOp,
    PluginFailure, PluginInput, check_config, load_bundle, resolve_root,
};
use gateway_telemetry::{PluginError, PluginOutcome, PythonCall};
use pingora::http::RequestHeader;

use crate::deadline::Deadline;
use crate::python_plugin::error::CallError;
use crate::python_plugin::output::{Decision, Rejection};
use crate::python_plugin::request::build_request;
use crate::python_set::PythonSet;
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
        // Lua entries only: a Python entry is served by `PythonSet`
        // (`python_set.rs`), never by this set. `run` answers 500
        // `plugin_failed` for an entry that neither set serves.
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

/// What row 10 of the request path decided (E1 §7). Lua and Python plugins
/// run in `plugin_ids` order; their mutations apply in the same order.
#[derive(Default)]
pub(crate) struct PluginRun {
    /// Mutations of every plugin that ran and applied.
    pub mutations: Vec<HeaderMutation>,
    /// Set when the request must be answered here instead of forwarded.
    pub stop: Option<Stop>,
    /// `None` when the route binds no plugin.
    pub outcome: Option<PluginOutcome>,
    /// The Python binding that decided a failure, reject or bypass.
    pub plugin_id: Option<String>,
    /// Closed `plugin_error` of that binding (spec §11.3).
    pub plugin_error: Option<PluginError>,
    /// The whole row-10 time, when the route binds a Python plugin.
    pub stage: Option<Duration>,
    /// One entry per Python call made.
    pub calls: Vec<PythonCall>,
}

/// How the request is answered when a plugin stops it.
#[derive(Debug)]
pub(crate) enum Stop {
    /// 500 `plugin_failed`, 503 `plugin_overloaded`, `plugin_timeout`,
    /// `plugin_unavailable`.
    Error { status: u16, code: &'static str },
    /// A valid reject of a Python plugin (4xx, bounded).
    Reject(Rejection),
}

/// What one Python call came to, given the binding's failure mode.
#[derive(Debug)]
pub(crate) enum Settled {
    Applied(Vec<HeaderMutation>),
    Rejected(Rejection),
    /// Fail-open binding: the failure is dropped and the request continues.
    Bypassed(CallError),
    /// Fail-closed binding: the request is answered with this error.
    Failed(CallError),
}

/// Only an explicit reject is not a failure (D14): every failure of a
/// fail-open binding is a bypass.
pub(crate) fn settle(mode: FailureMode, result: Result<Decision, CallError>) -> Settled {
    match result {
        Ok(Decision::Continue(mutations)) => Settled::Applied(mutations),
        Ok(Decision::Reject(rejection)) => Settled::Rejected(rejection),
        Err(error) => match mode {
            FailureMode::Open => Settled::Bypassed(error),
            FailureMode::Closed => Settled::Failed(error),
        },
    }
}

/// Ends the run with an error answer. `plugin_id` and `plugin_error` name a
/// Python binding; a Lua failure passes `None` so that an earlier bypass of
/// another entry is not reported as the cause.
fn stop(
    out: &mut PluginRun,
    status: u16,
    code: &'static str,
    outcome: PluginOutcome,
    plugin_id: Option<&str>,
    plugin_error: Option<PluginError>,
) {
    out.outcome = Some(outcome);
    out.plugin_id = plugin_id.map(str::to_string);
    out.plugin_error = plugin_error;
    out.stop = Some(Stop::Error { status, code });
}

/// Runs the route's plugins in order, after routing and policies (V5 spec
/// §2, C4 spec §10). The Lua input is built once from the effective path and
/// the headers after the E1b modifier; a Python entry gets its own request
/// from the same view, reduced to its `input_headers`. The first failure that
/// is not bypassed, and the first reject, end the run; the mutations of the
/// entries that ran before are then dropped with the request.
pub(crate) async fn run(
    plugins: Option<&PluginSet>,
    python: Option<&PythonSet>,
    route: &CompiledRoute,
    request: &RequestHeader,
    request_id: &str,
    rewrite: Option<&Rewrite>,
    deadline: &Deadline,
) -> PluginRun {
    let mut out = PluginRun::default();
    if route.plugin_ids.is_empty() {
        return out;
    }
    out.outcome = Some(PluginOutcome::Applied);
    let started = Instant::now();
    let (path, headers) = rewrite::plugin_view(route, rewrite, request);
    let lua_input = plugins.map(|_| {
        PluginInput::new(
            request.method.as_str(),
            &path,
            &route.id,
            request_id,
            headers
                .iter()
                .map(|(name, value)| (name.as_str(), value.as_str())),
        )
    });
    let binds_python =
        python.is_some_and(|p| route.plugin_ids.iter().any(|id| p.step(id).is_some()));
    for id in &route.plugin_ids {
        if let Some(step) = python.and_then(|p| p.step(id)) {
            let built = build_request(
                &step.binding,
                step.max_request_bytes,
                &route.id,
                request_id,
                request.method.as_str(),
                &path,
                headers
                    .iter()
                    .map(|(name, value)| (name.as_str(), value.as_str())),
            );
            let result = match built {
                Ok(message) => {
                    // The client validates the answer and reports to the
                    // circuit itself; an error it returns is never fed back.
                    let answer = step
                        .client
                        .call(&step.binding, message, deadline.remaining())
                        .await;
                    // Only a call that was admitted has a duration (spec
                    // 11.2): a refusal made without I/O is not observed.
                    if let Some(duration) = answer.took {
                        out.calls.push(PythonCall {
                            plugin_id: id.clone(),
                            duration,
                        });
                    }
                    answer.result
                }
                Err(error) => Err(error),
            };
            match settle(step.binding.failure_mode, result) {
                Settled::Applied(mutations) => out.mutations.extend(mutations),
                Settled::Rejected(rejection) => {
                    out.outcome = Some(PluginOutcome::Rejected);
                    // A reject is not an error: an earlier bypass of another
                    // entry is not reported with it.
                    out.plugin_id = Some(id.clone());
                    out.plugin_error = None;
                    out.stop = Some(Stop::Reject(rejection));
                    break;
                }
                Settled::Bypassed(error) => {
                    // The first bypass names the request; a later one only
                    // adds to the call records.
                    if !matches!(out.outcome, Some(PluginOutcome::Bypassed { .. })) {
                        out.outcome = Some(PluginOutcome::Bypassed { code: error.code });
                        out.plugin_id = Some(id.clone());
                        out.plugin_error = Some(error.error);
                    }
                }
                Settled::Failed(error) => {
                    let outcome = if error == CallError::OVERLOADED {
                        PluginOutcome::Overloaded
                    } else {
                        PluginOutcome::Failed { code: error.code }
                    };
                    stop(
                        &mut out,
                        error.status,
                        error.code,
                        outcome,
                        Some(id),
                        Some(error.error),
                    );
                    break;
                }
            }
            continue;
        }
        let failed = PluginOutcome::Failed {
            code: "plugin_failed",
        };
        let (Some(set), Some(input)) = (plugins, &lua_input) else {
            stop(&mut out, 500, "plugin_failed", failed, None, None);
            break;
        };
        let Some(plugin) = set.plugins.get(id) else {
            stop(&mut out, 500, "plugin_failed", failed, None, None);
            break;
        };
        let call = set
            .executor
            .call(plugin.bundle, input.clone(), Arc::clone(&plugin.config));
        match call.result().await {
            Ok(m) => out.mutations.extend(m),
            Err(PluginFailure::Overloaded) => {
                stop(
                    &mut out,
                    503,
                    "plugin_overloaded",
                    PluginOutcome::Overloaded,
                    None,
                    None,
                );
                break;
            }
            Err(_) => {
                stop(&mut out, 500, "plugin_failed", failed, None, None);
                break;
            }
        }
    }
    if binds_python {
        out.stage = Some(started.elapsed());
    }
    out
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

    /// A bundle whose plugin always fails.
    impl Root {
        fn broken(&self, id: &str) {
            self.bundle(id, "x");
            std::fs::write(
                self.0.join(id).join("plugin.lua"),
                "return { before_upstream = function() error('broken') end }",
            )
            .unwrap();
        }
    }

    /// `PluginSet::run` and the Python entries behind it. The tests that need
    /// a plugin server start the fake of `tests/integration/plugin_servers.py`
    /// and are ignored without `ZAAF_INTEROP_PYTHON`.
    mod run_tests {
        use std::io::{BufRead, BufReader, Write};
        use std::os::unix::fs::DirBuilderExt;
        use std::process::{Child, ChildStdin, Command, Stdio};
        use std::sync::mpsc::{Receiver, channel};
        use std::time::Instant;

        use gateway_telemetry::{PluginError, PluginOutcome};
        use serde_json::Value;

        use super::*;
        use crate::python_plugin::circuit::State;

        /// The fake plugin server as a child process (one plugin, `enrich`).
        struct Server {
            child: Child,
            stdin: ChildStdin,
            events: Receiver<Value>,
            acks: Receiver<Value>,
            dir: PathBuf,
            socket: PathBuf,
        }

        impl Server {
            fn start() -> Server {
                static NEXT: AtomicUsize = AtomicUsize::new(0);
                // Short and private: a unix socket path is limited.
                let dir = PathBuf::from(format!(
                    "/tmp/zaaf-run-{}-{}",
                    std::process::id(),
                    NEXT.fetch_add(1, Ordering::SeqCst)
                ));
                std::fs::DirBuilder::new().mode(0o750).create(&dir).unwrap();
                let socket = dir.join("s.sock");
                let python = std::env::var("ZAAF_INTEROP_PYTHON")
                    .expect("ZAAF_INTEROP_PYTHON points at a Python with grpcio");
                let mut child = Command::new(python)
                    .arg(concat!(
                        env!("CARGO_MANIFEST_DIR"),
                        "/../../tests/integration/plugin_servers.py"
                    ))
                    .arg("--socket")
                    .arg(&socket)
                    .stdin(Stdio::piped())
                    .stdout(Stdio::piped())
                    .spawn()
                    .expect("the fake plugin server starts");
                let stdin = child.stdin.take().unwrap();
                let stdout = child.stdout.take().unwrap();
                let (tx, events) = channel();
                let (ack_tx, acks) = channel();
                std::thread::spawn(move || {
                    for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                        if let Ok(value) = serde_json::from_str::<Value>(&line) {
                            let queue = if value["event"] == "ok" { &ack_tx } else { &tx };
                            let _ = queue.send(value);
                        }
                    }
                });
                let server = Server {
                    child,
                    stdin,
                    events,
                    acks,
                    dir,
                    socket,
                };
                assert!(server.saw("listening", 10_000).is_some());
                server
            }

            /// One stdin command; returns once the fake has applied it.
            fn say(&mut self, line: &str) {
                writeln!(self.stdin, "{line}").unwrap();
                self.stdin.flush().unwrap();
                self.acks
                    .recv_timeout(Duration::from_secs(5))
                    .unwrap_or_else(|e| panic!("no acknowledgement of `{line}`: {e:?}"));
            }

            /// The next event of this kind within `millis`; others are skipped.
            fn saw(&self, kind: &str, millis: u64) -> Option<Value> {
                let end = Instant::now() + Duration::from_millis(millis);
                loop {
                    let left = end.saturating_duration_since(Instant::now());
                    match self.events.recv_timeout(left) {
                        Ok(event) if event["event"] == kind => return Some(event),
                        Ok(_) => {}
                        Err(_) => return None,
                    }
                }
            }

            /// Drops the events seen so far.
            fn forget(&self) {
                while self.events.try_recv().is_ok() {}
            }

            fn set(&mut self, mutations: &str) {
                self.say("mode ok");
                self.say(&format!("mutate {mutations}"));
            }

            fn path(&self) -> &Path {
                &self.socket
            }
        }

        impl Drop for Server {
            fn drop(&mut self) {
                let _ = self.child.kill();
                let _ = self.child.wait();
                let _ = std::fs::remove_dir_all(&self.dir);
            }
        }

        const X_A: &str = r#"[{"op":"set","name":"x-a","values":["1"]}]"#;
        const X_B: &str = r#"[{"op":"set","name":"x-b","values":["1"]}]"#;
        const X_C: &str = r#"[{"op":"set","name":"x-c","values":["1"]}]"#;

        /// A Python entry on server `s<server>`, owning only `owned`.
        fn entry(id: &str, server: usize, owned: &str, mode: &str, reject: bool) -> Value {
            json!({
                "id": id, "kind": "python", "server": format!("s{server}"),
                "plugin": "enrich", "config": {}, "input_headers": ["x-user"],
                "owned_headers": [owned], "deadline_ms": 200,
                "failure_mode": mode, "allow_reject": reject
            })
        }

        /// The Python example with one server per socket in `sockets`
        /// (`s0`, `s1`, ...), the given entries (and a Lua entry per bundle
        /// of `lua`), and one route binding `ids` in order.
        fn config(
            sockets: &[&Path],
            mut entries: Vec<Value>,
            lua: &[&str],
            ids: &[&str],
            root: Option<&Root>,
            tweak: impl FnOnce(&mut Value),
        ) -> CompiledConfig {
            let path = concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/../../examples/standalone/gateway-python.json"
            );
            let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
            let template = doc["spec"]["plugin_servers"][0].clone();
            doc["spec"]["plugin_servers"] = sockets
                .iter()
                .enumerate()
                .map(|(i, socket)| {
                    let mut server = template.clone();
                    server["id"] = json!(format!("s{i}"));
                    server["socket_path"] = json!(socket);
                    server
                })
                .collect();
            for bundle in lua {
                entries.push(json!({"id": bundle, "bundle": bundle, "config": {}}));
            }
            doc["spec"]["plugins"] = Value::Array(entries);
            doc["spec"]["routes"][0]["plugin_ids"] = json!(ids);
            doc["spec"]["routes"][0]["policy_ids"] = json!([]);
            doc["spec"]["policies"] = json!([]);
            if let Some(root) = root {
                doc["spec"]["plugin_root"] = json!(root.path());
                doc["spec"]["lua_executor"] =
                    json!({"threads": 1, "queue_capacity": 16, "queue_timeout_ms": 1000});
            }
            tweak(&mut doc);
            let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
            compile_config(native, &CompileContext::standalone()).unwrap()
        }

        /// A compiled configuration with the sets prepared for it.
        struct Rig {
            config: CompiledConfig,
            python: Option<PythonSet>,
            lua: Option<PluginSet>,
        }

        impl Rig {
            fn new(config: CompiledConfig, root: Option<&Root>) -> Rig {
                let (python, _) = PythonSet::prepare(&config, None).unwrap();
                let lua = root.map(|r| PluginSet::prepare(&config, r.path()).unwrap().unwrap());
                Rig {
                    config,
                    python,
                    lua,
                }
            }

            fn go_with(
                &self,
                path: &str,
                headers: &[(&str, &str)],
                deadline: &Deadline,
            ) -> PluginRun {
                let mut request = RequestHeader::build("GET", path.as_bytes(), None).unwrap();
                for (name, value) in headers {
                    request.append_header(name.to_string(), *value).unwrap();
                }
                tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                    .unwrap()
                    .block_on(run(
                        self.lua.as_ref(),
                        self.python.as_ref(),
                        &self.config.routes[0],
                        &request,
                        "req-1",
                        None,
                        deadline,
                    ))
            }

            fn go(&self) -> PluginRun {
                self.go_with("/api/x", &[], &Deadline::none())
            }

            fn circuit(&self, server: usize) -> (State, u64) {
                let status = &self.python.as_ref().unwrap().status()[server];
                (status.circuit, status.circuit_opens)
            }
        }

        fn names(run: &PluginRun) -> Vec<&str> {
            run.mutations.iter().map(|m| m.name.as_str()).collect()
        }

        fn called(run: &PluginRun) -> Vec<&str> {
            run.calls.iter().map(|c| c.plugin_id.as_str()).collect()
        }

        /// The row-10 time covers every call it made.
        fn assert_stage_covers_calls(run: &PluginRun) {
            let calls: Duration = run.calls.iter().map(|c| c.duration).sum();
            let stage = run.stage.expect("the route binds a Python plugin");
            assert!(
                stage >= calls,
                "stage {stage:?} is shorter than its calls {calls:?}"
            );
        }

        fn error_stop(run: &PluginRun) -> Option<(u16, &'static str)> {
            match run.stop {
                Some(Stop::Error { status, code }) => Some((status, code)),
                _ => None,
            }
        }

        /// A path that nothing listens on.
        fn nowhere() -> PathBuf {
            PathBuf::from("/tmp/zaaf-run-nowhere/s.sock")
        }

        #[test]
        fn a_route_without_plugins_decides_nothing() {
            let root = Root::new("none");
            let config = config_with(&root, &[], 1);
            let run = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap()
                .block_on(run(
                    None,
                    None,
                    &config.routes[0],
                    &RequestHeader::build("GET", b"/api", None).unwrap(),
                    "req-1",
                    None,
                    &Deadline::none(),
                ));
            assert!(run.outcome.is_none() && run.stop.is_none() && run.stage.is_none());
            assert!(run.mutations.is_empty() && run.calls.is_empty());
        }

        #[test]
        fn an_entry_no_set_serves_fails_closed_without_naming_a_binding() {
            let config = config(
                &[&nowhere()],
                vec![entry("py-a", 0, "x-a", "open", false)],
                &[],
                &["py-a"],
                None,
                |_| {},
            );
            let run = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap()
                .block_on(run(
                    None,
                    None,
                    &config.routes[0],
                    &RequestHeader::build("GET", b"/api", None).unwrap(),
                    "req-1",
                    None,
                    &Deadline::none(),
                ));
            assert_eq!(error_stop(&run), Some((500, "plugin_failed")));
            assert_eq!(
                run.outcome,
                Some(PluginOutcome::Failed {
                    code: "plugin_failed"
                })
            );
            assert!(run.plugin_id.is_none() && run.plugin_error.is_none());
            assert!(run.stage.is_none(), "no Python entry was served");
        }

        #[test]
        fn a_lua_only_route_has_no_stage_and_no_python_calls() {
            let root = Root::new("lua-only");
            root.bundle("tagger", "v1");
            let config = config_with(&root, &["tagger"], 1);
            let set = PluginSet::prepare(&config, root.path()).unwrap().unwrap();
            let run = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap()
                .block_on(super::super::run(
                    Some(&set),
                    None,
                    &config.routes[0],
                    &RequestHeader::build("GET", b"/api", None).unwrap(),
                    "req-1",
                    None,
                    &Deadline::none(),
                ));
            assert_eq!(names(&run), ["x-tag"]);
            assert_eq!(run.outcome, Some(PluginOutcome::Applied));
            assert!(run.stage.is_none() && run.calls.is_empty() && run.stop.is_none());
        }

        #[test]
        fn a_fail_open_entry_with_no_server_is_bypassed_as_unavailable() {
            let rig = Rig::new(
                config(
                    &[&nowhere()],
                    vec![entry("py-a", 0, "x-a", "open", false)],
                    &[],
                    &["py-a"],
                    None,
                    |_| {},
                ),
                None,
            );
            let run = rig.go();
            assert!(run.stop.is_none() && run.mutations.is_empty());
            assert_eq!(
                run.outcome,
                Some(PluginOutcome::Bypassed {
                    code: "plugin_unavailable"
                })
            );
            assert_eq!(run.plugin_id.as_deref(), Some("py-a"));
            assert_eq!(run.plugin_error, Some(PluginError::Unavailable));
            // Refused without a connection: no call was made, so none is observed.
            assert!(called(&run).is_empty());
            assert!(run.stage.is_some());
        }

        #[test]
        fn a_lua_failure_after_a_bypass_does_not_name_the_bypassed_entry() {
            let root = Root::new("lua-after-bypass");
            root.broken("broken");
            let rig = Rig::new(
                config(
                    &[&nowhere()],
                    vec![entry("py-a", 0, "x-a", "open", false)],
                    &["broken"],
                    &["py-a", "broken"],
                    Some(&root),
                    |_| {},
                ),
                Some(&root),
            );
            let run = rig.go();
            assert_eq!(error_stop(&run), Some((500, "plugin_failed")));
            assert_eq!(
                run.outcome,
                Some(PluginOutcome::Failed {
                    code: "plugin_failed"
                })
            );
            assert!(run.plugin_id.is_none() && run.plugin_error.is_none());
            // The bypassed entry had no connection: no call to observe.
            assert!(called(&run).is_empty());
            assert!(run.stage.is_some(), "the route binds a Python plugin");
        }

        #[test]
        fn a_lua_failure_before_the_python_entry_still_reports_the_stage() {
            let root = Root::new("lua-before");
            root.broken("broken");
            let rig = Rig::new(
                config(
                    &[&nowhere()],
                    vec![entry("py-a", 0, "x-a", "open", false)],
                    &["broken"],
                    &["broken", "py-a"],
                    Some(&root),
                    |_| {},
                ),
                Some(&root),
            );
            let run = rig.go();
            assert_eq!(error_stop(&run), Some((500, "plugin_failed")));
            assert!(run.calls.is_empty(), "the Python entry never ran");
            assert!(run.stage.is_some(), "the route still binds a Python plugin");
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn python_and_lua_entries_run_in_plugin_ids_order() {
            let root = Root::new("order");
            root.bundle("tagger", "v1");
            let (mut a, mut b) = (Server::start(), Server::start());
            a.set(X_A);
            b.set(X_B);
            let entries = vec![
                entry("py-a", 0, "x-a", "closed", false),
                entry("py-b", 1, "x-b", "closed", false),
            ];
            let cases: [([&str; 3], [&str; 3], [&str; 2]); 3] = [
                (
                    ["py-a", "tagger", "py-b"],
                    ["x-a", "x-tag", "x-b"],
                    ["py-a", "py-b"],
                ),
                (
                    ["py-b", "tagger", "py-a"],
                    ["x-b", "x-tag", "x-a"],
                    ["py-b", "py-a"],
                ),
                (
                    ["tagger", "py-b", "py-a"],
                    ["x-tag", "x-b", "x-a"],
                    ["py-b", "py-a"],
                ),
            ];
            for (ids, mutations, python) in cases {
                let rig = Rig::new(
                    config(
                        &[a.path(), b.path()],
                        entries.clone(),
                        &["tagger"],
                        &ids,
                        Some(&root),
                        |_| {},
                    ),
                    Some(&root),
                );
                let run = rig.go();
                assert_eq!(names(&run), mutations, "{ids:?}");
                assert_eq!(called(&run), python, "{ids:?}");
                assert!(run.stop.is_none() && run.plugin_id.is_none());
                assert!(run.plugin_error.is_none());
                assert_eq!(run.outcome, Some(PluginOutcome::Applied));
                assert_stage_covers_calls(&run);
            }
        }

        /// What a server answers for each failure the table of spec 11.1
        /// names, as stdin commands, with the client answer and `plugin_error`.
        #[allow(clippy::type_complexity)]
        fn failures() -> Vec<(&'static [&'static str], u16, &'static str, PluginError)> {
            vec![
                (
                    &["mode status INTERNAL"],
                    500,
                    "plugin_failed",
                    PluginError::GrpcInternal,
                ),
                (
                    &["mode exhausted"],
                    503,
                    "plugin_overloaded",
                    PluginError::Overloaded,
                ),
                (
                    &["mode slow 1000"],
                    503,
                    "plugin_timeout",
                    PluginError::Timeout,
                ),
                (
                    &["mode empty"],
                    500,
                    "plugin_failed",
                    PluginError::EmptyResponse,
                ),
                (
                    &[r#"mutate [{"op":"set","name":"x-other","values":["1"]}]"#],
                    500,
                    "plugin_failed",
                    PluginError::NotOwned,
                ),
                (
                    &[r#"mutate [{"op":"set","name":"host","values":["1"]}]"#],
                    500,
                    "plugin_failed",
                    PluginError::ProtectedHeader,
                ),
                (
                    &[r#"reject {"status":403,"body":"no"}"#],
                    500,
                    "plugin_failed",
                    PluginError::InvalidReject,
                ),
            ]
        }

        fn failing_run(mode: &str) -> (Server, Server, Server, Rig) {
            let (mut a, b, mut c) = (Server::start(), Server::start(), Server::start());
            a.set(X_A);
            c.set(X_C);
            let rig = Rig::new(
                config(
                    &[a.path(), b.path(), c.path()],
                    vec![
                        entry("py-a", 0, "x-a", "closed", false),
                        entry("py-b", 1, "x-b", mode, false),
                        entry("py-c", 2, "x-c", "closed", false),
                    ],
                    &[],
                    &["py-a", "py-b", "py-c"],
                    None,
                    // Out of the way of the circuit: only the answers matter.
                    |doc| {
                        for server in doc["spec"]["plugin_servers"].as_array_mut().unwrap() {
                            server["circuit"]["failure_threshold"] = json!(100);
                        }
                    },
                ),
                None,
            );
            (a, b, c, rig)
        }

        fn reset(server: &mut Server) {
            server.say("mode ok");
            server.say("mutate []");
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn a_fail_closed_failure_answers_with_its_code_and_stops_the_run() {
            let (_a, mut b, c, rig) = failing_run("closed");
            for (commands, status, code, error) in failures() {
                reset(&mut b);
                for command in commands {
                    b.say(command);
                }
                c.forget();
                let run = rig.go();
                let label = format!("{commands:?}");
                assert_eq!(error_stop(&run), Some((status, code)), "{label}");
                let outcome = if code == "plugin_overloaded" {
                    PluginOutcome::Overloaded
                } else {
                    PluginOutcome::Failed { code }
                };
                assert_eq!(run.outcome, Some(outcome), "{label}");
                assert_eq!(run.plugin_id.as_deref(), Some("py-b"), "{label}");
                assert_eq!(run.plugin_error, Some(error), "{label}");
                assert_eq!(called(&run), ["py-a", "py-b"], "{label}");
                assert_stage_covers_calls(&run);
                assert!(
                    c.saw("execute", 150).is_none(),
                    "{label}: the next entry ran"
                );
            }
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn a_fail_open_failure_is_bypassed_and_the_run_goes_on() {
            let (_a, mut b, _c, rig) = failing_run("open");
            for (commands, _, code, error) in failures() {
                reset(&mut b);
                for command in commands {
                    b.say(command);
                }
                let run = rig.go();
                let label = format!("{commands:?}");
                assert!(run.stop.is_none(), "{label}");
                assert_eq!(
                    run.outcome,
                    Some(PluginOutcome::Bypassed { code }),
                    "{label}"
                );
                assert_eq!(run.plugin_id.as_deref(), Some("py-b"), "{label}");
                assert_eq!(run.plugin_error, Some(error), "{label}");
                // The neighbours applied, the failing one contributed nothing.
                assert_eq!(names(&run), ["x-a", "x-c"], "{label}");
                assert_eq!(called(&run), ["py-a", "py-b", "py-c"], "{label}");
            }
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn the_first_bypass_names_the_request_and_a_later_failure_replaces_it() {
            let (mut a, mut b, mut c) = (Server::start(), Server::start(), Server::start());
            a.say("mode status INTERNAL");
            b.say("mode exhausted");
            c.say("mode status UNKNOWN");
            let entries = |third: &str| {
                vec![
                    entry("py-a", 0, "x-a", "open", false),
                    entry("py-b", 1, "x-b", "open", false),
                    entry("py-c", 2, "x-c", third, false),
                ]
            };
            let paths = [a.path(), b.path(), c.path()];
            let ids = ["py-a", "py-b", "py-c"];
            let open = Rig::new(
                config(&paths, entries("open"), &[], &ids, None, |_| {}),
                None,
            );
            let run = open.go();
            assert!(run.stop.is_none());
            assert_eq!(
                run.outcome,
                Some(PluginOutcome::Bypassed {
                    code: "plugin_failed"
                })
            );
            assert_eq!(run.plugin_id.as_deref(), Some("py-a"));
            assert_eq!(run.plugin_error, Some(PluginError::GrpcInternal));
            assert_eq!(called(&run), ids);

            let closed = Rig::new(
                config(&paths, entries("closed"), &[], &ids, None, |_| {}),
                None,
            );
            let run = closed.go();
            assert_eq!(error_stop(&run), Some((500, "plugin_failed")));
            assert_eq!(run.plugin_id.as_deref(), Some("py-c"));
            assert_eq!(run.plugin_error, Some(PluginError::GrpcUnknown));
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn a_valid_reject_stops_the_run_and_drops_an_earlier_bypass() {
            let (mut a, mut b, mut c) = (Server::start(), Server::start(), Server::start());
            a.say("mode status INTERNAL");
            b.say(r#"reject {"status":403,"body":"no","headers":[["content-type","application/json"]]}"#);
            c.set(X_C);
            // A binding that may reject is fail-closed (checked at compile time).
            {
                let mode = "closed";
                let rig = Rig::new(
                    config(
                        &[a.path(), b.path(), c.path()],
                        vec![
                            entry("py-a", 0, "x-a", "open", false),
                            entry("py-b", 1, "x-b", mode, true),
                            entry("py-c", 2, "x-c", "closed", false),
                        ],
                        &[],
                        &["py-a", "py-b", "py-c"],
                        None,
                        |_| {},
                    ),
                    None,
                );
                c.forget();
                let run = rig.go();
                let Some(Stop::Reject(rejection)) = &run.stop else {
                    panic!("{mode}: expected a reject, got {:?}", run.stop)
                };
                assert_eq!(rejection.status, 403, "{mode}");
                assert_eq!(rejection.body, b"no", "{mode}");
                assert_eq!(
                    rejection.headers,
                    [("content-type", "application/json".to_string())],
                    "{mode}"
                );
                assert_eq!(run.outcome, Some(PluginOutcome::Rejected), "{mode}");
                assert_eq!(run.plugin_id.as_deref(), Some("py-b"), "{mode}");
                // The earlier bypass of py-a is not reported with a reject.
                assert!(run.plugin_error.is_none(), "{mode}");
                assert_eq!(called(&run), ["py-a", "py-b"], "{mode}");
                assert!(
                    c.saw("execute", 150).is_none(),
                    "{mode}: the next entry ran"
                );
            }
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn nothing_of_a_refused_answer_is_applied() {
            let mut a = Server::start();
            // The first mutation is valid, the second is not owned.
            a.set(
                r#"[{"op":"set","name":"x-a","values":["1"]},
                    {"op":"set","name":"x-zz","values":["1"]}]"#
                    .replace('\n', "")
                    .as_str(),
            );
            for mode in ["closed", "open"] {
                let rig = Rig::new(
                    config(
                        &[a.path()],
                        vec![entry("py-a", 0, "x-a", mode, false)],
                        &[],
                        &["py-a"],
                        None,
                        |_| {},
                    ),
                    None,
                );
                let run = rig.go();
                assert!(run.mutations.is_empty(), "{mode}");
                assert_eq!(run.plugin_error, Some(PluginError::NotOwned), "{mode}");
            }
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn the_route_time_left_reaches_the_call() {
            let mut a = Server::start();
            a.set(X_A);
            let rig = Rig::new(
                config(
                    &[a.path()],
                    vec![entry("py-a", 0, "x-a", "closed", false)],
                    &[],
                    &["py-a"],
                    None,
                    |_| {},
                ),
                None,
            );
            rig.go();
            let free = a.saw("execute", 2000).unwrap();
            assert_eq!(free["remaining_timeout_ms"], 199);
            let run = rig.go_with("/api/x", &[], &Deadline::start(Instant::now(), 60));
            assert_eq!(names(&run), ["x-a"]);
            let capped = a.saw("execute", 2000).unwrap();
            let told = capped["remaining_timeout_ms"].as_u64().unwrap();
            assert!(told <= 59, "the plugin was told {told} ms");
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn a_spent_route_times_out_without_asking_the_server_or_the_circuit() {
            let mut a = Server::start();
            a.set(X_A);
            let rig = Rig::new(
                config(
                    &[a.path()],
                    vec![entry("py-a", 0, "x-a", "closed", false)],
                    &[],
                    &["py-a"],
                    None,
                    |_| {},
                ),
                None,
            );
            let spent = Deadline::start(Instant::now() - Duration::from_secs(1), 1);
            a.forget();
            // More often than the circuit's threshold of 5.
            for _ in 0..8 {
                let run = rig.go_with("/api/x", &[], &spent);
                assert_eq!(error_stop(&run), Some((503, "plugin_timeout")));
                assert_eq!(
                    run.outcome,
                    Some(PluginOutcome::Failed {
                        code: "plugin_timeout"
                    })
                );
                assert_eq!(run.plugin_error, Some(PluginError::Timeout));
            }
            assert!(a.saw("execute", 200).is_none(), "nothing was sent");
            assert_eq!(rig.circuit(0), (State::Closed, 0));
            let run = rig.go();
            assert_eq!(names(&run), ["x-a"], "the server is still used");
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn a_spent_route_is_bypassed_by_a_fail_open_entry_and_the_circuit_stays_untouched() {
            let mut a = Server::start();
            a.set(X_A);
            let rig = Rig::new(
                config(
                    &[a.path()],
                    vec![entry("py-a", 0, "x-a", "open", false)],
                    &[],
                    &["py-a"],
                    None,
                    |_| {},
                ),
                None,
            );
            let spent = Deadline::start(Instant::now() - Duration::from_secs(1), 1);
            a.forget();
            // More often than the circuit's threshold of 5.
            for _ in 0..8 {
                let run = rig.go_with("/api/x", &[], &spent);
                assert!(run.stop.is_none(), "a bypass lets the request go on");
                assert!(run.mutations.is_empty());
                assert_eq!(
                    run.outcome,
                    Some(PluginOutcome::Bypassed {
                        code: "plugin_timeout"
                    })
                );
                assert_eq!(run.plugin_id.as_deref(), Some("py-a"));
                assert_eq!(run.plugin_error, Some(PluginError::Timeout));
            }
            assert!(a.saw("execute", 200).is_none(), "nothing was sent");
            assert_eq!(rig.circuit(0), (State::Closed, 0));
            let run = rig.go();
            assert_eq!(names(&run), ["x-a"], "the server is still used");
            assert_eq!(run.outcome, Some(PluginOutcome::Applied));
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn an_open_circuit_bypasses_a_fail_open_entry_without_calling_the_server() {
            let mut a = Server::start();
            let rig = Rig::new(
                config(
                    &[a.path()],
                    vec![entry("py-a", 0, "x-a", "open", false)],
                    &[],
                    &["py-a"],
                    None,
                    |doc| {
                        doc["spec"]["plugin_servers"][0]["circuit"]["failure_threshold"] = json!(2)
                    },
                ),
                None,
            );
            a.say("mode status INTERNAL");
            for _ in 0..2 {
                let run = rig.go();
                assert_eq!(run.plugin_error, Some(PluginError::GrpcInternal));
            }
            assert_eq!(rig.circuit(0), (State::Open, 1));
            a.forget();
            for _ in 0..3 {
                let run = rig.go();
                assert!(run.stop.is_none(), "a bypass lets the request go on");
                assert_eq!(
                    run.outcome,
                    Some(PluginOutcome::Bypassed {
                        code: "plugin_unavailable"
                    })
                );
                assert_eq!(run.plugin_id.as_deref(), Some("py-a"));
                assert_eq!(run.plugin_error, Some(PluginError::Unavailable));
            }
            assert!(a.saw("execute", 150).is_none(), "the server was not called");
            assert_eq!(
                rig.circuit(0),
                (State::Open, 1),
                "a refusal is not fed back"
            );
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn the_circuit_counts_each_failure_once_and_never_an_uncounted_one() {
            let mut a = Server::start();
            let rig = Rig::new(
                config(
                    &[a.path()],
                    vec![entry("py-a", 0, "x-a", "closed", false)],
                    &[],
                    &["py-a"],
                    None,
                    |doc| {
                        doc["spec"]["plugin_servers"][0]["circuit"]["failure_threshold"] = json!(2)
                    },
                ),
                None,
            );
            // Invalid output and an overloaded server say nothing about the
            // server's health.
            a.say(r#"mutate [{"op":"set","name":"x-other","values":["1"]}]"#);
            for _ in 0..6 {
                assert_eq!(rig.go().plugin_error, Some(PluginError::NotOwned));
            }
            a.say("mode exhausted");
            for _ in 0..6 {
                assert_eq!(rig.go().plugin_error, Some(PluginError::Overloaded));
            }
            assert_eq!(rig.circuit(0), (State::Closed, 0));
            // A counted failure counts once: threshold 2 is not reached by one.
            a.say("mode status INTERNAL");
            assert_eq!(rig.go().plugin_error, Some(PluginError::GrpcInternal));
            assert_eq!(rig.circuit(0), (State::Closed, 0));
            assert_eq!(rig.go().plugin_error, Some(PluginError::GrpcInternal));
            assert_eq!(rig.circuit(0), (State::Open, 1));
            // An open circuit refuses at once, and the refusal is not fed back.
            a.forget();
            let run = rig.go();
            assert_eq!(error_stop(&run), Some((503, "plugin_unavailable")));
            assert_eq!(run.plugin_error, Some(PluginError::Unavailable));
            assert!(a.saw("execute", 150).is_none());
            assert_eq!(rig.circuit(0).1, 1);
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn an_invalid_answer_between_counted_failures_leaves_the_count_alone() {
            let mut a = Server::start();
            let rig = Rig::new(
                config(
                    &[a.path()],
                    vec![entry("py-a", 0, "x-a", "closed", false)],
                    &[],
                    &["py-a"],
                    None,
                    |doc| {
                        doc["spec"]["plugin_servers"][0]["circuit"]["failure_threshold"] = json!(2)
                    },
                ),
                None,
            );
            a.say("mode status INTERNAL");
            assert_eq!(rig.go().plugin_error, Some(PluginError::GrpcInternal));
            a.say("mode ok");
            a.say(r#"mutate [{"op":"set","name":"x-other","values":["1"]}]"#);
            assert_eq!(rig.go().plugin_error, Some(PluginError::NotOwned));
            a.say("mode empty");
            assert_eq!(rig.go().plugin_error, Some(PluginError::EmptyResponse));
            assert_eq!(rig.circuit(0), (State::Closed, 0));
            a.say("mode status INTERNAL");
            assert_eq!(rig.go().plugin_error, Some(PluginError::GrpcInternal));
            assert_eq!(rig.circuit(0), (State::Open, 1));
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn a_refusal_made_without_a_call_is_not_a_python_call_record() {
            let mut a = Server::start();
            a.set(X_A);
            let rig = Rig::new(
                config(
                    &[a.path()],
                    vec![entry("py-a", 0, "x-a", "closed", false)],
                    &[],
                    &["py-a"],
                    None,
                    |doc| {
                        doc["spec"]["plugin_servers"][0]["circuit"]["failure_threshold"] = json!(1)
                    },
                ),
                None,
            );
            // A call that reached the server is recorded.
            let run = rig.go();
            assert_eq!(called(&run), ["py-a"]);
            // A route with no time left is refused without I/O.
            let spent = Deadline::start(Instant::now() - Duration::from_secs(1), 1);
            let run = rig.go_with("/api/x", &[], &spent);
            assert!(run.stop.is_some() && run.calls.is_empty());
            // So is an open circuit.
            a.say("mode status INTERNAL");
            assert_eq!(called(&rig.go()), ["py-a"]);
            assert_eq!(rig.circuit(0).0, State::Open);
            let run = rig.go();
            assert_eq!(run.plugin_error, Some(PluginError::Unavailable));
            assert!(run.calls.is_empty(), "no call was made");
            assert!(run.stage.is_some(), "the row still took time");
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn a_request_too_large_to_send_is_refused_before_any_call() {
            let mut a = Server::start();
            a.set(X_A);
            for mode in ["closed", "open"] {
                let rig = Rig::new(
                    config(
                        &[a.path()],
                        vec![entry("py-a", 0, "x-a", mode, false)],
                        &[],
                        &["py-a"],
                        None,
                        |_| {},
                    ),
                    None,
                );
                a.forget();
                let run = rig.go_with(&format!("/{}", "a".repeat(5000)), &[], &Deadline::none());
                assert_eq!(run.plugin_error, Some(PluginError::InputTooLarge), "{mode}");
                assert_eq!(run.plugin_id.as_deref(), Some("py-a"), "{mode}");
                assert!(run.calls.is_empty(), "{mode}: no call was made");
                assert!(run.stage.is_some(), "{mode}");
                assert!(a.saw("execute", 150).is_none(), "{mode}");
                match mode {
                    "closed" => assert_eq!(error_stop(&run), Some((500, "plugin_failed"))),
                    _ => assert!(matches!(
                        run.outcome,
                        Some(PluginOutcome::Bypassed {
                            code: "plugin_failed"
                        })
                    )),
                }
            }
        }

        #[test]
        #[ignore = "needs ZAAF_INTEROP_PYTHON"]
        fn only_the_bindings_input_headers_are_sent() {
            let mut a = Server::start();
            a.set(X_A);
            let rig = Rig::new(
                config(
                    &[a.path()],
                    vec![entry("py-a", 0, "x-a", "closed", false)],
                    &[],
                    &["py-a"],
                    None,
                    |_| {},
                ),
                None,
            );
            let headers = [
                ("x-user", "42"),
                ("authorization", "Bearer secret"),
                ("x-other", "1"),
            ];
            rig.go_with("/api/x", &headers, &Deadline::none());
            let event = a.saw("execute", 2000).unwrap();
            assert_eq!(event["headers"], json!({ "x-user": ["42"] }));
            assert_eq!(event["path"], "/api/x");
            assert_eq!(event["route_id"], rig.config.routes[0].id);
            assert_eq!(event["request_id"], "req-1");
        }
    }
}

#[cfg(test)]
mod python_tests {
    use gateway_config::FailureMode;

    use super::*;

    fn rejection() -> Rejection {
        Rejection {
            status: 403,
            body: b"no".to_vec(),
            headers: Vec::new(),
        }
    }

    #[test]
    fn a_fail_closed_failure_stops_and_a_fail_open_one_is_bypassed() {
        let e = CallError::TIMEOUT;
        assert!(matches!(settle(FailureMode::Closed, Err(e)), Settled::Failed(x) if x == e));
        assert!(matches!(settle(FailureMode::Open, Err(e)), Settled::Bypassed(x) if x == e));
        let invalid = CallError::NOT_OWNED;
        assert!(
            matches!(settle(FailureMode::Open, Err(invalid)), Settled::Bypassed(x) if x == invalid)
        );
    }

    #[test]
    fn answers_are_applied_or_rejected_in_either_mode() {
        for mode in [FailureMode::Closed, FailureMode::Open] {
            assert!(matches!(
                settle(mode, Ok(Decision::Continue(Vec::new()))),
                Settled::Applied(m) if m.is_empty()
            ));
            assert!(matches!(
                settle(mode, Ok(Decision::Reject(rejection()))),
                Settled::Rejected(r) if r.status == 403
            ));
        }
    }
}
