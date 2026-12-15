"""KAN-311: modality wrangling skills, datasets.txt build & JOIN.md pointer, and second-agent sample-sheet audits."""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import a4b  # noqa: E402
from a4b import check_paper, cli, playbooks  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.sample_sheet_audit import (  # noqa: E402
    AUDIT_CHECK_FIELDS,
    SampleSheetAuditError,
    SelfAuditError,
    check_sample_sheet_audit,
    compute_samples_sha256,
    count_sample_sheet_audits_by_login,
    validate_paper_sample_sheet_audits,
    validate_sample_sheet_audit,
)
from a4b.site import export_site_data  # noqa: E402
import ci_paper_gate as gate  # noqa: E402
from conftest import init_git_repo, run_git  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, stage_synth_kan129_papers  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")

WRANGLE_SKILLS: dict[str, tuple[str, ...]] = {
    "a4b-wrangle-bulk-rnaseq": ("raw_counts", "tpm", "samples.tsv", "sdk.map_features", "a4b model-dataset"),
    "a4b-wrangle-scrna-pseudobulk": ("pseudobulk", "unit_of_replication", "donor", "sex", "a4b model-dataset"),
    "a4b-wrangle-proteomics": ("log2_intensity", "NaN", "LFQ", "TMT", "samples.tsv", "a4b model-dataset"),
    "a4b-wrangle-survival": ("time_to_event", "event", "censor", "samples.tsv", "a4b model-dataset"),
}


def _make_paper_folder(
    root: Path,
    *,
    pmcid: str = "PMC10724693",
    paper_contributor: str = "alice-curator",
    dataset_id: str = "GSE229549",
    experiments_datasets: list[str] | None = None,
) -> tuple[Path, Path]:
    shard = pmcid[:7]
    pdir = root / "papers" / shard / pmcid
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "paper.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "paper_id": pmcid,
                "pmcid": pmcid,
                "provenance": {"contributor": paper_contributor, "agent": "test-cli", "model": "test-model"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    ds_list = [dataset_id] if experiments_datasets is None else experiments_datasets
    exps = [
        {
            "experiment_id": f"{pmcid}.e{i + 1:02d}",
            "accession_or_file": ds,
            "datasets": [{"dataset_id": ds}],
        }
        for i, ds in enumerate(ds_list)
    ]
    (pdir / "experiments.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.4", "experiments": exps}, sort_keys=False),
        encoding="utf-8",
    )
    (pdir / "claims.yaml").write_text("schema_version: '0.4'\nclaims: []\n", encoding="utf-8")

    ds_dir = root / "datasets" / dataset_id
    ds_dir.mkdir(parents=True, exist_ok=True)
    samples_path = ds_dir / "samples.tsv"
    samples_path.write_text(
        "sample_id\treplicate_unit_id\tgenotype\tsex\tbatch\n"
        "S1\tD1\tcase\tfemale\tB1\n"
        "S2\tD2\tctrl\tmale\tB1\n",
        encoding="utf-8",
    )
    return pdir, samples_path


