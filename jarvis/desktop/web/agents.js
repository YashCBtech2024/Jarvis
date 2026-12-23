// The Agents screen: connected agents, their conversations, comparing them, and the way to the shared memory.
// It lies over the coding workspace, which goes on underneath untouched.

import { api, el, markdown, toast, menu, modal, stamp, timeAgo, prompt } from "./core.js";
import { attachVoice } from "./voice.js";
import { MemoryView } from "./agents_memory.js";

const $ = (id) => document.getElementById(id);
const A = { agents: [], providers: [], panels: [], offline: false, view: { kind: "home" }, tab: "talk", chat: null,
  drafts: new Map(), live: new Map(), done: new Set(), models: new Map(), pending: 0 };
const STATE = { connected: ["var(--created)", "Connected"], error: ["var(--deleted)", "Not working"], untested: ["var(--attention)", "Not tested yet"],
  disconnected: ["var(--faint)", "Not connected"], disabled: ["var(--faint)", "Switched off"], signing_in: ["var(--cyan)", "Waiting for sign-in"] };
const CATEGORIES = { preference: "Personal preferences", project: "Projects", knowledge: "Technical knowledge", decision: "Decisions",
  instruction: "Instructions", conversation: "Conversation history" };
const root = $("agents"), side = el("aside", { class: "ag-side", "aria-label": "Agents" }), main = el("div", { class: "ag-main" });
root.append(side, main);
let memory = null;

export const agentsShown = () => root.classList.contains("shown");
const agentOf = (id) => A.agents.find((a) => a.id === id);
const nameOf = (id) => agentOf(id)?.name || "Agent";
const post = (what, body = {}) => api(`/api/agents/${what}`, body);
const compact = (n) => (n < 1000 ? String(n) : n < 1e6 ? `${(n / 1000).toFixed(n < 1e4 ? 1 : 0)}k` : `${(n / 1e6).toFixed(1)}M`);
const usage = (u) => (u.requests ? `${u.requests} request${u.requests === 1 ? "" : "s"}, ${compact(u.input)} in, ${compact(u.output)} out (30 days)` : "");
const dot = (a) => el("span", { class: "dot", style: `background:${STATE[a.state][0]}` });
function failed(r) {
  if (!r.ok) toast(r.error || "That did not work.", { error: true, ms: 9000 });
  return !r.ok;
}

// ------------------------------------------------------------- opening --

export async function openAgents() {
  $("workspace").classList.add("receded");
  root.classList.add("shown");
  document.body.classList.add("agents-open");
  root.setAttribute("aria-hidden", "false");
  $("agents-btn").classList.add("on");
  await load();
  render();
}
export function closeAgents() {
  if (!agentsShown()) return;
  root.classList.remove("shown");
  document.body.classList.remove("agents-open");
  root.setAttribute("aria-hidden", "true");
  $("agents-btn").classList.remove("on");
  $("workspace").classList.remove("receded");
}

async function load() {
  const [r, m] = await Promise.all([api("/api/agents"), api("/api/agents/memory")]);
  if (failed(r)) return;
  Object.assign(A, { agents: r.agents, jarvis: r.jarvis, providers: r.providers, panels: r.panels, offline: r.offline });
  if (m.ok) A.pending = m.counts.pending + m.conflicts;
  if (A.view.kind === "agent" && !agentOf(A.view.id)) A.view = { kind: "home" };
  if (A.view.kind === "home" && A.agents.length) A.view = { kind: "agent", id: A.agents[0].id };
  drawSide();
}

function go(view, tab = "talk", chat = null) {
  Object.assign(A, { view, tab, chat });
  render();
}

