//! The Python plugin entries bound by routes, resolved once at prepare to
//! their client (never per request), with the D7 handshake and the V6b-style
//! carry-over of clients across reloads (spec §9.1, §9.6).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::sync::Arc;

use gateway_config::{CompiledConfig, CompiledPythonPlugin, FailureMode, Problem};
use serde_json::json;

use crate::capability::is_bound;
use crate::events::{Level, emit};
use crate::plugin_step::PLUGIN_UNAVAILABLE;
use crate::python_plugin::block_on;
use crate::python_plugin::client::{
    HANDSHAKE_LIMIT, PythonPluginClient, ServerStatus, VerifyError,
};
use crate::python_plugin::describe::Bound;
use crate::python_plugin::socket::Fault;

/// A bound entry resolved to its client and binding.
pub struct PythonStep {
    pub client: Arc<PythonPluginClient>,
    pub binding: Arc<CompiledPythonPlugin>,
    pub max_request_bytes: u32,
}

/// A server whose definition changed: the new generation got a new client.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PythonReset {
    pub server: String,
}

impl std::fmt::Debug for PythonSet {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let mut entries: Vec<&String> = self.steps.keys().collect();
        entries.sort();
        f.debug_struct("PythonSet")
            .field("servers", &self.order)
            .field("entries", &entries)
            .finish()
    }
}

/// Every Python entry a route binds, and the clients they use.
pub struct PythonSet {
    clients: HashMap<String, Arc<PythonPluginClient>>,
    /// Server ids in document order.
    order: Vec<String>,
    steps: HashMap<String, PythonStep>,
    /// By route index (the order of `config.routes`).
    owned: Vec<Vec<String>>,
    /// Ids of the servers whose handshake in the `prepare` that built this
    /// set failed without refusing the configuration (only fail-open entries
    /// bind them), in sorted order. A server carried over from the previous
    /// set without a new handshake is not listed.
    unverified: Vec<String>,
}

/// The index `i` of a pointer `/spec/plugins/<i>/...`.
fn spec_index(pointer: &str) -> Option<usize> {
    pointer
        .strip_prefix("/spec/plugins/")?
        .split('/')
        .next()?
        .parse()
        .ok()
}

/// True when the earlier verification of `a` still holds for `b`: everything
/// the handshake reads (the plugin and its config, the server that was asked)
/// and the failure mode, which decides whether a problem refuses the config.
/// An entry that only warned while fail-open therefore has to be verified
/// again when it becomes fail-closed. The deadline, the headers and
/// `allow_reject` are not read by the handshake.
fn same_binding(a: &CompiledPythonPlugin, b: &CompiledPythonPlugin) -> bool {
    a.id == b.id
        && a.server == b.server
        && a.plugin == b.plugin
        && a.config_json == b.config_json
        && a.failure_mode == b.failure_mode
}

fn unavailable_message(fault: Fault) -> &'static str {
    match fault {
        Fault::Unsafe => {
            "the plugin server socket failed the safety checks (symlink, world access, writable directory or wrong owner)"
        }
        Fault::Unreachable => "the plugin server socket is not reachable",
        Fault::TimedOut => "the plugin server did not answer in time",
    }
}

type Check = (
    usize,
    Arc<PythonPluginClient>,
    Vec<(usize, CompiledPythonPlugin)>,
);

/// Runs the handshakes of all servers at once, each within its own 1 s.
fn handshakes(checks: Vec<Check>) -> Vec<(usize, Result<(), VerifyError>)> {
    if checks.is_empty() {
        return Vec::new();
    }
    block_on(async move {
        let mut set = tokio::task::JoinSet::new();
        for (server_index, client, entries) in checks {
            set.spawn(async move {
                let bound: Vec<Bound<'_>> = entries
                    .iter()
                    .map(|(spec_index, binding)| Bound {
                        spec_index: *spec_index,
                        binding,
                    })
                    .collect();
                (server_index, client.verify(&bound, HANDSHAKE_LIMIT).await)
            });
        }
        let mut out = Vec::new();
        while let Some(done) = set.join_next().await {
            out.push(done.expect("a handshake task does not panic"));
        }
        out.sort_by_key(|(server_index, _)| *server_index);
        out
    })
}

fn warn_unverified(server: &str, code: &str, pointer: &str) {
    emit(
        Level::Warn,
        "plugin_server_unverified",
        json!({ "server": server, "code": code, "pointer": pointer }),
    );
}

