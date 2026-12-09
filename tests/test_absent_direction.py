"""direction: absent. A descriptive relation the authors looked for and report as not there.

Before this direction, "BDNF was not found in T cell subsets" had no way into an entry: expressed_in took only
present, and the effect nulls (no_effect_on, not_associated_with) need a comparison and say "no change", not
"not there". absent is allowed only with expressed_in, binds, component_of and localizes_to. marker_of keeps
present alone, because a marker defined by its absence is written as expressed_in with direction absent."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import blind_pass, site  # noqa: E402
from a4b.schema_v02 import validate_entry_docs  # noqa: E402

V03_ENTRY = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.3" / "papers" / "PMC0000" / "PMC0000003"
ABSENT_PREDICATES = ("expressed_in", "binds", "component_of", "localizes_to")


def _entry() -> dict[str, Any]:
    return {name: yaml.safe_load((V03_ENTRY / f"{name}.yaml").read_text(encoding="utf-8"))
            for name in ("paper", "experiments", "claims")}


def _absent_claim(predicate: str = "expressed_in", direction: str = "absent") -> dict[str, Any]:
    """A fixture absence: FAKE_GENE_1 protein looked for in fixture T cells and not detected."""
    return {
        "claim_id": "K152.abs01",
        "subject": {"kind": "protein", "label": "FAKE_GENE_1"},
        "predicate": predicate,
        "object": {"kind": "cell_type", "label": "fixture T cells"},
        "direction": direction,
        "context_id": "ctx_cohort",
        "significance": "not_tested",
        "claim_type": "qualitative_result",
        "asserted_strength": "descriptive",
        "author_certainty": "demonstrated",
        "backed_by": ["K152.e01"],
        "rests_on": "text",
        "locator": {"section": "Results", "quote": "FAKE_GENE_1 RNA was higher in fixture disease A donors than in "
                                                   "fixture healthy donors."},
    }


def _with(claim: dict[str, Any]) -> list[str]:
    entry = _entry()
    entry["claims"]["claims"].append(claim)
    return validate_entry_docs(entry, skip_registry=True)


def test_fixture_entry_is_valid_before_any_change() -> None:
    assert validate_entry_docs(_entry(), skip_registry=True) == []


@pytest.mark.parametrize("predicate", ABSENT_PREDICATES)
def test_absent_is_accepted_on_the_four_descriptive_predicates(predicate: str) -> None:
    assert _with(_absent_claim(predicate)) == []


def test_present_still_accepted_on_expressed_in() -> None:
    assert _with(_absent_claim("expressed_in", "present")) == []


def test_marker_of_refuses_absent_and_points_to_expressed_in() -> None:
    errs = _with(_absent_claim("marker_of"))
    assert any("marker_of takes direction present" in e and "expressed_in with direction absent" in e for e in errs), errs


@pytest.mark.parametrize(
    "predicate",
    ["modifies", "occurs_in", "differs_between", "under_selection_in", "gained_in", "lost_in", "precedes"],
)
def test_absent_is_refused_outside_the_four_predicates(predicate: str) -> None:
    errs = _with(_absent_claim(predicate))
    assert any("direction absent is written only with expressed_in, binds, component_of or localizes_to" in e
               for e in errs), errs


@pytest.mark.parametrize("predicate", ["increases", "decreases", "no_effect_on", "not_associated_with"])
def test_effect_and_association_predicates_refuse_absent(predicate: str) -> None:
    claim = _absent_claim(predicate)
    claim["subject"] = {"action": "treatment", "entity": {"kind": "chemical", "label": "fixture drug A"}}
    claim["comparison"] = {"type": "two_group", "comparator": {"label": "untreated"}}
    errs = _with(claim)
    assert errs and all(".direction" in e or ".predicate" in e for e in errs), errs


def test_every_schema_direction_has_site_text_glyph_viewer_pill_and_blind_pass_alias() -> None:
    """A direction the schema accepts and the site cannot name stops the site build (site.plain raises)."""
    schema = json.loads((REPO_ROOT / "schema" / "v0.3" / "claims.schema.json").read_text(encoding="utf-8"))
    directions = set(schema["$defs"]["direction"]["enum"])
    assert "absent" in directions
    assert directions <= set(site.DIRECTIONS)
    assert set(site.ABSENT_PHRASES) == set(ABSENT_PREDICATES)
    assert "absent" in site.DIRECTION_GLYPHS
    assert "case 'absent':" in (REPO_ROOT / "web" / "assets" / "paper_viewer.js").read_text(encoding="utf-8")
    assert blind_pass._norm_direction("absent", "expressed_in") == "absent"
    assert blind_pass._norm_direction("not_detected", "expressed_in") == "absent"


def _site_claim(**kw: Any) -> dict[str, Any]:
    claim = {"subject": {"type": "protein", "id": "UNRESOLVED:FAKE_GENE_1"}, "predicate": "expressed_in",
             "object": {"type": "cell_type", "id": "UNRESOLVED:fixture T cells"}, "direction": "absent",
             "claim_type": "qualitative_result", "asserted_strength": "descriptive",
             "author_certainty": "demonstrated", "qualifiers": {}}
    claim.update(kw)
    return claim


class _NoRegistry:
    def get(self, _: str) -> None:
        return None


@pytest.mark.parametrize(
    "predicate, phrase",
    [("expressed_in", "is not expressed in"), ("binds", "does not bind"),
     ("component_of", "is not a component of"), ("localizes_to", "is not found in")],
)
def test_site_reads_an_absence_as_the_negated_relation(predicate: str, phrase: str) -> None:
    text, _ = site.claim_sentence(_NoRegistry(), _site_claim(predicate=predicate))
    assert text == f"FAKE_GENE_1 {phrase} fixture T cells.", text


def test_site_never_reads_an_absence_as_presence() -> None:
    text, _ = site.claim_sentence(_NoRegistry(), _site_claim())
    assert "is expressed in" not in text
    present, _ = site.claim_sentence(_NoRegistry(), _site_claim(direction="present"))
    assert present == "FAKE_GENE_1 is expressed in fixture T cells."


def test_site_with_a_perturbation_subject_records_the_object_as_absent() -> None:
    claim = _site_claim(subject={"type": "perturbation", "kind": "knockout", "target": "UNRESOLVED:FAKE_GENE_2"},
                        object={"type": "protein", "id": "UNRESOLVED:FAKE_GENE_1"})
    text, _ = site.claim_sentence(_NoRegistry(), claim)
    assert text == "With knockout of FAKE_GENE_2, the paper records FAKE_GENE_1 as absent."

