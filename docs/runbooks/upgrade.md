# Runbook: upgrade ZAAF Gracia on a VM

1. Read the release notes for the new version; check "Breaking changes" and "Known limitations".
2. Download and verify the new tarball (see `vm.md`, Install steps 1–2).
3. Validate your current config with the new binary before switching:
   ```bash
   tar -xzf zaaf-gracia-<new>-linux-<arch>.tar.gz
   ./zaaf-gracia-<new>-linux-<arch>/bin/gatewayd check --config /etc/gateway/gateway.json
   ```
   Exit 0 is required. Exit 1 lists the problems; fix the config first.
4. Install: `sudo ./zaaf-gracia-<new>-linux-<arch>/deploy/vm/install.sh`. It adds `/opt/zaaf-gracia/releases/<new>`, switches `current`, keeps the old release and your config, and restarts the service. A restart drops idle keep-alive connections and drains in-flight requests for up to 60 s.
5. Verify: `systemctl is-active gatewayd`, one new `{"event":"ready"}` line in `journalctl -u gatewayd`, and `gatewayd status` reports the new version.
6. If anything is wrong, follow `rollback.md`.

Old releases stay under `/opt/zaaf-gracia/releases/`. Remove ones you no longer need with `sudo rm -rf /opt/zaaf-gracia/releases/<old>` (never the one `current` points to).
