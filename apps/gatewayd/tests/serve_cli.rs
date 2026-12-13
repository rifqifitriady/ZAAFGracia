use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use serde_json::{Value, json};

fn gatewayd(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_gatewayd"))
        .args(args)
        .output()
        .unwrap()
}

/// Like `gatewayd`, but kills the process after 20 s so that a gateway that
/// wrongly starts serving fails the test instead of hanging it.
fn gatewayd_with_timeout(args: &[&str]) -> Output {
    use std::process::Stdio;
    use std::time::{Duration, Instant};

    let mut child = Command::new(env!("CARGO_BIN_EXE_gatewayd"))
        .args(args)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(20);
    while child.try_wait().unwrap().is_none() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(50));
    }
    let _ = child.kill();
    child.wait_with_output().unwrap()
}

fn example(name: &str) -> String {
    format!(
        "{}/../../examples/standalone/{name}",
        env!("CARGO_MANIFEST_DIR")
    )
}

fn stdout_json(out: &Output) -> Value {
    serde_json::from_slice(&out.stdout).unwrap()
}

fn temp_config(name: &str, doc: &Value) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join("serve_cli");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(name);
    std::fs::write(&path, serde_json::to_vec(doc).unwrap()).unwrap();
    path
}

#[test]
fn serve_refuses_policies_it_cannot_enforce() {
    let out = gatewayd(&[
        "serve",
        "--config",
        &example("gateway.json"),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(
        stdout_json(&out),
        json!({ "valid": false, "errors": [{
            "code": "CAPABILITY_UNAVAILABLE",
            "pointer": "/spec/routes/0/policy_ids",
            "message": "JWT and rate-limit policies are not enforced by this build (planned for V4); remove them to serve"
        }]})
    );
}

#[test]
fn serve_refuses_lua_plugins() {
    let out = gatewayd(&[
        "serve",
        "--config",
        &example("gateway-lua.json"),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    let pointers: Vec<String> = stdout_json(&out)["errors"]
        .as_array()
        .unwrap()
        .iter()
        .map(|e| e["pointer"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(
        pointers,
        ["/spec/routes/0/policy_ids", "/spec/routes/0/plugin_ids"]
    );
}

#[test]
fn serve_reports_busy_listener_address() {
    let busy = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap()).unwrap();
    doc["spec"]["listeners"][0]["address"] = json!(busy.local_addr().unwrap().to_string());
    let path = temp_config("busy.json", &doc);
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(3));
    assert_eq!(
        stdout_json(&out)["errors"][0],
        json!({
            "code": "LISTENER_UNAVAILABLE",
            "pointer": "/spec/listeners/0/address",
            "message": "cannot bind listener: address in use"
        })
    );
}

#[test]
fn serve_reports_unresolvable_endpoint() {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap()).unwrap();
    let free = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    doc["spec"]["listeners"][0]["address"] = json!(free.to_string());
    doc["spec"]["backends"][0]["endpoints"][0]["address"] = json!("does-not-exist.invalid:80");
    let path = temp_config("unresolvable.json", &doc);
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(3));
    assert_eq!(
        stdout_json(&out)["errors"][0]["code"],
        "ENDPOINT_UNRESOLVED"
    );
}

/// Two listeners whose addresses overlap (wildcard + specific, same port) must
/// be reported as a startup error with exit code 3, not as a panic.
#[test]
fn serve_reports_overlapping_listener_addresses() {
    let free = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap()).unwrap();
    let mut second = doc["spec"]["listeners"][0].clone();
    doc["spec"]["listeners"][0]["address"] = json!(format!("0.0.0.0:{free}"));
    second["id"] = json!("http-local");
    second["address"] = json!(format!("127.0.0.1:{free}"));
    doc["spec"]["listeners"]
        .as_array_mut()
        .unwrap()
        .push(second);
    let path = temp_config("overlap.json", &doc);
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(!stderr.contains("panicked"), "{stderr}");
    assert_eq!(out.status.code(), Some(3), "{stderr}");
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "LISTENER_UNAVAILABLE");
    assert_eq!(error["pointer"], "/spec/listeners/1/address");
}

/// The minimal example with a free listener port and an HTTPS listener whose
/// certificate and key files are `cert` and `key`.
fn https_doc(cert: &Path, key: &Path) -> Value {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap()).unwrap();
    let free = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    doc["spec"]["listeners"][0]["address"] = json!(free.to_string());
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] = json!({
        "certificate_file": cert.to_str().unwrap(),
        "private_key_file": key.to_str().unwrap(),
    });
    doc
}

#[test]
fn serve_reports_missing_listener_certificate_with_exit_3() {
    let missing = Path::new(env!("CARGO_TARGET_TMPDIR")).join("no-such-cert.pem");
    let path = temp_config("tls-missing.json", &https_doc(&missing, &missing));
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(3));
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "TLS_UNAVAILABLE");
    assert_eq!(error["pointer"], "/spec/listeners/0/tls/certificate_file");
    assert!(!String::from_utf8_lossy(&out.stdout).contains("no-such-cert"));
}