impl PythonSet {
    /// Resolves, starts and verifies the clients of the bound Python entries.
    /// A client is reused from `previous` when its server definition is equal;
    /// the handshake runs only for a new client or a changed binding (D7).
    pub fn prepare(
        config: &CompiledConfig,
        previous: Option<&PythonSet>,
    ) -> Result<(Option<Self>, Vec<PythonReset>), Problem> {
        let mut by_server: BTreeMap<usize, Vec<(usize, &CompiledPythonPlugin)>> = BTreeMap::new();
        let mut closed: HashSet<usize> = HashSet::new();
        for (i, plugin) in config.native.spec.plugins.iter().enumerate() {
            if plugin.as_python().is_none() || !is_bound(config, plugin.id()) {
                continue;
            }
            if let Some(binding) = config.python_plugin(plugin.id()) {
                by_server
                    .entry(binding.server_index)
                    .or_default()
                    .push((i, binding));
                if binding.failure_mode == FailureMode::Closed {
                    closed.insert(i);
                }
            }
        }
        if by_server.is_empty() {
            return Ok((None, Vec::new()));
        }

        let mut clients: HashMap<String, Arc<PythonPluginClient>> = HashMap::new();
        let mut resets = Vec::new();
        let mut checks: Vec<Check> = Vec::new();
        for (&server_index, entries) in &by_server {
            let def = &config.plugin_servers[server_index];
            let old = previous.and_then(|p| p.clients.get(&def.id));
            let (client, fresh) = match old {
                Some(old) if old.definition() == def => (Arc::clone(old), false),
                Some(_) => {
                    resets.push(PythonReset {
                        server: def.id.clone(),
                    });
                    (Arc::new(PythonPluginClient::start(def.clone())), true)
                }
                None => (Arc::new(PythonPluginClient::start(def.clone())), true),
            };
            let changed = fresh
                || entries.iter().any(|(_, binding)| {
                    !previous.is_some_and(|p| {
                        p.steps
                            .get(&binding.id)
                            .is_some_and(|step| same_binding(&step.binding, binding))
                    })
                });
            if changed {
                checks.push((
                    server_index,
                    Arc::clone(&client),
                    entries.iter().map(|(i, b)| (*i, (*b).clone())).collect(),
                ));
            }
            clients.insert(def.id.clone(), client);
        }

        let mut unverified: BTreeSet<String> = BTreeSet::new();
        for (server_index, result) in handshakes(checks) {
            let id = &config.plugin_servers[server_index].id;
            match result {
                Ok(()) => {}
                Err(VerifyError::Unavailable(fault)) => {
                    let fatal = by_server[&server_index]
                        .iter()
                        .any(|(i, _)| closed.contains(i));
                    let pointer = format!("/spec/plugin_servers/{server_index}/socket_path");
                    if fatal {
                        return Err(Problem::new(
                            PLUGIN_UNAVAILABLE,
                            pointer,
                            unavailable_message(fault),
                        ));
                    }
                    warn_unverified(id, PLUGIN_UNAVAILABLE, &pointer);
                    unverified.insert(id.clone());
                }
                Err(VerifyError::Invalid(problems)) => {
                    let (fatal, soft) = Self::classify(problems, &closed);
                    for p in &soft {
                        warn_unverified(id, p.code, &p.pointer);
                    }
                    if !soft.is_empty() {
                        unverified.insert(id.clone());
                    }
                    if let Some(problem) = fatal {
                        return Err(problem);
                    }
                }
            }
        }

        let mut steps = HashMap::new();
        for entries in by_server.values() {
            for (_, binding) in entries {
                let client = &clients[&binding.server];
                steps.insert(
                    binding.id.clone(),
                    PythonStep {
                        client: Arc::clone(client),
                        binding: Arc::new((*binding).clone()),
                        max_request_bytes: client.definition().max_request_bytes,
                    },
                );
            }
        }
        let owned = config
            .routes
            .iter()
            .map(|route| {
                let mut names: Vec<String> = Vec::new();
                for id in &route.plugin_ids {
                    for name in steps
                        .get(id)
                        .map_or(&[][..], |s| &s.binding.owned_headers[..])
                    {
                        if !names.contains(name) {
                            names.push(name.clone());
                        }
                    }
                }
                names
            })
            .collect();
        let order = config
            .plugin_servers
            .iter()
            .filter(|s| clients.contains_key(&s.id))
            .map(|s| s.id.clone())
            .collect();
        Ok((
            Some(Self {
                clients,
                order,
                steps,
                owned,
                unverified: unverified.into_iter().collect(),
            }),
            resets,
        ))
    }

