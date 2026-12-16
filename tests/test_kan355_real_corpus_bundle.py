"""Unit and integration tests for KAN-355 real_corpus_site_bundle hardening."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from a4b import diseases as a4b_diseases
from a4b.registry import Registry
from conftest import (
    REAL_CORPUS_PINNED_DISEASES,
    REAL_CORPUS_PINNED_PAPERS,
    REPO_ROOT,
    _build_real_corpus_site_bundle,
    _select_real_corpus_diseases,
    _stage_real_corpus_papers,
    init_git_repo,
    run_git,
    write_paper_entry,
)

DROPPED_NONEXISTENT_PMCIDS = (
    "PMC12391620",
    "PMC12838133",
    "PMC13669819",
    "PMC13838634",
)


def _touch_paper(root: Path, rel: str) -> None:
    paper_dir = root / rel
    paper_dir.mkdir(parents=True, exist_ok=True)
    (paper_dir / "paper.yaml").write_text("schema_version: '0.2'\n", encoding="utf-8")


def test_pinned_real_corpus_papers_and_diseases_exist() -> None:
    assert len(REAL_CORPUS_PINNED_PAPERS) == 21
    assert len(set(REAL_CORPUS_PINNED_PAPERS)) == len(REAL_CORPUS_PINNED_PAPERS)
    for dropped in DROPPED_NONEXISTENT_PMCIDS:
        assert all(dropped not in rel for rel in REAL_CORPUS_PINNED_PAPERS)

    papers_root = REPO_ROOT / "papers"
    if not papers_root.is_dir():
        pytest.skip("real corpus papers/ not present")
    missing_papers = [rel for rel in REAL_CORPUS_PINNED_PAPERS if not (papers_root / rel / "paper.yaml").is_file()]
    assert not missing_papers, f"missing pinned papers: {missing_papers}"

    listed_curies = set(a4b_diseases.load_disease_curies(REPO_ROOT))
    missing_diseases = [c for c in REAL_CORPUS_PINNED_DISEASES if c not in listed_curies]
    assert not missing_diseases, f"missing pinned diseases: {missing_diseases}"


def test_stage_real_corpus_papers_is_o1_without_scanning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src_papers"
    dst = tmp_path / "dst_papers"
    _touch_paper(src, "PMC9000/PMC9000001")
    _touch_paper(src, "PMC9000/PMC9000002")
    _touch_paper(src, "PMC9000/PMC9000099")
    _touch_paper(src, "PMC9001/PMC9001001")

    orig_iterdir = Path.iterdir

    def guarded_iterdir(self: Path) -> Any:
        if self == src or src in self.parents:
            raise AssertionError(f"unexpected directory scan under {self}")
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", guarded_iterdir)
    staged = _stage_real_corpus_papers(
        src,
        dst,
        pinned_papers=("PMC9000/PMC9000001", "PMC9000/PMC9000002"),
    )
    assert staged == 2
    assert (dst / "PMC9000/PMC9000001/paper.yaml").is_file()
    assert (dst / "PMC9000/PMC9000002/paper.yaml").is_file()
    assert not (dst / "PMC9000/PMC9000099").exists()
    assert not (dst / "PMC9001").exists()


def test_stage_real_corpus_papers_fails_loudly_on_missing_or_invalid(tmp_path: Path) -> None:
    src = tmp_path / "src_papers"
    _touch_paper(src, "PMC9000/PMC9000001")
    _touch_paper(src, "PMC9000/PMC9000099")
    # Directory without paper.yaml must also fail loudly
    (src / "PMC9000/PMC9000003").mkdir(parents=True)

    with pytest.raises(RuntimeError, match=r"PMC9000/PMC9000002.*PMC9000/PMC9000003"):
        _stage_real_corpus_papers(
            src,
            tmp_path / "dst_missing",
            pinned_papers=("PMC9000/PMC9000001", "PMC9000/PMC9000002", "PMC9000/PMC9000003"),
        )
    assert not (tmp_path / "dst_missing").exists()

    with pytest.raises(ValueError, match="must not be empty"):
        _stage_real_corpus_papers(src, tmp_path / "dst_empty", pinned_papers=())

    with pytest.raises(ValueError, match="duplicates"):
        _stage_real_corpus_papers(
            src,
            tmp_path / "dst_dup",
            pinned_papers=("PMC9000/PMC9000001", "PMC9000/PMC9000001"),
        )


def test_select_real_corpus_diseases_fails_loudly_and_supports_full_corpus() -> None:
    folders = ["MONDO_0001734", "MONDO_0004975", "MONDO_0005005", "MONDO_0005105"]
    curies = ["MONDO:0001734", "MONDO:0004975", "MONDO:0005005", "MONDO:0005105"]

    selected = _select_real_corpus_diseases(
        folders,
        curies,
        pinned_diseases=("MONDO:0005005", "MONDO:0001734"),
    )
    assert selected == [("MONDO_0005005", "MONDO:0005005"), ("MONDO_0001734", "MONDO:0001734")]

    # Partial miss must fail loudly (not silently drop the missing pinned disease)
    with pytest.raises(RuntimeError, match="MONDO:0005575"):
        _select_real_corpus_diseases(
            folders,
            curies,
            pinned_diseases=("MONDO:0001734", "MONDO:0005575"),
        )

    # Complete miss must fail loudly (no [:4] silent fallback)
    with pytest.raises(RuntimeError, match="MONDO:9999999"):
        _select_real_corpus_diseases(
            folders,
            curies,
            pinned_diseases=("MONDO:9999999",),
        )

    with pytest.raises(ValueError, match="must not be empty"):
        _select_real_corpus_diseases(folders, curies, pinned_diseases=())

    with pytest.raises(ValueError, match="duplicates"):
        _select_real_corpus_diseases(
            folders,
            curies,
            pinned_diseases=("MONDO:0001734", "MONDO:0001734"),
        )

    assert _select_real_corpus_diseases(folders, curies, full_corpus=True) == list(zip(folders, curies))


def test_build_real_corpus_site_bundle_missing_papers_root_override_fails_loudly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_dir = tmp_path / "does_not_exist"
    monkeypatch.setenv("A4B_TEST_PAPERS_ROOT", str(missing_dir))
    dummy_reg: Any = None
    with pytest.raises(RuntimeError, match="A4B_TEST_PAPERS_ROOT does not exist"):
        _build_real_corpus_site_bundle(tmp_path / "out", dummy_reg)


@pytest.mark.slow
def test_build_real_corpus_site_bundle_full_corpus_exercises_skip_git_history_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_reg: Registry,
) -> None:
    if not (REPO_ROOT / "imports" / "open_targets_open_core").is_dir():
        pytest.skip("imports/open_targets_open_core/ not present")
    if not (REPO_ROOT / "registry" / "build" / "registry_v1.sqlite").is_file():
        pytest.skip("registry_v1.sqlite not present")

    repo = init_git_repo(tmp_path / "mini_corpus_repo")
    write_paper_entry(
        repo / "papers",
        "PMC9000001",
        disease_id="MONDO:0001734",
        disease_label="diabetic ketoacidosis",
        gene_id="ENSG00000141510",
        gene_label="TP53",
        doi="10.1000/fake-kan355",
    )
    run_git(repo, "add", "papers")
    run_git(repo, "commit", "-qm", "add synthetic paper")

    monkeypatch.setenv("A4B_TEST_PAPERS_ROOT", str(repo / "papers"))
    monkeypatch.setenv("A4B_TEST_FULL_CORPUS", "1")
    bundle = _build_real_corpus_site_bundle(tmp_path / "bundle_out", session_reg)

    assert bundle["full_corpus"] is True
    assert bundle["skip_git_history"] is False
    assert bundle["paper_count"] == 1
    assert bundle["papers_dir"] == repo / "papers"
    assert (bundle["site_dir"] / "index.html").is_file()
    assert (bundle["rel_dir"] / "a4b_map.sqlite").is_file()
    timings = bundle["timings_s"]
    assert set(timings) == {"stage_s", "views_s", "export_s", "build_s", "total_s"}
    assert all(isinstance(v, float) and v >= 0.0 for v in timings.values())


@pytest.mark.slow
def test_real_corpus_site_bundle_default_subset_and_timings(
    real_corpus_site_bundle: dict[str, Any],
) -> None:
    assert real_corpus_site_bundle["full_corpus"] is False
    assert real_corpus_site_bundle["skip_git_history"] is True
    assert real_corpus_site_bundle["paper_count"] == len(REAL_CORPUS_PINNED_PAPERS)
    timings = real_corpus_site_bundle["timings_s"]
    assert set(timings) == {"stage_s", "views_s", "export_s", "build_s", "total_s"}
    assert all(isinstance(v, float) and v >= 0.0 for v in timings.values())
