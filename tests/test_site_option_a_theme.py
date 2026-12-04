"""Tests for Option A (Dark Hero Band + Crisp White Body) CSS scoping and 5 wording cleanups."""

from __future__ import annotations

import html
import json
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
def built_option_a(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path, Path]:
    base = tmp_path_factory.mktemp("site_option_a")
    tables_dir = base / "tables"
    views_dir = base / "views"
    papers_root = base / "papers"
    exp_dir = base / "export"
    site_dir = base / "dist"
    site_with_obs = base / "dist_with_obs"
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

    exp_obs = base / "export_obs"
    shutil.copytree(exp_dir, exp_obs)
    d_path = exp_obs / "MONDO_0001734.json"
    d_doc = json.loads(d_path.read_text(encoding="utf-8"))
    paper_id = d_doc["map"]["nodes"][0]["id"]
    gene_id = [n["id"] for n in d_doc["map"]["nodes"] if n["type"] == "gene"][0]
    d_doc["map"]["edges"].append(
        {
            "id": "e999",
            "source": paper_id,
            "target": gene_id,
            "kind": "claim",
            "kind_label": "Claim from a paper",
            "layer": "open_core",
            "layer_label": "Open",
            "share_alike": False,
            "observed": True,
            "claim_ids": [d_doc["claims"][0]["claim_id"]],
        }
    )
    d_path.write_text(json.dumps(d_doc, indent=1), encoding="utf-8")
    web_build.build_first_slice(exp_obs, site_with_obs, repo_root=REPO_ROOT, site_url="https://example.org")

    exp_no_cm = base / "export_no_cm"
    shutil.copytree(exp_dir, exp_no_cm)
    idx_path = exp_no_cm / "index.json"
    idx_doc = json.loads(idx_path.read_text(encoding="utf-8"))
    idx_doc.pop("claims_map", None)
    idx_path.write_text(json.dumps(idx_doc, indent=1), encoding="utf-8")
    cm_file = exp_no_cm / "claims_map.json"
    if cm_file.exists():
        cm_file.unlink()
    site_no_cm = base / "dist_no_cm"
    web_build.build_first_slice(exp_no_cm, site_no_cm, repo_root=REPO_ROOT, site_url="https://example.org")

    return site_dir, site_with_obs, site_no_cm, spec_dir


def test_option_a_light_root_tokens_and_dark_hero_header_scoping() -> None:
    tokens_css = (REPO_ROOT / "web" / "assets" / "tokens.css").read_text(encoding="utf-8")
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)

    # Zero hardcoded hex colors in site.css rules
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_no_comments)

    # Light :root ground in tokens.css and STRIKING_SIMPLE_TOKENS
    for src in (tokens_css, web_build.STRIKING_SIMPLE_TOKENS):
        assert "color-scheme: light;" in src
        assert "--bg-page: #F8FAFB;" in src
        assert "--bg-surface: #FFFFFF;" in src
        assert "--ink-primary: #111820;" in src
        assert "--ink-secondary: #4B5765;" in src
        assert "--accent: #1E7A76;" in src
        assert "--palette-black: #0B0C10;" in src
        assert "--palette-slate: #1F2833;" in src
        assert "--palette-aqua: #66FCF1;" in src
        assert "--dark-stage: #151B22;" in src
        assert "--dark-ink: #F2F5F7;" in src

    # Dark hero band + dark header scoping
    scope_match = re.search(r"\.hero-backdrop-wrap,\s*\.site-header\s*\{([^}]+)\}", site_css)
    assert scope_match is not None
    scope_body = scope_match.group(1)
    assert "color-scheme: dark;" in scope_body
    assert "--bg-page: var(--palette-black);" in scope_body
    assert "--bg-surface: var(--palette-slate);" in scope_body
    assert "--ink-primary: var(--dark-ink);" in scope_body
    assert "--accent: var(--palette-aqua);" in scope_body
    assert "--accent-ink: var(--palette-black);" in scope_body

    # Clean dark-to-light hero transition without dark-to-dark fade
    assert ".hero-backdrop-fade" not in site_css

    # Dark code/YAML <pre> blocks on white cards
    for cls in (r"\.worked-example-yaml", r"\.cli-pre"):
        m = re.search(cls + r"\s*\{([^}]+)\}", site_css)
        assert m is not None, f"missing {cls} rule"
        body = m.group(1)
        assert "background: var(--dark-stage);" in body
        assert "color: var(--dark-ink);" in body
        assert "border: 1px solid var(--dark-line);" in body


