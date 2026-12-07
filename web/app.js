// 星愿 StarWish —— 记忆星图面板（无需构建，原生 ES Module + three.js）
// 设计灵感来自 dsh-xingxi（作者 Yuuyuko-uu）：越新的星越亮，老星只是变暗、不会消失。

import { initSettings, toggleSettings } from "./settings.js?v=eye-shared-vision-1";
import { initDrawers } from "./drawers.js?v=chat-dock-1";
import { fetchOwnerAware } from "./owner-settings.js";

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtDate = (t) => (t ? new Date(t * 1000).toLocaleString("zh-CN", { hour12: false }) : "—");
const fmtDay = (t) => (t ? new Date(t * 1000).toLocaleDateString("zh-CN") : "—");

async function api(path, opts = {}) {
  const o = { ...opts, headers: { ...(opts.headers || {}) } };
  if (o.body && !(o.body instanceof FormData) && typeof o.body !== "string") {
    o.body = JSON.stringify(o.body);
    o.headers["Content-Type"] = "application/json";
  }
  const r = await fetchOwnerAware(path, o);
  let data = null;
  try { data = await r.json(); } catch { data = null; }
  if (!r.ok) {
    const msg = (data && (data.detail || data.error)) || `HTTP ${r.status}`;
    const error = new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    error.status = r.status;
    throw error;
  }
  return data;
}
let toastTimer;
const auditMessage = (result, message) => result?.audit_pending ? `${message}，审计待补记` : message;
function toast(msg, err = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = err ? "err" : "";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add("hidden"), 3500);
}
async function safe(fn) { try { return await fn(); } catch (e) { toast(e.message, true); } }

function initMcpStatus() {
  const button = $("#mcpStatusButton"), drawer = $("#mcpStatusDrawer");
  const summary = $("#mcpStatusSummary"), sessions = $("#mcpSessions");
  const watchSummary = $("#mcpWatchSummary");
  let mcpLabel = "检查中";
  let watchLabel = "";
  let lastWatchCheck = -Infinity;
  const setText = (node, value) => { if (node.textContent !== value) node.textContent = value; };
  const renderButton = () => setText(button.querySelector("span"), [`MCP · ${mcpLabel}`, watchLabel].filter(Boolean).join(" ／ "));
  let lastMarkup = "";
  const setOpen = (open, restoreFocus = false) => {
    button.setAttribute("aria-expanded", open);
    drawer.classList.toggle("hidden", !open);
    if (open) { poll(); pollWatch(true); }
    else if (restoreFocus) button.focus();
  };
  function render(state, label, detail, clients = []) {
    button.dataset.state = state;
    mcpLabel = label;
    renderButton();
    setText(summary, detail);
    const markup = clients.map(({ name, connected }) => `<li><i class="mcp-dot" data-state="${connected ? "connected" : "partial"}" aria-hidden="true"></i><div><b>${esc(name)}</b></div><span>${connected ? "已接通" : "握手中"}</span></li>`).join("");
    if (markup !== lastMarkup) {
      sessions.innerHTML = markup;
      lastMarkup = markup;
    }
  }
  let polling = false;
  async function poll() {
    if (polling) return;
    polling = true;
    try {
      const { connected, pending, sessions: connections } = await api("/api/mcp/status", { signal: AbortSignal.timeout(4000) });
      const byName = new Map();
      for (const connection of connections) {
        const name = connection.name.trim();
        const key = name.toLowerCase();
        const ready = connection.state === "connected";
        // An unnamed handshake could be another connection from an online client.
        if (connected && !ready && key === "mcp client") continue;
        const client = byName.get(key);
        if (client) client.connected ||= ready;
        else byName.set(key, { name, connected: ready });
      }
      const clients = [...byName.values()].sort((a, b) => a.name.localeCompare(b.name));
      const state = connected ? "connected" : pending ? "partial" : "disconnected";
      const label = connected ? "已接通" : pending ? "握手中" : "未接通";
      const detail = connected ? "有客户端接通了当前星愿实例的 MCP。" : pending ? "当前星愿实例正在等待客户端完成 MCP 握手。" : "当前星愿实例没有 MCP 客户端接通。";
      render(state, label, detail, clients);
    } catch {
      render("unknown", "状态未知", "无法读取连接状态，请在运行星愿的电脑上打开面板。");
    } finally { polling = false; }
  }
  let watching = false;
  async function pollWatch(force = false) {
    if (watching || (!force && performance.now() - lastWatchCheck < 10000)) return;
    watching = true;
    try {
      const { enabled, llm_ready: llmReady, status } = await api("/api/watch/status", { signal: AbortSignal.timeout(4000) });
      if (!enabled) watchLabel = "监控已关闭";
      else if (!status.running) watchLabel = "监控未运行";
      else if (!llmReady) watchLabel = "监控等待模型";
      else watchLabel = "监控运行中";
      setText(watchSummary, `对话${watchLabel}。运行状态不代表每轮都成功保存。`);
    } catch {
      watchLabel = "监控状态未知";
      setText(watchSummary, "暂时无法读取对话监控状态。");
    } finally {
      lastWatchCheck = performance.now();
      watching = false;
      renderButton();
    }
  }
  button.onclick = () => setOpen(drawer.classList.contains("hidden"));
  $("#mcpStatusClose").onclick = () => setOpen(false, true);
  $("#mcpStatusSetup").onclick = () => { setOpen(false); toggleSettings(true, "mcp"); };
  document.addEventListener("click", (e) => {
    if (!drawer.contains(e.target) && !button.contains(e.target)) setOpen(false);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !drawer.classList.contains("hidden")) setOpen(false, true);
  });
  const refresh = () => { if (!document.hidden) { poll(); pollWatch(); } };
  document.addEventListener("visibilitychange", refresh);
  setInterval(refresh, 3000);
  refresh();
}

// ---------------- three.js 加载（本地优先，CDN 兜底） ----------------
async function loadThree() {
  const urls = [
    "/static/vendor/three.module.min.js",
    "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.min.js",
    "https://unpkg.com/three@0.160.0/build/three.module.min.js",
  ];
  for (const u of urls) { try { return await import(u); } catch (e) { /* 下一个 */ } }
  return null;
}

// ---------------- 状态 ----------------
const S = {
  three: null, renderer: null, scene: null, camera: null, points: null, corePoints: null,
  stars: [], idToIdx: new Map(), positions: null, baseBright: null,
  searchSet: null, cutoff: Infinity, hovered: -1, selected: -1,
  cam: { theta: 0.6, phi: 0.82, dist: 55, target: [0, 0, 0] },
  targetGoal: null, autoRotate: false, orbiting: false, lastInteract: 0, minT: 0, maxT: 0, core: null,
};

const hash = (s) => { let h = 2166136261; s = String(s); for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); } return h >>> 0; };
const rnd = (seed) => { let x = seed || 1; return () => { x ^= x << 13; x ^= x >>> 17; x ^= x << 5; return ((x >>> 0) % 100000) / 100000; }; };
const systemHue = (name) => name ? (hash(name) % 360) / 360 : 0.62;

// ---------------- 着色器 ----------------
const VERT = `
attribute float aSize; attribute float aBright; attribute float aHi; attribute float aPhase; attribute vec3 aColor;
uniform float uPR; uniform float uTime; uniform bool uPlanet;
varying vec3 vColor; varying float vAlpha; varying float vHi;
void main(){
  vec4 mv = modelViewMatrix * vec4(position,1.0);
  float tw = 0.88 + 0.12*sin(uTime*1.3 + aPhase);
  vAlpha = aBright * tw; vColor = aColor; vHi = aHi;
  float s = aSize * (1.0 + aHi*1.4) * (0.55 + aBright*0.9);
  float pixels = s * (420.0 / max(1.0, -mv.z));
  gl_PointSize = uPR * (uPlanet ? clamp(pixels * 0.52, 3.0, 18.0) : pixels);
  gl_Position = projectionMatrix * mv;
}`;
const FRAG = `
varying vec3 vColor; varying float vAlpha; varying float vHi;
uniform bool uPlanet;
void main(){
  vec2 c = gl_PointCoord - 0.5; float d = length(c);
  if (d > 0.5) discard;
  if (uPlanet) {
    float disc = 1.0 - smoothstep(0.38, 0.49, d);
    float light = clamp(0.64 - c.x * 0.85 + c.y * 0.65, 0.25, 1.0);
    vec3 col = mix(vColor * light, vec3(1.0), vHi * 0.35);
    gl_FragColor = vec4(col, disc * min(1.0, vAlpha * 1.25));
    return;
  }
  float glow = smoothstep(0.5, 0.0, d);
  float core = smoothstep(0.14, 0.0, d);
  vec3 col = mix(vColor, vec3(1.0), core*0.8 + vHi*0.3);
  gl_FragColor = vec4(col*(glow*0.9+core), (glow*0.75+core) * vAlpha);
}`;

