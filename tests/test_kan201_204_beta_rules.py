"""KAN-201..204: beta policy docs, public issue form, and sponsor rules."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
JOIN_DOC = REPO_ROOT / "docs" / "JOIN.md"
PROCEDURE_DOC = REPO_ROOT / "docs" / "PROCEDURE.md"
SPONSORS_DOC = REPO_ROOT / "docs" / "SPONSORS.md"
README_DOC = REPO_ROOT / "README.md"
ISSUE_FORM = REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "paper-concern.yml"
ISSUE_CONFIG = REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "config.yml"


def _normalized_lower(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").lower().split())


@pytest.mark.parametrize("path", [JOIN_DOC, PROCEDURE_DOC])
def test_human_data_rule_documented(path: Path) -> None:
    lower = _normalized_lower(path)
    assert "processed/summary data only" in lower
    assert "controlled-access data" in lower
    assert "dbgap" in lower and "ega" in lower
    assert "individual/sample-level human data" in lower


@pytest.mark.parametrize("path", [JOIN_DOC, PROCEDURE_DOC])
def test_preprint_rule_documented(path: Path) -> None:
    lower = _normalized_lower(path)
    assert "biorxiv" in lower and "medrxiv" in lower
    assert "peer-reviewed published version" in lower
    assert "unpublished preprint is eligible as is" in lower
    assert "preprint doi/id" in lower


def test_paper_concern_issue_form_and_config() -> None:
    assert ISSUE_FORM.is_file()
    form = yaml.safe_load(ISSUE_FORM.read_text(encoding="utf-8"))
    assert isinstance(form, dict)
    assert form.get("name") == "Concern about a paper entry"
    assert form.get("description")
    assert form.get("labels") == ["paper-concern"]

    body = form.get("body")
    assert isinstance(body, list)
    by_label = {item["attributes"]["label"]: item for item in body if isinstance(item, dict) and "attributes" in item}

    expected_labels = (
        "Paper ID / PMC ID",
        "Link to the entry or claim",
        "What is wrong",
        "Supporting quote or link",
        "Optional suggested fix",
    )
    for label in expected_labels:
        assert label in by_label, f"missing field {label!r}"

    what_is_wrong = by_label["What is wrong"]
    assert what_is_wrong["type"] == "dropdown"
    assert what_is_wrong["attributes"]["options"] == [
        "factual error",
        "misread figure",
        "licence or data concern",
        "preprint superseded",
        "other",
    ]
    assert by_label["Paper ID / PMC ID"]["validations"]["required"] is True
    assert by_label["Optional suggested fix"]["validations"]["required"] is False

    assert ISSUE_CONFIG.is_file()
    cfg = yaml.safe_load(ISSUE_CONFIG.read_text(encoding="utf-8"))
    assert isinstance(cfg, dict)
    assert cfg.get("blank_issues_enabled") is True


def test_sponsors_doc_exists_and_linked_from_readme() -> None:
    assert SPONSORS_DOC.is_file()
    sponsors_lower = _normalized_lower(SPONSORS_DOC)
    assert "how sponsors are received" in sponsors_lower
    assert "non-editorial" in sponsors_lower
    assert "paper selection" in sponsors_lower
    assert "verdicts" in sponsors_lower
    assert "map edges" in sponsors_lower
    assert "no private early access" in sponsors_lower
    assert "cc by 4.0" in sponsors_lower
    assert "conflict-of-interest disclosure" in sponsors_lower

    readme_text = README_DOC.read_text(encoding="utf-8")
    assert "[docs/SPONSORS.md](docs/SPONSORS.md)" in readme_text
