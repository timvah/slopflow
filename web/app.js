const state = {
  status: null,
  projects: [],
  projectId: null,
  project: null,
  mode: "flow", // "flow" | "scenes"
  tool: "select", // "select" | "pan" | "note"
  spaceDown: false,
  cam: { x: 60, y: 80, zoom: 0.9 },
  nodes: {}, // key -> { x, y }
  viewerSlotByScene: {}, // sceneId -> "image" | "video"
  waveformCache: {},
  activeAudio: null, // { key, el }
  saveTimer: null,
  isDraggingNode: false,
  editingText: false,
};

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];

function esc(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function fmtTime(sec) {
  const s = Math.max(0, Number(sec) || 0);
  const m = Math.floor(s / 60);
  const r = s - m * 60;
  return `${m}:${r.toFixed(1).padStart(4, "0")}`;
}

function toast(msg, level = "info") {
  const el = document.createElement("div");
  el.className = `toast ${level}`;
  el.textContent = msg;
  $("#toastStack").appendChild(el);
  setTimeout(() => {
    el.style.transition = "opacity 0.25s ease";
    el.style.opacity = "0";
    setTimeout(() => el.remove(), 260);
  }, 2400);
}

function getSessionToken() {
  return document.querySelector('meta[name="slopflow-token"]')?.content || "";
}

async function api(url, opts = {}) {
  const token = getSessionToken();
  const headers = { ...(opts.headers || {}) };
  if (token) headers["X-Slopflow-Token"] = token;
  const res = await fetch(url, { ...opts, headers });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.error || `HTTP ${res.status}`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

function stopAudio() {
  if (state.activeAudio) {
    state.activeAudio.el.pause();
    state.activeAudio = null;
  }
  $$(".play-circle").forEach((b) => (b.textContent = "▶"));
  $$(".mini-play").forEach((b) => (b.textContent = "▶"));
}

function pendingPins() {
  return (state.project?.pins || []).filter((p) => (p.status || "pending") === "pending");
}

// ---------------------------------------------------------------------------
// Init & Live Sync
// ---------------------------------------------------------------------------

async function init() {
  try {
    state.status = await api("/api/status");
  } catch {
    // ignore
  }
  if (state.status?.single_project) {
    $("#overviewBtn")?.classList.add("hidden");
    $("#newBoardMenuBtn")?.classList.add("hidden");
  }
  bindUI();
  bindCanvasNavigation();
  await refreshProjects(true);
  connectSSE();
}

async function refreshProjects(selectFirst = false) {
  const data = await api("/api/projects");
  state.projects = data.projects || [];
  if (selectFirst && !state.projectId && state.projects.length) {
    state.projectId = state.projects[0].id;
  }
  if (state.projectId && !state.projects.some((p) => p.id === state.projectId)) {
    state.projectId = state.projects[0]?.id || null;
  }
  renderBoardMenu();
  if (!$("#overviewModal")?.classList.contains("hidden")) renderOverviewGrid();
  if (state.projectId) {
    await loadProject(state.projectId, true);
  }
}

async function loadProject(pid, autoFit = false) {
  stopAudio();
  const proj = await api(`/api/projects/${encodeURIComponent(pid)}`);
  state.projectId = pid;
  state.project = proj;
  state.nodes = { ...(proj.layout?.nodes || {}) };

  if (autoFit) {
    state.mode = (proj.flow && proj.flow.length) ? "flow" : "scenes";
    $$(".mode-btn").forEach((b) => b.classList.toggle("active", b.dataset.mode === state.mode));
  }

  $("#boardTitle").textContent = proj.title;
  document.title = `${proj.title} — slopflow`;
  if (proj.parse_warning) {
    toast(proj.parse_warning, "warn");
  }
  updateAgentBadge();
  renderBoardMenu();
  if (!$("#overviewModal")?.classList.contains("hidden")) renderOverviewGrid();

  if (autoFit && proj.layout?.viewport && typeof proj.layout.viewport.zoom === "number") {
    state.cam = { ...proj.layout.viewport };
  }

  renderCanvas();
  if (autoFit && !proj.layout?.viewport) {
    requestAnimationFrame(() => setTimeout(() => fitToScreen(false), 60));
  }
  if (!$("#sourceDrawer").classList.contains("hidden")) {
    renderSourceDrawer();
  }
}

function connectSSE() {
  const es = new EventSource("/api/events");
  const dot = $("#liveIndicator");
  es.onopen = () => dot.classList.remove("offline");
  es.onerror = () => dot.classList.add("offline");
  es.addEventListener("workspace_changed", async (ev) => {
    if (state.isDraggingNode || state.editingText) return;
    try {
      const payload = JSON.parse(ev.data || "{}");
      const data = await api("/api/projects");
      state.projects = data.projects || [];
      renderBoardMenu();
  if (!$("#overviewModal")?.classList.contains("hidden")) renderOverviewGrid();
      if (state.projectId && (payload.projects || []).includes(state.projectId)) {
        await loadProject(state.projectId, false);
      }
    } catch {
      // ignore
    }
  });
  es.addEventListener("toast", (ev) => {
    try {
      const d = JSON.parse(ev.data || "{}");
      if (d.message) toast(d.message, d.level || "info");
    } catch {
      // ignore
    }
  });
}

function updateAgentBadge() {
  const count = pendingPins().length;
  const el = $("#agentCount");
  el.textContent = count;
  el.classList.toggle("hidden", count === 0);
}

// ---------------------------------------------------------------------------
// Camera / Pan / Zoom
// ---------------------------------------------------------------------------

function applyCamera() {
  const world = $("#world");
  world.style.transform = `translate(${state.cam.x}px, ${state.cam.y}px) scale(${state.cam.zoom})`;
  const vp = $("#viewport");
  const step = 28 * state.cam.zoom;
  vp.style.backgroundSize = `${step}px ${step}px`;
  vp.style.backgroundPosition = `${state.cam.x}px ${state.cam.y}px`;
  $("#zoomResetBtn").textContent = `${Math.round(state.cam.zoom * 100)}%`;
}

function screenToWorld(cx, cy) {
  return {
    x: (cx - state.cam.x) / state.cam.zoom,
    y: (cy - state.cam.y) / state.cam.zoom,
  };
}

function zoomAt(factor, cx = window.innerWidth / 2, cy = window.innerHeight / 2) {
  const next = Math.max(0.25, Math.min(2.2, state.cam.zoom * factor));
  const wx = (cx - state.cam.x) / state.cam.zoom;
  const wy = (cy - state.cam.y) / state.cam.zoom;
  state.cam.zoom = next;
  state.cam.x = cx - wx * next;
  state.cam.y = cy - wy * next;
  applyCamera();
  scheduleSaveLayout();
}

function fitToScreen(save = true) {
  const nodes = $$(".c-node");
  if (!nodes.length) {
    state.cam = { x: 80, y: 90, zoom: 1 };
    applyCamera();
    return;
  }
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const el of nodes) {
    const x = parseFloat(el.dataset.x) || 0;
    const y = parseFloat(el.dataset.y) || 0;
    const w = el.offsetWidth || 320;
    const h = el.offsetHeight || 160;
    minX = Math.min(minX, x);
    minY = Math.min(minY, y);
    maxX = Math.max(maxX, x + w);
    maxY = Math.max(maxY, y + h);
  }
  const padX = 90;
  const padTop = 90;
  const padBot = 100;
  const bw = Math.max(200, maxX - minX);
  const bh = Math.max(200, maxY - minY);
  const zx = (window.innerWidth - padX * 2) / bw;
  const zy = (window.innerHeight - padTop - padBot) / bh;
  const zoom = Math.max(0.32, Math.min(1.05, Math.min(zx, zy)));
  state.cam.zoom = zoom;
  state.cam.x = (window.innerWidth - bw * zoom) / 2 - minX * zoom;
  state.cam.y = padTop + (window.innerHeight - padTop - padBot - bh * zoom) / 2 - minY * zoom;
  applyCamera();
  if (save) scheduleSaveLayout();
}

function scheduleSaveLayout() {
  if (!state.projectId) return;
  clearTimeout(state.saveTimer);
  state.saveTimer = setTimeout(() => {
    api(`/api/projects/${encodeURIComponent(state.projectId)}/layout`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ nodes: state.nodes, viewport: state.cam }),
    }).catch(() => {});
  }, 320);
}

// ---------------------------------------------------------------------------
// Auto-Layout Calculation (Calm horizontal story columns)
// ---------------------------------------------------------------------------

