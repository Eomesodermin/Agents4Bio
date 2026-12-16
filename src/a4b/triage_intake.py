"""Unified daily triage of public GitHub issues and `a4b_map.sqlite` unresolved terms.

Read-only analysis module with an opt-in single rolling summary issue updater.
Combines open `[Term proposal]` issues, data-reader handbacks, format/bug issues,
optional `needs-owner` PRs, and ranked `unresolved_term_candidates` from `a4b_map.sqlite`.
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
import http.client
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from a4b._sqlite import sqlite3
from a4b.concepts import _FORBIDDEN_CATEGORIES
from a4b.map_sqlite import _runtime_forbidden_tokens
from a4b.registry import (
    CURATED_SYNONYM_BLOCKLIST,
    Registry,
    _normalize_synonym_guard,
    find_repo_root,
    validate_curated_synonyms_doc,
)
from a4b.term_proposals import (
    GENE_CURIE_PATTERNS,
    GENE_KINDS,
    GITHUB_API,
    MAJOR_MODEL_ORGANISM_TAXA,
    MAX_ISSUE_BODY_CHARS,
    MAX_ISSUE_PAGES,
    MAX_PROPOSALS_PER_ISSUE,
    MAX_RESPONSE_BYTES,
    ONTOLOGY_CURIE_PATTERNS,
    PROPOSAL_TYPES,
    REGISTRY_TYPE_BY_KIND,
    REQUEST_TIMEOUT_SECONDS,
    TARGET_KINDS,
    UPSTREAM_REPO,
    TermProposalError,
    _EXPLICIT_SECRET_RE,
    _ambiguous_gene_matches,
    _exact_registry_matches,
    _github_headers,
    _http_get_json,
    _load_leak_guard,
    _RefuseRedirect,
    _ResponseTooLargeError,
    assert_json_no_leaks,
    assert_no_leaks,
    compute_dedup_keys,
    is_blocklisted_label,
    load_unresolved_candidates_from_sqlite as _load_unresolved_candidates_from_sqlite,
    merged_pmcids as _merged_pmcids,
    normalize_term_label,
    parse_issue_metadata,
    sanitize_error_message,
    species_rebuild_threshold,
    validate_official_uri,
)

DEFAULT_STALE_PR_HOURS = 48.0
DEFAULT_CONFLICT_WINDOW_DAYS = 7
MAX_OPEN_FAILING_OR_DRAFT_PRS = 20
FAILED_PR_LABEL = "paper-gate-failed"
BACKPRESSURE_PR_LABEL = "backpressure"
MAX_JSON_INPUT_BYTES = 16 * 1024 * 1024
MAX_MD_CELL_CHARS = 120
MAX_MD_ROWS_PER_SECTION = 40

SUMMARY_MARKER = "<!-- a4b-intake-triage-summary -->"
SUMMARY_LABEL = "intake-triage"
SUMMARY_TITLE = "[Intake triage] Daily GitHub issues and unresolved-term summary"

EXTRA_ONTOLOGY_CURIE_PATTERNS: tuple[re.Pattern[str], ...] = (
    *ONTOLOGY_CURIE_PATTERNS,
    re.compile(r"^OBA:[0-9]{7}$"),
    re.compile(r"^WBPhenotype:[0-9]{7}$"),
    re.compile(r"^ECTO:[0-9]{7}$"),
)

VALID_CURIE_PREFIXES_BY_KIND: dict[str, tuple[str, ...]] = {
    "chemical": ("CHEBI:",),
    "disease": ("MONDO:",),
    "anatomy": ("UBERON:", "PO:", "CL:"),
    "cell_type": ("CL:", "PO:"),
    "phenotype": ("MP:", "EFO:", "OBA:", "WBPhenotype:", "PATO:"),
    "organism": ("NCBITaxon:",),
    "assay": ("OBI:", "EFO:"),
    "pathway_or_process": ("GO:",),
    "cellular_component": ("GO:",),
    "measured_outcome": ("EFO:", "OBA:", "MP:", "GO:", "PATO:", "OBI:"),
    "exposure": ("CHEBI:", "EFO:", "ECTO:"),
    "complex": ("GO:",),
    "gene_set": ("GO:",),
}

HANDBACK_LABELS = frozenset({
    "data-handback",
    "handback",
    "unsupported-format",
    "unsupported-repo",
    "data-reader",
})

CONCEPT_OR_ASSAY_KINDS = frozenset({
    "assay",
    "measured_outcome",
    "pathway_or_process",
    "cellular_component",
    "exposure",
    "complex",
    "gene_set",
})

ALLOWED_TARGET_KINDS: frozenset[str] = frozenset(TARGET_KINDS)

_TAXON_RE = re.compile(r"^NCBITaxon:[0-9]+$")
_PMCID_RE = re.compile(r"\b(PMC[0-9]{1,12})\b")
_FILE_EXT_RE = re.compile(r"(?:file_ext|extension)['\"`]?\s*[:=]\s*['\"`]?(\.[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*)")
_REPO_DOMAIN_RE = re.compile(
    r"(?:repo_domain|domain)['\"`]?\s*[:=]\s*['\"`]?([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+)"
)
_SAMPLE_URL_RE = re.compile(r"sample_url['\"`]?\s*[:=]\s*['\"`]?(https://[^\s'\"`]+)")
_URL_IN_LABEL_RE = re.compile(r"https?://|www\.", re.IGNORECASE)
_NOISY_CHARS_RE = re.compile(r"[<>`{}|\\]")
_CONTROL_PLACEHOLDERS = frozenset({"none", "null", "n/a", "na", "tbd", "tba", "unknown", "missing", "todo"})
_MD_ESCAPE_RE = re.compile(r"[<>@#]")
_MD_ESCAPE_MAP = {"<": "&lt;", ">": "&gt;", "@": "&#64;", "#": "&#35;"}
_GH_REF_RE = re.compile(r"\b(gh)-([0-9]+)\b", re.IGNORECASE)
_RAW_URL_SCHEME_RE = re.compile(r"\b(https?)://", re.IGNORECASE)
_WWW_HOST_RE = re.compile(r"\b(www)\.", re.IGNORECASE)
_WITHHELD_LEAK_TEXT = "[withheld: leak-shaped text]"


def _truncate_cell_text(text: str, max_chars: int = MAX_MD_CELL_CHARS) -> str:
    collapsed = " ".join(re.split(r"[\r\n]+", text)).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max(1, max_chars - 3)].rstrip() + "..."


def _escape_md_prose(text: str) -> str:
    single_line = re.sub(r"[\r\n]+", " ", text).strip()
    escaped = _MD_ESCAPE_RE.sub(lambda m: _MD_ESCAPE_MAP[m.group(0)], single_line)
    escaped = escaped.replace("[", "&#91;").replace("]", "&#93;")
    escaped = _GH_REF_RE.sub(r"\1&#45;\2", escaped)
    escaped = _RAW_URL_SCHEME_RE.sub(r"\1&#58;//", escaped)
    escaped = _WWW_HOST_RE.sub(r"\1&#46;", escaped)
    return escaped


def _escape_md_cell(text: str, *, max_chars: int = MAX_MD_CELL_CHARS) -> str:
    return _escape_md_prose(_truncate_cell_text(text, max_chars=max_chars)).replace("|", "&#124;").replace("`", "&#96;")


def _has_control_chars(text: str) -> bool:
    return any(
        ch not in "\n\r\t" and (ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) in _FORBIDDEN_CATEGORIES)
        for ch in text
    )


def _is_leak_shaped_text(
    text: str,
    *,
    matcher: Any,
    blocked_re: re.Pattern[str] | None,
    forbidden_tokens: tuple[str, ...],
) -> bool:
    if not text:
        return False
    # Screen raw, truncated, Markdown-escaped, and JSON-escaped forms (plus trailing table pipe)
    # so cell truncation or JSON escaping cannot turn clean text into a leak match.
    trunc = _truncate_cell_text(text)
    escaped = _escape_md_cell(text)
    json_escaped = json.dumps(text)
    candidates: list[str] = []
    for base in (text, trunc, escaped, json_escaped):
        for cand in (base, f"{base} |"):
            if cand and cand not in candidates:
                candidates.append(cand)
    for cand in candidates:
        if _EXPLICIT_SECRET_RE.search(cand):
            return True
        if matcher(cand, blocked_re) is not None:
            return True
        lower = cand.casefold()
        for tok in forbidden_tokens:
            if not tok:
                continue
            if "/" in tok or "\\" in tok:
                if tok.casefold() in lower:
                    return True
            elif re.search(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])", cand, flags=re.IGNORECASE):
                return True
    return False


class IntakeTriageError(RuntimeError):
    """Raised when triage inputs, SQLite tables, or GitHub API operations fail."""


def _read_regular_text(path: Path, what: str, *, max_bytes: int = MAX_JSON_INPUT_BYTES) -> str:
    name = path.name
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise IntakeTriageError(f"{what} not found: {name}") from exc
    except OSError as exc:
        raise IntakeTriageError(f"cannot stat {what} {name}: {type(exc).__name__}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise IntakeTriageError(f"{what} {name} must be a regular file, not a symlink or special file")
    if st.st_size > max_bytes:
        raise IntakeTriageError(f"{what} {name} exceeds {max_bytes} bytes")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise IntakeTriageError(f"cannot open {what} {name}: {type(exc).__name__}") from exc
    with os.fdopen(fd, "rb") as fh:
        fst = os.fstat(fh.fileno())
        if not stat.S_ISREG(fst.st_mode):
            raise IntakeTriageError(f"{what} {name} must be a regular file")
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise IntakeTriageError(f"{what} {name} exceeds {max_bytes} bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise IntakeTriageError(f"{what} {name} is not valid UTF-8: {exc}") from exc


def load_json_records(path: Path, *, what: str = "issues JSON") -> list[dict[str, Any]]:
    """Load a regular JSON file containing a list of dict records, failing loudly on invalid input."""
    text = _read_regular_text(path, what)
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise IntakeTriageError(f"invalid JSON in {path.name}: {exc}") from exc
    if not isinstance(raw, list):
        raise IntakeTriageError(f"{path.name} must contain a JSON list of objects")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise IntakeTriageError(f"{path.name}[{idx}] must be a JSON object")
        out.append(item)
    return out


def load_unresolved_candidates_from_sqlite(db_path: Path) -> list[dict[str, Any]]:
    """Read ranked `unresolved_term_candidates` from a regular `a4b_map.sqlite` file."""
    return _load_unresolved_candidates_from_sqlite(
        db_path,
        error_cls=IntakeTriageError,
        sqlite_mod=sqlite3,
    )


def _is_summary_issue(issue: dict[str, Any]) -> bool:
    body = str(issue.get("body") or "")
    title = str(issue.get("title") or "")
    raw_labels = issue.get("labels") or []
    labels = {
        str(lbl.get("name") or "").strip().lower()
        for lbl in raw_labels
        if isinstance(lbl, dict) and lbl.get("name")
    }
    return SUMMARY_LABEL in labels and (SUMMARY_MARKER in body or title.strip() == SUMMARY_TITLE)


def _is_term_proposal_issue(issue: dict[str, Any]) -> bool:
    title = str(issue.get("title") or "").strip().lower()
    body = str(issue.get("body") or "")
    raw_labels = issue.get("labels") or []
    labels = {
        str(lbl.get("name") or "").strip().lower()
        for lbl in raw_labels
        if isinstance(lbl, dict) and lbl.get("name")
    }
    return (
        "term-proposal" in labels
        or title.startswith("[term proposal]")
        or "<!-- a4b-term-proposal:v1" in body
    )


def _is_handback_issue(issue: dict[str, Any]) -> bool:
    title = str(issue.get("title") or "").lower()
    body = str(issue.get("body") or "")
    body_low = body.lower()
    raw_labels = issue.get("labels") or []
    labels = {
        str(lbl.get("name") or "").strip().lower()
        for lbl in raw_labels
        if isinstance(lbl, dict) and lbl.get("name")
    }
    if labels & HANDBACK_LABELS:
        return True
    if "unsupported_format_or_repo" in body_low or "needs_r_rds_converter" in body_low:
        return True
    if "no reader for this file" in body_low or "no reader for this file" in title:
        return True
    if "file_ext" in body_low and "repo_domain" in body_low:
        return True
    return False


def _parse_handback_issue(issue: dict[str, Any]) -> dict[str, Any]:
    title = str(issue.get("title") or "").strip()
    body = str(issue.get("body") or "")
    raw_user = issue.get("user")
    author = str(raw_user.get("login") or "").strip().lower() if isinstance(raw_user, dict) else ""
    labels = sorted(
        {
            str(lbl["name"]).strip().lower()
            for lbl in (issue.get("labels") or [])
            if isinstance(lbl, dict) and lbl.get("name")
        }
    )
    pmcid_m = _PMCID_RE.search(title) or _PMCID_RE.search(body)
    ext_m = _FILE_EXT_RE.search(body)
    dom_m = _REPO_DOMAIN_RE.search(body)
    url_m = _SAMPLE_URL_RE.search(body)
    return {
        "number": int(issue.get("number") or 0),
        "url": str(issue.get("html_url") or ""),
        "title": title,
        "author": author,
        "labels": labels,
        "pmcid": pmcid_m.group(1) if pmcid_m else None,
        "file_ext": ext_m.group(1) if ext_m else None,
        "repo_domain": dom_m.group(1) if dom_m else None,
        "sample_url": url_m.group(1) if url_m else None,
        "created_at": str(issue.get("created_at") or ""),
        "updated_at": str(issue.get("updated_at") or ""),
    }


def _parse_general_issue(issue: dict[str, Any]) -> dict[str, Any]:
    title = str(issue.get("title") or "").strip()
    body = str(issue.get("body") or "")
    raw_user = issue.get("user")
    author = str(raw_user.get("login") or "").strip().lower() if isinstance(raw_user, dict) else ""
    labels = sorted(
        {
            str(lbl["name"]).strip().lower()
            for lbl in (issue.get("labels") or [])
            if isinstance(lbl, dict) and lbl.get("name")
        }
    )
    label_set = set(labels)
    pmcid_m = _PMCID_RE.search(title) or _PMCID_RE.search(body)
    if "paper-concern" in label_set or title.lower().startswith("[paper concern]"):
        category = "paper-concern"
    elif label_set & {"bug", "format", "registry", "schema"} or any(
        tok in title.lower() for tok in ("format", "schema", "bug", "error", "registry")
    ):
        category = "format-or-bug"
    else:
        category = "support-or-other"
    return {
        "number": int(issue.get("number") or 0),
        "url": str(issue.get("html_url") or ""),
        "title": title,
        "author": author,
        "labels": labels,
        "category": category,
        "pmcid": pmcid_m.group(1) if pmcid_m else None,
        "created_at": str(issue.get("created_at") or ""),
        "updated_at": str(issue.get("updated_at") or ""),
    }


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _summarize_needs_owner_prs(
    prs: list[dict[str, Any]] | None,
    *,
    stale_pr_hours: float = DEFAULT_STALE_PR_HOURS,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    if not prs:
        return []
    if not math.isfinite(stale_pr_hours) or stale_pr_hours <= 0:
        raise IntakeTriageError(f"--stale-pr-hours must be finite and > 0, got {stale_pr_hours}")
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    out: list[dict[str, Any]] = []
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        if str(pr.get("state") or "open").lower() != "open":
            continue
        labels = sorted(
            {
                str(lbl["name"]).strip().lower()
                for lbl in (pr.get("labels") or [])
                if isinstance(lbl, dict) and lbl.get("name")
            }
        )
        if "needs-owner" not in labels:
            continue
        raw_user = pr.get("user")
        author = str(raw_user.get("login") or "").strip().lower() if isinstance(raw_user, dict) else ""
        updated_str = str(pr.get("updated_at") or pr.get("created_at") or "")
        updated_dt = _parse_iso_utc(updated_str)
        age_hours: float | None = None
        stale = False
        if updated_dt is not None:
            age_hours = round(max(0.0, (ref_now - updated_dt).total_seconds() / 3600.0), 1)
            stale = age_hours >= stale_pr_hours
        out.append({
            "number": int(pr.get("number") or 0),
            "url": str(pr.get("html_url") or ""),
            "title": str(pr.get("title") or "").strip(),
            "author": author,
            "labels": labels,
            "updated_at": updated_str,
            "age_hours": age_hours,
            "stale": stale,
        })
    out.sort(key=lambda r: (not r["stale"], -(r["age_hours"] if r["age_hours"] is not None else -1.0), r["number"]))
    return out


def _summarize_open_pr_backpressure(prs: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Aggregate open failing (`paper-gate-failed`), `backpressure`, and draft PR counts per contributor."""
    if not prs:
        return []
    by_author: dict[str, dict[str, Any]] = {}
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        if str(pr.get("state") or "open").lower() != "open":
            continue
        base = pr.get("base")
        if isinstance(base, dict) and base.get("ref") not in (None, "main"):
            continue
        raw_user = pr.get("user")
        if not isinstance(raw_user, dict):
            continue
        head = pr.get("head")
        head_ref = str(head.get("ref") or "") if isinstance(head, dict) else ""
        if raw_user.get("type") == "Bot" and head_ref.startswith("bot/batch-merge-"):
            continue
        author = str(raw_user.get("login") or "").strip().lower()
        if not author:
            continue
        num = pr.get("number")
        if isinstance(num, bool) or not isinstance(num, int) or num <= 0:
            continue
        labels = {
            str(lbl["name"]).strip().lower()
            for lbl in (pr.get("labels") or [])
            if isinstance(lbl, dict) and lbl.get("name")
        }
        is_draft = pr.get("draft") is True
        is_failed = FAILED_PR_LABEL in labels
        is_backpressure = BACKPRESSURE_PR_LABEL in labels
        if not (is_draft or is_failed or is_backpressure):
            continue
        row = by_author.setdefault(
            author,
            {
                "contributor": author,
                "failing_or_draft_prs": 0,
                "draft_prs": 0,
                "failed_prs": 0,
                "backpressure_prs": 0,
                "sample_prs": [],
            },
        )
        if is_draft:
            row["draft_prs"] += 1
        elif is_failed:
            row["failed_prs"] += 1
        if not is_draft and is_backpressure:
            row["backpressure_prs"] += 1
        if is_draft or is_failed:
            row["failing_or_draft_prs"] += 1
            row["sample_prs"].append(num)
    out: list[dict[str, Any]] = []
    for row in by_author.values():
        cnt = int(row["failing_or_draft_prs"])
        bp = int(row["backpressure_prs"])
        if cnt == 0 and bp == 0:
            continue
        row["sample_prs"] = sorted(set(row["sample_prs"]))[:10]
        row["at_cap"] = cnt >= MAX_OPEN_FAILING_OR_DRAFT_PRS
        row["approaching_cap"] = cnt >= 15
        out.append(row)
    out.sort(key=lambda r: (-r["failing_or_draft_prs"], -r["backpressure_prs"], r["contributor"]))
    return out