function makeMaterial(THREE, planet = false) {
  return new THREE.ShaderMaterial({
    vertexShader: VERT, fragmentShader: FRAG, transparent: true, depthWrite: false,
    blending: THREE.AdditiveBlending,
    uniforms: { uPR: { value: Math.min(2, window.devicePixelRatio || 1) }, uTime: { value: 0 }, uPlanet: { value: planet } },
  });
}

function initScene(THREE) {
  const el = $("#stage");
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: false, preserveDrawingBuffer: true });
  renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
  renderer.setClearColor(0x03040a, 1);
  el.appendChild(renderer.domElement);
  const scene = new THREE.Scene();
  scene.fog = new THREE.FogExp2(0x03040a, 0.0035);
  const camera = new THREE.PerspectiveCamera(60, 1, 0.1, 3000);
  Object.assign(S, { renderer, scene, camera });

  // 一开始只有主核星辰：不再铺背景星尘，星空随记忆一颗颗长出来
  const fitCanvas = () => {
    const { width, height } = el.getBoundingClientRect();
    if (!width || !height) return;
    camera.aspect = width / height;
    camera.updateProjectionMatrix();
    renderer.setSize(width, height, false);
    if (!S.userZoomed) S.cam.dist = overviewDistance(S.galaxy?.systems || []);
  };
  fitCanvas();
  new ResizeObserver(fitCanvas).observe(el);
  bindControls(renderer.domElement);
}

// 核心记忆：一颗金色的主核星辰（外加一圈柔光），三段核心记忆都在它里面
function buildCore(THREE) {
  if (S.corePoints) { S.scene.remove(S.corePoints); S.corePoints.geometry.dispose(); }
  const secs = ["identity", "owner", "preferences"];
  const filled = S.core ? secs.filter((k) => (S.core.sections[k].content || "").trim()).length : 0;
  const lum = 0.55 + 0.15 * filled;                       // 核心记忆填得越满，主核越亮
  const pos = new Float32Array([0, 0, 0, 0, 0, 0]);
  const col = new Float32Array([1, 0.84, 0.42, 1, 0.72, 0.28]);
  const size = new Float32Array([16, 46]), br = new Float32Array([lum + 0.2, 0.22 + 0.06 * filled]);
  const hi = new Float32Array([0, 0]), ph = new Float32Array([0, 1.7]);
  const g = new THREE.BufferGeometry();
  g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
  g.setAttribute("aColor", new THREE.BufferAttribute(col, 3));
  g.setAttribute("aSize", new THREE.BufferAttribute(size, 1));
  g.setAttribute("aBright", new THREE.BufferAttribute(br, 1));
  g.setAttribute("aHi", new THREE.BufferAttribute(hi, 1));
  g.setAttribute("aPhase", new THREE.BufferAttribute(ph, 1));
  S.corePoints = new THREE.Points(g, makeMaterial(THREE));
  S.corePoints.userData.isCore = true;
  S.scene.add(S.corePoints);
}

// 记忆星：一个 Points 对象承载全部星星（1 万+ 依然流畅）
// 大小与亮度按时间先后：越新越大越亮，老星变小变暗但不会消失；融合出来的星按「代数」更大，颜色偏白紫。
function buildStars(THREE, list) {
  if (S.points) { S.scene.remove(S.points); S.points.geometry.dispose(); }
  const prevPos = S.prevPos || new Map(), first = !S.knownIds;
  S.stars = list; S.idToIdx = new Map();
  const n = list.length;
  const pos = new Float32Array(n * 3), col = new Float32Array(n * 3), size = new Float32Array(n),
    br = new Float32Array(n), hi = new Float32Array(n), ph = new Float32Array(n);
  const base = new Float32Array(n), final = new Float32Array(n * 3);
  const c = new THREE.Color();
  const now = Date.now() / 1000;
  S.anims = []; const ghosts = [];
  list.forEach((s, i) => {
    const [id, created, bright, imp, tag0, , gen = 0, fused = []] = s;
    const gcat = S.galaxy?.cat?.[id];
    const tag = gcat ? gcat[0] : tag0;          // v0.11.0：颜色按恒星系（大类）
    S.idToIdx.set(id, i);
    const f = n > 1 ? (n - 1 - i) / (n - 1) : 0; // 0 = 最新，1 = 最老
    const rr = rnd(hash(id) + 1);
    const spread = 22 + 73 * Math.min(1, n / 300);                       // 星少时聚在主核周围，星多了再铺开
    const R = 7 + spread * Math.sqrt(f) + rr() * 3;
    const arms = 5, arm = tag ? hash(tag) % arms : arms - 1;
    const ang = (arm / arms) * Math.PI * 2 + R * 0.075 + (rr() - 0.5) * 0.7;
    const gp = S.galaxy?.pos?.[id];              // v0.11.0：银河系布局（恒星系绕星系核、行星系聚在恒星系旁、星球绕行星系）
    const p = gp ? [gp[0], gp[1], gp[2]] : [Math.cos(ang) * R, (rr() - 0.5) * (1.5 + R * 0.12), Math.sin(ang) * R];
    final.set(p, i * 3); pos.set(p, i * 3);
    c.setHSL(systemHue(tag), tag ? 0.55 : 0.35, 0.72);
    if (gen > 0) c.lerp(new THREE.Color(0.86, 0.8, 1.0), Math.min(0.7, 0.35 + gen * 0.15));
    col.set([c.r, c.g, c.b], i * 3);
    const ageDays = Math.max(0, (now - created) / 86400);
    const recency = Math.max(1 - f, Math.pow(0.5, ageDays / 7));          // 时间顺序 + 真实时间，取较新的那个
    size[i] = (1.8 + 5.2 * Math.pow(recency, 1.3)) * (0.85 + imp * 0.06) * (1 + 0.3 * gen);
    base[i] = Math.min(1, 0.14 + 0.66 * Math.pow(recency, 1.1) + 0.2 * Math.min(1, bright / 1.5));
    ph[i] = rr() * 6.28;
    // 诞生 / 融合动画（首次打开页面不播）
    if (!first && !S.knownIds.has(id)) {
      const from = fused.length ? fused.map((m) => prevPos.get(m)).filter(Boolean) : [];
      if (from.length) {
        from.forEach((fp) => ghosts.push({ from: fp, to: p, color: [c.r, c.g, c.b] }));
        S.anims.push({ i, from: from[0], to: p, t0: performance.now() + 900, dur: 600, flash: 1, kind: "fuse" });
        pos.set(from[0], i * 3);
      } else {
        S.anims.push({ i, from: [0, 0, 0], to: p, t0: performance.now(), dur: 1600, flash: 1, kind: "birth" });
        pos.set([0, 0, 0], i * 3);
      }
    }
  });
  const g = new THREE.BufferGeometry();
  g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
  g.setAttribute("aColor", new THREE.BufferAttribute(col, 3));
  g.setAttribute("aSize", new THREE.BufferAttribute(size, 1));
  g.setAttribute("aBright", new THREE.BufferAttribute(br, 1));
  g.setAttribute("aHi", new THREE.BufferAttribute(hi, 1));
  g.setAttribute("aPhase", new THREE.BufferAttribute(ph, 1));
  g.computeBoundingSphere();
  S.points = new THREE.Points(g, makeMaterial(THREE, true));
  S.scene.add(S.points);
  S.positions = final; S.baseBright = base;
  S.knownIds = new Set(list.map((x) => x[0]));
  S.prevPos = new Map(list.map((x, i) => [x[0], [final[i * 3], final[i * 3 + 1], final[i * 3 + 2]]]));
  // 被吸收的成员：旧位置也记着，后面再融合时还能从它们那里飞过来
  if (n) { S.minT = list[0][1]; S.maxT = list[n - 1][1]; }
  const sysList = S.galaxy?.systems || [];
  if ((first || !prevPos.size) && !S.userZoomed) S.cam.dist = overviewDistance(sysList);
  buildGhosts(THREE, ghosts);
  buildSystems(THREE, sysList);
  $("#emptyHint").classList.toggle("hidden", n > 0);
  applyFilters();
}

function overviewDistance(systems) {
  const extent = systems.reduce((max, s) => Math.max(max, Math.hypot(...s.center) + s.radius), 0);
  const aspect = S.camera?.aspect || window.innerWidth / window.innerHeight;
  const fit = 1.53 / Math.min(1, aspect);
  return Math.min(600, Math.max(55, extent * fit));
}

// 融合动画：被吸收的星从原位置飞向新星，然后新星一闪
function buildGhosts(THREE, ghosts) {
  if (S.ghostPoints) { S.scene.remove(S.ghostPoints); S.ghostPoints.geometry.dispose(); S.ghostPoints = null; }
  if (!ghosts.length) return;
  const m = ghosts.length, pos = new Float32Array(m * 3), col = new Float32Array(m * 3), size = new Float32Array(m).fill(3.2),
    br = new Float32Array(m).fill(0.9), hi = new Float32Array(m), ph = new Float32Array(m);
  ghosts.forEach((gh, k) => { pos.set(gh.from, k * 3); col.set(gh.color, k * 3); });
  const g = new THREE.BufferGeometry();
  for (const [k, a, d] of [["position", pos, 3], ["aColor", col, 3], ["aSize", size, 1], ["aBright", br, 1], ["aHi", hi, 1], ["aPhase", ph, 1]]) g.setAttribute(k, new THREE.BufferAttribute(a, d));
  S.ghostPoints = new THREE.Points(g, makeMaterial(THREE));
  S.ghostPoints.userData = { ghosts, t0: performance.now(), dur: 1000 };
  S.scene.add(S.ghostPoints);
}

