#!/usr/bin/env python3

"""
poster_manualplot.py

Poster version of manualplot.py.

Workflow:
    1. Automatically searches results/tables/
    2. Prints all available parameter sets
    3. You select the parameter set by number
    4. Prints all available seed/iteration files
    5. You choose:
           1 = ALL files
           2 = CUSTOM seed/iteration range
    6. Overlays the selected mz traces
    7. Alternates the requested colours
    8. Adds a translucent white pulse region
    9. Saves a transparent SVG in Poster design/

Run from the tools folder:

    python poster_manualplot.py
"""

from pathlib import Path
import re

import pandas as pd
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm


# ============================================================
# PATHS
# ============================================================

# This file is in:
#
#   simsetup_v3/
#       tools/
#           poster_manualplot.py
#
# Therefore:
#
#   parent       = tools
#   parent.parent = simsetup_v3

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent

TABLES_DIR = PROJECT_ROOT / "results" / "tables"
POSTER_DIR = PROJECT_ROOT / "Poster design"

POSTER_DIR.mkdir(
    parents=True,
    exist_ok=True
)


# ============================================================
# POSTER SETTINGS
# ============================================================

# Trace colours requested for the poster.
TRACE_COLORS = [
    "#3B0270",
    "#6F00FF",
    "#E9B3FC",
    "#8800FF",
]

# Figure size.
FIG_WIDTH = 9.6
FIG_HEIGHT = 4.8

# Trace appearance.
LINE_WIDTH = 0.8

# Font.
FONT_NAME = "Inter"
FONT_WEIGHT = "normal"

# Y-axis.
Y_MIN = -1.10
Y_MAX = 1.10

# Crop the plot to this time window in ns.
PLOT_CUTOFF_NS = 10.0

# ============================================================
# PULSE SETTINGS
# ============================================================

# Your pulse starts 1 ns after the beginning of the simulation.
PULSE_START_NS = 1.0

# Transparency of the white pulse region.
PULSE_ALPHA = 0.16


# ============================================================
# CLASSIFICATION
# ============================================================

MZ_THRESHOLD = 0.80

# Solid  = switched
# Dashed = not switched
# Dotted = invalid

SHOW_THRESHOLD_LINES = True

THRESHOLD_LINE_WIDTH = 1.0
THRESHOLD_LINE_ALPHA = 0.75


# ============================================================
# GRID / AXES
# ============================================================

SHOW_GRID = True

GRID_WIDTH = 1.1
GRID_ALPHA = 0.42

AXIS_COLOR = "white"

TICK_SIZE = 20
LABEL_SIZE = 22

SPINE_WIDTH = 1.1


# ============================================================
# MATPLOTLIB SETTINGS
# ============================================================

font_candidates = [
    r"C:\Users\Akshay\AppData\Local\Microsoft\Windows\Fonts\Inter-VariableFont_opsz,wght.ttf",
    r"C:\Users\Akshay\AppData\Local\Microsoft\Windows\Fonts\Inter_24pt-SemiBold.ttf",
]

font_path = next((p for p in font_candidates if Path(p).exists()), None)

if font_path is not None:
    fm.fontManager.addfont(font_path)
    plt.rcParams["font.family"] = ["Inter", "Segoe UI", "sans-serif"]
else:
    plt.rcParams["font.family"] = ["Segoe UI", "Arial", "sans-serif"]

plt.rcParams["font.weight"] = FONT_WEIGHT

# Keep text as editable text in SVG.
plt.rcParams["svg.fonttype"] = "none"

# Transparent background.
plt.rcParams["figure.facecolor"] = "none"
plt.rcParams["axes.facecolor"] = "none"


# ============================================================
# FIND PARAMETER FOLDERS
# ============================================================