def _build_review_conflicts_digest(
    *,
    papers_path: Path | None,
    prs: list[dict[str, Any]] | None,
    now: datetime | None,
    conflict_window_days: int,
    has_leak: Any,
    record_leak: Any,
) -> dict[str, Any]:
    from a4b.reviews import (
        HIGH_CONFLICT_MIN_CHECKED_CLAIMS,
        HIGH_CONFLICT_MIN_RATE,
        HIGH_CONFLICT_MIN_REVIEWERS,
        ReviewError,
        review_conflicts_snapshot,
    )

    if conflict_window_days <= 0:
        raise IntakeTriageError(f"--conflict-window-days must be > 0, got {conflict_window_days}")

    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff_date = (ref_now.date() - timedelta(days=conflict_window_days)).isoformat()

    contributors_threshold: list[dict[str, Any]] = []
    recent_conflicted_claims: list[dict[str, Any]] = []
    total_conflicted_claims = 0
    total_resolved_conflicted_claims = 0
    contributors_evaluated = 0
    total_checked_claims = 0
    total_unresolved_contributor_conflicts = 0
    total_resolved_contributor_conflicts = 0

    if papers_path is not None:
        try:
            stale: list[dict[str, str]] = []
            snapshot = review_conflicts_snapshot(papers_path, stale_reviews=stale)
        except (ReviewError, OSError, ValueError) as exc:
            raise IntakeTriageError(f"failed computing review conflicts digest: {exc}") from exc

        contributors_evaluated = len(snapshot["contributors"])
        for idx, row in enumerate(snapshot["contributors"].values(), start=1):
            total_checked_claims += int(row["checked_claims"])
            total_unresolved_contributor_conflicts += int(row["conflicted_claims"])
            total_resolved_contributor_conflicts += int(row.get("resolved_conflicts", 0))
            if not (row["high_conflict_hold"] or row["approaching_conflict_hold"]):
                continue
            login = str(row["login"])
            if has_leak(login):
                record_leak("review_digest", idx, "contributor")
                continue
            contributors_threshold.append({
                "contributor": login,
                "checked_claims": int(row["checked_claims"]),
                "conflicted_claims": int(row["conflicted_claims"]),
                "resolved_conflicts": int(row.get("resolved_conflicts", 0)),
                "distinct_conflicting_reviewers": int(row.get("distinct_conflicting_reviewers", 0)),
                "conflicts_reviews_differ": int(row["conflicts_reviews_differ"]),
                "conflict_rate": float(row["conflict_rate"]),
                "status": "hold" if row["high_conflict_hold"] else "approaching",
            })
        contributors_threshold.sort(
            key=lambda r: (r["status"] != "hold", -r["conflict_rate"], -r["checked_claims"], r["contributor"].casefold())
        )

        all_conflicted = snapshot["conflicted_claims"]
        unresolved_conflicted = [c for c in all_conflicted if not c.get("resolved")]
        total_conflicted_claims = len(unresolved_conflicted)
        total_resolved_conflicted_claims = len(all_conflicted) - total_conflicted_claims
        for idx, claim in enumerate(unresolved_conflicted, start=1):
            reviewed_at = str(claim.get("reviewed_at") or "")
            if not reviewed_at or reviewed_at < cutoff_date:
                continue
            fields = (
                str(claim.get("paper_id") or ""),
                str(claim.get("claim_id") or ""),
                str(claim.get("contributor") or ""),
                str(claim.get("reviewer") or ""),
                reviewed_at,
            )
            if any(has_leak(val) for val in fields if val):
                record_leak("review_digest", idx, "conflicted_claim")
                continue
            recent_conflicted_claims.append({
                "paper_id": fields[0],
                "claim_id": fields[1],
                "contributor": fields[2],
                "reviewer": fields[3],
                "reviewed_at": reviewed_at,
                "current": bool(claim.get("current")),
                "resolved": False,
                "reviews_differ": bool(claim.get("reviews_differ")),
            })

    top_pr_contributors: list[dict[str, Any]] = []
    for row in _summarize_open_pr_backpressure(prs):
        if has_leak(row["contributor"]):
            for pr_num in row["sample_prs"]:
                record_leak("pr", int(pr_num), "author")
            continue
        top_pr_contributors.append(row)

    hold_rates = sorted(
        (round(float(r["conflict_rate"]), 4) for r in contributors_threshold if r["status"] == "hold"),
        reverse=True,
    )
    overall_rate = (
        round(total_unresolved_contributor_conflicts / total_checked_claims, 4)
        if total_checked_claims > 0
        else 0.0
    )

    return {
        "window_days": conflict_window_days,
        "thresholds": {
            "min_checked_claims": HIGH_CONFLICT_MIN_CHECKED_CLAIMS,
            "min_conflict_rate": HIGH_CONFLICT_MIN_RATE,
            "min_conflicting_reviewers": HIGH_CONFLICT_MIN_REVIEWERS,
            "max_open_failing_or_draft_prs": MAX_OPEN_FAILING_OR_DRAFT_PRS,
        },
        "total_conflicted_claims": total_conflicted_claims,
        "total_resolved_conflicted_claims": total_resolved_conflicted_claims,
        "aggregate_review_conflicts": {
            "contributors_evaluated": contributors_evaluated,
            "contributors_at_hold": sum(1 for r in contributors_threshold if r["status"] == "hold"),
            "contributors_approaching": sum(1 for r in contributors_threshold if r["status"] == "approaching"),
            "total_checked_claims": total_checked_claims,
            "total_unresolved_conflicted_claims": total_unresolved_contributor_conflicts,
            "total_resolved_conflicted_claims": total_resolved_contributor_conflicts,
            "overall_conflict_rate": overall_rate,
            "hold_conflict_rates": hold_rates,
        },
        "aggregate_pr_backpressure": {
            "contributors_with_failing_or_draft_or_backpressure": len(top_pr_contributors),
            "contributors_at_cap": sum(1 for r in top_pr_contributors if r["at_cap"]),
            "contributors_approaching_cap": sum(
                1 for r in top_pr_contributors if not r["at_cap"] and r["approaching_cap"]
            ),
            "total_failing_or_draft_prs": sum(int(r["failing_or_draft_prs"]) for r in top_pr_contributors),
            "total_draft_prs": sum(int(r["draft_prs"]) for r in top_pr_contributors),
            "total_failed_prs": sum(int(r["failed_prs"]) for r in top_pr_contributors),
            "total_backpressure_prs": sum(int(r["backpressure_prs"]) for r in top_pr_contributors),
        },
        "contributors_at_or_approaching_threshold": contributors_threshold,
        "recent_conflicted_claims": recent_conflicted_claims,
        "top_open_failing_or_draft_pr_contributors": top_pr_contributors,
    }


