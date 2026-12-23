// The shared memory browser: import, approve, correct, delete, decide between contradictions, and who may know what.

import { api, el, toast, modal, timeAgo, TOKEN } from "./core.js";

const STATUS = { pending: "Waiting", approved: "Approved", excluded: "Excluded" };
const post = (what, body = {}) => api(`/api/agents/${what}`, body);
const OWN = { you: "You", jarvis: "Jarvis" };

export class MemoryView {
  constructor(main, { agents, jarvis, providers, changed }) {
    Object.assign(this, { agents: () => [jarvis(), ...agents()].filter(Boolean), jarvis, providers, changed, filter: { category: "", status: "", provider: "", query: "", source: "" }, offset: 0,
      chosen: new Set(), open: null, data: null });
    this.list = el("div", { class: "mem-list" });
    this.detail = el("aside", { class: "mem-detail", "aria-label": "Selected memory" });
    main.replaceChildren(el("div", { class: "ag-head" }, el("h2", { text: "Shared memory" }), el("span", { class: "spacer" }),
      el("button", { class: "btn quiet", text: "What Jarvis may use\u2026", onclick: () => this.jarvisAccess() }),
      el("button", { class: "btn quiet", text: "Write a memory", onclick: () => this.write() }), el("button", { class: "btn primary", text: "Import\u2026", onclick: () => this.importDialog() })),
    el("div", { class: "ag-body" }, el("div", { class: "mem" }, this.list, this.detail)));
    this.tools();
  }

  label(provider) { return OWN[provider] || this.providers().find((p) => p.id === provider)?.name || provider; }

  tools() {
    const pick = (key, first, options) => {
      const s = el("select", { class: "input", "aria-label": first }, el("option", { value: "", text: first }), ...options.map(([v, t]) => el("option", { value: v, text: t })));
      s.addEventListener("change", () => { this.filter[key] = s.value; this.restart(); });
      return s;
    };
    const search = el("input", { class: "input", type: "search", placeholder: "Search memories", "aria-label": "Search memories" });
    let wait;
    search.addEventListener("input", () => { clearTimeout(wait); wait = setTimeout(() => { this.filter.query = search.value; this.restart(); }, 200); });
    this.sourcePick = el("select", { class: "input", "aria-label": "Any import", style: "max-width:190px" });
    this.sourcePick.addEventListener("change", () => { this.filter.source = this.sourcePick.value; this.restart(); });
    this.bulk = el("div", { class: "mem-tools hidden" });
    this.rows = el("div");
    this.conflicts = el("div");
    this.list.append(el("div", { class: "mem-tools" }, search, pick("status", "Any status", Object.entries(STATUS)),
      pick("category", "Any category", [["preference", "Personal preferences"], ["project", "Projects"], ["knowledge", "Technical knowledge"], ["decision", "Decisions"],
        ["instruction", "Instructions"], ["conversation", "Conversation history"]]),
      pick("provider", "Any origin", [...this.providers().map((p) => [p.id, p.name]), ["jarvis", "Jarvis"], ["you", "You"]]), this.sourcePick),
    this.bulk, this.conflicts, this.rows);
  }

  restart() { this.offset = 0; this.chosen.clear(); this.load(); }

  async load() {
    const q = new URLSearchParams({ ...this.filter, offset: this.offset });
    const r = await api(`/api/agents/memory?${q}`);
    if (!r.ok) { toast(r.error, { error: true }); return; }
    if (!this.list.isConnected) return;
    this.data = r;
    this.draw();
    if (this.open && !r.memories.some((m) => m.id === this.open.id)) this.open = null;
    if (this.open) this.show(this.open.id); else this.showNothing();
  }

  async act(what, body, done) {
    const r = await post(what, body);
    if (!r.ok) { toast(r.error, { error: true, ms: 9000 }); return false; }
    if (done) toast(typeof done === "function" ? done(r) : done, { ms: 3000 });
    this.chosen.clear();
    await this.load();
    this.changed();
    return true;
  }

