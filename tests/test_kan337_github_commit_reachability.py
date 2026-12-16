"""Tests for KAN-337: GitHub API commit reachability verification for raw.githubusercontent.com sources."""

from __future__ import annotations

import http.client
import io
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request

import pytest
import yaml

from conftest import build_data_doc, write_data_entry

from a4b import data_tables
from a4b.data_tables import (
    DataTableError,
    GitHubAuthError,
    HostileInputError,
    MAX_GITHUB_API_BYTES,
    MAX_GITHUB_COMPARE_CALLS,
    MAX_GITHUB_REF_PAGES,
    SourcePolicyError,
    SourceVerificationUnavailable,
    USER_AGENT,
    check_data_entry,
    fetch_allowlisted_source,
    ingest_table,
    reproduce_data_entry,
    verify_data_sources,
    verify_github_commit_reachable,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PMCID = "PMC9999337"
OWNER = "example-lab"
REPO = "hydra-test"
SHA_MAIN = "1111111111111111111111111111111111111111"
SHA_ANCESTOR = "2222222222222222222222222222222222222222"
SHA_FEATURE = "3333333333333333333333333333333333333333"
SHA_TAG = "4444444444444444444444444444444444444444"
SHA_FORK = "5555555555555555555555555555555555555555"
SHA_ORPHAN = "6666666666666666666666666666666666666666"
SHA_MISSING = "7777777777777777777777777777777777777777"
SHA_TREE = "8888888888888888888888888888888888888888"

SYNTHETIC_FEATURE_MAP = {
    "GENE1": "MGI:0000001",
}


def _nb_bytes() -> bytes:
    nb = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "code",
                "source": 'tbl = {"gene": ["GENE1"], "log2FoldChange": [1.42], "lfcSE": [0.21], "pvalue": [1.2e-11], "padj": [4.5e-8]}',
                "outputs": [],
                "metadata": {},
                "execution_count": None,
            }
        ],
    }
    return json.dumps(nb).encode("utf-8")


def _epmc_xml_citing(repo_slug: str = f"{OWNER}/{REPO}") -> bytes:
    return (
        f'<?xml version="1.0"?><article xmlns:xlink="http://www.w3.org/1999/xlink">'
        f'<front><article-meta><article-id pub-id-type="pmcid">{PMCID}</article-id>'
        f"</article-meta></front><body><p>"
        f'<ext-link ext-link-type="uri" xlink:href="https://github.com/{repo_slug}">'
        f"https://github.com/{repo_slug}</ext-link></p></body></article>"
    ).encode("utf-8")


def _build_entry(tmp_path: Path, sha: str, *, owner: str = OWNER, repo: str = REPO) -> tuple[Path, dict[str, Any], Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    nb_path = tmp_path / "stat_testing.ipynb"
    nb_bytes = _nb_bytes()
    nb_path.write_bytes(nb_bytes)
    uri = f"https://raw.githubusercontent.com/{owner}/{repo}/{sha}/stat_testing.ipynb"
    spec = {
        "table_id": "NB_Table1",
        "context_id": "CTX_DEMO",
        "experiment_id": "EXP_DEMO_01",
        "taxon": "NCBITaxon:10090",
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": "paper_named_repository",
            "repository": "GitHub",
            "accession": f"{owner}/{repo}",
            "source_uri": uri,
            "listed_in_section": "Data Availability",
            "sheet": "cell=0;var=tbl",
            "encoding": "utf-8",
            "decimal_separator": ".",
        },
        "columns": {
            "feature": "gene",
            "effect_metric": "log2FC",
            "effect_value": "log2FoldChange",
            "se": "lfcSE",
            "p_value": "pvalue",
            "p_adjust": "padj",
        },
        "row_filters": {
            "drop_blank_feature": True,
            "duplicate_feature_policy": "error",
        },
        "low_mapping_reason": None,
    }
    tbl = ingest_table(spec, nb_path, feature_map=SYNTHETIC_FEATURE_MAP)
    pdir = tmp_path / PMCID
    pdir.mkdir(parents=True, exist_ok=True)
    doc = build_data_doc([tbl], paper_id=PMCID, contributor="alice-contrib", contributor_id=1001)
    write_data_entry(pdir, doc["tables"], paper_id=PMCID, contributor="alice-contrib", contributor_id=1001)
    return pdir, doc, nb_path


class _MockResponse:
    def __init__(self, body: bytes) -> None:
        self._stream = io.BytesIO(body)

    def read(self, n: int = -1) -> bytes:
        return self._stream.read(n)

    def read1(self, n: int = -1) -> bytes:
        return self._stream.read1(n)

    def __enter__(self) -> "_MockResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _json_resp(payload: Any, headers: dict[str, str] | None = None) -> _MockResponse:
    resp = _MockResponse(json.dumps(payload).encode("utf-8"))
    resp.headers = headers or {}  # type: ignore[attr-defined]
    return resp


def _http_error(url: str, code: int, body: bytes = b"{}", headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url,
        code,
        f"HTTP {code}",
        headers or {},  # type: ignore[arg-type]
        io.BytesIO(body),
    )


