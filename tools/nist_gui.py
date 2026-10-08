#!/usr/bin/env python3
"""
Graphical front end for nist_runner.py (NIST SP 800-22 automation).

The GUI only assembles a nist_runner.py command line and runs it as a
subprocess, so every run is identical to (and as reproducible as) a CLI run:
the exact command is printed at the top of the log and stored by the runner in
<run>/run_config.json.

    python tools/nist_gui.py

Window layout:
    Cases    - parameter sets found in results/tables (multi-select),
               ready-made 0/1 bit files, and/or a parameter CSV
    Tests    - auto / all / a custom set of the 15 STS tests
    Options  - sequence building, streams, test parameters, STS location
    Log      - live runner output
    Results  - PASS / FAIL per case and test (double-click a row to open
               that case's folder); "Load run..." shows an older run

Uses only the standard library (tkinter). Like the runner itself it needs a
machine where STS builds (Linux/WSL); on a headless server use X forwarding
or WSLg.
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
import nist_runner as nr  # noqa: E402  (test table, defaults and case discovery)

DEFAULT_OUT = nr.PROJECT_ROOT / "results" / "nist_runs"

# key, CLI flag, label
PARAM_FIELDS = [
    ("blockfreq",  "--block-freq-m",  "Block Frequency M"),
    ("nonoverlap", "--nonoverlap-m",  "Non-overlapping template m"),
    ("overlap",    "--overlap-m",     "Overlapping template m"),
    ("apen",       "--apen-m",        "Approximate Entropy m"),
    ("serial",     "--serial-m",      "Serial m"),
    ("linear",     "--linear-m",      "Linear Complexity M"),
]

STATUS_COLOURS = {
    "PASS": "#1b7a2f",
    "FAIL": "#b3261e",
    "SKIPPED": "#777777",
    "NO RESULT": "#a15c00",
}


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


class NistGui:
    def __init__(self, root):
        self.root = root
        root.title("NIST SP 800-22 Runner")
        root.geometry("1250x900")
        root.minsize(1000, 700)

        self.q = queue.Queue()
        self.proc = None
        self.tmp_csv = None
        self.run_dir = None
        self.cases_total = 0
        self.cases_done = 0
        self.case_rows = {}         # tree iid -> case dict from nr.discover_cases()
        self.result_dirs = {}       # results tree iid -> case folder

        # ---- variables
        self.csv_var = tk.StringVar()
        self.threshold_var = tk.StringVar(value="0.8")
        self.discard_var = tk.BooleanVar(value=True)
        self.invert_var = tk.BooleanVar(value=False)
        self.max_bits_var = tk.StringVar()
        self.mode_var = tk.StringVar(value="auto")
        self.test_vars = {t[0]: tk.BooleanVar(value=t[3] <= 1_000) for t in nr.TESTS}
        self.streams_var = tk.StringVar(value="1")
        self.stream_len_var = tk.StringVar()
        self.param_vars = {k: tk.StringVar() for k, _, _ in PARAM_FIELDS}
        self.sts_var = tk.StringVar(value=os.environ.get("NIST_STS_DIR", ""))
        self.out_var = tk.StringVar(value=str(DEFAULT_OUT))
        self.tag_var = tk.StringVar()
        self.timeout_var = tk.StringVar(value="3600")
        self.status_var = tk.StringVar(value="Ready.")

        self._build_ui()
        self._on_mode_change()
        self.refresh_cases()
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
        top.columnconfigure(1, weight=2)
        top.columnconfigure(2, weight=2)
        top.rowconfigure(0, weight=1)

        self._build_cases(top).grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        self._build_tests(top).grid(row=0, column=1, sticky="nsew", padx=6)
        self._build_options(top).grid(row=0, column=2, sticky="nsew", padx=(6, 0))

        bottom = ttk.Frame(paned)
        paned.add(bottom, weight=2)
        self._build_output(bottom)

        bar = ttk.Frame(self.root)
        bar.pack(fill=tk.X, padx=8, pady=8)
        self.run_btn = ttk.Button(bar, text="Run tests", command=self.on_run)
        self.run_btn.pack(side=tk.LEFT)
        self.stop_btn = ttk.Button(bar, text="Stop", command=self.on_stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=6)
        ttk.Button(bar, text="Load run...", command=self.on_load_run).pack(side=tk.LEFT)
        ttk.Button(bar, text="Open run folder", command=self.on_open_run).pack(side=tk.LEFT, padx=6)
        self.progress = ttk.Progressbar(bar, length=180, mode="determinate")
        self.progress.pack(side=tk.RIGHT)
        ttk.Label(bar, textvariable=self.status_var).pack(side=tk.RIGHT, padx=10)

    def _build_cases(self, parent):
        frame = ttk.LabelFrame(parent, text="Cases")
        nb = ttk.Notebook(frame)
        nb.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)

        # ---- parameter sets in results/tables
        tab = ttk.Frame(nb)
        nb.add(tab, text="Parameter sets")
        cols = ("pulse", "temp", "current", "tables")
        self.case_tree = ttk.Treeview(tab, columns=cols, show="headings", selectmode="extended")
        for c, title, w in zip(cols, ("Pulse (ns)", "T (K)", "I (mA)", "Tables"), (90, 70, 80, 70)):
            self.case_tree.heading(c, text=title)
            self.case_tree.column(c, width=w, anchor=tk.E)
        sb = ttk.Scrollbar(tab, orient=tk.VERTICAL, command=self.case_tree.yview)
        self.case_tree.configure(yscrollcommand=sb.set)
        self.case_tree.grid(row=0, column=0, columnspan=4, sticky="nsew")
        sb.grid(row=0, column=4, sticky="ns")
        tab.rowconfigure(0, weight=1)
        tab.columnconfigure(3, weight=1)
        ttk.Button(tab, text="All", width=6,
                   command=lambda: self.case_tree.selection_set(self.case_tree.get_children())
                   ).grid(row=1, column=0, pady=4, sticky="w")
        ttk.Button(tab, text="None", width=6,
                   command=lambda: self.case_tree.selection_set(())
                   ).grid(row=1, column=1, pady=4, padx=4, sticky="w")
        ttk.Button(tab, text="Refresh", command=self.refresh_cases).grid(row=1, column=2, pady=4, sticky="w")
        self.case_info = ttk.Label(tab, text="", foreground="#555")
        self.case_info.grid(row=1, column=3, columnspan=2, sticky="e")
        self.case_tree.bind("<<TreeviewSelect>>", lambda e: self._update_case_info())

        # ---- bit files
        tab = ttk.Frame(nb)
        nb.add(tab, text="Bit files")
        self.bits_list = tk.Listbox(tab, selectmode=tk.EXTENDED, activestyle="none")
        self.bits_list.grid(row=0, column=0, columnspan=3, sticky="nsew")
        tab.rowconfigure(0, weight=1)
        tab.columnconfigure(2, weight=1)
        ttk.Button(tab, text="Add...", command=self.on_add_bits).grid(row=1, column=0, pady=4, sticky="w")
        ttk.Button(tab, text="Remove", command=self.on_remove_bits).grid(row=1, column=1, pady=4, padx=4, sticky="w")
        ttk.Label(tab, text="ASCII 0/1 files, tested as supplied", foreground="#555"
                  ).grid(row=1, column=2, sticky="e")

        # ---- CSV
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="CSV")
        ttk.Label(tab, text="CSV with pulse_ns, temperature_K, current_mA, threshold:"
                  ).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Entry(tab, textvariable=self.csv_var).grid(row=1, column=0, sticky="ew", pady=4)
        ttk.Button(tab, text="Browse...", command=self.on_browse_csv).grid(row=1, column=1, padx=4)
        ttk.Button(tab, text="Clear", command=lambda: self.csv_var.set("")).grid(row=2, column=1, padx=4, sticky="ew")
        tab.columnconfigure(0, weight=1)

        ttk.Label(frame, text="Everything selected in all three tabs is run, one case each.",
                  foreground="#555").pack(anchor="w", padx=6, pady=(0, 6))
        return frame

    def _build_tests(self, parent):
        frame = ttk.LabelFrame(parent, text="Tests")
        modes = ttk.Frame(frame)
        modes.pack(fill=tk.X, padx=6, pady=(6, 2))
        for value, text in (("auto", "Auto (all that fit)"), ("all", "All 15"), ("custom", "Custom")):
            ttk.Radiobutton(modes, text=text, value=value, variable=self.mode_var,
                            command=self._on_mode_change).pack(side=tk.LEFT, padx=(0, 8))

        grid = ttk.Frame(frame)
        grid.pack(fill=tk.BOTH, expand=True, padx=6)
        ttk.Label(grid, text="min bits / stream", foreground="#555").grid(row=0, column=1, sticky="e")
        self.test_checks = []
        for r, (tid, _, name, min_len, _) in enumerate(nr.TESTS, start=1):
            cb = ttk.Checkbutton(grid, text=f"{tid:>2}. {name}", variable=self.test_vars[tid])
            cb.grid(row=r, column=0, sticky="w")
            ttk.Label(grid, text=f"{min_len:,}", foreground="#555").grid(row=r, column=1, sticky="e", padx=(12, 0))
            self.test_checks.append(cb)
        grid.columnconfigure(0, weight=1)

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X, padx=6, pady=6)
        self.check_all_btn = ttk.Button(btns, text="Check all", command=lambda: self._set_tests(True))
        self.check_all_btn.pack(side=tk.LEFT)
        self.check_none_btn = ttk.Button(btns, text="Check none", command=lambda: self._set_tests(False))
        self.check_none_btn.pack(side=tk.LEFT, padx=4)
        return frame

    def _build_options(self, parent):
        frame = ttk.LabelFrame(parent, text="Options")
        f = ttk.Frame(frame, padding=6)
        f.pack(fill=tk.BOTH, expand=True)
        f.columnconfigure(1, weight=1)
        row = 0

        def heading(text):
            nonlocal row
            ttk.Label(f, text=text, font=("TkDefaultFont", 9, "bold")).grid(
                row=row, column=0, columnspan=3, sticky="w", pady=(8 if row else 0, 2))
            row += 1

        def entry(label, var, hint="", browse=None):
            nonlocal row
            ttk.Label(f, text=label).grid(row=row, column=0, sticky="w")
            ttk.Entry(f, textvariable=var, width=12).grid(row=row, column=1, sticky="ew", padx=4, pady=1)
            if browse:
                ttk.Button(f, text="...", width=3, command=browse).grid(row=row, column=2)
            elif hint:
                ttk.Label(f, text=hint, foreground="#777").grid(row=row, column=2, sticky="w")
            row += 1

        heading("Sequence")
        entry("|mz| threshold", self.threshold_var)
        ttk.Checkbutton(f, text="Discard invalid runs (else force by sign of mz)",
                        variable=self.discard_var).grid(row=row, column=0, columnspan=3, sticky="w")
        row += 1
        ttk.Checkbutton(f, text="Invert bits (SWITCHED = 1)",
                        variable=self.invert_var).grid(row=row, column=0, columnspan=3, sticky="w")
        row += 1
        entry("Max bits", self.max_bits_var, "all")

        heading("Streams")
        entry("Number of streams", self.streams_var)
        entry("Bits per stream", self.stream_len_var, "all / streams")

        heading("Test parameters (blank = STS default)")
        for key, _, label in PARAM_FIELDS:
            entry(label, self.param_vars[key], f"{nr.PARAM_DEFAULTS[key]}")

        heading("Environment")
        entry("STS directory", self.sts_var, browse=self.on_browse_sts)
        entry("Output folder", self.out_var, browse=self.on_browse_out)
        entry("Run tag", self.tag_var, "optional")
        entry("Timeout / case (s)", self.timeout_var)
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

        # ---- results
        tab = ttk.Frame(nb)
        nb.add(tab, text="Results")
        self.results_tab = tab
        cols = ("id", "test", "min_p", "uniformity_p", "proportion", "result", "note")
        self.res_tree = ttk.Treeview(tab, columns=cols, show="tree headings")
        self.res_tree.heading("#0", text="Case")
        self.res_tree.column("#0", width=260)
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
        self.res_tree.bind("<Double-1>", self._on_result_double_click)

    # ========================================================================
    # CASE SOURCES
    # ========================================================================

    def refresh_cases(self):
        """Scan results/tables in the background (counting tables can be slow)."""
        self.case_tree.delete(*self.case_tree.get_children())
        self.case_rows.clear()
        self.case_info.configure(text="Scanning results/tables ...")

        def scan():
            try:
                self.q.put(("cases", nr.discover_cases()))
            except Exception as e:
                self.q.put(("cases_error", str(e)))
        threading.Thread(target=scan, daemon=True).start()

    def _fill_cases(self, cases):
        for c in cases:
            iid = self.case_tree.insert("", tk.END, values=(
                f"{c['pulse']:.4f}", f"{c['temperature']:g}", f"{c['current']:.3f}", c["tables"]))
            self.case_rows[iid] = c
        if not cases:
            self.case_info.configure(text=f"No parameter folders in {nr.builder.TABLES_ROOT}")
        else:
            self._update_case_info()

    def _update_case_info(self):
        sel = self.case_tree.selection()
        n_tables = sum(self.case_rows[i]["tables"] for i in sel)
        self.case_info.configure(text=f"{len(sel)} of {len(self.case_rows)} selected"
                                      + (f"  ({n_tables:,} tables)" if sel else ""))

    def on_add_bits(self):
        paths = filedialog.askopenfilenames(title="Select 0/1 bit files",
                                            filetypes=[("Text", "*.txt"), ("All files", "*")])
        existing = set(self.bits_list.get(0, tk.END))
        for p in paths:
            if p not in existing:
                self.bits_list.insert(tk.END, p)

    def on_remove_bits(self):
        for i in reversed(self.bits_list.curselection()):
            self.bits_list.delete(i)

    def on_browse_csv(self):
        p = filedialog.askopenfilename(title="Parameter CSV", initialdir=str(HERE / "inputbuilder_NIST"),
                                       filetypes=[("CSV", "*.csv"), ("All files", "*")])
        if p:
            self.csv_var.set(p)

    def on_browse_sts(self):
        p = filedialog.askdirectory(title="sts-2.1.2 directory")
        if p:
            self.sts_var.set(p)

    def on_browse_out(self):
        p = filedialog.askdirectory(title="Output folder", initialdir=self.out_var.get() or None)
        if p:
            self.out_var.set(p)

    # ========================================================================
    # TESTS
    # ========================================================================

    def _on_mode_change(self):
        state = "!disabled" if self.mode_var.get() == "custom" else "disabled"
        for w in self.test_checks + [self.check_all_btn, self.check_none_btn]:
            w.state([state])

    def _set_tests(self, value):
        for v in self.test_vars.values():
            v.set(value)

    # ========================================================================
    # RUN
    # ========================================================================

    @staticmethod
    def _number(var, name, kind=int, minimum=None, optional=True):
        text = var.get().strip()
        if not text:
            if optional:
                return None
            raise ValueError(f"{name} is required.")
        try:
            value = kind(text)
        except ValueError:
            raise ValueError(f"{name}: '{text}' is not a valid {'integer' if kind is int else 'number'}.")
        if minimum is not None and value < minimum:
            raise ValueError(f"{name} must be >= {minimum}.")
        return value

    def build_command(self):
        """Return (cmd, tmp_csv_path or None, n_cases). Raises ValueError on bad input."""
        threshold = self._number(self.threshold_var, "Threshold", float, 0, optional=False)
        cmd = [sys.executable, "-u", str(RUNNER)]
        tmp_csv, n_cases = None, 0

        selected = [self.case_rows[i] for i in self.case_tree.selection()]
        if selected:
            # Selected parameter sets are passed as a CSV so that exactly these
            # combinations run (--pulse/--temperature/--current takes the product).
            fd, tmp_csv = tempfile.mkstemp(prefix="nist_gui_cases_", suffix=".csv")
            with os.fdopen(fd, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["pulse_ns", "temperature_K", "current_mA", "threshold"])
                for c in selected:
                    w.writerow([c["pulse"], c["temperature"], c["current"], threshold])
            cmd += ["--csv", tmp_csv]
            n_cases += len(selected)

        user_csv = self.csv_var.get().strip()
        if user_csv:
            if tmp_csv:
                # runner accepts one --csv; append the user's rows to ours
                rows = nr.builder.load_parameter_rows(user_csv)
                with open(tmp_csv, "a", newline="") as f:
                    w = csv.writer(f)
                    for r in rows:
                        w.writerow([r["pulse_ns"], r["temperature_K"], r["current_mA"],
                                    r.get("threshold") or threshold])
            else:
                if not Path(user_csv).is_file():
                    raise ValueError(f"CSV not found: {user_csv}")
                rows = nr.builder.load_parameter_rows(user_csv)
                cmd += ["--csv", user_csv]
            n_cases += len(rows)

        bit_files = list(self.bits_list.get(0, tk.END))
        if bit_files:
            cmd += ["--bits-file", *bit_files]
            n_cases += len(bit_files)

        if n_cases == 0:
            raise ValueError("Select at least one parameter set, bit file or CSV.")

        cmd += ["--threshold", f"{threshold:g}"]
        if not self.discard_var.get():
            cmd.append("--keep-invalids")
        if self.invert_var.get():
            cmd.append("--invert")
        max_bits = self._number(self.max_bits_var, "Max bits", minimum=1)
        if max_bits:
            cmd += ["--max-bits", str(max_bits)]

        mode = self.mode_var.get()
        if mode == "custom":
            ids = [tid for tid, v in self.test_vars.items() if v.get()]
            if not ids:
                raise ValueError("Custom test selection is empty.")
            cmd += ["--tests", ",".join(map(str, ids))]
        else:
            cmd += ["--tests", mode]

        cmd += ["--streams", str(self._number(self.streams_var, "Number of streams", minimum=1, optional=False))]
        stream_len = self._number(self.stream_len_var, "Bits per stream", minimum=1)
        if stream_len:
            cmd += ["--stream-length", str(stream_len)]

        for key, flag, label in PARAM_FIELDS:
            value = self._number(self.param_vars[key], label, minimum=1)
            if value is not None:
                cmd += [flag, str(value)]

        if self.sts_var.get().strip():
            cmd += ["--sts-dir", self.sts_var.get().strip()]
        cmd += ["--out", self.out_var.get().strip() or str(DEFAULT_OUT)]
        tag = re.sub(r"[^A-Za-z0-9_.-]", "_", self.tag_var.get().strip())
        if tag:
            cmd += ["--tag", tag]
        cmd += ["--timeout", str(self._number(self.timeout_var, "Timeout", minimum=1, optional=False))]
        return cmd, tmp_csv, n_cases

    def on_run(self):
        if self.proc:
            return
        try:
            cmd, self.tmp_csv, n_cases = self.build_command()
        except Exception as e:
            for leftover in Path(tempfile.gettempdir()).glob("nist_gui_cases_*.csv"):
                leftover.unlink(missing_ok=True)
            messagebox.showerror("Cannot start", str(e), parent=self.root)
            return

        self._clear_log()
        self.res_tree.delete(*self.res_tree.get_children())
        self.result_dirs.clear()
        self.run_dir = None
        self.cases_total, self.cases_done = n_cases, 0
        self.progress.configure(maximum=n_cases, value=0)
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
        self.status_var.set(f"Running {n_cases} case(s) ...")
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
        has_results = bool(self.res_tree.get_children())
        messages = {0: "Finished: all tests passed.",
                    1: ("Finished: some tests FAILED." if has_results
                        else "Runner stopped with an error - see log."),
                    2: "Finished: some cases errored - see log."}
        self.status_var.set(messages.get(code, f"Stopped (exit code {code})."))
        self._log(f"\n[runner exited with code {code}]\n", "cmd")
        if self.res_tree.get_children():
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
                elif kind == "cases":
                    self._fill_cases(value)
                elif kind == "cases_error":
                    self.case_info.configure(text=f"Scan failed: {value}")
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    @staticmethod
    def _status_tag(s):
        """Colour tag for a runner output line (result rows and failed cases)."""
        if s.startswith("CASE FAILED"):
            return "FAIL"
        return next((st for st in ("FAIL", "PASS", "SKIPPED", "NO RESULT")
                     if s.endswith(st) or f" {st} (" in s), None)

    def _handle_line(self, line):
        s = line.strip()
        self._log(line, self._status_tag(s))

        m = re.match(r"Run folder:\s*(.+)$", s)
        if m:
            self.run_dir = Path(m[1])
        m = re.match(r"Cases:\s*(\d+)$", s)
        if m:
            self.cases_total = int(m[1])
            self.progress.configure(maximum=max(self.cases_total, 1))
        if s.startswith("=>") or s.startswith("CASE FAILED"):
            self.cases_done += 1
            self.progress.configure(value=self.cases_done)
            self.status_var.set(f"Case {self.cases_done} / {self.cases_total} done")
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

    def load_results(self, run_dir):
        """Show every <run_dir>/<case>/results.json in the results tree."""
        self.res_tree.delete(*self.res_tree.get_children())
        self.result_dirs.clear()
        for path in sorted(Path(run_dir).glob("*/results.json")):
            try:
                res = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            ran = [t for t in res["tests"] if t["status"] in ("PASS", "FAIL")]
            npass = sum(t["status"] == "PASS" for t in ran)
            summary = (f"{npass}/{len(ran)} passed   bits={res['length']:,}   "
                       f"{res['streams']} x {res['stream_length']:,}   ones={res['ones_fraction']:.4f}")
            parent = self.res_tree.insert("", tk.END, text=res["case"], open=True,
                                          values=("", "", "", "", "", "", summary),
                                          tags=("case", "PASS" if ran and npass == len(ran) else "FAIL"))
            self.result_dirs[parent] = path.parent
            for t in res["tests"]:
                iid = self.res_tree.insert(parent, tk.END, text="", tags=(t["status"],), values=(
                    t["id"], t["name"], fmt_p(t.get("min_pvalue")), fmt_p(t.get("uniformity_p")),
                    t.get("proportion", "-"), t["status"], t.get("note", "")))
                self.result_dirs[iid] = path.parent

    def _on_result_double_click(self, event):
        iid = self.res_tree.identify_row(event.y)
        folder = self.result_dirs.get(iid)
        if folder:
            self._open(folder)

    def on_load_run(self):
        start = self.out_var.get().strip() or str(DEFAULT_OUT)
        p = filedialog.askdirectory(title="Select a run folder",
                                    initialdir=start if Path(start).is_dir() else None)
        if not p:
            return
        self.run_dir = Path(p)
        self.load_results(self.run_dir)
        if not self.res_tree.get_children():
            messagebox.showinfo("Load run", "No <case>/results.json found in that folder.", parent=self.root)
            return
        report = self.run_dir / "report.txt"
        self._clear_log()
        if report.exists():
            self._log(f"# {report}\n\n")
            for line in report.read_text(errors="replace").splitlines(keepends=True):
                self._log(line, self._status_tag(line.strip()))
        self.status_var.set(f"Loaded {self.run_dir.name}")
        self.out_nb.select(1)

    def on_open_run(self):
        if self.run_dir and self.run_dir.exists():
            self._open(self.run_dir)
        else:
            out = Path(self.out_var.get().strip() or DEFAULT_OUT)
            if out.exists():
                self._open(out)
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
