// The coding workspace. Everything shown here comes from the backend: the
// event stream for live activity, the API for state. Nothing is simulated.

import { api, upload, imageURL, blobURL, pdfPageURL, Stream, el, esc, markdown, diffView, codeView, toast, menu, modal,
  basename, parentOf, timeAgo, stamp, clock, fullTime, refreshStamps, STATUS_COLOR } from "./core.js";
import * as ops from "./ops.js";
import { ProjectMap } from "./map.js";
import { SystemMap } from "./sysmap.js";
import { attachVoice, voiceSettings } from "./voice.js";
import { closeAgents, agentsShown, onAgentsEvent } from "./agents.js";

const $ = (id) => document.getElementById(id);
const S = {
  status: null, tree: null, byPath: new Map(), kids: new Map(), expanded: new Set([""]),
  lazy: new Map(), selected: new Set(), focus: null,
  records: null, statuses: {}, impact: null, history: [], badge: 0,
  commands: [], attachments: [], turn: null, stream: null, thinking: null,
  inspTab: "file", inspFile: null, inspDiff: null, termJob: null, termHist: [], termIdx: 0,
  connected: false, ui: {},
  at: 0, replay: false, sink: null, upto: 0, buffer: null, first: 0,
};
let map = null;
let sysmap = null;

// ---------------------------------------------------------------- boot --

async function boot() {
  history.scrollRestoration = "manual";
  scrollTo(0, 0);
  const st = await api("/api/state");
  if (!st.ok) { banner(st.error || "Cannot reach the Jarvis backend.", true); return; }
  S.ui = st.ui || {};
  (S.ui.expanded || []).forEach((p) => S.expanded.add(p));
  if (S.ui.sidebar === false) document.body.classList.add("side-closed");
  if (S.ui.files) setPanel("no-files", true);
  if (S.ui.inspector) setPanel("no-inspector", true);
  if (S.ui.term) setTerm(true);
  if (!st.status) {
    const target = st.last;
    const res = target ? await api("/api/project/open", { path: target }) : { ok: false };
    if (!res.ok) { await pickProject(true); return; }
  }
  stream.open((await api("/api/state")).last_event || 0);
  await loadAll();
}

async function loadAll() {
  const st = await api("/api/status");
  if (st.ok === false) return;
  applyStatus(st);
  await Promise.all([loadTranscript(), loadTree(), loadSessions(), loadModels(), loadCommands()]);
  map.setData(S);
}

const stream = new Stream(onEvent, (state) => {
  S.connected = state === "open";
  if (state === "lost") banner("Connection to Jarvis lost. Reconnecting...");
  else banner(null);
});

// --------------------------------------------------------------- status --

function applyStatus(st) {
  if (!st || !st.project) return;
  const prev = S.status;
  S.status = { ...(S.status || {}), ...st };
  const s = S.status;
  $("project-name").textContent = s.name;
  $("project-path").textContent = s.project;
  $("project-btn").title = `${s.project}\nOpen another project`;
  $("project-avatar").textContent = initials(s.name);
  $("project-chip-name").textContent = s.name;
  $("provider-name").textContent = PROVIDER_LABEL[s.provider] || s.provider || "Local";
  $("crumb-title").textContent = s.title || "";
  document.title = `${s.name} - Jarvis`;
  const states = { starting: ["Starting model", "var(--attention)"], ready: ["Ready", "var(--created)"], error: ["Model unavailable", "var(--deleted)"],
    off: ["Model off", "var(--faint)"] };
  let [label, color] = states[s.agent] || ["", "var(--faint)"];
  if (s.agent === "ready" && s.busy) [label, color] = [s.paused ? "Paused" : "Working", s.paused ? "var(--attention)" : "var(--cyan)"];
  $("agent-text").textContent = label;
  $("agent-dot").style.background = color;
  $("agent-pill").title = s.agent_error || (s.provider ? `${s.provider}: ${s.model}` : "");
  if (s.agent === "error") banner(`The model did not start: ${s.agent_error}`, true, "Retry", () => api("/api/agent/reconnect", {}));
  else if (s.agent === "off") banner("The model is not running, so prompts are disabled. Files, the project map and the terminal still work.", false, "Start the model", () => api("/api/agent/reconnect", {}));
  else if (prev && (prev.agent === "error" || prev.agent === "off")) banner(null);
  if (s.mode) $("mode-select").value = s.mode;
  if (s.model) ensureOption($("model-select"), s.model);
  if (s.context_budget) $("ctx").firstElementChild.style.width = Math.min(100, 100 * s.context_used / s.context_budget) + "%";
  $("ctx").title = s.context_budget ? `Context: ${s.context_used} of ${s.context_budget} tokens` : "";
  $("pause-btn").classList.toggle("hidden", !s.busy || s.paused);
  $("resume-btn").classList.toggle("hidden", !s.busy || !s.paused);
  $("cancel-btn").classList.toggle("hidden", !s.busy);
  $("send-btn").disabled = s.agent !== "ready";
  promptEl.placeholder = s.busy ? "Add something, correct Jarvis, or ask how far it is" : "Ask Jarvis to change, explain or check something in this project";
  renderQueue();
  renderResume();
  if (s.fileops) map && map.setFileops(s.fileops);
  if (S.inspTab === "task" || S.inspTab === "desktop") renderInspector();
}

const PROVIDER_LABEL = { local: "Local", llamacpp: "Local", ollama: "Ollama", openai_compat: "OpenAI-compatible", scripted: "Scripted" };
function initials(name) {
  const parts = String(name || "J").split(/[\s_.-]+/).filter(Boolean);
  return ((parts[0] || "J")[0] + (parts[1] ? parts[1][0] : "")).toUpperCase();
}

function ensureOption(sel, value) {
  if (![...sel.options].some((o) => o.value === value)) sel.append(el("option", { value, text: value }));
  sel.value = value;
}

function banner(text, sticky, action, onAction) {
  const b = $("banner");
  if (!text) { b.classList.add("hidden"); return; }
  b.innerHTML = "";
  b.append(el("span", { text }));
  if (action) b.append(" ", el("button", { class: "btn", text: action, onclick: onAction }));
  b.classList.remove("hidden");
}

// --------------------------------------------------------------- events --

// Events that are also in the conversation's saved history. When it is loaded, those it already holds are not shown twice.
const IN_HISTORY = new Set(["user", "text", "thinking", "stream_start", "stream_end", "tool_start", "tool_result", "tool_progress", "tool_denied",
  "approval", "approval_done", "subagent", "log", "print", "rule", "banner", "markdown", "code", "diff", "table", "aside", "turn_lost", "parked"]);

function onEvent(ev) {
  const t = ev.type;
  if (!S.replay) {
    if (S.buffer && t !== "resync") { S.buffer.push(ev); return; }
    if (ev.seq && ev.seq <= S.upto && IN_HISTORY.has(t)) return;
  }
  S.at = ev.at;
  switch (t) {
    case "resync": loadAll(); onAgentsEvent({ what: "resync" }); return;
    case "agents": if (!S.replay) onAgentsEvent(ev); return;
    case "project_opened": DESK.actions = null; DESK.shot = DESK.window = ""; DESK.workflow = null; S.expanded = new Set([""]); S.records = null; clearConvo(); loadAll(); return;
    case "agent_state":
      if (ev.state === "ready") { applyStatus(ev); loadModels(); loadSessions(); if (!$("convo-inner").children.length) loadTranscript(); }
      else applyStatus({ ...S.status, project: S.status?.project, agent: ev.state, agent_error: ev.detail || "" });
      return;
    case "status": if (ev.project) applyStatus(ev); else applyStatus({ ...S.status, ...ev, context_used: ev.used ?? S.status?.context_used, context_budget: ev.budget ?? S.status?.context_budget }); return;
    case "paused": applyStatus({ ...S.status, paused: ev.paused }); return;
    case "sessions_deleted": dropSessions(ev.ids || []); return;
    case "session_changed": applyStatus(ev); clearConvo(); loadTranscript(); loadSessions(); return;
    case "user": return userMessage(ev.text, ev.attachments || [], ev.command, ev.added);
    case "aside": return addBlock(el("div", { class: "msg-ai aside", html: markdown(ev.text) }, stamp(ev.at)));
    case "queue": if (!S.replay && S.status) { S.status.queue = ev.items || []; renderQueue(); } return;
    case "parked": return parkedNote(ev);
    case "sysmap": if (!S.replay) sysmap.onIndex(ev); return;
    case "turn_lost": return turnLost(ev);
    case "turn_start": if (!S.replay) applyStatus({ ...S.status, busy: true, held: false }); return;
    case "turn_end": return turnEnd(ev);
    case "stream_start": if (!ev.depth) { S.stream = null; S.thinking = null; } return;
    case "text": if (!ev.depth) streamText(ev.text); return;
    case "thinking": if (!ev.depth) thinkingText(ev.text); return;
    case "stream_end": if (!ev.depth) endStream(); return;
    case "tool_start": return toolStart(ev);
    case "tool_result": return toolResult(ev);
    case "tool_progress": return toolProgress(ev);
    case "tool_denied": return toolDenied(ev);
    case "control": return controlEvent(ev);
    case "approval": return approval(ev);
    case "approval_done": return approvalDone(ev);
    case "subagent": return logLine(ev.phase === "start" ? `Subagent (${ev.kind}): ${ev.task}` : `Subagent finished after ${ev.steps} steps`, "notice", ev.depth);
    case "log": return logLine(ev.text, ev.level, ev.depth);
    case "print": case "rule": case "banner": if (ev.text) printOut(ev.text); return;
    case "markdown": return addBlock(el("div", { class: "msg-ai", html: markdown(ev.text) }, stamp(ev.at)));
    case "code": return addBlock(el("div", { class: "msg-ai" }, ev.title ? el("div", { class: "muted", text: ev.title }) : null, el("pre", {}, el("code", { text: ev.text }))));
    case "diff": return addBlock(diffBlock(ev.text));
    case "table": return addBlock(tableBlock(ev));
    case "tasks": S.status && (S.status.tasks = ev.tasks); if (S.inspTab === "task") renderInspector(); return;
    case "fs_op": case "fs_changed": case "repair": return fsChanged(ev);
    case "term_start": return termStart(ev);
    case "term_output": return termOut(ev.text);
    case "term_end": return termEnd(ev);
  }
}

