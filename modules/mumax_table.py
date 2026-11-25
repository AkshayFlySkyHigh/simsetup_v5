# modules/mumax_table.py
"""
Shared reader for MuMax3 table.txt files.

Columns are named from the MuMax3 header line, e.g.

    # t (s)  mx ()  my ()  mz ()  mx ()  my ()  mz ()  E_total (J)  ...

so tables with extra columns (energies, or anything else added with
TableAdd) can be read without changing every script.

Naming rules, kept compatible with the old fixed 4/7-column readers:
    - one m block   -> t, mx, my, mz
    - two m blocks  -> t, mx1, my1, mz1, mx2, my2, mz2
    - other names are used as written (E_total, E_exch, ...); a repeated
      name gets a numeric suffix (name1, name2, ...)

The mz column used for switching classification is the last mz block
(mz2 in the old 7-column format, mz in the 4-column format).

This module deliberately does not import modules.config, so standalone
tools can use it.
"""

from pathlib import Path
import re

import pandas as pd


HEADER_ITEM = re.compile(r"([^\s()]+)\s*\(([^)]*)\)")

ENERGY_COLUMNS = [
    "E_total",
    "E_exch",
    "E_demag",
    "E_Zeeman",
    "E_anis",
    "E_therm",
    "E_mel",
    "E_custom",
]


def _read_header(tablefile):
    """Return the column names from the first '#' line, or None."""

    with Path(tablefile).open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if line.startswith("#"):
                names = [m.group(1) for m in HEADER_ITEM.finditer(line[1:])]
                return names or None
            # First non-empty line is data: no header.
            return None
    return None


def _unique_names(names):
    """Number repeated names, using mx1/my1/mz1 style for m blocks."""

    counts = {}
    for n in names:
        counts[n] = counts.get(n, 0) + 1

    seen = {}
    out = []
    for n in names:
        if counts[n] == 1:
            out.append(n)
        else:
            seen[n] = seen.get(n, 0) + 1
            out.append(f"{n}{seen[n]}")
    return out


def _legacy_names(ncols):
    if ncols == 4:
        return ["t", "mx", "my", "mz"]
    if ncols == 7:
        return ["t", "mx1", "my1", "mz1", "mx2", "my2", "mz2"]
    return None


def read_mumax_table(tablefile):
    """
    Read a MuMax3 table.

    Returns (df, mz_col): the dataframe with named columns and the
    name of the mz column to classify on.

    Raises RuntimeError if the column layout cannot be determined.
    """

    df = pd.read_csv(
        tablefile,
        sep=r"\s+",
        comment="#",
        header=None,
    )

    ncols = df.shape[1]

    header = _read_header(tablefile)

    if header is not None and len(header) == ncols:
        names = _unique_names(header)
    else:
        names = _legacy_names(ncols)
        if names is None:
            raise RuntimeError(
                f"Unexpected table format ({ncols} columns, "
                f"header={header})"
            )

    df.columns = names

    mz_cols = [c for c in names if re.fullmatch(r"mz\d*", c)]
    if not mz_cols:
        raise RuntimeError(f"No mz column in table header: {names}")

    return df, mz_cols[-1]


def mz_column_index(tablefile):
    """
    Index of the mz column to classify on (last mz block), from the
    header. Falls back to the last column for header-less 4/7-column
    tables.
    """

    header = _read_header(tablefile)
    if header is None:
        return -1

    idx = [i for i, n in enumerate(header) if n == "mz"]
    if not idx:
        raise RuntimeError(f"No mz column in table header: {header}")
    return idx[-1]


def final_mz_fast(tablefile):
    """
    mz of the last data row, reading only the header and the file tail
    (fast for large sweeps).
    """

    col = mz_column_index(tablefile)

    with open(tablefile, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 8192))
        tail = f.read().decode("utf-8", errors="replace")

    for line in reversed(tail.splitlines()):
        line = line.strip()
        if line and not line.startswith("#"):
            return float(line.split()[col])

    raise ValueError("no data rows")
