"""Offline unit and adversarial security tests for KAN-318 read-only .ipynb array/table extraction."""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
import sys
from typing import Any
import zipfile

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from conftest import build_data_doc, write_data_entry  # noqa: E402

from a4b.cli import main as cli_main  # noqa: E402
from a4b.data_tables import (  # noqa: E402
    CANONICAL_FORMAT,
    MAX_NOTEBOOK_AST_DEPTH,
    DataTableError,
    HostileInputError,
    SourcePolicyError,
    _detect_file_format,
    _read_ipynb_rows,
    check_data_entry,
    ingest_table,
    reproduce_data_entry,
    validate_source_uri,
    verify_data_sources,
)

pytestmark = pytest.mark.usefixtures("no_network")

SYNTHETIC_FEATURE_MAP = {f"GENE{i}": f"MGI:{i:07d}" for i in range(1, 30)}
PMCID = "PMC13840562"
RAW_GH_URI = (
    "https://raw.githubusercontent.com/example-lab/hydra-test/"
    "0123456789abcdef0123456789abcdef01234567/stat_testing.ipynb"
)


def _nb(cells: list[dict[str, Any]], *, nbformat: int = 4, nbformat_minor: int = 0) -> bytes:
    payload = {
        "nbformat": nbformat,
        "nbformat_minor": nbformat_minor,
        "metadata": {},
        "cells": cells,
    }
    return json.dumps(payload).encode("utf-8")


def _code_cell(source: str | list[str], outputs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "cell_type": "code",
        "execution_count": 1,
        "metadata": {},
        "source": source,
        "outputs": outputs or [],
    }


def _md_cell(source: str) -> dict[str, Any]:
    return {"cell_type": "markdown", "metadata": {}, "source": source}


def _spec(
    *,
    table_id: str = "NB_Table1",
    kind: str = "paper_named_repository",
    source_uri: str = RAW_GH_URI,
    supplement_filename: str | None = None,
    repository: str | None = "GitHub",
    accession: str | None = "example-lab/hydra-test",
    listed_in_section: str | None = "Data Availability",
    archive_member: str | None = None,
    sheet: str | None = "cell=1;vars=gene,log2FoldChange,lfcSE,pvalue,padj",
    cell_range: str | None = None,
    encoding: str | None = "utf-8",
    decimal_separator: str = ".",
    feature: str = "gene",
    effect_value: str = "log2FoldChange",
    se: str | None = "lfcSE",
    p_value: str | None = "pvalue",
    p_adjust: str | None = "padj",
    author_hit_flag: str | None = None,
) -> dict[str, Any]:
    return {
        "table_id": table_id,
        "context_id": "CTX_DEMO",
        "experiment_id": "EXP_DEMO_01",
        "taxon": "NCBITaxon:10090",
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": kind,
            "source_uri": source_uri,
            "supplement_filename": supplement_filename,
            "repository": repository,
            "accession": accession,
            "listed_in_section": listed_in_section,
            "archive_member": archive_member,
            "sheet": sheet,
            "cell_range": cell_range,
            "encoding": encoding,
            "decimal_separator": decimal_separator,
        },
        "columns": {
            "feature": feature,
            "effect_metric": "log2FC",
            "effect_value": effect_value,
            "se": se,
            "p_value": p_value,
            "p_adjust": p_adjust,
            "author_hit_flag": author_hit_flag,
        },
        "row_filters": {
            "drop_blank_feature": True,
            "duplicate_feature_policy": "error",
        },
        "low_mapping_reason": None,
    }


# ---------------------------------------------------------------------------
# 1. Static .ipynb extraction & parity with CSV/TSV
# ---------------------------------------------------------------------------


