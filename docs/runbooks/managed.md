# Runbook: operate managed nodes

A managed node runs `gatewayd serve --managed BOOTSTRAP` and takes its routes and listeners from the control plane. This runbook covers installing such a node, rollouts and rollback, control-plane outages, restarts without the control plane, certificates, moving and fencing nodes, the disk cache and health checks. The reference for every field is [docs/OPERATIONS.md, Managed mode](../OPERATIONS.md#managed-mode-c2); the Admin API is described in [python/control-plane/README.md](../../python/control-plane/README.md).

## 1. Scope and prerequisites

- **Control plane.** The Admin API (`gateway-control serve`) and the distributor (`gateway-control distributor`) of the same release, on PostgreSQL 17, with the schema at the latest migration (`gateway-control migrate --config FILE --check` exits 0).
- **Two CAs.** One CA issues node certificates (the distributor's `client_ca_file`), another issues the distributor's server certificate (each node's `identity.ca_file`). A node certificate must never be usable as a server certificate for the distributor, and the reverse; separate CAs guarantee that while the code does not check extended key usage (deferred to E9).
- **Node certificates of at most 30 days**, with exactly one URI SAN `zaaf://node/<node-id>` (`^[a-z0-9][a-z0-9-]{0,62}$`). There is no revocation list: deleting a registration closes the node's stream, and a stolen certificate works until it expires.
- **Roles.** Registering a node needs a global admin; marking canaries, the set policy, rollback, forced promotion and `immediate` publishes need an admin of the set (rollback skips the canary, as `immediate` does); publish and halt need a publisher; draft edits need an editor; reads need a viewer, except the node-identity reads, which need an admin of the node's set.
- The examples below use:

  ```bash
  API=https://control.example.internal/api/v1   # the Admin API
  TOKEN=...                                     # an OIDC access token with the right role
  SET=...                                       # a deployment set id
  ROLLOUT=...                                   # a rollout id (from the publish response or GET .../rollouts)
  auth=(-H "Authorization: Bearer $TOKEN")
  ```

## 2. Install a managed node

1. Download, verify and extract the release as for a standalone VM ([vm.md](vm.md), steps 1–3), then run `sudo ./zaaf-gracia-<version>-linux-<arch>/deploy/vm/install.sh --managed`. In managed mode the installer installs the binary and `gatewayd-managed.service`, creates the `gateway` user and directories, and does nothing for the standalone service: it does not seed or check `/etc/gateway/gateway.json`, and it never enables, starts or restarts `gatewayd.service`. It does not enable `gatewayd-managed.service` either (step 5 does that once the identity and bootstrap exist), and it checks the bootstrap file only when `/etc/gateway/bootstrap.json` already exists. If this host previously ran the standalone service, disable it for good: `sudo systemctl disable --now gatewayd.service`. To run Python plugins on this node add `--with-python-plugins` (see [Python plugins](python-plugins.md#8-managed-nodes)): it installs the plugin server and a drop-in for `gatewayd-managed.service`, and you add `/run/gateway-plugin` to `files.allowed_roots` in step 4.

   `gatewayd-managed.service` runs `ExecStartPre=… check --managed /etc/gateway/bootstrap.json`, `ExecStart=… serve --managed /etc/gateway/bootstrap.json`, `ExecReload=/bin/kill -HUP $MAINPID` and `StateDirectory=gateway`. Never run both units on one host: they share the admin socket and the state directory. For the same reason, two managed nodes must never share one cache directory (the default `/var/lib/gateway/managed` is per host, and a shared volume in a test rig or a container counts): each node treats the other's files as belonging to another node, renames them to `<name>.rejected` and so destroys that node's fencing floor and its offline restart. Give every node its own `cache.directory`.

   Upgrades: once `/etc/systemd/system/gatewayd-managed.service` exists, every later `install.sh` run (with or without `--managed`) is a managed upgrade. It leaves `gatewayd.service` alone, replaces the managed unit with the release's copy, checks `/etc/gateway/bootstrap.json` with the new binary (`check --managed`) before it switches `current`, and restarts `gatewayd-managed.service` if it is enabled (`--no-start` skips the restart). Run `sudo systemctl status gatewayd-managed` afterwards. `uninstall.sh` removes only `gatewayd.service`: disable and delete `gatewayd-managed.service` first, and note that `--purge` also deletes `/var/lib/gateway`, the disk cache included.

2. Install the identity (owner `root:gateway`):

   ```bash
   sudo install -m 0644 -o root -g gateway node.crt /etc/gateway/node.crt
   sudo install -m 0640 -o root -g gateway node.key /etc/gateway/node.key
   sudo install -m 0644 -o root -g gateway control-plane-ca.pem /etc/gateway/control-plane-ca.pem
   ```

   The key must give other users no access (`mode & 0o007 == 0`); the certificate, the CA file and the bootstrap file must not be writable by group or others (`mode & 0o022 == 0`). Otherwise the node exits 1 with `IDENTITY_INVALID` or `BOOTSTRAP_INVALID`.

3. Mount the listener and upstream TLS files **inside an allowed root**, for example `/etc/gateway/tls` (directory 0750 `root:gateway`, keys 0640, certificates 0644). Create the directory before step 5: `sudo install -d -m 0750 -o root -g gateway /etc/gateway/tls`. Every `files.allowed_roots` entry must exist, or `check --managed` (the unit's `ExecStartPre`) exits 1 with `BOOTSTRAP_INVALID` at `/files/allowed_roots/<n>`. The node never receives these files from the control plane: the published document only names their paths.

4. Write `/etc/gateway/bootstrap.json` (0640 `root:gateway`):

   ```json
   {
     "apiVersion": "gateway.example.org/v1alpha1",
     "kind": "ManagedBootstrap",
     "control_plane": { "endpoint": "https://control.example.internal:8471" },
     "identity": {
       "certificate_file": "/etc/gateway/node.crt",
       "private_key_file": "/etc/gateway/node.key",
       "ca_file": "/etc/gateway/control-plane-ca.pem"
     },
     "admin": { "socket_path": "/run/gateway/admin.sock" },
     "telemetry": { "metrics_address": "127.0.0.1:9090" },
     "cache": { "directory": "/var/lib/gateway/managed", "startup_wait_seconds": 15 },
     "files": { "allowed_roots": ["/etc/gateway/tls", "/opt/zaaf-gracia/current/plugins"] },
     "health": { "address": "10.0.0.5:8080" }
   }
   ```

   - `cache.enabled` (default `true`), `cache.directory` (default `/var/lib/gateway/managed`) and `cache.startup_wait_seconds` (0–120, default 15) control the disk cache (section 8). `systemd` creates `/var/lib/gateway`; the node creates `managed/` inside it with mode 0700 (a custom `cache.directory` needs an existing parent). Keep the cache directory under `/var/lib/gateway`: the shipped unit has `ProtectSystem=strict` and makes only `/var/lib/gateway` (`StateDirectory`) and `/run/gateway` writable. For a directory elsewhere, add a drop-in (`sudo systemctl edit gatewayd-managed`) with `[Service]` and `ReadWritePaths=/srv/gw-cache`, and create the directory (0700, owner `gateway`). Without it the node fails in one of two ways: a directory that does not exist cannot be created, so `serve` exits 1 `CACHE_DIRECTORY_INVALID` (`check --managed` passed, because it creates nothing; the exit 1 is not retried); a directory you pre-created passes both, but every ACK then logs `cache_write_failed` (error) and `gatewayd_managed_cache_writes_total{result="error"}` rises, so no cache is ever written and nothing serves after an offline restart. A cache directory owned by another user, or with any group or world bit, stops the start with exit 1 `CACHE_DIRECTORY_INVALID`.
   - `files.allowed_roots` (1–16 existing directories; default: the bootstrap file's directory) confines every certificate, key, CA, `plugin_root` and plugin server socket path a published document may name. The identity files, the bootstrap file, the node's admin socket and the cache directory are refused even inside a root. A path outside is NACKed `PATH_NOT_ALLOWED` with its JSON pointer. A root of `/` allows everything except those refused files, so it disables the confinement in practice; list the specific directories. The list is one for all path kinds: a root that holds the plugin sockets (`/run/gateway-plugin`, owned by the plugin user) also authorizes a `plugin_root`, certificate, key or CA path under it, so keep only sockets there ([Python plugins](python-plugins.md#8-managed-nodes)).
   - A node that runs the Python plugin server lists `/run/gateway-plugin` in `files.allowed_roots`, besides the directories of its TLS files. Every root must exist when the node starts (`check --managed` refuses a missing one); the plugin unit keeps `/run/gateway-plugin` for that reason.
   - `health.address` is optional: a plain-HTTP readiness endpoint for a load balancer (section 13). An address that cannot be bound stops the start with exit 3 `HEALTH_ENDPOINT_UNAVAILABLE`.

5. Check and start:

   ```bash
   sudo -u gateway /opt/zaaf-gracia/current/gatewayd check --managed /etc/gateway/bootstrap.json --output json
   sudo systemctl enable --now gatewayd-managed.service
   journalctl -u gatewayd-managed -n 20 | grep -E '"event":"(managed_started|health_listening|managed_connected)"'
   ```

   `check --managed` reads the bootstrap and identity and checks the cache directory without network access and without creating anything. Until the node is registered (section 3) it logs `managed_disconnected` with `PERMISSION_DENIED node_not_registered` and retries.

## 3. Register and mark canaries

```bash
# Global admin: register the node to its set; canary nodes receive each publish first.
curl -sS "${auth[@]}" -X POST "$API/node-identities" \
  -H 'Content-Type: application/json' \
  -d '{"node_id": "edge-1", "set_id": "'"$SET"'", "description": "rack 1", "canary": true}'

# Set admin: change the canary flag later (it applies from the next rollout on). PUT also
# replaces the description: send the current one.
curl -sS "${auth[@]}" -X PUT "$API/node-identities/edge-1" \
  -H 'Content-Type: application/json' -d '{"set_id": "'"$SET"'", "description": "rack 1", "canary": false}'

curl -sS "${auth[@]}" "$API/node-identities?set_id=$SET"
curl -sS "${auth[@]}" "$API/node-identities/edge-1"
```

Choose one canary node per failure domain (rack, zone), each carrying representative traffic. A set with no canary node rolls out every publish to every node at once.

## 4. Publish and watch a rollout

The set policy holds the soak time (0–86,400 s, default 300) and the optional staleness limit (`null`, or 1800–31,536,000 s). Both are copied at the next publish or rollback. A change of the limit alone is enough for a publish: when the draft equals the newest revision but the policy's `max_stale_seconds` differs from that revision's, the publish succeeds as a new generation with the new limit (409 `no_changes` only when both are equal). This is also how to apply a limit to nodes already running the content, or to remove one a cohort node cannot honour.

```bash
etag=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET/policy" | jq -r .version)
curl -sS "${auth[@]}" -X PUT "$API/deployment-sets/$SET/policy" -H "If-Match: \"$etag\"" \
  -H 'Content-Type: application/json' -d '{"canary_soak_seconds": 600, "max_stale_seconds": 7200}'
```

Publish as in C1; the 201 body now carries the rollout:

```bash
generation=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET" | jq -r .generation)
draft=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET/draft" | jq -r .version)
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/publish" -H "If-Match: \"$generation\"" \
  -H 'Content-Type: application/json' -d '{"draft_version": '"$draft"'}' | jq .rollout
```

Watch it:

```bash
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts?limit=10"
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts/$ROLLOUT" | jq '{state, gate_since, promote_after, cohort, counts}'
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/nodes" | jq '{rollout, summary}'
```

Automatic promotion waits until every cohort node is connected, has ACKed the target and has stayed so for the soak time; a disconnect, a NACK or a fence restarts the soak. Promotion follows at most 5 s after the soak ends, and every node receives the target within seconds. During the soak, watch the canary nodes' traffic (5xx share, latency): an ACK only proves the node accepted the configuration.

Stop an automatic promotion during the soak (publisher):

```bash
version=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts/$ROLLOUT" | jq -r .version)
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollouts/$ROLLOUT/halt" -H "If-Match: \"$version\""
```

Emergency publish to every node at once, skipping the canary (admin only, audited):

```bash
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/publish" -H "If-Match: \"$generation\"" \
  -H 'Content-Type: application/json' -d '{"draft_version": '"$draft"', "rollout": {"mode": "immediate"}}'
```

## 5. Handle a halted or blocked rollout

- **`halted`**: a cohort node NACKed the target permanently, a cohort node is `incompatible` (`CAPABILITY_MISSING`), no registered member of the cohort is left (`COHORT_LOST`, `node_id` null: every canary was deleted or replaced under a new id, so none ran the target), or someone halted it (`MANUAL_HALT`, `node_id` null). `halt_reason` lists `{node_id, code, pointer}`; the node's `last_result.errors` in `/nodes` has the messages. Nothing is reverted: cohort nodes that ACKed keep the target, the others keep the baseline. Then either fix the draft and publish again (the new rollout supersedes the halted one), roll back (section 6), or, when the NACK was specific to that node, force the promotion (admin):

  ```bash
  version=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts/$ROLLOUT" | jq -r .version)
  curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollouts/$ROLLOUT/promote" -H "If-Match: \"$version\""
  ```

  A halt whose node shows the target as its active revision with an `INTERNAL` NACK is a panic after the new configuration was published: check the node's journal for `managed_apply_panic`, then force-promote or roll back.
- **`blocked`**: a cohort node NACKed `RESTART_REQUIRED` (a listener change). Restart the cohort nodes one at a time **with the control plane up**: each binds the new listeners and ACKs, and the rollout returns to `canary`. After promotion the other nodes NACK `RESTART_REQUIRED` in turn; restart them one at a time.

## 6. Roll back

Rollback (admin) republishes the content of an earlier generation as a new generation, to every node at once (no canary):

```bash
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/revisions" | jq '.items[] | {generation, kind, rollback_of, published_at}'
generation=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET" | jq -r .generation)
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollback" -H "If-Match: \"$generation\"" \
  -H 'Content-Type: application/json' -d '{"generation": 12}'
# Alternative to the call above: also reset the draft to that content (send the draft version you
# reviewed). The call above moved the generation, so read it again; a stale If-Match is a 412.
generation=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET" | jq -r .generation)
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollback" -H "If-Match: \"$generation\"" \
  -H 'Content-Type: application/json' -d '{"generation": 12, "reset_draft": true, "draft_version": 31}'
```

The old content is validated again with the `gatewayd` the control plane runs now. A 422 `revision_invalid` lists the errors: choose another generation, or fix the draft and publish. 409 `no_changes` means that content is already current and the policy's limit equals the current revision's (a rollback to the current content succeeds when the limit differs); a 403 `forbidden` with `required_role: "admin"` means the caller is a publisher; 412 means someone published meanwhile (read the generation again), or, with `reset_draft`, edited the draft (`version_conflict`: read the draft again). The new revision takes the current policy's staleness limit, not the old one's. With a limit set, a node without `managed_staleness` gets nothing from the rollback (it is shown `incompatible` and keeps what it runs): set the limit to `null` first.

## 7. Control-plane outage

- **What keeps working.** Every node keeps serving its active configuration and stays ready. JWT policies keep fetching their JWKS from the identity provider directly, so a control-plane outage alone does not age them; each policy's own `max_stale_seconds` still applies to its JWKS. Listener and upstream certificates are files and keep working until they expire. Publishes, rollouts and rollbacks wait for the control plane.
- **Staleness limit.** Without a limit (the default) a disconnected node serves its configuration indefinitely. A set that sets `max_stale_seconds` (at least 1800) makes its nodes answer 503 `{"code":"config_stale",…}` to every new request, and report not ready with `snapshot_stale`, once that many seconds passed since the last message from the control plane. The next message makes them fresh again. Running streams (WebSocket, gRPC) are not cut. A stale node refuses every new request before it looks at the route, so a request that `ip_access` would deny and a CORS preflight get the same 503 `config_stale`, without CORS headers (a browser then reports a CORS failure). Use a limit for sets whose route removals are security decisions. A limit measures contact with the control plane, not how current the configuration is: heartbeats and any other message keep a node fresh, including one whose desired revision is blocked or `incompatible`, so a limit bounds how long a node serves while cut off from the control plane, and does not by itself prove that a removal has reached it (check its generation as in section 4).
- **Clocks.** The limit is measured on the monotonic clock while the process runs. Across a restart it is measured from the wall-clock time persisted in `contact.v1` (written at most every 60 s and at clean shutdown), read once at startup: a host that boots with its clock behind that time (no real-time clock, a lagging NTP) is given the full limit again, because a time in the future is clamped to now (logged `cache_clock_skew`). The shipped unit orders the node after `time-sync.target` for that reason; keep the host's time synchronised. The monotonic clock does not count time while the host is suspended or a VM is paused (live migration, snapshot): a node can serve for that pause on top of the limit, until its next message from the control plane.
- **Alerts** (Prometheus, from each node's `/metrics`):

  ```yaml
  - alert: GatewayManagedDisconnected
    expr: gatewayd_managed_connected == 0
    for: 5m
  - alert: GatewayConfigAgeing
    expr: gatewayd_managed_max_stale_seconds > 0 and gatewayd_managed_last_contact_age_seconds > 0.5 * gatewayd_managed_max_stale_seconds
  - alert: GatewayConfigStale
    expr: gatewayd_managed_stale == 1
  - alert: GatewayListenerCertificateExpiring
    expr: gatewayd_listener_certificate_not_after_seconds - time() < 14 * 86400
  - alert: GatewayNodeIdentityExpiring
    expr: gatewayd_managed_identity_not_after_seconds - time() < 7 * 86400
  ```

  `gatewayd_managed_last_contact_age_seconds` counts from the last control-plane message. After a restart with an intact cache it counts from the persisted last contact (`contact.v1`, or else the snapshot's `stored_at_ms`) even before the new process has heard from the control plane, so it then shows the age of that contact, downtime included, not NaN. It is NaN only for a node with no persisted contact (no cache, `cache.enabled: false`, or a cache that was rejected) that has not yet heard from the control plane. A comparison with NaN is false, so the age alert stays silent for such a node: `GatewayManagedDisconnected` is the alert that covers it.

## 8. Restart a node during an outage

On start the node loads its disk cache, then waits up to `startup_wait_seconds` (15 s by default) for a snapshot from the control plane. If none arrives, it applies the cached snapshot (also at once when a snapshot from the cache's own set is refused with a permanent code, for example `GENERATION_STALE`, before anything serves): `/v1/status` shows `managed.state: "active_from_cache"` and `managed.startup.source: "cache"`, and `gatewayd_managed_serving_from_cache` is 1. When the control plane answers later, the node reconnects, the control plane's resend is acknowledged without a reload, and the state becomes `active`.

- **Mounted files.** The cache holds only the published document. Every listener and upstream TLS file it names must be mounted when the node starts; a missing key file fails the cached apply (`cache_apply_failed` with `TLS_UNAVAILABLE`; `managed.cache.last_load.reason` becomes `apply_failed`), and the node binds no listener and stays at `managed.state: "waiting_for_snapshot"`, not ready with `no_snapshot`. Restore the files, then `sudo systemctl reload gatewayd-managed` (SIGHUP) to retry the cache.
- **Plugin server.** A cached snapshot that names a Python plugin server runs the same handshake as any apply, so the plugin server (`gateway-plugin.service`) must be up before the cache is applied. If it is not, the apply fails (`cache_apply_failed` with `PLUGIN_UNAVAILABLE`), the node stays up without a listener, not ready with `no_snapshot`, and nothing retries: start the plugin server, then `sudo systemctl reload gatewayd-managed`. See [Python plugins](python-plugins.md#8-managed-nodes).
- **Stale cache.** A cache whose age is already past its revision's limit is not served (`managed.cache.last_load.reason: "stale"`); the node waits for the control plane.
- **A first prepare that never finishes.** The first snapshot of a process, from the control plane or the cache, is prepared on a `first-prepare` thread with a 30 s deadline. The deadline bounds the wait for an answer, not the preparation: after 30 s the snapshot is NACKed `PREPARE_TIMEOUT` (for the cache, logged as `cache_apply_failed` with `PREPARE_TIMEOUT`), and the thread is left to finish. While it runs, every other first snapshot, and a SIGHUP retry of the cache, is answered `RELOAD_BUSY`. Both codes are temporary: the distributor resends the snapshot after 1 s, doubling to 60 s. A preparation that returns, late or with an error, frees the node. One that never returns leaves the node at `waiting_for_snapshot`, answering `RELOAD_BUSY` to every reload, until the node restarts: nothing else ends that thread, so look for `managed_apply` NACKs with `PREPARE_TIMEOUT` followed by `RELOAD_BUSY` in the journal and restart the node (SIGTERM still exits within 1 s). After the node serves, later snapshots follow the same rule (30 s, then `RELOAD_BUSY` while a timed-out preparation runs), and the node keeps serving its active configuration.
- **Listener changes.** A node that applies its cache first binds the cached listeners. If the control plane then sends a revision with other listeners, it is NACKed `RESTART_REQUIRED`: restart the node again once the control plane is up. The same holds with `startup_wait_seconds: 0`, or when the control plane answers after the wait.

```bash
sudo -u gateway /opt/zaaf-gracia/current/gatewayd status --socket /run/gateway/admin.sock --output json | jq '.managed | {state, startup, cache, staleness}'
```

## 9. Rotate certificates

- **Node identity.** Write the new certificate and key next to the old ones and rename them into place, then `sudo systemctl reload gatewayd-managed` (SIGHUP): the node re-reads them and reconnects at once. Without SIGHUP the node picks them up at its next connection attempt. Traffic is never affected by the identity.
- **Listener certificates from files.** Replace the files inside the allowed root, then `sudo systemctl restart gatewayd-managed`: listener TLS files are read only when the listeners are bound, and `gatewayd_listener_certificate_not_after_seconds` is read once at that point, so it shows the new expiry only after the restart.
- **Listener certificates from secrets.** A listener that uses `certificate_ref` and `private_key_ref` needs no restart: add a version and publish (section 14a). The gauge follows the served certificate.
- **Upstream CA files** are read at each apply; replace the file, then publish a change (or wait for the next publish).
- Expiry: `gatewayd_listener_certificate_not_after_seconds{listener}` and `gatewayd_managed_identity_not_after_seconds` (Unix seconds).

## 10. Move a node to another set

```bash
curl -sS "${auth[@]}" -X DELETE "$API/node-identities/edge-1"
curl -sS "${auth[@]}" -X POST "$API/node-identities" -H 'Content-Type: application/json' \
  -d '{"node_id": "edge-1", "set_id": "'"$NEW_SET"'"}'
sudo systemctl restart gatewayd-managed   # on the node, with the control plane up
```

After the restart the node accepts the new set's snapshot even though its cache belongs to the old set (it logs `source_changed`), and replaces the cache. Until the restart, the running node refuses the new set's snapshots with `SOURCE_CHANGED`. If the new set's first snapshot fails, the node does not fall back to the old set's cache.

The API-key fence file `credentials.v1` in the same cache directory is not tied to a deployment set: it keeps, per key set id, the epoch, the generation and the revocations the node had in its old set. Epochs start at 1 in every set, so a key set of the new set with an id the old set also used (`partners`) can arrive below what the file holds. The node then refuses it with `GENERATION_CONFLICT` or `EPOCH_STALE` (`credential_set_rejected` in its log, the code in the node's `credentials` entry of the nodes view). Neither code is retried, and every revision that declares the key set is held for that node (`held_reason: "credentials_pending"`). The same happens to every node after the control plane is rebuilt from an empty database instead of restored. To recover:

1. Preferred: raise the new set's epoch with the fence (section 11). A node accepts a key set of a higher epoch at any generation. If the old set had been fenced more often than the new one, one fence may not be enough: repeat it until the node acknowledges the key set (`GET .../credential-status` shows its `lag` at 0).
2. Or, when the node's remembered revocations all belong to the old set, stop the node, delete the file and start it with the control plane up. This throws away every revocation the node remembers, so never do it to work around a restore of the node's own set:

   ```bash
   sudo systemctl stop gatewayd-managed
   sudo find /var/lib/gateway/managed -maxdepth 1 -name 'credentials.v1*' -delete
   sudo systemctl start gatewayd-managed
   ```

## 11. Database restore and fence

Each node remembers the newest revision it accepted, across restarts (the cache's fencing state). After restoring a database backup that lost revisions, the control plane would re-use generation numbers the nodes already saw, and the nodes refuse them (`GENERATION_STALE` or `GENERATION_CONFLICT`). Raise the set's epoch once after the restore:

```bash
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/fence"
```

Nodes accept a higher epoch at any generation, so the restored history is delivered under the new epoch. The fence takes the larger of the set's epoch and the highest epoch its nodes reported in their latest Hello, plus one.

**`EPOCH_STALE` after a restore.** The fencing state also holds the epoch. If the restored database has a lower epoch than a node's persisted one (for example a fence ran after the backup was taken), the node refuses every snapshot of the restored control plane with `EPOCH_STALE`. The code is permanent: the distributor does not resend it on that stream, but the next reconnect or publish brings another NACK, so the node never accepts the restored history. A node with a servable cache serves it meanwhile (`active_from_cache`), so it keeps its old configuration; its entry in the nodes view stays unconverged, with `EPOCH_STALE` in `last_result.errors`.

1. Confirm that the restore is intended: the node's cache holds revisions the restored database no longer knows, and clearing it discards them. Do not clear it to work around a restore you did not mean to make.
2. If the affected nodes are connected and serving, run the fence above: they report their epoch and the new epoch is higher than any of them. This keeps the replay protection.
3. For a node that cannot serve (no servable cache, a failed cached apply), or that stays `EPOCH_STALE` after the fence, clear its cache and restart it with the control plane up (section 12):

   ```bash
   sudo systemctl stop gatewayd-managed
   sudo find /var/lib/gateway/managed -maxdepth 1 \( -name 'snapshot.v1*' -o -name 'contact.v1*' \) -delete
   sudo systemctl start gatewayd-managed
   ```

   The `find` runs as root, so the file names are matched in the cache directory (the directory is 0700 `gateway`, and a glob typed after `sudo` would be expanded by your own shell, which cannot read it). It removes `snapshot.v1`, `contact.v1`, their `.rejected` copies and `.tmp-<pid>` leftovers, and nothing else: the API-key fence file `credentials.v1` stays, so the node keeps refusing the keys it saw revoked.
   Without a cache the node has no fencing floor and accepts any valid snapshot of its set, but it also has nothing to serve until the control plane answers: do not do this during an outage. Use the `cache.directory` of the bootstrap if it is not the default (section 2).

## 12. Inspect, clear or recover the cache

- Files: `/var/lib/gateway/managed/snapshot.v1` (the last ACKed snapshot) and `contact.v1` (the last control-plane contact, written at most every 60 s and at clean shutdown). Each starts with a line `zaaf-managed-cache 1 sha256=<hex>` followed by JSON. They contain no private key and no secret value, but they hold the published document: keep the directory 0700 and owned by `gateway`.
- A file that fails a check at startup (permissions, size, checksum, format, another node's id) is renamed `<name>.rejected` and logged `cache_rejected{file, reason}`; the node then behaves as if it had no cache. A file that cannot be opened at all (no descriptors left, an I/O error, mode 0) is logged `cache_rejected` with `reason: "permissions"` but is not renamed: it is not known to be wrong, and renaming it would lose the node's fencing state. Look at it, then delete it. A `snapshot.v1` that is intact but fails the envelope or staleness check (`reason: "envelope"` or `"stale"`) is kept, is not served, and still fences: the node refuses older revisions as if it served it.
- To clear the cache (for example before re-using a disk image for another node). Clearing removes the node's replay protection and its ability to restart without the control plane; confirm that is intended. After a database restore, follow section 11 instead (fence first):

  ```bash
  sudo systemctl stop gatewayd-managed
  sudo find /var/lib/gateway/managed -maxdepth 1 \( -name 'snapshot.v1*' -o -name 'contact.v1*' \) -delete
  sudo systemctl start gatewayd-managed
  ```

  Without a cache the node also forgets its fencing state, and accepts any valid snapshot from its set.
- `cache.enabled: false` turns the cache off entirely: no files, no persisted fencing, and a restart while the control plane is down leaves the node at `no_snapshot`.

## 13. Load balancer and DNS health checks

With `health.address` set, the node answers plain HTTP `GET /health/ready` (200 `{"ready":true}`, or 503 `{"ready":false,"reasons":[…]}` with reasons from `no_snapshot`, `listeners_not_accepting`, `snapshot_stale`, `shutting_down`, in that order) and `GET /health/live` (200 `{"live":true}`); other paths are 404 and other methods 405. It is bound at startup, so a load balancer sees 503 until the first snapshot serves, during drain, and while the node is stale. Point the load balancer's health check at it:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' http://10.0.0.5:8080/health/ready
```

The endpoint exposes nothing but readiness, uses one thread with a 2 s budget to read a request and write the reply and up to 2 s more to drain and close the connection (4 s worst case per connection), and has no authentication: bind it to an address only the load balancer's network reaches, or restrict it with a firewall.

## 14. Troubleshooting

| Symptom | Check | Action |
|---|---|---|
| No listener on the traffic port | `managed.state` and `managed.cache.last_load` in `/v1/status`; journal `cache_apply_failed`, `managed_apply` | `waiting_for_snapshot` with no cache: wait for the control plane (or check registration). A failed cached apply: mount the files it names, then SIGHUP. A NACKed first snapshot: read `last_result.errors` in `/nodes`. |
| 503 `config_stale` on every request | `managed.staleness` (`last_contact_at_ms`, `stale_at_ms`); `gatewayd_managed_connected` | Restore connectivity to the distributor; the next message clears it. To serve longer, raise or remove the set's limit and publish once the control plane is back. |
| NACK `PATH_NOT_ALLOWED` | The pointer in `last_result.errors` | Move the file under a root in `files.allowed_roots`, or add the directory to the bootstrap and restart. For a plugin socket (`/spec/plugin_servers/N/socket_path`) add `/run/gateway-plugin`. Never name the identity files or the cache directory. |
| Node `no_snapshot` (readiness 503) for minutes after a start with the control plane down, or after a NACKed first snapshot | `/health/ready`, journal `cache_apply_failed` or `managed_apply`, `systemctl status gateway-plugin` | The plugin server was not up when the cache or the first snapshot was applied. Start it, then `sudo systemctl reload gatewayd-managed`; after a halted rollout resume it first (section 5). Alert on this state lasting longer than five minutes ([Python plugins](python-plugins.md#8-managed-nodes)). |
| NACK `PLUGIN_UNAVAILABLE` or `PLUGIN_INVALID` | The pointer in `last_result.errors` (`/spec/plugin_servers/N/socket_path`, `/spec/plugins/N/plugin`); on the node `systemctl status gateway-plugin`, `ls -ld /run/gateway-plugin`, `id gateway` | The node's plugin server is down, cannot be reached by the node's user, or lacks the plugin or hook the snapshot binds. Install or repair it on the node ([Python plugins](python-plugins.md#8-managed-nodes)); restart the node when the plugin group was added after the node started; then handle the halted rollout (section 5). Both codes are permanent. |
| Node `incompatible` in `/nodes` | `missing_capabilities` | Upgrade the node's `gatewayd`; `managed_staleness` is missing on a pre-C3 node when the set has a staleness limit. |
| Rollout stays in `canary` | `/rollouts/{id}` `cohort[]`: `connected`, `on_target`, `last_result` | A disconnected cohort node holds the gate: bring it back, unflag it for future rollouts, or force-promote. |
| Every snapshot NACKed `EPOCH_STALE` after a database restore | `last_result.errors` in `/nodes`; `managed.active` epoch against the set's epoch | Section 11: fence, or clear the node's cache after confirming the restore. |
| Every snapshot NACKed `RELOAD_BUSY`, after one `PREPARE_TIMEOUT` | Journal `managed_apply` lines; `managed.state` | A first prepare that never finished: restart the node (section 8). |
| Exit 1 `CACHE_DIRECTORY_INVALID` | `ls -ld /var/lib/gateway/managed` (or the bootstrap's `cache.directory`) | `sudo chown gateway:gateway /var/lib/gateway/managed` and `sudo chmod 0700 /var/lib/gateway/managed`. For a directory outside `/var/lib/gateway`, add `ReadWritePaths=` (section 2). |
| `cache_write_failed` in the journal, `gatewayd_managed_cache_writes_total{result="error"}` rising | `managed.cache.last_write_error` in `/v1/status`; `ls -ld` of the cache directory | The cache is not being written: check ownership and mode, free space, and that the directory is writable under the unit (`ReadWritePaths=`, section 2). `io: "file too large"` means the revision does not fit the cache's 6 MiB file cap: the old `snapshot.v1` stays, and an offline restart serves it. A warning with `file: "contact.v1"` means only the last-contact time is not persisted: the limit after a restart then counts from an older time (the safe direction). |
| Exit 3 `HEALTH_ENDPOINT_UNAVAILABLE` | `ss -ltnp` on `health.address` | Free the port or change the address. |
| Node shows `held_reason` in `/nodes` | The value: `secret_revoked`, `secret_provider_missing`, `secret_unavailable` or `tls_version`; journal `snapshot_held` and `secret_open_failed` of the distributor (ids and versions, never values) | Section 14a. |
| After a restart the node binds no listener and applying its cached snapshot fails with `SECRET_MISSING` | The node's journal: `cache_apply_failed` with `error_codes` `["SECRET_MISSING"]`; `managed.cache.last_load.reason` (`apply_failed`) and `managed.state` (`waiting_for_snapshot`) in `/v1/status`. A cache apply sends no ACK or NACK, so `last_result.errors` in `/nodes` shows nothing for it | The listener uses `certificate_ref`: the node needs the bundle from the control plane (section 14a). Bring the control plane back, or serve that listener from files. |
| Snapshot NACKed `TLS_INVALID` at `/spec/listeners/N/tls/certificate_ref` | `last_result.errors` in `/nodes` | The new certificate is expired, not PEM, or does not match the key. The node keeps its old certificate. Add corrected versions of both secrets and publish again. |
| Publish answers 422 `secret_unavailable` or `secrets_too_large`, or 503 `secret_busy` | `errors[]` of the response: `SECRET_REVOKED` or `SECRET_MISSING` with the pointer of the reference | Section 14a. `secret_busy` means a change to a referenced secret was still running: retry. |

## 14a. Secrets and key rotation

Prerequisites: the `secrets` section of the control-plane configuration (a key-encryption key file, 32 random bytes, mode 0600, owned by the control-plane user; the format is in [python/control-plane/README.md](../../python/control-plane/README.md#secrets-e2a)), `gateway-control` and `gateway-distributor` restarted with it. Without the section, the secret endpoints answer 503 `secrets_not_configured`. Example units with core dumps off are in `deploy/vm/gateway-control.service` and `deploy/vm/gateway-distributor.service` of the repository; `install.sh` does not install them and the release tarball does not carry them. They assume this layout, which is only an example: the control plane is installed in a virtual environment at `/opt/zaaf-gracia/control-plane/.venv` (so the program is `/opt/zaaf-gracia/control-plane/.venv/bin/gateway-control`; the sibling package `python/distributor-core` is installed into the same environment, after the hash-checked requirements, with `pip install --no-deps --no-build-isolation -e` from the repository), both processes run as a dedicated user `gateway-control`, and the configuration file and the key files are under `/etc/gateway-control` (`config.json`, readable by that user only, mounted read-only for the unit). Change the paths and the user in the unit files to match your installation.

- **Store a certificate and key.** As an admin, `POST $API/deployment-sets/$SET/secrets` with `{"id":"edge-cert","kind":"tls_certificate","value":"<PEM text>"}` and the same for `edge-key` with kind `tls_private_key`. The answer lists the versions and the first 8 hex digits of each value's SHA-256 (not for kind `client_secret`), never the value. `kind` is checked: a certificate holds certificate blocks and nothing else, a key is one unencrypted private-key block, and both must parse. Limits: 1 MiB (1,048,576 bytes) per value, 256 secrets per set, 100 versions per secret, 64 secrets and 3 MiB in total per revision (the node's limits: a publish over them answers 422 `secrets_too_large`); `GET .../secrets` lists the newest 20 versions of each secret and a `versions_total`.
- **Use them.** In the draft, set the listener's `tls` to `{"certificate_ref":"edge-cert","private_key_ref":"edge-key"}`. Publish as usual: the revision pins the highest version of each referenced secret that is neither retired nor revoked, and a publish whose only change is a newer version is a new generation (the answer's `generation` rises and the document hash stays). Add the certificate version and the key version before publishing: a certificate and key whose newest versions were added at different times can be pinned as a mismatched pair, which the node refuses with `TLS_INVALID` (permanent, so the rollout halts).
- **Rotate a certificate.** Add a version (`POST .../secrets/edge-cert/versions`, then the key), publish the same document again. Nodes apply it without a restart and answer ACK; `GET .../nodes` shows the new generation, and the node's `/v1/status` lists the new version under `secrets`. A rollout with canary nodes soaks it like any other change. A connection that resumed a TLS session keeps the old certificate until the session ends. The node sets no session lifetime, so the TLS library's default applies (2 hours according to the OpenSSL documentation; not measured).
- **Revoke.** `POST .../secrets/edge-key/versions/1/revoke`. Revocation is final. The distributor then does not send a revision that pins that version: each affected node stays on what it runs and `GET .../nodes` shows `held_reason: "secret_revoked"`; a rollout whose target pins it is not promoted (a forced promote answers 409 `secret_revoked`), and a rollback to a revision that pins it answers 422 `secret_unavailable` with `SECRET_REVOKED` at `/secrets/<id>`. Publish a revision with a newer version to move the nodes on. Revoking does not stop a node that already serves the old key, and a TLS session that resumed with it keeps it until the session ends: after a leak, publish a revision with a new version and restart each node (a restarted node starts with no sessions and takes the newest revision as its first snapshot). A publish that references a secret that has a revoked version and no usable one answers 422 `secret_unavailable` with `SECRET_REVOKED` at the reference; one with no such secret or only retired versions gets `SECRET_MISSING`.
- **`held_reason`** values in the nodes view, and what to do:
  - `secret_revoked`: see Revoke; publish a revision with a newer version. A version the node already holds stays in use there until a new revision is sent.
  - `secret_provider_missing`: the distributor has no `secrets` section; add it and restart `gateway-control distributor`.
  - `secret_unavailable`: a stored value does not open (a wrong or missing key file, or a value that does not match its digest); check the key files listed in `secrets.keks`.
  - `tls_version`: the node's stream is not TLS 1.3. Upgrade the node, or its build is older than this release; a node of this release cannot connect to a control plane that offers only TLS 1.2, so upgrade the control plane and its TLS terminator first. Revisions without secrets are still sent to a held node.
- **Retire** (`.../retire`) only stops new publishes from pinning a version; revisions that already pin it still send it. Retirement is final too. Retiring the newest version makes the next publish pin the next older version that is neither retired nor revoked, so retire an old version, not the current one.
- **Delete** (`DELETE .../secrets/<id>`) is refused with 409 `secret_in_use` once any revision has pinned the secret, so a leaked key is revoked, not deleted, and the ciphertext of a revoked version stays in the database and its backups.
- **Rotate the key-encryption key.** `gateway-control rewrap-secrets --config FILE [--dry-run]` wraps the data key of every stored secret version and of every verifier key of a key set (section 14b) again under the active key of the `secrets` section, one statement per row; it never reads or prints a secret value.
  1. Create a new 32-byte key file (mode 0600, owned by the control-plane user), kept apart from database backups.
  2. Add it under `secrets.keks` and set `secrets.active` to it, keeping the old key listed. Restart `gateway-control serve` and `gateway-control distributor`.
  3. `gateway-control rewrap-secrets --config FILE --dry-run`, then without `--dry-run`. It prints `already under the active key`, `would rewrap` or `rewrapped`, and `failed`. The counts include the verifier keys as well as the secret versions. Exit 0 with `failed: 0` means every stored version and verifier key is under the new key; exit 1 means some version names a key that is not configured or whose wrapping does not open, and the command prints the key ids involved (never key bytes or paths): add the missing key file under that id and run it again.
  4. Run it with `--dry-run` once more: `would rewrap: 0`. This catches a version written under the old key while the run was going (a process that had not yet restarted could still have written one).
  5. Remove the old key from `secrets.keks` only when no database backup taken before step 3 has to be restorable with it, then restart both processes. After a run that changed rows the command prints: restart `gateway-control serve` and `gateway-control distributor` after the old key is removed from the config. A running process keeps the keys it started with and the values it has cached, so it needs no change while the old key is listed; a process started without the old key cannot open a cached value that is still wrapped under it.
- **Back up the key file** apart from the database: a restored database without its key holds values nobody can open, and a backup restored from before a rewrap needs the old key. The control plane checks the key file (a regular file, not a symbolic link, mode 0600 or 0400, owned by its user, 32 bytes) but not the directory around it: keep that directory writable by its user only.
- **Version numbers of a secret must never restart.** A node that holds a secret version refuses the same id and version with other content as `SECRET_REUSED`, which is permanent: the node does not accept it on a retry or after a reconnect, and the rollout halts. A database restored from an older backup can lose secret versions that nodes already applied; adding versions to it would then reuse their numbers for new content. After such a restore, do not add a version of a secret that a node may have applied until its numbers are past the highest one any node reports in `/v1/status` under `secrets`: create the secret under a new id and point the document at it, or restart the nodes (a restarted node holds no versions). Deleting a pinned secret and creating it again is refused for the same reason (`secret_in_use`).
- **A restart after a key leak needs the control plane.** A restarted node serves a listener that uses references only after the control plane has sent it the bundle again; with the control plane unreachable it keeps waiting. Plan the restart for a time when the distributor is up, or serve that listener from files.
- **Swap and core files.** Use encrypted or no swap on the control-plane, distributor and node hosts. The shipped units set `LimitCORE=0`, and the node and the control-plane processes clear their dumpable flag.

## 14b. API keys: create, rotate, revoke

Prerequisites: the `secrets` section (section 14a), a published document with `credential_sets` and an `api_key` policy, and nodes that list `api_key` and `credential_sets`.

- **Create.** As a publisher: `POST $API/deployment-sets/$SET/key-sets` (admin, once) with `{"id":"partners"}`; `POST .../key-sets/partners/consumers` with `{"id":"acme","scopes":["orders:read"]}`; `POST .../key-sets/partners/credentials` with `{"consumer":"acme","expires_at":"<RFC 3339 time>"}`. The answer holds `key` once: hand it to the client at once and do not log it. A lost key cannot be shown again: rotate.
- **Rotate.** `POST .../credentials/<id>/rotate` with `{"overlap_seconds":86400}`. The consumer keeps its id and its scopes, the new key works as soon as the node has the change, the old key until the overlap ends. Send the new key to the client during the overlap.
- **Revoke.** `POST .../credentials/<id>/revoke`. It is final. `GET .../credential-status` lists each node's acknowledged generation: the revocation is effective on a node once its `lag` is 0. A node that is cut off from the control plane keeps accepting the keys it holds until its key set is stale (`max_stale_seconds`, plus `stale_grace_seconds` under `accept_last_known`). Nothing published reaches it while it is cut off, a new posture included. If that is too long for a leaked key, stop the node or take it out of the load balancer now, and bring it back only once its `lag` is 0. A lower `max_stale_seconds` with `when_stale: reject` only shortens the window of a later partition: publish it as a precaution, not as the remedy for a node that is cut off now.
- **A node answers 503 `credentials_unavailable`.** It has no copy of the key set: it has not connected yet, it restarted while the control plane was down, or the distributor holds its stream (`held_reason: "credentials_pending"` in the nodes view). Check `GET .../nodes` and the distributor log. Routes without an `api_key` policy are not affected.
- **A node answers 503 `credentials_stale`.** The control plane has not confirmed the set for longer than `max_stale_seconds`. Restore the connection; with `accept_last_known` the node accepts what it holds for `stale_grace_seconds` more, then answers 503.
- **Alert before it happens.** Each node exports `gatewayd_credential_set_age_seconds{key_set}`, the seconds since the control plane last sent or confirmed the set (a confirmation arrives about every 10 s while the database answers). Alert when it passes about half of the key set's `max_stale_seconds` (for example `gatewayd_credential_set_age_seconds > 450` for the default 900), well before the bound routes answer 503. Also watch `gatewayd_credential_set_apply_total{result="nack"}` and `gatewayd_credential_delta_total{result="nack"}` (a node that refuses what it is sent; the code is in the `credential_set_rejected` event and the nodes view), a rising `gatewayd_credential_stale_accepts_total` (keys accepted on a stale set under `accept_last_known`), any `credential_resurrected` event (a restored database lists a key this node saw revoked), and `credential_key_sets_full` (OPERATIONS, API keys).
- **Stop using a key set.** The distributor sends a key set to a node, revocations included, while the node's desired revision or the newest published revision declares it. During a canary rollout of a revision that no longer declares the set, the nodes outside the cohort keep their desired revision, the baseline, and keep receiving the set. Once neither revision declares it for a node (for example after the rollout is promoted), the distributor stops sending it and the node drops its copy. A node that still runs an older revision which uses the key set, because it has not applied its desired revision, is bounded by `max_stale_seconds`, so it fails closed: it answers 503 `credentials_stale` once the limit passes (or accepts what it holds for `stale_grace_seconds` more under `accept_last_known`) and does not keep serving old keys indefinitely. Publish the revision that stops using a key set only after the routes no longer need it. Delete the key set only after that rollout is finished: the control plane answers 409 `key_set_in_use` while the newest published revision, or the baseline of an open rollout (`canary`, `blocked` or `halted`), declares it.
- **Rotate the verifier key.** `POST .../key-sets/partners/verifier-keys/rotate` (admin) adds a version used for new keys; keys made under the old version keep working. Retire the old version (`.../verifier-keys/1/retire`) only when its keys have expired or been revoked; the control plane refuses with 409 `verifier_key_in_use` while an active key still verifies under it.
- **A verifier key leaked (a database dump together with the key-encryption key, or the key file itself).** Anyone who holds the verifier key can make keys that verify. In this order: (1) rotate the verifier key (above), so new keys use a new version; (2) retire the old version with `POST .../verifier-keys/1/retire?force=true` (admin): in one change the control plane revokes every active key that verifies under it and retires the version, so a node never holds the revocations without the retirement; (3) issue new keys to the clients that lost theirs (`POST .../credentials`), which now verify under the new version; (4) rotate the key-encryption key (section 14a) if it leaked too, and re-wrap with `gateway-control rewrap-secrets`; (5) check `GET .../credential-status`: each node's `lag` is 0 once it refuses the old keys. A node that is cut off keeps the old state until its key set is stale (see Revoke).
- **A stream that is already running.** Authentication is checked at the start of every request. A request admitted before a revocation keeps running: SSE, WebSocket and gRPC streams started with a key that is revoked later continue until they end or reach the idle and generation-drain limits. To cut them now, drain or restart the node. `expires_at` plus the client's own reconnect is the only other bound.
- **Back up the key-encryption key.** The database backup holds the verifier keys encrypted; the key-encryption key is not in it and is kept separately (a second copy somewhere else than the database host). Without it the verifier keys cannot be opened: the distributor then sends no API key set (`held_reason: "secret_provider_missing"`), every keyed route answers 503, and every key must be issued again after a new verifier key is made.
- **Key-encryption key rotation** now rewraps the verifier keys as well as the secrets (`gateway-control rewrap-secrets`); the counts it prints include both.
- **Restore from a database backup.** Key set generations restart from the backup. Nodes that applied a later generation refuse the older set (`GENERATION_CONFLICT`) until the fence is raised: follow section 11 (fence after a restore), then the distributor sends full sets again. Then revoke again every key that was revoked after the backup was taken: the restored database lists those keys as active. Find them in the audit log of a surviving replica or in your own records: revoke each key of a `credential.revoke` entry again with `POST .../credentials/<id>/revoke`, and repeat each forced retirement (a `verifier_key.rotate` entry with `revoked_credentials` above 0) with `POST .../verifier-keys/<n>/retire?force=true`. A node that saw a revocation keeps refusing that key (`credential_resurrected` in its log), but a node that did not see it (it was offline then) or a node added later accepts the key until it is revoked again.

## 14c. Client certificates: register, rotate, revoke

Prerequisites: nodes that list `client_cert_sets` (check `GET .../nodes`; a node without it is never sent a client-certificate key set and shows a revision that needs it as `incompatible`), a published document whose listener has `client_auth` and a `client_cert` policy with `credential_set`, and a key set of kind `client_cert`. No `secrets` section is needed: these key sets hold no secret.

- **Create the key set.** As an admin, `POST $API/deployment-sets/$SET/key-sets` with `{"id":"partners","kind":"client_cert"}` (the kind cannot be changed later). Create consumers as in 14b (`POST .../key-sets/partners/consumers`). Publish the document that declares `{"id":"partners","kind":"client_cert"}` under `credential_sets` and binds the policy; it needs no mappings.
- **Register a leaf.** As a publisher, `POST .../key-sets/partners/cert-credentials` with `{"consumer":"acme","match_kind":"san_uri","match_value":"spiffe://acme/orders","expires_at":"<RFC 3339 time>"}` (or `san_dns`, or `spki_sha256` with the 64-character key hash). The answer holds the entry id. The node admits the certificate within seconds; no revision is published and nothing restarts. `GET .../cert-credentials` lists the entries.
- **Rotate a leaf.** Register the new leaf (a new URI or key hash, or the same name with a new key), roll the client over, then remove the old entry with `POST .../cert-credentials/<id>/revoke`. Both are admitted until the old one is removed. Removing an entry makes that certificate `unmapped` (401).
- **Revoke a certificate that leaked.** `POST .../key-sets/partners/cert-revocations` with `{"kind":"cert_sha256","value":"<hash of the DER certificate>","until":"<the certificate's notAfter>"}`, or `{"kind":"spki_sha256","value":"<hash of the key>","until":"<a time after which no certificate of that key can still be valid>"}` to refuse a renewed certificate of the same key too. It works whether or not the leaf was registered. `until` is at least one minute and at most 1,830 days ahead; posting again with a later time extends it, an earlier time changes nothing, and it is never deleted. `GET .../credential-status` shows each node's acknowledged generation: the revocation is effective on a node once its `lag` is 0. The next request on an open connection is refused with `auth_reason` `revoked`. If the set is full the answer is 409 `credential_set_full`: remove the registered entry by id first (that is never refused), then free room and post the revocation (removing an entry frees bytes, not its row: when the row limit binds, only rows that lapse free room). A certificate valid for more than 1,830 days from now cannot be revoked until its `notAfter` in one request (422 `until_range`): post it with the latest time allowed and post it again, with a later `until`, before it lapses. Keep the full hash (or the certificate) of every revocation you post: the audit trail holds only 16 characters, and a restore needs the whole value (below).
- **A node answers 503 `credentials_unavailable` or `credentials_stale`.** The same causes and the same checks as for API keys (14b). After a restart with the control plane down a node knows no registered certificate until the set arrives; the revoked fingerprints it remembers are applied with the set.
- **Rolling a node back.** A node of a version without client certificate sets sets aside a `credentials.v1` that holds certificate records, so it also forgets the API key revocations it remembered. It also cannot load a cached document that uses `credential_set` (`UNKNOWN_FIELD`), is shown `incompatible` and is sent nothing, so it serves nothing until a revision it understands is published. Do not roll back below this version once client certificate sets have been sent; if it cannot be avoided, revoke again the API keys that matter after the rollback and check section 11 for the fence.
- **Restore from a database backup.** The restored database lists the entries and revocations as of the backup, and the audit trail cannot rebuild a revocation (it holds only the first 16 characters of a hash). Follow section 11 first: raise the fence, so the nodes take the restored history. Then (1) remove again, with `POST .../cert-credentials/<id>/revoke`, every entry removed after the backup (the restored database lists them as active; the restored audit trail no longer holds those rows, so take the entry ids from the audit log of a surviving replica or from your own records); (2) post again every certificate or key revocation made after the backup, from your own records of the full hashes or the certificates; (3) register again every entry registered after the backup (the restored database does not know it, so its certificate is refused as `unmapped` until then). If a record is missing, the full hashes are in the `cert:<hash>` and `spki:<hash>` items of the `credentials.v1` file in the cache directory of a node that was running before the restore (read it as root). A node that saw a revocation keeps refusing it from its fence until its `until`, but a node that did not see it, a node added later, or one whose `credentials.v1` was deleted (section 10) admits the certificate again, under its restored registration, until the revocation is posted again.
- **Audit.** `cert_credential.create`, `cert_credential.revoke` and `cert_revocation.create` name the entry id, the consumer, the match kind, the expiry and the first 16 characters of a hash; a URI or DNS name and a whole hash are never written.

## 14d. Opaque tokens: configure, rotate the client secret, read the answers

Prerequisites: the `secrets` section (section 14a); nodes that list `introspection` (managed nodes only: a standalone node refuses the policy with `CAPABILITY_UNAVAILABLE`, and a managed node without the name is shown `incompatible` with a document that needs it and is sent nothing); an identity provider with an RFC 7662 introspection endpoint and a client of its own for the gateway. The full list of settings and limits is in [OPERATIONS.md](../OPERATIONS.md#token-introspection-and-jwt-token-profiles-e2c).

- **Store the client secret.** As an admin, `POST $API/deployment-sets/$SET/secrets` with `{"id":"idp-secret","kind":"client_secret","value":"<the provider's client secret>"}`. The secret is the value the provider generated for the gateway's client (or a token it issued), never one a person chose: the control plane refuses a value shorter than 16 bytes or with a byte outside visible ASCII and space (422 `secret_invalid`; a trailing newline from a copy is the usual cause). The answer shows no digest prefix for this kind and never the value.
- **Configure the policy.** In the draft add a policy and bind it to a route, with an `authorization` policy on the route, or `allow_any_authenticated: true` in the introspection policy (`MISSING_DEPENDENCY` otherwise). A minimal policy: `{"id":"opaque","kind":"introspection","endpoint":"https://idp.example.org/oauth2/introspect","issuer":"https://idp.example.org","audience":"orders","client_auth":{"type":"client_secret_basic","client_id":"gateway","client_secret_ref":"idp-secret"},"identity":{}}`. For a provider that issues a bearer token for this call, use `{"type":"bearer","token_ref":"idp-token"}` with a secret of the same kind; the token must be visible ASCII with no space, or the node refuses the snapshot with `INVALID_VALUE` at the `client_auth` pointer. Add `ca_file` (a path under the node's `files.allowed_roots`) when the endpoint's certificate is not from the system trust store; it replaces the store for this endpoint. Add `required_claims` when the provider marks the kind of a token in a member of its own, so an ID token is refused. A route binds at most one bearer policy: a `jwt` or an `introspection`, not both (`CONFLICTING_POLICIES`). Validate (`POST .../draft/validate`, section 15) and publish (section 4). A publish is refused with 422 `admin_audience_reuse` when the issuer and audience are those of the control plane's own sign-in, and with 422 `secret_unavailable` when the secret is missing or revoked.
- **Rotate the client secret.** The provider must accept the new secret before the node sends it: create the new secret at the provider, then `POST .../secrets/idp-secret/versions` with `{"value":"<new secret>"}`, then publish the same document again. A publish whose only change is a newer version is a new generation, so nodes apply it without a restart and `GET .../nodes` shows the generation. Each generation builds its own HTTPS client from its bundle, so the new secret is used by calls started after that generation is applied; a call already running keeps the credential it began with. Retire the old version (`.../versions/1/retire`) once nodes run the new one: a publish pins the highest version that is not retired or revoked anyway, so this is tidiness, and it keeps the old version from being pinned again if the newest one is later revoked or retired. Delete the old secret at the provider once every node you care about shows the new generation. If the old secret leaked, revoke the version (`.../versions/1/revoke`, final) instead and publish a revision with a newer one. Answers that are already cached stay until their own expiry, whichever secret produced them.
- **What a client sees, and what it means.**
  - 401 `unauthorized` with `WWW-Authenticate: Bearer error="invalid_token"`: no bearer credential was presented (`auth_reason` `missing`), the token is malformed (refused before any call, `malformed`) or the endpoint did not vouch for it (`inactive`), including an answer for another issuer or audience, a missing `required_claims` member, or a subject that cannot be read.
  - 429 `rate_limited` with `Retry-After`, `auth_reason` `limited`: the client's miss limit (`miss_limit_per_ip` a minute) is used up; no call was made. It is counted apart from a route's `local_rate_limit`.
  - 503 `introspection_unavailable`: the endpoint gave no usable answer, or was not asked. Fail closed: a refused connection, a failed name lookup or TLS handshake, a timeout (`timeout_ms`), a redirect, a non-200 answer, a body that is not JSON or is over 64 KiB. An answer already in the cache is still honoured until it expires, also during an outage; a token that is not cached gets this 503. The endpoint is not a readiness dependency.
  - 503 `introspection_unavailable` with metric outcome `overloaded`: `max_in_flight` calls of this policy were already running. There is no queue; the request is refused at once and no call is made. It is a sign that the endpoint is slow or stalled, or that the limit is low for the number of new tokens. A call keeps its place until it ends (at most `timeout_ms`), also after the request that started it was answered.
  - 504 `deadline_exceeded` (`deadline_exceeded` true in the access log, `policy` null because the request was never authenticated): the route's total deadline passed while the request waited for a call. The call goes on and, if it produces an answer that can be cached, later requests for that token are served from the cache. If the route's total deadline is shorter than `timeout_ms`, an endpoint slower than the deadline shows as 504 here and not in the introspection metrics.
- **Where to look.** Metrics, per `policy`: `gatewayd_introspection_requests_total{outcome}` (`hit`, `active`, `inactive`, `unreadable`, `unavailable`, `overloaded`, `rate_limited`, `malformed`, `missing`, `coalesced`), `gatewayd_introspection_duration_seconds` (only calls whose leading request still waited, so a slow endpoint reads low) and `gatewayd_introspection_cache_entries`; `gatewayd_auth_rejections_total{route,reason}` for `malformed`, `inactive` and `limited`; `gatewayd_auth_total{policy,method="introspection",outcome}`, where `outcome="unavailable"` counts the 503. Access log fields: `policy` (the decision of the route's policies, such as `allowed`, `auth_rejected` or `unavailable`, not a policy id), `auth_method`, `consumer_id`, `auth_reason` and `deadline_exceeded`. The node's journal has the event `introspection_unavailable` (warn, `policy_id` and a closed `reason`: `dns`, `connect`, `tls`, `timeout`, `redirect`, `status`, `content_type`, `too_large`, `io`, `response`, `overloaded`, `panic` or `unbound`), written at most once per 10 s per policy: read the reason to tell a certificate or name problem from a slow endpoint. Neither the token nor the client secret is written to any of these.
- **Revocation and cache bounds.** A token revoked at the provider is still accepted for at most `cache_ttl_seconds` (at most 300 s) on a node that cached its active answer, also during an endpoint outage; lower `cache_ttl_seconds` (`0` keeps no active answer, so every request without a call in flight asks the provider) when that is too long. A reload keeps the cache of a policy whose settings are unchanged and starts a changed one with an empty cache (`state_reset`, `kind` `introspection`).

## 15. curl reference

Node-local (on the node):

```bash
curl --unix-socket /run/gateway/admin.sock http://gatewayd/health/ready
curl --unix-socket /run/gateway/admin.sock http://gatewayd/v1/status | jq .managed
curl http://10.0.0.5:8080/health/ready          # health.address
curl http://10.0.0.5:8080/health/live
curl -s http://127.0.0.1:9090/metrics | grep -E '^gatewayd_(managed|listener_certificate)'
```

Admin API (the role needed is in brackets; the examples use `API`, `TOKEN`, `SET`, `ROLLOUT` and `auth` from section 1):

```bash
# Sets and drafts
curl -sS "${auth[@]}" "$API/deployment-sets/$SET"                                            # viewer: generation, draft_version
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/draft"                                      # editor: version, document, validation
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/draft/validate"                     # editor
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/policy"                                     # viewer
curl -sS "${auth[@]}" -X PUT "$API/deployment-sets/$SET/policy" -H 'If-Match: "3"' \
  -H 'Content-Type: application/json' -d '{"canary_soak_seconds": 300, "max_stale_seconds": null}'  # admin

# Nodes
curl -sS "${auth[@]}" -X POST "$API/node-identities" -H 'Content-Type: application/json' \
  -d '{"node_id": "edge-2", "set_id": "'"$SET"'", "canary": false}'                        # global admin
curl -sS "${auth[@]}" -X PUT "$API/node-identities/edge-2" -H 'Content-Type: application/json' \
  -d '{"set_id": "'"$SET"'", "description": null, "canary": true}'                          # admin
curl -sS "${auth[@]}" "$API/node-identities?set_id=$SET&limit=100"                          # admin
curl -sS "${auth[@]}" "$API/node-identities/edge-2"                                         # admin
curl -sS "${auth[@]}" -X DELETE "$API/node-identities/edge-2"                               # admin
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/nodes"                                     # viewer

# Publish and rollouts
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/publish" -H 'If-Match: "12"' \
  -H 'Content-Type: application/json' -d '{"draft_version": 31}'                            # publisher
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/publish" -H 'If-Match: "12"' \
  -H 'Content-Type: application/json' -d '{"draft_version": 31, "rollout": {"mode": "immediate"}}'  # admin
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/revisions"                                 # viewer
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts?limit=50"                         # viewer
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts/$ROLLOUT"                         # viewer
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollouts/$ROLLOUT/halt" -H 'If-Match: "1"'     # publisher
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollouts/$ROLLOUT/promote" -H 'If-Match: "2"'  # admin

# Rollback (admin: it skips the canary); the second form also resets the draft
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollback" -H 'If-Match: "13"' \
  -H 'Content-Type: application/json' -d '{"generation": 12}'                              # admin
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollback" -H 'If-Match: "13"' \
  -H 'Content-Type: application/json' -d '{"generation": 12, "reset_draft": true, "draft_version": 31}'  # admin

# Fence after a database restore
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/fence"                             # admin
```
