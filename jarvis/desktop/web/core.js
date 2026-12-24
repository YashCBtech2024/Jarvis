// Shared client plumbing: the API, the event stream, and small rendering helpers.

const params = new URLSearchParams(location.hash.slice(1));
if (params.get("token")) sessionStorage.setItem("jarvis-token", params.get("token"));
const code = params.get("once");                     // Linux: a code that works once, because other users can read command lines
history.replaceState(null, "", location.pathname);   // keep the token out of the visible URL
if (code) {
  const r = await fetch("/api/enter", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }) });
  if (r.ok) sessionStorage.setItem("jarvis-token", (await r.json()).token);
}
export const TOKEN = params.get("token") || sessionStorage.getItem("jarvis-token") || "";

export async function api(path, body) {
  const opts = { headers: { "X-Jarvis-Token": TOKEN } };
  if (body !== undefined) {
    opts.method = "POST";
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch (e) {
    return { ok: false, error: "The Jarvis backend is not reachable.", offline: true };
  }
  let data = {};
  try { data = await res.json(); } catch { data = { ok: false, error: `HTTP ${res.status}` }; }
  if (!res.ok && data.ok === undefined) data.ok = false;
  return data;
}

// A project image as an object URL. Fetched with the token header, so the
// token never lands in an <img src>; the caller revokes the URL when done.
export const imageURL = (path) => blobURL(`/api/image?path=${encodeURIComponent(path)}`);

/** A picture from the API as a blob URL: fetched with the token header, so the token is never in an address. */
export async function blobURL(path) {
  const res = await fetch(path, { headers: { "X-Jarvis-Token": TOKEN } });
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try { msg = (await res.json()).error || msg; } catch { /* not json */ }
    throw new Error(msg);
  }
  return URL.createObjectURL(await res.blob());
}

export async function pdfPageURL(path, page, w = 900) {
  const q = `path=${encodeURIComponent(path)}&page=${page}&w=${w}`;
  const res = await fetch(`/api/pdf-page?${q}`, { headers: { "X-Jarvis-Token": TOKEN } });
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try { msg = (await res.json()).error || msg; } catch { /* not json */ }
    throw new Error(msg);
  }
  return URL.createObjectURL(await res.blob());
}

export async function upload(file) {
  const res = await fetch("/api/upload", {
    method: "POST", body: file,
    headers: { "X-Jarvis-Token": TOKEN, "X-File-Name": file.name, "Content-Type": "application/octet-stream" },
  });
  return res.json();
}

// Event stream with replay. EventSource reconnects by itself and sends the
// last id it saw; the server replays what was missed, or says "resync".
export class Stream {
  constructor(onEvent, onState) {
    this.onEvent = onEvent; this.onState = onState; this.last = 0; this.es = null;
  }
  open(after) {
    this.last = after || this.last;
    if (this.es) this.es.close();
    this.es = new EventSource(`/api/events?token=${encodeURIComponent(TOKEN)}&after=${this.last}`);
    this.es.onopen = () => this.onState("open");
    this.es.onerror = () => {
      this.onState("lost");
      if (this.es.readyState === EventSource.CLOSED) setTimeout(() => this.open(), 2000);
    };
    this.es.onmessage = (m) => {
      this.last = Number(m.lastEventId) || this.last;
      let data;
      try { data = JSON.parse(m.data); } catch { return; }
      data.seq = this.last;
      this.onEvent(data);
    };
  }
}

export const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

export function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k === "html") n.innerHTML = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) n.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null) n.append(kid.nodeType ? kid : document.createTextNode(kid));
  return n;
}

