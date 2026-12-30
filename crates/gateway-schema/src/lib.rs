//! A pure, bounded checker and validator for the "ZAAF request schema subset v1".
//!
//! The crate has no I/O, no clock besides the validator's own deadline, no global state and no
//! unsafe code. It does two things:
//!
//! * [`compile`] checks a JSON Schema document against the pinned subset and its caps and turns
//!   it into an immutable [`CompiledSchema`], or says exactly why it cannot.
//! * [`CompiledSchema::validate`] checks one parsed JSON value against it under a depth limit, a
//!   step budget and a deadline, and reports the first violation as a closed keyword name plus a
//!   pointer that never contains text chosen by the client.
//!
//! The subset, its caps and the reporting rules are fixed by ADR-023 and section 5 of
//! `docs/design/specs/2026-12-28-openapi-e5-design.md`. Parsing request bytes, the duplicate-key
//! scan and everything that talks to a socket belong to other crates.

#![forbid(unsafe_code)]

mod compile;
mod keyword;
pub mod limits;
mod pattern;
mod pointer;
mod problem;
mod text;
mod totals;
mod validate;

pub use compile::{Compiled, CompiledSchema, Rejected, Stats, compile};
pub use keyword::Keyword;
pub use limits::ValidateLimits;
pub use problem::{Note, NoteCode, SchemaCode, SchemaProblem};
pub use text::sanitize_text;
pub use totals::{Total, check_totals};
pub use validate::{Budget, Validation, Verdict, Violation};