def _install_mock_opener(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> list[tuple[str, dict[str, str]]]:
    """Patch `urllib.request.build_opener` under `no_network` and record `(url, headers)`."""
    calls: list[tuple[str, dict[str, str]]] = []

    class _FakeOpener:
        def __init__(self, handlers: tuple[Any, ...]) -> None:
            self.handlers = handlers

        def open(self, req: urllib.request.Request, timeout: float | None = None) -> Any:
            calls.append((req.full_url, {k.lower(): v for k, v in req.header_items()}))
            return handler(req.full_url, self.handlers, timeout)

    def _build_opener(*handlers: Any) -> _FakeOpener:
        return _FakeOpener(handlers)

    monkeypatch.setattr(urllib.request, "build_opener", _build_opener)
    return calls


# ---------------------------------------------------------------------------
# 1. Offline / --no-fetch semantics
# ---------------------------------------------------------------------------


def test_offline_check_and_reproduce_skip_github_api_under_no_network(
    tmp_path: Path, no_network: None
) -> None:
    pdir, _, nb_path = _build_entry(tmp_path, SHA_FORK)
    chk = check_data_entry(pdir, repo_root=REPO_ROOT, verify_sources=False)
    assert chk["passed"], chk["errors"]
    assert chk["sources_checked"] is False

    receipt, _ = reproduce_data_entry(
        pdir,
        contributor="bob-repro",
        contributor_id=2002,
        table_files={"NB_Table1": nb_path},
        feature_map=SYNTHETIC_FEATURE_MAP,
        repo_root=REPO_ROOT,
        fetch_remote=False,
    )
    assert receipt["tables"][0]["status"] == "match"


# ---------------------------------------------------------------------------
# 2. Reachable commits pass (default branch head/ancestor, feature branch, tag)
# ---------------------------------------------------------------------------


def test_reachable_on_default_branch_head_and_ancestor(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _handle(url: str, handlers: tuple[Any, ...], _timeout: float | None) -> Any:
        if url.startswith("https://api.github.com/"):
            assert any(isinstance(h, data_tables._NoRedirect) for h in handlers)
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/compare/refs%2Fheads%2Fmain...{SHA_MAIN}":
            return _json_resp({"status": "identical", "ahead_by": 0, "behind_by": 0})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/compare/refs%2Fheads%2Fmain...{SHA_ANCESTOR}":
            return _json_resp({"status": "behind", "ahead_by": 0, "behind_by": 5})
        if url == f"https://raw.githubusercontent.com/{OWNER}/{REPO}/{SHA_ANCESTOR}/stat_testing.ipynb":
            return _MockResponse(_nb_bytes())
        raise AssertionError(f"Unexpected URL: {url}")

    calls = _install_mock_opener(monkeypatch, _handle)

    pdir_head, _, _ = _build_entry(tmp_path / "head", SHA_MAIN)
    chk_head = check_data_entry(
        pdir_head, repo_root=REPO_ROOT, verify_sources=True, source_fetcher=lambda _: _epmc_xml_citing()
    )
    assert chk_head["passed"], chk_head["errors"]
    assert all(hdrs.get("user-agent") == USER_AGENT for _, hdrs in calls)

    pdir_anc, _, _ = _build_entry(tmp_path / "anc", SHA_ANCESTOR)
    chk_anc = check_data_entry(
        pdir_anc, repo_root=REPO_ROOT, verify_sources=True, source_fetcher=lambda _: _epmc_xml_citing()
    )
    assert chk_anc["passed"], chk_anc["errors"]

    fetched = fetch_allowlisted_source(
        f"https://raw.githubusercontent.com/{OWNER}/{REPO}/{SHA_ANCESTOR}/stat_testing.ipynb",
        "paper_named_repository",
        "GitHub",
        accession=f"{OWNER}/{REPO}",
    )
    assert fetched == _nb_bytes()


def test_reachable_on_feature_branch_head_or_ancestor_and_tag(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha_feat_tip = "9999999999999999999999999999999999999999"
    sha_tag_tip = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    def _handle(url: str, _handlers: tuple[Any, ...], _timeout: float | None) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if url.startswith(f"https://api.github.com/repos/{OWNER}/{REPO}/compare/refs%2Fheads%2Fmain..."):
            return _json_resp({"status": "diverged", "ahead_by": 2, "behind_by": 3})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_FEATURE}":
            return _json_resp({"sha": SHA_FEATURE})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_TAG}":
            return _json_resp({"sha": SHA_TAG})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/branches?per_page=100&page=1":
            return _json_resp([
                {"name": "main", "commit": {"sha": SHA_MAIN}},
                {"name": "release/v2.0", "commit": {"sha": sha_feat_tip}},
            ])
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/tags?per_page=100&page=1":
            return _json_resp([
                {"name": "v1.0.0", "commit": {"sha": sha_tag_tip}},
            ])
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/compare/refs%2Fheads%2Frelease%2Fv2.0...{SHA_FEATURE}":
            return _json_resp({"status": "behind", "ahead_by": 0, "behind_by": 2})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/compare/refs%2Fheads%2Frelease%2Fv2.0...{SHA_TAG}":
            return _json_resp({"status": "diverged", "ahead_by": 1, "behind_by": 1})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/compare/refs%2Ftags%2Fv1.0.0...{SHA_TAG}":
            return _json_resp({"status": "behind", "ahead_by": 0, "behind_by": 3})
        raise AssertionError(f"Unexpected URL: {url}")

    _install_mock_opener(monkeypatch, _handle)

    # Historical commit on feature branch with slash in name
    _, doc_feat, _ = _build_entry(tmp_path / "feat", SHA_FEATURE)
    res_feat = verify_data_sources(doc_feat, source_fetcher=lambda _: _epmc_xml_citing())
    assert res_feat["passed"], res_feat["errors"]

    # Historical commit behind a tag
    _, doc_tag, _ = _build_entry(tmp_path / "tag", SHA_TAG)
    res_tag = verify_data_sources(doc_tag, source_fetcher=lambda _: _epmc_xml_citing())
    assert res_tag["passed"], res_tag["errors"]


def test_direct_branch_head_and_tag_tip_match_and_pagination_with_case_normalization(
    no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    page1_branches = [
        {"name": f"b{i}", "commit": {"sha": f"{i:040x}"}} for i in range(1, 101)
    ]

    def _handle(url: str, _handlers: tuple[Any, ...], _timeout: float | None) -> Any:
        if url == f"https://api.github.com/repos/Example-Lab/Hydra-Test":
            return _json_resp({"full_name": "example-lab/hydra-test", "default_branch": "main"})
        if url.startswith("https://api.github.com/repos/Example-Lab/Hydra-Test/compare/refs%2Fheads%2Fmain..."):
            raise _http_error(url, 404)
        if url == f"https://api.github.com/repos/Example-Lab/Hydra-Test/commits/{SHA_FEATURE}":
            return _json_resp({"sha": SHA_FEATURE})
        if url == f"https://api.github.com/repos/Example-Lab/Hydra-Test/commits/{SHA_TAG}":
            return _json_resp({"sha": SHA_TAG})
        if url == "https://api.github.com/repos/Example-Lab/Hydra-Test/branches?per_page=100&page=1":
            return _json_resp(page1_branches)
        if url == "https://api.github.com/repos/Example-Lab/Hydra-Test/branches?per_page=100&page=2":
            return _json_resp([{"name": "gh-pages", "commit": {"sha": SHA_FEATURE}}])
        if url == "https://api.github.com/repos/Example-Lab/Hydra-Test/tags?per_page=100&page=1":
            return _json_resp([{"name": "v2.0", "commit": {"sha": SHA_TAG}}])
        raise AssertionError(f"Unexpected URL: {url}")

    _install_mock_opener(monkeypatch, _handle)

    # Uppercase SHA on page 2 of branches matches tip without extra compare call
    verify_github_commit_reachable("Example-Lab", "Hydra-Test", SHA_FEATURE.upper())
    # Tag tip match without extra compare call
    verify_github_commit_reachable("Example-Lab", "Hydra-Test", SHA_TAG)


def test_verify_data_sources_deduplicates_identical_github_commits(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _handle(url: str, _handlers: tuple[Any, ...], _timeout: float | None) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/compare/refs%2Fheads%2Fmain...{SHA_MAIN}":
            return _json_resp({"status": "identical", "ahead_by": 0, "behind_by": 0})
        raise AssertionError(f"Unexpected URL: {url}")

    calls = _install_mock_opener(monkeypatch, _handle)
    _, doc, _ = _build_entry(tmp_path, SHA_MAIN)
    tbl2 = dict(doc["tables"][0], table_id="NB_Table2")
    doc["tables"].append(tbl2)

    res = verify_data_sources(doc, source_fetcher=lambda _: _epmc_xml_citing())
    assert res["passed"], res["errors"]
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# 3. Fork-only, orphan, missing, non-commit, redirect, and API errors fail loudly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "sha", "compare_mode"),
    [
        ("fork_ahead", SHA_FORK, "ahead"),
        ("fork_diverged", SHA_FORK, "diverged"),
        ("orphan_commit", SHA_ORPHAN, "404"),
    ],
)
def test_fork_only_and_orphan_commits_fail_loudly_even_when_commits_endpoint_returns_200(
    tmp_path: Path,
    no_network: None,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    sha: str,
    compare_mode: str,
) -> None:
    def _handle(url: str, _handlers: tuple[Any, ...], _timeout: float | None) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/compare/refs%2Fheads%2Fmain...{sha}":
            if compare_mode == "ahead":
                return _json_resp({"status": "ahead", "ahead_by": 3, "behind_by": 0})
            if compare_mode == "diverged":
                return _json_resp({"status": "diverged", "ahead_by": 2, "behind_by": 4})
            raise _http_error(url, 404)
        # GitHub fork networks share objects, so /commits/<fork_sha> returns 200!
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{sha}":
            return _json_resp({"sha": sha})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/branches?per_page=100&page=1":
            return _json_resp([{"name": "main", "commit": {"sha": SHA_MAIN}}])
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/tags?per_page=100&page=1":
            return _json_resp([])
        if url.startswith("https://raw.githubusercontent.com/"):
            raise AssertionError("Must not download raw file after commit reachability fails")
        raise AssertionError(f"Unexpected URL for {label}: {url}")

    _install_mock_opener(monkeypatch, _handle)
    pdir, doc, _ = _build_entry(tmp_path, sha)

    chk = check_data_entry(
        pdir, repo_root=REPO_ROOT, verify_sources=True, source_fetcher=lambda _: _epmc_xml_citing()
    )
    assert not chk["passed"]
    assert chk["not_checked"] is False
    assert any("not reachable from any branch or tag" in e for e in chk["errors"])

    res = verify_data_sources(doc, source_fetcher=lambda _: _epmc_xml_citing())
    assert not res["passed"]
    assert res["table_results"][0]["status"] == "failed"

    with pytest.raises(DataTableError, match="not reachable from any branch or tag"):
        fetch_allowlisted_source(
            f"https://raw.githubusercontent.com/{OWNER}/{REPO}/{sha}/stat_testing.ipynb",
            "paper_named_repository",
            "GitHub",
            accession=f"{OWNER}/{REPO}",
        )

    receipt, _ = reproduce_data_entry(
        pdir,
        contributor="bob-repro",
        contributor_id=2002,
        fetch_remote=True,
        feature_map=SYNTHETIC_FEATURE_MAP,
        repo_root=REPO_ROOT,
        write_receipt=False,
    )
    assert receipt["tables"][0]["status"] == "upstream_file_unavailable"
    assert "not reachable" in receipt["tables"][0]["fetch_error"]


def test_missing_commit_non_commit_and_missing_repo_fail_loudly(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _handle(url: str, _handlers: tuple[Any, ...], _timeout: float | None) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/missing-repo":
            raise _http_error(url, 404)
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if url.startswith(f"https://api.github.com/repos/{OWNER}/{REPO}/compare/"):
            raise _http_error(url, 404)
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_MISSING}":
            raise _http_error(url, 404)
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_TREE}":
            raise _http_error(url, 422)
        raise AssertionError(f"Unexpected URL: {url}")

    _install_mock_opener(monkeypatch, _handle)

    with pytest.raises(DataTableError, match="HTTP 404"):
        verify_github_commit_reachable(OWNER, "missing-repo", SHA_MAIN)

    with pytest.raises(DataTableError, match="HTTP 404"):
        verify_github_commit_reachable(OWNER, REPO, SHA_MISSING)

    with pytest.raises(DataTableError, match="HTTP 422"):
        verify_github_commit_reachable(OWNER, REPO, SHA_TREE)

    _, doc_tree, _ = _build_entry(tmp_path, SHA_TREE)
    res = verify_data_sources(doc_tree, source_fetcher=lambda _: _epmc_xml_citing())
    assert res["passed"] is False and res["not_checked"] is False
    assert any("422" in e for e in res["errors"])


def test_api_errors_and_malformed_payloads_fail_loudly(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, doc, _ = _build_entry(tmp_path, SHA_MAIN)

    # 1. Transient 503 / 429 / 403 rate limit / network error / bad JSON -> SourceVerificationUnavailable & not_checked=True
    for exc_or_resp in (
        lambda u: _http_error(u, 503),
        lambda u: _http_error(u, 429),
        lambda u: _http_error(u, 403, b'{"message": "API rate limit exceeded"}', {"X-RateLimit-Remaining": "0"}),
        lambda _u: (_ for _ in ()).throw(urllib.error.URLError("dns failure")),
        lambda _u: (_ for _ in ()).throw(TimeoutError("timed out")),
        lambda _u: (_ for _ in ()).throw(http.client.RemoteDisconnected("closed")),
        lambda _u: _MockResponse(b"not-json{"),
    ):
        def _handle_transient(url: str, _h: Any, _t: Any, _fn: Any = exc_or_resp) -> Any:
            val = _fn(url)
            if isinstance(val, Exception):
                raise val
            return val

        _install_mock_opener(monkeypatch, _handle_transient)
        with pytest.raises(SourceVerificationUnavailable):
            verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)

        res = verify_data_sources(doc, source_fetcher=lambda _: _epmc_xml_citing())
        assert res["passed"] is False
        assert res["not_checked"] is True
        assert res["reason"]

    # 2. Non-rate-limit 403, unexpected 301 redirect, renamed full_name, malformed compare status -> permanent DataTableError
    def _handle_403(url: str, _h: Any, _t: Any) -> Any:
        raise _http_error(url, 403, b'{"message": "Repository access blocked"}')

    _install_mock_opener(monkeypatch, _handle_403)
    res_403 = verify_data_sources(doc, source_fetcher=lambda _: _epmc_xml_citing())
    assert res_403["passed"] is False and res_403["not_checked"] is False
    assert any("HTTP 403" in e for e in res_403["errors"])

    def _handle_301(url: str, _h: Any, _t: Any) -> Any:
        raise _http_error(url, 301, headers={"Location": "https://api.github.com/repos/evil/repo"})

    _install_mock_opener(monkeypatch, _handle_301)
    with pytest.raises(DataTableError, match="unexpected redirect HTTP 301"):
        verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)

    def _handle_renamed(_url: str, _h: Any, _t: Any) -> Any:
        return _json_resp({"full_name": "attacker/other", "default_branch": "main"})

    _install_mock_opener(monkeypatch, _handle_renamed)
    with pytest.raises(DataTableError, match="resolved to"):
        verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)

    for bad_cmp in (
        {"status": "behind", "ahead_by": 1, "behind_by": 2},
        {"status": "identical", "ahead_by": 0, "behind_by": 1},
        {"status": "mystery", "ahead_by": 0, "behind_by": 0},
        {"status": "identical", "ahead_by": True, "behind_by": 0},
    ):
        def _handle_bad_cmp(url: str, _h: Any, _t: Any, _cmp: dict[str, Any] = bad_cmp) -> Any:
            if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
                return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
            if "/compare/" in url:
                return _json_resp(_cmp)
            if "/commits/" in url:
                return _json_resp({"sha": SHA_MAIN})
            if "/branches" in url:
                return _json_resp([])
            if "/tags" in url:
                return _json_resp([])
            raise AssertionError(url)

        _install_mock_opener(monkeypatch, _handle_bad_cmp)
        res_bad = verify_data_sources(doc, source_fetcher=lambda _: _epmc_xml_citing())
        assert res_bad["passed"] is False and res_bad["not_checked"] is False


