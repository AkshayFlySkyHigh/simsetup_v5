#!/usr/bin/env python3
"""
NIST SP 800-22 automation.

For every selected parameter set (or a ready-made bit file) this tool
    1. builds the 0/1 sequence from results/tables (via inputbuilder_NIST/builder.py),
    2. runs the NIST STS `assess` binary non-interactively with the chosen tests,
    3. parses the STS output and prints PASS / FAIL for every test,
    4. stores every input and output file in one folder per case.

Output layout (default root: <project>/results/nist_runs):

    <run_id>/
        run_config.json              arguments, STS location, time stamp, per-case settings
        cases.csv                    copy of --csv (if used)
        summary.csv                  one row per (case, test)
        overview.json                final summary table data (one entry per case)
        report.txt                   same tables as printed on screen, incl. SUMMARY
        <case>/
            input/
                bits.txt             sequence that was tested
                input_info.json      parameters, bit counts, sha256, bit mapping
            output/
                assess_stdin.txt     answers fed to the STS menu
                assess_stdout.txt    STS console output
                finalAnalysisReport.txt
                freq.txt
                experiments/AlgorithmTesting/<Test>/{stats,results}.txt
            results.json             parsed per-test results
            results.txt              printed table

Usage:
    python tools/nist_runner.py                       interactive menu: one or more tests, each
                                                      = parameter set + seeds + NIST tests
    python tools/nist_runner.py --list                list available parameter sets
    python tools/nist_runner.py --pulse 0.2088 --temperature 300 --current -0.1 \
                                --tests 1,2,3,4,5,7                  (all seeds)
    python tools/nist_runner.py --pulse 0.2088 --temperature 300 --current=-0.1 \
                                --start-seed 1 --end-seed 1500       (seed range)
    python tools/nist_runner.py --pulse 0.2088 --temperature 300 --current=-0.1 \
                                --start-seed 1 --valid-runs 1000     (start seed + valid runs)
    python tools/nist_runner.py --csv my_cases.csv --tests auto
    python tools/nist_runner.py --bits-file seq.txt --tests all

CSV columns: pulse_ns, temperature_K, current_mA, threshold, and optionally per
row start_seed, end_seed, valid_runs, keep_invalids (0/1), tests (e.g. "1 2 3").
Every row/case is tested separately; a final SUMMARY table lists all of them.

Tests: "auto" (default) = every test whose minimum input length is met,
"all" = all 15 (tests that are too short are reported as SKIPPED), or a
comma list of numbers / names, e.g. 1,2,7 or frequency,runs,dft.

The STS directory is found via --sts-dir, $NIST_STS_DIR, or a few default
places. If `assess` is not built yet, the tool tries `make` in that directory.
Needs a machine where STS compiles (Linux/WSL), like the DGX or the 4070.
"""

import argparse
import csv
import hashlib
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent

sys.path.insert(0, str(HERE / "inputbuilder_NIST"))
import builder  # noqa: E402  (shares path layout and bit mapping with the NIST input builder)

DEFAULT_THRESHOLD = 0.8  # |mz| classification threshold
ALPHA = 0.01            # STS significance level (defs.h)
UNIFORMITY_ALPHA = 0.0001

# ============================================================================
# NIST TEST TABLE  (menu order of assess; names = STS directory names)
# id, STS dir name, display name, minimum input length, parameter key
# ============================================================================

TESTS = [
    (1,  "Frequency",                "Frequency (Monobit)",            100,       None),
    (2,  "BlockFrequency",           "Block Frequency",                128,       "blockfreq"),
    (3,  "CumulativeSums",           "Cumulative Sums",                100,       None),
    (4,  "Runs",                     "Runs",                           100,       None),
    (5,  "LongestRun",               "Longest Run of Ones",            128,       None),
    (6,  "Rank",                     "Rank",                           38_912,    None),
    (7,  "FFT",                      "Discrete Fourier Transform",     1_000,     None),
    (8,  "NonOverlappingTemplate",   "Non-overlapping Template",       1_000_000, "nonoverlap"),
    (9,  "OverlappingTemplate",      "Overlapping Template",           1_000_000, "overlap"),
    (10, "Universal",                "Universal (Maurer)",             387_840,   None),
    (11, "ApproximateEntropy",       "Approximate Entropy",            65_536,    "apen"),
    (12, "RandomExcursions",         "Random Excursions",              1_000_000, None),
    (13, "RandomExcursionsVariant",  "Random Excursions Variant",      1_000_000, None),
    (14, "Serial",                   "Serial",                         1_000_000, "serial"),
    (15, "LinearComplexity",         "Linear Complexity",              1_000_000, "linear"),
]
BY_ID = {t[0]: t for t in TESTS}

# Order in which assess asks for parameter changes (utilities.c: fixParameters)
PARAM_ORDER = ["blockfreq", "nonoverlap", "overlap", "apen", "serial", "linear"]
PARAM_DEFAULTS = {"blockfreq": 128, "nonoverlap": 9, "overlap": 9,
                  "apen": 10, "serial": 16, "linear": 500}
PARAM_TEST = {t[4]: t[0] for t in TESTS if t[4]}

