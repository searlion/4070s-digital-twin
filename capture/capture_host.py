#!/usr/bin/env python3
"""Snapshot the healthy state of this machine into a twin baseline.

Runs without root. Everything it writes stays on this machine. What it takes:

  sys/        the PCI device tree as lspci and scripts read it
  proc/       /proc/driver/nvidia
  journal/    kernel entries of the current boot, in journal export format
  logs/       /var/log/kern.log if readable
  facts.json  identifiers the simulator needs (GPU UUID, bus address, boot id)

Run again as root (see capture_root.sh) to add the full PCI config space,
which an unprivileged read truncates to 64 bytes.

Usage: capture_host.py <baseline-dir>
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

BDF = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]$")
BRIDGE = re.compile(r"^pci[0-9a-f]{4}:[0-9a-f]{2}$")
SKIP_FILES = re.compile(r"^(resource\d+(_wc|_resize)?|rom|remove|rescan|reset|bus_rescan|dev_rescan)$")
SHALLOW_DIRS = {"aer", "power"}


def read(path, binary=False, limit=1 << 20):
    try:
        with open(path, "rb") as f:
            data = f.read(limit)
        return data if binary else data.decode(errors="replace")
    except OSError:
        return None


def copy_file(src, dst):
    data = read(src, binary=True)
    with open(dst, "wb") as f:
        f.write(data if data is not None else b"")


def snap_pci_dir(src, dst):
    """Copy one PCI device (or host bridge) directory, recursing into child devices."""
    os.makedirs(dst, exist_ok=True)
    for name in sorted(os.listdir(src)):
        s, d = os.path.join(src, name), os.path.join(dst, name)
        if os.path.islink(s):
            if not os.path.lexists(d):
                os.symlink(os.readlink(s), d)
        elif os.path.isdir(s):
            if BDF.match(name) or BRIDGE.match(name):
                snap_pci_dir(s, d)
            elif name in SHALLOW_DIRS:
                os.makedirs(d, exist_ok=True)
                for sub in sorted(os.listdir(s)):
                    if os.path.isfile(os.path.join(s, sub)):
                        copy_file(os.path.join(s, sub), os.path.join(d, sub))
            elif not os.path.lexists(d):
                # Not part of the PCI surface (drm, hwmon, net, usb...): point at the real one.
                os.symlink(s, d)
        elif SKIP_FILES.match(name):
            open(d, "wb").close()
        else:
            copy_file(s, d)


def snap_sys(out):
    sysroot = os.path.join(out, "sys")
    for name in sorted(os.listdir("/sys/devices")):
        if BRIDGE.match(name):
            snap_pci_dir(os.path.join("/sys/devices", name), os.path.join(sysroot, "devices", name))
    devs = os.path.join(sysroot, "bus/pci/devices")
    os.makedirs(devs, exist_ok=True)
    for name in sorted(os.listdir("/sys/bus/pci/devices")):
        link = os.path.join(devs, name)
        if not os.path.lexists(link):
            os.symlink(os.readlink(os.path.join("/sys/bus/pci/devices", name)), link)
    drivers = "/sys/bus/pci/drivers"
    for drv in sorted(os.listdir(drivers)):
        d = os.path.join(sysroot, "bus/pci/drivers", drv)
        os.makedirs(d, exist_ok=True)
        for name in os.listdir(os.path.join(drivers, drv)):
            s = os.path.join(drivers, drv, name)
            if os.path.islink(s) and not os.path.lexists(os.path.join(d, name)):
                target = os.readlink(s)
                if name == "module":
                    target = os.path.realpath(s)
                os.symlink(target, os.path.join(d, name))
    slots = "/sys/bus/pci/slots"
    if os.path.isdir(slots):
        for slot in os.listdir(slots):
            d = os.path.join(sysroot, "bus/pci/slots", slot)
            os.makedirs(d, exist_ok=True)
            for name in os.listdir(os.path.join(slots, slot)):
                s = os.path.join(slots, slot, name)
                if os.path.isfile(s):
                    copy_file(s, os.path.join(d, name))


def snap_proc_nvidia(out):
    src = "/proc/driver/nvidia"
    for root, dirs, files in os.walk(src):
        rel = os.path.relpath(root, "/")
        os.makedirs(os.path.join(out, rel), exist_ok=True)
        for name in files:
            copy_file(os.path.join(root, name), os.path.join(out, rel, name))


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout


def main():
    out = os.path.abspath(sys.argv[1])
    os.makedirs(out, exist_ok=True)
    snap_sys(out)
    snap_proc_nvidia(out)

    os.makedirs(os.path.join(out, "journal"), exist_ok=True)
    with open(os.path.join(out, "journal/kernel.export"), "wb") as f:
        subprocess.run(["journalctl", "-k", "-b", "-o", "export", "--no-pager"], stdout=f, stderr=subprocess.DEVNULL)
    os.makedirs(os.path.join(out, "logs"), exist_ok=True)
    for name in ("kern.log",):
        if os.access("/var/log/" + name, os.R_OK):
            shutil.copy("/var/log/" + name, os.path.join(out, "logs", name))

    info = read("/proc/driver/nvidia/gpus/0000:01:00.0/information") or ""
    uuid = re.search(r"GPU UUID:\s+(\S+)", info)
    uptime = float(read("/proc/uptime").split()[0])
    apps = sh("nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader,nounits")
    gfx = []
    for line in sh("nvidia-smi -q -x").split("<process_info>")[1:]:
        get = lambda tag: (re.search(r"<%s>(.*?)</%s>" % (tag, tag), line) or [None, ""])[1]
        gfx.append({"type": get("type"), "name": get("process_name"),
                    "used_memory_mib": int((get("used_memory") or "0 MiB").split()[0])})
    facts = {
        "captured_at": time.time(),
        "hostname": os.uname().nodename,
        "kernel": os.uname().release,
        "machine_id": (read("/etc/machine-id") or "").strip(),
        "boot_id": (read("/proc/sys/kernel/random/boot_id") or "").strip().replace("-", ""),
        "boot_time": time.time() - uptime,
        "gpu": {
            "bdf": "0000:01:00.0",
            "uuid": uuid.group(1) if uuid else "",
            "upstream_port": os.path.basename(os.path.dirname(os.path.realpath("/sys/bus/pci/devices/0000:01:00.0"))),
            "audio_bdf": "0000:01:00.1",
        },
        "gpu_processes": gfx,
        "compute_apps_raw": apps,
        "config_space_bytes": len(read("/sys/bus/pci/devices/0000:01:00.0/config", binary=True) or b""),
        "captured_as_root": os.geteuid() == 0,
    }
    with open(os.path.join(out, "facts.json"), "w") as f:
        json.dump(facts, f, indent=2)
    n = sum(len(fs) for _, _, fs in os.walk(out))
    print("baseline written to %s (%d files)" % (out, n))
    print(json.dumps({k: facts[k] for k in ("hostname", "kernel", "boot_id", "config_space_bytes")}, indent=2))


if __name__ == "__main__":
    main()