def find_parameter_sets():

    """
    Search results/tables automatically.

    Expected folder names:

        0.2000ns_300K_-0.100mA
        0.2075ns_300K_-0.100mA
        0.3800ns_350K_-0.100mA

    No filenames are entered by the user.
    """

    if not TABLES_DIR.exists():

        print()
        print("ERROR:")
        print("Could not find:")
        print()
        print(TABLES_DIR)
        print()

        return []

    parameter_sets = []

    for folder in TABLES_DIR.iterdir():

        if not folder.is_dir():
            continue

        # ----------------------------------------------------
        # Parse:
        #
        # pulse_ns_temperature_current
        # ----------------------------------------------------

        match = re.fullmatch(
            r"([+-]?\d+(?:\.\d+)?)ns_"
            r"(\d+)K_"
            r"([+-]?\d+(?:\.\d+)?)mA",
            folder.name
        )

        if match is None:
            continue

        pulse_ns = float(
            match.group(1)
        )

        temperature_K = int(
            match.group(2)
        )

        current_mA = float(
            match.group(3)
        )

        # ----------------------------------------------------
        # Find all seed files inside this folder.
        # ----------------------------------------------------

        seed_files = find_seed_files(
            folder
        )

        if not seed_files:
            continue

        parameter_sets.append(
            {
                "folder": folder,
                "pulse_ns": pulse_ns,
                "temperature_K": temperature_K,
                "current_mA": current_mA,
                "seed_files": seed_files,
            }
        )

    # Numerical sorting.
    parameter_sets.sort(
        key=lambda item: (
            item["pulse_ns"],
            item["temperature_K"],
            item["current_mA"],
        )
    )

    return parameter_sets


# ============================================================
# FIND SEED FILES
# ============================================================

def find_seed_files(folder):

    """
    Find all files containing seed<number>.

    Examples:

        seed1
        seed2
        seed100

    The extension does not matter.
    """

    seed_files = []

    for file in folder.iterdir():

        if not file.is_file():
            continue

        match = re.search(
            r"seed(\d+)",
            file.name,
            re.IGNORECASE
        )

        if match is None:
            continue

        seed = int(
            match.group(1)
        )

        seed_files.append(
            {
                "seed": seed,
                "file": file,
            }
        )

    seed_files.sort(
        key=lambda item: item["seed"]
    )

    return seed_files


# ============================================================
# PRINT PARAMETER SETS
# ============================================================

def print_parameter_sets(
    parameter_sets
):

    print()
    print("=" * 80)
    print("AVAILABLE TABLE SETS")
    print("=" * 80)

    print(
        f"{'#':>4} "
        f"{'Pulse (ns)':>14} "
        f"{'Temp (K)':>12} "
        f"{'Current (mA)':>16} "
        f"{'Iterations':>14}"
    )

    print("-" * 80)

    for i, item in enumerate(
        parameter_sets,
        start=1
    ):

        print(
            f"{i:>4} "
            f"{item['pulse_ns']:>14.4f} "
            f"{item['temperature_K']:>12} "
            f"{item['current_mA']:>16.3f} "
            f"{len(item['seed_files']):>14}"
        )

    print("=" * 80)
    print()


# ============================================================
# SELECT PARAMETER SET
# ============================================================

def select_parameter_set(
    parameter_sets
):

    while True:

        try:

            choice = input(
                f"Select table set [1-{len(parameter_sets)}]: "
            ).strip()

            index = int(choice) - 1

            if 0 <= index < len(parameter_sets):

                return parameter_sets[index]

        except ValueError:
            pass

        print(
            "Invalid selection."
        )


# ============================================================
# PRINT SEEDS
# ============================================================

def print_seed_files(
    selected
):

    seed_files = selected["seed_files"]

    print()
    print("=" * 100)
    print("AVAILABLE ITERATIONS / SEEDS")
    print("=" * 100)

    print(
        f"Parameter set: "
        f"{selected['pulse_ns']:.4f} ns | "
        f"{selected['temperature_K']} K | "
        f"{selected['current_mA']:.3f} mA"
    )

    print()

    print(
        f"{'#':>6} "
        f"{'Seed':>8} "
        f"{'Filename':<75}"
    )

    print("-" * 100)

    for i, item in enumerate(
        seed_files,
        start=1
    ):

        print(
            f"{i:>6} "
            f"{item['seed']:>8} "
            f"{item['file'].name:<75}"
        )

    print("=" * 100)
    print()


