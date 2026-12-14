"""KAN-243: blind second-pass records, quote/self-audit safety, gate checks, CLI, site export, and HTML rendering."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
from typing import Any

import jsonschema
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ci_paper_gate as gate  # noqa: E402
from a4b import check_paper, paper_check_v02, paper_text  # noqa: E402
from a4b.blind_pass import (  # noqa: E402
    BLIND_PASSES_DIRNAME,
    BLIND_PASS_SCHEMA_VERSION,
    DEFAULT_MIN_PAPERS,
    EMPTY_SENTENCE_SHA256,
    MAX_BLIND_ONLY_PER_SENTENCE,
    MAX_BLIND_ONLY_RELATIVE_MULTIPLIER,
    MIN_BLIND_ONLY_CAP,
    BlindPassError,
    SelfBlindPassError,
    aggregate_contributor_omissions,
    build_blind_pass_record,
    check_blind_pass,
    compare_blind_pass_file,
    compare_claim_sets,
    scan_blind_passes,
    write_blind_pass_record,
)
from a4b.cli import main as cli_main  # noqa: E402
from a4b.grounding import canonical_sentence_sha256, canonical_short_anchor  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data, review_and_rerun_tallies  # noqa: E402
from a4b.trusted_verifications import discover_reconcile_targets, run_trusted_verifications  # noqa: E402
from a4b.verification import read_blind_pass_verifications  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_DISEASE_NAME,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    SYNTH_GENE_C,
    SYNTH_GENE_D,
    SYNTH_GENE_E,
    HUMAN,
)

pytestmark = pytest.mark.usefixtures("no_network")

_TEST_SENTENCES = [
    ("Expression of SYNTH_GENE_A increases expression of SYNTH_GENE_B in human cells.", "Results"),
    ("Depletion of SYNTH_GENE_C decreases abundance of SYNTH_GENE_D in patient fibroblasts.", "Results"),
    ("SYNTH_GENE_E binds SYNTH_GENE_A in co-immunoprecipitation assays.", "Results"),
    ("SYNTH_GENE_B is positively associated with synthetic fixture condition A across cohorts.", "Discussion"),
]


def _make_claim(
    paper_id: str,
    idx: int,
    subj_id: str,
    subj_label: str,
    predicate: str,
    obj_id: str,
    obj_label: str,
    direction: str,
    *,
    obj_kind: str = "gene",
    access_status: str = "open_access_reuse",
    sentence_idx: int = 0,
    with_quote: bool | None = None,
) -> dict[str, Any]:
    sent, section = _TEST_SENTENCES[sentence_idx % len(_TEST_SENTENCES)]
    locator: dict[str, Any] = {
        "section": section,
        "sentence_sha256": canonical_sentence_sha256(sent),
        "short_anchor": canonical_short_anchor(sent),
    }
    include_quote = (access_status == "open_access_reuse") if with_quote is None else with_quote
    if include_quote:
        locator["quote"] = sent
    return {
        "claim_id": f"{paper_id}.c{idx:02d}",
        "claim_kind": "biological",
        "subject": {"kind": "gene", "id": subj_id, "label": subj_label},
        "predicate": predicate,
        "object": {"kind": obj_kind, "id": obj_id, "label": obj_label},
        "direction": direction,
        "context_id": f"{paper_id}.x01",
        "comparison": {"type": "two_group", "comparator": {"label": "untreated control"}},
        "significance": "significant",
        "claim_type": "quantitative_result",
        "asserted_strength": "causal",
        "author_certainty": "demonstrated",
        "backed_by": [f"{paper_id}.e01"],
        "rests_on": "text",
        "locator": locator,
    }


def _write_v04_paper(
    papers_root: Path,
    paper_id: str,
    *,
    contributor: str = "alice-bio",
    access_status: str = "open_access_reuse",
    licence: str | None = None,
    claims: list[dict[str, Any]] | None = None,
    reg: Registry | None = None,
) -> Path:
    pdir = papers_root / paper_id[:7] / paper_id
    pdir.mkdir(parents=True, exist_ok=True)
    if licence is None:
        licence = "CC-BY-4.0" if access_status == "open_access_reuse" else "all_rights_reserved"
    reg_ver = reg.version if reg is not None else "0.1"

    paper_doc = {
        "schema_version": "0.4",
        "registry_version": reg_ver,
        "paper_id": paper_id,
        "kind": "research",
        "pmid": None,
        "pmcid": paper_id,
        "doi": None,
        "title": f"Synthetic Study {paper_id}",
        "year": 2026,
        "journal": "Synthetic Biology Journal",
        "authors": ["J. Doe", "A. Smith"],
        "access_status": access_status,
        "license": licence,
        "retracted": False,
        "provenance": {
            "contributor": contributor,
            "agent": "synth-agent",
            "model": "synth-model-a",
        },
    }
    exp_doc = {
        "schema_version": "0.4",
        "paper_id": paper_id,
        "models": [
            {
                "model_id": f"{paper_id}.m01",
                "taxon": HUMAN,
                "perturbations": [],
                "delivery": {"mode": "not_stated"},
                "models_disease": [],
            }
        ],
        "contexts": [
            {
                "context_id": f"{paper_id}.x01",
                "taxon": HUMAN,
                "strain_or_population": "HeLa",
                "anatomy": [{"kind": "anatomy", "id": "UBERON:0002113", "label": "kidney"}],
                "cell_type": [{"kind": "cell_type", "id": "CL:0002306", "label": "epithelial cell of proximal tubule"}],
                "model_id": f"{paper_id}.m01",
                "model_system": "human_cell_line",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
                "disease_state": {"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
            }
        ],
        "experiments": [
            {
                "experiment_id": f"{paper_id}.e01",
                "locator": "Results",
                "assay": "OBI:0000854",
                "design": "controlled_laboratory_experiment",
                "context_id": f"{paper_id}.x01",
                "variable": {
                    "action": "knockout",
                    "entity": {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
                    "delivery": {"mode": "in_culture"},
                },
                "reported_n": 6,
                "reported_unit": "independent_culture",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
    }
    if claims is None:
        claims = [
            _make_claim(
                paper_id, 1, SYNTH_GENE_A, "SYNTH_GENE_A", "increases",
                SYNTH_GENE_B, "SYNTH_GENE_B", "increase", access_status=access_status, sentence_idx=0,
            ),
            _make_claim(
                paper_id, 2, SYNTH_GENE_B, "SYNTH_GENE_B", "positively_associated_with",
                SYNTH_DISEASE, SYNTH_DISEASE_NAME, "increase", obj_kind="disease",
                access_status=access_status, sentence_idx=3,
            ),
        ]
    claims_doc = {"schema_version": "0.4", "paper_id": paper_id, "claims": claims}

    (pdir / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (pdir / "experiments.yaml").write_text(yaml.safe_dump(exp_doc, sort_keys=False), encoding="utf-8")
    (pdir / "claims.yaml").write_text(yaml.safe_dump(claims_doc, sort_keys=False), encoding="utf-8")
    return pdir


def _blind_locator(sentence_idx: int = 0, *, access_status: str = "open_access_reuse") -> dict[str, Any]:
    sent, section = _TEST_SENTENCES[sentence_idx % len(_TEST_SENTENCES)]
    loc: dict[str, Any] = {
        "section": section,
        "sentence_sha256": canonical_sentence_sha256(sent),
        "short_anchor": canonical_short_anchor(sent),
    }
    if access_status == "open_access_reuse":
        loc["quote"] = sent
    return loc


def _article_xml(pmcid: str, sentences: list[str] | None = None) -> bytes:
    sents = sentences if sentences is not None else [s for s, _ in _TEST_SENTENCES]
    body = " ".join(sents)
    return (
        f'<article><front><article-meta><article-id pub-id-type="pmcid">{pmcid}</article-id></article-meta></front>'
        f"<body><sec><title>Results</title><p>{body}</p></sec></body></article>"
    ).encode("utf-8")


def _blind_claim(
    subj_id: str,
    subj_label: str,
    predicate: str,
    obj_id: str,
    obj_label: str,
    direction: str,
    *,
    obj_kind: str = "gene",
    locator: dict[str, Any] | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "subject": {"kind": "gene", "id": subj_id, "label": subj_label},
        "predicate": predicate,
        "object": {"kind": obj_kind, "id": obj_id, "label": obj_label},
        "direction": direction,
    }
    if locator is not None:
        out["locator"] = locator
    if notes is not None:
        out["notes"] = notes
    return out


# ------------------------------------------------------------------ 1. Schema, self-audit, symlinks, non-reuse quotes


def test_blind_pass_build_write_check_and_schema_validation(tmp_path: Path, synth_reg: Registry) -> None:
    pdir = _write_v04_paper(tmp_path / "papers", "PMC9010001", contributor="Alice-Bio", reg=synth_reg)
    blind_claims = [
        _blind_claim(SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase", locator=_blind_locator(0)),
        _blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1)),
    ]
    doc = build_blind_pass_record(
        pdir,
        "Bob-Audit",
        202,
        "synth-model-b",
        blind_claims,
        agent="synth-agent",
        audited_at="2026-12-12",
        repo_root=REPO_ROOT,
    )
    assert doc["schema_version"] == BLIND_PASS_SCHEMA_VERSION
    assert doc["paper_id"] == "PMC9010001"
    bp_path = write_blind_pass_record(pdir, doc, repo_root=REPO_ROOT)
    assert bp_path == pdir / BLIND_PASSES_DIRNAME / "bob-audit.yaml"
    assert check_blind_pass(pdir, bp_path, repo_root=REPO_ROOT) == []
    assert check_paper._extra_entries(pdir) == []

    comp = compare_blind_pass_file(pdir, bp_path, repo_root=REPO_ROOT, reg=synth_reg)
    assert comp["summary"]["matched"] == 1
    assert comp["summary"]["primary_only"] == 1
    assert comp["summary"]["blind_only"] == 1
    assert comp["summary"]["total_unique_findings"] == 3
    assert comp["summary"]["omission_rate"] == pytest.approx(1 / 3)

    # Cannot overwrite an existing blind_passes/<login>.yaml
    with pytest.raises(BlindPassError, match="already exists"):
        write_blind_pass_record(pdir, doc, repo_root=REPO_ROOT)

    # Bad schema / extra fields / invalid date / filename mismatch fail loudly
    bad_extra = {**doc, "omission_rate": 0.0}
    bp_dir = pdir / BLIND_PASSES_DIRNAME
    (bp_dir / "carol.yaml").write_text(yaml.safe_dump(bad_extra, sort_keys=False), encoding="utf-8")
    assert any("Additional properties are not allowed" in p for p in check_blind_pass(pdir, bp_dir / "carol.yaml", repo_root=REPO_ROOT))

    bad_date = copy.deepcopy(doc)
    bad_date["provenance"]["blind_author"] = "carol"
    bad_date["provenance"]["blind_author_id"] = 303
    bad_date["provenance"]["audited_at"] = "2026-02-31"
    (bp_dir / "carol.yaml").write_text(yaml.safe_dump(bad_date, sort_keys=False), encoding="utf-8")
    assert any("calendar date" in p for p in check_blind_pass(pdir, bp_dir / "carol.yaml", repo_root=REPO_ROOT))

    bad_name = copy.deepcopy(doc)
    bad_name["provenance"]["blind_author"] = "carol"
    bad_name["provenance"]["blind_author_id"] = 303
    (bp_dir / "wrong-name.yaml").write_text(yaml.safe_dump(bad_name, sort_keys=False), encoding="utf-8")
    assert any("file name" in p for p in check_blind_pass(pdir, bp_dir / "wrong-name.yaml", repo_root=REPO_ROOT))


def test_self_audit_duplicate_id_and_symlink_refusals(
    tmp_path: Path, synth_reg: Registry, patch_synth_registry: None
) -> None:
    pdir = _write_v04_paper(tmp_path / "papers", "PMC9010002", contributor="Alice-Bio", reg=synth_reg)
    claims = [_blind_claim(SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase", locator=_blind_locator(0))]

    # Case-insensitive login self-audit
    with pytest.raises(SelfBlindPassError, match="self-audit rejected"):
        build_blind_pass_record(pdir, "alice-bio", 202, "synth-model-b", claims, repo_root=REPO_ROOT)

    # Numeric contributor_id arg self-audit
    with pytest.raises(SelfBlindPassError, match="self-audit rejected"):
        build_blind_pass_record(
            pdir, "bob", 101, "synth-model-b", claims, contributor_id=101, repo_root=REPO_ROOT
        )

    # data.yaml contributor_id self-audit
    (pdir / "data.yaml").write_text(
        yaml.safe_dump({"provenance": {"contributor": "alice-bio", "contributor_id": 555}}),
        encoding="utf-8",
    )
    with pytest.raises(SelfBlindPassError, match="self-audit rejected"):
        build_blind_pass_record(pdir, "bob", 555, "synth-model-b", claims, repo_root=REPO_ROOT)

    # Duplicate blind_author_id across sibling files
    doc_bob = build_blind_pass_record(pdir, "bob", 202, "synth-model-b", claims, repo_root=REPO_ROOT)
    write_blind_pass_record(pdir, doc_bob, repo_root=REPO_ROOT)
    doc_alias = build_blind_pass_record(pdir, "bob-alt", 202, "synth-model-b", claims, repo_root=REPO_ROOT)
    alias_path = pdir / BLIND_PASSES_DIRNAME / "bob-alt.yaml"
    alias_path.write_text(yaml.safe_dump(doc_alias, sort_keys=False), encoding="utf-8")
    assert any("duplicate blind_author_id" in p for p in check_blind_pass(pdir, alias_path, repo_root=REPO_ROOT))
    alias_path.unlink()

    # aggregate_contributor_omissions accepts blind_author / blind_author_id and rejects self-audit
    with pytest.raises(BlindPassError, match="must differ"):
        aggregate_contributor_omissions([
            {"contributor": "alice", "contributor_id": 101, "blind_author_id": 101, "matched": 1, "blind_only": 0}
        ])

    # Symlinked blind_passes directory and symlinked file are refused
    p_sym = _write_v04_paper(tmp_path / "papers", "PMC9010003", contributor="Alice-Bio", reg=synth_reg)
    outside = tmp_path / "outside_bp"
    outside.mkdir()
    (p_sym / BLIND_PASSES_DIRNAME).symlink_to(outside, target_is_directory=True)
    assert any("symbolic link" in p for p in check_blind_pass(p_sym, p_sym / BLIND_PASSES_DIRNAME / "bob.yaml", repo_root=REPO_ROOT))
    assert any("symbolic link" in p for p in check_paper._extra_entries(p_sym))
    out_v02 = paper_check_v02.check_entry(p_sym, fetch=False)
    assert any(e["kind"] == "BLIND_PASS" and "symbolic link" in e["message"] for e in out_v02["errors"])

    # Symlinked YAML file inside regular blind_passes/
    p_sym_file = _write_v04_paper(tmp_path / "papers", "PMC9010004", contributor="Alice-Bio", reg=synth_reg)
    bp_real = p_sym_file / BLIND_PASSES_DIRNAME
    bp_real.mkdir()
    target_yaml = tmp_path / "target.yaml"
    target_yaml.write_text(yaml.safe_dump(doc_bob, sort_keys=False), encoding="utf-8")
    (bp_real / "bob.yaml").symlink_to(target_yaml)
    assert any("symlink" in p or "symbolic link" in p for p in check_blind_pass(p_sym_file, bp_real / "bob.yaml", repo_root=REPO_ROOT))
    assert any("symbolic link" in p for p in check_paper._extra_entries(p_sym_file))


@pytest.mark.parametrize("access_status", ["free_to_read_no_reuse", "closed_access"])
def test_non_reuse_enforces_zero_quotes_and_short_anchor_bounds(
    tmp_path: Path, synth_reg: Registry, patch_synth_registry: None, access_status: str
) -> None:
    pdir = _write_v04_paper(
        tmp_path / "papers", "PMC9010005", contributor="alice-bio", access_status=access_status, reg=synth_reg
    )
    quoted_claims = [
        _blind_claim(
            SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase",
            locator={
                "section": "Results",
                "sentence_sha256": canonical_sentence_sha256("A increases B."),
                "short_anchor": "A increases B",
                "quote": "Expression of SYNTH_GENE_A increases expression of SYNTH_GENE_B in human cells.",
            },
        )
    ]
    with pytest.raises(BlindPassError, match="quote is forbidden"):
        build_blind_pass_record(pdir, "bob", 202, "synth-model-b", quoted_claims, repo_root=REPO_ROOT)

    # Even a manual file on disk with quote: null or short_anchor > 8 words is refused
    clean_claims = [
        _blind_claim(
            SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase",
            locator={
                "section": "Results",
                "sentence_sha256": canonical_sentence_sha256("A increases B."),
                "short_anchor": "A increases B",
            },
        )
    ]
    clean_doc = build_blind_pass_record(pdir, "bob", 202, "synth-model-b", clean_claims, repo_root=REPO_ROOT)
    bp_path = write_blind_pass_record(pdir, clean_doc, repo_root=REPO_ROOT)
    assert check_blind_pass(pdir, bp_path, repo_root=REPO_ROOT) == []

    # Inject quote on disk
    bad_quote = copy.deepcopy(clean_doc)
    bad_quote["claims"][0]["locator"]["quote"] = None
    bp_path.write_text(yaml.safe_dump(bad_quote, sort_keys=False), encoding="utf-8")
    assert any("quote is forbidden" in p for p in check_blind_pass(pdir, bp_path, repo_root=REPO_ROOT))

    # Inject >8-word short_anchor on disk
    bad_anchor = copy.deepcopy(clean_doc)
    bad_anchor["claims"][0]["locator"]["short_anchor"] = "one two three four five six seven eight nine ten"
    bp_path.write_text(yaml.safe_dump(bad_anchor, sort_keys=False), encoding="utf-8")
    assert any("at most 8 words" in p for p in check_blind_pass(pdir, bp_path, repo_root=REPO_ROOT))

    # Inject empty sentence_sha256
    bad_empty_sha = copy.deepcopy(clean_doc)
    bad_empty_sha["claims"][0]["locator"]["sentence_sha256"] = EMPTY_SENTENCE_SHA256
    bp_path.write_text(yaml.safe_dump(bad_empty_sha, sort_keys=False), encoding="utf-8")
    assert any("empty sentence" in p for p in check_blind_pass(pdir, bp_path, repo_root=REPO_ROOT))

    # Copied paper text in notes on free_to_read_no_reuse is caught by paper_check_v02
    if access_status == "free_to_read_no_reuse":
        paper_txt = (
            "Title: Synthetic Study PMC9010005\n"
            "Abstract\nFibroblasts model synthetic fixture condition A.\n"
            "Results\nExpression of SYNTH_GENE_A increases expression of SYNTH_GENE_B in human cells. "
            "SYNTH_GENE_B is positively associated with synthetic fixture condition A across cohorts.\n"
        )
        txt_file = tmp_path / "paper_text.txt"
        txt_file.write_text(paper_txt, encoding="utf-8")
        leak_doc = copy.deepcopy(clean_doc)
        leak_doc["claims"][0]["notes"] = "Expression of SYNTH_GENE_A increases expression of SYNTH_GENE_B in human cells."
        bp_path.write_text(yaml.safe_dump(leak_doc, sort_keys=False), encoding="utf-8")
        out = paper_check_v02.check_entry(pdir, text_file=txt_file)
        assert out["result"] == "refused"
        assert any(e["kind"] == "QUOTE" and "blind_passes/bob.yaml" in e["message"] for e in out["errors"])


# ------------------------------------------------------------------ 2. CLI helpers & Paper Gate


def test_cli_blind_pass_and_check_blind_pass(tmp_path: Path, synth_reg: Registry, capsys: pytest.CaptureFixture[str]) -> None:
    papers_root = tmp_path / "papers"
    pdir = _write_v04_paper(papers_root, "PMC9010010", contributor="alice-bio", reg=synth_reg)

    candidate = {
        "schema_version": "0.4",
        "paper_id": "PMC9010010",
        "claims": [
            _blind_claim(SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase", locator=_blind_locator(0)),
            _blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1)),
        ],
    }
    cand_path = tmp_path / "candidate.yaml"
    cand_path.write_text(yaml.safe_dump(candidate, sort_keys=False), encoding="utf-8")

    # Dry-run succeeds without writing file
    rc_dry = cli_main([
        "blind-pass", "PMC9010010",
        "--papers-root", str(papers_root),
        "--blind-author", "bob-audit",
        "--blind-author-id", "202",
        "--model", "synth-model-b",
        "--from-claims", str(cand_path),
        "--dry-run",
        "--json",
    ])
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True
    assert dry_out["path"] is None
    assert dry_out["summary"]["blind_only"] == 1
    assert not (pdir / BLIND_PASSES_DIRNAME).exists()

    # Self-audit fails loudly via CLI
    rc_self = cli_main([
        "blind-pass", "PMC9010010",
        "--papers-root", str(papers_root),
        "--blind-author", "alice-bio",
        "--blind-author-id", "101",
        "--model", "synth-model-b",
        "--from-claims", str(cand_path),
    ])
    assert rc_self == 1
    assert "self-audit rejected" in capsys.readouterr().err

    # Write blind_passes/bob-audit.yaml via CLI
    rc_write = cli_main([
        "blind-pass", "PMC9010010",
        "--papers-root", str(papers_root),
        "--blind-author", "bob-audit",
        "--blind-author-id", "202",
        "--model", "synth-model-b",
        "--from-claims", str(cand_path),
        "--json",
    ])
    assert rc_write == 0
    write_out = json.loads(capsys.readouterr().out)
    bp_file = Path(write_out["path"])
    assert bp_file.is_file()

    # check-blind-pass passes in JSON and text modes without disclosing primary claims
    rc_chk = cli_main(["check-blind-pass", str(bp_file), "--json"])
    assert rc_chk == 0
    chk_raw = capsys.readouterr().out
    chk_out = json.loads(chk_raw)
    assert chk_out["result"] == "passed"
    assert set(chk_out["comparison"]) == {"summary"}
    assert chk_out["comparison"]["summary"]["blind_only"] == 1
    assert "PMC9010010.c01" not in chk_raw
    assert "PMC9010010.c02" not in chk_raw

    rc_chk_txt = cli_main(["check-blind-pass", str(bp_file)])
    assert rc_chk_txt == 0
    assert "RESULT: passed" in capsys.readouterr().out

    # Tampered file fails check-blind-pass
    bp_doc = yaml.safe_load(bp_file.read_text(encoding="utf-8"))
    bp_doc["provenance"]["blind_author"] = "alice-bio"
    bp_file.write_text(yaml.safe_dump(bp_doc, sort_keys=False), encoding="utf-8")
    rc_bad = cli_main(["check-blind-pass", str(bp_file), "--json"])
    assert rc_bad == 1
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_out["result"] == "refused"
    assert bad_out["errors"]


def test_paper_gate_classifies_and_validates_blind_pass_add(tmp_path: Path, synth_reg: Registry) -> None:
    repo = tmp_path / "repo"
    pdir = _write_v04_paper(repo / "papers", "PMC9010020", contributor="alice-bio", reg=synth_reg)
    folder_rel = "papers/PMC9010/PMC9010020"
    bp_rel = f"{folder_rel}/blind_passes/bob-audit.yaml"

    cls = gate.classify_pr_files([{"filename": bp_rel, "status": "added"}], 1, repo)
    assert cls.kind == "blind_pass_add"
    assert cls.pmcid == "PMC9010020"

    # Renaming or modifying blind_passes/ is flagged for owner
    cls_mod = gate.classify_pr_files([{"filename": bp_rel, "status": "modified"}], 1, repo)
    assert cls_mod.kind == "flag"
    cls_ren = gate.classify_pr_files(
        [{"filename": f"{folder_rel}/claims.yaml", "previous_filename": bp_rel, "status": "renamed"}], 1, repo
    )
    assert cls_ren.kind == "fail"

    claims_raw = (pdir / "claims.yaml").read_bytes()
    doc = build_blind_pass_record(
        pdir,
        "bob-audit",
        202,
        "synth-model-b",
        [_blind_claim(SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase", locator=_blind_locator(0))],
        repo_root=REPO_ROOT,
    )
    bp_text = yaml.safe_dump(doc, sort_keys=False)

    assert gate._blind_pass_identity_problems(
        bp_text, label="blind_passes/bob-audit.yaml", pmcid="PMC9010020",
        author_login="bob-audit", author_id=202, claims_raw=claims_raw,
    ) == []

    # Wrong PR author or wrong claims hash fails loudly
    probs_author = gate._blind_pass_identity_problems(
        bp_text, label="blind_passes/bob-audit.yaml", pmcid="PMC9010020",
        author_login="carol", author_id=303, claims_raw=claims_raw,
    )
    assert any("provenance.blind_author" in p for p in probs_author)
    assert any("provenance.blind_author_id" in p for p in probs_author)

    # Mock GitHub API to verify _blind_pass_main_side self-audit refusal
    class _FakeAPI:
        def get_pr(self, _n: int) -> dict[str, Any]:
            return {}

        def list_commits(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            return []

    # Without git history on tmp repo, owner_id is None -> flags for owner review; login match still fails!
    verdict_self, reasons_self, _ = gate._blind_pass_main_side(_FakeAPI(), repo, cls, "alice-bio", 101)
    assert verdict_self == "fail"
    assert any("self-audit refused" in r for r in reasons_self)

    verdict_other, reasons_other, _ = gate._blind_pass_main_side(_FakeAPI(), repo, cls, "bob-audit", 202)
    assert verdict_other == "flag"
    assert any("self-audit cannot be ruled out" in r for r in reasons_other)


# ------------------------------------------------------------------ 3. Site export, omission rates, threshold, and HTML rendering


def test_site_export_omission_rates_threshold_empty_stale_and_html(
    tmp_path: Path,
    views_dir: Path,
    synth_reg: Registry,
    patch_synth_registry: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert DEFAULT_MIN_PAPERS == 5
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)
    monkeypatch.setattr(
        paper_text,
        "_http_get",
        lambda url: _article_xml(next((tok for tok in url.replace("/", "?").replace("=", "?").split("?") if tok.startswith("PMC")), "PMC9020001")),
    )
    papers_root = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"

    # Contributor 1 (alice-above): 5 audited papers -> omission_rate surfaced
    # Across 5 papers:
    #   each paper has 2 primary claims (GENE_A->GENE_B, GENE_B->DISEASE)
    #   paper 1 tests a direction_conflict (matched=1, direction_conflicts=1, blind_only=1, total_unique=3)
    #   papers 2..5 test matched=2, blind_only=1, total_unique=3
    #   total: 5 blind_only (direction_conflict NOT counted as missed!) / 15 union -> 5 / 15 = 1/3
    for i in range(1, 6):
        pid = f"PMC902000{i}"
        pdir = _write_v04_paper(papers_root, pid, contributor="Alice-Above", reg=synth_reg)
        second_dir = "decrease" if i == 1 else "increase"
        second_pred = "negatively_associated_with" if i == 1 else "positively_associated_with"
        bp_doc = build_blind_pass_record(
            pdir,
            "auditor-1",
            2001,
            "synth-model-b",
            [
                _blind_claim(SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase", locator=_blind_locator(0)),
                _blind_claim(SYNTH_GENE_B, "SYNTH_GENE_B", second_pred, SYNTH_DISEASE, SYNTH_DISEASE_NAME, second_dir, obj_kind="disease", locator=_blind_locator(3)),
                _blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1)),
            ],
            repo_root=REPO_ROOT,
        )
        write_blind_pass_record(pdir, bp_doc, repo_root=REPO_ROOT)
        if i == 1:
            comp_p1 = compare_blind_pass_file(pdir, pdir / BLIND_PASSES_DIRNAME / "auditor-1.yaml", repo_root=REPO_ROOT, reg=synth_reg)
            assert comp_p1["summary"]["matched"] == 1
            assert comp_p1["summary"]["direction_conflicts"] == 1
        chk_res = paper_check_v02.check_entry(pdir, fetch=True, verifications_dir=vdir)
        assert chk_res["result"] == "passed", chk_res

    # Contributor 2 (bob-below): 3 audited papers (< 5) -> omission_rate is None, counts still recorded
    for i in range(1, 4):
        pid = f"PMC902010{i}"
        pdir = _write_v04_paper(papers_root, pid, contributor="bob-below", reg=synth_reg)
        bp_doc = build_blind_pass_record(
            pdir,
            "auditor-1",
            2001,
            "synth-model-b",
            [
                _blind_claim(SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase", locator=_blind_locator(0)),
                _blind_claim(SYNTH_GENE_E, "SYNTH_GENE_E", "binds", SYNTH_GENE_A, "SYNTH_GENE_A", "present", locator=_blind_locator(2)),
            ],
            repo_root=REPO_ROOT,
        )
        write_blind_pass_record(pdir, bp_doc, repo_root=REPO_ROOT)
        chk_res = paper_check_v02.check_entry(pdir, fetch=True, verifications_dir=vdir)
        assert chk_res["result"] == "passed", chk_res

    # Contributor 3 (carol-none): 1 paper, 0 blind passes
    _write_v04_paper(papers_root, "PMC9020201", contributor="carol-none", reg=synth_reg)

    # Contributor 4 (dave-empty-zero): 5 papers with primary claims & empty blind pass (claims: []) -> NOT counted as audited (F4)
    for i in range(1, 6):
        pid = f"PMC902030{i}"
        pdir = _write_v04_paper(papers_root, pid, contributor="dave-empty-zero", reg=synth_reg)
        bp_doc = build_blind_pass_record(pdir, "auditor-1", 2001, "synth-model-b", [], repo_root=REPO_ROOT)
        write_blind_pass_record(pdir, bp_doc, repo_root=REPO_ROOT)
        chk_res = paper_check_v02.check_entry(pdir, fetch=True, verifications_dir=vdir)
        assert chk_res["result"] == "passed", chk_res

    # Stale blind pass on an extra paper of bob-below (claims edited after blind pass -> excluded from fresh count, reported!)
    p_stale = _write_v04_paper(papers_root, "PMC9020401", contributor="bob-below", reg=synth_reg)
    stale_doc = build_blind_pass_record(
        p_stale, "auditor-2", 2002, "synth-model-b",
        [_blind_claim(SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase", locator=_blind_locator(0))],
        repo_root=REPO_ROOT,
    )
    stale_path = write_blind_pass_record(p_stale, stale_doc, repo_root=REPO_ROOT)
    cdoc = yaml.safe_load((p_stale / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["notes"] = "edited after blind pass"
    (p_stale / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")

    exp_dir = tmp_path / "export"
    capsys.readouterr()
    exp_summary = export_site_data(
        [SYNTH_DISEASE], papers_root, views_dir, exp_dir, reg=synth_reg, repo_root=REPO_ROOT, verifications_dir=vdir
    )
    err = capsys.readouterr().err
    assert "Skipped 1 stale blind pass from omission counts." in err
    assert [Path(x["path"]) for x in exp_summary["stale_blind_passes"]] == [stale_path]
    assert exp_summary["invalid_blind_passes"] == []

    contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))
    schema = json.loads((REPO_ROOT / "src" / "a4b" / "site_export.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(
        contribs,
        {"$schema": schema["$schema"], "$defs": schema["$defs"], "$ref": "#/$defs/contributorProfiles"},
    )
    web_build._validate_contributors_doc(contribs, REPO_ROOT)

    by_prof = {c["contributor"]: c for c in contribs["contributors"]}
    assert by_prof["Alice-Above"]["blind_passes_audited"] == 5
    assert by_prof["Alice-Above"]["claims_missed"] == 5
    assert by_prof["Alice-Above"]["claims_total_union"] == 15
    assert by_prof["Alice-Above"]["omission_rate"] == pytest.approx(5 / 15)

    assert by_prof["bob-below"]["blind_passes_audited"] == 3
    assert by_prof["bob-below"]["claims_missed"] == 3
    assert by_prof["bob-below"]["claims_total_union"] == 9
    assert by_prof["bob-below"]["omission_rate"] is None

    assert by_prof["carol-none"]["blind_passes_audited"] == 0
    assert by_prof["carol-none"]["claims_missed"] == 0
    assert by_prof["carol-none"]["claims_total_union"] == 0
    assert by_prof["carol-none"]["omission_rate"] is None

    assert by_prof["dave-empty-zero"]["blind_passes_audited"] == 0
    assert by_prof["dave-empty-zero"]["claims_missed"] == 0
    assert by_prof["dave-empty-zero"]["claims_total_union"] == 0
    assert by_prof["dave-empty-zero"]["omission_rate"] is None

    # Points remain strictly outcome-blind (no penalty for Alice-Above's omissions)
    pts = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    pts_by_user = {r["contributor"]: r for r in pts["rows"]}
    assert pts_by_user["Alice-Above"]["points"] == 5 * 5

    # Static site build & HTML rendering
    site_dir = tmp_path / "site"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)

    alice_html = (site_dir / "contributors" / "alice-above" / "index.html").read_text(encoding="utf-8")
    assert "Blind second-pass omission rate: 33.3% (5 of 15 unique findings across 5 audited papers)." in alice_html

    bob_html = (site_dir / "contributors" / "bob-below" / "index.html").read_text(encoding="utf-8")
    assert "Blind second-pass audits: 3 (omission rate is shown from 5 audited papers)." in bob_html
    assert "Blind second-pass omission rate:" not in bob_html

    carol_html = (site_dir / "contributors" / "carol-none" / "index.html").read_text(encoding="utf-8")
    assert "Blind second-pass" not in carol_html

    dave_html = (site_dir / "contributors" / "dave-empty-zero" / "index.html").read_text(encoding="utf-8")
    assert "Blind second-pass" not in dave_html


def test_invalid_blind_pass_never_silently_dropped_and_tampered_export_refused(
    tmp_path: Path, views_dir: Path, synth_reg: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    pdir = _write_v04_paper(papers_root, "PMC9020501", contributor="alice-bio", reg=synth_reg)
    bp_dir = pdir / BLIND_PASSES_DIRNAME
    bp_dir.mkdir()
    bad_file = bp_dir / "bad.yaml"
    bad_file.write_text("not: a valid blind pass\n", encoding="utf-8")

    # Direct scan without invalid collector fails loudly
    with pytest.raises(BlindPassError):
        scan_blind_passes(papers_root, repo_root=REPO_ROOT)

    # export_site_data names invalid blind pass in summary & stderr
    exp_dir = tmp_path / "export"
    capsys.readouterr()
    summary = export_site_data([SYNTH_DISEASE], papers_root, views_dir, exp_dir, reg=synth_reg, repo_root=REPO_ROOT)
    err = capsys.readouterr().err
    assert len(summary["invalid_blind_passes"]) == 1
    assert Path(summary["invalid_blind_passes"][0]["path"]) == bad_file
    assert "invalid blind pass" in err

    # Tampered contributors.json omission metrics are refused by web_build._validate_contributors_doc
    base_contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))
    base_prof = base_contribs["contributors"][0]

    bad_missed = copy.deepcopy(base_contribs)
    bad_missed["contributors"][0] = {**base_prof, "blind_passes_audited": 5, "claims_missed": 3, "claims_total_union": 2, "omission_rate": 0.5}
    with pytest.raises(ValueError, match="exceeds claims_total_union"):
        web_build._validate_contributors_doc(bad_missed, REPO_ROOT)

    bad_below = copy.deepcopy(base_contribs)
    bad_below["contributors"][0] = {**base_prof, "blind_passes_audited": 2, "claims_missed": 1, "claims_total_union": 4, "omission_rate": 0.25}
    with pytest.raises(ValueError, match="must be null when blind_passes_audited"):
        web_build._validate_contributors_doc(bad_below, REPO_ROOT)

    bad_above_null = copy.deepcopy(base_contribs)
    bad_above_null["contributors"][0] = {**base_prof, "blind_passes_audited": 5, "claims_missed": 1, "claims_total_union": 4, "omission_rate": None}
    with pytest.raises(ValueError, match="must be a finite number"):
        web_build._validate_contributors_doc(bad_above_null, REPO_ROOT)

    bad_rate_mismatch = copy.deepcopy(base_contribs)
    bad_rate_mismatch["contributors"][0] = {**base_prof, "blind_passes_audited": 5, "claims_missed": 1, "claims_total_union": 4, "omission_rate": 0.99}
    with pytest.raises(ValueError, match="disagrees with claims_missed/claims_total_union"):
        web_build._validate_contributors_doc(bad_rate_mismatch, REPO_ROOT)


def test_duplicate_yaml_mapping_keys_refused_everywhere(
    tmp_path: Path, synth_reg: Registry, patch_synth_registry: None
) -> None:
    import hashlib
    from a4b.claims_hash import claims_content_sha256

    papers_root = tmp_path / "papers"
    pdir = _write_v04_paper(
        papers_root, "PMC9030001", contributor="alice-bio", access_status="free_to_read_no_reuse", reg=synth_reg
    )
    claims_raw = (pdir / "claims.yaml").read_bytes()
    raw_sha = hashlib.sha256(claims_raw).hexdigest()
    content_sha = claims_content_sha256(claims_raw)
    txt_file = tmp_path / "paper_text.txt"
    txt_file.write_text(
        "Title: Synthetic Study PMC9030001\n\nResults\n\n"
        "Expression of SYNTH_GENE_A increases expression of SYNTH_GENE_B in human cells. "
        "SYNTH_GENE_B is positively associated with synthetic fixture condition A across cohorts.\n",
        encoding="utf-8",
    )
    bp_dir = pdir / BLIND_PASSES_DIRNAME
    bp_dir.mkdir()
    bp_path = bp_dir / "bob.yaml"

    header = (
        "schema_version: blind-pass-0.1\n"
        "paper_id: PMC9030001\n"
        f"claims_sha256: {raw_sha}\n"
        f"claims_content_sha256: {content_sha}\n"
        "provenance:\n"
        "  blind_author: bob\n"
        "  blind_author_id: 202\n"
        "  model: synth-model-b\n"
        "  audited_at: '2026-12-12'\n"
    )
    cls = gate.classify_pr_files(
        [{"filename": "papers/PMC9030/PMC9030001/blind_passes/bob.yaml", "status": "added"}],
        1,
        tmp_path,
    )
    base_blobs = {
        "paper.yaml": (pdir / "paper.yaml").read_bytes(),
        "experiments.yaml": (pdir / "experiments.yaml").read_bytes(),
        "claims.yaml": claims_raw,
    }

    # 1. Duplicate top-level `claims:` block
    dup_top = (
        header
        + "claims:\n"
        + "  - subject: {kind: gene, id: " + SYNTH_GENE_A + ", label: SYNTH_GENE_A}\n"
        + "    predicate: increases\n"
        + "    object: {kind: gene, id: " + SYNTH_GENE_B + ", label: SYNTH_GENE_B}\n"
        + "    direction: increase\n"
        + "    locator:\n"
        + "      quote: 'Expression of SYNTH_GENE_A increases expression of SYNTH_GENE_B in human cells.'\n"
        + "claims:\n"
        + "  - subject: {kind: gene, id: " + SYNTH_GENE_A + ", label: SYNTH_GENE_A}\n"
        + "    predicate: increases\n"
        + "    object: {kind: gene, id: " + SYNTH_GENE_B + ", label: SYNTH_GENE_B}\n"
        + "    direction: increase\n"
    )
    bp_path.write_text(dup_top, encoding="utf-8")
    assert any("duplicate key" in p for p in check_blind_pass(pdir, bp_path, repo_root=REPO_ROOT))
    v02_top = paper_check_v02.check_entry(pdir, text_file=txt_file)
    assert v02_top["result"] == "refused"
    assert any(e["kind"] == "BLIND_PASS" for e in v02_top["errors"])
    with pytest.raises(gate.GateError):
        gate.extract_blind_pass_identity_stdlib(dup_top)
    assert gate._blind_pass_identity_problems(
        dup_top, label="blind_passes/bob.yaml", pmcid="PMC9030001",
        author_login="bob", author_id=202, claims_raw=claims_raw,
    )
    probs_top, _ = gate._blind_pass_content_problems(
        cls, {**base_blobs, "blind_passes/bob.yaml": dup_top.encode("utf-8")}, "bob", 202, 101
    )
    assert probs_top

    # 2. Duplicate nested `notes:` and `locator.short_anchor:`
    dup_nested = (
        header
        + "claims:\n"
        + "  - subject: {kind: gene, id: " + SYNTH_GENE_A + ", label: SYNTH_GENE_A}\n"
        + "    predicate: increases\n"
        + "    object: {kind: gene, id: " + SYNTH_GENE_B + ", label: SYNTH_GENE_B}\n"
        + "    direction: increase\n"
        + "    notes: 'Expression of SYNTH_GENE_A increases expression of SYNTH_GENE_B in human cells.'\n"
        + "    notes: 'paraphrased note'\n"
        + "    locator:\n"
        + "      sentence_sha256: " + canonical_sentence_sha256("A increases B.") + "\n"
        + "      short_anchor: 'one two three four five six seven eight nine ten'\n"
        + "      short_anchor: 'A increases B'\n"
    )
    bp_path.write_text(dup_nested, encoding="utf-8")
    assert any("duplicate key" in p for p in check_blind_pass(pdir, bp_path, repo_root=REPO_ROOT))
    v02_nested = paper_check_v02.check_entry(pdir, text_file=txt_file)
    assert v02_nested["result"] == "refused"
    with pytest.raises(gate.GateError):
        gate.extract_blind_pass_identity_stdlib(dup_nested)

    # 3. Duplicate provenance keys (`blind_author:` and `model:`)
    dup_prov = header.replace("  blind_author: bob\n", "  blind_author: alice-bio\n  blind_author: bob\n") + "claims: []\n"
    bp_path.write_text(dup_prov, encoding="utf-8")
    assert any("duplicate key" in p for p in check_blind_pass(pdir, bp_path, repo_root=REPO_ROOT))
    with pytest.raises(gate.GateError):
        gate.extract_blind_pass_identity_stdlib(dup_prov)

    dup_model = header.replace("  model: synth-model-b\n", "  model: m1\n  model: synth-model-b\n") + "claims: []\n"
    bp_path.write_text(dup_model, encoding="utf-8")
    assert any("duplicate key" in p for p in check_blind_pass(pdir, bp_path, repo_root=REPO_ROOT))
    with pytest.raises(gate.GateError):
        gate.extract_blind_pass_identity_stdlib(dup_model)


def test_empty_claims_list_accepted_by_gate_and_checked_consistently(
    tmp_path: Path, synth_reg: Registry, patch_synth_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)
    monkeypatch.setattr(paper_text, "_http_get", lambda _url: _article_xml("PMC9030002", []))
    papers_root = tmp_path / "papers"
    pdir = _write_v04_paper(papers_root, "PMC9030002", contributor="alice-bio", claims=[], reg=synth_reg)
    pdoc = yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
    pdoc["kind"] = "method_or_resource"
    (pdir / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")

    bp_doc = build_blind_pass_record(pdir, "bob", 202, "synth-model-b", [], repo_root=REPO_ROOT)
    bp_path = write_blind_pass_record(pdir, bp_doc, repo_root=REPO_ROOT)
    bp_text = bp_path.read_text(encoding="utf-8")
    assert "claims: []" in bp_text

    claims_raw = (pdir / "claims.yaml").read_bytes()
    ident = gate.extract_blind_pass_identity_stdlib(bp_text)
    assert ident["paper_id"] == "PMC9030002"
    assert ident["blind_author"] == "bob"
    assert ident["blind_author_id"] == 202
    assert gate._blind_pass_identity_problems(
        bp_text, label="blind_passes/bob.yaml", pmcid="PMC9030002",
        author_login="bob", author_id=202, claims_raw=claims_raw,
    ) == []

    bp_path.unlink()
    cls = gate.classify_pr_files(
        [{"filename": "papers/PMC9030/PMC9030002/blind_passes/bob.yaml", "status": "added"}],
        1,
        tmp_path,
    )
    assert cls.kind == "blind_pass_add"
    raw_blobs = {
        "paper.yaml": (pdir / "paper.yaml").read_bytes(),
        "experiments.yaml": (pdir / "experiments.yaml").read_bytes(),
        "claims.yaml": claims_raw,
        "blind_passes/bob.yaml": bp_text.encode("utf-8"),
    }
    probs, not_checked = gate._blind_pass_content_problems(cls, raw_blobs, "bob", 202, 101)
    assert not not_checked
    assert probs == []

    # Non-empty inline list or duplicate claims: [] still fails loudly
    with pytest.raises(gate.GateError):
        gate.extract_blind_pass_identity_stdlib(bp_text.replace("claims: []", "claims: [1, 2]"))
    with pytest.raises(gate.GateError):
        gate.extract_blind_pass_identity_stdlib(bp_text + "claims: []\n")


def test_stale_blind_pass_tolerated_in_check_entry_and_copied_text_still_checked(
    tmp_path: Path, synth_reg: Registry, patch_synth_registry: None
) -> None:
    papers_root = tmp_path / "papers"
    pdir = _write_v04_paper(
        papers_root, "PMC9030003", contributor="alice-bio", access_status="free_to_read_no_reuse", reg=synth_reg
    )
    txt_file = tmp_path / "paper_text.txt"
    txt_file.write_text(
        "Title: Synthetic Study PMC9030003\n\nResults\n\n"
        "Expression of SYNTH_GENE_A increases expression of SYNTH_GENE_B in human cells. "
        "SYNTH_GENE_B is positively associated with synthetic fixture condition A across cohorts.\n",
        encoding="utf-8",
    )

    sent = "Expression of SYNTH_GENE_A increases expression of SYNTH_GENE_B in human cells."
    clean_claims = [
        _blind_claim(
            SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase",
            locator={
                "section": "Results",
                "sentence_sha256": canonical_sentence_sha256(sent),
                "short_anchor": canonical_short_anchor(sent),
            },
            notes="paraphrased finding",
        )
    ]
    bp_doc = build_blind_pass_record(pdir, "bob", 202, "synth-model-b", clean_claims, repo_root=REPO_ROOT)
    bp_path = write_blind_pass_record(pdir, bp_doc, repo_root=REPO_ROOT)

    # Edit primary claims.yaml so blind pass becomes stale
    cdoc = yaml.safe_load((pdir / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["notes"] = "primary edited after blind pass"
    (pdir / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")

    # 1. Clean stale blind pass does not refuse the primary paper check
    out_stale = paper_check_v02.check_entry(pdir, text_file=txt_file)
    assert out_stale["result"] == "passed"
    assert out_stale["errors"] == []
    assert out_stale["stale_blind_passes"] == [
        {"file": "blind_passes/bob.yaml", "reason": "claims_content_sha256 does not match the content of claims.yaml"}
    ]

    # 2. Stale blind pass with copied paper text on non-reuse paper is STILL refused by QUOTE check
    leaked_doc = copy.deepcopy(bp_doc)
    leaked_doc["claims"][0]["notes"] = "Expression of SYNTH_GENE_A increases expression of SYNTH_GENE_B in human cells."
    bp_path.write_text(yaml.safe_dump(leaked_doc, sort_keys=False), encoding="utf-8")
    out_leak = paper_check_v02.check_entry(pdir, text_file=txt_file)
    assert out_leak["result"] == "refused"
    assert any(e["kind"] == "QUOTE" and "blind_passes/bob.yaml" in e["message"] for e in out_leak["errors"])

    # 3. Stale blind pass that is also self-audited or holds a forbidden quote is STILL refused by BLIND_PASS
    bad_stale = copy.deepcopy(bp_doc)
    bad_stale["claims"][0]["locator"]["quote"] = "copied quote"
    bp_path.write_text(yaml.safe_dump(bad_stale, sort_keys=False), encoding="utf-8")
    out_bad = paper_check_v02.check_entry(pdir, text_file=txt_file)
    assert out_bad["result"] == "refused"
    assert any(e["kind"] == "BLIND_PASS" and "quote is forbidden" in e["message"] for e in out_bad["errors"])


def test_closed_access_blind_pass_enforces_sentence_sha256_beside_short_anchor(
    tmp_path: Path, synth_reg: Registry, patch_synth_registry: None
) -> None:
    pdir = _write_v04_paper(
        tmp_path / "papers", "PMC9030004", contributor="alice-bio", access_status="closed_access", reg=synth_reg
    )

    no_sha_claims = [
        _blind_claim(
            SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase",
            locator={"short_anchor": "short anchor without sha"},
        )
    ]
    with pytest.raises(BlindPassError, match="sentence_sha256"):
        build_blind_pass_record(pdir, "bob", 202, "synth-model-b", no_sha_claims, repo_root=REPO_ROOT)

    shared_sha = canonical_sentence_sha256("Expression of SYNTH_GENE_A increases expression of SYNTH_GENE_B in human cells.")
    conflict_claims = [
        _blind_claim(
            SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase",
            locator={"sentence_sha256": shared_sha, "short_anchor": "first anchor"},
        ),
        _blind_claim(
            SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease",
            locator={"sentence_sha256": shared_sha, "short_anchor": "different anchor"},
        ),
    ]
    with pytest.raises(BlindPassError, match="must share one short_anchor"):
        build_blind_pass_record(pdir, "bob", 202, "synth-model-b", conflict_claims, repo_root=REPO_ROOT)


# ------------------------------------------------------------------ 4. B1 grounding, F1/F2/F4/F6/F7 hardening


def test_b1_ungrounded_and_closed_access_blind_passes_never_inflate_omissions(
    tmp_path: Path,
    views_dir: Path,
    synth_reg: Registry,
    patch_synth_registry: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)
    papers_root = tmp_path / "papers"

    # 1. Ungrounded claims (no locator, short quote, or missing short_anchor) are refused
    oa_dir = _write_v04_paper(papers_root, "PMC9040001", contributor="alice-bio", reg=synth_reg)
    with pytest.raises(BlindPassError, match="text grounding"):
        build_blind_pass_record(
            oa_dir,
            "mallory",
            666,
            "m2",
            [_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease")],
            repo_root=REPO_ROOT,
        )
    with pytest.raises(BlindPassError, match="visible characters"):
        build_blind_pass_record(
            oa_dir,
            "mallory",
            666,
            "m2",
            [_blind_claim(
                SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease",
                locator={"quote": "too short"},
            )],
            repo_root=REPO_ROOT,
        )
    with pytest.raises(BlindPassError, match="short_anchor"):
        build_blind_pass_record(
            oa_dir,
            "mallory",
            666,
            "m2",
            [_blind_claim(
                SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease",
                locator={"sentence_sha256": canonical_sentence_sha256(_TEST_SENTENCES[1][0])},
            )],
            repo_root=REPO_ROOT,
        )
    with pytest.raises(BlindPassError, match="must provide text grounding"):
        build_blind_pass_record(
            oa_dir,
            "mallory",
            666,
            "m2",
            [_blind_claim(
                SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease",
                locator={"section": "Results"},
            )],
            repo_root=REPO_ROOT,
        )

    # 2. Fabricated quote/sentence_sha256 not in paper text fails verify_grounding and check_entry
    fake_sent = "Invented sentence that does not exist anywhere in the synthetic paper."
    fake_doc = build_blind_pass_record(
        oa_dir,
        "mallory",
        666,
        "m2",
        [_blind_claim(
            SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease",
            locator={
                "quote": fake_sent,
                "sentence_sha256": canonical_sentence_sha256(fake_sent),
                "short_anchor": canonical_short_anchor(fake_sent),
            },
        )],
        repo_root=REPO_ROOT,
    )
    fake_path = write_blind_pass_record(oa_dir, fake_doc, repo_root=REPO_ROOT)
    assert check_blind_pass(oa_dir, fake_path, repo_root=REPO_ROOT) == []
    real_text = "\n".join(s for s, _ in _TEST_SENTENCES)
    grounding_probs = check_blind_pass(
        oa_dir, fake_path, repo_root=REPO_ROOT, verify_grounding=True, paper_text=real_text
    )
    assert any("quote not found" in p for p in grounding_probs)
    assert any("no sentence in the paper matches" in p for p in grounding_probs)

    txt_file = tmp_path / "oa_text.txt"
    txt_file.write_text(f"Title: Synthetic Study PMC9040001\n\nResults\n\n{real_text}\n", encoding="utf-8")
    chk_fake = paper_check_v02.check_entry(oa_dir, text_file=txt_file)
    assert chk_fake["result"] == "refused"
    assert any(e["kind"] == "BLIND_PASS" and "quote not found" in e["message"] for e in chk_fake["errors"])
    fake_path.unlink()

    # 3. OA paper WITHOUT trusted_verifications fails closed in scan_blind_passes and export_site_data
    valid_doc = build_blind_pass_record(
        oa_dir,
        "bob",
        202,
        "m2",
        [_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1))],
        repo_root=REPO_ROOT,
    )
    valid_path = write_blind_pass_record(oa_dir, valid_doc, repo_root=REPO_ROOT)
    vdir = tmp_path / "trusted_verifications"
    unverified_list: list[dict[str, str]] = []
    scan_unverified = scan_blind_passes(
        papers_root,
        invalid_blind_passes=[],
        stale_blind_passes=[],
        unverified_blind_passes=unverified_list,
        verifications_dir=vdir,
        repo_root=REPO_ROOT,
    )
    assert scan_unverified["contributors"] == {}
    assert [Path(x["path"]) for x in unverified_list] == [valid_path]

    # 3b. Trusted verification fails closed on 1-byte YAML tamper and non-fetched text_source
    import hashlib
    from a4b.verification import read_blind_pass_verifications

    monkeypatch.setattr(paper_text, "_http_get", lambda _url: _article_xml("PMC9040001"))
    chk_tv = paper_check_v02.check_entry(oa_dir, fetch=True, verifications_dir=vdir)
    assert chk_tv["result"] == "passed", chk_tv
    orig_bp_bytes = valid_path.read_bytes()
    orig_bp_sha = hashlib.sha256(orig_bp_bytes).hexdigest()
    claims_raw_oa = (oa_dir / "claims.yaml").read_bytes()
    assert read_blind_pass_verifications(
        "PMC9040001",
        vdir,
        bp_hashes={"bob.yaml": orig_bp_sha},
        claims_raw=claims_raw_oa,
        access_status="open_access_reuse",
    ) == {"bob.yaml"}

    # 1-byte tamper of blind_passes/bob.yaml fails sha256 check
    valid_path.write_bytes(orig_bp_bytes + b"\n")
    tampered_sha = hashlib.sha256(valid_path.read_bytes()).hexdigest()
    assert tampered_sha != orig_bp_sha
    assert read_blind_pass_verifications(
        "PMC9040001",
        vdir,
        bp_hashes={"bob.yaml": tampered_sha},
        claims_raw=claims_raw_oa,
        access_status="open_access_reuse",
    ) == set()
    unv_tamper: list[dict[str, str]] = []
    scan_tamper = scan_blind_passes(
        papers_root,
        invalid_blind_passes=[],
        stale_blind_passes=[],
        unverified_blind_passes=unv_tamper,
        verifications_dir=vdir,
        repo_root=REPO_ROOT,
    )
    assert scan_tamper["contributors"] == {}
    assert [Path(x["path"]) for x in unv_tamper] == [valid_path]
    valid_path.write_bytes(orig_bp_bytes)

    # Non-fetched text_source ("file") in trusted verification artifact fails closed
    tv_path = vdir / "PMC9040001.claims.json"
    tv_doc = json.loads(tv_path.read_text(encoding="utf-8"))
    tv_doc["text_source"] = "file"
    tv_path.write_text(json.dumps(tv_doc), encoding="utf-8")
    assert read_blind_pass_verifications(
        "PMC9040001",
        vdir,
        bp_hashes={"bob.yaml": orig_bp_sha},
        claims_raw=claims_raw_oa,
        access_status="open_access_reuse",
    ) == set()
    unv_src: list[dict[str, str]] = []
    scan_src = scan_blind_passes(
        papers_root,
        invalid_blind_passes=[],
        stale_blind_passes=[],
        unverified_blind_passes=unv_src,
        verifications_dir=vdir,
        repo_root=REPO_ROOT,
    )
    assert scan_src["contributors"] == {}
    assert [Path(x["path"]) for x in unv_src] == [valid_path]

    # 4. closed_access blind passes NEVER count toward claims_missed / blind_passes_audited / omission_rate
    closed_papers = tmp_path / "closed_papers"
    for i in range(1, 6):
        pid = f"PMC904010{i}"
        cdir = _write_v04_paper(
            closed_papers, pid, contributor="alice-closed", access_status="closed_access", reg=synth_reg
        )
        cdoc = build_blind_pass_record(
            cdir,
            "mallory",
            666,
            "m2",
            [_blind_claim(
                SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease",
                locator=_blind_locator(1, access_status="closed_access"),
            )],
            repo_root=REPO_ROOT,
        )
        write_blind_pass_record(cdir, cdoc, repo_root=REPO_ROOT)
    closed_unverified: list[dict[str, str]] = []
    closed_scan = scan_blind_passes(
        closed_papers,
        invalid_blind_passes=[],
        stale_blind_passes=[],
        unverified_blind_passes=closed_unverified,
        verifications_dir=vdir,
        require_trusted_verification=False,
        repo_root=REPO_ROOT,
    )
    assert closed_scan["contributors"] == {}
    assert len(closed_unverified) == 5

    # aggregate_contributor_omissions also fails closed on closed_access, unverified, and div-by-zero
    assert aggregate_contributor_omissions([
        {
            "contributor": "alice-closed",
            "contributor_id": 101,
            "blind_contributor_id": 666,
            "access_status": "closed_access",
            "matched": 0,
            "blind_only": 200,
        }
        for _ in range(5)
    ]) == {}
    assert aggregate_contributor_omissions(
        [
            {
                "contributor": "alice",
                "contributor_id": 101,
                "blind_contributor_id": 202,
                "grounding_verified": False,
                "matched": 1,
                "blind_only": 50,
            }
        ],
    ) == {}
    zero_agg = aggregate_contributor_omissions([
        {"contributor": "zero", "contributor_id": 105, "blind_contributor_id": 202, "matched": 0, "blind_only": 0, "primary_only": 0}
    ], min_papers=1)
    assert zero_agg["id:105"]["omission_rate"] == 0.0


def test_f1_threshold_counts_distinct_audited_papers_not_passes(
    tmp_path: Path,
    views_dir: Path,
    synth_reg: Registry,
    patch_synth_registry: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)
    monkeypatch.setattr(
        paper_text,
        "_http_get",
        lambda url: _article_xml(next((tok for tok in url.replace("/", "?").replace("=", "?").split("?") if tok.startswith("PMC")), "PMC9050001")),
    )
    papers_root = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"

    # 3 distinct papers x 2 verified blind passes each = 6 passes, but only 3 audited papers (< 5)
    for i in range(1, 4):
        pid = f"PMC905000{i}"
        pdir = _write_v04_paper(papers_root, pid, contributor="alice-three", reg=synth_reg)
        for reader, rid in (("bob-r", 202), ("carol-r", 303)):
            doc = build_blind_pass_record(
                pdir,
                reader,
                rid,
                "m2",
                [_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1))],
                repo_root=REPO_ROOT,
            )
            write_blind_pass_record(pdir, doc, repo_root=REPO_ROOT)
        assert paper_check_v02.check_entry(pdir, fetch=True, verifications_dir=vdir)["result"] == "passed"

    exp_dir = tmp_path / "export"
    export_site_data(
        [SYNTH_DISEASE], papers_root, views_dir, exp_dir, reg=synth_reg, repo_root=REPO_ROOT, verifications_dir=vdir
    )
    contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))
    prof = next(c for c in contribs["contributors"] if c["contributor"] == "alice-three")
    assert prof["blind_passes_audited"] == 3
    assert prof["omission_rate"] is None

    site_dir = tmp_path / "site"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)
    html = (site_dir / "contributors" / "alice-three" / "index.html").read_text(encoding="utf-8")
    assert "Blind second-pass audits: 3 (omission rate is shown from 5 audited papers)." in html
    assert "Blind second-pass omission rate:" not in html


def test_f2_prior_reviewer_and_confirmer_refused_blind_pass(
    tmp_path: Path, synth_reg: Registry
) -> None:
    for sub, noun in (("reviews", "review"), ("confirmations", "confirmation")):
        repo = tmp_path / sub
        pdir = _write_v04_paper(repo / "papers", "PMC9060001", contributor="alice-bio", reg=synth_reg)
        (pdir / sub).mkdir()
        (pdir / sub / "bob-reader.yaml").write_text(
            yaml.safe_dump({"paper_id": "PMC9060001", "provenance": {"reviewer": "bob-reader", "reviewer_id": 202}}),
            encoding="utf-8",
        )
        claim = _blind_claim(SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase", locator=_blind_locator(0))
        with pytest.raises(BlindPassError, match=noun):
            build_blind_pass_record(pdir, "bob-reader", 202, "m2", [claim], repo_root=REPO_ROOT)
        with pytest.raises(BlindPassError, match=noun):
            build_blind_pass_record(pdir, "bob-alt", 202, "m2", [claim], repo_root=REPO_ROOT)

        cls = gate.classify_pr_files(
            [{"filename": "papers/PMC9060/PMC9060001/blind_passes/bob-reader.yaml", "status": "added"}],
            1,
            repo,
        )
        assert cls.kind == "blind_pass_add"

        class _FakeAPI:
            def get_pr(self, _n: int) -> dict[str, Any]:
                return {}

            def list_commits(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
                return []

        verdict, reasons, _ = gate._blind_pass_main_side(_FakeAPI(), repo, cls, "bob-reader", 202)
        assert verdict == "fail"
        assert any(noun in r.lower() and "owner review" not in r.lower() for r in reasons)

        # Renamed login with matching provenance.reviewer_id still refused by stdlib identity check
        cls_alt = gate.classify_pr_files(
            [{"filename": "papers/PMC9060/PMC9060001/blind_passes/bob-alt.yaml", "status": "added"}],
            1,
            repo,
        )
        assert cls_alt.kind == "blind_pass_add"
        verdict_alt, reasons_alt, _ = gate._blind_pass_main_side(_FakeAPI(), repo, cls_alt, "bob-alt", 202)
        assert verdict_alt == "fail"
        assert any(f"account already filed {noun}" in r for r in reasons_alt)


def test_f6_paper_gate_blind_pass_e2e_wiring_and_mutants(
    tmp_path: Path, patch_synth_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from test_kan199_data_gate import FakeGitHubAPI, _init_repo_with_main, _make_bare_pr_remote  # noqa: E402
    import a4b.compiler as compiler_mod  # noqa: E402
    import a4b.normaliser as norm_mod  # noqa: E402
    import a4b.site as site_mod  # noqa: E402

    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)
    pmcid = "PMC9070001"
    shard = pmcid[:7]
    folder_rel = f"papers/{shard}/{pmcid}"
    alice = {"login": "alice-bio", "id": 1001}
    bob = {"login": "bob-reader", "id": 2002}
    carol = {"login": "carol-reader", "id": 3003}
    s1 = _TEST_SENTENCES[0][0]
    s2 = _TEST_SENTENCES[1][0]

    def _make_gate_repo(name: str, *, access_status: str = "open_access_reuse") -> tuple[Path, Path, dict[str, list[dict[str, Any]]]]:
        repo = _init_repo_with_main(tmp_path / name)
        pdir = _write_v04_paper(repo / "papers", pmcid, contributor=alice["login"], access_status=access_status)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "Add paper"], check=True)
        base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, text=True, capture_output=True).stdout.strip()
        pulls = {base_sha: [{"number": 1, "merged_at": "2026-12-09T00:00:00Z", "merge_commit_sha": base_sha, "user": alice}]}
        return repo, pdir, pulls

    def _stage_ok(_repo: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
        paper_doc = yaml.safe_load(raw_blobs["paper.yaml"].decode("utf-8"))
        bp_docs = {r: yaml.safe_load(b.decode("utf-8")) for r, b in raw_blobs.items() if r.startswith("blind_passes/")}
        return {"docs": {"paper": paper_doc, "blind_passes": bp_docs}, "check_paper": {}, "check_data": {}}, []

    monkeypatch.setattr(paper_text, "_http_get", lambda _url: _article_xml(pmcid, [s1, s2]))

    # 1. Clean open_access_reuse blind pass merges via run_check + run_merge & dispatches trusted_verifications
    repo, pdir, pulls = _make_gate_repo("clean_repo")
    clean_doc = build_blind_pass_record(
        pdir,
        bob["login"],
        bob["id"],
        "synth-model-b",
        [_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1))],
        repo_root=REPO_ROOT,
    )
    bp_rel = f"{folder_rel}/blind_passes/{bob['login']}.yaml"
    bp_bytes = yaml.safe_dump(clean_doc, sort_keys=False).encode("utf-8")
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path / "pr_clean", repo, 51, {bp_rel: bp_bytes})
    pr = {"number": 51, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha}, "user": bob, "changed_files": 1, "body": f"Paper: {pmcid}\nBlocked: none\n"}
    files = [{"filename": bp_rel, "status": "added", "sha": shas[bp_rel]}]
    api = FakeGitHubAPI(pr=pr, files=files, commit_pulls=pulls)
    tv_dispatches: list[tuple[str, dict[str, Any] | None]] = []
    monkeypatch.setattr(
        api,
        "dispatch_trusted_verifications",
        lambda ref="main", inputs=None: tv_dispatches.append((ref, inputs)),
    )

    chk = gate.run_check(api, repo, 51, "pull_request_target", remote_url=remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert chk is not None and chk["verdict"] == "merge", chk
    mrg = gate.run_merge(api, repo, 51, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert mrg["merged"] == "true"
    assert tv_dispatches == [("main", {"paper_ids": pmcid, "reconcile": "true"})]

    # 2. OA blind pass with fabricated quote not in fetched XML fails run_check (B1 gate grounding)
    bad_quote_doc = copy.deepcopy(clean_doc)
    bad_quote_doc["claims"][0]["locator"] = {"section": "Results", "quote": "Fabricated claim quote absent from article text."}
    bad_q_remote, bad_q_head, bad_q_shas = _make_bare_pr_remote(
        tmp_path / "pr_bad_quote", repo, 52, {bp_rel: yaml.safe_dump(bad_quote_doc, sort_keys=False).encode("utf-8")}
    )
    bad_q_api = FakeGitHubAPI(
        pr={**pr, "number": 52, "head": {"sha": bad_q_head}},
        files=[{"filename": bp_rel, "status": "added", "sha": bad_q_shas[bp_rel]}],
        commit_pulls=pulls,
    )
    bad_q_chk = gate.run_check(bad_q_api, repo, 52, "pull_request_target", remote_url=bad_q_remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert bad_q_chk is not None and bad_q_chk["verdict"] == "fail"
    assert "quote not found" in json.dumps(gate.decode_summary(bad_q_chk["summary_b64"]))

    # 3. Kills c_filename_author and m_filename_author: filename != PR author
    wrong_rel = f"{folder_rel}/blind_passes/{carol['login']}.yaml"
    carol_doc = copy.deepcopy(clean_doc)
    carol_doc["provenance"]["blind_author"] = carol["login"]
    carol_doc["provenance"]["blind_author_id"] = carol["id"]
    wf_remote, wf_head, wf_shas = _make_bare_pr_remote(
        tmp_path / "pr_wrong_file", repo, 53, {wrong_rel: yaml.safe_dump(carol_doc, sort_keys=False).encode("utf-8")}
    )
    wf_api = FakeGitHubAPI(
        pr={**pr, "number": 53, "head": {"sha": wf_head}, "user": bob},
        files=[{"filename": wrong_rel, "status": "added", "sha": wf_shas[wrong_rel]}],
        commit_pulls=pulls,
    )
    wf_chk = gate.run_check(wf_api, repo, 53, "pull_request_target", remote_url=wf_remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert wf_chk is not None and wf_chk["verdict"] == "fail"
    assert "blind pass filename" in json.dumps(gate.decode_summary(wf_chk["summary_b64"]))
    with pytest.raises(gate.GateError, match="blind pass filename"):
        gate.run_merge(wf_api, repo, 53, wf_head, "pull_request_target", remote_url=wf_remote, allow_local_remote=True)

    # 4. Kills v_self_owner_id and m_main_side: different login sharing paper creator's numeric GitHub id
    alice_alt = {"login": "alice-alt", "id": alice["id"]}
    alt_rel = f"{folder_rel}/blind_passes/{alice_alt['login']}.yaml"
    alt_doc = copy.deepcopy(clean_doc)
    alt_doc["provenance"]["blind_author"] = alice_alt["login"]
    alt_doc["provenance"]["blind_author_id"] = alice_alt["id"]
    alt_remote, alt_head, alt_shas = _make_bare_pr_remote(
        tmp_path / "pr_owner_id", repo, 54, {alt_rel: yaml.safe_dump(alt_doc, sort_keys=False).encode("utf-8")}
    )
    alt_api = FakeGitHubAPI(
        pr={**pr, "number": 54, "head": {"sha": alt_head}, "user": alice_alt},
        files=[{"filename": alt_rel, "status": "added", "sha": alt_shas[alt_rel]}],
        commit_pulls=pulls,
    )
    alt_chk = gate.run_check(alt_api, repo, 54, "pull_request_target", remote_url=alt_remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert alt_chk is not None and alt_chk["verdict"] == "fail"
    assert "self-audit refused" in json.dumps(gate.decode_summary(alt_chk["summary_b64"]))
    with pytest.raises(gate.GateError, match="self-audit refused"):
        gate.run_merge(alt_api, repo, 54, alt_head, "pull_request_target", remote_url=alt_remote, allow_local_remote=True)

    # 5. Kills c_skip_check_blind_pass: valid identity headers, invalid audited_at calendar date
    bad_date_doc = copy.deepcopy(clean_doc)
    bad_date_doc["provenance"]["audited_at"] = "2026-02-31"
    bd_remote, bd_head, bd_shas = _make_bare_pr_remote(
        tmp_path / "pr_bad_date", repo, 55, {bp_rel: yaml.safe_dump(bad_date_doc, sort_keys=False).encode("utf-8")}
    )
    bd_api = FakeGitHubAPI(
        pr={**pr, "number": 55, "head": {"sha": bd_head}},
        files=[{"filename": bp_rel, "status": "added", "sha": bd_shas[bp_rel]}],
        commit_pulls=pulls,
    )
    bd_chk = gate.run_check(bd_api, repo, 55, "pull_request_target", remote_url=bd_remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert bd_chk is not None and bd_chk["verdict"] == "fail"
    assert "calendar date" in json.dumps(gate.decode_summary(bd_chk["summary_b64"]))

    # 5b. closed_access invalid blind pass kills c_skip_check_blind_pass (initial check_blind_pass call is the only one)
    ca_repo, ca_pdir, ca_pulls = _make_gate_repo("ca_repo", access_status="closed_access")
    ca_doc = build_blind_pass_record(
        ca_pdir,
        bob["login"],
        bob["id"],
        "synth-model-b",
        [_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1, access_status="closed_access"))],
        repo_root=REPO_ROOT,
    )
    ca_doc["provenance"]["audited_at"] = "2026-02-31"
    ca_remote, ca_head, ca_shas = _make_bare_pr_remote(
        tmp_path / "pr_ca_bad_date", ca_repo, 550, {bp_rel: yaml.safe_dump(ca_doc, sort_keys=False).encode("utf-8")}
    )
    ca_api = FakeGitHubAPI(
        pr={**pr, "number": 550, "head": {"sha": ca_head}},
        files=[{"filename": bp_rel, "status": "added", "sha": ca_shas[bp_rel]}],
        commit_pulls=ca_pulls,
    )
    ca_chk = gate.run_check(ca_api, ca_repo, 550, "pull_request_target", remote_url=ca_remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert ca_chk is not None and ca_chk["verdict"] == "fail"
    assert "calendar date" in json.dumps(gate.decode_summary(ca_chk["summary_b64"]))

    # 6. Kills c_skip_cross_check: unquoted YAML 1.1 bool `on` vs stdlib string `"on"`
    on_user = {"login": "on", "id": 7007}
    on_rel = f"{folder_rel}/blind_passes/on.yaml"
    on_raw = yaml.safe_dump(
        {**clean_doc, "provenance": {**clean_doc["provenance"], "blind_author": "on", "blind_author_id": 7007}},
        sort_keys=False,
    ).replace("blind_author: 'on'", "blind_author: on").replace('blind_author: "on"', "blind_author: on").encode("utf-8")
    on_remote, on_head, on_shas = _make_bare_pr_remote(tmp_path / "pr_xcheck", repo, 56, {on_rel: on_raw})
    on_api = FakeGitHubAPI(
        pr={**pr, "number": 56, "head": {"sha": on_head}, "user": on_user},
        files=[{"filename": on_rel, "status": "added", "sha": on_shas[on_rel]}],
        commit_pulls=pulls,
    )
    on_chk = gate.run_check(on_api, repo, 56, "pull_request_target", remote_url=on_remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert on_chk is not None and on_chk["verdict"] == "fail"
    assert "must be a str, got bool" in json.dumps(gate.decode_summary(on_chk["summary_b64"]))

    # 7. Kills c_skip_staged_copy: free_to_read_no_reuse blind pass smuggling copied sentence in notes
    nr_repo, nr_pdir, nr_pulls = _make_gate_repo("nr_repo", access_status="free_to_read_no_reuse")
    nr_doc = build_blind_pass_record(
        nr_pdir,
        bob["login"],
        bob["id"],
        "synth-model-b",
        [_blind_claim(
            SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease",
            locator=_blind_locator(1, access_status="free_to_read_no_reuse"),
            notes=s1,
        )],
        repo_root=REPO_ROOT,
    )
    nr_remote, nr_head, nr_shas = _make_bare_pr_remote(
        tmp_path / "pr_nr", nr_repo, 57, {bp_rel: yaml.safe_dump(nr_doc, sort_keys=False).encode("utf-8")}
    )
    nr_api = FakeGitHubAPI(
        pr={**pr, "number": 57, "head": {"sha": nr_head}},
        files=[{"filename": bp_rel, "status": "added", "sha": nr_shas[bp_rel]}],
        commit_pulls=nr_pulls,
    )
    nr_chk = gate.run_check(nr_api, nr_repo, 57, "pull_request_target", remote_url=nr_remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert nr_chk is not None and nr_chk["verdict"] == "fail"
    assert "QUOTE" in json.dumps(gate.decode_summary(nr_chk["summary_b64"]))

    # 8. Kills v_one_per_account_ident: same numeric id with renamed login when bob.yaml already landed
    (pdir / "blind_passes").mkdir()
    (pdir / "blind_passes" / "bob-reader.yaml").write_bytes(bp_bytes)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "Land bob blind pass"], check=True)
    bob_alt = {"login": "bob-alt", "id": bob["id"]}
    bob_alt_rel = f"{folder_rel}/blind_passes/{bob_alt['login']}.yaml"
    bob_alt_doc = copy.deepcopy(clean_doc)
    bob_alt_doc["provenance"]["blind_author"] = bob_alt["login"]
    ba_remote, ba_head, ba_shas = _make_bare_pr_remote(
        tmp_path / "pr_one_per_acct", repo, 58, {bob_alt_rel: yaml.safe_dump(bob_alt_doc, sort_keys=False).encode("utf-8")}
    )
    ba_api = FakeGitHubAPI(
        pr={**pr, "number": 58, "head": {"sha": ba_head}, "user": bob_alt},
        files=[{"filename": bob_alt_rel, "status": "added", "sha": ba_shas[bob_alt_rel]}],
        commit_pulls=pulls,
    )
    ba_chk = gate.run_check(ba_api, repo, 58, "pull_request_target", remote_url=ba_remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert ba_chk is not None and ba_chk["verdict"] == "fail"
    assert "one blind pass per account" in json.dumps(gate.decode_summary(ba_chk["summary_b64"]))

    # 9. Kills c_skip_new_invalid_bp: real _stage_and_check_entry detects newly invalid blind pass
    import shutil
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "check_path_leaks.py").write_text("# stub\n", encoding="utf-8")
    shutil.copytree(REPO_ROOT / "schema", repo / "schema", dirs_exist_ok=True)
    (repo / "imports" / "open_targets_open_core" / SYNTH_DISEASE.replace(":", "_")).mkdir(parents=True, exist_ok=True)
    (repo / "imports" / "open_targets_open_core" / SYNTH_DISEASE.replace(":", "_") / "disease.json").write_text("{}", encoding="utf-8")
    (repo / "imports" / "open_targets_open_core" / "diseases.txt").write_text(f"{SYNTH_DISEASE.replace(':', '_')}\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "Add stage fixtures"], check=True)
    real_subproc_run = subprocess.run

    def _fake_subproc_run(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[0] == "git":
            return real_subproc_run(cmd, **kwargs)
        if "check-paper" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({"result": "passed", "text_source": "fetched", "identity": "checked against the article's own identifiers", "licence": "checked against Europe PMC"}),
                stderr="",
            )
        n = sum(1 for t in cmd if t.endswith(".yaml"))
        return subprocess.CompletedProcess(cmd, 0, stdout=f'{{"scanned_count": {n}, "skipped_count": 0, "hits": []}}', stderr="")

    class _DummyCorpusIndex:
        @classmethod
        def open_or_build(cls, *_a: Any, **_kw: Any) -> "_DummyCorpusIndex":
            return cls()

        def close(self) -> None:
            pass

    monkeypatch.setattr(gate.subprocess, "run", _fake_subproc_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: object()))
    monkeypatch.setattr(norm_mod, "view_entry", lambda *a, **kw: {})
    monkeypatch.setattr(compiler_mod, "materialize_open_core_views", lambda *a, **kw: None)
    monkeypatch.setattr(gate, "_run_site_build_dry_run", lambda *a, **kw: None)
    import a4b.gate_index as gate_index_mod  # noqa: E402
    monkeypatch.setattr(gate_index_mod, "CorpusIndex", _DummyCorpusIndex)

    def _stub_export_site_data(_curies: Any, p_root: Path, _views: Any, _exp: Any, **kw: Any) -> dict[str, Any]:
        inv_bp: list[dict[str, str]] = []
        scan_blind_passes(
            p_root,
            only_dirs=kw.get("only_dirs"),
            invalid_blind_passes=inv_bp,
            stale_blind_passes=[],
            repo_root=REPO_ROOT,
        )
        return {"invalid_reviews": [], "invalid_blind_passes": inv_bp}

    monkeypatch.setattr(site_mod, "export_site_data", _stub_export_site_data)
    edited_paper = yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
    edited_paper["access_status"] = "free_to_read_no_reuse"
    edited_paper["license"] = "all_rights_reserved"
    edit_rel = f"{folder_rel}/paper.yaml"
    ed_remote, ed_head, ed_shas = _make_bare_pr_remote(
        tmp_path / "pr_new_invalid_bp", repo, 59, {edit_rel: yaml.safe_dump(edited_paper, sort_keys=False).encode("utf-8")}
    )
    ed_api = FakeGitHubAPI(
        pr={**pr, "number": 59, "head": {"sha": ed_head}, "user": alice},
        files=[{"filename": edit_rel, "status": "modified", "sha": ed_shas[edit_rel]}],
        commit_pulls=pulls,
    )
    ed_chk = gate.run_check(ed_api, repo, 59, "pull_request_target", remote_url=ed_remote, allow_local_remote=True)
    assert ed_chk is not None and ed_chk["verdict"] == "fail"
    assert "quote is forbidden" in json.dumps(gate.decode_summary(ed_chk["summary_b64"]))

    edit_blobs = {
        "paper.yaml": yaml.safe_dump(edited_paper, sort_keys=False).encode("utf-8"),
        "experiments.yaml": (pdir / "experiments.yaml").read_bytes(),
        "claims.yaml": (pdir / "claims.yaml").read_bytes(),
        "blind_passes/bob-reader.yaml": bp_bytes,
    }
    edit_cls = gate.FileClassification(
        "edit", pmcid, shard, folder_rel, files_by_name={"paper.yaml": {"filename": edit_rel, "status": "modified"}}
    )
    _, stage_errs = gate._stage_and_check_entry(repo, edit_cls, edit_blobs)
    assert any("quote is forbidden" in e for e in stage_errs), stage_errs


def test_r4_b1_dedup_per_sentence_cap_and_primary_cap(
    tmp_path: Path, synth_reg: Registry, patch_synth_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner Ruling 71(a): deduplicate blind_only by finding_key, cap 1 per grounded sentence, and cap vs primary count."""
    assert MAX_BLIND_ONLY_PER_SENTENCE == 1
    assert MAX_BLIND_ONLY_RELATIVE_MULTIPLIER == 2
    assert MIN_BLIND_ONLY_CAP == 5

    primary_two = {
        "paper_id": "PMC9080001",
        "claims": [
            _make_claim("PMC9080001", 1, SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase"),
            _make_claim("PMC9080001", 2, SYNTH_GENE_E, "SYNTH_GENE_E", "binds", SYNTH_GENE_A, "SYNTH_GENE_A", "present", sentence_idx=2),
        ],
    }

    # 1. 300 duplicate finding_keys differing only in notes -> deduped to 1
    loc_s1 = _blind_locator(1)
    dup_blind = {
        "paper_id": "PMC9080001",
        "claims": [
            {
                **_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=loc_s1),
                "notes": f"copy {i}",
            }
            for i in range(300)
        ],
    }
    res_dup = compare_claim_sets(primary_two, dup_blind, repo_root=REPO_ROOT, reg=synth_reg)
    s_dup = res_dup["summary"]
    assert s_dup["blind_only_raw"] == 300
    assert s_dup["blind_only_deduped"] == 1
    assert s_dup["blind_only_capped_by_sentence"] == 1
    assert s_dup["blind_only_capped_by_primary"] == 1
    assert s_dup["blind_only"] == 1
    assert len(res_dup["blind_only"]) == 1
    assert s_dup["total_unique_findings"] == 3
    assert s_dup["omission_rate"] == pytest.approx(1 / 3)

    # 2. 300 distinct invented claims all citing one grounded sentence (sha+anchor, quote, or mixed) -> capped at 1
    invented_same_sent = {
        "paper_id": "PMC9080001",
        "claims": [
            {
                "subject": {"kind": "gene", "label": f"invented gene {i}"},
                "predicate": "decreases",
                "object": {"kind": "gene", "label": f"invented target {i}"},
                "direction": "decrease",
                "locator": (
                    dict(loc_s1)
                    if i % 3 == 0
                    else {"section": "Results", "quote": _TEST_SENTENCES[1][0]}
                    if i % 3 == 1
                    else {
                        "section": "Results",
                        "sentence_sha256": loc_s1["sentence_sha256"],
                        "short_anchor": loc_s1["short_anchor"],
                    }
                ),
            }
            for i in range(300)
        ],
    }
    res_sent = compare_claim_sets(primary_two, invented_same_sent, repo_root=REPO_ROOT, reg=synth_reg)
    s_sent = res_sent["summary"]
    assert s_sent["blind_only_raw"] == 300
    assert s_sent["blind_only_deduped"] == 300
    assert s_sent["blind_only_capped_by_sentence"] == 1
    assert s_sent["blind_only_capped_by_primary"] == 1
    assert s_sent["blind_only"] == 1
    assert len(res_sent["blind_only"]) == 1

    # 3. 10 distinct grounded sentences on a 2-claim paper -> capped at max(2*2, 5) = 5 -> omission_rate = 5/7
    ten_sent_blind = {
        "paper_id": "PMC9080001",
        "claims": [
            {
                "subject": {"kind": "gene", "label": f"novel gene {i}"},
                "predicate": "increases",
                "object": {"kind": "gene", "label": f"novel target {i}"},
                "direction": "increase",
                "locator": {
                    "section": "Results",
                    "sentence_sha256": canonical_sentence_sha256(f"Novel distinct sentence number {i} in the paper."),
                    "short_anchor": f"Novel distinct sentence number {i}",
                    "quote": f"Novel distinct sentence number {i} in the paper.",
                },
            }
            for i in range(10)
        ],
    }
    res_p2 = compare_claim_sets(primary_two, ten_sent_blind, repo_root=REPO_ROOT, reg=synth_reg)
    s_p2 = res_p2["summary"]
    assert s_p2["blind_only_raw"] == 10
    assert s_p2["blind_only_deduped"] == 10
    assert s_p2["blind_only_capped_by_sentence"] == 10
    assert s_p2["blind_only_capped_by_primary"] == 5
    assert s_p2["blind_only"] == 5
    assert s_p2["total_unique_findings"] == 7
    assert s_p2["omission_rate"] == pytest.approx(5 / 7)

    # 4-claim paper -> cap is max(4*2, 5) = 8 -> 8 / (4 + 8) = 8/12
    primary_four = {
        "paper_id": "PMC9080001",
        "claims": [
            _make_claim("PMC9080001", 1, SYNTH_GENE_A, "SYNTH_GENE_A", "increases", SYNTH_GENE_B, "SYNTH_GENE_B", "increase"),
            _make_claim("PMC9080001", 2, SYNTH_GENE_E, "SYNTH_GENE_E", "binds", SYNTH_GENE_A, "SYNTH_GENE_A", "present", sentence_idx=2),
            {
                "claim_id": "PMC9080001.c03",
                "subject": {"kind": "gene", "label": "prim gene 3"},
                "predicate": "increases",
                "object": {"kind": "gene", "label": "prim target 3"},
                "direction": "increase",
            },
            {
                "claim_id": "PMC9080001.c04",
                "subject": {"kind": "gene", "label": "prim gene 4"},
                "predicate": "decreases",
                "object": {"kind": "gene", "label": "prim target 4"},
                "direction": "decrease",
            },
        ],
    }
    res_p4 = compare_claim_sets(primary_four, ten_sent_blind, repo_root=REPO_ROOT, reg=synth_reg)
    assert res_p4["summary"]["blind_only_capped_by_primary"] == 8
    assert res_p4["summary"]["blind_only"] == 8
    assert res_p4["summary"]["omission_rate"] == pytest.approx(8 / 12)

    # 4. scan_blind_passes integration: 300 copies + 300 invented on 1 real sentence -> <= 1 missed per paper
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)
    monkeypatch.setattr(paper_text, "_mirror_versions", lambda _p: [])
    monkeypatch.setattr(paper_check_v02, "fetch_epmc_licence", lambda _p: "cc by")
    monkeypatch.setattr(paper_text, "_http_get", lambda url: _article_xml(
        next(tok for tok in url.replace("/", "?").replace("=", "?").split("?") if tok.startswith("PMC") and tok[3:].isdigit())
    ))
    papers_root = tmp_path / "papers"
    vdir = tmp_path / "verif"
    pdir_dup = _write_v04_paper(papers_root, "PMC9080101", contributor="alice-scan", reg=synth_reg)
    doc_dup = build_blind_pass_record(pdir_dup, "bob-scan", 2010, "m2", dup_blind["claims"], repo_root=REPO_ROOT)
    write_blind_pass_record(pdir_dup, doc_dup, repo_root=REPO_ROOT)
    pdir_inv = _write_v04_paper(papers_root, "PMC9080102", contributor="alice-scan", reg=synth_reg)
    doc_inv = build_blind_pass_record(
        pdir_inv,
        "bob-scan",
        2010,
        "m2",
        [
            {
                "subject": {"kind": "gene", "label": f"invented gene {i}"},
                "predicate": "decreases",
                "object": {"kind": "gene", "label": f"invented target {i}"},
                "direction": "decrease",
                "locator": dict(loc_s1),
            }
            for i in range(300)
        ],
        repo_root=REPO_ROOT,
    )
    write_blind_pass_record(pdir_inv, doc_inv, repo_root=REPO_ROOT)
    tv = run_trusted_verifications(
        repo_root=REPO_ROOT, papers_root=papers_root, verifications_dir=vdir, paper_dirs=[pdir_dup, pdir_inv], verify_licence=True
    )
    assert tv["written_count"] == 2
    scan_out = scan_blind_passes(
        papers_root, verifications_dir=vdir, invalid_blind_passes=[], stale_blind_passes=[], unverified_blind_passes=[], repo_root=REPO_ROOT, min_papers=2
    )
    row = scan_out["contributors"]["alice-scan"]
    assert row["blind_passes_audited"] == 2
    assert row["claims_missed"] == 2
    assert row["blind_only_raw"] == 600
    assert row["blind_only_deduped"] == 301
    assert row["blind_only_capped_by_sentence"] == 2
    assert row["blind_only_capped_by_primary"] == 2
    assert row["omission_rate"] == pytest.approx(2 / 6)