def test_permanent_table_error_not_masked_by_transient_github_error(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _handle(url: str, _h: Any, _t: Any) -> Any:
        raise _http_error(url, 503)

    _install_mock_opener(monkeypatch, _handle)
    _, doc, _ = _build_entry(tmp_path, SHA_MAIN)
    doc["tables"].insert(
        0,
        {
            "table_id": "Supp_Bad",
            "source": {"kind": "pmc_supplement", "supplement_filename": "missing.tsv"},
        },
    )
    res = verify_data_sources(doc, source_fetcher=lambda _: _epmc_xml_citing())
    assert res["passed"] is False
    assert res["not_checked"] is False
    assert any("Supp_Bad" in e for e in res["errors"])


def test_github_token_header_and_validation(
    no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _handle(url: str, _h: Any, _t: Any) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        return _json_resp({"status": "identical", "ahead_by": 0, "behind_by": 0})

    calls = _install_mock_opener(monkeypatch, _handle)
    monkeypatch.delenv("A4B_GITHUB_READ_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_READ_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)
    assert calls and all("authorization" not in hdrs for _, hdrs in calls)

    calls.clear()
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_testtoken123")
    verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)
    assert all(hdrs.get("authorization") == "Bearer ghp_testtoken123" for _, hdrs in calls)

    calls.clear()
    monkeypatch.setenv("A4B_GITHUB_READ_TOKEN", "ghs_readonly_gate_tok")
    verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)
    assert all(hdrs.get("authorization") == "Bearer ghs_readonly_gate_tok" for _, hdrs in calls)

    monkeypatch.setenv("A4B_GITHUB_READ_TOKEN", "bad token with space")
    with pytest.raises(GitHubAuthError, match="malformed"):
        verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)