ALIASES = {
    "monobit": 1, "freq": 1, "frequency": 1,
    "blockfrequency": 2, "blockfreq": 2, "block": 2,
    "cusum": 3, "cumulativesums": 3, "cumsum": 3,
    "runs": 4,
    "longestrun": 5, "longestrunofones": 5, "longest": 5,
    "rank": 6,
    "dft": 7, "fft": 7, "spectral": 7, "discretefouriertransform": 7,
    "nonoverlapping": 8, "nonoverlappingtemplate": 8, "nonperiodic": 8,
    "overlapping": 9, "overlappingtemplate": 9,
    "universal": 10, "maurer": 10,
    "apen": 11, "approximateentropy": 11,
    "randomexcursions": 12, "excursions": 12,
    "randomexcursionsvariant": 13, "variant": 13,
    "serial": 14,
    "linearcomplexity": 15, "linear": 15,
}


# ============================================================================
# STS LOCATION
# ============================================================================

STS_NAMES = ("sts-2.1.2", "sts", "sts-2_1_2/sts-2.1.2")   # last one: layout of NIST's zip


def sts_candidates(sts_dir_arg):
    """Places to look for STS, most specific first."""
    home = Path.home()
    candidates = []
    if sts_dir_arg:
        candidates.append(Path(sts_dir_arg).expanduser())
    if os.environ.get("NIST_STS_DIR"):
        candidates.append(Path(os.environ["NIST_STS_DIR"]).expanduser())
    bases = [HERE, HERE / "inputbuilder_NIST", HERE / "inputbuilder_NIST" / "generated_files",
             PROJECT_ROOT, PROJECT_ROOT.parent, home, home / "fast_data"]
    # same locations in sibling projects (e.g. ~/fast_data/simsetup_v3), where STS may already be built
    for sib in sorted(PROJECT_ROOT.parent.glob("simsetup*"), reverse=True):
        if sib.is_dir() and sib.resolve() != PROJECT_ROOT:
            bases += [sib / "tools", sib / "tools" / "inputbuilder_NIST",
                      sib / "tools" / "inputbuilder_NIST" / "generated_files"]
    for base in bases:
        candidates += [base / name for name in STS_NAMES]
    return list(dict.fromkeys(candidates))


def find_sts(sts_dir_arg):
    """Return (sts_dir, assess_path). Builds assess with make if needed."""
    candidates = sts_candidates(sts_dir_arg)
    if sts_dir_arg and not candidates[0].is_dir():
        sys.exit(f"ERROR: --sts-dir {sts_dir_arg} does not exist.")

    for c in candidates:
        if not (c / "src" / "assess.c").exists() and not (c / "assess").exists():
            continue
        for exe_name in ("assess", "assess.exe"):
            if (c / exe_name).exists():
                return c.resolve(), (c / exe_name).resolve()
        if (c / "makefile").exists() or (c / "Makefile").exists():
            print(f"Building STS in {c} ...")
            r = subprocess.run(["make"], cwd=c, capture_output=True, text=True)
            if r.returncode == 0 and (c / "assess").exists():
                return c.resolve(), (c / "assess").resolve()
            sys.exit(f"ERROR: `make` failed in {c}:\n{r.stdout}\n{r.stderr}")
    searched = "\n".join(f"  {c}" for c in candidates)
    sys.exit(
        "ERROR: NIST STS (sts-2.1.2) not found. Looked in:\n" + searched + "\n\n"
        "Find an existing copy with\n"
        "  find ~ -name assess.c -path '*sts*' 2>/dev/null\n"
        "and pass its folder (the one containing src/ and makefile) with\n"
        "  --sts-dir <folder>   or   export NIST_STS_DIR=<folder>\n"
        "or download sts-2.1.2 from https://csrc.nist.gov/projects/random-bit-generation/"
        "documentation-and-software and unpack it into one of the places above.")


# ============================================================================
# TEST SELECTION
# ============================================================================

def parse_tests(spec):
    """'auto' | 'all' | '1,2,7' | 'frequency,runs'  ->  'auto' | 'all' | sorted ids."""
    spec = (spec or "auto").strip().lower()
    if spec in ("auto", "all"):
        return spec
    ids = set()
    for tok in re.split(r"[,\s]+", spec):
        if not tok:
            continue
        if tok.isdigit():
            n = int(tok)
        else:
            n = ALIASES.get(re.sub(r"[^a-z]", "", tok))
        if n not in BY_ID:
            raise ValueError(f"unknown test '{tok}'")
        ids.add(n)
    return sorted(ids)


def resolve_tests(selection, stream_length):
    """Return (run_ids, skipped{id: reason})."""
    if selection == "auto":
        ids = [t[0] for t in TESTS if stream_length >= t[3]]
        skipped = {}
    else:
        wanted = [t[0] for t in TESTS] if selection == "all" else selection
        ids, skipped = [], {}
        for i in wanted:
            if stream_length >= BY_ID[i][3]:
                ids.append(i)
            else:
                skipped[i] = f"needs >= {BY_ID[i][3]:,} bits per stream (have {stream_length:,})"
    return ids, skipped


# ============================================================================
# CASES
# ============================================================================

FOLDER_RE = re.compile(r"^([0-9.]+)ns_([0-9.]+)K_(-?[0-9.]+)mA$")


def discover_cases():
    """All parameter folders found in results/tables."""
    out = []
    root = builder.TABLES_ROOT
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        m = FOLDER_RE.match(d.name)
        if d.is_dir() and m:
            n = sum(1 for p in d.rglob("*") if p.suffix.lower() in builder.TABLE_EXTENSIONS)
            out.append({"pulse": float(m[1]), "temperature": float(m[2]),
                        "current": float(m[3]), "folder": d.name, "tables": n})
    return out


