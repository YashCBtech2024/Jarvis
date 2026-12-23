// Direct file operations (no AI): move, rename, new folder, delete, undo, redo,
// and the reference-repair preview that follows a move. Shared by the
// explorer and the project map. Paths always come from the tree data the
// server sent, never from screen positions.

import { api, el, esc, modal, prompt, toast, diffView, basename, parentOf } from "./core.js";

let hooks = { afterChange: () => {} };
export function setOpsHooks(h) { hooks = { ...hooks, ...h }; }

function failure(res) {
  let msg = res.error || "The operation failed.";
  if (res.conflicts && res.conflicts.length) msg += ` (${res.conflicts.slice(0, 3).join(", ")}${res.conflicts.length > 3 ? ", ..." : ""})`;
  toast(msg, { error: true, ms: 9000 });
}

async function finish(res, verb) {
  if (!res.ok) { failure(res); return res; }
  hooks.afterChange(res);
  const t = res.tx;
  toast(`${verb}: ${t.label}`, { action: "Undo", onAction: () => undo() });
  if (res.repair && (res.repair.edits.length || res.repair.unresolved.length || res.repair.notes.length)) {
    await repairPreview(res.repair);
  }
  return res;
}

export async function move(paths, dest) {
  paths = paths.filter((p) => p && parentOf(p) !== dest && p !== dest);
  if (!paths.length) return null;
  return finish(await api("/api/fs/move", { sources: paths, dest }), "Moved");
}

export async function rename(path) {
  const name = await prompt("Rename", `New name for ${path}`, basename(path));
  if (!name || name === basename(path)) return null;
  return finish(await api("/api/fs/rename", { path, name }), "Renamed");
}

export async function mkdir(parent) {
  const name = await prompt("New folder", `Create a folder in ${parent || "the project root"}`, "");
  if (!name) return null;
  return finish(await api("/api/fs/mkdir", { parent, name }), "Created");
}

export async function remove(paths) {
  const list = el("ul", {}, paths.slice(0, 12).map((p) => el("li", { class: "mono", text: p })));
  if (paths.length > 12) list.append(el("li", { text: `and ${paths.length - 12} more` }));
  const ok = await modal({
    title: paths.length === 1 ? `Delete ${basename(paths[0])}?` : `Delete ${paths.length} items?`,
    body: el("div", {}, list, el("p", { class: "muted",
      text: "They move to the project's .jarvis/trash folder. Undo puts them back." })),
    buttons: [{ label: "Cancel", value: null }, { label: "Delete", value: "ok", cls: "primary" }],
  });
  if (!ok) return null;
  return finish(await api("/api/fs/delete", { paths }), "Deleted");
}

export async function undo() {
  const res = await api("/api/fs/undo", {});
  return finish(res, "Undone");
}
export async function redo() {
  const res = await api("/api/fs/redo", {});
  return finish(res, "Redone");
}

// ---- repair -----------------------------------------------------------------

function editDiff(e) {
  const lines = [];
  for (const l of e.before.replace(/\r?\n$/, "").split(/\r?\n/)) lines.push("-" + l);
  for (const l of e.after.replace(/\r?\n$/, "").split(/\r?\n/)) lines.push("+" + l);
  return diffView(lines.join("\n"));
}