  draw() {
    const d = this.data;
    this.sourcePick.replaceChildren(el("option", { value: "", text: "Any import" }), ...d.sources.filter((s) => s.memories && s.kind !== "manual" && s.kind !== "agent_chat")
      .map((s) => el("option", { value: s.id, text: `${s.name}, ${timeAgo(s.imported)}` })));
    this.sourcePick.value = this.filter.source;
    this.conflicts.replaceChildren(...(this.offset || !d.conflict_list.length ? [] : [
      el("p", { style: "margin:14px 18px 8px;font-weight:600", text: `${d.conflict_list.length} ${d.conflict_list.length === 1 ? "contradiction" : "contradictions"} to decide` }),
      ...d.conflict_list.slice(0, 20).map((c) => this.conflict(c))]));
    this.rows.replaceChildren(...d.memories.map((m) => this.row(m)));
    if (!d.memories.length) {
      const filtered = Object.values(this.filter).some(Boolean);
      this.rows.append(el("div", { class: "empty" }, filtered ? "No memory matches." : "Nothing here yet. Import what another assistant knows about you, or write a memory yourself. Imported memories wait for your approval before any agent sees them."));
    }
    if (d.total > d.memories.length || this.offset) {
      this.rows.append(el("div", { class: "mem-tools" }, el("span", { class: "muted", text: `${this.offset + 1} to ${this.offset + d.memories.length} of ${d.total}` }), el("span", { class: "spacer" }),
        el("button", { class: "btn", text: "Previous", disabled: !this.offset, onclick: () => { this.offset = Math.max(0, this.offset - 100); this.load(); this.list.scrollTop = 0; } }),
        el("button", { class: "btn", text: "Next", disabled: this.offset + 100 >= d.total, onclick: () => { this.offset += 100; this.load(); this.list.scrollTop = 0; } })));
    }
    this.drawBulk();
  }

  row(m) {
    const box = el("input", { type: "checkbox", "aria-label": "Select" });
    box.checked = this.chosen.has(m.id);
    box.addEventListener("click", (e) => { e.stopPropagation(); box.checked ? this.chosen.add(m.id) : this.chosen.delete(m.id); this.drawBulk(); });
    const where = [this.data.categories[m.category], m.providers.map((p) => this.label(p)).join(", "), m.project].filter(Boolean).join(" \u00b7 ");
    return el("div", { class: "mem-row" + (this.open?.id === m.id ? " on" : ""), "data-id": m.id, tabindex: 0, onclick: () => this.show(m.id), onkeydown: (e) => { if (e.key === "Enter") this.show(m.id); } },
      box, el("div", {}, el("div", { class: "c", text: m.content }), el("div", { class: "m", text: where })),
      el("span", { class: `lbl ${m.conflict ? "conflict" : m.status}`, text: m.conflict ? "Contradiction" : STATUS[m.status] }));
  }

  drawBulk() {
    const d = this.data, n = this.chosen.size, waiting = this.filter.status === "pending" || !this.filter.status ? d.counts.pending : 0;
    const set = (ids, status) => this.act("memory/status", { ...ids, status }, (r) => `${r.changed} ${STATUS[status].toLowerCase()}.`);
    let kids = [];
    if (n) {
      const ids = { ids: [...this.chosen] };
      kids = [el("span", { text: `${n} selected` }), el("button", { class: "btn", text: "Approve", onclick: () => set(ids, "approved") }), el("button", { class: "btn", text: "Exclude", onclick: () => set(ids, "excluded") }),
        el("button", { class: "btn danger", text: "Delete\u2026", onclick: () => this.remove(ids, n) })];
    } else if (this.filter.status === "pending" && d.total > 1) {
      const all = { matching: { ...this.filter } };
      kids = [el("span", { text: `${d.total} waiting here` }), el("button", { class: "btn", text: `Approve all ${d.total}`, onclick: () => set(all, "approved") }),
        el("button", { class: "btn", text: "Exclude all", onclick: () => set(all, "excluded") }), el("button", { class: "btn danger", text: "Delete all\u2026", onclick: () => this.remove(all, d.total) })];
    } else if (waiting && !this.filter.status) {
      kids = [el("span", { text: `${waiting} imported ${waiting === 1 ? "memory waits" : "memories wait"} for your approval.` })];
    }
    this.bulk.classList.toggle("hidden", !kids.length);
    this.bulk.replaceChildren(...kids);
  }

