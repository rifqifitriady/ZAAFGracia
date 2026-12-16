//! Route `filters` (E1b): the compiled form and the check-time rules that
//! `structure.rs` (shapes and bounds) leaves to semantic compilation.
//!
//! A filter cannot fail at runtime: everything that could make the
//! effective request invalid is refused here, at check time.

use std::borrow::Cow;
use std::collections::HashSet;

use crate::compile::PathRule;
use crate::compile::normalise_route_hostname;
use crate::error::{Problem, codes};
use crate::model::{
    HeaderModifier, NameValue, PathMatchType, PathRewrite, PathRewriteType, QueryModifier, Route,
    RouteFilter, UrlRewrite,
};
use crate::path::has_dot_segment;

/// Names and values of one modifier may add up to this many bytes (the
/// Lua `MAX_MUTATION_BYTES` bound).
pub const MAX_MODIFIER_BYTES: usize = 16 * 1024;

/// The compiled `filters` of one route; every field is `None` when the
/// route has no filter of that type.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct CompiledFilters {
    pub rewrite: Option<CompiledRewrite>,
    pub request_headers: Option<Operations>,
    pub response_headers: Option<Operations>,
    pub query: Option<Operations>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledRewrite {
    /// Lowercase, no port, no trailing dot.
    pub hostname: Option<String>,
    pub path: Option<CompiledPathRewrite>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CompiledPathRewrite {
    /// `replace_prefix_match`: the value without its trailing slashes
    /// (`head`, empty for `/`), to put in front of the unmatched rest.
    Prefix(String),
    /// `replace_full_path`: the value.
    FullPath(String),
}

/// The `set`, `add` and `remove` operations of one modifier. Header names
/// are lowercase; query names and values are raw (percent-encoded).
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Operations {
    pub set: Vec<(String, String)>,
    pub add: Vec<(String, String)>,
    pub remove: Vec<String>,
}

/// What the upstream is sent for one request, computed once from the
/// original path and query (spec 5.3 and 5.5). The path and query are raw,
/// never percent-decoded.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Effective {
    pub path: String,
    /// `None` when there is no query (and `?` is not sent).
    pub query: Option<String>,
    /// The `Host` to send; `None` keeps the one the request carries.
    pub host: Option<String>,
}

impl Effective {
    /// `path` or `path?query`: the origin-form request target.
    pub fn target(&self) -> String {
        match &self.query {
            Some(query) => format!("{}?{query}", self.path),
            None => self.path.clone(),
        }
    }
}

impl CompiledFilters {
    /// The path, query and host sent upstream for a request that `rule`
    /// (the selecting match's path rule) matched with `path` and `query`.
    /// Without a `url_rewrite` path the path is unchanged; without a query
    /// modifier the query is unchanged, even when it is empty.
    pub fn effective(&self, rule: &PathRule, path: &str, query: Option<&str>) -> Effective {
        let rewritten = match self.rewrite.as_ref().and_then(|r| r.path.as_ref()) {
            None => path.to_string(),
            Some(CompiledPathRewrite::FullPath(value)) => value.clone(),
            Some(CompiledPathRewrite::Prefix(head)) => {
                let rest = match rule {
                    PathRule::Prefix(prefix) if prefix == "/" => {
                        if path == "/" {
                            ""
                        } else {
                            path
                        }
                    }
                    PathRule::Prefix(prefix) => {
                        let rest = path.get(prefix.len()..).unwrap_or("");
                        // The selecting match's rule matched `path`: the rest
                        // starts at a segment boundary. A mismatch is a caller
                        // bug, not a request the gateway can see.
                        debug_assert!(
                            path.starts_with(prefix.as_str())
                                && (rest.is_empty() || rest.starts_with('/')),
                            "rule {prefix:?} does not match path {path:?}"
                        );
                        rest
                    }
                    // Check time refuses a prefix rewrite next to an Exact match.
                    PathRule::Exact(_) => {
                        debug_assert!(false, "a prefix rewrite met an Exact match");
                        ""
                    }
                };
                if head.is_empty() && rest.is_empty() {
                    "/".to_string()
                } else {
                    format!("{head}{rest}")
                }
            }
        };
        let query = match &self.query {
            None => query.map(str::to_string),
            Some(operations) => operations.apply_to_query(query),
        };
        Effective {
            path: rewritten,
            query,
            host: self.rewrite.as_ref().and_then(|r| r.hostname.clone()),
        }
    }
}