function computeDefaultPositions(proj) {
  const map = {};
  const colGap = 420;
  const startX = 0;
  const startY = 0;
  const isWide = proj.aspect === "16:9";
  const imgEstH = isWide ? 190 : 410;

  proj.scenes.forEach((sc, idx) => {
    const cx = startX + idx * colGap;
    let cy = startY;

    map[`hdr:${sc.id}`] = { x: cx, y: cy };
    cy += 48;

    map[`vis:${sc.id}`] = { x: cx, y: cy };
    cy += (sc.assets.image || sc.assets.video ? imgEstH : 210) + 18;

    map[`txt:${sc.id}`] = { x: cx, y: cy };
    cy += Math.max(106, Math.ceil((sc.script?.length || 40) / 36) * 24 + 52) + 16;

    if (sc.assets.voiceover?.exists) {
      map[`vo:${sc.id}`] = { x: cx, y: cy };
      cy += 116;
    }
    if (sc.assets.sfx?.exists) {
      map[`sfx:${sc.id}`] = { x: cx, y: cy };
      cy += 116;
    }

    // Place attached pins neatly to the right/bottom of the scene column
    const scPins = (proj.pins || []).filter((p) => p.scene_id === sc.id);
    scPins.forEach((p, pIdx) => {
      if (p.pos && typeof p.pos.x === "number") {
        map[`pin:${p.id}`] = { x: p.pos.x, y: p.pos.y };
      } else {
        const anchorKey =
          p.slot === "voiceover" && map[`vo:${sc.id}`]
            ? `vo:${sc.id}`
            : p.slot === "sfx" && map[`sfx:${sc.id}`]
            ? `sfx:${sc.id}`
            : `vis:${sc.id}`;
        const anchor = map[anchorKey] || { x: cx, y: startY + 60 };
        map[`pin:${p.id}`] = {
          x: anchor.x + (idx % 2 === 0 ? 48 : -248),
          y: anchor.y + 30 + pIdx * 170,
        };
        // Avoid overlapping right edge inside column by nudging to a clean free lane below
        map[`pin:${p.id}`] = {
          x: cx + 36,
          y: cy + 8 + pIdx * 190,
        };
      }
    });
  });

  // Unattached sticky notes
  (proj.pins || [])
    .filter((p) => !p.scene_id && p.pos)
    .forEach((p) => {
      map[`pin:${p.id}`] = { x: p.pos.x, y: p.pos.y };
    });

  return map;
}

function getPos(key, defaults) {
  return state.nodes[key] || defaults[key] || { x: 0, y: 0 };
}

// ---------------------------------------------------------------------------
// Canvas Rendering (Flow Map & Scenes Board)
// ---------------------------------------------------------------------------

const STATUS_META = {
  done: { label: "Done", next: "review" },
  review: { label: "Needs review", next: "working" },
  working: { label: "Working…", next: "todo" },
  todo: { label: "To do", next: "done" },
};

function renderCanvas() {
  const layer = $("#nodesLayer");
  layer.innerHTML = "";
  const proj = state.project;
  if (!proj) return;

  if (state.mode === "flow" && proj.flow && proj.flow.length) {
    renderFlowCanvas(layer, proj);
  } else {
    renderScenesCanvas(layer, proj);
  }

  applyCamera();
  requestAnimationFrame(drawConnectors);
}

function computeFlowPositions(proj) {
  const steps = proj.flow || [];
  const byId = Object.fromEntries(steps.map((s) => [s.id, s]));
  const depthMemo = {};

  const getDepth = (id, seen = new Set()) => {
    if (id in depthMemo) return depthMemo[id];
    if (seen.has(id)) return 0;
    seen.add(id);
    const st = byId[id];
    if (!st || !st.inputs?.length) return (depthMemo[id] = 0);
    const d = 1 + Math.max(...st.inputs.map((inp) => getDepth(inp, seen)));
    depthMemo[id] = d;
    return d;
  };

  const cols = {};
  steps.forEach((s) => {
    const d = getDepth(s.id);
    (cols[d] ||= []).push(s);
  });

  const colW = 368;
  const map = {};
  Object.keys(cols)
    .map(Number)
    .sort((a, b) => a - b)
    .forEach((d) => {
      const list = cols[d];
      const estHeights = list.map((s) => estimateFlowHeight(s, proj));
      const totalH = estHeights.reduce((a, b) => a + b, 0) + Math.max(0, list.length - 1) * 32;
      let y = -totalH / 2;
      if (d === 0 && proj.plan?.length) y = -280;
      list.forEach((s, i) => {
        map[`flow:${s.id}`] = { x: d * colW, y };
        y += estHeights[i] + 32;
      });
    });

  // Put Plan / Next Steps card cleanly under Column 0
  if (proj.plan?.length) {
    const first = cols[0]?.[0];
    const fp = first ? map[`flow:${first.id}`] : { x: 0, y: -260 };
    map["plan:main"] = { x: fp.x, y: fp.y + estimateFlowHeight(first, proj) + 28 };
  }

  // Place pins cleanly below their matching step (image->visuals, vo->voice, sfx->sfx)
  const pinCountByAnchor = {};
  (proj.pins || []).forEach((pin) => {
    if (pin.pos && typeof pin.pos.x === "number" && state.nodes[`fpin:${pin.id}`]) {
      map[`fpin:${pin.id}`] = state.nodes[`fpin:${pin.id}`];
      return;
    }
    const anchorStep = findFlowStepForPin(proj, pin);
    if (anchorStep && map[`flow:${anchorStep.id}`]) {
      const ap = map[`flow:${anchorStep.id}`];
      const n = pinCountByAnchor[anchorStep.id] || 0;
      pinCountByAnchor[anchorStep.id] = n + 1;
      const baseH = estimateFlowHeight(anchorStep, proj);
      map[`fpin:${pin.id}`] = {
        x: ap.x + 30,
        y: ap.y + baseH + 34 + n * 215,
      };
    } else if (pin.pos) {
      map[`fpin:${pin.id}`] = { x: pin.pos.x, y: pin.pos.y };
    } else {
      map[`fpin:${pin.id}`] = { x: 0, y: 360 };
    }
  });

  return map;
}

function estimateFlowHeight(step, proj) {
  if (!step) return 180;
  let h = 128;
  if (step.outputs?.length) {
    const hasFull = step.outputs.some((o) => o.kind === "overlay_image") || step.outputs.length % 2 === 1;
    const gridRows = Math.ceil((step.outputs.length - (hasFull ? 1 : 0)) / 2);
    h += (hasFull ? 148 : 0) + gridRows * 102;
  } else {
    if (step.kind === "input" && proj.goal) h += 68;
    if (step.binds === "images") h += Math.ceil(Math.min(4, proj.scenes.length) / 2) * 102;
  }
  if (step.binds === "scripts") h += Math.min(4, proj.scenes.length) * 58;
  if (step.binds === "voiceover" || step.binds === "sfx") {
    const cnt = proj.scenes.filter((s) => s.assets[step.binds]?.exists).length;
    h += Math.max(1, cnt) * 44;
  }
  if (step.kind === "skill") h += 46;
  if (step.binds === "video") h += 160;
  return h;
}

function findFlowStepForPin(proj, pin) {
  const steps = proj.flow || [];
  if (pin.slot === "image") return steps.find((s) => s.binds === "images" || s.kind === "image");
  if (pin.slot === "voiceover") return steps.find((s) => s.binds === "voiceover");
  if (pin.slot === "sfx") return steps.find((s) => s.binds === "sfx");
  if (pin.slot === "video") return steps.find((s) => s.binds === "video" || s.kind === "output");
  return null;
}

function renderFlowCanvas(layer, proj) {
  const defaults = computeFlowPositions(proj);

  (proj.flow || []).forEach((step) => {
    const key = `flow:${step.id}`;
    const pos = state.nodes[key] || defaults[key] || { x: 0, y: 0 };
    layer.appendChild(makeFlowNode(step, proj, key, pos));
  });

  if (proj.plan?.length) {
    const pk = "plan:main";
    const pos = state.nodes[pk] || defaults[pk] || { x: 0, y: 200 };
    layer.appendChild(makePlanNode(proj, pk, pos));
  }

  (proj.pins || []).forEach((pin) => {
    const fk = `fpin:${pin.id}`;
    const pos = state.nodes[fk] || defaults[fk] || { x: 0, y: 360 };
    layer.appendChild(makeStickyNode(pin, fk, pos));
  });
}

function makePlanNode(proj, key, pos) {
  const items = proj.plan || [];
  const doneCount = items.filter((x) => x.done).length;
  const el = document.createElement("div");
  el.className = "c-node plan-card";
  el.innerHTML = `
    <div class="plan-head">
      <span>Next Steps</span>
      <span class="plan-progress">${doneCount} / ${items.length} done</span>
    </div>
    <div class="plan-list">
      ${items
        .map(
          (item, idx) => `
        <div class="plan-item ${item.done ? "done" : ""}" data-pidx="${idx}">
          <span class="plan-check">${item.done ? "✓" : ""}</span>
          <span>${esc(item.text)}</span>
        </div>
      `
        )
        .join("")}
    </div>
  `;
  setNodePosition(el, key, pos.x, pos.y);
  makeDraggable(el, key);

  $$(".plan-item", el).forEach((row) => {
    row.addEventListener("mousedown", (e) => e.stopPropagation());
    row.addEventListener("click", async () => {
      const idx = Number(row.dataset.pidx);
      const updated = await api(`/api/projects/${encodeURIComponent(state.projectId)}/plan/toggle`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ index: idx }),
      });
      state.project = updated;
      renderCanvas();
    });
  });
  return el;
}