def case_name(pulse, temp, current, selection=None, discard=True):
    """Folder name of a case; seed selection and forced invalids are part of it so
    several tests of the same parameter set in one run don't collide."""
    f = builder.format_number
    name = f"T{f(temp, 2)}K_P{f(pulse, 4)}ns_I{f(current, 4)}mA"
    if selection and selection["mode"] == "range":
        name += f"_S{selection['start_seed']}-{selection['end_seed']}"
    elif selection and selection["mode"] == "start+count":
        name += f"_S{selection['start_seed']}_{selection['valid_runs']}valid"
    if not discard:
        name += "_forcedinv"
    return name


def make_seed_selection(start=None, end=None, valid=None):
    """Seed selection from separate inputs; None = all seeds.

    start + end   -> seed range (a missing end/start means the last/first seed)
    start + valid -> start seed + number of valid runs
    """
    if valid is not None and end is not None:
        raise ValueError("give either an end seed or a number of valid runs, not both")
    if valid is not None:
        if valid < 1:
            raise ValueError("number of valid runs must be >= 1")
        return {"mode": "start+count", "start_seed": start, "valid_runs": valid}
    if start is not None or end is not None:
        return {"mode": "range", "start_seed": start, "end_seed": end}
    return None


def build_case_from_params(pulse, temp, current, threshold, seed_selection=None, discard=None):
    """Case from results/tables. seed_selection None = all seeds; discard None = global setting."""
    old_discard = builder.DISCARD_INVALIDS
    if discard is not None:
        builder.DISCARD_INVALIDS = discard
    try:
        tables_dir = builder.build_tables_path(pulse, temp, current)
        rows = classify_seeds(tables_dir, threshold)
        if not rows:
            raise RuntimeError(f"no table files with a seed number in {tables_dir}")
        sel = dict(seed_selection or {"mode": "all"})
        if sel.get("start_seed") is None and sel["mode"] != "all":
            sel["start_seed"] = rows[0][0]
        if sel["mode"] == "range" and sel.get("end_seed") is None:
            sel["end_seed"] = rows[-1][0]
        chosen, n_bits = select_seeds(rows, sel)
        if n_bits == 0:
            raise RuntimeError(f"no valid runs for seed selection {sel}")
        if sel["mode"] == "start+count" and n_bits < sel["valid_runs"]:
            raise RuntimeError(f"only {n_bits} valid runs available from seed {sel['start_seed']} "
                               f"(wanted {sel['valid_runs']}); lower the number of valid runs")
        return build_case_from_seeds(pulse, temp, current, tables_dir, chosen, sel, threshold)
    finally:
        builder.DISCARD_INVALIDS = old_discard


def build_case_from_file(path):
    text = Path(path).read_text(encoding="ascii")
    bits = re.sub(r"\s+", "", text)
    bad = set(bits) - {"0", "1"}
    if bad:
        sys.exit(f"ERROR: {path} contains non-binary characters: {sorted(bad)}")
    return {"name": "file_" + re.sub(r"[^A-Za-z0-9_.-]", "_", Path(path).stem),
            "bits": bits,
            "info": {"source": "bits-file", "path": str(Path(path).resolve())}}


# ============================================================================
# RUN ONE CASE
# ============================================================================

def make_menu_answers(test_ids, streams, params):
    """Answers for assess' menu, in the order it asks (see assess.c)."""
    lines = ["0", "bits.txt"]                                   # input file
    lines += ["0", "".join("1" if i in test_ids else "0" for i in range(1, 16))]
    active = [k for k in PARAM_ORDER if PARAM_TEST[k] in test_ids]
    if active:                                                  # parameter menu appears
        for idx, key in enumerate(active, start=1):
            if params.get(key) is not None and params[key] != PARAM_DEFAULTS[key]:
                lines += [str(idx), str(params[key])]
        lines.append("0")
    lines += [str(streams), "0"]                                # #streams, ASCII format
    return lines


def read_floats(path):
    vals = []
    if path.exists():
        for tok in path.read_text(errors="replace").split():
            try:
                vals.append(float(tok))
            except ValueError:
                pass
    return vals


def parse_final_report(path):
    """-> {sts_test_name: [row, ...]} with row = dict(pvalue, passed, total, starred)."""
    rows = {}
    if not path.exists():
        return rows
    for line in path.read_text(errors="replace").splitlines():
        tok = line.split()
        if len(tok) < 13 or not all(t.isdigit() for t in tok[:10]):
            continue
        ratio = next((t for t in tok[10:] if re.fullmatch(r"\d+/\d+", t)), None)
        if ratio is None:
            continue
        passed, total = map(int, ratio.split("/"))
        try:
            pv = float(tok[10])
        except ValueError:
            pv = None                                           # "----": too few streams
        rows.setdefault(tok[-1], []).append(
            {"pvalue": pv, "passed": passed, "total": total, "starred": "*" in tok[10:]})
    return rows


def min_pass_count(m):
    """Minimum passing sequences (NIST 4.2.1); single sequence must simply pass."""
    if m <= 1:
        return m
    p = 1 - ALPHA
    return int((p - 3 * math.sqrt(p * ALPHA / m)) * m)


