# Trace video builder

`trace_video_builder.py` creates an MP4 where one white simulation trace is
drawn from left to right, then remains visible while the next trace is drawn.
Choose a poster-purple background, pure black, or a custom full-screen image.
It recognises the same data formats as the project's manual plotter:

- 4 columns: `t mx my mz`
- 7 columns: `t mx1 my1 mz1 mx2 my2 mz2` (the second magnet's `mz2` is used)

The time column is interpreted as seconds and displayed as nanoseconds. Table
files need `seed<number>` somewhere in their name, for example
`table_seed120.txt`.

The animated plot uses the same poster styling: the four purple trace colours
are shuffled once per video and then cycled; m_z = +/-0.8 uses dashed threshold
lines; and the pulse interval uses a translucent white band.

Inter is applied directly to the rendered plot rather than through
Matplotlib's weight matcher: semibold for the title, bold for axis labels, and
medium for ticks and annotations. The first run creates cached static Inter
Medium/Bold font files in `video_gen/.font_cache`; this prevents font-weight
fallback warnings in later runs.

## One-time setup

Use a regular local Python 3.10+ installation (the virtual environment at
`E:\Summer intern\.venv` currently points to a Python installation that no
longer exists). In PowerShell, from the `video_gen` folder:

```powershell
py -m venv .trace-video-venv
.\.trace-video-venv\Scripts\Activate.ps1
python -m pip install -r trace_video_requirements.txt
```

## Run

```powershell
python trace_video_builder.py
```

1. The tool starts at `Local\simsetup_v3\results\tables`. Click **Scan table
   sets**; its subfolders are searched automatically.
2. Choose the parameter set and enter the first/last seed to include.
3. Select a background. **Custom image** scales the selected image to fill the
   tablet frame; it is best to use an image close to the tablet's landscape
   2800 × 1840 aspect ratio.
4. Keep **2800 × 1840** for the tablet. For a fast layout check, temporarily
   use **1400 × 920**.
5. Choose `0.35–0.6` seconds per trace. At 30 fps, `0.45` seconds means 14
   frames: enough to look smooth while keeping the final video short.
6. Choose an MP4 filename and press **Render MP4**.

The H.264 MP4 is encoded as `yuv420p`, which is broadly compatible with tablet
video players. Copy the final MP4 onto the tablet and play it in a loop using
the tablet's gallery/video app (or a kiosk/looping player if needed).

Each export is given a descriptive, collision-free name. For example, using
`trace_animation.mp4` as the selected base filename for 50 traces on the purple
background produces `trace_animation_50it_pur.mp4`. Background codes are
`pur` (poster purple), `blk` (pure black), and `img` (custom image). If the
same export name already exists, the tool uses `_02`, then `_03`, and so on;
no previous video is overwritten.