def test_ipynb_paired_np_arrays_modeled_on_issue270_matches_tsv_hash(tmp_path: Path) -> None:
    # Cell 0 includes IPython shell magic (`!pip`) + imports, matching issue #270's real notebook layout.
    # Cell 1 defines static np.array assignments alongside later stats calls and stream output.
    cell0 = _code_cell([
        "!pip install scikit_posthocs\n",
        "\n",
        "import numpy as np\n",
        "from scipy import stats\n",
    ])
    cell1 = _code_cell(
        [
            "# data arrays\n",
            'gene = np.array(["GENE2", "GENE1", "GENE3"])\n',
            "log2FoldChange = np.array([-2.15, 1.42, -0.0])\n",
            "lfcSE = np.array([0.19, 0.21, 0.10])\n",
            "pvalue = np.array([3.1e-28, 1.2e-11, 0.25])\n",
            "padj = np.array([6.1e-24, 4.5e-8, 0.50])\n",
            "wt_group = np.array([6.444, 4.268, 2.918, 3.009])\n",
            "regen_group = np.array([2.238, 1.18, 3.427])\n",
            "\n",
            "stat, p_val = stats.kruskal(wt_group, regen_group)\n",
            "print(stat, p_val)\n",
        ],
        outputs=[{"output_type": "stream", "name": "stdout", "text": ["KW stat: 1.5\n"]}],
    )
    nb_path = tmp_path / "stat_testing.ipynb"
    nb_path.write_bytes(_nb([cell0, cell1]))

    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text(
        "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\n"
        "GENE2\t-2.15\t0.19\t3.1e-28\t6.1e-24\n"
        "GENE1\t1.42\t0.21\t1.2e-11\t4.5e-8\n"
        "GENE3\t-0.0\t0.10\t0.25\t0.50\n",
        encoding="utf-8",
    )

    rec_nb = ingest_table(_spec(), nb_path, feature_map=SYNTHETIC_FEATURE_MAP)
    rec_tsv = ingest_table(
        _spec(
            kind="pmc_supplement",
            source_uri="https://pmc.ncbi.nlm.nih.gov/articles/instance/13840562/bin/TableS1.tsv",
            supplement_filename="TableS1.tsv",
            repository=None,
            accession=None,
            listed_in_section=None,
            sheet=None,
        ),
        tsv_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )

    assert rec_nb["output_fingerprint"]["canonical_format"] == CANONICAL_FORMAT
    assert rec_nb["output_fingerprint"]["sha256"] == rec_tsv["output_fingerprint"]["sha256"]
    assert rec_nb["output_fingerprint"]["emitted_rows"] == 3
    assert [r["feature_id"] for r in rec_nb["top_unclaimed"]] == ["MGI:0000002", "MGI:0000001"]

    # Notebook-wide unambiguous `vars=...` (without cell=) skips Cell 0 `!pip` magic cleanly and resolves Cell 1
    rec_auto = ingest_table(
        _spec(sheet="vars=gene,log2FoldChange,lfcSE,pvalue,padj"),
        nb_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    assert rec_auto["output_fingerprint"]["sha256"] == rec_tsv["output_fingerprint"]["sha256"]

    # Paired unequal-length group arrays modeled on #270 (`wt_group` len 4 vs `regen_group` len 3) fail loudly
    with pytest.raises(DataTableError, match="Mismatched column lengths"):
        ingest_table(
            _spec(sheet="cell=1;vars=wt_group,regen_group", feature="wt_group", effect_value="regen_group", se=None, p_value=None, p_adjust=None),
            nb_path,
            feature_map=SYNTHETIC_FEATURE_MAP,
        )


def test_ipynb_dict_dataframe_list_formats_and_gz_zip_wrappers(tmp_path: Path) -> None:
    cells = [
        _code_cell(
            'df_dict = pd.DataFrame({"gene": ["GENE1", "GENE2"], "log2FC": [1.5, -2.0], "padj": [1e-4, 0.02]})\n'
            'df_rows = pd.DataFrame([["GENE1", 1.5, 1e-4], ["GENE2", -2.0, 0.02]], columns=["gene", "log2FC", "padj"])\n'
            'records = [{"gene": "GENE1", "log2FC": 1.5, "padj": 1e-4}, {"gene": "GENE2", "log2FC": -2.0, "padj": 0.02}]\n'
            'matrix_2d = [["gene", "log2FC", "padj"], ["GENE1", 1.5, 1e-4], ["GENE2", -2.0, 0.02]]\n'
            'series_g = pd.Series(["GENE1", "GENE2"], name="gene")\n'
            'arr_eff = numpy.array([1.5, -2.0], dtype=np.float64)\n'
            'arr_padj = (1e-4, 0.02)\n'
        )
    ]
    nb_bytes = _nb(cells)
    nb_path = tmp_path / "formats.ipynb"
    nb_path.write_bytes(nb_bytes)

    hashes: list[str] = []
    for sel in (
        "cell=0;var=df_dict",
        "cell=0;var=df_rows",
        "cell=0;var=records",
        "cell=0;var=matrix_2d",
        "cell=0;vars=series_g,arr_eff,arr_padj",
    ):
        feat_col = "series_g" if "series_g" in sel else "gene"
        eff_col = "arr_eff" if "series_g" in sel else "log2FC"
        padj_col = "arr_padj" if "series_g" in sel else "padj"
        rec = ingest_table(
            _spec(sheet=sel, feature=feat_col, effect_value=eff_col, se=None, p_value=None, p_adjust=padj_col),
            nb_path,
            feature_map=SYNTHETIC_FEATURE_MAP,
        )
        assert rec["output_fingerprint"]["emitted_rows"] == 2
        hashes.append(rec["output_fingerprint"]["sha256"])
    assert len(set(hashes)) == 1

    # .ipynb.gz
    gz_path = tmp_path / "formats.ipynb.gz"
    with gzip.open(gz_path, "wb") as gz:
        gz.write(nb_bytes)
    rec_gz = ingest_table(
        _spec(source_uri=RAW_GH_URI + ".gz", sheet="cell=0;var=df_dict", effect_value="log2FC", se=None, p_value=None),
        gz_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    assert rec_gz["output_fingerprint"]["sha256"] == hashes[0]

    # .zip with archive_member ending in .ipynb
    zip_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("notebooks/formats.ipynb", nb_bytes)
    rec_zip = ingest_table(
        _spec(
            source_uri="https://zenodo.org/records/12345/files/bundle.zip",
            repository="Zenodo",
            accession="10.5281/zenodo.12345",
            archive_member="notebooks/formats.ipynb",
            sheet="cell=0;var=df_dict",
            effect_value="log2FC",
            se=None,
            p_value=None,
        ),
        zip_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    assert rec_zip["output_fingerprint"]["sha256"] == hashes[0]
    assert rec_zip["input"]["archive_member_sha256"] is not None

    # Extensionless file with .ipynb selector / JSON sniffing
    no_ext = tmp_path / "download_payload"
    no_ext.write_bytes(nb_bytes)
    assert _detect_file_format(no_ext.name, "cell=0;var=df_dict", payload_bytes=nb_bytes) == "ipynb"
    assert _detect_file_format(no_ext.name, "ignored_sheet", payload_bytes=nb_bytes) == "ipynb"
    rec_noext = ingest_table(
        _spec(sheet="cell=0;var=df_dict", effect_value="log2FC", se=None, p_value=None),
        no_ext,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    assert rec_noext["output_fingerprint"]["sha256"] == hashes[0]


def test_ipynb_static_html_csv_and_markdown_outputs(tmp_path: Path) -> None:
    html_out = (
        "<div><script>alert(1)</script>"
        '<table class="dataframe">'
        "<thead><tr><th></th><th>gene</th><th>log2FC</th><th>padj</th></tr></thead>"
        "<tbody><tr><th>0</th><td>GENE1</td><td>1.5</td><td>1e-4</td></tr>"
        "<tr><th>1</th><td>GENE2</td><td>-2.0</td><td>0.02</td></tr></tbody>"
        "</table></div>"
    )
    two_html = "<table><tr><th>a</th></tr><tr><td>1</td></tr></table><table><tr><th>b</th></tr><tr><td>2</td></tr></table>"
    cells = [
        _code_cell(
            "df",
            outputs=[
                {"output_type": "execute_result", "data": {"text/html": [html_out]}},
                {"output_type": "execute_result", "data": {"text/csv": "gene,log2FC,padj\nGENE1,1.5,1e-4\nGENE2,-2.0,0.02\n"}},
                {"output_type": "display_data", "data": {"text/markdown": "| gene | log2FC | padj |\n| --- | --- | --- |\n| GENE1 | 1.5 | 1e-4 |\n| GENE2 | -2.0 | 0.02 |\n"}},
                {"output_type": "execute_result", "data": {"text/html": two_html}},
            ],
        ),
        _md_cell("Summary:\n\n| gene | log2FC | padj |\n| :--- | ---: | :---: |\n| GENE1 | 1.5 | 1e-4 |\n| GENE2 | -2.0 | 0.02 |\n"),
    ]
    nb_path = tmp_path / "outputs.ipynb"
    nb_path.write_bytes(_nb(cells))

    out_hashes = []
    for sel in ("cell=0;output=0", "cell=0;output=1", "cell=0;output=2", "cell=1;table=0"):
        rec = ingest_table(
            _spec(sheet=sel, effect_value="log2FC", se=None, p_value=None),
            nb_path,
            feature_map=SYNTHETIC_FEATURE_MAP,
        )
        assert rec["output_fingerprint"]["emitted_rows"] == 2
        out_hashes.append(rec["output_fingerprint"]["sha256"])
    assert len(set(out_hashes)) == 1

    # Ambiguous multi-table HTML output without table=<k> fails loudly
    with pytest.raises(DataTableError, match="Ambiguous.*2 HTML tables"):
        _read_ipynb_rows(nb_path.read_bytes(), selector="cell=0;output=3", encoding="utf-8")


# ---------------------------------------------------------------------------
# 2. GitHub allowlist, verify_data_sources, check-data, reproduce-data
# ---------------------------------------------------------------------------


def test_github_repository_uri_source_verification_and_reproduction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert validate_source_uri(RAW_GH_URI, "paper_named_repository", "GitHub")
    sha = "0123456789abcdef0123456789abcdef01234567"
    for bad_uri in (
        "https://github.com/example-lab/hydra-test/blob/main/stat_testing.ipynb",
        f"https://raw.githubusercontent.com/example-lab/hydra-test/{sha}/stat_testing.ipynb?token=secret",
        f"https://raw.githubusercontent.com/example-lab/hydra-test/{sha}/%2e%2e/secret.ipynb",
        f"https://raw.githubusercontent.com/example-lab/hydra-test/{sha}/../secret.ipynb",
        "https://raw.githubusercontent.com/example-lab/hydra-test/main/stat_testing.ipynb",
        "https://raw.githubusercontent.com/example-lab/hydra-test/refs/heads/main/stat_testing.ipynb",
        "https://raw.githubusercontent.com/example-lab/hydra-test/0123abcd/stat_testing.ipynb",
        f"https://raw.githubusercontent.com/example-lab/hydra-test/{sha}//stat_testing.ipynb",
        f"https://raw.githubusercontent.com/example-lab/hydra-test/{sha}/stat_testing.ipynb/",
        "https://raw.githubusercontent.com/only-two/segments",
        f"http://raw.githubusercontent.com/example-lab/hydra-test/{sha}/stat_testing.ipynb",
    ):
        with pytest.raises(SourcePolicyError):
            validate_source_uri(bad_uri, "paper_named_repository", "GitHub")

    nb_bytes = _nb([
        _code_cell('tbl = {"gene": ["GENE1"], "log2FoldChange": [1.42], "lfcSE": [0.21], "pvalue": [1.2e-11], "padj": [4.5e-8]}')
    ])
    nb_path = tmp_path / "stat_testing.ipynb"
    nb_path.write_bytes(nb_bytes)

    tbl = ingest_table(_spec(sheet="cell=0;var=tbl"), nb_path, feature_map=SYNTHETIC_FEATURE_MAP)
    pdir = tmp_path / PMCID
    pdir.mkdir()
    doc = build_data_doc([tbl], paper_id=PMCID, contributor="alice-contrib", contributor_id=1001)
    write_data_entry(pdir, doc["tables"], paper_id=PMCID, contributor="alice-contrib", contributor_id=1001)

    xml_ok = (
        f'<?xml version="1.0"?><article xmlns:xlink="http://www.w3.org/1999/xlink">'
        f'<front><article-meta><article-id pub-id-type="pmcid">{PMCID}</article-id>'
        "</article-meta></front><body><p>Scripts are at "
        '<ext-link ext-link-type="uri" xlink:href="https://github.com/example-lab/hydra-test">'
        "https://github.com/example-lab/hydra-test</ext-link>.</p></body></article>"
    ).encode("utf-8")

    gh_calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "a4b.data_tables.verify_github_commit_reachable",
        lambda owner, repo, csha, **kw: gh_calls.append((owner, repo, csha)),
    )
    chk = check_data_entry(pdir, repo_root=REPO_ROOT, verify_sources=True, source_fetcher=lambda _: xml_ok)
    assert chk["passed"], chk["errors"]
    assert gh_calls == [("example-lab", "hydra-test", sha)]

    xml_missing = xml_ok.replace(b"example-lab/hydra-test", b"other-lab/other-repo")
    chk_fail = check_data_entry(pdir, repo_root=REPO_ROOT, verify_sources=True, source_fetcher=lambda _: xml_missing)
    assert not chk_fail["passed"]
    assert any("example-lab/hydra-test" in e for e in chk_fail["errors"])

    # Independent reproduction via reproduce_data_entry (including --fetch style suffix handling)
    receipt, _ = reproduce_data_entry(
        pdir,
        contributor="bob-repro",
        contributor_id=2002,
        table_files={"NB_Table1": nb_path},
        feature_map=SYNTHETIC_FEATURE_MAP,
        repo_root=REPO_ROOT,
    )
    assert receipt["tables"][0]["status"] == "match"
    chk_repro = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert chk_repro["passed"]
    assert chk_repro["verification_status"]["NB_Table1"]["status"] == "reproduced"

    # Also test CLI ingest-table smoke test on .ipynb
    spec_path = tmp_path / "spec.yaml"
    spec_path.write_text(yaml.safe_dump(_spec(sheet="cell=0;var=tbl")), encoding="utf-8")
    # Default Registry load cannot map synthetic GENE1, so check CLI error formatting or pass valid check-data CLI
    assert cli_main(["check-data", str(pdir), "--json"]) == 0


# ---------------------------------------------------------------------------
# 3. Adversarial security & fail-closed tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "malicious_code",
    [
        'x = __import__("os").system("echo pwned")',
        'x = eval("[1, 2]")',
        'x = exec("import os")',
        'x = open("/etc/passwd").read()',
        'x = [i for i in range(5)]',
        'x = f"GENE{1}"',
        'x = [1 + 2, 3]',
        'x = np.arange(5)',
        'x = np.array(*[[1, 2]])',
        'x = np.array([1, 2], **{"dtype": float})',
        'x = np.array([1, 2], copy=True)',
        'x = {**{"gene": ["GENE1"]}}',
        'x = pd.DataFrame({"gene": ["GENE1"]}, index=[0])',
        'x = stats.kruskal([1, 2], [3, 4])',
        'x = os.path.join("a", "b")',
        'x = np.system("id")',
        'x = [b"bytes_not_allowed"]',
        'x = [1j]',
        'x = [True + 1]',
        'x = -True',
    ],
)
def test_ipynb_refuses_code_injection_and_dynamic_expressions_without_execution(
    tmp_path: Path, malicious_code: str
) -> None:
    sentinel = tmp_path / "pwned_sentinel.txt"
    code = malicious_code.replace("echo pwned", f"touch {sentinel}")
    nb_bytes = _nb([_code_cell(code)])
    with pytest.raises(DataTableError):
        _read_ipynb_rows(nb_bytes, selector="cell=0;var=x", encoding="utf-8")
    assert not sentinel.exists()


def test_ipynb_refuses_mutated_conditional_reassigned_and_ambiguous_vars() -> None:
    # Conditional assignment
    nb_cond = _nb([_code_cell('if True:\n    x = {"gene": ["GENE1"], "v": [1.0]}\n')])
    with pytest.raises(DataTableError, match="conditional, mutated, or dynamic"):
        _read_ipynb_rows(nb_cond, selector="cell=0;var=x", encoding="utf-8")

    # Augmented / mutated assignment
    nb_aug = _nb([_code_cell('x = ["GENE1"]\nx += ["GENE2"]\ny = [1.0, 2.0]\n')])
    with pytest.raises(DataTableError, match="conditional, mutated, or dynamic"):
        _read_ipynb_rows(nb_aug, selector="cell=0;vars=x,y", encoding="utf-8")

    # Reassigned variable in same cell
    nb_dup = _nb([_code_cell('x = {"gene": ["GENE1"], "v": [1.0]}\nx = {"gene": ["GENE2"], "v": [2.0]}\n')])
    with pytest.raises(DataTableError, match="assigned multiple times"):
        _read_ipynb_rows(nb_dup, selector="cell=0;var=x", encoding="utf-8")

    # Ambiguous variable across multiple cells when cell= omitted
    nb_ambig = _nb([
        _code_cell('x = {"gene": ["GENE1"], "v": [1.0]}'),
        _code_cell('x = {"gene": ["GENE2"], "v": [2.0]}'),
    ])
    with pytest.raises(DataTableError, match="Ambiguous.*multiple .ipynb cells"):
        _read_ipynb_rows(nb_ambig, selector="var=x", encoding="utf-8")


def test_ipynb_ast_bombs_json_bombs_caps_and_html_masquerading(tmp_path: Path) -> None:
    # 1. Nested AST depth bomb (exceeds MAX_NOTEBOOK_AST_DEPTH without RecursionError)
    depth = MAX_NOTEBOOK_AST_DEPTH + 10
    deep_expr = "x = " + ("[" * depth) + "1" + ("]" * depth)
    nb_deep_ast = _nb([_code_cell(deep_expr)])
    with pytest.raises(HostileInputError, match="depth cap"):
        _read_ipynb_rows(nb_deep_ast, selector="cell=0;var=x", encoding="utf-8")

    # 2. AST node cap
    nb_many_nodes = _nb([_code_cell("x = " + repr(list(range(200))))])
    with pytest.raises(HostileInputError, match="AST exceeds hard cap"):
        _read_ipynb_rows(nb_many_nodes, selector="cell=0;var=x", encoding="utf-8", max_ast_nodes=50)

    # 3. JSON nesting bomb
    deep_json = b'{"nbformat": 4, "cells": ' + (b"[" * 2000) + (b"]" * 2000) + b"}"
    with pytest.raises(HostileInputError, match="nesting depth"):
        _read_ipynb_rows(deep_json, selector="cell=0;var=x", encoding="utf-8")

    # 4. Huge array exceeding max_rows / max_notebook_bytes
    nb_big_rows = _nb([_code_cell('a = ["GENE1"] * 1\ntbl = {"gene": ["G1","G2","G3","G4","G5","G6"], "v": [1,2,3,4,5,6]}')])
    with pytest.raises(HostileInputError, match="hard cap of 5 rows"):
        _read_ipynb_rows(nb_big_rows, selector="cell=0;var=tbl", encoding="utf-8", max_rows=5)

    nb_path = tmp_path / "capped.ipynb"
    nb_path.write_bytes(_nb([_code_cell('tbl = {"gene": ["GENE1"], "log2FoldChange": [1.0]}')]))
    with pytest.raises(HostileInputError, match="exceeding hard cap"):
        ingest_table(
            _spec(sheet="cell=0;var=tbl", se=None, p_value=None, p_adjust=None),
            nb_path,
            feature_map=SYNTHETIC_FEATURE_MAP,
            max_notebook_bytes=20,
        )

    # 5. HTML / error page masquerading as .ipynb (e.g. GitHub blob page or 404 page)
    for fake_payload in (
        b"<!DOCTYPE html><html><body>GitHub Blob Page</body></html>",
        b"<html><head><title>404 Not Found</title></head></html>",
        b"<?xml version='1.0'?><Error><Code>AccessDenied</Code></Error>",
        b'{"message": "Not Found", "documentation_url": "https://docs.github.com"}',
        b'{"nbformat": 3, "cells": []}',
        b'{"nbformat": 4, "cells": [{"cell_type": "code", "source": "x = [NaN]"}]}'.replace(b'"x = [NaN]"', b"NaN"),
        b"\xff\xfe{\x00",
        b'{"nbformat": 4, "cells": []}\x00',
        b"{not valid json",
    ):
        fake_path = tmp_path / "fake.ipynb"
        fake_path.write_bytes(fake_payload)
        with pytest.raises(DataTableError):
            ingest_table(
                _spec(sheet="cell=0;var=tbl", se=None, p_value=None, p_adjust=None),
                fake_path,
                feature_map=SYNTHETIC_FEATURE_MAP,
            )

    # 6. Symlink refusal on .ipynb
    sym_path = tmp_path / "link.ipynb"
    sym_path.symlink_to(nb_path)
    with pytest.raises(ValueError, match="symlink"):
        ingest_table(
            _spec(sheet="cell=0;var=tbl", se=None, p_value=None, p_adjust=None),
            sym_path,
            feature_map=SYNTHETIC_FEATURE_MAP,
        )


@pytest.mark.parametrize(
    ("code", "selector", "err_match"),
    [
        ('d = {"gene": ["G1"], "gene": ["G2"]}', "cell=0;var=d", "Duplicate key"),
        ('d = {"gene": ["G1", "G2"], "v": [1.0]}', "cell=0;var=d", "Mismatched column lengths"),
        ('r = [["gene", "v"], ["G1", 1.0], ["G2"]]', "cell=0;var=r", "Ragged 2D array"),
        ('r = [["gene", "gene"], ["G1", 1.0]]', "cell=0;var=r", "Duplicate column header"),
        ('r = [{"gene": "G1", "v": 1.0}, {"gene": "G2"}]', "cell=0;var=r", "Inconsistent dict keys"),
        ('d = {"gene": [["nested"]], "v": [1.0]}', "cell=0;var=d", "nested non-scalar"),
        ("arr = [1.0, 2.0]", "cell=0;var=arr", "1D array"),
        ("a = [1.0, 2.0]\nb = [3.0]", "cell=0;vars=a,b", "Mismatched column lengths"),
        ('d = {"gene": ["G1"], "v": [1.0]}', None, "selector is required"),
        ('d = {"gene": ["G1"], "v": [1.0]}', "", "selector is required"),
        ('d = {"gene": ["G1"], "v": [1.0]}', "cell=0;bogus=1", "Unsupported .ipynb selector key"),
        ('d = {"gene": ["G1"], "v": [1.0]}', "cell=0;cell=0;var=d", "Duplicate .ipynb selector key"),
        ('d = {"gene": ["G1"], "v": [1.0]}', "cell=-1;var=d", "non-negative integer"),
        ('d = {"gene": ["G1"], "v": [1.0]}', "cell=0;var=123bad", "valid Python identifier"),
        ('d = {"gene": ["G1"], "v": [1.0]}', "cell=0;vars=a,a", "duplicate variable"),
        ('d = {"gene": ["G1"], "v": [1.0]}', "output=0", "requires 'cell="),
        ('d = {"gene": ["G1"], "v": [1.0]}', "cell=5;var=d", "out of range"),
        ('d = {"gene": ["G1"], "v": [1.0]}', "cell=0;var=missing_var", "not assigned statically"),
    ],
)
def test_ipynb_structural_and_selector_failures_fail_loudly(
    code: str, selector: str | None, err_match: str
) -> None:
    nb_bytes = _nb([_code_cell(code)])
    with pytest.raises(DataTableError, match=err_match):
        _read_ipynb_rows(nb_bytes, selector=selector, encoding="utf-8")


def test_ipynb_rejects_cell_range_and_malformed_html_tables(tmp_path: Path) -> None:
    nb_path = tmp_path / "valid.ipynb"
    nb_path.write_bytes(_nb([_code_cell('d = {"gene": ["GENE1"], "log2FoldChange": [1.0]}')]))
    with pytest.raises(DataTableError, match="cell_range is only supported for Excel"):
        ingest_table(
            _spec(sheet="cell=0;var=d", cell_range="A1:B2", se=None, p_value=None, p_adjust=None),
            nb_path,
            feature_map=SYNTHETIC_FEATURE_MAP,
        )

    for bad_html in (
        '<table><tr><th>a</th></tr><tr><td colspan="2">1</td></tr></table>',
        "<table><tr><th>a</th></tr><table><tr><td>nested</td></tr></table></table>",
        "<table><tr><th>a</th><th>b</th></tr><tr><td>1</td></tr></table>",
        "<table><tr><th>a</th></tr>",
        "<div>no table here</div>",
    ):
        nb_bad = _nb([
            _code_cell("x", outputs=[{"output_type": "execute_result", "data": {"text/html": bad_html}}])
        ])
        with pytest.raises(DataTableError):
            _read_ipynb_rows(nb_bad, selector="cell=0;output=0", encoding="utf-8")


def test_ipynb_handles_nan_inf_and_non_finite_tracking(tmp_path: Path) -> None:
    nb_bytes = _nb([
        _code_cell(
            'gene = np.array(["GENE1", "GENE2", "GENE3"])\n'
            "log2FoldChange = np.array([1.5, np.nan, -np.inf])\n"
            "pvalue = [1e-5, 0.1, 0.2]\n"
        )
    ])
    nb_path = tmp_path / "nan_inf.ipynb"
    nb_path.write_bytes(nb_bytes)
    rec = ingest_table(
        _spec(sheet="cell=0;vars=gene,log2FoldChange,pvalue", se=None, p_adjust=None),
        nb_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    assert rec["output_fingerprint"]["emitted_rows"] == 1
    assert rec["exclusions_summary"]["by_reason"]["non_finite_effect"] == 2


def test_ipynb_refuses_inplace_mutations_and_cross_cell_mutations() -> None:
    cases = [
        ('g = ["GENE1", "GENE2"]\ng[0] = "GENE9"\nv = [1.0, 2.0]', "cell=0;vars=g,v"),
        ('t = {"g": ["GENE1"], "v": [1.0]}\nt["v"] = [2.0]', "cell=0;var=t"),
        ('g = ["GENE1", "GENE2"]\ndel g[0]\nv = [1.0]', "cell=0;vars=g,v"),
        ('t = {"g": ["GENE1"], "v": [1.0]}\nt.columns = ["a", "b"]', "cell=0;var=t"),
        ('t = {"g": ["GENE1"], "v": [1.0]}\ndel t.attr', "cell=0;var=t"),
        ('g = ["GENE1"]\ng.append("GENE2")\nv = [1.0]', "cell=0;vars=g,v"),
        ('g = ["GENE2", "GENE1"]\ng.sort()\nv = [1.0, 2.0]', "cell=0;vars=g,v"),
        ('t = {"g": ["GENE1"], "v": [1.0]}\nt["g"].append("GENE2")', "cell=0;var=t"),
        ('g = ["GENE1"]\nz = (g := ["GENE2"])\nv = [1.0]', "cell=0;vars=g,v"),
    ]
    for src, sel in cases:
        with pytest.raises(DataTableError, match="conditional, mutated, or dynamic"):
            _read_ipynb_rows(_nb([_code_cell(src)]), selector=sel, encoding="utf-8")

    cross_cell_sub = _nb([
        _code_cell('g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]'),
        _code_cell('g[0] = "GENE9"'),
    ])
    with pytest.raises(DataTableError, match="conditional, mutated, or dynamic"):
        _read_ipynb_rows(cross_cell_sub, selector="vars=g,v", encoding="utf-8")

    cross_cell_method = _nb([
        _code_cell('g = ["GENE1"]\nv = [1.0]'),
        _code_cell('g.append("GENE2")'),
    ])
    with pytest.raises(DataTableError, match="conditional, mutated, or dynamic"):
        _read_ipynb_rows(cross_cell_method, selector="vars=g,v", encoding="utf-8")


def test_ipynb_large_integer_json_dos_and_float_overflow(tmp_path: Path) -> None:
    json_big_int = b'{"nbformat": 4, "cells": [], "dos": ' + b"9" * 5000 + b"}"
    with pytest.raises(HostileInputError, match="safety limits"):
        _read_ipynb_rows(json_big_int, selector="cell=0;var=x", encoding="utf-8")

    p_400 = tmp_path / "int400.ipynb"
    p_400.write_bytes(_nb([_code_cell('g = ["GENE1"]\nv = [' + ("1" + "0" * 400) + "]")]))
    rec = ingest_table(
        _spec(sheet="cell=0;vars=g,v", feature="g", effect_value="v", se=None, p_value=None, p_adjust=None),
        p_400,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    assert rec["output_fingerprint"]["emitted_rows"] == 0
    assert rec["exclusions_summary"]["by_reason"]["non_finite_effect"] == 1


def test_ipynb_html_rejects_unclosed_tr_and_cells() -> None:
    for bad_html in (
        "<table><tr><th>gene</th><th>v</th><tr><td>GENE1</td><td>1.0</td></tr></table>",
        "<table><tr><th>gene</th><th>v</th></tr><tr><td>GENE1</td><td>1.0</td></table>",
        "<table><tr><th>gene<th>v</th></tr><tr><td>GENE1</td><td>1.0</td></tr></table>",
        "<table><tr><th>gene</th><th>v</th></tr><tr><td>GENE1</td><td>1.0</table>",
    ):
        nb_bad = _nb([
            _code_cell("df", outputs=[{"output_type": "execute_result", "data": {"text/html": bad_html}}])
        ])
        with pytest.raises(DataTableError, match="Unclosed HTML"):
            _read_ipynb_rows(nb_bad, selector="cell=0;output=0", encoding="utf-8")


def test_github_accession_must_match_raw_uri_owner_and_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.request
    from a4b.data_tables import fetch_allowlisted_source

    bad_repo_uri = (
        "https://raw.githubusercontent.com/attacker-user/unrelated-repo/"
        "0123456789abcdef0123456789abcdef01234567/evil.ipynb"
    )
    assert validate_source_uri(
        RAW_GH_URI, "paper_named_repository", "GitHub", accession="Example-Lab/Hydra-Test"
    )
    with pytest.raises(SourcePolicyError, match="does not match GitHub accession"):
        validate_source_uri(
            bad_repo_uri,
            "paper_named_repository",
            "GitHub",
            accession="example-lab/hydra-test",
        )

    nb_path = tmp_path / "stat_testing.ipynb"
    nb_path.write_bytes(_nb([_code_cell('tbl = {"gene": ["GENE1"], "log2FoldChange": [1.42]}')]))
    with pytest.raises(SourcePolicyError, match="does not match GitHub accession"):
        ingest_table(
            _spec(
                source_uri=bad_repo_uri,
                accession="example-lab/hydra-test",
                sheet="cell=0;var=tbl",
                se=None,
                p_value=None,
                p_adjust=None,
            ),
            nb_path,
            feature_map=SYNTHETIC_FEATURE_MAP,
        )

    with pytest.raises(SourcePolicyError, match="does not match GitHub accession"):
        fetch_allowlisted_source(
            bad_repo_uri,
            "paper_named_repository",
            "GitHub",
            accession="example-lab/hydra-test",
        )

    # Redirect target to a different owner/repo is also refused when accession is passed
    captured_handlers: list[Any] = []
    real_build_opener = urllib.request.build_opener

    def _capture_opener(*handlers: Any) -> Any:
        captured_handlers.extend(handlers)
        opener = real_build_opener(*handlers)

        class _OkResp:
            def __init__(self) -> None:
                self._done = False

            def read(self, n: int = -1) -> bytes:
                if self._done:
                    return b""
                self._done = True
                return b"{}"

            def __enter__(self) -> "_OkResp":
                return self

            def __exit__(self, *a: Any) -> bool:
                return False

        opener.open = lambda req, timeout=None: _OkResp()  # type: ignore[method-assign]
        return opener

    monkeypatch.setattr("a4b.data_tables.verify_github_commit_reachable", lambda *a, **k: None)
    monkeypatch.setattr(urllib.request, "build_opener", _capture_opener)
    fetch_allowlisted_source(
        RAW_GH_URI,
        "paper_named_repository",
        "GitHub",
        accession="example-lab/hydra-test",
    )
    redir_handler = captured_handlers[-1]
    fake_req = urllib.request.Request(RAW_GH_URI)
    with pytest.raises(SourcePolicyError, match="does not match GitHub accession"):
        redir_handler.redirect_request(fake_req, None, 302, "Found", {}, bad_repo_uri)

    # Hand-edited data.yaml with mismatched source_uri vs accession is caught by check_data_entry and verify_data_sources
    tbl = ingest_table(
        _spec(sheet="cell=0;var=tbl", se=None, p_value=None, p_adjust=None),
        nb_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    tbl["source"]["source_uri"] = bad_repo_uri
    pdir = tmp_path / PMCID
    pdir.mkdir()
    doc = build_data_doc([tbl], paper_id=PMCID, contributor="alice-contrib", contributor_id=1001)
    write_data_entry(pdir, doc["tables"], paper_id=PMCID, contributor="alice-contrib", contributor_id=1001)
    xml_ok = (
        f'<?xml version="1.0"?><article xmlns:xlink="http://www.w3.org/1999/xlink">'
        f'<front><article-meta><article-id pub-id-type="pmcid">{PMCID}</article-id>'
        "</article-meta></front><body><p>"
        '<ext-link ext-link-type="uri" xlink:href="https://github.com/example-lab/hydra-test">'
        "https://github.com/example-lab/hydra-test</ext-link></p></body></article>"
    ).encode("utf-8")

    chk_offline = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert not chk_offline["passed"]
    assert any("does not match GitHub accession" in e for e in chk_offline["errors"])

    chk_online = check_data_entry(pdir, repo_root=REPO_ROOT, verify_sources=True, source_fetcher=lambda _: xml_ok)
    assert not chk_online["passed"]

    vres = verify_data_sources(doc, source_fetcher=lambda _: xml_ok)
    assert not vres["passed"]
    assert any("does not match GitHub accession" in e for e in vres["errors"])


def test_github_accession_rejects_suffix_and_partial_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("a4b.data_tables.verify_github_commit_reachable", lambda *a, **k: None)
    acc = "lab/hydra"
    uri = f"https://raw.githubusercontent.com/{acc}/0123456789abcdef0123456789abcdef01234567/x.ipynb"
    nb_path = tmp_path / "x.ipynb"
    nb_path.write_bytes(_nb([_code_cell('tbl = {"gene": ["GENE1"], "log2FoldChange": [1.42]}')]))
    tbl = ingest_table(
        _spec(sheet="cell=0;var=tbl", accession=acc, source_uri=uri, se=None, p_value=None, p_adjust=None),
        nb_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    doc = build_data_doc([tbl], paper_id=PMCID, contributor="alice-contrib", contributor_id=1001)

    for cited_url in (
        "https://github.com/smith-lab/hydra-analysis",
        "https://github.com/smith_lab/hydra.v2",
        "https://github.com/org/lab/hydra/blob/main/x.ipynb",
        "https://gitlab.com/lab/hydra",
        "https://evilgithub.com/lab/hydra",
    ):
        xml_bad = (
            f'<?xml version="1.0"?><article xmlns:xlink="http://www.w3.org/1999/xlink"><front><article-meta>'
            f'<article-id pub-id-type="pmcid">{PMCID}</article-id></article-meta></front><body><p>'
            f'<ext-link ext-link-type="uri" xlink:href="{cited_url}">{cited_url}</ext-link>'
            "</p></body></article>"
        ).encode("utf-8")
        res = verify_data_sources(doc, source_fetcher=lambda _: xml_bad)
        assert not res["passed"], f"Should have refused {cited_url}"

    for ok_url in (
        "https://github.com/lab/hydra",
        "https://github.com/lab/hydra.git",
        "https://github.com/lab/hydra/blob/main/x.ipynb",
    ):
        xml_good = (
            f'<?xml version="1.0"?><article xmlns:xlink="http://www.w3.org/1999/xlink"><front><article-meta>'
            f'<article-id pub-id-type="pmcid">{PMCID}</article-id></article-meta></front><body><p>'
            f'<ext-link ext-link-type="uri" xlink:href="{ok_url}">{ok_url}</ext-link>'
            "</p></body></article>"
        ).encode("utf-8")
        res = verify_data_sources(doc, source_fetcher=lambda _: xml_good)
        assert res["passed"], f"Should have accepted {ok_url}: {res['errors']}"


def test_ipynb_magic_line_does_not_suppress_cross_cell_ambiguity_or_mutations() -> None:
    nb_ambig = _nb([
        _code_cell('!pip install foo\nx = ["GENE1"]\ny = [1.0]'),
        _code_cell('x = ["GENE2"]\ny = [2.0]'),
    ])
    with pytest.raises(DataTableError, match="Ambiguous.*multiple .ipynb cells"):
        _read_ipynb_rows(nb_ambig, selector="vars=x,y", encoding="utf-8")

    nb_magic_assign = _nb([
        _code_cell('%time x = ["GENE1"]\ny = [1.0]'),
    ])
    with pytest.raises(DataTableError, match="magic line"):
        _read_ipynb_rows(nb_magic_assign, selector="vars=x,y", encoding="utf-8")

    nb_shell_target_eq = _nb([
        _code_cell('!echo x=1\nx = ["GENE1"]\ny = [1.0]'),
    ])
    with pytest.raises(DataTableError, match="magic line"):
        _read_ipynb_rows(nb_shell_target_eq, selector="vars=x,y", encoding="utf-8")

    nb_magic_mutate = _nb([
        _code_cell('!pip install foo\nx[0] = "GENE9"'),
        _code_cell('x = ["GENE1"]\ny = [1.0]'),
    ])
    with pytest.raises(DataTableError, match="conditional, mutated, or dynamic"):
        _read_ipynb_rows(nb_magic_mutate, selector="vars=x,y", encoding="utf-8")


def test_r3_cell_pin_cross_cell_writes_and_strict_magic_refusal() -> None:
    # B1: cell=<idx> must still scan all other code cells for writes/reassignments/subscripts/del
    base_cell = 'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'
    for later in (
        'g = ["GENE8", "GENE9"]',
        'g[0] = "GENE9"',
        "v *= 2",
        "del g",
        'h = g\nh[0] = "GENE9"',
        'exec("g = [\'GENE8\']")',
        'globals()["g"] = ["GENE8"]',
        "%run make_g.py",
        "%store -r g",
    ):
        with pytest.raises(DataTableError):
            _read_ipynb_rows(_nb([_code_cell(base_cell), _code_cell(later)]), selector="cell=0;vars=g,v", encoding="utf-8")

    # Kills magic_lines_skipped_in_strict_mode mutant
    nb_strict_magic = _nb([_code_cell('!pip install foo\nx = {"gene": ["GENE1"], "v": [1.0]}')])
    with pytest.raises(DataTableError, match="Failed to parse Python AST"):
        _read_ipynb_rows(nb_strict_magic, selector="cell=0;var=x", encoding="utf-8")


def test_r3_pandas_truncated_html_and_html_markdown_mutant_gaps() -> None:
    # B2: ellipsis row refused
    rows = "".join(f"<tr><th>{i}</th><td>GENE{i}</td><td>{i}.5</td></tr>" for i in range(5))
    rows += "<tr><th>...</th><td>...</td><td>...</td></tr>"
    rows += "".join(f"<tr><th>{i}</th><td>GENE{i}</td><td>{i}.5</td></tr>" for i in range(95, 100))
    trunc_html = (
        '<div><table border="1" class="dataframe"><thead><tr><th></th><th>gene</th><th>v</th></tr></thead>'
        f"<tbody>{rows}</tbody></table><p>100 rows \u00d7 2 columns</p></div>"
    )
    nb_trunc = _nb([_code_cell("df", outputs=[{"output_type": "execute_result", "data": {"text/html": trunc_html}}])])
    with pytest.raises(DataTableError, match="Truncated HTML table"):
        _read_ipynb_rows(nb_trunc, selector="cell=0;output=0", encoding="utf-8")

    # B2: footer dimension mismatch without ellipsis row also refused
    rows_no_dots = "".join(f"<tr><th>{i}</th><td>GENE{i}</td><td>{i}.5</td></tr>" for i in range(5))
    footer_mismatch_html = (
        '<div><table class="dataframe"><thead><tr><th></th><th>gene</th><th>v</th></tr></thead>'
        f"<tbody>{rows_no_dots}</tbody></table><p>50 rows x 2 columns</p></div>"
    )
    nb_fm = _nb([_code_cell("df", outputs=[{"output_type": "execute_result", "data": {"text/html": footer_mismatch_html}}])])
    with pytest.raises(DataTableError, match="Truncated HTML table"):
        _read_ipynb_rows(nb_fm, selector="cell=0;output=0", encoding="utf-8")

    # B2: ellipsis column in header refused
    col_trunc_html = (
        '<table><thead><tr><th>gene</th><th>...</th><th>v</th></tr></thead>'
        '<tbody><tr><td>GENE1</td><td>...</td><td>1.0</td></tr></tbody></table>'
    )
    nb_ct = _nb([_code_cell("df", outputs=[{"output_type": "execute_result", "data": {"text/html": col_trunc_html}}])])
    with pytest.raises(DataTableError, match="ellipsis column"):
        _read_ipynb_rows(nb_ct, selector="cell=0;output=0", encoding="utf-8")

    # Non-truncated pandas HTML with matching show_dimensions footer is accepted
    ok_dim_html = (
        '<div><table class="dataframe"><thead><tr><th></th><th>gene</th><th>v</th></tr></thead>'
        '<tbody><tr><th>0</th><td>GENE1</td><td>1.0</td></tr><tr><th>1</th><td>GENE2</td><td>2.0</td></tr></tbody>'
        '</table><p>2 rows \u00d7 2 columns</p></div>'
    )
    nb_ok_dim = _nb([_code_cell("df", outputs=[{"output_type": "execute_result", "data": {"text/html": ok_dim_html}}])])
    hdr, parsed_rows = _read_ipynb_rows(nb_ok_dim, selector="cell=0;output=0", encoding="utf-8")
    assert hdr == ["", "gene", "v"]
    assert len(parsed_rows) == 2

    # Kills unclosed_table_at_eof_allowed mutant (complete table followed by unclosed table with table=0)
    unclosed_second = (
        "<table><tr><th>gene</th><th>v</th></tr><tr><td>GENE1</td><td>1.0</td></tr></table>"
        "<table><tr><td>unclosed"
    )
    nb_u2 = _nb([_code_cell("df", outputs=[{"output_type": "execute_result", "data": {"text/html": unclosed_second}}])])
    with pytest.raises(DataTableError, match="Unclosed HTML"):
        _read_ipynb_rows(nb_u2, selector="cell=0;output=0;table=0", encoding="utf-8")

    # Kills ragged_markdown_row_allowed mutant
    nb_ragged_md = _nb([_md_cell("| gene | v |\n| --- | --- |\n| GENE1 | 1.0 |\n| GENE2 |\n")])
    with pytest.raises(DataTableError, match="Ragged Markdown table row"):
        _read_ipynb_rows(nb_ragged_md, selector="cell=0;table=0", encoding="utf-8")


def test_r3_b4_alias_dynamic_calls_magics_and_dtype_restrictions() -> None:
    base = 'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'
    for src, sel in (
        (base + 'h = g\nh[0] = "GENE9"\n', "cell=0;vars=g,v"),
        (base + 'x = d["g"]\n', "cell=0;vars=d,v"),
        ('d = {"gene": ["GENE1"], "v": [1.0]}\nx = d["gene"]\nx.append("GENE2")\n', "cell=0;var=d"),
        ('d = {"gene": ["GENE1"], "v": [1.0]}\nfor col in d.values():\n    col.append("GENE2")\n', "cell=0;var=d"),
        (base + 'exec("g = [\'GENE8\', \'GENE9\']")', "vars=g,v"),
        (base + 'eval("1+1")', "vars=g,v"),
        (base + 'globals()["g"] = ["GENE8", "GENE9"]', "vars=g,v"),
        (base + 'locals()["g"] = ["GENE8", "GENE9"]', "vars=g,v"),
        (base + 'vars()["g"] = ["GENE8", "GENE9"]', "vars=g,v"),
        (base + 'get_ipython().user_ns["g"] = ["GENE8", "GENE9"]', "vars=g,v"),
        ("%run make_g.py\n" + base, "vars=g,v"),
        ("%store -r g\n" + base, "vars=g,v"),
        ("%load make_g.py\n" + base, "vars=g,v"),
        ("%%writefile x.py\n" + base, "vars=g,v"),
        ("%%script false\n" + base, "vars=g,v"),
        ('g = ["GENE1", "GENE2"]\nv = np.array([1.5, 2.7], dtype=int)', "cell=0;vars=g,v"),
        ('g = np.array(["GENE1", "GENE2"], dtype="U1")\nv = [1.0, 2.0]', "cell=0;vars=g,v"),
        ('g = ["GENE1", "GENE2"]\nv = np.array([1.5, 2.7], dtype=np.float16)', "cell=0;vars=g,v"),
        ('g = ["GENE1", "GENE2"]\nv = np.array([1, 2], dtype=bool)', "cell=0;vars=g,v"),
        ('g = ["GENE1", "GENE2"]\nv = np.array([1, 2], dtype=str)', "cell=0;vars=g,v"),
        ('g = ["GENE1", "GENE2"]\nv = np.array(["1.5", "2.7"], dtype=float)', "cell=0;vars=g,v"),
        ('g = ["GENE1", "GENE2"]\nv = np.array([1.0, 2.0], copy=True)', "cell=0;vars=g,v"),
    ):
        with pytest.raises(DataTableError):
            _read_ipynb_rows(_nb([_code_cell(src)]), selector=sel, encoding="utf-8")

    # dtype=object preserves values cleanly
    hdr, rows = _read_ipynb_rows(
        _nb([_code_cell('g = np.array(["GENE1", "GENE2"], dtype=object)\nv = np.array([1.5, 2.7], dtype="float64")')]),
        selector="cell=0;vars=g,v",
        encoding="utf-8",
    )
    assert hdr == ["g", "v"]
    assert rows == [(1, ["GENE1", 1.5]), (2, ["GENE2", 2.7])]


def test_r3_json_constants_cell_cap_resource_bounds_and_unknown_encoding(tmp_path: Path) -> None:
    # Kills json_constants_allowed mutant
    nb_nan_json = (
        b'{"nbformat": 4, "nbformat_minor": 0, "metadata": {"x": NaN}, '
        b'"cells": [{"cell_type": "code", "execution_count": 1, "metadata": {}, '
        b'"source": "tbl = {\\"gene\\": [\\"GENE1\\"], \\"v\\": [1.0]}", "outputs": []}]}'
    )
    with pytest.raises(DataTableError, match="Non-standard JSON constant"):
        _read_ipynb_rows(nb_nan_json, selector="cell=0;var=tbl", encoding="utf-8")

    # Kills cell_cap_off mutant
    nb_three = _nb([
        _code_cell("a = 1"),
        _code_cell("b = 2"),
        _code_cell('tbl = {"gene": ["GENE1"], "v": [1.0]}'),
    ])
    with pytest.raises(HostileInputError, match="exceeding cap of 2"):
        _read_ipynb_rows(nb_three, selector="cell=2;var=tbl", encoding="utf-8", max_cells=2)

    # F9: quadratic HTML guards and HTML size cap fail fast
    for bad_html in (
        "<!--" * 40_000,
        "<a" * 40_000,
        "<table><tr><th>gene</th><th>v</th></tr><tr><td>GENE1</td><td>1.0</td></tr></table>" + ("<!--" * 50),
    ):
        nb_q = _nb([_code_cell("df", outputs=[{"output_type": "execute_result", "data": {"text/html": bad_html}}])])
        with pytest.raises(HostileInputError, match="Malformed HTML"):
            _read_ipynb_rows(nb_q, selector="cell=0;output=0", encoding="utf-8")

    big_html = "<table><tr><th>gene</th></tr>" + ("<tr><td>GENE1</td></tr>" * 100) + "</table>"
    nb_big_html = _nb([_code_cell("df", outputs=[{"output_type": "execute_result", "data": {"text/html": big_html}}])])
    with pytest.raises(HostileInputError, match="HTML output.*exceeds hard cap"):
        _read_ipynb_rows(nb_big_html, selector="cell=0;output=0", encoding="utf-8", max_html_bytes=256)

    # F9: per-cell byte cap and token cap before ast.parse
    nb_many_toks = _nb([_code_cell("x = [" + ("1," * 300) + "]")])
    with pytest.raises(HostileInputError, match="tokens"):
        _read_ipynb_rows(nb_many_toks, selector="cell=0;var=x", encoding="utf-8", max_cell_tokens=200)
    with pytest.raises(HostileInputError, match="exceeds hard byte cap"):
        _read_ipynb_rows(nb_many_toks, selector="cell=0;var=x", encoding="utf-8", max_cell_bytes=100)

    # F6: unknown/non-text encoding raises DataTableError cleanly instead of LookupError
    for enc in ("bogus-encoding", "rot13"):
        with pytest.raises(DataTableError, match="Failed to decode"):
            _read_ipynb_rows(
                _nb([_code_cell('tbl = {"gene": ["GENE1"], "v": [1.0]}')]),
                selector="cell=0;var=tbl",
                encoding=enc,
            )
        csv_path = tmp_path / "bad_enc.csv"
        csv_path.write_text("gene,log2FoldChange\nGENE1,1.0\n", encoding="utf-8")
        with pytest.raises(DataTableError, match="Failed to decode"):
            ingest_table(
                _spec(
                    kind="pmc_supplement",
                    source_uri="https://pmc.ncbi.nlm.nih.gov/articles/instance/13840562/bin/bad_enc.csv",
                    supplement_filename="bad_enc.csv",
                    repository=None,
                    accession=None,
                    listed_in_section=None,
                    sheet=None,
                    encoding=enc,
                    se=None,
                    p_value=None,
                    p_adjust=None,
                ),
                csv_path,
                feature_map=SYNTHETIC_FEATURE_MAP,
            )


def test_r4_magic_exec_refusal_and_recursive_alias_guards() -> None:
    base = 'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'

    # B1 (R3): Python-executing line magics without '=' and interpolation in magic lines must be refused
    for later, sel in (
        ("%time g.reverse()", "cell=0;vars=g,v"),
        ("%time g.clear()", "cell=0;vars=g,v"),
        ("%time del g", "cell=0;vars=g,v"),
        ("%timeit g.sort()", "cell=0;vars=g,v"),
        ("%time g.clear()", "vars=g,v"),
        ("%time del g", "vars=g,v"),
        ('%time exec("v.clear()")', "cell=0;vars=g,v"),
        ("%prun g.clear()", "cell=0;vars=g,v"),
        ("%capture\ng.clear()", "cell=0;vars=g,v"),
        ("%debug", "cell=0;vars=g,v"),
        ("%pdb on", "cell=0;vars=g,v"),
        ("%sc v = echo hi", "cell=0;vars=g,v"),
        ("!echo {g.clear()}", "cell=0;vars=g,v"),
    ):
        with pytest.raises(DataTableError):
            _read_ipynb_rows(_nb([_code_cell(base), _code_cell(later)]), selector=sel, encoding="utf-8")

    # Pure display/env line magics without target references remain allowed in non-pinned cells
    hdr, rows = _read_ipynb_rows(
        _nb([_code_cell("%matplotlib inline\n"), _code_cell(base)]),
        selector="cell=1;vars=g,v",
        encoding="utf-8",
    )
    assert hdr == ["g", "v"]
    assert rows == [(1, ["GENE1", 1.0]), (2, ["GENE2", 2.0])]

    # B2 (R3): aliasing via BoolOp, IfExp, non-Name Subscript, Match, comprehensions, Lambda, and direct container mutations
    for later in (
        'h = None or g\nh[0] = "GENE9"',
        'h = g if True else []\nh[0] = "GENE9"',
        'h = [g][0]\nh[0] = "GENE9"',
        'h = {"a": g}["a"]\nh[0] = "GENE9"',
        'match g:\n    case h:\n        h[0] = "GENE9"',
        'match [g]:\n    case [h]:\n        h[0] = "GENE9"',
        '_ = [x.append("GENE9") for x in (None or [g])]',
        'h = [g for _ in range(1)][0]\nh[0] = "GENE9"',
        'fn = lambda: g\nfn()[0] = "GENE9"',
        '(None or g).append("GENE9")',
        '(None or g)[0] = "GENE9"',
        '[g][0].append("GENE9")',
        '(None or g.clear)()',
    ):
        with pytest.raises(DataTableError, match="conditional, mutated, or dynamic"):
            _read_ipynb_rows(_nb([_code_cell(base), _code_cell(later)]), selector="cell=0;vars=g,v", encoding="utf-8")


@pytest.mark.parametrize(
    ("later", "sel"),
    [
        ("%matplotlib inline\x0cg.clear()", "cell=0;vars=g,v"),
        ("x = 1\x0c\n%matplotlib inline\n%time g.clear()", "cell=0;vars=g,v"),
        ("# note\x0c%time g.clear()", "cell=0;vars=g,v"),
        ('next(iter([g])).append("GENE9")', "cell=0;vars=g,v"),
        ('next(iter([g]))[0] = "GENE9"', "cell=0;vars=g,v"),
        ('(None or next(iter([g]))).append("GENE9")', "cell=0;vars=g,v"),
        ('([g] + [])[0].append("GENE9")', "cell=0;vars=g,v"),
        ('h = [g] + []\nh[0][0] = "GENE9"', "cell=0;vars=g,v"),
        ('h = [g] * 2\nh[0][0] = "GENE9"', "cell=0;vars=g,v"),
        ('h = []\nh += [g]\nh[0][0] = "GENE9"', "cell=0;vars=g,v"),
        ('def f():\n    return g\nf()[0] = "GENE9"', "cell=0;vars=g,v"),
        ('def gen():\n    yield g\nnext(gen())[0] = "GENE9"', "cell=0;vars=g,v"),
        ('def gen():\n    yield g\nfor x in gen():\n    x[0] = "GENE9"', "cell=0;vars=g,v"),
        ('def gen():\n    yield from [g]\nfor x in gen():\n    x[0] = "GENE9"', "cell=0;vars=g,v"),
        ('def f(x=g):\n    x[0] = "GENE9"\nf()', "cell=0;vars=g,v"),
    ],
)
def test_r5_formfeed_magic_and_call_binop_return_yield_aliases(later: str, sel: str) -> None:
    base = 'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'
    with pytest.raises(DataTableError):
        _read_ipynb_rows(_nb([_code_cell(base), _code_cell(later)]), selector=sel, encoding="utf-8")


def test_r5_allows_readonly_stats_call_and_returns() -> None:
    base = 'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'
    for extra in (
        "stats.kruskal(g, v)",
        "res = stats.kruskal(g, v)",
        "pval = stats.kruskal(g, v).pvalue",
        "def f():\n    return stats.kruskal(g, v)",
    ):
        hdr, rows = _read_ipynb_rows(_nb([_code_cell(base), _code_cell(extra)]), selector="cell=0;vars=g,v", encoding="utf-8")
        assert hdr == ["g", "v"]
        assert rows == [(1, ["GENE1", 1.0]), (2, ["GENE2", 2.0])]


@pytest.mark.parametrize(
    ("later", "sel"),
    [
        ('e = exec\ne("g[0] = \'GENE9\'")', "cell=0;vars=g,v"),
        ('e = eval\ne("1")', "vars=g,v"),
        ('fn = getattr\nfn(__builtins__, "exec")("g.clear()")', "cell=0;vars=g,v"),
        ('__import__("__main__").g[0] = "GENE9"', "cell=0;vars=g,v"),
        ('ip = get_ipython\nip().user_ns["g"][0] = "GENE9"', "vars=g,v"),
        ('from builtins import exec as run\nrun("g[0] = \'GENE9\'")', "cell=0;vars=g,v"),
        ('import __main__\n__main__.g[0] = "GENE9"', "vars=g,v"),
        ('import IPython.core.getipython', "vars=g,v"),
        ('import sys\nsys.modules["__main__"].g[0] = "GENE9"', "cell=0;vars=g,v"),
        ("from sys import modules\nmodules['__main__'].g[0] = 'GENE9'", "vars=g,v"),
        ("from helpers import *", "cell=0;vars=g,v"),
        ("from helpers import *", "vars=g,v"),
    ],
)
def test_r6_refuses_namespace_aliases_imports_and_post_target_star_imports(later: str, sel: str) -> None:
    base = 'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'
    with pytest.raises(DataTableError):
        _read_ipynb_rows(_nb([_code_cell(base), _code_cell(later)]), selector=sel, encoding="utf-8")


@pytest.mark.parametrize(
    "cell_src",
    [
        '%cd results \\\ng = ["GENE8", "GENE9"]\nv = [1.0, 2.0]\n',
        '!echo start \\\ng = ["GENE8", "GENE9"]\nv = [1.0, 2.0]\n',
        's = "a\x0bb"\n%cd results\ng = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n',
        's = "a\x0cb"\n%cd results\ng = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n',
        's = "a\u2028b"\n%cd results\ng = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n',
        'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\nfrom helpers import *\n',
    ],
)
def test_r6_refuses_magic_continuation_string_linebreaks_and_samecell_star(cell_src: str) -> None:
    with pytest.raises(DataTableError):
        _read_ipynb_rows(_nb([_code_cell(cell_src)]), selector="vars=g,v", encoding="utf-8")


def test_r6_allows_pre_target_star_import_and_enforces_token_cap_after_magic_quote() -> None:
    base = 'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'
    hdr, rows = _read_ipynb_rows(
        _nb([_code_cell("from helpers import *"), _code_cell(base)]),
        selector="vars=g,v",
        encoding="utf-8",
    )
    assert hdr == ["g", "v"]
    assert rows == [(1, ["GENE1", 1.0]), (2, ["GENE2", 2.0])]

    big = "!echo '\nx = [" + ",".join(["1"] * 120) + "]\n" + base
    with pytest.raises(HostileInputError, match="tokens"):
        _read_ipynb_rows(_nb([_code_cell(big)]), selector="vars=g,v", encoding="utf-8", max_cell_tokens=200)


@pytest.mark.parametrize(
    ("later", "sel"),
    [
        ('import importlib\nimportlib.import_module("__main__").g[0] = "GENE9"', "cell=0;vars=g,v"),
        ('from importlib import import_module as im\nim("__main__").g[0] = "GENE9"', "vars=g,v"),
        ('import inspect\ninspect.currentframe().f_globals["g"][0] = "GENE9"', "cell=0;vars=g,v"),
        ('import sys\nsys._getframe().f_globals["g"][0] = "GENE9"', "vars=g,v"),
        ('import sys\nsys.__dict__["modules"]["__main__"].g[0] = "GENE9"', "cell=0;vars=g,v"),
        ('import operator, sys\noperator.attrgetter("modules")(sys)["__main__"].g[0] = "GENE9"', "vars=g,v"),
    ],
)
def test_r7_refuses_frame_dunder_and_non_allowlisted_post_target_imports(later: str, sel: str) -> None:
    base = 'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'
    with pytest.raises(DataTableError):
        _read_ipynb_rows(_nb([_code_cell(base), _code_cell(later)]), selector=sel, encoding="utf-8")


@pytest.mark.parametrize(
    ("later", "sel"),
    [
        ("import numpy as np\nfrom scipy import stats\nimport matplotlib.pyplot as plt", "cell=0;vars=g,v"),
        ("import pandas as pd\nimport seaborn as sns\nfrom math import log2", "vars=g,v"),
    ],
)
def test_r7_allows_safe_analysis_imports_at_or_after_target_cell(later: str, sel: str) -> None:
    base = 'import numpy as np\ng = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'
    hdr, rows = _read_ipynb_rows(_nb([_code_cell(base), _code_cell(later)]), selector=sel, encoding="utf-8")
    assert hdr == ["g", "v"]
    assert rows == [(1, ["GENE1", 1.0]), (2, ["GENE2", 2.0])]


@pytest.mark.parametrize(
    ("pre", "post"),
    [
        (['def f(x):\n    x[0] = "GENE9"'], ["f(g)"]),
        (['def f(x):\n    x[0] = "GENE9"'], ["f([g])"]),
        (['def f(x):\n    x["a"][0] = "GENE9"'], ['f({"a": g})']),
        (['def f(*args):\n    args[0][0] = "GENE9"'], ["f(*[g])"]),
        (['def f(**kwargs):\n    kwargs["k"][0] = "GENE9"'], ['f(**{"k": g})']),
        ([], ["import numpy as np\nnp.copyto(v, 9.0)"]),
        ([], ["import numpy as np\nnp.random.shuffle(g)"]),
        ([], ["list.sort(g, reverse=True)"]),
        ([], ["import numpy as np\nnp.sqrt(v, v)"]),
        ([], ['import numpy as np\nnp.log(v, out=v)']),
        ([], ['import numpy as np\nnp.log(v, **{"out": v})']),
        (['def len(x):\n    x[0] = "GENE9"'], ["len(g)"]),
        ([], ["import numpy as np\nh = np.array(v, copy=False)\nh[0] = 9.0"]),
        ([], ["import numpy as np\narr = np.array([1.0])\narr = v\narr.append(99.0)"]),
        ([], ["v.sort()"]),
        (["def f():\n    return g"], ['h = f()\nh.append("X")']),
        (["def f():\n    yield from [g]"], ['for h in f():\n    h.append("X")']),
        (["def sneaky():\n    list.append(g, 'X')"], ["sneaky()"]),
        (["def sneaky():\n    global g\n    g = []"], ["sneaky()"]),
    ],
)
def test_r10_refuses_mutating_calls_and_alias_mutations(pre: list[str], post: list[str]) -> None:
    base = 'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'
    cells = [_code_cell(s) for s in pre] + [_code_cell(base)] + [_code_cell(s) for s in post]
    for sel in ("vars=g,v", f"cell={len(pre)};vars=g,v"):
        with pytest.raises(DataTableError):
            _read_ipynb_rows(_nb(cells), selector=sel, encoding="utf-8")

    # Same-cell mutating call, alias mutation, and deserialiser after target assignment
    for same_cell in (
        base + "import numpy as np\nnp.random.shuffle(g)\n",
        base + 'import pandas as pd\npd.read_pickle("payload.pkl")\n',
        base + 'h = g\nh[0] = "GENE9"\n',
    ):
        for sel in ("vars=g,v", "cell=0;vars=g,v"):
            with pytest.raises(DataTableError):
                _read_ipynb_rows(_nb([_code_cell(same_cell)]), selector=sel, encoding="utf-8")


def test_r10_refuses_multicell_future_target_capture_and_post_star_import() -> None:
    cells = [
        _code_cell('g = ["GENE1", "GENE2"]\ndef sneaky():\n    list.append(v, 99.0)'),
        _code_cell("v = [1.0, 2.0]\nsneaky()"),
    ]
    with pytest.raises(DataTableError):
        _read_ipynb_rows(_nb(cells), selector="vars=g,v", encoding="utf-8")

    star_after = [
        _code_cell('g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'),
        _code_cell("from mymod import *\nlen(g)"),
    ]
    for sel in ("vars=g,v", "cell=0;vars=g,v"):
        with pytest.raises(DataTableError):
            _read_ipynb_rows(_nb(star_after), selector=sel, encoding="utf-8")


@pytest.mark.parametrize(
    ("pre", "post"),
    [
        ([], ['import pandas as pd\npd.read_pickle("payload.pkl")']),
        ([], ['import pandas\npandas.read_pickle("payload.pkl")']),
        (["from pandas import read_pickle as rp"], ['rp("payload.pkl")']),
        (["import pickle"], ['pickle.load(open("payload.pkl", "rb"))']),
        (["import pickle"], ['pickle.loads(b"")']),
        (["import pickle"], ['pickle.Unpickler(open("p", "rb")).load()']),
        (["import pickle\nu = pickle.Unpickler(open('p', 'rb'))"], ["u.load()"]),
        (["from pickle import *"], ['loads(open("p", "rb").read())']),
        ([], ['import numpy as np\nnp.load("x.npy", allow_pickle=True)']),
        ([], ['import numpy as np\nflag = True\nnp.load("x.npy", allow_pickle=flag)']),
        ([], ['import numpy as np\nnp.load("x.npy", None, True)']),
        ([], ["import numpy.lib._npyio_impl as npyio\nnpyio.load('x.npy', allow_pickle=True)"]),
        (["import joblib"], ['joblib.load("m.joblib")']),
        (["import torch"], ['torch.load("m.pt")']),
        (["import dill"], ['dill.loads(b"")']),
        (["import cloudpickle"], ['cloudpickle.loads(b"")']),
        (["import shelve"], ['shelve.open("db")']),
        (["import marshal"], ['marshal.loads(b"")']),
    ],
)
def test_r10_refuses_deserialisers_across_cells(pre: list[str], post: list[str]) -> None:
    base = 'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'
    cells = [_code_cell(s) for s in pre] + [_code_cell(base)] + [_code_cell(s) for s in post]
    for sel in ("vars=g,v", f"cell={len(pre)};vars=g,v"):
        with pytest.raises(DataTableError):
            _read_ipynb_rows(_nb(cells), selector=sel, encoding="utf-8")


@pytest.mark.parametrize(
    "post",
    [
        "n = len(g)\nprint(n, g)",
        "import numpy as np\nm = np.mean(v)\ns = np.std(v, ddof=1)\nl2 = np.log2(v)",
        'import pandas as pd\ndf = pd.DataFrame({"g": g, "v": v})',
        "import matplotlib.pyplot as plt\nplt.boxplot([v])\nplt.plot(v)",
        "import seaborn as sns\nsns.boxplot(x=g, y=v)",
        'import numpy as np\narr = np.load("x.npy", allow_pickle=False)',
        'import pandas as pd\ndf = pd.DataFrame({"g": g, "v": v})\ndf.describe()',
        'import pandas as pd\ndf = pd.DataFrame({"g": g, "v": v})\ndf.head()',
        'import pandas as pd\ndf = pd.DataFrame({"g": g, "v": v})\nprint(df)',
        "import numpy as np\narr = np.array(v)\nprint(arr.mean())",
        "import pandas as pd\ns = pd.Series(v, index=g)\ns.plot()",
        "import matplotlib.pyplot as plt\nfig, ax = plt.subplots()\nax.bar(g, v)",
        "import matplotlib.pyplot as plt\nfig = plt.figure()\nax = fig.add_subplot(111)\nax.scatter(g, v)",
        "import numpy as np\nnp.sort(v)\nprint(np.median(v), np.percentile(v, 50), np.quantile(v, 0.5))",
        "import numpy as np\ny = np.array(v) * 2",
        'import numpy as np\nprint(f"{np.mean(v):.2f}")',
        "for gene, val in zip(g, v):\n    print(gene, val)",
        "if isinstance(g, (list, tuple)):\n    print(len(g))",
        'import pandas as pd\ndf_ext = pd.read_csv("extra.csv")\ndf_t = pd.read_table("extra.tsv")\ndf_x = pd.read_excel("extra.xlsx")',
        'import numpy as np\na1 = np.loadtxt("a.txt")\na2 = np.genfromtxt("b.csv")\na3 = np.load("c.npy")',
        # R9b B4 Probe 17 honest lines
        'import pandas as pd\nd = pd.DataFrame({"a": [1, 2], "b": [3, 4]})\nprint(d.groupby("a")["b"].mean())',
        'for name, val in zip(g, v):\n    print(f"{name}: {val:.2f}")',
        "up = [n for n, x in zip(g, v) if x > 1.5]\nprint(len(up))",
        'd = dict(zip(g, v))\nprint(d["GENE1"])',
        "print(g[0], v[1])",
        # R9b N1 honest lines & R5 controls
        "for x in v:\n    print(x)",
        "x = g[0]",
        "scaled = [val * 2 for val in v]",
        'print(g.index("GENE1"))',
        'import pandas as pd\npd.DataFrame({"g": g, "v": v}).to_csv("out.csv")',
        "order = sorted(range(len(v)), key=lambda i: v[i])\nprint(order)",
        "out = []\nfor i, x in enumerate(v):\n    out.append(x * 2)\nprint(out)",
        "import matplotlib.pyplot as plt\ndata = [g, v]\nplt.boxplot(data)",
        "def norm(x):\n    return (x - x.mean()) / x.std()\nimport pandas as pd\ndf = pd.read_csv('d.csv')\ndf['z'] = norm(df['x'])",
        'print(f"{g}")',
    ],
)
def test_r10_allows_honest_readonly_and_analysis_lines(post: str) -> None:
    base = 'g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n'
    cells = [_code_cell(base), _code_cell(post)]
    for sel in ("vars=g,v", "cell=0;vars=g,v"):
        hdr, rows = _read_ipynb_rows(_nb(cells), selector=sel, encoding="utf-8")
        assert hdr == ["g", "v"]
        assert rows == [(1, ["GENE1", 1.0]), (2, ["GENE2", 2.0])]


def test_r10_preserves_honest_import_from_and_ndarray_copy_mean() -> None:
    cells = [
        _code_cell("from math import log2\nfrom scipy import stats\nk = 10"),
        _code_cell('import numpy as np\ng = ["GENE1", "GENE2"]\nv = np.array([1.0, 2.0])\n'),
        _code_cell(
            'print(log2(8))\nprint(f"{len(g):{k}}")\nprint(stats.kruskal(g, v))\n'
            "arr = np.array(v)\nprint(arr.mean())"
        ),
    ]
    hdr, rows = _read_ipynb_rows(_nb(cells), selector="vars=g,v", encoding="utf-8")
    assert hdr == ["g", "v"]
    assert rows == [(1, ["GENE1", 1.0]), (2, ["GENE2", 2.0])]


@pytest.mark.parametrize(
    ("defn", "post", "sel_base"),
    [
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, 1.0, 2.0]}\n', 'lfc = res.get("lfc")\nlfc.sort()', "var=res"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, 1.0, 2.0]}\n', "for name, col in res.items():\n    col.sort()", "var=res"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, 1.0, 2.0]}\n', "for col in res.values():\n    col.reverse()", "var=res"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0]})\n', 'vals = df["lfc"].to_numpy()\nvals[vals < 0] = 0', "var=df"),
        ('g = ["A", "B", "C"]\nv = np.array([3.0, -1.0, 2.0])\n', "w = np.ravel(v)\nw.sort()", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.0, -1.0, 2.0])\n', "w = np.squeeze(v)\nw[w < 0] = 0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.0, -1.0, 2.0])\n', "w = np.reshape(v, -1)\nw[0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.0, -1.0, 2.0])\n', "w = np.atleast_1d(v)\nw *= 2", "vars=g,v"),
    ],
)
def test_r11_refuses_call_mediated_alias_mutations_probe18(
    defn: str, post: str, sel_base: str
) -> None:
    pre = "import numpy as np\nimport pandas as pd\n"
    for sel in (sel_base, f"cell=1;{sel_base}"):
        with pytest.raises(DataTableError):
            _read_ipynb_rows(_nb([_code_cell(pre), _code_cell(defn), _code_cell(post)]), selector=sel, encoding="utf-8")