function stepAnims(now) {
  const ease = (x) => 1 - Math.pow(1 - x, 3);
  if (S.ghostPoints) {
    const { ghosts, t0, dur } = S.ghostPoints.userData; const k = Math.min(1, (now - t0) / dur);
    const pa = S.ghostPoints.geometry.getAttribute("position"), ba = S.ghostPoints.geometry.getAttribute("aBright");
    ghosts.forEach((gh, j) => { for (let d = 0; d < 3; d++) pa.array[j * 3 + d] = gh.from[d] + (gh.to[d] - gh.from[d]) * ease(k); ba.array[j] = 0.9 * (1 - k * 0.6); });
    pa.needsUpdate = true; ba.needsUpdate = true;
    if (k >= 1) { S.scene.remove(S.ghostPoints); S.ghostPoints.geometry.dispose(); S.ghostPoints = null; }
  }
  if (!S.anims || !S.anims.length || !S.points) return;
  const pa = S.points.geometry.getAttribute("position"), hi = S.points.geometry.getAttribute("aHi");
  S.anims = S.anims.filter((a) => {
    const k = Math.max(0, Math.min(1, (now - a.t0) / a.dur));
    for (let d = 0; d < 3; d++) pa.array[a.i * 3 + d] = a.from[d] + (a.to[d] - a.from[d]) * ease(k);
    hi.array[a.i] = k < 1 ? 0.6 + 0.4 * Math.sin(k * Math.PI) : 0;
    return k < 1;
  });
  pa.needsUpdate = true; hi.needsUpdate = true;
}

function visible(i) { return S.stars[i][1] <= S.cutoff; }

function applyFilters() {
  if (!S.points) return;
  const br = S.points.geometry.getAttribute("aBright"), hi = S.points.geometry.getAttribute("aHi");
  for (let i = 0; i < S.stars.length; i++) {
    let b = S.baseBright[i];
    if (!visible(i)) b = 0;
    else if (S.searchSet && !S.searchSet.has(S.stars[i][0])) b *= 0.07;
    if ((i === S.selected || i === S.hovered) && visible(i)) b = Math.max(b, 0.95);
    br.array[i] = b;
    if (!(S.anims && S.anims.some((a) => a.i === i))) hi.array[i] = i === S.hovered || i === S.selected ? 1 : 0;
  }
  br.needsUpdate = true; hi.needsUpdate = true;
}

// ---------------- 相机控制（左键旋转 / 中键平移 / 滚轮缩放） ----------------
function syncCamera() {
  const { theta, phi, dist, target } = S.cam;
  S.camera.position.set(target[0] + dist * Math.sin(phi) * Math.cos(theta), target[1] + dist * Math.cos(phi), target[2] + dist * Math.sin(phi) * Math.sin(theta));
  S.camera.lookAt(...target);
  S.camera.updateMatrixWorld();
}

function pointAtDepth(mouse, depth) {
  const rc = new S.three.Raycaster();
  rc.setFromCamera(mouse, S.camera);
  const forward = S.camera.getWorldDirection(new S.three.Vector3());
  return rc.ray.at(depth / rc.ray.direction.dot(forward), new S.three.Vector3());
}

function mouseNdc(e, dom) {
  const view = dom.getBoundingClientRect();
  return new S.three.Vector2((e.clientX - view.left) / view.width * 2 - 1, 1 - (e.clientY - view.top) / view.height * 2);
}

function cursorAnchor(e, dom) {
  syncCamera();
  const mouse = mouseNdc(e, dom), hit = pick(e);
  const hitDepth = hit?.point.clone().sub(S.camera.position).dot(S.camera.getWorldDirection(new S.three.Vector3()));
  const depth = hitDepth > S.camera.near ? hitDepth : S.cam.dist;
  return { mouse, depth, point: pointAtDepth(mouse, depth) };
}

function keepCursorAnchor(anchor, depth = anchor.depth) {
  syncCamera();
  const shift = anchor.point.clone().sub(pointAtDepth(anchor.mouse, depth));
  S.cam.target = S.cam.target.map((v, i) => v + shift.getComponent(i));
  syncCamera();
}

function bindControls(dom) {
  let drag = null;
  dom.addEventListener("pointerdown", (e) => {
    if (drag || ![0, 1].includes(e.button)) return;
    drag = { id: e.pointerId, button: e.button, x: e.clientX, y: e.clientY, moved: 0 };
    S.orbiting = true; S.lastInteract = performance.now();
    if (e.button === 1) {
      e.preventDefault();
      dom.setPointerCapture(e.pointerId);
      S.targetGoal = null;
      drag.anchor = cursorAnchor(e, dom);
    }
  });
  window.addEventListener("pointerup", (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    if (drag.button === 0 && drag.moved < 5 && e.target === dom) onClick(e);
    drag = null; S.orbiting = false; S.lastInteract = performance.now();
  });
  const cancelDrag = (e) => {
    if (drag?.id === e.pointerId) {
      drag = null; S.orbiting = false; S.lastInteract = performance.now();
    }
  };
  dom.addEventListener("pointercancel", cancelDrag);
  dom.addEventListener("lostpointercapture", cancelDrag);
  dom.addEventListener("auxclick", (e) => { if (e.button === 1) e.preventDefault(); });
  dom.addEventListener("pointermove", (e) => {
    if (drag?.id === e.pointerId) {
      const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      drag.moved += Math.abs(dx) + Math.abs(dy);
      if (drag.anchor) {
        keepCursorAnchor({ ...drag.anchor, mouse: mouseNdc(e, dom) });
      } else {
        S.cam.theta -= dx * 0.005;
        S.cam.phi = Math.min(3.0, Math.max(0.15, S.cam.phi - dy * 0.005));
      }
      drag.x = e.clientX; drag.y = e.clientY; S.lastInteract = performance.now();
      $("#tooltip").classList.add("hidden");
    } else onHover(e);
  });
  dom.addEventListener("wheel", (e) => {
    e.preventDefault();
    if (!e.deltaY) return;
    const oldDist = S.cam.dist;
    const nextDist = Math.min(600, Math.max(6, oldDist * (e.deltaY > 0 ? 1.1 : 0.9)));
    if (nextDist !== oldDist) {
      S.targetGoal = null;
      const anchor = cursorAnchor(e, dom);
      S.cam.dist = nextDist;
      // Scale the anchor's depth as the camera moves along the cursor ray.
      keepCursorAnchor(anchor, Math.max(S.camera.near * 1.01, anchor.depth * nextDist / oldDist));
      S.userZoomed = true;
    }
    S.lastInteract = performance.now();
  }, { passive: false });
}

function pick(e) {
  const THREE = S.three;
  const mouse = mouseNdc(e, S.renderer.domElement);
  const rc = new THREE.Raycaster();
  rc.setFromCamera(mouse, S.camera);
  rc.params.Points.threshold = Math.max(0.6, S.cam.dist * 0.012);
  const objs = [S.points, S.corePoints, ...(S.systemNodes || [])].filter(Boolean);
  let best = null;
  for (const hit of rc.intersectObjects(objs, false)) {
    const isCore = hit.object.userData.isCore;
    const node = hit.object.userData.nodes?.[hit.index];
    if (!isCore && !node && (!visible(hit.index) || (S.searchSet && !S.searchSet.has(S.stars[hit.index][0])))) continue;
    const score = hit.distanceToRay / Math.max(1, hit.distance) - (isCore ? 0.01 : 0);
    if (!best || score < best.score) best = { ...hit, isCore, node, score };
  }
  return best;
}

