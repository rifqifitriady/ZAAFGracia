use std::path::Path;
use std::sync::mpsc;
use std::time::Duration;

use gateway_config::{CompiledConfig, Problem};
use serde_json::json;

use crate::cli::{CheckArgs, Output};
use crate::{config_file, exit, output};

/// The whole `--probe-plugins` run, every server together (spec 7).
const PROBE_BUDGET: Duration = Duration::from_secs(5);

pub fn run(args: &CheckArgs, path: &Path) -> u8 {
    let config = match config_file::load(path) {
        Ok(config) => config,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };
    let probed = if args.probe_plugins {
        match probe(&config) {
            Ok(count) => Some(count),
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
            if let Some(count) = probed {
                body["plugin_servers_probed"] = json!(count);
            }
            output::json(&body);
        }
        Output::Text => {
            let scope = match probed {
                Some(count) => format!("static check, {count} plugin server(s) probed"),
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
        }
    }
    exit::OK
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
/// connections. Returns the number of servers probed. Nothing else is called,
/// and nothing a server says reaches the problem: its messages are fixed text.
fn probe(config: &CompiledConfig) -> Result<usize, Problem> {
    let config = config.clone();
    within(PROBE_BUDGET, move || {
        let (set, _) = gateway_runtime::PythonSet::prepare(&config, None)?;
        Ok(set.map_or(0, |set| set.status().len()))
    })
}

/// Runs `work` and gives up on it after `budget`: a probe that the handshake's
/// own limits did not end must still end the command.
fn within(
    budget: Duration,
    work: impl FnOnce() -> Result<usize, Problem> + Send + 'static,
) -> Result<usize, Problem> {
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
            Ok(1)
        });
        assert!(started.elapsed() < Duration::from_secs(2));
        let problem = result.unwrap_err();
        assert_eq!(problem.code, "PLUGIN_UNAVAILABLE");
        assert_eq!(problem.pointer, "/spec/plugin_servers");
        assert_eq!(probe_exit(&problem), exit::IO);
    }

    #[test]
    fn a_probe_inside_its_budget_returns_its_own_answer() {
        assert_eq!(within(Duration::from_secs(5), || Ok(2)).unwrap(), 2);
        let problem = within(Duration::from_secs(5), || {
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

    #[test]
    fn the_budget_is_five_seconds() {
        assert_eq!(PROBE_BUDGET, Duration::from_secs(5));
    }
}