def judge(rows):
    ok = True
    for r in rows:
        if r["passed"] < min_pass_count(r["total"]):
            ok = False
        if r["pvalue"] is not None and r["pvalue"] < UNIFORMITY_ALPHA:
            ok = False
    return ok


def run_case(case, args, run_dir, assess, sts_dir, selection, params):
    bits = case["bits"]
    if args.max_bits:
        bits = bits[: args.max_bits]
    if args.invert:
        bits = bits.translate(str.maketrans("01", "10"))
    if len(bits) == 0:
        raise RuntimeError("empty bit sequence")

    streams = args.streams
    stream_len = args.stream_length or len(bits) // streams
    if stream_len * streams > len(bits):
        raise RuntimeError(f"{streams} x {stream_len} bits requested, only {len(bits)} available")

    test_ids, skipped = resolve_tests(selection, stream_len)

    cdir = run_dir / case["name"]
    in_dir, out_dir = cdir / "input", cdir / "output"
    in_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    # ---- inputs
    (in_dir / "bits.txt").write_text(bits + "\n", encoding="ascii")
    info = dict(case["info"])
    info.update({
        "length": len(bits), "ones": bits.count("1"), "zeros": bits.count("0"),
        "ones_fraction": bits.count("1") / len(bits),
        "sha256": hashlib.sha256(bits.encode()).hexdigest(),
        "bit_mapping": ("SWITCHED=1, NOT_SWITCHED=0" if args.invert
                        else "NOT_SWITCHED(mz>0)=1, SWITCHED(mz<0)=0") if info["source"] == "tables"
                       else "as supplied",
        "streams": streams, "stream_length": stream_len,
        "tests_requested": selection if isinstance(selection, str) else list(selection),
        "tests_run": test_ids, "tests_skipped": {str(k): v for k, v in skipped.items()},
        "test_parameters": {k: v for k, v in params.items() if v is not None},
    })
    (in_dir / "input_info.json").write_text(json.dumps(info, indent=2))

    seeds = (f"{info['first_seed']}-{info['last_seed']}" if "first_seed" in info else "-")
    result = {"case": case["name"], "length": len(bits), "stream_length": stream_len,
              "streams": streams, "ones_fraction": info["ones_fraction"], "seeds": seeds,
              "seed_selection": info.get("seed_selection"),
              "discard_invalids": info.get("discard_invalids"), "tests": []}

    for i, reason in skipped.items():
        result["tests"].append({"id": i, "name": BY_ID[i][2], "status": "SKIPPED", "note": reason})

    if test_ids:
        # ---- STS workspace
        for i in test_ids:
            (out_dir / "experiments" / "AlgorithmTesting" / BY_ID[i][1]).mkdir(parents=True, exist_ok=True)
        shutil.copy2(in_dir / "bits.txt", out_dir / "bits.txt")
        if 8 in test_ids and not (out_dir / "templates").exists():
            shutil.copytree(sts_dir / "templates", out_dir / "templates")

        answers = make_menu_answers(test_ids, streams, params)
        (out_dir / "assess_stdin.txt").write_text("\n".join(answers) + "\n")

        proc = subprocess.run([str(assess), str(stream_len)], cwd=out_dir,
                              input="\n".join(answers) + "\n", capture_output=True,
                              text=True, timeout=args.timeout)
        (out_dir / "assess_stdout.txt").write_text(proc.stdout + proc.stderr)
        # assess' exit code is unreliable (main() has no return); judge by its report
        base = out_dir / "experiments" / "AlgorithmTesting"
        if not (base / "finalAnalysisReport.txt").exists():
            raise RuntimeError(f"assess produced no report (exit {proc.returncode}); "
                               f"see {out_dir / 'assess_stdout.txt'}")

        # keep top-level copies; drop the helper copies used only to feed assess
        for name in ("finalAnalysisReport.txt", "freq.txt"):
            if (base / name).exists():
                shutil.copy2(base / name, out_dir / name)
        (out_dir / "bits.txt").unlink(missing_ok=True)
        shutil.rmtree(out_dir / "templates", ignore_errors=True)

        # ---- parse
        report = parse_final_report(base / "finalAnalysisReport.txt")
        for i in test_ids:
            _, dname, disp, _, _ = BY_ID[i]
            rows = report.get(dname, [])
            pvals = read_floats(base / dname / "results.txt")
            if not rows:
                result["tests"].append({"id": i, "name": disp, "status": "NO RESULT",
                                        "note": "STS produced no result (test not applicable to this sequence?)"})
                continue
            passed_n = sum(r["passed"] for r in rows)
            total_n = sum(r["total"] for r in rows)
            result["tests"].append({
                "id": i, "name": disp,
                "status": "PASS" if judge(rows) else "FAIL",
                "min_pvalue": min(pvals) if pvals else None,
                "n_pvalues": len(pvals),
                "proportion": f"{passed_n}/{total_n}",
                "uniformity_p": min((r["pvalue"] for r in rows if r["pvalue"] is not None), default=None),
                "sub_results": len(rows),
            })

    result["tests"].sort(key=lambda t: t["id"])
    (cdir / "results.json").write_text(json.dumps(result, indent=2))
    text = format_case(result)
    (cdir / "results.txt").write_text(text)
    return result, text


# ============================================================================
# REPORTING
# ============================================================================

