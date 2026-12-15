import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD = REPO_ROOT / "scripts" / "ci_path_guard.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from ci_path_guard import classify  # noqa: E402

PAPER = "papers/ab/PMC1234567"
CLEAN = [f"{PAPER}/paper.yaml", f"{PAPER}/claims.yaml", "datasets/GSE1/manifest.yaml", "datasets/GSE1/parse.py"]


def test_clean_content_change_passes() -> None:
    res = classify(CLEAN)
    assert res.kind == "content" and not res.failed
    assert res.papers == [PAPER] and res.datasets == ["datasets/GSE1"]


def test_dataset_only_and_several_datasets_pass() -> None:
    res = classify(["datasets/GSE1/parse.py", "datasets/GSE2/manifest.yaml"])
    assert res.kind == "content" and res.datasets == ["datasets/GSE1", "datasets/GSE2"]


@pytest.mark.parametrize("tooling_path", ["src/a4b/checker.py", "tests/test_x.py", ".github/workflows/ci.yml", "README.md", "scripts/ci_path_guard.py"])
def test_content_plus_tooling_fails(tooling_path: str) -> None:
    res = classify(CLEAN + [tooling_path])
    assert res.failed and any(tooling_path in r for r in res.reasons)


def test_two_paper_folders_fail() -> None:
    res = classify([f"{PAPER}/paper.yaml", "papers/cd/PMC7654321/paper.yaml"])
    assert res.failed and any("more than one paper" in r for r in res.reasons)


def test_pure_tooling_is_routed_not_failed() -> None:
    res = classify(["src/a4b/checker.py", "docs/PROJECT_PLAN.md", "examples/papers/PMC_DEMO/PMC0000001/paper.yaml", "papers/README.md"])
    assert res.kind == "tooling" and not res.failed
    assert res.reasons == ["tooling, needs owner review"]


def test_empty_change_list() -> None:
    res = classify([])
    assert res.kind == "empty" and not res.failed


@pytest.mark.parametrize("bad", ["papers/ab/../../src/x.py", "/etc/passwd", "papers//ab/x/y.yaml", "papers\\ab\\x\\y"])
def test_unusable_paths_fail(bad: str) -> None:
    assert classify([bad]).failed


def test_odd_content_names_fail() -> None:
    assert classify(["papers/ab/PMC 1/paper.yaml"]).failed
    assert classify(["datasets/$(x)/parse.py"]).failed


def _run(stdin: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(GUARD), *args], input=stdin, text=True, capture_output=True)


def test_cli_exit_codes_and_github_output(tmp_path: Path) -> None:
    out = tmp_path / "out"
    ok = _run("\n".join(CLEAN) + "\n", "--github-output", str(out))
    assert ok.returncode == 0
    assert out.read_text().splitlines() == ["kind=content", f"papers={PAPER}", "datasets=datasets/GSE1"]
    assert _run("\n".join(CLEAN + ["src/a4b/cli.py"]) + "\n").returncode == 1
    assert _run("src/a4b/cli.py\n").returncode == 0
    assert _run("").returncode == 0


def test_cli_null_separated_input() -> None:
    assert _run(f"{PAPER}/paper.yaml\0src/a4b/cli.py\0", "--null").returncode == 1
    assert _run(f"{PAPER}/paper.yaml\0", "--null").returncode == 0


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def test_workflow_has_no_pull_request_target_or_secrets(workflow: dict) -> None:
    text = WORKFLOW.read_text()
    assert "pull_request_target" not in text
    assert "secrets." not in text
    triggers = workflow[True]
    assert set(triggers) == {"push", "pull_request"}


def test_workflow_permissions_are_read_only(workflow: dict) -> None:
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        assert job.get("permissions", workflow["permissions"]) == {"contents": "read"}, name