def test_five_wording_cleanups_on_built_pages(built_option_a: tuple[Path, Path, Path, Path]) -> None:
    site_dir, site_with_obs, site_no_cm, spec_dir = built_option_a
    pages = [
        site_dir / "index.html",
        site_dir / "papers" / "index.html",
        site_dir / "map" / "index.html",
        site_dir / "walkthrough" / "index.html",
        site_dir / "desk" / "index.html",
        site_dir / "points" / "index.html",
        site_dir / "join" / "index.html",
        spec_dir / "home.html",
        spec_dir / "claims_map.html",
        spec_dir / "walkthrough.html",
    ]
    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")

    for page in pages:
        raw = page.read_text(encoding="utf-8")
        assert ".hero-backdrop-fade" not in raw
        assert "Built from repository export at" not in raw
        assert "Compiled claims map" not in raw
        assert "Observed links on disease views" not in raw
        assert "Encoded YAML claim" not in raw
        assert "Entered record" not in raw

        visible = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw, flags=re.S)
        assert "in export" not in visible.lower(), f"found 'in export' in {page}"

        # Cleanup 2: single clear honest caveat in footer
        footer_match = re.search(r'<footer class="site-footer">(.*?)</footer>', raw, re.S)
        assert footer_match is not None
        footer_txt = html.unescape(footer_match.group(1))
        assert "Early research record — agent-extracted, not peer-reviewed or medical advice" in footer_txt

        # Cleanup 5: "Diseases" nav label while preserving desk.html link in multipage build
        nav_match = re.search(r'<nav class="nav-bar"[^>]*>(.*?)</nav>', raw, re.S)
        assert nav_match is not None
        assert re.findall(r"<a\b[^>]*>([^<]+)</a>", nav_match.group(1)) == [
            "Home",
            "Papers",
            "Map",
            "Diseases",
            "Walkthrough",
            "Points",
            "Join",
        ]

    assert "Entered record" not in app_js
    assert "What the agent submits" in app_js

    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    map_html = (site_dir / "map" / "index.html").read_text(encoding="utf-8")
    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    desk_html = (site_dir / "desk" / "index.html").read_text(encoding="utf-8")
    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")

    # Cleanup 1: "so far" and "Last updated ..."
    assert "Papers so far (" in home_html
    assert "Last updated " in home_html
    assert "Last updated " in points_html
    assert "Papers so far (" in desk_html

    # Cleanup 2: no redundant unverified stamps in Home, Map, Points hero subtitles
    for page_txt in (home_html, map_html, points_html):
        hero_sub = re.search(r'<p class="hero-sub">(.*?)</p>', page_txt, re.S)
        assert hero_sub is not None
        assert "unverified" not in hero_sub.group(1).lower()

    # Cleanup 3: Biological claims map + Claims beside public data
    no_cm_map_html = (site_no_cm / "map" / "index.html").read_text(encoding="utf-8")
    assert "<h2>Biological claims map</h2>" in no_cm_map_html
    obs_map_html = (site_with_obs / "map" / "index.html").read_text(encoding="utf-8")
    assert "<h2>Claims beside public data (" in obs_map_html

    # Cleanup 4: Structured claim (YAML) + What the agent submits
    assert "Structured claim (YAML)" in home_html
    assert "Structured claim (YAML)" in join_html
    assert "What the agent submits (4 claims across 2 experiments)" in home_html

    # Cleanup 5: desk/index.html href preserved on multipage build
    assert 'href="desk/index.html"' in home_html
    assert 'href="../desk/index.html"' in map_html
    assert "view Diseases" in home_html