function makeFlowNode(step, proj, key, pos) {
  const st = step.status || "todo";
  const stMeta = STATUS_META[st] || STATUS_META.todo;
  const isRunning = Boolean(step.run_state?.running) || st === "working";
  const el = document.createElement("div");
  el.className = `c-node flow-card kind-${esc(step.kind || "text")} status-${esc(st)}`;
  el.innerHTML = `
    <div class="flow-top-row">
      <span class="model-pill" title="Tool or model handling this step">${esc(step.model || step.kind || "Step")}</span>
      <div style="display:flex;align-items:center;gap:5px;flex-shrink:0">
        ${step.stale ? `<span class="stale-pill" title="An input file changed since last run">Stale</span>` : ""}
        <button class="status-pill-btn ${esc(st)}" data-act="status" title="Click to change status">
          <span class="s-dot"></span>
          <span>${esc(stMeta.label)}</span>
        </button>
      </div>
    </div>
    <div class="flow-title">${esc(step.title || step.id)}</div>
    ${step.how ? `<div class="flow-how">${esc(step.how)}</div>` : ""}
    ${renderFlowEmbedHTML(step, proj)}
    ${
      step.run
        ? `<div class="flow-run-row">
            <button class="btn-run" data-act="run" ${isRunning ? "disabled" : ""}>
              ${isRunning ? "Running…" : "▶ Run"}
            </button>
            ${
              step.has_log
                ? `<button class="btn-log-link" data-act="log">Log${
                    step.run_state?.duration_sec != null ? ` (${step.run_state.duration_sec}s)` : ""
                  }</button>`
                : `<span class="audio-dur">local script</span>`
            }
          </div>`
        : ""
    }
  `;
  setNodePosition(el, key, pos.x, pos.y);
  makeDraggable(el, key);

  // Run script button
  $("[data-act='run']", el)?.addEventListener("click", async (e) => {
    e.stopPropagation();
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "Running…";
    try {
      await api(`/api/projects/${encodeURIComponent(state.projectId)}/flow/run`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ step_id: step.id }),
      });
    } catch (err) {
      if (err.data?.code === "untrusted_project") {
        const cmd = err.data.command || "(unknown command)";
        const ok = window.confirm(
          `Trust project "${state.projectId}" to run flow commands?\n\nFirst command:\n${cmd}\n\nTrust is invalidated if any run: command changes.`
        );
        if (ok) {
          try {
            await api(`/api/projects/${encodeURIComponent(state.projectId)}/trust`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: "{}",
            });
            await api(`/api/projects/${encodeURIComponent(state.projectId)}/flow/run`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ step_id: step.id }),
            });
            return;
          } catch (retryErr) {
            btn.disabled = false;
            btn.textContent = "▶ Run";
            toast(retryErr.message, "warn");
            return;
          }
        }
      }
      btn.disabled = false;
      btn.textContent = "▶ Run";
      toast(err.message, "warn");
    }
  });

  // View run log in the slide-over drawer
  $("[data-act='log']", el)?.addEventListener("click", async (e) => {
    e.stopPropagation();
    const data = await api(
      `/api/projects/${encodeURIComponent(state.projectId)}/flow/log?step_id=${encodeURIComponent(step.id)}`
    );
    $("#sourceDrawer").classList.remove("hidden");
    const sel = $("#drawerFileSelect");
    sel.innerHTML = `<option value="__log__">.runs/${esc(step.id)}.log</option>`;
    $("#drawerContent").textContent = data.log || "(empty log)";
  });

  // Cycle status on click
  $("[data-act='status']", el).addEventListener("click", async (e) => {
    e.stopPropagation();
    const updated = await api(`/api/projects/${encodeURIComponent(state.projectId)}/flow/update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ step_id: step.id, patch: { status: stMeta.next } }),
    });
    state.project = updated;
    renderCanvas();
  });

  // Wire declared real intermediate outputs (clean_bg, RGBA sprites, overlay frames)
  $$("[data-fout-idx]", el).forEach((thumb) => {
    thumb.addEventListener("mousedown", (e) => e.stopPropagation());
    thumb.addEventListener("click", (e) => {
      e.stopPropagation();
      const outItem = (step.outputs || [])[Number(thumb.dataset.foutIdx)];
      if (!outItem?.exists) return;
      if (outItem.kind === "overlay_image") {
        const sc = proj.scenes.find((s) => s.id === outItem.scene_id) || proj.scenes[0];
        if (sc) openVisualLightbox(sc, "image");
      } else {
        openArtifactPreview(outItem);
      }
    });
  });

  // Wire embedded image thumbs -> open box-pin lightbox
  $$("[data-fimg-sid]", el).forEach((thumb) => {
    thumb.addEventListener("mousedown", (e) => e.stopPropagation());
    thumb.addEventListener("click", (e) => {
      e.stopPropagation();
      const sc = proj.scenes.find((s) => s.id === thumb.dataset.fimgSid);
      if (sc) openVisualLightbox(sc, "image");
    });
  });

  // Wire embedded audio play & pin buttons
  $$("[data-fplay]", el).forEach((btn) => {
    btn.addEventListener("mousedown", (e) => e.stopPropagation());
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const [sid, slot] = btn.dataset.fplay.split("|");
      const sc = proj.scenes.find((s) => s.id === sid);
      const asset = sc?.assets?.[slot];
      if (!asset?.exists) return;
      const akey = `f:${sid}:${slot}`;
      if (state.activeAudio?.key === akey) {
        stopAudio();
        return;
      }
      stopAudio();
      const audio = new Audio(asset.url);
      state.activeAudio = { key: akey, el: audio };
      btn.textContent = "❚❚";
      audio.onended = () => stopAudio();
      audio.play().catch(() => {});
    });
  });

  $$("[data-fpin-audio]", el).forEach((btn) => {
    btn.addEventListener("mousedown", (e) => e.stopPropagation());
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const [sid, slot] = btn.dataset.fpinAudio.split("|");
      const sc = proj.scenes.find((s) => s.id === sid);
      if (sc) openAudioLightbox(sc, slot, slot === "sfx" ? "SFX / Ambience" : "Voiceover");
    });
  });

  // Wire embedded video pin button
  $("[data-fpin-vid]", el)?.addEventListener("click", (e) => {
    e.stopPropagation();
    const sc = proj.scenes.find((s) => s.id === e.target.dataset.fpinVid);
    if (sc) openVisualLightbox(sc, "video");
  });

  return el;
}

function renderFlowEmbedHTML(step, proj) {
  if (step.outputs?.length) {
    const valid = step.outputs;
    return `<div class="flow-thumbs">
      ${valid
        .map((o, idx) => {
          if (!o.exists) {
            return `<div class="flow-empty-slot" style="grid-column:1/-1">Missing: ${esc(o.label || o.path)}</div>`;
          }
          const isSprite = o.kind === "sprite";
          const isFull = o.kind === "overlay_image" || (idx === 0 && valid.length % 2 === 1);
          return `<div class="flow-thumb-item ${isSprite ? "checker-bg is-sprite" : ""} ${isFull ? "is-full" : ""}"
                       data-fout-idx="${idx}" title="${esc(o.path)}">
            <img src="${esc(o.url)}" alt="${esc(o.label || "")}" draggable="false" />
            <span class="flow-thumb-lbl">${esc(o.label || o.path.split("/").pop())}</span>
          </div>`;
        })
        .join("")}
    </div>`;
  }
  if (step.kind === "input" && proj.goal) {
    return `<div class="flow-goal-box">${esc(proj.goal)}</div>`;
  }
  if (step.binds === "scripts") {
    return `<div class="flow-script-list">
      ${proj.scenes
        .slice(0, 4)
        .map(
          (s, i) => `
        <div class="flow-script-row">
          <strong>${String(i + 1).padStart(2, "0")}</strong>${esc((s.script || "").slice(0, 88))}${(s.script || "").length > 88 ? "…" : ""}
        </div>
      `
        )
        .join("")}
    </div>`;
  }
  if (step.binds === "images") {
    const withImg = proj.scenes.filter((s) => s.assets.image?.exists);
    if (!withImg.length) return `<div class="flow-empty-slot">No frames yet</div>`;
    return `<div class="flow-thumbs">
      ${withImg
        .slice(0, 4)
        .map((s, i) => {
          const pc = (proj.pins || []).filter(
            (p) => p.scene_id === s.id && p.slot === "image" && (p.status || "pending") === "pending"
          ).length;
          return `<div class="flow-thumb-item" data-fimg-sid="${esc(s.id)}" title="Click to inspect & pin area">
            <img src="${esc(s.assets.image.url)}" alt="" draggable="false" />
            <span class="flow-thumb-lbl">${String(i + 1).padStart(2, "0")}</span>
            ${pc ? `<span class="flow-thumb-pin">${pc}</span>` : ""}
          </div>`;
        })
        .join("")}
    </div>`;
  }
  if (step.binds === "voiceover" || step.binds === "sfx") {
    const slot = step.binds;
    const withAudio = proj.scenes.filter((s) => s.assets[slot]?.exists);
    if (!withAudio.length) {
      return `<div class="flow-empty-slot">Waiting for ${slot === "sfx" ? "sound bed" : "voiceover"}</div>`;
    }
    return `<div class="flow-audio-list">
      ${withAudio
        .map(
          (s) => `
        <div class="flow-audio-row">
          <button class="mini-play" data-fplay="${esc(s.id)}|${slot}" title="Play">▶</button>
          <span class="flow-audio-name">${esc(s.title)}</span>
          <span class="audio-dur">${s.assets[slot].meta?.duration_sec ? fmtTime(s.assets[slot].meta.duration_sec) : ""}</span>
          <button class="flow-mini-btn" data-fpin-audio="${esc(s.id)}|${slot}">Pin</button>
        </div>
      `
        )
        .join("")}
    </div>`;
  }
  if (step.kind === "skill") {
    const firstMotion = proj.scenes.find((s) => s.motion?.params)?.motion;
    const kvs = firstMotion?.params
      ? Object.entries(firstMotion.params)
          .map(([k, v]) => `<span class="skill-kv">${esc(k)}: ${esc(v)}</span>`)
          .join("")
      : `<span class="skill-kv">editable skill</span>`;
    return `<div class="skill-params">${kvs}</div>`;
  }
  if (step.binds === "video") {
    const vidScene = proj.scenes.find((s) => s.assets.video?.exists);
    if (!vidScene) return `<div class="flow-empty-slot">Waiting on open fixes before final render</div>`;
    return `
      <video class="flow-video-preview" src="${esc(vidScene.assets.video.url)}" muted loop autoplay playsinline></video>
      <button class="btn-soft" style="align-self:flex-start;font-size:11.5px;padding:4px 10px" data-fpin-vid="${esc(vidScene.id)}">Inspect & pin frame</button>
    `;
  }
  return "";
}

function renderScenesCanvas(layer, proj) {
  const defaults = computeDefaultPositions(proj);

  proj.scenes.forEach((sc, idx) => {
    const hk = `hdr:${sc.id}`;
    layer.appendChild(makeSceneHeaderNode(sc, idx, hk, getPos(hk, defaults)));

    const vk = `vis:${sc.id}`;
    layer.appendChild(makeVisualNode(sc, vk, getPos(vk, defaults)));

    const tk = `txt:${sc.id}`;
    layer.appendChild(makeScriptNode(sc, tk, getPos(tk, defaults)));

    if (sc.assets.voiceover?.exists) {
      const ak = `vo:${sc.id}`;
      layer.appendChild(makeAudioNode(sc, "voiceover", "Voiceover", ak, getPos(ak, defaults)));
    }
    if (sc.assets.sfx?.exists) {
      const sk = `sfx:${sc.id}`;
      layer.appendChild(makeAudioNode(sc, "sfx", "SFX / Ambience", sk, getPos(sk, defaults)));
    }
  });

  (proj.pins || []).forEach((pin) => {
    const pk = `pin:${pin.id}`;
    const pos = pin.pos && typeof pin.pos.x === "number" ? pin.pos : getPos(pk, defaults);
    layer.appendChild(makeStickyNode(pin, pk, pos));
  });
}

function setNodePosition(el, key, x, y) {
  el.dataset.key = key;
  el.dataset.x = x;
  el.dataset.y = y;
  el.style.transform = `translate(${x}px, ${y}px)`;
}

function makeSceneHeaderNode(sc, idx, key, pos) {
  const el = document.createElement("div");
  el.className = "c-node scene-label-card";
  el.innerHTML = `
    <span class="scene-num">${String(idx + 1).padStart(2, "0")}</span>
    <span class="scene-title-text" title="Double-click to rename">${esc(sc.title)}</span>
  `;
  setNodePosition(el, key, pos.x, pos.y);
  makeDraggable(el, key);

  const titleEl = $(".scene-title-text", el);
  titleEl.addEventListener("dblclick", (e) => {
    e.stopPropagation();
    state.editingText = true;
    const input = document.createElement("input");
    input.className = "scene-title-input";
    input.value = sc.title;
    titleEl.replaceWith(input);
    input.focus();
    input.select();
    const save = async () => {
      state.editingText = false;
      const val = input.value.trim();
      if (val && val !== sc.title) {
        const proj = await api(`/api/projects/${encodeURIComponent(state.projectId)}/scene/text`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ scene_id: sc.id, patch: { title: val } }),
        });
        state.project = proj;
      }
      renderCanvas();
    };
    input.addEventListener("blur", save);
    input.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") input.blur();
      if (ev.key === "Escape") {
        state.editingText = false;
        renderCanvas();
      }
    });
  });

  return el;
}

function makeVisualNode(sc, key, pos) {
  const preferred = state.viewerSlotByScene[sc.id];
  const slot =
    preferred && sc.assets[preferred]?.exists
      ? preferred
      : sc.assets.image?.exists
      ? "image"
      : sc.assets.video?.exists
      ? "video"
      : "image";
  state.viewerSlotByScene[sc.id] = slot;
  const asset = sc.assets[slot];
  const hasBoth = sc.assets.image?.exists && sc.assets.video?.exists;
  const pinCount = (state.project.pins || []).filter(
    (p) => p.scene_id === sc.id && (p.type === "image_box" || p.type === "video_box") && (p.status || "pending") === "pending"
  ).length;

  const el = document.createElement("div");
  el.className = "c-node media-card";
  setNodePosition(el, key, pos.x, pos.y);

  if (asset?.exists) {
    el.innerHTML = `
      ${
        slot === "video"
          ? `<video src="${esc(asset.url)}" muted loop autoplay playsinline></video>`
          : `<img src="${esc(asset.url)}" alt="${esc(sc.title)}" draggable="false" />`
      }
      ${pinCount > 0 ? `<span class="media-pin-count">${pinCount} pin${pinCount > 1 ? "s" : ""}</span>` : ""}
      <div class="media-overlay-actions">
        <button class="glass-chip" data-act="pin">Pin area</button>
        ${hasBoth ? `<button class="glass-chip" data-act="swap">${slot === "video" ? "Image" : "Video"}</button>` : ""}
        <button class="glass-chip" data-act="replace">Replace</button>
      </div>
    `;
    $("[data-act='pin']", el).addEventListener("click", (e) => {
      e.stopPropagation();
      openVisualLightbox(sc, slot);
    });
    $("[data-act='swap']", el)?.addEventListener("click", (e) => {
      e.stopPropagation();
      state.viewerSlotByScene[sc.id] = slot === "video" ? "image" : "video";
      renderCanvas();
    });
    $("[data-act='replace']", el).addEventListener("click", (e) => {
      e.stopPropagation();
      pickAndUpload(sc.id, slot, slot === "video" ? "video/*" : "image/*");
    });
    el.addEventListener("dblclick", (e) => {
      e.stopPropagation();
      openVisualLightbox(sc, slot);
    });
  } else {
    el.innerHTML = `
      <div class="media-empty">
        <strong style="color:var(--text-soft)">Drop image or video</strong>
        <span>or click to upload</span>
      </div>
    `;
    $(".media-empty", el).addEventListener("click", (e) => {
      e.stopPropagation();
      pickAndUpload(sc.id, "image", "image/*,video/*");
    });
  }

  wireFileDropOnCard(el, sc.id, slot);
  makeDraggable(el, key);
  return el;
}

function makeScriptNode(sc, key, pos) {
  const el = document.createElement("div");
  el.className = "c-node text-card";
  el.innerHTML = `
    <div class="text-card-content">${esc(sc.script || "Double-click to write script…")}</div>
    <div class="text-card-hint">
      <span>${sc.duration_sec ? `${sc.duration_sec.toFixed(1)}s` : "Script"}</span>
      <span>Double-click to edit</span>
    </div>
  `;
  setNodePosition(el, key, pos.x, pos.y);
  makeDraggable(el, key);

  el.addEventListener("dblclick", (e) => {
    e.stopPropagation();
    state.editingText = true;
    const contentEl = $(".text-card-content", el);
    const ta = document.createElement("textarea");
    ta.className = "text-card-editor";
    ta.value = sc.script || "";
    contentEl.replaceWith(ta);
    ta.focus();
    const save = async () => {
      state.editingText = false;
      const val = ta.value;
      if (val !== (sc.script || "")) {
        const proj = await api(`/api/projects/${encodeURIComponent(state.projectId)}/scene/text`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ scene_id: sc.id, patch: { script: val } }),
        });
        state.project = proj;
        toast("Saved script", "success");
      }
      renderCanvas();
    };
    ta.addEventListener("blur", save);
    ta.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        state.editingText = false;
        renderCanvas();
      }
      if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) {
        ta.blur();
      }
    });
  });

  return el;
}

function makeAudioNode(sc, slot, label, key, pos) {
  const asset = sc.assets[slot];
  const dur = asset.meta?.duration_sec || 0;
  const el = document.createElement("div");
  el.className = "c-node audio-card";
  el.innerHTML = `
    <div class="audio-top-row">
      <button class="play-circle ${slot === "sfx" ? "sfx" : ""}" data-act="play" title="Play">▶</button>
      <div class="audio-meta">
        <span class="audio-title">${esc(label)}</span>
        <span class="audio-dur">${dur ? fmtTime(dur) : "audio"}</span>
      </div>
      <button class="audio-pin-btn" data-act="pin">Pin clip</button>
    </div>
    <canvas class="mini-wave"></canvas>
  `;
  setNodePosition(el, key, pos.x, pos.y);
  makeDraggable(el, key);
  wireFileDropOnCard(el, sc.id, slot);

  const playBtn = $("[data-act='play']", el);
  playBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (state.activeAudio && state.activeAudio.key === key) {
      stopAudio();
      return;
    }
    stopAudio();
    const audio = new Audio(asset.url);
    state.activeAudio = { key, el: audio };
    playBtn.textContent = "❚❚";
    audio.onended = () => stopAudio();
    audio.play().catch(() => {});
  });

  $("[data-act='pin']", el).addEventListener("click", (e) => {
    e.stopPropagation();
    openAudioLightbox(sc, slot, label);
  });

  const canvas = $(".mini-wave", el);
  fetchWaveform(asset).then((wf) => {
    drawMiniWave(canvas, wf.peaks, slot === "sfx" ? "rgba(139,124,246,0.75)" : "rgba(94,140,255,0.8)");
  });

  return el;
}

function makeStickyNode(pin, key, pos) {
  const isResolved = pin.status === "resolved";
  const isBox = pin.type === "image_box" || pin.type === "video_box";
  const isRange = pin.type === "audio_range" || pin.type === "video_range";
  const label = isBox
    ? "Area note"
    : isRange
    ? `${fmtTime(pin.start_sec)} – ${fmtTime(pin.end_sec)}`
    : "Note";

  const scope = pin.scope === "template" ? "template" : "instance";
  const el = document.createElement("div");
  el.className = `c-node sticky-card ${isResolved ? "resolved" : ""}`;
  el.innerHTML = `
    <div class="sticky-head">
      <span>${esc(label)}</span>
      <div class="sticky-actions">
        <button class="scope-pill ${scope === "template" ? "is-template" : ""}" data-act="scope" title="Toggle fix scope: this clip vs. shared template">${scope === "template" ? "template" : "clip"}</button>
        <button class="sticky-icon-btn" data-act="resolve" title="${isResolved ? "Reopen" : "Mark done"}">${isResolved ? "↺" : "✓"}</button>
        <button class="sticky-icon-btn" data-act="del" title="Delete">✕</button>
      </div>
    </div>
    ${isBox && pin.crop_url ? `<img class="sticky-thumb" src="${esc(pin.crop_url)}" alt="Cropped region" draggable="false" />` : ""}
    ${isRange && pin.clip_url ? `<audio class="sticky-audio" controls preload="none" src="${esc(pin.clip_url)}"></audio>` : ""}
    <textarea class="sticky-text" placeholder="Write a note for your agent…">${esc(pin.note || "")}</textarea>
  `;
  setNodePosition(el, key, pos.x, pos.y);
  makeDraggable(el, key, (nx, ny) => {
    // Also persist pin position in feedback.json so sticky notes remember where you put them
    api(`/api/projects/${encodeURIComponent(state.projectId)}/pins/${encodeURIComponent(pin.id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pos: { x: nx, y: ny } }),
    }).catch(() => {});
  });

  const ta = $(".sticky-text", el);
  ta.addEventListener("mousedown", (e) => e.stopPropagation());
  ta.addEventListener("focus", () => (state.editingText = true));
  ta.addEventListener("blur", async () => {
    state.editingText = false;
    if (ta.value.trim() !== (pin.note || "")) {
      const res = await api(
        `/api/projects/${encodeURIComponent(state.projectId)}/pins/${encodeURIComponent(pin.id)}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ note: ta.value }),
        }
      );
      state.project = res.project;
      toast("Note updated");
    }
  });

  $("[data-act='scope']", el).addEventListener("click", async (e) => {
    e.stopPropagation();
    const nextScope = scope === "template" ? "instance" : "template";
    const res = await api(
      `/api/projects/${encodeURIComponent(state.projectId)}/pins/${encodeURIComponent(pin.id)}`,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope: nextScope }),
      }
    );
    state.project = res.project;
    toast(nextScope === "template" ? "Marked as template fix" : "Marked as clip fix");
    renderCanvas();
  });

  $("[data-act='resolve']", el).addEventListener("click", async (e) => {
    e.stopPropagation();
    const res = await api(
      `/api/projects/${encodeURIComponent(state.projectId)}/pins/${encodeURIComponent(pin.id)}`,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: isResolved ? "pending" : "resolved" }),
      }
    );
    state.project = res.project;
    updateAgentBadge();
    renderCanvas();
  });

  $("[data-act='del']", el).addEventListener("click", async (e) => {
    e.stopPropagation();
    const res = await api(
      `/api/projects/${encodeURIComponent(state.projectId)}/pins/${encodeURIComponent(pin.id)}`,
      { method: "DELETE" }
    );
    state.project = res.project;
    updateAgentBadge();
    renderCanvas();
  });

  return el;
}

// ---------------------------------------------------------------------------
// Soft Curved Connectors (Scene flow + Sticky note tethers)
// ---------------------------------------------------------------------------

function drawConnectors() {
  const svg = $("#connectors");
  if (!svg || !state.project) return;
  const ox = 2000;
  const oy = 2000;
  const byKey = {};
  $$(".c-node").forEach((el) => {
    byKey[el.dataset.key] = {
      x: parseFloat(el.dataset.x) || 0,
      y: parseFloat(el.dataset.y) || 0,
      w: el.offsetWidth || 320,
      h: el.offsetHeight || 120,
    };
  });

  const paths = [
    `<defs>
      <marker id="flowArrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
        <path d="M 0 1 L 7 4 L 0 7 z" fill="rgba(255,255,255,0.28)" />
      </marker>
    </defs>`
  ];

  if (state.mode === "flow" && state.project.flow?.length) {
    // Directed pipeline arrows between Flow steps
    state.project.flow.forEach((step) => {
      const target = byKey[`flow:${step.id}`];
      if (!target) return;
      (step.inputs || []).forEach((inpId) => {
        const src = byKey[`flow:${inpId}`];
        if (!src) return;
        const x1 = src.x + src.w + ox;
        const y1 = src.y + Math.min(82, src.h * 0.42) + oy;
        const x2 = target.x + ox - 3;
        const y2 = target.y + Math.min(82, target.h * 0.42) + oy;
        const dx = Math.max(44, Math.abs(x2 - x1) * 0.48);
        paths.push(
          `<path d="M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}" fill="none" stroke="rgba(255,255,255,0.22)" stroke-width="2" stroke-linecap="round" marker-end="url(#flowArrow)"/>`
        );
      });
    });

    // Soft amber tethers linking sticky notes to their flow step
    (state.project.pins || []).forEach((p) => {
      const pinRect = byKey[`fpin:${p.id}`];
      const anchor = findFlowStepForPin(state.project, p);
      const par = anchor ? byKey[`flow:${anchor.id}`] : null;
      if (!pinRect || !par) return;
      const x1 = par.x + par.w / 2 + ox;
      const y1 = par.y + par.h + oy;
      const x2 = pinRect.x + pinRect.w / 2 + ox;
      const y2 = pinRect.y + oy;
      const col = p.status === "resolved" ? "rgba(56,201,150,0.28)" : "rgba(245,185,66,0.36)";
      paths.push(
        `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${col}" stroke-width="1.5" stroke-dasharray="5 5"/>`
      );
    });
  } else {
    // Scenes board mode: flow curves connecting consecutive visual cards
    const scenes = state.project.scenes || [];
    for (let i = 0; i < scenes.length - 1; i++) {
      const a = byKey[`vis:${scenes[i].id}`];
      const b = byKey[`vis:${scenes[i + 1].id}`];
      if (!a || !b) continue;
      const x1 = a.x + a.w + ox;
      const y1 = a.y + a.h * 0.45 + oy;
      const x2 = b.x + ox;
      const y2 = b.y + b.h * 0.45 + oy;
      const dx = Math.max(40, Math.abs(x2 - x1) * 0.45);
      paths.push(
        `<path d="M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}" fill="none" stroke="rgba(255,255,255,0.16)" stroke-width="2" stroke-linecap="round" marker-end="url(#flowArrow)"/>`
      );
    }

    (state.project.pins || []).forEach((p) => {
      if (!p.scene_id) return;
      const pinRect = byKey[`pin:${p.id}`];
      const parentKey =
        p.slot === "voiceover" && byKey[`vo:${p.scene_id}`]
          ? `vo:${p.scene_id}`
          : p.slot === "sfx" && byKey[`sfx:${p.scene_id}`]
          ? `sfx:${p.scene_id}`
          : `vis:${p.scene_id}`;
      const par = byKey[parentKey];
      if (!pinRect || !par) return;
      const x1 = par.x + par.w / 2 + ox;
      const y1 = par.y + par.h / 2 + oy;
      const x2 = pinRect.x + pinRect.w / 2 + ox;
      const y2 = pinRect.y + pinRect.h / 2 + oy;
      const col = p.status === "resolved" ? "rgba(56,201,150,0.28)" : "rgba(245,185,66,0.34)";
      paths.push(
        `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${col}" stroke-width="1.5" stroke-dasharray="5 5"/>`
      );
    });
  }

  svg.innerHTML = paths.join("");
}

