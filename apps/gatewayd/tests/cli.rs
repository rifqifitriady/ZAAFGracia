use std::process::Command;

fn gatewayd() -> Command {
    Command::new(env!("CARGO_BIN_EXE_gatewayd"))
}

#[test]
fn version_prints_package_version() {
    let out = gatewayd().arg("--version").output().unwrap();
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert_eq!(
        stdout.trim(),
        format!("gatewayd {}", env!("CARGO_PKG_VERSION"))
    );
}

#[test]
fn help_exits_zero_and_names_the_product() {
    let out = gatewayd().arg("--help").output().unwrap();
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert!(stdout.contains("ZAAF Gracia API Gateway data plane"));
}

#[test]
fn unknown_command_exits_two() {
    let out = gatewayd().arg("frobnicate").output().unwrap();
    assert_eq!(out.status.code(), Some(2));
}
