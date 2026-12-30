//! What the node reports about managed mode: the `managed` object of
//! `/v1/status` (C2 spec §3.6, C3 spec §10.9) and the `managed_*` metrics.
//! Written by the client and apply threads, read by the admin and metrics
//! threads.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

use serde_json::{Value, json};

use crate::cache::{CacheLoad, LoadResult};
use crate::envelope::{ApplyFailure, RevisionKey};
use crate::source::SourceKind;
use crate::staleness::Staleness;

/// Where the serving revision came from at startup.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Source {
    ControlPlane,
    Cache,
}

impl Source {
    fn as_str(self) -> &'static str {
        match self {
            Source::ControlPlane => "control_plane",
            Source::Cache => "cache",
        }
    }
}

/// The bootstrap settings `/v1/status` shows (C3 spec §10.9).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Settings {
    pub cache_enabled: bool,
    pub cache_directory: String,
    pub wait_seconds: u64,
    pub health_address: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct LastLoad {
    at_ms: i64,
    result: &'static str,
    reason: Option<&'static str>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct LastApply {
    at_ms: u64,
    snapshot_id: String,
    status: &'static str,
    errors: Vec<ApplyFailure>,
}

#[derive(Debug, Default)]
struct Inner {
    deployment_set_id: Option<String>,
    connected: bool,
    connected_at_ms: Option<u64>,
    last_error: Option<String>,
    next_attempt_at_ms: Option<u64>,
    active: Option<RevisionKey>,
    last_apply: Option<LastApply>,
    serial: String,
    not_after_ms: i64,
    loaded_at_ms: u64,
    settings: Option<Settings>,
    /// The active revision was applied from the cache and the control plane
    /// has not confirmed it yet.
    from_cache: bool,
    source: Option<Source>,
    /// Which source this node takes its configuration from.
    source_kind: SourceKind,
    /// `(generation, stored_at_ms)` of `snapshot.v1` as last written or loaded.
    stored: Option<(u64, i64)>,
    last_write_at_ms: Option<i64>,
    last_write_error: Option<String>,
    last_load: Option<LastLoad>,
    /// `(id, version)` of every secret the active revision was applied with.
    secret_pins: Vec<(String, String)>,
}

pub struct ManagedStatus {
    node_id: String,
    endpoint: String,
    inner: Mutex<Inner>,
    staleness: OnceLock<Arc<Staleness>>,
    pub apply_ack: AtomicU64,
    pub apply_nack: AtomicU64,
    pub reconnects: AtomicU64,
    pub cache_writes_ok: AtomicU64,
    pub cache_writes_error: AtomicU64,
}

impl ManagedStatus {
    pub fn new(node_id: &str, endpoint: &str) -> Self {
        Self {
            node_id: node_id.to_string(),
            endpoint: endpoint.to_string(),
            inner: Mutex::new(Inner::default()),
            staleness: OnceLock::new(),
            apply_ack: AtomicU64::new(0),
            apply_nack: AtomicU64::new(0),
            reconnects: AtomicU64::new(0),
            cache_writes_ok: AtomicU64::new(0),
            cache_writes_error: AtomicU64::new(0),
        }
    }

    /// The source kind the bootstrap names, once at startup.
    pub fn set_source_kind(&self, kind: SourceKind) {
        self.lock().source_kind = kind;
    }

    /// The bootstrap settings and the staleness tracker, once at startup.
    pub fn configure(&self, settings: Settings, staleness: Arc<Staleness>) {
        self.lock().settings = Some(settings);
        let _ = self.staleness.set(staleness);
    }

    pub fn staleness(&self) -> Option<&Arc<Staleness>> {
        self.staleness.get()
    }

    /// `snapshot.v1` was written.
    pub fn cache_written(&self, generation: u64, stored_at_ms: i64) {
        self.cache_writes_ok.fetch_add(1, Ordering::Relaxed);
        let mut inner = self.lock();
        inner.stored = Some((generation, stored_at_ms));
        inner.last_write_at_ms = Some(stored_at_ms);
        inner.last_write_error = None;
    }

