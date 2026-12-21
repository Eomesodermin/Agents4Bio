"""Walkthrough, Join, About, and Support static page builders."""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
import re
import sys
from typing import Any

from markupsafe import Markup
import yaml


def _load_sibling(stem: str) -> Any:
    target = Path(__file__).resolve().with_name(f"{stem}.py")
    resolved = target.resolve()
    pkg_name = f"web.{stem}"
    pkg_cached = sys.modules.get(pkg_name)
    if pkg_cached is not None:
        pfile = getattr(pkg_cached, "__file__", None)
        if pfile and Path(pfile).resolve() == resolved:
            return pkg_cached
    mod_key = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_a4b_web_{stem}_{mod_key}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, target)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load {target}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_sc = _load_sibling("site_common")
_sd = _load_sibling("site_data")
_home = _load_sibling("home_pages")

CHECK_COMMAND = _sc.CHECK_COMMAND
DEFAULT_GITHUB_REPO = _sc.DEFAULT_GITHUB_REPO
DEFAULT_SITE_URL = _sc.DEFAULT_SITE_URL
GITHUB_SPONSORS_ENABLED = _sc.GITHUB_SPONSORS_ENABLED
GITHUB_SPONSORS_URL = _sc.GITHUB_SPONSORS_URL
KOFI_URL = _sc.KOFI_URL
MAP_SQLITE_GZ_FILENAME = _sc.MAP_SQLITE_GZ_FILENAME
_github_repo_slug = _sc._github_repo_slug
_map_sqlite_download_url = _sc._map_sqlite_download_url
_read_join_txt_from_docs = _sd._read_join_txt_from_docs
_render_join_box = _sc._render_join_box
_render_walkthrough_cinema = _home._render_walkthrough_cinema
_render_what_you_can_ask_section = _sc._render_what_you_can_ask_section
_render_worked_example = _sc._render_worked_example
_repo_root = _sc._repo_root
_safe_https_url = _sc._safe_https_url
e = _sc.e
render_template = _sc.render_template


def _render_walkthrough_hero(site_url: str) -> str:
    return render_template("walkthrough_hero.html")


def _render_walkthrough_page_body(
    fig2_src: str = "../assets/pmc9556320_fig2.png",
    *,
    has_pmc9556320_shard: bool = False,
    rel_prefix: str = "../",
) -> str:
    return render_template(
        "walkthrough_body.html",
        walkthrough_cinema_html=Markup(
            _render_walkthrough_cinema(
                fig2_src=fig2_src,
                has_pmc9556320_shard=has_pmc9556320_shard,
                rel_prefix=rel_prefix,
            )
        ),
        worked_example_html=Markup(
            _render_worked_example(
                full_schema=True,
                has_pmc9556320_shard=has_pmc9556320_shard,
                rel_prefix=rel_prefix,
            )
        ),
        check_command=CHECK_COMMAND,
    )


def _render_md_bold(text: str) -> str:
    return re.sub(r"\*\*([^*\n]+)\*\*", lambda m: f"<strong>{m.group(1)}</strong>", e(text))


def _render_md_inline(text: str) -> str:
    parts = re.split(r"`([^`\n]+)`", text)
    out: list[str] = []
    link_re = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
    for idx, chunk in enumerate(parts):
        if idx % 2 == 1:
            out.append(f'<code class="code-id">{e(chunk)}</code>')
            continue
        pos = 0
        for m in link_re.finditer(chunk):
            if m.start() > pos:
                out.append(_render_md_bold(chunk[pos : m.start()]))
            label, url = m.group(1), m.group(2)
            safe_url = _safe_https_url(url)
            if safe_url is not None:
                out.append(
                    f'<a href="{e(safe_url)}" target="_blank" rel="noopener noreferrer">{_render_md_bold(label)}</a>'
                )
            else:
                out.append(_render_md_bold(m.group(0)))
            pos = m.end()
        if pos < len(chunk):
            out.append(_render_md_bold(chunk[pos:]))
    return "".join(out)


