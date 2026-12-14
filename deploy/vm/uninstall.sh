#!/usr/bin/env bash
# Removes ZAAF Gracia. Keeps configuration, state and the service user unless
# --purge is given. Usage: sudo ./deploy/vm/uninstall.sh [--purge]
set -euo pipefail

purge=0
for arg in "$@"; do
  case "$arg" in
    --purge) purge=1 ;;
    -h | --help)
      echo "usage: $0 [--purge]"
      exit 0
      ;;
    *)
      echo "unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  echo "uninstall.sh must run as root" >&2
  exit 2
fi

if systemctl list-unit-files gatewayd.service >/dev/null 2>&1; then
  systemctl disable --now gatewayd.service || true
fi
rm -f /etc/systemd/system/gatewayd.service
systemctl daemon-reload
rm -rf /opt/zaaf-gracia

if [[ $purge -eq 1 ]]; then
  rm -rf /etc/gateway /var/lib/gateway /etc/systemd/system/gatewayd.service.d
  systemctl daemon-reload
  if getent passwd gateway >/dev/null; then userdel gateway; fi
  if getent group gateway >/dev/null; then groupdel gateway; fi
  echo "removed zaaf-gracia, its configuration, state and service user"
else
  echo "removed zaaf-gracia; kept /etc/gateway, /var/lib/gateway and the gateway user"
fi
