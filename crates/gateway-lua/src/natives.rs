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
//!    that no single call takes more than about two milliseconds;
//! 3. refuses library calls nested deeper than [`MAX_NATIVE_DEPTH`].
//!
//! The string metatable's `__index` is the global `string` table, so method
//! calls such as `(''):rep(n)` reach the same wrappers as `string.rep(n)`.
//! `tonumber` and the iterators `utf8.codes` returns are wrapped too; the
//! iterators of `string.gmatch`, `ipairs` and `pairs` do bounded work per
//! call whatever their arguments.
//! A refusal is a budget failure, like an exhausted instruction budget.
//! `string.dump`, `string.pack`, `string.packsize` and `string.unpack` are
//! removed altogether. The base functions and every `math` function run in
//! constant time, but they are wrapped too (without the string length
//! limit): one passed as a `gsub` replacement or a `table.sort` comparator
//! is called once per match or comparison, and must check the deadline on
//! each call. The iterators that `string.gmatch`, `ipairs` and `pairs`
//! return are not wrapped and are not covered (see the README).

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
/// `gsub`), estimated by [`pattern_work`].
///
/// Calibrated against the vendored Lua 5.4 in a release build on an Apple
/// M4: a step costs at most about 2.3 ns (the worst shapes are one
/// backtracking item over a long run, such as `a*b` or `(.-)x` on `aaa...`).
/// The slowest search allowed took 1.3 ms (`a*b` on 718 `a`s; 2.2 ms on the
/// efficiency cores), so about 5 ms on a machine four times slower: within
/// the 10 ms invocation budget. Common patterns on 8 KiB header values stay
/// well below the limit (see the tests).
pub(crate) const MAX_PATTERN_WORK: u128 = 3 << 18;

/// Steps charged per start position of a search, and per match of `gsub`:
/// resetting the match state and, for `gsub`, adding the result.
const START_COST: u128 = 8;

/// Steps charged per `%` escape of a `gsub` replacement string, per match.
const ESCAPE_COST: u128 = 8;

/// Steps charged per match of `gsub` when a number may be formatted for
/// every match: a position capture `()` copied with `%1`, or a value from a
/// replacement table. Formatting a number costs about 200 ns.
const FORMAT_COST: u128 = 96;

/// At most this many distinct character classes of one pattern, each at
/// most this long, are compared against the subject (see [`Runs`]); others
/// are assumed to match every byte.
const MAX_SCANNED_CLASSES: usize = 8;
const MAX_SCANNED_CLASS_LEN: usize = 64;

/// Worst-case cost of one `table.sort` without a comparison function,
/// estimated by [`sort_work`].
pub(crate) const MAX_SORT_WORK: u128 = 1 << 22;

/// Deepest nesting of library calls (a `gsub` callback calling `gsub`, ...).
pub(crate) const MAX_NATIVE_DEPTH: u32 = 8;

/// String functions that are removed: `dump` returns bytecode, and the
/// binary packing functions are not needed for header plugins.
const REMOVED: [&str; 4] = ["dump", "pack", "packsize", "unpack"];

