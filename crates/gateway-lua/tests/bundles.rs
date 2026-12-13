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
