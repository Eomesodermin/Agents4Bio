"""Papers index page builders."""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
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

DEFAULT_GITHUB_REPO = _sc.DEFAULT_GITHUB_REPO
DEFAULT_SITE_URL = _sc.DEFAULT_SITE_URL
GITHUB_REPO_RE = _sc.GITHUB_REPO_RE
SAFE_REVIEW_FILE_RE = _sc.SAFE_REVIEW_FILE_RE
VERDICT_LABELS = _sc.VERDICT_LABELS
_contributor_link_html = _sc._contributor_link_html
_depth_summary_text = _sc._depth_summary_text
_paper_title_html = _sc._paper_title_html
_plural = _sc._plural
_public_site_url = _sc._public_site_url
_render_depth_badge = _sc._render_depth_badge
_render_excluded_entries_notice = _sc._render_excluded_entries_notice
_render_feed_bar = _sc._render_feed_bar
_render_map_download_card = _sc._render_map_download_card
_render_unreadable_metadata_notice = _sc._render_unreadable_metadata_notice
_safe_entry_rel = _sc._safe_entry_rel
_safe_https_url = _sc._safe_https_url
e = _sc.e
render_template = _sc.render_template


def _render_paper_reviews_cell(
    reviews: dict[str, Any] | None,
    *,
    clean_repo: str,
    contributor_slugs: dict[str, str] | None,
) -> str:
    """The Reviews cell of one paper row: how many counted reviews, how many claims they differ on, and, folded, each
    claim with every review's verdict."""
    if reviews is None:
        return '<span class="muted">None counted</span>'
    n_reviews = len(reviews["reviews"])
    n_differ = int(reviews["claims_reviews_differ"])
    differ_html = (
        f' <span class="status-pill status-pending">Reviews differ on {n_differ:,} {_plural(n_differ, "claim")}</span>'
        if n_differ
        else ""
    )
    entry_rel = _safe_entry_rel(reviews.get("entry_rel"))
    files: list[str] = []
    for review in reviews["reviews"]:
        name = review["file"]
        if clean_repo and entry_rel and SAFE_REVIEW_FILE_RE.fullmatch(name):
            href = f"https://github.com/{clean_repo}/blob/main/{entry_rel}/reviews/{name}"
            files.append(f'<a href="{e(href)}" target="_blank" rel="noopener noreferrer">{e(name)}</a>')
        else:
            files.append(f'<span class="code-id">{e(name)}</span>')
    items: list[str] = []
    for claim in reviews["claims"]:
        earlier = ' <span class="muted">(earlier claims)</span>' if not claim["current"] else ""
        mark = ' <span class="status-pill status-pending">Reviews differ</span>' if claim["reviews_differ"] else ""
        verdicts = "; ".join(
            f"{_contributor_link_html(r['reviewer'], contributor_slugs, prefix='../')} "
            f"{e(VERDICT_LABELS.get(r['verdict'], r['verdict']))}"
            for r in claim["reviews"]
        )
        items.append(f'<li><span class="code-id">{e(claim["claim_id"])}</span>{earlier}{mark}: {verdicts}</li>')
    return (
        f'<details data-paper-reviews><summary>{n_reviews:,} {_plural(n_reviews, "review")}{differ_html}</summary>'
        f'<p class="muted" style="margin:var(--s-1) 0 0 0;font-size:var(--text-sm);">Review files: {", ".join(files)}</p>'
        f'<ul style="margin:var(--s-1) 0 0 0;padding-left:1.1em;font-size:var(--text-sm);">{"".join(items)}</ul>'
        "</details>"
    )


def _render_papers_hero(export: dict[str, Any], site_url: str) -> str:
    c = export["counts"]
    n_p = int(c["papers_in_export"])
    n_c = int(c["claims_in_exported_papers"])
    if n_p == 0:
        sub = "Merged paper entries appear here with their journal, claims count, contributor, and repository entry link."
    else:
        sub = (
            f"{n_p:,} {_plural(n_p, 'paper')} and {n_c:,} {_plural(n_c, 'claim')} entered so far. "
            f"Each row links to the published article and its checked entry."
        )
    return render_template("papers_hero.html", sub=sub)