/// Base functions wrapped by [`install`] besides `tonumber`. `error` is left
/// as it is: it never returns, so it cannot be called in a loop, and a
/// wrapper would drop the position it adds to its message.
const BASE_WRAPPED: [&str; 11] = [
    "assert", "ipairs", "next", "pairs", "rawequal", "rawget", "rawlen", "rawset", "select",
    "tostring", "type",
];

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
    // The other base functions and every `math` function take constant time
    // per call, but a `string.gsub` replacement or a `table.sort` comparator
    // is called once per match or comparison, and a C function does not run
    // VM instructions for the hook to count: 64 K calls of `tostring` took
    // 6 to 16 ms. The wrapper checks the deadline on every call. Strings are
    // not length-checked: `type`, `rawlen`, `rawequal` and `tostring` never
    // scan one in a way that costs more than the VM's own comparison.
    for name in BASE_WRAPPED {
        let original: Function = globals.raw_get(name)?;
        globals.raw_set(name, wrap(lua, budget, original, Rule::Plain, false)?)?;
    }
    let math: Table = globals.raw_get("math")?;
    let mut functions = Vec::new();
    for pair in math.pairs::<String, Value>() {
        if let (name, Value::Function(f)) = pair? {
            functions.push((name, f));
        }
    }
    for (name, original) in functions {
        // Numbers given as strings are parsed, so long strings are refused.
        math.raw_set(name, wrap(lua, budget, original, Rule::Plain, true)?)?;
    }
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
                // Numbers are converted to strings, as the library does.
                let (Some(subject), Some(pattern)) =
                    (lua.coerce_string(arg(0))?, lua.coerce_string(arg(1))?)
                else {
                    return Ok(true);
                };
                let pattern = pattern.as_bytes();
                let plain = search == Search::Find && is_truthy(args.get(3));
                // `find` and `match` start at their `init` argument when
                // it is given, not at the start of the subject.
                let from_start = search == Search::Gsub || arg(2).is_nil();
                let per_match = match (search, arg(2)) {
                    (Search::Gsub, Value::Table(_)) => FORMAT_COST,
                    // The callback is Lua code, counted by the hook.
                    (Search::Gsub, Value::Function(_)) => 0,
                    (Search::Gsub, other) => match lua.coerce_string(other)? {
                        Some(r) => replacement_cost(&r.as_bytes(), &pattern),
                        None => 0,
                    },
                    _ => 0,
                };
                let search = PatternSearch {
                    search,
                    plain,
                    from_start,
                    per_match,
                };
                pattern_work(&subject.as_bytes(), &pattern, search) <= MAX_PATTERN_WORK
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

/// How a pattern function was called, beyond its subject and pattern.
#[derive(Debug, Clone, Copy)]
struct PatternSearch {
    search: Search,
    /// `find` with `plain` set: a substring search.
    plain: bool,
    /// The search starts at the beginning of the subject (no `init`).
    from_start: bool,
    /// Steps to add a `gsub` replacement, per match.
    per_match: u128,
}

/// Worst-case steps of a Lua pattern search over `subject` (`lstrlib.c`).
///
/// A search tries the pattern at every start position (once when anchored
/// with `^`; `gmatch` never anchors). Along one try, every item that can
/// backtrack makes the matcher try the rest of the pattern once per
/// position it may end at, so the tries multiply, and each try walks at
/// most the whole pattern:
///
/// `work = F · m · ∏ tries of the other items
///         + starts · (START_COST + per_match) + n · m`
///
/// where `F` is the tries of the first item summed over all start
/// positions when the pattern starts with a backtracking item, and the
/// number of start positions otherwise; `n` is the subject length + 1 and `m` the pattern length. Each item's
/// tries are bounded by what it can match in this subject:
///
/// - `x*`, `x+`, `x-`: one try per byte of the longest run of subject bytes
///   the class `x` matches, plus one; `n` for `.`.
/// - `x?`: two tries, or one if `x` matches no byte of the subject.
/// - `%b` and back-references: one try, but each scans up to `n` bytes.
/// - When the first item of the pattern backtracks, its tries summed over
///   all start positions are the sum of the runs starting at each of them:
///   `n + Σ L(L+1)/2` over the maximal runs `L`, or the run at the start of
///   the subject for an anchored search.
///
/// An item followed by a rest of the pattern that matches anywhere (see
/// [`never_backtracks`]) succeeds on its first try and is not counted: it
/// expands once per match, over at most the whole subject in total, which
/// the last term covers. Plain finds compare the needle at every position.
///
/// The estimate is computed from the subject length alone first; only if
/// that is over the limit are the subject's runs scanned.
fn pattern_work(subject: &[u8], pattern: &[u8], call: PatternSearch) -> u128 {
    let n = subject.len() as u128 + 1;
    let m = pattern.len().max(1) as u128;
    if call.plain {
        return n * m;
    }
    let (body, anchored) = match pattern.split_first() {
        Some((b'^', rest)) if call.search != Search::Gmatch => (rest, true),
        _ => (pattern, false),
    };
    let starts = if anchored { 1 } else { n };
    let linear = starts * (START_COST + call.per_match) + n * m;
    let (items, leads) = backtracking_items(body);
    let by_length = tries_product(starts * m, &items, |item| match item {
        Item::Optional(_) => 2,
        Item::Scan | Item::Repeat(_) => n,
    });
    if by_length.saturating_add(linear) <= MAX_PATTERN_WORK {
        return by_length + linear;
    }
    let mut runs = Runs::new(subject);
    let (first, rest) = match items.split_first() {
        Some((&Item::Repeat(class), rest)) if leads => {
            let run = runs.of(class);
            match (anchored, call.from_start) {
                (true, true) => (run.at_start + 1, rest),
                (true, false) => (run.longest + 1, rest),
                (false, _) => (n + run.total, rest),
            }
        }
        _ => (starts, &items[..]),
    };
    let content = tries_product(first * m, rest, |item| match item {
        Item::Scan => n,
        Item::Repeat(class) => runs.of(class).longest + 1,
        Item::Optional(class) => (runs.of(class).longest + 1).min(2),
    });
    content.saturating_add(linear)
}

