"""KAN-142: the static check reports an absent source file as not run, not as an error."""

from __future__ import annotations

from pathlib import Path
import shutil
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DS = REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))

import pytest
import yaml

from a4b.checker import check_dataset_dir, parse_dataset_to_tables
from a4b.cli import main

NOT_RUN = "not_run: source_sha256[sample_sheet.tsv]: file not present or not readable, checksum not verified"


def _copy_without_fixtures(tmp_path: Path) -> Path:
    ds = tmp_path / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds, ignore=shutil.ignore_patterns("fixtures"))
    return ds


def _source_errors(res) -> list[str]:
    return [e for e in res.hard_errors if "source input file" in e or "SHA256" in e]


def test_static_absent_no_input_dir_is_not_run(tmp_path):
    ds = _copy_without_fixtures(tmp_path)
    res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT / "examples", static_only=True)
    assert res.passed, res.hard_errors
    assert NOT_RUN in res.not_run
    assert NOT_RUN in res.soft_flags


def test_static_present_mismatch_is_error(tmp_path):
    ds = _copy_without_fixtures(tmp_path)
    shutil.copytree(DEMO_DS / "fixtures", ds / "fixtures")
    (ds / "fixtures" / "sample_sheet.tsv").write_text("tampered\n")
    res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT / "examples", static_only=True)
    assert not res.passed
    assert any("SHA256 mismatch on sample_sheet.tsv" in e for e in res.hard_errors)


def test_static_explicit_input_dir_absent_is_error(tmp_path):
    ds = _copy_without_fixtures(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    res, _ = check_dataset_dir(ds, input_dir=empty, repo_root=REPO_ROOT / "examples", static_only=True)
    assert not res.passed
    assert any("Missing source input file: sample_sheet.tsv" in e for e in res.hard_errors)
    assert NOT_RUN not in res.not_run


def test_executed_absent_is_error(tmp_path):
    ds = _copy_without_fixtures(tmp_path)
    res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT / "examples", execute_untrusted=True)
    assert not res.passed
    assert any("Missing source input file: sample_sheet.tsv" in e for e in res.hard_errors)


def test_demo_static_unchanged():
    res, _ = check_dataset_dir(DEMO_DS, repo_root=REPO_ROOT / "examples", static_only=True)
    assert res.passed, res.hard_errors
    assert _source_errors(res) == []
    assert not any(n.startswith("not_run: source_sha256") for n in res.not_run)


def _demo_with_unread_absent_source(tmp_path: Path) -> Path:
    ds = tmp_path / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds)
    man = yaml.safe_load((ds / "manifest.yaml").read_text())
    man["sources"].append(
        {"url": "https://example.org/GSE_DEMO_01/extra.tsv", "local_name": "extra.tsv", "sha256": "0" * 64, "bytes": 1}
    )
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False))
    return ds


def test_check_without_static_only_flag_fails_on_absent_source(tmp_path):
    ds = _demo_with_unread_absent_source(tmp_path)
    res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT / "examples")
    assert not res.passed
    assert any("Missing source input file: extra.tsv" in e for e in res.hard_errors)


def test_parse_dataset_to_tables_fails_on_absent_unread_source(tmp_path):
    ds = _demo_with_unread_absent_source(tmp_path)
    with pytest.raises(ValueError, match="Missing source input file: extra.tsv"):
        parse_dataset_to_tables(ds, tmp_path / "tables", execute_untrusted=True)
    assert not (tmp_path / "tables" / "tables_record.json").exists()


@pytest.mark.parametrize("extra", [[], ["--input-dir", "fixtures"]])
@pytest.mark.parametrize("cmd", ["parse-dataset", "run-dataset"])
def test_result_producing_cli_fails_on_absent_unread_source(tmp_path, cmd, extra):
    ds = _demo_with_unread_absent_source(tmp_path)
    extra = [str(ds / e) if e == "fixtures" else e for e in extra]
    out = ["--tables-dir", str(tmp_path / "tables")] if cmd == "parse-dataset" else ["--out-dir", str(tmp_path / "out")]
    with pytest.raises(ValueError, match="Missing source input file: extra.tsv"):
        main([cmd, str(ds), *out, *extra, "--i-wrote-this-adapter"])


def test_cli_static_only_passes_and_plain_check_fails(tmp_path, capsys):
    ds = _demo_with_unread_absent_source(tmp_path)
    assert main(["check-dataset", str(ds), "--static-only"]) == 0
    assert "source_sha256[extra.tsv]" in capsys.readouterr().out
    assert main(["check-dataset", str(ds)]) == 1


def test_broken_symlink_is_not_run_in_static_check(tmp_path):
    ds = _copy_without_fixtures(tmp_path)
    (ds / "fixtures").mkdir()
    (ds / "fixtures" / "sample_sheet.tsv").symlink_to(tmp_path / "nowhere")
    res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT / "examples", static_only=True)
    assert res.passed, res.hard_errors
    assert NOT_RUN in res.not_run
