//! Budgets, failures and saturation of the executor.

mod common;

use std::sync::Arc;
use std::sync::mpsc::{RecvTimeoutError, channel};
use std::time::{Duration, Instant};

use common::{TempDir, executor, input, manifest, out, run, set_out, write_bundle};
use gateway_lua::{
    ExecutorConfig, HeaderMutation, LuaExecutor, PluginFailure, load_bundle, resolve_root,
};
use serde_json::json;

const OK: &str = "return { before_upstream = function(ctx, config) return {} end }";

/// Generous bound for a call that should end within its 10 ms budget. Calls
/// that escape the budget run for many seconds or never answer at all.
const ANSWER_BOUND: Duration = Duration::from_secs(10);

/// A one-thread executor serving `scripts` as bundles 0, 1, ...
fn executor_for(scripts: &[&str]) -> LuaExecutor {
    let dir = TempDir::new();
    let root = resolve_root(dir.path()).unwrap();
    let bundles: Vec<_> = scripts
        .iter()
        .enumerate()
        .map(|(i, script)| {
            let id = format!("p{i}");
            write_bundle(dir.path(), &id, &manifest(&id), script);
            load_bundle(&root, &id).unwrap()
        })
        .collect();
    let config = ExecutorConfig {
        threads: 1,
        queue_capacity: 4,
        queue_timeout: Duration::from_secs(5),
    };
    LuaExecutor::start(config, &bundles).unwrap()
}

fn call(exec: &LuaExecutor, bundle: usize) -> Result<Vec<HeaderMutation>, PluginFailure> {
    exec.call(bundle, input(), Arc::new(json!({})))
        .blocking_result()
}

/// Runs `f` on a helper thread and fails the test if it does not answer
/// within `ANSWER_BOUND`.
fn bounded<T: Send + 'static>(what: &str, f: impl FnOnce() -> T + Send + 'static) -> T {
    let (tx, rx) = channel();
    let helper = std::thread::spawn(move || {
        let _ = tx.send(f());
    });
    match rx.recv_timeout(ANSWER_BOUND) {
        Ok(value) => value,
        // The helper panicked (an assertion failed): report that panic.
        Err(RecvTimeoutError::Disconnected) => match helper.join() {
            Err(panic) => std::panic::resume_unwind(panic),
            Ok(()) => unreachable!("the helper always sends before it ends"),
        },
        Err(RecvTimeoutError::Timeout) => panic!("no answer within {ANSWER_BOUND:?}: {what}"),
    }
}

/// Runs the failing script, then a healthy bundle, then the failing script
/// again, all on one single worker: after any failure the same worker must
/// still serve a normal call. Fails the test if any call does not answer.
fn fails_then_recovers(script: &str) -> PluginFailure {
    let owned = script.to_string();
    bounded(script, move || {
        let exec = executor_for(&[&owned, OK]);
        let failure = call(&exec, 0).expect_err("the call must fail");
        assert_eq!(
            call(&exec, 1),
            Ok(vec![]),
            "the worker serves the next call"
        );
        assert_eq!(call(&exec, 0), Err(failure), "the same failure again");
        failure
    })
}

/// `before_upstream` running `body` and returning no mutations.
fn hook(body: &str) -> String {
    format!("return {{ before_upstream = function(ctx, config)\n{body}\nreturn {{}}\nend }}")
}

fn assert_budget(bodies: &[&str]) {
    for body in bodies {
        assert_eq!(
            fails_then_recovers(&hook(body)),
            PluginFailure::Budget,
            "{body}"
        );
    }
}

#[test]
fn an_infinite_loop_hits_the_instruction_budget() {
    let script = "return { before_upstream = function() while true do end end }";
    assert_eq!(fails_then_recovers(script), PluginFailure::Budget);
}

#[test]
fn a_loop_in_the_chunk_body_hits_the_budget_too() {
    assert_eq!(
        fails_then_recovers("while true do end"),
        PluginFailure::Budget
    );
}