# ---------------------------------------------------------------------------
# 4. KAN-354 hardening (N1-N8) and mutant-killing invariants
# ---------------------------------------------------------------------------


def test_n2_verify_data_sources_caches_failed_and_unavailable_github_shas(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _handle_fork(url: str, _h: Any, _t: Any) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if "/compare/" in url:
            return _json_resp({"status": "diverged", "ahead_by": 1, "behind_by": 1})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_FORK}":
            return _json_resp({"sha": SHA_FORK})
        if "/branches?" in url:
            return _json_resp([{"name": "main", "commit": {"sha": SHA_MAIN}}, {"name": "dev", "commit": {"sha": SHA_FEATURE}}])
        if "/tags?" in url:
            return _json_resp([{"name": "v1", "commit": {"sha": SHA_TAG}}])
        raise AssertionError(url)

    calls_fork = _install_mock_opener(monkeypatch, _handle_fork)
    _, doc, _ = _build_entry(tmp_path / "fork", SHA_FORK)
    doc["tables"] = [dict(doc["tables"][0], table_id=f"NB_Table{i}") for i in range(1, 11)]

    res_fork = verify_data_sources(doc, source_fetcher=lambda _: _epmc_xml_citing())
    assert res_fork["passed"] is False and res_fork["not_checked"] is False
    assert len(res_fork["errors"]) == 10
    assert len(res_fork["table_results"]) == 10
    assert all(r["status"] == "failed" for r in res_fork["table_results"])
    # 1 repo + 1 default compare + 1 commit + 1 branches + 1 tags + 2 ref compares = 7 calls total across 10 tables
    assert len(calls_fork) == 7

    calls_unavail = _install_mock_opener(monkeypatch, lambda u, _h, _t: (_ for _ in ()).throw(_http_error(u, 503)))
    res_unavail = verify_data_sources(doc, source_fetcher=lambda _: _epmc_xml_citing())
    assert res_unavail["passed"] is False and res_unavail["not_checked"] is True
    assert len(res_unavail["table_results"]) == 10
    assert all(r["status"] == "not_checked" for r in res_unavail["table_results"])
    assert len(calls_unavail) == 1


