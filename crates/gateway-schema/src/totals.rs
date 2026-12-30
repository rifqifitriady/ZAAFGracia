//! The three caps of section 5.3 that are sums over a whole configuration: 200 schemas, 1 MiB
//! of serialized schemas and 128 patterns. One schema cannot see them, so the configuration
//! compiler (E5b1) and the importer (E5c) hand the `Stats` of every schema to `check_totals`
//! and get one answer, instead of each doing the arithmetic.

use crate::compile::Stats;
use crate::limits;

/// Which per-configuration cap a set of schemas goes over.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Total {
    /// More than `limits::MAX_SCHEMAS` schemas.
    Schemas,
    /// More than `limits::MAX_ALL_SCHEMAS_BYTES` bytes of serialized schemas.
    SchemaBytes,
    /// More than `limits::MAX_PATTERNS_PER_CONFIG` patterns.
    Patterns,
}

impl Total {
    /// The label used as the `keyword` of a `SCHEMA_LIMIT_EXCEEDED` problem.
    pub const fn as_str(self) -> &'static str {
        match self {
            Total::Schemas => "schemas",
            Total::SchemaBytes => "schemas_bytes",
            Total::Patterns => "patterns_total",
        }
    }
}

/// Checks the `Stats` of every schema of one configuration against the per-configuration caps.
/// Each cap is inclusive: exactly 200 schemas, exactly 1 MiB and exactly 128 patterns pass.
/// The first cap that is passed, in the order schemas, bytes, patterns, is returned.
pub fn check_totals<I>(stats: I) -> Result<(), Total>
where
    I: IntoIterator<Item = Stats>,
{
    let mut schemas = 0usize;
    let mut bytes = 0usize;
    let mut patterns = 0usize;
    for one in stats {
        schemas = schemas.saturating_add(1);
        bytes = bytes.saturating_add(one.serialized_bytes);
        patterns = patterns.saturating_add(one.patterns);
        if schemas > limits::MAX_SCHEMAS {
            return Err(Total::Schemas);
        }
        if bytes > limits::MAX_ALL_SCHEMAS_BYTES {
            return Err(Total::SchemaBytes);
        }
        if patterns > limits::MAX_PATTERNS_PER_CONFIG {
            return Err(Total::Patterns);
        }
    }
    Ok(())
}
