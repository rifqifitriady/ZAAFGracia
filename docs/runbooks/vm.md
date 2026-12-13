# Runbook: install ZAAF Gracia on a VM

Supported: Ubuntu 24.04 LTS (OpenSSL 3, glibc 2.39), amd64 or arm64, with systemd. Older glibc: use the container image (`deploy/Dockerfile.gatewayd`).

## Install

1. Download `zaaf-gracia-<version>-linux-<arch>.tar.gz` and `SHA256SUMS` from the GitHub release.
2. Verify: `sha256sum --check --ignore-missing SHA256SUMS`. Optionally verify provenance: `gh attestation verify zaaf-gracia-<version>-linux-<arch>.tar.gz --repo rifqifitriady/ZAAFGracia`.
3. Extract and install as root:
   ```bash
   tar -xzf zaaf-gracia-<version>-linux-<arch>.tar.gz
   sudo ./zaaf-gracia-<version>-linux-<arch>/deploy/vm/install.sh
   ```
4. Check: `systemctl status gatewayd` shows `active (running)`; `journalctl -u gatewayd` has one `{"event":"ready"}` line.

`install.sh` is idempotent. It creates the system user and group `gateway` (no login), installs the binary to `/opt/zaaf-gracia/releases/<version>/gatewayd` and points `/opt/zaaf-gracia/current` at it, creates `/etc/gateway` (0750 `root:gateway`) and `/var/lib/gateway`, seeds `/etc/gateway/gateway.json` (0640) from `examples/standalone/gateway-minimal.json` only if it does not exist, runs `gatewayd check`, installs `/etc/systemd/system/gatewayd.service`, enables it and restarts it. `--no-start` skips the restart.

## Configure

- Edit `/etc/gateway/gateway.json` (keep owner `root:gateway`, mode 0640), then `sudo systemctl reload gatewayd`. A rejected config leaves the running one in place; `systemctl reload` reports the failure and `journalctl -u gatewayd` shows the problems.
- Listener, `admin.socket_path` or `telemetry.metrics_address` changes need `sudo systemctl restart gatewayd` (`RESTART_REQUIRED`).
- Use absolute paths for `tls.certificate_file`, `tls.private_key_file`, `tls.ca_file` and `plugin_root` (the unit runs with working directory `/`). Lua bundles shipped in the tarball are at `/opt/zaaf-gracia/current/plugins/lua`.
- Keep `admin.socket_path` at `/run/gateway/admin.sock`: the unit creates `/run/gateway` (0750 `gateway:gateway`) and `ExecReload` uses that path.
- Ports below 1024 need a capability. Add a drop-in with `sudo systemctl edit gatewayd`:
  ```ini
  [Service]
  CapabilityBoundingSet=CAP_NET_BIND_SERVICE
  AmbientCapabilities=CAP_NET_BIND_SERVICE
  ```

## Operate

- Status: `sudo -u gateway /opt/zaaf-gracia/current/gatewayd status --socket /run/gateway/admin.sock` (members of group `gateway` may run it; exit 3 means unreachable or no permission).
- Metrics: `curl http://127.0.0.1:9090/metrics` (loopback by default).
- Logs: `journalctl -u gatewayd`. Access log lines include `client_ip`, which is personal data: set journald retention to your policy.
- Stop: `systemctl stop` sends SIGTERM; in-flight requests drain for up to 60 s, and systemd kills after 75 s.

## Remove

`sudo ./deploy/vm/uninstall.sh` removes the unit and `/opt/zaaf-gracia` but keeps `/etc/gateway`, `/var/lib/gateway` and the `gateway` user. `--purge` removes those too.
