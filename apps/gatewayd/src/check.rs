use std::path::Path;

use serde_json::json;

use crate::cli::{CheckArgs, Output};
use crate::{config_file, exit, output};

pub fn run(args: &CheckArgs, path: &Path) -> u8 {
    let config = match config_file::load(path) {
        Ok(config) => config,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };
    let spec = &config.native.spec;
    match args.output {
        Output::Json => output::json(&json!({
            "valid": true,
            "validation_scope": "static",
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
        })),
        Output::Text => {
            let mut line = format!(
                "configuration `{}` is valid (static check): {} listener(s), {} route(s), {} backend(s), {} policy(ies), {} plugin(s)",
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
