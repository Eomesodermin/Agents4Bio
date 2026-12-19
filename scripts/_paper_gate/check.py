"""Full trusted paper gate check subcommand and staged entry verification."""

from __future__ import annotations

from collections.abc import Sequence
import concurrent.futures
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import math
import multiprocessing
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from _paper_gate.common import (
    ALLOWED_ACCESS_STATUSES,
    APP_BOT_LOGIN,
    BATCH_CHECK_WORKERS,
    BATCH_JOB_LIMIT_S,
    BATCH_MAX_PAPERS,
    BISECT_MAX_EXPORT_RUNS,
    CHECK_DATASET_SPEC_MEMORY_GB,
    CHECK_DATASET_SPEC_TIMEOUT_S,
    CHECK_PAPER_TIMEOUT_S,
    DATA_RECEIPT_CAP_PER_DAY,
    DATA_RECEIPT_WINDOW_HOURS,
    EMIT_RESERVE_S,
    ENTRY_FILES,
    FAILED_LABEL,
    FileClassification,
    GateError,
    GitHubAPI,
    HIGH_CONFLICT_MIN_CHECKED_CLAIMS,
    HIGH_CONFLICT_MIN_REVIEWERS,
    MAX_OPEN_FAILING_OR_DRAFT_PRS,
    MAX_YAML_DEPTH,
    MIN_BISECT_RUN_S,
    NEED_OWNER_SUBTYPES,
    OpenPRListPageLimitError,
    PAPER_VERDICTS,
    PHASE2_RESERVE_S,
    SHA_RE,
    SITE_EXPORT_TIMEOUT_S,
    WORKER_TERMINATE_GRACE_S,
    _git,
    _is_ghost_user,
    compute_body_hash,
    encode_summary,
    is_batch_merge_bot_pr,
    is_submit_batch_pr,
    validate_login,
)
from _paper_gate.validation import (
    MainDuplicateIndex,
    _SUBMIT_BATCH_MAX_PAPERS,
    _amendment_identity_problems,
    _amendment_main_side,
    _audit_filename_parts,
    _blind_pass_identity_problems,
    _blind_pass_main_side,
    _check_data_provenance_matches_author,
    _checked_reviews_hint,
    _claims_hash_problem,
    _confirmation_identity_problems,
    _confirmation_main_side,
    _cross_check_data_provenance,
    _cross_check_paper_provenance,
    _extract_paper_ids_yaml_safe,
    _get_contributor_lookup_memo,
    _is_approver,
    _main_content_sha,
    _pr_label_names,
    _review_identity_problems,
    _review_main_side,
    _sample_sheet_audit_main_side,
    _self_reproduction_reason,
    _top_level_scalar,
    _validate_commits_count,
    build_main_duplicate_index,
    check_batch_body_rules,
    check_batch_receipt_cap,
    check_body_rules,
    check_duplicate_ids_against_index,
    check_dataset_body_rules,
    check_paper_yaml_line_lengths,
    check_soft_limits,
    claims_content_sha256,
    classify_batch_pr_files,
    count_receipts_by_id,
    extract_blind_pass_identity_stdlib,
    extract_confirmation_identity_stdlib,
    extract_experiment_dataset_ids_stdlib,
    extract_paper_ids_regex,
    extract_review_identity_stdlib,
    extract_sample_sheet_audit_identity_stdlib,
    fetch_and_verify_batch_blobs,
    fetch_and_verify_blobs,
    find_duplicate_ids_on_main,
    find_intrabatch_collisions,
    find_open_failing_or_draft_prs,
    format_open_pr_cap_reason,
    lookup_original_contributor_id,
    parse_approval_comment,
    scan_raw_bytes,
    verify_submit_batch_pr_commit,
    yaml_max_depth,
)

_WORKER_WORKTREE: Path | None = None


def _stage_env(
    repo_root: Path,
    *,
    extra_env: dict[str, str] | None = None,
    include_github_read_token: bool = True,
) -> dict[str, str]:
    allowed_env_keys = (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "A4B_REGISTRY_INDEX",
        "A4B_TEXT_CACHE",
        "A4B_TAXONOMY_DIR",
        "A4B_EPMC_SEMAPHORE_DIR",
        "A4B_EPMC_MAX_CONCURRENT",
    )
    env = {k: os.environ[k] for k in allowed_env_keys if k in os.environ}
    if include_github_read_token:
        read_token = (
            os.environ.get("A4B_GITHUB_READ_TOKEN")
            or os.environ.get("GITHUB_READ_TOKEN")
            or os.environ.get("GITHUB_TOKEN")
            or os.environ.get("GH_TOKEN")
            or ""
        ).strip()
        if read_token:
            env["A4B_GITHUB_READ_TOKEN"] = read_token
    src_dir = repo_root / "src"
    if not src_dir.is_dir():
        src_dir = Path(__file__).resolve().parents[2] / "src"
    if src_dir.is_dir():
        env["PYTHONPATH"] = str(src_dir)
    if extra_env:
        for k, v in extra_env.items():
            if v:
                env[k] = v
    return env


def _load_web_build_module(repo_root: Path) -> tuple[Any, Path]:
    """Load web/build.py cleanly without mutating sys.path; fall back to this script's checkout for minimal test repos."""
    build_root = repo_root if (repo_root / "web" / "build.py").is_file() else Path(__file__).resolve().parents[2]
    mod_path = build_root / "web" / "build.py"
    if mod_path.is_symlink() or not mod_path.is_file():
        raise FileNotFoundError(f"required site builder missing: {mod_path}")
    mod_key = hashlib.sha256(str(mod_path.resolve()).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_a4b_gate_web_build_{mod_key}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached, build_root
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod, build_root


def _run_site_build_dry_run(
    repo_root: Path,
    export_dir: Path,
    dist_dir: Path,
    release_dir: Path,
) -> None:
    """Dry-run web/build.py's static site builder on the staged export so build-only crashes fail the gate."""
    build_mod, build_root = _load_web_build_module(repo_root)
    meta_path = release_dir / "map_release_meta.json"
    build_mod.build_first_slice(
        export_dir,
        dist_dir,
        repo_root=build_root,
        papers_root=repo_root / "papers",
        map_release_meta=meta_path if meta_path.is_file() else None,
        skip_git_history=True,
    )


def _stage_and_check_dataset(
    repo_root: Path,
    classification: FileClassification,
    raw_blobs: dict[str, bytes],
) -> tuple[dict[str, Any] | None, list[str]]:
    """Stage declarative dataset PR files and run check_dataset_dir + parse_dataset_to_tables + run_models_from_tables + path leaks."""
    import yaml
    from a4b import checker as a4b_checker
    from a4b.dataset_spec import DatasetSpecError
    from a4b.paper_check_v02 import _NoAliasLoader

    docs: dict[str, Any] = {}
    contrasts: dict[str, Any] = {}
    for rel, raw in sorted(raw_blobs.items()):
        if not rel.endswith(".yaml"):
            continue
        try:
            doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
        except Exception as exc:
            return None, [f"{rel}: YAML parse error ({type(exc).__name__}: {exc})"]
        if yaml_max_depth(doc) > MAX_YAML_DEPTH:
            return None, [f"{rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"]
        if rel == "manifest.yaml":
            docs["manifest"] = doc
        elif rel == "dataset_spec.yaml":
            docs["dataset_spec"] = doc
        elif rel.startswith("contrasts/"):
            contrasts[rel] = doc
    if contrasts:
        docs["contrasts"] = contrasts

    manifest = docs.get("manifest")
    spec = docs.get("dataset_spec")
    if not isinstance(manifest, dict) or not isinstance(spec, dict):
        return None, ["manifest.yaml and dataset_spec.yaml must be YAML mappings"]
    if "parser" in manifest or "route_c" in manifest:
        return None, ["declarative dataset manifest.yaml must not contain 'parser' or 'route_c'"]
    if manifest.get("dataset_spec") != "dataset_spec.yaml":
        return None, ["declarative dataset manifest.yaml must set dataset_spec: dataset_spec.yaml"]
    if manifest.get("dataset_id") != classification.dataset_id or spec.get("dataset_id") != classification.dataset_id:
        return None, [f"manifest.yaml and dataset_spec.yaml dataset_id must equal {classification.dataset_id!r}"]

    # Verify every committed data file (samples.tsv, fixtures/*) is explicitly pinned in manifest.sources
    sources_by_name = {
        s.get("local_name"): s
        for s in (manifest.get("sources") or [])
        if isinstance(s, dict) and isinstance(s.get("local_name"), str)
    }
    for rel, raw in sorted(raw_blobs.items()):
        if rel == "samples.tsv":
            src_entry = sources_by_name.get("samples.tsv")
            if not src_entry or src_entry.get("kind") != "contributor_sample_sheet":
                return None, ["samples.tsv must be pinned in manifest.yaml sources with kind: contributor_sample_sheet"]
        elif rel.startswith("fixtures/"):
            fname = rel[len("fixtures/") :]
            src_entry = sources_by_name.get(fname)
            if not src_entry:
                return None, [f"committed fixture {rel!r} is not pinned in manifest.yaml sources"]
        else:
            continue
        actual_sha = hashlib.sha256(raw).hexdigest()
        if src_entry.get("sha256") != actual_sha or src_entry.get("bytes") != len(raw):
            return None, [f"{rel}: sha256/bytes do not match manifest.yaml sources pin"]

    target_dir = repo_root / classification.folder
    backup_dir: Path | None = None
    with tempfile.TemporaryDirectory(prefix="a4b_ds_stage_") as stage_tmp:
        try:
            if target_dir.exists():
                backup_dir = Path(stage_tmp) / "backup"
                shutil.copytree(target_dir, backup_dir)
                shutil.rmtree(target_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            for rel, raw in sorted(raw_blobs.items()):
                dest = target_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)

            res, _ = a4b_checker.check_dataset_dir(
                target_dir,
                repo_root=repo_root,
                static_only=False,
                timeout_seconds=CHECK_DATASET_SPEC_TIMEOUT_S,
                max_memory_gb=CHECK_DATASET_SPEC_MEMORY_GB,
            )
            if not res.passed:
                return None, res.hard_errors

            tables_dir = Path(stage_tmp) / "tables"
            model_out_dir = Path(stage_tmp) / "model_out"
            try:
                tables_rec = a4b_checker.parse_dataset_to_tables(
                    target_dir,
                    tables_dir,
                    repo_root=repo_root,
                    timeout_seconds=CHECK_DATASET_SPEC_TIMEOUT_S,
                    max_memory_gb=CHECK_DATASET_SPEC_MEMORY_GB,
                )
                src_dir = repo_root / "src"
                if not src_dir.is_dir():
                    src_dir = Path(__file__).resolve().parents[2] / "src"
                model_code = (
                    "import json, pathlib, sys; "
                    "sys.path.insert(0, sys.argv[1]); "
                    "from a4b import checker, models; "
                    "rec = models.run_models_from_tables("
                    "sys.argv[2], sys.argv[3], sys.argv[4], checker.hash_tables(sys.argv[3]), repo_root=pathlib.Path(sys.argv[5])"
                    "); "
                    "print(json.dumps(rec))"
                )
                model_proc = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        model_code,
                        str(src_dir),
                        str(target_dir),
                        str(tables_dir),
                        str(model_out_dir),
                        str(repo_root),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=CHECK_PAPER_TIMEOUT_S,
                    env=_stage_env(repo_root, include_github_read_token=False),
                    cwd=str(repo_root),
                )
                if model_proc.returncode != 0:
                    detail = (model_proc.stderr or model_proc.stdout or "").strip().splitlines()
                    msg = detail[-1][:300] if detail else f"exit code {model_proc.returncode}"
                    return None, [f"declarative dataset models failed: {msg}"]
                receipt = json.loads(model_proc.stdout)
            except subprocess.TimeoutExpired:
                return None, [f"declarative dataset models timed out after {CHECK_PAPER_TIMEOUT_S}s"]
            except (DatasetSpecError, a4b_checker.AdapterConfigError, a4b_checker.AdapterExecutionError, ValueError, OSError) as exc:
                return None, [f"declarative dataset pipeline failed: {exc}"]

            if not classification.files_by_name:
                raise GateError("classification.files_by_name is unexpectedly empty for path leak scan")
            written_pr_paths = [target_dir / rel for rel in sorted(classification.files_by_name)]
            leak_script = repo_root / "scripts" / "check_path_leaks.py"
            lp = subprocess.run(
                [sys.executable, "-I", str(leak_script), "--json", "--fail-on-unlisted-skips", *(str(p) for p in written_pr_paths)],
                capture_output=True,
                text=True,
                timeout=60,
                env=_stage_env(repo_root),
                cwd=str(repo_root),
            )
            try:
                lp_out = json.loads(lp.stdout) if lp.stdout.strip() else {}
            except ValueError:
                lp_out = {}
            if (
                lp.returncode != 0
                or lp_out.get("scanned_count") != len(written_pr_paths)
                or lp_out.get("skipped_count") != 0
                or lp_out.get("hits")
            ):
                return None, [
                    f"path leak guard failed (rc={lp.returncode}, scanned={lp_out.get('scanned_count')}, "
                    f"skipped={lp_out.get('skipped_count')}, hits={len(lp_out.get('hits') or [])})"
                ]
            return {"docs": docs, "tables_record": tables_rec, "receipt": receipt}, []
        finally:
            if target_dir.exists():
                shutil.rmtree(target_dir)
            if backup_dir is not None and backup_dir.exists():
                shutil.copytree(backup_dir, target_dir)


def _parse_folder_yaml_blobs(raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any] | None, list[str]]:
    import yaml
    from a4b.paper_check_v02 import _NoAliasLoader

    docs: dict[str, Any] = {}
    repro_docs: dict[str, Any] = {}
    review_docs: dict[str, Any] = {}
    conf_docs: dict[str, Any] = {}
    ssa_docs: dict[str, Any] = {}
    bp_docs: dict[str, Any] = {}
    for rel, raw in sorted(raw_blobs.items()):
        try:
            doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
        except Exception as exc:
            return None, [f"{rel}: YAML parse error ({type(exc).__name__}: {exc})"]
        if yaml_max_depth(doc) > MAX_YAML_DEPTH:
            return None, [f"{rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"]
        if rel == "claims.yaml":
            hash_problem = _claims_hash_problem(raw)
            if hash_problem:
                return None, [hash_problem]
        if rel in ENTRY_FILES:
            docs[rel[:-5]] = doc
        elif rel == "data.yaml":
            docs["data"] = doc
        elif rel.startswith("reproductions/"):
            repro_docs[rel] = doc
        elif rel.startswith("reviews/"):
            review_docs[rel] = doc
        elif rel.startswith("confirmations/"):
            conf_docs[rel] = doc
        elif rel.startswith("sample_sheet_audits/"):
            ssa_docs[rel] = doc
        elif rel.startswith("blind_passes/"):
            bp_docs[rel] = doc
    if repro_docs:
        docs["reproductions"] = repro_docs
    if review_docs:
        docs["reviews"] = review_docs
    if conf_docs:
        docs["confirmations"] = conf_docs
    if ssa_docs:
        docs["sample_sheet_audits"] = ssa_docs
    if bp_docs:
        docs["blind_passes"] = bp_docs
    if not isinstance(docs.get("paper"), dict):
        return None, ["paper.yaml: must be a YAML mapping"]
    return docs, []


def _stage_folder_into_root(
    work_root: Path,
    folder: str,
    raw_blobs: dict[str, bytes],
    backup_parent: Path,
    *,
    include_extras: bool = True,
) -> Path | None:
    target_dir = work_root / folder
    backup_dir: Path | None = None
    if target_dir.exists():
        backup_dir = backup_parent / "backup"
        if backup_dir.exists():
            shutil.rmtree(backup_dir)
        shutil.copytree(target_dir, backup_dir)
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    for name in ENTRY_FILES:
        (target_dir / name).write_bytes(raw_blobs[name])
    if include_extras:
        if "data.yaml" in raw_blobs:
            (target_dir / "data.yaml").write_bytes(raw_blobs["data.yaml"])
        for rel, raw in sorted(raw_blobs.items()):
            if rel.startswith(("reproductions/", "reviews/", "confirmations/", "blind_passes/", "sample_sheet_audits/")):
                dest = target_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
    return backup_dir


def _restore_staged_folder(work_root: Path, folder: str, backup_dir: Path | None) -> None:
    target_dir = work_root / folder
    if target_dir.exists():
        shutil.rmtree(target_dir)
    if backup_dir is not None and backup_dir.exists():
        shutil.copytree(backup_dir, target_dir)