def test_n3_oversized_default_compare_falls_through_to_branch_tag_scan_and_non_compare_still_caps(
    no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert MAX_GITHUB_API_BYTES == 4 * 1024 * 1024
    oversized_pad = b"x" * (5 * 1024 * 1024)
    big_compare = (
        b'{"status": "diverged", "ahead_by": 400, "behind_by": 9000, "files": "'
        + oversized_pad
        + b'"}'
    )

    def _handle_big_compare(url: str, _h: Any, _t: Any) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/compare/refs%2Fheads%2Fmain...{SHA_FEATURE}":
            return _MockResponse(big_compare)
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_FEATURE}":
            return _json_resp({"sha": SHA_FEATURE})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/branches?per_page=100&page=1":
            return _json_resp([{"name": "main", "commit": {"sha": SHA_MAIN}}, {"name": "release-2", "commit": {"sha": SHA_FEATURE}}])
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/tags?per_page=100&page=1":
            return _json_resp([])
        raise AssertionError(url)

    _install_mock_opener(monkeypatch, _handle_big_compare)
    verify_github_commit_reachable(OWNER, REPO, SHA_FEATURE)

    # Non-compare API endpoints must still enforce MAX_GITHUB_API_BYTES (kills h08)
    big_repo_doc = b'{"full_name": "' + f"{OWNER}/{REPO}".encode() + b'", "pad": "' + oversized_pad + b'"}'
    _install_mock_opener(monkeypatch, lambda _u, _h, _t: _MockResponse(big_repo_doc))
    with pytest.raises(HostileInputError, match="hard cap"):
        verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)


