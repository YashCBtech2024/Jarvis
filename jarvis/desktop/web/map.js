// The interactive project map, drawn on a canvas so large projects stay smooth
// (only what is on screen is drawn; the force layout uses a Barnes-Hut tree).
//
//   Hierarchy     files as boxes, layered top-down by who imports whom; files
//                 no import connects sit in a block below, grouped by folder.
//   Dependencies  the whole import graph as a force layout, clustered and
//                 coloured by folder, node size by number of connections.
//   Changes       what the chosen tasks created, modified, moved or deleted,
//                 what may be affected, related tests, broken imports.
//
// Every node is a real path from the server. Positions are presentation only:
// moving a file on disk happens by dropping it on a folder in the folder
// panel, and the path comes from the node's data, never from coordinates.

import { el, menu, toast, diffView, codeView, basename, parentOf, timeAgo, STATUS_COLOR } from "./core.js";

const PALETTE = ["#7fd67a", "#f5a65b", "#f07c7c", "#8fb8ff", "#c49cff", "#4fd1e0", "#f2d06b", "#ff9ecf",
  "#9be3c4", "#e8915a", "#6fa8dc", "#d4d4aa"];
const TAG_COLOR = { module: "#8b7cf6", test: "#5ed39b", entry: "#4fd1e0", package: "#8792a8", config: "#e0b15a", doc: "#8a8a85", file: "#5c5c57" };
const TAG_NAME = { module: "module", test: "test", entry: "entry point", package: "package", config: "config", doc: "docs", file: "file" };
const SOFT = new Set(["internal-unverified", "inferred", "unverified", "indirect"]);
const BOX_H = 26, GAP_X = 20, GAP_Y = 62, FONT = "12px 'Segoe UI Variable Text','Segoe UI',sans-serif";

export class ProjectMap {
  constructor(ctx) {
    this.ctx = ctx;
    this.S = ctx.state;
    this.canvas = document.getElementById("map-canvas");
    this.g = this.canvas.getContext("2d");
    this.mini = document.getElementById("minimap");
    this.details = document.getElementById("map-details");
    this.treeEl = document.getElementById("map-tree");
    this.mode = "files";
    this.view = { x: 0, y: 0, k: 1 };
    this.nodes = []; this.edges = []; this.byId = new Map(); this.headings = [];
    this.selected = new Set(); this.focusPath = null; this.hover = null;
    this.labels = true; this.only = null; this.focusOn = false; this.depth = 2; this.dim = false;
    this.charge = -260; this.showIsolated = false; this.edgeKinds = new Set(["imports"]); this.hoverCluster = null;
    this.hidden = new Set();
    this.query = ""; this.matches = []; this.matchIdx = -1; this.matchSet = new Set();
    this.manual = {}; this.pos = new Map(); this.alpha = 0;
    this.graph = null; this.graphStale = true; this.visible = false; this.fitted = false;
    this.treeClosed = null; this.info = new Map();
    this.bind();
    new ResizeObserver(() => this.resize()).observe(this.canvas);
  }

  // ------------------------------------------------------------------ data --

  setData(S) {
    this.S = S;
    if (!S.byPath || !S.byPath.size) return;
    if (S.tree && S.tree.root !== this.root) {
      this.root = S.tree.root;
      Object.assign(this, { only: null, focusOn: false, focusPath: null, selected: new Set(), manual: {}, pos: new Map(),
        treeClosed: null, fitted: false, info: new Map() });
      this.ctx.api("/api/layout").then((r) => { if (r.ok && r.layout && typeof r.layout.files === "object") { this.manual = r.layout.files; if (this.mode === "files") this.relayout(); } });
    }
    this.graphStale = true;
    this.info.clear();
    if (this.visible) this.refresh(); else this.renderTree();
  }

  async refresh() {
    if (this.graphStale) {
      const g = await this.ctx.api("/api/graph");
      if (g.ok === false) { toast(g.error, { error: true }); return; }
      this.graph = g; this.graphStale = false;
      this.indexGraph();
    }
    this.relayout();
  }

  relayout(keepView) {
    if (!this.graph) return;
    if (this.mode === "files") this.layoutHierarchy();
    else if (this.mode === "deps") this.layoutForce();
    else this.layoutChanges();
    this.renderTree(); this.renderLegend(); this.renderDetails(); this.renderHistory(); this.updateToolbar();
    if (!keepView && (!this.fitted || this.mode !== this.lastFitMode)) { this.fit(); this.fitted = true; this.lastFitMode = this.mode; }
    this.draw();
  }

  indexGraph() {
    const g = this.graph;
    this.gnodes = new Map(g.nodes.map((n) => [n.path, n]));
    this.outE = new Map(); this.inE = new Map();
    for (const e of g.edges) {
      if (!this.outE.has(e.from)) this.outE.set(e.from, []);
      if (!this.inE.has(e.to)) this.inE.set(e.to, []);
      this.outE.get(e.from).push(e); this.inE.get(e.to).push(e);
    }
    this.missingBy = new Map();
    for (const m of g.missing) { if (!this.missingBy.has(m.path)) this.missingBy.set(m.path, []); this.missingBy.get(m.path).push(m); }
  }

  setFileops(fo) {
    const u = document.getElementById("map-undo"), r = document.getElementById("map-redo");
    u.disabled = !fo.can_undo; r.disabled = !fo.can_redo;
    u.title = fo.can_undo ? `Undo: ${fo.undo_label} (Ctrl+Z)` : "Nothing to undo";
    r.title = fo.can_redo ? `Redo: ${fo.redo_label} (Ctrl+Y)` : "Nothing to redo";
  }

  // -------------------------------------------------------------- helpers --

  status(path) { return this.S.statuses?.[path]?.status || null; }
  tagOf(path) { return this.gnodes?.get(path)?.tag || "file"; }
  clusterOf(path) {
    let p = path;
    if (this.only) p = p.slice(this.only.length + 1);
    const i = p.indexOf("/");
    return i < 0 ? (this.only || "(root)") : (this.only ? this.only + "/" : "") + p.slice(0, i);
  }
  colorOf(cluster) {
    if (!this.clusterIdx) this.clusterIdx = new Map();
    if (!this.clusterIdx.has(cluster)) this.clusterIdx.set(cluster, this.clusterIdx.size);
    return PALETTE[this.clusterIdx.get(cluster) % PALETTE.length];
  }
  activeEdges(kinds = this.edgeKinds) { return (this.graph?.edges || []).filter((e) => kinds.has(e.kind)); }
  inOnly(p) { return !this.only || p === this.only || p.startsWith(this.only + "/"); }

  neighborhood(path, depth, kinds = this.edgeKinds) {
    const dist = new Map([[path, 0]]);
    let frontier = [path];
    for (let d = 1; d <= depth && frontier.length; d++) {
      const next = [];
      for (const p of frontier) {
        for (const e of [...(this.outE.get(p) || []), ...(this.inE.get(p) || [])]) {
          if (!kinds.has(e.kind)) continue;
          const o = e.from === p ? e.to : e.from;
          if (!dist.has(o)) { dist.set(o, d); next.push(o); }
        }
      }
      frontier = next;
    }
    return dist;
  }

  ghostPaths() {
    return Object.entries(this.S.statuses || {}).filter(([p, s]) => s.status === "deleted" && !this.S.byPath.has(p)).map(([p]) => p);
  }

  visiblePaths() {
    let paths;
    if (this.mode === "deps") paths = [...this.gnodes.keys()];
    else paths = [...[...this.S.byPath.values()].filter((n) => n.type === "file").map((n) => n.path), ...this.ghostPaths()];
    paths = paths.filter((p) => this.inOnly(p));
    if (this.focusOn && this.focusPath) {
      const nb = this.neighborhood(this.focusPath, this.depth, this.mode === "files" ? new Set(["imports"]) : this.edgeKinds);
      paths = paths.filter((p) => nb.has(p));
      if (!paths.includes(this.focusPath)) paths.push(this.focusPath);
    }
    return paths;
  }

  // ------------------------------------------------------------- layouts --

  measure(text) { this.g.font = FONT; return this.g.measureText(text).width; }

  box(path, extra = {}) {
    const name = extra.name || basename(path);
    return { id: extra.id || path, path, name, w: Math.max(64, Math.min(280, Math.ceil(this.measure(name)) + 36)), h: BOX_H,
      tag: this.tagOf(path), cluster: this.clusterOf(path), ghost: !this.S.byPath.has(path) && !extra.keep, shape: "box", x: 0, y: 0, ...extra };
  }