#[test]
fn unbounded_recursion_fails_and_the_worker_survives() {
    let script = "local function f(n) return f(n + 1) + 1 end\n\
                  return { before_upstream = function() return f(1) end }";
    let failure = fails_then_recovers(script);
    assert!(
        matches!(failure, PluginFailure::Budget | PluginFailure::Error),
        "{failure:?}"
    );
}

#[test]
fn native_loops_without_allocation_hit_the_budget() {
    // Each is one call into C that loops without allocating, so neither the
    // instruction hook nor the memory limit sees it.
    assert_budget(&[
        "string.rep('', 1e15)",
        "string.rep('x', 1e15, '')",
        "(''):rep(1e15)",
        "local rep = ('').rep; rep('', 1e15)",
        "table.move({}, 1, 1e15, 2)",
        "table.unpack({}, 1, 1e8)",
    ]);
}

#[test]
fn backtracking_patterns_are_refused() {
    assert_budget(&[
        "string.rep('a', 20000):find(string.rep('a*', 12) .. 'b')",
        "string.find(string.rep('a', 4096), 'a*b')",
        "string.match(string.rep('a', 4096), '(a-)b')",
        "for _ in string.rep('a', 4096):gmatch('a*b') do end",
        "string.gsub(string.rep('a', 4096), 'a*b', '')",
        // The trim idiom is quadratic on a long run of spaces.
        "local s = 'a' .. string.rep(' ', 4096) .. 'b'; s:match('^%s*(.-)%s*$')",
        // Even a plain find compares needle against every position.
        "string.rep('a', 60000):find(string.rep('a', 30000) .. 'b', 1, true)",
    ]);
}

#[test]
fn everyday_library_calls_still_work() {
    let patterns = set_out(
        "('Bearer  abc'):match('^Bearer%s+(.+)$') .. ('a,b'):gsub(',', ';') .. \
         tostring(('x-y'):find('-', 1, true)) .. ('  t  '):match('^%s*(.-)%s*$')",
    );
    assert_eq!(out(common::run_once(&patterns)), "abca;b2t");
    let others = set_out(
        "(function()\n\
           local t = { 3, 1, 2 } table.sort(t) table.insert(t, 1, 0) table.remove(t)\n\
           local n = 0 for _ in utf8.codes('h\\u{e9}llo') do n = n + 1 end\n\
           return table.concat(t, ',') .. ' ' .. n .. ' ' .. tonumber('42') .. ' ' .. \
             utf8.len('h\\u{e9}') .. ' ' .. string.rep('ab', 2, '-') .. ' ' .. \
             select('#', table.unpack({ 1, 2, 3 })) .. ' ' .. #table.move({ 1, 2 }, 1, 2, 2)\n\
         end)()",
    );
    assert_eq!(out(common::run_once(&others)), "0,1,2 5 42 2 ab-ab 3 3");
}

#[test]
fn common_patterns_work_on_header_sized_values() {
    // 8 KiB values with realistic content, the size of a large header. Every
    // pattern runs in its own invocation, so that each one has the whole 10 ms
    // deadline to itself (the content cases at this size are also proven
    // without any timing pressure by a unit test in `natives`).
    let prelude = "local words = ('text/html, application/xhtml+xml;  q=0.9, image/avif, */*; q=0.8 '):rep(200):sub(1, 8188)\n\
         local padded = '  ' .. words .. '  '\n\
         local ua = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.6099.109 Safari/537.36, '):rep(80):sub(1, 8192)\n\
         local kv = 'session=' .. ('eyJhbGciOiJSUzI1NiJ9.AbCdEf-0123456789_'):rep(300):sub(1, 8184)\n";
    // Expected values counted independently: the trim removes the 2 + 2
    // padding spaces; the 8 KiB UA has 2123 bytes that are not `%w`.
    let cases = [
        ("#padded:match('^%s*(.-)%s*$')", "8188"),
        (
            "(function() local k, v = kv:match('^(%w+)=(.*)$') return k .. ' ' .. #v end)()",
            "session 8184",
        ),
        (
            "(function() local a, b = ua:match('(%d+)%.(%d+)') return a .. ' ' .. b end)()",
            "5 0",
        ),
        (
            "(function() local r, n = ua:gsub('[^%w]', '_') return #r .. ' ' .. n end)()",
            "8192 2123",
        ),
        ("tostring(ua:find('Chrome/120', 1, true))", "72"),
        ("tostring(ua:gsub('[^%w]', '_'):find('[^%w_]'))", "nil"),
    ];
    for (expr, expected) in cases {
        let script = set_out(&format!(
            "(function()\n{prelude} return tostring({expr}) end)()"
        ));
        assert_eq!(out(common::run_once(&script)), expected, "{expr}");
    }
}