function drawSide() {
  const v = A.view;
  const row = (on, run, ...kids) => el("button", { class: "ag-row" + (on ? " on" : ""), onclick: run }, ...kids);
  side.replaceChildren(
    el("div", { class: "ag-back" }, el("button", { class: "btn", title: "Back to the conversation with Jarvis (Esc)", text: "Back to chat", onclick: closeAgents })),
    el("div", { class: "side-head" }, "Agents", el("span", { class: "spacer" }),
      el("button", { class: "btn quiet", text: "Add agent", onclick: () => go({ kind: "add" }) })),
    el("div", { class: "scroll" },
      ...A.agents.map((a) => row(v.kind === "agent" && v.id === a.id, () => go({ kind: "agent", id: a.id }), dot(a),
        el("span", { class: "who" }, el("b", { text: a.name }), el("small", { text: a.state === "connected" ? a.model : STATE[a.state][1] })))),
      A.agents.length ? null : el("div", { class: "side-empty", text: "No agents yet." }),
      el("div", { class: "side-head", text: "Together" }),
      row(v.kind === "compare" && !v.panel, () => go({ kind: "compare" }), el("span", { text: "Compare answers" })),
      row(v.kind === "memory", () => go({ kind: "memory" }), el("span", { text: "Shared memory" }),
        A.pending ? el("span", { class: "count", title: "Waiting for your decision", text: A.pending }) : null),
      A.panels.length ? el("div", { class: "side-head", text: "Earlier comparisons" }) : null,
      ...A.panels.slice(0, 30).map((p) => row(v.panel === p.panel, () => go({ kind: "compare", panel: p.panel }),
        el("span", { class: "who" }, el("b", { text: p.title }), el("small", { text: `${p.agents} agent${p.agents === 1 ? "" : "s"}, ${timeAgo(p.updated)}` }))))));
}

function render() {
  drawSide();
  const v = A.view;
  if (v.kind !== "memory") memory = null;
  if (v.kind === "agent") return agentView(agentOf(v.id));
  if (v.kind === "compare") return v.panel ? panelView(v.panel) : compareView();
  if (v.kind === "memory") {
    memory = new MemoryView(main, { agents: () => A.agents, jarvis: () => A.jarvis, providers: () => A.providers, changed: load });
    return memory.load();
  }
  addView();
}

const head = (title, ...kids) => el("div", { class: "ag-head" }, el("h2", { text: title }), ...kids);
const page = (title, ...kids) => main.replaceChildren(head(title), el("div", { class: "ag-body" }, el("div", { class: "ag-page" }, ...kids)));
function offlineNote() {
  return A.offline ? el("div", { class: "ag-alert" }, "Jarvis is set to work offline. Only agents on this computer can answer.",
    el("small", { text: "Tell Jarvis \"go online\" in the coding workspace to change that." })) : null;
}

// -------------------------------------------------------------- adding --

function addView() {
  page("Add an agent", offlineNote(),
    A.agents.length ? null : el("p", { text: "Talk to other assistants beside Jarvis, compare what they answer, and decide what they may know about you. Your coding session keeps running." }),
    el("div", { class: "providers" }, ...A.providers.map((p) => el("button", { onclick: () => setup(p) }, el("b", { text: p.name }), el("small", { text: p.note })))),
    el("p", { class: "muted", text: "Jarvis itself stays local. An agent sends its conversation, your instructions for it and the memories you gave it to its provider, and nothing else." }));
}

function setup(p) {
  const fresh = { name: p.name, model: p.suggested, base_url: p.id === "custom" ? "http://localhost:1234/v1" : "", auth: "key",
    instructions: "", max_tokens: 8192, has_key: false };
  page(`Connect ${p.name}`, offlineNote(), configForm(p, fresh, null));
}

