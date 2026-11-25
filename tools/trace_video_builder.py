#!/usr/bin/env python3
"""Create a poster-ready MP4 in which magnetisation traces draw left-to-right.

The interface accepts the simulation table layout used by this project:
four columns (t mx my mz), seven columns (t mx1 my1 mz1 mx2 my2 mz2), or
any wider table with a MuMax3 header (e.g. with energy columns).
Files are grouped by their containing folder and identified by ``seed<number>``
in their filename.  This keeps it compatible with the existing manual-plot
tools while avoiding any hard-coded dataset path.

Run with a Python environment containing matplotlib, pandas, and imageio-ffmpeg:

    python trace_video_builder.py
"""

from __future__ import annotations

import queue
import re
import random
import shutil
import threading
from itertools import cycle
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import matplotlib

matplotlib.use("Agg")  # Export video in the worker thread; no plot window needed.
from matplotlib import animation, font_manager as fm, pyplot as plt
import numpy as np
import pandas as pd
from PIL import Image

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from modules.mumax_table import read_mumax_table  # noqa: E402


SCRIPT_DIR = Path(__file__).resolve().parent
# The tool lives in simsetup_v3/video_gen, next to the project's results folder.
DEFAULT_DATA_ROOT = SCRIPT_DIR.parent / "results" / "tables"
DEFAULT_OUTPUT_DIR = SCRIPT_DIR / "animations"
SEED_PATTERN = re.compile(r"seed[_-]?(\d+)", re.IGNORECASE)
PARAMETER_PATTERN = re.compile(
    r"([+-]?\d+(?:\.\d+)?)ns_(\d+)K_([+-]?\d+(?:\.\d+)?)mA"
)
BACKGROUND_COLOURS = {
    "Poster purple": "#200046",
    "Pure black": "#000000",
    "Custom image": "#000000",  # Used behind images with transparent pixels.
}

# Matplotlib cannot reliably select named weights from a single variable font,
# so make exact static instances and apply them directly to each text artist.
# This eliminates the "findfont: Failed to find font weight" warnings.
INTER_VARIABLE_FONT = Path(
    r"C:\Users\Akshay\AppData\Local\Microsoft\Windows\Fonts\Inter-VariableFont_opsz,wght.ttf"
)
INTER_SEMIBOLD_FONT = Path(
    r"C:\Users\Akshay\AppData\Local\Microsoft\Windows\Fonts\Inter_24pt-SemiBold.ttf"
)
FONT_CACHE_DIR = SCRIPT_DIR / ".font_cache"


def static_inter_font(weight: int, filename: str) -> Path | None:
    """Create and cache an exact static Inter weight from the installed variable font."""
    if not INTER_VARIABLE_FONT.is_file():
        return None
    output = FONT_CACHE_DIR / filename
    if output.is_file():
        return output
    try:
        from fontTools.ttLib import TTFont
        from fontTools.varLib.instancer import instantiateVariableFont

        FONT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        font = TTFont(INTER_VARIABLE_FONT)
        instantiateVariableFont(font, {"wght": weight}, inplace=True)
        font.save(output)
        return output
    except Exception:
        return None


INTER_MEDIUM_FONT = static_inter_font(500, "Inter-Medium.ttf")
INTER_BOLD_FONT = static_inter_font(700, "Inter-Bold.ttf")
INTER_SEMIBOLD_PATH = (
    INTER_SEMIBOLD_FONT
    if INTER_SEMIBOLD_FONT.is_file()
    else static_inter_font(600, "Inter-SemiBold.ttf")
)
SEMIBOLD_PROPERTIES = (
    fm.FontProperties(fname=INTER_SEMIBOLD_PATH) if INTER_SEMIBOLD_PATH else None
)
MEDIUM_PROPERTIES = fm.FontProperties(fname=INTER_MEDIUM_FONT) if INTER_MEDIUM_FONT else None
BOLD_PROPERTIES = fm.FontProperties(fname=INTER_BOLD_FONT) if INTER_BOLD_FONT else None


def font_kwargs(weight: str) -> dict[str, object]:
    """Return an exact Inter font property, with a standard fallback if needed."""
    properties = {
        "medium": MEDIUM_PROPERTIES,
        "semibold": SEMIBOLD_PROPERTIES,
        "bold": BOLD_PROPERTIES,
    }[weight]
    return {"fontproperties": properties} if properties is not None else {"fontweight": weight}