def _normalized_registry_matches(
    reg: Registry,
    kind: str,
    label: str,
    taxon: str | None,
    *,
    candidate_curie: str | None = None,
) -> list[dict[str, Any]]:
    if _has_control_chars(label) or (candidate_curie and _has_control_chars(candidate_curie)):
        return []
    norm_q = normalize_term_label(label)
    if not norm_q:
        return []
    if kind == "organism":
        hits = reg.lookup_taxon(norm_q, limit=25, emit_notices=False)
        return [
            h
            for h in hits
            if h and any(normalize_term_label(str(n)) == norm_q for n in (h["id"], h["name"], *h.get("synonyms", [])))
        ]
    reg_type = REGISTRY_TYPE_BY_KIND.get(kind)
    if not reg_type:
        return []
    if hasattr(reg, "term_types") and reg_type not in reg.term_types():
        return []
    def _taxon_matches(rec: dict[str, Any]) -> bool:
        return kind not in GENE_KINDS or not taxon or not rec.get("taxon") or rec.get("taxon") == taxon

    if candidate_curie:
        rec = reg.get(candidate_curie)
        if rec is not None and not rec.get("obsolete") and rec.get("type") == reg_type:
            if _taxon_matches(rec):
                names = [rec["id"], rec["name"], *rec.get("synonyms", [])]
                if any(normalize_term_label(str(n)) == norm_q for n in names):
                    return [rec]
    exact = [h for h in _exact_registry_matches(reg, kind, label, taxon) if _taxon_matches(h)]
    if exact:
        return exact
    queries = [label.strip()]
    if norm_q != label.strip().casefold():
        queries.append(norm_q)
    hyphenated = "-".join(norm_q.split())
    if hyphenated and hyphenated not in queries:
        queries.append(hyphenated)
    joined = "".join(norm_q.split())
    if joined and joined not in queries:
        queries.append(joined)
    hits: list[dict[str, Any]] = []
    with redirect_stderr(io.StringIO()):
        for q in queries:
            if q:
                hits.extend(reg.lookup(q, taxon=taxon if kind in GENE_KINDS else None, limit=25, kind=reg_type))
    matched: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for h in hits:
        if not h or h["id"] in seen_ids or h.get("obsolete") or not _taxon_matches(h):
            continue
        if kind == "phenotype" and not re.fullmatch(r"(?:MP|EFO|OBA|WBPhenotype):[0-9]{7}", str(h.get("id", ""))):
            continue
        names = [h["id"], h["name"], *h.get("synonyms", [])]
        if any(normalize_term_label(str(n)) == norm_q for n in names):
            seen_ids.add(h["id"])
            matched.append(h)
    return matched


def _check_already_resolved(
    reg: Registry,
    *,
    kind: str,
    label: str,
    candidate_curie: str | None,
    taxon: str | None,
    proposal_types: set[str],
) -> tuple[bool, str | None]:
    if kind not in ALLOWED_TARGET_KINDS:
        return False, None
    if _has_control_chars(label) or (candidate_curie and _has_control_chars(candidate_curie)):
        return False, None
    if "species_gene_table" in proposal_types or (kind == "organism" and candidate_curie and _TAXON_RE.fullmatch(candidate_curie)):
        target_taxon = taxon or (candidate_curie if candidate_curie and _TAXON_RE.fullmatch(candidate_curie) else None)
        if target_taxon and reg.has_gene_table(target_taxon):
            return True, f"already-resolved / ready to close ({target_taxon} gene table present)"

    if kind in GENE_KINDS:
        if "protein_family_or_group" in proposal_types:
            return False, None
        if len(label.strip()) <= 4 or len(_ambiguous_gene_matches(reg, label, taxon)) > 1:
            return False, None

    matches = _normalized_registry_matches(reg, kind, label, taxon, candidate_curie=candidate_curie)
    if matches:
        best = matches[0]
        return True, f"already-resolved / ready to close (label resolves to {best['id']} {best['name']!r})"

    if candidate_curie and "synonym_or_alias_for_existing_id" not in proposal_types:
        expected_type = REGISTRY_TYPE_BY_KIND.get(kind)
        allowed_prefixes = VALID_CURIE_PREFIXES_BY_KIND.get(kind)
        rec = reg.get(candidate_curie)
        if (
            rec is not None
            and not rec.get("obsolete")
            and expected_type is not None
            and rec.get("type") == expected_type
            and (
                kind in GENE_KINDS
                or (allowed_prefixes is not None and candidate_curie.startswith(allowed_prefixes))
            )
            and (kind not in GENE_KINDS or not taxon or not rec.get("taxon") or rec.get("taxon") == taxon)
        ):
            return True, f"already-resolved / ready to close (CURIE {candidate_curie} already in registry as {rec['name']!r})"
    return False, None


def _is_noisy_label(label: str) -> bool:
    clean = label.strip()
    if len(clean) <= 1 or len(clean) > 80:
        return True
    if len(clean.split()) > 12:
        return True
    if clean.casefold() in _CONTROL_PLACEHOLDERS:
        return True
    if _URL_IN_LABEL_RE.search(clean) or _NOISY_CHARS_RE.search(clean):
        return True
    if not any(ch.isalnum() for ch in clean):
        return True
    return False


def _validate_clean_curie_for_kind(
    curie: str,
    kind: str,
    *,
    taxon: str | None,
    reg: Registry,
) -> tuple[bool, str]:
    if kind not in ALLOWED_TARGET_KINDS:
        return False, f"unsupported target kind {kind!r}; expected one of {', '.join(TARGET_KINDS)}"
    if curie.startswith("FPLX:"):
        return False, "FPLX protein-family representation requires owner review"
    if kind in GENE_KINDS:
        if not any(pat.fullmatch(curie) for pat in GENE_CURIE_PATTERNS):
            rec = reg.get(curie)
            if rec is None or rec.get("type") != "gene":
                return False, f"CURIE {curie!r} is not a recognized gene ID for kind {kind!r}"
        if not taxon or not _TAXON_RE.fullmatch(taxon):
            return False, f"gene-family kind {kind!r} with CURIE {curie!r} requires NCBITaxon:<digits>"
        return True, "valid gene CURIE with taxon"
    if not any(pat.fullmatch(curie) for pat in EXTRA_ONTOLOGY_CURIE_PATTERNS):
        return False, f"CURIE {curie!r} does not match an allowed ontology CURIE pattern"
    allowed_prefixes = VALID_CURIE_PREFIXES_BY_KIND.get(kind)
    if not allowed_prefixes:
        return False, f"no ontology CURIE prefix mapping configured for kind {kind!r}"
    if not curie.startswith(allowed_prefixes):
        return False, f"CURIE {curie!r} prefix does not match expected target for kind {kind!r} ({', '.join(allowed_prefixes)})"
    return True, "valid ontology CURIE"


def _classify_unified_candidate(
    *,
    reg: Registry,
    kind: str,
    canonical_label: str,
    sample_label: str,
    proposal_types: set[str],
    candidate_curies: set[str],
    taxon: str | None,
    effective_paper_count: int,
    suggested_action: str,
    major_model_taxa: frozenset[str],
) -> tuple[str, str, str, dict[str, Any] | None]:
    """Return (bucket_type, disposition, reason, optional_curated_synonym_patch).

    bucket_type is one of: 'already_resolved', 'clean_ontology', 'needs_review'.
    """
    if kind == "other":
        return "needs_review", "reject_other_kind", "kind 'other' is paper-scoped and excluded from catalogue", None
    if kind not in ALLOWED_TARGET_KINDS:
        return (
            "needs_review",
            "unsupported_target_kind",
            f"unsupported target kind {kind!r}; expected one of {', '.join(TARGET_KINDS)}",
            None,
        )
    if is_blocklisted_label(sample_label) or is_blocklisted_label(canonical_label):
        return "needs_review", "reject_blocklist", "matches generic comparator/experimental blocklist", None
    if len(candidate_curies) > 1:
        return (
            "needs_review",
            "conflicting_candidate_curies",
            f"conflicting candidate CURIEs proposed: {', '.join(sorted(candidate_curies))}",
            None,
        )
    candidate_curie = next(iter(candidate_curies)) if candidate_curies else None

    if kind in GENE_KINDS and "species_gene_table" not in proposal_types:
        if "protein_family_or_group" in proposal_types:
            return "needs_review", "protein_family_review", "requires owner review for FPLX:/protein-family representation", None
        if len(sample_label.strip()) <= 4:
            return (
                "needs_review",
                "paralog_or_short_gene_ambiguity",
                f"short {kind} symbol {sample_label!r} (<= 4 chars) cannot be auto-mapped to a single gene",
                None,
            )
        multi_hits = _ambiguous_gene_matches(reg, sample_label, taxon)
        if len(multi_hits) > 1:
            return (
                "needs_review",
                "paralog_or_short_gene_ambiguity",
                f"ambiguous {kind} symbol matching {len(multi_hits)} registry genes",
                None,
            )

    resolved, resolved_reason = _check_already_resolved(
        reg,
        kind=kind,
        label=sample_label,
        candidate_curie=candidate_curie,
        taxon=taxon,
        proposal_types=proposal_types,
    )
    if resolved and resolved_reason:
        return "already_resolved", "already_resolved_in_registry", resolved_reason, None

    if "species_gene_table" in proposal_types or (kind == "organism" and candidate_curie and _TAXON_RE.fullmatch(candidate_curie)):
        target_taxon = taxon or (candidate_curie if candidate_curie and _TAXON_RE.fullmatch(candidate_curie) else None)
        if not target_taxon:
            hits = reg.lookup_taxon(sample_label, limit=5, emit_notices=False)
            for h in hits:
                if h and (
                    h["name"].casefold() == sample_label.casefold()
                    or any(str(s).casefold() == sample_label.casefold() for s in h.get("synonyms", []))
                ):
                    target_taxon = h["id"]
                    break
        if target_taxon and reg.has_gene_table(target_taxon):
            return "already_resolved", "already_resolved_in_registry", f"{target_taxon} already has a gene table", None
        threshold = species_rebuild_threshold(target_taxon, major_model_taxa=major_model_taxa)
        is_major = bool(target_taxon and target_taxon in major_model_taxa)
        if target_taxon and effective_paper_count >= threshold:
            return (
                "clean_ontology",
                "species_rebuild_ready",
                f"meets species rebuild threshold ({effective_paper_count} >= {threshold} papers; major_model={is_major})",
                None,
            )
        return (
            "needs_review",
            "species_below_threshold",
            f"below species rebuild threshold ({effective_paper_count} < {threshold} papers; major_model={is_major})",
            None,
        )

    if candidate_curie:
        v1_rec = reg.v1_term(candidate_curie) if hasattr(reg, "v1_term") else reg._db_get(candidate_curie, taxa=False)
        expected_type = REGISTRY_TYPE_BY_KIND.get(kind)
        if "synonym_or_alias_for_existing_id" in proposal_types or v1_rec is not None:
            if v1_rec is not None and expected_type is not None and v1_rec.get("type") == expected_type:
                clean_syn = sample_label.strip()
                if (
                    any(c in sample_label for c in "\n\r\t")
                    or not clean_syn
                    or len(clean_syn) <= 4
                    or _is_noisy_label(clean_syn)
                    or _normalize_synonym_guard(clean_syn) in CURATED_SYNONYM_BLOCKLIST
                ):
                    return (
                        "needs_review",
                        "invalid_or_noisy_synonym",
                        "synonym label must be a clean non-blocklisted single-line string > 4 chars for curated_synonyms.yaml",
                        None,
                    )
                patch = {
                    "id": candidate_curie,
                    "type": v1_rec["type"],
                    "add_synonyms": [clean_syn],
                }
                return (
                    "clean_ontology",
                    "curated_synonym_ready",
                    f"shape/v1-target checked against {candidate_curie} ({v1_rec['name']}) for curated_synonyms.yaml; manual semantic and name-collision verification needed",
                    patch,
                )
            if v1_rec is None and reg.get(candidate_curie) is not None:
                return (
                    "needs_review",
                    "seed_only_or_non_v1_target",
                    f"candidate {candidate_curie} is seed-only, taxon, or label-conflicted (absent from v1 terms)",
                    None,
                )
            if "synonym_or_alias_for_existing_id" in proposal_types:
                return (
                    "needs_review",
                    "invalid_candidate_curie",
                    f"candidate {candidate_curie} missing or type-mismatched in Registry",
                    None,
                )

        if _is_noisy_label(sample_label):
            return (
                "needs_review",
                "noisy_or_unnormalized_string",
                f"surface label {sample_label!r} looks noisy or overly long and needs normalization review",
                None,
            )
        curie_ok, curie_why = _validate_clean_curie_for_kind(candidate_curie, kind, taxon=taxon, reg=reg)
        if curie_ok:
            return (
                "clean_ontology",
                "ontology_addition_ready",
                f"{curie_why}: {candidate_curie} — CURIE syntax/prefix valid; manual ontology verification needed",
                None,
            )
        return "needs_review", "invalid_or_mismatched_curie", curie_why, None

    if _is_noisy_label(sample_label):
        return (
            "needs_review",
            "noisy_or_unnormalized_string",
            "surface label is short, noisy, or placeholder-like; needs normalization review",
            None,
        )
    if kind == "assay" or suggested_action == "assay_synonym_review":
        return (
            "needs_review",
            "free_form_or_custom_assay",
            "free-form or custom assay without a candidate OBI/EFO CURIE",
            None,
        )
    if kind in CONCEPT_OR_ASSAY_KINDS or suggested_action in ("free_text_curation_review", "seed_term_or_alias_review"):
        return (
            "needs_review",
            "free_form_or_concept_review",
            "free-form concept/process/outcome needing ontology target or normalization review",
            None,
        )
    return (
        "needs_review",
        "missing_curie_unmapped",
        "no candidate CURIE proposed; needs ontology lookup before registry addition",
        None,
    )


