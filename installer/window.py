"""The window of Jarvis Setup. It shows what is missing and what each part is for, and downloads only after a click on Install."""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import engine


class Window:
    def __init__(self, root: Path, program: Path | None):
        self.folder, self.program = root, program
        self.parts = engine.load()
        self.nvidia = engine.has_nvidia()
        self.events: queue.Queue = queue.Queue()
        self.stopping = threading.Event()
        self.busy = False
        self.tk = tk.Tk()
        self.tk.title("Jarvis Setup")
        self.tk.minsize(760, 420)
        try:
            self.tk.iconbitmap(default=sys.executable if getattr(sys, "frozen", False) else str(Path(__file__).parents[1] / "packaging" / "jarvis.ico"))
        except tk.TclError:
            pass
        if os.name != "nt":
            ttk.Style().theme_use("clam")
            picture = engine.here().parent / "packaging" / "jarvis.png"
            if picture.is_file():
                self.icon = tk.PhotoImage(file=str(picture))
                self.tk.iconphoto(True, self.icon)
        self.tk.protocol("WM_DELETE_WINDOW", self.close)
        self.build()
        self.look()
        self.tk.after(100, self.hear)

    def build(self) -> None:
        f = ttk.Frame(self.tk, padding=16)
        f.pack(fill="both", expand=True)
        f.columnconfigure(0, weight=1)
        ttk.Label(f, text="Jarvis needs some parts that are too large to ship with it", font=("Segoe UI", 14, "bold")).grid(row=0, sticky="w")
        ttk.Label(f, text="Nothing is downloaded until you click Install. Afterwards Jarvis works without the internet.").grid(row=1, sticky="w", pady=(2, 10))
        row = ttk.Frame(f)
        row.grid(row=2, sticky="ew")
        row.columnconfigure(1, weight=1)
        ttk.Label(row, text="Folder").grid(row=0, column=0, padx=(0, 8))
        self.where = tk.StringVar(value=str(self.folder))
        ttk.Entry(row, textvariable=self.where, state="readonly").grid(row=0, column=1, sticky="ew")
        self.change = ttk.Button(row, text="Change", command=self.choose, state="normal" if self.program else "disabled")
        self.change.grid(row=0, column=2, padx=(8, 0))
        area = ttk.Frame(f)                                       # it scrolls, so that the buttons are on every screen
        area.grid(row=3, sticky="nsew", pady=12)
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)
        self.view = tk.Canvas(area, highlightthickness=0, width=726, background=ttk.Style().lookup("TFrame", "background") or ("SystemButtonFace" if os.name == "nt" else "#dcdad5"))
        self.view.grid(row=0, column=0, sticky="nsew")
        rail = ttk.Scrollbar(area, command=self.view.yview)
        rail.grid(row=0, column=1, sticky="ns", padx=(8, 0))
        self.view.config(yscrollcommand=rail.set)
        self.list = ttk.Frame(self.view)
        self.list.columnconfigure(0, weight=1)
        inside = self.view.create_window(0, 0, window=self.list, anchor="nw")
        self.view.bind("<Configure>", lambda e: self.view.itemconfigure(inside, width=e.width))
        self.list.bind("<Configure>", self.fit)
        self.tk.bind_all("<MouseWheel>", lambda e: self.view.yview_scroll(-e.delta // 120, "units") if self.view.yview() != (0.0, 1.0) else None)
        for button, way in (("<Button-4>", -2), ("<Button-5>", 2)) if os.name != "nt" else ():      # the wheel on Linux
            self.tk.bind_all(button, lambda e, way=way: self.view.yview_scroll(way, "units") if self.view.yview() != (0.0, 1.0) else None)
        f.rowconfigure(3, weight=1)
        self.sum = ttk.Label(f, wraplength=720, justify="left")
        self.sum.grid(row=4, sticky="w")
        self.bar = ttk.Progressbar(f, maximum=1000)
        self.bar.grid(row=5, sticky="ew", pady=(10, 2))
        self.now = ttk.Label(f, text="", wraplength=720, justify="left")
        self.now.grid(row=6, sticky="w")
        keys = ttk.Frame(f)
        keys.grid(row=7, sticky="e", pady=(12, 0))
        self.start = ttk.Button(keys, text="Start Jarvis", command=self.launch)
        self.verify = ttk.Button(keys, text="Check files", command=self.check)
        self.stop = ttk.Button(keys, text="Stop", command=self.halt, state="disabled")
        self.go = ttk.Button(keys, text="Install", command=self.install)
        for n, b in enumerate((self.verify, self.stop, self.start, self.go)):
            b.grid(row=0, column=n, padx=(8, 0))

    def fit(self, _=None) -> None:
        """As tall as the list, but never taller than what the screen leaves for it."""
        tall = self.list.winfo_reqheight()
        self.view.config(scrollregion=(0, 0, 1, tall), yscrollincrement=20, height=min(tall, max(150, self.tk.winfo_screenheight() - 420)))

    def look(self, again: set[str] | None = None) -> None:
        """Fill the list: required parts are chosen and stay so, optional ones are the user's choice."""
        again = again or set()
        for w in self.list.winfo_children():
            w.destroy()
        self.chosen: dict[str, tk.BooleanVar] = {}
        self.missing = {c.id: bool(engine.absent(self.folder, c)) or c.id in again for c in self.parts}
        for n, c in enumerate(self.parts):
            var = tk.BooleanVar(value=self.missing[c.id] and (c.required or c.id in again or (c.suggest == "nvidia" and self.nvidia)))
            self.chosen[c.id] = var
            box = ttk.Checkbutton(self.list, variable=var, text=f"{c.name}{'  (required)' if c.required else ''}", command=lambda c=c: self.pick(c),
                                  state="normal" if self.missing[c.id] and not c.required else "disabled")
            box.grid(row=2 * n, column=0, sticky="w")
            ttk.Label(self.list, text=engine.size(c.download) if self.missing[c.id] else "installed").grid(row=2 * n, column=1, sticky="e", padx=(12, 0))
            note = f"{c.what} Without it: {c.without}" if self.missing[c.id] else c.what
            ttk.Label(self.list, text=f"{note} Licence: {c.licence}.", foreground="#555", wraplength=690, justify="left").grid(row=2 * n + 1, column=0, columnspan=2,
                                                                                                                             sticky="w", padx=(22, 0), pady=(0, 5))
        self.add_up()

    def pick(self, c: engine.Component) -> None:
        by = {p.id: p for p in self.parts}
        if self.chosen[c.id].get():
            for other in c.after:
                if self.missing[other]:
                    self.chosen[other].set(True)
                    self.pick(by[other])
        else:
            for p in self.parts:
                if c.id in p.after and self.chosen[p.id].get():
                    self.chosen[p.id].set(False)
                    self.pick(p)
        self.add_up()

    def wanted(self) -> list[engine.Component]:
        return [c for c in self.parts if self.missing[c.id] and self.chosen[c.id].get()]

    def add_up(self) -> None:
        todo = self.wanted()
        need, free = engine.space_needed(self.folder, todo), engine.space_free(self.folder)
        lacking = [c.name for c in self.parts if c.required and self.missing[c.id]]
        text = f"To download: {engine.size(sum(c.download for c in todo))}.  Disk space needed: {engine.size(need)}, free: {engine.size(free)}."
        self.fits = need + engine.SPARE <= free
        if not self.fits:
            text += "  There is not enough free space."
        if lacking:
            text += f"\nJarvis cannot start without: {', '.join(lacking)}."
        self.sum.config(text=text)
        ready = not lacking and not self.busy and not self.program
        self.go.config(state="normal" if (todo or self.program) and self.fits and not self.busy else "disabled")
        self.start.config(state="normal" if ready else "disabled")
        self.verify.config(state="normal" if engine.record(self.folder) and not self.busy else "disabled")

    def choose(self) -> None:
        d = filedialog.askdirectory(parent=self.tk, initialdir=str(self.folder.parent), title="Folder for Jarvis")
        if d:
            p = Path(d)
            self.folder = p if p.name.lower().startswith("jarvis") else p / "Jarvis"
            self.where.set(str(self.folder))
            self.look()

    # -- work in the background ------------------------------------------------------------------

    def begin(self, work) -> None:
        self.busy = True
        self.stopping.clear()
        self.stop.config(state="normal")
        self.change.config(state="disabled")
        self.add_up()

        def body() -> None:
            try:
                self.events.put(("done", work()))
            except engine.Cancelled:
                self.events.put(("done", ("Stopped. What has been downloaded is kept; Install goes on from there.", None, set())))
            except engine.Problem as exc:
                self.events.put(("done", (str(exc), "error", set())))
            except Exception as exc:                              # shown, never lost: this program has no terminal
                self.events.put(("done", (f"Setup met an unexpected error: {type(exc).__name__}: {exc}", "error", set())))
        threading.Thread(target=body, daemon=True).start()

    def tell(self, what: str, done: int, of: int) -> None:
        self.events.put(("tell", (what, done, of)))

    def hear(self) -> None:
        latest = None
        while True:
            try:
                kind, data = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "tell":
                latest = data
                continue
            latest = None
            text, icon, again = data
            self.busy = False
            self.stop.config(state="disabled")
            self.bar.config(value=0)
            self.now.config(text=text)
            self.look(again)
            if icon == "error":
                messagebox.showerror("Jarvis Setup", text, parent=self.tk)
        if latest:
            what, done, of = latest
            self.bar.config(value=1000 * done / of if of else 0)
            self.now.config(text=f"{what}: {engine.size(done)} of {engine.size(of)}" if of else what)
        self.tk.after(100, self.hear)

    def install(self) -> None:
        todo = self.wanted()
        if not messagebox.askyesno("Jarvis Setup", "Download and install?\n\n" + "\n".join(f"  {c.name}: {engine.size(c.download)}" for c in todo)
                                   + f"\n\nTogether {engine.size(sum(c.download for c in todo))}, into\n{self.folder}\n\nThe parts come from GitHub{', Hugging Face and Microsoft' if os.name == 'nt' else ' and Hugging Face'} "
                                     "and have their own licences, named in the list.", parent=self.tk):
            return

        def work():
            if self.program:
                self.tell("Placing Jarvis", 0, 0)
                engine.place_program(self.folder, self.program)
                self.program = None
            notes = []
            for c in todo:
                engine.install(self.folder, c, self.tell, self.stopping.is_set)
                self.tell(f"Testing {c.name}", 0, 0)
                wrong = engine.test(self.folder, c)
                if wrong and c.required:
                    raise engine.Problem(f"{c.name}: {wrong}")
                notes += [f"{c.name}: {wrong}"] if wrong else []
            if {c.id for c in todo} & {"engine", "model", "gpu"}:
                wrong = engine.try_model(self.folder, self.tell, self.stopping.is_set)
                if wrong:
                    raise engine.Problem(wrong)
            wrong = engine.shortcut(self.folder)
            notes += [f"No shortcuts: {wrong}"] if wrong else []
            return ("Installed and tested. Jarvis is ready." + "".join(f"\n{n}" for n in notes), None, set())
        self.begin(work)

    def check(self) -> None:
        def work():
            bad = engine.damaged(self.folder, self.tell)
            again = {cid for name in bad for cid in engine.owner_of(self.folder, name)}
            return (f"Damaged or missing: {', '.join(bad)}. Click Install to get them again." if bad else "Every installed file is as it was installed.", None, again)
        self.begin(work)

    def halt(self) -> None:
        self.stopping.set()
        self.now.config(text="Stopping")

    def launch(self) -> None:
        exe = self.folder / f"JarvisDesktop{engine.EXE}"
        if not exe.is_file():
            messagebox.showerror("Jarvis Setup", f"{exe.name} is not in {self.folder}. Extract the whole Jarvis package again.", parent=self.tk)
            return
        env = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI", "_MEI", "TCL_", "TK_"))}
        subprocess.Popen([str(exe)], cwd=self.folder, env=env)
        self.tk.destroy()

    def close(self) -> None:
        if self.busy and not messagebox.askyesno("Jarvis Setup", "Stop and close? What has been downloaded is kept.", parent=self.tk):
            return
        self.stopping.set()
        self.tk.destroy()


def run(root: Path, program: Path | None = None) -> int:
    Window(root, program).tk.mainloop()
    return 0
