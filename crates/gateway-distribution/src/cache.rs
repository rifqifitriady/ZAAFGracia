//! The disk cache (C3 spec §10.2): the last ACKed snapshot (`snapshot.v1`),
//! the last control-plane contact (`contact.v1`) and the
//! non-secret credential fence (`credentials.v1`), so a node restarts
//! while the control plane is down and keeps its fencing state. Each file
//! is one header line `zaaf-managed-cache 1 sha256=<hex>` (the SHA-256 of
//! the rest, which detects truncation and corruption; not a signature)
//! and a JSON body with exactly the keys below. Written only by the node:
//! a temporary file created with `O_EXCL | O_NOFOLLOW`, mode 0600, fsync,
//! rename, fsync of the directory. The cache holds the published document
//! only: never a private key or a secret value.

use std::collections::BTreeMap;
use std::fs::{DirBuilder, File, OpenOptions};
use std::io::{ErrorKind, Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use gateway_config::Problem;
use gateway_policy::api_key;
use gateway_policy::credential_set::Denied;
use gateway_policy::registry::Fence;
use serde_json::{Map, Value, json};

use crate::client::{EventLevel, Events};
use crate::clock::Clock;
use crate::envelope::{self, PAYLOAD_FORMAT, RevisionKey, VerifiedSnapshot, hex};
use crate::proto;
use crate::source::SourceKind;
use crate::staleness::fresh_at;

pub const SNAPSHOT_FILE: &str = "snapshot.v1";
pub const CONTACT_FILE: &str = "contact.v1";
pub const SNAPSHOT_CAP: u64 = 6_291_456;
pub const CONTACT_CAP: u64 = 4096;

/// The credential fence: epochs, generations and revoked ids with their
/// expiry. No verifier, key or consumer is ever written. The byte cap is the
/// only bound, and it is sized for the most a node can hold.
///
/// A revocation is one item of a key set's `tombstones` array: the id of an
/// API key or of a client-certificate entry as 16 characters, or the hash of
/// a certificate or of its key as `cert:<64 hex>` or `spki:<64 hex>`. The
/// longest, `["cert:<64 hex>",<12 digits>],`, is 87 bytes (12 digits being the
/// most `MAX_EXPIRY_UNIX` allows); an id is 34. A registry holds at most
/// `MAX_KEY_SETS` (32) key sets, and a key set's fence at most 20,000
/// revocations of both forms together (10,000 in the live set and up to
/// 10,000 remembered). At the longest record, 32 x 20,000 x 87 bytes is
/// 55,680,000 bytes, plus under 200 bytes of header and fence per key set:
/// about 55.7 MB, under the 56 MiB (58,720,256 bytes) below.
pub const CREDENTIALS_FILE: &str = "credentials.v1";
pub const CREDENTIALS_CAP: u64 = 58_720_256;
pub const CACHE_DIRECTORY_INVALID: &str = "CACHE_DIRECTORY_INVALID";
const POINTER: &str = "/cache/directory";
const HEADER_PREFIX: &str = "zaaf-managed-cache 1 sha256=";
const SNAPSHOT_KEYS: [&str; 11] = [
    "kind",
    "node_id",
    "deployment_set_id",
    "revision",
    "payload_format",
    "required_capabilities",
    "max_stale_seconds",
    "minimum_runtime_version",
    "runtime_version",
    "stored_at_ms",
    "payload_base64",
];
const REVISION_KEYS: [&str; 5] = [
    "source_id",
    "epoch",
    "generation",
    "snapshot_id",
    "payload_sha256",
];
const CONTACT_KEYS: [&str; 4] = ["kind", "node_id", "source_id", "last_contact_at_ms"];

static TEMPORARY_SEQUENCE: AtomicU64 = AtomicU64::new(0);

const CREDENTIALS_KEYS: [&str; 3] = ["kind", "node_id", "key_sets"];

/// The effective user id the cache files must belong to.
pub fn euid() -> u32 {
    // SAFETY: geteuid has no preconditions and cannot fail.
    unsafe { libc::geteuid() }
}

fn refuse(message: impl Into<String>) -> Problem {
    Problem::new(CACHE_DIRECTORY_INVALID, POINTER, message)
}

/// The cache directory: a directory (not a symlink) owned by this user with
/// `mode & 0o077 == 0`. With `create`, a missing directory whose parent
/// exists is created with mode 0700; without (`gatewayd check`), such a
/// directory passes.
pub fn check_directory(dir: &Path, create: bool) -> Result<(), Problem> {
    match std::fs::symlink_metadata(dir) {
        Ok(_) => {}
        Err(error) if error.kind() == ErrorKind::NotFound => {
            let parent_exists = dir.parent().is_some_and(Path::is_dir);
            if !parent_exists {
                return Err(refuse("the cache directory and its parent do not exist"));
            }
            if !create {
                return Ok(());
            }
            DirBuilder::new().mode(0o700).create(dir).map_err(|error| {
                refuse(format!(
                    "cannot create the cache directory: {}",
                    error.kind()
                ))
            })?;
        }
        Err(error) => {
            return Err(refuse(format!(
                "cannot check the cache directory: {}",
                error.kind()
            )));
        }
    }
    let meta = std::fs::symlink_metadata(dir).map_err(|error| {
        refuse(format!(
            "cannot check the cache directory: {}",
            error.kind()
        ))
    })?;
    if !meta.is_dir() {
        return Err(refuse("the cache directory is not a directory"));
    }
    if meta.uid() != euid() {
        return Err(refuse(
            "the cache directory must be owned by the gatewayd user",
        ));
    }
    if meta.mode() & 0o077 != 0 {
        return Err(refuse(
            "the cache directory must have no group or other permission bits",
        ));
    }
    Ok(())
}

/// Header line plus body.
fn encode(body: &[u8]) -> Vec<u8> {
    let mut bytes = format!("{HEADER_PREFIX}{}\n", hex(&openssl::sha::sha256(body))).into_bytes();
    bytes.extend_from_slice(body);
    bytes
}

/// The body when the header line is exact and its digest matches.
fn decode(bytes: &[u8]) -> Option<&[u8]> {
    let newline = bytes.iter().position(|b| *b == b'\n')?;
    let header = std::str::from_utf8(&bytes[..newline]).ok()?;
    let digest = header.strip_prefix(HEADER_PREFIX)?;
    let lower_hex = digest.len() == 64
        && digest
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
    let body = &bytes[newline + 1..];
    (lower_hex && digest == hex(&openssl::sha::sha256(body))).then_some(body)
}

/// Exactly `keys`, no more.
fn exact<'a>(value: &'a Value, keys: &[&str]) -> Option<&'a Map<String, Value>> {
    let map = value.as_object()?;
    (map.len() == keys.len() && keys.iter().all(|k| map.contains_key(*k))).then_some(map)
}

