//! Loading of the corpus files, shared by the test files that run the corpus.
#![allow(dead_code)]

use std::fs;
use std::path::PathBuf;

use serde_json::Value;

/// The corpus must not shrink by accident. Raise it when cases are added.
pub const MIN_CASES: usize = 133;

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

/// Every `*.json` file of `tests/corpus/<dir>`, in file name order.
pub fn load_groups(dir: &str) -> Vec<Group> {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("tests/corpus")
        .join(dir);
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