function configForm(p, a, id) {
  const input = (value, attrs = {}) => el("input", { class: "input", value: value ?? "", autocomplete: "off", spellcheck: "false", ...attrs });
  const keySaved = a.has_key && a.auth === "key";
  const f = { name: input(a.name), model: input(a.model, { list: "ag-models" }), base_url: input(a.base_url),
    max_tokens: input(a.max_tokens, { type: "number", min: 256 }),
    key: input("", { type: "password", autocomplete: "new-password", placeholder: keySaved ? "Saved. Type here to replace it." : "" }),
    instructions: el("textarea", { class: "input", placeholder: "For example: answer briefly, use SI units." }) };
  f.instructions.value = a.instructions;
  const models = el("datalist", { id: "ag-models" }, ...(A.models.get(id) || []).map((m) => el("option", { value: m.id, text: m.name })));
  const status = el("div", { role: "status" }), buttons = el("div", { class: "row" });
  const row = (label, field, help, extra) => el("label", { class: "form-row" }, el("span", { text: label }),
    el("span", {}, field, extra, help ? el("small", { class: "muted", text: help }) : null));
  let auth = a.auth;

  const save = async (then) => {
    const body = { ...(id ? { agent: id } : { provider: p.id }), auth, key: auth === "key" ? f.key.value.trim() : "" };
    for (const k of ["name", "model", "base_url", "instructions", "max_tokens"]) body[k] = f[k].value;
    if (p.auth.includes("none")) body.auth = body.key || (keySaved && f.base_url.value.trim() === a.base_url) ? "key" : "none";
    const r = await post("save", body);
    if (!r.ok) { status.replaceChildren(el("div", { class: "ag-alert", text: r.error })); return; }
    f.key.value = "";
    await load();
    await then(r.agent.id);
  };
  const connect = () => save(async (agent) => {
    status.replaceChildren(el("p", { class: "muted", text: "Testing the connection" }));
    const t = await post("test", { agent });
    A.models.set(agent, t.models || []);
    await load();
    const good = t.ok && !t.note;
    if (good) toast(`${nameOf(agent)} is connected.`);
    go({ kind: "agent", id: agent }, good ? "talk" : "settings");
  });
  const signIn = () => save(async (agent) => {
    failed(await post("signin", { agent }));
    await load();
    go({ kind: "agent", id: agent }, "settings");
  });

  const keyRow = row("API key", f.key, "Kept in the Windows Credential Manager. It is never shown again and never written to a file or log.",
    p.key_url ? el("small", {}, el("button", { class: "link", type: "button", text: `Get a key from ${p.company}`,
      onclick: (e) => { e.preventDefault(); post("open", { page: p.id }); } })) : null);
  const form = el("div", { class: "form" }, models, el("p", { class: "muted", text: p.note }), row("Name", f.name));
  if (p.id === "custom") form.append(row("Address", f.base_url, "Up to and including /v1. Outside this computer it must be https."));
  if (p.auth.includes("chatgpt")) {
    const choose = el("select", { class: "input" }, el("option", { value: "key", text: "API key" }), el("option", { value: "chatgpt", text: "ChatGPT plan" }));
    choose.value = auth;
    choose.addEventListener("change", () => { auth = choose.value; draw(); });
    form.append(row("Connect with", choose));
  }
  form.append(keyRow,
    row("Model", f.model, A.models.has(id) ? "" : id ? "Test the connection to see the models this account may use." : p.id === "custom" ? "Leave it empty to see first which models the server has." : ""),
    row("Instructions", f.instructions, "Sent with every conversation with this agent."),
    row("Longest answer", f.max_tokens, "In tokens; a token is about three quarters of a word."), status, buttons);
  const cancel = () => (id ? go({ kind: "agent", id }) : A.agents.length ? go({ kind: "agent", id: A.agents[0].id }) : go({ kind: "add" }));
  function draw() {
    keyRow.classList.toggle("hidden", auth !== "key");
    const signedIn = id && a.auth === "chatgpt" && a.has_key;
    buttons.replaceChildren(auth === "chatgpt" && !signedIn
      ? el("button", { class: "btn primary", text: "Continue with ChatGPT", onclick: signIn })
      : el("button", { class: "btn primary", text: id ? "Save and test" : "Connect", onclick: connect }),
    el("button", { class: "btn quiet", text: "Cancel", onclick: cancel }));
  }
  draw();
  return form;
}

// ------------------------------------------------------------ one agent --

