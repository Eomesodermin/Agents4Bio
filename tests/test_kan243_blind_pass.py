"""KAN-243: blind second-pass claim comparison, omission aggregation, and CLI."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b.blind_pass import (  # noqa: E402
    DEFAULT_MIN_PAPERS,
    BlindPassError,
    aggregate_contributor_omissions,
    compare_claim_sets,
)
from a4b.cli import main as cli_main  # noqa: E402


def _entity(kind: str, label: str, eid: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": kind, "label": label}
    if eid is not None:
        out["id"] = eid
    return out


def _bio_claim(
    claim_id: str,
    subject: dict[str, Any],
    predicate: str,
    obj: dict[str, Any],
    direction: str,
    *,
    locator: dict[str, Any] | None = None,
) -> dict[str, Any]:
    claim: dict[str, Any] = {
        "claim_id": claim_id,
        "subject": subject,
        "predicate": predicate,
        "object": obj,
        "direction": direction,
    }
    if locator is not None:
        claim["locator"] = locator
    return claim


def _doc(claims: list[dict[str, Any]], paper_id: str = "PMC9000100") -> dict[str, Any]:
    return {"schema_version": "0.3", "paper_id": paper_id, "claims": claims}


def test_exact_and_synonym_case_insensitive_id_matches() -> None:
    primary = _doc([
        _bio_claim(
            "PMC9000100.c01",
            {"action": "treatment", "entity": _entity("chemical", "Rapamycin", "CHEBI:9168")},
            "decreases",
            _entity("protein", "Phospho-S6", "PR:000001"),
            "decrease",
            locator={"section": "Results", "sentence_sha256": "a" * 64, "short_anchor": "rapamycin decreased pS6"},
        ),
        _bio_claim(
            "PMC9000100.c02",
            _entity("gene", "TP53", "HGNC:11998"),
            "positively_associated_with",
            _entity("disease", "Breast cancer", "MONDO:0007254"),
            "increase",
        ),
    ])
    blind = _doc([
        _bio_claim(
            "blind.c01",
            {"action": "treatment", "entity": _entity("chemical", "sirolimus", "chebi:9168")},
            "decreases",
            _entity("protein", "p-S6 ribosomal protein", "pr:000001"),
            "decrease",
            locator={"section": "Results", "sentence_sha256": "a" * 64, "short_anchor": "rapamycin decreased pS6"},
        ),
        _bio_claim(
            "blind.c02",
            _entity("disease", "breast carcinoma", "mondo:0007254"),
            "positively_associated_with",
            _entity("gene", "p53", "hgnc:11998"),
            "increase",
        ),
    ])

    res = compare_claim_sets(primary, blind)
    assert res["summary"]["matched"] == 2
    assert res["summary"]["direction_conflicts"] == 0
    assert res["summary"]["primary_only"] == 0
    assert res["summary"]["blind_only"] == 0
    assert res["summary"]["total_unique_findings"] == 2
    assert res["summary"]["recall"] == pytest.approx(1.0)
    assert res["summary"]["omission_rate"] == pytest.approx(0.0)
    assert res["matched"][0]["locator_proximity"] == {
        "sentence_sha256_match": True,
        "short_anchor_match": True,
        "section_match": True,
    }


def test_direction_conflicts_not_treated_as_omissions() -> None:
    primary = _doc([
        _bio_claim(
            "PMC9000100.c01",
            {"action": "knockout", "entity": _entity("gene", "TSC2", "HGNC:12363")},
            "increases",
            _entity("pathway_or_process", "mTORC1 signaling", "GO:0031929"),
            "increase",
        ),
        _bio_claim(
            "PMC9000100.c02",
            _entity("gene", "AKT1", "HGNC:391"),
            "positively_associated_with",
            _entity("phenotype", "Cell growth", "GO:0016049"),
            "increase",
        ),
    ])
    blind = _doc([
        _bio_claim(
            "blind.c01",
            {"action": "knockout", "entity": _entity("gene", "TSC2", "hgnc:12363")},
            "decreases",
            _entity("pathway_or_process", "mTORC1 signaling", "GO:0031929"),
            "decrease",
        ),
        _bio_claim(
            "blind.c02",
            _entity("gene", "AKT1", "HGNC:391"),
            "negatively_associated_with",
            _entity("phenotype", "Cell growth", "GO:0016049"),
            "decrease",
        ),
    ])

    res = compare_claim_sets(primary, blind)
    assert res["summary"]["matched"] == 0
    assert res["summary"]["direction_conflicts"] == 2
    assert res["summary"]["primary_only"] == 0
    assert res["summary"]["blind_only"] == 0
    assert res["summary"]["total_unique_findings"] == 2
    assert res["summary"]["omission_rate"] == pytest.approx(0.0)
    assert [(c["primary_direction"], c["blind_direction"]) for c in res["direction_conflicts"]] == [
        ("increase", "decrease"),
        ("increase", "decrease"),
    ]


def test_primary_only_and_blind_only_omissions() -> None:
    primary = _doc([
        _bio_claim("p1", _entity("gene", "BRCA1", "HGNC:1100"), "binds", _entity("gene", "BARD1", "HGNC:952"), "present"),
        _bio_claim("p2", _entity("gene", "ATM", "HGNC:795"), "increases", _entity("gene", "TP53", "HGNC:11998"), "increase"),
    ])
    blind = _doc([
        _bio_claim("b1", _entity("gene", "BRCA1", "HGNC:1100"), "binds", _entity("gene", "BARD1", "HGNC:952"), "present"),
        _bio_claim("b2", _entity("gene", "CHEK2", "HGNC:16627"), "increases", _entity("gene", "TP53", "HGNC:11998"), "increase"),
        _bio_claim("b3", _entity("gene", "MDM2", "HGNC:6973"), "decreases", _entity("gene", "TP53", "HGNC:11998"), "decrease"),
    ])

    res = compare_claim_sets(primary, blind)
    assert [m["primary_claim_id"] for m in res["matched"]] == ["p1"]
    assert [p["claim_id"] for p in res["primary_only"]] == ["p2"]
    assert [b["claim_id"] for b in res["blind_only"]] == ["b2", "b3"]
    assert res["summary"]["total_unique_findings"] == 4
    assert res["summary"]["recall"] == pytest.approx(1 / 3)
    assert res["summary"]["omission_rate"] == pytest.approx(2 / 4)


def test_locator_proximity_tie_breaking_is_deterministic() -> None:
    subj = _entity("gene", "Drug X")
    obj = _entity("gene", "Gene Y")
    primary = _doc([
        _bio_claim("p_disc", subj, "increases", obj, "increase", locator={"section": "Discussion", "sentence_sha256": "2" * 64}),
        _bio_claim("p_res", subj, "increases", obj, "increase", locator={"section": "Results", "sentence_sha256": "1" * 64}),
    ])
    blind = _doc([
        _bio_claim("b_res", subj, "increases", obj, "increase", locator={"section": "Results", "sentence_sha256": "1" * 64}),
        _bio_claim("b_disc", subj, "increases", obj, "increase", locator={"section": "Discussion", "sentence_sha256": "2" * 64}),
    ])

    res1 = compare_claim_sets(primary, blind)
    res2 = compare_claim_sets(primary, _doc(list(reversed(blind["claims"]))))
    pairs1 = [(m["primary_claim_id"], m["blind_claim_id"]) for m in res1["matched"]]
    pairs2 = [(m["primary_claim_id"], m["blind_claim_id"]) for m in res2["matched"]]
    assert pairs1 == [("p_disc", "b_disc"), ("p_res", "b_res")]
    assert pairs2 == pairs1


@pytest.mark.parametrize(
    ("p_claims", "b_claims", "expected_recall", "expected_omission"),
    [
        ([], [], 0.0, 0.0),
        ([_bio_claim("p1", _entity("gene", "A"), "binds", _entity("gene", "B"), "present")], [], 0.0, 0.0),
        ([], [_bio_claim("b1", _entity("gene", "A"), "binds", _entity("gene", "B"), "present")], 0.0, 1.0),
    ],
)
def test_empty_claim_lists_guard_div_by_zero(
    p_claims: list[dict[str, Any]],
    b_claims: list[dict[str, Any]],
    expected_recall: float,
    expected_omission: float,
) -> None:
    res = compare_claim_sets(_doc(p_claims), _doc(b_claims))
    assert res["summary"]["recall"] == expected_recall
    assert res["summary"]["omission_rate"] == expected_omission


def test_method_performance_claims_compare_cleanly() -> None:
    primary = _doc([
        {
            "claim_id": "m1",
            "claim_kind": "method_performance",
            "method": {"kind": "method", "label": " scVI "},
            "task": {"label": "batch integration"},
            "comparator": {"kind": "method", "label": "Harmony"},
            "comparison_outcome": "outperforms",
        }
    ])
    blind = _doc([
        {
            "claim_id": "bm1",
            "claim_kind": "method_performance",
            "method": {"kind": "method", "label": "scvi"},
            "task": {"label": "Batch Integration"},
            "comparator": {"kind": "method", "label": "harmony"},
            "comparison_outcome": "equivalent",
        }
    ])
    res = compare_claim_sets(primary, blind)
    assert res["summary"]["direction_conflicts"] == 1
    assert res["summary"]["blind_only"] == 0


@pytest.mark.parametrize(
    "bad_doc",
    [None, ["not-a-dict"], "raw string", {}, {"claims": None}, {"claims": "not-a-list"}, {"claims": ["not-a-dict"]}],
)
def test_invalid_inputs_fail_loudly(bad_doc: Any) -> None:
    with pytest.raises(BlindPassError):
        compare_claim_sets(bad_doc, _doc([]))
    with pytest.raises(BlindPassError):
        compare_claim_sets(_doc([]), bad_doc)


def test_aggregate_contributor_omissions_above_and_below_threshold() -> None:
    assert DEFAULT_MIN_PAPERS == 5
    records: list[dict[str, Any]] = [
        {"contributor": "Alice", "contributor_id": 101, "blind_contributor_id": 202, "matched": 4, "blind_only": 1, "primary_only": 0}
        for _ in range(5)
    ] + [
        {"contributor": "bob", "contributor_id": 102, "blind_contributor_id": 202, "matched": 3, "blind_only": 1}
        for _ in range(4)
    ]

    agg = aggregate_contributor_omissions(records)
    assert agg["id:101"]["contributor"] == "Alice"
    assert agg["id:101"]["contributor_id"] == 101
    assert agg["id:101"]["papers"] == 5
    assert agg["id:101"]["matched"] == 20
    assert agg["id:101"]["blind_only"] == 5
    assert agg["id:101"]["omission_rate"] == pytest.approx(5 / 25)

    assert agg["id:102"]["contributor"] == "bob"
    assert agg["id:102"]["contributor_id"] == 102
    assert agg["id:102"]["papers"] == 4
    assert agg["id:102"]["matched"] == 12
    assert agg["id:102"]["blind_only"] == 4
    assert agg["id:102"]["omission_rate"] is None

    # Lowering threshold surfaces bob's omission rate.
    agg_low = aggregate_contributor_omissions(records, min_papers=4)
    assert agg_low["id:102"]["omission_rate"] == pytest.approx(4 / 16)


def test_aggregate_separates_distinct_numeric_ids_and_merges_login_renames() -> None:
    records = [
        # Two distinct numeric IDs sharing the same login stay separate.
        {"contributor": "alice", "contributor_id": 101, "blind_contributor_id": 202, "matched": 4, "blind_only": 1},
        {"contributor": "alice", "contributor_id": 999, "blind_contributor_id": 202, "matched": 2, "blind_only": 2},
        # Same numeric ID 101 across a login rename and an omitted login rolls up together.
        {"contributor": "alice-renamed", "contributor_id": 101, "blind_contributor_id": 202, "matched": 3, "blind_only": 0},
        {"contributor_id": 101, "blind_contributor_id": 202, "matched": 1, "blind_only": 1},
    ]
    agg = aggregate_contributor_omissions(records, min_papers=3)
    assert sorted(agg) == ["id:101", "id:999"]
    assert agg["id:101"]["papers"] == 3
    assert agg["id:101"]["contributor"] == "alice-renamed"
    assert agg["id:101"]["matched"] == 8
    assert agg["id:101"]["blind_only"] == 2
    assert agg["id:101"]["omission_rate"] == pytest.approx(2 / 10)
    assert agg["id:999"]["papers"] == 1
    assert agg["id:999"]["omission_rate"] is None


def test_aggregate_rejects_self_blind_pass_missing_ids_and_bad_threshold() -> None:
    with pytest.raises(BlindPassError, match="must differ"):
        aggregate_contributor_omissions([
            {"contributor": "alice", "contributor_id": 101, "blind_contributor_id": 101, "matched": 1, "blind_only": 0}
        ])
    # Explicit blind_contributor_id=None must not mask reviewer_id=101.
    with pytest.raises(BlindPassError, match="must differ"):
        aggregate_contributor_omissions([
            {"contributor": "alice", "contributor_id": 101, "blind_contributor_id": None, "reviewer_id": 101, "matched": 1, "blind_only": 0}
        ])
    # Matching logins fail even when numeric IDs differ.
    with pytest.raises(BlindPassError, match="must differ"):
        aggregate_contributor_omissions([
            {"contributor": "Alice", "contributor_id": 101, "blind_contributor": "alice", "blind_contributor_id": 202, "matched": 1, "blind_only": 0}
        ])
    # Missing primary or blind numeric IDs fail loudly.
    with pytest.raises(BlindPassError, match="contributor_id"):
        aggregate_contributor_omissions([
            {"contributor": "alice", "blind_contributor_id": 202, "matched": 1, "blind_only": 0}
        ])
    with pytest.raises(BlindPassError, match="blind_contributor_id"):
        aggregate_contributor_omissions([
            {"contributor": "alice", "contributor_id": 101, "matched": 1, "blind_only": 0}
        ])
    with pytest.raises(BlindPassError, match="min_papers"):
        aggregate_contributor_omissions([], min_papers=0)


def test_cli_compare_blind_json_and_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p_path = tmp_path / "primary.yaml"
    b_path = tmp_path / "blind.yaml"
    p_path.write_text(
        yaml.safe_dump(
            _doc([_bio_claim("c1", _entity("gene", "TP53", "HGNC:11998"), "increases", _entity("gene", "CDKN1A", "HGNC:1784"), "increase")]),
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    b_path.write_text(
        yaml.safe_dump(
            _doc([
                _bio_claim("b1", _entity("gene", "p53", "hgnc:11998"), "increases", _entity("gene", "p21", "HGNC:1784"), "increase"),
                _bio_claim("b2", _entity("gene", "BAX", "HGNC:959"), "increases", _entity("phenotype", "Apoptosis", "GO:0006915"), "increase"),
            ]),
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    rc = cli_main(["compare-blind", str(p_path), str(b_path), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["matched"] == 1
    assert payload["summary"]["blind_only"] == 1
    assert payload["summary"]["omission_rate"] == pytest.approx(0.5)

    rc_text = cli_main(["compare-blind", str(p_path), str(b_path)])
    assert rc_text == 0
    text_out = capsys.readouterr().out
    assert "Omission rate:" in text_out

    bad_path = tmp_path / "bad.yaml"
    bad_path.write_text("- not-a-mapping\n", encoding="utf-8")
    rc_bad = cli_main(["compare-blind", str(bad_path), str(b_path), "--json"])
    assert rc_bad == 1
    assert "compare-blind failed" in capsys.readouterr().err


def test_cli_compare_blind_json_serializes_yaml_dates_and_rejects_nan(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p_path = tmp_path / "primary_date.yaml"
    b_path = tmp_path / "blind_date.yaml"
    p_path.write_text(
        "schema_version: '0.3'\npaper_id: PMC9000100\nclaims:\n"
        "  - claim_id: c1\n    subject: {kind: gene, id: HGNC:11998, label: TP53}\n"
        "    predicate: increases\n    object: {kind: gene, id: HGNC:1784, label: CDKN1A}\n"
        "    direction: increase\n    reported_stats:\n      checked_on: 2026-12-06\n",
        encoding="utf-8",
    )
    b_path.write_text(
        "schema_version: '0.3'\npaper_id: PMC9000100\nclaims:\n"
        "  - claim_id: b1\n    subject: {kind: gene, id: HGNC:11998, label: TP53}\n"
        "    predicate: increases\n    object: {kind: gene, id: HGNC:1784, label: CDKN1A}\n"
        "    direction: increase\n",
        encoding="utf-8",
    )

    rc = cli_main(["compare-blind", str(p_path), str(b_path), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["matched"][0]["primary"]["reported_stats"]["checked_on"] == "2026-12-06"

    nan_path = tmp_path / "primary_nan.yaml"
    nan_path.write_text(
        "schema_version: '0.3'\npaper_id: PMC9000100\nclaims:\n"
        "  - claim_id: c1\n    subject: {kind: gene, id: HGNC:11998, label: TP53}\n"
        "    predicate: increases\n    object: {kind: gene, id: HGNC:1784, label: CDKN1A}\n"
        "    direction: increase\n    reported_stats:\n      effect_size: .nan\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        cli_main(["compare-blind", str(nan_path), str(b_path), "--json"])
