"""KAN-235: auto-selecting disease views from papers/ and multi-disease Open Targets refresh bundle."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import verify_ot_slice as vos  # noqa: E402
from a4b import cli, diseases  # noqa: E402


def _write_paper_entry(
    papers_root: Path,
    shard: str,
    pmcid: str,
    *,
    claims: list[dict[str, Any]] | None = None,
    models: list[dict[str, Any]] | None = None,
    contexts: list[dict[str, Any]] | None = None,
) -> Path:
    pdir = papers_root / shard / pmcid
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "paper.yaml").write_text(f'schema_version: "0.3"\npaper_id: {pmcid}\n', encoding="utf-8")
    (pdir / "claims.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.3", "paper_id": pmcid, "claims": claims or []}),
        encoding="utf-8",
    )
    (pdir / "experiments.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.3", "paper_id": pmcid, "models": models or [], "contexts": contexts or []}),
        encoding="utf-8",
    )
    return pdir


def _write_clean_views_dir(dest: Path, disease_curie: str, release: str = "26.03", n_edges: int = 1) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    edges = [
        {"subject": "ENSG00000165699", "object": disease_curie, "licence_layer": "open_core", "original_source": "eva"}
        for _ in range(n_edges)
    ]
    levels = [{"entity": "ENSG00000165699", "licence_layer": "open_core", "original_source": "eva"}]
    view_meta = {"layers": "open_core", "n_edges": len(edges), "n_levels": len(levels), "sources": "eva"}

    payloads = {
        "edges_open_core.json": json.dumps(edges, indent=1) + "\n",
        "levels_open_core.json": json.dumps(levels, indent=1) + "\n",
        "view_meta.json": json.dumps(view_meta, indent=1) + "\n",
    }
    sha_map: dict[str, str] = {}
    for fname, txt in payloads.items():
        fpath = dest / fname
        fpath.write_text(txt, encoding="utf-8")
        sha_map[fname] = hashlib.sha256(fpath.read_bytes()).hexdigest()

    manifest = {
        "format": vos.OPEN_CORE_VIEWS_FORMAT,
        "layer": "open_core",
        "license": vos.OPEN_CORE_VIEWS_LICENSE,
        "disease_id": disease_curie,
        "release": release,
        "n_edges": len(edges),
        "n_levels": len(levels),
        "sources": ["eva"],
        "files": list(vos.OPEN_CORE_VIEW_FILES),
        "sha256": sha_map,
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    return dest


def test_collect_claims_map_diseases_counts_distinct_papers_and_skips_reviews(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    # MONDO:0001734 appears in two places in PMC1001 and once in PMC1002 -> 2 distinct papers
    _write_paper_entry(
        papers,
        "PMC1000",
        "PMC1001",
        claims=[
            {
                "claim_id": "PMC1001.c01",
                "subject": {"kind": "gene", "label": "TSC1"},
                "object": {"kind": "disease", "id": "MONDO:0001734", "label": "TS"},
                "context": {"disease": {"kind": "disease", "id": "MONDO:0001734"}},
            },
            {
                "claim_id": "PMC1001.c02",
                "subject": {"kind": "disease", "id": "MONDO:0005015", "label": "diabetes"},
                "object": {"kind": "gene", "label": "INS"},
            },
        ],
    )
    _write_paper_entry(
        papers,
        "PMC1000",
        "PMC1002",
        models=[{"model_id": "m1", "models_disease": [{"disease": {"kind": "disease", "id": "MONDO:0001734"}}]}],
    )
    _write_paper_entry(
        papers,
        "PMC2000",
        "PMC2001",
        claims=[
            {
                "claim_id": "PMC2001.c01",
                "subject": {"kind": "disease", "id": "MONDO:0004975", "label": "AD"},
                "object": {"kind": "gene", "label": "APOE"},
            }
        ],
    )
    # Ignored subdirectories (reviews/reproductions) both outside and inside paper entries
    rev_top = papers / "reviews" / "PMC9999"
    rev_top.mkdir(parents=True)
    (rev_top / "paper.yaml").write_text('paper_id: FAKE_TOP\n', encoding="utf-8")
    (rev_top / "claims.yaml").write_text(
        yaml.safe_dump({"claims": [{"subject": {"kind": "disease", "id": "MONDO:0009998"}}]}),
        encoding="utf-8",
    )
    rev = papers / "PMC1000" / "PMC1001" / "reviews" / "extra"
    rev.mkdir(parents=True)
    (rev / "paper.yaml").write_text('paper_id: FAKE\n', encoding="utf-8")

    # Non-disease participants and non-MONDO CURIEs are ignored by the selector
    _write_paper_entry(
        papers,
        "PMC3000",
        "PMC3001",
        claims=[
            {
                "claim_id": "PMC3001.c01",
                "subject": {"kind": "gene", "id": "MONDO:0009997", "label": "bad_kind"},
                "object": {"kind": "disease", "id": "EFO:0000001", "label": "non_mondo"},
            }
        ],
    )

    counts = diseases.collect_claims_map_diseases(papers)
    assert counts == {
        "MONDO_0001734": ["PMC1001", "PMC1002"],
        "MONDO_0004975": ["PMC2001"],
        "MONDO_0005015": ["PMC1001"],
    }


def test_collect_claims_map_diseases_refuses_symlinks_and_bad_yaml(tmp_path: Path) -> None:
    papers = tmp_path / "papers"
    pdir = _write_paper_entry(papers, "PMC1000", "PMC1001")
    target = tmp_path / "outside.yaml"
    target.write_text("schema_version: '0.3'\n", encoding="utf-8")
    (pdir / "claims.yaml").unlink()
    (pdir / "claims.yaml").symlink_to(target)

    with pytest.raises(ValueError, match="symlink"):
        diseases.collect_claims_map_diseases(papers)


def test_select_target_diseases_thresholds_caps_and_write_roundtrip(tmp_path: Path) -> None:
    views = tmp_path / "imports" / "open_targets_open_core"
    views.mkdir(parents=True)
    (views / "MONDO_0001734").mkdir()
    (views / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")

    papers = tmp_path / "papers"
    # MONDO:0004975 in 3 papers, MONDO:0005015 in 2 papers, MONDO:0005180 in 2 papers, MONDO:0009999 in 1 paper
    for idx, pmc in enumerate(("PMC1", "PMC2", "PMC3"), 1):
        cls = [{"claim_id": f"{pmc}.c1", "subject": {"kind": "disease", "id": "MONDO:0004975"}}]
        if idx <= 2:
            cls.append({"claim_id": f"{pmc}.c2", "subject": {"kind": "disease", "id": "MONDO:0005015"}})
            cls.append({"claim_id": f"{pmc}.c3", "subject": {"kind": "disease", "id": "MONDO:0005180"}})
        if idx == 1:
            cls.append({"claim_id": f"{pmc}.c4", "subject": {"kind": "disease", "id": "MONDO:0009999"}})
        _write_paper_entry(papers, "PMC0000", pmc, claims=cls)

    res = diseases.select_target_diseases(tmp_path, min_papers=2, max_diseases=3, keep_existing=True)
    # Kept existing MONDO_0001734 + top 2 candidates (MONDO_0004975=3, tie break MONDO_0005015 < MONDO_0005180)
    assert res["selected"] == ["MONDO_0001734", "MONDO_0004975", "MONDO_0005015"]
    assert res["added"] == ["MONDO_0004975", "MONDO_0005015"]
    assert res["cut"] == ["MONDO_0005180"]

    # When cap has room, 1-paper disease still stays excluded by min_papers=2
    res_uncapped = diseases.select_target_diseases(tmp_path, min_papers=2, max_diseases=10, keep_existing=True)
    assert "MONDO_0009999" not in res_uncapped["selected"]
    assert res_uncapped["cut"] == []

    # Missing folder or unlisted folder refuses write without overwriting diseases.txt
    with pytest.raises(ValueError, match="no directory"):
        diseases.write_diseases_txt(tmp_path, res["selected"])

    (views / "MONDO_0004975").mkdir()
    (views / "MONDO_0005015").mkdir()
    (views / "MONDO_0005180").mkdir()
    with pytest.raises(ValueError, match="unlisted"):
        diseases.write_diseases_txt(tmp_path, res["selected"])
    assert (views / "diseases.txt").read_text(encoding="utf-8") == "MONDO_0001734\n"
    (views / "MONDO_0005180").rmdir()

    written = diseases.write_diseases_txt(tmp_path, res["selected"])
    assert diseases.load_disease_folders(tmp_path) == ["MONDO_0001734", "MONDO_0004975", "MONDO_0005015"]
    assert written.read_text(encoding="utf-8").startswith("# Generated by `a4b sync-diseases`")


def test_select_target_diseases_validates_inputs(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="min_papers"):
        diseases.select_target_diseases(tmp_path, min_papers=0)
    with pytest.raises(ValueError, match="max_diseases"):
        diseases.select_target_diseases(tmp_path, max_diseases=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="invalid disease CURIE"):
        diseases.curie_to_folder("MONDO_0001734")


def test_cli_sync_diseases_only_folders_json_and_write(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    views = tmp_path / "imports" / "open_targets_open_core"
    views.mkdir(parents=True)
    (views / "MONDO_0001734").mkdir()
    (views / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")

    papers = tmp_path / "papers"
    for pmc in ("PMC1", "PMC2"):
        _write_paper_entry(
            papers,
            "PMC0000",
            pmc,
            claims=[{"claim_id": f"{pmc}.c1", "subject": {"kind": "disease", "id": "MONDO:0004975"}}],
        )

    assert cli.main(["sync-diseases", "--root", str(tmp_path), "--only-folders"]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert out == ["MONDO_0001734", "MONDO_0004975"]

    (views / "MONDO_0004975").mkdir()
    assert cli.main(["sync-diseases", "--root", str(tmp_path), "--write", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["added"] == ["MONDO_0004975"]
    assert diseases.load_disease_folders(tmp_path) == ["MONDO_0001734", "MONDO_0004975"]


def test_verify_and_sync_open_core_bundle_roundtrip_and_security(tmp_path: Path) -> None:
    src_bundle = tmp_path / "src_bundle"
    src_bundle.mkdir()
    _write_clean_views_dir(src_bundle / "MONDO_0001734", "MONDO:0001734", release="26.03", n_edges=1)
    _write_clean_views_dir(src_bundle / "MONDO_0004975", "MONDO:0004975", release="26.03", n_edges=2)
    (src_bundle / "diseases.txt").write_text("MONDO_0001734\nMONDO_0004975\n", encoding="utf-8")

    summary = vos.verify_open_core_bundle(src_bundle)
    assert summary["diseases"] == ["MONDO_0001734", "MONDO_0004975"]
    assert summary["release"] == "26.03"

    dest_bundle = tmp_path / "dest_bundle"
    _write_clean_views_dir(dest_bundle / "MONDO_0001734", "MONDO:0001734", release="26.03", n_edges=1)
    (dest_bundle / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")

    gh_out = tmp_path / "github_output.txt"
    rc = vos.main(
        [
            str(dest_bundle),
            "--sync-bundle",
            str(src_bundle),
            "--github-output",
            str(gh_out),
            "--json",
        ]
    )
    assert rc == 0
    gh_txt = gh_out.read_text(encoding="utf-8")
    assert "changed=true\n" in gh_txt
    assert "diseases=MONDO_0001734,MONDO_0004975\n" in gh_txt
    assert "added=MONDO_0004975\n" in gh_txt

    # Idempotent re-sync reports changed=false
    sync_again = vos.sync_open_core_bundle(src_bundle, dest_bundle)
    assert sync_again["changed"] is False
    assert sync_again["added_diseases"] == []

    # Failure: hash mismatch in one bundle folder
    tampered = tmp_path / "tampered"
    shutil.copytree(src_bundle, tampered)
    (tampered / "MONDO_0004975" / "edges_open_core.json").write_text("[]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        vos.verify_open_core_bundle(tampered)

    # Failure: extra unlisted folder in bundle
    extra = tmp_path / "extra"
    shutil.copytree(src_bundle, extra)
    _write_clean_views_dir(extra / "MONDO_0005015", "MONDO:0005015")
    with pytest.raises(ValueError, match="unexpected disease folder"):
        vos.verify_open_core_bundle(extra)

    # Failure: symlinked disease dir inside bundle
    sym = tmp_path / "symlink_bundle"
    sym.mkdir()
    shutil.copy2(src_bundle / "diseases.txt", sym / "diseases.txt")
    shutil.copytree(src_bundle / "MONDO_0001734", sym / "MONDO_0001734")
    (sym / "MONDO_0004975").symlink_to(src_bundle / "MONDO_0004975")
    with pytest.raises(ValueError, match="symlink"):
        vos.verify_open_core_bundle(sym)

    # Failure: sync refuses dropping an existing destination disease folder
    shrink_src = tmp_path / "shrink_src"
    shrink_src.mkdir()
    _write_clean_views_dir(shrink_src / "MONDO_0001734", "MONDO:0001734")
    (shrink_src / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")
    with pytest.raises(ValueError, match="absent from bundle"):
        vos.sync_open_core_bundle(shrink_src, dest_bundle)


def test_parse_diseases_txt_bytes_rejects_unsorted_and_duplicate() -> None:
    assert vos.parse_diseases_txt_bytes(b"# note\nMONDO_0001734\nMONDO_0004975\n") == [
        "MONDO_0001734",
        "MONDO_0004975",
    ]
    for bad in (b"", b"MONDO_0004975\nMONDO_0001734\n", b"MONDO_0001734\nMONDO_0001734\n", b"bad_id\n"):
        with pytest.raises(ValueError):
            vos.parse_diseases_txt_bytes(bad)


def test_verify_ot_slice_isolated_stdlib_verify_bundle(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _write_clean_views_dir(bundle / "MONDO_0001734", "MONDO:0001734")
    (bundle / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-I", str(REPO_ROOT / "scripts" / "verify_ot_slice.py"), str(bundle), "--verify-bundle"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "1 disease(s)" in proc.stdout


def test_disease_state_counts_and_mondo_only_selector(tmp_path: Path) -> None:
    """Q4 & Q6: contexts[].disease_state (dict and string) counts; non-MONDO IDs and symlinked dirs refused/skipped."""
    views = tmp_path / "imports" / "open_targets_open_core"
    views.mkdir(parents=True)
    (views / "MONDO_0001734").mkdir()
    (views / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")

    papers = tmp_path / "papers"
    _write_paper_entry(
        papers,
        "PMC0000",
        "PMC1",
        contexts=[{"context_id": "c1", "disease_state": {"kind": "disease", "id": "MONDO:0005575"}}],
    )
    _write_paper_entry(
        papers,
        "PMC0000",
        "PMC2",
        contexts=[
            {"context_id": "c1", "disease_state": "MONDO:0005575"},
            {"context_id": "c2", "disease_state": "healthy"},
            {"context_id": "c3", "disease_state": "EFO:0000001"},
        ],
    )
    for pmc in ("PMC3", "PMC4"):
        _write_paper_entry(
            papers,
            "PMC0000",
            pmc,
            contexts=[{"context_id": "c1", "disease_state": {"kind": "disease", "id": "EFO:0000001"}}],
        )

    res = diseases.select_target_diseases(tmp_path, min_papers=2, max_diseases=25)
    assert res["selected"] == ["MONDO_0001734", "MONDO_0005575"]
    assert "EFO_0000001" not in res["paper_counts"]

    with pytest.raises(ValueError, match="invalid disease CURIE"):
        diseases.curie_to_folder("EFO:0000001")
    with pytest.raises(ValueError, match="invalid disease folder ID"):
        diseases.render_diseases_txt(["EFO_0000001"])

    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (papers / "PMC0000" / "linked_paper").symlink_to(outside)
    with pytest.raises(ValueError, match="symlinked directory"):
        diseases.collect_claims_map_diseases(papers)


def test_cli_sync_diseases_logs_cut_candidates_to_stderr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """F6: candidates cut by --max-diseases are counted and named on stderr while stdout stays pure."""
    views = tmp_path / "imports" / "open_targets_open_core"
    views.mkdir(parents=True)
    (views / "MONDO_0001734").mkdir()
    (views / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")

    papers = tmp_path / "papers"
    for pmc in ("PMC1", "PMC2"):
        _write_paper_entry(
            papers,
            "PMC0000",
            pmc,
            claims=[
                {"claim_id": f"{pmc}.c1", "subject": {"kind": "disease", "id": "MONDO:0004975"}},
                {"claim_id": f"{pmc}.c2", "subject": {"kind": "disease", "id": "MONDO:0005015"}},
            ],
        )

    assert cli.main(["sync-diseases", "--root", str(tmp_path), "--max-diseases", "2", "--only-folders"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip().splitlines() == ["MONDO_0001734", "MONDO_0004975"]
    assert "1 qualifying candidate(s) cut by --max-diseases=2" in captured.err
    assert "MONDO_0005015" in captured.err

    assert cli.main(["sync-diseases", "--root", str(tmp_path), "--max-diseases", "2", "--json"]) == 0
    captured_json = capsys.readouterr()
    payload = json.loads(captured_json.out)
    assert payload["cut"] == ["MONDO_0005015"]
    assert "MONDO_0005015" in captured_json.err


def test_bundle_verifier_enforces_byte_caps_mondo_only_updates_and_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q5, Q6, and bundle verifier invariants: byte caps, MONDO-only, updates vs adds, mixed release, stray files."""
    # 1. Per-file byte cap (MAX_VIEW_FILE_BYTES)
    single_bundle = tmp_path / "single_bundle"
    single_bundle.mkdir()
    _write_clean_views_dir(single_bundle / "MONDO_0001734", "MONDO:0001734", release="26.03", n_edges=4)
    (single_bundle / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")
    monkeypatch.setattr(vos, "MAX_VIEW_FILE_BYTES", 200)
    with pytest.raises(ValueError, match="exceeding limit"):
        vos.verify_ot_slice(single_bundle / "MONDO_0001734", disease_id="MONDO_0001734", mode="views")
    with pytest.raises(ValueError, match="exceeding limit"):
        vos.verify_open_core_bundle(single_bundle)
    monkeypatch.undo()

    # 2. Bundle total byte cap (MAX_BUNDLE_TOTAL_BYTES)
    multi_bundle = tmp_path / "multi_bundle"
    multi_bundle.mkdir()
    _write_clean_views_dir(multi_bundle / "MONDO_0001734", "MONDO:0001734", release="26.03", n_edges=4)
    _write_clean_views_dir(multi_bundle / "MONDO_0004975", "MONDO:0004975", release="26.03", n_edges=4)
    (multi_bundle / "diseases.txt").write_text("MONDO_0001734\nMONDO_0004975\n", encoding="utf-8")
    one_view_bytes = vos.verify_ot_slice(multi_bundle / "MONDO_0001734", disease_id="MONDO_0001734", mode="views")[
        "total_bytes"
    ]
    monkeypatch.setattr(vos, "MAX_BUNDLE_TOTAL_BYTES", one_view_bytes + 10)
    with pytest.raises(ValueError, match="MAX_BUNDLE_TOTAL_BYTES"):
        vos.verify_open_core_bundle(multi_bundle)
    with pytest.raises(ValueError, match="MAX_BUNDLE_TOTAL_BYTES"):
        vos.sync_open_core_bundle(multi_bundle, tmp_path / "dest_capped")
    monkeypatch.undo()

    # 3. MONDO-only in parse_diseases_txt_bytes, verify_ot_slice, and verify_open_core_bundle
    with pytest.raises(ValueError, match="invalid disease ID"):
        vos.parse_diseases_txt_bytes(b"EFO_0000001\n")
    non_mondo_bundle = tmp_path / "non_mondo"
    non_mondo_bundle.mkdir()
    _write_clean_views_dir(non_mondo_bundle / "EFO_0000001", "EFO:0000001", release="26.03")
    (non_mondo_bundle / "diseases.txt").write_text("EFO_0000001\n", encoding="utf-8")
    with pytest.raises(ValueError):
        vos.verify_open_core_bundle(non_mondo_bundle)
    with pytest.raises(ValueError, match="disease_id"):
        vos.verify_ot_slice(non_mondo_bundle / "EFO_0000001", mode="views")

    # 4. Mixed releases refused
    mixed = tmp_path / "mixed"
    mixed.mkdir()
    _write_clean_views_dir(mixed / "MONDO_0001734", "MONDO:0001734", release="26.03")
    _write_clean_views_dir(mixed / "MONDO_0004975", "MONDO:0004975", release="26.06")
    (mixed / "diseases.txt").write_text("MONDO_0001734\nMONDO_0004975\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mixes multiple Open Targets releases"):
        vos.verify_open_core_bundle(mixed)

    # 5. V17 & V18: updated_diseases vs added_diseases, and list-only change reports changed=True
    dest = tmp_path / "dest_sync"
    src_init = tmp_path / "src_init"
    src_init.mkdir()
    _write_clean_views_dir(src_init / "MONDO_0001734", "MONDO:0001734", release="26.03", n_edges=1)
    (src_init / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")
    res_init = vos.sync_open_core_bundle(src_init, dest)
    assert res_init["added_diseases"] == ["MONDO_0001734"]
    assert res_init["updated_diseases"] == []

    src_upd = tmp_path / "src_upd"
    src_upd.mkdir()
    _write_clean_views_dir(src_upd / "MONDO_0001734", "MONDO:0001734", release="26.06", n_edges=1)
    (src_upd / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")
    res_upd = vos.sync_open_core_bundle(src_upd, dest)
    assert res_upd["changed"] is True
    assert res_upd["added_diseases"] == []
    assert res_upd["updated_diseases"] == ["MONDO_0001734"]

    (dest / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")
    res_list_only = vos.sync_open_core_bundle(src_upd, dest)
    assert res_list_only["changed"] is True
    assert res_list_only["added_diseases"] == []
    assert res_list_only["updated_diseases"] == []
    assert (dest / "diseases.txt").read_text(encoding="utf-8").startswith("# Generated by `a4b sync-diseases`")