def test_n4_scan_cap_refuses_within_unauthenticated_budget_and_zero_ratelimit_halts(
    no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert 3 + 2 * MAX_GITHUB_REF_PAGES + MAX_GITHUB_COMPARE_CALLS < 60
    branches_100 = [{"name": f"b{i}", "commit": {"sha": f"{i + 0x100:040x}"}} for i in range(100)]
    call_count = 0

    def _handle_60_budget(url: str, _h: Any, _t: Any) -> Any:
        nonlocal call_count
        call_count += 1
        if call_count > 60:
            raise _http_error(url, 403, b'{"message": "API rate limit exceeded"}', {"X-RateLimit-Remaining": "0"})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if "/compare/" in url:
            return _json_resp({"status": "diverged", "ahead_by": 1, "behind_by": 1})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_FORK}":
            return _json_resp({"sha": SHA_FORK})
        if "/branches?" in url:
            return _json_resp(branches_100 if url.endswith("&page=1") else [])
        if "/tags?" in url:
            return _json_resp([])
        raise AssertionError(url)

    _install_mock_opener(monkeypatch, _handle_60_budget)
    with pytest.raises(DataTableError, match=f"exceeded {MAX_GITHUB_COMPARE_CALLS}") as exc_info:
        verify_github_commit_reachable(OWNER, REPO, SHA_FORK)
    assert not isinstance(exc_info.value, SourceVerificationUnavailable)
    assert call_count <= 60

    # When X-RateLimit-Remaining: 0 arrives on a 200 response, stop before wasting more calls
    def _handle_zero_remaining(url: str, _h: Any, _t: Any) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"}, {"X-RateLimit-Remaining": "0"})
        raise AssertionError(f"Should not request {url} after X-RateLimit-Remaining: 0")

    _install_mock_opener(monkeypatch, _handle_zero_remaining)
    with pytest.raises(SourceVerificationUnavailable, match="X-RateLimit-Remaining: 0"):
        verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)


def test_n5_http_401_and_malformed_token_surface_as_loud_operator_errors(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from a4b._cli.data_tables import _run_check_data
    import argparse

    sentinel_tok = "tok-sentinel-never-leak"
    monkeypatch.setenv("A4B_GITHUB_READ_TOKEN", sentinel_tok)
    _install_mock_opener(monkeypatch, lambda u, _h, _t: (_ for _ in ()).throw(_http_error(u, 401, b'{"message": "Bad credentials"}')))

    with pytest.raises(GitHubAuthError, match="token") as exc_info:
        verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)
    assert sentinel_tok not in str(exc_info.value)

    pdir, doc, _ = _build_entry(tmp_path, SHA_MAIN)
    with pytest.raises(GitHubAuthError):
        verify_data_sources(doc, source_fetcher=lambda _: _epmc_xml_citing())
    with pytest.raises(GitHubAuthError):
        check_data_entry(pdir, repo_root=REPO_ROOT, verify_sources=True, source_fetcher=lambda _: _epmc_xml_citing())
    with pytest.raises(GitHubAuthError):
        reproduce_data_entry(
            pdir,
            contributor="bob-repro",
            contributor_id=2002,
            fetch_remote=True,
            feature_map=SYNTHETIC_FEATURE_MAP,
            repo_root=REPO_ROOT,
            write_receipt=False,
        )

    monkeypatch.setattr("a4b.data_tables.verify_data_sources", lambda *a, **kw: (_ for _ in ()).throw(GitHubAuthError("Bad credentials token")))
    rc = _run_check_data(argparse.Namespace(paper_dir=str(pdir), verify_sources=True, table_id=None, json=True))
    assert rc == 3


def test_n6_missing_or_blank_full_name_refused_and_n8_301_message_explains_accession(
    no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad_repo_doc in (
        {"default_branch": "main"},
        {"full_name": None, "default_branch": "main"},
        {"full_name": "   ", "default_branch": "main"},
        {"full_name": 123, "default_branch": "main"},
    ):
        _install_mock_opener(monkeypatch, lambda _u, _h, _t, doc=bad_repo_doc: _json_resp(doc))
        with pytest.raises(DataTableError, match="resolved to"):
            verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)

    _install_mock_opener(
        monkeypatch,
        lambda u, _h, _t: (_ for _ in ()).throw(_http_error(u, 301, headers={"Location": "https://api.github.com/repositories/1"})),
    )
    with pytest.raises(DataTableError, match="unexpected redirect HTTP 301") as exc_info:
        verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)
    msg = str(exc_info.value)
    assert "renamed" in msg.lower() and "source.accession" in msg


