"""KAN-131 and KAN-183: contributor licence terms, LICENSE-DATA fixes, and DOI dataset_id rules."""

from __future__ import annotations

import json
from pathlib import Path
import re

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
EXP_SCHEMA = REPO_ROOT / "schema" / "v0.2" / "experiments.schema.json"
LICENSE_DATA = REPO_ROOT / "LICENSE-DATA.md"
JOIN_DOC = REPO_ROOT / "docs" / "JOIN.md"
PR_TEMPLATE = REPO_ROOT / ".github" / "pull_request_template.md"
SCHEMA_DOC = REPO_ROOT / "docs" / "SCHEMA_V0_3.md"
PROCEDURE_DOC = REPO_ROOT / "docs" / "PROCEDURE.md"


@pytest.mark.parametrize("path", [LICENSE_DATA, JOIN_DOC, PR_TEMPLATE])
def test_inbound_contributor_licence_terms_present(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for folder in ("papers/", "registry/", "schema/", "concepts/", "signatures/"):
        assert folder in text, f"{path.name} missing {folder}"
    assert "CC BY 4.0" in text
    assert "LICENSE-DATA.md" in text
    assert "MIT" in text
    assert "LICENSE" in text


def test_license_data_quote_policy_and_third_party_sources() -> None:
    text = LICENSE_DATA.read_text(encoding="utf-8")
    assert "The project does not store or redistribute it." not in text
    assert "CC0" in text and "CC BY" in text
    assert "CC BY-SA" in text
    assert "sentence_sha256" in text
    assert "short_anchor" in text
    assert "registry/seed_terms.yaml" in text
    assert "UBERON" in text and "CC BY 3.0" in text
    assert "EFO" in text and "Apache 2.0" in text


@pytest.mark.parametrize("path", [SCHEMA_DOC, JOIN_DOC, PROCEDURE_DOC])
def test_doi_dataset_id_rules_and_examples_documented(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for repo_token in ("figshare", "Zenodo", "Dryad"):
        assert repo_token in text, f"{path.name} missing {repo_token}"
    for doi_prefix in ("10.6084/m9.figshare.", "10.5281/zenodo.", "10.5061/dryad."):
        assert doi_prefix in text, f"{path.name} missing {doi_prefix}"
    for example_id in ("figshare_00000001", "zenodo_00000001", "dryad_00000001", "dryad_aa0b1c2d_1"):
        assert example_id in text, f"{path.name} missing {example_id}"


def test_doi_dataset_id_examples_match_experiments_schema_pattern() -> None:
    schema = json.loads(EXP_SCHEMA.read_text(encoding="utf-8"))
    ds_id_schema = schema["$defs"]["dataset"]["properties"]["dataset_id"]
    pattern = ds_id_schema["else"]["pattern"]
    assert pattern == "^[A-Za-z0-9][A-Za-z0-9_-]*$"

    for example_id in ("figshare_00000001", "zenodo_00000001", "dryad_00000001", "dryad_aa0b1c2d_1"):
        assert re.fullmatch(pattern, example_id) is not None
        assert re.search(r"\s", example_id) is None


@pytest.mark.parametrize("name", ["docs/JOIN.md", "docs/PROCEDURE.md", "README.md", "CONTRIBUTING.md"])
def test_contributor_docs_do_not_point_at_the_retired_schema_doc(name: str) -> None:
    assert "SCHEMA_V0_2.md" not in (REPO_ROOT / name).read_text(encoding="utf-8")
