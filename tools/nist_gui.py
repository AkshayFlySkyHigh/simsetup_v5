#!/usr/bin/env python3
"""
Graphical wrapper for nist_runner.py (NIST SP 800-22 automation).

Same steps as the runner's interactive menu:
    1. Parameter set  - folder(s) from results/tables; discard invalid runs or not
    2. Seeds          - all seeds (default), seed range (start + end seed), or
                        start seed + number of valid runs (if there are not
                        enough valid runs you are asked whether to run with the
                        number that is available)
    3. Tests          - auto / all / a custom set of the 15 STS tests

Several tests can run in one go: "Add to queue" stores the current settings for
every selected parameter set; "Run" runs the queue (or, if it is empty, the
current settings). Each queued test is a separate case; the Summary tab shows
the final table with one row per case and one column per NIST test.

The GUI reads the tables once to show the seed span and valid-run counts, then
runs nist_runner.py as a subprocess: one test with --pulse/--temperature/
--current and the seed options, several tests with a --csv that holds one row
per test (copied by the runner into the run folder as cases.csv). The command
is printed at the top of the log, so any GUI run can be repeated from a shell.

    python tools/nist_gui.py

Uses only the standard library (tkinter). Like the runner it needs a machine
where STS builds (Linux/WSL); over SSH use X11 forwarding (see PuTTY notes).
"""

import csv
import json
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

HERE = Path(__file__).resolve().parent
RUNNER = HERE / "nist_runner.py"

sys.path.insert(0, str(HERE))
import nist_runner as nr  # noqa: E402  (case discovery, seed reading/selection, test table)

# The preview classifies with discarding on; whether invalid runs count is
# decided per status below, so toggling "discard" needs no re-read.
nr.builder.DISCARD_INVALIDS = True

DEFAULT_OUT = nr.PROJECT_ROOT / "results" / "nist_runs"
INVALID = "INVALID_DISCARDED"
FAILED = "FAILED"
CSV_COLUMNS = ["pulse_ns", "temperature_K", "current_mA", "threshold",
               "start_seed", "end_seed", "valid_runs", "keep_invalids", "tests"]

STATUS_COLOURS = {
    "PASS": "#1b7a2f",
    "FAIL": "#b3261e",
    "SKIPPED": "#777777",
    "NO RESULT": "#a15c00",
    "ERROR": "#b3261e",
}
GREY = "#777777"
WARN = "#b3261e"


def open_path(path):
    """Open a file or folder with the system's default application."""
    if sys.platform.startswith("win"):
        os.startfile(path)  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def fmt_p(value):
    return "-" if value is None else f"{value:.6f}"


def status_tag(line):
    """Colour tag for a runner output line (result rows and failed cases)."""
    if line.startswith("CASE FAILED") or " ERROR: " in line:
        return "FAIL"
    return next((st for st in ("FAIL", "PASS", "SKIPPED", "NO RESULT")
                 if line.endswith(st) or f" {st} (" in line), None)


def describe_seeds(sel):
    if sel["mode"] == "all":
        return "all"
    if sel["mode"] == "range":
        return f"{sel['start_seed']}-{sel['end_seed']}"
    return f"from {sel['start_seed']}, {sel['valid_runs']} valid"


