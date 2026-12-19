"""Requests from the command wrappers to the running simulator."""
import json
import os
import time

_n = [0]


def run_dir():
    return os.environ["TWIN_RUN"]


def request(op, args=None, timeout=30.0):
    ctl = os.path.join(run_dir(), "ctl")
    _n[0] += 1
    tag = "%d-%d.json" % (os.getpid(), _n[0])
    tmp = os.path.join(ctl, "tmp-" + tag)
    with open(tmp, "w") as f:
        json.dump({"op": op, "args": args or {}}, f)
    os.replace(tmp, os.path.join(ctl, "req-" + tag))
    resp = os.path.join(ctl, "resp-" + tag)
    end = time.time() + timeout
    while time.time() < end:
        if os.path.exists(resp):
            with open(resp) as f:
                data = json.load(f)
            os.unlink(resp)
            return data
        time.sleep(0.02)
    return {"rc": 1, "stderr": "twin: simulator did not answer\n"}


def state():
    with open(os.path.join(run_dir(), "state.json")) as f:
        return json.load(f)


def finish(resp):
    """Print a wrapper's answer and exit with its code."""
    import sys
    if resp.get("delay"):
        time.sleep(resp["delay"])
    if resp.get("stdout"):
        sys.stdout.write(resp["stdout"])
    if resp.get("stderr"):
        sys.stderr.write(resp["stderr"])
    sys.exit(resp.get("rc", 0))