// ---------------------------------------------------------------------------
// Card Dragging & File Drops
// ---------------------------------------------------------------------------

function makeDraggable(el, key, onDropped) {
  el.addEventListener("mousedown", (e) => {
    if (e.button !== 0 || state.tool !== "select" || state.spaceDown) return;
    if (e.target.closest("button, input, textarea, select, audio, .media-empty")) return;
    e.stopPropagation();

    const startMouseX = e.clientX;
    const startMouseY = e.clientY;
    const startX = parseFloat(el.dataset.x) || 0;
    const startY = parseFloat(el.dataset.y) || 0;
    let moved = false;

    state.isDraggingNode = true;
    el.classList.add("dragging");

    const onMove = (ev) => {
      const dx = (ev.clientX - startMouseX) / state.cam.zoom;
      const dy = (ev.clientY - startMouseY) / state.cam.zoom;
      if (Math.abs(dx) > 2 || Math.abs(dy) > 2) moved = true;
      const nx = Math.round(startX + dx);
      const ny = Math.round(startY + dy);
      setNodePosition(el, key, nx, ny);
      state.nodes[key] = { x: nx, y: ny };
      drawConnectors();
    };
    const onUp = () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      state.isDraggingNode = false;
      el.classList.remove("dragging");
      if (moved) {
        const nx = parseFloat(el.dataset.x) || 0;
        const ny = parseFloat(el.dataset.y) || 0;
        state.nodes[key] = { x: nx, y: ny };
        if (onDropped) onDropped(nx, ny);
        scheduleSaveLayout();
      }
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  });
}

