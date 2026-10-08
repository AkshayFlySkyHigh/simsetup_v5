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
        run_config.json              arguments, STS location, time stamp
        summary.csv                  one row per (case, test)
        report.txt                   same tables as printed on screen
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
    python tools/nist_runner.py                       interactive menu
    python tools/nist_runner.py --list                list available parameter sets
    python tools/nist_runner.py --pulse 0.2088 --temperature 300 --current -0.1 \
                                --tests 1,2,3,4,5,7
    python tools/nist_runner.py --csv my_cases.csv --tests auto
    python tools/nist_runner.py --bits-file seq.txt --tests all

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

def find_sts(sts_dir_arg):
    """Return (sts_dir, assess_path). Builds assess with make if needed."""
    home = Path.home()
    candidates = []
    if sts_dir_arg:
        candidates.append(Path(sts_dir_arg))
    if os.environ.get("NIST_STS_DIR"):
        candidates.append(Path(os.environ["NIST_STS_DIR"]))
    for base in (HERE, PROJECT_ROOT, PROJECT_ROOT.parent, home, home / "fast_data"):
        candidates.append(base / "sts-2.1.2")
        candidates.append(base / "sts")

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
    sys.exit("ERROR: NIST STS (sts-2.1.2) not found. Use --sts-dir or set NIST_STS_DIR.")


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
            sys.exit(f"ERROR: unknown test '{tok}'")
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


def case_name(pulse, temp, current):
    f = builder.format_number
    return f"T{f(temp, 2)}K_P{f(pulse, 4)}ns_I{f(current, 4)}mA"


def build_case_from_params(pulse, temp, current, threshold):
    tables_dir = builder.build_tables_path(pulse, temp, current)
    bits, stats = builder.build_sequence(tables_dir, threshold)
    return {
        "name": case_name(pulse, temp, current),
        "bits": bits,
        "info": {
            "source": "tables",
            "pulse_ns": pulse, "temperature_K": temp, "current_mA": current,
            "threshold": threshold,
            "discard_invalids": builder.DISCARD_INVALIDS,
            "tables_dir": str(tables_dir),
            "builder_stats": stats,
        },
    }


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

    result = {"case": case["name"], "length": len(bits), "stream_length": stream_len,
              "streams": streams, "ones_fraction": info["ones_fraction"], "tests": []}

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


def write_summary_csv(path, results):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["case", "length", "streams", "stream_length", "test_id", "test",
                    "status", "min_pvalue", "proportion", "note"])
        for r in results:
            for t in r["tests"]:
                w.writerow([r["case"], r["length"], r["streams"], r["stream_length"], t["id"],
                            t["name"], t["status"], t.get("min_pvalue", ""),
                            t.get("proportion", ""), t.get("note", "")])


# ============================================================================
# INTERACTIVE MENU
# ============================================================================

def ask(prompt, default=None):
    s = input(f"{prompt}" + (f" [{default}]" if default is not None else "") + ": ").strip()
    return s if s else (str(default) if default is not None else "")


