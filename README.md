# simsetup_v5

simsetup_v4 plus logging of every MuMax3 energy term in the output table
(E_total, E_exch, E_demag, E_Zeeman, E_anis, E_therm, E_mel, E_custom).

Protocol name for this setup: `temp_check`. Set it in the local
(untracked) `modules/config.py`:

    SIM_PROTOCOL = "temp_check"

The protocol name is part of the run hash and the output file names, so
temp_check results never mix with v4 results.

Table files are read by their MuMax3 header (`modules/mumax_table.py`),
so old 4/7-column v4 tables can still be plotted and analysed.

E_Zeeman, E_mel and E_custom are expected to be zero for this model
(no external field, no magnetoelastic or custom terms); they are logged
so this can be checked.

## Spatial snapshots, torques and fields (2026-12-22)

Besides t, m and the 8 energies, every run now also logs:

- Table (every 10 ps): averages of `torque`, `LLtorque`, `STTorque`, `B_eff`, `B_demag`, `B_exch`, `B_anis`, `B_therm` (3 columns each) and the scalar `MaxTorque`.
- OVF maps: `m` every 50 ps, `B_eff`, `torque` and `B_therm` every 200 ps, plus `m` after relax and at the end of the run.

`iter_run.py` copies the OVF files to `results/snapshots/<folder>/seedNNNN_<hash>/` before cleanup, so they survive `CLEANUP = True`.

Switch: `SAVE_SNAPSHOTS = False` in `config.py` gives table-only runs. `iter_run.py` then strips every `// BEGIN SNAPSHOTS` ... `// END SNAPSHOTS` block from the template before hashing, so MuMax3 writes no OVF files and the torque/field averages stay in the table. Table-only and snapshot runs get different hashes. Unset means `True`. The full snapshot set is temporary (for the temperature-dependence investigation); afterwards set `SAVE_SNAPSHOTS = False` on each machine.

Benchmark (RTX 4070, MuMax 3.11.1, 300 K, seed 1, full 20 ns, no early stop): wall time 269 s against a 259-265 s baseline (about 0-3 %, within run-to-run noise). Output per full 20 ns run is about 12 MB (baseline 0.35 MB), so a 2000-seed temperature costs up to about 24 GB. Early stop reduces this in proportion to the simulated time.
