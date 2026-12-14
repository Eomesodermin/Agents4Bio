#!/usr/bin/env python3
"""KAN-160 Concept Card Gate: deterministic checks and auto-merge / owner-review routing for `concepts/*.yaml`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b.concepts import ConceptCardError, load_concept_cards, read_concept_card_file  # noqa: E402
from a4b.grounding import word_runs  # noqa: E402
from a4b.term_proposals import (  # noqa: E402
    TermProposalError,
    assert_no_leaks,
    verify_concept_source,
)

_CONCEPT_PATH_RE = re.compile(r"^concepts/[a-z0-9][a-z0-9_.-]*\.yaml$")


def _card_texts_to_scan(card: dict[str, Any]) -> list[str]:
    texts = [card["name"], card["short_definition"]]
    td = card.get("testable_definition") or {}
    if isinstance(td, dict):
        if isinstance(td.get("falsification_criterion"), str):
            texts.append(td["falsification_criterion"])
        for exp in td.get("directional_expectations") or ():
            if isinstance(exp, str):
                texts.append(exp)
    return texts


def evaluate_concept_pr(
    changed_paths: list[str],
    *,
    concepts_dir: Path,
    base_concepts_dir: Path | None = None,
    repo_root: Path | None = None,
    independent_papers_by_slug: dict[str, set[str]] | None = None,
    proposing_paper_texts: dict[str, str] | None = None,
    verify_sources: bool = True,
    source_texts: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Evaluate changed `concepts/<slug>.yaml` files against Decision #1 automated gate rules."""
    if not changed_paths:
        return {"disposition": "reject", "reasons": ["no changed files"], "cards": []}

    non_concept = [p for p in changed_paths if not _CONCEPT_PATH_RE.fullmatch(p)]
    if non_concept:
        return {
            "disposition": "owner_review",
            "reasons": [f"touches files outside concepts/<slug>.yaml: {', '.join(sorted(non_concept))}"],
            "cards": [],
        }

    # Full-directory uniqueness & schema validation
    try:
        all_cards = load_concept_cards(concepts_dir, repo_root=repo_root)
    except ConceptCardError as exc:
        return {"disposition": "reject", "reasons": [f"concept card validation failed: {exc}"], "cards": []}

    by_filename = {c["filename"]: c for c in all_cards}
    base_by_filename: dict[str, dict[str, Any]] = {}
    if base_concepts_dir is not None and base_concepts_dir.is_dir():
        for bc in load_concept_cards(base_concepts_dir, repo_root=repo_root):
            base_by_filename[bc["filename"]] = bc

    owner_reasons: list[str] = []
    evaluated_cards: list[dict[str, Any]] = []

    for rel in sorted(changed_paths):
        fname = Path(rel).name
        card_path = concepts_dir / fname
        if not card_path.exists():
            return {"disposition": "reject", "reasons": [f"{rel}: deleted concept cards are refused"], "cards": []}
        try:
            card = read_concept_card_file(card_path, repo_root=repo_root)
        except ConceptCardError as exc:
            return {"disposition": "reject", "reasons": [str(exc)], "cards": []}

        card = by_filename.get(fname, card)
        raw_text = card_path.read_text(encoding="utf-8")
        try:
            assert_no_leaks(raw_text, rel, repo_root=repo_root)
        except TermProposalError as exc:
            return {"disposition": "reject", "reasons": [f"{rel}: path-leak check failed: {exc}"], "cards": []}

        if card["status"] == "deprecated":
            owner_reasons.append(f"{rel}: deprecation requires owner review")

        prev = base_by_filename.get(fname)
        is_edit = prev is not None
        if prev is not None:
            if prev["short_definition"] != card["short_definition"] or prev.get("definitions") != card.get("definitions"):
                owner_reasons.append(f"{rel}: edits to short_definition or definitions[] require owner review")

        scan_texts = _card_texts_to_scan(card)
        prov = card.get("provenance") or {}
        prop_pmcid = str(prov.get("proposed_in_paper") or "")
        if proposing_paper_texts and prop_pmcid in proposing_paper_texts:
            p_runs = word_runs(proposing_paper_texts[prop_pmcid], 9, paper=True)
            if p_runs:
                for txt in scan_texts:
                    if txt and (word_runs(txt, 9, paper=False) & p_runs):
                        return {
                            "disposition": "reject",
                            "reasons": [f"{rel}: shares >= 9 consecutive words with proposing paper {prop_pmcid}"],
                            "cards": [],
                        }

        sources = card.get("sources") or []
        if not sources:
            owner_reasons.append(f"{rel}: missing published source metadata")
        for src in sources:
            src_txt = (source_texts or {}).get(str(src.get("identifier") or ""))
            if verify_sources:
                try:
                    ver = verify_concept_source(
                        src,
                        texts_to_scan=scan_texts,
                        source_text=src_txt,
                        fetch_full_text=True,
                    )
                except TermProposalError as exc:
                    return {"disposition": "reject", "reasons": [f"{rel}: source check failed: {exc}"], "cards": []}
                if not ver.get("full_text_checked"):
                    owner_reasons.append(
                        f"{rel}: cited source {src['identifier_type']}:{src['identifier']} is closed-access; full-text originality needs review"
                    )
            elif src_txt and src_txt.strip():
                s_runs = word_runs(src_txt, 9, paper=True)
                if s_runs:
                    for txt in scan_texts:
                        if txt and (word_runs(txt, 9, paper=False) & s_runs):
                            return {
                                "disposition": "reject",
                                "reasons": [f"{rel}: shares >= 9 consecutive words with cited source {src['identifier']}"],
                                "cards": [],
                            }

        papers = set((independent_papers_by_slug or {}).get(card["slug"], set()))
        if prop_pmcid.startswith("PMC") and prop_pmcid != "PMC0000000":
            papers.add(prop_pmcid)
        if not is_edit and len(papers) < 2:
            owner_reasons.append(
                f"{rel}: {len(papers)} independent paper(s) documented (< 2 threshold for auto-merge)"
            )

        evaluated_cards.append({
            "concept_id": card["concept_id"],
            "slug": card["slug"],
            "status": card["status"],
            "independent_paper_count": len(papers),
            "is_edit": is_edit,
        })

    if owner_reasons:
        return {
            "disposition": "owner_review",
            "reasons": owner_reasons,
            "cards": evaluated_cards,
        }
    return {
        "disposition": "auto_merge",
        "reasons": ["all automated concept-card checks and >=2 independent papers satisfied"],
        "cards": evaluated_cards,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--concepts-dir", type=Path, default=REPO_ROOT / "concepts")
    ap.add_argument("--base-concepts-dir", type=Path, default=None)
    ap.add_argument("--changed", nargs="*", default=None, help="Changed repository-relative paths")
    ap.add_argument("--no-verify-sources", action="store_true", help="Skip live CrossRef/EPMC/PubMed network checks")
    ap.add_argument("--independent-papers-json", type=Path, default=None, help="Optional JSON mapping slug -> [PMCID...]")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    changed = list(args.changed or [])
    if not changed and args.concepts_dir.is_dir():
        changed = [f"concepts/{p.name}" for p in sorted(args.concepts_dir.glob("*.yaml"))]

    ind_map: dict[str, set[str]] = {}
    if args.independent_papers_json is not None:
        raw = json.loads(args.independent_papers_json.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            ind_map = {str(k): {str(x) for x in v} for k, v in raw.items() if isinstance(v, list)}

    result = evaluate_concept_pr(
        changed,
        concepts_dir=args.concepts_dir,
        base_concepts_dir=args.base_concepts_dir,
        repo_root=REPO_ROOT,
        independent_papers_by_slug=ind_map,
        verify_sources=not args.no_verify_sources,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"concept_gate: {result['disposition']}")
        for r in result["reasons"]:
            print(f"  - {r}")
    return 1 if result["disposition"] == "reject" else 0


if __name__ == "__main__":
    sys.exit(main())