  layoutHierarchy() {
    const paths = this.visiblePaths();
    const inSet = new Set(paths);
    const edges = (this.graph.edges || []).filter((e) => e.kind === "imports" && inSet.has(e.from) && inSet.has(e.to));
    const outs = new Map(), ins = new Map();
    for (const e of edges) {
      (outs.get(e.from) || outs.set(e.from, []).get(e.from)).push(e.to);
      (ins.get(e.to) || ins.set(e.to, []).get(e.to)).push(e.from);
    }
    const connected = paths.filter((p) => outs.has(p) || ins.has(p)).sort();
    const loose = paths.filter((p) => !outs.has(p) && !ins.has(p)).sort();

    // Layers: longest path from the files nothing imports (entry points on top).
    // Cycles are broken at the edge that closes them (found by depth-first search).
    const state = new Map(), order = [], back = new Set();
    const visit = (p) => {
      const stack = [[p, 0]];
      state.set(p, 1);
      while (stack.length) {
        const top = stack[stack.length - 1];
        const kids = outs.get(top[0]) || [];
        if (top[1] < kids.length) {
          const k = kids[top[1]++];
          if (state.get(k) === 1) back.add(top[0] + "\u0000" + k);
          else if (!state.has(k)) { state.set(k, 1); stack.push([k, 0]); }
        } else { state.set(top[0], 2); order.push(top[0]); stack.pop(); }
      }
    };
    for (const p of connected) if (!ins.has(p) && !state.has(p)) visit(p);
    for (const p of connected) if (!state.has(p)) visit(p);
    const layer = new Map();
    for (const p of order.reverse()) {
      if (!layer.has(p)) layer.set(p, 0);
      for (const k of outs.get(p) || []) if (!back.has(p + "\u0000" + k)) layer.set(k, Math.max(layer.get(k) || 0, layer.get(p) + 1));
    }
    const layers = [];
    for (const p of connected) { const l = layer.get(p) || 0; (layers[l] = layers[l] || []).push(p); }
    // Order within layers: by folder first, then barycentre sweeps to cut crossings.
    const idx = new Map();
    const reindex = (row) => row.forEach((p, i) => idx.set(p, i));
    layers.forEach((row) => { row.sort((a, b) => parentOf(a).localeCompare(parentOf(b)) || a.localeCompare(b)); reindex(row); });
    const bary = (p, nbrs) => { const xs = (nbrs.get(p) || []).filter((q) => idx.has(q)).map((q) => idx.get(q)); return xs.length ? xs.reduce((a, b) => a + b) / xs.length : idx.get(p); };
    for (let it = 0; it < 4; it++) {
      for (let l = 1; l < layers.length; l++) { layers[l].sort((a, b) => bary(a, ins) - bary(b, ins)); reindex(layers[l]); }
      for (let l = layers.length - 2; l >= 0; l--) { layers[l].sort((a, b) => bary(a, outs) - bary(b, outs)); reindex(layers[l]); }
    }
    const nodes = [], byId = new Map();
    let y = 0, maxW = 0;
    const MAX_ROW = 2400;
    for (const row of layers) {
      if (!row) continue;
      // very wide layers wrap onto extra rows
      const boxes = row.map((p) => this.box(p));
      let line = [], width = 0;
      const flush = () => {
        let x = -width / 2;
        for (const b of line) { b.x = x + b.w / 2; b.y = y; x += b.w + GAP_X; nodes.push(b); byId.set(b.id, b); }
        maxW = Math.max(maxW, width); y += BOX_H + 18; line = []; width = 0;
      };
      for (const b of boxes) { if (width + b.w > MAX_ROW && line.length) flush(); line.push(b); width += b.w + (line.length > 1 ? GAP_X : 0); }
      if (line.length) flush();
      y += GAP_Y - 18;
    }
    this.headings = [];
    if (loose.length) {
      const top = y + (connected.length ? 30 : 0);
      const total = loose.reduce((a, p) => a + this.box(p).w + 12, 0);
      const span = Math.max(maxW, 520, Math.min(1100, total));
      this.headings.push({ x: -span / 2, y: top, text: connected.length ? "Not connected by imports" : "No import relationships among these files", big: true });
      y = top + 34;
      const groups = new Map();
      for (const p of loose) { const d = parentOf(p) || "(project root)"; (groups.get(d) || groups.set(d, []).get(d)).push(p); }
      for (const [dir, list] of groups) {
        this.headings.push({ x: -span / 2, y, text: dir });
        y += 22;
        let x = -span / 2;
        for (const p of list) {
          const b = this.box(p);
          if (x + b.w > span / 2) { x = -span / 2; y += BOX_H + 10; }
          b.x = x + b.w / 2; b.y = y; x += b.w + 12;
          nodes.push(b); byId.set(b.id, b);
        }
        y += BOX_H + 26;
      }
    }
    if (!this.focusOn && !this.only) for (const n of nodes) { const m = this.manual[n.path]; if (m) { n.x = m.x; n.y = m.y; } }
    this.nodes = nodes; this.byId = byId;
    this.edges = edges.map((e) => ({ a: byId.get(e.from), b: byId.get(e.to), e })).filter((x) => x.a && x.b);
  }

  layoutForce() {
    let paths = this.visiblePaths();
    const kinds = this.edgeKinds;
    const deg = new Map();
    const inSet = new Set(paths);
    const edges = this.activeEdges().filter((e) => inSet.has(e.from) && inSet.has(e.to));
    for (const e of edges) { deg.set(e.from, (deg.get(e.from) || 0) + 1); deg.set(e.to, (deg.get(e.to) || 0) + 1); }
    if (!this.showIsolated) paths = paths.filter((p) => deg.get(p) || p === this.focusPath || this.selected.has(p));
    const clusters = [...new Set(paths.map((p) => this.clusterOf(p)))].sort();
    this.clusterIdx = new Map(clusters.map((c, i) => [c, i]));
    const nodes = [], byId = new Map();
    let fresh = 0;
    for (const p of paths) {
      const c = this.clusterOf(p), ci = this.clusterIdx.get(c);
      let s = this.pos.get(p);
      if (!s) {
        const ang = (2 * Math.PI * ci) / Math.max(1, clusters.length), R = 120 + 26 * Math.sqrt(paths.length);
        s = { x: Math.cos(ang) * R + (Math.random() - 0.5) * 80, y: Math.sin(ang) * R + (Math.random() - 0.5) * 80, vx: 0, vy: 0 };
        this.pos.set(p, s); fresh++;
      }
      const d = deg.get(p) || 0;
      const n = { id: p, path: p, name: p, shape: "circle", s, r: 4 + Math.min(18, Math.sqrt(d) * 2.6), deg: d, cluster: c, tag: this.tagOf(p),
        get x() { return this.s.x; }, set x(v) { this.s.x = v; }, get y() { return this.s.y; }, set y(v) { this.s.y = v; } };
      nodes.push(n); byId.set(p, n);
    }
    this.nodes = nodes; this.byId = byId; this.headings = [];
    this.edges = edges.map((e) => ({ a: byId.get(e.from), b: byId.get(e.to), e })).filter((x) => x.a && x.b);
    if (fresh) this.fitAfterSim = true;   // the first settled layout is framed once it settles
    this.reheat(fresh ? 1 : 0.3);
  }

  layoutChanges() {
    const S = this.S, cols = [
      ["created", "Created"], ["modified", "Modified"], ["renamed", "Moved or renamed"], ["deleted", "Deleted"],
      ["affected", "Possibly affected"], ["tests", "Related tests"], ["broken", "Broken imports"]];
    const buckets = Object.fromEntries(cols.map(([k]) => [k, []]));
    for (const r of S.recordData || []) for (const c of r.changes || []) {
      const list = buckets[c.kind];
      if (list && !list.some((x) => x.path === c.path)) list.push({ path: c.path, old: c.old_path, record: r.id });
    }
    const imp = S.impact || { affected: [], tests: [], broken: [] };
    imp.affected.forEach((p) => buckets.affected.push({ path: p }));
    imp.tests.forEach((p) => buckets.tests.push({ path: p }));
    imp.broken.forEach((b, i) => buckets.broken.push({ path: b.path, id: `broken:${i}`, name: `${b.path}:${b.line}`, raw: b.raw, reason: b.reason }));
    const nodes = [], byId = new Map();
    this.headings = [];
    let x = 0;
    for (const [key, title] of cols) {
      const items = buckets[key].filter((it) => this.inOnly(it.path));
      if (!items.length) continue;
      this.headings.push({ x, y: -26, text: `${title} (${items.length})`, big: true });
      let w = 200;
      items.sort((a, b) => a.path.localeCompare(b.path)).forEach((it, i) => {
        const b = this.box(it.path, { id: it.id || `${key}:${it.path}`, name: it.name || it.path, change: key, record: it.record,
          old: it.old, raw: it.raw, reason: it.reason, keep: key !== "deleted" });
        b.ghost = key === "deleted";
        b.w = Math.max(140, Math.min(320, this.measure(b.name) + 30));
        b.x = x + b.w / 2; b.y = i * (BOX_H + 10);
        w = Math.max(w, b.w);
        nodes.push(b); byId.set(b.id, b);
      });
      for (const n of nodes) if (n.change === key) n.x = x + n.w / 2;
      x += w + 60;
    }
    this.nodes = nodes; this.byId = byId; this.edges = [];
  }

  // -------------------------------------------------------------- physics --

  reheat(a) {
    this.alpha = Math.max(this.alpha, a);
    if (!this.simRunning && this.mode === "deps") { this.simRunning = true; requestAnimationFrame(() => this.simStep()); }
  }

  simStep() {
    if (this.mode !== "deps" || this.alpha < 0.015 || !this.visible) {
      this.simRunning = false;
      if (this.fitAfterSim && this.mode === "deps") { this.fitAfterSim = false; this.fit(); }
      this.draw(); return;
    }
    const t0 = performance.now();
    do { this.tick(); } while (performance.now() - t0 < 10 && this.alpha >= 0.015);
    this.paint(); this.paintMini();
    requestAnimationFrame(() => this.simStep());
  }