def test_workflow_uses_only_github_actions_and_no_deploy(workflow: dict) -> None:
    uses = [s["uses"] for job in workflow["jobs"].values() for s in job["steps"] if "uses" in s]
    assert uses and all(u.startswith("actions/") for u in uses), uses
    text = WORKFLOW.read_text()
    assert "pages" not in text.lower() and "deploy" not in text.lower()


def test_stage1_is_static_only(workflow: dict) -> None:
    for name in ("stage1", "stage2"):
        script = "\n".join(s.get("run", "") for s in workflow["jobs"][name]["steps"])
        assert "a4b check-dataset" in script and "--static-only" in script
        assert "parse.py" not in script.replace("never executed", "")
        assert "run-dataset" not in script
    assert workflow["jobs"]["stage2"]["needs"] == ["guard", "stage1"]


def test_copy_folder_replaces_existing_folder_with_pr_version(tmp_path: Path) -> None:
    from ci_copy_folder import copy_folder

    pr, trusted = tmp_path / "pr", tmp_path / "trusted"
    for root, text in ((pr, "new in pull request"), (trusted, "old on main")):
        (root / PAPER).mkdir(parents=True)
        (root / PAPER / "claims.yaml").write_text(text)
    (trusted / PAPER / "deleted_by_pr.yaml").write_text("x")
    copy_folder(pr, trusted, PAPER)
    assert (trusted / PAPER / "claims.yaml").read_text() == "new in pull request"
    assert not (trusted / PAPER / "PMC1234567").exists()
    assert not (trusted / PAPER / "deleted_by_pr.yaml").exists()


def test_copy_folder_adds_new_folder_and_rejects_missing(tmp_path: Path) -> None:
    from ci_copy_folder import copy_folder

    (tmp_path / "pr" / "datasets/G1").mkdir(parents=True)
    (tmp_path / "pr" / "datasets/G1" / "manifest.yaml").write_text("m")
    (tmp_path / "trusted").mkdir()
    copy_folder(tmp_path / "pr", tmp_path / "trusted", "datasets/G1")
    assert (tmp_path / "trusted/datasets/G1/manifest.yaml").read_text() == "m"
    with pytest.raises(FileNotFoundError):
        copy_folder(tmp_path / "pr", tmp_path / "trusted", "datasets/G2")


def test_stage2_uses_copy_script(workflow: dict) -> None:
    script = "\n".join(s.get("run", "") for s in workflow["jobs"]["stage2"]["steps"])
    assert script.count("trusted/scripts/ci_copy_folder.py") == 1
    assert "cp -a" not in script


def _step(workflow: dict, job: str, step_id: str) -> dict:
    return next(s for s in workflow["jobs"][job]["steps"] if s.get("id") == step_id)


def _run_select(workflow: dict, tmp_path: Path, base_has_guard: bool) -> tuple[str, str]:
    (tmp_path / "trusted" / "scripts").mkdir(parents=True)
    if base_has_guard:
        (tmp_path / "trusted" / "scripts" / "ci_path_guard.py").write_text("")
    out = tmp_path / "gh_output"
    res = subprocess.run(
        ["bash", "-e", "-c", _step(workflow, "guard", "select")["run"]],
        cwd=tmp_path, env={"GITHUB_OUTPUT": str(out), "PATH": "/usr/bin:/bin"}, text=True, capture_output=True, check=True,
    )
    return out.read_text().strip(), res.stdout


def test_guard_comes_from_base_branch_when_present(workflow: dict, tmp_path: Path) -> None:
    out, stdout = _run_select(workflow, tmp_path, base_has_guard=True)
    assert out == "guard=trusted/scripts/ci_path_guard.py"
    assert "::warning::" not in stdout


def test_guard_bootstrap_warns_and_uses_pr_copy(workflow: dict, tmp_path: Path) -> None:
    out, stdout = _run_select(workflow, tmp_path, base_has_guard=False)
    assert out == "guard=pr/scripts/ci_path_guard.py"
    assert "::warning::" in stdout