def _render_markdown_doc(md_text: str) -> str:
    """Convert subset Markdown (headings, paragraphs, nested lists, fences, code, links, bold) to safe HTML."""
    lines = md_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[str] = []
    i = 0
    n = len(lines)

    def _is_list_start(line: str) -> tuple[str, int, str] | None:
        m_ul = re.match(r"^( *)-\s+(.*)$", line)
        if m_ul:
            return "ul", len(m_ul.group(1)), m_ul.group(2)
        m_ol = re.match(r"^( *)\d+\.\s+(.*)$", line)
        if m_ol:
            return "ol", len(m_ol.group(1)), m_ol.group(2)
        return None

    def _consume_list(start_idx: int, min_indent: int, list_tag: str) -> tuple[str, int]:
        items_html: list[str] = []
        idx = start_idx
        while idx < n:
            line = lines[idx]
            if not line.strip():
                look = idx + 1
                while look < n and not lines[look].strip():
                    look += 1
                next_info = _is_list_start(lines[look]) if look < n else None
                if next_info is not None and next_info[0] == list_tag and next_info[1] == min_indent:
                    idx = look
                    continue
                break
            info = _is_list_start(line)
            if info is None or info[0] != list_tag or info[1] != min_indent:
                break
            text_parts = [info[2].strip()]
            sub_blocks: list[str] = []
            idx += 1
            while idx < n:
                nxt = lines[idx]
                if not nxt.strip():
                    break
                if nxt.startswith("```") or re.match(r"^#{1,6}\s+", nxt):
                    break
                nxt_info = _is_list_start(nxt)
                if nxt_info is not None:
                    if nxt_info[1] > min_indent:
                        sub_html, idx = _consume_list(idx, nxt_info[1], nxt_info[0])
                        sub_blocks.append(sub_html)
                        continue
                    break
                if nxt.startswith(" "):
                    text_parts.append(nxt.strip())
                    idx += 1
                    continue
                break
            li_body = _render_md_inline(" ".join(text_parts))
            if sub_blocks:
                li_body += "".join(sub_blocks)
            items_html.append(f"<li>{li_body}</li>")
        return f"<{list_tag}>{''.join(items_html)}</{list_tag}>", idx

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("```"):
            i += 1
            code_lines: list[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n and lines[i].strip().startswith("```"):
                i += 1
            blocks.append(f'<pre class="cli-pre"><code>{e("\n".join(code_lines))}</code></pre>')
            continue
        m_h = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m_h:
            level = len(m_h.group(1))
            tag = "h3" if level <= 2 else ("h4" if level == 3 else "h5")
            blocks.append(f"<{tag}>{_render_md_inline(m_h.group(2).strip())}</{tag}>")
            i += 1
            continue
        list_info = _is_list_start(line)
        if list_info is not None:
            list_html, i = _consume_list(i, list_info[1], list_info[0])
            blocks.append(list_html)
            continue
        para_lines = [stripped]
        i += 1
        while i < n:
            nxt = lines[i]
            nxt_s = nxt.strip()
            if not nxt_s or nxt_s.startswith("```") or re.match(r"^#{1,6}\s+", nxt) or _is_list_start(nxt) is not None:
                break
            para_lines.append(nxt_s)
            i += 1
        blocks.append(f"<p>{_render_md_inline(' '.join(para_lines))}</p>")

    return "\n".join(blocks)


def _render_join_hero(site_url: str) -> str:
    return render_template(
        "join_hero.html",
        join_box_html=Markup(_render_join_box(site_url, include_controls=False, setup_href="#agent-setup")),
    )


def _render_join_body(site_url: str = DEFAULT_SITE_URL, *, join_md: str | None = None) -> str:
    md_text = join_md if join_md is not None else _read_join_txt_from_docs(_repo_root())
    procedure_html = _render_markdown_doc(md_text)
    return render_template(
        "join_body.html",
        check_command=CHECK_COMMAND,
        procedure_html=Markup(procedure_html),
    )


def _render_about_hero() -> str:
    return render_template("about_hero.html")


def _load_registry_about_counts(root: Path) -> dict[str, int]:
    """Read live registry source, species, and open-core set counts from registry_v1_sources.yaml."""
    manifest_path = root / "registry" / "registry_v1_sources.yaml"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise FileNotFoundError(f"required registry manifest not found: {manifest_path}")
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"malformed registry manifest (expected mapping): {manifest_path}")

    sources = data.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError(f"malformed registry manifest (expected non-empty sources list): {manifest_path}")

    species_files = data.get("species_files")
    if not isinstance(species_files, dict) or not species_files:
        raise ValueError(f"malformed registry manifest (expected non-empty species_files mapping): {manifest_path}")

    species_taxa = data.get("species_taxa")
    taxa_count = species_taxa.get("terms") if isinstance(species_taxa, dict) else None
    if isinstance(taxa_count, bool) or not isinstance(taxa_count, int) or taxa_count <= 0:
        raise ValueError(f"malformed registry manifest (expected positive species_taxa.terms int): {manifest_path}")

    set_terms = data.get("set_terms")
    if not isinstance(set_terms, dict):
        raise ValueError(f"malformed registry manifest (expected set_terms mapping): {manifest_path}")
    set_count = set_terms.get("terms")
    if isinstance(set_count, bool) or not isinstance(set_count, int) or set_count <= 0:
        raise ValueError(f"malformed registry manifest (expected positive set_terms.terms int): {manifest_path}")
    layer_counts = set_terms.get("terms_by_licence_layer")
    if not isinstance(layer_counts, dict):
        raise ValueError(f"malformed registry manifest (expected set_terms.terms_by_licence_layer mapping): {manifest_path}")
    open_core_sets = layer_counts.get("open_core")
    if isinstance(open_core_sets, bool) or not isinstance(open_core_sets, int) or open_core_sets <= 0:
        raise ValueError(f"malformed registry manifest (expected positive open_core set_terms count): {manifest_path}")

    return {
        "sources": len(sources),
        "species_files": len(species_files),
        "species_taxa": taxa_count,
        "set_terms": set_count,
        "open_core_set_terms": open_core_sets,
    }


