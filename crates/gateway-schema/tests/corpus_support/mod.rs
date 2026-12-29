//! Loading of the corpus files, shared by `corpus.rs` and `suite.rs` here and by the oracle crate
//! (`tools/schema-oracle/tests/differential.rs`), which includes this file by path.
#![allow(dead_code)]

use std::fs;
use std::path::PathBuf;

use serde_json::Value;

/// The corpus must not shrink by accident. Raise it when cases are added.
pub const MIN_CASES: usize = 155;

#[derive(Debug)]
pub struct Group {
    pub file: String,
    pub description: String,
    pub schema: Value,
    pub tests: Vec<Case>,
}

#[derive(Debug)]
pub struct Case {
    pub description: String,
    pub instance: Value,
    pub expect: Expect,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Expect {
    Valid,
    Violation { keyword: String, pointer: String },
}

fn text(value: &Value, key: &str) -> String {
    value[key]
        .as_str()
        .unwrap_or_else(|| panic!("missing string `{key}` in {value}"))
        .to_string()
}

fn expect(value: &Value) -> Expect {
    match value {
        Value::String(s) if s == "valid" => Expect::Valid,
        Value::Object(_) => Expect::Violation {
            keyword: text(value, "keyword"),
            pointer: text(value, "pointer"),
        },
        other => panic!("bad `expect`: {other}"),
    }
}

/// The `tests/corpus` folder of `gateway-schema`. The oracle crate includes this file by path
/// and has no corpus of its own, so there it is found two folders up.
fn corpus_root() -> PathBuf {
    let own = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/corpus");
    if own.is_dir() {
        own
    } else {
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../crates/gateway-schema/tests/corpus")
    }
}

/// Every `*.json` file of `tests/corpus/<dir>`, in file name order.
pub fn load_groups(dir: &str) -> Vec<Group> {
    let root = corpus_root().join(dir);
    let mut files: Vec<PathBuf> = fs::read_dir(&root)
        .unwrap_or_else(|e| panic!("{}: {e}", root.display()))
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "json"))
        .collect();
    files.sort();
    assert!(!files.is_empty(), "no corpus files in {}", root.display());
    let mut groups = Vec::new();
    for file in files {
        let name = file.file_name().unwrap().to_string_lossy().to_string();
        let parsed: Value = serde_json::from_str(&fs::read_to_string(&file).unwrap())
            .unwrap_or_else(|e| panic!("{name}: {e}"));
        for group in parsed
            .as_array()
            .unwrap_or_else(|| panic!("{name}: not an array"))
        {
            let tests = group["tests"]
                .as_array()
                .unwrap_or_else(|| panic!("{name}: group without tests"))
                .iter()
                .map(|case| Case {
                    description: text(case, "description"),
                    instance: case["instance"].clone(),
                    expect: expect(&case["expect"]),
                })
                .collect();
            groups.push(Group {
                file: name.clone(),
                description: text(group, "description"),
                schema: group["schema"].clone(),
                tests,
            });
        }
    }
    groups
}

/// One test case of the public JSON Schema Test Suite: a schema and instances with a plain
/// `valid` flag (the suite says nothing about keywords or pointers).
#[derive(Debug)]
pub struct SuiteGroup {
    pub file: String,
    pub description: String,
    pub schema: Value,
    pub tests: Vec<SuiteCase>,
}

#[derive(Debug)]
pub struct SuiteCase {
    pub description: String,
    pub data: Value,
    pub valid: bool,
}

/// The suite release the dialect of this crate is 2020-12.
const DIALECT: u32 = 2020;

/// True when a suite `compatibility` string includes draft 2020-12. A bare number means "this
/// release and later", `<=N` "up to this release", `=N` "only this release"; terms are joined
/// with commas and all must hold.
pub fn compatible_with_2020(compatibility: Option<&str>) -> bool {
    let Some(text) = compatibility else {
        return true;
    };
    text.split(',').all(|term| {
        if let Some(n) = term.strip_prefix("<=") {
            DIALECT <= n.parse::<u32>().unwrap()
        } else if let Some(n) = term.strip_prefix('=') {
            DIALECT == n.parse::<u32>().unwrap()
        } else {
            DIALECT >= term.parse::<u32>().unwrap()
        }
    })
}

/// The `*.json` files of one directory, in file name order.
fn json_files(dir: &PathBuf) -> Vec<PathBuf> {
    let mut files: Vec<PathBuf> = fs::read_dir(dir)
        .unwrap_or_else(|e| panic!("{}: {e}", dir.display()))
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "json"))
        .collect();
    files.sort();
    assert!(!files.is_empty(), "no suite files in {}", dir.display());
    files
}

/// Every group of `tests/corpus/suite/*.json` and `tests/corpus/suite/optional/*.json` that
/// applies to draft 2020-12, and how many were left out because they are for other drafts. The
/// file of an optional group is named `optional/<name>.json`.
pub fn load_suite() -> (Vec<SuiteGroup>, usize) {
    let root = corpus_root().join("suite");
    let files = json_files(&root)
        .into_iter()
        .map(|path| (String::new(), path))
        .chain(
            json_files(&root.join("optional"))
                .into_iter()
                .map(|path| ("optional/".to_string(), path)),
        );
    let mut groups = Vec::new();
    let mut other_dialects = 0;
    for (prefix, file) in files {
        let name = format!("{prefix}{}", file.file_name().unwrap().to_string_lossy());
        let parsed: Value = serde_json::from_str(&fs::read_to_string(&file).unwrap())
            .unwrap_or_else(|e| panic!("{name}: {e}"));
        for group in parsed["tests"].as_array().unwrap() {
            if !compatible_with_2020(group["compatibility"].as_str()) {
                other_dialects += 1;
                continue;
            }
            let tests = group["tests"]
                .as_array()
                .unwrap()
                .iter()
                .map(|case| SuiteCase {
                    description: text(case, "description"),
                    data: case["data"].clone(),
                    valid: case["valid"].as_bool().unwrap(),
                })
                .collect();
            groups.push(SuiteGroup {
                file: name.clone(),
                description: text(group, "description"),
                schema: group["schema"].clone(),
                tests,
            });
        }
    }
    (groups, other_dialects)
}
