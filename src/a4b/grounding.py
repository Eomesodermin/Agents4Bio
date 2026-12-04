"""Layers 1 & 2: Text grounding (OA quote & closed-access sentence hash) + statcheck/GRIM."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterator
from scipy import stats


def normalize_text(text: str) -> str:
    """Collapse whitespace and normalize unicode dashes/quotes for grounding."""
    replaced = (
        text.replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    return re.sub(r"\s+", " ", replaced).strip()


def sentence_sha256(sentence: str) -> str:
    norm = normalize_text(sentence).lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def check_quote_grounding(quote: str, paper_text: str) -> bool:
    norm_quote = normalize_text(quote)
    norm_paper = normalize_text(paper_text)
    if len(norm_quote) < 12:
        return False
    return norm_quote in norm_paper


def _blocks(text: str) -> Iterator[str]:
    """Lines joined into blocks. A block ends at a blank line. A line that starts with # or [ or holds a tab (a
    heading, a figure or table label, or a table row in converted text) ends the block before it and is a block of
    its own."""
    block: list[str] = []
    for line in text.split("\n"):
        if not line.strip() or line.startswith(("#", "[")) or "\t" in line:
            yield " ".join(block)
            block = []
            if line.strip():
                yield line
        else:
            block.append(line)
    yield " ".join(block)


def check_closed_access_grounding(target_hash: str, anchor: str | None, local_paper_text: str) -> bool:
    """Verify a closed-access sentence hash against a contributor's local text."""
    sentences = [
        sent
        for line in _blocks(local_paper_text)
        if (norm := normalize_text(line))
        for sent in re.split(r"(?<=[.!?])\s+", norm)
    ]
    for sent in sentences:
        if sentence_sha256(sent) == target_hash:
            if anchor and normalize_text(anchor).lower() not in sent.lower():
                return False
            return True
    return False


def recompute_p_value(reported_stats: dict) -> tuple[float | None, str | None]:
    """Recompute two-sided p-value from reported test statistic & df (statcheck-style)."""
    test = str(reported_stats.get("test", "")).lower()
    stat_val = reported_stats.get("statistic")
    if stat_val is None:
        return None, None
    stat_val = float(stat_val)

    if test in {"t", "t-test", "welch_t", "student_t"}:
        df = reported_stats.get("df")
        if df is None:
            return None, "missing_df"
        p_calc = float(2.0 * stats.t.sf(abs(stat_val), float(df)))
        return p_calc, None
    if test in {"z", "wald_z"}:
        p_calc = float(2.0 * stats.norm.sf(abs(stat_val)))
        return p_calc, None
    if test in {"f", "anova"}:
        df1 = reported_stats.get("df1")
        df2 = reported_stats.get("df2")
        if df1 is None or df2 is None:
            return None, "missing_df"
        p_calc = float(stats.f.sf(stat_val, float(df1), float(df2)))
        return p_calc, None
    if test in {"chi2", "chisq"}:
        df = reported_stats.get("df")
        if df is None:
            return None, "missing_df"
        p_calc = float(stats.chi2.sf(stat_val, float(df)))
        return p_calc, None
    return None, None


def check_stat_consistency(reported_stats: dict) -> list[str]:
    """Check internal math consistency of reported statistics (statcheck + GRIM)."""
    issues: list[str] = []
    if not reported_stats:
        return issues

    p_rep = reported_stats.get("p")
    p_calc, _ = recompute_p_value(reported_stats)
    if p_rep is not None and p_calc is not None:
        p_rep_f = float(p_rep)
        # Flag gross discrepancy (>5x ratio or opposite side of 0.05 by wide margin)
        if abs(p_calc - p_rep_f) > 0.02 and (max(p_calc, 1e-16) / max(p_rep_f, 1e-16) > 3.0 or min(p_calc, p_rep_f) / max(p_calc, p_rep_f) < 0.33):
            issues.append(
                f"statcheck_mismatch: reported p={p_rep_f:.4g} vs recomputed p={p_calc:.4g}"
            )
        elif (p_rep_f < 0.05) != (p_calc < 0.05) and abs(p_calc - p_rep_f) > 0.005:
            issues.append(
                f"statcheck_threshold_flip: reported p={p_rep_f:.4g} vs recomputed p={p_calc:.4g}"
            )

    # GRIM granularity check when integer_scale=True and mean + n + decimals are provided
    if reported_stats.get("integer_scale") and "mean" in reported_stats and "n" in reported_stats:
        n = int(reported_stats["n"])
        decimals = int(reported_stats.get("mean_decimals", 2))
        if n <= 10 ** decimals:
            mean_val = float(reported_stats["mean"])
            nearest_sum = round(mean_val * n)
            reconstructed = round(nearest_sum / n, decimals)
            if not math.isclose(round(mean_val, decimals), reconstructed, abs_tol=10 ** (-(decimals + 1))):
                issues.append(
                    f"grim_inconsistency: mean={mean_val} impossible for integer scale with N={n}"
                )

    return issues