@pytest.mark.parametrize(
    ("pre", "post"),
    [
        ([], ["import numpy as np\na = np.asarray(v)\na *= 2"]),
        ([], ['import numpy as np\na = np.asarray(g)\na[0] = "GENE9"']),
        ([], ["import numpy as np\na = np.asarray(v)\na.fill(9.0)"]),
        ([], ["import numpy as np\nnp.asarray(v)[0] = 9.0"]),
        (['def f(x):\n    x[0] = "GENE9"'], ["import numpy as np\nf(np.asarray(g))"]),
        ([], ['import numpy as np\nprint((h := np.asarray(g)))\nh[0] = "GENE9"']),
        ([], ["w = v[:]\nw[0] = 9.0"]),
        ([], ["w = v.ravel()\nw[0] = 9.0"]),
        ([], ["w = v.reshape(-1)\nw[0] = 9.0"]),
        ([], ["w = v.transpose()\nw[0] = 9.0"]),
        ([], ["w = v.squeeze()\nw[0] = 9.0"]),
        ([], ["w = v.view()\nw[0] = 9.0"]),
        ([], ["w = v.T\nw[0] = 9.0"]),
        ([], ["import pandas as pd\ns = pd.Series(v)\ns[0] = 9.0"]),
        ([], ['import pandas as pd\ndf = pd.DataFrame(v)\ndf[0][0] = 9.0']),
        ([], ['import pandas as pd\ndf = pd.DataFrame({"v": v}, copy=False)\ndf.sort_values("v", inplace=True)']),
        (
            [
                "def multi_hop(x):\n"
                "    for _ in range(2):\n"
                "        b[0] = 9.0\n"
                "        b = a\n"
                "        a = x\n"
            ],
            ["multi_hop(v)"],
        ),
        (
            [
                "def call_alias(d):\n"
                '    c = d.get("lfc")\n'
                "    c.sort()\n"
            ],
            ['call_alias({"lfc": v})'],
        ),
    ],
)
def test_r11_refuses_ndarray_views_containers_and_fixpoint_alias_chains(
    pre: list[str], post: list[str]
) -> None:
    base = 'import numpy as np\ng = np.array(["GENE1", "GENE2"])\nv = np.array([1.0, 2.0])\n'
    cells = [_code_cell(s) for s in pre] + [_code_cell(base)] + [_code_cell(s) for s in post]
    for sel in ("vars=g,v", f"cell={len(pre)};vars=g,v"):
        with pytest.raises(DataTableError):
            _read_ipynb_rows(_nb(cells), selector=sel, encoding="utf-8")