const CORE_TITLES = ["AI身份与名字", "主人是谁及称呼", "主人的喜好"];
function onHover(e) {
  if (!S.points && !S.corePoints) return;
  const h = pick(e);
  const tt = $("#tooltip");
  const prev = S.hovered;
  if (!h) { S.hovered = -1; tt.classList.add("hidden"); $("#stage").style.cursor = "default"; }
  else if (h.isCore) {
    S.hovered = -1;
    const secs = ["identity", "owner", "preferences"];
    tt.innerHTML = `<b>✦ 星系核 · 核心记忆</b>` + secs.map((k, i) => { const txt = S.core ? S.core.sections[k].content : "";
      return `<div><span class="meta">${CORE_TITLES[i]}：</span>${esc((txt || "（空）").slice(0, 60))}</div>`; }).join("") + `<div class="meta">点击打开核心记忆模块</div>`;
    showTip(e); $("#stage").style.cursor = "pointer";
  } else if (h.node) {
    S.hovered = -1;
    const n = h.node;
    tt.innerHTML = `<b>${n.major ? "行星系" : "恒星系"} · ${esc(n.name)}</b>`
      + `<div class="meta">${n.major ? esc(n.major) + " / " : ""}${n.count} 颗星球 · 点击聚焦</div>`;
    showTip(e); $("#stage").style.cursor = "pointer";
  } else {
    S.hovered = h.index;
    const s = S.stars[h.index];
    const path = S.galaxy?.cat?.[s[0]]?.filter(Boolean).join(" / ");
    tt.innerHTML = `<div>${esc(s[5])}</div><div class="meta">星球 #${s[0]}${path ? " · " + esc(path) : ""} · ${fmtDay(s[1])}</div>`;
    showTip(e); $("#stage").style.cursor = "pointer";
  }
  if (prev !== S.hovered) applyFilters();
}
function showTip(e) {
  const tt = $("#tooltip");
  tt.classList.remove("hidden");
  tt.style.left = Math.max(6, Math.min(window.innerWidth - tt.offsetWidth - 6, e.clientX + 14)) + "px";
  tt.style.top = Math.min(window.innerHeight - tt.offsetHeight - 6, e.clientY + 14) + "px";
}
function onClick(e) {
  const h = pick(e);
  if (!h) return;
  if (h.isCore) openPanel("core");
  else if (h.node) {
    $("#tooltip").classList.add("hidden");
    S.targetGoal = h.node.center;
    S.cam.dist = h.node.major ? 23 : Math.max(33, h.node.radius * 2.7);
    S.userZoomed = true;
    closeDrawer();
  }
  else openStar(S.stars[h.index][0]);
}

function flyTo(id) {
  const i = S.idToIdx.get(id);
  if (i === undefined) return;
  S.targetGoal = [S.positions[i * 3], S.positions[i * 3 + 1], S.positions[i * 3 + 2]];
  S.cam.dist = Math.min(S.cam.dist, 40);
  S.selected = i; applyFilters();
}

function animate(t) {
  requestAnimationFrame(animate);
  if (!S.renderer) return;
  const idle = performance.now() - S.lastInteract > 2500;
  if (S.autoRotate && !S.orbiting && idle && $("#drawer").classList.contains("hidden")) S.cam.theta += 0.0007;
  if (S.targetGoal) {
    const tg = S.cam.target;
    for (let k = 0; k < 3; k++) tg[k] += (S.targetGoal[k] - tg[k]) * 0.08;
    if (Math.hypot(...tg.map((v, k) => v - S.targetGoal[k])) < 0.05) S.targetGoal = null;
  }
  syncCamera();
  for (const label of S.minorLabels || []) label.visible = S.camera.position.distanceToSquared(label.position) < 75 ** 2;
  stepAnims(performance.now());
  for (const p of [S.points, S.corePoints, S.ghostPoints]) if (p) p.material.uniforms.uTime.value = t / 1000;
  S.renderer.render(S.scene, S.camera);
}

// ---------------- 数据加载 ----------------
// ---------------- 恒星系 / 行星系名字（v0.11.0） ----------------
function textSprite(THREE, text, big) {
  const cv = document.createElement("canvas"), ctx = cv.getContext("2d"), fs = big ? 44 : 30;
  ctx.font = `${big ? 600 : 400} ${fs}px "PingFang SC","Microsoft YaHei",sans-serif`;
  const w = Math.ceil(ctx.measureText(text).width) + 24;
  cv.width = w; cv.height = fs + 20;
  ctx.font = `${big ? 600 : 400} ${fs}px "PingFang SC","Microsoft YaHei",sans-serif`;
  ctx.fillStyle = big ? "rgba(255,226,160,0.98)" : "rgba(207,222,250,0.93)";
  ctx.shadowColor = "rgba(0,0,0,0.8)"; ctx.shadowBlur = 8;
  ctx.fillText(text, 12, fs + 4);
  const tex = new THREE.CanvasTexture(cv);
  const sp = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true, depthWrite: false, depthTest: false, sizeAttenuation: false, fog: false }));
  const k = big ? 0.00049 : 0.00046;
  sp.scale.set(cv.width * k, cv.height * k, 1);
  sp.center.set(0.5, big ? -0.48 : -0.3);
  return sp;
}

function nodeTexture(THREE, major) {
  const cv = document.createElement("canvas");
  cv.width = cv.height = 64;
  const ctx = cv.getContext("2d"), x = 32;
  if (major) {
    const glow = ctx.createRadialGradient(x, x, 1, x, x, 31);
    glow.addColorStop(0, "#fff"); glow.addColorStop(0.25, "rgba(255,255,255,.72)"); glow.addColorStop(1, "rgba(255,255,255,0)");
    ctx.fillStyle = glow;
    ctx.fillRect(0, 0, 64, 64);
    ctx.fillStyle = "#fff";
    ctx.beginPath();
    for (let i = 0; i < 8; i++) {
      const angle = i * Math.PI / 4, r = i % 2 ? 5 : 21;
      ctx.lineTo(x + Math.cos(angle) * r, x + Math.sin(angle) * r);
    }
    ctx.closePath(); ctx.fill();
  } else {
    ctx.strokeStyle = "#fff"; ctx.lineWidth = 5;
    ctx.beginPath(); ctx.arc(x, x, 22, 0, Math.PI * 2); ctx.stroke();
    ctx.fillStyle = "rgba(255,255,255,.55)";
    ctx.beginPath(); ctx.arc(x, x, 5, 0, Math.PI * 2); ctx.fill();
  }
  return new THREE.CanvasTexture(cv);
}

function systemLayer(THREE, nodes, major) {
  const g = new THREE.BufferGeometry(), colors = [], positions = [], color = new THREE.Color();
  for (const node of nodes) {
    color.setHSL(systemHue(node.major || node.name), major ? 0.67 : 0.42, major ? 0.78 : 0.66);
    colors.push(color.r, color.g, color.b);
    positions.push(...node.center);
  }
  g.setAttribute("position", new THREE.Float32BufferAttribute(positions, 3));
  g.setAttribute("color", new THREE.Float32BufferAttribute(colors, 3));
  const mat = new THREE.PointsMaterial({ map: nodeTexture(THREE, major), size: major ? 32 : 13, fog: false,
    sizeAttenuation: false, vertexColors: true, transparent: true, depthWrite: false, blending: THREE.AdditiveBlending });
  const layer = new THREE.Points(g, mat);
  layer.userData.nodes = nodes;
  return layer;
}

function buildSystems(THREE, systems) {
  if (S.systemGroup) {
    S.scene.remove(S.systemGroup);
    S.systemGroup.traverse((o) => { if (!o.isSprite) o.geometry?.dispose(); o.material?.map?.dispose(); o.material?.dispose(); });
  }
  S.systemGroup = new THREE.Group();
  S.systemNodes = [];
  S.minorLabels = [];
  const minors = [], links = [];
  for (const sys of systems) {
    const a = textSprite(THREE, `${sys.name} · ${sys.count}`, true);
    a.position.set(...sys.center);
    S.systemGroup.add(a);
    for (const mn of sys.minors || []) {
      const b = textSprite(THREE, mn.name, false);
      b.position.set(...mn.center);
      S.systemGroup.add(b);
      S.minorLabels.push(b);
      minors.push({ ...mn, major: sys.name });
      links.push(...sys.center, ...mn.center);
    }
  }
  if (systems.length) S.systemNodes.push(systemLayer(THREE, systems, true));
  if (minors.length) S.systemNodes.push(systemLayer(THREE, minors, false));
  if (links.length) {
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.Float32BufferAttribute(links, 3));
    S.systemGroup.add(new THREE.LineSegments(g, new THREE.LineBasicMaterial({ color: 0x91abd8, transparent: true, opacity: 0.3, depthWrite: false, fog: false })));
  }
  if (S.systemNodes.length) S.systemGroup.add(...S.systemNodes);
  S.scene.add(S.systemGroup);
}

