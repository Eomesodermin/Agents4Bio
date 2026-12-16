"""Missions & Quests page (`/quests/`) builders."""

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
_sd = _load_sibling("site_data")

DEFAULT_GITHUB_REPO = _sc.DEFAULT_GITHUB_REPO
LEADERBOARD_EXCLUDED_CONTRIBUTORS = _sc.LEADERBOARD_EXCLUDED_CONTRIBUTORS
_contributor_link_html = _sc._contributor_link_html
_ensure_src_on_path = _sc._ensure_src_on_path
_github_repo_slug = _sc._github_repo_slug
_plural = _sc._plural
_safe_entry_rel = _sc._safe_entry_rel
_safe_https_url = _sc._safe_https_url
_validate_quests_doc = _sd._validate_quests_doc
e = _sc.e
render_template = _sc.render_template


def _resolve_quests_doc(
    export: dict[str, Any],
    repo_root: Path,
    *,
    quests_path: str | Path | None = None,
    papers_root: str | Path | None = None,
) -> dict[str, Any]:
    if quests_path is None and export.get("quests") is not None:
        return export["quests"]
    _ensure_src_on_path(repo_root)
    from a4b.quests import QUESTS_FILE, load_quests, summarize_quests

    quest_list = load_quests(quests_path or QUESTS_FILE)
    papers_by_id: dict[str, dict[str, Any]] = {}
    for p in export.get("papers") or ():
        pid = p.get("paper_id")
        if pid:
            papers_by_id[pid] = {
                "paper_id": pid,
                "title": p.get("title"),
                "url": p.get("url"),
                "entry_rel": p.get("entry_rel"),
                "contributor": p.get("contributor"),
            }
    if export.get("contributors") is not None:
        for prof in export["contributors"].get("contributors") or ():
            cname = prof.get("contributor")
            for entry in prof.get("entries") or ():
                pid = entry.get("paper_id")
                if not pid:
                    continue
                if pid not in papers_by_id:
                    papers_by_id[pid] = {
                        "paper_id": pid,
                        "title": entry.get("title"),
                        "url": _safe_https_url(entry.get("url")),
                        "entry_rel": _safe_entry_rel(entry.get("entry_rel")),
                        "contributor": cname,
                    }
                elif papers_by_id[pid]["contributor"] is None and cname:
                    papers_by_id[pid]["contributor"] = cname
    doc = summarize_quests(
        quest_list,
        papers_by_id=papers_by_id,
        reviews_by_paper=export.get("paper_reviews"),
        excluded_contributors=LEADERBOARD_EXCLUDED_CONTRIBUTORS,
        papers_root=papers_root,
    )
    return _validate_quests_doc(doc, repo_root, "quests (fallback)")