@pytest.mark.parametrize(
    "post",
    [
        "import os\nos.makedirs('figures', exist_ok=True)",
        "from pathlib import Path\nout = Path('figures')",
        "import json\nprint(json.dumps({'n': 3}))",
        "import re\npat = re.compile('^MT-')",
        "m = np.stack([np.array(v), np.array(v)])",
        "print(pd.__version__)",
        "import sys\nprint(sys.version)",
        "%load_ext autoreload\n%autoreload 2",
        "%config InlineBackend.figure_format = 'retina'",
        'd = pd.DataFrame({"gene": g, "lfc": v})\nd["nlp"] = -np.log10(d["lfc"])',
        "import inspect, operator, types, traceback, random, datetime, tqdm, csv, glob",
        "def helper():\n    return 1\nprint(helper.__name__)",
        'df_ext = pd.read_csv("extra.csv")\nprint(df_ext.stack(), df_ext.eval("a + b"))',
        'print(getattr(pd, "__version__"))',
        "%time total = sum(v)",
        "%%time\ntotal = sum(v)",
        "%%capture\nprint(len(g))",
        "h = g[:]\nh.sort()",
        "h = list(g)\nh.sort()",
        'h = g.copy()\nh.append("GENE3")',
        "a = np.asarray(v)\na[a < 0] = 0",
        "s = pd.Series(v)\ns[0] = 9.0",
    ],
)
def test_r11_allows_common_honest_lines_and_list_fresh_copies_probe19(post: str) -> None:
    pre = "import numpy as np\nimport pandas as pd\n"
    defn = 'g = ["GENE1", "GENE2"]\nv = [3.0, 1.0]\n'
    cells = [_code_cell(pre), _code_cell(defn), _code_cell(post)]
    hdr, rows = _read_ipynb_rows(_nb(cells), selector="vars=g,v", encoding="utf-8")
    assert hdr == ["g", "v"]
    assert rows == [(1, ["GENE1", 3.0]), (2, ["GENE2", 1.0])]


