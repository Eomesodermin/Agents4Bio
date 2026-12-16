"""KAN-165: Lab Server direct submission fast-path, isolated batch flusher, and `a4b submit-api` tests."""

from __future__ import annotations

import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest
import uvicorn
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "server"))

from a4b import cli as a4b_cli  # noqa: E402
from a4b.grounding import canonical_sentence_sha256, canonical_short_anchor  # noqa: E402
from a4b.server import create_app  # noqa: E402
from a4b.server.submit import (  # noqa: E402
    MAX_PAPERS_PER_REQUEST,
    MAX_SUBMIT_BODY_BYTES,
    SubmitAuthError,
    SubmitAuthUnavailableError,
    SubmitService,
    default_github_token_verifier,
)
from a4b.submit_api import SubmitApiError, sanitize_terminal_text, stage_paper_dir, submit_api_dirs  # noqa: E402
import flush_submissions  # noqa: E402
from conftest import init_git_repo, run_git  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A, patch_registry_load  # noqa: E402


COMMIT_A = "a" * 40
TEST_SECRET_TOKEN = "ghp_secret_test_token_value_9988776655"
TEST_USER_ID = 424242
TEST_LOGIN = "alice-bio"


@pytest.fixture(autouse=True)
def _offline_and_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_connect = socket.socket.connect

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else None
        if host in {"127.0.0.1", "::1", "localhost"}:
            return orig_connect(self, address)
        raise RuntimeError(f"tests must not touch external network: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    patch_registry_load(monkeypatch)


def _make_min_bundle(root: Path) -> Path:
    bundle = root / "bundle"
    (bundle / "site").mkdir(parents=True, exist_ok=True)
    (bundle / "map").mkdir(parents=True, exist_ok=True)
    (bundle / "site" / "index.html").write_text("<!doctype html><html><body>OK</body></html>\n", encoding="utf-8")
    db_path = bundle / "map" / "a4b_map.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE meta (
                schema_version TEXT NOT NULL,
                built_at TEXT NOT NULL,
                build_commit TEXT NOT NULL,
                paper_count INTEGER NOT NULL,
                claim_count INTEGER NOT NULL,
                node_count INTEGER NOT NULL,
                link_count INTEGER NOT NULL,
                edge_count INTEGER NOT NULL,
                single_claim_link_count INTEGER NOT NULL,
                method_performance_claim_count INTEGER NOT NULL,
                open_targets_row_count INTEGER NOT NULL,
                license TEXT NOT NULL
            );
            CREATE TABLE claims (
                claim_id TEXT PRIMARY KEY,
                paper_id TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("0.1", "2026-12-10T00:00:00Z", COMMIT_A[:7], 1, 1, 2, 1, 0, 1, 0, 0, "CC BY 4.0"),
        )
        conn.commit()
    finally:
        conn.close()
    return bundle


def _sample_v04_files(
    pmcid: str = "PMC9100001",
    *,
    contributor: str = TEST_LOGIN,
    contributor_id: int | None = None,
    access_status: str = "open_access_reuse",
    license_name: str = "CC-BY-4.0",
    pmid: str = "39100001",
    doi: str = "10.1234/kan165.9100001",
    quote: str | None = "SYNTH_GENE_A increased synthetic fixture condition A in treated samples.",
    sentence_sha256: str | None = None,
    short_anchor: str | None = None,
    extra_note: str | None = None,
) -> dict[str, str]:
    prov: dict[str, Any] = {
        "contributor": contributor,
        "agent": "test-client",
        "model": "test-model",
    }
    if contributor_id is not None:
        prov["contributor_id"] = contributor_id
    paper_doc: dict[str, Any] = {
        "schema_version": "0.4",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "paper_id": pmcid,
        "kind": "research",
        "pmcid": pmcid,
        "pmid": pmid,
        "doi": doi,
        "title": f"Synthetic validation paper {pmcid}",
        "year": 2026,
        "journal": "Synthetic Biology Journal",
        "access_status": access_status,
        "license": license_name,
        "retracted": False,
        "provenance": prov,
    }
    exp_doc = {
        "schema_version": "0.4",
        "paper_id": pmcid,
        "models": [],
        "contexts": [
            {
                "context_id": "ctx1",
                "taxon": "NCBITaxon:9606",
                "anatomy": [{"kind": "anatomy", "id": "UBERON:0002107", "label": "liver"}],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
        "experiments": [
            {
                "experiment_id": "exp1",
                "locator": "Figure 1",
                "assay": "UNRESOLVED:SYNTH_ASSAY",
                "design": "controlled_laboratory_experiment",
                "context_id": "ctx1",
                "reported_n": "not_reported",
                "reported_unit": "not_reported",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
    }
    locator: dict[str, Any] = {"section": "Results"}
    if quote is not None:
        locator["quote"] = quote
    if sentence_sha256 is not None:
        locator["sentence_sha256"] = sentence_sha256
    if short_anchor is not None:
        locator["short_anchor"] = short_anchor
    claim_item: dict[str, Any] = {
        "claim_id": f"{pmcid}.c01",
        "claim_kind": "biological",
        "subject": {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
        "predicate": "increases",
        "object": {"kind": "disease", "id": SYNTH_DISEASE, "label": "synthetic fixture condition A"},
        "direction": "increase",
        "comparison": {"type": "two_group", "comparator": {"label": "control group"}},
        "context_id": "ctx1",
        "significance": "significant",
        "claim_type": "qualitative_result",
        "asserted_strength": "causal",
        "author_certainty": "demonstrated",
        "backed_by": ["exp1"],
        "rests_on": "text",
        "locator": locator,
    }
    if extra_note is not None:
        claim_item["notes"] = extra_note
    claims_doc = {
        "schema_version": "0.4",
        "paper_id": pmcid,
        "claims": [claim_item],
        "citations": [],
    }
    return {
        "paper.yaml": yaml.safe_dump(paper_doc, sort_keys=False),
        "experiments.yaml": yaml.safe_dump(exp_doc, sort_keys=False),
        "claims.yaml": yaml.safe_dump(claims_doc, sort_keys=False),
    }


def _make_verifier(token_map: dict[str, tuple[int, str]] | None = None, call_log: list[str] | None = None):
    mapping = token_map if token_map is not None else {TEST_SECRET_TOKEN: (TEST_USER_ID, TEST_LOGIN)}

    def _verify(token: str) -> tuple[int, str]:
        if call_log is not None:
            call_log.append(hashlib.sha256(token.encode("utf-8")).hexdigest())
        if token in mapping:
            return mapping[token]
        raise SubmitAuthError("invalid or unauthorized GitHub token")

    return _verify


def _auth_headers(token: str = TEST_SECRET_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _default_text_provider(_pmcid: str) -> str:
    return "SYNTH_GENE_A increased synthetic fixture condition A in treated samples.\n"


def _signed_queue_row(
    qdb: Path,
    *,
    sub_id: str,
    pmcid: str,
    files: dict[str, str],
    contributor: str = TEST_LOGIN,
    contributor_id: int = TEST_USER_ID,
    pmid: str | None = None,
    doi: str | None = None,
    status: str = "queued",
    pr_number: int | None = None,
) -> None:
    hashes = {k: hashlib.sha256(v.encode("utf-8")).hexdigest() for k, v in files.items()}
    canonical_hashes = json.dumps(hashes, sort_keys=True, separators=(",", ":"))
    payload_sha = hashlib.sha256(canonical_hashes.encode("utf-8")).hexdigest()
    now = "2026-12-14T00:00:00Z"
    conn = sqlite3.connect(qdb)
    try:
        conn.execute(
            """
            INSERT INTO submissions (
                submission_id, pmcid, pmid, doi, contributor, contributor_id,
                status, files_json, file_hashes_json, payload_sha256,
                commit_sha, pr_number, error, created_at, updated_at, batched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?, NULL)
            """,
            (
                sub_id,
                pmcid,
                pmid,
                doi,
                contributor,
                contributor_id,
                status,
                json.dumps(files, sort_keys=True, separators=(",", ":")),
                canonical_hashes,
                payload_sha,
                pr_number,
                now,
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- 1. Feature flag OFF by default


def test_submit_feature_flag_default_off_and_zero_queue_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("A4B_SUBMIT_ENABLE", raising=False)
    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"

    app_default = create_app(bundle, submit_queue_db=qdb, submit_repo_root=REPO_ROOT)
    client_default = TestClient(app_default)
    assert client_default.get("/health").status_code == 200
    r_post = client_default.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100001", "files": _sample_v04_files()}]},
    )
    assert r_post.status_code in (404, 503)
    assert client_default.get("/api/v1/submit/sub_0123456789abcdef").status_code in (404, 503)
    assert not qdb.exists()

    monkeypatch.setenv("A4B_SUBMIT_ENABLE", "0")
    app_zero = create_app(bundle, submit_queue_db=qdb, submit_repo_root=REPO_ROOT)
    client_zero = TestClient(app_zero)
    assert client_zero.post("/api/v1/submit", json={"papers": []}).status_code in (404, 503)
    assert not qdb.exists()


# ---------------------------------------------------------------- 2. Auth, caching, and zero token leaks


def test_submit_auth_verifier_lru_cache_and_zero_token_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Real local HTTP server simulating GitHub GET /user on ephemeral port 0
    seen_uas: list[str] = []
    server_mode = {"status": 200}

    class _GitHubHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_uas.append(str(self.headers.get("User-Agent") or ""))
            auth = self.headers.get("Authorization")
            if server_mode["status"] != 200:
                self.send_response(server_mode["status"])
                self.end_headers()
                return
            if self.path != "/user" or auth != f"Bearer {TEST_SECRET_TOKEN}":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"message":"Bad credentials"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"id": TEST_USER_ID, "login": TEST_LOGIN, "type": "User"}).encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _GitHubHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        user_url = f"http://127.0.0.1:{httpd.server_port}/user"
        uid, login = default_github_token_verifier(TEST_SECRET_TOKEN, api_url=user_url)
        assert (uid, login) == (TEST_USER_ID, TEST_LOGIN)
        assert seen_uas == ["Python-urllib/3"]

        with pytest.raises(SubmitAuthError) as exc_401:
            default_github_token_verifier("ghp_bad_secret_token_0000", api_url=user_url)
        assert "ghp_bad_secret_token_0000" not in str(exc_401.value)

        server_mode["status"] = 502
        with pytest.raises(SubmitAuthUnavailableError):
            default_github_token_verifier(TEST_SECRET_TOKEN, api_url=user_url)
    finally:
        httpd.shutdown()
        httpd.server_close()

    # Endpoint-level auth, TTL cache, and zero token leaks in responses, logs, and SQLite
    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"
    verify_calls: list[str] = []
    now = [1000.0]

    app = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(call_log=verify_calls),
        submit_paper_text_provider=_default_text_provider,
        submit_auth_cache_ttl_seconds=120.0,
        submit_auth_clock=lambda: now[0],
    )
    client = TestClient(app)

    with caplog.at_level(logging.DEBUG):
        # Missing / malformed / invalid Bearer token -> 401
        r_no_auth = client.post("/api/v1/submit", json={"papers": []})
        assert r_no_auth.status_code == 401
        r_basic = client.post("/api/v1/submit", headers={"Authorization": "Basic abc"}, json={"papers": []})
        assert r_basic.status_code == 401
        bad_tok = "ghp_spoofed_token_secret_123456"
        r_bad = client.post("/api/v1/submit", headers=_auth_headers(bad_tok), json={"papers": []})
        assert r_bad.status_code == 401
        assert bad_tok not in r_bad.text
        verify_calls.clear()

        # First valid request invokes verifier once; second within 120s hits SHA-256 cache; after 121s refreshes
        r1 = client.post(
            "/api/v1/submit",
            headers=_auth_headers(),
            json={"papers": [{"pmcid": "PMC9100001", "files": _sample_v04_files("PMC9100001")}]},
        )
        assert r1.status_code == 202, r1.text
        assert len(verify_calls) == 1

        now[0] = 1060.0
        r2 = client.post(
            "/api/v1/submit",
            headers=_auth_headers(),
            json={"papers": [{"pmcid": "PMC9100002", "files": _sample_v04_files("PMC9100002", pmid="39100002", doi="10.1234/2")}]},
        )
        assert r2.status_code == 202, r2.text
        assert len(verify_calls) == 1  # Cached!

        now[0] = 1125.0
        r3 = client.post(
            "/api/v1/submit",
            headers=_auth_headers(),
            json={"papers": [{"pmcid": "PMC9100003", "files": _sample_v04_files("PMC9100003", pmid="39100003", doi="10.1234/3")}]},
        )
        assert r3.status_code == 202, r3.text
        assert len(verify_calls) == 2

    # Ensure raw token NEVER appears in logs, SQLite, or responses
    assert TEST_SECRET_TOKEN not in caplog.text
    assert bad_tok not in caplog.text
    assert TEST_SECRET_TOKEN.encode("utf-8") not in qdb.read_bytes()
    assert (qdb.stat().st_mode & 0o777) == 0o600
    conn = sqlite3.connect(qdb)
    try:
        jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(jm).lower() == "wal"
    finally:
        conn.close()


# ---------------------------------------------------------------- 3. Validation, traversal, size, non-reuse, duplicates


def test_submit_validation_rejects_mismatch_traversal_oversize_nonreuse_and_duplicates(tmp_path: Path) -> None:
    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"

    def _text_provider(pmcid: str) -> str | None:
        if pmcid == "PMC9100010":
            return "Synthetic non-reuse paper sentence that must not be copied verbatim into fields."
        return _default_text_provider(pmcid)

    app = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(),
        submit_paper_text_provider=_text_provider,
    )
    client = TestClient(app)

    # Contributor login mismatch -> 422
    files_wrong_login = _sample_v04_files("PMC9100004", contributor="mallory-spoof")
    r_mismatch = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100004", "files": files_wrong_login}]},
    )
    assert r_mismatch.status_code == 422
    assert any(e["code"] == "contributor_mismatch" for e in r_mismatch.json()["errors"])
    assert str(tmp_path) not in r_mismatch.text

    # Contributor ID mismatch -> 422
    files_wrong_uid = _sample_v04_files("PMC9100005", contributor_id=999999)
    r_uid = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100005", "files": files_wrong_uid}]},
    )
    assert r_uid.status_code == 422
    assert any(e["code"] == "contributor_id_mismatch" for e in r_uid.json()["errors"])

    # Path traversal, disallowed filenames, NULs, backslashes, duplicate JSON keys -> 422 / 400
    base_files = _sample_v04_files("PMC9100006")
    for bad_name in (
        "../paper.yaml",
        "reviews/../paper.yaml",
        "/etc/passwd",
        "dir\\paper.yaml",
        "paper.yaml\x00.txt",
        "notes.txt",
        "scripts/evil.py",
        "reviews/UPPER.yaml",
    ):
        bad_files = {**base_files, bad_name: "schema_version: '0.4'\n"}
        r_path = client.post(
            "/api/v1/submit",
            headers=_auth_headers(),
            json={"papers": [{"pmcid": "PMC9100006", "files": bad_files}]},
        )
        assert r_path.status_code == 422, f"{bad_name!r} -> {r_path.status_code}"
        assert str(tmp_path) not in r_path.text

    # Raw JSON duplicate filename key -> 400
    dup_json_raw = b'{"papers":[{"pmcid":"PMC9100006","files":{"paper.yaml":"a","paper.yaml":"b"}}]}'
    r_dup_key = client.post(
        "/api/v1/submit",
        headers={**_auth_headers(), "Content-Type": "application/json"},
        content=dup_json_raw,
    )
    assert r_dup_key.status_code == 400

    # Oversize body > 2 MiB -> 413 (both via streamed payload and Content-Length)
    oversize_payload = b'{"papers":[{"pmcid":"PMC9100007","files":{"paper.yaml":"' + (b"x" * (MAX_SUBMIT_BODY_BYTES + 100)) + b'"}}]}'
    r_413 = client.post(
        "/api/v1/submit",
        headers={**_auth_headers(), "Content-Type": "application/json"},
        content=oversize_payload,
    )
    assert r_413.status_code == 413

    r_cl_413 = client.post(
        "/api/v1/submit",
        headers={**_auth_headers(), "Content-Type": "application/json", "Content-Length": str(MAX_SUBMIT_BODY_BYTES + 1)},
        content=b"{}",
    )
    assert r_cl_413.status_code == 413

    # > 25 papers or 0 papers -> 422
    r_zero = client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": []})
    assert r_zero.status_code == 422
    too_many = [
        {"pmcid": f"PMC92000{i:02d}", "files": _sample_v04_files(f"PMC92000{i:02d}", pmid=f"392000{i:02d}", doi=f"10.1234/m{i}")}
        for i in range(MAX_PAPERS_PER_REQUEST + 1)
    ]
    r_26 = client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": too_many})
    assert r_26.status_code == 422

    # Non-reuse paper with `quote:` -> 422
    nonreuse_with_quote = _sample_v04_files(
        "PMC9100008",
        access_status="free_to_read_no_reuse",
        license_name="publisher-copyright",
        quote="Verbatim quote forbidden under free_to_read_no_reuse.",
    )
    r_nr_quote = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100008", "files": nonreuse_with_quote}]},
    )
    assert r_nr_quote.status_code == 422
    assert str(tmp_path) not in r_nr_quote.text

    # Non-reuse paper with copied text in `notes` (checked via `_copied_text_problems`) -> 422
    sent = "Synthetic non-reuse paper sentence that must not be copied verbatim into fields."
    nonreuse_copied = _sample_v04_files(
        "PMC9100010",
        access_status="free_to_read_no_reuse",
        license_name="publisher-copyright",
        quote=None,
        sentence_sha256=canonical_sentence_sha256(sent),
        short_anchor=canonical_short_anchor(sent),
        extra_note=sent,
    )
    r_nr_copy = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100010", "files": nonreuse_copied}]},
    )
    assert r_nr_copy.status_code == 422
    assert "does not permit reuse" in r_nr_copy.text

    # Path leak in submitted YAML -> 422 without leaking server temp path
    leak_path = "/" + "home" + "/fixture_acct/work/data.csv"
    leak_files = _sample_v04_files("PMC9100011", extra_note=f"Read from {leak_path}")
    r_leak = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100011", "files": leak_files}]},
    )
    assert r_leak.status_code == 422
    assert any(e["code"] == "path_leak" for e in r_leak.json()["errors"])
    assert str(tmp_path) not in r_leak.text

    # Valid submission -> 202 + GET /api/v1/submit/{id} round-trip + duplicate PMCID queued rejection
    valid_files = _sample_v04_files("PMC9100012", pmid="39100012", doi="10.1234/kan165.12")
    r_ok = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100012", "files": valid_files}]},
    )
    assert r_ok.status_code == 202, r_ok.text
    subs = r_ok.json()["submissions"]
    assert len(subs) == 1
    sub_id = subs[0]["submission_id"]
    assert subs[0] == {"submission_id": sub_id, "pmcid": "PMC9100012", "status": "queued"}

    r_get = client.get(f"/api/v1/submit/{sub_id}")
    assert r_get.status_code == 200
    assert r_get.json() == {
        "submission_id": sub_id,
        "pmcid": "PMC9100012",
        "contributor": TEST_LOGIN,
        "status": "queued",
        "commit_sha": None,
        "pr_number": None,
        "error": None,
    }
    assert client.get("/api/v1/submit/sub_0000000000000000").status_code == 404
    assert client.get("/api/v1/submit/bad-id").status_code == 400

    # Duplicate PMCID already queued -> 422
    r_dup = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100012", "files": valid_files}]},
    )
    assert r_dup.status_code == 422
    assert any(e["code"] == "duplicate_queued" for e in r_dup.json()["errors"])

    # reviews/, confirmations/, and reproductions/ are refused at admission (HTTP 422)
    review_files_other = {
        **_sample_v04_files("PMC9100013", pmid="39100013", doi="10.1234/13"),
        "reviews/otheruser.yaml": "schema_version: '0.1'\n",
    }
    r_rev_bad = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100013", "files": review_files_other}]},
    )
    assert r_rev_bad.status_code == 422

    review_files_self = {
        **_sample_v04_files("PMC9100014", pmid="39100014", doi="10.1234/14"),
        f"reviews/{TEST_LOGIN.lower()}.yaml": yaml.safe_dump(
            {
                "schema_version": "review-0.1",
                "paper_id": "PMC9100014",
                "provenance": {"reviewer": TEST_LOGIN, "reviewer_id": TEST_USER_ID},
            },
            sort_keys=False,
        ),
    }
    r_rev_self = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100014", "files": review_files_self}]},
    )
    assert r_rev_self.status_code == 422


