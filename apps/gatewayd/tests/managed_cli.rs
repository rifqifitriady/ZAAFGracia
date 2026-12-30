//! `gatewayd check --managed` and `gatewayd serve --managed` without a
//! control plane (C2 spec §3.1, §3.3): argument rules, bootstrap and
//! identity exit codes, and the waiting state before the first snapshot.
//! Snapshots, fencing and reconnects are covered end to end by
//! `tests/integration/test_distribution.py` and `test_fencing.py`.

use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Output, Stdio};
use std::time::{Duration, Instant};

use openssl::asn1::Asn1Time;
use openssl::bn::BigNum;
use openssl::ec::{EcGroup, EcKey};
use openssl::hash::MessageDigest;
use openssl::nid::Nid;
use openssl::pkey::{PKey, Private};
use openssl::x509::extension::{BasicConstraints, SubjectAlternativeName};
use openssl::x509::{X509, X509NameBuilder};
use serde_json::{Value, json};

fn key() -> PKey<Private> {
    let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
    PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap()
}

fn cert(
    cn: &str,
    issuer: Option<(&X509, &PKey<Private>)>,
    key: &PKey<Private>,
    uris: &[&str],
    days: (u32, u32),
) -> X509 {
    let mut name = X509NameBuilder::new().unwrap();
    name.append_entry_by_text("CN", cn).unwrap();
    let name = name.build();
    let mut b = X509::builder().unwrap();
    b.set_version(2).unwrap();
    b.set_subject_name(&name).unwrap();
    b.set_issuer_name(issuer.map_or(&name, |(c, _)| c.subject_name()))
        .unwrap();
    b.set_pubkey(key).unwrap();
    b.set_serial_number(&BigNum::from_u32(7).unwrap().to_asn1_integer().unwrap())
        .unwrap();
    b.set_not_before(&Asn1Time::days_from_now(days.0).unwrap())
        .unwrap();
    b.set_not_after(&Asn1Time::days_from_now(days.1).unwrap())
        .unwrap();
    if issuer.is_none() {
        b.append_extension(BasicConstraints::new().critical().ca().build().unwrap())
            .unwrap();
    } else {
        let mut san = SubjectAlternativeName::new();
        san.dns("node.example");
        for uri in uris {
            san.uri(uri);
        }
        let ext = san
            .build(&b.x509v3_context(issuer.map(|(c, _)| &**c), None))
            .unwrap();
        b.append_extension(ext).unwrap();
    }
    b.sign(issuer.map_or(key, |(_, k)| k), MessageDigest::sha256())
        .unwrap();
    b.build()
}