def _render_about_body(
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    repo_root: Path | None = None,
    registry_counts: dict[str, int] | None = None,
) -> str:
    counts = registry_counts if registry_counts is not None else _load_registry_about_counts(repo_root or _repo_root())
    repo_slug = _github_repo_slug(github_repo)
    repo_url = f"https://github.com/{repo_slug}"
    return render_template(
        "about_body.html",
        n_sources=int(counts["sources"]),
        n_species_files=int(counts["species_files"]),
        n_species_taxa=int(counts["species_taxa"]),
        n_open_core_sets=int(counts["open_core_set_terms"]),
        repo_url=repo_url,
        concern_url=f"{repo_url}/issues/new?template=paper-concern.yml",
        sqlite_url=_map_sqlite_download_url(github_repo=github_repo),
        sqlite_filename=MAP_SQLITE_GZ_FILENAME,
        license_data_url=f"{repo_url}/blob/main/LICENSE-DATA.md",
        sponsors_doc_url=f"{repo_url}/blob/main/docs/SPONSORS.md",
        what_you_can_ask_html=Markup(_render_what_you_can_ask_section()),
    )


def _render_support_hero() -> str:
    return render_template("support_hero.html")


def _render_support_body(
    *,
    contact_email: str = "",
    github_sponsors_enabled: bool | None = None,
) -> str:
    build_mod = sys.modules.get("web.build")
    if not contact_email:
        if build_mod is not None and hasattr(build_mod, "SPONSOR_CONTACT_EMAIL"):
            contact_email = str(build_mod.SPONSOR_CONTACT_EMAIL)
    if github_sponsors_enabled is None:
        if build_mod is not None and hasattr(build_mod, "GITHUB_SPONSORS_ENABLED"):
            github_sponsors_enabled = bool(build_mod.GITHUB_SPONSORS_ENABLED)
        else:
            github_sponsors_enabled = GITHUB_SPONSORS_ENABLED
    grid_cls = "support-cards-grid is-three-col" if github_sponsors_enabled else "support-cards-grid"
    return render_template(
        "support_body.html",
        grid_cls=grid_cls,
        github_sponsors_enabled=github_sponsors_enabled,
        github_sponsors_url=GITHUB_SPONSORS_URL,
        kofi_url=KOFI_URL,
        contact_email=contact_email,
    )