function agentView(a) {
  if (!a) return addView();
  const tab = (key, text) => el("button", { class: A.tab === key ? "on" : "", text, onclick: () => go(A.view, key, A.chat) });
  const body = el("div", { class: "ag-body" });
  main.replaceChildren(head(a.name, el("span", { class: "state" }, dot(a), STATE[a.state][1]),
    el("span", { class: "ag-use", title: "Requests, and tokens sent and received", text: usage(a.usage) }), el("span", { class: "spacer" }),
    el("div", { class: "seg" }, tab("talk", "Conversation"), tab("access", "Memory access"), tab("settings", "Settings")),
    el("button", { class: "icon-btn", title: "More", "aria-label": "More actions", text: "\u22ef", onclick: (e) => agentMenu(e, a) })), body);
  if (A.tab === "settings") {
    body.append(el("div", { class: "ag-page" }, offlineNote(), problem(a), configForm(A.providers.find((p) => p.id === a.provider), a, a.id)));
  } else if (A.tab === "access") accessTab(body, a);
  else talkTab(body, a);
}

function problem(a) {
  if (a.state === "signing_in") {
    return el("div", { class: "ag-alert calm" }, "Finish signing in to ChatGPT in your browser.",
      el("div", { class: "row" }, el("button", { class: "btn", text: "Cancel sign-in", onclick: () => post("signin/cancel", { agent: a.id }) })));
  }
  if (a.state !== "error") return null;
  return el("div", { class: "ag-alert" }, a.status.error, a.status.detail ? el("small", { text: `The provider said: ${a.status.detail}` }) : null);
}

function agentMenu(e, a) {
  const r = e.currentTarget.getBoundingClientRect();
  menu(r.right - 210, r.bottom + 4, [
    { label: "Test connection", run: () => test(a) },
    { label: a.enabled ? "Switch off" : "Switch on", run: async () => { failed(await post("save", { agent: a.id, enabled: !a.enabled })); await load(); render(); } },
    ...(a.has_key ? [{ label: a.auth === "chatgpt" ? "Sign out" : "Disconnect (forget the key)", run: () => disconnect(a) }] : []),
    "-", { label: "Remove agent\u2026", danger: true, run: () => remove(a) }]);
}
async function test(a) {
  toast(`Testing ${a.name}`, { ms: 1500 });
  const r = await post("test", { agent: a.id });
  if (!failed(r)) {
    A.models.set(a.id, r.models);
    toast(r.note || `${a.name} is connected. ${r.models.length} models are available.`, { error: !!r.note, ms: 9000 });
  }
  await load();
  if (A.view.id === a.id && A.tab === "settings") render(); else redrawState();
}
function tellRevoked(r) {
  if (r.ok && r.revoked === false) toast("Signed out on this computer. OpenAI did not confirm that the session has ended; you can check it in the security settings of ChatGPT.", { error: true, ms: 15000 });
}
async function disconnect(a) {
  const r = await post("disconnect", { agent: a.id });
  if (!failed(r)) { tellRevoked(r); if (r.revoked) toast(`${a.name} is disconnected. Its conversations are still here.`); }
  await load();
  render();
}
async function remove(a) {
  const v = await modal({ title: `Remove ${a.name}?`, body: el("div", {},
    el("p", { text: "This deletes its conversations, its settings and its key from this computer. It cannot be undone." }),
    el("p", { class: "muted", text: "Shared memories stay. Nothing changes in your account at the provider." })),
  buttons: [{ label: "Cancel", value: null }, { label: "Remove agent", value: "yes", cls: "danger" }] });
  if (v !== "yes") return;
  const r = await post("remove", { agent: a.id });
  if (!failed(r)) tellRevoked(r);
  A.view = { kind: "home" };
  await load();
  render();
}
function redrawState() {
  const a = A.view.kind === "agent" && agentOf(A.view.id), old = main.querySelector(".ag-head .state");
  if (!a || !old) return;
  old.replaceChildren(dot(a), STATE[a.state][1]);
  main.querySelector(".ag-use").textContent = usage(a.usage);
}

