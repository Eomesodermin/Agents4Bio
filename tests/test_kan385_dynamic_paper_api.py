"""Tests for dynamic SQLite-backed /api/papers, /api/paper/{pmcid}, and /api/contributor/{handle} routes."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.map_sqlite import MAP_SQLITE_SCHEMA_VERSION, _create_schema  # noqa: E402
from a4b.server import create_app  # noqa: E402
from a4b.server.fts import InvalidQueryError, assert_no_quote_fields, build_fts_index  # noqa: E402
from a4b.server.paper_api import (  # noqa: E402
    get_contributor,
    get_paper,
    list_papers,
    validate_limit,
    validate_offset,
)

SENTINEL_SUMMARY = "PRIVATE_EVIDENCE_SUMMARY_MUST_NOT_LEAK"


def _build_synth_db(db_path: Path, *, include_evidence_summary: bool = False) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        _create_schema(conn)
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                MAP_SQLITE_SCHEMA_VERSION,
                "2026-12-01T00:00:00Z",
                "abcdef1",
                4,
                5,
                3,
                2,
                1,
                1,
                1,
                0,
                "CC BY 4.0",
            ),
        )
        papers = [
            (
                "PMC9900001",
                "Alpha pathway in liver cells",
                "Synth J Bio",
                2024,
                "10.1000/alpha.1",
                "10000001",
                "PMC9900001",
                "https://example.org/PMC9900001",
                "0.3",
                "open_access_reuse",
                "CC-BY-4.0",
                0,
                "alice-bio",
                "papers/PMC9900/PMC9900001",
                2,
                "2026-11-10T12:00:00Z",
            ),
            (
                "PMC9900002",
                "Beta response reaches 100% saturation",
                "Synth J Med",
                2026,
                "10.1000/beta.2",
                "10000002",
                "PMC9900002",
                "https://example.org/PMC9900002",
                "0.3",
                "open_access_reuse",
                "CC-BY-4.0",
                0,
                "alice-bio",
                "papers/PMC9900/PMC9900002",
                1,
                "2026-11-20T12:00:00Z",
            ),
            (
                "PMC9900003",
                "Gamma marker_alpha expression study",
                "Synth J Gen",
                2022,
                "10.1000/gamma.3",
                "10000003",
                "PMC9900003",
                "https://example.org/PMC9900003",
                "0.3",
                "open_access_reuse",
                "CC-BY-4.0",
                1,
                "bob-lab",
                "papers/PMC9900/PMC9900003",
                2,
                "2026-11-15T12:00:00Z",
            ),
            (
                "PMC99000010",
                "Delta prefix collision control paper",
                "Synth J Ctrl",
                2025,
                "10.1000/delta.10",
                "10000010",
                "PMC99000010",
                "https://example.org/PMC99000010",
                "0.3",
                "open_access_reuse",
                "CC-BY-4.0",
                0,
                "bob-lab",
                "papers/PMC9900/PMC99000010",
                0,
                "2026-11-01T12:00:00Z",
            ),
        ]
        conn.executemany(
            "INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            papers,
        )
        nodes = [
            ("gene:SYNTH_A", "HGNC:999001", "SYNTH_A", "gene", "Gene", "HGNC", "NCBITaxon:9606", 1, 3, 2, "HGNC", "gene"),
            ("gene:SYNTH_B", "HGNC:999002", "SYNTH_B", "gene", "Gene", "HGNC", "NCBITaxon:9606", 1, 2, 2, "HGNC", "gene"),
            ("disease:MONDO:0099999", "MONDO:0099999", "Synth Condition", "disease", "Disease", "MONDO", None, 1, 3, 2, "MONDO", "disease"),
        ]
        conn.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", nodes)
        ev = SENTINEL_SUMMARY if include_evidence_summary else None
        claims = [
            (
                "PMC9900001.c02", "PMC9900001", "biological", "qualitative_result",
                "gene:SYNTH_A", "increases", "increases", "increases", "increase", "Increase",
                "disease:MONDO:0099999", "significant", "Significant", "k1", "NCBITaxon:9606",
                "MONDO:0099999", "liver", "hepatocyte", '{"taxon":"NCBITaxon:9606"}', '["GSE00001"]',
                ev, "verified", "Verified", "Results", "Figure 2", "controlled_laboratory_experiment",
            ),
            (
                "PMC9900001.c01", "PMC9900001", "biological", "qualitative_result",
                "gene:SYNTH_A", "activates", "activates", "regulates", "increase", "Increase",
                "gene:SYNTH_B", "significant", "Significant", "k2", "NCBITaxon:9606",
                None, "liver", None, '{"taxon":"NCBITaxon:9606"}', '["GSE00001","GSE00002"]',
                ev, "verified", "Verified", "Results", "Figure 1", "controlled_laboratory_experiment",
            ),
            (
                "PMC9900002.c01", "PMC9900002", "biological", "qualitative_result",
                "gene:SYNTH_B", "decreases", "decreases", "decreases", "decrease", "Decrease",
                "disease:MONDO:0099999", "not_significant", "Not significant", "k3", "NCBITaxon:9606",
                "MONDO:0099999", None, None, "{}", "[]",
                ev, "unverified", "Unverified", "Discussion", None, None,
            ),
            (
                "PMC9900003.c01", "PMC9900003", "biological", "qualitative_result",
                "gene:SYNTH_A", "increases", "increases", "increases", "increase", "Increase",
                "disease:MONDO:0099999", "significant", "Significant", "k1", "NCBITaxon:9606",
                "MONDO:0099999", None, None, "{}", "[]",
                ev, "verified", "Verified", "Results", None, None,
            ),
            (
                "PMC9900003.c02", "PMC9900003", "biological", "qualitative_result",
                "gene:SYNTH_B", "activates", "activates", "regulates", "increase", "Increase",
                "gene:SYNTH_A", "significant", "Significant", "k4", "NCBITaxon:9606",
                None, None, None, "{}", "[]",
                ev, "verified", "Verified", "Results", None, None,
            ),
        ]
        conn.executemany(
            "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            claims,
        )
        conn.execute(
            "INSERT INTO claim_diseases VALUES (?,?)",
            ("PMC9900001.c02", "MONDO:0099999"),
        )
        conn.executemany(
            "INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (1, "k1", "gene:SYNTH_A", "disease:MONDO:0099999", 1, "increases", "increases", "edge", "increase", 1, '["increase"]', "independent", 2, 2, '["PMC9900001","PMC9900003"]', "{}"),
                (2, "k2", "gene:SYNTH_A", "gene:SYNTH_B", 1, "regulates", "regulates", "single_claim", "increase", 1, '["increase"]', "single_paper", 1, 1, '["PMC9900001"]', "{}"),
            ],
        )
        conn.execute(
            "INSERT INTO method_performance_claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "PMC9900001.mp01", "PMC9900001", "SynthTool", "1.0", "BaselineTool", "0.9",
                "outperforms", "cell type labeling", "CL:0000182", "hepatocyte", "OBI:0002631",
                "significant", "held_out_dataset", "ctx1", 2, "verified", "Verified",
            ),
        )
        conn.executemany(
            "INSERT INTO two_paper_edges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "e1", "strict", "gene:SYNTH_A", "disease:MONDO:0099999", "SYNTH_A", "Synth Condition",
                    1, "increases", "increases", "{}", 2, 2, 2, '["PMC9900001","PMC9900003"]', "[]",
                    '["increase"]', 1, "agree", '{"increase":2}', "independent", "[]", 1, "supported", "{}",
                ),
                (
                    "e2", "strict", "gene:SYNTH_B", "disease:MONDO:0099999", "SYNTH_B", "Synth Condition",
                    1, "decreases", "decreases", "{}", 2, 2, 2, '["PMC99000010","PMC9900002"]', "[]",
                    '["decrease"]', 1, "agree", '{"decrease":2}', "independent", "[]", 1, "supported", "{}",
                ),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _make_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "bundle"
    site_dir = bundle / "site"
    map_dir = bundle / "map"
    site_dir.mkdir(parents=True)
    map_dir.mkdir(parents=True)
    (site_dir / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    db_path = map_dir / "a4b_map.sqlite"
    _build_synth_db(db_path, include_evidence_summary=False)
    build_fts_index(db_path, map_dir / "a4b_map_fts.sqlite")
    return bundle


def _assert_no_forbidden_keys_or_sentinel(payload: Any) -> None:
    assert_no_quote_fields(payload)
    serialized = json.dumps(payload)
    assert SENTINEL_SUMMARY not in serialized
    assert '"evidence_summary"' not in serialized
    assert '"quote"' not in serialized


def test_list_papers_pagination_sort_and_filters(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    client = TestClient(create_app(bundle))

    resp = client.get("/api/papers?limit=2&offset=0&sort=recent")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"
    data = resp.json()
    _assert_no_forbidden_keys_or_sentinel(data)
    assert data["total"] == 4
    assert data["limit"] == 2
    assert data["offset"] == 0
    assert [p["paper_id"] for p in data["papers"]] == ["PMC9900002", "PMC9900003"]

    page2 = client.get("/api/papers?limit=2&offset=2&sort=recent").json()
    assert [p["paper_id"] for p in page2["papers"]] == ["PMC9900001", "PMC99000010"]

    by_claims = client.get("/api/papers?sort=claims").json()
    assert [p["paper_id"] for p in by_claims["papers"]] == [
        "PMC9900001",
        "PMC9900003",
        "PMC9900002",
        "PMC99000010",
    ]

    by_year = client.get("/api/papers?sort=year").json()
    assert [p["paper_id"] for p in by_year["papers"]] == [
        "PMC9900002",
        "PMC99000010",
        "PMC9900001",
        "PMC9900003",
    ]

    contrib = client.get("/api/papers?contributor=ALICE-BIO").json()
    assert contrib["total"] == 2
    assert {p["paper_id"] for p in contrib["papers"]} == {"PMC9900001", "PMC9900002"}

    # Wildcard escaping: literal '%' and '_' must not act as SQL LIKE wildcards.
    pct = client.get("/api/papers", params={"q": "100%"}).json()
    assert [p["paper_id"] for p in pct["papers"]] == ["PMC9900002"]

    only_pct = client.get("/api/papers", params={"q": "%"}).json()
    assert [p["paper_id"] for p in only_pct["papers"]] == ["PMC9900002"]

    underscore = client.get("/api/papers", params={"q": "marker_alpha"}).json()
    assert [p["paper_id"] for p in underscore["papers"]] == ["PMC9900003"]

    no_wildcard_match = client.get("/api/papers", params={"q": "markerXalpha"}).json()
    assert no_wildcard_match["total"] == 0
    assert no_wildcard_match["papers"] == []

    empty = client.get("/api/papers", params={"q": "nonexistent_term_xyz"}).json()
    assert empty == {"total": 0, "limit": 25, "offset": 0, "sort": "recent", "papers": []}


def test_get_paper_full_payload_and_privacy(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    client = TestClient(create_app(bundle))

    resp = client.get("/api/paper/PMC9900001")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"
    data = resp.json()
    _assert_no_forbidden_keys_or_sentinel(data)

    assert data["paper_id"] == "PMC9900001"
    assert data["title"] == "Alpha pathway in liver cells"
    assert data["contributor_handle"] == "alice-bio"
    assert data["retracted"] is False
    # Claims ordered by claim_id
    assert [c["claim_id"] for c in data["claims"]] == ["PMC9900001.c01", "PMC9900001.c02"]
    assert data["claims"][0]["dataset_ids"] == ["GSE00001", "GSE00002"]
    assert data["claims"][0]["context"] == {"taxon": "NCBITaxon:9606"}
    assert set(data["nodes"]) == {"gene:SYNTH_A", "gene:SYNTH_B", "disease:MONDO:0099999"}
    assert len(data["method_performance_claims"]) == 1
    assert data["method_performance_claims"][0]["method_label"] == "SynthTool"
    # Only e1 references PMC9900001; e2 references PMC99000010 (exact ID check).
    assert data["two_paper_edge_count"] == 1
    assert [e["edge_key"] for e in data["two_paper_edges"]] == ["e1"]

    # Direct helper check against DB that actually has evidence_summary populated.
    dirty_db = tmp_path / "dirty_map.sqlite"
    _build_synth_db(dirty_db, include_evidence_summary=True)
    dirty_paper = get_paper(dirty_db, "PMC9900001")
    assert dirty_paper is not None
    _assert_no_forbidden_keys_or_sentinel(dirty_paper)

    assert client.get("/api/paper/bad-id").status_code == 400
    assert client.get("/api/paper/PMC99999999").status_code == 404


def test_get_paper_handles_optional_tables_missing(tmp_path: Path) -> None:
    db_path = tmp_path / "minimal_tables.sqlite"
    _build_synth_db(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DROP TABLE method_performance_claims")
        conn.execute("DROP TABLE two_paper_edges")
        conn.commit()
    finally:
        conn.close()

    data = get_paper(db_path, "PMC9900001")
    assert data is not None
    assert data["method_performance_claims"] == []
    assert data["two_paper_edge_count"] == 0
    assert data["two_paper_edges"] == []


def test_get_contributor_summary_and_validation(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    client = TestClient(create_app(bundle))

    resp = client.get("/api/contributor/alice-bio?limit=1&offset=0")
    assert resp.status_code == 200
    data = resp.json()
    _assert_no_forbidden_keys_or_sentinel(data)
    assert data["contributor_handle"] == "alice-bio"
    assert data["paper_count"] == 2
    assert data["total_claims"] == 3
    assert data["limit"] == 1
    assert data["offset"] == 0
    assert [p["paper_id"] for p in data["papers"]] == ["PMC9900002"]

    page2 = client.get("/api/contributor/ALICE-BIO?limit=1&offset=1").json()
    assert page2["contributor_handle"] == "alice-bio"
    assert [p["paper_id"] for p in page2["papers"]] == ["PMC9900001"]

    assert client.get("/api/contributor/-bad-handle").status_code == 400
    assert client.get(f"/api/contributor/{'a' * 40}").status_code == 400
    assert client.get("/api/contributor/nobody-here").status_code == 404


def test_sql_injection_and_parameter_validation_fail_closed(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    client = TestClient(create_app(bundle))

    # Injection payloads in q return 0 rows safely.
    inj_q = client.get("/api/papers", params={"q": "' OR '1'='1' --"})
    assert inj_q.status_code == 200
    assert inj_q.json()["total"] == 0

    # Injection payloads in contributor, sort, pmcid, handle return 400.
    assert client.get("/api/papers", params={"contributor": "alice' OR '1'='1"}).status_code == 400
    assert client.get("/api/papers", params={"sort": "recent; DROP TABLE papers"}).status_code == 400
    assert client.get("/api/paper/PMC9900001' OR '1'='1").status_code == 400
    assert client.get("/api/contributor/alice' OR '1'='1").status_code == 400

    # Limit/offset bounds & type checks.
    for bad in ("0", "-1", "101", "abc", "true"):
        assert client.get("/api/papers", params={"limit": bad}).status_code == 400
    for bad in ("-1", "xyz", "1.5"):
        assert client.get("/api/papers", params={"offset": bad}).status_code == 400
    assert client.get("/api/papers", params={"q": "x" * 201}).status_code == 400

    with pytest.raises(InvalidQueryError):
        validate_limit(True)
    with pytest.raises(InvalidQueryError):
        validate_offset(False)

    db_path = bundle / "map" / "a4b_map.sqlite"
    assert list_papers(db_path)["total"] == 4
    assert get_contributor(db_path, "bob-lab")["total_claims"] == 2  # type: ignore[index]


def test_disable_api_and_head_requests(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)

    disabled_client = TestClient(create_app(bundle, enable_api=False))
    for path in ("/api/papers", "/api/paper/PMC9900001", "/api/contributor/alice-bio"):
        assert disabled_client.get(path).status_code == 404
        assert disabled_client.head(path).status_code == 404

    enabled_client = TestClient(create_app(bundle))
    for path in ("/api/papers", "/api/paper/PMC9900001", "/api/contributor/alice-bio"):
        head_resp = enabled_client.head(path)
        assert head_resp.status_code == 200
        assert head_resp.content == b""
