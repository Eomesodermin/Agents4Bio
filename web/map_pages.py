"""Claims map page (`/map/`) builders and focal SVG / link ledger helpers."""

from __future__ import annotations

import hashlib
import importlib.util
import math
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

DEFAULT_GITHUB_REPO = _sc.DEFAULT_GITHUB_REPO
DEFAULT_SITE_URL = _sc.DEFAULT_SITE_URL
MAP_OBSERVED_EDGE_CAP = _sc.MAP_OBSERVED_EDGE_CAP
MAP_PREVIEW_CLAIMS_PER_PAPER = _sc.MAP_PREVIEW_CLAIMS_PER_PAPER
MAP_PREVIEW_DATASETS_PER_PAPER = _sc.MAP_PREVIEW_DATASETS_PER_PAPER
MAP_PREVIEW_LINK_CAP = _sc.MAP_PREVIEW_LINK_CAP
MAP_PREVIEW_PAPERS_PER_LINK = _sc.MAP_PREVIEW_PAPERS_PER_LINK
MAP_SEARCH_INDEX_CAP = _sc.MAP_SEARCH_INDEX_CAP
_ensure_src_on_path = _sc._ensure_src_on_path
_format_context_summary = _sc._format_context_summary
_is_valid_api_node_id = _sc._is_valid_api_node_id
_link_variant_note = _sc._link_variant_note
_multi_paper_clause = _sc._multi_paper_clause
_node_modality_suffix = _sc._node_modality_suffix
_plural = _sc._plural
_public_site_url = _sc._public_site_url
_render_excluded_entries_notice = _sc._render_excluded_entries_notice
_render_map_download_card = _sc._render_map_download_card
_render_observed_disease_section = _sc._render_observed_disease_section
_render_what_you_can_ask_section = _sc._render_what_you_can_ask_section
_shared_claim_direction_text = _sc._shared_claim_direction_text
_shorten = _sc._shorten
e = _sc.e
render_template = _sc.render_template


def _is_observational_link(lk: dict[str, Any]) -> bool:
    return not bool(lk["directed"])


_PRIORITY_MAP_STAT_KEYS = (
    ("pearson_r", "r"),
    ("spearman_r", "rho"),
    ("r", "r"),
    ("rho", "rho"),
    ("r_squared", "R2"),
    ("fold_change", "FC"),
    ("log2_fold_change", "log2FC"),
    ("log2fc", "log2FC"),
    ("effect", "effect"),
    ("effect_size", "effect"),
    ("beta", "beta"),
    ("odds_ratio", "OR"),
    ("hazard_ratio", "HR"),
    ("auc", "AUC"),
    ("c_index", "C-index"),
    ("p_value", "p"),
    ("p_adjust", "adj. p"),
    ("adjusted_p_value", "adj. p"),
    ("p_value_adjusted", "adj. p"),
    ("fdr", "FDR"),
    ("q_value", "q"),
)
_SKIP_FALLBACK_STAT_KEYS = frozenset({"read_from_figure", "approximate"})


def _claim_direction_text(cl: dict[str, Any], *, directed: bool) -> str:
    return _shared_claim_direction_text(cl.get("direction"), cl.get("direction_label"), directed=directed)


def _can_render_claim_quote(paper: dict[str, Any], cl: dict[str, Any]) -> bool:
    """Fail-closed check: only render verbatim quotes on verified `open_access_reuse` claims without `quote_withheld`."""
    from a4b.site import can_render_claim_quote

    return can_render_claim_quote(paper, cl)


def _fmt_stat_scalar(val: Any) -> str | None:
    if isinstance(val, bool):
        return "yes" if val else "no"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        return f"{val:.4g}"
    if isinstance(val, str):
        s = " ".join(val.split()).strip()
        return s or None
    return None


def _fmt_stat_entry(label: str, val: Any) -> str | None:
    if isinstance(val, dict):
        if "value" in val and "relation" in val:
            num = _fmt_stat_scalar(val.get("value"))
            if num is None:
                return None
            op = {"below": "<", "above": ">", "equal": "="}.get(str(val.get("relation") or "equal"), "=")
            return f"{label} {op} {num}"
        if "low" in val and "high" in val:
            lo = _fmt_stat_scalar(val.get("low"))
            hi = _fmt_stat_scalar(val.get("high"))
            if lo is None or hi is None:
                return None
            lvl = _fmt_stat_scalar(val.get("level"))
            prefix = f"{lvl}% CI" if lvl else "CI"
            return f"{prefix} [{lo}, {hi}]"
        return None
    s = _fmt_stat_scalar(val)
    return f"{label} = {s}" if s is not None else None


def _format_reported_stats_summary(stats: Any, *, limit: int = 4) -> str:
    if not isinstance(stats, dict) or not stats:
        return ""
    items: list[str] = []
    seen: set[str] = set()
    for key, label in _PRIORITY_MAP_STAT_KEYS:
        if key in stats and stats[key] not in (None, ""):
            formatted = _fmt_stat_entry(label, stats[key])
            if formatted:
                items.append(formatted)
                seen.add(key)
        if len(items) >= limit:
            break
    if len(items) < limit and "ci" in stats and "ci" not in seen:
        formatted = _fmt_stat_entry("CI", stats["ci"])
        if formatted:
            items.append(formatted)
            seen.add("ci")
    if len(items) < limit:
        for key in sorted(stats):
            if key in seen or key in _SKIP_FALLBACK_STAT_KEYS:
                continue
            val = stats[key]
            if val in (None, ""):
                continue
            formatted = _fmt_stat_entry(str(key).replace("_", " "), val)
            if formatted:
                items.append(formatted)
            if len(items) >= limit:
                break
    return " \u00b7 ".join(items)


