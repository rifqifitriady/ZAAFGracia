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
if systemctl list-unit-files gateway-plugin.service >/dev/null 2>&1; then
  systemctl disable --now gateway-plugin.service || true
fi
rm -f /etc/systemd/system/gatewayd.service /etc/systemd/system/gateway-plugin.service
rm -f /etc/systemd/system/gatewayd.service.d/python-plugins.conf
rmdir /etc/systemd/system/gatewayd.service.d 2>/dev/null || true
systemctl daemon-reload
rm -rf /opt/zaaf-gracia

if [[ $purge -eq 1 ]]; then
  # The gatewayd.service.d directory is not removed here: the rmdir above took out what the installer put there and
  # leaves a drop-in the operator added. The network drop-in of the plugin unit is operator configuration, removed now.
  rm -rf /etc/gateway /var/lib/gateway /etc/gateway-plugin /etc/systemd/system/gateway-plugin.service.d
  systemctl daemon-reload
  if getent passwd gateway >/dev/null; then userdel gateway; fi
  if getent group gateway >/dev/null; then groupdel gateway; fi
  if getent passwd gateway-plugin >/dev/null; then userdel gateway-plugin; fi
  if getent group gateway-plugin >/dev/null; then groupdel gateway-plugin; fi
  echo "removed zaaf-gracia, its configuration, state and service users"
else
  echo "removed zaaf-gracia; kept /etc/gateway, /etc/gateway-plugin, /var/lib/gateway and the service users"
fi