async function loadMap() {
  const [m, core] = await Promise.all([api("/api/stars/map"), api("/api/core")]);
  S.core = core;
  S.galaxy = m.galaxy || null;
  const sig = m.stars.map((x) => x[0]).join(",") + "|" + (core.rev ?? "") + "|" + Math.floor(Date.now() / 3600000) + "|" +
    JSON.stringify(m.galaxy?.cat || {});
  if (S.three && sig === S.mapSig) { updateTimelineText(); return; }   // 没有变化就不重建
  S.mapSig = sig;
  if (S.three) { buildCore(S.three); buildStars(S.three, m.stars); }
  else { S.stars = m.stars; }
  updateTimelineText();
}
async function loadStats() {
  const s = await api("/api/stats");
  const systems = S.galaxy?.systems || [];
  const activeTokens = Number.isSafeInteger(s.active_memory_tokens)
    ? s.active_memory_tokens.toLocaleString("zh-CN") + " tok" : null;
  const chips = [
    ["星球", s.total], ["恒星系", systems.length], ["行星系", systems.reduce((n, sys) => n + (sys.minors?.length || 0), 0)],
    ["今日新增", "+" + s.today], ["核心", s.core_tokens + " tok"], ["技能", (s.skills ? s.skills.total : 0)],
    ["每轮注入约", s.est_tokens_per_turn + " tok"],
    ...(activeTokens === null ? [] : [["记忆约", activeTokens, "有效记忆正文总量的估算值，不含核心记忆、归档、已删除与已被融合的旧条目"]]),
    ["检索", (s.jieba ? "jieba" : "二元组") + (s.fts ? "+FTS5" : "") + (s.semantic ? "+语义·" + ({ small: "bge-small", m3: "BGE-M3", api: "Qwen3" }[s.semantic_model] || "") : "")],
  ];
  if (s.fused) chips.push(["融合星", s.fused]);
  if (s.deleted) chips.push(["已隐藏", s.deleted]);
  $("#stats").innerHTML = chips.map(([k, v, hint]) => `<span class="chip"${hint ? ` title="${esc(hint)}"` : ""}>${k} <b>${esc(v)}</b></span>`).join("");
  const b = $("#propBadge");
  b.textContent = s.pending_proposals; b.classList.toggle("hidden", !s.pending_proposals);
}
async function refresh() { await safe(loadMap); await safe(loadStats); }

// ---------------- 搜索 / 时间线 ----------------
let searchTimer;
$("#search").addEventListener("input", (e) => {
  clearTimeout(searchTimer);
  const q = e.target.value.trim();
  searchTimer = setTimeout(async () => {
    const dd = $("#searchResults");
    if (!q) { S.searchSet = null; dd.classList.add("hidden"); applyFilters(); return; }
    const res = await safe(() => api("/api/search?q=" + encodeURIComponent(q)));
    if (!res) return;
    S.searchSet = new Set(res.map((r) => r.id));
    applyFilters();
    dd.innerHTML = res.length
      ? `<div class="item meta">命中 ${res.length} 颗</div>` + res.slice(0, 12).map((r) => `<div class="item" data-id="${r.id}">${esc(r.summary)}<div class="meta">#${r.id} · ${fmtDay(r.created_at)} · ${esc(r.tags.join(" "))}</div></div>`).join("")
      : `<div class="item meta">没有找到</div>`;
    dd.classList.remove("hidden");
  }, 280);
});
$("#searchResults").addEventListener("click", (e) => {
  const it = e.target.closest(".item[data-id]");
  if (!it) return;
  const id = +it.dataset.id; flyTo(id); openStar(id); $("#searchResults").classList.add("hidden");
});
document.addEventListener("click", (e) => { if (!e.target.closest(".searchbox")) $("#searchResults").classList.add("hidden"); });

function updateTimelineText() {
  const v = +$("#tlSlider").value;
  if (v >= 1000 || !S.stars.length) { S.cutoff = Infinity; $("#tlText").textContent = "全部"; }
  else { S.cutoff = S.minT + (S.maxT - S.minT) * (v / 1000); $("#tlText").textContent = "截至 " + fmtDay(S.cutoff); }
  applyFilters();
}
$("#tlSlider").addEventListener("input", updateTimelineText);
$("#resetView").addEventListener("click", () => { S.cam = { theta: 0.6, phi: 0.82, dist: overviewDistance(S.galaxy?.systems || []), target: [0, 0, 0] }; S.targetGoal = null; S.userZoomed = false; S.selected = -1; applyFilters(); });
$("#autoRotate").addEventListener("change", (e) => (S.autoRotate = e.target.checked));

// ---------------- 抽屉面板 ----------------
function openDrawer(html) { $("#drawerBody").innerHTML = html; $("#drawer").classList.remove("hidden"); }
function closeDrawer() { $("#drawer").classList.add("hidden"); S.selected = -1; applyFilters(); }
$("#drawerClose").addEventListener("click", closeDrawer);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });
document.querySelectorAll("nav button").forEach((b) => b.addEventListener("click", () => openPanel(b.dataset.panel)));

function openPanel(name) { if (name === "skills") { location.href = "/skills"; return; } if (name === "eye") { location.href = "/eye"; return; } ({ core: panelCore, proposals: panelProposals, add: panelAdd, import: panelImport, sync: panelSync, settings: panelSettings, events: panelEvents })[name](); }

// —— 星星详情 ——
async function openStar(id, ownerToken = "") {
  const ownerHeaders = () => ownerToken ? { "X-StarWish-Owner": ownerToken } : {};
  const s = await safe(async () => {
    try { return await api("/api/stars/" + id, { headers: ownerHeaders() }); }
    catch (e) {
      if (e.status !== 403 || ownerToken) throw e;
      ownerToken = prompt("查看已隐藏的记忆，请输入星愿主人令牌：") || "";
      return ownerToken ? api("/api/stars/" + id, { headers: ownerHeaders() }) : null;
    }
  });
  if (!s) return;
  const i = S.idToIdx.get(id); if (i !== undefined) { S.selected = i; applyFilters(); }
  const del = !!s.deleted_at;
  openDrawer(`
    <h2>星球 #${s.id} ${del ? '<span class="warn">（已隐藏）</span>' : ""}</h2>
    <div class="bright-bar"><i style="width:${Math.min(100, (s.brightness / 1.5) * 100)}%"></i></div>
    <div class="kv">
      <span>亮度</span><span>${s.brightness.toFixed(3)}（手动增益 ×${s.boost.toFixed(2)}）</span>
      <span>创建</span><span>${fmtDate(s.created_at)}</span>
      <span>最近召回</span><span>${fmtDate(s.last_recalled_at)}</span>
      <span>召回次数</span><span>${s.recall_count}</span>
      <span>来源</span><span>${esc(s.source || "—")}</span>
      <span>恒星系</span><span>${esc(s.cat_major || "未分类")}</span>
      <span>行星系</span><span>${esc(s.cat_minor || "—")}</span>
      ${s.generation ? `<span>进化</span><span>第 ${s.generation} 代融合星 · 由 ${s.fused_from.length} 颗相似记忆归纳而成</span>` : ""}
    </div>
    ${s.members && s.members.length ? `<h3>融合前的记忆</h3><div id="sSources">${s.members.map((m) => `<div class="card"><div class="meta">#${m.id} · ${fmtDay(m.created_at)}${m.generation ? ` · 第 ${m.generation} 代` : ""}</div>${esc(m.summary)}${del || s.fused_into ? "" : sourceControl(m.id)}</div>`).join("")}</div>
      <div class="row"><button id="sUnfuse">拆开还原</button></div>` : ""}
    <label>摘要（召回时只发送摘要，省 token）</label><input id="sSummary" value="${esc(s.summary)}">
    <label>全文</label><textarea id="sContent" rows="7">${esc(s.content)}</textarea>
    <div class="grid2">
      <div><label>标签（逗号分隔）</label><input id="sTags" value="${esc(s.tags.join(", "))}"></div>
      <div><label>重要度</label><select id="sImp">${[1, 2, 3, 4, 5].map((v) => `<option ${v === s.importance ? "selected" : ""}>${v}</option>`).join("")}</select></div>
    </div>
    <div class="row">
      <button class="primary" id="sSave">保存</button>
      <button id="sBright">☀ 变亮</button><button id="sDim">☾ 变暗</button>
      ${del ? '<button id="sRestore">恢复</button>' : '<button class="danger" id="sDel">隐藏（软删除）</button>'}
    </div>
    <div class="sub" style="margin-top:8px">星星永远不会被真正删除：隐藏只是打标记，所有改动都记在事件日志里。</div>
    ${s.raw ? `<h3>原始对话</h3><pre>${esc(s.raw)}</pre>` : ""}
  `);
  if ($("#sSources")) $("#sSources").onclick = async (event) => {
    const button = event.target.closest("button[data-source-id]");
    if (!button || button.disabled) return;
    const node = button.nextElementSibling;
    if (node.dataset.loaded) {
      node.classList.toggle("hidden");
      button.setAttribute("aria-expanded", String(!node.classList.contains("hidden")));
      return;
    }
    button.disabled = true;
    const endpoint = `/api/recall/detail/${id}?evidence_id=${encodeURIComponent(button.dataset.sourceId)}`;
    try {
      let source;
      try { source = await api(endpoint, { headers: ownerHeaders() }); }
      catch (e) {
        if (e.status !== 403 || ownerToken) throw e;
        ownerToken = prompt("查看融合来源，请输入星愿主人令牌：") || "";
        if (!ownerToken) return;
        source = await api(endpoint, { headers: ownerHeaders() });
      }
      if (source.provenance?.evidence_id !== Number(button.dataset.sourceId)) {
        throw new Error("来源详情与请求不符，请重启星愿后重试。");
      }
      const ref = source.provenance.archive;
      const origin = ref.status === "verified" ? `已校验归档第 ${ref.start_line}–${ref.end_line} 行`
        : ref.status === "unavailable" ? "归档不可读取或未通过校验" : "没有可校验的归档引用";
      node.innerHTML = `<div class="meta">来源 · ${esc(origin)}</div><pre>${esc(source.raw || source.content)}</pre>
        ${(source.provenance.member_ids || []).map(sourceControl).join("")}`;
      node.dataset.loaded = "1";
      node.classList.remove("hidden");
      button.setAttribute("aria-expanded", "true");
    } catch (e) {
      toast(e.message, true);
    } finally { button.disabled = false; }
  };
  const act = (p, msg) => safe(async () => { const r = await api(`/api/stars/${id}/${p}`, { method: "POST", headers: ownerHeaders() }); toast(auditMessage(r, msg)); await refresh(); openStar(id, ownerToken); });
  $("#sSave").onclick = () => safe(async () => {
    const r = await api("/api/stars/" + id, { method: "PATCH", headers: ownerHeaders(), body: { summary: $("#sSummary").value, content: $("#sContent").value, tags: $("#sTags").value, importance: +$("#sImp").value } });
    toast(auditMessage(r, "已保存")); await refresh(); openStar(id, ownerToken);
  });
  $("#sBright").onclick = () => act("brighten", "变亮了");
  $("#sDim").onclick = () => act("dim", "变暗了");
  if ($("#sDel")) $("#sDel").onclick = () => confirm("隐藏这颗星？（可随时恢复）") && act("delete", "已隐藏");
  if ($("#sRestore")) $("#sRestore").onclick = () => act("restore", "已恢复");
  if ($("#sUnfuse")) $("#sUnfuse").onclick = () => confirm("把这颗融合星拆开，还原成原来的几颗？") && safe(async () => { const r = await api(`/api/stars/${id}/unfuse`, { method: "POST", headers: ownerHeaders() }); toast(auditMessage(r, "已拆开还原")); closeDrawer(); await refresh(); });
}