def _render_claim_evidence_details(paper: dict[str, Any], cl: dict[str, Any]) -> str:
    show_quote = _can_render_claim_quote(paper, cl)
    stats_txt = _format_reported_stats_summary(cl.get("reported_stats"))
    if not show_quote and not stats_txt:
        return ""
    loc = cl.get("locator")
    loc_parts: list[str] = []
    if isinstance(loc, dict):
        for field in ("section", "figure_or_table"):
            raw = loc.get(field)
            if isinstance(raw, str) and raw.strip():
                loc_parts.append(" ".join(raw.split()).strip())
    loc_txt = " \u00b7 ".join(loc_parts)
    body_parts: list[str] = []
    if show_quote:
        q_txt = " ".join(str(cl["quote"]).split()).strip()
        body_parts.append(f'<blockquote class="claim-evidence-quote">&ldquo;{e(q_txt)}&rdquo;</blockquote>')
    meta_bits = [b for b in (loc_txt, stats_txt) if b]
    if meta_bits:
        body_parts.append(f'<div class="claim-evidence-meta muted">{e(" · ".join(meta_bits))}</div>')
    return (
        '<details class="claim-evidence-details">'
        "<summary>Evidence</summary>"
        f'<div class="claim-evidence-body">{"".join(body_parts)}</div>'
        "</details>"
    )


def _map_link_sort_key(lk: dict[str, Any], nodes_by_id: dict[str, dict[str, Any]]) -> tuple[Any, ...]:
    src = nodes_by_id[lk["source"]]
    tgt = nodes_by_id[lk["target"]]
    n_papers = int(lk["n_papers"])
    n_claims = int(lk["n_claims"])
    max_end_papers = max(int(src["n_papers"]), int(tgt["n_papers"]))
    sum_end_claims = int(src["n_claims"]) + int(tgt["n_claims"])
    return (
        0 if n_papers >= 2 else 1,
        0 if lk["status"] == "edge" else 1,
        -n_papers,
        -n_claims,
        -max_end_papers,
        -sum_end_claims,
        src["label"].lower(),
        tgt["label"].lower(),
        str(lk["key"]),
    )


def _select_map_preview_links(
    links: list[dict[str, Any]],
    nodes_by_id: dict[str, dict[str, Any]],
    cap: int = MAP_PREVIEW_LINK_CAP,
) -> tuple[list[dict[str, Any]], bool]:
    """Sort multi-paper links first and cap rendered links to `cap` for fast map previews."""
    ordered = sorted(links, key=lambda lk: _map_link_sort_key(lk, nodes_by_id))
    return ordered[:cap], len(ordered) > cap


def _select_focal_nodes(
    links: list[dict[str, Any]],
    nodes_by_id: dict[str, dict[str, Any]],
    limit: int = 18,
    max_papers: int = 6,
) -> list[str]:
    """Pick connected nodes from several papers: each top paper (by link count) adds its strongest link and grows a
    little, at most about a third of the nodes per paper when three or more papers are present. Every chosen node
    shares a link with another chosen node."""
    if not links:
        return []
    ordered = sorted(links, key=lambda lk: _map_link_sort_key(lk, nodes_by_id))
    by_paper: dict[str, list[dict[str, Any]]] = {}
    for lk in ordered:
        for p in lk["papers"]:
            by_paper.setdefault(p["paper_id"], []).append(lk)
    top = sorted(by_paper, key=lambda pid: (-len(by_paper[pid]), pid))[:max_papers]
    cap = max(math.ceil(limit / 3), math.ceil(limit / len(top))) if top else limit

    selected: list[str] = []
    chosen: set[str] = set()
    added_by: dict[str, int] = {pid: 0 for pid in top}

    def add(nid: str, pid: str) -> None:
        chosen.add(nid)
        selected.append(nid)
        added_by[pid] += 1

    for pid in top:
        if len(selected) >= limit:
            break
        for lk in by_paper[pid]:
            fresh = [n for n in (lk["source"], lk["target"]) if n not in chosen]
            if fresh and added_by[pid] + len(fresh) <= cap and len(selected) + len(fresh) <= limit:
                for n in fresh:
                    add(n, pid)
                break

    def weight(lk: dict[str, Any]) -> int:
        return 2 if lk["status"] == "edge" else 1

    grew = True
    while grew and len(selected) < limit:
        grew = False
        for pid in top:
            if len(selected) >= limit:
                break
            if added_by[pid] >= cap:
                continue
            scores: dict[str, int] = {}
            for lk in by_paper[pid]:
                for here, there in ((lk["source"], lk["target"]), (lk["target"], lk["source"])):
                    if here in chosen and there not in chosen:
                        scores[there] = scores.get(there, 0) + weight(lk)
            if not scores:
                continue
            best = max(
                scores,
                key=lambda nid: (
                    scores[nid],
                    int(nodes_by_id[nid]["n_papers"]),
                    int(nodes_by_id[nid]["n_claims"]),
                    nodes_by_id[nid]["label"].lower(),
                    nid,
                ),
            )
            add(best, pid)
            grew = True
    return selected