def _run_phase1_subprocess_checks(
    work_root: Path,
    classification: FileClassification,
    raw_blobs: dict[str, bytes],
    *,
    extra_env: dict[str, str] | None = None,
) -> tuple[dict[str, Any], list[str], bool]:
    """Run check-paper, check-data, and check_path_leaks inside `work_root`, restoring `work_root` on exit."""
    target_dir = work_root / classification.folder
    with tempfile.TemporaryDirectory(prefix="a4b_p1_") as p1_tmp:
        backup_dir: Path | None = None
        try:
            backup_dir = _stage_folder_into_root(
                work_root, classification.folder, raw_blobs, Path(p1_tmp), include_extras=False
            )
            env = _stage_env(work_root, extra_env=extra_env, include_github_read_token=False)

            # 1. a4b check-paper --verify-licence --json (core-touching classes only; stage before data.yaml)
            cp_out: dict[str, Any] = {}
            if classification.kind in ("new", "new_with_data", "edit"):
                try:
                    cp = subprocess.run(
                        [sys.executable, "-I", "-m", "a4b.cli", "check-paper", str(target_dir), "--verify-licence", "--json"],
                        capture_output=True,
                        text=True,
                        timeout=CHECK_PAPER_TIMEOUT_S,
                        env=env,
                        cwd=str(work_root),
                    )
                except subprocess.TimeoutExpired:
                    return {}, [f"not checked: check-paper timed out after {CHECK_PAPER_TIMEOUT_S}s"], True

                try:
                    cp_out = json.loads(cp.stdout) if cp.stdout.strip() else {}
                except ValueError:
                    cp_out = {}

                if cp_out.get("result") == "not checked":
                    reason = cp_out.get("reason") or "the paper text could not be fetched"
                    return {"check_paper": cp_out}, [f"not checked: {reason}"], True
                if cp.returncode != 0 or cp_out.get("result") != "passed":
                    errs = [f"{e.get('kind', 'ERR')}: {e.get('message', '')}" for e in (cp_out.get("errors") or [])]
                    if errs:
                        return {"check_paper": cp_out}, errs, False
                    detail = ""
                    for stream in (cp.stderr or "", cp.stdout or ""):
                        lines = [ln.strip() for ln in stream.splitlines() if ln.strip()]
                        if lines:
                            detail = lines[-1][:300]
                            break
                    msg = f"check-paper failed with exit code {cp.returncode}"
                    if detail:
                        msg = f"{msg}: {detail}"
                    return {"check_paper": cp_out}, [msg], False
                if cp_out.get("text_source") != "fetched":
                    return {"check_paper": cp_out}, [f"text_source must be 'fetched', got {cp_out.get('text_source')!r}"], False
                if cp_out.get("identity") != "checked against the article's own identifiers":
                    return {"check_paper": cp_out}, [f"paper identity was not verified: {cp_out.get('identity')!r}"], False
                if cp_out.get("licence") not in ("checked against Europe PMC", "checked against the PMC mirror"):
                    return {"check_paper": cp_out}, [f"paper licence was not verified: {cp_out.get('licence')!r}"], False

            # Stage data.yaml, reproductions/*.yaml, reviews/*.yaml, confirmations/*.yaml and blind_passes/*.yaml after check-paper
            if "data.yaml" in raw_blobs:
                (target_dir / "data.yaml").write_bytes(raw_blobs["data.yaml"])
            for rel, raw in sorted(raw_blobs.items()):
                if rel.startswith(("reproductions/", "reviews/", "confirmations/", "blind_passes/", "sample_sheet_audits/")):
                    dest = target_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(raw)

            # 2. a4b check-data [--verify-sources] --json whenever data.yaml is present
            cd_out: dict[str, Any] = {}
            if "data.yaml" in raw_blobs:
                verify_sources = classification.kind in ("new_with_data", "data_add", "data_edit")
                cd_cmd = [sys.executable, "-I", "-m", "a4b.cli", "check-data", str(target_dir)]
                if verify_sources:
                    cd_cmd.append("--verify-sources")
                cd_cmd.append("--json")
                cd_env = _stage_env(work_root, extra_env=extra_env, include_github_read_token=verify_sources)
                try:
                    cd = subprocess.run(
                        cd_cmd,
                        capture_output=True,
                        text=True,
                        timeout=CHECK_PAPER_TIMEOUT_S,
                        env=cd_env,
                        cwd=str(work_root),
                    )
                except subprocess.TimeoutExpired:
                    return {"check_paper": cp_out}, [f"not checked: check-data timed out after {CHECK_PAPER_TIMEOUT_S}s"], True

                try:
                    cd_out = json.loads(cd.stdout) if cd.stdout.strip() else {}
                except ValueError:
                    cd_out = {}

                if cd_out.get("operator_error"):
                    raise GateError(f"check-data operator error: {cd_out['operator_error']}")
                if cd_out.get("not_checked") is True:
                    reason = cd_out.get("reason") or "Europe PMC could not be reached for source verification"
                    return {"check_paper": cp_out, "check_data": cd_out}, [f"not checked: {reason}"], True
                if cd.returncode != 0 or cd_out.get("passed") is not True:
                    errs = [str(e) for e in (cd_out.get("errors") or [])]
                    if errs:
                        return {"check_paper": cp_out, "check_data": cd_out}, errs, False
                    detail = ""
                    for stream in (cd.stderr or "", cd.stdout or ""):
                        lines = [ln.strip() for ln in stream.splitlines() if ln.strip()]
                        if lines:
                            detail = lines[-1][:300]
                            break
                    msg = f"check-data failed with exit code {cd.returncode}"
                    if detail:
                        msg = f"{msg}: {detail}"
                    return {"check_paper": cp_out, "check_data": cd_out}, [msg], False

            # 3. scripts/check_path_leaks.py on all PR-touched files (no tokens in env)
            if not classification.files_by_name:
                raise GateError("classification.files_by_name is unexpectedly empty for path leak scan")
            pr_rel_paths = sorted(classification.files_by_name)
            written_pr_paths = [target_dir / rel for rel in pr_rel_paths]
            leak_script = work_root / "scripts" / "check_path_leaks.py"
            lp = subprocess.run(
                [sys.executable, "-I", str(leak_script), "--json", "--fail-on-unlisted-skips", *(str(p) for p in written_pr_paths)],
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
                cwd=str(work_root),
            )
            try:
                lp_out = json.loads(lp.stdout) if lp.stdout.strip() else {}
            except ValueError:
                lp_out = {}
            if (
                lp.returncode != 0
                or lp_out.get("scanned_count") != len(written_pr_paths)
                or lp_out.get("skipped_count") != 0
                or lp_out.get("hits")
            ):
                return (
                    {"check_paper": cp_out, "check_data": cd_out},
                    [
                        f"path leak guard failed (rc={lp.returncode}, scanned={lp_out.get('scanned_count')}, "
                        f"skipped={lp_out.get('skipped_count')}, hits={len(lp_out.get('hits') or [])})"
                    ],
                    False,
                )
            return {"check_paper": cp_out, "check_data": cd_out}, [], False
        finally:
            _restore_staged_folder(work_root, classification.folder, backup_dir)


def _run_with_export_timeout(timeout_s: float, fn: Any) -> tuple[str, Any]:
    """Execute `fn()` with SIGALRM on the main thread (or bounded daemon thread off main thread)."""
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "setitimer"):
        class _SiteExportTimeout(BaseException):
            pass

        prev_handler = signal.getsignal(signal.SIGALRM)

        def _on_site_export_alarm(_signum: int, _frame: Any) -> None:
            raise _SiteExportTimeout()

        signal.signal(signal.SIGALRM, _on_site_export_alarm)
        signal.setitimer(signal.ITIMER_REAL, float(timeout_s))
        try:
            return "ok", fn()
        except _SiteExportTimeout:
            return "timeout", None
        except Exception as exc:
            return "error", exc
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0.0)
            signal.signal(signal.SIGALRM, prev_handler)

    worker_err: list[Exception] = []
    worker_res: list[Any] = []

    def _worker() -> None:
        try:
            worker_res.append(fn())
        except Exception as exc:
            worker_err.append(exc)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout=float(timeout_s))
    if t.is_alive():
        return "timeout", None
    if worker_err:
        return "error", worker_err[0]
    return "ok", worker_res[0] if worker_res else None


def _rel_item_path(raw_path: str, root: Path) -> str:
    p = Path(raw_path)
    try:
        return p.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return p.as_posix()


def _capture_main_review_and_dispute_state(
    repo_root: Path,
    existing_classes: Sequence[FileClassification],
) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]]:
    """Capture pre-staging main_invalid_by_folder, main_invalid_conf_by_folder, and main_disputed_by_folder."""
    main_invalid: dict[str, set[str]] = {}
    main_invalid_conf: dict[str, set[str]] = {}
    main_disputed: dict[str, set[str]] = {}
    targets = [cls for cls in existing_classes if (repo_root / cls.folder).exists()]
    if not targets:
        return main_invalid, main_invalid_conf, main_disputed

    from a4b.confirmations import paper_confirmation_verdicts
    from a4b.reviews import contributor_claim_agreement, review_tally
    from a4b.verification import resolve_papers_verification_statuses

    main_history: dict[Path, Any] = {}
    for cls in targets:
        target_dir = (repo_root / cls.folder).resolve()
        only = {target_dir}
        inv_items: list[dict[str, str]] = []
        inv_conf_items: list[dict[str, str]] = []
        contributor_claim_agreement(
            repo_root / "papers", only_dirs=only, invalid_reviews=inv_items, history_cache=main_history,
        )
        review_tally(
            repo_root / "papers", only_dirs=only, invalid_reviews=inv_items, history_cache=main_history,
        )
        paper_confirmation_verdicts(
            repo_root / "papers", only_dirs=only, invalid_confirmations=inv_conf_items,
        )
        main_invalid[cls.folder] = {_rel_item_path(item["path"], repo_root) for item in inv_items}
        main_invalid_conf[cls.folder] = {_rel_item_path(item["path"], repo_root) for item in inv_conf_items}
        if cls.kind == "edit":
            statuses = resolve_papers_verification_statuses(
                repo_root / "papers", repo_root=repo_root, only_dirs=only, history_cache=main_history,
            )
            main_disputed[cls.folder] = {qid for qid, st in statuses.items() if st == "disputed"}
    return main_invalid, main_invalid_conf, main_disputed


def _capture_main_blind_pass_state(
    repo_root: Path,
    existing_classes: Sequence[FileClassification],
) -> dict[str, set[str]]:
    """Capture pre-staging invalid blind pass paths per folder."""
    main_invalid_bp: dict[str, set[str]] = {}
    targets = [cls for cls in existing_classes if (repo_root / cls.folder).exists()]
    if not targets:
        return main_invalid_bp
    from a4b.blind_pass import scan_blind_passes

    for cls in targets:
        target_dir = (repo_root / cls.folder).resolve()
        inv_bp_items: list[dict[str, str]] = []
        scan_blind_passes(
            repo_root / "papers",
            only_dirs={target_dir},
            invalid_blind_passes=inv_bp_items,
            stale_blind_passes=[],
            repo_root=repo_root,
        )
        main_invalid_bp[cls.folder] = {_rel_item_path(item["path"], repo_root) for item in inv_bp_items}
    return main_invalid_bp


def _stage_and_check_entry(
    repo_root: Path,
    classification: FileClassification,
    raw_blobs: dict[str, bytes],
) -> tuple[dict[str, Any] | None, list[str]]:
    """Run check-paper, check-data, check_path_leaks, and site export dry-run on staged main copy."""
    from a4b.normaliser import view_entry
    from a4b.registry import Registry

    docs, parse_errs = _parse_folder_yaml_blobs(raw_blobs)
    if parse_errs or docs is None:
        return None, parse_errs

    target_dir = repo_root / classification.folder
    backup_dir: Path | None = None
    main_invalid: set[str] = set()
    main_invalid_conf: set[str] = set()
    main_invalid_bp: set[str] = set()
    main_disputed: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="a4b_stage_") as stage_tmp:
        try:
            p1_out, p1_errs, p1_not_checked = _run_phase1_subprocess_checks(repo_root, classification, raw_blobs)
            if p1_errs:
                if p1_not_checked:
                    return {"not_checked": True, "docs": docs, **p1_out}, p1_errs
                return None, p1_errs
            cp_out = p1_out.get("check_paper") or {}
            cd_out = p1_out.get("check_data") or {}

            if target_dir.exists():
                inv_map, inv_conf_map, disp_map = _capture_main_review_and_dispute_state(repo_root, [classification])
                main_invalid = inv_map.get(classification.folder, set())
                main_invalid_conf = inv_conf_map.get(classification.folder, set())
                main_disputed = disp_map.get(classification.folder, set())
                main_invalid_bp = _capture_main_blind_pass_state(repo_root, [classification]).get(
                    classification.folder, set()
                )

            backup_dir = _stage_folder_into_root(
                repo_root, classification.folder, raw_blobs, Path(stage_tmp), include_extras=True
            )

            # 4. Dry-run site export: view_entry + incremental export_site_data + SQLite map release build
            export_invalid: list[dict[str, str]] = []
            export_invalid_bp: list[dict[str, str]] = []
            staged_invalid_conf: list[dict[str, str]] = []

            def _run_site_export_dry_run() -> None:
                from a4b.confirmations import paper_confirmation_verdicts

                reg = Registry.load(repo_root)
                view_entry(target_dir, reg=reg, repo_root=repo_root)
                from a4b.compiler import materialize_open_core_views
                from a4b.diseases import VIEWS_REL, load_disease_curies, load_disease_folders
                from a4b.gate_index import CorpusIndex
                from a4b.site import export_site_data

                views_dir = Path(stage_tmp) / "views"
                export_dir = Path(stage_tmp) / "export"
                release_dir = Path(stage_tmp) / "release"
                dist_dir = Path(stage_tmp) / "dist"
                materialize_open_core_views(
                    [repo_root / VIEWS_REL / folder for folder in load_disease_folders(repo_root)], views_dir
                )
                allow_untracked = (
                    {(target_dir / rel).resolve() for rel in classification.files_by_name}
                    if classification.kind == "review_add"
                    else None
                )
                corpus_idx = CorpusIndex.open_or_build(
                    repo_root,
                    reg,
                    exclude_rel_dir=classification.folder,
                    backup_dir=backup_dir,
                )
                try:
                    export_summary = export_site_data(
                        load_disease_curies(repo_root),
                        repo_root / "papers",
                        views_dir,
                        export_dir,
                        reg=reg,
                        release_dir=release_dir,
                        repo_root=repo_root,
                        only_dirs={target_dir.resolve()},
                        allow_untracked_reviews=allow_untracked,
                        corpus_index=corpus_idx,
                        skip_git_history=True,
                    )
                finally:
                    corpus_idx.close()
                paper_confirmation_verdicts(
                    repo_root / "papers",
                    only_dirs={target_dir.resolve()},
                    invalid_confirmations=staged_invalid_conf,
                )
                _run_site_build_dry_run(repo_root, export_dir, dist_dir, release_dir)
                invalid = (export_summary.get("invalid_reviews") if isinstance(export_summary, dict) else None) or []
                export_invalid[:] = invalid
                invalid_bp = (export_summary.get("invalid_blind_passes") if isinstance(export_summary, dict) else None) or []
                export_invalid_bp[:] = invalid_bp
                invalid_bp = (export_summary.get("invalid_blind_passes") if isinstance(export_summary, dict) else None) or []
                export_invalid_bp[:] = invalid_bp

            run_status, run_val = _run_with_export_timeout(float(SITE_EXPORT_TIMEOUT_S), _run_site_export_dry_run)
            if run_status == "timeout":
                return {"not_checked": True, "docs": docs}, [
                    f"not checked: site export dry-run timed out after {SITE_EXPORT_TIMEOUT_S}s"
                ]
            if run_status == "error":
                exc = run_val
                return None, [f"site export dry-run failed ({type(exc).__name__}: {exc})"]

            new_invalid = [
                item for item in export_invalid if _rel_item_path(item["path"], repo_root) not in main_invalid
            ]
            if new_invalid:
                return None, [f"{Path(item['path']).name}: {item['reason']}" for item in new_invalid]
            new_invalid_conf = [
                item for item in staged_invalid_conf if _rel_item_path(item["path"], repo_root) not in main_invalid_conf
            ]
            if new_invalid_conf:
                return None, [f"{Path(item['path']).name}: {item['reason']}" for item in new_invalid_conf]
            new_invalid_bp = [
                item for item in export_invalid_bp if _rel_item_path(item["path"], repo_root) not in main_invalid_bp
            ]
            if new_invalid_bp:
                return None, [f"{Path(item['path']).name}: {item['reason']}" for item in new_invalid_bp]
            existing_invalid = [
                f"{Path(item['path']).name}: {item['reason']}"
                for item in export_invalid
                if _rel_item_path(item["path"], repo_root) in main_invalid
            ]

            if main_disputed:
                from a4b.verification import resolve_papers_verification_statuses

                # Fresh history_cache: main_history predates the staged claims.yaml edit and would miss newly stale reviews.
                staged_statuses = resolve_papers_verification_statuses(
                    repo_root / "papers",
                    repo_root=repo_root,
                    only_dirs={target_dir.resolve()},
                )
                cleared = sorted(qid for qid in main_disputed if staged_statuses.get(qid) != "disputed")
                if cleared:
                    return None, [
                        f"edit would clear disputed status on {', '.join(cleared)}; "
                        "keep the disputed claim id — a dispute stays until a reader re-reviews"
                    ]

            return {
                "docs": docs, "check_paper": cp_out, "check_data": cd_out,
                "existing_invalid_reviews": existing_invalid,
            }, []
        finally:
            _restore_staged_folder(repo_root, classification.folder, backup_dir)


_DEFAULT_STAGE_AND_CHECK_ENTRY = _stage_and_check_entry



