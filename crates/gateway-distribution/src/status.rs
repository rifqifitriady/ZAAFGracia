//! What the node reports about managed mode: the `managed` object of
//! `/v1/status` (spec §3.6) and the `managed_*` metrics. Written by the
//! client thread, read by the admin and metrics threads.

use std::sync::Mutex;
use std::sync::atomic::{AtomicU64, Ordering};

use serde_json::{Value, json};

use crate::envelope::{ApplyFailure, RevisionKey};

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
}

pub struct ManagedStatus {
    node_id: String,
    endpoint: String,
    inner: Mutex<Inner>,
    pub apply_ack: AtomicU64,
    pub apply_nack: AtomicU64,
    pub reconnects: AtomicU64,
}

impl ManagedStatus {
    pub fn new(node_id: &str, endpoint: &str) -> Self {
        Self {
            node_id: node_id.to_string(),
            endpoint: endpoint.to_string(),
            inner: Mutex::new(Inner::default()),
            apply_ack: AtomicU64::new(0),
            apply_nack: AtomicU64::new(0),
            reconnects: AtomicU64::new(0),
        }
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

    pub fn set_active(&self, deployment_set_id: &str, revision: &RevisionKey) {
        let mut inner = self.lock();
        inner.deployment_set_id = Some(deployment_set_id.to_string());
        inner.active = Some(revision.clone());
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
        json!({
            "node_id": self.node_id,
            "deployment_set_id": inner.deployment_set_id,
            "state": if inner.active.is_some() { "active" } else { "waiting_for_snapshot" },
            "control_plane": {
                "endpoint": self.endpoint,
                "connected": inner.connected,
                "connected_at_ms": inner.connected_at_ms,
                "last_error": inner.last_error,
                "next_attempt_at_ms": inner.next_attempt_at_ms,
            },
            "active": active,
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
}