function sourceControl(sid) {
  return `<button type="button" data-source-id="${esc(sid)}" aria-expanded="false">查看来源 #${esc(sid)}</button><div class="hidden"></div>`;
}

// —— 核心记忆：独立模块页面 /core ——
function panelCore() { location.href = "/core"; }

// —— 提案 ——
async function panelProposals(showAll = false) {
  const list = await safe(() => api("/api/proposals?status=" + (showAll ? "all" : "pending")));
  if (!list) return;
  openDrawer(`
    <h2>核心记忆提案</h2>
    <div class="sub">来自 LLM 整理、MCP 工具或导入。批准前可以先改内容。批准需要核心记忆处于未上锁状态。</div>
    <div class="row"><button id="pAll">${showAll ? "只看待处理" : "查看全部历史"}</button></div>
    ${list.length ? "" : '<div class="sub" style="margin-top:14px">暂无提案。</div>'}
    ${list.map((p) => `
      <div class="card">
        <div class="meta">#${p.id} · ${esc(p.section_title)} · ${p.mode === "replace" ? "替换整段" : "追加"} · ${fmtDate(p.created_at)} · ${esc(p.source)} ${p.status !== "pending" ? "· <b>" + (p.status === "approved" ? "已批准" : "已拒绝") + "</b>" : ""}</div>
        ${p.reason ? `<div class="sub">理由：${esc(p.reason)}</div>` : ""}
        <textarea id="pc_${p.id}" rows="4" ${p.status !== "pending" ? "disabled" : ""}>${esc(p.content)}</textarea>
        ${p.status === "pending" ? `<div class="row"><button class="primary" data-ok="${p.id}">批准</button><button class="danger" data-no="${p.id}">拒绝</button></div>` : ""}
      </div>`).join("")}
  `);
  $("#pAll").onclick = () => panelProposals(!showAll);
  document.querySelectorAll("[data-ok]").forEach((b) => (b.onclick = () => {
    const id = b.dataset.ok;
    if (!confirm("批准后会修改核心记忆，确认？")) return;
    safe(async () => { await api(`/api/proposals/${id}/approve`, { method: "POST", body: { confirm: true, content: $("#pc_" + id).value } }); toast("已批准并写入核心记忆"); await refresh(); panelProposals(showAll); });
  }));
  document.querySelectorAll("[data-no]").forEach((b) => (b.onclick = () => safe(async () => { const r = await api(`/api/proposals/${b.dataset.no}/reject`, { method: "POST" }); toast(auditMessage(r, "已拒绝")); await refresh(); panelProposals(showAll); })));
}

// —— 新增星 ——
function panelAdd() {
  openDrawer(`
    <h2>点亮一颗新星</h2>
    <label>内容</label><textarea id="aContent" rows="6" placeholder="想让 AI 长期记住的事"></textarea>
    <label>摘要（可留空，自动生成）</label><input id="aSummary">
    <div class="grid2">
      <div><label>标签</label><input id="aTags" placeholder="例如：工作, 家人"></div>
      <div><label>重要度</label><select id="aImp"><option>1</option><option>2</option><option selected>3</option><option>4</option><option>5</option></select></div>
    </div>
    <label class="tl-check" style="margin-top:12px"><input type="checkbox" id="aMerge" checked> 与近似的旧星合并</label>
    <div class="row"><button class="primary" id="aGo">保存</button></div>
  `);
  $("#aGo").onclick = () => safe(async () => {
    const r = await api("/api/stars", { method: "POST", body: { content: $("#aContent").value, summary: $("#aSummary").value, tags: $("#aTags").value, importance: +$("#aImp").value, source: "panel", merge_near: $("#aMerge").checked } });
    toast(r.audit_pending ? `记录 #${r.id} 已保存，审计待补记` : r.merged ? `已合并到 #${r.id}` : r.duplicate ? `已存在 #${r.id}` : `新星 #${r.id} 已点亮`);
    await refresh(); flyTo(r.id); openStar(r.id);
  });
}

// —— 导入 ——
function panelImport() {
  openDrawer(`
    <h2>导入</h2>
    <div class="sub">支持：星汐(dsh-xingxi) 档案文件夹（记忆卡.md / 日记 / 原始对话）、普通 markdown/txt、ChatGPT 导出的 conversations.json。
    记忆卡第一章「我是谁」与「对方是谁」会变成<b>核心记忆提案</b>，其余条目变成星星；重复内容自动跳过。</div>
    <h3>按本机路径导入</h3>
    <label>文件或文件夹路径（例如 D:\\档案\\某某）</label><input id="iPath">
    <label>类型</label><select id="iKind"><option value="auto">自动识别</option><option value="xingxi">星汐档案</option><option value="text">markdown / txt</option><option value="chatgpt">ChatGPT conversations.json</option></select>
    <div class="row"><button class="primary" id="iGo">导入</button></div>
    <h3>上传文件</h3>
    <div class="sub">星汐档案可先打包成 .zip 上传。</div>
    <input type="file" id="iFile" multiple>
    <label>类型</label><select id="iKind2"><option value="auto">自动识别</option><option value="xingxi">星汐档案 zip</option><option value="text">markdown / txt</option><option value="chatgpt">ChatGPT conversations.json</option></select>
    <div class="row"><button class="primary" id="iUp">上传并导入</button></div>
    <pre id="iRes" class="hidden"></pre>
  `);
  const show = (r) => { const p = $("#iRes"); p.textContent = JSON.stringify(r, null, 2); p.classList.remove("hidden"); };
  $("#iGo").onclick = () => safe(async () => { const r = await api("/api/import/path", { method: "POST", body: { path: $("#iPath").value, kind: $("#iKind").value } }); show(r); toast("导入完成"); refresh(); });
  $("#iUp").onclick = () => safe(async () => {
    const files = $("#iFile").files; const out = [];
    for (const f of files) { const fd = new FormData(); fd.append("file", f); fd.append("kind", $("#iKind2").value); out.push({ file: f.name, ...(await api("/api/import/upload", { method: "POST", body: fd })) }); }
    show(out); toast("导入完成"); refresh();
  });
}

