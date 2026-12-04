"""KAN-109: read_tsv / read_csv take an encoding and read .gz; coerce_numeric reports every cell it could not convert."""

from __future__ import annotations

import datetime
import gzip
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import sdk
from a4b.ast_guard import lint_adapter_ast

FIXTURES = REPO_ROOT / "tests" / "fixtures"
GENE_SUMMARY = "kan109_gene_summary.txt.gz"


def test_gz_fixture_is_gzipped_and_not_utf8() -> None:
    raw = (FIXTURES / GENE_SUMMARY).read_bytes()
    assert raw[:2] == b"\x1f\x8b"
    with pytest.raises(UnicodeDecodeError):
        gzip.decompress(raw).decode("utf-8")


@pytest.mark.parametrize("encoding", [None, "utf-8", "ascii"])
def test_wrong_encoding_fails(encoding: str | None) -> None:
    kwargs = {} if encoding is None else {"encoding": encoding}
    with pytest.raises(UnicodeDecodeError):
        sdk.read_tsv(str(FIXTURES), GENE_SUMMARY, **kwargs)


def test_gz_reads_with_named_encoding() -> None:
    df = sdk.read_tsv(str(FIXTURES), GENE_SUMMARY, encoding="cp1252")
    assert df.shape == (8, 5)
    assert df.loc[6, "Gene"] == "CAFè1"
    assert df.loc[4, "EtOH|z"] == "01. Mèrz"


def test_read_csv_gz_and_encoding(tmp_path: Path) -> None:
    (tmp_path / "t.csv.gz").write_bytes(gzip.compress("gene,value\nCAFè,1.5\n".encode("cp1252")))
    with pytest.raises(UnicodeDecodeError):
        sdk.read_csv(str(tmp_path), "t.csv.gz")
    df = sdk.read_csv(str(tmp_path), "t.csv.gz", encoding="cp1252")
    assert df.to_dict(orient="list") == {"gene": ["CAFè"], "value": [1.5]}


def test_default_utf8_read_is_unchanged(tmp_path: Path) -> None:
    (tmp_path / "t.tsv").write_text("gene\tvalue\nMärz1\t2\nNA\tNA\n", encoding="utf-8")
    (tmp_path / "t.csv").write_text("gene,value\nMärz1,2\n", encoding="utf-8")
    pd.testing.assert_frame_equal(sdk.read_tsv(str(tmp_path), "t.tsv"), pd.read_csv(tmp_path / "t.tsv", sep="\t"))
    pd.testing.assert_frame_equal(sdk.read_csv(str(tmp_path), "t.csv"), pd.read_csv(tmp_path / "t.csv"))
    (tmp_path / "bom.csv").write_bytes(b"\xef\xbb\xbfgene,value\nA,1\n")
    pd.testing.assert_frame_equal(sdk.read_csv(str(tmp_path), "bom.csv"), pd.read_csv(tmp_path / "bom.csv"))
    assert list(sdk.read_csv(str(tmp_path), "bom.csv").columns) == ["gene", "value"]


def test_gz_path_outside_input_dir_is_refused(tmp_path: Path) -> None:
    inner = tmp_path / "in"
    inner.mkdir()
    with pytest.raises(PermissionError):
        sdk.read_tsv(str(inner), "../../tests/fixtures/" + GENE_SUMMARY)
    with pytest.raises(PermissionError):
        sdk.read_tsv(str(inner), str(FIXTURES / GENE_SUMMARY))


def test_coerce_numeric_reports_every_defect_in_fixture() -> None:
    df = sdk.read_tsv(str(FIXTURES), GENE_SUMMARY, encoding="cp1252").set_index("Gene")
    z, z_failed = sdk.coerce_numeric(df["EtOH|z"])
    p, p_failed = sdk.coerce_numeric(df["EtOH|wald-p-value"])

    assert z_failed.to_dict(orient="records") == [
        {"row": "MAPK1", "column": "EtOH|z", "text": "Jan-33"},
        {"row": "TP53", "column": "EtOH|z", "text": "19-Jan"},
        {"row": "CLPSL2", "column": "EtOH|z", "text": "02. Dez"},
        {"row": "TMEM229B", "column": "EtOH|z", "text": "01. Mèrz"},
    ]
    assert p_failed.to_dict(orient="records") == [
        {"row": "MAPK1", "column": "EtOH|wald-p-value", "text": "Feb-12"},
        {"row": "FBXL12", "column": "EtOH|wald-p-value", "text": "3,00E-07"},
    ]
    failed = pd.concat([z_failed, p_failed])
    assert (len(failed), failed["row"].nunique()) == (6, 5)

    assert z.dtype == np.float64 and p.dtype == np.float64
    assert z["ACSL6"] == -2.2335 and z["CAFè1"] == -1.2
    assert np.isnan(z["MISSZ"]) and "MISSZ" not in set(z_failed["row"])
    assert z[list(z_failed["row"])].isna().all()


def test_coerce_numeric_rules() -> None:
    values = pd.Series(
        [1, 2.5, " 3e-07 ", "+.5", None, np.nan, pd.NA, True, "NA", "inf", "nan", "1_000", "1,5",
         datetime.datetime(2026, 1, 19), "#DIV/0!"],
        name="v",
    )
    numbers, failed = sdk.coerce_numeric(values)
    assert numbers[:4].tolist() == [1.0, 2.5, 3e-07, 0.5]
    assert numbers[4:].isna().all()
    assert failed["row"].tolist() == list(range(7, 15))
    assert failed["text"].tolist() == ["True", "NA", "inf", "nan", "1_000", "1,5", "2026-01-19 00:00:00", "#DIV/0!"]
    assert (failed["column"] == "v").all()


def test_coerce_numeric_on_clean_numeric_column_reports_zero() -> None:
    numbers, failed = sdk.coerce_numeric(pd.Series([1.0, np.nan, 3.0], index=["a", "b", "c"], name="x"))
    assert list(failed.columns) == ["row", "column", "text"] and len(failed) == 0
    assert numbers.index.tolist() == ["a", "b", "c"]


def test_coerce_numeric_refuses_a_table() -> None:
    with pytest.raises(TypeError, match="coerce_numeric takes one column \\(a pandas Series\\), got DataFrame"):
        sdk.coerce_numeric(pd.DataFrame({"z": ["1.5", "Jan-33"]}))


def test_lint_allows_coerce_numeric_and_blocks_pandas_to_numeric() -> None:
    ok = (
        "from a4b import sdk\n"
        "from a4b.sdk import coerce_numeric\n"
        "def load_dataset(d):\n"
        "    df = sdk.read_tsv(d, 'x.txt.gz', encoding='cp1252')\n"
        "    z, bad = sdk.coerce_numeric(df['z'])\n"
        "    p, bad2 = coerce_numeric(df['p'])\n"
        "    return df, df\n"
    )
    assert lint_adapter_ast(ok) == []
    blocked = "import pandas as pd\ndef load_dataset(d):\n    x = pd.to_numeric(d, errors='coerce')\n    return x, x\n"
    assert any("to_numeric" in e for e in lint_adapter_ast(blocked))