    /// Splits handshake problems into the first one about a fail-closed entry
    /// (which refuses the config) and the rest (which only warn).
    pub(crate) fn classify(
        problems: Vec<Problem>,
        closed: &HashSet<usize>,
    ) -> (Option<Problem>, Vec<Problem>) {
        let mut fatal = None;
        let mut soft = Vec::new();
        for problem in problems {
            let is_closed = match spec_index(&problem.pointer) {
                Some(i) => closed.contains(&i),
                None => true,
            };
            if is_closed && fatal.is_none() {
                fatal = Some(problem);
            } else {
                soft.push(problem);
            }
        }
        (fatal, soft)
    }

    /// The step of a bound entry, by `plugins[].id`.
    pub fn step(&self, plugin_id: &str) -> Option<&PythonStep> {
        self.steps.get(plugin_id)
    }

    /// Headers owned by the route's Python entries (stripped from the
    /// client's request, spec §10).
    pub fn owned_headers(&self, route_index: usize) -> &[String] {
        self.owned.get(route_index).map_or(&[], Vec::as_slice)
    }

    /// Ids of the servers the handshake of `prepare` could not verify while
    /// only fail-open entries bind them (each also logged one
    /// `plugin_server_unverified` warning). Sorted; configuration ids only.
    pub fn unverified(&self) -> &[String] {
        &self.unverified
    }

