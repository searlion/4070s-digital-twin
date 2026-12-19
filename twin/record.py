"""Turn a run into one recording file for the 3D viewer: what the machine did, and what the debugger did."""
import getpass
import json
import os
import re

import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Which part of the machine a command looks at. A command can touch several.
TARGETS = [
    ("gpu", r"nvidia-smi|/proc/driver/nvidia/gpus|nvidia-bug-report"),
    ("driver", r"nvidia-smi|/proc/driver/nvidia|modinfo|lsmod|dkms|dpkg|/var/log/apt|modprobe"),
    ("vram", r"query-compute-apps|pmon|memory\.used|memory\.total"),
    ("kernel", r"dmesg|journalctl|kern\.log|syslog"),
    ("pcie", r"lspci|setpci|/sys/bus/pci|aer_dev|link_speed|link_width"),
    ("app", r"train\.py|train\.log|runs/|configs/|\bps\b|pgrep|\bkill\b|\bpython"),
    ("cpu", r"lscpu|sensors|mcelog|ras-mc-ctl|/proc/cpuinfo"),
    ("ram", r"\bfree\b|/proc/meminfo|edac|vmstat"),
    ("nvme", r"\bdf\b|nvme|smartctl|lsblk"),
    ("os", r"systemctl|uptime|hostname|uname|blackbox|xid-watchdog"),
    ("machine", r"\breboot\b|shutdown|poweroff"),
]

INTERESTING = re.compile(r"NVRM|nvidia|AER|PCIe Bus Error|pcieport|BadTLP|RxErr|[Oo]ut of memory|oom|thermal", re.I)


def targets(cmd):
    return [name for name, pat in TARGETS if re.search(pat, cmd)]


def tag(event):
    msg = event["msg"]
    m = re.search(r"NVRM: Xid \(PCI:[^)]*\): (\d+)", msg)
    if m:
        return {"tag": "xid", "xid": int(m.group(1))}
    if event["src"] == "app":
        if re.search(r"Traceback|Error|error", msg):
            return {"tag": "app_error"}
        return {"tag": "app"}
    if re.search(r"AER:|PCIe Bus Error|BadTLP|RxErr", msg):
        return {"tag": "aer"}
    if re.search(r"[Oo]ut of memory|oom-kill", msg):
        return {"tag": "oom"}
    if event["src"] != "kernel":
        return {"tag": "service"}
    return {"tag": "driver" if re.search(r"NVRM|nvidia", msg) else "kernel"}


def scrubber(facts):
    """Replace details that identify the real machine or its owner. Used for recordings that leave this computer."""
    host, user = os.uname().nodename, getpass.getuser()
    swaps = [(REPO, "/opt/twin"), (host, "desktop"), ("/home/" + user, "/home/user"),
             (facts["gpu"]["uuid"], "GPU-4070c0de-0000-4000-8000-000000000000"),
             (facts.get("machine_id", "\0"), "0" * 32), (facts.get("boot_id", "\0"), "b007" * 8)]
    user_pat = re.compile(r"\b%s\b" % re.escape(user))
    mac_pat = re.compile(r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b")

    def scrub(text):
        if not isinstance(text, str):
            return text
        for a, b in swaps:
            if a:
                text = text.replace(a, b)
        return mac_pat.sub("xx:xx:xx:xx:xx:xx", user_pat.sub("user", text))
    return scrub


def build(run, scrub=False, title=None, source=None):
    with open(os.path.join(run, "meta.json")) as f:
        meta = json.load(f)
    with open(meta["scenario"]) as f:
        sc = yaml.safe_load(f)
    with open(os.path.join(run, "record.json")) as f:
        rec = json.load(f)
    profile = meta.get("profile") or os.path.join(REPO, "profiles", "rtx4070s")
    with open(os.path.join(profile, "baseline", "facts.json")) as f:
        facts = json.load(f)
    clean = scrubber(facts) if scrub else (lambda s: s)

    first_boot = rec["events"][0]["boot"] if rec["events"] else None
    boots = {s["boot"]: s["t"] for s in reversed(rec["samples"]) if not s["down"]}      # first sample of each boot
    events = []
    for e in rec["events"]:
        if e["src"] == "kernel" and e["boot"] != first_boot and not INTERESTING.search(e["msg"]):
            continue                                    # the replayed boot messages of a reboot
        events.append({"kind": "event", "t": e["t"], "src": e["src"], "prio": e["prio"], "msg": clean(e["msg"]),
                       **tag(e)})
    for line in rec.get("applog", []):
        e = {"t": line[0], "src": "app", "prio": 6, "msg": clean(line[1])}
        events.append({"kind": "event", **e, **tag(e)})
    for count, t in boots.items():
        if count:
            events.append({"kind": "event", "t": t, "src": "kernel", "prio": 5, "tag": "boot",
                           "msg": "Machine is back up (boot %d of this recording)" % (count + 1)})
    events.sort(key=lambda e: e["t"])

    commands, tpath = [], os.path.join(run, "transcript.jsonl")
    if os.path.exists(tpath):
        for line in open(tpath):
            r = json.loads(line)
            if "finding" in r:
                if commands:
                    commands[-1]["found"] = clean(r["finding"])
                continue
            commands.append({"kind": "command", "t": r["t"], "dur": r.get("dur", 0), "cmd": clean(r["cmd"]),
                             "why": clean(r.get("note", "")), "found": "", "rc": r.get("rc"),
                             "out": clean(r.get("out", "")), "targets": targets(r["cmd"])})

    out = [{
        "kind": "meta", "scenario": sc["id"], "title": title or sc.get("title", sc["id"]),
        "source": source or "", "ticket": clean(sc.get("ticket", "").strip()),
        "t_begin": rec["t_begin"], "t_arrival": rec["t_arrival"],
        "t_end": max([rec["samples"][-1]["t"]] + [c["t"] + c["dur"] for c in commands]),
        "machine": {"gpu": "NVIDIA GeForce RTX 4070 SUPER, 12 GB", "cpu": "AMD Ryzen 5 7600",
                    "board": "MSI MAG B650 TOMAHAWK WIFI", "driver": "595.99.02 (open kernel module)",
                    "vram_mib": 12282, "power_limit_w": 220},
        "truth": {"category": sc["truth"]["category"], "xids": sc["truth"].get("xids", []),
                  "action": sc["truth"]["action"], "evidence": sc["truth"].get("evidence", [])},
    }]
    out += [{"kind": "sample", **s} for s in rec["samples"]]
    out += events + commands
    gpath = os.path.join(run, "grade.json")
    if os.path.exists(gpath):
        with open(gpath) as f:
            g = json.load(f)
        d = g["diagnosis"]
        out.append({"kind": "verdict", "category": d.get("category"), "component": clean(d.get("component")),
                    "xids": d.get("xids", []), "action": d.get("action"), "summary": clean(d.get("summary", "")),
                    "score": g["report"]["score"], "max": g["report"]["max"],
                    "checks": g["report"]["checks"], "penalties": g["report"]["penalties"]})
    return out


def dump(records):
    """One JSON array, one record per line, so the file can be read and diffed by eye."""
    return "[\n" + ",\n".join(json.dumps(r, separators=(",", ":")) for r in records) + "\n]\n"
