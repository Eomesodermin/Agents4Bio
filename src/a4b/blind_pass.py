"""Blind second-pass claim comparison and contributor omission aggregation (KAN-243)."""

from __future__ import annotations

import datetime
import hashlib
import json
from pathlib import Path
import re
from typing import Any

import jsonschema
import yaml

from a4b._common import read_regular_file, write_bytes_new
from a4b.charset import scan_bytes, scan_parsed_values
from a4b.claim_identity import blind_pass_finding_key
from a4b.claims_hash import ClaimsHashError, claims_content_sha256
from a4b.contributors import _entry_contributor_key, _normalise_contributor_name
from a4b.data_tables import MAX_CLAIMS_YAML_BYTES, _read_regular_file_bounded, _safe_load_no_aliases
from a4b.grounding import (
    MAX_ANCHOR_WORDS,
    MIN_QUOTE_CHARS,
    _ignoring_format_chars,
    check_closed_access_grounding,
    check_quote_grounding,
    normalize_text,
    sentence_sha256,
)
from a4b.registry import find_repo_root
from a4b.verification import read_blind_pass_verifications, resolve_verifications_dir
from a4b.yaml_bounds import BoundedSafeLoader

DEFAULT_MIN_PAPERS = 5
MAX_BLIND_ONLY_PER_SENTENCE = 1
MAX_BLIND_ONLY_RELATIVE_MULTIPLIER = 2
MIN_BLIND_ONLY_CAP = 5
BLIND_PASS_SCHEMA_VERSION = "blind-pass-0.1"
BLIND_PASSES_DIRNAME = "blind_passes"
MAX_BLIND_PASS_YAML_BYTES = 512 * 1024
MAX_PAPER_YAML_BYTES = 64 * 1024
MAX_DATA_YAML_BYTES = 256 * 1024
OPEN_ACCESS_REUSE = "open_access_reuse"
EMPTY_SENTENCE_SHA256 = sentence_sha256("")
_GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_EFFECT_PREDICATES = frozenset({"increases", "decreases", "no_effect_on"})
_ASSOCIATION_PREDICATES = frozenset({
    "positively_associated_with",
    "negatively_associated_with",
    "not_associated_with",
    "associated_with",
})
_PREDICATE_IMPLIED_DIRECTION = {
    "increases": "increase",
    "positively_associated_with": "increase",
    "decreases": "decrease",
    "negatively_associated_with": "decrease",
    "no_effect_on": "null",
    "not_associated_with": "null",
}
_DIRECTION_ALIASES = {
    "increase": "increase",
    "increases": "increase",
    "up": "increase",
    "positive": "increase",
    "+": "increase",
    "decrease": "decrease",
    "decreases": "decrease",
    "down": "decrease",
    "negative": "decrease",
    "-": "decrease",
    "null": "null",
    "none": "null",
    "no_effect": "null",
    "no_change": "null",
    "0": "null",
    "bidirectional": "bidirectional",
    "mixed": "bidirectional",
    "present": "present",
    "yes": "present",
    "absent": "absent",
    "not_detected": "absent",
    "not_expressed": "absent",
    "not_stated": "not_stated",
    "unspecified": "not_stated",
}


class BlindPassError(ValueError):
    """Invalid input for blind second-pass claim comparison or aggregation."""


class SelfBlindPassError(BlindPassError):
    """Raised when a paper's own contributor attempts to blind-audit their own entry."""


def _norm_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value.strip()).casefold()


def _norm_entity(entity: Any, role: str) -> Any:
    if not isinstance(entity, dict):
        raise BlindPassError(f"claim {role} must be a mapping")
    raw_id = entity.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        return ("id", raw_id.strip().casefold())
    label = _norm_text(entity.get("label"))
    if not label:
        raise BlindPassError(f"claim {role} has neither id nor non-empty label")
    measures = entity.get("measures")
    if isinstance(measures, dict):
        return ("label", label, _norm_entity(measures, f"{role}.measures"))
    return ("label", label)


def _norm_participant(participant: Any, role: str) -> Any:
    if not isinstance(participant, dict):
        raise BlindPassError(f"claim {role} must be a mapping")
    if "action" in participant:
        action = _norm_text(participant.get("action"))
        if not action:
            raise BlindPassError(f"perturbation {role} has an empty action")
        return ("perturbation", action, _norm_entity(participant.get("entity"), f"{role}.entity"))
    return ("entity", _norm_entity(participant, role))


def _norm_direction(raw_direction: Any, predicate: str) -> str:
    if raw_direction is None:
        return _PREDICATE_IMPLIED_DIRECTION.get(predicate, "")
    if not isinstance(raw_direction, str):
        raise BlindPassError(f"claim direction must be a string, got {type(raw_direction).__name__}")
    key = _norm_text(raw_direction)
    if not key:
        return _PREDICATE_IMPLIED_DIRECTION.get(predicate, "")
    return _DIRECTION_ALIASES.get(key, key)


def _norm_locator(claim: dict[str, Any]) -> dict[str, str]:
    loc = claim.get("locator")
    if not isinstance(loc, dict):
        return {"sentence_sha256": "", "short_anchor": "", "section": ""}
    sha = loc.get("sentence_sha256")
    return {
        "sentence_sha256": sha.strip().casefold() if isinstance(sha, str) and sha.strip() else "",
        "short_anchor": _norm_text(loc.get("short_anchor")),
        "section": _norm_text(loc.get("section")),
    }


def _locator_proximity(loc_a: dict[str, str], loc_b: dict[str, str]) -> dict[str, bool | None]:
    sha_match: bool | None = None
    if loc_a["sentence_sha256"] and loc_b["sentence_sha256"]:
        sha_match = loc_a["sentence_sha256"] == loc_b["sentence_sha256"]

    anchor_match: bool | None = None
    if loc_a["short_anchor"] and loc_b["short_anchor"]:
        a, b = loc_a["short_anchor"], loc_b["short_anchor"]
        anchor_match = a == b or a in b or b in a

    section_match: bool | None = None
    if loc_a["section"] and loc_b["section"]:
        section_match = loc_a["section"] == loc_b["section"]

    return {
        "sentence_sha256_match": sha_match,
        "short_anchor_match": anchor_match,
        "section_match": section_match,
    }