// ---------------------------------------------------------- conversation --

const convo = () => $("convo-inner");
function nearBottom() { const c = $("convo"); return c.scrollHeight - c.scrollTop - c.clientHeight < 120; }
function scrollDown(force) { if (S.replay) return; const c = $("convo"); if (force || S.stick) c.scrollTop = c.scrollHeight; }
$("convo").addEventListener("scroll", () => { S.stick = nearBottom(); });
S.stick = true;

function clearConvo() { convo().innerHTML = ""; S.turn = null; S.stream = null; setEmpty(true); }
function setEmpty(empty) { $("center").classList.toggle("empty-state", empty); }

function turnBox() {
  if (!S.turn) { S.turn = el("div", { class: "turn" }); (S.sink || convo()).append(S.turn); }
  return S.turn;
}
function addBlock(node) { setEmpty(false); turnBox().append(node); scrollDown(); return node; }

const ADDED = { correction: "Correction to the running task", instruction: "Added to the running task", question: "Asked while working",
  progress: "Asked while working" };
function userMessage(text, atts, command, added) {
  setEmpty(false);
  if (!S.replay) $("resume-card")?.remove();
  S.turn = el("div", { class: "turn" });
  const msg = el("div", { class: "msg-user" });
  if (command) msg.append(el("span", { class: "cmd", text }));
  else msg.append(text.length > 4000 ? text.slice(0, 4000) + " ..." : text);
  for (const a of atts) msg.append(el("div"), el("span", { class: "att", text: a }));
  S.turn.append(msg, el("div", { class: "msg-meta" }, ADDED[added] ? el("span", { text: ADDED[added] }) : null, stamp(S.at)));
  (S.sink || convo()).append(S.turn);
  if (S.stream && !added) S.stream = null;
  scrollDown(true);
}

let renderPending = false;
function streamText(delta) {
  if (!S.stream) {
    S.stream = { raw: "", node: addBlock(el("div", { class: "msg-ai streaming" })) };
  }
  S.stream.raw += delta;
  S.stream.at = S.at;
  if (!renderPending && !S.replay) {
    renderPending = true;
    requestAnimationFrame(() => {
      renderPending = false;
      if (S.stream) { S.stream.node.innerHTML = markdown(S.stream.raw); scrollDown(); }
    });
  }
}
function thinkingText(delta) {
  if (!S.thinking) S.thinking = addBlock(el("div", { class: "thinking", title: "Model reasoning" }));
  S.thinking.textContent += delta;
  S.thinking.scrollTop = S.thinking.scrollHeight;
}
function endStream() {
  if (S.stream) {
    S.stream.node.classList.remove("streaming");
    S.stream.node.innerHTML = markdown(S.stream.raw);
    linkPages(S.stream.node);
    if (!S.stream.raw.trim()) S.stream.node.remove();
    else S.stream.node.append(stamp(S.stream.at));
  }
  S.stream = null; S.thinking = null;
}

function stepsBox() {
  const box = turnBox();
  const last = box.lastElementChild;
  if (last && last.classList.contains("steps")) return last;
  return addBlock(el("div", { class: "steps" }));
}

const stepEls = new Map();
function toolStart(ev) {
  endStream();
  const head = el("div", { class: "step-head", title: ev.at ? `Started ${fullTime(ev.at)}` : "" },
    el("span", { class: "tool", text: ev.name }), el("span", { class: "pv", text: ev.preview || "" }),
    el("span", { class: "sum" }));
  const body = el("div", { class: "step-body" });
  if (ev.args && Object.keys(ev.args).length) body.append(el("pre", { text: JSON.stringify(ev.args, null, 2) }));
  const step = el("div", { class: `step run risk-${ev.risk || "safe"}` + (ev.depth ? " sub" : "") }, head, body);
  head.addEventListener("click", () => step.classList.toggle("open"));
  stepEls.set(ev.id, step);
  stepsBox().append(step);
  scrollDown();
}
function toolResult(ev) {
  const step = stepEls.get(ev.id);
  if (!step) return;
  step.classList.remove("run");
  step.classList.add(ev.ok ? "ok" : "fail");
  step.querySelector(".sum").textContent = `${ev.summary || ""}${ev.elapsed > 1 ? `  ${ev.elapsed.toFixed(1)}s` : ""}`;
  step.querySelector(".progress")?.remove();
  const body = step.querySelector(".step-body");
  if (ev.detail && /^(---|\+\+\+|@@)/m.test(ev.detail)) body.append(diffView(ev.detail));
  else if (ev.content) body.append(el("pre", { text: ev.content }));
  if (!ev.ok) step.classList.add("open");
  if (ev.ok && ev.image && ev.image.path) step.after(imageCard(ev.image));
  if (ev.pdf && ev.pdf.pages) step.after(pdfCard(ev.pdf));
}

// A PDF Jarvis read: every page as a preview, marked by how it was read.
// The latest one is what "page 3" in Jarvis's answer opens.
let lastPdf = null;
function pdfCard(pdf) {
  lastPdf = pdf;
  const grid = el("div", { class: "pdf-pages" });
  for (const p of pdf.pages) {
    const how = p.views && p.views.length
      ? `seen by the vision model${p.views.some((v) => v.cached) ? " (cached)" : ""}`
      : (p.chars == null && p.needs_visual == null ? "" : (p.chars ? "text" : (p.needs_visual ? "NOT READ" : "blank")));
    const pic = el("img", { alt: `Page ${p.page}` });
    const thumb = el("button", { class: `pdf-thumb loading${how === "NOT READ" ? " unread" : ""}`,
      title: p.reason || how, onclick: () => showPdfPage(pdf, p.page) },
      pic, el("span", { class: "pn", text: `Page ${p.page}` }), el("span", { class: "how", text: how }));
    grid.append(thumb);
    pdfPageURL(pdf.path, p.page, 360).then((url) => {
      pic.src = url; pic.onload = () => thumb.classList.remove("loading");
    }).catch((e) => { thumb.classList.remove("loading"); thumb.querySelector(".how").textContent = e.message; });
  }
  const facts = [`${pdf.page_count} page${pdf.page_count === 1 ? "" : "s"}`, pdf.kind,
    pdf.seconds && `${Number(pdf.seconds).toFixed(1)}s`].filter(Boolean).join(", ");
  return el("figure", { class: "pdf-card" }, grid,
    el("figcaption", {},
      el("div", { class: "path", text: pdf.rel || pdf.name }),
      el("div", { class: "muted", text: `${facts}. ${pdf.note || ""}` }),
      pdf.unread && pdf.unread.length ? el("div", { class: "img-error",
        text: `Pages ${pdf.unread.join(", ")} were not read: no vision model was available.` }) : ""));
}

function showPdfPage(pdf, page) {
  const frame = el("div", { class: "img-frame zoomed loading pdf-zoom" });
  const close = () => frame.remove();
  frame.addEventListener("click", close);
  document.addEventListener("keydown", function esc(e) {
    if (e.key === "Escape") { close(); document.removeEventListener("keydown", esc); }
  });
  document.body.append(frame);
  pdfPageURL(pdf.path, page, 1800).then((url) => {
    const pic = el("img", { alt: `${pdf.name}, page ${page}`, src: url });
    pic.onload = () => frame.classList.remove("loading");
    frame.append(pic, el("div", { class: "pdf-zoom-label", text: `${pdf.name} - page ${page} (click or Esc to close)` }));
  }).catch((e) => { frame.classList.remove("loading"); frame.append(el("div", { class: "img-error", text: e.message })); });
}

// "page 3" / "p. 3" / "pages 2-3" in an answer opens that page of the last PDF read.
function linkPages(node) {
  if (!lastPdf) return;
  const pdf = lastPdf, max = pdf.page_count || 0;
  const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
  const texts = [];
  while (walker.nextNode()) if (!walker.currentNode.parentElement.closest("code,pre,a")) texts.push(walker.currentNode);
  const rx = /\b(pages?|p\.)\s*(\d{1,4})/gi;
  for (const t of texts) {
    if (!rx.test(t.data)) continue;
    rx.lastIndex = 0;
    const frag = document.createDocumentFragment();
    let last = 0, m;
    while ((m = rx.exec(t.data))) {
      const n = Number(m[2]);
      if (n < 1 || n > max) continue;
      frag.append(t.data.slice(last, m.index));
      frag.append(el("a", { class: "page-ref", href: "#", text: m[0], title: `Show page ${n} of ${pdf.name}`,
        onclick: (e) => { e.preventDefault(); showPdfPage(pdf, n); } }));
      last = m.index + m[0].length;
    }
    frag.append(t.data.slice(last));
    t.replaceWith(frag);
  }
}

// A long tool's progress (image generation): a bar under the step's header.
function toolProgress(ev) {
  const step = stepEls.get(ev.id);
  if (!step) return;
  let bar = step.querySelector(".progress");
  if (!bar) {
    bar = el("div", { class: "progress" }, el("div", { class: "bar" }, el("i")), el("span", { class: "plabel" }));
    step.querySelector(".step-head").after(bar);
  }
  bar.querySelector(".plabel").textContent = ev.label || "";
  const fill = bar.querySelector("i");
  bar.classList.toggle("indeterminate", ev.fraction == null);
  if (ev.fraction != null) fill.style.width = `${Math.round(ev.fraction * 100)}%`;
}

