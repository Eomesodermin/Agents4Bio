"""KAN-218 polish: find_repo_root() cwd fallback, check-paper stderr surfacing, and PR body/template clarity."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
SRC_DIR = REPO_ROOT / "src"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(SRC_DIR))

import a4b.registry as reg  # noqa: E402
import ci_paper_gate as gate  # noqa: E402

JOIN_MD = REPO_ROOT / "docs" / "JOIN.md"
PR_TEMPLATE = REPO_ROOT / ".github" / "pull_request_template.md"


def test_find_repo_root_falls_back_to_cwd_requiring_registry_and_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_site_pkg = tmp_path / "venv" / "lib" / "python3.13" / "site-packages" / "a4b"
    fake_site_pkg.mkdir(parents=True)
    fake_reg_file = fake_site_pkg / "registry.py"
    fake_reg_file.write_text("# non-editable install\n", encoding="utf-8")
    fake_schema_file = fake_site_pkg / "schema_v02.py"
    fake_schema_file.write_text("# non-editable install\n", encoding="utf-8")

    # Directory with registry/seed_terms.yaml alone (no schema/) is not accepted by cwd fallback.
    reg_only = tmp_path / "reg_only"
    (reg_only / "registry").mkdir(parents=True)
    (reg_only / "registry" / "seed_terms.yaml").write_text("registry_version: '1.0'\n", encoding="utf-8")

    monkeypatch.setattr(reg, "__file__", str(fake_reg_file))
    monkeypatch.chdir(reg_only)
    with pytest.raises(FileNotFoundError):
        reg.find_repo_root(fake_schema_file)

    # Directory containing both registry/seed_terms.yaml and schema/ succeeds.
    fake_repo = tmp_path / "cloned_repo"
    (fake_repo / "registry").mkdir(parents=True)
    (fake_repo / "registry" / "seed_terms.yaml").write_text("registry_version: '1.0'\n", encoding="utf-8")
    (fake_repo / "schema").mkdir()
    nested_cwd = fake_repo / "papers" / "PMC0000" / "PMC0000001"
    nested_cwd.mkdir(parents=True)

    monkeypatch.chdir(nested_cwd)
    assert reg.find_repo_root(fake_schema_file) == fake_repo.resolve()

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    monkeypatch.chdir(outside_dir)
    with pytest.raises(FileNotFoundError):
        reg.find_repo_root(fake_schema_file)


def test_stage_and_check_entry_surfaces_stderr_on_non_json_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "scripts").mkdir()
    (repo / "scripts" / "check_path_leaks.py").write_text("# unused\n", encoding="utf-8")

    cls = gate.FileClassification(
        kind="new",
        pmcid="PMC0000001",
        shard="PMC0000",
        folder="papers/PMC0000/PMC0000001",
    )
    raw_blobs = {
        "paper.yaml": b'schema_version: "0.2"\npaper_id: "PMC0000001"\n',
        "experiments.yaml": b'schema_version: "0.2"\nmodels: []\n',
        "claims.yaml": b'schema_version: "0.2"\nclaims: []\ncitations: []\n',
    }

    long_tail = "ValueError: " + ("x" * 350)

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            4,
            stdout="",
            stderr=f"Traceback (most recent call last):\n  File 'x.py', line 1\n{long_tail}\n\n",
        )

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    stage_out, errs = gate._stage_and_check_entry(repo, cls, raw_blobs)
    assert stage_out is None
    assert len(errs) == 1
    assert errs[0].startswith("check-paper failed with exit code 4: ValueError: ")
    detail = errs[0].split(": ", 1)[1]
    assert len(detail) == 300

    # Falls back to last non-empty stdout line when stderr is empty.
    def fake_run_stdout(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 4, stdout="first line\nfatal stdout line\n", stderr="")

    monkeypatch.setattr(gate.subprocess, "run", fake_run_stdout)
    _, errs_stdout = gate._stage_and_check_entry(repo, cls, raw_blobs)
    assert errs_stdout == ["check-paper failed with exit code 4: fatal stdout line"]


def test_on_its_own_line_and_template_blocked_hint() -> None:
    expected = ["PR body must contain `Paper: PMC1234567` on its own line"]
    assert gate.check_body_rules("No paper header\n", "PMC1234567") == expected
    assert gate.check_body_rules("Summary: Paper: PMC1234567\n", "PMC1234567") == expected
    assert gate.check_body_rules("Paper: PMC1234567\n", "PMC1234567") == []

    # Current PR template with Paper: filled in must not trip Blocked: check.
    tmpl_text = PR_TEMPLATE.read_text(encoding="utf-8")
    assert "on its own line" in tmpl_text
    filled_tmpl = tmpl_text.replace("Paper: PMC<id>", "Paper: PMC1234567")
    assert gate.check_body_rules(filled_tmpl, "PMC1234567") == []

    # Legacy template's literal placeholder line is also treated cleanly, while real reasons still fail.
    legacy_body = (
        "Paper: PMC1234567\n"
        "Blocked (only if you stopped): the step, one heading from docs/JOIN.md, and the reason.\n"
    )
    assert gate.check_body_rules(legacy_body, "PMC1234567") == []
    # Multi-line Blocked: attacker cannot hide a real Blocked: line behind the legacy placeholder or Blocked: none
    smuggled_body = (
        "Paper: PMC1234567\n"
        "Blocked (only if you stopped): the step, one heading from docs/JOIN.md, and the reason.\n"
        "Blocked: step 4, paywalled\n"
    )
    assert gate.check_body_rules(smuggled_body, "PMC1234567") == [
        "PR body reports a `Blocked:` reason; resolve it or remove the line / set `Blocked: none`"
    ]
    assert gate.check_body_rules("Paper: PMC1234567\nBlocked: none\nBlocked: step 4, paywalled\n", "PMC1234567") == [
        "PR body reports a `Blocked:` reason; resolve it or remove the line / set `Blocked: none`"
    ]
    assert gate.check_body_rules("Paper: PMC1234567\nBlocked: step 4, paywalled\n", "PMC1234567") == [
        "PR body reports a `Blocked:` reason; resolve it or remove the line / set `Blocked: none`"
    ]

    join_text = JOIN_MD.read_text(encoding="utf-8")
    assert "on its own line" in join_text
    assert "the paper gate and the site read them" not in join_text