class NistGui:
    def __init__(self, root):
        self.root = root
        root.title("NIST SP 800-22 Runner")
        root.geometry("1300x920")
        root.minsize(1050, 700)

        self.q = queue.Queue()
        self.proc = None
        self.tmp_csv = None
        self.run_dir = None
        self.case_rows = {}         # set tree iid -> case dict from nr.discover_cases()
        self.current = None         # parameter set shown in the preview
        self.seed_cache = {}        # folder name -> classify_seeds() rows
        self.rows = None            # rows of self.current (None while reading)
        self.n_bits = 0             # bits the current seed selection gives for self.current
        self.jobs = []              # queued tests
        self.result_dirs = {}       # results/summary tree iid -> case folder

        # ---- variables
        self.discard_var = tk.BooleanVar(value=True)
        self.seed_mode = tk.StringVar(value="all")
        self.range_start = tk.StringVar()
        self.range_end = tk.StringVar()
        self.count_start = tk.StringVar()
        self.count_runs = tk.StringVar()
        self.mode_var = tk.StringVar(value="auto")
        self.test_vars = {t[0]: tk.BooleanVar(value=t[3] <= 1_000) for t in nr.TESTS}
        self.sts_var = tk.StringVar(value=os.environ.get("NIST_STS_DIR", ""))
        self.out_var = tk.StringVar(value=str(DEFAULT_OUT))
        self.tag_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Ready.")

        self._build_ui()
        for var in (self.discard_var, self.seed_mode, self.range_start, self.range_end,
                    self.count_start, self.count_runs):
            var.trace_add("write", lambda *_: self._update_preview())
        self._on_test_mode()
        self._update_preview()
        self._refresh_queue()
        self.refresh_sets()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self._poll)

    # ========================================================================
    # UI
    # ========================================================================

    def _build_ui(self):
        paned = ttk.PanedWindow(self.root, orient=tk.VERTICAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=8, pady=(8, 0))

        top = ttk.Frame(paned)
        paned.add(top, weight=3)
        top.columnconfigure(0, weight=3)
        top.columnconfigure(1, weight=3)
        top.columnconfigure(2, weight=2)
        top.rowconfigure(0, weight=1)

        self._build_set(top).grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        middle = ttk.Frame(top)
        middle.grid(row=0, column=1, sticky="nsew", padx=6)
        self._build_seeds(middle).pack(fill=tk.X)
        self._build_queue(middle).pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        right = ttk.Frame(top)
        right.grid(row=0, column=2, sticky="nsew", padx=(6, 0))
        self._build_tests(right).pack(fill=tk.BOTH, expand=True)
        self._build_environment(right).pack(fill=tk.X, pady=(8, 0))

        bottom = ttk.Frame(paned)
        paned.add(bottom, weight=2)
        self._build_output(bottom)

        bar = ttk.Frame(self.root)
        bar.pack(fill=tk.X, padx=8, pady=8)
        self.run_btn = ttk.Button(bar, text="Run", command=self.on_run, width=16)
        self.run_btn.pack(side=tk.LEFT)
        self.stop_btn = ttk.Button(bar, text="Stop", command=self.on_stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=6)
        ttk.Button(bar, text="Load run...", command=self.on_load_run).pack(side=tk.LEFT)
        ttk.Button(bar, text="Open run folder", command=self.on_open_run).pack(side=tk.LEFT, padx=6)
        self.progress = ttk.Progressbar(bar, length=180, mode="determinate")
        self.progress.pack(side=tk.RIGHT)
        ttk.Label(bar, textvariable=self.status_var).pack(side=tk.RIGHT, padx=10)

    def _build_set(self, parent):
        frame = ttk.LabelFrame(parent, text="1. Parameter set")
        inner = ttk.Frame(frame, padding=6)
        inner.pack(fill=tk.BOTH, expand=True)

        cols = ("pulse", "temp", "current", "tables")
        self.set_tree = ttk.Treeview(inner, columns=cols, show="headings", selectmode="extended")
        for c, title, w in zip(cols, ("Pulse (ns)", "T (K)", "I (mA)", "Tables"), (90, 70, 80, 70)):
            self.set_tree.heading(c, text=title)
            self.set_tree.column(c, width=w, anchor=tk.E)
        sb = ttk.Scrollbar(inner, orient=tk.VERTICAL, command=self.set_tree.yview)
        self.set_tree.configure(yscrollcommand=sb.set)
        self.set_tree.grid(row=0, column=0, columnspan=2, sticky="nsew")
        sb.grid(row=0, column=2, sticky="ns")
        inner.rowconfigure(0, weight=1)
        inner.columnconfigure(1, weight=1)
        self.set_tree.bind("<<TreeviewSelect>>", lambda e: self._on_set_select())

        ttk.Checkbutton(inner, text="Discard invalid runs (else force by sign of mz)",
                        variable=self.discard_var).grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Button(inner, text="Refresh", command=self.refresh_sets).grid(row=2, column=0, sticky="w", pady=4)
        ttk.Label(inner, text="Ctrl/Shift-click: several sets", foreground=GREY
                  ).grid(row=2, column=1, columnspan=2, sticky="e")
        self.set_info = ttk.Label(inner, text="", foreground=GREY, wraplength=420, justify=tk.LEFT)
        self.set_info.grid(row=3, column=0, columnspan=3, sticky="w")
        return frame

    def _build_seeds(self, parent):
        frame = ttk.LabelFrame(parent, text="2. Seeds")
        f = ttk.Frame(frame, padding=6)
        f.pack(fill=tk.X)

        ttk.Radiobutton(f, text="All seeds", value="all", variable=self.seed_mode,
                        command=self._on_seed_mode).grid(row=0, column=0, columnspan=4, sticky="w")

        ttk.Radiobutton(f, text="Seed range", value="range", variable=self.seed_mode,
                        command=self._on_seed_mode).grid(row=1, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Label(f, text="Start seed").grid(row=2, column=0, sticky="w", padx=(20, 4))
        self.range_start_e = ttk.Entry(f, textvariable=self.range_start, width=9)
        self.range_start_e.grid(row=2, column=1, sticky="w")
        ttk.Label(f, text="End seed").grid(row=2, column=2, sticky="w", padx=(12, 4))
        self.range_end_e = ttk.Entry(f, textvariable=self.range_end, width=9)
        self.range_end_e.grid(row=2, column=3, sticky="w")

        ttk.Radiobutton(f, text="Start seed + number of valid runs", value="count",
                        variable=self.seed_mode, command=self._on_seed_mode
                        ).grid(row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Label(f, text="Start seed").grid(row=4, column=0, sticky="w", padx=(20, 4))
        self.count_start_e = ttk.Entry(f, textvariable=self.count_start, width=9)
        self.count_start_e.grid(row=4, column=1, sticky="w")
        ttk.Label(f, text="Valid runs").grid(row=4, column=2, sticky="w", padx=(12, 4))
        self.count_runs_e = ttk.Entry(f, textvariable=self.count_runs, width=9)
        self.count_runs_e.grid(row=4, column=3, sticky="w")

        self.seed_info = ttk.Label(f, text="", wraplength=380, justify=tk.LEFT)
        self.seed_info.grid(row=5, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self._on_seed_mode()
        return frame

    def _build_queue(self, parent):
        frame = ttk.LabelFrame(parent, text="Queued tests (each runs as its own case)")
        f = ttk.Frame(frame, padding=6)
        f.pack(fill=tk.BOTH, expand=True)
        cols = ("set", "seeds", "invalid", "tests", "bits")
        self.queue_tree = ttk.Treeview(f, columns=cols, show="headings", height=5, selectmode="extended")
        for c, title, w, anchor in (("set", "Parameter set", 150, tk.W), ("seeds", "Seeds", 110, tk.W),
                                    ("invalid", "Invalid", 60, tk.W), ("tests", "Tests", 70, tk.W),
                                    ("bits", "Bits", 60, tk.E)):
            self.queue_tree.heading(c, text=title)
            self.queue_tree.column(c, width=w, anchor=anchor)
        sb = ttk.Scrollbar(f, orient=tk.VERTICAL, command=self.queue_tree.yview)
        self.queue_tree.configure(yscrollcommand=sb.set)
        self.queue_tree.grid(row=0, column=0, columnspan=4, sticky="nsew")
        sb.grid(row=0, column=4, sticky="ns")
        f.rowconfigure(0, weight=1)
        f.columnconfigure(3, weight=1)
        ttk.Button(f, text="Add to queue", command=self.on_add_queue).grid(row=1, column=0, pady=(6, 0), sticky="w")
        ttk.Button(f, text="Remove", command=self.on_remove_queue).grid(row=1, column=1, pady=(6, 0), padx=4)
        ttk.Button(f, text="Clear", command=self.on_clear_queue).grid(row=1, column=2, pady=(6, 0))
        return frame

    def _build_environment(self, parent):
        frame = ttk.LabelFrame(parent, text="Environment")
        f = ttk.Frame(frame, padding=6)
        f.pack(fill=tk.X)
        f.columnconfigure(1, weight=1)
        for r, (label, var, browse) in enumerate((("STS directory", self.sts_var, self.on_browse_sts),
                                                  ("Output folder", self.out_var, self.on_browse_out),
                                                  ("Run tag", self.tag_var, None))):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w")
            ttk.Entry(f, textvariable=var).grid(row=r, column=1, sticky="ew", padx=4, pady=1)
            if browse:
                ttk.Button(f, text="...", width=3, command=browse).grid(row=r, column=2)
        ttk.Label(f, text="STS directory blank = auto-detect (or $NIST_STS_DIR)",
                  foreground=GREY).grid(row=3, column=0, columnspan=3, sticky="w")
        return frame

    def _build_tests(self, parent):
        frame = ttk.LabelFrame(parent, text="3. Tests")
        modes = ttk.Frame(frame)
        modes.pack(fill=tk.X, padx=6, pady=(6, 2))
        for value, text in (("auto", "Auto (all that fit)"), ("all", "All 15"), ("custom", "Custom")):
            ttk.Radiobutton(modes, text=text, value=value, variable=self.mode_var,
                            command=self._on_test_mode).pack(side=tk.LEFT, padx=(0, 8))

        grid = ttk.Frame(frame)
        grid.pack(fill=tk.BOTH, expand=True, padx=6)
        self.bits_label = ttk.Label(grid, text="", foreground=GREY)
        self.bits_label.grid(row=0, column=0, sticky="w")
        ttk.Label(grid, text="min bits", foreground=GREY).grid(row=0, column=1, sticky="e")
        self.test_checks, self.test_min_labels = [], {}
        for r, (tid, _, name, min_len, _) in enumerate(nr.TESTS, start=1):
            cb = ttk.Checkbutton(grid, text=f"{tid:>2}. {name}", variable=self.test_vars[tid])
            cb.grid(row=r, column=0, sticky="w")
            lbl = ttk.Label(grid, text=f"{min_len:,}")
            lbl.grid(row=r, column=1, sticky="e", padx=(12, 0))
            self.test_checks.append(cb)
            self.test_min_labels[tid] = lbl
        grid.columnconfigure(0, weight=1)

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X, padx=6, pady=6)
        self.check_all_btn = ttk.Button(btns, text="Check all", command=lambda: self._set_tests(True))
        self.check_all_btn.pack(side=tk.LEFT)
        self.check_none_btn = ttk.Button(btns, text="Check none", command=lambda: self._set_tests(False))
        self.check_none_btn.pack(side=tk.LEFT, padx=4)
        return frame

    def _build_output(self, parent):
        nb = ttk.Notebook(parent)
        nb.pack(fill=tk.BOTH, expand=True)
        self.out_nb = nb

        # ---- log
        tab = ttk.Frame(nb)
        nb.add(tab, text="Log")
        self.log = tk.Text(tab, wrap=tk.NONE, font="TkFixedFont", state=tk.DISABLED)
        ys = ttk.Scrollbar(tab, orient=tk.VERTICAL, command=self.log.yview)
        xs = ttk.Scrollbar(tab, orient=tk.HORIZONTAL, command=self.log.xview)
        self.log.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.log.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        tab.rowconfigure(0, weight=1)
        tab.columnconfigure(0, weight=1)
        for status, colour in STATUS_COLOURS.items():
            self.log.tag_configure(status, foreground=colour)
        self.log.tag_configure("cmd", foreground="#2a5db0")

        # ---- summary: one row per case, one column per NIST test
        tab = ttk.Frame(nb)
        nb.add(tab, text="Summary")
        cols = ("bits", "seeds") + tuple(str(t[0]) for t in nr.TESTS) + ("passed",)
        self.sum_tree = ttk.Treeview(tab, columns=cols, show="tree headings")
        self.sum_tree.heading("#0", text="Case")
        self.sum_tree.column("#0", width=330)
        self.sum_tree.heading("bits", text="Bits")
        self.sum_tree.column("bits", width=75, anchor=tk.E)
        self.sum_tree.heading("seeds", text="Seeds")
        self.sum_tree.column("seeds", width=85, anchor=tk.W)
        for t in nr.TESTS:
            self.sum_tree.heading(str(t[0]), text=str(t[0]))
            self.sum_tree.column(str(t[0]), width=30, anchor=tk.CENTER, stretch=False)
        self.sum_tree.heading("passed", text="Passed")
        self.sum_tree.column("passed", width=70, anchor=tk.CENTER)
        ys = ttk.Scrollbar(tab, orient=tk.VERTICAL, command=self.sum_tree.yview)
        self.sum_tree.configure(yscrollcommand=ys.set)
        self.sum_tree.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        ttk.Label(tab, text="P = pass   F = fail   s = skipped (too short)   ? = no result   "
                            ". = not run      double-click a row to open the case folder",
                  foreground=GREY).grid(row=1, column=0, sticky="w")
        tab.rowconfigure(0, weight=1)
        tab.columnconfigure(0, weight=1)
        for status, colour in STATUS_COLOURS.items():
            self.sum_tree.tag_configure(status, foreground=colour)
        self.sum_tree.bind("<Double-1>", lambda e: self._open_row(self.sum_tree, e))

        # ---- per-test details
        tab = ttk.Frame(nb)
        nb.add(tab, text="Details")
        cols = ("id", "test", "min_p", "uniformity_p", "proportion", "result", "note")
        self.res_tree = ttk.Treeview(tab, columns=cols, show="tree headings")
        self.res_tree.heading("#0", text="Case")
        self.res_tree.column("#0", width=300)
        for c, title, w, anchor in (("id", "#", 35, tk.E), ("test", "Test", 210, tk.W),
                                    ("min_p", "min p-value", 95, tk.E),
                                    ("uniformity_p", "uniformity p", 95, tk.E),
                                    ("proportion", "Proportion", 85, tk.E),
                                    ("result", "Result", 85, tk.CENTER), ("note", "Note", 320, tk.W)):
            self.res_tree.heading(c, text=title)
            self.res_tree.column(c, width=w, anchor=anchor, stretch=(c == "note"))
        ys = ttk.Scrollbar(tab, orient=tk.VERTICAL, command=self.res_tree.yview)
        self.res_tree.configure(yscrollcommand=ys.set)
        self.res_tree.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        tab.rowconfigure(0, weight=1)
        tab.columnconfigure(0, weight=1)
        for status, colour in STATUS_COLOURS.items():
            self.res_tree.tag_configure(status, foreground=colour)
        self.res_tree.tag_configure("case", font=("TkDefaultFont", 9, "bold"))
        self.res_tree.bind("<Double-1>", lambda e: self._open_row(self.res_tree, e))

    # ========================================================================
    # 1. PARAMETER SET
    # ========================================================================

    def refresh_sets(self):
        """Scan results/tables in the background (counting tables can be slow)."""
        self.set_tree.delete(*self.set_tree.get_children())
        self.case_rows.clear()
        self.seed_cache.clear()
        self.current, self.rows = None, None
        self.set_info.configure(text="Scanning results/tables ...")
        self._update_preview()

        def scan():
            try:
                self.q.put(("sets", nr.discover_cases()))
            except Exception as e:
                self.q.put(("sets_error", str(e)))
        threading.Thread(target=scan, daemon=True).start()

    def _fill_sets(self, cases):
        for c in cases:
            iid = self.set_tree.insert("", tk.END, values=(
                f"{c['pulse']:.4f}", f"{c['temperature']:g}", f"{c['current']:.3f}", c["tables"]))
            self.case_rows[iid] = c
        self.set_info.configure(text=f"No parameter folders in {nr.builder.TABLES_ROOT}" if not cases
                                else "Select a parameter set.")

    def _selected_sets(self):
        return [self.case_rows[i] for i in self.set_tree.selection()]

    def _on_set_select(self):
        sel = self.set_tree.selection()
        if not sel:
            return
        focus = self.set_tree.focus()
        self.current = self.case_rows[focus if focus in sel else sel[0]]
        folder = self.current["folder"]
        if folder in self.seed_cache:
            self._set_rows(folder, self.seed_cache[folder])
            return
        self.rows = None
        self.set_info.configure(text=f"Reading {self.current['tables']} tables in {folder} ...")
        self._update_preview()

        def read():
            try:
                self.q.put(("rows", (folder, self._read_rows(folder))))
            except Exception as e:
                self.q.put(("rows_error", (folder, str(e))))
        threading.Thread(target=read, daemon=True).start()

    @staticmethod
    def _read_rows(folder):
        return nr.classify_seeds(nr.builder.TABLES_ROOT / folder, nr.DEFAULT_THRESHOLD)

    def _set_rows(self, folder, rows):
        self.seed_cache[folder] = rows
        if not self.current or self.current["folder"] != folder:
            return                                  # user picked another set meanwhile
        self.rows = rows
        if rows:
            first, last = rows[0][0], rows[-1][0]
            self.range_start.set(first)
            self.range_end.set(last)
            self.count_start.set(first)
            self.count_runs.set(self._usable_count(rows))
        self._update_preview()

    # ========================================================================
    # 2. SEEDS
    # ========================================================================

    def _usable(self, status):
        return status.startswith("VALID") or (status == INVALID and not self.discard_var.get())

    def _usable_count(self, rows):
        return sum(self._usable(st) for _, _, st in rows)

    def _select_rows(self, rows):
        """Rows as the runner will see them with the current discard setting."""
        return [(s, "x" if self._usable(st) else None, st) for s, _, st in rows]

    def _seed_selection(self):
        """Selection dict from the seed inputs. Raises ValueError on bad input."""
        def num(var, name):
            try:
                return int(var.get().strip())
            except ValueError:
                raise ValueError(f"{name} must be a whole number.")

        mode = self.seed_mode.get()
        if mode == "all":
            return {"mode": "all"}
        if mode == "range":
            a, b = sorted((num(self.range_start, "Start seed"), num(self.range_end, "End seed")))
            return {"mode": "range", "start_seed": a, "end_seed": b}
        wanted = num(self.count_runs, "Valid runs")
        if wanted < 1:
            raise ValueError("Valid runs must be at least 1.")
        return {"mode": "start+count", "start_seed": num(self.count_start, "Start seed"), "valid_runs": wanted}

    def _evaluate(self, rows, sel):
        """-> (chosen rows, bits, available valid runs for start+count or None)."""
        srows = self._select_rows(rows)
        chosen, got = nr.select_seeds(srows, sel)
        available = None
        if sel["mode"] == "start+count":
            available = nr.select_seeds(srows, dict(sel, valid_runs=-1))[1]
        return chosen, got, available

    def _on_seed_mode(self):
        mode = self.seed_mode.get()
        for e in (self.range_start_e, self.range_end_e):
            e.state(["!disabled" if mode == "range" else "disabled"])
        for e in (self.count_start_e, self.count_runs_e):
            e.state(["!disabled" if mode == "count" else "disabled"])

    def _update_preview(self):
        """Set summary + what the seed selection gives, and mark tests that are too short."""
        self.n_bits = 0
        if self.rows is None:
            self.seed_info.configure(text="", foreground="")
        elif not self.rows:
            self.set_info.configure(text="No table files with a seed number in their name.")
            self.seed_info.configure(text="", foreground="")
        else:
            rows = self.rows
            count = lambda st: sum(r[2] == st for r in rows)
            n_sel = len(self.set_tree.selection())
            text = (f"{self.current['folder']}\nseeds {rows[0][0]}-{rows[-1][0]}: {len(rows)} runs, "
                    f"{self._usable_count(rows)} usable (0: {count('VALID_0')}, 1: {count('VALID_1')}, "
                    f"invalid: {count(INVALID)}"
                    + (f", unreadable: {count(FAILED)}" if count(FAILED) else "") + ")"
                    + (f"\n{n_sel} sets selected - seeds and tests apply to each" if n_sel > 1 else ""))
            self.set_info.configure(text=text)
            try:
                sel = self._seed_selection()
                chosen, got, available = self._evaluate(rows, sel)
                if available is not None and available < sel["valid_runs"]:
                    self.n_bits = available
                    self.seed_info.configure(
                        foreground=WARN,
                        text=f"Only {available} valid runs available from seed {sel['start_seed']}"
                             + (f" (seeds {chosen[0][0]}-{chosen[-1][0]})" if chosen else "")
                             + ". You will be asked whether to run with that many.")
                elif got == 0:
                    self.seed_info.configure(foreground=WARN, text="No valid runs in this selection.")
                else:
                    self.n_bits = got
                    self.seed_info.configure(
                        foreground="",
                        text=f"-> {got:,} bits from {len(chosen)} runs "
                             f"(seeds {chosen[0][0]}-{chosen[-1][0]})")
            except ValueError as e:
                self.seed_info.configure(foreground=WARN, text=str(e))

        self.bits_label.configure(text=f"sequence = {self.n_bits:,} bits" if self.n_bits else "")
        for tid, lbl in self.test_min_labels.items():
            short = self.n_bits and self.n_bits < nr.BY_ID[tid][3]
            lbl.configure(foreground=GREY if short else "",
                          text=f"{nr.BY_ID[tid][3]:,}" + ("  too short" if short else ""))

    # ========================================================================
    # 3. TESTS / ENVIRONMENT
    # ========================================================================

    def _on_test_mode(self):
        state = "!disabled" if self.mode_var.get() == "custom" else "disabled"
        for w in self.test_checks + [self.check_all_btn, self.check_none_btn]:
            w.state([state])

    def _set_tests(self, value):
        for v in self.test_vars.values():
            v.set(value)

    def _tests_spec(self):
        """'auto' | 'all' | '1 2 7' (spaces keep it CSV-friendly)."""
        mode = self.mode_var.get()
        if mode != "custom":
            return mode
        ids = [tid for tid, v in self.test_vars.items() if v.get()]
        if not ids:
            raise ValueError("Custom test selection is empty.")
        return " ".join(map(str, ids))

    def on_browse_sts(self):
        p = filedialog.askdirectory(title="sts-2.1.2 directory")
        if p:
            self.sts_var.set(p)

    def on_browse_out(self):
        p = filedialog.askdirectory(title="Output folder", initialdir=self.out_var.get() or None)
        if p:
            self.out_var.set(p)

    # ========================================================================
    # QUEUE
    # ========================================================================

    def make_jobs(self):
        """Tests for every selected set with the current settings (asks on shortfalls)."""
        sets = self._selected_sets()
        if not sets:
            raise ValueError("Select a parameter set.")
        sel = self._seed_selection()
        tests = self._tests_spec()
        discard = self.discard_var.get()

        jobs = []
        for cset in sets:
            folder = cset["folder"]
            if folder not in self.seed_cache:
                self.status_var.set(f"Reading tables in {folder} ...")
                self.root.config(cursor="watch")
                self.root.update()
                try:
                    self.seed_cache[folder] = self._read_rows(folder)
                finally:
                    self.root.config(cursor="")
            rows = self.seed_cache[folder]
            if not rows:
                messagebox.showwarning("Skipped", f"{folder}: no seeded table files.", parent=self.root)
                continue
            job_sel = dict(sel)
            chosen, got, available = self._evaluate(rows, job_sel)
            if available is not None and available < job_sel["valid_runs"]:
                if available == 0:
                    messagebox.showwarning("Skipped", f"{folder}: no valid runs from seed "
                                           f"{job_sel['start_seed']} on.", parent=self.root)
                    continue
                if not messagebox.askyesno(
                        "Not enough valid runs",
                        f"{folder}\n\nOnly {available} valid runs are available from seed "
                        f"{job_sel['start_seed']} (you asked for {job_sel['valid_runs']}).\n\n"
                        f"Run with {available} iterations instead?\n(No = skip this set)",
                        parent=self.root):
                    continue
                job_sel["valid_runs"] = got = available
            elif got == 0:
                messagebox.showwarning("Skipped", f"{folder}: no valid runs in this seed selection.",
                                       parent=self.root)
                continue
            jobs.append({"set": cset, "discard": discard, "sel": job_sel, "tests": tests, "bits": got})
        self.status_var.set("Ready.")
        return jobs

    def on_add_queue(self):
        try:
            jobs = self.make_jobs()
        except ValueError as e:
            messagebox.showerror("Cannot add", str(e), parent=self.root)
            return
        self.jobs += jobs
        self._refresh_queue()
        if jobs:
            self.status_var.set(f"Added {len(jobs)} test(s) to the queue.")

    def on_remove_queue(self):
        for iid in sorted(self.queue_tree.selection(), key=int, reverse=True):
            del self.jobs[int(iid)]
        self._refresh_queue()

    def on_clear_queue(self):
        self.jobs.clear()
        self._refresh_queue()

    def _refresh_queue(self):
        self.queue_tree.delete(*self.queue_tree.get_children())
        for n, j in enumerate(self.jobs):
            c = j["set"]
            self.queue_tree.insert("", tk.END, iid=str(n), values=(
                f"{c['temperature']:g} K  {c['pulse']:.4f} ns  {c['current']:.3f} mA",
                describe_seeds(j["sel"]), "discard" if j["discard"] else "forced",
                j["tests"], f"{j['bits']:,}"))
        self.run_btn.configure(text=f"Run queue ({len(self.jobs)})" if self.jobs else "Run")

    # ========================================================================
    # RUN
    # ========================================================================

    def build_command(self, jobs):
        """nist_runner.py command for the given tests (writes a temp CSV for several)."""
        cmd = [sys.executable, "-u", str(RUNNER)]
        if len(jobs) == 1:
            j, c = jobs[0], jobs[0]["set"]
            cmd += ["--pulse", f"{c['pulse']:.4f}", "--temperature", f"{c['temperature']:g}",
                    f"--current={c['current']:.3f}"]   # '=' keeps argparse from reading '-0.1' as a flag
            if not j["discard"]:
                cmd.append("--keep-invalids")
            sel = j["sel"]
            if sel["mode"] == "range":
                cmd += ["--start-seed", str(sel["start_seed"]), "--end-seed", str(sel["end_seed"])]
            elif sel["mode"] == "start+count":
                cmd += ["--start-seed", str(sel["start_seed"]), "--valid-runs", str(sel["valid_runs"])]
            cmd += ["--tests", j["tests"].replace(" ", ",")]
        else:
            fd, self.tmp_csv = tempfile.mkstemp(prefix="nist_gui_queue_", suffix=".csv")
            with os.fdopen(fd, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(CSV_COLUMNS)
                for j in jobs:
                    c, sel = j["set"], j["sel"]
                    w.writerow([f"{c['pulse']:.4f}", f"{c['temperature']:g}", f"{c['current']:.3f}",
                                nr.DEFAULT_THRESHOLD,
                                sel.get("start_seed", ""), sel.get("end_seed", ""), sel.get("valid_runs", ""),
                                0 if j["discard"] else 1, j["tests"]])
            cmd += ["--csv", self.tmp_csv]

        if self.sts_var.get().strip():
            cmd += ["--sts-dir", self.sts_var.get().strip()]
        cmd += ["--out", self.out_var.get().strip() or str(DEFAULT_OUT)]
        tag = re.sub(r"[^A-Za-z0-9_.-]", "_", self.tag_var.get().strip())
        if tag:
            cmd += ["--tag", tag]
        return cmd

    def on_run(self):
        if self.proc:
            return
        try:
            jobs = list(self.jobs) or self.make_jobs()
        except ValueError as e:
            messagebox.showerror("Cannot start", str(e), parent=self.root)
            return
        if not jobs:
            return
        cmd = self.build_command(jobs)

        self._clear_log()
        self._clear_results()
        self.run_dir = None
        self.progress.configure(maximum=len(jobs), value=0)
        self.cases_done = 0
        if self.tmp_csv:
            self._log(f"# {len(jobs)} tests, one row each in {self.tmp_csv}:\n", "cmd")
            self._log(Path(self.tmp_csv).read_text(), "cmd")
        self._log("$ " + shlex.join(cmd) + "\n\n", "cmd")

        kwargs = {}
        if os.name == "posix":
            kwargs["start_new_session"] = True      # lets Stop kill assess too
        else:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            self.proc = subprocess.Popen(cmd, cwd=nr.PROJECT_ROOT, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, bufsize=1, **kwargs)
        except OSError as e:
            self._cleanup_tmp()
            messagebox.showerror("Cannot start", str(e), parent=self.root)
            return

        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()
        self.run_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(state=tk.NORMAL)
        self.status_var.set(f"Running {len(jobs)} test(s) ...")
        self.out_nb.select(0)

    def _reader(self, proc):
        for line in proc.stdout:
            self.q.put(("line", line))
        proc.wait()
        self.q.put(("done", proc.returncode))

    def on_stop(self):
        if not self.proc:
            return
        try:
            if os.name == "posix":
                os.killpg(self.proc.pid, signal.SIGTERM)
            else:
                self.proc.terminate()
        except (ProcessLookupError, OSError):
            pass
        self.status_var.set("Stopping ...")

    def _finished(self, code):
        self.proc = None
        self._cleanup_tmp()
        self.run_btn.configure(state=tk.NORMAL)
        self.stop_btn.configure(state=tk.DISABLED)
        if self.run_dir:
            self.load_results(self.run_dir)
        # exit 1 = some tests failed, but also sys.exit("ERROR ...") before any case ran
        has_results = bool(self.sum_tree.get_children())
        messages = {0: "Finished: all tests passed.",
                    1: ("Finished: some tests FAILED." if has_results
                        else "Runner stopped with an error - see log."),
                    2: "Finished: some cases errored - see Summary / log."}
        self.status_var.set(messages.get(code, f"Stopped (exit code {code})."))
        self._log(f"\n[runner exited with code {code}]\n", "cmd")
        if has_results:
            self.out_nb.select(1)

    def _cleanup_tmp(self):
        if self.tmp_csv:
            try:
                os.unlink(self.tmp_csv)
            except OSError:
                pass
            self.tmp_csv = None

    # ========================================================================
    # OUTPUT
    # ========================================================================

    def _poll(self):
        try:
            while True:
                kind, value = self.q.get_nowait()
                if kind == "line":
                    self._handle_line(value)
                elif kind == "done":
                    self._finished(value)
                elif kind == "sets":
                    self._fill_sets(value)
                elif kind == "sets_error":
                    self.set_info.configure(text=f"Scan failed: {value}")
                elif kind == "rows":
                    self._set_rows(*value)
                elif kind == "rows_error":
                    folder, err = value
                    if self.current and self.current["folder"] == folder:
                        self.set_info.configure(text=f"Reading tables failed: {err}")
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _handle_line(self, line):
        s = line.strip()
        self._log(line, status_tag(s))
        m = re.match(r"Run folder:\s*(.+)$", s)
        if m:
            self.run_dir = Path(m[1])
        if s.startswith("=>") or s.startswith("CASE FAILED"):
            self.cases_done += 1
            self.progress.configure(value=self.cases_done)
            self.status_var.set(f"Test {self.cases_done} / {int(self.progress['maximum'])} done")
            if self.run_dir:
                self.load_results(self.run_dir)
        if s.startswith("TOTAL:"):
            self.status_var.set(s)

    def _log(self, text, tag=None):
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, text, (tag,) if tag else ())
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _clear_log(self):
        self.log.configure(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.configure(state=tk.DISABLED)

    def _clear_results(self):
        self.sum_tree.delete(*self.sum_tree.get_children())
        self.res_tree.delete(*self.res_tree.get_children())
        self.result_dirs.clear()

    def load_results(self, run_dir):
        """Fill Summary and Details from <run_dir>/overview.json (end of run) or the
        <case>/results.json files written so far."""
        run_dir = Path(run_dir)
        self._clear_results()
        overview = run_dir / "overview.json"
        if overview.exists():
            try:
                entries = json.loads(overview.read_text())
            except (OSError, json.JSONDecodeError):
                entries = []
        else:
            entries = []
            for path in sorted(run_dir.glob("*/results.json"), key=lambda p: p.stat().st_mtime):
                try:
                    entries.append({"case": path.parent.name, "result": json.loads(path.read_text()),
                                    "error": None})
                except (OSError, json.JSONDecodeError):
                    continue

        for e in entries:
            if e["error"]:
                self.sum_tree.insert("", tk.END, text=e["case"], tags=("ERROR",),
                                     values=("", "ERROR") + ("",) * len(nr.TESTS) + (e["error"],))
                continue
            res, folder = e["result"], run_dir / e["case"]
            st = {t["id"]: t["status"] for t in res["tests"]}
            ran = [s for s in st.values() if s in ("PASS", "FAIL")]
            npass = sum(s == "PASS" for s in ran)
            tag = "PASS" if ran and npass == len(ran) else "FAIL"
            iid = self.sum_tree.insert("", tk.END, text=res["case"], tags=(tag,), values=(
                f"{res['length']:,}", res.get("seeds", "-"),
                *(nr.SHORT_STATUS.get(st.get(t[0]), ".") for t in nr.TESTS), f"{npass}/{len(ran)}"))
            self.result_dirs[("sum", iid)] = folder

            summary = (f"{npass}/{len(ran)} passed   bits={res['length']:,}   seeds {res.get('seeds', '-')}   "
                       f"{res['streams']} x {res['stream_length']:,}   ones={res['ones_fraction']:.4f}")
            parent = self.res_tree.insert("", tk.END, text=res["case"], open=True,
                                          values=("", "", "", "", "", "", summary), tags=("case", tag))
            self.result_dirs[("res", parent)] = folder
            for t in res["tests"]:
                iid = self.res_tree.insert(parent, tk.END, text="", tags=(t["status"],), values=(
                    t["id"], t["name"], fmt_p(t.get("min_pvalue")), fmt_p(t.get("uniformity_p")),
                    t.get("proportion", "-"), t["status"], t.get("note", "")))
                self.result_dirs[("res", iid)] = folder

    def _open_row(self, tree, event):
        key = ("sum" if tree is self.sum_tree else "res", tree.identify_row(event.y))
        if key in self.result_dirs:
            self._open(self.result_dirs[key])

    def on_load_run(self):
        start = self.out_var.get().strip() or str(DEFAULT_OUT)
        p = filedialog.askdirectory(title="Select a run folder",
                                    initialdir=start if Path(start).is_dir() else None)
        if not p:
            return
        self.run_dir = Path(p)
        self.load_results(self.run_dir)
        if not self.sum_tree.get_children():
            messagebox.showinfo("Load run", "No results found in that folder.", parent=self.root)
            return
        self._clear_log()
        report = self.run_dir / "report.txt"
        if report.exists():
            self._log(f"# {report}\n\n")
            for line in report.read_text(errors="replace").splitlines(keepends=True):
                self._log(line, status_tag(line.strip()))
        self.status_var.set(f"Loaded {self.run_dir.name}")
        self.out_nb.select(1)

    def on_open_run(self):
        target = self.run_dir if self.run_dir and self.run_dir.exists() \
            else Path(self.out_var.get().strip() or DEFAULT_OUT)
        if target.exists():
            self._open(target)
        else:
            messagebox.showinfo("Open run folder", "No run folder yet.", parent=self.root)

    def _open(self, path):
        try:
            open_path(path)
        except Exception as e:
            messagebox.showerror("Open folder", f"{path}\n\n{e}", parent=self.root)

    def on_close(self):
        if self.proc:
            if not messagebox.askyesno("Quit", "A run is in progress. Stop it and quit?", parent=self.root):
                return
            self.on_stop()
        self._cleanup_tmp()
        self.root.destroy()


def main():
    root = tk.Tk()
    try:
        ttk.Style(root).theme_use("clam" if os.name == "posix" else "vista")
    except tk.TclError:
        pass
    NistGui(root)
    root.mainloop()


if __name__ == "__main__":
    main()