@pytest.mark.parametrize(
    "post",
    [
        "sig = df[df.p < 0.05]\nprint(len(sig))",
        'genes = df["gene"]\nprint(list(genes))',
        "for x in df.lfc:\n    print(x)",
        'vals = df["lfc"].to_numpy()\nprint(len(vals))',
    ],
)
def test_r11_allows_readonly_dataframe_views_probe19(post: str) -> None:
    pre = "import numpy as np\nimport pandas as pd\n"
    frame = 'df = pd.DataFrame({"gene": ["GENE1", "GENE2"], "lfc": [3.0, 1.0], "p": [0.01, 0.2]})\n'
    cells = [_code_cell(pre), _code_cell(frame), _code_cell(post)]
    hdr, rows = _read_ipynb_rows(_nb(cells), selector="var=df", encoding="utf-8")
    assert hdr == ["gene", "lfc", "p"]
    assert rows == [(1, ["GENE1", 3.0, 0.01]), (2, ["GENE2", 1.0, 0.2])]


def test_r11_allows_readonly_dict_and_ndarray_views() -> None:
    pre = "import numpy as np\nimport pandas as pd\n"
    defn = 'res = {"gene": ["GENE1", "GENE2"], "lfc": [3.0, 1.0]}\n'
    post = 'lfc = res.get("lfc")\nprint(len(lfc))\nfor k in res:\n    print(k)'
    hdr, rows = _read_ipynb_rows(
        _nb([_code_cell(pre), _code_cell(defn), _code_cell(post)]),
        selector="var=res",
        encoding="utf-8",
    )
    assert hdr == ["gene", "lfc"]
    assert rows == [(1, ["GENE1", 3.0]), (2, ["GENE2", 1.0])]

    arr_defn = 'g = ["GENE1", "GENE2"]\nv = np.array([3.0, 1.0])\n'
    arr_post = "w = np.ravel(v)\nprint(w.mean())"
    hdr2, rows2 = _read_ipynb_rows(
        _nb([_code_cell(pre), _code_cell(arr_defn), _code_cell(arr_post)]),
        selector="vars=g,v",
        encoding="utf-8",
    )
    assert hdr2 == ["g", "v"]
    assert rows2 == [(1, ["GENE1", 3.0]), (2, ["GENE2", 1.0])]


