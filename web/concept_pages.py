"""Static Concept Card index and detail page builders."""

from __future__ import annotations

from html import escape as _html_escape
from pathlib import Path
import re
from typing import Any

CONCEPT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,79}$")
_SAFE_DOI_RE = re.compile(r"^10\.\d{4,9}/[A-Za-z0-9._;()/:-]+$")
_SAFE_PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")

_RESULT_CLAIM_TYPES = frozenset({"quantitative_result", "qualitative_result"})
_HYPOTHESIS_CLAIM_TYPES = frozenset({"hypothesis", "open_question"})


def _e(value: Any) -> str:
    return _html_escape(str(value or ""), quote=True)


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    if count == 1:
        return singular
    return plural if plural is not None else f"{singular}s"


def _source_href(src: dict[str, Any]) -> str:
    itype = str(src.get("identifier_type") or "").strip().lower()
    ident = str(src.get("identifier") or "").strip()
    if not ident:
        return ""
    if itype == "pmid" and ident.isdigit() and int(ident) > 0:
        return f"https://pubmed.ncbi.nlm.nih.gov/{ident}/"
    if itype == "pmcid" and _SAFE_PMCID_RE.fullmatch(ident) and ident != "PMC0000000":
        return f"https://europepmc.org/article/PMC/{ident}"
    if itype == "doi" and _SAFE_DOI_RE.fullmatch(ident):
        return f"https://doi.org/{ident}"
    return ""