def test_r4_f2_site_records_unverified_and_names_stale_blind_passes(
    tmp_path: Path,
    views_dir: Path,
    synth_reg: Registry,
    patch_synth_registry: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """F2: review_and_rerun_tallies & export_site_data record unverified/empty/closed-access passes and name stale passes."""
    papers_root = tmp_path / "papers"
    vdir = tmp_path / "verif"

    # 1. Unverified pass (no trusted_verifications)
    p_unv = _write_v04_paper(papers_root, "PMC9081001", contributor="alice-f2", reg=synth_reg)
    bp_unv = write_blind_pass_record(
        p_unv,
        build_blind_pass_record(
            p_unv, "bob-1", 2001, "m2",
            [_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1))],
            repo_root=REPO_ROOT,
        ),
        repo_root=REPO_ROOT,
    )
    # 2. Empty pass (claims: [])
    p_empty = _write_v04_paper(papers_root, "PMC9081002", contributor="alice-f2", reg=synth_reg)
    bp_empty = write_blind_pass_record(
        p_empty, build_blind_pass_record(p_empty, "bob-2", 2002, "m2", [], repo_root=REPO_ROOT), repo_root=REPO_ROOT
    )
    # 3. Closed-access pass
    p_closed = _write_v04_paper(papers_root, "PMC9081003", contributor="alice-f2", access_status="closed_access", reg=synth_reg)
    bp_closed = write_blind_pass_record(
        p_closed,
        build_blind_pass_record(
            p_closed, "bob-3", 2003, "m2",
            [_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1, access_status="closed_access"))],
            repo_root=REPO_ROOT,
        ),
        repo_root=REPO_ROOT,
    )
    # 4. Stale pass
    p_stale = _write_v04_paper(papers_root, "PMC9081004", contributor="alice-f2", reg=synth_reg)
    bp_stale = write_blind_pass_record(
        p_stale,
        build_blind_pass_record(
            p_stale, "bob-4", 2004, "m2",
            [_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1))],
            repo_root=REPO_ROOT,
        ),
        repo_root=REPO_ROOT,
    )
    cdoc = yaml.safe_load((p_stale / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["notes"] = "edited after blind pass"
    (p_stale / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")

    entries = [{"dir": str(d)} for d in (p_unv, p_empty, p_closed, p_stale)]
    tallies = review_and_rerun_tallies(papers_root, entries, verifications_dir=vdir, repo_root=REPO_ROOT)
    unv_paths = {Path(x["path"]) for x in tallies["unverified_blind_passes"]}
    assert unv_paths == {bp_unv, bp_empty, bp_closed}
    assert [Path(x["path"]) for x in tallies["stale_blind_passes"]] == [bp_stale]

    capsys.readouterr()
    exp_summary = export_site_data(
        [SYNTH_DISEASE], papers_root, views_dir, tmp_path / "export", reg=synth_reg, repo_root=REPO_ROOT, verifications_dir=vdir
    )
    err = capsys.readouterr().err
    assert {Path(x["path"]) for x in exp_summary["unverified_blind_passes"]} == {bp_unv, bp_empty, bp_closed}
    assert [Path(x["path"]) for x in exp_summary["stale_blind_passes"]] == [bp_stale]
    for p in (bp_unv, bp_empty, bp_closed, bp_stale):
        assert p.name in err


def test_r4_f4_kills_surviving_r2_mutants(
    tmp_path: Path, synth_reg: Registry, patch_synth_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4: pin the 6 surviving R2 mutants (nonreuse section-only, gate OA no-fulltext, prior-reader stem/adder, tv reconcile)."""
    import subprocess
    from test_kan199_data_gate import FakeGitHubAPI, _init_repo_with_main, _make_bare_pr_remote

    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)
    monkeypatch.setattr(paper_text, "_mirror_versions", lambda _p: [])
    monkeypatch.setattr(paper_check_v02, "fetch_epmc_licence", lambda _p: "cc by")

    # 1. Kills r2_nonreuse_require_both: section-only locator on free_to_read_no_reuse must be refused
    p_nr = _write_v04_paper(tmp_path / "nr_papers", "PMC9082001", contributor="alice-nr", access_status="free_to_read_no_reuse", reg=synth_reg)
    sec_only_claim = _blind_claim(
        SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease",
        locator={"section": "Results"},
    )
    with pytest.raises(BlindPassError, match="must store both sentence_sha256 and short_anchor"):
        build_blind_pass_record(p_nr, "bob-nr", 2101, "m2", [sec_only_claim], repo_root=REPO_ROOT)

    # 2. Kills r2_prior_reader_lib_stem: reviews/<login>.yaml with DIFFERENT reviewer metadata still refused by stem
    p_stem = _write_v04_paper(tmp_path / "stem_papers", "PMC9082002", contributor="alice-s", reg=synth_reg)
    (p_stem / "reviews").mkdir()
    (p_stem / "reviews" / "bob-stem.yaml").write_text(
        yaml.safe_dump({"paper_id": "PMC9082002", "provenance": {"reviewer": "other-user", "reviewer_id": 9999}}, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(BlindPassError, match="already filed review"):
        build_blind_pass_record(
            p_stem,
            "bob-stem",
            2102,
            "m2",
            [_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1))],
            repo_root=REPO_ROOT,
        )

    # 3. Kills r2_gate_oa_nofulltext, r2_prior_reader_gate_stem, r2_prior_reader_gate_adder
    alice = {"login": "alice-g", "id": 1001}
    bob = {"login": "bob-g", "id": 2002}
    carol = {"login": "carol-g", "id": 3003}
    pmcid = "PMC9082003"
    repo = _init_repo_with_main(tmp_path / "gate_repo")
    pdir_g = _write_v04_paper(repo / "papers", pmcid, contributor=alice["login"], access_status="open_access_reuse", reg=synth_reg)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "Add paper"], check=True)
    base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, text=True, capture_output=True).stdout.strip()
    pulls: dict[str, list[dict[str, Any]]] = {
        base_sha: [{"number": 1, "merged_at": "2026-12-09T00:00:00Z", "merge_commit_sha": base_sha, "user": alice}]
    }

    def _stage_ok(_repo: Path, _cls: gate.FileClassification, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
        paper_doc = yaml.safe_load(raw_blobs["paper.yaml"].decode("utf-8"))
        bp_docs = {r: yaml.safe_load(b.decode("utf-8")) for r, b in raw_blobs.items() if r.startswith("blind_passes/")}
        return {"docs": {"paper": paper_doc, "blind_passes": bp_docs}, "check_paper": {}, "check_data": {}}, []

    # 3a. Kills r2_gate_oa_nofulltext: NoFullText during OA blind pass gate check -> hard fail
    bp_bob_doc = build_blind_pass_record(
        pdir_g,
        bob["login"],
        bob["id"],
        "m2",
        [_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1))],
        repo_root=REPO_ROOT,
    )
    bp_bob_rel = f"papers/{pmcid[:7]}/{pmcid}/blind_passes/{bob['login']}.yaml"
    nft_remote, nft_head, nft_shas = _make_bare_pr_remote(
        tmp_path / "pr_nofulltext", repo, 71, {bp_bob_rel: yaml.safe_dump(bp_bob_doc, sort_keys=False).encode("utf-8")}
    )
    nft_api = FakeGitHubAPI(
        pr={"number": 71, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": nft_head}, "user": bob, "changed_files": 1, "body": f"Paper: {pmcid}\nBlocked: none\n"},
        files=[{"filename": bp_bob_rel, "status": "added", "sha": nft_shas[bp_bob_rel]}],
        commit_pulls=pulls,
    )
    monkeypatch.setattr(paper_text, "fetch_open_access_record", lambda *_a, **_kw: (_ for _ in ()).throw(paper_text.NoFullText("missing full text")))
    nft_chk = gate.run_check(nft_api, repo, 71, "pull_request_target", remote_url=nft_remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert nft_chk is not None and nft_chk["verdict"] == "fail"
    nft_summary = gate.decode_summary(nft_chk["summary_b64"])
    assert nft_summary.get("not_checked") is False
    assert "No full text is available" in json.dumps(nft_summary)

    # 3b. Kills r2_prior_reader_gate_stem & r2_prior_reader_gate_adder:
    # Add reviews/bob-g.yaml (different reviewer metadata, added by carol) and reviews/alias-c.yaml (added by carol)
    (pdir_g / "reviews").mkdir()
    (pdir_g / "reviews" / "bob-g.yaml").write_text(
        yaml.safe_dump({"paper_id": pmcid, "provenance": {"reviewer": "other-rev", "reviewer_id": 8888}}, sort_keys=False),
        encoding="utf-8",
    )
    (pdir_g / "reviews" / "alias-c.yaml").write_text(
        yaml.safe_dump({"paper_id": pmcid, "provenance": {"reviewer": "alias-c", "reviewer_id": 9999}}, sort_keys=False),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "Add reviews by carol"], check=True)
    rev_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, text=True, capture_output=True).stdout.strip()
    pulls[rev_sha] = [{"number": 2, "merged_at": "2026-12-09T00:00:00Z", "merge_commit_sha": rev_sha, "user": carol}]

    # stem check for bob-g (provenance and git adder are NOT bob-g)
    stem_remote, stem_head, stem_shas = _make_bare_pr_remote(
        tmp_path / "pr_stem", repo, 72, {bp_bob_rel: yaml.safe_dump(bp_bob_doc, sort_keys=False).encode("utf-8")}
    )
    stem_api = FakeGitHubAPI(
        pr={"number": 72, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": stem_head}, "user": bob, "changed_files": 1, "body": f"Paper: {pmcid}\nBlocked: none\n"},
        files=[{"filename": bp_bob_rel, "status": "added", "sha": stem_shas[bp_bob_rel]}],
        commit_pulls=pulls,
    )
    stem_chk = gate.run_check(stem_api, repo, 72, "pull_request_target", remote_url=stem_remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert stem_chk is not None and stem_chk["verdict"] == "fail"
    assert "already filed review" in json.dumps(gate.decode_summary(stem_chk["summary_b64"]))
    cls_stem = gate.classify_pr_files([{"filename": bp_bob_rel, "status": "added"}], 1, repo)
    mv_stem, mr_stem, _ = gate._blind_pass_main_side(
        FakeGitHubAPI(commit_pulls=pulls), repo, cls_stem, bob["login"], bob["id"]
    )
    assert mv_stem == "fail" and any("already filed review" in r for r in mr_stem), (mv_stem, mr_stem)

    # adder check for carol (filename & provenance on alias-c.yaml differ from carol, only git adder_id matches)
    bp_carol_doc = copy.deepcopy(bp_bob_doc)
    bp_carol_doc["provenance"]["blind_author"] = carol["login"]
    bp_carol_doc["provenance"]["blind_author_id"] = carol["id"]
    bp_carol_rel = f"papers/{pmcid[:7]}/{pmcid}/blind_passes/{carol['login']}.yaml"
    adder_remote, adder_head, adder_shas = _make_bare_pr_remote(
        tmp_path / "pr_adder", repo, 73, {bp_carol_rel: yaml.safe_dump(bp_carol_doc, sort_keys=False).encode("utf-8")}
    )
    adder_api = FakeGitHubAPI(
        pr={"number": 73, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": adder_head}, "user": carol, "changed_files": 1, "body": f"Paper: {pmcid}\nBlocked: none\n"},
        files=[{"filename": bp_carol_rel, "status": "added", "sha": adder_shas[bp_carol_rel]}],
        commit_pulls=pulls,
    )
    adder_chk = gate.run_check(adder_api, repo, 73, "pull_request_target", remote_url=adder_remote, allow_local_remote=True, stage_runner=_stage_ok)
    assert adder_chk is not None and adder_chk["verdict"] == "fail"
    assert "already filed review" in json.dumps(gate.decode_summary(adder_chk["summary_b64"]))

    # 4. Kills r2_tv_reconcile_bp: adding a blind pass after primary verification must schedule paper in discover_reconcile_targets
    monkeypatch.setattr(paper_text, "_http_get", lambda _url: _article_xml("PMC9082004"))
    tv_papers = tmp_path / "tv_papers"
    tv_vdir = tmp_path / "tv_vdir"
    pdir_tv = _write_v04_paper(tv_papers, "PMC9082004", contributor="alice-tv", reg=synth_reg)
    run_trusted_verifications(repo_root=REPO_ROOT, papers_root=tv_papers, verifications_dir=tv_vdir, paper_dirs=[pdir_tv], verify_licence=True)
    targets_before, _, up_before = discover_reconcile_targets(tv_papers, tv_vdir)
    assert targets_before == [] and up_before == 1

    bp_tv_doc = build_blind_pass_record(
        pdir_tv,
        "bob-tv",
        2104,
        "m2",
        [_blind_claim(SYNTH_GENE_C, "SYNTH_GENE_C", "decreases", SYNTH_GENE_D, "SYNTH_GENE_D", "decrease", locator=_blind_locator(1))],
        repo_root=REPO_ROOT,
    )
    write_blind_pass_record(pdir_tv, bp_tv_doc, repo_root=REPO_ROOT)
    targets_after, _, up_after = discover_reconcile_targets(tv_papers, tv_vdir)
    assert targets_after == [pdir_tv] and up_after == 0
    run_trusted_verifications(repo_root=REPO_ROOT, papers_root=tv_papers, verifications_dir=tv_vdir, reconcile=True, verify_licence=True)
    assert read_blind_pass_verifications(
        "PMC9082004", tv_vdir, claims_raw=(pdir_tv / "claims.yaml").read_bytes(), access_status="open_access_reuse"
    ) == {"bob-tv.yaml"}
