"""Adapter for GSE261899: MAGeCK-MLE gene summary with spreadsheet defect repair and provenance."""

import re

import numpy as np
import pandas as pd
from scipy import stats

from a4b import sdk

TAXON = "NCBITaxon:9606"
CONDITIONS = ("EtOH", "treatmentAct", "treatmentCAP", "treatmentACTCa")
_COMMA_DECIMAL_RE = re.compile(r"^[+-]?\d+,\d+(?:[eE][+-]?\d+)?$")
_EXCEL_MONTHS = frozenset({
    "jan", "feb", "mrz", "märz", "mèrz", "mar", "apr", "mai", "may",
    "jun", "juni", "jul", "juli", "aug", "sep", "okt", "oct", "nov", "dez", "dec",
})
_MONTH_FIRST_RE = re.compile(r"^([A-Za-zäèé]+)[ -](\d+)$")
_NUMBER_FIRST_RE = re.compile(r"^(\d+)[.-] ?([A-Za-zäèé]+)$")
_DAY_DOT_MONTH_RE = re.compile(r"^\d+\. ?([A-Za-zäèé]+)$")


def _is_documented_date_cell(raw_text: str) -> bool:
    """Return True only for Excel date-mangled cell formats documented for GSE261899."""
    text = raw_text.strip()
    m = _MONTH_FIRST_RE.fullmatch(text)
    if m and m.group(1).lower() in _EXCEL_MONTHS:
        return True
    m = _NUMBER_FIRST_RE.fullmatch(text)
    if m and m.group(2).lower() in _EXCEL_MONTHS:
        return True
    m = _DAY_DOT_MONTH_RE.fullmatch(text)
    if m and m.group(1).lower() in _EXCEL_MONTHS:
        return True
    return False


def _parse_wald_p(series: pd.Series, col_name: str) -> tuple[pd.Series, pd.Series]:
    vals, fails = sdk.coerce_numeric(series)
    status = pd.Series("intact", index=series.index, dtype="object")
    for pos in range(len(fails)):
        r_idx = fails["row"].iloc[pos]
        raw_text = str(fails["text"].iloc[pos]).strip()
        if not _COMMA_DECIMAL_RE.fullmatch(raw_text):
            raise ValueError(f"Column {col_name!r} has non-numeric cell at row {r_idx!r}: {raw_text!r}")
        vals.loc[r_idx] = float(raw_text.replace(",", "."))
        status.loc[r_idx] = "reconstructed"
    if vals.isna().any() or (~np.isfinite(vals)).any():
        raise ValueError(f"Column {col_name!r} has missing or non-finite p-values")
    if (vals < 0.0).any() or (vals > 1.0).any():
        raise ValueError(f"Column {col_name!r} has out-of-range p-values outside [0, 1]")
    return vals, status


def _parse_beta(series: pd.Series, col_name: str) -> tuple[pd.Series, pd.Series]:
    vals, fails = sdk.coerce_numeric(series)
    if np.isinf(vals).any():
        raise ValueError(f"Column {col_name!r} contains infinite values")
    status = pd.Series("intact", index=series.index, dtype="object")
    date_rows = set()
    for pos in range(len(fails)):
        r_idx = fails["row"].iloc[pos]
        raw_text = str(fails["text"].iloc[pos]).strip()
        if not _is_documented_date_cell(raw_text):
            raise ValueError(f"Unexpected non-date text in {col_name}: {raw_text!r}")
        vals.loc[r_idx] = np.nan
        status.loc[r_idx] = "excluded"
        date_rows.add(r_idx)
    if (vals.isna() & ~vals.index.isin(date_rows)).any():
        raise ValueError(f"Column {col_name!r} has missing or NaN values")
    return vals, status


def _rebuild_z(
    raw_z: pd.Series,
    beta: pd.Series,
    wald_p: pd.Series,
    col_name: str,
) -> tuple[pd.Series, pd.Series]:
    z_vals, fails = sdk.coerce_numeric(raw_z)
    if np.isinf(z_vals).any():
        raise ValueError(f"Column {col_name!r} contains infinite values")
    status = pd.Series("intact", index=raw_z.index, dtype="object")
    date_rows = set()

    for pos in range(len(fails)):
        r_idx = fails["row"].iloc[pos]
        raw_text = str(fails["text"].iloc[pos]).strip()
        if not _is_documented_date_cell(raw_text):
            raise ValueError(f"Unexpected non-date text in {col_name}: {raw_text!r}")
        date_rows.add(r_idx)
        b_val = float(beta.loc[r_idx])
        p_val = float(wald_p.loc[r_idx])
        if np.isfinite(b_val) and p_val == 1.0:
            z_vals.loc[r_idx] = 0.0
            status.loc[r_idx] = "reconstructed"
        elif np.isfinite(b_val) and b_val != 0.0 and np.isfinite(p_val) and 0.0 < p_val < 1.0:
            sign = 1.0 if b_val > 0.0 else -1.0
            rebuilt = sign * float(stats.norm.isf(p_val / 2.0))
            if not np.isfinite(rebuilt):
                raise ValueError(f"Reconstructed z is non-finite for {col_name!r} row {r_idx!r}")
            z_vals.loc[r_idx] = rebuilt
            status.loc[r_idx] = "reconstructed"
        else:
            z_vals.loc[r_idx] = np.nan
            status.loc[r_idx] = "excluded"

    if (z_vals.isna() & ~z_vals.index.isin(date_rows)).any():
        raise ValueError(f"Column {col_name!r} has missing or NaN values")
    return z_vals, status