function accessTab(body, a) {
  const says = (x) => (x.knows ? `${x.knows} ${x.knows === 1 ? "memory is" : "memories are"} shared with it now. As many as fit are sent with each message.`
    : "Nothing is shared with it now.");
  const total = el("p", { text: says(a) });
  const boxes = Object.entries(CATEGORIES).map(([key, label]) => {
    const box = el("input", { type: "checkbox" });
    box.checked = !!a.grants.category[key];
    box.addEventListener("change", async () => {
      const r = await post("memory/grant", { agent: a.id, kind: "category", target: key, allowed: box.checked || null });
      if (failed(r)) { box.checked = !box.checked; return; }
      total.textContent = says(r.agent);
      load();
    });
    return el("label", { class: "check" }, box, label);
  });
  body.append(el("div", { class: "ag-page" }, el("h3", { text: `What ${a.name} may know` }),
    el("p", { class: "muted", text: "Only memories you approved are shared, and none that contradicts another one. Single memories can be given or withheld in the shared memory." }),
    ...boxes, total, el("button", { class: "btn", text: "Open shared memory", onclick: () => go({ kind: "memory" }) })));
}

// --------------------------------------------------------- conversation --

const ARROW = '<svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M8 13V3M3.5 7.5L8 3l4.5 4.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';

/** A message box with a microphone. What was typed is kept while another view is open. */
function composer(placeholder, key, onSend, ...extra) {
  const input = el("textarea", { rows: 1, placeholder, "aria-label": placeholder });
  const btn = el("button", { class: "send", title: "Send (Enter). Shift+Enter adds a line.", "aria-label": "Send", html: ARROW });
  const bar = el("div", { class: "ag-bar" }, ...extra, btn);
  const size = () => { input.style.height = "auto"; input.style.height = Math.min(240, input.scrollHeight) + "px"; };
  const send = async () => {
    const text = input.value.trim();
    if (!text || btn.disabled) return;
    btn.disabled = true;
    const ok = await onSend(text);
    btn.disabled = false;
    if (ok) { input.value = ""; A.drafts.delete(key); size(); }
  };
  input.value = A.drafts.get(key) || "";
  input.addEventListener("input", () => { size(); A.drafts.set(key, input.value); });
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); } });
  btn.addEventListener("click", send);
  const box = el("div", { class: "ag-box" }, input, bar);
  attachVoice({ input, bar, before: btn });
  requestAnimationFrame(size);
  return { box, input };
}

