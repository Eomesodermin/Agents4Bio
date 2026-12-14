"""Paper checking and verification subcommands (`check-paper`, `sentence-locator`, `sentence-hash`, `ground-claims`, `make-verify`, `compare-blind`, `blind-pass`, `check-blind-pass`, `handback-summary`, `cut-paper`, `check-unit`, `check-units`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from a4b import check_paper, paper_check_v02
from a4b._cli._common import CommandSpec, _review_paper_dir
from a4b.verify import generate_verification_pack


def run_check_paper_early(argv: list[str]) -> int:
    return check_paper.main(argv)


def _add_check_paper(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    return sub.add_parser(
        "check-paper",
        help=f"Check a paper entry in format {check_paper.NEWEST}: format, identifiers, quotes against the paper, marks",
    )


def _run_check_paper(args: argparse.Namespace) -> int:
    return 1


def _add_sentence_locator(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_sl = sub.add_parser(
        "sentence-locator",
        help="Print the sentence_sha256 and short_anchor of one sentence of a paper, read from standard input",
    )
    p_sl.add_argument("pmcid")
    p_sl.add_argument("--text", type=Path, default=None, help="the paper's text, as a file; used instead of a fetch")
    p_sl.add_argument(
        "--canonical",
        dest="canonical",
        action="store_true",
        default=True,
        help="apply canonical PDF-vs-HTML normalization (default: on)",
    )
    p_sl.add_argument(
        "--no-canonical",
        dest="canonical",
        action="store_false",
        help="disable canonical PDF-vs-HTML normalization and use legacy normalize_text hashing",
    )
    return p_sl


def _run_sentence_locator(args: argparse.Namespace) -> int:
    return paper_check_v02.print_sentence_locator(args.pmcid, args.text, canonical=args.canonical)


def _add_sentence_hash(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    return sub.add_parser(
        "sentence-hash",
        help="Print canonical PDF/HTML-normalized sentence_sha256 and short_anchor of a sentence on standard input",
    )


def _run_sentence_hash(_args: argparse.Namespace) -> int:
    return paper_check_v02.print_sentence_hash()


def _add_make_verify(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_mv = sub.add_parser("make-verify", help="Generate asymmetric decoy-seeded verification bundle from a staging directory")
    p_mv.add_argument("staging_paper_dir")
    p_mv.add_argument("--allow-public-demo", action="store_true")
    return p_mv


def _run_make_verify(args: argparse.Namespace) -> int:
    bundle, _ = generate_verification_pack(args.staging_paper_dir, allow_public_demo=args.allow_public_demo)
    print(json.dumps(bundle, indent=2))
    return 0


def _add_compare_blind(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_cb = sub.add_parser("compare-blind", help="Compare primary claims.yaml against a blind second-pass claims.yaml")
    p_cb.add_argument("primary_claims_path", help="Path to primary claims.yaml")
    p_cb.add_argument("blind_claims_path", help="Path to blind second-pass claims.yaml")
    p_cb.add_argument("--json", action="store_true", help="Print JSON output")
    return p_cb


def _run_compare_blind(args: argparse.Namespace) -> int:
    from a4b.blind_pass import BlindPassError, compare_claims_files, render_comparison

    try:
        result = compare_claims_files(Path(args.primary_claims_path), Path(args.blind_claims_path))
    except BlindPassError as exc:
        print(f"compare-blind failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, default=str, allow_nan=False) if args.json else render_comparison(result))
    return 0


def _add_blind_pass(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_bp = sub.add_parser(
        "blind-pass",
        help="Create or stage a blind second-pass audit record in blind_passes/<login>.yaml",
    )
    p_bp.add_argument("paper", help="Paper folder or PMCID")
    p_bp.add_argument("--blind-author", required=True, help="GitHub login of the blind second-pass reader")
    p_bp.add_argument("--blind-author-id", type=int, required=True, help="Numeric GitHub user ID of the blind reader")
    p_bp.add_argument(
        "--model",
        required=True,
        help="Model name (ask the person running you if your tool does not tell you; do not write 'undisclosed' or a guess)",
    )
    p_bp.add_argument("--agent", default=None, help="Optional agent harness name")
    p_bp.add_argument(
        "--from-claims",
        type=Path,
        default=None,
        help="Optional candidate blind claims.yaml to package into blind_passes/<login>.yaml",
    )
    p_bp.add_argument("--contributor-id", type=int, default=None, help="Optional numeric GitHub ID of the paper author")
    p_bp.add_argument("--papers-root", default="papers", help="folder holding paper entries (used when PAPER is a PMCID)")
    p_bp.add_argument("--dry-run", action="store_true", help="Validate and compare without writing blind_passes/<login>.yaml")
    p_bp.add_argument("--json", action="store_true", help="Print structured JSON output")
    return p_bp


def _run_blind_pass(args: argparse.Namespace) -> int:
    from a4b.blind_pass import (
        BlindPassError,
        build_blind_pass_record,
        compare_claim_sets,
        load_claims_yaml,
        render_comparison,
        write_blind_pass_record,
    )

    pdir = _review_paper_dir(args.paper, args.papers_root)
    try:
        claims = load_claims_yaml(args.from_claims)["claims"] if args.from_claims is not None else []
        doc = build_blind_pass_record(
            pdir,
            args.blind_author,
            args.blind_author_id,
            args.model,
            claims,
            agent=args.agent,
            contributor_id=args.contributor_id,
        )
        primary_doc = load_claims_yaml(pdir / "claims.yaml")
        comparison = compare_claim_sets(primary_doc, doc)
        out_path = None if args.dry_run else write_blind_pass_record(pdir, doc, contributor_id=args.contributor_id)
    except BlindPassError as exc:
        print(f"blind-pass failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        payload = {
            "paper_id": doc["paper_id"],
            "blind_author": doc["provenance"]["blind_author"],
            "path": str(out_path) if out_path is not None else None,
            "dry_run": bool(args.dry_run),
            "claims_count": len(doc["claims"]),
            "summary": comparison["summary"],
        }
        print(json.dumps(payload, indent=2, default=str, allow_nan=False))
    elif out_path is not None:
        print(out_path)
    else:
        print(render_comparison(comparison))
    return 0


def _add_check_blind_pass(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_cbp = sub.add_parser(
        "check-blind-pass",
        help="Validate a blind_passes/<login>.yaml file and compare it against primary claims; exits 1 on any problem",
    )
    p_cbp.add_argument("blind_pass_file", help="Blind pass file inside papers/<prefix>/<PMCID>/blind_passes/")
    p_cbp.add_argument("--contributor-id", type=int, default=None, help="Optional numeric GitHub ID of the paper author")
    p_cbp.add_argument("--json", action="store_true", help="Print structured JSON output")
    return p_cbp


def _run_check_blind_pass(args: argparse.Namespace) -> int:
    from a4b.blind_pass import BlindPassError, check_blind_pass, compare_blind_pass_file, render_comparison

    bpath = Path(args.blind_pass_file)
    paper_dir = bpath.resolve().parent.parent
    problems = check_blind_pass(paper_dir, bpath, contributor_id=args.contributor_id)
    comparison = None
    if not problems:
        try:
            comparison = compare_blind_pass_file(paper_dir, bpath, contributor_id=args.contributor_id)
        except BlindPassError as exc:
            problems = [str(exc)]
    if args.json:
        summary_only = {"summary": comparison["summary"]} if comparison is not None else None
        print(
            json.dumps(
                {
                    "result": "passed" if not problems else "refused",
                    "errors": problems,
                    "comparison": summary_only,
                },
                indent=2,
                default=str,
                allow_nan=False,
            )
        )
    else:
        for p in problems:
            print(f"ERROR   {p}")
        if not problems and comparison is not None:
            print(render_comparison(comparison))
        print("RESULT: passed" if not problems else f"RESULT: refused ({len(problems)} problem(s))")
    return 1 if problems else 0


def _add_handback_summary(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_hs = sub.add_parser(
        "handback-summary",
        help="Validate relay.jsonl handbacks and count blocked papers by file_ext and repo_domain",
    )
    p_hs.add_argument(
        "--papers-root",
        default="papers",
        help="Root folder containing paper directories with relay.jsonl files (default: papers)",
    )
    p_hs.add_argument("--json", action="store_true", help="Print JSON output")
    return p_hs


def _run_handback_summary(args: argparse.Namespace) -> int:
    from a4b.relay import format_handback_summary, summarize_relay_handbacks

    try:
        summary = summarize_relay_handbacks(args.papers_root)
    except (OSError, ValueError) as exc:
        print(f"handback-summary failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2) if args.json else format_handback_summary(summary))
    return 0


def _add_ground_claims(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_gc = sub.add_parser(
        "ground-claims",
        help="Expand draft sentence_ids, sentence_id, or [S42] references in claims.yaml from <PMCID>.sentences.tsv",
    )
    p_gc.add_argument("paper_dir", type=Path, help="Paper folder containing paper.yaml and claims.yaml")
    src_group = p_gc.add_mutually_exclusive_group()
    src_group.add_argument(
        "--text-cache",
        type=Path,
        default=None,
        help="Text cache folder outside any git repository holding <PMCID>.sentences.tsv (defaults to A4B_TEXT_CACHE)",
    )
    src_group.add_argument(
        "--sentences",
        type=Path,
        default=None,
        help="Explicit path to <PMCID>.sentences.tsv or sentences.tsv outside any git repository",
    )
    p_gc.add_argument("--claims", type=Path, default=None, help="Draft claims.yaml path (default: <paper_dir>/claims.yaml)")
    p_gc.add_argument("--out", type=Path, default=None, help="Output claims.yaml path (default: update input in place)")
    p_gc.add_argument("--dry-run", action="store_true", help="Validate and resolve sentence IDs without writing output")
    p_gc.add_argument("--json", action="store_true", help="Print JSON output")
    return p_gc


def _run_ground_claims(args: argparse.Namespace) -> int:
    from a4b.sentence_grounding import SentenceGroundingError, ground_claims

    try:
        summary = ground_claims(
            args.paper_dir,
            text_cache=args.text_cache,
            sentences_file=args.sentences,
            claims_file=args.claims,
            out_file=args.out,
            dry_run=args.dry_run,
        )
    except (SentenceGroundingError, OSError) as exc:
        print(f"ground-claims failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        mode = " (dry-run)" if summary["dry_run"] else ""
        print(
            f"ground-claims{mode}: grounded {summary['grounded_claims']} claim(s) and "
            f"{summary['grounded_discrepancy_statements']} discrepancy statement(s) "
            f"[{summary['access_status']}] -> {summary['out_path']}"
        )
    return 0


def _add_cut_paper(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_cp = sub.add_parser(
        "cut-paper",
        help="Validate triage.yaml (v0.4) and deterministically cut work units into units.yaml",
    )
    p_cp.add_argument("paper_dir", help="Paper directory containing triage.yaml")
    p_cp.add_argument("--triage", default=None, help="Path to triage.yaml (default: <paper_dir>/triage.yaml)")
    p_cp.add_argument("--out", default=None, help="Output path for units.yaml (default: <paper_dir>/units.yaml)")
    p_cp.add_argument(
        "--merge-existing",
        action="store_true",
        help="Preserve unit progress where unit_id and inputs_digest still match existing units.yaml",
    )
    p_cp.add_argument("--dry-run", action="store_true", help="Preview cut units without writing units.yaml")
    p_cp.add_argument("--validate-only", action="store_true", help="Validate triage.yaml (and existing units.yaml) without writing")
    p_cp.add_argument("--paper-rel", default=None, help="Explicit relative paper path used in canonical done_check commands")
    p_cp.add_argument("--json", action="store_true", help="Print JSON output")
    return p_cp


def _run_cut_paper(args: argparse.Namespace) -> int:
    from a4b.triage import TriageError, cut_paper_file

    try:
        res = cut_paper_file(
            args.paper_dir,
            triage_path=args.triage,
            out_path=args.out,
            merge_existing=args.merge_existing,
            dry_run=args.dry_run,
            validate_only=args.validate_only,
            paper_rel_path=args.paper_rel,
        )
    except (FileExistsError, FileNotFoundError, TriageError, OSError, ValueError) as exc:
        if args.json:
            print(json.dumps({"result": "refused", "error": str(exc)}, indent=2))
        else:
            print(f"cut-paper failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        summary = res["summary"]
        print(
            f"cut-paper {res['status']}: {res['paper_id']} ({summary['total_units']} unit(s)) -> {res['units_path']}"
        )
    return 0


def _add_check_unit(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_cu = sub.add_parser(
        "check-unit",
        help="Verify one work unit from units.yaml against triage.yaml and paper/data artifacts",
    )
    p_cu.add_argument("paper_dir", help="Paper directory containing triage.yaml and units.yaml")
    p_cu.add_argument("--unit", required=True, help="Work unit_id to verify")
    p_cu.add_argument("--units-file", default=None, help="Path to units.yaml (default: <paper_dir>/units.yaml)")
    p_cu.add_argument("--triage-file", default=None, help="Path to triage.yaml (default: <paper_dir>/triage.yaml)")
    p_cu.add_argument("--text", type=Path, default=None, help="Paper text file (used instead of a fetch)")
    p_cu.add_argument("--no-fetch", action="store_true", help="Do not fetch paper text")
    p_cu.add_argument("--verify-licence", action="store_true", help="Verify licence against Europe PMC/PMC mirror")
    p_cu.add_argument("--update-status", action="store_true", help="Atomically record verified status and last_check_digest in units.yaml")
    p_cu.add_argument("--json", action="store_true", help="Print JSON output")
    return p_cu


def _run_check_unit(args: argparse.Namespace) -> int:
    from a4b.triage import check_unit

    res = check_unit(
        args.paper_dir,
        args.unit,
        units_file=args.units_file,
        triage_file=args.triage_file,
        text_file=args.text,
        fetch=not args.no_fetch,
        verify_licence=args.verify_licence,
        update_status=args.update_status,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        for err in res.get("errors") or []:
            print(f"ERROR   {err}")
        for mk in res.get("marks") or []:
            print(f"MARK    {mk['claim_id']}: {mk['mark']}: {mk['sentence']}")
        if res["result"] == "passed":
            for blk in res.get("blocked_auxiliary_units") or []:
                print(f"BLOCKED_AUX {blk['unit_id']}: {blk.get('blocker')}: {blk.get('blocker_detail')}")
            print(f"RESULT: passed ({res['unit_id']})")
        elif res["result"] == "not_checked":
            print(f"RESULT: not checked: {res.get('reason') or 'paper text unavailable'}")
        else:
            print(f"RESULT: refused ({len(res.get('errors') or [])} problem(s))")
    if res["result"] == "passed":
        return 0
    if res["result"] == "not_checked":
        return 2
    return 1


def _add_check_units(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_cus = sub.add_parser(
        "check-units",
        help="Validate triage.yaml and units.yaml cross-consistency, digests, and completion state",
    )
    p_cus.add_argument("paper_dir", help="Paper directory containing triage.yaml and units.yaml")
    p_cus.add_argument("--units-file", default=None, help="Path to units.yaml (default: <paper_dir>/units.yaml)")
    p_cus.add_argument("--triage-file", default=None, help="Path to triage.yaml (default: <paper_dir>/triage.yaml)")
    p_cus.add_argument("--text", type=Path, default=None, help="Paper text file for verifying done slices")
    fetch_group = p_cus.add_mutually_exclusive_group()
    fetch_group.add_argument(
        "--fetch",
        dest="fetch",
        action="store_true",
        default=True,
        help="Fetch paper text when verifying done units without --text (default: on)",
    )
    fetch_group.add_argument("--no-fetch", dest="fetch", action="store_false", help="Do not fetch paper text")
    p_cus.add_argument("--verify-licence", action="store_true", help="Verify licence against Europe PMC/PMC mirror")
    p_cus.add_argument("--allow-open-units", action="store_true", help="Allow open, in_progress, or blocked units (staging mode)")
    p_cus.add_argument("--no-verify-done", action="store_true", help="Skip re-running done unit checks (still checks digests)")
    p_cus.add_argument("--json", action="store_true", help="Print JSON output")
    return p_cus


def _run_check_units(args: argparse.Namespace) -> int:
    from a4b.triage import check_units_dir

    res = check_units_dir(
        args.paper_dir,
        units_file=args.units_file,
        triage_file=args.triage_file,
        text_file=args.text,
        fetch=args.fetch,
        verify_licence=args.verify_licence,
        verify_done=not args.no_verify_done,
        allow_open_units=args.allow_open_units,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        for err in res.get("errors") or []:
            print(f"ERROR   {err}")
        if res["result"] == "passed":
            summary = res.get("summary") or {}
            for blk in summary.get("blocked_units") or []:
                print(
                    f"BLOCKED {blk['unit_id']} ({blk.get('kind') or 'unit'}): "
                    f"{blk.get('blocker')}: {blk.get('blocker_detail')}"
                )
            if summary.get("open_units"):
                print(f"OPEN    {', '.join(summary['open_units'])}")
            if summary.get("in_progress_units"):
                print(f"IN_PROG {', '.join(summary['in_progress_units'])}")
            print(f"RESULT: passed ({summary.get('total_units', 0)} unit(s))")
        else:
            print(f"RESULT: refused ({len(res.get('errors') or [])} problem(s))")
    return 0 if res["result"] == "passed" else 1
COMMANDS: dict[str, CommandSpec] = {
    "check-paper": (_add_check_paper, _run_check_paper),
    "sentence-locator": (_add_sentence_locator, _run_sentence_locator),
    "sentence-hash": (_add_sentence_hash, _run_sentence_hash),
    "make-verify": (_add_make_verify, _run_make_verify),
    "compare-blind": (_add_compare_blind, _run_compare_blind),
    "handback-summary": (_add_handback_summary, _run_handback_summary),
    "ground-claims": (_add_ground_claims, _run_ground_claims),
    "blind-pass": (_add_blind_pass, _run_blind_pass),
    "check-blind-pass": (_add_check_blind_pass, _run_check_blind_pass),
    "cut-paper": (_add_cut_paper, _run_cut_paper),
    "check-unit": (_add_check_unit, _run_check_unit),
    "check-units": (_add_check_units, _run_check_units),
}