// —— 备份 / 整理 ——
async function panelSync() {
  const [local, st] = await Promise.all([safe(() => api("/api/sync/snapshots")), safe(() => api("/api/maintenance/status"))]);
  const pending = st ? Object.values(st.pending).reduce((a, b) => a + b, 0) : 0;
  openDrawer(`
    <h2>备份与整理</h2>
    <h3>对话整理与标签分类</h3>
    <div class="sub">${st?.llm_ready ? "使用整理模型归档对话，并为星球补齐大类、小类和主题标签。" : "未配置整理模型时，只能按已有标签粗分。"}
      待整理对话：<b>${pending}</b> 条 · 待补分类或标签：<b>${st?.pending_classification ?? "—"}</b> 颗。
      上次整理：${st?.last ? fmtDate(st.last.t) + `（新增 ${st.last.added ?? 0}，分类 ${st.last.assigned ?? 0}，补标签 ${st.last.tagged ?? 0}）` : "—"}</div>
    <div class="row"><button class="primary" id="mGo" ${st ? "" : "disabled"}>立即整理</button></div>
    <h3>星辰融合</h3>
    <div class="sub">相似的记忆会融合、归纳成一颗新星（配好 LLM 时由它归纳，否则朴素拼接）。原来的星不会删除，可随时拆开还原。每新增 8 颗星自动检查一次。</div>
    <div class="row"><button id="fusePrev">看看哪些会融合</button><button class="primary" id="fuseGo">立即融合归纳</button></div>
    <div id="fuseBox"></div>
    <h3>本地快照</h3>
    <div class="sub">保存在 soul/snapshots/（不含 config.json）。恢复前会自动再做一次快照，可回退。</div>
    <div class="row"><button id="snapGo">立即快照</button></div>
    ${(local || []).map((s) => `<div class="card"><div class="meta">${esc(s.name)} · ${(s.size / 1024).toFixed(1)} KB</div><button data-rl="${esc(s.name)}">从此快照恢复</button></div>`).join("") || '<div class="sub">暂无快照</div>'}
    <h3>WebDAV 云备份</h3>
    <div class="sub">在「设置」里填写地址、账号和备份口令（口令用于加密，未填则明文上传）。上次备份：${st && st.last_backup ? fmtDate(st.last_backup) : "—"}</div>
    <div class="row"><button class="primary" id="davGo">立即备份</button><button id="davList">查看云端版本</button></div>
    <div id="davBox"></div>
  `);
  const organizeNow = $("#mGo");
  organizeNow.onclick = () => safe(async () => {
    organizeNow.disabled = true;
    organizeNow.textContent = "整理中…";
    try {
      const r = await api("/api/maintenance/consolidate?background=false", { method: "POST" });
      toast(auditMessage(r, `${r.ok ? "整理完成" : "整理部分失败"}：补分类 ${r.assigned} 颗，补标签 ${r.tagged} 颗`), !r.ok);
      await refresh();
      if (organizeNow.isConnected && !$("#drawer").classList.contains("hidden")) await panelSync();
    } finally { organizeNow.disabled = false; organizeNow.textContent = "立即整理"; }
  });
  $("#fusePrev").onclick = () => safe(async () => { const r = await api("/api/stars/fuse/preview");
    $("#fuseBox").innerHTML = r.groups.map((g) => `<div class="card"><div class="meta">${g.ids.length} 颗 · 相似度 ${g.score}</div>${g.summaries.map(esc).join("<br>")}</div>`).join("") || '<div class="sub">现在没有足够相似的星。</div>'; });
  $("#fuseGo").onclick = () => safe(async () => { $("#fuseGo").disabled = true; $("#fuseGo").textContent = "融合中…";
    const r = await api("/api/stars/fuse", { method: "POST", body: {} });
    const pending = r.fused.find((item) => item.star.audit_pending)?.star;
    toast(auditMessage(pending, r.fused.length ? `融合了 ${r.fused.length} 组` : "现在没有足够相似的星")); closeDrawer(); await refresh(); });
  $("#snapGo").onclick = () => safe(async () => { const r = await api("/api/sync/snapshot", { method: "POST" }); toast("快照：" + r.name); panelSync(); });
  document.querySelectorAll("[data-rl]").forEach((b) => (b.onclick = () => {
    if (!confirm("用这个快照覆盖当前灵魂包？（会先自动备份当前状态）")) return;
    const pw = b.dataset.rl.endsWith(".enc") ? prompt("备份口令") : "";
    safe(async () => { await api("/api/sync/restore", { method: "POST", body: { name: b.dataset.rl, source: "local", passphrase: pw, confirm: true } }); toast("已恢复"); refresh(); });
  }));
  $("#davGo").onclick = () => safe(async () => { const r = await api("/api/sync/backup", { method: "POST" }); toast("已上传 " + r.name + (r.warning ? " · " + r.warning : ""), !!r.warning); });
  $("#davList").onclick = () => safe(async () => {
    const list = await api("/api/sync/remote");
    $("#davBox").innerHTML = list.map((s) => `<div class="card"><div class="meta">${esc(s.name)} · ${(s.size / 1024).toFixed(1)} KB</div><button data-rr="${esc(s.name)}">从云端恢复</button></div>`).join("") || '<div class="sub">云端暂无备份</div>';
    document.querySelectorAll("[data-rr]").forEach((b) => (b.onclick = () => {
      if (!confirm("用云端版本覆盖当前灵魂包？（会先自动做本地快照）")) return;
      safe(async () => { await api("/api/sync/restore", { method: "POST", body: { name: b.dataset.rr, source: "remote", confirm: true } }); toast("已从云端恢复"); refresh(); });
    }));
  });
}

// —— 设置 ——
function panelSettings() { toggleSettings(); }   // v0.8.0：设置改为独立窗口（web/settings.js），点「设置」开 / 关