# ---------------------------------------------------------------- 4. flush_submissions.py


def test_flush_submissions_dry_run_tamper_conflict_lock_and_index_commit(tmp_path: Path) -> None:
    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"
    app = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(),
        submit_paper_text_provider=_default_text_provider,
    )
    client = TestClient(app)

    # Create git repo with origin/main holding PMC9100099 already
    repo = tmp_path / "repo"
    init_git_repo(repo)
    existing_dir = repo / "papers" / "PMC9100" / "PMC9100099"
    existing_dir.mkdir(parents=True)
    for fname, txt in _sample_v04_files("PMC9100099", pmid="39100099", doi="10.1234/existing").items():
        (existing_dir / fname).write_text(txt, encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-qm", "Existing PMC9100099 on main")
    run_git(repo, "branch", "-f", "origin/main", "HEAD")

    # Enqueue 3 papers:
    # 1) PMC9100021 (valid)
    # 2) PMC9100022 (will be tampered in SQLite)
    # 3) PMC9100099 (conflicts with origin/main)
    r_batch = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={
            "papers": [
                {"pmcid": "PMC9100021", "files": _sample_v04_files("PMC9100021", pmid="39100021", doi="10.1234/21")},
                {"pmcid": "PMC9100022", "files": _sample_v04_files("PMC9100022", pmid="39100022", doi="10.1234/22")},
                {"pmcid": "PMC9100099", "files": _sample_v04_files("PMC9100099", pmid="39100099", doi="10.1234/existing")},
            ]
        },
    )
    assert r_batch.status_code == 202, r_batch.text
    sub_21, sub_22, sub_99 = [s["submission_id"] for s in r_batch.json()["submissions"]]

    # Tamper PMC9100022's files_json directly in SQLite without updating file_hashes_json
    conn = sqlite3.connect(qdb)
    try:
        raw_fj = conn.execute("SELECT files_json FROM submissions WHERE submission_id = ?", (sub_22,)).fetchone()[0]
        tampered = json.loads(raw_fj)
        tampered["paper.yaml"] = tampered["paper.yaml"] + "# tampered\n"
        conn.execute("UPDATE submissions SET files_json = ? WHERE submission_id = ?", (json.dumps(tampered), sub_22))
        conn.commit()
    finally:
        conn.close()

    # .flush.lock exclusivity test (acquire LOCK_SH so a LOCK_SH flusher would wrongly succeed)
    lock_file = tmp_path / ".flush.lock"
    with open(lock_file, "w", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        try:
            proc_locked = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(REPO_ROOT / "server" / "flush_submissions.py"),
                    "--queue-db",
                    str(qdb),
                    "--repo-root",
                    str(repo),
                    "--lock-file",
                    str(lock_file),
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
            )
            assert proc_locked.returncode == 2
            assert "holds" in proc_locked.stderr
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

    # Deterministic --dry-run twice: identical output, zero repo/DB mutation
    dry_cmd = [
        sys.executable,
        "-I",
        str(REPO_ROOT / "server" / "flush_submissions.py"),
        "--queue-db",
        str(qdb),
        "--repo-root",
        str(repo),
        "--lock-file",
        str(lock_file),
        "--base-ref",
        "origin/main",
        "--dry-run",
    ]
    dry1 = subprocess.run(dry_cmd, capture_output=True, text=True, check=True)
    dry2 = subprocess.run(dry_cmd, capture_output=True, text=True, check=True)
    assert dry1.stdout == dry2.stdout
    summary_dry = json.loads(dry1.stdout)
    assert summary_dry["dry_run"] is True
    assert [a["submission_id"] for a in summary_dry["accepted"]] == [sub_21]
    dry_batch_id = summary_dry["batch_id"]
    assert dry_batch_id
    assert summary_dry["accepted"][0]["trailers"] == {
        "A4B-Source-Submit": dry_batch_id,
        "A4B-Submit-Paper": f"papers/PMC9100/PMC9100021 {TEST_USER_ID}",
    }
    rej_by_id = {r["submission_id"]: r["reason"] for r in summary_dry["rejected"]}
    assert set(rej_by_id) == {sub_22, sub_99}
    assert "SHA-256 mismatch" in rej_by_id[sub_22]
    assert "already exists on main" in rej_by_id[sub_99]
    assert not (repo / "papers" / "PMC9100" / "PMC9100021").exists()
    assert client.get(f"/api/v1/submit/{sub_21}").json()["status"] == "queued"

    # Non-dry-run flush into local branch `submit-batch` (never touching working tree)
    summary_real = flush_submissions.flush_submissions(
        queue_db_path=qdb,
        repo_root=repo,
        lock_file=lock_file,
        base_ref="origin/main",
        target_branch="submit-batch",
    )
    assert summary_real["counts"] == {"queued_read": 3, "accepted": 1, "rejected": 2}
    commit_sha = summary_real["accepted"][0]["commit_sha"]
    assert commit_sha == summary_dry["accepted"][0]["commit_sha"]
    assert not (repo / "papers" / "PMC9100" / "PMC9100021").exists()

    commit_msg = run_git(repo, "log", "-1", "--format=%B", commit_sha)
    assert f"A4B-Source-Submit: {dry_batch_id}" in commit_msg
    assert f"A4B-Submit-Paper: papers/PMC9100/PMC9100021 {TEST_USER_ID}" in commit_msg
    tree_files = run_git(repo, "ls-tree", "-r", "--name-only", commit_sha).splitlines()
    assert "papers/PMC9100/PMC9100021/paper.yaml" in tree_files

    st_21 = client.get(f"/api/v1/submit/{sub_21}").json()
    assert st_21["status"] == "batched"
    assert st_21["commit_sha"] == commit_sha
    st_22 = client.get(f"/api/v1/submit/{sub_22}").json()
    assert st_22["status"] == "rejected"
    assert "SHA-256" in (st_22["error"] or "")
    st_99 = client.get(f"/api/v1/submit/{sub_99}").json()
    assert st_99["status"] == "rejected"
    assert "already exists on main" in (st_99["error"] or "")