def format_case(res):
    lines = [
        f"CASE {res['case']}",
        f"  bits={res['length']}  streams={res['streams']} x {res['stream_length']}  "
        f"ones={res['ones_fraction']:.4f}",
        f"  {'#':>2}  {'Test':<30} {'min p-value':>12} {'proportion':>11}  Result",
        "  " + "-" * 70,
    ]
    for t in res["tests"]:
        if t["status"] in ("SKIPPED", "NO RESULT"):
            lines.append(f"  {t['id']:>2}  {t['name']:<30} {'-':>12} {'-':>11}  {t['status']} ({t['note']})")
        else:
            lines.append(f"  {t['id']:>2}  {t['name']:<30} {t['min_pvalue']:>12.6f} "
                         f"{t['proportion']:>11}  {t['status']}")
    ran = [t for t in res["tests"] if t["status"] in ("PASS", "FAIL")]
    npass = sum(t["status"] == "PASS" for t in ran)
    lines.append(f"  => {npass}/{len(ran)} tests passed"
                 + (f", {len(res['tests']) - len(ran)} not run" if len(ran) != len(res["tests"]) else ""))
    return "\n".join(lines) + "\n"


SHORT_STATUS = {"PASS": "P", "FAIL": "F", "SKIPPED": "s", "NO RESULT": "?"}


def format_overview(entries):
    """Final table: one row per case, one column per NIST test.

    entries: [{"case": name, "result": result dict or None, "error": str or None}]
    """
    ids = sorted({t["id"] for e in entries if e["result"] for t in e["result"]["tests"]})
    w = max([len("Case")] + [len(e["case"]) for e in entries])
    head = (f"{'Case':<{w}}  {'bits':>9}  {'seeds':<11}"
            + "".join(f"{i:>4}" for i in ids) + "  passed")
    lines = ["=" * len(head),
             "SUMMARY   P = pass   F = fail   s = skipped (too short)   ? = no result   . = not run",
             "=" * len(head), head, "-" * len(head)]
    for e in entries:
        if e["error"]:
            lines.append(f"{e['case']:<{w}}  ERROR: {e['error']}")
            continue
        r = e["result"]
        st = {t["id"]: t["status"] for t in r["tests"]}
        ran = [s for s in st.values() if s in ("PASS", "FAIL")]
        lines.append(f"{r['case']:<{w}}  {r['length']:>9,}  {r.get('seeds', '-'):<11}"
                     + "".join(f"{SHORT_STATUS.get(st.get(i), '.'):>4}" for i in ids)
                     + f"  {sum(s == 'PASS' for s in ran)}/{len(ran)}")
    return "\n".join(lines) + "\n"


def write_summary_csv(path, results):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["case", "length", "seeds", "streams", "stream_length", "test_id", "test",
                    "status", "min_pvalue", "proportion", "note"])
        for r in results:
            for t in r["tests"]:
                w.writerow([r["case"], r["length"], r.get("seeds", ""), r["streams"],
                            r["stream_length"], t["id"],
                            t["name"], t["status"], t.get("min_pvalue", ""),
                            t.get("proportion", ""), t.get("note", "")])


# ============================================================================
# INTERACTIVE MENU
# ============================================================================

def ask(prompt, default=None):
    s = input(f"{prompt}" + (f" [{default}]" if default is not None else "") + ": ").strip()
    return s if s else (str(default) if default is not None else "")


def ask_int(prompt, default=None, lo=None, hi=None):
    while True:
        s = ask(prompt, default)
        try:
            v = int(s)
        except ValueError:
            print("  Please enter a whole number.")
            continue
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            print(f"  Please enter a number between {lo} and {hi}.")
            continue
        return v


def ask_yes(prompt, default="y"):
    while True:
        s = ask(prompt + " (y/n)", default).lower()
        if s in ("y", "yes", "n", "no"):
            return s.startswith("y")
        print("  Please enter y or n.")


SEED_RE = re.compile(r"seed[_-]?(\d+)", re.IGNORECASE)


def classify_seeds(tables_dir, threshold):
    """Read every table once -> [(seed, bit or None, status)] in seed order.

    Uses the builder's reader and classification, so the bits are identical to
    build_sequence(); bit None = discarded invalid run or unreadable table.
    """
    rows = []
    for path in builder.collect_table_files(tables_dir):
        m = SEED_RE.search(path.name)
        if not m:
            continue
        try:
            bit, status = builder.classify_mz(builder.read_table_mz(path), threshold)
        except Exception:
            bit, status = None, "FAILED"
        rows.append((int(m[1]), bit, status))
    return sorted(rows)


def select_seeds(rows, selection):
    """Apply a seed selection to classify_seeds() rows -> (chosen rows, number of bits).

    selection = {"mode": "all"}
              | {"mode": "range", "start_seed": a, "end_seed": b}
              | {"mode": "start+count", "start_seed": s, "valid_runs": n}
    "start+count" walks from the start seed until n usable runs are collected;
    fewer bits than n means the folder ran out of runs.
    """
    if selection["mode"] == "all":
        return list(rows), sum(r[1] is not None for r in rows)
    if selection["mode"] == "range":
        chosen = [r for r in rows if selection["start_seed"] <= r[0] <= selection["end_seed"]]
        return chosen, sum(r[1] is not None for r in chosen)
    chosen, got = [], 0
    for r in rows:
        if r[0] < selection["start_seed"]:
            continue
        chosen.append(r)
        got += r[1] is not None
        if got == selection["valid_runs"]:      # stop at the run that gives the last wanted bit
            break
    return chosen, got


