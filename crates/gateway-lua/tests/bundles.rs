//! Loading bundles from the plugin root.

mod common;

use common::{TempDir, manifest, write_bundle};
use gateway_lua::{BundleErrorKind, check_config, load_bundle, resolve_root};
use serde_json::{Map, Value, json};

const SCRIPT: &str = "return { before_upstream = function() return {} end }";

fn load(dir: &TempDir, id: &str) -> Result<gateway_lua::Bundle, gateway_lua::BundleError> {
    load_bundle(&resolve_root(dir.path()).unwrap(), id)
}

fn kind(dir: &TempDir, id: &str) -> BundleErrorKind {
    load(dir, id).expect_err("load must fail").kind
}

#[test]
fn a_valid_bundle_loads_with_a_stable_fingerprint() {
    let dir = TempDir::new();
    write_bundle(dir.path(), "add-header", &manifest("add-header"), SCRIPT);
    let a = load(&dir, "add-header").unwrap();
    let b = load(&dir, "add-header").unwrap();
    assert_eq!(a.id(), "add-header");
    assert_eq!(a.fingerprint, b.fingerprint);
    write_bundle(
        dir.path(),
        "add-header",
        &manifest("add-header"),
        &format!("{SCRIPT}\n"),
    );
    assert_ne!(load(&dir, "add-header").unwrap().fingerprint, a.fingerprint);
}

#[test]
fn missing_files_are_unavailable() {
    let dir = TempDir::new();
    assert_eq!(kind(&dir, "absent"), BundleErrorKind::Unavailable);
    write_bundle(dir.path(), "p", &manifest("p"), SCRIPT);
    std::fs::remove_file(dir.path().join("p/plugin.lua")).unwrap();
    assert_eq!(kind(&dir, "p"), BundleErrorKind::Unavailable);
    std::fs::remove_file(dir.path().join("p/manifest.json")).unwrap();
    assert_eq!(kind(&dir, "p"), BundleErrorKind::Unavailable);
    let missing = dir.path().join("nope");
    assert_eq!(
        resolve_root(&missing).unwrap_err().kind,
        BundleErrorKind::Unavailable
    );
    std::fs::write(dir.path().join("file"), "x").unwrap();
    assert_eq!(
        resolve_root(&dir.path().join("file")).unwrap_err().kind,
        BundleErrorKind::Invalid
    );
}

#[test]
fn bad_manifests_are_invalid() {
    let cases: Vec<(&str, Value)> = vec![
        ("id", json!("other")),
        ("version", json!("1.0")),
        ("sdk_version", json!("gateway.lua/v2")),
        ("entrypoint", json!("main.lua")),
        ("hooks", json!(["after_upstream"])),
        ("capabilities", json!(["request.body.write"])),
        (
            "limits",
            json!({"max_instructions": 100001, "max_memory_bytes": 8388608, "max_execution_ms": 10}),
        ),
        (
            "limits",
            json!({"max_instructions": 1, "max_memory_bytes": 1024, "max_execution_ms": 10}),
        ),
        (
            "limits",
            json!({"max_instructions": 1, "max_memory_bytes": 65536, "max_execution_ms": 11}),
        ),
        (
            "config_schema",
            json!({"type": "object", "patternProperties": {}}),
        ),
        ("config_schema", json!({"$ref": "#/x"})),
        ("unknown", json!(true)),
    ];
    for (field, value) in cases {
        let dir = TempDir::new();
        let mut m = manifest("p");
        m[field] = value;
        write_bundle(dir.path(), "p", &m, SCRIPT);
        let error = load(&dir, "p").expect_err(field);
        assert_eq!(error.kind, BundleErrorKind::Invalid, "{field}");
    }
    let dir = TempDir::new();
    write_bundle(dir.path(), "p", &manifest("p"), SCRIPT);
    std::fs::write(dir.path().join("p/manifest.json"), "{not json").unwrap();
    assert_eq!(kind(&dir, "p"), BundleErrorKind::Invalid);
}

#[test]
fn scripts_that_do_not_compile_or_are_too_large_are_invalid() {
    for script in ["return {", "\u{1b}Lua\u{54}\u{0}", "local = 1"] {
        let dir = TempDir::new();
        write_bundle(dir.path(), "p", &manifest("p"), script);
        let error = load(&dir, "p").unwrap_err();
        assert_eq!(error.kind, BundleErrorKind::Invalid, "{script:?}");
        assert!(!error.message.contains(script), "{}", error.message);
    }
    let dir = TempDir::new();
    write_bundle(dir.path(), "p", &manifest("p"), &"-".repeat(256 * 1024 + 1));
    assert_eq!(kind(&dir, "p"), BundleErrorKind::Invalid);
}