impl Operations {
    /// Applies the operations to a raw query (spec 5.5). The query is split
    /// on `&`; a pair's name is what precedes its first `=`; names compare
    /// byte for byte, in their encoded form. An empty query has no pairs.
    /// Empty pairs the operations do not touch are kept as received; when the
    /// resulting query string is empty (no pair left, or only empty pairs),
    /// the result is `None`, so the `?` is dropped.
    pub fn apply_to_query(&self, query: Option<&str>) -> Option<String> {
        fn name_of(pair: &str) -> &str {
            pair.split_once('=').map_or(pair, |(name, _)| name)
        }
        let mut pairs: Vec<Cow<'_, str>> = match query {
            None | Some("") => Vec::new(),
            Some(query) => query.split('&').map(Cow::Borrowed).collect(),
        };
        pairs.retain(|pair| !self.remove.iter().any(|name| name == name_of(pair)));
        for (name, value) in &self.set {
            let pair = Cow::Owned(format!("{name}={value}"));
            match pairs.iter().position(|p| name_of(p) == name) {
                Some(first) => {
                    pairs[first] = pair;
                    // Later pairs of the same name are dropped.
                    let mut index = 0;
                    pairs.retain(|p| {
                        let keep = index <= first || name_of(p) != name;
                        index += 1;
                        keep
                    });
                }
                None => pairs.push(pair),
            }
        }
        for (name, value) in &self.add {
            pairs.push(Cow::Owned(format!("{name}={value}")));
        }
        let joined = pairs.join("&");
        (!joined.is_empty()).then_some(joined)
    }

    /// Applies the operations to header lines: `remove` and `set` delete every
    /// line of the name, `set` then adds one line and `add` appends one, both
    /// at the end. Header names compare ASCII case-insensitively, so an
    /// incoming `X-Remove` is removed by `remove: ["x-remove"]` whatever case
    /// the caller hands in; the names in the operations are lowercase (check
    /// time) and the lines added keep that spelling.
    pub fn apply_to_headers(&self, headers: &mut Vec<(String, String)>) {
        headers.retain(|(name, _)| {
            !self.remove.iter().any(|r| r.eq_ignore_ascii_case(name))
                && !self.set.iter().any(|(s, _)| s.eq_ignore_ascii_case(name))
        });
        headers.extend(self.set.iter().cloned());
        headers.extend(self.add.iter().cloned());
    }
}

const PATH_MESSAGE: &str = "must start with / and contain no ?, #, backslash, <, >, backtick, invalid percent-encoding or dot segment";
const VALUE_MESSAGE: &str =
    "header value must be visible ASCII, space or tab, without leading or trailing whitespace";
const ONCE_MESSAGE: &str = "a name may appear in only one operation of a modifier";

/// Compiles `route.filters`; `None` when the route has none. Problems are
/// reported below `{pointer}/filters`.
pub(crate) fn compile_filters(
    route: &Route,
    pointer: &str,
    problems: &mut Vec<Problem>,
) -> Option<CompiledFilters> {
    if route.filters.is_empty() {
        return None;
    }
    let mut compiled = CompiledFilters::default();
    let mut seen = HashSet::new();
    for (k, filter) in route.filters.iter().enumerate() {
        let fp = format!("{pointer}/filters/{k}");
        if !seen.insert(filter.type_name()) {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                fp,
                "each filter type may appear once per route",
            ));
            continue;
        }
        match filter {
            RouteFilter::UrlRewrite(rewrite) => {
                compiled.rewrite = Some(compile_rewrite(route, rewrite, &fp, problems));
            }
            RouteFilter::RequestHeaderModifier(m) => {
                compiled.request_headers = Some(compile_header_modifier(m, &fp, problems));
            }
            RouteFilter::ResponseHeaderModifier(m) => {
                compiled.response_headers = Some(compile_header_modifier(m, &fp, problems));
            }
            RouteFilter::RequestQueryModifier(m) => {
                compiled.query = Some(compile_query_modifier(m, &fp, problems));
            }
        }
    }
    Some(compiled)
}

fn compile_rewrite(
    route: &Route,
    rewrite: &UrlRewrite,
    fp: &str,
    problems: &mut Vec<Problem>,
) -> CompiledRewrite {
    let hostname =
        rewrite
            .hostname
            .as_deref()
            .and_then(|host| match normalise_route_hostname(host) {
                Ok(host) => Some(host),
                Err(message) => {
                    problems.push(Problem::new(
                        codes::INVALID_VALUE,
                        format!("{fp}/hostname"),
                        message,
                    ));
                    None
                }
            });
    let path = rewrite
        .path
        .as_ref()
        .map(|path| compile_path_rewrite(route, path, fp, problems));
    CompiledRewrite {
        hostname,
        path: path.flatten(),
    }
}