#[test]
fn the_example_plugin_handles_header_sized_requests() {
    let root = format!("{}/../../plugins/lua", env!("CARGO_MANIFEST_DIR"));
    let bundle = load_bundle(
        &resolve_root(std::path::Path::new(&root)).unwrap(),
        "add-header",
    )
    .unwrap();
    let config = ExecutorConfig {
        threads: 1,
        queue_capacity: 4,
        queue_timeout: Duration::from_secs(5),
    };
    let exec = LuaExecutor::start(config, &[bundle]).unwrap();
    let big = "v".repeat(8192);
    let headers: Vec<(String, &str)> = (0..8)
        .map(|i| (format!("x-big-{i}"), big.as_str()))
        .collect();
    let input = gateway_lua::PluginInput::new(
        "GET",
        "/",
        "r",
        "req",
        headers.iter().map(|(n, v)| (n.as_str(), *v)),
    );
    let result = exec
        .call(0, input, Arc::new(json!({ "value": "zaaf" })))
        .blocking_result()
        .unwrap();
    assert_eq!(out(Ok(result.clone())), "zaaf");
    assert_eq!(result[0].name, "x-gateway");
}

#[test]
fn oversized_library_work_is_refused() {
    assert_budget(&[
        // Output over 64 KiB.
        "local s = string.rep('x', 65536); local t = {} for i = 1, 40 do t[i] = s end table.concat(t)",
        "string.rep('x', 65537)",
        // String arguments over 64 KiB.
        "local s = string.rep('x', 65536); s = s .. s; utf8.len(s)",
        "local s = string.rep('x', 65536); s = s .. s; s:upper()",
        "local s = string.rep('1', 65536); s = s .. s; tonumber(s)",
        // utf8.codes hands out an iterator that scans whatever it is given.
        "local it = utf8.codes(''); local s = string.rep('\\128', 65536); s = s .. s; it(s, 0)",
    ]);
}

#[test]
fn library_callbacks_stay_under_the_budget() {
    assert_budget(&[
        "string.gsub('a', '.', function() while true do end end)",
        "table.sort({ 3, 2, 1 }, function(a, b) while true do end end)",
    ]);
}

#[test]
fn base_and_math_functions_as_callbacks_end_at_the_deadline() {
    // `s:gsub('', f)` calls `f` once per byte of a 64 KiB string, and
    // `table.sort(t, f)` once per comparison. A C function such as `tostring`
    // does not run Lua instructions, so only its own deadline check ends the
    // loop.
    let cases = [
        "local s = ('x'):rep(65536) s:gsub('', tostring)",
        "local s = ('x'):rep(65536) s:gsub('', rawlen)",
        "local s = ('x'):rep(65536) s:gsub('', type)",
        "local s = ('x'):rep(65536) s:gsub('', math.type)",
        "local t = {} for i = 1, 16384 do t[i] = i end table.sort(t, rawequal)",
    ];
    for body in cases {
        let started = Instant::now();
        assert_budget(&[body]);
        assert!(
            started.elapsed() < Duration::from_secs(3),
            "{body}: took {:?}",
            started.elapsed()
        );
    }
}

#[test]
fn nested_library_calls_are_bounded() {
    // Each level is a library call that calls back into Lua; the nesting
    // limit ends it long before Lua's C stack limit would.
    assert_budget(&["local function f(s) return (string.gsub(s, '.', f)) end f('ab')"]);
}