    /// One row per server, for `/v1/status` and the metrics.
    pub fn status(&self) -> Vec<ServerStatus> {
        self.order
            .iter()
            .map(|id| self.clients[id].status())
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use gateway_config::{CompileContext, compile_config, parse_config};
    use serde_json::{Value, json};

    use super::*;
    use crate::plugin_step::PLUGIN_INVALID;

    /// `gateway-python.json` with the server socket pointing nowhere.
    fn config(tweak: impl FnOnce(&mut Value)) -> CompiledConfig {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-python.json"
        );
        let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["plugin_servers"][0]["socket_path"] =
            json!("/tmp/zaaf-python-set-test/absent.sock");
        tweak(&mut doc);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    #[test]
    fn a_config_without_a_bound_python_entry_has_no_set() {
        let unbound = config(|doc| doc["spec"]["routes"][0]["plugin_ids"] = json!([]));
        let (set, resets) = PythonSet::prepare(&unbound, None).unwrap();
        assert!(set.is_none() && resets.is_empty());
    }

    #[test]
    fn an_unreachable_socket_refuses_when_a_fail_closed_entry_is_bound() {
        let both = config(|_| {});
        let problem = PythonSet::prepare(&both, None).expect_err("refused");
        assert_eq!(problem.code, PLUGIN_UNAVAILABLE);
        assert_eq!(problem.pointer, "/spec/plugin_servers/0/socket_path");
        assert!(!problem.message.contains("absent.sock"));
    }

    #[test]
    fn an_unreachable_socket_only_warns_when_every_bound_entry_is_fail_open() {
        let open_only =
            config(|doc| doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]));
        let (set, _) = PythonSet::prepare(&open_only, None).unwrap();
        let set = set.expect("a set");
        assert!(set.step("tier-enrich").is_some());
        // The unbound entry is not loaded.
        assert!(set.step("add-gateway-header").is_none());
        assert_eq!(set.owned_headers(0), ["x-tier".to_string()]);
        assert_eq!(set.status().len(), 1);
        assert_eq!(set.status()[0].id, "enrich");
        assert_eq!(set.unverified(), ["enrich".to_string()]);
    }

    #[test]
    fn the_owned_headers_of_a_route_are_the_union_of_its_python_entries() {
        let both_open = config(|doc| {
            doc["spec"]["plugins"][0]["failure_mode"] = json!("open");
        });
        let (set, _) = PythonSet::prepare(&both_open, None).unwrap();
        let set = set.unwrap();
        assert_eq!(
            set.owned_headers(0),
            ["x-gateway".to_string(), "x-tier".to_string()]
        );
        assert!(set.owned_headers(99).is_empty());
    }

    #[test]
    fn a_soft_failed_entry_made_fail_closed_is_verified_again_on_a_carried_server() {
        // Nobody listens: the fail-open entry only warns.
        let open = config(|doc| doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]));
        let (first, _) = PythonSet::prepare(&open, None).unwrap();
        let first = first.expect("a set");
        // Same server, same binding, but the entry is now fail-closed.
        let closed = config(|doc| {
            doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]);
            doc["spec"]["plugins"][1]["failure_mode"] = json!("closed");
        });
        let problem = PythonSet::prepare(&closed, Some(&first)).expect_err("refused");
        assert_eq!(problem.code, PLUGIN_UNAVAILABLE);
    }

    #[test]
    fn the_status_lists_the_servers_in_document_order() {
        let two = config(|doc| {
            let mut second = doc["spec"]["plugin_servers"][0].clone();
            second["id"] = json!("alpha");
            second["socket_path"] = json!("/tmp/zaaf-python-set-test/alpha.sock");
            doc["spec"]["plugin_servers"]
                .as_array_mut()
                .unwrap()
                .push(second);
            let mut entry = doc["spec"]["plugins"][1].clone();
            entry["id"] = json!("alpha-tier");
            entry["server"] = json!("alpha");
            entry["owned_headers"] = json!(["x-alpha"]);
            doc["spec"]["plugins"].as_array_mut().unwrap().push(entry);
            doc["spec"]["plugins"][0]["failure_mode"] = json!("open");
            doc["spec"]["routes"][0]["plugin_ids"] = json!(["add-gateway-header", "alpha-tier"]);
        });
        let (set, _) = PythonSet::prepare(&two, None).unwrap();
        let set = set.unwrap();
        let ids: Vec<String> = set.status().into_iter().map(|s| s.id).collect();
        assert_eq!(ids, ["enrich", "alpha"]);
        // Both are absent and only fail-open entries bind them: both are
        // unverified, listed sorted rather than in document order.
        assert_eq!(
            set.unverified(),
            ["alpha".to_string(), "enrich".to_string()]
        );
    }

    #[test]
    fn a_binding_is_the_same_only_when_what_the_handshake_checks_is_the_same() {
        let compiled = config(|_| {});
        let base = compiled
            .python_plugin("add-gateway-header")
            .unwrap()
            .clone();
        assert!(same_binding(&base, &base.clone()));
        let mut other = base.clone();
        other.config_json = br#"{"value":"other"}"#.to_vec();
        assert!(!same_binding(&base, &other));
        let mut other = base.clone();
        other.plugin = "another".into();
        assert!(!same_binding(&base, &other));
        // The entry moved to another server: that server was never asked.
        let mut other = base.clone();
        other.server = "elsewhere".into();
        assert!(!same_binding(&base, &other));
        // A fail-open entry may have only warned; closed, it must pass.
        let mut other = base.clone();
        other.failure_mode = FailureMode::Open;
        assert!(!same_binding(&base, &other));
        // Settings the handshake does not read do not need a new one.
        let mut other = base.clone();
        other.deadline_ms += 1;
        other.allow_reject = !other.allow_reject;
        other.owned_headers.push("x-more".into());
        assert!(same_binding(&base, &other));
    }

    #[test]
    fn only_problems_about_fail_closed_entries_are_fatal() {
        let closed: HashSet<usize> = [3].into_iter().collect();
        let problems = vec![
            Problem::new(PLUGIN_INVALID, "/spec/plugins/5/plugin", "open one"),
            Problem::new(PLUGIN_INVALID, "/spec/plugins/3/config", "closed one"),
            Problem::new(PLUGIN_INVALID, "/spec/plugins/3/plugin", "second closed"),
        ];
        let (fatal, soft) = PythonSet::classify(problems, &closed);
        assert_eq!(fatal.unwrap().message, "closed one");
        assert_eq!(soft.len(), 2);
        // A problem that points at no entry cannot be shown harmless.
        let (fatal, soft) = PythonSet::classify(
            vec![Problem::new(PLUGIN_INVALID, "/spec", "unplaced")],
            &closed,
        );
        assert!(fatal.is_some() && soft.is_empty());
        let (none, soft) = PythonSet::classify(
            vec![Problem::new(PLUGIN_INVALID, "/spec/plugins/5/plugin", "x")],
            &closed,
        );
        assert!(none.is_none() && soft.len() == 1);
    }
}
