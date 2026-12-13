//! One Lua state per bundle per worker thread, and one invocation.

use std::collections::hash_map::RandomState;
use std::hash::{BuildHasher, Hasher};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use mlua::chunk::ChunkMode;
use mlua::{
    Error as LuaError, Function, HookTriggers, Lua, LuaOptions, StdLib, Table, Value, VmState,
};
use serde_json::Value as Json;

use crate::bundle::Bundle;
use crate::executor::PluginFailure;
use crate::input::PluginInput;
use crate::manifest::Limits;
use crate::natives::{self, Budget};
use crate::output::{self, HeaderMutation, OutputError, RawMutation};

/// Libraries opened in each state. `coroutine`, `io`, `os`, `package` and
/// `debug` are never opened.
fn libs() -> StdLib {
    StdLib::STRING | StdLib::TABLE | StdLib::MATH | StdLib::UTF8
}

/// Base functions copied into every invocation's environment. Absent on
/// purpose: `load`, `dofile`, `loadfile`, `require`, `print`, `collectgarbage`,
/// `getmetatable`/`setmetatable` (string metatable, `__gc` finalisers) and
/// `pcall`/`xpcall` (a script could catch its own budget error and loop).
pub(crate) const BASE: [&str; 13] = [
    "assert", "error", "ipairs", "next", "pairs", "rawequal", "rawget", "rawlen", "rawset",
    "select", "tonumber", "tostring", "type",
];

/// Library tables copied (shallowly) into every environment, so a script
/// that replaces `string.upper` changes only its own copy. The functions
/// themselves are the bounded wrappers of `natives`.
const LIBRARIES: [&str; 4] = ["string", "table", "math", "utf8"];

/// Instructions between two budget checks. Library calls check the
/// deadline themselves, but a single VM instruction can still be slow:
/// concatenating or comparing strings of several MiB takes about a
/// millisecond (tens of milliseconds when the strings are mostly NUL bytes,
/// which only the plugin's own code can build). Checking every 100
/// instructions keeps that overshoot small at a negligible cost.
const HOOK_STEP: u64 = 100;

/// Deepest plugin `config` nesting turned into Lua tables.
const MAX_CONFIG_DEPTH: usize = 32;

fn new_lua(limits: Limits) -> mlua::Result<Lua> {
    let lua = Lua::new_with(libs(), LuaOptions::new())?;
    lua.set_memory_limit(limits.max_memory_bytes as usize)?;
    Ok(lua)
}

fn compile(lua: &Lua, name: &str, source: &str) -> mlua::Result<Function> {
    lua.load(source)
        .set_name(format!("={name}"))
        .set_mode(ChunkMode::Text)
        .into_function()
}

/// Load-time check: the script compiles as Lua 5.4 text (bytecode refused).
pub(crate) fn compile_check(name: &str, source: &str, limits: Limits) -> mlua::Result<()> {
    let lua = new_lua(limits)?;
    compile(&lua, name, source).map(|_| ())
}

pub(crate) struct PluginState {
    lua: Lua,
    chunk: Function,
    limits: Limits,
    budget: Arc<Budget>,
    /// The original `math.randomseed`, called with a fresh seed before each
    /// invocation so that no generator state carries over between requests.
    reseed: Function,
}

impl PluginState {
    pub(crate) fn new(bundle: &Bundle) -> mlua::Result<Self> {
        Self::with_limits(bundle.id(), &bundle.source, bundle.manifest.limits)
    }

    pub(crate) fn with_limits(name: &str, source: &str, limits: Limits) -> mlua::Result<Self> {
        let lua = new_lua(limits)?;
        let budget = Budget::new();
        // The original, taken before `install` wraps it: it is called by the
        // sandbox itself, between invocations.
        let math: Table = lua.globals().raw_get("math")?;
        let reseed: Function = math.raw_get("randomseed")?;
        natives::install(&lua, &budget)?;
        let chunk = compile(&lua, name, source)?;
        Ok(Self {
            lua,
            chunk,
            limits,
            budget,
            reseed,
        })
    }

