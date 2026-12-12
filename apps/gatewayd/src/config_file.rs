use std::fs::File;
use std::io::Read;
use std::path::Path;

use gateway_config::{
    CompileContext, CompiledConfig, ConfigError, Problem, compile_config, parse_config,
};

use crate::exit;

/// Largest configuration file the CLI reads.
pub const MAX_CONFIG_BYTES: u64 = 4 * 1024 * 1024;

pub const IO_ERROR: &str = "IO_ERROR";
pub const CONFIG_TOO_LARGE: &str = "CONFIG_TOO_LARGE";

/// A configuration that could not be loaded, with the exit code to use.
pub struct LoadError {
    pub exit_code: u8,
    pub problems: Vec<Problem>,
}

impl From<ConfigError> for LoadError {
    fn from(error: ConfigError) -> Self {
        Self {
            exit_code: exit::CONFIG,
            problems: error.problems,
        }
    }
}

/// Reads, parses and compiles a configuration file.
pub fn load(path: &Path) -> Result<CompiledConfig, LoadError> {
    let bytes = read_bounded(path)?;
    let native = parse_config(&bytes)?;
    Ok(compile_config(native, &CompileContext::standalone())?)
}

fn read_bounded(path: &Path) -> Result<Vec<u8>, LoadError> {
    let io_error = |error: std::io::Error| LoadError {
        exit_code: exit::IO,
        problems: vec![Problem::new(
            IO_ERROR,
            "",
            format!("cannot read configuration file: {}", error.kind()),
        )],
    };
    let file = File::open(path).map_err(io_error)?;
    let mut bytes = Vec::new();
    file.take(MAX_CONFIG_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(io_error)?;
    if bytes.len() as u64 > MAX_CONFIG_BYTES {
        return Err(LoadError {
            exit_code: exit::CONFIG,
            problems: vec![Problem::new(
                CONFIG_TOO_LARGE,
                "",
                format!("configuration file is larger than {MAX_CONFIG_BYTES} bytes"),
            )],
        });
    }
    Ok(bytes)
}