# ============================================================
# SELECT SEEDS
# ============================================================

def select_seed_files(
    selected
):

    seed_files = selected["seed_files"]

    print_seed_files(
        selected
    )

    print(
        "1. Plot ALL available iterations"
    )

    print(
        "2. Plot CUSTOM iteration/seed range"
    )

    print()

    while True:

        choice = input(
            "Choose [1/2]: "
        ).strip()

        # ----------------------------------------------------
        # ALL
        # ----------------------------------------------------

        if choice == "1":

            print()
            print(
                f"Selected ALL "
                f"{len(seed_files)} iterations."
            )

            return seed_files

        # ----------------------------------------------------
        # CUSTOM RANGE
        # ----------------------------------------------------

        if choice == "2":

            while True:

                try:

                    start_seed = int(
                        input(
                            "Start iteration/seed: "
                        ).strip()
                    )

                    end_seed = int(
                        input(
                            "End iteration/seed: "
                        ).strip()
                    )

                except ValueError:

                    print(
                        "Please enter integer values."
                    )

                    continue

                if start_seed > end_seed:

                    print(
                        "Start must be <= end."
                    )

                    continue

                selected_files = [
                    item
                    for item in seed_files
                    if (
                        start_seed
                        <= item["seed"]
                        <= end_seed
                    )
                ]

                if not selected_files:

                    print(
                        "No iterations exist "
                        "inside that range."
                    )

                    continue

                print()
                print(
                    f"Selected "
                    f"{len(selected_files)} iterations."
                )

                print(
                    f"Range: "
                    f"{selected_files[0]['seed']} "
                    f"-> "
                    f"{selected_files[-1]['seed']}"
                )

                return selected_files

        print(
            "Please enter 1 or 2."
        )


# ============================================================
# READ TABLE
# ============================================================

def read_table(
    file
):

    """
    Supports the same table formats used by manualplot.py.

    4 columns:
        t mx my mz

    7 columns:
        t mx1 my1 mz1 mx2 my2 mz2

    For the 7-column format, mz2 is plotted.
    """

    try:

        df = pd.read_csv(
            file,
            sep=r"\s+",
            comment="#",
            header=None
        )

    except Exception as exc:

        print(
            f"ERROR reading {file.name}:"
        )

        print(
            f"    {exc}"
        )

        return None, None

    if df.empty:

        return None, None

    # --------------------------------------------------------
    # Standard single-magnet table.
    # --------------------------------------------------------

    if df.shape[1] == 4:

        df.columns = [
            "t",
            "mx",
            "my",
            "mz",
        ]

        mz = df["mz"]

    # --------------------------------------------------------
    # Two-magnet table.
    # --------------------------------------------------------

    elif df.shape[1] == 7:

        df.columns = [
            "t",
            "mx1",
            "my1",
            "mz1",
            "mx2",
            "my2",
            "mz2",
        ]

        mz = df["mz2"]

    else:

        print(
            f"Skipping {file.name}: "
            f"{df.shape[1]} columns found."
        )

        return None, None

    return df, mz


# ============================================================
# CREATE PLOT
# ============================================================