def _normalise_claim(
    claim: Any,
    idx: int,
    side: str,
    *,
    repo_root: Path | None = None,
    reg: Any = None,
) -> dict[str, Any]:
    if not isinstance(claim, dict):
        raise BlindPassError(f"{side} claims[{idx}] must be a mapping")

    raw_cid = claim.get("claim_id")
    if raw_cid is not None and not isinstance(raw_cid, str):
        raise BlindPassError(f"{side} claims[{idx}].claim_id must be a string")
    claim_id = raw_cid.strip() if isinstance(raw_cid, str) and raw_cid.strip() else None

    if claim.get("claim_kind") == "method_performance":
        method_norm = _norm_entity(claim.get("method"), f"{side} claims[{idx}].method")
        task = claim.get("task")
        if not isinstance(task, dict) or not _norm_text(task.get("label")):
            raise BlindPassError(f"{side} claims[{idx}].task must be a mapping with label")
        obj_parts: list[Any] = [_norm_text(task.get("label"))]
        if isinstance(claim.get("comparator"), dict):
            obj_parts.append(_norm_entity(claim["comparator"], f"{side} claims[{idx}].comparator"))
        ends: list[Any] = [method_norm, tuple(obj_parts)]
        direction = _norm_text(claim.get("comparison_outcome"))
        if not direction:
            raise BlindPassError(f"{side} claims[{idx}].comparison_outcome is required")
        finding_key = json.dumps([ends[0], "method_performance", ends[1]], separators=(",", ":"))
    else:
        raw_pred = claim.get("predicate")
        if not isinstance(raw_pred, str) or not raw_pred.strip():
            raise BlindPassError(f"{side} claims[{idx}] is missing a non-empty predicate")
        predicate = _norm_text(raw_pred)
        _norm_participant(claim.get("subject"), f"{side} claims[{idx}].subject")
        _norm_participant(claim.get("object"), f"{side} claims[{idx}].object")
        direction = _norm_direction(claim.get("direction"), predicate)
        finding_key = blind_pass_finding_key(claim, repo_root=repo_root, reg=reg)

    return {
        "idx": idx,
        "claim_id": claim_id,
        "finding_key": finding_key,
        "direction": direction,
        "locator": _norm_locator(claim),
        "raw": claim,
    }


def _extract_claims(
    doc: Any,
    label: str,
    *,
    repo_root: Path | None = None,
    reg: Any = None,
) -> list[dict[str, Any]]:
    if not isinstance(doc, dict):
        raise BlindPassError(f"{label} document must be a mapping, got {type(doc).__name__}")
    if "claims" not in doc or not isinstance(doc["claims"], list):
        raise BlindPassError(f"{label} document must contain a 'claims' list")
    return [_normalise_claim(c, i, label, repo_root=repo_root, reg=reg) for i, c in enumerate(doc["claims"])]