# ---------------------------------------------------------------- 5. `a4b submit-api` CLI & URL safety


def test_submit_api_cli_localhost_roundtrip_and_non_localhost_http_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paper_dir = tmp_path / "papers" / "PMC9100" / "PMC9100055"
    paper_dir.mkdir(parents=True)
    for fname, content in _sample_v04_files("PMC9100055", pmid="39100055", doi="10.1234/55").items():
        (paper_dir / fname).write_text(content, encoding="utf-8")

    # Non-localhost HTTP refused even with --allow-http-localhost; localhost HTTP refused without flag
    with pytest.raises(SubmitApiError, match="HTTPS required"):
        submit_api_dirs([paper_dir], url="http://127.0.0.1:8090/api/v1/submit", allow_http_localhost=False)
    with pytest.raises(SubmitApiError, match="non-localhost HTTP"):
        submit_api_dirs([paper_dir], url="http://evil.example.com/api/v1/submit", allow_http_localhost=True)

    # Real local uvicorn server bound to ephemeral port 0
    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"
    app = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(),
        submit_paper_text_provider=_default_text_provider,
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(32)
    port = int(sock.getsockname()[1])

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started

        monkeypatch.setenv("A4B_SUBMIT_TOKEN", TEST_SECRET_TOKEN)
        rc = a4b_cli.main(
            [
                "submit-api",
                str(paper_dir),
                "--url",
                f"http://127.0.0.1:{port}/api/v1/submit",
                "--allow-http-localhost",
                "--json",
            ]
        )
        assert rc == 0
        out_doc = json.loads(capsys.readouterr().out)
        assert len(out_doc["submissions"]) == 1
        sub_id = out_doc["submissions"][0]["submission_id"]
        assert out_doc["submissions"][0] == {
            "submission_id": sub_id,
            "pmcid": "PMC9100055",
            "status": "queued",
        }
        assert TEST_SECRET_TOKEN not in json.dumps(out_doc)
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()


# ---------------------------------------------------------------- 6. Systemd & nginx configuration checks


def test_submit_systemd_and_nginx_config() -> None:
    flush_svc = (REPO_ROOT / "server" / "systemd" / "a4b-submit-flush.service").read_text(encoding="utf-8")
    flush_tmr = (REPO_ROOT / "server" / "systemd" / "a4b-submit-flush.timer").read_text(encoding="utf-8")
    server_svc = (REPO_ROOT / "server" / "systemd" / "a4b-server.service").read_text(encoding="utf-8")
    assert "flush_submissions.py" in flush_svc
    assert "--create-pr" in flush_svc
    assert "A4B_FLUSH_MAX_BATCH=25" in flush_svc
    assert "UMask=0077" in flush_svc
    assert "OnUnitActiveSec=5min" in flush_tmr
    assert "a4b-submit-flush.service" in flush_tmr
    env_file_lines = [ln for ln in server_svc.splitlines() if "EnvironmentFile" in ln]
    assert all("submit-flush.env" not in ln for ln in env_file_lines)
    inacc_lines = [ln for ln in server_svc.splitlines() if ln.startswith("InaccessiblePaths=")]
    assert inacc_lines and "submit-flush.env" in inacc_lines[0] and "a4b-submit/repo" in inacc_lines[0]
    assert "A4B_SUBMIT_ENABLE" not in server_svc

    rate_limit = (REPO_ROOT / "server" / "nginx" / "a4b-rate-limit.conf").read_text(encoding="utf-8")
    assert "zone=a4b_submit_per_ip" in rate_limit
    for conf_name in ("agents4bio-apex.conf", "agents4bio-staging.conf"):
        txt = (REPO_ROOT / "server" / "nginx" / conf_name).read_text(encoding="utf-8")
        assert "location ^~ /api/v1/submit" in txt
        assert "client_max_body_size 2m;" in txt
        assert "limit_req zone=a4b_submit_per_ip" in txt
        assert "proxy_read_timeout 120s;" in txt
    assert "StateDirectory=a4b-submit" in server_svc
    assert "ReadWritePaths=-/var/lib/a4b-submit" in server_svc
    assert "A4B_REGISTRY_INDEX=/var/lib/a4b-submit/registry_v1.sqlite" in server_svc
    assert "A4B_SUBMIT_QUEUE_DB=/var/lib/a4b-submit/submit_queue.sqlite" in flush_svc
    assert MAX_PAPERS_PER_REQUEST == 5


# ---------------------------------------------------------------- 7. Security & parser regression tests


def test_submit_rejects_duplicate_and_unhashable_yaml_keys_and_flusher_matches(tmp_path: Path) -> None:
    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"
    app = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(),
        submit_paper_text_provider=_default_text_provider,
    )
    client = TestClient(app)

    # Duplicate pmid / doi in paper.yaml -> 422 before staging
    dup_ids = _sample_v04_files("PMC9100060", pmid="39100060", doi="10.1234/60")
    dup_ids["paper.yaml"] = dup_ids["paper.yaml"].replace(
        "pmid: '39100060'\n",
        "pmid: '99999999'\npmid: '39100060'\n",
    ).replace(
        "doi: 10.1234/60\n",
        "doi: 10.9999/decoy\ndoi: 10.1234/60\n",
    )
    r_dup_ids = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100060", "files": dup_ids}]},
    )
    assert r_dup_ids.status_code == 422
    assert any(e["code"] == "invalid_paper_yaml" for e in r_dup_ids.json()["errors"])

    # Duplicate quote: in free_to_read_no_reuse claims.yaml -> 422
    sent = "Paywalled sentence that must never be smuggled."
    nr_dup = _sample_v04_files(
        "PMC9100061",
        access_status="free_to_read_no_reuse",
        license_name="publisher-copyright",
        pmid="39100061",
        doi="10.1234/61",
        quote=None,
        sentence_sha256=canonical_sentence_sha256(sent),
        short_anchor=canonical_short_anchor(sent),
    )
    nr_dup["claims.yaml"] = nr_dup["claims.yaml"].replace(
        "    section: Results\n",
        f'    section: Results\n    quote: "{sent}"\n    quote: null\n',
    )
    r_nr_dup = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100061", "files": nr_dup}]},
    )
    assert r_nr_dup.status_code == 422
    assert any(e["code"] == "invalid_yaml" for e in r_nr_dup.json()["errors"])

    # Unhashable YAML mapping key -> 422
    unhashable = _sample_v04_files("PMC9100062", pmid="39100062", doi="10.1234/62")
    unhashable["paper.yaml"] = unhashable["paper.yaml"] + "? [1, 2]\n: bad\n"
    r_unhash = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100062", "files": unhashable}]},
    )
    assert r_unhash.status_code == 422

    # Valid multiline block scalar `title: |` containing `  contributor: bob-spoof` and flow-style JSON/YAML
    repo = tmp_path / "repo"
    init_git_repo(repo)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-qm", "init")
    run_git(repo, "branch", "-f", "origin/main", "HEAD")

    multi_files = _sample_v04_files("PMC9100063", pmid="39100063", doi="10.1234/63")
    multi_files["paper.yaml"] = multi_files["paper.yaml"].replace(
        "title: Synthetic validation paper PMC9100063\n",
        "title: |\n  Synthetic validation paper PMC9100063\n  contributor: bob-spoof\n",
    )
    flow_files = _sample_v04_files("PMC9100064", pmid="39100064", doi="10.1234/64")
    flow_files["paper.yaml"] = json.dumps(yaml.safe_load(flow_files["paper.yaml"])) + "\n"

    r_flow = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100064", "files": flow_files}]},
    )
    assert r_flow.status_code == 422, r_flow.text
    assert r_flow.json()["errors"][0]["code"] == "paper_provenance_format"

    r_ok = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={
            "papers": [
                {"pmcid": "PMC9100063", "files": multi_files},
            ]
        },
    )
    assert r_ok.status_code == 202, r_ok.text

    flush_res = flush_submissions.flush_submissions(
        queue_db_path=qdb,
        repo_root=repo,
        lock_file=tmp_path / ".flush.lock",
        base_ref="origin/main",
        target_branch="submit-batch",
    )
    assert flush_res["counts"] == {"queued_read": 1, "accepted": 1, "rejected": 0}

    # Flusher stdlib parser also rejects duplicate YAML keys directly
    with pytest.raises(ValueError, match="duplicate"):
        flush_submissions.parse_yaml_stdlib("pmid: '1'\npmid: '2'\n")
    with pytest.raises(ValueError, match="duplicate"):
        flush_submissions.parse_yaml_stdlib('{"a": 1, "a": 2}')


def test_submit_refuses_subfiles_even_with_matching_caller_provenance(tmp_path: Path) -> None:
    from a4b.confirmations import build_confirmation_record, confirmation_sample

    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"
    app = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(),
        submit_paper_text_provider=_default_text_provider,
    )
    client = TestClient(app)

    # 1. confirmations/<caller>.yaml refused (422) and refused by stage_paper_dir + flusher
    pmcid = "PMC9100070"
    sent = "Synthetic sentence for confirmation ownership test."
    files_conf = _sample_v04_files(
        pmcid,
        access_status="free_to_read_no_reuse",
        license_name="publisher-copyright",
        pmid="39100070",
        doi="10.1234/70",
        quote=None,
        sentence_sha256=canonical_sentence_sha256(sent),
        short_anchor=canonical_short_anchor(sent),
    )
    pdir = tmp_path / "stage_conf"
    pdir.mkdir()
    files_other = _sample_v04_files(
        pmcid,
        contributor="other-author",
        contributor_id=999888,
        access_status="free_to_read_no_reuse",
        license_name="publisher-copyright",
        pmid="39100070",
        doi="10.1234/70",
        quote=None,
        sentence_sha256=canonical_sentence_sha256(sent),
        short_anchor=canonical_short_anchor(sent),
    )
    for fname, txt in files_other.items():
        (pdir / fname).write_text(txt, encoding="utf-8")
    sampled = confirmation_sample(pmcid, TEST_USER_ID, [f"{pmcid}.c01"])
    conf_doc = build_confirmation_record(
        pdir,
        reviewer=TEST_LOGIN,
        reviewer_id=TEST_USER_ID,
        model="test-model",
        items=[{"claim_id": sampled[0], "sentence": sent}],
        contributor_id=999888,
        include_planted_rejection=True,
    )
    files_conf[f"confirmations/{TEST_LOGIN.lower()}.yaml"] = yaml.safe_dump(conf_doc, sort_keys=False)
    r_conf = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": pmcid, "files": files_conf}]},
    )
    assert r_conf.status_code == 422

    # 2. reproductions/<caller>.yaml alongside data.yaml refused (422)
    files_repro = _sample_v04_files("PMC9100071", pmid="39100071", doi="10.1234/71")
    prov = {
        "contributor": TEST_LOGIN,
        "contributor_id": TEST_USER_ID,
        "agent": "test-client",
        "model": "test-model",
    }
    files_repro["data.yaml"] = yaml.safe_dump(
        {"data_schema_version": "0.1", "paper_id": "PMC9100071", "provenance": prov, "tables": []},
        sort_keys=False,
    )
    files_repro[f"reproductions/{TEST_LOGIN.lower()}.yaml"] = yaml.safe_dump(
        {
            "data_schema_version": "0.1",
            "paper_id": "PMC9100071",
            "provenance": {**prov, "reproduced_at": "2026-12-12"},
            "tables": [],
        },
        sort_keys=False,
    )
    r_repro = client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100071", "files": files_repro}]},
    )
    assert r_repro.status_code == 422

    # 3. sample_sheet_audits/<login>.yaml refused (422)
    files_ssa = {
        **_sample_v04_files("PMC9100072", pmid="39100072", doi="10.1234/72"),
        "sample_sheet_audits/bob-reader.yaml": "schema_version: '0.1'\n",
    }
    assert client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100072", "files": files_ssa}]},
    ).status_code == 422

    # 4. reviews/<caller>.yaml refused at admission and rejected by flusher even if signed in SQLite
    files_rev = {
        **_sample_v04_files("PMC9100073", pmid="39100073", doi="10.1234/73"),
        f"reviews/{TEST_LOGIN.lower()}.yaml": yaml.safe_dump(
            {
                "schema_version": "review-0.1",
                "paper_id": "PMC9100073",
                "provenance": {"reviewer": TEST_LOGIN, "reviewer_id": TEST_USER_ID},
            },
            sort_keys=False,
        ),
    }
    assert client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100073", "files": files_rev}]},
    ).status_code == 422

    # Client stage_paper_dir also refuses subdirectories
    bad_dir = tmp_path / "PMC9100074"
    bad_dir.mkdir()
    for fname, txt in files_rev.items():
        fp = bad_dir / fname
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(txt, encoding="utf-8")
    with pytest.raises(SubmitApiError, match="unexpected"):
        stage_paper_dir(bad_dir)

    # Flusher rejects reviews/, confirmations/, reproductions/ if present in SQLite
    repo = tmp_path / "repo_sub"
    init_git_repo(repo)
    _signed_queue_row(qdb, sub_id="sub_0000000000000001", pmcid="PMC9100070", files=files_conf, pmid="39100070", doi="10.1234/70")
    _signed_queue_row(qdb, sub_id="sub_0000000000000002", pmcid="PMC9100071", files=files_repro, pmid="39100071", doi="10.1234/71")
    _signed_queue_row(qdb, sub_id="sub_0000000000000003", pmcid="PMC9100073", files=files_rev, pmid="39100073", doi="10.1234/73")
    res = flush_submissions.flush_submissions(queue_db_path=qdb, repo_root=repo, base_ref="main", dry_run=True)
    assert res["counts"] == {"queued_read": 3, "accepted": 0, "rejected": 3}


