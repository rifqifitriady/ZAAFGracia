//! Validation of a plugin's `request_header_mutations`.

pub const MAX_MUTATIONS: usize = 32;
pub const MAX_VALUES_PER_MUTATION: usize = 16;
pub const MAX_NAME_BYTES: usize = 128;
pub const MAX_VALUE_BYTES: usize = 4096;
/// Total bytes of names and values across one plugin's mutations.
pub const MAX_MUTATION_BYTES: usize = 16 * 1024;

/// Headers a plugin may never set, append or remove: framing, routing,
/// identity, credentials and gateway-owned headers. Every `x-forwarded-*`
/// header is protected too (see `is_protected`).
const PROTECTED: [&str; 16] = [
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "upgrade",
    "expect",
    "authorization",
    "proxy-authorization",
    "cookie",
    "forwarded",
    "x-real-ip",
    "x-request-id",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MutationOp {
    /// Replace every value of the header.
    Set,
    /// Add values after the existing ones.
    Append,
    /// Delete the header.
    Remove,
}

/// One validated mutation. `name` is lowercase; `values` is empty for
/// `Remove` and has 1..=16 entries otherwise.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HeaderMutation {
    pub op: MutationOp,
    pub name: String,
    pub values: Vec<String>,
}

/// A mutation as the script returned it, before validation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RawMutation {
    pub op: String,
    pub name: String,
    pub values: Option<Vec<String>>,
}

/// Why a plugin's output was refused. The message is fixed text: it never
/// contains a header name or value from the output.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OutputError(pub &'static str);

/// True for headers a plugin may not touch.
pub fn is_protected(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    PROTECTED.contains(&name.as_str()) || name.starts_with("x-forwarded-")
}

/// Turns raw mutations into validated ones, refusing the whole output on the
/// first problem.
pub fn validate(raw: Vec<RawMutation>) -> Result<Vec<HeaderMutation>, OutputError> {
    if raw.len() > MAX_MUTATIONS {
        return Err(OutputError("too many header mutations"));
    }
    let mut total = 0usize;
    let mut out = Vec::with_capacity(raw.len());
    for m in raw {
        let op = match m.op.as_str() {
            "set" => MutationOp::Set,
            "append" => MutationOp::Append,
            "remove" => MutationOp::Remove,
            _ => return Err(OutputError("mutation op must be set, append or remove")),
        };
        if m.name.is_empty() || m.name.len() > MAX_NAME_BYTES || !m.name.bytes().all(is_tchar) {
            return Err(OutputError("mutation name is not a valid header name"));
        }
        let name = m.name.to_ascii_lowercase();
        if is_protected(&name) {
            return Err(OutputError("mutation targets a protected header"));
        }
        let values = match (op, m.values) {
            (MutationOp::Remove, None) => Vec::new(),
            (MutationOp::Remove, Some(_)) => {
                return Err(OutputError("remove mutations take no values"));
            }
            (_, None) => return Err(OutputError("set and append mutations need values")),
            (_, Some(values)) => {
                if values.is_empty() || values.len() > MAX_VALUES_PER_MUTATION {
                    return Err(OutputError("mutation has too few or too many values"));
                }
                for v in &values {
                    if v.len() > MAX_VALUE_BYTES || !v.bytes().all(is_value_byte) {
                        return Err(OutputError(
                            "mutation value is too long or has forbidden characters",
                        ));
                    }
                }
                values
            }
        };
        total += name.len() + values.iter().map(String::len).sum::<usize>();
        if total > MAX_MUTATION_BYTES {
            return Err(OutputError("header mutations are too large in total"));
        }
        out.push(HeaderMutation { op, name, values });
    }
    Ok(out)
}

/// RFC 9110 token characters.
fn is_tchar(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b)
}

/// Visible ASCII, space and tab. CR, LF, NUL, other controls, DEL and
/// non-ASCII bytes are refused.
fn is_value_byte(b: u8) -> bool {
    b == b'\t' || (0x20..0x7f).contains(&b)
}