/// A short private directory under /tmp (Unix socket paths are short).
fn private_dir(label: &str) -> PathBuf {
    static NEXT: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
    let n = NEXT.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    let dir = Path::new("/tmp").join(format!("zgm-{label}-{}-{n}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir(&dir).unwrap();
    std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    dir
}

struct Node {
    dir: PathBuf,
    bootstrap: PathBuf,
}

impl Drop for Node {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Node {
    /// Identity files for `uris`, a CA bundle and a bootstrap whose endpoint
    /// is a closed local port (nothing answers).
    fn new(label: &str, uris: &[&str], key_mode: u32, days: (u32, u32)) -> Node {
        let dir = private_dir(label);
        let ca_key = key();
        let ca = cert("test CA", None, &ca_key, &[], (0, 2));
        let node_key = key();
        let leaf = cert("node", Some((&ca, &ca_key)), &node_key, uris, days);
        std::fs::write(dir.join("ca.pem"), ca.to_pem().unwrap()).unwrap();
        std::fs::write(dir.join("node.crt"), leaf.to_pem().unwrap()).unwrap();
        std::fs::write(
            dir.join("node.key"),
            node_key.private_key_to_pem_pkcs8().unwrap(),
        )
        .unwrap();
        std::fs::set_permissions(
            dir.join("node.key"),
            std::fs::Permissions::from_mode(key_mode),
        )
        .unwrap();
        let closed = std::net::TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap();
        let doc = json!({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": { "endpoint": format!("https://127.0.0.1:{}", closed.port()) },
            "identity": {
                "certificate_file": dir.join("node.crt"),
                "private_key_file": dir.join("node.key"),
                "ca_file": dir.join("ca.pem"),
            },
            "admin": { "socket_path": dir.join("admin.sock") },
            "telemetry": { "metrics_address": "127.0.0.1:0" },
            "cache": { "directory": dir.join("cache") }
        });
        let bootstrap = dir.join("bootstrap.json");
        std::fs::write(&bootstrap, serde_json::to_vec(&doc).unwrap()).unwrap();
        Node { dir, bootstrap }
    }

    fn edit(&self, change: impl FnOnce(&mut Value)) {
        let mut doc: Value =
            serde_json::from_slice(&std::fs::read(&self.bootstrap).unwrap()).unwrap();
        change(&mut doc);
        std::fs::write(&self.bootstrap, serde_json::to_vec(&doc).unwrap()).unwrap();
    }

    fn socket(&self) -> PathBuf {
        self.dir.join("admin.sock")
    }
}

fn gatewayd(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_gatewayd"))
        .args(args)
        .output()
        .unwrap()
}

fn check_json(node: &Node) -> (Option<i32>, Value) {
    let out = gatewayd(&[
        "check",
        "--managed",
        node.bootstrap.to_str().unwrap(),
        "--output",
        "json",
    ]);
    (
        out.status.code(),
        serde_json::from_slice(&out.stdout).unwrap_or(Value::Null),
    )
}

/// Runs `serve --managed` and kills it after 20 s at most.
fn serve_briefly(node: &Node) -> (Option<i32>, Value) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_gatewayd"))
        .args([
            "serve",
            "--managed",
            node.bootstrap.to_str().unwrap(),
            "--output",
            "json",
        ])
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(20);
    while child.try_wait().unwrap().is_none() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(50));
    }
    let _ = child.kill();
    let out = child.wait_with_output().unwrap();
    (
        out.status.code(),
        serde_json::from_slice(&out.stdout).unwrap_or(Value::Null),
    )
}

#[test]
fn serve_and_check_take_exactly_one_source() {
    let node = Node::new("args", &["zaaf://node/edge-1"], 0o600, (0, 1));
    let both = gatewayd(&[
        "serve",
        "--config",
        "x.json",
        "--managed",
        node.bootstrap.to_str().unwrap(),
    ]);
    assert_eq!(both.status.code(), Some(2));
    assert_eq!(gatewayd(&["serve"]).status.code(), Some(2));
    assert_eq!(gatewayd(&["check"]).status.code(), Some(2));
}

#[test]
fn check_managed_validates_the_bootstrap_and_loads_the_identity() {
    let node = Node::new("check", &["zaaf://node/edge-1"], 0o600, (0, 1));
    let (code, body) = check_json(&node);
    assert_eq!(code, Some(0), "{body}");
    assert_eq!(
        (
            body["valid"].as_bool(),
            body["node_id"].as_str(),
            body["serial"].as_str()
        ),
        (Some(true), Some("edge-1"), Some("7"))
    );
}

#[test]
fn check_managed_accepts_a_known_source_and_names_the_pointer_of_an_unknown_one() {
    for source in ["control-plane", "kubernetes"] {
        let node = Node::new("source-ok", &["zaaf://node/edge-1"], 0o600, (0, 1));
        node.edit(|doc| doc["source"] = json!(source));
        let (code, body) = check_json(&node);
        assert_eq!(code, Some(0), "{source}: {body}");
    }
    let node = Node::new("source-bad", &["zaaf://node/edge-1"], 0o600, (0, 1));
    node.edit(|doc| doc["source"] = json!("cluster"));
    let (code, body) = check_json(&node);
    assert_eq!(code, Some(1), "{body}");
    assert!(body.to_string().contains("/source"), "{body}");
}