  async remove(ids, n) {
    const v = await modal({ title: n === 1 ? "Delete this memory?" : `Delete ${n} memories?`, body: el("div", {}, el("p", { text: "They are deleted from this computer and cannot be brought back from here." }),
      el("p", { class: "muted", text: "Importing the same file again does not bring them back either, unless you ask for it. The memory of the original assistant is not changed." })),
    buttons: [{ label: "Cancel", value: null }, { label: "Delete", value: "yes", cls: "danger" }] });
    if (v === "yes") { this.open = null; await this.act("memory/delete", ids, (r) => `${r.changed} deleted.`); }
  }

  conflict(c) {
    const side = (m) => el("div", {}, el("div", { text: m.content }), el("div", { class: "muted", style: "font-size:12px;margin-top:6px", text: m.sources.map((s) => `${this.label(s.provider)}${s.said ? `, ${s.said}` : ""}`).join("; ") }),
      el("button", { class: "btn", style: "margin-top:8px", text: "This one is right", onclick: () => this.act("memory/resolve", { a: c.a.id, b: c.b.id, keep: m.id }, "The other one is excluded, not deleted.") }));
    return el("div", { class: "mem-conflict" }, el("div", { class: "muted", text: `${c.reason} Neither is shared until you decide.` }), el("div", { class: "pair" }, side(c.a), side(c.b)),
      el("button", { class: "btn quiet", text: "Both are right", onclick: () => this.act("memory/resolve", { a: c.a.id, b: c.b.id, keep: "both" }) }));
  }

  showNothing() {
    this.detail.replaceChildren(el("p", { class: "muted", text: "Choose a memory to see where it comes from, correct it, and decide which agents may know it." }));
  }

  async show(id) {
    const r = await api(`/api/agents/memory/item?id=${id}`);
    if (!r.ok) { this.open = null; this.showNothing(); return; }
    const m = this.open = r.memory;
    this.list.querySelectorAll(".mem-row").forEach((n) => n.classList.toggle("on", n.dataset.id === id));
    const text = el("textarea", { class: "input", "aria-label": "Memory" });
    text.value = m.content;
    const category = el("select", { class: "input" }, ...Object.entries(this.data.categories).map(([v, t]) => el("option", { value: v, text: t })));
    category.value = m.category;
    const set = (status) => this.act("memory/status", { ids: [m.id], status });
    const agents = this.agents().map((a) => {
      const own = m.agents[a.id], from = !!a.grants.category[m.category], box = el("input", { type: "checkbox" });
      box.checked = own ?? from;
      box.addEventListener("change", async () => {
        const allowed = box.checked === from ? null : box.checked;             // the same as its category needs no exception
        const g = await post("memory/grant", { agent: a.id, kind: "memory", target: m.id, allowed });
        if (!g.ok) toast(g.error, { error: true });
        await this.changed();
        this.show(m.id);
      });
      return el("label", { class: "check" }, box, a.name, el("small", { text: own === undefined ? (from ? "through its category" : "") : own ? "only this memory" : "withheld" }));
    });
    const blocked = m.conflict ? "It is shared with nobody until the contradiction is decided." : m.status !== "approved" ? "It is shared with nobody until you approve it." : "";
    this.detail.replaceChildren(...[text,
      el("div", { class: "row" }, category, el("button", { class: "btn", text: "Save changes", onclick: () => this.act("memory/edit", { id: m.id, content: text.value, category: category.value }, "Saved. The earlier text is kept in its history.") })),
      el("div", { class: "row" }, m.status !== "approved" ? el("button", { class: "btn primary", text: "Approve", onclick: () => set("approved") }) : null,
        m.status !== "excluded" ? el("button", { class: "btn", text: "Exclude", title: "Keep it, but share it with no agent", onclick: () => set("excluded") }) : null,
        el("button", { class: "btn danger", text: "Delete\u2026", onclick: () => this.remove({ ids: [m.id] }, 1) })),
      el("h3", { text: "Who may know it" }), blocked ? el("p", { class: "muted", text: blocked }) : null, ...(agents.length ? agents : [el("p", { class: "muted", text: "No agents are connected yet." })]),
      el("h3", { text: m.sources.length === 1 ? "Origin" : `Origins (${m.sources.length})` }),
      ...m.sources.map((s) => el("div", { class: "mem-src" }, el("b", { text: this.label(s.provider) }), `: ${s.kind_text}`,
        el("div", { class: "muted", text: [s.name, s.conversation && `"${s.conversation}"`, s.said && `dated ${s.said}`, `added ${timeAgo(s.imported)}`].filter(Boolean).join(", ") }),
        s.note ? el("div", { class: "muted", text: s.note }) : null, s.original !== m.content ? el("pre", { text: s.original }) : null)),
      m.history.length ? el("h3", { text: "History" }) : null,
      ...m.history.map((h) => el("div", { class: "mem-src" }, `${{ edited: "Changed", ...STATUS }[h.action] || h.action}, ${timeAgo(h.at)}`, h.action === "edited" ? el("div", { class: "muted", text: `Before: ${h.before.content}` }) : null))].filter(Boolean));
  }

