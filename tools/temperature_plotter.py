# tools/temperature_plotter.py
#
# Temperature dependence of the switching probability.
#
# At start the user chooses where the temperatures come from:
#   1. params.csv           -> every (pulse, temperature, current) row in the file
#   2. Manual temperatures  -> typed in, matched against results/tables
#
# For every parameter set the final mz of each table in
#   results/tables/<pulse>ns_<temp>K_<current>mA/
# is classified with MEASUREMENT_THRESHOLD (same rule as utils.classify_state)
# and Psw = switched / all runs is plotted against temperature.
# Only Psw is plotted; Pnot and Pinvalid are printed and saved to the CSV.
#
# Error bars: binomial standard error sqrt(Psw (1 - Psw) / N).
# Parameter sets with a different pulse or current are drawn as separate curves.
#
# Output:
#   results/plots/temperature_dependence/
#       psw_vs_T_<protocol>_<Tmin>-<Tmax>K.png
#       psw_vs_T_<protocol>_<Tmin>-<Tmax>K.csv
#
# Usage (from anywhere):
#   python tools/temperature_plotter.py

from pathlib import Path
import sys
import re

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import math
import pandas as pd
import matplotlib

matplotlib.use("Agg")  # Save to PNG only; works over PuTTY without a display.
import matplotlib.pyplot as plt

from modules.config import *

# Resolve config paths relative to the project root,
# not relative to the directory from which this script is launched.

TABLES_DIR = Path(TABLES_DIR)

if not TABLES_DIR.is_absolute():
    TABLES_DIR = PROJECT_ROOT / TABLES_DIR

PLOTS_DIR = Path(PLOTS_DIR)

if not PLOTS_DIR.is_absolute():
    PLOTS_DIR = PROJECT_ROOT / PLOTS_DIR

PARAMS_FILE = PROJECT_ROOT / "params.csv"
OUTPUT_DIR = PLOTS_DIR / "temperature_dependence"

FOLDER_REGEX = re.compile(
    r"([+-]?\d+(?:\.\d+)?)ns_"
    r"(\d+)K_"
    r"([+-]?\d+(?:\.\d+)?)mA"
)


##############################################################################
# PARAMETER SETS
##############################################################################

def folder_name(pulse_ns, temperature_K, current_mA):
    """Same naming as runner_scheduled.py / utils.make_result_paths."""
    return f"{pulse_ns:.4f}ns_{temperature_K}K_{current_mA:.3f}mA"


def sets_from_params(params_file):

    params = pd.read_csv(params_file)

    missing = {"pulse_ns", "temperature_K", "current_A"} - set(params.columns)

    if missing:
        print(f"ERROR: {params_file} is missing columns: {', '.join(sorted(missing))}")
        return []

    sets = []
    seen = set()

    for _, row in params.iterrows():

        pulse_ns = float(row["pulse_ns"])
        temperature_K = int(row["temperature_K"])
        current_mA = float(row["current_A"]) * 1000

        key = folder_name(pulse_ns, temperature_K, current_mA)

        if key in seen:
            continue

        seen.add(key)

        sets.append(
            {
                "pulse_ns": pulse_ns,
                "temperature_K": temperature_K,
                "current_mA": current_mA,
                "folder": TABLES_DIR / key,
            }
        )

    return sets


def discover_sets():
    """Every parameter folder in results/tables."""

    sets = []

    if not TABLES_DIR.is_dir():
        return sets

    for folder in sorted(TABLES_DIR.iterdir()):

        match = FOLDER_REGEX.fullmatch(folder.name)

        if not folder.is_dir() or match is None:
            continue

        sets.append(
            {
                "pulse_ns": float(match.group(1)),
                "temperature_K": int(match.group(2)),
                "current_mA": float(match.group(3)),
                "folder": folder,
            }
        )

    return sets


##############################################################################
# USER SELECTION
##############################################################################

def choose_source():

    print()
    print("=" * 70)
    print("TEMPERATURE SOURCE")
    print("=" * 70)
    print(f"1. All temperatures in params.csv ({PARAMS_FILE})")
    print("2. Enter temperatures manually")
    print()

    while True:

        choice = input("Choose source [1/2]: ").strip()

        if choice in ("1", "2"):
            return choice

        print("Please enter 1 or 2.")