def test_guard_job_checks_out_base_and_runs_selected_guard(workflow: dict) -> None:
    steps = workflow["jobs"]["guard"]["steps"]
    assert any(s.get("with", {}).get("path") == "trusted" and "base.ref" in s["with"]["ref"] for s in steps if "uses" in s)
    run = _step(workflow, "guard", "guard")
    assert run["env"]["GUARD"] == "${{ steps.select.outputs.guard }}"
    assert '"$GUARD"' in run["run"] and "scripts/ci_path_guard.py" not in run["run"]


def _tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def test_stage2_copies_every_folder_before_any_check(workflow: dict) -> None:
    script = "\n".join(s.get("run", "") for s in workflow["jobs"]["stage2"]["steps"])
    assert script.count("ci_copy_folder.py") == 1
    assert script.index("ci_copy_folder.py") < script.index("a4b check-paper") < script.index("a4b check-dataset")
    assert "$papers $datasets" in script


@pytest.mark.slow
def test_paper_passes_and_static_dataset_check_requires_copied_dataset(tmp_path: Path) -> None:
    import os
    import shutil

    from ci_copy_folder import copy_all

    pr, trusted = tmp_path / "pr", tmp_path / "trusted"
    shutil.copytree(REPO_ROOT / "examples", pr, symlinks=False)
    shutil.copytree(REPO_ROOT / "examples", trusted, symlinks=False)
    shutil.rmtree(trusted / "papers")
    shutil.rmtree(trusted / "datasets")
    shutil.move(str(pr / "papers" / "PMC_DEMO" / "PMC0000001"), str(pr / "papers" / "PMC0000" / "PMC0000001"))
    shutil.rmtree(pr / "papers" / "PMC_DEMO")
    paper, dataset = "papers/PMC0000/PMC0000001", "datasets/GSE_DEMO_01"
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}

    def check_paper() -> int:
        return subprocess.run(
            [
                sys.executable, "-m", "a4b.cli", "check-paper",
                "--text", str(trusted / "trusted_corpus" / "PMC0000001.txt"),
                str(trusted / paper),
            ],
            env=env, capture_output=True,
        ).returncode

    def check_dataset() -> int:
        return subprocess.run(
            [sys.executable, "-m", "a4b.cli", "check-dataset", "--static-only", str(trusted / dataset)],
            env=env, capture_output=True,
        ).returncode

    copy_all(pr, trusted, [paper])
    assert check_paper() == 0
    assert check_dataset() != 0
    copy_all(pr, trusted, [paper, dataset])
    assert check_dataset() == 0


def test_stage1_has_all_folders_in_one_tree(workflow: dict) -> None:
    steps = workflow["jobs"]["stage1"]["steps"]
    assert any(s.get("uses", "").startswith("actions/checkout@") and "with" not in s for s in steps)


def test_symlink_inside_content_folder_is_refused_naming_the_path(tmp_path: Path) -> None:
    from ci_copy_folder import copy_all, verify_folder

    pr, trusted = tmp_path / "pr", tmp_path / "trusted"
    _tree(pr, {f"{PAPER}/claims.yaml": "x"})
    (pr / PAPER / "paper.yaml").symlink_to("/etc/passwd")
    trusted.mkdir()
    with pytest.raises(ValueError, match=f"{PAPER}/paper.yaml"):
        verify_folder(pr, PAPER)
    with pytest.raises(ValueError, match="symlink"):
        copy_all(pr, trusted, [PAPER])
    assert not (trusted / PAPER).exists()


def test_symlinked_folder_and_nested_symlink_are_refused(tmp_path: Path) -> None:
    from ci_copy_folder import verify_folder

    _tree(tmp_path, {"elsewhere/a.txt": "x", "datasets/G1/sub/f.txt": "x"})
    (tmp_path / "datasets/G2").symlink_to(tmp_path / "elsewhere")
    (tmp_path / "datasets/G1/sub/link").symlink_to("f.txt")
    with pytest.raises(ValueError, match="datasets/G2"):
        verify_folder(tmp_path, "datasets/G2")
    with pytest.raises(ValueError, match="datasets/G1/sub/link"):
        verify_folder(tmp_path, "datasets/G1")