def _index_paper_supporting_claims(
    papers_root: Path | None,
    paper_ids: set[str],
    *,
    claims_map: dict[str, Any] | None = None,
    repo_root: Path | None = None,
    unreadable_out: list[dict[str, str]] | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Index per-paper result claims and interpretation `supported_by_claims` links through centralized gating."""
    from a4b.site import index_concept_paper_supporting_claims

    return index_concept_paper_supporting_claims(
        papers_root,
        paper_ids,
        claims_map=claims_map,
        repo_root=repo_root,
        unreadable_out=unreadable_out,
    )


def _group_concept_links(
    card: dict[str, Any],
    claims_map: dict[str, Any] | None,
    *,
    paper_claim_details: dict[str, dict[str, dict[str, Any]]],
    format_context_fn: Any,
) -> dict[str, Any]:
    concept_id = str(card["concept_id"])
    concept_node_id = f"concept:{concept_id}"
    raw_nodes = (claims_map or {}).get("nodes") or []
    raw_links = (claims_map or {}).get("links") or []
    nodes_by_id = {str(nd["id"]): nd for nd in raw_nodes}

    empirical_rows: list[dict[str, Any]] = []
    interpretation_rows: list[dict[str, Any]] = []
    hypothesis_rows: list[dict[str, Any]] = []
    linked_papers: set[str] = set()
    co_entities: dict[str, dict[str, Any]] = {}
    context_facets: dict[str, set[str]] = {
        "taxon": set(),
        "disease": set(),
        "anatomy": set(),
        "cell_type": set(),
        "model": set(),
    }

    for lk in raw_links:
        src_id = str(lk.get("source") or "")
        tgt_id = str(lk.get("target") or "")
        if src_id != concept_node_id and tgt_id != concept_node_id:
            continue
        is_outgoing = src_id == concept_node_id
        other_id = tgt_id if is_outgoing else src_id
        other_nd = nodes_by_id.get(other_id, {})
        other_label = str(other_nd.get("label") or other_id)
        other_kind = str(other_nd.get("kind") or "other")
        pred_label = str(lk.get("predicate_family_label") or lk.get("predicate_family") or "relates to")
        directed = bool(lk.get("directed"))
        ctx = lk.get("context") if isinstance(lk.get("context"), dict) else {}
        ctx_txt = str(format_context_fn(ctx)) if format_context_fn else ""
        for fk in context_facets:
            vals = ctx.get(fk)
            if isinstance(vals, list):
                for val in vals:
                    s = str(val).strip()
                    if s:
                        context_facets[fk].add(s)
            elif isinstance(vals, str) and vals.strip():
                context_facets[fk].add(vals.strip())

        ent_rec = co_entities.setdefault(
            other_id,
            {
                "id": other_id,
                "label": other_label,
                "kind": other_kind,
                "papers": set(),
                "claims": 0,
            },
        )

        emp_items: list[dict[str, Any]] = []
        emp_pids: set[str] = set()
        interp_items: list[dict[str, Any]] = []
        interp_pids: set[str] = set()
        hyp_items: list[dict[str, Any]] = []
        hyp_pids: set[str] = set()

        from a4b.site import resolve_claim_quote

        for pap in lk.get("papers") or []:
            pid = str(pap.get("paper_id") or "").strip()
            if not pid:
                continue
            year = pap.get("year")
            linked_papers.add(pid)
            ent_rec["papers"].add(pid)
            p_details = paper_claim_details.get(pid, {})
            for cl in pap.get("claims") or []:
                ent_rec["claims"] += 1
                cid = str(cl.get("claim_id") or "").strip()
                ctype = str(cl.get("claim_type") or "").strip()
                cdetail = p_details.get(cid, {})
                paper_gate_ctx = dict(pap)
                if cdetail.get("paper_retracted"):
                    paper_gate_ctx["retracted"] = True
                claim_gate_ctx = dict(cl)
                if not claim_gate_ctx.get("quote_withheld") and cdetail.get("quote_withheld"):
                    claim_gate_ctx["quote_withheld"] = cdetail["quote_withheld"]
                if cdetail.get("verification_status") == "disputed":
                    claim_gate_ctx["verification_status"] = "disputed"
                if cdetail and not cdetail.get("can_quote") and not claim_gate_ctx.get("quote_withheld"):
                    claim_gate_ctx["quote_withheld"] = "withheld by centralized quote gate"
                gated_quote, withheld_reason = resolve_claim_quote(paper_gate_ctx, claim_gate_ctx)
                item = {
                    "paper_id": pid,
                    "year": year,
                    "claim_id": cid,
                    "claim_type": ctype,
                    "claim_type_label": str(cl.get("claim_type_label") or ctype.replace("_", " ") or "result"),
                    "predicate_label": str(cl.get("predicate_label") or pred_label),
                    "direction_label": str(cl.get("direction_label") or cl.get("direction") or ""),
                    "quote": gated_quote or "",
                    "quote_withheld": withheld_reason or "",
                    "can_quote": bool(gated_quote and not withheld_reason),
                    "locator": cl.get("locator") if isinstance(cl.get("locator"), dict) else {},
                    "supporting_claims": [],
                }
                if ctype in _HYPOTHESIS_CLAIM_TYPES:
                    hyp_items.append(item)
                    hyp_pids.add(pid)
                elif ctype in _RESULT_CLAIM_TYPES:
                    emp_items.append(item)
                    emp_pids.add(pid)
                else:
                    sup_ids = cdetail.get("supported_by_claims") or [] if ctype == "interpretation" else []
                    sup_list: list[dict[str, Any]] = []
                    for scid in sup_ids:
                        sinfo = p_details.get(scid)
                        if sinfo is not None:
                            s_quote, s_withheld = resolve_claim_quote(pap, sinfo)
                            if not sinfo.get("can_quote"):
                                s_quote = None
                                if not s_withheld:
                                    s_withheld = sinfo.get("quote_withheld") or "withheld by centralized quote gate"
                            sup_list.append(
                                {
                                    "claim_id": scid,
                                    "summary": sinfo.get("summary") or scid,
                                    "section": sinfo.get("section") or "",
                                    "figure_or_table": sinfo.get("figure_or_table") or "",
                                    "quote": s_quote or "",
                                    "quote_withheld": s_withheld or "",
                                    "can_quote": bool(s_quote and not s_withheld),
                                }
                            )
                        else:
                            sup_list.append({"claim_id": scid, "summary": scid})
                    item["supporting_claims"] = sup_list
                    interp_items.append(item)
                    interp_pids.add(pid)

        base_row = {
            "other_id": other_id,
            "other_label": other_label,
            "other_kind": other_kind,
            "is_outgoing": is_outgoing,
            "directed": directed,
            "predicate_label": pred_label,
            "context_txt": ctx_txt,
            "status": str(lk.get("status") or "claim"),
            "conceptual_tier": str(lk.get("conceptual_tier") or "conceptual_backing"),
            "n_papers": int(lk.get("n_papers") or 0),
            "open_question_count": int(lk.get("open_question_count") or 0),
            "later_papers_with_claims": int(lk.get("later_papers_with_claims") or 0),
        }
        if emp_items:
            empirical_rows.append(
                {
                    **base_row,
                    "panel_papers": len(emp_pids),
                    "items": emp_items,
                }
            )
        if interp_items:
            interpretation_rows.append(
                {
                    **base_row,
                    "panel_papers": len(interp_pids),
                    "items": interp_items,
                }
            )
        if hyp_items:
            hypothesis_rows.append(
                {
                    **base_row,
                    "panel_papers": len(hyp_pids),
                    "items": hyp_items,
                }
            )

    def _row_sort(row: dict[str, Any]) -> tuple[Any, ...]:
        return (
            0 if row["status"] == "edge" else 1,
            -int(row["panel_papers"]),
            -len(row["items"]),
            row["other_label"].casefold(),
            row["predicate_label"],
        )

    empirical_rows.sort(key=_row_sort)
    interpretation_rows.sort(key=_row_sort)
    hypothesis_rows.sort(key=_row_sort)

    co_list = sorted(
        (
            {
                "id": v["id"],
                "label": v["label"],
                "kind": v["kind"],
                "n_papers": len(v["papers"]),
                "n_claims": v["claims"],
            }
            for v in co_entities.values()
        ),
        key=lambda r: (-r["n_papers"], -r["n_claims"], r["label"].casefold()),
    )

    return {
        "linked_paper_count": len(linked_papers),
        "operationalized_edge_count": sum(1 for r in empirical_rows if r["status"] == "edge"),
        "empirical_claim_count": sum(len(r["items"]) for r in empirical_rows),
        "interpretation_claim_count": sum(len(r["items"]) for r in interpretation_rows),
        "hypothesis_claim_count": sum(len(r["items"]) for r in hypothesis_rows),
        "empirical_rows": empirical_rows,
        "interpretation_rows": interpretation_rows,
        "hypothesis_rows": hypothesis_rows,
        "co_entities": co_list,
        "context_facets": {k: sorted(v) for k, v in context_facets.items() if v},
    }


def _collect_concept_paper_ids(cards: list[dict[str, Any]], claims_map: dict[str, Any] | None) -> set[str]:
    if not claims_map:
        return set()
    concept_nodes = {f"concept:{c['concept_id']}" for c in cards}
    pids: set[str] = set()
    for lk in claims_map.get("links") or []:
        if str(lk.get("source") or "") in concept_nodes or str(lk.get("target") or "") in concept_nodes:
            for pap in lk.get("papers") or []:
                pid = str(pap.get("paper_id") or "").strip()
                if pid:
                    pids.add(pid)
    return pids


def build_concepts_bundle(
    repo_root: Path,
    *,
    claims_map: dict[str, Any] | None = None,
    papers_root: Path | None = None,
    format_context_fn: Any = None,
    unreadable_out: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Load accepted concept cards and group cross-paper claims into index/detail bundles."""
    from a4b.concepts import load_concept_cards

    concepts_dir = repo_root / "concepts"
    cards = [
        c
        for c in load_concept_cards(concepts_dir, repo_root=repo_root)
        if c.get("status") == "accepted"
    ]
    for card in cards:
        slug = str(card.get("slug") or "")
        if not CONCEPT_SLUG_RE.fullmatch(slug):
            raise ValueError(f"unsafe concept slug {slug!r} for {card.get('concept_id')!r}")

    paper_ids = _collect_concept_paper_ids(cards, claims_map)
    unreadable_list: list[dict[str, str]] = unreadable_out if unreadable_out is not None else []
    paper_claim_details = _index_paper_supporting_claims(
        papers_root,
        paper_ids,
        claims_map=claims_map,
        repo_root=repo_root,
        unreadable_out=unreadable_list,
    )

    entries: list[dict[str, Any]] = []
    for card in cards:
        grouped = _group_concept_links(
            card,
            claims_map,
            paper_claim_details=paper_claim_details,
            format_context_fn=format_context_fn,
        )
        entries.append({"card": card, "grouped": grouped})

    entries.sort(
        key=lambda item: (
            -int(item["grouped"]["linked_paper_count"]),
            -(
                int(item["grouped"]["empirical_claim_count"])
                + int(item["grouped"]["interpretation_claim_count"])
                + int(item["grouped"]["hypothesis_claim_count"])
            ),
            str(item["card"]["name"]).casefold(),
            str(item["card"]["concept_id"]),
        )
    )
    return {
        "entries": entries,
        "total_accepted": len(entries),
        "total_linked_papers": len(paper_ids),
        "total_operationalized_edges": sum(int(item["grouped"]["operationalized_edge_count"]) for item in entries),
        "total_interpretations": sum(int(item["grouped"]["interpretation_claim_count"]) for item in entries),
        "unreadable_papers": unreadable_list,
    }


def render_concepts_index_hero(bundle: dict[str, Any]) -> str:
    """Render hero section for `/concepts/index.html`."""
    n_concepts = int(bundle.get("total_accepted") or 0)
    n_papers = int(bundle.get("total_linked_papers") or 0)
    return (
        '\n    <section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
        '      <p class="eyebrow"><a href="../map/index.html">&larr; Claims map</a></p>\n'
        "      <h1>Concepts</h1>\n"
        f'      <p class="hero-sub">Accepted biological theories, axes, and named constructs across '
        f'{n_concepts:,} {_plural(n_concepts, "concept")} and {n_papers:,} linked {_plural(n_papers, "paper")}.</p>\n'
        "    </section>\n"
    )


def render_concepts_index_body(bundle: dict[str, Any]) -> str:
    """Render `/concepts/index.html` body listing accepted Concept Cards sorted by linked papers."""
    entries = bundle.get("entries") or []
    stats_html = (
        '    <div class="stat-grid" style="margin-bottom:var(--s-4);">\n'
        f'      <div class="stat-card"><div class="stat-value">{int(bundle.get("total_accepted") or 0):,}</div><div class="stat-label">Accepted concepts</div></div>\n'
        f'      <div class="stat-card"><div class="stat-value">{int(bundle.get("total_linked_papers") or 0):,}</div><div class="stat-label">Linked papers</div></div>\n'
        f'      <div class="stat-card"><div class="stat-value">{int(bundle.get("total_operationalized_edges") or 0):,}</div><div class="stat-label">Operationalized edges</div></div>\n'
        f'      <div class="stat-card"><div class="stat-value">{int(bundle.get("total_interpretations") or 0):,}</div><div class="stat-label">Author interpretations</div></div>\n'
        "    </div>\n"
    )

    if not entries:
        cards_html = '<div class="progress-surface">No accepted concepts recorded yet.</div>'
    else:
        rows: list[str] = []
        for item in entries:
            card = item["card"]
            grp = item["grouped"]
            slug = str(card["slug"])
            all_syns = [str(s) for s in (card.get("synonyms") or [])]
            syns = all_syns[:5]
            extra_syns = len(all_syns) - len(syns)
            syn_more = f" (+{extra_syns:,} more)" if extra_syns > 0 else ""
            syn_html = (
                f'<div class="muted" style="margin-top:var(--s-1);">Also known as: {_e(", ".join(syns))}{syn_more}</div>'
                if syns
                else ""
            )
            mods = [str(m) for m in (card.get("applicable_modalities") or [])]
            mod_html = (
                "".join(f'<span class="obs-tag">{_e(m)}</span> ' for m in mods)
                if mods
                else ""
            )
            n_pap = int(grp["linked_paper_count"])
            n_emp = int(grp["empirical_claim_count"])
            n_int = int(grp["interpretation_claim_count"])
            n_hyp = int(grp["hypothesis_claim_count"])
            rows.append(
                f'      <article class="paper-card">\n'
                f'        <div style="display:flex;justify-content:space-between;gap:var(--s-2);flex-wrap:wrap;align-items:baseline;">\n'
                f'          <h2 style="margin:0;font-size:1.15rem;"><a href="{_e(slug)}/index.html">{_e(card["name"])}</a></h2>\n'
                f'          <code class="code-id">{_e(card["concept_id"])}</code>\n'
                f"        </div>\n"
                f'        <p style="margin:var(--s-2) 0 0;">{_e(card["short_definition"])}</p>\n'
                f"        {syn_html}\n"
                f'        <div style="display:flex;flex-wrap:wrap;gap:var(--s-2);margin-top:var(--s-2);align-items:center;" class="muted">\n'
                f"          {mod_html}\n"
                f"          <span>{n_pap:,} {_plural(n_pap, 'paper')}</span>\n"
                f"          <span>&middot; {n_emp:,} empirical {_plural(n_emp, 'claim')}</span>\n"
                f"          <span>&middot; {n_int:,} {_plural(n_int, 'interpretation')}</span>\n"
                f"          <span>&middot; {n_hyp:,} {_plural(n_hyp, 'hypothesis', 'hypotheses')}</span>\n"
                f"        </div>\n"
                f"      </article>"
            )
        cards_html = "\n".join(rows)

    return (
        '\n    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">\n'
        f"{stats_html}"
        '      <div style="display:grid;gap:var(--s-3);">\n'
        f"{cards_html}\n"
        "      </div>\n"
        "    </section>\n"
    )


def _format_paper_ref(pid: str, viewer_paper_ids: set[str] | None) -> str:
    if viewer_paper_ids is not None and pid in viewer_paper_ids:
        return f'<a href="../../paper/index.html?id={_e(pid)}">{_e(pid)}</a>'
    return f'<code class="code-id">{_e(pid)}</code>'


def _render_claim_panel_rows(
    rows: list[dict[str, Any]],
    *,
    concept_name: str,
    panel_kind: str,
    viewer_paper_ids: set[str] | None,
    empty_text: str,
) -> str:
    if not rows:
        return f'<div class="progress-surface">{_e(empty_text)}</div>'
    blocks: list[str] = []
    for row in rows:
        arrow = " &rarr; " if row["directed"] else " &harr; "
        lhs = concept_name if row["is_outgoing"] else row["other_label"]
        rhs = row["other_label"] if row["is_outgoing"] else concept_name
        if panel_kind == "empirical":
            if row["status"] == "edge" and row["conceptual_tier"] == "operationalized_edge":
                badge = '<span class="obs-tag">Operationalized edge</span>'
            else:
                badge = '<span class="obs-tag">Single-paper claim</span>'
        elif panel_kind == "interpretation":
            badge = '<span class="obs-tag">Theory / Interpretation</span>'
        else:
            badge = '<span class="obs-tag">Hypothesis / Open question</span>'
        oq_badge = (
            ' <span class="obs-tag">Open question</span>'
            if int(row.get("open_question_count") or 0) > 0
            else ""
        )
        ctx_line = f'<div class="muted">{_e(row["context_txt"])}</div>' if row["context_txt"] else ""

        item_html: list[str] = []
        for it in row["items"]:
            pref = _format_paper_ref(it["paper_id"], viewer_paper_ids)
            yr = f' ({_e(it["year"])})' if it.get("year") else ""
            dir_txt = f' &middot; <strong>{_e(it["direction_label"])}</strong>' if it.get("direction_label") else ""
            ctype_txt = f'<span class="obs-tag">{_e(it["claim_type_label"])}</span> '
            quote_block = ""
            if it.get("quote_withheld"):
                quote_block = f'<div class="muted" style="margin-top:var(--s-1);">Quote withheld: {_e(it["quote_withheld"])}</div>'
            elif it.get("quote") and it.get("can_quote", True):
                quote_block = f'<blockquote style="margin:var(--s-1) 0 0;padding-left:var(--s-2);border-left:2px solid var(--line-strong);">&ldquo;{_e(it["quote"])}&rdquo;</blockquote>'

            sup_html = ""
            if panel_kind == "interpretation" and it.get("supporting_claims"):
                sup_parts: list[str] = []
                for sc in it["supporting_claims"]:
                    sc_quote = ""
                    if sc.get("quote_withheld"):
                        sc_quote = f' &mdash; <span class="muted">Quote withheld ({_e(sc["quote_withheld"])})</span>'
                    elif sc.get("quote") and sc.get("can_quote", True):
                        sc_quote = f' &mdash; &ldquo;{_e(sc["quote"])}&rdquo;'
                    sup_parts.append(
                        f'<li><code class="code-id">{_e(sc["claim_id"])}</code>: {_e(sc.get("summary") or sc["claim_id"])}{sc_quote}</li>'
                    )
                sup_html = (
                    '<div style="margin-top:var(--s-1);">'
                    '<div class="muted">Supported by same-paper result claims:</div>'
                    f'<ul style="margin:var(--s-1) 0 0 var(--s-3);">{"".join(sup_parts)}</ul>'
                    "</div>"
                )

            item_html.append(
                f'<div style="margin-top:var(--s-2);padding-top:var(--s-2);border-top:1px solid var(--line);">'
                f'<div>{ctype_txt}{pref}{yr} &middot; <code class="code-id">{_e(it["claim_id"])}</code>{dir_txt}</div>'
                f"{quote_block}"
                f"{sup_html}"
                "</div>"
            )

        blocks.append(
            f'<details class="claim-link-row" open>\n'
            f"  <summary>\n"
            f'    <span class="claim-link-main"><strong>{_e(lhs)}</strong>'
            f'<span class="claim-link-verb">{arrow}{_e(row["predicate_label"])}</span>'
            f'<strong>{_e(rhs)}</strong></span>\n'
            f'    <span class="claim-link-meta">{badge}{oq_badge} &middot; '
            f'{int(row["panel_papers"]):,} {_plural(int(row["panel_papers"]), "paper")}, '
            f'{len(row["items"]):,} {_plural(len(row["items"]), "claim")}</span>\n'
            f"  </summary>\n"
            f'  <div class="claim-link-detail">{ctx_line}{"".join(item_html)}</div>\n'
            f"</details>"
        )
    return "\n".join(blocks)


def render_concept_detail_hero(card: dict[str, Any], grouped: dict[str, Any]) -> str:
    """Render hero section for `/concepts/<slug>/index.html`."""
    mods = [str(m) for m in (card.get("applicable_modalities") or [])]
    mod_html = "".join(f'<span class="obs-tag">{_e(m)}</span> ' for m in mods)
    syns = [str(s) for s in (card.get("synonyms") or [])]
    syn_line = f'<p class="muted" style="margin-top:var(--s-1);">Synonyms: {_e(", ".join(syns))}</p>' if syns else ""
    return (
        '\n    <section class="hero-opening" style="padding-bottom:var(--s-3);">\n'
        '      <p class="eyebrow"><a href="../index.html">&larr; All concepts</a></p>\n'
        f'      <div style="display:flex;flex-wrap:wrap;gap:var(--s-2);align-items:center;">\n'
        f'        <code class="code-id">{_e(card["concept_id"])}</code>\n'
        '        <span class="obs-tag">Accepted</span>\n'
        f"        {mod_html}\n"
        "      </div>\n"
        f'      <h1>{_e(card["name"])}</h1>\n'
        f'      <p class="hero-sub">{_e(card["short_definition"])}</p>\n'
        f"      {syn_line}\n"
        '      <p class="muted" style="margin-top:var(--s-1);">'
        f'{int(grouped["linked_paper_count"]):,} {_plural(int(grouped["linked_paper_count"]), "paper")} &middot; '
        f'{int(grouped["operationalized_edge_count"]):,} operationalized {_plural(int(grouped["operationalized_edge_count"]), "edge")} &middot; '
        f'{int(grouped["interpretation_claim_count"]):,} author {_plural(int(grouped["interpretation_claim_count"]), "interpretation")}'
        "</p>\n"
        "    </section>\n"
    )


def render_concept_detail_body(
    card: dict[str, Any],
    grouped: dict[str, Any],
    *,
    viewer_paper_ids: set[str] | None = None,
) -> str:
    """Render `/concepts/<slug>/index.html` body without exposing `provenance.proposed_by`."""
    sections: list[str] = []

    sources = [s for s in (card.get("sources") or []) if isinstance(s, dict)]
    if sources:
        src_items: list[str] = []
        for src in sources:
            itype = str(src.get("identifier_type") or "").upper()
            ident = str(src.get("identifier") or "")
            yr = src.get("year")
            href = _source_href(src)
            ident_html = (
                f'<a href="{_e(href)}" target="_blank" rel="noopener noreferrer">{_e(itype)}: {_e(ident)}</a>'
                if href
                else f"{_e(itype)}: {_e(ident)}"
            )
            yr_txt = f" ({_e(yr)})" if yr else ""
            src_items.append(f'<li>{_e(src.get("citation") or "")} &mdash; {ident_html}{yr_txt}</li>')
        sections.append(
            '<section class="page-section">\n'
            "  <h2>Canonical sources</h2>\n"
            f'  <ul style="margin:var(--s-2) 0 0 var(--s-3);">{"".join(src_items)}</ul>\n'
            "</section>"
        )

    td = card.get("testable_definition")
    defs = card.get("definitions") or []
    if td or defs:
        def_blocks: list[str] = []
        if isinstance(td, dict):
            if td.get("falsification_criterion"):
                def_blocks.append(
                    "<p><strong>Falsification criterion:</strong> "
                    + _e(td["falsification_criterion"])
                    + "</p>"
                )
            dir_exps = td.get("directional_expectations") or []
            if isinstance(dir_exps, list) and dir_exps:
                exp_lis = "".join(f"<li>{_e(item)}</li>" for item in dir_exps)
                def_blocks.append(
                    f'<div><strong>Directional expectations:</strong><ul style="margin:var(--s-1) 0 0 var(--s-3);">{exp_lis}</ul></div>'
                )
            elif isinstance(dir_exps, str) and dir_exps:
                def_blocks.append("<p><strong>Directional expectations:</strong> " + _e(dir_exps) + "</p>")
            benchmarks = [str(b) for b in (td.get("benchmark_datasets") or [])]
            if benchmarks:
                def_blocks.append(
                    "<p><strong>Benchmark datasets:</strong> " + _e(", ".join(benchmarks)) + "</p>"
                )
        for d in defs:
            if not isinstance(d, dict):
                continue
            d_head_html = " &middot; ".join(
                _e(str(d.get(k) or "")) for k in ("definition_id", "version", "method") if d.get(k)
            )
            sig_ref = f' &middot; Signature: <code class="code-id">{_e(d["signature_ref"])}</code>' if d.get("signature_ref") else ""
            ctrls = [str(c) for c in (d.get("required_controls") or [])]
            ctrl_txt = f' &mdash; Controls: {_e(", ".join(ctrls))}' if ctrls else ""
            def_blocks.append(f'<div class="paper-card"><strong>{d_head_html}</strong>{sig_ref}{ctrl_txt}</div>')
        sections.append(
            '<section class="page-section">\n'
            "  <h2>Operational definition</h2>\n"
            f'  <div style="display:grid;gap:var(--s-2);margin-top:var(--s-2);">{"".join(def_blocks)}</div>\n'
            "</section>"
        )

    sections.append(
        '<section class="page-section">\n'
        "  <h2>1. Empirical / operationalized results</h2>\n"
        '  <p class="muted">Result claims grounded in measurements referencing this concept. Edges require two or more independent papers with empirical result claims.</p>\n'
        f'  <div style="display:grid;gap:var(--s-2);margin-top:var(--s-2);">'
        f'{_render_claim_panel_rows(grouped["empirical_rows"], concept_name=str(card["name"]), panel_kind="empirical", viewer_paper_ids=viewer_paper_ids, empty_text="No empirical result claims recorded for this concept yet.")}'
        "</div>\n"
        "</section>"
    )

    sections.append(
        '<section class="page-section">\n'
        "  <h2>2. Author interpretations &amp; conclusions</h2>\n"
        '  <p class="muted">Discussion and interpretation claims grouped as conceptual backing, linked to their supporting same-paper result claims.</p>\n'
        f'  <div style="display:grid;gap:var(--s-2);margin-top:var(--s-2);">'
        f'{_render_claim_panel_rows(grouped["interpretation_rows"], concept_name=str(card["name"]), panel_kind="interpretation", viewer_paper_ids=viewer_paper_ids, empty_text="No author interpretation claims recorded for this concept yet.")}'
        "</div>\n"
        "</section>"
    )

    sections.append(
        '<section class="page-section">\n'
        "  <h2>3. Hypotheses &amp; open questions</h2>\n"
        '  <p class="muted">Author-proposed hypotheses and open questions naming this concept.</p>\n'
        f'  <div style="display:grid;gap:var(--s-2);margin-top:var(--s-2);">'
        f'{_render_claim_panel_rows(grouped["hypothesis_rows"], concept_name=str(card["name"]), panel_kind="hypothesis", viewer_paper_ids=viewer_paper_ids, empty_text="No hypotheses or open questions recorded for this concept yet.")}'
        "</div>\n"
        "</section>"
    )

    co_entities = grouped.get("co_entities") or []
    facets = grouped.get("context_facets") or {}
    co_parts: list[str] = []
    if co_entities:
        shown_co = co_entities[:24]
        pills = "".join(
            f'<span class="obs-tag">{_e(ce["label"])} ({_e(ce["kind"])}, {int(ce["n_papers"]):,}p)</span> '
            for ce in shown_co
        )
        extra_co = len(co_entities) - len(shown_co)
        more_co = f' <span class="muted">(+{extra_co:,} more)</span>' if extra_co > 0 else ""
        co_parts.append(f"<div>{pills}{more_co}</div>")
    if facets:
        facet_lines = "".join(
            f'<li><strong>{_e(k.replace("_", " "))}:</strong> {_e(", ".join(vals))}</li>'
            for k, vals in facets.items()
        )
        co_parts.append(f'<ul style="margin:var(--s-2) 0 0 var(--s-3);">{facet_lines}</ul>')
    co_parts.append('<p style="margin-top:var(--s-2);"><a href="../../map/index.html">Open in Claims map &rarr;</a></p>')
    sections.append(
        '<section class="page-section">\n'
        "  <h2>Co-occurring entities &amp; contexts</h2>\n"
        f'  <div style="margin-top:var(--s-2);">{"".join(co_parts)}</div>\n'
        "</section>"
    )

    return "\n" + "\n".join(sections) + "\n"