def _main_data_is_replaceable_junk(repo_root: Path, folder: str) -> bool:
    src_dir = str(repo_root / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    from a4b.data_tables import check_data_entry

    schema_root = repo_root if (repo_root / "schema" / "data_v0.1").is_dir() else None
    res = check_data_entry(repo_root / folder, repo_root=schema_root)
    return any(
        isinstance(st, dict) and st.get("replaceable_junk") is True
        for st in (res.get("verification_status") or {}).values()
    )



def _cross_check_reader_identity(
    raw_bytes: bytes, parsed_doc: Any, *, label: str, extractor: Any
) -> list[str]:
    """Fail closed if PyYAML (_NoAliasLoader) and the stdlib parser disagree on identity fields."""
    if not isinstance(parsed_doc, dict):
        return [f"{label} must be a YAML mapping"]
    prov = parsed_doc.get("provenance")
    if not isinstance(prov, dict):
        return [f"{label} must contain a provenance mapping"]
    py = {
        "paper_id": parsed_doc.get("paper_id"),
        "reviewer": prov.get("reviewer"),
        "reviewer_id": prov.get("reviewer_id"),
        "claims_sha256": parsed_doc.get("claims_sha256"),
        "claims_content_sha256": parsed_doc.get("claims_content_sha256"),
    }
    for key, want in (
        ("paper_id", str), ("reviewer", str), ("reviewer_id", int), ("claims_sha256", str), ("claims_content_sha256", str),
    ):
        if type(py[key]) is not want:
            return [f"{label} {key} must be a {want.__name__}, got {type(py[key]).__name__}"]
    try:
        std = extractor(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, GateError) as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    if std != py:
        return [f"{label} identity parser mismatch between PyYAML and stdlib parser (PyYAML={py!r}, stdlib={std!r})"]
    return []


def _cross_check_review_identity(raw_bytes: bytes, parsed_doc: Any, *, label: str) -> list[str]:
    if not isinstance(parsed_doc, dict):
        return [f"{label} must be a YAML mapping"]
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    exp_lines = [ln for ln in raw_text.split("\n") if ln.startswith("experiments_sha256:")]
    if len(exp_lines) > 1:
        return [f"{label} duplicate experiments_sha256 key"]
    errs = _cross_check_reader_identity(raw_bytes, parsed_doc, label=label, extractor=extract_review_identity_stdlib)
    if errs:
        return errs
    if "experiments_sha256" in parsed_doc or exp_lines:
        py_exp = parsed_doc.get("experiments_sha256")
        if type(py_exp) is not str:
            return [f"{label} experiments_sha256 must be a str, got {type(py_exp).__name__}"]
        std_exp = _top_level_scalar(raw_text, "experiments_sha256")
        if std_exp != py_exp:
            return [
                f"{label} experiments_sha256 mismatch between PyYAML and stdlib parser "
                f"(PyYAML={py_exp!r}, stdlib={std_exp!r})"
            ]
    return []



def _amendment_content_problems(
    cls: FileClassification, raw_blobs: dict[str, bytes], repo_root: Path, author_id: int, bound_id: int | None,
) -> tuple[list[str], bool]:
    """Parse the amended review safely, hold it to the landed one, then run every check a new review passes."""
    import yaml
    from a4b.paper_check_v02 import _NoAliasLoader

    review_rel = next(iter(cls.files_by_name))
    raw = raw_blobs[review_rel]
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
        old_text = (repo_root / cls.folder / review_rel).read_text(encoding="utf-8")
        old_doc = yaml.load(old_text, Loader=_NoAliasLoader)
    except Exception as exc:
        return [f"{review_rel}: YAML parse error ({type(exc).__name__}: {exc})"], False
    if yaml_max_depth(doc) > MAX_YAML_DEPTH:
        return [f"{review_rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"], False
    problems = _cross_check_review_identity(raw, doc, label=review_rel)
    if problems:
        return problems, False
    problems = _amendment_identity_problems(old_text, raw.decode("utf-8"), label=review_rel, pmcid=cls.pmcid, author_id=author_id)
    claims_raw = raw_blobs["claims.yaml"]
    try:
        content = _main_content_sha(claims_raw)
    except GateError as exc:
        problems.append(f"cannot check the claims hashes: {exc}")
    else:
        if doc["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest() or doc["claims_content_sha256"] != content:
            problems.append("the entry changed after the review: the claims hashes no longer match the claims.yaml on main")
    if any(ln.startswith("experiments_sha256:") for ln in old_text.split("\n")):
        exp_raw = raw_blobs.get("experiments.yaml")
        if exp_raw is None or doc.get("experiments_sha256") != hashlib.sha256(exp_raw).hexdigest():
            problems.append("the entry changed after the review: the experiments hash no longer matches the experiments.yaml on main")

    def claim_ids(d: Any) -> set[str] | None:
        verdicts = d.get("verdicts") if isinstance(d, dict) else None
        if not isinstance(verdicts, list) or not all(isinstance(v, dict) and isinstance(v.get("claim_id"), str) for v in verdicts):
            return None
        return {v["claim_id"] for v in verdicts}

    new_ids, old_ids = claim_ids(doc), claim_ids(old_doc)
    if new_ids is None:
        problems.append(f"{review_rel}: verdicts must be a list of mappings that each name a claim_id")
    elif old_ids is not None and new_ids != old_ids:
        problems.append(
            f"an amendment cannot change the set of claim ids: added {sorted(new_ids - old_ids)}, removed {sorted(old_ids - new_ids)}"
        )
    if problems:
        return problems, False
    return _check_review_on_staged_copy(cls, raw_blobs, bound_id)


def _cross_check_sample_sheet_audit_identity(raw_bytes: bytes, parsed_doc: Any, *, label: str) -> list[str]:
    """Fail closed if PyYAML and the stdlib sample-sheet audit parser disagree on identity/binding fields."""
    errs = _cross_check_data_provenance(raw_bytes, parsed_doc, label=label)
    if errs:
        return errs
    py_ds = parsed_doc.get("dataset_id")
    py_sha = parsed_doc.get("samples_sha256")
    if type(py_ds) is not str:
        return [f"{label} dataset_id must be a string, got {type(py_ds).__name__}"]
    if type(py_sha) is not str:
        return [f"{label} samples_sha256 must be a string, got {type(py_sha).__name__}"]
    try:
        std = extract_sample_sheet_audit_identity_stdlib(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, GateError) as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    if std.get("dataset_id") != py_ds or std.get("samples_sha256") != py_sha:
        return [
            f"{label} dataset/hash parser mismatch between PyYAML and stdlib parser "
            f"(PyYAML={(py_ds, py_sha)!r}, stdlib={(std.get('dataset_id'), std.get('samples_sha256'))!r})"
        ]
    return []


def _sample_sheet_audit_content_problems(
    cls: FileClassification,
    raw_blobs: dict[str, bytes],
    repo_root: Path,
    author_login: str,
    author_id: int,
) -> tuple[list[str], list[str]]:
    """Validate a staged sample_sheet_audits/<login>.yaml receipt and return (fail_problems, flag_reasons)."""
    from a4b.sample_sheet_audit import SampleSheetAuditError, validate_sample_sheet_audit

    ssa_rel = next(iter(cls.files_by_name))
    datasets_dir = repo_root / "datasets"
    datasets_root = datasets_dir if datasets_dir.is_dir() and not datasets_dir.is_symlink() else None
    with tempfile.TemporaryDirectory(prefix="a4b_ssa_") as tmp:
        folder = Path(tmp) / "papers" / cls.shard / cls.pmcid
        for rel, raw in raw_blobs.items():
            dest = folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        try:
            doc = validate_sample_sheet_audit(
                folder,
                folder / ssa_rel,
                datasets_root=None,
                require_pass=True,
            )
        except SampleSheetAuditError as exc:
            return [str(exc)], []

        xcheck_errs = _cross_check_sample_sheet_audit_identity(raw_blobs[ssa_rel], doc, label=ssa_rel)
        if xcheck_errs:
            return xcheck_errs, []

        prov = doc["provenance"]
        id_errs = _check_data_provenance_matches_author(
            doc.get("paper_id"),
            prov.get("contributor"),
            prov.get("contributor_id"),
            label=ssa_rel,
            expected_pmcid=cls.pmcid,
            author_login=author_login,
            author_id=author_id,
        )
        if id_errs:
            return id_errs, []

        ds_id = doc["dataset_id"]
        exp_path = repo_root / cls.folder / "experiments.yaml"
        if exp_path.is_file() and not exp_path.is_symlink():
            std_exp_ids = extract_experiment_dataset_ids_stdlib(exp_path.read_text(encoding="utf-8"))
            if ds_id not in std_exp_ids:
                return [f"{cls.folder}/experiments.yaml does not list dataset_id {ds_id!r}"], []

        ds_dir = (datasets_root / ds_id) if datasets_root is not None else None
        has_ds_dir = ds_dir is not None and (ds_dir.is_dir() or ds_dir.is_symlink())
        if has_ds_dir:
            try:
                validate_sample_sheet_audit(
                    folder,
                    folder / ssa_rel,
                    datasets_root=datasets_root,
                    require_pass=True,
                )
            except SampleSheetAuditError as exc:
                return [str(exc)], []

        flags: list[str] = []
        if not has_ds_dir:
            flags.append(f"{ssa_rel}: dataset {ds_id}/samples.tsv is not on main; owner review")
        return [], flags


def _cross_check_confirmation_identity(raw_bytes: bytes, parsed_doc: Any, *, label: str) -> list[str]:
    return _cross_check_reader_identity(
        raw_bytes, parsed_doc, label=label, extractor=extract_confirmation_identity_stdlib
    )


def _check_confirmation_on_staged_copy(
    cls: FileClassification, raw_blobs: dict[str, bytes], contributor_id: int | None,
) -> tuple[list[str], bool]:
    """Run check_confirmation (plus KAN-268 copy check when non-reuse text can be fetched). Returns (problems, not_checked)."""
    import yaml
    from a4b.confirmations import check_confirmation
    from a4b.paper_check_v02 import _NoAliasLoader, check_entry

    conf_rel = next(iter(cls.files_by_name))
    with tempfile.TemporaryDirectory(prefix="a4b_conf_") as tmp:
        folder = Path(tmp) / "papers" / cls.shard / cls.pmcid
        for rel, raw in raw_blobs.items():
            dest = folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        problems = check_confirmation(
            folder, folder / conf_rel, contributor_id=contributor_id, require_task_coverage=True
        )
        if problems:
            return problems, False
        paper_doc = yaml.load(raw_blobs["paper.yaml"].decode("utf-8"), Loader=_NoAliasLoader)
        access = paper_doc.get("access_status") if isinstance(paper_doc, dict) else None
        if access == "free_to_read_no_reuse":
            cp_out = check_entry(folder, fetch=True)
            if cp_out.get("result") == "not checked":
                reason = cp_out.get("reason") or "the paper text could not be fetched"
                return [f"not checked: {reason}"], True
            if cp_out.get("result") == "refused":
                return [
                    f"{e.get('kind', 'ERR')}: {e.get('message', '')}"
                    for e in (cp_out.get("errors") or [])
                ], False
    return [], False


def _confirmation_content_problems(
    cls: FileClassification, raw_blobs: dict[str, bytes], author_login: str, author_id: int, bound_id: int | None,
) -> tuple[list[str], bool]:
    """Parse the confirmation safely, bind its identity to the event, then validate confirmation + KAN-268 bounds."""
    import yaml
    from a4b.paper_check_v02 import _NoAliasLoader

    conf_rel = next(iter(cls.files_by_name))
    raw = raw_blobs[conf_rel]
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
    except Exception as exc:
        return [f"{conf_rel}: YAML parse error ({type(exc).__name__}: {exc})"], False
    if yaml_max_depth(doc) > MAX_YAML_DEPTH:
        return [f"{conf_rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"], False
    problems = _cross_check_confirmation_identity(raw, doc, label=conf_rel)
    problems += _confirmation_identity_problems(
        raw.decode("utf-8"), label=conf_rel, pmcid=cls.pmcid, author_login=author_login,
        author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
    )
    if problems:
        return problems, False
    return _check_confirmation_on_staged_copy(cls, raw_blobs, bound_id)


def _cross_check_blind_pass_identity(raw_bytes: bytes, parsed_doc: Any, *, label: str) -> list[str]:
    if not isinstance(parsed_doc, dict):
        return [f"{label} must be a YAML mapping"]
    prov = parsed_doc.get("provenance")
    if not isinstance(prov, dict):
        return [f"{label} must contain a provenance mapping"]
    py = {
        "paper_id": parsed_doc.get("paper_id"),
        "blind_author": prov.get("blind_author"),
        "blind_author_id": prov.get("blind_author_id"),
        "claims_sha256": parsed_doc.get("claims_sha256"),
        "claims_content_sha256": parsed_doc.get("claims_content_sha256"),
    }
    for key, want in (
        ("paper_id", str),
        ("blind_author", str),
        ("blind_author_id", int),
        ("claims_sha256", str),
        ("claims_content_sha256", str),
    ):
        if type(py[key]) is not want:
            return [f"{label} {key} must be a {want.__name__}, got {type(py[key]).__name__}"]
    try:
        std = extract_blind_pass_identity_stdlib(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, GateError) as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    if std != py:
        return [f"{label} identity parser mismatch between PyYAML and stdlib parser (PyYAML={py!r}, stdlib={std!r})"]
    return []


def _check_blind_pass_on_staged_copy(
    cls: FileClassification, raw_blobs: dict[str, bytes], contributor_id: int | None,
) -> tuple[list[str], bool]:
    """Run check_blind_pass (plus text grounding / non-reuse copy check when text can be fetched). Returns (problems, not_checked)."""
    import yaml
    from a4b.blind_pass import check_blind_pass
    from a4b.paper_check_v02 import _NoAliasLoader, _identity_problems, check_entry
    from a4b.paper_text import NoFullText, PaperTextError, default_cache_dir, fetch_open_access_record

    bp_rel = next(iter(cls.files_by_name))
    with tempfile.TemporaryDirectory(prefix="a4b_bp_") as tmp:
        folder = Path(tmp) / "papers" / cls.shard / cls.pmcid
        for rel, raw in raw_blobs.items():
            dest = folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        problems = check_blind_pass(folder, folder / bp_rel, contributor_id=contributor_id)
        if problems:
            return problems, False
        paper_doc = yaml.load(raw_blobs["paper.yaml"].decode("utf-8"), Loader=_NoAliasLoader)
        access = paper_doc.get("access_status") if isinstance(paper_doc, dict) else None
        if access == "free_to_read_no_reuse":
            cp_out = check_entry(folder, fetch=True)
            if cp_out.get("result") == "not checked":
                reason = cp_out.get("reason") or "the paper text could not be fetched"
                return [f"not checked: {reason}"], True
            if cp_out.get("result") == "refused":
                return [
                    f"{e.get('kind', 'ERR')}: {e.get('message', '')}"
                    for e in (cp_out.get("errors") or [])
                ], False
        elif access == "open_access_reuse":
            pmcid = (paper_doc.get("pmcid") if isinstance(paper_doc, dict) else None) or cls.pmcid
            try:
                record = fetch_open_access_record(pmcid, default_cache_dir())
            except NoFullText as exc:
                return [
                    f"No full text is available for {pmcid} (PMC mirror or Europe PMC), so blind pass grounding cannot be verified: {exc}"
                ], False
            except PaperTextError as exc:
                return [f"not checked: blind pass grounding could not be verified ({exc})"], True
            mismatches, unverifiable = _identity_problems(paper_doc, record.ids)
            if mismatches:
                return mismatches, False
            if unverifiable:
                return [f"not checked: {unverifiable}"], True
            problems = check_blind_pass(
                folder,
                folder / bp_rel,
                contributor_id=contributor_id,
                verify_grounding=True,
                paper_text=record.text,
            )
            if problems:
                return problems, False
    return [], False


def _blind_pass_content_problems(
    cls: FileClassification, raw_blobs: dict[str, bytes], author_login: str, author_id: int, bound_id: int | None,
) -> tuple[list[str], bool]:
    """Parse the blind pass safely, bind its identity to the event, then validate schema/quotes/non-reuse."""
    import yaml
    from a4b.paper_check_v02 import _NoAliasLoader

    bp_rel = next(iter(cls.files_by_name))
    raw = raw_blobs[bp_rel]
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
    except Exception as exc:
        return [f"{bp_rel}: YAML parse error ({type(exc).__name__}: {exc})"], False
    if yaml_max_depth(doc) > MAX_YAML_DEPTH:
        return [f"{bp_rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"], False
    problems = _cross_check_blind_pass_identity(raw, doc, label=bp_rel)
    problems += _blind_pass_identity_problems(
        raw.decode("utf-8"), label=bp_rel, pmcid=cls.pmcid, author_login=author_login,
        author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
    )
    if problems:
        return problems, False
    return _check_blind_pass_on_staged_copy(cls, raw_blobs, bound_id)


def _check_review_on_staged_copy(
    cls: FileClassification, raw_blobs: dict[str, bytes], contributor_id: int | None,
) -> tuple[list[str], bool]:
    """Run check_review with quote verification on a copy of main's folder plus the new review. Returns (problems, not_checked)."""
    from a4b.paper_text import NoFullText, PaperTextError
    from a4b.reviews import check_review

    review_rel = next(iter(cls.files_by_name))
    with tempfile.TemporaryDirectory(prefix="a4b_review_") as tmp:
        folder = Path(tmp) / "papers" / cls.shard / cls.pmcid
        for rel, raw in raw_blobs.items():
            dest = folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        try:
            problems = check_review(folder, folder / review_rel, contributor_id=contributor_id, verify_quotes=True)
        except NoFullText as exc:
            return [f"No full text is available for {cls.pmcid} (PMC mirror or Europe PMC), so the quotes cannot be verified: {exc}"], False
        except PaperTextError as exc:
            return [f"not checked: quotes could not be verified ({exc})"], True
    return problems, False


def _review_content_problems(
    cls: FileClassification, raw_blobs: dict[str, bytes], author_login: str, author_id: int, bound_id: int | None,
) -> tuple[list[str], bool]:
    """Parse the review safely, bind its identity to the event, then run check_review. Returns (problems, not_checked)."""
    import yaml
    from a4b.paper_check_v02 import _NoAliasLoader

    review_rel = next(iter(cls.files_by_name))
    raw = raw_blobs[review_rel]
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
    except Exception as exc:
        return [f"{review_rel}: YAML parse error ({type(exc).__name__}: {exc})"], False
    if yaml_max_depth(doc) > MAX_YAML_DEPTH:
        return [f"{review_rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"], False
    problems = _cross_check_review_identity(raw, doc, label=review_rel)
    problems += _review_identity_problems(
        raw.decode("utf-8"), label=review_rel, pmcid=cls.pmcid, author_login=author_login,
        author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
        experiments_raw=raw_blobs.get("experiments.yaml"),
    )
    if problems:
        return problems, False
    return _check_review_on_staged_copy(cls, raw_blobs, bound_id)


def _prepare_shared_registry_index(repo_root: Path) -> str | None:
    """Ensure the shared SQLite registry index is built once on clean main and return its path."""
    existing = os.environ.get("A4B_REGISTRY_INDEX", "").strip()
    if existing:
        return existing
    reg_dir = repo_root / "registry"
    seed = reg_dir / "seed_terms.yaml"
    manifest = reg_dir / "registry_v1_sources.yaml"
    if not (manifest.is_file() and seed.is_file()):
        return None
    from a4b.registry import _open_v1, compute_v1_index_plan

    plan = compute_v1_index_plan(reg_dir, seed)
    conn, _ = _open_v1(reg_dir, seed)
    conn.close()
    idx_path = Path(plan["index_path"]).resolve()
    if not idx_path.is_file():
        return None
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    for target in (idx_path.parent, idx_path):
        try:
            st = os.lstat(target)
        except OSError:
            continue
        if (euid is None or st.st_uid == euid) and (st.st_mode & 0o022):
            os.chmod(target, (st.st_mode & 0o777) & ~0o022)
    return str(idx_path)


def _create_detached_worktree(repo_root: Path, dest: Path) -> bool:
    """Create an isolated detached worktree of HEAD (or a clean directory copy for non-git fixtures)."""
    if (repo_root / ".git").exists():
        proc = _git(repo_root, "worktree", "add", "--detach", str(dest), "HEAD", check=False)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise GateError(f"git worktree add failed: {err[:300]}")
        return True
    shutil.copytree(repo_root, dest, ignore=shutil.ignore_patterns("build"))
    return False


def _remove_detached_worktree(repo_root: Path, dest: Path, is_git_wt: bool) -> None:
    if is_git_wt and (repo_root / ".git").exists():
        _git(repo_root, "worktree", "remove", "--force", str(dest), check=False)
        shutil.rmtree(dest, ignore_errors=True)
        _git(repo_root, "worktree", "prune", check=False)
    else:
        shutil.rmtree(dest, ignore_errors=True)


def _phase1_worker_init(wt_queue: Any, pid_dir_str: str, worker_env: dict[str, str]) -> None:
    global _WORKER_WORKTREE
    os.setpgrp()
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    for key, val in worker_env.items():
        if val:
            os.environ[key] = val
    _WORKER_WORKTREE = Path(wt_queue.get())
    pid_file = Path(pid_dir_str) / f"worker_{os.getpid()}.pid"
    pid_file.write_text(f"{os.getpid()}\n", encoding="ascii")


def _run_phase1_worker_task(item: dict[str, Any]) -> dict[str, Any]:
    cls: FileClassification = item["cls"]
    raw_blobs: dict[str, bytes] = item["raw_blobs"]
    author_login: str = item["author_login"]
    author_id: int = item["author_id"]
    review_bound_id: int | None = item.get("review_bound_id")
    conf_bound_id: int | None = item.get("conf_bound_id")
    bp_bound_id: int | None = item.get("bp_bound_id")
    extra_env: dict[str, str] = item.get("worker_env") or {}

    work_root = _WORKER_WORKTREE if _WORKER_WORKTREE is not None else Path(item["repo_root"])
    checked_claims_val: str | None = None

    if cls.kind == "review_add":
        probs, is_nc = _review_content_problems(cls, raw_blobs, author_login, author_id, review_bound_id)
        if probs:
            return {
                "folder": cls.folder,
                "pmcid": cls.pmcid,
                "status": "not_checked" if is_nc else "fail",
                "reasons": probs,
            }
        claims_blob = raw_blobs["claims.yaml"]
        checked_claims_val = f"{hashlib.sha256(claims_blob).hexdigest()}:{claims_content_sha256(claims_blob)}"
    elif cls.kind == "review_amend":
        probs, is_nc = _amendment_content_problems(cls, raw_blobs, work_root, author_id, review_bound_id)
        if probs:
            return {
                "folder": cls.folder,
                "pmcid": cls.pmcid,
                "status": "not_checked" if is_nc else "fail",
                "reasons": probs,
            }
        claims_blob = raw_blobs["claims.yaml"]
        checked_claims_val = f"{hashlib.sha256(claims_blob).hexdigest()}:{claims_content_sha256(claims_blob)}"
    elif cls.kind == "confirmation_add":
        probs, is_nc = _confirmation_content_problems(cls, raw_blobs, author_login, author_id, conf_bound_id)
        if probs:
            return {
                "folder": cls.folder,
                "pmcid": cls.pmcid,
                "status": "not_checked" if is_nc else "fail",
                "reasons": probs,
            }
        claims_blob = raw_blobs["claims.yaml"]
        checked_claims_val = f"{hashlib.sha256(claims_blob).hexdigest()}:{claims_content_sha256(claims_blob)}"
    elif cls.kind == "blind_pass_add":
        probs, is_nc = _blind_pass_content_problems(cls, raw_blobs, author_login, author_id, bp_bound_id)
        if probs:
            return {
                "folder": cls.folder,
                "pmcid": cls.pmcid,
                "status": "not_checked" if is_nc else "fail",
                "reasons": probs,
            }
        claims_blob = raw_blobs["claims.yaml"]
        checked_claims_val = f"{hashlib.sha256(claims_blob).hexdigest()}:{claims_content_sha256(claims_blob)}"

    docs, parse_errs = _parse_folder_yaml_blobs(raw_blobs)
    if parse_errs or docs is None:
        return {
            "folder": cls.folder,
            "pmcid": cls.pmcid,
            "status": "fail",
            "reasons": parse_errs,
            "checked_claims": checked_claims_val,
        }

    p1_out, p1_errs, p1_nc = _run_phase1_subprocess_checks(work_root, cls, raw_blobs, extra_env=extra_env)
    if p1_errs:
        return {
            "folder": cls.folder,
            "pmcid": cls.pmcid,
            "status": "not_checked" if p1_nc else "fail",
            "reasons": p1_errs,
            "docs": docs,
            **p1_out,
            "checked_claims": checked_claims_val,
        }
    return {
        "folder": cls.folder,
        "pmcid": cls.pmcid,
        "status": "ok",
        "reasons": [],
        "docs": docs,
        **p1_out,
        "checked_claims": checked_claims_val,
    }


def _collect_worker_pids(pid_dir: Path, pool: Any) -> set[int]:
    pids: set[int] = set()
    if pid_dir.is_dir():
        for pf in pid_dir.glob("worker_*.pid"):
            try:
                val = int(pf.read_text(encoding="ascii").strip())
                if val > 0:
                    pids.add(val)
            except (OSError, ValueError):
                pass
    procs = getattr(pool, "_processes", None)
    if isinstance(procs, dict):
        for pid in procs:
            if isinstance(pid, int) and pid > 0:
                pids.add(pid)
    return pids


def _is_pid_alive(pid: int) -> bool:
    try:
        reaped, _ = os.waitpid(pid, os.WNOHANG)
        if reaped == pid:
            return False
    except ChildProcessError:
        pass
    except OSError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_worker_process_groups(pids: set[int], *, grace_s: float = WORKER_TERMINATE_GRACE_S) -> None:
    """Terminate worker process groups with SIGTERM, wait up to `grace_s`, then SIGKILL any survivors."""
    my_pid = os.getpid()
    my_pgid = os.getpgrp()
    targets: list[tuple[int, int]] = []
    for pid in sorted(pids):
        if pid <= 0 or pid == my_pid:
            continue
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            continue
        except OSError:
            pgid = pid
        if pgid == my_pgid:
            continue
        targets.append((pid, pgid))

    if not targets:
        return

    for pid, pgid in targets:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

    deadline = time.monotonic() + max(0.0, grace_s)
    alive = [item for item in targets if _is_pid_alive(item[0])]
    while alive and time.monotonic() < deadline:
        time.sleep(0.05)
        alive = [item for item in alive if _is_pid_alive(item[0])]

    for pid, pgid in alive:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        _is_pid_alive(pid)


def _run_phase1_pool(
    repo_root: Path,
    work_items: Sequence[dict[str, Any]],
    *,
    work_tmp: Path,
    worker_env: dict[str, str],
    phase1_cutoff: float,
    max_workers: int = BATCH_CHECK_WORKERS,
) -> dict[str, dict[str, Any]]:
    """Run Phase-1 per-paper checks in isolated detached worktrees with active deadline termination."""
    results: dict[str, dict[str, Any]] = {}
    if not work_items:
        return results
    if time.monotonic() >= phase1_cutoff:
        for item in work_items:
            cls = item["cls"]
            results[cls.folder] = {
                "folder": cls.folder,
                "pmcid": cls.pmcid,
                "status": "not_checked",
                "reasons": ["batch Phase-1 deadline reached before check completed"],
            }
        return results

    num_workers = max(1, min(max_workers, len(work_items)))
    mp_methods = multiprocessing.get_all_start_methods()
    mp_ctx = multiprocessing.get_context("fork" if "fork" in mp_methods else mp_methods[0])
    wt_queue = mp_ctx.SimpleQueue()
    pid_dir = work_tmp / "pids"
    pid_dir.mkdir(parents=True, exist_ok=True)

    created_worktrees: list[tuple[Path, bool]] = []
    pool: concurrent.futures.ProcessPoolExecutor | None = None
    try:
        for i in range(num_workers):
            wt_path = work_tmp / f"worker_{i}"
            is_git_wt = _create_detached_worktree(repo_root, wt_path)
            created_worktrees.append((wt_path, is_git_wt))
            wt_queue.put(str(wt_path))

        pool = concurrent.futures.ProcessPoolExecutor(
            max_workers=num_workers,
            mp_context=mp_ctx,
            initializer=_phase1_worker_init,
            initargs=(wt_queue, str(pid_dir), worker_env),
        )
        fut_to_cls: dict[concurrent.futures.Future[dict[str, Any]], FileClassification] = {
            pool.submit(_run_phase1_worker_task, item): item["cls"] for item in work_items
        }
        pending = set(fut_to_cls)

        while pending:
            remaining = phase1_cutoff - time.monotonic()
            if remaining <= 0:
                break
            done, pending = concurrent.futures.wait(
                pending,
                timeout=remaining,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for fut in done:
                cls = fut_to_cls[fut]
                try:
                    results[cls.folder] = fut.result()
                except (GateError, KeyboardInterrupt):
                    raise
                except (BrokenProcessPool, SystemExit, Exception) as exc:
                    is_nc = isinstance(exc, (BrokenProcessPool, SystemExit))
                    if isinstance(exc, SystemExit) and time.monotonic() < phase1_cutoff:
                        reason = f"Phase-1 worker exited unexpectedly (SystemExit: {exc.code})"
                    elif is_nc:
                        reason = "batch Phase-1 deadline reached before check completed"
                    else:
                        reason = f"Phase-1 worker failed ({type(exc).__name__}: {exc})"
                    results[cls.folder] = {
                        "folder": cls.folder,
                        "pmcid": cls.pmcid,
                        "status": "not_checked" if is_nc else "fail",
                        "reasons": [reason],
                    }

        if pending:
            for fut in pending:
                fut.cancel()
            pids = _collect_worker_pids(pid_dir, pool)
            _terminate_worker_process_groups(pids)
            for fut in pending:
                cls = fut_to_cls[fut]
                if fut.done() and not fut.cancelled():
                    try:
                        results[cls.folder] = fut.result()
                        continue
                    except (GateError, KeyboardInterrupt):
                        raise
                    except (BrokenProcessPool, SystemExit, Exception):
                        pass
                results[cls.folder] = {
                    "folder": cls.folder,
                    "pmcid": cls.pmcid,
                    "status": "not_checked",
                    "reasons": ["batch Phase-1 deadline reached before check completed"],
                }
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
        for wt_path, is_git_wt in created_worktrees:
            _remove_detached_worktree(repo_root, wt_path, is_git_wt)

    return results


def _run_phase2_export_once(
    phase2_root: Path,
    subset: Sequence[FileClassification],
    raw_blobs_by_folder: dict[str, dict[str, bytes]],
    *,
    corpus_idx: Any,
    reg: Any,
    main_invalid_by_folder: dict[str, set[str]],
    main_invalid_conf_by_folder: dict[str, set[str]],
    main_disputed_by_folder: dict[str, set[str]],
    timeout_s: int,
    main_invalid_bp_by_folder: dict[str, set[str]] | None = None,
) -> tuple[str, dict[str, list[str]], list[str]]:
    """Stage `subset` into `phase2_root`, run incremental export dry-run under `timeout_s`, and restore."""
    from a4b.normaliser import view_entry
    from a4b.registry import Registry

    with tempfile.TemporaryDirectory(prefix="a4b_p2_run_") as p2_tmp:
        p2_tmp_path = Path(p2_tmp)
        backups: list[tuple[str, Path | None]] = []
        try:
            for idx, cls in enumerate(subset):
                bparent = p2_tmp_path / f"b_{idx}"
                bparent.mkdir(parents=True, exist_ok=True)
                bdir = _stage_folder_into_root(
                    phase2_root, cls.folder, raw_blobs_by_folder[cls.folder], bparent, include_extras=True
                )
                backups.append((cls.folder, bdir))

            export_invalid: list[dict[str, str]] = []
            export_invalid_bp: list[dict[str, str]] = []
            staged_invalid_conf: list[dict[str, str]] = []

            def _do_export() -> None:
                from a4b.compiler import materialize_open_core_views
                from a4b.confirmations import paper_confirmation_verdicts
                from a4b.diseases import VIEWS_REL, load_disease_curies, load_disease_folders
                from a4b.site import export_site_data

                reg_use = reg if reg is not None else Registry.load(phase2_root)
                for cls in subset:
                    view_entry(phase2_root / cls.folder, reg=reg_use, repo_root=phase2_root)

                views_dir = p2_tmp_path / "views"
                export_dir = p2_tmp_path / "export"
                release_dir = p2_tmp_path / "release"
                dist_dir = p2_tmp_path / "dist"
                materialize_open_core_views(
                    [phase2_root / VIEWS_REL / folder for folder in load_disease_folders(phase2_root)], views_dir
                )
                only_dirs = {(phase2_root / cls.folder).resolve() for cls in subset}
                allow_untracked = {
                    (phase2_root / cls.folder / rel).resolve()
                    for cls in subset
                    if cls.kind == "review_add"
                    for rel in cls.files_by_name
                } or None

                export_summary = export_site_data(
                    load_disease_curies(phase2_root),
                    phase2_root / "papers",
                    views_dir,
                    export_dir,
                    reg=reg_use,
                    release_dir=release_dir,
                    repo_root=phase2_root,
                    only_dirs=only_dirs,
                    allow_untracked_reviews=allow_untracked,
                    corpus_index=corpus_idx,
                    skip_git_history=True,
                )
                paper_confirmation_verdicts(
                    phase2_root / "papers",
                    only_dirs=only_dirs,
                    invalid_confirmations=staged_invalid_conf,
                )
                _run_site_build_dry_run(phase2_root, export_dir, dist_dir, release_dir)
                invalid = (export_summary.get("invalid_reviews") if isinstance(export_summary, dict) else None) or []
                export_invalid[:] = invalid
                invalid_bp = (export_summary.get("invalid_blind_passes") if isinstance(export_summary, dict) else None) or []
                export_invalid_bp[:] = invalid_bp

            run_status, run_val = _run_with_export_timeout(float(timeout_s), _do_export)
            if run_status == "timeout":
                return "timeout", {}, [f"not checked: site export dry-run timed out after {timeout_s}s"]
            if run_status == "error":
                exc = run_val
                return "error", {}, [f"site export dry-run failed ({type(exc).__name__}: {exc})"]

            folder_failures: dict[str, list[str]] = {}
            existing_notes: list[str] = []
            resolved_root = phase2_root.resolve()
            folder_by_resolved = {(phase2_root / cls.folder).resolve(): cls.folder for cls in subset}

            def _owner_folder(raw_path: str) -> str | None:
                rp = Path(raw_path).resolve()
                for f_path, f_name in folder_by_resolved.items():
                    if rp == f_path or rp.is_relative_to(f_path):
                        return f_name
                rel = _rel_item_path(raw_path, resolved_root)
                for cls in subset:
                    if rel == cls.folder or rel.startswith(f"{cls.folder}/"):
                        return cls.folder
                return subset[0].folder if len(subset) == 1 else None

            for item in export_invalid:
                owner = _owner_folder(item["path"])
                if owner is None:
                    return "ambiguous", {}, [f"{Path(item['path']).name}: {item['reason']}"]
                rel = _rel_item_path(item["path"], resolved_root)
                if rel not in main_invalid_by_folder.get(owner, set()):
                    folder_failures.setdefault(owner, []).append(f"{Path(item['path']).name}: {item['reason']}")
                else:
                    existing_notes.append(f"{Path(item['path']).name}: {item['reason']}")

            for item in staged_invalid_conf:
                owner = _owner_folder(item["path"])
                if owner is None:
                    return "ambiguous", {}, [f"{Path(item['path']).name}: {item['reason']}"]
                rel = _rel_item_path(item["path"], resolved_root)
                if rel not in main_invalid_conf_by_folder.get(owner, set()):
                    folder_failures.setdefault(owner, []).append(f"{Path(item['path']).name}: {item['reason']}")

            bp_main_map = main_invalid_bp_by_folder or {}
            for item in export_invalid_bp:
                owner = _owner_folder(item["path"])
                if owner is None:
                    return "ambiguous", {}, [f"{Path(item['path']).name}: {item['reason']}"]
                rel = _rel_item_path(item["path"], resolved_root)
                if rel not in bp_main_map.get(owner, set()):
                    folder_failures.setdefault(owner, []).append(f"{Path(item['path']).name}: {item['reason']}")

            disputed_edits = [cls for cls in subset if cls.kind == "edit" and main_disputed_by_folder.get(cls.folder)]
            if disputed_edits:
                from a4b.verification import resolve_papers_verification_statuses

                edit_dirs = {(phase2_root / cls.folder).resolve() for cls in disputed_edits}
                staged_statuses = resolve_papers_verification_statuses(
                    phase2_root / "papers",
                    repo_root=phase2_root,
                    only_dirs=edit_dirs,
                )
                for cls in disputed_edits:
                    cleared = sorted(
                        qid for qid in main_disputed_by_folder[cls.folder] if staged_statuses.get(qid) != "disputed"
                    )
                    if cleared:
                        folder_failures.setdefault(cls.folder, []).append(
                            f"edit would clear disputed status on {', '.join(cleared)}; "
                            "keep the disputed claim id — a dispute stays until a reader re-reviews"
                        )

            return "ok", folder_failures, existing_notes
        finally:
            for folder, bdir in backups:
                _restore_staged_folder(phase2_root, folder, bdir)


def _run_phase2_with_bisection(
    repo_root: Path,
    candidates: Sequence[FileClassification],
    raw_blobs_by_folder: dict[str, dict[str, bytes]],
    *,
    work_tmp: Path,
    main_invalid_by_folder: dict[str, set[str]],
    main_invalid_conf_by_folder: dict[str, set[str]],
    main_disputed_by_folder: dict[str, set[str]],
    phase2_end: float,
    max_export_runs: int = BISECT_MAX_EXPORT_RUNS,
    min_bisect_run_s: int = MIN_BISECT_RUN_S,
    main_invalid_bp_by_folder: dict[str, set[str]] | None = None,
) -> tuple[dict[str, tuple[str, list[str]]], list[str]]:
    """Run Phase-2 incremental dry-run across `candidates` with dynamic timeout and capped bisection."""
    outcomes: dict[str, tuple[str, list[str]]] = {}
    existing_notes: list[str] = []
    if not candidates:
        return outcomes, existing_notes

    if time.monotonic() >= phase2_end:
        for cls in candidates:
            outcomes[cls.folder] = ("not_checked", ["not checked: batch Phase-2 deadline reached"])
        return outcomes, existing_notes

    from a4b.gate_index import CorpusIndex
    from a4b.registry import Registry

    phase2_root = work_tmp / "phase2_wt"
    is_git_wt = _create_detached_worktree(repo_root, phase2_root)
    reg: Any = None
    corpus_idx: Any = None
    try:
        reg = Registry.load(repo_root)
        corpus_idx = CorpusIndex.open_or_build(repo_root, reg)
    except Exception:
        # Leave corpus_idx/reg None when mocked or missing in minimal test fixtures; _do_export loads per-subset.
        reg = None
        corpus_idx = None

    runs_used = 0

    def _resolve(subset: Sequence[FileClassification]) -> None:
        nonlocal runs_used
        now = time.monotonic()
        remaining = phase2_end - now
        if remaining <= 0 or (runs_used > 0 and remaining < min_bisect_run_s) or runs_used >= max_export_runs:
            for cls in subset:
                outcomes[cls.folder] = (
                    "not_checked",
                    ["not checked: batch Phase-2 export budget exhausted before isolating failure"],
                )
            return

        timeout_s = min(SITE_EXPORT_TIMEOUT_S, max(1, int(remaining)))
        runs_used += 1
        status, folder_failures, msgs = _run_phase2_export_once(
            phase2_root,
            subset,
            raw_blobs_by_folder,
            corpus_idx=corpus_idx,
            reg=reg,
            main_invalid_by_folder=main_invalid_by_folder,
            main_invalid_conf_by_folder=main_invalid_conf_by_folder,
            main_disputed_by_folder=main_disputed_by_folder,
            timeout_s=timeout_s,
            main_invalid_bp_by_folder=main_invalid_bp_by_folder,
        )
        if status == "ok":
            existing_notes.extend(msgs)
            for cls in subset:
                if cls.folder in folder_failures:
                    outcomes[cls.folder] = ("fail", folder_failures[cls.folder])
                else:
                    outcomes[cls.folder] = ("pass", [])
            return
        if len(subset) == 1:
            cls = subset[0]
            outcomes[cls.folder] = ("not_checked" if status == "timeout" else "fail", msgs)
            return
        mid = len(subset) // 2
        _resolve(subset[:mid])
        _resolve(subset[mid:])

    try:
        _resolve(list(candidates))
    finally:
        if corpus_idx is not None and hasattr(corpus_idx, "close"):
            corpus_idx.close()
        _remove_detached_worktree(repo_root, phase2_root, is_git_wt)

    return outcomes, existing_notes


def _build_completeness_summary(cp_out: dict[str, Any]) -> dict[str, Any] | None:
    completeness = cp_out.get("completeness") if isinstance(cp_out, dict) else None
    if not (isinstance(completeness, dict) and completeness.get("status") == "checked"):
        return None
    return {
        "status": "checked",
        "n_claims": int(completeness.get("n_claims") or 0),
        "n_figures": int(completeness.get("n_figures") or 0),
        "n_tables": int(completeness.get("n_tables") or 0),
        "word_count": int(completeness.get("word_count") or 0),
        "result_stat_sentences": int(completeness.get("result_stat_sentences") or 0),
        "uncovered_figures": [int(x) for x in (completeness.get("uncovered_figures") or [])],
        "uncovered_tables": [int(x) for x in (completeness.get("uncovered_tables") or [])],
        "claims_per_figure": completeness.get("claims_per_figure"),
        "sparse_flag": bool(completeness.get("sparse_flag")),
        "severe_sparse_flag": bool(completeness.get("severe_sparse_flag")),
    }


def _sparse_suggest_reasons(completeness_summary: dict[str, Any]) -> list[str]:
    n_claims = completeness_summary["n_claims"]
    n_figures = completeness_summary["n_figures"]
    n_tables = completeness_summary["n_tables"]
    word_count = completeness_summary["word_count"]
    cpf = completeness_summary.get("claims_per_figure")
    if isinstance(cpf, (int, float)) and not isinstance(cpf, bool) and math.isfinite(cpf):
        cpf_text = f"{cpf:.2f}"
    elif n_figures > 0:
        cpf_text = f"{n_claims / n_figures:.2f}"
    else:
        cpf_text = "n/a"
    uncovered_figs = completeness_summary["uncovered_figures"]
    uncovered_tabs = completeness_summary["uncovered_tables"]
    reasons = [
        f"entry reports {n_claims} claim(s) across {n_figures} main figure(s) "
        f"({cpf_text} claims/figure, below 1.00), {n_tables} main table(s), and ~{word_count} words",
    ]
    if uncovered_figs:
        reasons.append(f"uncovered main figure(s): {', '.join(str(x) for x in uncovered_figs)}")
    if uncovered_tabs:
        reasons.append(f"uncovered main table(s): {', '.join(str(x) for x in uncovered_tabs)}")
    reasons.append(
        "please ask your agent to read the remaining Results subsections and extract claims from the "
        "uncovered main figures and tables (or note why a figure/table has no extractable claims) "
        "before re-pushing"
    )
    return reasons


def _make_result_record(
    pmcid: str,
    folder: str,
    kind: str,
    verdict: str,
    *,
    tree_id: str | None = None,
    subtype: str | None = None,
    reasons: list[str] | None = None,
    claims_hash: str | None = None,
    completeness: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if verdict not in PAPER_VERDICTS:
        raise GateError(f"invalid per-paper verdict: {verdict!r}")
    if subtype is not None and subtype not in NEED_OWNER_SUBTYPES:
        raise GateError(f"invalid need_owner subtype: {subtype!r}")
    return {
        "pmcid": pmcid,
        "folder": folder,
        "tree_id": tree_id,
        "kind": kind,
        "verdict": verdict,
        "subtype": subtype,
        "reasons": list(reasons or []),
        "claims_hash": claims_hash,
        "completeness": completeness,
    }


def _rollup_batch_results(
    results: list[dict[str, Any]],
    *,
    single_mode: str | None = None,
) -> tuple[str, str, dict[str, int]]:
    counts = {v: 0 for v in PAPER_VERDICTS}
    for rec in results:
        counts[rec["verdict"]] = counts.get(rec["verdict"], 0) + 1
    if len(results) == 1:
        r0 = results[0]
        pv = r0["verdict"]
        sub = r0.get("subtype")
        if pv in ("pass", "already_merged"):
            pr_verdict = "merge"
        elif pv in ("fail", "not_checked"):
            pr_verdict = "fail"
        else:
            pr_verdict = "suggest" if sub in ("sparse_suggest", "third_party_suggestion") else "flag"
        pr_mode = single_mode or str(r0.get("kind") or "entry")
        return pr_verdict, pr_mode, counts

    n_pass = counts["pass"]
    n_am = counts["already_merged"]
    n_fail = counts["fail"]
    n_nc = counts["not_checked"]
    if n_pass > 0 and n_pass == len(results):
        pr_verdict = "merge"
    elif n_pass >= 1:
        pr_verdict = "partial_merge"
    elif n_am == len(results) and len(results) > 0:
        pr_verdict = "merge"
    elif n_fail > 0 or n_nc > 0:
        pr_verdict = "fail"
    else:
        pr_verdict = "flag"
    return pr_verdict, "batch", counts


def _check_batch_body_rules(
    body: str | None,
    title: str | None,
    folder_pmcids: set[str],
) -> dict[str, list[str]]:
    """Apply PR-level and per-paper `Papers:`/`Paper:`, title, and `Blocked:` rules across a batch."""
    return check_batch_body_rules(body, title, folder_pmcids)


def _api_supports_list_open_prs(api: Any) -> bool:
    if not hasattr(api, "list_open_prs"):
        return False
    return (
        type(api) is GitHubAPI
        or "list_open_prs" in getattr(api, "__dict__", {})
        or getattr(type(api), "list_open_prs", None) is not GitHubAPI.list_open_prs
        or getattr(type(api), "request", None) is not GitHubAPI.request
    )


def _load_contributor_conflict_stats(
    repo_root: Path,
    *,
    invalid_reviews: list[dict[str, str]] | None = None,
) -> dict[str, dict[str, Any]]:
    papers_root = repo_root / "papers"
    if not papers_root.is_dir():
        raise GateError(f"cannot compute contributor review-conflict stats: missing {papers_root}")
    src_dir = str(repo_root / "src")
    if (repo_root / "src" / "a4b").is_dir() and src_dir not in sys.path:
        sys.path.append(src_dir)
    from a4b.reviews import contributor_conflict_stats

    try:
        stale: list[dict[str, str]] = []
        invalid: list[dict[str, str]] = []
        stats = contributor_conflict_stats(papers_root, stale_reviews=stale, invalid_reviews=invalid)
        if stale:
            print(
                f"note: {len(stale)} stale review(s) skipped while computing contributor conflict stats",
                file=sys.stderr,
            )
        if invalid:
            print(
                f"::warning::{len(invalid)} invalid review(s) skipped while computing contributor conflict stats",
                file=sys.stderr,
            )
            if invalid_reviews is not None:
                invalid_reviews.extend(invalid)
        return stats
    except GateError:
        raise
    except Exception as exc:
        raise GateError(f"failed to load contributor review-conflict stats: {exc}") from exc


def _check_author_high_conflict(
    stats: dict[str, dict[str, Any]],
    author_login: str,
) -> list[str]:
    row = stats.get(author_login.casefold())
    if not isinstance(row, dict):
        return []
    checked = int(row.get("checked_claims", row.get("checked", 0)) or 0)
    conflicts = int(row.get("conflicted_claims", row.get("conflicts", 0)) or 0)
    distinct_reviewers = int(row.get("distinct_conflicting_reviewers", 0) or 0)
    if (
        checked < HIGH_CONFLICT_MIN_CHECKED_CLAIMS
        or conflicts * 5 < checked
        or distinct_reviewers < HIGH_CONFLICT_MIN_REVIEWERS
    ):
        return []
    rate_pct = 100.0 * conflicts / checked
    return [
        f"contributor {author_login!r} has {conflicts}/{checked} ({rate_pct:.1f}%) unresolved conflicted claims "
        f"across {distinct_reviewers} distinct plant-catching reviewer(s) "
        f"(>= 20% over >= {HIGH_CONFLICT_MIN_CHECKED_CLAIMS} checked claims and >= {HIGH_CONFLICT_MIN_REVIEWERS} reviewers); "
        "routed to needs-owner for second independent review, claim fix, or owner release before merge"
    ]


def run_check(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    event: str,
    *,
    expected_sha: str | None = None,
    comment_id: int | None = None,
    remote_url: str | None = None,
    allow_local_remote: bool = False,
    owner_login: str | None = None,
    stage_runner: Any = None,
    verdict_out: Path | None = None,
    job_start_epoch: float | None = None,
) -> dict[str, str] | None:
    """Run the full `gate` check. Returns validated output dict, or None if run should exit quietly."""
    now_wall = time.time()
    elapsed_at_start = max(0.0, now_wall - float(job_start_epoch)) if job_start_epoch is not None else 0.0
    mono_start = time.monotonic() - elapsed_at_start
    phase1_cutoff = mono_start + (BATCH_JOB_LIMIT_S - PHASE2_RESERVE_S - EMIT_RESERVE_S)
    phase2_end = mono_start + (BATCH_JOB_LIMIT_S - EMIT_RESERVE_S)

    if hasattr(api, "set_paper_context"):
        api.set_paper_context(f"PR#{pr_number}")
    pr = api.get_pr(pr_number)
    if pr.get("state") != "open" or pr.get("draft") or is_batch_merge_bot_pr(pr, api.repo):
        return None
    is_submit_batch = is_submit_batch_pr(pr, api.repo)
    if is_submit_batch and event == "issue_comment":
        return None
    head_sha = (pr.get("head") or {}).get("sha")
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        raise GateError(f"invalid PR head SHA: {head_sha!r}")
    if expected_sha and head_sha != expected_sha:
        return None

    body_hash = compute_body_hash(pr.get("body"))
    checked_claims: list[str] = []
    approved_by_comment = False
    tracker = getattr(api, "tracker", None)
    open_pr_cap_skip_reason: str | None = None
    conflict_invalid_reviews: list[dict[str, str]] = []

    def _checker_main_sha() -> str | None:
        if (repo_root / ".git").exists():
            try:
                head_proc = _git(repo_root, "rev-parse", "HEAD", check=False)
            except GateError:
                if verdict_out is None:
                    return None
                raise
            if head_proc.returncode == 0:
                cand_main = head_proc.stdout.decode("ascii", errors="replace").strip()
                if SHA_RE.fullmatch(cand_main):
                    return cand_main
        return None

    def emit_v2(
        verdict: str,
        mode: str,
        results: list[dict[str, Any]],
        counts: dict[str, int],
        *,
        global_reasons: list[str] | None = None,
        early_pmcid: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        sorted_results = sorted(results, key=lambda r: (str(r.get("pmcid") or ""), str(r.get("folder") or "")))
        checker_main_sha = _checker_main_sha()
        pmcids_list = sorted({str(r["pmcid"]) for r in sorted_results if r.get("pmcid")})
        if not pmcids_list and early_pmcid:
            pmcids_list = [early_pmcid]
        pass_pmcids_list = sorted({str(r["pmcid"]) for r in sorted_results if r.get("pmcid") and r.get("verdict") == "pass"})
        if len(sorted_results) == 1:
            pmcid_out = str(sorted_results[0].get("pmcid") or "")
        elif not sorted_results and early_pmcid:
            pmcid_out = early_pmcid
        else:
            pmcid_out = ""

        summary: dict[str, Any] = {
            "schema_version": 2,
            "verdict": verdict,
            "mode": mode,
            "batch_size": len(sorted_results),
            "checker_main_sha": checker_main_sha,
            "counts": counts,
            "body_hash": body_hash,
            "pr_number": pr_number,
            "checked_sha": head_sha,
            "approval_comment_id": comment_id if (approved_by_comment and comment_id is not None) else None,
            "results": sorted_results,
        }
        if extra:
            summary.update(extra)
        if open_pr_cap_skip_reason is not None:
            summary.setdefault("open_pr_cap_skipped", True)
            summary.setdefault("open_pr_cap_skip_reason", open_pr_cap_skip_reason)
        if conflict_invalid_reviews:
            summary.setdefault("conflict_stats_invalid_reviews", len(conflict_invalid_reviews))
        if len(sorted_results) == 1:
            r0 = sorted_results[0]
            summary["pmcid"] = r0["pmcid"]
            summary["reasons"] = list(r0["reasons"])
            summary["not_checked"] = r0["verdict"] == "not_checked"
            if r0.get("completeness") is not None:
                summary["completeness"] = r0["completeness"]
        else:
            summary["pmcid"] = pmcid_out
            summary["reasons"] = list(global_reasons or [])
            if any(r["verdict"] == "not_checked" for r in sorted_results):
                summary["not_checked"] = True

        if tracker is not None:
            tracker.set_papers_count(len(sorted_results))
            if hasattr(tracker, "set_batch_telemetry"):
                tracker.set_batch_telemetry(batch_size=len(sorted_results))

        out: dict[str, str] = {
            "verdict": verdict,
            "checked_sha": head_sha,
            "pmcid": pmcid_out,
            "pmcids": ",".join(pmcids_list),
            "pass_pmcids": ",".join(pass_pmcids_list),
            "summary_b64": encode_summary(summary),
        }
        single_claims_hash = (
            str(sorted_results[0]["claims_hash"])
            if len(sorted_results) == 1 and sorted_results[0].get("claims_hash")
            else (checked_claims[0] if len(sorted_results) <= 1 and checked_claims else "")
        )
        if single_claims_hash:
            out["claims_hash"] = single_claims_hash

        single_reviews_hash = (
            str(sorted_results[0]["reviews_hash"])
            if len(sorted_results) == 1 and sorted_results[0].get("reviews_hash")
            else ""
        )

        if verdict_out is not None and verdict != "tooling":
            artifact_payload = {
                **summary,
                "pmcid": pmcid_out,
                "pmcids": pmcids_list,
                "pass_pmcids": pass_pmcids_list,
                "event": event,
                "claims_hash": single_claims_hash,
                "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            if single_reviews_hash:
                artifact_payload["reviews_hash"] = single_reviews_hash
            if extra and extra.get("dataset_id"):
                artifact_payload["dataset_id"] = str(extra["dataset_id"])
            verdict_out.parent.mkdir(parents=True, exist_ok=True)
            verdict_out.write_text(json.dumps(artifact_payload, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
        return out

    def result(
        verdict: str, pmcid: str, reasons: list[str], mode: str = "entry", **extra: Any
    ) -> dict[str, str]:
        zero_counts = {v: 0 for v in PAPER_VERDICTS}
        if pmcid and verdict != "tooling":
            pv = "not_checked" if extra.get("not_checked") else ("need_owner" if verdict in ("flag", "suggest") else ("pass" if verdict == "merge" else "fail"))
            sub = "owner_flag" if pv == "need_owner" else None
            rec = _make_result_record(
                pmcid,
                f"papers/{pmcid[:7]}/{pmcid}",
                mode,
                pv,
                subtype=sub,
                reasons=reasons,
                claims_hash=checked_claims[0] if checked_claims else None,
                completeness=extra.get("completeness"),
            )
            counts = dict(zero_counts)
            counts[pv] = 1
            return emit_v2(verdict, mode, [rec], counts, extra=extra)
        if verdict == "fail":
            zero_counts["fail"] = 0
        return emit_v2(verdict, mode, [], zero_counts, global_reasons=reasons, early_pmcid=pmcid, extra=extra)

    base_ref = (pr.get("base") or {}).get("ref")
    if base_ref != "main":
        return result("fail", "", [f"pull request base branch is {base_ref!r}, must be 'main'"])

    user = pr.get("user") or {}
    if is_submit_batch:
        author_login = str(user.get("login") or "")
        raw_uid = user.get("id")
        if author_login.lower() != APP_BOT_LOGIN or isinstance(raw_uid, bool) or not isinstance(raw_uid, int):
            return result("fail", "", ["submit-batch pull request author login or id is invalid"])
        author_id = raw_uid
    else:
        validated_login = validate_login(user.get("login"))
        author_id = user.get("id")
        if not validated_login or not isinstance(author_id, int) or isinstance(author_id, bool) or _is_ghost_user(user):
            return result("fail", "", ["pull request author login or numeric id is invalid"])
        author_login = validated_login

    owner = owner_login or api.repo.split("/", 1)[0]
    commits_err = _validate_commits_count(pr)
    if commits_err:
        return result("fail", "", [commits_err])

    approval_comment: dict[str, Any] | None = None
    if event == "issue_comment" or (event == "workflow_dispatch" and comment_id is not None):
        if comment_id is None:
            return None
        approval_comment = api.get_comment(comment_id)
        ok, _ = parse_approval_comment(approval_comment, head_sha)
        if not ok:
            if event == "issue_comment":
                return None
            approval_comment = None

    changed_files_count = int(pr.get("changed_files") or 0)
    files = api.list_pr_files(pr_number)
    max_papers = _SUBMIT_BATCH_MAX_PAPERS if is_submit_batch else BATCH_MAX_PAPERS
    early_cls, per_folder = classify_batch_pr_files(files, changed_files_count, repo_root, max_papers=max_papers)
    tracker = getattr(api, "tracker", None)
    if early_cls is not None:
        if hasattr(api, "set_paper_context"):
            api.set_paper_context(None)
        if tracker is not None:
            tracker.per_paper.pop(f"PR#{pr_number}", None)
            tracker.set_papers_count(0)
        if is_submit_batch and early_cls.kind == "tooling":
            return result("fail", "", ["submit batches must touch only new paper folders"], mode="tooling")
        return result(
            early_cls.kind, early_cls.pmcid, early_cls.reasons,
            mode=early_cls.kind, dataset_id=early_cls.dataset_id,
        )

    per_folder = sorted(per_folder, key=lambda c: (c.pmcid, c.folder))
    is_batch_pr = len(per_folder) > 1
    if is_batch_pr and event == "issue_comment":
        return None

    cls0 = per_folder[0]
    ctx_id = "" if is_batch_pr else (cls0.pmcid or cls0.dataset_id)
    if ctx_id:
        if tracker is not None:
            tracker.rekey_paper(f"PR#{pr_number}", ctx_id)
            tracker.set_papers_count(1)
        if hasattr(api, "set_paper_context"):
            api.set_paper_context(ctx_id)
    else:
        if tracker is not None:
            tracker.set_papers_count(len(per_folder))
        if hasattr(api, "set_paper_context"):
            api.set_paper_context(None)

    if not is_batch_pr and cls0.kind in ("tooling", "flag", "fail"):
        if is_submit_batch and cls0.kind == "tooling":
            return result("fail", cls0.pmcid, ["submit batches only admit new paper folders ('new' or 'new_with_data')"], mode=cls0.kind)
        return result(cls0.kind, cls0.pmcid, cls0.reasons, mode=cls0.kind, dataset_id=cls0.dataset_id)

    all_already_merged = bool(per_folder) and all(fcls.kind == "already_merged" for fcls in per_folder)
    if event != "issue_comment" and not is_submit_batch and not all_already_merged and _api_supports_list_open_prs(api):
        if FAILED_LABEL.casefold() not in _pr_label_names(pr):
            open_prs: list[dict[str, Any]] | None = None
            def _record_open_pr_cap_skip(reason_exc: Exception) -> None:
                nonlocal open_pr_cap_skip_reason
                skip_msg = f"PR #{pr_number}: open PR cap skipped ({reason_exc})"
                print(f"::warning::{skip_msg}", file=sys.stderr)
                if tracker is not None and hasattr(tracker, "record_warning"):
                    tracker.record_warning(skip_msg)
                open_pr_cap_skip_reason = str(reason_exc)

            try:
                open_prs = api.list_open_prs()
            except OpenPRListPageLimitError as exc:
                print(
                    f"::warning::PR #{pr_number}: {exc}; falling back to per-author PR search",
                    file=sys.stderr,
                )
                if hasattr(api, "search_open_failing_or_draft_prs_by_author"):
                    try:
                        open_prs = api.search_open_failing_or_draft_prs_by_author(author_login, base="main")
                    except GateError as search_exc:
                        _record_open_pr_cap_skip(search_exc)
                elif hasattr(api, "search_open_prs_by_author"):
                    try:
                        open_prs = api.search_open_prs_by_author(author_login, base="main")
                    except GateError as search_exc:
                        _record_open_pr_cap_skip(search_exc)
                else:
                    _record_open_pr_cap_skip(exc)
            if open_prs is not None:
                other_open = find_open_failing_or_draft_prs(
                    open_prs,
                    author_id=author_id,
                    author_login=author_login,
                    exclude_pr=pr_number,
                    repo=api.repo,
                )
                if len(other_open) >= MAX_OPEN_FAILING_OR_DRAFT_PRS:
                    cap_reason = format_open_pr_cap_reason(
                        author_login,
                        other_open,
                        cap=MAX_OPEN_FAILING_OR_DRAFT_PRS,
                    )
                    early_pmcid = cls0.pmcid if (not is_batch_pr and cls0.pmcid) else ""
                    return result(
                        "fail",
                        early_pmcid,
                        [cap_reason],
                        mode="backpressure",
                        dataset_id=cls0.dataset_id if not is_batch_pr else "",
                        backpressure=True,
                        open_failing_or_draft_count=len(other_open),
                        sample_open_prs=[
                            {"number": p["number"], "kind": p["kind"]}
                            for p in other_open[:10]
                        ],
                    )

    if not is_batch_pr and cls0.kind in ("dataset_add", "dataset_edit"):
        if is_submit_batch:
            return result("fail", "", [f"submit batches only admit new paper folders, got {cls0.kind!r}"], mode=cls0.kind, dataset_id=cls0.dataset_id)
        if event == "issue_comment":
            return None
        if cls0.kind == "dataset_edit":
            original_contributor_id = lookup_original_contributor_id(api, repo_root, f"{cls0.folder}/manifest.yaml")
            if original_contributor_id is None or author_id != original_contributor_id:
                return result(
                    "flag",
                    "",
                    ["dataset edit by non-owner or unknown original contributor requires owner review"],
                    mode=cls0.kind,
                    dataset_id=cls0.dataset_id,
                )
        clone_url = remote_url or f"https://github.com/{api.repo}.git"
        raw_blobs, fetch_problems = fetch_and_verify_blobs(
            clone_url, pr_number, head_sha, cls0, repo_root, allow_local_remote=allow_local_remote,
        )
        if fetch_problems or raw_blobs is None:
            return result("fail", "", fetch_problems, mode=cls0.kind, dataset_id=cls0.dataset_id)

        import gzip
        import io
        from a4b.dataset_spec import MAX_DECOMPRESSED_BYTES

        byte_problems: list[str] = []
        for rel, raw in sorted(raw_blobs.items()):
            if rel.lower().endswith(".gz"):
                out_buf = bytearray()
                try:
                    with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as gz:
                        while True:
                            chunk = gz.read(65536)
                            if not chunk:
                                break
                            if len(out_buf) + len(chunk) > MAX_DECOMPRESSED_BYTES:
                                byte_problems.append(f"{rel}: decompressed size exceeds {MAX_DECOMPRESSED_BYTES} bytes")
                                break
                            out_buf.extend(chunk)
                except Exception as exc:
                    byte_problems.append(f"{rel}: invalid gzip fixture ({exc})")
                    continue
                if not byte_problems:
                    byte_problems.extend(
                        scan_raw_bytes(rel, bytes(out_buf), allow_tabs=not rel.endswith(".yaml"))
                    )
            else:
                byte_problems.extend(
                    scan_raw_bytes(rel, raw, allow_tabs=not rel.endswith(".yaml"))
                )
        if byte_problems:
            return result("fail", "", byte_problems, mode=cls0.kind, dataset_id=cls0.dataset_id)

        runner = stage_runner or _stage_and_check_dataset
        stage_out, stage_problems = runner(repo_root, cls0, raw_blobs)
        if stage_problems:
            return result("fail", "", stage_problems, mode=cls0.kind, dataset_id=cls0.dataset_id)

        docs = (stage_out or {}).get("docs") or {}
        manifest_doc = docs.get("manifest") or {}
        spec_doc = docs.get("dataset_spec") or {}
        attr_problems: list[str] = []
        for doc_name, doc in (("manifest.yaml", manifest_doc), ("dataset_spec.yaml", spec_doc)):
            if not isinstance(doc, dict):
                continue
            attr = doc.get("attributed_to")
            if isinstance(attr, str) and attr.lower() != author_login.lower():
                attr_problems.append(f"{doc_name} attributed_to {attr!r} does not match pull request author {author_login!r}")
            prov = doc.get("provenance")
            if isinstance(prov, dict):
                p_contrib = prov.get("contributor")
                if isinstance(p_contrib, str) and p_contrib.lower() != author_login.lower():
                    attr_problems.append(
                        f"{doc_name} provenance.contributor {p_contrib!r} does not match pull request author {author_login!r}"
                    )
                p_uid = prov.get("contributor_id")
                if p_uid is not None and (isinstance(p_uid, bool) or p_uid != author_id):
                    attr_problems.append(
                        f"{doc_name} provenance.contributor_id {p_uid!r} does not match pull request author id {author_id}"
                    )
        if attr_problems:
            return result("fail", "", attr_problems, mode=cls0.kind, dataset_id=cls0.dataset_id)

        ds_flag_reasons = (
            check_soft_limits(raw_blobs, docs, classification=cls0)
            + check_dataset_body_rules(pr.get("body"), cls0.dataset_id)
        )
        if ds_flag_reasons:
            return result("flag", "", ds_flag_reasons, mode=cls0.kind, dataset_id=cls0.dataset_id)
        return result("merge", "", [], mode=cls0.kind, dataset_id=cls0.dataset_id)

    records_by_folder: dict[str, dict[str, Any]] = {}
    tree_ids_by_folder: dict[str, str] = {}
    claims_hash_by_folder: dict[str, str] = {}

    # Pre-blob-fetch main-side checks per folder
    folder_ctx: dict[str, dict[str, Any]] = {}
    actionable: list[FileClassification] = []
    for fcls in per_folder:
        if fcls.kind == "fail":
            records_by_folder[fcls.folder] = _make_result_record(
                fcls.pmcid, fcls.folder, fcls.kind, "fail", reasons=fcls.reasons
            )
            continue
        if fcls.kind == "flag":
            records_by_folder[fcls.folder] = _make_result_record(
                fcls.pmcid, fcls.folder, fcls.kind, "need_owner", subtype="owner_flag", reasons=fcls.reasons
            )
            continue
        if fcls.kind == "already_merged":
            records_by_folder[fcls.folder] = _make_result_record(
                fcls.pmcid, fcls.folder, fcls.kind, "already_merged"
            )
            continue
        if fcls.kind == "tooling":
            if is_submit_batch:
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail",
                    reasons=["submit batches only admit new paper folders ('new' or 'new_with_data')"],
                )
            continue
        if is_submit_batch:
            if fcls.kind not in ("new", "new_with_data"):
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail",
                    reasons=[f"submit batches only admit new paper folders ('new' or 'new_with_data'), got {fcls.kind!r}"],
                )
                continue
            if "paper.yaml" not in fcls.files_by_name or fcls.files_by_name["paper.yaml"].get("status") != "added":
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail",
                    reasons=[f"{fcls.folder}/paper.yaml must be added in a submit batch"],
                )
                continue
        ctx: dict[str, Any] = {
            "is_suggestion": False,
            "original_contributor_id": None,
            "main_contributor": None,
            "data_owner_id": None,
            "is_own_data_edit": False,
            "main_data_doc": None,
            "main_data_xcheck_errs": [],
            "review_bound_id": None,
            "main_review_flags": [],
            "conf_bound_id": None,
            "main_confirm_flags": [],
            "main_ssa_flags": [],
            "ssa_flag_reasons": [],
            "bp_bound_id": None,
            "main_bp_flags": [],
        }
        if fcls.kind == "edit":
            original_contributor_id = lookup_original_contributor_id(api, repo_root, fcls.folder)
            main_paper_text = (repo_root / fcls.folder / "paper.yaml").read_text(encoding="utf-8", errors="replace")
            main_contributor = _extract_paper_ids_yaml_safe(main_paper_text, f"{fcls.folder}/paper.yaml").get("contributor")
            ctx["original_contributor_id"] = original_contributor_id
            ctx["main_contributor"] = main_contributor
            if original_contributor_id is None or author_id != original_contributor_id:
                ctx["is_suggestion"] = True
                if is_batch_pr:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid,
                        fcls.folder,
                        fcls.kind,
                        "need_owner",
                        subtype="third_party_suggestion",
                        reasons=["third-party suggestion edits are restricted to single-paper (N = 1) pull requests"],
                    )
                    continue
                if not is_batch_pr and event in ("issue_comment", "workflow_dispatch") and approval_comment is not None:
                    if not _is_approver(approval_comment, owner, original_contributor_id):
                        if event == "issue_comment":
                            return None
                    else:
                        approved_by_comment = True
            elif event == "issue_comment":
                return None
        elif fcls.kind == "data_edit":
            import yaml
            from a4b.paper_check_v02 import _NoAliasLoader

            main_data_bytes = (repo_root / fcls.folder / "data.yaml").read_bytes()
            try:
                main_data_doc = yaml.load(main_data_bytes.decode("utf-8"), Loader=_NoAliasLoader)
            except Exception as exc:
                raise GateError(f"main {fcls.folder}/data.yaml is invalid YAML: {exc}") from exc
            main_data_xcheck_errs = _cross_check_data_provenance(
                main_data_bytes, main_data_doc, label=f"{fcls.folder}/data.yaml (main)"
            )
            main_d_prov = (main_data_doc.get("provenance") or {}) if isinstance(main_data_doc, dict) else {}
            main_d_uid = main_d_prov.get("contributor_id")
            data_owner_id = (
                main_d_uid
                if (not main_data_xcheck_errs and type(main_d_uid) is int and main_d_uid >= 1)
                else None
            )
            is_own_data_edit = data_owner_id is not None and author_id == data_owner_id
            ctx["main_data_doc"] = main_data_doc
            ctx["main_data_xcheck_errs"] = main_data_xcheck_errs
            ctx["data_owner_id"] = data_owner_id
            ctx["is_own_data_edit"] = is_own_data_edit
            if is_own_data_edit:
                if event == "issue_comment":
                    return None
            elif is_batch_pr:
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "need_owner",
                    subtype="third_party_suggestion",
                    reasons=["third-party data.yaml suggestion edits are restricted to single-paper (N = 1) pull requests"],
                )
                continue
            elif not is_batch_pr and event in ("issue_comment", "workflow_dispatch") and approval_comment is not None:
                if not _is_approver(approval_comment, owner, data_owner_id):
                    if event == "issue_comment":
                        return None
                else:
                    approved_by_comment = True
        elif event == "issue_comment":
            return None

        if fcls.kind == "data_add":
            paper_owner_id = lookup_original_contributor_id(api, repo_root, fcls.folder)
            if paper_owner_id is None or author_id != paper_owner_id:
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "need_owner",
                    subtype="owner_flag",
                    reasons=["data.yaml may be added automatically only by the paper's contributor; owner review"],
                )
                continue

        if fcls.kind == "reproduction_add":
            repro_rel = next(iter(fcls.files_by_name))
            if Path(repro_rel).stem != author_login.lower():
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "fail",
                    reasons=[f"reproduction filename {repro_rel!r} must match pull request author {author_login.lower()!r}"],
                )
                continue

        if fcls.kind == "review_add":
            review_rel = next(iter(fcls.files_by_name))
            if Path(review_rel).stem != author_login.lower():
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "fail",
                    reasons=[f"review filename {review_rel!r} must match pull request author {author_login.lower()!r}"],
                )
                continue
            main_verdict, main_reasons, review_bound_id = _review_main_side(api, repo_root, fcls, author_login, author_id)
            if main_verdict == "fail":
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail", reasons=main_reasons
                )
                continue
            ctx["review_bound_id"] = review_bound_id
            ctx["main_review_flags"] = main_reasons if main_verdict == "flag" else []

        if fcls.kind == "confirmation_add":
            conf_rel = next(iter(fcls.files_by_name))
            if Path(conf_rel).stem != author_login.lower():
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "fail",
                    reasons=[f"confirmation filename {conf_rel!r} must match pull request author {author_login.lower()!r}"],
                )
                continue
            main_verdict, main_reasons, conf_bound_id = _confirmation_main_side(
                api, repo_root, fcls, author_login, author_id
            )
            if main_verdict == "fail":
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail", reasons=main_reasons
                )
                continue
            ctx["conf_bound_id"] = conf_bound_id
            ctx["main_confirm_flags"] = main_reasons if main_verdict == "flag" else []

        if fcls.kind == "review_amend":
            amend_verdict, amend_reasons = _amendment_main_side(repo_root, fcls, author_id)
            if amend_verdict != "ok":
                pv = "need_owner" if amend_verdict == "flag" else "fail"
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    pv,
                    subtype="owner_flag" if pv == "need_owner" else None,
                    reasons=amend_reasons,
                )
                continue
            main_verdict, main_reasons, review_bound_id = _review_main_side(
                api, repo_root, fcls, author_login, author_id, amend=True
            )
            if main_verdict == "fail":
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail", reasons=main_reasons
                )
                continue
            ctx["review_bound_id"] = review_bound_id
            ctx["main_review_flags"] = main_reasons if main_verdict == "flag" else []

        if fcls.kind in ("sample_sheet_audit_add", "sample_sheet_audit_update"):
            ssa_rel = next(iter(fcls.files_by_name))
            file_login, _ = _audit_filename_parts(ssa_rel)
            if file_login != author_login.lower():
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "fail",
                    reasons=[f"sample-sheet audit filename {ssa_rel!r} must match pull request author {author_login.lower()!r}"],
                )
                continue
        if fcls.kind == "blind_pass_add":
            bp_rel = next(iter(fcls.files_by_name))
            if Path(bp_rel).stem != author_login.lower():
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "fail",
                    reasons=[f"blind pass filename {bp_rel!r} must match pull request author {author_login.lower()!r}"],
                )
                continue
            main_verdict, main_reasons, bp_bound_id = _blind_pass_main_side(
                api, repo_root, fcls, author_login, author_id
            )
            if main_verdict == "fail":
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail", reasons=main_reasons
                )
                continue
            ctx["bp_bound_id"] = bp_bound_id
            ctx["main_bp_flags"] = main_reasons if main_verdict == "flag" else []

        folder_ctx[fcls.folder] = ctx
        actionable.append(fcls)

    clone_url = remote_url or f"https://github.com/{api.repo}.git"
    all_api_paths = {str(f.get("filename") or "") for f in files}
    raw_blobs_by_folder: dict[str, dict[str, bytes]] = {}
    fetched_actionable: list[FileClassification] = []
    already_merged_classes = [c for c in per_folder if c.kind == "already_merged"]
    verify_classes = actionable + already_merged_classes
    submit_contributors: dict[str, tuple[int, str]] = {}
    if verify_classes:
        submit_info: dict[str, Any] = {} if is_submit_batch else {}
        fetch_kwargs: dict[str, Any] = {
            "allow_local_remote": allow_local_remote,
            "all_api_paths": all_api_paths,
        }
        if is_submit_batch:
            fetch_kwargs["submit_batch_info_out"] = submit_info
        raw_blobs_by_folder, per_folder_fetch_probs, tree_ids_by_folder, global_fetch_probs = fetch_and_verify_batch_blobs(
            clone_url,
            pr_number,
            head_sha,
            verify_classes,
            repo_root,
            **fetch_kwargs,
        )
        if global_fetch_probs:
            for fcls in verify_classes:
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "fail",
                    tree_id=tree_ids_by_folder.get(fcls.folder),
                    reasons=global_fetch_probs,
                )
        else:
            submit_folder_errors: dict[str, list[str]] = {}
            if is_submit_batch:
                lookup_memo = _get_contributor_lookup_memo(api)
                _, submit_contributors, submit_folder_errors, global_submit_errors = verify_submit_batch_pr_commit(
                    api, pr, submit_info, {c.folder for c in per_folder}, lookup_memo
                )
                if global_submit_errors:
                    for fcls in per_folder:
                        records_by_folder[fcls.folder] = _make_result_record(
                            fcls.pmcid,
                            fcls.folder,
                            fcls.kind,
                            "fail",
                            tree_id=tree_ids_by_folder.get(fcls.folder),
                            reasons=global_submit_errors,
                        )
                    verify_classes = []
                    actionable = []
                    already_merged_classes = []
            for fcls in already_merged_classes:
                if fcls.folder in per_folder_fetch_probs:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid,
                        fcls.folder,
                        fcls.kind,
                        "fail",
                        tree_id=tree_ids_by_folder.get(fcls.folder),
                        reasons=per_folder_fetch_probs[fcls.folder],
                    )
            for fcls in actionable:
                if fcls.folder in per_folder_fetch_probs:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid,
                        fcls.folder,
                        fcls.kind,
                        "fail",
                        tree_id=tree_ids_by_folder.get(fcls.folder),
                        reasons=per_folder_fetch_probs[fcls.folder],
                    )
                elif fcls.folder in submit_folder_errors:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid,
                        fcls.folder,
                        fcls.kind,
                        "fail",
                        tree_id=tree_ids_by_folder.get(fcls.folder),
                        reasons=submit_folder_errors[fcls.folder],
                    )
                elif fcls.folder not in raw_blobs_by_folder:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid,
                        fcls.folder,
                        fcls.kind,
                        "fail",
                        tree_id=tree_ids_by_folder.get(fcls.folder),
                        reasons=[f"missing verified blobs for {fcls.folder}"],
                    )
                else:
                    fetched_actionable.append(fcls)

    # Prebuilt read-only main state before Phase-1 workers start (on clean main)
    runner = stage_runner
    if runner is None and _stage_and_check_entry is not _DEFAULT_STAGE_AND_CHECK_ENTRY:
        runner = _stage_and_check_entry

    main_dup_index: MainDuplicateIndex | None = None
    if any(fcls.kind in ("new", "new_with_data") for fcls in fetched_actionable):
        main_dup_index = build_main_duplicate_index(repo_root, use_yaml=True)

    main_receipt_count: int | None = None
    if any(fcls.kind == "reproduction_add" for fcls in fetched_actionable):
        main_receipt_count = count_receipts_by_id(repo_root, author_id)

    pre_p1_items: list[dict[str, Any]] = []
    for fcls in fetched_actionable:
        blobs = raw_blobs_by_folder[fcls.folder]
        tree_id = tree_ids_by_folder.get(fcls.folder)
        byte_problems: list[str] = []
        for rel, raw in sorted(blobs.items()):
            byte_problems.extend(scan_raw_bytes(rel, raw))
        if byte_problems:
            records_by_folder[fcls.folder] = _make_result_record(
                fcls.pmcid, fcls.folder, fcls.kind, "fail", tree_id=tree_id, reasons=byte_problems
            )
            continue

        paper_text = blobs["paper.yaml"].decode("utf-8")
        if fcls.kind in ("new", "new_with_data", "edit"):
            line_problems = check_paper_yaml_line_lengths(paper_text)
            if line_problems:
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail", tree_id=tree_id, reasons=line_problems
                )
                continue

        if fcls.kind in ("new", "new_with_data", "edit") and "claims.yaml" in blobs:
            hash_problem = _claims_hash_problem(blobs["claims.yaml"])
            if hash_problem:
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail", tree_id=tree_id, reasons=[hash_problem]
                )
                continue

        if fcls.kind in ("new", "new_with_data") and main_dup_index is not None:
            head_ids = extract_paper_ids_regex(paper_text)
            dup_problems = check_duplicate_ids_against_index(
                main_dup_index, fcls.pmcid, head_ids.get("pmid"), head_ids.get("doi")
            )
            if dup_problems:
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail", tree_id=tree_id, reasons=dup_problems
                )
                continue

        ctx = folder_ctx[fcls.folder]
        if fcls.kind in ("sample_sheet_audit_add", "sample_sheet_audit_update"):
            ssa_problems, ssa_flag_reasons = _sample_sheet_audit_content_problems(
                fcls, blobs, repo_root, author_login, author_id
            )
            if ssa_problems:
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail", tree_id=tree_id, reasons=ssa_problems
                )
                continue
            ssa_rel = next(iter(fcls.files_by_name))
            ssa_ident = extract_sample_sheet_audit_identity_stdlib(blobs[ssa_rel].decode("utf-8"))
            main_verdict, main_reasons, _ = _sample_sheet_audit_main_side(
                api,
                repo_root,
                fcls,
                author_login,
                author_id,
                dataset_id=ssa_ident["dataset_id"],
                update=(fcls.kind == "sample_sheet_audit_update"),
            )
            if main_verdict == "fail":
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid, fcls.folder, fcls.kind, "fail", tree_id=tree_id, reasons=main_reasons
                )
                continue
            main_ssa_flags = main_reasons if main_verdict == "flag" else []
            if main_ssa_flags:
                ssa_flag_reasons = [r for r in ssa_flag_reasons if "is not on main" not in r]
            ctx["main_ssa_flags"] = main_ssa_flags
            ctx["ssa_flag_reasons"] = ssa_flag_reasons

        pre_p1_items.append(
            {
                "cls": fcls,
                "raw_blobs": blobs,
                "repo_root": str(repo_root),
                "author_login": author_login,
                "author_id": author_id,
                "review_bound_id": ctx["review_bound_id"],
                "conf_bound_id": ctx["conf_bound_id"],
                "bp_bound_id": ctx["bp_bound_id"],
            }
        )

    stage_results: dict[str, dict[str, Any]] = {}
    phase2_outcomes: dict[str, tuple[str, list[str]]] = {}
    existing_invalid_notes: list[str] = []
    p1_candidates: list[FileClassification] = []

    if pre_p1_items and runner is not None:
        # Custom test stage_runner path (in-process): run review/conf content checks + custom runner directly.
        for item in pre_p1_items:
            fcls = item["cls"]
            blobs = item["raw_blobs"]
            tree_id = tree_ids_by_folder.get(fcls.folder)
            ctx = folder_ctx[fcls.folder]
            if fcls.kind == "review_add":
                probs, is_nc = _review_content_problems(fcls, blobs, author_login, author_id, ctx["review_bound_id"])
                if probs:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid, fcls.folder, fcls.kind, "not_checked" if is_nc else "fail",
                        tree_id=tree_id, reasons=probs,
                    )
                    continue
                cblob = blobs["claims.yaml"]
                chash = f"{hashlib.sha256(cblob).hexdigest()}:{claims_content_sha256(cblob)}"
                claims_hash_by_folder[fcls.folder] = chash
                checked_claims.append(chash)
            elif fcls.kind == "review_amend":
                probs, is_nc = _amendment_content_problems(fcls, blobs, repo_root, author_id, ctx["review_bound_id"])
                if probs:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid, fcls.folder, fcls.kind, "not_checked" if is_nc else "fail",
                        tree_id=tree_id, reasons=probs,
                    )
                    continue
                cblob = blobs["claims.yaml"]
                chash = f"{hashlib.sha256(cblob).hexdigest()}:{claims_content_sha256(cblob)}"
                claims_hash_by_folder[fcls.folder] = chash
                checked_claims.append(chash)
            elif fcls.kind == "confirmation_add":
                probs, is_nc = _confirmation_content_problems(fcls, blobs, author_login, author_id, ctx["conf_bound_id"])
                if probs:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid, fcls.folder, fcls.kind, "not_checked" if is_nc else "fail",
                        tree_id=tree_id, reasons=probs,
                    )
                    continue
                cblob = blobs["claims.yaml"]
                chash = f"{hashlib.sha256(cblob).hexdigest()}:{claims_content_sha256(cblob)}"
                claims_hash_by_folder[fcls.folder] = chash
                checked_claims.append(chash)
            elif fcls.kind == "blind_pass_add":
                probs, is_nc = _blind_pass_content_problems(fcls, blobs, author_login, author_id, ctx["bp_bound_id"])
                if probs:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid, fcls.folder, fcls.kind, "not_checked" if is_nc else "fail",
                        tree_id=tree_id, reasons=probs,
                    )
                    continue
                cblob = blobs["claims.yaml"]
                chash = f"{hashlib.sha256(cblob).hexdigest()}:{claims_content_sha256(cblob)}"
                claims_hash_by_folder[fcls.folder] = chash
                checked_claims.append(chash)

            if time.monotonic() >= phase1_cutoff:
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "not_checked",
                    tree_id=tree_id,
                    reasons=["batch Phase-1 deadline reached before check completed"],
                    claims_hash=claims_hash_by_folder.get(fcls.folder),
                )
                continue
            stage_out, stage_problems = runner(repo_root, fcls, blobs)
            if stage_problems:
                not_checked = bool(stage_out and stage_out.get("not_checked"))
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "not_checked" if not_checked else "fail",
                    tree_id=tree_id,
                    reasons=list(stage_problems),
                    claims_hash=claims_hash_by_folder.get(fcls.folder),
                )
                continue
            stage_results[fcls.folder] = stage_out or {}
            existing_invalid_notes.extend((stage_out or {}).get("existing_invalid_reviews") or [])
            phase2_outcomes[fcls.folder] = ("pass", [])
            p1_candidates.append(fcls)
    elif pre_p1_items:
        # Isolated parallel Phase-1 + dedicated Phase-2 staging pipeline
        prev_env = {
            key: os.environ.get(key)
            for key in ("A4B_REGISTRY_INDEX", "A4B_TEXT_CACHE", "A4B_EPMC_SEMAPHORE_DIR")
        }
        p1_actionable = [item["cls"] for item in pre_p1_items]
        with tempfile.TemporaryDirectory(prefix="a4b_gate_pool_") as pool_tmp_str:
            pool_tmp = Path(pool_tmp_str)
            try:
                shared_reg_idx = _prepare_shared_registry_index(repo_root)
                if shared_reg_idx:
                    os.environ["A4B_REGISTRY_INDEX"] = shared_reg_idx
                text_cache_dir = os.environ.get("A4B_TEXT_CACHE", "").strip()
                if not text_cache_dir:
                    tdir = pool_tmp / "text_cache"
                    tdir.mkdir(parents=True, exist_ok=True)
                    text_cache_dir = str(tdir)
                    os.environ["A4B_TEXT_CACHE"] = text_cache_dir
                epmc_sem_dir = os.environ.get("A4B_EPMC_SEMAPHORE_DIR", "").strip()
                if not epmc_sem_dir:
                    sdir = pool_tmp / "epmc_sem"
                    sdir.mkdir(parents=True, exist_ok=True)
                    epmc_sem_dir = str(sdir)
                    os.environ["A4B_EPMC_SEMAPHORE_DIR"] = epmc_sem_dir

                worker_env = {
                    "A4B_REGISTRY_INDEX": shared_reg_idx or "",
                    "A4B_TEXT_CACHE": text_cache_dir,
                    "A4B_EPMC_SEMAPHORE_DIR": epmc_sem_dir,
                }
                for item in pre_p1_items:
                    item["worker_env"] = worker_env

                # Pre-staging main invalid/disputed capture on clean main before workers/Phase 2 run
                main_invalid_by_folder, main_invalid_conf_by_folder, main_disputed_by_folder = (
                    _capture_main_review_and_dispute_state(repo_root, p1_actionable)
                )
                main_invalid_bp_by_folder = _capture_main_blind_pass_state(repo_root, p1_actionable)

                p1_results = _run_phase1_pool(
                    repo_root,
                    pre_p1_items,
                    work_tmp=pool_tmp,
                    worker_env=worker_env,
                    phase1_cutoff=phase1_cutoff,
                )

                for fcls in p1_actionable:
                    tree_id = tree_ids_by_folder.get(fcls.folder)
                    p1_res = p1_results.get(fcls.folder) or {
                        "status": "not_checked",
                        "reasons": ["batch Phase-1 deadline reached before check completed"],
                    }
                    if p1_res.get("checked_claims"):
                        chash = str(p1_res["checked_claims"])
                        claims_hash_by_folder[fcls.folder] = chash
                        checked_claims.append(chash)
                    if p1_res.get("status") != "ok":
                        is_nc = p1_res.get("status") == "not_checked"
                        records_by_folder[fcls.folder] = _make_result_record(
                            fcls.pmcid,
                            fcls.folder,
                            fcls.kind,
                            "not_checked" if is_nc else "fail",
                            tree_id=tree_id,
                            reasons=list(p1_res.get("reasons") or ["Phase-1 check failed"]),
                            claims_hash=claims_hash_by_folder.get(fcls.folder),
                        )
                        continue
                    stage_results[fcls.folder] = p1_res
                    p1_candidates.append(fcls)
            finally:
                for key, old_val in prev_env.items():
                    if old_val is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = old_val

        # Parsed main-duplicate + intra-batch uniqueness checks before Phase 2
        batch_entries: list[dict[str, Any]] = []
        p2_candidates: list[FileClassification] = []
        for fcls in sorted(p1_candidates, key=lambda c: (c.pmcid, c.folder)):
            tree_id = tree_ids_by_folder.get(fcls.folder)
            docs = stage_results[fcls.folder].get("docs") or {}
            paper_doc = docs.get("paper") or {}
            claims_doc = docs.get("claims")
            if fcls.kind in ("new", "new_with_data"):
                parsed_pmid = str(paper_doc.get("pmid")) if paper_doc.get("pmid") is not None else None
                parsed_doi = str(paper_doc.get("doi")) if paper_doc.get("doi") is not None else None
                if main_dup_index is not None:
                    parsed_dups = check_duplicate_ids_against_index(
                        main_dup_index, fcls.pmcid, parsed_pmid, parsed_doi
                    )
                else:
                    parsed_dups = find_duplicate_ids_on_main(
                        repo_root, fcls.pmcid, parsed_pmid, parsed_doi, use_yaml=True,
                    )
                if parsed_dups:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid,
                        fcls.folder,
                        fcls.kind,
                        "fail",
                        tree_id=tree_id,
                        reasons=parsed_dups,
                        claims_hash=claims_hash_by_folder.get(fcls.folder),
                    )
                    continue
            p2_candidates.append(fcls)
            batch_entries.append(
                {
                    "pmcid": fcls.pmcid,
                    "folder": fcls.folder,
                    "kind": fcls.kind,
                    "changed_files": set(fcls.files_by_name),
                    "paper_doc": paper_doc,
                    "claims_doc": claims_doc,
                }
            )

        intrabatch_probs = find_intrabatch_collisions(batch_entries)
        if intrabatch_probs:
            surviving_p2: list[FileClassification] = []
            for fcls in p2_candidates:
                if fcls.folder in intrabatch_probs:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid,
                        fcls.folder,
                        fcls.kind,
                        "fail",
                        tree_id=tree_ids_by_folder.get(fcls.folder),
                        reasons=intrabatch_probs[fcls.folder],
                        claims_hash=claims_hash_by_folder.get(fcls.folder),
                    )
                else:
                    surviving_p2.append(fcls)
            p2_candidates = surviving_p2

        if p2_candidates:
            with tempfile.TemporaryDirectory(prefix="a4b_gate_p2_") as p2_tmp_str:
                phase2_outcomes, existing_invalid_notes = _run_phase2_with_bisection(
                    repo_root,
                    p2_candidates,
                    raw_blobs_by_folder,
                    work_tmp=Path(p2_tmp_str),
                    main_invalid_by_folder=main_invalid_by_folder,
                    main_invalid_conf_by_folder=main_invalid_conf_by_folder,
                    main_disputed_by_folder=main_disputed_by_folder,
                    phase2_end=phase2_end,
                    main_invalid_bp_by_folder=main_invalid_bp_by_folder,
                )
        p1_candidates = p2_candidates

    if p1_candidates and runner is not None:
        batch_entries_r: list[dict[str, Any]] = []
        p2_candidates_r: list[FileClassification] = []
        for fcls in sorted(p1_candidates, key=lambda c: (c.pmcid, c.folder)):
            tree_id = tree_ids_by_folder.get(fcls.folder)
            docs = (stage_results.get(fcls.folder) or {}).get("docs") or {}
            paper_doc = docs.get("paper") or {}
            claims_doc = docs.get("claims")
            if fcls.kind in ("new", "new_with_data"):
                parsed_pmid = str(paper_doc.get("pmid")) if paper_doc.get("pmid") is not None else None
                parsed_doi = str(paper_doc.get("doi")) if paper_doc.get("doi") is not None else None
                if main_dup_index is not None:
                    parsed_dups = check_duplicate_ids_against_index(
                        main_dup_index, fcls.pmcid, parsed_pmid, parsed_doi
                    )
                else:
                    parsed_dups = find_duplicate_ids_on_main(
                        repo_root, fcls.pmcid, parsed_pmid, parsed_doi, use_yaml=True,
                    )
                if parsed_dups:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid,
                        fcls.folder,
                        fcls.kind,
                        "fail",
                        tree_id=tree_id,
                        reasons=parsed_dups,
                        claims_hash=claims_hash_by_folder.get(fcls.folder),
                    )
                    continue
            p2_candidates_r.append(fcls)
            batch_entries_r.append(
                {
                    "pmcid": fcls.pmcid,
                    "folder": fcls.folder,
                    "kind": fcls.kind,
                    "changed_files": set(fcls.files_by_name),
                    "paper_doc": paper_doc,
                    "claims_doc": claims_doc,
                }
            )
        intrabatch_probs_r = find_intrabatch_collisions(batch_entries_r)
        if intrabatch_probs_r:
            surviving_r: list[FileClassification] = []
            for fcls in p2_candidates_r:
                if fcls.folder in intrabatch_probs_r:
                    records_by_folder[fcls.folder] = _make_result_record(
                        fcls.pmcid,
                        fcls.folder,
                        fcls.kind,
                        "fail",
                        tree_id=tree_ids_by_folder.get(fcls.folder),
                        reasons=intrabatch_probs_r[fcls.folder],
                        claims_hash=claims_hash_by_folder.get(fcls.folder),
                    )
                else:
                    surviving_r.append(fcls)
            p2_candidates_r = surviving_r
        p1_candidates = p2_candidates_r

    for line in existing_invalid_notes:
        print(f"note: review already invalid on main, not caused by this pull request: {line}", file=sys.stderr)

    batch_body_flags = (
        _check_batch_body_rules(pr.get("body"), pr.get("title"), {c.pmcid for c in per_folder if c.pmcid})
        if is_batch_pr
        else {}
    )
    batch_repro_used = 0
    single_mode: str | None = None
    conflict_stats_cache: dict[str, dict[str, Any]] | None = None

    for fcls in sorted(p1_candidates, key=lambda c: (c.pmcid, c.folder)):
        folder_author_id, folder_author_login = (
            submit_contributors[fcls.folder] if is_submit_batch else (author_id, author_login)
        )
        tree_id = tree_ids_by_folder.get(fcls.folder)
        chash = claims_hash_by_folder.get(fcls.folder)
        raw_blobs = raw_blobs_by_folder[fcls.folder]
        stage_out = stage_results.get(fcls.folder) or {}
        docs = stage_out.get("docs") or {}
        paper_doc = docs.get("paper") or {}
        data_doc = docs.get("data") or {}
        repro_docs = docs.get("reproductions") or {}
        ctx = folder_ctx[fcls.folder]
        is_suggestion = bool(ctx["is_suggestion"])
        main_contributor = ctx["main_contributor"]
        is_own_data_edit = bool(ctx["is_own_data_edit"])
        data_owner_id = ctx["data_owner_id"]
        main_data_doc = ctx["main_data_doc"]
        main_data_xcheck_errs = ctx["main_data_xcheck_errs"]
        main_review_flags = ctx["main_review_flags"]
        main_confirm_flags = ctx["main_confirm_flags"]
        main_bp_flags = ctx["main_bp_flags"]
        review_flag_reasons: list[str] = []

        meta_problems: list[str] = []
        if fcls.kind in ("new", "new_with_data", "edit"):
            if paper_doc.get("schema_version") != "0.4":
                meta_problems.append(f"schema_version must be '0.4', got {paper_doc.get('schema_version')!r}")
            for doc_key in ("experiments", "claims"):
                sub_doc = docs.get(doc_key)
                if isinstance(sub_doc, dict) and sub_doc.get("schema_version") != "0.4":
                    meta_problems.append(
                        f"{doc_key}.yaml schema_version must be '0.4', got {sub_doc.get('schema_version')!r} "
                        "(mixed older/0.4 folders are refused; rewrite the whole folder as '0.4')"
                    )
            if paper_doc.get("paper_id") != fcls.pmcid or paper_doc.get("pmcid") != fcls.pmcid:
                meta_problems.append(f"paper_id and pmcid must both equal {fcls.pmcid!r}")
            if paper_doc.get("access_status") not in ALLOWED_ACCESS_STATUSES:
                meta_problems.append(f"access_status must be one of {list(ALLOWED_ACCESS_STATUSES)}")
            prov = paper_doc.get("provenance")
            if not isinstance(prov, dict):
                meta_problems.append("paper.yaml must contain a provenance mapping")
                contributor = None
            else:
                contributor = prov.get("contributor")
                if not isinstance(contributor, str) or not contributor or contributor == "demo_seed":
                    meta_problems.append("provenance.contributor must be a valid GitHub login and not 'demo_seed'")
                else:
                    meta_problems.extend(
                        _cross_check_paper_provenance(raw_blobs["paper.yaml"], paper_doc, label="paper.yaml")
                    )
            if contributor is not None:
                if is_suggestion:
                    if contributor != main_contributor:
                        meta_problems.append(
                            f"suggestion must leave provenance.contributor unchanged ({main_contributor!r}), got {contributor!r}"
                        )
                else:
                    if contributor != folder_author_login:
                        meta_problems.append(
                            f"provenance.contributor {contributor!r} must equal pull request author {folder_author_login!r}"
                        )

        replaceable_junk_reasons: list[str] = []
        if fcls.kind in ("new_with_data", "data_add", "data_edit"):
            if not isinstance(data_doc, dict):
                meta_problems.append("data.yaml must be a YAML mapping")
            else:
                meta_problems.extend(
                    _cross_check_data_provenance(raw_blobs["data.yaml"], data_doc, label="data.yaml")
                )
                d_prov = data_doc.get("provenance") if isinstance(data_doc.get("provenance"), dict) else {}
                d_contrib = d_prov.get("contributor")
                d_uid = d_prov.get("contributor_id")
                if fcls.kind in ("new_with_data", "data_add") or is_own_data_edit:
                    meta_problems.extend(
                        _check_data_provenance_matches_author(
                            data_doc.get("paper_id"),
                            d_contrib,
                            d_uid,
                            label="data.yaml",
                            expected_pmcid=fcls.pmcid,
                            author_login=folder_author_login,
                            author_id=folder_author_id,
                        )
                    )
                else:
                    meta_problems.extend(main_data_xcheck_errs)
                    main_d_prov = (main_data_doc.get("provenance") or {}) if isinstance(main_data_doc, dict) else {}
                    main_d_contrib = main_d_prov.get("contributor")
                    main_d_uid = main_d_prov.get("contributor_id")
                    if data_doc.get("paper_id") != fcls.pmcid:
                        meta_problems.append(f"data.yaml paper_id {data_doc.get('paper_id')!r} must equal {fcls.pmcid!r}")
                    same_prov = (
                        not isinstance(d_uid, bool)
                        and d_uid == main_d_uid
                        and isinstance(d_contrib, str)
                        and isinstance(main_d_contrib, str)
                        and d_contrib.lower() == main_d_contrib.lower()
                    )
                    if same_prov:
                        is_suggestion = True
                    else:
                        author_matches = not _check_data_provenance_matches_author(
                            data_doc.get("paper_id"),
                            d_contrib,
                            d_uid,
                            label="data.yaml",
                            expected_pmcid=fcls.pmcid,
                            author_login=author_login,
                            author_id=author_id,
                        )
                        if author_matches and _main_data_is_replaceable_junk(repo_root, fcls.folder):
                            replaceable_junk_reasons.append(
                                f"data.yaml replacement for replaceable_junk entry by {author_login} requires owner review"
                            )
                        else:
                            meta_problems.append(
                                "third-party data.yaml edit must keep original provenance (as a suggestion) "
                                "unless the main entry is flagged replaceable_junk"
                            )

        if fcls.kind == "reproduction_add":
            import yaml
            from a4b.paper_check_v02 import _NoAliasLoader

            repro_rel = next(iter(fcls.files_by_name))
            repro_doc = repro_docs.get(repro_rel)
            if not isinstance(repro_doc, dict):
                meta_problems.append(f"{repro_rel} must be a YAML mapping")
            else:
                meta_problems.extend(
                    _cross_check_data_provenance(raw_blobs[repro_rel], repro_doc, label=repro_rel)
                )
                r_prov = repro_doc.get("provenance") if isinstance(repro_doc.get("provenance"), dict) else {}
                meta_problems.extend(
                    _check_data_provenance_matches_author(
                        repro_doc.get("paper_id"),
                        r_prov.get("contributor"),
                        r_prov.get("contributor_id"),
                        label=repro_rel,
                        expected_pmcid=fcls.pmcid,
                        author_login=author_login,
                        author_id=author_id,
                    )
                )
            try:
                main_data_bytes = (repo_root / fcls.folder / "data.yaml").read_bytes()
                main_data_doc = yaml.load(main_data_bytes.decode("utf-8"), Loader=_NoAliasLoader)
            except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
                raise GateError(f"main {fcls.folder}/data.yaml is invalid YAML: {exc}") from exc
            meta_problems.extend(
                _cross_check_data_provenance(main_data_bytes, main_data_doc, label=f"{fcls.folder}/data.yaml (main)")
            )
            main_d_prov = (main_data_doc.get("provenance") or {}) if isinstance(main_data_doc, dict) else {}
            main_d_uid = main_d_prov.get("contributor_id")
            data_owner_id = main_d_uid if (type(main_d_uid) is int and main_d_uid >= 1) else None
            self_reason = _self_reproduction_reason(
                author_login,
                author_id,
                data_owner_id,
                main_d_prov.get("contributor"),
                main_d_uid,
            )
            if self_reason:
                meta_problems.append(self_reason)
            for existing_rel, existing_doc in sorted(repro_docs.items()):
                if existing_rel == repro_rel or not isinstance(existing_doc, dict):
                    continue
                meta_problems.extend(
                    _cross_check_data_provenance(raw_blobs[existing_rel], existing_doc, label=existing_rel)
                )
                ex_uid = (existing_doc.get("provenance") or {}).get("contributor_id")
                if not isinstance(ex_uid, bool) and ex_uid == author_id:
                    meta_problems.append(
                        f"duplicate reproduction by contributor_id {author_id} (already in {existing_rel})"
                    )

        if fcls.kind == "edit" and "paper.yaml" in fcls.files_by_name and paper_doc.get("access_status") != "open_access_reuse":
            import yaml
            from a4b.paper_check_v02 import _NoAliasLoader

            main_folder = repo_root / fcls.folder
            stored_reviews = (main_folder / "reviews").is_dir() and any((main_folder / "reviews").glob("*.yaml"))
            try:
                main_paper = yaml.load((main_folder / "paper.yaml").read_text(encoding="utf-8"), Loader=_NoAliasLoader)
            except Exception:
                was_open = True
            else:
                was_open = not isinstance(main_paper, dict) or main_paper.get("access_status") == "open_access_reuse"
            if stored_reviews and was_open:
                review_flag_reasons.append(
                    f"access_status changes from open_access_reuse to {paper_doc.get('access_status')!r} on a paper whose reviews store quotes; owner review"
                )

        if fcls.kind in ("review_add", "review_amend"):
            if paper_doc.get("access_status") != "open_access_reuse" and not any("access_status" in r for r in main_review_flags):
                review_flag_reasons.append(
                    f"access_status is {paper_doc.get('access_status')!r}; only open_access_reuse papers take reviews"
                )

        if fcls.kind == "confirmation_add":
            if paper_doc.get("access_status") not in ("free_to_read_no_reuse", "closed_access") and not any("access_status" in r for r in main_confirm_flags):
                review_flag_reasons.append(
                    f"access_status is {paper_doc.get('access_status')!r}; confirmations are for paywalled or non-reuse papers; owner review"
                )

        if not is_batch_pr:
            single_mode = "suggestion" if is_suggestion else fcls.kind

        if meta_problems:
            records_by_folder[fcls.folder] = _make_result_record(
                fcls.pmcid, fcls.folder, fcls.kind, "fail", tree_id=tree_id, reasons=meta_problems, claims_hash=chash
            )
            continue

        if fcls.kind in ("new_with_data", "data_add", "data_edit"):
            orphaned = (stage_out.get("check_data") or {}).get("orphaned_claims") or []
            if orphaned:
                claim_ids = sorted({str(o.get("claim_id") or "") for o in orphaned if isinstance(o, dict)})
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "fail",
                    tree_id=tree_id,
                    reasons=[f"claim_evidence names claim_id(s) not in claims.yaml: {', '.join(claim_ids)}"],
                    claims_hash=chash,
                )
                continue

        p2_status, p2_reasons = phase2_outcomes.get(
            fcls.folder, ("not_checked", [f"not checked: missing Phase-2 outcome for {fcls.folder}"])
        )
        if p2_status != "pass":
            records_by_folder[fcls.folder] = _make_result_record(
                fcls.pmcid,
                fcls.folder,
                fcls.kind,
                "not_checked" if p2_status == "not_checked" else "fail",
                tree_id=tree_id,
                reasons=p2_reasons,
                claims_hash=chash,
            )
            continue

        cp_out = stage_out.get("check_paper") or {}
        completeness_summary = _build_completeness_summary(cp_out)

        soft_limit_reasons = check_soft_limits(raw_blobs, docs, classification=fcls)
        body_reasons = (
            list(batch_body_flags.get(fcls.pmcid, []))
            if is_batch_pr
            else check_body_rules(pr.get("body"), fcls.pmcid, pr.get("title"))
        )
        orphan_edit_reasons: list[str] = []
        if fcls.kind == "edit" and "claims.yaml" in fcls.files_by_name and "data.yaml" in raw_blobs:
            cd_out = stage_out.get("check_data") or {}
            orphaned = cd_out.get("orphaned_claims") or []
            if orphaned:
                claim_ids = sorted({str(o.get("claim_id") or "") for o in orphaned if isinstance(o, dict) and o.get("claim_id")})
                orphan_edit_reasons.append(
                    f"editing claims.yaml orphaned {len(orphaned)} claim_evidence row(s) in data.yaml: "
                    f"{', '.join(claim_ids) or 'unknown'}"
                )
        flag_reasons = (
            soft_limit_reasons
            + body_reasons
            + replaceable_junk_reasons
            + main_review_flags
            + main_confirm_flags
            + ctx["main_ssa_flags"]
            + ctx["ssa_flag_reasons"]
            + main_bp_flags
            + review_flag_reasons
            + orphan_edit_reasons
        )
        high_conflict_reasons: list[str] = []
        if fcls.kind in ("new", "new_with_data"):
            if conflict_stats_cache is None:
                conflict_stats_cache = _load_contributor_conflict_stats(
                    repo_root, invalid_reviews=conflict_invalid_reviews
                )
                if conflict_invalid_reviews and tracker is not None and hasattr(tracker, "record_warning"):
                    tracker.record_warning(
                        f"{len(conflict_invalid_reviews)} invalid review(s) skipped while computing contributor conflict stats"
                    )
            high_conflict_reasons = _check_author_high_conflict(conflict_stats_cache, folder_author_login)
            flag_reasons = flag_reasons + high_conflict_reasons

        if flag_reasons:
            if body_reasons and not soft_limit_reasons:
                subtype = "blocked"
            elif soft_limit_reasons:
                subtype = "soft_limit"
            elif high_conflict_reasons and len(flag_reasons) == len(high_conflict_reasons):
                subtype = "high_conflict_hold"
            else:
                subtype = "owner_flag"
            records_by_folder[fcls.folder] = _make_result_record(
                fcls.pmcid,
                fcls.folder,
                fcls.kind,
                "need_owner",
                tree_id=tree_id,
                subtype=subtype,
                reasons=flag_reasons,
                claims_hash=chash,
                completeness=completeness_summary,
            )
            continue

        if is_suggestion and not approved_by_comment:
            records_by_folder[fcls.folder] = _make_result_record(
                fcls.pmcid,
                fcls.folder,
                fcls.kind,
                "need_owner",
                tree_id=tree_id,
                subtype="third_party_suggestion",
                reasons=["passed all checks; awaiting contributor or owner approval"],
                claims_hash=chash,
                completeness=completeness_summary,
            )
            continue

        if (
            fcls.kind in ("new", "new_with_data")
            and paper_doc.get("kind") == "research"
            and completeness_summary is not None
            and completeness_summary.get("severe_sparse_flag")
        ):
            records_by_folder[fcls.folder] = _make_result_record(
                fcls.pmcid,
                fcls.folder,
                fcls.kind,
                "need_owner",
                tree_id=tree_id,
                subtype="sparse_suggest",
                reasons=_sparse_suggest_reasons(completeness_summary),
                claims_hash=chash,
                completeness=completeness_summary,
            )
            continue

        if fcls.kind == "reproduction_add":
            if main_receipt_count is None:
                main_receipt_count = count_receipts_by_id(repo_root, author_id)
            _, cap_errs = check_batch_receipt_cap(
                repo_root,
                author_id,
                [fcls.pmcid],
                main_count=main_receipt_count + batch_repro_used,
            )
            if fcls.pmcid in cap_errs:
                if main_receipt_count < DATA_RECEIPT_CAP_PER_DAY:
                    cap_msg = (
                        f"reproduction cap reached: contributor id {author_id} has {main_receipt_count} "
                        f"receipts merged in the last {DATA_RECEIPT_WINDOW_HOURS} h and {batch_repro_used} "
                        f"earlier passing receipt(s) in this batch (cap {DATA_RECEIPT_CAP_PER_DAY})"
                    )
                else:
                    cap_msg = cap_errs[fcls.pmcid]
                records_by_folder[fcls.folder] = _make_result_record(
                    fcls.pmcid,
                    fcls.folder,
                    fcls.kind,
                    "fail",
                    tree_id=tree_id,
                    reasons=[cap_msg],
                    claims_hash=chash,
                )
                continue
            batch_repro_used += 1

        rec = _make_result_record(
            fcls.pmcid,
            fcls.folder,
            fcls.kind,
            "pass",
            tree_id=tree_id,
            claims_hash=chash,
            completeness=completeness_summary,
        )
        if fcls.kind == "review_add":
            rhash = _checked_reviews_hint(repo_root / fcls.folder)
            if rhash:
                rec["reviews_hash"] = rhash
        records_by_folder[fcls.folder] = rec

    if per_folder and all(fcls.kind == "tooling" for fcls in per_folder):
        return result("tooling", "", [], mode="tooling")
    missing_folders = [fcls.folder for fcls in per_folder if fcls.folder not in records_by_folder]
    if missing_folders:
        raise GateError(f"missing verdict record(s) for touched folder(s): {', '.join(missing_folders)}")
    final_results = [records_by_folder[fcls.folder] for fcls in per_folder]
    assert len(final_results) == len(per_folder)
    pr_verdict, pr_mode, counts = _rollup_batch_results(final_results, single_mode=single_mode)
    return emit_v2(pr_verdict, pr_mode, final_results, counts)

