"""Client helper for `a4b submit-api` (`POST /api/v1/submit`)."""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import stat
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from a4b.paper_check_v02 import _NoAliasLoader
import yaml

DEFAULT_SUBMIT_API_URL = "https://agents4bio.com/api/v1/submit"
SUBMIT_API_USER_AGENT = "Python-urllib/3"
MAX_SUBMIT_BODY_BYTES = 2 * 1024 * 1024
MAX_PAPERS_PER_REQUEST = 5

PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ALLOWED_TOP_FILES = frozenset({"paper.yaml", "experiments.yaml", "claims.yaml", "data.yaml"})
REQUIRED_TOP_FILES = frozenset({"paper.yaml", "experiments.yaml", "claims.yaml"})
LOCALHOST_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_ANSI_ESC_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")


def sanitize_terminal_text(text: Any) -> str:
    """Strip ANSI escape sequences and control characters from server-supplied strings."""
    cleaned = _ANSI_ESC_RE.sub(" ", str(text))
    cleaned = "".join(
        " " if (ord(ch) < 32 or ord(ch) == 127 or (0x80 <= ord(ch) <= 0x9F)) else ch
        for ch in cleaned
    )
    return " ".join(cleaned.split())


def _sanitize_json_strings(obj: Any) -> Any:
    if isinstance(obj, str):
        return sanitize_terminal_text(obj)
    if isinstance(obj, list):
        return [_sanitize_json_strings(x) for x in obj]
    if isinstance(obj, dict):
        return {
            (sanitize_terminal_text(k) if isinstance(k, str) else k): _sanitize_json_strings(v)
            for k, v in obj.items()
        }
    return obj


