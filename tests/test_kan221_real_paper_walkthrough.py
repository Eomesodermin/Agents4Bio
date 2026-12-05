"""KAN-221: Real-paper interactive walkthrough (STEP 5 trial, PMC9556320, CC BY 4.0)."""

from __future__ import annotations

import html
from pathlib import Path
import re
import shutil
import socket
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
PAPERS_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan129_papers"
DISEASE = "MONDO:0001734"
PID = "PMC9900129"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def built_kan221_site(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    base = tmp_path_factory.mktemp("kan221_site")
    tables_dir = base / "tables"
    views_dir = base / "views"
    papers_root = base / "papers"
    exp_dir = base / "export"
    site_dir = base / "dist"
    spec_dir = base / "specimens"

    build_open_targets_tables(OT_FIXTURE, tables_dir)
    compile_edge_views(tables_dir, views_dir, combine=["open_core", "share_alike"])

    dest = papers_root / PID
    shutil.copytree(PAPERS_FIXTURE / PID, dest)
    doc = yaml.safe_load((dest / "paper.yaml").read_text(encoding="utf-8"))
    doc["license"] = "CC-BY-4.0"
    (dest / "paper.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")

    reg = Registry.load(REPO_ROOT)
    export_site_data([DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=reg)
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, site_url="https://example.org")
    web_build.build_single_file_specimens(exp_dir, spec_dir, repo_root=REPO_ROOT, site_url="https://example.org")
    return site_dir, spec_dir


def test_real_paper_walkthrough_content_and_attribution(built_kan221_site: tuple[Path, Path]) -> None:
    site_dir, spec_dir = built_kan221_site
    pages = (
        site_dir / "index.html",
        site_dir / "walkthrough" / "index.html",
        spec_dir / "home.html",
        spec_dir / "walkthrough.html",
    )

    attribution = (
        "Excerpts, Figure 2b data, and Table 2 values adapted from Garvey et al., "
        "Nature Medicine (2022), PMC9556320, CC BY 4.0."
    )
    expected_tokens = (
        "PMC9556320",
        "10.1038/s41591-022-02026-4",
        "https://europepmc.org/article/PMC/PMC9556320",
        "https://creativecommons.org/licenses/by/4.0/",
        "15.2%",
        "12.6",
        "4.2 mmHg",
        "52.1%",
        "7.0%",
        "77.1%",
        "34.4%",
        "61.8%",
        "13.3%",
        "36.1%",
        "2.3%",
        "OR 9.4",
        "53.1%",
        "-56.7%",
        "-7.8%",
        "+9.6%",
        "+8.1%",
        "+1.3%",
        "HDL cholesterol",
        "C-reactive protein",
        "Systolic blood pressure",
        "step5_table2_endpoints.tsv",
        "Open as TSV",
        "wt-fig2b-svg",
        "wt-fig-callout",
        'data-wt-tsv-toggle',
        'data-wt-tsv-drawer',
        'data-wt-anatomy="1"',
        'data-wt-anatomy="5"',
        "wt-yaml-peek",
        'stroke-dasharray="6,4"',
        "CHEBI:190448",
        "EFO:0004338",
        "PMC9556320.c01",
    )

    quote_1 = (
        "Based on the treatment policy estimand, the estimated mean (s.e.) change in body weight from "
        "baseline to week 104 was \u201315.2% (0.9) with semaglutide and \u20132.6% (1.1) with placebo "
        "(co-primary endpoint; estimated treatment difference (ETD) \u201312.6 percentage points, "
        "95% confidence interval (CI) \u201315.3 to \u20139.8, P < 0.0001)."
    )
    quote_2 = (
        "Semaglutide was associated with greater reductions from baseline to week 104 in waist circumference "
        "(\u201314.4 cm (0.9) with semaglutide versus \u20135.2 cm (1.2) with placebo; ETD \u20139.2 cm, "
        "95% CI \u201312.2 to \u20136.2, P < 0.0001) and systolic blood pressure (\u20135.7 mmHg (1.1) "
        "with semaglutide versus \u20131.6 (1.2) with placebo; ETD \u20134.2 mmHg, 95% CI \u20137.3 to \u20131.0; P = 0.01)."
    )

    for page in pages:
        raw = page.read_text(encoding="utf-8")
        plain = html.unescape(re.sub(r"<[^>]+>", "", raw))
        assert attribution in plain, f"missing CC BY 4.0 attribution in {page}"
        assert quote_1 in plain, f"missing verbatim Step 1 quote in {page}"
        assert quote_2 in plain, f"missing verbatim Step 2 quote in {page}"
        for tok in expected_tokens:
            assert tok in raw, f"missing {tok!r} in {page}"
        for stale in ("Vellamo", "Kestrelin-1", "Orbulin-B", "Palmin-2", "Driftin-1", "Compound ZV-04", "SYN000000"):
            assert stale not in raw, f"stale synthetic token {stale!r} still present in {page}"


def test_walkthrough_responsive_css_and_scroll_choreography() -> None:
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")

    assert ".wt-reader-grid" in site_css
    assert ".wt-sticky-col" in site_css
    assert "position: sticky;" in site_css
    assert "@media (max-width: 920px)" in site_css
    assert "@media (max-width: 640px)" in site_css

    tablet_block = site_css.split("@media (max-width: 920px)", 1)[1].split("@media (max-width: 640px)", 1)[0]
    assert ".wt-reader-grid { grid-template-columns: 1fr; }" in tablet_block
    assert ".wt-sticky-col { position: static; }" in tablet_block

    mobile_block = site_css.split("@media (max-width: 640px)", 1)[1]
    assert ".wt-anatomy-pills { grid-template-columns: 1fr; }" in mobile_block
    assert ".wt-paper-sheet" in mobile_block

    assert "IntersectionObserver" in app_js
    assert "data-wt-beat" in app_js
    assert "data-wt-tsv-toggle" in app_js
    assert "data-wt-step" in app_js
    assert "data-wt-trigger" in app_js
    assert "innerHTML" not in app_js