// Markdown, the subset a coding assistant writes: fences, inline code, lists,
// headings, bold/italic, links shown as text. Escaped first, so it cannot inject.
export function markdown(src) {
  const parts = String(src || "").split(/```(\w*)\n?([\s\S]*?)(?:```|$)/g);
  let out = "";
  for (let i = 0; i < parts.length; i += 3) {
    out += mdBlocks(parts[i]);
    if (i + 2 < parts.length) out += `<pre><code>${esc(parts[i + 2].replace(/\n$/, ""))}</code></pre>`;
  }
  return out;
}
function mdInline(t) {
  return esc(t).replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[\s(])\*([^*\n]+)\*/g, "$1<em>$2</em>")
    .replace(/\[([^\]]+)\]\(([^)]+)\)/g, '$1 <span class="muted">($2)</span>');
}
function mdBlocks(text) {
  const lines = text.split("\n");
  let html = "", list = null, para = [];
  const flushPara = () => { if (para.length) { html += `<p>${mdInline(para.join(" "))}</p>`; para = []; } };
  const flushList = () => { if (list) { html += `<${list.tag}>${list.items.map((x) => `<li>${mdInline(x)}</li>`).join("")}</${list.tag}>`; list = null; } };
  for (const line of lines) {
    let m;
    if ((m = line.match(/^(#{1,4})\s+(.*)/))) { flushPara(); flushList(); html += `<h3>${mdInline(m[2])}</h3>`; }
    else if ((m = line.match(/^\s*[-*]\s+(.*)/))) { flushPara(); if (!list || list.tag !== "ul") { flushList(); list = { tag: "ul", items: [] }; } list.items.push(m[1]); }
    else if ((m = line.match(/^\s*\d+[.)]\s+(.*)/))) { flushPara(); if (!list || list.tag !== "ol") { flushList(); list = { tag: "ol", items: [] }; } list.items.push(m[1]); }
    else if (!line.trim()) { flushPara(); flushList(); }
    else { flushList(); para.push(line); }
  }
  flushPara(); flushList();
  return html;
}

export function diffView(text) {
  const box = el("div", { class: "diff-view" });
  for (const line of String(text || "").split("\n")) {
    let cls = "";
    if (line.startsWith("+++") || line.startsWith("---")) cls = "meta";
    else if (line.startsWith("@@")) cls = "hunk";
    else if (line.startsWith("+")) cls = "add";
    else if (line.startsWith("-")) cls = "del";
    box.append(el("div", { class: cls, text: line || " " }));
  }
  return box;
}

export function codeView(text) {
  const box = el("div", { class: "code-view" });
  const lines = String(text).split("\n");
  if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
  const frag = document.createDocumentFragment();
  for (const line of lines) frag.append(el("div", { text: line || " " }));
  box.append(frag);
  return box;
}

export function toast(message, { error = false, action, onAction, ms = 6000 } = {}) {
  const t = el("div", { class: "toast" + (error ? " error" : "") }, el("span", { text: message }));
  if (action) t.append(el("a", { text: action, onclick: () => { onAction(); t.remove(); } }));
  document.getElementById("toasts").append(t);
  setTimeout(() => t.remove(), ms);
  return t;
}

let openMenu = null;
export function menu(x, y, items) {
  closeMenu();
  const m = el("div", { class: "menu", role: "menu" });
  for (const it of items) {
    if (it === "-") { m.append(el("hr")); continue; }
    if (it.note) { m.append(el("div", { class: "note", text: it.note })); continue; }
    m.append(el("div", { class: it.danger ? "danger" : "", role: "menuitem", text: it.label,
      onclick: () => { closeMenu(); it.run(); } }));
  }
  document.body.append(m);
  const r = m.getBoundingClientRect();
  m.style.left = Math.min(x, innerWidth - r.width - 8) + "px";
  m.style.top = Math.min(y, innerHeight - r.height - 8) + "px";
  openMenu = m;
}
export function closeMenu() { if (openMenu) { openMenu.remove(); openMenu = null; } }
addEventListener("mousedown", (e) => { if (openMenu && !openMenu.contains(e.target)) closeMenu(); });
addEventListener("keydown", (e) => { if (e.key === "Escape") closeMenu(); });

export function modal({ title, body, buttons }) {
  return new Promise((resolve) => {
    const back = el("div", { class: "modal-back" });
    const footer = el("footer");
    const close = (v) => { back.remove(); resolve(v); };
    for (const b of buttons) footer.append(el("button", { class: "btn " + (b.cls || ""), text: b.label, onclick: () => close(b.value) }));
    back.append(el("div", { class: "modal", role: "dialog", "aria-label": title },
      el("header", { text: title }), el("div", { class: "body" }, body), footer));
    back.addEventListener("mousedown", (e) => { if (e.target === back) close(null); });
    back.addEventListener("keydown", (e) => { if (e.key === "Escape") close(null); });
    document.body.append(back);
    (back.querySelector("input,textarea") || footer.lastChild).focus();
  });
}

export async function prompt(title, label, value = "") {
  const input = el("input", { class: "input", value, style: "width:100%" });
  const body = el("div", {}, el("div", { class: "muted", text: label, style: "margin-bottom:6px" }), input);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") body.closest(".modal").querySelector("footer .primary").click(); });
  const v = await modal({ title, body, buttons: [{ label: "Cancel", value: null }, { label: "OK", value: "ok", cls: "primary" }] });
  return v ? input.value.trim() : null;
}

export const STATUS_COLOR = {
  created: "#5ed39b", modified: "#6c9cff", deleted: "#ff6f7a", renamed: "#5ed39b",
  attention: "#f2b544", unchanged: "#566676",
};

// Times are stored in UTC (seconds) and shown in the time zone this computer has now.
export function clock(at) {
  const d = new Date(at * 1000), now = new Date();
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const day = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const ago = Math.round((day(now) - day(d)) / 86400000);
  if (ago === 0) return time;
  if (ago === 1) return `Yesterday, ${time}`;
  const date = d.toLocaleDateString([], { day: "numeric", month: "short", ...(d.getFullYear() !== now.getFullYear() ? { year: "numeric" } : {}) });
  return `${date}, ${time}`;
}
export const fullTime = (at) => new Date(at * 1000).toLocaleString([], { weekday: "long", year: "numeric", month: "long", day: "numeric",
  hour: "2-digit", minute: "2-digit", second: "2-digit", timeZoneName: "short" });
export function stamp(at) {
  if (!at) return el("span", { class: "ts", text: "time not recorded", title: "This message was saved before Jarvis kept times." });
  return el("time", { class: "ts", "data-at": at, datetime: new Date(at * 1000).toISOString(), title: fullTime(at), text: clock(at) });
}
export function refreshStamps() {
  for (const t of document.querySelectorAll("time.ts[data-at]")) {
    const at = Number(t.dataset.at), text = clock(at);
    if (t.textContent !== text) t.textContent = text;
    t.title = fullTime(at);                         // also after the computer's time zone changed
  }
}

export function basename(p) { return String(p).split("/").pop(); }
export function parentOf(p) { const i = p.lastIndexOf("/"); return i < 0 ? "" : p.slice(0, i); }
export function timeAgo(t) {
  const s = Math.max(0, Date.now() / 1000 - t);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(t * 1000).toLocaleDateString();
}