#[test]
fn a_script_that_does_not_fit_the_memory_limit_says_so() {
    let dir = TempDir::new();
    let mut m = manifest("p");
    m["limits"] =
        json!({"max_instructions": 1000, "max_memory_bytes": 65536, "max_execution_ms": 10});
    let entries = "1,".repeat(24 * 1024);
    let script =
        format!("local t = {{{entries}}}\nreturn {{ before_upstream = function() return t end }}");
    write_bundle(dir.path(), "p", &m, &script);
    let error = load(&dir, "p").expect_err("must not load");
    assert_eq!(error.kind, BundleErrorKind::Invalid);
    assert!(
        error.message.contains("max_memory_bytes"),
        "{}",
        error.message
    );
    assert!(
        !error.message.contains("does not compile"),
        "{}",
        error.message
    );
    // A real syntax error still says so.
    write_bundle(dir.path(), "q", &manifest("q"), "return {");
    let error = load(&dir, "q").expect_err("must not load");
    assert!(
        error.message.contains("does not compile"),
        "{}",
        error.message
    );
}

/// A real Lua 5.4 binary chunk (the output of `string.dump`).
fn real_bytecode() -> Vec<u8> {
    let lua = mlua::Lua::new();
    let dumped: mlua::LuaString = lua
        .load("return string.dump(function() return { before_upstream = function() return {} end } end)")
        .eval()
        .unwrap();
    let bytes = dumped.as_bytes().to_vec();
    // The signature plus the version and format bytes of a genuine chunk.
    assert_eq!(&bytes[..6], b"\x1bLuaT\0");
    // Control: the chunk is accepted when binary chunks are allowed, so the
    // loader's refusal below is a defence, not a malformed input.
    lua.load(&bytes)
        .set_mode(mlua::chunk::ChunkMode::Binary)
        .into_function()
        .expect("the dumped chunk loads as binary");
    bytes
}

#[test]
fn precompiled_lua_bytecode_is_refused() {
    let bytes = real_bytecode();
    let dir = TempDir::new();
    write_bundle(dir.path(), "p", &manifest("p"), SCRIPT);
    std::fs::write(dir.path().join("p/plugin.lua"), &bytes).unwrap();
    let error = load(&dir, "p").expect_err("bytecode must not load");
    assert_eq!(error.kind, BundleErrorKind::Invalid);
    // Two layers refuse it: the UTF-8 check (bytecode is not text) and the
    // sandbox's text-only chunk mode. Removing both makes this test fail.
}

#[cfg(unix)]
#[test]
fn symbolic_links_inside_the_root_are_refused() {
    use std::os::unix::fs::symlink;
    let outside = TempDir::new();
    write_bundle(outside.path(), "p", &manifest("p"), SCRIPT);
    let root = TempDir::new();
    symlink(outside.path().join("p"), root.path().join("p")).unwrap();
    assert_eq!(kind(&root, "p"), BundleErrorKind::Invalid);

    let root = TempDir::new();
    write_bundle(root.path(), "q", &manifest("q"), SCRIPT);
    std::fs::remove_file(root.path().join("q/plugin.lua")).unwrap();
    symlink(
        outside.path().join("p/plugin.lua"),
        root.path().join("q/plugin.lua"),
    )
    .unwrap();
    assert_eq!(kind(&root, "q"), BundleErrorKind::Invalid);

    // The root itself may be a link (operators point it at a release dir).
    let parent = TempDir::new();
    symlink(outside.path(), parent.path().join("current")).unwrap();
    assert!(load_bundle(&resolve_root(&parent.path().join("current")).unwrap(), "p").is_ok());
}

