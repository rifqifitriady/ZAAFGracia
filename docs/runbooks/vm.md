# Runbook: install ZAAF Gracia on a VM

Supported: Ubuntu 24.04 LTS (OpenSSL 3, glibc 2.39), amd64 or arm64, with systemd. Older glibc: use the container image (`deploy/Dockerfile.gatewayd`).

## Install

1. Download `zaaf-gracia-<version>-linux-<arch>.tar.gz` and `SHA256SUMS` from the GitHub release.
2. Verify the checksum. Put the tarball and `SHA256SUMS` in the same directory and run `sha256sum --check --ignore-missing SHA256SUMS`; it must print `zaaf-gracia-<version>-linux-<arch>.tar.gz: OK` (an SBOM `.cdx.json` is listed in the same file and is checked the same way). The checksums prove the download is intact. They are published next to the tarball, so they do not prove who built it. SHA-256 checksums and the SBOMs are published with every release. A build-provenance attestation is added only when the repository is public; if the release has one, also run `gh attestation verify zaaf-gracia-<version>-linux-<arch>.tar.gz --repo rifqifitriady/ZAAFGracia`.
3. Extract and install as root:
   ```bash
   tar -xzf zaaf-gracia-<version>-linux-<arch>.tar.gz
   sudo ./zaaf-gracia-<version>-linux-<arch>/deploy/vm/install.sh
   ```
4. Check: `systemctl status gatewayd` shows `active (running)`; `journalctl -u gatewayd` has one `{"event":"ready"}` line. The unit is `Type=notify`: systemd marks it active only after that line, so a start that never reaches it fails after 60 s.

`install.sh` is idempotent. It creates the system user and group `gateway` (no login), installs the binary to `/opt/zaaf-gracia/releases/<version>/gatewayd` and points `/opt/zaaf-gracia/current` at it, creates `/etc/gateway` (0750 `root:gateway`) and `/var/lib/gateway`, seeds `/etc/gateway/gateway.json` (0640) from `examples/standalone/gateway-minimal.json` only if it does not exist, runs `gatewayd check` with the new binary as user `gateway` and only then switches `current` (a failed check stops the installer and leaves `current` and the running service untouched), installs `/etc/systemd/system/gatewayd.service`, enables it and restarts it. Running it again with the same release changes no files but still restarts the service (about 55 s of draining); `--no-start` skips the restart. On a managed node (`gatewayd-managed.service`, see [managed.md](managed.md#2-install-a-managed-node)) use `--managed`, or just rerun the installer once the managed unit exists: it then leaves `gatewayd.service` alone, does not seed `gateway.json` and refreshes the managed unit instead.

## Configure

- Edit `/etc/gateway/gateway.json` (keep owner `root:gateway`, mode 0640), then `sudo systemctl reload gatewayd`. The unit runs `gatewayd reload --socket /run/gateway/admin.sock`, which applies the file atomically without dropping connections; requests already running finish on the old generation. Of the retired generations still in use, the newest three are kept without a limit; only older ones get a 60 s drain deadline (see "Retention and drain" in the README). A rejected config (invalid, or a restart-only change) leaves the running one in place and `systemctl reload` fails with only a generic "control process exited" message. The problem codes and JSON pointers are in the journal: `journalctl -u gatewayd -n 20`. To see them directly, run `sudo -u gateway /opt/zaaf-gracia/current/gatewayd reload --socket /run/gateway/admin.sock` (exit 1 means rejected). `sudo kill -HUP $(systemctl show -p MainPID --value gatewayd)` triggers the same reload without a report.
- A reload keeps the rate-limit buckets, JWKS caches and Lua executor of every policy and plugin chain that did not change; a changed one starts fresh and logs a `state_reset` event (see "State carried over" in the README). Validate a candidate first with `sudo -u gateway /opt/zaaf-gracia/current/gatewayd check --config FILE` (run it as `gateway`: `/etc/gateway` is not readable by other users, and `check` then exits 3; the candidate file must be readable by `gateway` too).
- Listener, `admin.socket_path` or `telemetry.metrics_address` changes, and certificate or key rotation, need `sudo systemctl restart gatewayd` (a reload answers `RESTART_REQUIRED`). A restart takes about 55 s even when idle (see Stop below).
- Use absolute paths for `tls.certificate_file`, `tls.private_key_file`, `tls.ca_file` and `plugin_root` (the unit runs with working directory `/`). Lua bundles shipped in the tarball are at `/opt/zaaf-gracia/current/plugins/lua`.
- Keep `admin.socket_path` at `/run/gateway/admin.sock`: the unit creates `/run/gateway` (`RuntimeDirectory`, 0750 `gateway:gateway`) and `ExecReload` uses that path. The gateway creates the socket with mode 0660, group `gateway`; anyone in that group can read status and trigger reloads, so add only trusted operators.
- Optional Python plugins: install with `--with-python-plugins` and follow [python-plugins.md](python-plugins.md). The plugin server is a separate unit (`gateway-plugin.service`, user `gateway-plugin`); the `gatewayd` process does not start it and a failure of it does not stop `gatewayd`. Separately, running `install.sh` again with the same `VERSION` now exits 4 when the plugin tree of the release changed, also on a host without Python plugins; bump `VERSION` (or remove the release directory) instead.
- Ports below 1024 need a capability. Add a drop-in with `sudo systemctl edit gatewayd`:
  ```ini
  [Service]
  CapabilityBoundingSet=CAP_NET_BIND_SERVICE
  AmbientCapabilities=CAP_NET_BIND_SERVICE
  ```

## Operate

- Status: `sudo -u gateway /opt/zaaf-gracia/current/gatewayd status --socket /run/gateway/admin.sock` (members of group `gateway` may run it; exit 3 means unreachable or no permission). It prints the generation, readiness, the config SHA-256 and the last reload; add `--output json` for the version and the full status. `curl --unix-socket /run/gateway/admin.sock http://gatewayd/health/ready` answers 200 when ready and 503 with `reasons` otherwise.
- Metrics: `curl http://127.0.0.1:9090/metrics` (Prometheus text, no authentication; `telemetry.metrics_address` is loopback in the shipped examples). A non-loopback address logs `METRICS_EXPOSED`; if you expose it, restrict it with a firewall. A busy port stops the start with `METRICS_UNAVAILABLE` (exit 3).
- Logs: `journalctl -u gatewayd` holds stderr: one JSON access-log line per request (schema 1) plus event lines (`starting`, `ready`, `reload`, `generation_drained`). `telemetry.log_level` (`error`, `warn`, `info`, `debug`) selects which requests are logged; a reload applies a new level. Access log lines include `client_ip`, which is personal data: set journald retention to your policy.
- Stop: `systemctl stop` sends SIGTERM. The gateway reports not ready, then always waits the full 55 s grace period (60 s at most), even when idle; systemd kills after 75 s. SIGINT stops at once without draining.

## Managed configuration (console)

`install.sh` does not create a separate directory for a console-managed config. A deployment where the local console writes the live file (console plan U3) can use `/etc/gateway/managed/` (mode 2750, owned by the console user, group `gateway`), put `gateway.json` there (0640, console user and group `gateway`), point `ExecStartPre` and `ExecStart` at it with a drop-in (`sudo systemctl edit gatewayd`) and add the console user to group `gateway` (it then reaches `/etc/gateway` and the admin socket). This is documented, not packaged; the installer option is a follow-up.

## Remove

`sudo ./deploy/vm/uninstall.sh` removes the unit and `/opt/zaaf-gracia` but keeps `/etc/gateway`, `/var/lib/gateway` and the `gateway` user. `--purge` removes those too.