def triage_intake(
    *,
    issues: list[dict[str, Any]],
    map_candidates: list[dict[str, Any]] | None = None,
    prs: list[dict[str, Any]] | None = None,
    reg: Registry | None = None,
    repo_root: Path | None = None,
    papers_root: Path | None = None,
    repo: str | None = None,
    major_model_taxa: frozenset[str] = MAJOR_MODEL_ORGANISM_TAXA,
    stale_pr_hours: float = DEFAULT_STALE_PR_HOURS,
    conflict_window_days: int = DEFAULT_CONFLICT_WINDOW_DAYS,
    now: datetime | None = None,
    run_url: str | None = None,
) -> dict[str, Any]:
    """Classify open GitHub issues, combine with `a4b_map.sqlite` candidates, and rank intake queues."""
    root = repo_root
    if root is None:
        try:
            root = find_repo_root()
        except FileNotFoundError:
            root = None
    own_reg = reg is None
    active_reg = reg if reg is not None else Registry.load(repo_root=root)
    if papers_root is not None:
        if not papers_root.is_dir():
            raise IntakeTriageError(f"papers directory not found: {papers_root}")
        resolved_papers_root: Path | None = papers_root
    elif root is not None and (root / "papers").is_dir():
        resolved_papers_root = root / "papers"
    else:
        resolved_papers_root = None
    merged_pmcids = _merged_pmcids(resolved_papers_root)
    leak_root = root if (root is not None and (root / "scripts" / "check_path_leaks.py").is_file()) else None
    matcher, blocked_re = _load_leak_guard(leak_root)
    forbidden_tokens = _runtime_forbidden_tokens()

    def _has_leak(text: str | None) -> bool:
        return bool(text) and (
            _has_control_chars(str(text))
            or _is_leak_shaped_text(
                str(text),
                matcher=matcher,
                blocked_re=blocked_re,
                forbidden_tokens=forbidden_tokens,
            )
        )

    excluded_leak_records: dict[tuple[str, int], dict[str, Any]] = {}

    def _record_leak(kind_label: str, number: int, field: str) -> None:
        key = (kind_label, number)
        rec = excluded_leak_records.get(key)
        if rec is None:
            rec = {"kind": kind_label, "number": number, "fields": set()}
            excluded_leak_records[key] = rec
        rec["fields"].add(field)

    def _sanitize_issue_dict(kind_label: str, number: int, row: dict[str, Any], *, text_fields: tuple[str, ...]) -> dict[str, Any]:
        cleaned = dict(row)
        for field in text_fields:
            val = cleaned.get(field)
            if isinstance(val, str) and _has_leak(val):
                _record_leak(kind_label, number, field)
                cleaned[field] = _WITHHELD_LEAK_TEXT if field == "title" else (None if field in ("sample_url", "file_ext", "repo_domain", "pmcid") else "")
        if "labels" in cleaned and isinstance(cleaned["labels"], list):
            safe_labels: list[str] = []
            for lbl in cleaned["labels"]:
                s = str(lbl)
                if _has_leak(s) or _has_leak(", ".join([*safe_labels, s])):
                    _record_leak(kind_label, number, "labels")
                else:
                    safe_labels.append(s)
            cleaned["labels"] = safe_labels
        return cleaned

    try:
        grouped: dict[tuple[str, str], dict[str, Any]] = {}

        def _ensure(kind: str, canonical_label: str, sample_label: str) -> dict[str, Any]:
            # Group gene/protein/rna under their shared registry type so cross-kind collisions are caught.
            group_kind = REGISTRY_TYPE_BY_KIND.get(kind, kind)
            k = (group_kind, canonical_label)
            if k not in grouped:
                grouped[k] = {
                    "kind": kind,
                    "canonical_label": canonical_label,
                    "sample_label": sample_label,
                    "issue_numbers": set(),
                    "issue_urls": set(),
                    "issue_pmcids": set(),
                    "merged_issue_pmcids": set(),
                    "unmerged_issue_actors": set(),
                    "proposal_types": set(),
                    "candidate_curies": set(),
                    "official_uris": set(),
                    "taxa": set(),
                    "map_paper_count": 0,
                    "occurrence_count": 0,
                    "suggested_action": "",
                    "from_issue": False,
                    "from_map": False,
                    "map_indices": set(),
                }
            return grouped[k]

        open_issues_total = 0
        term_proposal_issue_count = 0
        already_resolved_issues: list[dict[str, Any]] = []
        data_reader_handbacks: list[dict[str, Any]] = []
        format_and_bug_issues: list[dict[str, Any]] = []
        excluded_overflow_items: list[dict[str, Any]] = []

        for raw_issue in issues:
            if not isinstance(raw_issue, dict) or "pull_request" in raw_issue:
                continue
            if str(raw_issue.get("state") or "open").lower() != "open":
                continue
            if _is_summary_issue(raw_issue):
                continue
            open_issues_total += 1

            if _is_term_proposal_issue(raw_issue):
                term_proposal_issue_count += 1
                parsed = parse_issue_metadata(raw_issue)
                num = int(parsed.get("number") or 0)
                url = str(parsed.get("url") or "")
                if _has_leak(url):
                    _record_leak("issue", num, "url")
                    url = ""
                author = str(parsed.get("author") or "").strip().lower()
                if _has_leak(author):
                    _record_leak("issue", num, "author")
                    author = ""
                iss_title = str(parsed.get("title") or "").strip()
                if _has_leak(iss_title):
                    _record_leak("issue", num, "title")
                    iss_title = _WITHHELD_LEAK_TEXT
                iss_pmcids = set(parsed.get("pmcids") or ())
                raw_items = parsed.get("items") or []
                if not raw_items:
                    gi = _sanitize_issue_dict(
                        "issue",
                        num,
                        _parse_general_issue(raw_issue),
                        text_fields=("title", "url", "author", "pmcid", "created_at", "updated_at"),
                    )
                    gi["category"] = "format-or-bug"
                    format_and_bug_issues.append(gi)
                    continue

                overflow_count = max(0, len(raw_items) - MAX_PROPOSALS_PER_ISSUE)
                if overflow_count > 0:
                    excluded_overflow_items.append({
                        "issue_number": num,
                        "total_items": len(raw_items),
                        "kept_items": MAX_PROPOSALS_PER_ISSUE,
                        "excluded_count": overflow_count,
                    })
                items = raw_items[:MAX_PROPOSALS_PER_ISSUE]

                resolved_items_for_issue: list[dict[str, Any]] = []
                unresolved_items_for_issue: list[tuple[dict[str, Any], str, str, str, set[str], str | None, str | None]] = []
                issue_had_leak_item = False

                for item in items:
                    if not isinstance(item, dict):
                        continue
                    kind = str(item.get("target_kind") or item.get("kind") or "").strip()
                    label = str(item.get("surface_label") or item.get("label") or "").strip()
                    if not kind or not label:
                        continue
                    canon = normalize_term_label(label)
                    if not canon:
                        continue
                    ptype = str(item.get("proposal_type") or "").strip()
                    ptypes = {ptype} if ptype in PROPOSAL_TYPES else set()
                    raw_curie = item.get("candidate_curie")
                    curie = (
                        raw_curie.strip()
                        if isinstance(raw_curie, str) and raw_curie.strip() and raw_curie.strip().upper() != "NONE"
                        else None
                    )
                    raw_taxon = item.get("taxon")
                    taxon = raw_taxon.strip() if isinstance(raw_taxon, str) and _TAXON_RE.fullmatch(raw_taxon.strip()) else None
                    uri_val = item.get("official_uri")
                    uri_str = uri_val.strip() if isinstance(uri_val, str) else None
                    if any(_has_leak(val) for val in (kind, label, canon, curie, uri_str, str(item.get("pmcid") or ""))):
                        _record_leak("issue", num, "term_item")
                        issue_had_leak_item = True
                        continue
                    try:
                        dedup_key, curie_key, _ = compute_dedup_keys(kind, label, curie)
                    except TermProposalError:
                        _record_leak("issue", num, "term_item")
                        issue_had_leak_item = True
                        continue
                    if _has_leak(dedup_key) or _has_leak(curie_key):
                        _record_leak("issue", num, "term_item")
                        issue_had_leak_item = True
                        continue

                    try:
                        is_res, res_why = _check_already_resolved(
                            active_reg,
                            kind=kind,
                            label=label,
                            candidate_curie=curie,
                            taxon=taxon,
                            proposal_types=ptypes,
                        )
                    except sqlite3.Error:
                        _record_leak("issue", num, "sqlite_lookup_error")
                        issue_had_leak_item = True
                        continue
                    if is_res:
                        resolved_items_for_issue.append({
                            "kind": kind,
                            "surface_label": label,
                            "candidate_curie": curie,
                            "taxon": taxon,
                            "dedup_key": dedup_key,
                            "curie_key": curie_key,
                            "reason": res_why or "already-resolved / ready to close",
                        })
                    else:
                        unresolved_items_for_issue.append((item, kind, canon, label, ptypes, curie, taxon))

                if resolved_items_for_issue and not unresolved_items_for_issue and overflow_count == 0 and not issue_had_leak_item:
                    res_text = "; ".join(
                        f"{m['dedup_key']}: {m['reason']}" for m in resolved_items_for_issue
                    )
                    if _has_leak(res_text):
                        _record_leak("issue", num, "term_item")
                        issue_had_leak_item = True
                    else:
                        already_resolved_issues.append({
                            "number": num,
                            "url": url,
                            "title": iss_title,
                            "author": author,
                            "status": "already-resolved / ready to close",
                            "resolved_items": resolved_items_for_issue,
                        })
                        continue

                if not resolved_items_for_issue and not unresolved_items_for_issue:
                    if not issue_had_leak_item:
                        gi = _sanitize_issue_dict(
                            "issue",
                            num,
                            _parse_general_issue(raw_issue),
                            text_fields=("title", "url", "author", "pmcid", "created_at", "updated_at"),
                        )
                        gi["category"] = "format-or-bug"
                        format_and_bug_issues.append(gi)
                    continue

                for item, kind, canon, label, ptypes, curie, taxon in unresolved_items_for_issue:
                    bucket = _ensure(kind, canon, label)
                    bucket["from_issue"] = True
                    if num:
                        bucket["issue_numbers"].add(num)
                    if url:
                        bucket["issue_urls"].add(url)
                    item_pmcid = str(item.get("pmcid") or "").strip()
                    row_pmcids = set(iss_pmcids) or ({item_pmcid} if item_pmcid else set())
                    bucket["issue_pmcids"].update(row_pmcids)
                    row_merged = {p for p in row_pmcids if p in merged_pmcids}
                    bucket["merged_issue_pmcids"].update(row_merged)
                    if not row_merged or (row_pmcids - merged_pmcids):
                        actor = author or (f"issue:{num}" if num else f"issue:{len(bucket['unmerged_issue_actors']) + 1}")
                        bucket["unmerged_issue_actors"].add(actor)
                    bucket["proposal_types"].update(ptypes)
                    if curie:
                        bucket["candidate_curies"].add(curie)
                    uri = item.get("official_uri")
                    if isinstance(uri, str) and uri.strip() and uri.strip() != "_No response_":
                        try:
                            clean_uri = validate_official_uri(uri)
                        except TermProposalError:
                            clean_uri = None
                        if clean_uri:
                            bucket["official_uris"].add(clean_uri)
                    if taxon:
                        bucket["taxa"].add(taxon)
                continue

            if _is_handback_issue(raw_issue):
                hb = _parse_handback_issue(raw_issue)
                data_reader_handbacks.append(
                    _sanitize_issue_dict(
                        "issue",
                        hb["number"],
                        hb,
                        text_fields=("title", "url", "author", "pmcid", "file_ext", "repo_domain", "sample_url", "created_at", "updated_at"),
                    )
                )
            else:
                gi = _parse_general_issue(raw_issue)
                format_and_bug_issues.append(
                    _sanitize_issue_dict(
                        "issue",
                        gi["number"],
                        gi,
                        text_fields=("title", "url", "author", "pmcid", "created_at", "updated_at"),
                    )
                )

        map_candidates_loaded = 0
        map_candidates_already_resolved = 0
        for mc_idx, mc in enumerate(map_candidates or [], start=1):
            kind = str(mc.get("kind") or "").strip()
            sample = str(mc.get("sample_label") or mc.get("canonical_label") or "").strip()
            raw_canon = str(mc.get("canonical_label") or sample)
            if _has_leak(kind) or _has_leak(sample) or _has_leak(raw_canon) or _has_leak(str(mc.get("suggested_action") or "")):
                _record_leak("map_candidate", mc_idx, "map_candidate")
                continue
            canon = normalize_term_label(raw_canon)
            if not kind or not canon:
                continue
            if _has_leak(canon):
                _record_leak("map_candidate", mc_idx, "map_candidate")
                continue
            try:
                mc_dedup, _, _ = compute_dedup_keys(kind, sample or canon, None)
            except TermProposalError:
                _record_leak("map_candidate", mc_idx, "dedup_key")
                continue
            if _has_leak(mc_dedup):
                _record_leak("map_candidate", mc_idx, "dedup_key")
                continue
            map_candidates_loaded += 1
            bucket = _ensure(kind, canon, sample or canon)
            bucket["from_map"] = True
            bucket["map_indices"].add(mc_idx)
            bucket["map_paper_count"] = max(bucket["map_paper_count"], int(mc.get("paper_count") or 0))
            bucket["occurrence_count"] = max(bucket["occurrence_count"], int(mc.get("occurrence_count") or 0))
            if mc.get("suggested_action"):
                bucket["suggested_action"] = str(mc["suggested_action"])

        pending_clean: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
        clean_ontology_additions: list[dict[str, Any]] = []
        needs_human_review: list[dict[str, Any]] = []
        patch_by_id: dict[str, dict[str, Any]] = {}
        row_sources_by_id: dict[int, tuple[set[int], set[int]]] = {}

        existing_curated_claims: dict[tuple[str, str], str] = {}
        if hasattr(active_reg, "curated_synonyms"):
            for existing_tid, existing_entry in active_reg.curated_synonyms().items():
                etype = str(existing_entry.get("type") or "")
                for esyn in existing_entry.get("add_synonyms") or ():
                    existing_curated_claims[(etype, str(esyn).casefold())] = existing_tid

        for bucket in grouped.values():
            issue_count = len(bucket["issue_numbers"])
            issue_pmcids = sorted(bucket["issue_pmcids"])
            if bucket["map_paper_count"] > 0:
                effective_paper_count = bucket["map_paper_count"] + len(bucket["unmerged_issue_actors"])
                effective_claim_count = bucket["occurrence_count"] + len(bucket["unmerged_issue_actors"])
            else:
                effective_paper_count = len(bucket["merged_issue_pmcids"]) + len(bucket["unmerged_issue_actors"])
                effective_claim_count = max(issue_count, len(issue_pmcids))

            taxon = sorted(bucket["taxa"])[0] if bucket["taxa"] else None
            try:
                bucket_type, disposition, reason, patch = _classify_unified_candidate(
                    reg=active_reg,
                    kind=bucket["kind"],
                    canonical_label=bucket["canonical_label"],
                    sample_label=bucket["sample_label"],
                    proposal_types=bucket["proposal_types"],
                    candidate_curies=bucket["candidate_curies"],
                    taxon=taxon,
                    effective_paper_count=effective_paper_count,
                    suggested_action=bucket["suggested_action"],
                    major_model_taxa=major_model_taxa,
                )
            except sqlite3.Error:
                for n in bucket["issue_numbers"]:
                    _record_leak("issue", n, "sqlite_lookup_error")
                for m_idx in bucket["map_indices"]:
                    _record_leak("map_candidate", m_idx, "sqlite_lookup_error")
                continue

            if bucket_type == "already_resolved":
                if bucket["from_map"] and not bucket["from_issue"]:
                    map_candidates_already_resolved += 1
                continue

            def _record_bucket_leak(field: str) -> None:
                for n in bucket["issue_numbers"]:
                    _record_leak("issue", n, field)
                for m_idx in bucket["map_indices"]:
                    _record_leak("map_candidate", m_idx, field)

            if _has_leak(reason):
                _record_bucket_leak("term_item")
                reason = "contributor-supplied term details withheld (leak-shaped text)"
            if bucket["candidate_curies"] and _has_leak(", ".join(sorted(bucket["candidate_curies"]))):
                _record_bucket_leak("term_item")
                bucket["candidate_curies"] = set()
                patch = None

            first_curie = sorted(bucket["candidate_curies"])[0] if len(bucket["candidate_curies"]) == 1 else None
            try:
                dedup_key, curie_key, _ = compute_dedup_keys(bucket["kind"], bucket["sample_label"], first_curie)
            except TermProposalError:
                _record_bucket_leak("dedup_key")
                continue
            if any(
                _has_leak(v)
                for v in (
                    bucket["kind"],
                    bucket["canonical_label"],
                    bucket["sample_label"],
                    dedup_key,
                    curie_key,
                    bucket["suggested_action"],
                    ", ".join(sorted(bucket["taxa"])),
                    ", ".join(sorted(bucket["official_uris"])),
                )
                if v
            ):
                _record_bucket_leak("row")
                continue
            sources = (
                "issue+map_sqlite"
                if (bucket["from_issue"] and bucket["from_map"])
                else ("issue" if bucket["from_issue"] else "map_sqlite")
            )
            row = {
                "kind": bucket["kind"],
                "canonical_label": bucket["canonical_label"],
                "sample_label": bucket["sample_label"],
                "dedup_key": dedup_key,
                "curie_key": curie_key,
                "sources": sources,
                "effective_paper_count": effective_paper_count,
                "effective_claim_count": effective_claim_count,
                "map_paper_count": bucket["map_paper_count"],
                "occurrence_count": bucket["occurrence_count"],
                "issue_count": issue_count,
                "issue_numbers": sorted(bucket["issue_numbers"]),
                "issue_urls": sorted(bucket["issue_urls"]),
                "issue_pmcids": issue_pmcids,
                "proposal_types": sorted(bucket["proposal_types"]),
                "candidate_curies": sorted(bucket["candidate_curies"]),
                "official_uris": sorted(bucket["official_uris"]),
                "taxa": sorted(bucket["taxa"]),
                "suggested_action": bucket["suggested_action"],
                "disposition": disposition,
                "reason": reason,
            }
            row_sources_by_id[id(row)] = (set(bucket["issue_numbers"]), set(bucket["map_indices"]))
            if bucket_type == "clean_ontology":
                pending_clean.append((row, patch))
            else:
                needs_human_review.append(row)

        syn_claims: dict[tuple[str, str], set[str]] = {k: {v} for k, v in existing_curated_claims.items()}
        for _, patch in pending_clean:
            if patch is None:
                continue
            tid = patch["id"]
            ptype = patch["type"]
            for syn in patch["add_synonyms"]:
                syn_claims.setdefault((ptype, syn.casefold()), set()).add(tid)

        for row, patch in pending_clean:
            if patch is not None:
                tid = patch["id"]
                ptype = patch["type"]
                conflicts = [
                    (syn, sorted(syn_claims[(ptype, syn.casefold())]))
                    for syn in patch["add_synonyms"]
                    if len(syn_claims.get((ptype, syn.casefold()), set())) > 1
                ]
                if conflicts:
                    syn_label, tids = conflicts[0]
                    row["disposition"] = "conflicting_curated_synonym"
                    row["reason"] = (
                        f"colliding curated synonym {syn_label!r} for registry type {ptype!r} "
                        f"across multiple target IDs ({', '.join(tids)})"
                    )
                    needs_human_review.append(row)
                    continue
                existing_patch = patch_by_id.setdefault(
                    tid,
                    {"id": tid, "type": ptype, "add_synonyms": []},
                )
                for syn in patch["add_synonyms"]:
                    if syn.casefold() not in {s.casefold() for s in existing_patch["add_synonyms"]}:
                        existing_patch["add_synonyms"].append(syn)
            clean_ontology_additions.append(row)

        sort_key = lambda r: (
            -r["effective_paper_count"],
            -r["effective_claim_count"],
            -r["issue_count"],
            r["kind"],
            r["canonical_label"],
        )
        clean_ontology_additions.sort(key=sort_key)
        needs_human_review.sort(key=sort_key)
        for idx, row in enumerate(clean_ontology_additions, start=1):
            row["rank"] = idx
        for idx, row in enumerate(needs_human_review, start=1):
            row["rank"] = idx

        already_resolved_issues.sort(key=lambda r: r["number"])
        data_reader_handbacks.sort(key=lambda r: r["number"])
        format_and_bug_issues.sort(key=lambda r: r["number"])
        needs_owner_prs = [
            _sanitize_issue_dict("pr", pr["number"], pr, text_fields=("title", "url", "author", "updated_at"))
            for pr in _summarize_needs_owner_prs(prs, stale_pr_hours=stale_pr_hours, now=now)
        ]
        review_conflicts_digest = _build_review_conflicts_digest(
            papers_path=resolved_papers_root,
            prs=prs,
            now=now,
            conflict_window_days=conflict_window_days,
            has_leak=_has_leak,
            record_leak=_record_leak,
        )
        excluded_leak_shaped = [
            {"kind": r["kind"], "number": r["number"], "withheld_fields": sorted(r["fields"])}
            for r in sorted(excluded_leak_records.values(), key=lambda x: (x["kind"], x["number"]))
        ]
        excluded_overflow_items.sort(key=lambda r: r["issue_number"])

        curated_patch = {
            "schema_version": "0.1",
            "synonyms": [patch_by_id[k] for k in sorted(patch_by_id)],
        }
        validated_entries = validate_curated_synonyms_doc(curated_patch, "curated_synonyms_patch")
        for tid, entry in validated_entries.items():
            v1_rec = active_reg.v1_term(tid) if hasattr(active_reg, "v1_term") else active_reg._db_get(tid, taxa=False)
            if v1_rec is None:
                raise IntakeTriageError(f"curated_synonyms_patch references non-v1 term ID {tid!r}")
            if v1_rec.get("type") != entry["type"]:
                raise IntakeTriageError(
                    f"curated_synonyms_patch type mismatch on {tid!r}: {entry['type']!r} != {v1_rec.get('type')!r}"
                )

        report: dict[str, Any] = {
            "schema_version": "1.0",
            "repo": repo or "offline",
            "counts": {
                "open_issues_total": open_issues_total,
                "term_proposal_issues": term_proposal_issue_count,
                "already_resolved_issues": len(already_resolved_issues),
                "clean_ontology_additions": len(clean_ontology_additions),
                "needs_human_review": len(needs_human_review),
                "data_reader_handbacks": len(data_reader_handbacks),
                "format_and_bug_issues": len(format_and_bug_issues),
                "needs_owner_prs": len(needs_owner_prs),
                "stale_needs_owner_prs": sum(1 for pr in needs_owner_prs if pr["stale"]),
                "high_conflict_contributors_hold": sum(
                    1
                    for r in review_conflicts_digest["contributors_at_or_approaching_threshold"]
                    if r["status"] == "hold"
                ),
                "high_conflict_contributors_approaching": sum(
                    1
                    for r in review_conflicts_digest["contributors_at_or_approaching_threshold"]
                    if r["status"] == "approaching"
                ),
                "recent_conflicted_claims": len(review_conflicts_digest["recent_conflicted_claims"]),
                "open_failing_or_draft_prs_contributors_at_cap": sum(
                    1
                    for r in review_conflicts_digest["top_open_failing_or_draft_pr_contributors"]
                    if r["at_cap"]
                ),
                "map_candidates_loaded": map_candidates_loaded,
                "map_candidates_already_resolved": map_candidates_already_resolved,
                "excluded_leak_shaped": len(excluded_leak_shaped),
                "excluded_overflow_items": sum(r["excluded_count"] for r in excluded_overflow_items),
            },
            "already_resolved_issues": already_resolved_issues,
            "clean_ontology_additions": clean_ontology_additions,
            "needs_human_review": needs_human_review,
            "data_reader_handbacks": data_reader_handbacks,
            "format_and_bug_issues": format_and_bug_issues,
            "needs_owner_prs": needs_owner_prs,
            "review_conflicts_digest": review_conflicts_digest,
            "excluded_leak_shaped": excluded_leak_shaped,
            "excluded_overflow_items": excluded_overflow_items,
            "curated_synonyms_patch": curated_patch,
        }
        if run_url:
            report["run_url"] = run_url
        _assert_job_owned_report_fields(report, repo_root=leak_root)
        try:
            assert_json_no_leaks(report, "intake_triage report", repo_root=leak_root)
            assert_no_leaks(json.dumps(report, indent=2) + "\n", "intake_triage json", repo_root=leak_root)
            assert_no_leaks(
                _render_markdown_with_size_fallback(report),
                "intake_triage markdown",
                repo_root=leak_root,
            )
        except TermProposalError:
            report = _withhold_leaking_report_rows(
                report,
                excluded_leak_records=excluded_leak_records,
                row_sources_by_id=row_sources_by_id,
                repo_root=leak_root,
            )
            assert_json_no_leaks(report, "intake_triage report", repo_root=leak_root)
            assert_no_leaks(json.dumps(report, indent=2) + "\n", "intake_triage json", repo_root=leak_root)
            assert_no_leaks(
                _render_markdown_with_size_fallback(report),
                "intake_triage markdown",
                repo_root=leak_root,
            )
        return report
    finally:
        if own_reg:
            active_reg.close()