def create_plot(
    selected,
    selected_files
):

    pulse_ns = selected["pulse_ns"]
    temperature_K = selected["temperature_K"]
    current_mA = selected["current_mA"]

    print()
    print("=" * 80)
    print("CREATING POSTER PLOT")
    print("=" * 80)

    fig, ax = plt.subplots(
        figsize=(
            FIG_WIDTH,
            FIG_HEIGHT
        ),
        facecolor="none"
    )

    ax.set_facecolor("none")

    switched = 0
    not_switched = 0
    invalid = 0
    plotted = 0

    # ========================================================
    # TRACE LOOP
    # ========================================================

    for trace_index, item in enumerate(
        selected_files
    ):

        file = item["file"]

        df, mz = read_table(
            file
        )

        if df is None:
            continue

        # Convert seconds -> ns.
        t_ns = df["t"] * 1e9

        # Crop everything beyond the requested display window.
        mask = t_ns <= PLOT_CUTOFF_NS
        t_ns = t_ns[mask]
        mz_cropped = mz[mask]

        # Use the state at or before the cutoff for classification.
        final_mz = float(
            mz_cropped.iloc[-1]
        )

        # ----------------------------------------------------
        # Classification determines line style.
        # ----------------------------------------------------

        if final_mz < -MZ_THRESHOLD:

            linestyle = "-"
            switched += 1

        elif final_mz > MZ_THRESHOLD:

            linestyle = "-"
            not_switched += 1

        else:

            linestyle = "-"
            invalid += 1

        # ----------------------------------------------------
        # Alternate colours.
        # ----------------------------------------------------

        color = TRACE_COLORS[
            trace_index
            % len(TRACE_COLORS)
        ]

        ax.plot(
            t_ns,
            mz_cropped,
            color=color,
            linestyle=linestyle,
            linewidth=LINE_WIDTH,
            solid_capstyle="round",
            zorder=3
        )

        print(
            f"Seed {item['seed']:>5} | "
            f"final mz = {final_mz:>9.5f} | "
            f"{color} | "
            f"{linestyle}"
        )

        plotted += 1

    # ========================================================
    # PULSE REGION
    # ========================================================

    pulse_end_ns = (
        PULSE_START_NS
        + pulse_ns
    )

    ax.axvspan(
        PULSE_START_NS,
        pulse_end_ns,
        facecolor="white",
        edgecolor="none",
        alpha=PULSE_ALPHA,
        zorder=1
    )

    # ========================================================
    # THRESHOLD LINES
    # ========================================================

    if SHOW_THRESHOLD_LINES:

        ax.axhline(
            MZ_THRESHOLD,
            color="white",
            linestyle=(0, (6, 5)),
            linewidth=THRESHOLD_LINE_WIDTH,
            alpha=THRESHOLD_LINE_ALPHA,
            zorder=2
        )

        ax.axhline(
            -MZ_THRESHOLD,
            color="white",
            linestyle=(0, (6, 5)),
            linewidth=THRESHOLD_LINE_WIDTH,
            alpha=THRESHOLD_LINE_ALPHA,
            zorder=2
        )

        ax.text(
            0.995,
            MZ_THRESHOLD + 0.01,
            "Threshold = 0.8",
            color=AXIS_COLOR,
            fontsize=16,
            fontweight="normal",
            ha="right",
            va="bottom",
            transform=ax.get_yaxis_transform(),
            zorder=5
        )

    ax.text(
        (PULSE_START_NS + pulse_end_ns) / 2,
        0.86,
        "Pulse region",
        color=AXIS_COLOR,
        fontsize=16,
        fontweight="normal",
        ha="center",
        va="bottom",
        zorder=5
    )

    # ========================================================
    # AXIS LABELS
    # ========================================================

    ax.set_xlabel(
        "Time (ns)",
        color=AXIS_COLOR,
        fontsize=LABEL_SIZE,
        fontweight="normal",
        labelpad=6
    )

    ax.set_ylabel(
        "Magnetization",
        color=AXIS_COLOR,
        fontsize=LABEL_SIZE,
        fontweight="normal",
        labelpad=8
    )

    # ========================================================
    # AXIS LIMITS
    # ========================================================

    ax.set_xlim(
        0.0,
        PLOT_CUTOFF_NS
    )

    ax.set_ylim(
        Y_MIN,
        Y_MAX
    )

    # ========================================================
    # GRID
    # ========================================================

    if SHOW_GRID:

        ax.grid(
            True,
            color="white",
            linewidth=GRID_WIDTH,
            alpha=GRID_ALPHA,
            zorder=0
        )

    # ========================================================
    # TICKS
    # ========================================================

    ax.tick_params(
        axis="both",
        colors=AXIS_COLOR,
        labelsize=TICK_SIZE,
        width=GRID_WIDTH,
        length=8
    )

    for label in ax.get_xticklabels():

        label.set_fontweight(
            FONT_WEIGHT
        )

    for label in ax.get_yticklabels():

        label.set_fontweight(
            FONT_WEIGHT
        )

    # ========================================================
    # SPINES
    # ========================================================

    for spine in ax.spines.values():

        spine.set_color(
            AXIS_COLOR
        )

        spine.set_linewidth(
            SPINE_WIDTH
        )

    # ========================================================
    # SAVE SVG
    # ========================================================

    n_iterations = len(
        selected_files
    )

    output_name = (
        f"poster_manualplot_"
        f"{n_iterations}_"
        f"{pulse_ns:.4f}ns_"
        f"{temperature_K}K_"
        f"{current_mA:.3f}mA.svg"
    )

    output_path = (
        POSTER_DIR
        / output_name
    )

    fig.tight_layout()

    fig.savefig(
        output_path,
        format="svg",
        transparent=True,
        bbox_inches="tight",
        pad_inches=0.03
    )

    plt.close(fig)

    # ========================================================
    # SUMMARY
    # ========================================================

    print()
    print("=" * 80)
    print("POSTER PLOT COMPLETE")
    print("=" * 80)

    print(
        f"Pulse width  : "
        f"{pulse_ns:.4f} ns"
    )

    print(
        f"Temperature  : "
        f"{temperature_K} K"
    )

    print(
        f"Current      : "
        f"{current_mA:.3f} mA"
    )

    print(
        f"Iterations   : "
        f"{n_iterations}"
    )

    print(
        f"Plotted      : "
        f"{plotted}"
    )

    print(
        f"Psw          : "
        f"{switched}"
    )

    print(
        f"Pnotsw       : "
        f"{not_switched}"
    )

    print(
        f"pinv         : "
        f"{invalid}"
    )

    print(
        f"Pulse region : "
        f"{PULSE_START_NS:.4f} -> "
        f"{pulse_end_ns:.4f} ns"
    )

    print()
    print(
        "SVG saved to:"
    )

    print(
        output_path
    )

    print("=" * 80)
    print()


