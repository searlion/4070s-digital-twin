#!/usr/bin/env bash
# Fetch and build everything the twin needs, into this directory only.
# Needs: gcc, git, curl, python3 with PyYAML, apt-get (download only, no root).
set -euo pipefail
REPO="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$REPO"
MOKKA_COMMIT=d0f4f01            # NVIDIA/k8s-test-infra, 2026-12-18
DRIVER_TAG="$(cat /sys/module/nvidia/version 2>/dev/null || echo 595.99.02)"

mkdir -p .toolchain third_party
if [ ! -x .toolchain/go/bin/go ]; then
  GOV=$(curl -s 'https://go.dev/VERSION?m=text' | head -1)
  curl -sL -o .toolchain/go.tgz "https://go.dev/dl/${GOV}.linux-amd64.tar.gz"
  tar -xzf .toolchain/go.tgz -C .toolchain
fi
export PATH="$REPO/.toolchain/go/bin:$PATH" GOPATH="$REPO/.toolchain/gopath" \
       GOCACHE="$REPO/.toolchain/gocache" GOFLAGS=-mod=mod

# Mokka: the mock NVML library the real nvidia-smi reads, and its capture tools.
if [ ! -d third_party/k8s-test-infra ]; then
  git init -q third_party/k8s-test-infra
  git -C third_party/k8s-test-infra remote add origin https://github.com/NVIDIA/k8s-test-infra.git
  git -C third_party/k8s-test-infra fetch -q --depth 1 origin "$MOKKA_COMMIT" \
    || git -C third_party/k8s-test-infra fetch -q --depth 50 origin main
  git -C third_party/k8s-test-infra checkout -q FETCH_HEAD
  for p in patches/mokka-*.patch; do git -C third_party/k8s-test-infra apply "$REPO/$p"; done
fi
make -B -C third_party/k8s-test-infra/pkg/gpu/mocknvml >/dev/null 2>&1
( cd third_party/k8s-test-infra && mkdir -p bin && go build -o bin/mokka-capture ./cmd/mokka-capture 2>/dev/null )

# Driver source for the installed version: the reference for Xid log formats.
[ -d third_party/open-gpu-kernel-modules ] || git clone -q --depth 1 --branch "$DRIVER_TAG" \
  https://github.com/NVIDIA/open-gpu-kernel-modules.git third_party/open-gpu-kernel-modules \
  || echo "no source tag $DRIVER_TAG (only needed when writing new scenarios)"

# systemd-journal-remote turns the simulated log into a journal the real journalctl reads.
if [ ! -x .toolchain/jr/usr/lib/systemd/systemd-journal-remote ]; then
  mkdir -p .toolchain/debs
  ( cd .toolchain/debs && apt-get download systemd-journal-remote libmicrohttpd12t64 >/dev/null )
  for d in .toolchain/debs/*.deb; do dpkg -x "$d" .toolchain/jr; done
fi

gcc -O2 -Wall -fPIC -shared -o shim/libtwinfs.so shim/libtwinfs.c -ldl -lpthread
gcc -O2 -o shim/sleeper shim/sleeper.c

# Capture this machine if there is no baseline yet.
if [ ! -f profiles/rtx4070s/baseline/facts.json ]; then
  ./capture/capture_driver.sh captures/real/driver third_party/k8s-test-infra/bin/mokka-capture >/dev/null
  third_party/k8s-test-infra/bin/mokka-capture profile -o profiles/rtx4070s/mock-nvml.yaml captures/real/driver
  python3 capture/capture_host.py profiles/rtx4070s/baseline
fi
echo "ready: bin/twin list"