#[test]
fn a_node_with_the_kubernetes_source_says_so_in_its_status() {
    let node = Node::new("kube", &["zaaf://node/edge-1"], 0o600, (0, 1));
    node.edit(|doc| doc["source"] = json!("kubernetes"));
    let notify_path = node.dir.join("notify.sock");
    let notify = std::os::unix::net::UnixDatagram::bind(&notify_path).unwrap();
    notify
        .set_read_timeout(Some(Duration::from_secs(20)))
        .unwrap();
    let _managed = start(&node, Some(&notify_path));
    let mut buf = [0u8; 16];
    let n = notify.recv(&mut buf).unwrap();
    assert_eq!(&buf[..n], b"READY=1");
    let (_, status) = request(&node.socket(), "GET", "/v1/status").unwrap();
    assert_eq!(status["managed"]["source"], "kubernetes");
    assert_eq!(status["managed"]["state"], "waiting_for_snapshot");
}

#[test]
fn bootstrap_problems_exit_3_when_unreadable_and_1_when_invalid() {
    let node = Node::new("boot", &["zaaf://node/edge-1"], 0o600, (0, 1));
    let missing = gatewayd(&[
        "check",
        "--managed",
        "/nonexistent/bootstrap.json",
        "--output",
        "json",
    ]);
    assert_eq!(missing.status.code(), Some(3));
    node.edit(|doc| {
        doc["kind"] = json!("GatewayConfig");
        doc["control_plane"]["endpoint"] = json!("http://cp:1");
    });
    let (code, body) = check_json(&node);
    assert_eq!(code, Some(1));
    let pointers: Vec<&str> = body["errors"]
        .as_array()
        .unwrap()
        .iter()
        .map(|e| e["pointer"].as_str().unwrap())
        .collect();
    assert_eq!(pointers, ["/kind", "/control_plane/endpoint"]);
    assert!(
        body["errors"]
            .as_array()
            .unwrap()
            .iter()
            .all(|e| e["code"] == "BOOTSTRAP_INVALID")
    );
    assert_eq!(serve_briefly(&node).0, Some(1));
}

#[test]
fn identity_problems_exit_3_when_unreadable_and_1_when_invalid() {
    let unreadable = Node::new("idu", &["zaaf://node/edge-1"], 0o600, (0, 1));
    std::fs::remove_file(unreadable.dir.join("node.crt")).unwrap();
    let (code, body) = check_json(&unreadable);
    assert_eq!(
        (code, body["errors"][0]["code"].as_str()),
        (Some(3), Some("IDENTITY_UNAVAILABLE"))
    );
    assert_eq!(serve_briefly(&unreadable).0, Some(3));

    let world = Node::new("idw", &["zaaf://node/edge-1"], 0o644, (0, 1));
    let (code, body) = check_json(&world);
    assert_eq!(
        (code, body["errors"][0]["code"].as_str()),
        (Some(1), Some("IDENTITY_INVALID"))
    );
    assert_eq!(body["errors"][0]["pointer"], "/identity/private_key_file");

    let two = Node::new("id2", &["zaaf://node/a", "zaaf://node/b"], 0o600, (0, 1));
    let (code, body) = check_json(&two);
    assert_eq!(
        (code, body["errors"][0]["pointer"].as_str()),
        (Some(1), Some("/identity/certificate_file"))
    );
    assert_eq!(serve_briefly(&two).0, Some(1));
}

/// A running `serve --managed`, killed when dropped.
struct Managed {
    child: Child,
    stderr: PathBuf,
}

impl Drop for Managed {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn request(socket: &Path, method: &str, path: &str) -> Option<(u16, Value)> {
    use std::io::{Read, Write};
    let mut stream = std::os::unix::net::UnixStream::connect(socket).ok()?;
    stream
        .set_read_timeout(Some(Duration::from_secs(10)))
        .ok()?;
    write!(
        stream,
        "{method} {path} HTTP/1.1\r\nHost: gateway\r\ncontent-length: 0\r\n\r\n"
    )
    .ok()?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).ok()?;
    let text = String::from_utf8_lossy(&raw).into_owned();
    let status = text.split(' ').nth(1)?.parse().ok()?;
    Some((
        status,
        serde_json::from_str(text.split_once("\r\n\r\n")?.1).unwrap_or(Value::Null),
    ))
}