// The generated picture itself, with what made it and what it cost.
function imageCard(img) {
  const pic = el("img", { alt: img.prompt || img.path });
  const frame = el("div", { class: "img-frame loading" }, pic);
  const facts = [`${img.width}x${img.height}`, img.model, img.steps && `${img.steps} steps`,
    img.seed != null && `seed ${img.seed}`, img.seconds && `${Number(img.seconds).toFixed(1)}s`,
    img.vram_peak_mib && `VRAM peak ${img.vram_peak_mib} MiB`].filter(Boolean);
  const openIt = (reveal) => api("/api/open-image", { path: img.path, reveal }).then((r) => { if (!r.ok) toast(r.error, { error: true }); });
  const card = el("figure", { class: "img-card" }, frame,
    el("figcaption", {},
      el("div", { class: "path", text: img.path, title: "Saved in the project" }),
      el("div", { class: "muted", text: facts.join(", ") }),
      el("div", { class: "row" },
        el("button", { class: "btn", text: "Open", onclick: () => openIt(false) }),
        el("button", { class: "btn quiet", text: "Show in folder", onclick: () => openIt(true) }),
        el("button", { class: "btn quiet", text: "Show in explorer", onclick: () => revealInTree(img.path) }))));
  imageURL(img.path).then((url) => {
    pic.src = url;
    pic.onload = () => { frame.classList.remove("loading"); scrollDown(); };
  }).catch((e) => {
    frame.classList.remove("loading");
    frame.replaceChildren(el("div", { class: "img-error", text: `The image could not be shown: ${e.message}` }));
  });
  pic.addEventListener("click", () => frame.classList.toggle("zoomed"));
  return card;
}
const IMAGE_EXT = /\.(png|jpe?g|webp|gif|bmp)$/i;
function revealInTree(path) {
  let p = parentOf(path);
  while (p) { S.expanded.add(p); p = parentOf(p); }
  S.expanded.add("");
  S.selected = new Set([path]);
  S.focus = path;
  loadTree().then(() => previewFile(path));
}
function toolDenied(ev) {
  const step = stepEls.get(ev.id);
  if (step) { step.classList.remove("run"); step.classList.add("denied"); step.querySelector(".sum").textContent = `not run: ${ev.reason || "denied"}`; }
  else logLine(`${ev.name} not run: ${ev.reason}`, "warn");
}

function logLine(text, level = "info", depth = 0) {
  if (!text) return;
  addBlock(el("div", { class: `logline ${level}` + (depth ? " sub" : ""), text, title: S.at ? fullTime(S.at) : "" }));
}
function printOut(text) { addBlock(el("div", { class: "printout", text })); }

function diffBlock(text) { const d = el("div", { class: "step-body", style: "display:block" }); d.append(diffView(text)); return d; }
function tableBlock(ev) {
  const t = el("table", { class: "tbl" });
  if (ev.title) t.append(el("caption", { text: ev.title }));
  for (const row of ev.rows || []) t.append(el("tr", {}, row.map((c) => el("td", { text: c }))));
  return t;
}

// approvals
const approvalCards = new Map();
function approval(ev) {
  endStream();
  const card = el("div", { class: `approval ${ev.risk === "dangerous" ? "dangerous" : ""}` });
  approvalCards.set(ev.id, card);
  card.append(el("div", {}, el("strong", { text: ev.label || `Allow ${ev.name}?` })));
  card.append(el("div", { class: "mono", text: ev.preview || "" }));
  if (ev.note) card.append(el("div", { class: "muted", text: ev.note }));
  const a = ev.args || {};
  if (a.content || a.new_string || a.command || a.edits) {
    const shown = a.command || a.content || (a.edits ? JSON.stringify(a.edits, null, 2) : `- ${a.old_string}\n+ ${a.new_string}`);
    card.append(el("pre", { class: "mono", text: String(shown).slice(0, 6000) }));
  }
  const answer = (v) => api("/api/approve", { id: ev.id, answer: v }).then((r) => { if (!r.ok) toast(r.error, { error: true }); });
  card.append(el("div", { class: "row" },
    el("button", { class: "btn primary", text: "Allow", onclick: () => answer("yes") }),
    el("button", { class: "btn", text: `Always allow ${ev.name}`, onclick: () => answer("always") }),
    el("button", { class: "btn", text: "Deny", onclick: () => answer("no") }),
    el("button", { class: "btn quiet", text: `Never allow ${ev.name}`, onclick: () => answer("never") })));
  addBlock(card);
  if (S.replay) return;
  scrollDown(true);
  notifyAttention();
}
function approvalDone(ev) {
  const card = approvalCards.get(ev.id);
  if (!card || card.classList.contains("done")) return;
  card.classList.add("done");
  card.querySelector(".row").replaceWith(el("div", { class: "muted", text: { yes: "Allowed", always: "Always allowed", no: "Denied", never: "Never allowed" }[ev.answer] || ev.answer }));
}
function notifyAttention() { if (document.hidden) document.title = `(!) ${S.status?.name || "Jarvis"} - approval needed`; }
document.addEventListener("visibilitychange", () => { if (!document.hidden && S.status) document.title = `${S.status.name} - Jarvis`; });

function turnEnd(ev) {
  endStream();
  if (!S.replay) applyStatus(ev);
  const changes = ev.changes || [];
  if (ev.record && changes.length) {
    const box = el("div", { class: "turn-end" });
    const tag = ev.task_status || (ev.interrupted ? "interrupted" : "");
    box.append(el("div", { class: "hd" }, tag ? el("span", { class: `status-tag ${tag}`, text: tag }) : null,
      el("span", { text: `${changes.length} file${changes.length === 1 ? "" : "s"} changed` }), el("span", { class: "spacer" }),
      el("button", { class: "btn quiet", text: "Show in project map", onclick: () => openMap({ records: [ev.record], mode: "changes" }) })));
    for (const c of changes.slice(0, 40)) {
      box.append(el("div", { class: "chg" }, el("span", { class: "dot", style: `background:${STATUS_COLOR[c.kind]}` }),
        el("span", { text: c.old_path ? `${c.old_path} to ${c.path}` : c.path }), el("span", { class: "muted", text: c.kind }),
        el("a", { text: "Diff", onclick: () => showDiff(ev.record, c.path) })));
    }
    if (changes.length > 40) box.append(el("div", { class: "muted", text: `and ${changes.length - 40} more` }));
    const imp = ev.impact;
    if (imp) {
      const parts = [];
      if (imp.affected.length) parts.push(`${imp.affected.length} dependent file${imp.affected.length === 1 ? "" : "s"} may be affected`);
      if (imp.tests.length) parts.push(`related tests: ${imp.tests.join(", ")}`);
      if (imp.broken.length) parts.push(`${imp.broken.length} broken import${imp.broken.length === 1 ? "" : "s"} in the project`);
      if (parts.length) box.append(el("div", { class: "muted", style: "margin-top:6px", text: parts.join(". ") + "." }));
    }
    addBlock(box);
    if (!S.replay) {
      S.badge += changes.length;
      S.records = null;           // the map shows the newest task by default
      updateBadge();
    }
  } else if (ev.task_status && ev.task_status !== "completed" && ev.task_status !== "") {
    addBlock(el("div", { class: "turn-end" }, el("span", { class: `status-tag ${ev.task_status}`, text: ev.task_status })));
  }
  S.turn = null;
  stepEls.clear(); approvalCards.clear();
  if (S.replay) return;
  renderResume();
  DESK.state = "idle"; DESK.actions = null;          // read again: finished workflows are in the answer
  if (S.inspTab === "desktop") renderInspector();
  scrollDown();
  loadTree();
  loadSessions();
  if (S.inspTab === "changes") renderInspector();
  if (document.hidden) document.title = `(done) ${S.status?.name} - Jarvis`;
}

// The saved history goes through the same functions as live events, so a conversation looks the same after a restart.
function replay(events, sink) {
  const was = { turn: S.turn, stream: S.stream };
  S.replay = true; S.sink = sink; S.turn = null; S.stream = null;
  try {
    for (const ev of events) { try { onEvent(ev); } catch (e) { console.error("history", ev.type, e); } }
  } finally { S.replay = false; S.sink = null; }
  return was;
}
async function loadTranscript() {
  S.buffer = S.buffer || [];
  const res = await api("/api/transcript");
  const waiting = S.buffer || [];
  S.buffer = null;
  if (res.ok && res.events?.length) {
    clearConvo();
    stepEls.clear(); approvalCards.clear();
    S.upto = res.upto || 0;
    const box = document.createDocumentFragment();
    replay(res.events, box);
    const live = S.status?.busy;
    if (!live) endStream();
    convo().append(box);
    if (!live) S.turn = null;
    else if (S.stream) { S.stream.node.innerHTML = markdown(S.stream.raw); }
    // What was asked in an earlier run of Jarvis can no longer be answered.
    for (const [id, card] of approvalCards) if (!(S.status?.approvals || []).includes(id)) approvalDone({ id, answer: "no longer open" });
    S.first = res.first;
    earlierButton(res.more);
    setEmpty(false);
    scrollDown(true);
  } else if (res.ok) showMessages(res);
  waiting.forEach(onEvent);
  renderQueue();
  renderResume();
}
function earlierButton(more) {
  $("earlier")?.remove();
  if (!more) return;
  convo().prepend(el("button", { class: "btn quiet", id: "earlier", text: "Show earlier messages", onclick: async () => {
    const res = await api(`/api/transcript?before=${S.first}`);
    if (!res.ok) { toast(res.error, { error: true }); return; }
    const box = document.createDocumentFragment(), c = $("convo"), below = c.scrollHeight - c.scrollTop;
    const kept = [new Map(stepEls), new Map(approvalCards)];
    const was = replay(res.events, box);
    S.turn = null; endStream();
    S.turn = was.turn; S.stream = was.stream;
    stepEls.clear(); approvalCards.clear();
    kept[0].forEach((v, k) => stepEls.set(k, v)); kept[1].forEach((v, k) => approvalCards.set(k, v));
    $("earlier").after(box);
    S.first = res.first;
    earlierButton(res.more);
    c.scrollTop = c.scrollHeight - below;
  } }));
}

// Messages written while Jarvis works: where each one is, until it is worked on.
function renderQueue() {
  const box = $("queue"), items = S.status?.queue || [];
  box.classList.toggle("hidden", !items.length);
  box.innerHTML = "";
  const act = (id, action) => async () => { const r = await api("/api/queue", { id, action }); if (!r.ok) toast(r.error, { error: true }); };
  const now = ["correction", "instruction", "question"];
  for (const i of items) {
    box.append(el("div", { class: "q-item" },
      el("div", { class: "q-text" }, el("span", { class: "q-said", text: i.text, title: i.text }),
        el("span", { class: "q-where", text: `${i.state === "processing" ? "Working on it" : "Queued"}: ${i.where}. ` }, stamp(i.at))),
      S.status.busy && !now.includes(i.kind) ? el("button", { class: "btn quiet", text: "Add to this task", onclick: act(i.id, "now") }) : null,
      S.status.busy && now.includes(i.kind) ? el("button", { class: "btn quiet", text: "Run separately", onclick: act(i.id, "new_task") }) : null,
      el("button", { class: "btn quiet", text: "Remove", "aria-label": `Remove "${i.text.slice(0, 40)}"`, onclick: act(i.id, "remove") })));
  }
  if (items.length && !S.status.busy) box.append(el("div", { class: "q-item" }, el("div", { class: "q-text" }, el("span", { class: "q-where",
    text: "These messages were not worked on. They start only when you say so." })), el("button", { class: "btn", text: "Start", onclick: act("", "start") })));
}