#[test]
fn plugin_config_is_checked_against_the_schema() {
    let dir = TempDir::new();
    let mut m = manifest("p");
    m["config_schema"] = json!({
        "type": "object",
        "properties": {
            "value": {"type": "string", "minLength": 1, "maxLength": 8},
            "mode": {"enum": ["a", "b"]},
            "n": {"type": "integer", "minimum": 1, "maximum": 3},
            "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 2}
        },
        "required": ["value"],
        "additionalProperties": false
    });
    write_bundle(dir.path(), "p", &m, SCRIPT);
    let bundle = load(&dir, "p").unwrap();
    let config = |v: Value| -> Map<String, Value> { v.as_object().unwrap().clone() };
    assert!(
        check_config(
            &bundle,
            &config(json!({"value": "ok", "mode": "a", "n": 2, "tags": ["x"]}))
        )
        .is_ok()
    );
    let pointer = |v: Value| check_config(&bundle, &config(v)).unwrap_err().1;
    assert_eq!(pointer(json!({})), "/value");
    assert_eq!(pointer(json!({"value": ""})), "/value");
    assert_eq!(pointer(json!({"value": "123456789"})), "/value");
    assert_eq!(pointer(json!({"value": "ok", "extra": 1})), "/extra");
    assert_eq!(pointer(json!({"value": "ok", "mode": "c"})), "/mode");
    assert_eq!(pointer(json!({"value": "ok", "n": 4})), "/n");
    assert_eq!(pointer(json!({"value": "ok", "n": 1.5})), "/n");
    assert_eq!(pointer(json!({"value": "ok", "tags": ["x", 1]})), "/tags/1");
    assert_eq!(
        pointer(json!({"value": "ok", "tags": ["x", "y", "z"]})),
        "/tags"
    );
    let message = check_config(&bundle, &config(json!({"value": "secret-value-xyz"})))
        .unwrap_err()
        .0;
    assert!(!message.contains("secret"), "{message}");

    let loose = load(
        &{
            let d = TempDir::new();
            write_bundle(d.path(), "p", &manifest("p"), SCRIPT);
            d
        },
        "p",
    );
    // (the TempDir above is dropped after loading; the bundle is in memory)
    let big = config(json!({"blob": "x".repeat(70 * 1024)}));
    assert!(check_config(&loose.unwrap(), &big).is_err());
}

fn loaded_with_schema(schema: Value) -> (TempDir, gateway_lua::Bundle) {
    let dir = TempDir::new();
    let mut m = manifest("p");
    m["config_schema"] = schema;
    write_bundle(dir.path(), "p", &m, SCRIPT);
    let bundle = load(&dir, "p").unwrap();
    (dir, bundle)
}

fn config_of(text: &str) -> Map<String, Value> {
    serde_json::from_str(text).unwrap()
}

#[test]
fn integer_bounds_are_compared_exactly() {
    let (_dir, bundle) = loaded_with_schema(json!({
        "type": "object",
        "properties": {
            "hi": {"type": "integer", "maximum": 9007199254740992u64},
            "lo": {"type": "integer", "minimum": -9007199254740992i64},
            "big": {"type": "integer", "maximum": 18446744073709551614u64},
            "ratio": {"type": "number", "minimum": 0.5, "maximum": 2}
        }
    }));
    let check = |text: &str| check_config(&bundle, &config_of(text)).map_err(|e| e.1);
    assert!(check(r#"{"hi": 9007199254740992}"#).is_ok());
    assert_eq!(check(r#"{"hi": 9007199254740993}"#), Err("/hi".to_string()));
    assert!(check(r#"{"lo": -9007199254740992}"#).is_ok());
    assert_eq!(
        check(r#"{"lo": -9007199254740993}"#),
        Err("/lo".to_string())
    );
    assert!(check(r#"{"big": 18446744073709551614}"#).is_ok());
    assert_eq!(
        check(r#"{"big": 18446744073709551615}"#),
        Err("/big".to_string())
    );
    assert!(check(r#"{"hi": -1}"#).is_ok());
    // Floats and mixed integer/float bounds still work.
    assert!(check(r#"{"ratio": 0.5}"#).is_ok());
    assert!(check(r#"{"ratio": 2}"#).is_ok());
    assert_eq!(check(r#"{"ratio": 0.4}"#), Err("/ratio".to_string()));
    assert_eq!(check(r#"{"ratio": 2.5}"#), Err("/ratio".to_string()));
}

#[test]
fn control_characters_in_config_keys_never_reach_the_pointer_raw() {
    let (_dir, bundle) = loaded_with_schema(json!({
        "type": "object",
        "properties": {"a\nb": {"type": "string"}, "need\rme": {}},
        "required": ["need\rme"],
        "additionalProperties": false
    }));
    let pointer = |text: &str| check_config(&bundle, &config_of(text)).unwrap_err().1;
    let missing = pointer("{}");
    assert_eq!(missing, "/need\\u{d}me");
    let extra = pointer(r#"{"need\rme": 1, "x\nFAKE LOG\u007f": 1}"#);
    assert_eq!(extra, "/x\\u{a}FAKE LOG\\u{7f}");
    let wrong_type = pointer(r#"{"need\rme": 1, "a\nb": 1}"#);
    assert_eq!(wrong_type, "/a\\u{a}b");
    for p in [missing, extra, wrong_type] {
        assert!(!p.chars().any(char::is_control), "{p:?}");
    }
    // Ordinary escaping is unchanged.
    let (_d, plain) = loaded_with_schema(json!({"type": "object", "additionalProperties": false}));
    assert_eq!(
        check_config(&plain, &config_of(r#"{"a/b~c": 1}"#))
            .unwrap_err()
            .1,
        "/a~1b~0c"
    );
}