#[test]
fn memory_pressure_hits_the_memory_limit() {
    // Few instructions, a lot of memory: 200 distinct 64 KiB strings.
    let script =
        hook("local s = string.rep('x', 65536); local t = {} for i = 1, 200 do t[i] = s .. i end");
    assert_eq!(fails_then_recovers(&script), PluginFailure::Budget);
}

#[test]
fn slow_native_calls_hit_the_deadline() {
    // Every iteration is a handful of instructions around a library call
    // that is allowed (a `natives` test checks that) but slow, about 0.3 ms.
    // The instruction budget alone would let this run for many seconds; the
    // 10 ms deadline ends it.
    let script = hook("local s = string.rep('a', 60000) while true do s:find('%d') end");
    let started = Instant::now();
    assert_eq!(fails_then_recovers(&script), PluginFailure::Budget);
    assert!(
        started.elapsed() < Duration::from_secs(3),
        "took {:?}",
        started.elapsed()
    );
}

#[test]
fn a_script_error_is_an_error_not_a_budget_failure() {
    let script = "return { before_upstream = function() error('boom') end }";
    assert_eq!(fails_then_recovers(script), PluginFailure::Error);
}

#[test]
fn repeated_large_allocations_keep_working() {
    // Each call builds a 2 MiB string (and 1 MiB of garbage) of an 8 MiB
    // limit; every call must succeed.
    let script = set_out(
        "(function() local s = string.rep('x', 65536) for i = 1, 5 do s = s .. s end return tostring(#s) end)()",
    );
    let exec = executor(&script, 1, 4);
    for _ in 0..5 {
        assert_eq!(out(run(&exec, json!({}))), "2097152");
    }
}

#[test]
fn a_full_queue_answers_overloaded_without_running() {
    // One worker, one queue slot, calls that each run until their budget
    // ends. Every call that ran ends in `Budget`; `Overloaded` is only given
    // to a call that did not run. How many are accepted depends on timing,
    // so only those properties are asserted.
    let script = "return { before_upstream = function() while true do end end }";
    let exec = executor(script, 1, 1);
    let calls: Vec<_> = (0..20)
        .map(|_| exec.call(0, input(), Arc::new(json!({}))))
        .collect();
    let results: Vec<_> = calls.into_iter().map(|c| c.blocking_result()).collect();
    let overloaded = results
        .iter()
        .filter(|r| **r == Err(PluginFailure::Overloaded))
        .count();
    let budget = results
        .iter()
        .filter(|r| **r == Err(PluginFailure::Budget))
        .count();
    assert!(overloaded >= 1, "{results:?}");
    assert_eq!(overloaded + budget, 20, "{results:?}");
}

#[test]
fn async_results_come_from_the_worker() {
    let exec = executor(&set_out("'done'"), 1, 4);
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_time()
        .build()
        .unwrap();
    let call = exec.call(0, input(), Arc::new(json!({})));
    assert_eq!(out(runtime.block_on(call.result())), "done");
}

#[test]
fn calls_that_waited_past_the_queue_timeout_are_overloaded() {
    let script = "return { before_upstream = function() while true do end end }";
    let config = ExecutorConfig {
        threads: 1,
        queue_capacity: 64,
        queue_timeout: Duration::from_nanos(1),
    };
    let exec = LuaExecutor::start(config, &[common::bundle(script)]).unwrap();
    let calls: Vec<_> = (0..10)
        .map(|_| exec.call(0, input(), Arc::new(json!({}))))
        .collect();
    let results: Vec<_> = calls.into_iter().map(|c| c.blocking_result()).collect();
    // Every call waits at least a nanosecond in the queue.
    assert!(
        results.iter().all(|r| *r == Err(PluginFailure::Overloaded)),
        "{results:?}"
    );
}

#[test]
fn shutdown_finishes_queued_calls() {
    let exec = executor(&set_out("'done'"), 2, 16);
    let calls: Vec<_> = (0..8)
        .map(|_| exec.call(0, input(), Arc::new(json!({}))))
        .collect();
    exec.shutdown();
    for call in calls {
        assert_eq!(out(call.blocking_result()), "done");
    }
}