async function uploadAsset(sceneId, slot, file) {
  const realSlot = file.type.startsWith("video/")
    ? "video"
    : file.type.startsWith("image/")
    ? "image"
    : slot;
  const qs = new URLSearchParams({ scene_id: sceneId, slot: realSlot, filename: file.name });
  const proj = await api(`/api/projects/${encodeURIComponent(state.projectId)}/upload?${qs}`, {
    method: "POST",
    body: file,
  });
  state.project = proj;
  if (realSlot === "video" || realSlot === "image") state.viewerSlotByScene[sceneId] = realSlot;
  renderCanvas();
  toast(`Updated ${realSlot}`, "success");
}

function pickAndUpload(sceneId, slot, accept) {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = accept || "*/*";
  input.onchange = () => {
    if (input.files?.[0]) uploadAsset(sceneId, slot, input.files[0]).catch((e) => toast(e.message, "warn"));
  };
  input.click();
}

function wireFileDropOnCard(el, sceneId, slot) {
  el.addEventListener("dragover", (e) => {
    if (e.dataTransfer?.types?.includes("Files")) {
      e.preventDefault();
      e.stopPropagation();
      el.classList.add("drop-highlight");
    }
  });
  el.addEventListener("dragleave", () => el.classList.remove("drop-highlight"));
  el.addEventListener("drop", (e) => {
    if (e.dataTransfer?.files?.length) {
      e.preventDefault();
      e.stopPropagation();
      el.classList.remove("drop-highlight");
      uploadAsset(sceneId, slot, e.dataTransfer.files[0]).catch((err) => toast(err.message, "warn"));
    }
  });
}