BACKGROUND_FILENAME_CODES = {
    "Poster purple": "pur",
    "Pure black": "blk",
    "Custom image": "img",
}
# Match the trace palette used in the poster's static magnetisation graphs.
TRACE_COLOURS = ["#3B0270", "#6F00FF", "#E9B3FC", "#8800FF"]
MZ_THRESHOLD = 0.80
PULSE_START_NS = 1.0
PULSE_ALPHA = 0.16
TRACE_LINE_WIDTH = 0.8
THRESHOLD_LINE_WIDTH = 1.3
THRESHOLD_LINE_ALPHA = 0.75
GRID_WIDTH = 1.35
GRID_ALPHA = 0.42
TICK_SIZE = 34
LABEL_SIZE = 22
SPINE_WIDTH = 1.45
ANNOTATION_SIZE = 16
PULSE_LABEL_Y = -0.98
PLOT_LEFT = 0.115
PLOT_BOTTOM = 0.13
PLOT_WIDTH = 0.835
PLOT_HEIGHT = 0.72


@dataclass(frozen=True)
class TableSet:
    folder: Path
    seed_files: tuple[tuple[int, Path], ...]

    @property
    def label(self) -> str:
        match = PARAMETER_PATTERN.fullmatch(self.folder.name)
        seeds = f"seeds {self.seed_files[0][0]}–{self.seed_files[-1][0]}"
        if match:
            return (
                f"{match.group(1)} ns | {match.group(2)} K | "
                f"{match.group(3)} mA  ({len(self.seed_files)}; {seeds})"
            )
        return f"{self.folder.name}  ({len(self.seed_files)}; {seeds})"


@dataclass(frozen=True)
class Settings:
    table_set: TableSet
    seed_start: int
    seed_end: int
    output: Path
    width: int
    height: int
    fps: int
    seconds_per_trace: float
    end_hold_seconds: float
    time_cutoff_ns: float
    title: str
    background_mode: str
    background_image: Path | None


def find_table_sets(root: Path) -> list[TableSet]:
    """Recursively find folders that contain one or more seed table files."""
    if not root.is_dir():
        return []

    grouped: dict[Path, list[tuple[int, Path]]] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        match = SEED_PATTERN.search(path.name)
        if match:
            grouped.setdefault(path.parent, []).append((int(match.group(1)), path))

    table_sets = []
    for folder, files in grouped.items():
        # If duplicate files have the same seed, retain the alphabetically first.
        unique = {seed: file for seed, file in sorted(files, key=lambda item: item[1].name)}
        ordered = tuple(sorted(unique.items()))
        if ordered:
            table_sets.append(TableSet(folder=folder, seed_files=ordered))
    return sorted(table_sets, key=lambda item: str(item.folder).lower())


def read_trace(table_file: Path, cutoff_ns: float) -> tuple[np.ndarray, np.ndarray]:
    """Load the mz trace, converting seconds to ns and applying a time crop."""
    try:
        data, mz_col = read_mumax_table(table_file)
    except Exception as exc:
        raise ValueError(f"could not read MuMax3 table: {exc}") from exc
    if data.empty:
        raise ValueError("empty table")

    time_ns = data["t"].to_numpy(dtype=float) * 1e9
    mz = data[mz_col].to_numpy(dtype=float)
    valid = np.isfinite(time_ns) & np.isfinite(mz) & (time_ns <= cutoff_ns)
    time_ns, mz = time_ns[valid], mz[valid]
    if len(time_ns) < 2:
        raise ValueError("fewer than two usable points in the selected time range")

    # Hundreds of thousands of points do not improve a screen video, but do make
    # every frame much slower.  Preserve the first and final data points.
    max_display_points = 1800
    if len(time_ns) > max_display_points:
        indices = np.linspace(0, len(time_ns) - 1, max_display_points, dtype=int)
        time_ns, mz = time_ns[indices], mz[indices]
    return time_ns, mz


def configure_ffmpeg() -> None:
    """Use imageio's self-contained ffmpeg when the system has none on PATH."""
    if shutil.which("ffmpeg"):
        return
    try:
        import imageio_ffmpeg

        plt.rcParams["animation.ffmpeg_path"] = imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError as exc:
        raise RuntimeError(
            "FFmpeg is required for MP4 export. Install imageio-ffmpeg with "
            "'pip install imageio-ffmpeg', or install FFmpeg and add it to PATH."
        ) from exc