def _row_value_status(row_statuses: list[pd.Series], idx: pd.Index) -> pd.Series:
    frame = pd.concat(row_statuses, axis=1)
    has_excluded = (frame == "excluded").any(axis=1)
    has_reconstructed = (frame == "reconstructed").any(axis=1)
    out = pd.Series("intact", index=idx, dtype="object")
    out.loc[has_reconstructed] = "reconstructed"
    out.loc[has_excluded] = "excluded"
    return out


def load_dataset(input_dir):
    raw_df = sdk.read_tsv(input_dir, "mle_gene_summary.txt.gz", encoding="latin-1")

    required_cols = ["Gene"]
    for cond in CONDITIONS:
        required_cols.extend([f"{cond}|beta", f"{cond}|z", f"{cond}|wald-p-value"])
    missing = [c for c in required_cols if c not in raw_df.columns]
    if missing:
        raise ValueError(f"Missing required columns in mle_gene_summary.txt.gz: {missing}")

    if raw_df["Gene"].isna().any():
        raise ValueError("mle_gene_summary.txt.gz contains missing Gene entries")
    genes = raw_df["Gene"].astype(str).str.strip()
    if (genes == "").any():
        raise ValueError("mle_gene_summary.txt.gz contains blank Gene entries")
    if genes.duplicated().any():
        raise ValueError("mle_gene_summary.txt.gz contains duplicate Gene symbols")

    mapping, _ = sdk.map_features(genes, taxon=TAXON)
    mapped_fids = genes.map(mapping)
    if mapped_fids.isna().any():
        raise ValueError(f"{int(mapped_fids.isna().sum())} Gene symbols failed feature mapping")

    # Retain shared-ID collisions as UNRESOLVED:<Gene> so all rows and defect counts stay intact and unique.
    shared = mapped_fids.duplicated(keep=False)
    resolved_fids = mapped_fids.copy()
    resolved_fids.loc[shared] = [f"UNRESOLVED:{g}" for g in genes.loc[shared]]
    if resolved_fids.duplicated().any():
        raise ValueError("Resolved feature IDs contain duplicates after UNRESOLVED disambiguation")

    out_cols: dict[str, pd.Series] = {}
    extra_cols: dict[str, pd.Series] = {}
    status_cols: dict[str, pd.Series] = {}
    all_statuses: list[pd.Series] = []

    for cond in CONDITIONS:
        beta_vals, beta_status = _parse_beta(raw_df[f"{cond}|beta"], f"{cond}|beta")
        wald_vals, wald_status = _parse_wald_p(raw_df[f"{cond}|wald-p-value"], f"{cond}|wald-p-value")
        z_vals, z_status = _rebuild_z(raw_df[f"{cond}|z"], beta_vals, wald_vals, f"{cond}|z")

        out_cols[cond] = z_vals
        extra_cols[f"{cond}|beta"] = beta_vals
        extra_cols[f"{cond}|wald_p"] = wald_vals
        status_cols[f"{cond}|z_status"] = z_status
        status_cols[f"{cond}|beta_status"] = beta_status
        status_cols[f"{cond}|wald_p_status"] = wald_status
        all_statuses.extend([z_status, beta_status, wald_status])

    row_status = _row_value_status(all_statuses, raw_df.index)
    matrix_df = pd.DataFrame(
        {
            **out_cols,
            **extra_cols,
            **status_cols,
            "value_status": row_status,
        },
        index=raw_df.index,
    )
    matrix_df.index = pd.Index(list(resolved_fids), name="feature_id")

    samples_df = pd.DataFrame(
        {
            "sample_id": list(CONDITIONS),
            "replicate_unit_id": list(CONDITIONS),
            "condition": list(CONDITIONS),
            "summary_metric": ["mageck_mle_z"] * len(CONDITIONS),
        }
    )
    return samples_df, matrix_df