class SubmitApiError(RuntimeError):
    """Raised when `a4b submit-api` staging, URL, auth, or HTTP request fails."""

    def __init__(self, message: str, *, status_code: int | None = None, detail: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise SubmitApiError(f"refusing unexpected HTTP redirect ({code})")


def validate_submit_url(url: str, *, allow_http_localhost: bool = False) -> str:
    """Require HTTPS URL unless `--allow-http-localhost` is set for `127.0.0.1`/`localhost`/`::1`."""
    if not isinstance(url, str) or not url.strip():
        raise SubmitApiError("submit URL must be a non-empty string")
    clean = url.strip()
    parsed = urllib.parse.urlsplit(clean)
    if parsed.username is not None or parsed.password is not None:
        raise SubmitApiError("submit URL must not contain embedded credentials")
    if parsed.fragment:
        raise SubmitApiError("submit URL must not contain a fragment")
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise SubmitApiError("submit URL is missing a hostname")
    if parsed.scheme == "https":
        return clean
    if parsed.scheme == "http":
        if not allow_http_localhost:
            raise SubmitApiError(
                "HTTP submit URL refused (HTTPS required; pass --allow-http-localhost only for local testing)"
            )
        if hostname not in LOCALHOST_NAMES:
            raise SubmitApiError(
                f"non-localhost HTTP submit URL refused ({hostname!r}); --allow-http-localhost permits only localhost/127.0.0.1"
            )
        return clean
    raise SubmitApiError(f"unsupported submit URL scheme {parsed.scheme!r}; expected https")


def resolve_submit_token(token_env: str | None = None) -> str:
    """Resolve submission Bearer token from environment variables (never argv); use a zero-scope token."""
    if token_env is not None:
        if not ENV_VAR_RE.fullmatch(token_env):
            raise SubmitApiError(f"invalid --token-env variable name: {token_env!r}")
        val = os.environ.get(token_env, "").strip()
        if not val:
            raise SubmitApiError(f"token environment variable {token_env} is unset or empty")
        return val
    for candidate in ("A4B_SUBMIT_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(candidate, "").strip()
        if val:
            return val
    raise SubmitApiError("missing submission token: set A4B_SUBMIT_TOKEN or GITHUB_TOKEN (or pass --token-env)")


def _read_regular_utf8(path: Path, label: str) -> str:
    if path.is_symlink():
        raise SubmitApiError(f"{label}: symbolic links are refused")
    try:
        fd = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
    except OSError as exc:
        raise SubmitApiError(f"{label}: cannot open regular file ({exc})") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SubmitApiError(f"{label}: not a regular file")
        if st.st_size > MAX_SUBMIT_BODY_BYTES:
            raise SubmitApiError(f"{label}: file exceeds {MAX_SUBMIT_BODY_BYTES} byte limit")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            raw = fh.read(MAX_SUBMIT_BODY_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_SUBMIT_BODY_BYTES:
        raise SubmitApiError(f"{label}: file exceeds {MAX_SUBMIT_BODY_BYTES} byte limit")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise SubmitApiError(f"{label}: must be valid UTF-8 ({exc})") from exc


def stage_paper_dir(paper_dir: str | Path) -> dict[str, Any]:
    """Read and validate a paper directory into `{'pmcid': ..., 'files': {rel: text}}`."""
    pdir = Path(paper_dir)
    if pdir.is_symlink():
        raise SubmitApiError(f"{pdir}: paper directory must not be a symbolic link")
    if not pdir.is_dir():
        raise SubmitApiError(f"{pdir}: paper directory not found")

    files: dict[str, str] = {}
    for child in sorted(pdir.iterdir()):
        name = child.name
        if child.is_symlink():
            raise SubmitApiError(f"{name}: symbolic links are refused in paper directory")
        if name in ALLOWED_TOP_FILES:
            files[name] = _read_regular_utf8(child, name)
        else:
            raise SubmitApiError(f"{name}: unexpected file or directory in paper folder")

    missing = sorted(REQUIRED_TOP_FILES - set(files))
    if missing:
        raise SubmitApiError(f"{pdir}: missing required file(s): {', '.join(missing)}")

    try:
        paper_doc = yaml.load(files["paper.yaml"], Loader=_NoAliasLoader)
    except Exception as exc:
        raise SubmitApiError(f"paper.yaml: invalid YAML ({exc})") from exc
    if not isinstance(paper_doc, dict):
        raise SubmitApiError("paper.yaml: must be a YAML mapping")
    pmcid = paper_doc.get("pmcid") or paper_doc.get("paper_id")
    if not isinstance(pmcid, str) or not PMCID_RE.fullmatch(pmcid):
        raise SubmitApiError(f"paper.yaml: pmcid must match ^PMC[0-9]{{1,12}}$, got {pmcid!r}")
    if paper_doc.get("paper_id") != pmcid:
        raise SubmitApiError(f"paper.yaml: paper_id {paper_doc.get('paper_id')!r} != pmcid {pmcid!r}")
    if pdir.name.startswith("PMC") and pdir.name != pmcid:
        raise SubmitApiError(f"paper directory {pdir.name!r} does not match paper.yaml pmcid {pmcid!r}")

    return {"pmcid": pmcid, "files": files}


def submit_api_dirs(
    paper_dirs: list[str | Path],
    *,
    url: str | None = None,
    allow_http_localhost: bool = False,
    token_env: str | None = None,
    timeout: float = 120.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Stage 1..5 paper directories and POST to `/api/v1/submit`."""
    raw_url = url if url is not None else os.environ.get("A4B_SUBMIT_URL", DEFAULT_SUBMIT_API_URL)
    clean_url = validate_submit_url(raw_url, allow_http_localhost=allow_http_localhost)
    if not (1 <= len(paper_dirs) <= MAX_PAPERS_PER_REQUEST):
        raise SubmitApiError(f"expected 1..{MAX_PAPERS_PER_REQUEST} paper directories, got {len(paper_dirs)}")

    staged = [stage_paper_dir(p) for p in paper_dirs]
    body_bytes = json.dumps({"papers": staged}, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    if len(body_bytes) > MAX_SUBMIT_BODY_BYTES:
        raise SubmitApiError(
            f"staged request payload ({len(body_bytes)} bytes) exceeds {MAX_SUBMIT_BODY_BYTES} byte limit"
        )

    if dry_run:
        return {
            "dry_run": True,
            "url": clean_url,
            "papers": [item["pmcid"] for item in staged],
            "body_bytes": len(body_bytes),
        }

    token = resolve_submit_token(token_env)
    req = urllib.request.Request(
        clean_url,
        data=body_bytes,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": SUBMIT_API_USER_AGENT,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )
    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            status = int(getattr(resp, "status", 200))
            resp_bytes = resp.read(MAX_SUBMIT_BODY_BYTES + 1)
    except urllib.error.HTTPError as exc:
        err_raw = exc.read(64 * 1024).decode("utf-8", errors="replace")
        safe_err = sanitize_terminal_text(err_raw)[:300]
        detail: Any = safe_err
        try:
            detail = _sanitize_json_strings(json.loads(err_raw))
        except Exception:
            pass
        raise SubmitApiError(
            f"submit API returned HTTP {exc.code}: {safe_err}",
            status_code=int(exc.code),
            detail=detail,
        ) from None
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise SubmitApiError(f"submit API request failed: {sanitize_terminal_text(exc)}") from None

    if status not in (200, 201, 202):
        raise SubmitApiError(f"unexpected HTTP status {status} from submit API", status_code=status)
    try:
        doc = json.loads(resp_bytes.decode("utf-8"))
    except Exception as exc:
        raise SubmitApiError(f"invalid JSON response from submit API: {sanitize_terminal_text(exc)}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("submissions"), list):
        raise SubmitApiError("submit API response missing 'submissions' list")
    return _sanitize_json_strings(doc)


__all__ = [
    "DEFAULT_SUBMIT_API_URL",
    "MAX_PAPERS_PER_REQUEST",
    "MAX_SUBMIT_BODY_BYTES",
    "SUBMIT_API_USER_AGENT",
    "SubmitApiError",
    "resolve_submit_token",
    "sanitize_terminal_text",
    "stage_paper_dir",
    "submit_api_dirs",
    "validate_submit_url",
]