def _audit_payload(
    *,
    pmcid: str = "PMC10724693",
    dataset_id: str = "GSE229549",
    samples_sha256: str,
    contributor: str = "bob-auditor",
    contributor_id: int | None = 42002,
    verdict: str = "pass",
    discrepancies: list[dict[str, Any]] | None = None,
    checks_override: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    checks = {
        field: {"status": "pass", "n_checked": 2}
        for field in AUDIT_CHECK_FIELDS
    }
    if checks_override:
        checks.update(checks_override)
    prov: dict[str, Any] = {
        "contributor": contributor,
        "agent": "a4b-cli",
        "model": "test-model",
        "audited_at": "2026-12-12",
    }
    if contributor_id is not None:
        prov["contributor_id"] = contributor_id
    return {
        "schema_version": "sample-sheet-audit-0.1",
        "paper_id": pmcid,
        "dataset_id": dataset_id,
        "samples_sha256": samples_sha256,
        "provenance": prov,
        "checks": checks,
        "verdict": verdict,
        "discrepancies": [] if discrepancies is None else discrepancies,
    }


def _write_audit(pdir: Path, payload: dict[str, Any], filename: str | None = None) -> Path:
    adir = pdir / "sample_sheet_audits"
    adir.mkdir(parents=True, exist_ok=True)
    stem = payload["provenance"]["contributor"].lower()
    out = adir / (filename or f"{stem}.yaml")
    out.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return out


def test_modality_wrangling_skills_frontmatter_and_scope() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project_version = pyproject["project"]["version"]
    assert project_version == a4b.__version__

    for skill_name, required_tokens in WRANGLE_SKILLS.items():
        skill_dir = REPO_ROOT / ".agents" / "skills" / skill_name
        skill_md = skill_dir / "SKILL.md"
        assert skill_md.is_file(), f"missing skill {skill_md}"
        meta = playbooks.parse_skill_frontmatter(skill_md)
        assert meta["name"] == skill_name
        assert meta["licence"] == "MIT"
        assert meta["min_sdk_version"] == project_version
        assert len(meta["description"]) >= 20

        body = skill_md.read_text(encoding="utf-8")
        for token in required_tokens:
            assert token in body, f"{skill_name} missing token {token!r}"
        assert "deterministic" in body and "comparable" in body


def test_datasets_md_join_pointer_and_web_build_datasets_txt(
    tmp_path: Path, views_dir: Path, synth_reg: Registry,
) -> None:
    join_text = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    join_bytes = len(join_text.encode("utf-8"))
    assert join_bytes < 25_000, f"docs/JOIN.md exceeded 25000 bytes: {join_bytes}"
    assert "https://agents4bio.com/datasets.txt" in join_text
    assert "docs/DATASETS.md" in join_text

    datasets_md = REPO_ROOT / "docs" / "DATASETS.md"
    assert datasets_md.is_file()
    ds_text = datasets_md.read_text(encoding="utf-8")
    for skill_name in WRANGLE_SKILLS:
        assert skill_name in ds_text
    assert "sample_sheet_audits" in ds_text
    assert "a4b model-dataset" in ds_text

    papers_root = tmp_path / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"
    stage_synth_kan129_papers(tmp_path, licence="CC-BY-4.0")
    export_site_data([SYNTH_DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=synth_reg)
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, site_url="https://agents4bio.com")

    built_datasets_txt = site_dir / "datasets.txt"
    assert built_datasets_txt.is_file()
    assert built_datasets_txt.read_text(encoding="utf-8") == ds_text
    assert "datasets.txt" not in (site_dir / "sitemap.xml").read_text(encoding="utf-8")

    with pytest.raises(FileNotFoundError, match="DATASETS.md"):
        web_build._read_datasets_txt_from_docs(tmp_path / "missing_root")


def test_sample_sheet_audit_valid_cli_and_check_paper_accepts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    pdir, samples_path = _make_paper_folder(tmp_path)
    sha = compute_samples_sha256(samples_path)
    audit_path = _write_audit(pdir, _audit_payload(samples_sha256=sha))

    validated = validate_sample_sheet_audit(pdir, audit_path, samples_path=samples_path)
    assert validated["verdict"] == "pass"
    assert validated["samples_sha256"] == sha
    assert check_sample_sheet_audit(pdir, audit_path) == []
    assert validate_paper_sample_sheet_audits(pdir) == []
    assert check_paper._extra_entries(pdir) == []
    problems, layout_mismatch = check_paper._v02_preflight(pdir, yaml.safe_load((pdir / "paper.yaml").read_text()))
    assert problems == [] and layout_mismatch is False

    rc = cli.main(["check-sample-sheet-audit", str(audit_path), "--samples", str(samples_path), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"result": "passed", "errors": []}


def test_sample_sheet_audit_rejects_self_audit_across_sources(tmp_path: Path) -> None:
    pdir, samples_path = _make_paper_folder(tmp_path, paper_contributor="Alice-Curator")
    sha = compute_samples_sha256(samples_path)

    # 1. Self-audit against paper.yaml provenance.contributor (case-insensitive)
    self_path = _write_audit(
        pdir,
        _audit_payload(samples_sha256=sha, contributor="alice-curator", contributor_id=101),
    )
    with pytest.raises(SelfAuditError, match="self-audit refused"):
        validate_sample_sheet_audit(pdir, self_path)

    # 2. Self-audit against data.yaml provenance.contributor_id (sockpuppet login)
    (pdir / "data.yaml").write_text(
        yaml.safe_dump(
            {
                "data_schema_version": "0.1",
                "paper_id": "PMC10724693",
                "provenance": {"contributor": "carol-data", "contributor_id": 77777},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    sock_path = _write_audit(
        pdir,
        _audit_payload(samples_sha256=sha, contributor="dave-sockpuppet", contributor_id=77777),
    )
    with pytest.raises(SelfAuditError, match="contributor_id 77777"):
        validate_sample_sheet_audit(pdir, sock_path)

    # 3. Self-audit against git commit history of samples.tsv / manifest.yaml and explicit dataset_author / dataset_author_id
    init_git_repo(tmp_path)
    (samples_path.parent / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "dataset_id": "GSE229549",
                "sources": [
                    {
                        "local_name": "samples.tsv",
                        "kind": "contributor_sample_sheet",
                        "sha256": sha,
                        "bytes": samples_path.stat().st_size,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    run_git(tmp_path, "add", "datasets/GSE229549/manifest.yaml")
    run_git(
        tmp_path,
        "-c", "user.name=Maria Manifest",
        "-c", "user.email=202+maria-manifest@users.noreply.github.com",
        "commit", "-q", "-m", "add manifest",
    )
    run_git(tmp_path, "add", "datasets/GSE229549/samples.tsv")
    run_git(
        tmp_path,
        "-c", "user.name=Dana Wrangler",
        "-c", "user.email=303+dana-wrangler@users.noreply.github.com",
        "commit", "-q", "-m", "add samples",
    )
    wrangler_self = _write_audit(
        pdir,
        _audit_payload(samples_sha256=sha, contributor="dana-wrangler", contributor_id=99999),
    )
    with pytest.raises(SelfAuditError, match="self-audit refused"):
        validate_sample_sheet_audit(pdir, wrangler_self)
    wrangler_sock = _write_audit(
        pdir,
        _audit_payload(samples_sha256=sha, contributor="dana-sock", contributor_id=303),
    )
    with pytest.raises(SelfAuditError, match="contributor_id 303"):
        validate_sample_sheet_audit(pdir, wrangler_sock)
    manifest_self = _write_audit(
        pdir,
        _audit_payload(samples_sha256=sha, contributor="maria-sock", contributor_id=202),
    )
    with pytest.raises(SelfAuditError, match="contributor_id 202"):
        validate_sample_sheet_audit(pdir, manifest_self)

    clean = _write_audit(
        pdir,
        _audit_payload(samples_sha256=sha, contributor="erin-auditor", contributor_id=55555),
    )
    with pytest.raises(SelfAuditError, match="self-audit refused"):
        validate_sample_sheet_audit(pdir, clean, dataset_author="erin-auditor")
    with pytest.raises(SelfAuditError, match="self-audit refused"):
        validate_sample_sheet_audit(pdir, clean, dataset_author_id=55555)
    assert cli.main(["check-sample-sheet-audit", str(clean), "--dataset-author-id", "55555"]) == 1


def test_sample_sheet_audit_fails_loudly_on_hash_mismatch_and_fail_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    pdir, samples_path = _make_paper_folder(tmp_path)
    sha = compute_samples_sha256(samples_path)
    wrong_sha = hashlib.sha256(b"tampered").hexdigest()

    bad_hash_path = _write_audit(pdir, _audit_payload(samples_sha256=wrong_sha))
    with pytest.raises(SampleSheetAuditError, match="samples_sha256 mismatch"):
        validate_sample_sheet_audit(pdir, bad_hash_path, samples_path=samples_path)
    assert cli.main(["check-sample-sheet-audit", str(bad_hash_path), "--json"]) == 1
    cli_err = json.loads(capsys.readouterr().out)
    assert cli_err["result"] == "refused"
    assert any("samples_sha256 mismatch" in e for e in cli_err["errors"])

    # Manifest pinned contributor_sample_sheet sha256 mismatch also fails loudly
    (samples_path.parent / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "sources": [
                    {
                        "kind": "contributor_sample_sheet",
                        "local_name": "samples.tsv",
                        "sha256": wrong_sha,
                        "bytes": samples_path.stat().st_size,
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    good_hash_path = _write_audit(pdir, _audit_payload(samples_sha256=sha))
    with pytest.raises(SampleSheetAuditError, match="manifest.yaml pinned sha256"):
        validate_sample_sheet_audit(pdir, good_hash_path)

    # verdict: fail with discrepancies fails loudly by default, passes structural check with require_pass=False
    (samples_path.parent / "manifest.yaml").unlink()
    fail_payload = _audit_payload(
        samples_sha256=sha,
        verdict="fail",
        checks_override={"sex_concordance": {"status": "fail", "n_checked": 2, "note": "S1 swapped sex"}},
        discrepancies=[
            {
                "field": "sex_concordance",
                "sample_id": "S1",
                "expected": "male",
                "observed": "female",
                "note": "Paper Table S1 lists donor D1 as male.",
            }
        ],
    )
    fail_path = _write_audit(pdir, fail_payload)
    with pytest.raises(SampleSheetAuditError, match="sample-sheet audit failed"):
        validate_sample_sheet_audit(pdir, fail_path)
    assert cli.main(["check-sample-sheet-audit", str(fail_path)]) == 1
    assert "RESULT: refused" in capsys.readouterr().out

    assert cli.main(["check-sample-sheet-audit", str(fail_path), "--allow-fail-verdict"]) == 0
    assert "RESULT: passed" in capsys.readouterr().out

    # verdict: fail with empty discrepancies is rejected even with require_pass=False
    empty_disc = _audit_payload(samples_sha256=sha, verdict="fail", discrepancies=[])
    empty_disc_path = _write_audit(pdir, empty_disc, filename="bob-auditor.yaml")
    with pytest.raises(SampleSheetAuditError):
        validate_sample_sheet_audit(pdir, empty_disc_path, require_pass=False)

    # verdict: pass with status: fail in checks is rejected
    contradictory = _audit_payload(
        samples_sha256=sha,
        verdict="pass",
        checks_override={"arm_assignment": {"status": "fail", "note": "wrong arm"}},
    )
    contra_path = _write_audit(pdir, contradictory)
    with pytest.raises(SampleSheetAuditError, match="status 'fail'"):
        validate_sample_sheet_audit(pdir, contra_path)


def test_sample_sheet_audit_security_guards_and_login_tally(tmp_path: Path) -> None:
    pdir1, samples1 = _make_paper_folder(tmp_path, pmcid="PMC1000001", dataset_id="GSE1001")
    pdir2, samples2 = _make_paper_folder(tmp_path, pmcid="PMC1000002", dataset_id="GSE1002")
    sha1 = compute_samples_sha256(samples1)
    sha2 = compute_samples_sha256(samples2)

    _write_audit(pdir1, _audit_payload(pmcid="PMC1000001", dataset_id="GSE1001", samples_sha256=sha1, contributor="Bob-Auditor", contributor_id=11))
    _write_audit(pdir2, _audit_payload(pmcid="PMC1000002", dataset_id="GSE1002", samples_sha256=sha2, contributor="bob-auditor", contributor_id=11))
    _write_audit(pdir2, _audit_payload(pmcid="PMC1000002", dataset_id="GSE1002", samples_sha256=sha2, contributor="carol-auditor", contributor_id=22))

    # Subset of dirs only counts dirs in the set; preserves first-seen spelling
    only_p2 = count_sample_sheet_audits_by_login(tmp_path / "papers", {pdir2.resolve()})
    assert only_p2 == {"bob-auditor": ("bob-auditor", 1), "carol-auditor": ("carol-auditor", 1)}

    both = count_sample_sheet_audits_by_login(tmp_path / "papers", {pdir1.resolve(), pdir2.resolve()})
    assert both == {"bob-auditor": ("Bob-Auditor", 2), "carol-auditor": ("carol-auditor", 1)}

    # Bad filename, symlink, or check_paper invalid dir fails loudly
    bad_file = _write_audit(pdir1, _audit_payload(pmcid="PMC1000001", dataset_id="GSE1001", samples_sha256=sha1, contributor="dave-auditor", contributor_id=33), filename="Dave.yaml")
    assert any("lowercase" in p for p in check_paper._extra_entries(pdir1))
    with pytest.raises(SampleSheetAuditError):
        count_sample_sheet_audits_by_login(tmp_path / "papers", {pdir1.resolve()})
    bad_file.unlink()

    sym_path = pdir1 / "sample_sheet_audits" / "eve-auditor.yaml"
    sym_path.symlink_to(samples1)
    with pytest.raises(SampleSheetAuditError, match="symbolic link"):
        count_sample_sheet_audits_by_login(tmp_path / "papers", {pdir1.resolve()})


def test_paper_gate_classifies_and_accepts_sample_sheet_audit(tmp_path: Path) -> None:
    pdir, samples_path = _make_paper_folder(tmp_path)
    sha = compute_samples_sha256(samples_path)
    rel = "papers/PMC1072/PMC10724693/sample_sheet_audits/bob-auditor.yaml"

    cls = gate.classify_pr_files([{"filename": rel, "status": "added"}], 1, tmp_path)
    assert cls.kind == "sample_sheet_audit_add"
    assert cls.pmcid == "PMC10724693"
    assert gate._validate_rel_in_folder("sample_sheet_audits/bob-auditor.yaml") == gate.MAX_SAMPLE_SHEET_AUDIT_YAML_BYTES

    # Rejects modified/removed status on append-only audit files
    cls_mod = gate.classify_pr_files([{"filename": rel, "status": "modified"}], 1, tmp_path)
    assert cls_mod.kind == "flag"

    # Soft limits + _sample_sheet_audit_content_problems succeed cleanly
    payload = _audit_payload(samples_sha256=sha, contributor="bob-auditor", contributor_id=42002)
    raw_blobs = {
        "paper.yaml": (pdir / "paper.yaml").read_bytes(),
        "experiments.yaml": (pdir / "experiments.yaml").read_bytes(),
        "claims.yaml": (pdir / "claims.yaml").read_bytes(),
        "sample_sheet_audits/bob-auditor.yaml": yaml.safe_dump(payload, sort_keys=False).encode("utf-8"),
    }
    assert gate.check_soft_limits(raw_blobs, {"sample_sheet_audits": {"sample_sheet_audits/bob-auditor.yaml": payload}}, classification=cls) == []
    probs, flags = gate._sample_sheet_audit_content_problems(cls, raw_blobs, tmp_path, "bob-auditor", 42002)
    assert probs == [] and flags == []


class _FakeSSAGateAPI:
    def __init__(
        self,
        repo_dir: Path,
        pr_data: dict[str, Any],
        files: list[dict[str, Any]],
        commit_files: list[dict[str, Any]],
        *,
        paper_commit_sha: str | None = None,
        paper_author: tuple[str, int] = ("alice-curator", 101),
    ) -> None:
        self.repo = "Harlan144/Agents4Bio"
        self.repo_dir = repo_dir
        self.pr_data = pr_data
        self.files = files
        self.commit_files = commit_files
        self.paper_commit_sha = paper_commit_sha
        self.paper_author = paper_author
        self.merged_calls: list[dict[str, Any]] = []

    def set_paper_context(self, _paper_id: str | None) -> None:
        pass

    def get_pr(self, _pr_number: int) -> dict[str, Any]:
        return self.pr_data

    def list_pr_files(self, _pr_number: int, max_files: int = 3000) -> list[dict[str, Any]]:
        return self.files

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        if self.paper_commit_sha and commit_sha == self.paper_commit_sha:
            login, uid = self.paper_author
            return [
                {
                    "number": 1,
                    "merged_at": "2026-12-01T00:00:00Z",
                    "merge_commit_sha": commit_sha,
                    "user": {"login": login, "id": uid},
                }
            ]
        return []

    def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        self.merged_calls.append({"pr_number": pr_number, "sha": sha, "title": title, "message": message})
        return {"merged": True, "sha": run_git(self.repo_dir, "rev-parse", "HEAD")}

    def get_commit(self, _sha: str) -> dict[str, Any]:
        return {"files": self.commit_files, "parents": [{"sha": run_git(self.repo_dir, "rev-parse", "HEAD")}]}

    def dispatch_pages(self, _ref: str = "main") -> None:
        pass

    def dispatch_trusted_verifications(self, _ref: str = "main", _inputs: dict[str, Any] | None = None) -> None:
        pass


def test_sample_sheet_audit_rejects_duplicate_yaml_keys_and_missing_samples_tsv(tmp_path: Path) -> None:
    pdir, samples_path = _make_paper_folder(tmp_path)
    sha = compute_samples_sha256(samples_path)

    dup_yaml = pdir / "sample_sheet_audits" / "bob-auditor.yaml"
    dup_yaml.parent.mkdir(parents=True, exist_ok=True)
    dup_yaml.write_text(
        f'schema_version: "sample-sheet-audit-0.1"\n'
        f'paper_id: "PMC10724693"\n'
        f'dataset_id: "GSE229549"\n'
        f'samples_sha256: "{sha}"\n'
        f'provenance:\n'
        f'  contributor: "alice-curator"\n'
        f'  contributor: "bob-auditor"\n'
        f'  contributor_id: 42002\n'
        f'  agent: "a4b-cli"\n'
        f'  model: "test-model"\n'
        f'  audited_at: "2026-12-12"\n'
        f'checks:\n'
        f'  arm_assignment: {{status: pass, n_checked: 2}}\n'
        f'  replicate_unit: {{status: pass, n_checked: 2}}\n'
        f'  donor_grouping: {{status: pass, n_checked: 2}}\n'
        f'  covariates: {{status: pass, n_checked: 2}}\n'
        f'  sex_concordance: {{status: pass, n_checked: 2}}\n'
        f'verdict: "fail"\n'
        f'verdict: "pass"\n'
        f'discrepancies: []\n',
        encoding="utf-8",
    )
    with pytest.raises(SampleSheetAuditError, match="duplicate key"):
        validate_sample_sheet_audit(pdir, dup_yaml)

    # Even with explicit --samples matching an external file, mismatched on-disk samples.tsv fails loudly
    ext_samples = tmp_path / "ext_samples.tsv"
    ext_samples.write_text("sample_id\nS999\n", encoding="utf-8")
    ext_sha = compute_samples_sha256(ext_samples)
    clean_ext = _write_audit(pdir, _audit_payload(samples_sha256=ext_sha))
    with pytest.raises(SampleSheetAuditError, match="samples_sha256 mismatch"):
        validate_sample_sheet_audit(pdir, clean_ext, samples_path=ext_samples)

    # Implicit datasets_root=None must still fail loudly when datasets/<id>/ exists without samples.tsv
    samples_path.unlink()
    clean_missing = _write_audit(pdir, _audit_payload(samples_sha256=sha))
    with pytest.raises(SampleSheetAuditError, match="sample sheet not found"):
        validate_sample_sheet_audit(pdir, clean_missing)


def test_read_datasets_txt_from_docs_refuses_symlinks_and_escape(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET", encoding="utf-8")

    r_file_sym = tmp_path / "repo_file_sym"
    (r_file_sym / "docs").mkdir(parents=True)
    (r_file_sym / "docs" / "DATASETS.md").symlink_to(secret)
    with pytest.raises(ValueError, match="symlink"):
        web_build._read_datasets_txt_from_docs(r_file_sym)

    outside_docs = tmp_path / "outside_docs"
    outside_docs.mkdir()
    (outside_docs / "DATASETS.md").write_text("OUTSIDE", encoding="utf-8")
    r_dir_sym = tmp_path / "repo_dir_sym"
    r_dir_sym.mkdir()
    (r_dir_sym / "docs").symlink_to(outside_docs)
    with pytest.raises(ValueError, match="symlink"):
        web_build._read_datasets_txt_from_docs(r_dir_sym)


def test_paper_gate_check_single_ssa_definition_and_stdlib_xcheck(tmp_path: Path) -> None:
    check_path = REPO_ROOT / "scripts" / "_paper_gate" / "check.py"
    check_src = check_path.read_text(encoding="utf-8")
    tree = ast.parse(check_src)
    fn_defs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_sample_sheet_audit_content_problems"]
    assert len(fn_defs) == 1
    run_check_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_check")
    ssa_calls = [
        n
        for n in ast.walk(run_check_fn)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "_sample_sheet_audit_content_problems"
    ]
    assert len(ssa_calls) == 1

    pdir, samples_path = _make_paper_folder(tmp_path)
    sha = compute_samples_sha256(samples_path)
    rel = "papers/PMC1072/PMC10724693/sample_sheet_audits/bob-auditor.yaml"
    cls = gate.classify_pr_files([{"filename": rel, "status": "added"}], 1, tmp_path)

    # Missing contributor_id is refused by stdlib cross-check so run_check agrees with run_merge
    no_id_payload = _audit_payload(samples_sha256=sha, contributor="bob-auditor", contributor_id=None)
    raw_no_id = {
        "paper.yaml": (pdir / "paper.yaml").read_bytes(),
        "experiments.yaml": (pdir / "experiments.yaml").read_bytes(),
        "claims.yaml": (pdir / "claims.yaml").read_bytes(),
        "sample_sheet_audits/bob-auditor.yaml": yaml.safe_dump(no_id_payload, sort_keys=False).encode("utf-8"),
    }
    probs_no_id, _ = gate._sample_sheet_audit_content_problems(cls, raw_no_id, tmp_path, "bob-auditor", 42002)
    assert any("contributor_id" in p for p in probs_no_id)

    # Main-side check catches renamed login sharing contributor_id and flags unknown adder_id
    _write_audit(pdir, _audit_payload(samples_sha256=sha, contributor="old-bob", contributor_id=42002), filename="old-bob.yaml")
    init_git_repo(tmp_path)
    run_git(tmp_path, "add", "-A")
    run_git(tmp_path, "commit", "-q", "-m", "add audit")
    cls_new = gate.FileClassification(
        kind="sample_sheet_audit_add",
        pmcid="PMC10724693",
        shard="PMC1072",
        folder="papers/PMC1072/PMC10724693",
        files_by_name={"sample_sheet_audits/new-bob.yaml": {"filename": "papers/PMC1072/PMC10724693/sample_sheet_audits/new-bob.yaml", "status": "added"}},
    )
    fake_api = _FakeSSAGateAPI(tmp_path, {}, [], [])
    verdict_same, reasons_same, _ = gate._sample_sheet_audit_main_side(fake_api, tmp_path, cls_new, "new-bob", 42002)
    assert verdict_same == "fail" and any("42002" in r for r in reasons_same)

    verdict_flag, reasons_flag, _ = gate._sample_sheet_audit_main_side(fake_api, tmp_path, cls_new, "carol-auditor", 99999)
    assert verdict_flag == "flag" and any("could not be identified" in r for r in reasons_flag)


def test_paper_gate_run_check_and_run_merge_sample_sheet_audit_add(tmp_path: Path) -> None:
    remote_repo = init_git_repo(tmp_path / "remote")
    pdir, samples_path = _make_paper_folder(remote_repo, paper_contributor="alice-curator")
    paper_doc = yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
    paper_doc["access_status"] = "open_access_reuse"
    (pdir / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    sha = compute_samples_sha256(samples_path)
    run_git(remote_repo, "add", "-A")
    run_git(remote_repo, "commit", "-q", "-m", "main base")
    main_sha = run_git(remote_repo, "rev-parse", "HEAD")

    run_git(remote_repo, "checkout", "-q", "-b", "pr-audit")
    ssa_rel = "papers/PMC1072/PMC10724693/sample_sheet_audits/bob-auditor.yaml"
    _write_audit(pdir, _audit_payload(samples_sha256=sha, contributor="bob-auditor", contributor_id=42002))
    run_git(remote_repo, "add", ssa_rel)
    run_git(remote_repo, "commit", "-q", "-m", "Add sample-sheet audit")
    head_sha = run_git(remote_repo, "rev-parse", "HEAD")
    blob_sha = run_git(remote_repo, "rev-parse", f"{head_sha}:{ssa_rel}")
    run_git(remote_repo, "update-ref", "refs/pull/7/head", head_sha)

    # Also stage a tampered PR whose blob claims a different contributor_id
    run_git(remote_repo, "checkout", "-q", "-b", "pr-bad-id", main_sha)
    _write_audit(pdir, _audit_payload(samples_sha256=sha, contributor="bob-auditor", contributor_id=99999))
    run_git(remote_repo, "add", ssa_rel)
    run_git(remote_repo, "commit", "-q", "-m", "Tampered contributor_id")
    bad_head_sha = run_git(remote_repo, "rev-parse", "HEAD")
    bad_blob_sha = run_git(remote_repo, "rev-parse", f"{bad_head_sha}:{ssa_rel}")
    run_git(remote_repo, "update-ref", "refs/pull/8/head", bad_head_sha)
    run_git(remote_repo, "checkout", "-q", "main")

    main_clone = tmp_path / "main_clone"
    subprocess.run(["git", "clone", "-q", str(remote_repo), str(main_clone)], check=True)

    pr_data = {
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "bob-auditor", "id": 42002},
        "commits": 1,
        "changed_files": 1,
        "body": "Paper: PMC10724693\nBlocked: none\n",
    }
    pr_files = [{"filename": ssa_rel, "status": "added", "sha": blob_sha}]
    fake_api = _FakeSSAGateAPI(main_clone, pr_data, pr_files, pr_files, paper_commit_sha=main_sha)

    def _stub_stage(_repo: Path, _cls: Any, blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
        ssa_docs = {
            rel: yaml.safe_load(raw)
            for rel, raw in blobs.items()
            if rel.startswith("sample_sheet_audits/")
        }
        return {
            "docs": {
                "paper": yaml.safe_load(blobs["paper.yaml"]),
                "sample_sheet_audits": ssa_docs,
            },
            "check_paper": {},
            "check_data": {},
        }, []

    check_res = gate.run_check(
        fake_api,
        main_clone,
        7,
        "pull_request_target",
        remote_url=str(remote_repo),
        allow_local_remote=True,
        stage_runner=_stub_stage,
    )
    assert check_res is not None and check_res.get("verdict") == "merge"

    merge_res = gate.run_merge(
        fake_api,
        main_clone,
        7,
        head_sha,
        "pull_request_target",
        remote_url=str(remote_repo),
        allow_local_remote=True,
        refresh_main=False,
    )
    assert merge_res.get("merged") == "true"
    assert len(fake_api.merged_calls) == 1

    with pytest.raises(gate.GateError, match="never merged from an issue_comment"):
        gate.run_merge(
            fake_api,
            main_clone,
            7,
            head_sha,
            "issue_comment",
            remote_url=str(remote_repo),
            allow_local_remote=True,
            refresh_main=False,
        )

    bad_pr = dict(pr_data, head={"sha": bad_head_sha})
    bad_files = [{"filename": ssa_rel, "status": "added", "sha": bad_blob_sha}]
    bad_api = _FakeSSAGateAPI(main_clone, bad_pr, bad_files, bad_files, paper_commit_sha=main_sha)
    with pytest.raises(gate.GateError, match="provenance.contributor_id"):
        gate.run_merge(
            bad_api,
            main_clone,
            8,
            bad_head_sha,
            "pull_request_target",
            remote_url=str(remote_repo),
            allow_local_remote=True,
            refresh_main=False,
        )


def _stub_ssa_stage(_repo: Path, _cls: Any, blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
    ssa_docs = {
        rel: yaml.safe_load(raw)
        for rel, raw in blobs.items()
        if rel.startswith("sample_sheet_audits/")
    }
    return {
        "docs": {
            "paper": yaml.safe_load(blobs["paper.yaml"]),
            "sample_sheet_audits": ssa_docs,
        },
        "check_paper": {},
        "check_data": {},
    }, []


class _MultiPullGateAPI(_FakeSSAGateAPI):
    def __init__(
        self,
        repo_dir: Path,
        pr_data: dict[str, Any],
        files: list[dict[str, Any]],
        commit_files: list[dict[str, Any]],
        pulls_by_sha: dict[str, tuple[str, int]],
    ) -> None:
        super().__init__(repo_dir, pr_data, files, commit_files)
        self.pulls_by_sha = pulls_by_sha

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        if commit_sha in self.pulls_by_sha:
            login, uid = self.pulls_by_sha[commit_sha]
            return [
                {
                    "number": 1,
                    "merged_at": "2026-12-01T00:00:00Z",
                    "merge_commit_sha": commit_sha,
                    "user": {"login": login, "id": uid},
                }
            ]
        return []


def _stage_audit_pr(
    remote_repo: Path,
    pdir: Path,
    rel_in_folder: str,
    payload: dict[str, Any] | bytes,
    *,
    pr_num: int,
    branch: str,
    base_sha: str,
    author: tuple[str, int],
    status: str = "added",
    extra_rel: tuple[str, bytes] | None = None,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    run_git(remote_repo, "checkout", "-q", "-b", branch, base_sha)
    target = pdir / rel_in_folder
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, bytes):
        target.write_bytes(payload)
    else:
        target.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    rel_repo = f"{pdir.relative_to(remote_repo).as_posix()}/{rel_in_folder}"
    run_git(remote_repo, "add", rel_repo)
    files_list = [{"filename": rel_repo, "status": status}]
    if extra_rel is not None:
        epath = pdir / extra_rel[0]
        epath.write_bytes(extra_rel[1])
        erel_repo = f"{pdir.relative_to(remote_repo).as_posix()}/{extra_rel[0]}"
        run_git(remote_repo, "add", erel_repo)
        files_list.append({"filename": erel_repo, "status": "modified"})
    run_git(remote_repo, "commit", "-q", "-m", f"PR {pr_num}")
    head_sha = run_git(remote_repo, "rev-parse", "HEAD")
    for f in files_list:
        f["sha"] = run_git(remote_repo, "rev-parse", f"{head_sha}:{f['filename']}")
    run_git(remote_repo, "update-ref", f"refs/pull/{pr_num}/head", head_sha)
    run_git(remote_repo, "checkout", "-q", "main")
    pr_data = {
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": author[0], "id": author[1]},
        "commits": 1,
        "changed_files": len(files_list),
        "body": f"Paper: {pdir.name}\nBlocked: none\n",
    }
    return head_sha, pr_data, files_list


def test_kan311_r3_b1_dataset_and_manifest_author_self_audit_refused_and_unknown_flagged(tmp_path: Path) -> None:
    remote = init_git_repo(tmp_path / "remote")
    pdir, samples_path = _make_paper_folder(remote, paper_contributor="alice-curator", dataset_id="GSE229549")
    sha = compute_samples_sha256(samples_path)
    # Remove samples.tsv temporarily so paper, manifest, and samples.tsv land in separate commits
    samples_bytes = samples_path.read_bytes()
    samples_path.unlink()
    run_git(remote, "add", "-A")
    run_git(remote, "commit", "-q", "-m", "paper")
    paper_sha = run_git(remote, "rev-parse", "HEAD")

    manifest_path = samples_path.parent / "manifest.yaml"
    manifest_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "dataset_id": "GSE229549",
                "sources": [
                    {
                        "local_name": "samples.tsv",
                        "kind": "contributor_sample_sheet",
                        "sha256": sha,
                        "bytes": len(samples_bytes),
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    run_git(remote, "add", "datasets/GSE229549/manifest.yaml")
    run_git(remote, "commit", "-q", "-m", "manifest")
    manifest_sha = run_git(remote, "rev-parse", "HEAD")

    samples_path.write_bytes(samples_bytes)
    run_git(remote, "add", "datasets/GSE229549/samples.tsv")
    run_git(remote, "commit", "-q", "-m", "samples")
    samples_sha = run_git(remote, "rev-parse", "HEAD")
    main_sha = samples_sha

    pulls = {
        paper_sha: ("alice-curator", 101),
        manifest_sha: ("maria-manifest", 202),
        samples_sha: ("dana-wrangler", 303),
    }

    cases = [
        ("samples_id_self", ("dana-sock", 303), "fail"),
        ("samples_login_self", ("dana-wrangler", 999), "fail"),
        ("manifest_id_self", ("maria-sock", 202), "fail"),
        ("manifest_login_self", ("maria-manifest", 888), "fail"),
        ("independent", ("bob-auditor", 42002), "merge"),
    ]
    staged: list[tuple[str, str, dict[str, Any], list[dict[str, Any]], str]] = []
    for idx, (tag, author, want_verdict) in enumerate(cases, start=10):
        payload = _audit_payload(samples_sha256=sha, contributor=author[0], contributor_id=author[1])
        head_sha, pr_data, files_list = _stage_audit_pr(
            remote,
            pdir,
            f"sample_sheet_audits/{author[0].lower()}.yaml",
            payload,
            pr_num=idx,
            branch=f"b1-{tag}",
            base_sha=main_sha,
            author=author,
        )
        staged.append((tag, head_sha, pr_data, files_list, want_verdict))

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)

    for idx, (tag, head_sha, pr_data, files_list, want_verdict) in enumerate(staged, start=10):
        api = _MultiPullGateAPI(clone, pr_data, files_list, files_list, pulls)
        chk = gate.run_check(
            api, clone, idx, "pull_request_target",
            remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage,
        )
        assert chk is not None and chk["verdict"] == want_verdict, (tag, chk)
        if want_verdict == "merge":
            res = gate.run_merge(
                api, clone, idx, head_sha, "pull_request_target",
                remote_url=str(remote), allow_local_remote=True, refresh_main=False,
            )
            assert res["merged"] == "true"
        else:
            with pytest.raises(gate.GateError, match="self-audit refused"):
                gate.run_merge(
                    api, clone, idx, head_sha, "pull_request_target",
                    remote_url=str(remote), allow_local_remote=True, refresh_main=False,
                )

    # Unknown samples.tsv adder flags in run_check and is refused by run_merge (kills main_side_unknown_adder_ok)
    pulls_no_samples = {paper_sha: ("alice-curator", 101), manifest_sha: ("maria-manifest", 202)}
    _, head_sha, pr_data, files_list, _ = staged[-1]
    api_unknown = _MultiPullGateAPI(clone, pr_data, files_list, files_list, pulls_no_samples)
    chk_u = gate.run_check(
        api_unknown, clone, 14, "pull_request_target",
        remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage,
    )
    assert chk_u is not None and chk_u["verdict"] == "flag"
    assert "could not be identified" in gate.decode_summary(chk_u["summary_b64"])["reasons"][0]
    with pytest.raises(gate.GateError, match="could not be identified"):
        gate.run_merge(
            api_unknown, clone, 14, head_sha, "pull_request_target",
            remote_url=str(remote), allow_local_remote=True, refresh_main=False,
        )


def test_kan311_r3_b2_experiments_linkage_and_per_dataset_uniqueness(tmp_path: Path) -> None:
    remote = init_git_repo(tmp_path / "remote")
    pdir, samples_1 = _make_paper_folder(
        remote, paper_contributor="alice-curator", dataset_id="GSE111111", experiments_datasets=["GSE111111", "GSE229549"]
    )
    ds2_dir = remote / "datasets" / "GSE229549"
    ds2_dir.mkdir(parents=True)
    samples_2 = ds2_dir / "samples.tsv"
    samples_2.write_text("sample_id\treplicate_unit_id\nS3\tD3\n", encoding="utf-8")
    ds3_dir = remote / "datasets" / "GSE999999"
    ds3_dir.mkdir(parents=True)
    samples_3 = ds3_dir / "samples.tsv"
    samples_3.write_text("sample_id\treplicate_unit_id\nS9\tD9\n", encoding="utf-8")

    sha1 = compute_samples_sha256(samples_1)
    sha2 = compute_samples_sha256(samples_2)
    sha3 = compute_samples_sha256(samples_3)

    # First audit of GSE111111 already landed on main
    _write_audit(pdir, _audit_payload(dataset_id="GSE111111", samples_sha256=sha1, contributor="bob-auditor", contributor_id=42002))
    run_git(remote, "add", "-A")
    run_git(remote, "commit", "-q", "-m", "main with first audit")
    main_sha = run_git(remote, "rev-parse", "HEAD")

    # 1. Unrelated dataset GSE999999 is refused by validator, run_check, and run_merge
    head_unlinked, pr_unlinked, files_unlinked = _stage_audit_pr(
        remote,
        pdir,
        "sample_sheet_audits/carol-auditor.yaml",
        _audit_payload(dataset_id="GSE999999", samples_sha256=sha3, contributor="carol-auditor", contributor_id=43003),
        pr_num=20,
        branch="b2-unlinked",
        base_sha=main_sha,
        author=("carol-auditor", 43003),
    )

    # 2. Duplicate (bob-auditor, GSE111111) via multi-dataset filename is refused
    head_dup, pr_dup, files_dup = _stage_audit_pr(
        remote,
        pdir,
        "sample_sheet_audits/bob-auditor.GSE111111.yaml",
        _audit_payload(dataset_id="GSE111111", samples_sha256=sha1, contributor="bob-auditor", contributor_id=42002),
        pr_num=21,
        branch="b2-dup",
        base_sha=main_sha,
        author=("bob-auditor", 42002),
    )

    # 3. Second dataset GSE229549 by same bob-auditor via <login>.<dataset_id>.yaml passes & merges
    head_second, pr_second, files_second = _stage_audit_pr(
        remote,
        pdir,
        "sample_sheet_audits/bob-auditor.GSE229549.yaml",
        _audit_payload(dataset_id="GSE229549", samples_sha256=sha2, contributor="bob-auditor", contributor_id=42002),
        pr_num=22,
        branch="b2-second",
        base_sha=main_sha,
        author=("bob-auditor", 42002),
    )

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    pulls = {main_sha: ("alice-curator", 101)}
    # Override paper/datasets commit pulls: use _MultiPullGateAPI where main_sha has alice-curator (not bob/carol)
    # Wait: bob-auditor.yaml was also added in main_sha, so for bob-auditor let main_sha belong to alice, and
    # set up separate commits only when needed. Here main_sha=alice triggers unknown-adder check on bob's existing
    # audit only if adder != author; bob-auditor already matches ident["contributor_id"]==42002 for dup check!
    # For clean second-dataset merge, split first audit into its own commit added by bob-auditor:
    remote2 = init_git_repo(tmp_path / "remote2")
    p2, s2_1 = _make_paper_folder(
        remote2, paper_contributor="alice-curator", dataset_id="GSE111111", experiments_datasets=["GSE111111", "GSE229549"]
    )
    (remote2 / "datasets" / "GSE229549").mkdir(parents=True)
    s2_2 = remote2 / "datasets" / "GSE229549" / "samples.tsv"
    s2_2.write_bytes(samples_2.read_bytes())
    (remote2 / "datasets" / "GSE999999").mkdir(parents=True)
    (remote2 / "datasets" / "GSE999999" / "samples.tsv").write_bytes(samples_3.read_bytes())
    run_git(remote2, "add", "-A")
    run_git(remote2, "commit", "-q", "-m", "paper and datasets")
    base_commit = run_git(remote2, "rev-parse", "HEAD")
    _write_audit(p2, _audit_payload(dataset_id="GSE111111", samples_sha256=sha1, contributor="bob-auditor", contributor_id=42002))
    run_git(remote2, "add", "-A")
    run_git(remote2, "commit", "-q", "-m", "bob first audit")
    bob_commit = run_git(remote2, "rev-parse", "HEAD")

    h_unlinked, p_unlinked, f_unlinked = _stage_audit_pr(
        remote2, p2, "sample_sheet_audits/carol-auditor.yaml",
        _audit_payload(dataset_id="GSE999999", samples_sha256=sha3, contributor="carol-auditor", contributor_id=43003),
        pr_num=30, branch="unlinked", base_sha=bob_commit, author=("carol-auditor", 43003),
    )
    h_dup, p_dup, f_dup = _stage_audit_pr(
        remote2, p2, "sample_sheet_audits/bob-auditor.GSE111111.yaml",
        _audit_payload(dataset_id="GSE111111", samples_sha256=sha1, contributor="bob-auditor", contributor_id=42002),
        pr_num=31, branch="dup", base_sha=bob_commit, author=("bob-auditor", 42002),
    )
    h_ok, p_ok, f_ok = _stage_audit_pr(
        remote2, p2, "sample_sheet_audits/bob-auditor.GSE229549.yaml",
        _audit_payload(dataset_id="GSE229549", samples_sha256=sha2, contributor="bob-auditor", contributor_id=42002),
        pr_num=32, branch="second-ds", base_sha=bob_commit, author=("bob-auditor", 42002),
    )
    clone2 = tmp_path / "clone2"
    subprocess.run(["git", "clone", "-q", str(remote2), str(clone2)], check=True)
    pulls2 = {base_commit: ("alice-curator", 101), bob_commit: ("bob-auditor", 42002)}

    api_u = _MultiPullGateAPI(clone2, p_unlinked, f_unlinked, f_unlinked, pulls2)
    chk_u = gate.run_check(api_u, clone2, 30, "pull_request_target", remote_url=str(remote2), allow_local_remote=True, stage_runner=_stub_ssa_stage)
    assert chk_u is not None and chk_u["verdict"] == "fail"
    with pytest.raises(gate.GateError, match="experiments.yaml"):
        gate.run_merge(api_u, clone2, 30, h_unlinked, "pull_request_target", remote_url=str(remote2), allow_local_remote=True, refresh_main=False)

    api_d = _MultiPullGateAPI(clone2, p_dup, f_dup, f_dup, pulls2)
    chk_d = gate.run_check(api_d, clone2, 31, "pull_request_target", remote_url=str(remote2), allow_local_remote=True, stage_runner=_stub_ssa_stage)
    assert chk_d is not None and chk_d["verdict"] == "fail"
    with pytest.raises(gate.GateError, match="one sample-sheet audit per account per dataset"):
        gate.run_merge(api_d, clone2, 31, h_dup, "pull_request_target", remote_url=str(remote2), allow_local_remote=True, refresh_main=False)

    api_ok = _MultiPullGateAPI(clone2, p_ok, f_ok, f_ok, pulls2)
    chk_ok = gate.run_check(api_ok, clone2, 32, "pull_request_target", remote_url=str(remote2), allow_local_remote=True, stage_runner=_stub_ssa_stage)
    assert chk_ok is not None and chk_ok["verdict"] == "merge"
    res_ok = gate.run_merge(api_ok, clone2, 32, h_ok, "pull_request_target", remote_url=str(remote2), allow_local_remote=True, refresh_main=False)
    assert res_ok["merged"] == "true"

    # Also verify local folder validation + tally allow both datasets for bob-auditor and reject mismatch
    _write_audit(p2, _audit_payload(dataset_id="GSE229549", samples_sha256=sha2, contributor="bob-auditor", contributor_id=42002), filename="bob-auditor.GSE229549.yaml")
    assert validate_paper_sample_sheet_audits(p2) == []
    assert count_sample_sheet_audits_by_login(remote2 / "papers", {p2.resolve()}) == {"bob-auditor": ("bob-auditor", 2)}

    mismatch = _write_audit(p2, _audit_payload(dataset_id="GSE111111", samples_sha256=sha1, contributor="carol-auditor", contributor_id=43003), filename="carol-auditor.GSE229549.yaml")
    with pytest.raises(SampleSheetAuditError, match="filename dataset_id"):
        validate_sample_sheet_audit(p2, mismatch)
    mismatch.unlink()


def test_kan311_r3_f1_stale_audit_non_blocking_tally_and_gate_update(tmp_path: Path) -> None:
    remote = init_git_repo(tmp_path / "remote")
    pdir, samples_path = _make_paper_folder(remote, paper_contributor="alice-curator", dataset_id="GSE229549")
    old_sha = compute_samples_sha256(samples_path)
    run_git(remote, "add", "-A")
    run_git(remote, "commit", "-q", "-m", "paper and dataset")
    base_sha = run_git(remote, "rev-parse", "HEAD")

    audit_path = _write_audit(pdir, _audit_payload(samples_sha256=old_sha, contributor="bob-auditor", contributor_id=42002))
    run_git(remote, "add", "-A")
    run_git(remote, "commit", "-q", "-m", "add bob audit")
    bob_add_sha = run_git(remote, "rev-parse", "HEAD")

    # While fresh, modifying bob-auditor.yaml is flagged (not auto-merged)
    assert gate.classify_pr_files(
        [{"filename": "papers/PMC1072/PMC10724693/sample_sheet_audits/bob-auditor.yaml", "status": "modified"}],
        1,
        remote,
    ).kind == "flag"

    # Correct samples.tsv on main -> old audit is now stale
    samples_path.write_text("sample_id\treplicate_unit_id\tgenotype\tsex\tbatch\nS1\tD1\tcase\tfemale\tB1\nS2\tD2\tcase\tmale\tB1\n", encoding="utf-8")
    new_sha = compute_samples_sha256(samples_path)
    run_git(remote, "add", "datasets/GSE229549/samples.tsv")
    run_git(remote, "commit", "-q", "-m", "update samples.tsv")
    main_sha = run_git(remote, "rev-parse", "HEAD")

    # check-paper / validate_paper_sample_sheet_audits no longer fail on stale audit
    assert validate_paper_sample_sheet_audits(pdir) == []
    probs, _ = check_paper._v02_preflight(pdir, yaml.safe_load((pdir / "paper.yaml").read_text()))
    assert probs == []
    # Single-audit check still fails loudly on stale audit
    with pytest.raises(SampleSheetAuditError, match="samples_sha256 mismatch"):
        validate_sample_sheet_audit(pdir, audit_path)

    # count_sample_sheet_audits_by_login skips stale audit cleanly and reports it explicitly
    stale_log: list[dict[str, str]] = []
    counts = count_sample_sheet_audits_by_login(remote / "papers", {pdir.resolve()}, stale_audits=stale_log)
    assert counts == {}
    assert len(stale_log) == 1 and stale_log[0]["contributor"] == "bob-auditor"

    # Another user trying to modify bob's stale audit is refused
    h_other, p_other, f_other = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(samples_sha256=new_sha, contributor="carol-auditor", contributor_id=43003),
        pr_num=40, branch="f1-other-user", base_sha=main_sha, author=("carol-auditor", 43003), status="modified",
    )
    # Bob trying to change dataset_id during stale update is refused
    h_ds_chg, p_ds_chg, f_ds_chg = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(dataset_id="GSE111111", samples_sha256=new_sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=41, branch="f1-ds-change", base_sha=main_sha, author=("bob-auditor", 42002), status="modified",
    )
    # Bob updating stale audit alongside another file is refused at classification
    cls_multi = gate.classify_pr_files(
        [
            {"filename": "papers/PMC1072/PMC10724693/sample_sheet_audits/bob-auditor.yaml", "status": "modified"},
            {"filename": "papers/PMC1072/PMC10724693/paper.yaml", "status": "modified"},
        ],
        2,
        remote,
    )
    assert cls_multi.kind == "fail"

    # Bob updating his own stale audit with the new hash succeeds and merges
    h_ok, p_ok, f_ok = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(samples_sha256=new_sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=42, branch="f1-bob-update", base_sha=main_sha, author=("bob-auditor", 42002), status="modified",
    )

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    pulls = {base_sha: ("alice-curator", 101), bob_add_sha: ("bob-auditor", 42002), main_sha: ("alice-curator", 101)}

    for pr_num, h_sha, pr_d, f_l in ((40, h_other, p_other, f_other), (41, h_ds_chg, p_ds_chg, f_ds_chg)):
        api_bad = _MultiPullGateAPI(clone, pr_d, f_l, f_l, pulls)
        chk_b = gate.run_check(api_bad, clone, pr_num, "pull_request_target", remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage)
        assert chk_b is not None and chk_b["verdict"] == "fail"
        with pytest.raises(gate.GateError):
            gate.run_merge(api_bad, clone, pr_num, h_sha, "pull_request_target", remote_url=str(remote), allow_local_remote=True, refresh_main=False)

    api_ok = _MultiPullGateAPI(clone, p_ok, f_ok, f_ok, pulls)
    chk_ok = gate.run_check(api_ok, clone, 42, "pull_request_target", remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage)
    assert chk_ok is not None and chk_ok["verdict"] == "merge"
    res_ok = gate.run_merge(api_ok, clone, 42, h_ok, "pull_request_target", remote_url=str(remote), allow_local_remote=True, refresh_main=False)
    assert res_ok["merged"] == "true"
    with pytest.raises(gate.GateError, match="never merged from an issue_comment"):
        gate.run_merge(api_ok, clone, 42, h_ok, "issue_comment", remote_url=str(remote), allow_local_remote=True, refresh_main=False)


def test_kan311_r3_f2_empty_audit_refused(tmp_path: Path) -> None:
    pdir, samples_path = _make_paper_folder(tmp_path)
    sha = compute_samples_sha256(samples_path)

    all_na = _write_audit(
        pdir,
        _audit_payload(
            samples_sha256=sha,
            checks_override={f: {"status": "not_applicable", "note": "skipped"} for f in AUDIT_CHECK_FIELDS},
        ),
    )
    with pytest.raises(SampleSheetAuditError, match="not_applicable"):
        validate_sample_sheet_audit(pdir, all_na)

    zero_evidence = _write_audit(
        pdir,
        _audit_payload(
            samples_sha256=sha,
            checks_override={
                **{f: {"status": "not_applicable"} for f in AUDIT_CHECK_FIELDS},
                "arm_assignment": {"status": "pass", "n_checked": 0},
            },
        ),
    )
    with pytest.raises(SampleSheetAuditError, match="not_applicable"):
        validate_sample_sheet_audit(pdir, zero_evidence)

    partial = _write_audit(
        pdir,
        _audit_payload(
            samples_sha256=sha,
            checks_override={
                **{f: {"status": "not_applicable", "note": "not reported"} for f in AUDIT_CHECK_FIELDS},
                "arm_assignment": {"status": "pass", "n_checked": 2},
            },
        ),
    )
    assert validate_sample_sheet_audit(pdir, partial)["verdict"] == "pass"


def test_kan311_r3_f5_docs_and_skills_have_no_dead_refs() -> None:
    datasets_md = (REPO_ROOT / "docs" / "DATASETS.md").read_text(encoding="utf-8")
    assert "a4b analyze" not in datasets_md
    assert "dataset_spec" not in datasets_md
    for skill_name in WRANGLE_SKILLS:
        body = (REPO_ROOT / ".agents" / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
        assert "a4b analyze" not in body
    ssa_src = (REPO_ROOT / "src" / "a4b" / "sample_sheet_audit.py").read_text(encoding="utf-8")
    assert "dataset_spec" not in ssa_src


def test_kan311_r3_f6_merge_rechecks_samples_sha256(tmp_path: Path) -> None:
    remote = init_git_repo(tmp_path / "remote")
    pdir, samples_path = _make_paper_folder(remote, paper_contributor="alice-curator")
    sha = compute_samples_sha256(samples_path)
    run_git(remote, "add", "-A")
    run_git(remote, "commit", "-q", "-m", "main base")
    main_sha = run_git(remote, "rev-parse", "HEAD")

    head_sha, pr_data, files_list = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(samples_sha256=sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=50, branch="f6-audit", base_sha=main_sha, author=("bob-auditor", 42002),
    )

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    pulls = {main_sha: ("alice-curator", 101)}
    api = _MultiPullGateAPI(clone, pr_data, files_list, files_list, pulls)
    chk = gate.run_check(
        api, clone, 50, "pull_request_target",
        remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage,
    )
    assert chk is not None and chk["verdict"] == "merge"

    # Mutate samples.tsv on main between run_check and run_merge
    clone_samples = clone / "datasets" / "GSE229549" / "samples.tsv"
    clone_samples.write_text("sample_id\treplicate_unit_id\nS1\tD99\n", encoding="utf-8")
    run_git(clone, "add", "datasets/GSE229549/samples.tsv")
    run_git(clone, "-c", "user.name=Test Bot", "-c", "user.email=user@example.org", "commit", "-q", "-m", "change samples on main")

    with pytest.raises(gate.GateError, match="does not match current datasets/GSE229549/samples.tsv on main"):
        gate.run_merge(
            api, clone, 50, head_sha, "pull_request_target",
            remote_url=str(remote), allow_local_remote=True, refresh_main=False,
        )


def test_kan311_r3_gate_security_mutants_killed(tmp_path: Path) -> None:
    remote = init_git_repo(tmp_path / "remote")
    pdir, samples_path = _make_paper_folder(
        remote, paper_contributor="alice-curator", dataset_id="GSE229549", experiments_datasets=["GSE229549", "GSE777777"]
    )
    sha = compute_samples_sha256(samples_path)
    (pdir / "data.yaml").write_text(
        yaml.safe_dump(
            {"data_schema_version": "0.1", "paper_id": "PMC10724693", "provenance": {"contributor": "carol-data", "contributor_id": 707}},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    run_git(remote, "add", "-A")
    run_git(remote, "commit", "-q", "-m", "main base")
    main_sha = run_git(remote, "rev-parse", "HEAD")

    wrong_sha = hashlib.sha256(b"wrong").hexdigest()
    # 1. Mismatched samples_sha256 against main datasets/ (kills check_no_main_datasets_hash)
    h_bad_hash, p_bad_hash, f_bad_hash = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(samples_sha256=wrong_sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=60, branch="m-bad-hash", base_sha=main_sha, author=("bob-auditor", 42002),
    )
    # 2. verdict: fail when dataset is on main (kills check_second_call_allows_fail)
    fail_on_main = _audit_payload(
        samples_sha256=sha,
        contributor="bob-auditor",
        contributor_id=42002,
        verdict="fail",
        checks_override={"sex_concordance": {"status": "fail", "n_checked": 2, "note": "bad"}},
        discrepancies=[{"field": "sex_concordance", "expected": "male", "observed": "female", "note": "mismatch"}],
    )
    _, p_fail_main, f_fail_main = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml", fail_on_main,
        pr_num=61, branch="m-fail-main", base_sha=main_sha, author=("bob-auditor", 42002),
    )
    # 3. verdict: fail when dataset is NOT on main (kills check_first_call_allows_fail)
    fail_no_main = _audit_payload(
        dataset_id="GSE777777",
        samples_sha256=wrong_sha,
        contributor="bob-auditor",
        contributor_id=42002,
        verdict="fail",
        checks_override={"sex_concordance": {"status": "fail", "n_checked": 2, "note": "bad"}},
        discrepancies=[{"field": "sex_concordance", "expected": "male", "observed": "female", "note": "mismatch"}],
    )
    _, p_fail_nomain, f_fail_nomain = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml", fail_no_main,
        pr_num=62, branch="m-fail-nomain", base_sha=main_sha, author=("bob-auditor", 42002),
    )
    # 4. Passing audit when dataset is NOT on main -> must flag, never merge (kills check_no_flag_when_dataset_missing)
    _, p_missing_ds, f_missing_ds = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(dataset_id="GSE777777", samples_sha256=wrong_sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=63, branch="m-missing-ds", base_sha=main_sha, author=("bob-auditor", 42002),
    )
    # 5. Filename stem != PR author (kills check_skip_filename_author & merge_skip_filename_author)
    h_fn, p_fn, f_fn = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/other-user.yaml",
        _audit_payload(samples_sha256=sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=64, branch="m-fn", base_sha=main_sha, author=("bob-auditor", 42002),
    )
    # 6. Soft limits > MAX_STRING_CHARS triggers flag (kills soft_limits_ssa_skipped)
    cls_ssa = gate.FileClassification(
        kind="sample_sheet_audit_add",
        pmcid="PMC10724693",
        shard="PMC1072",
        folder="papers/PMC1072/PMC10724693",
        files_by_name={"sample_sheet_audits/bob-auditor.yaml": {"filename": "papers/PMC1072/PMC10724693/sample_sheet_audits/bob-auditor.yaml", "status": "added"}},
    )
    assert gate.check_soft_limits({}, {"sample_sheet_audits": {"sample_sheet_audits/bob-auditor.yaml": {"notes": "x" * 2001}}}, classification=cls_ssa) != []
    # 7. Paper/data.yaml self-audit checks in run_check (kills main_side_paper_* / main_side_data_*)
    _, p_paper_login, f_paper_login = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/alice-curator.yaml",
        _audit_payload(samples_sha256=sha, contributor="alice-curator", contributor_id=909),
        pr_num=66, branch="m-paper-login", base_sha=main_sha, author=("alice-curator", 909),
    )
    _, p_paper_id, f_paper_id = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/alice-sock.yaml",
        _audit_payload(samples_sha256=sha, contributor="alice-sock", contributor_id=101),
        pr_num=67, branch="m-paper-id", base_sha=main_sha, author=("alice-sock", 101),
    )
    _, p_data_login, f_data_login = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/carol-data.yaml",
        _audit_payload(samples_sha256=sha, contributor="carol-data", contributor_id=919),
        pr_num=68, branch="m-data-login", base_sha=main_sha, author=("carol-data", 919),
    )
    _, p_data_id, f_data_id = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/carol-sock.yaml",
        _audit_payload(samples_sha256=sha, contributor="carol-sock", contributor_id=707),
        pr_num=69, branch="m-data-id", base_sha=main_sha, author=("carol-sock", 707),
    )

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    pulls = {main_sha: ("alice-curator", 101)}

    for pr_num, pr_d, f_l, want in (
        (60, p_bad_hash, f_bad_hash, "fail"),
        (61, p_fail_main, f_fail_main, "fail"),
        (62, p_fail_nomain, f_fail_nomain, "fail"),
        (63, p_missing_ds, f_missing_ds, "flag"),
        (64, p_fn, f_fn, "fail"),
        (66, p_paper_login, f_paper_login, "fail"),
        (67, p_paper_id, f_paper_id, "fail"),
        (68, p_data_login, f_data_login, "fail"),
        (69, p_data_id, f_data_id, "fail"),
    ):
        api = _MultiPullGateAPI(clone, pr_d, f_l, f_l, pulls)
        chk = gate.run_check(api, clone, pr_num, "pull_request_target", remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage)
        assert chk is not None and chk["verdict"] == want, (pr_num, chk)

    api_fn = _MultiPullGateAPI(clone, p_fn, f_fn, f_fn, pulls)
    with pytest.raises(gate.GateError, match="does not match"):
        gate.run_merge(api_fn, clone, 64, h_fn, "pull_request_target", remote_url=str(remote), allow_local_remote=True, refresh_main=False)

    # Cap of 20 files in sample_sheet_audits/ (kills main_side_cap)
    cap_repo = init_git_repo(tmp_path / "cap_repo")
    cap_pdir, cap_samples = _make_paper_folder(cap_repo, paper_contributor="alice-curator")
    cap_sha = compute_samples_sha256(cap_samples)
    for i in range(20):
        _write_audit(cap_pdir, _audit_payload(samples_sha256=cap_sha, contributor=f"u{i}", contributor_id=1000 + i))
    run_git(cap_repo, "add", "-A")
    run_git(cap_repo, "commit", "-q", "-m", "20 audits")
    cap_commit = run_git(cap_repo, "rev-parse", "HEAD")
    cls_cap = gate.FileClassification(
        kind="sample_sheet_audit_add",
        pmcid="PMC10724693",
        shard="PMC1072",
        folder="papers/PMC1072/PMC10724693",
        files_by_name={"sample_sheet_audits/u99.yaml": {"filename": "papers/PMC1072/PMC10724693/sample_sheet_audits/u99.yaml", "status": "added"}},
    )
    cap_api = _MultiPullGateAPI(cap_repo, {}, [], [], {cap_commit: ("alice-curator", 101)})
    verdict_cap, reasons_cap, _ = gate._sample_sheet_audit_main_side(cap_api, cap_repo, cls_cap, "u99", 9999, dataset_id="GSE229549")
    assert verdict_cap == "fail" and any("cap is 20" in r for r in reasons_cap)

    # check_paper._v02_preflight rejects invalid/self audit (kills check_paper_no_audit_validation)
    cp_pdir, cp_samples = _make_paper_folder(tmp_path / "cp_only", paper_contributor="alice-curator")
    cp_sha = compute_samples_sha256(cp_samples)
    _write_audit(cp_pdir, _audit_payload(samples_sha256=cp_sha, contributor="alice-curator", contributor_id=101))
    cp_errs, _ = check_paper._v02_preflight(cp_pdir, yaml.safe_load((cp_pdir / "paper.yaml").read_text()))
    assert any("self-audit" in e for e in cp_errs)


class _BatchAwareGateAPI(_MultiPullGateAPI):
    def __init__(
        self,
        repo_dir: Path,
        pr_data: dict[str, Any],
        files: list[dict[str, Any]],
        commit_files: list[dict[str, Any]],
        pulls_by_sha: dict[str, tuple[str, int]],
        *,
        batch_commits: dict[str, tuple[int, dict[str, Any]]] | None = None,
        prs_by_num: dict[int, dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(repo_dir, pr_data, files, commit_files, pulls_by_sha)
        self.batch_commits = batch_commits or {}
        self.prs_by_num = prs_by_num or {}

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        if pr_number in self.prs_by_num:
            return self.prs_by_num[pr_number]
        return super().get_pr(pr_number)

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        if commit_sha in self.batch_commits:
            pr_num, pr_obj = self.batch_commits[commit_sha]
            return [{**pr_obj, "number": pr_num, "merged_at": "2026-12-01T00:00:00Z", "merge_commit_sha": commit_sha}]
        return super().list_commit_pulls(commit_sha)


@pytest.mark.parametrize("via_batch_trailer", [False, True])
@pytest.mark.parametrize("target_kind", ["samples", "manifest", "custom_sheet"])
def test_kan311_r4_b1_post_add_modifier_self_audit_refused(
    tmp_path: Path, via_batch_trailer: bool, target_kind: str,
) -> None:
    remote = init_git_repo(tmp_path / "remote")
    pdir, samples_path = _make_paper_folder(remote, paper_contributor="alice-curator", dataset_id="GSE229549")
    pdoc = yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
    pdoc["access_status"] = "open_access_reuse"
    (pdir / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")

    ds_dir = samples_path.parent
    custom_path = ds_dir / "custom_sheet.tsv"
    custom_path.write_text("sample_id\treplicate_unit_id\nS1\tD1\n", encoding="utf-8")
    v1_bytes = samples_path.read_bytes()
    manifest_v1 = {
        "schema_version": "0.1",
        "dataset_id": "GSE229549",
        "sources": [
            {
                "local_name": "samples.tsv" if target_kind != "custom_sheet" else "custom_sheet.tsv",
                "kind": "contributor_sample_sheet",
                "url": None,
                "sha256": hashlib.sha256(v1_bytes if target_kind != "custom_sheet" else custom_path.read_bytes()).hexdigest(),
                "bytes": len(v1_bytes if target_kind != "custom_sheet" else custom_path.read_bytes()),
            }
        ],
    }
    if target_kind != "samples":
        (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_v1, sort_keys=False), encoding="utf-8")
    run_git(remote, "add", "-A")
    run_git(remote, "commit", "-q", "-m", "initial paper and dataset")
    base_sha = run_git(remote, "rev-parse", "HEAD")

    # Mallory later modifies ONLY the target file (samples.tsv, manifest.yaml, or custom_sheet.tsv)
    v2_bytes = v1_bytes + b"S3\tD3\tctrl\tfemale\tB2\n"
    if target_kind == "samples":
        samples_path.write_bytes(v2_bytes)
    elif target_kind == "manifest":
        manifest_v1["expected_sample_count"] = 3
        (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_v1, sort_keys=False), encoding="utf-8")
    else:
        custom_path.write_bytes(v2_bytes)
    run_git(remote, "add", "-A")
    msg = "modify dataset file"
    if via_batch_trailer:
        msg += "\n\nA4B-Contributor-Id: 404\nA4B-Source-PR: #901\n"
    run_git(remote, "commit", "-q", "-m", msg)
    mod_sha = run_git(remote, "rev-parse", "HEAD")

    sync_sha: str | None = None
    if target_kind == "custom_sheet":
        samples_path.write_bytes(v2_bytes)
        manifest_v1["sources"][0]["sha256"] = hashlib.sha256(v2_bytes).hexdigest()
        manifest_v1["sources"][0]["bytes"] = len(v2_bytes)
        (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_v1, sort_keys=False), encoding="utf-8")
        run_git(remote, "add", "-A")
        run_git(remote, "commit", "-q", "-m", "alice syncs manifest and samples")
        sync_sha = run_git(remote, "rev-parse", "HEAD")

    cur_sha = compute_samples_sha256(samples_path)

    # 1. Add path: mallory (modifier) self-audit refused; independent auditor merges
    head_base = sync_sha or mod_sha
    h_self, p_self, f_self = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/mallory-fixer.yaml",
        _audit_payload(samples_sha256=cur_sha, contributor="mallory-fixer", contributor_id=404),
        pr_num=70, branch="r4-b1-add-self", base_sha=head_base, author=("mallory-fixer", 404),
    )
    h_ok, p_ok, f_ok = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(samples_sha256=cur_sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=72, branch="r4-b1-ok", base_sha=head_base, author=("bob-auditor", 42002),
    )

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    pulls: dict[str, tuple[str, int]] = {base_sha: ("alice-curator", 101)}
    if sync_sha is not None:
        pulls[sync_sha] = ("alice-curator", 101)
    batch_commits: dict[str, tuple[int, dict[str, Any]]] = {}
    prs_by_num: dict[int, dict[str, Any]] = {}
    if via_batch_trailer:
        batch_commits[mod_sha] = (
            902,
            {
                "user": {"login": gate.APP_BOT_LOGIN, "id": gate.APP_BOT_ID, "type": "Bot"},
                "base": {"ref": "main"},
                "head": {"ref": "bot/batch-merge-901-abcdef012345", "repo": {"full_name": "Harlan144/Agents4Bio"}},
            },
        )
        prs_by_num[901] = {"number": 901, "user": {"login": "mallory-fixer", "id": 404, "type": "User"}}
    else:
        pulls[mod_sha] = ("mallory-fixer", 404)

    api_bad = _BatchAwareGateAPI(clone, p_self, f_self, f_self, pulls, batch_commits=batch_commits, prs_by_num=prs_by_num)
    chk_b = gate.run_check(api_bad, clone, 70, "pull_request_target", remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage)
    assert chk_b is not None and chk_b["verdict"] == "fail", (target_kind, via_batch_trailer, chk_b)
    with pytest.raises(gate.GateError, match="self-audit refused"):
        gate.run_merge(api_bad, clone, 70, h_self, "pull_request_target", remote_url=str(remote), allow_local_remote=True, refresh_main=False)

    # Independent control merges
    api_ok = _BatchAwareGateAPI(clone, p_ok, f_ok, f_ok, pulls, batch_commits=batch_commits, prs_by_num=prs_by_num)
    chk_ok = gate.run_check(api_ok, clone, 72, "pull_request_target", remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage)
    assert chk_ok is not None and chk_ok["verdict"] == "merge"
    res_ok = gate.run_merge(api_ok, clone, 72, h_ok, "pull_request_target", remote_url=str(remote), allow_local_remote=True, refresh_main=False)
    assert res_ok["merged"] == "true"

    # Unattributable modifying commit fails closed (flagged in run_check, refused in run_merge)
    if not via_batch_trailer:
        unk_pulls = {k: v for k, v in pulls.items() if k != mod_sha}
        api_unk = _BatchAwareGateAPI(clone, p_ok, f_ok, f_ok, unk_pulls)
        chk_u = gate.run_check(api_unk, clone, 72, "pull_request_target", remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage)
        assert chk_u is not None and chk_u["verdict"] == "flag"
        with pytest.raises(gate.GateError, match="could not be identified"):
            gate.run_merge(api_unk, clone, 72, h_ok, "pull_request_target", remote_url=str(remote), allow_local_remote=True, refresh_main=False)

    # 2. Update path (when samples.tsv changed after mallory audited v1): mallory updating own audit is refused!
    if target_kind == "samples":
        upd_remote = init_git_repo(tmp_path / "upd_remote")
        up_pdir, up_samples = _make_paper_folder(upd_remote, paper_contributor="alice-curator", dataset_id="GSE229549")
        up_pdoc = yaml.safe_load((up_pdir / "paper.yaml").read_text(encoding="utf-8"))
        up_pdoc["access_status"] = "open_access_reuse"
        (up_pdir / "paper.yaml").write_text(yaml.safe_dump(up_pdoc, sort_keys=False), encoding="utf-8")
        up_v1_sha = compute_samples_sha256(up_samples)
        run_git(upd_remote, "add", "-A")
        run_git(upd_remote, "commit", "-q", "-m", "base")
        up_base = run_git(upd_remote, "rev-parse", "HEAD")

        _write_audit(up_pdir, _audit_payload(samples_sha256=up_v1_sha, contributor="mallory-fixer", contributor_id=404))
        run_git(upd_remote, "add", "-A")
        run_git(upd_remote, "commit", "-q", "-m", "mallory v1 audit")
        up_audit_sha = run_git(upd_remote, "rev-parse", "HEAD")

        up_samples.write_bytes(v2_bytes)
        run_git(upd_remote, "add", "datasets/GSE229549/samples.tsv")
        up_msg = "mallory edits samples"
        if via_batch_trailer:
            up_msg += "\n\nA4B-Contributor-Id: 404\nA4B-Source-PR: #901\n"
        run_git(upd_remote, "commit", "-q", "-m", up_msg)
        up_mod_sha = run_git(upd_remote, "rev-parse", "HEAD")
        up_v2_sha = compute_samples_sha256(up_samples)

        h_upd, p_upd, f_upd = _stage_audit_pr(
            upd_remote, up_pdir, "sample_sheet_audits/mallory-fixer.yaml",
            _audit_payload(samples_sha256=up_v2_sha, contributor="mallory-fixer", contributor_id=404),
            pr_num=71, branch="r4-b1-upd-self", base_sha=up_mod_sha, author=("mallory-fixer", 404), status="modified",
        )
        up_clone = tmp_path / "up_clone"
        subprocess.run(["git", "clone", "-q", str(upd_remote), str(up_clone)], check=True)
        up_pulls = {up_base: ("alice-curator", 101), up_audit_sha: ("mallory-fixer", 404)}
        up_batch: dict[str, tuple[int, dict[str, Any]]] = {}
        if via_batch_trailer:
            up_batch[up_mod_sha] = batch_commits[mod_sha]
        else:
            up_pulls[up_mod_sha] = ("mallory-fixer", 404)
        api_upd = _BatchAwareGateAPI(up_clone, p_upd, f_upd, f_upd, up_pulls, batch_commits=up_batch, prs_by_num=prs_by_num)
        chk_upd = gate.run_check(api_upd, up_clone, 71, "pull_request_target", remote_url=str(upd_remote), allow_local_remote=True, stage_runner=_stub_ssa_stage)
        assert chk_upd is not None and chk_upd["verdict"] == "fail"
        with pytest.raises(gate.GateError, match="self-audit refused"):
            gate.run_merge(api_upd, up_clone, 71, h_upd, "pull_request_target", remote_url=str(upd_remote), allow_local_remote=True, refresh_main=False)


@pytest.mark.parametrize(
    ("git_name", "git_email", "login", "uid"),
    [
        ("Any Name", "404+mallory-renamed@users.noreply.github.com", "mallory-new", 404),
        ("Any Name", "mallory-fixer@users.noreply.github.com", "Mallory-Fixer", 999),
        ("mallory-fixer", "user@example.org", "mallory-fixer", 999),
    ],
)
def test_kan311_r4_b1_local_git_modifier_self_audit_refused(
    tmp_path: Path, git_name: str, git_email: str, login: str, uid: int,
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    pdir, samples_path = _make_paper_folder(repo, paper_contributor="alice-curator", dataset_id="GSE229549")
    run_git(repo, "add", "-A")
    run_git(repo, "-c", "user.name=dana-wrangler", "-c", "user.email=303+dana-wrangler@users.noreply.github.com", "commit", "-q", "-m", "initial")

    samples_path.write_text(samples_path.read_text(encoding="utf-8") + "S3\tD3\tctrl\tfemale\tB2\n", encoding="utf-8")
    run_git(repo, "add", "datasets/GSE229549/samples.tsv")
    run_git(repo, "-c", f"user.name={git_name}", "-c", f"user.email={git_email}", "commit", "-q", "-m", "modify sheet")

    sha = compute_samples_sha256(samples_path)
    ap = _write_audit(pdir, _audit_payload(samples_sha256=sha, contributor=login, contributor_id=uid))
    with pytest.raises(SelfAuditError, match="self-audit refused"):
        validate_sample_sheet_audit(pdir, ap)


def test_kan311_r4_f1_unlinked_stored_audit_non_blocking_and_tally_skips(tmp_path: Path) -> None:
    pdir, samples_path = _make_paper_folder(
        tmp_path, paper_contributor="alice-curator", dataset_id="GSE229549", experiments_datasets=["GSE229549", "GSE111111"],
    )
    sha = compute_samples_sha256(samples_path)
    ap = _write_audit(pdir, _audit_payload(samples_sha256=sha, contributor="bob-auditor", contributor_id=42002))
    assert validate_paper_sample_sheet_audits(pdir) == []

    # Drop GSE229549 from experiments.yaml after the audit landed
    (pdir / "experiments.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "experiments": [{"experiment_id": "PMC10724693.e01", "accession_or_file": "GSE111111", "datasets": [{"dataset_id": "GSE111111"}]}],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert validate_paper_sample_sheet_audits(pdir) == []
    probs, _ = check_paper._v02_preflight(pdir, yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8")))
    assert probs == []

    stale_log: list[dict[str, str]] = []
    counts = count_sample_sheet_audits_by_login(tmp_path / "papers", {pdir.resolve()}, stale_audits=stale_log)
    assert counts == {}
    assert len(stale_log) == 1 and stale_log[0]["dataset_id"] == "GSE229549"

    # Strict single-audit check still refuses unlinked audit
    with pytest.raises(SampleSheetAuditError, match="not listed in experiments.yaml"):
        validate_sample_sheet_audit(pdir, ap)


@pytest.mark.parametrize(
    "raw_yaml",
    [
        'experiments:\n  - experiment_id: e1\n    described_as: "first line\n      dataset_id: GSE999\n      tail"\n    datasets:\n      - dataset_id: GSE111\n',
        "experiments:\n  - experiment_id: e1\n    described_as: 'a\n      dataset_id: GSE999\n      b'\n    datasets:\n      - dataset_id: GSE111\n",
        'experiments:\n  - experiment_id: e1\n    described_as: "line1 \\"inner\\" # still quoted\n      dataset_id: GSE999\n      tail"\n    datasets:\n      - dataset_id: GSE111\n',
        "experiments:\n  - experiment_id: e1\n    described_as: 'line1 ''inner''\n      dataset_id: GSE999\n      tail'\n    datasets:\n      - dataset_id: GSE111\n",
        "experiments:\n  - experiment_id: e1\n    described_as: |\n      dataset_id: GSE999\n    variable:\n      dataset_id: GSE888\n    datasets:\n      - {described_as: \"plain {dataset_id: GSE777}\", dataset_id: GSE111}\n",
        'experiments:\n  - experiment_id: e1\n    datasets:\n      - {described_as: "first\n          dataset_id: GSE999\n          last", dataset_id: GSE111}\n',
    ],
)
def test_kan311_r4_f2_extract_experiment_dataset_ids_stdlib_matches_pyyaml(raw_yaml: str) -> None:
    doc = yaml.safe_load(raw_yaml)
    py_ids = {d.get("dataset_id") for e in doc["experiments"] for d in (e.get("datasets") or []) if isinstance(d, dict) and d.get("dataset_id")}
    assert gate.extract_experiment_dataset_ids_stdlib(raw_yaml) == py_ids


def test_kan311_r4_f7_update_path_and_merge_refusals(tmp_path: Path) -> None:
    remote = init_git_repo(tmp_path / "remote")
    pdir, samples_path = _make_paper_folder(
        remote, paper_contributor="alice-curator", dataset_id="GSE229549", experiments_datasets=["GSE229549", "GSE111111"],
    )
    (remote / "datasets" / "GSE111111").mkdir(parents=True)
    (remote / "datasets" / "GSE111111" / "samples.tsv").write_text("sample_id\treplicate_unit_id\nS1\tD1\n", encoding="utf-8")
    old_sha = compute_samples_sha256(samples_path)
    run_git(remote, "add", "-A")
    run_git(remote, "commit", "-q", "-m", "base")
    base_sha = run_git(remote, "rev-parse", "HEAD")

    _write_audit(pdir, _audit_payload(samples_sha256=old_sha, contributor="bob-auditor", contributor_id=42002))
    run_git(remote, "add", "-A")
    run_git(remote, "commit", "-q", "-m", "bob audit")
    bob_sha = run_git(remote, "rev-parse", "HEAD")

    # Mutate samples.tsv so bob-auditor.yaml becomes stale
    samples_path.write_text("sample_id\treplicate_unit_id\nS1\tD1\nS2\tD9\n", encoding="utf-8")
    new_sha = compute_samples_sha256(samples_path)
    run_git(remote, "add", "datasets/GSE229549/samples.tsv")
    run_git(remote, "commit", "-q", "-m", "v2 samples")
    v2_sha = run_git(remote, "rev-parse", "HEAD")

    # 1. Fresh-vs-stale classification refusal + multi-file update refusal
    assert gate.classify_pr_files(
        [{"filename": "papers/PMC1072/PMC10724693/sample_sheet_audits/bob-auditor.yaml", "status": "modified"}], 1, remote,
    ).kind == "sample_sheet_audit_update"
    assert gate.classify_pr_files(
        [
            {"filename": "papers/PMC1072/PMC10724693/sample_sheet_audits/bob-auditor.yaml", "status": "modified"},
            {"filename": "papers/PMC1072/PMC10724693/paper.yaml", "status": "modified"},
        ],
        2, remote,
    ).kind == "fail"

    # 2. PRs exercising every update-path & merge-time refusal
    gse111_sha = compute_samples_sha256(remote / "datasets" / "GSE111111" / "samples.tsv")
    h_other, p_other, f_other = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(samples_sha256=new_sha, contributor="carol-auditor", contributor_id=43003),
        pr_num=80, branch="f7-other", base_sha=v2_sha, author=("carol-auditor", 43003), status="modified",
    )
    h_ds, p_ds, f_ds = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(dataset_id="GSE111111", samples_sha256=gse111_sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=81, branch="f7-ds", base_sha=v2_sha, author=("bob-auditor", 42002), status="modified",
    )
    # Adder mismatch: PR claims bob-auditor, main commit bob_sha was added by carol-auditor in pulls_mismatch
    h_ok, p_ok, f_ok = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(samples_sha256=new_sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=82, branch="f7-ok", base_sha=v2_sha, author=("bob-auditor", 42002), status="modified",
    )
    # Fail verdict and filename dataset mismatch for merge-time stdlib re-checks
    h_fail_v, p_fail_v, f_fail_v = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/carol-auditor.yaml",
        _audit_payload(
            samples_sha256=new_sha, contributor="carol-auditor", contributor_id=43003,
            verdict="fail", checks_override={"sex_concordance": {"status": "fail", "n_checked": 2, "note": "bad"}},
            discrepancies=[{"field": "sex_concordance", "expected": "male", "observed": "female", "note": "mismatch"}],
        ),
        pr_num=83, branch="f7-fail-v", base_sha=v2_sha, author=("carol-auditor", 43003),
    )
    h_fn_ds, p_fn_ds, f_fn_ds = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/carol-auditor.GSE111111.yaml",
        _audit_payload(dataset_id="GSE229549", samples_sha256=new_sha, contributor="carol-auditor", contributor_id=43003),
        pr_num=84, branch="f7-fn-ds", base_sha=v2_sha, author=("carol-auditor", 43003),
    )

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    pulls = {base_sha: ("alice-curator", 101), bob_sha: ("bob-auditor", 42002), v2_sha: ("alice-curator", 101)}
    pulls_adder_mismatch = {base_sha: ("alice-curator", 101), bob_sha: ("carol-auditor", 43003), v2_sha: ("alice-curator", 101)}

    for pr_num, h_sha, pr_d, f_l, p_map, err_pat in (
        (80, h_other, p_other, f_other, pulls, "does not match"),
        (81, h_ds, p_ds, f_ds, pulls, "change dataset_id"),
        (82, h_ok, p_ok, f_ok, pulls_adder_mismatch, "different account"),
    ):
        api = _MultiPullGateAPI(clone, pr_d, f_l, f_l, p_map)
        chk = gate.run_check(api, clone, pr_num, "pull_request_target", remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage)
        assert chk is not None and chk["verdict"] == "fail", (pr_num, chk)
        with pytest.raises(gate.GateError, match=err_pat):
            gate.run_merge(api, clone, pr_num, h_sha, "pull_request_target", remote_url=str(remote), allow_local_remote=True, refresh_main=False)

    # Direct _sample_sheet_audit_main_side check for other contributor updating bob's file
    cls_80 = gate.classify_pr_files(f_other, 1, clone)
    v_80, r_80, _ = gate._sample_sheet_audit_main_side(
        _MultiPullGateAPI(clone, p_other, f_other, f_other, pulls),
        clone, cls_80, "carol-auditor", 43003, dataset_id="GSE229549", update=True,
    )
    assert v_80 == "fail" and any("another contributor" in x for x in r_80)

    # Direct main-side non-stale check (bypasses classify_pr_files)
    cls_u = gate.classify_pr_files(f_ok, 1, clone)
    (clone / "datasets" / "GSE229549" / "samples.tsv").write_bytes(
        subprocess.run(["git", "-C", str(clone), "show", f"{bob_sha}:datasets/GSE229549/samples.tsv"], capture_output=True, check=True).stdout
    )
    v_ns, r_ns, _ = gate._sample_sheet_audit_main_side(_MultiPullGateAPI(clone, p_ok, f_ok, f_ok, pulls), clone, cls_u, "bob-auditor", 42002, dataset_id="GSE229549", update=True)
    assert v_ns == "fail" and any("not stale" in x for x in r_ns)

    # Restore v2 samples in clone and verify merge-time stdlib re-checks refuse fail verdict & filename dataset mismatch
    (clone / "datasets" / "GSE229549" / "samples.tsv").write_text("sample_id\treplicate_unit_id\nS1\tD1\nS2\tD9\n", encoding="utf-8")
    for pr_num, h_sha, pr_d, f_l, err_pat in (
        (83, h_fail_v, p_fail_v, f_fail_v, "verdict must be 'pass'"),
        (84, h_fn_ds, p_fn_ds, f_fn_ds, "filename dataset_id"),
    ):
        api_m = _MultiPullGateAPI(clone, pr_d, f_l, f_l, pulls)
        with pytest.raises(gate.GateError, match=err_pat):
            gate.run_merge(api_m, clone, pr_num, h_sha, "pull_request_target", remote_url=str(remote), allow_local_remote=True, refresh_main=False)


@pytest.mark.parametrize("edit_kind", ["manifest_edit", "sheet_fix"])
def test_kan311_r5_f1_stored_audit_not_refused_after_later_auditor_edit(
    tmp_path: Path, edit_kind: str,
) -> None:
    repo = init_git_repo(tmp_path / "repo")
    pdir, samples_path = _make_paper_folder(repo, paper_contributor="alice-curator", dataset_id="GSE229549")
    ds_dir = samples_path.parent
    manifest_doc = {
        "schema_version": "0.1",
        "dataset_id": "GSE229549",
        "sources": [
            {
                "local_name": "samples.tsv",
                "kind": "contributor_sample_sheet",
                "url": None,
                "sha256": compute_samples_sha256(samples_path),
                "bytes": samples_path.stat().st_size,
            }
        ],
    }
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_doc, sort_keys=False), encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "-c", "user.name=dana-wrangler", "-c", "user.email=303+dana-wrangler@users.noreply.github.com", "commit", "-q", "-m", "initial")

    ap = _write_audit(
        pdir,
        _audit_payload(samples_sha256=compute_samples_sha256(samples_path), contributor="bob-auditor", contributor_id=42002),
    )
    run_git(repo, "add", "-A")
    run_git(repo, "-c", "user.name=bob-auditor", "-c", "user.email=42002+bob-auditor@users.noreply.github.com", "commit", "-q", "-m", "add bob audit")
    assert validate_paper_sample_sheet_audits(pdir) == []

    if edit_kind == "sheet_fix":
        samples_path.write_text(samples_path.read_text(encoding="utf-8") + "S3\tD3\tctrl\tfemale\tB2\n", encoding="utf-8")
        manifest_doc["sources"][0]["sha256"] = compute_samples_sha256(samples_path)
        manifest_doc["sources"][0]["bytes"] = samples_path.stat().st_size
    else:
        manifest_doc["expected_sample_count"] = 2
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_doc, sort_keys=False), encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "-c", "user.name=bob-auditor", "-c", "user.email=42002+bob-auditor@users.noreply.github.com", "commit", "-q", "-m", "bob fixes dataset later")

    assert validate_paper_sample_sheet_audits(pdir) == []
    stale_log: list[dict[str, str]] = []
    counts = count_sample_sheet_audits_by_login(repo / "papers", {pdir.resolve()}, stale_audits=stale_log)
    assert counts == {}
    assert len(stale_log) == 1 and stale_log[0]["dataset_id"] == "GSE229549"

    with pytest.raises(SelfAuditError, match="self-audit refused"):
        validate_sample_sheet_audit(pdir, ap)

    # Updating the audit after editing the dataset still refuses even with allow_stale=True.
    updated_payload = _audit_payload(
        samples_sha256=compute_samples_sha256(samples_path), contributor="bob-auditor", contributor_id=42002,
    )
    updated_payload["provenance"]["audited_at"] = "2026-12-13"
    ap.write_text(yaml.safe_dump(updated_payload, sort_keys=False), encoding="utf-8")
    run_git(repo, "add", str(ap.relative_to(repo)))
    run_git(repo, "-c", "user.name=bob-auditor", "-c", "user.email=42002+bob-auditor@users.noreply.github.com", "commit", "-q", "-m", "bob updates audit")
    errs_after = validate_paper_sample_sheet_audits(pdir)
    assert any("self-audit refused" in e for e in errs_after)


def test_kan311_r5_f4_human_pr_trailers_still_refuse_self_audit(tmp_path: Path) -> None:
    remote = init_git_repo(tmp_path / "remote")
    pdir, samples_path = _make_paper_folder(remote, paper_contributor="alice-curator", dataset_id="GSE229549")
    pdoc = yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
    pdoc["access_status"] = "open_access_reuse"
    (pdir / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
    run_git(remote, "add", "-A")
    run_git(remote, "commit", "-q", "-m", "base")
    base_sha = run_git(remote, "rev-parse", "HEAD")

    samples_path.write_text(samples_path.read_text(encoding="utf-8") + "S3\tD3\tctrl\tfemale\tB2\n", encoding="utf-8")
    run_git(remote, "add", "datasets/GSE229549/samples.tsv")
    run_git(
        remote, "commit", "-q", "-m",
        "tidy sheet\n\nA4B-Contributor-Id: 303\nA4B-Source-PR: #5\n",
    )
    mod_sha = run_git(remote, "rev-parse", "HEAD")
    cur_sha = compute_samples_sha256(samples_path)

    h_self, p_self, f_self = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/mallory-fixer.yaml",
        _audit_payload(samples_sha256=cur_sha, contributor="mallory-fixer", contributor_id=404),
        pr_num=91, branch="f4-self", base_sha=mod_sha, author=("mallory-fixer", 404),
    )
    h_ind, p_ind, f_ind = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/carol-auditor.yaml",
        _audit_payload(samples_sha256=cur_sha, contributor="carol-auditor", contributor_id=43003),
        pr_num=92, branch="f4-ind", base_sha=mod_sha, author=("carol-auditor", 43003),
    )

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    pulls = {base_sha: ("alice-curator", 101), mod_sha: ("mallory-fixer", 404)}

    api_self = _MultiPullGateAPI(clone, p_self, f_self, f_self, pulls)
    chk_self = gate.run_check(
        api_self, clone, 91, "pull_request_target",
        remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage,
    )
    assert chk_self is not None and chk_self["verdict"] == "fail"
    summary_self = gate.decode_summary(chk_self["summary_b64"])
    assert any("self-audit refused" in r for r in summary_self["reasons"])
    with pytest.raises(gate.GateError, match="self-audit refused"):
        gate.run_merge(
            api_self, clone, 91, h_self, "pull_request_target",
            remote_url=str(remote), allow_local_remote=True, refresh_main=False,
        )

    api_ind = _MultiPullGateAPI(clone, p_ind, f_ind, f_ind, pulls)
    chk_ind = gate.run_check(
        api_ind, clone, 92, "pull_request_target",
        remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage,
    )
    assert chk_ind is not None and chk_ind["verdict"] == "flag"


def _commit_with_ident(
    repo: Path,
    msg: str,
    *,
    author_name: str,
    author_email: str,
    committer_name: str | None = None,
    committer_email: str | None = None,
) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": committer_name or author_name,
        "GIT_COMMITTER_EMAIL": committer_email or author_email,
    }
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", msg], env=env, check=True)
    return run_git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("codeowners_text", "author_name", "author_email", "committer_name", "committer_email", "add_by_pr", "expected_ind"),
    [
        ("/src/ @Harlan144\n", "Harlan Stevens", "27825556+Harlan144@users.noreply.github.com", None, None, True, "merge"),
        ("/src/ @Harlan144\n", "Harlan Stevens", "27825556+Harlan144@users.noreply.github.com", "GitHub", "@".join(("noreply", "github.com")), True, "merge"),
        ("/src/ @alice-maint # lead\n/org/ @myorg/team\n", "Alice", "alice-maint@users.noreply.github.com", None, None, True, "merge"),
        ("/src/ @Harlan144\n", "Harlan Stevens", "27825556+Harlan144@users.noreply.github.com", None, None, False, "merge"),
        ("/src/ @Harlan144\n", "Test Bot", "user@example.org", None, None, True, "flag"),
        ("/src/ @Harlan144\n", "Harlan144", "user@example.org", None, None, True, "flag"),
        ("/src/ @Harlan144\n", "carol-fixer", "505+carol-fixer@users.noreply.github.com", "Harlan Stevens", "27825556+Harlan144@users.noreply.github.com", True, "flag"),
        ("/src/ @Harlan144\n", "bob-auditor", "42002+bob-auditor@users.noreply.github.com", "Harlan Stevens", "27825556+Harlan144@users.noreply.github.com", True, "fail"),
        ("/src/ @Harlan144\n", "Harlan Stevens", "27825556+Harlan144@users.noreply.github.com", "Other", "username@example.org", True, "flag"),
        ("/src/ @Harlan144\n", "Harlan Stevens", "9999999+Harlan144@users.noreply.github.com", None, None, True, "flag"),
        (None, "Harlan Stevens", "27825556+Harlan144@users.noreply.github.com", None, None, True, "flag"),
    ],
)
def test_kan342_item72a_direct_maintainer_commits_and_fail_closed_cases(
    tmp_path: Path,
    codeowners_text: str | None,
    author_name: str,
    author_email: str,
    committer_name: str | None,
    committer_email: str | None,
    add_by_pr: bool,
    expected_ind: str,
) -> None:
    remote = init_git_repo(tmp_path / "remote")
    if codeowners_text is not None:
        (remote / ".github").mkdir(exist_ok=True)
        (remote / ".github" / "CODEOWNERS").write_text(codeowners_text, encoding="utf-8")
    pdir, samples_path = _make_paper_folder(remote, paper_contributor="alice-curator", dataset_id="GSE229549")
    pdoc = yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
    pdoc["access_status"] = "open_access_reuse"
    (pdir / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
    run_git(remote, "add", "papers", *([".github"] if codeowners_text is not None else []))
    run_git(remote, "commit", "-q", "-m", "paper and codeowners")
    paper_sha = run_git(remote, "rev-parse", "HEAD")

    ds_dir = samples_path.parent
    manifest_doc = {
        "schema_version": "0.1",
        "dataset_id": "GSE229549",
        "sources": [{
            "local_name": "samples.tsv",
            "kind": "contributor_sample_sheet",
            "url": None,
            "sha256": compute_samples_sha256(samples_path),
            "bytes": samples_path.stat().st_size,
        }],
    }
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_doc, sort_keys=False), encoding="utf-8")
    run_git(remote, "add", "datasets")
    pulls: dict[str, tuple[str, int]] = {paper_sha: ("alice-curator", 101)}
    if add_by_pr:
        run_git(remote, "commit", "-q", "-m", "add dataset")
        ds_add_sha = run_git(remote, "rev-parse", "HEAD")
        pulls[ds_add_sha] = ("dana-wrangler", 303)
        samples_path.write_text(samples_path.read_text(encoding="utf-8") + "S3\tD3\tctrl\tfemale\tB2\n", encoding="utf-8")
        manifest_doc["sources"][0]["sha256"] = compute_samples_sha256(samples_path)
        manifest_doc["sources"][0]["bytes"] = samples_path.stat().st_size
        (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_doc, sort_keys=False), encoding="utf-8")
        run_git(remote, "add", "datasets")
        _commit_with_ident(
            remote,
            "direct sync commit",
            author_name=author_name,
            author_email=author_email,
            committer_name=committer_name,
            committer_email=committer_email,
        )
    else:
        _commit_with_ident(
            remote,
            "seed dataset by maintainer",
            author_name=author_name,
            author_email=author_email,
            committer_name=committer_name,
            committer_email=committer_email,
        )
    main_sha = run_git(remote, "rev-parse", "HEAD")
    cur_sha = compute_samples_sha256(samples_path)

    h_ind, p_ind, f_ind = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(samples_sha256=cur_sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=101, branch="kan342-ind", base_sha=main_sha, author=("bob-auditor", 42002),
    )
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    api_ind = _MultiPullGateAPI(clone, p_ind, f_ind, f_ind, pulls)
    chk_ind = gate.run_check(
        api_ind, clone, 101, "pull_request_target",
        remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage,
    )
    assert chk_ind is not None and chk_ind["verdict"] == expected_ind, chk_ind
    if expected_ind == "merge":
        res = gate.run_merge(
            api_ind, clone, 101, h_ind, "pull_request_target",
            remote_url=str(remote), allow_local_remote=True, refresh_main=False,
        )
        assert res["merged"] == "true"
    else:
        with pytest.raises(gate.GateError, match="could not be identified"):
            gate.run_merge(
                api_ind, clone, 101, h_ind, "pull_request_target",
                remote_url=str(remote), allow_local_remote=True, refresh_main=False,
            )


def test_kan342_item72a_maintainer_self_audit_trailers_symlink_and_bad_pr_refused(tmp_path: Path) -> None:
    remote = init_git_repo(tmp_path / "remote")
    (remote / ".github").mkdir(exist_ok=True)
    (remote / ".github" / "CODEOWNERS").write_text("/src/ @Harlan144\n", encoding="utf-8")
    pdir, samples_path = _make_paper_folder(remote, paper_contributor="alice-curator", dataset_id="GSE229549")
    pdoc = yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
    pdoc["access_status"] = "open_access_reuse"
    (pdir / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
    run_git(remote, "add", "papers", ".github")
    run_git(remote, "commit", "-q", "-m", "paper and codeowners")
    paper_sha = run_git(remote, "rev-parse", "HEAD")

    run_git(remote, "add", "datasets")
    run_git(remote, "commit", "-q", "-m", "add dataset")
    ds_sha = run_git(remote, "rev-parse", "HEAD")

    samples_path.write_text(samples_path.read_text(encoding="utf-8") + "S3\tD3\tctrl\tfemale\tB2\n", encoding="utf-8")
    run_git(remote, "add", "datasets")
    maint_sha = _commit_with_ident(
        remote, "maintainer hotfix",
        author_name="Harlan Stevens", author_email="Harlan144@users.noreply.github.com",
    )
    cur_sha = compute_samples_sha256(samples_path)

    # 1. Maintainer who made direct commit is still refused for self-audit
    h_self, p_self, f_self = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/harlan144.yaml",
        _audit_payload(samples_sha256=cur_sha, contributor="Harlan144", contributor_id=27825556),
        pr_num=102, branch="kan342-self", base_sha=maint_sha, author=("Harlan144", 27825556),
    )
    h_ind, p_ind, f_ind = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(samples_sha256=cur_sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=103, branch="kan342-ind", base_sha=maint_sha, author=("bob-auditor", 42002),
    )
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    pulls = {paper_sha: ("alice-curator", 101), ds_sha: ("dana-wrangler", 303)}

    api_self = _MultiPullGateAPI(clone, p_self, f_self, f_self, pulls)
    chk_self = gate.run_check(
        api_self, clone, 102, "pull_request_target",
        remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage,
    )
    assert chk_self is not None and chk_self["verdict"] == "fail"
    with pytest.raises(gate.GateError, match="self-audit refused"):
        gate.run_merge(
            api_self, clone, 102, h_self, "pull_request_target",
            remote_url=str(remote), allow_local_remote=True, refresh_main=False,
        )

    # 2. Forged/invalid bot PR on maint_sha must NOT fall back to maintainer exemption
    bad_bot_pr = {
        "user": {"login": gate.APP_BOT_LOGIN, "id": gate.APP_BOT_ID, "type": "Bot"},
        "base": {"ref": "main"},
        "head": {"ref": "not-batch-branch", "repo": {"full_name": "Harlan144/Agents4Bio"}},
    }
    api_bad_bot = _BatchAwareGateAPI(clone, p_ind, f_ind, f_ind, pulls, batch_commits={maint_sha: (555, bad_bot_pr)})
    chk_bad_bot = gate.run_check(
        api_bad_bot, clone, 103, "pull_request_target",
        remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage,
    )
    assert chk_bad_bot is not None and chk_bad_bot["verdict"] == "flag"

    # 3. Symlinked .github/CODEOWNERS pointing to a valid CODEOWNERS target fails closed
    sym_codeowners_target = tmp_path / "target_CODEOWNERS"
    sym_codeowners_target.write_text("* @Harlan144\n", encoding="utf-8")
    co_path = clone / ".github" / "CODEOWNERS"
    co_path.unlink()
    co_path.symlink_to(sym_codeowners_target)
    assert gate._load_codeowners_maintainers(clone) == frozenset()
    api_sym = _MultiPullGateAPI(clone, p_ind, f_ind, f_ind, pulls)
    chk_sym = gate.run_check(
        api_sym, clone, 103, "pull_request_target",
        remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage,
    )
    assert chk_sym is not None and chk_sym["verdict"] == "flag"
    with pytest.raises(gate.GateError, match="could not be identified"):
        gate.run_merge(
            api_sym, clone, 103, h_ind, "pull_request_target",
            remote_url=str(remote), allow_local_remote=True, refresh_main=False,
        )

    # 3b. Symlinked .github directory pointing to a directory containing CODEOWNERS fails closed
    sym_gh_target = tmp_path / "target_github_dir"
    sym_gh_target.mkdir()
    (sym_gh_target / "CODEOWNERS").write_text("* @Harlan144\n", encoding="utf-8")
    shutil.rmtree(clone / ".github")
    (clone / ".github").symlink_to(sym_gh_target, target_is_directory=True)
    assert gate._load_codeowners_maintainers(clone) == frozenset()
    api_sym_dir = _MultiPullGateAPI(clone, p_ind, f_ind, f_ind, pulls)
    chk_sym_dir = gate.run_check(
        api_sym_dir, clone, 103, "pull_request_target",
        remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage,
    )
    assert chk_sym_dir is not None and chk_sym_dir["verdict"] == "flag"
    with pytest.raises(gate.GateError, match="could not be identified"):
        gate.run_merge(
            api_sym_dir, clone, 103, h_ind, "pull_request_target",
            remote_url=str(remote), allow_local_remote=True, refresh_main=False,
        )

    # 4. Direct maintainer commit with A4B contributor trailer fails closed
    remote_tr = init_git_repo(tmp_path / "remote_tr")
    (remote_tr / ".github").mkdir(exist_ok=True)
    (remote_tr / ".github" / "CODEOWNERS").write_text("/src/ @Harlan144\n", encoding="utf-8")
    pdir_tr, samples_tr = _make_paper_folder(remote_tr, paper_contributor="alice-curator", dataset_id="GSE229549")
    pdoc_tr = yaml.safe_load((pdir_tr / "paper.yaml").read_text(encoding="utf-8"))
    pdoc_tr["access_status"] = "open_access_reuse"
    (pdir_tr / "paper.yaml").write_text(yaml.safe_dump(pdoc_tr, sort_keys=False), encoding="utf-8")
    run_git(remote_tr, "add", "-A")
    run_git(remote_tr, "commit", "-q", "-m", "base")
    base_tr = run_git(remote_tr, "rev-parse", "HEAD")

    samples_tr.write_text(samples_tr.read_text(encoding="utf-8") + "S3\tD3\tctrl\tfemale\tB2\n", encoding="utf-8")
    run_git(remote_tr, "add", "datasets")
    tr_sha = _commit_with_ident(
        remote_tr, "sync\n\nA4B-Contributor-Id: 303\nA4B-Source-PR: #5\n",
        author_name="Harlan Stevens", author_email="27825556+Harlan144@users.noreply.github.com",
    )
    sha_tr = compute_samples_sha256(samples_tr)
    _, p_tr, f_tr = _stage_audit_pr(
        remote_tr, pdir_tr, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(samples_sha256=sha_tr, contributor="bob-auditor", contributor_id=42002),
        pr_num=104, branch="kan342-tr", base_sha=tr_sha, author=("bob-auditor", 42002),
    )
    clone_tr = tmp_path / "clone_tr"
    subprocess.run(["git", "clone", "-q", str(remote_tr), str(clone_tr)], check=True)
    api_tr = _MultiPullGateAPI(clone_tr, p_tr, f_tr, f_tr, {base_tr: ("alice-curator", 101)})
    chk_tr = gate.run_check(
        api_tr, clone_tr, 104, "pull_request_target",
        remote_url=str(remote_tr), allow_local_remote=True, stage_runner=_stub_ssa_stage,
    )
    assert chk_tr is not None and chk_tr["verdict"] == "flag"


@pytest.mark.parametrize("pr_kind", ["rebase_merged", "unmerged"])
def test_kan342_item72a_rebase_merged_and_unmerged_prs_never_fallback_to_maintainer(
    tmp_path: Path, pr_kind: str,
) -> None:
    remote = init_git_repo(tmp_path / "remote")
    (remote / ".github").mkdir(exist_ok=True)
    (remote / ".github" / "CODEOWNERS").write_text("* @Harlan144\n", encoding="utf-8")
    pdir, samples_path = _make_paper_folder(remote, paper_contributor="alice-curator", dataset_id="GSE229549")
    pdoc = yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
    pdoc["access_status"] = "open_access_reuse"
    (pdir / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
    run_git(remote, "add", "papers", ".github")
    run_git(remote, "commit", "-q", "-m", "paper and codeowners")
    paper_sha = run_git(remote, "rev-parse", "HEAD")

    ds_dir = samples_path.parent
    manifest_doc = {
        "schema_version": "0.1",
        "dataset_id": "GSE229549",
        "sources": [{
            "local_name": "samples.tsv",
            "kind": "contributor_sample_sheet",
            "url": None,
            "sha256": compute_samples_sha256(samples_path),
            "bytes": samples_path.stat().st_size,
        }],
    }
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_doc, sort_keys=False), encoding="utf-8")
    run_git(remote, "add", "datasets")
    run_git(remote, "commit", "-q", "-m", "add dataset")
    ds_add_sha = run_git(remote, "rev-parse", "HEAD")

    samples_path.write_text(samples_path.read_text(encoding="utf-8") + "S3\tD3\tctrl\tfemale\tB2\n", encoding="utf-8")
    manifest_doc["sources"][0]["sha256"] = compute_samples_sha256(samples_path)
    manifest_doc["sources"][0]["bytes"] = samples_path.stat().st_size
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_doc, sort_keys=False), encoding="utf-8")
    run_git(remote, "add", "datasets")
    commit1_sha = _commit_with_ident(
        remote, "forged dataset edit in PR",
        author_name="Harlan Stevens",
        author_email="27825556+Harlan144@users.noreply.github.com",
        committer_name="GitHub",
        committer_email="@".join(("noreply", "github.com")),
    )
    if pr_kind == "rebase_merged":
        (remote / "README.md").write_text("# updated\n", encoding="utf-8")
        run_git(remote, "add", "README.md")
        run_git(remote, "commit", "-q", "-m", "second commit in rebase PR")
        commit2_sha = run_git(remote, "rev-parse", "HEAD")
        pr_record = {
            "number": 77,
            "merged_at": "2026-12-01T00:00:00Z",
            "merge_commit_sha": commit2_sha,
            "user": {"login": "bob-auditor", "id": 42002},
        }
        base_sha = commit2_sha
    else:
        pr_record = {
            "number": 78,
            "merged_at": None,
            "merge_commit_sha": None,
            "user": {"login": "bob-auditor", "id": 42002},
        }
        base_sha = commit1_sha

    cur_sha = compute_samples_sha256(samples_path)
    h_ind, p_ind, f_ind = _stage_audit_pr(
        remote, pdir, "sample_sheet_audits/bob-auditor.yaml",
        _audit_payload(samples_sha256=cur_sha, contributor="bob-auditor", contributor_id=42002),
        pr_num=105, branch="kan342-pr-guard", base_sha=base_sha, author=("bob-auditor", 42002),
    )
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    pulls = {paper_sha: ("alice-curator", 101), ds_add_sha: ("dana-wrangler", 303)}

    class _RawPullGateAPI(_MultiPullGateAPI):
        def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
            if commit_sha == commit1_sha:
                return [pr_record]
            return super().list_commit_pulls(commit_sha)

    api = _RawPullGateAPI(clone, p_ind, f_ind, f_ind, pulls)
    chk = gate.run_check(
        api, clone, 105, "pull_request_target",
        remote_url=str(remote), allow_local_remote=True, stage_runner=_stub_ssa_stage,
    )
    assert chk is not None and chk["verdict"] == "flag", chk
    with pytest.raises(gate.GateError, match="could not be identified"):
        gate.run_merge(
            api, clone, 105, h_ind, "pull_request_target",
            remote_url=str(remote), allow_local_remote=True, refresh_main=False,
        )