fn start(node: &Node, notify: Option<&Path>) -> Managed {
    let stderr = node.dir.join("gatewayd.stderr");
    let mut command = Command::new(env!("CARGO_BIN_EXE_gatewayd"));
    command
        .args(["serve", "--managed", node.bootstrap.to_str().unwrap()])
        .stdout(Stdio::null())
        .stderr(std::fs::File::create(&stderr).unwrap());
    if let Some(notify) = notify {
        command.env("NOTIFY_SOCKET", notify);
    }
    let managed = Managed {
        child: command.spawn().unwrap(),
        stderr,
    };
    let deadline = Instant::now() + Duration::from_secs(20);
    while request(&node.socket(), "GET", "/health/live").is_none() {
        assert!(Instant::now() < deadline, "admin socket never came up");
        std::thread::sleep(Duration::from_millis(25));
    }
    managed
}

#[test]
fn before_the_first_snapshot_the_node_waits_sends_ready_and_stops_on_sigterm() {
    let node = Node::new("wait", &["zaaf://node/edge-1"], 0o600, (0, 1));
    let notify_path = node.dir.join("notify.sock");
    let notify = std::os::unix::net::UnixDatagram::bind(&notify_path).unwrap();
    notify
        .set_read_timeout(Some(Duration::from_secs(20)))
        .unwrap();
    let mut managed = start(&node, Some(&notify_path));
    let mut buf = [0u8; 16];
    let n = notify.recv(&mut buf).unwrap();
    assert_eq!(&buf[..n], b"READY=1");

    let (code, body) = request(&node.socket(), "GET", "/health/ready").unwrap();
    assert_eq!(
        (code, body),
        (503, json!({ "ready": false, "reasons": ["no_snapshot"] }))
    );
    let (_, status) = request(&node.socket(), "GET", "/v1/status").unwrap();
    assert_eq!(status["generation"], 0);
    assert_eq!(status["config_sha256"], Value::Null);
    assert_eq!(status["managed"]["state"], "waiting_for_snapshot");
    assert_eq!(status["managed"]["node_id"], "edge-1");
    assert_eq!(status["managed"]["identity"]["serial"], "7");
    let mut names: Vec<String> = status["capabilities"]
        .as_array()
        .unwrap()
        .iter()
        .map(|name| name.as_str().unwrap().to_string())
        .collect();
    let listed = names.len();
    names.sort();
    names.dedup();
    assert_eq!(names.len(), listed, "a capability is listed twice");
    assert_eq!(status["managed"]["source"], "control-plane");
    assert!(
        status["capabilities"]
            .as_array()
            .unwrap()
            .contains(&json!("secret_bundle"))
    );
    assert!(
        status["capabilities"]
            .as_array()
            .unwrap()
            .contains(&json!("kubernetes_source"))
    );
    assert!(
        status["capabilities"]
            .as_array()
            .unwrap()
            .contains(&json!("jwt_identity"))
    );
    assert!(
        status["capabilities"]
            .as_array()
            .unwrap()
            .contains(&json!("authorization"))
    );
    assert!(
        status["capabilities"]
            .as_array()
            .unwrap()
            .contains(&json!("response_cache"))
    );
    for name in ["jwt_profile", "introspection"] {
        assert!(
            status["capabilities"]
                .as_array()
                .unwrap()
                .contains(&json!(name)),
            "{name}"
        );
    }
    assert!(
        status["capabilities"]
            .as_array()
            .unwrap()
            .contains(&json!("managed_staleness"))
    );
    assert!(
        status["capabilities"]
            .as_array()
            .unwrap()
            .contains(&json!("python_plugins"))
    );
    // Before the first snapshot there is no generation, so no plugin server.
    assert_eq!(status["python_plugins"], json!([]));
    assert_eq!(
        status["managed"]["startup"],
        json!({ "wait_seconds": 15, "source": null })
    );
    assert_eq!(status["managed"]["cache"]["enabled"], true);
    assert_eq!(status["managed"]["cache"]["last_load"]["result"], "absent");
    assert_eq!(status["managed"]["staleness"]["stale"], false);
    assert_eq!(status["managed"]["health_address"], Value::Null);
    let (code, body) = request(&node.socket(), "POST", "/v1/reload").unwrap();
    assert_eq!((code, body["code"].as_str()), (409, Some("MANAGED_MODE")));
    let deadline = Instant::now() + Duration::from_secs(10);
    while request(&node.socket(), "GET", "/v1/status").unwrap().1["managed"]["control_plane"]["last_error"].is_null() {
        assert!(Instant::now() < deadline, "no connection attempt was reported");
        std::thread::sleep(Duration::from_millis(50));
    }

    let started = Instant::now();
    assert!(
        Command::new("kill")
            .args(["-TERM", &managed.child.id().to_string()])
            .status()
            .unwrap()
            .success()
    );
    let code = loop {
        if let Some(status) = managed.child.try_wait().unwrap() {
            break status.code();
        }
        assert!(
            started.elapsed() < Duration::from_secs(1),
            "did not exit within 1 s"
        );
        std::thread::sleep(Duration::from_millis(10));
    };
    assert_eq!(code, Some(0));
    assert!(!node.socket().exists(), "the admin socket was left behind");
}