def _focal_display_labels(selected_ids: list[str], nodes_by_id: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Node labels, with a short kind or ID tail added when two drawn nodes share a label."""
    by_label: dict[str, list[str]] = {}
    for nid in selected_ids:
        by_label.setdefault(nodes_by_id[nid]["label"], []).append(nid)
    out = {nid: nodes_by_id[nid]["label"] for nid in selected_ids}
    for label, ids in by_label.items():
        if len(ids) < 2:
            continue
        kinds = {}
        for nid in ids:
            parts = nid.split(":")
            kinds[nid] = parts[1] if re.fullmatch(r"PMC\d+", parts[0]) and len(parts) > 1 else parts[0]
        unique = len(set(kinds.values())) == len(ids)
        for nid in ids:
            tail = "" if unique else " " + str(nodes_by_id[nid]["key"])[-4:]
            out[nid] = f"{label} ({kinds[nid]}{tail})"
    return out


def _order_focal_ring(selected_ids: list[str], drawn_links: list[dict[str, Any]]) -> list[str]:
    """Ring order with each connected cluster in consecutive positions, its best-connected node in the middle."""
    position = {nid: i for i, nid in enumerate(selected_ids)}
    adjacency: dict[str, list[str]] = {nid: [] for nid in selected_ids}
    for lk in drawn_links:
        adjacency[lk["source"]].append(lk["target"])
        adjacency[lk["target"]].append(lk["source"])
    clusters: list[list[str]] = []
    seen: set[str] = set()
    for start in selected_ids:
        if start in seen:
            continue
        seen.add(start)
        members = [start]
        for nid in members:
            for other in adjacency[nid]:
                if other not in seen:
                    seen.add(other)
                    members.append(other)
        clusters.append(members)
    clusters.sort(key=lambda c: (-len(c), position[c[0]]))
    ring: list[str] = []
    for members in clusters:
        hub = max(members, key=lambda nid: (len(set(adjacency[nid])), -position[nid]))
        order = [hub]
        for nid in order:
            for other in sorted(set(adjacency[nid]), key=lambda n: position[n]):
                if other not in order:
                    order.append(other)
        rest = order[1:]
        ring += rest[1::2][::-1] + [hub] + rest[0::2]
    return ring


def _wrap_focal_label(label: str, width: int = 22, max_lines: int = 2) -> list[str]:
    lines: list[str] = []
    for word in str(label).split():
        if lines and len(lines[-1]) + 1 + len(word) <= width and len(lines) <= max_lines:
            lines[-1] += " " + word
        else:
            lines.append(word)
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [" ".join(lines[max_lines - 1 :])]
    return [_shorten(ln, width + 4) for ln in lines] or [""]


def _render_claims_map_focal_svg(
    cm: dict[str, Any],
    nodes_by_id: dict[str, dict[str, Any]],
    links: list[dict[str, Any]] | None = None,
) -> str:
    """Render a quiet, legible SVG subgraph of connected, highly linked nodes (edges bold, claims thin)."""
    links = cm["links"] if links is None else links
    selected_ids = _select_focal_nodes(links, nodes_by_id)
    n_sel = len(selected_ids)
    if n_sel == 0:
        return ""
    seen_sel = set(selected_ids)
    display_labels = _focal_display_labels(selected_ids, nodes_by_id)
    drawn_links = [lk for lk in links if lk["source"] in seen_sel and lk["target"] in seen_sel]
    selected_ids = _order_focal_ring(selected_ids, drawn_links)

    cx, cy = 500.0, 195.0
    rx, ry = 300.0, 118.0
    coords: dict[str, tuple[float, float]] = {}
    for i, nid in enumerate(selected_ids):
        angle = -math.pi / 2.0 + (2.0 * math.pi * i) / n_sel
        coords[nid] = (cx + rx * math.cos(angle), cy + ry * math.sin(angle))

    svg_lines: list[str] = []
    for lk in drawn_links:
        x1, y1 = coords[lk["source"]]
        x2, y2 = coords[lk["target"]]
        obs = _is_observational_link(lk)
        if lk["status"] == "edge":
            dash = ' stroke-dasharray="7,3"' if obs else ""
            svg_lines.append(
                f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                f'style="stroke:var(--accent)" stroke-width="2.8" opacity="0.92"{dash}/>'
            )
        else:
            dash = ' stroke-dasharray="4,4"' if obs else ""
            svg_lines.append(
                f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                f'style="stroke:var(--accent-secondary)" stroke-width="1.35" opacity="0.62"{dash}/>'
            )

    edge_endpoints = {
        end_id
        for lk in drawn_links
        if lk["status"] == "edge"
        for end_id in (lk["source"], lk["target"])
    }

    svg_nodes: list[str] = []
    for nid in selected_ids:
        nd = nodes_by_id[nid]
        x, y = coords[nid]
        r = 7.5 if nid in edge_endpoints else 5.5
        stroke_var = "var(--accent)" if nid in edge_endpoints else "var(--accent-secondary)"
        fill_var = "var(--pos-bg)" if nid in edge_endpoints else "var(--bg-surface)"
        anchor = "start" if x >= cx + 18 else ("end" if x <= cx - 18 else "middle")
        dx = 11.0 if anchor == "start" else (-11.0 if anchor == "end" else 0.0)
        full_label = display_labels[nid]
        lines = _wrap_focal_label(full_label)
        line_h = 15.0
        if anchor == "middle":
            first_y = y - 11.0 - line_h * (len(lines) - 1) if y < cy else y + 19.0
        else:
            first_y = y + 4.5 - line_h * (len(lines) - 1) / 2.0
        tspans = "".join(
            f'<tspan x="{x + dx:.1f}" y="{first_y + i * line_h:.1f}">{e(ln)}</tspan>'
            for i, ln in enumerate(lines)
        )
        node_id_attr = (
            f' data-cmap-node-id="{e(nd["id"])}"'
            if nd.get("has_registry_id") and _is_valid_api_node_id(nd.get("id"))
            else ""
        )
        svg_nodes.append(
            f'<g class="cmap-node-group" data-cmap-node-label="{e(nd["label"])}"{node_id_attr}>'
            f'<title>{e(full_label)}</title>'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" style="fill:{fill_var};stroke:{stroke_var}" stroke-width="1.8"/>'
            f'<text text-anchor="{anchor}" font-size="13" style="fill:var(--ink-primary)">{tspans}</text>'
            f"</g>"
        )

    return render_template(
        "components/map_focal_svg.html",
        n_sel=n_sel,
        svg_lines=Markup("".join(svg_lines)),
        svg_nodes=Markup("".join(svg_nodes)),
        has_edges=bool(edge_endpoints),
    )


def _render_disease_context_section(context_claims: list[dict[str, Any]]) -> str:
    """Render graded context.disease_state claims separately from direct disease-gene links."""
    if not context_claims:
        return ""
    shown = context_claims[:MAP_OBSERVED_EDGE_CAP]
    rows = []
    for row in shown:
        match_txt = (
            f"{row['disease_match_label']} ({row['matched_label']})"
            if row.get("matched_label")
            else row["disease_match_label"]
        )
        rows.append(
            {
                "disease_name": row["disease_name"],
                "disease_id": row["disease_id"],
                "claim_id": row["claim_id"],
                "sentence": row["sentence"],
                "grade_label": row["grade_label"],
                "match_txt": match_txt,
            }
        )
    return render_template(
        "components/disease_context_section.html",
        total_count=len(context_claims),
        shown_count=len(shown),
        is_overflow=len(context_claims) > MAP_OBSERVED_EDGE_CAP,
        rows=rows,
    )


def _render_gene_only_section(gene_only_claims: list[dict[str, Any]]) -> str:
    """Render weaker gene-only claims (no disease on record) separately from direct disease links."""
    if not gene_only_claims:
        return ""
    n_go_claims = len({row["claim_id"] for row in gene_only_claims})
    shown = gene_only_claims[:MAP_OBSERVED_EDGE_CAP]
    rows = []
    for row in shown:
        srcs = ", ".join(row.get("source_names") or [])
        gene_txt = f"{row['human_gene_symbol']} ({row['human_gene_id']})"
        grade_detail = f"{row['grade_label']}; {srcs}" if srcs else row["grade_label"]
        rows.append(
            {
                "disease_name": row["disease_name"],
                "disease_id": row["disease_id"],
                "claim_id": row["claim_id"],
                "sentence": row["sentence"],
                "disease_link_label": row["disease_link_label"],
                "claim_status_label": row.get("claim_status_label") or "",
                "paper_retracted": bool(row.get("paper_retracted")),
                "gene_txt": gene_txt,
                "grade_detail": grade_detail,
            }
        )
    return render_template(
        "components/gene_only_section.html",
        n_go_claims=n_go_claims,
        total_count=len(gene_only_claims),
        shown_count=len(shown),
        is_overflow=len(gene_only_claims) > MAP_OBSERVED_EDGE_CAP,
        rows=rows,
    )


def _render_disease_open_questions_section(open_questions: list[dict[str, Any]]) -> str:
    """Render per-disease author-stated open questions."""
    if not open_questions:
        return ""
    return render_template(
        "components/disease_open_questions_section.html",
        total_count=len(open_questions),
        rows=open_questions,
    )


def _render_claims_map_hero(export: dict[str, Any], site_url: str) -> str:
    cm = export["claims_map"]
    if cm is None:
        sub = "Every paper entry merged to main appears here once compiled into claims_map.json."
    else:
        cnt = cm["counts"]
        if cnt["links"] > MAP_PREVIEW_LINK_CAP:
            prefix_txt = f"Preview of top {MAP_PREVIEW_LINK_CAP:,} of {cnt['links']:,}"
        else:
            prefix_txt = f"Map preview: {cnt['links']:,}"
        single_clause = f"{cnt['claim']:,} single-paper {_plural(cnt['claim'], 'claim')}"
        breakdown = ", ".join(x for x in (_multi_paper_clause(cnt["edge"]), single_clause) if x)
        sub = (
            f"{prefix_txt} {_plural(cnt['links'], 'link')} across {cnt['nodes']:,} {_plural(cnt['nodes'], 'entity', 'entities')} "
            f"from {cnt['claims']:,} {_plural(cnt['claims'], 'claim')} "
            f"({breakdown})."
        )
    return render_template("map_hero.html", sub=sub)


def _render_claims_map_network_stage(
    cm: dict[str, Any],
    nodes_by_id: dict[str, dict[str, Any]],
    *,
    links: list[dict[str, Any]] | None = None,
    graph_src: str | None = None,
    graph_meta: dict[str, Any] | None = None,
    graph_gene_src: str | None = None,
    graph_bundles_src: str | None = None,
    graph_orthologs_src: str | None = None,
    map_layers_src: str | None = None,
    site_url: str = DEFAULT_SITE_URL,
) -> str:
    """Render interactive Canvas network stage (with side inspector) when `graph_src` is given, else focal SVG."""
    if not graph_src:
        return _render_claims_map_focal_svg(cm, nodes_by_id, links=links)

    meta = graph_meta or {}
    shown_nodes = int(meta.get("shown_nodes", len(cm.get("nodes") or [])))
    shown_links = int(meta.get("shown_links", len(cm.get("links") or [])))
    n_clusters = int(meta.get("components", 0))
    truncated = bool(meta.get("truncated", False))
    total_links = int(cm["counts"]["links"])
    has_edges = int(cm["counts"]["edge"]) > 0

    trunc_note = (
        f" (top hubs shown of {int(cm['counts']['nodes']):,} nodes / {total_links:,} links)"
        if truncated
        else ""
    )
    status_init = (
        f"{shown_nodes:,} {_plural(shown_nodes, 'node')} \u00b7 "
        f"{shown_links:,} {_plural(shown_links, 'link')} \u00b7 "
        f"{n_clusters:,} {_plural(n_clusters, 'cluster')}{trunc_note}"
    )

    kind_buttons = "".join(
        f'<button type="button" class="map-kind-pill" data-map-kind-toggle="{k}" aria-pressed="true">'
        f'<span class="map-kind-dot is-{k}"></span>{label}</button>'
        for k, label in (
            ("gene", "Gene"),
            ("disease", "Disease"),
            ("drug", "Drug / perturb."),
            ("outcome", "Outcome"),
            ("cell_tissue", "Cell / tissue"),
            ("other", "Other"),
        )
    )

    static_fallback_html = _render_claims_map_focal_svg(cm, nodes_by_id, links=links)
    layered_attrs = ""
    has_layered = bool(graph_gene_src and graph_bundles_src and map_layers_src)
    if has_layered:
        orth_attr = f' data-graph-orthologs-src="{e(graph_orthologs_src)}"' if graph_orthologs_src else ""
        layered_attrs = (
            f' data-graph-gene-src="{e(graph_gene_src)}"'
            f' data-graph-bundles-src="{e(graph_bundles_src)}"'
            f"{orth_attr}"
            f' data-map-layers-src="{e(map_layers_src)}"'
            f' data-map-default-layer="gene"'
        )

    return render_template(
        "components/map_network_stage.html",
        graph_src=graph_src,
        layered_attrs=Markup(layered_attrs),
        has_layered=has_layered,
        public_site_url=_public_site_url(site_url),
        status_init=status_init,
        static_fallback_html=Markup(static_fallback_html),
        has_edges=has_edges,
        kind_buttons=Markup(kind_buttons),
    )


_TWO_PAPER_RULE_DISPLAY = {
    "different_datasets": "different datasets (different_datasets)",
    "different_paper_ids": "different paper IDs, no shared accession (different_paper_ids)",
}


def _format_recomputed_support_html_text(recomp: dict[str, Any] | None, *, include_counts: bool = False) -> str:
    if not isinstance(recomp, dict) or int(recomp.get("n_records") or 0) <= 0:
        return "none"
    status = str(recomp.get("status") or "none")
    s1_stats = set(recomp.get("stage1_verification_statuses") or ())
    sources = set(recomp.get("evidence_sources") or ())
    is_stage1_only = bool(s1_stats) and "vector_link_reproduction" not in sources
    if status == "not_yet_reproduced":
        return (
            "Author table support: not yet reproduced (unverified author table; 0 reproductions)"
            if include_counts
            else "author table: not yet reproduced"
        )
    has_unrepro = "not_yet_reproduced" in s1_stats
    provs = [str(p) for p in (recomp.get("source_provenances") or ()) if p]
    prov_note = f" [{'; '.join(provs)}]" if provs else ""
    if include_counts:
        prefix = "Author table support" if is_stage1_only else "Recomputed data support"
        extra = "; includes unreproduced author table (not_yet_reproduced)" if has_unrepro else ""
        return (
            f"{prefix}: {status}{prov_note} "
            f"({int(recomp.get('n_agrees') or 0)} agrees, {int(recomp.get('n_disagrees') or 0)} disagrees{extra})"
        )
    prefix = "author table" if is_stage1_only else "recomputed"
    extra = " (includes not yet reproduced)" if has_unrepro else ""
    return f"{prefix}: {status}{prov_note}{extra}"


def _render_two_paper_edges_section(
    two_paper_edges: list[dict[str, Any]],
    *,
    cap: int = MAP_PREVIEW_LINK_CAP,
) -> str:
    """Render paper-derived two-paper edges in a dedicated section separate from imported KB edges."""
    if not two_paper_edges:
        return ""
    is_capped = len(two_paper_edges) > cap
    shown_edges = (
        sorted(
            two_paper_edges,
            key=lambda tpe: (
                -int(tpe.get("n_independent_papers") or 0),
                -int(tpe.get("n_claims") or 0),
                str(tpe.get("key") or ""),
            ),
        )[:cap]
        if is_capped
        else two_paper_edges
    )
    rows = []
    for tpe in shown_edges:
        arrow = "&rarr;" if tpe["directed"] else "&harr;"
        recomp = tpe.get("recomputed_support") or {}
        recomp_txt = _format_recomputed_support_html_text(recomp)
        shared_authors = tpe.get("shared_authors") or ()
        if shared_authors:
            authors = ", ".join(str(a) for a in shared_authors)
        else:
            authors = "none" if tpe.get("authors_recorded") is True else "not recorded"
        rule_raw = str(tpe.get("independence_rule") or "")
        rule_txt = _TWO_PAPER_RULE_DISPLAY.get(rule_raw, rule_raw)
        dirs = f"{tpe['direction_status']} ({', '.join(tpe['directions'])})"
        dir_pill_cls = "status-passed" if tpe["directions_agree"] else "status-warn"
        recomp_cls = "status-pill status-warn" if recomp.get("status") == "not_yet_reproduced" else "obs-tag"
        rows.append(
            {
                "source_label": tpe["source_label"],
                "arrow": Markup(arrow),
                "target_label": tpe["target_label"],
                "predicate_family_label": tpe["predicate_family_label"],
                "n_independent_papers": tpe["n_independent_papers"],
                "paper_ids_txt": ", ".join(tpe["paper_ids"]),
                "rule_txt": rule_txt,
                "dir_pill_cls": dir_pill_cls,
                "dirs": dirs,
                "authors": authors,
                "recomp_cls": recomp_cls,
                "recomp_txt": recomp_txt,
            }
        )
    return render_template(
        "components/two_paper_edges.html",
        total_count=len(two_paper_edges),
        shown_count=len(shown_edges),
        is_capped=is_capped,
        rows=rows,
    )


def _render_map_independence_section() -> str:
    """Explain how single-paper claims combine into two-paper edges and how independence is checked."""
    return render_template("components/map_independence.html")


def _render_claims_map_body(
    export: dict[str, Any],
    papers_href: str = "../papers/index.html",
    *,
    built_at: str = "",
    github_repo: str = DEFAULT_GITHUB_REPO,
    map_release_meta: dict[str, Any] | None = None,
    site_url: str = DEFAULT_SITE_URL,
    graph_src: str | None = None,
    graph_meta: dict[str, Any] | None = None,
    graph_gene_src: str | None = None,
    graph_bundles_src: str | None = None,
    graph_orthologs_src: str | None = None,
    map_layers_src: str | None = None,
    links_src: str | None = None,
    links_meta: dict[str, Any] | None = None,
) -> str:
    cm = export["claims_map"]
    observed_disease_html = _render_observed_disease_section(export["observed_disease_edges"])
    disease_context_html = _render_disease_context_section(export.get("disease_context_claims", []))
    gene_only_html = _render_gene_only_section(export.get("gene_only_claims", []))
    disease_open_questions_html = _render_disease_open_questions_section(export.get("disease_open_questions", []))
    excluded_notice_html = _render_excluded_entries_notice(export.get("excluded_entries") or [])
    download_card_html = _render_map_download_card(
        export,
        built_at,
        map_release_meta=map_release_meta,
        github_repo=github_repo,
    )
    map_independence_html = _render_map_independence_section()
    what_you_can_ask_html = _render_what_you_can_ask_section()

    if cm is None:
        return render_template(
            "map_body_empty.html",
            excluded_notice_html=Markup(excluded_notice_html),
            download_card_html=Markup(download_card_html),
            map_independence_html=Markup(map_independence_html),
            what_you_can_ask_html=Markup(what_you_can_ask_html),
            observed_disease_html=Markup(observed_disease_html),
            disease_context_html=Markup(disease_context_html),
            gene_only_html=Markup(gene_only_html),
            disease_open_questions_html=Markup(disease_open_questions_html),
        )

    cnt = cm["counts"]
    nodes_by_id = {n["id"]: n for n in cm["nodes"]}
    context_labels: dict[str, str] = {}
    for n in cm["nodes"]:
        if not n.get("has_registry_id"):
            continue
        lbl = str(n.get("label") or "").strip()
        if lbl:
            context_labels[str(n["id"])] = lbl
            if n.get("key"):
                context_labels[str(n["key"])] = lbl
    ind_rules = cm["independence_rules"]

    total_links = len(cm["links"])
    total_undirected = sum(1 for lk in cm["links"] if _is_observational_link(lk))
    preview_links, is_capped = _select_map_preview_links(cm["links"], nodes_by_id, cap=MAP_PREVIEW_LINK_CAP)
    preview_edges = sum(1 for lk in preview_links if lk["status"] == "edge")
    preview_claims = len(preview_links) - preview_edges
    preview_undirected = sum(1 for lk in preview_links if _is_observational_link(lk))

    focal_svg_html = _render_claims_map_network_stage(
        cm,
        nodes_by_id,
        links=preview_links,
        graph_src=graph_src,
        graph_meta=graph_meta,
        graph_gene_src=graph_gene_src,
        graph_bundles_src=graph_bundles_src,
        graph_orthologs_src=graph_orthologs_src,
        map_layers_src=map_layers_src,
        site_url=site_url,
    )

    pair_counts: dict[tuple[str, str, str], int] = {}
    for lk in preview_links:
        pair_key = (lk["source"], lk["predicate_family"], lk["target"])
        pair_counts[pair_key] = pair_counts.get(pair_key, 0) + 1

    two_paper_by_key = {tpe["key"]: tpe for tpe in (cm.get("two_paper_edges") or ())}
    two_paper_html = _render_two_paper_edges_section(cm.get("two_paper_edges") or [])

    link_rows = []
    for lk in preview_links:
        src = nodes_by_id[lk["source"]]
        tgt = nodes_by_id[lk["target"]]
        is_edge = lk["status"] == "edge"
        tp_edge = two_paper_by_key.get(lk["key"])
        is_undirected = _is_observational_link(lk)
        row_cls = "claim-link-row is-edge" if is_edge else "claim-link-row is-claim"
        arrow_sym = "&rarr;" if lk["directed"] else "&harr;"

        if is_edge:
            status_html = (
                f'<span class="status-pill status-passed">+ Edge ({lk["n_papers"]} {_plural(lk["n_papers"], "paper")}, 2+ independent)</span>'
            )
        elif tp_edge is not None:
            status_html = (
                f'<span class="status-pill status-warn">~ Two-paper edge ({e(tp_edge["direction_status"])}, '
                f'{tp_edge["n_independent_papers"]} independent)</span>'
            )
        else:
            status_html = '<span class="claim-kind-single">Single-paper claim</span>'

        undirected_meta_html = (
            '<span class="obs-tag">association (no direction)</span> &middot; '
            if is_undirected
            else ""
        )

        if not lk["directions_agree"]:
            dir_summary = '<span class="status-pill status-refused">x Directions disagree</span>'
        else:
            d0 = lk["directions"][0]
            if d0 == "increase":
                dir_txt = "+ positive correlation" if is_undirected else "+ increase"
                dir_summary = f'<span class="pos-fg">{dir_txt}</span>'
            elif d0 == "decrease":
                dir_txt = "- negative correlation" if is_undirected else "- decrease"
                dir_summary = f'<span class="neg-fg">{dir_txt}</span>'
            elif d0 == "null":
                dir_txt = "0 no association" if is_undirected else "0 no change"
                dir_summary = f'<span class="muted">{dir_txt}</span>'
            elif d0 == "absent":
                dir_summary = '<span class="muted">&#8709; absent</span>'
            else:
                dir_summary = f'<span class="muted">{e(d0.replace("_", " "))}</span>'

        ctx_txt = _format_context_summary(lk["context"], labels=context_labels)
        rule_txt = ind_rules.get(lk["independence_rule"], lk["independence_rule"])

        paper_blocks: list[str] = []
        shown_papers = lk["papers"][:MAP_PREVIEW_PAPERS_PER_LINK]
        for p in shown_papers:
            yr = f" ({p['year']})" if p["year"] is not None else ""
            if p["dataset_ids"]:
                shown_ds = p["dataset_ids"][:MAP_PREVIEW_DATASETS_PER_PAPER]
                ds_txt = "datasets: " + ", ".join(shown_ds)
                if len(p["dataset_ids"]) > MAP_PREVIEW_DATASETS_PER_PAPER:
                    ds_txt += (
                        f" (+{len(p['dataset_ids']) - MAP_PREVIEW_DATASETS_PER_PAPER:,} more, "
                        f"see SQLite map)"
                    )
            else:
                ds_txt = "no dataset ID in this entry"
            claim_items = []
            for cl in p["claims"][:MAP_PREVIEW_CLAIMS_PER_PAPER]:
                oq_tag = ' <span class="obs-tag">open question</span>' if cl.get("claim_type") == "open_question" else ""
                cl_dir_txt = _claim_direction_text(cl, directed=not is_undirected)
                ev_html = _render_claim_evidence_details(p, cl)
                claim_items.append(
                    f'<li><code>{e(cl["claim_id"])}</code>: '
                    f'{e(cl["predicate_label"])} &middot; <strong>{e(cl_dir_txt)}</strong> '
                    f'&middot; <span class="muted">{e(cl["significance_label"])}</span>{oq_tag}'
                    f'{ev_html}</li>'
                )
            if len(p["claims"]) > MAP_PREVIEW_CLAIMS_PER_PAPER:
                extra_c = len(p["claims"]) - MAP_PREVIEW_CLAIMS_PER_PAPER
                claim_items.append(
                    f'<li class="muted">+ {extra_c:,} more {_plural(extra_c, "claim")} '
                    f'in SQLite map / Papers</li>'
                )
            paper_blocks.append(
                f'<div class="claim-paper-block">'
                f'<div><strong class="code-id">{e(p["paper_id"])}</strong>{e(yr)} &middot; <code class="muted">{e(ds_txt)}</code></div>'
                f'<ul class="claim-sublist">{"".join(claim_items)}</ul>'
                f"</div>"
            )
        if len(lk["papers"]) > MAP_PREVIEW_PAPERS_PER_LINK:
            paper_blocks.append(
                f'<div class="claim-paper-more muted">Showing {MAP_PREVIEW_PAPERS_PER_LINK:,} of '
                f'{len(lk["papers"]):,} papers (<a href="#map-download">SQLite map</a> &middot; '
                f'<a href="{e(papers_href)}">Papers</a>)</div>'
            )

        src_mod = _node_modality_suffix(str(lk["source"]))
        tgt_mod = _node_modality_suffix(str(lk["target"]))
        src_mod_note = f' <span class="map-mod-tag muted">({e(src_mod)})</span>' if src_mod else ""
        tgt_mod_note = f' <span class="map-mod-tag muted">({e(tgt_mod)})</span>' if tgt_mod else ""
        src_key_note = f' <span class="code-id muted">({e(src["key"])})</span>' if src["has_registry_id"] else ""
        tgt_key_note = f' <span class="code-id muted">({e(tgt["key"])})</span>' if tgt["has_registry_id"] else ""

        variant_html = ""
        if pair_counts[(lk["source"], lk["predicate_family"], lk["target"])] > 1:
            variant_html = f'<span class="claim-link-variant muted">{e(_link_variant_note(lk, labels=context_labels))}</span>'

        has_oq = int(lk.get("open_question_count") or 0) > 0
        oq_meta_html = '<span class="obs-tag">Open question</span> &middot; ' if has_oq else ""
        conceptual_badge_html = ""
        if lk.get("is_conceptual"):
            ct_lbl = (
                "Operationalized concept"
                if lk.get("conceptual_tier") == "operationalized_edge"
                else "Theory / Interpretation"
            )
            conceptual_badge_html = f'<span class="obs-tag">{ct_lbl}</span> &middot; '
        oq_detail_html = (
            f'<div class="muted">Later papers with claims on this edge: {int(lk.get("later_papers_with_claims") or 0):,}</div>'
            if has_oq
            else ""
        )
        shared_authors = lk.get("shared_authors") or (tp_edge.get("shared_authors") if tp_edge else None) or []
        shared_authors_html = (
            f'<div class="muted">Shared authors: {e(", ".join(shared_authors))}</div>'
            if shared_authors
            else ""
        )
        recomp_support = lk.get("recomputed_support") or (tp_edge.get("recomputed_support") if tp_edge else None)
        recomp_html = ""
        if isinstance(recomp_support, dict) and int(recomp_support.get("n_records") or 0) > 0:
            recomp_html = (
                f'<div class="muted">{e(_format_recomputed_support_html_text(recomp_support, include_counts=True))}</div>'
            )

        link_rows.append(
            {
                "row_cls": row_cls,
                "status": lk["status"],
                "undirected_flag": "1" if is_undirected else "0",
                "src_label": src["label"],
                "tgt_label": tgt["label"],
                "src_mod_note": Markup(src_mod_note),
                "tgt_mod_note": Markup(tgt_mod_note),
                "src_key_note": Markup(src_key_note),
                "tgt_key_note": Markup(tgt_key_note),
                "arrow_sym": Markup(arrow_sym),
                "predicate_family_label": lk["predicate_family_label"],
                "variant_html": Markup(variant_html),
                "status_html": Markup(status_html),
                "conceptual_badge_html": Markup(conceptual_badge_html),
                "oq_meta_html": Markup(oq_meta_html),
                "undirected_meta_html": Markup(undirected_meta_html),
                "dir_summary": Markup(dir_summary),
                "n_papers": lk["n_papers"],
                "plural_paper": _plural(lk["n_papers"], "paper"),
                "n_claims": lk["n_claims"],
                "plural_claim": _plural(lk["n_claims"], "claim"),
                "ctx_txt": ctx_txt,
                "rule_txt": rule_txt,
                "oq_detail_html": Markup(oq_detail_html),
                "shared_authors_html": Markup(shared_authors_html),
                "recomp_html": Markup(recomp_html),
                "paper_blocks_html": Markup("".join(paper_blocks)),
            }
        )

    left_out_reason_clause = ""
    if cnt["left_out"] > 0:
        reason_counts: dict[str, int] = {}
        for item in cm["left_out"]:
            r_txt = str(item["reason"])
            reason_counts[r_txt] = reason_counts.get(r_txt, 0) + 1
        reasons_str = "; ".join(f"{e(r_txt)} ({r_cnt:,})" for r_txt, r_cnt in reason_counts.items())
        if reasons_str:
            left_out_reason_clause = f" ({reasons_str})"

    if links_meta is not None:
        links_truncated = bool(links_meta.get("truncated", False))
        indexed_links = int(links_meta.get("indexed_links", min(total_links, MAP_SEARCH_INDEX_CAP)))
    else:
        links_truncated = total_links > MAP_SEARCH_INDEX_CAP
        indexed_links = min(total_links, MAP_SEARCH_INDEX_CAP)
    links_src_attr = (
        f' data-links-src="{e(links_src)}"'
        f' data-links-truncated="{"1" if links_truncated else "0"}"'
        f' data-indexed-links="{indexed_links}"'
        if links_src
        else ""
    )
    n_metrics = 2 + (1 if cnt["edge"] > 0 else 0) + (1 if cnt["claim"] != cnt["links"] else 0)
    metrics_cls = (
        "metrics-row metrics-row-2"
        if n_metrics == 2
        else ("metrics-row metrics-row-3" if n_metrics == 3 else "metrics-row")
    )

    return render_template(
        "map_body.html",
        links_src_attr=Markup(links_src_attr),
        total_links=total_links,
        metrics_cls=metrics_cls,
        cnt=cnt,
        total_undirected=total_undirected,
        show_edge_metric=cnt["edge"] > 0,
        show_single_metric=cnt["claim"] != cnt["links"],
        excluded_notice_html=Markup(excluded_notice_html),
        is_capped=is_capped,
        preview_count=len(preview_links),
        preview_cap=MAP_PREVIEW_LINK_CAP,
        papers_href=papers_href,
        download_card_html=Markup(download_card_html),
        focal_svg_html=Markup(focal_svg_html),
        preview_edges=preview_edges,
        preview_claims=preview_claims,
        preview_undirected=preview_undirected,
        link_rows=link_rows,
        plural_left_out=_plural(cnt["left_out"], "claim"),
        left_out_reason_clause=Markup(left_out_reason_clause),
        cm_authors=cm["authors"],
        two_paper_html=Markup(two_paper_html),
        map_independence_html=Markup(map_independence_html),
        what_you_can_ask_html=Markup(what_you_can_ask_html),
        observed_disease_html=Markup(observed_disease_html),
        disease_context_html=Markup(disease_context_html),
        gene_only_html=Markup(gene_only_html),
        disease_open_questions_html=Markup(disease_open_questions_html),
    )