async function talkTab(body, a) {
  const list = el("nav", { class: "ag-chats", "aria-label": "Conversations" });
  const log = el("div", { class: "inner" }), scroll = el("div", { class: "ag-log" }, log);
  const stop = el("button", { class: "btn hidden", text: "Stop", onclick: () => A.chat && post("stop", { chat: A.chat }) });
  const note = a.auth === "chatgpt" && a.has_key
    ? el("span", {}, "Using ChatGPT plan \u00b7 ", el("button", { class: "link", text: "Manage usage", onclick: () => post("open", { page: "chatgpt_usage" }) }))
    : el("span", { text: a.model + (a.knows ? ` \u00b7 knows ${a.knows} shared ${a.knows === 1 ? "memory" : "memories"}` : "") });
  const { box, input } = composer(`Message ${a.name}`, `talk:${a.id}`, async (text) => {
    const r = await post("send", { agent: a.id, text, chat: A.chat || "" });
    if (failed(r)) return false;
    A.chat = r.chat;
    showChat();
    return true;
  }, note, el("span", { class: "spacer" }), stop);
  body.append(el("div", { class: "ag-talk" }, list, el("div", { class: "ag-talkmain" }, scroll, el("div", { class: "ag-compose" }, el("div", { class: "inner" }, box)))));

  async function chatMenu(e, c) {
    menu(e.clientX, e.clientY, [
      { label: "Rename", run: async () => {
        const title = await prompt("Rename conversation", "Name", c.title);
        if (title && !failed(await post("chat/rename", { chat: c.id, title }))) drawList();
      } },
      { label: "Delete", danger: true, run: async () => {
        const v = await modal({ title: "Delete this conversation?", body: el("p", { text: `"${c.title}" is deleted from this computer. It cannot be undone.` }),
          buttons: [{ label: "Cancel", value: null }, { label: "Delete", value: "yes", cls: "danger" }] });
        if (v !== "yes" || failed(await post("chat/delete", { chat: c.id }))) return;
        if (A.chat === c.id) A.chat = null;
        showChat();
      } }]);
  }
  async function drawList() {
    const r = await api(`/api/agents/chats?agent=${a.id}`);
    if (!r.ok || !list.isConnected) return;
    list.replaceChildren(el("button", { class: "ag-row", text: "New conversation", onclick: () => { A.chat = null; showChat(); input.focus(); } }),
      ...r.chats.map((c) => el("div", { class: "sess-row" },
        el("button", { class: "sess" + (c.id === A.chat ? " on" : ""), onclick: () => { A.chat = c.id; showChat(); } },
          el("span", { class: "t", text: c.title }), el("span", { class: "m", text: c.writing ? "Answering" : timeAgo(c.updated) })),
        el("button", { class: "sess-more", text: "\u22ef", "aria-label": "Conversation actions", onclick: (e) => chatMenu(e, c) }))));
  }
  async function showChat() {
    drawList();
    const wanted = A.chat;
    if (!wanted) {
      stop.classList.add("hidden");
      log.replaceChildren(...[problem(a), offlineNote(), a.state === "disconnected" ? el("div", { class: "ag-alert calm" }, "This agent is not connected.",
        el("div", { class: "row" }, el("button", { class: "btn", text: "Open settings", onclick: () => go(A.view, "settings") }))) : null].filter(Boolean));
      return;
    }
    const r = await api(`/api/agents/chat?id=${wanted}`);
    if (!log.isConnected || A.chat !== wanted) return;
    if (!r.ok) { A.chat = null; return showChat(); }
    log.replaceChildren(...r.chat.messages.map((m) => message(m, a.id)));
    stop.classList.toggle("hidden", !r.chat.writing);
    scroll.scrollTop = scroll.scrollHeight;
  }
  body.refresh = showChat;
  if (!A.chat) {
    const r = await api(`/api/agents/chats?agent=${a.id}`);
    if (!log.isConnected) return;
    A.chat = (r.ok && r.chats[0]?.id) || null;
  }
  await showChat();
  if (log.isConnected && a.state !== "disconnected") input.focus();
}

function message(m, agentId) {
  if (m.role === "user") return el("div", { class: "msg-user", text: m.content });
  const text = el("div", { class: "msg-ai" + (m.status === "writing" ? " streaming" : ""), html: markdown(m.content) });
  const box = el("div", {}, text);
  if (m.status === "writing") {
    A.live.set(m.id, { text: m.content, node: text, due: false });
    if (A.done.has(m.id)) setTimeout(refresh, 0);                            // it finished while this was being read
    return box;
  }
  const again = () => el("button", { class: "btn", text: "Try again", onclick: async () => { if (!failed(await post("retry", { chat: m.chat_id }))) refresh(); } });
  if (m.error) {
    const e = m.error, fix = ["no_key", "invalid_key", "signin", "model"].includes(e.kind);
    box.append(el("div", { class: "ag-alert" }, e.error + (e.retry_after ? ` The provider asks to wait ${e.retry_after} seconds.` : ""),
      e.detail ? el("small", { text: `The provider said: ${e.detail}` }) : null,
      el("div", { class: "row" }, e.usage_page ? el("button", { class: "btn primary", text: "Manage usage", onclick: () => post("open", { page: "chatgpt_usage" }) }) : null,
        again(), fix ? el("button", { class: "btn", text: "Open settings", onclick: () => go({ kind: "agent", id: agentId }, "settings") }) : null)));
  } else if (m.status === "stopped" || m.status === "interrupted") {
    box.append(el("div", { class: "ag-foot" }, m.status === "stopped" ? "You stopped this answer." : "Jarvis was closed before this answer was complete.", again()));
  } else if (m.status === "length") box.append(el("div", { class: "ag-foot", text: "The answer reached the longest length set for this agent." }));
  if (!m.content) return box;
  const foot = el("div", { class: "ag-foot" }, stamp(m.at),
    m.input || m.output ? el("span", { title: "Tokens", text: `\u00b7 ${compact(m.input)} in, ${compact(m.output)} out` }) : null,
    m.left_out ? el("span", { title: "The conversation is longer than what is sent along", text: `\u00b7 without the ${m.left_out} oldest messages` }) : null,
    el("button", { class: "btn quiet", text: "Copy", onclick: () => navigator.clipboard.writeText(m.content).then(() => toast("Copied.", { ms: 1500 })) }),
    el("button", { class: "btn quiet", text: "Remember\u2026", onclick: () => remember(m) }),
    A.agents.length > 1 ? el("button", { class: "btn quiet", text: "Have it reviewed\u2026", onclick: (e) => reviewers(e, [m.id], agentId) }) : null);
  if (m.memories.length) {
    const told = el("div", { class: "ag-told hidden" }, ...m.memories.map((x) => el("div", { text: x.content })));
    foot.append(el("button", { class: "btn quiet", text: `${m.memories.length} ${m.memories.length === 1 ? "memory" : "memories"} sent`,
      onclick: () => told.classList.toggle("hidden") }), told);
  }
  box.append(foot);
  return box;
}