  tick() {
    const nodes = this.nodes, a = this.alpha, k = -this.charge;
    if (nodes.length <= 300) {
      for (let i = 0; i < nodes.length; i++) for (let j = i + 1; j < nodes.length; j++) {
        const p = nodes[i].s, q = nodes[j].s;
        let dx = q.x - p.x, dy = q.y - p.y, d2 = dx * dx + dy * dy;
        if (d2 > 640000) continue;
        if (d2 < 1) { dx = Math.random() - 0.5; dy = Math.random() - 0.5; d2 = 1; }
        const f = (k * a) / d2;
        p.vx -= dx * f; p.vy -= dy * f; q.vx += dx * f; q.vy += dy * f;
      }
    } else {
      const tree = quadtree(nodes);
      for (const n of nodes) repel(tree, n.s, k * a, 0.81);
    }
    for (const { a: n1, b: n2, e } of this.edges) {
      const p = n1.s, q = n2.s;
      const dx = q.x - p.x, dy = q.y - p.y, d = Math.sqrt(dx * dx + dy * dy) || 1;
      const L = 60 + (n1.r + n2.r) * 1.5;
      const f = ((d - L) / d) * 0.08 * a * (e.kind === "imports" ? 1 : 0.4);
      p.vx += dx * f; p.vy += dy * f; q.vx -= dx * f; q.vy -= dy * f;
    }
    const cent = new Map();
    for (const n of nodes) { const c = cent.get(n.cluster) || { x: 0, y: 0, n: 0 }; c.x += n.s.x; c.y += n.s.y; c.n++; cent.set(n.cluster, c); }
    for (const n of nodes) {
      const c = cent.get(n.cluster);
      n.s.vx += (c.x / c.n - n.s.x) * 0.03 * a - n.s.x * 0.004 * a;
      n.s.vy += (c.y / c.n - n.s.y) * 0.03 * a - n.s.y * 0.004 * a;
      if (n.s.fixed) { n.s.vx = n.s.vy = 0; continue; }
      n.s.vx *= 0.6; n.s.vy *= 0.6;
      n.s.x += n.s.vx; n.s.y += n.s.vy;
    }
    this.alpha *= 0.985;
  }

  // ---------------------------------------------------------------- view --

  async show(opts = {}) {
    this.visible = true;
    this.resize();
    if (opts.mode) this.mode = opts.mode;
    if (opts.records) this.mode = "changes";
    if (opts.path) { this.selected = new Set([opts.path]); this.focusPath = opts.path; }
    if (opts.focus) { this.only = opts.focus; }
    if (opts.isolate !== undefined) { this.only = opts.isolate || null; }
    if (opts.mode === "deps" && opts.path) { this.focusOn = true; }
    this.fitted = false;
    document.querySelectorAll("#map-modes button").forEach((b) => b.classList.toggle("on", b.dataset.mode === this.mode));
    await this.refresh();
    if (opts.path) this.centerOn(this.byId.get(opts.path));
    this.canvas.focus({ preventScroll: true });
  }
  hide() { this.visible = false; }

  setMode(mode) {
    this.mode = mode;
    document.querySelectorAll("#map-modes button").forEach((b) => b.classList.toggle("on", b.dataset.mode === mode));
    this.relayout();
    if (this.focusPath && this.byId.get(this.focusPath)) this.centerOn(this.byId.get(this.focusPath), true);
  }