    /// Writing `snapshot.v1` failed with this `io` kind.
    pub fn cache_write_failed(&self, at_ms: i64, kind: &str) {
        self.cache_writes_error.fetch_add(1, Ordering::Relaxed);
        let mut inner = self.lock();
        inner.last_write_at_ms = Some(at_ms);
        inner.last_write_error = Some(kind.to_string());
    }

    /// What startup found in the cache.
    pub fn cache_loaded(&self, load: &CacheLoad) {
        let mut inner = self.lock();
        inner.last_load = Some(LastLoad {
            at_ms: load.at_ms,
            result: load.result.as_str(),
            reason: load.reason,
        });
        inner.stored = load
            .revision
            .as_ref()
            .zip(load.stored_at_ms)
            .map(|(r, at)| (r.generation, at));
    }

    /// Applying the servable cache failed: `last_load.reason` names it.
    pub fn cache_apply_failed(&self, at_ms: i64) {
        let mut inner = self.lock();
        if let Some(load) = inner.last_load.as_mut() {
            load.at_ms = at_ms;
            load.reason = Some("apply_failed");
        }
    }

    /// The servable cache turned stale before it was applied (at the end of
    /// the startup wait or on a SIGHUP retry): it is now only intact, shown
    /// as if check 8 had failed at load (C3 spec §10.2, §10.4 step 4).
    pub fn cache_turned_stale(&self, at_ms: i64) {
        let mut inner = self.lock();
        if let Some(load) = inner.last_load.as_mut() {
            load.at_ms = at_ms;
            load.result = LoadResult::Intact.as_str();
            load.reason = Some("stale");
        }
    }

    /// The serving revision's source: `contact.v1` is written for it.
    pub fn active_source(&self) -> Option<String> {
        self.lock().active.as_ref().map(|a| a.source_id.clone())
    }

    /// The node certificate's expiry, for
    /// `gatewayd_managed_identity_not_after_seconds`.
    pub fn identity_not_after_ms(&self) -> i64 {
        self.lock().not_after_ms
    }

