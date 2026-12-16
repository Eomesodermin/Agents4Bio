"""KAN-286 Cluster 2: dead-code removal, helper consolidation, and Cluster 1 follow-ups."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import (  # noqa: E402
    _common,
    _formatting,
    _release,
    backbone_gtex,
    backbone_gwas,
    backbone_jensen,
    backbone_pins,
    blind_pass,
    checker,
    claims_hash,
    compiler,
    concepts,
    confirmations,
    data_fetch,
    dataset_spec,
    map_postprocess,
    map_sqlite,
    ot_quarterly,
    term_proposals,
    triage_intake,
    trusted_verifications,
)
from a4b.server import diseases  # noqa: E402
from scripts import build_backbone_goa, fetch_open_targets_slice, triage_term_proposals  # noqa: E402
import web.map_network as web_map_network  # noqa: E402


def test_atomic_write_bytes_and_sha256_consolidations(tmp_path: Path) -> None:
    target = tmp_path / "payload.bin"
    _release.atomic_write_bytes(target, b"alpha", suffix=".tmp")
    assert target.read_bytes() == b"alpha"
    assert (target.stat().st_mode & 0o777) == 0o644

    # Failure during write cleans up temporary file and leaves target untouched
    class _Boom(RuntimeError):
        pass

    with pytest.raises(_Boom):
        with _release.atomic_temp_path(target, suffix=".tmp") as tmp:
            tmp.write_bytes(b"corrupt")
            raise _Boom("abort")
    assert target.read_bytes() == b"alpha"
    assert [p.name for p in tmp_path.iterdir()] == ["payload.bin"]

    # ot_quarterly wrappers delegate to _release.atomic_write_bytes with 0644 mode
    json_path = tmp_path / "meta.json"
    written = ot_quarterly._write_json_atomic(json_path, {"ok": True, "n": 2})
    assert json.loads(written.decode("utf-8")) == {"ok": True, "n": 2}
    assert json_path.read_bytes() == written
    assert (json_path.stat().st_mode & 0o777) == 0o644

    raw_path = tmp_path / "raw.bin"
    ot_quarterly._write_bytes_atomic(raw_path, b"beta")
    assert raw_path.read_bytes() == b"beta"
    assert (raw_path.stat().st_mode & 0o777) == 0o644

    # mode=None preserves mkstemp 0600 permissions; atomic replacement replaces symlinks instead of following them
    secret_path = tmp_path / "secret.bin"
    _release.atomic_write_bytes(secret_path, b"secret", suffix=".tmp", mode=None)
    assert (secret_path.stat().st_mode & 0o777) == 0o600

    sym_target = tmp_path / "real_target.bin"
    sym_target.write_bytes(b"untouched")
    sym_dest = tmp_path / "link_dest.bin"
    sym_dest.symlink_to(sym_target)
    _release.atomic_write_bytes(sym_dest, b"replaced", suffix=".tmp")
    assert not sym_dest.is_symlink()
    assert sym_dest.read_bytes() == b"replaced"
    assert sym_target.read_bytes() == b"untouched"

    # trusted_verifications creates parent directories and writes atomically with 0600 mode
    nested = tmp_path / "sub" / "dir" / "PMC0000001.claims.json"
    trusted_verifications._write_bytes_atomic(nested, b'{"claims": []}\n')
    assert nested.read_bytes() == b'{"claims": []}\n'
    assert (nested.stat().st_mode & 0o777) == 0o600

    # map_sqlite._sha256_file delegates to _release.sha256_file
    assert map_sqlite._sha256_file is _release.sha256_file
    assert map_sqlite._sha256_file(raw_path) == hashlib.sha256(b"beta").hexdigest()


def test_det_id_size_tier_cap_edit_distance_and_sha256_hex_consolidations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_id = "e_" + hashlib.sha1(b"gtex|ENSG00000000001||0.5").hexdigest()[:20]
    assert _common.det_id("e_", "gtex", "ENSG00000000001", None, 0.5) == expected_id
    assert backbone_gtex._det_id is _common.det_id
    assert backbone_gwas._det_id is _common.det_id
    assert backbone_jensen._det_id is _common.det_id

    assert dataset_spec._size_tier_cap is data_fetch.size_tier_cap
    assert dataset_spec._size_tier_cap("contributor_sample_sheet") == 1 * 1024 * 1024
    assert dataset_spec._size_tier_cap("remote_archive_member") == 512 * 1024 * 1024
    assert dataset_spec._size_tier_cap("staged_file") == 2 * 1024 * 1024 * 1024
    assert checker._size_tier_cap("contributor_sample_sheet") == data_fetch.MAX_COMMITTED_SAMPLE_SHEET_BYTES
    assert checker._size_tier_cap("remote_archive_member") == data_fetch.MAX_REMOTE_ARCHIVE_MEMBER_BYTES
    assert checker._size_tier_cap("staged_file") == data_fetch.MAX_STAGED_FILE_BYTES
    assert data_fetch.size_tier_cap(None) == data_fetch.MAX_STAGED_FILE_BYTES
    with monkeypatch.context() as mp:
        mp.setattr(checker, "MAX_REMOTE_ARCHIVE_MEMBER_BYTES", 100)
        assert checker._size_tier_cap("remote_archive_member") == 100

    # dataset_spec._load_source_bytes enforces the 1 MiB sample sheet and 512 MiB member default caps
    sample_over = tmp_path / "sample_over.tsv"
    with sample_over.open("wb") as fh:
        fh.truncate(1 * 1024 * 1024 + 1)
    with pytest.raises(dataset_spec.DatasetSpecError, match="exceeds size cap"):
        dataset_spec._load_source_bytes(tmp_path, {"local_name": "sample_over.tsv", "kind": "contributor_sample_sheet"})

    member_over = tmp_path / "member_over.tsv"
    with member_over.open("wb") as fh:
        fh.truncate(512 * 1024 * 1024 + 1)
    with pytest.raises(dataset_spec.DatasetSpecError, match="exceeds size cap"):
        dataset_spec._load_source_bytes(tmp_path, {"local_name": "member_over.tsv", "kind": "remote_archive_member"})

    assert map_postprocess._edit_distance_1 is concepts._edit_distance_1
    assert concepts._edit_distance_1("abc", "abc") is False
    assert concepts._edit_distance_1("abc", "abd") is True
    assert concepts._edit_distance_1("abc", "ab") is True
    assert concepts._edit_distance_1("abc", "axc") is True
    assert concepts._edit_distance_1("abc", "axy") is False

    assert build_backbone_goa._validate_sha256_hex is backbone_pins.validate_sha256_hex
    assert build_backbone_goa._validate_sha256_hex("A" * 64) == "a" * 64
    with pytest.raises(ValueError, match="expected 64 hex chars"):
        build_backbone_goa._validate_sha256_hex("not-hex")


def test_claims_doc_is_current_shared_by_blind_pass_and_confirmations() -> None:
    assert blind_pass.blind_pass_is_current is claims_hash.claims_doc_is_current
    assert confirmations._confirmation_is_current is claims_hash.claims_doc_is_current

    claims_a = b"claims:\n  - claim_id: PMC1.c01\n  - claim_id: PMC1.c02\n"
    claims_reordered = b"# comment\nclaims:\n  - claim_id: PMC1.c02\n  - claim_id: PMC1.c01\n"
    claims_changed = b"claims:\n  - claim_id: PMC1.c01\n  - claim_id: PMC1.c03\n"
    content_sha = claims_hash.claims_content_sha256(claims_a)

    assert claims_hash.claims_doc_is_current({"claims_content_sha256": content_sha}, claims_reordered) is True
    assert claims_hash.claims_doc_is_current({"claims_content_sha256": content_sha}, claims_changed) is False
    assert claims_hash.claims_doc_is_current({"claims_content_sha256": content_sha}, b"claims: [unclosed") is False

    legacy_sha = hashlib.sha256(claims_a).hexdigest()
    assert claims_hash.claims_doc_is_current({"claims_sha256": legacy_sha}, claims_a) is True
    assert claims_hash.claims_doc_is_current({"claims_sha256": legacy_sha}, claims_reordered) is False
    # Upper-case content hash is rejected by lowercase _HEX64_RE and falls back to legacy hash
    assert (
        claims_hash.claims_doc_is_current(
            {"claims_content_sha256": content_sha.upper(), "claims_sha256": legacy_sha},
            claims_a,
        )
        is True
    )


def test_triage_shared_helpers_and_error_types(tmp_path: Path) -> None:
    assert triage_term_proposals.MAJOR_MODEL_ORGANISM_TAXA is term_proposals.MAJOR_MODEL_ORGANISM_TAXA
    assert triage_intake.MAJOR_MODEL_ORGANISM_TAXA is term_proposals.MAJOR_MODEL_ORGANISM_TAXA
    assert triage_term_proposals.species_rebuild_threshold is term_proposals.species_rebuild_threshold
    assert triage_intake.species_rebuild_threshold is term_proposals.species_rebuild_threshold
    assert triage_term_proposals._merged_pmcids is term_proposals.merged_pmcids
    assert triage_intake._merged_pmcids is term_proposals.merged_pmcids
    assert term_proposals._has_forbidden_chars is concepts.has_forbidden_chars

    assert term_proposals.species_rebuild_threshold("NCBITaxon:562") == 2
    assert term_proposals.species_rebuild_threshold("NCBITaxon:105023") == 2
    assert term_proposals.species_rebuild_threshold("NCBITaxon:999999") == 3
    assert term_proposals.species_rebuild_threshold("NCBITaxon:562", major_model_taxa=frozenset()) == 3
    assert (
        term_proposals.species_rebuild_threshold(
            "NCBITaxon:999999",
            major_model_taxa=frozenset({"NCBITaxon:999999"}),
        )
        == 2
    )
    assert triage_intake._has_control_chars("clean\ntext\t1") is False
    assert triage_intake._has_control_chars("bidi\u202etext") is True

    papers_root = tmp_path / "papers"
    (papers_root / "PMC1" / "PMC1234").mkdir(parents=True)
    (papers_root / "PMC1" / "PMC1234" / "paper.yaml").write_text("paper_id: PMC1234\n", encoding="utf-8")
    (papers_root / "OTHER" / "PMC9999").mkdir(parents=True)
    (papers_root / "OTHER" / "PMC9999" / "paper.yaml").write_text("paper_id: PMC9999\n", encoding="utf-8")
    (papers_root / "PMC1" / "NOTPMC").mkdir(parents=True)
    (papers_root / "PMC1" / "NOTPMC" / "paper.yaml").write_text("paper_id: NOTPMC\n", encoding="utf-8")
    assert term_proposals.merged_pmcids(papers_root) == {"PMC1234"}
    assert term_proposals.merged_pmcids(None) == set()

    # Missing DB raises caller-specific error types
    missing_db = tmp_path / "missing.sqlite"
    with pytest.raises(triage_term_proposals.TriageError, match="not found"):
        triage_term_proposals.load_unresolved_candidates_from_sqlite(missing_db)
    with pytest.raises(triage_intake.IntakeTriageError, match="not found"):
        triage_intake.load_unresolved_candidates_from_sqlite(missing_db)

    # Valid DB returns ordered rows (with tie-breakers and NULL suggested_action -> "") and symlink is rejected
    db_path = tmp_path / "a4b_map.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE unresolved_term_candidates ("
            "kind TEXT, canonical_label TEXT, sample_label TEXT, "
            "paper_count INTEGER, occurrence_count INTEGER, suggested_action TEXT)"
        )
        conn.executemany(
            "INSERT INTO unresolved_term_candidates VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("disease", "beta", "Beta", 2, 3, "ontology_addition"),
                ("disease", "alpha", "Alpha", 2, 3, None),
                ("anatomy", "zeta", "Zeta", 2, 3, "new_term"),
                ("gene", "high_occ", "HighOcc", 2, 9, "alias"),
                ("disease", "rare disorder", "Rare Disorder", 4, 7, "ontology_addition"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    expected_rows = [
        {
            "kind": "disease",
            "canonical_label": "rare disorder",
            "sample_label": "Rare Disorder",
            "paper_count": 4,
            "occurrence_count": 7,
            "suggested_action": "ontology_addition",
        },
        {
            "kind": "gene",
            "canonical_label": "high_occ",
            "sample_label": "HighOcc",
            "paper_count": 2,
            "occurrence_count": 9,
            "suggested_action": "alias",
        },
        {
            "kind": "anatomy",
            "canonical_label": "zeta",
            "sample_label": "Zeta",
            "paper_count": 2,
            "occurrence_count": 3,
            "suggested_action": "new_term",
        },
        {
            "kind": "disease",
            "canonical_label": "alpha",
            "sample_label": "Alpha",
            "paper_count": 2,
            "occurrence_count": 3,
            "suggested_action": "",
        },
        {
            "kind": "disease",
            "canonical_label": "beta",
            "sample_label": "Beta",
            "paper_count": 2,
            "occurrence_count": 3,
            "suggested_action": "ontology_addition",
        },
    ]

    rows = triage_term_proposals.load_unresolved_candidates_from_sqlite(db_path)
    assert rows == expected_rows
    assert triage_intake.load_unresolved_candidates_from_sqlite(db_path) == expected_rows

    # Read-only mode=ro is enforced via SQLite URI
    seen_uris: list[tuple[str, bool | None]] = []

    class _SqliteSpy:
        Error = sqlite3.Error

        @staticmethod
        def connect(target: str, **kwargs: Any) -> sqlite3.Connection:
            seen_uris.append((target, kwargs.get("uri")))
            return sqlite3.connect(target, **kwargs)

    db_path.chmod(0o444)
    try:
        assert term_proposals.load_unresolved_candidates_from_sqlite(db_path, sqlite_mod=_SqliteSpy) == expected_rows
    finally:
        db_path.chmod(0o644)
    assert len(seen_uris) == 1
    assert seen_uris[0][1] is True
    assert seen_uris[0][0].startswith("file:") and seen_uris[0][0].endswith("?mode=ro")

    # URI-special filenames (#, ?, %20) open cleanly without truncating or creating side files
    for fname in ("map#1.sqlite", "map?2.sqlite", "map%203.sqlite"):
        odd_db = tmp_path / fname
        odd_db.write_bytes(db_path.read_bytes())
        assert triage_term_proposals.load_unresolved_candidates_from_sqlite(odd_db) == expected_rows
        assert triage_intake.load_unresolved_candidates_from_sqlite(odd_db) == expected_rows
    assert not (tmp_path / "map").exists()

    # Missing required columns are refused
    bad_cols_db = tmp_path / "bad_cols.sqlite"
    conn_bad = sqlite3.connect(bad_cols_db)
    try:
        conn_bad.execute("CREATE TABLE unresolved_term_candidates (kind TEXT, canonical_label TEXT)")
        conn_bad.commit()
    finally:
        conn_bad.close()
    with pytest.raises(triage_term_proposals.TriageError, match="missing columns"):
        triage_term_proposals.load_unresolved_candidates_from_sqlite(bad_cols_db)
    with pytest.raises(triage_intake.IntakeTriageError, match="missing columns"):
        triage_intake.load_unresolved_candidates_from_sqlite(bad_cols_db)

    sym_db = tmp_path / "sym.sqlite"
    sym_db.symlink_to(db_path)
    with pytest.raises(triage_term_proposals.TriageError, match="regular file"):
        triage_term_proposals.load_unresolved_candidates_from_sqlite(sym_db)
    with pytest.raises(triage_intake.IntakeTriageError, match="regular file"):
        triage_intake.load_unresolved_candidates_from_sqlite(sym_db)


def test_diseases_read_regular_file_delegates_with_exact_errors(tmp_path: Path) -> None:
    real = tmp_path / "ok.json"
    real.write_bytes(b"hello")
    assert diseases._read_regular_file(real) == b"hello"

    with pytest.raises(ValueError, match="exceeds byte limit of 4"):
        diseases._read_regular_file(real, max_bytes=4)

    sym = tmp_path / "sym.json"
    sym.symlink_to(real)
    with pytest.raises(ValueError, match="is a symlink; refused"):
        diseases._read_regular_file(sym)

    with pytest.raises(ValueError, match="cannot open"):
        diseases._read_regular_file(tmp_path / "missing.json")


def test_web_map_network_isolated_import_and_formatting_delegation() -> None:
    script = (
        "import importlib.util, pathlib, sys; "
        "before = list(sys.path); "
        f"p = pathlib.Path({str(REPO_ROOT / 'web' / 'map_network.py')!r}); "
        "spec = importlib.util.spec_from_file_location('web_map_net_iso', p); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "assert mod._node_modality_suffix('rna:HGNC:1') == 'RNA'; "
        "assert mod._claim_direction_text({'direction': 'increase', 'direction_label': 'an increase'}, directed=False) == 'positive correlation'; "
        "assert list(sys.path) == before"
    )
    subprocess.run([sys.executable, "-I", "-W", "error", "-c", script], check=True)
    assert web_map_network._node_modality_suffix("protein:HGNC:1") == _formatting.node_modality_suffix("protein:HGNC:1")


def test_pruned_dead_symbols_stay_removed_and_paper_gate_facade_under_limit() -> None:
    assert not hasattr(compiler, "_drug_source_id")
    assert not hasattr(fetch_open_targets_slice, "_fetch_target_credible_sets")
    assert not hasattr(checker, "bounded_load")
    assert not hasattr(triage_intake, "_load_leak_matcher")
    assert not hasattr(term_proposals, "_FORBIDDEN_CATEGORIES")

    gate_lines = (REPO_ROOT / "scripts" / "ci_paper_gate.py").read_text(encoding="utf-8").splitlines()
    assert len(gate_lines) < 600
