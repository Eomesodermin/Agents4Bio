"""Show why the GEO gene summary for GSE261899 holds date-like text in its z columns.

Usage:
    python scripts/check_gse261899_date_cells.py GSE261899_CRISPR_vATPase_output_.mle.gene_summary.txt.gz

The file is the MAGeCK-MLE gene summary deposited with GEO series GSE261899. In that table
z and the Wald p-value are two forms of the same number (|z| = isf(p / 2)), so the p-value
gives the true z for every damaged cell.
"""

from __future__ import annotations

import collections
import gzip
import re
import sys

from scipy import stats

CONDITIONS = ["EtOH", "treatmentAct", "treatmentCAP", "treatmentACTCa"]
MONTHS = {
    "jan": 1, "feb": 2, "mrz": 3, "märz": 3, "mèrz": 3, "mar": 3, "apr": 4, "mai": 5, "may": 5,
    "jun": 6, "juni": 6, "jul": 7, "juli": 7, "aug": 8, "sep": 9, "okt": 10, "oct": 10, "nov": 11, "dez": 12, "dec": 12,
}
MONTH_FIRST = re.compile(r"^([A-Za-zäèé]+)[ -](\d+)$")
NUMBER_FIRST = re.compile(r"^(\d+)[.-] ?([A-Za-zäèé]+)$")
DAY_DOT_MONTH = re.compile(r"^\d+\. ?[A-Za-zäèé]+$")


def decode_date_cell(cell: str) -> tuple[int, int] | None:
    """Return (month, number) for a date-like cell, or None for anything else."""
    cell = cell.strip()
    m = MONTH_FIRST.match(cell)
    if m and m.group(1).lower() in MONTHS:
        return MONTHS[m.group(1).lower()], int(m.group(2))
    m = NUMBER_FIRST.match(cell)
    if m and m.group(2).lower() in MONTHS:
        return MONTHS[m.group(2).lower()], int(m.group(1))
    return None


def is_number(cell: str) -> bool:
    try:
        float(cell)
    except ValueError:
        return False
    return True


def main(path: str) -> None:
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rb") as fh:
        raw = fh.read()
    try:
        raw.decode("utf-8")
        print("utf-8: valid")
    except UnicodeDecodeError as err:
        print(f"utf-8: invalid at byte {err.start} ({err.reason})")

    lines = [ln.rstrip("\r").split("\t") for ln in raw.decode("latin-1").split("\n") if ln.strip()]
    header, rows = lines[0], lines[1:]
    col = {name: i for i, name in enumerate(header)}

    per_column: collections.Counter[str] = collections.Counter()
    non_numeric_rows = n_non_numeric = 0
    other: list[str] = []
    for row in rows:
        bad = [i for i, cell in enumerate(row) if i > 0 and not is_number(cell)]
        n_non_numeric += len(bad)
        non_numeric_rows += bool(bad)
        per_column.update(header[i] for i in bad if decode_date_cell(row[i]))
        other += [f"{row[0]} {header[i]} {row[i]!r}" for i in bad if not decode_date_cell(row[i])]
    print(f"genes: {len(rows)} | non-numeric cells: {n_non_numeric} in {non_numeric_rows} genes")
    print(f"date-like cells: {sum(per_column.values())} | per column: {dict(per_column)}")
    print(f"non-numeric cells that are not date-like: {len(other)} {other}")

    tested = within_001 = within_006 = 0
    day_month = day_month_fit = 0
    for row in rows:
        for cond in CONDITIONS:
            cell = row[col[f"{cond}|z"]].strip()
            decoded = decode_date_cell(cell)
            if not decoded:
                continue
            if DAY_DOT_MONTH.match(cell):
                true_z = stats.norm.isf(float(row[col[f"{cond}|wald-p-value"]]) / 2)
                day_month += 1
                day_month_fit += abs(decoded[1] + decoded[0] / 10000 - true_z) < 0.001
                continue
            true_z = stats.norm.isf(float(row[col[f"{cond}|wald-p-value"]]) / 2)
            month, number = decoded
            candidates = [month + (hh * 100 + number) / 10000 for hh in range(19, 100)]
            diff = min(abs(c - true_z) for c in candidates)
            tested += 1
            within_001 += diff < 0.001
            within_006 += diff < 0.006
    print(
        "explanation tested: z = M.hhNN with hhNN read as a year from 1900 to 9999 and saved as Mon-NN\n"
        f"  damaged z cells: {tested} | within 0.001 of the z implied by the Wald p-value: {within_001} "
        f"| within 0.006: {within_006}"
    )
    print(
        "second explanation tested: z = D.000M read as a day and a month and saved as 'DD. Mon'\n"
        f"  damaged z cells of that form: {day_month} | within 0.001 of the z implied by the Wald p-value: {day_month_fit}"
    )

    intact = vulnerable = negative_same_shape = 0
    for row in rows:
        for cond in CONDITIONS:
            cell = row[col[f"{cond}|z"]].strip()
            if decode_date_cell(cell):
                continue
            intact += 1
            m = re.match(r"^(-?)(\d+)\.(\d{4})$", cell)
            if m and 1 <= int(m.group(2)) <= 12 and int(m.group(3)) >= 1900:
                if m.group(1):
                    negative_same_shape += 1
                else:
                    vulnerable += 1
    print(
        f"control: intact z cells: {intact} | positive cells of the vulnerable shape left intact: {vulnerable} "
        f"| negative cells of the same shape (never converted): {negative_same_shape}"
    )

    print("share of positively selected genes (positive beta, |z| >= 1.19 from the Wald p-value) with a damaged z cell:")
    for cond in CONDITIONS:
        positive = damaged = unreadable = 0
        for row in rows:
            if not (is_number(row[col[f"{cond}|beta"]]) and is_number(row[col[f"{cond}|wald-p-value"]])):
                unreadable += 1
                continue
            beta = float(row[col[f"{cond}|beta"]])
            true_z = stats.norm.isf(float(row[col[f"{cond}|wald-p-value"]]) / 2)
            if beta > 0 and true_z >= 1.19:
                positive += 1
                damaged += bool(decode_date_cell(row[col[f"{cond}|z"]]))
        print(f"  {cond}: {damaged} of {positive} ({100 * damaged / positive:.0f}%); genes left out, beta or p unreadable: {unreadable}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(sys.argv[1])
