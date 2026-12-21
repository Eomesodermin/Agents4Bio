"""Pure scanners, stdlib YAML/provenance/review parsers, file classification, and bare git verification."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from types import MappingProxyType
import unicodedata
from typing import Any

from _paper_gate.common import (
    APP_BOT_ID,
    APP_BOT_LOGIN,
    APPROVE_RE,
    BATCH_MAX_PAPERS,
    BLIND_PASS_AUTO_MERGE,
    BLIND_PASS_MAX_FILES,
    BLIND_PASS_PATH_RE,
    BLIND_PASS_REL_RE,
    BLIND_PASS_SLOTS,
    CHECKED_CLAIMS_RE,
    CHECKED_REVIEWS_RE,
    CONFIRMATION_AUTO_MERGE,
    CONFIRMATION_MAX_FILES,
    CONFIRMATION_PATH_RE,
    CONFIRMATION_REL_RE,
    CONFIRMATION_SLOTS,
    DATA_AUTO_MERGE,
    DATA_PATH_RE,
    DATA_RECEIPT_CAP_PER_DAY,
    DATA_RECEIPT_WINDOW_HOURS,
    ENTRY_FILES,
    FAILED_LABEL,
    FileClassification,
    GHOST_USER_ID,
    GHOST_USER_LOGIN,
    GITHUB_ACTIONS_BOT_ID,
    GITHUB_ACTIONS_BOT_LOGIN,
    GateError,
    GitHubAPI,
    GitHubHTTPError,
    MAX_BLIND_PASS_YAML_BYTES,
    MAX_CITATIONS,
    MAX_CLAIMS,
    MAX_CONFIRMATION_YAML_BYTES,
    MAX_DATA_YAML_BYTES,
    MAX_FETCH_BLOB_BYTES,
    MAX_FILE_BYTES,
    MAX_INT_TEXT,
    MAX_OPEN_FAILING_OR_DRAFT_PRS,
    MAX_PAPER_YAML_LINE_CHARS,
    MAX_PR_BODY_CHARS,
    MAX_PR_COMMITS,
    MAX_PR_FILES,
    MAX_RECEIPTS_SCANNED,
    MAX_REPRO_YAML_BYTES,
    MAX_REPRODUCTION_FILES,
    MAX_REVIEW_YAML_BYTES,
    MAX_SAMPLE_SHEET_AUDIT_YAML_BYTES,
    MAX_SAMPLE_SHEET_BYTES,
    MAX_STRING_CHARS,
    MAX_YAML_DEPTH,
    PAPER_PATH_RE,
    PMCID_RE,
    READ_APP_BOT_ID,
    READ_APP_BOT_LOGIN,
    REPRO_PATH_RE,
    REPRO_REL_RE,
    REPRODUCTION_AUTO_MERGE,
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
    SUBMIT_BATCH_BRANCH_PREFIX,
    SUBMIT_BATCH_ID_RE,
    BODY_BLOCKED_RE,
    BODY_DATASET_RE,
    BODY_PAPER_RE,
    DATASET_CONTRAST_REL_RE,
    DATASET_FIXTURE_REL_RE,
    DATASET_PATH_RE,
    DATASET_SPEC_AUTO_MERGE,
    TITLE_PMC_RE,
    _HEX64_RE,
    _YAML_SCALAR_RE,
    _git,
    _is_ghost_user,
    is_batch_merge_bot_pr,
    is_submit_batch_pr,
    validate_login,
)

# ---------------------------------------------------------------- pure checks & scanners


FORBIDDEN_EXTRA_CODEPOINTS = frozenset({0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800})
FORBIDDEN_UNICODE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp", "Cn"})


def scan_raw_bytes(filename: str, raw: bytes, *, allow_tabs: bool = False) -> list[str]:
    """Refuse non-UTF-8 and Unicode Cc (except newline, and tab if allowed), Cf, Cs, Co, Zl, Zp, Cn, variation selectors, and invisible fillers."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"{filename}: invalid UTF-8 at byte {exc.start} ({exc.reason})"]
    problems: list[str] = []
    line = 1
    col = 0
    for ch in text:
        if ch == "\n":
            line += 1
            col = 0
            continue
        col += 1
        if allow_tabs and ch == "\t":
            continue
        cp = ord(ch)
        cat = unicodedata.category(ch)
        is_vs = (0xFE00 <= cp <= 0xFE0F) or (0xE0100 <= cp <= 0xE01EF)
        is_extra = cp in FORBIDDEN_EXTRA_CODEPOINTS
        if cat in FORBIDDEN_UNICODE_CATEGORIES or is_vs or is_extra:
            kind = "variation selector" if is_vs else "invisible filler" if is_extra else f"category {cat}"
            problems.append(f"{filename}:{line}:{col}: forbidden character U+{cp:04X} ({kind})")
            if len(problems) >= 10:
                problems.append(f"{filename}: further forbidden characters omitted")
                break
    return problems


def yaml_max_depth(obj: Any, current: int = 0) -> int:
    if isinstance(obj, dict):
        if not obj:
            return current + 1
        return max(yaml_max_depth(v, current + 1) for v in obj.values())
    if isinstance(obj, (list, tuple, set, frozenset)):
        if not obj:
            return current + 1
        return max(yaml_max_depth(v, current + 1) for v in obj)
    return current


def _match_entry_path(path: str) -> tuple[str, str, str] | None:
    """Match a PR path against core entry files, data.yaml, reproductions/<login>.yaml, reviews/<login>.yaml, confirmations/<login>.yaml or blind_passes/<login>.yaml."""
    if m := PAPER_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"{m.group(3)}.yaml"
    if m := DATA_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), "data.yaml"
    if m := REPRO_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"reproductions/{m.group(3)}.yaml"
    if m := REVIEW_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"reviews/{m.group(3)}.yaml"
    if m := CONFIRMATION_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"confirmations/{m.group(3)}.yaml"
    if m := SAMPLE_SHEET_AUDIT_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"sample_sheet_audits/{m.group(3)}.yaml"
    if m := BLIND_PASS_PATH_RE.fullmatch(path):
        return m.group(1), m.group(2), f"blind_passes/{m.group(3)}.yaml"
    return None


def _match_dataset_entry_path(path: str) -> tuple[str, str] | None:
    """Match `datasets/<dataset_id>/<rel_name>` and return `(dataset_id, rel_name)` or None."""
    m = DATASET_PATH_RE.fullmatch(path)
    if not m:
        return None
    dataset_id, rel_name = m.group(1), m.group(2)
    if (
        not rel_name
        or rel_name.startswith("/")
        or "\\" in rel_name
        or ".." in dataset_id
        or ".." in rel_name
        or any(seg in ("", ".", "..") for seg in rel_name.split("/"))
    ):
        return None
    return dataset_id, rel_name


def _is_allowed_dataset_declarative_rel(rel: str) -> bool:
    if rel in ("manifest.yaml", "dataset_spec.yaml", "samples.tsv"):
        return True
    if DATASET_CONTRAST_REL_RE.fullmatch(rel):
        return True
    if DATASET_FIXTURE_REL_RE.fullmatch(rel):
        return True
    return False


def _canonical_yaml_value(obj: Any) -> str:
    """Deterministic text of a parsed YAML value, kept equal to a4b.claims_hash._canonical (a test compares them)."""
    import datetime

    if obj is None:
        return "n"
    if isinstance(obj, bool):
        return f"b{int(obj)}"
    if isinstance(obj, int):
        return f"i{obj:x}"
    if isinstance(obj, float):
        return f"f{obj!r}"
    if isinstance(obj, str):
        return "s" + json.dumps(obj, ensure_ascii=True)
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return f"t{type(obj).__name__}:{obj.isoformat()}"
    if isinstance(obj, bytes):
        return "x" + obj.hex()
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_canonical_yaml_value(v) for v in obj) + "]"
    if isinstance(obj, (set, frozenset)):
        return "<" + ",".join(sorted(_canonical_yaml_value(v) for v in obj)) + ">"
    if isinstance(obj, dict):
        return "{" + ",".join(sorted(f"{_canonical_yaml_value(k)}:{_canonical_yaml_value(v)}" for k, v in obj.items())) + "}"
    raise GateError(f"cannot canonicalise a {type(obj).__name__}")


def _claims_sort_key(entry: Any) -> tuple[str, str]:
    """The canonical text of an entry's claim_id, then of the whole entry. An entry that is not a mapping or has no
    claim_id sorts after the rest. Text compares with text, so the sort never mixes types."""
    cid = _canonical_yaml_value(entry["claim_id"]) if isinstance(entry, dict) and "claim_id" in entry else "~"
    return cid, _canonical_yaml_value(entry)


def _claims_sorted(doc: Any) -> Any:
    """`doc` with its top-level `claims` list in claim_id order, so reordering the claims is not a content change. A
    document whose `claims` is missing or not a list is left as it is. Any list gets an order, and a missing, non-string
    or repeated claim_id, or an entry that is not a mapping, never raises."""
    if not isinstance(doc, dict) or not isinstance(doc.get("claims"), list):
        return doc
    return {**doc, "claims": sorted(doc["claims"], key=_claims_sort_key)}


def claims_content_sha256(raw: bytes) -> str:
    """sha256 of the canonical form of a parsed claims.yaml: comments, whitespace, quoting, mapping key order and the
    order of the top-level claims do not change it, and the order of every other list does. Equal to
    a4b.claims_hash.claims_content_sha256. Raises GateError when the bytes do not parse,
    or when PyYAML is not installed (the merge job installs nothing and gets the hash from the check job)."""
    try:
        import yaml
    except ImportError as exc:
        raise GateError("PyYAML is required to hash the content of claims.yaml") from exc

    class _Bounded(yaml.SafeLoader):
        """Refuses aliases, nesting deeper than MAX_YAML_DEPTH and int text longer than MAX_INT_TEXT, as
        a4b.yaml_bounds.BoundedSafeLoader does."""

        def __init__(self, stream: Any) -> None:
            super().__init__(stream)
            self._bounded_depth = 0

        def compose_node(self, parent: Any, index: Any) -> Any:
            if self.check_event(yaml.AliasEvent):
                raise GateError("claims.yaml uses a YAML alias")
            nested = self.check_event(yaml.SequenceStartEvent, yaml.MappingStartEvent)
            if nested:
                self._bounded_depth += 1
                if self._bounded_depth > MAX_YAML_DEPTH:
                    raise GateError(f"YAML nesting depth exceeds {MAX_YAML_DEPTH}")
            try:
                node = super().compose_node(parent, index)
            finally:
                if nested:
                    self._bounded_depth -= 1
            if isinstance(node, yaml.ScalarNode) and node.tag == "tag:yaml.org,2002:int" and len(node.value) > MAX_INT_TEXT:
                raise GateError(f"integer longer than {MAX_INT_TEXT} characters")
            return node

    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_Bounded)
        return hashlib.sha256(_canonical_yaml_value(_claims_sorted(doc)).encode("utf-8")).hexdigest()
    except GateError:
        raise
    except Exception as exc:
        raise GateError(f"claims.yaml cannot be parsed for its content hash: {type(exc).__name__}: {exc}") from exc


_CONTENT_SHA_HINTS: dict[str, str] = {}
_REVIEW_FRESH_HINTS: dict[str, int] = {}
_FRESH_REVIEW_COUNT_CACHE: OrderedDict[tuple[Any, ...], int] = OrderedDict()
_REVIEW_CHANGES_CACHE: OrderedDict[tuple[str, str, str], list[tuple[Any, ...]]] = OrderedDict()
_FRESH_REVIEW_COUNT_CACHE_MAX = 128


def set_checked_claims(value: str | None) -> None:
    """Give the merge job the content hash the check job computed for main's claims.yaml, as `<sha256 of the bytes>:<content
    hash>`. The merge job installs nothing, so it may have no PyYAML. A hint applies only to bytes with that sha256."""
    _CONTENT_SHA_HINTS.clear()
    if value:
        m = CHECKED_CLAIMS_RE.fullmatch(value)
        if not m:
            raise GateError(f"invalid checked claims hash: {value!r}")
        _CONTENT_SHA_HINTS[m.group(1)] = m.group(2)


def set_checked_reviews(value: str | None) -> None:
    """Give the merge job the fresh review count computed by `check` for main's folder state, as `<state_sha>:<count>`."""
    _REVIEW_FRESH_HINTS.clear()
    if value:
        m = CHECKED_REVIEWS_RE.fullmatch(value)
        if not m:
            raise GateError(f"invalid checked reviews hash: {value!r}")
        _REVIEW_FRESH_HINTS[m.group(1)] = int(m.group(2))


def _review_fresh_state_sha(claims_raw: bytes, exp_raw: bytes, files: Sequence[Path]) -> str:
    """Deterministic SHA-256 of main's `claims.yaml`, `experiments.yaml`, and sorted `reviews/*.yaml` bytes."""
    h = hashlib.sha256()
    h.update(hashlib.sha256(claims_raw).digest())
    h.update(hashlib.sha256(exp_raw).digest())
    for path in sorted(files, key=lambda p: p.name):
        h.update(path.name.encode("utf-8"))
        h.update(b"\0")
        h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


def _checked_reviews_hint(folder_dir: Path) -> str | None:
    """Compute `<state_sha>:<fresh_count>` on main when `reviews/` and `experiments.yaml` both exist, else None."""
    review_dir = folder_dir / "reviews"
    exp_path = folder_dir / "experiments.yaml"
    if not review_dir.is_dir() or review_dir.is_symlink() or not exp_path.is_file() or exp_path.is_symlink():
        return None
    files = [p for p in review_dir.iterdir() if p.name.endswith(".yaml")]
    if not files:
        return None
    try:
        claims_raw = (folder_dir / "claims.yaml").read_bytes()
        exp_raw = exp_path.read_bytes()
        for p in files:
            if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_REVIEW_YAML_BYTES:
                return None
        state_sha = _review_fresh_state_sha(claims_raw, exp_raw, files)
    except OSError:
        return None
    return f"{state_sha}:{_fresh_review_count(folder_dir)}"


def _main_content_sha(claims_raw: bytes) -> str:
    """The content hash of claims bytes: the checked hint for these exact bytes if the merge job was given one, else computed."""
    hint = _CONTENT_SHA_HINTS.get(hashlib.sha256(claims_raw).hexdigest())
    return hint if hint is not None else claims_content_sha256(claims_raw)


def _claims_hash_problem(raw: bytes) -> str | None:
    """A refusal reason when claims.yaml cannot be content-hashed. A claims.yaml that cannot be hashed would hold every
    review slot of its paper for good, so it is refused at add and at edit."""
    try:
        claims_content_sha256(raw)
    except GateError as exc:
        return f"claims.yaml: its content cannot be hashed for review freshness, so it is refused ({exc})"
    return None


def _review_text_is_fresh(raw_text: str, raw_sha: str, content_sha: str) -> bool:
    """Whether a review file counts toward the slots on claims freshness. A review carrying `claims_content_sha256` is
    stale only when that is a 64-hex string that differs from the content hash of main's claims.yaml. One without the
    key is compared on `claims_sha256` against the raw hash. A value that is not a readable string never frees a slot."""
    if any(line.startswith("claims_content_sha256:") for line in raw_text.split("\n")):
        got = _top_level_scalar(raw_text, "claims_content_sha256")
        return not (isinstance(got, str) and _HEX64_RE.match(got) and got != content_sha)
    got = _top_level_scalar(raw_text, "claims_sha256")
    return got == raw_sha or not (isinstance(got, str) and _HEX64_RE.match(got))


def _fresh_login_dir_count(
    folder_dir: Path,
    dirname: str,
    max_bytes: int,
    label: str,
    check_experiments: bool = False,
) -> int:
    """Files in `<folder_dir>/<dirname>` on main that count toward slots.

    When `check_experiments` is true and `experiments.yaml` exists, delegates to `a4b.reviews.fresh_review_files` so
    slot freeing matches KAN-368 canonical/dependency freshness (using `_REVIEW_FRESH_HINTS` only in stdlib-only merge
    runs lacking PyYAML). Any unreadable/symlink/non-regular file fails closed (counts as fresh).
    """
    sub_dir = folder_dir / dirname
    if not sub_dir.is_dir() or sub_dir.is_symlink():
        return 0
    files = [p for p in sub_dir.iterdir() if p.name.endswith(".yaml")]
    try:
        claims_raw = (folder_dir / "claims.yaml").read_bytes()
        raw_sha = hashlib.sha256(claims_raw).hexdigest()
        content_sha = _main_content_sha(claims_raw)
    except (OSError, GateError) as exc:
        print(f"note: cannot hash the content of {folder_dir.name}/claims.yaml, so every {label} counts as fresh: {exc}", file=sys.stderr)
        return len(files)

    exp_raw: bytes | None = None
    if check_experiments:
        exp_path = folder_dir / "experiments.yaml"
        try:
            if exp_path.is_symlink():
                raise OSError("experiments.yaml is a symlink")
            if exp_path.exists():
                if not exp_path.is_file():
                    raise OSError("experiments.yaml is not a regular file")
                exp_raw = exp_path.read_bytes()
        except OSError as exc:
            print(f"note: cannot read {folder_dir.name}/experiments.yaml, so every {label} counts as fresh: {exc}", file=sys.stderr)
            return len(files)

    if not files:
        return 0

    if check_experiments and exp_raw is not None:
        try:
            import yaml  # noqa: F401
            try:
                from a4b import reviews as reviews_mod
            except ImportError:
                src_dir = str(Path(__file__).resolve().parents[2] / "src")
                if src_dir not in sys.path:
                    sys.path.insert(0, src_dir)
                from a4b import reviews as reviews_mod
        except ImportError:
            exp_raw_sha = hashlib.sha256(exp_raw).hexdigest()
            fast_fresh = 0
            need_hint = False
            for path in files:
                try:
                    if path.is_symlink() or not path.is_file() or path.stat().st_size > max_bytes:
                        raise OSError
                    text = path.read_text(encoding="utf-8")
                    if not _review_text_is_fresh(text, raw_sha, content_sha):
                        continue
                    exp_lines = [ln for ln in text.split("\n") if ln.startswith("experiments_sha256:")]
                    got_exp = _top_level_scalar(text, "experiments_sha256") if len(exp_lines) == 1 else None
                    if len(exp_lines) == 1 and isinstance(got_exp, str) and _HEX64_RE.match(got_exp) and got_exp == exp_raw_sha:
                        fast_fresh += 1
                    else:
                        need_hint = True
                        break
                except (OSError, UnicodeDecodeError, GateError):
                    fast_fresh += 1
            if not need_hint:
                return fast_fresh
            try:
                for path in files:
                    if path.is_symlink() or not path.is_file() or path.stat().st_size > max_bytes:
                        raise OSError
                hint = _REVIEW_FRESH_HINTS.get(_review_fresh_state_sha(claims_raw, exp_raw, files))
                if hint is not None:
                    return hint
            except OSError:
                pass
            return len(files)
        unpatched = (
            getattr(reviews_mod.fresh_review_files, "__module__", "") == "a4b.reviews"
            and getattr(reviews_mod._scan_reviews_fast, "__module__", "") == "a4b.reviews"
            and getattr(reviews_mod._finish_fresh_review_files, "__module__", "") == "a4b.reviews"
            and getattr(reviews_mod._FirstFilings, "__module__", "") == "a4b.reviews"
            and getattr(reviews_mod._FirstFilings.experiments_for_reviews, "__module__", "") == "a4b.reviews"
            and getattr(reviews_mod.review_file_changes, "__module__", "") == "a4b.reviews"
            and getattr(reviews_mod._cat_file_batch, "__module__", "") == "a4b.reviews"
            and getattr(reviews_mod._git_stdout, "__module__", "") == "a4b.reviews"
            and getattr(reviews_mod.subprocess.run, "__module__", "") == "subprocess"
            and getattr(reviews_mod.subprocess.Popen, "__module__", "") == "subprocess"
        )
        cache_key: tuple[Any, ...] | None = None
        changes_key: tuple[str, str, str] | None = None
        if unpatched and getattr(subprocess.run, "__module__", "") == "subprocess":
            git_bin = shutil.which("git")
            git_state: tuple[str, str, str, str] | None = None
            if git_bin is not None:
                git_env = {**os.environ, "LC_ALL": "C"}
                try:
                    info = subprocess.run(
                        [git_bin, "-C", str(folder_dir), "rev-parse", "--git-dir", "--is-shallow-repository", "HEAD"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                        env=git_env,
                    )
                    lines = info.stdout.splitlines() if info.returncode == 0 else []
                    if len(lines) >= 3 and lines[1] == "false":
                        tracked = subprocess.run(
                            [git_bin, "-C", str(folder_dir), "ls-files", "-z", "--", dirname],
                            capture_output=True,
                            timeout=10,
                            check=False,
                            env=git_env,
                        )
                        if tracked.returncode == 0:
                            git_state = (
                                git_bin,
                                str((folder_dir / lines[0]).resolve()),
                                lines[2],
                                hashlib.sha256(tracked.stdout).hexdigest(),
                            )
                except (OSError, subprocess.SubprocessError):
                    git_state = None
            if git_state is not None:
                try:
                    file_sigs = tuple(
                        (p.name, hashlib.sha256(p.read_bytes()).hexdigest())
                        for p in sorted(files, key=lambda item: item.name)
                        if not p.is_symlink() and p.is_file() and p.stat().st_size <= max_bytes
                    )
                    if len(file_sigs) == len(files):
                        cache_key = (
                            str(folder_dir.resolve()),
                            dirname,
                            max_bytes,
                            raw_sha,
                            content_sha,
                            hashlib.sha256(exp_raw).hexdigest(),
                            file_sigs,
                            git_state,
                        )
                        changes_key = git_state[:3]
                except OSError:
                    cache_key = None
        if cache_key is not None and cache_key in _FRESH_REVIEW_COUNT_CACHE:
            _FRESH_REVIEW_COUNT_CACHE.move_to_end(cache_key)
            return _FRESH_REVIEW_COUNT_CACHE[cache_key]
        count = len(
            reviews_mod.fresh_review_files(
                folder_dir,
                files,
                claims_raw,
                raw_sha=raw_sha,
                content_sha=content_sha,
                check_experiments=True,
                max_bytes=max_bytes,
                changes_cache=_REVIEW_CHANGES_CACHE if changes_key is not None else None,
                changes_cache_key=changes_key,
            )
        )
        if cache_key is not None:
            _FRESH_REVIEW_COUNT_CACHE[cache_key] = count
            if len(_FRESH_REVIEW_COUNT_CACHE) > _FRESH_REVIEW_COUNT_CACHE_MAX:
                _FRESH_REVIEW_COUNT_CACHE.popitem(last=False)
        return count

    fresh = 0
    for path in files:
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > max_bytes:
                raise OSError
            text = path.read_text(encoding="utf-8")
            fresh += _review_text_is_fresh(text, raw_sha, content_sha)
        except (OSError, UnicodeDecodeError, GateError):
            fresh += 1
    return fresh


def _fresh_review_count(folder_dir: Path) -> int:
    """Review files on main that count toward REVIEW_SLOTS (see `_review_text_is_fresh`)."""
    return _fresh_login_dir_count(folder_dir, "reviews", MAX_REVIEW_YAML_BYTES, "review", check_experiments=True)


def _fresh_confirmation_count(folder_dir: Path) -> int:
    """Confirmation files on main that count toward CONFIRMATION_SLOTS (see `_review_text_is_fresh`)."""
    return _fresh_login_dir_count(folder_dir, "confirmations", MAX_CONFIRMATION_YAML_BYTES, "confirmation")


def _fresh_blind_pass_count(folder_dir: Path) -> int:
    """Blind second-pass files on main that count toward BLIND_PASS_SLOTS (see `_review_text_is_fresh`)."""
    return _fresh_login_dir_count(folder_dir, "blind_passes", MAX_BLIND_PASS_YAML_BYTES, "blind pass")


_FOLDER_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/")
_CLAIM_PMC_PREFIX_RE = re.compile(r"^(PMC[0-9]{1,12})\.")


def _validate_pr_file_list(
    files: list[dict[str, Any]],
    changed_files_count: int,
) -> tuple[FileClassification | None, list[dict[str, Any]]]:
    if changed_files_count > MAX_PR_FILES or len(files) > MAX_PR_FILES:
        return FileClassification("fail", reasons=[f"pull request changes more than {MAX_PR_FILES} files"]), []
    if not files:
        return FileClassification("fail", reasons=["pull request has no changed files"]), []
    if len(files) != changed_files_count:
        return (
            FileClassification(
                "fail",
                reasons=[f"pull request reports {changed_files_count} changed files but API returned {len(files)}"],
            ),
            [],
        )

    filenames = [str(f.get("filename") or "") for f in files]
    trusted_verif_paths = [
        p
        for f in files
        for p in (str(f.get("filename") or ""), str(f.get("previous_filename") or ""))
        if p and (p.lstrip("./").split("/", 1)[0] == "trusted_verifications")
    ]
    if trusted_verif_paths:
        return (
            FileClassification(
                "fail",
                reasons=[
                    "pull request cannot touch trusted_verifications/: "
                    + ", ".join(list(dict.fromkeys(trusted_verif_paths))[:5])
                ],
            ),
            [],
        )
    under_papers = [p for p in filenames if p.startswith("papers/")]
    under_datasets = [p for p in filenames if p.startswith("datasets/")]
    outside = [p for p in filenames if not p.startswith("papers/") and not p.startswith("datasets/")]

    if not under_papers and not under_datasets:
        return FileClassification("tooling", reasons=["no paths under papers/ or datasets/; tooling pull request"]), []
    if under_papers and under_datasets:
        return FileClassification("fail", reasons=["mixes paper entry with dataset path(s)"]), []
    if outside:
        kind_label = "paper" if under_papers else "dataset"
        return (
            FileClassification(
                "fail",
                reasons=[f"mixes {kind_label} entry with non-{kind_label} path(s): {', '.join(outside[:5])}"],
            ),
            [],
        )
    return None, files


def _classify_dataset_files(
    files: list[dict[str, Any]],
    repo_root: Path,
) -> FileClassification:
    ds_folders: set[str] = set()
    ds_by_name: dict[str, dict[str, Any]] = {}
    ds_statuses: set[str] = set()
    ds_flag_reasons: list[str] = []

    for f in files:
        path = str(f.get("filename") or "")
        prev = f.get("previous_filename")
        status = str(f.get("status") or "")
        ds_statuses.add(status)

        matched_ds = _match_dataset_entry_path(path)
        if matched_ds is None:
            return FileClassification(
                "fail",
                reasons=[f"invalid dataset path {path!r}; expected datasets/<dataset_id>/<file>"],
            )
        dataset_id, rel_name = matched_ds
        if isinstance(prev, str) and prev:
            prev_matched = _match_dataset_entry_path(prev)
            if prev_matched is None or prev_matched[0] != dataset_id:
                return FileClassification(
                    "fail",
                    reasons=[f"disallowed rename source or cross-folder rename from {prev!r} to {path!r}"],
                )
        if status in ("removed", "renamed"):
            ds_flag_reasons.append(f"file {path} has status {status!r}; deletions and renames need owner")
        ds_folders.add(dataset_id)
        ds_by_name[rel_name] = f

    if len(ds_folders) != 1:
        return FileClassification("fail", reasons=["pull request touches more than one dataset folder"])

    dataset_id = next(iter(ds_folders))
    rel_folder = f"datasets/{dataset_id}"
    folder_dir = repo_root / rel_folder

    py_files = [r for r in ds_by_name if r.lower().endswith(".py")]
    has_parse_py_in_pr = "parse.py" in ds_by_name
    has_parse_py_on_main = (folder_dir / "parse.py").exists() or (folder_dir / "parse.py").is_symlink()
    has_spec_in_pr = "dataset_spec.yaml" in ds_by_name
    has_spec_on_main = (folder_dir / "dataset_spec.yaml").exists() or (folder_dir / "dataset_spec.yaml").is_symlink()

    if (has_spec_in_pr or has_spec_on_main) and (py_files or has_parse_py_on_main):
        return FileClassification(
            "fail",
            dataset_id=dataset_id,
            folder=rel_folder,
            reasons=["dataset_spec.yaml cannot coexist with parse.py or any .py file"],
        )
    if has_parse_py_in_pr or has_parse_py_on_main:
        return FileClassification(
            "flag",
            dataset_id=dataset_id,
            folder=rel_folder,
            reasons=["dataset adapter (parse.py) requires owner review and is never auto-merged"],
        )
    if py_files:
        return FileClassification(
            "fail",
            dataset_id=dataset_id,
            folder=rel_folder,
            reasons=[f"Python file(s) refused in declarative dataset PR: {', '.join(sorted(py_files)[:5])}"],
        )
    if ds_flag_reasons:
        return FileClassification(
            "flag",
            dataset_id=dataset_id,
            folder=rel_folder,
            reasons=ds_flag_reasons,
        )

    disallowed = [r for r in ds_by_name if not _is_allowed_dataset_declarative_rel(r)]
    if disallowed:
        return FileClassification(
            "fail",
            dataset_id=dataset_id,
            folder=rel_folder,
            reasons=[f"disallowed file path(s) in declarative dataset PR: {', '.join(sorted(disallowed)[:5])}"],
        )
    if not (DATA_AUTO_MERGE and DATASET_SPEC_AUTO_MERGE):
        return FileClassification(
            "flag",
            dataset_id=dataset_id,
            folder=rel_folder,
            reasons=["declarative dataset_spec PRs need owner review while auto-merge is disabled"],
        )

    folder_exists_on_main = folder_dir.exists() or folder_dir.is_symlink()
    if ds_statuses == {"added"} and not folder_exists_on_main:
        has_contrast = any(DATASET_CONTRAST_REL_RE.fullmatch(r) for r in ds_by_name)
        if "manifest.yaml" not in ds_by_name or "dataset_spec.yaml" not in ds_by_name or not has_contrast:
            return FileClassification(
                "fail",
                dataset_id=dataset_id,
                folder=rel_folder,
                reasons=[
                    "new declarative dataset must include manifest.yaml, dataset_spec.yaml, and at least one contrasts/<name>.yaml"
                ],
            )
        return FileClassification(
            "dataset_add",
            dataset_id=dataset_id,
            folder=rel_folder,
            files_by_name=ds_by_name,
        )

    if ds_statuses.issubset({"added", "modified"}) and folder_dir.is_dir() and not folder_dir.is_symlink():
        if not ((folder_dir / "manifest.yaml").is_file() and (folder_dir / "dataset_spec.yaml").is_file()):
            return FileClassification(
                "fail",
                dataset_id=dataset_id,
                folder=rel_folder,
                reasons=[f"{rel_folder} on main is missing regular manifest.yaml or dataset_spec.yaml"],
            )
        has_contrast_main = (folder_dir / "contrasts").is_dir() and any(
            p.name.endswith(".yaml") for p in (folder_dir / "contrasts").iterdir()
        )
        has_contrast_pr = any(DATASET_CONTRAST_REL_RE.fullmatch(r) for r in ds_by_name)
        if not (has_contrast_main or has_contrast_pr):
            return FileClassification(
                "fail",
                dataset_id=dataset_id,
                folder=rel_folder,
                reasons=["declarative dataset must have at least one contrasts/<name>.yaml"],
            )
        return FileClassification(
            "dataset_edit",
            dataset_id=dataset_id,
            folder=rel_folder,
            files_by_name=ds_by_name,
        )

    return FileClassification(
        "fail",
        dataset_id=dataset_id,
        folder=rel_folder,
        reasons=[f"unsupported dataset file status combination {sorted(ds_statuses)} for {rel_folder}"],
    )


def _ls_tree_folder_raw(repo_root: Path, rev: str, folder: str) -> dict[str, tuple[str, str, str]]:
    """Return {rel: (mode, obj_type, blob_sha)} for entries under `folder/` at `rev`, or {} if absent."""
    proc = _git(repo_root, "ls-tree", "-r", "-z", rev, "--", f"{folder}/", check=False)
    if proc.returncode != 0:
        return {}
    prefix = f"{folder}/"
    out: dict[str, tuple[str, str, str]] = {}
    for rec in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
        if not rec or "\t" not in rec:
            continue
        meta, path = rec.split("\t", 1)
        parts = meta.split()
        if len(parts) < 3 or not path.startswith(prefix):
            continue
        out[path[len(prefix) :]] = (parts[0], parts[1], parts[2])
    return out


def _main_regular_blob_shas(repo_root: Path, folder: str) -> dict[str, str]:
    """Return {rel: blob_sha} for regular 100644 blobs under `folder/` on main HEAD."""
    if not (repo_root / ".git").exists():
        return {}
    raw = _ls_tree_folder_raw(repo_root, "HEAD", folder)
    return {
        rel: blob_sha
        for rel, (mode, obj_type, blob_sha) in raw.items()
        if mode == "100644" and obj_type == "blob" and SHA_RE.fullmatch(blob_sha)
    }


def _classify_folder_files(
    shard: str,
    pmcid: str,
    folder_files: list[dict[str, Any]],
    repo_root: Path,
) -> FileClassification:
    rel_folder = f"papers/{shard}/{pmcid}"
    by_name: dict[str, dict[str, Any]] = {}
    flag_reasons: list[str] = []

    for f in folder_files:
        path = str(f.get("filename") or "")
        prev = f.get("previous_filename")
        status = str(f.get("status") or "")

        if isinstance(prev, str) and prev:
            if (
                "/reproductions/" in prev
                or "/confirmations/" in prev
                or "/blind_passes/" in prev
                or "/sample_sheet_audits/" in prev
                or _match_entry_path(prev) is None
            ):
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=[f"disallowed rename source path {prev!r}"],
                )
        if "/reproductions/" in path and status in ("removed", "renamed", "modified"):
            return FileClassification(
                "fail",
                pmcid=pmcid,
                shard=shard,
                folder=rel_folder,
                reasons=[f"reproduction file {path} cannot be {status!r}; reproductions are append-only"],
            )

        matched = _match_entry_path(path)
        if matched is None:
            return FileClassification(
                "fail",
                pmcid=pmcid,
                shard=shard,
                folder=rel_folder,
                reasons=[
                    f"invalid paper entry path {path!r}; expected papers/<PMCID[:7]>/<PMCID>/"
                    "{paper,experiments,claims,data}.yaml, reproductions/<lowercase_login>.yaml, "
                    "reviews/<lowercase_login>.yaml, confirmations/<lowercase_login>.yaml, "
                    "blind_passes/<lowercase_login>.yaml or sample_sheet_audits/<lowercase_login>.yaml"
                ],
            )
        m_shard, m_pmcid, rel_name = matched
        if m_shard != m_pmcid[:7]:
            return FileClassification(
                "fail",
                pmcid=m_pmcid,
                shard=m_shard,
                folder=f"papers/{m_shard}/{m_pmcid}",
                reasons=[f"shard {m_shard!r} does not match {m_pmcid[:7]!r} for {m_pmcid}"],
            )
        if isinstance(prev, str) and prev:
            prev_matched = _match_entry_path(prev)
            if prev_matched is None or prev_matched[:2] != (m_shard, m_pmcid):
                return FileClassification(
                    "fail",
                    pmcid=m_pmcid,
                    shard=m_shard,
                    folder=f"papers/{m_shard}/{m_pmcid}",
                    reasons=[f"rename from {prev!r} to {path!r} crosses folders"],
                )
        if status in ("removed", "renamed"):
            flag_reasons.append(f"file {path} has status {status!r}; deletions and renames need owner")
        elif rel_name.startswith("reviews/") and status not in ("added", "modified"):
            flag_reasons.append(f"review file {path} has status {status!r}; a change of that kind needs owner")
        elif rel_name.startswith("confirmations/") and status != "added":
            flag_reasons.append(f"confirmation file {path} has status {status!r}; a change of that kind needs owner")
        elif rel_name.startswith("sample_sheet_audits/") and status not in ("added", "modified"):
            flag_reasons.append(f"sample-sheet audit file {path} has status {status!r}; a change of that kind needs owner")
        elif rel_name.startswith("blind_passes/") and status != "added":
            flag_reasons.append(f"blind pass file {path} has status {status!r}; a change of that kind needs owner")
        by_name[rel_name] = f

    main_blobs = _main_regular_blob_shas(repo_root, rel_folder)
    am_by_name: dict[str, dict[str, Any]] = {}
    remaining_by_name: dict[str, dict[str, Any]] = {}
    for rel_name, f in by_name.items():
        status = str(f.get("status") or "")
        api_sha = f.get("sha")
        if (
            status not in ("removed", "renamed")
            and isinstance(api_sha, str)
            and SHA_RE.fullmatch(api_sha)
            and main_blobs.get(rel_name) == api_sha
        ):
            am_by_name[rel_name] = f
        else:
            remaining_by_name[rel_name] = f

    if am_by_name and not remaining_by_name:
        return FileClassification(
            "already_merged",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            files_by_name=by_name,
            already_merged_by_name=am_by_name,
        )

    active_by_name = remaining_by_name if am_by_name else by_name
    statuses = {str(f.get("status") or "") for f in active_by_name.values()}
    cls = _classify_folder_remaining(
        shard, pmcid, rel_folder, active_by_name, statuses, flag_reasons, repo_root
    )
    if am_by_name:
        cls.already_merged_by_name = am_by_name
    return cls