    /// Runs the chunk and its `before_upstream(input, config)` in a fresh
    /// environment under the bundle's budget, then validates the result.
    pub(crate) fn invoke(
        &self,
        input: &PluginInput,
        config: &Json,
    ) -> Result<Vec<HeaderMutation>, PluginFailure> {
        self.budget
            .start(Duration::from_millis(self.limits.max_execution_ms));
        let result = self.run(input, config);
        self.lua.remove_hook();
        self.budget.stop();
        // Leftovers of this invocation must not count against the next one.
        let _ = self.lua.gc_collect();
        match result {
            Ok(raw) => output::validate(raw).map_err(PluginFailure::InvalidOutput),
            Err(Failure::Lua(e)) if self.budget.exceeded() || is_memory(&e) => {
                Err(PluginFailure::Budget)
            }
            Err(Failure::Lua(_)) => Err(PluginFailure::Error),
            Err(Failure::Output(e)) => Err(PluginFailure::InvalidOutput(e)),
        }
    }

    fn run(&self, input: &PluginInput, config: &Json) -> Result<Vec<RawMutation>, Failure> {
        let lua = &self.lua;
        self.reseed.call::<()>(fresh_seed())?;
        let env = environment(lua)?;
        self.chunk.set_environment(env)?;
        let step = HOOK_STEP.min(self.limits.max_instructions).max(1);
        let max_steps = self.limits.max_instructions.div_ceil(step);
        let steps = AtomicU64::new(0);
        let budget = Arc::clone(&self.budget);
        lua.set_hook(
            HookTriggers::new().every_nth_instruction(step as u32),
            move |_, _| {
                let n = steps.fetch_add(1, Ordering::Relaxed) + 1;
                if n >= max_steps || budget.expired() {
                    return Err(budget.exceed());
                }
                Ok(VmState::Continue)
            },
        )?;
        let module: Table = match self.chunk.call::<Value>(())? {
            Value::Table(t) => t,
            _ => {
                return Err(Failure::Output(OutputError(
                    "plugin.lua must return a table",
                )));
            }
        };
        let hook: Function = match module.raw_get::<Value>("before_upstream")? {
            Value::Function(f) => f,
            _ => {
                return Err(Failure::Output(OutputError(
                    "plugin must define before_upstream",
                )));
            }
        };
        let ctx = input_table(lua, input)?;
        let cfg = json_to_lua(lua, config, 0)?;
        let result = hook.call::<Value>((ctx, cfg))?;
        parse_output(result)
    }
}

/// Two seed integers for `math.randomseed`. `randomseed()` without
/// arguments seeds from the time in whole seconds, which repeats; each
/// `RandomState` is keyed from the OS's randomness and differs every time.
fn fresh_seed() -> (i64, i64) {
    let a = RandomState::new().build_hasher().finish();
    let b = RandomState::new().build_hasher().finish();
    (a as i64, b as i64)
}

enum Failure {
    Lua(LuaError),
    Output(OutputError),
}

impl From<LuaError> for Failure {
    fn from(e: LuaError) -> Self {
        Failure::Lua(e)
    }
}

fn is_memory(e: &LuaError) -> bool {
    match e {
        LuaError::MemoryError(_) => true,
        LuaError::CallbackError { cause, .. } => is_memory(cause),
        _ => false,
    }
}

/// A fresh global table: safe base functions plus copies of the libraries.
fn environment(lua: &Lua) -> mlua::Result<Table> {
    let globals = lua.globals();
    let env = lua.create_table()?;
    for name in BASE {
        env.raw_set(name, globals.raw_get::<Value>(name)?)?;
    }
    for name in LIBRARIES {
        let original: Table = globals.raw_get(name)?;
        let copy = lua.create_table()?;
        for pair in original.pairs::<Value, Value>() {
            let (k, v) = pair?;
            copy.raw_set(k, v)?;
        }
        env.raw_set(name, copy)?;
    }
    Ok(env)
}

fn input_table(lua: &Lua, input: &PluginInput) -> mlua::Result<Table> {
    let ctx = lua.create_table()?;
    ctx.raw_set("method", input.method.as_str())?;
    ctx.raw_set("path", input.path.as_str())?;
    ctx.raw_set("route_id", input.route_id.as_str())?;
    ctx.raw_set("request_id", input.request_id.as_str())?;
    let headers = lua.create_table()?;
    for (name, value) in input.headers() {
        let list: Table = match headers.raw_get::<Value>(name.as_str())? {
            Value::Table(t) => t,
            _ => {
                let t = lua.create_table()?;
                headers.raw_set(name.as_str(), &t)?;
                t
            }
        };
        list.raw_push(value.as_str())?;
    }
    ctx.raw_set("headers", headers)?;
    Ok(ctx)
}