async function remember(m) {
  const chosen = String(getSelection()).trim();
  const text = el("textarea", { class: "input", style: "width:100%;min-height:110px" });
  text.value = chosen || (m.content.length <= 400 ? m.content : "");
  const category = el("select", { class: "input" }, ...Object.entries(CATEGORIES).filter(([k]) => k !== "conversation").map(([v, t]) => el("option", { value: v, text: t })));
  category.value = "knowledge";
  const v = await modal({ title: "Add to shared memory", body: el("div", { class: "form" },
    el("p", { class: "muted", text: "One fact, in a sentence that is clear without this conversation." }), text, el("div", { class: "row" }, category)),
  buttons: [{ label: "Cancel", value: null }, { label: "Add", value: "ok", cls: "primary" }] });
  if (!v) return;
  const r = await post("memory/add", { category: category.value, content: text.value, message: m.id });
  if (failed(r)) return;
  toast({ conflict: "Saved. It contradicts another memory; decide in the shared memory which one is right.",
    duplicate: "This was already in the shared memory." }[r.result] || "Saved to the shared memory.");
  load();
}

function reviewers(e, ids, except) {
  const able = A.agents.filter((x) => x.enabled && x.id !== except && x.state !== "disconnected");
  menu(e.clientX, e.clientY, [{ note: ids.length > 1 ? "The question and these answers are sent to:" : "The question and this answer are sent to:" },
    ...(able.length ? able.map((x) => ({ label: x.name, run: async () => {
      const r = await post("review", { ids, agent: x.id });
      if (!failed(r)) go({ kind: "agent", id: x.id }, "talk", r.chat);
    } })) : [{ note: "No other connected agent" }])]);
}

// ------------------------------------------------------------- comparing --

function compareView() {
  const able = A.agents.filter((a) => a.enabled && a.state !== "disconnected");
  if (able.length < 2) {
    return page("Compare answers", offlineNote(), el("p", { text: "Ask several agents the same question and read their answers side by side. This needs two connected agents." }),
      el("button", { class: "btn primary", text: "Add agent", onclick: () => go({ kind: "add" }) }));
  }
  const boxes = able.map((a, i) => { const b = el("input", { type: "checkbox", value: a.id }); b.checked = i < 3; return b; });
  const { box, input } = composer("Ask the same question", "compare", async (text) => {
    const r = await post("compare", { text, ids: boxes.filter((b) => b.checked).map((b) => b.value) });
    if (failed(r)) return false;
    await load();
    go({ kind: "compare", panel: r.panel });
    return true;
  }, el("span", { class: "spacer" }));
  page("Compare answers", offlineNote(), el("p", { text: "Each agent answers in a conversation of its own. None of them sees what another one says." }),
    ...able.map((a, i) => el("label", { class: "check" }, boxes[i], a.name, el("small", { text: a.model }))), el("div", { style: "margin-top:16px" }, box));
  input.focus();
}