// —— 向量模型状态卡 ——
const EMB_NAME = { small: "内置 bge-small-zh", m3: "BGE-M3", api: "Qwen3-Embedding 接口" };
function embedPanel() {
  const box = $("#embBox"); if (!box) return;
  box.innerHTML = `<div class="row"><button id="embRefresh" type="button">刷新模型状态</button>
      <span class="meta" id="embStatusNote" role="status">正在读取…</span></div>
    <div class="meta" id="embActionNote" role="status"></div><div id="embDetails"></div>`;
  const refreshButton = box.querySelector("#embRefresh");
  const note = box.querySelector("#embStatusNote");
  const action = box.querySelector("#embActionNote");
  const details = box.querySelector("#embDetails");
  let pendingRead, timer, watching = false, submitting = false, clearingM3 = false, lastMarkup;

  function refreshStatus(manual = false) {
    clearTimeout(timer);
    if (!box.isConnected) return;
    if (manual) {
      refreshButton.disabled = true;
      refreshButton.textContent = "刷新中…";
      note.textContent = "正在刷新模型状态…";
    }
    if (pendingRead) return pendingRead;
    pendingRead = api("/api/embed/status", { cache: "no-store" }).then(st => {
      if (!box.isConnected) return;
      watching = Object.values(st.jobs || {}).some(j => j.state === "running") || st.backfill.state === "running";
      render(st);
      const text = `最近检查：${fmtDate(Date.now() / 1000)}`;
      if (note.textContent !== text) note.textContent = text;
    }).catch(e => {
      if (box.isConnected) note.textContent = `状态读取失败：${e.message}。可点击刷新重试。`;
    }).finally(() => {
      pendingRead = null;
      refreshButton.disabled = false;
      refreshButton.textContent = "刷新模型状态";
      if ((watching || submitting) && box.isConnected) timer = setTimeout(refreshStatus, 2000);
    });
    return pendingRead;
  }

  async function install(kind, button) {
    if (submitting || (kind === "m3" && clearingM3)) return;
    submitting = true;
    button.disabled = true;
    action.textContent = kind === "deps" ? "正在提交运行库安装…" : "正在提交模型下载…";
    try {
      const result = await api("/api/embed/install", { method: "POST", body: { kind } });
      if (!box.isConnected) return;
      if (pendingRead) await pendingRead;
      watching = Object.values(result.jobs || {}).some(job => job.state === "running");
      action.textContent = "";
      await refreshStatus();
    } catch (e) {
      if (box.isConnected) {
        const olderServer = kind === "deps" && e.status === 400 && e.message.includes("只有 small / m3");
        action.textContent = olderServer ? "当前服务仍在使用旧版安装接口，请重启星愿后重试。" : `未能提交安装：${e.message}`;
      }
    } finally {
      submitting = false;
      if (button.isConnected) button.disabled = false;
    }
  }

  async function clearM3() {
    if (submitting || clearingM3) return;
    if (!confirm("清除 BGE-M3 的模型文件和下载残留？已保存的记忆和向量不会删除。")) return;
    clearingM3 = true;
    action.textContent = "正在清除 BGE-M3 部署…";
    for (const id of ["#embM3", "#embM3Del"]) {
      const button = details.querySelector(id);
      if (button) button.disabled = true;
    }
    try {
      const { removed } = await api("/api/embed/models/m3", { method: "DELETE" });
      action.textContent = removed ? `已清除 BGE-M3 部署（${(removed / 1e6).toFixed(1)}MB）。` : "清除完成。";
    } catch (e) {
      action.textContent = `未能清除 BGE-M3：${e.message}`;
    } finally {
      clearingM3 = false;
      lastMarkup = undefined;
      if (pendingRead) await pendingRead;
      refreshStatus();
    }
  }

  function render(st) {
    const mb = (b) => (b / 1e6).toFixed(1) + "MB";
    const job = (j) => !j ? "" : j.state === "running" ? ` · ${j.total ? `下载中 ${Math.min(100, Math.round(100 * j.done / j.total))}%` : "正在准备下载…"}` : j.state === "error" ? ` · <span class="warn">下载失败：${esc(j.error)}</span>` : "";
    const L = st.local, cov = st.coverage, deps = st.jobs?.deps;
    const m3Busy = L.m3.job?.state === "running";
    const m3HasFiles = L.m3.has_files ?? (L.m3.installed || L.m3.bytes > 0);
    const m3CleanupHint = m3Busy ? "下载中，结束后可清除。" : !m3HasFiles ? "没有可清除的部署文件。" :
      "只清除 BGE-M3 模型与下载残留，保留记忆和向量。";
    const depBusy = deps?.state === "running";
    const depPhase = { queued: "等待安装", installing: "正在安装", verifying: "正在验证" };
    const depLabel = depBusy ? depPhase[deps.phase] || "正在安装" : st.deps_ok ? "运行库已就绪" : deps?.state === "error" ? "运行库安装未完成" : "缺少运行库";
    const depModules = Object.entries(st.deps || {}).map(([name, dep]) =>
      `${esc(name)} ${dep.ok ? `已就绪 ${esc(dep.version)}` : "未就绪"}`).join(" · ");
    const depMessage = depBusy ? `<div class="meta">${esc(deps.log || depLabel)}</div><progress aria-label="运行库安装进度"></progress>` :
      deps?.state === "error" ? `<div class="warn">${esc(deps.phase ? deps.error : "上次安装失败，请重试。")}</div>` :
      deps?.state === "done" && st.deps_ok ? '<div class="meta">已验证运行库可以加载。</div>' : "";
    const markup = `
      <div class="card"><div>正在使用：<b>${st.active ? EMB_NAME[st.active] : "无（只用字面检索）"}</b>${st.note ? ` · <span class="warn">${esc(st.note)}</span>` : ""}</div>
        <div class="meta">已有向量 ${cov.done}/${cov.total} 颗星${st.backfill.state === "running" ? " · 正在后台补齐…" : ""}</div></div>
      <div class="card"><b>本地运行库</b> · <span class="${depBusy ? "meta" : st.deps_ok ? "okc" : "warn"}">${depLabel}</span>
        <div class="meta">${depModules}${!st.deps_ok && !depBusy ? ` · 安装约 ${st.deps_mb}MB` : ""}</div>${depMessage}</div>
      <div class="card"><b>① 内置 bge-small-zh int8</b> · 512 维 · ${L.small.installed ? `<span class="okc">已就绪 ${mb(L.small.bytes)}</span>` : `<span class="warn">未找到，需下载 ${L.small.need_mb}MB</span>`}${job(L.small.job)}
        <div class="meta">常驻默认，完整包自带；中文为主，CPU 上每条约 10 毫秒。</div></div>
      <div class="card"><b>② BGE-M3 int8</b> · 1024 维 · ${L.m3.installed ? `<span class="okc">已部署 ${mb(L.m3.bytes)}</span>` : `未安装（约 ${L.m3.need_mb}MB）`}${job(L.m3.job)}
        ${!L.m3.installed && m3HasFiles && !m3Busy ? '<div class="meta">检测到未完成的部署文件，可继续部署或清除。</div>' : ""}
        <div class="meta">中英等 100+ 语言、长文本更强；占内存约 1GB，放在程序目录 models/embed/m3，不进灵魂包。</div></div>
      <div class="card"><b>③ Qwen3-Embedding 接口</b> · ${st.api.configured ? `<span class="okc">已填写（${esc(st.api.model)}${st.api.dimensions ? " · " + st.api.dimensions + " 维" : ""}）</span>` : "未选择接口模型（在「默认模型」里选）"}${st.api.error ? ` · <span class="warn">${esc(st.api.error)}</span>` : ""}
        <div class="meta">在「模型服务」添加服务商（如阿里云百炼、硅基流动）并同步模型后，到「默认模型」选向量模型。按量计费，记忆内容会发给接口方。</div></div>
      <div class="row">
        ${!st.deps_ok || depBusy ? `<button id="embDeps" ${depBusy ? "disabled" : ""}>${depBusy ? depLabel + "…" : deps?.state === "error" ? "重试安装运行库" : "一键安装运行库"}</button>` : ""}
        ${!L.small.installed ? `<button id="embSmall" ${L.small.job?.state === "running" ? "disabled" : ""}>下载内置模型</button>` : ""}
        ${L.m3.installed ? '<button id="embM3" disabled>BGE-M3 已部署</button>' : `<button class="primary" id="embM3" ${m3Busy || clearingM3 ? "disabled" : ""}>一键部署 BGE-M3（约 ${L.m3.need_mb}MB）</button>`}
        <button id="embTest">检查向量接口</button><button id="embRe">重新补齐向量</button>
      </div>
      <div class="row">
        <button class="danger" id="embM3Del" aria-describedby="embM3ClearHint" ${!m3HasFiles || m3Busy || clearingM3 ? "disabled" : ""}>一键清除 BGE-M3 部署</button>
        <span class="meta" id="embM3ClearHint">${m3CleanupHint}</span>
      </div>`;
    if (markup === lastMarkup) return;
    lastMarkup = markup;
    details.innerHTML = markup;
    const bind = (id, handler) => {
      const button = details.querySelector(id);
      if (button) button.onclick = () => handler(button);
    };
    bind("#embDeps", button => install("deps", button));
    bind("#embSmall", button => install("small", button));
    bind("#embM3", button => confirm(`下载 BGE-M3（约 ${L.m3.need_mb}MB）到程序目录？下载完在上面选「②」并保存即可切换。`) && install("m3", button));
    bind("#embM3Del", clearM3);
    bind("#embTest", () => safe(async () => { const r = await api("/api/embed/test", { method: "POST" }); toast(`接口可用：${r.dim} 维 · ${r.ms} 毫秒 · 「羽绒服」与「保暖外套」相似度 ${r.sim}`); refreshStatus(); }));
    bind("#embRe", () => safe(async () => { await api("/api/embed/backfill", { method: "POST" }); toast("已在后台补齐"); refreshStatus(); }));
  }

  refreshButton.onclick = () => refreshStatus(true);
  refreshStatus();
}

// —— 事件日志 ——
const EV = { star_add: "新星", star_edit: "编辑星", embed_switch: "换向量模型", embed_model_download: "下载向量模型", embed_install: "部署向量模型", star_fuse: "融合", star_unfuse: "拆开", star_merge: "合并", star_soft_delete: "隐藏", star_restore: "恢复", star_brighten: "变亮", star_dim: "变暗",
  core_edit: "改核心(旧)", core_change: "改核心", skill_change: "技能修改", skill_staged: "技能待审", evolve_review: "技能巡检", skill_feedback: "技能反馈", core_lock: "锁定/解锁", proposal_create: "新提案", proposal_approve: "批准提案", proposal_reject: "拒绝提案", recall: "召回",
  recall_detail: "查看全文", archive_append: "归档", consolidate: "整理", snapshot_local: "快照", backup_webdav: "云备份", restore: "恢复快照", server_start: "启动" };
async function panelEvents() {
  const list = await safe(() => api("/api/events?limit=200"));
  if (!list) return;
  openDrawer(`<h2>事件日志</h2><div class="sub">soul/events.jsonl 只追加不修改，记录每一次变化，永久可追溯。</div>
    ${list.map((e) => `<div class="card"><div class="meta">${esc(e.ts)} · <b>${esc(EV[e.type] || e.type)}</b>${e.id ? " · #" + e.id : ""}</div>${esc(JSON.stringify(Object.fromEntries(Object.entries(e).filter(([k]) => !["ts", "t", "type", "id"].includes(k))))).slice(0, 300)}</div>`).join("")}`);
}

// ---------------- 启动 ----------------
(async function main() {
  const chrome = $("#mapChrome"), timeline = $("#timeline"), root = document.documentElement;
  const measure = new ResizeObserver(() => {
    if (chrome) root.style.setProperty("--map-chrome-bottom", `${chrome.offsetTop + chrome.offsetHeight}px`);
    root.style.setProperty("--map-timeline-height", `${timeline.offsetHeight}px`);
  });
  if (chrome) measure.observe(chrome);
  measure.observe(timeline);
  initSettings({ api, toast, esc, safe, refresh, embedPanel });
  initMcpStatus();
  initDrawers({ api, toast, esc, safe, refresh });
  if (location.hash.startsWith("#settings")) toggleSettings(true, location.hash.slice(10));   // 例如 #settings/data/webdav
  const THREE = await loadThree();
  if (THREE) {
    try { S.three = THREE; initScene(THREE); requestAnimationFrame(animate); }
    catch (error) {
      S.three = null;
      console.warn("WebGL unavailable", error);
      $("#noThree").textContent = "当前环境没有可用的 WebGL。统计、设置与其他功能仍可使用。";
      $("#noThree").classList.remove("hidden");
    }
  } else $("#noThree").classList.remove("hidden");
  await refresh();
  setInterval(() => safe(loadStats), 30000);
  setInterval(() => { if (document.visibilityState === "visible" && $("#drawer").classList.contains("hidden")) safe(loadMap); }, 20000);  // 新记忆在使用中一颗颗长出来
  window.__starwish = S; // 调试用
})();

// 桌面版心跳：页面全部关闭后，后台服务才会自动退出（仅浏览器兜底模式用到）
setInterval(() => fetch("/api/ping", { method: "POST" }).catch(() => {}), 15000); fetch("/api/ping", { method: "POST" }).catch(() => {});