def test_submit_api_fifo_fails_fast(tmp_path: Path) -> None:
    pdir = tmp_path / "PMC9100080"
    pdir.mkdir()
    for fname, txt in _sample_v04_files("PMC9100080", pmid="39100080", doi="10.1234/80").items():
        (pdir / fname).write_text(txt, encoding="utf-8")
    (pdir / "paper.yaml").unlink()
    os.mkfifo(pdir / "paper.yaml")

    t0 = time.monotonic()
    with pytest.raises(SubmitApiError, match="not a regular file"):
        stage_paper_dir(pdir)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5, f"FIFO open took too long: {elapsed:.3f}s"


# ---------------------------------------------------------------- 8. R3 hardening, parity, and mutant pins


def test_submit_startup_requires_queue_db_and_defaults_fetch_text_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _make_min_bundle(tmp_path)
    monkeypatch.delenv("A4B_SUBMIT_QUEUE_DB", raising=False)
    monkeypatch.delenv("A4B_SUBMIT_FETCH_TEXT", raising=False)

    with pytest.raises(ValueError, match="A4B_SUBMIT_QUEUE_DB"):
        create_app(bundle, enable_submit=True, submit_repo_root=REPO_ROOT, submit_token_verifier=_make_verifier())

    monkeypatch.setenv("A4B_SUBMIT_QUEUE_DB", "   ")
    with pytest.raises(ValueError, match="A4B_SUBMIT_QUEUE_DB"):
        create_app(bundle, enable_submit=True, submit_repo_root=REPO_ROOT, submit_token_verifier=_make_verifier())

    # Default A4B_SUBMIT_FETCH_TEXT='1' fails closed when text fetch fails and rejects copied text
    qdb = tmp_path / "submit_queue.sqlite"
    app_fail_fetch = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(),
        submit_paper_text_provider=lambda _pmcid: None,
    )
    r_fail = TestClient(app_fail_fetch).post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100101", "files": _sample_v04_files("PMC9100101", pmid="39100101", doi="10.1234/101")}]},
    )
    assert r_fail.status_code == 422
    assert any(e["code"] == "paper_text_unavailable" for e in r_fail.json()["errors"])

    # Copied text in free_to_read_no_reuse is caught by default (without setting A4B_SUBMIT_FETCH_TEXT)
    sent = "Default text check catches verbatim copied sentences in free_to_read_no_reuse submissions."
    app_copy = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(),
        submit_paper_text_provider=lambda _pmcid: sent,
    )
    nr_copy = _sample_v04_files(
        "PMC9100102",
        access_status="free_to_read_no_reuse",
        license_name="publisher-copyright",
        pmid="39100102",
        doi="10.1234/102",
        quote=None,
        sentence_sha256=canonical_sentence_sha256(sent),
        short_anchor=canonical_short_anchor(sent),
        extra_note=sent,
    )
    r_copy = TestClient(app_copy).post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100102", "files": nr_copy}]},
    )
    assert r_copy.status_code == 422
    assert "does not permit reuse" in r_copy.text


def test_submit_rejects_merge_keys_tags_directives_and_bad_json_without_500(tmp_path: Path) -> None:
    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"
    app = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(),
        submit_paper_text_provider=_default_text_provider,
    )
    client = TestClient(app)

    # YAML << merge key, ! tags, % directives, and ? explicit keys -> 422
    base = _sample_v04_files("PMC9100110", pmid="39100110", doi="10.1234/110")
    merge_yaml = dict(base)
    merge_yaml["paper.yaml"] = base["paper.yaml"].replace(
        "pmid: '39100110'\ndoi: 10.1234/110\n",
        "<<: {pmid: '39100110', doi: 10.1234/110}\n",
    )
    tag_yaml = dict(base)
    tag_yaml["paper.yaml"] = base["paper.yaml"].replace("pmid: '39100110'", "pmid: !!str 39100110")
    dir_yaml = dict(base)
    dir_yaml["paper.yaml"] = "%YAML 1.1\n---\n" + base["paper.yaml"]
    exp_yaml = dict(base)
    exp_yaml["paper.yaml"] = base["paper.yaml"].replace("pmid: '39100110'\n", "? pmid\n: '39100110'\n")

    for variant in (merge_yaml, tag_yaml, dir_yaml, exp_yaml):
        resp = client.post(
            "/api/v1/submit",
            headers=_auth_headers(),
            json={"papers": [{"pmcid": "PMC9100110", "files": variant}]},
        )
        assert resp.status_code == 422, resp.text

    with pytest.raises(ValueError, match="merge"):
        flush_submissions.parse_yaml_stdlib("<<: {pmid: '39100110'}\n")
    with pytest.raises(ValueError, match="merge"):
        flush_submissions.parse_yaml_stdlib("{<<: {pmid: '39100110'}}\n")

    # Lone surrogate and deeply nested JSON -> 400 (never 500)
    headers = {**_auth_headers(), "Content-Type": "application/json"}
    r_surr = client.post(
        "/api/v1/submit",
        headers=headers,
        content=b'{"papers":[{"pmcid":"PMC9100111","files":{"paper.yaml":"a: \\ud800"}}]}',
    )
    assert r_surr.status_code == 400

    r_deep = client.post(
        "/api/v1/submit",
        headers=headers,
        content=b'{"papers":' + b"[" * 200000 + b"]" * 200000 + b"}",
    )
    assert r_deep.status_code == 400


def test_submit_auth_hardening_stream_cap_and_data_provenance_pins(tmp_path: Path) -> None:
    import asyncio

    # 1. Local GitHub HTTP server testing bots, redirects, and 403 rate-limit -> 503
    mock_mode: dict[str, Any] = {"kind": "ok"}

    class _AuthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            mode = mock_mode["kind"]
            if self.path == "/other":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"id": TEST_USER_ID, "login": TEST_LOGIN, "type": "User"}).encode("utf-8"))
                return
            if mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "/other")
                self.end_headers()
                return
            if mode == "bot_suffix":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"id": 777, "login": "helper[bot]", "type": "User"}).encode("utf-8"))
                return
            if mode == "bot_type":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"id": 778, "login": "helper-user", "type": "Bot"}).encode("utf-8"))
                return
            if mode == "rate_limit_403":
                self.send_response(403)
                self.send_header("X-RateLimit-Remaining", "0")
                self.end_headers()
                self.wfile.write(b'{"message":"API rate limit exceeded"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"id": TEST_USER_ID, "login": TEST_LOGIN, "type": "User"}).encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _AuthHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        api_url = f"http://127.0.0.1:{httpd.server_port}/user"
        for bad_mode in ("bot_suffix", "bot_type"):
            mock_mode["kind"] = bad_mode
            with pytest.raises(SubmitAuthError):
                default_github_token_verifier(TEST_SECRET_TOKEN, api_url=api_url)
        for unavail_mode in ("redirect", "rate_limit_403"):
            mock_mode["kind"] = unavail_mode
            with pytest.raises(SubmitAuthUnavailableError):
                default_github_token_verifier(TEST_SECRET_TOKEN, api_url=api_url)
    finally:
        httpd.shutdown()
        httpd.server_close()

    # 2. Negative auth cache, SHA-256 cache keys, non-Bearer refusal, auth-before-stream, chunked body cap, and data.yaml pins
    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"
    verify_calls: list[str] = []
    now = [2000.0]

    def _verifier(tok: str) -> tuple[int, str]:
        verify_calls.append(hashlib.sha256(tok.encode("utf-8")).hexdigest())
        if tok == TEST_SECRET_TOKEN:
            return TEST_USER_ID, TEST_LOGIN
        if tok == "ghp_rate_limited":
            raise SubmitAuthUnavailableError("auth provider rate limit exceeded")
        raise SubmitAuthError("invalid or unauthorized GitHub token")

    svc = SubmitService(
        queue_db_path=qdb,
        repo_root=REPO_ROOT,
        token_verifier=_verifier,
        paper_text_provider=_default_text_provider,
        auth_cache_ttl_seconds=120.0,
        negative_auth_cache_ttl_seconds=15.0,
        auth_clock=lambda: now[0],
    )
    # Valid token caches under SHA-256 only (never raw token)
    uid, login, _ = svc.authenticate(f"Bearer {TEST_SECRET_TOKEN}")
    assert (uid, login) == (TEST_USER_ID, TEST_LOGIN)
    token_sha = hashlib.sha256(TEST_SECRET_TOKEN.encode("utf-8")).hexdigest()
    assert TEST_SECRET_TOKEN not in svc._auth_cache._entries
    assert token_sha in svc._auth_cache._entries

    # Non-Bearer scheme with VALID token is rejected (pins s09)
    with pytest.raises(SubmitAuthError):
        svc.authenticate(f"Token {TEST_SECRET_TOKEN}")

    # Negative cache prevents repeated verifier calls for bad tokens until TTL expires (15s)
    verify_calls.clear()
    bad_tok = "ghp_bad_cached_token_value_111"
    bad_sha = hashlib.sha256(bad_tok.encode("utf-8")).hexdigest()
    with pytest.raises(SubmitAuthError):
        svc.authenticate(f"Bearer {bad_tok}")
    assert len(verify_calls) == 1
    assert bad_tok not in svc._neg_auth_cache._entries
    assert bad_sha in svc._neg_auth_cache._entries
    with pytest.raises(SubmitAuthError):
        svc.authenticate(f"Bearer {bad_tok}")
    assert len(verify_calls) == 1  # negative cache hit!
    now[0] = 2020.0
    with pytest.raises(SubmitAuthError):
        svc.authenticate(f"Bearer {bad_tok}")
    assert len(verify_calls) == 2

    # App-level auth-before-stream and chunked stream cap without Content-Length (pins s04 and F6)
    app = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_verifier,
        submit_paper_text_provider=_default_text_provider,
    )

    async def _raw_post(headers: list[tuple[bytes, bytes]], chunks: list[bytes]) -> tuple[int, bytes, int]:
        sent_messages: list[dict[str, Any]] = []
        idx = 0

        async def receive() -> dict[str, Any]:
            nonlocal idx
            if idx < len(chunks):
                chunk = chunks[idx]
                idx += 1
                return {"type": "http.request", "body": chunk, "more_body": idx < len(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg: dict[str, Any]) -> None:
            sent_messages.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/submit",
            "raw_path": b"/api/v1/submit",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8090),
        }
        await app(scope, receive, send)
        start = next(m for m in sent_messages if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in sent_messages if m["type"] == "http.response.body")
        return int(start["status"]), body, idx

    # Unauthenticated request must NOT read body stream chunks at all
    st_unauth, _, chunks_read = asyncio.run(
        _raw_post([(b"host", b"127.0.0.1"), (b"authorization", b"Token " + TEST_SECRET_TOKEN.encode("ascii"))], [b"{}"])
    )
    assert st_unauth == 401
    assert chunks_read == 0

    # Rate-limited auth verifier maps to HTTP 503 (never 401)
    st_503, _, chunks_read_503 = asyncio.run(
        _raw_post([(b"host", b"127.0.0.1"), (b"authorization", b"Bearer ghp_rate_limited")], [b"{}"])
    )
    assert st_503 == 503
    assert chunks_read_503 == 0

    # Chunked body without Content-Length exceeding MAX_SUBMIT_BODY_BYTES (but < 10x) -> 413
    over_chunks = [b"x" * (1024 * 1024), b"y" * (1024 * 1024 + 10)]
    st_413, _, _ = asyncio.run(
        _raw_post(
            [(b"host", b"127.0.0.1"), (b"authorization", f"Bearer {TEST_SECRET_TOKEN}".encode("ascii"))],
            over_chunks,
        )
    )
    assert st_413 == 413

    # data.yaml contributor and contributor_id pins (s17, s18)
    client = TestClient(app)
    bad_d_login = _sample_v04_files("PMC9100120", pmid="39100120", doi="10.1234/120")
    bad_d_login["data.yaml"] = yaml.safe_dump(
        {
            "data_schema_version": "0.1",
            "paper_id": "PMC9100120",
            "provenance": {"contributor": "mallory", "contributor_id": TEST_USER_ID, "agent": "a", "model": "m"},
            "tables": [],
        },
        sort_keys=False,
    )
    r_s17 = client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": [{"pmcid": "PMC9100120", "files": bad_d_login}]})
    assert r_s17.status_code == 422
    assert any(e["code"] == "data_contributor_mismatch" for e in r_s17.json()["errors"])

    bad_d_uid = _sample_v04_files("PMC9100121", pmid="39100121", doi="10.1234/121")
    bad_d_uid["data.yaml"] = yaml.safe_dump(
        {
            "data_schema_version": "0.1",
            "paper_id": "PMC9100121",
            "provenance": {"contributor": TEST_LOGIN, "contributor_id": 999999, "agent": "a", "model": "m"},
            "tables": [],
        },
        sort_keys=False,
    )
    r_s18 = client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": [{"pmcid": "PMC9100121", "files": bad_d_uid}]})
    assert r_s18.status_code == 422
    assert any(e["code"] == "data_contributor_id_mismatch" for e in r_s18.json()["errors"])