def load_background_image(path: Path, width: int, height: int) -> np.ndarray:
    """Load and resize an image once, avoiding a huge source image per frame."""
    try:
        with Image.open(path) as image:
            image = image.convert("RGB")
            image = image.resize((width, height), Image.Resampling.LANCZOS)
            return np.asarray(image)
    except Exception as exc:
        raise ValueError(f"Could not read background image '{path}': {exc}") from exc


def unique_output_path(requested: Path, iterations: int, background_mode: str) -> Path:
    """Add video settings to the filename and never overwrite an existing MP4."""
    if requested.suffix.lower() != ".mp4":
        raise ValueError("The output filename must end in .mp4")

    code = BACKGROUND_FILENAME_CODES[background_mode]
    stem = f"{requested.stem}_{iterations}it_{code}"
    candidate = requested.with_name(f"{stem}.mp4")
    version = 2
    while candidate.exists():
        candidate = requested.with_name(f"{stem}_{version:02d}.mp4")
        version += 1
    return candidate


def make_video(settings: Settings, report: Callable[[str], None]) -> None:
    selected = [
        item
        for item in settings.table_set.seed_files
        if settings.seed_start <= item[0] <= settings.seed_end
    ]
    if not selected:
        raise ValueError("No table files exist within that seed range.")

    report(f"Reading {len(selected)} selected table(s)…")
    traces: list[tuple[int, np.ndarray, np.ndarray]] = []
    skipped: list[str] = []
    for seed, path in selected:
        try:
            time_ns, mz = read_trace(path, settings.time_cutoff_ns)
            traces.append((seed, time_ns, mz))
        except Exception as exc:  # one corrupt trace should not discard a full video
            skipped.append(f"seed {seed}: {exc}")
    if not traces:
        raise ValueError("None of the selected files contained a usable trace.")
    if skipped:
        report(f"Skipping {len(skipped)} unreadable table(s).")

    configure_ffmpeg()
    output_path = unique_output_path(settings.output, len(traces), settings.background_mode)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    dpi = 160
    background_colour = BACKGROUND_COLOURS[settings.background_mode]
    figure = plt.figure(
        figsize=(settings.width / dpi, settings.height / dpi), dpi=dpi, facecolor=background_colour
    )
    background_axis = figure.add_axes((0, 0, 1, 1), zorder=-10)
    background_axis.set_axis_off()
    background_axis.set_facecolor(background_colour)
    if settings.background_mode == "Custom image":
        assert settings.background_image is not None  # validated before rendering
        background_axis.imshow(
            load_background_image(settings.background_image, settings.width, settings.height),
            aspect="auto", interpolation="lanczos",
        )

    # The plot area stays transparent so that the selected background fills the
    # entire tablet screen, rather than appearing only outside the axes.
    axis = figure.add_axes(
        (PLOT_LEFT, PLOT_BOTTOM, PLOT_WIDTH, PLOT_HEIGHT), facecolor=(0, 0, 0, 0)
    )
    title = settings.title.strip() or "Simulated magnetization traces"
    axis.set_title(
        title, loc="left", fontsize=LABEL_SIZE, color="white", pad=22, **font_kwargs("semibold")
    )
    axis.set_xlabel(
        "Time (ns)", fontsize=LABEL_SIZE, color="white", labelpad=6, **font_kwargs("semibold")
    )
    axis.set_ylabel(
        "Magnetization", fontsize=LABEL_SIZE, color="white", labelpad=8, **font_kwargs("semibold")
    )
    axis.set_xlim(0, settings.time_cutoff_ns)
    axis.set_ylim(-1.1, 1.1)
    axis.grid(True, color="white", linewidth=GRID_WIDTH, alpha=GRID_ALPHA, zorder=0)
    axis.tick_params(axis="both", colors="white", labelsize=TICK_SIZE, width=GRID_WIDTH, length=8)
    for label in (*axis.get_xticklabels(), *axis.get_yticklabels()):
        if MEDIUM_PROPERTIES is not None:
            label.set_fontproperties(MEDIUM_PROPERTIES)
        else:
            label.set_fontweight("medium")
    for spine in axis.spines.values():
        spine.set_color("white")
        spine.set_linewidth(SPINE_WIDTH)

    parameter_text = settings.table_set.folder.name
    figure.text(
        PLOT_LEFT, 0.93, parameter_text, fontsize=12, color="white", va="top", **font_kwargs("medium"),
    )
    progress_text = figure.text(
        0.95, 0.93, "Preparing…", fontsize=12, color="white", ha="right", va="top",
        **font_kwargs("medium"),
    )

    # Match the static poster plots: a translucent white pulse band and dashed
    # switching thresholds at m_z = +/-0.8.
    match = PARAMETER_PATTERN.fullmatch(settings.table_set.folder.name)
    if match:
        pulse_end = min(PULSE_START_NS + float(match.group(1)), settings.time_cutoff_ns)
        if pulse_end > PULSE_START_NS:
            axis.axvspan(PULSE_START_NS, pulse_end, color="white", alpha=PULSE_ALPHA, zorder=1)
            axis.text(
                (PULSE_START_NS + pulse_end) / 2, PULSE_LABEL_Y, "Pulse region",
                color="white", fontsize=ANNOTATION_SIZE, ha="center", va="bottom", zorder=5,
                **font_kwargs("medium"),
            )

    for threshold in (MZ_THRESHOLD, -MZ_THRESHOLD):
        axis.axhline(
            threshold, color="white", linestyle=(0, (6, 5)),
            linewidth=THRESHOLD_LINE_WIDTH, alpha=THRESHOLD_LINE_ALPHA, zorder=2,
        )
    axis.text(
        0.995, MZ_THRESHOLD + 0.01, "Threshold = 0.8", color="white", fontsize=ANNOTATION_SIZE,
        ha="right", va="bottom", transform=axis.get_yaxis_transform(), zorder=5, **font_kwargs("medium"),
    )

    frames_per_trace = max(2, round(settings.seconds_per_trace * settings.fps))
    end_hold_frames = max(0, round(settings.end_hold_seconds * settings.fps))
    total_frames = len(traces) * frames_per_trace + end_hold_frames
    frame_count = 0
    lines = []
    # Shuffle once per video so the four poster colours occur in a different
    # order for each export, then repeat that order for additional iterations.
    trace_colour_cycle = cycle(random.sample(TRACE_COLOURS, k=len(TRACE_COLOURS)))

    writer = animation.FFMpegWriter(
        fps=settings.fps,
        codec="libx264",
        bitrate=-1,
        extra_args=["-pix_fmt", "yuv420p", "-movflags", "+faststart"],
    )
    report(f"Encoding {total_frames} frames at {settings.width}×{settings.height}…")
    with writer.saving(figure, str(output_path), dpi=dpi):
        for trace_number, (seed, time_ns, mz) in enumerate(traces, start=1):
            (line,) = axis.plot(
                [], [], color=next(trace_colour_cycle), linewidth=TRACE_LINE_WIDTH,
                solid_capstyle="round", zorder=3,
            )
            lines.append(line)
            for frame in range(1, frames_per_trace + 1):
                last = max(2, round(len(time_ns) * frame / frames_per_trace))
                line.set_data(time_ns[:last], mz[:last])
                frame_count += 1
                progress_text.set_text(
                    f"Iteration {trace_number}/{len(traces)}   •   Seed {seed}"
                )
                writer.grab_frame(facecolor=background_colour)
                if frame == frames_per_trace or frame_count % max(1, settings.fps) == 0:
                    report(f"Rendering frame {frame_count}/{total_frames} (seed {seed})")

        if end_hold_frames:
            progress_text.set_text(f"Complete   •   {len(traces)} iterations")
            for _ in range(end_hold_frames):
                frame_count += 1
                writer.grab_frame(facecolor=background_colour)

    plt.close(figure)
    message = f"Saved {output_path.name} ({len(traces)} traces, {frame_count} frames)."
    if skipped:
        message += f" Skipped {len(skipped)} unreadable table(s)."
    report(message)
    return output_path


