"""Lab Server direct submission fast-path (`POST /api/v1/submit`, `GET /api/v1/submit/{submission_id}`).

Public `a4b-server` processes hold zero GitHub repo write credentials. This module
authenticates callers via GitHub `GET /user` (in-memory SHA-256-keyed TTL cache),
validates submitted paper entries in an isolated temporary directory, and stages
verified snapshots into `submit_queue.sqlite` (`0o600`, WAL mode) for asynchronous
flushing by the separate privileged `server/flush_submissions.py` job.
"""

from __future__ import annotations

import collections
from datetime import datetime, timezone
import hashlib
import http.client
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request

import yaml

from a4b import check_paper, paper_check_v02
from a4b._sqlite import sqlite3
from a4b.registry import find_repo_root
from a4b.yaml_bounds import MAX_INT_TEXT, AliasUsed, BoundedSafeLoader, IntTooLong, YamlTooDeep

_LOGGER = logging.getLogger(__name__)

MAX_SUBMIT_BODY_BYTES = 2 * 1024 * 1024
MIN_PAPERS_PER_REQUEST = 1
MAX_PAPERS_PER_REQUEST = 5

DEFAULT_AUTH_CACHE_TTL_SECONDS = 120.0
DEFAULT_NEGATIVE_AUTH_CACHE_TTL_SECONDS = 15.0
DEFAULT_AUTH_CACHE_MAX_SIZE = 1024
DEFAULT_AUTH_TIMEOUT_SECONDS = 5.0
MAX_GITHUB_USER_RESPONSE_BYTES = 64 * 1024
DEFAULT_MAX_ACTIVE_PAPERS_PER_ACCOUNT = 100
DEFAULT_MAX_ACTIVE_BYTES_PER_ACCOUNT = 32 * 1024 * 1024
MAX_JSON_DEPTH = 64

GITHUB_USER_URL = "https://api.github.com/user"
SUBMIT_USER_AGENT = "Python-urllib/3"

PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
SUBMISSION_ID_RE = re.compile(
    r"^(?:sub_[0-9a-f]{16,32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
)
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")

ALLOWED_TOP_FILES = frozenset({"paper.yaml", "experiments.yaml", "claims.yaml", "data.yaml"})
REQUIRED_TOP_FILES = frozenset({"paper.yaml", "experiments.yaml", "claims.yaml"})
ALLOWED_ACCESS_STATUSES = frozenset({"open_access_reuse", "free_to_read_no_reuse"})
MAX_PAPER_YAML_LINE_CHARS = 1000
_REFUSED_SUBDIRS = frozenset({"reviews", "confirmations", "reproductions"})

_MAX_FILE_BYTES: dict[str, int] = {
    "paper.yaml": paper_check_v02.MAX_ENTRY_FILE_BYTES,
    "experiments.yaml": paper_check_v02.MAX_ENTRY_FILE_BYTES,
    "claims.yaml": paper_check_v02.MAX_ENTRY_FILE_BYTES,
    "data.yaml": 262_144,
}