def build_case_from_seeds(pulse, temp, current, tables_dir, rows, selection, threshold):
    """Case dict from the runs chosen by a seed selection."""
    stats = {"tables": len(rows), "valid_0": 0, "valid_1": 0, "invalid_discarded": 0,
             "invalid_forced_0": 0, "invalid_forced_1": 0, "failed_tables": 0}
    for _, _, status in rows:
        stats[status.lower() if status != "FAILED" else "failed_tables"] += 1
    return {
        "name": case_name(pulse, temp, current, selection, builder.DISCARD_INVALIDS),
        "bits": "".join(bit for _, bit, _ in rows if bit is not None),
        "info": {
            "source": "tables",
            "pulse_ns": pulse, "temperature_K": temp, "current_mA": current,
            "threshold": threshold,
            "discard_invalids": builder.DISCARD_INVALIDS,
            "tables_dir": str(tables_dir),
            "seed_selection": selection,
            "first_seed": rows[0][0], "last_seed": rows[-1][0],
            "builder_stats": stats,
        },
    }


def choose_seeds(rows):
    """All seeds, seed range, or start seed + number of valid runs. Returns (rows, selection)."""
    seeds = [s for s, _, _ in rows]
    while True:
        print("\nSeed selection:")
        print("  1. All seeds")
        print("  2. Seed range")
        print("  3. Start seed + number of valid runs")
        mode = ask("Choose [1/2/3]", "1")

        if mode == "1":
            selection = {"mode": "all"}
            chosen, valid = select_seeds(rows, selection)
            print(f"  All seeds {seeds[0]}-{seeds[-1]}: {len(chosen)} runs, {valid} valid -> {valid} bits")
            return chosen, selection

        if mode == "2":
            start = ask_int("  Start seed", seeds[0])
            end = ask_int("  End seed", seeds[-1])
            if start > end:
                start, end = end, start
            selection = {"mode": "range", "start_seed": start, "end_seed": end}
            chosen, valid = select_seeds(rows, selection)
            print(f"  Seeds {start}-{end}: {len(chosen)} runs found, {valid} valid -> {valid} bits")
            if valid == 0:
                print("  No valid runs in that range.")
                continue
            return chosen, selection

        if mode == "3":
            start = ask_int("  Start seed", seeds[0])
            after = [r for r in rows if r[0] >= start]
            available = sum(r[1] is not None for r in after)
            if available == 0:
                print(f"  No valid runs from seed {start} on.")
                continue
            wanted = ask_int("  Number of valid runs", available, lo=1)
            if wanted > available:
                print(f"  Only {available} valid runs available from seed {start} "
                      f"(seeds {after[0][0]}-{after[-1][0]}).")
                if not ask_yes(f"  Run with {available} iterations instead?"):
                    continue
                wanted = available
            selection = {"mode": "start+count", "start_seed": start, "valid_runs": wanted}
            chosen, _ = select_seeds(rows, selection)
            print(f"  Using seeds {chosen[0][0]}-{chosen[-1][0]}: "
                  f"{len(chosen)} runs, {wanted} valid -> {wanted} bits")
            return chosen, selection

        print("  Please enter 1, 2 or 3.")


def interactive_case(args, cases, cache):
    """One test: parameter set, discard, seeds, NIST tests -> case dict."""
    print("\nAvailable parameter sets:")
    print(f"  {'#':>3} {'pulse_ns':>9} {'T_K':>6} {'I_mA':>8} {'tables':>7}")
    for n, c in enumerate(cases, 1):
        print(f"  {n:>3} {c['pulse']:>9.4f} {c['temperature']:>6g} {c['current']:>8.3f} {c['tables']:>7}")
    cset = cases[ask_int(f"Select parameter set [1-{len(cases)}]", lo=1, hi=len(cases)) - 1]
    discard = ask_yes("Discard invalid runs")
    builder.DISCARD_INVALIDS = discard

    key = (cset["folder"], discard)
    if key not in cache:
        print(f"\nReading {cset['tables']} tables in {cset['folder']} "
              f"(|mz| threshold {args.threshold:g}) ...")
        cache[key] = classify_seeds(builder.TABLES_ROOT / cset["folder"], args.threshold)
    rows = cache[key]
    if not rows:
        print("  No table files with a seed number in their name were found.")
        return None
    count = lambda st: sum(r[2] == st for r in rows)
    valid = sum(r[1] is not None for r in rows)
    print(f"  seeds {rows[0][0]}-{rows[-1][0]}: {len(rows)} runs, {valid} usable "
          f"(0: {count('VALID_0')}, 1: {count('VALID_1')}, invalid: "
          f"{count('INVALID_DISCARDED') + count('INVALID_FORCED_0') + count('INVALID_FORCED_1')}"
          + (f", unreadable: {count('FAILED')}" if count("FAILED") else "") + ")")

    chosen, selection = choose_seeds(rows)
    case = build_case_from_seeds(cset["pulse"], cset["temperature"], cset["current"],
                                 builder.TABLES_ROOT / cset["folder"], chosen, selection, args.threshold)
    n_bits = len(case["bits"])

    print(f"\nTests (sequence = {n_bits:,} bits):")
    for t in TESTS:
        fits = "" if n_bits >= t[3] else "  (too short)"
        print(f"  [{t[0]:>2}] {t[2]:<30} min {t[3]:>9,} bits{fits}")
    while True:
        spec = ask("Select tests (numbers/names, 'auto' = all that fit, 'all')", "auto")
        try:
            parse_tests(spec)
            break
        except ValueError as e:
            print(f"  {e}")
    case["tests"] = spec
    return case


