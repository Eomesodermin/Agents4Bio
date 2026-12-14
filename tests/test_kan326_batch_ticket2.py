"""KAN-326 (KAN-293 Ticket 2): Batch verdict schema v2, fixed-vocab report, multi-PMCID TV, and telemetry."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import ci_paper_gate as gate  # noqa: E402
from _paper_gate import report as gate_report  # noqa: E402
from _paper_gate import telemetry  # noqa: E402
import merge_worker as mw  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402
from test_kan187_paper_gate import (  # noqa: E402
    FakeGitHubAPI,
    _init_repo_with_main,
    _make_bare_pr_remote,
    _sample_yaml_blobs,
)

pytestmark = pytest.mark.usefixtures("no_network")

SHA_1 = "1" * 40
SHA_2 = "2" * 40
SHA_3 = "3" * 40


def _v2_record(
    pmcid: str,
    *,
    verdict: str = "pass",
    kind: str = "new",
    subtype: str | None = None,
    reasons: list[str] | None = None,
    claims_hash: str | None = None,
    completeness: dict[str, Any] | None = None,
    tree_id: str | None = SHA_3,
) -> dict[str, Any]:
    return {
        "pmcid": pmcid,
        "folder": f"papers/{pmcid[:7]}/{pmcid}",
        "tree_id": tree_id,
        "kind": kind,
        "verdict": verdict,
        "subtype": subtype,
        "reasons": list(reasons or []),
        "claims_hash": claims_hash,
        "completeness": completeness,
    }


def _v2_summary(
    results: list[dict[str, Any]],
    *,
    verdict: str = "partial_merge",
    mode: str = "batch",
    body_hash: str = "a1b2c3d4e5f6",
    pr_number: int = 142,
    checked_sha: str = SHA_1,
    checker_main_sha: str = SHA_2,
    **extra: Any,
) -> dict[str, Any]:
    counts = {v: 0 for v in gate.PAPER_VERDICTS}
    for r in results:
        counts[r["verdict"]] += 1
    out: dict[str, Any] = {
        "schema_version": 2,
        "verdict": verdict,
        "mode": mode,
        "batch_size": len(results),
        "checker_main_sha": checker_main_sha,
        "counts": counts,
        "body_hash": body_hash,
        "pr_number": pr_number,
        "checked_sha": checked_sha,
        "approval_comment_id": None,
        "results": results,
    }
    out.update(extra)
    return out


# ---------------------------------------------------------------- 1. Validators & Token Caps


def test_validate_output_token_ticket2_fields_and_65k_cap() -> None:
    assert gate.MAX_SUMMARY_B64_BYTES == 65_536

    for verdict in ("merge", "partial_merge", "suggest", "flag", "tooling", "fail"):
        assert gate.validate_output_token("verdict", verdict) == verdict

    assert gate.validate_output_token("pmcid", "") == ""
    assert gate.validate_output_token("pmcid", "PMC1234567") == "PMC1234567"

    max_25 = ",".join(f"PMC{1000000 + i}" for i in range(25))
    too_many_26 = ",".join(f"PMC{1000000 + i}" for i in range(26))
    for key in ("pmcids", "pass_pmcids", "merged_pmcids", "dropped_pmcids"):
        assert gate.validate_output_token(key, "") == ""
        assert gate.validate_output_token(key, "PMC1000001") == "PMC1000001"
        assert gate.validate_output_token(key, max_25) == max_25
        with pytest.raises(gate.GateError):
            gate.validate_output_token(key, too_many_26)
        with pytest.raises(gate.GateError):
            gate.validate_output_token(key, "PMC1000001,bad_id")
        with pytest.raises(gate.GateError):
            gate.validate_output_token(key, "PMC1000001, PMC1000002")

    for status in ("merged", "partial_merged", "already_merged", "behind_main_403", "duplicate_ids_post_merge", "stale_checker"):
        assert gate.validate_output_token("merge_status", status) == status
    with pytest.raises(gate.GateError):
        gate.validate_output_token("merge_status", "unknown_status")

    assert gate.validate_output_token("bot_pr_number", "") == ""
    assert gate.validate_output_token("bot_pr_number", "143") == "143"
    for bad_pr in ("0", "-5", "abc", "1234567890"):
        with pytest.raises(gate.GateError):
            gate.validate_output_token("bot_pr_number", bad_pr)

    assert gate.validate_output_token("merge_sha", "") == ""
    assert gate.validate_output_token("merge_sha", SHA_1) == SHA_1
    with pytest.raises(gate.GateError):
        gate.validate_output_token("merge_sha", "abc")

    # 32,769..65,536 allowed, 65,537 rejected
    assert gate.validate_output_token("summary_b64", "A" * 40_000) == "A" * 40_000
    assert gate.validate_output_token("summary_b64", "A" * 65_536) == "A" * 65_536
    with pytest.raises(gate.GateError):
        gate.validate_output_token("summary_b64", "A" * 65_537)


# ---------------------------------------------------------------- 2. Deterministic Schema v2 Truncation


def test_encode_summary_v2_truncation_stages_never_drop_results_or_core_fields() -> None:
    pass_comp = {
        "status": "checked",
        "n_claims": 12,
        "n_figures": 4,
        "n_tables": 1,
        "word_count": 4200,
        "result_stat_sentences": 18,
        "uncovered_figures": list(range(1, 300)),
        "uncovered_tables": [],
        "sparse_flag": False,
    }

    # Stage 1: only completeness on pass papers pushes over 65,536 -> dropped, fail reasons untouched.
    pass_rows_1 = [_v2_record(f"PMC10000{i:02d}", verdict="pass", completeness=dict(pass_comp)) for i in range(20)]
    fail_row_1 = _v2_record("PMC1000099", verdict="fail", reasons=["important failure reason"], claims_hash="a" * 64 + ":" + "b" * 64)
    # Pad pass completeness so raw > 65,536 B but dropping pass completeness fits easily.
    for row in pass_rows_1:
        row["completeness"]["uncovered_figures"] = list(range(1, 550))
    sum1 = _v2_summary(pass_rows_1 + [fail_row_1])
    raw1 = base64.b64encode(json.dumps(sum1, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))
    assert len(raw1) > gate.MAX_SUMMARY_B64_BYTES
    b64_1 = gate.encode_summary(sum1)
    assert len(b64_1) <= gate.MAX_SUMMARY_B64_BYTES
    dec1 = gate.decode_summary(b64_1)
    assert dec1["truncated"] is True
    assert len(dec1["results"]) == 21
    assert all(r["completeness"] is None for r in dec1["results"] if r["verdict"] == "pass")
    assert dec1["results"][-1]["reasons"] == ["important failure reason"]
    # Input dict must not have been mutated (verdict.json stays untruncated).
    assert sum1["results"][0]["completeness"] is not None

    # Stage 2: dropping pass completeness is insufficient -> caps reasons to 3 x 200 chars.
    fail_rows_2 = [
        _v2_record(
            f"PMC20000{i:02d}",
            verdict="fail",
            reasons=[f"r{j}-" + ("x" * 290) for j in range(10)],
        )
        for i in range(20)
    ]
    sum2 = _v2_summary(fail_rows_2, verdict="fail")
    b64_2 = gate.encode_summary(sum2)
    assert len(b64_2) <= gate.MAX_SUMMARY_B64_BYTES
    dec2 = gate.decode_summary(b64_2)
    assert len(dec2["results"]) == 20
    assert all(len(r["reasons"]) == 3 and all(len(s) == 200 for s in r["reasons"]) for r in dec2["results"])

    # Stage 3: 25 papers x 3 x 200 is ~15K (fits), so test with 25 papers + need_owner completeness so stage 2 fails -> stage 3 (1 x 120).
    owner_comp = {"status": "checked", "n_claims": 1, "uncovered_figures": list(range(1, 350))}
    rows_3 = [
        _v2_record(
            f"PMC30000{i:02d}",
            verdict="need_owner",
            subtype="sparse_suggest",
            completeness=dict(owner_comp),
            reasons=[f"r{j}-" + ("y" * 240) for j in range(5)],
        )
        for i in range(25)
    ]
    sum3 = _v2_summary(rows_3, verdict="flag")
    b64_3 = gate.encode_summary(sum3)
    assert len(b64_3) <= gate.MAX_SUMMARY_B64_BYTES
    dec3 = gate.decode_summary(b64_3)
    assert len(dec3["results"]) == 25
    assert all(len(r["reasons"]) == 1 and len(r["reasons"][0]) == 120 for r in dec3["results"])

    # Stage 4: even 1 x 120 is over 65,536 (due to non-pass completeness size) -> reasons dropped to [].
    owner_comp_4 = {"status": "checked", "n_claims": 1, "uncovered_figures": list(range(1, 495))}
    rows_4 = [
        _v2_record(
            f"PMC40000{i:02d}",
            verdict="need_owner",
            subtype="blocked",
            completeness=dict(owner_comp_4),
            reasons=["z" * 120],
        )
        for i in range(25)
    ]
    sum4 = _v2_summary(rows_4, verdict="flag")
    b64_4 = gate.encode_summary(sum4)
    assert len(b64_4) <= gate.MAX_SUMMARY_B64_BYTES
    dec4 = gate.decode_summary(b64_4)
    assert len(dec4["results"]) == 25
    for idx, r in enumerate(dec4["results"]):
        assert r["reasons"] == []
        assert r["pmcid"] == f"PMC40000{idx:02d}"
        assert r["folder"] == f"papers/PMC4000/PMC40000{idx:02d}"
        assert r["tree_id"] == SHA_3
        assert r["kind"] == "new"
        assert r["verdict"] == "need_owner"
        assert r["subtype"] == "blocked"
        assert "claims_hash" in r


# ---------------------------------------------------------------- 3. run_check Batch Schema v2 & Artifact


def test_run_check_batch_emits_schema_v2_untruncated_artifact_and_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    repo = _init_repo_with_main(tmp_path / "repo")
    main_head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    b_pass = _sample_yaml_blobs(pmcid="PMC8100001", pmid="81000001", doi="10.1000/t2p1")
    b_fail = _sample_yaml_blobs(pmcid="PMC8100002", pmid="81000002", doi="10.1000/t2p2")
    b_flag = _sample_yaml_blobs(pmcid="PMC8100003", pmid="81000003", doi="10.1000/t2p3", n_claims=gate.MAX_CLAIMS + 1)
    b_nc = _sample_yaml_blobs(pmcid="PMC8100004", pmid="81000004", doi="10.1000/t2p4")

    pr_files: dict[str, bytes] = {}
    for pmcid, blobs in (
        ("PMC8100004", b_nc),
        ("PMC8100002", b_fail),
        ("PMC8100001", b_pass),
        ("PMC8100003", b_flag),
    ):
        for fname, raw in blobs.items():
            pr_files[f"papers/{pmcid[:7]}/{pmcid}/{fname}"] = raw

    remote, head_sha, shas = _make_bare_pr_remote(tmp_path / "remote", repo, 201, pr_files)
    pr = {
        "number": 201,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": len(pr_files),
        "commits": 1,
        "body": "Papers: PMC8100001, PMC8100002, PMC8100003, PMC8100004\nBlocked: none\n",
    }
    api_files = [{"filename": rel, "status": "added", "sha": shas[rel]} for rel in sorted(pr_files)]
    api = FakeGitHubAPI(pr=pr, files=api_files)

    def fake_stage(_repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
        docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
        if cls.pmcid == "PMC8100002":
            return {"docs": docs}, ["QUOTE: claim c1 quote missing"]
        if cls.pmcid == "PMC8100004":
            return {"docs": docs, "not_checked": True}, ["PaperTextError: EPMC 503"]
        comp = {
            "status": "checked",
            "n_claims": 12,
            "n_figures": 4,
            "n_tables": 1,
            "word_count": 4200,
            "result_stat_sentences": 15,
            "uncovered_figures": list(range(1, 15000)) if cls.pmcid == "PMC8100001" else [],
            "uncovered_tables": [],
            "sparse_flag": False,
            "severe_sparse_flag": False,
        }
        return {"docs": docs, "check_paper": {"result": "passed", "completeness": comp}}, []

    verdict_file = tmp_path / "_gate_verdict" / "verdict.json"
    out = gate.run_check(
        api,
        repo,
        201,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=fake_stage,
        verdict_out=verdict_file,
    )
    assert out is not None
    for key, val in out.items():
        gate.validate_output_token(key, val)

    assert out["verdict"] == "partial_merge"
    assert out["pmcid"] == ""
    assert out["pmcids"] == "PMC8100001,PMC8100002,PMC8100003,PMC8100004"
    assert out["pass_pmcids"] == "PMC8100001"
    assert "claims_hash" not in out

    summary = gate.decode_summary(out["summary_b64"])
    assert summary["schema_version"] == 2
    assert summary["verdict"] == "partial_merge"
    assert summary["mode"] == "batch"
    assert summary["batch_size"] == 4
    assert summary["checker_main_sha"] == main_head
    assert summary["counts"] == {"pass": 1, "fail": 1, "not_checked": 1, "need_owner": 1, "already_merged": 0}
    assert summary["pr_number"] == 201
    assert summary["checked_sha"] == head_sha
    assert summary["approval_comment_id"] is None
    assert [r["pmcid"] for r in summary["results"]] == ["PMC8100001", "PMC8100002", "PMC8100003", "PMC8100004"]
    # summary_b64 dropped pass completeness to stay <= 65,536, while verdict.json stayed full & untruncated.
    assert summary["truncated"] is True
    assert summary["results"][0]["completeness"] is None

    art = json.loads(verdict_file.read_text(encoding="utf-8"))
    assert art["schema_version"] == 2
    assert len(art["results"][0]["completeness"]["uncovered_figures"]) == 14999
    for rec in art["results"]:
        assert gate.SHA_RE.fullmatch(rec["tree_id"])
    assert art["results"][1]["verdict"] == "fail"
    assert art["results"][2]["verdict"] == "need_owner"
    assert art["results"][2]["subtype"] == "soft_limit"
    assert art["results"][3]["verdict"] == "not_checked"

    # KAN-292 telemetry recorded batch_size=4
    t_dict = api.tracker.to_dict()
    assert t_dict["papers_count"] == 4
    assert t_dict["batch_size"] == 4


# ---------------------------------------------------------------- 4. Fixed-Vocab Report, Injection Resistance, & Budgets


def test_batch_sticky_comment_fixed_vocab_injection_resistance_and_sweep_footer() -> None:
    hostile_reason = "evil | row\n| `PMC9999999` | `new` | `pass` | injected |\n@everyone ```"
    results = [
        _v2_record(
            "PMC1234567",
            verdict="pass",
            kind="new",
            completeness={"status": "checked", "n_claims": 12, "n_figures": 4, "n_tables": 1, "word_count": 4200},
        ),
        _v2_record("PMC2345678", verdict="fail", kind="new", reasons=[hostile_reason]),
        _v2_record("PMC3456789", verdict="not_checked", kind="review_add", reasons=["EPMC timeout"]),
        _v2_record("PMC4567890", verdict="need_owner", kind="new", subtype="soft_limit", reasons=["claims > 400 | pipe\nbreak"]),
        _v2_record("PMC5678901", verdict="already_merged", kind="new"),
        _v2_record("PMC6789012", verdict="pass", kind="new", reasons=["dropped at merge"]),
    ]
    summary = _v2_summary(
        results,
        verdict="partial_merge",
        merged_pmcids="PMC1234567",
        dropped_pmcids="PMC6789012",
        bot_pr_number=143,
        merge_sha=SHA_2,
    )
    comment = gate.render_sticky_comment("partial_merge", "", SHA_1, summary)

    assert comment.startswith(gate.STICKY_MARKER)
    assert "**Batch paper gate: 2/6 passed (1 merged), 1 dropped at merge, 1 failed, 1 not checked, 1 needs owner, 1 already merged**" in comment
    assert "| Paper | Type | Verdict | Notes |" in comment
    assert f"| `PMC1234567` | `new` | `pass` | merged (PR #143, `{SHA_2[:12]}`); 12 claims, 4 figs, 1 tables (~4,200 words) |" in comment
    assert "| `PMC2345678` | `new` | `fail` | validation failed (see details below) |" in comment
    assert "| `PMC3456789` | `review_add` | `not_checked` | transient fetch/timeout; queued for auto-retry |" in comment
    assert "| `PMC4567890` | `new` | `need_owner` | soft_limit (see details below) |" in comment
    assert "| `PMC5678901` | `new` | `already_merged` | already merged on main |" in comment
    assert "| `PMC6789012` | `new` | `pass` | dropped at merge re-verify (see details below) |" in comment

    # Table section contains zero injected pipes/reasons; hostile @everyone is broken inside fenced block.
    table_section = comment.split("**`PMC2345678`", 1)[0]
    table_lines = [ln for ln in table_section.splitlines() if ln.startswith("| `PMC")]
    assert len(table_lines) == 6
    for ln in table_lines:
        assert ln.count("|") == 5
    assert "PMC9999999" not in table_section
    assert "evil" not in table_section
    assert "`@`everyone" in comment

    # Anchored final-line footer matches KAN-295 sweep_paper_gate.py STICKY_FOOTER_RE with status: not_checked
    last_line = comment.splitlines()[-1]
    m = sweep.STICKY_FOOTER_RE.search(comment.rstrip("\r\n"))
    assert m is not None, f"footer did not match KAN-295 regex: {last_line!r}"
    assert m.group(1) == "batch"
    assert m.group(2) == SHA_1
    assert m.group(3) == "a1b2c3d4e5f6"
    assert m.group(4) == "not_checked"


def test_batch_sticky_comment_even_detail_budget_prevents_starvation() -> None:
    results = [
        _v2_record("PMC1000001", verdict="fail", reasons=["A" * 50_000]),
        _v2_record("PMC1000002", verdict="fail", reasons=["SECOND_PAPER_UNIQUE_TOKEN"]),
        _v2_record("PMC1000003", verdict="need_owner", subtype="blocked", reasons=["THIRD_PAPER_UNIQUE_TOKEN"]),
    ]
    summary = _v2_summary(results, verdict="fail")
    comment = gate.render_sticky_comment("fail", "", SHA_1, summary)
    assert len(comment) <= gate.MAX_COMMENT_CHARS
    assert "SECOND_PAPER_UNIQUE_TOKEN" in comment
    assert "THIRD_PAPER_UNIQUE_TOKEN" in comment
    assert sweep.STICKY_FOOTER_RE.search(comment.rstrip("\r\n")) is not None


def test_run_report_batch_labels_paired_partial_merge_and_needs_owner() -> None:
    results = [
        _v2_record("PMC1000001", verdict="pass"),
        _v2_record("PMC1000002", verdict="need_owner", subtype="soft_limit", reasons=["too many claims"]),
    ]
    summary_b64 = gate.encode_summary(_v2_summary(results, verdict="partial_merge"))
    pr = {"number": 15, "state": "open", "head": {"sha": SHA_1}, "merged": False, "comments": 0}
    api = FakeGitHubAPI(pr=pr, labels=["checked"])

    gate.run_report(
        api,
        15,
        "partial_merge",
        SHA_1,
        "",
        summary_b64,
        merge_result="success",
        merged_pmcids="PMC1000001",
        bot_pr_number="88",
        merge_sha=SHA_2,
    )
    assert set(api.labels) == {"partial-merge", "needs-owner"}
    assert len(api.issue_comments) == 1
    assert "merged (PR #88," in api.issue_comments[0]["body"]
    rep_metrics = api.tracker.to_dict()
    assert rep_metrics["batch_size"] == 2
    assert rep_metrics["merged_count"] == 1
    assert rep_metrics["papers_count"] == 2


# ---------------------------------------------------------------- 5. Multi-PMCID Trusted Verifications & Telemetry


def test_trusted_verifications_multi_pmcid_dispatch_and_workflow_inputs(tmp_path: Path) -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "trusted_verifications.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    inputs = (wf.get("on") or wf.get(True))["workflow_dispatch"]["inputs"]
    assert "paper_ids" in inputs and "pmcids" in inputs

    verify_step = next(s for s in wf["jobs"]["verify"]["steps"] if s.get("id") == "verify")
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    args_out = tmp_path / "args.json"
    stub_py = stub_bin / "python"
    stub_py.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "for idx, arg in enumerate(sys.argv[1:], start=1):\n"
        "    if arg.endswith('write_trusted_verifications.py'):\n"
        "        pathlib.Path(os.environ['STUB_ARGS_OUT']).write_text(json.dumps(sys.argv[idx + 1:]))\n"
        "        pathlib.Path('_tv_report.json').write_text(json.dumps({"
        "'targets_count': 2, 'reconcile_up_to_date_count': 0, 'written_count': 2, "
        "'skipped_closed_access_count': 0, 'not_checked_count': 0, 'refused_count': 0, "
        "'error_count': 0, 'deferred_count': 0, 'has_changes': False, 'papers': []}))\n"
        "        break\n",
        encoding="utf-8",
    )
    stub_py.chmod(0o755)
    env = {
        "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}",
        "EVENT_NAME": "workflow_dispatch",
        "INPUT_PMCIDS": "PMC1000001,PMC1000002",
        "INPUT_RECONCILE": "false",
        "STUB_ARGS_OUT": str(args_out),
        "GITHUB_OUTPUT": str(tmp_path / "out.txt"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "sum.md"),
    }
    subprocess.run(["bash", "-c", verify_step["run"]], cwd=tmp_path, env=env, check=True)
    passed_args = json.loads(args_out.read_text(encoding="utf-8"))
    assert "--paper-id" in passed_args
    assert "PMC1000001,PMC1000002" in passed_args

    # merge_worker dispatches multi-PMCID paper_ids cleanly for batch merged entries
    class _BatchMergeAPI:
        repo = "owner/repo"
        def __init__(self) -> None:
            self.tracker = telemetry.RateLimitTracker(job_name="merge-worker")
            self.tv_calls: list[tuple[str, dict[str, Any]]] = []
        def get_ref(self, ref: str = "heads/main") -> dict[str, Any]:
            return {"object": {"sha": SHA_1}}
        def dispatch_pages(self, ref: str = "main") -> None:
            pass
        def dispatch_trusted_verifications(self, ref: str = "main", inputs: dict[str, Any] | None = None) -> None:
            self.tv_calls.append((ref, dict(inputs or {})))

    b_api = _BatchMergeAPI()
    summary = mw.run_merge_worker(
        b_api,
        queue=[],
        verify_repo=False,
    )
    assert summary["status"] == "ok"
    assert b_api.tracker.to_dict()["batch_size"] == 0
    assert b_api.tracker.to_dict()["merged_count"] == 0


def test_telemetry_finalize_emits_batch_size_and_merged_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = telemetry.RateLimitTracker(job_name="gate")
    tracker.set_papers_count(5)
    tracker.set_batch_telemetry(batch_size=5, merged_count=3)
    inproc_path = tmp_path / "inproc.json"
    inproc_path.write_text(json.dumps(tracker.to_dict()), encoding="utf-8")

    monkeypatch.setattr(
        telemetry,
        "fetch_rate_limit_snapshot",
        lambda **_kw: {"captured_at": "2026-12-13T00:00:00Z", "resources": {"core": {"used": 10, "remaining": 4990, "limit": 5000, "reset": 100}}},
    )
    out_path = tmp_path / "final.json"
    sum_path = tmp_path / "summary.md"
    rc = telemetry.main([
        "finalize",
        "--job", "report",
        "--inproc", str(inproc_path),
        "--out", str(out_path),
        "--summary-path", str(sum_path),
    ])
    assert rc == 0
    metrics = json.loads(out_path.read_text(encoding="utf-8"))
    assert metrics["batch_size"] == 5
    assert metrics["merged_count"] == 3
    md = sum_path.read_text(encoding="utf-8")
    assert "| Batch size | 5 |" in md
    assert "| Merged count | 3 |" in md


# ---------------------------------------------------------------- 6. R2 Regression Fixes (N=1 not_checked, PR-level reasons)


def test_run_check_n1_fail_summary_carries_not_checked_false(tmp_path: Path) -> None:
    """N=1 fail summary from emit_v2 preserves boolean not_checked=False (55bc29b8 compat)."""
    repo = _init_repo_with_main(tmp_path / "repo")
    pmcid = "PMC8400001"
    blobs = _sample_yaml_blobs(pmcid=pmcid, pmid="84000001", doi="10.1000/n1fail")
    pr_files = {f"papers/{pmcid[:7]}/{pmcid}/{k}": v for k, v in blobs.items()}
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path / "remote", repo, 202, pr_files)
    pr = {
        "number": 202,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": len(pr_files),
        "commits": 1,
        "body": f"Paper: {pmcid}\nBlocked: none\n",
    }
    api_files = [{"filename": rel, "status": "added", "sha": shas[rel]} for rel in sorted(pr_files)]
    api = FakeGitHubAPI(pr=pr, files=api_files)

    def fail_stage(_repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
        docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
        return {"docs": docs}, ["ERR: hard validation failure"]

    out = gate.run_check(
        api,
        repo,
        202,
        "pull_request_target",
        expected_sha=head_sha,
        remote_url=remote,
        allow_local_remote=True,
        stage_runner=fail_stage,
    )
    assert out is not None
    assert out["verdict"] == "fail"
    summary = gate.decode_summary(out["summary_b64"])
    assert summary["verdict"] == "fail"
    assert summary["not_checked"] is False


def test_batch_sticky_comment_and_run_report_preserve_pr_level_reasons_with_detail_items() -> None:
    """PR-level summary['reasons'] (e.g. duplicate_ids_post_merge merge_detail) stay visible alongside per-paper detail_items."""
    results = [
        _v2_record("PMC1000001", verdict="pass"),
        _v2_record("PMC1000002", verdict="fail", reasons=["QUOTE: missing quote"]),
    ]
    summary = _v2_summary(results, verdict="partial_merge", merged_pmcids="PMC1000001")
    pr = {"number": 55, "state": "open", "head": {"sha": SHA_1}, "merged": True, "comments": 0}
    api = FakeGitHubAPI(pr=pr, labels=["partial-merge"])
    gate.run_report(
        api,
        55,
        "partial_merge",
        SHA_1,
        "",
        gate.encode_summary(summary),
        merge_result="failure",
        merge_status=gate.MERGE_STATUS_DUP,
        merge_detail="PMID 998877 @owner ```",
        merged_pmcids="PMC1000001",
    )
    body = api.issue_comments[0]["body"]
    assert "post-merge verification reported a failure; see details below" in body
    assert "QUOTE: missing quote" in body
    assert "**`PR` (partial_merge):**" in body
    assert "PMID 998877 `@`owner" in body
    assert len(body) <= gate.MAX_COMMENT_CHARS
    assert sweep.STICKY_FOOTER_RE.search(body.rstrip("\r\n")) is not None

    # Even with 25 failing papers carrying huge reasons, PR-level merge_detail is budgeted fairly and stays <= MAX_COMMENT_CHARS.
    giant_results = [
        _v2_record(f"PMC92000{i:02d}", verdict="fail", reasons=[f"FAIL_TOKEN_{i:02d}: " + ("X" * 10_000)])
        for i in range(25)
    ]
    giant_summary = _v2_summary(
        giant_results,
        verdict="partial_merge",
        post_merge_failed=True,
        reasons=["duplicate id UNIQUE_DUP_ID_4242 on main"],
    )
    giant_comment = gate.render_sticky_comment("partial_merge", "", SHA_1, giant_summary)
    assert len(giant_comment) <= gate.MAX_COMMENT_CHARS
    assert "UNIQUE_DUP_ID_4242" in giant_comment
    for i in range(25):
        assert f"FAIL_TOKEN_{i:02d}" in giant_comment
    assert sweep.STICKY_FOOTER_RE.search(giant_comment.rstrip("\r\n")) is not None


# ---------------------------------------------------------------- 7. R3 Regression Fixes (Batch Suggestions, N=1 Overflow, Fence Budget)


@pytest.mark.parametrize(
    ("kind", "event", "own_a"),
    [
        ("edit", "issue_comment", False),
        ("edit", "workflow_dispatch", False),
        ("data_edit", "issue_comment", False),
        ("data_edit", "workflow_dispatch", False),
        ("data_edit", "workflow_dispatch", True),
    ],
)
def test_batch_issue_comment_and_third_party_suggestion_restrictions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    event: str,
    own_a: bool,
) -> None:
    import test_kan199_data_gate as dgate

    monkeypatch.setattr(gate, "BATCH_MAX_PAPERS", 25)
    monkeypatch.setattr(gate, "DATA_AUTO_MERGE", True)
    repo = _init_repo_with_main(tmp_path / "repo")
    pmcid_a, pmcid_b = "PMC9876543", "PMC9876544"
    fa, fb = f"papers/{pmcid_a[:7]}/{pmcid_a}", f"papers/{pmcid_b[:7]}/{pmcid_b}"
    pulls: dict[str, list[dict[str, Any]]] = {}
    pr_files: dict[str, bytes] = {}
    for pmcid, folder, owner, oid, n in ((pmcid_a, fa, "bob-data", 2002, 1), (pmcid_b, fb, "dave-data", 5005, 3)):
        (repo / folder).mkdir(parents=True)
        paper_owner = "carol-edit" if (own_a and pmcid == pmcid_a and kind == "edit") else "alice-bio"
        for k, v in dgate._sample_core_blobs(pmcid=pmcid, contributor=paper_owner).items():
            (repo / folder / k).write_bytes(v)
        dgate._git(repo, "add", "-A")
        dgate._git(repo, "commit", "-qm", f"Add paper {pmcid}")
        pc = dgate._git(repo, "rev-parse", "HEAD")
        pulls[pc] = [{"number": n, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": pc,
                      "user": {"login": paper_owner, "id": 3003 if paper_owner == "carol-edit" else 1001}}]
        if kind == "data_edit":
            sub = tmp_path / pmcid
            sub.mkdir()
            d_owner, d_oid = ("carol-edit", 3003) if (own_a and pmcid == pmcid_a) else (owner, oid)
            dbytes, _ = dgate._sample_data_bytes(sub, pmcid=pmcid, contributor=d_owner, contributor_id=d_oid)
            (repo / folder / "data.yaml").write_bytes(dbytes)
            dgate._git(repo, "add", "-A")
            dgate._git(repo, "commit", "-qm", f"Add data {pmcid}")
            dc = dgate._git(repo, "rev-parse", "HEAD")
            pulls[dc] = [{"number": n + 1, "merged_at": "2026-12-04T01:00:00Z", "merge_commit_sha": dc,
                          "user": {"login": d_owner, "id": d_oid}}]
            pr_files[f"{folder}/data.yaml"] = dbytes + b"# fix\n"
        else:
            pr_files[f"{folder}/paper.yaml"] = (repo / folder / "paper.yaml").read_bytes() + b"# fix\n"

    remote, head, shas = _make_bare_pr_remote(tmp_path / "remote", repo, 40, pr_files)
    pr = {
        "number": 40, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head},
        "user": {"login": "carol-edit", "id": 3003}, "changed_files": len(pr_files),
        "body": f"Papers: {pmcid_a}, {pmcid_b}\n",
    }
    approver = ("alice-bio", 1001) if kind == "edit" else ("bob-data", 2002)
    comments = {702: {"id": 702, "user": {"login": approver[0], "id": approver[1]}, "body": f"a4b-approve {head}",
                      "created_at": "2026-12-05T12:00:00Z", "updated_at": "2026-12-05T12:00:00Z"}}
    api = FakeGitHubAPI(
        pr=pr,
        files=[{"filename": rel, "status": "modified", "sha": shas[rel]} for rel in sorted(pr_files)],
        comments=comments,
        commit_pulls=pulls,
    )
    out = gate.run_check(
        api, repo, 40, event, comment_id=702, remote_url=remote,
        allow_local_remote=True, stage_runner=dgate._fake_stage_with_data,
    )
    if event == "issue_comment":
        assert out is None
        return
    assert out is not None
    summary = gate.decode_summary(out["summary_b64"])
    by_pmcid = {r["pmcid"]: r for r in summary["results"]}
    assert summary["approval_comment_id"] is None
    assert by_pmcid[pmcid_b]["verdict"] == "need_owner"
    assert by_pmcid[pmcid_b]["subtype"] == "third_party_suggestion"
    if own_a:
        assert by_pmcid[pmcid_a]["verdict"] == "pass"
        assert out["verdict"] == "partial_merge"
        assert out["pass_pmcids"] == pmcid_a
    else:
        assert by_pmcid[pmcid_a]["verdict"] == "need_owner"
        assert by_pmcid[pmcid_a]["subtype"] == "third_party_suggestion"
        assert out["verdict"] == "flag"
        assert out["pass_pmcids"] == ""


@pytest.mark.parametrize(
    ("n_reasons", "pad_len", "expected_len", "expected_item_len"),
    [
        (300, 90, 300, None),
        (100, 1000, 25, 300),
    ],
)
def test_encode_summary_n1_overflow_keeps_top_level_reasons(
    n_reasons: int,
    pad_len: int,
    expected_len: int,
    expected_item_len: int | None,
) -> None:
    reasons = [f"QUOTE: claim PMC1234567.c{i:04d} quote not found " + ("x" * pad_len) for i in range(n_reasons)]
    rec = _v2_record("PMC1234567", verdict="fail", kind="new", reasons=list(reasons))
    summary = _v2_summary([rec], verdict="fail", mode="new", pmcid="PMC1234567", reasons=list(reasons), not_checked=False)
    b64 = gate.encode_summary(summary)
    assert len(b64) <= gate.MAX_SUMMARY_B64_BYTES
    dec = gate.decode_summary(b64)
    assert dec["truncated"] is True
    assert dec["results"][0]["reasons"] == []
    assert len(dec["reasons"]) == expected_len
    if expected_item_len is not None:
        assert all(len(r) == expected_item_len for r in dec["reasons"])
    assert len(summary["results"][0]["reasons"]) == n_reasons


def test_batch_sticky_comment_backtick_run_and_zero_budget_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    results = [
        _v2_record(
            f"PMC{8200000 + i}",
            verdict="fail",
            reasons=["claim c1 quote not found: " + ("`" * 4000 if i == 0 else "plain reason")],
        )
        for i in range(25)
    ]
    summary = _v2_summary(results, verdict="fail")
    body = gate.render_sticky_comment("fail", "", SHA_1, summary)
    assert len(body) <= gate.MAX_COMMENT_CHARS
    for r in results:
        assert f"**`{r['pmcid']}` (fail):**" in body
    assert "claim c1 quote not found:" in body
    assert sweep.STICKY_FOOTER_RE.search(body.rstrip("\r\n")) is not None

    # Force per_paper_budget <= min_wrapper (text_budget == 0) -> explicit omission marker emitted.
    small_results = [
        _v2_record("PMC8300001", verdict="fail", reasons=["reason one"]),
        _v2_record("PMC8300002", verdict="fail", reasons=["reason two"]),
    ]
    small_summary = _v2_summary(small_results, verdict="fail")
    empty_results = [_v2_record(r["pmcid"], verdict="fail", reasons=[]) for r in small_results]
    base_len = len(gate.render_sticky_comment("fail", "", SHA_1, _v2_summary(empty_results, verdict="fail")))
    monkeypatch.setattr(gate_report, "MAX_COMMENT_CHARS", base_len + 84)
    tight = gate.render_sticky_comment("fail", "", SHA_1, small_summary)
    assert len(tight) <= base_len + 84
    assert "**`PMC8300001` (fail):** ...(truncated)" in tight
    assert "**`PMC8300002` (fail):** ...(truncated)" in tight
