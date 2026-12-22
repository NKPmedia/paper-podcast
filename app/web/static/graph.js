// The graph page: Cytoscape.js + dagre (top to bottom), fed by /graph.json.
// - filters: tag (a parent tag includes its sub-tags), search, focus mode (a node and its neighbours)
// - tapping a node opens its panel (side panel on desktop, bottom sheet on phones), a server-rendered
//   fragment from /graph/nodes/<id>/panel whose forms are handled by nodes.js
// - running expansions / plans / episodes are polled: new nodes appear when they are done, and the status line
//   and the node panel show the step, message, activity and elapsed time of every running or queued job
(function () {
  "use strict";

  const root = document.querySelector("[data-graph]");
  if (!root) return;
  const $ = (selector, scope = root) => scope.querySelector(selector);
  const canvas = $("[data-canvas]");
  const panel = $("[data-panel]");
  const panelContent = $("[data-panel-content]");
  const statusLine = $("[data-graph-status]");
  const searchInput = $("[data-graph-search]");
  const tagSelect = $("[data-graph-tag]");
  const focusBar = $("[data-focus-bar]");
  const legendBox = $("[data-legend]");
  const areaPlan = $("[data-area-plan]");
  const STATUS_COLORS = ["done", "active", "planned", "failed"];
  const KIND_LABELS = { builds_on: "baut auf", deepens: "vertieft", broadens: "erweitert", mentions: "erwähnt" };

  if (!window.cytoscape) {
    statusLine.textContent = "Die Graph-Bibliothek konnte nicht geladen werden. Bitte die Seite neu laden.";
    return;
  }

  const state = { data: null, cy: null, selected: "", focus: root.dataset.focus || "", depth: 2,
                  tag: root.dataset.tag || "", query: "", jobsKey: "", poll: null, statusBase: "" };

  // --- running jobs: status line and panel -------------------------------------------------------------------

  const clock = (seconds) => {
    seconds = Math.max(0, Math.floor(seconds));
    const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = seconds % 60;
    const mm = h ? String(m).padStart(2, "0") : String(m);
    return (h ? h + ":" : "") + mm + ":" + String(s).padStart(2, "0");
  };
  const since = (iso) => (iso ? (Date.now() - new Date(iso).getTime()) / 1000 : null);
  const KIND_NAMES = { episode: "Folge", plan: "Planung", expand: "Erweitern" };
  const liveJobs = () => (state.data && state.data.live) || [];

  const times = (job) => {
    const t = since(job.stage_started_at), total = since(job.started_at);
    return t === null ? "" : `Dieser Schritt: ${clock(t)}` + (total !== null ? ` · Gesamt: ${clock(total)}` : "");
  };

  // One job for the panel, a line each: step, message, activity, elapsed time.
  function liveLines(job) {
    const lines = [job.step_text];
    if (job.status === "running") lines.push(job.message, job.activity, times(job));
    return lines.filter(Boolean).join("\n");
  }

  function paintStatus() {
    if (statusLine.classList.contains("toast")) return;
    const running = liveJobs().filter((j) => j.status === "running");
    const queued = liveJobs().filter((j) => j.status === "queued");
    // the step first, the title last: on a phone the line is cut at the end
    const lines = running.slice(0, 2).map((j) => {
      const step = j.stage_index ? `${j.stage_label} ${j.stage_index}/${j.stage_count}` : j.step_text;
      const t = since(j.stage_started_at);
      return `⏳ ${[step, t !== null && clock(t), `${KIND_NAMES[j.kind] || ""} „${j.title}“`].filter(Boolean).join(" · ")}`;
    });
    const more = running.length - lines.length;
    if (more > 0) lines.push(`+ ${more} weitere laufen`);
    if (queued.length) lines.push(`${queued.length} wartend`);
    // one line each (cut with "…" by the CSS), so the status covers as little of the graph as possible
    statusLine.replaceChildren(...[state.statusBase, ...lines].filter(Boolean).map((line) => {
      const row = document.createElement("span");
      row.textContent = line;
      return row;
    }));
  }

  function paintPanel() {
    for (const slot of panel.querySelectorAll("[data-live-job]")) {
      const job = liveJobs().find((j) => j.id === slot.dataset.liveJob);
      const text = slot.querySelector("[data-live-text]");
      const staticText = slot.querySelector("[data-static-message]");
      if (staticText) staticText.hidden = Boolean(job);  // the live lines replace the message from the page
      if (!job) { if (slot.hasAttribute("data-job-line")) text.textContent = ""; else slot.hidden = true; continue; }
      slot.hidden = false;
      text.textContent = liveLines(job);
    }
  }

  function paintLive() { paintStatus(); paintPanel(); }
  setInterval(paintLive, 1000);

  // --- sizing ---------------------------------------------------------------------------------

  function sizeCanvas() {
    const tabbar = document.querySelector(".tabbar");
    const tabHeight = tabbar && getComputedStyle(tabbar).display !== "none" ? tabbar.offsetHeight : 0;
    const top = root.getBoundingClientRect().top;
    root.style.height = Math.max(340, window.innerHeight - top - tabHeight - 12) + "px";
    // The CSS lets the canvas fill the page. Should it be missing (an outdated style.css), give the canvas a
    // height of its own, or the graph would be drawn into an invisible, 0 px high box.
    if (canvas.clientHeight < 100) {
      canvas.style.height = Math.max(340, window.innerHeight - canvas.getBoundingClientRect().top - tabHeight - 12) + "px";
    }
    if (state.cy) state.cy.resize();
  }

  // --- colours and styles (from the CSS variables, so dark mode works) ------------------------------

  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const colors = () => ({
    card: css("--card"), text: css("--text"), muted: css("--muted"), border: css("--border"), accent: css("--accent"),
    ok: css("--ok"), danger: css("--danger"), warn: css("--warn"), bg: css("--bg"),
  });

  function buildStyle() {
    const c = colors();
    return [
      { selector: "node", style: {
        shape: "round-rectangle", width: 156, height: 58, label: "data(label)", "text-valign": "center",
        "text-halign": "center", "text-wrap": "wrap", "text-max-width": 140, "font-size": 12,
        "font-family": "system-ui, -apple-system, sans-serif", color: c.text, "background-color": c.card,
        "border-width": 2, "border-color": c.border, "overlay-opacity": 0, "min-zoomed-font-size": 0 } },
      { selector: 'node[status = "done"]', style: { "border-color": c.ok } },
      { selector: 'node[status = "queued"], node[status = "running"], node[status = "waiting"]',
        style: { "border-color": c.accent, "border-width": 3 } },
      { selector: 'node[status = "planned"]', style: { "border-style": "dashed", "border-color": c.muted, color: c.muted,
        "background-color": c.bg } },
      { selector: 'node[status = "failed"], node[status = "cancelled"]', style: { "border-color": c.danger,
        "border-width": 3 } },
      { selector: "node.focus", style: { "border-width": 4 } },
      { selector: "node.near", style: { "border-width": 3 } },
      { selector: "node:selected", style: { "overlay-color": c.accent, "overlay-opacity": 0.18, "overlay-padding": 6,
        "border-width": 4 } },
      { selector: "node.dim", style: { opacity: 0.22 } },
      { selector: "node.match", style: { "underlay-color": c.warn, "underlay-opacity": 0.35, "underlay-padding": 5 } },
      { selector: ".hidden", style: { display: "none" } },
      { selector: "edge", style: { width: 2, "curve-style": "bezier", "line-color": c.muted, "target-arrow-color": c.muted,
        "target-arrow-shape": "triangle", "arrow-scale": 1, opacity: 0.85 } },
      { selector: 'edge[kind = "deepens"]', style: { "line-color": c.accent, "target-arrow-color": c.accent, width: 3 } },
      { selector: 'edge[kind = "broadens"]', style: { "line-color": c.warn, "target-arrow-color": c.warn,
        "line-style": "dashed", "line-dash-pattern": [8, 5] } },
      { selector: 'edge[kind = "mentions"]', style: { "line-color": c.muted, "target-arrow-color": c.muted,
        "line-style": "dotted", width: 1.5, "target-arrow-shape": "vee", opacity: 0.55 } },
      { selector: "edge.dim", style: { opacity: 0.12 } },
    ];
  }

  // --- data -------------------------------------------------------------------------------------------

  const clip = (text, n) => (text.length > n ? text.slice(0, n - 1).trimEnd() + "…" : text);
  const nodeData = (n) => ({ id: n.id, label: (n.busy ? "⏳ " : "") + clip(n.title, 56), status: n.status,
                             title: n.title, tags: n.tags, topic: n.topic, job_id: n.job_id });
  const edgeKey = (e) => `${e.src}>${e.dst}`;
  const edgeData = (e) => ({ id: edgeKey(e), source: e.src, target: e.dst, kind: e.kind });
  const topology = (data) => data.nodes.map((n) => n.id).sort().join(",") + "|" +
    data.edges.map((e) => edgeKey(e) + e.kind).sort().join(",");

  async function loadData() {
    const response = await fetch("/graph.json", { headers: { Accept: "application/json" }, credentials: "same-origin" });
    if (response.status === 401) { window.location.href = "/login?next=" + encodeURIComponent(location.pathname + location.search); throw new Error("login"); }
    if (!response.ok) throw new Error(response.status);
    return response.json();
  }

  function tagFamily(name) {
    // the tag and all its sub-tags, compared case-insensitively
    const wanted = new Set([name.toLowerCase()]);
    let grew = true;
    while (grew) {
      grew = false;
      for (const t of state.data.tags) {
        if (t.parent && wanted.has(t.parent.toLowerCase()) && !wanted.has(t.name.toLowerCase())) {
          wanted.add(t.name.toLowerCase());
          grew = true;
        }
      }
    }
    return wanted;
  }

  function neighbourhood(id, depth) {
    const adjacent = {};
    for (const e of state.data.edges) {
      (adjacent[e.src] = adjacent[e.src] || []).push(e.dst);
      (adjacent[e.dst] = adjacent[e.dst] || []).push(e.src);
    }
    const seen = { [id]: 0 };
    const queue = [id];
    while (queue.length) {
      const current = queue.shift();
      if (seen[current] >= depth) continue;
      for (const other of adjacent[current] || []) {
        if (!(other in seen)) { seen[other] = seen[current] + 1; queue.push(other); }
      }
    }
    return seen;
  }

  // --- rendering ----------------------------------------------------------------------------------------

  function visibleIds() {
    let visible = new Set(state.data.nodes.map((n) => n.id));
    let distances = null;
    if (state.focus && visible.has(state.focus)) {
      distances = neighbourhood(state.focus, state.depth);
      visible = new Set(Object.keys(distances));
    }
    if (state.tag) {
      const family = tagFamily(state.tag);
      const tagged = new Set(state.data.nodes.filter((n) => n.tags.some((t) => family.has(t.toLowerCase()))).map((n) => n.id));
      visible = new Set([...visible].filter((id) => tagged.has(id) || id === state.focus));
    }
    return { visible, distances };
  }

  function runLayout(fit = true) {
    const shown = state.cy.elements().not(".hidden");
    if (!shown.length) return;
    shown.layout({
      name: "dagre", rankDir: "TB", nodeSep: 26, rankSep: 56, edgeSep: 10, padding: 24, fit: false, animate: false,
      edgeWeight: (edge) => (edge.data("kind") === "mentions" ? 1 : 3),
    }).run();
    if (fit) fitView();
  }

  // Fit everything; on a narrow screen keep text readable (zoom >= 0.62) and start at the top of the graph
  // (or at the focused node) instead of shrinking a wide graph to unreadable size.
  function fitView() {
    const shown = state.cy.elements().not(".hidden");
    if (!shown.length) return;
    state.cy.fit(shown, 24);
    const minZoom = canvas.clientWidth < 700 ? 0.62 : 0.3;
    if (state.cy.zoom() >= minZoom) return;
    state.cy.zoom(minZoom);
    const focused = state.focus ? state.cy.getElementById(state.focus) : null;
    if (focused && focused.length && !focused.hasClass("hidden")) { state.cy.center(focused); return; }
    const bb = shown.boundingBox();
    state.cy.pan({ x: canvas.clientWidth / 2 - ((bb.x1 + bb.x2) / 2) * minZoom, y: 24 - bb.y1 * minZoom });
  }

  function render({ layout = true, fit = true } = {}) {
    const { visible, distances } = visibleIds();
    state.cy.batch(() => {
      state.cy.nodes().forEach((node) => {
        node.toggleClass("hidden", !visible.has(node.id()));
        node.removeClass("focus near");
        if (distances && visible.has(node.id())) {
          if (node.id() === state.focus) node.addClass("focus");
          else if (distances[node.id()] === 1) node.addClass("near");
        }
      });
      state.cy.edges().forEach((edge) => {
        edge.toggleClass("hidden", edge.source().hasClass("hidden") || edge.target().hasClass("hidden"));
      });
    });
    if (layout) runLayout(fit);
    applySearch();
    focusBar.hidden = !state.focus;
    $("[data-focus-depth]").textContent = state.depth;
    const count = visible.size;
    if (!count) state.statusBase = "Keine Knoten mit diesem Filter.";
    else if (state.tag || state.focus) state.statusBase = `${count} von ${state.data.nodes.length} Knoten sichtbar.`;
    else state.statusBase = "";
    paintStatus();
    updateUrl();
  }

  function applySearch() {
    const query = state.query.trim().toLowerCase();
    state.cy.batch(() => {
      state.cy.elements().removeClass("dim match");
      if (!query) return;
      const matches = state.cy.nodes().not(".hidden").filter((n) => {
        const d = n.data();
        return `${d.title} ${d.tags.join(" ")} ${d.topic}`.toLowerCase().includes(query);
      });
      state.cy.nodes().not(".hidden").difference(matches).addClass("dim");
      state.cy.edges().not(".hidden").addClass("dim");
      matches.addClass("match");
    });
    if (query) {
      const n = state.cy.nodes(".match").length;
      state.statusBase = n ? `${n} Treffer – Enter wählt den ersten.` : "Keine Treffer.";
      paintStatus();
    }
  }

  function updateUrl() {
    const params = new URLSearchParams();
    if (state.focus) params.set("focus", state.focus);
    if (state.tag) params.set("tag", state.tag);
    const query = params.toString();
    history.replaceState(null, "", location.pathname + (query ? "?" + query : ""));
  }

  function centerOn(id, zoom) {
    const node = state.cy.getElementById(id);
    if (!node.length || node.hasClass("hidden")) return;
    state.cy.animate({ center: { eles: node }, ...(zoom ? { zoom } : {}) }, { duration: 220 });
  }

  // --- panel ----------------------------------------------------------------------------------------------

  async function loadPanel(id) {
    try {
      const response = await fetch(`/graph/nodes/${encodeURIComponent(id)}/panel`, { credentials: "same-origin" });
      if (!response.ok) throw new Error(response.status);
      if (state.selected !== id) return;
      const scroll = panel.scrollTop;
      // what the listener typed or generated in the planned node's form (title, topic, goal) survives the refresh
      const kept = Array.from(panelContent.querySelectorAll("[data-keep][data-touched]")).map((el) => [el.name, el.value]);
      const editOpen = !!panelContent.querySelector("details.planned-edit[open]");
      const nodeId = panelContent.querySelector("[data-panel-node]")?.dataset.panelNode;
      panelContent.innerHTML = await response.text();
      if (nodeId && panelContent.querySelector("[data-panel-node]")?.dataset.panelNode === nodeId) {
        for (const [name, value] of kept) {
          const el = panelContent.querySelector(`[data-keep][name="${name}"]`);
          if (el) { el.value = value; el.dataset.touched = "1"; }
        }
        if (editOpen) panelContent.querySelector("details.planned-edit")?.setAttribute("open", "");
      }
      panel.scrollTop = scroll;
      paintPanel();
    } catch (e) {
      panelContent.innerHTML = '<p class="form-msg error">Der Knoten konnte nicht geladen werden.</p>';
    }
  }

  function select(id, { center = true } = {}) {
    state.cy.nodes().unselect();
    const node = state.cy.getElementById(id);
    if (!node.length) { closePanel(); return; }
    const changed = state.selected !== id;
    state.selected = id;
    node.select();
    root.classList.add("panel-open");
    panel.hidden = false;
    if (changed) { panelContent.innerHTML = '<p class="muted">Lädt …</p>'; panel.scrollTop = 0; }
    sizeCanvas();
    state.cy.resize();
    if (center) centerOn(id);
    loadPanel(id);
  }

  function closePanel() {
    state.selected = "";
    state.cy.nodes().unselect();
    panel.hidden = true;
    root.classList.remove("panel-open");
    panelContent.innerHTML = "";
    sizeCanvas();
  }

  function toast(text) {
    if (!text) return;
    statusLine.textContent = text;
    statusLine.classList.add("toast");
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { statusLine.classList.remove("toast"); render({ layout: false }); }, 5000);
  }

  // --- refresh after changes and while jobs run -------------------------------------------------------------

  async function refresh(message) {
    const before = state.data;
    let data;
    try { data = await loadData(); } catch (e) { return; }
    const rebuilt = topology(before) !== topology(data);
    state.data = data;
    syncElements(rebuilt);
    render({ layout: rebuilt, fit: false });
    if (state.selected) {
      if (data.nodes.some((n) => n.id === state.selected)) loadPanel(state.selected);
      else closePanel();
    }
    paintLive();
    schedulePoll();
    toast(message);
  }

  function syncElements(rebuilt) {
    const cy = state.cy;
    if (rebuilt) {
      cy.elements().remove();
      cy.add(state.data.nodes.map((n) => ({ group: "nodes", data: nodeData(n) })));
      cy.add(state.data.edges.map((e) => ({ group: "edges", data: edgeData(e) })));
      if (state.selected) cy.getElementById(state.selected).select();
    } else {
      for (const n of state.data.nodes) cy.getElementById(n.id).data(nodeData(n));
    }
  }

  function schedulePoll() {
    clearTimeout(state.poll);
    const jobs = liveJobs();
    const key = jobs.map((j) => j.id + j.status).join(",");
    if (!jobs.length) {
      if (state.jobsKey) { state.jobsKey = ""; }
      return;
    }
    state.jobsKey = key;
    state.poll = setTimeout(async () => {
      let data;
      try { data = await loadData(); } catch (e) { schedulePoll(); return; }
      const rebuilt = topology(state.data) !== topology(data);
      // the panel is rebuilt only when a job appears, ends or changes its status (not for every activity line)
      const jobKey = (d) => JSON.stringify((d.live || []).map((j) => [j.id, j.status]));
      const panelChanged = state.selected && JSON.stringify([jobKey(state.data), state.data.nodes.find((n) => n.id === state.selected)])
        !== JSON.stringify([jobKey(data), data.nodes.find((n) => n.id === state.selected)]);
      state.data = data;
      syncElements(rebuilt);
      if (rebuilt) render({ layout: true, fit: false });
      if (panelChanged) loadPanel(state.selected);
      paintLive();
      schedulePoll();
    }, 4000);
  }

  // --- legend -------------------------------------------------------------------------------------------------

  function buildLegend() {
    const c = colors();
    const box = (border, extra = "") => `<span class="swatch" style="border:3px ${extra || "solid"} ${border}"></span>`;
    const line = (color, dash, width) => `<svg class="swatch-line" width="34" height="10" viewBox="0 0 34 10" aria-hidden="true"><line x1="1" y1="5" x2="27" y2="5" stroke="${color}" stroke-width="${width}" stroke-dasharray="${dash}"/><polygon points="26,1 33,5 26,9" fill="${color}"/></svg>`;
    legendBox.innerHTML = `
      <div><strong>Knoten</strong>
        <span>${box(c.ok)} Folge fertig</span>
        <span>${box(c.accent)} in Arbeit / wartet</span>
        <span>${box(c.muted, "dashed")} geplant</span>
        <span>${box(c.danger)} fehlgeschlagen / abgebrochen</span></div>
      <div><strong>Verbindungen</strong> <span class="hint">(Pfeil: von der Grundlage zur Folge)</span>
        <span>${line(c.muted, "", 2)} baut auf</span>
        <span>${line(c.accent, "", 3)} vertieft</span>
        <span>${line(c.warn, "8 5", 2)} erweitert</span>
        <span>${line(c.muted, "2 3", 2)} erwähnt</span></div>
      <p class="hint">Tippe auf einen Knoten für Details und Aktionen. Mit zwei Fingern zoomen, mit einem schieben.</p>`;
  }

  // --- events ------------------------------------------------------------------------------------------------------

  function enterFocus(id) {
    state.focus = id;
    state.depth = 2;
    const node = state.data.nodes.find((n) => n.id === id);
    $("[data-focus-title]").textContent = node ? node.title : "";
    render({ layout: true, fit: true });
    select(id, { center: false });
  }

  function leaveFocus() {
    state.focus = "";
    render({ layout: true, fit: true });
  }

  function bind() {
    state.cy.on("tap", "node", (event) => select(event.target.id()));
    state.cy.on("tap", (event) => { if (event.target === state.cy) closePanel(); });

    $("[data-panel-close]").addEventListener("click", closePanel);
    $("[data-graph-fit]").addEventListener("click", () => {
      state.cy.fit(state.cy.elements().not(".hidden"), 24);  // a true fit, however small
    });
    const legendButton = $("[data-graph-legend]");
    legendButton.addEventListener("click", () => {
      legendBox.hidden = !legendBox.hidden;
      legendButton.setAttribute("aria-expanded", String(!legendBox.hidden));
    });
    $("[data-graph-new]").addEventListener("click", () => {
      areaPlan.hidden = !areaPlan.hidden;
      if (!areaPlan.hidden) areaPlan.scrollIntoView({ block: "nearest" });
      sizeCanvas();
    });
    searchInput.addEventListener("input", () => { state.query = searchInput.value; applySearch(); });
    searchInput.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      const first = state.cy.nodes(".match")[0];
      if (first) { select(first.id()); searchInput.blur(); }
    });
    tagSelect.addEventListener("change", () => { state.tag = tagSelect.value; render({ layout: true, fit: true }); });
    $("[data-focus-all]").addEventListener("click", leaveFocus);
    $("[data-focus-more]").addEventListener("click", () => {
      state.depth = state.depth >= 3 ? 1 : state.depth + 1;
      render({ layout: true, fit: true });
    });

    // links inside the panel: neighbours select the node, "Nur Umgebung zeigen" focuses it
    panel.addEventListener("click", (event) => {
      const focusLink = event.target.closest("[data-focus-node]");
      if (focusLink) { event.preventDefault(); enterFocus(focusLink.dataset.focusNode); return; }
      const nodeLink = event.target.closest("[data-node-link]");
      if (nodeLink) {
        event.preventDefault();
        const id = nodeLink.dataset.nodeLink;
        if (state.cy.getElementById(id).hasClass("hidden")) { state.tag = ""; tagSelect.value = ""; render({ layout: true, fit: false }); }
        select(id);
      }
    });
    // an in-panel form (tags, edges, options) was saved
    panel.addEventListener("ajax-done", (event) => { event.preventDefault(); refresh(event.detail.message); });

    window.addEventListener("resize", sizeCanvas);
    // on phones the status line above the canvas comes and goes with running jobs: the canvas follows
    // (and when the panel's content arrives and the canvas shrinks, the selected node is centred again)
    let lastHeight = canvas.clientHeight;
    if (window.ResizeObserver) new ResizeObserver(() => {
      state.cy.resize();
      const changed = Math.abs(canvas.clientHeight - lastHeight) > 4;
      lastHeight = canvas.clientHeight;
      if (changed && !panel.hidden && state.selected) centerOn(state.selected);
    }).observe(canvas);
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
      state.cy.style(buildStyle());
      buildLegend();
    });
  }

  // --- start --------------------------------------------------------------------------------------------------------------

  async function start() {
    sizeCanvas();
    statusLine.textContent = "Lädt …";
    try { state.data = await loadData(); } catch (e) { statusLine.textContent = "Der Graph konnte nicht geladen werden."; return; }
    if (window.cytoscapeDagre && cytoscape.use) { try { cytoscape.use(window.cytoscapeDagre); } catch (e) { /* registered already */ } }
    state.cy = cytoscape({
      container: canvas, elements: [], style: buildStyle(), wheelSensitivity: 0.3, minZoom: 0.1, maxZoom: 2.5,
      boxSelectionEnabled: false, autoungrabify: true,
    });
    syncElements(true);
    bind();
    buildLegend();
    if (state.focus && !state.data.nodes.some((n) => n.id === state.focus)) state.focus = "";
    render({ layout: true, fit: true });
    if (state.focus) select(state.focus, { center: false });
    schedulePoll();
    window.graphView = { cy: state.cy, state, select, enterFocus };
  }

  start();
})();
