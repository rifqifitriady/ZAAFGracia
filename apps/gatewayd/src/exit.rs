//! Process exit codes. These are part of the CLI contract.

/// Success.
pub const OK: u8 = 0;
/// The configuration is invalid or uses an unavailable capability.
pub const CONFIG: u8 = 1;
/// Invalid command-line arguments or request description.
pub const USAGE: u8 = 2;
/// I/O, permission or runtime failure.
pub const IO: u8 = 3;