def test_submit_account_quotas_return_429_and_client_sanitizes_terminal_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"
    app = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier({"tok_a": (101, "alice-bio"), "tok_b": (202, "bob-bio")}),
        submit_paper_text_provider=_default_text_provider,
        submit_max_active_papers_per_account=2,
        submit_max_active_bytes_per_account=16 * 1024,
    )
    client = TestClient(app)

    for idx in range(2):
        pm = f"PMC910030{idx}"
        r = client.post(
            "/api/v1/submit",
            headers=_auth_headers("tok_a"),
            json={"papers": [{"pmcid": pm, "files": _sample_v04_files(pm, contributor="alice-bio", pmid=f"3910030{idx}", doi=f"10.1234/30{idx}")}]},
        )
        assert r.status_code == 202, r.text

    # 3rd paper for alice-bio exceeds per-account cap -> 429; bob-bio still succeeds
    r_429 = client.post(
        "/api/v1/submit",
        headers=_auth_headers("tok_a"),
        json={"papers": [{"pmcid": "PMC9100302", "files": _sample_v04_files("PMC9100302", contributor="alice-bio", pmid="39100302", doi="10.1234/302")}]},
    )
    assert r_429.status_code == 429
    assert "Retry-After" in r_429.headers

    r_bob = client.post(
        "/api/v1/submit",
        headers=_auth_headers("tok_b"),
        json={"papers": [{"pmcid": "PMC9100303", "files": _sample_v04_files("PMC9100303", contributor="bob-bio", pmid="39100303", doi="10.1234/303")}]},
    )
    assert r_bob.status_code == 202

    # Byte quota check -> 429
    qdb_bytes = tmp_path / "submit_bytes.sqlite"
    app_bytes = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb_bytes,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(),
        submit_paper_text_provider=_default_text_provider,
        submit_max_active_papers_per_account=50,
        submit_max_active_bytes_per_account=500,
    )
    r_bytes_429 = TestClient(app_bytes).post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100304", "files": _sample_v04_files("PMC9100304", pmid="39100304", doi="10.1234/304")}]},
    )
    assert r_bytes_429.status_code == 429

    # Client terminal sanitization (F7)
    assert sanitize_terminal_text("ok\x1b[31mred\x1b[0m\x07\nline") == "ok red line"

    paper_dir = tmp_path / "papers" / "PMC9100" / "PMC9100305"
    paper_dir.mkdir(parents=True)
    for fname, txt in _sample_v04_files("PMC9100305", pmid="39100305", doi="10.1234/305").items():
        (paper_dir / fname).write_text(txt, encoding="utf-8")

    server_mode = {"mode": "error"}

    class _DirtyHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            if server_mode["mode"] == "error":
                self.send_response(422)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":"bad \x1b[31mANSI\x1b[0m\x07msg"}')
                return
            self.send_response(202)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "submissions": [
                            {
                                "pmcid": "PMC9100305\x1b[2J",
                                "submission_id": "sub_1234567890abcdef\x07",
                                "status": "queued\x1b[32m",
                            }
                        ]
                    }
                ).encode("utf-8")
            )

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _DirtyHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("A4B_SUBMIT_TOKEN", TEST_SECRET_TOKEN)
        url = f"http://127.0.0.1:{httpd.server_port}/api/v1/submit"
        rc_err = a4b_cli.main(["submit-api", str(paper_dir), "--url", url, "--allow-http-localhost"])
        assert rc_err == 1
        err_out = capsys.readouterr().err
        assert "\x1b" not in err_out and "\x07" not in err_out

        server_mode["mode"] = "ok"
        rc_ok = a4b_cli.main(["submit-api", str(paper_dir), "--url", url, "--allow-http-localhost"])
        assert rc_ok == 0
        ok_out = capsys.readouterr().out
        assert "\x1b" not in ok_out and "\x07" not in ok_out
        assert "PMC9100305" in ok_out
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_flusher_cat_file_resilience_unique_branches_reconciliation_and_mutant_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    repo = tmp_path / "repo"
    init_git_repo(repo)
    run_git(repo, "remote", "add", "origin", str(bare))

    # Pre-existing papers on main:
    # 1) PMC9100498 with unparseable YAML (pmid: !!str ...) -> must be recorded & skipped, not abort flush!
    # 2) PMC9100499 with pmid 39100499 and doi 10.1234/main499 -> must reject duplicate pmid/doi
    ex_bad = repo / "papers" / "PMC9100" / "PMC9100498"
    ex_bad.mkdir(parents=True)
    for k, v in _sample_v04_files("PMC9100498", pmid="39100498", doi="10.1234/498").items():
        (ex_bad / k).write_text(v.replace("pmid: '39100498'", "pmid: !!str 39100498"), encoding="utf-8")

    ex_good = repo / "papers" / "PMC9100" / "PMC9100499"
    ex_good.mkdir(parents=True)
    for k, v in _sample_v04_files("PMC9100499", pmid="39100499", doi="10.1234/main499").items():
        (ex_good / k).write_text(v, encoding="utf-8")

    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-qm", "Main papers")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "branch", "-f", "origin/main", "HEAD")

    qdb = tmp_path / "submit_queue.sqlite"
    from a4b.server.submit import init_submit_queue_db

    init_submit_queue_db(qdb)

    # Signed queued rows pinning f04, f05, f06, f12, f13, f14, plus two valid rows
    f_bad_contrib = _sample_v04_files("PMC9100401", contributor="mallory", pmid="39100401", doi="10.1234/401")
    f_bad_cid = _sample_v04_files("PMC9100402", contributor_id=999999, pmid="39100402", doi="10.1234/402")
    f_bad_pmcid = _sample_v04_files("PMC9100403", pmid="39100403", doi="10.1234/403")
    f_bad_pmcid["paper.yaml"] = f_bad_pmcid["paper.yaml"].replace("paper_id: PMC9100403", "paper_id: PMC9999999")
    f_dup_main_pmid = _sample_v04_files("PMC9100404", pmid="39100499", doi="10.1234/404")
    f_dup_main_doi = _sample_v04_files("PMC9100405", pmid="39100405", doi="https://doi.org/10.1234/MAIN499")
    f_valid_1 = _sample_v04_files("PMC9100406", pmid="39100406", doi="10.1234/406")
    f_dup_batch_pmid = _sample_v04_files("PMC9100407", pmid="39100406", doi="10.1234/407")

    _signed_queue_row(qdb, sub_id="sub_0000000000000401", pmcid="PMC9100401", files=f_bad_contrib, pmid="39100401", doi="10.1234/401")
    _signed_queue_row(qdb, sub_id="sub_0000000000000402", pmcid="PMC9100402", files=f_bad_cid, pmid="39100402", doi="10.1234/402")
    _signed_queue_row(qdb, sub_id="sub_0000000000000403", pmcid="PMC9100403", files=f_bad_pmcid, pmid="39100403", doi="10.1234/403")
    _signed_queue_row(qdb, sub_id="sub_0000000000000404", pmcid="PMC9100404", files=f_dup_main_pmid, pmid="39100499", doi="10.1234/404")
    _signed_queue_row(qdb, sub_id="sub_0000000000000405", pmcid="PMC9100405", files=f_dup_main_doi, pmid="39100405", doi="10.1234/main499")
    _signed_queue_row(qdb, sub_id="sub_0000000000000406", pmcid="PMC9100406", files=f_valid_1, pmid="39100406", doi="10.1234/406")
    _signed_queue_row(qdb, sub_id="sub_0000000000000407", pmcid="PMC9100407", files=f_dup_batch_pmid, pmid="39100406", doi="10.1234/407")

    # Local mock GitHub API for --create-pr and reconciliation
    pr_counter = [100]
    created_prs: list[dict[str, Any]] = []
    pr_states: dict[int, dict[str, Any]] = {}

    class _GHMock(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            pr_counter[0] += 1
            num = pr_counter[0]
            created_prs.append({"number": num, **body})
            pr_states[num] = {"number": num, "state": "open", "merged": False, "merged_at": None}
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"number": num}).encode("utf-8"))

        def do_GET(self) -> None:
            if "/pulls/" in self.path:
                num = int(self.path.rsplit("/", 1)[-1])
                doc = pr_states.get(num, {"number": num, "state": "open", "merged": False, "merged_at": None})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(doc).encode("utf-8"))
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _GHMock)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        api_base = f"http://127.0.0.1:{httpd.server_port}"
        monkeypatch.setenv("TEST_GH_TOKEN", "ghp_flush_test_token")
        res1 = flush_submissions.flush_submissions(
            queue_db_path=qdb,
            repo_root=repo,
            base_ref="origin/main",
            fetch=True,
            push=True,
            create_pr=True,
            github_repo="Harlan144/Agents4Bio",
            github_token_env="TEST_GH_TOKEN",
            api_base_url=api_base,
            allow_local_remote=True,
        )
        assert res1["counts"] == {"queued_read": 7, "accepted": 1, "rejected": 6}
        assert [a["pmcid"] for a in res1["accepted"]] == ["PMC9100406"]
        assert res1["branch"].startswith("bot/batch-merge-submit-")
        assert res1["pr_number"] == 101
        assert len(res1["skipped_main_papers"]) == 1
        assert res1["skipped_main_papers"][0]["path"] == "papers/PMC9100/PMC9100498/paper.yaml"
        rej_reasons = {r["pmcid"]: r["reason"] for r in res1["rejected"]}
        assert "contributor" in rej_reasons["PMC9100401"]
        assert "contributor_id" in rej_reasons["PMC9100402"]
        assert "paper_id/pmcid" in rej_reasons["PMC9100403"]
        assert "duplicate pmid" in rej_reasons["PMC9100404"]
        assert "duplicate doi" in rej_reasons["PMC9100405"]
        assert "duplicate pmid" in rej_reasons["PMC9100407"]

        # Second flush without merging PR #101 succeeds on a new unique branch submit-batch-<batch_id>
        f_valid_2 = _sample_v04_files("PMC9100408", pmid="39100408", doi="10.1234/408")
        _signed_queue_row(qdb, sub_id="sub_0000000000000408", pmcid="PMC9100408", files=f_valid_2, pmid="39100408", doi="10.1234/408")
        res2 = flush_submissions.flush_submissions(
            queue_db_path=qdb,
            repo_root=repo,
            base_ref="origin/main",
            fetch=True,
            push=True,
            create_pr=True,
            github_repo="Harlan144/Agents4Bio",
            github_token_env="TEST_GH_TOKEN",
            api_base_url=api_base,
            allow_local_remote=True,
        )
        assert res2["counts"] == {"queued_read": 1, "accepted": 1, "rejected": 0}
        assert res2["branch"].startswith("bot/batch-merge-submit-")
        assert res2["branch"] != res1["branch"]
        assert res2["pr_number"] == 102

        # Reconcile: PR #101 landed on origin/main, PR #102 closed without merge -> merged / rejected (unblocking resubmission)
        run_git(repo, "push", "-q", "origin", f"{res1['head_sha']}:refs/heads/main")
        run_git(repo, "fetch", "-q", "origin")
        pr_states[101] = {"number": 101, "state": "closed", "merged": True, "merged_at": "2026-12-14T01:00:00Z"}
        pr_states[102] = {"number": 102, "state": "closed", "merged": False, "merged_at": None}
        rec = flush_submissions.reconcile_batched_submissions(
            queue_db_path=qdb,
            repo_root=repo,
            github_repo="Harlan144/Agents4Bio",
            github_token_env="TEST_GH_TOKEN",
            api_base_url=api_base,
            allow_local_remote=True,
        )
        assert [m["pmcid"] for m in rec["reconciled"]["merged"]] == ["PMC9100406"]
        assert [r["pmcid"] for r in rec["reconciled"]["rejected"]] == ["PMC9100408"]

        # Closed PR row moved to rejected, so PMC9100408 can be resubmitted via /api/v1/submit!
        bundle = _make_min_bundle(tmp_path)
        app = create_app(
            bundle,
            enable_submit=True,
            submit_queue_db=qdb,
            submit_repo_root=REPO_ROOT,
            submit_token_verifier=_make_verifier(),
            submit_paper_text_provider=_default_text_provider,
        )
        r_resub = TestClient(app).post(
            "/api/v1/submit",
            headers=_auth_headers(),
            json={"papers": [{"pmcid": "PMC9100408", "files": f_valid_2}]},
        )
        assert r_resub.status_code == 202, r_resub.text
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---------------------------------------------------------------- 9. R4 gate parity, partial-merge reconcile, KAN-349, and mutant pins