def _render_intake_markdown_with_limits(
    report: dict[str, Any],
    *,
    action_limit: int,
    candidate_limit: int,
    include_logins: bool = False,
) -> str:
    counts = report["counts"]
    leak_excluded = report.get("excluded_leak_shaped") or []
    leak_count = int(counts.get("excluded_leak_shaped", len(leak_excluded)))
    overflow_items = report.get("excluded_overflow_items") or []
    overflow_count = int(counts.get("excluded_overflow_items", sum(r["excluded_count"] for r in overflow_items)))
    lines = [
        "# Intake Triage Summary",
        "",
        f"- **Repository:** `{_escape_md_cell(str(report.get('repo', 'offline')))}`",
        f"- **Open `needs-owner` PRs:** {counts['needs_owner_prs']} (stale: {counts['stale_needs_owner_prs']})",
        f"- **Open issues scanned:** {counts['open_issues_total']} "
        f"(term proposals: {counts['term_proposal_issues']}, handbacks: {counts['data_reader_handbacks']}, "
        f"format/bug: {counts['format_and_bug_issues']})",
        f"- **Map SQLite candidates:** {counts['map_candidates_loaded']} "
        f"(filtered already-resolved: {counts['map_candidates_already_resolved']})",
        f"- **Candidate ontology additions / synonym patches (manual verification needed):** {counts['clean_ontology_additions']}",
        f"- **Already-resolved `[Term proposal]` issues (ready to close):** {counts['already_resolved_issues']}",
        f"- **Needs human / concept / normalization review:** {counts['needs_human_review']}",
        f"- **Review conflicts digest:** {counts.get('high_conflict_contributors_hold', 0)} contributor(s) at hold threshold (>=20% over >=15 checked across >=2 reviewers), "
        f"{counts.get('high_conflict_contributors_approaching', 0)} approaching, "
        f"{counts.get('recent_conflicted_claims', 0)} recent conflicted claim(s), "
        f"{counts.get('open_failing_or_draft_prs_contributors_at_cap', 0)} contributor(s) at open failing/draft PR cap ({MAX_OPEN_FAILING_OR_DRAFT_PRS})",
    ]
    if leak_count > 0:
        refs = ", ".join(f"{r['kind']} {r['number']}" for r in leak_excluded[:20])
        more = f", +{len(leak_excluded) - 20} more" if len(leak_excluded) > 20 else ""
        lines.append(f"- **Contributor text withheld:** excluded: {leak_count} (leak-shaped text; {refs}{more})")
    else:
        lines.append("- **Contributor text withheld:** excluded: 0 (leak-shaped text)")
    if overflow_count > 0:
        ov_refs = ", ".join(f"issue {r['issue_number']} (+{r['excluded_count']})" for r in overflow_items[:20])
        lines.append(
            f"- **Proposal item cap (`{MAX_PROPOSALS_PER_ISSUE}`/issue):** excluded {overflow_count} overflow item(s) ({ov_refs})"
        )
    if report.get("run_url"):
        lines.append(f"- **Workflow run:** {_escape_md_prose(str(report['run_url']))}")

    sec_num = 1
    if report["needs_owner_prs"] or counts["needs_owner_prs"] > 0:
        lines.extend(["", f"## {sec_num}. Open `needs-owner` Pull Requests", ""])
        sec_num += 1
        if include_logins:
            lines.extend([
                "| PR | Age (h) | Stale | Author | Updated | Title |",
                "| ---: | ---: | :--- | :--- | :--- | :--- |",
            ])
        else:
            lines.extend([
                "| PR | Age (h) | Stale | Updated | Title |",
                "| ---: | ---: | :--- | :--- | :--- |",
            ])
        shown_pr = 0
        for pr in report["needs_owner_prs"]:
            age_str = f"{pr['age_hours']:.1f}" if pr["age_hours"] is not None else "-"
            if include_logins:
                lines.append(
                    f"| {pr['number']} | {age_str} | `{str(pr['stale']).lower()}` | "
                    f"`{_escape_md_cell(pr['author'] or '-')}` | "
                    f"`{_escape_md_cell(pr['updated_at'] or '-')}` | "
                    f"{_escape_md_cell(pr['title'])} |"
                )
            else:
                lines.append(
                    f"| {pr['number']} | {age_str} | `{str(pr['stale']).lower()}` | "
                    f"`{_escape_md_cell(pr['updated_at'] or '-')}` | "
                    f"{_escape_md_cell(pr['title'])} |"
                )
            shown_pr += 1
            if shown_pr >= action_limit:
                break
        if len(report["needs_owner_prs"]) > shown_pr:
            lines.append(f"\n_... and {len(report['needs_owner_prs']) - shown_pr} more in the artifact._")

    lines.extend(["", f"## {sec_num}. Data-Reader Handbacks", ""])
    sec_num += 1
    if report["data_reader_handbacks"]:
        lines.extend([
            "| Issue | PMCID | File ext | Repo domain | Title |",
            "| ---: | :--- | :--- | :--- | :--- |",
        ])
        shown_hb = 0
        for hb in report["data_reader_handbacks"]:
            lines.append(
                f"| {hb['number']} | `{_escape_md_cell(hb['pmcid'] or '-')}` | `{_escape_md_cell(hb['file_ext'] or '-')}` | "
                f"`{_escape_md_cell(hb['repo_domain'] or '-')}` | {_escape_md_cell(hb['title'])} |"
            )
            shown_hb += 1
            if shown_hb >= action_limit:
                break
        if len(report["data_reader_handbacks"]) > shown_hb:
            lines.append(f"\n_... and {len(report['data_reader_handbacks']) - shown_hb} more in the artifact._")
    else:
        lines.append("_None._")

    lines.extend(["", f"## {sec_num}. Format, Bug, and Paper-Concern Issues", ""])
    sec_num += 1
    if report["format_and_bug_issues"]:
        lines.extend([
            "| Issue | Category | PMCID | Labels | Title |",
            "| ---: | :--- | :--- | :--- | :--- |",
        ])
        shown_gi = 0
        for gi in report["format_and_bug_issues"]:
            lbls = ", ".join(gi["labels"]) if gi["labels"] else "-"
            lines.append(
                f"| {gi['number']} | `{_escape_md_cell(gi['category'])}` | `{_escape_md_cell(gi['pmcid'] or '-')}` | "
                f"{_escape_md_cell(lbls)} | {_escape_md_cell(gi['title'])} |"
            )
            shown_gi += 1
            if shown_gi >= action_limit:
                break
        if len(report["format_and_bug_issues"]) > shown_gi:
            lines.append(f"\n_... and {len(report['format_and_bug_issues']) - shown_gi} more in the artifact._")
    else:
        lines.append("_None._")

    lines.extend(["", f"## {sec_num}. Already-Resolved Term Proposals (Ready to Close)", ""])
    sec_num += 1
    if report["already_resolved_issues"]:
        lines.extend([
            "| Issue | Title | Status | Resolved matches |",
            "| ---: | :--- | :--- | :--- |",
        ])
        shown_res = 0
        for iss in report["already_resolved_issues"]:
            res_text = "; ".join(
                f"{m['dedup_key']}: {m['reason']}" for m in iss["resolved_items"]
            )
            lines.append(
                f"| {iss['number']} | {_escape_md_cell(iss['title'])} | "
                f"`{_escape_md_cell(iss['status'])}` | {_escape_md_cell(res_text)} |"
            )
            shown_res += 1
            if shown_res >= candidate_limit:
                break
        if len(report["already_resolved_issues"]) > shown_res:
            lines.append(f"\n_... and {len(report['already_resolved_issues']) - shown_res} more in the artifact._")
    else:
        lines.append("_None._")

    lines.extend([
        "",
        f"## {sec_num}. Candidate Ontology Additions & Synonym Patches (CURIE Syntax / Prefix Valid — Manual Ontology Verification Needed)",
        "",
    ])
    sec_num += 1
    if report["clean_ontology_additions"]:
        lines.extend([
            "| Rank | Kind | Surface label | Candidate CURIE | Taxon | Papers | Claims/Occ | Issues | Disposition |",
            "| ---: | :--- | :--- | :--- | :--- | ---: | ---: | :--- | :--- |",
        ])
        shown_clean = 0
        for row in report["clean_ontology_additions"]:
            curie_str = ", ".join(row["candidate_curies"]) if row["candidate_curies"] else "-"
            taxon_str = ", ".join(row["taxa"]) if row["taxa"] else "-"
            iss_str = ", ".join(str(n) for n in row["issue_numbers"]) if row["issue_numbers"] else "-"
            lines.append(
                f"| {row['rank']} | `{_escape_md_cell(row['kind'])}` | {_escape_md_cell(row['sample_label'])} | "
                f"{_escape_md_cell(curie_str)} | `{_escape_md_cell(taxon_str)}` | "
                f"{row['effective_paper_count']} | {row['effective_claim_count']} | "
                f"{_escape_md_cell(iss_str)} | `{_escape_md_cell(row['disposition'])}` |"
            )
            shown_clean += 1
            if shown_clean >= candidate_limit:
                break
        if len(report["clean_ontology_additions"]) > shown_clean:
            lines.append(f"\n_... and {len(report['clean_ontology_additions']) - shown_clean} more in the artifact._")
    else:
        lines.append("_None._")

    lines.extend(["", f"## {sec_num}. Needs Human / Concept / Normalization Review", ""])
    if report["needs_human_review"]:
        lines.extend([
            "| Rank | Kind | Surface label | Papers | Claims/Occ | Issues | Review category | Reason |",
            "| ---: | :--- | :--- | ---: | ---: | :--- | :--- | :--- |",
        ])
        shown_review = 0
        for row in report["needs_human_review"]:
            iss_str = ", ".join(str(n) for n in row["issue_numbers"]) if row["issue_numbers"] else "-"
            lines.append(
                f"| {row['rank']} | `{_escape_md_cell(row['kind'])}` | {_escape_md_cell(row['sample_label'])} | "
                f"{row['effective_paper_count']} | {row['effective_claim_count']} | "
                f"{_escape_md_cell(iss_str)} | `{_escape_md_cell(row['disposition'])}` | "
                f"{_escape_md_cell(row['reason'])} |"
            )
            shown_review += 1
            if shown_review >= candidate_limit:
                break
        if len(report["needs_human_review"]) > shown_review:
            lines.append(f"\n_... and {len(report['needs_human_review']) - shown_review} more in the artifact._")
    else:
        lines.append("_None._")
    sec_num += 1

    digest = report.get("review_conflicts_digest") or {}
    thresh_rows = digest.get("contributors_at_or_approaching_threshold") or []
    recent_claims = digest.get("recent_conflicted_claims") or []
    top_pr_rows = digest.get("top_open_failing_or_draft_pr_contributors") or []

    lines.extend(["", f"## {sec_num}. Review Conflicts Digest", ""])
    if include_logins:
        lines.append("### Contributors Crossing or Approaching Conflict Hold (`>= 20%` over `>= 15` checked claims across `>= 2` reviewers)")
        lines.append("")
        if thresh_rows:
            lines.extend([
                "| Contributor | Status | Conflicted | Resolved | Checked | Reviewers | Rate | Differ (not counted) |",
                "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ])
            for row in thresh_rows[:action_limit]:
                lines.append(
                    f"| `{_escape_md_cell(row['contributor'])}` | `{_escape_md_cell(row['status'])}` | "
                    f"{row['conflicted_claims']} | {row.get('resolved_conflicts', 0)} | {row['checked_claims']} | "
                    f"{row.get('distinct_conflicting_reviewers', 0)} | {100.0 * float(row['conflict_rate']):.1f}% | "
                    f"{row['conflicts_reviews_differ']} |"
                )
            if len(thresh_rows) > action_limit:
                lines.append(f"\n_... and {len(thresh_rows) - action_limit} more in the artifact._")
        else:
            lines.append("_None._")

        lines.extend(["", f"### Newly Added Review-Conflicted Claims (last {digest.get('window_days', DEFAULT_CONFLICT_WINDOW_DAYS)}d)", ""])
        if recent_claims:
            lines.extend([
                "| Paper | Claim | Contributor | Reviewer | Reviewed | Reviews differ |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ])
            for row in recent_claims[:action_limit]:
                lines.append(
                    f"| `{_escape_md_cell(row['paper_id'])}` | `{_escape_md_cell(row['claim_id'])}` | "
                    f"`{_escape_md_cell(row['contributor'])}` | `{_escape_md_cell(row['reviewer'])}` | "
                    f"`{_escape_md_cell(row['reviewed_at'] or '-')}` | `{str(bool(row['reviews_differ'])).lower()}` |"
                )
            if len(recent_claims) > action_limit:
                lines.append(f"\n_... and {len(recent_claims) - action_limit} more in the artifact._")
        else:
            lines.append("_None._")

        lines.extend(["", f"### Top Contributors by Open Failing or Draft PR Count (cap {MAX_OPEN_FAILING_OR_DRAFT_PRS})", ""])
        if top_pr_rows:
            lines.extend([
                "| Contributor | Failing + Draft | Draft | `paper-gate-failed` | `backpressure` | At cap | Sample PRs |",
                "| :--- | ---: | ---: | ---: | ---: | :--- | :--- |",
            ])
            for row in top_pr_rows[:action_limit]:
                sample_str = ", ".join(f"#{n}" for n in (row.get("sample_prs") or [])[:5]) or "-"
                lines.append(
                    f"| `{_escape_md_cell(row['contributor'])}` | {row['failing_or_draft_prs']} | "
                    f"{row['draft_prs']} | {row['failed_prs']} | {row['backpressure_prs']} | "
                    f"`{str(bool(row['at_cap'])).lower()}` | {_escape_md_cell(sample_str)} |"
                )
            if len(top_pr_rows) > action_limit:
                lines.append(f"\n_... and {len(top_pr_rows) - action_limit} more in the artifact._")
        else:
            lines.append("_None._")
    else:
        agg_rev = digest.get("aggregate_review_conflicts") or {}
        agg_pr = digest.get("aggregate_pr_backpressure") or {}
        hold_rates = agg_rev.get("hold_conflict_rates") or []
        hold_rates_text = ", ".join(f"{100.0 * float(r):.1f}%" for r in hold_rates[:10]) or "none"
        if len(hold_rates) > 10:
            hold_rates_text += f", +{len(hold_rates) - 10} more"
        n_eval = int(agg_rev.get("contributors_evaluated", 0))
        n_hold = int(agg_rev.get("contributors_at_hold", counts.get("high_conflict_contributors_hold", 0)))
        n_app = int(agg_rev.get("contributors_approaching", counts.get("high_conflict_contributors_approaching", 0)))
        n_checked = int(agg_rev.get("total_checked_claims", 0))
        n_unres = int(agg_rev.get("total_unresolved_conflicted_claims", digest.get("total_conflicted_claims", 0)))
        n_res = int(agg_rev.get("total_resolved_conflicted_claims", digest.get("total_resolved_conflicted_claims", 0)))
        overall_pct = 100.0 * float(agg_rev.get("overall_conflict_rate", 0.0))
        lines.extend([
            "_Aggregate counts and rates only; per-login breakdown is stored in the workflow artifact._",
            "",
            f"- **Contributors evaluated:** {n_eval} "
            f"(at hold: {n_hold}, approaching: {n_app}; hold conflict rates: {hold_rates_text})",
            f"- **Unresolved review-conflicted claims:** {n_unres} active across {n_checked} checked claims "
            f"({overall_pct:.1f}% overall; {len(recent_claims)} in last {digest.get('window_days', DEFAULT_CONFLICT_WINDOW_DAYS)}d; "
            f"{n_res} resolved via claim edit/removal)",
            f"- **Open failing or draft PR cap (`{MAX_OPEN_FAILING_OR_DRAFT_PRS}`):** "
            f"{int(agg_pr.get('contributors_at_cap', counts.get('open_failing_or_draft_prs_contributors_at_cap', 0)))} contributor(s) at cap, "
            f"{int(agg_pr.get('contributors_approaching_cap', 0))} approaching (`>= 15`), "
            f"{int(agg_pr.get('contributors_with_failing_or_draft_or_backpressure', len(top_pr_rows)))} total contributor(s) "
            f"({int(agg_pr.get('total_draft_prs', 0))} draft, "
            f"{int(agg_pr.get('total_failed_prs', 0))} `paper-gate-failed`, "
            f"{int(agg_pr.get('total_backpressure_prs', 0))} `backpressure`)",
        ])

    lines.extend(["", SUMMARY_MARKER])
    return "\n".join(lines).strip() + "\n"


def _assert_job_owned_report_fields(report: dict[str, Any], *, repo_root: Path | None = None) -> None:
    for owned_key in ("schema_version", "repo", "run_url"):
        val = report.get(owned_key)
        if val:
            assert_no_leaks(str(val), f"intake_triage {owned_key}", repo_root=repo_root)


def _format_section_row_md(section: str, row: dict[str, Any]) -> str:
    if section == "needs_owner_prs":
        age_str = f"{row['age_hours']:.1f}" if row.get("age_hours") is not None else "-"
        return (
            f"| {row['number']} | {age_str} | `{str(row['stale']).lower()}` | "
            f"`{_escape_md_cell(row.get('author') or '-')}` | "
            f"`{_escape_md_cell(row.get('updated_at') or '-')}` | "
            f"{_escape_md_cell(row.get('title') or '')} |"
        )
    if section == "data_reader_handbacks":
        return (
            f"| {row['number']} | `{_escape_md_cell(row.get('pmcid') or '-')}` | `{_escape_md_cell(row.get('file_ext') or '-')}` | "
            f"`{_escape_md_cell(row.get('repo_domain') or '-')}` | {_escape_md_cell(row.get('title') or '')} |"
        )
    if section == "format_and_bug_issues":
        lbls = ", ".join(row["labels"]) if row.get("labels") else "-"
        return (
            f"| {row['number']} | `{_escape_md_cell(row['category'])}` | `{_escape_md_cell(row.get('pmcid') or '-')}` | "
            f"{_escape_md_cell(lbls)} | {_escape_md_cell(row.get('title') or '')} |"
        )
    if section == "already_resolved_issues":
        res_text = "; ".join(f"{m['dedup_key']}: {m['reason']}" for m in row.get("resolved_items") or ())
        return (
            f"| {row['number']} | {_escape_md_cell(row.get('title') or '')} | "
            f"`{_escape_md_cell(row['status'])}` | {_escape_md_cell(res_text)} |"
        )
    if section == "clean_ontology_additions":
        curie_str = ", ".join(row["candidate_curies"]) if row.get("candidate_curies") else "-"
        taxon_str = ", ".join(row["taxa"]) if row.get("taxa") else "-"
        iss_str = ", ".join(str(n) for n in row["issue_numbers"]) if row.get("issue_numbers") else "-"
        return (
            f"| {row.get('rank', 1)} | `{_escape_md_cell(row['kind'])}` | {_escape_md_cell(row['sample_label'])} | "
            f"{_escape_md_cell(curie_str)} | `{_escape_md_cell(taxon_str)}` | "
            f"{row['effective_paper_count']} | {row['effective_claim_count']} | "
            f"{_escape_md_cell(iss_str)} | `{_escape_md_cell(row['disposition'])}` |"
        )
    if section == "needs_human_review":
        iss_str = ", ".join(str(n) for n in row["issue_numbers"]) if row.get("issue_numbers") else "-"
        return (
            f"| {row.get('rank', 1)} | `{_escape_md_cell(row['kind'])}` | {_escape_md_cell(row['sample_label'])} | "
            f"{row['effective_paper_count']} | {row['effective_claim_count']} | "
            f"{_escape_md_cell(iss_str)} | `{_escape_md_cell(row['disposition'])}` | "
            f"{_escape_md_cell(row['reason'])} |"
        )
    return ""


_REPORT_SECTIONS: tuple[str, ...] = (
    "needs_owner_prs",
    "data_reader_handbacks",
    "format_and_bug_issues",
    "already_resolved_issues",
    "clean_ontology_additions",
    "needs_human_review",
)
_MAX_BISECT_DROPS = 16


def _assert_whole_report_no_leaks(report: dict[str, Any], *, repo_root: Path | None = None) -> None:
    assert_json_no_leaks(report, "intake_triage report", repo_root=repo_root)
    assert_no_leaks(json.dumps(report, indent=2) + "\n", "intake_triage json", repo_root=repo_root)
    assert_no_leaks(
        _render_markdown_with_size_fallback(report),
        "intake_triage markdown",
        repo_root=repo_root,
    )


def _whole_report_is_leak_free(report: dict[str, Any], *, repo_root: Path | None = None) -> bool:
    try:
        _assert_whole_report_no_leaks(report, repo_root=repo_root)
    except TermProposalError:
        return False
    return True


def _row_is_leak_free(section: str, row: dict[str, Any], *, repo_root: Path | None = None) -> bool:
    try:
        assert_json_no_leaks(row, f"intake_triage.{section}", repo_root=repo_root)
        assert_no_leaks(json.dumps(row, indent=2), f"intake_triage.{section} json", repo_root=repo_root)
        md_line = _format_section_row_md(section, row)
        if md_line:
            assert_no_leaks(md_line, f"intake_triage.{section} markdown", repo_root=repo_root)
    except TermProposalError:
        return False
    return True


def _bisect_withhold_whole_document(
    base_report: dict[str, Any],
    *,
    base_records: dict[tuple[str, int], dict[str, Any]],
    items: list[tuple[str, dict[str, Any], tuple[set[int], set[int]]]],
    next_map_num: int,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Deterministically bisect contributor items until whole-JSON and whole-Markdown pass leak checks."""
    has_patch = isinstance(base_report.get("curated_synonyms_patch"), dict) and isinstance(
        base_report["curated_synonyms_patch"].get("synonyms"), list
    )

    def _build(kept_indices: set[int]) -> dict[str, Any]:
        records: dict[tuple[str, int], dict[str, Any]] = {
            k: {"kind": v["kind"], "number": v["number"], "fields": set(v["fields"])}
            for k, v in base_records.items()
        }

        def _rec(kind_label: str, number: int, field: str) -> None:
            key = (kind_label, number)
            entry = records.get(key)
            if entry is None:
                entry = {"kind": kind_label, "number": number, "fields": set()}
                records[key] = entry
            entry["fields"].add(field)

        local_next_map = next_map_num
        sec_rows: dict[str, list[dict[str, Any]]] = {s: [] for s in _REPORT_SECTIONS}
        patch_syns: list[dict[str, Any]] = []
        for idx, (slot, obj, src) in enumerate(items):
            if idx in kept_indices:
                if slot == "curated_synonyms_patch":
                    patch_syns.append(obj)
                else:
                    sec_rows[slot].append(obj)
                continue
            if slot == "needs_owner_prs":
                _rec("pr", int(obj.get("number") or 0), "row")
            elif slot in ("data_reader_handbacks", "format_and_bug_issues", "already_resolved_issues"):
                _rec("issue", int(obj.get("number") or 0), "row")
            elif slot == "curated_synonyms_patch":
                _rec("map_candidate", local_next_map, "curated_synonyms_patch")
                local_next_map += 1
            else:
                iss_nums, map_nums = src
                for n in iss_nums:
                    _rec("issue", int(n), "row")
                for m_idx in map_nums:
                    _rec("map_candidate", int(m_idx), "row")
                if not iss_nums and not map_nums:
                    _rec("map_candidate", local_next_map, "row")
                    local_next_map += 1

        cand = dict(base_report)
        counts = dict(base_report.get("counts") or {})
        for section in _REPORT_SECTIONS:
            rows = (
                [{**r, "rank": i} for i, r in enumerate(sec_rows[section], start=1)]
                if section in ("clean_ontology_additions", "needs_human_review")
                else sec_rows[section]
            )
            cand[section] = rows
            counts[section] = len(rows)
        if "stale_needs_owner_prs" in counts:
            counts["stale_needs_owner_prs"] = sum(1 for pr in cand["needs_owner_prs"] if pr.get("stale"))
        if has_patch:
            cand["curated_synonyms_patch"] = {**base_report["curated_synonyms_patch"], "synonyms": patch_syns}
        excluded_list = [
            {"kind": r["kind"], "number": r["number"], "withheld_fields": sorted(r["fields"])}
            for r in sorted(records.values(), key=lambda x: (x["kind"], x["number"]))
        ]
        cand["excluded_leak_shaped"] = excluded_list
        counts["excluded_leak_shaped"] = len(excluded_list)
        cand["counts"] = counts
        return cand

    _assert_job_owned_report_fields(base_report, repo_root=repo_root)
    skeleton = _build(set())
    _assert_whole_report_no_leaks(skeleton, repo_root=repo_root)

    kept: list[int] = []
    remaining: list[int] = list(range(len(items)))
    drops = 0
    first_iter = True
    while remaining:
        if not first_iter:
            cand_all = _build(set(kept) | set(remaining))
            if _whole_report_is_leak_free(cand_all, repo_root=repo_root):
                return cand_all
        first_iter = False
        if drops >= _MAX_BISECT_DROPS:
            break
        lo = 0
        hi = len(remaining)
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if _whole_report_is_leak_free(_build(set(kept) | set(remaining[:mid])), repo_root=repo_root):
                lo = mid
            else:
                hi = mid
        kept.extend(remaining[:lo])
        remaining = remaining[lo + 1 :]
        drops += 1

    final_report = _build(set(kept))
    _assert_whole_report_no_leaks(final_report, repo_root=repo_root)
    return final_report


def _withhold_leaking_report_rows(
    report: dict[str, Any],
    *,
    excluded_leak_records: dict[tuple[str, int], dict[str, Any]] | None = None,
    row_sources_by_id: dict[int, tuple[set[int], set[int]]] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    out = dict(report)
    counts = dict(report.get("counts") or {})
    records: dict[tuple[str, int], dict[str, Any]] = (
        dict(excluded_leak_records)
        if excluded_leak_records is not None
        else {
            (str(r["kind"]), int(r["number"])): {
                "kind": str(r["kind"]),
                "number": int(r["number"]),
                "fields": set(r.get("withheld_fields") or ()),
            }
            for r in (report.get("excluded_leak_shaped") or ())
        }
    )

    def _add_record(kind_label: str, number: int, field: str) -> None:
        key = (kind_label, number)
        rec = records.get(key)
        if rec is None:
            rec = {"kind": kind_label, "number": number, "fields": set()}
            records[key] = rec
        rec["fields"].add(field)

    next_map_num = max((n for k, n in records if k == "map_candidate"), default=0) + 1
    kept_items: list[tuple[str, dict[str, Any], tuple[set[int], set[int]]]] = []
    for section in _REPORT_SECTIONS:
        kept: list[dict[str, Any]] = []
        for row in report.get(section) or ():
            src = row_sources_by_id.get(id(row)) if row_sources_by_id else None
            iss_nums, map_nums = src if src is not None else (set(row.get("issue_numbers") or ()), set())
            if _row_is_leak_free(section, row, repo_root=repo_root):
                kept.append(row)
                kept_items.append((section, row, (set(iss_nums), set(map_nums))))
                continue
            if section == "needs_owner_prs":
                _add_record("pr", int(row.get("number") or 0), "row")
            elif section in ("data_reader_handbacks", "format_and_bug_issues", "already_resolved_issues"):
                _add_record("issue", int(row.get("number") or 0), "row")
            else:
                for n in iss_nums:
                    _add_record("issue", int(n), "row")
                for m_idx in map_nums:
                    _add_record("map_candidate", int(m_idx), "row")
                if not iss_nums and not map_nums:
                    _add_record("map_candidate", next_map_num, "row")
                    next_map_num += 1
        out[section] = kept
        counts[section] = len(kept)

    for rank_sec in ("clean_ontology_additions", "needs_human_review"):
        reranked = []
        for idx, row in enumerate(out[rank_sec], start=1):
            reranked.append({**row, "rank": idx})
        out[rank_sec] = reranked

    if "stale_needs_owner_prs" in counts:
        counts["stale_needs_owner_prs"] = sum(1 for pr in out["needs_owner_prs"] if pr.get("stale"))

    patch = out.get("curated_synonyms_patch")
    if isinstance(patch, dict) and isinstance(patch.get("synonyms"), list):
        safe_syns = []
        for syn_entry in patch["synonyms"]:
            try:
                assert_json_no_leaks(syn_entry, "curated_synonyms_patch", repo_root=repo_root)
                assert_no_leaks(json.dumps(syn_entry, indent=2), "curated_synonyms_patch json", repo_root=repo_root)
                safe_syns.append(syn_entry)
                kept_items.append(("curated_synonyms_patch", syn_entry, (set(), set())))
            except TermProposalError:
                _add_record("map_candidate", next_map_num, "curated_synonyms_patch")
                next_map_num += 1
        out["curated_synonyms_patch"] = {**patch, "synonyms": safe_syns}

    excluded_list = [
        {"kind": r["kind"], "number": r["number"], "withheld_fields": sorted(r["fields"])}
        for r in sorted(records.values(), key=lambda x: (x["kind"], x["number"]))
    ]
    out["excluded_leak_shaped"] = excluded_list
    counts["excluded_leak_shaped"] = len(excluded_list)
    out["counts"] = counts

    if not _whole_report_is_leak_free(out, repo_root=repo_root):
        return _bisect_withhold_whole_document(
            out,
            base_records=records,
            items=kept_items,
            next_map_num=next_map_num,
            repo_root=repo_root,
        )
    return out


def _render_markdown_with_size_fallback(report: dict[str, Any], *, include_logins: bool = False) -> str:
    rendered = _render_intake_markdown_with_limits(
        report,
        action_limit=MAX_MD_ROWS_PER_SECTION,
        candidate_limit=MAX_MD_ROWS_PER_SECTION,
        include_logins=include_logins,
    )
    for act_lim, cand_lim in ((MAX_MD_ROWS_PER_SECTION, 20), (MAX_MD_ROWS_PER_SECTION, 10), (20, 5), (10, 2)):
        if len(rendered) <= MAX_ISSUE_BODY_CHARS:
            break
        rendered = _render_intake_markdown_with_limits(
            report,
            action_limit=act_lim,
            candidate_limit=cand_lim,
            include_logins=include_logins,
        )
    return rendered


def render_intake_markdown(report: dict[str, Any], *, include_logins: bool = False) -> str:
    """Render deterministic, leak-safe Markdown; public issues keep `include_logins=False` (aggregate counts only)."""
    rendered = _render_markdown_with_size_fallback(report, include_logins=include_logins)
    try:
        assert_no_leaks(rendered, "intake_triage markdown")
    except TermProposalError:
        _assert_job_owned_report_fields(report)
        cleaned = _withhold_leaking_report_rows(report)
        rendered = _render_markdown_with_size_fallback(cleaned, include_logins=include_logins)
        assert_no_leaks(rendered, "intake_triage markdown", repo_root=None)
    return rendered


def render_intake_artifact_markdown(report: dict[str, Any]) -> str:
    """Render full Markdown report including per-login breakdowns for private workflow artifact upload."""
    return render_intake_markdown(report, include_logins=True)


def _fetch_paginated_github_list(
    clean_repo: str,
    resource: str,
    *,
    label: str,
) -> list[dict[str, Any]]:
    per_page = 100
    while True:
        max_pages = (MAX_ISSUE_PAGES * 100 + per_page - 1) // per_page
        collected: list[dict[str, Any]] = []
        oversized = False
        exhausted = False
        for page in range(1, max_pages + 1):
            query = urllib.parse.urlencode({"state": "open", "per_page": per_page, "page": page})
            url = f"{GITHUB_API}/repos/{clean_repo}/{resource}?{query}"
            try:
                payload = _http_get_json(url)
            except _ResponseTooLargeError:
                if per_page <= 1:
                    raise
                per_page = max(1, per_page // 4)
                oversized = True
                break
            if not isinstance(payload, list):
                raise IntakeTriageError(f"GitHub {label} API did not return a JSON list")
            collected.extend(item for item in payload if isinstance(item, dict))
            if len(payload) < per_page:
                break
            if page == max_pages:
                exhausted = True
        if oversized:
            continue
        if exhausted:
            raise IntakeTriageError(f"GitHub open {label} listing exceeded {max_pages} pages")
        return collected


def _validate_repo(repo: str) -> str:
    from a4b.submit import validate_repo

    return validate_repo(repo)


def fetch_open_issues(repo: str) -> list[dict[str, Any]]:
    """Fetch all open non-PR GitHub issues from `repo` via paginated REST API."""
    clean_repo = _validate_repo(repo)
    return [
        item
        for item in _fetch_paginated_github_list(clean_repo, "issues", label="issues")
        if "pull_request" not in item
    ]


def fetch_open_prs(repo: str) -> list[dict[str, Any]]:
    """Fetch all open pull requests from `repo` via paginated REST API."""
    clean_repo = _validate_repo(repo)
    return _fetch_paginated_github_list(clean_repo, "pulls", label="PR")


def fetch_open_needs_owner_prs(repo: str) -> list[dict[str, Any]]:
    """Fetch open pull requests labeled `needs-owner` from `repo` via paginated REST API."""
    collected: list[dict[str, Any]] = []
    for item in fetch_open_prs(repo):
        labels = {
            str(lbl["name"]).strip().lower()
            for lbl in (item.get("labels") or [])
            if isinstance(lbl, dict) and lbl.get("name")
        }
        if "needs-owner" in labels:
            collected.append(item)
    return collected


def _github_write_json(method: str, url: str, payload: dict[str, Any]) -> Any:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "api.github.com":
        raise IntakeTriageError(f"refusing disallowed GitHub API write URL {url!r}")
    headers = _github_headers(url)
    if "Authorization" not in headers:
        raise IntakeTriageError("GITHUB_TOKEN or GH_TOKEN is required to open/update the rolling triage summary issue")
    headers["Content-Type"] = "application/json"
    headers["X-GitHub-Api-Version"] = "2022-11-28"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_RefuseRedirect).open(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise IntakeTriageError(f"GitHub API {method} returned HTTP {exc.code}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise IntakeTriageError(f"GitHub API {method} failed: {type(exc).__name__}") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise IntakeTriageError(f"GitHub API response exceeded {MAX_RESPONSE_BYTES} bytes")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise IntakeTriageError("GitHub API returned invalid JSON") from exc


def open_or_update_summary_issue(
    repo: str,
    markdown_body: str,
    *,
    issues: list[dict[str, Any]] | None = None,
    title: str = SUMMARY_TITLE,
) -> dict[str, Any]:
    """Idempotently create or update the single rolling intake triage summary issue."""
    clean_repo = _validate_repo(repo)
    assert_no_leaks(markdown_body, "rolling triage summary issue body")
    body = markdown_body
    if len(body) > MAX_ISSUE_BODY_CHARS:
        suffix = f"\n\n_Summary truncated to {MAX_ISSUE_BODY_CHARS} chars._\n{SUMMARY_MARKER}\n"
        body = body[: MAX_ISSUE_BODY_CHARS - len(suffix)].rstrip() + suffix

    open_issues = issues if issues is not None else fetch_open_issues(clean_repo)
    matching = [
        iss
        for iss in open_issues
        if isinstance(iss, dict) and "pull_request" not in iss and _is_summary_issue(iss)
    ]
    if matching:
        existing = min(matching, key=lambda item: int(item.get("number") or 0))
        num = int(existing["number"])
        if str(existing.get("body") or "").strip() == body.strip() and str(existing.get("title") or "").strip() == title:
            return {
                "action": "unchanged",
                "issue_number": num,
                "html_url": existing.get("html_url"),
            }
        updated = _github_write_json(
            "PATCH",
            f"{GITHUB_API}/repos/{clean_repo}/issues/{num}",
            {"title": title, "body": body},
        )
        if not isinstance(updated, dict) or "number" not in updated:
            raise IntakeTriageError("unexpected GitHub API response updating summary issue")
        return {
            "action": "updated",
            "issue_number": int(updated["number"]),
            "html_url": updated.get("html_url") or existing.get("html_url"),
        }

    created = _github_write_json(
        "POST",
        f"{GITHUB_API}/repos/{clean_repo}/issues",
        {"title": title, "body": body, "labels": [SUMMARY_LABEL]},
    )
    if not isinstance(created, dict) or "number" not in created:
        raise IntakeTriageError("unexpected GitHub API response creating summary issue")
    return {
        "action": "created",
        "issue_number": int(created["number"]),
        "html_url": created.get("html_url"),
    }


def _write_safe_output(path: Path, content: str, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        raise IntakeTriageError(f"cannot stat {label} {path.name}: {type(exc).__name__}") from exc
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise IntakeTriageError(f"refusing symlink output path {path.name}")
        if not stat.S_ISREG(st.st_mode):
            raise IntakeTriageError(f"refusing non-regular output path {path.name}")
    assert_no_leaks(content, label)
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o644)
    except OSError as exc:
        raise IntakeTriageError(f"cannot write {label} {path.name}: {type(exc).__name__}") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fst = os.fstat(fh.fileno())
        if not stat.S_ISREG(fst.st_mode):
            raise IntakeTriageError(f"{label} {path.name} must be a regular file")
        fh.write(content)


def add_triage_intake_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--issues-json", type=Path, help="Local JSON array of GitHub issue payloads (offline mode)")
    src.add_argument("--repo", default=None, help=f"GitHub OWNER/REPO to query via REST API (e.g. {UPSTREAM_REPO})")
    parser.add_argument(
        "--map-sqlite",
        "--map-db",
        dest="map_sqlite",
        type=Path,
        default=None,
        help="Optional path to a4b_map.sqlite holding unresolved_term_candidates",
    )
    parser.add_argument("--prs-json", type=Path, default=None, help="Optional local JSON array of open PR payloads")
    parser.add_argument(
        "--include-needs-owner-prs",
        action="store_true",
        help="When --repo is set, also query open pull requests for needs-owner and backpressure triage",
    )
    parser.add_argument(
        "--include-open-prs",
        action="store_true",
        help="When --repo is set, query all open pull requests (implied by --include-needs-owner-prs)",
    )
    parser.add_argument(
        "--conflict-window-days",
        type=int,
        default=DEFAULT_CONFLICT_WINDOW_DAYS,
        help=f"Lookback window in days for newly added review-conflicted claims (default: {DEFAULT_CONFLICT_WINDOW_DAYS})",
    )
    parser.add_argument(
        "--stale-pr-hours",
        type=float,
        default=DEFAULT_STALE_PR_HOURS,
        help=f"Hours since update before an open needs-owner PR is flagged stale (default: {DEFAULT_STALE_PR_HOURS})",
    )
    parser.add_argument("--papers-root", type=Path, default=None, help="Optional papers/ folder to avoid double-counting merged PMCIDs")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Stdout output format (default: markdown)")
    parser.add_argument("--json", action="store_true", help="Alias for --format json")
    parser.add_argument("--markdown-out", type=Path, default=None, help="Optional path to write Markdown triage report")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional path to write JSON triage report")
    parser.add_argument("--run-url", default=None, help="Optional workflow run URL to include in report")
    parser.add_argument(
        "--open-or-update-summary",
        action="store_true",
        help="When --repo is set, idempotently create or update the single rolling intake triage summary issue",
    )
    return parser


def run_triage_intake_args(args: argparse.Namespace) -> int:
    try:
        if args.issues_json is not None:
            issues = load_json_records(args.issues_json, what="issues JSON")
            repo_label = "offline"
        else:
            repo_name = _validate_repo(args.repo or UPSTREAM_REPO)
            issues = fetch_open_issues(repo_name)
            repo_label = repo_name

        map_candidates = (
            load_unresolved_candidates_from_sqlite(args.map_sqlite)
            if args.map_sqlite is not None
            else []
        )

        prs: list[dict[str, Any]] = []
        if args.prs_json is not None:
            prs = load_json_records(args.prs_json, what="PRs JSON")
        elif (args.include_needs_owner_prs or args.include_open_prs) and args.repo is not None:
            prs = fetch_open_prs(repo_label)

        report = triage_intake(
            issues=issues,
            map_candidates=map_candidates,
            prs=prs,
            papers_root=args.papers_root,
            repo=repo_label,
            stale_pr_hours=args.stale_pr_hours,
            conflict_window_days=args.conflict_window_days,
            run_url=args.run_url,
        )
        public_markdown = render_intake_markdown(report)
        artifact_markdown = render_intake_artifact_markdown(report)
        json_text = json.dumps(report, indent=2) + "\n"
        assert_no_leaks(json_text, "intake_triage json")

        if args.markdown_out is not None:
            _write_safe_output(args.markdown_out, artifact_markdown, "markdown_out")
        if args.json_out is not None:
            _write_safe_output(args.json_out, json_text, "json_out")

        if args.open_or_update_summary:
            if args.repo is None:
                raise IntakeTriageError("--open-or-update-summary requires --repo OWNER/REPO")
            summary_res = open_or_update_summary_issue(repo_label, public_markdown, issues=issues)
            report["summary_issue"] = summary_res
            json_text = json.dumps(report, indent=2) + "\n"
            assert_no_leaks(json_text, "intake_triage json")
            if args.json_out is not None:
                _write_safe_output(args.json_out, json_text, "json_out")

        out_format = "json" if args.json else args.format
        rendered = json_text if out_format == "json" else public_markdown
        print(rendered, end="" if rendered.endswith("\n") else "\n")
        return 0
    except (IntakeTriageError, TermProposalError, ValueError, RuntimeError, OSError) as exc:
        print(f"triage-intake failed: {sanitize_error_message(str(exc))}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_triage_intake_arguments(parser)
    args = parser.parse_args(argv)
    return run_triage_intake_args(args)


if __name__ == "__main__":
    sys.exit(main())
