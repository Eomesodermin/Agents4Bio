"""docs/JOIN.md wording that the join-flow dry run found wrong or missing."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
JOIN = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")


def test_stale_manual_merge_note_is_gone():
    assert "manual merge" not in JOIN
    assert "until the automated review-gate" not in JOIN
    assert "until the\nautomated review-gate" not in JOIN
    assert "REVIEW_AUTO_MERGE" in JOIN


def test_submit_is_named_with_dry_run_and_its_limit():
    assert "a4b submit" in JOIN
    assert "--dry-run" in JOIN
    assert "no option for the checklist or the run log" in JOIN
    assert "never with `a4b submit --ready`" in JOIN


def test_python3_and_version_check():
    assert "python3 --version" in JOIN
    assert "python3 -m venv .venv" in JOIN
    assert "python -m venv" not in JOIN.replace("python3 -m venv", "")
    assert "3.10" in JOIN


def test_starter_set_is_not_called_curated():
    assert "curated" not in JOIN
    sets = yaml.safe_load((REPO_ROOT / "src" / "a4b" / "priority_sets.yaml").read_text(encoding="utf-8"))["sets"]
    assert "queue" not in sets["starter"]["description"]
    assert "Take the first available paper" not in JOIN


def test_new_step_four_rules_are_present():
    assert "delivery: {mode: in_culture}" in JOIN
    assert "anchors or\naliases" in JOIN
    assert "--verify-licence" in JOIN
    assert "GITHUB_TOKEN" in JOIN


def test_figures_are_encouraged_and_webp_is_converted():
    flat = " ".join(JOIN.split())
    assert "Read the figures too, since many results appear only in a figure." in flat
    assert "convert it to PNG and read that" in flat