fn json_to_lua(lua: &Lua, value: &Json, depth: usize) -> mlua::Result<Value> {
    if depth > MAX_CONFIG_DEPTH {
        return Err(LuaError::runtime("plugin config is nested too deeply"));
    }
    Ok(match value {
        Json::Null => Value::Nil,
        Json::Bool(b) => Value::Boolean(*b),
        Json::Number(n) => match n.as_i64() {
            Some(i) => Value::Integer(i),
            None => Value::Number(n.as_f64().unwrap_or(f64::NAN)),
        },
        Json::String(s) => Value::String(lua.create_string(s)?),
        Json::Array(items) => {
            let t = lua.create_table()?;
            for item in items {
                t.raw_push(json_to_lua(lua, item, depth + 1)?)?;
            }
            Value::Table(t)
        }
        Json::Object(map) => {
            let t = lua.create_table()?;
            for (k, v) in map {
                t.raw_set(k.as_str(), json_to_lua(lua, v, depth + 1)?)?;
            }
            Value::Table(t)
        }
    })
}

/// Reads `{action?, request_header_mutations?}` strictly: unknown keys,
/// wrong types, non-sequence lists and tables with a metatable are refused.
///
/// No hook runs here and host memory is outside the Lua memory limit, so
/// every count and length is checked against the output limits *before*
/// anything is copied out of Lua: at most `MAX_MUTATIONS` mutations of at
/// most `MAX_VALUES_PER_MUTATION` values, names of at most `MAX_NAME_BYTES`,
/// values of at most `MAX_VALUE_BYTES`, and `MAX_MUTATION_BYTES` in total.
/// Tables are read with raw access only. `output::validate` checks the
/// copied result again.
fn parse_output(result: Value) -> Result<Vec<RawMutation>, Failure> {
    let Value::Table(result) = result else {
        return bad("before_upstream must return a table");
    };
    plain(&result)?;
    let mut mutations = Vec::new();
    let mut total = 0usize;
    for pair in result.pairs::<Value, Value>() {
        let (key, value) = pair?;
        if is_key(&key, b"action") {
            if !matches!(&value, Value::String(s) if s.as_bytes().as_ref() == b"continue") {
                return bad("action must be \"continue\"");
            }
        } else if is_key(&key, b"request_header_mutations") {
            let Some(list) = sequence(&value, output::MAX_MUTATIONS, TOO_MANY_MUTATIONS)? else {
                return bad("request_header_mutations must be a list");
            };
            for item in list {
                mutations.push(parse_mutation(item, &mut total)?);
            }
        } else {
            return bad("result has an unknown key");
        }
    }
    Ok(mutations)
}

const TOO_MANY_MUTATIONS: &str = "request_header_mutations has more than 32 entries";
const TOO_MANY_VALUES: &str = "mutation values has more than 16 entries";
const NAME_TOO_LONG: &str = "mutation name is longer than 128 bytes";
const VALUE_TOO_LONG: &str = "mutation value is longer than 4096 bytes";
const TOO_LARGE: &str = "header mutations exceed 16 KiB in total";
const NOT_STRINGS: &str = "mutation values must be a list of strings";

fn bad<T>(message: &'static str) -> Result<T, Failure> {
    Err(Failure::Output(OutputError(message)))
}

/// Refuses tables with a metatable: only raw contents are read.
fn plain(t: &Table) -> Result<(), Failure> {
    match t.metatable() {
        Some(_) => bad("result tables may not have a metatable"),
        None => Ok(()),
    }
}

fn is_key(key: &Value, name: &[u8]) -> bool {
    matches!(key, Value::String(s) if s.as_bytes().as_ref() == name)
}