def load_claims_yaml(path: Path) -> dict[str, Any]:
    """Load a claims.yaml file safely, failing loudly on unreadable, oversized, or non-mapping inputs."""
    p = Path(path)
    try:
        raw = _read_regular_file_bounded(p, MAX_CLAIMS_YAML_BYTES, p.name)
        doc = _safe_load_no_aliases(raw.decode("utf-8"))
    except (ValueError, OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        raise BlindPassError(f"{p}: {exc}") from exc
    if not isinstance(doc, dict):
        raise BlindPassError(f"{p}: expected YAML mapping, got {type(doc).__name__}")
    if "claims" not in doc or not isinstance(doc["claims"], list):
        raise BlindPassError(f"{p}: missing 'claims' list")
    return doc


def _blind_only_sentence_keys(item: dict[str, Any]) -> list[tuple[str, str]]:
    """Canonical grounded sentence keys for a blind-only claim, falling back deterministically if ungrounded."""
    raw_claim = item.get("claim")
    loc = raw_claim.get("locator") if isinstance(raw_claim, dict) else None
    keys: list[tuple[str, str]] = []
    if isinstance(loc, dict):
        sha = loc.get("sentence_sha256")
        if isinstance(sha, str) and sha.strip():
            keys.append(("sha256", sha.strip().casefold()))
        quote = loc.get("quote")
        if isinstance(quote, str) and quote.strip():
            q_norm = _ignoring_format_chars(normalize_text(quote)).casefold()
            if q_norm:
                keys.append(("quote", q_norm))
        if not keys:
            anchor = loc.get("short_anchor")
            if isinstance(anchor, str) and anchor.strip():
                a_norm = _ignoring_format_chars(normalize_text(anchor)).casefold()
                if a_norm:
                    keys.append(("anchor", a_norm))
    if not keys:
        keys.append(("ungrounded", item["finding_key"]))
    return keys


def compare_claim_sets(
    primary_doc: Any,
    blind_doc: Any,
    *,
    repo_root: Path | None = None,
    reg: Any = None,
) -> dict[str, Any]:
    """Deterministically compare primary and blind claims documents.

    Pairs biological claims 1-to-1 by the canonical `job='blind_pass'` finding key
    (`a4b.claim_identity.blind_pass_finding_key`) and direction, using optional locator
    fields (`sentence_sha256`, `short_anchor`, `section`) to break ties.
    Counted `blind_only` claims are deduplicated by `finding_key`, capped at
    `MAX_BLIND_ONLY_PER_SENTENCE` per distinct grounded sentence, and capped at
    `max(primary_count * MAX_BLIND_ONLY_RELATIVE_MULTIPLIER, MIN_BLIND_ONLY_CAP)`.
    """
    primary_norm = _extract_claims(primary_doc, "primary", repo_root=repo_root, reg=reg)
    blind_norm = _extract_claims(blind_doc, "blind", repo_root=repo_root, reg=reg)

    primary_by_key: dict[str, list[dict[str, Any]]] = {}
    blind_by_key: dict[str, list[dict[str, Any]]] = {}
    for item in primary_norm:
        primary_by_key.setdefault(item["finding_key"], []).append(item)
    for item in blind_norm:
        blind_by_key.setdefault(item["finding_key"], []).append(item)

    matched: list[dict[str, Any]] = []
    direction_conflicts: list[dict[str, Any]] = []
    primary_used: set[int] = set()
    blind_used: set[int] = set()

    for fkey in sorted(set(primary_by_key) & set(blind_by_key)):
        p_items = primary_by_key[fkey]
        b_items = blind_by_key[fkey]
        candidates: list[tuple[Any, dict[str, Any], dict[str, Any], dict[str, bool | None]]] = []
        for p in p_items:
            for b in b_items:
                same_dir = p["direction"] == b["direction"]
                prox = _locator_proximity(p["locator"], b["locator"])
                rank = (
                    0 if same_dir else 1,
                    0 if prox["sentence_sha256_match"] is True else 1,
                    0 if prox["short_anchor_match"] is True else 1,
                    0 if prox["section_match"] is True else 1,
                    p["claim_id"] or "",
                    p["idx"],
                    b["claim_id"] or "",
                    b["idx"],
                )
                candidates.append((rank, p, b, prox))
        candidates.sort(key=lambda row: row[0])

        for _, p, b, prox in candidates:
            if p["idx"] in primary_used or b["idx"] in blind_used:
                continue
            primary_used.add(p["idx"])
            blind_used.add(b["idx"])
            if p["direction"] == b["direction"]:
                matched.append({
                    "primary_claim_id": p["claim_id"],
                    "blind_claim_id": b["claim_id"],
                    "finding_key": fkey,
                    "direction": p["direction"],
                    "locator_proximity": prox,
                    "primary": p["raw"],
                    "blind": b["raw"],
                    "_order": (p["idx"], b["idx"]),
                })
            else:
                direction_conflicts.append({
                    "primary_claim_id": p["claim_id"],
                    "blind_claim_id": b["claim_id"],
                    "finding_key": fkey,
                    "primary_direction": p["direction"],
                    "blind_direction": b["direction"],
                    "locator_proximity": prox,
                    "primary": p["raw"],
                    "blind": b["raw"],
                    "_order": (p["idx"], b["idx"]),
                })

    matched.sort(key=lambda r: r.pop("_order"))
    direction_conflicts.sort(key=lambda r: r.pop("_order"))

    primary_only = [
        {
            "claim_id": p["claim_id"],
            "finding_key": p["finding_key"],
            "direction": p["direction"],
            "claim": p["raw"],
        }
        for p in primary_norm
        if p["idx"] not in primary_used
    ]
    blind_only_raw_items = [
        {
            "claim_id": b["claim_id"],
            "finding_key": b["finding_key"],
            "direction": b["direction"],
            "claim": b["raw"],
        }
        for b in blind_norm
        if b["idx"] not in blind_used
    ]
    blind_only_raw = len(blind_only_raw_items)

    seen_finding_keys: set[str] = set()
    blind_only_deduped_items: list[dict[str, Any]] = []
    for item in blind_only_raw_items:
        fkey = item["finding_key"]
        if fkey in seen_finding_keys:
            continue
        seen_finding_keys.add(fkey)
        blind_only_deduped_items.append(item)
    blind_only_deduped = len(blind_only_deduped_items)

    sentence_counts: dict[tuple[str, str], int] = {}
    blind_only_sentence_items: list[dict[str, Any]] = []
    for item in blind_only_deduped_items:
        skeys = _blind_only_sentence_keys(item)
        if any(sentence_counts.get(k, 0) >= MAX_BLIND_ONLY_PER_SENTENCE for k in skeys):
            continue
        for k in skeys:
            sentence_counts[k] = sentence_counts.get(k, 0) + 1
        blind_only_sentence_items.append(item)
    blind_only_capped_by_sentence = len(blind_only_sentence_items)

    primary_cap = max(
        len(primary_norm) * MAX_BLIND_ONLY_RELATIVE_MULTIPLIER,
        MIN_BLIND_ONLY_CAP,
    )
    blind_only = blind_only_sentence_items[:primary_cap]
    blind_only_capped_by_primary = len(blind_only)

    total_unique = len(matched) + len(direction_conflicts) + len(primary_only) + len(blind_only)
    recall = (len(matched) / len(blind_norm)) if blind_norm else 0.0
    omission_rate = (len(blind_only) / total_unique) if total_unique else 0.0

    paper_id = primary_doc.get("paper_id") or blind_doc.get("paper_id")
    summary = {
        "paper_id": paper_id,
        "primary_count": len(primary_norm),
        "blind_count": len(blind_norm),
        "matched": len(matched),
        "direction_conflicts": len(direction_conflicts),
        "primary_only": len(primary_only),
        "blind_only": len(blind_only),
        "blind_only_raw": blind_only_raw,
        "blind_only_deduped": blind_only_deduped,
        "blind_only_capped_by_sentence": blind_only_capped_by_sentence,
        "blind_only_capped_by_primary": blind_only_capped_by_primary,
        "total_unique_findings": total_unique,
        "recall": recall,
        "omission_rate": omission_rate,
    }
    return {
        "matched": matched,
        "direction_conflicts": direction_conflicts,
        "primary_only": primary_only,
        "blind_only": blind_only,
        "summary": summary,
    }


def compare_claims_files(primary_claims_path: Path, blind_claims_path: Path) -> dict[str, Any]:
    """Load primary and blind claims.yaml files and compare them."""
    return compare_claim_sets(load_claims_yaml(primary_claims_path), load_claims_yaml(blind_claims_path))


def _count_field(src: dict[str, Any], key: str, default: int | None = None) -> int:
    if key not in src:
        if default is not None:
            return default
        raise BlindPassError(f"comparison entry missing required field {key!r}")
    val = src[key]
    if isinstance(val, list):
        return len(val)
    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
        return val
    raise BlindPassError(f"comparison field {key!r} must be a non-negative int or list")


def _valid_int_id(val: Any, label: str) -> int:
    if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
        raise BlindPassError(f"{label} must be a positive integer")
    return val


def aggregate_contributor_omissions(
    paper_comparisons: list[dict[str, Any]],
    *,
    min_papers: int = DEFAULT_MIN_PAPERS,
    require_verified: bool = False,
) -> dict[str, dict[str, Any]]:
    """Roll up per-contributor blind-pass omission counts across papers.

    Keys contributors by numeric GitHub user ID (`id:<int>`) while keeping the latest non-empty login
    as display label. Surfaces `omission_rate` (`blind_only / total_unique_findings`) only when
    `papers >= min_papers`; below threshold, `omission_rate` is `None`. Fails closed on `closed_access`,
    unverified, or empty (`blind_count == 0`) passes. Raises BlindPassError on invalid inputs, missing
    contributor/blind reader IDs, or self-comparisons.
    """
    if isinstance(min_papers, bool) or not isinstance(min_papers, int) or min_papers < 1:
        raise BlindPassError(f"min_papers must be an integer >= 1, got {min_papers!r}")

    rolled: dict[str, dict[str, Any]] = {}
    seen_papers: dict[str, set[Any]] = {}
    for idx, item in enumerate(paper_comparisons):
        if not isinstance(item, dict):
            raise BlindPassError(f"paper_comparisons[{idx}] must be a mapping")

        contributor = item.get("contributor")
        blind_login = next(
            (item[k] for k in ("blind_author", "blind_contributor", "reviewer") if item.get(k) is not None),
            None,
        )
        contributor_id = item.get("contributor_id")
        blind_id = next(
            (item[k] for k in ("blind_author_id", "blind_contributor_id", "reviewer_id") if item.get(k) is not None),
            None,
        )

        if contributor_id is None:
            raise BlindPassError(f"paper_comparisons[{idx}] missing required 'contributor_id'")
        if blind_id is None:
            raise BlindPassError(f"paper_comparisons[{idx}] missing required 'blind_contributor_id'")
        _valid_int_id(contributor_id, f"paper_comparisons[{idx}].contributor_id")
        _valid_int_id(blind_id, f"paper_comparisons[{idx}].blind_contributor_id")
        if contributor_id == blind_id:
            raise BlindPassError(
                f"paper_comparisons[{idx}]: blind reader id {blind_id} must differ from contributor_id {contributor_id}"
            )

        login: str | None = None
        if contributor is not None:
            if not isinstance(contributor, str) or not contributor.strip():
                raise BlindPassError(f"paper_comparisons[{idx}].contributor must be a non-empty string")
            login = contributor.strip()
        if blind_login is not None:
            if not isinstance(blind_login, str) or not blind_login.strip():
                raise BlindPassError(f"paper_comparisons[{idx}].blind_contributor must be a non-empty string")
            if login is not None and login.casefold() == blind_login.strip().casefold():
                raise BlindPassError(
                    f"paper_comparisons[{idx}]: blind reader {blind_login.strip()!r} must differ from contributor {login!r}"
                )

        key = f"id:{contributor_id}"

        source = item.get("comparison", item)
        if not isinstance(source, dict):
            raise BlindPassError(f"paper_comparisons[{idx}].comparison must be a mapping")
        summary = source.get("summary", source)
        if not isinstance(summary, dict):
            raise BlindPassError(f"paper_comparisons[{idx}].summary must be a mapping")

        n_matched = _count_field(summary, "matched")
        n_conflicts = _count_field(summary, "direction_conflicts", 0)
        n_primary_only = _count_field(summary, "primary_only", 0)
        raw_blind_only = summary.get("blind_only")
        if isinstance(raw_blind_only, list):
            kept_blind_only = [
                el
                for el in raw_blind_only
                if not (isinstance(el, dict) and (
                    el.get("grounding_verified") is False
                    or (require_verified and el.get("grounding_verified") is not True)
                ))
            ]
            n_blind_only = len(kept_blind_only)
            n_total = n_matched + n_conflicts + n_primary_only + n_blind_only
        else:
            n_blind_only = _count_field(summary, "blind_only")
            if "total_unique_findings" in summary:
                n_total = _count_field(summary, "total_unique_findings")
            else:
                n_total = n_matched + n_conflicts + n_primary_only + n_blind_only

        access_status = item.get("access_status") if "access_status" in item else summary.get("access_status")
        if access_status == "closed_access":
            continue
        grounding_verified = (
            item.get("grounding_verified")
            if "grounding_verified" in item
            else summary.get("grounding_verified")
        )
        if grounding_verified is False or (require_verified and grounding_verified is not True):
            continue
        if summary.get("blind_count") == 0:
            continue
        if "blind_count" not in summary and n_matched == 0 and n_conflicts == 0 and n_blind_only == 0 and n_primary_only > 0:
            continue

        row = rolled.setdefault(
            key,
            {
                "contributor": login,
                "contributor_id": contributor_id,
                "papers": 0,
                "matched": 0,
                "direction_conflicts": 0,
                "primary_only": 0,
                "blind_only": 0,
                "total_unique_findings": 0,
                "omission_rate": None,
            },
        )
        if login is not None:
            row["contributor"] = login
        paper_key = item.get("paper_id") or summary.get("paper_id") or ("_idx", idx)
        seen_papers.setdefault(key, set()).add(paper_key)
        row["papers"] = len(seen_papers[key])
        row["matched"] += n_matched
        row["direction_conflicts"] += n_conflicts
        row["primary_only"] += n_primary_only
        row["blind_only"] += n_blind_only
        row["total_unique_findings"] += n_total

    for row in rolled.values():
        if row["papers"] >= min_papers:
            total = row["total_unique_findings"]
            row["omission_rate"] = (row["blind_only"] / total) if total else 0.0
        else:
            row["omission_rate"] = None

    return dict(sorted(rolled.items(), key=lambda kv: kv[0]))


def render_comparison(result: dict[str, Any]) -> str:
    """Render a compact plain-text summary of a blind second-pass comparison."""
    s = result["summary"]
    lines = [
        f"Primary claims:        {s['primary_count']}",
        f"Blind claims:          {s['blind_count']}",
        f"Matched:               {s['matched']}",
        f"Direction conflicts:   {s['direction_conflicts']}",
        f"Primary only:          {s['primary_only']}",
        f"Blind only (omitted):  {s['blind_only']}",
        f"Total unique findings: {s['total_unique_findings']}",
        f"Recall:                {s['recall']:.4f}",
        f"Omission rate:         {s['omission_rate']:.4f}",
    ]
    return "\n".join(lines)


def _blind_pass_schema(repo_root: Path | None = None) -> dict[str, Any]:
    root = Path(repo_root) if repo_root is not None else find_repo_root()
    path = root / "schema" / "blind_pass_v0.1" / "blind_pass.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_blind_pass_schema(doc: Any, *, repo_root: Path | None = None) -> list[str]:
    validator = jsonschema.Draft202012Validator(_blind_pass_schema(repo_root))
    errs = sorted(validator.iter_errors(doc), key=lambda e: list(e.path))
    out: list[str] = []
    for err in errs:
        loc = ".".join(str(p) for p in err.path) or "$"
        out.append(f"{loc}: {err.message}")
    return out


def _read_regular_bytes(path: Path, max_bytes: int, label: str) -> bytes:
    try:
        return read_regular_file(path, max_bytes=max_bytes)
    except (ValueError, OSError) as exc:
        raise BlindPassError(f"{label}: {exc}") from exc


def _load_yaml_bounded(path: Path, max_bytes: int) -> tuple[bytes, Any]:
    raw = _read_regular_bytes(path, max_bytes, path.name)
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=BoundedSafeLoader)
    except (UnicodeDecodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
        raise BlindPassError(f"{path}: {exc}") from exc
    return raw, doc


def _paper_contributors(
    paper_dir: Path,
    *,
    contributor_id: int | None = None,
    allow_no_login: bool = False,
) -> tuple[set[str], set[int], str | None]:
    """Return `(known_lower_logins, known_contributor_ids, primary_login)` for the paper's contributor."""
    _, paper = _load_yaml_bounded(paper_dir / "paper.yaml", MAX_PAPER_YAML_BYTES)
    if not isinstance(paper, dict):
        raise BlindPassError(f"{paper_dir / 'paper.yaml'}: not a mapping")
    try:
        login = _entry_contributor_key(
            {"dir": str(paper_dir), "paper_id": paper.get("paper_id") or paper_dir.name, "paper": paper}
        )
    except ValueError as exc:
        raise BlindPassError(str(exc)) from exc
    if not login and not allow_no_login:
        raise BlindPassError(f"{paper_dir / 'paper.yaml'}: no provenance.contributor")

    logins: set[str] = set()
    if login:
        logins.add(login.lower())

    ids: set[int] = set()
    if isinstance(contributor_id, int) and not isinstance(contributor_id, bool):
        ids.add(contributor_id)

    data_path = paper_dir / "data.yaml"
    if data_path.is_symlink():
        raise BlindPassError(f"{data_path}: must not be a symbolic link")
    if data_path.exists():
        _, data_doc = _load_yaml_bounded(data_path, MAX_DATA_YAML_BYTES)
        dprov = data_doc.get("provenance") if isinstance(data_doc, dict) else None
        if isinstance(dprov, dict):
            try:
                d_login = _normalise_contributor_name(dprov.get("contributor"), str(data_path))
            except ValueError as exc:
                raise BlindPassError(str(exc)) from exc
            if d_login:
                logins.add(d_login.lower())
            d_id = dprov.get("contributor_id")
            if isinstance(d_id, int) and not isinstance(d_id, bool):
                ids.add(d_id)
    return logins, ids, login


def ensure_not_self_blind_pass(
    paper_dir: Path,
    blind_author: str,
    blind_author_id: int,
    *,
    contributor_id: int | None = None,
    allow_no_login: bool = False,
) -> str | None:
    """Raise `SelfBlindPassError` if `blind_author` or `blind_author_id` matches the paper's contributor."""
    if not isinstance(blind_author, str) or not _GITHUB_LOGIN_RE.fullmatch(blind_author):
        raise BlindPassError(f"blind_author {blind_author!r} is not a valid GitHub login")
    if (
        not isinstance(blind_author_id, int)
        or isinstance(blind_author_id, bool)
        or blind_author_id < 1
        or blind_author_id > 9007199254740991
    ):
        raise BlindPassError(f"blind_author_id {blind_author_id!r} must be a positive integer")
    logins, ids, primary_login = _paper_contributors(
        Path(paper_dir), contributor_id=contributor_id, allow_no_login=allow_no_login
    )
    if blind_author.lower() in logins:
        raise SelfBlindPassError(
            f"self-audit rejected: blind_author {blind_author!r} is the paper's contributor"
        )
    if blind_author_id in ids:
        raise SelfBlindPassError(
            f"self-audit rejected: blind_author_id {blind_author_id} is the paper's contributor"
        )
    return primary_login


def _walk_quote_keys(node: Any, path: str, out: list[str]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            child_path = f"{path}.{k}"
            if k == "quote":
                out.append(child_path)
            _walk_quote_keys(v, child_path, out)
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            _walk_quote_keys(item, f"{path}[{idx}]", out)


def _ensure_not_prior_reader(
    paper_dir: Path,
    blind_author: str,
    blind_author_id: int,
) -> None:
    """Raise `BlindPassError` if `blind_author` or `blind_author_id` already filed a review or confirmation."""
    pdir = Path(paper_dir)
    for subdir, noun in (("reviews", "review"), ("confirmations", "confirmation")):
        sub_dir = pdir / subdir
        if sub_dir.is_symlink():
            raise BlindPassError(f"{sub_dir}: must not be a symbolic link")
        if sub_dir.exists() and not sub_dir.is_dir():
            raise BlindPassError(f"{sub_dir}: must be a directory")
        if not sub_dir.is_dir():
            continue
        for path in sorted(sub_dir.iterdir()):
            if path.suffix != ".yaml":
                continue
            if path.stem.lower() == blind_author.lower():
                raise BlindPassError(
                    f"blind pass refused: {blind_author!r} already filed {noun} {subdir}/{path.name}"
                )
            if path.is_symlink() or not path.is_file():
                continue
            try:
                _, rdoc = _load_yaml_bounded(path, MAX_BLIND_PASS_YAML_BYTES)
            except BlindPassError:
                continue
            rprov = rdoc.get("provenance") if isinstance(rdoc, dict) else None
            if not isinstance(rprov, dict):
                continue
            r_login = rprov.get("reviewer")
            r_id = rprov.get("reviewer_id")
            if r_id == blind_author_id or (
                isinstance(r_login, str) and r_login.lower() == blind_author.lower()
            ):
                raise BlindPassError(
                    f"blind pass refused: account already filed {noun} {subdir}/{path.name}"
                )


def _non_reuse_and_locator_problems(doc: dict[str, Any], access_status: Any) -> list[str]:
    problems: list[str] = []
    non_reuse = access_status != OPEN_ACCESS_REUSE
    if non_reuse:
        quote_paths: list[str] = []
        _walk_quote_keys(doc, "$", quote_paths)
        for qpath in quote_paths:
            problems.append(
                f"{qpath}: quote is forbidden when access_status is {access_status!r}"
            )
    anchors: dict[str, str] = {}
    for idx, claim in enumerate(doc.get("claims") or []):
        if not isinstance(claim, dict):
            continue
        loc = claim.get("locator")
        if not isinstance(loc, dict):
            problems.append(
                f"claims[{idx}].locator must be a mapping with text grounding"
            )
            continue
        sha = loc.get("sentence_sha256")
        sha_clean = sha.strip().lower() if isinstance(sha, str) and sha.strip() else ""
        if sha_clean == EMPTY_SENTENCE_SHA256:
            problems.append(f"claims[{idx}].locator.sentence_sha256 is the fingerprint of an empty sentence")
        anchor = loc.get("short_anchor")
        if isinstance(anchor, str) and len(anchor.split()) > MAX_ANCHOR_WORDS:
            problems.append(f"claims[{idx}].locator.short_anchor holds at most {MAX_ANCHOR_WORDS} words")
        anchor_clean = anchor.strip() if isinstance(anchor, str) and anchor.strip() else ""
        quote = loc.get("quote")
        quote_clean = quote.strip() if isinstance(quote, str) and quote.strip() else ""
        has_valid_quote = (
            bool(quote_clean)
            and len(_ignoring_format_chars(normalize_text(quote_clean))) >= MIN_QUOTE_CHARS
        )
        has_valid_fp = bool(sha_clean and sha_clean != EMPTY_SENTENCE_SHA256 and anchor_clean)
        if non_reuse:
            if anchor is not None and not sha_clean:
                problems.append(
                    f"claims[{idx}].locator.short_anchor is stored only beside a sentence_sha256 "
                    f"when access_status is {access_status!r}"
                )
            elif not sha_clean or not anchor_clean:
                problems.append(
                    f"claims[{idx}].locator must store both sentence_sha256 and short_anchor "
                    f"when access_status is {access_status!r}"
                )
        else:
            if quote is not None and not has_valid_quote:
                problems.append(
                    f"claims[{idx}].locator.quote must contain at least {MIN_QUOTE_CHARS} visible characters"
                )
            if sha_clean and not anchor_clean:
                problems.append(
                    f"claims[{idx}].locator.short_anchor is required alongside sentence_sha256"
                )
            elif anchor is not None and not sha_clean and not has_valid_quote:
                problems.append(
                    f"claims[{idx}].locator.short_anchor requires sentence_sha256 or quote"
                )
            elif not has_valid_quote and not has_valid_fp:
                problems.append(
                    f"claims[{idx}].locator must provide text grounding (quote, or sentence_sha256 and short_anchor)"
                )
        if sha_clean:
            if anchor_clean:
                words = normalize_text(anchor_clean).lower()
                if anchors.setdefault(sha_clean, words) != words:
                    problems.append(
                        f"claims[{idx}].locator.short_anchor: claims that share sentence_sha256 "
                        f"{sha_clean[:12]}... must share one short_anchor"
                    )
    return problems


def _blind_pass_grounding_problems(doc: dict[str, Any], paper_text: str) -> list[str]:
    """Verify every claim's quote and/or sentence_sha256 + short_anchor matches `paper_text`."""
    problems: list[str] = []
    for idx, claim in enumerate(doc.get("claims") or []):
        if not isinstance(claim, dict):
            continue
        loc = claim.get("locator")
        if not isinstance(loc, dict):
            continue
        quote = loc.get("quote")
        if isinstance(quote, str) and quote.strip():
            if not check_quote_grounding(quote, paper_text):
                problems.append(f"claims[{idx}]: quote not found in the paper: {quote.strip()[:70]!r}")
        sha = loc.get("sentence_sha256")
        sha_clean = sha.strip().lower() if isinstance(sha, str) and sha.strip() else ""
        if sha_clean:
            anchor = loc.get("short_anchor")
            if not (
                check_closed_access_grounding(sha_clean, anchor, paper_text)
                or check_closed_access_grounding(sha_clean, anchor, paper_text, canonical=True)
            ):
                problems.append(
                    f"claims[{idx}]: no sentence in the paper matches sentence_sha256 {sha_clean[:12]}... and its short_anchor"
                )
    return problems


def blind_pass_is_current(doc: dict[str, Any], claims_raw: bytes) -> bool:
    """Content-hash freshness check against primary claims.yaml."""
    content = doc.get("claims_content_sha256")
    if isinstance(content, str) and _HEX64_RE.fullmatch(content):
        try:
            return claims_content_sha256(claims_raw) == content
        except ClaimsHashError:
            return False
    return doc.get("claims_sha256") == hashlib.sha256(claims_raw).hexdigest()


def build_blind_pass_record(
    paper_dir: Path,
    blind_author: str,
    blind_author_id: int,
    model: str,
    claims: list[dict[str, Any]],
    *,
    agent: str | None = None,
    audited_at: str | None = None,
    contributor_id: int | None = None,
    allow_no_login: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Build and validate a `blind_passes/<login>.yaml` document for `paper_dir`."""
    pdir = Path(paper_dir)
    if not isinstance(model, str) or not model.strip():
        raise BlindPassError("model must be a non-empty string")
    if agent is not None and (not isinstance(agent, str) or not agent.strip()):
        raise BlindPassError("agent must be a non-empty string when provided")
    if not isinstance(claims, list):
        raise BlindPassError("claims must be a list")

    date_str = audited_at or datetime.date.today().isoformat()
    try:
        datetime.date.fromisoformat(date_str)
    except (TypeError, ValueError) as exc:
        raise BlindPassError(f"audited_at {date_str!r} is not a valid YYYY-MM-DD date") from exc

    ensure_not_self_blind_pass(
        pdir,
        blind_author,
        blind_author_id,
        contributor_id=contributor_id,
        allow_no_login=allow_no_login,
    )
    _ensure_not_prior_reader(pdir, blind_author, blind_author_id)
    _, paper_doc = _load_yaml_bounded(pdir / "paper.yaml", MAX_PAPER_YAML_BYTES)
    if not isinstance(paper_doc, dict):
        raise BlindPassError(f"{pdir / 'paper.yaml'}: not a mapping")
    paper_id = str(paper_doc.get("paper_id") or pdir.resolve().name)
    claims_raw, _ = _load_yaml_bounded(pdir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
    try:
        content_sha = claims_content_sha256(claims_raw)
    except ClaimsHashError as exc:
        raise BlindPassError(f"claims.yaml cannot be content-hashed: {exc}") from exc

    prov: dict[str, Any] = {
        "blind_author": blind_author,
        "blind_author_id": blind_author_id,
        "model": model.strip(),
        "audited_at": date_str,
    }
    if agent is not None:
        prov["agent"] = agent.strip()

    doc: dict[str, Any] = {
        "schema_version": BLIND_PASS_SCHEMA_VERSION,
        "paper_id": paper_id,
        "claims_sha256": hashlib.sha256(claims_raw).hexdigest(),
        "claims_content_sha256": content_sha,
        "provenance": prov,
        "claims": claims,
    }
    schema_errs = _validate_blind_pass_schema(doc, repo_root=repo_root)
    if schema_errs:
        raise BlindPassError("; ".join(schema_errs))
    non_reuse_errs = _non_reuse_and_locator_problems(doc, paper_doc.get("access_status"))
    if non_reuse_errs:
        raise BlindPassError("; ".join(non_reuse_errs))
    _extract_claims(doc, "blind", repo_root=repo_root)
    return doc


def write_blind_pass_record(
    paper_dir: Path,
    doc: dict[str, Any],
    *,
    contributor_id: int | None = None,
    allow_no_login: bool = False,
    repo_root: Path | None = None,
) -> Path:
    """Atomically write `<paper_dir>/blind_passes/<lowercase_login>.yaml` after validation."""
    pdir = Path(paper_dir)
    bp_dir = pdir / BLIND_PASSES_DIRNAME
    if bp_dir.is_symlink():
        raise BlindPassError(f"{bp_dir}: must not be a symbolic link")
    if bp_dir.exists() and not bp_dir.is_dir():
        raise BlindPassError(f"{bp_dir}: must be a directory")

    schema_errs = _validate_blind_pass_schema(doc, repo_root=repo_root)
    if schema_errs:
        raise BlindPassError("; ".join(schema_errs))
    prov = doc["provenance"]
    ensure_not_self_blind_pass(
        pdir,
        prov["blind_author"],
        prov["blind_author_id"],
        contributor_id=contributor_id,
        allow_no_login=allow_no_login,
    )
    _ensure_not_prior_reader(pdir, prov["blind_author"], prov["blind_author_id"])
    _, paper_doc = _load_yaml_bounded(pdir / "paper.yaml", MAX_PAPER_YAML_BYTES)
    if not isinstance(paper_doc, dict):
        raise BlindPassError(f"{pdir / 'paper.yaml'}: not a mapping")
    non_reuse_errs = _non_reuse_and_locator_problems(doc, paper_doc.get("access_status"))
    if non_reuse_errs:
        raise BlindPassError("; ".join(non_reuse_errs))
    _extract_claims(doc, "blind", repo_root=repo_root)

    out = bp_dir / f"{prov['blind_author'].lower()}.yaml"
    if out.exists() or out.is_symlink():
        raise BlindPassError(f"{out}: already exists; blind pass records are never overwritten")

    bp_dir.mkdir(exist_ok=True)
    if bp_dir.is_symlink():
        raise BlindPassError(f"{bp_dir}: must not be a symbolic link")

    class _NoAliasDumper(yaml.SafeDumper):
        def ignore_aliases(self, data: Any) -> bool:
            return True

    payload = yaml.dump(doc, Dumper=_NoAliasDumper, sort_keys=False, allow_unicode=True).encode("utf-8")
    if len(payload) > MAX_BLIND_PASS_YAML_BYTES:
        raise BlindPassError(f"{out}: serialized YAML exceeds {MAX_BLIND_PASS_YAML_BYTES} bytes")
    write_bytes_new(out, payload)

    problems = check_blind_pass(
        pdir,
        out,
        contributor_id=contributor_id,
        allow_no_login=allow_no_login,
        repo_root=repo_root,
    )
    if problems:
        out.unlink(missing_ok=True)
        raise BlindPassError("; ".join(problems))
    return out


def check_blind_pass(
    paper_dir: Path,
    blind_pass_path: Path,
    *,
    contributor_id: int | None = None,
    allow_no_login: bool = False,
    repo_root: Path | None = None,
    verify_grounding: bool = False,
    paper_text: str | None = None,
) -> list[str]:
    """Validate a `blind_passes/<login>.yaml` file; return problem messages (empty means passed)."""
    pdir = Path(paper_dir)
    bpath = Path(blind_pass_path)
    bp_dir = pdir / BLIND_PASSES_DIRNAME
    if bp_dir.is_symlink():
        return [f"{bp_dir}: blind_passes directory must not be a symbolic link"]
    if bp_dir.exists() and not bp_dir.is_dir():
        return [f"{bp_dir}: blind_passes must be a directory"]
    if bpath.parent.is_symlink():
        return [f"{bpath.parent}: blind_passes directory must not be a symbolic link"]

    try:
        raw = _read_regular_bytes(bpath, MAX_BLIND_PASS_YAML_BYTES, bpath.name)
    except BlindPassError as exc:
        return [str(exc)]
    if char_problems := scan_bytes(str(bpath), raw):
        return char_problems
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=BoundedSafeLoader)
    except (UnicodeDecodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
        return [f"{bpath}: {exc}"]
    if value_problems := scan_parsed_values(doc, str(bpath)):
        return value_problems
    schema_problems = [f"blind_pass {err}" for err in _validate_blind_pass_schema(doc, repo_root=repo_root)]
    if schema_problems:
        return schema_problems

    problems: list[str] = []
    prov = doc["provenance"]
    try:
        datetime.date.fromisoformat(prov["audited_at"])
    except ValueError:
        problems.append(f"audited_at {prov['audited_at']!r} is not a calendar date")
    if bpath.resolve().parent != bp_dir.resolve():
        problems.append(
            f"blind pass file must be in {pdir.name}/{BLIND_PASSES_DIRNAME}/, not {bpath.resolve().parent.name}/"
        )
    expected_name = prov["blind_author"].lower() + ".yaml"
    if bpath.name != expected_name:
        problems.append(f"file name {bpath.name!r} must be {expected_name!r}")

    try:
        _, paper_doc = _load_yaml_bounded(pdir / "paper.yaml", MAX_PAPER_YAML_BYTES)
        if not isinstance(paper_doc, dict):
            return [*problems, f"{pdir / 'paper.yaml'}: not a mapping"]
        paper_id = str(paper_doc.get("paper_id") or pdir.resolve().name)
        claims_raw, _ = _load_yaml_bounded(pdir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
    except BlindPassError as exc:
        return [*problems, str(exc)]

    if doc["paper_id"] != paper_id:
        problems.append(f"paper_id {doc['paper_id']!r} does not match {paper_id!r}")
    if pdir.resolve().parent.parent.name == "papers" and doc["paper_id"] != pdir.resolve().name:
        problems.append(f"paper_id {doc['paper_id']!r} does not match folder {pdir.resolve().name!r}")

    try:
        expected_content = claims_content_sha256(claims_raw)
    except ClaimsHashError as exc:
        problems.append(f"claims_content_sha256 cannot be checked: {exc}")
    else:
        if doc["claims_content_sha256"] != expected_content:
            problems.append("claims_content_sha256 does not match the content of claims.yaml")

    try:
        ensure_not_self_blind_pass(
            pdir,
            prov["blind_author"],
            prov["blind_author_id"],
            contributor_id=contributor_id,
            allow_no_login=allow_no_login,
        )
    except BlindPassError as exc:
        problems.append(str(exc))

    try:
        _ensure_not_prior_reader(pdir, prov["blind_author"], prov["blind_author_id"])
    except BlindPassError as exc:
        problems.append(str(exc))

    problems.extend(_non_reuse_and_locator_problems(doc, paper_doc.get("access_status")))

    if verify_grounding and not problems:
        text_to_check = paper_text
        if text_to_check is None:
            if paper_doc.get("access_status") == "closed_access":
                problems.append("cannot verify blind pass text grounding on closed_access paper without paper_text")
            else:
                from a4b.paper_text import fetch_open_access_text

                text_to_check = fetch_open_access_text(str(paper_doc.get("pmcid") or paper_id), None)[0]
        if text_to_check is not None:
            problems.extend(_blind_pass_grounding_problems(doc, text_to_check))

    try:
        _extract_claims(doc, "blind", repo_root=repo_root)
    except BlindPassError as exc:
        problems.append(str(exc))

    if bp_dir.is_dir() and not bp_dir.is_symlink():
        for sibling in sorted(bp_dir.iterdir()):
            if sibling.resolve() == bpath.resolve() or sibling.suffix != ".yaml":
                continue
            if sibling.is_symlink() or not sibling.is_file():
                continue
            try:
                _, sdoc = _load_yaml_bounded(sibling, MAX_BLIND_PASS_YAML_BYTES)
            except BlindPassError:
                continue
            sprov = sdoc.get("provenance") if isinstance(sdoc, dict) else None
            if isinstance(sprov, dict) and sprov.get("blind_author_id") == prov["blind_author_id"]:
                problems.append(
                    f"duplicate blind_author_id {prov['blind_author_id']} already audited in {sibling.name}"
                )

    return problems


def compare_blind_pass_file(
    paper_dir: Path,
    blind_pass_path: Path,
    *,
    contributor_id: int | None = None,
    allow_no_login: bool = False,
    repo_root: Path | None = None,
    reg: Any = None,
) -> dict[str, Any]:
    """Validate `blind_pass_path` against `paper_dir` and return `compare_claim_sets` output."""
    pdir = Path(paper_dir)
    bpath = Path(blind_pass_path)
    problems = check_blind_pass(
        pdir,
        bpath,
        contributor_id=contributor_id,
        allow_no_login=allow_no_login,
        repo_root=repo_root,
    )
    if problems:
        raise BlindPassError("; ".join(problems))
    _, primary_doc = _load_yaml_bounded(pdir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
    _, blind_doc = _load_yaml_bounded(bpath, MAX_BLIND_PASS_YAML_BYTES)
    return compare_claim_sets(primary_doc, blind_doc, repo_root=repo_root, reg=reg)


def scan_blind_passes(
    papers_root: Path,
    *,
    only_dirs: set[Path] | None = None,
    min_papers: int = DEFAULT_MIN_PAPERS,
    invalid_blind_passes: list[dict[str, str]] | None = None,
    stale_blind_passes: list[dict[str, str]] | None = None,
    unverified_blind_passes: list[dict[str, str]] | None = None,
    verifications_dir: str | Path | None = None,
    require_trusted_verification: bool = True,
    reg: Any = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Scan `blind_passes/*.yaml` under `papers_root` and aggregate per-contributor omission metrics.

    Denominator (`claims_total_union`) is `matched + direction_conflicts + primary_only + blind_only`.
    `omission_rate` (`claims_missed / claims_total_union`, or `0.0` when union is 0) is surfaced
    only once `blind_passes_audited >= min_papers` (default 5 distinct audited papers); below threshold
    it is `None`. Empty passes (`claims: []`), `closed_access` passes, and unverified passes (when
    `require_trusted_verification` is True) are excluded from `blind_passes_audited` and `claims_missed`.
    Stale blind passes (`claims_content_sha256` mismatch or missing primary contributor) are recorded in
    `stale_blind_passes` and excluded from fresh counts. Invalid files are recorded in
    `invalid_blind_passes` when provided, or raise `BlindPassError` otherwise.
    """
    if isinstance(min_papers, bool) or not isinstance(min_papers, int) or min_papers < 1:
        raise BlindPassError(f"min_papers must be an integer >= 1, got {min_papers!r}")

    root = Path(papers_root)
    if only_dirs is not None:
        bp_dirs = sorted(
            d / BLIND_PASSES_DIRNAME
            for d in only_dirs
            if (d / BLIND_PASSES_DIRNAME).exists() or (d / BLIND_PASSES_DIRNAME).is_symlink()
        )
    else:
        bp_dirs = sorted(root.glob(f"*/*/{BLIND_PASSES_DIRNAME}"))

    def _record_invalid(path: Path, reason: str) -> None:
        if invalid_blind_passes is None:
            raise BlindPassError(f"{path}: {reason}")
        invalid_blind_passes.append({"path": str(path), "reason": reason})

    stale_recorded: list[dict[str, str]] = []
    unverified_recorded: list[dict[str, str]] = []

    vdir = resolve_verifications_dir(root, verifications_dir=verifications_dir, repo_root=repo_root)
    contributors: dict[str, dict[str, Any]] = {}
    contributor_papers: dict[str, set[Path]] = {}
    papers: dict[Path, list[dict[str, Any]]] = {}

    for bp_dir in bp_dirs:
        pdir = bp_dir.parent
        if bp_dir.is_symlink():
            _record_invalid(bp_dir, "blind_passes directory must not be a symbolic link")
            continue
        if not bp_dir.is_dir():
            _record_invalid(bp_dir, "blind_passes must be a directory")
            continue

        for bp_path in sorted(bp_dir.iterdir()):
            if bp_path.is_symlink():
                _record_invalid(bp_path, "must not be a symbolic link")
                continue
            if not bp_path.is_file() or bp_path.suffix != ".yaml":
                _record_invalid(bp_path, "must be a regular .yaml file")
                continue

            try:
                bp_raw, bp_doc = _load_yaml_bounded(bp_path, MAX_BLIND_PASS_YAML_BYTES)
                if not isinstance(bp_doc, dict):
                    raise BlindPassError("blind pass document must be a YAML mapping")
                schema_errs = _validate_blind_pass_schema(bp_doc, repo_root=repo_root)
                if schema_errs:
                    raise BlindPassError("; ".join(schema_errs))
                claims_raw, primary_doc = _load_yaml_bounded(pdir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
                _, paper_doc = _load_yaml_bounded(pdir / "paper.yaml", MAX_PAPER_YAML_BYTES)
                if not isinstance(paper_doc, dict):
                    raise BlindPassError(f"{pdir / 'paper.yaml'}: not a mapping")
            except BlindPassError as exc:
                _record_invalid(bp_path, str(exc))
                continue

            fresh = blind_pass_is_current(bp_doc, claims_raw)
            problems = check_blind_pass(pdir, bp_path, allow_no_login=True, repo_root=repo_root)
            if not fresh:
                problems = [
                    p for p in problems if "claims_content_sha256 does not match" not in p
                ]
            if problems:
                _record_invalid(bp_path, "; ".join(problems))
                continue

            if not fresh:
                if stale_blind_passes is not None:
                    stale_blind_passes.append(
                        {"path": str(bp_path), "reason": "claims_content_sha256 does not match the content of claims.yaml"}
                    )
                stale_recorded.append(
                    {"path": str(bp_path), "reason": "claims_content_sha256 does not match the content of claims.yaml"}
                )
                continue

            try:
                primary_login = _entry_contributor_key(
                    {"dir": str(pdir), "paper_id": paper_doc.get("paper_id") or pdir.name, "paper": paper_doc}
                )
            except ValueError as exc:
                _record_invalid(bp_path, str(exc))
                continue

            if primary_login is None:
                if stale_blind_passes is not None:
                    stale_blind_passes.append({"path": str(bp_path), "reason": "paper.yaml names no contributor"})
                else:
                    _record_invalid(bp_path, "paper.yaml names no contributor")
                stale_recorded.append({"path": str(bp_path), "reason": "paper.yaml names no contributor"})
                continue

            if not bp_doc.get("claims"):
                if unverified_blind_passes is not None:
                    unverified_blind_passes.append({"path": str(bp_path), "reason": "empty blind pass (claims: []) is not counted"})
                unverified_recorded.append({"path": str(bp_path), "reason": "empty blind pass (claims: []) is not counted"})
                continue

            access_status = paper_doc.get("access_status")
            if access_status not in (OPEN_ACCESS_REUSE, "free_to_read_no_reuse"):
                if unverified_blind_passes is not None:
                    unverified_blind_passes.append(
                        {"path": str(bp_path), "reason": f"access_status is {access_status!r}; text grounding cannot be verified"}
                    )
                unverified_recorded.append(
                    {"path": str(bp_path), "reason": f"access_status is {access_status!r}; text grounding cannot be verified"}
                )
                continue

            if require_trusted_verification:
                paper_id = str(paper_doc.get("paper_id") or pdir.name)
                bp_sha = hashlib.sha256(bp_raw).hexdigest()
                try:
                    verified_files = read_blind_pass_verifications(
                        paper_id,
                        vdir,
                        bp_hashes={bp_path.name: bp_sha},
                        claims_raw=claims_raw,
                        access_status=access_status,
                    )
                except ValueError as exc:
                    if unverified_blind_passes is not None:
                        unverified_blind_passes.append({"path": str(bp_path), "reason": str(exc)})
                    unverified_recorded.append({"path": str(bp_path), "reason": str(exc)})
                    continue
                if bp_path.name not in verified_files:
                    if unverified_blind_passes is not None:
                        unverified_blind_passes.append(
                            {"path": str(bp_path), "reason": "blind pass text grounding has not been verified in trusted_verifications"}
                        )
                    unverified_recorded.append(
                        {"path": str(bp_path), "reason": "blind pass text grounding has not been verified in trusted_verifications"}
                    )
                    continue

            try:
                comparison = compare_claim_sets(primary_doc, bp_doc, repo_root=repo_root, reg=reg)
            except BlindPassError as exc:
                _record_invalid(bp_path, str(exc))
                continue

            summary = comparison["summary"]
            group = primary_login.casefold()
            row = contributors.setdefault(
                group,
                {
                    "contributor": primary_login,
                    "blind_passes_audited": 0,
                    "claims_missed": 0,
                    "blind_only_raw": 0,
                    "blind_only_deduped": 0,
                    "blind_only_capped_by_sentence": 0,
                    "blind_only_capped_by_primary": 0,
                    "claims_total_union": 0,
                    "omission_rate": None,
                },
            )
            contributor_papers.setdefault(group, set()).add(pdir.resolve())
            row["blind_passes_audited"] = len(contributor_papers[group])
            row["claims_missed"] += int(summary["blind_only"])
            row["blind_only_raw"] += int(summary["blind_only_raw"])
            row["blind_only_deduped"] += int(summary["blind_only_deduped"])
            row["blind_only_capped_by_sentence"] += int(summary["blind_only_capped_by_sentence"])
            row["blind_only_capped_by_primary"] += int(summary["blind_only_capped_by_primary"])
            row["claims_total_union"] += int(summary["total_unique_findings"])

            prov = bp_doc["provenance"]
            papers.setdefault(pdir.resolve(), []).append(
                {
                    "blind_author": prov["blind_author"],
                    "blind_author_id": prov["blind_author_id"],
                    "model": prov["model"],
                    "file": bp_path.name,
                    "summary": summary,
                }
            )

    for row in contributors.values():
        if row["blind_passes_audited"] >= min_papers:
            total = row["claims_total_union"]
            row["omission_rate"] = (row["claims_missed"] / total) if total else 0.0
        else:
            row["omission_rate"] = None

    return {
        "contributors": dict(sorted(contributors.items())),
        "papers": papers,
        "min_papers": min_papers,
        "stale_blind_passes": stale_recorded,
        "unverified_blind_passes": unverified_recorded,
        "summary": {
            "passes_counted": sum(len(v) for v in papers.values()),
            "blind_only": sum(r["claims_missed"] for r in contributors.values()),
            "blind_only_raw": sum(r["blind_only_raw"] for r in contributors.values()),
            "blind_only_deduped": sum(r["blind_only_deduped"] for r in contributors.values()),
            "blind_only_capped_by_sentence": sum(r["blind_only_capped_by_sentence"] for r in contributors.values()),
            "blind_only_capped_by_primary": sum(r["blind_only_capped_by_primary"] for r in contributors.values()),
        },
    }
