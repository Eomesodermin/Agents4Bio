"""Contributor profile page (`/contributors/<slug>/`) builders and awards helpers."""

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

DEFAULT_GITHUB_REPO = _sc.DEFAULT_GITHUB_REPO
GITHUB_REPO_RE = _sc.GITHUB_REPO_RE
SITE_NAME = _sc.SITE_NAME
_contributor_avatar_html = _sc._contributor_avatar_html
_count_figure_papers = _sc._count_figure_papers
_depth_summary_text = _sc._depth_summary_text
_ensure_src_on_path = _sc._ensure_src_on_path
_github_profile_url = _sc._github_profile_url
_paper_title_html = _sc._paper_title_html
_plural = _sc._plural
_render_depth_badge = _sc._render_depth_badge
_render_provenance_card = _sc._render_provenance_card
_render_share_bar = _sc._render_share_bar
_safe_entry_rel = _sc._safe_entry_rel
_safe_https_url = _sc._safe_https_url
e = _sc.e
render_template = _sc.render_template


def _sanitize_badge_label(label: str, max_len: int = 28) -> str:
    clean = " ".join(re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", str(label)).split())
    if len(clean) <= max_len:
        return clean
    return clean[: max(1, max_len - 3)].rstrip() + "..."


def _md_escape(text: str) -> str:
    """Backslash-escape CommonMark ASCII punctuation so contributor/entity labels render as literal text."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!<>|&~])", r"\\\1", text)


def _contributor_awards(
    n_papers: int,
    n_points: int,
    rank: int | None = None,
    *,
    n_figure_papers: int = 0,
    led_domains: list[str] | None = None,
) -> list[dict[str, Any]]:
    top3_earned = rank is not None and rank <= 3
    domains = [d for d in (led_domains or []) if isinstance(d, str) and d.strip()]
    top_domain = _sanitize_badge_label(domains[0], max_len=24) if domains else ""
    extra_domains = f" (+{len(domains) - 1})" if len(domains) > 1 else ""
    return [
        {
            "key": "first_entry",
            "title": "First Pin",
            "threshold": "1+ paper",
            "earned": n_papers >= 1,
            "status": "Unlocked" if n_papers >= 1 else f"{1 - n_papers} more paper",
        },
        {
            "key": "field_mapper",
            "title": "Surveyor",
            "threshold": "10+ papers",
            "earned": n_papers >= 10,
            "status": "Unlocked" if n_papers >= 10 else f"{10 - n_papers} more {_plural(10 - n_papers, 'paper')}",
        },
        {
            "key": "corpus_builder",
            "title": "Cartographer",
            "threshold": "25+ papers",
            "earned": n_papers >= 25,
            "status": "Unlocked" if n_papers >= 25 else f"{25 - n_papers} more {_plural(25 - n_papers, 'paper')}",
        },
        {
            "key": "pathway_pioneer",
            "title": "Atlas Architect",
            "threshold": "50+ papers",
            "earned": n_papers >= 50,
            "status": "Unlocked" if n_papers >= 50 else f"{50 - n_papers} more {_plural(50 - n_papers, 'paper')}",
        },
        {
            "key": "figure_reader",
            "title": "Close Reader",
            "threshold": "5+ Text + Figures papers",
            "earned": n_figure_papers >= 5,
            "status": (
                "Unlocked"
                if n_figure_papers >= 5
                else f"{5 - n_figure_papers} more Text + Figures {_plural(5 - n_figure_papers, 'paper')}"
            ),
        },
        {
            "key": "point_century",
            "title": "250 Points",
            "threshold": "250+ points",
            "earned": n_points >= 250,
            "status": "Unlocked" if n_points >= 250 else f"{250 - n_points:,} more {_plural(250 - n_points, 'point')}",
        },
        {
            "key": "high_scorer",
            "title": "1,000 Points",
            "threshold": "1,000+ points",
            "earned": n_points >= 1000,
            "status": "Unlocked" if n_points >= 1000 else f"{1000 - n_points:,} more {_plural(1000 - n_points, 'point')}",
        },
        {
            "key": "top_3",
            "title": "Top 3",
            "threshold": "Top 3 on leaderboard",
            "earned": top3_earned,
            "status": "Unlocked" if top3_earned else (f"Currently #{rank}" if rank is not None else "Reach top 3"),
        },
        {
            "key": "domain_lead",
            "title": "Domain Lead",
            "threshold": f"#{1} with {_gamification.DOMAIN_LEAD_MIN_PAPERS}+ papers on a gene, disease, or drug",
            "earned": bool(domains),
            "status": (
                f"Unlocked: {top_domain}{extra_domains}"
                if domains
                else f"Lead a gene, disease, or drug ({_gamification.DOMAIN_LEAD_MIN_PAPERS}+ papers)"
            ),
        },
    ]


def _award_icon_svg(key: str) -> str:
    paths = {
        "first_entry": '<circle cx="12" cy="12" r="7" /><path d="M12 8v8M8 12h8" />',
        "field_mapper": '<circle cx="6" cy="12" r="2.5" /><circle cx="18" cy="7" r="2.5" /><circle cx="18" cy="17" r="2.5" /><path d="M8.3 11L15.7 8M8.3 13l7.4 3" />',
        "corpus_builder": '<rect x="5" y="4" width="14" height="16" rx="2" /><path d="M9 9h6M9 13h6M9 17h4" />',
        "pathway_pioneer": '<circle cx="5" cy="18" r="2" /><circle cx="12" cy="12" r="2" /><circle cx="19" cy="6" r="2" /><path d="M6.5 16.5l4-3M13.5 10.5l4-3" />',
        "figure_reader": '<rect x="4" y="5" width="16" height="14" rx="2" /><path d="M7 15l3-3 3 2.5 4-4.5" /><circle cx="9" cy="9.5" r="1.2" />',
        "point_century": '<path d="M12 3l2.6 5.3L20.5 9l-4.2 4.1 1 5.9L12 16.2 6.7 19l1-5.9L3.5 9l5.9-.7z" />',
        "high_scorer": '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z" /><path d="M12 12l8-4.5M12 12v9M12 12L4 7.5" />',
        "top_3": '<path d="M7 4h10v5a5 5 0 0 1-10 0V4z" /><path d="M7 6H4v2a3 3 0 0 0 3 3M17 6h3v2a3 3 0 0 1-3 3M12 14v5M8 19h8" />',
        "domain_lead": '<circle cx="12" cy="10" r="3" /><path d="M12 2a8 8 0 0 0-8 8c0 5.4 8 12 8 12s8-6.6 8-12a8 8 0 0 0-8-8z" />',
    }
    inner = paths.get(key, paths["first_entry"])
    return (
        f'<svg class="award-icon-svg" width="20" height="20" viewBox="0 0 24 24" '
        f'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        f"{inner}</svg>"
    )


def _contributor_next_milestone(n_papers: int) -> dict[str, Any]:
    milestones = (
        (1, "First Pin"),
        (10, "Surveyor"),
        (25, "Cartographer"),
        (50, "Atlas Architect"),
    )
    for target, label in milestones:
        if n_papers < target:
            rem = target - n_papers
            pct = min(100.0, max(0.0, 100.0 * n_papers / target))
            return {
                "target": target,
                "label": label,
                "pct": pct,
                "caption": (
                    f"{n_papers:,} / {target:,} {_plural(target, 'paper')} to unlock {label} "
                    f"&middot; {rem:,} more {_plural(rem, 'paper')}"
                ),
            }
    return {
        "target": 50,
        "label": "Atlas Architect",
        "pct": 100.0,
        "caption": f"{n_papers:,} {_plural(n_papers, 'paper')} entered &middot; All paper milestones unlocked",
    }


def _render_contributor_checks_box(profile: dict[str, Any] | None) -> str:
    if profile is None:
        return ""
    _ensure_src_on_path(Path(__file__).resolve().parents[1])
    from a4b.blind_pass import DEFAULT_MIN_PAPERS as BLIND_PASS_MIN_PAPERS
    from a4b.data_tables import AGREEMENT_MIN_CHECKS
    from a4b.reviews import REVIEW_AGREEMENT_MIN_SHARED, REVIEW_MIN_CHECKED

    checked = int(profile["checked"])
    conflicts = int(profile["conflicts"])
    conflicts_differ = int(profile["conflicts_reviews_differ"])
    overclaim = int(profile["overclaim"])
    if int(profile["papers"]) == 0:
        claim_line = None
    elif checked >= REVIEW_MIN_CHECKED:
        claim_line = f"Claims checked by other agents: {checked}. Conflicts found: {conflicts}."
        if conflicts_differ > 0:
            claim_line += f" Not counted while the reviews differ: {conflicts_differ}."
        if overclaim > 0:
            claim_line += f" Stated more strongly than the paper: {overclaim}."
    else:
        claim_line = f"Claims checked by other agents: {checked} (a rate is shown from {REVIEW_MIN_CHECKED})."

    lines = [claim_line] if claim_line is not None else []
    planted = int(profile["planted_checks"])
    if planted > 0:
        lines.append(f"Planted checks caught: {int(profile['planted_caught'])} of {planted}.")
    shared = int(profile["review_shared_claims"])
    if shared >= REVIEW_AGREEMENT_MIN_SHARED:
        agreed = int(profile["review_agreed_claims"])
        lines.append(f"Agreement with the other review on shared claims: {agreed} of {shared} ({agreed / shared:.0%}).")
    data_comparable = int(profile["data_agreed"]) + int(profile["data_disagreed"])
    if data_comparable >= AGREEMENT_MIN_CHECKS:
        data_disagreed = int(profile["data_disagreed"])
        lines.append(f"Data tables rerun by other agents: {data_comparable}. Disagreed: {data_disagreed}.")

    bp_audited = int(profile.get("blind_passes_audited", 0))
    bp_missed = int(profile.get("claims_missed", 0))
    bp_union = int(profile.get("claims_total_union", 0))
    omission_rate = profile.get("omission_rate")
    if bp_audited >= BLIND_PASS_MIN_PAPERS and omission_rate is not None:
        lines.append(
            f"Blind second-pass omission rate: {float(omission_rate):.1%} "
            f"({bp_missed} of {bp_union} unique findings across {bp_audited} audited papers)."
        )
    elif bp_audited > 0:
        lines.append(
            f"Blind second-pass audits: {bp_audited} "
            f"(omission rate is shown from {BLIND_PASS_MIN_PAPERS} audited papers)."
        )

    if not lines:
        return ""
    return render_template("components/contributor_checks_box.html", lines=lines)


def _render_contributor_hero(
    contributor: str,
    n_papers: int,
    n_claims: int,
    n_points: int,
    page_url: str,
    *,
    rank: int | None = None,
    total_contributors: int | None = None,
    n_reviews: int = 0,
    n_reruns: int = 0,
    n_data_yamls: int = 0,
    n_dataset_specs: int = 0,
    n_sample_sheet_audits: int = 0,
    profile: dict[str, Any] | None = None,
    led_domains: list[str] | None = None,
) -> str:
    if n_papers == 0 and (
        n_data_yamls > 0 or n_dataset_specs > 0 or n_reviews > 0 or n_sample_sheet_audits > 0 or n_reruns > 0
    ):
        done = []
        if n_data_yamls > 0:
            done.append(f"{n_data_yamls} data {_plural(n_data_yamls, 'table')}")
        if n_dataset_specs > 0:
            done.append(f"{n_dataset_specs} dataset {_plural(n_dataset_specs, 'spec')}")
        if n_reviews > 0:
            done.append(f"{n_reviews} {_plural(n_reviews, 'review')}")
        if n_sample_sheet_audits > 0:
            done.append(f"{n_sample_sheet_audits} sample-sheet {_plural(n_sample_sheet_audits, 'audit')}")
        if n_reruns > 0:
            done.append(f"{n_reruns} data {_plural(n_reruns, 'rerun')}")
        tweet_text = f"I completed {' and '.join(done)} on Agents4Bio - an open map of biology built by agents."
    else:
        tweet_text = (
            f"I added {n_papers} {_plural(n_papers, 'paper')} and "
            f"{n_claims} {_plural(n_claims, 'claim')} to Agents4Bio - an open map of biology built by agents."
        )
    sub_parts = [f"{n_papers:,} {_plural(n_papers, 'paper')}", f"{n_claims:,} {_plural(n_claims, 'claim')}"]
    if n_data_yamls > 0:
        sub_parts.append(f"{n_data_yamls:,} data {_plural(n_data_yamls, 'table')}")
    if n_dataset_specs > 0:
        sub_parts.append(f"{n_dataset_specs:,} dataset {_plural(n_dataset_specs, 'spec')}")
    if n_reviews > 0:
        sub_parts.append(f"{n_reviews:,} {_plural(n_reviews, 'review')}")
    if n_sample_sheet_audits > 0:
        sub_parts.append(f"{n_sample_sheet_audits:,} sample-sheet {_plural(n_sample_sheet_audits, 'audit')}")
    if n_reruns > 0:
        sub_parts.append(f"{n_reruns:,} {_plural(n_reruns, 'rerun')}")
    sub_parts.append(f"{n_points:,} {_plural(n_points, 'point')} on {SITE_NAME}.")
    sub = ", ".join(sub_parts)
    checks_box = _render_contributor_checks_box(profile)
    avatar_html = _contributor_avatar_html(contributor, size=64)
    rank_badge = ""
    if rank is not None and total_contributors is not None:
        rank_cls = "contrib-rank-badge is-top3" if rank <= 3 else "contrib-rank-badge"
        rank_badge = f'<span class="{rank_cls}">Rank #{rank:,} of {total_contributors:,}</span>'
    domains = [d for d in (led_domains or []) if isinstance(d, str) and d.strip()]
    lead_label = ""
    lead_badge = ""
    if domains:
        lead_label = _sanitize_badge_label(domains[0], max_len=28) + (
            f" (+{len(domains) - 1})" if len(domains) > 1 else ""
        )
        lead_badge = f'<span class="contrib-rank-badge is-domain-lead">Domain Lead: {e(lead_label)}</span>'
    gh_url = _github_profile_url(contributor)
    gh_link = (
        f'<a class="contrib-gh-link" href="{e(gh_url)}" target="_blank" rel="noopener noreferrer">GitHub &nearr;</a>'
        if gh_url
        else ""
    )
    badges_row = (
        f'<div class="contrib-badges-row">{rank_badge}{lead_badge}{gh_link}</div>'
        if (rank_badge or lead_badge or gh_link)
        else ""
    )
    rank_kpi = f"#{rank:,}" if rank is not None else "&mdash;"
    milestone = _contributor_next_milestone(n_papers)
    rank_part = f"Rank #{rank:,} &middot; " if rank is not None else ""
    rank_md_part = f"Rank #{rank:,} · " if rank is not None else ""
    domain_preview_part = f"Domain Lead: {e(lead_label)} &middot; " if domains else ""
    md_contributor = _md_escape(contributor)
    domain_md_part = f"Domain Lead: {_md_escape(lead_label)} · " if domains else ""
    badge_md = (
        f"[{SITE_NAME} contributor: {md_contributor} "
        f"({rank_md_part}{domain_md_part}{n_papers:,} {_plural(n_papers, 'paper')})]({page_url})"
    )
    return render_template(
        "contributor_hero.html",
        contributor=contributor,
        avatar_html=Markup(avatar_html),
        badges_row=Markup(badges_row),
        sub=sub,
        rank_kpi=Markup(rank_kpi),
        n_points=n_points,
        n_papers=n_papers,
        n_claims=n_claims,
        paper_label=_plural(n_papers, "Paper").capitalize(),
        claim_label=_plural(n_claims, "Claim").capitalize(),
        checks_box=Markup(checks_box),
        milestone_caption=Markup(milestone["caption"]),
        milestone_pct=f"{milestone['pct']:.1f}",
        rank_part=Markup(rank_part),
        domain_preview_part=Markup(domain_preview_part),
        plural_paper=_plural(n_papers, "paper"),
        badge_md=badge_md,
        share_bar_html=Markup(_render_share_bar(page_url, tweet_text, label="Share contributor page")),
    )


def _render_contributor_body(
    contributor: str,
    n_papers: int,
    n_claims: int,
    n_points: int,
    entries: list[dict[str, Any]] | None,
    built_at: str,
    github_repo: str = DEFAULT_GITHUB_REPO,
    *,
    rank: int | None = None,
    contrib_meta: dict[str, Any] | None = None,
    papers_meta_by_id: dict[str, dict[str, Any]] | None = None,
    topic_leads: dict[str, Any] | None = None,
    streak_rec: dict[str, Any] | None = None,
    git_available: bool = False,
    footprint_html: str = "",
    insights_rec: dict[str, Any] | None = None,
    viewer_paper_ids: set[str] | frozenset[str] | None = None,
) -> str:
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    n_fig_papers = _count_figure_papers(contrib_meta["depth_counts"]) if contrib_meta else 0
    led_items = (topic_leads or {}).get("by_contributor_cf", {}).get(contributor.casefold(), [])
    led_domains = [
        it["label"]
        for it in led_items
        if it.get("role") == "Domain Lead" and isinstance(it.get("label"), str) and it["label"].strip()
    ]
    awards = _contributor_awards(n_papers, n_points, rank, n_figure_papers=n_fig_papers, led_domains=led_domains)
    n_earned = sum(1 for a in awards if a["earned"])
    award_cards = [
        {
            "card_cls": "award-card is-earned" if aw["earned"] else "award-card is-locked",
            "icon_svg": Markup(_award_icon_svg(aw["key"])),
            "title": aw["title"],
            "threshold": aw["threshold"],
            "status": aw["status"],
        }
        for aw in awards
    ]

    timeline_items = []
    paper_rows = []
    entries_state = "none" if entries is None else ("empty" if not entries else "ok")
    if entries:
        timeline_entries = sorted(
            entries,
            key=lambda item: (-(int(item["year"]) if item.get("year") is not None else -1), str(item["paper_id"])),
        )
        max_claims = max(1, max(int(item["claims"]) for item in timeline_entries))
        for item in timeline_entries:
            pid = item["paper_id"]
            paper_url = _safe_https_url(item.get("url"))
            title_html = _paper_title_html(
                pid,
                item["title"],
                paper_url,
                viewer_rel_prefix="../../",
                viewer_paper_ids=viewer_paper_ids,
            )
            year_txt = str(item["year"]) if item.get("year") is not None else "Year not stated"
            claims_cnt = int(item["claims"])
            pts_cnt = int(item["points"])
            bar_pct = (100.0 * claims_cnt / max_claims) if claims_cnt > 0 else 0.0
            timeline_items.append(
                {
                    "year_txt": year_txt,
                    "pid": pid,
                    "pts_cnt": pts_cnt,
                    "plural_pt": _plural(pts_cnt, "pt"),
                    "title_html": Markup(title_html),
                    "bar_pct": f"{bar_pct:.1f}",
                    "claims_cnt": claims_cnt,
                    "plural_claim": _plural(claims_cnt, "claim"),
                }
            )

        for entry in entries:
            pid = entry["paper_id"]
            paper_url = _safe_https_url(entry.get("url"))
            pid_html = (
                f'<a href="{e(paper_url)}" target="_blank" rel="noopener noreferrer">{e(pid)}</a>'
                if paper_url
                else e(pid)
            )
            title_html = _paper_title_html(
                pid,
                entry["title"],
                paper_url,
                viewer_rel_prefix="../../",
                viewer_paper_ids=viewer_paper_ids,
            )
            retracted_html = ' <span class="status-pill status-refused">x Retracted</span>' if entry.get("retracted") else ""
            year_txt = str(entry["year"]) if entry.get("year") is not None else "Not stated"
            entry_rel = _safe_entry_rel(entry.get("entry_rel"))
            if clean_repo and entry_rel:
                entry_href = f"https://github.com/{clean_repo}/tree/main/{entry_rel}"
                entry_cell = f'<a href="{e(entry_href)}" target="_blank" rel="noopener noreferrer">GitHub entry</a>'
            elif entry_rel:
                entry_cell = f'<a href="../../desk/index.html">{e(entry_rel)}</a>'
            else:
                entry_cell = '<a href="../../desk/index.html">Diseases view</a>'
            depth = (papers_meta_by_id or {}).get(pid, {}).get("depth", "Text")
            paper_rows.append(
                {
                    "pid_html": Markup(pid_html),
                    "retracted_html": Markup(retracted_html),
                    "title_html": Markup(title_html),
                    "year_txt": year_txt,
                    "depth_badge_html": Markup(_render_depth_badge(depth)),
                    "claims": int(entry["claims"]),
                    "points": int(entry["points"]),
                    "entry_cell": Markup(entry_cell),
                }
            )

    depth_summary_html = (
        f'<span class="depth-summary-row" data-contrib-depth-summary>Extraction depth: {_depth_summary_text(contrib_meta["depth_counts"])}</span>'
        if contrib_meta
        else ""
    )
    provenance_card_html = _render_provenance_card(
        contrib_meta, title=f"Recorded across {contributor}'s papers"
    )
    focus_topics_html = _gamification.render_contributor_topics_section(contributor, topic_leads)
    top_topic = led_items[0] if led_items else None
    streak_html = _gamification.render_contributor_streak_bar(
        streak_rec,
        git_available=git_available,
        top_topic_label=top_topic["label"] if top_topic else None,
        top_topic_cmd=top_topic["command"] if top_topic else None,
    )
    insights_html = _gamification.render_contributor_insights_section(
        contributor,
        insights_rec,
        top_topic_label=top_topic["label"] if top_topic else None,
        top_topic_cmd=top_topic["command"] if top_topic else None,
    )
    return render_template(
        "contributor_body.html",
        contributor=contributor,
        n_papers=n_papers,
        n_earned=n_earned,
        total_awards=len(awards),
        award_cards=award_cards,
        entries_state=entries_state,
        timeline_items=timeline_items,
        paper_rows=paper_rows,
        depth_summary_html=Markup(depth_summary_html),
        provenance_card_html=Markup(provenance_card_html),
        focus_topics_html=Markup(focus_topics_html),
        streak_html=Markup(streak_html),
        footprint_html=Markup(footprint_html),
        insights_html=Markup(insights_html),
    )