// An unfinished task says so at the end of the conversation, and only the user starts it again.
const OPEN_STATUS = { interrupted: "was interrupted", unfinished: "is not finished", failed: "stopped with an error", in_progress: "was interrupted", finalizing: "was interrupted before its final check" };
function renderResume() {
  const s = S.status || {};
  $("resume-card")?.remove();
  if (S.replay || S.buffer || s.busy || s.agent !== "ready" || !convo().children.length) return;
  const parked = s.parked || [];
  if (!OPEN_STATUS[s.task_status] && !parked.length) return;
  const card = el("div", { class: "turn-end", id: "resume-card" });
  const line = (status, request, label, onclick) => card.append(el("div", { class: "hd" },
    el("span", { class: "r-what" }, el("b", { text: `This task ${OPEN_STATUS[status] || "is not finished"}: ` }), String(request || "").slice(0, 160)),
    el("span", { class: "spacer" }), el("button", { class: "btn", text: label, onclick })));
  if (OPEN_STATUS[s.task_status]) {
    line(s.task_status, s.task_request, "Continue", async () => { const r = await api("/api/prompt", { text: "continue" }); if (!r.ok) toast(r.error, { error: true }); });
    const open = [...(s.plan?.steps || []).filter((x) => x.status !== "done").map((x) => x.description),
      ...(s.deliverables || []).filter((d) => d.status !== "done").map((d) => `${d.name}: ${d.detail}`)];
    const done = (s.plan?.steps || []).filter((x) => x.status === "done").length;
    if (open.length) card.append(el("div", { class: "muted", text: `${done ? `${done} steps are done. ` : ""}Still open: ${open.slice(0, 4).join("; ")}${open.length > 4 ? ` and ${open.length - 4} more` : ""}.` }));
  }
  for (const p of parked) line(p.status, p.request, "Go back to it", async () => { const r = await api("/api/task/resume", { id: p.id }); if (!r.ok) toast(r.error, { error: true }); });
  convo().append(card);
  scrollDown();
}
function turnLost(ev) {
  endStream();
  for (const step of stepEls.values()) if (step.classList.contains("run")) { step.classList.remove("run"); step.classList.add("denied"); step.querySelector(".sum").textContent = "result unknown"; }
  const card = el("div", { class: "turn-end lost" }, el("b", { text: "Jarvis was closed while it was working on this." }));
  const last = ev.last_done;
  if (last) card.append(el("div", { text: `Last completed step: ${last.name} ${last.preview || ""} (${last.ok ? "ok" : "failed"}${last.at ? `, ${clock(last.at)}` : ""})` }));
  if (ev.running) card.append(el("div", { text: `Was running: ${ev.running.name} ${ev.running.preview || ""}. Its result is not known, and it is not run again by itself.` }));
  addBlock(card);
  S.turn = null; stepEls.clear(); approvalCards.clear();
}
function parkedNote(ev) {
  if (!ev.resumed) logLine(`The unfinished task was set aside: ${String(ev.request || "").slice(0, 160)}`, "notice");
  if (S.replay || !S.status) return;
  S.status.parked = [...(S.status.parked || []).filter((p) => p.id !== ev.id), ...(ev.resumed ? [] : [ev])];
}

// Without saved activity (the model is not running): the plain messages.
function showMessages(res) {
  clearConvo();
  let pendingSteps = [];
  for (const m of res.messages) {
    if (m.role === "user") {
      userMessage(m.content, m.attachments || [], m.content.startsWith("/"));
    } else if (m.role === "assistant") {
      if (m.content.trim()) addBlock(el("div", { class: "msg-ai", html: markdown(m.content) }));
      pendingSteps = [];
      for (const c of m.tool_calls || []) {
        let args = c.arguments;
        if (typeof args === "string") { try { args = JSON.parse(args); } catch { /* keep text */ } }
        const pv = args && typeof args === "object" ? (args.path || args.command || args.pattern || args.query || args.source || "") : "";
        const step = el("div", { class: "step ok" },
          el("div", { class: "step-head" }, el("span", { class: "tool", text: c.name }), el("span", { class: "pv", text: String(pv) }), el("span", { class: "sum" })),
          el("div", { class: "step-body" }, el("pre", { text: typeof args === "string" ? args : JSON.stringify(args, null, 2) })));
        step.firstChild.addEventListener("click", () => step.classList.toggle("open"));
        stepsBox().append(step);
        pendingSteps.push(step);
      }
    } else if (m.role === "tool") {
      const step = pendingSteps.shift();
      if (step) {
        step.querySelector(".sum").textContent = m.content.split("\n")[0].slice(0, 120);
        step.querySelector(".step-body").append(el("pre", { text: m.content }));
        if (/^(error|failed)/i.test(m.content)) { step.classList.remove("ok"); step.classList.add("fail"); }
        // A picture from an earlier turn: the transcript keeps its path.
        const made = (m.tool_name === "generate_image" || step.querySelector(".tool")?.textContent === "generate_image")
          && /^Generated (.+?) \((\d+)x(\d+) PNG, seed (-?\d+), ([^,]+), /.exec(m.content);
        if (made) step.after(imageCard({ path: made[1], width: +made[2], height: +made[3], seed: +made[4], model: made[5] }));
        // A PDF read in an earlier turn: previews again, from the path in its result.
        const read = /^PDF (.+?): (\d+) page\(s\)\. Kind: (\S+)/.exec(m.content);
        if (read) {
          const n = Math.min(+read[2], 200);
          step.after(pdfCard({ path: read[1], rel: read[1], name: read[1].split(/[\\/]/).pop(), kind: read[3],
            page_count: +read[2], pages: Array.from({ length: n }, (_, i) => ({ page: i + 1, views: [] })) }));
        }
      }
    }
  }
  S.turn = null;
  setEmpty(!res.messages.length);
  scrollDown(true);
}
setInterval(refreshStamps, 30000);

// -------------------------------------------------------------- composer --

const promptEl = $("prompt");
function autosize() { promptEl.style.height = "auto"; promptEl.style.height = Math.min(260, promptEl.scrollHeight) + "px"; }
promptEl.addEventListener("input", () => { autosize(); suggest(); });

async function send() {
  const text = promptEl.value.trim();
  if (!text && !S.attachments.length) return;
  const atts = S.attachments.filter((a) => a.id).map((a) => ({ id: a.id }));
  if (S.attachments.some((a) => !a.id)) { toast("Wait for the attachments to finish uploading.", { error: true }); return; }
  // Emptied before the answer comes back: clearing it afterwards erased what was typed in between.
  const sent = S.attachments;
  promptEl.value = ""; autosize(); hideSuggest();
  S.attachments = []; renderAttachments();
  S.stick = true;
  const res = await api("/api/prompt", { text, attachments: atts });
  if (!res.ok) {
    toast(res.error, { error: true });
    promptEl.value = promptEl.value ? `${text}\n${promptEl.value}` : text; autosize();
    S.attachments = [...sent, ...S.attachments]; renderAttachments();
  }
}
$("send-btn").addEventListener("click", send);
attachVoice({ input: promptEl, bar: $("composer-bar"), before: $("send-btn") });
promptEl.addEventListener("keydown", (e) => {
  if (!$("suggest").classList.contains("hidden")) {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); moveSuggest(e.key === "ArrowDown" ? 1 : -1); return; }
    if (e.key === "Tab" || (e.key === "Enter" && S.sugIdx >= 0)) { e.preventDefault(); takeSuggest(); return; }
    if (e.key === "Escape") { hideSuggest(); return; }
  }
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
});
$("pause-btn").addEventListener("click", async () => { const r = await api("/api/pause", {}); if (!r.ok) toast(r.error, { error: true }); });
$("resume-btn").addEventListener("click", () => api("/api/resume", {}));
$("cancel-btn").addEventListener("click", async () => { const r = await api("/api/cancel", {}); if (!r.ok) toast(r.error, { error: true }); });

// slash commands and @file suggestions
S.sugIdx = -1;
function suggest() {
  const v = promptEl.value, pos = promptEl.selectionStart;
  const before = v.slice(0, pos);
  let items = [], kind = null, m;
  if (/^\/[\w-]*$/.test(before)) {
    kind = "cmd";
    const q = before.slice(1).toLowerCase();
    items = S.commands.filter((c) => c.name.startsWith(q)).slice(0, 30)
      .map((c) => ({ value: "/" + c.name + " ", label: "/" + c.name + (c.usage ? " " + c.usage : ""), note: c.summary }));
  } else if ((m = before.match(/(^|\s)@([\w./-]*)$/))) {
    kind = "file";
    const q = m[2].toLowerCase();
    items = [...S.byPath.values()].filter((n) => n.path && !n.ignored && n.path.toLowerCase().includes(q))
      .sort((a, b) => a.path.length - b.path.length).slice(0, 30)
      .map((n) => ({ value: "@" + n.path + " ", label: "@" + n.path, note: n.type === "dir" ? "folder" : "", start: pos - m[2].length - 1 }));
  }
  if (!items.length) return hideSuggest();
  S.sug = { kind, items };
  S.sugIdx = 0;
  const box = $("suggest");
  box.innerHTML = "";
  items.forEach((it, i) => box.append(el("div", { class: i === 0 ? "on" : "", onmousedown: (e) => { e.preventDefault(); S.sugIdx = i; takeSuggest(); } },
    el("b", { text: it.label }), el("span", { text: it.note || "" }))));
  box.classList.remove("hidden");
}
function moveSuggest(d) {
  const box = $("suggest");
  S.sugIdx = (S.sugIdx + d + S.sug.items.length) % S.sug.items.length;
  [...box.children].forEach((c, i) => c.classList.toggle("on", i === S.sugIdx));
  box.children[S.sugIdx].scrollIntoView({ block: "nearest" });
}
function takeSuggest() {
  const it = S.sug.items[S.sugIdx];
  const v = promptEl.value, pos = promptEl.selectionStart;
  if (S.sug.kind === "cmd") promptEl.value = it.value + v.slice(pos);
  else promptEl.value = v.slice(0, it.start) + it.value + v.slice(pos);
  hideSuggest(); promptEl.focus(); autosize();
}
function hideSuggest() { $("suggest").classList.add("hidden"); S.sugIdx = -1; }
promptEl.addEventListener("blur", () => setTimeout(hideSuggest, 120));

