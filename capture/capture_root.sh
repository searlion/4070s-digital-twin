#!/usr/bin/env bash
# Root-only part of the baseline capture. Read-only: it changes nothing on the
# machine. Run it once with:   sudo bash capture/capture_root.sh
#
# What it adds to profiles/rtx4070s/baseline/:
#   sys/.../config     full 4096-byte PCI config space of every device (an
#                      unprivileged read stops at 64 bytes), so lspci -vvv in the
#                      twin shows capabilities, link status and AER registers
#   root/              dmesg, lspci -vvv, dmidecode, and nvidia-bug-report
set -u
REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
OUT="$REPO/profiles/rtx4070s/baseline"
OWNER="$(stat -c %U:%G "$REPO")"
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
[ -d "$OUT/sys" ] || { echo "run capture/capture_host.py first"; exit 1; }

n=0
for dev in /sys/bus/pci/devices/*; do
  bdf=$(basename "$dev")
  dst=$(readlink -f "$OUT/sys/bus/pci/devices/$bdf")
  [ -d "$dst" ] && cat "$dev/config" > "$dst/config" && n=$((n+1))
done
echo "full config space written for $n PCI devices"

mkdir -p "$OUT/root"
dmesg > "$OUT/root/dmesg.txt" 2>&1
dmesg --raw > "$OUT/root/dmesg-raw.txt" 2>&1
lspci -vvv -nn > "$OUT/root/lspci-vvv.txt" 2>&1
lspci -tv > "$OUT/root/lspci-tree.txt" 2>&1
dmidecode > "$OUT/root/dmidecode.txt" 2>&1
( cd "$OUT/root" && nvidia-bug-report.sh --output-file "$OUT/root/nvidia-bug-report.log" >/dev/null 2>&1 ) \
  && echo "nvidia-bug-report written" || echo "nvidia-bug-report failed (not fatal)"
python3 - "$OUT/facts.json" <<'PY'
import json, sys
p = sys.argv[1]
d = json.load(open(p))
d["captured_as_root"] = True
d["config_space_bytes"] = 4096
json.dump(d, open(p, "w"), indent=2)
PY
chown -R "$OWNER" "$OUT"
echo "done: $OUT/root"
