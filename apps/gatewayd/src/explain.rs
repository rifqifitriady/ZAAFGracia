use gateway_config::{PreflightDecision, Problem, RequestMeta, select_preflight, select_route};
use serde_json::{Value, json};

use crate::cli::{ExplainArgs, Output};
use crate::{config_file, exit, output};

pub const INVALID_REQUEST: &str = "INVALID_REQUEST";
pub const UNKNOWN_LISTENER: &str = "UNKNOWN_LISTENER";

pub fn run(args: &ExplainArgs) -> u8 {
    let config = match config_file::load(&args.config) {
        Ok(config) => config,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };
    let request = match build_request(args) {
        Ok(request) => request,
        Err(problem) => {
            output::problems(args.output, &[problem]);
            return exit::USAGE;
        }
    };
    if let Some(listener) = &args.listener
        && !config.listeners.iter().any(|l| &l.id == listener)
    {
        let problem = Problem::new(UNKNOWN_LISTENER, "", "no listener has this ID");
        output::problems(args.output, &[problem]);
        return exit::USAGE;
    }

    // A CORS preflight is routed with its Access-Control-Request-Method,
    // exactly as at runtime (E1 spec §3.4); anything else as given.
    let preflight = select_preflight(&config, &request);
    let route = match &preflight {
        Some(preflight) => Some(preflight.route),
        None => select_route(&config, &request),
    };
    let cors_preflight = preflight.as_ref().map(|p| match &p.decision {
        PreflightDecision::Allowed { .. } => json!({
            "policy_id": p.cors.policy_id, "status": 204, "reason": Value::Null,
        }),
        PreflightDecision::Denied(denial) => json!({
            "policy_id": p.cors.policy_id, "status": 403, "reason": denial.as_str(),
        }),
    });
    match args.output {
        Output::Json => output::json(&match route {
            Some(route) => {
                let mut body = json!({
                "matched": true,
                "evaluation_scope": "static-routing-only",
                "listener_id": route.listener_id,
                "route_id": route.id,
                "action": {
                    "type": "forward",
                    "backend_refs": route.backend_refs.iter().map(|b| json!({
                        "backend_id": b.backend_id,
                        "weight": b.weight,
                    })).collect::<Vec<Value>>(),
                },
                "policy_ids": route.policy_ids,
                "plugin_ids": route.plugin_ids,
                });
                if let Some(cors_preflight) = cors_preflight {
                    body["cors_preflight"] = cors_preflight;
                }
                body
            }
            None => json!({
                "matched": false,
                "evaluation_scope": "static-routing-only",
                "listener_id": Value::Null,
                "route_id": Value::Null,
                "action": Value::Null,
            }),
        }),
        Output::Text => match route {
            Some(route) => {
                let targets: Vec<String> = route
                    .backend_refs
                    .iter()
                    .map(|b| format!("{} (weight {})", b.backend_id, b.weight))
                    .collect();
                println!(
                    "route `{}` on listener `{}` -> forward to {}",
                    route.id,
                    route.listener_id,
                    targets.join(", ")
                );
                if let Some(p) = &preflight {
                    match &p.decision {
                        PreflightDecision::Allowed { .. } => println!(
                            "CORS preflight answered by the gateway: 204 (policy `{}`)",
                            p.cors.policy_id
                        ),
                        PreflightDecision::Denied(denial) => println!(
                            "CORS preflight refused: 403, {} (policy `{}`)",
                            denial.as_str().replace('_', " "),
                            p.cors.policy_id
                        ),
                    }
                }
                println!("static routing only: policies and plugins were not evaluated");
            }
            None => println!(
                "no route matches {} {} {}",
                args.method, args.host, args.path
            ),
        },
    }
    exit::OK
}

fn build_request(args: &ExplainArgs) -> Result<RequestMeta, Problem> {
    let mut request = RequestMeta::new(&args.host, &args.method, &args.path)
        .map_err(|e| Problem::new(INVALID_REQUEST, "", e.to_string()))?;
    for header in &args.headers {
        let (name, value) = header.split_once(':').ok_or_else(|| {
            Problem::new(INVALID_REQUEST, "", "--header must look like `Name: Value`")
        })?;
        request = request.with_header(name.trim(), value.trim());
    }
    if let Some(listener) = &args.listener {
        request = request.with_listener(listener.clone());
    }
    Ok(request)
}
