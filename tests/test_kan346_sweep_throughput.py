"""KAN-346: remove inter-sweep sleep and raise per-author concurrent gate cap from 4 to 8."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any
import urllib.parse
import urllib.request

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _paper_gate import common as gate_common  # noqa: E402
import ci_paper_gate as gate  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402

NOW = datetime(2026, 12, 14, 16, 0, 0, tzinfo=timezone.utc)
SHA_1 = "a" * 40


def _pr(n: int, *, author_id: int = 42, body: str = "") -> dict[str, Any]:
    return {
        "number": n,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": f"{n:040x}"},
        "body": body or f"Paper: PMC{n:07d}\n",
        "user": {"id": author_id, "login": f"author-{author_id}", "type": "User"},
        "labels": [],
    }


def test_inter_sweep_sleep_is_removed_and_caps_match_kan346() -> None:
    assert (sweep.SWEEP_MIN_INTERVAL_S, sweep.SWEEP_INTERVAL_PER_PR_S, sweep.SWEEP_MAX_INTERVAL_S) == (0, 0, 0)
    for n_prs in (0, 1, 25, 60, 200):
        assert sweep.sweep_interval_s(n_prs) == 0

    assert gate_common.MAX_CONCURRENT_GATES_PER_AUTHOR == 8
    assert gate.MAX_CONCURRENT_GATES_PER_AUTHOR == 8
    assert sweep.MAX_CONCURRENT_GATES_PER_AUTHOR == 8
    assert sweep.DEFAULT_MAX_DISPATCHES_ACTIVE == 4
    assert sweep.DEFAULT_MAX_DISPATCHES_IDLE == 8


def test_sweep_main_runs_immediately_with_github_run_id_and_state_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prs = [_pr(n, author_id=100 + n) for n in range(1, 61)]
    slept: list[float] = []
    sweep_run_lookups: list[int] = []

    class ImmediateAPI(sweep.SweepGitHubAPI):
        def list_open_prs(self, max_pages: int = 10) -> list[dict[str, Any]]:
            return prs

        def list_sweep_runs(self, per_page: int = 100) -> list[dict[str, Any]]:
            sweep_run_lookups.append(per_page)
            return []

        def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
            body = prs[pr_number - 1]["body"]
            bh = sweep.compute_body_hash(body)
            sticky = gate.render_sticky_comment(
                "fail",
                f"PMC{pr_number:07d}",
                prs[pr_number - 1]["head"]["sha"],
                {"mode": "new", "body_hash": bh, "reasons": ["claim quote mismatch"]},
            )
            return [{"id": pr_number, "user": {"id": 41898282, "type": "Bot", "login": "github-actions[bot]"}, "body": sticky}]

        def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
            raise AssertionError("settled fail PR must stay open and skip file reads")

        def list_active_workflow_runs(self, max_pages: int = 5) -> list[dict[str, Any]]:
            return []

        def list_dispatch_workflow_runs(self, since: datetime, max_pages: int = 10) -> list[dict[str, Any]]:
            return []

    state_file = tmp_path / "sweep_state.json"
    monkeypatch.setenv("GITHUB_RUN_ID", "999999")
    monkeypatch.setattr(sweep, "SweepGitHubAPI", lambda repo, token=None, read_token=None: ImmediateAPI(repo))
    monkeypatch.setattr(sweep.time, "sleep", slept.append)

    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--state-file", str(state_file)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert slept == []
    assert sweep_run_lookups == []
    assert summary["inspected"] == 60
    assert summary["dispatched"] == []
    assert summary["state_changed"] is True
    assert all(s["reason"] == "up to date" for s in summary["skipped"])
    assert len(sweep.load_sweep_state(state_file)["prs"]) == 60


def test_per_author_concurrent_cap_8_with_active_and_idle_safety_caps() -> None:
    prs = [_pr(n, author_id=42) for n in range(1, 11)]

    class BurstAPI:
        repo = "Harlan144/Agents4Bio"

        def __init__(self, active: list[dict[str, Any]]) -> None:
            self.active = active
            self.dispatched: list[int] = []

        def list_open_prs(self) -> list[dict[str, Any]]:
            return prs

        def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
            return []

        def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
            return [{"filename": f"papers/PMC{pr_number:07d}/paper.yaml"}]

        def list_active_workflow_runs(self) -> list[dict[str, Any]]:
            return self.active

        def list_dispatch_workflow_runs(self, since: datetime) -> list[dict[str, Any]]:
            return []

        def dispatch_paper_gate(
            self, pr_number: int, head_sha: str, body_hash: str = "", ref: str = "main", author_key: str = ""
        ) -> None:
            self.dispatched.append(pr_number)

    # Idle: 1 author can receive all 8 slots in one sweep; 9th and 10th are deferred past the 8-dispatch cap.
    api_idle = BurstAPI([])
    out_idle = sweep.run_sweep(api_idle, now=NOW)
    assert out_idle["effective_max_dispatches"] == 8
    assert api_idle.dispatched == list(range(1, 9))
    assert [s["pr_number"] for s in out_idle["skipped"]] == [9, 10]

    # Distinct authors still hit the global idle dispatch safety cap of 8.
    multi_author_prs = [_pr(n, author_id=100 + n) for n in range(1, 11)]

    class MultiBurstAPI(BurstAPI):
        def list_open_prs(self) -> list[dict[str, Any]]:
            return multi_author_prs

    api_multi = MultiBurstAPI([])
    out_multi = sweep.run_sweep(api_multi, now=NOW)
    assert out_multi["effective_max_dispatches"] == 8
    assert len(api_multi.dispatched) == 8
    assert out_multi["dispatch_capped"] is True

    # With 5 active gates for author 42, only 3 more slots remain (up to 8); active global cap is 4.
    active_5 = [{"status": "in_progress", "event": "pull_request_target", "display_title": f"Paper gate #{n}"} for n in range(6, 11)]
    api_5 = BurstAPI(active_5)
    out_5 = sweep.run_sweep(api_5, now=NOW)
    assert out_5["effective_max_dispatches"] == 4
    assert api_5.dispatched == [1, 2, 3]
    assert {"pr_number": 4, "reason": "author already dispatched this sweep"} in out_5["skipped"]
    assert {"pr_number": 5, "reason": "author already dispatched this sweep"} in out_5["skipped"]

    # With 8 active gates for author 42, 0 more are dispatched.
    active_8 = [{"status": "in_progress", "event": "workflow_dispatch", "display_title": f"Paper gate #{n}"} for n in range(3, 11)]
    api_8 = BurstAPI(active_8)
    out_8 = sweep.run_sweep(api_8, now=NOW)
    assert api_8.dispatched == []
    assert {"pr_number": 1, "reason": "author at concurrent gate cap"} in out_8["skipped"]


def test_pushbound_allows_eight_concurrent_gates_and_holds_ninth(monkeypatch: pytest.MonkeyPatch) -> None:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    class PushAPI(gate.GitHubAPI):
        def __init__(self, active_count: int) -> None:
            super().__init__("Harlan144/Agents4Bio", token=None)
            self.pushed = [
                {
                    "id": i,
                    "status": "in_progress",
                    "conclusion": None,
                    "created_at": now_iso,
                    "pull_requests": [],
                }
                for i in range(1, active_count + 1)
            ]

        def list_recent_workflow_runs(self, **kw: Any) -> list[dict[str, Any]]:
            return self.pushed + [
                {"id": 999, "status": "in_progress", "conclusion": None, "created_at": now_iso, "pull_requests": []}
            ]

        def list_recent_dispatch_runs(self, **kw: Any) -> list[dict[str, Any]]:
            return []

    monkeypatch.setenv("GITHUB_RUN_ID", "999")
    assert gate.run_pushbound(PushAPI(7), "alice", author_id=42) is True
    assert gate.run_pushbound(PushAPI(8), "alice", author_id=42) is False


def test_sweep_workflow_metadata_and_read_app_intact() -> None:
    raw = (REPO_ROOT / ".github" / "workflows" / "paper_gate_sweep.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    job = wf["jobs"]["sweep"]
    assert 15 <= job["timeout-minutes"] <= 30
    assert "min(300 s" not in raw and "max(120 s" not in raw
    assert "eight gates at once" in raw
    assert "A4B_READ_APP_ID" in raw
    assert sweep.SWEEP_RATE_LIMIT_RESERVE == 1_500


class _FakeRateLimitResponse:
    def __init__(self, payload: Any, headers: dict[str, str], status: int = 200) -> None:
        self._raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self.headers = headers
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeRateLimitResponse":
        return self

    def __exit__(self, *_a: Any) -> bool:
        return False


def _install_mock_github_transport(
    monkeypatch: pytest.MonkeyPatch,
    prs: list[dict[str, Any]],
    header_sequence: list[dict[str, str]] | dict[str, str],
) -> tuple[list[tuple[str, str]], list[dict[str, Any]]]:
    calls: list[tuple[str, str]] = []
    dispatches: list[dict[str, Any]] = []
    seq = list(header_sequence) if isinstance(header_sequence, list) else None

    def next_headers() -> dict[str, str]:
        if seq is not None:
            return dict(seq.pop(0) if len(seq) > 1 else seq[0])
        return dict(header_sequence)

    def fake_urlopen(req: Any, timeout: Any = None) -> _FakeRateLimitResponse:
        parsed = urllib.parse.urlsplit(req.full_url)
        method = req.get_method()
        calls.append((method, parsed.path + (f"?{parsed.query}" if parsed.query else "")))
        hdrs = next_headers()
        if method == "GET" and parsed.path.endswith("/pulls"):
            return _FakeRateLimitResponse(prs, hdrs)
        if method == "GET" and re.search(r"/issues/\d+/comments$", parsed.path):
            return _FakeRateLimitResponse([], hdrs)
        if method == "GET" and re.search(r"/pulls/\d+/files$", parsed.path):
            m = re.search(r"/pulls/(\d+)/files$", parsed.path)
            pr_num = int(m.group(1)) if m else 1
            return _FakeRateLimitResponse([{"filename": f"papers/PMC{pr_num:07d}/paper.yaml"}], hdrs)
        if method == "GET" and f"/workflows/{sweep.WORKFLOW_FILE}/runs" in parsed.path:
            return _FakeRateLimitResponse({"workflow_runs": []}, hdrs)
        if method == "POST" and f"/workflows/{sweep.WORKFLOW_FILE}/dispatches" in parsed.path:
            dispatches.append(json.loads(req.data.decode("utf-8")))
            return _FakeRateLimitResponse(None, hdrs, status=204)
        raise AssertionError(f"unexpected HTTP request: {method} {parsed.path}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return calls, dispatches


@pytest.mark.parametrize(
    ("headers", "expected_skip"),
    [
        ({"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "1200", "X-RateLimit-Limit": "5000"}, True),
        ({"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "1500", "X-RateLimit-Limit": "5000"}, False),
        ({"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "1600", "X-RateLimit-Limit": "5000"}, False),
        ({"X-RateLimit-Resource": "graphql", "X-RateLimit-Remaining": "100", "X-RateLimit-Limit": "5000"}, False),
        ({"X-RateLimit-Remaining": "100", "X-RateLimit-Limit": "5000"}, False),
        ({"X-RateLimit-Resource": "core", "X-RateLimit-Limit": "5000"}, False),
    ],
)
def test_rate_limit_reserve_guard_on_first_response(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    headers: dict[str, str],
    expected_skip: bool,
) -> None:
    prs = [_pr(1, author_id=101), _pr(2, author_id=102)]
    calls, dispatches = _install_mock_github_transport(monkeypatch, prs, headers)

    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="write-tok", read_token="read-tok")
    out = sweep.run_sweep(api, now=NOW)

    if expected_skip:
        assert out["skipped_rate_limit_reserve"] is True
        assert out["rate_limit_remaining"] == 1200
        assert out["rate_limit_reserve"] == 1500
        assert out["dispatched"] == []
        assert out["errors"] == []
        assert out["inspected"] == 2
        assert dispatches == []
        assert len(calls) == 1
        assert calls[0][0] == "GET" and "/pulls?" in calls[0][1]
        assert not any(
            frag in path for _, path in calls for frag in ("/comments", "/files", "/workflows/", "/dispatches")
        )

        # main() also exits 0 cleanly with zero per-PR or dispatch calls.
        calls_main, dispatches_main = _install_mock_github_transport(monkeypatch, prs, headers)
        monkeypatch.setenv("GITHUB_TOKEN", "write-tok")
        monkeypatch.setenv("GITHUB_READ_TOKEN", "read-tok")
        assert sweep.main(["--repo", "Harlan144/Agents4Bio"]) == 0
        main_summary = json.loads(capsys.readouterr().out)
        assert main_summary["skipped_rate_limit_reserve"] is True
        assert main_summary["rate_limit_remaining"] == 1200
        assert main_summary["dispatched"] == []
        assert dispatches_main == []
        assert len(calls_main) == 1
    else:
        assert out["skipped_rate_limit_reserve"] is False
        assert [d["pr_number"] for d in out["dispatched"]] == [1, 2]
        assert len(dispatches) == 2
        assert any("/comments" in path for _, path in calls)
        assert any("/files" in path for _, path in calls)
        assert any("/workflows/" in path for _, path in calls)


def test_rate_limit_reserve_guard_mid_sweep_and_pre_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    prs = [_pr(1, author_id=101), _pr(2, author_id=102)]

    # Pre-seeded core budget below reserve makes zero HTTP calls at all.
    calls_pre, dispatches_pre = _install_mock_github_transport(
        monkeypatch, prs, {"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "4000"}
    )
    api_pre = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    api_pre.tracker.record_http_call(
        "GET", {"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "1200"}, status_code=200
    )
    out_pre = sweep.run_sweep(api_pre, now=NOW)
    assert out_pre["skipped_rate_limit_reserve"] is True
    assert out_pre["rate_limit_remaining"] == 1200
    assert calls_pre == []
    assert dispatches_pre == []

    # Drops below reserve on PR #1 comments: stops before PR #1 files, PR #2 comments, and workflow calls.
    calls_mid, dispatches_mid = _install_mock_github_transport(
        monkeypatch,
        prs,
        [
            {"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "1502"},
            {"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "1499"},
        ],
    )
    api_mid = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    out_mid = sweep.run_sweep(api_mid, now=NOW)
    assert out_mid["skipped_rate_limit_reserve"] is True
    assert out_mid["rate_limit_remaining"] == 1499
    assert dispatches_mid == []
    assert len(calls_mid) == 2
    assert "/pulls?" in calls_mid[0][1]
    assert "/issues/1/comments" in calls_mid[1][1]
    assert not any(
        frag in path for _, path in calls_mid for frag in ("/files", "/issues/2/", "/workflows/", "/dispatches")
    )

    # Drops below reserve during active workflow-run checks: stops before dispatch-runs listing and dispatches.
    calls_act, dispatches_act = _install_mock_github_transport(
        monkeypatch,
        [_pr(1, author_id=101)],
        [
            {"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "1505"},
            {"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "1504"},
            {"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "1503"},
            {"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "1498"},
        ],
    )
    api_act = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    out_act = sweep.run_sweep(api_act, now=NOW)
    assert out_act["skipped_rate_limit_reserve"] is True
    assert out_act["rate_limit_remaining"] == 1498
    assert dispatches_act == []
    assert not any("event=workflow_dispatch" in path or "/dispatches" in path for _, path in calls_act)