#[test]
fn an_identity_that_is_not_yet_valid_is_a_warning_not_an_exit() {
    let node = Node::new("future", &["zaaf://node/edge-1"], 0o600, (1, 2));
    let mut managed = start(&node, None);
    assert!(managed.child.try_wait().unwrap().is_none());
    let log = std::fs::read_to_string(&managed.stderr).unwrap();
    assert!(log.contains("\"event\":\"identity_expired\""), "{log}");
}

#[test]
fn admin_socket_and_metrics_bind_failures_exit_3_at_the_bootstrap_pointers() {
    let node = Node::new("bind", &["zaaf://node/edge-1"], 0o600, (0, 1));
    let missing_dir = node.dir.join("no-such-dir").join("admin.sock");
    node.edit(|doc| doc["admin"]["socket_path"] = json!(missing_dir));
    let (code, body) = serve_briefly(&node);
    assert_eq!(
        (
            code,
            body["errors"][0]["code"].as_str(),
            body["errors"][0]["pointer"].as_str()
        ),
        (
            Some(3),
            Some("ADMIN_UNAVAILABLE"),
            Some("/admin/socket_path")
        )
    );

    let busy = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let address = busy.local_addr().unwrap().to_string();
    node.edit(|doc| {
        doc["admin"]["socket_path"] = json!(node.socket());
        doc["telemetry"]["metrics_address"] = json!(address);
    });
    let (code, body) = serve_briefly(&node);
    assert_eq!(
        (
            code,
            body["errors"][0]["code"].as_str(),
            body["errors"][0]["pointer"].as_str()
        ),
        (
            Some(3),
            Some("METRICS_UNAVAILABLE"),
            Some("/telemetry/metrics_address")
        )
    );
    assert!(!node.socket().exists(), "the admin socket was left behind");
}

/// `GET path` over plain HTTP; `(status, body)`.
fn http_get(address: &str, path: &str) -> Option<(u16, Value)> {
    use std::io::{Read, Write};
    let mut stream = std::net::TcpStream::connect(address).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(5))).ok()?;
    write!(stream, "GET {path} HTTP/1.1\r\nHost: lb\r\n\r\n").ok()?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).ok()?;
    let text = String::from_utf8_lossy(&raw).into_owned();
    let status = text.split(' ').nth(1)?.parse().ok()?;
    Some((
        status,
        serde_json::from_str(text.split_once("\r\n\r\n")?.1).unwrap_or(Value::Null),
    ))
}

