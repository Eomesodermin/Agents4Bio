"""KAN-218 Round 2 tests: scheduled paper gate sweep, B1 403 behind-main sticky, and B2/B3 hardening."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import ci_paper_gate as gate  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402

PAPER_GATE_YML = REPO_ROOT / ".github" / "workflows" / "paper_gate.yml"
SWEEP_YML = REPO_ROOT / ".github" / "workflows" / "paper_gate_sweep.yml"
JOIN_MD = REPO_ROOT / "docs" / "JOIN.md"

SHA_1 = "a" * 40
SHA_2 = "b" * 40
NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
BOT_USER = {"id": sweep.GITHUB_ACTIONS_BOT_ID, "type": "Bot", "login": sweep.GITHUB_ACTIONS_BOT_LOGIN}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pr(
    number: int,
    sha: str = SHA_1,
    body: str = "Paper: PMC1234567\n",
    *,
    draft: bool = False,
    state: str = "open",
    base_ref: str = "main",
    updated_at: datetime | None = None,
    user: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "number": number,
        "state": state,
        "draft": draft,
        "body": body,
        "head": {"sha": sha},
        "base": {"ref": base_ref},
        "updated_at": _iso(updated_at or NOW),
    }
    if user is not None:
        rec["user"] = user
    return rec


def _sticky_comment(
    body: str,
    *,
    cid: int = 10,
    user: dict[str, Any] | None = None,
    updated_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": cid,
        "user": user if user is not None else dict(BOT_USER),
        "body": body,
        "updated_at": _iso(updated_at or NOW),
    }


def _run(
    pr_number: int,
    sha: str | None = SHA_1,
    body_hash: str | None = None,
    *,
    event: str = "workflow_dispatch",
    status: str = "completed",
    conclusion: str | None = "failure",
    created_at: datetime | None = None,
) -> dict[str, Any]:
    title = f"Paper gate #{pr_number}"
    if sha:
        title += f" {sha}"
        if body_hash:
            title += f" {body_hash}"
    return {
        "display_title": title,
        "name": title,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "created_at": _iso(created_at or (NOW - timedelta(hours=1))),
    }


class FakeSweepAPI:
    def __init__(
        self,
        *,
        prs: list[dict[str, Any]] | None = None,
        comments_by_pr: dict[int, list[dict[str, Any]]] | None = None,
        files_by_pr: dict[int, list[dict[str, Any]]] | None = None,
        active_runs: Any = None,
        dispatch_runs: Any = None,
        error_prs: dict[int, Exception] | None = None,
    ) -> None:
        self.prs = prs or []
        self.comments_by_pr = comments_by_pr or {}
        self.files_by_pr = files_by_pr or {}
        self.active_runs = [] if active_runs is None else active_runs
        self.dispatch_runs = [] if dispatch_runs is None else dispatch_runs
        self.error_prs = error_prs or {}
        self.dispatched: list[tuple[int, str, str]] = []

    def list_open_prs(self) -> list[dict[str, Any]]:
        return list(self.prs)

    def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
        if pr_number in self.error_prs:
            raise self.error_prs[pr_number]
        return list(self.comments_by_pr.get(pr_number, []))

    def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
        return list(
            self.files_by_pr.get(
                pr_number,
                [{"filename": "papers/PMC1234/PMC1234567/paper.yaml"}],
            )
        )

    def list_active_workflow_runs(self) -> Any:
        return self.active_runs

    def list_dispatch_workflow_runs(self, since: datetime) -> Any:
        return self.dispatch_runs

    def dispatch_paper_gate(self, pr_number: int, head_sha: str, body_hash: str = "", ref: str = "main") -> None:
        sweep.validate_positive_int(pr_number, "pr_number")
        sweep.validate_sha(head_sha)
        if body_hash:
            sweep.validate_body_hash(body_hash)
        self.dispatched.append((pr_number, head_sha, body_hash))


# ---------------------------------------------------------------- 1. Workflow invariants


def test_sweep_and_gate_workflow_security_invariants() -> None:
    raw_sweep = SWEEP_YML.read_text(encoding="utf-8")
    wf_sweep = yaml.safe_load(raw_sweep)
    assert wf_sweep["permissions"] == {}
    assert "secrets." not in raw_sweep
    triggers = wf_sweep.get("on") or wf_sweep.get(True)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    job = wf_sweep["jobs"]["sweep"]
    assert job["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert job["permissions"] == {"contents": "read", "pull-requests": "read", "actions": "write"}

    sha_pin_re = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
    sweep_runs: list[str] = []
    for step in job["steps"]:
        if "uses" in step:
            assert sha_pin_re.fullmatch(step["uses"])
            if step["uses"].startswith("actions/checkout@"):
                assert (step.get("with") or {}).get("persist-credentials") is False
        if "run" in step:
            assert "${{" not in step["run"]
            sweep_runs.append(step["run"])
    # R16: sweep step must execute Python in isolated mode (-I)
    assert any("python3 -I" in cmd for cmd in sweep_runs)

    # paper_gate.yml: inputs.head_sha and inputs.body_hash appear ONLY in run-name (W01)
    raw_gate = PAPER_GATE_YML.read_text(encoding="utf-8")
    wf_gate = yaml.safe_load(raw_gate)
    gate_triggers = wf_gate.get("on") or wf_gate.get(True)
    wd_inputs = gate_triggers["workflow_dispatch"]["inputs"]
    assert "head_sha" in wd_inputs and wd_inputs["head_sha"]["required"] is False
    assert "Paper gate #" in wf_gate["run-name"]
    assert "inputs.head_sha" in wf_gate["run-name"]
    assert "inputs.body_hash" in wf_gate["run-name"]

    wf_gate_without_run_name = {k: v for k, v in wf_gate.items() if k != "run-name"}
    dumped_rest = yaml.safe_dump(wf_gate_without_run_name)
    assert "inputs.head_sha" not in dumped_rest
    assert "inputs.body_hash" not in dumped_rest

    check_step = next(s for s in wf_gate["jobs"]["gate"]["steps"] if s.get("id") == "check")
    assert check_step["env"]["EXPECTED_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert "inputs.head_sha" not in str(check_step)

    assert "merge_status" in wf_gate["jobs"]["merge"]["outputs"]
    report_step = wf_gate["jobs"]["report"]["steps"][-1]
    assert report_step["env"]["MERGE_STATUS"] == "${{ needs.merge.outputs.merge_status }}"
    assert "--merge-status" in report_step["run"]


# ---------------------------------------------------------------- 2. Cancelled gate & cancelled merge


def test_cancelled_gate_run_is_retried_and_does_not_burn_cap() -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    api = FakeSweepAPI(
        prs=[_pr(10, SHA_1, body)],
        comments_by_pr={10: []},
        dispatch_runs=[
            _run(10, SHA_1, bh, conclusion="cancelled"),
            _run(10, SHA_1, bh, conclusion="cancelled"),
            _run(10, SHA_1, bh, conclusion="cancelled"),
        ],
    )
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [10]
    assert out["dispatched"][0]["reason"] == "missing sticky comment"
    assert api.dispatched == [(10, SHA_1, bh)]


def test_cancelled_merge_sticky_is_retried_and_cancelled_runs_do_not_burn_cap() -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    sticky_body = gate.render_sticky_comment(
        "fail",
        "PMC1234567",
        SHA_1,
        {"mode": "new", "body_hash": bh, "reasons": ["merge job did not succeed (result=cancelled)"]},
    )
    api = FakeSweepAPI(
        prs=[_pr(11, SHA_1, body)],
        comments_by_pr={11: [_sticky_comment(sticky_body)]},
        dispatch_runs=[
            _run(11, SHA_1, bh, conclusion="cancelled"),
            _run(11, SHA_1, bh, conclusion="cancelled"),
        ],
    )
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [11]
    assert out["dispatched"][0]["reason"] == "previous merge job cancelled"


# ---------------------------------------------------------------- 3. B1 Option 1: 403 behind-main sticky


def test_merge_403_sticky_and_sweep_treats_as_waiting_on_contributor(tmp_path: Path) -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)

    # Render via run_report with merge_status=behind_main_403
    posted: list[str] = []

    class FakeReportAPI:
        repo = "Harlan144/Agents4Bio"

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            return _pr(pr_number, SHA_1, body)

        def list_issue_labels(self, pr_number: int) -> list[str]:
            return ["checked"]

        def remove_label(self, pr_number: int, label: str) -> None:
            pass

        def add_labels(self, pr_number: int, labels: list[str]) -> None:
            pass

        def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
            return []

        def create_comment(self, pr_number: int, comment_body: str) -> dict[str, Any]:
            posted.append(comment_body)
            return {"id": 99}

    summary_b64 = gate.encode_summary({"verdict": "merge", "mode": "new", "pmcid": "PMC1234567", "reasons": [], "body_hash": bh})
    gate.run_report(
        FakeReportAPI(),  # type: ignore[arg-type]
        77,
        "merge",
        SHA_1,
        "PMC1234567",
        summary_b64,
        merge_result="failure",
        merge_status=gate.MERGE_STATUS_403,
    )
    assert len(posted) == 1
    sticky_text = posted[0]
    assert "gh pr update-branch 77" in sticky_text
    assert "Update branch" in sticky_text
    assert "other causes" in sticky_text
    footer = sweep.parse_sticky_footer(sticky_text)
    assert footer == {"mode": "new", "sha": SHA_1, "body_hash": bh, "status": "behind_main_403"}

    # Sweep treats behind_main_403 sticky as waiting on contributor (even if PR description is edited)
    api = FakeSweepAPI(
        prs=[_pr(77, SHA_1, body + "\nedited description\n")],
        comments_by_pr={77: [_sticky_comment(sticky_text)]},
    )
    out = sweep.run_sweep(api, now=NOW)
    assert out["dispatched"] == []
    assert out["skipped"] == [{"pr_number": 77, "reason": "waiting on contributor (merge 403)"}]

    # Once contributor updates branch (new SHA), sweep recovers if gate hasn't updated sticky yet
    api_updated = FakeSweepAPI(
        prs=[_pr(77, SHA_2, body)],
        comments_by_pr={77: [_sticky_comment(sticky_text)]},
    )
    out_updated = sweep.run_sweep(api_updated, now=NOW)
    assert [d["pr_number"] for d in out_updated["dispatched"]] == [77]

    # JOIN.md instructs contributors to sync fork with main before branching
    join_text = JOIN_MD.read_text(encoding="utf-8")
    assert "sync your fork" in join_text.lower() and "before branching" in join_text.lower()


def test_run_merge_catches_non_ratelimit_403_and_propagates_ratelimit_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_merge returns merge_status=behind_main_403 on HTTP 403, but still raises on rate-limit 403."""
    repo = tmp_path / "repo"
    repo.mkdir()
    cls = gate.FileClassification(kind="new", pmcid="PMC1234567", shard="PMC1234", folder="papers/PMC1234/PMC1234567")

    class FakeMergeAPI:
        repo = "Harlan144/Agents4Bio"

        def __init__(self, rate_limited: bool) -> None:
            self.rate_limited = rate_limited

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            return {
                "number": pr_number,
                "state": "open",
                "draft": False,
                "base": {"ref": "main"},
                "head": {"sha": SHA_1},
                "user": {"login": "alice", "id": 1001, "type": "User"},
                "changed_files": 3,
                "commits": 1,
                "body": "Paper: PMC1234567\n",
            }

        def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
            return []

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            raise gate.GitHubHTTPError(
                403,
                "HTTP 403 Resource not accessible by integration",
                rate_limited=self.rate_limited,
            )

    monkeypatch.setattr(gate, "classify_pr_files", lambda *a, **kw: cls)
    monkeypatch.setattr(
        gate,
        "fetch_and_verify_blobs",
        lambda *a, **kw: ({"paper.yaml": b"pmcid: PMC1234567\nprovenance:\n  contributor: alice\n"}, []),
    )
    monkeypatch.setattr(gate, "find_duplicate_ids_on_main", lambda *a, **kw: [])
    monkeypatch.setattr(
        gate,
        "_git",
        lambda *a, **kw: type("P", (), {"stdout": (SHA_2 + "\n").encode("ascii"), "returncode": 0})(),
    )

    res = gate.run_merge(FakeMergeAPI(rate_limited=False), repo, 77, SHA_1, "pull_request_target")  # type: ignore[arg-type]
    assert res == {"merged": "false", "merge_status": "behind_main_403", "pages_dispatched": "false"}

    with pytest.raises(gate.GitHubHTTPError):
        gate.run_merge(FakeMergeAPI(rate_limited=True), repo, 77, SHA_1, "pull_request_target")  # type: ignore[arg-type]