def interactive(args):
    """Collect one or more tests; each runs as its own case, summarised at the end."""
    cases = discover_cases()
    if not cases:
        sys.exit(f"No parameter folders found in {builder.TABLES_ROOT}. "
                 "Use --bits-file or --csv instead.")
    cache = {}
    while True:
        print(f"\n{'=' * 30} Test {len(args.prebuilt) + 1} {'=' * 30}")
        case = interactive_case(args, cases, cache)
        if case:
            args.prebuilt.append(case)
            print(f"\nQueued tests:")
            for n, c in enumerate(args.prebuilt, 1):
                print(f"  {n}. {c['name']:<40} {len(c['bits']):>9,} bits   tests: {c['tests']}")
        if not ask_yes("\nAdd another test to this run?", "n"):
            break
    if not args.prebuilt:
        sys.exit("No tests queued.")
    print()


# ============================================================================
# MAIN
# ============================================================================

def main():
    ap = argparse.ArgumentParser(description="Automated NIST SP 800-22 testing of simulated bit sequences.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split("Usage:")[1] if "Usage:" in __doc__ else None)
    sel = ap.add_argument_group("what to test")
    sel.add_argument("--pulse", type=float, nargs="+", help="pulse width(s) in ns")
    sel.add_argument("--temperature", type=float, nargs="+", help="temperature(s) in K")
    sel.add_argument("--current", type=float, nargs="+", help="current(s) in mA (signed)")
    sel.add_argument("--csv", type=Path, help="CSV with pulse_ns,temperature_K,current_mA[,threshold]")
    sel.add_argument("--bits-file", type=Path, nargs="+", help="existing ASCII 0/1 file(s)")
    sel.add_argument("--all-cases", action="store_true", help="every folder found in results/tables")
    sel.add_argument("--list", action="store_true", help="list available parameter sets and exit")
    seq = ap.add_argument_group("sequence building")
    seq.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                     help=f"|mz| threshold (default {DEFAULT_THRESHOLD})")
    seq.add_argument("--start-seed", type=int,
                     help="first seed (default: lowest). Alone or with --end-seed = seed range")
    seq.add_argument("--end-seed", type=int, help="last seed of a seed range (default: highest)")
    seq.add_argument("--valid-runs", type=int,
                     help="with --start-seed: collect this many valid runs (fails if there are fewer)")
    seq.add_argument("--keep-invalids", action="store_true",
                     help="force invalid runs to a bit by the sign of mz instead of discarding")
    seq.add_argument("--invert", action="store_true", help="SWITCHED=1 instead of builder default (NOT_SWITCHED=1)")
    seq.add_argument("--max-bits", type=int, help="use only the first N bits")
    tst = ap.add_argument_group("tests")
    tst.add_argument("--tests", default="auto", help="auto | all | 1,2,7 | frequency,runs,dft")
    tst.add_argument("--streams", type=int, default=1, help="number of bit streams (default 1)")
    tst.add_argument("--stream-length", type=int, help="bits per stream (default: all bits / streams)")
    tst.add_argument("--block-freq-m", type=int, help=f"Block Frequency block length (default 128)")
    tst.add_argument("--nonoverlap-m", type=int, help="Non-overlapping template length (default 9)")
    tst.add_argument("--overlap-m", type=int, help="Overlapping template length (default 9)")
    tst.add_argument("--apen-m", type=int, help="Approximate Entropy block length (default 10)")
    tst.add_argument("--serial-m", type=int, help="Serial block length (default 16)")
    tst.add_argument("--linear-m", type=int, help="Linear Complexity block length (default 500)")
    out = ap.add_argument_group("environment")
    out.add_argument("--sts-dir", help="path to sts-2.1.2 (or set NIST_STS_DIR)")
    out.add_argument("--out", type=Path, default=PROJECT_ROOT / "results" / "nist_runs")
    out.add_argument("--tag", default="", help="suffix for the run folder name")
    out.add_argument("--timeout", type=int, default=3600, help="seconds per case (default 3600)")
    args = ap.parse_args()
    args.prebuilt = []      # case dicts already built by the interactive menu

    if args.list:
        for c in discover_cases():
            print(f"{c['folder']:<32} tables={c['tables']}")
        return 0

    # check STS first so the interactive menu isn't answered in vain
    sts_dir, assess = find_sts(args.sts_dir)

    no_selection = not (args.pulse or args.temperature or args.current or args.csv
                        or args.bits_file or args.all_cases)
    if no_selection:
        interactive(args)                       # each case carries its own discard setting

    builder.DISCARD_INVALIDS = not args.keep_invalids

    # ---- seed selection for table-based cases (same choices as the interactive seed menu)
    try:
        seed_sel = make_seed_selection(args.start_seed, args.end_seed, args.valid_runs)
        selection = parse_tests(args.tests)
    except ValueError as e:
        sys.exit(f"ERROR: {e}")

    # ---- assemble cases: (label, builder, test selection or None = --tests)
    jobs = []
    for case in args.prebuilt:
        jobs.append((case["name"], lambda c=case: c, case.get("tests")))

    if args.pulse or args.temperature or args.current:
        if not (args.pulse and args.temperature and args.current):
            sys.exit("ERROR: give --pulse, --temperature and --current together.")
        for p, t, c in itertools.product(args.pulse, args.temperature, args.current):
            jobs.append((case_name(p, t, c),
                         lambda p=p, t=t, c=c: build_case_from_params(p, t, c, args.threshold, seed_sel),
                         None))

    if args.csv:
        # optional per-row columns: start_seed, end_seed, valid_runs, keep_invalids, tests
        def opt(row, key):
            v = (row.get(key) or "").strip()
            return v or None
        n = 1                                   # CSV line number for error messages
        try:
            for n, row in enumerate(builder.load_parameter_rows(args.csv), start=2):
                p, t, c = float(row["pulse_ns"]), float(row["temperature_K"]), float(row["current_mA"])
                ints = {k: int(opt(row, k)) if opt(row, k) else None
                        for k in ("start_seed", "end_seed", "valid_runs")}
                row_sel = (make_seed_selection(ints["start_seed"], ints["end_seed"], ints["valid_runs"])
                           if any(v is not None for v in ints.values()) else seed_sel)
                keep = opt(row, "keep_invalids")
                discard = None if keep is None else keep.lower() not in ("1", "true", "yes", "y")
                tests = opt(row, "tests")
                if tests:
                    parse_tests(tests)
                th = float(opt(row, "threshold") or args.threshold)
                jobs.append((case_name(p, t, c),
                             lambda p=p, t=t, c=c, th=th, s=row_sel, d=discard:
                                 build_case_from_params(p, t, c, th, s, d),
                             tests))
        except ValueError as e:
            sys.exit(f"ERROR: {args.csv} line {n}: {e}")

    if args.all_cases:
        for c in discover_cases():
            jobs.append((case_name(c["pulse"], c["temperature"], c["current"]),
                         lambda c=c: build_case_from_params(
                             c["pulse"], c["temperature"], c["current"], args.threshold, seed_sel),
                         None))

    for bf in args.bits_file or []:
        jobs.append((f"file_{Path(bf).stem}", lambda bf=bf: build_case_from_file(bf), None))

    params = {"blockfreq": args.block_freq_m, "nonoverlap": args.nonoverlap_m,
              "overlap": args.overlap_m, "apen": args.apen_m,
              "serial": args.serial_m, "linear": args.linear_m}

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S") + (f"_{args.tag}" if args.tag else "")
    run_dir = args.out / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    if args.csv:
        shutil.copy2(args.csv, run_dir / "cases.csv")          # keeps the run reproducible
    config = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "command": sys.argv, "sts_dir": str(sts_dir), "assess": str(assess),
        "tests": selection, "test_parameters": {k: v for k, v in params.items() if v is not None},
        "threshold": args.threshold, "discard_invalids": builder.DISCARD_INVALIDS,
        "seed_selection": seed_sel or {"mode": "all"},
        "invert": args.invert, "streams": args.streams, "stream_length": args.stream_length,
        "max_bits": args.max_bits, "alpha": ALPHA,
    }
    (run_dir / "run_config.json").write_text(json.dumps(config, indent=2, default=str))

    print(f"\nRun folder: {run_dir}\nSTS: {assess}\nCases: {len(jobs)}\n")

    results, texts, entries, used = [], [], [], set()
    for label, build, tests in jobs:
        try:
            case = build()
            name, k = case["name"], 2
            while name in used:                                    # same set tested twice
                name, k = f"{case['name']}_{k}", k + 1
            case["name"] = name
            used.add(name)
            label = name
            test_sel = parse_tests(tests) if tests else selection
            res, text = run_case(case, args, run_dir, assess, sts_dir, test_sel, params)
            res["tests_requested"] = tests or args.tests
            (run_dir / name / "results.json").write_text(json.dumps(res, indent=2))
            entries.append({"case": name, "result": res, "error": None})
        except Exception as e:                                      # keep going with the other cases
            text = f"CASE FAILED: {label}: {e}\n"
            res = None
            entries.append({"case": label, "result": None, "error": str(e)})
        print(text)
        texts.append(text)
        if res:
            results.append(res)

    write_summary_csv(run_dir / "summary.csv", results)
    (run_dir / "overview.json").write_text(json.dumps(entries, indent=2))
    config["cases"] = [{"case": e["case"], "error": e["error"],
                        **({"seed_selection": e["result"]["seed_selection"],
                            "discard_invalids": e["result"]["discard_invalids"],
                            "tests": e["result"]["tests_requested"]} if e["result"] else {})}
                       for e in entries]
    (run_dir / "run_config.json").write_text(json.dumps(config, indent=2, default=str))

    errors = sum(e["error"] is not None for e in entries)
    n_fail = sum(t["status"] == "FAIL" for r in results for t in r["tests"])
    n_pass = sum(t["status"] == "PASS" for r in results for t in r["tests"])
    overview = format_overview(entries)
    footer = (f"TOTAL: {n_pass} passed, {n_fail} failed, {errors} case(s) errored\n"
              f"Stored in: {run_dir}\n")
    (run_dir / "report.txt").write_text("\n".join(texts) + "\n" + overview + "\n" + footer)
    print(overview)
    print(footer)
    return 2 if errors else (1 if n_fail else 0)


if __name__ == "__main__":
    sys.exit(main())