def parse_temperatures(text):
    """'298, 300, 303-305' -> ({298, 300, 303, 304, 305}, {298, 300})

    Returns all requested temperatures and the individually typed ones
    (only those are reported when missing; a range just takes what exists).
    """

    temps = set()
    singles = set()

    for token in re.split(r"[,\s]+", text.strip()):

        if not token:
            continue

        match = re.fullmatch(r"(\d+)-(\d+)", token)

        if match:

            low, high = sorted((int(match.group(1)), int(match.group(2))))
            temps.update(range(low, high + 1))

        else:

            temps.add(int(token))
            singles.add(int(token))

    return temps, singles


def choose_manual_sets():

    available = discover_sets()

    if len(available) == 0:
        print(f"No parameter folders found in {TABLES_DIR}")
        return []

    temps = sorted({s["temperature_K"] for s in available})
    combos = sorted({(s["pulse_ns"], s["current_mA"]) for s in available})

    print()
    print("=" * 70)
    print("AVAILABLE IN results/tables")
    print("=" * 70)
    print(f"Temperatures (K): {', '.join(map(str, temps))}")
    print()

    for pulse_ns, current_mA in combos:

        t_list = sorted(
            s["temperature_K"]
            for s in available
            if (s["pulse_ns"], s["current_mA"]) == (pulse_ns, current_mA)
        )

        print(
            f"  pulse={pulse_ns:.4f} ns  I={current_mA:.3f} mA  "
            f"-> {len(t_list)} temperatures ({t_list[0]}-{t_list[-1]} K)"
        )

    print("=" * 70)
    print()

    while True:

        text = input("Temperatures (e.g. 298,300,305 or 298-310, 'all'): ").strip().lower()

        if text == "all":
            wanted, singles = set(temps), set()
        else:
            try:
                wanted, singles = parse_temperatures(text)
            except ValueError:
                print("Please enter integers, ranges like 298-310, or 'all'.")
                continue

        selected = [s for s in available if s["temperature_K"] in wanted]

        missing = sorted(singles - {s["temperature_K"] for s in selected})

        if missing:
            print(f"No data for: {', '.join(map(str, missing))} K (skipped)")

        if len(selected) == 0:
            print("None of those temperatures have data. Try again.")
            continue

        break

    # Several pulse/current combinations at these temperatures -> let the user pick.
    combos = sorted({(s["pulse_ns"], s["current_mA"]) for s in selected})

    if len(combos) > 1:

        print()
        print("Several pulse/current combinations exist at these temperatures:")

        for i, (pulse_ns, current_mA) in enumerate(combos, start=1):
            print(f"  {i}. pulse={pulse_ns:.4f} ns  I={current_mA:.3f} mA")

        print()

        while True:

            text = input(f"Plot which? (e.g. 1,2 or 'all') [all]: ").strip().lower()

            if text in ("", "all"):
                break

            try:
                picks = {combos[int(x) - 1] for x in re.split(r"[,\s]+", text) if x}
            except (ValueError, IndexError):
                print(f"Please enter numbers between 1 and {len(combos)}.")
                continue

            selected = [s for s in selected if (s["pulse_ns"], s["current_mA"]) in picks]
            break

    return selected


##############################################################################
# STATISTICS
##############################################################################

def final_mz(table_file):
    """mz of the last row; tables are t mx my mz (4 col) or t + 2x(mx my mz) (7 col)."""

    with open(table_file, "rb") as f:

        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 4096))
        tail = f.read().decode("utf-8", errors="replace")

    for line in reversed(tail.splitlines()):

        line = line.strip()

        if line and not line.startswith("#"):
            return float(line.split()[-1])

    raise ValueError("no data rows")


def count_states(folder, threshold):

    switched = 0
    not_switched = 0
    invalid = 0
    errors = 0

    for table_file in sorted(Path(folder).glob("*.txt")):

        try:
            mz = final_mz(table_file)
        except Exception:
            errors += 1
            continue

        # same rule as utils.classify_state
        if mz < -threshold:
            switched += 1
        elif mz > threshold:
            not_switched += 1
        else:
            invalid += 1

    return switched, not_switched, invalid, errors