# ---------------------------------------------------------------- 4. Comment storm, description-edit storm, 24h expiry


def test_comment_storm_same_sha_does_not_trigger_or_reset_cap() -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    up_to_date_sticky = gate.render_sticky_comment(
        "fail", "PMC1234567", SHA_1, {"mode": "new", "body_hash": bh, "reasons": ["quote mismatch"]}
    )
    # PR updated_at is much newer than sticky due to comment storm, but SHA & body_hash match -> up to date.
    api = FakeSweepAPI(
        prs=[_pr(20, SHA_1, body, updated_at=NOW)],
        comments_by_pr={
            20: [
                _sticky_comment(up_to_date_sticky, updated_at=NOW - timedelta(hours=3)),
                {"id": 201, "user": {"id": 555, "type": "User", "login": "chatty"}, "body": "ping", "updated_at": _iso(NOW)},
            ]
        },
    )
    out = sweep.run_sweep(api, now=NOW)
    assert out["dispatched"] == []
    assert out["skipped"] == [{"pr_number": 20, "reason": "up to date"}]

    # Even on not_checked (retryable), 2 completed runs in 24h cap further retries despite comment storm.
    not_checked_sticky = gate.render_sticky_comment(
        "fail", "PMC1234567", SHA_1, {"mode": "new", "body_hash": bh, "reasons": ["not checked: timeout"], "not_checked": True}
    )
    assert "reset after 24 hours" in not_checked_sticky
    api_capped = FakeSweepAPI(
        prs=[_pr(20, SHA_1, body, updated_at=NOW)],
        comments_by_pr={20: [_sticky_comment(not_checked_sticky, updated_at=NOW - timedelta(hours=2))]},
        dispatch_runs=[
            _run(20, SHA_1, bh, conclusion="failure", created_at=NOW - timedelta(hours=2)),
            _run(20, SHA_1, bh, conclusion="failure", created_at=NOW - timedelta(hours=1)),
        ],
    )
    out_capped = sweep.run_sweep(api_capped, now=NOW)
    assert out_capped["dispatched"] == []
    assert "rerun cap reached for (pr, sha, body) (2/2 in 24h)" in out_capped["skipped"][0]["reason"]


