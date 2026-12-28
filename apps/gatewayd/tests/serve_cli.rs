use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use serde_json::{Value, json};

/// Runs `gatewayd` and kills it after 20 s, so that a gateway that wrongly
/// starts serving fails the test instead of hanging it.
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

/// The Lua example without its policy, with `plugin_root` set to `root`.
fn lua_config(root: &str) -> Value {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-lua.json")).unwrap()).unwrap();
    doc["spec"]["routes"][0]["policy_ids"] = json!([]);
    doc["spec"]["policies"] = json!([]);
    doc["spec"]["plugin_root"] = json!(root);
    doc
}

fn repo_plugins() -> String {
    format!("{}/../../plugins/lua", env!("CARGO_MANIFEST_DIR"))
}

#[test]
fn serve_reports_a_missing_plugin_root_before_binding() {
    let path = temp_config("lua-missing-root.json", &lua_config("no-such-plugins"));
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(3));
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "PLUGIN_UNAVAILABLE");
    assert_eq!(error["pointer"], "/spec/plugin_root");
    assert!(
        !error["message"]
            .as_str()
            .unwrap()
            .contains("no-such-plugins")
    );
}

#[test]
fn serve_resolves_plugin_root_against_the_real_file_of_a_symlinked_config() {
    let base = Path::new(env!("CARGO_TARGET_TMPDIR")).join("serve_cli_symlink");
    let _ = std::fs::remove_dir_all(&base);
    let (real, link) = (base.join("real"), base.join("link"));
    std::fs::create_dir_all(&real).unwrap();
    std::fs::create_dir_all(&link).unwrap();
    // `plugins` exists only next to the real file.
    std::os::unix::fs::symlink(repo_plugins(), real.join("plugins")).unwrap();
    // An invalid plugin config ends the start quickly, once the bundle is found.
    let mut doc = lua_config("plugins");
    doc["spec"]["plugins"][0]["config"] = json!({ "value": "" });
    std::fs::write(real.join("gateway.json"), serde_json::to_vec(&doc).unwrap()).unwrap();
    std::os::unix::fs::symlink(real.join("gateway.json"), link.join("gateway.json")).unwrap();
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        link.join("gateway.json").to_str().unwrap(),
        "--output",
        "json",
    ]);
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "PLUGIN_INVALID", "{error}");
    assert_eq!(out.status.code(), Some(1));
}

#[test]
fn serve_checks_plugin_config_against_the_bundle_schema() {
    let mut doc = lua_config(&repo_plugins());
    doc["spec"]["plugins"][0]["config"] = json!({ "value": "" });
    let path = temp_config("lua-bad-config.json", &doc);
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "PLUGIN_INVALID");
    assert_eq!(error["pointer"], "/spec/plugins/0/config/value");
}

#[test]
fn serve_refuses_an_unreachable_plugin_server_before_binding_anything() {
    // The socket directory is never created, at the filesystem root, so a
    // plugin server running on the host cannot answer.
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-python.json")).unwrap()).unwrap();
    doc["spec"]["plugin_servers"][0]["socket_path"] =
        json!("/nonexistent-zaaf-plugin-dir/enrich.sock");
    let path = temp_config("python-absent-server.json", &doc);
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    // D7: the handshake finds no socket at the configured path.
    assert_eq!(out.status.code(), Some(3));
    let errors = stdout_json(&out)["errors"].clone();
    assert_eq!(errors.as_array().unwrap().len(), 1);
    assert_eq!(errors[0]["code"], "PLUGIN_UNAVAILABLE");
    assert_eq!(errors[0]["pointer"], "/spec/plugin_servers/0/socket_path");
    // Nothing was started: the refusal comes before any listener or socket.
    assert!(
        !String::from_utf8_lossy(&out.stderr).contains("\"event\":\"starting\""),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
}

/// `gateway-python.json` served on a free listener with its plugin server
/// socket beside the admin socket, where nothing listens, and only the
/// fail-open entry bound.
fn fail_open_python_doc(admin_socket: &str) -> Value {
    let mut doc = serving_doc(admin_socket);
    let python: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-python.json")).unwrap()).unwrap();
    for key in ["plugins", "plugin_servers"] {
        doc["spec"][key] = python["spec"][key].clone();
    }
    doc["spec"]["plugin_servers"][0]["socket_path"] = json!(
        Path::new(admin_socket)
            .with_file_name("enrich.sock")
            .to_string_lossy()
    );
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]);
    doc
}