async function panelView(panel) {
  const r = await api(`/api/agents/panel?id=${panel}`);
  if (failed(r) || A.view.panel !== panel) return;
  if (!r.chats.length) return go({ kind: "compare" });
  // Only the question they share. An agent may have been asked more since, alone.
  const turn = (c) => { const next = c.messages.findIndex((m, i) => i > 0 && m.role === "user"); return next < 0 ? c.messages : c.messages.slice(0, next); };
  const last = (c) => turn(c).filter((m) => m.role === "assistant" && m.content).at(-1);
  const judged = r.chats.length > 1 && r.chats.every((c) => !c.writing && last(c));
  const judge = judged ? el("button", { class: "btn", text: "Have them judged\u2026", title: "One agent compares these answers",
    onclick: (e) => reviewers(e, r.chats.map((c) => last(c).id), "") }) : null;
  const column = (c) => el("section", { class: "ag-col" }, el("header", {}, nameOf(c.agent_id), el("span", { class: "spacer" }),
    el("button", { class: "btn quiet", text: "Continue", title: "Go on with this agent alone", onclick: () => go({ kind: "agent", id: c.agent_id }, "talk", c.id) })),
  ...turn(c).slice(1).map((m) => message(m, c.agent_id)));
  main.replaceChildren(head(r.chats[0].title, el("span", { class: "spacer" }), judge),
    el("div", { class: "msg-user ag-question", text: r.chats[0].messages[0].content }), el("div", { class: "ag-cols" }, ...r.chats.map(column)));
}

// ---------------------------------------------------------------- events --

function refresh() {
  if (A.view.kind === "agent" && A.tab === "talk") main.querySelector(".ag-body")?.refresh?.();
  else if (A.view.panel) panelView(A.view.panel);
}
let soon;
function loadSoon() {
  clearTimeout(soon);
  soon = setTimeout(async () => { await load(); redrawState(); }, 250);
}

function delta(ev) {
  const live = A.live.get(ev.message);
  if (!live?.node.isConnected) return;
  if (ev.start > live.text.length) { refresh(); return; }                    // a piece was missed: read it whole again
  live.text += ev.text.slice(live.text.length - ev.start);
  if (live.due) return;
  live.due = true;
  requestAnimationFrame(() => {
    live.due = false;
    const pane = live.node.closest(".ag-log, .ag-col");
    const near = pane && pane.scrollHeight - pane.scrollTop - pane.clientHeight < 120;
    live.node.innerHTML = markdown(live.text);
    if (near) pane.scrollTop = pane.scrollHeight;
  });
}

async function signedIn(ev) {
  if (ev.first) {
    await modal({ title: "You're using your ChatGPT plan", body: el("p", { text: "Messages to this agent count towards the usage of your ChatGPT plan. You can see and manage it in ChatGPT." }),
      buttons: [{ label: "Got it", value: "ok", cls: "primary" }] });
    post("notice");
  } else if (ev.ok) toast("Signed in with ChatGPT.");
  else if (ev.detail !== "cancelled") toast(ev.error + (ev.detail ? ` (${ev.detail})` : ""), { error: true, ms: 10000 });
}

export function onAgentsEvent(ev) {
  if (ev.what === "signin") signedIn(ev);
  if (!agentsShown()) return;
  if (ev.what === "delta") delta(ev);
  else if (ev.what === "done") {
    A.done.add(ev.message);
    if (A.live.get(ev.message)?.node.isConnected) refresh();
    A.live.delete(ev.message);
    loadSoon();
  } else if (ev.what === "signin") load().then(() => { if (A.view.kind === "agent" && A.view.id === ev.agent) render(); });
  else if (ev.what === "agents") loadSoon();
  else if (ev.what === "memory") { loadSoon(); memory?.load(); }
  else if (ev.what === "resync") { load().then(refresh); }
}

$("agents-btn").addEventListener("click", () => (agentsShown() ? closeAgents() : openAgents()));