def test_n7_kill_remaining_kan337_mutants(
    no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. c06: unknown compare status fails immediately before /commits
    def _handle_unknown_status(url: str, _h: Any, _t: Any) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if "/compare/" in url:
            return _json_resp({"status": "mystery", "ahead_by": 0, "behind_by": 0})
        raise AssertionError(f"Should fail on unknown compare status before {url}")

    _install_mock_opener(monkeypatch, _handle_unknown_status)
    with pytest.raises(DataTableError, match="unknown status"):
        verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)

    # 2. s01 & s02: truncated branch/tag listing fails even when compare_calls < MAX_GITHUB_COMPARE_CALLS
    for trunc_kind in ("branches", "tags"):
        def _handle_truncated(url: str, _h: Any, _t: Any, kind: str = trunc_kind) -> Any:
            if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
                return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
            if "/compare/" in url:
                return _json_resp({"status": "diverged", "ahead_by": 1, "behind_by": 1})
            if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_FORK}":
                return _json_resp({"sha": SHA_FORK})
            if f"/{kind}?" in url:
                return _json_resp([{"name": f"ref-{i}", "commit": {"sha": SHA_MAIN}} for i in range(100)])
            if "/branches?" in url or "/tags?" in url:
                return _json_resp([])
            raise AssertionError(url)

        _install_mock_opener(monkeypatch, _handle_truncated)
        with pytest.raises(DataTableError, match=f"not reachable within first {MAX_GITHUB_REF_PAGES * 100}"):
            verify_github_commit_reachable(OWNER, REPO, SHA_FORK)

    # 3. s03: compare cap exceeded refuses even with non-truncated single-page branch list
    cap_plus_one = [{"name": f"b{i}", "commit": {"sha": f"{i + 0x100:040x}"}} for i in range(MAX_GITHUB_COMPARE_CALLS + 1)]

    def _handle_compare_cap(url: str, _h: Any, _t: Any) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if "/compare/" in url:
            return _json_resp({"status": "diverged", "ahead_by": 1, "behind_by": 1})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_FORK}":
            return _json_resp({"sha": SHA_FORK})
        if "/branches?" in url:
            return _json_resp(cap_plus_one)
        if "/tags?" in url:
            return _json_resp([])
        raise AssertionError(url)

    _install_mock_opener(monkeypatch, _handle_compare_cap)
    with pytest.raises(DataTableError, match=f"exceeded {MAX_GITHUB_COMPARE_CALLS}"):
        verify_github_commit_reachable(OWNER, REPO, SHA_FORK)

    # 4. s08: /commits/{sha} returning a mismatched SHA must fail even if branches list mentions sha
    def _handle_commit_mismatch(url: str, _h: Any, _t: Any) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if "/compare/" in url:
            return _json_resp({"status": "diverged", "ahead_by": 1, "behind_by": 1})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_FEATURE}":
            return _json_resp({"sha": SHA_MAIN})
        if "/branches?" in url:
            return _json_resp([{"name": "dev", "commit": {"sha": SHA_FEATURE}}])
        if "/tags?" in url:
            return _json_resp([])
        raise AssertionError(url)

    _install_mock_opener(monkeypatch, _handle_commit_mismatch)
    with pytest.raises(DataTableError, match="not found in"):
        verify_github_commit_reachable(OWNER, REPO, SHA_FEATURE)

    # 5. s10: ref entry with non-40-hex commit SHA fails loudly
    def _handle_bad_ref_sha(url: str, _h: Any, _t: Any) -> Any:
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
            return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
        if "/compare/" in url:
            return _json_resp({"status": "diverged", "ahead_by": 1, "behind_by": 1})
        if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_FORK}":
            return _json_resp({"sha": SHA_FORK})
        if "/branches?" in url:
            return _json_resp([{"name": "bad", "commit": {"sha": "not-a-40-hex-sha"}}])
        raise AssertionError(url)

    _install_mock_opener(monkeypatch, _handle_bad_ref_sha)
    with pytest.raises(DataTableError, match="malformed commit SHA"):
        verify_github_commit_reachable(OWNER, REPO, SHA_FORK)

    # 6. h04: 403 with Retry-After header (no X-RateLimit-Remaining and no "rate limit" body) is transient
    _install_mock_opener(
        monkeypatch,
        lambda u, _h, _t: (_ for _ in ()).throw(_http_error(u, 403, b'{"message": "secondary limit"}', {"Retry-After": "60"})),
    )
    with pytest.raises(SourceVerificationUnavailable, match="rate limit"):
        verify_github_commit_reachable(OWNER, REPO, SHA_MAIN)

    # 7. h07: _github_api_get_json refuses non-api.github.com URLs without opening socket
    calls_prefix = _install_mock_opener(monkeypatch, lambda u, _h, _t: (_ for _ in ()).throw(AssertionError(u)))
    with pytest.raises(SourcePolicyError, match="Refusing non-GitHub-API URL"):
        data_tables._github_api_get_json("https://evil.example/repos/x/y", deadline=time.monotonic() + 5.0)
    assert calls_prefix == []

    # 8. v01, v02, v03: invalid owner/repo/dotdot/SHA fail before any HTTP request
    calls_val = _install_mock_opener(monkeypatch, lambda u, _h, _t: (_ for _ in ()).throw(AssertionError(u)))
    for bad_owner, bad_repo, bad_sha, match_pat in (
        ("a/../b", REPO, SHA_MAIN, "Invalid GitHub owner/repo"),
        (OWNER, "x?y=1", SHA_MAIN, "Invalid GitHub owner/repo"),
        ("..", REPO, SHA_MAIN, "Invalid GitHub owner/repo"),
        (OWNER, ".", SHA_MAIN, "Invalid GitHub owner/repo"),
        (OWNER, REPO, "1234567", "40 hex characters"),
        (OWNER, REPO, "z" * 40, "40 hex characters"),
    ):
        with pytest.raises(SourcePolicyError, match=match_pat):
            verify_github_commit_reachable(bad_owner, bad_repo, bad_sha)
    assert calls_val == []

    # 9. w04: redirect from reachable raw.githubusercontent.com commit to fork commit re-verifies and refuses
    raw_main = f"https://raw.githubusercontent.com/{OWNER}/{REPO}/{SHA_MAIN}/t.tsv"
    raw_fork = f"https://raw.githubusercontent.com/{OWNER}/{REPO}/{SHA_FORK}/t.tsv"

    class _RedirectFakeOpener:
        def __init__(self, handlers: tuple[Any, ...]) -> None:
            self.handlers = handlers

        def open(self, req: urllib.request.Request, timeout: float | None = None) -> Any:
            url = req.full_url
            if url == raw_main:
                redir_handler = next(h for h in self.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
                next_req = redir_handler.redirect_request(req, None, 302, "Found", {}, raw_fork)  # type: ignore[arg-type]
                raise AssertionError(f"redirect_request unexpectedly allowed {next_req}")
            if url == f"https://api.github.com/repos/{OWNER}/{REPO}":
                return _json_resp({"full_name": f"{OWNER}/{REPO}", "default_branch": "main"})
            if url == f"https://api.github.com/repos/{OWNER}/{REPO}/compare/refs%2Fheads%2Fmain...{SHA_MAIN}":
                return _json_resp({"status": "identical", "ahead_by": 0, "behind_by": 0})
            if url == f"https://api.github.com/repos/{OWNER}/{REPO}/compare/refs%2Fheads%2Fmain...{SHA_FORK}":
                return _json_resp({"status": "ahead", "ahead_by": 1, "behind_by": 0})
            if url == f"https://api.github.com/repos/{OWNER}/{REPO}/commits/{SHA_FORK}":
                return _json_resp({"sha": SHA_FORK})
            if "/branches?" in url:
                return _json_resp([{"name": "main", "commit": {"sha": SHA_MAIN}}])
            if "/tags?" in url:
                return _json_resp([])
            raise AssertionError(url)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: _RedirectFakeOpener(h))
    with pytest.raises(DataTableError, match="not reachable from any branch or tag"):
        fetch_allowlisted_source(
            raw_main,
            "paper_named_repository",
            "GitHub",
            accession=f"{OWNER}/{REPO}",
        )


