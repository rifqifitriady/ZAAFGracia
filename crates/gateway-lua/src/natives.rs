//! Bounded versions of the library functions a plugin may call.
//!
//! The instruction budget is counted by a hook that runs between Lua VM
//! instructions, so a single call into a C library function is invisible to
//! it: `string.rep('', 1e15)`, `table.move({}, 1, 1e15, 2)` or a backtracking
//! `string.find` would run for hours without allocating anything. Every
//! function of `string`, `table` and `utf8` is therefore replaced, in the
//! state's **own global tables**, by a wrapper that
//!
//! 1. fails once the invocation's deadline has passed, so a loop of slow
//!    library calls ends at the deadline even between two hook checks;
//! 2. refuses arguments whose worst-case cost is above the limits below, so
//!    that no single call takes more than about a millisecond;
//! 3. refuses library calls nested deeper than [`MAX_NATIVE_DEPTH`].
//!
//! The string metatable's `__index` is the global `string` table, so method
//! calls such as `(''):rep(n)` reach the same wrappers as `string.rep(n)`.
//! `tonumber` and the iterators `utf8.codes` returns are wrapped too; the
//! iterators of `string.gmatch`, `ipairs` and `pairs` do bounded work per
//! call whatever their arguments.
//! A refusal is a budget failure, like an exhausted instruction budget.
//! `string.dump`, `string.pack`, `string.packsize` and `string.unpack` are
//! removed altogether. `math` functions all run in constant time and are
//! left as they are.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::time::{Duration, Instant};

use mlua::{Error as LuaError, Function, Lua, MultiValue, Table, Value};

/// Longest string a `string` or `utf8` function (or `tonumber`) accepts as
/// an argument, and longest string `string.rep` and `table.concat` may
/// produce. Header values are at most 4 KiB and a plugin config at most
/// 64 KiB.
pub(crate) const MAX_NATIVE_BYTES: usize = 64 * 1024;

/// Most table items one library call may touch: the range of `table.move`,
/// `table.unpack` and `table.concat`, and the length of a table given to
/// `table.sort`, or to `table.insert`/`table.remove` with a position.
pub(crate) const MAX_ITEMS: i64 = 16 * 1024;

/// Worst-case steps of one pattern search (`find`, `match`, `gmatch`,
/// `gsub`), estimated by [`pattern_work`]. A step takes 0.5 to 2 ns, so a
/// search stays at or under about a millisecond.
pub(crate) const MAX_PATTERN_WORK: u128 = 1 << 19;

/// Worst-case cost of one `table.sort` without a comparison function,
/// estimated by [`sort_work`].
pub(crate) const MAX_SORT_WORK: u128 = 1 << 22;

/// Deepest nesting of library calls (a `gsub` callback calling `gsub`, ...).
pub(crate) const MAX_NATIVE_DEPTH: u32 = 8;

/// String functions that are removed: `dump` returns bytecode, and the
/// binary packing functions are not needed for header plugins.
const REMOVED: [&str; 4] = ["dump", "pack", "packsize", "unpack"];

/// The running invocation's budget, shared by the instruction hook and the
/// library wrappers of one Lua state.
pub(crate) struct Budget {
    origin: Instant,
    /// Nanoseconds after `origin`; 0 while no invocation runs.
    deadline: AtomicU64,
    exceeded: AtomicBool,
    depth: AtomicU32,
}

impl Budget {
    pub(crate) fn new() -> Arc<Self> {
        Arc::new(Self {
            origin: Instant::now(),
            deadline: AtomicU64::new(0),
            exceeded: AtomicBool::new(false),
            depth: AtomicU32::new(0),
        })
    }

    /// Starts an invocation that may run for `limit`.
    pub(crate) fn start(&self, limit: Duration) {
        let deadline = (self.origin.elapsed() + limit).as_nanos();
        self.deadline.store(
            u64::try_from(deadline).unwrap_or(u64::MAX),
            Ordering::SeqCst,
        );
        self.exceeded.store(false, Ordering::SeqCst);
        self.depth.store(0, Ordering::SeqCst);
    }

    /// Ends the invocation: any later library call fails.
    pub(crate) fn stop(&self) {
        self.deadline.store(0, Ordering::SeqCst);
    }

    pub(crate) fn expired(&self) -> bool {
        self.origin.elapsed().as_nanos() >= u128::from(self.deadline.load(Ordering::SeqCst))
    }

    pub(crate) fn exceeded(&self) -> bool {
        self.exceeded.load(Ordering::SeqCst)
    }