def test_r11_n1_malformed_cells_raise_value_error() -> None:
    base_cell = _code_cell('g = ["GENE1", "GENE2"]\nv = [1.0, 2.0]\n')
    bad_cells: list[Any] = [
        "g.append('X')",
        ["v.sort()"],
        123,
        {"source": "v.sort()", "outputs": []},
        {"cell_type": 123, "source": "v.sort()", "outputs": []},
        {"cell_type": None, "source": "v.sort()", "outputs": []},
        {"cell_type": "", "source": "v.sort()", "outputs": []},
    ]
    for bad_cell in bad_cells:
        payload = _nb([base_cell, bad_cell])
        for sel in ("vars=g,v", "cell=0;vars=g,v"):
            with pytest.raises(ValueError):
                _read_ipynb_rows(payload, selector=sel, encoding="utf-8")


def test_r11_refuses_pre_target_inplace_true_call() -> None:
    cells = [
        _code_cell("df.sort_values('v', inplace=True)"),
        _code_cell('import pandas as pd\ndf = pd.DataFrame({"gene": ["GENE1"], "v": [1.0]})'),
    ]
    with pytest.raises(DataTableError):
        _read_ipynb_rows(_nb(cells), selector="var=df", encoding="utf-8")


@pytest.mark.parametrize(
    ("defn", "post", "sel_base"),
    [
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "X = v[:, None]\nX -= X.mean()", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "X = v[:, None]\nX[X < 0] = 0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = v[None]\nw[0, 0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = v[...]\nw[0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "v.clip(0, None, out=v)", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "v.round(0, out=v)", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "v.clip(0, None, v)", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "v.round(0, v)", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "np.add(v, 1, v)", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "np.subtract(v, 1, v)", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "np.multiply(v, 2, v)", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "np.clip(v, 0, None, v)", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "np.round(v, 0, v)", "vars=g,v"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0]}\n', 'r2 = res | {"tag": 1}\nr2["lfc"].sort()', "var=res"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = np.flip(v)\nw[0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = np.broadcast_to(v, (2, 3))\nw[0, 0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = np.atleast_2d(v)\nw[0, 0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = np.moveaxis(v[None], 0, 1)\nw[0, 0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = np.rot90(v[None])\nw[0, 0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = v[None].diagonal()\nw[0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = v[None].swapaxes(0, 1)\nw[0, 0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = v.astype(float, copy=False)\nw[0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = np.array(v, copy=False)\nw[0] = 0.0", "vars=g,v"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0]})\n', 'x = df.xs(0)\nx.iloc[1] = 0.0', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0]})\n', 'for _, col in df.items():\n    col.iloc[0] = 0', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0]})\n', 'arr = df.to_numpy()\narr[0, 1] = 0', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0]})\n', 'd2 = df.copy(deep=False)\nd2.iloc[0, 1] = 0', "var=df"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "def view(a):\n    return a[1:]\nw = view(v)\nw[0] = 0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "view = lambda a: a[1:]\nw = view(v)\nw[0] = 0", "vars=g,v"),
    ],
)
def test_r12_refuses_view_subscripts_out_args_and_dict_union_probe20(
    defn: str, post: str, sel_base: str
) -> None:
    pre = "import numpy as np\nimport pandas as pd\n"
    for sel in (sel_base, f"cell=1;{sel_base}"):
        with pytest.raises(DataTableError):
            _read_ipynb_rows(
                _nb([_code_cell(pre), _code_cell(defn), _code_cell(post)]),
                selector=sel,
                encoding="utf-8",
            )


