#!/usr/bin/env bash
# Wake Minibox only (the thin client that suspends). Do not wake other hosts.
set -euo pipefail
MAC="${MARVINOS_MINIBOX_MAC:-98:90:96:d7:e4:82}"
IFACE="${MARVINOS_WOL_IFACE:-enp0s31f6}"
BROADCAST="${MARVINOS_WOL_BCAST:-10.9.0.255}"
echo "Sending WoL magic packet to Minibox ${MAC} via ${IFACE} (bcast ${BROADCAST})"
if command -v wakeonlan >/dev/null 2>&1; then
  wakeonlan -i "${BROADCAST}" "${MAC}"
elif command -v etherwake >/dev/null 2>&1; then
  sudo etherwake -i "${IFACE}" "${MAC}"
else
  # Pure-python magic packet (UDP 9)
  python3 - "$MAC" "$BROADCAST" <<'PY'
import socket, sys
mac = sys.argv[1].replace(":", "").replace("-", "")
bcast = sys.argv[2]
payload = bytes.fromhex("FF" * 6 + mac * 16)
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
sock.sendto(payload, (bcast, 9))
sock.close()
print(f"sent magic packet to {sys.argv[1]}")
PY
fi