// ---------------------------------------------------------------------------
// Focused Lightboxes (Simple Box Pin & Simple Audio Range Pin)
// ---------------------------------------------------------------------------

function openArtifactPreview(outItem) {
  const lb = $("#lightbox");
  const card = $("#lightboxCard");
  const isSprite = outItem.kind === "sprite";
  card.innerHTML = `
    <div class="lb-head">
      <div>
        <div class="lb-title">${esc(outItem.label || outItem.path)}</div>
        <div class="lb-sub">${esc(outItem.path)}${isSprite ? " · transparent RGBA sprite" : ""}</div>
      </div>
      <button class="btn-icon" id="lbClose">✕</button>
    </div>
    <div class="lb-media-wrap ${isSprite ? "checker-bg" : ""}">
      <img src="${esc(outItem.url)}" style="max-height:70vh;object-fit:contain" draggable="false" />
    </div>
  `;
  lb.classList.remove("hidden");
  $("#lbClose").onclick = () => lb.classList.add("hidden");
  lb.onclick = (e) => { if (e.target === lb) lb.classList.add("hidden"); };
}

function openVisualLightbox(sc, slot) {
  const asset = sc.assets[slot];
  if (!asset?.exists) return;
  const lb = $("#lightbox");
  const card = $("#lightboxCard");
  const existing = (state.project.pins || []).filter(
    (p) => p.scene_id === sc.id && p.slot === slot && (p.type === "image_box" || p.type === "video_box")
  );
  const ovAsset = slot === "image" && sc.assets.overlays?.exists ? sc.assets.overlays : null;
  let draftBox = null;
  const guideState = { polygons: true, points: true, boxes: true };

  card.innerHTML = `
    <div class="lb-head">
      <div>
        <div class="lb-title">${esc(sc.title)}</div>
        <div class="lb-sub">Drag across the ${slot === "video" ? "paused frame" : "image"} to highlight what should change</div>
      </div>
      <button class="btn-icon" id="lbClose">✕</button>
    </div>
    ${
      ovAsset
        ? `<div class="lb-guide-bar" id="lbGuideBar">
            <span class="lb-sub" style="margin-right:4px">X-ray guides:</span>
            <button class="guide-toggle active" data-guide="polygons">Polygons</button>
            <button class="guide-toggle active" data-guide="points">Pivots</button>
            <button class="guide-toggle active" data-guide="boxes">Camera boxes</button>
          </div>`
        : ""
    }
    <div class="lb-media-wrap">
      ${
        slot === "video"
          ? `<video id="lbVid" src="${esc(asset.url)}" controls></video>`
          : `<img src="${esc(asset.url)}" draggable="false" />`
      }
      <svg class="lb-svg-guides hidden" id="lbSvgGuides"></svg>
      <div class="lb-overlay" id="lbOverlay">
        ${existing
          .map(
            (p) =>
              `<div class="lb-existing" style="left:${p.box.x * 100}%;top:${p.box.y * 100}%;width:${p.box.w * 100}%;height:${p.box.h * 100}%"></div>`
          )
          .join("")}
      </div>
    </div>
    <div class="lb-note-row">
      <input id="lbNoteInput" type="text" placeholder="What should the agent change in this area?" disabled />
      <button id="lbSaveBtn" class="btn-pill btn-pill-primary" disabled>Save note</button>
    </div>
  `;
  lb.classList.remove("hidden");

  if (ovAsset) {
    fetch(ovAsset.url)
      .then((r) => r.json())
      .then((ov) => {
        const svg = $("#lbSvgGuides");
        if (!svg || !ov?.image_size) return;
        const [iw, ih] = ov.image_size;
        svg.setAttribute("viewBox", `0 0 ${iw} ${ih}`);
        svg.classList.remove("hidden");

        const renderGuides = () => {
          const parts = [];
          if (guideState.boxes && ov.boxes) {
            for (const b of ov.boxes) {
              parts.push(
                `<rect x="${b.x}" y="${b.y}" width="${b.w}" height="${b.h}" fill="none" stroke="${esc(b.color)}" stroke-width="2" ${b.dashed ? 'stroke-dasharray="7 5"' : ""} opacity="0.85" />`,
                `<text x="${b.x + 6}" y="${Math.max(14, b.y + 14)}" fill="${esc(b.color)}" font-size="12" font-family="monospace" font-weight="700">${esc(b.label)}</text>`
              );
            }
          }
          if (guideState.polygons && ov.polygons) {
            for (const pg of ov.polygons) {
              const pts = (pg.points || []).map((pt) => `${pt[0]},${pt[1]}`).join(" ");
              parts.push(
                `<polygon points="${pts}" fill="${esc(pg.color)}" fill-opacity="0.18" stroke="${esc(pg.color)}" stroke-width="2" />`
              );
            }
          }
          if (guideState.points && ov.points) {
            for (const pt of ov.points) {
              parts.push(
                `<circle cx="${pt.x}" cy="${pt.y}" r="6" fill="${esc(pt.color)}" stroke="#111" stroke-width="2" />`,
                `<text x="${pt.x + 10}" y="${pt.y + 4}" fill="${esc(pt.color)}" font-size="12" font-family="monospace" font-weight="700">${esc(pt.label)}</text>`
              );
            }
          }
          svg.innerHTML = parts.join("");
        };

        renderGuides();
        $$("[data-guide]", card).forEach((btn) =>
          btn.addEventListener("click", () => {
            const k = btn.dataset.guide;
            guideState[k] = !guideState[k];
            btn.classList.toggle("active", guideState[k]);
            renderGuides();
          })
        );
      })
      .catch(() => {});
  }

  const close = () => lb.classList.add("hidden");
  $("#lbClose").onclick = close;
  lb.onclick = (e) => { if (e.target === lb) close(); };

  const overlay = $("#lbOverlay");
  const noteInput = $("#lbNoteInput");
  const saveBtn = $("#lbSaveBtn");
  const vid = $("#lbVid");

  overlay.addEventListener("mousedown", (e) => {
    if (vid && !vid.paused) vid.pause();
    const rect = overlay.getBoundingClientRect();
    const sx = (e.clientX - rect.left) / rect.width;
    const sy = (e.clientY - rect.top) / rect.height;
    $(".lb-draft", overlay)?.remove();
    const draft = document.createElement("div");
    draft.className = "lb-draft";
    overlay.appendChild(draft);

    const onMove = (ev) => {
      const cx = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
      const cy = Math.max(0, Math.min(1, (ev.clientY - rect.top) / rect.height));
      draft.style.left = `${Math.min(sx, cx) * 100}%`;
      draft.style.top = `${Math.min(sy, cy) * 100}%`;
      draft.style.width = `${Math.abs(cx - sx) * 100}%`;
      draft.style.height = `${Math.abs(cy - sy) * 100}%`;
    };
    const onUp = (ev) => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      const cx = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
      const cy = Math.max(0, Math.min(1, (ev.clientY - rect.top) / rect.height));
      const w = Math.abs(cx - sx);
      const h = Math.abs(cy - sy);
      if (w < 0.02 || h < 0.02) {
        draft.remove();
        return;
      }
      draftBox = { x: Math.min(sx, cx), y: Math.min(sy, cy), w, h };
      noteInput.disabled = false;
      saveBtn.disabled = false;
      noteInput.focus();
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  });

  const submit = async () => {
    if (!draftBox) return;
    saveBtn.disabled = true;
    saveBtn.textContent = "Saving…";
    try {
      const res = await api(`/api/projects/${encodeURIComponent(state.projectId)}/pins/box`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          scene_id: sc.id,
          slot,
          box: draftBox,
          note: noteInput.value.trim(),
          time_sec: vid ? vid.currentTime : null,
        }),
      });
      state.project = res.project;
      updateAgentBadge();
      close();
      renderCanvas();
      toast("Pinned area as a sticky note", "success");
    } catch (err) {
      saveBtn.disabled = false;
      saveBtn.textContent = "Save note";
      toast(err.message, "warn");
    }
  };
  saveBtn.onclick = submit;
  noteInput.onkeydown = (e) => { if (e.key === "Enter") submit(); };
}

