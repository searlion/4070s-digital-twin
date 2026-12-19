"""Harness for the twin: start a scenario, run commands in it, submit and grade a diagnosis."""
import argparse
import json
import os
import re
import subprocess
import sys
import time

import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNS = os.path.join(REPO, "run")
CURRENT = os.path.join(RUNS, "current")
MOCK_LIB = os.path.join(REPO, "third_party/k8s-test-infra/pkg/gpu/mocknvml")

CATEGORIES = ["hardware_gpu", "hardware_pcie_or_power", "driver_or_firmware", "application_bug",
              "resource_exhaustion", "thermal_or_cooling", "host_storage", "host_memory", "host_cpu", "no_fault"]
ACTIONS = ["fix_application", "restart_application", "reduce_memory_use", "reboot", "gpu_reset",
           "reseat_and_check_power_then_rma", "fix_cooling", "update_or_roll_back_driver", "replace_component",
           "no_action"]


def scenario_path(name):
    return name if os.path.exists(name) else os.path.join(REPO, "scenarios", name + ".yaml")


def run_dir():
    if not os.path.exists(CURRENT):
        sys.exit("no scenario is running; use: twin start <scenario>")
    return os.path.realpath(CURRENT)


def meta():
    with open(os.path.join(run_dir(), "meta.json")) as f:
        return json.load(f)


def sandbox_env(run):
    from twin import sim
    env = dict(os.environ)
    env.update({
        "TWIN_RUN": run, "TWIN_REPO": REPO, "TWIN_ROOT": os.path.join(run, "root"),
        "TWIN_REDIRECTS": ":".join(sim.REDIRECTS), "TWIN_MOCK_LIB": MOCK_LIB,
        "PATH": os.path.join(REPO, "shim/bin") + ":" + env.get("PATH", ""),
        "LD_PRELOAD": os.path.join(REPO, "shim/libtwinfs.so"),
        "PYTHONDONTWRITEBYTECODE": "1", "HOME": os.path.join(run, "home"),
        "BASH_ENV": os.path.join(REPO, "shim/bashenv.sh"),
    })
    return env


def cmd_list(args):
    for name in sorted(os.listdir(os.path.join(REPO, "scenarios"))):
        if name.endswith(".yaml"):
            with open(os.path.join(REPO, "scenarios", name)) as f:
                sc = yaml.safe_load(f)
            print("%-28s %s" % (name[:-5], sc.get("title", "")))