#[test]
fn a_fail_open_python_entry_on_an_absent_server_starts_and_is_reported() {
    let gateway = Gateway::start_with("python-fail-open", fail_open_python_doc);
    assert!(gateway.ready(), "{}", gateway.log());

    // The start is not refused, and says why the server is unverified: a
    // warning with the closed code and the configuration location, never the
    // socket path.
    let log = gateway.log();
    let lines: Vec<Value> = log
        .lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .filter(|event| event["event"] == "plugin_server_unverified")
        .collect();
    assert_eq!(lines.len(), 1, "{log}");
    assert_eq!(lines[0]["level"], "warn");
    assert_eq!(lines[0]["server"], "enrich");
    assert_eq!(lines[0]["code"], "PLUGIN_UNAVAILABLE");
    assert_eq!(lines[0]["pointer"], "/spec/plugin_servers/0/socket_path");
    assert!(!log.contains("enrich.sock"), "a socket path was logged");

    // `/v1/status` lists the server as not connected, with its closed fields
    // only and no socket path.
    let status = gateway.status();
    let servers = status["python_plugins"].as_array().unwrap();
    assert_eq!(servers.len(), 1, "{status}");
    let server = servers[0].as_object().unwrap();
    let mut keys: Vec<&str> = server.keys().map(String::as_str).collect();
    keys.sort_unstable();
    assert_eq!(
        keys,
        [
            "circuit",
            "connected_at_ms",
            "id",
            "in_flight",
            "last_error_code",
            "queue_depth",
            "state"
        ]
    );
    assert_eq!(server["id"], "enrich");
    assert_eq!(server["state"], "connecting");
    assert_eq!(server["circuit"], "closed");
    assert_eq!(server["connected_at_ms"], Value::Null);
    assert!(!status.to_string().contains("enrich.sock"));
    assert!(
        status["capabilities"]
            .as_array()
            .unwrap()
            .contains(&json!("python_plugins"))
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
fn a_standalone_serve_refuses_secret_references_and_binds_nothing() {
    let mut doc = https_doc(Path::new("unused.pem"), Path::new("unused.pem"));
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    let address = doc["spec"]["listeners"][0]["address"]
        .as_str()
        .unwrap()
        .to_string();
    let path = temp_config("tls-refs.json", &doc);
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    let errors = stdout_json(&out)["errors"].clone();
    assert_eq!(errors.as_array().unwrap().len(), 1);
    assert_eq!(errors[0]["code"], "CAPABILITY_UNAVAILABLE");
    assert_eq!(
        errors[0]["pointer"],
        "/spec/listeners/0/tls/certificate_ref"
    );
    // The refusal comes before any bind: the listener address is still free.
    assert!(std::net::TcpListener::bind(&address).is_ok());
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

/// A short admin socket path in a fresh 0700 directory under /tmp.
fn private_admin_socket() -> String {
    use std::os::unix::fs::PermissionsExt;
    // /tmp, not temp_dir(): a Unix socket path is limited to about 100 bytes.
    let dir = Path::new("/tmp").join(format!("zaaf-cli-{}-{}", std::process::id(), rand_suffix()));
    std::fs::create_dir(&dir).unwrap();
    std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    dir.join("admin.sock").to_string_lossy().into_owned()
}

fn rand_suffix() -> u128 {
    use std::sync::atomic::{AtomicU32, Ordering};
    static COUNTER: AtomicU32 = AtomicU32::new(0);
    // The counter keeps parallel tests apart even if the clock repeats.
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos()
        + u128::from(COUNTER.fetch_add(1, Ordering::SeqCst))
}

/// The minimal example with a free listener port (bind-and-drop, as the other
/// tests do: a listener port 0 is refused by the compiler) and a private
/// admin socket path.
fn serving_doc(admin_socket: &str) -> Value {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap()).unwrap();
    let free = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    doc["spec"]["listeners"][0]["address"] = json!(free.to_string());
    doc["spec"]["admin"]["socket_path"] = json!(admin_socket);
    // Port 0: gateways started in parallel must not share the example's
    // fixed metrics port.
    doc["spec"]["telemetry"]["metrics_address"] = json!("127.0.0.1:0");
    doc
}

#[test]
fn serve_reports_an_unusable_admin_socket_with_exit_3() {
    let dir = std::env::temp_dir().join(format!("zaaf-cli-file-{}", rand_suffix()));
    std::fs::create_dir(&dir).unwrap();
    let file = dir.join("admin.sock");
    std::fs::write(&file, b"not a socket").unwrap();
    let file_path = file.to_string_lossy().into_owned();
    // The listener port is picked by bind-and-drop; retry if another process
    // takes it first (that gives LISTENER_UNAVAILABLE, not the error under test).
    let mut out = None;
    for attempt in 0..5 {
        let doc = serving_doc(&file_path);
        let config = temp_config("admin-file.json", &doc);
        let run = gatewayd_with_timeout(&[
            "serve",
            "--config",
            config.to_str().unwrap(),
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
    assert_eq!(out.status.code(), Some(3));
    let errors = stdout_json(&out)["errors"].clone();
    assert_eq!(errors[0]["code"], "ADMIN_UNAVAILABLE");
    assert_eq!(errors[0]["pointer"], "/spec/admin/socket_path");
    assert_eq!(std::fs::read(&file).unwrap(), b"not a socket");
}

/// A running `gatewayd serve`, killed when dropped.
struct Gateway {
    child: std::process::Child,
    socket: String,
    config: PathBuf,
    stderr: PathBuf,
}

impl Gateway {
    fn start(name: &str) -> Gateway {
        Gateway::start_with(name, serving_doc)
    }

    /// Starts `serve` on the document `doc` builds for a fresh admin socket
    /// path, retrying when the free listener port was taken in between.
    fn start_with(name: &str, doc: impl Fn(&str) -> Value) -> Gateway {
        let stderr = Path::new(env!("CARGO_TARGET_TMPDIR"))
            .join("serve_cli")
            .join(format!("{name}.stderr"));
        for attempt in 0..5 {
            // A fresh socket directory per attempt: dropping a failed attempt
            // removes its directory.
            let socket = private_admin_socket();
            let config = temp_config(&format!("{name}.json"), &doc(&socket));
            std::fs::create_dir_all(stderr.parent().unwrap()).unwrap();
            let child = Command::new(env!("CARGO_BIN_EXE_gatewayd"))
                .args(["serve", "--config", config.to_str().unwrap()])
                .stdout(std::process::Stdio::null())
                .stderr(std::fs::File::create(&stderr).unwrap())
                .spawn()
                .unwrap();
            let mut gateway = Gateway {
                child,
                socket,
                config,
                stderr: stderr.clone(),
            };
            if gateway.wait_until(|g| g.ready(), 30) {
                return gateway;
            }
            // Most likely the free port was taken in between: try again.
            let log = gateway.log();
            assert!(attempt < 4, "gateway never became ready:\n{log}");
        }
        unreachable!()
    }

    /// How many `generation_drained` lines the log has for `generation`.
    /// Exactly one is correct: the janitor writes it, and the telemetry hook
    /// must not write a second one.
    fn drained_lines(&self, generation: u64) -> usize {
        self.log()
            .lines()
            .filter_map(|line| serde_json::from_str::<Value>(line).ok())
            .filter(|event| {
                event["event"] == "generation_drained" && event["generation"] == generation
            })
            .count()
    }

    fn log(&self) -> String {
        std::fs::read_to_string(&self.stderr).unwrap_or_default()
    }

    /// Polls `condition` until it holds or `seconds` pass.
    fn wait_until(&mut self, condition: impl Fn(&mut Gateway) -> bool, seconds: u64) -> bool {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(seconds);
        while std::time::Instant::now() < deadline {
            if condition(self) {
                return true;
            }
            if self.child.try_wait().unwrap().is_some() {
                return false;
            }
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
        false
    }

    /// One HTTP exchange on the admin socket: (status, parsed JSON body).
    fn request(&self, method: &str, path: &str) -> Option<(u16, Value)> {
        use std::io::{Read, Write};
        let mut stream = std::os::unix::net::UnixStream::connect(&self.socket).ok()?;
        stream
            .set_read_timeout(Some(std::time::Duration::from_secs(40)))
            .ok()?;
        write!(stream, "{method} {path} HTTP/1.1\r\nHost: gateway\r\n\r\n").ok()?;
        let mut raw = Vec::new();
        stream.read_to_end(&mut raw).ok()?;
        let text = String::from_utf8_lossy(&raw).into_owned();
        let status = text.split(' ').nth(1)?.parse().ok()?;
        let body = text.split_once("\r\n\r\n")?.1;
        Some((status, serde_json::from_str(body).unwrap_or(Value::Null)))
    }

    fn ready(&self) -> bool {
        matches!(self.request("GET", "/health/ready"), Some((200, _)))
    }

    fn status(&self) -> Value {
        self.request("GET", "/v1/status")
            .map_or(Value::Null, |(_, body)| body)
    }

    fn signal(&self, name: &str) {
        let ok = Command::new("kill")
            .args([&format!("-{name}"), &self.child.id().to_string()])
            .status()
            .unwrap()
            .success();
        assert!(ok, "kill -{name} failed");
    }

    fn write_config(&self, bytes: &[u8]) {
        std::fs::write(&self.config, bytes).unwrap();
    }
}

impl Drop for Gateway {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        if let Some(dir) = Path::new(&self.socket).parent() {
            let _ = std::fs::remove_dir_all(dir);
        }
    }
}

fn sha256_hex(bytes: &[u8]) -> String {
    openssl::sha::sha256(bytes)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

#[test]
fn sighup_reloads_the_file_and_reports_its_raw_digest() {
    let mut gateway = Gateway::start("sighup-reload");
    let original = std::fs::read(&gateway.config).unwrap();
    let first = gateway.status();
    assert_eq!(first["generation"], 1);
    assert_eq!(first["config_sha256"], sha256_hex(&original));
    assert_eq!(first["last_reload"], Value::Null);

    // Whitespace only: the compiled configuration is identical, the bytes are
    // not, so the digest proves the raw file bytes are hashed.
    let mut edited = original.clone();
    edited.extend_from_slice(b"\n\n");
    gateway.write_config(&edited);
    gateway.signal("HUP");
    assert!(
        gateway.wait_until(|g| g.status()["generation"] == 2, 40),
        "{}",
        gateway.log()
    );
    let second = gateway.status();
    assert_eq!(second["config_sha256"], sha256_hex(&edited));
    assert_ne!(second["config_sha256"], first["config_sha256"]);
    assert_eq!(second["last_reload"]["trigger"], "sighup");
    assert_eq!(second["last_reload"]["result"], "ok");

    // Generation 1 is owned by the tracker alone once the store and every
    // request let go of it, so the janitor drops it and says so. This fails if
    // `serve` keeps a startup handle on generation 1, if the store and the
    // tracker hold different snapshots, or if the janitor is not running.
    assert!(
        gateway.wait_until(
            |g| g.status()["retained_generations"] == json!([]) && g.drained_lines(1) >= 1,
            40
        ),
        "{}",
        gateway.log()
    );

    // An identical file still publishes a new generation.
    gateway.signal("HUP");
    assert!(
        gateway.wait_until(|g| g.status()["generation"] == 3, 40),
        "{}",
        gateway.log()
    );
    assert_eq!(gateway.status()["config_sha256"], sha256_hex(&edited));
    // Generation 2 drains a janitor tick or more after generation 1 did, so
    // a duplicate line for generation 1 would be in the log by then.
    assert!(
        gateway.wait_until(|g| g.drained_lines(2) >= 1, 40),
        "{}",
        gateway.log()
    );
    assert_eq!(gateway.drained_lines(1), 1, "{}", gateway.log());
    assert_eq!(gateway.drained_lines(2), 1, "{}", gateway.log());
    let log = gateway.log();
    assert!(log.contains("\"event\":\"reload\""), "{log}");
    assert!(log.contains("\"trigger\":\"sighup\""), "{log}");
    assert!(log.contains("\"changed\":true"), "{log}");
    assert!(log.contains("\"changed\":false"), "{log}");
}

#[test]
fn sighup_with_an_invalid_file_keeps_serving_the_old_generation() {
    let mut gateway = Gateway::start("sighup-invalid");
    let original = std::fs::read(&gateway.config).unwrap();
    gateway.write_config(b"{ not json");
    gateway.signal("HUP");
    assert!(
        gateway.wait_until(|g| g.status()["last_reload"]["result"] == "invalid", 40),
        "{}",
        gateway.log()
    );
    let status = gateway.status();
    assert_eq!(status["generation"], 1);
    assert_eq!(status["config_sha256"], sha256_hex(&original));
    assert_eq!(status["last_reload"]["trigger"], "sighup");
    assert!(gateway.ready(), "the gateway keeps serving");

    // The process survived SIGHUP and still reloads once the file is fixed.
    gateway.write_config(&original);
    gateway.signal("HUP");
    assert!(
        gateway.wait_until(|g| g.status()["generation"] == 2, 40),
        "{}",
        gateway.log()
    );
}

#[test]
fn a_shutdown_signal_turns_readiness_to_503_for_the_grace_period() {
    let mut gateway = Gateway::start("sigterm-ready");
    assert!(gateway.ready());
    gateway.signal("TERM");
    // Pingora keeps serving for the 55 s grace period; the admin socket
    // stays up and reports not-ready.
    assert!(
        gateway.wait_until(
            |g| matches!(g.request("GET", "/health/ready"), Some((503, _))),
            30
        ),
        "{}",
        gateway.log()
    );
    let (code, body) = gateway.request("GET", "/health/ready").unwrap();
    assert_eq!(code, 503);
    assert!(
        body["reasons"]
            .as_array()
            .unwrap()
            .contains(&json!("shutting_down"))
    );
    assert_eq!(gateway.status()["shutting_down"], true);
    let (code, body) = gateway.request("POST", "/v1/reload").unwrap();
    assert_eq!(code, 503);
    assert_eq!(body["code"], "shutting_down");
}

#[test]
fn a_fast_shutdown_exits_cleanly_and_removes_the_admin_socket() {
    let mut gateway = Gateway::start("sigint-exit");
    assert!(Path::new(&gateway.socket).exists());
    gateway.signal("INT");
    let mut exited = false;
    for _ in 0..600 {
        if gateway.child.try_wait().unwrap().is_some() {
            exited = true;
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
    assert!(exited, "{}", gateway.log());
    assert!(!Path::new(&gateway.socket).exists(), "socket left behind");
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
