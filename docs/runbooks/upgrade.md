# Runbook: upgrade ZAAF Gracia on a VM

1. Read the release notes for the new version; check "Breaking changes" and "Known limitations".
2. Download and verify the new tarball (see `vm.md`, Install steps 1–2).
3. Validate your current config with the new binary before switching:
   ```bash
   tar -xzf zaaf-gracia-<new>-linux-<arch>.tar.gz
   sudo -u gateway ./zaaf-gracia-<new>-linux-<arch>/bin/gatewayd check --config /etc/gateway/gateway.json
   ```
   Run it as `gateway` (`/etc/gateway` is 0750 `root:gateway`; as another user the read fails and `check` exits 3), so the extracted directory must be readable by `gateway`. If it is not (for example under a private home directory), extract the tarball under `/tmp` instead. Exit 0 is required. Exit 1 lists the problems; fix the config first. `install.sh` repeats this check with the new binary before it switches `current`, so a rejected config stops the upgrade and leaves the running release in place.
4. Install: `sudo ./zaaf-gracia-<new>-linux-<arch>/deploy/vm/install.sh`. It adds `/opt/zaaf-gracia/releases/<new>`, checks the config, switches `current`, keeps the old release and your config, and restarts the service. A restart takes about 55 s even when idle (the gateway always waits its 55 s grace period, 60 s at most), drains in-flight requests, and closes idle keep-alive connections. Plan a window, or run two nodes behind a load balancer and upgrade one at a time. `systemctl reload` is not an upgrade: it re-reads the config only, never the binary.
5. Verify: `systemctl is-active gatewayd`, one new `{"event":"ready"}` line in `journalctl -u gatewayd`, `curl -s http://127.0.0.1:9090/metrics | grep gatewayd_build_info` (or your configured `telemetry.metrics_address`) shows the new version, and `sudo -u gateway /opt/zaaf-gracia/current/gatewayd status --socket /run/gateway/admin.sock --output json` shows it as `version`.
6. If anything is wrong, follow `rollback.md`.

Old releases stay under `/opt/zaaf-gracia/releases/`. Remove ones you no longer need with `sudo rm -rf /opt/zaaf-gracia/releases/<old>` (never the one `current` points to).