def test_stage1_runs_verify_before_checks(workflow: dict) -> None:
    script = "\n".join(s.get("run", "") for s in workflow["jobs"]["stage1"]["steps"])
    assert script.index("ci_copy_folder.py --verify") < script.index("a4b check-paper")


def test_removed_folder_fails_in_verify_and_copy(tmp_path: Path) -> None:
    from ci_copy_folder import copy_all

    (tmp_path / "pr").mkdir()
    _tree(tmp_path / "trusted", {f"{PAPER}/claims.yaml": "old"})
    with pytest.raises(FileNotFoundError, match="owner review"):
        copy_all(tmp_path / "pr", tmp_path / "trusted", [PAPER])
    res = subprocess.run([sys.executable, str(REPO_ROOT / "scripts/ci_copy_folder.py"), "--verify", str(tmp_path / "pr"), PAPER], capture_output=True, text=True)
    assert res.returncode == 1 and "owner review" in res.stdout and PAPER in res.stdout


def test_workflow_states_it_is_advisory() -> None:
    assert WORKFLOW.read_text().startswith("# Advisory only")


def test_ci_tests_step_emits_error_annotations_on_failure() -> None:
    ci = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    step = ci["jobs"]["tests"]["steps"][-1]
    script = step.get("run", "")
    assert "pytest" in script and "-n auto" in script
    assert "::error" in script
    assert "sys.exit(rc)" in script


def test_ci_tests_matrix_shards_cover_all_test_files_without_gaps_or_duplicates() -> None:
    ci = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    tests_job = ci["jobs"]["tests"]
    strategy = tests_job["strategy"]
    assert strategy["fail-fast"] is False
    shards = strategy["matrix"]["shard"]
    assert shards == [0, 1, 2, 3]

    step = tests_job["steps"][-1]
    assert step["env"] == {"SHARD_INDEX": "${{ matrix.shard }}", "SHARD_TOTAL": "4"}
    assert "--dist loadfile" in step["run"]

    all_files = sorted(
        p.relative_to(REPO_ROOT).as_posix()
        for p in (REPO_ROOT / "tests").rglob("*.py")
        if p.name.startswith("test_") or p.name.endswith("_test.py")
    )
    assert len(all_files) >= 100
    shard_total = int(step["env"]["SHARD_TOTAL"])
    per_shard = [[f for i, f in enumerate(all_files) if i % shard_total == s] for s in shards]
    assert all(len(group) > 0 for group in per_shard)
    combined = [f for group in per_shard for f in group]
    assert len(combined) == len(all_files)
    assert len(set(combined)) == len(all_files)
    assert set(combined) == set(all_files)


def _stored_papers_check_step(ci: dict) -> dict:
    job = ci["jobs"]["check-stored-papers"]
    return next(s for s in job["steps"] if s.get("name") == "Check every stored paper entry under papers/")