def test_description_edit_storm_hits_total_per_sha_cap_of_5() -> None:
    old_body = "Paper: PMC1234567\nv1\n"
    new_body = "Paper: PMC1234567\nv6\n"
    old_bh = sweep.compute_body_hash(old_body)
    sticky = gate.render_sticky_comment(
        "flag", "PMC1234567", SHA_1, {"mode": "new", "body_hash": old_bh, "reasons": ["body rule"]}
    )
    # 5 prior dispatches across 5 distinct body hashes for the same (pr, sha) in last 24h
    prior_runs = [
        _run(30, SHA_1, sweep.compute_body_hash(f"body-v{i}"), conclusion="success", created_at=NOW - timedelta(hours=i + 1))
        for i in range(5)
    ]
    api = FakeSweepAPI(
        prs=[_pr(30, SHA_1, new_body)],
        comments_by_pr={30: [_sticky_comment(sticky)]},
        dispatch_runs=prior_runs,
    )
    out = sweep.run_sweep(api, now=NOW)
    assert out["dispatched"] == []
    assert "total rerun cap reached for (pr, sha) (5/5 in 24h)" in out["skipped"][0]["reason"]

    # With only 4 prior dispatches across other body hashes, the new body hash is allowed.
    api_ok = FakeSweepAPI(
        prs=[_pr(30, SHA_1, new_body)],
        comments_by_pr={30: [_sticky_comment(sticky)]},
        dispatch_runs=prior_runs[:4],
    )
    out_ok = sweep.run_sweep(api_ok, now=NOW)
    assert [d["pr_number"] for d in out_ok["dispatched"]] == [30]
    assert out_ok["dispatched"][0]["reason"] == "PR description changed"


