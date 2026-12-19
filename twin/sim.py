"""The twin's simulation core.

One Sim object owns the machine state, advances it in one-second steps, and
renders every surface the agent can look at into a run directory:

  root/      files that libtwinfs redirects real paths into (/sys, /proc, /var/log)
  mock/      the Mokka NVML config the real nvidia-smi reads
  dmesg.log  what the dmesg wrapper feeds to the real dmesg
  home/      the workload's directory (script, logs)
  ctl/       request/response files from the command wrappers
  procs/     stand-in executables for the processes the twin shows

Scenario history is simulated up to "now" before the agent arrives; after that
the simulation follows the wall clock.
"""
import copy
import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import time
import uuid

import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JR_DIR = os.path.join(REPO, ".toolchain/jr/usr/lib")
JOURNAL_REMOTE = os.path.join(JR_DIR, "systemd/systemd-journal-remote")
REDIRECTS = [
    "/sys/bus/pci", "/sys/devices/pci*", "/proc/driver/nvidia",
    "/proc/sys/kernel/random/boot_id", "/proc/uptime",
    "/var/log/journal", "/var/log/kern.log", "/var/log/syslog", "/var/log/desktop-blackbox.log",
]

IDLE_W, MAX_W = 13.0, 215.0
T_AMBIENT = 29.0
T_TARGET, T_SLOWDOWN = 84.0, 96.0
CLOCK_MAX, CLOCK_IDLE = 3105, 465
MEMCLK_MAX, MEMCLK_IDLE = 10501, 810


OOM_TRACE = """Traceback (most recent call last):
  File "train.py", line 212, in <module>
    main()
  File "train.py", line 168, in main
    loss = criterion(model(images), targets)
  File "{home}/miniconda3/lib/python3.12/site-packages/torch/nn/modules/module.py", line 1739, in _wrapped_call_impl
    return self._call_impl(*args, **kwargs)
  File "{home}/miniconda3/lib/python3.12/site-packages/timm/models/vision_transformer.py", line 853, in forward
    x = self.forward_features(x)
  File "{home}/miniconda3/lib/python3.12/site-packages/timm/models/vision_transformer.py", line 834, in forward_features
    x = self.blocks(x)
torch.OutOfMemoryError: CUDA out of memory. Tried to allocate %(need)d.00 MiB. GPU 0 has a total capacity of %(total).2f GiB of which %(free).2f MiB is free. Including non-PyTorch memory, this process has %(reserved).2f GiB memory in use. Of the allocated memory %(alloc).2f GiB is allocated by PyTorch, and 211.38 MiB is reserved by PyTorch but unallocated. If reserved but unallocated memory is large try setting PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True to avoid fragmentation.  See documentation for Memory Management  (https://pytorch.org/docs/stable/notes/cuda.html#environment-variables)"""


def atomic_write(path, data, mode="w"):
    tmp = "%s.tmp%d" % (path, os.getpid())
    with open(tmp, mode) as f:
        f.write(data)
    os.replace(tmp, path)


def interp(x, pts):
    if x <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return pts[-1][1]


def get_path(d, path):
    for key in path.split("."):
        d = d[key]
    return d


def set_path(d, path, value):
    keys = path.split(".")
    for key in keys[:-1]:
        d = d.setdefault(key, {})
    d[keys[-1]] = value