@pytest.mark.parametrize(
    ("defn", "post", "sel_base"),
    [
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'sig = df[df.p < 0.05]\nsig["nlp"] = -np.log10(sig.p)', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'top = df.sort_values("p")\ntop["rank"] = range(1, len(top) + 1)', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'ann = pd.DataFrame({"gene": ["A"], "y": [1]})\nm = df.merge(ann, on="gene")\nm["z"] = m.y * 2', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'd2 = df.dropna()\nd2["x"] = 1', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'd2 = df.query("p < 0.05")\nd2["x"] = 1', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'd2 = df.set_index("gene")\nd2.loc["A", "lfc"] = 0', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'summ = df.groupby("gene").mean(numeric_only=True)\nsumm["x"] = 1', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'd2 = pd.concat([df, df])\nd2["x"] = 1', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'top = df.sort_values("p").reset_index(drop=True)\ntop.loc[0, "gene"] = "X"', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'genes = df["gene"].tolist()\ngenes.sort()', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'lfc = df["lfc"].to_numpy(copy=True)\nlfc[lfc < 0] = 0', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 's = df["lfc"] * 2\ns[s < 0] = 0', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 's = df["lfc"] - 1\ns[s < 0] = 0', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'total = 0\nfor x in df["lfc"]:\n    total += x', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'ymax = df["lfc"].max()\nymax *= 1.1', "var=df"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]}\n', 'd = pd.DataFrame(res)\nd["nlp"] = -np.log10(d["p"])', "var=res"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]}\n', 'lfc = list(res["lfc"])\nlfc.sort()', "var=res"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]}\n', 'lfc = sorted(res["lfc"])\nlfc.reverse()', "var=res"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]}\n', 'import copy\nr2 = copy.deepcopy(res)\nr2["lfc"].sort()', "var=res"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]}\n', 'a = np.asarray(res["lfc"])\na[0] = 0', "var=res"),
        ('g = ["A", "B", "C"]\nv = np.array([3.0, -1.0, 2.0])\n', 'd = pd.DataFrame({"gene": g, "lfc": v})\nd["nlp"] = -np.log10(np.abs(d["lfc"]))', "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.0, -1.0, 2.0])\n', "a = np.sort(v)\na[0] = 0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.0, -1.0, 2.0])\n', "a = np.log1p(np.abs(v))\na[0] = 0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.0, -1.0, 2.0])\n', "m = v.max()\nm *= 1.1", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.0, -1.0, 2.0])\n', "y = np.add(v, 1)\ny[0] = 0\nz = np.round(v, 2)\nz[0] = 0\nw = v.astype(float)\nw[0] = 0\ni = 0\nprint(v[0], v[-1], v[i])", "vars=g,v"),
    ],
)
def test_r12_allows_fresh_copies_and_honest_numeric_calls_probe21(
    defn: str, post: str, sel_base: str
) -> None:
    pre = "import numpy as np\nimport pandas as pd\n"
    for sel in (sel_base, f"cell=1;{sel_base}"):
        hdr, rows = _read_ipynb_rows(
            _nb([_code_cell(pre), _code_cell(defn), _code_cell(post)]),
            selector=sel,
            encoding="utf-8",
        )
        assert hdr
        assert len(rows) == 3


