use std::path::Path;
use std::sync::mpsc;
use std::time::Duration;

use gateway_config::{CompileContext, CompiledConfig, Problem};
use serde_json::json;

use crate::cli::{CheckArgs, CheckContext, Output};
use crate::{config_file, exit, output};

/// The whole `--probe-plugins` run, every server together (spec 7).
const PROBE_BUDGET: Duration = Duration::from_secs(5);

/// What a passing probe found.
struct Probed {
    /// Servers a route binds, all of which were handshaken.
    servers: usize,
    /// Ids of those whose handshake failed while only fail-open entries bind
    /// them: the check passes, as a start would, and says so (sorted, from
    /// the configuration).
    unverified: Vec<String>,
}

pub fn run(args: &CheckArgs, path: &Path) -> u8 {
    let context = match args.context {
        CheckContext::Standalone => CompileContext::standalone(),
        CheckContext::Kubernetes => CompileContext::kubernetes(),
    };
    let config = match config_file::load_in(path, &context) {
        Ok(config) => config,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };
    let probed = if args.probe_plugins {
        match probe(&config) {
            Ok(probed) => Some(probed),
            Err(problem) => {
                let code = probe_exit(&problem);
                output::problems(args.output, &[problem]);
                return code;
            }
        }
    } else {
        None
    };
    let spec = &config.native.spec;
    let mut warnings = unresolved_references(&spec.listeners, &spec.policies);
    warnings.extend(gateway_runtime::authorization_warnings(&config));
    warnings.extend(gateway_runtime::credential_warnings(&config));
    if spec.routes.is_empty() {
        warnings.push(gateway_runtime::no_routes_warning());
    }
    match args.output {
        Output::Json => {
            let mut body = json!({
                "valid": true,
                "validation_scope": if probed.is_some() { "static+plugin_servers" } else { "static" },
                "name": config.name,
                "counts": {
                    "listeners": spec.listeners.len(),
                    "routes": spec.routes.len(),
                    "backends": spec.backends.len(),
                    "policies": spec.policies.len(),
                    "plugins": spec.plugins.len(),
                    "plugin_servers": config.plugin_servers.len(),
                    "python_plugins": config.python_plugins.len(),
                }
            });
            if args.context == CheckContext::Kubernetes {
                body["context"] = json!("kubernetes");
            }
            if let Some(probed) = &probed {
                body["plugin_servers_probed"] = json!(probed.servers);
                body["plugin_servers_unverified"] = json!(probed.unverified.len());
                if !probed.unverified.is_empty() {
                    body["plugin_servers_unverified_ids"] = json!(probed.unverified);
                }
            }
            if !warnings.is_empty() {
                body["warnings"] = json!(
                    warnings
                        .iter()
                        .map(|w| json!({ "code": w.code, "pointer": w.pointer, "message": w.message }))
                        .collect::<Vec<_>>()
                );
            }
            output::json(&body);
        }
        Output::Text => {
            let scope = match &probed {
                Some(probed) if probed.unverified.is_empty() => {
                    format!("static check, {} plugin server(s) probed", probed.servers)
                }
                Some(probed) => format!(
                    "static check, {} plugin server(s) probed, {} unverified ({}; see stderr)",
                    probed.servers,
                    probed.unverified.len(),
                    probed.unverified.join(", ")
                ),
                None => "static check".to_string(),
            };
            let mut line = format!(
                "configuration `{}` is valid ({scope}): {} listener(s), {} route(s), {} backend(s), {} policy(ies), {} plugin(s)",
                config.name,
                spec.listeners.len(),
                spec.routes.len(),
                spec.backends.len(),
                spec.policies.len(),
                spec.plugins.len(),
            );
            if !config.python_plugins.is_empty() {
                line.push_str(&format!(" ({} Python)", config.python_plugins.len()));
            }
            if !config.plugin_servers.is_empty() {
                line.push_str(&format!(
                    ", {} plugin server(s)",
                    config.plugin_servers.len()
                ));
            }
            println!("{line}");
            for warning in &warnings {
                eprintln!("warning: {warning}");
            }
        }
    }
    exit::OK
}

