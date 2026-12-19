/* The 3D model of the machine. It knows nothing about recordings: app.js hands it a state
   (temperatures, link, processes, health) and it draws that. Units are centimetres. */
(function () {
  "use strict";
  const T = window.THREE;

  const COLORS = {
    stage: 0x0d1422, board: 0x14283a, metal: 0x8f9bb0, dark: 0x222a3a, slot: 0x39435a,
    probe: 0xb9a3ff, flow: 0xbfe2ff, critical: 0xdc3c3d, warning: 0xfbb315,
    train: 0x338ced, other: 0xe76624, desktop: 0x00a888,
  };
  // Heat scale for the heatsink: one hue, from bare metal to glowing orange.
  const HEAT = [[30, 0x5f6c82, 0.0], [60, 0xb08a5c, 0.12], [78, 0xe8821f, 0.45], [86, 0xff6a14, 0.85], [100, 0xff4a10, 1.1]];
  const GPU_X = -1.8;        // centre of the card along the board

  function mat(color, extra) {
    return new T.MeshStandardMaterial(Object.assign({ color: color, roughness: 0.62, metalness: 0.25 }, extra || {}));
  }
  function box(w, h, d, material, x, y, z) {
    const m = new T.Mesh(new T.BoxGeometry(w, h, d), material);
    m.position.set(x, y, z);
    return m;
  }
  function lerp(a, b, k) { return a + (b - a) * k; }
  function heatAt(temp) {
    let i = 0;
    while (i < HEAT.length - 2 && temp > HEAT[i + 1][0]) i++;
    const a = HEAT[i], b = HEAT[i + 1];
    const k = Math.min(1, Math.max(0, (temp - a[0]) / (b[0] - a[0])));
    return { color: new T.Color(a[1]).lerp(new T.Color(b[1]), k), glow: lerp(a[2], b[2], k) };
  }
  function tube(points, radius, material) {
    const curve = new T.CatmullRomCurve3(points.map(function (p) { return new T.Vector3(p[0], p[1], p[2]); }));
    const mesh = new T.Mesh(new T.TubeGeometry(curve, 48, radius, 8, false), material);
    mesh.userData.curve = curve;
    return mesh;
  }
  function fan(radius, blades) {
    const g = new T.Group();
    const bladeMat = mat(0x2c3546, { roughness: 0.5 });
    g.add(new T.Mesh(new T.CylinderGeometry(radius * 0.3, radius * 0.3, 0.5, 20).rotateX(Math.PI / 2), mat(0x3b465b)));
    for (let i = 0; i < blades; i++) {
      const b = new T.Mesh(new T.BoxGeometry(radius * 0.72, radius * 0.3, 0.1), bladeMat);
      const a = (i / blades) * Math.PI * 2;
      b.position.set(Math.cos(a) * radius * 0.62, Math.sin(a) * radius * 0.62, 0);
      b.rotation.set(0.5, 0, a);
      g.add(b);
    }
    return g;
  }
  function plateWithHoles(w, h, holes, depth, material) {
    const s = new T.Shape();
    s.moveTo(-w / 2, -h / 2); s.lineTo(w / 2, -h / 2); s.lineTo(w / 2, h / 2); s.lineTo(-w / 2, h / 2); s.closePath();
    holes.forEach(function (c) {
      const p = new T.Path();
      if (c.r) p.absarc(c.x, c.y, c.r, 0, Math.PI * 2, true);
      else { p.moveTo(c.x - c.w / 2, c.y - c.h / 2); p.lineTo(c.x - c.w / 2, c.y + c.h / 2); p.lineTo(c.x + c.w / 2, c.y + c.h / 2); p.lineTo(c.x + c.w / 2, c.y - c.h / 2); p.closePath(); }
      s.holes.push(p);
    });
    return new T.Mesh(new T.ExtrudeGeometry(s, { depth: depth, bevelEnabled: false, curveSegments: 28 }), material);
  }

  function create(canvas, labelLayer) {
    let renderer;
    try {
      renderer = new T.WebGLRenderer({ canvas: canvas, antialias: true });
    } catch (e) {
      return null;
    }
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    const scene = new T.Scene();
    scene.background = new T.Color(COLORS.stage);
    scene.fog = new T.Fog(COLORS.stage, 170, 340);
    const camera = new T.PerspectiveCamera(34, 1, 1, 600);
    const hemi = new T.HemisphereLight(0xd6e4ff, 0x232d42, 3.2);
    const key = new T.DirectionalLight(0xffffff, 3.6);
    key.position.set(30, 70, 60);
    const fill = new T.DirectionalLight(0x9db8ff, 0.9);
    fill.position.set(-50, 30, -30);
    scene.add(hemi, key, fill);

    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const parts = {};            // name -> object a command can probe
    const tags = {};             // name -> { el, anchor }
    const pulses = [];
    let dirty = true;

    // ── bench and motherboard ──────────────────────────────────────────────
    const ground = new T.Mesh(new T.CircleGeometry(95, 64).rotateX(-Math.PI / 2), mat(0x131d31, { roughness: 1, metalness: 0 }));
    ground.position.y = -0.7;
    const grid = new T.GridHelper(180, 36, 0x2c3d60, 0x1d2a44);
    grid.position.y = -0.65;
    scene.add(ground, grid);

    const machine = new T.Group();
    scene.add(machine);
    const board = box(30.5, 0.4, 24.4, mat(COLORS.board, { roughness: 0.8 }), 0, 0, 0);
    machine.add(board);
    const smallMat = mat(0x36445f);
    [[1.6, 2.2, 9, -6.6, 1.3, 6.5], [9, 2.2, 1.6, -1, 1.3, 11.1], [6, 0.9, 6, 9.5, 0.65, -8.4], [3.6, 3.8, 13, -13.3, 2.1, 5.2],
      [1.2, 1.5, 5.4, 14.5, 0.95, 4], [2.6, 1.0, 0.9, -11.5, 0.7, -7.5], [9.2, 1.0, 0.9, -8, 0.7, -9.6]].forEach(function (b) {
      machine.add(box(b[0], b[1], b[2], smallMat, b[3], b[4], b[5]));
    });
    parts.machine = board;

    // CPU and tower cooler
    const cpu = new T.Group();
    cpu.add(box(4.4, 0.8, 4.4, mat(0xa9b3c4, { metalness: 0.6, roughness: 0.35 }), -1, 0.6, 6));
    const finGeo = new T.BoxGeometry(9, 0.14, 5.2);
    const cpuFins = new T.InstancedMesh(finGeo, mat(0x77839a, { metalness: 0.55, roughness: 0.4 }), 18);
    const m4 = new T.Matrix4();
    for (let i = 0; i < 18; i++) { m4.makeTranslation(-1, 3.2 + i * 0.52, 6); cpuFins.setMatrixAt(i, m4); }
    cpu.add(cpuFins);
    [[-4, 4.4], [2, 4.4], [-4, 7.6], [2, 7.6]].forEach(function (p) {
      const pipe = new T.Mesh(new T.CylinderGeometry(0.3, 0.3, 11.4, 10), mat(0xb9794a, { metalness: 0.7, roughness: 0.3 }));
      pipe.position.set(p[0], 6.6, p[1]);
      cpu.add(pipe);
    });
    const cpuFan = fan(4.3, 7);
    cpuFan.position.set(-1, 7.6, 9.2);
    const cpuFanRing = new T.Mesh(new T.TorusGeometry(4.5, 0.25, 8, 40), mat(COLORS.dark));
    cpuFanRing.position.copy(cpuFan.position);
    cpu.add(cpuFan, cpuFanRing);
    machine.add(cpu);
    parts.cpu = cpu;

    const ram = new T.Group();
    ram.add(box(0.4, 3.3, 13.3, mat(0x46506a, { metalness: 0.5 }), 7.3, 1.85, 5), box(0.4, 3.3, 13.3, mat(0x46506a, { metalness: 0.5 }), 8.7, 1.85, 5));
    machine.add(ram);
    parts.ram = ram;
    const nvme = box(8, 0.3, 2.2, mat(0x1f6652), 4.4, 0.36, -0.7);
    machine.add(nvme);
    parts.nvme = nvme;

    // ── PCIe slot and link ─────────────────────────────────────────────────
    const slotMat = mat(COLORS.slot, { emissive: 0x000000 });
    const slot = box(9.2, 1.1, 0.9, slotMat, -9.3, 0.75, -3);
    machine.add(slot);
    const linkMat = new T.MeshBasicMaterial({ color: 0x3d6f9a });
    const link = tube([[-1, 0.32, 3.6], [-3.2, 0.32, 1.6], [-7.2, 0.32, 0.6], [-9.2, 0.32, -0.8], [-9.3, 0.32, -2.5]], 0.16, linkMat);
    machine.add(link);
    const pcie = new T.Group();
    pcie.add(slot.clone());
    pcie.children[0].visible = false;
    pcie.add(box(9, 0.5, 6.4, mat(0), -5.4, 0.3, 0.6));
    pcie.children[1].visible = false;
    machine.add(pcie);
    parts.pcie = pcie;
    const linkDots = [];
    const dotGeo = new T.SphereGeometry(0.24, 8, 8);
    const dotMat = new T.MeshBasicMaterial({ color: COLORS.flow });
    for (let i = 0; i < 14; i++) { const d = new T.Mesh(dotGeo, dotMat); machine.add(d); linkDots.push(d); }
    const linkBreak = new T.Mesh(new T.TorusGeometry(0.95, 0.16, 8, 24).rotateX(Math.PI / 2), new T.MeshBasicMaterial({ color: COLORS.critical }));
    linkBreak.position.set(-9.3, 0.5, -1.9);
    linkBreak.visible = false;
    machine.add(linkBreak);

    // ── graphics card ──────────────────────────────────────────────────────
    const gpu = new T.Group();
    const gpuMats = [];
    function gm(color, extra) { const m = mat(color, extra); m.userData.base = m.color.clone(); gpuMats.push(m); return m; }
    gpu.add(box(26.7, 11, 0.2, gm(0x10202c), GPU_X, 6.9, -3.0));
    const back = plateWithHoles(26.7, 11.4, [{ x: 8.2, y: 0, w: 8, h: 8.4 }], 0.16, gm(0x4e5a72, { metalness: 0.6, roughness: 0.4 }));
    back.position.set(GPU_X, 6.9, -2.86);
    gpu.add(back);
    const heatMat = mat(0x5f6c82, { metalness: 0.5, roughness: 0.45, emissive: 0xff5a10, emissiveIntensity: 0 });
    const gpuFins = new T.InstancedMesh(new T.BoxGeometry(0.1, 9.6, 4.2), heatMat, 46);
    for (let i = 0; i < 46; i++) { m4.makeTranslation(GPU_X - 12.6 + i * 0.56, 7.0, -5.4); gpuFins.setMatrixAt(i, m4); }
    gpu.add(gpuFins);
    const shroudMat = gm(0x2b3549, { roughness: 0.5 });
    const shroud = plateWithHoles(26.7, 11.4, [{ x: -6.4, y: 0, r: 4.5 }, { x: 6.4, y: 0, r: 4.5 }], 0.5, shroudMat);
    shroud.position.set(GPU_X, 6.9, -8.2);
    gpu.add(shroud);
    gpu.add(box(26.7, 0.45, 1.7, shroudMat, GPU_X, 12.55, -7.35), box(26.7, 0.45, 5, shroudMat, GPU_X, 1.3, -5.6));
    gpu.add(box(0.25, 12.4, 5.8, gm(0xaab4c4, { metalness: 0.7, roughness: 0.3 }), GPU_X - 13.45, 6.6, -5.5));
    const gpuFans = [fan(4.3, 9), fan(4.3, 9)];
    gpuFans[0].position.set(GPU_X - 6.4, 6.9, -7.9);
    gpuFans[1].position.set(GPU_X + 6.4, 6.9, -7.9);
    gpu.add(gpuFans[0], gpuFans[1]);
    gpu.add(box(2.4, 0.9, 1.3, gm(0x11151d), GPU_X + 3, 12.75, -4.0));
    const gspMat = mat(0x2b3a52, { emissive: COLORS.warning, emissiveIntensity: 0 });
    const gsp = box(2.0, 0.3, 1.8, gspMat, GPU_X - 5.5, 12.3, -4.4);
    gpu.add(gsp);
    machine.add(gpu);
    parts.gpu = gpu;

    // GPU memory as a column of blocks beside the card: bottom to top desktop, other compute, training.
    const vram = new T.Group();
    const VR = { x: 14.6, y0: 1.4, h: 11.6, z: -5.4, w: 2.3 };
    const vramFrame = new T.LineSegments(new T.EdgesGeometry(new T.BoxGeometry(VR.w + 0.3, VR.h, VR.w + 0.3)), new T.LineBasicMaterial({ color: 0x5d6c88 }));
    vramFrame.position.set(VR.x, VR.y0 + VR.h / 2, VR.z);
    vram.add(vramFrame);
    const seg = {};
    ["desktop", "other", "train"].forEach(function (k) {
      seg[k] = box(VR.w, 1, VR.w, mat(COLORS[k], { roughness: 0.5, metalness: 0.1 }), VR.x, 0, VR.z);
      vram.add(seg[k]);
    });
    machine.add(vram);
    parts.vram = vram;

    // ── power supply and its cable to the card ─────────────────────────────
    const psu = box(15, 8.6, 14, mat(0x2a3449, { roughness: 0.55 }), -28, 3.6, -13);
    const psuRing = new T.Mesh(new T.TorusGeometry(5.2, 0.3, 8, 40).rotateX(Math.PI / 2), mat(0x3a4459));
    psuRing.position.set(-28, 8, -13);
    const cable = tube([[-21, 7, -11], [-15, 16.5, -8.5], [GPU_X - 1, 16, -3.8], [GPU_X + 3, 13.2, -4.0]], 0.36, mat(0x1a2030, { roughness: 0.9 }));
    machine.add(psu, psuRing, cable);
    const powerDots = [];
    const powerMat = new T.MeshBasicMaterial({ color: 0xffd9a0 });
    for (let i = 0; i < 12; i++) { const d = new T.Mesh(dotGeo, powerMat); machine.add(d); powerDots.push(d); }

    // ── monitor ────────────────────────────────────────────────────────────
    const monitor = new T.Group();
    monitor.add(box(11, 0.5, 7, mat(0x36445f), 0, -0.3, 0), box(1.5, 7, 1.2, mat(0x36445f), 0, 3.3, -0.6), box(37, 21.6, 1, mat(0x262f42), 0, 16.4, 0));
    const screenCanvas = document.createElement("canvas");
    screenCanvas.width = 512; screenCanvas.height = 288;
    const screenTex = new T.CanvasTexture(screenCanvas);
    if ("colorSpace" in screenTex) screenTex.colorSpace = T.SRGBColorSpace;
    const screen = new T.Mesh(new T.PlaneGeometry(35.4, 20), new T.MeshBasicMaterial({ map: screenTex }));
    screen.position.set(0, 16.4, 0.52);
    monitor.add(screen);
    monitor.position.set(29, 0, -28);
    monitor.rotation.y = -0.22;
    machine.add(monitor);
    const dpCable = tube([[GPU_X - 13.6, 9, -5.5], [-18, 2.5, -9], [-8, 0.2, -15], [14, 0.2, -21], [28.5, 4, -28.6]], 0.22, mat(0x1a2030, { roughness: 0.9 }));
    machine.add(dpCable);
    let screenState = "";
    function drawScreen(state) {
      if (state === screenState) return;
      screenState = state;
      const c = screenCanvas.getContext("2d");
      if (state === "desktop" || state === "frozen") {
        const g = c.createLinearGradient(0, 0, 512, 288);
        g.addColorStop(0, "#1d3557"); g.addColorStop(1, "#27507a");
        c.fillStyle = g; c.fillRect(0, 0, 512, 288);
        c.fillStyle = "#0e1522"; c.fillRect(36, 40, 270, 190);
        c.fillStyle = "#2a3752"; c.fillRect(36, 40, 270, 16);
        c.fillStyle = "#9fd0a8";
        for (let i = 0; i < 9; i++) c.fillRect(46, 68 + i * 17, 90 + ((i * 53) % 130), 5);
        c.fillStyle = "#e8edf6"; c.fillRect(326, 62, 150, 96);
        c.strokeStyle = "#338ced"; c.lineWidth = 3; c.beginPath();
        for (let i = 0; i <= 20; i++) c.lineTo(334 + i * 6.6, 150 - 70 * (1 - Math.exp(-i / 6)));
        c.stroke();
        if (state === "frozen") { c.fillStyle = "rgba(13,20,34,.55)"; c.fillRect(0, 0, 512, 288); }
      } else {
        c.fillStyle = "#04060a"; c.fillRect(0, 0, 512, 288);
        if (state === "nosignal") { c.fillStyle = "#7d8aa3"; c.font = "500 22px sans-serif"; c.textAlign = "center"; c.fillText("No signal", 256, 150); }
      }
      screenTex.needsUpdate = true;
    }

    // ── software, drawn as plates floating over the card ───────────────────
    function plate(w, d, color, x, y, z) {
      const m = box(w, 0.5, d, new T.MeshStandardMaterial({ color: color, transparent: true, opacity: 0.6, roughness: 0.4, emissive: color, emissiveIntensity: 0.12 }), x, y, z);
      m.userData.base = new T.Color(color);
      machine.add(m);
      return m;
    }
    const appPlate = plate(13, 6, COLORS.train, GPU_X, 27.5, -5.4);
    const driverPlate = plate(13, 6, 0x6f7f9c, GPU_X, 20.5, -5.4);
    const logPlate = plate(9, 6, 0x6f7f9c, GPU_X + 15.5, 20.5, -5.4);
    parts.app = appPlate; parts.driver = driverPlate; parts.kernel = logPlate; parts.os = logPlate;
    const stackMat = new T.LineBasicMaterial({ color: 0x4d5d7c });
    function line(a, b) {
      const l = new T.Line(new T.BufferGeometry().setFromPoints([new T.Vector3(a[0], a[1], a[2]), new T.Vector3(b[0], b[1], b[2])]), stackMat);
      machine.add(l);
      return l;
    }
    line([GPU_X, 27.2, -5.4], [GPU_X, 20.8, -5.4]);
    line([GPU_X, 20.2, -5.4], [GPU_X, 12.8, -5.4]);
    line([GPU_X + 6.5, 20.5, -5.4], [GPU_X + 11, 20.5, -5.4]);
    const callDots = [];
    const callMat = new T.MeshBasicMaterial({ color: COLORS.flow });
    for (let i = 0; i < 6; i++) { const d = new T.Mesh(dotGeo, callMat); machine.add(d); callDots.push(d); }
    const logDot = new T.Mesh(new T.SphereGeometry(0.42, 10, 10), new T.MeshBasicMaterial({ color: COLORS.critical }));
    logDot.visible = false;
    machine.add(logDot);

    // ── outlines: red for a fault, violet for what the debugger is looking at ──
    function outline(obj, color) {
      const b = new T.Box3().setFromObject(obj).expandByScalar(0.5);
      const h = new T.Box3Helper(b, color);
      h.material.transparent = true;
      h.visible = false;
      machine.add(h);
      return h;
    }
    const probeBoxes = {};
    Object.keys(parts).forEach(function (k) { probeBoxes[k] = outline(parts[k], COLORS.probe); });
    const faultBox = outline(gpu, COLORS.critical);
    const ring = new T.Mesh(new T.TorusGeometry(1, 0.12, 8, 64), new T.MeshBasicMaterial({ color: COLORS.critical, transparent: true }));
    ring.position.set(GPU_X, 7, -2.6);
    ring.visible = false;
    machine.add(ring);
    const spark = new T.Mesh(new T.SphereGeometry(0.7, 12, 12), new T.MeshBasicMaterial({ color: COLORS.warning, transparent: true }));
    spark.visible = false;
    machine.add(spark);

    // ── labels ─────────────────────────────────────────────────────────────
    function tag(name, title, anchor, minor) {
      const el = document.createElement("div");
      el.className = "tag" + (minor ? " minor" : "");
      el.innerHTML = "<strong></strong><span></span>";
      el.firstChild.textContent = title;
      labelLayer.appendChild(el);
      tags[name] = { el: el, anchor: new T.Vector3(anchor[0], anchor[1], anchor[2]), text: "", cls: "" };
    }
    tag("app", "Application", [GPU_X, 28.4, -5.4]);
    tag("driver", "NVIDIA driver", [GPU_X - 4.5, 21.4, -5.4]);
    tag("kernel", "Linux kernel log", [GPU_X + 15.5, 21.4, -5.4]);
    tag("gpu", "GPU", [GPU_X - 9.5, 14.2, -5.4]);
    tag("vram", "GPU memory", [VR.x + 1.2, 14.4, VR.z]);
    tag("pcie", "PCIe link", [-6.2, 1.2, 1.6]);
    tag("cpu", "CPU", [-1, 13.6, 6], true);
    tag("ram", "RAM", [8, 4.3, 9], true);
    tag("nvme", "NVMe", [5.4, 1.1, -0.7], true);
    tag("psu", "Power supply", [-28, 9.6, -13], true);
    tag("display", "Display", [29, 28.2, -28], true);

    // ── camera ─────────────────────────────────────────────────────────────
    const view = { az: 0.36, el: 0.44, dist: 80, target: new T.Vector3(1, 10, -6) };
    function placeCamera() {
      const c = Math.cos(view.el);
      camera.position.set(view.target.x + view.dist * c * Math.sin(view.az), view.target.y + view.dist * Math.sin(view.el),
        view.target.z + view.dist * c * Math.cos(view.az));
      camera.lookAt(view.target);
      dirty = true;
    }
    function resize() {
      const w = canvas.clientWidth, h = canvas.clientHeight;
      if (!w || !h) return;
      renderer.setSize(w, h, false);
      camera.aspect = w / h;
      // Keep the whole bench in frame when the stage is narrow or shallow.
      camera.fov = w / h < 1.25 ? 46 : 34;
      camera.updateProjectionMatrix();
      dirty = true;
    }
    let drag = null;
    canvas.addEventListener("pointerdown", function (e) { drag = { x: e.clientX, y: e.clientY }; canvas.setPointerCapture(e.pointerId); });
    canvas.addEventListener("pointermove", function (e) {
      if (!drag) return;
      view.az -= (e.clientX - drag.x) * 0.007;
      view.el = Math.min(1.45, Math.max(0.05, view.el + (e.clientY - drag.y) * 0.005));
      drag = { x: e.clientX, y: e.clientY };
      placeCamera();
    });
    ["pointerup", "pointercancel"].forEach(function (n) { canvas.addEventListener(n, function () { drag = null; }); });
    canvas.addEventListener("wheel", function (e) {
      if (window.innerWidth <= 920 && !e.ctrlKey) return;      // the page scrolls at phone width
      e.preventDefault();
      view.dist = Math.min(190, Math.max(40, view.dist * (e.deltaY > 0 ? 1.08 : 0.93)));
      placeCamera();
    }, { passive: false });
    canvas.addEventListener("keydown", function (e) {
      const k = e.key;
      if (k === "ArrowLeft") view.az += 0.1; else if (k === "ArrowRight") view.az -= 0.1;
      else if (k === "ArrowUp") view.el = Math.min(1.45, view.el + 0.07); else if (k === "ArrowDown") view.el = Math.max(0.05, view.el - 0.07);
      else if (k === "+" || k === "=") view.dist = Math.max(40, view.dist * 0.92); else if (k === "-") view.dist = Math.min(190, view.dist * 1.08);
      else return;
      e.preventDefault();
      placeCamera();
    });
    window.addEventListener("resize", resize);

    // ── state ──────────────────────────────────────────────────────────────
    let st = { health: "ok", down: false, temp: 40, fan: 0, power: 13, util: 0, link: 1, running: false, its: 0,
      procs: [], aer: 0, vramTotal: 12282, throttle: 1 };
    let probes = [];
    let phase = 0, fanAngle = 0, cpuFanAngle = 0;

    function setTag(name, text, cls) {
      const t = tags[name];
      if (t.text !== text) { t.text = text; t.el.lastChild.innerHTML = text; }
      const want = "tag" + (t.el.classList.contains("minor") ? " minor" : "") + (cls ? " " + cls : "") + (probes.indexOf(name) >= 0 ? " probed" : "");
      if (t.el.className !== want) t.el.className = want;
    }

    function setState(s) {
      st = Object.assign({}, st, s);
      const lost = st.health === "lost", hung = st.health === "gsp_hung", off = st.down;
      const dead = lost || off;
      // light level: a machine that is down goes dim
      hemi.intensity = off ? 1.0 : 3.2; key.intensity = off ? 1.1 : 3.6;
      // card: heat and life
      const h = heatAt(dead ? 30 : st.temp);
      heatMat.color.copy(h.color); heatMat.emissiveIntensity = dead ? 0 : h.glow;
      gpuMats.forEach(function (m) { m.color.copy(m.userData.base).multiplyScalar(dead ? 0.42 : 1); });
      gspMat.emissiveIntensity = hung ? 1.4 : 0;
      faultBox.visible = lost && !off;
      linkBreak.visible = lost && !off;
      linkMat.color.set(lost ? 0x6b2a2e : off ? 0x25364d : st.link >= 3 ? 0x4f9fe0 : 0x35597c);
      slotMat.emissive.set(lost && !off ? COLORS.critical : 0x000000);
      drawScreen(off ? "off" : lost ? "nosignal" : hung ? "frozen" : "desktop");
      // GPU memory column
      const sums = { desktop: 0, other: 0, train: 0 };
      (dead ? [] : st.procs).forEach(function (p) { sums[p.type === "W" ? "train" : p.type === "G" ? "desktop" : "other"] += p.mib; });
      let y = VR.y0;
      ["desktop", "other", "train"].forEach(function (k) {
        const hgt = (sums[k] / st.vramTotal) * VR.h;
        seg[k].visible = hgt > 0.05;
        seg[k].scale.y = Math.max(0.05, hgt - 0.1);
        seg[k].position.y = y + hgt / 2;
        y += hgt;
      });
      // software plates
      const appOn = st.running && !off;
      appPlate.material.opacity = appOn ? 0.75 : 0.22;
      appPlate.material.emissiveIntensity = appOn ? 0.35 : 0.02;
      driverPlate.material.opacity = off ? 0.18 : 0.6;
      logPlate.material.opacity = off ? 0.18 : 0.6;
      // labels
      const used = sums.desktop + sums.other + sums.train;
      const gib = function (m) { return (m / 1024).toFixed(1); };
      setTag("gpu", off ? "powered down" : lost ? "not responding on the bus" : hung ? "firmware (GSP) not answering" :
        Math.round(st.temp) + " °C · " + Math.round(st.power) + " W · fans " + Math.round(st.fan) + " %" + (st.throttle < 0.95 ? "<br>thermal slowdown active" : ""),
        lost || hung ? "fault" : st.throttle < 0.95 && !off ? "warn" : "");
      setTag("pcie", off ? "down" : lost ? "no answer from the card" + (st.aer ? " · " + st.aer + " corrected errors before" : "") :
        "Gen " + st.link + " x16" + (st.aer ? " · " + st.aer + " corrected errors" : " · no errors"),
        lost ? "fault" : st.aer ? "warn" : "");
      setTag("vram", dead ? "cannot be read" : gib(used) + " of " + gib(st.vramTotal) + " GiB" +
        '<div class="legend"><span><i style="background:var(--series-1)"></i>training</span><span><i style="background:var(--series-2)"></i>other</span><span><i style="background:var(--series-3)"></i>desktop</span></div>', "");
      setTag("app", off ? "not running" : st.running ? (hung ? "train.py · stuck, no progress" : "train.py · " + st.its.toFixed(1) + " it/s") : (st.appNote || "train.py · not running"),
        st.appFault && !st.running ? "fault" : hung && st.running ? "warn" : "");
      setTag("driver", off ? "not loaded" : lost ? "595.99.02 · lost the device" : hung ? "595.99.02 · RPC timeouts" : "595.99.02", lost || hung ? "warn" : "");
      setTag("kernel", st.logNote || "", st.logNote && /Xid/.test(st.logNote) ? "fault" : "");
      ["cpu", "ram", "nvme", "psu", "display"].forEach(function (n) { setTag(n, n === "display" && !off ? (lost ? "no signal" : hung ? "frozen" : "") : "", ""); });
      dirty = true;
    }

    function setProbe(list) {
      probes = list || [];
      Object.keys(probeBoxes).forEach(function (k) { probeBoxes[k].visible = probes.indexOf(k) >= 0; });
      if (probes.indexOf("os") >= 0 && probes.indexOf("kernel") < 0) probes = probes.concat(["kernel"]);
      setState({});
    }

    function pulse(kind) {
      if (reduced) return;
      pulses.push({ kind: kind, age: 0, at: Math.random() });
    }

    function along(mesh, k, out) { return mesh.userData.curve.getPointAt(Math.min(1, Math.max(0, k)), out); }

    const v = new T.Vector3();
    function frame(dt) {
      const lost = st.health === "lost", hung = st.health === "gsp_hung", off = st.down;
      const alive = !lost && !off;
      const moving = !reduced;
      if (moving) {
        phase += dt;
        fanAngle += dt * (alive ? 0.6 + st.fan * 0.16 : 0);
        cpuFanAngle += dt * (off ? 0 : 5);
        gpuFans[0].rotation.z = fanAngle; gpuFans[1].rotation.z = -fanAngle;
        cpuFan.rotation.z = cpuFanAngle;
      }
      // traffic on the PCIe link: more and faster with load and link speed
      const nLink = alive ? Math.round(3 + (st.util / 100) * 11) : 0;
      linkDots.forEach(function (d, i) {
        d.visible = i < nLink;
        if (!d.visible) return;
        const dir = i % 2 ? 1 : -1;
        let k = (i / nLink + dir * phase * (0.1 + st.link * 0.07)) % 1;
        if (k < 0) k += 1;
        along(link, k, d.position);
        d.position.y += 0.25;
      });
      // power flowing down the cable
      const nPow = off ? 0 : lost ? 1 : Math.max(1, Math.round((st.power / 220) * 12));
      powerDots.forEach(function (d, i) {
        d.visible = i < nPow;
        if (d.visible) along(cable, (i / nPow + phase * 0.22) % 1, d.position);
      });
      // calls from the application through the driver to the card
      const calling = st.running && !off;
      callDots.forEach(function (d, i) {
        d.visible = calling && !lost;
        if (!d.visible) return;
        const k = hung ? (i / callDots.length) * 0.55 + 0.4 : (i / callDots.length + phase * 0.5) % 1;
        d.position.set(GPU_X, 27.2 - k * 14.4, -5.4);
      });
      callMat.color.set(hung ? COLORS.warning : COLORS.flow);
      if (hung && moving) gspMat.emissiveIntensity = 0.9 + 0.6 * Math.sin(phase * 5);
      // outlines breathe
      const breathe = moving ? 0.6 + 0.4 * Math.sin(phase * 4) : 1;
      Object.keys(probeBoxes).forEach(function (k) { probeBoxes[k].material.opacity = breathe; });
      faultBox.material.opacity = breathe;
      // one-shot effects
      spark.visible = false; ring.visible = false; logDot.visible = false;
      for (let i = pulses.length - 1; i >= 0; i--) {
        const p = pulses[i];
        p.age += dt;
        if (p.kind === "aer") {
          const k = p.age / 0.9;
          if (k >= 1) { pulses.splice(i, 1); continue; }
          spark.visible = true; along(link, 0.25 + p.at * 0.7, spark.position); spark.position.y += 0.4;
          spark.scale.setScalar(1 + k * 3.5); spark.material.opacity = 1 - k;
        } else if (p.kind === "xid") {
          const k = p.age / 1.6;
          if (k >= 1) { pulses.splice(i, 1); continue; }
          ring.visible = true; ring.scale.setScalar(2 + k * 20); ring.material.opacity = 1 - k;
          logDot.visible = true; logDot.position.set(lerp(GPU_X + 6.5, GPU_X + 11, Math.min(1, k * 2)), 20.5, -5.4);
        } else if (p.kind === "app") {
          const k = p.age / 1.4;
          if (k >= 1) { pulses.splice(i, 1); appPlate.material.color.copy(appPlate.userData.base); appPlate.material.emissive.copy(appPlate.userData.base); continue; }
          const c = new T.Color(COLORS.critical).lerp(appPlate.userData.base, k);
          appPlate.material.color.copy(c); appPlate.material.emissive.copy(c);
          appPlate.material.opacity = 0.9; appPlate.material.emissiveIntensity = 0.8 * (1 - k);
        } else pulses.splice(i, 1);
      }
      if (moving || dirty || pulses.length) {
        renderer.render(scene, camera);
        const w = canvas.clientWidth, h = canvas.clientHeight;
        Object.keys(tags).forEach(function (k) {
          const t = tags[k];
          v.copy(t.anchor).project(camera);
          const show = v.z < 1 && Math.abs(v.x) < 1.05 && Math.abs(v.y) < 1.05;
          t.el.style.display = show ? "" : "none";
          if (show) t.el.style.transform = "translate(-50%,-100%) translate(" + ((v.x + 1) / 2 * w).toFixed(1) + "px," + ((1 - v.y) / 2 * h).toFixed(1) + "px)";
        });
        dirty = false;
      }
    }

    resize();
    placeCamera();
    setState({});
    return { setState: setState, setProbe: setProbe, pulse: pulse, frame: frame, resize: resize };
  }

  window.TwinScene = { create: create };
})();