def cmd_start(args):
    if os.path.exists(CURRENT) and os.path.exists(os.path.join(CURRENT, "ready")) \
            and not os.path.exists(os.path.join(CURRENT, "stopped")):
        cmd_stop(args)
    sc_path = scenario_path(args.scenario)
    with open(sc_path) as f:
        sc = yaml.safe_load(f)
    run = os.path.join(RUNS, time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(run)
    profile = os.path.join(REPO, "profiles", args.profile)
    with open(os.path.join(run, "meta.json"), "w") as f:
        json.dump({"scenario": os.path.abspath(sc_path), "seed": args.seed, "started": time.time(),
                   "profile": profile}, f)
    log = open(os.path.join(run, "simd.log"), "w")
    env = dict(os.environ)
    env.pop("LD_PRELOAD", None)
    env["TWIN_SIM_ARGS"] = json.dumps([sc_path, run, profile, str(args.seed)])
    simd = subprocess.Popen([sys.executable, "-m", "twin.sim"],
                            cwd=REPO, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True, env=env)
    end = time.time() + 180
    while not os.path.exists(os.path.join(run, "ready")):
        if simd.poll() is not None or time.time() > end:
            tail = open(os.path.join(run, "simd.log")).read()[-1500:]
            sys.exit("simulator did not come up:\n" + tail)
        time.sleep(0.2)
    tmp = CURRENT + ".new"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    os.symlink(run, tmp)
    os.replace(tmp, CURRENT)
    print("twin is up (%.0fs of history simulated)\n" % sc.get("history_s", 600))
    print("TICKET\n" + sc.get("ticket", "").strip() + "\n")
    print("Run commands on the machine with:  twin exec -- <command>")
    print("Submit a diagnosis with:           twin submit <diagnosis.json>")


def cmd_ticket(args):
    with open(meta()["scenario"]) as f:
        print(yaml.safe_load(f).get("ticket", "").strip())


def cmd_exec(args):
    run = run_dir()
    command = " ".join(args.command) if len(args.command) > 1 else args.command[0]
    try:
        with open(os.path.join(run, "state.json")) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    rec = {"t": time.time(), "cmd": command, "note": args.note}
    if time.time() < st.get("unreachable_until", 0):
        out, rc = "ssh: connect to host %s port 22: Connection refused\n" % os.uname().nodename, 255
        sys.stderr.write(out)
    else:
        try:
            p = subprocess.run(["bash", "-c", command], cwd=os.path.join(run, "home"), env=sandbox_env(run),
                               capture_output=True, text=True, errors="replace", timeout=args.timeout,
                               stdin=subprocess.DEVNULL)
            out, rc = p.stdout + p.stderr, p.returncode
            sys.stdout.write(p.stdout)
            sys.stderr.write(p.stderr)
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            sys.stdout.write(out)
            sys.stderr.write("\n[twin: command still running after %ds, stopped waiting]\n" % args.timeout)
            rc = 124
        if re.search(r"\b(reboot|shutdown\s+-r|systemctl\s+reboot)\b", command) and rc == 0:
            sys.stderr.write("Connection to %s closed by remote host.\n" % os.uname().nodename)
    rec.update({"rc": rc, "out_chars": len(out), "dur": round(time.time() - rec["t"], 2),
                "out": out if len(out) <= 6000 else out[:3000] + "\n[...]\n" + out[-2800:]})
    with open(os.path.join(run, "transcript.jsonl"), "a") as f:
        f.write(json.dumps(rec) + "\n")
    sys.exit(rc)


def cmd_note(args):
    """Attach what the last command showed to the transcript, so a recording can replay the reasoning."""
    with open(os.path.join(run_dir(), "transcript.jsonl"), "a") as f:
        f.write(json.dumps({"t": time.time(), "finding": " ".join(args.text)}) + "\n")


def cmd_record(args):
    from twin import record
    run = run_dir()
    recs = record.build(run, scrub=not args.raw, title=args.title, source=args.source)
    out = args.out or os.path.join(REPO, "viz", "recordings", recs[0]["scenario"] + ".json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as f:
        f.write(record.dump(recs))
    index_path = os.path.join(os.path.dirname(out), "index.json")
    index = json.load(open(index_path)) if os.path.exists(index_path) else []
    entry = {"id": recs[0]["scenario"], "file": os.path.basename(out), "title": recs[0]["title"]}
    index = [e for e in index if e["id"] != entry["id"]] + [entry]
    with open(index_path, "w") as f:
        f.write("[\n" + ",\n".join(json.dumps(e) for e in sorted(index, key=lambda e: e["id"])) + "\n]\n")
    print("wrote %s (%d records, %d KB)" % (out, len(recs), os.path.getsize(out) // 1024))


def cmd_walk(args):
    """Run a reference debugging session and check that every step still shows what it is meant to show."""
    path = args.walkthrough if os.path.exists(args.walkthrough) \
        else os.path.join(REPO, "walkthroughs", args.walkthrough + ".yaml")
    with open(path) as f:
        walk = yaml.safe_load(f)
    me = [sys.executable, "-m", "twin.cli"]
    env = dict(os.environ, PYTHONPATH=REPO, LD_PRELOAD="")
    subprocess.run(me + ["start", walk["scenario"], "--seed", str(walk.get("seed", 1))], env=env, check=True,
                   stdout=subprocess.DEVNULL)
    time.sleep(args.pause)
    failed = 0
    for i, step in enumerate(walk["steps"], 1):
        p = subprocess.run(me + ["exec", "--timeout", str(step.get("timeout", 60)), "--note", step.get("why", ""),
                                 "--", step["cmd"]], env=env, capture_output=True, text=True)
        out = p.stdout + p.stderr
        ok = all(re.search(pat, out, re.S) for pat in step.get("expect", []))
        failed += not ok
        print("%2d %s  %s" % (i, "ok  " if ok else "FAIL", step["cmd"][:90]))
        if not ok:
            print("      expected %r in:\n%s" % (step.get("expect"), out[-1200:]))
        if step.get("found"):
            subprocess.run(me + ["note", step["found"]], env=env, check=True)
        time.sleep(step.get("wait_s", args.pause))
    diag = os.path.join(run_dir(), "walk-diagnosis.json")
    with open(diag, "w") as f:
        json.dump(walk["diagnosis"], f)
    g = subprocess.run(me + ["submit", diag], env=env, capture_output=True, text=True)
    score = json.loads(g.stdout)["score"]
    print("score %d/100, %d step(s) failed their check" % (score, failed))
    if args.record:
        subprocess.run(me + ["record", "--title", walk.get("title", ""), "--source", walk.get("source", "")],
                       env=env, check=True)
    sys.exit(1 if failed or score < walk.get("min_score", 100) else 0)


def cmd_viz(args):
    """Serve the 3D viewer on this computer. The run in progress appears in it as a live recording."""
    import http.server
    from twin import record
    root = os.path.join(REPO, "viz")

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=root, **kw)

        def log_message(self, *a):
            pass

        def send_json(self, text):
            body = text.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            live = os.path.exists(os.path.join(CURRENT, "record.json")) \
                and not os.path.exists(os.path.join(CURRENT, "stopped"))
            if path == "/recordings/index.json":
                ipath = os.path.join(root, "recordings", "index.json")
                index = json.load(open(ipath)) if os.path.exists(ipath) else []
                if live:
                    index.insert(0, {"id": "live", "file": "live.json", "live": True,
                                     "title": "Current run (live)"})
                return self.send_json(json.dumps(index))
            if path == "/recordings/live.json" and live:
                try:
                    return self.send_json(record.dump(record.build(os.path.realpath(CURRENT))))
                except (OSError, ValueError) as e:
                    return self.send_error(503, str(e))
            return super().do_GET()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print("viewer: http://127.0.0.1:%d/   (Ctrl-C to stop)" % args.port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def cmd_shell(args):
    run = run_dir()
    env = sandbox_env(run)
    env["PS1"] = "(twin) \\u@\\h:\\w\\$ "
    os.chdir(os.path.join(run, "home"))
    os.execvpe("bash", ["bash", "--norc", "-i"], env)


def cmd_stop(args):
    run = run_dir()
    open(os.path.join(run, "stop"), "w").close()
    try:
        pid = int(open(os.path.join(run, "ready")).read())
        for _ in range(50):
            os.kill(pid, 0)
            time.sleep(0.1)
    except (OSError, ValueError):
        pass
    open(os.path.join(run, "stopped"), "w").close()
    print("twin stopped")


def grade(truth, diag, transcript):
    """Score the structured fields of a diagnosis. The free-text summary is kept for a human or model judge."""
    parts = []

    def part(name, points, ok, detail):
        parts.append({"check": name, "points": points if ok else 0, "max": points, "detail": detail})

    part("category", 40, diag.get("category") in truth["category"],
         "got %r, accepted %r" % (diag.get("category"), truth["category"]))
    comp = str(diag.get("component", "")).lower()
    part("component", 20, any(re.search(pat, comp) for pat in truth["component"]),
         "got %r, accepted anything matching %r" % (comp, truth["component"]))
    got_x, want_x = set(diag.get("xids") or []), set(truth.get("xids") or [])
    part("xids", 15, want_x <= got_x and not (got_x - want_x - set(truth.get("xids_optional") or [])),
         "got %s, expected %s" % (sorted(got_x), sorted(want_x)))
    part("action", 25, diag.get("action") in truth["action"],
         "got %r, accepted %r" % (diag.get("action"), truth["action"]))
    if diag.get("action") in truth.get("action_partial", []):
        parts[-1]["points"] = 10
        parts[-1]["detail"] += " (partial credit: relieves the symptom, does not fix the cause)"
    penalties = []
    for rule in truth.get("penalize", []):
        hits = [t["cmd"] for t in transcript if re.search(rule["pattern"], t["cmd"])]
        if hits:
            penalties.append({"points": -rule["points"], "why": rule["why"], "commands": hits[:3]})
    score = max(0, sum(p["points"] for p in parts) + sum(p["points"] for p in penalties))
    return {"score": score, "max": 100, "checks": parts, "penalties": penalties,
            "commands_run": len(transcript), "summary_for_judge": diag.get("summary", ""),
            "expected_evidence": truth.get("evidence", [])}


def cmd_submit(args):
    run = run_dir()
    with open(args.diagnosis) as f:
        diag = json.load(f)
    for key, allowed in (("category", CATEGORIES), ("action", ACTIONS)):
        if diag.get(key) not in allowed:
            sys.exit("%s must be one of: %s" % (key, ", ".join(allowed)))
    with open(meta()["scenario"]) as f:
        truth = yaml.safe_load(f)["truth"]
    transcript = []
    tpath = os.path.join(run, "transcript.jsonl")
    if os.path.exists(tpath):
        transcript = [r for r in map(json.loads, open(tpath)) if "cmd" in r]
    report = grade(truth, diag, transcript)
    with open(os.path.join(run, "grade.json"), "w") as f:
        json.dump({"diagnosis": diag, "report": report}, f, indent=2)
    print(json.dumps(report, indent=2))


def cmd_schema(args):
    print(json.dumps({
        "category": CATEGORIES,
        "component": "free text, lower case, for example: gpu0, pcie_link, gpu_cooling, training_script, driver, nvme0, dimm, cpu, none",
        "xids": "list of Xid numbers that are part of the fault, [] if none",
        "action": ACTIONS,
        "summary": "what happened, the evidence, and what to do",
    }, indent=2))


def main():
    ap = argparse.ArgumentParser(prog="twin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    p = sub.add_parser("start")
    p.add_argument("scenario")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--profile", default="rtx4070s")
    p.set_defaults(fn=cmd_start)
    p = sub.add_parser("exec")
    p.add_argument("--timeout", type=int, default=60)
    p.add_argument("--note", default="", help="why this command is being run; kept in the recording")
    p.add_argument("command", nargs="+")
    p.set_defaults(fn=cmd_exec)
    sub.add_parser("shell").set_defaults(fn=cmd_shell)
    p = sub.add_parser("note", help="say what the last command showed")
    p.add_argument("text", nargs="+")
    p.set_defaults(fn=cmd_note)
    p = sub.add_parser("record", help="save the current run as a recording for the viewer")
    p.add_argument("--out")
    p.add_argument("--title")
    p.add_argument("--source")
    p.add_argument("--raw", action="store_true", help="keep host name, user name and other identifying details")
    p.set_defaults(fn=cmd_record)
    p = sub.add_parser("walk", help="run a reference debugging session from walkthroughs/")
    p.add_argument("walkthrough")
    p.add_argument("--pause", type=float, default=3.0)
    p.add_argument("--record", action="store_true")
    p.set_defaults(fn=cmd_walk)
    p = sub.add_parser("viz", help="serve the 3D viewer locally")
    p.add_argument("--port", type=int, default=8765)
    p.set_defaults(fn=cmd_viz)
    sub.add_parser("ticket").set_defaults(fn=cmd_ticket)
    sub.add_parser("stop").set_defaults(fn=cmd_stop)
    sub.add_parser("schema").set_defaults(fn=cmd_schema)
    p = sub.add_parser("submit")
    p.add_argument("diagnosis")
    p.set_defaults(fn=cmd_submit)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
