"""KAN-124: reviewed adapter libraries, manifest tools_used declaration, ast_guard hygiene scope, and count-tools CLI."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys
from typing import Any

import anndata as ad
import jsonschema
import openpyxl
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import verify_ci_lockfile as vcl  # noqa: E402
from a4b import ast_guard  # noqa: E402
from a4b.ast_guard import (  # noqa: E402
    BASELINE_REVIEWED_PACKAGES,
    DECLARED_REQUIRED_LIBRARIES,
    REVIEWED_LIBRARIES,
    count_declared_tools,
    lint_adapter_ast,
    parse_sandbox_reviewed_libraries,
    validate_manifest_tools_used,
)
from a4b.checker import (  # noqa: E402
    AdapterConfigError,
    CheckResult,
    _undeclared_reads,
    check_dataset_dir,
    hash_tables,
    load_adapter_limits,
    load_dataset_docs,
    parse_dataset_to_tables,
)
from a4b.cli import main  # noqa: E402
from a4b.data_fetch import DataFetchError, fetch_manifest_archive_members  # noqa: E402
from a4b.schema_validator import load_and_validate  # noqa: E402

DEMO_DS = REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01"
MANIFEST_SCHEMA_PATH = REPO_ROOT / "schema" / "v0.1" / "dataset_manifest.schema.json"
SANDBOX_DEF = REPO_ROOT / "hpc" / "a4b_sandbox.def"
LOCKFILE_PATH = REPO_ROOT / "requirements" / "ci-datasets-lock.txt"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _base_manifest(dataset_id: str = "GSE_TOOLS_01") -> dict[str, Any]:
    doc = yaml.safe_load((DEMO_DS / "manifest.yaml").read_text(encoding="utf-8"))
    doc["dataset_id"] = dataset_id
    return doc


def _copy_demo_with_dataset_id(dst: Path, dataset_id: str = "GSE_TOOLS_01") -> Path:
    shutil.copytree(DEMO_DS, dst)
    man = yaml.safe_load((dst / "manifest.yaml").read_text(encoding="utf-8"))
    man["dataset_id"] = dataset_id
    (dst / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    cdir = dst / "contrasts"
    cfile = cdir / "rapa_vs_veh_liver.yaml"
    cdoc = yaml.safe_load(cfile.read_text(encoding="utf-8"))
    cdoc["dataset_id"] = dataset_id
    cdoc["contrast_id"] = f"{dataset_id}.rapa_vs_veh_liver"
    cdoc["donor_pool_id"] = f"{dataset_id}_mouse_cohort_1"
    cdoc["shared_control_group_id"] = f"{dataset_id}_vehicle_liver"
    cfile.write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    return dst


def test_reviewed_library_allowlist_aligns_with_sandbox_def_and_lockfile() -> None:
    sandbox_pins = parse_sandbox_reviewed_libraries(SANDBOX_DEF)
    assert set(sandbox_pins) == set(REVIEWED_LIBRARIES)
    assert BASELINE_REVIEWED_PACKAGES == {"numpy", "pandas", "scipy"}
    assert set(DECLARED_REQUIRED_LIBRARIES) == set(REVIEWED_LIBRARIES) - BASELINE_REVIEWED_PACKAGES

    summary = vcl.verify_lockfile(
        LOCKFILE_PATH,
        REPO_ROOT / "pyproject.toml",
        extras=("datasets",),
        include_build_system=True,
    )
    locked = summary["_pinned"]
    for pkg, ver in sandbox_pins.items():
        assert pkg in locked
        assert locked[pkg][0] == ver


def test_ast_guard_docstring_documents_hygiene_scope_and_sandbox_boundary() -> None:
    doc = " ".join((ast_guard.__doc__ or "").lower().split())
    assert "hygiene" in doc
    assert "never a security boundary" in doc
    assert "container" in doc
    for token in ("socket", "urllib", "requests", "http", "subprocess", "os.system", "pty", "eval", "exec", "ctypes"):
        assert token in doc, f"Missing {token!r} in ast_guard module docstring"


def test_manifest_schema_tools_used_validation_and_backward_compatibility() -> None:
    schema = json.loads(MANIFEST_SCHEMA_PATH.read_text(encoding="utf-8"))

    # Backward compatibility: existing manifests without tools_used stay valid.
    for man_path in (
        DEMO_DS / "manifest.yaml",
        REPO_ROOT / "datasets" / "GSE229549" / "manifest.yaml",
        REPO_ROOT / "datasets" / "GSE229552" / "manifest.yaml",
    ):
        doc = yaml.safe_load(man_path.read_text(encoding="utf-8"))
        assert "tools_used" not in doc
        assert load_and_validate(doc, "dataset_manifest.schema.json", REPO_ROOT) == []
        jsonschema.validate(doc, schema)
        assert validate_manifest_tools_used(doc) == []

    # Valid tools_used declarations including PEP 440 pre/post/epoch/local versions.
    valid_doc = _base_manifest()
    valid_doc["tools_used"] = [
        {"name": "openpyxl", "version": "3.1.5"},
        {"name": "anndata", "version": "0.14.0"},
        {"name": "scikit-learn", "version": "1.10.0"},
        {"name": "statsmodels", "version": "0.15.0.post1"},
        {"name": "pyarrow", "version": "1!26.0.1rc1+cpu"},
    ]
    assert load_and_validate(valid_doc, "dataset_manifest.schema.json", REPO_ROOT) == []
    jsonschema.validate(valid_doc, schema)
    assert validate_manifest_tools_used(valid_doc) == []

    # Invalid schema payloads fail loudly.
    bad_schema_cases = [
        "openpyxl",
        [{"name": "openpyxl"}],
        [{"name": "", "version": "3.1.5"}],
        [{"name": "../openpyxl", "version": "3.1.5"}],
        [{"name": "openpyxl", "version": ""}],
        [{"name": "openpyxl", "version": "*"}],
        [{"name": "openpyxl", "version": "latest"}],
        [{"name": "openpyxl", "version": ">=3.1.0"}],
        [{"name": "openpyxl", "version": "==3.1.5"}],
        [{"name": "openpyxl", "version": "3.1.5; rm -rf /"}],
        [{"name": "openpyxl", "version": "3.1.5", "extra": "bad"}],
    ]
    for bad_val in bad_schema_cases:
        bad_doc = {**_base_manifest(), "tools_used": bad_val}
        assert load_and_validate(bad_doc, "dataset_manifest.schema.json", REPO_ROOT) != [], bad_val
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad_doc, schema)

    # Unreviewed or duplicate libraries fail validate_manifest_tools_used loudly.
    unreviewed_doc = {**_base_manifest(), "tools_used": [{"name": "biopython", "version": "1.84"}]}
    assert load_and_validate(unreviewed_doc, "dataset_manifest.schema.json", REPO_ROOT) == []
    errs_unrev = validate_manifest_tools_used(unreviewed_doc)
    assert any("UNREVIEWED_TOOL" in e and "biopython" in e for e in errs_unrev), errs_unrev

    dup_doc = {
        **_base_manifest(),
        "tools_used": [
            {"name": "openpyxl", "version": "3.1.5"},
            {"name": "openpyxl", "version": "3.1.5"},
        ],
    }
    errs_dup = validate_manifest_tools_used(dup_doc)
    assert any("DUPLICATE_TOOL" in e and "openpyxl" in e for e in errs_dup), errs_dup


def test_lint_adapter_ast_allows_declared_reviewed_libraries_and_rejects_undeclared_or_unreviewed() -> None:
    openpyxl_code = (
        "import openpyxl\n"
        "from openpyxl.utils import get_column_letter\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    wb = openpyxl.load_workbook(f'{input_dir}/book.xlsx', read_only=True, data_only=True)\n"
        "    ws = wb['Sheet1']\n"
        "    _ = get_column_letter(1)\n"
        "    wb.close()\n"
        "    return ws, ws\n"
    )
    assert lint_adapter_ast(openpyxl_code, tools_used=[{"name": "openpyxl", "version": "3.1.5"}]) == []

    undeclared_errs = lint_adapter_ast(openpyxl_code)
    assert any("UNDECLARED_TOOL" in e and "openpyxl" in e for e in undeclared_errs), undeclared_errs

    anndata_code = (
        "import anndata as ad\n"
        "from anndata import read_h5ad\n"
        "def load_dataset(input_dir):\n"
        "    a1 = ad.read_h5ad(f'{input_dir}/a.h5ad')\n"
        "    a2 = read_h5ad(f'{input_dir}/b.h5ad')\n"
        "    return a1.obs, a2.to_df()\n"
    )
    assert lint_adapter_ast(anndata_code, tools_used=[{"name": "anndata", "version": "0.14.0"}]) == []
    assert any("UNDECLARED_TOOL" in e and "anndata" in e for e in lint_adapter_ast(anndata_code))

    other_declared_cases = [
        (
            [{"name": "h5py", "version": "3.16.0"}],
            "import h5py\ndef load_dataset(d):\n    f = h5py.File(f'{d}/x.h5', 'r')\n    f.close()\n    return d, d\n",
        ),
        (
            [{"name": "pyarrow", "version": "26.0.1"}],
            "import pyarrow.parquet as pq\ndef load_dataset(d):\n    tbl = pq.read_table(f'{d}/x.parquet')\n    return tbl.to_pandas(), d\n",
        ),
        (
            [{"name": "zarr", "version": "3.4.2"}],
            "import zarr\ndef load_dataset(d):\n    g = zarr.open_group(f'{d}/x.zarr', mode='r')\n    return g, d\n",
        ),
        (
            [{"name": "statsmodels", "version": "0.15.0"}],
            "import statsmodels.api as sm\nfrom statsmodels.stats.multitest import multipletests\ndef load_dataset(d):\n    return sm.OLS, multipletests\n",
        ),
        (
            [{"name": "scikit-learn", "version": "1.10.0"}],
            "from sklearn.decomposition import PCA\ndef load_dataset(d):\n    return PCA(n_components=2), d\n",
        ),
    ]
    for tools, code in other_declared_cases:
        assert lint_adapter_ast(code, tools_used=tools) == [], f"Failed for {tools}"
        assert any("UNDECLARED_TOOL" in e for e in lint_adapter_ast(code)), f"Expected UNDECLARED_TOOL for {tools}"

    unreviewed_code = "import polars as pl\ndef load_dataset(d):\n    return pl.DataFrame(), None\n"
    unrev_errs = lint_adapter_ast(unreviewed_code)
    assert any("UNREVIEWED_TOOL" in e and "polars" in e for e in unrev_errs), unrev_errs


@pytest.mark.parametrize(
    "bad_code",
    [
        "import socket\nimport openpyxl\ndef load_dataset(d):\n    return socket.socket(), None\n",
        "import urllib.request\nimport openpyxl\ndef load_dataset(d):\n    return urllib.request.urlopen('https://example.org'), None\n",
        "import requests\nimport openpyxl\ndef load_dataset(d):\n    return requests.get('https://example.org'), None\n",
        "import http.client\nimport openpyxl\ndef load_dataset(d):\n    return http.client.HTTPSConnection('example.org'), None\n",
        "import subprocess\nimport openpyxl\ndef load_dataset(d):\n    return subprocess.run(['ls']), None\n",
        "import os\nimport openpyxl\ndef load_dataset(d):\n    return os.system('id'), None\n",
        "import pty\nimport openpyxl\ndef load_dataset(d):\n    return pty.spawn(['sh']), None\n",
        "import ctypes\nimport openpyxl\ndef load_dataset(d):\n    return ctypes.CDLL(None), None\n",
        "import openpyxl\ndef load_dataset(d):\n    return eval('1+1'), None\n",
        "import openpyxl\ndef load_dataset(d):\n    exec('x=1')\n    return d, d\n",
        "import openpyxl\ndef load_dataset(d):\n    return open('/tmp/outside.txt', 'w').write('x'), None\n",
        "import openpyxl\nimport pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    df.to_csv('/tmp/outside.csv')\n    return df, df\n",
        "import openpyxl\ndef load_dataset(d):\n    wb = openpyxl.load_workbook(f'{d}/b.xlsx')\n    wb.save('/tmp/outside.xlsx')\n    return wb, wb\n",
        "import openpyxl\nfrom pandas import DataFrame as openpyxl\ndef load_dataset(d):\n    return openpyxl.load_workbook(f'{d}/b.xlsx'), None\n",
    ],
)
def test_hygiene_blocks_network_subprocess_eval_ctypes_and_outside_writes_even_with_declared_tools(bad_code: str) -> None:
    errs = lint_adapter_ast(bad_code, tools_used=[{"name": "openpyxl", "version": "3.1.5"}])
    assert errs, f"Expected AST hygiene error for:\n{bad_code}"


def test_checker_passes_declared_openpyxl_and_anndata_adapters_end_to_end(tmp_path: Path) -> None:
    # 1. End-to-end Excel workbook adapter using openpyxl declared in tools_used.
    ds_xlsx = _copy_demo_with_dataset_id(tmp_path / "GSE_XLSX_01", "GSE_XLSX_01")
    counts_df = pd.read_csv(ds_xlsx / "fixtures" / "raw_counts.tsv", sep="\t")
    (ds_xlsx / "fixtures" / "raw_counts.tsv").unlink()

    xlsx_path = ds_xlsx / "fixtures" / "raw_counts.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Counts"
    ws.append(list(counts_df.columns))
    for row in counts_df.itertuples(index=False, name=None):
        ws.append(list(row))
    wb.save(xlsx_path)
    wb.close()

    man_xlsx = yaml.safe_load((ds_xlsx / "manifest.yaml").read_text(encoding="utf-8"))
    xlsx_bytes = xlsx_path.read_bytes()
    man_xlsx["sources"] = [
        man_xlsx["sources"][0],
        {
            "url": "https://example.org/GSE_XLSX_01/raw_counts.xlsx",
            "local_name": "raw_counts.xlsx",
            "sha256": _sha256_bytes(xlsx_bytes),
            "bytes": len(xlsx_bytes),
        },
    ]
    man_xlsx["tools_used"] = [
        {"name": "openpyxl", "version": "3.1.5"},
        {"name": "pandas", "version": "3.1.2"},
    ]
    (ds_xlsx / "manifest.yaml").write_text(yaml.safe_dump(man_xlsx, sort_keys=False), encoding="utf-8")

    xlsx_parse = (
        "import openpyxl\n"
        "import pandas as pd\n"
        "from a4b import sdk\n\n"
        "def load_dataset(input_dir):\n"
        "    samples_df = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    wb = openpyxl.load_workbook(f'{input_dir}/raw_counts.xlsx', read_only=True, data_only=True)\n"
        "    try:\n"
        "        rows = list(wb['Counts'].iter_rows(values_only=True))\n"
        "    finally:\n"
        "        wb.close()\n"
        "    counts_raw = pd.DataFrame(rows[1:], columns=list(rows[0]))\n"
        "    raw_ids = counts_raw['gene_symbol'].astype(str).str.strip()\n"
        "    mapping, _ = sdk.map_features(raw_ids, taxon='NCBITaxon:10090')\n"
        "    counts_raw['feature_id'] = raw_ids.map(mapping)\n"
        "    matrix_df = counts_raw.drop(columns=['gene_symbol']).set_index('feature_id')\n"
        "    return samples_df, matrix_df\n"
    )
    (ds_xlsx / "parse.py").write_text(xlsx_parse, encoding="utf-8")

    res_xlsx, loaded = check_dataset_dir(ds_xlsx, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_xlsx.passed, res_xlsx.hard_errors
    assert loaded is not None
    rec_xlsx = parse_dataset_to_tables(ds_xlsx, tmp_path / "tables_xlsx", repo_root=REPO_ROOT, execute_untrusted=True)
    assert rec_xlsx["dataset_id"] == "GSE_XLSX_01"

    # Removing tools_used fails loudly with UNDECLARED_TOOL.
    del man_xlsx["tools_used"]
    (ds_xlsx / "manifest.yaml").write_text(yaml.safe_dump(man_xlsx, sort_keys=False), encoding="utf-8")
    res_undecl, _ = check_dataset_dir(ds_xlsx, repo_root=REPO_ROOT, execute_untrusted=False)
    assert not res_undecl.passed
    assert any("UNDECLARED_TOOL" in e and "openpyxl" in e for e in res_undecl.hard_errors), res_undecl.hard_errors

    # Declaring an unreviewed library in tools_used fails loudly with UNREVIEWED_TOOL.
    man_xlsx["tools_used"] = [{"name": "biopython", "version": "1.84"}]
    (ds_xlsx / "manifest.yaml").write_text(yaml.safe_dump(man_xlsx, sort_keys=False), encoding="utf-8")
    res_unrev, _ = check_dataset_dir(ds_xlsx, repo_root=REPO_ROOT, execute_untrusted=False)
    assert not res_unrev.passed
    assert any("UNREVIEWED_TOOL" in e and "biopython" in e for e in res_unrev.hard_errors), res_unrev.hard_errors

    # 2. End-to-end AnnData (.h5ad) adapter using anndata declared in tools_used.
    ds_h5ad = _copy_demo_with_dataset_id(tmp_path / "GSE_H5AD_01", "GSE_H5AD_01")
    samples_tbl = pd.read_csv(ds_h5ad / "fixtures" / "sample_sheet.tsv", sep="\t").set_index("sample_id")
    samples_tbl.index = samples_tbl.index.astype(str)
    counts_mat = counts_df.set_index("gene_symbol")
    adata = ad.AnnData(
        X=counts_mat.T.to_numpy(dtype="int64"),
        obs=samples_tbl.loc[list(counts_mat.columns)],
        var=pd.DataFrame(index=counts_mat.index.astype(str)),
    )
    h5ad_path = ds_h5ad / "fixtures" / "counts.h5ad"
    adata.write_h5ad(h5ad_path)
    (ds_h5ad / "fixtures" / "sample_sheet.tsv").unlink()
    (ds_h5ad / "fixtures" / "raw_counts.tsv").unlink()

    man_h5ad = yaml.safe_load((ds_h5ad / "manifest.yaml").read_text(encoding="utf-8"))
    h5ad_bytes = h5ad_path.read_bytes()
    man_h5ad["sources"] = [
        {
            "url": "https://example.org/GSE_H5AD_01/counts.h5ad",
            "local_name": "counts.h5ad",
            "sha256": _sha256_bytes(h5ad_bytes),
            "bytes": len(h5ad_bytes),
        }
    ]
    man_h5ad["tools_used"] = [{"name": "anndata", "version": "0.14.0"}]
    (ds_h5ad / "manifest.yaml").write_text(yaml.safe_dump(man_h5ad, sort_keys=False), encoding="utf-8")

    h5ad_parse = (
        "import anndata\n"
        "from a4b import sdk\n\n"
        "def load_dataset(input_dir):\n"
        "    adata = anndata.read_h5ad(f'{input_dir}/counts.h5ad')\n"
        "    samples_df = adata.obs.reset_index().rename(columns={'index': 'sample_id'})\n"
        "    if 'sample_id' not in samples_df.columns:\n"
        "        samples_df['sample_id'] = list(adata.obs_names)\n"
        "    df = adata.to_df().T\n"
        "    mapping, _ = sdk.map_features(list(df.index), taxon='NCBITaxon:10090')\n"
        "    df.index = [mapping[str(g)] for g in df.index]\n"
        "    return samples_df, df\n"
    )
    (ds_h5ad / "parse.py").write_text(h5ad_parse, encoding="utf-8")
    res_h5ad, _ = check_dataset_dir(ds_h5ad, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_h5ad.passed, res_h5ad.hard_errors


def test_lint_ast_cli_respects_manifest_tools_used(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ds_dir = tmp_path / "DS_CLI"
    ds_dir.mkdir()
    man = _base_manifest("DS_CLI")
    man["tools_used"] = [{"name": "openpyxl", "version": "3.1.5"}]
    (ds_dir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    parse_py = ds_dir / "parse.py"
    parse_py.write_text(
        "import openpyxl\ndef load_dataset(d):\n    wb = openpyxl.load_workbook(f'{d}/a.xlsx')\n    return wb, wb\n",
        encoding="utf-8",
    )

    assert main(["lint-ast", str(parse_py)]) == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True

    standalone = tmp_path / "standalone_parse.py"
    standalone.write_text(parse_py.read_text(encoding="utf-8"), encoding="utf-8")
    assert main(["lint-ast", str(standalone)]) == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["passed"] is False
    assert any("UNDECLARED_TOOL" in e for e in out_fail["errors"])

    assert main(["lint-ast", str(standalone), "--manifest", str(ds_dir / "manifest.yaml")]) == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True


def test_count_tools_cli_counts_and_fails_loudly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ds_root = tmp_path / "datasets"
    ds_root.mkdir()

    # Empty datasets root works cleanly.
    assert main(["count-tools", "--datasets-root", str(ds_root), "--json"]) == 0
    empty_out = json.loads(capsys.readouterr().out)
    assert empty_out["n_datasets"] == 0
    assert empty_out["counts"] == {}

    # Populate three valid datasets: two with tools_used (including sklearn alias), one without tools_used.
    for ds_id, tools in [
        ("DS_A", [{"name": "openpyxl", "version": "3.1.5"}, {"name": "pandas", "version": "3.1.2"}]),
        ("DS_B", [{"name": "openpyxl", "version": "3.1.5"}, {"name": "sklearn", "version": "1.10.0"}]),
        ("DS_C", None),
    ]:
        d = ds_root / ds_id
        d.mkdir()
        man = _base_manifest(ds_id)
        if tools is not None:
            man["tools_used"] = tools
        (d / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    assert main(["count-tools", "--datasets-root", str(ds_root), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["n_datasets"] == 3
    assert payload["n_datasets_with_tools"] == 2
    assert payload["total_tool_declarations"] == 4
    assert payload["counts"] == {"openpyxl": 2, "pandas": 1, "scikit-learn": 1}
    assert payload["versions"]["openpyxl"] == {"3.1.5": 2}

    assert main(["count-tools", "--datasets-root", str(ds_root)]) == 0
    human = capsys.readouterr().out
    assert "Datasets scanned: 3 (2 declaring tools_used, 4 total declarations)" in human
    assert "openpyxl: 2 [3.1.5 (2)]" in human
    assert "scikit-learn: 1 [1.10.0 (1)]" in human

    # Real repo datasets/ passes count-tools cleanly.
    repo_summary = count_declared_tools(REPO_ROOT / "datasets", repo_root=REPO_ROOT)
    assert repo_summary["n_datasets"] >= 2

    # Failure 1: corrupt YAML manifest fails loudly.
    bad_yaml = ds_root / "DS_BAD_YAML"
    bad_yaml.mkdir()
    (bad_yaml / "manifest.yaml").write_text("schema_version: [\n", encoding="utf-8")
    assert main(["count-tools", "--datasets-root", str(ds_root)]) == 1
    assert "count-tools failed:" in capsys.readouterr().err
    shutil.rmtree(bad_yaml)

    # Failure 2: missing manifest.yaml in dataset subdir fails loudly.
    missing_man = ds_root / "DS_NO_MAN"
    missing_man.mkdir()
    assert main(["count-tools", "--datasets-root", str(ds_root)]) == 1
    assert "missing manifest.yaml" in capsys.readouterr().err
    missing_man.rmdir()

    # Failure 3: unreviewed library in tools_used fails loudly.
    bad_tool = ds_root / "DS_UNREV"
    bad_tool.mkdir()
    man_unrev = {**_base_manifest("DS_UNREV"), "tools_used": [{"name": "biopython", "version": "1.84"}]}
    (bad_tool / "manifest.yaml").write_text(yaml.safe_dump(man_unrev, sort_keys=False), encoding="utf-8")
    assert main(["count-tools", "--datasets-root", str(ds_root)]) == 1
    assert "UNREVIEWED_TOOL" in capsys.readouterr().err
    shutil.rmtree(bad_tool)

    # Failure 4: symlinked manifest.yaml fails loudly.
    sym_ds = ds_root / "DS_SYM_FILE"
    sym_ds.mkdir()
    (sym_ds / "manifest.yaml").symlink_to(ds_root / "DS_A" / "manifest.yaml")
    assert main(["count-tools", "--datasets-root", str(ds_root)]) == 1
    assert "symlink" in capsys.readouterr().err.lower()
    shutil.rmtree(sym_ds)

    # Failure 5: symlinked directory / escape inside datasets_root fails loudly.
    outside = tmp_path / "outside_ds"
    outside.mkdir()
    (outside / "manifest.yaml").write_text(yaml.safe_dump(_base_manifest("OUTSIDE"), sort_keys=False), encoding="utf-8")
    (ds_root / "DS_ESCAPE").symlink_to(outside, target_is_directory=True)
    assert main(["count-tools", "--datasets-root", str(ds_root)]) == 1
    assert "symlink" in capsys.readouterr().err.lower()
    (ds_root / "DS_ESCAPE").unlink()

    # Failure 6: symlinked datasets_root fails loudly.
    sym_root = tmp_path / "sym_datasets"
    sym_root.symlink_to(ds_root, target_is_directory=True)
    assert main(["count-tools", "--datasets-root", str(sym_root)]) == 1
    assert "symlink" in capsys.readouterr().err.lower()


def test_duplicate_and_unhashable_yaml_keys_fail_loudly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ds_root = tmp_path / "datasets"
    ds_root.mkdir()
    ds_dup = _copy_demo_with_dataset_id(ds_root / "DS_DUP_YAML", "DS_DUP_YAML")
    base_text = (ds_dup / "manifest.yaml").read_text(encoding="utf-8")
    dup_text = (
        base_text
        + "\ntools_used:\n  - name: biopython\n    version: '1.84'\n"
        + "tools_used:\n  - name: openpyxl\n    version: '3.1.5'\n"
    )
    (ds_dup / "manifest.yaml").write_text(dup_text, encoding="utf-8")

    # checker.check_dataset_dir must fail loudly rather than letting last-wins overwrite.
    res_dup, _ = check_dataset_dir(ds_dup, repo_root=REPO_ROOT, execute_untrusted=False)
    assert not res_dup.passed
    assert any("duplicate key" in e and "tools_used" in e for e in res_dup.hard_errors), res_dup.hard_errors

    # count_declared_tools and a4b count-tools must fail loudly.
    with pytest.raises(ValueError, match="duplicate key"):
        count_declared_tools(ds_root, repo_root=REPO_ROOT)
    assert main(["count-tools", "--datasets-root", str(ds_root)]) == 1
    assert "duplicate key" in capsys.readouterr().err

    # a4b lint-ast must fail loudly on duplicate manifest keys.
    assert main(["lint-ast", str(ds_dup / "parse.py")]) == 1
    lint_out = json.loads(capsys.readouterr().out)
    assert lint_out["passed"] is False
    assert any("INVALID_MANIFEST" in e and "duplicate key" in e for e in lint_out["errors"]), lint_out

    # Unhashable YAML mapping key also fails loudly everywhere.
    (ds_dup / "manifest.yaml").write_text(base_text + "\n[a, b]: 1\n", encoding="utf-8")
    res_unhash, _ = check_dataset_dir(ds_dup, repo_root=REPO_ROOT, execute_untrusted=False)
    assert not res_unhash.passed
    assert any("unhashable mapping key" in e for e in res_unhash.hard_errors), res_unhash.hard_errors
    with pytest.raises(ValueError, match="unhashable mapping key"):
        count_declared_tools(ds_root, repo_root=REPO_ROOT)
    assert main(["lint-ast", str(ds_dup / "parse.py")]) == 1
    lint_unhash = json.loads(capsys.readouterr().out)
    assert lint_unhash["passed"] is False
    assert any("INVALID_MANIFEST" in e and "unhashable mapping key" in e for e in lint_unhash["errors"]), lint_unhash


def test_pyarrow_csv_allowed_when_declared_without_weakening_stdlib_csv_block() -> None:
    pa_tools = [{"name": "pyarrow", "version": "26.0.1"}]
    allowed_snippets = [
        "import pyarrow.csv as pc\ndef load_dataset(d):\n    return pc.read_csv(f'{d}/a.csv').to_pandas(), d\n",
        "import pyarrow.csv\ndef load_dataset(d):\n    return pyarrow.csv.read_csv(f'{d}/a.csv').to_pandas(), d\n",
        "from pyarrow import csv\ndef load_dataset(d):\n    return csv.read_csv(f'{d}/a.csv').to_pandas(), d\n",
        "from pyarrow import csv as pc\ndef load_dataset(d):\n    opts = pc.ReadOptions()\n    return pc.read_csv(f'{d}/a.csv', read_options=opts).to_pandas(), d\n",
        "from pyarrow.csv import read_csv, ReadOptions\ndef load_dataset(d):\n    return read_csv(f'{d}/a.csv', read_options=ReadOptions()).to_pandas(), d\n",
        "import pyarrow as pa\ndef load_dataset(d):\n    return pa.csv.read_csv(f'{d}/a.csv').to_pandas(), d\n",
    ]
    for code in allowed_snippets:
        assert lint_adapter_ast(code, tools_used=pa_tools) == [], f"Expected pass for:\n{code}"
        undecl = lint_adapter_ast(code)
        assert any("UNDECLARED_TOOL" in e and "pyarrow" in e for e in undecl), f"Expected UNDECLARED_TOOL for:\n{code}"

    blocked_snippets = [
        "import csv\ndef load_dataset(d):\n    return csv, d\n",
        "from csv import reader\ndef load_dataset(d):\n    return reader, d\n",
        "import pandas as pd\ndef load_dataset(d):\n    return pd.csv, d\n",
        "import pyarrow as pa\ndef load_dataset(d):\n    pa.csv = 1\n    return d, d\n",
        "import pyarrow.csv as pc\ndef load_dataset(d):\n    return pc.write_csv(None, '/tmp/out.csv'), d\n",
        "import pyarrow.csv._csv\ndef load_dataset(d):\n    return d, d\n",
    ]
    for code in blocked_snippets:
        assert lint_adapter_ast(code, tools_used=pa_tools), f"Expected block for:\n{code}"


def test_checker_warns_on_tools_used_sandbox_version_mismatch(tmp_path: Path) -> None:
    ds_warn = _copy_demo_with_dataset_id(tmp_path / "DS_VER_WARN", "DS_VER_WARN")
    man = yaml.safe_load((ds_warn / "manifest.yaml").read_text(encoding="utf-8"))

    # Exact sandbox pin emits no tools_used_version_mismatch flag.
    man["tools_used"] = [{"name": "openpyxl", "version": "3.1.5"}]
    (ds_warn / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    res_match, _ = check_dataset_dir(ds_warn, repo_root=REPO_ROOT, static_only=True)
    assert res_match.passed, res_match.hard_errors
    assert not any("tools_used_version_mismatch" in f for f in res_match.soft_flags), res_match.soft_flags

    # Major version mismatch warns clearly in soft_flags while keeping manifest inventory valid.
    man["tools_used"] = [
        {"name": "openpyxl", "version": "1.0.0"},
        {"name": "anndata", "version": "99.0.0"},
    ]
    (ds_warn / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    res_mismatch, _ = check_dataset_dir(ds_warn, repo_root=REPO_ROOT, static_only=True)
    assert res_mismatch.passed, res_mismatch.hard_errors
    mismatch_flags = [f for f in res_mismatch.soft_flags if "tools_used_version_mismatch" in f]
    assert len(mismatch_flags) == 2, res_mismatch.soft_flags
    assert any("openpyxl" in f and "1.0.0" in f and "3.1.5" in f and "major version mismatch" in f for f in mismatch_flags)
    assert any("anndata" in f and "99.0.0" in f and "0.14.0" in f and "major version mismatch" in f for f in mismatch_flags)


def test_b1_blocks_formula_eval_libraries_submodules_and_from_formula() -> None:
    assert "patsy" not in REVIEWED_LIBRARIES
    assert "formulaic" not in REVIEWED_LIBRARIES

    # Declaring patsy or formulaic in tools_used is rejected as unreviewed.
    for pkg in ("patsy", "formulaic"):
        errs = validate_manifest_tools_used({"tools_used": [{"name": pkg, "version": "1.0.0"}]})
        assert any("UNREVIEWED_TOOL" in e and pkg in e for e in errs), errs

    # Even with statsmodels declared, formula submodules and from_formula are refused.
    sm_tools = [{"name": "statsmodels", "version": "0.15.0"}]
    formula_probes = [
        "from patsy import dmatrix\nx = dmatrix(\"I(__import__('os').getpid())\", {})\ndef load_dataset(d):\n    return x, d\n",
        "from patsy import dmatrix\ns = 'I(__imp' + 'ort__(\"os\").getpid())'\nx = dmatrix(s, {})\ndef load_dataset(d):\n    return x, d\n",
        "from formulaic import model_matrix\nx = model_matrix(\"I(__import__('os').getpid())\", {'a': [1]})\ndef load_dataset(d):\n    return x, d\n",
        "import statsmodels.formula.api as smf\ndef load_dataset(d):\n    return smf.ols(\"y ~ I(__import__('os').getpid())\", {'y': [1]}), d\n",
        "from statsmodels.formula.api import ols\ndef load_dataset(d):\n    return ols('y ~ x', {'y': [1], 'x': [1]}), d\n",
        "import statsmodels\ndef load_dataset(d):\n    return statsmodels.formula.api.ols('y ~ x', {}), d\n",
        "import statsmodels.api as sm\ndef load_dataset(d):\n    return sm.OLS.from_formula('y ~ x', {}), d\n",
        "from statsmodels.api import OLS\ndef load_dataset(d):\n    return OLS.from_formula('y ~ x', {}), d\n",
        "from statsmodels.regression.linear_model import OLS\ndef load_dataset(d):\n    return OLS.from_formula('y ~ x', {}), d\n",
    ]
    for code in formula_probes:
        assert lint_adapter_ast(code, tools_used=sm_tools), f"Expected formula eval block for:\n{code}"


def test_b2_strict_per_library_allowlist_blocks_write_delete_network_and_modes() -> None:
    all_tools = [{"name": pkg, "version": "1.0"} for pkg in DECLARED_REQUIRED_LIBRARIES]
    blocked_cases = [
        "from pyarrow import fs\nfs.LocalFileSystem().delete_dir('x')\ndef load_dataset(d):\n    return None, None\n",
        "import pyarrow.fs as pf\nf = pf.LocalFileSystem()\ndef load_dataset(d):\n    return None, None\n",
        "import pyarrow\nf = pyarrow.OSFile('x', 'wb')\ndef load_dataset(d):\n    return None, None\n",
        "import pyarrow\nf = pyarrow.output_stream('x')\ndef load_dataset(d):\n    return None, None\n",
        "import pyarrow.flight\nc = pyarrow.flight.connect('grpc://127.0.0.1:1')\ndef load_dataset(d):\n    return None, None\n",
        "import pyarrow.parquet as pq\ndef load_dataset(d):\n    return pq.ParquetWriter(f'{d}/out.parquet', None), d\n",
        "import pyarrow as pa\ndef load_dataset(d):\n    return pa.parquet.core.read_table(f'{d}/a.parquet'), d\n",
        "import pyarrow.dataset as ds\ndef load_dataset(d):\n    return ds.dataset('/'), d\n",
        "import pyarrow.lib\ndef load_dataset(d):\n    return d, d\n",
        "import h5py\ndef load_dataset(d):\n    return h5py.File(f'{d}/x.h5', 'w'), d\n",
        "import h5py\ndef load_dataset(d):\n    return h5py.File(f'{d}/x.h5', mode='a'), d\n",
        "import h5py\ndef load_dataset(d):\n    return h5py.File(f'{d}/x.h5', mode='r+'), d\n",
        "import h5py\ndef load_dataset(d):\n    m = 'r'\n    return h5py.File(f'{d}/x.h5', mode=m), d\n",
        "import h5py\ndef load_dataset(d):\n    return h5py.File(f'{d}/x.h5', 'r', driver='ros3'), d\n",
        "import h5py\ndef load_dataset(d):\n    return h5py.h5f, d\n",
        "import zarr\ndef load_dataset(d):\n    return zarr.open(f'{d}/x.zarr', mode='w'), d\n",
        "import zarr\ndef load_dataset(d):\n    return zarr.open(f'{d}/x.zarr', 'a'), d\n",
        "import zarr\ndef load_dataset(d):\n    return zarr.open(f'{d}/x.zarr'), d\n",
        "import zarr\ndef load_dataset(d):\n    return zarr.open_group(f'{d}/x.zarr', mode='w'), d\n",
        "import zarr\ndef load_dataset(d):\n    return zarr.open_array(f'{d}/x.zarr'), d\n",
        "from zarr.storage import LocalStore\ndef load_dataset(d):\n    return LocalStore('y'), d\n",
        "import anndata\ndef load_dataset(d):\n    return anndata.read_h5ad(f'{d}/x.h5ad', backed='r+'), d\n",
        "import anndata\ndef load_dataset(d):\n    anndata.settings.x = 1\n    return d, d\n",
        "from openpyxl import Workbook\ndef load_dataset(d):\n    return Workbook(), d\n",
        "from sklearn.datasets import fetch_openml\ndef load_dataset(d):\n    return fetch_openml, d\n",
        "from sklearn.utils import parallel_backend\ndef load_dataset(d):\n    return parallel_backend, d\n",
        "import natsort\ndef load_dataset(d):\n    return natsort.os_sorted(['a']), d\n",
        "from statsmodels.iolib.smpickle import load_pickle\ndef load_dataset(d):\n    return load_pickle, d\n",
        "import statsmodels.api as sm\ndef load_dataset(d):\n    return sm.load('/tmp/p'), d\n",
        "from pydeseq2.dds import DeseqDataSet\ndef load_dataset(d):\n    return DeseqDataSet, d\n",
        "import h5py\ndef load_dataset(d):\n    fn = h5py.File\n    return fn(f'{d}/x.h5', 'w'), d\n",
        "import pyarrow.parquet as pq\ndef load_dataset(d):\n    return pq.read_table(f'{d}/x.parquet', filesystem='s3'), d\n",
    ]
    for code in blocked_cases:
        assert lint_adapter_ast(code, tools_used=all_tools), f"Expected block for:\n{code}"

    # Read-only h5py default mode, zarr positional/keyword mode='r', and input_dir / literal pass.
    allowed_cases = [
        "import h5py\ndef load_dataset(d):\n    return h5py.File(f'{d}/x.h5'), d\n",
        "import h5py\ndef load_dataset(d):\n    return h5py.File(d / 'x.h5', 'r'), d\n",
        "import zarr\ndef load_dataset(d):\n    return zarr.open(f'{d}/x.zarr', mode='r'), d\n",
        "import zarr\ndef load_dataset(d):\n    return zarr.open(d / 'x.zarr', 'r'), d\n",
        "import anndata\ndef load_dataset(d):\n    return anndata.read_h5ad(f'{d}/x.h5ad', backed='r'), d\n",
        "from pydeseq2.preprocessing import deseq2_norm\ndef load_dataset(d):\n    return deseq2_norm, d\n",
        "import natsort\ndef load_dataset(d):\n    return natsort.natsorted(['a2', 'a10']), d\n",
    ]
    for code in allowed_cases:
        assert lint_adapter_ast(code, tools_used=all_tools) == [], f"Unexpected block for:\n{code}"


def test_f1_f2_declared_readers_pin_input_dir_and_pyarrow_csv_works_end_to_end(tmp_path: Path) -> None:
    tools = [{"name": n, "version": "1.0"} for n in ("pyarrow", "anndata", "openpyxl", "h5py", "zarr")]
    manifest = {"sources": [{"local_name": "listed.tsv"}, {"local_name": "listed.csv"}], "tools_used": tools}

    # Probe 03 unpinned absolute paths must fail BOTH lint_adapter_ast and _undeclared_reads.
    unpinned_cases = {
        "pyarrow.parquet": "import pyarrow.parquet as pq\n\ndef load_dataset(input_dir):\n    t = pq.read_table('/elsewhere/unlisted.parquet')\n    return t, t\n",
        "anndata": "import anndata\n\ndef load_dataset(input_dir):\n    a = anndata.read_h5ad('/elsewhere/unlisted.h5ad')\n    return a, a\n",
        "h5py": "import h5py\n\ndef load_dataset(input_dir):\n    a = h5py.File('/elsewhere/unlisted.h5')\n    return a, a\n",
        "zarr": "import zarr\n\ndef load_dataset(input_dir):\n    a = zarr.open('/elsewhere/unlisted.zarr', mode='r')\n    return a, a\n",
        "openpyxl": "import openpyxl\n\ndef load_dataset(input_dir):\n    w = openpyxl.load_workbook('/elsewhere/unlisted.xlsx')\n    return w, w\n",
        "traversal": "import pyarrow.parquet as pq\n\ndef load_dataset(input_dir):\n    return pq.read_table(f'{input_dir}/../outside.parquet'), None\n",
        "reassigned_param": "import pyarrow.parquet as pq\n\ndef load_dataset(input_dir):\n    input_dir = '/elsewhere'\n    return pq.read_table(f'{input_dir}/listed.tsv'), None\n",
    }
    p = tmp_path / "probe.py"
    for name, src in unpinned_cases.items():
        p.write_text(src, encoding="utf-8")
        assert lint_adapter_ast(src, tools_used=tools), f"Expected AST block for {name}"
        assert _undeclared_reads(p, manifest, source=src), f"Expected _undeclared_reads block for {name}"

    # Input-dir relative file not in manifest.sources passes AST lint but fails _undeclared_reads.
    unlisted_local = "import pyarrow.csv as pc\n\ndef load_dataset(input_dir):\n    return pc.read_csv(f'{input_dir}/unlisted.csv'), None\n"
    p.write_text(unlisted_local, encoding="utf-8")
    assert lint_adapter_ast(unlisted_local, tools_used=tools) == []
    errs_unlisted = _undeclared_reads(p, manifest, source=unlisted_local)
    assert any("unlisted.csv" in e and "not listed in manifest.yaml sources" in e for e in errs_unlisted), errs_unlisted

    # F2: pyarrow.csv.read_csv and anndata.read_csv/read_excel work cleanly without colliding with sdk.read_csv.
    for good_src in (
        "import pyarrow.csv as pc\n\ndef load_dataset(input_dir):\n    return pc.read_csv(f'{input_dir}/listed.csv'), None\n",
        "from pyarrow.csv import read_csv\n\ndef load_dataset(input_dir):\n    return read_csv(input_dir / 'listed.csv'), None\n",
        "import anndata as ad\n\ndef load_dataset(input_dir):\n    return ad.read_csv(f'{input_dir}/listed.csv'), None\n",
        "import anndata as ad\n\ndef load_dataset(input_dir):\n    return ad.read_excel(f'{input_dir}/listed.csv', 'Sheet1'), None\n",
    ):
        p.write_text(good_src, encoding="utf-8")
        assert lint_adapter_ast(good_src, tools_used=tools) == []
        assert _undeclared_reads(p, manifest, source=good_src) == []

    # End-to-end check_dataset_dir with pyarrow.csv.read_csv.
    ds_csv = _copy_demo_with_dataset_id(tmp_path / "GSE_PACSV_01", "GSE_PACSV_01")
    counts_df = pd.read_csv(ds_csv / "fixtures" / "raw_counts.tsv", sep="\t")
    (ds_csv / "fixtures" / "raw_counts.tsv").unlink()
    csv_path = ds_csv / "fixtures" / "raw_counts.csv"
    counts_df.to_csv(csv_path, index=False)
    csv_bytes = csv_path.read_bytes()

    man_csv = yaml.safe_load((ds_csv / "manifest.yaml").read_text(encoding="utf-8"))
    man_csv["sources"] = [
        man_csv["sources"][0],
        {
            "url": "https://example.org/GSE_PACSV_01/raw_counts.csv",
            "local_name": "raw_counts.csv",
            "sha256": _sha256_bytes(csv_bytes),
            "bytes": len(csv_bytes),
        },
    ]
    man_csv["tools_used"] = [{"name": "pyarrow", "version": "26.0.1"}]
    (ds_csv / "manifest.yaml").write_text(yaml.safe_dump(man_csv, sort_keys=False), encoding="utf-8")
    (ds_csv / "parse.py").write_text(
        "import pyarrow.csv as pc\n"
        "from a4b import sdk\n\n"
        "def load_dataset(input_dir):\n"
        "    samples_df = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    counts_raw = pc.read_csv(f'{input_dir}/raw_counts.csv').to_pandas()\n"
        "    raw_ids = counts_raw['gene_symbol'].astype(str).str.strip()\n"
        "    mapping, _ = sdk.map_features(raw_ids, taxon='NCBITaxon:10090')\n"
        "    counts_raw['feature_id'] = raw_ids.map(mapping)\n"
        "    matrix_df = counts_raw.drop(columns=['gene_symbol']).set_index('feature_id')\n"
        "    return samples_df, matrix_df\n",
        encoding="utf-8",
    )
    res_csv, _ = check_dataset_dir(ds_csv, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res_csv.passed, res_csv.hard_errors


def test_f5_remaining_dataset_yaml_reads_use_strict_bounded_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. data_fetch.fetch_manifest_archive_members rejects duplicate YAML keys.
    ds_fetch = tmp_path / "DS_FETCH"
    ds_fetch.mkdir()
    (ds_fetch / "manifest.yaml").write_text("dataset_id: A\ndataset_id: B\nsources: []\n", encoding="utf-8")
    with pytest.raises(DataFetchError, match="duplicate key"):
        fetch_manifest_archive_members(ds_fetch, tmp_path / "in")

    # 2. models.run_models_from_tables rejects duplicate YAML keys in contrasts/*.yaml.
    from a4b import models as a4b_models

    ds_mod = _copy_demo_with_dataset_id(tmp_path / "DS_MOD", "DS_MOD")
    tables_dir = tmp_path / "tables_mod"
    parse_dataset_to_tables(ds_mod, tables_dir, repo_root=REPO_ROOT, execute_untrusted=True)
    trusted_sha = hash_tables(tables_dir)
    cfile = ds_mod / "contrasts" / "rapa_vs_veh_liver.yaml"
    cfile.write_text(cfile.read_text(encoding="utf-8") + "\ndataset_id: DS_MOD\n", encoding="utf-8")
    monkeypatch.setattr(
        a4b_models,
        "load_dataset_docs",
        lambda d, r: (
            yaml.safe_load((d / "manifest.yaml").read_text(encoding="utf-8")),
            [yaml.safe_load(cfile.read_text(encoding="utf-8"))],
            [],
        ),
    )
    with pytest.raises(yaml.YAMLError, match="duplicate key"):
        a4b_models.run_models_from_tables(ds_mod, tables_dir, tmp_path / "out_mod", trusted_sha, repo_root=REPO_ROOT)

    # 3. compiler.compile_map dataset manifest & contrast reading reject duplicate YAML keys.
    from a4b import compiler as a4b_compiler

    fake_repo = tmp_path / "fake_repo_comp"
    (fake_repo / "papers").mkdir(parents=True)
    bad_ds = fake_repo / "datasets" / "DS_COMP"
    bad_ds.mkdir(parents=True)
    (bad_ds / "manifest.yaml").write_text("dataset_id: DS_COMP\ndataset_id: OTHER\n", encoding="utf-8")
    (tmp_path / "vec_comp").mkdir()
    monkeypatch.setattr(a4b_compiler, "find_repo_root", lambda r=None: fake_repo)
    monkeypatch.setattr(a4b_compiler.Registry, "load", lambda r: object())
    with pytest.raises(yaml.YAMLError, match="duplicate key"):
        a4b_compiler.compile_map(tmp_path / "vec_comp", tmp_path / "out_comp.sqlite", repo_root=fake_repo)

    (bad_ds / "manifest.yaml").write_text("dataset_id: DS_COMP\n", encoding="utf-8")
    (bad_ds / "contrasts").mkdir()
    (bad_ds / "contrasts" / "c1.yaml").write_text("dataset_id: DS_COMP\ndataset_id: OTHER\n", encoding="utf-8")
    with pytest.raises(yaml.YAMLError, match="duplicate key"):
        a4b_compiler.compile_map(tmp_path / "vec_comp", tmp_path / "out_comp2.sqlite", repo_root=fake_repo)


def test_f6_refused_stdlib_error_message_does_not_suggest_tools_used() -> None:
    for code in (
        "import os\ndef load_dataset(d):\n    return os.getcwd(), d\n",
        "import subprocess\ndef load_dataset(d):\n    return subprocess, d\n",
        "from os import system\ndef load_dataset(d):\n    return system, d\n",
        "import csv\ndef load_dataset(d):\n    return csv, d\n",
    ):
        errs = lint_adapter_ast(code)
        assert errs
        assert all("UNREVIEWED_TOOL" not in e for e in errs), errs
        assert all("reviewed container allowlist" not in e for e in errs), errs
        assert any("cannot be requested via tools_used" in e for e in errs), errs


def test_kan124_mutant_survivors_are_all_covered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # m05: load_adapter_limits uses strict_bounded_load on hpc/config.yaml.
    fake_root = tmp_path / "repo_m05"
    (fake_root / "hpc").mkdir(parents=True)
    (fake_root / "hpc" / "config.yaml").write_text("adapter_memory_gb: 2\nadapter_memory_gb: 4\n", encoding="utf-8")
    with pytest.raises(AdapterConfigError, match="duplicate key"):
        load_adapter_limits(fake_root)

    # m06: parse_dataset_to_tables manifest pre-read uses strict_bounded_load.
    from a4b import checker as a4b_checker

    ds_m06 = _copy_demo_with_dataset_id(tmp_path / "DS_M06", "DS_M06")
    man_text = (ds_m06 / "manifest.yaml").read_text(encoding="utf-8")
    (ds_m06 / "manifest.yaml").write_text(man_text + "\ndataset_id: DS_M06\n", encoding="utf-8")
    monkeypatch.setattr(a4b_checker, "check_dataset_dir", lambda *a, **kw: (CheckResult(True, []), None))
    with pytest.raises(yaml.YAMLError, match="duplicate key"):
        parse_dataset_to_tables(ds_m06, tmp_path / "tables_m06", repo_root=REPO_ROOT, execute_untrusted=True)

    # m09: PEP440_PINNED_VERSION_RE checked directly in validate_manifest_tools_used and lint_adapter_ast.
    bad_ver_errs = validate_manifest_tools_used({"tools_used": [{"name": "openpyxl", "version": ">=3.1.5"}]})
    assert any("INVALID_TOOLS_USED" in e for e in bad_ver_errs), bad_ver_errs
    lint_ver_errs = lint_adapter_ast(
        "def load_dataset(d):\n    return d, d\n",
        tools_used=[{"name": "openpyxl", "version": "latest"}],
    )
    assert any("INVALID_TOOLS_USED" in e for e in lint_ver_errs), lint_ver_errs

    # m10: load_dataset_docs validates manifest tools_used directly.
    ds_m10 = _copy_demo_with_dataset_id(tmp_path / "DS_M10", "DS_M10")
    man_m10 = yaml.safe_load((ds_m10 / "manifest.yaml").read_text(encoding="utf-8"))
    man_m10["tools_used"] = [{"name": "biopython", "version": "1.84"}]
    (ds_m10 / "manifest.yaml").write_text(yaml.safe_dump(man_m10, sort_keys=False), encoding="utf-8")
    _, _, docs_errs = load_dataset_docs(ds_m10, REPO_ROOT)
    assert any("UNREVIEWED_TOOL" in e and "biopython" in e for e in docs_errs), docs_errs

    # m13: parse_sandbox_reviewed_libraries rejects duplicate packages (including PEP 503 aliases).
    dup_def = tmp_path / "dup_sandbox.def"
    dup_def.write_text("%labels\n    ReviewedLibraries scikit-learn==1.10.0,scikit_learn==1.10.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate ReviewedLibraries package"):
        parse_sandbox_reviewed_libraries(dup_def)

    # m18: private attributes on declared reader chains are blocked.
    pa_tools = [{"name": "pyarrow", "version": "26.0.1"}]
    ad_tools = [{"name": "anndata", "version": "0.14.0"}]
    for code, tools in [
        ("import pyarrow\ndef load_dataset(d):\n    return pyarrow._parquet.read_table(f'{d}/a.parquet'), d\n", pa_tools),
        ("import pyarrow.parquet as pq\ndef load_dataset(d):\n    return pq._core.read_table(f'{d}/a.parquet'), d\n", pa_tools),
        ("import anndata\ndef load_dataset(d):\n    return anndata._io.read_h5ad(f'{d}/a.h5ad'), d\n", ad_tools),
    ]:
        assert lint_adapter_ast(code, tools_used=tools), code

    # m21: wildcard imports from declared libraries are forbidden.
    assert lint_adapter_ast("from openpyxl import *\ndef load_dataset(d):\n    return d, d\n", tools_used=[{"name": "openpyxl", "version": "3.1.5"}])
    assert lint_adapter_ast("from openpyxl.utils import *\ndef load_dataset(d):\n    return d, d\n", tools_used=[{"name": "openpyxl", "version": "3.1.5"}])
    assert lint_adapter_ast("from statsmodels.stats.multitest import *\ndef load_dataset(d):\n    return d, d\n", tools_used=[{"name": "statsmodels", "version": "0.15.0"}])

    # m22: forbidden names imported from declared libraries are blocked.
    for code, tools in [
        ("from openpyxl import eval\ndef load_dataset(d):\n    return d, d\n", [{"name": "openpyxl", "version": "3.1.5"}]),
        ("from openpyxl import __builtins__\ndef load_dataset(d):\n    return d, d\n", [{"name": "openpyxl", "version": "3.1.5"}]),
        ("from pyarrow import getattr\ndef load_dataset(d):\n    return d, d\n", pa_tools),
    ]:
        assert lint_adapter_ast(code, tools_used=tools), code

    # m23: `from zarr import open` is blocked while `zarr.open(..., mode='r')` and `from zarr import open_group` pass.
    zarr_tools = [{"name": "zarr", "version": "3.4.2"}]
    assert lint_adapter_ast("from zarr import open\ndef load_dataset(d):\n    return open(f'{d}/x.zarr', mode='r'), d\n", tools_used=zarr_tools)
    assert lint_adapter_ast("from zarr import open as zopen\ndef load_dataset(d):\n    return zopen(f'{d}/x.zarr', mode='r'), d\n", tools_used=zarr_tools)
    assert lint_adapter_ast("import zarr\ndef load_dataset(d):\n    return zarr.open(f'{d}/x.zarr', mode='r'), d\n", tools_used=zarr_tools) == []
    assert lint_adapter_ast("from zarr import open_group\ndef load_dataset(d):\n    return open_group(f'{d}/x.zarr', mode='r'), d\n", tools_used=zarr_tools) == []


@pytest.mark.parametrize(
    "code",
    [
        # B1: attribute stores / augassign / annassign / delete on values obtained from declared libraries
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad')\n    a.filename = '/elsewhere/out.h5ad'\n    return a, a\n",
        "from anndata import read_h5ad\ndef load_dataset(d):\n    a = read_h5ad(f'{d}/x.h5ad')\n    b = a\n    b.uns_name = 'x'\n    return a, a\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad')\n    a.obs_names += ['x']\n    return a, a\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad')\n    a.tag: str = 'x'\n    return a, a\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad')\n    del a.X\n    return a, a\n",
        "import anndata\ndef _f(d):\n    return anndata.read_h5ad(d)\ndef load_dataset(d):\n    _f(f'{d}/x.h5ad').tag = 1\n    return d, d\n",
        "import anndata\ndef _id(x):\n    return x\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad')\n    _id(a).tag = 1\n    return a, a\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad')\n    [a][0].tag = 1\n    return a, a\n",
        "import h5py\ndef load_dataset(d):\n    with h5py.File(f'{d}/x.h5', 'r') as f:\n        f.tag = 1\n    return d, d\n",
        "import openpyxl\ndef load_dataset(d):\n    wb = openpyxl.load_workbook(f'{d}/x.xlsx')\n    ws = wb['Sheet1']\n    ws.title = 'x'\n    return ws, ws\n",
        # B1: anndata .copy() with args/kwargs or non-call reference
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return a.copy(filename='/elsewhere/out.h5ad'), a\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return a.copy('/elsewhere/out.h5ad'), a\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    fn = a.copy\n    return fn('/elsewhere/out.h5ad'), a\n",
        # B1: scikit-learn memory= / **kwargs / AgglomerativeClustering positional args
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    return AgglomerativeClustering(memory='/elsewhere/cache'), d\n",
        "import sklearn.cluster as sc\ndef load_dataset(d):\n    AC = sc.AgglomerativeClustering\n    return AC(memory='/elsewhere/cache'), d\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    kw = {'memory': '/elsewhere/cache'}\n    return AgglomerativeClustering(**kw), d\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    return AgglomerativeClustering(2, 'euclidean', '/elsewhere/cache'), d\n",
        # B1 + F3: returned Path / store / root / filename / pathlib mutation & traversal names
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return a.filename, a\n",
        "import zarr\ndef load_dataset(d):\n    z = zarr.open_group(f'{d}/x.zarr', mode='r')\n    return z.store.with_read_only(False), z\n",
        "import zarr\ndef load_dataset(d):\n    z = zarr.open_group(f'{d}/x.zarr', mode='r')\n    return z.root, z\n",
        "def load_dataset(d):\n    x.unlink()\n    return d, d\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    a.filename.rename('/elsewhere/moved')\n    return a, a\n",
        "import zarr\ndef load_dataset(d):\n    z = zarr.open_group(f'{d}/x.zarr', mode='r')\n    z.store.root.replace('/elsewhere/moved')\n    return z, z\n",
        "def load_dataset(d):\n    x.mkdir()\n    return d, d\n",
        "def load_dataset(d):\n    x.rmdir()\n    return d, d\n",
        "def load_dataset(d):\n    x.touch()\n    return d, d\n",
        "def load_dataset(d):\n    x.symlink_to('/target')\n    return d, d\n",
        "def load_dataset(d):\n    x.hardlink_to('/target')\n    return d, d\n",
        "def load_dataset(d):\n    x.chmod(0o777)\n    return d, d\n",
        "def load_dataset(d):\n    x.joinpath('/elsewhere')\n    return d, d\n",
        "def load_dataset(d):\n    x.iterdir()\n    return d, d\n",
        "def load_dataset(d):\n    return x.with_read_only(False), d\n",
    ],
)
def test_r4_b1_blocks_returned_object_writes_setters_and_pathlib_routes(code: str) -> None:
    tools = [
        {"name": "anndata", "version": "0.14.0"},
        {"name": "h5py", "version": "3.16.0"},
        {"name": "openpyxl", "version": "3.1.5"},
        {"name": "scikit-learn", "version": "1.10.0"},
        {"name": "zarr", "version": "3.4.2"},
    ]
    assert lint_adapter_ast(code, tools_used=tools), f"Expected B1 block for:\n{code}"


def test_r4_b1_preserves_honest_to_df_rename_replace_and_zero_arg_copy() -> None:
    tools = [
        {"name": "anndata", "version": "0.14.0"},
        {"name": "scikit-learn", "version": "1.10.0"},
    ]
    ok = (
        "import anndata\n"
        "from sklearn.cluster import AgglomerativeClustering\n"
        "def load_dataset(input_dir):\n"
        "    a = anndata.read_h5ad(f'{input_dir}/x.h5ad')\n"
        "    obs = a.obs.copy().rename(columns={'old': 'new'})\n"
        "    obs['tag'] = obs['new'].astype(str).str.replace('a', 'b')\n"
        "    df = a.to_df().T\n"
        "    df.index = [s.replace('g', 'G') for s in df.index]\n"
        "    m = AgglomerativeClustering(n_clusters=2)\n"
        "    return obs, (df, m)\n"
    )
    assert lint_adapter_ast(ok, tools_used=tools) == []


@pytest.mark.parametrize(
    ("code", "expect_ok"),
    [
        # F1: positional forbidden arguments and extra positional args on declared readers
        ("import h5py\ndef load_dataset(d):\n    return h5py.File(f'{d}/x.h5', 'r', 'core'), d\n", False),
        ("import h5py\ndef load_dataset(d):\n    return h5py.File(f'{d}/x.h5', 'r', None), d\n", True),
        ("import pyarrow.parquet as pq\ndef load_dataset(d):\n    return pq.read_metadata(f'{d}/listed.tsv', False, None, 'file:///'), d\n", False),
        ("import pyarrow.parquet as pq\ndef load_dataset(d):\n    return pq.read_schema(f'{d}/listed.tsv', False, None, 'file:///'), d\n", False),
        ("import pyarrow.parquet as pq\ndef load_dataset(d):\n    return pq.read_table(f'{d}/listed.tsv', ['a']), d\n", False),
        ("import pyarrow.parquet as pq\ndef load_dataset(d):\n    return pq.ParquetFile(f'{d}/listed.tsv', None), d\n", False),
        ("import pyarrow.parquet as pq\ndef load_dataset(d):\n    return pq.read_metadata(f'{d}/listed.tsv'), d\n", True),
        # F2: BinOp Div slash-stripped segments
        ("import pyarrow.parquet as pq\ndef load_dataset(d):\n    return pq.read_table(d / '/etc/passwd'), d\n", False),
        ("import pyarrow.parquet as pq\ndef load_dataset(d):\n    return pq.read_table(d / 'sub/' / 'listed.tsv'), d\n", False),
        ("import pyarrow.parquet as pq\ndef load_dataset(d):\n    return pq.read_table(d / 'sub' / 'listed.tsv'), d\n", True),
    ],
)
def test_r4_f1_f2_positional_reader_args_and_div_slash_segments(code: str, expect_ok: bool) -> None:
    tools = [
        {"name": "h5py", "version": "3.16.0"},
        {"name": "pyarrow", "version": "26.0.1"},
    ]
    errs = lint_adapter_ast(code, tools_used=tools)
    if expect_ok:
        assert errs == [], f"Unexpected block: {errs}\n{code}"
    else:
        assert errs, f"Expected block for:\n{code}"


@pytest.mark.parametrize(
    ("code", "check_undeclared"),
    [
        # n05: f-string without '/' separator reaches sibling folder
        ("import pyarrow.parquet as pq\ndef load_dataset(input_dir):\n    return pq.read_table(f'{input_dir}_listed.tsv'), None\n", True),
        # n07: declared reader called outside load_dataset even with parameter named input_dir
        ("import pyarrow.parquet as pq\ndef _r(input_dir):\n    return pq.read_table(f'{input_dir}/listed.tsv')\ndef load_dataset(input_dir):\n    return _r('/elsewhere'), None\n", True),
        # n10: *args and **kwargs on declared reader calls
        ("import pyarrow.parquet as pq\ndef load_dataset(input_dir):\n    extra = ()\n    return pq.read_table(f'{input_dir}/listed.tsv', *extra), None\n", True),
        ("import pyarrow.parquet as pq\ndef load_dataset(input_dir):\n    kw = {}\n    return pq.read_table(f'{input_dir}/listed.tsv', **kw), None\n", True),
        # n14: shadowed / colliding direct declared reader import
        ("from h5py import File\nfrom pyarrow import schema as File\ndef load_dataset(input_dir):\n    return File('/elsewhere/x'), None\n", False),
        ("from anndata import read_h5ad\nread_h5ad = lambda p: p\ndef load_dataset(input_dir):\n    return read_h5ad('/elsewhere/x.h5ad'), None\n", False),
        # n15: .format() without '{}/' separator
        ("import pyarrow.parquet as pq\ndef load_dataset(input_dir):\n    return pq.read_table('{}_listed.tsv'.format(input_dir)), None\n", True),
    ],
)
def test_r4_kills_r3_mutant_survivors_n05_n07_n10_n14_n15(
    tmp_path: Path, code: str, check_undeclared: bool
) -> None:
    tools = [
        {"name": "pyarrow", "version": "26.0.1"},
        {"name": "h5py", "version": "3.16.0"},
        {"name": "anndata", "version": "0.14.0"},
    ]
    assert lint_adapter_ast(code, tools_used=tools), f"Expected lint_adapter_ast block for:\n{code}"
    if check_undeclared:
        manifest = {"sources": [{"local_name": "listed.tsv"}], "tools_used": tools}
        p = tmp_path / "m_probe.py"
        p.write_text(code, encoding="utf-8")
        assert _undeclared_reads(p, manifest, source=code), f"Expected _undeclared_reads block for:\n{code}"


@pytest.mark.parametrize(
    "code",
    [
        # Probe 06: laundered anndata .copy(filename=...) via builtins, list.append, lambda, map, comprehension
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return list([a])[0].copy(filename='/elsewhere/out.h5ad'), a\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return next(iter([a])).copy(filename='/elsewhere/out.h5ad'), a\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    h = []\n    h.append(a)\n    return h[0].copy(filename='/elsewhere/out.h5ad'), a\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return (lambda b: b.copy(filename='/elsewhere/out.h5ad'))(a), a\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return list(map(lambda b: b.copy(filename='/elsewhere/out.h5ad'), [a]))[0], a\n",
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return [b for b in [a]][0].copy(filename='/elsewhere/out.h5ad'), a\n",
        # Probe 06: laundered sklearn memory=, set_params(memory=), set_params(**kw), and .memory store
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    E = list([AgglomerativeClustering])[0]\n    return E(memory='/elsewhere/cache'), d\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    return (lambda E: E(memory='/elsewhere/cache'))(AgglomerativeClustering), d\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    m = list([AgglomerativeClustering()])[0]\n    m.set_params(memory='/elsewhere/cache')\n    return m, d\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    m = list([AgglomerativeClustering()])[0]\n    kw = {'memory': '/elsewhere/cache'}\n    m.set_params(**kw)\n    return m, d\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    m = list([AgglomerativeClustering()])[0]\n    m.memory = '/elsewhere/cache'\n    return m, d\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    m = AgglomerativeClustering()\n    fn = m.set_params\n    return fn, d\n",
        # Laundered .filename / .store / .root, local helper parameter/return taint, and arbitrary attr store
        "import anndata\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return list([a])[0].filename, a\n",
        "import anndata\ndef _get_fn(x):\n    return x.filename\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return _get_fn(a), a\n",
        "import anndata\ndef _wrap(x):\n    return x\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return _wrap(a).filename, a\n",
        "import zarr\ndef load_dataset(d):\n    z = zarr.open_group(f'{d}/x.zarr', mode='r')\n    h = []\n    h.append(z)\n    return h[0].store, z\n",
        "import zarr\ndef load_dataset(d):\n    z = zarr.open_group(f'{d}/x.zarr', mode='r')\n    return [x for x in [z]][0].root, z\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    df.custom_attr = 1\n    return df, df\n",
        "import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame({'a': [1]})\n    return df.copy(bad_kw=1), d\n",
    ],
)
def test_r5_b1_blocks_laundered_copy_memory_set_params_and_attr_stores(code: str) -> None:
    tools = [
        {"name": "anndata", "version": "0.14.0"},
        {"name": "scikit-learn", "version": "1.10.0"},
        {"name": "zarr", "version": "3.4.2"},
    ]
    assert lint_adapter_ast(code, tools_used=tools), f"Expected R5 B1 block for:\n{code}"


def test_r5_f1_allows_honest_pandas_rename_replace_and_column_attrs() -> None:
    no_tools_code = (
        "import numpy as np\n"
        "import pandas as pd\n"
        "def load_dataset(input_dir):\n"
        "    df = pd.DataFrame({'a': [1], 'filename': ['x'], 'store': [2], 'root': [3]})\n"
        "    m = {'a': 'b'}\n"
        "    nm = 'value'\n"
        "    d1 = df.rename(m, axis=1)\n"
        "    d2 = df.rename(str.lower, axis=1)\n"
        "    s1 = df['a'].replace(m)\n"
        "    s2 = df['a'].rename(nm)\n"
        "    s3 = df['a'].rename('value')\n"
        "    idx = df.index.rename('gene')\n"
        "    d3 = df.copy(deep=True)\n"
        "    arr = np.zeros(2).copy(order='C')\n"
        "    arr2 = np.copy(arr)\n"
        "    arr3 = np.copy(arr, order='C')\n"
        "    d3.index = ['r1']\n"
        "    d3.columns = ['a', 'filename', 'store', 'root']\n"
        "    d3.index.name = 'gene'\n"
        "    d3.index.names = ['gene']\n"
        "    d3.columns.names = ['col']\n"
        "    rows = list(d3['filename'])\n"
        "    return d1, (d2, s1, s2, s3, idx, d3['store'], d3['root'], d3['filename'], rows, arr, arr2, arr3)\n"
    )
    assert lint_adapter_ast(no_tools_code) == []

    declared_code = (
        "import anndata as ad\n"
        "import h5py\n"
        "import pandas as pd\n"
        "def _extract_df(obj):\n"
        "    return obj.to_df()\n"
        "def load_dataset(input_dir):\n"
        "    a = ad.read_h5ad(f'{input_dir}/x.h5ad')\n"
        "    f = h5py.File(f'{input_dir}/x.h5', 'r')\n"
        "    obs = a.obs.copy(deep=True)\n"
        "    df = pd.DataFrame(a.X.toarray(), index=a.obs_names, columns=a.var_names)\n"
        "    df.index = [str(x) for x in df.index]\n"
        "    df2 = _extract_df(a)\n"
        "    df2.index = [str(x) for x in df2.index]\n"
        "    return obs, (df, df2, f.shape)\n"
    )
    tools = [{"name": "anndata", "version": "0.14.0"}, {"name": "h5py", "version": "3.16.0"}]
    assert lint_adapter_ast(declared_code, tools_used=tools) == []

    for attr in ("filename", "root", "store"):
        errs = lint_adapter_ast(f"import pandas as pd\ndef load_dataset(d):\n    df = pd.DataFrame()\n    return df.{attr}, df\n")
        assert any(f"df['{attr}']" in e for e in errs), errs

    for bad_np_copy in (
        "import numpy as np\ndef load_dataset(d):\n    return np.copy(np.zeros(2), '/elsewhere'), d\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.copy(np.zeros(2), filename='/elsewhere'), d\n",
        "import numpy as np\ndef load_dataset(d):\n    return np.copy(*[np.zeros(2)]), d\n",
        "import numpy as np\nimport anndata\ndef load_dataset(d):\n    np = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    return np.copy(d), d\n",
    ):
        assert lint_adapter_ast(bad_np_copy, tools_used=[{"name": "anndata", "version": "0.14.0"}]), bad_np_copy


@pytest.mark.parametrize(
    "code",
    [
        # Probe 07: all 15 provenance-gap write routes (class attr, match, exception args, alias, map, default, closure, pandas Series/to_list/obs, zarr, sklearn **memory)
        "import anndata\ndef load_dataset(input_dir):\n    a = anndata.read_h5ad(f'{input_dir}/x.h5ad', backed='r')\n    class K:\n        v = a\n    p = K.v.filename\n    p.rename('/elsewhere/x.h5ad')\n    return a, a\n",
        "import anndata\ndef load_dataset(input_dir):\n    a = anndata.read_h5ad(f'{input_dir}/x.h5ad', backed='r')\n    match [a]:\n        case [b]:\n            p = b.filename\n            p.rename('/elsewhere/x.h5ad')\n    return a, a\n",
        "import anndata\ndef load_dataset(input_dir):\n    a = anndata.read_h5ad(f'{input_dir}/x.h5ad', backed='r')\n    try:\n        raise ValueError(a)\n    except ValueError as e:\n        b = e.args[0]\n    p = b.filename\n    p.rename('/elsewhere/x.h5ad')\n    return a, a\n",
        "import anndata\ndef f(b):\n    p = b.filename\n    p.rename('/elsewhere/x.h5ad')\ndef load_dataset(input_dir):\n    a = anndata.read_h5ad(f'{input_dir}/x.h5ad', backed='r')\n    g = f\n    g(a)\n    return a, a\n",
        "import anndata\ndef f(b):\n    p = b.filename\n    p.rename('/elsewhere/x.h5ad')\n    return 1\ndef load_dataset(input_dir):\n    a = anndata.read_h5ad(f'{input_dir}/x.h5ad', backed='r')\n    list(map(f, [a]))\n    return a, a\n",
        "import anndata\ndef load_dataset(input_dir):\n    a = anndata.read_h5ad(f'{input_dir}/x.h5ad', backed='r')\n    def f(b=a):\n        p = b.filename\n        p.rename('/elsewhere/x.h5ad')\n    f()\n    return a, a\n",
        "import anndata\ndef load_dataset(input_dir):\n    a = anndata.read_h5ad(f'{input_dir}/x.h5ad', backed='r')\n    def outer():\n        def inner():\n            return a\n        return inner\n    p = outer()().filename\n    p.rename('/elsewhere/x.h5ad')\n    return a, a\n",
        "import anndata\nfrom pandas import Series\ndef load_dataset(input_dir):\n    a = anndata.read_h5ad(f'{input_dir}/x.h5ad', backed='r')\n    p = Series([a]).iloc[0].filename\n    p.rename('/elsewhere/x.h5ad')\n    return a, a\n",
        "import anndata\nimport pandas as pd\ndef load_dataset(input_dir):\n    a = anndata.read_h5ad(f'{input_dir}/x.h5ad', backed='r')\n    p = pd.Series([a]).to_list()[0].filename\n    p.rename('/elsewhere/x.h5ad')\n    return a, a\n",
        "import anndata\nimport pandas as pd\ndef load_dataset(input_dir):\n    a = anndata.read_h5ad(f'{input_dir}/x.h5ad', backed='r')\n    p = pd.DataFrame({'obs': [a]}).obs[0].filename\n    p.rename('/elsewhere/x.h5ad')\n    return a, a\n",
        "import zarr\ndef load_dataset(input_dir):\n    z = zarr.open_group(f'{input_dir}/x.zarr', mode='r')\n    class K:\n        v = z\n    p = K.v.store.root\n    p.rename('/elsewhere/x.h5ad')\n    return z, z\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(input_dir):\n    class K:\n        E = AgglomerativeClustering\n    m = K.E(n_clusters=2, **{'memory': '/elsewhere/cache'})\n    return m, m\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef mk(E):\n    return E(n_clusters=2, **{'memory': '/elsewhere/cache'})\ndef load_dataset(input_dir):\n    g = mk\n    m = g(AgglomerativeClustering)\n    return m, m\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef mk(E=AgglomerativeClustering):\n    return E(n_clusters=2, **{'memory': '/elsewhere/cache'})\ndef load_dataset(input_dir):\n    m = mk()\n    return m, m\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(input_dir):\n    try:\n        raise ValueError(AgglomerativeClustering)\n    except ValueError as e:\n        E = e.args[0]\n    m = E(n_clusters=2, **{'memory': '/elsewhere/cache'})\n    return m, m\n",
        # Additional dynamic **kwargs unpacking vectors
        "def f(**kw):\n    return kw\ndef load_dataset(d):\n    opts = {'memory': '/elsewhere/cache'}\n    return f(**opts), d\n",
        "def f(**kw):\n    return kw\ndef load_dataset(d):\n    k = 'memory'\n    return f(**{k: '/elsewhere/cache'}), d\n",
        "def f(**kw):\n    return kw\ndef load_dataset(d):\n    other = {'memory': '/elsewhere/cache'}\n    return f(**{'a': 1, **other}), d\n",
        # F2 mutant coverage: q02 (set_params **), p21 (with), q05 (yield), q06 (*args), q07 (**kwargs), q08 (named lambda)
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    m = AgglomerativeClustering()\n    m.set_params(**{'n_clusters': 3})\n    return m, d\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    m = AgglomerativeClustering()\n    m.set_params(2)\n    return m, d\n",
        "import h5py\ndef load_dataset(d):\n    with h5py.File(f'{d}/x.h5', 'r') as f:\n        f.name = 'x'\n    return d, d\n",
        "import anndata\ndef _gen(x):\n    yield x\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    v = next(_gen(a))\n    v.name = 'x'\n    return a, a\n",
        "import anndata\ndef _mutate(unused, b):\n    b.name = 'x'\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    _mutate(*[1, a])\n    return a, a\n",
        "import anndata\ndef _mutate(b):\n    b.name = 'x'\ndef load_dataset(d):\n    a = anndata.read_h5ad(f'{d}/x.h5ad', backed='r')\n    _mutate(**{'b': a})\n    return a, a\n",
        "from sklearn.cluster import AgglomerativeClustering\ndef load_dataset(d):\n    fn = lambda E: E(2, 'euclidean', '/elsewhere/cache')\n    return fn(AgglomerativeClustering), d\n",
    ],
)
def test_r6_b1_closes_probe07_dynamic_starstar_and_f2_mutant_gaps(code: str) -> None:
    tools = [
        {"name": "anndata", "version": "0.14.0"},
        {"name": "h5py", "version": "3.16.0"},
        {"name": "scikit-learn", "version": "1.10.0"},
        {"name": "zarr", "version": "3.4.2"},
    ]
    assert lint_adapter_ast(code, tools_used=tools), f"Expected R6 B1 block for:\n{code}"


def test_r6_allows_literal_non_memory_kwargs_and_blocks_literal_memory_kwargs() -> None:
    tools = [{"name": "scikit-learn", "version": "1.10.0"}]
    ok = (
        "from sklearn.cluster import AgglomerativeClustering\n"
        "def load_dataset(d):\n"
        "    m = AgglomerativeClustering(n_clusters=2, **{'compute_distances': True})\n"
        "    return m, d\n"
    )
    assert lint_adapter_ast(ok, tools_used=tools) == []
    bad = (
        "from sklearn.cluster import AgglomerativeClustering\n"
        "def load_dataset(d):\n"
        "    m = AgglomerativeClustering(n_clusters=2, **{'memory': '/elsewhere/cache'})\n"
        "    return m, d\n"
    )
    assert lint_adapter_ast(bad, tools_used=tools)