class TraceVideoApp(ttk.Frame):
    def __init__(self, master: tk.Tk) -> None:
        super().__init__(master, padding=14)
        self.master = master
        self.pack(fill="both", expand=True)
        self.table_sets: list[TableSet] = []
        self.events: queue.Queue[tuple[str, str]] = queue.Queue()

        self.data_root = tk.StringVar(value=str(DEFAULT_DATA_ROOT))
        self.table_set_label = tk.StringVar()
        self.seed_start = tk.StringVar()
        self.seed_end = tk.StringVar()
        self.output = tk.StringVar(value=str(DEFAULT_OUTPUT_DIR / "trace_animation.mp4"))
        self.width = tk.StringVar(value="2800")
        self.height = tk.StringVar(value="1840")
        self.fps = tk.StringVar(value="30")
        self.seconds_per_trace = tk.StringVar(value="0.45")
        self.end_hold = tk.StringVar(value="2")
        self.cutoff = tk.StringVar(value="10")
        self.title = tk.StringVar(value="Simulated magnetization traces")
        self.background_mode = tk.StringVar(value="Poster purple")
        self.background_image = tk.StringVar()
        self.status = tk.StringVar(value="Choose a data folder, then click Scan table sets.")
        self._build_ui()
        self.master.after(100, self._poll_events)

    def _build_ui(self) -> None:
        self.master.title("Trace video builder")
        self.master.minsize(920, 470)
        self.columnconfigure(1, weight=1)

        source = ttk.LabelFrame(self, text="1. Data source", padding=10)
        source.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 9))
        source.columnconfigure(1, weight=1)
        ttk.Label(source, text="Tables root").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(source, textvariable=self.data_root).grid(row=0, column=1, sticky="ew")
        ttk.Button(source, text="Browse…", command=self._choose_data_root).grid(row=0, column=2, padx=6)
        ttk.Button(source, text="Scan table sets", command=self._scan).grid(row=0, column=3)
        ttk.Label(source, text="Parameter set").grid(row=1, column=0, sticky="w", pady=(9, 0))
        self.sets_box = ttk.Combobox(source, textvariable=self.table_set_label, state="readonly")
        self.sets_box.grid(row=1, column=1, columnspan=3, sticky="ew", pady=(9, 0))
        self.sets_box.bind("<<ComboboxSelected>>", self._fill_seed_limits)

        selection = ttk.LabelFrame(self, text="2. Trace selection", padding=10)
        selection.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 9))
        for column in range(8):
            selection.columnconfigure(column, weight=1)
        self._field(selection, "First seed", self.seed_start, 0)
        self._field(selection, "Last seed", self.seed_end, 2)
        self._field(selection, "Time cutoff (ns)", self.cutoff, 4)
        self._field(selection, "Title", self.title, 6, span=2)

        background = ttk.LabelFrame(self, text="3. Background", padding=10)
        background.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(0, 9))
        background.columnconfigure(3, weight=1)
        ttk.Label(background, text="Background").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Combobox(
            background, textvariable=self.background_mode, state="readonly",
            values=("Poster purple", "Pure black", "Custom image"), width=18,
        ).grid(row=0, column=1, sticky="w")
        ttk.Label(background, text="Custom image").grid(row=0, column=2, sticky="w", padx=(15, 8))
        ttk.Entry(background, textvariable=self.background_image).grid(row=0, column=3, sticky="ew")
        ttk.Button(background, text="Browse…", command=self._choose_background_image).grid(row=0, column=4, padx=(6, 0))

        video = ttk.LabelFrame(self, text="4. Video settings", padding=10)
        video.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(0, 9))
        for column in range(8):
            video.columnconfigure(column, weight=1)
        self._field(video, "Width (px)", self.width, 0)
        self._field(video, "Height (px)", self.height, 2)
        self._field(video, "FPS", self.fps, 4)
        self._field(video, "Seconds / trace", self.seconds_per_trace, 6)
        self._field(video, "End hold (s)", self.end_hold, 0, row=2)
        ttk.Label(video, text="2800 × 1840 is your tablet's native resolution. Use 1400 × 920 for a quick test.", foreground="#5f4a69").grid(row=2, column=2, columnspan=6, sticky="w", padx=8, pady=(8, 0))

        destination = ttk.LabelFrame(self, text="5. Output", padding=10)
        destination.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(0, 9))
        destination.columnconfigure(1, weight=1)
        ttk.Label(destination, text="MP4 file").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(destination, textvariable=self.output).grid(row=0, column=1, sticky="ew")
        ttk.Button(destination, text="Save as…", command=self._choose_output).grid(row=0, column=2, padx=(6, 0))

        footer = ttk.Frame(self)
        footer.grid(row=5, column=0, columnspan=4, sticky="ew")
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, textvariable=self.status, wraplength=700).grid(row=0, column=0, sticky="w")
        self.render_button = ttk.Button(footer, text="Render MP4", command=self._start_render)
        self.render_button.grid(row=0, column=1, sticky="e")

    @staticmethod
    def _field(parent: ttk.Widget, label: str, variable: tk.StringVar, column: int, row: int = 0, span: int = 1) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=column, sticky="w", padx=(0, 5))
        ttk.Entry(parent, textvariable=variable).grid(row=row, column=column + 1, columnspan=span, sticky="ew", padx=(0, 9))

    def _choose_data_root(self) -> None:
        folder = filedialog.askdirectory(title="Choose the folder containing your tables")
        if folder:
            self.data_root.set(folder)

    def _choose_output(self) -> None:
        filename = filedialog.asksaveasfilename(
            title="Save animation", defaultextension=".mp4", filetypes=[("MP4 video", "*.mp4")]
        )
        if filename:
            self.output.set(filename)

    def _choose_background_image(self) -> None:
        filename = filedialog.askopenfilename(
            title="Choose a background image",
            filetypes=[("Image files", "*.png *.jpg *.jpeg *.webp *.bmp"), ("All files", "*.*")],
        )
        if filename:
            self.background_image.set(filename)
            self.background_mode.set("Custom image")

    def _scan(self) -> None:
        root = Path(self.data_root.get()).expanduser()
        self.table_sets = find_table_sets(root)
        labels = [item.label for item in self.table_sets]
        self.sets_box["values"] = labels
        if not labels:
            self.table_set_label.set("")
            self.status.set("No seed table folders found. Check the Tables root path.")
            return
        self.sets_box.current(0)
        self._fill_seed_limits()
        self.status.set(f"Found {len(labels)} table set(s). Select one and set the seed range.")

    def _fill_seed_limits(self, _event: object | None = None) -> None:
        index = self.sets_box.current()
        if index < 0:
            return
        seeds = self.table_sets[index].seed_files
        self.seed_start.set(str(seeds[0][0]))
        self.seed_end.set(str(seeds[-1][0]))

    def _settings_from_form(self) -> Settings:
        index = self.sets_box.current()
        if index < 0:
            raise ValueError("Scan and select a parameter/table set first.")
        settings = Settings(
            table_set=self.table_sets[index],
            seed_start=int(self.seed_start.get()),
            seed_end=int(self.seed_end.get()),
            output=Path(self.output.get()).expanduser(),
            width=int(self.width.get()), height=int(self.height.get()), fps=int(self.fps.get()),
            seconds_per_trace=float(self.seconds_per_trace.get()),
            end_hold_seconds=float(self.end_hold.get()), time_cutoff_ns=float(self.cutoff.get()),
            title=self.title.get(),
            background_mode=self.background_mode.get(),
            background_image=Path(self.background_image.get()).expanduser() if self.background_image.get().strip() else None,
        )
        if settings.seed_start > settings.seed_end:
            raise ValueError("First seed must not exceed last seed.")
        if settings.width < 320 or settings.height < 240 or settings.fps < 1:
            raise ValueError("Use a video resolution of at least 320×240 and an FPS of 1 or greater.")
        if settings.seconds_per_trace <= 0 or settings.end_hold_seconds < 0 or settings.time_cutoff_ns <= 0:
            raise ValueError("Durations and time cutoff must be positive (end hold may be zero).")
        if settings.background_mode == "Custom image":
            if settings.background_image is None or not settings.background_image.is_file():
                raise ValueError("Choose an existing image when Background is set to Custom image.")
        return settings

    def _start_render(self) -> None:
        try:
            settings = self._settings_from_form()
        except Exception as exc:
            messagebox.showerror("Check settings", str(exc))
            return
        self.render_button.state(["disabled"])
        self.status.set("Starting renderer…")
        threading.Thread(target=self._render_worker, args=(settings,), daemon=True).start()

    def _render_worker(self, settings: Settings) -> None:
        try:
            output_path = make_video(settings, lambda message: self.events.put(("status", message)))
            self.events.put(("done", f"Video saved to:\n{output_path}"))
        except Exception as exc:
            self.events.put(("error", str(exc)))

    def _poll_events(self) -> None:
        try:
            while True:
                kind, message = self.events.get_nowait()
                if kind == "status":
                    self.status.set(message)
                elif kind == "done":
                    self.status.set("Render complete.")
                    self.render_button.state(["!disabled"])
                    messagebox.showinfo("Render complete", message)
                else:
                    self.status.set("Render failed.")
                    self.render_button.state(["!disabled"])
                    messagebox.showerror("Render failed", message)
        except queue.Empty:
            pass
        self.master.after(100, self._poll_events)


def main() -> None:
    root = tk.Tk()
    TraceVideoApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