    /// Records that the budget was exceeded and returns the error to raise.
    pub(crate) fn exceed(&self) -> LuaError {
        self.exceeded.store(true, Ordering::SeqCst);
        LuaError::runtime("plugin budget exceeded")
    }
}

/// Removes the unsafe string functions and wraps every function of
/// `string`, `table` and `utf8`, and `tonumber`, in the state's global
/// tables.
pub(crate) fn install(lua: &Lua, budget: &Arc<Budget>) -> mlua::Result<()> {
    let globals = lua.globals();
    let string: Table = globals.raw_get("string")?;
    for name in REMOVED {
        string.raw_set(name, Value::Nil)?;
    }
    // `utf8.codes` returns a C iterator that scans the string it is called
    // with: the wrapped `codes` hands out wrapped iterators instead.
    let utf8: Table = globals.raw_get("utf8")?;
    let codes: Function = utf8.raw_get("codes")?;
    let (strict, _, _) = codes.call::<(Function, Value, Value)>("")?;
    let (lax, _, _) = codes.call::<(Function, Value, Value)>(("", true))?;
    let strict = wrap(lua, budget, strict, Rule::Plain, true)?;
    let lax = wrap(lua, budget, lax, Rule::Plain, true)?;
    // `tonumber` parses strings of any length.
    let tonumber: Function = globals.raw_get("tonumber")?;
    globals.raw_set("tonumber", wrap(lua, budget, tonumber, Rule::Plain, true)?)?;
    for lib in ["string", "table", "utf8"] {
        let table: Table = globals.raw_get(lib)?;
        let mut functions = Vec::new();
        for pair in table.pairs::<String, Value>() {
            if let (name, Value::Function(f)) = pair? {
                functions.push((name, f));
            }
        }
        for (name, original) in functions {
            let rule = Rule::of(lib, &name);
            // Table functions move values around without reading them;
            // their own rules bound what they read.
            let check_strings = lib != "table";
            table.raw_set(name, wrap(lua, budget, original, rule, check_strings)?)?;
        }
    }
    let codes: Function = utf8.raw_get("codes")?;
    let codes = lua.create_function(move |_, args: MultiValue| {
        let lax_mode = is_truthy(args.get(1));
        let mut result = codes.call::<MultiValue>(args)?;
        if let Some(first) = result.get_mut(0) {
            *first = Value::Function(if lax_mode {
                lax.clone()
            } else {
                strict.clone()
            });
        }
        Ok(result)
    })?;
    utf8.raw_set("codes", codes)?;
    Ok(())
}

fn is_truthy(value: Option<&Value>) -> bool {
    !matches!(value, None | Some(Value::Nil | Value::Boolean(false)))
}

fn wrap(
    lua: &Lua,
    budget: &Arc<Budget>,
    original: Function,
    rule: Rule,
    check_strings: bool,
) -> mlua::Result<Function> {
    let budget = Arc::clone(budget);
    lua.create_function(move |lua, args: MultiValue| {
        if budget.expired() || (check_strings && !strings_fit(&args)) || !rule.allows(lua, &args)? {
            return Err(budget.exceed());
        }
        if budget.depth.fetch_add(1, Ordering::SeqCst) >= MAX_NATIVE_DEPTH {
            budget.depth.fetch_sub(1, Ordering::SeqCst);
            return Err(budget.exceed());
        }
        let result = original.call::<MultiValue>(args);
        budget.depth.fetch_sub(1, Ordering::SeqCst);
        result
    })
}