  /** Jarvis's own assistant: which categories it may use. Kept apart from what any external agent may know. */
  async jarvisAccess() {
    const j = this.jarvis();
    if (!j) return;
    const boxes = Object.entries(this.data.categories).map(([key, label]) => {
      const box = el("input", { type: "checkbox", value: key });
      box.checked = !!j.grants.category[key];
      return [box, el("label", { class: "check" }, box, label)];
    });
    const v = await modal({ title: "What Jarvis may use", body: el("div", { class: "form" },
      el("p", { class: "muted", text: "Jarvis's own assistant runs on this computer, so nothing it reads leaves it. Of the approved memories in these categories it uses only the few that fit what you ask, and says where each comes from. Memories you withhold from Jarvis one by one stay withheld." }),
      ...boxes.map(([, row]) => row), el("p", { class: "muted", text: `It may use ${j.knows} ${j.knows === 1 ? "memory" : "memories"} now. What it proposes to keep waits for your approval here.` })),
    buttons: [{ label: "Cancel", value: null }, { label: "Save", value: "ok", cls: "primary" }] });
    if (!v) return;
    for (const [box] of boxes) {
      if (box.checked === !!j.grants.category[box.value]) continue;
      const g = await post("memory/grant", { agent: "jarvis", kind: "category", target: box.value, allowed: box.checked });
      if (!g.ok) { toast(g.error, { error: true }); break; }
    }
    await this.changed();
    toast("Saved. It applies from Jarvis's next answer.");
    if (this.open) this.show(this.open.id);
  }

  async write() {
    const text = el("textarea", { class: "input", style: "width:100%;min-height:110px", placeholder: "For example: I use SI units in all calculations." });
    const category = el("select", { class: "input" }, ...Object.entries(this.data.categories).filter(([k]) => k !== "conversation").map(([v, t]) => el("option", { value: v, text: t })));
    const v = await modal({ title: "Write a memory", body: el("div", { class: "form" }, text, el("div", { class: "row" }, category)), buttons: [{ label: "Cancel", value: null }, { label: "Save", value: "ok", cls: "primary" }] });
    if (v) await this.act("memory/add", { category: category.value, content: text.value }, (r) => ({ duplicate: "There is already a memory that says this.", conflict: "Saved. It contradicts another memory." }[r.result] || "Saved."));
  }

  // -- import -----------------------------------------------------------------------------------------