fn compile_path_rewrite(
    route: &Route,
    path: &PathRewrite,
    fp: &str,
    problems: &mut Vec<Problem>,
) -> Option<CompiledPathRewrite> {
    let mut ok = true;
    if !path_value_ok(&path.value) {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{fp}/path/value"),
            PATH_MESSAGE,
        ));
        ok = false;
    }
    if path.kind == PathRewriteType::ReplacePrefixMatch
        && route
            .matches
            .iter()
            .any(|m| m.path.kind == PathMatchType::Exact)
    {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{fp}/path/type"),
            "replace_prefix_match needs every match of the route to be a PathPrefix match",
        ));
        ok = false;
    }
    ok.then(|| match path.kind {
        PathRewriteType::ReplacePrefixMatch => {
            CompiledPathRewrite::Prefix(path.value.trim_end_matches('/').to_string())
        }
        PathRewriteType::ReplaceFullPath => CompiledPathRewrite::FullPath(path.value.clone()),
    })
}

/// Starts with `/`; visible ASCII except `?`, `#`, `\`, `<`, `>` and the
/// backtick (the `http` crate would refuse the last three in a URI);
/// every `%` followed by two hex digits; no dot segment.
fn path_value_ok(value: &str) -> bool {
    let bytes = value.as_bytes();
    if !value.starts_with('/') {
        return false;
    }
    let mut i = 0;
    while i < bytes.len() {
        let b = bytes[i];
        if !(0x21..=0x7e).contains(&b) || b"?#\\<>`".contains(&b) {
            return false;
        }
        if b == b'%' {
            let hex = |at: usize| bytes.get(at).is_some_and(u8::is_ascii_hexdigit);
            if !hex(i + 1) || !hex(i + 2) {
                return false;
            }
            i += 2;
        }
        i += 1;
    }
    !has_dot_segment(value)
}

fn header_value_ok(value: &str) -> bool {
    let bytes = value.as_bytes();
    let edge = |b: &u8| *b == b' ' || *b == b'\t';
    bytes
        .iter()
        .all(|&b| b == b'\t' || (0x20..=0x7e).contains(&b))
        && !bytes.first().is_some_and(edge)
        && !bytes.last().is_some_and(edge)
}

fn compile_header_modifier(
    modifier: &HeaderModifier,
    fp: &str,
    problems: &mut Vec<Problem>,
) -> Operations {
    for (op, list) in [("set", &modifier.set), ("add", &modifier.add)] {
        for (j, entry) in list.iter().enumerate() {
            if !header_value_ok(&entry.value) {
                problems.push(Problem::new(
                    codes::INVALID_VALUE,
                    format!("{fp}/{op}/{j}/value"),
                    VALUE_MESSAGE,
                ));
            }
        }
    }
    operations(
        &modifier.set,
        &modifier.add,
        &modifier.remove,
        fp,
        "header changes are too large in total",
        problems,
    )
}

fn compile_query_modifier(
    modifier: &QueryModifier,
    fp: &str,
    problems: &mut Vec<Problem>,
) -> Operations {
    operations(
        &modifier.set,
        &modifier.add,
        &modifier.remove,
        fp,
        "query changes are too large in total",
        problems,
    )
}

/// Shared by the three modifiers: a name appears in one operation only
/// (reported at its later occurrence, scanning `set`, `add`, `remove`) and
/// the whole modifier stays within `MAX_MODIFIER_BYTES`.
fn operations<'a>(
    set: &'a [NameValue],
    add: &'a [NameValue],
    remove: &'a [String],
    fp: &str,
    too_large: &str,
    problems: &mut Vec<Problem>,
) -> Operations {
    let mut seen: HashSet<&str> = HashSet::new();
    let mut once = |name: &'a str, pointer: String| {
        if !seen.insert(name) {
            problems.push(Problem::new(codes::INVALID_VALUE, pointer, ONCE_MESSAGE));
        }
    };
    for (j, entry) in set.iter().enumerate() {
        once(&entry.name, format!("{fp}/set/{j}/name"));
    }
    for (j, entry) in add.iter().enumerate() {
        once(&entry.name, format!("{fp}/add/{j}/name"));
    }
    for (j, name) in remove.iter().enumerate() {
        once(name, format!("{fp}/remove/{j}"));
    }
    let bytes: usize = set
        .iter()
        .chain(add)
        .map(|e| e.name.len() + e.value.len())
        .sum::<usize>()
        + remove.iter().map(String::len).sum::<usize>();
    if bytes > MAX_MODIFIER_BYTES {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            fp.to_string(),
            too_large,
        ));
    }
    let pairs = |list: &[NameValue]| {
        list.iter()
            .map(|e| (e.name.clone(), e.value.clone()))
            .collect()
    };
    Operations {
        set: pairs(set),
        add: pairs(add),
        remove: remove.to_vec(),
    }
}