export function mention(path) {
  closeMap();
  const v = promptEl.value;
  promptEl.value = (v && !v.endsWith(" ") ? v + " " : v) + "@" + path + " ";
  autosize(); promptEl.focus();
}

// attachments
$("attach-btn").addEventListener("click", () => $("file-input").click());
$("file-input").addEventListener("change", (e) => { addFiles([...e.target.files]); e.target.value = ""; });
const box = $("composer-box");
box.addEventListener("dragover", (e) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); box.classList.add("dragover"); } });
box.addEventListener("dragleave", () => box.classList.remove("dragover"));
box.addEventListener("drop", (e) => {
  box.classList.remove("dragover");
  if (e.dataTransfer.files.length) { e.preventDefault(); addFiles([...e.dataTransfer.files]); return; }
  const p = e.dataTransfer.getData("application/x-jarvis-path");
  if (p) { e.preventDefault(); mention(p); }
});
promptEl.addEventListener("paste", (e) => { const f = [...(e.clipboardData?.files || [])]; if (f.length) { e.preventDefault(); addFiles(f); } });
// Files dropped elsewhere must not navigate the window away.
addEventListener("dragover", (e) => { if (e.dataTransfer.types.includes("Files")) e.preventDefault(); });
addEventListener("drop", (e) => { if (e.dataTransfer.types.includes("Files")) e.preventDefault(); });

async function addFiles(files) {
  for (const f of files) {
    if (f.size > 25 * 1024 * 1024) { toast(`${f.name} is larger than 25 MB.`, { error: true }); continue; }
    const att = { name: f.name, size: f.size, id: null };
    S.attachments.push(att); renderAttachments();
    const res = await upload(f).catch(() => ({ ok: false, error: "upload failed" }));
    if (!res.ok) { toast(`${f.name}: ${res.error}`, { error: true }); S.attachments = S.attachments.filter((a) => a !== att); }
    else att.id = res.id;
    renderAttachments();
  }
}
function renderAttachments() {
  const host = $("attachments");
  host.innerHTML = "";
  for (const a of S.attachments) host.append(el("span", { class: "att", title: `${a.size} bytes` }, a.id ? a.name : `${a.name} (uploading)`,
    el("button", { "aria-label": `Remove ${a.name}`, text: "x", onclick: () => { S.attachments = S.attachments.filter((x) => x !== a); renderAttachments(); } })));
}

// ------------------------------------------------------------ explorer --

async function loadTree() {
  const res = await api("/api/tree");
  if (res.ok === false) return;
  S.tree = res;
  S.byPath = new Map(res.nodes.map((n) => [n.path, n]));
  S.kids = new Map();
  for (const n of res.nodes) {
    if (n.parent === null || n.parent === undefined) continue;
    if (!S.kids.has(n.parent)) S.kids.set(n.parent, []);
    S.kids.get(n.parent).push(n);
  }
  for (const list of S.kids.values()) list.sort((a, b) => (a.type === b.type ? a.name.localeCompare(b.name) : a.type === "dir" ? -1 : 1));
  $("explorer-title").textContent = res.name;
  await loadChanges();
  renderTree();
  map && map.setData(S);
}

export async function loadChanges() {
  const ids = S.records ? S.records.join(",") : "";
  const res = await api("/api/changes" + (ids ? `?ids=${encodeURIComponent(ids)}` : ""));
  if (res.ok === false) return;
  S.history = res.history || [];
  if (!S.records) {
    // Default view: the most recent Jarvis task.
    const latest = S.history.find((h) => h.source === "jarvis" && h.count);
    if (latest && !(res.selected.length === 1 && res.selected[0] === latest.id)) {
      const one = await api(`/api/changes?ids=${encodeURIComponent(latest.id)}`);
      Object.assign(res, one);
    } else if (!latest) { res.statuses = {}; res.impact = null; res.records = []; }
  }
  S.statuses = res.statuses || {};
  S.impact = res.impact;
  S.recordData = res.records || [];
  S.selectedRecords = res.selected || [];
  for (const p of res.impact?.affected || []) if (!S.statuses[p]) S.statuses[p] = { status: "attention" };
}

function statusOf(path) { return S.statuses[path]?.status; }
function folderStatus(path) {
  // A collapsed folder shows the strongest status inside it.
  const rank = { deleted: 4, created: 3, modified: 2, attention: 1 };
  const pre = path ? path + "/" : "";
  let best = null;
  for (const [p, s] of Object.entries(S.statuses))
    if (p.startsWith(pre) && rank[s.status] && (!best || rank[s.status] > rank[best])) best = s.status;
  return best;
}

function ghostsUnder(dir) {
  const out = [];
  for (const [p, s] of Object.entries(S.statuses)) {
    if (s.status === "deleted" && !S.byPath.has(p) && parentOf(p) === dir) out.push({ path: p, name: basename(p), type: "file", ghost: true });
  }
  return out;
}

function renderTree() {
  const host = $("tree");
  const rows = document.createDocumentFragment();
  const walk = (dir, depth) => {
    const list = [...(S.kids.get(dir) || []), ...(S.lazy.get(dir) || []), ...ghostsUnder(dir)];
    for (const n of list) {
      const isDir = n.type === "dir";
      const open = isDir && S.expanded.has(n.path);
      const st = n.ghost ? "deleted" : isDir ? (open ? null : folderStatus(n.path)) : statusOf(n.path);
      const row = el("div", {
        class: "trow" + (S.selected.has(n.path) ? " sel" : "") + (n.ignored || n.lazy ? " ignored" : "") + (n.ghost ? " ghost" : ""),
        role: "treeitem", "aria-expanded": isDir ? String(open) : null, "data-path": n.path, "data-dir": isDir ? "1" : null,
        draggable: n.ghost ? null : "true", style: `padding-left:${8 + depth * 14}px`,
        title: n.ghost ? `${n.path} (deleted)` : n.path,
      }, el("span", { class: "tw", text: isDir ? (open ? "▾" : "▸") : "" }), el("span", { class: "nm", text: n.name }),
      st ? el("span", { class: "st dot", style: `background:${STATUS_COLOR[st]}`, title: st }) : null);
      rows.append(row);
      if (open) walk(n.path, depth + 1);
    }
  };
  walk("", 0);
  host.innerHTML = "";
  host.append(rows);
}

async function toggleDir(path) {
  if (S.expanded.has(path)) S.expanded.delete(path);
  else {
    S.expanded.add(path);
    const n = S.byPath.get(path) || [...S.lazy.values()].flat().find((x) => x.path === path);
    if (n && (n.ignored || n.lazy) && !S.lazy.has(path)) {
      const res = await api(`/api/fs/list?path=${encodeURIComponent(path)}`);
      if (res.ok) S.lazy.set(path, res.nodes.map((x) => ({ ...x, lazy: true })));
    }
  }
  renderTree();
  saveUi();
}
let uiTimer;
function saveUi() {
  clearTimeout(uiTimer);
  const ws = $("workspace").classList;
  uiTimer = setTimeout(() => api("/api/ui", { expanded: [...S.expanded].slice(0, 400), insp: S.inspTab,
    term: !$("terminal").classList.contains("hidden"), files: !ws.contains("no-files"),
    inspector: !ws.contains("no-inspector"), sidebar: !document.body.classList.contains("side-closed") }), 600);
}
function setPanel(cls, show) {
  $("workspace").classList.toggle(cls, !show);
  $("files-btn").classList.toggle("on", !$("workspace").classList.contains("no-files"));
  $("insp-btn").classList.toggle("on", !$("workspace").classList.contains("no-inspector"));
  saveUi();
}
$("files-btn").addEventListener("click", () => setPanel("no-files", $("workspace").classList.contains("no-files")));
$("insp-btn").addEventListener("click", () => { const show = $("workspace").classList.contains("no-inspector"); setPanel("no-inspector", show); if (show) renderInspector(); });
$("sidebar-toggle").addEventListener("click", () => { document.body.classList.toggle("side-closed"); saveUi(); });

const treeEl = $("tree");
treeEl.addEventListener("click", (e) => {
  const row = e.target.closest(".trow");
  if (!row) return;
  const p = row.dataset.path;
  if (e.ctrlKey || e.metaKey) { S.selected.has(p) ? S.selected.delete(p) : S.selected.add(p); }
  else { S.selected = new Set([p]); }
  S.focus = p;
  if (row.dataset.dir) { if (!(e.ctrlKey || e.metaKey)) toggleDir(p); else renderTree(); }
  else { renderTree(); if (!row.classList.contains("ghost")) previewFile(p); else showGhost(p); }
});
treeEl.addEventListener("keydown", (e) => {
  const p = S.focus;
  if (!p) return;
  if (e.key === "F2") { e.preventDefault(); ops.rename(p); }
  else if (e.key === "Delete") { e.preventDefault(); ops.remove([...S.selected]); }
  else if (e.key === "Enter") { e.preventDefault(); S.byPath.get(p)?.type === "dir" ? toggleDir(p) : previewFile(p); }
});
treeEl.addEventListener("contextmenu", (e) => {
  e.preventDefault();
  const row = e.target.closest(".trow");
  const p = row ? row.dataset.path : "";
  if (row && !S.selected.has(p)) { S.selected = new Set([p]); S.focus = p; renderTree(); }
  const isDir = !row || !!row.dataset.dir;
  const sel = [...S.selected].filter(Boolean);
  const items = [];
  if (row && row.classList.contains("ghost")) items.push({ label: "Show what was deleted", run: () => showGhost(p) });
  else if (!row) items.push({ label: "New folder", run: () => ops.mkdir("") });
  else {
    if (!isDir) items.push({ label: "Preview", run: () => previewFile(p) }, { label: "Mention in chat", run: () => mention(p) },
      { label: "Show dependencies", run: () => openMap({ mode: "deps", path: p }) });
    else items.push({ label: "New folder inside", run: () => ops.mkdir(p) }, { label: "Show in project map", run: () => openMap({ mode: "files", focus: p }) },
      { label: "Isolate in project map", run: () => openMap({ mode: "files", isolate: p }) }, { label: "Mention in chat", run: () => mention(p) });
    items.push("-", { label: "Rename", run: () => ops.rename(p) },
      { label: sel.length > 1 ? `Delete ${sel.length} items` : "Delete", danger: true, run: () => ops.remove(sel.length ? sel : [p]) },
      "-", { label: "Copy path", run: () => navigator.clipboard.writeText(p) });
  }
  menu(e.clientX, e.clientY, items);
});
// drag and drop between folders (moves on disk)
treeEl.addEventListener("dragstart", (e) => {
  const row = e.target.closest(".trow");
  if (!row) return;
  const p = row.dataset.path;
  const paths = S.selected.has(p) ? [...S.selected] : [p];
  e.dataTransfer.setData("application/x-jarvis-paths", JSON.stringify(paths));
  e.dataTransfer.setData("application/x-jarvis-path", p);
  e.dataTransfer.effectAllowed = "move";
});
treeEl.addEventListener("dragover", (e) => {
  if (!e.dataTransfer.types.includes("application/x-jarvis-paths")) return;
  const row = e.target.closest(".trow[data-dir]");
  treeEl.querySelectorAll(".drop").forEach((r) => r.classList.remove("drop"));
  if (row && !row.classList.contains("ignored")) { e.preventDefault(); row.classList.add("drop"); }
  else if (!row) e.preventDefault();       // empty space = project root
});
treeEl.addEventListener("dragleave", (e) => { if (!treeEl.contains(e.relatedTarget)) treeEl.querySelectorAll(".drop").forEach((r) => r.classList.remove("drop")); });
treeEl.addEventListener("drop", async (e) => {
  const raw = e.dataTransfer.getData("application/x-jarvis-paths");
  treeEl.querySelectorAll(".drop").forEach((r) => r.classList.remove("drop"));
  if (!raw) return;
  e.preventDefault();
  const row = e.target.closest(".trow[data-dir]");
  await ops.move(JSON.parse(raw), row ? row.dataset.path : "");
});
$("tree-refresh").addEventListener("click", () => { S.lazy.clear(); loadTree(); });
$("tree-newfolder").addEventListener("click", () => ops.mkdir(""));