def test_ci_check_stored_papers_workflow_contract_and_real_corpus_partition() -> None:
    ci = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = ci["jobs"]["check-stored-papers"]
    assert job["name"] == "check stored paper entries"
    assert job.get("permissions", ci["permissions"]) == {"contents": "read"}
    assert job["timeout-minutes"] >= 30
    strategy = job["strategy"]
    assert strategy["fail-fast"] is False
    shards = strategy["matrix"]["shard"]
    assert shards == list(range(len(shards))) and len(shards) >= 4

    step = _stored_papers_check_step(ci)
    assert step["env"] == {"SHARD_INDEX": "${{ matrix.shard }}", "SHARD_TOTAL": str(len(shards))}
    assert "LC_ALL=C sort -u" in step["run"]
    assert "a4b.kan116_exclusions --repo-root . --validate-only" in step["run"]
    assert 'a4b check-paper "$d" --no-fetch' in step["run"]
    assert '"$rc" -ne 0' in step["run"] and '"$rc" -ne 2' in step["run"]

    paper_dirs = sorted({
        p.parent.relative_to(REPO_ROOT).as_posix()
        for name in ("paper.yaml", "experiments.yaml", "claims.yaml")
        for p in (REPO_ROOT / "papers").rglob(name)
    })
    assert len(paper_dirs) >= 1
    shard_total = int(step["env"]["SHARD_TOTAL"])
    per_shard = [[d for i, d in enumerate(paper_dirs) if i % shard_total == s] for s in shards]
    combined = [d for group in per_shard for d in group]
    assert len(combined) == len(paper_dirs)
    assert len(set(combined)) == len(paper_dirs)
    assert set(combined) == set(paper_dirs)


def _setup_stored_papers_test_env(tmp_path: Path, paper_outcomes: dict[str, tuple[int, dict]]) -> tuple[Path, Path, dict[str, str]]:
    repo = tmp_path / "repo"
    (repo / "papers").mkdir(parents=True)
    (repo / "registry").mkdir(parents=True)
    (repo / "registry" / "kan116_legacy_exclusions.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "paper_count": 1,
                "total_max_errors": 2,
                "papers": {
                    "PMC_LEG": {"max_errors": 2, "reasons": ["primary_name"]},
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    for pid in sorted(paper_outcomes):
        pdir = repo / "papers" / pid[:7] / pid
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "paper.yaml").write_text(f"schema_version: '0.4'\npaper_id: {pid}\n", encoding="utf-8")

    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    shim_py = tmp_path / "shim"
    shim_py.mkdir()
    outcomes_path = tmp_path / "outcomes.json"
    outcomes_path.write_text(
        json.dumps({k: {"rc": v[0], "payload": v[1]} for k, v in paper_outcomes.items()}),
        encoding="utf-8",
    )
    log_path = tmp_path / "checked.log"

    (shim_bin / "python").write_text(
        f"#!/bin/sh\nexec {sys.executable!r} \"$@\"\n",
        encoding="utf-8",
    )
    (shim_bin / "python").chmod(0o755)

    (shim_bin / "a4b").write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "assert sys.argv[1] == 'check-paper' and sys.argv[3] == '--no-fetch', sys.argv\n"
        "d = sys.argv[2]\n"
        "with open(os.environ['TEST_LOG_PATH'], 'a', encoding='utf-8') as f:\n"
        "    f.write(d + '\\n')\n"
        "outcomes = json.loads(Path(os.environ['TEST_OUTCOMES_PATH']).read_text(encoding='utf-8'))\n"
        "sys.exit(outcomes[Path(d).name]['rc'])\n",
        encoding="utf-8",
    )
    (shim_bin / "a4b").chmod(0o755)

    (shim_py / "sitecustomize.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "if os.environ.get('TEST_OUTCOMES_PATH'):\n"
        "    import a4b.check_paper as cp\n"
        "    def _stub_main(argv):\n"
        "        pid = Path(argv[0]).name\n"
        "        entry = json.loads(Path(os.environ['TEST_OUTCOMES_PATH']).read_text(encoding='utf-8'))[pid]\n"
        "        print(json.dumps(entry['payload']))\n"
        "        return entry['rc']\n"
        "    cp.main = _stub_main\n",
        encoding="utf-8",
    )

    env = {
        "PATH": f"{shim_bin}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": f"{shim_py}{os.pathsep}{REPO_ROOT / 'src'}",
        "TEST_OUTCOMES_PATH": str(outcomes_path),
        "TEST_LOG_PATH": str(log_path),
    }
    return repo, log_path, env


