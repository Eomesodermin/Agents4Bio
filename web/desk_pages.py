"""Diseases overview (`/desk/`) page builders."""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
import re
import sys
from typing import Any

from markupsafe import Markup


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
_gamification = _load_sibling("gamification")

DEFAULT_SITE_URL = _sc.DEFAULT_SITE_URL
_contributor_link_html = _sc._contributor_link_html
_plural = _sc._plural
_public_site_url = _sc._public_site_url
_shorten = _sc._shorten
e = _sc.e
render_template = _sc.render_template

LICENCE_DISPLAY_MAX = 16


def _display_licence(raw: str) -> str:
    """Short licence label for display, e.g. CC-BY-4.0, "CC BY 4.0 (Creative Commons ...)" and "cc by (... /by/4.0/)"
    all read CC BY 4.0; stored data stays as is."""
    return _shorten(_normalise_licence(raw), LICENCE_DISPLAY_MAX)


def _normalise_licence(raw: str) -> str:
    base = raw.split("(", 1)[0].strip()
    m = re.fullmatch(r"(?i)cc[-_ ]((?:by|sa|nc|nd)(?:[-_ ](?:by|sa|nc|nd))*)(?:[-_ ](\d(?:\.\d)?))?", base)
    if not m:
        return raw
    version = m.group(2)
    if version is None:
        url_version = re.search(r"/licenses/[a-z-]+/(\d(?:\.\d)?)", raw)
        version = url_version.group(1) if url_version else None
    terms = [t.upper() for t in re.split(r"[-_ ]", m.group(1))]
    label = f"CC {terms[0]}" + "".join(f"-{t}" for t in terms[1:])
    return f"{label} {version}" if version else label


def _render_desk_hero() -> str:
    return render_template("desk_hero.html")


def _render_desk_body(
    export: dict[str, Any],
    *,
    contributor_slugs: dict[str, str] | None = None,
    topic_leads: dict[str, Any] | None = None,
    site_url: str = DEFAULT_SITE_URL,
) -> str:
    public_base = _public_site_url(site_url)
    disease_cards = []
    for d_doc in export["diseases"]:
        d_info = d_doc["disease"]
        stats = d_doc["stats"]
        cov = d_doc["coverage"]
        n_genes = int(stats["genes_associated"])
        n_covered = int(cov["genes_with_claims"])
        n_claims = int(stats["claims_from_papers"])
        n_ctx_claims = len(d_doc.get("disease_context_claims") or [])
        n_gene_only_claims = int(stats.get("gene_only_claims") or len(d_doc.get("gene_only_claims") or []))
        n_sources = sum(1 for s in d_doc["sources"] if "open_core" in s["layers"])
        pct = (100.0 * n_covered / n_genes) if n_genes > 0 else 0.0
        bar_done = max(1.2, pct) if n_covered > 0 else 0.0
        ctx_meta = (
            f" &middot; {n_ctx_claims:,} {_plural(n_ctx_claims, 'disease-context claim')}"
            if n_ctx_claims > 0
            else ""
        )
        go_meta = (
            f" &middot; {n_gene_only_claims:,} {_plural(n_gene_only_claims, 'gene-only claim')}"
            if n_gene_only_claims > 0
            else ""
        )
        curators_strip = _gamification.render_disease_lead_curators_strip(
            d_info["id"],
            d_info["name"],
            topic_leads,
            render_contributor_link=lambda h: _contributor_link_html(h, contributor_slugs, prefix="../"),
        )
        d_folder = str(d_info["id"]).replace(":", "_", 1)
        disease_cards.append(
            {
                "id": d_info["id"],
                "name": d_info["name"],
                "folder": d_folder,
                "n_covered": n_covered,
                "n_genes": n_genes,
                "pct_txt": f"{pct:.1f}",
                "bar_done": f"{bar_done:.2f}",
                "n_claims": n_claims,
                "plural_claim": _plural(n_claims, "claim"),
                "ctx_meta": Markup(ctx_meta),
                "go_meta": Markup(go_meta),
                "n_sources": n_sources,
                "plural_source": _plural(n_sources, "source"),
                "curators_strip": Markup(curators_strip),
            }
        )

    papers = export["papers"]
    paper_rows = []
    for p in papers:
        title_html = f'<a href="{e(p["url"])}">{e(p["title"])}</a>' if p["url"] else e(p["title"])
        year_txt = str(p["year"]) if p["year"] is not None else "Not stated"
        lic_txt = _display_licence(p["licence"]) if p["licence"] else "Not stated"
        retracted_html = ' <span class="status-pill status-refused">x Retracted</span>' if p["retracted"] else ""
        on_views = int(p["claims_on_exported_pages"])
        claims_cell = f"{p['claims_in_paper']:,}"
        if on_views > 0:
            claims_cell += f'<span class="claims-on-views muted">{on_views:,} on disease views</span>'
        claims_cell = f'<span class="claims-cell">{claims_cell}</span>'
        paper_rows.append(
            {
                "paper_id": p["paper_id"],
                "retracted_html": Markup(retracted_html),
                "title_html": Markup(title_html),
                "year_txt": year_txt,
                "licence_raw": p["licence"] or "",
                "lic_txt": lic_txt,
                "claims_cell": Markup(claims_cell),
            }
        )

    return render_template(
        "desk_body.html",
        public_base=public_base,
        n_papers=len(papers),
        n_diseases=len(export["diseases"]),
        paper_rows=paper_rows,
        disease_cards=disease_cards,
    )
