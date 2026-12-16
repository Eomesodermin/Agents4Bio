"""KAN-230: verify split per-page modules, Jinja2 templates, autoescaping, and `web.build` API parity."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
import tomllib

from jinja2 import FileSystemLoader, StrictUndefined, UndefinedError
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    patch_registry_load,
    stage_synth_kan129_papers,
    with_synth_ot_registry,
)
import web.build as web_build  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"

_EXPECTED_WEB_MODULES = (
    "site_common.py",
    "site_data.py",
    "home_pages.py",
    "map_pages.py",
    "papers_pages.py",
    "live_pages.py",
    "points_pages.py",
    "contributor_pages.py",
    "quests_pages.py",
    "desk_pages.py",
    "info_pages.py",
)

_EXPECTED_TEMPLATES = (
    "shell.html",
    "sitemap.xml",
    "home_hero.html",
    "home_body.html",
    "map_hero.html",
    "map_body.html",
    "map_body_empty.html",
    "papers_hero.html",
    "papers_body.html",
    "live_hero.html",
    "live_body.html",
    "points_hero.html",
    "points_body.html",
    "contributor_hero.html",
    "contributor_body.html",
    "quests_hero.html",
    "quests_body.html",
    "desk_hero.html",
    "desk_body.html",
    "walkthrough_hero.html",
    "walkthrough_body.html",
    "join_hero.html",
    "join_body.html",
    "about_hero.html",
    "about_body.html",
    "support_hero.html",
    "support_body.html",
)

_REQUIRED_WEB_BUILD_SYMBOLS = (
    "BASE_PALETTE_HEXES",
    "CANDIDATE_THEMES",
    "DEMO_PAPER_IDS",
    "FONT_SPECS",
    "GITHUB_LOGIN_RE",
    "GITHUB_SPONSORS_ENABLED",
    "GITHUB_SPONSORS_URL",
    "KOFI_URL",
    "LEADERBOARD_EXCLUDED_CONTRIBUTORS",
    "MAP_OBSERVED_EDGE_CAP",
    "MAP_PREVIEW_LINK_CAP",
    "MAP_SEARCH_INDEX_CAP",
    "META_DESCRIPTION",
    "OBSERVED_IN_DISEASE_LABEL",
    "PUBLIC_SITE_URL",
    "SAFE_SLUG_RE",
    "SPONSOR_CONTACT_EMAIL",
    "STRIKING_SIMPLE_TOKENS",
    "_cached_export_validator_pair",
    "_can_render_claim_quote",
    "_claim_direction_text",
    "_classify_agent_tool",
    "_classify_model",
    "_classify_model_family",
    "_collect_cumulative_timeline",
    "_contributor_avatar_html",
    "_contributor_avatar_svg",
    "_contributor_awards",
    "_contributor_next_milestone",
    "_contributor_slug_map",
    "_display_licence",
    "_export_validator",
    "_extract_disease_context_claims",
    "_extract_entity_label",
    "_extract_gene_only_claims",
    "_extract_observed_disease_edges",
    "_fast_schema_iter_errors",
    "_focal_display_labels",
    "_font_face_css",
    "_format_build_date_only",
    "_format_built_at_iso",
    "_format_context_summary",
    "_human_bytes",
    "_is_valid_api_node_id",
    "_join_prompt_batch",
    "_join_prompt_single",
    "_link_variant_note",
    "_load_favicon_assets",
    "_load_json_strict",
    "_load_map_network_module",
    "_load_map_release_meta",
    "_load_paper_pages_module",
    "_load_papers_metadata",
    "_load_registry_about_counts",
    "_map_link_sort_key",
    "_node_modality_suffix",
    "_order_focal_ring",
    "_paper_title_html",
    "_public_site_url",
    "_read_datasets_txt_from_docs",
    "_read_playbook_text_endpoints",
    "_render_claims_map_body",
    "_render_claims_map_focal_svg",
    "_render_contributor_body",
    "_render_contributor_checks_box",
    "_render_contributor_hero",
    "_render_disease_context_section",
    "_render_gene_only_section",
    "_render_home_active_quest_card",
    "_render_join_body",
    "_render_join_box",
    "_render_live_hero",
    "_render_map_download_card",
    "_render_markdown_doc",
    "_render_paper_reviews_cell",
    "_render_points_table_block",
    "_render_provenance_card",
    "_render_quest_card",
    "_render_quests_body",
    "_render_quests_hero",
    "_render_shell",
    "_render_sitemap_xml",
    "_render_support_body",
    "_render_two_paper_edges_section",
    "_render_worked_example",
    "_resolve_quests_doc",
    "_safe_https_url",
    "_select_focal_nodes",
    "_select_map_preview_links",
    "_staged_milestone_state",
    "_strip_real_paper_quotes",
    "_sub_schema_validator",
    "_validate_claims_map_doc",
    "_validate_contributors_doc",
    "_validate_paper_reviews_doc",
    "_validate_points_doc",
    "_wrap_focal_label",
    "build_first_slice",
    "build_single_file_specimens",
    "e",
    "get_template_env",
    "load_checked_export",
    "main",
    "render_template",
)


def test_split_modules_and_templates_exist() -> None:
    web_dir = REPO_ROOT / "web"
    templates_dir = web_dir / "templates"
    for fname in _EXPECTED_WEB_MODULES:
        assert (web_dir / fname).is_file(), f"missing split module: web/{fname}"
    for tname in _EXPECTED_TEMPLATES:
        assert (templates_dir / tname).is_file(), f"missing Jinja template: web/templates/{tname}"

    env = web_build.get_template_env()
    assert isinstance(env.loader, FileSystemLoader)
    loader_paths = [Path(p).resolve() for p in env.loader.searchpath]
    assert templates_dir.resolve() in loader_paths

    all_templates = sorted(
        p.relative_to(templates_dir).as_posix()
        for p in templates_dir.rglob("*")
        if p.is_file()
    )
    assert len(all_templates) == 58
    for rel in all_templates:
        tpl = env.get_template(rel)
        assert tpl is not None


def test_jinja_autoescape_is_active_and_matches_html_escape() -> None:
    env = web_build.get_template_env()
    assert env.autoescape("shell.html") is True
    assert env.autoescape("sitemap.xml") is True
    assert env.autoescape("plain.txt") is False
    assert env.undefined is StrictUndefined

    hostile = "<script>alert('xss')</script>\"&"
    rendered = env.from_string("<div>{{ payload }}</div>").render(payload=hostile)
    assert rendered == f"<div>{web_build.e(hostile)}</div>"
    assert "&#x27;" in rendered
    with pytest.raises(UndefinedError):
        env.from_string("<div>{{ undefined_var }}</div>").render()


def test_gate_index_pyproject_and_paper_title_facade() -> None:
    from a4b import gate_index

    expected_indexed = {f"web/{fname}" for fname in _EXPECTED_WEB_MODULES}
    assert expected_indexed <= set(gate_index._INDEX_EXTRA_MODULES)

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    core_deps = pyproject["project"]["dependencies"]
    datasets_deps = pyproject["project"]["optional-dependencies"]["datasets"]
    assert not any(dep.lower().startswith("jinja2") for dep in core_deps)
    assert "Jinja2>=3.1,<4" in datasets_deps

    hostile = "<script>alert('xss')</script>"
    title_html = web_build._paper_title_html(
        "PMC9900129",
        hostile,
        "https://example.org/paper",
        viewer_rel_prefix="../",
        viewer_paper_ids={"PMC9900129"},
    )
    assert hostile not in title_html
    assert web_build.e(hostile) in title_html
    assert 'href="../paper/index.html?id=PMC9900129"' in title_html


def test_web_build_exports_and_file_location_import_parity() -> None:
    for attr in _REQUIRED_WEB_BUILD_SYMBOLS:
        assert hasattr(web_build, attr), f"web.build missing exported symbol: {attr}"

    # Verify standalone spec_from_file_location import works with clean sys.path (paper_gate pattern).
    script = (
        "import importlib.util; "
        f"p = {str(REPO_ROOT / 'web' / 'build.py')!r}; "
        "spec = importlib.util.spec_from_file_location('_isolated_web_build', p); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "assert hasattr(mod, 'build_first_slice') and hasattr(mod, '_render_shell'); "
        "assert mod.SPONSOR_CONTACT_EMAIL == "
        f"{web_build.SPONSOR_CONTACT_EMAIL!r}"
    )
    env = {"PATH": "", "PYTHONPATH": ""}
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, f"isolated import failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"


def test_support_body_uses_sponsor_contact_email(monkeypatch: pytest.MonkeyPatch) -> None:
    default_html = web_build._render_support_body()
    assert f'href="mailto:{web_build.SPONSOR_CONTACT_EMAIL}"' in default_html

    monkeypatch.setattr(web_build, "SPONSOR_CONTACT_EMAIL", "synthetic-sponsor-contact")
    patched_html = web_build._render_support_body()
    assert 'href="mailto:synthetic-sponsor-contact"' in patched_html


def test_synthetic_site_and_specimen_build_with_hostile_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_registry_load(monkeypatch)
    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    tables_dir = tmp_path / "tables"
    views_dir = tmp_path / "views"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "site_out"
    spec_dir = tmp_path / "specimens"

    build_open_targets_tables(OT_FIXTURE, tables_dir)
    compile_edge_views(tables_dir, views_dir, combine=["open_core", "share_alike"])
    papers_root = stage_synth_kan129_papers(tmp_path, licence="CC-BY-4.0")
    export_site_data(
        [SYNTH_DISEASE],
        papers_root,
        views_dir,
        exp_dir,
        include_share_alike=True,
        reg=reg,
    )

    summary = web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-15T12:00:00Z",
        site_url="https://example.org/a4b",
        papers_root=papers_root,
        skip_git_history=True,
    )
    spec_summary = web_build.build_single_file_specimens(
        exp_dir,
        spec_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-15T12:00:00Z",
        site_url="https://example.org/a4b",
    )

    assert summary["theme"] == "striking_simple"
    for rel in (
        "index.html",
        "papers/index.html",
        "paper/index.html",
        "disease/index.html",
        "map/index.html",
        "live/index.html",
        "walkthrough/index.html",
        "about/index.html",
        "desk/index.html",
        "points/index.html",
        "join/index.html",
        "support/index.html",
        "quests/index.html",
        "concepts/index.html",
        "sitemap.xml",
        "robots.txt",
        "feeds/all.xml",
        "map/graph.json",
        "map/links.json",
    ):
        assert (site_dir / rel).is_file(), f"missing built artifact: {rel}"

    assert (spec_dir / "claims_map.html").is_file()
    assert (spec_dir / "home.html").is_file()
    assert (spec_dir / "walkthrough.html").is_file()
    assert len(spec_summary["specimens"]) == 3

    hostile = "<script>alert('xss')</script>\"&"
    escaped = web_build.e(hostile)
    shell_html = web_build._render_shell(
        hostile,
        "home",
        0,
        "<div>hero</div>",
        "<div>body</div>",
        "2026-12-15T12:00:00Z",
        description=hostile,
        site_url="https://example.org/a4b",
    )
    assert hostile not in shell_html
    assert escaped in shell_html
    assert f'<meta name="description" content="{escaped}"' in shell_html

    contrib_hero = web_build._render_contributor_hero(
        hostile,
        1,
        2,
        10,
        "https://example.org/a4b/contributors/synth/",
        profile=None,
        led_domains=[hostile],
    )
    assert hostile not in contrib_hero
    assert escaped in contrib_hero

    checks_html = web_build._render_contributor_checks_box(
        {
            "papers": 3,
            "checked": 25,
            "conflicts": 1,
            "conflicts_reviews_differ": 0,
            "overclaim": 1,
            "planted_checks": 2,
            "planted_caught": 1,
            "review_shared_claims": 0,
            "review_agreed_claims": 0,
            "data_agreed": 0,
            "data_disagreed": 0,
        }
    )
    assert "\n        <p style=\"margin:var(--s-1) 0 0 0;\">" in checks_html
