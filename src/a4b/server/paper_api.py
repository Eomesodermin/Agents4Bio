"""Read-only SQLite query helpers for dynamic `/api/papers`, `/api/paper/{pmcid}`, and `/api/contributor/{handle}` routes."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from a4b.server.fts import (
    MAX_QUERY_LEN,
    PROGRESS_HANDLER_STEPS,
    QUERY_TIMEOUT_SECONDS,
    InvalidQueryError,
    assert_no_quote_fields,
    open_ro_immutable,
    run_with_progress_timeout,
)
from a4b.server.node_ids import has_unsafe_text_chars

PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
HANDLE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_UINT_RE = re.compile(r"^[0-9]+$")

DEFAULT_LIMIT = 25
MIN_LIMIT = 1
MAX_LIMIT = 100
MAX_OFFSET = 1_000_000
_IN_BATCH_SIZE = 500

ALLOWED_SORTS: dict[str, str] = {
    "recent": "ORDER BY (added_at IS NULL) ASC, added_at DESC, paper_id ASC",
    "claims": "ORDER BY claim_count DESC, paper_id ASC",
    "year": "ORDER BY (year IS NULL) ASC, year DESC, paper_id ASC",
}

_PAPER_SELECT_COLS = (
    "paper_id, title, journal, year, doi, pmid, pmcid, url, "
    "schema_version, access_status, license, retracted, "
    "contributor_handle, claim_count, added_at"
)

_CLAIM_SELECT_COLS = (
    "claim_id, paper_id, claim_kind, claim_type, subject_id, "
    "predicate, predicate_label, predicate_family, direction, direction_label, "
    "object_id, significance, significance_label, link_key, taxon, "
    "disease_context, tissue_context, cell_type_context, "
    "context_json, dataset_ids_json, "
    "verification_status, verification_status_label, "
    "locator_section, locator_figure_or_table, study_design"
)

_NODE_SELECT_COLS = (
    "node_id, registry_id, label, kind, kind_label, namespace, taxon, "
    "has_registry_id, claim_count, paper_count, registry_source, registry_type"
)

_MP_CLAIM_SELECT_COLS = (
    "claim_id, paper_id, method_label, method_version, comparator_label, "
    "comparator_version, comparison_outcome, task_label, target_entity_id, "
    "target_entity_label, assay_ref, significance, evaluation_split, "
    "context_id, dataset_count, verification_status, verification_status_label"
)

_TWO_PAPER_EDGE_SELECT_COLS = (
    "edge_key, edge_kind, source_id, target_id, source_label, target_label, "
    "directed, predicate_family, predicate_family_label, claim_count, "
    "paper_count, independent_paper_count, paper_ids_json, "
    "directions_agree, direction_status, independence_rule, "
    "recomputed_supported, recomputed_status"
)


def validate_pmcid_param(raw_pmcid: str | None) -> str:
    """Validate a PMCID route parameter against `^PMC[0-9]{1,12}$`."""
    if not isinstance(raw_pmcid, str) or not PMCID_RE.fullmatch(raw_pmcid):
        raise InvalidQueryError("invalid pmcid; expected PMC followed by 1-12 digits")
    return raw_pmcid


def validate_handle(raw_handle: str | None) -> str:
    """Validate a GitHub contributor handle against standard login syntax."""
    if not isinstance(raw_handle, str) or not HANDLE_RE.fullmatch(raw_handle):
        raise InvalidQueryError("invalid contributor handle")
    return raw_handle


def validate_limit(raw_limit: str | int | None, *, default: int = DEFAULT_LIMIT) -> int:
    """Validate pagination `limit` as an integer in `[1, 100]`."""
    if raw_limit is None or raw_limit == "":
        return default
    if isinstance(raw_limit, bool):
        raise InvalidQueryError("invalid limit")
    if isinstance(raw_limit, int):
        val = raw_limit
    elif isinstance(raw_limit, str):
        s = raw_limit.strip()
        if not _UINT_RE.fullmatch(s):
            raise InvalidQueryError("invalid limit")
        val = int(s)
    else:
        raise InvalidQueryError("invalid limit")
    if val < MIN_LIMIT or val > MAX_LIMIT:
        raise InvalidQueryError(f"limit must be between {MIN_LIMIT} and {MAX_LIMIT}")
    return val


def validate_offset(raw_offset: str | int | None, *, default: int = 0) -> int:
    """Validate pagination `offset` as a non-negative integer within bounds."""
    if raw_offset is None or raw_offset == "":
        return default
    if isinstance(raw_offset, bool):
        raise InvalidQueryError("invalid offset")
    if isinstance(raw_offset, int):
        val = raw_offset
    elif isinstance(raw_offset, str):
        s = raw_offset.strip()
        if not _UINT_RE.fullmatch(s):
            raise InvalidQueryError("invalid offset")
        val = int(s)
    else:
        raise InvalidQueryError("invalid offset")
    if val < 0 or val > MAX_OFFSET:
        raise InvalidQueryError(f"offset must be between 0 and {MAX_OFFSET}")
    return val


def validate_sort(raw_sort: str | None) -> str:
    """Validate `sort` against strict allowlist (`recent`, `claims`, `year`)."""
    if raw_sort is None or raw_sort == "":
        return "recent"
    if not isinstance(raw_sort, str) or raw_sort not in ALLOWED_SORTS:
        raise InvalidQueryError("invalid sort; expected recent, claims, or year")
    return raw_sort


def validate_substring_query(raw_q: str | None) -> str | None:
    """Validate optional substring filter `q` (<= 200 chars, no control chars)."""
    if raw_q is None:
        return None
    if not isinstance(raw_q, str):
        raise InvalidQueryError("invalid query")
    if len(raw_q) > MAX_QUERY_LEN:
        raise InvalidQueryError(f"query exceeds {MAX_QUERY_LEN} character limit")
    if has_unsafe_text_chars(raw_q):
        raise InvalidQueryError("query contains invalid control characters")
    cleaned = raw_q.strip()
    return cleaned if cleaned else None


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _table_exists(conn: Any, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _paper_row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "paper_id": str(row["paper_id"]),
        "title": str(row["title"]),
        "journal": row["journal"],
        "year": int(row["year"]) if row["year"] is not None else None,
        "doi": row["doi"],
        "pmid": row["pmid"],
        "pmcid": row["pmcid"],
        "url": row["url"],
        "schema_version": row["schema_version"],
        "access_status": row["access_status"],
        "license": row["license"],
        "retracted": bool(row["retracted"]),
        "contributor_handle": row["contributor_handle"],
        "claim_count": int(row["claim_count"]),
        "added_at": row["added_at"],
    }


def _claim_row_to_dict(row: Any) -> dict[str, Any]:
    raw_ctx = row["context_json"]
    raw_ds = row["dataset_ids_json"]
    return {
        "claim_id": str(row["claim_id"]),
        "paper_id": str(row["paper_id"]),
        "claim_kind": str(row["claim_kind"]),
        "claim_type": str(row["claim_type"]),
        "subject_id": str(row["subject_id"]),
        "predicate": str(row["predicate"]),
        "predicate_label": str(row["predicate_label"]),
        "predicate_family": str(row["predicate_family"]),
        "direction": str(row["direction"]),
        "direction_label": str(row["direction_label"]),
        "object_id": str(row["object_id"]),
        "significance": row["significance"],
        "significance_label": str(row["significance_label"]),
        "link_key": str(row["link_key"]),
        "taxon": row["taxon"],
        "disease_context": row["disease_context"],
        "tissue_context": row["tissue_context"],
        "cell_type_context": row["cell_type_context"],
        "context": json.loads(raw_ctx) if raw_ctx else {},
        "dataset_ids": json.loads(raw_ds) if raw_ds else [],
        "verification_status": str(row["verification_status"]),
        "verification_status_label": str(row["verification_status_label"]),
        "locator_section": row["locator_section"],
        "locator_figure_or_table": row["locator_figure_or_table"],
        "study_design": row["study_design"],
    }


def _node_row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "node_id": str(row["node_id"]),
        "registry_id": row["registry_id"],
        "label": str(row["label"]),
        "kind": str(row["kind"]),
        "kind_label": str(row["kind_label"]),
        "namespace": row["namespace"],
        "taxon": row["taxon"],
        "has_registry_id": bool(row["has_registry_id"]),
        "claim_count": int(row["claim_count"]),
        "paper_count": int(row["paper_count"]),
        "registry_source": row["registry_source"],
        "registry_type": row["registry_type"],
    }


def _mp_claim_row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "claim_id": str(row["claim_id"]),
        "paper_id": str(row["paper_id"]),
        "method_label": str(row["method_label"]),
        "method_version": row["method_version"],
        "comparator_label": row["comparator_label"],
        "comparator_version": row["comparator_version"],
        "comparison_outcome": str(row["comparison_outcome"]),
        "task_label": str(row["task_label"]),
        "target_entity_id": row["target_entity_id"],
        "target_entity_label": row["target_entity_label"],
        "assay_ref": row["assay_ref"],
        "significance": str(row["significance"]),
        "evaluation_split": str(row["evaluation_split"]),
        "context_id": str(row["context_id"]),
        "dataset_count": int(row["dataset_count"]) if row["dataset_count"] is not None else None,
        "verification_status": str(row["verification_status"]),
        "verification_status_label": str(row["verification_status_label"]),
    }


def _two_paper_edge_row_to_dict(row: Any, paper_ids: list[str]) -> dict[str, Any]:
    return {
        "edge_key": str(row["edge_key"]),
        "edge_kind": str(row["edge_kind"]),
        "source_id": str(row["source_id"]),
        "target_id": str(row["target_id"]),
        "source_label": str(row["source_label"]),
        "target_label": str(row["target_label"]),
        "directed": bool(row["directed"]),
        "predicate_family": str(row["predicate_family"]),
        "predicate_family_label": str(row["predicate_family_label"]),
        "claim_count": int(row["claim_count"]),
        "paper_count": int(row["paper_count"]),
        "independent_paper_count": int(row["independent_paper_count"]),
        "paper_ids": paper_ids,
        "directions_agree": bool(row["directions_agree"]),
        "direction_status": str(row["direction_status"]),
        "independence_rule": str(row["independence_rule"]),
        "recomputed_supported": bool(row["recomputed_supported"]),
        "recomputed_status": str(row["recomputed_status"]),
    }


def list_papers(
    db_path: Path,
    *,
    q: str | None = None,
    contributor: str | None = None,
    sort: str | None = "recent",
    limit: str | int | None = DEFAULT_LIMIT,
    offset: str | int | None = 0,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> dict[str, Any]:
    """List papers from `a4b_map.sqlite` with filtering, allowlisted sorting, and pagination."""
    clean_q = validate_substring_query(q)
    clean_contributor = (
        validate_handle(contributor)
        if contributor is not None and contributor != ""
        else None
    )
    clean_sort = validate_sort(sort)
    clean_limit = validate_limit(limit)
    clean_offset = validate_offset(offset)
    order_sql = ALLOWED_SORTS[clean_sort]

    where_clauses: list[str] = []
    params: list[Any] = []
    if clean_q is not None:
        pat = f"%{_escape_like(clean_q)}%"
        where_clauses.append(
            "(title LIKE ? ESCAPE '\\' OR paper_id LIKE ? ESCAPE '\\' "
            "OR journal LIKE ? ESCAPE '\\' OR doi LIKE ? ESCAPE '\\' "
            "OR pmcid LIKE ? ESCAPE '\\')"
        )
        params.extend([pat, pat, pat, pat, pat])
    if clean_contributor is not None:
        where_clauses.append("LOWER(contributor_handle) = LOWER(?)")
        params.append(clean_contributor)

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    conn = open_ro_immutable(db_path)
    try:
        def _run() -> dict[str, Any]:
            total_row = conn.execute(f"SELECT COUNT(*) FROM papers {where_sql}", params).fetchone()
            total = int(total_row[0]) if total_row is not None else 0
            rows = conn.execute(
                f"SELECT {_PAPER_SELECT_COLS} FROM papers {where_sql} {order_sql} LIMIT ? OFFSET ?",
                [*params, clean_limit, clean_offset],
            ).fetchall()
            return {
                "total": total,
                "limit": clean_limit,
                "offset": clean_offset,
                "sort": clean_sort,
                "papers": [_paper_row_to_dict(r) for r in rows],
            }

        payload = run_with_progress_timeout(conn, _run, timeout_seconds=timeout_seconds, steps=progress_steps)
    finally:
        conn.close()

    assert_no_quote_fields(payload)
    return payload


def get_paper(
    db_path: Path,
    pmcid: str,
    *,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> dict[str, Any] | None:
    """Return full quote-free metadata, claims, referenced nodes, and optional companion rows for a paper."""
    clean_pmcid = validate_pmcid_param(pmcid)

    conn = open_ro_immutable(db_path)
    try:
        def _run() -> dict[str, Any] | None:
            paper_row = conn.execute(
                f"SELECT {_PAPER_SELECT_COLS} FROM papers "
                "WHERE paper_id = ? OR pmcid = ? "
                "ORDER BY CASE WHEN paper_id = ? THEN 0 ELSE 1 END LIMIT 1",
                (clean_pmcid, clean_pmcid, clean_pmcid),
            ).fetchone()
            if paper_row is None:
                return None

            paper_id = str(paper_row["paper_id"])
            claim_rows = conn.execute(
                f"SELECT {_CLAIM_SELECT_COLS} FROM claims WHERE paper_id = ? ORDER BY claim_id ASC",
                (paper_id,),
            ).fetchall()
            claims = [_claim_row_to_dict(r) for r in claim_rows]

            node_ids = sorted({c["subject_id"] for c in claims} | {c["object_id"] for c in claims})
            nodes: dict[str, dict[str, Any]] = {}
            for i in range(0, len(node_ids), _IN_BATCH_SIZE):
                chunk = node_ids[i : i + _IN_BATCH_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                node_rows = conn.execute(
                    f"SELECT {_NODE_SELECT_COLS} FROM nodes WHERE node_id IN ({placeholders}) ORDER BY node_id ASC",
                    chunk,
                ).fetchall()
                for nr in node_rows:
                    nd = _node_row_to_dict(nr)
                    nodes[nd["node_id"]] = nd

            mp_claims: list[dict[str, Any]] = []
            if _table_exists(conn, "method_performance_claims"):
                mp_rows = conn.execute(
                    f"SELECT {_MP_CLAIM_SELECT_COLS} FROM method_performance_claims "
                    "WHERE paper_id = ? ORDER BY claim_id ASC",
                    (paper_id,),
                ).fetchall()
                mp_claims = [_mp_claim_row_to_dict(r) for r in mp_rows]

            two_paper_edges: list[dict[str, Any]] = []
            if _table_exists(conn, "two_paper_edges"):
                like_pat = f'%"{_escape_like(paper_id)}"%'
                edge_rows = conn.execute(
                    f"SELECT {_TWO_PAPER_EDGE_SELECT_COLS} FROM two_paper_edges "
                    "WHERE paper_ids_json LIKE ? ESCAPE '\\' ORDER BY edge_key ASC",
                    (like_pat,),
                ).fetchall()
                for er in edge_rows:
                    pids = [str(p) for p in json.loads(er["paper_ids_json"])]
                    if paper_id in pids:
                        two_paper_edges.append(_two_paper_edge_row_to_dict(er, pids))

            result = _paper_row_to_dict(paper_row)
            result["claims"] = claims
            result["nodes"] = nodes
            result["method_performance_claims"] = mp_claims
            result["two_paper_edge_count"] = len(two_paper_edges)
            result["two_paper_edges"] = two_paper_edges
            return result

        payload = run_with_progress_timeout(conn, _run, timeout_seconds=timeout_seconds, steps=progress_steps)
    finally:
        conn.close()

    if payload is not None:
        assert_no_quote_fields(payload)
    return payload


def get_contributor(
    db_path: Path,
    handle: str,
    *,
    limit: str | int | None = DEFAULT_LIMIT,
    offset: str | int | None = 0,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> dict[str, Any] | None:
    """Return summary counts and paginated papers for a contributor handle (case-insensitive match)."""
    clean_handle = validate_handle(handle)
    clean_limit = validate_limit(limit)
    clean_offset = validate_offset(offset)

    conn = open_ro_immutable(db_path)
    try:
        def _run() -> dict[str, Any] | None:
            agg_row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(claim_count), 0), MIN(contributor_handle) "
                "FROM papers WHERE LOWER(contributor_handle) = LOWER(?)",
                (clean_handle,),
            ).fetchone()
            paper_count = int(agg_row[0]) if agg_row is not None else 0
            if paper_count == 0:
                return None
            total_claims = int(agg_row[1]) if agg_row is not None else 0
            stored_handle = str(agg_row[2]) if agg_row is not None and agg_row[2] is not None else clean_handle

            rows = conn.execute(
                f"SELECT {_PAPER_SELECT_COLS} FROM papers "
                "WHERE LOWER(contributor_handle) = LOWER(?) "
                f"{ALLOWED_SORTS['recent']} LIMIT ? OFFSET ?",
                (clean_handle, clean_limit, clean_offset),
            ).fetchall()
            return {
                "contributor_handle": stored_handle,
                "paper_count": paper_count,
                "total_claims": total_claims,
                "limit": clean_limit,
                "offset": clean_offset,
                "papers": [_paper_row_to_dict(r) for r in rows],
            }

        payload = run_with_progress_timeout(conn, _run, timeout_seconds=timeout_seconds, steps=progress_steps)
    finally:
        conn.close()

    if payload is not None:
        assert_no_quote_fields(payload)
    return payload