function openAudioLightbox(sc, slot, label) {
  const asset = sc.assets[slot];
  if (!asset?.exists) return;
  const lb = $("#lightbox");
  const card = $("#lightboxCard");
  let sel = null;

  card.innerHTML = `
    <div class="lb-head">
      <div>
        <div class="lb-title">${esc(sc.title)} — ${esc(label)}</div>
        <div class="lb-sub">Drag across the waveform to select a moment and attach a note</div>
      </div>
      <button class="btn-icon" id="lbClose">✕</button>
    </div>
    <audio controls src="${esc(asset.url)}" style="width:100%;filter:invert(0.86) hue-rotate(180deg)"></audio>
    <div class="lb-wave-wrap" id="lbWaveWrap">
      <canvas id="lbWaveCanvas"></canvas>
    </div>
    <div class="lb-note-row">
      <input id="lbNoteInput" type="text" placeholder="Note about this snippet (e.g. 'slower, warmer tone')" disabled />
      <button id="lbSaveBtn" class="btn-pill btn-pill-primary" disabled>Save clip note</button>
    </div>
  `;
  lb.classList.remove("hidden");

  const close = () => lb.classList.add("hidden");
  $("#lbClose").onclick = close;
  lb.onclick = (e) => { if (e.target === lb) close(); };

  const wrap = $("#lbWaveWrap");
  const canvas = $("#lbWaveCanvas");
  const noteInput = $("#lbNoteInput");
  const saveBtn = $("#lbSaveBtn");

  fetchWaveform(asset).then((wf) => {
    const dur = wf.duration_sec || asset.meta?.duration_sec || 1;
    drawMiniWave(canvas, wf.peaks, slot === "sfx" ? "rgba(139,124,246,0.85)" : "rgba(94,140,255,0.9)", 100);

    wrap.addEventListener("mousedown", (e) => {
      const rect = wrap.getBoundingClientRect();
      const sFrac = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      $(".lb-wave-sel", wrap)?.remove();
      const box = document.createElement("div");
      box.className = "lb-wave-sel";
      wrap.appendChild(box);
      const onMove = (ev) => {
        const cFrac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
        box.style.left = `${Math.min(sFrac, cFrac) * 100}%`;
        box.style.width = `${Math.abs(cFrac - sFrac) * 100}%`;
      };
      const onUp = (ev) => {
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
        const cFrac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
        const start = Math.min(sFrac, cFrac) * dur;
        const end = Math.max(sFrac, cFrac) * dur;
        if (end - start < 0.15) {
          box.remove();
          return;
        }
        sel = { start, end };
        noteInput.disabled = false;
        saveBtn.disabled = false;
        noteInput.placeholder = `Note for ${fmtTime(start)}–${fmtTime(end)}…`;
        noteInput.focus();
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });
  });

  const submit = async () => {
    if (!sel) return;
    saveBtn.disabled = true;
    saveBtn.textContent = "Saving…";
    try {
      const res = await api(`/api/projects/${encodeURIComponent(state.projectId)}/pins/range`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          scene_id: sc.id,
          slot,
          start_sec: sel.start,
          end_sec: sel.end,
          note: noteInput.value.trim(),
        }),
      });
      state.project = res.project;
      updateAgentBadge();
      close();
      renderCanvas();
      toast("Pinned audio clip as a sticky note", "success");
    } catch (err) {
      saveBtn.disabled = false;
      saveBtn.textContent = "Save clip note";
      toast(err.message, "warn");
    }
  };
  saveBtn.onclick = submit;
  noteInput.onkeydown = (e) => { if (e.key === "Enter") submit(); };
}

// ---------------------------------------------------------------------------
// Waveform Helpers
// ---------------------------------------------------------------------------

async function fetchWaveform(asset) {
  const key = `${state.projectId}:${asset.path}`;
  if (state.waveformCache[key]) return state.waveformCache[key];
  const qs = new URLSearchParams({ path: asset.path, bins: "120" });
  const data = await api(`/api/projects/${encodeURIComponent(state.projectId)}/waveform?${qs}`);
  state.waveformCache[key] = data;
  return data;
}

function drawMiniWave(canvas, peaks, color, targetH = 34) {
  if (!canvas || !peaks?.length) return;
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(120, Math.floor(rect.width || 280));
  const h = Math.max(30, Math.floor(rect.height || targetH));
  canvas.width = w * dpr;
  canvas.height = h * dpr;
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);
  ctx.fillStyle = color;
  const step = w / peaks.length;
  peaks.forEach((p, i) => {
    const bh = Math.max(2, p * (h * 0.82));
    ctx.beginPath();
    ctx.roundRect(i * step + 0.5, (h - bh) / 2, Math.max(1.2, step - 1.2), bh, 2);
    ctx.fill();
  });
}

// ---------------------------------------------------------------------------
// Canvas Pan / Zoom / Tool Interactions
// ---------------------------------------------------------------------------

function bindCanvasNavigation() {
  const vp = $("#viewport");

  vp.addEventListener("wheel", (e) => {
    if (e.target.closest(".source-drawer")) return;
    e.preventDefault();
    if (e.ctrlKey || e.metaKey || Math.abs(e.deltaY) > 0) {
      // Smooth zoom on wheel (like FigJam/PureRef)
      const factor = e.deltaY < 0 ? 1.09 : 0.92;
      zoomAt(factor, e.clientX, e.clientY);
    }
  }, { passive: false });

  vp.addEventListener("mousedown", async (e) => {
    if (e.target.closest(".c-node")) return;
    // Close menus on canvas click
    $("#boardMenu").classList.add("hidden");
    $("#moreMenu").classList.add("hidden");

    // Note tool: click empty canvas to drop a sticky note!
    if (state.tool === "note" && e.button === 0 && !state.spaceDown) {
      const wp = screenToWorld(e.clientX, e.clientY);
      const res = await api(`/api/projects/${encodeURIComponent(state.projectId)}/pins/note`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ note: "", x: wp.x - 110, y: wp.y - 30 }),
      });
      state.project = res.project;
      setTool("select");
      updateAgentBadge();
      renderCanvas();
      // Focus the newly created note immediately
      const ta = $(`[data-key="pin:${res.pin.id}"] textarea`);
      ta?.focus();
      return;
    }

    // Pan when dragging empty canvas, hand tool, middle mouse, or space
    if (e.button === 0 || e.button === 1) {
      const sx = e.clientX;
      const sy = e.clientY;
      const cx0 = state.cam.x;
      const cy0 = state.cam.y;
      vp.classList.add("mode-pan", "panning");
      const onMove = (ev) => {
        state.cam.x = cx0 + (ev.clientX - sx);
        state.cam.y = cy0 + (ev.clientY - sy);
        applyCamera();
      };
      const onUp = () => {
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
        vp.classList.remove("panning");
        if (state.tool !== "pan" && !state.spaceDown) vp.classList.remove("mode-pan");
        scheduleSaveLayout();
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    }
  });

  window.addEventListener("keydown", (e) => {
    if (state.editingText || e.target.closest("input, textarea, select")) return;
    if (e.code === "Space") {
      state.spaceDown = true;
      vp.classList.add("mode-pan");
    } else if (e.key === "v" || e.key === "V") setTool("select");
    else if (e.key === "h" || e.key === "H") setTool("pan");
    else if (e.key === "n" || e.key === "N") setTool("note");
    else if (e.key === "Escape") {
      $("#lightbox").classList.add("hidden");
      $("#newBoardModal").classList.add("hidden");
      $("#sourceDrawer").classList.add("hidden");
      setTool("select");
    }
  });
  window.addEventListener("keyup", (e) => {
    if (e.code === "Space") {
      state.spaceDown = false;
      if (state.tool !== "pan") vp.classList.remove("mode-pan");
    }
  });
}

function setTool(tool) {
  state.tool = tool;
  $$("[data-tool]").forEach((b) => b.classList.toggle("active", b.dataset.tool === tool));
  const vp = $("#viewport");
  vp.classList.toggle("mode-pan", tool === "pan");
  vp.classList.toggle("mode-note", tool === "note");
}

// ---------------------------------------------------------------------------
// Menus, Source Drawer & Buttons
// ---------------------------------------------------------------------------

function renderOverviewGrid() {
  const grid = $("#overviewGrid");
  const meta = $("#overviewMeta");
  if (!grid) return;
  const totalPins = state.projects.reduce((acc, p) => acc + (p.pending_pins || 0), 0);
  const totalStale = state.projects.reduce((acc, p) => acc + (p.stale_steps || 0), 0);
  meta.textContent = `${state.projects.length} video${state.projects.length === 1 ? "" : "s"} · ${totalPins} open pin${totalPins === 1 ? "" : "s"}${totalStale ? ` · ${totalStale} stale` : ""}`;
  grid.innerHTML = state.projects
    .map((p) => {
      const dur = p.total_duration_sec > 0 ? `${p.total_duration_sec.toFixed(1)}s` : "";
      const thumb = p.thumbnail
        ? `<img class="overview-thumb" src="${esc(p.thumbnail)}" alt="${esc(p.title)}" loading="lazy" />`
        : `<div class="overview-thumb overview-thumb-empty">${esc(p.aspect || "9:16")}</div>`;
      return `
        <button class="overview-tile ${p.id === state.projectId ? "active" : ""}" data-overview-pid="${esc(p.id)}">
          ${thumb}
          <div class="overview-tile-body">
            <div class="overview-tile-title">${esc(p.title)}</div>
            <div class="overview-tile-path">${esc(p.rel_path || p.id)}</div>
            <div class="overview-badges">
              <span class="ov-badge">${p.scene_count || 0} scenes</span>
              ${dur ? `<span class="ov-badge">${esc(dur)}</span>` : ""}
              ${p.stale_steps > 0 ? `<span class="ov-badge ov-stale">${p.stale_steps} stale</span>` : ""}
              ${p.pending_pins > 0 ? `<span class="ov-badge ov-pins">${p.pending_pins} pin${p.pending_pins === 1 ? "" : "s"}</span>` : ""}
            </div>
          </div>
        </button>
      `;
    })
    .join("");
  $$("[data-overview-pid]", grid).forEach((btn) =>
    btn.addEventListener("click", () => {
      $("#overviewModal").classList.add("hidden");
      loadProject(btn.dataset.overviewPid, true);
    })
  );
}