def test_ci_check_stored_papers_sharding_script_partitions_and_enforces_exclusions(tmp_path: Path) -> None:
    ci = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    step = _stored_papers_check_step(ci)
    shards = ci["jobs"]["check-stored-papers"]["strategy"]["matrix"]["shard"]
    shard_total = int(step["env"]["SHARD_TOTAL"])

    # Include >= shard_total entries covering rc=0, rc=2, and valid rc=1 legacy exclusion
    outcomes = {
        f"PMC_OK_{i:02d}": (0, {"result": "passed", "errors": []})
        for i in range(8)
    }
    outcomes["PMC_NC_01"] = (2, {"result": "not checked", "errors": []})
    outcomes["PMC_LEG"] = (
        1,
        {
            "result": "refused",
            "errors": [{"kind": "FORMAT", "message": "claims[0]: UNRESOLVED:foo is too long (100 chars)"}],
        },
    )

    repo, log_path, base_env = _setup_stored_papers_test_env(tmp_path, outcomes)
    expected_dirs = sorted(f"papers/{pid[:7]}/{pid}" for pid in outcomes)

    for s in shards:
        res = subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=repo,
            env={**base_env, "SHARD_INDEX": str(s), "SHARD_TOTAL": str(shard_total)},
            text=True,
            capture_output=True,
        )
        assert res.returncode == 0, f"shard {s} failed:\nstdout={res.stdout}\nstderr={res.stderr}"

    logged = log_path.read_text(encoding="utf-8").splitlines()
    assert len(logged) == len(expected_dirs)
    assert len(set(logged)) == len(expected_dirs)
    assert set(logged) == set(expected_dirs)

    # Fewer papers than shard_total: higher shards check 0 entries and still succeed cleanly
    small_repo, small_log, small_env = _setup_stored_papers_test_env(
        tmp_path / "small",
        {"PMC_ONLY_1": (0, {"result": "passed", "errors": []})},
    )
    for s in shards:
        res = subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=small_repo,
            env={**small_env, "SHARD_INDEX": str(s), "SHARD_TOTAL": str(shard_total)},
            text=True,
            capture_output=True,
        )
        assert res.returncode == 0, res.stderr
    assert small_log.read_text(encoding="utf-8").splitlines() == ["papers/PMC_ONL/PMC_ONLY_1"]

    # Fail closed on rc=3/rc=4 (even if listed in legacy exclusions) and on unlisted rc=1
    for label, pid, rc, payload in (
        ("unlisted_rc1", "PMC_BAD1", 1, {"result": "refused", "errors": [{"kind": "FORMAT", "message": "bad"}]}),
        ("error_rc4_even_legacy", "PMC_LEG", 4, {"result": "error", "errors": []}),
        ("usage_rc3", "PMC_BAD3", 3, {"result": "error", "errors": []}),
    ):
        bad_repo, _, bad_env = _setup_stored_papers_test_env(tmp_path / label, {pid: (rc, payload)})
        res = subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=bad_repo,
            env={**bad_env, "SHARD_INDEX": "0", "SHARD_TOTAL": str(shard_total)},
            text=True,
            capture_output=True,
        )
        assert res.returncode != 0, f"{label} unexpectedly passed"
        assert "::error::Stored entry" in res.stderr

    # Invalid shard index and empty papers/ directory fail loudly
    bad_idx = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=repo,
        env={**base_env, "SHARD_INDEX": str(shard_total), "SHARD_TOTAL": str(shard_total)},
        text=True,
        capture_output=True,
    )
    assert bad_idx.returncode != 0

    empty_repo, _, empty_env = _setup_stored_papers_test_env(tmp_path / "empty", {})
    empty_res = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=empty_repo,
        env={**empty_env, "SHARD_INDEX": "0", "SHARD_TOTAL": str(shard_total)},
        text=True,
        capture_output=True,
    )
    assert empty_res.returncode != 0