function fsChanged(ev) {
  if (ev.type === "fs_changed" && ev.source === "external") {
    const n = (ev.added?.length || 0) + (ev.modified?.length || 0) + (ev.deleted?.length || 0) + (ev.renamed?.length || 0);
    if (n) { S.badge += n; updateBadge(); }
  }
  if (ev.fileops) { applyStatus({ ...S.status, fileops: ev.fileops }); }
  clearTimeout(S.treeTimer);
  S.treeTimer = setTimeout(() => { S.lazy.clear(); loadTree(); if (S.inspTab === "changes") renderInspector(); }, 150);
}
ops.setOpsHooks({ afterChange: () => { S.lazy.clear(); loadTree(); } });

// ------------------------------------------------------------ inspector --

document.querySelectorAll("#inspector .tabs button[data-tab]").forEach((b) => b.addEventListener("click", () => setTab(b.dataset.tab)));
$("insp-close").addEventListener("click", () => setPanel("no-inspector", false));
function setTab(tab) {
  S.inspTab = tab;
  if ($("workspace").classList.contains("no-inspector")) setPanel("no-inspector", true);
  document.querySelectorAll("#inspector .tabs button[data-tab]").forEach((b) => b.classList.toggle("on", b.dataset.tab === tab));
  renderInspector();
  saveUi();
}

export async function previewFile(path) {
  S.inspFile = { path, loading: true };
  setTab("file");
  const res = await api(`/api/file?path=${encodeURIComponent(path)}`);
  S.inspFile = { path, ...res };
  if (S.inspTab === "file") renderInspector();
}
export async function showDiff(record, path) {
  S.inspDiff = { record, path, loading: true };
  setTab("diff");
  const res = await api(`/api/diff?record=${encodeURIComponent(record)}&path=${encodeURIComponent(path)}`);
  S.inspDiff = { record, path, ...res };
  if (S.inspTab === "diff") renderInspector();
}
function showGhost(path) {
  const s = S.statuses[path];
  if (s?.task) showDiff(s.task, path);
}

// Desktop control: what Jarvis sees and does on the screen. Pause, Resume and Stop are the same as for any task.
const DESK = { state: "idle", window: "", shot: "", shown: "", actions: null, workflow: null, workflows: [] };
const DESK_COLOR = { verified: "var(--created)", changed: "var(--attention)", "no visible effect": "var(--attention)", failed: "var(--deleted)" };
function controlEvent(ev) {
  if (ev.state) DESK.state = ev.state;
  if (ev.window) DESK.window = ev.window;
  if (ev.shot) DESK.shot = ev.shot;
  if (ev.workflow) DESK.workflow = ev.workflow;
  if (ev.record) {
    if (ev.record.target) DESK.window = ev.record.target;
    if (DESK.actions) {
      const i = DESK.actions.findIndex((r) => r.id === ev.record.id);
      if (i >= 0) DESK.actions[i] = ev.record; else DESK.actions.push(ev.record);
    }
  }
  if (S.inspTab === "desktop") renderDesktop();
}
async function renderDesktop() {
  const body = $("insp-body");
  if (!DESK.actions) {
    const res = await api("/api/control");
    DESK.actions = res.actions || [];
    DESK.workflows = res.workflows || [];
    if (S.inspTab !== "desktop") return;
  }
  const s = S.status || {};
  const doing = DESK.actions.length ? DESK.actions[DESK.actions.length - 1] : null;
  const state = s.paused ? "paused" : s.busy ? DESK.state : "idle";
  const old = body.querySelector(".desk-shot");
  body.innerHTML = "";
  const head = el("div", { class: "desk-head" }, el("span", { class: "dot", style: `background:${s.busy ? "var(--cyan)" : "var(--faint)"}` }),
    el("b", { text: state[0].toUpperCase() + state.slice(1) }), el("span", { class: "spacer" }));
  if (s.busy) {
    head.append(el("button", { class: "btn quiet", text: s.paused ? "Resume" : "Pause", onclick: () => $(s.paused ? "resume-btn" : "pause-btn").click() }),
      el("button", { class: "btn danger", text: "Stop", onclick: () => $("cancel-btn").click() }));
  }
  body.append(head);
  const kv = el("div", { class: "kv" });
  const row = (k, v) => v && kv.append(el("div", {}, el("b", { text: k }), el("span", { text: v })));
  row("window", DESK.window);
  if (s.busy && doing) row("now", doing.action);
  if (doing?.objective) row("purpose", doing.objective);
  if (DESK.workflow) row("workflow", `${DESK.workflow.goal} (${DESK.workflow.done} of ${DESK.workflow.total} steps${DESK.workflow.problem ? `; ${DESK.workflow.problem}` : ""})`);
  body.append(kv);
  if (DESK.shot) {
    const pic = old || el("img", { class: "insp-img desk-shot", alt: "The window Jarvis last looked at" });
    body.append(pic);
    if (DESK.shown !== DESK.shot) {
      const name = DESK.shown = DESK.shot;
      blobURL(`/api/control/shot?name=${encodeURIComponent(name)}`).then((url) => {
        if (pic.src.startsWith("blob:")) URL.revokeObjectURL(pic.src);
        pic.src = url;
      }).catch(() => {});
    }
  }
  if (!DESK.actions.length) body.append(el("div", { class: "empty", text: "Nothing done on the desktop yet. Ask Jarvis to look at the screen or to use an application." }));
  else body.append(el("div", { class: "insp-title", text: "Actions" }));
  for (const r of [...DESK.actions].reverse().slice(0, 60)) {
    const result = r.execution === "executed" ? r.verification : r.execution;
    body.append(el("div", { class: "desk-act", title: r.detail }, el("span", { class: "dot", style: `background:${DESK_COLOR[r.execution === "executed" ? r.verification : r.execution === "attempted" ? "" : "failed"] || "var(--cyan)"}` }),
      el("div", {}, el("div", { text: r.action }), el("div", { class: "muted", text: [result, r.detail].filter(Boolean).join(": ") })),
      el("span", { class: "muted", text: (r.time || "").slice(11, 16) })));
  }
  if (DESK.workflows.length) {
    body.append(el("div", { class: "insp-title", text: "Workflows" }));
    for (const w of [...DESK.workflows].reverse()) body.append(el("div", { class: "desk-act" }, el("span", { class: "dot", style: `background:${{ completed: "var(--created)", failed: "var(--deleted)" }[w.result] || "var(--attention)"}` }),
      el("div", {}, el("div", { text: w.goal || "(no goal given)" }), el("div", { class: "muted", text: `${w.result}, ${w.done} of ${w.total} steps${w.problem ? `: ${w.problem}` : ""}` })), el("span", { class: "muted", text: w.time.slice(11, 16) })));
  }
}