def test_24h_window_expiry_allows_retry_next_day() -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    sticky = gate.render_sticky_comment(
        "fail", "PMC1234567", SHA_1, {"mode": "new", "body_hash": bh, "reasons": ["not checked: 503"], "not_checked": True}
    )
    expired_runs = [
        _run(40, SHA_1, bh, conclusion="failure", created_at=NOW - timedelta(hours=25)),
        _run(40, SHA_1, bh, conclusion="failure", created_at=NOW - timedelta(hours=26)),
    ]
    api = FakeSweepAPI(
        prs=[_pr(40, SHA_1, body)],
        comments_by_pr={40: [_sticky_comment(sticky)]},
        dispatch_runs=expired_runs,
    )
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [40]


# ---------------------------------------------------------------- 5. Starvation, idle vs active limit, pagination


def test_starvation_oldest_first_and_idle_vs_active_dispatch_limit() -> None:
    prs = [
        _pr(1, SHA_1, updated_at=NOW - timedelta(hours=10)),
        _pr(2, SHA_1, updated_at=NOW - timedelta(hours=5)),
        _pr(3, SHA_1, updated_at=NOW - timedelta(hours=1)),
    ]
    # Idle (no active gate runs) -> dispatches 2 oldest PRs
    api_idle = FakeSweepAPI(prs=prs, active_runs=[])
    out_idle = sweep.run_sweep(api_idle, now=NOW)
    assert out_idle["effective_max_dispatches"] == 2
    assert [d["pr_number"] for d in out_idle["dispatched"]] == [1, 2]
    assert out_idle["dispatch_capped"] is True
    assert out_idle["skipped"] == [{"pr_number": 3, "reason": "dispatch cap reached"}]

    # Active gate run on unrelated PR #99 -> dispatches 1 oldest PR
    api_busy = FakeSweepAPI(
        prs=prs,
        active_runs=[_run(99, SHA_2, event="pull_request_target", status="in_progress", conclusion=None)],
    )
    out_busy = sweep.run_sweep(api_busy, now=NOW)
    assert out_busy["effective_max_dispatches"] == 1
    assert [d["pr_number"] for d in out_busy["dispatched"]] == [1]
    assert out_busy["dispatch_capped"] is True