#[test]
fn serve_reports_unusable_listener_certificate_with_exit_1() {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join("serve_cli");
    std::fs::create_dir_all(&dir).unwrap();
    let garbage = dir.join("garbage.pem");
    std::fs::write(&garbage, "not a certificate").unwrap();
    let path = temp_config("tls-garbage.json", &https_doc(&garbage, &garbage));
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "TLS_INVALID");
    assert_eq!(error["pointer"], "/spec/listeners/0/tls/certificate_file");
}

#[test]
fn serve_reports_unusable_upstream_ca_file_with_exit_1() {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join("serve_cli");
    std::fs::create_dir_all(&dir).unwrap();
    let garbage = dir.join("garbage-ca.pem");
    std::fs::write(&garbage, "not a bundle").unwrap();
    // The listener port is picked by bind-and-drop, so another process can
    // take it before serve probes it, which gives exit 3 (LISTENER_UNAVAILABLE)
    // instead of the CA error. Retry with a fresh port; the CA error is the
    // outcome under test and is deterministic once the probe succeeds.
    let mut out = None;
    for attempt in 0..5 {
        let mut doc: Value =
            serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap())
                .unwrap();
        let free = std::net::TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap();
        doc["spec"]["listeners"][0]["address"] = json!(free.to_string());
        doc["spec"]["backends"][0]["tls"] = json!({
            "enabled": true,
            "server_name": "echo.internal",
            "ca_file": garbage.to_str().unwrap(),
        });
        let path = temp_config("tls-bad-ca.json", &doc);
        let run = gatewayd_with_timeout(&[
            "serve",
            "--config",
            path.to_str().unwrap(),
            "--output",
            "json",
        ]);
        let lost_port_race = run.status.code() == Some(3)
            && stdout_json(&run)["errors"][0]["code"] == "LISTENER_UNAVAILABLE";
        out = Some(run);
        if !lost_port_race || attempt == 4 {
            break;
        }
    }
    let out = out.unwrap();
    assert_eq!(out.status.code(), Some(1));
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "TLS_INVALID");
    assert_eq!(error["pointer"], "/spec/backends/0/tls/ca_file");
}

#[cfg(unix)]
#[test]
fn serve_sends_ready_to_notify_socket_after_listeners_accept() {
    use std::io::{BufRead, BufReader};
    use std::os::unix::net::UnixDatagram;
    use std::process::Stdio;
    use std::time::Duration;

    // Short directory: sockaddr_un paths are limited to about 100 bytes.
    let dir = std::env::temp_dir().join(format!("zg-notify-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let socket_path = dir.join("notify.sock");
    let _ = std::fs::remove_file(&socket_path);
    let notify = UnixDatagram::bind(&socket_path).unwrap();
    notify
        .set_read_timeout(Some(Duration::from_secs(40)))
        .unwrap();

    // Bind-and-drop port choice can lose a race (exit 3 LISTENER_UNAVAILABLE);
    // retry with a fresh port. READY=1 is the outcome under test.
    let mut received = None;
    for attempt in 0..5 {
        let mut doc: Value =
            serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap())
                .unwrap();
        let free = std::net::TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap();
        doc["spec"]["listeners"][0]["address"] = json!(free.to_string());
        // Never touch system paths or fixed ports, whichever release binds them.
        doc["spec"]["admin"]["socket_path"] = json!(dir.join("admin.sock").to_str().unwrap());
        doc["spec"]["telemetry"]["metrics_address"] = json!("127.0.0.1:0");
        let path = temp_config("notify.json", &doc);
        let mut child = Command::new(env!("CARGO_BIN_EXE_gatewayd"))
            .args(["serve", "--config", path.to_str().unwrap()])
            .env("NOTIFY_SOCKET", &socket_path)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let mut buf = [0u8; 64];
        let got = notify.recv(&mut buf).ok().map(|n| buf[..n].to_vec());
        let _ = child.kill();
        let out = child.wait_with_output().unwrap();
        let lost_port_race = got.is_none()
            && out.status.code() == Some(3)
            && String::from_utf8_lossy(&out.stdout).contains("LISTENER_UNAVAILABLE");
        if got.is_some() {
            // READY=1 must come after the `ready` event, never before.
            let ready_logged = BufReader::new(&out.stderr[..])
                .lines()
                .map_while(Result::ok)
                .any(|line| line.contains("\"event\":\"ready\""));
            assert!(ready_logged, "READY=1 sent but no ready event was logged");
        }
        received = got;
        if !lost_port_race || attempt == 4 {
            break;
        }
    }
    let _ = std::fs::remove_dir_all(&dir);
    assert_eq!(received.as_deref(), Some(&b"READY=1"[..]));
}
