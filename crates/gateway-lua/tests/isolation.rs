//! Each invocation gets a fresh environment and only the safe globals.

mod common;

use common::{executor, out, run, run_once, set_out};
use gateway_lua::PluginFailure;
use serde_json::json;

#[test]
fn globals_do_not_survive_between_invocations() {
    let script = "counter = (counter or 0) + 1\n".to_string() + &set_out("tostring(counter)");
    let exec = executor(&script, 1, 4);
    for _ in 0..3 {
        assert_eq!(out(run(&exec, json!({}))), "1");
    }
}

#[test]
fn changing_a_library_affects_only_this_invocation() {
    let script = "if string.upper == nil then error('string.upper leaked') end\n\
                  string.upper = nil\n\
                  table.concat = nil\n"
        .to_string()
        + &set_out("'ok'");
    let exec = executor(&script, 1, 4);
    for _ in 0..3 {
        assert_eq!(out(run(&exec, json!({}))), "ok");
    }
}

#[test]
fn unsafe_globals_are_absent() {
    let names = [
        "io",
        "os",
        "debug",
        "package",
        "require",
        "load",
        "loadfile",
        "dofile",
        "print",
        "collectgarbage",
        "getmetatable",
        "setmetatable",
        "pcall",
        "xpcall",
        "coroutine",
        "_G",
    ];
    let list = names.map(|n| format!("'{n}'")).join(", ");
    let expr = format!(
        "(function() local present = {{}} for _, n in ipairs({{ {list} }}) do if _ENV[n] ~= nil then present[#present + 1] = n end end for _, n in ipairs({{ 'dump', 'pack', 'packsize', 'unpack' }}) do if string[n] ~= nil then present[#present + 1] = 'string.' .. n end if ('')[n] ~= nil then present[#present + 1] = 'method.' .. n end end return table.concat(present, ' ') .. '.' end)()"
    );
    assert_eq!(out(run_once(&set_out(&expr))), ".");
}

#[test]
fn string_dump_is_unreachable_through_a_string_value() {
    // The string metatable's `__index` is the state's own `string` table,
    // not the per-call copy, so it must not hold `dump` either.
    let script = "return { before_upstream = function()\n\
                    local d = ('').dump\n\
                    return { request_header_mutations = { { op = 'set', name = 'x-out', values = { tostring(#d(function() end)) } } } }\n\
                  end }";
    assert_eq!(run_once(script), Err(PluginFailure::Error));
}

#[test]
fn the_random_generator_is_reseeded_for_every_invocation() {
    // A call that seeds the generator must not fix the numbers of later calls.
    let script = "local r = math.random(1, 1000000000)\nmath.randomseed(7)\n".to_string()
        + &set_out("tostring(r)");
    let exec = executor(&script, 1, 4);
    let values: Vec<String> = (0..3).map(|_| out(run(&exec, json!({})))).collect();
    assert_ne!(values[1], values[2], "{values:?}");
}

#[test]
fn the_input_hides_credentials_and_the_query() {
    let expr = "ctx.method .. ' ' .. ctx.path .. ' ' .. ctx.route_id .. ' ' .. ctx.request_id .. ' ' \
                .. tostring(ctx.headers.authorization) .. ' ' .. tostring(ctx.headers.cookie) .. ' ' \
                .. tostring(ctx.headers['proxy-authorization']) .. ' ' .. ctx.headers.accept[1] .. ' ' \
                .. table.concat(ctx.headers['x-tag'], '+')";
    assert_eq!(
        out(run_once(&set_out(expr))),
        "GET /api/orders orders req-1 nil nil nil application/json a+b"
    );
}

#[test]
fn the_plugin_config_is_passed_as_a_table() {
    let exec = executor(
        &set_out("config.value .. tostring(config.n) .. tostring(config.list[2])"),
        1,
        4,
    );
    let result = run(&exec, json!({"value": "v", "n": 3, "list": [true, false]}));
    assert_eq!(out(result), "v3false");
}