/// Every string argument is at most [`MAX_NATIVE_BYTES`] long.
fn strings_fit(args: &MultiValue) -> bool {
    args.iter().all(|v| match v {
        Value::String(s) => s.as_bytes().len() <= MAX_NATIVE_BYTES,
        _ => true,
    })
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Search {
    Find,
    Match,
    Gmatch,
    Gsub,
}

/// The argument check of one library function, beyond the string length.
#[derive(Debug, Clone, Copy)]
enum Rule {
    /// Cost is bounded by the length of its string arguments.
    Plain,
    Rep,
    Pattern(Search),
    Concat,
    Move,
    Unpack,
    /// `table.insert` / `table.remove`: with a position they shift items.
    Shift {
        positional_args: usize,
    },
    Sort,
}

impl Rule {
    fn of(lib: &str, name: &str) -> Self {
        match (lib, name) {
            ("string", "rep") => Rule::Rep,
            ("string", "find") => Rule::Pattern(Search::Find),
            ("string", "match") => Rule::Pattern(Search::Match),
            ("string", "gmatch") => Rule::Pattern(Search::Gmatch),
            ("string", "gsub") => Rule::Pattern(Search::Gsub),
            ("table", "concat") => Rule::Concat,
            ("table", "move") => Rule::Move,
            ("table", "unpack") => Rule::Unpack,
            ("table", "insert") => Rule::Shift { positional_args: 3 },
            ("table", "remove") => Rule::Shift { positional_args: 2 },
            ("table", "sort") => Rule::Sort,
            _ => Rule::Plain,
        }
    }

    /// False when the call's worst-case cost is above the limits. Arguments
    /// the original function would reject are let through: it raises the
    /// error itself, cheaply.
    fn allows(self, lua: &Lua, args: &MultiValue) -> mlua::Result<bool> {
        let arg = |i: usize| args.get(i).cloned().unwrap_or(Value::Nil);
        let int = |i: usize, default: i64| -> mlua::Result<Option<i64>> {
            match arg(i) {
                Value::Nil => Ok(Some(default)),
                v => lua.coerce_integer(v),
            }
        };
        Ok(match self {
            Rule::Plain => true,
            Rule::Rep => {
                let (Some(len), Some(n)) = (text_len(&arg(0)), int(1, 0)?) else {
                    return Ok(true);
                };
                let sep = text_len(&arg(2)).unwrap_or(0);
                let n = i128::from(n);
                let bytes = n * (len + sep) as i128 - sep as i128;
                n <= 0 || (n <= MAX_NATIVE_BYTES as i128 && bytes <= MAX_NATIVE_BYTES as i128)
            }
            Rule::Pattern(search) => {
                let Some(subject) = text_len(&arg(0)) else {
                    return Ok(true);
                };
                let plain = search == Search::Find && is_truthy(args.get(3));
                let work = match arg(1) {
                    Value::String(pattern) => {
                        pattern_work(subject, &pattern.as_bytes(), search, plain)
                    }
                    // A number is a short pattern of digits and punctuation.
                    other => match text_len(&other) {
                        Some(len) => pattern_work(subject, &vec![b'0'; len], search, plain),
                        None => return Ok(true),
                    },
                };
                work <= MAX_PATTERN_WORK
            }
            Rule::Concat => {
                let Value::Table(list) = arg(0) else {
                    return Ok(true);
                };
                let sep = text_len(&arg(1)).unwrap_or(0);
                let (Some(i), Some(j)) = (int(2, 1)?, int(3, list.raw_len() as i64)?) else {
                    return Ok(true);
                };
                concat_fits(&list, sep, i, j)?
            }
            Rule::Move => {
                let (Some(f), Some(e)) = (int(1, 0)?, int(2, 0)?) else {
                    return Ok(true);
                };
                i128::from(e) - i128::from(f) < i128::from(MAX_ITEMS)
            }
            Rule::Unpack => {
                let len = match arg(0) {
                    Value::Table(t) => t.raw_len() as i64,
                    v => text_len(&v).map_or(0, |l| l as i64),
                };
                let (Some(i), Some(j)) = (int(1, 1)?, int(2, len)?) else {
                    return Ok(true);
                };
                i128::from(j) - i128::from(i) < i128::from(MAX_ITEMS)
            }
            Rule::Shift { positional_args } => match arg(0) {
                Value::Table(t) if args.len() >= positional_args => t.raw_len() as i64 <= MAX_ITEMS,
                _ => true,
            },
            Rule::Sort => match arg(0) {
                Value::Table(t) => {
                    let n = t.raw_len() as i64;
                    n <= MAX_ITEMS && (!arg(1).is_nil() || sort_work(&t, n)? <= MAX_SORT_WORK)
                }
                _ => true,
            },
        })
    }
}

/// Length of a string argument, or of the text of a number (an upper bound
/// for floats, which `%.14g` prints in at most 24 bytes).
fn text_len(value: &Value) -> Option<usize> {
    match value {
        Value::String(s) => Some(s.as_bytes().len()),
        Value::Integer(i) => {
            let digits = i
                .unsigned_abs()
                .checked_ilog10()
                .map_or(1, |d| d as usize + 1);
            Some(digits + usize::from(*i < 0))
        }
        Value::Number(_) => Some(24),
        _ => None,
    }
}

/// `table.concat(list, sep, i, j)` touches at most [`MAX_ITEMS`] items and
/// produces at most [`MAX_NATIVE_BYTES`]. Reads the items raw; stops at the
/// first item that is not a string or number (concat raises an error there).
fn concat_fits(list: &Table, sep: usize, i: i64, j: i64) -> mlua::Result<bool> {
    if j < i {
        return Ok(true);
    }
    if i128::from(j) - i128::from(i) >= i128::from(MAX_ITEMS) {
        return Ok(false);
    }
    let mut total = 0usize;
    for k in i..=j {
        let Some(len) = text_len(&list.raw_get::<Value>(k)?) else {
            return Ok(true);
        };
        total += len + sep;
        if total > MAX_NATIVE_BYTES + sep {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Cost of sorting the `n` items of `t` with the default `<`: about
/// `n log2 n` comparisons, each costing up to the length of the longest
/// string key. Lua compares strings with `strcoll` one NUL-separated segment
/// at a time, so a NUL byte costs much more than other bytes.
fn sort_work(t: &Table, n: i64) -> mlua::Result<u128> {
    let n = n.max(0) as u128;
    let comparisons = n * u128::from(u128::BITS - n.leading_zeros());
    let mut key = 0u128;
    for i in 1..=n as i64 {
        if let Value::String(s) = t.raw_get::<Value>(i)? {
            let len = s.as_bytes().len() as u128;
            // Refuse before scanning when the length alone is too much.
            if comparisons * (32 + len) > MAX_SORT_WORK {
                return Ok(u128::MAX);
            }
            let nul = s.as_bytes().iter().filter(|b| **b == 0).count() as u128;
            key = key.max(len + 32 * nul);
        }
    }
    Ok(comparisons * (32 + key))
}

/// Worst-case steps of a Lua pattern search over `subject` bytes.
///
/// A search tries the pattern at every start position (once when anchored
/// with `^`; `gmatch` never anchors). Along one try every quantified item
/// (`*`, `+`, `-`), balance `%b` or back-reference `%1`-`%9` may try each
/// of the `subject + 1` positions before the rest of the pattern fails, and
/// every `?` doubles the tries. A quantified item followed only by closing
/// parentheses never backtracks (the rest of the pattern cannot fail), nor
/// does `.*`, `.+` or `.-` followed only by `)` and a final `$`: such an
/// item is expanded once per successful match, over at most the whole
/// subject in total. Each step costs at most the pattern length. Plain
/// finds compare the needle at every position.
fn pattern_work(subject: usize, pattern: &[u8], search: Search, plain: bool) -> u128 {
    let n = subject as u128 + 1;
    let m = pattern.len().max(1) as u128;
    if plain {
        return n * m;
    }
    let (body, anchored) = match pattern.split_first() {
        Some((b'^', rest)) if search != Search::Gmatch => (rest, true),
        _ => (pattern, false),
    };
    let starts = if anchored { 1 } else { n };
    let (quantifiers, optionals) = backtracking_items(body);
    let mut tries = starts * m;
    for _ in 0..quantifiers {
        tries = tries.saturating_mul(n);
        if tries > MAX_PATTERN_WORK {
            return tries;
        }
    }
    for _ in 0..optionals {
        tries = tries.saturating_mul(2);
        if tries > MAX_PATTERN_WORK {
            return tries;
        }
    }
    // A trailing item that never backtracks expands only when the match
    // succeeds, and matches do not overlap: at most once over the subject.
    tries + n * m
}

/// Counts the items of a pattern that can backtrack over the whole subject
/// (quantifiers, `%b`, back-references) and the `?` items, following the
/// syntax of `lstrlib.c`'s `match`.
fn backtracking_items(p: &[u8]) -> (u32, u32) {
    let (mut quantifiers, mut optionals) = (0u32, 0u32);
    let mut i = 0;
    while i < p.len() {
        match (p[i], p.get(i + 1)) {
            (b'(' | b')', _) => i += 1,
            (b'$', None) => i += 1,
            (b'%', Some(b'b')) => {
                quantifiers += 1;
                i += 4;
            }
            (b'%', Some(b'f')) => i = class_end(p, i + 2),
            (b'%', Some(d)) if d.is_ascii_digit() => {
                quantifiers += 1;
                i += 2;
            }
            _ => {
                let end = class_end(p, i);
                match p.get(end) {
                    Some(b'*' | b'+' | b'-') => {
                        if !never_backtracks(p, i, end) {
                            quantifiers += 1;
                        }
                        i = end + 1;
                    }
                    Some(b'?') => {
                        if !never_backtracks(p, i, end) {
                            optionals += 1;
                        }
                        i = end + 1;
                    }
                    _ => i = end,
                }
            }
        }
    }
    (quantifiers, optionals)
}

/// The quantified item `p[item..quantifier]` is followed only by `)`s, or
/// it is `.` (with `*`, `+` or `-`) followed only by `)`s and a final `$`.
fn never_backtracks(p: &[u8], item: usize, quantifier: usize) -> bool {
    let rest = &p[quantifier + 1..];
    let closes = |r: &[u8]| r.iter().all(|&b| b == b')');
    if closes(rest) {
        return true;
    }
    let any_char = &p[item..quantifier] == b"." && p[quantifier] != b'?';
    any_char && rest.last() == Some(&b'$') && closes(&rest[..rest.len() - 1])
}

/// Index after the single-character class starting at `i` (`x`, `%x` or a
/// `[set]`), like `classEnd` in `lstrlib.c`. A malformed class ends at the
/// end of the pattern (the search itself then raises the error).
fn class_end(p: &[u8], mut i: usize) -> usize {
    let c = p[i];
    i += 1;
    match c {
        b'%' => (i + 1).min(p.len()),
        b'[' => {
            if p.get(i) == Some(&b'^') {
                i += 1;
            }
            loop {
                // The first character of a set is never its end: `[]]`.
                if i >= p.len() {
                    return p.len();
                }
                let c = p[i];
                i += 1;
                if c == b'%' && i < p.len() {
                    i += 1;
                }
                match p.get(i) {
                    Some(b']') => return i + 1,
                    Some(_) => {}
                    None => return p.len(),
                }
            }
        }
        _ => i,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use mlua::{LuaOptions, StdLib};

    /// A state with the wrappers installed and an invocation running with a
    /// deadline far away, so only the argument limits can refuse a call.
    fn state() -> (Lua, Arc<Budget>) {
        let libs = StdLib::STRING | StdLib::TABLE | StdLib::MATH | StdLib::UTF8;
        let lua = Lua::new_with(libs, LuaOptions::new()).unwrap();
        let budget = Budget::new();
        install(&lua, &budget).unwrap();
        budget.start(Duration::from_secs(600));
        (lua, budget)
    }

    /// Runs `code` after `setup`; true when a wrapper refused a call.
    fn refused(setup: &str, code: &str) -> bool {
        let (lua, budget) = state();
        lua.load(setup).exec().unwrap();
        let result = lua.load(code).exec();
        assert_eq!(result.is_err(), budget.exceeded(), "{result:?}");
        budget.exceeded()
    }

    #[test]
    fn table_functions_refuse_large_tables() {
        let big = "big = {} for i = 1, 16385 do big[i] = i end small = { 3, 1, 2 }";
        let by = "function by(a, b) return a < b end";
        let setup = format!("{big} {by}");
        assert!(refused(&setup, "table.sort(big, by)"));
        assert!(!refused(&setup, "table.sort(small, by)"));
        assert!(refused(&setup, "table.insert(big, 1, 0)"));
        assert!(!refused(&setup, "table.insert(big, 0)"));
        assert!(!refused(&setup, "table.insert(small, 1, 0)"));
        assert!(refused(&setup, "table.remove(big, 1)"));
        assert!(!refused(&setup, "table.remove(big)"));
        assert!(refused(&setup, "table.unpack(big)"));
        assert!(!refused(&setup, "table.unpack(big, 1, 16384)"));
        assert!(refused(&setup, "table.move(big, 1, 16385, 2)"));
        assert!(!refused(&setup, "table.move(big, 1, 16384, 2)"));
    }

    #[test]
    fn sorting_without_a_comparison_function_is_bounded_by_key_length() {
        let strings =
            |n: usize, key: &str| format!("t = {{}} for i = 1, {n} do t[i] = {key} .. i end");
        assert!(!refused(
            &strings(100, "string.rep('k', 300)"),
            "table.sort(t)"
        ));
        assert!(refused(
            &strings(4096, "string.rep('k', 300)"),
            "table.sort(t)"
        ));
        // NUL bytes are far slower to compare than other bytes.
        assert!(!refused(
            &strings(64, "string.rep('k', 2000)"),
            "table.sort(t)"
        ));
        assert!(refused(
            &strings(64, "string.rep('\\0', 2000)"),
            "table.sort(t)"
        ));
        // Numbers compare in constant time.
        let numbers = "t = {} for i = 1, 8192 do t[i] = -i end";
        assert!(!refused(numbers, "table.sort(t)"));
    }

    #[test]
    fn string_functions_refuse_long_arguments_and_results() {
        let setup = "long = string.rep('x', 65536) .. 'x'";
        assert!(refused(setup, "string.upper(long)"));
        assert!(refused(setup, "long:upper()"));
        assert!(refused(setup, "utf8.len(long)"));
        assert!(refused(setup, "tonumber(long)"));
        assert!(!refused(setup, "string.upper('x')"));
        assert!(refused(setup, "string.rep('x', 65537)"));
        assert!(refused(setup, "string.rep('', 1e15)"));
        assert!(refused(setup, "string.rep('ab', 30000, ',')"));
        // Numbers are patterns too.
        assert!(refused(
            setup,
            "string.rep('1', 60000):gsub(12345678901, '')"
        ));
        assert!(!refused(
            setup,
            "string.rep('1', 6000):gsub(12345678901, '')"
        ));
        assert!(!refused(setup, "string.rep('ab', 20000, ',')"));
        assert!(refused(
            setup,
            "local s = string.rep('x', 40000) table.concat({ s, s })"
        ));
        assert!(!refused(
            setup,
            "local s = string.rep('x', 30000) table.concat({ s, s })"
        ));
        // Library calls nested deeper than MAX_NATIVE_DEPTH.
        let nest = "local function f(s) return (string.gsub(s, '.', f)) end f('ab')";
        assert!(refused("", nest));
    }

    #[test]
    fn removed_string_functions_are_gone_from_the_shared_table() {
        let (lua, _) = state();
        for name in REMOVED {
            let code = format!("return string.{name} == nil and ('').{name} == nil");
            assert!(lua.load(code).eval::<bool>().unwrap(), "{name}");
        }
    }

    fn work(subject: usize, pattern: &str, search: Search) -> u128 {
        pattern_work(subject, pattern.as_bytes(), search, false)
    }

    #[test]
    fn class_end_follows_lstrlib() {
        assert_eq!(class_end(b"a*", 0), 1);
        assert_eq!(class_end(b"%a*", 0), 2);
        assert_eq!(class_end(b"[abc]*", 0), 5);
        assert_eq!(class_end(b"[]]x", 0), 3);
        assert_eq!(class_end(b"[^]]x", 0), 4);
        assert_eq!(class_end(b"[%]]x", 0), 4);
        assert_eq!(class_end(b"[abc", 0), 4);
        assert_eq!(class_end(b"%", 0), 1);
    }

    #[test]
    fn backtracking_items_are_counted() {
        assert_eq!(backtracking_items(b"abc"), (0, 0));
        assert_eq!(backtracking_items(b"a*b"), (1, 0));
        assert_eq!(backtracking_items(b"a*"), (0, 0));
        assert_eq!(backtracking_items(b"(a*)"), (0, 0));
        assert_eq!(backtracking_items(b"a*$"), (1, 0));
        assert_eq!(backtracking_items(b"(.*)$"), (0, 0));
        assert_eq!(backtracking_items(b"%s*(.-)%s*$"), (3, 0));
        assert_eq!(backtracking_items(b"a?a?aa"), (0, 2));
        assert_eq!(backtracking_items(b"%b()x"), (1, 0));
        assert_eq!(backtracking_items(b"(a)%1"), (1, 0));
        assert_eq!(backtracking_items(b"%f[%w]%w+"), (0, 0));
        assert_eq!(backtracking_items(b"[a*]x"), (0, 0));
        assert_eq!(backtracking_items(b"%**x"), (1, 0));
    }

    #[test]
    fn pattern_work_grows_with_backtracking() {
        // Literal and trailing-quantifier patterns are linear.
        assert!(work(65536, "abc", Search::Gsub) <= MAX_PATTERN_WORK);
        assert!(work(4096, "%s+", Search::Gsub) <= MAX_PATTERN_WORK);
        assert!(work(4096, "^Bearer%s+(.+)$", Search::Match) <= MAX_PATTERN_WORK);
        // One backtracking item over a header value is quadratic.
        assert!(work(4096, "a*b", Search::Find) > MAX_PATTERN_WORK);
        assert!(work(4096, "^%s*(.-)%s*$", Search::Match) > MAX_PATTERN_WORK);
        // gmatch ignores the anchor.
        assert!(work(4096, "^a*b", Search::Gmatch) > work(4096, "^a*b", Search::Find));
        // Plain finds compare the needle everywhere.
        assert_eq!(pattern_work(9, b"ab", Search::Find, true), 20);
    }
}