def collect(sets, threshold):

    rows = []

    print()
    print("=" * 70)
    print("PSW PER PARAMETER SET")
    print("=" * 70)
    print(
        f"{'Pulse (ns)':>10} {'T (K)':>6} {'I (mA)':>9} {'N':>6} "
        f"{'Psw':>9} {'Pnot':>9} {'Pinvalid':>9}"
    )
    print("-" * 70)

    for s in sorted(sets, key=lambda s: (s["pulse_ns"], s["current_mA"], s["temperature_K"])):

        if not s["folder"].is_dir():
            print(
                f"{s['pulse_ns']:>10.4f} {s['temperature_K']:>6} {s['current_mA']:>9.3f}   "
                f"no tables folder ({s['folder'].name}), skipped"
            )
            continue

        switched, not_switched, invalid, errors = count_states(s["folder"], threshold)
        total = switched + not_switched + invalid

        if total == 0:
            print(
                f"{s['pulse_ns']:>10.4f} {s['temperature_K']:>6} {s['current_mA']:>9.3f}   "
                f"no readable tables, skipped"
            )
            continue

        psw = switched / total
        pnot = not_switched / total
        pinvalid = invalid / total

        rows.append(
            {
                "pulse_ns": s["pulse_ns"],
                "temperature_K": s["temperature_K"],
                "current_mA": s["current_mA"],
                "iterations": total,
                "switched": switched,
                "not_switched": not_switched,
                "invalid": invalid,
                "unreadable": errors,
                "psw": psw,
                "psw_err": math.sqrt(psw * (1 - psw) / total),
                "pnot": pnot,
                "pinvalid": pinvalid,
            }
        )

        print(
            f"{s['pulse_ns']:>10.4f} {s['temperature_K']:>6} {s['current_mA']:>9.3f} {total:>6} "
            f"{100*psw:>8.3f}% {100*pnot:>8.3f}% {100*pinvalid:>8.3f}%"
            + (f"  ({errors} unreadable)" if errors else "")
        )

    print("=" * 70)

    return pd.DataFrame(rows)


##############################################################################
# PLOT
##############################################################################

def plot_psw(df, output_png, threshold, source):

    fig, ax = plt.subplots(figsize=(10, 6))

    groups = df.groupby(["pulse_ns", "current_mA"], sort=True)

    for (pulse_ns, current_mA), g in groups:

        g = g.sort_values("temperature_K")

        ax.errorbar(
            g["temperature_K"],
            100 * g["psw"],
            yerr=100 * g["psw_err"],
            marker="o",
            markersize=5,
            linewidth=1.2,
            capsize=3,
            label=f"pulse={pulse_ns:.4f} ns, I={current_mA:.3f} mA",
        )

    ax.set_xlabel("Temperature (K)")
    ax.set_ylabel("P$_{sw}$ (%)")
    ax.grid(True)

    temps = sorted(df["temperature_K"].unique())

    if len(temps) <= 20:
        ax.set_xticks(temps)

    n_min = int(df["iterations"].min())
    n_max = int(df["iterations"].max())
    n_text = f"N={n_min}" if n_min == n_max else f"N={n_min}-{n_max}"

    ax.set_title(
        f"Switching probability vs temperature | {MACHINE} | protocol={SIM_PROTOCOL}\n"
        f"threshold=±{threshold}    {n_text} per point    source={source}\n"
        f"error bars: binomial standard error"
    )

    ax.legend()

    output_png.parent.mkdir(parents=True, exist_ok=True)

    plt.tight_layout()
    plt.savefig(output_png, dpi=300, bbox_inches="tight")
    plt.close(fig)


##############################################################################
# MAIN
##############################################################################

def main():

    threshold = MEASUREMENT_THRESHOLD

    source = choose_source()

    if source == "1":

        params_file = PARAMS_FILE

        if not params_file.is_file():

            text = input(f"params.csv not found at {params_file}. Path to params file: ").strip()
            params_file = Path(text.strip('"'))

            if not params_file.is_file():
                print(f"ERROR: {params_file} does not exist.")
                return

        sets = sets_from_params(params_file)
        source_label = "params.csv"

    else:

        sets = choose_manual_sets()
        source_label = "manual"

    if len(sets) == 0:
        print("Nothing to plot.")
        return

    print()
    print(f"Threshold : +/-{threshold}")
    print(f"Tables    : {TABLES_DIR}")

    df = collect(sets, threshold)

    if len(df) == 0:
        print("No parameter set had data. Nothing to plot.")
        return

    t_min = int(df["temperature_K"].min())
    t_max = int(df["temperature_K"].max())

    base = f"psw_vs_T_{SIM_PROTOCOL}_{t_min}-{t_max}K"
    output_png = OUTPUT_DIR / f"{base}.png"
    output_csv = OUTPUT_DIR / f"{base}.csv"

    plot_psw(df, output_png, threshold, source_label)

    df.to_csv(output_csv, index=False)

    print()
    print(f'Plot generated: "{output_png}"')
    print(f'Data saved    : "{output_csv}"')
    print(f"Points        : {len(df)}")


##############################################################################
# ENTRY POINT
##############################################################################

if __name__ == "__main__":
    main()