  resize() {
    const dpr = devicePixelRatio || 1, r = this.canvas.getBoundingClientRect();
    if (!r.width) return;
    this.canvas.width = Math.round(r.width * dpr); this.canvas.height = Math.round(r.height * dpr);
    this.w = r.width; this.h = r.height; this.dpr = dpr;
    this.draw();
  }
  extent(n) { return n.shape === "box" ? [n.w / 2, n.h / 2] : [n.r + 4, n.r + 4]; }
  bounds() {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const n of this.nodes) { const [ex, ey] = this.extent(n); x0 = Math.min(x0, n.x - ex); y0 = Math.min(y0, n.y - ey); x1 = Math.max(x1, n.x + ex); y1 = Math.max(y1, n.y + ey); }
    for (const h of this.headings) { x0 = Math.min(x0, h.x); y0 = Math.min(y0, h.y - 14); }
    return x0 === Infinity ? { x0: -100, y0: -100, x1: 100, y1: 100 } : { x0, y0, x1, y1 };
  }
  fit() {
    if (!this.w) return;
    const b = this.bounds();
    // the key and the minimap sit along the bottom edge: keep the graph above them
    const L = document.getElementById("legend");
    const bottom = Math.max(L && !L.classList.contains("hidden") ? L.offsetHeight : 0, this.mini.offsetHeight || 0) + 20;
    const H = Math.max(200, this.h - bottom);
    let k = Math.min(1.6, Math.max(0.05, Math.min(this.w / (b.x1 - b.x0 + 80), H / (b.y1 - b.y0 + 60))));
    let x = (this.w - (b.x1 + b.x0) * k) / 2, y = (H - (b.y1 + b.y0) * k) / 2;
    if (this.mode !== "deps" && k < 0.45 && this.nodes.length > 80) { k = 0.75; x = this.w / 2 - ((b.x0 + b.x1) / 2) * k; y = 60 - b.y0 * k; }
    this.view = { k, x, y };
    this.draw();
  }
  zoom(f, cx = this.w / 2, cy = this.h / 2) {
    const k = Math.min(4, Math.max(0.03, this.view.k * f)), r = k / this.view.k;
    this.view = { k, x: cx - (cx - this.view.x) * r, y: cy - (cy - this.view.y) * r };
    this.draw();
  }
  centerOn(n, keepZoom) {
    if (!n) return;
    const k = keepZoom ? this.view.k : Math.max(this.view.k, 0.9);
    const target = { k, x: this.w / 2 - n.x * k, y: this.h / 2 - n.y * k };
    const from = { ...this.view }, t0 = performance.now(), dur = matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 280;
    const step = (t) => {
      const u = dur ? Math.min(1, (t - t0) / dur) : 1, e = 1 - Math.pow(1 - u, 3);
      this.view = { k: from.k + (target.k - from.k) * e, x: from.x + (target.x - from.x) * e, y: from.y + (target.y - from.y) * e };
      this.draw();
      if (u < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }
  toWorld(sx, sy) { return { x: (sx - this.view.x) / this.view.k, y: (sy - this.view.y) / this.view.k }; }

  // ---------------------------------------------------------------- draw --

  draw() {
    if (this.raf || this.simRunning) return;
    this.raf = requestAnimationFrame(() => { this.raf = 0; this.paint(); this.paintMini(); });
  }

  related() {
    // Files connected to the selection within the chosen depth (for dimming).
    if (!this.focusPath || !this.dim) return null;
    if (this._relKey !== `${this.focusPath}|${this.depth}|${this.mode}|${[...this.edgeKinds]}`) {
      this._relKey = `${this.focusPath}|${this.depth}|${this.mode}|${[...this.edgeKinds]}`;
      this._rel = new Set(this.neighborhood(this.focusPath, this.depth, this.mode === "files" ? new Set(["imports"]) : this.edgeKinds).keys());
    }
    return this._rel;
  }

  alphaOf(n) {
    let a = 1;
    const st = n.change ? null : (n.ghost ? "deleted" : this.status(n.path));
    if (this.hidden.has(st || "unchanged")) a = 0.15;
    if (this.query && !this.matchSet.has(n.id)) a = Math.min(a, 0.25);
    const rel = this.related();
    if (rel && !rel.has(n.path)) a = Math.min(a, 0.13);
    if (this.hoverCluster && n.cluster !== this.hoverCluster) a = Math.min(a, 0.2);
    return a;
  }

  paint() {
    const g = this.g, v = this.view, dpr = this.dpr || 1;
    if (!this.w) return;
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, this.w, this.h);
    g.setTransform(dpr * v.k, 0, 0, dpr * v.k, dpr * v.x, dpr * v.y);
    const tl = this.toWorld(-60, -60), br = this.toWorld(this.w + 60, this.h + 60);
    const inView = (n) => { const [ex, ey] = this.extent(n); return n.x + ex > tl.x && n.x - ex < br.x && n.y + ey > tl.y && n.y - ey < br.y; };
    const lw = (px) => px / Math.max(v.k, 0.35);
    for (const n of this.nodes) n._a = this.alphaOf(n);

    g.textBaseline = "middle";
    for (const h of this.headings) {
      if (h.y < tl.y - 20 || h.y > br.y + 20) continue;
      g.font = h.big ? "600 14px 'Segoe UI Variable Text','Segoe UI',sans-serif" : "600 12px 'Segoe UI Variable Text','Segoe UI',sans-serif";
      g.fillStyle = h.big ? "#ecebe8" : "#a3a29d";
      g.fillText(h.text, h.x, h.y);
    }
    if (this.mode === "deps" && this.hoverCluster) this.hull(g, this.hoverCluster);

    // edges
    const sel = this.focusPath;
    for (const ed of this.edges) {
      const { a, b, e } = ed;
      if (Math.max(a.x, b.x) < tl.x || Math.min(a.x, b.x) > br.x || Math.max(a.y, b.y) < tl.y || Math.min(a.y, b.y) > br.y) continue;
      const out = sel && a.path === sel, inn = sel && b.path === sel;
      const alpha = Math.min(a._a, b._a);
      g.globalAlpha = out || inn ? 0.95 : alpha * (this.mode === "deps" ? 0.42 : 0.55);
      g.lineWidth = lw(out || inn ? 1.8 : 1);
      const soft = SOFT.has(e.status);
      if (this.mode === "deps") {
        g.strokeStyle = out ? "#f2b544" : inn ? "#6c9cff" : e.kind === "calls" ? "#b493ff" : e.kind === "inherits" ? "#e3e8ef" : this.colorOf(a.cluster);
        g.setLineDash(soft ? [lw(5), lw(4)] : []);
        g.beginPath(); g.moveTo(a.x, a.y); g.lineTo(b.x, b.y); g.stroke();
        if (out || inn || v.k > 0.9) arrowHead(g, a, b, g.strokeStyle, lw(7), b.r + 2);
      } else {
        g.strokeStyle = out ? "#f2b544" : inn ? "#6c9cff" : "#6e6e68";
        g.setLineDash(out || soft ? [lw(5), lw(4)] : []);
        const sx = a.x, sy = a.y + a.h / 2, ex = b.x, ey = b.y - b.h / 2;
        const my = (sy + ey) / 2;
        g.beginPath(); g.moveTo(sx, sy);
        if (ey > sy) g.bezierCurveTo(sx, my, ex, my, ex, ey);
        else g.bezierCurveTo(sx, sy + 60, ex, ey - 60, ex, ey);
        g.stroke();
        arrowHead(g, { x: ex, y: ey - 8 }, { x: ex, y: ey }, g.strokeStyle, lw(6), 0);
      }
    }
    g.setLineDash([]);

    // nodes
    const showLabels = this.labels;
    for (const n of this.nodes) {
      if (!inView(n)) continue;
      g.globalAlpha = n._a;
      if (n.shape === "box") this.drawBox(g, n, lw);
      else this.drawCircle(g, n, lw, showLabels);
    }
    g.globalAlpha = 1;

    if (this.drag && this.drag.moved && this.dropDir !== undefined && this.dropDir !== null) {
      const w = this.toWorld(this.drag.sx, this.drag.sy);
      g.font = FONT;
      const label = `Move to ${this.dropDir || "project root"}`;
      g.fillStyle = "rgba(38,38,36,.96)"; roundRect(g, w.x + 14, w.y - 12, (this.measure(label) + 20) / v.k * v.k, 24, 6); g.fill();
      g.fillStyle = "#4fd1e0"; g.fillText(label, w.x + 24, w.y);
    }
  }

  drawBox(g, n, lw) {
    const st = n.change ? { created: "created", modified: "modified", renamed: "created", deleted: "deleted", affected: "attention", broken: "deleted" }[n.change] || null
      : n.ghost ? "deleted" : this.status(n.path);
    const selected = this.selected.has(n.path) && !n.change || (n.change && this.selected.has(n.id));
    const x = n.x - n.w / 2, y = n.y - n.h / 2;
    roundRect(g, x, y, n.w, n.h, 6);
    g.fillStyle = selected ? "#242a36" : "#1d1d1c"; g.fill();
    const tagC = TAG_COLOR[n.tag] || TAG_COLOR.file;
    g.strokeStyle = selected ? "#6c9cff" : st ? STATUS_COLOR[st] : this.matchSet.has(n.id) ? "#4fd1e0" : tagC;
    g.lineWidth = lw(selected ? 2.2 : st ? 1.6 : 1.1);
    if (n.ghost || n.change === "broken") g.setLineDash([lw(4), lw(3)]);
    g.stroke(); g.setLineDash([]);
    if (selected) { g.save(); g.shadowColor = "rgba(108,156,255,.45)"; g.shadowBlur = 12; g.stroke(); g.restore(); }
    // tag stripe and status dot
    g.fillStyle = tagC; g.fillRect(x + 6, n.y - 5, 2.5, 10);
    if (st) { g.beginPath(); g.arc(x + n.w - 9, n.y, 3.2, 0, Math.PI * 2); g.fillStyle = STATUS_COLOR[st]; g.fill(); }
    if (this.view.k < 0.3 && !selected) return;
    g.font = FONT; g.fillStyle = n.ghost ? "#ff9aa2" : "#e6e5e1";
    let text = n.name;
    if (this.measure(text) > n.w - 32) { while (text.length > 2 && this.measure(text + "…") > n.w - 32) text = text.slice(0, -1); text += "…"; }
    g.font = FONT; g.fillStyle = n.ghost ? "#ff9aa2" : "#e6e5e1";
    g.fillText(text, x + 14, n.y + 0.5);
    if (n.ghost) g.fillRect(x + 14, n.y + 1, Math.min(this.measure(text), n.w - 30), lw(1));
  }

  drawCircle(g, n, lw, showLabels) {
    const st = this.status(n.path);
    const selected = this.selected.has(n.path);
    g.beginPath(); g.arc(n.x, n.y, n.r, 0, Math.PI * 2);
    g.fillStyle = this.colorOf(n.cluster); g.fill();
    if (st || selected || this.matchSet.has(n.id) || n === this.hover) {
      g.beginPath(); g.arc(n.x, n.y, n.r + lw(3.5), 0, Math.PI * 2);
      g.strokeStyle = selected ? "#ffffff" : st ? STATUS_COLOR[st] : "#4fd1e0";
      g.lineWidth = lw(selected ? 2.4 : 2); g.stroke();
    }
    const big = n.r >= 10 || selected || n === this.hover || (this.focusPath && this.related()?.has(n.path));
    if (!showLabels || (!big && this.view.k < 0.75)) return;
    g.font = `${n.r >= 12 ? 12 : 11}px 'Segoe UI Variable Text','Segoe UI',sans-serif`;
    g.fillStyle = "#d8d7d2";
    g.fillText(this.view.k < 1.1 ? basename(n.path) : n.path, n.x + n.r + 4, n.y - n.r * 0.4);
  }

  hull(g, cluster) {
    const pts = this.nodes.filter((n) => n.cluster === cluster).map((n) => [n.x, n.y]);
    if (pts.length < 1) return;
    const h = convexHull(pts);
    g.save();
    g.fillStyle = this.colorOf(cluster) + "22"; g.strokeStyle = this.colorOf(cluster) + "88";
    g.lineWidth = 2 / this.view.k; g.lineJoin = "round";
    g.beginPath();
    if (h.length < 3) { const [x, y] = h[0]; g.arc(x, y, 30, 0, Math.PI * 2); }
    else { const c = h.reduce((a, p) => [a[0] + p[0] / h.length, a[1] + p[1] / h.length], [0, 0]);
      h.forEach(([x, y], i) => { const dx = x - c[0], dy = y - c[1], d = Math.hypot(dx, dy) || 1, px = x + dx / d * 24, py = y + dy / d * 24; i ? g.lineTo(px, py) : g.moveTo(px, py); });
      g.closePath(); }
    g.fill(); g.stroke(); g.restore();
  }

  paintMini() {
    const m = this.mini, g = m.getContext("2d");
    g.clearRect(0, 0, m.width, m.height);
    if (!this.nodes.length) return;
    const b = this.bounds();
    const s = Math.min((m.width - 12) / (b.x1 - b.x0 || 1), (m.height - 12) / (b.y1 - b.y0 || 1));
    const ox = 6 - b.x0 * s, oy = 6 - b.y0 * s;
    this.miniT = { s, ox, oy };
    for (const n of this.nodes) {
      const st = n.ghost ? "deleted" : this.status(n.path);
      g.fillStyle = st ? STATUS_COLOR[st] : this.mode === "deps" ? this.colorOf(n.cluster) : "#55554f";
      const sz = st ? 2.6 : 1.6;
      g.fillRect(n.x * s + ox - sz / 2, n.y * s + oy - sz / 2, sz, sz);
    }
    const tl = this.toWorld(0, 0), br = this.toWorld(this.w, this.h);
    if (tl.x <= b.x0 && tl.y <= b.y0 && br.x >= b.x1 && br.y >= b.y1) return;   // everything is on screen
    const rx = Math.max(0, tl.x * s + ox), ry = Math.max(0, tl.y * s + oy);
    g.strokeStyle = "#4fd1e0"; g.lineWidth = 1;
    g.strokeRect(rx + 0.5, ry + 0.5, Math.min(m.width - 1, br.x * s + ox) - rx, Math.min(m.height - 1, br.y * s + oy) - ry);
  }

  hit(sx, sy) {
    const p = this.toWorld(sx, sy), tol = 4 / this.view.k;
    for (let i = this.nodes.length - 1; i >= 0; i--) {
      const n = this.nodes[i];
      if (n.shape === "box") { if (Math.abs(p.x - n.x) <= n.w / 2 + tol && Math.abs(p.y - n.y) <= n.h / 2 + tol) return n; }
      else if (Math.hypot(p.x - n.x, p.y - n.y) <= n.r + tol + 2) return n;
    }
    return null;
  }

  // ------------------------------------------------------------ selection --

  select(path, additive) {
    if (path == null) { this.selected.clear(); this.focusPath = null; }
    else if (additive) { this.selected.has(path) ? this.selected.delete(path) : this.selected.add(path); this.focusPath = path; }
    else { this.selected = new Set([path]); this.focusPath = path; }
    if (this.focusOn && this.mode !== "changes") this.relayout(true);
    this.renderDetails(); this.renderTree(true); this.draw();
  }

  // ---------------------------------------------------------------- events --

  bind() {
    const c = this.canvas;
    c.addEventListener("wheel", (e) => {
      e.preventDefault();
      const r = c.getBoundingClientRect();
      if (e.ctrlKey || !e.shiftKey) this.zoom(Math.exp(-e.deltaY * 0.0015), e.clientX - r.left, e.clientY - r.top);
      else { this.view.x -= e.deltaY; this.draw(); }
    }, { passive: false });
    c.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      const r = c.getBoundingClientRect(), sx = e.clientX - r.left, sy = e.clientY - r.top;
      const n = this.hit(sx, sy);
      c.focus({ preventScroll: true });
      if (n) {
        const paths = n.change || n.ghost ? [] : (this.selected.has(n.path) && this.selected.size > 1 ? [...this.selected] : [n.path]);
        this.drag = { node: n, x0: sx, y0: sy, sx, sy, nx: n.x, ny: n.y, moved: false, paths };
      } else this.pan = { x0: e.clientX, y0: e.clientY, vx: this.view.x, vy: this.view.y, moved: false };
    });
    addEventListener("mousemove", (e) => {
      if (!this.visible) return;
      const r = c.getBoundingClientRect(), sx = e.clientX - r.left, sy = e.clientY - r.top;
      if (this.pan) {
        this.view.x = this.pan.vx + e.clientX - this.pan.x0; this.view.y = this.pan.vy + e.clientY - this.pan.y0;
        if (Math.abs(e.clientX - this.pan.x0) + Math.abs(e.clientY - this.pan.y0) > 3) this.pan.moved = true;
        c.classList.add("panning"); this.draw(); return;
      }
      if (this.drag) {
        const d = this.drag;
        d.sx = sx; d.sy = sy;
        if (!d.moved && Math.hypot(sx - d.x0, sy - d.y0) > 5) d.moved = true;
        if (!d.moved) return;
        const n = d.node;
        if (this.mode !== "changes") {
          n.x = d.nx + (sx - d.x0) / this.view.k; n.y = d.ny + (sy - d.y0) / this.view.k;
          if (n.s) { n.s.fixed = true; this.reheat(0.25); }
        }
        // Over the folder panel? Then this drop moves the file on disk.
        const over = document.elementFromPoint(e.clientX, e.clientY)?.closest?.(".mt-dir");
        this.treeEl.querySelectorAll(".drop").forEach((x) => x.classList.remove("drop"));
        this.dropDir = over && d.paths.length && this.validDrop(d.paths, over.dataset.path) ? over.dataset.path : null;
        if (this.dropDir !== null) over.classList.add("drop");
        c.classList.toggle("dragging", this.dropDir !== null);
        this.draw();
        return;
      }
      if (e.target !== c) return;
      const n = this.hit(sx, sy);
      if (n !== this.hover) { this.hover = n; c.style.cursor = n ? "pointer" : ""; c.title = n ? (n.path || n.name) : ""; this.draw(); }
    });
    addEventListener("mouseup", async (e) => {
      c.classList.remove("panning", "dragging");
      if (this.pan) { const moved = this.pan.moved; this.pan = null; if (!moved && e.target === c) this.select(null); return; }
      const d = this.drag;
      if (!d) return;
      this.drag = null;
      this.treeEl.querySelectorAll(".drop").forEach((x) => x.classList.remove("drop"));
      if (d.node.s) d.node.s.fixed = false;
      if (!d.moved) return this.click(d.node, e);
      const dest = this.dropDir;
      this.dropDir = null;
      if (dest !== null && dest !== undefined) {
        d.node.x = d.nx; d.node.y = d.ny;
        this.draw();
        await this.ctx.ops.move(d.paths, dest);
        return;
      }
      if (this.mode === "files" && !this.focusOn && !this.only) { this.manual[d.node.path] = { x: d.node.x, y: d.node.y }; this.saveLayout(); }
      this.draw();
    });
    c.addEventListener("dblclick", (e) => {
      const r = c.getBoundingClientRect();
      const n = this.hit(e.clientX - r.left, e.clientY - r.top);
      if (n && n.path && !n.ghost && this.mode !== "changes") { this.focusPath = n.path; this.selected = new Set([n.path]); this.setFocus(true); }
    });
    c.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      const r = c.getBoundingClientRect();
      const n = this.hit(e.clientX - r.left, e.clientY - r.top);
      if (!n) return menu(e.clientX, e.clientY, [{ label: "Fit to screen", run: () => this.fit() },
        { label: "New folder at the project root", run: () => this.ctx.ops.mkdir("") }]);
      if (!this.selected.has(n.path)) this.select(n.path);
      menu(e.clientX, e.clientY, this.fileMenu(n.path, n));
    });
    c.addEventListener("keydown", (e) => this.key(e));
    const jump = (e) => {
      if (!this.miniT) return;
      const r = this.mini.getBoundingClientRect(), { s, ox, oy } = this.miniT;
      const wx = (e.clientX - r.left - ox) / s, wy = (e.clientY - r.top - oy) / s;
      this.view.x = this.w / 2 - wx * this.view.k; this.view.y = this.h / 2 - wy * this.view.k; this.draw();
    };
    this.mini.addEventListener("mousedown", (e) => { jump(e); const mv = (ev) => jump(ev); addEventListener("mousemove", mv); addEventListener("mouseup", () => removeEventListener("mousemove", mv), { once: true }); });

    const $ = (id) => document.getElementById(id);
    $("map-back").onclick = () => this.ctx.closeMap();
    document.querySelectorAll("#map-modes button").forEach((b) => b.addEventListener("click", () => this.setMode(b.dataset.mode)));
    $("map-undo").onclick = () => this.ctx.ops.undo();
    $("map-redo").onclick = () => this.ctx.ops.redo();
    $("map-fit").onclick = () => this.fit();
    $("map-zoom-in").onclick = () => this.zoom(1.25);
    $("map-zoom-out").onclick = () => this.zoom(0.8);
    $("map-reset").onclick = () => this.reset();
    $("map-focus").onclick = () => this.setFocus(!this.focusOn);
    $("map-dim").onclick = () => { this.dim = !this.dim; if (this.dim && !this.focusPath) toast("Select a file: everything not connected to it fades."); this.updateToolbar(); this.draw(); };
    document.querySelectorAll("#map-depth button").forEach((b) => b.addEventListener("click", () => { this.depth = Number(b.dataset.depth); this._relKey = null; this.updateToolbar(); if (this.focusOn) this.relayout(); else this.draw(); }));
    $("map-only-clear").onclick = () => this.setOnly(null);
    $("map-labels").onclick = () => { this.labels = !this.labels; this.updateToolbar(); this.draw(); };
    $("map-history-btn").onclick = () => { $("map-history").classList.toggle("hidden"); this.updateToolbar(); this.renderHistory(); };
    const search = $("map-search");
    search.addEventListener("input", () => this.search(search.value));
    search.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); this.nextMatch(e.shiftKey ? -1 : 1); }
      if (e.key === "Escape") { search.value = ""; this.search(""); this.canvas.focus({ preventScroll: true }); }
    });
    this.bindTree();
  }

  updateToolbar() {
    const $ = (id) => document.getElementById(id);
    $("map-focus").classList.toggle("on", this.focusOn);
    $("map-focus").textContent = this.focusOn ? "Focus on" : "Focus";
    $("map-dim").classList.toggle("on", this.dim);
    $("map-labels").classList.toggle("on", this.labels);
    $("map-history-btn").classList.toggle("on", !$("map-history").classList.contains("hidden"));
    document.querySelectorAll("#map-depth button").forEach((b) => b.classList.toggle("on", Number(b.dataset.depth) === this.depth));
    $("map-only").classList.toggle("hidden", !this.only);
    $("map-only-name").textContent = this.only ? `Only: ${this.only}` : "";
    const hint = $("map-hint");
    let text = "";
    if (this.mode === "changes" && !this.nodes.length) text = "No changes in the selected history. Use History to choose tasks.";
    else if (this.focusOn && this.focusPath) text = `${basename(this.focusPath)} and files within ${this.depth} import step${this.depth > 1 ? "s" : ""}`;
    else if (this.mode === "deps" && !this.showIsolated) text = "";
    hint.textContent = text; hint.classList.toggle("hidden", !text);
  }

  setFocus(on) {
    if (on && !this.focusPath) { toast("Select a file first, then turn on Focus (or double-click a file)."); return; }
    this.focusOn = on;
    this.fitted = false;
    this.relayout();
    if (this.focusPath) this.centerOn(this.byId.get(this.focusPath), true);
  }
  setOnly(path) {
    this.only = path;
    this.clusterIdx = null;
    this.fitted = false;
    this.relayout();
  }

  validDrop(paths, dest) {
    return dest !== undefined && paths.length > 0 && paths.every((p) => p !== dest && !dest.startsWith(p + "/") && parentOf(p) !== dest);
  }

  saveLayout() {
    clearTimeout(this.layoutTimer);
    this.layoutTimer = setTimeout(() => this.ctx.api("/api/layout", { layout: { files: this.manual } }), 500);
  }

  click(n, e) {
    if (n.change) { this.selected = new Set([n.id]); this.focusPath = n.change === "broken" ? null : n.path; this.renderDetails(n); this.draw(); return; }
    this.select(n.path, e.ctrlKey || e.metaKey);
    if (this.mode === "deps") this.centerOn(n, true);
  }

  fileMenu(path, n) {
    const ops = this.ctx.ops;
    const ghost = n ? n.ghost : !this.S.byPath.has(path);
    if (ghost) {
      const rec = n?.record || this.S.statuses?.[path]?.task;
      return [{ label: "Show what was deleted", run: () => rec && this.ctx.showDiff(rec, path) }];
    }
    const sel = [...this.selected].filter((p) => this.S.byPath.has(p));
    return [
      { label: "Preview", run: () => { this.ctx.closeMap(); this.ctx.previewFile(path); } },
      { label: "Focus on this file", run: () => { this.select(path); this.setFocus(true); } },
      { label: "Mention in chat", run: () => this.ctx.mention(path) },
      { label: `Only ${parentOf(path) || "the project root"}`, run: () => this.setOnly(parentOf(path) || null) },
      "-",
      { label: "Rename", run: () => ops.rename(path) },
      { label: sel.length > 1 ? `Delete ${sel.length} files` : "Delete", danger: true, run: () => ops.remove(sel.length > 1 ? sel : [path]) },
      "-",
      { label: "Copy path", run: () => navigator.clipboard.writeText(path) },
    ];
  }

  reset() {
    this.manual = {}; this.saveLayout();
    this.only = null; this.focusOn = false; this.dim = false; this.hidden.clear(); this.hoverCluster = null;
    this.pos = new Map(); this.clusterIdx = null; this.fitted = false;
    this.relayout();
  }

  key(e) {
    const ops = this.ctx.ops;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") { e.preventDefault(); return ops.undo(); }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "y") { e.preventDefault(); return ops.redo(); }
    if (e.key === "Escape") {
      e.stopPropagation();
      if (this.focusOn) return this.setFocus(false);
      if (this.selected.size) return this.select(null);
      return this.ctx.closeMap();
    }
    if (e.key === "f" || e.key === "F") return this.fit();
    if (e.key === "+" || e.key === "=") return this.zoom(1.25);
    if (e.key === "-") return this.zoom(0.8);
    if (e.key === "/") { e.preventDefault(); return document.getElementById("map-search").focus(); }
    if (e.key.startsWith("Arrow")) {
      e.preventDefault();
      this.view.x += e.key === "ArrowLeft" ? 60 : e.key === "ArrowRight" ? -60 : 0;
      this.view.y += e.key === "ArrowUp" ? 60 : e.key === "ArrowDown" ? -60 : 0;
      return this.draw();
    }
    const sel = [...this.selected].filter((p) => this.S.byPath.has(p));
    if (e.key === "Delete" && sel.length) return ops.remove(sel);
    if (e.key === "F2" && this.focusPath && this.S.byPath.has(this.focusPath)) { e.preventDefault(); return ops.rename(this.focusPath); }
    if (e.key === "Enter" && this.focusPath) return this.setFocus(!this.focusOn);
  }

  search(q) {
    this.query = q.trim().toLowerCase();
    this.matches = this.query ? this.nodes.filter((n) => (n.path || n.name || "").toLowerCase().includes(this.query)).map((n) => n.id) : [];
    this.matchSet = new Set(this.matches);
    this.matchIdx = -1;
    if (this.matches.length) this.nextMatch(1);
    else { this.draw(); if (this.query) toast(`No file shown here matches "${q}".`, { ms: 2500 }); }
  }
  nextMatch(d) {
    if (!this.matches.length) return;
    this.matchIdx = (this.matchIdx + d + this.matches.length) % this.matches.length;
    const n = this.byId.get(this.matches[this.matchIdx]);
    this.centerOn(n);
    if (n && n.path) this.select(n.path);
  }

  // ---------------------------------------------------------- folder panel --

  bindTree() {
    const T = this.treeEl;
    T.addEventListener("click", (e) => {
      const only = e.target.closest(".only");
      const dir = e.target.closest(".mt-dir"), file = e.target.closest(".mt-file");
      if (only) { e.stopPropagation(); const p = only.closest(".mt-dir").dataset.path; return this.setOnly(this.only === p ? null : p); }
      if (dir) { const p = dir.dataset.path; this.treeClosed.has(p) ? this.treeClosed.delete(p) : this.treeClosed.add(p); return this.renderTree(); }
      if (file) {
        const p = file.dataset.path;
        this.select(p, e.ctrlKey || e.metaKey);
        const n = this.byId.get(p);
        if (n) this.centerOn(n, true);
        else if (this.mode !== "changes") toast(this.mode === "deps" && !this.gnodes.has(p) ? `${basename(p)} is not in the repository index, so it has no dependency data.`
          : `${basename(p)} is hidden by the current filter or focus.`, { ms: 3500 });
      }
    });
    T.addEventListener("contextmenu", (e) => {
      const dir = e.target.closest(".mt-dir"), file = e.target.closest(".mt-file");
      if (!dir && !file) return;
      e.preventDefault();
      if (file) { if (!this.selected.has(file.dataset.path)) this.select(file.dataset.path); return menu(e.clientX, e.clientY, this.fileMenu(file.dataset.path)); }
      const p = dir.dataset.path, ops = this.ctx.ops;
      menu(e.clientX, e.clientY, [
        { label: this.only === p ? "Show all folders" : "Show only this folder", run: () => this.setOnly(this.only === p ? null : p) },
        { label: "New folder inside", run: () => ops.mkdir(p) },
        ...(p ? ["-", { label: "Rename folder", run: () => ops.rename(p) }, { label: "Delete folder", danger: true, run: () => ops.remove([p]) }] : []),
      ]);
    });
    T.addEventListener("dragstart", (e) => {
      const row = e.target.closest(".mt-file, .mt-dir");
      if (!row || row.classList.contains("ghost") || row.dataset.path === "") return;
      const p = row.dataset.path;
      const paths = row.classList.contains("mt-file") && this.selected.has(p) ? [...this.selected].filter((x) => this.S.byPath.has(x)) : [p];
      e.dataTransfer.setData("application/x-jarvis-paths", JSON.stringify(paths));
      e.dataTransfer.setData("application/x-jarvis-path", p);
      e.dataTransfer.effectAllowed = "move";
    });
    T.addEventListener("dragover", (e) => {
      if (!e.dataTransfer.types.includes("application/x-jarvis-paths")) return;
      const row = e.target.closest(".mt-dir");
      T.querySelectorAll(".drop").forEach((r) => r.classList.remove("drop"));
      if (row) { e.preventDefault(); row.classList.add("drop"); }
    });
    T.addEventListener("drop", async (e) => {
      const raw = e.dataTransfer.getData("application/x-jarvis-paths");
      T.querySelectorAll(".drop").forEach((r) => r.classList.remove("drop"));
      const row = e.target.closest(".mt-dir");
      if (!raw || !row) return;
      e.preventDefault();
      const paths = JSON.parse(raw);
      if (!this.validDrop(paths, row.dataset.path)) return toast("That is already where it lives, or a folder cannot move into itself.");
      await this.ctx.ops.move(paths, row.dataset.path);
    });
  }

  renderTree(keepScroll) {
    const T = this.treeEl, S = this.S;
    if (!S.byPath || !S.kids) return;
    const scroll = T.scrollTop;
    const dirs = new Map();
    const add = (p) => { const d = parentOf(p); if (!dirs.has(d)) dirs.set(d, []); dirs.get(d).push(p); };
    for (const n of S.byPath.values()) if (n.type === "file") add(n.path);
    for (const p of this.ghostPaths()) add(p);
    for (const n of S.byPath.values()) if (n.type === "dir" && n.path && !dirs.has(n.path)) dirs.set(n.path, []);
    if (!this.treeClosed) {
      const total = [...dirs.values()].reduce((a, l) => a + l.length, 0);
      this.treeClosed = new Set(total > 250 ? [...dirs.keys()].filter((d) => !Object.keys(S.statuses || {}).some((p) => parentOf(p) === d)) : []);
      for (const n of S.byPath.values()) if (n.ignored) this.treeClosed.add(n.path);
    }
    const frag = document.createDocumentFragment();
    for (const d of [...dirs.keys()].sort((a, b) => a.localeCompare(b))) {
      const node = S.byPath.get(d);
      const files = dirs.get(d).sort((a, b) => basename(a).localeCompare(basename(b)));
      const closed = this.treeClosed.has(d);
      const color = this.mode === "deps" ? this.colorOf(this.clusterOf(d ? d + "/x" : "x")) : "transparent";
      const changed = files.filter((p) => this.status(p)).length;
      frag.append(el("div", { class: "mt-dir", "data-path": d, draggable: d ? "true" : null, title: d || S.tree?.name },
        el("span", { class: "tw", text: closed ? "▸" : "▾" }),
        el("span", { class: "bar", style: `background:${color}` }),
        el("span", { class: "nm", text: d ? d : `${S.tree?.name || "project"} (root)` }),
        node?.ignored ? el("span", { class: "muted", text: "not indexed", style: "font-size:11px" }) : el("span", { class: "muted", style: "font-size:11px", text: changed ? `${changed} changed` : files.length ? String(files.length) : "" }),
        el("button", { class: "only" + (this.only === d ? " on" : ""), text: "Only", title: "Show only this folder in the map" })));
      if (closed) continue;
      for (const p of files) {
        const st = this.status(p), tag = this.tagOf(p), ghost = !S.byPath.has(p);
        frag.append(el("div", { class: "mt-file" + (this.selected.has(p) ? " sel" : "") + (ghost ? " ghost" : ""), "data-path": p, draggable: ghost ? null : "true", title: p },
          st ? el("span", { class: "dot st", style: `background:${STATUS_COLOR[st]}`, title: st }) : el("span", { class: "dot", style: "background:transparent" }),
          el("span", { class: "nm", text: basename(p) }),
          el("span", { class: "tag", style: `color:${TAG_COLOR[tag]};border-color:${TAG_COLOR[tag]}55`, text: (TAG_NAME[tag] || tag).toUpperCase() === "ENTRY POINT" ? "ENTRY" : (TAG_NAME[tag] || tag).toUpperCase() })));
      }
    }
    T.innerHTML = "";
    T.append(frag);
    if (keepScroll) T.scrollTop = scroll;
  }

  // ---------------------------------------------------------------- legend --

  renderLegend() {
    const L = document.getElementById("legend");
    L.innerHTML = "";
    for (const [k, label] of [["created", "Created"], ["modified", "Modified"], ["deleted", "Deleted"], ["attention", "May be affected"], ["unchanged", "Unchanged"]]) {
      L.append(el("div", { class: "r" + (this.hidden.has(k) ? " off" : ""), title: "Click to fade or restore", onclick: () => {
        this.hidden.has(k) ? this.hidden.delete(k) : this.hidden.add(k); this.renderLegend(); this.draw(); } },
      el("span", { class: "dot", style: `background:${STATUS_COLOR[k]}` }), label));
    }
    const E = el("div", { class: "edges", style: "border-top:1px solid var(--line-soft);margin-top:6px;padding-top:6px" });
    const line = (color, dash, label) => E.append(el("div", { class: "r", html:
      `<svg width="26" height="8"><line x1="1" y1="4" x2="25" y2="4" stroke="${color}" stroke-width="2" ${dash ? `stroke-dasharray="${dash}"` : ""}/></svg>${label}` }));
    line("#8d8d86", "", "import, verified");
    line("#8d8d86", "5,4", "import, not verified");
    line("#f2b544", "5,4", "selected file imports");
    line("#6c9cff", "", "imports the selected file");
    if (this.mode === "deps") { line("#b493ff", "", "calls"); line("#e3e8ef", "", "inherits"); }
    L.append(E);
  }

  // --------------------------------------------------------------- history --

  renderHistory() {
    const H = document.getElementById("map-history");
    if (H.classList.contains("hidden")) return;
    H.innerHTML = "";
    const sel = new Set(this.S.selectedRecords || []);
    H.append(el("div", { class: "h", style: "cursor:default" }, el("strong", { text: "Show changes from" }), el("span", { class: "spacer" }),
      el("a", { style: "color:var(--blue);cursor:pointer", text: "Latest task", onclick: () => this.ctx.setRecords(null) })));
    const hist = this.S.history || [];
    if (!hist.length) H.append(el("div", { class: "empty", text: "Nothing recorded yet." }));
    hist.slice(0, 150).forEach((h, i) => {
      const cb = el("input", { type: "checkbox", "aria-label": h.request });
      cb.checked = sel.has(h.id);
      cb.addEventListener("click", (e) => e.stopPropagation());
      cb.addEventListener("change", () => { const next = new Set(this.S.selectedRecords || []); cb.checked ? next.add(h.id) : next.delete(h.id); this.ctx.setRecords([...next]); });
      H.append(el("div", { class: "h" + (sel.has(h.id) ? " on" : ""), onclick: () => this.ctx.setRecords([h.id]) },
        cb, el("span", { class: "lbl", text: h.source }), el("span", { class: "rq", text: h.request || "", title: h.request }),
        el("small", { text: `${h.count} · ${timeAgo(h.ended || h.started)}` }),
        el("a", { style: "color:var(--blue);cursor:pointer;font-size:11.5px", text: "since", title: "Compare the project now with how it was before this change",
          onclick: (e) => { e.stopPropagation(); this.ctx.setRecords(hist.slice(0, i + 1).map((x) => x.id)); } })));
    });
  }

  // --------------------------------------------------------------- details --

  async renderDetails(node) {
    const D = this.details, S = this.S;
    const token = (this._detailToken = (this._detailToken || 0) + 1);
    D.innerHTML = "";
    if (node && node.change === "broken") {
      D.append(el("div", { class: "dh" }, el("b", { text: "Import that does not resolve" })), el("div", { class: "path", text: node.name }),
        el("div", { class: "section" }, el("div", { class: "mono", text: node.raw }), el("div", { class: "n", text: node.reason })),
        el("div", { class: "actions" }, el("button", { class: "btn", text: "Preview file", onclick: () => { this.ctx.closeMap(); this.ctx.previewFile(node.path); } }),
          el("button", { class: "btn", text: "All unresolved imports", onclick: () => this.ctx.ops.showUnresolved() })));
      return;
    }
    const path = node ? node.path : this.focusPath;
    if (!path) return this.overview(D);
    const gn = this.gnodes?.get(path), tn = S.byPath.get(path), st = S.statuses?.[path];
    const outs = (this.outE?.get(path) || []), ins = (this.inE?.get(path) || []);
    const imports = outs.filter((e) => e.kind === "imports"), usedBy = ins.filter((e) => e.kind === "imports");
    D.append(el("div", { class: "dh" }, el("b", { text: basename(path) }), el("span", { class: "spacer" }),
      el("button", { class: "btn quiet", text: "Copy path", onclick: () => { navigator.clipboard.writeText(path); toast("Path copied."); } })));
    D.append(el("div", { class: "path", text: path }));
    const kr = el("div", { class: "kindrow" });
    const tag = this.tagOf(path);
    kr.append(el("span", { class: "lbl", style: `color:${TAG_COLOR[tag]};border-color:${TAG_COLOR[tag]}66`, text: TAG_NAME[tag] || tag }));
    if (gn) kr.append(el("span", { class: "lbl", text: `${gn.language} · ${gn.precision}` }));
    if (!tn) kr.append(el("span", { class: "lbl missing", text: "deleted" }));
    if (st) kr.append(el("span", { class: "lbl", style: `color:${STATUS_COLOR[st.status]};border-color:${STATUS_COLOR[st.status]}66`,
      text: { created: "created", modified: "modified", deleted: "deleted", attention: "may be affected" }[st.status] + (st.moved_from ? ` (from ${st.moved_from})` : "") }));
    D.append(kr);
    const stat = (label, value) => el("div", { class: "stat" }, el("small", { text: label }), el("b", { text: value }));
    D.append(el("div", { class: "stats" },
      stat("Size", tn?.size != null ? fmtSize(tn.size) : gn ? fmtSize(gn.size) : "–"), stat("Lines", gn?.lines ? String(gn.lines) : "–"),
      stat("Imports", gn ? String(imports.length) : "–"), stat("Used by", gn ? String(usedBy.length) : "–")));
    const acts = el("div", { class: "actions" });
    const btn = (label, fn, cls = "") => acts.append(el("button", { class: "btn " + cls, text: label, onclick: fn }));
    if (tn) {
      btn(this.focusOn && this.focusPath === path ? "Unfocus" : "Focus", () => { this.select(path); this.setFocus(!(this.focusOn && this.focusPath === path)); });
      btn("Mention in chat", () => this.ctx.mention(path));
      btn("Open in workspace", () => { this.ctx.closeMap(); this.ctx.previewFile(path); });
    }
    if (st && st.task && st.status !== "attention") btn("Show diff", () => this.ctx.showDiff(st.task, path));
    if (tn) { btn("Rename", () => this.ctx.ops.rename(path)); btn("Delete", () => this.ctx.ops.remove([path]), "danger"); }
    D.append(acts);
    if (this.selected.size > 1) D.append(el("div", { class: "section" }, el("div", { class: "n", text: `${this.selected.size} files selected. Drag them onto a folder in the left panel to move them together.` })));

    const list = (title, items, render, empty) => {
      const s = el("div", { class: "section" }, el("div", { class: "t", text: `${title}` }));
      if (!items.length) s.append(el("div", { class: "n", text: empty }));
      items.slice(0, 80).forEach((it) => s.append(render(it)));
      if (items.length > 80) s.append(el("div", { class: "n", text: `and ${items.length - 80} more` }));
      D.append(s);
    };
    const go = (p) => { this.select(p); const n = this.byId.get(p); if (n) this.centerOn(n, true); };
    if (gn) {
      list("Dependencies", imports, (e) => el("div", { class: "item", onclick: () => go(e.to) },
        el("span", { class: "lbl " + labelClass(e.status), text: shortStatus(e.status) }), el("span", { text: e.to })), "Imports no other file of this project.");
      list("Used by", usedBy, (e) => el("div", { class: "item", onclick: () => go(e.from) },
        el("span", { class: "lbl " + labelClass(e.status), text: shortStatus(e.status) }), el("span", { text: e.from })), "No file of this project imports it.");
      const miss = this.missingBy.get(path) || [];
      if (miss.length) list("Imports that do not resolve", miss, (m) => el("div", { class: "item", style: "cursor:default" },
        el("span", { class: "lbl missing", text: "missing" }), el("span", { text: `${m.raw}  :${m.line}` })), "");
    } else if (tn) {
      D.append(el("div", { class: "section" }, el("div", { class: "n", text: "Not in the repository index (binary, ignored, secret-looking or too large), so it has no dependency data." })));
    }
    // symbols and tests come from the index on demand
    if (gn && gn.precision !== "text") {
      let info = this.info.get(path);
      if (!info) { const r = await this.ctx.api(`/api/deps?path=${encodeURIComponent(path)}`); info = r.ok === false ? null : r; this.info.set(path, info); }
      if (token !== this._detailToken) return;
      if (info) {
        list("Tests", info.tests || [], (t) => el("div", { class: "item", onclick: () => go(t.path) },
          el("span", { class: "lbl " + t.confidence, text: t.confidence }), el("span", { text: t.path })), "No related tests found.");
        const syms = (info.details?.symbols || []);
        if (syms.length) list("Defines", syms, (s) => el("div", { class: "item", style: "cursor:default" },
          el("span", { class: "lbl", text: s.kind }), el("span", { text: `${s.name}  :${s.line}` })), "");
      }
    }
    if (tn && !tn.ignored) {
      const res = await this.ctx.api(`/api/file?path=${encodeURIComponent(path)}`);
      if (token !== this._detailToken) return;
      if (res.ok && !res.binary) {
        const lines = res.text.split("\n").slice(0, 160).join("\n");
        D.append(el("div", { class: "section", style: "display:flex;align-items:center" }, el("div", { class: "t", text: "Preview" }), el("span", { class: "spacer" }),
          el("button", { class: "btn quiet", text: "Copy", onclick: () => { navigator.clipboard.writeText(res.text); toast("File contents copied."); } })));
        const pv = el("div", { class: "preview" }); pv.append(codeView(lines)); D.append(pv);
      }
    }
    if (this.mode === "changes" && st && st.task && st.status !== "attention") {
      const r = await this.ctx.api(`/api/diff?record=${encodeURIComponent(st.task)}&path=${encodeURIComponent(path)}`);
      if (token !== this._detailToken) return;
      if (r.ok && r.diff) { D.append(el("div", { class: "section" }, el("div", { class: "t", text: "Diff" }), el("div", { class: "n", text: r.note || "" }))); const pv = el("div", { class: "preview" }); pv.append(diffView(r.diff)); D.append(pv); }
    }
  }

  overview(D) {
    const S = this.S, g = this.graph;
    D.append(el("div", { class: "dh" }, el("b", { text: S.tree?.name || "Project" })));
    D.append(el("div", { class: "path", text: S.tree?.root || "" }));
    const files = [...S.byPath.values()].filter((n) => n.type === "file").length;
    const shownEdges = this.edges.length;
    const stat = (label, value) => el("div", { class: "stat" }, el("small", { text: label }), el("b", { text: value }));
    D.append(el("div", { class: "stats" }, stat("Files", files.toLocaleString()), stat("Indexed", g ? g.nodes.length.toLocaleString() : "–"),
      stat(this.mode === "deps" ? "Nodes shown" : "Shown", this.nodes.length.toLocaleString()), stat("Edges shown", shownEdges.toLocaleString())));
    const counts = {};
    for (const s of Object.values(S.statuses || {})) counts[s.status] = (counts[s.status] || 0) + 1;
    if (Object.keys(counts).length) {
      const s = el("div", { class: "section" }, el("div", { class: "t", text: "Changes shown" }));
      for (const [k, v] of Object.entries(counts)) s.append(el("div", { class: "item", style: "cursor:default;font-family:var(--ui)" }, el("span", { class: "dot", style: `background:${STATUS_COLOR[k]}` }), `${v} ${k === "attention" ? "may be affected" : k}`));
      D.append(s);
    }
    if (this.mode === "deps") {
      const s = el("div", { class: "section" }, el("div", { class: "t", text: "Graph" }));
      D.append(s);
      const ctrl = el("div", { class: "ctrl" });
      const b = (label, fn, on) => ctrl.append(el("button", { class: "btn" + (on ? " on" : ""), text: label, onclick: fn }));
      b("Spread less", () => { this.charge = Math.min(-60, this.charge + 80); this.reheat(0.6); });
      b("Spread more", () => { this.charge = Math.max(-1400, this.charge - 80); this.reheat(0.6); });
      b("Calls", () => { this.toggleKind("calls"); }, this.edgeKinds.has("calls"));
      b("Inheritance", () => { this.toggleKind("inherits"); }, this.edgeKinds.has("inherits"));
      b(this.showIsolated ? "Hide unconnected" : "Show unconnected", () => { this.showIsolated = !this.showIsolated; this.relayout(true); });
      b("Fade unselected", () => { this.dim = !this.dim; this.updateToolbar(); this.renderDetails(); this.draw(); }, this.dim);
      D.append(ctrl);
      const cs = el("div", { class: "section" }, el("div", { class: "t", text: "Folders" }), el("div", { class: "n", text: "Point at a folder to outline it; click to show only it." }));
      const sizes = new Map();
      for (const n of this.nodes) sizes.set(n.cluster, (sizes.get(n.cluster) || 0) + 1);
      for (const [c, n] of [...sizes].sort((a, b) => b[1] - a[1])) {
        cs.append(el("div", { class: "cluster", onmouseenter: () => { this.hoverCluster = c; this.draw(); }, onmouseleave: () => { this.hoverCluster = null; this.draw(); },
          onclick: () => { this.hoverCluster = null; this.setOnly(c === "(root)" ? null : c); } },
        el("span", { class: "dot", style: `background:${this.colorOf(c)}` }), el("span", { text: c }), el("span", { class: "spacer" }), el("span", { class: "muted", text: String(n) })));
      }
      D.append(cs);
    }
    D.append(el("div", { class: "section" },
      el("div", { class: "n", text: this.mode === "files" ? "Files are layered by imports: a file sits above the files it imports. Files nothing connects are grouped by folder below." :
        this.mode === "deps" ? "Every import between project files, clustered by folder. Bigger nodes have more connections." : "Use History to choose which tasks to show." }),
      el("div", { class: "n", text: "Drag a file onto a folder in the left panel to move it on disk; references that would break are listed for you to fix or keep. Double-click a file to focus on it." })));
  }

  toggleKind(k) { this.edgeKinds.has(k) ? this.edgeKinds.delete(k) : this.edgeKinds.add(k); this._relKey = null; this.relayout(true); }
}