fn parse_mutation(item: Value, total: &mut usize) -> Result<RawMutation, Failure> {
    let Value::Table(t) = item else {
        return bad("each mutation must be a table");
    };
    plain(&t)?;
    let (mut op, mut name, mut values) = (None, None, None);
    for pair in t.pairs::<Value, Value>() {
        let (key, value) = pair?;
        if is_key(&key, b"op") {
            // "append" is the longest op. Ops do not count toward the total.
            op = text(
                &value,
                16,
                "mutation op must be set, append or remove",
                &mut 0,
            )?;
        } else if is_key(&key, b"name") {
            name = text(&value, output::MAX_NAME_BYTES, NAME_TOO_LONG, total)?;
        } else if is_key(&key, b"values") {
            let Some(list) = sequence(&value, output::MAX_VALUES_PER_MUTATION, TOO_MANY_VALUES)?
            else {
                return bad(NOT_STRINGS);
            };
            let mut strings = Vec::with_capacity(list.len());
            for v in &list {
                match text(v, output::MAX_VALUE_BYTES, VALUE_TOO_LONG, total)? {
                    Some(s) => strings.push(s),
                    None => return bad(NOT_STRINGS),
                }
            }
            values = Some(strings);
        } else {
            return bad("mutation has an unknown key");
        }
    }
    match (op, name) {
        (Some(op), Some(name)) => Ok(RawMutation { op, name, values }),
        _ => bad("mutation needs a string op and name"),
    }
}

/// Copies a Lua string of at most `max` bytes, adding its length to
/// `total`; `None` for anything that is not a UTF-8 string (numbers are not
/// coerced). The lengths are checked before the copy.
fn text(
    value: &Value,
    max: usize,
    too_long: &'static str,
    total: &mut usize,
) -> Result<Option<String>, Failure> {
    let Value::String(s) = value else {
        return Ok(None);
    };
    let len = s.as_bytes().len();
    if len > max {
        return bad(too_long);
    }
    *total += len;
    if *total > output::MAX_MUTATION_BYTES {
        return bad(TOO_LARGE);
    }
    Ok(s.to_str().ok().map(|s| s.to_string()))
}