def _render_papers_body(
    export: dict[str, Any],
    built_at: str,
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    contributor_slugs: dict[str, str] | None = None,
    map_release_meta: dict[str, Any] | None = None,
    papers_meta: dict[str, Any] | None = None,
    viewer_paper_ids: set[str] | frozenset[str] | None = None,
    site_url: str = DEFAULT_SITE_URL,
) -> str:
    papers = sorted(
        export["papers"],
        key=lambda p: (-int(p["claims_in_paper"]), -(p["year"] or 0), p["paper_id"]),
    )
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    by_paper = papers_meta.get("by_paper", {}) if papers_meta else {}
    reviews_by_paper = export.get("paper_reviews") or {}
    overall_depth = papers_meta.get("overall", {}).get("depth_counts") if papers_meta else None
    depth_summary_html = (
        f" &middot; {_depth_summary_text(overall_depth)}"
        if overall_depth and papers
        else ""
    )

    rows = []
    for p in papers:
        pid = p["paper_id"]
        paper_url = _safe_https_url(p.get("url"))
        pid_html = (
            f'<a href="{e(paper_url)}" target="_blank" rel="noopener noreferrer">{e(pid)}</a>'
            if paper_url
            else e(pid)
        )
        title_html = _paper_title_html(
            pid,
            p["title"],
            paper_url,
            viewer_rel_prefix="../",
            viewer_paper_ids=viewer_paper_ids,
        )
        retracted_html = ' <span class="status-pill status-refused">x Retracted</span>' if p.get("retracted") else ""

        journal = p.get("journal")
        year = p.get("year")
        if journal and year is not None:
            journal_year_html = f"{e(journal)} &middot; {int(year)}"
        elif journal:
            journal_year_html = e(journal)
        elif year is not None:
            journal_year_html = str(int(year))
        else:
            journal_year_html = '<span class="muted">Not stated</span>'

        contrib_html = _contributor_link_html(
            p.get("contributor"),
            contributor_slugs,
            prefix="../",
            missing_label="Not recorded",
        )

        entry_rel = _safe_entry_rel(p.get("entry_rel"))
        if clean_repo and entry_rel:
            entry_href = f"https://github.com/{clean_repo}/tree/main/{entry_rel}"
            entry_html = f'<a href="{e(entry_href)}" target="_blank" rel="noopener noreferrer">{e(entry_rel)}</a>'
        elif entry_rel:
            entry_html = f'<span class="muted">{e(entry_rel)}</span>'
        else:
            entry_html = '<span class="muted">Not stated</span>'

        depth = by_paper.get(pid, {}).get("depth", "Text")
        reviews_html = _render_paper_reviews_cell(
            reviews_by_paper.get(pid), clean_repo=clean_repo, contributor_slugs=contributor_slugs
        )
        rows.append(
            {
                "pid_html": Markup(pid_html),
                "retracted_html": Markup(retracted_html),
                "title_html": Markup(title_html),
                "journal_year_html": Markup(journal_year_html),
                "depth_badge_html": Markup(_render_depth_badge(depth)),
                "claims_in_paper": int(p["claims_in_paper"]),
                "reviews_html": Markup(reviews_html),
                "contrib_html": Markup(contrib_html),
                "entry_html": Markup(entry_html),
            }
        )

    unreadable_notice_html = _render_unreadable_metadata_notice(
        papers_meta.get("unreadable_entries") if papers_meta else None
    )
    excluded_notice_html = _render_excluded_entries_notice(export.get("excluded_entries") or [])
    download_card_html = _render_map_download_card(
        export,
        built_at,
        map_release_meta=map_release_meta,
        github_repo=github_repo,
    )
    feed_bar_html = _render_feed_bar(
        "../feeds/all.xml",
        f"{_public_site_url(site_url)}/feeds/all.xml",
        label="Subscribe",
    )
    return render_template(
        "papers_body.html",
        n_papers=len(papers),
        plural_paper=_plural(len(papers), "paper"),
        depth_summary_html=Markup(depth_summary_html),
        rows=rows,
        feed_bar_html=Markup(feed_bar_html),
        excluded_notice_html=Markup(excluded_notice_html),
        download_card_html=Markup(download_card_html),
        unreadable_notice_html=Markup(unreadable_notice_html),
    )
