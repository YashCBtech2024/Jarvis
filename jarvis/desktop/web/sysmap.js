// The whole computer on the map: drives, folders and files, read from the disk as they are opened.
// Looking only. There is no way to move, rename or delete anything from this view, and dragging only moves the picture.
//
//   Hierarchy     drives on the left, what is inside them to the right. Click a folder to open or close it.
//   Dependencies  one source file in the middle, what it imports on the right, what imports it on the left.
//   Changes       the files changed most recently, from the index.

import { api, el, menu, modal, toast, clock, fullTime, timeAgo, stamp } from "./core.js";

const $ = (id) => document.getElementById(id);
const ROW = 30, COL = 290, BOX_W = 236, BOX_H = 24, PAGE = 60;
const FONT = "12px 'Segoe UI Variable Text','Segoe UI',sans-serif";
const COLOR = { drive: "#4fd1e0", dir: "#e0b15a", file: "#8fb8ff", link: "#c49cff", more: "#8792a8", project: "#5ed39b", protected: "#ff6f7a" };
const name = (p) => p.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || p;
const parent = (p) => { const t = p.replace(/[\\/]+$/, ""), i = t.lastIndexOf("\\"); return i < 0 ? "" : i === 2 ? t.slice(0, 3) : t.slice(0, i); };
const same = (a, b) => a.toLowerCase() === b.toLowerCase();

export function bytes(n) {
  if (n == null) return "";
  const units = ["bytes", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < 4) { n /= 1024; i++; }
  return `${i && n < 10 ? n.toFixed(1) : Math.round(n)} ${units[i]}`;
}

export class SystemMap {
  constructor(ctx) {
    this.ctx = ctx;
    this.on = false; this.mode = "files"; this.root = "";
    this.drives = []; this.open = new Map();                // folder path -> {nodes, total, mtime}
    this.selected = null; this.view = { x: 30, y: 40, k: 1 };
    this.boxes = []; this.lines = []; this.texts = [];
    this.index = {}; this.hits = null; this.rel = null;
    this.canvas = $("sys-canvas"); this.g = this.canvas.getContext("2d");
    this.bind();
    new ResizeObserver(() => this.resize()).observe(this.canvas);
  }

  // ------------------------------------------------------- switching between the project and the computer --