def _classify_folder_remaining(
    shard: str,
    pmcid: str,
    rel_folder: str,
    by_name: dict[str, dict[str, Any]],
    statuses: set[str],
    flag_reasons: list[str],
    repo_root: Path,
) -> FileClassification:
    if len(by_name) > 1 and any(
        name.startswith("reviews/") and f.get("status") == "modified" for name, f in by_name.items()
    ):
        return FileClassification(
            "fail",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            reasons=["a review amendment (review_amend rule) must change that one review file and nothing else"],
        )
    if len(by_name) > 1 and any(
        name.startswith("sample_sheet_audits/") and f.get("status") == "modified" for name, f in by_name.items()
    ):
        return FileClassification(
            "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["updating a stale sample-sheet audit must change that one audit file and nothing else"],
        )

    if flag_reasons:
        return FileClassification("flag", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=flag_reasons)

    if any(name.startswith("reproductions/") for name in by_name) and not REPRODUCTION_AUTO_MERGE:
        return FileClassification(
            "flag",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            reasons=["reproduction receipts need owner review"],
        )
    if any(name.startswith("reviews/") for name in by_name) and not REVIEW_AUTO_MERGE and statuses != {"modified"}:
        return FileClassification(
            "flag",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            reasons=["claim reviews need owner review"],
        )
    if any(name.startswith("confirmations/") for name in by_name) and not CONFIRMATION_AUTO_MERGE:
        return FileClassification(
            "flag",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            reasons=["second-reader confirmations need owner review"],
        )
    if any(name.startswith("sample_sheet_audits/") for name in by_name) and not SAMPLE_SHEET_AUDIT_AUTO_MERGE:
        return FileClassification(
            "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["sample-sheet audits need owner review"],
        )
    if any(name.startswith("blind_passes/") for name in by_name) and not BLIND_PASS_AUTO_MERGE:
        return FileClassification(
            "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
            reasons=["blind second passes need owner review"],
        )
    if not DATA_AUTO_MERGE and "data.yaml" in by_name:
        return FileClassification(
            "flag",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            reasons=["data files need owner review"],
        )

    folder_dir = repo_root / rel_folder
    folder_exists_on_main = folder_dir.exists()
    core_on_main = folder_dir.is_dir() and all((folder_dir / name).is_file() for name in ENTRY_FILES)
    data_path_main = folder_dir / "data.yaml"
    data_exists_on_main = data_path_main.exists() or data_path_main.is_symlink()
    keys = set(by_name)

    if statuses == {"added"}:
        if keys == set(ENTRY_FILES):
            if folder_exists_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=[f"{rel_folder} already exists on main"]
                )
            return FileClassification("new", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if keys == set(ENTRY_FILES) | {"data.yaml"}:
            if folder_exists_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=[f"{rel_folder} already exists on main"]
                )
            return FileClassification("new_with_data", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if keys == {"data.yaml"}:
            if not core_on_main:
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main"],
                )
            if data_exists_on_main:
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=[f"{rel_folder}/data.yaml already exists on main"],
                )
            return FileClassification("data_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if len(keys) == 1 and next(iter(keys)).startswith("reproductions/"):
            if not core_on_main or not data_path_main.is_file():
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=[f"{rel_folder}/data.yaml must exist on main before adding a reproduction"],
                )
            repro_dir = folder_dir / "reproductions"
            if repro_dir.is_symlink() or (repro_dir.exists() and not repro_dir.is_dir()):
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=["reproductions on main must be a regular directory"],
                )
            if repro_dir.is_dir():
                existing = [p for p in repro_dir.iterdir() if p.name.endswith(".yaml")]
                if len(existing) >= MAX_REPRODUCTION_FILES:
                    return FileClassification(
                        "fail",
                        pmcid=pmcid,
                        shard=shard,
                        folder=rel_folder,
                        reasons=[f"{rel_folder}/reproductions already has {len(existing)} files (cap {MAX_REPRODUCTION_FILES})"],
                    )
                new_fname = Path(next(iter(keys))).name
                if any(p.name.lower() == new_fname for p in existing):
                    return FileClassification(
                        "fail",
                        pmcid=pmcid,
                        shard=shard,
                        folder=rel_folder,
                        reasons=[f"{rel_folder}/reproductions/{new_fname} collides with an existing reproduction file"],
                    )
            return FileClassification("reproduction_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if len(keys) == 1 and next(iter(keys)).startswith("reviews/"):
            if not core_on_main:
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main; a review needs a merged paper"],
                )
            review_dir = folder_dir / "reviews"
            if review_dir.is_symlink() or (review_dir.exists() and not review_dir.is_dir()):
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=["reviews on main must be a regular directory"],
                )
            if review_dir.is_dir():
                existing = [p for p in review_dir.iterdir() if p.name.endswith(".yaml")]
                if len(existing) >= REVIEW_MAX_FILES:
                    return FileClassification(
                        "fail",
                        pmcid=pmcid,
                        shard=shard,
                        folder=rel_folder,
                        reasons=[
                            f"{rel_folder}/reviews already has {len(existing)} review files; no paper takes more than {REVIEW_MAX_FILES}"
                        ],
                    )
                fresh = _fresh_review_count(folder_dir)
                if fresh >= REVIEW_SLOTS:
                    return FileClassification(
                        "fail",
                        pmcid=pmcid,
                        shard=shard,
                        folder=rel_folder,
                        reasons=[
                            f"{rel_folder}/reviews already has {fresh} reviews of the current claims; all {REVIEW_SLOTS} review slots are taken"
                        ],
                    )
                new_fname = Path(next(iter(keys))).name
                if any(p.name.lower() == new_fname for p in existing):
                    return FileClassification(
                        "fail",
                        pmcid=pmcid,
                        shard=shard,
                        folder=rel_folder,
                        reasons=[f"{rel_folder}/reviews/{new_fname} collides with an existing review file"],
                    )
            return FileClassification("review_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if len(keys) == 1 and next(iter(keys)).startswith("confirmations/"):
            if not core_on_main:
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main; a confirmation needs a merged paper"],
                )
            conf_dir = folder_dir / "confirmations"
            if conf_dir.is_symlink() or (conf_dir.exists() and not conf_dir.is_dir()):
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=["confirmations on main must be a regular directory"],
                )
            if conf_dir.is_dir():
                existing = [p for p in conf_dir.iterdir() if p.name.endswith(".yaml")]
                if len(existing) >= CONFIRMATION_MAX_FILES:
                    return FileClassification(
                        "fail",
                        pmcid=pmcid,
                        shard=shard,
                        folder=rel_folder,
                        reasons=[
                            f"{rel_folder}/confirmations already has {len(existing)} confirmation files; no paper takes more than {CONFIRMATION_MAX_FILES}"
                        ],
                    )
                fresh = _fresh_confirmation_count(folder_dir)
                if fresh >= CONFIRMATION_SLOTS:
                    return FileClassification(
                        "fail",
                        pmcid=pmcid,
                        shard=shard,
                        folder=rel_folder,
                        reasons=[
                            f"{rel_folder}/confirmations already has {fresh} confirmations of the current claims; all {CONFIRMATION_SLOTS} confirmation slots are taken"
                        ],
                    )
                new_fname = Path(next(iter(keys))).name
                if any(p.name.lower() == new_fname for p in existing):
                    return FileClassification(
                        "fail",
                        pmcid=pmcid,
                        shard=shard,
                        folder=rel_folder,
                        reasons=[f"{rel_folder}/confirmations/{new_fname} collides with an existing confirmation file"],
                    )
            return FileClassification("confirmation_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if len(keys) == 1 and next(iter(keys)).startswith("sample_sheet_audits/"):
            if not core_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main; a sample-sheet audit needs a merged paper"],
                )
            ssa_dir = folder_dir / "sample_sheet_audits"
            if ssa_dir.is_symlink() or (ssa_dir.exists() and not ssa_dir.is_dir()):
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=["sample_sheet_audits on main must be a regular directory"])
            if ssa_dir.is_dir():
                existing = [p for p in ssa_dir.iterdir() if p.name.endswith(".yaml")]
                if len(existing) >= SAMPLE_SHEET_AUDIT_MAX_FILES:
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/sample_sheet_audits already has {len(existing)} files (cap {SAMPLE_SHEET_AUDIT_MAX_FILES})"],
                    )
                new_fname = Path(next(iter(keys))).name
                if any(p.name.lower() == new_fname.lower() for p in existing):
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/sample_sheet_audits/{new_fname} collides with an existing sample-sheet audit file"],
                    )
            return FileClassification("sample_sheet_audit_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if len(keys) == 1 and next(iter(keys)).startswith("blind_passes/"):
            if not core_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main; a blind pass needs a merged paper"],
                )
            bp_dir = folder_dir / "blind_passes"
            if bp_dir.is_symlink() or (bp_dir.exists() and not bp_dir.is_dir()):
                return FileClassification("fail", pmcid=pmcid, shard=shard, folder=rel_folder, reasons=["blind_passes on main must be a regular directory"])
            if bp_dir.is_dir():
                existing = [p for p in bp_dir.iterdir() if p.name.endswith(".yaml")]
                if len(existing) >= BLIND_PASS_MAX_FILES:
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/blind_passes already has {len(existing)} blind pass files; no paper takes more than {BLIND_PASS_MAX_FILES}"],
                    )
                fresh = _fresh_blind_pass_count(folder_dir)
                if fresh >= BLIND_PASS_SLOTS:
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/blind_passes already has {fresh} blind passes of the current claims; all {BLIND_PASS_SLOTS} blind pass slots are taken"],
                    )
                new_fname = Path(next(iter(keys))).name
                if any(p.name.lower() == new_fname for p in existing):
                    return FileClassification(
                        "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                        reasons=[f"{rel_folder}/blind_passes/{new_fname} collides with an existing blind pass file"],
                    )
            return FileClassification("blind_pass_add", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        return FileClassification(
            "fail",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            reasons=[f"unsupported added file set: {sorted(keys)}"],
        )

    if statuses == {"modified"}:
        if len(keys) == 1 and next(iter(keys)).startswith("reviews/"):
            review_rel = next(iter(keys))
            review_path = folder_dir / review_rel
            if not core_on_main:
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main; a review needs a merged paper"],
                )
            if (folder_dir / "reviews").is_symlink() or review_path.is_symlink() or not review_path.is_file():
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=[f"review amendment target {rel_folder}/{review_rel} is not a regular file on main"],
                )
            return FileClassification("review_amend", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if len(keys) == 1 and next(iter(keys)).startswith("sample_sheet_audits/"):
            ssa_rel = next(iter(keys))
            ssa_path = folder_dir / ssa_rel
            if not core_on_main:
                return FileClassification(
                    "fail", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"{rel_folder} core files do not exist on main; a sample-sheet audit needs a merged paper"],
                )
            if (folder_dir / "sample_sheet_audits").is_symlink() or ssa_path.is_symlink() or not ssa_path.is_file():
                return FileClassification(
                    "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[f"sample-sheet audit update target {rel_folder}/{ssa_rel} is not a regular file on main; owner review"],
                )
            stale_ok, stale_reason = _main_audit_is_stale(repo_root, ssa_path)
            if not stale_ok:
                return FileClassification(
                    "flag", pmcid=pmcid, shard=shard, folder=rel_folder,
                    reasons=[stale_reason],
                )
            return FileClassification("sample_sheet_audit_update", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if keys == {"data.yaml"}:
            if not core_on_main or not data_path_main.is_file():
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=[f"data edit target {rel_folder}/data.yaml does not exist on main"],
                )
            if (folder_dir / "reproductions").exists():
                return FileClassification(
                    "flag",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=[f"{rel_folder} has reproduction receipts; a data edit needs owner review"],
                )
            return FileClassification("data_edit", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        if 1 <= len(keys) <= 3 and keys.issubset(set(ENTRY_FILES)):
            if not folder_exists_on_main:
                return FileClassification(
                    "fail",
                    pmcid=pmcid,
                    shard=shard,
                    folder=rel_folder,
                    reasons=[f"edit target {rel_folder} does not exist on main"],
                )
            return FileClassification("edit", pmcid=pmcid, shard=shard, folder=rel_folder, files_by_name=by_name)

        return FileClassification(
            "fail",
            pmcid=pmcid,
            shard=shard,
            folder=rel_folder,
            reasons=[f"unsupported modified file set: {sorted(keys)}"],
        )

    return FileClassification(
        "fail",
        pmcid=pmcid,
        shard=shard,
        folder=rel_folder,
        reasons=[f"unsupported file status combination: {sorted(statuses)}"],
    )


def classify_batch_pr_files(
    files: list[dict[str, Any]],
    changed_files_count: int,
    repo_root: Path,
    *,
    max_papers: int = BATCH_MAX_PAPERS,
) -> tuple[FileClassification | None, list[FileClassification]]:
    """Classify 1..max_papers touched paper folders independently; returns (global_stop_cls, per_folder_list)."""
    early, paper_files = _validate_pr_file_list(files, changed_files_count)
    if early is not None:
        return early, []
    if all(str(f.get("filename") or "").startswith("datasets/") for f in paper_files):
        ds_cls = _classify_dataset_files(paper_files, repo_root)
        if ds_cls.kind in ("tooling", "flag", "fail"):
            return ds_cls, []
        return None, [ds_cls]

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for f in paper_files:
        path = str(f.get("filename") or "")
        matched = _match_entry_path(path)
        if matched is not None:
            shard, pmcid, _ = matched
        else:
            fm = _FOLDER_PATH_RE.match(path)
            if fm is None:
                return (
                    FileClassification(
                        "fail",
                        reasons=[
                            f"invalid paper entry path {path!r}; expected papers/<PMCID[:7]>/<PMCID>/"
                            "{paper,experiments,claims,data}.yaml, reproductions/<lowercase_login>.yaml, "
                            "reviews/<lowercase_login>.yaml or confirmations/<lowercase_login>.yaml"
                        ],
                    ),
                    [],
                )
            shard, pmcid = fm.group(1), fm.group(2)
        grouped.setdefault((shard, pmcid), []).append(f)

    if len(grouped) > max_papers:
        msg = (
            "pull request touches more than one paper folder"
            if max_papers == 1
            else f"pull request touches {len(grouped)} paper folders, above the {max_papers}-folder batch limit"
        )
        return FileClassification("fail", reasons=[msg]), []

    results = [
        _classify_folder_files(shard, pmcid, grouped[(shard, pmcid)], repo_root)
        for shard, pmcid in sorted(grouped, key=lambda pair: (pair[1], pair[0]))
    ]
    return None, results


def classify_pr_files(
    files: list[dict[str, Any]],
    changed_files_count: int,
    repo_root: Path,
) -> FileClassification:
    """Classify the PR file list across core paper classes and Stage-1 data/reproduction/review classes."""
    early, per_folder = classify_batch_pr_files(files, changed_files_count, repo_root, max_papers=1)
    if early is not None:
        return early
    if len(per_folder) != 1:
        return FileClassification("fail", reasons=["pull request touches more than one paper folder"])
    return per_folder[0]


def _norm_doi(value: str | None) -> str | None:
    if not value:
        return None
    s = re.sub(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value.strip())
    return s.lower() if s else None


def check_paper_yaml_line_lengths(raw_text: str) -> list[str]:
    """Refuse any paper.yaml line longer than MAX_PAPER_YAML_LINE_CHARS."""
    for lineno, line in enumerate(raw_text.splitlines(), 1):
        if len(line) > MAX_PAPER_YAML_LINE_CHARS:
            return [f"paper.yaml:{lineno}: line length {len(line)} exceeds {MAX_PAPER_YAML_LINE_CHARS}-char limit"]
    return []


_PROVENANCE_LINE_RE = re.compile(r"^provenance:(?:[ \t]+(.*)|[ \t]*)$")


def _flow_mapping_open_balance(text: str) -> int:
    """Return remaining open `{` depth if `text` is an unclosed flow prefix, 0 when closed, or -1 on error."""
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            end = _scan_quoted_end_stdlib(text, i)
            if end < 0:
                return -1
            i = end + 1
            continue
        if ch == "#" and (i == 0 or text[i - 1] in (" ", "\t", "\n")):
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth <= 0:
                return 0
        i += 1
    return depth


def _parse_flow_mapping_stdlib(raw_flow: str) -> dict[str, str | None] | None:
    """Strictly parse a YAML flow mapping `{k: v, ...}` of scalar keys and values; return None on invalid syntax."""
    s = raw_flow.lstrip(" \t\n")
    n = len(s)
    if not s or s[0] != "{":
        return None
    i = 1
    out: dict[str, str | None] = {}
    need_comma = False

    def _skip_ws_comments(idx: int) -> int:
        while idx < n:
            ch = s[idx]
            if ch in " \t\n":
                idx += 1
            elif ch == "#" and (idx == 0 or s[idx - 1] in " \t\n"):
                while idx < n and s[idx] != "\n":
                    idx += 1
            else:
                break
        return idx

    while True:
        i = _skip_ws_comments(i)
        if i >= n:
            return None
        if s[i] == "}":
            i += 1
            break
        if need_comma:
            if s[i] != ",":
                return None
            i = _skip_ws_comments(i + 1)
            if i >= n:
                return None
            if s[i] == "}":
                i += 1
                break

        key_quoted = s[i] in ("'", '"')
        if key_quoted:
            kend = _scan_quoted_end_stdlib(s, i)
            if kend < 0:
                return None
            try:
                key = _unquote_yaml_key_stdlib(s[i : kend + 1])
            except GateError:
                return None
            i = kend + 1
        else:
            if s[i] in _YAML_FORBIDDEN_START_CHARS or s[i] in ("{", "}", "[", "]", ",", ":", "|", ">", "@", "`"):
                return None
            kstart = i
            while i < n and s[i] not in ":,}{[]\n":
                if s[i] == "#" and i > kstart and s[i - 1] in " \t":
                    return None
                i += 1
            key = s[kstart:i].strip(" \t")
        if not key or key in out:
            return None

        i = _skip_ws_comments(i)
        if i >= n or s[i] != ":":
            return None
        i += 1
        if not key_quoted and i < n and s[i] not in (" ", "\t", "\n", ",", "}", "#"):
            return None

        i = _skip_ws_comments(i)
        if i >= n:
            return None

        if s[i] in ("{", "[") or s[i] in _YAML_FORBIDDEN_START_CHARS or s[i] in ("|", ">", "@", "`"):
            return None
        if s[i] in ("'", '"'):
            vend = _scan_quoted_end_stdlib(s, i)
            if vend < 0:
                return None
            v_raw = s[i : vend + 1]
            i = _skip_ws_comments(vend + 1)
            if i >= n or s[i] not in (",", "}"):
                return None
            try:
                val = _parse_yaml_scalar_stdlib(v_raw, field_name=f"provenance.{key}")
            except GateError:
                return None
        elif s[i] in (",", "}"):
            val = None
        else:
            vstart = i
            while i < n:
                ch = s[i]
                if ch in (",", "}", "\n"):
                    break
                if ch in ("{", "[", "]", "'", '"', "!", "&", "*"):
                    return None
                if ch == "#" and i > vstart and s[i - 1] in " \t":
                    break
                i += 1
            v_raw = s[vstart:i].strip(" \t")
            if i < n and s[i] not in (",", "}"):
                i = _skip_ws_comments(i)
                if i >= n or s[i] not in (",", "}"):
                    return None
            if ": " in v_raw or v_raw.endswith(":"):
                return None
            if v_raw in ("", "null", "Null", "NULL", "~", "None"):
                val = None
            else:
                try:
                    val = _parse_yaml_scalar_stdlib(v_raw, field_name=f"provenance.{key}")
                except GateError:
                    return None

        out[key] = val
        need_comma = True

    while i < n:
        ch = s[i]
        if ch in " \t\n":
            i += 1
        elif ch == "#" and s[i - 1] in " \t\n":
            while i < n and s[i] != "\n":
                i += 1
        else:
            return None
    return out


def _extract_top_scalar_value(rest: str) -> tuple[bool, str | None]:
    """Parse a top-level scalar value for `extract_paper_ids_regex`, returning `(ok, value)`."""
    s = rest.lstrip(" \t")
    if not s or s.startswith("#"):
        return True, None
    if s[0] in ("'", '"'):
        end = _scan_quoted_end_stdlib(s, 0)
        if end < 0:
            return False, None
        trailing = s[end + 1 :].lstrip(" \t")
        if trailing and not trailing.startswith("#"):
            return False, None
        inner = s[1:end].replace("''", "'") if s[0] == "'" else s[1:end]
        val = inner.strip(" \t")
        return True, None if val in ("", "null", "None", "~") else val
    if "#" in s:
        s = s.split("#", 1)[0]
    s = s.strip(" \t")
    if "'" in s or '"' in s:
        return False, None
    return True, None if s in ("", "null", "None", "~") else s


def _advance_flow_depth(text: str, depth: int, in_quote: str | None) -> tuple[int, str | None]:
    """Track YAML flow collection depth and quoted-string state across a line."""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_quote is not None:
            if in_quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == in_quote:
                if in_quote == "'" and i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"') and (i == 0 or text[i - 1] in (" ", "\t", "[", "{", ",", ":")):
            in_quote = ch
        elif ch == "#" and (i == 0 or text[i - 1] in (" ", "\t")):
            break
        elif ch in ("{", "["):
            depth += 1
        elif ch in ("}", "]"):
            depth = max(0, depth - 1)
        i += 1
    return depth, in_quote


def extract_paper_ids_regex(raw_text: str) -> dict[str, str | None]:
    """Linear line-by-line scalar extraction from paper.yaml (used by stdlib-only `merge`)."""
    out: dict[str, str | None] = {k: None for k in _YAML_SCALAR_RE}
    found: set[str] = set()
    block_scalar_indent: int | None = None
    in_quote: str | None = None
    ext_flow_depth = 0
    seen_doc_content = False
    seen_doc_end = False
    seen_top_key = False
    seen_provenance = False
    in_provenance = False
    prov_indent: int | None = None
    seen_prov_contributor = False
    contributor_invalid = False
    flow_lines: list[str] | None = None
    flow_chars = 0

    def _fail_contributor() -> None:
        nonlocal contributor_invalid
        contributor_invalid = True
        out["contributor"] = None

    def _apply_flow_provenance(joined: str) -> None:
        nonlocal contributor_invalid
        parsed = _parse_flow_mapping_stdlib(joined)
        if parsed is None:
            contributor_invalid = True
            out["contributor"] = None
            return
        if not contributor_invalid:
            c_val = parsed.get("contributor")
            out["contributor"] = c_val if isinstance(c_val, str) and c_val else None

    def _start_provenance_flow(first_chunk: str) -> None:
        nonlocal contributor_invalid, flow_lines, flow_chars
        parsed = _parse_flow_mapping_stdlib(first_chunk)
        if parsed is not None:
            if not contributor_invalid:
                c_val = parsed.get("contributor")
                out["contributor"] = c_val if isinstance(c_val, str) and c_val else None
        elif _flow_mapping_open_balance(first_chunk) > 0:
            flow_lines = [first_chunk]
            flow_chars = len(first_chunk)
        else:
            contributor_invalid = True
            out["contributor"] = None

    def _scan_line_state(text: str, base_indent: int) -> None:
        nonlocal block_scalar_indent, ext_flow_depth, in_quote
        scan = text
        while scan in ("-", "?") or scan.startswith(("- ", "? ")):
            scan = scan[1:].lstrip(" \t")
        if not scan or scan.startswith("#"):
            return

        rhs = scan
        if scan[0] in ("'", '"'):
            q_end = _scan_quoted_end_stdlib(scan, 0)
            if q_end < 0:
                in_quote = scan[0]
                return
            after_q = scan[q_end + 1 :].lstrip(" \t")
            if not after_q.startswith(":"):
                return
            rhs = after_q[1:].lstrip(" \t")
        elif scan[0] not in ("{", "[", "!", "&", "*", "|", ">"):
            m_kv = re.search(r":(?: |\t|$)", scan)
            if m_kv is not None:
                rhs = scan[m_kv.end() :].lstrip(" \t")

        while rhs and rhs[0] in ("!", "&"):
            parts = rhs.split(None, 1)
            rhs = parts[1].lstrip(" \t") if len(parts) > 1 else ""
        if not rhs or rhs.startswith("#"):
            return

        rhs_clean = _strip_yaml_comment_stdlib(rhs).strip(" \t")
        if rhs_clean and rhs_clean[0] in ("|", ">") and re.fullmatch(r"[|>][+-]?\d*[+-]?", rhs_clean):
            block_scalar_indent = base_indent
            return
        if rhs[0] in ("'", '"', "{", "["):
            ext_flow_depth, in_quote = _advance_flow_depth(rhs, ext_flow_depth, in_quote)

    for line in raw_text.splitlines():
        if not line:
            continue
        if len(line) > MAX_PAPER_YAML_LINE_CHARS:
            if flow_lines is not None:
                flow_lines = None
                _fail_contributor()
            if in_quote is not None or ext_flow_depth > 0:
                _fail_contributor()
            continue

        if in_quote is not None:
            if line.strip(" \t"):
                if not line.startswith(" "):
                    _fail_contributor()
                ext_flow_depth, in_quote = _advance_flow_depth(line, ext_flow_depth, in_quote)
            continue

        raw_stripped = line.lstrip(" ")
        stripped = raw_stripped.rstrip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(raw_stripped)

        if ext_flow_depth > 0:
            if indent == 0:
                _fail_contributor()
            ext_flow_depth, in_quote = _advance_flow_depth(stripped, ext_flow_depth, None)
            continue

        if block_scalar_indent is not None:
            if indent > block_scalar_indent:
                continue
            block_scalar_indent = None

        if flow_lines is not None:
            if indent == 0 and not stripped.startswith("}"):
                flow_lines = None
                contributor_invalid = True
                out["contributor"] = None
            else:
                flow_lines.append(stripped)
                flow_chars += len(stripped) + 1
                if len(flow_lines) > 32 or flow_chars > MAX_PAPER_YAML_LINE_CHARS * 4:
                    flow_lines = None
                    contributor_invalid = True
                    out["contributor"] = None
                    continue
                joined = "\n".join(flow_lines)
                bal = _flow_mapping_open_balance(joined)
                if bal == 0:
                    flow_lines = None
                    _apply_flow_provenance(joined)
                elif bal < 0:
                    flow_lines = None
                    contributor_invalid = True
                    out["contributor"] = None
                continue

        if indent == 0:
            in_provenance = False
            if stripped.startswith("%"):
                _fail_contributor()
                continue
            if stripped == "---" or stripped.startswith("--- "):
                after_marker = stripped[3:].lstrip(" \t")
                if (after_marker and not after_marker.startswith("#")) or seen_doc_content:
                    _fail_contributor()
                continue
            if stripped == "..." or stripped.startswith("... "):
                after_marker = stripped[3:].lstrip(" \t")
                if after_marker and not after_marker.startswith("#"):
                    _fail_contributor()
                seen_doc_end = True
                continue
            if seen_doc_end:
                _fail_contributor()
                continue
            seen_doc_content = True

            if stripped.startswith("- ") or stripped == "-":
                if not seen_top_key:
                    _fail_contributor()
                _scan_line_state(stripped, 0)
                continue

            if stripped[0] in ("'", '"', "?", "-", "{", "[", "!", "&", "*", "@", "`", ":", "|", ">"):
                _fail_contributor()
                _scan_line_state(stripped, 0)
                continue

            m_colon = re.search(r":(?: |\t|$)", stripped)
            if m_colon is not None and stripped[: m_colon.start()] != stripped[: m_colon.start()].rstrip(" \t"):
                _fail_contributor()
                _scan_line_state(stripped, 0)
                continue
            if m_colon is not None:
                seen_top_key = True

            m_prov = _PROVENANCE_LINE_RE.match(line)
            if m_prov:
                if seen_provenance:
                    contributor_invalid = True
                    out["contributor"] = None
                    continue
                seen_provenance = True
                rest = (m_prov.group(1) or "").strip(" \t")
                if not rest or rest.startswith("#"):
                    in_provenance = True
                    prov_indent = None
                    continue
                if rest.startswith("{"):
                    _start_provenance_flow(rest)
                    continue
                contributor_invalid = True
                out["contributor"] = None
                _scan_line_state(stripped, 0)
                continue

            _scan_line_state(stripped, 0)

            for key, pat in _YAML_SCALAR_RE.items():
                if key == "contributor" or key in found:
                    continue
                m = pat.match(line)
                if not m:
                    continue
                ok, val = _extract_top_scalar_value(m.group(1))
                if not ok:
                    continue
                out[key] = val
                found.add(key)
                break
            continue

        if not in_provenance:
            _scan_line_state(stripped, indent)
            continue

        if prov_indent is None:
            prov_indent = indent
            if stripped.startswith("{"):
                in_provenance = False
                _start_provenance_flow(stripped)
                continue
        elif indent < prov_indent:
            in_provenance = False
            _scan_line_state(stripped, indent)
            continue
        elif indent > prov_indent:
            _scan_line_state(stripped, indent)
            continue

        if stripped == "-" or stripped.startswith("- "):
            contributor_invalid = True
            out["contributor"] = None
            in_provenance = False
            _scan_line_state(stripped, indent)
            continue

        try:
            sub_kv = _split_mapping_line_stdlib(stripped, lineno=0)
        except GateError:
            contributor_invalid = True
            out["contributor"] = None
            _scan_line_state(stripped, indent)
            continue
        if sub_kv is None:
            contributor_invalid = True
            out["contributor"] = None
            _scan_line_state(stripped, indent)
            continue

        sub_key_raw, sub_rest = sub_kv
        try:
            sub_key = _unquote_yaml_key_stdlib(sub_key_raw)
        except GateError:
            contributor_invalid = True
            out["contributor"] = None
            _scan_line_state(stripped, indent)
            continue

        prev_quote = in_quote
        prev_flow = ext_flow_depth
        prev_block = block_scalar_indent
        _scan_line_state(stripped, indent)
        if block_scalar_indent != prev_block or in_quote != prev_quote or ext_flow_depth != prev_flow:
            if sub_key == "contributor":
                contributor_invalid = True
                out["contributor"] = None
            continue

        if sub_key == "contributor":
            if seen_prov_contributor:
                contributor_invalid = True
                out["contributor"] = None
                continue
            seen_prov_contributor = True
            if contributor_invalid:
                continue
            try:
                val = _parse_yaml_scalar_stdlib(sub_rest, field_name="provenance.contributor")
            except GateError:
                contributor_invalid = True
                out["contributor"] = None
            else:
                out["contributor"] = val if val else None

    if flow_lines is not None or in_quote is not None or ext_flow_depth > 0:
        out["contributor"] = None

    return out


_YAML_SPECIAL_PLAIN_RE = re.compile(
    r"^(?:y|Y|yes|Yes|YES|n|N|no|No|NO|true|True|TRUE|false|False|FALSE|"
    r"on|On|ON|off|Off|OFF|null|Null|NULL|~|0[oOxXbB][0-9a-fA-F_]+|"
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|"
    r"\d{4}-\d{2}-\d{2}(?:[Tt ]\d.*)?)$"
)
_YAML_FORBIDDEN_START_CHARS = ("?", "!", "&", "*", "%")


def _strip_yaml_comment_stdlib(text: str) -> str:
    """Strip YAML inline `#` comment only at start or after spaces (never `99#1`)."""
    if text.startswith("#"):
        return ""
    m = re.search(r" +#", text)
    return text[: m.start()] if m else text


def _scan_quoted_end_stdlib(text: str, start: int) -> int:
    """Return index of closing quote matching text[start], or -1 if unclosed on this line."""
    q = text[start]
    i = start + 1
    n = len(text)
    if q == '"':
        while i < n:
            ch = text[i]
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                return i
            i += 1
        return -1
    while i < n:
        if text[i] == "'":
            if i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            return i
        i += 1
    return -1


def _validate_single_line_value_stdlib(val: str, *, lineno: int) -> None:
    """Refuse tags/anchors/aliases, multiline quoted strings, or multiline flow collections starting at `val`."""
    s = val.lstrip(" ")
    if not s or s.startswith("#"):
        return
    if s[0] in _YAML_FORBIDDEN_START_CHARS:
        raise GateError(f"line {lineno}: YAML directive/tag/anchor/alias/explicit-key syntax is not allowed ({s[0]!r})")
    if s[0] in ("'", '"'):
        end = _scan_quoted_end_stdlib(s, 0)
        if end < 0:
            raise GateError(f"line {lineno}: multiline quoted string is not allowed in YAML")
        trailing = s[end + 1 :].lstrip(" ")
        if trailing and not trailing.startswith("#"):
            raise GateError(f"line {lineno}: unexpected trailing content after quoted YAML scalar")
        return
    if s[0] in ("{", "["):
        depth = 0
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if ch in ("'", '"'):
                end = _scan_quoted_end_stdlib(s, i)
                if end < 0:
                    raise GateError(f"line {lineno}: multiline quoted string inside flow collection")
                i = end + 1
                continue
            if ch == "#" and (i == 0 or s[i - 1] == " "):
                break
            if ch in ("{", "["):
                depth += 1
            elif ch in ("}", "]"):
                depth -= 1
                if depth == 0:
                    return
            i += 1
        if depth > 0:
            raise GateError(f"line {lineno}: multiline flow collection is not allowed in YAML")


def _unquote_yaml_key_stdlib(raw_key: str) -> str:
    k = raw_key.strip(" ")
    if len(k) >= 2 and k[0] == k[-1] and k[0] in ("'", '"'):
        inner = k[1:-1]
        if k[0] == '"':
            if "\\" in inner:
                raise GateError("backslash escapes inside double-quoted YAML keys are not allowed")
            return inner
        return inner.replace("''", "'")
    return k


def _parse_yaml_scalar_stdlib(raw_val: str, *, allow_quoted: bool = True, field_name: str = "value") -> str | None:
    s = raw_val.lstrip(" ")
    if not s or s.startswith("#"):
        return None
    if s[0] in _YAML_FORBIDDEN_START_CHARS:
        raise GateError(f"unsupported YAML syntax in {field_name}: {s!r}")
    if s[0] in ("'", '"'):
        end = _scan_quoted_end_stdlib(s, 0)
        if end < 0:
            raise GateError(f"unclosed quote in {field_name}")
        inner = s[1:end]
        trailing = s[end + 1 :].lstrip(" ")
        if trailing and not trailing.startswith("#"):
            raise GateError(f"unexpected trailing content after quoted {field_name}")
        if not allow_quoted:
            raise GateError(f"{field_name} must not be quoted")
        if s[0] == '"':
            if "\\" in inner:
                raise GateError(f"backslash escapes are not allowed in {field_name}")
            return inner
        return inner.replace("''", "'")
    s = _strip_yaml_comment_stdlib(s).strip(" ")
    if not s:
        return None
    if any(ch in s for ch in ("!", "&", "*", "{", "}", "[", "]", "'", '"')) or s[0] in ("|", ">", "?", "%", "@", "`"):
        raise GateError(f"unsupported YAML syntax in {field_name}: {s!r}")
    if field_name in ("paper_id", "provenance.contributor", "provenance.reviewer") and _YAML_SPECIAL_PLAIN_RE.fullmatch(s):
        raise GateError(f"{field_name} must not be an unquoted YAML boolean/null/number/date scalar ({s!r})")
    return s


def _split_mapping_line_stdlib(stripped: str, *, lineno: int) -> tuple[str, str] | None:
    """Split a mapping line `key: rest` respecting quoted keys; refuse multiline quoted keys."""
    if stripped[0] in ("'", '"'):
        end = _scan_quoted_end_stdlib(stripped, 0)
        if end < 0:
            raise GateError(f"line {lineno}: multiline quoted key/scalar is not allowed in YAML")
        after = stripped[end + 1 :].lstrip(" ")
        if after.startswith(":"):
            if stripped[0] == '"' and "\\" in stripped[1:end]:
                raise GateError(f"line {lineno}: backslash escapes inside double-quoted YAML keys are not allowed")
            return stripped[: end + 1], after[1:]
        return None
    if ":" not in stripped:
        return None
    idx = stripped.find(":")
    return stripped[:idx], stripped[idx + 1 :]


def extract_data_provenance_stdlib(
    raw_text: str,
    *,
    name_key: str = "contributor",
    id_key: str = "contributor_id",
    skip_blocks: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Stdlib-only linear parser extracting top-level paper_id and provenance.{name_key,id_key}.

    Lines under a top-level key named in `skip_blocks` (free-text lists such as a review's verdicts) skip strict
    scalar/flow validation while still rejecting duplicate mapping keys at every nesting depth; the key must
    open a block (or be `[]`), and the block ends at the next top-level key.
    """
    def _split_mapping_key_for_dup(text: str) -> tuple[str, str] | None:
        if not text:
            return None
        if text[0] in ("'", '"'):
            end = _scan_quoted_end_stdlib(text, 0)
            if end < 0:
                return None
            after = text[end + 1 :].lstrip(" ")
            if after.startswith(":"):
                return _unquote_yaml_key_stdlib(text[: end + 1]), after[1:]
            return None
        if text[0] in ("{", "[", "|", ">", "!", "&", "*", "%", "@", "`", "?"):
            return None
        m = re.search(r":(?: |$)", text)
        if m is None:
            return None
        return text[: m.start()].strip(" "), text[m.start() + 1 :]

    for bad, label in (
        ("\r", "carriage return"),
        ("\t", "tab character"),
        ("\x00", "NUL byte"),
        ("\x85", "NEL line break"),
        ("\u2028", "Unicode line separator"),
        ("\u2029", "Unicode paragraph separator"),
        ("\ufeff", "UTF-8 BOM"),
    ):
        if bad in raw_text:
            raise GateError(f"{label} is not allowed in YAML")

    paper_id: str | None = None
    contributor: str | None = None
    contributor_id: int | None = None
    seen_doc_content = False
    seen_doc_end = False
    seen_paper_id = False
    seen_provenance = False
    in_provenance = False
    prov_indent: int | None = None
    seen_contrib = False
    seen_contrib_id = False
    block_scalar_indent: int | None = None
    in_skipped_block = False
    skip_quote: str | None = None
    skip_flow_depth = 0
    scope_stack: list[tuple[int, set[str]]] = [(0, set())]

    def _record_mapping_key(key_col: int, key: str, lineno: int) -> None:
        while len(scope_stack) > 1 and scope_stack[-1][0] > key_col:
            scope_stack.pop()
        if key_col > scope_stack[-1][0]:
            scope_stack.append((key_col, set()))
        if key in scope_stack[-1][1]:
            if key_col == 0:
                if key == "paper_id":
                    raise GateError("duplicate top-level paper_id")
                if key == "provenance":
                    raise GateError("duplicate top-level provenance block")
                raise GateError(f"line {lineno}: duplicate top-level key {key!r}")
            raise GateError(f"line {lineno}: duplicate mapping key {key!r}")
        scope_stack[-1][1].add(key)

    for lineno, line in enumerate(raw_text.split("\n"), 1):
        if skip_quote is not None:
            skip_flow_depth, skip_quote = _advance_flow_depth(line, skip_flow_depth, skip_quote)
            continue

        raw_stripped = line.lstrip(" ")
        stripped = raw_stripped.rstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(raw_stripped)

        if block_scalar_indent is not None:
            if indent > block_scalar_indent:
                continue
            block_scalar_indent = None

        if in_skipped_block:
            if skip_flow_depth > 0:
                skip_flow_depth, skip_quote = _advance_flow_depth(stripped, skip_flow_depth, None)
                continue
            if indent > 0 or stripped == "-" or stripped.startswith("- "):
                pos = indent
                scan = stripped
                dash_cols: list[int] = []
                while scan == "-" or scan.startswith("- "):
                    dash_cols.append(pos)
                    after_dash = scan[1:]
                    trimmed = after_dash.lstrip(" ")
                    pos += 1 + (len(after_dash) - len(trimmed))
                    scan = trimmed
                if dash_cols:
                    while len(scope_stack) > 1 and scope_stack[-1][0] > dash_cols[0]:
                        scope_stack.pop()
                if scan:
                    kv_skip = _split_mapping_key_for_dup(scan)
                    if kv_skip is not None:
                        _record_mapping_key(pos, kv_skip[0], lineno)
                        val_part = kv_skip[1].lstrip(" ")
                    else:
                        val_part = scan
                    val_check = re.sub(r"^![^\s]+\s+", "", val_part)
                    val_clean = _strip_yaml_comment_stdlib(val_check).strip(" ")
                    if val_clean and val_clean[0] in ("|", ">") and re.fullmatch(r"[|>][+-]?\d*[+-]?", val_clean):
                        block_scalar_indent = indent
                    elif val_check and val_check[0] in ("'", '"'):
                        end = _scan_quoted_end_stdlib(val_check, 0)
                        if end < 0:
                            skip_quote = val_check[0]
                    elif val_check and val_check[0] in ("{", "["):
                        skip_flow_depth, skip_quote = _advance_flow_depth(val_check, 0, None)
                continue
            in_skipped_block = False

        if stripped == "---" or stripped.startswith("--- "):
            if indent != 0:
                raise GateError(f"line {lineno}: document start marker '---' must be at column 0")
            after_marker = stripped[3:].lstrip(" ")
            if after_marker and not after_marker.startswith("#"):
                raise GateError(f"line {lineno}: unexpected content after '---' document start marker")
            if seen_doc_content:
                raise GateError("multiple YAML documents are not allowed")
            continue
        if stripped == "..." or stripped.startswith("... "):
            if indent != 0:
                raise GateError(f"line {lineno}: document end marker '...' must be at column 0")
            after_marker = stripped[3:].lstrip(" ")
            if after_marker and not after_marker.startswith("#"):
                raise GateError(f"line {lineno}: unexpected content after '...' document end marker")
            seen_doc_end = True
            in_provenance = False
            continue
        if seen_doc_end:
            raise GateError(f"line {lineno}: unexpected YAML content after '...' document end marker")
        seen_doc_content = True

        # Guard every non-block-scalar line against tags, anchors, flow collections, multiline quotes, or nested dashes
        check_target = stripped
        pos = indent
        dash_cols = []
        had_seq_dash = False
        while check_target == "-" or check_target.startswith("- "):
            had_seq_dash = True
            dash_cols.append(pos)
            after_dash = check_target[1:]
            trimmed = after_dash.lstrip(" ")
            pos += 1 + (len(after_dash) - len(trimmed))
            check_target = trimmed
        if dash_cols:
            while len(scope_stack) > 1 and scope_stack[-1][0] > dash_cols[0]:
                scope_stack.pop()
        if check_target:
            if check_target[0] in _YAML_FORBIDDEN_START_CHARS:
                raise GateError(
                    f"line {lineno}: YAML directive/tag/anchor/alias/explicit-key syntax is not allowed ({check_target[0]!r})"
                )
            if check_target[0] in ("{", "["):
                raise GateError(f"line {lineno}: flow collection syntax is not allowed in YAML")
            kv = _split_mapping_line_stdlib(check_target, lineno=lineno)
            if kv is not None:
                val_part = kv[1].lstrip(" ")
                _validate_single_line_value_stdlib(val_part, lineno=lineno)
                val_clean = _strip_yaml_comment_stdlib(val_part).strip(" ")
                if val_clean and val_clean[0] in ("|", ">"):
                    if not re.fullmatch(r"[|>][+-]?\d*[+-]?", val_clean):
                        raise GateError(f"line {lineno}: unsupported block scalar header {val_clean!r}")
                    block_scalar_indent = indent
                dup_kv = _split_mapping_key_for_dup(check_target)
                if dup_kv is not None:
                    _record_mapping_key(pos, dup_kv[0], lineno)
            else:
                _validate_single_line_value_stdlib(check_target, lineno=lineno)
                seq_clean = _strip_yaml_comment_stdlib(check_target).strip(" ")
                if had_seq_dash and seq_clean and seq_clean[0] in ("|", ">"):
                    if not re.fullmatch(r"[|>][+-]?\d*[+-]?", seq_clean):
                        raise GateError(f"line {lineno}: unsupported block scalar header {seq_clean!r}")
                    block_scalar_indent = indent

        if indent == 0:
            in_provenance = False
            if stripped.startswith("- ") or stripped == "-":
                continue
            kv0 = _split_mapping_line_stdlib(stripped, lineno=lineno)
            if kv0 is None:
                continue
            raw_key, rest = kv0
            key = _unquote_yaml_key_stdlib(raw_key)
            if key == "paper_id":
                if seen_paper_id:
                    raise GateError("duplicate top-level paper_id")
                seen_paper_id = True
                paper_id = _parse_yaml_scalar_stdlib(rest, field_name="paper_id")
            elif key in skip_blocks:
                rest_clean = _strip_yaml_comment_stdlib(rest).strip(" ")
                if rest_clean == "[]":
                    in_skipped_block = False
                elif rest_clean:
                    raise GateError(f"top-level {key} must be a block")
                else:
                    in_skipped_block = True
            elif key == "provenance":
                if seen_provenance:
                    raise GateError("duplicate top-level provenance block")
                seen_provenance = True
                rest_clean = _strip_yaml_comment_stdlib(rest).strip(" ")
                if rest_clean:
                    raise GateError("top-level provenance must be a block mapping")
                in_provenance = True
                prov_indent = None
            continue

        if not in_provenance:
            continue
        if prov_indent is None:
            prov_indent = indent
        elif indent < prov_indent:
            in_provenance = False
            continue
        elif indent > prov_indent:
            raise GateError("unexpected nested indentation inside provenance block")

        if stripped.startswith("- ") or stripped == "-":
            raise GateError("invalid entry inside provenance block")
        sub_kv = _split_mapping_line_stdlib(stripped, lineno=lineno)
        if sub_kv is None:
            raise GateError("invalid entry inside provenance block")
        sub_key_raw, sub_rest = sub_kv
        sub_key = _unquote_yaml_key_stdlib(sub_key_raw)
        if sub_key == name_key:
            if seen_contrib:
                raise GateError(f"duplicate provenance.{name_key}")
            seen_contrib = True
            contributor = _parse_yaml_scalar_stdlib(sub_rest, field_name=f"provenance.{name_key}")
        elif sub_key == id_key:
            if seen_contrib_id:
                raise GateError(f"duplicate provenance.{id_key}")
            seen_contrib_id = True
            raw_uid = _parse_yaml_scalar_stdlib(
                sub_rest, allow_quoted=False, field_name=f"provenance.{id_key}"
            )
            if raw_uid is None or not re.fullmatch(r"[1-9][0-9]*", raw_uid):
                raise GateError(f"provenance.{id_key} must be a canonical positive integer, got {raw_uid!r}")
            contributor_id = int(raw_uid)

    if skip_quote is not None:
        raise GateError("unclosed quoted string in YAML")
    if skip_flow_depth > 0:
        raise GateError("unclosed flow collection in YAML")

    return {
        "paper_id": paper_id,
        "contributor": contributor,
        "contributor_id": contributor_id,
    }


def _cross_check_data_provenance(raw_bytes: bytes, parsed_doc: Any, *, label: str) -> list[str]:
    """Fail closed if PyYAML (_NoAliasLoader) and extract_data_provenance_stdlib disagree on provenance."""
    if not isinstance(parsed_doc, dict):
        return [f"{label} must be a YAML mapping"]
    prov = parsed_doc.get("provenance")
    if not isinstance(prov, dict):
        return [f"{label} must contain a provenance mapping"]
    py_paper_id = parsed_doc.get("paper_id")
    py_contrib = prov.get("contributor")
    py_uid = prov.get("contributor_id")
    if type(py_paper_id) is not str:
        return [f"{label} paper_id must be a string, got {type(py_paper_id).__name__}"]
    if type(py_contrib) is not str:
        return [f"{label} provenance.contributor must be a string, got {type(py_contrib).__name__}"]
    if type(py_uid) is not int:
        return [f"{label} provenance.contributor_id must be an integer, got {type(py_uid).__name__}"]
    try:
        std = extract_data_provenance_stdlib(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, GateError) as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    if (
        std.get("paper_id") != py_paper_id
        or std.get("contributor") != py_contrib
        or std.get("contributor_id") != py_uid
        or type(std.get("paper_id")) is not str
        or type(std.get("contributor")) is not str
        or type(std.get("contributor_id")) is not int
    ):
        return [
            f"{label} provenance parser mismatch between PyYAML and stdlib parser "
            f"(PyYAML={(py_paper_id, py_contrib, py_uid)!r}, "
            f"stdlib={(std.get('paper_id'), std.get('contributor'), std.get('contributor_id'))!r})"
        ]
    return []


def _cross_check_paper_provenance(raw_bytes: bytes, parsed_doc: Any, *, label: str = "paper.yaml") -> list[str]:
    """Fail closed if PyYAML (_NoAliasLoader) and extract_paper_ids_regex disagree on provenance.contributor."""
    if not isinstance(parsed_doc, dict):
        return [f"{label} must be a YAML mapping"]
    prov = parsed_doc.get("provenance")
    if not isinstance(prov, dict):
        return [f"{label} must contain a provenance mapping"]
    py_contrib = prov.get("contributor")
    if type(py_contrib) is not str or not py_contrib:
        return [f"{label} provenance.contributor must be a non-empty string, got {type(py_contrib).__name__}"]
    try:
        paper_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"{label} is not valid UTF-8: {exc}"]
    std_contrib = extract_paper_ids_regex(paper_text).get("contributor")
    if type(std_contrib) is not str or std_contrib != py_contrib:
        return [
            f"{label} provenance parser mismatch between PyYAML and stdlib extractor "
            f"(PyYAML={py_contrib!r}, stdlib={std_contrib!r})"
        ]
    return []


def _extract_paper_ids_yaml(raw_text: str) -> dict[str, str | None]:
    """Parse paper.yaml with PyYAML (used by `gate` to inspect trusted main entries)."""
    import yaml

    doc = yaml.safe_load(raw_text)
    if not isinstance(doc, dict):
        return {k: None for k in _YAML_SCALAR_RE}
    prov = doc.get("provenance")
    contributor = prov.get("contributor") if isinstance(prov, dict) else None

    def _as_str(val: Any) -> str | None:
        if val is None or isinstance(val, (bool, dict, list)):
            return None
        s = str(val).strip()
        return s or None

    return {
        "pmcid": _as_str(doc.get("pmcid")),
        "pmid": _as_str(doc.get("pmid")),
        "doi": _as_str(doc.get("doi")),
        "paper_id": _as_str(doc.get("paper_id")),
        "contributor": _as_str(contributor),
    }


def _extract_paper_ids_yaml_safe(raw_text: str, label: str) -> dict[str, str | None]:
    """Parse paper.yaml with PyYAML, warning and falling back to regex if a stored file is malformed."""
    import yaml

    try:
        return _extract_paper_ids_yaml(raw_text)
    except (yaml.YAMLError, RecursionError) as exc:
        print(
            f"::warning::could not YAML-parse stored {label} ({type(exc).__name__}: {exc}); "
            "falling back to regex scan",
            file=sys.stderr,
        )
        return extract_paper_ids_regex(raw_text)


@dataclass(frozen=True)
class MainDuplicateIndex:
    """Immutable snapshot of main-branch identifiers for O(1) per-paper duplicate checks."""

    by_pmcid: Mapping[str, str]
    by_pmid: Mapping[str, str]
    by_doi: Mapping[str, str]


def build_main_duplicate_index(repo_root: Path, *, use_yaml: bool = True) -> MainDuplicateIndex:
    """Build an immutable read-only duplicate index from clean main (fresh CorpusIndex or single pass)."""
    by_pmcid: dict[str, str] = {}
    by_pmid: dict[str, str] = {}
    by_doi: dict[str, str] = {}
    papers_root = repo_root / "papers"
    if not papers_root.is_dir():
        return MainDuplicateIndex(MappingProxyType(by_pmcid), MappingProxyType(by_pmid), MappingProxyType(by_doi))

    if use_yaml:
        import importlib.util

        if importlib.util.find_spec("a4b.gate_index") is not None:
            from a4b.gate_index import CorpusIndex

            idx = CorpusIndex.open_if_fresh(repo_root)
            if idx is not None:
                try:
                    if idx._conn is not None:
                        rows = idx._conn.execute(
                            "SELECT rel_dir, pmcid, paper_id, folder_name, pmid, doi_norm "
                            "FROM paper_folders ORDER BY rel_dir"
                        ).fetchall()
                        for rel_dir, pmcid_val, paper_id_val, folder_name_val, pmid_val, doi_val in rows:
                            rel = str(rel_dir)
                            for key in (pmcid_val, paper_id_val, folder_name_val):
                                if key:
                                    by_pmcid.setdefault(str(key), rel)
                            if pmid_val:
                                by_pmid.setdefault(str(pmid_val).strip(), rel)
                            if doi_val:
                                by_doi.setdefault(str(doi_val), rel)
                        return MainDuplicateIndex(
                            MappingProxyType(by_pmcid), MappingProxyType(by_pmid), MappingProxyType(by_doi)
                        )
                finally:
                    idx.close()

    for paper_yaml in sorted(papers_root.rglob("paper.yaml")):
        rel_dir = paper_yaml.parent.relative_to(repo_root).as_posix()
        raw_text = paper_yaml.read_text(encoding="utf-8", errors="replace")
        ids = (
            _extract_paper_ids_yaml_safe(raw_text, f"{rel_dir}/paper.yaml")
            if use_yaml
            else extract_paper_ids_regex(raw_text)
        )
        for key in (ids.get("pmcid"), ids.get("paper_id"), paper_yaml.parent.name):
            if key:
                by_pmcid.setdefault(key, rel_dir)
        pmid_val = ids.get("pmid")
        if isinstance(pmid_val, str) and pmid_val.strip():
            by_pmid.setdefault(pmid_val.strip(), rel_dir)
        doi_val = _norm_doi(ids.get("doi"))
        if doi_val:
            by_doi.setdefault(doi_val, rel_dir)

    return MainDuplicateIndex(MappingProxyType(by_pmcid), MappingProxyType(by_pmid), MappingProxyType(by_doi))


def check_duplicate_ids_against_index(
    index: MainDuplicateIndex,
    pmcid: str,
    pmid: str | None,
    doi: str | None,
    *,
    exclude_folder: str | None = None,
) -> list[str]:
    problems: list[str] = []
    existing_pmcid = index.by_pmcid.get(pmcid)
    if existing_pmcid and existing_pmcid != exclude_folder:
        problems.append(f"duplicate pmcid {pmcid} already exists in {existing_pmcid}")
    target_pmid = pmid.strip() if isinstance(pmid, str) and pmid.strip() else None
    if target_pmid:
        existing_pmid = index.by_pmid.get(target_pmid)
        if existing_pmid and existing_pmid != exclude_folder:
            problems.append(f"duplicate pmid {target_pmid} already exists in {existing_pmid}")
    target_doi = _norm_doi(doi) if isinstance(doi, str) else None
    if target_doi:
        existing_doi = index.by_doi.get(target_doi)
        if existing_doi and existing_doi != exclude_folder:
            problems.append(f"duplicate doi {target_doi} already exists in {existing_doi}")
    return problems


def find_intrabatch_collisions(entries: Sequence[dict[str, Any]]) -> dict[str, list[str]]:
    """Detect intra-batch pmid, normalized doi, and qualified_id collisions across parsed candidates.

    Different papers sharing an association_key are explicitly allowed.
    """
    problems: dict[str, list[str]] = {}
    by_pmid: dict[str, list[tuple[str, str]]] = {}
    by_doi: dict[str, list[tuple[str, str]]] = {}
    by_qid: dict[str, list[tuple[str, str]]] = {}

    for entry in entries:
        pmcid = str(entry.get("pmcid") or "")
        folder = str(entry.get("folder") or "")
        kind = str(entry.get("kind") or "")
        changed = entry.get("changed_files") or set()
        paper_doc = entry.get("paper_doc")
        claims_doc = entry.get("claims_doc")

        if isinstance(paper_doc, dict) and (kind in ("new", "new_with_data") or (kind == "edit" and "paper.yaml" in changed)):
            raw_pmid = paper_doc.get("pmid")
            if raw_pmid is not None and not isinstance(raw_pmid, (bool, dict, list)):
                pmid_str = str(raw_pmid).strip()
                if pmid_str:
                    by_pmid.setdefault(pmid_str, []).append((pmcid, folder))
            raw_doi = paper_doc.get("doi")
            if isinstance(raw_doi, str):
                norm_doi = _norm_doi(raw_doi)
                if norm_doi:
                    by_doi.setdefault(norm_doi, []).append((pmcid, folder))

        if isinstance(claims_doc, dict) and kind in ("new", "new_with_data", "edit"):
            for list_key in ("claims", "method_performance_claims"):
                claim_items = claims_doc.get(list_key)
                if not isinstance(claim_items, list):
                    continue
                for claim in claim_items:
                    if not isinstance(claim, dict):
                        continue
                    cid = claim.get("claim_id")
                    if not isinstance(cid, str) or not cid:
                        continue
                    pref = _CLAIM_PMC_PREFIX_RE.match(cid)
                    if pref and pref.group(1) != pmcid:
                        problems.setdefault(folder, []).append(
                            f"claim_id {cid!r} uses another paper's prefix {pref.group(1)!r}; expected {pmcid!r}"
                        )
                    qid = cid if cid.startswith(f"{pmcid}.") else f"{pmcid}.{cid}"
                    by_qid.setdefault(qid, []).append((pmcid, folder))

    for pmid_val, owners in sorted(by_pmid.items()):
        if len({folder for _, folder in owners}) > 1:
            for pmcid, folder in owners:
                others = sorted({p for p, f in owners if f != folder})
                problems.setdefault(folder, []).append(
                    f"duplicate pmid {pmid_val} within batch: shared with {', '.join(others)}"
                )

    for doi_val, owners in sorted(by_doi.items()):
        if len({folder for _, folder in owners}) > 1:
            for pmcid, folder in owners:
                others = sorted({p for p, f in owners if f != folder})
                problems.setdefault(folder, []).append(
                    f"duplicate doi {doi_val} within batch: shared with {', '.join(others)}"
                )

    for qid_val, owners in sorted(by_qid.items()):
        if len({folder for _, folder in owners}) > 1:
            for pmcid, folder in owners:
                others = sorted({p for p, f in owners if f != folder})
                problems.setdefault(folder, []).append(
                    f"duplicate qualified claim_id {qid_val} within batch: shared with {', '.join(others)}"
                )

    return problems


def find_duplicate_ids_on_main(
    repo_root: Path,
    pmcid: str,
    pmid: str | None,
    doi: str | None,
    *,
    exclude_folder: str | None = None,
    exclude_folders: Collection[str] | None = None,
    use_yaml: bool = False,
) -> list[str]:
    papers_root = repo_root / "papers"
    if not papers_root.is_dir():
        return []
    excluded: set[str] = set(exclude_folders or ())
    if exclude_folder:
        excluded.add(exclude_folder)
    if use_yaml and len(excluded) <= 1:
        import importlib.util

        if importlib.util.find_spec("a4b.gate_index") is not None:
            from a4b.gate_index import CorpusIndex

            single_excl = next(iter(excluded), None)
            idx = CorpusIndex.open_if_fresh(repo_root, exclude_rel_dir=single_excl)
            if idx is not None:
                try:
                    return idx.find_duplicate_ids(pmcid, pmid, doi, exclude_folder=single_excl)
                finally:
                    idx.close()
    target_pmid = pmid.strip() if isinstance(pmid, str) and pmid.strip() else None
    target_doi = _norm_doi(doi) if isinstance(doi, str) else None
    problems: list[str] = []
    for paper_yaml in sorted(papers_root.rglob("paper.yaml")):
        rel_dir = paper_yaml.parent.relative_to(repo_root).as_posix()
        if rel_dir in excluded:
            continue
        raw_text = paper_yaml.read_text(encoding="utf-8", errors="replace")
        ids = (
            _extract_paper_ids_yaml_safe(raw_text, f"{rel_dir}/paper.yaml")
            if use_yaml
            else extract_paper_ids_regex(raw_text)
        )
        if ids.get("pmcid") == pmcid or paper_yaml.parent.name == pmcid:
            problems.append(f"duplicate pmcid {pmcid} already exists in {rel_dir}")
        if target_pmid and ids.get("pmid") == target_pmid:
            problems.append(f"duplicate pmid {target_pmid} already exists in {rel_dir}")
        if target_doi and _norm_doi(ids.get("doi")) == target_doi:
            problems.append(f"duplicate doi {target_doi} already exists in {rel_dir}")
    return problems


def parse_approval_comment(comment: dict[str, Any], expected_head_sha: str) -> tuple[bool, str]:
    """Validate an approval comment per ci_trusted_design.md §3.3."""
    created = comment.get("created_at")
    updated = comment.get("updated_at")
    if not created or created != updated:
        return False, "approval comment was edited after creation"
    body = comment.get("body")
    if not isinstance(body, str):
        return False, "approval comment has no body"
    m = APPROVE_RE.fullmatch(body.strip("\r\n"))
    if not m:
        return False, "comment does not match `a4b-approve <40-hex SHA>`"
    if m.group(1) != expected_head_sha:
        return False, "approval SHA does not match current pull request head"
    return True, "ok"


_PAPERS_HEADER_RE = re.compile(r"(?i)(?<![A-Za-z])Papers(?![A-Za-z])")
_BODY_ALLOWED_BLOCKED = (
    "",
    "no",
    "none",
    "the step, one heading from docs/join.md, and the reason.",
)


def _strip_html_comments_linear(text: str) -> str:
    """Strip HTML comments (`<!-- ... -->`) in O(N) time without regex backtracking."""
    if "<!--" not in text:
        return text
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        start = text.find("<!--", pos)
        if start < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        end = text.find("-->", start + 4)
        if end < 0:
            break
        out.append(" ")
        pos = end + 3
    return "".join(out)


def _strip_md_bold_backticks(text: str) -> str:
    """Strip markdown bold/underline-bold and backtick wrappers for PMCID parsing."""
    return text.replace("**", "").replace("__", "").replace("`", "")


def _parse_papers_continuation_line(line: str) -> list[str] | None:
    """Parse an indented continuation line under `Papers:` if it contains only PMCID tokens."""
    if not line or line[0] not in (" ", "\t"):
        return None
    stripped = line.strip(" \t")
    if not stripped or stripped[0] in ("#", "<", ">"):
        return None
    if stripped.startswith(("- ", "* ", "+ ")):
        stripped = stripped[2:].lstrip(" \t")
    if not stripped or ":" in stripped or "#" in stripped or "<" in stripped or ">" in stripped:
        return None
    cleaned = _strip_md_bold_backticks(stripped)
    tokens = [tok.strip("*_") for tok in re.split(r"[\s,]+", cleaned) if tok.strip("*_")]
    if not tokens or not all(PMCID_RE.fullmatch(tok.upper()) for tok in tokens):
        return None
    return [tok.upper() for tok in tokens]


def _extract_body_paper_ids(text: str) -> tuple[list[str], bool, bool]:
    """Extract PMCIDs from `Paper:` / `Papers:` / `Review:` lines (including indented `Papers:` continuations)."""
    cleaned = _strip_html_comments_linear(text)
    body_ids: list[str] = []
    header_count = 0
    saw_papers_plural = False
    in_papers_continuation = False

    for line in cleaned.splitlines():
        m_paper = BODY_PAPER_RE.match(line)
        if m_paper:
            header_count += 1
            header_prefix = line[: m_paper.start(1)]
            is_papers_plural = bool(_PAPERS_HEADER_RE.search(header_prefix))
            if is_papers_plural:
                saw_papers_plural = True
            body_ids.extend(
                x.upper() for x in TITLE_PMC_RE.findall(_strip_md_bold_backticks(m_paper.group(1)))
            )
            in_papers_continuation = is_papers_plural
            continue
        if in_papers_continuation:
            if BODY_BLOCKED_RE.match(line):
                in_papers_continuation = False
                continue
            cont_ids = _parse_papers_continuation_line(line)
            if cont_ids is not None:
                body_ids.extend(cont_ids)
            else:
                in_papers_continuation = False

    return body_ids, header_count > 0, (saw_papers_plural or header_count > 1)


def check_body_rules(body: str | None, pmcid: str, title: str | None = None) -> list[str]:
    """Verify PR body is within length cap, that every PMC id on a `Paper:`/`Review:` line (markdown markers allowed)
    and in the title matches the paper the files touch (`pmcid`), and that the body has no active `Blocked:` reason.
    The files decide the paper, so a body without a `Paper:` line passes."""
    text = body or ""
    if len(text) > MAX_PR_BODY_CHARS:
        return [f"PR body length {len(text)} exceeds {MAX_PR_BODY_CHARS}-char limit"]
    body_ids, _, _ = _extract_body_paper_ids(text)
    has_blocked_reason = False
    for raw_line in text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        m_blocked = BODY_BLOCKED_RE.match(line)
        if m_blocked and m_blocked.group(1).strip(" \t").lower() not in _BODY_ALLOWED_BLOCKED:
            has_blocked_reason = True
    title_ids = [t.upper() for t in TITLE_PMC_RE.findall(title or "")]
    problems: list[str] = []
    other_body = sorted({x for x in body_ids if x != pmcid})
    if other_body:
        problems.append(f"PR body names {', '.join(other_body)} but the files are for {pmcid}")
    other_title = sorted({x for x in title_ids if x != pmcid})
    if other_title:
        problems.append(f"PR title names {', '.join(other_title)} but the files are for {pmcid}")
    if has_blocked_reason:
        problems.append("PR body reports a `Blocked:` reason; resolve it or remove the line / set `Blocked: none`")
    return problems


def check_batch_body_rules(
    body: str | None,
    title: str | None,
    folder_pmcids: set[str],
) -> dict[str, list[str]]:
    """Apply PR-level and per-paper `Papers:`/`Paper:` exact-set, title, and `Blocked:` rules across a batch."""
    if not folder_pmcids:
        return {}
    if len(folder_pmcids) == 1:
        pmcid = next(iter(folder_pmcids))
        problems = check_body_rules(body, pmcid, title)
        return {pmcid: problems} if problems else {}

    text = body or ""
    if len(text) > MAX_PR_BODY_CHARS:
        msg = f"PR body length {len(text)} exceeds {MAX_PR_BODY_CHARS}-char limit"
        return {pmcid: [msg] for pmcid in folder_pmcids}

    per_pmcid: dict[str, list[str]] = {}
    pr_wide_blocks: list[str] = []
    for raw_line in text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        m_blocked = BODY_BLOCKED_RE.match(line)
        if not m_blocked or m_blocked.group(1).strip(" \t").lower() in _BODY_ALLOWED_BLOCKED:
            continue
        target_ids = [x.upper() for x in TITLE_PMC_RE.findall(line.split(":", 1)[0])]
        if target_ids:
            if all(pid in folder_pmcids for pid in target_ids):
                for pid in target_ids:
                    per_pmcid.setdefault(pid, []).append(
                        f"PR body reports a `Blocked ({pid}):` reason; resolve it before merge"
                    )
            else:
                pr_wide_blocks.append(
                    "PR body reports an out-of-batch `Blocked (PMC...):` reason; resolve it before merge"
                )
        else:
            pr_wide_blocks.append(
                "PR body reports a `Blocked:` reason; resolve it or remove the line / set `Blocked: none`"
            )

    body_ids, _, _ = _extract_body_paper_ids(text)
    declared_set = set(body_ids)
    if not body_ids:
        pr_wide_blocks.append("PR body must declare all batch PMCIDs via `Papers:` or `Paper:` lines")
    else:
        if len(body_ids) > 25 or len(declared_set) > 25:
            pr_wide_blocks.append(
                f"PR body declares {max(len(body_ids), len(declared_set))} paper entries, above the 25-paper limit"
            )
        extra_body = sorted(declared_set - folder_pmcids)
        if extra_body:
            pr_wide_blocks.append(f"PR body names {', '.join(extra_body)} which is not in the touched files")
        missing_body = sorted(folder_pmcids - declared_set)
        for pid in missing_body:
            per_pmcid.setdefault(pid, []).append(f"PR body does not declare {pid} in `Papers:`/`Paper:`")

    extra_title = sorted({t.upper() for t in TITLE_PMC_RE.findall(title or "") if t.upper() not in folder_pmcids})
    if extra_title:
        pr_wide_blocks.append(f"PR title names {', '.join(extra_title)} which is not in the touched files")

    if pr_wide_blocks:
        for pid in folder_pmcids:
            per_pmcid.setdefault(pid, []).extend(pr_wide_blocks)
    return per_pmcid


def is_batch_failure_for_pause(results: Sequence[Mapping[str, Any]]) -> bool:
    """KAN-207 batch failure-pause predicate: count whole-PR failures or >50% failing active folders."""
    active = [r for r in results if isinstance(r, Mapping) and r.get("verdict") != "already_merged"]
    if not active:
        return False
    n_fail = sum(1 for r in active if r.get("verdict") == "fail")
    n_pass = sum(1 for r in active if r.get("verdict") == "pass")
    if n_pass == 0 and n_fail > 0:
        return True
    return n_fail * 2 > len(active)


def _validate_commits_count(pr: dict[str, Any]) -> str | None:
    """Fail closed when the pull request API `commits` count is missing, invalid, or exceeds MAX_PR_COMMITS."""
    commits_count = pr.get("commits")
    if isinstance(commits_count, bool) or not isinstance(commits_count, int) or commits_count <= 0:
        return f"pull request commit count is missing or invalid ({commits_count!r})"
    if commits_count > MAX_PR_COMMITS:
        return f"pull request has {commits_count} commits, above the {MAX_PR_COMMITS}-commit limit"
    return None


def _max_string_len(obj: Any) -> int:
    if isinstance(obj, str):
        return len(obj)
    if isinstance(obj, dict):
        best = 0
        for k, v in obj.items():
            if isinstance(k, str):
                best = max(best, len(k))
            best = max(best, _max_string_len(v))
        return best
    if isinstance(obj, list):
        return max((_max_string_len(v) for v in obj), default=0)
    return 0


def check_soft_limits(
    raw_blobs: dict[str, bytes],
    docs: dict[str, Any],
    *,
    classification: FileClassification | None = None,
) -> list[str]:
    """Check owner-ruled auto-merge limits (400 KB/core file, 400 claims, 2000-char strings, etc.)."""
    reasons: list[str] = []
    kind = classification.kind if classification is not None else None
    check_core = kind in (None, "new", "new_with_data", "edit")

    if check_core:
        for name in ENTRY_FILES:
            raw = raw_blobs.get(name)
            if raw is not None and len(raw) > MAX_FILE_BYTES:
                reasons.append(f"{name} is {len(raw)} bytes, above the {MAX_FILE_BYTES}-byte auto-merge limit")
        claims_doc = docs.get("claims") or {}
        claims_list = claims_doc.get("claims") if isinstance(claims_doc, dict) else []
        if isinstance(claims_list, list) and len(claims_list) > MAX_CLAIMS:
            reasons.append(f"entry has {len(claims_list)} claims, above the {MAX_CLAIMS}-claim auto-merge limit")
        citations = claims_doc.get("citations") if isinstance(claims_doc, dict) else []
        if isinstance(citations, list) and len(citations) > MAX_CITATIONS:
            reasons.append(f"entry has {len(citations)} citations, above the {MAX_CITATIONS}-citation auto-merge limit")
        for stem in ("paper", "experiments", "claims"):
            doc = docs.get(stem)
            if doc is not None:
                max_len = _max_string_len(doc)
                if max_len > MAX_STRING_CHARS:
                    reasons.append(
                        f"{stem}.yaml has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
                    )

    if kind in ("new_with_data", "data_add", "data_edit"):
        if "data" not in docs:
            raise GateError(f"missing parsed data.yaml document for classification {kind!r}")
        max_len = _max_string_len(docs["data"])
        if max_len > MAX_STRING_CHARS:
            reasons.append(f"data.yaml has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit")
    if kind == "reproduction_add":
        if classification is None or not classification.files_by_name:
            raise GateError("missing reproduction file classification in check_soft_limits")
        repro_rel = next(iter(classification.files_by_name))
        repro_doc = (docs.get("reproductions") or {}).get(repro_rel)
        if repro_doc is None:
            raise GateError(f"missing parsed {repro_rel} document for reproduction_add")
        max_len = _max_string_len(repro_doc)
        if max_len > MAX_STRING_CHARS:
            reasons.append(
                f"{repro_rel} has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
            )
    if kind in ("review_add", "review_amend"):
        if classification is None or not classification.files_by_name:
            raise GateError("missing review file classification in check_soft_limits")
        review_rel = next(iter(classification.files_by_name))
        review_doc = (docs.get("reviews") or {}).get(review_rel)
        if review_doc is None:
            raise GateError(f"missing parsed {review_rel} document for {kind}")
        max_len = _max_string_len(review_doc)
        if max_len > MAX_STRING_CHARS:
            reasons.append(
                f"{review_rel} has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
            )
    if kind == "confirmation_add":
        if classification is None or not classification.files_by_name:
            raise GateError("missing confirmation file classification in check_soft_limits")
        conf_rel = next(iter(classification.files_by_name))
        conf_doc = (docs.get("confirmations") or {}).get(conf_rel)
        if conf_doc is None:
            raise GateError(f"missing parsed {conf_rel} document for {kind}")
        max_len = _max_string_len(conf_doc)
        if max_len > MAX_STRING_CHARS:
            reasons.append(
                f"{conf_rel} has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
            )
    if kind in ("dataset_add", "dataset_edit"):
        for stem in ("manifest", "dataset_spec"):
            doc = docs.get(stem)
            if doc is not None:
                max_len = _max_string_len(doc)
                if max_len > MAX_STRING_CHARS:
                    reasons.append(
                        f"{stem}.yaml has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
                    )
        for c_rel, c_doc in sorted((docs.get("contrasts") or {}).items()):
            max_len = _max_string_len(c_doc)
            if max_len > MAX_STRING_CHARS:
                reasons.append(
                    f"{c_rel} has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
                )
    if kind in ("sample_sheet_audit_add", "sample_sheet_audit_update"):
        if classification is None or not classification.files_by_name:
            raise GateError("missing sample_sheet_audit file classification in check_soft_limits")
        ssa_rel = next(iter(classification.files_by_name))
        ssa_doc = (docs.get("sample_sheet_audits") or {}).get(ssa_rel)
        if ssa_doc is None:
            raise GateError(f"missing parsed {ssa_rel} document for {kind}")
        max_len = _max_string_len(ssa_doc)
        if max_len > MAX_STRING_CHARS:
            reasons.append(
                f"{ssa_rel} has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
            )
    if kind == "blind_pass_add":
        if classification is None or not classification.files_by_name:
            raise GateError("missing blind pass file classification in check_soft_limits")
        bp_rel = next(iter(classification.files_by_name))
        bp_doc = (docs.get("blind_passes") or {}).get(bp_rel)
        if bp_doc is None:
            raise GateError(f"missing parsed {bp_rel} document for {kind}")
        max_len = _max_string_len(bp_doc)
        if max_len > MAX_STRING_CHARS:
            reasons.append(
                f"{bp_rel} has a string or key of {max_len} chars, above the {MAX_STRING_CHARS}-char limit"
            )
    return reasons



def check_dataset_body_rules(body: str | None, dataset_id: str) -> list[str]:
    """Verify PR body is within length cap, has matching `Dataset: <dataset_id>`, and has no active `Blocked:` reason."""
    text = body or ""
    if len(text) > MAX_PR_BODY_CHARS:
        return [f"PR body length {len(text)} exceeds {MAX_PR_BODY_CHARS}-char limit"]
    m_ds: re.Match[str] | None = None
    has_blocked_reason = False
    allowed_blocked = (
        "",
        "no",
        "none",
        "the step, one heading from docs/join.md, and the reason.",
    )
    for raw_line in text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if m_ds is None:
            m_ds = BODY_DATASET_RE.match(line)
        m_blocked = BODY_BLOCKED_RE.match(line)
        if m_blocked and m_blocked.group(1).strip(" \t").lower() not in allowed_blocked:
            has_blocked_reason = True
    problems: list[str] = []
    if not m_ds or m_ds.group(1) != dataset_id:
        problems.append(f"PR body must contain `Dataset: {dataset_id}` on its own line")
    if has_blocked_reason:
        problems.append("PR body reports a `Blocked:` reason; resolve it or remove the line / set `Blocked: none`")
    return problems


def _validate_rel_in_dataset_folder(rel: str) -> int | None:
    """Return hard byte cap for a valid relative path inside a declarative dataset folder, or None if disallowed."""
    if rel in ("manifest.yaml", "dataset_spec.yaml"):
        return MAX_DATA_YAML_BYTES
    if rel == "samples.tsv":
        return MAX_FETCH_BLOB_BYTES
    if DATASET_CONTRAST_REL_RE.fullmatch(rel):
        return MAX_DATA_YAML_BYTES
    if DATASET_FIXTURE_REL_RE.fullmatch(rel):
        return MAX_FETCH_BLOB_BYTES
    return None


def _validate_rel_in_folder(rel: str) -> int | None:
    """Return hard byte cap for a valid relative path inside a paper folder, or None if disallowed."""
    if rel in ENTRY_FILES:
        return MAX_FETCH_BLOB_BYTES
    if rel == "data.yaml":
        return MAX_DATA_YAML_BYTES
    if REPRO_REL_RE.fullmatch(rel):
        return MAX_REPRO_YAML_BYTES
    if REVIEW_REL_RE.fullmatch(rel):
        return MAX_REVIEW_YAML_BYTES
    if CONFIRMATION_REL_RE.fullmatch(rel):
        return MAX_CONFIRMATION_YAML_BYTES
    if SAMPLE_SHEET_AUDIT_REL_RE.fullmatch(rel):
        return MAX_SAMPLE_SHEET_AUDIT_YAML_BYTES
    if BLIND_PASS_REL_RE.fullmatch(rel):
        return MAX_BLIND_PASS_YAML_BYTES
    return None


def _ls_tree_folder(
    bare: Path,
    rev: str,
    folder: str,
    *,
    with_sizes: bool = False,
    rel_validator: Any = None,
) -> tuple[dict[str, tuple[str, str, str, int | None]] | None, list[str]]:
    args = ["ls-tree", "-r"]
    if with_sizes:
        args.append("-l")
    args.extend([rev, "--", f"{folder}/"])
    ls_proc = _git(bare, *args, check=False)
    if ls_proc.returncode != 0:
        return None, [f"git ls-tree failed for {folder} at {rev}"]
    entries: dict[str, tuple[str, str, str, int | None]] = {}
    prefix = f"{folder}/"
    validator = rel_validator or _validate_rel_in_folder
    for line in ls_proc.stdout.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        meta, path = line.split("\t", 1)
        parts = meta.split()
        expected_parts = 4 if with_sizes else 3
        if len(parts) != expected_parts:
            return None, [f"unexpected ls-tree line: {line!r}"]
        mode, obj_type, blob_sha = parts[:3]
        if not path.startswith(prefix):
            return None, [f"unexpected tree path {path!r}"]
        rel = path[len(prefix) :]
        max_bytes = validator(rel)
        if max_bytes is None:
            return None, [f"disallowed file path {path!r} inside {folder}"]
        if mode != "100644" or obj_type != "blob":
            return None, [f"{path}: must be a regular blob of mode 100644 (got mode={mode}, type={obj_type})"]
        size: int | None = None
        if with_sizes:
            size_str = parts[3]
            if size_str == "-" or not size_str.isdigit():
                return None, [f"{path}: missing blob size (possibly over {max_bytes} bytes)"]
            size = int(size_str)
            if size > max_bytes:
                return None, [f"{path}: size {size} exceeds hard limit {max_bytes} bytes"]
        entries[rel] = (mode, obj_type, blob_sha, size)
    return entries, []


def _verify_folder_at_base_and_main(
    bare: Path,
    merge_base: str,
    classification: FileClassification,
) -> tuple[dict[str, tuple[str, str, str, int | None]], dict[str, tuple[str, str, str, int | None]], list[str]]:
    base_tree: dict[str, tuple[str, str, str, int | None]] = {}
    main_tree: dict[str, tuple[str, str, str, int | None]] = {}
    api_rel_names = set(classification.files_by_name)
    is_dataset_cls = classification.kind in ("dataset_add", "dataset_edit")
    rel_validator = _validate_rel_in_dataset_folder if is_dataset_cls else _validate_rel_in_folder

    if classification.kind in ("new", "new_with_data", "dataset_add"):
        at_base = _git(bare, "rev-parse", "--verify", f"{merge_base}:{classification.folder}", check=False)
        if at_base.returncode == 0:
            return base_tree, main_tree, [f"{classification.folder} already exists at merge-base"]
        at_main = _git(bare, "rev-parse", "--verify", f"refs/heads/trusted_main:{classification.folder}", check=False)
        if at_main.returncode == 0:
            return base_tree, main_tree, [f"{classification.folder} already exists on main"]
        return base_tree, main_tree, []

    base_tree_res, base_errs = _ls_tree_folder(bare, merge_base, classification.folder, rel_validator=rel_validator)
    if base_errs or base_tree_res is None:
        return base_tree, main_tree, base_errs
    main_tree_res, main_errs = _ls_tree_folder(bare, "refs/heads/trusted_main", classification.folder, rel_validator=rel_validator)
    if main_errs or main_tree_res is None:
        return base_tree, main_tree, main_errs
    base_tree = base_tree_res
    main_tree = main_tree_res

    already_merged = classification.already_merged_by_name
    if is_dataset_cls:
        for name in ("manifest.yaml", "dataset_spec.yaml"):
            if name not in main_tree or (name not in base_tree and name not in already_merged):
                return base_tree, main_tree, [f"{name}: missing at merge-base or main; update your branch from main"]
    else:
        for name in ENTRY_FILES:
            if name not in main_tree or (name not in base_tree and name not in already_merged):
                return base_tree, main_tree, [f"{name}: missing at merge-base or main; update your branch from main"]

    if classification.kind == "data_add":
        if "data.yaml" in base_tree or "data.yaml" in main_tree:
            return base_tree, main_tree, ["data.yaml: already exists at merge-base or main; update your branch from main"]
    elif classification.kind in ("data_edit", "reproduction_add"):
        if "data.yaml" not in main_tree or ("data.yaml" not in base_tree and "data.yaml" not in already_merged):
            return base_tree, main_tree, ["data.yaml: missing at merge-base or main; update your branch from main"]

    if classification.kind == "reproduction_add":
        new_repro_rel = next(iter(api_rel_names))
        if any(r.lower() == new_repro_rel for r in base_tree) or any(r.lower() == new_repro_rel for r in main_tree):
            return base_tree, main_tree, [f"{new_repro_rel}: already exists at merge-base or main; update your branch from main"]

    if classification.kind == "review_add":
        new_review_rel = next(iter(api_rel_names))
        if any(r.lower() == new_review_rel for r in base_tree) or any(r.lower() == new_review_rel for r in main_tree):
            return base_tree, main_tree, [f"{new_review_rel}: already exists at merge-base or main; update your branch from main"]

    if classification.kind == "confirmation_add":
        new_conf_rel = next(iter(api_rel_names))
        if any(r.lower() == new_conf_rel for r in base_tree) or any(r.lower() == new_conf_rel for r in main_tree):
            return base_tree, main_tree, [f"{new_conf_rel}: already exists at merge-base or main; update your branch from main"]

    if classification.kind == "sample_sheet_audit_add":
        new_ssa_rel = next(iter(api_rel_names))
        if any(r.lower() == new_ssa_rel.lower() for r in base_tree) or any(r.lower() == new_ssa_rel.lower() for r in main_tree):
            return base_tree, main_tree, [f"{new_ssa_rel}: already exists at merge-base or main; update your branch from main"]

    if classification.kind == "sample_sheet_audit_update":
        target_ssa_rel = next(iter(api_rel_names))
        if target_ssa_rel not in base_tree or target_ssa_rel not in main_tree:
            return base_tree, main_tree, [f"{target_ssa_rel}: missing at merge-base or main; update your branch from main"]

    for rel, main_meta in main_tree.items():
        if rel in already_merged:
            continue
        base_meta = base_tree.get(rel)
        if base_meta is None or base_meta[2] != main_meta[2]:
            return base_tree, main_tree, [f"{rel}: changed on main since this branch diverged; update your branch from main"]
    for rel in base_tree:
        if rel not in main_tree:
            return base_tree, main_tree, [f"{rel}: removed on main since this branch diverged; update your branch from main"]

    return base_tree, main_tree, []


def _extract_verified_folder_blobs(
    head_bare: Path,
    head_sha: str,
    classification: FileClassification,
    repo_root: Path,
    base_tree: dict[str, tuple[str, str, str, int | None]],
    main_tree: dict[str, tuple[str, str, str, int | None]],
) -> tuple[dict[str, bytes] | None, str | None, list[str]]:
    tree_proc = _git(head_bare, "rev-parse", "--verify", f"{head_sha}:{classification.folder}", check=False)
    tree_id: str | None = None
    if tree_proc.returncode != 0:
        return None, None, [f"{classification.folder}: could not resolve git tree at {head_sha}"]
    cand_tree = tree_proc.stdout.decode("ascii", errors="replace").strip()
    if not SHA_RE.fullmatch(cand_tree):
        return None, None, [f"{classification.folder}: invalid git tree SHA {cand_tree!r}"]
    tree_id = cand_tree

    is_dataset_cls = classification.kind in ("dataset_add", "dataset_edit")
    rel_validator = _validate_rel_in_dataset_folder if is_dataset_cls else _validate_rel_in_folder
    entries, ls_errs = _ls_tree_folder(
        head_bare, head_sha, classification.folder, with_sizes=True, rel_validator=rel_validator
    )
    if ls_errs or entries is None:
        return None, tree_id, ls_errs

    api_rel_names = set(classification.files_by_name)
    if is_dataset_cls:
        for req in ("manifest.yaml", "dataset_spec.yaml"):
            if req not in entries:
                return None, tree_id, [f"{classification.folder}: missing required {req}"]
        if not any(DATASET_CONTRAST_REL_RE.fullmatch(rel) for rel in entries):
            return None, tree_id, [f"{classification.folder}: missing contrasts/<name>.yaml"]
        if classification.kind == "dataset_add":
            if set(entries) != api_rel_names:
                return None, tree_id, [f"{classification.folder}: head tree {sorted(entries)} does not match PR files {sorted(api_rel_names)}"]
        else:
            expected_head = set(main_tree) | api_rel_names
            if set(entries) != expected_head:
                return None, tree_id, [f"{classification.folder}: head tree {sorted(entries)} does not match expected {sorted(expected_head)}"]
    else:
        if not set(ENTRY_FILES).issubset(entries):
            return None, tree_id, [f"{classification.folder}: missing required core files {list(ENTRY_FILES)}"]

        if classification.kind == "new":
            if set(entries) != set(ENTRY_FILES):
                return None, tree_id, [f"{classification.folder}: expected exact files {list(ENTRY_FILES)}, found {sorted(entries)}"]
        elif classification.kind == "new_with_data":
            expected = set(ENTRY_FILES) | {"data.yaml"}
            if set(entries) != expected:
                return None, tree_id, [f"{classification.folder}: expected exact files {sorted(expected)}, found {sorted(entries)}"]
        else:
            expected_head = set(main_tree) | api_rel_names
            if set(entries) != expected_head:
                return None, tree_id, [f"{classification.folder}: head tree {sorted(entries)} does not match expected {sorted(expected_head)}"]
            if classification.kind in ("data_add", "data_edit", "reproduction_add") and "data.yaml" not in entries:
                return None, tree_id, [f"{classification.folder}: missing data.yaml"]

    repro_entries = [rel for rel in entries if rel.startswith("reproductions/")]
    if len(repro_entries) > MAX_REPRODUCTION_FILES:
        return None, tree_id, [f"{classification.folder}: has {len(repro_entries)} reproduction files, exceeding cap of {MAX_REPRODUCTION_FILES}"]
    if len({r.lower() for r in repro_entries}) != len(repro_entries):
        return None, tree_id, [f"{classification.folder}: case-colliding filenames in reproductions/"]

    review_entries = [rel for rel in entries if rel.startswith("reviews/")]
    if len(review_entries) > REVIEW_MAX_FILES:
        return None, tree_id, [f"{classification.folder}: has {len(review_entries)} review files, exceeding the cap of {REVIEW_MAX_FILES}"]
    if classification.kind == "review_add":
        fresh_on_main = _fresh_review_count(repo_root / classification.folder)
        if fresh_on_main + 1 > REVIEW_SLOTS:
            return None, tree_id, [f"{classification.folder}: has {fresh_on_main} reviews of the current claims, exceeding the {REVIEW_SLOTS} review slots"]
    if len({r.lower() for r in review_entries}) != len(review_entries):
        return None, tree_id, [f"{classification.folder}: case-colliding filenames in reviews/"]

    conf_entries = [rel for rel in entries if rel.startswith("confirmations/")]
    if len(conf_entries) > CONFIRMATION_MAX_FILES:
        return None, tree_id, [f"{classification.folder}: has {len(conf_entries)} confirmation files, exceeding the cap of {CONFIRMATION_MAX_FILES}"]
    if classification.kind == "confirmation_add":
        fresh_on_main = _fresh_confirmation_count(repo_root / classification.folder)
        if fresh_on_main + 1 > CONFIRMATION_SLOTS:
            return None, tree_id, [f"{classification.folder}: has {fresh_on_main} confirmations of the current claims, exceeding the {CONFIRMATION_SLOTS} confirmation slots"]
    if len({r.lower() for r in conf_entries}) != len(conf_entries):
        return None, tree_id, [f"{classification.folder}: case-colliding filenames in confirmations/"]

    ssa_entries = [rel for rel in entries if rel.startswith("sample_sheet_audits/")]
    if len(ssa_entries) > SAMPLE_SHEET_AUDIT_MAX_FILES:
        return None, tree_id, [
            f"{classification.folder}: has {len(ssa_entries)} sample-sheet audit files, exceeding cap of {SAMPLE_SHEET_AUDIT_MAX_FILES}"
        ]
    if len({r.lower() for r in ssa_entries}) != len(ssa_entries):
        return None, tree_id, [f"{classification.folder}: case-colliding filenames in sample_sheet_audits/"]

    bp_entries = [rel for rel in entries if rel.startswith("blind_passes/")]
    if len(bp_entries) > BLIND_PASS_MAX_FILES:
        return None, tree_id, [f"{classification.folder}: has {len(bp_entries)} blind pass files, exceeding the cap of {BLIND_PASS_MAX_FILES}"]
    if classification.kind == "blind_pass_add":
        fresh_on_main = _fresh_blind_pass_count(repo_root / classification.folder)
        if fresh_on_main + 1 > BLIND_PASS_SLOTS:
            return None, tree_id, [f"{classification.folder}: has {fresh_on_main} blind passes of the current claims, exceeding the {BLIND_PASS_SLOTS} blind pass slots"]
    if len({r.lower() for r in bp_entries}) != len(bp_entries):
        return None, tree_id, [f"{classification.folder}: case-colliding filenames in blind_passes/"]

    for rel, (_, _, blob_sha, _) in sorted(entries.items()):
        if rel in classification.files_by_name:
            api_sha = classification.files_by_name[rel].get("sha")
            if api_sha and api_sha != blob_sha:
                return None, tree_id, [f"{rel}: blob SHA {blob_sha} does not match pull request API SHA {api_sha}"]
        else:
            if rel not in main_tree or main_tree[rel][2] != blob_sha:
                return None, tree_id, [f"{rel}: differs from main; update your branch from main"]
            if rel not in classification.already_merged_by_name and (
                rel not in base_tree or base_tree[rel][2] != blob_sha
            ):
                return None, tree_id, [f"{rel}: differs from merge-base; update your branch from main"]
            main_sha_proc = _git(repo_root, "rev-parse", f"HEAD:{classification.folder}/{rel}", check=False)
            if main_sha_proc.returncode != 0:
                return None, tree_id, [f"{rel}: could not resolve blob on main"]
            if blob_sha != main_sha_proc.stdout.decode("ascii").strip():
                return None, tree_id, [f"{rel}: differs from main checkout; update your branch from main"]

    raw_blobs: dict[str, bytes] = {}
    for rel, (_, _, blob_sha, _) in sorted(entries.items()):
        max_bytes = rel_validator(rel) or MAX_FETCH_BLOB_BYTES
        exists = _git(head_bare, "cat-file", "-e", blob_sha, check=False)
        if exists.returncode != 0:
            return None, tree_id, [f"{rel}: blob omitted by size filter (exceeds {MAX_FETCH_BLOB_BYTES} bytes)"]
        cat = _git(head_bare, "cat-file", "blob", blob_sha, check=False)
        if cat.returncode != 0:
            return None, tree_id, [f"{rel}: could not read blob {blob_sha}"]
        if len(cat.stdout) > max_bytes:
            return None, tree_id, [f"{rel}: blob size {len(cat.stdout)} exceeds hard limit {max_bytes} bytes"]
        raw_blobs[rel] = cat.stdout

    return raw_blobs, tree_id, []


def fetch_and_verify_batch_blobs(
    remote_url: str,
    pr_number: int,
    head_sha: str,
    classifications: Sequence[FileClassification],
    repo_root: Path,
    *,
    allow_local_remote: bool = False,
    all_api_paths: set[str] | None = None,
    submit_batch_info_out: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, bytes]], dict[str, list[str]], dict[str, str], list[str]]:
    """Run one blobless bare fetch + union diff check + one blob-limited fetch across classified folders."""
    raw_blobs_by_folder: dict[str, dict[str, bytes]] = {}
    per_folder_problems: dict[str, list[str]] = {}
    tree_ids_by_folder: dict[str, str] = {}
    if not classifications:
        return raw_blobs_by_folder, per_folder_problems, tree_ids_by_folder, []

    with tempfile.TemporaryDirectory(prefix="a4b_bare_") as tmp:
        bare = Path(tmp) / "bare.git"
        bare.mkdir()
        _git(bare, "init", "--bare", "-q")
        proto_args = [] if allow_local_remote else ["-c", "protocol.file.allow=never"]
        fetch_cmd = [
            *proto_args,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--filter=blob:none",
            remote_url,
            f"refs/pull/{pr_number}/head",
        ]
        proc = _git(bare, *fetch_cmd, check=False, no_lazy_fetch=False)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            return {}, {}, {}, [f"bare git fetch failed: {err[:300]}"]

        fetched_sha = _git(bare, "rev-parse", "FETCH_HEAD").stdout.decode("ascii").strip()
        if fetched_sha != head_sha:
            return {}, {}, {}, [f"FETCH_HEAD {fetched_sha} does not match expected head SHA {head_sha}"]

        main_fetch = _git(
            bare,
            "-c",
            "protocol.file.allow=always",
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--filter=blob:none",
            str(repo_root),
            "HEAD:refs/heads/trusted_main",
            check=False,
            no_lazy_fetch=False,
        )
        if main_fetch.returncode != 0:
            return {}, {}, {}, ["could not load trusted main history for merge-base check"]

        mb_proc = _git(bare, "merge-base", "--all", head_sha, "refs/heads/trusted_main", check=False)
        bases = [line.strip() for line in mb_proc.stdout.decode("ascii", errors="replace").splitlines() if line.strip()]
        if mb_proc.returncode != 0 or not bases:
            shallow = _git(repo_root, "rev-parse", "--is-shallow-repository", check=False)
            if shallow.returncode == 0 and shallow.stdout.decode("ascii", errors="replace").strip() == "true":
                return {}, {}, {}, ["main history unavailable (shallow checkout)"]
            return {}, {}, {}, ["could not determine merge-base with main; update your branch from main"]
        if len(bases) != 1:
            return {}, {}, {}, ["your branch has more than one merge base with main; merge main into it"]
        merge_base = bases[0]

        diff_proc = _git(bare, "diff", "--name-only", "-z", "--no-renames", merge_base, head_sha, check=False)
        if diff_proc.returncode != 0:
            return {}, {}, {}, ["could not compute changed paths from git merge-base"]
        git_changed = [p for p in diff_proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if p]
        union_api_paths = (
            set(all_api_paths)
            if all_api_paths is not None
            else {
                str(f.get("filename") or "")
                for cls in classifications
                for f in list(cls.files_by_name.values()) + list(cls.already_merged_by_name.values())
            }
        )
        outside_git = [p for p in git_changed if p not in union_api_paths]
        if not git_changed or outside_git:
            return {}, {}, {}, [
                f"git diff from merge-base touches disallowed path(s): {', '.join(outside_git[:5]) or 'none'}"
            ]
        if set(git_changed) != union_api_paths:
            return {}, {}, {}, ["git diff from merge-base does not match pull request API file list; update your branch from main"]

        if submit_batch_info_out is not None:
            parents_proc = _git(bare, "rev-list", "--no-walk", "--parents", head_sha, check=False)
            parent_tokens = (
                parents_proc.stdout.decode("ascii", errors="replace").split()[1:]
                if parents_proc.returncode == 0
                else []
            )
            submit_batch_info_out["merge_base"] = merge_base
            submit_batch_info_out["parent_shas"] = parent_tokens
            submit_batch_info_out["commit_msg"] = _read_commit_message(bare, head_sha)
            submit_batch_info_out["touched_folders"] = _submit_batch_touched_paper_folders(bare, head_sha)

        trees_by_folder: dict[str, tuple[dict[str, tuple[str, str, str, int | None]], dict[str, tuple[str, str, str, int | None]]]] = {}
        active_classes: list[FileClassification] = []
        for cls in classifications:
            if cls.already_merged_by_name:
                head_raw = _ls_tree_folder_raw(bare, head_sha, cls.folder)
                main_raw = _ls_tree_folder_raw(bare, "refs/heads/trusted_main", cls.folder)
                am_probs: list[str] = []
                for rel, api_f in sorted(cls.already_merged_by_name.items()):
                    h_meta = head_raw.get(rel)
                    m_meta = main_raw.get(rel)
                    api_sha = api_f.get("sha")
                    if h_meta is None or h_meta[0] != "100644" or h_meta[1] != "blob":
                        am_probs.append(f"{rel}: head entry is not a regular 100644 blob")
                    elif m_meta is None or m_meta[0] != "100644" or m_meta[1] != "blob":
                        am_probs.append(f"{rel}: main entry is not a regular 100644 blob")
                    elif h_meta[2] != m_meta[2] or (api_sha and h_meta[2] != api_sha):
                        am_probs.append(f"{rel}: blob SHA does not match main")
                if am_probs:
                    per_folder_problems[cls.folder] = am_probs
                    continue
            if cls.kind in ("fail", "flag", "tooling", "already_merged"):
                continue
            base_tree, main_tree, probs = _verify_folder_at_base_and_main(bare, merge_base, cls)
            if probs:
                per_folder_problems[cls.folder] = probs
            else:
                trees_by_folder[cls.folder] = (base_tree, main_tree)
                active_classes.append(cls)

        if not active_classes:
            return raw_blobs_by_folder, per_folder_problems, tree_ids_by_folder, []

        # Fetch only the tip commit's blobs (bounded by depth=1 and blob:limit).
        head_bare = Path(tmp) / "head_bare.git"
        head_bare.mkdir()
        _git(head_bare, "init", "--bare", "-q")
        head_fetch = _git(
            head_bare,
            *proto_args,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--depth=1",
            f"--filter=blob:limit={MAX_FETCH_BLOB_BYTES}",
            remote_url,
            f"refs/pull/{pr_number}/head",
            check=False,
            no_lazy_fetch=False,
        )
        if head_fetch.returncode != 0:
            err = head_fetch.stderr.decode("utf-8", errors="replace").strip()
            return {}, {}, {}, [f"head blob fetch failed: {err[:300]}"]
        head_fetched_sha = _git(head_bare, "rev-parse", "FETCH_HEAD").stdout.decode("ascii").strip()
        if head_fetched_sha != head_sha:
            return {}, {}, {}, [f"FETCH_HEAD {head_fetched_sha} does not match expected head SHA {head_sha}"]

        for cls in active_classes:
            base_tree, main_tree = trees_by_folder[cls.folder]
            raw_blobs, tree_id, probs = _extract_verified_folder_blobs(
                head_bare, head_sha, cls, repo_root, base_tree, main_tree
            )
            if tree_id is not None:
                tree_ids_by_folder[cls.folder] = tree_id
            if probs or raw_blobs is None:
                per_folder_problems[cls.folder] = probs
            else:
                raw_blobs_by_folder[cls.folder] = raw_blobs

    return raw_blobs_by_folder, per_folder_problems, tree_ids_by_folder, []


def fetch_and_verify_blobs(
    remote_url: str,
    pr_number: int,
    head_sha: str,
    classification: FileClassification,
    repo_root: Path,
    *,
    allow_local_remote: bool = False,
) -> tuple[dict[str, bytes] | None, list[str]]:
    """Bare fetch PR head (blobless for graph/diff, then depth-1 blob-limited for folder blobs) and verify."""
    raw_by_folder, per_folder_probs, _, global_probs = fetch_and_verify_batch_blobs(
        remote_url,
        pr_number,
        head_sha,
        [classification],
        repo_root,
        allow_local_remote=allow_local_remote,
    )
    if global_probs:
        return None, global_probs
    if classification.folder in per_folder_probs:
        return None, per_folder_probs[classification.folder]
    raw_blobs = raw_by_folder.get(classification.folder)
    if raw_blobs is None:
        return None, [f"missing verified blobs for {classification.folder}"]
    return raw_blobs, []



def _get_contributor_lookup_memo(
    api: Any,
    memo: dict[str, dict[Any, Any]] | None = None,
) -> dict[str, dict[Any, Any]]:
    if memo is not None:
        memo.setdefault("commit_pulls", {})
        memo.setdefault("prs", {})
        memo.setdefault("commit_contributors", {})
        memo.setdefault("submit_batch_maps", {})
        memo.setdefault("users", {})
        return memo
    existing = getattr(api, "_contributor_lookup_memo", None)
    if (
        isinstance(existing, dict)
        and isinstance(existing.get("commit_pulls"), dict)
        and isinstance(existing.get("prs"), dict)
        and isinstance(existing.get("commit_contributors"), dict)
    ):
        existing.setdefault("submit_batch_maps", {})
        existing.setdefault("users", {})
        return existing
    created: dict[str, dict[Any, Any]] = {
        "commit_pulls": {},
        "prs": {},
        "commit_contributors": {},
        "submit_batch_maps": {},
        "users": {},
    }
    try:
        setattr(api, "_contributor_lookup_memo", created)
    except (AttributeError, TypeError):
        pass
    return created


def _cached_list_commit_pulls(
    api: GitHubAPI,
    commit_sha: str,
    memo: dict[str, dict[Any, Any]],
) -> list[dict[str, Any]]:
    pulls_cache = memo["commit_pulls"]
    if commit_sha in pulls_cache:
        return pulls_cache[commit_sha]
    pulls = api.list_commit_pulls(commit_sha)
    pulls_cache[commit_sha] = pulls
    return pulls


def _cached_get_pr(
    api: GitHubAPI,
    pr_number: int,
    memo: dict[str, dict[Any, Any]],
) -> dict[str, Any]:
    prs_cache = memo["prs"]
    if pr_number in prs_cache:
        return prs_cache[pr_number]
    pr_obj = api.get_pr(pr_number)
    prs_cache[pr_number] = pr_obj
    return pr_obj


_BATCH_BRANCH_PREFIX = "bot/batch-merge-"
_SUBMIT_BATCH_BRANCH_PREFIX = SUBMIT_BATCH_BRANCH_PREFIX
_SUBMIT_BATCH_MAX_PAPERS = 25
_SUBMIT_BATCH_ID_RE = SUBMIT_BATCH_ID_RE
_SUBMIT_PAPER_FOLDER_RE = re.compile(r"^papers/(PMC[0-9]{4})/(PMC[0-9]{1,12})$")
_SUBMIT_PAPER_TOUCHED_RE = re.compile(r"^papers/(PMC[0-9]{4})/(PMC[0-9]{1,12})/(.+)$")
_CALLER_PAPER_FOLDER_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})$")
_CALLER_PAPER_FILE_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/(.+\.(?:yaml|tsv))$")
_CALLER_DATASET_FILE_RE = re.compile(r"^datasets/[A-Za-z0-9][A-Za-z0-9_-]{0,127}/(.+\.(?:yaml|tsv))$")
_TRAILER_CONTRIB_DETECT_RE = re.compile(r"^[ \t]*A4B-Contributor-Id[ \t]*:", re.IGNORECASE)
_TRAILER_SOURCE_PR_DETECT_RE = re.compile(r"^[ \t]*A4B-Source-PR[ \t]*:", re.IGNORECASE)
_TRAILER_SOURCE_SUBMIT_DETECT_RE = re.compile(r"^[ \t]*A4B-Source-Submit[ \t]*:", re.IGNORECASE)
_TRAILER_SUBMIT_PAPER_DETECT_RE = re.compile(r"^[ \t]*A4B-Submit-Paper[ \t]*:", re.IGNORECASE)
_TRAILER_ANY_A4B_DETECT_RE = re.compile(r"^[ \t]*A4B-", re.IGNORECASE)
_TRAILER_GENERIC_LINE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*:[ \t]+\S[^\r]*$")
_TRAILER_CONTRIB_VALID_RE = re.compile(r"^A4B-Contributor-Id:[ \t]*([1-9][0-9]{0,19})[ \t]*$")
_TRAILER_SOURCE_PR_VALID_RE = re.compile(r"^A4B-Source-PR:[ \t]*#([1-9][0-9]{0,19})[ \t]*$")
_TRAILER_SOURCE_SUBMIT_VALID_RE = re.compile(r"^A4B-Source-Submit:[ \t]*([A-Za-z0-9._-]{1,80})[ \t]*$")
_TRAILER_SUBMIT_PAPER_VALID_RE = re.compile(
    r"^A4B-Submit-Paper:[ \t]*(papers/PMC[0-9]{4}/PMC[0-9]{1,12})[ \t]+([1-9][0-9]{0,19})[ \t]*$"
)
_DISALLOWED_TRAILER_ACTOR_IDS = frozenset({
    GHOST_USER_ID,
    APP_BOT_ID,
    GITHUB_ACTIONS_BOT_ID,
    READ_APP_BOT_ID,
})
_BOT_LOGINS = frozenset({
    APP_BOT_LOGIN,
    GITHUB_ACTIONS_BOT_LOGIN,
    READ_APP_BOT_LOGIN,
})
_NOREPLY_ID_RE = re.compile(
    r"^([1-9][0-9]*)\+([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)@users\.noreply\.github\.com$",
    re.IGNORECASE,
)
_NOREPLY_LOGIN_RE = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)@users\.noreply\.github\.com$",
    re.IGNORECASE,
)
_KNOWN_MAINTAINER_IDS: Mapping[str, int] = MappingProxyType({"harlan144": 27825556})
_PINNED_OWNER_SEED_COMMIT_SHA = "1d20803a6cf3a81c36791031519b09e82e368beb"
_PINNED_SEED_COMMIT_CONTRIBUTOR_IDS: Mapping[str, int] = MappingProxyType({
    _PINNED_OWNER_SEED_COMMIT_SHA: _KNOWN_MAINTAINER_IDS["harlan144"],
})
_PINNED_SEED_PAPER_FILES = frozenset({"paper.yaml", "claims.yaml", "experiments.yaml"})
_MAX_CODEOWNERS_BYTES = 64 * 1024


def _read_commit_message(repo_root: Path, commit_sha: str) -> str | None:
    proc = _git(repo_root, "log", "-1", "--format=%B", commit_sha, "--", check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def _final_commit_paragraph(commit_msg: str) -> list[str] | None:
    if not isinstance(commit_msg, str):
        return None
    paragraphs: list[list[str]] = []
    current: list[str] = []
    for line in commit_msg.replace("\r\n", "\n").split("\n"):
        if line.strip(" \t") == "":
            if current:
                paragraphs.append(current)
                current = []
        else:
            current.append(line)
    if current:
        paragraphs.append(current)
    return paragraphs[-1] if paragraphs else None


def _has_design_b_attribution_trailers(commit_msg: str) -> bool:
    for line in commit_msg.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if _TRAILER_CONTRIB_DETECT_RE.match(line) or _TRAILER_SOURCE_PR_DETECT_RE.match(line):
            return True
    return False


def _has_submit_batch_attribution_trailers(commit_msg: str) -> bool:
    for line in commit_msg.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if _TRAILER_SOURCE_SUBMIT_DETECT_RE.match(line) or _TRAILER_SUBMIT_PAPER_DETECT_RE.match(line):
            return True
    return False


def _has_batch_attribution_trailers(commit_msg: str) -> bool:
    return _has_design_b_attribution_trailers(commit_msg) or _has_submit_batch_attribution_trailers(commit_msg)


def _is_valid_submit_paper_folder(folder: str) -> bool:
    m = _SUBMIT_PAPER_FOLDER_RE.fullmatch(folder)
    return m is not None and m.group(1) == m.group(2)[:7]


def _parse_batch_attribution_trailers(commit_msg: str) -> tuple[int, int] | None:
    lines = _final_commit_paragraph(commit_msg)
    if not lines:
        return None
    contrib_indices: list[int] = []
    source_pr_indices: list[int] = []
    for idx, line in enumerate(lines):
        if _TRAILER_SOURCE_SUBMIT_DETECT_RE.match(line) or _TRAILER_SUBMIT_PAPER_DETECT_RE.match(line):
            return None
        if _TRAILER_CONTRIB_DETECT_RE.match(line):
            contrib_indices.append(idx)
        if _TRAILER_SOURCE_PR_DETECT_RE.match(line):
            source_pr_indices.append(idx)
    if len(contrib_indices) != 1 or len(source_pr_indices) != 1:
        return None
    for idx in (contrib_indices[0], source_pr_indices[0]):
        if idx + 1 < len(lines) and lines[idx + 1].startswith((" ", "\t")) and lines[idx + 1].strip():
            return None
    c_match = _TRAILER_CONTRIB_VALID_RE.fullmatch(lines[contrib_indices[0]])
    p_match = _TRAILER_SOURCE_PR_VALID_RE.fullmatch(lines[source_pr_indices[0]])
    if not c_match or not p_match:
        return None
    contributor_id = int(c_match.group(1))
    orig_pr = int(p_match.group(1))
    if contributor_id <= 0 or contributor_id in _DISALLOWED_TRAILER_ACTOR_IDS or orig_pr <= 0:
        return None
    return contributor_id, orig_pr


def parse_submit_batch_attribution_trailers(commit_msg: str) -> tuple[str, dict[str, int]] | None:
    """Parse strict per-folder attribution trailers from the final non-blank paragraph of `commit_msg`."""
    lines = _final_commit_paragraph(commit_msg)
    if not lines:
        return None
    batch_ids: list[str] = []
    folder_map: dict[str, int] = {}
    for line in lines:
        if line.startswith((" ", "\t")):
            return None
        if _TRAILER_ANY_A4B_DETECT_RE.match(line):
            if _TRAILER_CONTRIB_DETECT_RE.match(line) or _TRAILER_SOURCE_PR_DETECT_RE.match(line):
                return None
            if s_match := _TRAILER_SOURCE_SUBMIT_VALID_RE.fullmatch(line):
                batch_ids.append(s_match.group(1))
                if len(batch_ids) > 1:
                    return None
                continue
            if p_match := _TRAILER_SUBMIT_PAPER_VALID_RE.fullmatch(line):
                folder, cid_text = p_match.group(1), p_match.group(2)
                if not _is_valid_submit_paper_folder(folder) or folder in folder_map:
                    return None
                contributor_id = int(cid_text)
                if contributor_id <= 0 or contributor_id in _DISALLOWED_TRAILER_ACTOR_IDS:
                    return None
                folder_map[folder] = contributor_id
                if len(folder_map) > _SUBMIT_BATCH_MAX_PAPERS:
                    return None
                continue
            return None
        if not _TRAILER_GENERIC_LINE_RE.fullmatch(line):
            return None
    if len(batch_ids) != 1 or not (1 <= len(folder_map) <= _SUBMIT_BATCH_MAX_PAPERS):
        return None
    return batch_ids[0], folder_map


def format_submit_batch_attribution_trailers(
    batch_id: str,
    paper_contributors: list[tuple[str, int]],
) -> str:
    """Format and validate canonical submit-batch attribution trailers."""
    if not isinstance(batch_id, str) or not _SUBMIT_BATCH_ID_RE.fullmatch(batch_id):
        raise GateError(f"invalid submit batch id: {batch_id!r}")
    if isinstance(paper_contributors, (str, bytes)) or not isinstance(paper_contributors, (list, tuple)):
        raise GateError("paper_contributors must be a sequence of (folder, contributor_id) pairs")
    if not (1 <= len(paper_contributors) <= _SUBMIT_BATCH_MAX_PAPERS):
        raise GateError(
            f"submit batch must contain 1..{_SUBMIT_BATCH_MAX_PAPERS} papers, got {len(paper_contributors)}"
        )
    seen: dict[str, int] = {}
    for entry in paper_contributors:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            raise GateError(f"invalid paper contributor entry: {entry!r}")
        folder, contributor_id = entry
        if not isinstance(folder, str) or not _is_valid_submit_paper_folder(folder):
            raise GateError(f"invalid submit paper folder: {folder!r}")
        if folder in seen:
            raise GateError(f"duplicate submit paper folder: {folder!r}")
        if (
            isinstance(contributor_id, bool)
            or not isinstance(contributor_id, int)
            or contributor_id <= 0
            or contributor_id in _DISALLOWED_TRAILER_ACTOR_IDS
        ):
            raise GateError(f"invalid submit paper contributor_id for {folder}: {contributor_id!r}")
        seen[folder] = contributor_id
    lines = [f"A4B-Source-Submit: {batch_id}"]
    for folder in sorted(seen):
        lines.append(f"A4B-Submit-Paper: {folder} {seen[folder]}")
    return "\n".join(lines) + "\n"


def _is_known_bot_or_ghost_user(user: Any) -> bool:
    if not isinstance(user, dict) or _is_ghost_user(user):
        return True
    if user.get("type") == "Bot":
        return True
    uid = user.get("id")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
        return True
    if uid in _DISALLOWED_TRAILER_ACTOR_IDS:
        return True
    login = user.get("login")
    if isinstance(login, str) and (login.lower() == GHOST_USER_LOGIN or login.lower() in _BOT_LOGINS):
        return True
    return False


def _is_app_bot_actor(actor: Any) -> bool:
    if not isinstance(actor, dict) or _is_ghost_user(actor):
        return False
    uid = actor.get("id")
    login = actor.get("login")
    return (
        not isinstance(uid, bool)
        and uid == APP_BOT_ID
        and actor.get("type") == "Bot"
        and isinstance(login, str)
        and login.lower() == APP_BOT_LOGIN
    )


def _cached_get_pr_or_none(
    api: GitHubAPI,
    pr_number: int,
    memo: dict[str, dict[Any, Any]],
) -> dict[str, Any] | None:
    try:
        return _cached_get_pr(api, pr_number, memo)
    except GitHubHTTPError as exc:
        if exc.status_code in (404, 410, 422):
            return None
        raise


def _resolve_commit_contributor_details(
    api: GitHubAPI,
    repo_root: Path,
    commit_sha: str,
    *,
    merged_prs: list[dict[str, Any]] | None = None,
    lookup_memo: dict[str, dict[Any, Any]] | None = None,
) -> tuple[int | None, str | None, bool]:
    """Resolve `(user.id, user.login, trusted)` of the single merged PR for `commit_sha`.

    For a non-bot PR whose commit carries batch attribution trailers or uses a reserved
    same-repo branch, returns `(uid, login, False)` so positive attribution fails closed
    while self-audit checks can still refuse the PR author.
    """
    memo = _get_contributor_lookup_memo(api, lookup_memo)
    if merged_prs is None:
        pulls = _cached_list_commit_pulls(api, commit_sha, memo)
        merged_prs = [
            p for p in pulls
            if isinstance(p, dict) and p.get("merged_at") and p.get("merge_commit_sha") == commit_sha
        ]
    if len(merged_prs) != 1:
        return None, None, False
    pr = merged_prs[0]
    user = pr.get("user")
    if not isinstance(user, dict) or _is_ghost_user(user):
        return None, None, False
    uid = user.get("id")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
        return None, None, False

    head = pr.get("head")
    head_ref = head.get("ref") if isinstance(head, dict) else None
    login = user.get("login")
    is_bot_actor = (
        uid in (APP_BOT_ID, GITHUB_ACTIONS_BOT_ID, READ_APP_BOT_ID)
        or user.get("type") == "Bot"
        or (isinstance(login, str) and login.lower() in _BOT_LOGINS)
    )

    if is_bot_actor:
        if uid != APP_BOT_ID or user.get("type") != "Bot":
            return None, None, False
        if not isinstance(login, str) or login.lower() != APP_BOT_LOGIN:
            return None, None, False
        base = pr.get("base")
        if not isinstance(base, dict) or base.get("ref") != "main":
            return None, None, False
        if not isinstance(head, dict):
            return None, None, False
        head_repo = head.get("repo")
        if not isinstance(head_repo, dict) or head_repo.get("full_name") != api.repo:
            return None, None, False
        if not isinstance(head_ref, str) or not head_ref.startswith(_BATCH_BRANCH_PREFIX):
            return None, None, False

        commit_msg = _read_commit_message(repo_root, commit_sha)
        if commit_msg is None or _has_submit_batch_attribution_trailers(commit_msg):
            return None, None, False
        parsed = _parse_batch_attribution_trailers(commit_msg)
        if parsed is None:
            return None, None, False
        contributor_id, orig_pr = parsed
        if pr.get("number") is not None and orig_pr == pr.get("number"):
            return None, None, False
        try:
            orig_pr_obj = _cached_get_pr(api, orig_pr, memo)
        except GitHubHTTPError as exc:
            if exc.status_code in (404, 410, 422):
                return None, None, False
            raise
        if not isinstance(orig_pr_obj, dict):
            return None, None, False
        if orig_pr_obj.get("number") not in (None, orig_pr):
            return None, None, False
        orig_user = orig_pr_obj.get("user")
        if _is_known_bot_or_ghost_user(orig_user):
            return None, None, False
        if orig_user.get("id") != contributor_id:
            return None, None, False
        return contributor_id, validate_login(orig_user.get("login")), True

    norm_login = validate_login(login)
    head_repo = head.get("repo") if isinstance(head, dict) else None
    if (
        isinstance(head_repo, dict)
        and head_repo.get("full_name") == api.repo
        and isinstance(head_ref, str)
        and (head_ref.startswith(_BATCH_BRANCH_PREFIX) or head_ref == "trusted-verifications/update")
    ):
        return uid, norm_login, False
    commit_msg = _read_commit_message(repo_root, commit_sha)
    if commit_msg is None or _has_batch_attribution_trailers(commit_msg):
        return uid, norm_login, False
    return uid, norm_login, True


def _resolve_commit_contributor_id(
    api: GitHubAPI,
    repo_root: Path,
    commit_sha: str,
    merged_prs: list[dict[str, Any]],
    lookup_memo: dict[str, dict[Any, Any]],
) -> int | None:
    uid, _, trusted = _resolve_commit_contributor_details(
        api, repo_root, commit_sha, merged_prs=merged_prs, lookup_memo=lookup_memo
    )
    return uid if trusted else None


def _resolve_commit_contributor(api: GitHubAPI, repo_root: Path, commit_sha: str) -> tuple[int | None, str | None]:
    """Resolve `(user.id, user.login)` of the single merged PR for `commit_sha`, including trusted batch-merge trailers."""
    uid, login, trusted = _resolve_commit_contributor_details(api, repo_root, commit_sha)
    if not trusted:
        return None, None
    return uid, login


def _lookup_original_contributor(api: GitHubAPI, repo_root: Path, rel_path: str) -> tuple[int | None, str | None]:
    """Find `(user.id, user.login)` of the merged PR whose merge_commit_sha added `rel_path` on main.

    The history is followed across exact renames only (`-M100%`) along first-parent `main`, so a folder move
    is not read as the file's first add, non-first-parent branch commits are skipped, and a new file that merely
    resembles an existing one is not read as its copy. A file added more than once (deleted and re-added) is
    ambiguous and returns `(None, None)`.
    """
    proc = _git(
        repo_root,
        "log",
        "--first-parent",
        "--follow",
        "-M100%",
        "--diff-filter=A",
        "--format=%H",
        "--",
        rel_path,
        check=False,
    )
    if proc.returncode != 0:
        return None, None
    adds = proc.stdout.decode("ascii", errors="replace").split()
    if len(adds) != 1 or not SHA_RE.fullmatch(adds[0]):
        return None, None
    return _resolve_commit_contributor(api, repo_root, adds[0])


def _load_codeowners_maintainers(repo_root: Path) -> frozenset[str]:
    """Return casefolded GitHub logins declared as individual owners in `.github/CODEOWNERS`."""
    gh_dir = repo_root / ".github"
    codeowners = gh_dir / "CODEOWNERS"
    if gh_dir.is_symlink() or not gh_dir.is_dir() or codeowners.is_symlink():
        return frozenset()
    try:
        st = os.lstat(codeowners)
    except OSError:
        return frozenset()
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_CODEOWNERS_BYTES:
        return frozenset()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(codeowners, flags)
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(_MAX_CODEOWNERS_BYTES + 1)
    except OSError:
        return frozenset()
    if len(raw) > _MAX_CODEOWNERS_BYTES:
        return frozenset()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return frozenset()
    owners: set[str] = set()
    for line in text.replace("\r\n", "\n").split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tokens = stripped.split()
        if len(tokens) < 2:
            continue
        for tok in tokens[1:]:
            if tok.startswith("#"):
                break
            if tok.startswith("@") and "/" not in tok:
                login = validate_login(tok[1:])
                if login is not None:
                    owners.add(login.casefold())
    return frozenset(owners)


def _match_maintainer_email(email: str, maintainers: frozenset[str]) -> tuple[int | None, str] | None:
    addr = email.strip()
    if m := _NOREPLY_ID_RE.fullmatch(addr):
        login = validate_login(m.group(2))
        if login is None:
            return None
        login_lower = login.casefold()
        if login_lower not in maintainers:
            return None
        uid = int(m.group(1))
        known_uid = _KNOWN_MAINTAINER_IDS.get(login_lower)
        if known_uid is not None and uid != known_uid:
            return None
        return uid, login
    if m := _NOREPLY_LOGIN_RE.fullmatch(addr):
        login = validate_login(m.group(1))
        if login is not None and login.casefold() in maintainers:
            return _KNOWN_MAINTAINER_IDS.get(login.casefold()), login
        return None
    return None


def _resolve_direct_maintainer_commit(
    repo_root: Path,
    commit_sha: str,
    maintainers: frozenset[str],
) -> tuple[int | None, str] | None:
    """Resolve `(uid, login)` for a direct commit (no PR/trailers) authored by a CODEOWNERS maintainer."""
    if not maintainers:
        return None
    commit_msg = _read_commit_message(repo_root, commit_sha)
    if commit_msg is None or _has_batch_attribution_trailers(commit_msg):
        return None
    proc = _git(repo_root, "log", "-1", "--format=%an%x00%ae%x00%cn%x00%ce", commit_sha, "--", check=False)
    if proc.returncode != 0:
        return None
    parts = proc.stdout.decode("utf-8", errors="replace").rstrip("\r\n").split("\x00")
    if len(parts) != 4:
        return None
    _, ae, cn, ce = parts
    author_match = _match_maintainer_email(ae, maintainers)
    if author_match is None:
        return None
    is_github_web_committer = cn.strip() == "GitHub" and ce.strip().casefold().split("@") == ["noreply", "github.com"]
    if not is_github_web_committer and _match_maintainer_email(ce, maintainers) is None:
        return None
    return author_match


def _lookup_file_contributors(api: GitHubAPI, repo_root: Path, rel_path: str) -> tuple[list[tuple[int | None, str]], bool]:
    """Return `(contributors, has_unattributed)` for all first-parent commits that added or modified `rel_path`."""
    proc = _git(
        repo_root,
        "log",
        "--first-parent",
        "--follow",
        "-M100%",
        "--format=%H",
        "--",
        rel_path,
        check=False,
    )
    if proc.returncode != 0:
        return [], True
    shas = proc.stdout.decode("ascii", errors="replace").split()
    if not shas:
        return [], True
    memo = _get_contributor_lookup_memo(api)
    maintainers: frozenset[str] | None = None
    contributors: list[tuple[int | None, str]] = []
    seen: set[tuple[int | None, str]] = set()
    unattributed = False
    for sha in shas:
        if not SHA_RE.fullmatch(sha):
            unattributed = True
            continue
        uid, login, trusted = _resolve_commit_contributor_details(api, repo_root, sha)
        if not trusted and uid is not None and login is not None:
            unattributed = True
            pair = (uid, login)
            if pair not in seen:
                seen.add(pair)
                contributors.append(pair)
            continue
        if uid is None or login is None:
            pulls = _cached_list_commit_pulls(api, sha, memo)
            if not pulls:
                if maintainers is None:
                    maintainers = _load_codeowners_maintainers(repo_root)
                maint = _resolve_direct_maintainer_commit(repo_root, sha, maintainers)
                if maint is not None:
                    if maint not in seen:
                        seen.add(maint)
                        contributors.append(maint)
                    continue
        if uid is None or login is None:
            unattributed = True
            continue
        pair = (uid, login)
        if pair not in seen:
            seen.add(pair)
            contributors.append(pair)
    return contributors, unattributed


def _verify_bot_batch_pr_obj(
    api: GitHubAPI,
    bot_pr_num: int,
    commit_sha: str,
    head_ref: str,
    lookup_memo: dict[str, dict[Any, Any]],
) -> bool:
    bot_pr_obj = _cached_get_pr_or_none(api, bot_pr_num, lookup_memo)
    if (
        not isinstance(bot_pr_obj, dict)
        or bot_pr_obj.get("number") not in (None, bot_pr_num)
        or bot_pr_obj.get("merge_commit_sha") not in (None, commit_sha)
        or ("merged_at" in bot_pr_obj and not bot_pr_obj.get("merged_at"))
        or (bot_pr_obj.get("user") is not None and not _is_app_bot_actor(bot_pr_obj.get("user")))
        or not _is_app_bot_actor(bot_pr_obj.get("merged_by"))
    ):
        return False
    if "base" in bot_pr_obj:
        bp_base = bot_pr_obj.get("base")
        if not isinstance(bp_base, dict) or bp_base.get("ref") != "main":
            return False
    if "head" in bot_pr_obj:
        bp_head = bot_pr_obj.get("head")
        bp_head_repo = bp_head.get("repo") if isinstance(bp_head, dict) else None
        if (
            not isinstance(bp_head, dict)
            or bp_head.get("ref") != head_ref
            or not isinstance(bp_head_repo, dict)
            or bp_head_repo.get("full_name") != api.repo
        ):
            return False
    return True


def _submit_batch_touched_paper_folders(repo_root: Path, commit_sha: str) -> set[str] | None:
    if not SHA_RE.fullmatch(commit_sha):
        return None
    proc = _git(
        repo_root,
        "diff-tree",
        "--no-commit-id",
        "--name-status",
        "--no-renames",
        "-r",
        "-z",
        "-m",
        "--first-parent",
        "--root",
        commit_sha,
        "--",
        check=False,
    )
    if proc.returncode != 0:
        return None
    tokens = proc.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    if not tokens or len(tokens) % 2 != 0:
        return None
    folders: set[str] = set()
    paper_yaml_added: set[str] = set()
    for idx in range(0, len(tokens), 2):
        status, path = tokens[idx], tokens[idx + 1]
        if status != "A" or not path or "\\" in path or any(seg in ("", ".", "..") for seg in path.split("/")):
            return None
        m = _SUBMIT_PAPER_TOUCHED_RE.fullmatch(path)
        if m is None or m.group(1) != m.group(2)[:7]:
            return None
        folder = f"papers/{m.group(1)}/{m.group(2)}"
        folders.add(folder)
        if m.group(3) == "paper.yaml":
            paper_yaml_added.add(folder)
    if not folders or folders != paper_yaml_added:
        return None
    parent_proc = _git(repo_root, "rev-parse", "--verify", "-q", f"{commit_sha}^1", check=False)
    if parent_proc.returncode == 0:
        ls_parent = _git(
            repo_root,
            "ls-tree",
            "-z",
            f"{commit_sha}^1",
            "--",
            *(f"{f}/" for f in sorted(folders)),
            check=False,
        )
        if ls_parent.returncode != 0 or ls_parent.stdout:
            return None
    return folders


def _resolve_submit_batch_contributor(
    api: GitHubAPI,
    uid: int,
    lookup_memo: dict[str, dict[Any, Any]],
) -> tuple[int, str] | None:
    """Resolve `(uid, login)` from `GET /user/{uid}` (memoized, refusing ghost/bot/invalid accounts)."""
    if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0 or uid in _DISALLOWED_TRAILER_ACTOR_IDS:
        return None
    users_cache = lookup_memo.setdefault("users", {})
    if uid in users_cache:
        return users_cache[uid]
    try:
        user_obj = api.get_user(uid)
    except GitHubHTTPError as exc:
        if exc.status_code in (404, 410, 422):
            users_cache[uid] = None
            return None
        raise
    if _is_known_bot_or_ghost_user(user_obj) or user_obj.get("id") != uid:
        users_cache[uid] = None
        return None
    login = validate_login(user_obj.get("login"))
    if not login:
        users_cache[uid] = None
        return None
    pair = (uid, login)
    users_cache[uid] = pair
    return pair


def verify_submit_batch_pr_commit(
    api: GitHubAPI,
    pr: dict[str, Any],
    submit_info: dict[str, Any],
    expected_folders: set[str],
    lookup_memo: dict[str, dict[Any, Any]],
) -> tuple[str | None, dict[str, tuple[int, str]], dict[str, list[str]], list[str]]:
    """Verify submit-batch PR commit trailers, branch/tree binding, and per-folder GitHub accounts."""
    head_ref = (pr.get("head") or {}).get("ref")
    if not isinstance(head_ref, str) or not head_ref.startswith(_SUBMIT_BATCH_BRANCH_PREFIX) or "-pm-" in head_ref:
        return None, {}, {}, ["submit-batch PR head ref is invalid"]
    commit_msg = submit_info.get("commit_msg")
    if not isinstance(commit_msg, str) or _has_design_b_attribution_trailers(commit_msg):
        return None, {}, {}, ["submit-batch commit message is missing or carries disallowed Design B trailers"]
    parsed = parse_submit_batch_attribution_trailers(commit_msg)
    if parsed is None:
        return None, {}, {}, ["submit-batch commit trailers failed strict parsing"]
    batch_id, folder_map = parsed
    if head_ref != f"{_SUBMIT_BATCH_BRANCH_PREFIX}{batch_id}":
        return None, {}, {}, [f"submit-batch branch {head_ref!r} does not match trailer batch id {batch_id!r}"]
    parent_shas = submit_info.get("parent_shas")
    merge_base = submit_info.get("merge_base")
    if not isinstance(parent_shas, list) or len(parent_shas) != 1 or not merge_base or parent_shas[0] != merge_base:
        return None, {}, {}, ["submit-batch PR must be a single commit directly on top of merge-base"]
    touched_folders = submit_info.get("touched_folders")
    if touched_folders is None or touched_folders != set(folder_map.keys()):
        return None, {}, {}, ["submit-batch commit touched folders/paper.yaml additions do not match trailers"]
    if expected_folders != set(folder_map.keys()):
        return None, {}, {}, ["submit-batch PR file list folders do not match commit trailers"]

    contributors: dict[str, tuple[int, str]] = {}
    folder_errors: dict[str, list[str]] = {}
    for folder, uid in sorted(folder_map.items()):
        resolved = _resolve_submit_batch_contributor(api, uid, lookup_memo)
        if resolved is None:
            folder_errors[folder] = [f"could not resolve valid GitHub contributor account for user id {uid}"]
        else:
            contributors[folder] = resolved
    return batch_id, contributors, folder_errors, []


def lookup_original_contributor_id(
    api: GitHubAPI,
    repo_root: Path,
    path_or_folder: str,
    *,
    memo: dict[str, dict[Any, Any]] | None = None,
) -> int | None:
    """Find the numeric GitHub user.id of the merged PR whose merge_commit_sha added target YAML/TSV on main.

    The history is followed across exact renames only (`-M100%`) along first-parent `main`, so a folder move
    is not read as the file's first add, non-first-parent branch commits are skipped, and a new file that merely
    resembles an existing one is not read as its copy. A file added more than once (deleted and re-added) is
    ambiguous and returns None.

    When the adding commit came from a trusted batch-merge PR authored and merged by `APP_BOT_ID` on
    `bot/batch-merge-*`, resolve the original contributor either from per-folder `A4B-Source-Submit` +
    `A4B-Submit-Paper` trailers on `bot/batch-merge-submit-<batch_id>` (bound to the commit's touched paper
    folders) or from the unique `A4B-Contributor-Id` and `A4B-Source-PR` trailers cross-checked against
    `api.get_pr(orig_pr)["user"]["id"]`.

    The pinned public seed commit pushed directly with no PR resolves to the repository owner id only for
    its added paper entry files (`paper.yaml`, `claims.yaml`, `experiments.yaml`).
    """
    if not isinstance(path_or_folder, str):
        return None
    norm_target = path_or_folder.strip("/")
    if not norm_target or "\\" in norm_target or any(seg in ("", ".", "..") for seg in norm_target.split("/")):
        return None
    if m := _CALLER_PAPER_FOLDER_RE.fullmatch(norm_target):
        rel_path = f"{norm_target}/paper.yaml"
        norm_folder = norm_target
    elif m := _CALLER_PAPER_FILE_RE.fullmatch(norm_target):
        rel_path = norm_target
        norm_folder = f"papers/{m.group(1)}/{m.group(2)}"
    elif _CALLER_DATASET_FILE_RE.fullmatch(norm_target):
        rel_path = norm_target
        norm_folder = ""
    else:
        return None

    proc = _git(
        repo_root,
        "log",
        "--first-parent",
        "--follow",
        "-M100%",
        "--diff-filter=A",
        "--name-only",
        "-z",
        "--format=@%H",
        "--",
        rel_path,
        check=False,
    )
    if proc.returncode != 0:
        return None
    records: list[tuple[str, str]] = []
    cur_sha = ""
    for tok in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
        if not tok:
            continue
        if tok.startswith("@"):
            cur_sha = tok[1:].strip()
            if not SHA_RE.fullmatch(cur_sha):
                return None
            continue
        path_tok = tok[1:] if tok.startswith("\n") else tok
        if not cur_sha or not path_tok:
            return None
        records.append((cur_sha, path_tok))
    if len(records) != 1:
        return None
    commit_sha, added_rel_path = records[0]
    added_folder = ""
    if norm_folder:
        am = _CALLER_PAPER_FILE_RE.fullmatch(added_rel_path)
        added_folder = f"papers/{am.group(1)}/{am.group(2)}" if am else ""

    pinned_uid = _PINNED_SEED_COMMIT_CONTRIBUTOR_IDS.get(commit_sha)
    if pinned_uid is not None:
        if added_folder and added_rel_path in {f"{added_folder}/{name}" for name in _PINNED_SEED_PAPER_FILES}:
            return pinned_uid
        return None

    lookup_memo = _get_contributor_lookup_memo(api, memo)
    commit_cache = lookup_memo["commit_contributors"]
    cache_key = (commit_sha, added_folder or rel_path)
    if cache_key in commit_cache:
        return commit_cache[cache_key]

    pulls = _cached_list_commit_pulls(api, commit_sha, lookup_memo)
    merged_prs = [
        p for p in pulls
        if isinstance(p, dict) and p.get("merged_at") and p.get("merge_commit_sha") == commit_sha
    ]
    if len(merged_prs) != 1:
        commit_cache[cache_key] = None
        return None
    pr = merged_prs[0]
    user = pr.get("user")
    if not isinstance(user, dict) or _is_ghost_user(user):
        commit_cache[cache_key] = None
        return None
    uid = user.get("id")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
        commit_cache[cache_key] = None
        return None

    head = pr.get("head")
    head_ref = head.get("ref") if isinstance(head, dict) else None
    login = user.get("login")
    is_bot_actor = (
        uid in (APP_BOT_ID, GITHUB_ACTIONS_BOT_ID, READ_APP_BOT_ID)
        or user.get("type") == "Bot"
        or (isinstance(login, str) and login.lower() in _BOT_LOGINS)
    )

    if is_bot_actor:
        if not _is_app_bot_actor(user):
            commit_cache[cache_key] = None
            return None
        base = pr.get("base")
        if not isinstance(base, dict) or base.get("ref") != "main":
            commit_cache[cache_key] = None
            return None
        if not isinstance(head, dict):
            commit_cache[cache_key] = None
            return None
        head_repo = head.get("repo")
        if not isinstance(head_repo, dict) or head_repo.get("full_name") != api.repo:
            commit_cache[cache_key] = None
            return None
        if not isinstance(head_ref, str) or not head_ref.startswith(_BATCH_BRANCH_PREFIX):
            commit_cache[cache_key] = None
            return None
        bot_pr_num = pr.get("number")
        if isinstance(bot_pr_num, bool) or not isinstance(bot_pr_num, int) or bot_pr_num <= 0:
            commit_cache[cache_key] = None
            return None

        if head_ref.startswith(_SUBMIT_BATCH_BRANCH_PREFIX):
            submit_cache = lookup_memo["submit_batch_maps"]
            if commit_sha in submit_cache:
                folder_map = submit_cache[commit_sha]
            else:
                commit_msg = _read_commit_message(repo_root, commit_sha)
                if commit_msg is None or _has_design_b_attribution_trailers(commit_msg):
                    submit_cache[commit_sha] = None
                    commit_cache[cache_key] = None
                    return None
                parsed_submit = parse_submit_batch_attribution_trailers(commit_msg)
                if parsed_submit is None:
                    submit_cache[commit_sha] = None
                    commit_cache[cache_key] = None
                    return None
                batch_id, candidate_map = parsed_submit
                if head_ref != f"{_SUBMIT_BATCH_BRANCH_PREFIX}{batch_id}":
                    submit_cache[commit_sha] = None
                    commit_cache[cache_key] = None
                    return None
                if not _verify_bot_batch_pr_obj(api, bot_pr_num, commit_sha, head_ref, lookup_memo):
                    submit_cache[commit_sha] = None
                    commit_cache[cache_key] = None
                    return None
                touched_folders = _submit_batch_touched_paper_folders(repo_root, commit_sha)
                if touched_folders is None or touched_folders != set(candidate_map.keys()):
                    submit_cache[commit_sha] = None
                    commit_cache[cache_key] = None
                    return None
                submit_cache[commit_sha] = candidate_map
                folder_map = candidate_map
            if not folder_map or not added_folder:
                commit_cache[cache_key] = None
                return None
            resolved_uid = folder_map.get(added_folder)
            commit_cache[cache_key] = resolved_uid
            return resolved_uid

        commit_msg = _read_commit_message(repo_root, commit_sha)
        if commit_msg is None or _has_submit_batch_attribution_trailers(commit_msg):
            commit_cache[cache_key] = None
            return None
        parsed = _parse_batch_attribution_trailers(commit_msg)
        if parsed is None:
            commit_cache[cache_key] = None
            return None
        contributor_id, orig_pr = parsed
        if orig_pr == bot_pr_num:
            commit_cache[cache_key] = None
            return None
        if not _verify_bot_batch_pr_obj(api, bot_pr_num, commit_sha, head_ref, lookup_memo):
            commit_cache[cache_key] = None
            return None

        orig_pr_obj = _cached_get_pr_or_none(api, orig_pr, lookup_memo)
        if not isinstance(orig_pr_obj, dict):
            commit_cache[cache_key] = None
            return None
        if orig_pr_obj.get("number") not in (None, orig_pr):
            commit_cache[cache_key] = None
            return None
        orig_user = orig_pr_obj.get("user")
        if _is_known_bot_or_ghost_user(orig_user):
            commit_cache[cache_key] = None
            return None
        if orig_user.get("id") != contributor_id:
            commit_cache[cache_key] = None
            return None
        commit_cache[cache_key] = contributor_id
        return contributor_id

    head_repo = head.get("repo") if isinstance(head, dict) else None
    if (
        isinstance(head_repo, dict)
        and head_repo.get("full_name") == api.repo
        and isinstance(head_ref, str)
        and (head_ref.startswith(_BATCH_BRANCH_PREFIX) or head_ref == "trusted-verifications/update")
    ):
        commit_cache[cache_key] = None
        return None
    commit_msg = _read_commit_message(repo_root, commit_sha)
    if commit_msg is None or _has_batch_attribution_trailers(commit_msg):
        commit_cache[cache_key] = None
        return None
    commit_cache[cache_key] = uid
    return uid



def _is_approver(comment: dict[str, Any], owner: str, expected_contributor_id: int | None) -> bool:
    c_user = comment.get("user") or {}
    c_id = c_user.get("id")
    c_login = c_user.get("login")
    is_owner = (isinstance(c_login, str) and c_login == owner) or comment.get("author_association") == "OWNER"
    is_orig = expected_contributor_id is not None and not _is_ghost_user(c_user) and c_id == expected_contributor_id
    return bool(is_orig or is_owner)


def _check_data_provenance_matches_author(
    paper_id: Any,
    contributor: Any,
    contributor_id: Any,
    *,
    label: str,
    expected_pmcid: str,
    author_login: str,
    author_id: int,
) -> list[str]:
    problems: list[str] = []
    if paper_id != expected_pmcid:
        problems.append(f"{label} paper_id {paper_id!r} must equal {expected_pmcid!r}")
    if not isinstance(contributor, str) or contributor.lower() != author_login.lower():
        problems.append(
            f"{label} provenance.contributor {contributor!r} must equal pull request author {author_login!r}"
        )
    if isinstance(contributor_id, bool) or contributor_id != author_id:
        problems.append(
            f"{label} provenance.contributor_id {contributor_id!r} must equal pull request author id {author_id}"
        )
    return problems


def _self_reproduction_reason(
    author_login: str,
    author_id: int,
    data_owner_id: int | None,
    main_data_contributor: Any,
    main_data_contributor_id: Any,
) -> str | None:
    if data_owner_id is not None and author_id == data_owner_id:
        return f"self-reproduction refused: contributor id {author_id} matches data.yaml owner"
    if not isinstance(main_data_contributor_id, bool) and main_data_contributor_id is not None and author_id == main_data_contributor_id:
        return f"self-reproduction refused: contributor id {author_id} matches data.yaml provenance.contributor_id"
    if isinstance(main_data_contributor, str) and author_login.lower() == main_data_contributor.lower():
        return f"self-reproduction refused: contributor {author_login!r} matches data.yaml provenance.contributor"
    return None



def count_receipts_by_id(repo_root: Path, holder_id: int) -> int:
    """Count reproductions/*.yaml files added to main in the last day whose contributor_id is `holder_id`."""
    proc = _git(
        repo_root, "log", f"--since={DATA_RECEIPT_WINDOW_HOURS} hours ago", "--diff-filter=A", "--name-only",
        "--format=@%H", "--", "papers",
    )
    commit = ""
    receipts: list[tuple[str, str]] = []
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("@") and SHA_RE.fullmatch(line[1:]):
            commit = line[1:]
        elif commit and REPRO_PATH_RE.fullmatch(line):
            receipts.append((commit, line))
    if len(receipts) > MAX_RECEIPTS_SCANNED:
        raise GateError(f"{len(receipts)} receipts were added to main in {DATA_RECEIPT_WINDOW_HOURS} h; too many to count")
    count = 0
    for commit, rel in receipts:
        blob = _git(repo_root, "show", f"{commit}:{rel}").stdout.decode("utf-8")
        if extract_data_provenance_stdlib(blob)["contributor_id"] == holder_id:
            count += 1
    return count


def _receipt_cap_problem(repo_root: Path, holder_id: int, *, extra_count: int = 0) -> str | None:
    resolved = count_receipts_by_id(repo_root, holder_id) + max(0, int(extra_count))
    if resolved >= DATA_RECEIPT_CAP_PER_DAY:
        return (
            f"reproduction cap reached: contributor id {holder_id} already has {resolved} "
            f"receipts merged in the last {DATA_RECEIPT_WINDOW_HOURS} h"
        )
    return None


def check_batch_receipt_cap(
    repo_root: Path,
    holder_id: int,
    pmcids: Sequence[str],
    *,
    main_count: int | None = None,
) -> tuple[int, dict[str, str]]:
    """Enforce DATA_RECEIPT_CAP_PER_DAY across `merged_24h + batch` in sorted PMCID order."""
    resolved_count = count_receipts_by_id(repo_root, holder_id) if main_count is None else main_count
    remaining = max(0, DATA_RECEIPT_CAP_PER_DAY - resolved_count)
    ordered = sorted({str(p) for p in pmcids if p})
    failed: dict[str, str] = {}
    for idx, pmcid in enumerate(ordered[remaining:]):
        if resolved_count >= DATA_RECEIPT_CAP_PER_DAY:
            failed[pmcid] = (
                f"reproduction cap reached: contributor id {holder_id} already has {resolved_count} "
                f"receipts merged in the last {DATA_RECEIPT_WINDOW_HOURS} h"
            )
        else:
            failed[pmcid] = (
                f"reproduction cap reached: contributor id {holder_id} has {resolved_count} "
                f"receipts merged in the last {DATA_RECEIPT_WINDOW_HOURS} h and {remaining + idx} "
                f"earlier passing receipt(s) in this batch (cap {DATA_RECEIPT_CAP_PER_DAY})"
            )
    return resolved_count, failed


def _top_level_scalar(raw_text: str, key: str) -> str | None:
    """The first column-0 `key: value` scalar of a YAML file with quotes and a trailing comment removed."""
    pat = re.compile(rf"^{re.escape(key)}:[ \t]*(.*)$")
    for line in raw_text.split("\n"):
        if len(line) > MAX_PAPER_YAML_LINE_CHARS:
            continue
        m = pat.match(line)
        if not m:
            continue
        rest = m.group(1).split("#", 1)[0].strip(" \t")
        if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ("'", '"'):
            rest = rest[1:-1].strip(" \t")
        if "'" in rest or '"' in rest:
            return None
        return rest or None
    return None


def _extract_reader_identity_stdlib(raw_text: str, *, skip_block: str) -> dict[str, Any]:
    """paper_id, provenance.reviewer, provenance.reviewer_id, claims_sha256 and claims_content_sha256, stdlib only."""
    ident = extract_data_provenance_stdlib(raw_text, name_key="reviewer", id_key="reviewer_id", skip_blocks=(skip_block,))
    return {
        "paper_id": ident["paper_id"],
        "reviewer": ident["contributor"],
        "reviewer_id": ident["contributor_id"],
        "claims_sha256": _top_level_scalar(raw_text, "claims_sha256"),
        "claims_content_sha256": _top_level_scalar(raw_text, "claims_content_sha256"),
    }


def extract_review_identity_stdlib(raw_text: str) -> dict[str, Any]:
    """paper_id, provenance.reviewer, provenance.reviewer_id, claims_sha256 and claims_content_sha256 of a review file, stdlib only."""
    return _extract_reader_identity_stdlib(raw_text, skip_block="verdicts")


def extract_confirmation_identity_stdlib(raw_text: str) -> dict[str, Any]:
    """paper_id, provenance.reviewer, provenance.reviewer_id, claims_sha256 and claims_content_sha256 of a confirmation file, stdlib only."""
    return _extract_reader_identity_stdlib(raw_text, skip_block="confirmations")


def extract_blind_pass_identity_stdlib(raw_text: str) -> dict[str, Any]:
    """paper_id, provenance.blind_author, provenance.blind_author_id, claims_sha256 and claims_content_sha256 of a blind pass file, stdlib only."""
    ident = extract_data_provenance_stdlib(raw_text, name_key="blind_author", id_key="blind_author_id", skip_blocks=("claims",))
    return {
        "paper_id": ident["paper_id"],
        "blind_author": ident["contributor"],
        "blind_author_id": ident["contributor_id"],
        "claims_sha256": _top_level_scalar(raw_text, "claims_sha256"),
        "claims_content_sha256": _top_level_scalar(raw_text, "claims_content_sha256"),
    }


def _blind_pass_identity_problems(
    raw_text: str,
    *,
    label: str,
    pmcid: str,
    author_login: str,
    author_id: int,
    claims_raw: bytes,
) -> list[str]:
    """Check a blind pass file's identity fields against the pull request event."""
    try:
        ident = extract_blind_pass_identity_stdlib(raw_text)
    except GateError as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    problems: list[str] = []
    if ident["paper_id"] != pmcid:
        problems.append(f"{label} paper_id {ident['paper_id']!r} must equal {pmcid!r}")
    blind_author = ident["blind_author"]
    if not isinstance(blind_author, str) or blind_author.lower() != author_login.lower():
        problems.append(f"{label} provenance.blind_author {blind_author!r} must equal pull request author {author_login!r}")
    if ident["blind_author_id"] != author_id:
        problems.append(
            f"{label} provenance.blind_author_id {ident['blind_author_id']!r} must equal pull request author id {author_id}"
        )
    if not (isinstance(ident["claims_sha256"], str) and _HEX64_RE.match(ident["claims_sha256"])):
        problems.append(f"{label} claims_sha256 must be 64 lowercase hex characters")
    try:
        content = _main_content_sha(claims_raw)
    except GateError as exc:
        problems.append(f"{label} cannot check claims_content_sha256: {exc}")
    else:
        if ident["claims_content_sha256"] != content:
            problems.append(
                f"{label} claims_content_sha256 does not match the content of the claims.yaml on main; run a4b blind-pass again"
            )
    return problems


def _blind_pass_main_side(
    api: GitHubAPI, repo_root: Path, cls: FileClassification, author_login: str, author_id: int,
) -> tuple[str, list[str], int | None]:
    """Main-side checks for blind passes: no self-audit, slots, and one per account."""
    folder_dir = repo_root / cls.folder
    paper_text = (folder_dir / "paper.yaml").read_text(encoding="utf-8", errors="replace")
    fails: list[str] = []
    flags: list[str] = []

    contributor = extract_paper_ids_regex(paper_text).get("contributor")
    if not contributor:
        fails.append(f"{cls.folder}/paper.yaml names no provenance.contributor")
    elif contributor.lower() == author_login.lower():
        fails.append(f"self-audit refused: {author_login!r} is the paper's contributor")

    owner_id = lookup_original_contributor_id(api, repo_root, cls.folder)
    if owner_id is None:
        flags.append("the account that added this paper could not be identified, so self-audit cannot be ruled out; owner review")
    elif owner_id == author_id:
        fails.append(f"self-audit refused: contributor id {author_id} added this paper")

    data_path = folder_dir / "data.yaml"
    if data_path.is_symlink() or (data_path.exists() and not data_path.is_file()):
        fails.append(f"{cls.folder}/data.yaml must be a regular file")
    elif data_path.exists():
        try:
            d_prov = extract_data_provenance_stdlib(data_path.read_text(encoding="utf-8"))
        except (GateError, UnicodeDecodeError) as exc:
            fails.append(f"main {cls.folder}/data.yaml cannot be read: {exc}")
        else:
            if d_prov["contributor_id"] == author_id:
                fails.append(f"self-audit refused: contributor id {author_id} matches data.yaml provenance.contributor_id")
            if isinstance(d_prov["contributor"], str) and d_prov["contributor"].lower() == author_login.lower():
                fails.append(f"self-audit refused: {author_login!r} matches data.yaml provenance.contributor")

    for subdir, noun, extractor in (
        ("reviews", "review", extract_review_identity_stdlib),
        ("confirmations", "confirmation", extract_confirmation_identity_stdlib),
    ):
        sub_dir = folder_dir / subdir
        if sub_dir.is_symlink() or (sub_dir.exists() and not sub_dir.is_dir()):
            fails.append(f"{subdir} on main must be a regular directory")
        elif sub_dir.is_dir():
            for path in sorted(sub_dir.iterdir()):
                if not path.name.endswith(".yaml"):
                    continue
                rel = f"{subdir}/{path.name}"
                if path.stem.lower() == author_login.lower():
                    fails.append(f"blind pass refused: {author_login!r} already filed {noun} {rel}")
                    continue
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    ident = extractor(path.read_text(encoding="utf-8"))
                except (GateError, UnicodeDecodeError):
                    ident = None
                if ident is not None and (
                    ident.get("reviewer_id") == author_id
                    or (isinstance(ident.get("reviewer"), str) and ident["reviewer"].lower() == author_login.lower())
                ):
                    fails.append(f"blind pass refused: account already filed {noun} {rel}")
                    continue
                adder_id = lookup_original_contributor_id(api, repo_root, f"{cls.folder}/{rel}")
                if adder_id == author_id:
                    fails.append(f"blind pass refused: contributor id {author_id} already filed {noun} {rel}")

    bp_dir = folder_dir / "blind_passes"
    if bp_dir.is_symlink() or (bp_dir.exists() and not bp_dir.is_dir()):
        fails.append("blind_passes on main must be a regular directory")
    elif bp_dir.is_dir():
        existing = sorted(p for p in bp_dir.iterdir() if p.name.endswith(".yaml"))
        if len(existing) >= BLIND_PASS_MAX_FILES:
            fails.append(f"{cls.folder}/blind_passes already has {len(existing)} blind pass files; no paper takes more than {BLIND_PASS_MAX_FILES}")
        fresh = _fresh_blind_pass_count(folder_dir)
        if fresh >= BLIND_PASS_SLOTS:
            fails.append(f"{cls.folder}/blind_passes already has {fresh} blind passes of the current claims; all {BLIND_PASS_SLOTS} blind pass slots are taken")
        for path in existing:
            rel = f"blind_passes/{path.name}"
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BLIND_PASS_YAML_BYTES:
                fails.append(f"main {cls.folder}/{rel} must be a regular file of at most {MAX_BLIND_PASS_YAML_BYTES} bytes")
                continue
            try:
                ident = extract_blind_pass_identity_stdlib(path.read_text(encoding="utf-8"))
            except (GateError, UnicodeDecodeError) as exc:
                fails.append(f"main {cls.folder}/{rel} cannot be read: {exc}")
                continue
            if ident["blind_author_id"] == author_id or (
                isinstance(ident["blind_author"], str) and ident["blind_author"].lower() == author_login.lower()
            ):
                fails.append(f"one blind pass per account: {rel} was already added by this account")
                continue
            adder_id = lookup_original_contributor_id(api, repo_root, f"{cls.folder}/{rel}")
            if adder_id == author_id:
                fails.append(f"one blind pass per account: {rel} was already added by contributor id {author_id}")
            elif adder_id is None:
                flags.append(f"the account that added {rel} could not be identified; owner review")

    if fails:
        return "fail", fails, owner_id
    if flags:
        return "flag", flags, owner_id
    return "ok", [], owner_id


def _reader_identity_problems(
    raw_text: str,
    *,
    label: str,
    pmcid: str,
    author_login: str,
    author_id: int,
    claims_raw: bytes,
    skip_block: str,
    stale_hint: str,
) -> list[str]:
    """Check a review/confirmation file's identity fields against the pull request event, never the other way round."""
    try:
        ident = _extract_reader_identity_stdlib(raw_text, skip_block=skip_block)
    except GateError as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    problems: list[str] = []
    if ident["paper_id"] != pmcid:
        problems.append(f"{label} paper_id {ident['paper_id']!r} must equal {pmcid!r}")
    reviewer = ident["reviewer"]
    if not isinstance(reviewer, str) or reviewer.lower() != author_login.lower():
        problems.append(f"{label} provenance.reviewer {reviewer!r} must equal pull request author {author_login!r}")
    if ident["reviewer_id"] != author_id:
        problems.append(
            f"{label} provenance.reviewer_id {ident['reviewer_id']!r} must equal pull request author id {author_id}"
        )
    if not (isinstance(ident["claims_sha256"], str) and _HEX64_RE.match(ident["claims_sha256"])):
        problems.append(f"{label} claims_sha256 must be 64 lowercase hex characters")
    try:
        content = _main_content_sha(claims_raw)
    except GateError as exc:
        problems.append(f"{label} cannot check claims_content_sha256: {exc}")
    else:
        if ident["claims_content_sha256"] != content:
            problems.append(
                f"{label} claims_content_sha256 does not match the content of the claims.yaml on main; {stale_hint}"
            )
    return problems


def _review_identity_problems(
    raw_text: str, *, label: str, pmcid: str, author_login: str, author_id: int, claims_raw: bytes,
    experiments_raw: bytes | None = None,
) -> list[str]:
    problems = _reader_identity_problems(
        raw_text,
        label=label,
        pmcid=pmcid,
        author_login=author_login,
        author_id=author_id,
        claims_raw=claims_raw,
        skip_block="verdicts",
        stale_hint="run a4b review-template again and redo the review",
    )
    has_exp_line = any(ln.startswith("experiments_sha256:") for ln in raw_text.split("\n"))
    if has_exp_line or experiments_raw is not None:
        got = _top_level_scalar(raw_text, "experiments_sha256")
        if not (isinstance(got, str) and _HEX64_RE.match(got)):
            problems.append(
                f"{label} experiments_sha256 must be 64 lowercase hex characters; "
                "run a4b review-template again and redo the review"
            )
        elif experiments_raw is None:
            problems.append(f"{label} experiments_sha256 is set, but experiments.yaml is missing on main")
        elif got != hashlib.sha256(experiments_raw).hexdigest():
            problems.append(
                f"{label} experiments_sha256 does not match the experiments.yaml on main; "
                "run a4b review-template again and redo the review"
            )
    return problems


def _confirmation_identity_problems(
    raw_text: str, *, label: str, pmcid: str, author_login: str, author_id: int, claims_raw: bytes,
) -> list[str]:
    return _reader_identity_problems(
        raw_text,
        label=label,
        pmcid=pmcid,
        author_login=author_login,
        author_id=author_id,
        claims_raw=claims_raw,
        skip_block="confirmations",
        stale_hint="run a4b confirm-template again and redo the confirmation",
    )



def _confirmation_main_side(
    api: GitHubAPI, repo_root: Path, cls: FileClassification, author_login: str, author_id: int,
) -> tuple[str, list[str], int | None]:
    """Main-side checks for confirmations: access_status, no self-confirmation, slots, and one per account."""
    folder_dir = repo_root / cls.folder
    paper_text = (folder_dir / "paper.yaml").read_text(encoding="utf-8", errors="replace")
    fails: list[str] = []
    flags: list[str] = []

    access = _top_level_scalar(paper_text, "access_status")
    if access not in ("free_to_read_no_reuse", "closed_access"):
        flags.append(
            f"access_status is {access!r}; confirmations are for paywalled or non-reuse papers; owner review"
        )

    contributor = extract_paper_ids_regex(paper_text).get("contributor")
    if not contributor:
        fails.append(f"{cls.folder}/paper.yaml names no provenance.contributor")
    elif contributor.lower() == author_login.lower():
        fails.append(f"self-confirmation refused: {author_login!r} is the paper's contributor")

    owner_id = lookup_original_contributor_id(api, repo_root, cls.folder)
    if owner_id is None:
        flags.append("the account that added this paper could not be identified, so self-confirmation cannot be ruled out; owner review")
    elif owner_id == author_id:
        fails.append(f"self-confirmation refused: contributor id {author_id} added this paper")

    data_path = folder_dir / "data.yaml"
    if data_path.is_symlink() or (data_path.exists() and not data_path.is_file()):
        fails.append(f"{cls.folder}/data.yaml must be a regular file")
    elif data_path.exists():
        try:
            d_prov = extract_data_provenance_stdlib(data_path.read_text(encoding="utf-8"))
        except (GateError, UnicodeDecodeError) as exc:
            fails.append(f"main {cls.folder}/data.yaml cannot be read: {exc}")
        else:
            if d_prov["contributor_id"] == author_id:
                fails.append(f"self-confirmation refused: contributor id {author_id} matches data.yaml provenance.contributor_id")
            if isinstance(d_prov["contributor"], str) and d_prov["contributor"].lower() == author_login.lower():
                fails.append(f"self-confirmation refused: {author_login!r} matches data.yaml provenance.contributor")

    conf_dir = folder_dir / "confirmations"
    if conf_dir.is_symlink() or (conf_dir.exists() and not conf_dir.is_dir()):
        fails.append("confirmations on main must be a regular directory")
    elif conf_dir.is_dir():
        existing = sorted(p for p in conf_dir.iterdir() if p.name.endswith(".yaml"))
        if len(existing) >= CONFIRMATION_MAX_FILES:
            fails.append(f"{cls.folder}/confirmations already has {len(existing)} confirmation files; no paper takes more than {CONFIRMATION_MAX_FILES}")
        fresh = _fresh_confirmation_count(folder_dir)
        if fresh >= CONFIRMATION_SLOTS:
            fails.append(f"{cls.folder}/confirmations already has {fresh} confirmations of the current claims; all {CONFIRMATION_SLOTS} confirmation slots are taken")
        for path in existing:
            rel = f"confirmations/{path.name}"
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_CONFIRMATION_YAML_BYTES:
                fails.append(f"main {cls.folder}/{rel} must be a regular file of at most {MAX_CONFIRMATION_YAML_BYTES} bytes")
                continue
            try:
                ident = extract_confirmation_identity_stdlib(path.read_text(encoding="utf-8"))
            except (GateError, UnicodeDecodeError) as exc:
                fails.append(f"main {cls.folder}/{rel} cannot be read: {exc}")
                continue
            if ident["reviewer_id"] == author_id or (
                isinstance(ident["reviewer"], str) and ident["reviewer"].lower() == author_login.lower()
            ):
                fails.append(f"one confirmation per account: {rel} was already added by this account")
                continue
            adder_id = lookup_original_contributor_id(api, repo_root, f"{cls.folder}/{rel}")
            if adder_id == author_id:
                fails.append(f"one confirmation per account: {rel} was already added by contributor id {author_id}")
            elif adder_id is None:
                flags.append(f"the account that added {rel} could not be identified; owner review")

    if fails:
        return "fail", fails, owner_id
    if flags:
        return "flag", flags, owner_id
    return "ok", [], owner_id


_SSA_DATASET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def _audit_filename_parts(rel_or_name: str) -> tuple[str, str | None]:
    """Split `<login>.yaml` or `<login>.<dataset_id>.yaml` into `(login_lower, dataset_id_or_None)`."""
    stem = Path(rel_or_name).stem
    if "." in stem:
        login_part, ds_part = stem.split(".", 1)
        return login_part, ds_part
    return stem, None


def extract_sample_sheet_audit_identity_stdlib(raw_text: str) -> dict[str, Any]:
    """Stdlib-only extractor for paper_id, dataset_id, samples_sha256, verdict, provenance.{contributor,contributor_id}."""
    base = extract_data_provenance_stdlib(raw_text, skip_blocks=("checks",))
    dataset_id: str | None = None
    samples_sha256: str | None = None
    verdict: str | None = None
    seen_dataset_id = False
    seen_samples_sha = False
    seen_verdict = False
    in_skipped_block = False
    block_scalar_indent: int | None = None

    for lineno, line in enumerate(raw_text.split("\n"), 1):
        raw_stripped = line.lstrip(" ")
        stripped = raw_stripped.rstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(raw_stripped)
        if in_skipped_block:
            if indent > 0 or stripped == "-" or stripped.startswith("- "):
                continue
            in_skipped_block = False
        if block_scalar_indent is not None:
            if indent > block_scalar_indent:
                continue
            block_scalar_indent = None
        if stripped == "---" or stripped.startswith("--- ") or stripped == "..." or stripped.startswith("... "):
            continue
        check_target = stripped
        had_seq_dash = False
        while check_target == "-" or check_target.startswith("- "):
            had_seq_dash = True
            check_target = check_target[1:].lstrip(" ")
        if check_target:
            kv = _split_mapping_line_stdlib(check_target, lineno=lineno)
            if kv is not None:
                val_clean = _strip_yaml_comment_stdlib(kv[1].lstrip(" ")).strip(" ")
                if val_clean and val_clean[0] in ("|", ">"):
                    block_scalar_indent = indent
            elif had_seq_dash:
                seq_clean = _strip_yaml_comment_stdlib(check_target).strip(" ")
                if seq_clean and seq_clean[0] in ("|", ">"):
                    block_scalar_indent = indent
        if indent != 0 or stripped.startswith("- ") or stripped == "-":
            continue
        kv0 = _split_mapping_line_stdlib(stripped, lineno=lineno)
        if kv0 is None:
            continue
        key = _unquote_yaml_key_stdlib(kv0[0])
        rest = kv0[1]
        if key == "checks":
            in_skipped_block = True
        elif key == "dataset_id":
            if seen_dataset_id:
                raise GateError("duplicate top-level dataset_id")
            seen_dataset_id = True
            dataset_id = _parse_yaml_scalar_stdlib(rest, field_name="dataset_id")
        elif key == "samples_sha256":
            if seen_samples_sha:
                raise GateError("duplicate top-level samples_sha256")
            seen_samples_sha = True
            samples_sha256 = _parse_yaml_scalar_stdlib(rest, field_name="samples_sha256")
        elif key == "verdict":
            if seen_verdict:
                raise GateError("duplicate top-level verdict")
            seen_verdict = True
            verdict = _parse_yaml_scalar_stdlib(rest, field_name="verdict")

    return {
        "paper_id": base["paper_id"],
        "dataset_id": dataset_id,
        "samples_sha256": samples_sha256,
        "verdict": verdict,
        "contributor": base["contributor"],
        "contributor_id": base["contributor_id"],
    }


def _scan_yaml_line_quote_aware(line: str, quote_state: str | None) -> tuple[str, str | None]:
    """Strip quote-aware `# ...` comments and track multi-line `'...'` / `"..."` scalar state."""
    out: list[str] = []
    n = len(line)
    i = 0
    quote = quote_state
    if quote is not None:
        while i < n:
            ch = line[i]
            if quote == '"':
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    quote = None
                    i += 1
                    break
            else:
                if ch == "'" and i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                if ch == "'":
                    quote = None
                    i += 1
                    break
            i += 1
        if quote is not None:
            return "", quote
    while i < n:
        ch = line[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                out.append(line[i : i + 2])
                i += 2
                continue
            if quote == "'" and ch == "'" and i + 1 < n and line[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            if ch == quote:
                quote = None
            out.append(ch)
        else:
            if ch in ("'", '"'):
                quote = ch
                out.append(ch)
            elif ch == "#" and (i == 0 or line[i - 1] in (" ", "\t")):
                break
            else:
                out.append(ch)
        i += 1
    return "".join(out), quote


def _strip_line_comment_quote_aware(line: str) -> str:
    """Remove trailing `# ...` comment outside single/double quotes."""
    clean, _ = _scan_yaml_line_quote_aware(line, None)
    return clean


def _flow_brace_delta(text: str) -> int:
    """Return net `{` minus `}` count outside single/double quotes."""
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            end = _scan_quoted_end_stdlib(text, i)
            i = (end + 1) if end >= 0 else n
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    return depth


def _extract_flow_mappings_stdlib(text: str) -> list[dict[str, str]]:
    """Extract scalar key/value string pairs from inline flow mappings `{...}`."""
    out: list[dict[str, str]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            end = _scan_quoted_end_stdlib(text, i)
            i = (end + 1) if end >= 0 else n
            continue
        if text[i : i + 1] == "{":
            j = i + 1
            obj: dict[str, str] = {}
            while j < n and text[j] != "}":
                while j < n and text[j] in " \t,":
                    j += 1
                if j >= n or text[j] == "}":
                    break
                if text[j] in ("'", '"'):
                    kend = _scan_quoted_end_stdlib(text, j)
                    if kend < 0:
                        break
                    k_str = _unquote_yaml_key_stdlib(text[j : kend + 1])
                    j = kend + 1
                else:
                    kstart = j
                    while j < n and text[j] not in ":,}\t ":
                        j += 1
                    k_str = text[kstart:j].strip()
                while j < n and text[j] in " \t":
                    j += 1
                if j >= n or text[j] != ":":
                    while j < n and text[j] not in ",}":
                        j += 1
                    continue
                j += 1
                while j < n and text[j] in " \t":
                    j += 1
                if j >= n:
                    break
                if text[j] in ("'", '"'):
                    vend = _scan_quoted_end_stdlib(text, j)
                    if vend < 0:
                        break
                    v_raw = text[j : vend + 1]
                    j = vend + 1
                elif text[j] in ("{", "["):
                    depth = 0
                    while j < n:
                        if text[j] in ("'", '"'):
                            qend = _scan_quoted_end_stdlib(text, j)
                            j = (qend + 1) if qend >= 0 else n
                            continue
                        if text[j] in ("{", "["):
                            depth += 1
                        elif text[j] in ("}", "]"):
                            depth -= 1
                            if depth == 0:
                                j += 1
                                break
                        j += 1
                    v_raw = ""
                else:
                    vstart = j
                    while j < n and text[j] not in ",}":
                        j += 1
                    v_raw = text[vstart:j].strip()
                if k_str and v_raw:
                    try:
                        val = _parse_yaml_scalar_stdlib(v_raw, field_name=k_str)
                    except GateError:
                        val = None
                    if val is not None:
                        obj[k_str] = val
            if obj:
                out.append(obj)
            i = j + 1
            continue
        i += 1
    return out


def _extract_flow_dataset_ids(text: str) -> list[str]:
    """Extract `dataset_id` scalar values from inline flow mappings `{...}`."""
    return [obj["dataset_id"] for obj in _extract_flow_mappings_stdlib(text) if "dataset_id" in obj]


def _is_block_scalar_header(rhs: str) -> bool:
    rhs_s = rhs.strip()
    return bool(rhs_s and rhs_s[0] in ("|", ">") and re.fullmatch(r"[|>][+-]?\d*[+-]?", rhs_s))


def extract_experiment_dataset_ids_stdlib(raw_text: str) -> set[str]:
    """Stdlib-only extractor of `experiments[].datasets[].dataset_id` from a main `experiments.yaml`."""
    ids: set[str] = set()
    in_experiments = False
    datasets_col: int | None = None
    block_scalar_indent: int | None = None
    quote_state: str | None = None
    flow_buf: str | None = None

    for line in raw_text.splitlines():
        if "\r" in line:
            line = line.rstrip("\r")
        was_quoted = quote_state is not None
        prev_quote = quote_state
        clean_line, quote_state = _scan_yaml_line_quote_aware(line, quote_state)
        if was_quoted:
            if quote_state is None and flow_buf is not None and prev_quote is not None:
                flow_buf += f"{prev_quote}{clean_line}"
                if _flow_brace_delta(flow_buf) <= 0:
                    for ds_id in _extract_flow_dataset_ids(flow_buf):
                        if _SSA_DATASET_ID_RE.fullmatch(ds_id):
                            ids.add(ds_id)
                    flow_buf = None
            continue

        raw_stripped = clean_line.lstrip(" ")
        stripped = raw_stripped.rstrip(" ")
        if not stripped:
            continue
        indent = len(clean_line) - len(raw_stripped)
        if block_scalar_indent is not None:
            if indent > block_scalar_indent:
                continue
            block_scalar_indent = None

        if flow_buf is not None:
            flow_buf += " " + stripped
            if quote_state is None and _flow_brace_delta(flow_buf) <= 0:
                for ds_id in _extract_flow_dataset_ids(flow_buf):
                    if _SSA_DATASET_ID_RE.fullmatch(ds_id):
                        ids.add(ds_id)
                flow_buf = None
            continue

        if indent == 0 and not stripped.startswith("-"):
            datasets_col = None
            flow_buf = None
            if stripped[0] in ("'", '"') and quote_state is not None:
                in_experiments = False
                continue
            try:
                kv0 = _split_mapping_line_stdlib(stripped, lineno=0)
            except GateError:
                in_experiments = False
                continue
            if kv0 is not None:
                try:
                    k0 = _unquote_yaml_key_stdlib(kv0[0])
                except GateError:
                    in_experiments = False
                    continue
                if k0 == "experiments":
                    in_experiments = True
                else:
                    in_experiments = False
            continue
        if not in_experiments:
            continue

        target = stripped
        had_dash = False
        while target == "-" or target.startswith("- "):
            had_dash = True
            target = target[1:].lstrip(" ")
        if not target:
            if datasets_col is not None and indent < datasets_col:
                datasets_col = None
            continue
        target_col = len(clean_line.rstrip(" ")) - len(target)

        if datasets_col is not None and (indent < datasets_col or (indent == datasets_col and not had_dash)):
            datasets_col = None

        if quote_state is not None:
            # Multi-line quoted scalar starts on this line: skip block-scalar checks and buffer flow if opened.
            if datasets_col is not None and target.startswith("{"):
                flow_buf = target
            continue

        if had_dash and _is_block_scalar_header(target):
            block_scalar_indent = indent
            continue

        if datasets_col is not None and target.startswith("{"):
            if _flow_brace_delta(target) > 0:
                flow_buf = target
            else:
                for ds_id in _extract_flow_dataset_ids(target):
                    if _SSA_DATASET_ID_RE.fullmatch(ds_id):
                        ids.add(ds_id)
            continue

        try:
            kv = _split_mapping_line_stdlib(target, lineno=0)
        except GateError:
            kv = None
        if kv is not None:
            try:
                key = _unquote_yaml_key_stdlib(kv[0])
            except GateError:
                continue
            rhs = kv[1]
            if _is_block_scalar_header(rhs):
                block_scalar_indent = indent
                continue
            if key == "datasets":
                datasets_col = target_col
                rhs_s = rhs.lstrip(" ")
                if rhs_s.startswith("[") and "{" in rhs_s:
                    for ds_id in _extract_flow_dataset_ids(rhs_s):
                        if _SSA_DATASET_ID_RE.fullmatch(ds_id):
                            ids.add(ds_id)
                continue
            if datasets_col is not None and key == "dataset_id":
                try:
                    val = _parse_yaml_scalar_stdlib(rhs, field_name="dataset_id")
                except GateError:
                    val = None
                if val and _SSA_DATASET_ID_RE.fullmatch(val):
                    ids.add(val)
    return ids


def _is_safe_dataset_rel_name(name: str) -> bool:
    """Validate that `name` is a plain relative POSIX path without traversal, drive prefixes, or NUL bytes."""
    if not name or "\x00" in name or "://" in name:
        return False
    if name.startswith(("/", "\\")) or "\\" in name or name.endswith("/"):
        return False
    parts = name.split("/")
    if len(parts[0]) >= 2 and parts[0][1] == ":":
        return False
    return all(part not in ("", ".", "..") for part in parts)


def _extract_manifest_contributor_sheets_stdlib(raw_text: str) -> tuple[list[str], list[str]]:
    """Stdlib-only extractor for `contributor_sample_sheet` `local_name` paths in `manifest.yaml`."""
    sheets: list[str] = []
    errors: list[str] = []
    in_sources = False
    sources_col: int | None = None
    item_col: int | None = None
    cur_item: dict[str, str] = {}
    block_scalar_indent: int | None = None
    quote_state: str | None = None

    def flush_item() -> None:
        if not cur_item:
            return
        if cur_item.get("kind") == "contributor_sample_sheet":
            lname = cur_item.get("local_name")
            if not isinstance(lname, str) or not _is_safe_dataset_rel_name(lname):
                errors.append(f"manifest.yaml contributor_sample_sheet has invalid local_name {lname!r}")
            elif lname not in sheets:
                sheets.append(lname)
        cur_item.clear()

    for line in raw_text.splitlines():
        if "\r" in line:
            line = line.rstrip("\r")
        was_quoted = quote_state is not None
        clean_line, quote_state = _scan_yaml_line_quote_aware(line, quote_state)
        if was_quoted:
            continue
        raw_stripped = clean_line.lstrip(" ")
        stripped = raw_stripped.rstrip(" ")
        if not stripped:
            continue
        indent = len(clean_line) - len(raw_stripped)
        if block_scalar_indent is not None:
            if indent > block_scalar_indent:
                continue
            block_scalar_indent = None

        if indent == 0 and not stripped.startswith("-"):
            flush_item()
            sources_col = None
            item_col = None
            if stripped[0] in ("'", '"') and quote_state is not None:
                in_sources = False
                continue
            try:
                kv0 = _split_mapping_line_stdlib(stripped, lineno=0)
            except GateError:
                in_sources = False
                continue
            if kv0 is not None:
                try:
                    k0 = _unquote_yaml_key_stdlib(kv0[0])
                except GateError:
                    in_sources = False
                    continue
                in_sources = (k0 == "sources")
                if in_sources:
                    sources_col = 0
                    rhs0 = kv0[1].lstrip(" ")
                    if rhs0.startswith("[") and "{" in rhs0:
                        for obj in _extract_flow_mappings_stdlib(rhs0):
                            if obj.get("kind") == "contributor_sample_sheet":
                                lname = obj.get("local_name")
                                if not isinstance(lname, str) or not _is_safe_dataset_rel_name(lname):
                                    errors.append(f"manifest.yaml contributor_sample_sheet has invalid local_name {lname!r}")
                                elif lname not in sheets:
                                    sheets.append(lname)
            continue
        if not in_sources:
            continue

        target = stripped
        had_dash = False
        while target == "-" or target.startswith("- "):
            had_dash = True
            target = target[1:].lstrip(" ")
        if sources_col is not None and (indent < sources_col or (indent == sources_col and not had_dash)):
            flush_item()
            in_sources = False
            continue
        if had_dash and (item_col is None or indent <= item_col):
            flush_item()
            item_col = indent
        if not target or quote_state is not None:
            continue
        if had_dash and _is_block_scalar_header(target):
            block_scalar_indent = indent
            continue
        if target.startswith("{"):
            for obj in _extract_flow_mappings_stdlib(target):
                if obj.get("kind") == "contributor_sample_sheet":
                    lname = obj.get("local_name")
                    if not isinstance(lname, str) or not _is_safe_dataset_rel_name(lname):
                        errors.append(f"manifest.yaml contributor_sample_sheet has invalid local_name {lname!r}")
                    elif lname not in sheets:
                        sheets.append(lname)
            continue
        try:
            kv = _split_mapping_line_stdlib(target, lineno=0)
        except GateError:
            kv = None
        if kv is not None:
            try:
                key = _unquote_yaml_key_stdlib(kv[0])
            except GateError:
                continue
            rhs = kv[1]
            if _is_block_scalar_header(rhs):
                block_scalar_indent = indent
                continue
            if key in ("kind", "local_name"):
                try:
                    val = _parse_yaml_scalar_stdlib(rhs, field_name=key)
                except GateError:
                    val = None
                if val is not None:
                    cur_item[key] = val

    flush_item()
    return sheets, errors


def _read_main_samples_sha256(repo_root: Path, dataset_id: str) -> tuple[str | None, str | None]:
    """Read `repo_root/datasets/<dataset_id>/samples.tsv` safely without following symlinks and return `(sha256, error)`."""
    if not _SSA_DATASET_ID_RE.fullmatch(dataset_id):
        return None, f"invalid dataset_id {dataset_id!r}"
    ds_root = repo_root / "datasets"
    ds_dir = ds_root / dataset_id
    if ds_root.is_symlink() or ds_dir.is_symlink():
        return None, f"datasets/{dataset_id} must not be a symbolic link"
    if not ds_dir.is_dir():
        return None, f"dataset {dataset_id}/samples.tsv is not on main; owner review"
    samples_path = ds_dir / "samples.tsv"
    if samples_path.is_symlink():
        return None, f"datasets/{dataset_id}/samples.tsv must not be a symbolic link"
    try:
        st = os.lstat(samples_path)
    except FileNotFoundError:
        return None, f"datasets/{dataset_id}/samples.tsv is not on main; owner review"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, f"datasets/{dataset_id}/samples.tsv must be a regular file"
    if st.st_size > MAX_SAMPLE_SHEET_BYTES:
        return None, f"datasets/{dataset_id}/samples.tsv exceeds {MAX_SAMPLE_SHEET_BYTES} bytes"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(samples_path, flags)
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(MAX_SAMPLE_SHEET_BYTES + 1)
    except OSError as exc:
        return None, f"datasets/{dataset_id}/samples.tsv cannot be read: {exc}"
    if len(raw) > MAX_SAMPLE_SHEET_BYTES:
        return None, f"datasets/{dataset_id}/samples.tsv exceeds {MAX_SAMPLE_SHEET_BYTES} bytes"
    return hashlib.sha256(raw).hexdigest(), None


def _main_audit_is_stale(repo_root: Path, ssa_path: Path) -> tuple[bool, str]:
    """Return `(True, '')` when an existing audit on `main` is stale against current `main` `samples.tsv`."""
    try:
        st = os.lstat(ssa_path)
    except OSError as exc:
        return False, f"main sample-sheet audit {ssa_path.name} cannot be read: {exc}"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SAMPLE_SHEET_AUDIT_YAML_BYTES:
        return False, f"main sample-sheet audit {ssa_path.name} must be a regular file of at most {MAX_SAMPLE_SHEET_AUDIT_YAML_BYTES} bytes"
    try:
        ident = extract_sample_sheet_audit_identity_stdlib(ssa_path.read_text(encoding="utf-8"))
    except (GateError, UnicodeDecodeError, OSError) as exc:
        return False, f"main sample-sheet audit {ssa_path.name} cannot be read: {exc}"
    ds_id = ident.get("dataset_id")
    old_sha = ident.get("samples_sha256")
    if not isinstance(ds_id, str) or not isinstance(old_sha, str) or not _HEX64_RE.fullmatch(old_sha):
        return False, f"main sample-sheet audit {ssa_path.name} is missing dataset_id or samples_sha256; owner review"
    current_sha, err = _read_main_samples_sha256(repo_root, ds_id)
    if current_sha is None:
        return False, err or f"datasets/{ds_id}/samples.tsv is not on main; owner review"
    if current_sha == old_sha:
        return (
            False,
            f"sample-sheet audit {ssa_path.name} is not stale (matches current datasets/{ds_id}/samples.tsv); "
            "modifying a current audit needs owner review",
        )
    return True, ""


def _check_dataset_file_contributors(
    api: GitHubAPI,
    repo_root: Path,
    rel_path: str,
    author_login: str,
    author_id: int,
    fails: list[str],
    flags: list[str],
) -> None:
    contributors, unattributed = _lookup_file_contributors(api, repo_root, rel_path)
    for uid, login in contributors:
        if uid == author_id:
            fails.append(f"self-audit refused: contributor id {author_id} authored or modified {rel_path}")
        if login.lower() == author_login.lower():
            fails.append(f"self-audit refused: {author_login!r} authored or modified {rel_path}")
    if unattributed or not contributors:
        flags.append(
            f"the account that added or modified {rel_path} could not be identified, so self-audit cannot be ruled out; owner review"
        )


def _sample_sheet_audit_dataset_main_side(
    api: GitHubAPI,
    repo_root: Path,
    folder: str,
    dataset_id: str,
    author_login: str,
    author_id: int,
) -> tuple[list[str], list[str]]:
    """Verify `dataset_id` is in `main` `experiments.yaml` and PR author did not add or modify dataset sheet/manifest."""
    fails: list[str] = []
    flags: list[str] = []

    exp_path = repo_root / folder / "experiments.yaml"
    if exp_path.is_symlink() or not exp_path.is_file():
        fails.append(f"{folder}/experiments.yaml must be a regular file")
    else:
        try:
            exp_ids = extract_experiment_dataset_ids_stdlib(exp_path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, OSError) as exc:
            fails.append(f"main {folder}/experiments.yaml cannot be read: {exc}")
        else:
            if dataset_id not in exp_ids:
                fails.append(f"{folder}/experiments.yaml does not list dataset_id {dataset_id!r}")

    if not _SSA_DATASET_ID_RE.fullmatch(dataset_id):
        fails.append(f"invalid dataset_id {dataset_id!r}")
        return fails, flags

    ds_root = repo_root / "datasets"
    ds_dir = ds_root / dataset_id
    if ds_root.is_symlink() or ds_dir.is_symlink():
        fails.append(f"datasets/{dataset_id} must not be a symbolic link")
        return fails, flags
    if not ds_dir.is_dir():
        flags.append(f"dataset {dataset_id}/samples.tsv is not on main; owner review")
        return fails, flags

    samples_rel = f"datasets/{dataset_id}/samples.tsv"
    samples_path = repo_root / samples_rel
    if samples_path.is_symlink():
        fails.append(f"{samples_rel} must not be a symbolic link")
    elif not samples_path.is_file():
        flags.append(f"{samples_rel} is not on main; owner review")
    else:
        _check_dataset_file_contributors(api, repo_root, samples_rel, author_login, author_id, fails, flags)

    manifest_rel = f"datasets/{dataset_id}/manifest.yaml"
    manifest_path = repo_root / manifest_rel
    extra_sheets: list[str] = []
    if manifest_path.is_symlink():
        fails.append(f"{manifest_rel} must not be a symbolic link")
    elif manifest_path.is_file():
        _check_dataset_file_contributors(api, repo_root, manifest_rel, author_login, author_id, fails, flags)
        try:
            manifest_text = manifest_path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            fails.append(f"{manifest_rel} cannot be read: {exc}")
        else:
            sheet_names, sheet_errs = _extract_manifest_contributor_sheets_stdlib(manifest_text)
            fails.extend(sheet_errs)
            extra_sheets = [s for s in sheet_names if s != "samples.tsv"]

    for lname in extra_sheets:
        sheet_rel = f"datasets/{dataset_id}/{lname}"
        cur = ds_dir
        symlink_hit = False
        for part in lname.split("/"):
            cur = cur / part
            if cur.is_symlink():
                fails.append(f"{sheet_rel} must not be a symbolic link")
                symlink_hit = True
                break
        if symlink_hit:
            continue
        if not cur.is_file():
            flags.append(f"{sheet_rel} is not on main; owner review")
        else:
            _check_dataset_file_contributors(api, repo_root, sheet_rel, author_login, author_id, fails, flags)

    return fails, flags


def _sample_sheet_audit_main_side(
    api: GitHubAPI,
    repo_root: Path,
    cls: FileClassification,
    author_login: str,
    author_id: int,
    *,
    dataset_id: str | None = None,
    update: bool = False,
) -> tuple[str, list[str], int | None]:
    """Main-side checks for sample-sheet audits: no self-audit, dataset linkage/authorship, and one per (account, dataset_id)."""
    folder_dir = repo_root / cls.folder
    paper_text = (folder_dir / "paper.yaml").read_text(encoding="utf-8", errors="replace")
    fails: list[str] = []
    flags: list[str] = []

    contributor = extract_paper_ids_regex(paper_text).get("contributor")
    if not contributor:
        fails.append(f"{cls.folder}/paper.yaml names no provenance.contributor")
    elif contributor.lower() == author_login.lower():
        fails.append(f"self-audit refused: {author_login!r} is the paper's contributor")

    owner_id = lookup_original_contributor_id(api, repo_root, cls.folder)
    if owner_id is None:
        flags.append("the account that added this paper could not be identified, so self-audit cannot be ruled out; owner review")
    elif owner_id == author_id:
        fails.append(f"self-audit refused: contributor id {author_id} added this paper")

    data_path = folder_dir / "data.yaml"
    if data_path.is_symlink() or (data_path.exists() and not data_path.is_file()):
        fails.append(f"{cls.folder}/data.yaml must be a regular file")
    elif data_path.exists():
        try:
            d_prov = extract_data_provenance_stdlib(data_path.read_text(encoding="utf-8"))
        except (GateError, UnicodeDecodeError) as exc:
            fails.append(f"main {cls.folder}/data.yaml cannot be read: {exc}")
        else:
            if d_prov["contributor_id"] == author_id:
                fails.append(f"self-audit refused: contributor id {author_id} matches data.yaml provenance.contributor_id")
            if isinstance(d_prov["contributor"], str) and d_prov["contributor"].lower() == author_login.lower():
                fails.append(f"self-audit refused: {author_login!r} matches data.yaml provenance.contributor")

    target_ssa_rel = next(iter(cls.files_by_name)) if cls.files_by_name else ""
    ssa_dir = folder_dir / "sample_sheet_audits"
    if ssa_dir.is_symlink() or (ssa_dir.exists() and not ssa_dir.is_dir()):
        fails.append("sample_sheet_audits on main must be a regular directory")
    elif ssa_dir.is_dir():
        existing = sorted(p for p in ssa_dir.iterdir() if p.name.endswith(".yaml"))
        if (not update and len(existing) >= SAMPLE_SHEET_AUDIT_MAX_FILES) or (
            update and len(existing) > SAMPLE_SHEET_AUDIT_MAX_FILES
        ):
            fails.append(
                f"{cls.folder}/sample_sheet_audits already has {len(existing)} files; cap is {SAMPLE_SHEET_AUDIT_MAX_FILES}"
            )
        for path in existing:
            rel = f"sample_sheet_audits/{path.name}"
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_SAMPLE_SHEET_AUDIT_YAML_BYTES:
                fails.append(
                    f"main {cls.folder}/{rel} must be a regular file of at most {MAX_SAMPLE_SHEET_AUDIT_YAML_BYTES} bytes"
                )
                continue
            try:
                ident = extract_sample_sheet_audit_identity_stdlib(path.read_text(encoding="utf-8"))
            except (GateError, UnicodeDecodeError) as exc:
                fails.append(f"main {cls.folder}/{rel} cannot be read: {exc}")
                continue
            existing_ds_id = ident.get("dataset_id")
            if update and rel == target_ssa_rel:
                if (
                    ident["contributor_id"] != author_id
                    or not isinstance(ident["contributor"], str)
                    or ident["contributor"].lower() != author_login.lower()
                ):
                    fails.append(f"cannot update another contributor's sample-sheet audit {rel}")
                    continue
                if dataset_id is not None and existing_ds_id != dataset_id:
                    fails.append(
                        f"sample-sheet audit update cannot change dataset_id from {existing_ds_id!r} to {dataset_id!r}"
                    )
                adder_id, adder_login = _lookup_original_contributor(api, repo_root, f"{cls.folder}/{rel}")
                if adder_id is None or adder_login is None:
                    flags.append(f"the account that added {rel} could not be identified; owner review")
                elif adder_id != author_id or adder_login.lower() != author_login.lower():
                    fails.append(f"cannot update {rel}: originally added by a different account")
                stale_ok, stale_reason = _main_audit_is_stale(repo_root, path)
                if not stale_ok:
                    fails.append(stale_reason)
                continue

            same_dataset = (dataset_id is None) or (existing_ds_id == dataset_id)
            file_login, _ = _audit_filename_parts(path.name)
            if (
                file_login == author_login.lower()
                or ident["contributor_id"] == author_id
                or (isinstance(ident["contributor"], str) and ident["contributor"].lower() == author_login.lower())
            ) and same_dataset:
                fails.append(
                    f"one sample-sheet audit per account per dataset: {rel} was already added by this account (contributor id {author_id})"
                )
                continue
            adder_id, adder_login = _lookup_original_contributor(api, repo_root, f"{cls.folder}/{rel}")
            if (
                adder_id == author_id
                or (isinstance(adder_login, str) and adder_login.lower() == author_login.lower())
            ) and same_dataset:
                fails.append(
                    f"one sample-sheet audit per account per dataset: {rel} was already added by contributor id {author_id}"
                )
            elif adder_id is None:
                flags.append(f"the account that added {rel} could not be identified; owner review")

    if dataset_id is not None:
        ds_fails, ds_flags = _sample_sheet_audit_dataset_main_side(
            api, repo_root, cls.folder, dataset_id, author_login, author_id
        )
        fails.extend(ds_fails)
        flags.extend(ds_flags)

    if fails:
        return "fail", fails, owner_id
    if flags:
        return "flag", flags, owner_id
    return "ok", [], owner_id


def _review_main_side(
    api: GitHubAPI, repo_root: Path, cls: FileClassification, author_login: str, author_id: int, *, amend: bool = False,
) -> tuple[str, list[str], int | None]:
    """Rules that read main: access status, no self-review, one review per account. Returns (ok|flag|fail, reasons, paper contributor id).

    With `amend`, no review file is added, so the slot, file cap, one-review-per-account and collision rules are skipped."""
    folder_dir = repo_root / cls.folder
    paper_text = (folder_dir / "paper.yaml").read_text(encoding="utf-8", errors="replace")
    fails: list[str] = []
    flags: list[str] = []

    access = _top_level_scalar(paper_text, "access_status")
    if access != "open_access_reuse":
        flags.append(f"access_status is {access!r}; a review stores quotes, so only open_access_reuse papers take reviews")

    contributor = extract_paper_ids_regex(paper_text).get("contributor")
    if not contributor:
        fails.append(f"{cls.folder}/paper.yaml names no provenance.contributor")
    elif contributor.lower() == author_login.lower():
        fails.append(f"self-review refused: {author_login!r} is the paper's contributor")

    owner_id = lookup_original_contributor_id(api, repo_root, cls.folder)
    if owner_id is None:
        flags.append("the account that added this paper could not be identified, so self-review cannot be ruled out; owner review")
    elif owner_id == author_id:
        fails.append(f"self-review refused: contributor id {author_id} added this paper")

    data_path = folder_dir / "data.yaml"
    if data_path.is_symlink():
        fails.append(f"{cls.folder}/data.yaml must be a regular file")
    elif data_path.exists() and not data_path.is_file():
        fails.append(f"{cls.folder}/data.yaml must be a regular file")
    elif data_path.exists():
        try:
            d_prov = extract_data_provenance_stdlib(data_path.read_text(encoding="utf-8"))
        except (GateError, UnicodeDecodeError) as exc:
            fails.append(f"main {cls.folder}/data.yaml cannot be read: {exc}")
        else:
            if d_prov["contributor_id"] == author_id:
                fails.append(f"self-review refused: contributor id {author_id} matches data.yaml provenance.contributor_id")
            if isinstance(d_prov["contributor"], str) and d_prov["contributor"].lower() == author_login.lower():
                fails.append(f"self-review refused: {author_login!r} matches data.yaml provenance.contributor")

    review_dir = folder_dir / "reviews"
    if review_dir.is_symlink() or (review_dir.exists() and not review_dir.is_dir()):
        fails.append("reviews on main must be a regular directory")
    elif review_dir.is_dir() and not amend:
        existing = sorted(p for p in review_dir.iterdir() if p.name.endswith(".yaml"))
        if len(existing) >= REVIEW_MAX_FILES:
            fails.append(f"{cls.folder}/reviews already has {len(existing)} review files; no paper takes more than {REVIEW_MAX_FILES}")
        fresh = _fresh_review_count(folder_dir)
        if fresh >= REVIEW_SLOTS:
            fails.append(f"{cls.folder}/reviews already has {fresh} reviews of the current claims; all {REVIEW_SLOTS} review slots are taken")
        for path in existing:
            rel = f"reviews/{path.name}"
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_REVIEW_YAML_BYTES:
                fails.append(f"main {cls.folder}/{rel} must be a regular file of at most {MAX_REVIEW_YAML_BYTES} bytes")
                continue
            try:
                ident = extract_review_identity_stdlib(path.read_text(encoding="utf-8"))
            except (GateError, UnicodeDecodeError) as exc:
                fails.append(f"main {cls.folder}/{rel} cannot be read: {exc}")
                continue
            if ident["reviewer_id"] == author_id or (
                isinstance(ident["reviewer"], str) and ident["reviewer"].lower() == author_login.lower()
            ):
                fails.append(f"one review per account: {rel} was already added by this account")
                continue
            adder_id = lookup_original_contributor_id(api, repo_root, f"{cls.folder}/{rel}")
            if adder_id == author_id:
                fails.append(f"one review per account: {rel} was already added by contributor id {author_id}")
            elif adder_id is None:
                flags.append(f"the account that added {rel} could not be identified; owner review")

    if fails:
        return "fail", fails, owner_id
    if flags:
        return "flag", flags, owner_id
    return "ok", [], owner_id


_REVIEW_RAW_CHANGE_RE = re.compile(r":[0-7]{6} [0-7]{6} ([0-9a-f]{40,64}) ([0-9a-f]{40,64}) (A|M|D|T|R\d+)")


def _parse_review_changes_raw(raw_stdout: bytes, *, label: str) -> list[tuple[str, str, str, str, bool, str, str]]:
    """Parse `git log --first-parent -m -M --no-abbrev --raw -z --format=@%H %P` stdout; raise GateError on unparsable records."""
    parts = raw_stdout.decode("utf-8", errors="replace").split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    changes: list[tuple[str, str, str, str, bool, str, str]] = []
    commit, merge = "", False
    i = 0
    while i < len(parts):
        tok = parts[i]
        if tok.startswith("@"):
            header = tok[1:].rstrip()
            if not re.fullmatch(r"[0-9a-f]{40,64}(?: [0-9a-f]{40,64})*", header):
                raise GateError(f"unexpected git log commit header while counting {label}: {tok[:120]!r}")
            commit, _, parents = header.partition(" ")
            merge = len(parents.split()) > 1
            i += 1
            continue
        meta = tok[1:] if tok.startswith("\n") else tok
        match = _REVIEW_RAW_CHANGE_RE.fullmatch(meta)
        if not match or not commit:
            raise GateError(f"unexpected git log entry while counting {label}: {tok[:120]!r}")
        old_oid, new_oid, status = match.groups()
        if status.startswith("R"):
            if i + 2 >= len(parts):
                raise GateError(f"truncated git log rename entry while counting {label}: {tok[:120]!r}")
            old_path, new_path = parts[i + 1], parts[i + 2]
            changes.append((commit, status, new_path, old_path, merge, old_oid, new_oid))
            i += 3
        else:
            if i + 1 >= len(parts):
                raise GateError(f"truncated git log path entry while counting {label}: {tok[:120]!r}")
            path = parts[i + 1]
            changes.append((commit, status, path, "", merge, old_oid, new_oid))
            i += 2
    return changes


def _review_amendment_count(repo_root: Path, rel_path: str, merges: list[str] | None = None) -> int:
    """How many commits on main's first-parent line changed the review file now at `rel_path` after it was added: a squash
    commit counts once and a merge commit counts once however many commits its branch held. The file is followed back
    across exact moves (R100), same-filename edited moves (R<100, which also count as a modification), cross-folder
    copy-then-delete or delete-then-readd of the same blob, and a deletion and re-add at the same path keeps earlier
    changes. This is the walk and the rule of a4b.reviews.review_file_changes and trace_review_files, which find the
    first filing that scores the review; the gate keeps its own copy (merge runs with the standard library only) and a
    test holds the two equal. With `merges` given, each merge commit (two or more parents) among the changes followed for
    the file (A, M and R*) is appended to it: a merge on main's line can hide changes from this count. Anything from a
    pull request is never read."""
    shallow = _git(repo_root, "rev-parse", "--is-shallow-repository", check=False)
    if shallow.returncode == 0 and shallow.stdout.decode("ascii", errors="replace").strip() == "true":
        raise GateError("main history unavailable (shallow checkout), so the amendments of a review cannot be counted")
    proc = _git(
        repo_root, "log", "--first-parent", "-m", "-M", "--no-abbrev", "--raw", "-z", "--format=@%H %P", "HEAD", "--",
        ":(top,glob)**/reviews/*.yaml", check=False,
    )
    if proc.returncode != 0:
        raise GateError(f"git log failed while counting the amendments of {rel_path}: {proc.stderr.decode('utf-8', errors='replace').strip()[:300]}")
    changes = _parse_review_changes_raw(proc.stdout, label=rel_path)
    deletes_by_oid: dict[str, list[tuple[int, str]]] = {}
    for idx, (_, status, p, old, _, old_oid, _) in enumerate(changes):
        if status == "D" and old_oid:
            deletes_by_oid.setdefault(old_oid, []).append((idx, p))
        elif status.startswith("R") and status != "R100" and old_oid and old.rsplit("/", 1)[-1] != p.rsplit("/", 1)[-1]:
            deletes_by_oid.setdefault(old_oid, []).append((idx, old))
    consumed: set[int] = set()
    path, count = rel_path, 0
    for idx, (commit, status, p, old, merge, _, new_oid) in enumerate(changes):
        if p != path:
            continue
        if merge and status != "D" and merges is not None:
            merges.append(commit)
        if status == "R100":
            path = old
        elif status.startswith("R"):
            if old.rsplit("/", 1)[-1] == p.rsplit("/", 1)[-1]:
                path = old
                count += 1
            else:
                candidates = [
                    (d_idx, d_path)
                    for d_idx, d_path in deletes_by_oid.get(new_oid, ())
                    if d_idx not in consumed and d_path != p
                ]
                if candidates:
                    d_idx, d_path = min(candidates, key=lambda item: (abs(item[0] - idx), item[0]))
                    consumed.add(d_idx)
                    path = d_path
        elif status == "A":
            candidates = [
                (d_idx, d_path)
                for d_idx, d_path in deletes_by_oid.get(new_oid, ())
                if d_idx not in consumed and d_path != p
            ]
            if candidates:
                d_idx, d_path = min(candidates, key=lambda item: (abs(item[0] - idx), item[0]))
                consumed.add(d_idx)
                path = d_path
        elif status == "M":
            count += 1
    return count


def _amendment_main_side(repo_root: Path, cls: FileClassification, author_id: int) -> tuple[str, list[str]]:
    """Review amendment rules that read only main: same reviewer, the REVIEW_AUTO_MERGE switch, no merge commit in the
    review's history, the amendment limit and freshness. Returns (ok|flag|fail, reasons), checked in that order."""
    review_rel = next(iter(cls.files_by_name))
    review_path = repo_root / cls.folder / review_rel
    try:
        if review_path.stat().st_size > MAX_REVIEW_YAML_BYTES:
            return "fail", [f"main {cls.folder}/{review_rel} is larger than {MAX_REVIEW_YAML_BYTES} bytes"]
        old_text = review_path.read_text(encoding="utf-8")
        ident = extract_review_identity_stdlib(old_text)
    except (OSError, UnicodeDecodeError, GateError) as exc:
        return "fail", [f"main {cls.folder}/{review_rel} cannot be read: {exc}"]
    if ident["reviewer_id"] != author_id:
        return "fail", [f"only the reviewer may amend a review: {review_rel} was filed by another account"]
    if not REVIEW_AUTO_MERGE:
        return "flag", ["claim reviews need owner review"]
    merges: list[str] = []
    count = _review_amendment_count(repo_root, f"{cls.folder}/{review_rel}", merges)
    if merges:
        return "fail", [
            f"the history of {review_rel} on main holds a merge commit ({merges[0][:12]}), so its amendments cannot be "
            "counted; the owner must look"
        ]
    if count >= REVIEW_MAX_AMENDMENTS:
        return "fail", [
            f"{review_rel} has already been amended {count} times; a review takes at most {REVIEW_MAX_AMENDMENTS} amendments"
        ]
    try:
        claims_raw = (repo_root / cls.folder / "claims.yaml").read_bytes()
        content = _main_content_sha(claims_raw)
    except (OSError, GateError) as exc:
        return "fail", [f"claims.yaml on main cannot be hashed ({exc})"]
    if ident["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest() or ident["claims_content_sha256"] != content:
        return "fail", [
            "the entry changed after the review: this review is of an older version of the claims, so it cannot be amended; "
            "file a new review if a slot is free"
        ]
    if any(ln.startswith("experiments_sha256:") for ln in old_text.split("\n")):
        old_exp = _top_level_scalar(old_text, "experiments_sha256")
        try:
            exp_raw = (repo_root / cls.folder / "experiments.yaml").read_bytes()
        except OSError as exc:
            return "fail", [f"experiments.yaml on main cannot be hashed ({exc})"]
        if old_exp != hashlib.sha256(exp_raw).hexdigest():
            return "fail", [
                "the entry changed after the review: the experiments hash no longer matches the experiments.yaml on main; "
                "file a new review if a slot is free"
            ]
    return "ok", []


def _amendment_identity_problems(old_text: str, new_text: str, *, label: str, pmcid: str, author_id: int) -> list[str]:
    """What a review amendment may not change: the file's schema version, paper, claims/experiments hashes and the reviewer."""
    try:
        old, new = extract_review_identity_stdlib(old_text), extract_review_identity_stdlib(new_text)
    except GateError as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    problems: list[str] = []
    if new["reviewer_id"] != author_id:
        problems.append(f"only the reviewer may amend a review: {label} provenance.reviewer_id {new['reviewer_id']!r} is not the pull request author id {author_id}")
    if new["paper_id"] != pmcid:
        problems.append(f"{label} paper_id {new['paper_id']!r} must equal {pmcid!r}")
    for key in ("paper_id", "reviewer", "reviewer_id", "claims_sha256", "claims_content_sha256"):
        if new[key] != old[key]:
            problems.append(f"an amendment cannot change {key}: {label} has {new[key]!r}, the landed review has {old[key]!r}")
    old_has_exp = any(ln.startswith("experiments_sha256:") for ln in old_text.split("\n"))
    new_has_exp = any(ln.startswith("experiments_sha256:") for ln in new_text.split("\n"))
    old_exp = _top_level_scalar(old_text, "experiments_sha256")
    new_exp = _top_level_scalar(new_text, "experiments_sha256")
    if old_has_exp != new_has_exp or new_exp != old_exp:
        problems.append(f"an amendment cannot change experiments_sha256: {label} has {new_exp!r}, the landed review has {old_exp!r}")
    old_schema, new_schema = _top_level_scalar(old_text, "schema_version"), _top_level_scalar(new_text, "schema_version")
    if new_schema != old_schema:
        problems.append(f"an amendment cannot change schema_version: {label} has {new_schema!r}, the landed review has {old_schema!r}")
    return problems


def _pr_label_names(pr: Mapping[str, Any]) -> set[str]:
    raw = pr.get("labels")
    if not isinstance(raw, list):
        return set()
    names: set[str] = set()
    for lb in raw:
        if isinstance(lb, Mapping) and isinstance(lb.get("name"), str):
            name = lb["name"].strip().casefold()
            if name:
                names.add(name)
        elif isinstance(lb, str) and lb.strip():
            names.add(lb.strip().casefold())
    return names


def _pr_matches_author(
    pr: Mapping[str, Any],
    *,
    author_id: int | None,
    author_login: str | None,
) -> bool:
    user = pr.get("user")
    if not isinstance(user, Mapping):
        return False
    uid = user.get("id")
    if (
        author_id is not None
        and not isinstance(author_id, bool)
        and isinstance(uid, int)
        and not isinstance(uid, bool)
    ):
        return uid == author_id
    login = user.get("login")
    if isinstance(author_login, str) and author_login and isinstance(login, str) and login:
        return login.strip().casefold() == author_login.strip().casefold()
    return False


def find_open_failing_or_draft_prs(
    prs: Sequence[Mapping[str, Any]],
    *,
    author_id: int | None,
    author_login: str | None,
    exclude_pr: int | None = None,
    repo: str | None = None,
) -> list[dict[str, Any]]:
    """Return open failing (`paper-gate-failed`) or draft PRs authored by the given contributor, sorted by PR number."""
    seen: dict[int, dict[str, Any]] = {}
    failed_key = FAILED_LABEL.casefold()
    for pr in prs:
        if not isinstance(pr, Mapping):
            continue
        if pr.get("state") != "open":
            continue
        base = pr.get("base")
        if isinstance(base, Mapping) and base.get("ref") not in (None, "main"):
            continue
        if repo and (is_batch_merge_bot_pr(pr, repo) or is_submit_batch_pr(pr, repo)):
            continue
        num = pr.get("number")
        if isinstance(num, bool) or not isinstance(num, int) or num <= 0:
            continue
        if exclude_pr is not None and num == exclude_pr:
            continue
        if not _pr_matches_author(pr, author_id=author_id, author_login=author_login):
            continue
        labels = _pr_label_names(pr)
        is_draft = pr.get("draft") is True
        is_failed = failed_key in labels
        if not (is_draft or is_failed):
            continue
        kind = "draft" if is_draft else FAILED_LABEL
        seen[num] = {
            "number": num,
            "kind": kind,
            "title": str(pr.get("title") or "").strip(),
            "url": str(pr.get("html_url") or "").strip(),
        }
    return [seen[n] for n in sorted(seen)]


def format_open_pr_cap_reason(
    author_login: str,
    open_prs: Sequence[Mapping[str, Any]],
    *,
    cap: int = MAX_OPEN_FAILING_OR_DRAFT_PRS,
    sample_limit: int = 10,
) -> str:
    """Format a contributor-facing reason explaining the open failing/draft PR cap and listing a sample of held PRs."""
    sample = list(open_prs)[:sample_limit]
    sample_str = ", ".join(f"#{p['number']} ({p['kind']})" for p in sample)
    extra = len(open_prs) - len(sample)
    if extra > 0:
        sample_str = f"{sample_str}, and {extra} more"
    return (
        f"open failing/draft PR cap reached: contributor {author_login!r} already has {len(open_prs)} "
        f"other open failing or draft pull request(s) (cap {cap}): {sample_str}. "
        "Fix or close existing open failing or draft pull requests before submitting or re-running new ones "
        "(existing pull requests are not closed automatically)."
    )