/// The items of a plain table whose keys are exactly 1..=n; `None` when the
/// value is not such a table. More than `max` items is an error, found
/// after reading at most `max + 1` keys.
fn sequence(
    value: &Value,
    max: usize,
    too_many: &'static str,
) -> Result<Option<Vec<Value>>, Failure> {
    let Value::Table(t) = value else {
        return Ok(None);
    };
    plain(t)?;
    let mut count = 0usize;
    for pair in t.pairs::<Value, Value>() {
        let (key, _) = pair?;
        if !matches!(key, Value::Integer(i) if i >= 1) {
            return Ok(None);
        }
        count += 1;
        if count > max {
            return bad(too_many);
        }
    }
    let mut items = Vec::with_capacity(count);
    for i in 1..=count {
        match t.raw_get::<Value>(i)? {
            Value::Nil => return Ok(None), // a hole: keys are not 1..=n
            v => items.push(v),
        }
    }
    Ok(Some(items))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc::channel;

    const LIMITS: Limits = Limits {
        max_instructions: 100_000,
        max_memory_bytes: 8 * 1024 * 1024,
        max_execution_ms: 10,
    };

    fn input() -> PluginInput {
        PluginInput::new("GET", "/", "r", "req-1", [("accept", "*/*")])
    }

    fn state(source: &str, limits: Limits) -> PluginState {
        PluginState::with_limits("t", source, limits).unwrap()
    }

    /// Parses what the Lua chunk `source` returns.
    fn parse(lua: &Lua, source: &str) -> Result<Vec<RawMutation>, &'static str> {
        match parse_output(lua.load(source).eval().unwrap()) {
            Ok(m) => Ok(m),
            Err(Failure::Output(e)) => Err(e.0),
            Err(Failure::Lua(e)) => panic!("{e}"),
        }
    }

    #[test]
    fn output_limits_are_checked_before_anything_is_copied() {
        // Unlimited plain Lua builds results far beyond the output limits.
        let lua = Lua::new();
        let one_mib = "local s = string.rep('v', 1048576)\n";
        // 17 references to one 1 MiB string would be 17 MiB once copied.
        let values = format!(
            "{one_mib}local v = {{}} for i = 1, 17 do v[i] = s end\n\
             return {{ request_header_mutations = {{ {{ op = 'set', name = 'x-a', values = v }} }} }}"
        );
        assert_eq!(parse(&lua, &values), Err(TOO_MANY_VALUES));
        let mutations = format!(
            "{one_mib}local m = {{}} for i = 1, 33 do m[i] = {{ op = 'set', name = 'x-a', values = {{ s }} }} end\n\
             return {{ request_header_mutations = m }}"
        );
        assert_eq!(parse(&lua, &mutations), Err(TOO_MANY_MUTATIONS));
        let long_value = format!(
            "{one_mib}return {{ request_header_mutations = {{ {{ op = 'set', name = 'x-a', values = {{ s }} }} }} }}"
        );
        assert_eq!(parse(&lua, &long_value), Err(VALUE_TOO_LONG));
        let long_name = format!(
            "{one_mib}return {{ request_header_mutations = {{ {{ op = 'remove', name = s }} }} }}"
        );
        assert_eq!(parse(&lua, &long_name), Err(NAME_TOO_LONG));
        // 5 x 4000 bytes, each within the per-value limit, is over 16 KiB.
        let total = "local s = string.rep('v', 4000) local m = {} \
                     for i = 1, 5 do m[i] = { op = 'set', name = 'x-' .. i, values = { s } } end \
                     return { request_header_mutations = m }";
        assert_eq!(parse(&lua, total), Err(TOO_LARGE));
        // At the limits, everything is read.
        let full = "local v = {} for i = 1, 16 do v[i] = 'v' end local m = {} \
                    for i = 1, 32 do m[i] = { op = 'append', name = 'x-' .. i, values = v } end \
                    return { action = 'continue', request_header_mutations = m }";
        let parsed = parse(&lua, full).unwrap();
        assert_eq!(parsed.len(), 32);
        assert!(
            parsed
                .iter()
                .all(|m| m.values.as_ref().unwrap().len() == 16)
        );
    }

    #[test]
    fn output_tables_with_a_metatable_are_refused() {
        let lua = Lua::new();
        let refused = "result tables may not have a metatable";
        let result: Table = lua
            .load("return { request_header_mutations = {} }")
            .eval()
            .unwrap();
        result
            .set_metatable(Some(lua.create_table().unwrap()))
            .unwrap();
        assert!(matches!(
            parse_output(Value::Table(result)),
            Err(Failure::Output(OutputError(m))) if m == refused
        ));
        let values: Table = lua.load("return { 'v' }").eval().unwrap();
        values
            .set_metatable(Some(lua.create_table().unwrap()))
            .unwrap();
        let result = lua.create_table().unwrap();
        let mutation = lua.create_table().unwrap();
        mutation.raw_set("op", "set").unwrap();
        mutation.raw_set("name", "x-a").unwrap();
        mutation.raw_set("values", values).unwrap();
        let list = lua.create_sequence_from([mutation]).unwrap();
        result.raw_set("request_header_mutations", list).unwrap();
        assert!(matches!(
            parse_output(Value::Table(result)),
            Err(Failure::Output(OutputError(m))) if m == refused
        ));
    }

    #[test]
    fn the_deadline_ends_a_loop_the_instruction_budget_would_allow() {
        // With an instruction budget that never runs out, only the deadline
        // can end this call.
        let limits = Limits {
            max_instructions: u64::MAX / 2,
            ..LIMITS
        };
        let (tx, rx) = channel();
        std::thread::spawn(move || {
            let s = state(
                "return { before_upstream = function() while true do end end }",
                limits,
            );
            let _ = tx.send(s.invoke(&input(), &Json::Null));
        });
        assert_eq!(
            rx.recv_timeout(Duration::from_secs(30)),
            Ok(Err(PluginFailure::Budget))
        );
    }

    #[test]
    fn library_calls_fail_once_the_deadline_has_passed() {
        let s = state(
            "return { before_upstream = function() return {} end }",
            LIMITS,
        );
        let string: Table = s.lua.globals().raw_get("string").unwrap();
        let upper: Function = string.raw_get("upper").unwrap();
        // No invocation is running, so the deadline has passed.
        assert!(upper.call::<String>("a").is_err());
        assert!(s.budget.exceeded());
        s.budget.start(Duration::from_secs(60));
        assert_eq!(upper.call::<String>("a").unwrap(), "A");
        assert!(!s.budget.exceeded());
    }

    #[test]
    fn garbage_is_collected_after_every_invocation() {
        // Each call leaves a 2 MiB string (and 2 MiB of shorter ones) behind.
        let s = state(
            "return { before_upstream = function()\n\
               local s = string.rep('x', 65536) for i = 1, 5 do s = s .. s end\n\
               return {}\n\
             end }",
            LIMITS,
        );
        s.lua.gc_collect().unwrap();
        let baseline = s.lua.used_memory();
        for _ in 0..3 {
            assert_eq!(s.invoke(&input(), &Json::Null), Ok(vec![]));
            let used = s.lua.used_memory();
            assert!(
                used < baseline + 256 * 1024,
                "{used} bytes in use after a call, {baseline} before"
            );
        }
    }
}
