"""Live activity page (`/live/`) builders and cumulative corpus timeline."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
from pathlib import Path
import re
import subprocess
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
DEFAULT_SITE_URL = _sc.DEFAULT_SITE_URL
GITHUB_REPO_RE = _sc.GITHUB_REPO_RE
_contributor_link_html = _sc._contributor_link_html
_depth_summary_text = _sc._depth_summary_text
_load_json_strict = _sd._load_json_strict
_paper_title_html = _sc._paper_title_html
_plural = _sc._plural
_public_site_url = _sc._public_site_url
_render_depth_badge = _sc._render_depth_badge
_render_feed_bar = _sc._render_feed_bar
_render_provenance_card = _sc._render_provenance_card
_render_staged_milestone_card = _sc._render_staged_milestone_card
_safe_entry_rel = _sc._safe_entry_rel
_safe_https_url = _sc._safe_https_url
e = _sc.e
render_template = _sc.render_template


def _load_in_progress_doc(path: Path) -> dict[str, Any]:
    """Load and validate an ``in_progress.json`` summary written by ``scripts/count_in_progress_prs.py``."""
    doc = _load_json_strict(path)
    if not isinstance(doc, dict):
        raise ValueError(f"{path.name} must be a JSON object")

    status = doc.get("status", "ok")
    if status not in ("ok", "unavailable"):
        raise ValueError(f"{path.name} status must be 'ok' or 'unavailable', got {status!r}")

    drafts: int | None = None
    open_prs: int | None = None
    if status == "ok":
        raw_drafts = doc.get("in_progress_drafts")
        if not isinstance(raw_drafts, int) or isinstance(raw_drafts, bool) or raw_drafts < 0:
            raise ValueError(f"{path.name} in_progress_drafts must be a non-negative integer")
        drafts = raw_drafts
        raw_open = doc.get("open_prs")
        if raw_open is not None:
            if not isinstance(raw_open, int) or isinstance(raw_open, bool) or raw_open < 0:
                raise ValueError(f"{path.name} open_prs must be a non-negative integer or null")
            open_prs = raw_open

    checked_label = ""
    raw_checked = doc.get("checked_at")
    if raw_checked is not None:
        if not isinstance(raw_checked, str) or not raw_checked.strip():
            raise ValueError(f"{path.name} checked_at must be a non-empty string when provided")
        text = raw_checked.strip()
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso_text)
        except ValueError:
            checked_label = text
        else:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            checked_label = dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    return {
        "status": status,
        "in_progress_drafts": drafts,
        "open_prs": open_prs,
        "checked_label": checked_label,
    }


def _collect_cumulative_timeline(
    export: dict[str, Any],
    papers_root: Path | None,
    *,
    skip_git_history: bool = False,
) -> dict[str, Any]:
    """Compute cumulative papers & claims over time using one batched `git log` call (with deterministic fallback)."""
    papers = list(export.get("papers", []))
    if not papers:
        return {"points": [], "history_mode": "empty", "note": "No papers entered yet."}

    git_dates_by_rel: dict[str, str] = {}
    is_shallow = False
    git_available = False

    if not skip_git_history and papers_root is not None and papers_root.is_dir() and not papers_root.is_symlink():
        try:
            rev = subprocess.run(
                ["git", "-C", str(papers_root), "rev-parse", "--show-toplevel", "--is-shallow-repository"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            rev = None

        if rev is not None and rev.returncode == 0:
            rev_lines = [ln.strip() for ln in rev.stdout.splitlines() if ln.strip()]
            if len(rev_lines) >= 2:
                toplevel = Path(rev_lines[0]).resolve()
                is_shallow = rev_lines[1].lower() == "true"
                resolved_pr = papers_root.resolve()
                if not is_shallow and resolved_pr.is_relative_to(toplevel):
                    rel_pr = resolved_pr.relative_to(toplevel).as_posix()
                    pathspec = "." if rel_pr in ("", ".") else rel_pr
                    try:
                        log_res = subprocess.run(
                            [
                                "git",
                                "-C",
                                str(toplevel),
                                "log",
                                "--diff-filter=A",
                                "--format=%cs",
                                "--name-only",
                                "--",
                                pathspec,
                            ],
                            capture_output=True,
                            text=True,
                            timeout=10,
                            check=False,
                        )
                    except (OSError, subprocess.SubprocessError):
                        log_res = None

                    if log_res is not None and log_res.returncode == 0:
                        git_available = True
                        date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
                        current_date: str | None = None
                        prefix = "" if pathspec == "." else f"{pathspec}/"
                        for raw_line in log_res.stdout.splitlines():
                            line = raw_line.strip()
                            if not line:
                                continue
                            if date_re.fullmatch(line):
                                current_date = line
                                continue
                            if current_date is None:
                                continue
                            if prefix and line.startswith(prefix):
                                sub = line[len(prefix):]
                            elif not prefix:
                                sub = line
                            else:
                                continue
                            parts = sub.split("/")
                            if len(parts) >= 3:
                                erel = f"papers/{parts[0]}/{parts[1]}"
                            elif len(parts) >= 2:
                                erel = f"papers/{parts[0]}"
                            else:
                                continue
                            prev = git_dates_by_rel.get(erel)
                            if prev is None or current_date < prev:
                                git_dates_by_rel[erel] = current_date

    matched_papers: list[tuple[str, int]] = []
    unmatched_papers: list[int] = []
    if git_available and git_dates_by_rel:
        for p in papers:
            erel = _safe_entry_rel(p.get("entry_rel"))
            cl_cnt = int(p["claims_in_paper"])
            if erel and erel in git_dates_by_rel:
                matched_papers.append((git_dates_by_rel[erel], cl_cnt))
            else:
                unmatched_papers.append(cl_cnt)

    if matched_papers:
        buckets: dict[str, list[int]] = {}
        for dt, cl_cnt in matched_papers:
            buckets.setdefault(dt, [0, 0])
            buckets[dt][0] += 1
            buckets[dt][1] += cl_cnt
        latest_git_date = max(buckets)
        if unmatched_papers:
            buckets[latest_git_date][0] += len(unmatched_papers)
            buckets[latest_git_date][1] += sum(unmatched_papers)
            note = (
                f"Dates come from the first git commit adding {len(matched_papers):,} of {len(papers):,} papers "
                f"({len(unmatched_papers):,} untracked {_plural(len(unmatched_papers), 'paper')} placed at {latest_git_date})."
            )
        else:
            note = "Dates come from the first git commit adding each validated paper folder."
        points = []
        cum_p = 0
        cum_c = 0
        for dt in sorted(buckets):
            cum_p += buckets[dt][0]
            cum_c += buckets[dt][1]
            points.append({"label": dt, "cum_papers": cum_p, "cum_claims": cum_c})
        return {
            "points": points,
            "history_mode": "git",
            "matched_count": len(matched_papers),
            "unmatched_count": len(unmatched_papers),
            "note": note,
        }

    # Deterministic fallback when git history is unavailable, shallow, or papers are untracked
    dated_fallback = [(p.get("year"), int(p["claims_in_paper"])) for p in papers if p.get("year") is not None]
    if dated_fallback:
        year_buckets: dict[int, list[int]] = {}
        undated_p = 0
        undated_c = 0
        for p in papers:
            yr = p.get("year")
            cl = int(p["claims_in_paper"])
            if isinstance(yr, int):
                year_buckets.setdefault(yr, [0, 0])
                year_buckets[yr][0] += 1
                year_buckets[yr][1] += cl
            else:
                undated_p += 1
                undated_c += cl
        points = []
        cum_p = 0
        cum_c = 0
        for yr in sorted(year_buckets):
            cum_p += year_buckets[yr][0]
            cum_c += year_buckets[yr][1]
            points.append({"label": str(yr), "cum_papers": cum_p, "cum_claims": cum_c})
        if undated_p > 0:
            cum_p += undated_p
            cum_c += undated_c
            points.append({"label": "Undated", "cum_papers": cum_p, "cum_claims": cum_c})
        reason = (
            "Git commit history is shallow; showing cumulative totals by publication year."
            if is_shallow
            else "Git commit history unavailable in this build; showing cumulative totals by publication year."
        )
        return {"points": points, "history_mode": "year_fallback", "note": reason}

    total_p = len(papers)
    total_c = sum(int(p["claims_in_paper"]) for p in papers)
    return {
        "points": [{"label": "Current", "cum_papers": total_p, "cum_claims": total_c}],
        "history_mode": "single_bucket",
        "note": "Git commit history unavailable in this build; showing current totals.",
    }


def _render_cumulative_timeline_card(timeline: dict[str, Any]) -> str:
    """Render inline `<svg>` chart of cumulative papers & claims over time."""
    points = timeline.get("points") or []
    note = str(timeline.get("note") or "")
    if not points:
        return render_template(
            "components/timeline_card_empty.html",
            note=note or "No papers entered yet.",
        )

    w, h = 760.0, 250.0
    left, right, top, bottom = 52.0, 56.0, 20.0, 38.0
    plot_w = w - left - right
    plot_h = h - top - bottom

    max_p = max(1, max(int(pt["cum_papers"]) for pt in points))
    max_c = max(1, max(int(pt["cum_claims"]) for pt in points))

    plot_pts = points
    if len(points) == 1:
        plot_pts = [
            {"label": "Start", "cum_papers": 0, "cum_claims": 0},
            points[0],
        ]

    n_pts = len(plot_pts)
    p_coords: list[tuple[float, float]] = []
    c_coords: list[tuple[float, float]] = []
    for idx, pt in enumerate(plot_pts):
        x = left + (plot_w * idx / max(1, n_pts - 1))
        yp = top + plot_h - (plot_h * int(pt["cum_papers"]) / max_p)
        yc = top + plot_h - (plot_h * int(pt["cum_claims"]) / max_c)
        p_coords.append((x, yp))
        c_coords.append((x, yc))

    p_line = " ".join(f"{x:.1f},{y:.1f}" for x, y in p_coords)
    c_line = " ".join(f"{x:.1f},{y:.1f}" for x, y in c_coords)
    area_pts = f"{p_coords[0][0]:.1f},{top + plot_h:.1f} {p_line} {p_coords[-1][0]:.1f},{top + plot_h:.1f}"

    grid_svg = []
    for frac in (0.0, 0.5, 1.0):
        gy = top + plot_h - plot_h * frac
        p_val = int(round(max_p * frac))
        c_val = int(round(max_c * frac))
        grid_svg.append(
            f'<line class="timeline-grid-line" x1="{left:.1f}" y1="{gy:.1f}" x2="{w - right:.1f}" y2="{gy:.1f}" />'
        )
        grid_svg.append(
            f'<text class="timeline-axis-label" font-size="11" x="{left - 8:.1f}" y="{gy + 4:.1f}" text-anchor="end">{p_val:,}</text>'
        )
        grid_svg.append(
            f'<text class="timeline-axis-label" font-size="11" x="{w - right + 8:.1f}" y="{gy + 4:.1f}" text-anchor="start">{c_val:,}</text>'
        )

    tick_indices = [0]
    if n_pts >= 3:
        tick_indices.append(n_pts // 2)
    if n_pts >= 2:
        tick_indices.append(n_pts - 1)
    x_ticks_svg = []
    for idx in sorted(set(tick_indices)):
        tx = p_coords[idx][0]
        anchor = "start" if idx == 0 else ("end" if idx == n_pts - 1 else "middle")
        x_ticks_svg.append(
            f'<text class="timeline-axis-label" font-size="11" x="{tx:.1f}" y="{h - 12:.1f}" text-anchor="{anchor}">{e(str(plot_pts[idx]["label"]))}</text>'
        )

    dots_svg = []
    for (px, py), (cx_pt, cy_pt), pt in zip(p_coords, c_coords, plot_pts):
        dots_svg.append(
            f'<circle class="timeline-dot-papers" cx="{px:.1f}" cy="{py:.1f}" r="3.6"><title>{e(str(pt["label"]))}: {int(pt["cum_papers"]):,} papers</title></circle>'
        )
        dots_svg.append(
            f'<circle class="timeline-dot-claims" cx="{cx_pt:.1f}" cy="{cy_pt:.1f}" r="3.3"><title>{e(str(pt["label"]))}: {int(pt["cum_claims"]):,} claims</title></circle>'
        )

    latest = points[-1]
    return render_template(
        "components/timeline_card.html",
        history_mode=str(timeline.get("history_mode", "")),
        cum_papers=int(latest["cum_papers"]),
        cum_claims=int(latest["cum_claims"]),
        w=int(w),
        h=int(h),
        grid_svg=Markup("".join(grid_svg)),
        left=f"{left:.1f}",
        axis_y=f"{top + plot_h:.1f}",
        axis_x2=f"{w - right:.1f}",
        area_pts=area_pts,
        p_line=p_line,
        c_line=c_line,
        dots_svg=Markup("".join(dots_svg)),
        x_ticks_svg=Markup("".join(x_ticks_svg)),
        right_label_x=f"{w - right:.1f}",
        note=note,
    )


def _render_live_hero(
    export: dict[str, Any],
    built_at: str = "",
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    in_progress: dict[str, Any] | None = None,
) -> str:
    c = export["counts"]
    n_p = int(c["papers_in_export"])
    n_c = int(c["claims_in_exported_papers"])
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    open_label = "Open PRs" if clean_repo else "Open PRs (live check)"
    in_progress_text = "&mdash;"
    if isinstance(in_progress, dict) and in_progress.get("status") != "unavailable":
        count = in_progress.get("in_progress_drafts")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            in_progress_text = f"{count:,}"
    return render_template(
        "live_hero.html",
        open_label=open_label,
        n_p=n_p,
        n_c=n_c,
        in_progress_text=Markup(in_progress_text),
    )


def _render_live_body(
    export: dict[str, Any],
    built_at: str,
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    contributor_slugs: dict[str, str] | None = None,
    papers_meta: dict[str, Any] | None = None,
    timeline: dict[str, Any] | None = None,
    viewer_paper_ids: set[str] | frozenset[str] | None = None,
    site_url: str = DEFAULT_SITE_URL,
) -> str:
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    initial_notice = (
        "Checking open pull requests..."
        if clean_repo
        else "Public GitHub repository not configured yet; live open pull requests cannot be checked."
    )
    n_p = int(export["counts"]["papers_in_export"])
    by_paper = papers_meta.get("by_paper", {}) if papers_meta else {}
    overall_meta = papers_meta.get("overall") if papers_meta else None
    depth_summary_html = (
        f"{_depth_summary_text(overall_meta['depth_counts'])} &middot; "
        if overall_meta and export["papers"]
        else ""
    )

    papers = sorted(
        export["papers"],
        key=lambda p: (-(int(p["year"]) if p.get("year") is not None else -1), -int(p["claims_in_paper"]), str(p["paper_id"])),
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
        contrib_html = _contributor_link_html(
            p.get("contributor"),
            contributor_slugs,
            prefix="../",
            missing_label="Not recorded",
        )
        depth = by_paper.get(pid, {}).get("depth", "Text")
        rows.append(
            {
                "pid_html": Markup(pid_html),
                "title_html": Markup(title_html),
                "depth_badge_html": Markup(_render_depth_badge(depth)),
                "claims_in_paper": int(p["claims_in_paper"]),
                "contrib_html": Markup(contrib_html),
            }
        )

    timeline_html = _render_cumulative_timeline_card(timeline) if timeline is not None else ""
    live_feed_bar_html = _render_feed_bar(
        "../feeds/all.xml",
        f"{_public_site_url(site_url)}/feeds/all.xml",
        label="Atom feed",
    )
    return render_template(
        "live_body.html",
        live_feed_bar_html=Markup(live_feed_bar_html),
        clean_repo=clean_repo,
        initial_notice=initial_notice,
        milestone_card_html=Markup(_render_staged_milestone_card(n_p)),
        timeline_html=Markup(timeline_html),
        provenance_card_html=Markup(_render_provenance_card(overall_meta)),
        n_papers=len(papers),
        depth_summary_html=Markup(depth_summary_html),
        rows=rows,
    )