/// Secret references cannot be resolved by `check` (it has no bundle): each
/// one is reported so an operator knows the check did not cover it.
fn unresolved_references(
    listeners: &[gateway_config::Listener],
    policies: &[gateway_config::Policy],
) -> Vec<Problem> {
    let mut warnings = Vec::new();
    for (i, listener) in listeners.iter().enumerate() {
        if let Some(tls) = &listener.tls {
            for (name, value) in [
                ("certificate_ref", &tls.certificate_ref),
                ("private_key_ref", &tls.private_key_ref),
            ] {
                if value.is_some() {
                    warnings.push(unresolved(format!("/spec/listeners/{i}/tls/{name}")));
                }
            }
        }
        if listener
            .client_auth
            .as_ref()
            .is_some_and(|auth| auth.ca_ref.is_some())
        {
            warnings.push(unresolved(format!(
                "/spec/listeners/{i}/client_auth/ca_ref"
            )));
        }
    }
    // The client credentials of an introspection policy are always references.
    for (i, policy) in policies.iter().enumerate() {
        if let gateway_config::Policy::Introspection(introspection) = policy {
            for (name, _) in introspection.secret_refs() {
                warnings.push(unresolved(format!("/spec/policies/{i}/client_auth/{name}")));
            }
        }
    }
    warnings
}

fn unresolved(pointer: String) -> Problem {
    Problem::new(
        "SECRET_REF_UNRESOLVED",
        pointer,
        "the secret is resolved when the revision is published (by the control plane, or by the controller under the kubernetes context); check does not verify it",
    )
}

/// Exit 3 for a server that cannot be reached, 1 for one that answers wrongly.
fn probe_exit(problem: &Problem) -> u8 {
    if problem.code == gateway_runtime::PLUGIN_UNAVAILABLE {
        exit::IO
    } else {
        exit::CONFIG
    }
}

/// The D7 handshake against every server a route binds (the same code a
/// start or a reload runs), then drops the clients, which closes their
/// connections. Returns the servers probed and those it could not verify.
/// Nothing else is called, and nothing a server says reaches the output: the
/// problems carry fixed text and the unverified list holds configuration ids.
fn probe(config: &CompiledConfig) -> Result<Probed, Problem> {
    let config = config.clone();
    within(PROBE_BUDGET, move || {
        let (set, _) = gateway_runtime::PythonSet::prepare(&config, None)?;
        Ok(set.map_or(
            Probed {
                servers: 0,
                unverified: Vec::new(),
            },
            |set| Probed {
                servers: set.status().len(),
                unverified: set.unverified().to_vec(),
            },
        ))
    })
}

/// Runs `work` and gives up on it after `budget`. This is a backstop:
/// `prepare` already caps every server's handshake at one second and runs
/// them together, so the probe ends in about a second whatever the number of
/// servers; the budget only matters if that bound ever fails to hold.
fn within<T: Send + 'static>(
    budget: Duration,
    work: impl FnOnce() -> Result<T, Problem> + Send + 'static,
) -> Result<T, Problem> {
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(work());
    });
    rx.recv_timeout(budget).unwrap_or_else(|_| {
        Err(Problem::new(
            gateway_runtime::PLUGIN_UNAVAILABLE,
            "/spec/plugin_servers",
            format!(
                "the plugin servers did not answer within {} seconds",
                budget.as_secs_f64()
            ),
        ))
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_probe_that_outlasts_its_budget_is_unavailable_and_returns_at_the_budget() {
        let started = std::time::Instant::now();
        let result = within(Duration::from_millis(50), || {
            std::thread::sleep(Duration::from_secs(3));
            Ok(1usize)
        });
        assert!(started.elapsed() < Duration::from_secs(2));
        let problem = result.unwrap_err();
        assert_eq!(problem.code, "PLUGIN_UNAVAILABLE");
        assert_eq!(problem.pointer, "/spec/plugin_servers");
        assert_eq!(probe_exit(&problem), exit::IO);
    }

    #[test]
    fn a_probe_inside_its_budget_returns_its_own_answer() {
        assert_eq!(within(Duration::from_secs(5), || Ok(2usize)).unwrap(), 2);
        let problem = within(Duration::from_secs(5), || -> Result<usize, Problem> {
            Err(Problem::new(
                "PLUGIN_INVALID",
                "/spec/plugins/0/plugin",
                "x",
            ))
        })
        .unwrap_err();
        assert_eq!(problem.code, "PLUGIN_INVALID");
    }

    #[test]
    fn the_exit_code_follows_the_problem_code() {
        let at = |code| Problem::new(code, "/spec", "x");
        assert_eq!(probe_exit(&at("PLUGIN_UNAVAILABLE")), 3);
        assert_eq!(probe_exit(&at("PLUGIN_INVALID")), 1);
    }
}
