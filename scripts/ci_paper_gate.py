#!/usr/bin/env python3
"""Trusted paper gate for Agents for Biology (KAN-187).

Subcommands:
  preflight  Stdlib-only early filter for issue_comment approval events.
  pushbound  Stdlib-only per-account bound on pull_request_target runs, before the gate job starts.
  queue      Stdlib-only queued-PR labelling/commenting and sweep dispatch.
  check      Full trusted paper check (runs in `gate` job on code from main).
  merge      Stdlib + git only re-verification, squash merge, and Pages dispatch.
  report     Stdlib-only label update and hardened sticky comment.

Implementation lives in stdlib-importable internal modules under `scripts/_paper_gate/`.
This entry point re-exports all top-level symbols for backwards compatibility.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# Ensure scripts/ is importable under `python3 -I` (isolated mode) and spec_from_file_location.
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)

from _paper_gate import check as _check  # noqa: E402
from _paper_gate import common as _common  # noqa: E402
from _paper_gate import merge as _merge  # noqa: E402
from _paper_gate import preflight as _preflight  # noqa: E402
from _paper_gate import report as _report  # noqa: E402
from _paper_gate import telemetry as _telemetry  # noqa: E402
from _paper_gate import validation as _validation  # noqa: E402

from _paper_gate.common import (  # noqa: E402
    ACTIVE_RUN_STATUSES,
    ALLOWED_ACCESS_STATUSES,
    API_TIMEOUT_S,
    APP_BOT_EMAIL,
    APP_BOT_ID,
    APP_BOT_LOGIN, APPROVE_RE, B64_RE, BACKPRESSURE_LABEL, BACKTICK_RUN_RE,
    BATCH_CHECK_WORKERS,
    BATCH_JOB_LIMIT_S,
    BATCH_MAX_PAPERS,
    BATCH_MERGE_BRANCH_PREFIX, BISECT_MAX_EXPORT_RUNS, BLIND_PASS_AUTO_MERGE, BLIND_PASS_MAX_FILES,
    BLIND_PASS_PATH_RE, BLIND_PASS_REL_RE, BLIND_PASS_SLOTS, BODY_BLOCKED_RE, BODY_DATASET_RE, BODY_HASH_RE,
    BODY_PAPER_RE, BOT_PR_NUMBER_RE, TITLE_PMC_RE, CHECK_DATASET_SPEC_MEMORY_GB, CHECK_DATASET_SPEC_TIMEOUT_S,
    CHECK_PAPER_TIMEOUT_S,
    CHECKED_CLAIMS_RE,
    CHECKED_REVIEWS_RE,
    CHECKER_STALE_EXACT_PATHS,
    CHECKER_STALE_PREFIXES,
    COMMENT_TRIGGER_MAX_PER_ACTOR_PER_HOUR,
    CONFIRMATION_AUTO_MERGE,
    CONFIRMATION_MAX_FILES,
    CONFIRMATION_PATH_RE,
    CONFIRMATION_REL_RE,
    CONFIRMATION_SLOTS,
    DATA_AUTO_MERGE,
    DATA_PATH_RE,
    DATA_RECEIPT_CAP_PER_DAY,
    DATA_RECEIPT_WINDOW_HOURS,
    EMIT_RESERVE_S,
    DATASET_CONTRAST_REL_RE, DATASET_FIXTURE_REL_RE, DATASET_ID_RE, DATASET_PATH_RE, DATASET_SPEC_AUTO_MERGE,
    ENTRY_FILES, EPMC_MAX_CONCURRENT_REQUESTS, FAILED_LABEL, FileClassification,
    GATE_CONCURRENCY_WINDOW_MINUTES, GATE_CHECK_TIMEOUT_S, GATE_LABELS,
    GHOST_USER_ID, GHOST_USER_LOGIN, GIT_TIMEOUT_S, GITHUB_ACTIONS_BOT_ID, GITHUB_ACTIONS_BOT_LOGIN,
    GateError, GitHubAPI, GitHubHTTPError, HIGH_CONFLICT_MIN_CHECKED_CLAIMS, HIGH_CONFLICT_MIN_RATE,
    HIGH_CONFLICT_MIN_REVIEWERS, LOGIN_RE,
    MAX_BLIND_PASS_YAML_BYTES,
    MAX_CITATIONS,
    MAX_CLAIMS,
    MAX_COMMENT_CHARS,
    MAX_CONCURRENT_GATES_PER_AUTHOR,
    MAX_CONFIRMATION_YAML_BYTES,
    MAX_DATA_YAML_BYTES,
    MAX_FETCH_BLOB_BYTES,
    MAX_FILE_BYTES,
    MAX_INT_TEXT,
    MAX_MERGE_DETAIL_CHARS,
    MAX_PAPER_YAML_LINE_CHARS,
    MAX_PR_BODY_CHARS,
    MAX_PR_COMMITS, MAX_PR_FILES, MAX_OPEN_FAILING_OR_DRAFT_PRS, MAX_OPEN_PR_PAGES, MAX_RECEIPTS_SCANNED,
    MAX_REPRO_YAML_BYTES,
    MAX_REPRODUCTION_FILES,
    MAX_REVIEW_YAML_BYTES,
    MAX_SAMPLE_SHEET_AUDIT_YAML_BYTES,
    MAX_SAMPLE_SHEET_BYTES,
    MAX_STRING_CHARS,
    MAX_SUMMARY_B64_BYTES,
    MAX_YAML_DEPTH,
    MENTION_RE,
    MERGE_ATTEMPTS,
    MERGE_BASE_MODIFIED_ATTEMPTS,
    MERGE_BASE_MODIFIED_BACKOFF_S,
    MERGE_BASE_MODIFIED_TEXT,
    MERGE_RETRY_DEADLINE_S,
    MERGE_STATUS_403, MERGE_STATUS_ALREADY, MERGE_STATUS_BACKPRESSURE, MERGE_STATUS_DUP, MERGE_STATUS_PARTIAL, MERGE_STATUS_STALE,
    MERGE_VERIFY_ATTEMPTS,
    MIN_BISECT_RUN_S,
    NEED_OWNER_SUBTYPES, OpenPRListPageLimitError,
    PAPER_PATH_RE,
    PAPER_VERDICTS,
    PHASE2_RESERVE_S,
    PMCID_LIST_RE,
    PMCID_RE,
    PR_SYNC_ATTEMPTS,
    PUSH_RUNS_PER_PAGE,
    PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR,
    READ_APP_BOT_ID,
    READ_APP_BOT_LOGIN,
    REPO_RE,
    REPRO_PATH_RE,
    REPRO_REL_RE,
    REPRODUCTION_AUTO_MERGE,
    RETRY_STATUSES,
    REVIEW_AUTO_MERGE,
    REVIEW_MAX_AMENDMENTS,
    REVIEW_MAX_FILES,
    REVIEW_PATH_RE,
    REVIEW_REL_RE,
    REVIEW_SLOTS,
    SAMPLE_SHEET_AUDIT_AUTO_MERGE,
    SAMPLE_SHEET_AUDIT_MAX_FILES,
    SAMPLE_SHEET_AUDIT_PATH_RE,
    SAMPLE_SHEET_AUDIT_REL_RE,
    SHA_RE,
    SITE_EXPORT_TIMEOUT_S,
    STALE_MAIN_MARKER_RE,
    STICKY_MARKER,
    SUBMIT_BATCH_BRANCH_PREFIX, SUBMIT_BATCH_ID_RE,
    TRIGGER_RATE_WINDOW_HOURS,
    USER_AGENT,
    VALID_MERGE_STATUSES,
    VALID_VERDICTS,
    WORKER_TERMINATE_GRACE_S,
    _HEX64_RE, _RUN_PR_RE, _YAML_SCALAR_RE, _encode_json_b64, _git, _is_ghost_user, _parse_iso_utc,
    _sanitize_merge_detail, compute_body_hash, decode_summary, encode_summary, is_batch_merge_bot_pr, is_submit_batch_pr,
    validate_epoch_seconds, validate_login, validate_nonneg_int, validate_output_token, validate_pmcid,
    validate_positive_int, validate_repo, validate_sha, write_github_output,
)
from _paper_gate.telemetry import RateLimitTracker, flush_tracker_outputs  # noqa: E402
from _paper_gate.validation import (  # noqa: E402
    FORBIDDEN_EXTRA_CODEPOINTS,
    FORBIDDEN_UNICODE_CATEGORIES,
    MainDuplicateIndex,
    _BATCH_BRANCH_PREFIX, _SUBMIT_BATCH_BRANCH_PREFIX, _SUBMIT_BATCH_MAX_PAPERS, _SUBMIT_BATCH_ID_RE,
    _SUBMIT_PAPER_FOLDER_RE, _SUBMIT_PAPER_TOUCHED_RE, _CALLER_PAPER_FOLDER_RE, _CALLER_PAPER_FILE_RE,
    _CALLER_DATASET_FILE_RE, _BOT_LOGINS, _CLAIM_PMC_PREFIX_RE, _CONTENT_SHA_HINTS,
    _DISALLOWED_TRAILER_ACTOR_IDS, _FOLDER_PATH_RE, _KNOWN_MAINTAINER_IDS, _MAX_CODEOWNERS_BYTES,
    _NOREPLY_ID_RE, _NOREPLY_LOGIN_RE, _REVIEW_RAW_CHANGE_RE, _SSA_DATASET_ID_RE,
    _TRAILER_ANY_A4B_DETECT_RE, _TRAILER_GENERIC_LINE_RE,
    _TRAILER_CONTRIB_DETECT_RE, _TRAILER_CONTRIB_VALID_RE,
    _TRAILER_SOURCE_PR_DETECT_RE, _TRAILER_SOURCE_PR_VALID_RE,
    _TRAILER_SOURCE_SUBMIT_DETECT_RE, _TRAILER_SOURCE_SUBMIT_VALID_RE,
    _TRAILER_SUBMIT_PAPER_DETECT_RE, _TRAILER_SUBMIT_PAPER_VALID_RE,
    _YAML_FORBIDDEN_START_CHARS, _YAML_SPECIAL_PLAIN_RE,
    _advance_flow_depth, _amendment_identity_problems, _amendment_main_side,
    _audit_filename_parts, _blind_pass_identity_problems, _blind_pass_main_side,
    _cached_get_pr, _cached_get_pr_or_none, _cached_list_commit_pulls, _canonical_yaml_value,
    _check_data_provenance_matches_author,
    _check_dataset_file_contributors,
    _checked_reviews_hint,
    _claims_hash_problem,
    _claims_sort_key,
    _claims_sorted,
    _classify_folder_files,
    _classify_folder_remaining,
    _confirmation_identity_problems,
    _confirmation_main_side,
    _cross_check_data_provenance,
    _extract_body_paper_ids,
    _extract_flow_dataset_ids, _extract_flow_mappings_stdlib, _extract_manifest_contributor_sheets_stdlib,
    _extract_paper_ids_yaml,
    _extract_paper_ids_yaml_safe,
    _extract_reader_identity_stdlib, _extract_top_scalar_value,
    _extract_verified_folder_blobs,
    _final_commit_paragraph,
    _flow_brace_delta, _flow_mapping_open_balance, _fresh_blind_pass_count, _fresh_confirmation_count, _fresh_login_dir_count, _fresh_review_count,
    _get_contributor_lookup_memo,
    _has_batch_attribution_trailers, _has_design_b_attribution_trailers, _has_submit_batch_attribution_trailers,
    _is_allowed_dataset_declarative_rel, _is_app_bot_actor, _is_approver, _is_block_scalar_header,
    _is_known_bot_or_ghost_user, _is_safe_dataset_rel_name, _is_valid_submit_paper_folder, _load_codeowners_maintainers,
    _lookup_file_contributors, _lookup_original_contributor,
    _ls_tree_folder, _ls_tree_folder_raw, _main_audit_is_stale, _main_content_sha, _main_regular_blob_shas,
    _match_dataset_entry_path, _match_entry_path, _match_maintainer_email,
    _max_string_len,
    _norm_doi, _pr_label_names, _pr_matches_author,
    _parse_batch_attribution_trailers, _parse_flow_mapping_stdlib,
    _parse_papers_continuation_line,
    _parse_review_changes_raw,
    _parse_yaml_scalar_stdlib,
    _read_commit_message,
    _read_main_samples_sha256,
    _reader_identity_problems,
    _receipt_cap_problem,
    _resolve_commit_contributor, _resolve_commit_contributor_details, _resolve_commit_contributor_id,
    _resolve_direct_maintainer_commit, _resolve_submit_batch_contributor,
    _review_amendment_count,
    _review_fresh_state_sha,
    _review_identity_problems,
    _review_main_side,
    _review_text_is_fresh,
    _sample_sheet_audit_dataset_main_side, _sample_sheet_audit_main_side,
    _scan_quoted_end_stdlib, _scan_yaml_line_quote_aware,
    _self_reproduction_reason,
    _split_mapping_line_stdlib,
    _strip_html_comments_linear, _strip_line_comment_quote_aware, _strip_md_bold_backticks, _strip_yaml_comment_stdlib,
    _submit_batch_touched_paper_folders,
    _top_level_scalar, _unquote_yaml_key_stdlib, _validate_commits_count, _classify_dataset_files,
    _validate_pr_file_list, _validate_rel_in_dataset_folder, _validate_rel_in_folder,
    _validate_single_line_value_stdlib, _verify_bot_batch_pr_obj, _verify_folder_at_base_and_main, build_main_duplicate_index,
    check_batch_body_rules, check_batch_receipt_cap, check_body_rules, check_duplicate_ids_against_index,
    check_dataset_body_rules, check_paper_yaml_line_lengths,
    check_soft_limits,
    claims_content_sha256,
    classify_batch_pr_files,
    classify_pr_files,
    count_receipts_by_id,
    extract_blind_pass_identity_stdlib,
    extract_confirmation_identity_stdlib,
    extract_data_provenance_stdlib,
    extract_experiment_dataset_ids_stdlib,
    extract_paper_ids_regex,
    extract_review_identity_stdlib,
    extract_sample_sheet_audit_identity_stdlib,
    fetch_and_verify_batch_blobs,
    fetch_and_verify_blobs,
    find_duplicate_ids_on_main, find_intrabatch_collisions,
    find_open_failing_or_draft_prs, format_open_pr_cap_reason,
    format_submit_batch_attribution_trailers,
    is_batch_failure_for_pause,
    lookup_original_contributor_id,
    parse_approval_comment,
    parse_submit_batch_attribution_trailers,
    scan_raw_bytes,
    set_checked_claims,
    set_checked_reviews,
    verify_submit_batch_pr_commit,
    yaml_max_depth,
)
from _paper_gate.preflight import (  # noqa: E402
    _comment_rate_exceeded,
    _extract_run_pr_number,
    _filter_recent_runs,
    _gates_ahead,
    _list_pushed_runs,
    _push_rate_exceeded,
    _run_sort_key,
    run_preflight,
    run_pushbound,
)
from _paper_gate.check import (  # noqa: E402
    _DEFAULT_STAGE_AND_CHECK_ENTRY, _WORKER_WORKTREE,
    _amendment_content_problems, _api_supports_list_open_prs, _blind_pass_content_problems,
    _build_completeness_summary, _capture_main_blind_pass_state, _capture_main_review_and_dispute_state,
    _check_author_high_conflict, _check_batch_body_rules, _load_contributor_conflict_stats,
    _check_blind_pass_on_staged_copy,
    _check_confirmation_on_staged_copy,
    _check_review_on_staged_copy,
    _collect_worker_pids,
    _confirmation_content_problems,
    _create_detached_worktree,
    _cross_check_blind_pass_identity,
    _cross_check_confirmation_identity,
    _cross_check_paper_provenance,
    _cross_check_reader_identity,
    _cross_check_review_identity,
    _cross_check_sample_sheet_audit_identity,
    _is_pid_alive,
    _load_web_build_module,
    _main_data_is_replaceable_junk,
    _make_result_record,
    _parse_folder_yaml_blobs,
    _phase1_worker_init,
    _prepare_shared_registry_index,
    _rel_item_path,
    _remove_detached_worktree,
    _restore_staged_folder,
    _review_content_problems,
    _rollup_batch_results,
    _run_phase1_pool,
    _run_phase1_subprocess_checks,
    _run_phase1_worker_task,
    _run_phase2_export_once,
    _run_phase2_with_bisection,
    _run_site_build_dry_run,
    _run_with_export_timeout, _sample_sheet_audit_content_problems, _sparse_suggest_reasons, _stage_and_check_dataset,
    _stage_and_check_entry,
    _stage_env,
    _stage_folder_into_root,
    _terminate_worker_process_groups,
    run_check,
)
from _paper_gate.merge import (  # noqa: E402
    BatchMergeVerification, MainRefreshError, _cleanup_stale_bot_pr, _dispatch_post_merge_workflows,
    _is_checker_stale_path, _is_trusted_bot_pr, _push_bot_branch, _verify_batch_for_merge,
    _verify_folder_rules_on_main, _verify_for_merge, _verify_pr_for_merge, _verify_union_post_merge,
    build_index_only_commit, checker_paths_changed, enforce_merge_batch_reproduction_cap,
    execute_verified_batch_merge, refresh_main_checkout, run_merge,
)
from _paper_gate.report import (  # noqa: E402
    QUEUED_BODY, QUEUED_DONE_BODY, QUEUED_LABEL, QUEUED_MARKER, _FOOTER_MODE_RE, _TABLE_TOKEN_RE,
    _break_mentions, _coerce_summary_int, _coerce_summary_int_list, _find_queued_comment,
    _find_sticky_comment, _format_batch_completeness_note, _format_batch_notes,
    _format_completeness_summary, _is_gate_bot, _is_transient_fail_summary, _newest, _parse_pmcid_set,
    _render_batch_sticky_comment, _safe_fence, _safe_table_token, render_sticky_comment,
    run_queue_job, run_queued_comment, run_report,
)

_SUBMODULES: tuple[types.ModuleType, ...] = (
    _common,
    _validation,
    _preflight,
    _check,
    _merge,
    _report,
)


def _build_symbol_modules() -> dict[str, tuple[types.ModuleType, ...]]:
    owners: dict[str, list[types.ModuleType]] = {}
    for mod in _SUBMODULES:
        for name in mod.__dict__:
            if not (name.startswith("__") and name.endswith("__")):
                owners.setdefault(name, []).append(mod)
    return {name: tuple(mods) for name, mods in owners.items()}


_SYMBOL_MODULES = _build_symbol_modules()


class _GateFacadeModule(types.ModuleType):
    """Propagate facade attribute patches (e.g. pytest monkeypatch) to owning submodules."""

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        for mod in _SYMBOL_MODULES.get(name, ()):
            setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        for mod in _SYMBOL_MODULES.get(name, ()):
            if hasattr(mod, name):
                delattr(mod, name)


# ---------------------------------------------------------------- CLI


@contextmanager
def _outer_gate_timeout(seconds: int):
    if not hasattr(signal, "SIGALRM") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def _on_alarm(_signum: int, _frame: Any) -> None:
        raise GateError(f"paper gate check exceeded outer timeout of {seconds}s")

    prev_handler = signal.getsignal(signal.SIGALRM)
    signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev_handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ci_paper_gate.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preflight")
    p_pre.add_argument("--repo", required=True)
    p_pre.add_argument("--pr", required=True)
    p_pre.add_argument("--comment-id", required=True)
    p_pre.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    p_pre.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    p_pb = sub.add_parser("pushbound")
    p_pb.add_argument("--repo", required=True)
    p_pb.add_argument("--actor", required=True)
    p_pb.add_argument("--author-id", required=True)
    p_pb.add_argument("--queued", required=True, choices=("true", "false"))
    p_pb.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    p_pb.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    p_q = sub.add_parser("queue")
    p_q.add_argument("--repo", required=True)
    p_q.add_argument("--pr", required=True)
    p_q.add_argument("--refused", required=True, choices=("true", "false"))
    p_q.add_argument("--comments", required=True)
    p_q.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    p_chk = sub.add_parser("check")
    p_chk.add_argument("--repo", required=True)
    p_chk.add_argument("--pr", required=True)
    p_chk.add_argument("--event", required=True, choices=("pull_request_target", "issue_comment", "workflow_dispatch"))
    p_chk.add_argument("--expected-sha", default=None)
    p_chk.add_argument("--comment-id", default=None)
    p_chk.add_argument("--repo-root", type=Path, default=Path("."))
    p_chk.add_argument("--verdict-out", default=os.environ.get("A4B_VERDICT_OUT"))
    p_chk.add_argument("--job-start-epoch", default=os.environ.get("JOB_START_EPOCH"))
    p_chk.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    p_chk.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    p_mrg = sub.add_parser("merge")
    p_mrg.add_argument("--repo", required=True)
    p_mrg.add_argument("--pr", required=True)
    p_mrg.add_argument("--checked-sha", required=True)
    p_mrg.add_argument("--event", required=True, choices=("pull_request_target", "issue_comment", "workflow_dispatch"))
    p_mrg.add_argument("--comment-id", default=None)
    p_mrg.add_argument("--repo-root", type=Path, default=Path("."))
    p_mrg.add_argument("--refresh-main", action="store_true")
    p_mrg.add_argument("--checked-claims", default="")
    p_mrg.add_argument("--verdict", default="")
    p_mrg.add_argument("--summary-b64", default="")
    p_mrg.add_argument("--verdict-in", type=Path, default=None)
    p_mrg.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    p_mrg.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    p_rep = sub.add_parser("report")
    p_rep.add_argument("--repo", required=True)
    p_rep.add_argument("--pr", required=True)
    p_rep.add_argument("--verdict", required=True)
    p_rep.add_argument("--checked-sha", required=True)
    p_rep.add_argument("--pmcid", default="")
    p_rep.add_argument("--summary-b64", required=True)
    p_rep.add_argument("--merge-result", default="")
    p_rep.add_argument("--merge-status", default="")
    p_rep.add_argument("--merge-detail", default="")
    p_rep.add_argument("--pages-dispatched", default="")
    p_rep.add_argument("--merged-pmcids", default="")
    p_rep.add_argument("--dropped-pmcids", default="")
    p_rep.add_argument("--bot-pr-number", default="")
    p_rep.add_argument("--merge-sha", default="")
    p_rep.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN")
    api = GitHubAPI(args.repo, token=token)
    tracker = getattr(api, "tracker", None)
    job_label = "gate" if args.cmd == "check" else args.cmd
    if tracker is not None:
        tracker.job_name = job_label

    try:
        if args.cmd == "pushbound":
            author_id = validate_positive_int(args.author_id, "author_id")
            ok = run_pushbound(api, args.actor, author_id=author_id)
            write_github_output(
                args.github_output,
                {"proceed": "true" if ok else "false", "skip_queue": "true" if not ok and args.queued == "true" else "false"},
            )
            return 0

        pr_num = validate_positive_int(args.pr, "pr")

        if args.cmd == "queue":
            run_queue_job(api, pr_num, args.refused == "true", validate_nonneg_int(args.comments, "comments"))
            return 0

        if args.cmd == "preflight":
            cid = validate_positive_int(args.comment_id, "comment_id")
            event_payload: dict[str, Any] | None = None
            event_path = os.environ.get("GITHUB_EVENT_PATH")
            if event_path and Path(event_path).is_file():
                try:
                    loaded = json.loads(Path(event_path).read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        event_payload = loaded
                except (OSError, ValueError):
                    event_payload = None
            ok = run_preflight(api, pr_num, cid, event_payload=event_payload)
            write_github_output(args.github_output, {"proceed": "true" if ok else "false"})
            return 0

        if args.cmd == "check":
            exp_sha = validate_sha(args.expected_sha) if args.expected_sha else None
            cid = validate_positive_int(args.comment_id, "comment_id") if args.comment_id else None
            verdict_out = Path(args.verdict_out) if args.verdict_out else None
            job_start_epoch = (
                validate_epoch_seconds(args.job_start_epoch, "job_start_epoch")
                if args.job_start_epoch not in (None, "")
                else None
            )
            with _outer_gate_timeout(GATE_CHECK_TIMEOUT_S):
                out = run_check(
                    api, args.repo_root.resolve(), pr_num, args.event,
                    expected_sha=exp_sha, comment_id=cid, verdict_out=verdict_out,
                    job_start_epoch=job_start_epoch,
                )
            if out is None:
                return 0
            write_github_output(args.github_output, out)
            return 1 if out["verdict"] == "fail" else 0

        if args.cmd == "merge":
            cid = validate_positive_int(args.comment_id, "comment_id") if args.comment_id else None
            set_checked_claims(args.checked_claims)
            verdict_payload = None
            if args.verdict_in is not None:
                verdict_payload = json.loads(args.verdict_in.read_text(encoding="utf-8"))
                if not isinstance(verdict_payload, dict):
                    raise GateError("verdict-in JSON must be an object")
            out = run_merge(
                api, args.repo_root.resolve(), pr_num, args.checked_sha, args.event,
                comment_id=cid, refresh_main=args.refresh_main,
                github_output=args.github_output,
                verdict=args.verdict or None,
                summary_b64=args.summary_b64 or None,
                verdict_payload=verdict_payload,
            )
            write_github_output(args.github_output, out)
            return 0 if out.get("merged") == "true" else 1

        if args.cmd == "report":
            run_report(
                api,
                pr_num,
                args.verdict,
                args.checked_sha,
                args.pmcid,
                args.summary_b64,
                merge_result=args.merge_result,
                merge_status=args.merge_status,
                merge_detail=args.merge_detail,
                pages_dispatched=args.pages_dispatched,
                merged_pmcids=args.merged_pmcids,
                dropped_pmcids=args.dropped_pmcids,
                bot_pr_number=args.bot_pr_number,
                merge_sha=args.merge_sha,
            )
            return 0

        return 2
    finally:
        if tracker is not None and (args.metrics_out or os.environ.get("GITHUB_STEP_SUMMARY")):
            flush_tracker_outputs(tracker, metrics_out=args.metrics_out)


_self_mod = sys.modules.get(__name__)
if _self_mod is not None and isinstance(_self_mod, types.ModuleType):
    _self_mod.__class__ = _GateFacadeModule


if __name__ == "__main__":
    sys.exit(main())
