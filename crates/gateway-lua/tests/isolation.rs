//! Each invocation gets a fresh environment and only the safe globals.

mod common;

use common::{executor, out, run, run_once, set_out};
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
        "(function() local present = {{}} for _, n in ipairs({{ {list} }}) do if _ENV[n] ~= nil then present[#present + 1] = n end end if string.dump ~= nil then present[#present + 1] = 'string.dump' end return table.concat(present, ' ') .. '.' end)()"
    );
    assert_eq!(out(run_once(&set_out(&expr))), ".");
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
