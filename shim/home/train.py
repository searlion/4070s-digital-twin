#!/usr/bin/env python3
"""ViT-B/16 ImageNet training entry point."""
import os
import sys
import time

sys.path.insert(0, os.environ.get("TWIN_REPO", ""))
try:
    from twin import ctl
except Exception:
    sys.stderr.write("ModuleNotFoundError: No module named 'torch'\n")
    sys.exit(1)

resp = ctl.request("workload_start", {"pid": os.getpid(), "argv": sys.argv[1:]})
if not resp.get("attached"):
    ctl.finish(resp)
base = os.path.join(ctl.run_dir(), "wl", "%d" % os.getpid())
pos = 0
while True:
    if os.path.exists(base + ".out"):
        with open(base + ".out") as f:
            f.seek(pos)
            chunk = f.read()
            pos = f.tell()
        if chunk:
            sys.stdout.write(chunk)
            sys.stdout.flush()
    if os.path.exists(base + ".exit"):
        time.sleep(0.2)
        with open(base + ".exit") as f:
            code = int(f.read().strip() or 1)
        if os.path.exists(base + ".out"):
            with open(base + ".out") as f:
                f.seek(pos)
                sys.stdout.write(f.read())
        sys.exit(code if code >= 0 else 1)
    if os.path.exists(os.path.join(ctl.run_dir(), "stop")):
        sys.exit(1)
    time.sleep(0.5)