def interactive(args):
    cases = discover_cases()
    if not cases:
        sys.exit(f"No parameter folders found in {builder.TABLES_ROOT}. "
                 "Use --bits-file or --csv instead.")
    print("\nAvailable parameter sets:")
    print(f"  {'#':>3} {'pulse_ns':>9} {'T_K':>6} {'I_mA':>8} {'tables':>7}")
    for n, c in enumerate(cases, 1):
        print(f"  {n:>3} {c['pulse']:>9.4f} {c['temperature']:>6g} {c['current']:>8.3f} {c['tables']:>7}")
    sel = ask("Select sets (e.g. 1,3 or 'all')", "all").lower()
    chosen = cases if sel == "all" else [cases[int(x) - 1] for x in re.split(r"[,\s]+", sel) if x]
    args.threshold = float(ask("mz threshold", args.threshold))
    args.discard_invalids = ask("Discard invalid runs (y/n)", "y").lower().startswith("y")

    print("\nTests:")
    for t in TESTS:
        print(f"  [{t[0]:>2}] {t[2]:<30} min {t[3]:>9,} bits")
    args.tests = ask("Select tests (numbers/names, 'auto' = all that fit, 'all')", "auto")
    args.cases = [(c["pulse"], c["temperature"], c["current"]) for c in chosen]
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
    seq.add_argument("--threshold", type=float, default=0.8, help="|mz| threshold (default 0.8)")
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
    args.cases = []

    if args.list:
        for c in discover_cases():
            print(f"{c['folder']:<32} tables={c['tables']}")
        return 0

    no_selection = not (args.pulse or args.temperature or args.current or args.csv
                        or args.bits_file or args.all_cases)
    if no_selection:
        interactive(args)
        args.keep_invalids = not args.discard_invalids

    builder.DISCARD_INVALIDS = not args.keep_invalids

    # ---- assemble cases
    jobs = []   # callables returning case dicts
    for pulse, temp, cur in args.cases:
        jobs.append(lambda p=pulse, t=temp, c=cur, th=args.threshold: build_case_from_params(p, t, c, th))

    if args.pulse or args.temperature or args.current:
        if not (args.pulse and args.temperature and args.current):
            sys.exit("ERROR: give --pulse, --temperature and --current together.")
        for p, t, c in itertools.product(args.pulse, args.temperature, args.current):
            jobs.append(lambda p=p, t=t, c=c: build_case_from_params(p, t, c, args.threshold))

    if args.csv:
        for row in builder.load_parameter_rows(args.csv):
            jobs.append(lambda r=row: build_case_from_params(
                float(r["pulse_ns"]), float(r["temperature_K"]), float(r["current_mA"]),
                float(r.get("threshold") or args.threshold)))

    if args.all_cases:
        for c in discover_cases():
            jobs.append(lambda c=c: build_case_from_params(
                c["pulse"], c["temperature"], c["current"], args.threshold))

    for bf in args.bits_file or []:
        jobs.append(lambda bf=bf: build_case_from_file(bf))

    sts_dir, assess = find_sts(args.sts_dir)
    selection = parse_tests(args.tests)
    params = {"blockfreq": args.block_freq_m, "nonoverlap": args.nonoverlap_m,
              "overlap": args.overlap_m, "apen": args.apen_m,
              "serial": args.serial_m, "linear": args.linear_m}

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S") + (f"_{args.tag}" if args.tag else "")
    run_dir = args.out / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run_config.json").write_text(json.dumps({
        "time": datetime.now().isoformat(timespec="seconds"),
        "command": sys.argv, "sts_dir": str(sts_dir), "assess": str(assess),
        "tests": selection, "test_parameters": {k: v for k, v in params.items() if v is not None},
        "threshold": args.threshold, "discard_invalids": builder.DISCARD_INVALIDS,
        "invert": args.invert, "streams": args.streams, "stream_length": args.stream_length,
        "max_bits": args.max_bits, "alpha": ALPHA,
    }, indent=2, default=str))

    print(f"\nRun folder: {run_dir}\nSTS: {assess}\nCases: {len(jobs)}\n")

    results, texts, errors = [], [], 0
    for build in jobs:
        try:
            case = build()
            res, text = run_case(case, args, run_dir, assess, sts_dir, selection, params)
        except Exception as e:                                      # keep going with the other cases
            errors += 1
            text = f"CASE FAILED: {e}\n"
            res = None
        print(text)
        texts.append(text)
        if res:
            results.append(res)

    write_summary_csv(run_dir / "summary.csv", results)
    n_fail = sum(t["status"] == "FAIL" for r in results for t in r["tests"])
    n_pass = sum(t["status"] == "PASS" for r in results for t in r["tests"])
    footer = (f"TOTAL: {n_pass} passed, {n_fail} failed, {errors} case(s) errored\n"
              f"Stored in: {run_dir}\n")
    (run_dir / "report.txt").write_text("\n".join(texts) + "\n" + footer)
    print(footer)
    return 2 if errors else (1 if n_fail else 0)


if __name__ == "__main__":
    sys.exit(main())
