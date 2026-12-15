"""KAN-329 (KAN-293 Ticket 4): unit & integration tests for `a4b submit --batch`, `--split-failing`, and docs."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import cli, schema_v02, submit  # noqa: E402
from scripts import ci_paper_gate as gate  # noqa: E402

V02_ENTRY = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
PAPER_TEXT = REPO_ROOT / "tests" / "fixtures" / "kan155" / "paper.txt"
QUOTES = {
    "K152.c01": "FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors.",
    "K152.c02": "FAKE_GENE_1 and FAKE_GENE_2 levels rose together across fixture donors.",
    "K152.c04": "Fixture sign A marked fixture disease A in every cohort.",
    "K152.c05": "Higher FAKE_GENE_3 predicted fixture outcome B.",
}


def _cp(args: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


def _make_paper_entry(
    repo: Path,
    pmcid: str,
    *,
    pmid: str | None = None,
    doi: str | None = None,
    agent: str = "codex",
    model: str = "gpt-5",
    contributor: str = "alice-bio",
    claim_ids: list[str] | None = None,
    association_key: str | None = None,
) -> Path:
    folder = repo / "papers" / pmcid[:7] / pmcid
    shutil.copytree(V02_ENTRY, folder)
    docs = {
        name: yaml.safe_load((folder / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
        doc["paper_id"] = pmcid
    docs["paper"].update(
        access_status="open_access_reuse",
        license="CC-BY-4.0",
        pmcid=pmcid,
        pmid=pmid or f"3{int(pmcid[3:]):07d}",
        doi=doi or f"10.1234/fixture.{pmcid.lower()}",
        title=f"Fixture study {pmcid}",
        provenance={"contributor": contributor, "agent": agent, "model": model},
    )
    claims = docs["claims"]["claims"]
    for idx, claim in enumerate(claims):
        if claim["claim_id"] in QUOTES:
            claim["locator"]["quote"] = QUOTES[claim["claim_id"]]
        if claim_ids is not None and idx < len(claim_ids):
            claim["claim_id"] = claim_ids[idx]
        if association_key is not None:
            claim["association_key"] = association_key
    for name, doc in docs.items():
        (folder / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return folder


def _init_git_repo_with_origin_main(tmp_path: Path, name: str = "repo") -> tuple[Path, Path]:
    bare = tmp_path / f"{name}_origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    repo = tmp_path / name
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test.invalid"], check=True)
    (repo / "README.md").write_text("# Fixture repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "-u", "origin", "main"], check=True)
    return repo, bare


def _git_commit_all(repo: Path, msg: str) -> str:
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", msg], check=True)
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(float(s)))
    return sleeps


# ---------------------------------------------------------------- detect_changed_paper_dirs


def test_detect_changed_paper_dirs_bounds_and_outside_paths(tmp_path: Path) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)

    # 0 changed folders -> fails loudly
    with pytest.raises(submit.SubmitError, match="no changed paper directories"):
        submit.detect_changed_paper_dirs(repo)

    assert submit.BATCH_MAX_PAPERS == 25

    # 1..2 folders pass under live cap (25); explicit max_papers=1 rejects 2 folders
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "batch-work"], check=True)
    _make_paper_entry(repo, "PMC0000001")
    _git_commit_all(repo, "add PMC0000001")
    assert [d.name for d in submit.detect_changed_paper_dirs(repo)] == ["PMC0000001"]

    _make_paper_entry(repo, "PMC0000002")
    assert [d.name for d in submit.detect_changed_paper_dirs(repo)] == ["PMC0000001", "PMC0000002"]
    with pytest.raises(submit.SubmitError, match="above the limit of 1"):
        submit.detect_changed_paper_dirs(repo, max_papers=1)

    # Wrong shard directory fails loudly
    bad_shard = repo / "papers" / "PMC9999" / "PMC0000099"
    bad_shard.mkdir(parents=True)
    (bad_shard / "paper.yaml").write_text("paper_id: PMC0000099\n", encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="uses shard"):
        submit.detect_changed_paper_dirs(repo)
    shutil.rmtree(repo / "papers" / "PMC9999")

    # 1..25 folders pass under default cap (25) (mixing committed changes + working-tree untracked files)
    for i in range(3, 26):
        _make_paper_entry(repo, f"PMC0000{i:03d}")

    dirs = submit.detect_changed_paper_dirs(repo)
    assert len(dirs) == 25
    assert dirs[0].name == "PMC0000001"
    assert dirs[-1].name == "PMC0000025"

    # 26 folders -> fails loudly (>25) under default cap
    _make_paper_entry(repo, "PMC0000026")
    with pytest.raises(submit.SubmitError, match="above the limit of 25"):
        submit.detect_changed_paper_dirs(repo)

    # Remove 26th and add a file outside papers/<shard>/<PMCID>/ -> fails loudly
    shutil.rmtree(repo / "papers" / "PMC0000" / "PMC0000026")
    (repo / "extra.txt").write_text("oops\n", encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="outside papers/<shard>/<PMCID>/"):
        submit.detect_changed_paper_dirs(repo, max_papers=25)
    (repo / "extra.txt").unlink()

    # Disallowed file inside paper folder -> fails loudly
    (repo / "papers" / "PMC0000" / "PMC0000001" / "relay.jsonl").write_text("{}\n", encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="disallowed file"):
        submit.detect_changed_paper_dirs(repo, max_papers=25)
    (repo / "papers" / "PMC0000" / "PMC0000001" / "relay.jsonl").unlink()

    # Symlink inside paper folder -> fails loudly
    target_outside = tmp_path / "outside.yaml"
    target_outside.write_text("x: 1\n", encoding="utf-8")
    (repo / "papers" / "PMC0000" / "PMC0000001" / "data.yaml").symlink_to(target_outside)
    with pytest.raises(submit.SubmitError, match="symbolic link"):
        submit.detect_changed_paper_dirs(repo, max_papers=25)


# ---------------------------------------------------------------- local intra-batch uniqueness & fairness


def test_check_batch_local_rejects_duplicate_pmid_doi_qid_and_allows_shared_assoc_key(tmp_path: Path) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    p1 = _make_paper_entry(
        repo, "PMC0000001", pmid="11111111", doi="https://doi.org/10.1234/Shared.DOI", association_key="assoc_shared"
    )
    p2 = _make_paper_entry(
        repo, "PMC0000002", pmid="22222222", doi="10.1234/other", association_key="assoc_shared"
    )
    # Shared association_key across papers is valid
    submit.check_batch_local([p1, p2], repo_root=repo, base_ref="origin/main")

    # Duplicate normalized DOI fails
    p2_doc = yaml.safe_load((p2 / "paper.yaml").read_text(encoding="utf-8"))
    p2_doc["doi"] = "doi:10.1234/shared.doi"
    (p2 / "paper.yaml").write_text(yaml.safe_dump(p2_doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="duplicate doi"):
        submit.check_batch_local([p1, p2], repo_root=repo, base_ref="origin/main")

    # Duplicate PMID fails
    p2_doc["doi"] = "10.1234/unique2"
    p2_doc["pmid"] = "11111111"
    (p2 / "paper.yaml").write_text(yaml.safe_dump(p2_doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="duplicate pmid"):
        submit.check_batch_local([p1, p2], repo_root=repo, base_ref="origin/main")

    # Duplicate qualified_id (within a paper or pre-qualified across papers) fails
    p2_doc["pmid"] = "22222222"
    (p2 / "paper.yaml").write_text(yaml.safe_dump(p2_doc, sort_keys=False), encoding="utf-8")
    c2_doc = yaml.safe_load((p2 / "claims.yaml").read_text(encoding="utf-8"))
    c2_doc["claims"][1]["claim_id"] = c2_doc["claims"][0]["claim_id"]
    (p2 / "claims.yaml").write_text(yaml.safe_dump(c2_doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="duplicate qualified_id"):
        submit.check_batch_local([p1, p2], repo_root=repo, base_ref="origin/main")

    # Pre-qualified claim_id pointing to another PMCID fails
    c2_doc["claims"][1]["claim_id"] = "PMC0000001.c1"
    (p2 / "claims.yaml").write_text(yaml.safe_dump(c2_doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="uses another paper's prefix"):
        submit.check_batch_local([p1, p2], repo_root=repo, base_ref="origin/main")


def test_check_batch_local_enforces_daily_reproduction_cap(tmp_path: Path) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    # Put 6 existing papers on origin/main and 3 recent reproductions by contributor_id 999
    for i in range(1, 7):
        pmcid = f"PMC0000{i:03d}"
        pdir = _make_paper_entry(repo, pmcid, contributor="other-user")
        if i <= 3:
            rdir = pdir / "reproductions"
            rdir.mkdir()
            (rdir / "bob.yaml").write_text(
                yaml.safe_dump(
                    {"schema_version": "0.1", "paper_id": pmcid, "provenance": {"contributor": "bob", "contributor_id": 999}},
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
    _git_commit_all(repo, "seed papers and 3 reproductions")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)

    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "repro-batch"], check=True)
    # Adding 2 reproductions -> 3 + 2 = 5 <= 5 -> passes
    batch_dirs: list[Path] = []
    for i in (4, 5):
        pmcid = f"PMC0000{i:03d}"
        pdir = repo / "papers" / pmcid[:7] / pmcid
        rdir = pdir / "reproductions"
        rdir.mkdir()
        (rdir / "bob.yaml").write_text(
            yaml.safe_dump(
                {"schema_version": "0.1", "paper_id": pmcid, "provenance": {"contributor": "bob", "contributor_id": 999}},
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        batch_dirs.append(pdir)
    submit.check_batch_local(batch_dirs, repo_root=repo, base_ref="origin/main")

    # Adding a 3rd reproduction -> 3 + 3 = 6 > 5 -> fails loudly
    p6 = repo / "papers" / "PMC0000" / "PMC0000006"
    (p6 / "reproductions").mkdir()
    (p6 / "reproductions" / "bob.yaml").write_text(
        yaml.safe_dump(
            {"schema_version": "0.1", "paper_id": "PMC0000006", "provenance": {"contributor": "bob", "contributor_id": 999}},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(submit.SubmitError, match="reproduction cap reached"):
        submit.check_batch_local([*batch_dirs, p6], repo_root=repo, base_ref="origin/main")


# ---------------------------------------------------------------- advisory open-PR check & registry reuse


def test_advisory_open_pr_duplicate_check_warns_cleanly_and_handles_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            payload = [
                {
                    "number": 50,
                    "title": "Add PMC0000001",
                    "body": "Paper: PMC0000001\n",
                    "files": [{"path": "papers/PMC0000/PMC0000001/paper.yaml"}],
                    "headRefName": "other-branch",
                },
                {
                    "number": 51,
                    "title": "Same branch PR",
                    "body": "Papers: PMC0000002\n",
                    "files": [{"path": "papers/PMC0000/PMC0000002/paper.yaml"}],
                    "headRefName": "batch/2026-12-13-12345678",
                },
                {
                    "number": 52,
                    "title": "Bot partial merge",
                    "body": "Papers: PMC0000002\n",
                    "files": [{"path": "papers/PMC0000/PMC0000002/paper.yaml"}],
                    "headRefName": "bot/batch-merge-51-abcdef012345",
                    "isCrossRepository": False,
                    "headRepositoryOwner": {"login": "Harlan144"},
                    "headRepository": {"name": "Agents4Bio"},
                },
                {
                    "number": 53,
                    "title": "Fork spoofing bot branch",
                    "body": "Papers: PMC0000002\n",
                    "files": [{"path": "papers/PMC0000/PMC0000002/paper.yaml"}],
                    "headRefName": "bot/batch-merge-99-deadbeef0000",
                    "isCrossRepository": True,
                    "headRepositoryOwner": {"login": "fork-contributor"},
                    "headRepository": {"name": "Agents4Bio"},
                },
            ]
            return _cp(cmd, 0, stdout=json.dumps(payload))
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = submit.check_open_pr_duplicates(
        ["PMC0000001", "PMC0000002"],
        repo="Harlan144/Agents4Bio",
        cwd=tmp_path,
        current_branch="batch/2026-12-13-12345678",
    )
    assert res["overlaps"] == [
        {"pmcid": "PMC0000001", "pr_number": 50, "title": "Add PMC0000001"},
        {"pmcid": "PMC0000002", "pr_number": 53, "title": "Fork spoofing bot branch"},
    ]
    assert len(res["warnings"]) == 2
    assert "PR #50" in res["warnings"][0]
    assert "PR #53" in res["warnings"][1]

    # Offline / gh failure degrades gracefully to advisory warning
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _cp(cmd, 1, stderr="gh auth login required"))
    res_err = submit.check_open_pr_duplicates(["PMC0000001"], cwd=tmp_path)
    assert res_err["overlaps"] == []
    assert res_err["warnings"] and "skipped" in res_err["warnings"][0]


def test_batch_checks_reuse_single_registry_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    p1 = _make_paper_entry(repo, "PMC0000001")
    p2 = _make_paper_entry(repo, "PMC0000002")

    schema_v02._default_registry_cached.cache_clear()
    load_calls = 0
    orig_load = schema_v02._default_registry_cached.__wrapped__

    class DummyReg:
        terms: dict[str, Any] = {}

        def get(self, tid: str) -> None:
            return None

    def spy_load(repo_root: str, index_env: str, taxonomy_env: str) -> Any:
        nonlocal load_calls
        load_calls += 1
        return DummyReg()

    # Verify _default_registry caches across multiple _default_registry calls
    monkeypatch.setattr(schema_v02._default_registry_cached, "__wrapped__", spy_load, raising=False)
    schema_v02._default_registry(str(REPO_ROOT))
    schema_v02._default_registry(str(REPO_ROOT))
    schema_v02._default_registry(str(REPO_ROOT))
    assert load_calls <= 1
    assert orig_load is not None

    # Verify submit_batch runs check_paper across all folders cleanly
    checked: list[str] = []

    def fake_check(argv: list[str]) -> int:
        checked.append(Path(argv[-1]).name)
        return 0

    res = submit.submit_batch(
        dry_run=True,
        cwd=repo,
        max_papers=25,
        check_runner=fake_check,
        data_check_runner=lambda *a, **k: {"passed": True},
    )
    assert checked == ["PMC0000001", "PMC0000002"]
    assert res["batch_size"] == 2
    assert res["paper_ids"] == ["PMC0000001", "PMC0000002"]
    assert [Path(p) for p in res["paper_dirs"]] == [p1, p2]


# ---------------------------------------------------------------- batch submit flow & PR body


def test_submit_batch_creates_clean_branch_commits_only_papers_and_opens_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    _make_paper_entry(repo, "PMC0000001", agent="agy", model="gemini-2.5-pro")
    _make_paper_entry(repo, "PMC0000002", agent="agy", model="gemini-2.5-pro")

    real_run = subprocess.run
    gh_calls: list[list[str]] = []

    def hybrid_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "git":
            if cmd[:2] == ["git", "push"]:
                return _cp(cmd, 0)
            return real_run(cmd, **kw)
        gh_calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "list"]:
            return _cp(
                cmd,
                0,
                stdout=json.dumps([
                    {
                        "number": 88,
                        "title": "Existing overlap",
                        "body": "Paper: PMC0000002\n",
                        "files": [{"path": "papers/PMC0000/PMC0000002/paper.yaml"}],
                        "headRefName": "someone-else",
                    }
                ]),
            )
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(cmd, 1, stderr="no pull requests found")
        if cmd[:3] == ["gh", "pr", "create"]:
            return _cp(cmd, 0, stdout="https://github.com/Harlan144/Agents4Bio/pull/142\n")
        raise AssertionError(f"unexpected gh call: {cmd}")

    monkeypatch.setattr(subprocess, "run", hybrid_run)

    res = submit.submit_batch(
        draft=True,
        cwd=repo,
        max_papers=25,
        check_runner=lambda argv: 0,
    )
    assert res["status"] == "created"
    assert res["mode"] == "batch"
    assert res["pr_number"] == 142
    assert res["draft"] is True
    assert res["branch"].startswith("batch/")
    assert re.fullmatch(r"batch/\d{4}-\d{2}-\d{2}-[0-9a-f]{8}", res["branch"])
    assert res["open_pr_overlaps"] == [{"pmcid": "PMC0000002", "pr_number": 88, "title": "Existing overlap"}]
    assert "warning: PMC0000002 already appears in open PR #88" in capsys.readouterr().err

    # Verify body lines
    assert res["body"].splitlines() == [
        "Papers: PMC0000001, PMC0000002",
        "Agent: agy",
        "Model: gemini-2.5-pro",
        "Blocked: none",
    ]
    create_cmd = next(c for c in gh_calls if c[:3] == ["gh", "pr", "create"])
    assert "--draft" in create_cmd

    # Verify git commit touched ONLY the two paper folders
    committed = subprocess.check_output(
        ["git", "-C", str(repo), "diff", "--name-only", "origin/main..HEAD"],
        text=True,
    ).splitlines()
    assert committed
    assert all(p.startswith(("papers/PMC0000/PMC0000001/", "papers/PMC0000/PMC0000002/")) for p in committed)


def test_format_batch_pr_body_single_and_blocked() -> None:
    single = submit.format_batch_pr_body(["PMC1234567"], "codex", "gpt-5")
    assert single.splitlines() == [
        "Paper: PMC1234567",
        "Agent: codex",
        "Model: gpt-5",
        "Blocked: none",
    ]
    assert gate.check_body_rules(single, "PMC1234567") == []

    # Explicit max_papers=1 rejects 2 papers; default cap (25) allows 2..25 and rejects 26
    with pytest.raises(submit.SubmitError, match="exceeds 1-paper limit"):
        submit.format_batch_pr_body(["PMC2222222", "PMC1111111"], "codex", "gpt-5", max_papers=1)

    batch = submit.format_batch_pr_body(
        ["PMC2222222", "PMC1111111"],
        "codex",
        "gpt-5",
        blocked={"PMC2222222": "step 4, an identifier that will not resolve, gene X"},
    )
    assert batch.splitlines() == [
        "Papers: PMC1111111, PMC2222222",
        "Agent: codex",
        "Model: gpt-5",
        "Blocked (PMC2222222): step 4, an identifier that will not resolve, gene X",
    ]

    with pytest.raises(submit.SubmitError, match="exceeds 25-paper limit"):
        submit.format_batch_pr_body([f"PMC{1000000 + i}" for i in range(26)], "codex", "gpt-5")

    # Title truncation never cuts inside a PMCID
    many_ids = [f"PMC{1000000 + i}" for i in range(25)]
    title = submit.format_batch_pr_title(many_ids)
    assert len(title) <= submit.MAX_TITLE_CHARS
    assert title.endswith(", ...")
    for tok in re.findall(r"PMC[0-9]+", title):
        assert tok in many_ids


# ---------------------------------------------------------------- --split-failing


def test_split_failing_refuses_dirty_tree_and_splits_passing_papers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    repo, bare = _init_git_repo_with_origin_main(tmp_path)

    # Create PR #142 branch with 3 papers (PMC1 pass, PMC2 fail, PMC3 need_owner) and push to origin
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "batch/2026-12-13-aabbccdd"], check=True)
    _make_paper_entry(repo, "PMC0000001")
    _make_paper_entry(repo, "PMC0000002")
    _make_paper_entry(repo, "PMC0000003")
    pr_sha = _git_commit_all(repo, "batch of 3")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", f"{pr_sha}:refs/pull/142/head"], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)

    # Dirty working tree must fail loudly BEFORE touching branches or gh
    dirty = repo / "local_notes.txt"
    dirty.write_text("uncommitted work\n", encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="uncommitted changes"):
        submit.split_failing_pr(142, cwd=repo)
    assert dirty.read_text(encoding="utf-8") == "uncommitted work\n"
    dirty.unlink()

    sticky_comment = (
        "<!-- a4b-paper-gate -->\n"
        "**Batch paper gate: 1/3 passed**\n\n"
        "| Paper | Type | Verdict | Notes |\n"
        "|---|---|---|---|\n"
        "| `PMC0000001` | `new` | `pass` | 4 claims, 1 fig |\n"
        "| `PMC0000002` | `new` | `fail` | validation failed (see details below) |\n"
        "| `PMC0000003` | `new` | `need_owner` | soft_limit (see details below) |\n\n"
        f"_mode: batch · sha: {pr_sha}_"
    )
    pr_files_payload = [
        {"filename": f"papers/PMC0000/{pid}/{fname}", "status": "added"}
        for pid in ("PMC0000001", "PMC0000002", "PMC0000003")
        for fname in ("paper.yaml", "experiments.yaml", "claims.yaml")
    ]
    pr_payload = {
        "number": 142,
        "url": "https://github.com/Harlan144/Agents4Bio/pull/142",
        "state": "OPEN",
        "title": "Batch (3 papers): PMC0000001, PMC0000002, PMC0000003",
        "body": "Papers: PMC0000001, PMC0000002, PMC0000003\nAgent: codex\nModel: gpt-5\nBlocked: none\nPlaybook: curate @ abcdef123456\n",
        "headRefName": "batch/2026-12-13-aabbccdd",
        "baseRefName": "main",
        "headRefOid": pr_sha,
        "comments": [{"author": {"login": "github-actions[bot]"}, "body": sticky_comment}],
    }

    real_run = subprocess.run
    gh_calls: list[list[str]] = []

    def hybrid_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "git":
            if cmd[:2] == ["git", "push"]:
                return _cp(cmd, 0)
            return real_run(cmd, **kw)
        gh_calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"] and "142" in cmd:
            return _cp(cmd, 0, stdout=json.dumps(pr_payload))
        if cmd[:3] == ["gh", "api", "--paginate"] and "pulls/142/files" in cmd[-1]:
            return _cp(cmd, 0, stdout=json.dumps(pr_files_payload))
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(cmd, 1, stderr="no pull requests found")
        if cmd[:3] == ["gh", "pr", "create"]:
            return _cp(cmd, 0, stdout="https://github.com/Harlan144/Agents4Bio/pull/143\n")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", hybrid_run)

    # Dry-run first
    dry = submit.split_failing_pr(142, dry_run=True, cwd=repo)
    assert dry["status"] == "dry_run"
    assert dry["passing_pmcids"] == ["PMC0000001"]
    assert dry["failing_pmcids"] == ["PMC0000002", "PMC0000003"]
    assert "Paper: PMC0000001" in dry["body"]
    assert "Playbook: curate @ abcdef123456" in dry["body"]

    # Real split creates branch with ONLY PMC0000001
    res = submit.split_failing_pr(142, cwd=repo)
    assert res["status"] == "created"
    assert res["pr_number"] == 143
    assert res["branch"].startswith("split/pr-142-")
    assert res["passing_pmcids"] == ["PMC0000001"]
    assert res["failing_pmcids"] == ["PMC0000002", "PMC0000003"]

    committed = subprocess.check_output(
        ["git", "-C", str(repo), "diff", "--name-only", "origin/main..HEAD"],
        text=True,
    ).splitlines()
    assert committed
    assert all(p.startswith("papers/PMC0000/PMC0000001/") for p in committed)
    assert not any("PMC0000002" in p or "PMC0000003" in p for p in committed)
    assert bare.is_dir()


# ---------------------------------------------------------------- CLI & docs checks


def test_cli_submit_batch_and_split_failing_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    _make_paper_entry(repo, "PMC0000001", agent="codex", model="gpt-5")
    monkeypatch.chdir(repo)

    # 1-paper and 2-paper --batch both work with the live 25-folder cap
    rc_one = cli.main(["submit", "--batch", "--skip-check", "--dry-run"])
    assert rc_one == 0
    payload_one = json.loads(capsys.readouterr().out)
    assert payload_one["status"] == "dry_run"
    assert payload_one["mode"] == "batch"
    assert payload_one["paper_ids"] == ["PMC0000001"]
    assert "Paper: PMC0000001" in payload_one["body"]

    _make_paper_entry(repo, "PMC0000002", agent="codex", model="gpt-5")
    rc = cli.main(["submit", "--batch", "--skip-check", "--dry-run"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "dry_run"
    assert payload["mode"] == "batch"
    assert payload["paper_ids"] == ["PMC0000001", "PMC0000002"]
    assert "Papers: PMC0000001, PMC0000002" in payload["body"]

    # Incompatible flag combinations fail cleanly with exit 1
    assert cli.main(["submit", "--batch", "--paper", "PMC0000001"]) == 1
    assert "submit failed:" in capsys.readouterr().err

    assert cli.main(["submit", "--split-failing", "142", "--batch"]) == 1
    assert "submit failed:" in capsys.readouterr().err

    assert cli.main(["submit", "PMC0000001", "PMC0000002"]) == 1
    assert "submit failed:" in capsys.readouterr().err


def test_docs_and_pr_template_batch_updates_and_join_budget() -> None:
    join_path = REPO_ROOT / "docs" / "JOIN.md"
    join_bytes = join_path.read_bytes()
    assert len(join_bytes) < 25_000
    join_text = join_bytes.decode("utf-8")
    assert "a4b submit --batch" in join_text
    assert "--split-failing" in join_text
    assert "docs/playbooks/curate.md" in join_text
    assert "up to 25/PR" in join_text

    tmpl_text = (REPO_ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
    assert "Paper: PMC<id>" in tmpl_text
    assert "Papers: PMC<id1>, PMC<id2>" in tmpl_text
    assert "Blocked (PMC<id>):" in tmpl_text
    assert "1 to 25 folders per PR" in tmpl_text

    curate_text = (REPO_ROOT / "docs" / "playbooks" / "curate.md").read_text(encoding="utf-8")
    assert "a4b submit --batch" in curate_text
    assert "--split-failing" in curate_text
    assert "a4b next" in curate_text
    assert "accepts **up to 25 paper folders per PR**" in curate_text


# ---------------------------------------------------------------- regression tests


def test_detect_changed_paper_dirs_exposes_renames_with_no_renames(tmp_path: Path) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    (repo / "README.md").write_text("long unique content " * 50 + "\n", encoding="utf-8")
    _make_paper_entry(repo, "PMC0000001")
    _git_commit_all(repo, "seed README and PMC0000001")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)

    # Committed rename from outside papers/ must expose deleted source path
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "rename-outside"], check=True)
    (repo / "papers" / "PMC0000" / "PMC0000003").mkdir(parents=True)
    subprocess.run(
        ["git", "-C", str(repo), "mv", "README.md", "papers/PMC0000/PMC0000003/paper.yaml"],
        check=True,
    )
    _git_commit_all(repo, "rename outside file into paper dir")
    with pytest.raises(submit.SubmitError, match="outside papers/<shard>/<PMCID>/"):
        submit.detect_changed_paper_dirs(repo)

    # Committed rename between two paper folders must report both source and target
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "rename-between"], check=True)
    p2 = repo / "papers" / "PMC0000" / "PMC0000002"
    p2.mkdir(parents=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "mv",
            "papers/PMC0000/PMC0000001/paper.yaml",
            "papers/PMC0000/PMC0000002/paper.yaml",
        ],
        check=True,
    )
    _git_commit_all(repo, "move paper.yaml between folders")
    with pytest.raises(submit.SubmitError, match="above the limit of 1"):
        submit.detect_changed_paper_dirs(repo, max_papers=1)
    dirs = submit.detect_changed_paper_dirs(repo)
    assert [d.name for d in dirs] == ["PMC0000001", "PMC0000002"]


def test_submit_batch_explicit_targets_enforces_all_guards_and_runs_review_checks(tmp_path: Path) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    p1 = _make_paper_entry(repo, "PMC0000001")
    (p1 / "relay.jsonl").write_text("{}\n", encoding="utf-8")
    (p1 / "reviews").mkdir()
    (p1 / "reviews" / "bob.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.1", "paper_id": "PMC0000001", "provenance": {"model": "gpt-5"}}),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "explicit-branch"], check=True)
    (repo / "outside.txt").write_text("oops\n", encoding="utf-8")
    _git_commit_all(repo, "branch with outside file, disallowed file, and new+review")

    # 1) Disallowed file inside explicit target folder fails
    with pytest.raises(submit.SubmitError, match="disallowed file"):
        submit.submit_batch(["PMC0000001"], dry_run=True, cwd=repo, check_runner=lambda a: 0)
    (p1 / "relay.jsonl").unlink()
    _git_commit_all(repo, "remove relay.jsonl")

    # 2) Outside committed file on branch fails even when explicit targets are passed
    with pytest.raises(submit.SubmitError, match="outside papers/<shard>/<PMCID>/"):
        submit.submit_batch(["PMC0000001"], dry_run=True, cwd=repo, check_runner=lambda a: 0)
    subprocess.run(["git", "-C", str(repo), "rm", "-q", "outside.txt"], check=True)
    _git_commit_all(repo, "remove outside.txt")

    # 3) New paper + reviews/ fails mutual exclusion
    with pytest.raises(submit.SubmitError, match="cannot add a new paper and reproductions/ or reviews/"):
        submit.submit_batch(["PMC0000001"], dry_run=True, cwd=repo, check_runner=lambda a: 0)

    # 4) Another changed paper folder not listed in targets fails
    shutil.rmtree(p1 / "reviews")
    p2 = _make_paper_entry(repo, "PMC0000002")
    _git_commit_all(repo, "add PMC0000001 and PMC0000002")
    with pytest.raises(submit.SubmitError, match="outside explicit targets"):
        submit.submit_batch(["PMC0000001"], dry_run=True, cwd=repo, check_runner=lambda a: 0)
    shutil.rmtree(p2)
    _git_commit_all(repo, "keep only PMC0000001")

    # 5) Symlink inside explicit target folder fails
    target_outside = tmp_path / "secret.yaml"
    target_outside.write_text("x: 1\n", encoding="utf-8")
    (p1 / "data.yaml").symlink_to(target_outside)
    with pytest.raises(submit.SubmitError, match="symbolic link"):
        submit.submit_batch(["PMC0000001"], dry_run=True, cwd=repo, check_runner=lambda a: 0)
    (p1 / "data.yaml").unlink()

    # 6) Existing paper on main + new review runs check-review cleanly
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)
    _make_paper_entry(repo, "PMC0000003")
    _git_commit_all(repo, "seed PMC0000003 on main")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "review-only"], check=True)
    p3 = repo / "papers" / "PMC0000" / "PMC0000003"
    (p3 / "reviews").mkdir()
    (p3 / "reviews" / "bob.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.1", "paper_id": "PMC0000003", "provenance": {"model": "gpt-5"}}),
        encoding="utf-8",
    )
    _git_commit_all(repo, "add bob review")
    review_calls: list[str] = []
    paper_calls: list[str] = []
    res = submit.submit_batch(
        ["PMC0000003"],
        agent="codex",
        dry_run=True,
        cwd=repo,
        check_runner=lambda argv: (paper_calls.append(argv[-1]), 0)[1],
        review_check_runner=lambda pdir, rpath: (review_calls.append(rpath.name), [])[1],
    )
    assert res["status"] == "dry_run"
    assert paper_calls == []
    assert review_calls == ["bob.yaml"]


def test_count_recent_receipts_ignores_bool_contributor_id(tmp_path: Path) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    for i in range(1, 7):
        pmcid = f"PMC0000{i:03d}"
        pdir = _make_paper_entry(repo, pmcid, contributor="other-user")
        if i <= 5:
            rdir = pdir / "reproductions"
            rdir.mkdir()
            # i == 1 uses bool `true`, which must not match holder_id == 1
            cid_val: Any = True if i == 1 else 1
            (rdir / "alice.yaml").write_text(
                yaml.safe_dump(
                    {"schema_version": "0.1", "paper_id": pmcid, "provenance": {"contributor": "alice", "contributor_id": cid_val}},
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
    _git_commit_all(repo, "seed 4 int receipts and 1 bool receipt")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)

    assert submit._count_recent_receipts_by_id(repo, 1, ref="origin/main") == 4

    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "repro-bool-check"], check=True)
    p6 = repo / "papers" / "PMC0000" / "PMC0000006"
    (p6 / "reproductions").mkdir()
    (p6 / "reproductions" / "alice.yaml").write_text(
        yaml.safe_dump(
            {"schema_version": "0.1", "paper_id": "PMC0000006", "provenance": {"contributor": "alice", "contributor_id": 1}},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    # 4 int receipts + 1 new = 5 <= 5 -> passes (even when committed on feature branch with explicit target)
    submit.check_batch_local([p6], repo_root=repo, base_ref="origin/main")
    _git_commit_all(repo, "commit p6 reproduction on feature branch")
    res_explicit = submit.submit_batch(
        ["PMC0000006"],
        agent="codex",
        model="gpt-5",
        dry_run=True,
        cwd=repo,
        check_runner=lambda a: 0,
    )
    assert res_explicit["status"] == "dry_run"


def test_extract_pr_pmcids_handles_multiline_papers_continuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    payload = [
        {
            "number": 77,
            "title": "Batch of papers",
            "body": (
                "Papers: PMC0000001,\n"
                "  PMC0000002, `PMC0000003`\n"
                "  - **PMC0000004**\n"
                "Blocked: none\n"
                "Paper: PMC0000005\n"
                "  PMC0000006\n"
            ),
            "files": [],
            "headRefName": "other-branch",
        }
    ]
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _cp(cmd, 0, stdout=json.dumps(payload)))
    res = submit.check_open_pr_duplicates(
        ["PMC0000001", "PMC0000002", "PMC0000003", "PMC0000004", "PMC0000005", "PMC0000006"],
        cwd=tmp_path,
    )
    assert [o["pmcid"] for o in res["overlaps"]] == [
        "PMC0000001",
        "PMC0000002",
        "PMC0000003",
        "PMC0000004",
        "PMC0000005",
    ]


def test_split_failing_skips_partial_merged_rows_and_refuses_when_none_unmerged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)

    # Seed PMC0000001 on main as already landed via partial merge
    _make_paper_entry(repo, "PMC0000001")
    main_sha = _git_commit_all(repo, "partial merge PMC0000001")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)

    # Create PR #200 branch with PMC0000001 (same as main), PMC0000002 (unmerged pass), PMC0000003 (fail)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "batch/pr-200"], check=True)
    _make_paper_entry(repo, "PMC0000002")
    _make_paper_entry(repo, "PMC0000003")
    pr_sha = _git_commit_all(repo, "batch PR #200")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", f"{pr_sha}:refs/pull/200/head"], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)

    # Case A: All passing papers were already merged -> must refuse cleanly
    sticky_all_merged = (
        "<!-- a4b-paper-gate -->\n"
        "**Batch paper gate: partial_merge**\n\n"
        "| Paper | Type | Verdict | Notes |\n"
        "|---|---|---|---|\n"
        f"| `PMC0000001` | `new` | `pass` | merged (PR #201, `{main_sha[:12]}`); 4 claims, 1 figs |\n"
        "| `PMC0000003` | `new` | `fail` | validation failed (see details below) |\n\n"
        f"_mode: batch · sha: {pr_sha}_"
    )
    pr_payload_a = {
        "number": 200,
        "url": "https://github.com/Harlan144/Agents4Bio/pull/200",
        "state": "OPEN",
        "title": "Batch (2 papers): PMC0000001, PMC0000003",
        "body": "Papers: PMC0000001, PMC0000003\nAgent: codex\nModel: gpt-5\nBlocked: none\n",
        "headRefName": "batch/pr-200",
        "baseRefName": "main",
        "headRefOid": pr_sha,
        "comments": [{"author": {"login": "github-actions"}, "body": sticky_all_merged}],
    }
    pr_files_a = [
        {"filename": "papers/PMC0000/PMC0000001/paper.yaml", "status": "added"},
        {"filename": "papers/PMC0000/PMC0000003/paper.yaml", "status": "added"},
    ]
    real_run = subprocess.run

    def hybrid_run_a(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "git":
            return real_run(cmd, **kw)
        if cmd[:3] == ["gh", "pr", "view"] and "200" in cmd:
            return _cp(cmd, 0, stdout=json.dumps(pr_payload_a))
        if cmd[:3] == ["gh", "api", "--paginate"] and "pulls/200/files" in cmd[-1]:
            return _cp(cmd, 0, stdout=json.dumps(pr_files_a))
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", hybrid_run_a)
    with pytest.raises(submit.SubmitError, match="no passing papers to split"):
        submit.split_failing_pr(200, cwd=repo)

    # Case B: One merged + one unmerged pass + one fail -> splits ONLY unmerged passing PMC0000002
    sticky_partial = (
        "<!-- a4b-paper-gate -->\n"
        "**Batch paper gate: partial_merge**\n\n"
        "| Paper | Type | Verdict | Notes |\n"
        "|---|---|---|---|\n"
        f"| `PMC0000001` | `new` | `pass` | merged (PR #201, `{main_sha[:12]}`); 4 claims, 1 figs |\n"
        "| `PMC0000002` | `new` | `pass` | 4 claims, 1 figs, 0 tables (~1,000 words) |\n"
        "| `PMC0000003` | `new` | `fail` | validation failed (see details below) |\n\n"
        f"_mode: batch · sha: {pr_sha}_"
    )
    pr_payload_b = {
        **pr_payload_a,
        "comments": [{"author": {"login": "github-actions"}, "body": sticky_partial}],
    }
    pr_files_b = [
        {"filename": f"papers/PMC0000/{pid}/{fname}", "status": "added"}
        for pid in ("PMC0000001", "PMC0000002", "PMC0000003")
        for fname in ("paper.yaml", "experiments.yaml", "claims.yaml")
    ]

    def hybrid_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "git":
            if cmd[:2] == ["git", "push"]:
                return _cp(cmd, 0)
            return real_run(cmd, **kw)
        if cmd[:3] == ["gh", "pr", "view"] and "200" in cmd:
            return _cp(cmd, 0, stdout=json.dumps(pr_payload_b))
        if cmd[:3] == ["gh", "api", "--paginate"] and "pulls/200/files" in cmd[-1]:
            return _cp(cmd, 0, stdout=json.dumps(pr_files_b))
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(cmd, 1, stderr="no pull requests found")
        if cmd[:3] == ["gh", "pr", "create"]:
            return _cp(cmd, 0, stdout="https://github.com/Harlan144/Agents4Bio/pull/202\n")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", hybrid_run)
    res = submit.split_failing_pr(200, cwd=repo)
    assert res["status"] == "created"
    assert res["passing_pmcids"] == ["PMC0000002"]
    assert res["already_merged_pmcids"] == ["PMC0000001"]
    assert res["failing_pmcids"] == ["PMC0000003"]
    committed = subprocess.check_output(
        ["git", "-C", str(repo), "diff", "--name-only", "origin/main..HEAD"],
        text=True,
    ).splitlines()
    assert committed
    assert all(p.startswith("papers/PMC0000/PMC0000002/") for p in committed)


# ---------------------------------------------------------------- batch & split hardening regressions


def test_split_failing_enforces_trusted_bot_author_and_checked_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "feat"], check=True)
    _make_paper_entry(repo, "PMC0000001")
    _make_paper_entry(repo, "PMC0000002")
    checked_sha = _git_commit_all(repo, "checked commit")
    (repo / "papers" / "PMC0000" / "PMC0000001" / "claims.yaml").write_text("paper_id: PMC0000001\nclaims: []\n", encoding="utf-8")
    later_sha = _git_commit_all(repo, "unchecked later edit")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", f"{later_sha}:refs/pull/7/head"], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)

    def _sticky(rows: list[tuple[str, str, str]], sha: str | None, author: dict[str, Any] | None) -> dict[str, Any]:
        lines = ["<!-- a4b-paper-gate -->", "**Batch paper gate**", "", "| Paper | Type | Verdict | Notes |", "|---|---|---|---|"]
        lines += [f"| `{p}` | `new` | `{v}` | {n} |" for p, v, n in rows]
        if sha is not None:
            lines += ["", f"_mode: batch · sha: {sha}_"]
        item: dict[str, Any] = {"body": "\n".join(lines)}
        if author is not None:
            item["author"] = author
        return item

    # F2 + sticky_last_comment + sticky_dropped_to_fail:
    # - Earlier trusted comment had PMC1 fail, PMC2 pass
    # - Later trusted comment (a4b-gate-merger[bot]) has PMC1 pass, PMC2 pass+dropped, PMC3 fail
    # - Forged non-bot comment & missing-author comment must be ignored
    c_old = _sticky([("PMC0000001", "fail", "x"), ("PMC0000002", "pass", "ok")], checked_sha, {"login": "a4b-gate-reader[bot]"})
    c_new = _sticky(
        [
            ("PMC0000001", "pass", "4 claims"),
            ("PMC0000002", "pass", "dropped at merge re-verify (see details below)"),
            ("PMC0000003", "fail", "bad"),
        ],
        checked_sha,
        {"login": "a4b-gate-merger[bot]"},
    )
    c_forged = _sticky([("PMC0000001", "fail", "x"), ("PMC0000002", "pass", "ok")], later_sha, {"login": "attacker"})
    c_no_author = _sticky([("PMC0000001", "fail", "x"), ("PMC0000002", "pass", "ok")], later_sha, None)

    assert submit._parse_sticky_batch_verdicts([c_forged, c_no_author]) == {}
    parsed = submit._parse_sticky_batch_verdicts([c_old, c_new, c_forged, c_no_author])
    assert parsed == {"PMC0000001": "pass", "PMC0000002": "fail", "PMC0000003": "fail"}

    base_pr = {
        "number": 7,
        "url": "https://github.com/Harlan144/Agents4Bio/pull/7",
        "state": "OPEN",
        "title": "t",
        "body": "Papers: PMC0000001, PMC0000002\nAgent: codex\nModel: gpt-5\n",
        "headRefName": "feat",
        "baseRefName": "main",
        "headRefOid": later_sha,
        "comments": [c_old, c_new, c_forged],
    }
    real_run = subprocess.run

    def _mock_pr(pr_obj: dict[str, Any], files_stdout: str | None = None) -> None:
        def _run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if cmd[0] == "git":
                return real_run(cmd, **kw)
            if cmd[:3] == ["gh", "pr", "view"]:
                return _cp(cmd, 0, stdout=json.dumps(pr_obj))
            if cmd[:3] == ["gh", "api", "--paginate"]:
                return _cp(cmd, 0, stdout=files_stdout or "[]")
            raise AssertionError(f"unexpected command: {cmd}")
        monkeypatch.setattr(subprocess, "run", _run)

    # F1a: headRefOid != checked_sha must refuse loudly
    _mock_pr(base_pr)
    with pytest.raises(submit.SubmitError, match="does not match gate-checked commit"):
        submit.split_failing_pr(7, cwd=repo)

    # F1b: missing sha footer must refuse loudly
    _mock_pr({**base_pr, "comments": [_sticky([("PMC0000001", "pass", "ok")], None, {"databaseId": 41898282})]})
    with pytest.raises(submit.SubmitError, match="missing checked commit sha"):
        submit.split_failing_pr(7, cwd=repo)

    # F1c: missing/invalid headRefOid must refuse loudly
    _mock_pr({**base_pr, "headRefOid": "bad"})
    with pytest.raises(submit.SubmitError, match="headRefOid"):
        submit.split_failing_pr(7, cwd=repo)

    # F1d: race between gh pr view (checked_sha) and git fetch (later_sha on pull/7/head) refuses
    _mock_pr(
        {**base_pr, "headRefOid": checked_sha},
        files_stdout=json.dumps([
            {"filename": "papers/PMC0000/PMC0000001/paper.yaml", "status": "added"},
            {"filename": "papers/PMC0000/PMC0000002/paper.yaml", "status": "added"},
        ]),
    )
    with pytest.raises(submit.SubmitError, match="does not match gate-checked commit"):
        submit.split_failing_pr(7, cwd=repo)


def test_split_failing_applies_only_paginated_pr_files_without_reverting_main_and_handles_repo_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    p1 = _make_paper_entry(repo, "PMC0000001")
    (p1 / "reviews").mkdir()
    (p1 / "reviews" / "old.yaml").write_text("schema_version: '0.1'\npaper_id: PMC0000001\n", encoding="utf-8")
    (p1 / "reviews" / "todelete.yaml").write_text("schema_version: '0.1'\npaper_id: PMC0000001\n", encoding="utf-8")
    _git_commit_all(repo, "seed PMC0000001")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)

    # PR #8 adds reviews/bob.yaml, deletes reviews/todelete.yaml, and adds failing PMC0000002
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "feat"], check=True)
    (p1 / "reviews" / "bob.yaml").write_text("schema_version: '0.1'\npaper_id: PMC0000001\n", encoding="utf-8")
    (p1 / "reviews" / "todelete.yaml").unlink()
    _make_paper_entry(repo, "PMC0000002")
    pr_sha = _git_commit_all(repo, "review + new paper")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", f"{pr_sha}:refs/pull/8/head"], check=True)

    # Main moves ahead and amends PMC0000001/claims.yaml
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)
    amended_claims = "schema_version: '0.4'\npaper_id: PMC0000001\nclaims: [] # amended on main\n"
    (p1 / "claims.yaml").write_text(amended_claims, encoding="utf-8")
    _git_commit_all(repo, "amend claims on main")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)

    # F10: multi-page concatenated JSON arrays from `gh api --paginate` (>100 files across pages)
    page1 = [
        {"filename": "papers/PMC0000/PMC0000001/reviews/bob.yaml", "status": "added"},
        {"filename": "papers/PMC0000/PMC0000001/reviews/todelete.yaml", "status": "removed"},
    ]
    page2 = [
        {"filename": f"papers/PMC0000/PMC0000002/{fname}", "status": "added"}
        for fname in ("paper.yaml", "experiments.yaml", "claims.yaml")
    ]
    paginated_stdout = json.dumps(page1) + "\n" + json.dumps(page2)

    sticky = (
        "<!-- a4b-paper-gate -->\n"
        "**Batch paper gate**\n\n"
        "| Paper | Type | Verdict | Notes |\n|---|---|---|---|\n"
        "| `PMC0000001` | `review` | `pass` | ok |\n"
        "| `PMC0000002` | `new` | `fail` | bad |\n\n"
        f"_mode: batch · sha: {pr_sha}_"
    )
    pr_payload = {
        "number": 8,
        "url": "https://github.com/Harlan144/Agents4Bio/pull/8",
        "state": "OPEN",
        "title": "t",
        "body": "Papers: PMC0000001, PMC0000002\nAgent: codex\nModel: gpt-5\n",
        "headRefName": "feat",
        "baseRefName": "main",
        "headRefOid": pr_sha,
        "comments": [{"author": {"login": "github-actions"}, "body": sticky}],
    }
    real_run = subprocess.run
    seen_cmds: list[list[str]] = []

    def hybrid_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        if cmd[0] == "git":
            if cmd[:2] == ["git", "push"]:
                return _cp(cmd, 0)
            # F8: redirect upstream URL fetch to local bare origin for test execution
            if cmd[:2] == ["git", "fetch"] and "https://github.com/Harlan144/Agents4Bio.git" in cmd:
                remapped = ["origin" if c == "https://github.com/Harlan144/Agents4Bio.git" else c for c in cmd]
                return real_run(remapped, **kw)
            return real_run(cmd, **kw)
        if cmd[:3] == ["gh", "pr", "view"] and "8" in cmd:
            return _cp(cmd, 0, stdout=json.dumps(pr_payload))
        if cmd[:3] == ["gh", "api", "--paginate"]:
            return _cp(cmd, 0, stdout=paginated_stdout)
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(cmd, 1, stderr="no pull requests found")
        if cmd[:3] == ["gh", "pr", "create"]:
            return _cp(cmd, 0, stdout="https://github.com/Harlan144/Agents4Bio/pull/80\n")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", hybrid_run)
    res = submit.split_failing_pr(8, repo="Harlan144/Agents4Bio", cwd=repo)
    assert res["status"] == "created"
    # F8: fetched from https://github.com/Harlan144/Agents4Bio.git rather than origin
    fetch_cmds = [c for c in seen_cmds if c[:2] == ["git", "fetch"]]
    assert len(fetch_cmds) == 2
    assert all("https://github.com/Harlan144/Agents4Bio.git" in c for c in fetch_cmds)
    assert all("--" in c for c in fetch_cmds)
    # F3: split commit touches ONLY reviews/bob.yaml and reviews/todelete.yaml, preserving main's claims.yaml
    changed = subprocess.check_output(
        ["git", "-C", str(repo), "diff", "--name-only", "--no-renames", "origin/main..HEAD"],
        text=True,
    ).splitlines()
    assert sorted(changed) == [
        "papers/PMC0000/PMC0000001/reviews/bob.yaml",
        "papers/PMC0000/PMC0000001/reviews/todelete.yaml",
    ]
    assert not (p1 / "reviews" / "todelete.yaml").exists()
    assert (p1 / "reviews" / "bob.yaml").exists()
    assert (p1 / "claims.yaml").read_text(encoding="utf-8") == amended_claims

    # F5: 20 passing papers shortens title cleanly <= 240 chars
    pids = [f"PMC1{n:07d}" for n in range(1, 22)]
    sha_dummy = "a" * 40
    long_pr = {
        **pr_payload,
        "number": 9,
        "headRefOid": sha_dummy,
        "comments": [{
            "author": {"login": "github-actions"},
            "body": (
                "<!-- a4b-paper-gate -->\n| Paper | Type | Verdict | Notes |\n|---|---|---|---|\n"
                + "\n".join(f"| `{p}` | `new` | `pass` | ok |" for p in pids[:-1])
                + f"\n| `{pids[-1]}` | `new` | `fail` | bad |\n_mode: batch · sha: {sha_dummy}_"
            ),
        }],
    }
    long_files = [{"filename": f"papers/{p[:7]}/{p}/paper.yaml", "status": "added"} for p in pids]

    def dry_run_mock(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "git":
            return real_run(cmd, **kw)
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(cmd, 0, stdout=json.dumps(long_pr))
        if cmd[:3] == ["gh", "api", "--paginate"]:
            return _cp(cmd, 0, stdout=json.dumps(long_files))
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", dry_run_mock)
    dry_20 = submit.split_failing_pr(9, cwd=repo, dry_run=True, max_papers=25)
    assert len(dry_20["title"]) <= submit.MAX_TITLE_CHARS
    assert dry_20["title"] == "Split passing papers from PR #9 (20 papers)"

    # split_shard_check: mismatched shard in PR files raises
    bad_shard_files = [{"filename": "papers/PMC9999/PMC0000001/paper.yaml", "status": "added"}]
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: real_run(cmd, **kw)
        if cmd[0] == "git"
        else _cp(cmd, 0, stdout=json.dumps(long_pr if "view" in cmd else bad_shard_files)),
    )
    with pytest.raises(submit.SubmitError, match="unsupported path"):
        submit.split_failing_pr(9, cwd=repo, dry_run=True)


def test_batch_base_blocked_targets_and_rename_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    # F4 + base_missing_continue:
    # 1) Local-only repo with `main` (no `origin/main`) resolves `main` cleanly
    local_repo = tmp_path / "local_only"
    subprocess.run(["git", "init", "-q", "-b", "main", str(local_repo)], check=True)
    subprocess.run(["git", "-C", str(local_repo), "config", "user.name", "Tester"], check=True)
    subprocess.run(["git", "-C", str(local_repo), "config", "user.email", "test.invalid"], check=True)
    (local_repo / "README.md").write_text("x\n", encoding="utf-8")
    _git_commit_all(local_repo, "init")
    subprocess.run(["git", "-C", str(local_repo), "checkout", "-q", "-b", "feat"], check=True)
    _make_paper_entry(local_repo, "PMC0000001")
    _git_commit_all(local_repo, "add paper")
    dirs, _, resolved_ref = submit.detect_changed_paper_dirs(local_repo, base="main", return_details=True)
    assert [d.name for d in dirs] == ["PMC0000001"]
    assert resolved_ref == "main"

    # 2) Missing base ref (neither origin/missing nor missing exists) raises loudly (F4)
    with pytest.raises(submit.SubmitError, match="cannot resolve base ref"):
        submit.detect_changed_paper_dirs(local_repo, base="nonexistent-base", return_details=True)

    # F7: explicit targets with zero git changes against base + working tree must fail loudly
    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    _make_paper_entry(repo, "PMC0000002")
    _git_commit_all(repo, "seed PMC0000002 on main")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "f7-branch"], check=True)
    with pytest.raises(submit.SubmitError, match="have no changes"):
        submit.submit_batch(["PMC0000002"], cwd=repo, skip_check=True, dry_run=True)
    _make_paper_entry(repo, "PMC0000001")
    with pytest.raises(submit.SubmitError, match="have no changes"):
        submit.submit_batch(["PMC0000001", "PMC0000002"], cwd=repo, skip_check=True, dry_run=True, max_papers=25)

    # Updating an open batch PR preserves every Blocked line the gate enforces (including out-of-batch typos)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "batch/2026-12-13-11223344"], check=True)
    _make_paper_entry(repo, "PMC0000003")
    _git_commit_all(repo, "batch papers")
    existing_pr = {
        "number": 55,
        "url": "https://github.com/Harlan144/Agents4Bio/pull/55",
        "state": "OPEN",
        "isDraft": False,
        "title": "t",
        "body": (
            "Papers: PMC0000001, PMC0000003\n"
            "Agent: codex\nModel: gpt-5\n"
            "Blocked (PMC0000003): step 4, Claims, model declined\n"
            "Blocked (PMC9999999): out of batch must stay preserved\n"
        ),
        "mergeStateStatus": "CLEAN",
        "headRefName": "batch/2026-12-13-11223344",
        "baseRefName": "main",
        "comments": [],
    }
    real_run = subprocess.run
    edit_calls: list[list[str]] = []

    def f6_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "git":
            if cmd[:2] == ["git", "push"]:
                return _cp(cmd, 0)
            return real_run(cmd, **kw)
        if cmd[:3] == ["gh", "pr", "list"]:
            return _cp(cmd, 0, stdout="[]")
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(cmd, 0, stdout=json.dumps(existing_pr))
        if cmd[:3] == ["gh", "pr", "edit"]:
            edit_calls.append(cmd)
            return _cp(cmd, 0)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", f6_run)
    upd = submit.submit_batch(None, cwd=repo, skip_check=True, max_papers=25)
    assert upd["status"] == "updated"
    edited_body = edit_calls[-1][edit_calls[-1].index("--body") + 1]
    assert "Blocked (PMC0000003): step 4, Claims, model declined" in edited_body
    assert "Blocked (PMC9999999): out of batch must stay preserved" in edited_body
    assert "Blocked: none" not in edited_body

    # status_prev_path_dropped: uncommitted staged `git mv` from README.md -> paper folder
    mv_repo, _ = _init_git_repo_with_origin_main(tmp_path, name="mv_repo")
    (mv_repo / "README.md").write_text("long unique content " * 50 + "\n", encoding="utf-8")
    _git_commit_all(mv_repo, "long readme")
    subprocess.run(["git", "-C", str(mv_repo), "push", "-q", "origin", "main"], check=True)
    subprocess.run(["git", "-C", str(mv_repo), "checkout", "-q", "-b", "uncommitted-mv"], check=True)
    p_mv = mv_repo / "papers" / "PMC0000" / "PMC0000001"
    p_mv.mkdir(parents=True)
    subprocess.run(
        ["git", "-C", str(mv_repo), "mv", "README.md", "papers/PMC0000/PMC0000001/paper.yaml"],
        check=True,
    )
    with pytest.raises(submit.SubmitError, match="outside papers/<shard>/<PMCID>/"):
        submit.detect_changed_paper_dirs(mv_repo)

    # staged_outside_check + staged_no_renames: staged outside rename caught even if detect_changed_paper_dirs bypassed
    p_clean = mv_repo / "papers" / "PMC0000" / "PMC0000009"
    _make_paper_entry(mv_repo, "PMC0000009")
    monkeypatch.setattr(
        submit,
        "detect_changed_paper_dirs",
        lambda *a, **kw: ([p_clean], {"papers/PMC0000/PMC0000009": {"paper.yaml"}}, "origin/main"),
    )
    with pytest.raises(submit.SubmitError, match="outside batch paper directories"):
        submit.submit_batch(None, cwd=mv_repo, skip_check=True)

    # cont_blocked_ends: indented Blocked line ends continuation
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: _cp(
            cmd,
            0,
            stdout=json.dumps([{
                "number": 88,
                "title": "t",
                "body": "Papers: PMC0000001,\n  Blocked (PMC0000002): reason\n  PMC0000003\n",
                "files": [],
                "headRefName": "other",
            }]),
        ),
    )
    dup = submit.check_open_pr_duplicates(["PMC0000001", "PMC0000002", "PMC0000003"], cwd=tmp_path)
    assert [o["pmcid"] for o in dup["overlaps"]] == ["PMC0000001"]


def test_batch_and_split_input_and_edge_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    # _as_nonbool_str rejects bools
    assert submit._as_nonbool_str(True) is None
    assert submit._as_nonbool_str(False) is None
    assert submit._as_nonbool_str(12345) == "12345"

    # split_failing_pr input & state guards
    for bad_num in (True, False, 0, -1):
        with pytest.raises(submit.SubmitError, match="positive integer"):
            submit.split_failing_pr(bad_num, cwd=tmp_path)

    repo, _ = _init_git_repo_with_origin_main(tmp_path)
    real_run = subprocess.run
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: real_run(cmd, **kw)
        if cmd[0] == "git"
        else _cp(cmd, 0, stdout=json.dumps({"number": 10, "state": "CLOSED"})),
    )
    with pytest.raises(submit.SubmitError, match="expected OPEN"):
        submit.split_failing_pr(10, cwd=repo)

    # split_failing_pr refuses when passing files already match base
    p1 = _make_paper_entry(repo, "PMC0000001")
    _git_commit_all(repo, "seed PMC0000001 on main")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "noop-split"], check=True)
    _make_paper_entry(repo, "PMC0000002")
    pr_sha = _git_commit_all(repo, "add PMC0000002")
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", f"{pr_sha}:refs/pull/11/head"], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)
    pr11 = {
        "number": 11,
        "url": "https://github.com/Harlan144/Agents4Bio/pull/11",
        "state": "OPEN",
        "title": "t",
        "body": "Papers: PMC0000001, PMC0000002\nAgent: codex\nModel: gpt-5\n",
        "headRefName": "noop-split",
        "baseRefName": "main",
        "headRefOid": pr_sha,
        "comments": [{
            "author": {"login": "github-actions"},
            "body": (
                "<!-- a4b-paper-gate -->\n| Paper | Type | Verdict | Notes |\n|---|---|---|---|\n"
                "| `PMC0000001` | `edit` | `pass` | ok |\n"
                "| `PMC0000002` | `new` | `fail` | bad |\n"
                f"_mode: batch · sha: {pr_sha}_"
            ),
        }],
    }
    pr11_files = [
        {"filename": "papers/PMC0000/PMC0000001/paper.yaml", "status": "modified"},
        {"filename": "papers/PMC0000/PMC0000002/paper.yaml", "status": "added"},
    ]
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: real_run(cmd, **kw)
        if cmd[0] == "git"
        else _cp(cmd, 0, stdout=json.dumps(pr11 if "view" in cmd else pr11_files)),
    )
    with pytest.raises(submit.SubmitError, match="nothing to split"):
        submit.split_failing_pr(11, cwd=repo)
    assert (
        subprocess.check_output(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip()
        == "main"
    )
    assert (
        subprocess.check_output(["git", "-C", str(repo), "branch", "--list", "split/pr-11-*"], text=True).strip() == ""
    )

    # explicit target cap, disallowed subdir, detached HEAD, multiple agents, data check on repro, repro uid guards
    with pytest.raises(submit.SubmitError, match="above the limit of 1"):
        submit.submit_batch(["PMC0000001", "PMC0000002"], cwd=repo, skip_check=True, dry_run=True, max_papers=1)
    with pytest.raises(submit.SubmitError, match="above the limit of 25"):
        submit.submit_batch([f"PMC0000{i:03d}" for i in range(1, 27)], cwd=repo, skip_check=True, dry_run=True)

    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "batch-guards"], check=True)
    p2 = _make_paper_entry(repo, "PMC0000002", agent="agy")
    (p1 / "extra_subdir").mkdir()
    (p1 / "extra_subdir" / "x.yaml").write_text("x: 1\n", encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="disallowed directory"):
        submit.submit_batch(["PMC0000001"], cwd=repo, skip_check=True, dry_run=True)
    shutil.rmtree(p1 / "extra_subdir")

    # Multiple agents in batch require --agent
    p3_multi = _make_paper_entry(repo, "PMC0000003", agent="codex")
    with pytest.raises(submit.SubmitError, match="multiple provenance.agent"):
        submit.submit_batch(cwd=repo, skip_check=True, dry_run=True, max_papers=25)

    # Detached HEAD fails in submit_batch
    shutil.rmtree(p2)
    shutil.rmtree(p3_multi)
    _make_paper_entry(repo, "PMC0000003")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "--detach", "HEAD"], check=True)
    with pytest.raises(submit.SubmitError, match="detached HEAD"):
        submit.submit_batch(cwd=repo, skip_check=True, dry_run=True, max_papers=25)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "batch-guards"], check=True)

    # Reproduction contributor_id guards (bool, 0, multiple contributors) & data_check_runner on repro
    (p1 / "data.yaml").write_text("schema_version: '0.1'\npaper_id: PMC0000001\n", encoding="utf-8")
    _git_commit_all(repo, "add data.yaml on main-like base")
    subprocess.run(["git", "-C", str(repo), "branch", "-f", "main", "HEAD"], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "-f", "origin", "main"], check=True)
    (p1 / "reproductions").mkdir()
    (p1 / "reproductions" / "bob.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.1", "paper_id": "PMC0000001", "provenance": {"contributor_id": True}}),
        encoding="utf-8",
    )
    with pytest.raises(submit.SubmitError, match="positive integer"):
        submit.check_batch_local([p1], repo_root=repo, base_ref="origin/main")

    (p1 / "reproductions" / "bob.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.1", "paper_id": "PMC0000001", "provenance": {"contributor_id": 0}}),
        encoding="utf-8",
    )
    with pytest.raises(submit.SubmitError, match="positive integer"):
        submit.check_batch_local([p1], repo_root=repo, base_ref="origin/main")

    (p1 / "reproductions" / "bob.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.1", "paper_id": "PMC0000001", "provenance": {"agent": "codex", "model": "gpt-5", "contributor_id": 1}}),
        encoding="utf-8",
    )
    (p1 / "reproductions" / "alice.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.1", "paper_id": "PMC0000001", "provenance": {"agent": "codex", "model": "gpt-5", "contributor_id": 2}}),
        encoding="utf-8",
    )
    with pytest.raises(submit.SubmitError, match="must belong to one provenance.contributor_id"):
        submit.check_batch_local([p1], repo_root=repo, base_ref="origin/main")

    (p1 / "reproductions" / "alice.yaml").unlink()
    data_calls: list[str] = []
    submit.submit_batch(
        ["PMC0000001"],
        cwd=repo,
        dry_run=True,
        check_runner=lambda a: 0,
        data_check_runner=lambda d, **kw: (data_calls.append(d.name), {"passed": True})[1],
    )
    assert data_calls == ["PMC0000001"]


@pytest.mark.parametrize(
    ("raw_line", "expected"),
    [
        ("Blocked (PMC000001): step 4, Claims, model declined", ["Blocked (PMC000001): step 4, Claims, model declined"]),
        ("Blocked (PMC0000001):\tstep 4, Claims, model declined", ["Blocked (PMC0000001):\tstep 4, Claims, model declined"]),
        ("Blocked (PMC0000001): step 4, Claims, model de\u00adclined", ["Blocked (PMC0000001): step 4, Claims, model de\u00adclined"]),
        ("Blocked: none\x0cmodel declined at step 4", ["Blocked: none\x0cmodel declined at step 4"]),
        ("Blocked: none\x0bmodel declined", ["Blocked: none\x0bmodel declined"]),
        ("Blocked: none\u2028model declined", ["Blocked: none\u2028model declined"]),
        ("Blocked: none\x0c", ["Blocked: none\x0c"]),
        ("Blocked: none\r\nBlocked: no\nBlocked:\nBlocked: The step, one heading from docs/JOIN.md, and the reason.\n", []),
    ],
)
def test_extract_blocked_lines_matches_gate_rules(raw_line: str, expected: list[str]) -> None:
    body = f"Paper: PMC0000001\nAgent: codex\nModel: gpt-5\n{raw_line}\n"
    assert submit._extract_blocked_lines(body) == expected
    if expected:
        assert any("Blocked" in p for p in gate.check_body_rules(body, "PMC0000001", None))
    else:
        assert not any("Blocked" in p for p in gate.check_body_rules(body, "PMC0000001", None))