def test_n1_and_n5_paper_gate_stage_env_workflow_and_operator_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import ci_paper_gate as gate
    from _paper_gate import check as gate_check

    # Workflow wiring: gate.check passes A4B_GITHUB_READ_TOKEN=${{ github.token }} under read-only job permissions
    wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "paper_gate.yml").read_text(encoding="utf-8"))
    gate_job = wf["jobs"]["gate"]
    assert all(v == "read" for v in gate_job["permissions"].values())
    check_step = next(s for s in gate_job["steps"] if s.get("id") == "check")
    assert check_step["env"]["A4B_GITHUB_READ_TOKEN"] == "${{ github.token }}"

    # _stage_env propagates dedicated read token var when enabled, never GITHUB_TOKEN/GH_TOKEN
    monkeypatch.setenv("GITHUB_TOKEN", "parent-tok")
    monkeypatch.delenv("A4B_GITHUB_READ_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_READ_TOKEN", raising=False)
    env_with_tok = gate_check._stage_env(REPO_ROOT)
    assert env_with_tok["A4B_GITHUB_READ_TOKEN"] == "parent-tok"
    assert "GITHUB_TOKEN" not in env_with_tok and "GH_TOKEN" not in env_with_tok

    env_no_tok = gate_check._stage_env(REPO_ROOT, include_github_read_token=False)
    assert "A4B_GITHUB_READ_TOKEN" not in env_no_tok
    assert "GITHUB_TOKEN" not in env_no_tok

    # _run_phase1_subprocess_checks passes token ONLY to check-data --verify-sources and raises GateError on operator_error
    seen_envs: list[tuple[str, dict[str, str]]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env_arg = dict(kwargs["env"])
        if "check-data" in cmd:
            seen_envs.append(("check-data", env_arg))
            return subprocess.CompletedProcess(
                cmd, 3, stdout=json.dumps({"operator_error": "GitHub API authentication failed (HTTP 401)"}), stderr=""
            )
        seen_envs.append(("other", env_arg))
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr(gate_check.subprocess, "run", _fake_run)
    pdir = tmp_path / "papers" / PMCID[:7] / PMCID
    pdir.mkdir(parents=True)
    cls = gate.FileClassification(
        kind="data_add",
        pmcid=PMCID,
        shard=PMCID[:7],
        folder=f"papers/{PMCID[:7]}/{PMCID}",
        files_by_name={"data.yaml": {"filename": f"papers/{PMCID[:7]}/{PMCID}/data.yaml"}},
    )
    blobs = {"paper.yaml": b"paper_id: PMC9999337\n", "experiments.yaml": b"experiments: []\n", "claims.yaml": b"claims: []\n", "data.yaml": b"paper_id: PMC9999337\n"}
    with pytest.raises(gate.GateError, match="check-data operator error"):
        gate_check._run_phase1_subprocess_checks(tmp_path, cls, blobs)
    assert len(seen_envs) == 1 and seen_envs[0][0] == "check-data"
    assert seen_envs[0][1]["A4B_GITHUB_READ_TOKEN"] == "parent-tok"
    assert "GITHUB_TOKEN" not in seen_envs[0][1]