  bind() {
    document.querySelectorAll("#map-scope button").forEach((b) => b.addEventListener("click", () => this.setScope(b.dataset.scope === "system")));
    // The toolbar is shared. While the computer is shown its buttons belong to this view.
    $("map-toolbar").addEventListener("click", (e) => {
      if (!this.on) return;
      const b = e.target.closest("button");
      if (!b || b.id === "map-back" || b.dataset.scope) return;
      e.stopPropagation();
      if (b.dataset.mode) this.setMode(b.dataset.mode);
      else if (b.id === "map-zoom-in") this.zoom(1.25);
      else if (b.id === "map-zoom-out") this.zoom(0.8);
      else if (b.id === "map-fit") this.fit();
      else if (b.id === "map-focus") this.focusOn(this.root ? "" : this.selected && this.folderOf(this.selected));
      else if (b.id === "map-reset") { this.root = ""; this.open.clear(); this.selected = null; this.clearSearch(); this.setMode("files"); this.home(); }
    }, true);
    const input = $("map-search");
    input.addEventListener("input", (e) => {
      if (!this.on) return;
      e.stopImmediatePropagation();
      clearTimeout(this.typing);
      this.typing = setTimeout(() => this.search(input.value), 250);
    }, true);
    input.addEventListener("keydown", (e) => {
      if (!this.on || !["Enter", "Escape"].includes(e.key)) return;
      e.stopImmediatePropagation(); e.preventDefault();
      if (e.key === "Escape") { this.clearSearch(); this.canvas.focus(); } else this.search(input.value);
    }, true);

    const c = this.canvas;
    c.addEventListener("mousedown", (e) => {
      const at = { x: e.clientX, y: e.clientY, vx: this.view.x, vy: this.view.y };
      let moved = false;
      const move = (ev) => {
        if (!moved && Math.hypot(ev.clientX - at.x, ev.clientY - at.y) < 4) return;
        moved = true; c.classList.add("panning");
        this.view.x = at.vx + ev.clientX - at.x; this.view.y = at.vy + ev.clientY - at.y; this.draw();
      };
      const up = (ev) => {
        removeEventListener("mousemove", move); removeEventListener("mouseup", up); c.classList.remove("panning");
        if (!moved && ev.button === 0) this.click(this.hit(ev.offsetX, ev.offsetY));
      };
      addEventListener("mousemove", move); addEventListener("mouseup", up);
    });
    c.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      const n = this.hit(e.offsetX, e.offsetY);
      if (n && n.type !== "more") { this.select(n); menu(e.clientX, e.clientY, this.actions(n)); }
    });
    c.addEventListener("mousemove", (e) => {
      const n = this.hit(e.offsetX, e.offsetY);
      c.style.cursor = n ? "pointer" : ""; c.title = n ? n.path || n.name : "";
    });
    c.addEventListener("wheel", (e) => {
      e.preventDefault();
      if (e.ctrlKey) return this.zoom(e.deltaY < 0 ? 1.12 : 0.89, e.offsetX, e.offsetY);
      this.view.x -= e.shiftKey ? e.deltaY : e.deltaX; this.view.y -= e.shiftKey ? 0 : e.deltaY; this.draw();
    }, { passive: false });
    c.addEventListener("keydown", (e) => this.key(e));
  }

  async setScope(on) {
    if (this.on === on) return;
    this.on = on;
    $("map").classList.toggle("sys", on);
    document.querySelectorAll("#map-scope button").forEach((b) => b.classList.toggle("on", (b.dataset.scope === "system") === on));
    const s = $("map-search");
    s.value = ""; s.placeholder = on ? "Search all drives" : "Search files";
    if (on) { this.setMode("files"); await this.start(); } else { this.stop(); this.ctx.projectShown(); }
  }

  async start() {
    this.resize();
    clearInterval(this.timer);
    this.timer = setInterval(() => this.look(), 4000);
    const first = !this.drives.length;
    await this.loadDrives();
    if (first) this.home();
    this.canvas.focus({ preventScroll: true });
  }
  stop() { clearInterval(this.timer); }
  shown() { if (this.on) this.start(); }

  async loadDrives() {
    const r = await api("/api/sys/drives");
    if (!r.ok) { toast(r.error, { error: true }); return; }
    this.drives = r.drives; this.index = r.index;
    this.relayout(); this.side(); this.details();
  }

  // Folders that are open are compared with the disk now and then; only the ones that changed are read again.
  async look() {
    if (!this.on || document.hidden || !this.open.size || this.looking) return;
    this.looking = true;
    try {
      const seen = Object.fromEntries([...this.open].map(([p, f]) => [p, f.mtime]));
      const r = await api("/api/sys/changed", { seen });
      for (const p of r.changed || []) { const f = this.open.get(p); if (f) await this.read(p, Math.max(PAGE, f.nodes.length)); }
      if ((r.changed || []).length) this.relayout();
    } finally { this.looking = false; }
  }

  // ------------------------------------------------------------------ folders --

  async read(path, limit = PAGE, include = "") {
    const r = await api(`/api/sys/list?path=${encodeURIComponent(path)}&limit=${limit}&include=${encodeURIComponent(include)}`);
    if (!r.ok) { toast(r.error, { error: true }); return false; }
    this.open.set(path, r);
    return true;
  }
  async toggle(n) {
    if (this.open.has(n.path)) {
      for (const p of [...this.open.keys()]) if (same(p, n.path) || p.toLowerCase().startsWith(n.path.toLowerCase().replace(/\\?$/, "\\"))) this.open.delete(p);
    } else if (!await this.read(n.path)) return;
    this.relayout();
    const f = this.open.get(n.path);
    if (f && f.protected) toast("Windows protects this folder. Jarvis leaves it closed.");
    const b = this.boxes.find((x) => x.n.path === n.path);
    if (b && f) this.show(b.x + COL, b.y);
  }
  async more(n) {
    const f = this.open.get(n.of);
    const r = await api(`/api/sys/list?path=${encodeURIComponent(n.of)}&offset=${n.next}&limit=200`);
    if (!r.ok) { toast(r.error, { error: true }); return; }
    const have = new Set(f.nodes.map((x) => x.path));
    f.nodes.push(...r.nodes.filter((x) => !have.has(x.path)));
    f.read = n.next + r.nodes.length;
    this.relayout();
  }
  // Opens every folder above a path and selects it.
  async reveal(path) {
    const r = await api(`/api/sys/info?path=${encodeURIComponent(path)}`);
    if (!r.ok) { toast(r.error, { error: true }); return; }
    this.setMode("files", true);
    if (this.root && !path.toLowerCase().startsWith(this.root.toLowerCase())) this.root = "";
    const chain = [...r.parents, r.path];
    for (let i = 0; i < chain.length - 1; i++) {
      const f = this.open.get(chain[i]);
      if (!f || !f.nodes.some((x) => same(x.path, chain[i + 1]))) if (!await this.read(chain[i], f ? Math.max(PAGE, f.nodes.length) : PAGE, chain[i + 1])) return;
    }
    this.relayout();
    const b = this.boxes.find((x) => same(x.n.path || "", r.path));
    if (b) { this.select(b.n); this.show(b.x, b.y, true); }
  }
  folderOf(n) { return n.type === "file" || n.type === "link" ? parent(n.path) : n.path; }
  async focusOn(path) {
    if (path === null) { toast("Choose a folder first."); return; }
    this.root = path || "";
    if (this.root && !this.open.has(this.root)) await this.read(this.root);
    $("map-focus").classList.toggle("on", !!this.root);
    this.setMode("files"); this.home();
  }

  // ------------------------------------------------------------------- layout --

  setMode(mode, quiet) {
    this.mode = mode;
    document.querySelectorAll("#map-modes button").forEach((b) => b.classList.toggle("on", b.dataset.mode === mode));
    $("sys-list").classList.toggle("hidden", mode !== "changes");
    if (quiet) return;
    if (mode === "changes") this.recent();
    if (mode === "deps") this.relations();
    this.relayout(); this.details();
  }

  relayout() {
    this.boxes = []; this.lines = []; this.texts = [];
    if (this.mode === "deps") this.layoutRelations(); else this.layoutTree();
    const hint = $("sys-hint");
    hint.textContent = this.root ? `Only ${this.root}. Choose Focus again to show the whole computer.` : "";
    hint.classList.toggle("hidden", !this.root || this.mode !== "files");
    this.draw();
  }
  layoutTree() {
    let y = 0;
    const place = (n, depth) => {
      const box = { n, x: depth * COL, y: 0 };
      const f = this.open.get(n.path);
      this.boxes.push(box);
      if (!f || !f.nodes.length) { box.y = y; y += ROW; return box; }
      const kids = f.nodes.map((k) => place(k, depth + 1));
      const read = f.read ?? (f.offset || 0) + Math.min(f.nodes.length, f.limit || PAGE);
      if (read < f.total) kids.push(place({ type: "more", name: `${(f.total - f.nodes.length).toLocaleString()} more`, of: n.path, next: read }, depth + 1));
      box.y = kids[0].y;                          // beside its first entry: opening a long folder does not push it away
      for (const k of kids) this.lines.push([box.x + BOX_W, box.y, k.x, k.y]);
      return box;
    };
    const tops = this.root ? [{ path: this.root, name: name(this.root), type: "dir" }] : this.drives;
    for (const d of tops) { place(d, 0); y += ROW * 0.6; }
  }
  layoutRelations() {
    const R = this.rel;
    if (!R) return;
    const node = (p) => ({ path: p, name: name(p), type: "file" });
    const column = (paths, x) => paths.slice(0, 80).map((p, i) => ({ n: node(p), x, y: (i - (Math.min(paths.length, 80) - 1) / 2) * ROW }));
    const mid = { n: node(R.path), x: 0, y: 0 };
    const left = column(R.used_by, -COL * 0.95), right = column(R.uses, COL * 0.95);
    this.boxes = [mid, ...left, ...right];
    for (const b of left) this.lines.push([b.x + BOX_W, b.y, 0, 0]);
    for (const b of right) this.lines.push([BOX_W, 0, b.x, b.y]);
    const top = Math.min(0, ...this.boxes.map((b) => b.y)) - 34;
    if (left.length) this.texts.push(["Imported by", -COL * 0.95, top]);
    if (right.length) this.texts.push(["Imports", COL * 0.95, top]);
  }

  // ------------------------------------------------------------------ drawing --

  resize() {
    const r = this.canvas.getBoundingClientRect(), d = devicePixelRatio || 1;
    if (!r.width) return;
    this.canvas.width = Math.round(r.width * d); this.canvas.height = Math.round(r.height * d);
    this.w = r.width; this.h = r.height; this.dpr = d;
    this.paint();
  }
  draw() { if (!this.frame) this.frame = requestAnimationFrame(() => { this.frame = 0; this.paint(); }); }
  paint() {
    const g = this.g, v = this.view;
    if (!this.w) return;
    g.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    g.clearRect(0, 0, this.w, this.h);
    g.translate(v.x, v.y); g.scale(v.k, v.k);
    const x0 = -v.x / v.k, y0 = -v.y / v.k, x1 = x0 + this.w / v.k, y1 = y0 + this.h / v.k;
    g.strokeStyle = "#44443f"; g.lineWidth = 1 / Math.max(v.k, 0.5);
    g.beginPath();
    for (const [ax, ay, bx, by] of this.lines) {
      if (bx < x0 || ax > x1 || Math.max(ay, by) < y0 || Math.min(ay, by) > y1) continue;
      const m = (ax + bx) / 2;
      g.moveTo(ax, ay); g.lineTo(m, ay); g.lineTo(m, by); g.lineTo(bx, by);
    }
    g.stroke();
    g.font = FONT; g.textBaseline = "middle";
    const text = v.k > 0.45;
    g.fillStyle = "#a3a29d";
    for (const [t, x, y] of this.texts) g.fillText(t, x, y);
    for (const b of this.boxes) {
      if (b.x > x1 || b.x + BOX_W < x0 || b.y - ROW > y1 || b.y + ROW < y0) continue;
      this.box(g, b, text);
    }
  }
  box(g, b, text) {
    const n = b.n, top = b.y - BOX_H / 2, chosen = this.selected && n.path && same(this.selected.path, n.path);
    const color = n.protected ? COLOR.protected : n.project ? COLOR.project : COLOR[n.type];
    g.beginPath(); g.roundRect(b.x, top, BOX_W, BOX_H, 5);
    g.fillStyle = chosen ? "#2b3242" : "#1f1f1e"; g.fill();
    g.strokeStyle = chosen ? "#6c9cff" : "#3a3a37"; g.stroke();
    g.fillStyle = color; g.fillRect(b.x + 1, top + 4, 3, BOX_H - 8);
    if (!text) return;
    const side = this.sideText(n);
    const w = side ? g.measureText(side).width : 0;
    g.fillStyle = "#8f8e89"; if (side) g.fillText(side, b.x + BOX_W - w - 8, b.y);
    g.fillStyle = n.hidden || n.system ? "#a3a29d" : "#ecebe8";
    g.fillText(this.cut(g, (n.type === "drive" && n.label ? `${n.name} ${n.label}` : n.name), BOX_W - w - 30), b.x + 11, b.y);
  }
  sideText(n) {
    if (n.protected) return "protected";
    if (n.type === "drive") return n.total ? `${bytes(n.free)} free` : n.kind;
    if (n.type === "dir") return n.count == null ? "" : `${n.count.toLocaleString()}${n.more ? "+" : ""}`;
    if (n.type === "link") return "link";
    return n.size == null ? "" : bytes(n.size);
  }
  cut(g, s, max) {
    if (g.measureText(s).width <= max) return s;
    let lo = 1, hi = s.length;
    while (lo < hi) { const m = (lo + hi + 1) >> 1; if (g.measureText(s.slice(0, m) + "…").width <= max) lo = m; else hi = m - 1; }
    return s.slice(0, lo) + "…";
  }
  hit(sx, sy) {
    const x = (sx - this.view.x) / this.view.k, y = (sy - this.view.y) / this.view.k;
    const b = this.boxes.find((q) => x >= q.x && x <= q.x + BOX_W && Math.abs(y - q.y) <= BOX_H / 2);
    return b ? b.n : null;
  }
  zoom(f, cx = this.w / 2, cy = this.h / 2) {
    const k = Math.min(2.5, Math.max(0.08, this.view.k * f)), r = k / this.view.k;
    this.view = { x: cx - (cx - this.view.x) * r, y: cy - (cy - this.view.y) * r, k };
    this.draw();
  }
  home() { this.relayout(); this.view = { x: 30, y: 60, k: 1 }; this.draw(); }
  fit() {
    if (!this.boxes.length) return;
    const xs = this.boxes.map((b) => b.x), ys = this.boxes.map((b) => b.y);
    const x0 = Math.min(...xs), x1 = Math.max(...xs) + BOX_W, y0 = Math.min(...ys) - ROW, y1 = Math.max(...ys) + ROW;
    const k = Math.min(1, Math.max(0.08, Math.min(this.w / (x1 - x0 + 60), this.h / (y1 - y0 + 60))));
    this.view = { k, x: (this.w - (x0 + x1) * k) / 2, y: (this.h - (y0 + y1) * k) / 2 };
    this.draw();
  }
  // Brings a place into view, moving the picture only when it is outside.
  show(x, y, centre) {
    const v = this.view, sx = x * v.k + v.x, sy = y * v.k + v.y;
    if (centre || sx < 10 || sx + BOX_W * v.k > this.w - 10) v.x = centre ? this.w * 0.4 - x * v.k : Math.min(v.x, this.w - (x + BOX_W + 30) * v.k);
    if (centre || sy < 30 || sy > this.h - 30) v.y = this.h * 0.4 - y * v.k;
    this.draw();
  }

  // ---------------------------------------------------------------- selection --

  click(n) {
    if (!n) { this.selected = null; this.details(); this.draw(); return; }
    if (n.type === "more") return this.more(n);
    this.select(n);
    if (this.mode === "deps") return this.relations();
    if ((n.type === "dir" || n.type === "drive") && !n.unavailable) this.toggle(n);
  }
  select(n) { this.selected = n; this.details(); this.draw(); }
  key(e) {
    const i = this.boxes.findIndex((b) => this.selected && same(b.n.path || "", this.selected.path));
    const go = (b) => { if (b && b.n.path) { this.select(b.n); this.show(b.x, b.y); } };
    if (e.key === "Escape") { e.stopPropagation(); return this.selected ? this.click(null) : this.ctx.closeMap(); }
    if (e.key === "f" || e.key === "F") return this.fit();
    if (e.key === "+" || e.key === "=") return this.zoom(1.25);
    if (e.key === "-") return this.zoom(0.8);
    if (e.key === "/") { e.preventDefault(); return $("map-search").focus(); }
    if (!e.key.startsWith("Arrow") && e.key !== "Enter") return;
    e.preventDefault();
    if (i < 0) return go(this.boxes[0]);
    const b = this.boxes[i];
    if (e.key === "Enter") return this.click(b.n);
    const inCol = this.boxes.filter((q) => q.x === b.x && q.n.path).sort((p, q) => p.y - q.y), at = inCol.indexOf(b);
    if (e.key === "ArrowDown") go(inCol[at + 1]);
    if (e.key === "ArrowUp") go(inCol[at - 1]);
    if (e.key === "ArrowLeft") go(this.boxes.find((q) => same(q.n.path || "", parent(b.n.path))));
    if (e.key === "ArrowRight") { const f = this.open.get(b.n.path); if (f && f.nodes[0]) go(this.boxes.find((q) => q.n === f.nodes[0])); else if (b.n.type !== "file") this.click(b.n); }
  }
  actions(n) {
    const out = [], folder = n.type === "dir" || n.type === "drive";
    if (folder && !n.protected) out.push({ label: "Focus on this folder", run: () => this.focusOn(n.path) });
    if (n.type === "file") out.push({ label: "Show dependencies", run: () => this.setMode("deps") });
    if (this.mode !== "files") out.push({ label: "Show in the hierarchy", run: () => this.reveal(n.path) });
    out.push({ label: "Copy path", run: () => navigator.clipboard.writeText(n.path).then(() => toast("Path copied.")) });
    if (n.type === "dir" && !n.protected) out.push({ label: "Open as project", run: () => this.openProject(n.path) });
    return out;
  }
  async openProject(path) {
    const yes = await modal({ title: "Open as project?", body: el("div", { text: `Jarvis will work in ${path}. Its own notes for the project are kept in a .jarvis folder there.` }),
      buttons: [{ label: "Cancel", value: false }, { label: "Open project", value: true, cls: "primary" }] });
    if (!yes) return;
    const r = await api("/api/project/open", { path });
    if (!r.ok) { toast(r.error, { error: true }); return; }
    await this.setScope(false);
  }

  // ------------------------------------------------------------ search and index --

  clearSearch() { clearTimeout(this.typing); $("map-search").value = ""; this.hits = null; this.side(); }
  async search(q) {
    if (!q.trim()) { this.hits = null; this.side(); return; }
    const r = await api(`/api/sys/search?q=${encodeURIComponent(q)}&root=${encodeURIComponent(this.root)}`);
    if ($("map-search").value !== q) return;                           // an older answer
    this.hits = { q, ...r }; this.side();
  }
  onIndex(ev) {
    this.index = { ...this.index, ...ev };
    if (!this.on) return;
    if (ev.running) this.renderProgress(); else this.loadDrives();
    if (!ev.running && ev.error) toast(`The index could not be finished: ${ev.error}`, { error: true });
  }
  async startIndex() {
    const drives = [...document.querySelectorAll("#sys-side input:checked")].map((b) => b.value);
    const r = await api("/api/sys/index", { drives });
    if (!r.ok) toast(r.error, { error: true }); else { this.index = { ...this.index, running: true, files: 0, at: "" }; this.side(); }
  }

  side() {
    const box = $("sys-side");
    box.replaceChildren();
    if (this.hits) {
      const H = this.hits;
      box.append(el("div", { class: "sys-h" }, el("b", { text: H.hits ? (H.hits.length ? `${H.found >= 3000 ? "Many" : H.found} found` : "Nothing found") : "Search" }),
        el("button", { class: "btn quiet", text: "Close", onclick: () => this.clearSearch() })));
      if (!H.ok) box.append(el("p", { class: "sys-note", text: H.needs_index ? "Searching needs an index of file names. Build it below." : H.error }));
      for (const h of H.hits || []) box.append(el("button", { class: "sys-hit", title: h.path, onclick: () => this.reveal(h.path) },
        el("span", { class: "nm", text: h.name }), el("small", { text: parent(h.path) })));
      if (H.more) box.append(el("p", { class: "sys-note", text: "Only the 100 closest are shown. Add another word to narrow it down." }));
      if (H.ok && this.unfinished().length) box.append(el("p", { class: "sys-note", text: `Not completely indexed: ${this.unfinished().join(", ")}` }));
      if (H.ok) return;
    }
    box.append(el("div", { class: "sys-h" }, el("b", { text: "Drives" })));
    for (const d of this.drives) {
      const usable = ["fixed", "removable", "unknown"].includes(d.kind) && !d.unavailable;
      const i = d.index, state = d.unavailable ? "Not ready" : !usable ? `${d.kind}, not indexed` : !i ? "Not indexed"
        : !i.finished ? `Partly indexed, ${i.files.toLocaleString()} files` : `${i.files.toLocaleString()} files, indexed ${timeAgo(i.finished)}`;
      box.append(el("label", { class: "sys-drive" },
        el("input", { type: "checkbox", value: d.path, checked: usable && d.kind === "fixed", disabled: !usable || this.index.running }),
        el("span", {}, el("b", { text: `${d.name} ${d.label}` }), el("small", { text: d.total ? `${bytes(d.free)} free of ${bytes(d.total)}` : "" }), el("small", { text: state }))));
    }
    const any = this.drives.some((d) => d.index);
    const bar = el("div", { class: "sys-act" });
    if (this.index.running) bar.append(el("div", { id: "sys-progress" }), el("button", { class: "btn", text: "Stop", onclick: () => api("/api/sys/stop", {}) }));
    else {
      bar.append(el("button", { class: "btn", text: any ? "Update index" : "Build index", onclick: () => this.startIndex() }));
      if (any) bar.append(el("button", { class: "btn quiet", text: "Delete index", onclick: async () => { const r = await api("/api/sys/forget", {}); if (!r.ok) toast(r.error, { error: true }); this.loadDrives(); } }));
    }
    box.append(bar, el("p", { class: "sys-note", text: "The index makes search and Changes work. It holds names, sizes and dates, stays on this computer, and is built slowly in the background. Browsing works without it." }));
    if (this.index.running) this.renderProgress();
  }
  unfinished() { return this.drives.filter((d) => d.kind === "fixed" && !(d.index && d.index.finished)).map((d) => d.name); }
  renderProgress() {
    const p = $("sys-progress");
    if (!p) return this.side();
    const I = this.index;
    p.replaceChildren(el("b", { text: `${(I.files || 0).toLocaleString()} files` }),
      el("small", { text: I.seconds ? `${Math.round(I.seconds)} s on ${name(I.root || "")}` : "Starting" }), el("small", { class: "at", text: I.at || "", title: I.at || "" }));
  }

  // ------------------------------------------------------- dependencies and changes --

  async relations() {
    const n = this.selected;
    if (!n || n.type === "drive") { this.rel = null; this.relayout(); this.details(); return; }
    const r = await api(`/api/sys/relations?path=${encodeURIComponent(n.path)}`);
    if (!r.ok) { toast(r.error, { error: true }); return; }
    if (this.selected !== n || this.mode !== "deps") return;
    this.rel = r;
    this.relayout(); this.fit();
    if (this.view.k < 0.7) this.view = { k: 0.7, x: (this.w - BOX_W * 0.7) / 2, y: this.h / 2 };   // readable, around the chosen file
    this.draw(); this.details();
  }
  async recent() {
    const box = $("sys-list");
    box.replaceChildren(el("p", { class: "sys-note", text: "Reading the index" }));
    const r = await api(`/api/sys/recent?root=${encodeURIComponent(this.root)}`);
    if (this.mode !== "changes") return;
    box.replaceChildren();
    if (!r.ok) { box.append(el("p", { class: "sys-note", text: r.needs_index ? "The files changed most recently are found with the index. Build it on the left first." : r.error })); return; }
    box.append(el("p", { class: "sys-note", text: r.files.length ? "Files changed in the last 30 days, newest first, as of the last index. Folders where programs write all the time are left out."
      : "No file changed in the last 30 days." }));
    for (const f of r.files) box.append(el("button", { class: "sys-change", title: f.path, onclick: () => this.select(f), ondblclick: () => this.reveal(f.path) },
      el("time", { class: "ts", text: clock(f.mtime), title: fullTime(f.mtime) }), el("span", { class: "nm", text: f.name }), el("small", { text: parent(f.path) })));
  }

  details() {
    const box = $("sys-details"), n = this.selected;
    box.replaceChildren();
    if (!n) {
      box.append(el("div", { class: "sys-h" }, el("b", { text: "This computer" })),
        el("p", { class: "sys-note", text: "Click a folder to open it, and again to close it. Nothing can be changed, moved or deleted in this view." }),
        el("p", { class: "sys-note", text: "Green marks a project. Red marks a folder that Windows protects: Jarvis leaves those closed." }));
      if (this.mode === "deps") box.append(el("p", { class: "sys-note", text: "Choose a source file in the hierarchy or through the search first, then Dependencies." }));
      return;
    }
    const row = (k, v) => v ? el("div", { class: "sys-row" }, el("span", { class: "muted", text: k }), v.nodeType ? v : el("span", { text: v })) : null;
    box.append(el("div", { class: "sys-h" }, el("b", { text: n.name })), el("div", { class: "sys-path", text: n.path }),
      el("div", { class: "sys-rows" },
        row("Type", { drive: `Drive (${n.kind})`, dir: "Folder", file: "File", link: "Link" }[n.type]),
        row("Size", n.type === "drive" ? (n.total ? `${bytes(n.total)}, ${bytes(n.free)} free` : "") : n.type === "file" ? bytes(n.size) : ""),
        row("Entries", n.count == null ? "" : `${n.count.toLocaleString()}${n.more ? " or more" : ""}`),
        row("Changed", n.mtime ? stamp(n.mtime) : ""), row("Leads to", n.target), row("Project", n.project),
        row("Access", n.protected ? "Protected by Windows" : ""), row("Index", n.not_indexed ? "Left out of the search" : "")));
    const bar = el("div", { class: "sys-act" });
    for (const a of this.actions(n)) if (a.label) bar.append(el("button", { class: "btn", text: a.label, onclick: a.run }));
    box.append(bar);
    const R = this.rel;
    if (this.mode === "deps" && R && same(R.path, n.path)) {
      if (R.project) box.append(el("p", { class: "sys-note", text: `${R.project.kind}: ${R.project.path}` }));
      if (R.note) box.append(el("p", { class: "sys-note", text: R.note }));
      if (R.read !== undefined) box.append(el("p", { class: "sys-note", text: `Imports ${R.uses.length} and is imported by ${R.used_by.length} files of this project. ${R.read} files were read to find this.` }));
      if ((R.outside || []).length) box.append(el("p", { class: "sys-note", text: `From outside the project: ${R.outside.join(", ")}` }));
    }
  }
}