def _render_quests_hero(
    quests_doc: dict[str, Any],
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> str:
    clean_repo = _github_repo_slug(github_repo)
    issue_url = f"https://github.com/{clean_repo}/issues/new?template=propose-quest.yml" if clean_repo else ""
    return render_template("quests_hero.html", issue_url=issue_url)


def _render_quest_contributor_wall(
    entries: list[dict[str, Any]],
    *,
    heading: str,
    empty_label: str,
    contributor_slugs: dict[str, str] | None,
    wall_attr: str,
    excluded_note: str = "",
) -> str:
    chips = []
    for row in entries:
        handle = row["contributor"]
        p_cnt = int(row["papers"])
        r_cnt = int(row["reviews"])
        parts: list[str] = []
        if p_cnt > 0:
            parts.append(f"{p_cnt:,} {_plural(p_cnt, 'paper')}")
        if r_cnt > 0:
            parts.append(f"{r_cnt:,} {_plural(r_cnt, 'review')}")
        detail = ", ".join(parts)
        link = _contributor_link_html(handle, contributor_slugs, prefix="../")
        chips.append({"link": Markup(link), "detail": detail})
    return render_template(
        "components/quest_wall.html",
        heading=heading,
        empty_label=empty_label,
        wall_attr=Markup(wall_attr),
        excluded_note=excluded_note,
        chips=chips,
    )


def _render_quest_card(
    quest: dict[str, Any],
    *,
    contributor_slugs: dict[str, str] | None = None,
    viewer_paper_ids: set[str] | None = None,
) -> str:
    slug = quest["slug"]
    status = quest["status"]
    done = int(quest["completed"])
    total = int(quest["total"])
    pct = float(quest["pct"])
    if status == "completed":
        pill_cls, pill_txt = "status-pill status-passed", "Completed"
    elif status == "archived":
        pill_cls, pill_txt = "status-pill status-refused", "Archived"
    elif done >= total and total > 0:
        pill_cls, pill_txt = "status-pill status-pending", "Goal reached"
    else:
        pill_cls, pill_txt = "status-pill status-pending", "Active"

    target_rows = []
    for tgt in quest["targets"]:
        pmcid = tgt["pmcid"]
        safe_ext = _safe_https_url(tgt.get("url")) or f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
        if viewer_paper_ids and pmcid in viewer_paper_ids:
            paper_link = f'<a href="../paper/index.html?id={e(pmcid)}">{e(pmcid)}</a>'
        else:
            paper_link = f'<a href="{e(safe_ext)}" target="_blank" rel="noopener noreferrer">{e(pmcid)}</a>'

        if tgt["status"] == "entered":
            t_status = '<span class="status-pill status-passed">Entered</span>'
            t_title = e(tgt.get("title") or "untitled paper")
            contrib_html = _contributor_link_html(
                tgt.get("contributor"),
                contributor_slugs,
                prefix="../",
                missing_label="Not recorded",
            )
            revs = tgt.get("reviewers") or []
            if revs:
                rev_links = ", ".join(
                    _contributor_link_html(r, contributor_slugs, prefix="../") for r in revs
                )
                contrib_cell = f'{contrib_html} <span class="muted">(reviewed by {rev_links})</span>'
            else:
                contrib_cell = contrib_html
        else:
            t_status = '<span class="status-pill status-pending">Open</span>'
            t_title = '<span class="muted">Open target &mdash; ready to curate</span>'
            contrib_cell = '<span class="muted">&mdash;</span>'

        target_rows.append(
            {
                "paper_link": Markup(paper_link),
                "t_title": Markup(t_title),
                "t_status": Markup(t_status),
                "contrib_cell": Markup(contrib_cell),
            }
        )

    excl_cf = frozenset(h.casefold() for h in LEADERBOARD_EXCLUDED_CONTRIBUTORS)
    raw_wall = quest.get("completed_by") or []
    wall_entries = [row for row in raw_wall if row["contributor"].casefold() not in excl_cf]
    target_handles = {
        t["contributor"].casefold()
        for t in quest.get("targets") or []
        if isinstance(t.get("contributor"), str) and t["contributor"].strip()
    } | {
        r.casefold()
        for t in quest.get("targets") or []
        for r in (t.get("reviewers") or [])
        if isinstance(r, str) and r.strip()
    }
    has_excluded_maintainer = len(wall_entries) < len(raw_wall) or bool(target_handles & excl_cf)
    excluded_note = "Project maintainer entries are omitted from this wall." if has_excluded_maintainer else ""

    if status == "completed":
        wall_html = _render_quest_contributor_wall(
            wall_entries,
            heading="Completed by",
            empty_label=(
                "No community contributor entries on this wall."
                if has_excluded_maintainer
                else "No contributor records matched these target papers."
            ),
            contributor_slugs=contributor_slugs,
            wall_attr="data-completed-by",
            excluded_note=excluded_note,
        )
    else:
        wall_html = _render_quest_contributor_wall(
            wall_entries,
            heading="Contributors so far",
            empty_label="No target papers entered yet.",
            contributor_slugs=contributor_slugs,
            wall_attr="data-quest-contributors",
            excluded_note=excluded_note,
        )

    aria_txt = f"{quest['title']}: {done} of {total} target papers entered"
    return render_template(
        "components/quest_card.html",
        slug=slug,
        status=status,
        title=quest["title"],
        summary=quest["summary"],
        proposer=quest["proposer"],
        pill_cls=pill_cls,
        pill_txt=pill_txt,
        done=done,
        total=total,
        plural_paper=_plural(total, "paper"),
        pct_txt=f"{pct:.0f}",
        pct_bar=f"{pct:.1f}",
        aria_txt=aria_txt,
        show_cli=(status == "active" and done < total),
        target_rows=target_rows,
        wall_html=Markup(wall_html),
    )


def _render_quests_body(
    quests_doc: dict[str, Any],
    *,
    contributor_slugs: dict[str, str] | None = None,
    viewer_paper_ids: set[str] | None = None,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> str:
    quests_list = quests_doc.get("quests") or []
    active = [q for q in quests_list if q["status"] == "active"]
    completed = [q for q in quests_list if q["status"] == "completed"]
    archived = [q for q in quests_list if q["status"] == "archived"]
    total_entered = sum(int(q["entered_count"]) for q in quests_list)
    total_targets = sum(len(q["targets"]) for q in quests_list)

    active_cards = (
        "\n".join(
            _render_quest_card(q, contributor_slugs=contributor_slugs, viewer_paper_ids=viewer_paper_ids)
            for q in active
        )
        if active
        else '<p class="muted">No active quests right now. Propose a new finite quest via GitHub issues.</p>'
    )
    completed_cards = (
        "\n".join(
            _render_quest_card(q, contributor_slugs=contributor_slugs, viewer_paper_ids=viewer_paper_ids)
            for q in completed
        )
        if completed
        else '<p class="muted">No completed quests yet.</p>'
    )
    archived_cards = (
        "\n".join(
            _render_quest_card(q, contributor_slugs=contributor_slugs, viewer_paper_ids=viewer_paper_ids)
            for q in archived
        )
        if archived
        else ""
    )
    return render_template(
        "quests_body.html",
        n_active=len(active),
        plural_active=_plural(len(active), "quest"),
        n_completed=len(completed),
        plural_completed=_plural(len(completed), "quest"),
        n_archived=len(archived),
        total_entered=total_entered,
        total_targets=total_targets,
        active_cards=Markup(active_cards),
        completed_cards=Markup(completed_cards),
        archived_cards=Markup(archived_cards),
    )