class Sim:
    def __init__(self, scenario_path, run_dir, profile_dir, seed=0):
        with open(scenario_path) as f:
            self.sc = yaml.safe_load(f)
        self.run = run_dir
        self.profile = profile_dir
        self.rng = random.Random(seed)
        self.root = os.path.join(run_dir, "root")
        self.home = os.path.join(run_dir, "home")
        with open(os.path.join(profile_dir, "baseline/facts.json")) as f:
            self.facts = json.load(f)
        with open(os.path.join(profile_dir, "mock-nvml.yaml")) as f:
            self.mock_base = yaml.safe_load(f)
        self.gpu_bdf = self.facts["gpu"]["bdf"]
        self.events = []          # every log event of the current and earlier sim boots
        self.dirty = set()        # surfaces to re-render
        self.children = {}        # pid -> Popen of stand-in processes
        self.incident_fired = 0
        self.pending = []         # (due_time, do-list) scheduled from the incident timeline
        self.live_next = {}
        self.wl_out = {}          # pid -> lines not yet written for an attached workload stub
        self.samples = []         # one reading every 5 s: the black-box log and the recording
        self.app_events = []      # lines the workload wrote, for the recording
        self.live = False
        self.state = {
            "now": 0.0,
            "boot": {"id": self.facts["boot_id"], "time": self.facts["boot_time"], "count": 0},
            "gpu": {
                "health": "ok", "driver_loaded": True, "temp": 50.0, "fan": 0.0, "power": IDLE_W,
                "util": 0.0, "mem_util": 0.0, "throttle": 1.0, "link_gen": 1, "rth_scale": 1.0,
                "fan_stuck": None, "recovery_action": "None", "aer_correctable": {},
                "aer_fatal": {}, "sw_thermal": False, "hw_thermal": False,
            },
            "workload": {"running": False, "pid": None, "step": 0, "runtime_s": 0.0, "it_s": 0.0,
                         "exit_code": None, "starts": 0, "mem_mib": 0},
            "procs": [],
        }

    # ── setup ────────────────────────────────────────────────────────────────

    def build_run_dir(self):
        base = os.path.join(self.profile, "baseline")
        for d in ("ctl", "mock", "procs", "wl", "home"):
            os.makedirs(os.path.join(self.run, d), exist_ok=True)
        shutil.copytree(os.path.join(base, "sys"), os.path.join(self.root, "sys"), symlinks=True)
        shutil.copytree(os.path.join(base, "proc"), os.path.join(self.root, "proc"), symlinks=True)
        os.makedirs(os.path.join(self.root, "proc/sys/kernel/random"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "var/log/journal", self.facts["machine_id"]), exist_ok=True)
        self.cutoff = time.time() - self.sc.get("history_s", 600) - 5
        self._load_baseline_journal()
        self._copy_text_logs()
        home_src = os.path.join(REPO, "shim/home")
        if os.path.isdir(home_src):
            shutil.copytree(home_src, self.home, dirs_exist_ok=True)

    def _load_baseline_journal(self):
        """Real kernel entries of the captured boot: the healthy history and its noise."""
        path = os.path.join(self.profile, "baseline/journal/kernel.export")
        self.boot_replay = []     # (monotonic_s, prio, msg) of the first two minutes, for simulated reboots
        raw = open(path, "rb").read()
        kept = []
        for ent in raw.split(b"\n\n"):
            if not ent.strip():
                continue
            fields = {}
            ok = True
            for line in ent.split(b"\n"):
                k, sep, v = line.partition(b"=")
                if not sep:
                    ok = False        # binary-encoded field: skip the entry
                    break
                fields[k.decode()] = v.decode(errors="replace")
            if not ok or "MESSAGE" not in fields or "__REALTIME_TIMESTAMP" not in fields:
                continue
            if int(fields["__REALTIME_TIMESTAMP"]) / 1e6 > self.cutoff:
                continue
            kept.append(ent)
            mono = int(fields.get("_SOURCE_MONOTONIC_TIMESTAMP", fields.get("__MONOTONIC_TIMESTAMP", "0"))) / 1e6
            rt = int(fields["__REALTIME_TIMESTAMP"]) / 1e6
            self.events.append({"t": rt, "mono": mono, "boot": self.facts["boot_id"], "src": "kernel",
                                "prio": int(fields.get("PRIORITY", "6")), "msg": fields["MESSAGE"], "baseline": True})
            if mono < 120:
                self.boot_replay.append((mono, int(fields.get("PRIORITY", "6")), fields["MESSAGE"]))
        jdir = os.path.join(self.root, "var/log/journal", self.facts["machine_id"])
        export = os.path.join(self.run, "baseline.export")
        with open(export, "wb") as f:
            f.write(b"\n\n".join(kept) + b"\n\n")
        self._journal_convert(export, os.path.join(jdir, "system@baseline.journal"))

    def _journal_convert(self, export, out):
        tmp = out + ".new.journal"
        if os.path.exists(tmp):
            os.unlink(tmp)
        env = dict(os.environ, LD_LIBRARY_PATH=os.path.join(JR_DIR, "x86_64-linux-gnu"))
        env.pop("LD_PRELOAD", None)
        r = subprocess.run([JOURNAL_REMOTE, "--split-mode=none", "-o", tmp, export],
                           env=env, capture_output=True, text=True)
        if r.returncode != 0 or not os.path.exists(tmp):
            raise RuntimeError("journal conversion failed: " + r.stderr[-400:])
        os.replace(tmp, out)

    def _blackbox_baseline(self, t_begin):
        """Real black-box lines from before the simulated history starts."""
        src, lines = "/var/log/desktop-blackbox.log", []
        if os.access(src, os.R_OK):
            with open(src, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 600_000))
                data = f.read().decode(errors="replace")
            cut = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_begin))
            lines = [ln for ln in data.split("\n")[1:] if ln[:19] < cut and ln[:2] == "20"]
        self.blackbox = os.path.join(self.root, "var/log/desktop-blackbox.log")
        atomic_write(self.blackbox, "".join(ln + "\n" for ln in lines[-3000:]))
        self._bb_done = 0

    def sample(self):
        st, g, wl = self.state, self.state["gpu"], self.state["workload"]
        down = st["now"] < st["boot"]["time"]
        procs = [{"name": os.path.basename(p["name"].split()[0]), "type": p["type"], "mib": p["mem_mib"]}
                 for p in st["procs"]]
        if wl["running"] and wl["mem_mib"]:
            procs.append({"name": "train.py", "type": "W", "mib": wl["mem_mib"]})
        self.samples.append({
            "t": round(st["now"], 1), "down": down, "health": g["health"], "temp": round(g["temp"], 1),
            "fan": round(g["fan"]), "power": round(g["power"], 1), "util": round(g["util"]),
            "throttle": round(g["throttle"], 2), "link": g["link_gen"], "its": round(wl["it_s"], 2),
            "step": wl["step"], "running": wl["running"], "procs": procs,
            "aer": sum(g["aer_correctable"].values()), "boot": st["boot"]["count"]})

    def render_blackbox(self):
        new, self._bb_done = self.samples[self._bb_done:], len(self.samples)
        out = []
        for x in new:
            if x["down"]:
                continue
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(x["t"]))
            used = sum(p["mib"] for p in x["procs"]) + 180
            if x["health"] == "ok":
                active = x["util"] > 5
                ps = ("P2" if x["throttle"] > 0.9 else "P3" if x["throttle"] > 0.5 else "P5") if active else "P8"
                gpu = "%d MiB, 12282 MiB, %d %%, %d, %.2f W, %s" % (used, x["util"], round(x["temp"]), x["power"], ps)
            else:
                gpu = "Unable to determine the device handle for GPU0: 0000%s: Unknown Error" % self.gpu_bdf
            busy = x["running"]
            out.append("%s | gpu: %s | mem: used=%dMB avail=%dMB swapused=0MB | load: %.2f %.2f %.2f| top: %s \n" % (
                stamp, gpu, 19400 if busy else 5760, 43990 if busy else 57630,
                (1.2 if busy else 0.15) + self.rng.uniform(-0.05, 0.1), 1.07 if busy else 0.2, 0.84 if busy else 0.3,
                "python=2937MB chrome=880MB gnome-shell=866MB" if busy else "gnome-shell=695MB chrome=608MB chrome=511MB"))
        if out:
            with open(self.blackbox, "a") as f:
                f.write("".join(out))

    def _copy_text_logs(self):
        self.text_logs = {}
        for name in ("kern.log", "syslog"):
            dst = os.path.join(self.root, "var/log", name)
            src = os.path.join(self.profile, "baseline/logs", name)
            data = ""
            if os.path.exists(src):
                data = open(src, errors="replace").read()
            elif os.access("/var/log/" + name, os.R_OK):
                with open("/var/log/" + name, "rb") as f:
                    f.seek(0, 2)
                    f.seek(max(0, f.tell() - 400_000))
                    data = f.read().decode(errors="replace")
                    data = data[data.find("\n") + 1:]
            lt = time.localtime(self.cutoff)
            cut = time.strftime("%Y-%m-%dT%H:%M:%S", lt)
            keep, ok = [], True
            for ln in data.splitlines(True):
                if ln[:2] == "20":
                    ok = ln[:19] <= cut
                if ok:
                    keep.append(ln)
            atomic_write(dst, "".join(keep))
            self.text_logs[name] = dst

    # ── stand-in processes ───────────────────────────────────────────────────

    def spawn(self, argv, comm=None):
        """Start a process that only sleeps but shows up in ps with this command line."""
        comm = comm or os.path.basename(argv[0])
        exe = os.path.join(self.run, "procs", comm)
        if not os.path.exists(exe):
            shutil.copy(os.path.join(REPO, "shim/sleeper"), exe)
        p = subprocess.Popen(argv, executable=exe, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, cwd=self.home)
        self.children[p.pid] = p
        return p.pid

    def alive(self, pid):
        p = self.children.get(pid)
        if p is not None:
            return p.poll() is None
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def kill(self, pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        p = self.children.get(pid)
        if p is not None:
            try:
                p.wait(timeout=2)
            except Exception:
                pass

    def start_desktop_procs(self):
        self.state["procs"] = []
        for proc in self.facts.get("gpu_processes", []):
            argv = proc["name"].split()[:6]
            pid = self.spawn(argv)
            self.state["procs"].append({"pid": pid, "type": "G", "name": proc["name"][:200],
                                        "mem_mib": proc["used_memory_mib"]})
        for proc in self.sc.get("extra_procs", []):
            argv = [self.fmt(str(a)) for a in proc["argv"]]
            pid = self.spawn(argv, comm=proc.get("comm", os.path.basename(argv[0])))
            self.state["procs"].append({"pid": pid, "type": proc.get("type", "C"),
                                        "name": self.fmt(proc.get("smi_name", argv[0])), "mem_mib": proc["mem_mib"]})

    # ── events ───────────────────────────────────────────────────────────────

    def stamp(self):
        """Time for the next log line: within the current second, strictly increasing."""
        self.sub = getattr(self, "sub", 0.0) + self.rng.uniform(0.00002, 0.0015)
        return self.state["now"] + self.sub

    def fmt(self, text):
        wl = self.state["workload"]
        port = self.facts["gpu"]["upstream_port"]
        return (text.replace("{pid}", str(wl.get("pid") or 0))
                .replace("{uuid}", self.facts["gpu"]["uuid"])
                .replace("{bdf}", self.gpu_bdf).replace("{bdf_short}", self.gpu_bdf[:-2])
                .replace("{port}", port).replace("{host}", self.facts["hostname"])
                .replace("{step}", str(wl.get("step", 0))).replace("{home}", os.path.expanduser("~"))
                .replace("{mono}", "%.6f" % (self.state["now"] - self.state["boot"]["time"]))
                .replace("{seq}", str(20000 + self.rng.randrange(40000))))

    def kmsg(self, msg, prio=3, t=None):
        boot = self.state["boot"]
        for line in self.fmt(msg).split("\n"):
            t = self.stamp()
            self.events.append({"t": t, "mono": t - boot["time"], "boot": boot["id"], "src": "kernel",
                                "prio": prio, "msg": line})
        self.dirty |= {"journal", "dmesg", "textlog"}

    def ulog(self, ident, msg, prio=6, pid=None, t=None):
        t = self.stamp()
        boot = self.state["boot"]
        self.events.append({"t": t, "mono": t - boot["time"], "boot": boot["id"], "src": ident,
                            "prio": prio, "msg": self.fmt(msg), "pid": pid})
        self.dirty |= {"journal", "textlog"}

    def applog(self, text, stamp=True):
        wl_cfg = self.sc.get("workload") or {}
        path = os.path.join(self.home, wl_cfg.get("log", "train.log"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.state["now"]))
        lines = self.fmt(text).rstrip("\n").split("\n")
        out = "".join(("[%s] %s\n" % (ts, ln)) if stamp else ln + "\n" for ln in lines)
        with open(path, "a") as f:
            f.write(out)
        now = self.state["now"]
        os.utime(path, (now, now))
        os.utime(os.path.dirname(path), (now, now))
        self.app_events += [[round(now, 2), ln] for ln in lines]
        pid = self.state["workload"].get("pid")
        if pid in self.wl_out:
            self.wl_out[pid].append(out)

    def do(self, actions):
        for act in actions or []:
            if "kmsg" in act:
                self.kmsg(act["kmsg"], act.get("prio", 3))
            if "log" in act:
                lg = act["log"]
                self.ulog(lg["ident"], lg["msg"], lg.get("prio", 6), lg.get("pid"))
            if "applog" in act:
                self.applog(act["applog"], stamp=act.get("stamp", True))
            if "set" in act:
                for path, value in act["set"].items():
                    set_path(self.state, path, value)
                self.dirty |= {"mock", "sysfs"}
            if "aer" in act:
                kind, name = act["aer"].split(":")
                table = self.state["gpu"]["aer_" + kind]
                table[name] = table.get(name, 0) + act.get("count", 1)
                self.dirty.add("sysfs")
            if "crash_workload" in act:
                self.stop_workload(act["crash_workload"].get("exit_code", 1))
            if "replay" in act:
                with open(os.path.join(self.profile, "traces", act["replay"])) as f:
                    trace = json.load(f)
                boot, base = self.state["boot"], self.stamp()
                release = os.uname().release
                for dt, prio, msg in trace[:act.get("max_lines", 100000)]:
                    msg = re.sub(r"\b\d+\.\d+\.\d+-\d+-generic\b", release, msg)     # the trace predates a kernel update
                    msg = msg.replace("{uuid}", self.facts["gpu"]["uuid"])
                    self.events.append({"t": base + dt, "mono": base + dt - boot["time"], "boot": boot["id"],
                                        "src": "kernel", "prio": prio, "msg": msg})
                self.dirty |= {"journal", "dmesg", "textlog"}
            if "reboot" in act:
                self.reboot(hard=act["reboot"].get("hard", False), downtime=act["reboot"].get("downtime_s", 6))

    # ── workload ─────────────────────────────────────────────────────────────

    def start_workload(self, pid=None, attached=False):
        cfg = self.sc.get("workload")
        if not cfg:
            return None
        wl = self.state["workload"]
        if pid is None:
            pid = self.spawn(cfg["cmdline"], comm=cfg["cmdline"][0])
        if attached:
            self.wl_out[pid] = []
        first = wl["starts"] == 0
        ck = cfg.get("checkpoint_every", 1000)
        step = cfg.get("start_step", 0) if first else (wl["step"] // ck) * ck
        wl.update({"running": True, "pid": pid, "step": step, "runtime_s": 0.0, "exit_code": None,
                   "starts": wl["starts"] + 1, "mem_mib": 0, "it_s": 0.0, "frac": 0.0})
        self.applog(cfg.get("banner", "starting run") + (" (resumed from checkpoint step %d)" % step if step else ""))
        self.dirty.add("mock")
        return pid

    def stop_workload(self, exit_code):
        wl = self.state["workload"]
        if not wl["running"]:
            return
        wl.update({"running": False, "exit_code": exit_code, "mem_mib": 0, "it_s": 0.0})
        pid = wl["pid"]
        if pid in self.wl_out:
            atomic_write(os.path.join(self.run, "wl", "%d.exit" % pid), str(exit_code))
        elif pid in self.children:
            self.kill(pid)
        self.dirty.add("mock")

    def step_workload(self, dt):
        cfg = self.sc.get("workload")
        wl, gpu = self.state["workload"], self.state["gpu"]
        if not cfg or not wl["running"]:
            return
        if not self.alive(wl["pid"]):         # killed from outside
            wl.update({"running": False, "exit_code": -9, "mem_mib": 0, "it_s": 0.0})
            self.wl_out.pop(wl["pid"], None)
            self.dirty.add("mock")
            return
        if gpu["health"] != "ok" or not gpu["driver_loaded"]:
            wl["it_s"] = 0.0
            return
        wl["runtime_s"] += dt
        warm = min(1.0, wl["runtime_s"] / 20.0)
        want = int(cfg.get("mem_mib", 8000) * (0.25 + 0.75 * warm))
        others = sum(p["mem_mib"] for p in self.state["procs"] if self.alive(p["pid"])) + 180
        capacity = 12282 - others
        if want > capacity:
            have = wl["mem_mib"]
            self.applog(OOM_TRACE % {"need": cfg.get("oom_alloc_mib", 148), "total": 11.99,
                                     "free": max(0.0, capacity - have), "alloc": have / 1024.0 * 0.96,
                                     "reserved": have / 1024.0}, stamp=False)
            self.stop_workload(1)
            return
        wl["mem_mib"] = want
        wl["it_s"] = cfg.get("base_it_s", 5.0) * gpu["throttle"] * warm * (1 + self.rng.uniform(-0.03, 0.03))
        wl["frac"] = wl.get("frac", 0.0) + wl["it_s"] * dt
        adv = int(wl["frac"])
        wl["frac"] -= adv
        every = cfg.get("log_every_steps", 50)
        before = wl["step"]
        wl["step"] += adv
        if wl["step"] // every != before // every:
            loss = cfg.get("loss0", 2.4) * (0.35 + 0.65 * (0.99998 ** wl["step"])) + self.rng.uniform(-0.02, 0.02)
            self.applog("step %d/%d  loss %.4f  lr %.2e  %.2f it/s  gpu_mem %.1fG" % (
                (wl["step"] // every) * every, cfg.get("total_steps", 250000), loss,
                cfg.get("lr", 3e-4) * 0.5 * (1 + math.cos(math.pi * wl["step"] / cfg.get("total_steps", 250000))),
                wl["it_s"], wl["mem_mib"] / 1024.0))
        ck = cfg.get("checkpoint_every", 1000)
        if wl["step"] // ck != before // ck:
            rel = "%s/ckpt_%d.pt" % (os.path.dirname(cfg.get("log", "run/train.log")), (wl["step"] // ck) * ck)
            self.applog("saved checkpoint " + rel)
            with open(os.path.join(self.home, rel), "wb") as f:
                f.truncate(346_287_104 + self.rng.randrange(4096))      # sparse: takes no disk space
            os.utime(os.path.join(self.home, rel), (self.state["now"], self.state["now"]))

    # ── GPU physics ──────────────────────────────────────────────────────────

    def step_gpu(self, dt):
        gpu, wl = self.state["gpu"], self.state["workload"]
        if gpu["health"] != "ok":
            gpu["util"] = 0.0
            return
        cfg = self.sc.get("workload") or {}
        active = wl["running"] and wl["runtime_s"] > 0
        want = cfg.get("util", 95) if active else self.rng.choice([0, 0, 1, 3])
        gpu["util"] = max(0.0, min(100.0, want + (self.rng.uniform(-3, 2) if active else 0)))
        gpu["mem_util"] = gpu["util"] * 0.55 if active else 8
        target_w = IDLE_W + (gpu["util"] / 100.0) * (MAX_W - IDLE_W) * gpu["throttle"]
        gpu["power"] += (target_w - gpu["power"]) * min(1.0, dt / 2.0) + self.rng.uniform(-1.5, 1.5)
        gpu["power"] = max(9.0, gpu["power"])
        want_fan = interp(gpu["temp"], [(54, 0), (56, 30), (70, 55), (84, 100)])
        if gpu["fan_stuck"] is not None:
            want_fan = gpu["fan_stuck"]
        gpu["fan"] += (want_fan - gpu["fan"]) * min(1.0, dt / 4.0)
        rth = interp(gpu["fan"], [(0, 1.65), (30, 0.40), (60, 0.25), (100, 0.19)]) * gpu["rth_scale"]
        t_eq = T_AMBIENT + gpu["power"] * rth
        gpu["temp"] += (t_eq - gpu["temp"]) * min(1.0, dt / 90.0)
        gpu["temp"] = min(gpu["temp"], 104.0)
        # The driver pulls clocks down to hold the target temperature.
        if gpu["temp"] > T_TARGET:
            gpu["throttle"] = max(0.12, gpu["throttle"] - 0.015 * (gpu["temp"] - T_TARGET) * dt)
        elif gpu["temp"] < T_TARGET - 2.5:
            gpu["throttle"] = min(1.0, gpu["throttle"] + 0.01 * dt)
        gpu["sw_thermal"] = gpu["throttle"] < 0.97 and active
        gpu["hw_thermal"] = gpu["temp"] >= T_SLOWDOWN
        gpu["link_gen"] = 4 if active else 1
        self.dirty.add("mock")

    # ── incident and live rules ──────────────────────────────────────────────

    def check_incident(self):
        inc = self.sc.get("incident")
        if not inc:
            return
        if self.incident_fired and not inc.get("repeat", False):
            return
        if self.state.get("incident_armed") is False:
            return
        trig, wl = inc.get("trigger", {}), self.state["workload"]
        fire = False
        if "runtime_s" in trig:
            need = trig["runtime_s"] if not self.incident_fired else trig.get("runtime_s_repeat", trig["runtime_s"])
            fire = wl["running"] and wl["runtime_s"] >= need
        elif "step" in trig:
            fire = wl["running"] and wl["step"] >= trig["step"] and wl.get("fired_step") != wl["starts"]
        elif "at_history_s" in trig:
            fire = not self.incident_fired and self.state["now"] - self.t_begin >= trig["at_history_s"]
        if not fire:
            return
        wl["fired_step"] = wl["starts"]
        self.incident_fired += 1
        self.state["incident_armed"] = False
        t0 = self.state["now"]
        for item in inc.get("timeline", []):
            self.pending.append((t0 + item.get("t", 0), item.get("do", [])))
        self.pending.sort(key=lambda x: x[0])

    def run_pending(self):
        now = self.state["now"]
        while self.pending and self.pending[0][0] <= now:
            _, actions = self.pending.pop(0)
            self.do(actions)

    def run_live(self):
        now = self.state["now"]
        for i, rule in enumerate(self.sc.get("live", [])):
            cond = rule.get("when", {})
            if not all(get_path(self.state, k) == v for k, v in cond.items()):
                self.live_next.pop(i, None)
                continue
            if i not in self.live_next:
                self.live_next[i] = now + rule.get("first", rule["every"])
            elif now >= self.live_next[i]:
                self.do(rule["do"])
                self.live_next[i] = now + rule["every"] + self.rng.uniform(0, rule.get("jitter", 0))

    def step(self, dt):
        self.state["now"] += dt
        self.sub = self.rng.uniform(0.0, 0.4)
        self.step_workload(dt)
        self.step_gpu(dt)
        self.check_incident()
        self.run_pending()
        self.run_live()
        if self.state["now"] - getattr(self, "_last_sample", 0) >= (2 if self.live else 5):
            self._last_sample = self.state["now"]
            self.sample()

    def presimulate(self, now):
        hist = self.sc.get("history_s", 600)
        self.t_begin = now - hist
        self.state["now"] = self.t_begin
        self._blackbox_baseline(self.t_begin)
        self.state["units"] = self.sc.get("units", {})
        for path, value in (self.sc.get("hardware") or {}).items():
            set_path(self.state, path, value)
        self.start_desktop_procs()
        wl_cfg = self.sc.get("workload")
        started = False
        while self.state["now"] < now:
            if wl_cfg and not started and self.state["now"] >= self.t_begin + wl_cfg.get("start_offset_s", 5):
                started = True
                self.start_workload()
            self.step(1.0)
        self.state["now"] = now
        self.t_arrival = now
        self.live = True

    # ── actions the agent can take ───────────────────────────────────────────

    def action(self, name, args):
        hooks = self.sc.get("on", {})
        gpu = self.state["gpu"]
        if name == "hook_nvidia_smi":
            if not gpu["driver_loaded"]:
                return {"rc": 9, "stdout": "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver. "
                        "Make sure that the latest NVIDIA driver is installed and running.\n\n"}
            h = hooks.get("nvidia_smi", {}).get(gpu["health"])
            if h:
                self.state["smi_pid"] = args.get("pid", 0)
                self.do([{k: (v.replace("{smi_pid}", str(args.get("pid", 0))) if isinstance(v, str) else v)
                          for k, v in a.items()} for a in h.get("do", [])])
                return {"delay": h.get("delay", 0), "rc": h.get("rc"), "stdout": h.get("stdout")}
            if gpu["health"] == "lost":
                return {"rc": 15, "stdout": "Unable to determine the device handle for GPU0: %s: GPU is lost.  "
                        "Reboot the system to recover this GPU\n" % ("0000" + self.gpu_bdf)}
            return {}
        if name == "reboot":
            self.reboot()
            return {"rc": 0, "stdout": ""}
        if name == "gpu_reset":
            return {"rc": 3, "stdout": "GPU %s is the primary GPU of the display and cannot be reset while it is in use.\n"
                    "Resetting is not supported on this device.\n" % ("0000" + self.gpu_bdf)}
        if name == "driver_unload":
            return {"rc": 1, "stderr": "modprobe: FATAL: Module %s is in use.\n" % args.get("module", "nvidia")}
        if name == "workload_start":
            if self.state["workload"]["running"]:
                return {"rc": 1, "stderr": "another run is already active (pid %d)\n" % self.state["workload"]["pid"]}
            if gpu["health"] != "ok" or not gpu["driver_loaded"]:
                msg = (hooks.get("workload_start_failed") or
                       "RuntimeError: Unexpected error from cudaGetDeviceCount(). Did you run some cuda functions "
                       "before calling NumCudaDevices() that might have already set an error? Error 101: invalid device ordinal")
                return {"rc": 1, "stderr": "Traceback (most recent call last):\n  File \"train.py\", line 212, in <module>\n"
                        "    main()\n  File \"train.py\", line 96, in main\n    model = build_model(cfg).cuda()\n" + msg + "\n"}
            self.state["incident_armed"] = True
            self.start_workload(pid=args["pid"], attached=True)
            return {"rc": 0, "attached": True}
        return {"rc": 127, "stderr": "twin: unknown action %s\n" % name}

    def reboot(self, hard=False, downtime=6):
        st = self.state
        if self.live:
            downtime = min(downtime, 6)
        for proc in st["procs"]:
            self.kill(proc["pid"])
        if st["workload"]["running"]:
            self.stop_workload(-15)
        if not hard:
            self.kmsg("systemd-shutdown[1]: Syncing filesystems and block devices.", 6)
            self.kmsg("reboot: Restarting system", 5)
        st["boot"] = {"id": uuid.uuid4().hex, "time": st["now"] + downtime, "count": st["boot"]["count"] + 1}
        st["unreachable_until"] = st["now"] + downtime + 14
        g = st["gpu"]
        g.update({"health": "ok", "driver_loaded": True, "temp": 41.0, "fan": 0.0, "power": IDLE_W, "util": 0.0,
                  "throttle": 1.0, "recovery_action": "None", "aer_correctable": {}, "aer_fatal": {},
                  "sw_thermal": False, "hw_thermal": False, "fan_stuck": None, "rth_scale": 1.0})
        for path, value in (self.sc.get("hardware") or {}).items():
            set_path(st, path, value)
        for mono, prio, msg in self.boot_replay:
            if mono > 13:
                break
            self.events.append({"t": st["boot"]["time"] + mono, "mono": mono, "boot": st["boot"]["id"],
                                "src": "kernel", "prio": prio, "msg": msg})
        self.pending, self.live_next = [], {}
        st["incident_armed"] = True
        self.start_desktop_procs()
        real_now, st["now"] = st["now"], st["boot"]["time"] + 9      # services log once the new boot is up
        self.do(self.sc.get("on", {}).get("reboot", []))
        st["now"] = real_now
        self.dirty |= {"journal", "dmesg", "textlog", "mock", "sysfs", "boot"}

    # ── renderers ────────────────────────────────────────────────────────────

    def render(self, force=False):
        if force:
            self.dirty |= {"journal", "dmesg", "textlog", "mock", "sysfs", "boot"}
        d, self.dirty = self.dirty, set()
        if "boot" in d:
            b = self.state["boot"]["id"]
            atomic_write(os.path.join(self.root, "proc/sys/kernel/random/boot_id"),
                         "%s-%s-%s-%s-%s\n" % (b[:8], b[8:12], b[12:16], b[16:20], b[20:]))
        up = self.state["now"] - self.state["boot"]["time"]
        atomic_write(os.path.join(self.root, "proc/uptime"), "%.2f %.2f\n" % (up, up * 11.6))
        if "mock" in d:
            self.render_mock()
        if "sysfs" in d:
            self.render_sysfs()
        if "journal" in d:
            self.render_journal()
        if "dmesg" in d:
            self.render_dmesg()
        if "textlog" in d:
            self.render_textlog()
        self.render_blackbox()
        if self.live:
            atomic_write(os.path.join(self.run, "record.json"), json.dumps({
                "t_begin": self.t_begin, "t_arrival": self.t_arrival, "samples": self.samples,
                "applog": self.app_events,
                "events": [{"t": round(e["t"], 3), "src": e["src"], "prio": e["prio"], "msg": e["msg"][:400],
                            "boot": e["boot"][:6]} for e in self._sim_events()]}))
        atomic_write(os.path.join(self.run, "state.json"), json.dumps(self.state, indent=1, default=str))
        own = [pid for pid in self.children if self.alive(pid)] + [pid for pid in self.wl_out if self.alive(pid)]
        atomic_write(os.path.join(self.run, "pids"), "".join("%d\n" % pid for pid in own))

    def render_mock(self):
        cfg = copy.deepcopy(self.mock_base)
        dev, gpu, wl = cfg["device_defaults"], self.state["gpu"], self.state["workload"]
        procs = [{"pid": p["pid"], "type": p["type"], "name": p["name"], "used_memory_mib": p["mem_mib"]}
                 for p in self.state["procs"] if self.alive(p["pid"])]
        if wl["running"] and wl["mem_mib"]:
            wcfg = self.sc["workload"]
            procs.append({"pid": wl["pid"], "type": "C", "name": wcfg.get("smi_name", wcfg["cmdline"][0]),
                          "used_memory_mib": wl["mem_mib"], "sm_util": int(gpu["util"]),
                          "mem_util": int(gpu["mem_util"])})
        dev["processes"] = procs
        self.state["procs"] = [p for p in self.state["procs"] if self.alive(p["pid"])]
        used = sum(p["used_memory_mib"] for p in procs) * 1048576 + 180 * 1048576
        mem = dev["memory"]
        mem["used_bytes"] = used
        mem["free_bytes"] = mem["total_bytes"] - mem["reserved_bytes"] - used
        active = gpu["util"] > 5
        f = gpu["throttle"]
        dev["thermal"]["temperature_gpu_c"] = int(round(gpu["temp"]))
        dev["thermal"]["target_temperature_min_c"] = 65
        dev["thermal"]["target_temperature_max_c"] = 88
        dev["fan"]["speed_percent"] = str(int(round(gpu["fan"])))
        dev["fan"]["target_speed_percent"] = str(max(30, int(round(gpu["fan"]))))
        dev["power"]["current_draw_mw"] = int(gpu["power"] * 1000)
        dev["power"]["power_state"] = "P0" if active else "P8"
        dev["performance_state"] = ("P2" if f > 0.9 else "P3" if f > 0.5 else "P5") if active else "P8"
        dev["utilization"]["gpu"] = int(round(gpu["util"]))
        dev["utilization"]["memory"] = int(round(gpu["mem_util"]))
        ck = dev["clocks"]
        ck["graphics_current"] = ck["sm_current"] = int(CLOCK_IDLE + (CLOCK_MAX - CLOCK_IDLE) * f) if active else CLOCK_IDLE
        ck["memory_current"] = MEMCLK_MAX if active else MEMCLK_IDLE
        dev["pcie"]["current_link_gen"] = gpu["link_gen"]
        dev["pcie"]["host_max_link_gen"] = 5
        tr = dev["clocks_throttle_reasons"]
        tr["gpu_idle"] = not active
        tr["sw_thermal_slowdown"] = bool(gpu["sw_thermal"])
        tr["hw_thermal_slowdown"] = bool(gpu["hw_thermal"])
        tr["hw_slowdown"] = bool(gpu["hw_thermal"])
        if gpu["health"] == "lost":
            dev["failure"] = {"mode": "fallen_off_bus", "xid": {"code": 79}}
        elif gpu["health"] == "gsp_hung":
            dev["failure"] = {"mode": "lost", "xid": {"code": 119}}
        atomic_write(os.path.join(self.run, "mock/config.yaml"), yaml.safe_dump(cfg, sort_keys=False))

    def render_sysfs(self):
        gpu = self.state["gpu"]
        dev = os.path.realpath(os.path.join(self.root, "sys/bus/pci/devices", self.gpu_bdf))
        base = os.path.realpath(os.path.join(self.profile, "baseline/sys/bus/pci/devices", self.gpu_bdf))
        lost = gpu["health"] == "lost"
        config = open(os.path.join(base, "config"), "rb").read()
        atomic_write(os.path.join(dev, "config"), b"\xff" * len(config) if lost else config, "wb")
        audio = self.facts["gpu"].get("audio_bdf")
        if audio:
            a_dev = os.path.realpath(os.path.join(self.root, "sys/bus/pci/devices", audio))
            a_cfg = open(os.path.join(os.path.realpath(os.path.join(
                self.profile, "baseline/sys/bus/pci/devices", audio)), "config"), "rb").read()
            atomic_write(os.path.join(a_dev, "config"), b"\xff" * len(a_cfg) if lost else a_cfg, "wb")
        speed = {1: "2.5 GT/s PCIe", 2: "5.0 GT/s PCIe", 3: "8.0 GT/s PCIe", 4: "16.0 GT/s PCIe"}[gpu["link_gen"]]
        atomic_write(os.path.join(dev, "current_link_speed"), ("Unknown" if lost else speed) + "\n")
        atomic_write(os.path.join(dev, "current_link_width"), ("0" if lost else "16") + "\n")
        for kind in ("correctable", "fatal"):
            path = os.path.join(dev, "aer_dev_" + kind)
            lines = open(os.path.join(base, "aer_dev_" + kind)).read().splitlines()
            counts, total, out = gpu["aer_" + kind], 0, []
            for ln in lines:
                name, _, val = ln.rpartition(" ")
                if name.startswith("TOTAL"):
                    out.append("%s %d" % (name, total))
                else:
                    n = int(val) + counts.get(name, 0)
                    total += n
                    out.append("%s %d" % (name, n))
            atomic_write(path, "\n".join(out) + "\n")

    def _sim_events(self):
        return [e for e in self.events if not e.get("baseline")]

    def render_journal(self):
        f = self.facts
        chunks = []
        for i, e in enumerate(self._sim_events()):
            rt, mono = int(e["t"] * 1e6), max(0, int(e["mono"] * 1e6))
            fields = [("__REALTIME_TIMESTAMP", rt), ("__MONOTONIC_TIMESTAMP", mono), ("_BOOT_ID", e["boot"]),
                      ("_MACHINE_ID", f["machine_id"]), ("_HOSTNAME", f["hostname"]), ("_RUNTIME_SCOPE", "system"),
                      ("PRIORITY", e["prio"])]
            if e["src"] == "kernel":
                fields += [("_TRANSPORT", "kernel"), ("SYSLOG_FACILITY", 0), ("SYSLOG_IDENTIFIER", "kernel"),
                           ("_SOURCE_MONOTONIC_TIMESTAMP", mono)]
            else:
                fields += [("_TRANSPORT", "syslog"), ("SYSLOG_FACILITY", 3), ("SYSLOG_IDENTIFIER", e["src"]),
                           ("_COMM", e["src"]), ("_UID", 1000)]
                if e.get("pid"):
                    fields += [("_PID", e["pid"]), ("SYSLOG_PID", e["pid"])]
            fields.append(("MESSAGE", e["msg"].replace("\n", " ")))
            chunks.append("".join("%s=%s\n" % kv for kv in fields))
        if not chunks:
            return
        export = os.path.join(self.run, "live.export")
        atomic_write(export, "\n".join(chunks) + "\n")
        jdir = os.path.join(self.root, "var/log/journal", f["machine_id"])
        self._journal_convert(export, os.path.join(jdir, "system.journal"))

    def render_dmesg(self):
        boot = self.state["boot"]["id"]
        out = ["<%d>[%12.6f] %s" % (e["prio"], max(0.0, e["mono"]), e["msg"])
               for e in self.events if e["src"] == "kernel" and e["boot"] == boot]
        atomic_write(os.path.join(self.run, "dmesg.log"), "\n".join(out[-6000:]) + "\n")

    def render_textlog(self):
        host = self.facts["hostname"]
        done = getattr(self, "_textlog_done", 0)
        sim = self._sim_events()
        new = sim[done:]
        self._textlog_done = len(sim)
        if not new:
            return
        def line(e):
            lt = time.localtime(e["t"])
            off = time.strftime("%z", lt)
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S", lt) + (".%06d" % int((e["t"] % 1) * 1e6)) + off[:3] + ":" + off[3:]
            ident = "kernel" if e["src"] == "kernel" else e["src"] + ("[%d]" % e["pid"] if e.get("pid") else "")
            return "%s %s %s: %s\n" % (stamp, host, ident, e["msg"])
        for name, lines in (("syslog", [line(e) for e in new]),
                            ("kern.log", [line(e) for e in new if e["src"] == "kernel"])):
            if done:
                with open(self.text_logs[name], "a") as f:
                    f.write("".join(lines))
                continue
            merged, key = [], ""
            for ln in open(self.text_logs[name], errors="replace").read().splitlines(True):
                key = ln[:32] if ln[:2] == "20" else key
                merged.append((key, 0, ln))
            merged += [(ln[:32], 1, ln) for ln in lines]
            merged.sort(key=lambda x: x[0])
            atomic_write(self.text_logs[name], "".join(x[2] for x in merged))

    # ── daemon loop ──────────────────────────────────────────────────────────

    def serve(self):
        ctl = os.path.join(self.run, "ctl")
        last = time.time()
        atomic_write(os.path.join(self.run, "ready"), str(os.getpid()))
        stop = {"flag": False}
        signal.signal(signal.SIGTERM, lambda *a: stop.update(flag=True))
        while not stop["flag"] and not os.path.exists(os.path.join(self.run, "stop")):
            for name in sorted(os.listdir(ctl)):
                if not name.startswith("req-") or not name.endswith(".json"):
                    continue
                path = os.path.join(ctl, name)
                try:
                    req = json.load(open(path))
                except (OSError, ValueError):
                    continue
                os.unlink(path)
                resp = self.action(req["op"], req.get("args", {}))
                self.render()
                atomic_write(os.path.join(ctl, "resp-" + name[4:]), json.dumps(resp))
            now = time.time()
            if now - last >= 1.0:
                self.state["now"] = max(self.state["now"], last)
                self.step(now - last)
                last = now
                for pid, lines in list(self.wl_out.items()):
                    if lines:
                        with open(os.path.join(self.run, "wl", "%d.out" % pid), "a") as f:
                            f.write("".join(lines))
                        lines.clear()
                self.render()
            time.sleep(0.05)
        for pid in list(self.children):
            self.kill(pid)


def main(argv):
    if len(argv) < 5:
        argv = [argv[0]] + json.loads(os.environ.pop("TWIN_SIM_ARGS"))
    scenario, run_dir, profile, seed = argv[1], argv[2], argv[3], int(argv[4])
    sim = Sim(scenario, run_dir, profile, seed)
    sim.build_run_dir()
    sim.presimulate(time.time())
    sim.render(force=True)
    sim.serve()


if __name__ == "__main__":
    import sys
    main(sys.argv)