    /// 1 while the active revision came from the cache and is unconfirmed.
    pub fn serving_from_cache(&self) -> bool {
        self.lock().from_cache
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn node_id(&self) -> &str {
        &self.node_id
    }

    pub fn set_identity(&self, serial: &str, not_after_ms: i64, loaded_at_ms: u64) {
        let mut inner = self.lock();
        inner.serial = serial.to_string();
        inner.not_after_ms = not_after_ms;
        inner.loaded_at_ms = loaded_at_ms;
    }

    pub fn connected_at(&self, at_ms: u64) {
        let mut inner = self.lock();
        inner.connected = true;
        inner.connected_at_ms = Some(at_ms);
        inner.last_error = None;
        inner.next_attempt_at_ms = None;
    }

    /// The stream ended (or never opened) with `error`; the next attempt is at `next_ms`.
    pub fn disconnected(&self, error: &str, next_ms: u64) {
        let mut inner = self.lock();
        inner.connected = false;
        inner.last_error = Some(error.to_string());
        inner.next_attempt_at_ms = Some(next_ms);
    }

    /// The client stopped for good with `error`: disconnected, and no
    /// next attempt.
    pub fn failed(&self, error: &str) {
        let mut inner = self.lock();
        inner.connected = false;
        inner.last_error = Some(error.to_string());
        inner.next_attempt_at_ms = None;
    }

    pub fn is_connected(&self) -> bool {
        self.lock().connected
    }

    pub fn record_apply(&self, at_ms: u64, snapshot_id: &str, ack: bool, errors: &[ApplyFailure]) {
        let counter = if ack {
            &self.apply_ack
        } else {
            &self.apply_nack
        };
        counter.fetch_add(1, Ordering::Relaxed);
        self.lock().last_apply = Some(LastApply {
            at_ms,
            snapshot_id: snapshot_id.to_string(),
            status: if ack { "ack" } else { "nack" },
            errors: errors.to_vec(),
        });
    }

    /// A revision from the control plane is active (applied, or a
    /// duplicate ACK confirming the cached one): `state` is `active`.
    pub fn set_active(&self, deployment_set_id: &str, revision: &RevisionKey) {
        self.activate(
            deployment_set_id,
            revision,
            Source::ControlPlane,
            Vec::new(),
        );
    }

    /// `set_active` and the secret pins of its bundle in one step, so a
    /// reader never sees the new revision with the old (or no) secrets.
    pub fn set_active_with_secrets(
        &self,
        deployment_set_id: &str,
        revision: &RevisionKey,
        pins: Vec<(String, String)>,
    ) {
        self.activate(deployment_set_id, revision, Source::ControlPlane, pins);
    }

    /// The control plane ACKed the serving revision as a duplicate:
    /// `active_from_cache` becomes `active`.
    pub fn confirm_active(&self) {
        self.lock().from_cache = false;
    }

    /// The cached revision is active, unconfirmed: `active_from_cache`.
    pub fn set_active_from_cache(&self, deployment_set_id: &str, revision: &RevisionKey) {
        self.activate(deployment_set_id, revision, Source::Cache, Vec::new());
    }

    fn activate(
        &self,
        deployment_set_id: &str,
        revision: &RevisionKey,
        source: Source,
        pins: Vec<(String, String)>,
    ) {
        let mut inner = self.lock();
        inner.deployment_set_id = Some(deployment_set_id.to_string());
        inner.active = Some(revision.clone());
        inner.from_cache = source == Source::Cache;
        inner.source.get_or_insert(source);
        inner.secret_pins = pins;
    }

    /// The ids and versions of the bundle the active revision was applied with
    /// (never values or digests).
    pub fn set_secret_pins(&self, pins: Vec<(String, String)>) {
        self.lock().secret_pins = pins;
    }

    /// `(epoch, generation)` of the active revision, `(0, 0)` before one.
    pub fn active_numbers(&self) -> (u64, u64) {
        self.lock()
            .active
            .as_ref()
            .map_or((0, 0), |a| (a.epoch, a.generation))
    }

    pub fn to_json(&self) -> Value {
        let inner = self.lock();
        let active = inner.active.as_ref().map(|a| {
            json!({
                "source_id": a.source_id,
                "epoch": a.epoch,
                "generation": a.generation,
                "snapshot_id": a.snapshot_id,
                "payload_sha256": a.sha_hex(),
            })
        });
        let last_apply = inner.last_apply.as_ref().map(|l| {
            json!({
                "at_ms": l.at_ms,
                "snapshot_id": l.snapshot_id,
                "status": l.status,
                "errors": l.errors.iter().map(|e| json!({ "code": e.code, "pointer": e.pointer, "message": e.message })).collect::<Vec<_>>(),
            })
        });
        let state = match (&inner.active, inner.from_cache) {
            (None, _) => "waiting_for_snapshot",
            (Some(_), true) => "active_from_cache",
            (Some(_), false) => "active",
        };
        let settings = inner.settings.clone();
        let cache = settings.as_ref().map(|s| {
            json!({
                "enabled": s.cache_enabled,
                "directory": s.cache_directory,
                "stored": inner.stored.map(|(generation, stored_at_ms)| json!({ "generation": generation, "stored_at_ms": stored_at_ms })),
                "last_write_at_ms": inner.last_write_at_ms,
                "last_write_error": inner.last_write_error,
                "last_load": inner.last_load.as_ref().map(|l| json!({ "at_ms": l.at_ms, "result": l.result, "reason": l.reason })),
            })
        });
        let staleness = self.staleness.get().map(|s| s.to_json());
        json!({
            "node_id": self.node_id,
            "source": inner.source_kind.as_str(),
            "deployment_set_id": inner.deployment_set_id,
            "state": state,
            "staleness": staleness,
            "cache": cache,
            "startup": {
                "wait_seconds": settings.as_ref().map_or(0, |s| s.wait_seconds),
                "source": inner.source.map(Source::as_str),
            },
            "health_address": settings.as_ref().and_then(|s| s.health_address.clone()),
            "control_plane": {
                "endpoint": self.endpoint,
                "connected": inner.connected,
                "connected_at_ms": inner.connected_at_ms,
                "last_error": inner.last_error,
                "next_attempt_at_ms": inner.next_attempt_at_ms,
            },
            "active": active,
            "secrets": inner.secret_pins.iter().map(|(id, version)| json!({ "id": id, "version": version })).collect::<Vec<_>>(),
            "last_apply": last_apply,
            "identity": {
                "serial": inner.serial,
                "not_after_ms": inner.not_after_ms,
                "loaded_at_ms": inner.loaded_at_ms,
            },
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn key_of(epoch: u64, generation: u64) -> RevisionKey {
        RevisionKey {
            source_id: "control-plane:s".into(),
            epoch,
            generation,
            snapshot_id: format!("s/{epoch}/{generation}"),
            payload_sha256: [0xab; 32],
            secrets_sha256: None,
        }
    }

    #[test]
    fn the_status_names_the_source_the_node_takes_its_configuration_from() {
        let status = ManagedStatus::new("edge-1", "https://cp:8471");
        assert_eq!(status.to_json()["source"], "control-plane");
        status.set_source_kind(SourceKind::Kubernetes);
        assert_eq!(status.to_json()["source"], "kubernetes");
    }

    #[test]
    fn the_status_lists_secret_ids_and_versions_and_nothing_else() {
        let status = ManagedStatus::new("n", "e");
        let key = key_of(1, 1);
        status.set_active("s", &key);
        status.set_secret_pins(vec![("edge-cert".into(), "3".into())]);
        let body = status.to_json();
        assert_eq!(
            body["secrets"],
            json!([{ "id": "edge-cert", "version": "3" }])
        );
        status.set_active("s", &key);
        assert_eq!(
            status.to_json()["secrets"],
            json!([]),
            "a new activation clears the pins until they are set"
        );
    }

    #[test]
    fn a_revision_and_its_secret_pins_become_active_together() {
        let status = ManagedStatus::new("n", "e");
        status.set_active_with_secrets("s", &key_of(1, 2), vec![("edge-cert".into(), "4".into())]);
        let body = status.to_json();
        assert_eq!(body["active"]["generation"], 2);
        assert_eq!(
            body["secrets"],
            json!([{ "id": "edge-cert", "version": "4" }])
        );
    }

    #[test]
    fn the_status_starts_waiting_and_follows_the_client() {
        let status = ManagedStatus::new("edge-1", "https://cp:8471");
        status.set_identity("1f", 2000, 1000);
        let before = status.to_json();
        assert_eq!(before["state"], "waiting_for_snapshot");
        assert_eq!(before["active"], Value::Null);
        assert_eq!(before["control_plane"]["connected"], false);
        assert_eq!(
            before["identity"],
            json!({ "serial": "1f", "not_after_ms": 2000, "loaded_at_ms": 1000 })
        );

        status.connected_at(5);
        let key = RevisionKey {
            source_id: "control-plane:s".into(),
            epoch: 2,
            generation: 7,
            snapshot_id: "s/2/7".into(),
            payload_sha256: [0xab; 32],
            secrets_sha256: None,
        };
        status.set_active("s", &key);
        status.record_apply(6, "s/2/7", true, &[]);
        let after = status.to_json();
        assert_eq!(after["state"], "active");
        assert_eq!(after["deployment_set_id"], "s");
        assert_eq!(after["active"]["payload_sha256"], "ab".repeat(32));
        assert_eq!(after["last_apply"]["status"], "ack");
        assert_eq!(status.active_numbers(), (2, 7));
        assert_eq!(status.apply_ack.load(Ordering::Relaxed), 1);

        status.disconnected("UNAVAILABLE heartbeat_timeout", 99);
        let lost = status.to_json();
        assert_eq!(lost["control_plane"]["connected"], false);
        assert_eq!(
            lost["control_plane"]["last_error"],
            "UNAVAILABLE heartbeat_timeout"
        );
        assert_eq!(lost["control_plane"]["next_attempt_at_ms"], 99);
    }

    #[test]
    fn the_c3_fields_follow_the_cache_and_the_source() {
        use crate::cache::{CacheLoad, LoadResult};
        use crate::clock::{Clock, TestClock};

        let clock = TestClock::new(1_000_000);
        let status = ManagedStatus::new("edge-1", "https://cp:8471");
        let staleness = Arc::new(Staleness::new(
            Arc::clone(&clock) as Arc<dyn Clock>,
            Box::new(|_| {}),
        ));
        status.configure(
            Settings {
                cache_enabled: true,
                cache_directory: "/var/lib/gateway/managed".into(),
                wait_seconds: 15,
                health_address: Some("127.0.0.1:9091".into()),
            },
            Arc::clone(&staleness),
        );
        let key = RevisionKey {
            source_id: "control-plane:s".into(),
            epoch: 2,
            generation: 7,
            snapshot_id: "s/2/7".into(),
            payload_sha256: [0xab; 32],
            secrets_sha256: None,
        };
        status.cache_loaded(&CacheLoad {
            at_ms: 1_000_000,
            result: LoadResult::Servable,
            reason: None,
            revision: Some(key.clone()),
            stored_at_ms: Some(900_000),
            snapshot: None,
            last_contact_ms: Some(950_000),
        });
        staleness.restore(950_000);
        staleness.set_limit(1800);
        status.set_active_from_cache("s", &key);
        let cached = status.to_json();
        assert_eq!(cached["state"], "active_from_cache");
        assert_eq!(
            cached["startup"],
            json!({ "wait_seconds": 15, "source": "cache" })
        );
        assert_eq!(cached["health_address"], "127.0.0.1:9091");
        assert_eq!(
            cached["cache"],
            json!({
                "enabled": true,
                "directory": "/var/lib/gateway/managed",
                "stored": { "generation": 7, "stored_at_ms": 900_000 },
                "last_write_at_ms": null,
                "last_write_error": null,
                "last_load": { "at_ms": 1_000_000, "result": "servable", "reason": null },
            })
        );
        assert_eq!(
            cached["staleness"],
            json!({
                "max_stale_seconds": 1800,
                "last_contact_at_ms": 950_000,
                "stale_at_ms": 950_000 + 1_800_000,
                "stale": false,
            })
        );
        assert!(status.serving_from_cache());

        // The control plane's duplicate ACK confirms it; the source stays.
        status.set_active("s", &key);
        status.cache_write_failed(1_100_000, "permission denied");
        let confirmed = status.to_json();
        assert_eq!(confirmed["state"], "active");
        assert_eq!(confirmed["startup"]["source"], "cache");
        assert_eq!(confirmed["cache"]["last_write_error"], "permission denied");
        assert!(!status.serving_from_cache());
        status.cache_written(8, 1_200_000);
        let written = status.to_json();
        assert_eq!(written["cache"]["stored"]["generation"], 8);
        assert_eq!(written["cache"]["last_write_error"], Value::Null);
        assert_eq!(status.cache_writes_ok.load(Ordering::Relaxed), 1);
        assert_eq!(status.cache_writes_error.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn without_c3_settings_the_new_fields_are_null() {
        let status = ManagedStatus::new("edge-1", "https://cp:8471");
        let json = status.to_json();
        assert_eq!(json["staleness"], Value::Null);
        assert_eq!(json["cache"], Value::Null);
        assert_eq!(
            json["startup"],
            json!({ "wait_seconds": 0, "source": null })
        );
        assert_eq!(json["health_address"], Value::Null);
    }
}