// ---------------------------------------------------------------------- utilities --

function labelClass(status) {
  if (!status) return "";
  if (status.includes("missing")) return "missing";
  if (status.includes("unverified") || status === "inferred" || status === "indirect") return "inferred";
  if (status.includes("verified") || status === "static") return "verified";
  return "";
}
function shortStatus(s) { return (s || "").replace("internal-", ""); }
function fmtSize(b) { return b < 1024 ? `${b} B` : b < 1048576 ? `${(b / 1024).toFixed(1)} KB` : `${(b / 1048576).toFixed(1)} MB`; }
function roundRect(g, x, y, w, h, r) {
  g.beginPath(); g.moveTo(x + r, y); g.lineTo(x + w - r, y); g.quadraticCurveTo(x + w, y, x + w, y + r);
  g.lineTo(x + w, y + h - r); g.quadraticCurveTo(x + w, y + h, x + w - r, y + h); g.lineTo(x + r, y + h);
  g.quadraticCurveTo(x, y + h, x, y + h - r); g.lineTo(x, y + r); g.quadraticCurveTo(x, y, x + r, y); g.closePath();
}
function arrowHead(g, a, b, color, size, inset) {
  const ang = Math.atan2(b.y - a.y, b.x - a.x);
  const x = b.x - Math.cos(ang) * inset, y = b.y - Math.sin(ang) * inset;
  g.save(); g.setLineDash([]); g.fillStyle = color; g.beginPath(); g.moveTo(x, y);
  g.lineTo(x - Math.cos(ang - 0.45) * size, y - Math.sin(ang - 0.45) * size);
  g.lineTo(x - Math.cos(ang + 0.45) * size, y - Math.sin(ang + 0.45) * size); g.closePath(); g.fill(); g.restore();
}
function convexHull(points) {
  const p = points.slice().sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  if (p.length < 3) return p;
  const cross = (o, a, b) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);
  const lower = [], upper = [];
  for (const q of p) { while (lower.length >= 2 && cross(lower[lower.length - 2], lower[lower.length - 1], q) <= 0) lower.pop(); lower.push(q); }
  for (const q of p.reverse()) { while (upper.length >= 2 && cross(upper[upper.length - 2], upper[upper.length - 1], q) <= 0) upper.pop(); upper.push(q); }
  return lower.slice(0, -1).concat(upper.slice(0, -1));
}
// Barnes-Hut: repulsion from distant groups of nodes is approximated by their centre of mass.
function quadtree(nodes) {
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const n of nodes) { x0 = Math.min(x0, n.s.x); y0 = Math.min(y0, n.s.y); x1 = Math.max(x1, n.s.x); y1 = Math.max(y1, n.s.y); }
  const size = Math.max(x1 - x0, y1 - y0) + 1;
  const root = { x0, y0, size, n: 0, cx: 0, cy: 0, kids: null, pt: null };
  const insert = (q, s, depth) => {
    q.cx = (q.cx * q.n + s.x) / (q.n + 1); q.cy = (q.cy * q.n + s.y) / (q.n + 1); q.n++;
    if (q.n === 1) { q.pt = s; return; }
    if (depth > 18) return;
    if (!q.kids) {
      const h = q.size / 2;
      q.kids = [0, 1, 2, 3].map((i) => ({ x0: q.x0 + (i & 1) * h, y0: q.y0 + (i >> 1) * h, size: h, n: 0, cx: 0, cy: 0, kids: null, pt: null }));
      if (q.pt) { const old = q.pt; q.pt = null; insert(q.kids[quad(q, old)], old, depth + 1); }
    }
    insert(q.kids[quad(q, s)], s, depth + 1);
  };
  const quad = (q, s) => (s.x >= q.x0 + q.size / 2 ? 1 : 0) + (s.y >= q.y0 + q.size / 2 ? 2 : 0);
  for (const n of nodes) insert(root, n.s, 0);
  return root;
}
function repel(q, s, strength, theta2) {
  if (!q.n || (q.pt === s && !q.kids)) return;
  const dx = q.cx - s.x, dy = q.cy - s.y, d2 = dx * dx + dy * dy + 1;
  if (!q.kids || (q.size * q.size) / d2 < theta2) {
    if (d2 > 640000) return;
    const f = (strength * q.n) / d2;
    s.vx -= dx * f; s.vy -= dy * f;
    return;
  }
  for (const k of q.kids) repel(k, s, strength, theta2);
}