  async importDialog() {
    const file = el("input", { type: "file", accept: ".zip,.json,.md,.txt,.html" });
    const from = el("select", { class: "input" }, ...this.providers().map((p) => el("option", { value: p.id, text: p.name })));
    const paste = el("textarea", { class: "input", style: "width:100%;min-height:90px", placeholder: "Paste what the assistant wrote" });
    const step = (title, text) => el("p", {}, el("b", { text: `${title}: ` }), text);
    const body = el("div", { class: "form import" },
      el("p", { text: "Jarvis reads what you exported yourself. No provider lets another program read an assistant's private memory, so Jarvis does not claim to have it." }),
      el("h3", { text: "A file" }), file,
      el("details", {}, el("summary", { text: "Where to get one" }),
        step("ChatGPT", "Settings, Data controls, Export data. OpenAI sends a link to a .zip with your conversations. Saved memories are not part of it as such."),
        step("Claude", "Settings, Export memory gives its memory as a .zip. Settings, Privacy, Export data gives your conversations."),
        step("Gemini", "Google Takeout, My Activity, Gemini Apps, with the format set to JSON."),
        step("Anything else", "A text or Markdown list with one memory per line, or a JSON list.")),
      el("h3", { text: "Or text an assistant wrote about its memory" }), el("div", { class: "row" }, el("span", { class: "muted", text: "From" }), from), paste,
      el("p", { class: "muted", text: "Ask the assistant: \"Write out everything you remember about me, one entry per line, as [date saved, if available] - memory content.\" Its answer may be incomplete, and is marked as such." }),
      el("h3", { text: "Or Jarvis's own memory" }), el("label", { class: "check" }, this.own = el("input", { type: "checkbox" }), "Copy what Jarvis remembers. Its own memory is not changed."));
    const v = await modal({ title: "Import memories", body, buttons: [{ label: "Cancel", value: null }, { label: "Import", value: "ok", cls: "primary" }] });
    if (!v) return;
    if (file.files[0]) await this.upload(file.files[0], from.value, false);
    if (paste.value.trim()) this.report(await post("import/text", { text: paste.value, provider: from.value }));
    if (this.own.checked) this.report(await post("import/jarvis"));
    if (!file.files[0] && !paste.value.trim() && !this.own.checked) toast("Choose a file or paste a text first.");
  }

  async upload(file, provider, again) {
    const note = toast(`Reading ${file.name}`, { ms: 600000 });
    let r;
    try {
      const res = await fetch(`/api/agents/import?provider=${provider}${again ? "&again=1" : ""}`, { method: "POST", body: file,
        headers: { "X-Jarvis-Token": TOKEN, "X-File-Name": encodeURIComponent(file.name), "Content-Type": "application/octet-stream" } });
      r = await res.json();
    } catch { r = { ok: false, error: "The file could not be sent to Jarvis." }; }
    note.remove();
    if (r.known && !again) {
      const v = await modal({ title: "This file was imported already", body: el("p", { text: `It was imported ${timeAgo(r.imported)}. Importing it again also brings back memories from it that you deleted.` }),
        buttons: [{ label: "Cancel", value: null }, { label: "Import again", value: "ok" }] });
      return v ? this.upload(file, provider, true) : null;
    }
    return this.report(r);
  }

  async report(r) {
    if (!r.ok) { toast(r.error, { error: true, ms: 12000 }); return; }
    const line = (n, text) => (n ? el("li", { text: `${n} ${text}` }) : null);
    const fresh = r.added + r.conflict;
    await this.load();
    this.changed();
    await modal({ title: "Import finished", body: el("div", {},
      ...r.sources.map((s) => el("p", {}, el("b", { text: this.label(s.provider) }), `: ${s.kind_text}${s.conversations ? `, ${s.conversations} conversation${s.conversations === 1 ? "" : "s"}` : ""}`)),
      el("ul", {}, line(fresh, "new, waiting for your approval"), line(r.conflict, "of them contradict another memory"), line(r.duplicate, "already known; the origin was added"),
        line(r.deleted_before, "left out because you deleted them before"), line(r.secret, "left out because they look like a password or key")),
      ...r.notes.map((n) => el("p", { class: "muted", text: n }))), buttons: [{ label: "OK", value: "ok", cls: "primary" }] });
  }
}