def test_admission_enforces_licence_sources_data_provenance_soft_limits_and_case_insensitive_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    import a4b.data_tables as DT
    import a4b.server.submit as SUB
    from conftest import build_data_doc

    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"

    seen_calls: list[dict[str, Any]] = []
    entry_override: dict[str, Any] = {}
    data_override: dict[str, Any] = {}

    def _spy_check_entry(folder: Path, **kw: Any) -> dict[str, Any]:
        seen_calls.append({"fn": "check_entry", **kw})
        base = {
            "result": "passed",
            "errors": [],
            "text_source": "fetched",
            "identity": "checked against the article's own identifiers",
            "licence": "checked against Europe PMC",
        }
        base.update(entry_override)
        return base

    def _spy_check_data(folder: Path, **kw: Any) -> dict[str, Any]:
        seen_calls.append({"fn": "check_data_entry", **kw})
        base = {"passed": True, "errors": []}
        base.update(data_override)
        return base

    monkeypatch.setattr(SUB.paper_check_v02, "check_entry", _spy_check_entry)
    monkeypatch.setattr(DT, "check_data_entry", _spy_check_data)

    app = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(),
    )
    client = TestClient(app)

    # 1. Default admission asks for verify_licence=True & verify_sources=True and accepts valid data.yaml
    f_ok = _sample_v04_files("PMC9100501", pmid="39100501", doi="10.1234/501")
    f_ok["data.yaml"] = yaml.safe_dump(
        build_data_doc([], paper_id="PMC9100501", contributor=TEST_LOGIN, contributor_id=TEST_USER_ID),
        sort_keys=False,
    )
    r_ok = client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": [{"pmcid": "PMC9100501", "files": f_ok}]})
    assert r_ok.status_code == 202, r_ok.text
    ce_call = next(c for c in seen_calls if c["fn"] == "check_entry")
    cd_call = next(c for c in seen_calls if c["fn"] == "check_data_entry")
    assert ce_call["verify_licence"] is True
    assert cd_call["verify_sources"] is True

    # 2. Enforces text_source == 'fetched', verified identity, and verified licence
    for bad_fields in (
        {"text_source": "none"},
        {"identity": "not checked: no text"},
        {"licence": "mismatch"},
    ):
        entry_override.clear()
        entry_override.update(bad_fields)
        f_bad = _sample_v04_files("PMC9100502", pmid="39100502", doi="10.1234/502")
        r_bad = client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": [{"pmcid": "PMC9100502", "files": f_bad}]})
        assert r_bad.status_code == 422
    entry_override.clear()

    # 3. Unverified data sources (not_checked=True or passed=False) are refused
    data_override.update({"passed": False, "not_checked": True, "reason": "Europe PMC unreachable"})
    f_src = {
        **_sample_v04_files("PMC9100503", pmid="39100503", doi="10.1234/503"),
        "data.yaml": yaml.safe_dump(
            build_data_doc([], paper_id="PMC9100503", contributor=TEST_LOGIN, contributor_id=TEST_USER_ID),
            sort_keys=False,
        ),
    }
    r_src = client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": [{"pmcid": "PMC9100503", "files": f_src}]})
    assert r_src.status_code == 422
    data_override.clear()

    # 4. data.yaml provenance flow mapping, continuation-line login, and >- block scalar are refused
    base_data = yaml.safe_dump(
        build_data_doc([], paper_id="PMC9100504", contributor=TEST_LOGIN, contributor_id=TEST_USER_ID),
        sort_keys=False,
    )
    prov_block = (
        f"provenance:\n  contributor: {TEST_LOGIN}\n  contributor_id: {TEST_USER_ID}\n"
        "  agent: a\n  model: m\n  submitted_at: '2026-12-06T05:13:00Z'\n"
    )
    idx_prov = base_data.index("provenance:\n")
    prefix = base_data[:idx_prov]
    suffix = base_data[base_data.index("tables:") :]
    for bad_prov in (
        f"provenance: {{contributor: {TEST_LOGIN}, contributor_id: {TEST_USER_ID}, agent: a, model: m, submitted_at: '2026-12-06T05:13:00Z'}}\n",
        f"provenance:\n  contributor:\n    {TEST_LOGIN}\n  contributor_id: {TEST_USER_ID}\n  agent: a\n  model: m\n  submitted_at: '2026-12-06T05:13:00Z'\n",
        f"provenance:\n  contributor: >-\n    {TEST_LOGIN}\n  contributor_id: {TEST_USER_ID}\n  agent: a\n  model: m\n  submitted_at: '2026-12-06T05:13:00Z'\n",
    ):
        f_prov = _sample_v04_files("PMC9100504", pmid="39100504", doi="10.1234/504")
        f_prov["data.yaml"] = prefix + bad_prov + suffix
        r_prov = client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": [{"pmcid": "PMC9100504", "files": f_prov}]})
        assert r_prov.status_code == 422
        assert any(e["code"] == "data_provenance_format" for e in r_prov.json()["errors"])

    # 5. Soft limits (>400 claims) are refused at admission
    f_soft = _sample_v04_files("PMC9100505", pmid="39100505", doi="10.1234/505")
    cd = yaml.safe_load(f_soft["claims.yaml"])
    c0 = cd["claims"][0]
    cd["claims"] = [dict(copy.deepcopy(c0), claim_id=f"PMC9100505.c{i:03d}") for i in range(1, 402)]
    f_soft["claims.yaml"] = yaml.safe_dump(cd, sort_keys=False)
    r_soft = client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": [{"pmcid": "PMC9100505", "files": f_soft}]})
    assert r_soft.status_code == 422
    assert any(e["code"] == "soft_limit_exceeded" for e in r_soft.json()["errors"])

    # 6. paper.yaml contributor requires exact case (KAN-165 R4 N3); data.yaml contributor stays case-insensitive
    f_bad_case = _sample_v04_files("PMC9100506", contributor="Alice-Bio", pmid="39100506", doi="10.1234/506")
    r_bad_case = client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": [{"pmcid": "PMC9100506", "files": f_bad_case}]})
    assert r_bad_case.status_code == 422, r_bad_case.text
    assert r_bad_case.json()["errors"][0]["code"] == "contributor_mismatch"

    f_case = _sample_v04_files("PMC9100506", contributor=TEST_LOGIN, pmid="39100506", doi="10.1234/506")
    f_case["data.yaml"] = yaml.safe_dump(
        build_data_doc([], paper_id="PMC9100506", contributor="Alice-Bio", contributor_id=TEST_USER_ID),
        sort_keys=False,
    )
    r_case = client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": [{"pmcid": "PMC9100506", "files": f_case}]})
    assert r_case.status_code == 202, r_case.text

    six_papers = [
        {"pmcid": f"PMC910051{i}", "files": _sample_v04_files(f"PMC910051{i}", pmid=f"3910051{i}", doi=f"10.1234/51{i}")}
        for i in range(6)
    ]
    assert client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": six_papers}).status_code == 422
    assert client.post("/api/v1/submit", headers=_auth_headers(), json={"papers": six_papers[:5]}).status_code == 202