_TOKEN_SECRET_RE = re.compile(
    r"(?i)(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|bearer\s+[A-Za-z0-9._~+/=-]{8,})"
)
_ABS_POSIX_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:])/(?:tmp|var|etc|home|Users|n|opt|srv|root|usr|mnt|private)(?:/[^\s'\",;:)}\]]*)+")

TokenVerifier = Callable[[str], tuple[int, str]]
PaperTextProvider = Callable[[str], str | None]


class SubmitAuthError(PermissionError):
    """Raised when caller credentials are missing, malformed, or rejected by GitHub."""


class SubmitAuthUnavailableError(RuntimeError):
    """Raised when GitHub token verification cannot be completed."""


class SubmitPayloadTooLargeError(ValueError):
    """Raised when raw request body exceeds MAX_SUBMIT_BODY_BYTES (HTTP 413)."""


class SubmitBadRequestError(ValueError):
    """Raised on malformed JSON or invalid request framing (HTTP 400)."""


class SubmitQuotaExceededError(RuntimeError):
    """Raised when per-account active queue quota is exceeded (HTTP 429)."""


class _StrictSubmitSafeLoader(BoundedSafeLoader):
    """BoundedSafeLoader rejecting duplicate, unhashable, and merge ('<<') mapping keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"expected a mapping node, but found {node.id}",
                node.start_mark,
            )
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key_node.tag == "tag:yaml.org,2002:merge" or key == "<<":
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "YAML merge keys ('<<') are not allowed",
                    key_node.start_mark,
                )
            try:
                hash(key)
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found unhashable key ({exc})",
                    key_node.start_mark,
                ) from exc
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _scan_forbidden_yaml_tokens(text: str, label: str) -> str | None:
    """Refuse YAML directives, explicit tags, anchors/aliases, and explicit '?' keys."""
    try:
        for tok in yaml.scan(text, Loader=yaml.SafeLoader):
            if isinstance(tok, yaml.DirectiveToken):
                return f"{label}: YAML directives ('%') are not allowed"
            if isinstance(tok, yaml.TagToken):
                return f"{label}: YAML tags ('!') are not allowed"
            if isinstance(tok, (yaml.AnchorToken, yaml.AliasToken)):
                return f"{label}: YAML aliases are not used in entries; write each value out"
            if isinstance(tok, yaml.KeyToken) and tok.start_mark is not None:
                idx = tok.start_mark.index
                if 0 <= idx < len(text) and text[idx] == "?":
                    return f"{label}: explicit YAML keys ('?') are not allowed"
    except yaml.YAMLError as exc:
        return f"{label}: invalid YAML: {exc}"
    return None


def _parse_strict_yaml_doc(text: str, label: str) -> tuple[dict[str, Any] | None, str | None]:
    """Parse a submitted YAML file with strict duplicate-key, tag/directive/merge, depth, and character checks."""
    hit = paper_check_v02._first_disallowed_char(text)
    if hit is not None:
        idx, ch = hit
        return None, f"{label}: contains disallowed control or format character U+{ord(ch):04X} at character {idx}"
    token_err = _scan_forbidden_yaml_tokens(text, label)
    if token_err is not None:
        return None, token_err
    try:
        doc = yaml.load(text, Loader=_StrictSubmitSafeLoader)
    except AliasUsed:
        return None, f"{label}: YAML aliases are not used in entries; write each value out"
    except (RecursionError, YamlTooDeep):
        return None, f"{label}: nested too deeply"
    except IntTooLong:
        return None, f"{label}: integer longer than {MAX_INT_TEXT} characters"
    except (yaml.YAMLError, ValueError) as exc:
        return None, f"{label}: invalid YAML: {exc}"
    char_problem = paper_check_v02._disallowed_char_in_doc(doc, label)
    if char_problem:
        return None, char_problem
    if not isinstance(doc, dict):
        return None, f"{label}: must be a YAML mapping"
    return doc, None


def _yaml_error_code_for_rel(rel_name: str) -> str:
    if rel_name == "paper.yaml":
        return "invalid_paper_yaml"
    if rel_name == "data.yaml":
        return "invalid_data_yaml"
    return "invalid_yaml"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise SubmitAuthUnavailableError(f"unexpected HTTP redirect ({code}) from auth provider")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r}")


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key {key!r}")
        out[key] = val
    return out


def _validate_json_tree(root: Any) -> None:
    """Iteratively reject lone UTF-16 surrogates and excessive nesting depth in parsed JSON."""
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        val, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise SubmitBadRequestError(f"JSON nesting depth exceeds {MAX_JSON_DEPTH}")
        if isinstance(val, str):
            try:
                val.encode("utf-8", errors="strict")
            except UnicodeEncodeError as exc:
                raise SubmitBadRequestError("JSON string contains invalid Unicode surrogate") from exc
        elif isinstance(val, dict):
            next_depth = depth + 1
            if next_depth > MAX_JSON_DEPTH:
                raise SubmitBadRequestError(f"JSON nesting depth exceeds {MAX_JSON_DEPTH}")
            for k, v in val.items():
                if isinstance(k, str):
                    try:
                        k.encode("utf-8", errors="strict")
                    except UnicodeEncodeError as exc:
                        raise SubmitBadRequestError("JSON key contains invalid Unicode surrogate") from exc
                stack.append((v, next_depth))
        elif isinstance(val, list):
            next_depth = depth + 1
            if next_depth > MAX_JSON_DEPTH:
                raise SubmitBadRequestError(f"JSON nesting depth exceeds {MAX_JSON_DEPTH}")
            for item in val:
                stack.append((item, next_depth))


def parse_strict_json_bytes(raw_bytes: bytes) -> Any:
    """Decode strict UTF-8 JSON, rejecting duplicate keys, surrogates, excessive nesting, and non-finite constants."""
    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise SubmitBadRequestError("request body must be valid UTF-8 JSON") from exc
    try:
        doc = json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise SubmitBadRequestError(f"invalid JSON request body: {exc}") from exc
    _validate_json_tree(doc)
    return doc


def sanitize_message(text: str, *, strip_prefixes: tuple[str, ...] = (), secret_token: str | None = None) -> str:
    """Scrub internal server paths and any token-like strings from error messages."""
    cleaned = str(text)
    if secret_token:
        cleaned = cleaned.replace(secret_token, "[REDACTED]")
    for prefix in sorted((p for p in strip_prefixes if p), key=len, reverse=True):
        cleaned = cleaned.replace(prefix.rstrip("/") + "/", "")
        cleaned = cleaned.replace(prefix, "<workdir>")
    cleaned = _TOKEN_SECRET_RE.sub("[REDACTED]", cleaned)
    cleaned = _ABS_POSIX_PATH_RE.sub("<path>", cleaned)
    cleaned = "".join(" " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in cleaned)
    return " ".join(cleaned.split())[:1000]


def _extract_bearer_token(auth_header: str | None) -> str:
    if not auth_header or not isinstance(auth_header, str):
        raise SubmitAuthError("missing Authorization Bearer token")
    parts = auth_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise SubmitAuthError("Authorization header must use Bearer scheme")
    token = parts[1].strip()
    if not token or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise SubmitAuthError("malformed Bearer token")
    if len(token) > 512:
        raise SubmitAuthError("malformed Bearer token")
    return token


def default_github_token_verifier(
    token: str,
    *,
    timeout_seconds: float = DEFAULT_AUTH_TIMEOUT_SECONDS,
    api_url: str = GITHUB_USER_URL,
) -> tuple[int, str]:
    """Verify a GitHub token against `GET https://api.github.com/user` and return `(user_id, login)`."""
    req = urllib.request.Request(
        api_url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": SUBMIT_USER_AGENT,
        },
        method="GET",
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )
    try:
        with opener.open(req, timeout=float(timeout_seconds)) as resp:
            status = int(getattr(resp, "status", 200))
            if status != 200:
                raise SubmitAuthUnavailableError(f"auth provider returned HTTP {status}")
            raw = resp.read(MAX_GITHUB_USER_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise SubmitAuthUnavailableError("auth provider rate limit exceeded") from None
        if exc.code == 403:
            rem = str(exc.headers.get("X-RateLimit-Remaining", "")).strip() if exc.headers else ""
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            err_snippet = ""
            try:
                err_snippet = exc.read(4096).decode("utf-8", errors="replace").lower()
            except Exception:
                pass
            if rem == "0" or retry_after is not None or "rate limit" in err_snippet:
                raise SubmitAuthUnavailableError("auth provider rate limit exceeded") from None
            raise SubmitAuthError("invalid or unauthorized GitHub token") from None
        if exc.code == 401:
            raise SubmitAuthError("invalid or unauthorized GitHub token") from None
        raise SubmitAuthUnavailableError(f"auth provider returned HTTP {exc.code}") from None
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
        raise SubmitAuthUnavailableError("authentication service unavailable") from None

    if len(raw) > MAX_GITHUB_USER_RESPONSE_BYTES:
        raise SubmitAuthUnavailableError("auth provider response exceeded byte cap")
    try:
        doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise SubmitAuthUnavailableError("invalid auth provider JSON response") from exc
    if not isinstance(doc, dict):
        raise SubmitAuthUnavailableError("auth provider response must be a JSON object")

    user_id = doc.get("id")
    login = doc.get("login")
    user_type = doc.get("type")
    if (
        isinstance(user_id, bool)
        or not isinstance(user_id, int)
        or user_id < 1
        or not isinstance(login, str)
        or not LOGIN_RE.fullmatch(login)
        or login.lower() == "ghost"
        or login.endswith("[bot]")
        or user_type == "Bot"
    ):
        raise SubmitAuthError("GitHub user account is not eligible for submissions")
    return user_id, login


class _TokenAuthCache:
    """Bounded thread-safe LRU TTL cache keyed strictly by SHA-256(token)."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_AUTH_CACHE_TTL_SECONDS,
        max_size: int = DEFAULT_AUTH_CACHE_MAX_SIZE,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.max_size = max(1, int(max_size))
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: collections.OrderedDict[str, tuple[int, str, float]] = collections.OrderedDict()

    @staticmethod
    def hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def get(self, token_sha: str) -> tuple[int, str] | None:
        if self.ttl_seconds <= 0.0:
            return None
        now = self._clock()
        with self._lock:
            hit = self._entries.get(token_sha)
            if hit is None:
                return None
            uid, login, expires_at = hit
            if now >= expires_at:
                del self._entries[token_sha]
                return None
            self._entries.move_to_end(token_sha)
            return uid, login

    def put(self, token_sha: str, user_id: int, login: str) -> None:
        if self.ttl_seconds <= 0.0:
            return
        now = self._clock()
        expires_at = now + self.ttl_seconds
        with self._lock:
            if token_sha in self._entries:
                self._entries[token_sha] = (user_id, login, expires_at)
                self._entries.move_to_end(token_sha)
                return
            if len(self._entries) >= self.max_size:
                expired = [k for k, (_, _, exp) in self._entries.items() if now >= exp]
                for k in expired:
                    del self._entries[k]
                while len(self._entries) >= self.max_size:
                    self._entries.popitem(last=False)
            self._entries[token_sha] = (user_id, login, expires_at)


def _validate_rel_filename(raw_name: Any) -> str:
    if not isinstance(raw_name, str) or not raw_name:
        raise ValueError("filename must be a non-empty string")
    if "\x00" in raw_name or "\\" in raw_name or ":" in raw_name:
        raise ValueError(f"disallowed character in filename {raw_name!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name):
        raise ValueError(f"control character in filename {raw_name!r}")
    if raw_name.startswith("/") or raw_name.endswith("/"):
        raise ValueError(f"filename must be relative without leading/trailing slash: {raw_name!r}")
    parts = raw_name.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        raise ValueError(f"path traversal or empty segment refused in {raw_name!r}")
    if parts[0] in _REFUSED_SUBDIRS:
        raise ValueError(f"{raw_name!r}: reviews/, confirmations/, and reproductions/ are not accepted via /api/v1/submit")
    if raw_name in ALLOWED_TOP_FILES:
        return raw_name
    raise ValueError(f"filename {raw_name!r} is outside the allowed entry file set")


def _max_bytes_for_rel(rel_name: str) -> int:
    if rel_name in _MAX_FILE_BYTES:
        return _MAX_FILE_BYTES[rel_name]
    top = rel_name.split("/", 1)[0]
    return _MAX_FILE_BYTES[top]


def _write_staged_file(entry_dir: Path, rel_name: str, data: bytes) -> Path:
    parts = rel_name.split("/")
    cur = entry_dir
    for seg in parts[:-1]:
        cur = cur / seg
        if cur.is_symlink():
            raise ValueError(f"symlink refused in staging dir: {seg}")
        if not cur.exists():
            cur.mkdir(mode=0o700, exist_ok=True)
        elif not cur.is_dir():
            raise ValueError(f"staging parent is not a directory: {seg}")
    dest = cur / parts[-1]
    if dest.is_symlink() or dest.exists():
        raise ValueError(f"duplicate or symlinked staging file: {rel_name}")
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            written = os.write(fd, view[offset:])
            if written <= 0:
                raise OSError("short write while staging file")
            offset += written
    finally:
        os.close(fd)
    return dest


_LEAK_MOD_LOCK = threading.Lock()
_LEAK_MOD_CACHE: dict[Path, Any] = {}
_GATE_VAL_LOCK = threading.Lock()
_GATE_VAL_CACHE: dict[Path, Any] = {}


def _load_gate_validation_module(repo_root: Path) -> Any:
    resolved_root = repo_root.resolve()
    with _GATE_VAL_LOCK:
        cached = _GATE_VAL_CACHE.get(resolved_root)
        if cached is not None:
            return cached
        scripts_dir = resolved_root / "scripts"
        common_py = scripts_dir / "_paper_gate" / "common.py"
        val_py = scripts_dir / "_paper_gate" / "validation.py"
        for req_path in (common_py, val_py):
            if req_path.is_symlink() or not req_path.is_file():
                raise FileNotFoundError(f"required gate validation module missing at {req_path}")
        scripts_str = str(scripts_dir)
        if scripts_str not in sys.path:
            sys.path.insert(0, scripts_str)
        import importlib

        mod = importlib.import_module("_paper_gate.validation")
        _GATE_VAL_CACHE[resolved_root] = mod
        return mod


def _load_path_leak_module(repo_root: Path) -> Any:
    resolved_root = repo_root.resolve()
    with _LEAK_MOD_LOCK:
        cached = _LEAK_MOD_CACHE.get(resolved_root)
        if cached is not None:
            return cached
        script = resolved_root / "scripts" / "check_path_leaks.py"
        if script.is_symlink() or not script.is_file():
            raise FileNotFoundError(f"required path-leak guard missing at {script}")
        mod_key = hashlib.sha256(str(script).encode("utf-8")).hexdigest()[:12]
        mod_name = f"_a4b_submit_path_leaks_{mod_key}"
        spec = importlib.util.spec_from_file_location(mod_name, script)
        if spec is None or spec.loader is None:
            raise ImportError(f"unable to load {script}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        _LEAK_MOD_CACHE[resolved_root] = mod
        return mod


def _scan_staged_path_leaks(
    entry_dir: Path,
    pmcid: str,
    rel_names: list[str],
    *,
    repo_root: Path,
) -> list[str]:
    mod = _load_path_leak_module(repo_root)
    terms, _ = mod.load_blocked_terms(None, os.environ.get("A4B_BLOCKED_TERMS"))
    blocked_re = mod.compile_blocked_pattern(terms)
    mod.verify_blocked_terms(terms, blocked_re)
    multiword_hint_re = mod._compile_multiword_hint(terms)
    shard = pmcid[:7]
    problems: list[str] = []
    for rel in sorted(rel_names):
        fpath = entry_dir / rel
        display = f"papers/{shard}/{pmcid}/{rel}"
        hits, _al_hits, skipped_entry, scan_error = mod.scan_target(
            fpath,
            display,
            blocked_re=blocked_re,
            path_check_name=display,
            multiword_hint_re=multiword_hint_re,
            allowlist=None,
            repo_root=None,
        )
        for h in hits:
            problems.append(f"{h.path}:{h.line}: forbidden leak ({h.rule})")
        if scan_error is not None:
            problems.append(f"{scan_error.path}: {scan_error.error}")
        elif skipped_entry is not None:
            problems.append(f"{skipped_entry.path}: skipped file ({skipped_entry.reason})")
    return problems


def check_paper_dir(
    folder: Path,
    *,
    text_file: Path | None = None,
    fetch: bool = False,
    verify_licence: bool = True,
    verify_sources: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Validate a staged paper folder (`paper.yaml`, `experiments.yaml`, `claims.yaml`, optional `data.yaml`)."""
    folder_err = check_paper._folder_problem(folder)
    if folder_err:
        return {"passed": False, "errors": [folder_err], "check_entry": None}
    paper, problem = check_paper._read_paper(folder)
    if problem:
        return {"passed": False, "errors": [problem], "check_entry": None}
    assert paper is not None
    if check_paper._version(paper) is None:
        if paper.get("schema_version") is None:
            msg = f'paper.yaml: states no schema_version; a new entry states schema_version: "{check_paper.NEWEST}"'
        else:
            msg = (
                f"paper.yaml: schema_version is {paper['schema_version']!r}; "
                f'a new entry states schema_version: "{check_paper.NEWEST}"'
            )
        return {"passed": False, "errors": [msg], "check_entry": None}

    problems = check_paper._extra_entries(folder) + [
        p
        for name in (*check_paper.ENTRY_FILE_NAMES, "data.yaml")
        if (p := check_paper._file_problem(folder / name))
    ]
    layout = check_paper._layout_problem(folder, paper)
    if layout:
        problems.append(layout)
    if problems:
        return {"passed": False, "errors": problems, "check_entry": None}

    data_path = folder / "data.yaml"
    if data_path.is_file() and not data_path.is_symlink():
        from a4b.data_tables import check_data_entry

        dres = check_data_entry(folder, repo_root=repo_root, verify_sources=verify_sources)
        if dres.get("not_checked") is True:
            reason = dres.get("reason") or "Europe PMC could not be reached for source verification"
            return {"passed": False, "errors": [f"data: not checked: {reason}"], "check_entry": None}
        if not dres.get("passed"):
            data_errs = [f"data: {err}" for err in (dres.get("errors") or [])] or [
                "data: data.yaml failed check-data"
            ]
            return {"passed": False, "errors": data_errs, "check_entry": None}

    effective_verify_licence = bool(verify_licence) and text_file is None and bool(fetch)
    ce = paper_check_v02.check_entry(
        folder,
        text_file=text_file,
        fetch=fetch,
        verify_licence=effective_verify_licence,
        repo_root=repo_root,
    )
    ce_errors = [f"{e.get('kind', 'ERR')}: {e.get('message', '')}" for e in (ce.get("errors") or [])]
    if ce_errors:
        return {"passed": False, "errors": ce_errors, "check_entry": ce}
    if (fetch or text_file is not None) and ce.get("result") != "passed":
        reason = ce.get("reason") or "paper text check did not pass"
        return {"passed": False, "errors": [f"not checked: {reason}"], "check_entry": ce}
    if fetch and verify_licence:
        if ce.get("text_source") != "fetched":
            return {
                "passed": False,
                "errors": [f"text_source must be 'fetched', got {ce.get('text_source')!r}"],
                "check_entry": ce,
            }
        if ce.get("identity") != "checked against the article's own identifiers":
            return {
                "passed": False,
                "errors": [f"paper identity was not verified: {ce.get('identity')!r}"],
                "check_entry": ce,
            }
        if ce.get("licence") not in ("checked against Europe PMC", "checked against the PMC mirror"):
            return {
                "passed": False,
                "errors": [f"paper licence was not verified: {ce.get('licence')!r}"],
                "check_entry": ce,
            }
    return {"passed": True, "errors": [], "check_entry": ce}


def _ensure_secure_sqlite_permissions(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        target = Path(f"{db_path}{suffix}")
        if target.is_symlink():
            raise ValueError(f"refusing symlink SQLite file: {target}")
        if target.exists():
            os.chmod(target, 0o600)


def init_submit_queue_db(db_path: Path) -> None:
    """Create `submit_queue.sqlite` with `0o600` permissions, WAL mode, and schema."""
    if db_path.is_symlink():
        raise ValueError(f"refusing symlinked queue database: {db_path}")
    parent = db_path.parent
    if parent.is_symlink():
        raise ValueError(f"refusing symlinked queue directory: {parent}")
    parent.mkdir(parents=True, exist_ok=True)
    if not db_path.exists():
        fd = os.open(db_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
    elif not db_path.is_file():
        raise ValueError(f"queue database path is not a regular file: {db_path}")
    os.chmod(db_path, 0o600)

    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                submission_id TEXT NOT NULL UNIQUE,
                pmcid TEXT NOT NULL,
                pmid TEXT,
                doi TEXT,
                contributor TEXT NOT NULL,
                contributor_id INTEGER NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('queued', 'batched', 'merged', 'rejected')),
                files_json TEXT NOT NULL,
                file_hashes_json TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL,
                commit_sha TEXT,
                pr_number INTEGER,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                batched_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_submissions_status_id ON submissions(status, id);
            CREATE INDEX IF NOT EXISTS idx_submissions_pmcid_status ON submissions(pmcid, status);
            CREATE INDEX IF NOT EXISTS idx_submissions_contrib_status ON submissions(contributor_id, status);
            CREATE TABLE IF NOT EXISTS pending_pr_closes (
                pr_number INTEGER PRIMARY KEY,
                last_error TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS stalled_pr_alerts (
                pr_number INTEGER PRIMARY KEY,
                issue_number INTEGER,
                alerted_at TEXT NOT NULL
            );
            """
        )
        conn.commit()
    finally:
        conn.close()
    _ensure_secure_sqlite_permissions(db_path)


def _norm_optional_scalar(val: Any) -> str | None:
    if val is None or isinstance(val, (bool, dict, list)):
        return None
    s = str(val).strip()
    return s or None


def _norm_doi(doi: str | None) -> str | None:
    if not doi:
        return None
    cleaned = re.sub(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", doi.strip())
    return cleaned.lower() or None


class SubmitService:
    """Stateless-credential direct paper submission staging service backed by `submit_queue.sqlite`."""

    def __init__(
        self,
        *,
        queue_db_path: str | Path,
        repo_root: str | Path | None = None,
        token_verifier: TokenVerifier | None = None,
        paper_text_provider: PaperTextProvider | None = None,
        auth_cache_ttl_seconds: float = DEFAULT_AUTH_CACHE_TTL_SECONDS,
        negative_auth_cache_ttl_seconds: float = DEFAULT_NEGATIVE_AUTH_CACHE_TTL_SECONDS,
        auth_cache_max_size: int = DEFAULT_AUTH_CACHE_MAX_SIZE,
        auth_clock: Callable[[], float] = time.monotonic,
        fetch_paper_text: bool = True,
        verify_licence: bool = True,
        verify_sources: bool = True,
        max_active_papers_per_account: int = DEFAULT_MAX_ACTIVE_PAPERS_PER_ACCOUNT,
        max_active_bytes_per_account: int = DEFAULT_MAX_ACTIVE_BYTES_PER_ACCOUNT,
    ) -> None:
        self.queue_db_path = Path(queue_db_path)
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else find_repo_root()
        self._token_verifier: TokenVerifier = token_verifier or default_github_token_verifier
        self._paper_text_provider = paper_text_provider
        self._auth_cache = _TokenAuthCache(
            ttl_seconds=auth_cache_ttl_seconds,
            max_size=auth_cache_max_size,
            clock=auth_clock,
        )
        self._neg_auth_cache = _TokenAuthCache(
            ttl_seconds=negative_auth_cache_ttl_seconds,
            max_size=auth_cache_max_size,
            clock=auth_clock,
        )
        self.fetch_paper_text = bool(fetch_paper_text)
        if not self.fetch_paper_text and self._paper_text_provider is None:
            raise ValueError(
                "A4B_SUBMIT_FETCH_TEXT=0 (fetch_paper_text=False) cannot be used without a paper_text_provider"
            )
        self.verify_licence = bool(verify_licence)
        self.verify_sources = bool(verify_sources)
        self.max_active_papers_per_account = max(1, int(max_active_papers_per_account))
        self.max_active_bytes_per_account = max(1, int(max_active_bytes_per_account))
        self._db_lock = threading.Lock()
        init_submit_queue_db(self.queue_db_path)

    def authenticate(self, auth_header: str | None) -> tuple[int, str, str]:
        """Verify Bearer token via LRU caches or GitHub API. Returns `(user_id, login, raw_token)`."""
        token = _extract_bearer_token(auth_header)
        token_sha = _TokenAuthCache.hash_token(token)
        cached = self._auth_cache.get(token_sha)
        if cached is not None:
            return cached[0], cached[1], token
        if self._neg_auth_cache.get(token_sha) is not None:
            raise SubmitAuthError("invalid or unauthorized GitHub token")
        try:
            uid, login = self._token_verifier(token)
        except SubmitAuthError:
            self._neg_auth_cache.put(token_sha, 0, "")
            raise
        if isinstance(uid, bool) or not isinstance(uid, int) or uid < 1 or not isinstance(login, str) or not LOGIN_RE.fullmatch(login):
            self._neg_auth_cache.put(token_sha, 0, "")
            raise SubmitAuthError("invalid GitHub user identity")
        self._auth_cache.put(token_sha, uid, login)
        return uid, login, token

    def _validate_single_paper(
        self,
        index: int,
        item: Any,
        *,
        caller_login: str,
        caller_user_id: int,
        seen_pmcids: set[str],
        secret_token: str,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        errors: list[dict[str, Any]] = []

        def _err(pmcid_val: str | None, code: str, msg: str, strip_paths: tuple[str, ...] = ()) -> None:
            errors.append(
                {
                    "index": index,
                    "pmcid": pmcid_val,
                    "code": code,
                    "message": sanitize_message(msg, strip_prefixes=strip_paths, secret_token=secret_token),
                }
            )

        if not isinstance(item, dict):
            _err(None, "invalid_paper_object", "each item in 'papers' must be a JSON object")
            return None, errors

        pmcid = item.get("pmcid")
        if not isinstance(pmcid, str) or not PMCID_RE.fullmatch(pmcid):
            _err(None, "invalid_pmcid", "pmcid must match ^PMC[0-9]{1,12}$")
            return None, errors

        if pmcid in seen_pmcids:
            _err(pmcid, "duplicate_in_request", f"duplicate pmcid {pmcid} within the same request")
            return None, errors
        seen_pmcids.add(pmcid)

        raw_files = item.get("files")
        if not isinstance(raw_files, dict) or not raw_files:
            _err(pmcid, "invalid_files", "files must be a non-empty JSON mapping of relative filenames to UTF-8 text")
            return None, errors

        validated_files: dict[str, bytes] = {}
        file_texts: dict[str, str] = {}
        file_hashes: dict[str, str] = {}
        seen_lower_paths: set[str] = set()

        for raw_name, raw_content in raw_files.items():
            try:
                rel_name = _validate_rel_filename(raw_name)
            except ValueError as exc:
                _err(pmcid, "unsafe_filename", str(exc))
                continue
            low_rel = rel_name.lower()
            if low_rel in seen_lower_paths:
                _err(pmcid, "duplicate_filename", f"duplicate filename {rel_name!r}")
                continue
            seen_lower_paths.add(low_rel)

            if not isinstance(raw_content, str):
                _err(pmcid, "invalid_file_content", f"{rel_name}: file content must be a UTF-8 string")
                continue
            try:
                raw_bytes = raw_content.encode("utf-8", errors="strict")
            except UnicodeEncodeError:
                _err(pmcid, "invalid_file_content", f"{rel_name}: file content contains invalid Unicode surrogate")
                continue
            max_b = _max_bytes_for_rel(rel_name)
            if len(raw_bytes) > max_b:
                _err(pmcid, "file_too_large", f"{rel_name}: size {len(raw_bytes)} exceeds {max_b} byte limit")
                continue
            validated_files[rel_name] = raw_bytes
            file_texts[rel_name] = raw_content
            file_hashes[rel_name] = hashlib.sha256(raw_bytes).hexdigest()

        missing_req = sorted(REQUIRED_TOP_FILES - set(validated_files))
        if missing_req:
            _err(pmcid, "missing_required_files", f"missing required entry file(s): {', '.join(missing_req)}")

        if errors:
            return None, errors

        for lineno, line in enumerate(file_texts["paper.yaml"].splitlines(), 1):
            if len(line) > MAX_PAPER_YAML_LINE_CHARS:
                _err(
                    pmcid,
                    "invalid_paper_yaml",
                    f"paper.yaml:{lineno}: line length {len(line)} exceeds {MAX_PAPER_YAML_LINE_CHARS}-char limit",
                )
                return None, errors

        parsed_docs: dict[str, dict[str, Any]] = {}
        for rel_name in sorted(file_texts):
            doc, parse_err = _parse_strict_yaml_doc(file_texts[rel_name], rel_name)
            if parse_err is not None or doc is None:
                _err(pmcid, _yaml_error_code_for_rel(rel_name), parse_err or f"{rel_name}: must be a YAML mapping")
            else:
                parsed_docs[rel_name] = doc

        if errors:
            return None, errors

        paper_doc = parsed_docs["paper.yaml"]
        if paper_doc.get("paper_id") != pmcid or paper_doc.get("pmcid") != pmcid:
            _err(
                pmcid,
                "pmcid_mismatch",
                f"paper.yaml paper_id/pmcid must both match submitted pmcid {pmcid}",
            )
        if paper_doc.get("access_status") not in ALLOWED_ACCESS_STATUSES:
            _err(
                pmcid,
                "access_status_not_allowed",
                f"paper.yaml access_status must be one of {sorted(ALLOWED_ACCESS_STATUSES)}",
            )

        prov = paper_doc.get("provenance")
        if not isinstance(prov, dict):
            _err(pmcid, "missing_provenance", "paper.yaml must contain a provenance mapping")
        else:
            contrib = prov.get("contributor")
            if not isinstance(contrib, str) or contrib.lower() == "demo_seed" or contrib != caller_login:
                _err(
                    pmcid,
                    "contributor_mismatch",
                    "paper.yaml provenance.contributor must match authenticated GitHub login",
                )
            if "contributor_id" in prov and prov.get("contributor_id") is not None:
                cid = prov.get("contributor_id")
                if isinstance(cid, bool) or not isinstance(cid, int) or cid != caller_user_id:
                    _err(
                        pmcid,
                        "contributor_id_mismatch",
                        "paper.yaml provenance.contributor_id must match authenticated GitHub user id",
                    )

        if "data.yaml" in parsed_docs:
            data_doc = parsed_docs["data.yaml"]
            if data_doc.get("paper_id") != pmcid:
                _err(pmcid, "data_pmcid_mismatch", f"data.yaml paper_id must match {pmcid}")
            dprov = data_doc.get("provenance")
            if not isinstance(dprov, dict):
                _err(pmcid, "missing_data_provenance", "data.yaml must contain a provenance mapping")
            else:
                dcontrib = dprov.get("contributor")
                if not isinstance(dcontrib, str) or dcontrib.lower() != caller_login.lower():
                    _err(
                        pmcid,
                        "data_contributor_mismatch",
                        "data.yaml provenance.contributor must match authenticated GitHub login",
                    )
                dcid = dprov.get("contributor_id")
                if isinstance(dcid, bool) or not isinstance(dcid, int) or dcid != caller_user_id:
                    _err(
                        pmcid,
                        "data_contributor_id_mismatch",
                        "data.yaml provenance.contributor_id must match authenticated GitHub user id",
                    )

        gate_val = _load_gate_validation_module(self.repo_root)
        if isinstance(prov, dict):
            for msg in gate_val._cross_check_paper_provenance(
                validated_files["paper.yaml"],
                parsed_docs["paper.yaml"],
                label="paper.yaml",
            ):
                _err(pmcid, "paper_provenance_format", msg)
        if "data.yaml" in parsed_docs:
            for msg in gate_val._cross_check_data_provenance(
                validated_files["data.yaml"],
                parsed_docs["data.yaml"],
                label="data.yaml",
            ):
                _err(pmcid, "data_provenance_format", msg)

        docs_for_limits: dict[str, Any] = {
            "paper": parsed_docs["paper.yaml"],
            "experiments": parsed_docs["experiments.yaml"],
            "claims": parsed_docs["claims.yaml"],
        }
        if "data.yaml" in parsed_docs:
            docs_for_limits["data"] = parsed_docs["data.yaml"]
        cls_for_limits = gate_val.FileClassification(
            folder=f"papers/{pmcid[:7]}/{pmcid}",
            pmcid=pmcid,
            kind="new_with_data" if "data.yaml" in parsed_docs else "new",
        )
        for reason in gate_val.check_soft_limits(validated_files, docs_for_limits, classification=cls_for_limits):
            _err(pmcid, "soft_limit_exceeded", reason)

        if errors:
            return None, errors

        with tempfile.TemporaryDirectory(prefix="a4b_submit_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            entry_dir = tmp_path / "papers" / pmcid[:7] / pmcid
            entry_dir.mkdir(parents=True, mode=0o700)
            strip_paths = (str(tmp_path), str(tmp_path.resolve()), str(self.repo_root))

            try:
                for rel_name, data in sorted(validated_files.items()):
                    _write_staged_file(entry_dir, rel_name, data)
            except Exception as exc:
                _err(pmcid, "staging_error", str(exc), strip_paths)
                return None, errors

            text_file_path: Path | None = None
            fetch_arg = self.fetch_paper_text
            if self._paper_text_provider is not None:
                provided_text = self._paper_text_provider(pmcid)
                if isinstance(provided_text, str) and provided_text.strip():
                    text_file_path = tmp_path / f"{pmcid}_text.txt"
                    text_file_path.write_text(provided_text, encoding="utf-8")
                    fetch_arg = False
                elif self.fetch_paper_text:
                    _err(
                        pmcid,
                        "paper_text_unavailable",
                        "not checked: paper text could not be fetched",
                        strip_paths,
                    )
                    return None, errors

            check_res = check_paper_dir(
                entry_dir,
                text_file=text_file_path,
                fetch=fetch_arg,
                verify_licence=self.verify_licence,
                verify_sources=self.verify_sources,
                repo_root=self.repo_root,
            )
            for msg in check_res.get("errors") or []:
                _err(pmcid, "paper_check_failed", msg, strip_paths)

            try:
                leak_problems = _scan_staged_path_leaks(
                    entry_dir,
                    pmcid,
                    list(validated_files.keys()),
                    repo_root=self.repo_root,
                )
            except Exception as exc:
                _err(pmcid, "path_leak_check_error", f"path leak scan failed: {type(exc).__name__}", strip_paths)
            else:
                for msg in leak_problems:
                    _err(pmcid, "path_leak", msg, strip_paths)

            if errors:
                return None, errors

            canonical_hashes = json.dumps(file_hashes, sort_keys=True, separators=(",", ":"))
            payload_sha256 = hashlib.sha256(canonical_hashes.encode("utf-8")).hexdigest()
            return {
                "pmcid": pmcid,
                "pmid": _norm_optional_scalar(paper_doc.get("pmid")),
                "doi": _norm_doi(_norm_optional_scalar(paper_doc.get("doi"))),
                "contributor": caller_login,
                "contributor_id": caller_user_id,
                "files_json": json.dumps(file_texts, sort_keys=True, separators=(",", ":")),
                "file_hashes_json": canonical_hashes,
                "payload_sha256": payload_sha256,
            }, []

    def submit_payload(self, auth_header: str | None, raw_body: bytes) -> tuple[int, dict[str, Any]]:
        """Authenticate, validate, and atomically enqueue 1..5 papers. Returns `(status_code, json_payload)`."""
        caller_uid, caller_login, secret_token = self.authenticate(auth_header)
        return self.submit_authenticated_payload(caller_uid, caller_login, secret_token, raw_body)

    def submit_authenticated_payload(
        self,
        caller_uid: int,
        caller_login: str,
        secret_token: str,
        raw_body: bytes,
    ) -> tuple[int, dict[str, Any]]:
        """Validate and atomically enqueue 1..5 papers for an already-authenticated caller."""

        doc = parse_strict_json_bytes(raw_body)
        if not isinstance(doc, dict):
            return 422, {"errors": [{"index": None, "pmcid": None, "code": "invalid_body", "message": "body must be a JSON object"}]}
        papers = doc.get("papers")
        if not isinstance(papers, list) or not (MIN_PAPERS_PER_REQUEST <= len(papers) <= MAX_PAPERS_PER_REQUEST):
            return 422, {
                "errors": [
                    {
                        "index": None,
                        "pmcid": None,
                        "code": "invalid_papers_count",
                        "message": f"'papers' must be a list with {MIN_PAPERS_PER_REQUEST}..{MAX_PAPERS_PER_REQUEST} entries",
                    }
                ]
            }

        all_errors: list[dict[str, Any]] = []
        prepared: list[dict[str, Any]] = []
        seen_pmcids: set[str] = set()
        seen_pmids: set[str] = set()
        seen_dois: set[str] = set()

        for idx, item in enumerate(papers):
            rec, errs = self._validate_single_paper(
                idx,
                item,
                caller_login=caller_login,
                caller_user_id=caller_uid,
                seen_pmcids=seen_pmcids,
                secret_token=secret_token,
            )
            if errs:
                all_errors.extend(errs)
            elif rec is not None:
                if rec["pmid"] and rec["pmid"] in seen_pmids:
                    all_errors.append(
                        {
                            "index": idx,
                            "pmcid": rec["pmcid"],
                            "code": "duplicate_pmid_in_request",
                            "message": f"duplicate pmid {rec['pmid']} within the same request",
                        }
                    )
                    continue
                if rec["doi"] and rec["doi"] in seen_dois:
                    all_errors.append(
                        {
                            "index": idx,
                            "pmcid": rec["pmcid"],
                            "code": "duplicate_doi_in_request",
                            "message": f"duplicate doi {rec['doi']} within the same request",
                        }
                    )
                    continue
                if rec["pmid"]:
                    seen_pmids.add(rec["pmid"])
                if rec["doi"]:
                    seen_dois.add(rec["doi"])
                prepared.append(rec)

        if all_errors:
            return 422, {"errors": all_errors}

        now_iso = _utc_now_iso()
        with self._db_lock:
            init_submit_queue_db(self.queue_db_path)
            conn = sqlite3.connect(self.queue_db_path, timeout=5.0, isolation_level=None)
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("BEGIN IMMEDIATE")
                q_row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(files_json AS BLOB))), 0) "
                    "FROM submissions WHERE contributor_id = ? AND status IN ('queued', 'batched')",
                    (caller_uid,),
                ).fetchone()
                active_papers = int(q_row[0]) if q_row is not None else 0
                active_bytes = int(q_row[1]) if q_row is not None else 0
                incoming_papers = len(prepared)
                incoming_bytes = sum(len(rec["files_json"].encode("utf-8")) for rec in prepared)
                if active_papers + incoming_papers > self.max_active_papers_per_account:
                    conn.execute("ROLLBACK")
                    raise SubmitQuotaExceededError(
                        f"account active submission limit exceeded ({active_papers} + {incoming_papers} > {self.max_active_papers_per_account})"
                    )
                if active_bytes + incoming_bytes > self.max_active_bytes_per_account:
                    conn.execute("ROLLBACK")
                    raise SubmitQuotaExceededError(
                        f"account active submission byte limit exceeded ({active_bytes} + {incoming_bytes} > {self.max_active_bytes_per_account})"
                    )
                conflicts: list[dict[str, Any]] = []
                for idx, rec in enumerate(prepared):
                    row = conn.execute(
                        "SELECT submission_id, status FROM submissions WHERE pmcid = ? AND status IN ('queued', 'batched') LIMIT 1",
                        (rec["pmcid"],),
                    ).fetchone()
                    if row is not None:
                        conflicts.append(
                            {
                                "index": idx,
                                "pmcid": rec["pmcid"],
                                "code": "duplicate_queued",
                                "message": f"{rec['pmcid']} already has active submission {row[0]} (status={row[1]})",
                            }
                        )
                        continue
                    if rec["pmid"]:
                        row_p = conn.execute(
                            "SELECT submission_id, pmcid FROM submissions WHERE pmid = ? AND status IN ('queued', 'batched') LIMIT 1",
                            (rec["pmid"],),
                        ).fetchone()
                        if row_p is not None:
                            conflicts.append(
                                {
                                    "index": idx,
                                    "pmcid": rec["pmcid"],
                                    "code": "duplicate_queued_pmid",
                                    "message": f"pmid {rec['pmid']} already queued under {row_p[0]} ({row_p[1]})",
                                }
                            )
                            continue
                    if rec["doi"]:
                        row_d = conn.execute(
                            "SELECT submission_id, pmcid FROM submissions WHERE doi = ? AND status IN ('queued', 'batched') LIMIT 1",
                            (rec["doi"],),
                        ).fetchone()
                        if row_d is not None:
                            conflicts.append(
                                {
                                    "index": idx,
                                    "pmcid": rec["pmcid"],
                                    "code": "duplicate_queued_doi",
                                    "message": f"doi {rec['doi']} already queued under {row_d[0]} ({row_d[1]})",
                                }
                            )
                if conflicts:
                    conn.execute("ROLLBACK")
                    return 422, {"errors": conflicts}

                created_items: list[dict[str, str]] = []
                for rec in prepared:
                    sub_id = f"sub_{secrets.token_hex(12)}"
                    conn.execute(
                        """
                        INSERT INTO submissions (
                            submission_id, pmcid, pmid, doi, contributor, contributor_id,
                            status, files_json, file_hashes_json, payload_sha256,
                            commit_sha, pr_number, error, created_at, updated_at, batched_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, NULL, NULL, NULL, ?, ?, NULL)
                        """,
                        (
                            sub_id,
                            rec["pmcid"],
                            rec["pmid"],
                            rec["doi"],
                            rec["contributor"],
                            rec["contributor_id"],
                            rec["files_json"],
                            rec["file_hashes_json"],
                            rec["payload_sha256"],
                            now_iso,
                            now_iso,
                        ),
                    )
                    created_items.append({"submission_id": sub_id, "pmcid": rec["pmcid"], "status": "queued"})
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
                _ensure_secure_sqlite_permissions(self.queue_db_path)

        return 202, {"submissions": created_items}

    def get_submission_status(self, submission_id: str) -> dict[str, Any] | None:
        """Look up a single submission status by validated `submission_id`."""
        if not isinstance(submission_id, str) or not SUBMISSION_ID_RE.fullmatch(submission_id):
            raise ValueError("invalid submission_id")
        if not self.queue_db_path.exists():
            return None
        conn = sqlite3.connect(self.queue_db_path, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT submission_id, pmcid, contributor, status, commit_sha, pr_number, error
                FROM submissions
                WHERE submission_id = ?
                LIMIT 1
                """,
                (submission_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        raw_err = row["error"]
        clean_err = sanitize_message(raw_err, strip_prefixes=(str(self.repo_root),)) if isinstance(raw_err, str) else None
        return {
            "submission_id": str(row["submission_id"]),
            "pmcid": str(row["pmcid"]),
            "contributor": str(row["contributor"]),
            "status": str(row["status"]),
            "commit_sha": str(row["commit_sha"]) if row["commit_sha"] is not None else None,
            "pr_number": int(row["pr_number"]) if row["pr_number"] is not None else None,
            "error": clean_err,
        }


__all__ = [
    "DEFAULT_AUTH_CACHE_MAX_SIZE",
    "DEFAULT_AUTH_CACHE_TTL_SECONDS",
    "DEFAULT_AUTH_TIMEOUT_SECONDS",
    "DEFAULT_MAX_ACTIVE_BYTES_PER_ACCOUNT",
    "DEFAULT_MAX_ACTIVE_PAPERS_PER_ACCOUNT",
    "DEFAULT_NEGATIVE_AUTH_CACHE_TTL_SECONDS",
    "GITHUB_USER_URL",
    "MAX_PAPERS_PER_REQUEST",
    "MAX_SUBMIT_BODY_BYTES",
    "MIN_PAPERS_PER_REQUEST",
    "PMCID_RE",
    "SUBMISSION_ID_RE",
    "SUBMIT_USER_AGENT",
    "PaperTextProvider",
    "SubmitAuthError",
    "SubmitAuthUnavailableError",
    "SubmitBadRequestError",
    "SubmitPayloadTooLargeError",
    "SubmitQuotaExceededError",
    "SubmitService",
    "TokenVerifier",
    "check_paper_dir",
    "default_github_token_verifier",
    "init_submit_queue_db",
    "parse_strict_json_bytes",
    "sanitize_message",
]