#[test]
fn an_open_cache_directory_exits_1_in_check_and_serve() {
    let node = Node::new("cachedir", &["zaaf://node/edge-1"], 0o600, (0, 1));
    // Missing with an existing parent: check passes and creates nothing.
    let (code, _) = check_json(&node);
    assert_eq!(code, Some(0));
    assert!(
        !node.dir.join("cache").exists(),
        "check created the cache directory"
    );
    std::fs::create_dir(node.dir.join("cache")).unwrap();
    std::fs::set_permissions(
        node.dir.join("cache"),
        std::fs::Permissions::from_mode(0o755),
    )
    .unwrap();
    for (code, body) in [check_json(&node), serve_briefly(&node)] {
        assert_eq!(
            (
                code,
                body["errors"][0]["code"].as_str(),
                body["errors"][0]["pointer"].as_str()
            ),
            (
                Some(1),
                Some("CACHE_DIRECTORY_INVALID"),
                Some("/cache/directory")
            )
        );
    }
    assert!(
        !node.socket().exists(),
        "serve bound the admin socket first"
    );
}

#[test]
fn the_readiness_endpoint_serves_readiness_and_a_busy_address_exits_3() {
    let node = Node::new("health", &["zaaf://node/edge-1"], 0o600, (0, 1));
    let busy = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let taken = busy.local_addr().unwrap().to_string();
    node.edit(|doc| doc["health"] = json!({ "address": taken }));
    let (code, body) = serve_briefly(&node);
    assert_eq!(
        (
            code,
            body["errors"][0]["code"].as_str(),
            body["errors"][0]["pointer"].as_str()
        ),
        (
            Some(3),
            Some("HEALTH_ENDPOINT_UNAVAILABLE"),
            Some("/health/address")
        )
    );
    drop(busy);

    let free = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .to_string();
    node.edit(|doc| doc["health"] = json!({ "address": free }));
    let managed = start(&node, None);
    assert_eq!(
        http_get(&free, "/health/ready").unwrap(),
        (503, json!({ "ready": false, "reasons": ["no_snapshot"] }))
    );
    assert_eq!(http_get(&free, "/health/live").unwrap().0, 200);
    assert_eq!(http_get(&free, "/v1/status").unwrap().0, 404);
    let (_, status) = request(&node.socket(), "GET", "/v1/status").unwrap();
    assert_eq!(status["managed"]["health_address"], json!(free));
    let log = std::fs::read_to_string(&managed.stderr).unwrap();
    assert!(log.contains("\"event\":\"health_listening\""), "{log}");
    assert_eq!(
        std::fs::metadata(node.dir.join("cache"))
            .unwrap()
            .permissions()
            .mode()
            & 0o777,
        0o700,
        "serve creates the cache directory 0700"
    );
}

#[test]
fn sighup_reconnects_instead_of_reloading() {
    let node = Node::new("hup", &["zaaf://node/edge-1"], 0o600, (0, 1));
    let mut managed = start(&node, None);
    assert!(
        Command::new("kill")
            .args(["-HUP", &managed.child.id().to_string()])
            .status()
            .unwrap()
            .success()
    );
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let log = std::fs::read_to_string(&managed.stderr).unwrap();
        if log.contains("\"event\":\"managed_reconnect\"") {
            assert!(!log.contains("\"event\":\"reload"), "{log}");
            break;
        }
        assert!(Instant::now() < deadline, "no managed_reconnect: {log}");
        std::thread::sleep(Duration::from_millis(50));
    }
    assert!(
        managed.child.try_wait().unwrap().is_none(),
        "SIGHUP ended the process"
    );
    let (_, status) = request(&node.socket(), "GET", "/v1/status").unwrap();
    assert_eq!(status["managed"]["state"], "waiting_for_snapshot");
}