def test_reconcile_partial_merge_timeout_and_per_pr_error_resilience(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    repo = tmp_path / "repo"
    init_git_repo(repo)
    run_git(repo, "remote", "add", "origin", str(bare))
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "fetch", "-q", "origin")

    qdb = tmp_path / "submit_queue.sqlite"
    from a4b.server.submit import init_submit_queue_db

    init_submit_queue_db(qdb)

    # Batch 1: PMC9100601 + PMC9100602 -> PR #10 (partial merge: only 601 lands on main while PR #10 stays open)
    f_601 = _sample_v04_files("PMC9100601", pmid="39100601", doi="10.1234/601")
    f_602 = _sample_v04_files("PMC9100602", pmid="39100602", doi="10.1234/602")
    # Batch 2: PMC9100603 -> PR #11 (status fetch fails with HTTP 500; must not abort flush)
    f_603 = _sample_v04_files("PMC9100603", pmid="39100603", doi="10.1234/603")
    # Batch 3: PMC9100604 -> no PR number (pr_number IS NULL), lands directly on main
    f_604 = _sample_v04_files("PMC9100604", pmid="39100604", doi="10.1234/604")

    _signed_queue_row(qdb, sub_id="sub_0000000000000601", pmcid="PMC9100601", files=f_601, pmid="39100601", doi="10.1234/601", status="batched", pr_number=10)
    _signed_queue_row(qdb, sub_id="sub_0000000000000602", pmcid="PMC9100602", files=f_602, pmid="39100602", doi="10.1234/602", status="batched", pr_number=10)
    _signed_queue_row(qdb, sub_id="sub_0000000000000603", pmcid="PMC9100603", files=f_603, pmid="39100603", doi="10.1234/603", status="batched", pr_number=11)
    _signed_queue_row(qdb, sub_id="sub_0000000000000604", pmcid="PMC9100604", files=f_604, pmid="39100604", doi="10.1234/604", status="batched", pr_number=None)

    # Land PMC9100601 and PMC9100604 on origin/main
    for pm, files_map in (("PMC9100601", f_601), ("PMC9100604", f_604)):
        pdir = repo / "papers" / pm[:7] / pm
        pdir.mkdir(parents=True)
        for k, v in files_map.items():
            (pdir / k).write_text(v, encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-qm", "Partial merge of 601 and 604")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "fetch", "-q", "origin")

    closed_prs: list[int] = []

    def _fetcher(pr_num: int) -> dict[str, Any]:
        if pr_num == 11:
            raise flush_submissions.FlushError("simulated 500 on PR #11")
        return {"number": pr_num, "state": "open", "merged": False, "merged_at": None}

    now_dt = datetime(2026, 12, 14, 0, 1, 0, tzinfo=timezone.utc)
    rec1 = flush_submissions.reconcile_batched_submissions(
        queue_db_path=qdb,
        repo_root=repo,
        pr_status_fetcher=_fetcher,
        pr_closer=closed_prs.append,
        pr_timeout_seconds=86400,
        now_utc=now_dt,
    )
    assert sorted(m["pmcid"] for m in rec1["reconciled"]["merged"]) == ["PMC9100601", "PMC9100604"]
    assert sorted(o["pmcid"] for o in rec1["reconciled"]["open"]) == ["PMC9100602", "PMC9100603"]
    assert closed_prs == []

    # Past timeout (25h later): both PR #10 (still open) and PR #11 (pr_failed) time out (KAN-165 R4 N1)
    rec2 = flush_submissions.reconcile_batched_submissions(
        queue_db_path=qdb,
        repo_root=repo,
        pr_status_fetcher=_fetcher,
        pr_closer=closed_prs.append,
        pr_timeout_seconds=86400,
        now_utc=now_dt + timedelta(hours=25),
    )
    assert sorted(r["pmcid"] for r in rec2["reconciled"]["rejected"]) == ["PMC9100602", "PMC9100603"]
    reasons = {r["pmcid"]: r["reason"] for r in rec2["reconciled"]["rejected"]}
    assert "timed_out_open_pr" in reasons["PMC9100602"]
    assert "status fetch failed" in reasons["PMC9100603"]
    assert closed_prs == [10, 11]
    assert rec2["reconciled"]["open"] == []


def test_kan349_end_to_end_multi_contributor_lookup_and_github_app_jwt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    from _paper_gate import common as gate_common, validation as gate_val

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    repo = tmp_path / "repo"
    init_git_repo(repo)
    run_git(repo, "remote", "add", "origin", str(bare))
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "fetch", "-q", "origin")

    qdb = tmp_path / "submit_queue.sqlite"
    from a4b.server.submit import init_submit_queue_db

    init_submit_queue_db(qdb)

    # Multi-contributor queue entries + N2 unparseable main paper + N3 doi: space + N7 case-insensitive contributor
    ex_n2 = repo / "papers" / "PMC9100" / "PMC9100798"
    ex_n2.mkdir(parents=True)
    for k, v in _sample_v04_files("PMC9100798", pmid="39100798", doi="doi: 10.1234/space798").items():
        (ex_n2 / k).write_text(v.replace("pmid: '39100798'", "pmid: !!str 39100798"), encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-qm", "N2 and N3 main fixture")
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "fetch", "-q", "origin")

    f_alice = _sample_v04_files("PMC9100701", contributor="Alice-Bio", contributor_id=101, pmid="39100701", doi="10.1234/701")
    f_bob = _sample_v04_files("PMC9100702", contributor="bob-bio", contributor_id=202, pmid="39100702", doi="10.1234/702")
    f_dup_n2 = _sample_v04_files("PMC9100703", contributor="bob-bio", contributor_id=202, pmid="39100798", doi="10.1234/703")
    f_dup_n3 = _sample_v04_files("PMC9100704", contributor="bob-bio", contributor_id=202, pmid="39100704", doi="10.1234/space798")

    _signed_queue_row(qdb, sub_id="sub_0000000000000701", pmcid="PMC9100701", files=f_alice, contributor="alice-bio", contributor_id=101, pmid="39100701", doi="10.1234/701")
    _signed_queue_row(qdb, sub_id="sub_0000000000000702", pmcid="PMC9100702", files=f_bob, contributor="bob-bio", contributor_id=202, pmid="39100702", doi="10.1234/702")
    _signed_queue_row(qdb, sub_id="sub_0000000000000703", pmcid="PMC9100703", files=f_dup_n2, contributor="bob-bio", contributor_id=202, pmid="39100798", doi="10.1234/703")
    _signed_queue_row(qdb, sub_id="sub_0000000000000704", pmcid="PMC9100704", files=f_dup_n3, contributor="bob-bio", contributor_id=202, pmid="39100704", doi="10.1234/space798")

    # Generate ephemeral RSA key for GitHub App JWT minting test
    pem_path = tmp_path / "app_key.pem"
    subprocess.run(["openssl", "genrsa", "-out", str(pem_path), "2048"], check=True, capture_output=True)

    seen_auth_headers: list[str] = []
    seen_jwt_claims: list[dict[str, Any]] = []
    access_token_docs: list[dict[str, Any]] = []
    created_pr_docs: list[dict[str, Any]] = []

    class _AppMock(BaseHTTPRequestHandler):
        def _decode_jwt(self, auth_hdr: str) -> None:
            tok = auth_hdr.split(" ", 1)[1]
            parts = tok.split(".")
            assert len(parts) == 3
            pad = "=" * (-len(parts[1]) % 4)
            seen_jwt_claims.append(json.loads(base64.urlsafe_b64decode(parts[1] + pad).decode("utf-8")))

        def do_GET(self) -> None:
            seen_auth_headers.append(self.headers.get("Authorization", ""))
            if self.path == "/repos/Harlan144/Agents4Bio/installation":
                self._decode_jwt(self.headers["Authorization"])
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"id": 98765}).encode("utf-8"))
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            auth = self.headers.get("Authorization", "")
            seen_auth_headers.append(auth)
            if self.path == "/app/installations/98765/access_tokens":
                self._decode_jwt(auth)
                access_token_docs.append(json.loads(raw.decode("utf-8") or "{}"))
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"token": "ghs_minted_install_token"}).encode("utf-8"))
                return
            if self.path == "/repos/Harlan144/Agents4Bio/pulls":
                assert auth == "Bearer ghs_minted_install_token"
                doc = json.loads(raw.decode("utf-8"))
                created_pr_docs.append(doc)
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"number": 555}).encode("utf-8"))
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _AppMock)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("A4B_APP_ID", "777888")
        monkeypatch.setenv("A4B_APP_PRIVATE_KEY_PATH", str(pem_path))
        res = flush_submissions.flush_submissions(
            queue_db_path=qdb,
            repo_root=repo,
            base_ref="origin/main",
            fetch=True,
            push=True,
            create_pr=True,
            github_repo="Harlan144/Agents4Bio",
            api_base_url=f"http://127.0.0.1:{httpd.server_port}",
            allow_local_remote=True,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert res["counts"] == {"queued_read": 4, "accepted": 2, "rejected": 2}
    assert sorted(a["pmcid"] for a in res["accepted"]) == ["PMC9100701", "PMC9100702"]
    assert res["branch"] == f"bot/batch-merge-submit-{res['batch_id']}"
    assert res["pr_number"] == 555
    assert seen_jwt_claims and all(c["iss"] == "777888" for c in seen_jwt_claims)
    assert access_token_docs and access_token_docs[0].get("permissions") == {
        "contents": "write",
        "pull_requests": "write",
        "issues": "write",
    }
    assert created_pr_docs and created_pr_docs[0]["head"] == res["branch"]

    # Simulate bot merge onto main and verify KAN-349 lookup_original_contributor_id resolves both contributors
    head_sha = res["head_sha"]
    assert head_sha
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "--ff-only", "-q", head_sha)
    assert run_git(repo, "rev-parse", "HEAD") == head_sha

    app_bot = {"id": gate_common.APP_BOT_ID, "login": gate_common.APP_BOT_LOGIN, "type": "Bot"}
    pr_obj = {
        "number": 555,
        "merged_at": "2026-12-14T02:00:00Z",
        "merge_commit_sha": head_sha,
        "base": {"ref": "main"},
        "head": {"ref": res["branch"], "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": app_bot,
        "merged_by": app_bot,
    }

    class _LookupAPI:
        repo = "Harlan144/Agents4Bio"

        def list_commit_pulls(self, sha: str) -> list[dict[str, Any]]:
            return [pr_obj] if sha == head_sha else []

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            assert pr_number == 555
            return pr_obj

    api = _LookupAPI()
    assert gate_val.lookup_original_contributor_id(api, repo, "papers/PMC9100/PMC9100701") == 101
    assert gate_val.lookup_original_contributor_id(api, repo, "papers/PMC9100/PMC9100702") == 202


def test_r4_mutant_pins_unhashable_anchor_batched_quota_pr422_allowlist_and_file_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"
    app = create_app(
        bundle,
        enable_submit=True,
        submit_queue_db=qdb,
        submit_repo_root=REPO_ROOT,
        submit_token_verifier=_make_verifier(),
        submit_paper_text_provider=_default_text_provider,
        submit_max_active_papers_per_account=2,
    )
    no_exc_client = TestClient(app, raise_server_exceptions=False)

    # Pin s13: unhashable YAML key {[1, 2]: 1} -> 422 (never 500)
    f_unhash = _sample_v04_files("PMC9100801", pmid="39100801", doi="10.1234/801")
    f_unhash["paper.yaml"] = f_unhash["paper.yaml"] + "{[1, 2]: 1}: bad\n"
    r_s13 = no_exc_client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100801", "files": f_unhash}]},
    )
    assert r_s13.status_code == 422

    # Pin r3_s_anchor_alias_token_allowed: unused anchor (&a without *a) -> 422
    f_anchor = _sample_v04_files("PMC9100802", pmid="39100802", doi="10.1234/802")
    f_anchor["paper.yaml"] = f_anchor["paper.yaml"].replace(
        "title: Synthetic validation paper PMC9100802",
        "title: &a Synthetic validation paper PMC9100802",
    )
    r_anchor = no_exc_client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100802", "files": f_anchor}]},
    )
    assert r_anchor.status_code == 422

    # Pin r3_s_quota_ignores_batched: 2 batched rows count toward active account quota -> 429
    for idx in (1, 2):
        pm = f"PMC910081{idx}"
        _signed_queue_row(
            qdb,
            sub_id=f"sub_000000000000081{idx}",
            pmcid=pm,
            files=_sample_v04_files(pm, pmid=f"3910081{idx}", doi=f"10.1234/81{idx}"),
            status="batched",
            pr_number=810 + idx,
        )
    r_quota = no_exc_client.post(
        "/api/v1/submit",
        headers=_auth_headers(),
        json={"papers": [{"pmcid": "PMC9100813", "files": _sample_v04_files("PMC9100813", pmid="39100813", doi="10.1234/813")}]},
    )
    assert r_quota.status_code == 429

    # Pin r3_f_allowlist_off and r3_f_fetch_file_protocol_allowed and r3_f_pr_422_not_recovered
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    repo = tmp_path / "repo"
    init_git_repo(repo)
    run_git(repo, "remote", "add", "origin", str(bare))
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "fetch", "-q", "origin")

    qdb_f = tmp_path / "flush_pins.sqlite"
    from a4b.server.submit import init_submit_queue_db

    init_submit_queue_db(qdb_f)
    bad_extra = {
        **_sample_v04_files("PMC9100820", pmid="39100820", doi="10.1234/820"),
        "notes.yaml": "ok: true\n",
    }
    _signed_queue_row(qdb_f, sub_id="sub_0000000000000820", pmcid="PMC9100820", files=bad_extra, pmid="39100820", doi="10.1234/820")
    out_allow = flush_submissions.flush_submissions(queue_db_path=qdb_f, repo_root=repo, dry_run=True)
    assert out_allow["counts"]["rejected"] == 1
    assert "disallowed entry file" in out_allow["rejected"][0]["reason"]

    # Fetch against local file:// remote without allow_local_remote=True must fail loudly
    run_git(repo, "remote", "set-url", "origin", bare.as_uri())
    with pytest.raises(flush_submissions.FlushError):
        flush_submissions.flush_submissions(queue_db_path=qdb_f, repo_root=repo, fetch=True, allow_local_remote=False)

    # PR creation 422 recovers existing open PR via GET /pulls
    run_git(repo, "remote", "set-url", "origin", str(bare))
    _signed_queue_row(
        qdb_f,
        sub_id="sub_0000000000000821",
        pmcid="PMC9100821",
        files=_sample_v04_files("PMC9100821", pmid="39100821", doi="10.1234/821"),
        pmid="39100821",
        doi="10.1234/821",
    )
    created_head: list[str] = []

    class _PR422Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            created_head.append(body["head"])
            self.send_response(422)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"message":"A pull request already exists"}')

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            head_ref = created_head[0] if created_head else ""
            self.wfile.write(json.dumps([{"number": 777, "head": {"ref": head_ref}}]).encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _PR422Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("A4B_FLUSH_GITHUB_TOKEN", "ghp_fallback_422_tok")
        res_422 = flush_submissions.flush_submissions(
            queue_db_path=qdb_f,
            repo_root=repo,
            base_ref="origin/main",
            fetch=True,
            push=True,
            create_pr=True,
            github_repo="Harlan144/Agents4Bio",
            api_base_url=f"http://127.0.0.1:{httpd.server_port}",
            allow_local_remote=True,
        )
        assert res_422["pr_number"] == 777
        assert res_422["counts"]["accepted"] == 1
    finally:
        httpd.shutdown()
        httpd.server_close()



def test_r4_n2_n4_n5_90_3a_90_5b_and_mutant_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify KAN-165 R4 N1-N6, 90.3a HTTPS App push/PAT guard, 90.5b stalled alert, and mutant pins."""
    from datetime import datetime, timedelta, timezone
    from a4b.server.submit import init_submit_queue_db

    # N2: bad base_ref raises FlushError in both _collect_main_index and _collect_main_folder_hashes
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    repo = tmp_path / "repo"
    init_git_repo(repo)
    run_git(repo, "remote", "add", "origin", str(bare))
    run_git(repo, "push", "-q", "origin", "main")
    run_git(repo, "fetch", "-q", "origin")

    with pytest.raises(flush_submissions.FlushError, match="does-not-exist"):
        flush_submissions._collect_main_index(repo, "refs/heads/does-not-exist")
    with pytest.raises(flush_submissions.FlushError, match="does-not-exist"):
        flush_submissions._collect_main_folder_hashes(
            repo, "refs/heads/does-not-exist", {"papers/PMC9100/PMC9100999"}
        )

    # N4: A4B_SUBMIT_FETCH_TEXT=0 raises ValueError unless paper_text_provider is injected
    bundle = _make_min_bundle(tmp_path)
    qdb = tmp_path / "submit_queue.sqlite"
    init_submit_queue_db(qdb)
    monkeypatch.setenv("A4B_SUBMIT_FETCH_TEXT", "0")
    with pytest.raises(ValueError, match="A4B_SUBMIT_FETCH_TEXT=0"):
        create_app(
            bundle,
            enable_submit=True,
            submit_queue_db=qdb,
            submit_repo_root=repo,
            submit_token_verifier=_make_verifier(),
        )
    monkeypatch.delenv("A4B_SUBMIT_FETCH_TEXT", raising=False)

    # R4 mutant pins: max_batch > 25 rejected, invalid A4B_APP_ID / symlink / oversized key
    with pytest.raises(ValueError, match="max_batch must be in 1..25"):
        flush_submissions.flush_submissions(
            queue_db_path=qdb,
            repo_root=repo,
            max_batch=26,
        )
    with pytest.raises(flush_submissions.FlushError, match="invalid A4B_APP_ID"):
        flush_submissions._build_github_app_jwt("not-an-id", tmp_path / "missing.pem")

    sym_key = tmp_path / "sym.pem"
    real_key = tmp_path / "real.pem"
    real_key.write_text("dummy", encoding="utf-8")
    sym_key.symlink_to(real_key)
    with pytest.raises(flush_submissions.FlushError, match="regular non-symlink"):
        flush_submissions._build_github_app_jwt("12345", sym_key)

    big_key = tmp_path / "big.pem"
    big_key.write_bytes(b"x" * (flush_submissions.MAX_PRIVATE_KEY_BYTES + 1))
    with pytest.raises(flush_submissions.FlushError, match="byte limit"):
        flush_submissions._build_github_app_jwt("12345", big_key)

    # 90.3a: startup fail-loud if A4B_SUBMIT_ENABLE=1 and A4B_FLUSH_GITHUB_TOKEN is set
    monkeypatch.setenv("A4B_SUBMIT_ENABLE", "1")
    monkeypatch.setenv("A4B_FLUSH_GITHUB_TOKEN", "ghp_forbidden_pat")
    with pytest.raises(flush_submissions.FlushError, match="cannot be used when A4B_SUBMIT_ENABLE=1"):
        flush_submissions.flush_submissions(queue_db_path=qdb, repo_root=repo, push=False)
    with pytest.raises(flush_submissions.FlushError, match="cannot be used when A4B_SUBMIT_ENABLE=1"):
        flush_submissions.reconcile_batched_submissions(queue_db_path=qdb, repo_root=repo)
    monkeypatch.delenv("A4B_FLUSH_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("A4B_SUBMIT_ENABLE", raising=False)

    # N5 + 90.5b + orphan pr_number=None timeout: test pending_pr_closes retry with 0 batched rows,
    # stalled PR alert issue creation (without contributor text), and alert dedup/retry.
    qdb2 = tmp_path / "submit_queue2.sqlite"
    init_submit_queue_db(qdb2)
    f_wait = _sample_v04_files("PMC9100901", pmid="39100901", doi="10.1234/901")
    f_orphan = _sample_v04_files("PMC9100902", pmid="39100902", doi="10.1234/902")
    _signed_queue_row(
        qdb2,
        sub_id="sub_0000000000000901",
        pmcid="PMC9100901",
        files=f_wait,
        pmid="39100901",
        doi="10.1234/901",
        status="batched",
        pr_number=21,
    )
    _signed_queue_row(
        qdb2,
        sub_id="sub_0000000000000902",
        pmcid="PMC9100902",
        files=f_orphan,
        pmid="39100902",
        doi="10.1234/902",
        status="batched",
        pr_number=None,
    )

    alerted_calls: list[tuple[int, dict[str, Any]]] = []
    fail_first_alert = {"fail": True}

    def _mock_alerter(pr_num: int, info: dict[str, Any]) -> int:
        if fail_first_alert["fail"]:
            fail_first_alert["fail"] = False
            raise flush_submissions.FlushError("transient issue API error")
        alerted_calls.append((pr_num, info))
        return 505

    now_dt = datetime(2026, 12, 14, 0, 0, 0, tzinfo=timezone.utc)
    # 7h later (> 6h alert threshold, < 24h timeout): first alert attempt fails, leaving row un-recorded
    rec_alert_fail = flush_submissions.reconcile_batched_submissions(
        queue_db_path=qdb2,
        repo_root=repo,
        pr_status_fetcher=lambda _n: {"number": 21, "state": "open", "merged": False, "merged_at": None},
        pr_alerter=_mock_alerter,
        pr_alert_seconds=21600,
        pr_timeout_seconds=86400,
        now_utc=now_dt + timedelta(hours=7),
    )
    assert rec_alert_fail["reconciled"]["alerted"] == []

    # Next reconcile retries and records alert once (exercising default DEFAULT_PR_ALERT_SECONDS=21600);
    # subsequent call does not duplicate
    monkeypatch.delenv("A4B_FLUSH_PR_ALERT_S", raising=False)
    monkeypatch.delenv("A4B_FLUSH_PR_TIMEOUT_S", raising=False)
    rec_alert_ok = flush_submissions.reconcile_batched_submissions(
        queue_db_path=qdb2,
        repo_root=repo,
        pr_status_fetcher=lambda _n: {"number": 21, "state": "open", "merged": False, "merged_at": None},
        pr_alerter=_mock_alerter,
        pr_alert_seconds=None,
        pr_timeout_seconds=None,
        now_utc=now_dt + timedelta(hours=8),
    )
    assert len(rec_alert_ok["reconciled"]["alerted"]) == 1
    assert rec_alert_ok["reconciled"]["alerted"][0]["issue_number"] == 505
    assert len(alerted_calls) == 1

    # N3: pr_alert_seconds >= pr_timeout_seconds fails loudly
    with pytest.raises(flush_submissions.FlushError, match="strictly less than pr_timeout_seconds"):
        flush_submissions.reconcile_batched_submissions(
            queue_db_path=qdb2,
            repo_root=repo,
            pr_status_fetcher=lambda _n: {"number": 21, "state": "open", "merged": False, "merged_at": None},
            pr_alerter=_mock_alerter,
            pr_alert_seconds=86400,
            pr_timeout_seconds=86400,
            now_utc=now_dt + timedelta(hours=8),
        )

    rec_alert_dedup = flush_submissions.reconcile_batched_submissions(
        queue_db_path=qdb2,
        repo_root=repo,
        pr_status_fetcher=lambda _n: {"number": 21, "state": "open", "merged": False, "merged_at": None},
        pr_alerter=_mock_alerter,
        pr_alert_seconds=21600,
        pr_timeout_seconds=86400,
        now_utc=now_dt + timedelta(hours=9),
    )
    assert rec_alert_dedup["reconciled"]["alerted"] == []
    assert len(alerted_calls) == 1

    # Verify _create_github_alert_issue payload does not include contributor login
    posted_issues: list[dict[str, Any]] = []

    class _IssueHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            posted_issues.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"number": 888}')

        def log_message(self, format: str, *args: Any) -> None:
            return

    issue_srv = ThreadingHTTPServer(("127.0.0.1", 0), _IssueHandler)
    it = threading.Thread(target=issue_srv.serve_forever, daemon=True)
    it.start()
    try:
        issue_num = flush_submissions._create_github_alert_issue(
            repo="Harlan144/Agents4Bio",
            token="ghs_test",
            pr_number=21,
            pmcids=["PMC9100901"],
            submission_ids=["sub_0000000000000901"],
            age_hours=7.5,
            status="open",
            api_base_url=f"http://127.0.0.1:{issue_srv.server_port}",
        )
        assert issue_num == 888
        assert TEST_LOGIN not in posted_issues[0]["body"]
        assert "PMC9100901" in posted_issues[0]["body"]
    finally:
        issue_srv.shutdown()
        issue_srv.server_close()

    # 25h later: simulate pr_closer failing on first timeout sweep so PR #21 lands in pending_pr_closes (N5)
    # while BOTH rows (PR #21 + orphan pr_number=None) transition to rejected
    close_attempts: list[int] = []

    def _flaky_closer(pr_num: int) -> None:
        close_attempts.append(pr_num)
        if len(close_attempts) == 1:
            raise flush_submissions.FlushError("close API transiently down")

    rec_timeout = flush_submissions.reconcile_batched_submissions(
        queue_db_path=qdb2,
        repo_root=repo,
        pr_status_fetcher=lambda _n: {"number": 21, "state": "open", "merged": False, "merged_at": None},
        pr_closer=_flaky_closer,
        pr_timeout_seconds=86400,
        now_utc=now_dt + timedelta(hours=25),
    )
    assert sorted(r["pmcid"] for r in rec_timeout["reconciled"]["rejected"]) == ["PMC9100901", "PMC9100902"]
    assert close_attempts == [21]

    # Now 0 batched rows remain, yet N5 retries pending_pr_closes cleanly and succeeds
    rec_retry_close = flush_submissions.reconcile_batched_submissions(
        queue_db_path=qdb2,
        repo_root=repo,
        pr_status_fetcher=lambda _n: {"number": 21, "state": "open", "merged": False, "merged_at": None},
        pr_closer=_flaky_closer,
        pr_timeout_seconds=86400,
        now_utc=now_dt + timedelta(hours=26),
    )
    assert close_attempts == [21, 21]
    assert rec_retry_close["reconciled"]["rejected"] == []

    # 90.3a HTTPS App push via http.extraheader + secret redaction on git error
    secret_tok = "ghs_redact_me_secret_987654321"
    with pytest.raises(flush_submissions.FlushError) as err_info:
        flush_submissions._git(
            repo,
            "ls-remote",
            f"https://x-access-token:{secret_tok}@127.0.0.1:1/nonexistent.git",
            redact_secrets=(secret_tok,),
        )
    assert secret_tok not in str(err_info.value)

    # Verify push branch passes GIT_CONFIG_COUNT + http.extraheader and redacts token
    recorded_git_calls: list[tuple[tuple[str, ...], dict[str, str] | None, tuple[str, ...]]] = []
    orig_git = flush_submissions._git

    def _spy_git(rroot: Path, *args: str, **kwargs: Any) -> Any:
        if "push" in args:
            recorded_git_calls.append(
                (args, kwargs.get("env_extra"), tuple(kwargs.get("redact_secrets") or ()))
            )
            return subprocess.CompletedProcess(["git", *args], 0, b"", b"")
        return orig_git(rroot, *args, **kwargs)

    qdb3 = tmp_path / "submit_queue3.sqlite"
    init_submit_queue_db(qdb3)
    f_push = _sample_v04_files("PMC9100903", pmid="39100903", doi="10.1234/903")
    _signed_queue_row(qdb3, sub_id="sub_0000000000000903", pmcid="PMC9100903", files=f_push)

    with monkeypatch.context() as mp:
        mp.setattr(flush_submissions, "_git", _spy_git)
        mp.setattr(flush_submissions, "_resolve_github_token", lambda **_kw: "ghs_app_push_secret_123")
        mp.setattr(flush_submissions, "_create_github_pr", lambda **_kw: 999)
        flush_submissions.flush_submissions(
            queue_db_path=qdb3,
            repo_root=repo,
            push=True,
            create_pr=True,
            github_repo="Harlan144/Agents4Bio",
            allow_local_remote=False,
        )
        assert len(recorded_git_calls) == 1
        push_args, push_env, push_redact = recorded_git_calls[0]
        assert "protocol.file.allow=never" in push_args
        assert "https://github.com/Harlan144/Agents4Bio.git" in push_args
        assert push_env is not None
        assert push_env["GIT_CONFIG_COUNT"] == "1"
        assert push_env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
        assert push_env["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic ")
        assert "ghs_app_push_secret_123" in push_redact

    # B2 regression: shipped systemd unit enables A4B_SUBMIT_ENABLE=1 AND PAT fallback refuses without allow_local_remote
    flush_svc_lines = (REPO_ROOT / "server" / "systemd" / "a4b-submit-flush.service").read_text(encoding="utf-8").splitlines()
    unit_env: dict[str, str] = {}
    for ln in flush_svc_lines:
        if ln.startswith("Environment="):
            k, _, v = ln[len("Environment=") :].partition("=")
            unit_env[k] = v
    assert unit_env.get("A4B_SUBMIT_ENABLE") == "1"
    monkeypatch.delenv("A4B_APP_ID", raising=False)
    monkeypatch.delenv("A4B_APP_PRIVATE_KEY_PATH", raising=False)
    for k, v in unit_env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("A4B_FLUSH_GITHUB_TOKEN", "ghp_dummy_forbidden_in_prod")
    with pytest.raises(flush_submissions.FlushError, match="A4B_FLUSH_GITHUB_TOKEN"):
        flush_submissions._resolve_github_token(
            repo="Harlan144/Agents4Bio",
            github_token_env="A4B_FLUSH_GITHUB_TOKEN",
            api_base_url="https://api.github.com",
        )
    monkeypatch.delenv("A4B_SUBMIT_ENABLE", raising=False)
    with pytest.raises(flush_submissions.FlushError, match="allow_local_remote=True"):
        flush_submissions._resolve_github_token(
            repo="Harlan144/Agents4Bio",
            github_token_env="A4B_FLUSH_GITHUB_TOKEN",
            api_base_url="https://api.github.com",
            allow_local_remote=False,
        )