fn parse_fence(entry: &Value) -> Option<Fence> {
    let entry = exact(entry, &["epoch", "generation", "tombstones"])?;
    let mut fence = Fence {
        epoch: entry.get("epoch")?.as_u64()?,
        generation: entry.get("generation")?.as_u64()?,
        tombstones: BTreeMap::new(),
        denied: BTreeMap::new(),
    };
    for pair in entry.get("tombstones")?.as_array()? {
        let [lookup, until] = pair.as_array()?.as_slice() else {
            return None;
        };
        let (lookup, until) = (lookup.as_str()?, until.as_i64()?);
        // A hash of a certificate or key has a prefix and a colon; an id is
        // 16 characters of base32 and has none.
        if lookup.contains(':') {
            fence.denied.insert(Denied::from_text(lookup)?, until);
        } else {
            fence
                .tombstones
                .insert(api_key::lookup_from_text(lookup)?, until);
        }
    }
    Some(fence)
}

fn sha_from_hex(text: &str) -> Option<[u8; 32]> {
    if text.len() != 64 {
        return None;
    }
    let mut out = [0u8; 32];
    for (i, chunk) in text.as_bytes().chunks(2).enumerate() {
        let pair = std::str::from_utf8(chunk).ok()?;
        out[i] = u8::from_str_radix(pair, 16).ok()?;
    }
    (hex(&out) == text).then_some(out)
}

/// `snapshot.v1` as read back: the revision (the fencing state) and the
/// envelope fields.
struct Stored {
    deployment_set_id: String,
    revision: RevisionKey,
    required_capabilities: Vec<String>,
    max_stale_seconds: u64,
    minimum_runtime_version: String,
    stored_at_ms: i64,
    payload: Vec<u8>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LoadResult {
    /// Checks 1–8 passed: startup may serve it.
    Servable,
    /// Checks 1–6 passed: its revision fences, it does not serve.
    Intact,
    /// A check 1–6 failed; the file was renamed `<name>.rejected`.
    Rejected,
    Absent,
}

impl LoadResult {
    pub fn as_str(self) -> &'static str {
        match self {
            LoadResult::Servable => "servable",
            LoadResult::Intact => "intact",
            LoadResult::Rejected => "rejected",
            LoadResult::Absent => "absent",
        }
    }
}

/// What `Cache::load` found.
#[derive(Debug, Clone)]
pub struct CacheLoad {
    pub at_ms: i64,
    pub result: LoadResult,
    /// The failed check: `permissions`, `too_large`, `checksum`, `format`,
    /// `node_mismatch`, `source`, `envelope` or `stale`.
    pub reason: Option<&'static str>,
    /// Intact or servable: the persisted fencing state.
    pub revision: Option<RevisionKey>,
    pub stored_at_ms: Option<i64>,
    /// Servable: the snapshot startup applies when the wait ends.
    pub snapshot: Option<VerifiedSnapshot>,
    /// `contact.v1`, else `stored_at_ms`; never in the future.
    pub last_contact_ms: Option<i64>,
}

pub struct Cache {
    dir: PathBuf,
    node_id: String,
    runtime_version: String,
    capabilities: Vec<String>,
    /// The source this node takes its configuration from; a cache written
    /// under another source is not loaded.
    source: SourceKind,
    clock: Arc<dyn Clock>,
    events: Events,
}

