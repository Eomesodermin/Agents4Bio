"""Registry lookup subcommands (`lookup`, `lookup-taxon`)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

from a4b._cli._common import NOT_A_0_2_PHENOTYPE_ID, CommandSpec
from a4b.registry import Registry
from a4b.schema_v02 import REGISTRY_TYPE_BY_KIND, id_pattern


def _annotate_phenotype_ids(hits: list[dict], pattern: str) -> list[dict]:
    msg = (f"format 0.2 takes only an id matching {pattern} for a phenotype; "
           "take such a term or write the label with no id")
    return [{**h, NOT_A_0_2_PHENOTYPE_ID: msg}
            if h["type"] == "phenotype" and not re.search(pattern, h["id"]) else h for h in hits]


def _matched_synonym(hit: dict, query: str) -> str | None:
    name = str(hit.get("name", ""))
    name_low = name.strip().lower()
    explicit = hit.get("matched_synonym")
    if explicit:
        ms = str(explicit).strip()
        return ms if ms and ms.lower() != name_low else None
    q = query.strip().lower()
    if not q:
        return None
    tid_low = str(hit.get("id", "")).strip().lower()
    if q == tid_low or q == name_low:
        return None
    syns = [str(s) for s in hit.get("synonyms", []) if isinstance(s, str) and str(s).strip()]
    for syn in syns:
        if syn.lower() == q and syn.lower() != name_low:
            return syn
    if name_low.startswith(q) or tid_low.startswith(q):
        return None
    prefix_matches = [s for s in syns if s.lower().startswith(q) and s.lower() != name_low]
    if prefix_matches:
        return min(prefix_matches, key=lambda s: (len(s), s.lower()))
    if q in name_low or q in tid_low:
        return None
    sub_matches = [s for s in syns if q in s.lower() and s.lower() != name_low]
    if sub_matches:
        return min(sub_matches, key=lambda s: (len(s), s.lower()))
    return None


def _format_compact_hit(hit: dict, query: str) -> str:
    line = f"{hit['id']} | {hit['type']} | {hit['name']}"
    matched = _matched_synonym(hit, query)
    if matched:
        line += f" | matched: {matched}"
    return line


def _parse_batch_query(raw_q: str, default_kind: str | None, valid_kinds: set[str]) -> tuple[str | None, str]:
    if ":" in raw_q:
        prefix, rest = raw_q.split(":", 1)
        if prefix in valid_kinds:
            return prefix, rest.strip()
    return default_kind, raw_q


def _resolve_types_arg(types_arg: str, valid_kinds: set[str], valid_kinds_list: list[str]) -> tuple[str, ...]:
    raw_items = [t.strip() for t in types_arg.split(",") if t.strip()]
    if not raw_items:
        raise ValueError("--types must list at least one registry term type")
    if "taxon" in raw_items:
        raise ValueError("kind cannot be taxon; organisms are found with lookup-taxon")
    bad = [t for t in raw_items if t not in valid_kinds]
    if bad:
        raise ValueError(f"kind must be one of {', '.join(valid_kinds_list)}, got {bad[0]!r}")
    return tuple(sorted(set(raw_items)))


def _resolve_lookup_filter(
    kind_spec: str | None,
    default_types: tuple[str, ...] | None,
    valid_kinds: set[str],
    valid_kinds_list: list[str],
) -> str | tuple[str, ...] | None:
    if kind_spec is None:
        return default_types
    if kind_spec == "taxon":
        raise ValueError("kind cannot be taxon; organisms are found with lookup-taxon")
    if kind_spec in REGISTRY_TYPE_BY_KIND:
        mapped = sorted(REGISTRY_TYPE_BY_KIND[kind_spec] & valid_kinds)
        if mapped:
            return mapped[0] if len(mapped) == 1 else tuple(mapped)
        return tuple(sorted(REGISTRY_TYPE_BY_KIND[kind_spec]))
    if kind_spec in valid_kinds:
        return kind_spec
    raise ValueError(f"kind must be one of {', '.join(valid_kinds_list)}, got {kind_spec!r}")


def _resolve_lookup_queries(args: argparse.Namespace) -> list[str]:
    if not args.batch:
        if len(args.queries) != 1:
            raise ValueError("a4b lookup requires exactly one query unless --batch is set")
        return [args.queries[0]]
    if not args.queries or args.queries == ["-"]:
        queries = [line.strip() for line in sys.stdin if line.strip()]
    else:
        queries = [q.strip() for q in args.queries if q.strip()]
    if not queries:
        raise ValueError("a4b lookup --batch requires at least one non-empty query")
    return queries


def _lookup_cmd(args: argparse.Namespace) -> int:
    limit = args.limit if args.limit is not None else (3 if args.compact else 10)
    if limit < 1:
        print("a4b lookup --limit must be at least 1", file=sys.stderr)
        return 2
    try:
        queries = _resolve_lookup_queries(args)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2

    reg = Registry.load(taxonomy_dir=args.taxonomy_dir)
    pattern = id_pattern("phenotype")
    measured_outcome_pattern = id_pattern("measured_outcome")

    if args.kind is not None and args.types is not None:
        print("a4b lookup: --kind and --types cannot be combined", file=sys.stderr)
        return 2

    need_valid_kinds = args.batch or args.kind is not None or args.types is not None
    valid_kinds_list: list[str] = []
    valid_kinds: set[str] = set()
    default_types: tuple[str, ...] | None = None
    if need_valid_kinds:
        valid_kinds_list = reg.term_types()
        valid_kinds = set(valid_kinds_list)
        if args.types is not None:
            try:
                default_types = _resolve_types_arg(args.types, valid_kinds, valid_kinds_list)
            except ValueError as e:
                print(e, file=sys.stderr)
                return 2
        if args.kind is not None:
            try:
                _resolve_lookup_filter(args.kind, None, valid_kinds, valid_kinds_list)
            except ValueError as e:
                print(e, file=sys.stderr)
                return 2

    if args.batch:
        batch_prefixes = valid_kinds | set(REGISTRY_TYPE_BY_KIND)
        query_specs = [(raw_q, *_parse_batch_query(raw_q, args.kind, batch_prefixes)) for raw_q in queries]
    else:
        query_specs = [(queries[0], args.kind, queries[0])]

    batch_results: list[dict] = []
    for raw_q, effective_kind, term in query_specs:
        lookup_kind: str | tuple[str, ...] | None = None
        if need_valid_kinds:
            try:
                lookup_kind = _resolve_lookup_filter(effective_kind, default_types, valid_kinds, valid_kinds_list)
            except ValueError as e:
                print(e, file=sys.stderr)
                return 2
        fetch_limit = (
            max(limit * 4, 25)
            if args.compact and effective_kind in (None, "phenotype", "measured_outcome")
            else limit
        )
        try:
            hits = reg.lookup(term, taxon=args.taxon, limit=fetch_limit, kind=lookup_kind)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        hits = _annotate_phenotype_ids(hits, pattern)
        pending_concepts = (
            reg.lookup_proposed_concepts(term)
            if effective_kind in (None, "concept") and hasattr(reg, "lookup_proposed_concepts")
            else []
        )
        if args.compact:
            valid_hits = [
                h for h in hits
                if NOT_A_0_2_PHENOTYPE_ID not in h
                and (effective_kind != "measured_outcome" or re.search(measured_outcome_pattern, str(h.get("id", ""))))
            ][:limit]
            if args.batch:
                print(f"# {raw_q}")
            if not valid_hits and not pending_concepts:
                print("(no matches)")
            else:
                for h in valid_hits:
                    print(_format_compact_hit(h, term))
                for pc in pending_concepts:
                    print(f"PENDING ({pc['concept_id']}) | concept | {pc['name']} | status: proposed (omit id)")
        elif args.batch:
            entry: dict = {"query": raw_q, "kind": effective_kind, "hits": hits}
            if pending_concepts:
                entry["proposed_concepts"] = [
                    {"concept_id": pc["concept_id"], "name": pc["name"], "status": "proposed", "synonyms": pc.get("synonyms", [])}
                    for pc in pending_concepts
                ]
            batch_results.append(entry)
        else:
            if pending_concepts:
                payload = [
                    *hits,
                    *[
                        {
                            "id": pc["concept_id"],
                            "type": "concept",
                            "name": pc["name"],
                            "synonyms": pc.get("synonyms", []),
                            "status": "proposed",
                            "pending_notice": "Proposed concept card; omit id in claims.yaml and reuse this canonical label.",
                        }
                        for pc in pending_concepts
                    ],
                ]
                print(json.dumps(payload, indent=2))
            else:
                print(json.dumps(hits, indent=2))
            return 0

    if args.batch and not args.compact:
        print(json.dumps(batch_results, indent=2))
    return 0


def _add_lookup(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_lu = sub.add_parser("lookup", help="Fuzzy-search canonical Registry IDs")
    p_lu.add_argument("queries", nargs="*", help="term to search (or multiple queries / '-' for stdin with --batch)")
    p_lu.add_argument("--taxon", default=None)
    p_lu.add_argument("--kind", default=None,
                      help="return only terms for this participant kind or registry type (gene, protein, measured_outcome, "
                           "chemical, disease, anatomy, cell_type, phenotype, complex, cell_line, pathway_or_process, "
                           "cellular_component, assay, trait, ...); organisms are found with lookup-taxon")
    p_lu.add_argument("--types", default=None,
                      help="comma-separated registry term types to filter by (e.g. trait,phenotype,pathway_or_process)")
    p_lu.add_argument("--limit", type=int, default=None,
                      help="maximum candidates per query (default: 10, or 3 with --compact)")
    p_lu.add_argument("--batch", action="store_true",
                      help="look up multiple queries from positional arguments or stdin (one per line) using a "
                           "single registry load; supports optional kind:term prefixes")
    p_lu.add_argument("--compact", action="store_true",
                      help="print concise '<id> | <type> | <name>' lines (default limit 3) and omit phenotype IDs "
                           "refused by format 0.2")
    p_lu.add_argument("--taxonomy-dir", default=None, help="folder holding registry_v1_taxonomy.jsonl.gz (or A4B_TAXONOMY_DIR)")
    return p_lu


def _run_lookup(args: argparse.Namespace) -> int:
    return _lookup_cmd(args)


def _add_lookup_taxon(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_lt = sub.add_parser("lookup-taxon", help="Find an organism by NCBI Taxonomy ID, name or synonym")
    p_lt.add_argument("query")
    p_lt.add_argument("--limit", type=int, default=10)
    p_lt.add_argument("--taxonomy-dir", default=None, help="folder holding registry_v1_taxonomy.jsonl.gz (or A4B_TAXONOMY_DIR)")
    p_lt.add_argument(
        "--online",
        action="store_true",
        help="fall back to NCBI E-utilities over HTTPS when local/cached taxonomy has no match (off by default)",
    )
    return p_lt


def _run_lookup_taxon(args: argparse.Namespace) -> int:
    from a4b.taxonomy_release import (
        TaxonomyOnlineError,
        TaxonomyReleaseError,
        lookup_taxon_online,
        open_cached_taxonomy_db,
    )

    use_explicit_tax = args.taxonomy_dir is not None or bool(os.environ.get("A4B_TAXONOMY_DIR", "").strip())
    tax_db = None
    if use_explicit_tax:
        reg = Registry.load(taxonomy_dir=args.taxonomy_dir)
    else:
        try:
            tax_db = open_cached_taxonomy_db()
        except TaxonomyReleaseError as exc:
            print(f"lookup-taxon failed: {exc}", file=sys.stderr)
            return 2
        reg = Registry.load(taxonomy_db=tax_db) if tax_db is not None else Registry.load()
    try:
        if not args.online:
            print(json.dumps(reg.lookup_taxon(args.query, limit=args.limit), indent=2))
            return 0
        hits = reg.lookup_taxon(args.query, limit=args.limit, emit_notices=False)
        if hits or not args.query.strip():
            for n in hits.notices:
                print(n, file=sys.stderr)
            print(json.dumps(hits, indent=2))
            return 0
        try:
            online_hits = lookup_taxon_online(args.query, limit=args.limit)
        except TaxonomyOnlineError as exc:
            print(f"lookup-taxon --online failed: {exc}", file=sys.stderr)
            return 2
        if not online_hits:
            for n in hits.notices:
                print(n, file=sys.stderr)
        print(json.dumps(online_hits, indent=2))
        return 0
    finally:
        if tax_db is not None:
            tax_db.close()


COMMANDS: dict[str, CommandSpec] = {
    "lookup": (_add_lookup, _run_lookup),
    "lookup-taxon": (_add_lookup_taxon, _run_lookup_taxon),
}
