//! Budgets, failures and saturation of the executor.

mod common;

use std::sync::Arc;
use std::time::Duration;

use common::{executor, input, out, run, set_out};
use gateway_lua::{ExecutorConfig, LuaExecutor, PluginFailure};
use serde_json::json;

const OK: &str = "return { before_upstream = function(ctx, config) return {} end }";

/// After any failure, the same single worker must still serve a normal call.
fn fails_then_recovers(script: &str) -> PluginFailure {
    let bad = executor(script, 1, 4);
    let failure = run(&bad, json!({})).expect_err("the call must fail");
    let healthy = executor(OK, 1, 4);
    assert_eq!(run(&healthy, json!({})), Ok(vec![]));
    // And the failing bundle's worker answers again (with the same failure).
    assert_eq!(run(&bad, json!({})), Err(failure));
    failure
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
fn memory_pressure_hits_the_memory_limit() {
    // Few instructions, a lot of memory: string.rep runs in C.
    let script = "return { before_upstream = function()\n\
                    local t = {}\n\
                    for i = 1, 100 do t[i] = string.rep('x', 1048576) end\n\
                  end }";
    assert_eq!(fails_then_recovers(script), PluginFailure::Budget);
}

#[test]
fn slow_native_calls_hit_the_deadline() {
    // Each iteration is a handful of VM instructions around a large C call,
    // so the 10 ms deadline ends it long before 100 000 instructions.
    let script = "return { before_upstream = function()\n\
                    while true do local s = string.rep('x', 65536) end\n\
                  end }";
    assert_eq!(fails_then_recovers(script), PluginFailure::Budget);
}

#[test]
fn a_script_error_is_an_error_not_a_budget_failure() {
    let script = "return { before_upstream = function() error('boom') end }";
    assert_eq!(fails_then_recovers(script), PluginFailure::Error);
}

#[test]
fn garbage_from_earlier_calls_does_not_accumulate() {
    // Each call allocates ~2 MiB (twice that while string.rep builds it) of an 8 MiB limit; without collection
    // between calls the third would fail.
    let script =
        set_out("(function() local s = string.rep('x', 2097152); return tostring(#s) end)()");
    let exec = executor(&script, 1, 4);
    for _ in 0..5 {
        assert_eq!(out(run(&exec, json!({}))), "2097152");
    }
}

#[test]
fn a_full_queue_answers_overloaded_without_running() {
    // One worker, one queue slot, calls that each take a while: of many calls
    // submitted at once, at most two can be accepted.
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
    assert!(overloaded >= 18, "{results:?}");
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