@pytest.mark.parametrize(
    ("defn", "post", "sel_base"),
    [
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'top = df.head(2)\ntop.loc[0, "lfc"] = 0.0', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', "top = df.head(2)\ntop.iloc[0, 1] = 0.0", "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', "bot = df.tail(2)\nbot.iloc[0, 1] = 0.0", "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 's = df["lfc"].head(2)\ns.iloc[0] = 0.0', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'f = df["lfc"].to_frame()\nf.iloc[0, 0] = 0.0', "var=df"),
        ('df = pd.DataFrame({"lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'for _, row in df.iterrows():\n    row["lfc"] = 0.0', "var=df"),
        ('df = pd.DataFrame({"lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', "for row in df.itertuples():\n    row.sort()", "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'd = df.pipe(lambda x: x)\nd["lfc"] = 0.0', "var=df"),
        ('df = pd.DataFrame({"lfc": [3.0, -1.0, 2.0]})\n', "s = df.squeeze()\ns.iloc[0] = 0.0", "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'd = df.rename(columns={"lfc": "L"}, copy=False)\nd.iloc[0, 1] = 0.0', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'd = df.rename(columns={"lfc": "L"}, copy=0)\nd.iloc[0, 1] = 0.0', "var=df"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = np.real(v)\nw[0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = np.imag(v)\nw[0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = np.require(v)\nw[0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = np.asfortranarray(v)\nw[0] = 0.0", "vars=g,v"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]}\n', "x = max(res.values(), key=len)\nx.reverse()", "var=res"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]}\n', "x = min(res.values(), key=len)\nx.reverse()", "var=res"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]}\n', "x = next(iter(res.values()))\nx.reverse()", "var=res"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0]})\n', 'vals = df["lfc"].values\nvals[0] = 0.0', "var=df"),
        ('df = pd.DataFrame({"lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', "vals = df.values\nvals[0, 0] = 0.0", "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0]})\n', "s = df.lfc\ns[s < 0] = 0.0", "var=df"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0]}\n', 'r2 = {**res}\nr2["lfc"].sort()', "var=res"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0]}\n', 'import copy\nr2 = copy.copy(res)\nr2["lfc"].sort()', "var=res"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0]}\n', "for col, _ in zip(res.values(), range(2)):\n    col.reverse()", "var=res"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "w = np.ascontiguousarray(v)\nw[0] = 0.0", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "frac = np.empty(3)\nnp.modf([1.5, 2.5, 3.5], frac, v)", "vars=g,v"),
        ('g = ["A", "B", "C"]\nv = np.array([3.4, -1.6, 2.2])\n', "mant = np.empty(3)\nnp.frexp([1.5, 2.5, 3.5], mant, v)", "vars=g,v"),
    ],
)
def test_refuses_pandas_views_copy_false_and_container_aliases(
    defn: str, post: str, sel_base: str
) -> None:
    pre = "import numpy as np\nimport pandas as pd\n"
    for sel in (sel_base, f"cell=1;{sel_base}"):
        with pytest.raises(DataTableError):
            _read_ipynb_rows(
                _nb([_code_cell(pre), _code_cell(defn), _code_cell(post)]),
                selector=sel,
                encoding="utf-8",
            )


@pytest.mark.parametrize(
    ("defn", "post", "sel_base"),
    [
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'sig = df.loc[df.p < 0.05]\nsig["nlp"] = -np.log10(sig.p)', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'sig = df.loc[df.p < 0.05, ["gene", "lfc"]]\nsig["x"] = 1', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'x = df.loc[df.p < 0.05, "lfc"]\nx *= 2', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'sub = df[["gene", "lfc"]]\nsub["nlp"] = 1.0', "var=df"),
        ('df = pd.DataFrame({"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 's = df["lfc"][[0, 2]]\ns.iloc[0] = 0.0', "var=df"),
        ('res = {"gene": ["A", "B", "C"], "lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]}\n', 'x = res["lfc"][0]\nx += 1', "var=res"),
        ('g = ["A", "B", "C"]\nv = [3.0, -1.0, 2.0]\n', 'h = g\nfirst = h[0]\nfirst += "X"', "vars=g,v"),
        ('df = pd.DataFrame({"lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', 'd2 = df + 1\nd2["x"] = 1', "var=df"),
        ('df = pd.DataFrame({"lfc": [3.0, -1.0, 2.0], "p": [0.01, 0.2, 0.03]})\n', "d2 = df * 2\nd2.iloc[0, 0] = 0.0", "var=df"),
    ],
)
def test_allows_loc_masks_column_lists_scalar_index_and_df_binops(
    defn: str, post: str, sel_base: str
) -> None:
    pre = "import numpy as np\nimport pandas as pd\n"
    for sel in (sel_base, f"cell=1;{sel_base}"):
        hdr, rows = _read_ipynb_rows(
            _nb([_code_cell(pre), _code_cell(defn), _code_cell(post)]),
            selector=sel,
            encoding="utf-8",
        )
        assert hdr
        assert len(rows) == 3