/// `work` times the tries of every item; saturates once over the limit.
fn tries_product<'p>(
    mut work: u128,
    items: &[Item<'p>],
    mut tries: impl FnMut(Item<'p>) -> u128,
) -> u128 {
    for &item in items {
        work = work.saturating_mul(tries(item));
        if work > MAX_PATTERN_WORK {
            return u128::MAX;
        }
    }
    work
}

/// Steps to add one `gsub` replacement string: each `%` escape copies a
/// capture, or formats a position capture; other bytes are copied in bulk.
fn replacement_cost(replacement: &[u8], pattern: &[u8]) -> u128 {
    let mut escapes = 0u128;
    let mut i = 0;
    while i < replacement.len() {
        if replacement[i] == b'%' {
            escapes += 1;
            i += 1;
        }
        i += 1;
    }
    let position_capture = pattern.windows(2).any(|w| w == b"()");
    let per_escape = if position_capture {
        FORMAT_COST
    } else {
        ESCAPE_COST
    };
    escapes * per_escape + (replacement.len() as u128).div_ceil(8)
}

/// A pattern item that can make the matcher try the rest more than once,
/// or scan far.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Item<'p> {
    /// `%bxy` or a back-reference `%1`-`%9`.
    Scan,
    /// A single-character class with `*`, `+` or `-`.
    Repeat(&'p [u8]),
    /// A single-character class with `?`.
    Optional(&'p [u8]),
}

/// The items of a pattern that can backtrack, following the syntax of
/// `lstrlib.c`'s `match`, and whether the first of them is also the first
/// item that consumes subject bytes (only captures and `%f` before it).
fn backtracking_items(p: &[u8]) -> (Vec<Item<'_>>, bool) {
    let mut items = Vec::new();
    let mut leads = false;
    let mut consumed = false;
    let mut i = 0;
    while i < p.len() {
        match (p[i], p.get(i + 1)) {
            (b'(' | b')', _) => i += 1,
            (b'$', None) => i += 1,
            (b'%', Some(b'b')) => {
                items.push(Item::Scan);
                consumed = true;
                i += 4;
            }
            (b'%', Some(b'f')) => i = class_end(p, i + 2),
            (b'%', Some(d)) if d.is_ascii_digit() => {
                items.push(Item::Scan);
                consumed = true;
                i += 2;
            }
            _ => {
                let end = class_end(p, i);
                let class = &p[i..end];
                let first = !consumed;
                consumed = true;
                let item = match p.get(end) {
                    Some(b'*' | b'+' | b'-') => Item::Repeat(class),
                    Some(b'?') => Item::Optional(class),
                    _ => {
                        i = end;
                        continue;
                    }
                };
                if !never_backtracks(p, i, end) {
                    leads |= items.is_empty() && first;
                    items.push(item);
                }
                i = end + 1;
            }
        }
    }
    (items, leads)
}

/// The quantified item `p[item..quantifier]` succeeds on its first try,
/// because the rest of the pattern matches wherever that try leaves it: see
/// [`always_matches`]. `.*` and `.+` first try the end of the subject, so a
/// final `$` after them matches too. `.-` followed only by `)`s and `$`
/// tries every position up to the end, but each try is one comparison and
/// the last one succeeds.
fn never_backtracks(p: &[u8], item: usize, quantifier: usize) -> bool {
    let rest = &p[quantifier + 1..];
    let dot = &p[item..quantifier] == b".";
    if always_matches(rest, dot && matches!(p[quantifier], b'*' | b'+')) {
        return true;
    }
    let closes = |r: &[u8]| r.iter().all(|&b| b == b')');
    dot && p[quantifier] == b'-' && rest.last() == Some(&b'$') && closes(&rest[..rest.len() - 1])
}

/// `rest` matches at any subject position: it holds only captures and items
/// that may match nothing (`x*`, `x-`, `x?`), and when it ends with the end
/// anchor `$`, it can reach the end of the subject (`at_end`, or a `.*` or
/// `.-` in `rest`). The matcher backtracks through every choice, so it
/// finds that match; its own backtracking items are counted separately.
fn always_matches(rest: &[u8], mut at_end: bool) -> bool {
    let mut i = 0;
    while i < rest.len() {
        match (rest[i], rest.get(i + 1)) {
            (b'(' | b')', _) => i += 1,
            (b'$', None) => return at_end,
            (b'%', Some(b'b' | b'f' | b'0'..=b'9')) => return false,
            _ => {
                let end = class_end(rest, i);
                match rest.get(end) {
                    Some(b'*' | b'-' | b'?') => {
                        at_end |= &rest[i..end] == b"." && rest[end] != b'?';
                        i = end + 1;
                    }
                    _ => return false,
                }
            }
        }
    }
    true
}

/// Index after the single-character class starting at `i` (`x`, `%x` or a
/// `[set]`), like `classEnd` in `lstrlib.c`. A malformed class ends at the
/// end of the pattern (the search itself then raises the error).
fn class_end(p: &[u8], mut i: usize) -> usize {
    let Some(&c) = p.get(i) else {
        return p.len();
    };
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

/// What a character class can match in one subject.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Run {
    /// The longest run of consecutive subject bytes in the class.
    longest: u128,
    /// The length of the run at the start of the subject.
    at_start: u128,
    /// The sum, over every start position, of the run starting there.
    total: u128,
}

/// The runs of the classes of one pattern in one subject, each class
/// scanned once.
struct Runs<'s, 'p> {
    subject: &'s [u8],
    scanned: Vec<(&'p [u8], Run)>,
}

impl<'s, 'p> Runs<'s, 'p> {
    fn new(subject: &'s [u8]) -> Self {
        Self {
            subject,
            scanned: Vec::new(),
        }
    }

    fn of(&mut self, class: &'p [u8]) -> Run {
        let len = self.subject.len() as u128;
        let everything = Run {
            longest: len,
            at_start: len,
            total: len * (len + 1) / 2,
        };
        if let Some(&(_, run)) = self.scanned.iter().find(|(c, _)| *c == class) {
            return run;
        }
        if class == b"."
            || self.scanned.len() >= MAX_SCANNED_CLASSES
            || class.len() > MAX_SCANNED_CLASS_LEN
        {
            return everything;
        }
        let in_class: [bool; 256] = std::array::from_fn(|c| class_matches(c as u8, class));
        let mut run = Run {
            longest: 0,
            at_start: 0,
            total: 0,
        };
        let mut current = 0u128;
        for (i, &b) in self.subject.iter().enumerate() {
            if in_class[usize::from(b)] {
                current += 1;
                // A run of length L adds 1 + 2 + ... + L.
                run.total += current;
                run.longest = run.longest.max(current);
                if current == i as u128 + 1 {
                    run.at_start = current;
                }
            } else {
                current = 0;
            }
        }
        self.scanned.push((class, run));
        run
    }
}

/// Byte `c` is in the single-character class `class`, like `singlematch` in
/// `lstrlib.c`. The `%a`-style classes use the C library's `<ctype.h>`,
/// which may depend on the locale for bytes above 127: such bytes count as
/// matching every class but a literal, which can only overestimate a run.
fn class_matches(c: u8, class: &[u8]) -> bool {
    match class {
        [literal] if *literal != b'.' => *literal == c,
        _ if !c.is_ascii() => true,
        [b'.'] => true,
        [b'%', cl] => escape_matches(c, *cl),
        [b'[', ..] => set_matches(c, class),
        // A malformed class: the search raises an error when it gets there.
        _ => true,
    }
}

/// `match_class` in `lstrlib.c`, for an ASCII byte `c`.
fn escape_matches(c: u8, cl: u8) -> bool {
    let res = match cl.to_ascii_lowercase() {
        b'a' => c.is_ascii_alphabetic(),
        b'c' => c.is_ascii_control(),
        b'd' => c.is_ascii_digit(),
        b'g' => c.is_ascii_graphic(),
        b'l' => c.is_ascii_lowercase(),
        b'p' => c.is_ascii_punctuation(),
        // C's `isspace` includes the vertical tab, Rust's does not.
        b's' => c.is_ascii_whitespace() || c == 0x0b,
        b'u' => c.is_ascii_uppercase(),
        b'w' => c.is_ascii_alphanumeric(),
        b'x' => c.is_ascii_hexdigit(),
        b'z' => c == 0,
        _ => return cl == c,
    };
    if cl.is_ascii_lowercase() { res } else { !res }
}

/// `matchbracketclass` in `lstrlib.c`: `set` runs from `[` to its `]`.
fn set_matches(c: u8, set: &[u8]) -> bool {
    let end = set.len() - 1;
    let (mut p, sig) = if set.get(1) == Some(&b'^') {
        (1, false)
    } else {
        (0, true)
    };
    loop {
        p += 1;
        if p >= end {
            return !sig;
        }
        if set[p] == b'%' {
            p += 1;
            if escape_matches(c, set[p]) {
                return sig;
            }
        } else if set[p + 1] == b'-' && p + 2 < end {
            p += 2;
            if set[p - 2] <= c && c <= set[p] {
                return sig;
            }
        } else if set[p] == c {
            return sig;
        }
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
    fn every_function_the_environment_offers_checks_the_deadline() {
        // A base or `math` function passed as a `gsub` replacement or a
        // `table.sort` comparator runs once per match or comparison, with
        // nothing but its own deadline check in between. `error` alone is
        // left out: it never returns, so it cannot be called in a loop.
        let (lua, budget) = state();
        budget.stop();
        let globals = lua.globals();
        let math: Table = globals.raw_get("math").unwrap();
        let mut functions: Vec<(String, Function)> = Vec::new();
        for name in crate::sandbox::BASE.into_iter().filter(|n| *n != "error") {
            functions.push((name.to_string(), globals.raw_get(name).unwrap()));
        }
        for pair in math.pairs::<String, Value>() {
            if let (name, Value::Function(f)) = pair.unwrap() {
                functions.push((format!("math.{name}"), f));
            }
        }
        assert!(functions.len() > 30, "{} functions", functions.len());
        for (name, function) in functions {
            let result = function.call::<MultiValue>(());
            assert!(result.is_err() && budget.exceeded(), "{name}: {result:?}");
            budget.start(Duration::from_secs(600));
            budget.stop();
        }
    }

    #[test]
    fn wrapped_base_and_math_functions_keep_their_results() {
        let (lua, _) = state();
        let result: String = lua
            .load(
                "local t = { 10, 20, 30 }\n\
                 local ks = {} for k, v in pairs(t) do ks[#ks + 1] = k .. '=' .. v end\n\
                 local is = {} for i, v in ipairs(t) do is[#is + 1] = i .. '=' .. v end\n\
                 return table.concat({ type(t), type(nil), tostring(12), tostring(1.5), tostring(nil),\n\
                   rawlen(t), rawlen('abc'), tostring(rawequal(t, t)), tostring(rawequal(1, 1.0)),\n\
                   rawget(t, 2), rawset(t, 4, 40)[4], select('#', nil, nil), select(-1, 1, 2, 3),\n\
                   select('#'), tostring(next({})), next({ 5 }), assert(7, 'm'), tonumber('0x10'),\n\
                   math.max(3, 9, 4), math.floor(2.7), math.tointeger(8.0), tostring(math.huge),\n\
                   math.type(1), math.type(1.5), tostring(math.type('x')), (math.fmod(7, 3)),\n\
                   table.concat(ks, ','), table.concat(is, ',') }, ' ')",
            )
            .eval()
            .unwrap();
        assert_eq!(
            result,
            "table nil 12 1.5 nil 3 3 true true 20 40 2 3 0 nil 1 7 16 9 2 8 inf integer float nil 1 1=10,2=20,3=30 1=10,2=20,3=30"
        );
        // Errors keep their message; the budget is untouched.
        let message = lua
            .load("return assert(false, 'boom')")
            .exec()
            .unwrap_err()
            .to_string();
        assert!(message.contains("boom"), "{message}");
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

    /// Header-sized values (8 KiB) with realistic content, as globals.
    const HEADER_VALUES: &str = "
        words = ('text/html, application/xhtml+xml;  q=0.9, image/avif, */*; q=0.8 ')
            :rep(200):sub(1, 8188)
        padded = '  ' .. words .. '  '
        ua = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) '
            .. 'Chrome/120.0.6099.109 Safari/537.36, '):rep(80):sub(1, 8192)
        kv = 'session=' .. ('eyJhbGciOiJSUzI1NiJ9.AbCdEf-0123456789_'):rep(300):sub(1, 8184)
    ";

    #[test]
    fn common_patterns_are_allowed_on_header_sized_values() {
        for code in [
            "padded:match('^%s*(.-)%s*$')",
            "kv:match('^(%w+)=(.*)$')",
            "ua:match('(%d+)%.(%d+)')",
            "for a, b in ua:gmatch('(%d+)%.(%d+)') do end",
            "ua:gsub('[^%w]', '_')",
            "ua:find('Chrome/120', 1, true)",
            "ua:find('Chrome/120')",
            "for item in words:gmatch('%s*([^,]+)') do end",
            "words:gsub('%s+', ' ')",
            "('Bearer ' .. kv):match('^Bearer%s+(.+)$')",
            "words:gsub('(%w+)', '<%1>')",
            // `slow_native_calls_hit_the_deadline` needs this slow call to be
            // allowed: its deadline, not this limit, must end the loop.
            "string.rep('a', 60000):find('%d')",
        ] {
            assert!(!refused(HEADER_VALUES, code), "{code}");
        }
    }

    #[test]
    fn adversarial_header_values_are_refused() {
        for code in [
            // Quadratic on a long run of spaces, digits or `a`s.
            "('a' .. (' '):rep(8190) .. 'b'):match('^%s*(.-)%s*$')",
            "('1'):rep(8192):match('(%d+)%.(%d+)')",
            "('a'):rep(8192):find('a*b')",
            "('a'):rep(8192):gsub('a-b', '')",
            "('a'):rep(4096):find('a*a*b')",
            // Replacements cost work per match: position captures and table
            // values that are numbers are formatted every time.
            "('a'):rep(65536):gsub('()', '%1')",
            "('a'):rep(65536):gsub('a', { a = 1 })",
            "('a'):rep(8192):gsub('', ('%0'):rep(100))",
        ] {
            assert!(refused("", code), "{code}");
        }
    }

    #[test]
    fn malformed_patterns_raise_ordinary_errors() {
        for pattern in ["%f", "%", "[a", "[%", "%b", "%bx", "(", "%1", "a%f"] {
            let code = format!("('abc'):find('{pattern}')");
            let (lua, budget) = state();
            assert!(lua.load(&code).exec().is_err(), "{pattern}");
            assert!(!budget.exceeded(), "{pattern}");
        }
    }

    fn call(search: Search) -> PatternSearch {
        PatternSearch {
            search,
            plain: false,
            from_start: true,
            per_match: 0,
        }
    }

    fn work(subject: &[u8], pattern: &str, search: Search) -> u128 {
        pattern_work(subject, pattern.as_bytes(), call(search))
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

    /// (`*`/`+`/`-` items and scans, `?` items, first item leads).
    fn counts(p: &[u8]) -> (usize, usize, bool) {
        let (items, leads) = backtracking_items(p);
        let optional = items
            .iter()
            .filter(|i| matches!(i, Item::Optional(_)))
            .count();
        (items.len() - optional, optional, leads)
    }

    #[test]
    fn backtracking_items_are_counted() {
        assert_eq!(counts(b"abc"), (0, 0, false));
        assert_eq!(counts(b"a*b"), (1, 0, true));
        assert_eq!(counts(b"xa*b"), (1, 0, false));
        assert_eq!(counts(b"(%d+)%.(%d+)"), (1, 0, true));
        assert_eq!(counts(b"a*"), (0, 0, false));
        assert_eq!(counts(b"(a*)"), (0, 0, false));
        assert_eq!(counts(b"a*$"), (1, 0, true));
        assert_eq!(counts(b"(.*)$"), (0, 0, false));
        assert_eq!(counts(b".-$"), (0, 0, false));
        assert_eq!(counts(b".-a$"), (1, 0, true));
        assert_eq!(counts(b"a*b*c?"), (0, 0, false));
        // The leading `%s*` of the trim idiom: `(.-)%s*$` matches anywhere.
        assert_eq!(counts(b"%s*(.-)%s*$"), (2, 0, false));
        assert_eq!(counts(b"%s*(a-)%s*$"), (3, 0, true));
        assert_eq!(counts(b"a?a?aa"), (0, 2, true));
        assert_eq!(counts(b"%b()x"), (1, 0, false));
        assert_eq!(counts(b"(a)%1"), (1, 0, false));
        assert_eq!(counts(b"%f[%w]%w+"), (0, 0, false));
        assert_eq!(counts(b"%f[%w]%w+x"), (1, 0, true));
        assert_eq!(counts(b"[a*]x"), (0, 0, false));
        assert_eq!(counts(b"%**x"), (1, 0, true));
    }

    #[test]
    fn classes_match_the_bytes_lua_matches() {
        let (lua, _) = state();
        let lua_matches: Function = lua
            .load("return function(c, class) return string.find(string.char(c), '^' .. class .. '$') ~= nil end")
            .eval()
            .unwrap();
        let classes: [&[u8]; 30] = [
            b".",
            b"a",
            b"%a",
            b"%A",
            b"%c",
            b"%d",
            b"%D",
            b"%g",
            b"%l",
            b"%p",
            b"%s",
            b"%S",
            b"%u",
            b"%w",
            b"%W",
            b"%x",
            b"%z",
            b"%Z",
            b"%.",
            b"%]",
            b"[^%w]",
            b"[a-z]",
            b"[^a-z0-9]",
            b"[%w_%-]",
            b"[]]",
            b"[^]]",
            b"[a-]",
            b"[%a-%d]",
            b"[z-a]",
            b"[\x00-\x1f]",
        ];
        for class in classes {
            for c in 0..=255u8 {
                let expected: bool = lua_matches
                    .call((c, lua.create_string(class).unwrap()))
                    .unwrap();
                let ours = class_matches(c, class);
                // Bytes above 127 may count as matching when Lua says no.
                assert!(ours == expected || (!c.is_ascii() && ours), "{class:?} {c}");
            }
        }
    }

    #[test]
    fn pattern_work_follows_the_subject() {
        let a = |n: usize| vec![b'a'; n];
        // Literal and trailing-quantifier patterns are linear.
        assert!(work(&a(32768), "abc", Search::Gsub) <= MAX_PATTERN_WORK);
        assert!(work(&a(65536), "abc", Search::Gsub) > MAX_PATTERN_WORK);
        assert!(work(&a(8192), "%s+", Search::Gsub) <= MAX_PATTERN_WORK);
        assert!(work(&a(8192), "^Bearer%s+(.+)$", Search::Match) <= MAX_PATTERN_WORK);
        // One backtracking item over a long run is quadratic ...
        assert!(work(&a(4096), "a*b", Search::Find) > MAX_PATTERN_WORK);
        assert!(work(&a(256), "a*b", Search::Find) <= MAX_PATTERN_WORK);
        // ... but not when the subject has no such run.
        assert!(work(&vec![b'b'; 8192], "a*b", Search::Find) <= MAX_PATTERN_WORK);
        let spaced: Vec<u8> = b"ab  ".repeat(2048);
        assert!(work(&spaced, "^%s*(.-)%s*$", Search::Match) <= MAX_PATTERN_WORK);
        let mut spaces = vec![b' '; 8192];
        spaces[0] = b'a';
        assert!(work(&spaces, "^%s*(.-)%s*$", Search::Match) > MAX_PATTERN_WORK);
        // An anchored search with `init` may start inside a run.
        let mut late = a(4096);
        late[0] = b'b';
        let anchored = PatternSearch {
            from_start: false,
            ..call(Search::Find)
        };
        assert!(work(&late, "^a*a*c", Search::Find) <= MAX_PATTERN_WORK);
        assert!(pattern_work(&late, b"^a*a*c", anchored) > MAX_PATTERN_WORK);
        // gmatch ignores the anchor.
        assert!(work(&a(256), "^a*b", Search::Gmatch) > work(&a(256), "^a*b", Search::Find));
        // Replacements are charged per match.
        assert_eq!(replacement_cost(b"_", b"x"), 1);
        assert_eq!(replacement_cost(b"<%1>", b"(x)"), ESCAPE_COST + 1);
        assert_eq!(replacement_cost(b"%%%1", b"()"), 2 * FORMAT_COST + 1);
        // Plain finds compare the needle everywhere.
        let plain = PatternSearch {
            plain: true,
            ..call(Search::Find)
        };
        assert_eq!(pattern_work(&a(9), b"ab", plain), 20);
    }

    /// The longest subject of `unit` repeated (up to 64 KiB) on which the
    /// search is allowed.
    fn longest_allowed(unit: &str, pattern: &str, search: Search) -> usize {
        let allowed =
            |n: usize| work(&unit.as_bytes().repeat(n), pattern, search) <= MAX_PATTERN_WORK;
        let (mut lo, mut hi) = (0, MAX_NATIVE_BYTES / unit.len() + 1);
        while hi - lo > 1 {
            let mid = (lo + hi) / 2;
            if allowed(mid) { lo = mid } else { hi = mid }
        }
        lo * unit.len()
    }

    #[test]
    fn the_slowest_allowed_searches_end_quickly() {
        // Adversarial shapes at the longest subject the limit allows. They
        // take about 2 ms in a release build; the bound only catches an
        // estimate that is wrong by an order of magnitude or more.
        let cases = [
            ("a", "a*b", Search::Find),
            ("a", "(.-)x", Search::Match),
            ("a", "a*a*b", Search::Find),
            ("a", "a?a?a?a?a?a?a?a?aaaaaaaab", Search::Find),
            ("a,", "(.-),(.-)x", Search::Match),
            (" ", "^%s*(.-)%s*$x", Search::Match),
            ("1", "(%d+)%.(%d+)", Search::Find),
            ("(", "%b()", Search::Find),
            ("a", "(a*)%1b", Search::Match),
            ("a", "[%w%s%p]*x", Search::Find),
            ("a", "a", Search::Gsub),
        ];
        let (lua, budget) = state();
        for (unit, pattern, search) in cases {
            let len = longest_allowed(unit, pattern, search);
            let call = match search {
                Search::Gsub => format!("gsub(s, '{pattern}', '')"),
                Search::Find => format!("find(s, '{pattern}')"),
                _ => format!("match(s, '{pattern}')"),
            };
            let code = format!("return function(s) return string.{call} end");
            let run: Function = lua.load(&code).eval().unwrap();
            let subject = lua.create_string(unit.repeat(len / unit.len())).unwrap();
            // The fastest of three runs, so that a busy machine does not
            // make the test fail.
            let fastest = (0..3)
                .map(|_| {
                    let started = Instant::now();
                    run.call::<()>(subject.clone()).unwrap();
                    started.elapsed()
                })
                .min()
                .unwrap();
            assert!(!budget.exceeded(), "{pattern} on {len} bytes was refused");
            assert!(
                fastest < Duration::from_millis(100),
                "{pattern} on {len} bytes took {fastest:?}"
            );
        }
    }
}