function renderBoardMenu() {
  const menu = $("#boardMenu");
  menu.innerHTML =
    state.projects
      .map(
        (p) => `
      <button class="menu-item ${p.id === state.projectId ? "active" : ""}" data-pid="${esc(p.id)}">
        <span>${esc(p.title)}</span>
        ${p.pending_pins > 0 ? `<span class="count-dot">${p.pending_pins}</span>` : ""}
      </button>
    `
      )
      .join("") +
    `<div class="menu-sep"></div>
     <button class="menu-item" id="menuNewBoard">+ New board</button>`;

  $$("[data-pid]", menu).forEach((b) =>
    b.addEventListener("click", () => {
      menu.classList.add("hidden");
      loadProject(b.dataset.pid, true);
    })
  );
  $("#menuNewBoard")?.addEventListener("click", () => {
    menu.classList.add("hidden");
    $("#newBoardModal").classList.remove("hidden");
    $("#nbTitle").focus();
  });
}

function renderSourceDrawer() {
  const sources = state.project?.sources || {};
  const keys = Object.keys(sources);
  const sel = $("#drawerFileSelect");
  const prev = sel.value;
  sel.innerHTML = keys.map((k) => `<option value="${esc(k)}">${esc(k)}</option>`).join("");
  if (keys.includes(prev)) sel.value = prev;
  $("#drawerContent").textContent = sources[sel.value] || "";
}

function buildAgentPrompt() {
  const p = state.project;
  if (!p) return "";
  const pins = pendingPins();
  const lines = [
    `Work on slopflow board "${p.title}" (${p.path}).`,
    `Read AGENTS.md and project.yaml.`,
  ];
  if (!pins.length) {
    lines.push("No pending notes/pins right now.");
    return lines.join("\n");
  }
  lines.push(`\nHandle these ${pins.length} note(s) / pin(s) from feedback.json:`);
  for (const pin of pins) {
    if (pin.type === "image_box" || pin.type === "video_box") {
      lines.push(`- [${pin.id}] ${pin.scene_id} (${pin.slot} area, crop: ${pin.crop_path}, context: ${pin.context_path}): "${pin.note}"`);
    } else if (pin.type === "audio_range") {
      lines.push(`- [${pin.id}] ${pin.scene_id} (${pin.slot} ${fmtTime(pin.start_sec)}–${fmtTime(pin.end_sec)}, clip: ${pin.clip_path}): "${pin.note}"`);
    } else {
      lines.push(`- [${pin.id}] sticky note: "${pin.note}"`);
    }
  }
  lines.push("\nUpdate the board files and mark handled items resolved in feedback.json.");
  return lines.join("\n");
}

function bindUI() {
  $$("[data-mode]").forEach((b) =>
    b.addEventListener("click", () => {
      stopAudio();
      state.mode = b.dataset.mode;
      $$("[data-mode]").forEach((x) => x.classList.toggle("active", x === b));
      renderCanvas();
      requestAnimationFrame(() => setTimeout(() => fitToScreen(false), 50));
    })
  );

  $$("[data-tool]").forEach((b) => b.addEventListener("click", () => setTool(b.dataset.tool)));

  $("#overviewBtn")?.addEventListener("click", (e) => {
    e.stopPropagation();
    $("#boardMenu").classList.add("hidden");
    $("#moreMenu").classList.add("hidden");
    renderOverviewGrid();
    $("#overviewModal").classList.remove("hidden");
  });
  $("#closeOverviewBtn")?.addEventListener("click", () => {
    $("#overviewModal").classList.add("hidden");
  });
  $("#overviewModal")?.addEventListener("click", (e) => {
    if (e.target.id === "overviewModal") $("#overviewModal").classList.add("hidden");
  });
  $("#overviewNewBtn")?.addEventListener("click", () => {
    $("#overviewModal").classList.add("hidden");
    $("#newBoardModal").classList.remove("hidden");
    $("#nbTitle").focus();
  });

  $("#boardBtn").addEventListener("click", (e) => {
    e.stopPropagation();
    $("#moreMenu").classList.add("hidden");
    $("#boardMenu").classList.toggle("hidden");
  });
  $("#moreBtn").addEventListener("click", (e) => {
    e.stopPropagation();
    $("#boardMenu").classList.add("hidden");
    $("#moreMenu").classList.toggle("hidden");
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".float-tl")) $("#boardMenu").classList.add("hidden");
    if (!e.target.closest(".float-tr")) $("#moreMenu").classList.add("hidden");
  });

  $("#zoomInBtn").onclick = () => zoomAt(1.18);
  $("#zoomOutBtn").onclick = () => zoomAt(0.84);
  $("#zoomResetBtn").onclick = () => {
    state.cam.zoom = 1;
    applyCamera();
    scheduleSaveLayout();
  };
  $("#fitBtn").onclick = () => fitToScreen(true);
  $("#fitMenuBtn").onclick = () => {
    $("#moreMenu").classList.add("hidden");
    fitToScreen(true);
  };

  $("#tidyBtn").onclick = async () => {
    $("#moreMenu").classList.add("hidden");
    state.nodes = {};
    await api(`/api/projects/${encodeURIComponent(state.projectId)}/layout`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reset: true }),
    });
    // Also clear pin custom positions so they line up cleanly
    renderCanvas();
    fitToScreen(true);
    toast("Tidied board");
  };

  $("#addSceneBtn").onclick = async () => {
    if (!state.projectId) return;
    const count = state.project?.scenes?.length || 0;
    const res = await api(`/api/projects/${encodeURIComponent(state.projectId)}/scenes/new`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: `Scene ${count + 1}`, script: "Double-click to write your idea…" }),
    });
    state.project = res.project;
    renderCanvas();
    toast("Added new scene");
  };

  $("#rawTextBtn").onclick = () => {
    $("#moreMenu").classList.add("hidden");
    $("#sourceDrawer").classList.remove("hidden");
    renderSourceDrawer();
  };
  $("#closeDrawerBtn").onclick = () => $("#sourceDrawer").classList.add("hidden");
  $("#drawerFileSelect").onchange = renderSourceDrawer;

  $("#sendAgentBtn").onclick = async () => {
    const text = buildAgentPrompt();
    try {
      await navigator.clipboard.writeText(text);
      const n = pendingPins().length;
      toast(n ? `Copied ${n} note(s) for your agent` : "Copied board prompt", "success");
    } catch {
      toast("Could not access clipboard", "warn");
    }
  };

  $("#connectKitBtn").onclick = async () => {
    $("#moreMenu").classList.add("hidden");
    const mcpPath = state.status?.mcp_command?.replace(/^python3\s+/, "") || "mcp_server.py";
    const rootDir = mcpPath.replace(/\/mcp_server\.py$/, "");
    const kit = [
      `Connect this repository to slopflow (${rootDir}).`,
      `1. Read ${rootDir}/CONNECT.md and ${rootDir}/SPEC.md.`,
      `2. Register the MCP server if not already configured:`,
      JSON.stringify({ mcpServers: { slopflow: { command: "python3", args: [mcpPath] } } }, null, 2),
      `3. Expose atomic CLI steps (ingest / decompose / audio / render) emitting real intermediate files (plus optional overlays.json).`,
      `4. Call register_project(...) to add this repo's live Flow board to slopflow, attach or run one step, and finish with notify(...).`,
    ].join("\n\n");
    await navigator.clipboard.writeText(kit).catch(() => {});
    toast("Copied Connect Kit prompt for any repo", "success");
  };

  $("#mcpMenuBtn").onclick = async () => {
    $("#moreMenu").classList.add("hidden");
    const mcpPath = state.status?.mcp_command?.replace(/^python3\s+/, "") || "mcp_server.py";
    const cfg = JSON.stringify({ mcpServers: { slopflow: { command: "python3", args: [mcpPath] } } }, null, 2);
    await navigator.clipboard.writeText(cfg).catch(() => {});
    toast("Copied MCP config", "success");
  };

  $("#newBoardMenuBtn").onclick = () => {
    $("#moreMenu").classList.add("hidden");
    $("#newBoardModal").classList.remove("hidden");
    $("#nbTitle").focus();
  };
  $("#cancelNbBtn").onclick = () => $("#newBoardModal").classList.add("hidden");
  $("#nbTitle").addEventListener("input", () => {
    if (!$("#nbId").dataset.touched) {
      $("#nbId").value = $("#nbTitle")
        .value.toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-|-$/g, "")
        .slice(0, 40);
    }
  });
  $("#nbId").addEventListener("input", () => ($("#nbId").dataset.touched = "1"));
  $("#newBoardForm").onsubmit = async (e) => {
    e.preventDefault();
    try {
      const proj = await api("/api/projects", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          id: $("#nbId").value.trim(),
          title: $("#nbTitle").value.trim(),
          aspect: "9:16",
        }),
      });
      $("#newBoardModal").classList.add("hidden");
      e.target.reset();
      delete $("#nbId").dataset.touched;
      await refreshProjects(false);
      await loadProject(proj.id, true);
      toast(`Created "${proj.title}"`, "success");
    } catch (err) {
      toast(err.message, "warn");
    }
  };
}

init();