impl Cache {
    /// Checks (and creates) the directory and removes `*.tmp-*` files a
    /// crash left behind.
    pub fn open(
        dir: &Path,
        node_id: &str,
        runtime_version: &str,
        capabilities: Vec<String>,
        clock: Arc<dyn Clock>,
        events: Events,
    ) -> Result<Self, Problem> {
        check_directory(dir, true)?;
        if let Ok(entries) = std::fs::read_dir(dir) {
            for entry in entries.flatten() {
                let name = entry.file_name();
                let name = name.to_string_lossy();
                let ours = name.starts_with(SNAPSHOT_FILE)
                    || name.starts_with(CONTACT_FILE)
                    || name.starts_with(CREDENTIALS_FILE);
                if ours && name.contains(".tmp-") {
                    let _ = std::fs::remove_file(entry.path());
                }
            }
        }
        Ok(Self {
            dir: dir.to_path_buf(),
            node_id: node_id.to_string(),
            runtime_version: runtime_version.to_string(),
            capabilities,
            source: SourceKind::default(),
            clock,
            events,
        })
    }

    /// The source the node is configured for (default: the control plane).
    pub fn with_source(mut self, source: SourceKind) -> Self {
        self.source = source;
        self
    }

    pub fn directory(&self) -> &Path {
        &self.dir
    }

    /// Temporary file, fsync, rename over `name`, fsync of the directory. A
    /// file the loader would refuse as `too_large` (and rename aside, taking
    /// the fencing floor with it) is never written.
    fn write_atomic(&self, name: &str, body: &[u8], cap: u64) -> std::io::Result<()> {
        let bytes = encode(body);
        if bytes.len() as u64 > cap {
            return Err(std::io::Error::from(ErrorKind::FileTooLarge));
        }
        // One name per write: an overlapping writer can neither collide with
        // this temporary file nor delete it on its own error path.
        let sequence = TEMPORARY_SEQUENCE.fetch_add(1, Ordering::Relaxed);
        let temporary = self
            .dir
            .join(format!("{name}.tmp-{}-{sequence}", std::process::id()));
        let written = (|| {
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .custom_flags(libc::O_NOFOLLOW)
                .open(&temporary)?;
            file.write_all(&bytes)?;
            file.sync_all()?;
            std::fs::rename(&temporary, self.dir.join(name))?;
            File::open(&self.dir)?.sync_all()
        })();
        if written.is_err() {
            let _ = std::fs::remove_file(&temporary);
        }
        written
    }

    /// Writes `snapshot.v1`; returns its `stored_at_ms`.
    pub fn store(&self, snapshot: &VerifiedSnapshot) -> std::io::Result<i64> {
        let stored_at_ms = self.clock.wall_ms();
        let r = &snapshot.revision;
        let body = json!({
            "kind": "snapshot",
            "node_id": self.node_id,
            "deployment_set_id": snapshot.deployment_set_id,
            "revision": {
                "source_id": r.source_id,
                "epoch": r.epoch.to_string(),
                "generation": r.generation,
                "snapshot_id": r.snapshot_id,
                "payload_sha256": r.sha_hex(),
            },
            "payload_format": PAYLOAD_FORMAT,
            "required_capabilities": snapshot.required_capabilities,
            "max_stale_seconds": snapshot.max_stale_seconds,
            "minimum_runtime_version": snapshot.minimum_runtime_version,
            "runtime_version": self.runtime_version,
            "stored_at_ms": stored_at_ms,
            "payload_base64": openssl::base64::encode_block(&snapshot.payload),
        });
        self.write_atomic(SNAPSHOT_FILE, body.to_string().as_bytes(), SNAPSHOT_CAP)?;
        Ok(stored_at_ms)
    }

    /// Writes `contact.v1`.
    pub fn store_contact(&self, source_id: &str, wall_ms: i64) -> std::io::Result<()> {
        let body = json!({
            "kind": "contact",
            "node_id": self.node_id,
            "source_id": source_id,
            "last_contact_at_ms": wall_ms,
        });
        self.write_atomic(CONTACT_FILE, body.to_string().as_bytes(), CONTACT_CAP)
    }

    /// Writes `credentials.v1` before a set or delta is acknowledged. Call it
    /// only from the registry's persist callback, with `fences_with`: there
    /// the persist gate and the apply lock are held, so no other write of
    /// this file overlaps and none can land with an older fence. A file over
    /// `CREDENTIALS_CAP` is an error and nothing is written.
    pub fn store_credentials(&self, fences: &BTreeMap<String, Fence>) -> std::io::Result<()> {
        let key_sets: Map<String, Value> = fences
            .iter()
            .map(|(id, fence)| {
                let tombstones: Vec<Value> = fence
                    .tombstones
                    .iter()
                    .map(|(lookup, until)| json!([api_key::lookup_text(lookup), until]))
                    .chain(
                        fence
                            .denied
                            .iter()
                            .map(|(hash, until)| json!([hash.text(), until])),
                    )
                    .collect();
                (
                    id.clone(),
                    json!({
                        "epoch": fence.epoch,
                        "generation": fence.generation,
                        "tombstones": tombstones,
                    }),
                )
            })
            .collect();
        let body = json!({
            "kind": "credentials",
            "node_id": self.node_id,
            "key_sets": key_sets,
        });
        self.write_atomic(
            CREDENTIALS_FILE,
            body.to_string().as_bytes(),
            CREDENTIALS_CAP,
        )
    }

