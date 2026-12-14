# Runbook: roll back ZAAF Gracia on a VM

A rollback switches the binary only. The config in `/etc/gateway` is shared by all releases, so roll back a config change separately (restore your previous `gateway.json`, then `sudo systemctl reload gatewayd`).

1. List releases: `ls /opt/zaaf-gracia/releases/` and the active one: `readlink /opt/zaaf-gracia/current`.
2. Check the config against the older binary: `sudo -u gateway /opt/zaaf-gracia/releases/<old>/gatewayd check --config /etc/gateway/gateway.json` (as `gateway`: other users cannot read `/etc/gateway`, and `check` then exits 3). A config that uses features added after `<old>` fails here; restore an older config first.
3. Switch and restart:
   ```bash
   sudo ln -sfn /opt/zaaf-gracia/releases/<old> /opt/zaaf-gracia/current.new
   sudo mv -T /opt/zaaf-gracia/current.new /opt/zaaf-gracia/current
   sudo systemctl restart gatewayd
   ```
4. Verify: `systemctl is-active gatewayd` and `sudo -u gateway /opt/zaaf-gracia/current/gatewayd status --socket /run/gateway/admin.sock --output json` shows `<old>` as `version`. The restart takes about 55 s even when idle. A `systemctl reload` never switches the binary, so a symlink flip needs the restart.

A published release is never re-tagged. A broken release is fixed by a new patch release (for example v0.1.1), and operators roll back with this runbook until it is available.