# ============================================================
# MAIN
# ============================================================

def main():

    print()
    print("=" * 80)
    print("POSTER MANUALPLOT")
    print("=" * 80)

    print(
        "Automatically searching:"
    )

    print(
        TABLES_DIR
    )

    print()

    # ========================================================
    # SEARCH
    # ========================================================

    parameter_sets = find_parameter_sets()

    if not parameter_sets:

        print(
            "NO PARAMETER SETS FOUND."
        )

        print()
        print(
            "The script searched:"
        )

        print(
            TABLES_DIR
        )

        print()
        print(
            "Check that your folders look like:"
        )

        print(
            "results/tables/"
            "0.2075ns_300K_-0.100mA/"
        )

        return

    print(
        f"Found {len(parameter_sets)} "
        f"parameter sets."
    )

    # ========================================================
    # PARAMETER SET SELECTION
    # ========================================================

    print_parameter_sets(
        parameter_sets
    )

    selected = select_parameter_set(
        parameter_sets
    )

    # ========================================================
    # ITERATION SELECTION
    # ========================================================

    selected_files = select_seed_files(
        selected
    )

    # ========================================================
    # PLOT
    # ========================================================

    create_plot(
        selected,
        selected_files
    )


# ============================================================
# RUN
# ============================================================

if __name__ == "__main__":

    main()