def test_list_open_prs_paginates_more_than_one_page_and_sorts_oldest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    seen_paths: list[str] = []

    def fake_request(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        seen_paths.append(path)
        if path.endswith("&page=1"):
            return 200, [_pr(i) for i in range(1, 101)]
        if path.endswith("&page=2"):
            return 200, [_pr(i) for i in range(101, 106)]
        return 200, []

    monkeypatch.setattr(api, "request", fake_request)
    prs = api.list_open_prs()
    assert len(prs) == 105
    assert len(seen_paths) == 2
    assert all("sort=updated&direction=asc" in p for p in seen_paths)


# ---------------------------------------------------------------- 6. Error handling & isolation


def test_malformed_workflow_runs_payload_raises_sweep_error(monkeypatch: pytest.MonkeyPatch) -> None:
    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    for bad_payload in (None, [], {}, {"workflow_runs": "not-a-list"}, {"workflow_runs": ["not-a-dict"]}):
        monkeypatch.setattr(api, "request", lambda m, p, b=None, pl=bad_payload: (200, pl))
        with pytest.raises(sweep.SweepError, match="malformed"):
            api.list_active_workflow_runs()
        with pytest.raises(sweep.SweepError, match="malformed"):
            api.list_dispatch_workflow_runs(NOW - timedelta(hours=24))

    # Also raises inside run_sweep if API returns a non-list
    bad_api = FakeSweepAPI(prs=[_pr(50)], dispatch_runs="corrupted")
    with pytest.raises(sweep.SweepError, match="malformed"):
        sweep.run_sweep(bad_api, now=NOW)


def test_one_bad_pr_does_not_stop_remaining_prs() -> None:
    api = FakeSweepAPI(
        prs=[_pr(60), _pr(61)],
        error_prs={60: sweep.SweepError("HTTP 502 on PR #60")},
    )
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [61]
    assert len(out["errors"]) == 1
    assert out["errors"][0]["pr_number"] == 60
    assert any(s["pr_number"] == 60 and "HTTP 502" in s["reason"] for s in out["skipped"])


# ---------------------------------------------------------------- 7. Bot numeric ID 41898282 & footer anchoring


def test_bot_numeric_id_41898282_blocks_spoofed_comments() -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    valid_sticky = gate.render_sticky_comment("merge", "PMC1234567", SHA_1, {"mode": "new", "body_hash": bh, "merged": False})

    spoofed_wrong_id = _sticky_comment(
        valid_sticky,
        cid=1,
        user={"id": 99999999, "type": "Bot", "login": "github-actions[bot]"},
    )
    spoofed_user = _sticky_comment(
        valid_sticky,
        cid=2,
        user={"id": 41898282, "type": "User", "login": "github-actions[bot]"},
    )
    assert sweep.find_sticky_comment([spoofed_wrong_id, spoofed_user]) is None

    # Sweep ignores spoofed sticky comments and still dispatches the PR
    api = FakeSweepAPI(prs=[_pr(70, SHA_1, body)], comments_by_pr={70: [spoofed_wrong_id, spoofed_user]})
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [70]
    assert out["dispatched"][0]["reason"] == "missing sticky comment"

    # Real bot comment with id 41898282 is trusted
    real_bot = _sticky_comment(valid_sticky, cid=3, user=dict(BOT_USER))
    assert sweep.find_sticky_comment([spoofed_wrong_id, real_bot]) == real_bot


def test_anchored_footer_survives_60k_truncation_and_rejects_midbody_spoof() -> None:
    bh = sweep.compute_body_hash("Paper: PMC1234567\n")
    huge_reason = "error line " + ("x" * 70_000)
    rendered = gate.render_sticky_comment(
        "fail",
        "PMC1234567",
        SHA_1,
        {"mode": "new", "body_hash": bh, "reasons": [huge_reason]},
    )
    assert len(rendered) <= gate.MAX_COMMENT_CHARS
    assert "...(truncated)" in rendered
    parsed = sweep.parse_sticky_footer(rendered)
    assert parsed == {"mode": "new", "sha": SHA_1, "body_hash": bh, "status": None}

    # Mid-body line matching footer syntax is NOT accepted when not anchored at the final line
    midbody_only = f"{gate.STICKY_MARKER}\n_mode: new · sha: {SHA_1} · body: {bh}_\ntrailing text"
    assert sweep.parse_sticky_footer(midbody_only) is None


# ---------------------------------------------------------------- 8. inputs.head_sha 40-hex validation


def test_dispatch_validates_head_sha_40_hex_before_api_call(monkeypatch: pytest.MonkeyPatch) -> None:
    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    called: list[Any] = []
    monkeypatch.setattr(api, "request", lambda m, p, b=None: (called.append((m, p, b)) or (204, None)))

    for bad_sha in ("", "abc123", "A" * 40, "g" * 40, SHA_1 + "\nwhoami", "$(id)"):
        with pytest.raises(sweep.SweepError, match="invalid 40-hex SHA"):
            api.dispatch_paper_gate(42, bad_sha)
    assert called == []

    api.dispatch_paper_gate(42, SHA_1, "0123456789ab")
    assert len(called) == 1
    assert called[0][2] == {
        "ref": "main",
        "inputs": {"pr_number": "42", "head_sha": SHA_1, "body_hash": "0123456789ab"},
    }


# ---------------------------------------------------------------- 9. Round 3 fairness (Probe 01), G01, & conclusions


def test_fairness_ordering_defeats_comment_and_edit_starvation_probe01() -> None:
    """Probe 01: attacker with 2 PRs editing descriptions + commenting on victim PR cannot starve victim."""
    attacker = {"id": 7001, "login": "mallory", "type": "User"}
    victim = {"id": 8001, "login": "honest-bio", "type": "User"}
    victim_body = "Paper: PMC1234567\n"
    victim_bh = sweep.compute_body_hash(victim_body)
    victim_sticky = gate.render_sticky_comment(
        "fail",
        "PMC1234567",
        SHA_1,
        {"mode": "new", "body_hash": victim_bh, "reasons": ["merge job did not succeed (result=cancelled)"]},
    )

    # Case A (idle, 2 slots): attacker has 2 PRs (#101, #102) listed BEFORE victim (#103, newest updated_at).
    # Per-author 1-slot limit guarantees attacker gets at most 1 slot and victim gets the 2nd slot on sweep 1.
    prs_idle = [
        _pr(101, SHA_1, "Paper: PMC1234561\nv1\n", updated_at=NOW - timedelta(hours=5), user=attacker),
        _pr(102, SHA_1, "Paper: PMC1234562\nv1\n", updated_at=NOW - timedelta(hours=4), user=attacker),
        _pr(103, SHA_1, victim_body, updated_at=NOW, user=victim),
    ]
    api_idle = FakeSweepAPI(prs=prs_idle, comments_by_pr={103: [_sticky_comment(victim_sticky)]})
    out_idle = sweep.run_sweep(api_idle, now=NOW)
    assert [d["pr_number"] for d in out_idle["dispatched"]] == [101, 103]
    assert any(s == {"pr_number": 102, "reason": "author already dispatched this sweep"} for s in out_idle["skipped"])

    # Case B (busy, 1 slot per sweep): attacker keeps editing descriptions on #101/#102 and commenting on #103
    # before every sweep; last_dispatch_at ordering (never-dispatched first) guarantees victim #103 runs by sweep 3.
    dispatch_history: list[dict[str, Any]] = []
    victim_dispatched_sweep: int | None = None
    for step in range(1, 4):
        t = NOW + timedelta(minutes=30 * step)
        prs_step = [
            _pr(101, SHA_1, f"Paper: PMC1234561\nedit-{step}\n", updated_at=t - timedelta(minutes=2), user=attacker),
            _pr(102, SHA_1, f"Paper: PMC1234562\nedit-{step}\n", updated_at=t - timedelta(minutes=1), user=attacker),
            # Attacker commented on victim PR right before sweep -> victim has newest updated_at and is listed last!
            _pr(103, SHA_1, victim_body, updated_at=t, user=victim),
        ]
        api_step = FakeSweepAPI(
            prs=prs_step,
            comments_by_pr={103: [_sticky_comment(victim_sticky)]},
            dispatch_runs=list(dispatch_history),
        )
        out_step = sweep.run_sweep(api_step, max_dispatches=1, now=t)
        assert len(out_step["dispatched"]) == 1
        d = out_step["dispatched"][0]
        if d["pr_number"] == 103:
            victim_dispatched_sweep = step
        dispatch_history.append(
            _run(d["pr_number"], d["head_sha"], d["body_hash"], conclusion="failure", created_at=t)
        )
    assert victim_dispatched_sweep == 3

    # Case C: per-author fallback to casefolded login when numeric user.id is absent
    prs_login = [
        _pr(201, SHA_1, user={"login": "AliceBio"}),
        _pr(202, SHA_1, user={"login": "alicebio"}),
        _pr(203, SHA_1, user={"login": "bob-bio"}),
    ]
    api_login = FakeSweepAPI(prs=prs_login)
    out_login = sweep.run_sweep(api_login, now=NOW)
    assert [d["pr_number"] for d in out_login["dispatched"]] == [201, 203]
    assert any(s == {"pr_number": 202, "reason": "author already dispatched this sweep"} for s in out_login["skipped"])


def test_run_report_ignores_spoofed_bot_id_and_creates_fresh_sticky() -> None:
    """G01: run_report must ignore comments whose numeric user.id != 41898282 and create a fresh sticky."""
    updated_ids: list[int] = []
    created_bodies: list[str] = []

    class FakeReportSpoofAPI:
        repo = "Harlan144/Agents4Bio"

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            return _pr(pr_number, SHA_1, "Paper: PMC1234567\n")

        def list_issue_labels(self, pr_number: int) -> list[str]:
            return []

        def remove_label(self, pr_number: int, label: str) -> None:
            pass

        def add_labels(self, pr_number: int, labels: list[str]) -> None:
            pass

        def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
            return [
                {
                    "id": 501,
                    "user": {"id": 99999999, "type": "Bot", "login": "github-actions[bot]"},
                    "body": f"{gate.STICKY_MARKER}\nspoofed bot id",
                },
                {
                    "id": 502,
                    "user": {"id": gate.GITHUB_ACTIONS_BOT_ID, "type": "User", "login": "github-actions[bot]"},
                    "body": f"{gate.STICKY_MARKER}\nspoofed user type",
                },
            ]

        def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
            updated_ids.append(comment_id)
            return {"id": comment_id}

        def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
            created_bodies.append(body)
            return {"id": 600}

    summary_b64 = gate.encode_summary(
        {"verdict": "fail", "mode": "new", "pmcid": "PMC1234567", "reasons": ["bad quote"], "body_hash": sweep.compute_body_hash("Paper: PMC1234567\n")}
    )
    gate.run_report(FakeReportSpoofAPI(), 88, "fail", SHA_1, "PMC1234567", summary_b64)  # type: ignore[arg-type]
    assert updated_ids == []
    assert len(created_bodies) == 1
    assert gate.STICKY_MARKER in created_bodies[0]


def test_non_cancelled_completed_conclusions_count_toward_cap() -> None:
    """Completed workflow_dispatch runs with timed_out / startup_failure count toward the 24h cap."""
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    api = FakeSweepAPI(
        prs=[_pr(90, SHA_1, body)],
        comments_by_pr={90: []},
        dispatch_runs=[
            _run(90, SHA_1, bh, conclusion="timed_out", created_at=NOW - timedelta(hours=2)),
            _run(90, SHA_1, bh, conclusion="startup_failure", created_at=NOW - timedelta(hours=1)),
        ],
    )
    out = sweep.run_sweep(api, now=NOW)
    assert out["dispatched"] == []
    assert "rerun cap reached for (pr, sha, body) (2/2 in 24h)" in out["skipped"][0]["reason"]
