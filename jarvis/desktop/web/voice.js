// Voice input for a message box: a microphone button, and a strip that shows a running recording. The backend records
// and recognises; the words land in the box, where they can be changed before anything is sent.

import { api, el, toast, modal } from "./core.js";

const svg = (body, size = 18) => {
  const s = el("span", { class: "ico", "aria-hidden": "true" });
  s.innerHTML = `<svg width="${size}" height="${size}" viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`;
  return s;
};
const MIC = '<rect x="6.5" y="2" width="5" height="8.5" rx="2.5"/><path d="M4 8.5a5 5 0 0010 0M9 13.5V16"/>';
let active = null;                                     // one recording in the whole window

const time = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;

/** Puts the words where the cursor is, with a space where one is missing. */
export function insertText(input, words) {
  const { value, selectionStart: a = value.length, selectionEnd: b = value.length } = input;
  const before = value.slice(0, a), after = value.slice(b);
  const text = (before && !/\s$/.test(before) ? " " : "") + words + (after && !/^\s/.test(after) ? " " : "");
  input.value = before + text + after;
  input.focus();
  input.setSelectionRange(a + text.length, a + text.length);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

export function attachVoice({ input, bar, before }) {
  const btn = el("button", { class: "icon-btn mic-btn", type: "button", title: "Speak instead of typing. Right-click for voice settings.", "aria-label": "Voice input" }, svg(MIC));
  bar.insertBefore(btn, before);
  const dot = el("span", { class: "rec-dot" }), what = el("span", { class: "rec-what" }), clock = el("span", { class: "mono rec-time" });
  const level = el("span", { class: "rec-level", "aria-hidden": "true" }, ...Array.from({ length: 14 }, () => el("i")));
  const cancel = el("button", { class: "btn quiet", type: "button", text: "Cancel", title: "Throw the recording away (Esc)" });
  const stop = el("button", { class: "btn", type: "button", text: "Stop", title: "Stop and turn into text (Enter)" });
  const strip = el("div", { class: "rec-strip hidden", role: "status" }, dot, what, clock, level, el("span", { class: "spacer" }), cancel, stop);
  bar.parentElement.insertBefore(strip, bar);
  let id = null, timer = null, phase = "idle", heard = false;

  function show(next) {
    phase = next;
    active = next === "idle" ? null : api_;
    strip.classList.toggle("hidden", next === "idle" || next === "starting");
    strip.classList.toggle("busy", next === "transcribing");
    btn.classList.toggle("on", next === "recording" || next === "starting");
    btn.setAttribute("aria-pressed", String(next === "recording"));
    stop.classList.toggle("hidden", next === "transcribing");
    what.textContent = next === "transcribing" ? "Turning speech into text" : "Listening";
    if (next === "recording") { clock.textContent = "0:00"; heard = false; }
    if (next === "idle") { clearTimeout(timer); id = null; }
  }

  async function tick() {
    const mine = id;
    const r = await api(`/api/voice/tick?id=${mine}`);
    if (phase !== "recording" || id !== mine) return;
    if (r.ok && r.state === "recording") {
      clock.textContent = time(r.seconds);
      heard = heard || r.peak > 0.01;
      if (!heard && r.seconds > 4) what.textContent = "Nothing heard yet. Is the microphone muted?";
      else what.textContent = "Listening";
      // Loudness is felt in steps, not in parts: -50 dB is quiet, 0 dB is as loud as it gets.
      const lit = Math.round(Math.max(0, Math.min(1, 1 + 20 * Math.log10(r.level || 1e-5) / 50)) * 14);
      [...level.children].forEach((bar_, i) => bar_.classList.toggle("on", i < lit));
      if (r.full || r.error) return finish();
    } else if (r.ok) { show("idle"); toast("The recording was ended.", { error: true }); return; }
    timer = setTimeout(tick, 120);
  }

  async function begin() {
    if (active) { toast("A recording is already running."); return; }
    show("starting");
    const r = await api("/api/voice/start", {});
    if (!r.ok) {
      show("idle");
      toast(r.error, { error: true, ms: 12000, action: "Voice settings", onAction: voiceSettings });
      return;
    }
    id = r.id;
    show("recording");
    tick();
  }

  async function finish() {
    if (phase !== "recording") return;
    const mine = id;
    show("transcribing");
    const r = await api("/api/voice/stop", { id: mine });
    if (id !== mine) return;                          // cancelled meanwhile
    show("idle");
    if (r.ok) {
      insertText(input, r.text);
      if (r.warning) toast(r.warning, { error: true });
    } else if (r.error) toast(r.error, { error: true, ms: 9000, ...(r.kind === "silent" || r.kind === "engine" ? { action: "Voice settings", onAction: voiceSettings } : {}) });
  }

  async function drop() {
    const mine = id;
    if (phase === "idle" || phase === "starting") return;
    show("idle");
    input.focus();
    await api("/api/voice/cancel", { id: mine });
  }

  btn.addEventListener("click", () => (phase === "recording" ? finish() : phase === "idle" ? begin() : null));
  btn.addEventListener("contextmenu", (e) => { e.preventDefault(); voiceSettings(); });
  stop.addEventListener("click", finish);
  cancel.addEventListener("click", drop);
  const api_ = { cancel: drop, finish, get phase() { return phase; } };
  return api_;
}

addEventListener("keydown", (e) => {
  if (!active) return;
  if (e.key === "Escape") { e.preventDefault(); e.stopImmediatePropagation(); active.cancel(); }
  else if (e.key === "Enter" && !e.shiftKey && active.phase === "recording") { e.preventDefault(); e.stopImmediatePropagation(); active.finish(); }
}, true);
addEventListener("pagehide", () => active?.cancel());

export async function voiceSettings() {
  const r = await api("/api/voice");
  if (!r.ok) { toast(r.error, { error: true }); return; }
  const pick = (options, value) => {
    const s = el("select", { class: "input" }, ...options.map(([v, t]) => el("option", { value: v, text: t })));
    if (value && !options.some(([v]) => v === value)) s.append(el("option", { value, text: `${value} (not found)` }));
    s.value = value || "";
    return s;
  };
  const language = pick(Object.entries(r.engine.languages), r.settings.language || "auto");
  const device = pick([["", "Windows default"], ...r.microphone.devices.map((d) => [d, d])], r.settings.device);
  const model = pick([["", `Default: ${r.engine.models[0]?.name || "none installed"}`], ...r.engine.models.map((m) => [m.id, m.name])], r.settings.model);
  const row = (label, field, help) => el("label", { class: "form-row" }, el("span", { text: label }), el("span", {}, field, help ? el("small", { class: "muted", text: help }) : null));
  const body = el("div", { class: "form" },
    el("p", { class: "muted", text: "Speech is recognised on this computer. Nothing is sent anywhere, and the recording is deleted once it is text." }),
    !r.engine.ready ? el("p", { class: "note-error", text: r.engine.error }) : null,
    !r.microphone.ok ? el("p", { class: "note-error", text: r.microphone.error }) : null,
    row("Language", language, "Choosing the language is quicker and safer than detecting it, above all for short sentences."),
    row("Microphone", device), row("Recognition", model, "High accuracy understands accents and other languages better, and takes about three times as long."));
  const v = await modal({ title: "Voice settings", body, buttons: [{ label: "Cancel", value: null }, { label: "Save", value: "save", cls: "primary" }] });
  if (v !== "save") return;
  const s = await api("/api/voice/settings", { voice_language: language.value, voice_device: device.value, voice_model: model.value });
  toast(s.ok ? "Voice settings saved." : s.error, { error: !s.ok });
}
