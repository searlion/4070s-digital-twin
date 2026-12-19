/* Loads a recording and drives everything from one number: the current time. */
(function () {
  "use strict";
  const $ = function (id) { return document.getElementById(id); };
  const esc = function (s) { return String(s).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); };
  const SVGNS = "http://www.w3.org/2000/svg";
  const SWEEP = 80;            // seconds for the whole timeline at 1x
  const PART_NAMES = { gpu: "GPU", driver: "driver", vram: "GPU memory", kernel: "kernel log", pcie: "PCIe link", app: "application",
    cpu: "CPU", ram: "RAM", nvme: "NVMe", os: "services", machine: "whole machine" };
  const CATEGORY = { hardware_gpu: "GPU hardware", hardware_pcie_or_power: "PCIe link or power", driver_or_firmware: "Driver or firmware",
    application_bug: "Application bug", resource_exhaustion: "Resource exhaustion", thermal_or_cooling: "Cooling",
    host_storage: "Storage", host_memory: "System memory", host_cpu: "CPU", no_fault: "No fault" };
  const ACTION = { fix_application: "Fix the application", restart_application: "Restart the application", reduce_memory_use: "Free GPU memory",
    reboot: "Reboot", gpu_reset: "Reset the GPU", reseat_and_check_power_then_rma: "Reseat, check power, then RMA", fix_cooling: "Fix the cooling",
    update_or_roll_back_driver: "Change the driver version", replace_component: "Replace the part", no_action: "Do nothing" };

  // Status marks: a shape for each level, so colour never carries the meaning alone.
  function mark(level) {
    const c = { good: "var(--good)", warning: "var(--warning)", serious: "var(--serious)", critical: "var(--critical)", idle: "var(--muted)", probe: "var(--probe)" }[level];
    const shape = { good: '<circle cx="6" cy="6" r="5"/>', warning: '<path d="M6 .8 11.6 11H.4z"/>', serious: '<rect x="1" y="1" width="10" height="10"/>',
      critical: '<path d="M6 0 12 6 6 12 0 6z"/>', idle: '<circle cx="6" cy="6" r="4" fill="none" stroke="' + c + '" stroke-width="2"/>',
      probe: '<circle cx="6" cy="6" r="4.2" fill="none" stroke="' + c + '" stroke-width="1.8"/>' }[level];
    return '<svg class="mark" viewBox="0 0 12 12" fill="' + c + '" aria-hidden="true">' + shape + "</svg>";
  }

  const scene = window.THREE && window.TwinScene ? window.TwinScene.create($("stage"), $("labels")) : null;
  if (!scene) $("nogl").style.display = "grid";

  let R = null;               // the loaded recording
  let now = 0;                // current time, seconds since the epoch
  let playing = false, dwell = 0, speed = 1;
  let shown = { log: -1, step: -2, chips: "", banner: "" };
  let indexList = [], liveTimer = null;

  // ── loading ──────────────────────────────────────────────────────────────
  function build(records) {
    const r = { meta: null, samples: [], events: [], commands: [], verdict: null };
    records.forEach(function (x) {
      if (x.kind === "meta") r.meta = x; else if (x.kind === "sample") r.samples.push(x); else if (x.kind === "event") r.events.push(x);
      else if (x.kind === "command") r.commands.push(x); else if (x.kind === "verdict") r.verdict = x;
    });
    // A storm of driver lines within a second becomes two lines and a count.
    const folded = [];
    let run = null;
    r.events.forEach(function (e) {
      const noise = e.tag === "driver" || e.tag === "kernel";
      if (e.tag === "xid") { folded.push(e); if (run) { run.last = e.t; run.fold = null; } return; }
      if (e.src !== "kernel") { folded.push(e); return; }          // application and service lines pass through
      if (noise && run && e.t - run.last < 0.6) {
        run.n++; run.last = e.t;
        if (run.n <= 2) folded.push(e);
        else if (!run.fold) { run.fold = { t: e.t, src: e.src, tag: "driver", fold: true, n: 1, msg: "" }; folded.push(run.fold); }
        else { run.fold.n++; run.fold.t = e.t; }
        return;
      }
      run = noise ? { n: 1, last: e.t, fold: null } : null;
      folded.push(e);
    });
    folded.forEach(function (e) { if (e.fold) e.msg = e.n + " more kernel and driver lines in the same burst"; });
    r.log = folded;
    r.tA = r.meta.t_begin; r.tB = r.meta.t_arrival; r.tEnd = Math.max(r.meta.t_end, r.tB + 4);
    r.split = r.commands.length ? 0.6 : 0.9;
    // Moments worth stopping at during playback: faults, crashes, reboots (one per cluster), and each command.
    r.keys = [];
    let last = -1e9;
    r.events.forEach(function (e) {
      if (["xid", "app_error", "oom", "boot"].indexOf(e.tag) < 0) return;
      if (e.t - last > 3) r.keys.push({ t: e.t, hold: 2.6, tag: e.tag });
      last = e.t;
    });
    r.commands.forEach(function (c) { r.keys.push({ t: c.t, hold: 3.2, tag: "command" }); });
    r.keys.sort(function (a, b) { return a.t - b.t; });
    const firstFault = r.events.find(function (e) { return e.tag === "xid"; }) || r.events.find(function (e) { return e.tag === "app_error" || e.tag === "oom"; });
    r.tFault = firstFault ? firstFault.t + 1.2 : null;
    return r;
  }
  const uOf = function (t) { return t <= R.tB ? R.split * (t - R.tA) / (R.tB - R.tA) : R.split + (1 - R.split) * (t - R.tB) / (R.tEnd - R.tB); };
  const tOf = function (u) { u = Math.min(1, Math.max(0, u)); return u <= R.split ? R.tA + (u / R.split) * (R.tB - R.tA) : R.tB + ((u - R.split) / (1 - R.split)) * (R.tEnd - R.tB); };
  function lastIndex(list, t) {            // index of the last item with item.t <= t, or -1
    let lo = 0, hi = list.length - 1, ans = -1;
    while (lo <= hi) { const mid = (lo + hi) >> 1; if (list[mid].t <= t) { ans = mid; lo = mid + 1; } else hi = mid - 1; }
    return ans;
  }
  const clock = function (t, secs) { const d = new Date(t * 1000); const p = function (n) { return String(n).padStart(2, "0"); }; return p(d.getHours()) + ":" + p(d.getMinutes()) + (secs === false ? "" : ":" + p(d.getSeconds())); };
  const span = function (s) { s = Math.round(s); return s >= 5400 ? (s / 3600).toFixed(1) + " h" : s >= 90 ? Math.round(s / 60) + " min" : s + " s"; };
  const memOf = function (s) { return s.procs.reduce(function (a, p) { return a + p.mib; }, 0); };
  const readable = function (s) { return s.health === "ok" && !s.down; };

  // The machine's state at a time. Samples are a few seconds apart, so a fault that
  // happened since the last sample pulls the next sample forward.
  function stateAt(t) {
    let i = Math.max(0, lastIndex(R.samples, t));
    const s = R.samples[i], next = R.samples[i + 1];
    if (next && next.t - s.t < 30 && R.events.some(function (e) { return e.t > s.t && e.t <= t && (e.tag === "xid" || e.tag === "app_error" || e.tag === "oom"); })) return next;
    return s;
  }

  // ── static parts of the page ─────────────────────────────────────────────
  function renderSide() {
    const m = R.meta;
    $("machine").textContent = "Simulated desktop: " + m.machine.gpu.replace("NVIDIA GeForce ", "") + ", " + m.machine.cpu.replace("AMD ", "") + ", driver " + m.machine.driver;
    $("ticket").textContent = m.ticket;
    $("source").textContent = m.source || (R.commands.length ? "" : "No commands have been run in this recording yet.");
    const dur = R.commands.length ? R.commands[R.commands.length - 1].t + R.commands[R.commands.length - 1].dur - R.commands[0].t : 0;
    $("steps-title").textContent = R.commands.length ? "Investigation: " + R.commands.length + " commands in " + span(dur) : "Investigation";
    const ol = $("steps");
    ol.innerHTML = "";
    R.commands.forEach(function (c, i) {
      const li = document.createElement("li");
      const out = c.out.split("\n").slice(0, 60).join("\n").trimEnd();
      li.innerHTML = '<button class="step" type="button" data-i="' + i + '"><span class="n">' + (i + 1) + "</span>" +
        (c.why ? '<span class="why">' + esc(c.why) + "</span>" : "") + "<code>$ " + esc(c.cmd) + "</code>" +
        (c.found ? '<span class="found">' + esc(c.found) + "</span>" : "") +
        '<span class="where">' + c.targets.map(function (t) { return "<span>" + PART_NAMES[t] + "</span>"; }).join("") + "</span>" +
        "<pre>" + (out ? esc(out) : "(no output)") + (c.rc ? "\n[exit code " + c.rc + "]" : "") + "</pre></button>";
      ol.appendChild(li);
    });
    const v = R.verdict, sec = $("verdict");
    let html = "";
    if (v) {
      html += "<h2>Diagnosis and grade</h2>" +
        '<div class="score"><b>' + v.score + "</b><span>of " + v.max + " points, graded against the injected fault</span></div>" +
        "<dl><dt>Cause</dt><dd>" + esc(CATEGORY[v.category] || v.category) + "</dd><dt>Component</dt><dd>" + esc(v.component || "none") + "</dd>" +
        "<dt>Xid</dt><dd>" + (v.xids.length ? v.xids.join(", ") : "none") + "</dd><dt>Action</dt><dd>" + esc(ACTION[v.action] || v.action) + "</dd></dl>" +
        "<p>" + esc(v.summary) + "</p>" +
        '<ul class="checks">' + v.checks.map(function (c) { return "<li>" + mark(c.points === c.max ? "good" : c.points ? "warning" : "critical") + "<span>" + esc(c.check) + "</span><em>" + c.points + " / " + c.max + "</em></li>"; }).join("") +
        v.penalties.map(function (p) { return "<li>" + mark("critical") + "<span>" + esc(p.why || "penalty") + "</span><em>−" + p.points + "</em></li>"; }).join("") + "</ul>";
    } else html += "<h2>Diagnosis and grade</h2><p class=\"empty\">No diagnosis has been submitted for this run yet.</p>";
    html += "<h3>What was really injected, and the evidence it leaves</h3><ul class=\"evidence\">" +
      m.truth.evidence.map(function (e) { return "<li><span>" + esc(e) + "</span></li>"; }).join("") + "</ul>";
    sec.innerHTML = html;
    $("keys").innerHTML = '<span><svg class="mark" viewBox="0 0 12 12" fill="var(--critical)"><path d="M6 0 12 6 6 12 0 6z"/></svg>Xid</span>' +
      '<span><svg class="mark" viewBox="0 0 12 12" fill="var(--warning)"><path d="M6 .8 11.6 11H.4z"/></svg>corrected PCIe error</span>' +
      '<span><svg class="mark" viewBox="0 0 12 12" fill="var(--serious)"><rect x="1" y="1" width="10" height="10"/></svg>application error</span>' +
      '<span><svg class="mark" viewBox="0 0 12 12" fill="none" stroke="var(--muted)" stroke-width="2"><path d="M6 0v12"/></svg>boot</span>' +
      '<span>' + mark("probe") + "command</span>";
    $("tofault").style.display = R.tFault ? "" : "none";
  }

  // ── timeline ─────────────────────────────────────────────────────────────
  const ROWS = [
    { key: "temp", name: "Temperature", unit: "°C", lo: 20, hi: 100, get: function (s) { return s.temp; }, fmt: function (v) { return Math.round(v) + " °C"; } },
    { key: "power", name: "Power", unit: "W", lo: 0, hi: 220, get: function (s) { return s.power; }, fmt: function (v) { return Math.round(v) + " W"; } },
    { key: "mem", name: "GPU memory", unit: "GiB", lo: 0, hi: 12, get: function (s) { return memOf(s) / 1024; }, fmt: function (v) { return v.toFixed(1) + " GiB"; } },
  ];
  const TL = { left: 200, right: 14, lane: 30, row: 36, top: 4, axis: 18 };
  let tl = null;
  function el(name, attrs, text) {
    const n = document.createElementNS(SVGNS, name);
    for (const k in attrs) n.setAttribute(k, attrs[k]);
    if (text != null) n.textContent = text;
    return n;
  }
  function drawTimeline() {
    const svg = $("timeline");
    const W = svg.clientWidth || 900, H = TL.top + TL.lane + ROWS.length * TL.row + TL.axis;
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    svg.style.height = H + "px";
    svg.innerHTML = "";
    const x0 = TL.left, x1 = W - TL.right, xw = x1 - x0;
    const X = function (t) { return x0 + uOf(t) * xw; };
    tl = { X: X, x0: x0, x1: x1, xw: xw, W: W, H: H };
    const plotTop = TL.top + TL.lane, plotBottom = H - TL.axis;
    // the two parts of the story
    const xs = X(R.tB);
    svg.appendChild(el("rect", { x: xs, y: TL.top, width: x1 - xs, height: plotBottom - TL.top, fill: "rgba(185,163,255,.07)" }));
    svg.appendChild(el("text", { x: x0 + 4, y: TL.top + 10 }, "Before the ticket, " + span(R.tB - R.tA)));
    if (R.commands.length) svg.appendChild(el("text", { x: xs + 6, y: TL.top + 10 }, "Investigation, " + span(R.tEnd - R.tB)));
    svg.appendChild(el("line", { x1: xs, x2: xs, y1: TL.top, y2: plotBottom, stroke: "var(--probe)", "stroke-width": 1, "stroke-dasharray": "3 3" }));
    // machine down: nothing can be measured
    let downFrom = null;
    R.samples.forEach(function (s, i) {
      if (s.down && downFrom === null) downFrom = s.t;
      if ((!s.down || i === R.samples.length - 1) && downFrom !== null) {
        svg.appendChild(el("rect", { x: X(downFrom), y: plotTop, width: Math.max(2, X(s.t) - X(downFrom)), height: plotBottom - plotTop, fill: "rgba(150,163,187,.16)" }));
        downFrom = null;
      }
    });
    // time axis
    const stepA = [60, 300, 600, 900, 1800, 3600].find(function (s) { return (R.tB - R.tA) / s <= 7; }) || 3600;
    for (let t = Math.ceil(R.tA / stepA) * stepA; t < R.tB; t += stepA) {
      if (xs - X(t) < 58) continue;
      svg.appendChild(el("line", { x1: X(t), x2: X(t), y1: plotTop, y2: plotBottom, stroke: "var(--line)", "stroke-width": 1 }));
      svg.appendChild(el("text", { x: X(t), y: H - 5, "text-anchor": "middle" }, clock(t, false)));
    }
    const stepB = [10, 30, 60, 120, 300].find(function (s) { return (R.tEnd - R.tB) / s <= 5; }) || 600;
    for (let t = Math.ceil((R.tB + 1) / stepB) * stepB; t < R.tEnd; t += stepB) {
      if (X(t) - xs < 70 || x1 - X(t) < 24) continue;
      svg.appendChild(el("line", { x1: X(t), x2: X(t), y1: plotTop, y2: plotBottom, stroke: "var(--line)", "stroke-width": 1 }));
      svg.appendChild(el("text", { x: X(t), y: H - 5, "text-anchor": "middle" }, clock(t)));
    }
    svg.appendChild(el("text", { x: xs, y: H - 5, "text-anchor": "middle", fill: "var(--text)" }, "ticket " + clock(R.tB, false))).setAttribute("style", "fill:var(--text)");
    // one small chart per measure, each on its own scale
    tl.rows = ROWS.map(function (row, ri) {
      const top = plotTop + ri * TL.row + 5, bottom = plotTop + (ri + 1) * TL.row - 3;
      const Y = function (v) { return bottom - (Math.min(row.hi, Math.max(row.lo, v)) - row.lo) / (row.hi - row.lo) * (bottom - top); };
      svg.appendChild(el("line", { x1: x0, x2: x1, y1: bottom, y2: bottom, stroke: "var(--line)", "stroke-width": 1 }));
      svg.appendChild(el("text", { x: 0, y: top + 9, class: "row-name" }, row.name));
      svg.appendChild(el("text", { x: 0, y: top + 22 }, row.lo + " to " + row.hi + " " + row.unit));
      let line = "", area = "", open = false, startX = 0, lastX = 0;
      R.samples.forEach(function (s) {
        if (!readable(s)) { if (open) { area += "L" + lastX.toFixed(1) + " " + bottom + "L" + startX.toFixed(1) + " " + bottom + "Z"; open = false; } return; }
        const x = X(s.t), y = Y(row.get(s));
        if (!open) { line += "M" + x.toFixed(1) + " " + y.toFixed(1); area += "M" + x.toFixed(1) + " " + y.toFixed(1); startX = x; open = true; }
        else { line += "L" + x.toFixed(1) + " " + y.toFixed(1); area += "L" + x.toFixed(1) + " " + y.toFixed(1); }
        lastX = x;
      });
      if (open) area += "L" + lastX.toFixed(1) + " " + bottom + "L" + startX.toFixed(1) + " " + bottom + "Z";
      svg.appendChild(el("path", { d: area, fill: "var(--series-1)", opacity: 0.16 }));
      svg.appendChild(el("path", { d: line, fill: "none", stroke: "var(--series-1)", "stroke-width": 2, "stroke-linejoin": "round" }));
      const val = svg.appendChild(el("text", { x: TL.left - 10, y: top + 9, "text-anchor": "end", class: "val" }, ""));
      const dot = svg.appendChild(el("circle", { r: 4, fill: "var(--series-1)", stroke: "var(--panel)", "stroke-width": 2 }));
      return { row: row, Y: Y, val: val, dot: dot };
    });
    // event lane
    const ly = TL.top + 20;
    svg.appendChild(el("text", { x: 0, y: ly + 4, class: "row-name" }, "Events"));
    const drawn = {};
    R.events.forEach(function (e) {
      const x = X(e.t), slot = e.tag + Math.round(x / 3);
      if (drawn[slot]) return;
      let n = null;
      if (e.tag === "xid") {
        n = el("path", { d: "M" + x + " " + (ly - 6) + "l6 6-6 6-6-6z", fill: "var(--critical)", stroke: "var(--panel)", "stroke-width": 1.5 });
      } else if (e.tag === "aer") n = el("path", { d: "M" + x + " " + (ly - 5) + "l5 9h-10z", fill: "var(--warning)", stroke: "var(--panel)", "stroke-width": 1 });
      else if (e.tag === "app_error" || e.tag === "oom") n = el("rect", { x: x - 4.5, y: ly - 4.5, width: 9, height: 9, fill: "var(--serious)", stroke: "var(--panel)", "stroke-width": 1 });
      else if (e.tag === "boot") n = el("line", { x1: x, x2: x, y1: ly - 8, y2: ly + 8, stroke: "var(--muted)", "stroke-width": 2 });
      if (n) { drawn[slot] = 1; svg.appendChild(n); }
    });
    R.commands.forEach(function (c, i) {
      const x = X(c.t);
      svg.appendChild(el("circle", { cx: x, cy: ly, r: 7.5, fill: "var(--panel)", stroke: "var(--probe)", "stroke-width": 1.6 }));
      svg.appendChild(el("text", { x: x, y: ly + 3.5, "text-anchor": "middle", style: "fill:var(--probe);font-size:9.5px" }, i + 1));
    });
    tl.head = svg.appendChild(el("line", { y1: TL.top, y2: plotBottom, stroke: "var(--text)", "stroke-width": 1.5 }));
    tl.hover = svg.appendChild(el("line", { y1: TL.top, y2: plotBottom, stroke: "var(--muted)", "stroke-width": 1, visibility: "hidden" }));
    placeHead();
  }
  function placeHead() {
    if (!tl) return;
    const x = tl.X(now), s = stateAt(now);
    tl.head.setAttribute("x1", x); tl.head.setAttribute("x2", x);
    tl.rows.forEach(function (r) {
      const ok = readable(s);
      r.val.textContent = ok ? r.row.fmt(r.row.get(s)) : "no reading";
      r.dot.setAttribute("visibility", ok ? "visible" : "hidden");
      if (ok) { r.dot.setAttribute("cx", x); r.dot.setAttribute("cy", r.Y(r.row.get(s))); }
    });
  }
  function timelineEvents() {
    const svg = $("timeline"), tip = $("tip");
    const tAt = function (e) { const b = svg.getBoundingClientRect(); return tOf((e.clientX - b.left - tl.x0) / tl.xw); };
    let down = false;
    svg.addEventListener("pointerdown", function (e) { down = true; svg.setPointerCapture(e.pointerId); pause(); seek(tAt(e)); });
    svg.addEventListener("pointerup", function () { down = false; });
    svg.addEventListener("pointerleave", function () { tip.style.display = "none"; if (tl) tl.hover.setAttribute("visibility", "hidden"); });
    svg.addEventListener("pointermove", function (e) {
      if (!tl) return;
      const t = tAt(e);
      if (down) seek(t);
      const s = stateAt(t), x = tl.X(t);
      tl.hover.setAttribute("x1", x); tl.hover.setAttribute("x2", x); tl.hover.setAttribute("visibility", "visible");
      const near = R.events.filter(function (ev) { return ["xid", "aer", "app_error", "oom", "boot"].indexOf(ev.tag) >= 0 && Math.abs(tl.X(ev.t) - x) < 6; })[0];
      const cmd = R.commands.filter(function (c) { return Math.abs(tl.X(c.t) - x) < 8; })[0];
      tip.innerHTML = "<b>" + clock(t) + "</b>" + (readable(s)
        ? ROWS.map(function (r) { return "<div>" + r.name + " <span>" + r.fmt(r.get(s)) + "</span></div>"; }).join("")
        : "<div>" + (s.down ? "Machine is down" : "GPU cannot be read") + "</div>") +
        (near ? '<div class="ev">' + esc(near.msg.slice(0, 150)) + "</div>" : "") + (cmd ? '<div class="ev">$ ' + esc(cmd.cmd.slice(0, 120)) + "</div>" : "");
      tip.style.display = "block";
      const b = svg.getBoundingClientRect(), w = tip.offsetWidth;
      tip.style.transform = "translate(" + Math.min(b.width - w - 4, Math.max(4, x + 12)) + "px," + (-tip.offsetHeight - 6) + "px)";
    });
  }

  // ── everything that follows the current time ─────────────────────────────
  function seek(t, quiet) {
    const prev = now;
    now = Math.min(R.tEnd, Math.max(R.tA, t));
    const s = stateAt(now);
    const iLog = lastIndex(R.log, now), iEv = lastIndex(R.events, now), iCmd = lastIndex(R.commands, now);
    // effects for what the playhead just passed
    if (scene && !quiet && now > prev && now - prev < 400) {
      for (let i = lastIndex(R.events, prev) + 1; i <= iEv; i++) {
        const tag = R.events[i].tag;
        if (tag === "aer") scene.pulse("aer"); else if (tag === "xid") scene.pulse("xid"); else if (tag === "app_error" || tag === "oom") scene.pulse("app");
      }
    }
    // what the application and the kernel last said
    let appErr = null, lastXid = null, xids = [];
    for (let i = iEv; i >= 0; i--) {
      const e = R.events[i];
      if (e.tag === "boot") break;
      if (!appErr && (e.tag === "app_error" || e.tag === "oom") && /Error|error/.test(e.msg) && !/Traceback/.test(e.msg)) appErr = e;
      if (e.tag === "xid") { if (!lastXid) lastXid = e; if (xids.indexOf(e.xid) < 0) xids.unshift(e.xid); }
      if (e.tag === "app" && !appErr) { if (/resumed|starting|step \d/.test(e.msg) && s.running) break; }
    }
    if (s.running) appErr = null;
    const cmd = iCmd >= 0 && now <= R.commands[iCmd].t + Math.max(R.commands[iCmd].dur, 0.5) + (iCmd + 1 < R.commands.length ? R.commands[iCmd + 1].t - R.commands[iCmd].t : 60) ? R.commands[iCmd] : null;
    if (scene) {
      scene.setProbe(cmd ? cmd.targets : []);
      scene.setState({ health: s.health, down: s.down, temp: s.temp, fan: s.fan, power: s.power, util: s.util, link: s.link, running: s.running,
        its: s.its, procs: s.procs, aer: s.aer, throttle: s.throttle, vramTotal: R.meta.machine.vram_mib,
        appFault: !!appErr, appNote: appErr ? "train.py · crashed" : null,
        logNote: lastXid ? "last: Xid " + lastXid.xid : "" });
    }
    // banner
    let level, head, sub = "";
    if (s.down) { level = "idle"; head = "The machine is down"; sub = "Rebooting. Nothing can be read until it is back."; }
    else if (s.health === "lost") { level = "critical"; head = "Xid 79: the GPU has fallen off the bus"; sub = "The card no longer answers on the PCIe link. The driver, the display and the training job have all lost it."; }
    else if (s.health === "gsp_hung") { level = "critical"; head = "Xid 119: the GPU's firmware stopped answering"; sub = "The card is still on the bus, but calls into its firmware processor (GSP) time out."; }
    else if (appErr) { level = "serious"; head = "The training run has crashed"; sub = appErr.msg.slice(0, 150); }
    else if (s.throttle < 0.95) { level = "warning"; head = "Thermal slowdown: the driver is holding the clocks down"; sub = Math.round(s.temp) + " °C with the fans at " + Math.round(s.fan) + " %, and only " + Math.round(s.power) + " W. Training runs at " + s.its.toFixed(1) + " it/s."; }
    else if (s.running) { level = "good"; head = "Training normally at " + s.its.toFixed(1) + " it/s"; sub = s.aer ? s.aer + " corrected PCIe errors so far on the link to the card." : ""; }
    else { level = "idle"; head = "The GPU is idle"; sub = ""; }
    const bHtml = mark(level) + "<div><h2>" + esc(head) + "</h2>" + (sub ? "<p>" + esc(sub) + "</p>" : "") + "</div>";
    if (bHtml !== shown.banner) { shown.banner = bHtml; $("banner").innerHTML = bHtml; }
    // chips
    const chip = function (lvl, k, v) { return '<span class="chip">' + mark(lvl) + "<b>" + k + "</b>" + esc(v) + "</span>"; };
    const cHtml = chip(s.down ? "idle" : s.health !== "ok" ? "critical" : s.throttle < 0.95 ? "warning" : "good", "GPU", s.down ? "down" : s.health === "lost" ? "lost" : s.health === "gsp_hung" ? "firmware hung" : s.throttle < 0.95 ? "throttled" : "healthy") +
      chip(s.running ? (s.health === "gsp_hung" ? "warning" : "good") : appErr ? "serious" : "idle", "Run", s.running ? (s.health === "gsp_hung" ? "stuck" : s.its.toFixed(1) + " it/s") : appErr ? "crashed" : "not running") +
      chip(s.down || s.health === "lost" ? "critical" : s.aer ? "warning" : "good", "Link", s.down || s.health === "lost" ? "no answer" : "Gen " + s.link + (s.aer ? ", " + s.aer + " errors" : "")) +
      chip(xids.length ? "critical" : "idle", "Xid this boot", xids.length ? xids.join(", ") : "none");
    if (cHtml !== shown.chips) { shown.chips = cHtml; $("chips").innerHTML = cHtml; }
    // clock
    const before = R.tB - now;
    $("clock").innerHTML = "<b>" + clock(now) + "</b> · " + (before > 0 ? span(before) + " before the ticket" : cmd ? "investigation, command " + (iCmd + 1) + " of " + R.commands.length : "after the ticket");
    // log
    if (iLog !== shown.log) {
      shown.log = iLog;
      const pinned = [];
      for (let i = iLog; i >= 0 && pinned.length < 2; i--) {
        if (R.log[i].tag === "boot") break;
        if (R.log[i].tag === "xid" && !pinned.some(function (p) { return p.xid === R.log[i].xid; })) pinned.unshift(R.log[i]);
      }
      const rows = [];
      for (let i = iLog; i >= 0 && rows.length < 7 - pinned.length; i--) if (pinned.indexOf(R.log[i]) < 0) rows.unshift(R.log[i]);
      let html = "";
      pinned.concat(rows).sort(function (a, b) { return a.t - b.t; }).forEach(function (e) {
        html += '<li class="' + e.tag + (e.fold ? " fold" : "") + '"><time>' + clock(e.t) + '</time><span class="src">' + esc(e.src === "app" ? "train.py" : e.src) + '</span><span class="msg">' + esc(e.msg) + "</span></li>";
      });
      $("log").innerHTML = html || '<li class="fold"><span class="msg">Nothing logged yet.</span></li>';
    }
    // steps
    const cur = cmd ? iCmd : -1, key = cur + ":" + iCmd;
    if (key !== shown.step) {
      shown.step = key;
      const items = $("steps").querySelectorAll(".step");
      items.forEach(function (b, i) { b.className = "step" + (i > iCmd ? " pending" : "") + (i === cur ? " current" : ""); });
      if (cur >= 0 && playing && window.innerWidth > 920) items[cur].scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
    placeHead();
  }

  function pause() { playing = false; $("play").textContent = "Play"; }
  function play() {
    if (now >= R.tEnd - 0.5) seek(R.tA, true);
    playing = true; dwell = 0; $("play").textContent = "Pause";
  }
  let lastFrame = 0;
  function tick(ms) {
    const dt = Math.min(0.1, (ms - lastFrame) / 1000 || 0);
    lastFrame = ms;
    if (playing && R) {
      if (dwell > 0) dwell -= dt * Math.max(1, speed);
      else {
        let t = tOf(uOf(now) + dt * speed / SWEEP);
        const k = R.keys.find(function (q) { return q.t > now + 1e-6 && q.t <= t; });
        if (k) { t = k.t + (k.tag === "command" ? 0.05 : 0.6); dwell = k.hold; }
        seek(t);
        if (now >= R.tEnd) pause();
      }
    }
    if (scene) scene.frame(dt);
    requestAnimationFrame(tick);
  }

  // ── recordings ───────────────────────────────────────────────────────────
  const hashOf = function (id) { return id.replace(/_/g, "-"); };
  function open(entry, keepTime) {
    return fetch("recordings/" + entry.file, { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (records) {
      const atEnd = R && now >= R.tEnd - 1.5;
      R = build(records);
      shown = { log: -1, step: -2, chips: "", banner: "" };
      renderSide();
      drawTimeline();
      if (keepTime) seek(atEnd ? R.tEnd : now, true);
      else seek(entry.live ? R.tEnd : R.tFault || R.tB, true);
      clearTimeout(liveTimer);
      if (entry.live) liveTimer = setTimeout(function () { if ($("recording").value === entry.id) open(entry, true); }, 3000);
    }).catch(function (e) { $("banner").innerHTML = mark("critical") + "<div><h2>This recording could not be loaded</h2><p>" + esc(e.message) + "</p></div>"; });
  }
  function choose(id) {
    const entry = indexList.find(function (e) { return e.id === id; }) || indexList[0];
    if (!entry) return;
    $("recording").value = entry.id;
    pause();
    open(entry, false);
    try { history.replaceState(null, "", "#" + hashOf(entry.id)); } catch (e) { /* the frame may not allow it */ }
  }

  $("play").addEventListener("click", function () { if (playing) pause(); else play(); });
  $("restart").addEventListener("click", function () { seek(R.tA, true); play(); });
  $("tofault").addEventListener("click", function () { pause(); seek(R.tFault, true); });
  $("speed").addEventListener("change", function (e) { speed = parseFloat(e.target.value); });
  $("recording").addEventListener("change", function (e) { choose(e.target.value); });
  $("steps").addEventListener("click", function (e) {
    const b = e.target.closest(".step");
    if (!b || window.getSelection().toString()) return;
    pause();
    seek(R.commands[+b.dataset.i].t + 0.05, true);
  });
  window.addEventListener("hashchange", function () {
    const want = indexList.find(function (e) { return hashOf(e.id) === location.hash.slice(1); });
    if (want && want.id !== $("recording").value) choose(want.id);
  });
  window.addEventListener("resize", function () { if (R) drawTimeline(); });
  document.addEventListener("keydown", function (e) {
    if (e.key === " " && !/^(BUTTON|SELECT|INPUT|CANVAS)$/.test(e.target.tagName)) { e.preventDefault(); if (playing) pause(); else play(); }
  });
  timelineEvents();
  requestAnimationFrame(tick);

  fetch("recordings/index.json", { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (list) {
    indexList = list;
    $("recording").innerHTML = list.map(function (e) { return '<option value="' + esc(e.id) + '">' + esc(e.title) + "</option>"; }).join("");
    const fromHash = list.find(function (e) { return hashOf(e.id) === location.hash.slice(1); });
    const first = fromHash || list.find(function (e) { return e.live; }) || list.find(function (e) { return e.id === "xid79_fallen_off_bus"; }) || list[0];
    if (first) choose(first.id);
  }).catch(function () {
    $("banner").innerHTML = mark("critical") + "<div><h2>No recordings were found</h2><p>Record a run with: twin walk xid79_fallen_off_bus --record</p></div>";
  });
})();