export async function repairPreview(plan) {
  const body = el("div");
  const moves = plan.moves.map(([a, b]) => `${a} to ${b}`).join("; ");
  body.append(el("p", { class: "muted", text: `After moving ${moves}, these references point at the old location. ` +
    "Nothing has been edited yet. Choose which fixes to apply." }));
  const boxes = [];
  const byFile = {};
  for (const e of plan.edits) (byFile[e.path] = byFile[e.path] || []).push(e);
  for (const [path, edits] of Object.entries(byFile)) {
    body.append(el("div", { class: "mono", style: "margin-top:12px;color:var(--text)", text: path }));
    for (const e of edits) {
      const cb = el("input", { type: "checkbox" });
      cb.checked = e.selected;
      boxes.push([cb, e]);
      body.append(el("div", { class: "repair-edit" },
        el("header", {}, cb, el("span", { class: "mono", text: `line ${e.start}` }),
          el("span", { class: "lbl" + (e.kind === "reference" ? " inferred" : " verified"), text: e.kind }),
          el("span", { class: "why", text: e.reason })),
        editDiff(e)));
    }
  }
  if (!plan.edits.length) body.append(el("p", { text: "No references need changing." }));
  if (plan.unresolved.length) {
    body.append(el("p", { style: "margin-top:12px", text: "Not fixable automatically (review by hand):" }));
    body.append(el("ul", {}, plan.unresolved.map((u) => el("li", { class: "mono",
      text: `${u.path}:${u.line}  ${u.raw || ""}  ${u.reason ? "(" + u.reason + ")" : ""}` }))));
  }
  for (const n of plan.notes) body.append(el("p", { class: "muted", text: n }));
  const runTests = el("input", { type: "checkbox" });
  runTests.checked = true;
  if (plan.tests.length)
    body.append(el("label", { style: "display:flex;gap:8px;margin-top:12px" }, runTests,
      el("span", { text: `Run related tests afterwards: ${plan.tests.join(", ")}` })));
  if (!plan.edits.length && !plan.unresolved.length) return;
  const choice = await modal({
    title: `Fix ${plan.edits.length} reference${plan.edits.length === 1 ? "" : "s"} after the move?`, body,
    buttons: [{ label: "Keep the move, skip fixes", value: "skip" },
      ...(plan.edits.length ? [{ label: "Apply selected fixes", value: "apply", cls: "primary" }] : [])],
  });
  if (choice !== "apply") {
    const n = plan.edits.length + plan.unresolved.length;
    if (n) toast(`The move stands. ${n} reference${n === 1 ? "" : "s"} still point at the old location.`,
      { action: "Show", onAction: () => showUnresolved(), ms: 9000 });
    return;
  }
  const ids = boxes.filter(([cb]) => cb.checked).map(([, e]) => e.id);
  if (!ids.length) return;
  const wait = toast("Applying fixes and running checks...", { ms: 600000 });
  const res = await api("/api/repair/apply", { plan: plan.id, edits: ids, run_tests: runTests.checked && plan.tests.length > 0 });
  wait.remove();
  hooks.afterChange(res);
  if (!res.ok) return failure(res);
  await repairResult(res);
}

async function repairResult(res) {
  const body = el("div");
  body.append(el("p", { text: `${res.applied.length} fix${res.applied.length === 1 ? "" : "es"} applied.` }));
  if (res.skipped.length) body.append(el("ul", {}, res.skipped.map((s) => el("li", { text: `skipped ${s.path}: ${s.reason}` }))));
  const c = res.checks || {};
  for (const imp of c.imports || []) {
    body.append(el("div", { class: "chg" }, el("span", { class: "dot", style: `background:${imp.ok ? "var(--created)" : "var(--deleted)"}` }),
      el("span", { text: imp.name }), el("span", { class: "muted", text: imp.ok ? "imports cleanly" : imp.detail })));
  }
  if (c.tests && c.tests.ran) {
    body.append(el("div", { class: "chg" }, el("span", { class: "dot", style: `background:${c.tests.ok ? "var(--created)" : "var(--deleted)"}` }),
      el("span", { text: `tests: ${c.tests.files.join(", ")}` }), el("span", { class: "muted", text: c.tests.ok ? "passed" : `failed (exit ${c.tests.exit})` })));
    body.append(el("pre", { class: "mono", style: "max-height:220px;overflow:auto;white-space:pre-wrap", text: c.tests.output }));
  }
  if (res.unresolved.length) body.append(el("p", { class: "muted", text: `${res.unresolved.length} unresolved import(s) remain in the project.` }));
  const v = await modal({ title: "Reference fixes applied", body,
    buttons: [{ label: "Undo these fixes", value: "undo" }, { label: "Done", value: null, cls: "primary" }] });
  if (v === "undo") {
    const u = await api("/api/repair/undo", { backups: res.backups });
    hooks.afterChange(u);
    toast(u.ok ? `Restored ${u.restored.length} file(s).` : `Could not restore: ${u.failed.join(", ")}`, { error: !u.ok });
  }
}

export async function showUnresolved() {
  const res = await api("/api/repair/unresolved");
  const rows = (res.unresolved || []);
  await modal({ title: "Imports that do not resolve", body: rows.length
    ? el("ul", {}, rows.map((u) => el("li", { class: "mono", text: `${u.path}:${u.line}  ${u.raw}` })))
    : el("p", { text: "Every import of a project module resolves." }),
  buttons: [{ label: "Close", value: null, cls: "primary" }] });
}

export { esc };
