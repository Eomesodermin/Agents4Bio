"""KAN-200: scheduled count of open non-stale draft PRs and homepage rendering."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import socket
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import scripts.count_in_progress_prs as cip  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, stage_synth_kan129_papers, with_synth_ot_registry  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
PAPERS_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan129_papers"
DISEASE = SYNTH_DISEASE
PID = "PMC9900129"
HOSTILE = "<img src=x onerror=alert(1)><script>alert(2)</script>"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def export_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("kan200_export")
    tables_dir = base / "tables"
    views_dir = base / "views"
    papers_root = base / "papers"
    exp_dir = base / "export"

    build_open_targets_tables(OT_FIXTURE, tables_dir)
    compile_edge_views(tables_dir, views_dir, combine=["open_core"])

    stage_synth_kan129_papers(base, licence="CC-BY-4.0")

    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    export_site_data([DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=reg)
    return exp_dir


def test_count_in_progress_filters_stale_drafts_and_non_drafts() -> None:
    now = datetime(2026, 12, 4, 22, 0, 0, tzinfo=timezone.utc)
    pulls = [
        {"number": 1, "state": "open", "draft": True, "updated_at": "2026-12-04T21:30:00Z"},
        {"number": 2, "state": "open", "draft": True, "updated_at": "2026-12-04T16:00:00Z"},  # exact 6h boundary
        {"number": 3, "state": "open", "draft": True, "updated_at": "2026-12-04T15:59:59Z"},  # stale (>6h)
        {"number": 4, "state": "open", "draft": False, "updated_at": "2026-12-04T21:55:00Z"},  # ready PR
        {"number": 5, "state": "closed", "draft": True, "updated_at": "2026-12-04T21:59:00Z"},  # closed ignored
    ]
    drafts, open_prs = cip.count_in_progress_pulls(pulls, stale_draft_hours=6.0, now=now)
    assert drafts == 2
    assert open_prs == 4


def test_fetch_pagination_link_header_fallback_and_empty() -> None:
    now = datetime(2026, 12, 4, 22, 0, 0, tzinfo=timezone.utc)
    seen_urls: list[str] = []
    seen_auth: list[str | None] = []

    def fake_link_fetcher(url: str, headers: dict[str, str], timeout: float):
        seen_urls.append(url)
        seen_auth.append(headers.get("Authorization"))
        if url.endswith("page=1"):
            return (
                [{"state": "open", "draft": True, "updated_at": "2026-12-04T21:00:00Z"}],
                '<https://api.github.com/repos/org/repo/pulls?state=open&per_page=1&page=2>; rel="next"',
            )
        return (
            [{"state": "open", "draft": False, "updated_at": "2026-12-04T21:00:00Z"}],
            '<https://api.github.com/repos/org/repo/pulls?state=open&per_page=1&page=1>; rel="prev"',
        )

    summary = cip.build_in_progress_summary(
        "org/repo",
        token="tok-123",
        per_page=1,
        now=now,
        fetcher=fake_link_fetcher,
    )
    assert len(seen_urls) == 2
    assert seen_auth == ["Bearer tok-123", "Bearer tok-123"]
    assert summary == {
        "status": "ok",
        "repo": "org/repo",
        "in_progress_drafts": 1,
        "open_prs": 2,
        "stale_draft_hours": 6.0,
        "checked_at": "2026-12-04T22:00:00Z",
    }

    # Fallback pagination without Link header + empty list handling
    page_calls: list[str] = []

    def fake_no_link_fetcher(url: str, headers: dict[str, str], timeout: float):
        page_calls.append(url)
        if url.endswith("&page=1"):
            return ([{"state": "open", "draft": True, "updated_at": "2026-12-04T21:45:00Z"}], None)
        if url.endswith("&page=2"):
            return ([], None)
        raise AssertionError(f"unexpected URL {url}")

    summary_p2 = cip.build_in_progress_summary("org/repo", per_page=1, now=now, fetcher=fake_no_link_fetcher)
    assert len(page_calls) == 2
    assert summary_p2["in_progress_drafts"] == 1
    assert summary_p2["open_prs"] == 1

    empty_summary = cip.build_in_progress_summary(
        "org/repo",
        now=now,
        fetcher=lambda _u, _h, _t: ([], None),
    )
    assert empty_summary["in_progress_drafts"] == 0
    assert empty_summary["open_prs"] == 0


def test_count_script_fails_loudly_and_handles_allow_api_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_get(*args: object, **kwargs: object):
        raise cip.GitHubApiError("simulated 503")

    monkeypatch.setattr(cip, "_default_get_json", failing_get)

    out_fail = tmp_path / "fail.json"
    with pytest.raises(cip.GitHubApiError, match="simulated 503"):
        cip.main(["--repo", "Harlan144/Agents4Bio", "--out", str(out_fail)])
    assert not out_fail.exists()

    out_ok = tmp_path / "unavailable.json"
    rc = cip.main(["--repo", "Harlan144/Agents4Bio", "--out", str(out_ok), "--allow-api-error"])
    assert rc == 0
    doc = json.loads(out_ok.read_text(encoding="utf-8"))
    assert doc["status"] == "unavailable"
    assert doc["in_progress_drafts"] is None
    assert doc["open_prs"] is None
    assert "simulated 503" in doc["error"]

    # Bad pagination host or missing updated_at must fail loudly
    with pytest.raises(cip.GitHubApiError, match="non-GitHub-API"):
        cip.fetch_open_pulls(
            "org/repo",
            fetcher=lambda _u, _h, _t: ([], '<https://evil.example/next>; rel="next"'),
        )
    with pytest.raises(cip.GitHubApiError, match="updated_at"):
        cip.count_in_progress_pulls([{"state": "open", "draft": True}])


def test_web_build_renders_in_progress_counts_omitted_and_validation(
    tmp_path: Path, export_fixture: Path
) -> None:
    # Omitted flag preserves existing behavior cleanly
    out_omitted = tmp_path / "dist_omitted"
    rc0 = web_build.main(["--export-dir", str(export_fixture), "--out-dir", str(out_omitted)])
    assert rc0 == 0
    home_omitted = (out_omitted / "index.html").read_text(encoding="utf-8")
    assert "data-in-progress-note" not in home_omitted
    assert "in progress right now" not in home_omitted

    # N > 1 (plural)
    p3 = tmp_path / "ip3.json"
    p3.write_text(
        json.dumps(
            {
                "status": "ok",
                "in_progress_drafts": 3,
                "open_prs": 5,
                "stale_draft_hours": 6.0,
                "checked_at": "2026-12-04T21:55:00Z",
            }
        ),
        encoding="utf-8",
    )
    out3 = tmp_path / "dist_3"
    rc3 = web_build.main(
        ["--export-dir", str(export_fixture), "--in-progress-json", str(p3), "--out-dir", str(out3)]
    )
    assert rc3 == 0
    home3 = (out3 / "index.html").read_text(encoding="utf-8")
    assert "data-in-progress-note" in home3
    assert "3 papers in progress right now" in home3
    assert "updated 2026-12-04 21:55 UTC" in home3

    # N == 1 (singular)
    p1 = tmp_path / "ip1.json"
    p1.write_text(json.dumps({"in_progress_drafts": 1, "checked_at": "2026-12-04T21:55:00Z"}), encoding="utf-8")
    out1 = tmp_path / "dist_1"
    web_build.build_first_slice(export_fixture, out1, repo_root=REPO_ROOT, in_progress_json=p1)
    assert "1 paper in progress right now" in (out1 / "index.html").read_text(encoding="utf-8")

    # N == 0 -> hidden cleanly (KAN-220)
    p0 = tmp_path / "ip0.json"
    p0.write_text(
        json.dumps({"status": "ok", "in_progress_drafts": 0, "open_prs": 0, "checked_at": "2026-12-04T21:55:00Z"}),
        encoding="utf-8",
    )
    out0 = tmp_path / "dist_0"
    web_build.build_first_slice(export_fixture, out0, repo_root=REPO_ROOT, in_progress_json=p0)
    home0 = (out0 / "index.html").read_text(encoding="utf-8")
    assert "data-in-progress-note" not in home0
    assert "0 papers in progress right now" not in home0

    # status == unavailable -> hidden cleanly; XSS escaping tested on positive count with hostile checked_at
    pu = tmp_path / "ipu.json"
    pu.write_text(
        json.dumps({"status": "unavailable", "in_progress_drafts": None, "checked_at": HOSTILE}),
        encoding="utf-8",
    )
    outu = tmp_path / "dist_u"
    web_build.build_first_slice(export_fixture, outu, repo_root=REPO_ROOT, in_progress_json=pu)
    homeu = (outu / "index.html").read_text(encoding="utf-8")
    assert "data-in-progress-note" not in homeu
    assert "In-progress count unavailable right now" not in homeu
    assert "<script>alert(2)</script>" not in homeu

    p_xss = tmp_path / "ip_xss.json"
    p_xss.write_text(
        json.dumps({"status": "ok", "in_progress_drafts": 2, "open_prs": 2, "checked_at": HOSTILE}),
        encoding="utf-8",
    )
    out_xss = tmp_path / "dist_xss"
    web_build.build_first_slice(export_fixture, out_xss, repo_root=REPO_ROOT, in_progress_json=p_xss)
    home_xss = (out_xss / "index.html").read_text(encoding="utf-8")
    assert "2 papers in progress right now" in home_xss
    assert "<script>alert(2)</script>" not in home_xss
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in home_xss

    # Invalid / missing in-progress JSON fails loudly
    with pytest.raises(FileNotFoundError):
        web_build.build_first_slice(
            export_fixture, tmp_path / "out_missing", repo_root=REPO_ROOT, in_progress_json=tmp_path / "nope.json"
        )
    bad_bool = tmp_path / "bad_bool.json"
    bad_bool.write_text(json.dumps({"in_progress_drafts": True}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-negative integer"):
        web_build.build_first_slice(
            export_fixture, tmp_path / "out_bad_bool", repo_root=REPO_ROOT, in_progress_json=bad_bool
        )
    bad_neg = tmp_path / "bad_neg.json"
    bad_neg.write_text(json.dumps({"in_progress_drafts": -1}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-negative integer"):
        web_build.build_first_slice(
            export_fixture, tmp_path / "out_bad_neg", repo_root=REPO_ROOT, in_progress_json=bad_neg
        )


def test_pages_workflow_runs_every_15_minutes_and_wires_in_progress_json() -> None:
    pages_raw = (REPO_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    pages_doc = yaml.safe_load(pages_raw)
    triggers = pages_doc.get("on") or pages_doc.get(True)

    assert triggers["schedule"] == [{"cron": "*/15 * * * *"}]
    assert pages_doc["concurrency"] == {"group": "pages", "cancel-in-progress": False}
    assert "scripts/count_in_progress_prs.py" in pages_raw
    assert "--allow-api-error" in pages_raw
    assert "--in-progress-json _site_work/in_progress.json" in pages_raw
    assert '--site-url "https://agents4bio.com"' in pages_raw
    assert pages_doc["jobs"]["build"]["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert pages_doc["jobs"]["deploy"]["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
