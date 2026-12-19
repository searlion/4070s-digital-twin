# gpu_sim: a fault-injectable twin of this workstation

An interactive stand-in for this PC (RTX 4070 SUPER, Ryzen 5 7600, Ubuntu 24.04)
that an agent can investigate and act on. A scenario injects a fault; the agent
gets a ticket and a shell; a grader scores its diagnosis against ground truth
it never sees.

It is the first step toward a twin of GB300 NVL72 racks. This machine was chosen
because it is the only hardware where simulated output can be checked against
the real thing.

Contents: [quick start](#quick-start), [scenarios](#scenarios),
[3D viewer](#watching-a-run-in-3d), [how it works](#how-it-works),
[realism and gaps](#where-the-realism-comes-from-and-where-it-stops),
[how this was built](#how-this-was-built),
[adapting it to two GB300 NVL72 racks](#adapting-this-to-two-gb300-nvl72-racks).

## Quick start

```bash
./setup.sh                              # once: fetch and build dependencies into this directory
bin/twin list                           # scenarios
bin/twin start xid79_fallen_off_bus     # simulate the history, print the ticket
bin/twin exec -- nvidia-smi             # run a command on the twin
bin/twin exec -- 'journalctl -k -b | grep -i xid'
bin/twin shell                          # or an interactive shell
bin/twin schema                         # the diagnosis format
bin/twin submit diagnosis.json          # grade it
bin/twin stop
```

## Scenarios

| Scenario | Fault | Xid | What the agent has to work out |
|---|---|---|---|
| `xid79_fallen_off_bus` | Marginal PCIe link; card stops answering under load | 79, 154 | Hardware, not software; link errors precede the Xid; reboot only relieves it |
| `xid31_app_fault` | Custom CUDA op reads out of bounds on one batch | 31 | The GPU is healthy; the fault is deterministic and in the application |
| `xid119_gsp_timeout` | GPU firmware stops answering | 119, 154 | Firmware hang, card still on the bus; a reset cannot be attempted, a reboot reloads the firmware |
| `xid79_watchdog_reboot` | The Xid 79 this machine really had on 2026-11-19, replayed line for line; the owner's watchdog then hard-reboots | 79, 154 | The reboot is a consequence; read the previous boot's log; no warning beforehand |
| `thermal_throttle` | Cooling degraded, clocks throttled | none | No error anywhere; read temperature, fan, power and clock reasons |
| `cuda_oom_stale_process` | A forgotten notebook kernel holds GPU memory | none | Not a GPU fault; find and stop the other process |
| `healthy_false_alarm` | Nothing | none | Idle link speed and benign warnings are normal; do nothing |

## Watching a run in 3D

```
bin/twin walk xid79_fallen_off_bus --record   # run the reference debugging session and save a recording
bin/twin viz                                  # http://127.0.0.1:8765/
```

The viewer shows the machine as a 3D model driven by the twin's own state: heat
on the heatsink, fan speed, traffic on the PCIe link, power down the cable,
GPU memory per process, and the application, driver and kernel log as a stack
above the card. A fault shows where it happens (link errors spark on the link,
a lost card goes dark with a broken link, a hung firmware processor glows). The
timeline below carries the events and charts of temperature, power and memory.
The right-hand column replays the debugging session: each command, why it was
run, what it showed, and which part of the machine it looked at, ending with
the diagnosis and its grade.

- `twin viz` also lists the run in progress as a live recording, so you can
  watch an agent work.
- `twin exec --note "<why>" -- <cmd>` and `twin note "<what it showed>"` let an
  agent narrate its own session; the notes appear in the replay.
- `twin record` saves the current run to `viz/recordings/`. Host name, user
  name, MAC addresses and the GPU UUID are replaced unless `--raw` is given.
- `walkthroughs/*.yaml` are reference sessions, one per scenario. Each step
  carries a check on its output, so `twin walk <scenario>` is also the
  regression test for that scenario: it fails if a step no longer shows what
  it is meant to show, or if the reference diagnosis scores under 100.

## How it works

The twin fakes the data sources and runs the real tools on top of them.

1. **State model** (`twin/sim.py`). A one-second-step simulation of the GPU
   (temperature, fan, power, clocks, memory, link, health), the workload, and
   the processes. A scenario's history is simulated up to "now" before the
   agent arrives; after that the simulation follows the wall clock.
2. **Surfaces.** Each is produced from the state and read by an unmodified tool:

   | The agent runs | What answers |
   |---|---|
   | `nvidia-smi` (any flags) | The real binary, loading NVIDIA's Mokka mock NVML library with a profile generated from this card |
   | `journalctl` | The real binary, reading a journal built from this machine's real kernel log plus simulated entries |
   | `dmesg` | The real binary, formatting the simulated ring buffer |
   | `lspci`, `cat /sys/bus/pci/...`, `/proc/driver/nvidia/...` | Real tools; `shim/libtwinfs.so` redirects those paths into a copy of this machine's tree that the simulator edits |
   | `/var/log/kern.log`, `/var/log/syslog` | Copies of the real files with simulated lines appended |
   | `ps`, `kill` | Real; every process the twin shows is a real stand-in process |
   | `python3 train.py ...` | A stand-in that attaches to the simulator, so re-running the job behaves as the fault dictates |
   | `reboot`, `modprobe -r`, `nvidia-smi -r`, `systemctl ...` | Wrappers that ask the simulator; a reboot starts a new boot with this machine's real boot messages |
3. **Grader** (`bin/twin submit`). Scores category, component, Xid list and
   action, and deducts for harmful steps found in the command transcript
   (for example rebooting a healthy machine). The free-text summary and the
   expected evidence are returned for a human or model judge.

## Writing a scenario

A scenario is one YAML file in `scenarios/`. The parts:

- `ticket`: what the user reports.
- `history_s`: how much past to simulate.
- `workload`: the job, its log, memory, utilisation and speed.
- `hardware`: state that survives a reboot (for example `gpu.rth_scale: 3.4`).
- `extra_procs`: other processes on the GPU.
- `units`: systemd units to report in a given state (for example a watchdog
  the owner switched off).
- `incident`: a `trigger` (`runtime_s`, `step`) and a `timeline` of steps, each a
  list of `kmsg`, `log`, `applog`, `set`, `aer`, `crash_workload`, `replay` (a
  recorded kernel trace from `profiles/<name>/traces/`, with its timing) and
  `reboot`. With `repeat: true` it fires again after a restart.
- `live`: lines that keep appearing while a condition holds.
- `on`: what a command triggers (for example each `nvidia-smi` call during a
  firmware hang logs another Xid 119).
- `truth`: accepted answers, penalties and the evidence a good answer cites.

Placeholders: `{pid}` `{uuid}` `{bdf}` `{bdf_short}` `{port}` `{host}` `{home}` `{step}` `{seq}` `{mono}`.

Add a reference session in `walkthroughs/` for every scenario. It is the test
that the scenario still produces the evidence its `truth` block claims.

## Where the realism comes from, and where it stops

| Element | Source | Confidence |
|---|---|---|
| `nvidia-smi` field values and layout | Real binary; profile generated from an NVML recording of this card | Mokka's own diff: 96.7% of fields present, 98.8% of comparable values equal, before the fixes below |
| Kernel log history and boot sequence | This machine's journal | Real |
| PCI tree, `/proc/driver/nvidia` | Copied from this machine | Real (config space is 64 bytes until `capture/capture_root.sh` is run) |
| Xid line prefix, Xid 79, 119 and 154 text, GSP RPC history table | Driver source at the installed version (595.99.02) | Format strings taken from source |
| Kernel lines of an Xid 79 (389 driver lines in 8 ms, then the watchdog's shutdown) | This machine's journal for 2026-11-19, kept in `profiles/rtx4070s/traces/` | Real, replayed with its timing |
| `/var/log/desktop-blackbox.log` readings | Written by the simulator in the real logger's format | Format real; full-load figures set to the real 76 to 78 C and about 210 W |
| Xid 31 message body | Public logs from GSP-firmware drivers; the body is printed by closed firmware | Not verified on this driver |
| PCIe AER lines | Mainline kernel format | Not verified on kernel 7.0 |
| `nvidia-smi` text for a lost GPU and for a refused reset | Public reports | Wording not verified on this driver |
| Display errors after a lost GPU (`Flip event timeout`, Xorg `WAIT`) | Public logs | Plausible, not verified |
| Thermal and power dynamics | A first-order model; steady state set from this machine's black-box log | Steady state matches; the time constant is not fitted |

A blind test (an agent given only the ticket and `twin exec`) scored 100 of 100
on `xid79_fallen_off_bus`, and its review found leaks that have since been
closed: the scenario name in the simulator's command line, real log lines
newer than the simulated history, the HDMI audio function still answering
after the card was lost, missing checkpoint files, and file times that did not
match the log. Still open from that review:

- `ps` shows the harness and the stand-in desktop processes next to the real
  ones, and `which nvidia-smi` shows the wrapper path.
- `train.py` is a stub; reading it gives the twin away.
- `sudo` does not elevate, so `lspci -vv` prints `Capabilities: <access denied>`
  and `dmidecode` prints nothing.
- The root port still reports its link as up after the card is lost.
- All of these go away, or become fixable, once the twin runs in a container.

Known gaps:

- **No isolation yet.** There is no container runtime on this machine, so the
  twin runs in the host's namespace. Paths that are not redirected show the real
  machine, which is correct for a twin of this machine but would not be for a
  GB300. `kill`, `pkill` and `killall` inside the twin can only signal processes
  the twin started; nothing else limits what a command can do. Do not point an
  unsupervised agent at it until it runs in a container.
- Stand-in processes have real start times, so `ps` shows a job that the log
  says ran for an hour as seconds old.
- `dmesg -T` is offset after a simulated reboot; `dmesg -w` does not follow.
- CUDA does not run. The workload is a stand-in; an agent cannot write and run
  its own GPU test program.
- The journal holds the kernel log only, plus the user-space lines a scenario
  adds. `journalctl -u <unit>` is empty.
- `sensors`, `smartctl` and `nvme` are not installed on this machine, so they are
  absent from the twin too. Host faults (disk, memory, CPU) are not modelled yet.
- `nvidia-smi` was fixed in three places where the mock differed from the card:
  ECC shows `N/A` (patch in `patches/`), process types and the recovery action
  are corrected in the wrapper, and `dmon`/`pmon` are rendered by the wrapper
  because the mock does not implement the calls they use.

## Layout

```
bin/twin            harness
twin/               simulator and harness code
shim/               libtwinfs (path redirect), command wrappers, stand-in workload
scenarios/          fault scenarios with ground truth
walkthroughs/       reference debugging sessions with checks (regression tests, and the viewer's recordings)
viz/                3D viewer (plain HTML and JS) and saved recordings
profiles/rtx4070s/  Mokka profile and the baseline captured from this machine
capture/            capture scripts (driver surfaces, host snapshot, root extras)
patches/            changes to third-party code
third_party/        Mokka and the NVIDIA open kernel module source (fetched by setup.sh)
```

## How this was built

The order the work was done in, with what each step established.

1. **Survey of what exists.** No public twin of a GB300 rack was found. Three
   things were worth building on:
   - NVIDIA's Mokka `nvml-mock` (in `k8s-test-infra`): a mock
     `libnvidia-ml.so` that the real `nvidia-smi` loads, a capture tool that
     turns a real card into a profile, and shipped GB200 and GB300 profiles.
   - The open kernel module source at the installed driver version, for the
     exact format strings of Xid lines.
   - NVIDIA's Xid catalog spreadsheet, for which Xids apply to which platform,
     what each means and what action it calls for.
2. **Choice of form.** An interactive sandbox was chosen over static log
   bundles, because a diagnosis depends on follow-up questions and on what
   happens after an action such as a reboot. The design rule that followed:
   fake the data sources and run the real tools on them, so output formats are
   right by construction.
3. **Inventory of the machine**, and its limits. There is no container runtime
   here, so the twin runs in the host's namespace with path redirection.
4. **`nvidia-smi` first.** A recording of the card's NVML calls was turned into
   a Mokka profile. Mokka's own comparison of real and mock output gave 96.7%
   of fields present and 98.8% of comparable values equal. Three differences
   were then fixed (ECC, process types and recovery action, `dmon`/`pmon`).
5. **The rest of the host.** A snapshot of the PCI sysfs tree and
   `/proc/driver/nvidia`, read through an `LD_PRELOAD` path redirect
   (`shim/libtwinfs.c`, derived from Mokka's `libmockfs`). `lspci -vv` over the
   snapshot matched the real output with no differing lines.
6. **Logs.** The real kernel journal of the current boot is the history;
   simulated entries are added and the result is written as real journal files
   with `systemd-journal-remote`, so the real `journalctl` and `dmesg` read
   them.
7. **The simulator.** A one-second state model with a first-order thermal
   model, a stand-in workload that writes a real training log, real stand-in
   processes, and handlers for actions (reboot, GPU reset, driver unload,
   restarting the job).
8. **Scenarios and grading.** Faults as YAML with a ticket, a timeline and a
   ground truth; a grader for category, component, Xid list and action, with
   penalties for harmful steps.
9. **Blind test.** An agent given only the ticket and `twin exec` scored 100 of
   100 on Xid 79. Its realism review was worth more than the score; see the
   list of leaks above.
10. **Real data replaces invented data.** This machine's own journal held a
    real Xid 79 from 2026-11-19. It replaced the three lines written from the
    driver source with the 389 lines that really occur, and it became a
    scenario of its own. The machine's black-box log set the full-load
    temperature and power.
11. **Reference walkthroughs, recorder and viewer.** One checked debugging
    session per scenario, a recording format, and the 3D replay.

What the build taught, in order of how much it matters for the next one:

- **Documentation gives the cause; real logs give the texture.** A scenario
  written from documentation had the right Xid and the wrong surroundings: too
  few lines, an invented lead-up, guessed temperatures. Real incident logs
  rarely state their cause. Use documentation for what is injected and real
  traces for what it looks like.
- **A blind agent's review finds what the author cannot.** Run one as soon as a
  scenario works end to end, and ask it for a realism review as well as a
  diagnosis.
- **Most leaks came from the host, not from the simulation.** Real processes,
  real logs newer than the simulated history, real paths. Isolation should
  come first on the next build, not last.
- **Checks on the reference session catch false claims.** Three times a step's
  check failed because the scenario did not produce what its ground truth said
  it would. Each was a scenario bug that no other test would have found.
- **Say where each element comes from.** The confidence table above is the
  honest summary of the twin; keep one for every twin.

Not done: container isolation, host faults (disk, memory, CPU), breadth across
the Xid catalog, fitting the thermal time constant, and a full PCI
configuration space (run `sudo bash capture/capture_root.sh`).

Third-party material: `shim/libtwinfs.c` is derived from Mokka (Apache-2.0) and
says so in its header; `patches/` holds one change to Mokka; `viz/vendor/`
holds three.js (MIT) with its licence.

## Adapting this to two GB300 NVL72 racks

This is a plan, not a result. It assumes the situation as it stands:

- Two NVL72 racks, with their hardware and network details known.
- Access is to logs and metrics only. The platform team will push whatever is
  needed into the logs. There is no shell on the nodes.
- The agent under evaluation will have the same access, so it diagnoses and
  recommends; it does not act.
- The target is in-band GPU errors: what the host sees (Xid lines, driver and
  kernel messages, GPU and NVLink counters, job output including NCCL).

### What changes

| | This twin | The rack twin |
|---|---|---|
| Agent's interface | A shell on one machine | Queries on a log store and a metrics store, plus a topology lookup |
| Scale | One GPU | 144 GPUs in two racks, and the jobs that span them |
| State | One GPU, one job | A topology graph; a fault at one node of the graph spreads along its edges |
| Fake sources | NVML, sysfs, journal | Per-node log streams, metric series, job output, snapshots taken on a fault |
| Real tools on top | `nvidia-smi`, `journalctl`, `lspci` | The same log and metrics products the live cluster uses |
| Actions | Reboot, reset, kill, restart | None; recommendations are graded |
| Isolation problem | The host leaks through | None: every line the agent can read was written by the simulator |
| Main fidelity risk | Tool output formats | How a fault spreads, and how much ordinary noise surrounds it |

The rack twin is simpler in one way: no path redirection, no command
wrappers, no stand-in processes. The work moves into the topology model and
into matching the real cluster's log and metric streams.

### Design

```
topology (racks, trays, GPUs, NVLink ports, NICs, jobs)
        │
   fault scenario ──► state model ──► spread rules (who else sees it, and when)
        │
   emitters: kernel log per node · GPU and NVLink metrics · job output (NCCL)
             · fault-time snapshots · collector heartbeats
        │
   a real log store and a real metrics store, same products as the live cluster
        │
   agent tools: query logs · query metrics · look up topology · submit diagnosis
```

- **Topology.** Take it from the cluster's own inventory, not from this
  document. The facts that shape the model: each rack has 72 GPUs in compute
  trays of four, joined by NVLink through the rack's switch trays; NVLink does
  not leave the rack; the two racks talk over the cluster network. So a job
  inside one rack and a job across both racks fail differently for the same
  fault, and the twin must model both.
- **Spread rules.** For each fault family, write down who sees what, and in
  what order: the faulty GPU's node, its NVLink peers, the other ranks of the
  same job, the other jobs on the same tray. These rules are the part that
  documentation describes least, so each should cite the real incident it was
  taken from, or be marked as assumed.
- **Emitters write what the platform team pushes.** Same fields, same labels,
  same scrape interval, same line format. Mokka's GB300 profile can render
  `nvidia-smi` text for the fault-time snapshots.
- **Scenario format.** Keep this repository's YAML and add a `target` (rack,
  tray, GPU, link or job) and the jobs running at the time. The ground truth
  gains the location of the fault and the set of victims.

### Fault families, in the order to build them

| Family | Injected at | In-band signature | Who else sees it |
|---|---|---|---|
| GPU lost or fatal memory error (Xid 79; Xid 48, 94, 95) | One GPU | Xid on one node, metrics for that GPU stop or flag errors | Every other rank of its job fails with NCCL errors seconds later |
| NVLink fault (Xid 74 and the 144 to 150 group, which the catalog decodes on its own sheet) | One link or one switch tray | Xid on both ends, link error counters rising beforehand | Several GPUs in one rack, across jobs |
| Firmware hang (Xid 119, 120) | One GPU | Timeouts repeating, GPU still present | Its job stalls without crashing; peers time out later |
| Application fault (Xid 13, 31, 43) | One job | Xid naming the job's process, on healthy GPUs | Only that job; recurs at the same step |
| Network fault between racks | One NIC, cable or switch port | No Xid; NCCL transport errors, NIC counters | Only jobs that span both racks |
| Cooling or power degradation | One tray or one loop | No Xid; temperature up, clocks and power down | Follows the plumbing, not the job |
| Memory exhaustion | One job or one stale process | Out-of-memory in job output, no Xid | Nobody |
| Nothing wrong | Nowhere | Benign Xids, correctable error counts under threshold | Nobody |

The first and fifth are the pair to build first: the same NCCL errors appear
in both, and the agent has to tell a GPU fault from a network fault by where
the Xid is, or by its absence.

NCCL messages are printed by the application. If job output is not collected,
take their text from the NCCL source and mark it unverified.

### What to ask the platform team for

1. **Once per node type:** full `nvidia-smi -q -x`, `nvidia-smi nvlink` status
   and counters, `lspci -vvv`, an NVML recording made with Mokka's capture
   tool, driver and firmware versions. As whole files, not as log lines.
2. **Continuously:** the unfiltered kernel log of every node; GPU metrics
   including NVLink error counters at 30 seconds or finer; job output with a
   mapping from job to node to GPU; a collector heartbeat.
3. **On every Xid or job failure:** an automatic snapshot pushed with the
   event's identifier (`nvidia-smi -q`, NVLink counters, the kernel log tail).
4. **For past incidents:** the ticket or RMA outcome, which is the only ground
   truth a real incident has.
5. **For the healthy state:** a day of everything above from a period with no
   faults, to set the noise level.

Before any of it is copied to another machine, confirm that this is allowed.

### Checking it without being able to inject faults

Nothing can be injected on the real racks, so each fault family is only as
verified as the real incidents behind it. Four checks are still possible:

- **Replay.** Store each real incident as a trace, as
  `profiles/rtx4070s/traces/` does here, and build the scenario around it.
- **Held-out incidents.** Keep some real incidents out of the build. Give the
  agent the real logs of one, then the twin's version of the same fault. The
  diagnosis and the path to it should match.
- **Healthy baseline.** Compare line rates per source and metric distributions
  between a simulated healthy day and a real one.
- **Tell-apart test.** Give a reviewer agent an excerpt and ask whether it is
  real or simulated, and why. Its reasons are the list of things to fix.

Keep a confidence table like the one above: for every emitter and every spread
rule, real, taken from source, or assumed.

### Grading

Add to the four checks used here: the location of the fault (GPU, tray, link
or job), the set of victims, and whether the answer separates the cause from
its victims. Replace the action list with what an operator can do: drain a
node, restart a job, reset a GPU, reseat or replace a cable or a tray, return
a part, change the driver, do nothing. Penalise draining healthy nodes and
blaming a victim.

### What to reuse from this repository

- Reuse: the simulation loop and event stamping (`twin/sim.py`), scenario
  YAML and its timeline actions including `replay`, the grader and transcript
  (`twin/cli.py`), reference walkthroughs as regression tests, the recording
  format (`twin/record.py`), the blind-test method, and the viewer's timeline,
  log strip and step replay.
- Replace: the 3D model (a rack view: trays, GPUs, links, jobs as overlays),
  the single-GPU state with the topology graph, and the surfaces with the
  emitters above.
- Drop: `shim/` (path redirect, command wrappers, stand-in workload), the host
  captures, reboot handling.

### Order of work

1. Agree the data list with the platform team and receive one healthy day and
   the static captures. Done when a simulated healthy node's kernel log and
   metrics pass the baseline comparison.
2. Topology model and two fault families (GPU lost, network fault between
   racks), each with a reference walkthrough. Done when a blind agent can tell
   them apart and its review finds no leak.
3. Replay of the real incidents available, and the remaining fault families.
4. Held-out incident test and the tell-apart test.
5. Rack view in the viewer.

### Risks

- The kernel log may be filtered before it is stored. A twin built from
  filtered logs teaches the agent a cleaner world than the real one.
- Old metrics may be downsampled, which removes the seconds around a fault.
- A badly faulted node may stop sending logs. The twin should reproduce that
  silence, and the heartbeat is what lets the agent notice it.
- Two racks produce few real faults. Most families will rest on documentation
  until an incident of that kind occurs; the confidence table should say so.