async function renderInspector() {
  if (S.inspTab === "desktop") return renderDesktop();
  const body = $("insp-body");
  body.innerHTML = "";
  const tab = S.inspTab;
  if (tab === "file") {
    const f = S.inspFile;
    if (!f) return body.append(el("div", { class: "empty", text: "Select a file in the explorer or the map to preview it." }));
    body.append(el("div", { class: "insp-title", text: f.path }));
    const n = S.byPath.get(f.path);
    const meta = [n?.language, n?.lines ? `${n.lines} lines` : null, f.size != null ? `${f.size.toLocaleString()} bytes` : null, n?.precision ? `index: ${n.precision}` : null].filter(Boolean).join(", ");
    body.append(el("div", { class: "insp-note" }, meta, " ",
      el("a", { class: "chg", style: "display:inline;color:var(--blue);cursor:pointer", text: "Mention in chat", onclick: () => mention(f.path) }), "  ",
      el("a", { style: "color:var(--blue);cursor:pointer", text: "Dependencies", onclick: () => openMap({ mode: "deps", path: f.path }) })));
    if (f.loading) return;
    if (!f.ok) return body.append(el("div", { class: "empty", text: f.error }));
    if (f.binary && IMAGE_EXT.test(f.path)) {
      const pic = el("img", { class: "insp-img", alt: f.path });
      body.append(pic);
      imageURL(f.path).then((url) => { if (S.inspFile?.path === f.path) pic.src = url; })
        .catch((e) => pic.replaceWith(el("div", { class: "empty", text: `The image could not be shown: ${e.message}` })));
      return;
    }
    if (f.binary) return body.append(el("div", { class: "empty", text: "Binary file; no preview." }));
    body.append(codeView(f.text));
    if (f.truncated) body.append(el("div", { class: "insp-note", text: "Preview truncated." }));
  } else if (tab === "diff") {
    const d = S.inspDiff;
    if (!d) return body.append(el("div", { class: "empty", text: "Choose Diff next to a changed file to see exactly what changed." }));
    body.append(el("div", { class: "insp-title", text: d.path }));
    if (d.loading) return;
    if (!d.ok) return body.append(el("div", { class: "empty", text: d.error }));
    const c = d.change || {};
    body.append(el("div", { class: "insp-note", text: [c.kind, c.old_path ? `from ${c.old_path}` : "", d.note].filter(Boolean).join(". ") }));
    body.append(d.diff ? diffView(d.diff) : el("div", { class: "empty", text: c.kind === "renamed" ? "Moved without content changes." : "No text differences." }));
  } else if (tab === "task") {
    const s = S.status || {};
    const kv = el("div", { class: "kv" });
    const row = (k, v) => v !== undefined && v !== null && v !== "" && kv.append(el("div", {}, el("b", { text: k }), el("span", { text: String(v) })));
    row("state", s.busy ? (s.paused ? "paused" : "working") : "idle");
    const pr = s.progress;
    if (pr) {
      row("steps", `${pr.steps}${pr.segments > 1 ? ` in ${pr.segments} segments` : ""}`);
      row("working time", pr.seconds >= 60 ? `${Math.round(pr.seconds / 60)} min` : `${Math.round(pr.seconds)} s`);
      if (pr.recoveries) row("changes of approach", pr.recoveries);
      if (pr.tests) row("last test run", `${pr.tests[0]} passed, ${pr.tests[1]} failed`);
    }
    row("task", s.task_status);
    row("request", s.task_request);
    row("session", s.title ? `${s.title} (${s.session})` : s.session);
    row("model", s.model); row("provider", s.provider); row("permissions", s.mode);
    row("context", s.context_budget ? `${s.context_used} / ${s.context_budget} tokens` : "");
    row("tools", s.tools); row("background jobs", s.jobs);
    for (const [k, v] of Object.entries(s.stats || {})) row(k, v);
    body.append(kv);
    if ((s.deliverables || []).length) {
      body.append(el("div", { class: "insp-title", text: "Asked for" }));
      for (const d of s.deliverables) body.append(el("div", { class: "plan-step" }, el("span", { class: "dot", title: d.status,
        style: `background:${{ done: "var(--created)", failing: "var(--deleted)" }[d.status] || "var(--faint)"}` }), el("span", { text: `${d.name}: ${d.detail}` })));
    }
    if (s.plan && s.plan.steps) {
      body.append(el("div", { class: "insp-title", text: `Plan: ${s.plan.goal || ""} (${s.plan.summary || ""})` }));
      for (const st of s.plan.steps) body.append(el("div", { class: "plan-step" }, el("span", { class: "dot", style: `background:${{ done: "var(--created)", active: "var(--cyan)", blocked: "var(--deleted)" }[st.status] || "var(--faint)"}`, title: st.status }), el("span", { text: st.description })));
    } else if ((s.tasks || []).length) {
      body.append(el("div", { class: "insp-title", text: "Tasks" }));
      for (const t of s.tasks) body.append(el("div", { class: "plan-step" }, el("span", { class: "dot", style: `background:${{ completed: "var(--created)", in_progress: "var(--cyan)", blocked: "var(--deleted)" }[t.status] || "var(--faint)"}`, title: t.status }), el("span", { text: t.content })));
    }
  } else if (tab === "changes") {
    const res = await api("/api/changes");
    if (S.inspTab !== "changes") return;
    const hist = res.history || [];
    if (!hist.length) return body.append(el("div", { class: "empty", text: "No changes recorded in this project yet. Changes made by Jarvis, by you in the map, and by other programs appear here." }));
    const recs = new Map((res.records || []).map((r) => [r.id, r]));
    for (const h of hist.slice(0, 80)) {
      const item = el("div", { style: "border-bottom:1px solid var(--line-soft);padding:8px 12px" },
        el("div", { style: "display:flex;gap:8px;align-items:baseline" }, el("span", { class: "lbl", text: h.source }),
          el("span", { text: h.request || "(no description)", style: "overflow:hidden;text-overflow:ellipsis;white-space:nowrap" }),
          el("span", { class: "muted", style: "margin-left:auto;white-space:nowrap;font-size:12px", text: timeAgo(h.ended || h.started) })));
      const r = recs.get(h.id);
      for (const c of (r?.changes || []).slice(0, 30)) {
        item.append(el("div", { class: "chg" }, el("span", { class: "dot", style: `background:${STATUS_COLOR[c.kind]}` }),
          el("span", { text: c.old_path ? `${c.old_path} to ${c.path}` : c.path }), el("a", { text: "Diff", onclick: () => showDiff(h.id, c.path) })));
      }
      body.append(item);
    }
  }
}

// ------------------------------------------------------------- terminal --

const term = $("terminal");
function setTerm(open) {
  term.classList.toggle("hidden", !open);
  $("term-btn").classList.toggle("on", open);
  if (open) $("term-in").focus();
  saveUi();
}
$("term-toggle").addEventListener("click", () => setTerm(false));
$("term-btn").addEventListener("click", () => setTerm(term.classList.contains("hidden")));
$("term-clear").addEventListener("click", () => { $("term-out").innerHTML = ""; });
$("term-kill").addEventListener("click", async () => { if (S.termJob) await api("/api/terminal/kill", { job: S.termJob }); });
async function termRun() {
  const cmd = $("term-in").value.trim();
  if (!cmd) return;
  S.termHist.push(cmd); S.termIdx = S.termHist.length;
  $("term-in").value = "";
  const res = await api("/api/terminal/run", { command: cmd });
  if (!res.ok) termOut(`error: ${res.error}\n`);
}
$("term-run").addEventListener("click", termRun);
$("term-in").addEventListener("keydown", (e) => {
  if (e.key === "Enter") termRun();
  else if (e.key === "ArrowUp" && S.termIdx > 0) { S.termIdx--; $("term-in").value = S.termHist[S.termIdx]; e.preventDefault(); }
  else if (e.key === "ArrowDown") { S.termIdx = Math.min(S.termHist.length, S.termIdx + 1); $("term-in").value = S.termHist[S.termIdx] || ""; e.preventDefault(); }
});
function termStart(ev) { S.termJob = ev.job; setTerm(true); $("term-cwd").textContent = ev.cwd; termOut(`> ${ev.command}\n`, "cmdline"); }
function termOut(text, cls) {
  const out = $("term-out");
  const stick = out.scrollHeight - out.scrollTop - out.clientHeight < 40;
  out.append(el("span", { class: cls || "", text: text.endsWith("\n") ? text : text + "\n" }));
  while (out.childNodes.length > 4000) out.firstChild.remove();
  if (stick) out.scrollTop = out.scrollHeight;
}
function termEnd(ev) { termOut(`[exit ${ev.exit}${ev.seconds != null ? `, ${Number(ev.seconds).toFixed(1)}s` : ""}]\n`, "exit"); if (S.termJob === ev.job) S.termJob = null; }

// ------------------------------------------------------- top bar pickers --

async function loadSessions() {
  const res = await api("/api/sessions");
  if (!res.ok) return;
  S.sessions = res.sessions;
  renderSessions();
}
const STATUS_DOT = { completed: "var(--created)", unfinished: "var(--attention)", interrupted: "var(--attention)", failed: "var(--deleted)", in_progress: "var(--cyan)" };
function sessionDate(s) {
  const t = typeof s.created === "number" ? s.created * 1000 : Date.parse(s.created || "") ||
    Date.parse(String(s.id).replace(/^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2}).*/, "$1-$2-$3T$4:$5:$6"));
  if (!t) return "";
  const d = new Date(t);
  return d.toDateString() === new Date().toDateString() ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString([], { month: "short", day: "numeric" });
}
function renderSessions() {
  const host = $("session-list");
  const q = $("session-search").value.trim().toLowerCase();
  host.innerHTML = "";
  const list = (S.sessions || []).filter((s) => !q || (s.title || "").toLowerCase().includes(q));
  for (const s of list) {
    const meta = el("span", { class: "m" });
    if (STATUS_DOT[s.status]) meta.append(el("span", { class: "dot", style: `background:${STATUS_DOT[s.status]}`, title: s.status }));
    meta.append(`${S.status?.name || ""} · ${sessionDate(s)}${s.turns ? ` · ${s.turns} message${s.turns === 1 ? "" : "s"}` : ""}`);
    host.append(el("div", { class: "sess-row" }, el("button", { class: "sess" + (s.current ? " on" : ""), title: s.title || "",
      onclick: async () => { if (s.current) return; const r = await api("/api/session/open", { id: s.id }); if (!r.ok) toast(r.error, { error: true }); } },
    el("span", { class: "t", text: s.title || "New conversation" }), meta),
    el("button", { class: "sess-more", title: "More options", "aria-label": `Options for ${s.title || "New conversation"}`, "aria-haspopup": "menu", text: "\u22ee",
      onclick: (e) => { const r = e.currentTarget.getBoundingClientRect(); e.stopPropagation();
        menu(r.left, r.bottom + 2, [{ label: "Delete chat", danger: true, run: () => deleteSession(s) }]); } })));
  }
  if (!list.length) host.append(el("div", { class: "side-empty", text: q ? "No sessions match." : "No sessions in this project yet." }));
}
async function confirmDelete(title, lines, label) {
  const body = el("div", {}, ...lines.map((t) => el("p", { text: t })));
  return await modal({ title, body, buttons: [{ label, value: true, cls: "danger" }, { label: "Cancel", value: null }] });
}
function dropSessions(ids) {
  S.sessions = (S.sessions || []).filter((s) => !ids.includes(s.id));
  renderSessions();
}
async function deleteSession(s) {
  const yes = await confirmDelete("Delete this chat?", [`"${s.title || "New conversation"}" will be deleted permanently. This cannot be undone.`,
    "Your project files, memories and other chats are not changed."], "Delete chat");
  if (!yes) return;
  const r = await api("/api/session/delete", { id: s.id });
  if (r.ok) { dropSessions([s.id]); toast("Chat deleted."); } else toast(r.error, { error: true });
  loadSessions();
}
async function deleteAllSessions() {
  const project = S.status?.project || "", name = S.status?.name || "this project";
  const yes = await confirmDelete("Delete all chats?", [`Every chat in the project "${name}" will be deleted permanently. This cannot be undone.`,
    "Your project files, memories, settings and the chats of other projects are not changed."], "Delete all chats");
  if (!yes) return;
  const r = await api("/api/session/delete-all", { confirm: true, project });
  if (r.deleted) dropSessions(r.deleted);
  if (r.ok) toast(`${r.deleted.length} chat${r.deleted.length === 1 ? "" : "s"} deleted.`); else toast(r.error, { error: true });
  loadSessions();
}
$("session-search").addEventListener("input", renderSessions);
$("new-session").addEventListener("click", async () => { const r = await api("/api/session/new", {}); if (!r.ok) toast(r.error, { error: true }); else promptEl.focus(); });

