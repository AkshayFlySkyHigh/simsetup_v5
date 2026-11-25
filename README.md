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
