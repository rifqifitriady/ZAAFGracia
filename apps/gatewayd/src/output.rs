use gateway_config::Problem;
use serde_json::{Value, json};

use crate::cli::Output;

/// Prints a JSON document on stdout.
pub fn json(value: &Value) {
    println!(
        "{}",
        serde_json::to_string_pretty(value).expect("JSON values always serialise")
    );
}

/// Reports problems: as `{"valid": false, "errors": [...]}` on stdout for
/// JSON output, or one line per problem on stderr for text output.
pub fn problems(output: Output, problems: &[Problem]) {
    match output {
        Output::Json => json(&json!({ "valid": false, "errors": problems })),
        Output::Text => {
            for p in problems {
                let at = if p.pointer.is_empty() {
                    "(document)"
                } else {
                    p.pointer.as_str()
                };
                eprintln!("error[{}] {at}: {}", p.code, p.message);
            }
        }
    }
}