async function loadModels() {
  const res = await api("/api/models");
  if (!res.ok) return;
  const sel = $("model-select");
  sel.innerHTML = "";
  for (const m of res.models) sel.append(el("option", { value: m, text: m.length > 38 ? m.slice(0, 36) + "..." : m, title: m }));
  if (res.current) ensureOption(sel, res.current);
}
$("model-select").addEventListener("change", async (e) => {
  const r = await api("/api/model", { name: e.target.value });
  if (!r.ok) { toast(r.error, { error: true }); loadModels(); }
});
$("mode-select").addEventListener("change", async (e) => {
  const r = await api("/api/mode", { mode: e.target.value });
  if (!r.ok) { toast(r.error, { error: true }); applyStatus(S.status); }
});
async function loadCommands() { const r = await api("/api/commands"); if (r.ok) S.commands = r.commands; }

$("project-btn").addEventListener("click", () => pickProject(false));
$("project-chip").addEventListener("click", () => pickProject(false));
$("provider-chip").addEventListener("click", (e) => {
  const s = S.status || {};
  const r = e.currentTarget.getBoundingClientRect();
  menu(r.left, r.bottom + 4, [
    { note: `${PROVIDER_LABEL[s.provider] || s.provider || "Local"} model: ${s.model || "not loaded"}` },
    { label: s.agent === "error" ? "Start the model again" : "Restart the model", run: async () => { const x = await api("/api/agent/reconnect", {}); if (!x.ok) toast(x.error, { error: true }); } },
    { label: "Check the setup (jarvis --doctor)", run: () => { setTerm(true); $("term-in").value = "jarvis --doctor"; termRun(); } },
    "-",
    { label: "Change model or backend in Settings", run: openSettings },
  ]);
});
async function pickProject(required) {
  const st = await api("/api/state");
  const body = el("div");
  const list = el("div", { class: "picker-list" });
  const pathLabel = el("div", { class: "mono", style: "margin-top:10px" });
  let current = "";
  const recent = el("div");
  if ((st.recent || []).length) {
    recent.append(el("div", { class: "muted", text: "Recent projects" }));
    const rl = el("div", { class: "picker-list", style: "max-height:150px" });
    for (const p of st.recent) rl.append(el("div", { text: p, onclick: () => choose(p) }));
    recent.append(rl);
  }
  async function browse(p) {
    const r = await api(`/api/browse?path=${encodeURIComponent(p)}`);
    if (!r.ok) { toast(r.error, { error: true }); return; }
    current = r.path;
    pathLabel.textContent = r.path || "This PC";
    list.innerHTML = "";
    if (r.parent !== null && r.path) list.append(el("div", { class: "muted", text: "..", onclick: () => browse(r.parent) }));
    for (const d of r.dirs) list.append(el("div", { text: d.name, onclick: () => browse(d.path) }));
  }
  let back;
  async function choose(p) {
    const r = await api("/api/project/open", { path: p });
    if (!r.ok) { toast(r.error, { error: true }); return; }
    document.querySelector(".modal-back")?.remove();
    clearConvo();
    if (required) { stream.open((await api("/api/state")).last_event || 0); }
    await loadAll();
  }
  body.append(recent, el("div", { class: "muted", style: "margin-top:10px", text: "Or browse to a folder" }), pathLabel, list);
  await browse(st.last ? parentOf(st.last.replace(/\\/g, "/")).replace(/\//g, "\\") || "" : "");
  const v = await modal({ title: required ? "Open a project folder" : "Switch project", body,
    buttons: [...(required ? [] : [{ label: "Cancel", value: null }]), { label: "Open this folder", value: "open", cls: "primary" }] });
  if (v === "open" && current) await choose(current);
  else if (required && !S.status) pickProject(true);
}

$("settings-btn").addEventListener("click", openSettings);
const EDITABLE = [
  ["provider", "Model backend: local (llama.cpp), ollama or openai_compat"],
  ["model", "Model name; empty picks the best installed model"],
  ["permission_mode", "Default permission mode for new sessions"],
  ["thinking", "Ask the model to reason before answering"],
  ["temperature", "Sampling temperature"],
  ["max_steps", "Most tool steps in one turn"],
  ["command_timeout", "Seconds before a command is stopped"],
  ["probe_tests", "Run the project's tests when verifying"],
  ["memory_enabled", "Keep durable memory between sessions"],
  ["desktop_show_thinking", "Show the model's reasoning in the conversation"],
  ["desktop_mcp", "Connect configured MCP servers in the desktop app"],
  ["desktop_repair_preview", "After a move or rename, preview reference fixes"],
  ["desktop_allow_fileops_while_busy", "Allow moving files while Jarvis is working"],
];
async function openSettings() {
  const res = await api("/api/settings");
  if (!res.ok) { toast(res.error, { error: true }); return; }
  const s = res.settings;
  const body = el("div");
  body.append(el("p", { class: "muted", text: `Saved to ${res.user_settings}. The terminal and the desktop read the same file. Model and provider changes apply after restarting the model.` }));
  const inputs = [];
  for (const [key, help] of EDITABLE) {
    const val = s[key];
    let input;
    if (typeof val === "boolean") { input = el("input", { type: "checkbox" }); input.checked = val; }
    else input = el("input", { class: "input", value: val ?? "", style: "width:220px" });
    inputs.push([key, input, val]);
    body.append(el("label", { style: "display:flex;gap:12px;align-items:center;padding:5px 0;border-bottom:1px solid var(--line-soft)" },
      el("span", { class: "mono", style: "width:250px", text: key }), input, el("span", { class: "muted", text: help })));
  }
  body.append(el("div", { style: "padding:8px 0" }, el("button", { class: "btn", text: "Voice settings\u2026", onclick: voiceSettings })));
  const all = el("details", { style: "margin-top:10px" }, el("summary", { text: "All settings in effect" }),
    el("pre", { class: "mono", style: "max-height:240px;overflow:auto", text: JSON.stringify(s, null, 2) }));
  body.append(all);
  body.append(el("div", { class: "danger-zone" }, el("span", {}, el("b", { text: "Delete all chats" }),
    el("span", { class: "muted", text: `Deletes every chat in ${S.status?.name || "this project"}. Files, memories and settings stay.` })),
    el("button", { class: "btn danger", text: "Delete all chats\u2026", onclick: deleteAllSessions })));
  const v = await modal({ title: "Settings", body, buttons: [
    { label: "Restart model", value: "restart" }, { label: "Cancel", value: null }, { label: "Save", value: "save", cls: "primary" }] });
  if (v === "restart") { const r = await api("/api/agent/reconnect", {}); if (!r.ok) toast(r.error, { error: true }); return; }
  if (v !== "save") return;
  for (const [key, input, old] of inputs) {
    const value = input.type === "checkbox" ? input.checked : (typeof old === "number" ? Number(input.value) : input.value);
    if (value === old || (value === "" && old == null)) continue;
    const r = await api("/api/settings", { key, value });
    if (!r.ok) toast(`${key}: ${r.error}`, { error: true });
  }
  toast("Settings saved.");
}

// ------------------------------------------------------------------ map --

function updateBadge() {
  const b = $("map-badge");
  b.textContent = S.badge > 99 ? "99+" : String(S.badge);
  b.classList.toggle("hidden", S.badge <= 0);
  $("map-btn").title = S.badge > 0 ? `${S.badge} change(s) to review in the project map (M)` : "Open the project map (M)";
}
export function openMap(opts = {}) {
  closeAgents();
  if (opts.records) { S.records = opts.records; }
  $("workspace").classList.add("receded");
  $("map").classList.add("shown");
  $("map").setAttribute("aria-hidden", "false");
  S.badge = 0; updateBadge();
  const go = async () => { if (opts.records) { await loadChanges(); map.setData(S); } if (Object.keys(opts).length) await sysmap.setScope(false); if (sysmap.on) sysmap.shown(); else map.show(opts); };
  go();
}
export function closeMap() {
  if (!$("map").classList.contains("shown")) return;
  $("map").classList.remove("shown");
  $("map").setAttribute("aria-hidden", "true");
  map.hide(); sysmap.stop();
  $("workspace").classList.remove("receded");
  promptEl.focus();
}
$("map-btn").addEventListener("click", () => ($("map").classList.contains("shown") ? closeMap() : openMap()));
addEventListener("keydown", (e) => {
  const typing = /INPUT|TEXTAREA|SELECT/.test(document.activeElement?.tagName) || document.querySelector(".modal-back");
  if (typing) return;
  if (e.key === "m" || e.key === "M") { e.preventDefault(); $("map").classList.contains("shown") ? closeMap() : openMap(); }
  // Escape leaves the map from anywhere in it; on the canvas the map handles it first
  // (unfocus, then clear the selection, then close).
  if (e.key === "Escape" && agentsShown() && !document.querySelector(".menu")) closeAgents();
  if (e.key === "Escape" && $("map").classList.contains("shown") && e.target !== $("map-canvas") && !document.querySelector(".menu")) closeMap();
});

// A click on a conversation, or on anything else that belongs to the workspace, leads back to it.
for (const id of ["session-list", "new-session", "term-btn", "files-btn", "insp-btn"]) $(id).addEventListener("click", closeAgents);

sysmap = new SystemMap({ closeMap, projectShown: () => map.show() });
map = new ProjectMap({
  state: S, api, ops, previewFile, showDiff, mention, closeMap, loadChanges,
  setRecords: async (ids) => { S.records = ids; await loadChanges(); renderTree(); map.setData(S); },
});
boot();
