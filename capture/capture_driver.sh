#!/usr/bin/env bash
# Capture the NVIDIA driver surfaces of this machine in the file layout that
# Mokka's `mokka-capture profile` and `mokka-capture diff` expect.
# Runs without root. Usage: capture_driver.sh <out-dir> [path-to-mokka-capture]
# Set SMI to capture from a different nvidia-smi (for example the twin's).
set -u
OUT=${1:?out dir}; MC=${2:-}
SMI=${SMI:-nvidia-smi}
mkdir -p "$OUT"; : > "$OUT/errors.log"
cap() { local f=$1; shift; "$@" > "$OUT/$f" 2>&1 || echo "FAILED($?): $f: $*" >> "$OUT/errors.log"; }
capsh() { local f=$1; shift; bash -c "$1" > "$OUT/$f" 2>&1 || echo "FAILED($?): $f" >> "$OUT/errors.log"; }

cap smi-q.xml $SMI -q -x
cap smi-q.txt $SMI -q
cap smi-L.txt $SMI -L
cap smi-version.txt $SMI --version
cap smi-help.txt $SMI -h
cap smi-default.txt $SMI
cap smi-topo-m.txt $SMI topo -m
cap smi-topo-p2p-n.txt $SMI topo -p2p n
cap smi-topo-p2p-r.txt $SMI topo -p2p r
cap smi-nvlink-s.txt $SMI nvlink -s
cap smi-nvlink-c.txt $SMI nvlink -c
cap smi-nvlink-e.txt $SMI nvlink -e
cap smi-mig-lgip.txt $SMI mig -lgip
cap smi-mig-lgipp.txt $SMI mig -lgipp
cap smi-mig-lcip.txt $SMI mig -lcip
cap smi-pmon.txt $SMI pmon -c 1
cap smi-dmon.txt $SMI dmon -c 3
cap smi-query-compute-apps.txt $SMI --query-compute-apps=pid,process_name,used_memory --format=csv
for s in CLOCK POWER SUPPORTED_CLOCKS PERFORMANCE ECC ROW_REMAPPER FABRIC MEMORY UTILIZATION TEMPERATURE PIDS PAGE_RETIREMENT ACCOUNTING; do
  cap "smi-q-d-$s.txt" $SMI -q -d "$s"
done
cap smi-help-query-gpu.txt $SMI --help-query-gpu
SMI="$SMI" capsh smi-query-fields.txt 'for f in $($SMI --help-query-gpu | sed -n "s/^\"\([^\"]*\)\".*/\1/p"); do printf "%s: " "$f"; $SMI --query-gpu=$f --format=csv,noheader 2>&1 | paste -sd, -; done'

capsh proc-nvidia-files.txt 'find /proc/driver/nvidia /proc/driver/nvidia-caps /proc/driver/nvidia-nvswitch -type f 2>/dev/null | sort'
capsh proc-gpu-information.txt 'for f in /proc/driver/nvidia/gpus/*/information; do echo "== $f"; cat "$f"; done'
capsh proc-gpu-power.txt 'for f in /proc/driver/nvidia/gpus/*/power; do echo "== $f"; cat "$f"; done'
capsh proc-gpu-registry.txt 'for f in /proc/driver/nvidia/gpus/*/registry; do echo "== $f"; cat "$f"; done'
capsh proc-capabilities.txt 'for f in $(find /proc/driver/nvidia/capabilities -type f | sort); do echo "== $f"; cat "$f"; done'
capsh proc-nvswitch-devices.txt 'ls -l /proc/driver/nvidia-nvswitch/devices 2>&1; true'
capsh lib-listing.txt 'ls -l /usr/lib/*/libnvidia-*.so* /usr/lib/*/libcuda*.so* /usr/lib64/libnvidia-*.so* 2>/dev/null; true'
capsh firmware-listing.txt 'ls -R /lib/firmware/nvidia 2>/dev/null | head -100'
capsh bin-listing.txt 'ls /usr/bin | grep -i nvidia'
capsh modinfo-nvidia.txt 'modinfo nvidia | head -30'
capsh nvml-symbols.txt 'nm -D --defined-only $(ls /usr/lib/*/libnvidia-ml.so.1 /usr/lib64/libnvidia-ml.so.1 2>/dev/null | head -1) | awk "{print \$3}" | sort'
for p in version params registry suspend_depth suspend warnings/README; do
  cap "proc-nvidia-$(echo $p | tr / -).txt" cat "/proc/driver/nvidia/$p"
done
cap proc-registry.txt cat /proc/driver/nvidia/registry
cap proc-suspend-depth.txt cat /proc/driver/nvidia/suspend_depth
cap proc-mig-minors.txt cat /proc/driver/nvidia-caps/mig-minors
cap proc-nvlink-minors.txt cat /proc/driver/nvidia-caps/nvlink-minors
cap proc-sys-minors.txt cat /proc/driver/nvidia-caps/sys-minors
cap sys-module-version.txt cat /sys/module/nvidia/version
capsh host-dev-nvidia.txt 'ls -l /dev/nvidia* /dev/nvidia-caps 2>&1'
cap host-proc-devices.txt cat /proc/devices
if [ -n "$MC" ]; then "$MC" dump > "$OUT/nvml-dump.json" 2>> "$OUT/errors.log" || echo "FAILED: nvml-dump.json" >> "$OUT/errors.log"; fi
echo "empty files:"; find "$OUT" -type f -size 0 ! -name errors.log | sed 's/^/  /'
echo "errors:"; sed 's/^/  /' "$OUT/errors.log"