    /// Reads `credentials.v1`. A file that is missing gives nothing; one that
    /// fails a check (permissions, size, checksum, format, another node) is
    /// set aside like the snapshot and gives nothing, so a bad file never
    /// stops a node from starting. Losing it loses the memory of revocations
    /// the control plane no longer lists, never a verifier.
    pub fn load_credentials(&self) -> BTreeMap<String, Fence> {
        let body = match self.read_checked(CREDENTIALS_FILE, CREDENTIALS_CAP) {
            Ok(Some(body)) => body,
            Ok(None) => return BTreeMap::new(),
            Err((reason, rename)) => {
                self.reject(CREDENTIALS_FILE, reason, rename);
                return BTreeMap::new();
            }
        };
        match self.parse_credentials(&body) {
            Ok(fences) => fences,
            Err(reason) => {
                self.reject(CREDENTIALS_FILE, reason, true);
                BTreeMap::new()
            }
        }
    }

    fn parse_credentials(&self, body: &[u8]) -> Result<BTreeMap<String, Fence>, &'static str> {
        let value: Value = serde_json::from_slice(body).map_err(|_| "format")?;
        let map = exact(&value, &CREDENTIALS_KEYS).ok_or("format")?;
        if map.get("kind").and_then(Value::as_str) != Some("credentials") {
            return Err("format");
        }
        if map.get("node_id").and_then(Value::as_str) != Some(self.node_id.as_str()) {
            return Err(if map.get("node_id").is_some_and(Value::is_string) {
                "node_mismatch"
            } else {
                "format"
            });
        }
        let key_sets = map
            .get("key_sets")
            .and_then(Value::as_object)
            .ok_or("format")?;
        let mut out = BTreeMap::new();
        for (id, entry) in key_sets {
            out.insert(id.clone(), parse_fence(entry).ok_or("format")?);
        }
        Ok(out)
    }

    fn reject(&self, name: &str, reason: &'static str, rename: bool) {
        if rename {
            let from = self.dir.join(name);
            let _ = std::fs::rename(&from, self.dir.join(format!("{name}.rejected")));
        }
        (self.events)(
            EventLevel::Warn,
            "cache_rejected",
            json!({ "file": name, "reason": reason }),
        );
    }

    /// Checks 1–3: the body of `name`, `Ok(None)` when it does not exist. An
    /// error carries the reason and whether the file is renamed aside: only a
    /// file that is wrong (a symlink, not a regular file, another owner, a
    /// group or world bit, over the cap, a bad checksum) is. One that could
    /// not be read at all (`EMFILE`, `EIO`, `EACCES`, ...) says nothing about
    /// its content and stays where it is, so a failing disk or a descriptor
    /// shortage at startup never destroys the fencing floor.
    fn read_checked(&self, name: &str, cap: u64) -> Result<Option<Vec<u8>>, (&'static str, bool)> {
        let path = self.dir.join(name);
        let file = match OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&path)
        {
            Ok(file) => file,
            Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
            Err(error) => {
                // `O_NOFOLLOW` on a symlink is ELOOP: the file is wrong.
                return Err(("permissions", error.raw_os_error() == Some(libc::ELOOP)));
            }
        };
        let meta = file.metadata().map_err(|_| ("permissions", false))?;
        if !meta.is_file() || meta.uid() != euid() || meta.mode() & 0o077 != 0 {
            return Err(("permissions", true));
        }
        if meta.len() > cap {
            return Err(("too_large", true));
        }
        let mut bytes = Vec::new();
        file.take(cap + 1)
            .read_to_end(&mut bytes)
            .map_err(|_| ("permissions", false))?;
        if bytes.len() as u64 > cap {
            return Err(("too_large", true));
        }
        decode(&bytes)
            .map(<[u8]>::to_vec)
            .map(Some)
            .ok_or(("checksum", true))
    }

    /// Checks 4–6 of `snapshot.v1`.
    fn parse_snapshot(&self, body: &[u8]) -> Result<Stored, &'static str> {
        let value: Value = serde_json::from_slice(body).map_err(|_| "format")?;
        let map = exact(&value, &SNAPSHOT_KEYS).ok_or("format")?;
        let text = |key: &str| map.get(key).and_then(Value::as_str).ok_or("format");
        let number = |key: &str| map.get(key).and_then(Value::as_u64).ok_or("format");
        if text("kind")? != "snapshot" || text("payload_format")? != PAYLOAD_FORMAT {
            return Err("format");
        }
        let revision =
            exact(map.get("revision").ok_or("format")?, &REVISION_KEYS).ok_or("format")?;
        let rtext = |key: &str| revision.get(key).and_then(Value::as_str).ok_or("format");
        let required_capabilities = map
            .get("required_capabilities")
            .and_then(Value::as_array)
            .ok_or("format")?
            .iter()
            .map(|c| c.as_str().map(str::to_string).ok_or("format"))
            .collect::<Result<Vec<_>, _>>()?;
        let stored = Stored {
            deployment_set_id: text("deployment_set_id")?.to_string(),
            revision: RevisionKey {
                source_id: rtext("source_id")?.to_string(),
                epoch: envelope::parse_epoch(rtext("epoch")?).ok_or("format")?,
                generation: revision
                    .get("generation")
                    .and_then(Value::as_u64)
                    .ok_or("format")?,
                snapshot_id: rtext("snapshot_id")?.to_string(),
                payload_sha256: sha_from_hex(rtext("payload_sha256")?).ok_or("format")?,
                // The cache holds no secret and no digest of one.
                secrets_sha256: None,
            },
            required_capabilities,
            max_stale_seconds: number("max_stale_seconds")?,
            minimum_runtime_version: text("minimum_runtime_version")?.to_string(),
            stored_at_ms: i64::try_from(number("stored_at_ms")?).map_err(|_| "format")?,
            payload: Vec::new(),
        };
        text("runtime_version")?;
        if text("node_id")? != self.node_id {
            return Err("node_mismatch");
        }
        let payload =
            openssl::base64::decode_block(text("payload_base64")?).map_err(|_| "checksum")?;
        if openssl::sha::sha256(&payload) != stored.revision.payload_sha256 {
            return Err("checksum");
        }
        Ok(Stored { payload, ..stored })
    }

    /// Check 7: the rebuilt envelope verifies as a control-plane snapshot
    /// would, and this node has every required capability.
    fn verify(&self, stored: &Stored) -> Option<VerifiedSnapshot> {
        let r = &stored.revision;
        let snapshot = proto::Snapshot {
            deployment_set_id: stored.deployment_set_id.clone(),
            revision: Some(r.to_proto()),
            payload_format: PAYLOAD_FORMAT.to_string(),
            runtime_config_json: stored.payload.clone(),
            required_capabilities: stored.required_capabilities.clone(),
            secrets: Vec::new(),
            secrets_sha256: Vec::new(),
            max_stale_seconds: stored.max_stale_seconds,
            minimum_runtime_version: stored.minimum_runtime_version.clone(),
        };
        let verified = envelope::verify_for(snapshot, &self.runtime_version, self.source).ok()?;
        envelope::missing_capabilities(&verified.required_capabilities, &self.capabilities)
            .is_empty()
            .then_some(verified)
    }

    /// `contact.v1`'s time when it is valid and from `source_id`.
    fn contact(&self, source_id: &str) -> Option<i64> {
        let body = match self.read_checked(CONTACT_FILE, CONTACT_CAP) {
            Ok(Some(body)) => body,
            Ok(None) => return None,
            Err((reason, rename)) => {
                self.reject(CONTACT_FILE, reason, rename);
                return None;
            }
        };
        let parsed = serde_json::from_slice::<Value>(&body).ok();
        let map = parsed.as_ref().and_then(|v| exact(v, &CONTACT_KEYS));
        let fields = map.and_then(|m| {
            let kind = m.get("kind")?.as_str()?;
            let node = m.get("node_id")?.as_str()?;
            let source = m.get("source_id")?.as_str()?;
            let at = i64::try_from(m.get("last_contact_at_ms")?.as_u64()?).ok()?;
            (kind == "contact").then_some((node, source, at))
        });
        match fields {
            None => {
                self.reject(CONTACT_FILE, "format", true);
                None
            }
            Some((node, _, _)) if node != self.node_id => {
                self.reject(CONTACT_FILE, "node_mismatch", true);
                None
            }
            Some((_, source, at)) => (source == source_id).then_some(at),
        }
    }

    /// Runs the eight load checks of spec §10.2 in order.
    pub fn load(&self) -> CacheLoad {
        let now = self.clock.wall_ms();
        let mut load = CacheLoad {
            at_ms: now,
            result: LoadResult::Absent,
            reason: None,
            revision: None,
            stored_at_ms: None,
            snapshot: None,
            last_contact_ms: None,
        };
        let stored = match self
            .read_checked(SNAPSHOT_FILE, SNAPSHOT_CAP)
            .and_then(|body| {
                body.map(|b| self.parse_snapshot(&b).map_err(|reason| (reason, true)))
                    .transpose()
            }) {
            Ok(Some(stored)) => stored,
            Ok(None) => return load,
            Err((reason, rename)) => {
                self.reject(SNAPSHOT_FILE, reason, rename);
                load.result = LoadResult::Rejected;
                load.reason = Some(reason);
                return load;
            }
        };
        if !self.source.owns(&stored.revision.source_id) {
            // Written under another source: it neither serves nor fences, or
            // a node switched to this source could never accept its first
            // snapshot (`SOURCE_CHANGED`). The file stays; the first applied
            // snapshot replaces it.
            self.reject(SNAPSHOT_FILE, "source", false);
            load.result = LoadResult::Rejected;
            load.reason = Some("source");
            return load;
        }
        (self.events)(
            EventLevel::Info,
            "cache_loaded",
            json!({ "generation": stored.revision.generation, "stored_at_ms": stored.stored_at_ms }),
        );
        let mut contact = self
            .contact(&stored.revision.source_id)
            .unwrap_or(stored.stored_at_ms);
        if contact > now {
            (self.events)(
                EventLevel::Warn,
                "cache_clock_skew",
                json!({ "last_contact_at_ms": contact, "now_ms": now }),
            );
            contact = now;
        }
        load.result = LoadResult::Intact;
        load.revision = Some(stored.revision.clone());
        load.stored_at_ms = Some(stored.stored_at_ms);
        load.last_contact_ms = Some(contact);
        let Some(verified) = self.verify(&stored) else {
            self.reject(SNAPSHOT_FILE, "envelope", false);
            load.reason = Some("envelope");
            return load;
        };
        if !fresh_at(contact, now, stored.max_stale_seconds) {
            self.reject(SNAPSHOT_FILE, "stale", false);
            load.reason = Some("stale");
            return load;
        }
        load.result = LoadResult::Servable;
        load.snapshot = Some(verified);
        load
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::clock::TestClock;
    use crate::envelope::tests::{SET, snapshot};
    use std::os::unix::fs::PermissionsExt;
    use std::sync::Mutex;
    use std::time::Duration;

    pub type Seen = Arc<Mutex<Vec<(String, Value)>>>;

    pub fn sink() -> (Events, Seen) {
        let seen: Seen = Arc::new(Mutex::new(Vec::new()));
        let s = Arc::clone(&seen);
        (
            Arc::new(move |_, name, fields| s.lock().unwrap().push((name.to_string(), fields))),
            seen,
        )
    }

    pub fn private_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("zaaf-cache-{label}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        DirBuilder::new().mode(0o700).create(&dir).unwrap();
        dir
    }

    pub fn open(dir: &Path, clock: &Arc<TestClock>) -> (Cache, Seen) {
        let (events, seen) = sink();
        let cache = Cache::open(
            dir,
            "edge-1",
            "0.2.0",
            vec!["routing".into(), "managed".into()],
            Arc::clone(clock) as Arc<dyn Clock>,
            events,
        )
        .unwrap();
        (cache, seen)
    }

    pub fn verified(generation: u64, max_stale_seconds: u64) -> VerifiedSnapshot {
        let mut s = snapshot(2, generation, br#"{"kind":"GatewayConfig"}"#);
        s.max_stale_seconds = max_stale_seconds;
        envelope::verify(s, "0.2.0").unwrap()
    }

    fn reasons(seen: &Seen) -> Vec<String> {
        seen.lock()
            .unwrap()
            .iter()
            .filter(|(n, _)| n == "cache_rejected")
            .map(|(_, f)| {
                format!(
                    "{}:{}",
                    f["file"].as_str().unwrap(),
                    f["reason"].as_str().unwrap()
                )
            })
            .collect()
    }

    #[test]
    fn a_stored_snapshot_loads_back_servable_with_its_revision() {
        let dir = private_dir("roundtrip");
        let clock = TestClock::new(1_700_000_000_000);
        let (cache, seen) = open(&dir, &clock);
        assert_eq!(cache.load().result, LoadResult::Absent);
        let snap = verified(7, 0);
        assert_eq!(cache.store(&snap).unwrap(), 1_700_000_000_000);
        let mode = std::fs::metadata(dir.join(SNAPSHOT_FILE)).unwrap().mode() & 0o777;
        assert_eq!(mode, 0o600);
        let text = std::fs::read_to_string(dir.join(SNAPSHOT_FILE)).unwrap();
        let (header, body) = text.split_once('\n').unwrap();
        assert_eq!(
            header,
            format!(
                "zaaf-managed-cache 1 sha256={}",
                hex(&openssl::sha::sha256(body.as_bytes()))
            )
        );
        let load = cache.load();
        assert_eq!((load.result, load.reason), (LoadResult::Servable, None));
        assert_eq!(load.revision.as_ref().unwrap(), &snap.revision);
        assert_eq!(
            load.last_contact_ms,
            Some(1_700_000_000_000),
            "stored_at_ms without contact.v1"
        );
        let back = load.snapshot.unwrap();
        assert_eq!(back.payload, snap.payload);
        assert_eq!(back.deployment_set_id, SET);
        assert!(reasons(&seen).is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn store_refuses_a_file_the_loader_would_rename_as_too_large() {
        let dir = private_dir("store-cap");
        let clock = TestClock::new(1_700_000_000_000);
        let (cache, seen) = open(&dir, &clock);
        let good = verified(1, 0);
        cache.store(&good).unwrap();
        // 4,000,000 payload bytes are about 5.3 MB in base64; the repeated
        // capability names push the file past 6,291,456 bytes.
        let payload = vec![b' '; 4_000_000];
        let mut big = snapshot(2, 2, &payload);
        big.required_capabilities = (0..120_000).map(|i| format!("capability-{i:06}")).collect();
        let big = envelope::verify(big, "0.2.0").unwrap();
        let error = cache.store(&big).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::FileTooLarge);
        assert_eq!(error.kind().to_string(), "file too large");
        // The good file is untouched and still loads, with its floor.
        let load = cache.load();
        assert_eq!(load.revision.as_ref().unwrap().generation, 1);
        assert!(reasons(&seen).is_empty());
        let leftovers: Vec<_> = std::fs::read_dir(&dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(leftovers, vec![SNAPSHOT_FILE.to_string()]);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn an_unreadable_file_is_reported_but_not_renamed_aside() {
        let dir = private_dir("unreadable");
        let clock = TestClock::new(1_700_000_000_000);
        let (cache, seen) = open(&dir, &clock);
        cache.store(&verified(4, 0)).unwrap();
        // Mode 0 passes the mode check but cannot be opened (EACCES, not
        // NotFound): the file says nothing wrong about itself, so it stays
        // (root ignores modes, and the check below is then skipped).
        let path = dir.join(SNAPSHOT_FILE);
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o000)).unwrap();
        if std::fs::File::open(&path).is_err() {
            let load = cache.load();
            assert_eq!(load.result, LoadResult::Rejected);
            assert_eq!(reasons(&seen), vec!["snapshot.v1:permissions".to_string()]);
            assert!(path.exists(), "kept, not renamed");
            assert!(!dir.join("snapshot.v1.rejected").exists());
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
            assert_eq!(cache.load().revision.unwrap().generation, 4, "still intact");
        }
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn contact_v1_replaces_stored_at_and_staleness_decides_servability() {
        let dir = private_dir("contact");
        let clock = TestClock::new(10_000_000);
        let (cache, seen) = open(&dir, &clock);
        cache.store(&verified(3, 1800)).unwrap();
        let source = format!("control-plane:{SET}");
        clock.advance(Duration::from_secs(100));
        cache.store_contact(&source, clock.wall_ms()).unwrap();
        clock.advance(Duration::from_secs(1790));
        let load = cache.load();
        assert_eq!(load.result, LoadResult::Servable);
        assert_eq!(load.last_contact_ms, Some(10_100_000));
        clock.advance(Duration::from_secs(10));
        let load = cache.load();
        assert_eq!(
            (load.result, load.reason),
            (LoadResult::Intact, Some("stale"))
        );
        assert!(load.revision.is_some(), "a stale cache still fences");
        assert!(dir.join(SNAPSHOT_FILE).exists(), "kept");
        // Another source's contact is ignored: stored_at_ms counts.
        cache
            .store_contact("control-plane:other", clock.wall_ms())
            .unwrap();
        assert_eq!(cache.load().last_contact_ms, Some(10_000_000));
        // A contact in the future is clamped to now.
        cache
            .store_contact(&source, clock.wall_ms() + 60_000)
            .unwrap();
        let load = cache.load();
        assert_eq!(load.last_contact_ms, Some(clock.wall_ms()));
        assert!(
            seen.lock()
                .unwrap()
                .iter()
                .any(|(n, _)| n == "cache_clock_skew")
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    fn corrupt(
        dir: &Path,
        clock: &Arc<TestClock>,
        edit: impl Fn(&Path),
    ) -> (CacheLoad, Vec<String>) {
        let (cache, seen) = open(dir, clock);
        cache.store(&verified(4, 0)).unwrap();
        edit(&dir.join(SNAPSHOT_FILE));
        let load = cache.load();
        (load, reasons(&seen))
    }

    #[test]
    fn each_load_check_has_its_reason_and_bad_files_are_set_aside() {
        let dir = private_dir("checks");
        let clock = TestClock::new(1_000_000);
        let rewrite = |path: &Path, body: &str| {
            std::fs::write(path, encode(body.as_bytes())).unwrap();
        };
        let body = |path: &Path| -> Value {
            let text = std::fs::read_to_string(path).unwrap();
            serde_json::from_str(text.split_once('\n').unwrap().1).unwrap()
        };
        type Edit = Box<dyn Fn(&Path)>;
        let cases: Vec<(&str, Edit)> = vec![
            (
                "permissions",
                Box::new(|p| {
                    std::fs::set_permissions(p, std::fs::Permissions::from_mode(0o644)).unwrap()
                }),
            ),
            (
                "permissions",
                Box::new(|p| {
                    let real = p.with_file_name("real");
                    std::fs::rename(p, &real).unwrap();
                    std::os::unix::fs::symlink(&real, p).unwrap();
                }),
            ),
            (
                "too_large",
                Box::new(|p| {
                    let file = OpenOptions::new().append(true).open(p).unwrap();
                    file.set_len(SNAPSHOT_CAP + 1).unwrap();
                }),
            ),
            (
                "checksum",
                Box::new(|p| {
                    let mut bytes = std::fs::read(p).unwrap();
                    let last = bytes.len() - 2;
                    bytes[last] ^= 1;
                    std::fs::write(p, bytes).unwrap();
                }),
            ),
            (
                "checksum",
                Box::new(|p| {
                    let bytes = std::fs::read(p).unwrap();
                    std::fs::write(p, &bytes[..bytes.len() / 2]).unwrap();
                }),
            ),
            (
                "format",
                Box::new(move |p| {
                    let mut v = body(p);
                    v["extra"] = json!(1);
                    rewrite(p, &v.to_string());
                }),
            ),
            (
                "node_mismatch",
                Box::new(move |p| {
                    let mut v = body(p);
                    v["node_id"] = json!("edge-2");
                    rewrite(p, &v.to_string());
                }),
            ),
            (
                "checksum",
                Box::new(move |p| {
                    let mut v = body(p);
                    v["payload_base64"] = json!(openssl::base64::encode_block(b"{}"));
                    rewrite(p, &v.to_string());
                }),
            ),
        ];
        for (i, (reason, edit)) in cases.into_iter().enumerate() {
            let _ = std::fs::remove_file(dir.join("real"));
            let (load, seen) = corrupt(&dir, &clock, edit);
            assert_eq!(
                (load.result, load.reason),
                (LoadResult::Rejected, Some(reason)),
                "case {i}"
            );
            assert!(load.revision.is_none(), "case {i}");
            assert_eq!(seen, [format!("snapshot.v1:{reason}")], "case {i}");
            assert!(!dir.join(SNAPSHOT_FILE).exists(), "case {i}");
            assert!(dir.join("snapshot.v1.rejected").exists(), "case {i}");
        }
        // Check 7 keeps the file: the envelope no longer verifies.
        let (load, seen) = corrupt(&dir, &clock, |p| {
            let mut v = body(p);
            v["required_capabilities"] = json!(["routing", "teleport"]);
            rewrite(p, &v.to_string());
        });
        assert_eq!(
            (load.result, load.reason),
            (LoadResult::Intact, Some("envelope"))
        );
        assert_eq!(seen, ["snapshot.v1:envelope"]);
        assert!(dir.join(SNAPSHOT_FILE).exists());
        std::fs::remove_dir_all(dir).unwrap();
    }

    fn kubernetes_verified(generation: u64) -> VerifiedSnapshot {
        let mut s = snapshot(2, generation, br#"{"kind":"GatewayConfig"}"#);
        s.revision.as_mut().unwrap().source_id = format!("kubernetes:{SET}");
        envelope::verify_for(s, "0.2.0", SourceKind::Kubernetes).unwrap()
    }

    #[test]
    fn a_kubernetes_node_loads_its_own_cache_and_a_control_plane_node_does_not() {
        let dir = private_dir("source-own");
        let clock = TestClock::new(1_700_000_000_000);
        let (cache, _) = open(&dir, &clock);
        let cache = cache.with_source(SourceKind::Kubernetes);
        cache.store(&kubernetes_verified(4)).unwrap();
        let load = cache.load();
        assert_eq!((load.result, load.reason), (LoadResult::Servable, None));
        assert_eq!(
            load.snapshot.unwrap().revision.source_id,
            format!("kubernetes:{SET}")
        );
        let (other, seen) = open(&dir, &clock);
        let load = other.load();
        assert_eq!(
            (load.result, load.reason),
            (LoadResult::Rejected, Some("source"))
        );
        assert!(
            load.revision.is_none(),
            "another source's cache never fences"
        );
        assert!(load.snapshot.is_none());
        assert_eq!(reasons(&seen), ["snapshot.v1:source"]);
        assert!(
            dir.join(SNAPSHOT_FILE).exists(),
            "the file is not destroyed"
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_kubernetes_node_does_not_load_a_control_plane_cache() {
        let dir = private_dir("source-other");
        let clock = TestClock::new(1_700_000_000_000);
        let (cache, _) = open(&dir, &clock);
        cache.store(&verified(3, 0)).unwrap();
        let (kube, seen) = open(&dir, &clock);
        let load = kube.with_source(SourceKind::Kubernetes).load();
        assert_eq!(
            (load.result, load.reason),
            (LoadResult::Rejected, Some("source"))
        );
        assert!(load.revision.is_none() && load.snapshot.is_none());
        assert_eq!(reasons(&seen), ["snapshot.v1:source"]);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_leftover_temporary_file_is_removed_and_a_write_replaces_atomically() {
        let dir = private_dir("leftover");
        let clock = TestClock::new(1_000);
        std::fs::write(dir.join("snapshot.v1.tmp-99999"), b"half").unwrap();
        std::fs::write(dir.join("unrelated"), b"keep").unwrap();
        let (cache, _) = open(&dir, &clock);
        assert!(!dir.join("snapshot.v1.tmp-99999").exists());
        assert!(dir.join("unrelated").exists());
        cache.store(&verified(1, 0)).unwrap();
        cache.store(&verified(2, 0)).unwrap();
        assert_eq!(cache.load().revision.unwrap().generation, 2);
        let names: Vec<String> = std::fs::read_dir(&dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .filter(|n| n.contains(".tmp-"))
            .collect();
        assert!(names.is_empty(), "{names:?}");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_bad_contact_file_is_set_aside_and_stored_at_counts() {
        let dir = private_dir("badcontact");
        let clock = TestClock::new(50_000);
        let (cache, seen) = open(&dir, &clock);
        cache.store(&verified(1, 0)).unwrap();
        std::fs::write(
            dir.join(CONTACT_FILE),
            b"zaaf-managed-cache 1 sha256=00\n{}",
        )
        .unwrap();
        std::fs::set_permissions(
            dir.join(CONTACT_FILE),
            std::fs::Permissions::from_mode(0o600),
        )
        .unwrap();
        let load = cache.load();
        assert_eq!(load.result, LoadResult::Servable);
        assert_eq!(load.last_contact_ms, Some(50_000));
        assert_eq!(reasons(&seen), ["contact.v1:checksum"]);
        assert!(dir.join("contact.v1.rejected").exists());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn the_directory_must_be_private_and_owned() {
        let base = private_dir("directory");
        let made = base.join("made");
        check_directory(&made, false).unwrap();
        assert!(!made.exists(), "check never creates");
        check_directory(&made, true).unwrap();
        assert_eq!(std::fs::metadata(&made).unwrap().mode() & 0o777, 0o700);
        std::fs::set_permissions(&made, std::fs::Permissions::from_mode(0o755)).unwrap();
        let problem = check_directory(&made, true).unwrap_err();
        assert_eq!(
            (problem.code, problem.pointer.as_str()),
            (CACHE_DIRECTORY_INVALID, "/cache/directory")
        );
        std::fs::write(base.join("file"), b"x").unwrap();
        assert!(check_directory(&base.join("file"), true).is_err());
        assert!(check_directory(&base.join("no/parent"), true).is_err());
        std::os::unix::fs::symlink(&base, base.join("link")).unwrap();
        assert!(
            check_directory(&base.join("link"), true).is_err(),
            "a symlink is refused"
        );
        std::fs::remove_dir_all(base).unwrap();
    }
}
