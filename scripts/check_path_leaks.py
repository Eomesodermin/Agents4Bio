#!/usr/bin/env python3
"""Scan repository files for local/cluster filesystem paths, hostnames, emails, and blocked terms.

Zero-dependency guard that checks tracked files (or explicit paths) without embedding
any real person, lab, account, cluster, or institution strings.

Capabilities:
- Scans tracked file/directory names, symlink targets, regular UTF-8 text files,
  BOM-marked UTF-16/UTF-32 text files, and stdlib-decompressable text streams
  (gzip, bzip2, xz/lzma, and RFC 1950 zlib streams).
- Inspects magic bytes and strict UTF-8 / control-byte cleanliness across the entire
  file so binary archives, images, serialized objects, nested compressed streams, and
  undecodable or NUL-containing payloads are never silently decoded with replacement
  characters or counted in scanned_count. Unlisted skipped files fail by default
  (--fail-on-unlisted-skips; opt out only via --allow-unlisted-skips).
- Normalizes ANSI CSI escape sequences, C/JSON escape sequences, unicode/hex/octal
  escapes, HTML entities, percent-encoding (up to 5 rounds), fullwidth/math slashes,
  zero-width characters, backslash paths, and line-wrapped continuations.
- Matches caller-supplied blocked terms (--blocked-names-file or A4B_BLOCKED_TERMS)
  with strict input validation and startup self-testing, whole-word/phrase matching
  (including "Last, First" normalization and multi-line wraps), and redacts blocked
  terms across all emitted hit snippets, file paths, skip notices, and errors.
- Audits every allowlisted line hit explicitly in output and summary, fails on stale
  allowlist entries in full --git scans, pins expected_skips by exact path + sha256,
  and supports --base-ref to block PR self-allowlisting or guard/workflow tampering.
"""
from __future__ import annotations

import argparse
import bz2
import gzip
import hashlib
import html
import io
import json
import lzma
import os
import re
import subprocess
import sys
import unicodedata
import urllib.parse
import zlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterator

BINARY_EXTENSIONS = frozenset(
    {
        ".7z",
        ".avi",
        ".bam",
        ".bcf",
        ".bin",
        ".class",
        ".db",
        ".dll",
        ".doc",
        ".docx",
        ".dylib",
        ".exe",
        ".feather",
        ".gif",
        ".h5",
        ".h5ad",
        ".ico",
        ".jar",
        ".jpeg",
        ".jpg",
        ".lz4",
        ".mp3",
        ".mp4",
        ".npy",
        ".npz",
        ".o",
        ".ogg",
        ".parquet",
        ".pdf",
        ".pkl",
        ".pickle",
        ".png",
        ".ppt",
        ".pptx",
        ".pyc",
        ".pyo",
        ".rar",
        ".rda",
        ".rdata",
        ".rds",
        ".so",
        ".sqlite",
        ".sqlite3",
        ".tar",
        ".tif",
        ".tiff",
        ".wasm",
        ".wav",
        ".webp",
        ".whl",
        ".xls",
        ".xlsx",
        ".z",
        ".zip",
        ".zst",
    }
)

_GZIP_MAGIC = b"\x1f\x8b"
_XZ_MAGIC = b"\xfd7zXZ\x00"
_BZ2_BLOCK_MAGICS = (b"\x31\x41\x59\x26\x53\x59", b"\x17\x72\x45\x38\x50\x90")
_MAX_DECOMPRESS_BYTES = 256 * 1024 * 1024
_MAX_ZLIB_PROBE_BYTES = 16 * 1024 * 1024

_BINARY_MAGIC_REASONS: tuple[tuple[bytes, str], ...] = (
    (b"%PDF-", "binary content (PDF)"),
    (b"\x89PNG\r\n\x1a\n", "binary content (PNG)"),
    (b"\xff\xd8\xff", "binary content (JPEG)"),
    (b"GIF87a", "binary content (GIF)"),
    (b"GIF89a", "binary content (GIF)"),
    (b"PK\x03\x04", "binary archive (ZIP)"),
    (b"PK\x05\x06", "binary archive (ZIP)"),
    (b"PK\x07\x08", "binary archive (ZIP)"),
    (b"7z\xbc\xaf\x27\x1c", "binary archive (7z)"),
    (b"\x04\x22\x4d\x18", "binary archive (lz4)"),
    (b"\x1f\x9d", "binary archive (compress .Z)"),
    (b"\x1f\xa0", "binary archive (compress .Z)"),
    (b"Rar!\x1a\x07\x00", "binary archive (RAR)"),
    (b"Rar!\x1a\x07\x01\x00", "binary archive (RAR)"),
    (b"\x28\xb5\x2f\xfd", "binary archive (zstd)"),
    (b"II*\x00", "binary content (TIFF)"),
    (b"MM\x00*", "binary content (TIFF)"),
    (b"II+\x00", "binary content (TIFF)"),
    (b"MM\x00+", "binary content (TIFF)"),
    (b"\x80\x02", "binary content (Python pickle)"),
    (b"\x80\x03", "binary content (Python pickle)"),
    (b"\x80\x04", "binary content (Python pickle)"),
    (b"\x80\x05", "binary content (Python pickle)"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "binary content (OLE2 document)"),
    (b"\x7fELF", "binary content (ELF)"),
    (b"\xfe\xed\xfa\xce", "binary content (Mach-O)"),
    (b"\xfe\xed\xfa\xcf", "binary content (Mach-O)"),
    (b"\xce\xfa\xed\xfe", "binary content (Mach-O)"),
    (b"\xcf\xfa\xed\xfe", "binary content (Mach-O)"),
    (b"\xca\xfe\xba\xbe", "binary content (Mach-O)"),
    (b"PAR1", "binary content (Parquet)"),
    (b"ARROW1\x00\x00", "binary content (Arrow)"),
    (b"FEA1", "binary content (Feather)"),
    (b"\x89HDF\r\n\x1a\n", "binary content (HDF5)"),
    (b"SQLite format 3\x00", "binary content (SQLite)"),
    (b"\x93NUMPY", "binary content (NumPy)"),
    (b"RDX2\n", "binary content (RData)"),
    (b"RDX3\n", "binary content (RData)"),
    (b"RDA2\n", "binary content (RData)"),
    (b"RDA3\n", "binary content (RData)"),
    (b"BAM\x01", "binary content (BAM)"),
    (b"BCF\x02", "binary content (BCF)"),
    (b"\x00asm", "binary content (Wasm)"),
    (b"wOF2", "binary content (WOFF2 font)"),
    (b"wOFF", "binary content (WOFF font)"),
)

PROTECTED_GUARD_PATHS: tuple[str, ...] = (
    "scripts/check_path_leaks.py",
    "scripts/path_leak_allowlist.json",
    ".github/workflows/ci.yml",
)

ALLOWLISTED_HOME_USERS = frozenset({"app", "appuser", "runner", "user", "username", "your_user"})
ALLOWLISTED_SCRATCH_USERS = frozenset({"your_user"})
ALLOWLISTED_TMP_DIRS = frozenset({"a4b", "example", "demo"})
ALLOWLISTED_BARE_HOME_WORDS = frozenset({"page", "pages", "dir", "directory"})
ALLOWLISTED_BARE_ROOT_WORDS = frozenset({"node", "nodes", "ca", "cert"})
ALLOWLISTED_TILDE_FILES = frozenset(
    {
        ".bashrc",
        ".bash_profile",
        ".zshrc",
        ".zprofile",
        ".profile",
        ".gitconfig",
        ".vimrc",
        ".inputrc",
    }
)
ALLOWLISTED_GIT_SSH = frozenset(
    {
        "git@github.com",
        "git@gitlab.com",
        "git@bitbucket.org",
        "git@codeberg.org",
    }
)
ALLOWLISTED_DOC_SSH_USERS = frozenset({"user", "username", "your_user", "git"})
ALLOWLISTED_DOC_DOMAINS = ("example.com", "example.org", "example.net")

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;:?]*[A-Za-z]")
_URL_CONTEXT_RE = re.compile(r"(?i)(?:https?|ftp|rsync)://[^\s\"'<>()\[\],;]*$")
_HTTP_METHOD_PREFIX_RE = re.compile(r"(?:^|\s)(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+$")
_CORRESPONDING_AUTHOR_RE = re.compile(r'"corresponding_author"\s*:\s*"[^"]*$', re.IGNORECASE)
_ZERO_WIDTH_RE = re.compile(r"[\u00ad\u200b\u200c\u200d\u200e\u200f\u2060\ufeff]")
_SLASH_HOMOGLYPH_RE = re.compile(r"[\uff0f\u2044\u2215]")
_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})|\\U([0-9a-fA-F]{8})")
_NAMED_UNICODE_RE = re.compile(r"\\N\{([A-Za-z0-9 _-]+)\}")
_HEX_ESCAPE_RE = re.compile(r"\\x([0-9a-fA-F]{2})")
_OCTAL_ESCAPE_RE = re.compile(r"\\([0-1][0-7]{2})")
_BACKSLASH_N_CLUSTER_RE = re.compile(
    r"(?i)" + r"\\n\\" + "(" + "|".join(("groups", "scratch")) + r")\b"
)
_C_ESCAPE_RE = re.compile(r'\\([tnr"\'])')
_MULTI_SLASH_RE = re.compile(r"(?<!:)/{2,}")
_NEEDS_NORM_RE = re.compile(
    r'\\[^"\']|[&%\x1b\u00ad\u200b-\u200f\u2060\ufeff\uff0f\uff3c\u2044\u2215]|/{2,}|/\./'
)
_CTRL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f]")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_LINE_CONT_PREFIX_RE = re.compile(r"^\s*(?:[#>*;-]+|//+)\s*")
_MD_EMPHASIS_RE = re.compile(r"(?<=\w)\*{1,3}|\*{1,3}(?=\w)")

_C_ESCAPE_MAP = {
    "t": "\t",
    "n": "\n",
    "r": "\r",
    '"': '"',
    "'": "'",
}

LOCAL_MOUNT_NAMES: tuple[str, ...] = (
    "scratch",
    "mnt",
    "volumes",
    "work",
    "proj",
    "project",
    "projects",
    "cluster",
    "data",
    "media",
)


def _build_slash_pattern() -> re.Pattern[str]:
    sep = "/"
    seg = r"[A-Za-z0-9._-]+"
    n_core = "|".join(("groups", "scratch"))

    posix_n_mount = (
        "(?:"
        + sep
        + "n"
        + sep
        + f"(?:{n_core})"
        + sep
        + seg
        + "|"
        + r"(?<![A-Za-z0-9._-])"
        + sep
        + "n"
        + sep
        + f"(?:{n_core})(?![A-Za-z0-9_-])"
        + "|"
        + r"(?<![A-Za-z0-9])"
        + sep
        + "n"
        + sep
        + r"[A-Za-z0-9._-]{2,}"
        + sep
        + seg
        + ")"
    )

    nested_parts = (
        sep + "private" + sep + "var" + sep + "folders" + f"(?:{sep}{seg})?",
        sep + "private" + sep + "tmp" + sep + seg,
        sep + "System" + sep + "Volumes" + sep + "Data" + sep + "Users" + sep + seg,
        sep + "(?:gpfs|lustre|global|afs|nfs)" + sep + seg + sep + seg,
        sep + "(?:export|shared)" + sep + r"(?:home\d*|users|scratch\d*|data\d*)" + sep + seg,
        sep + "net" + sep + seg + sep + r"(?:home\d*|users|scratch\d*|groups|data\d*)" + sep + seg,
        sep + "var" + sep + "tmp" + sep + seg,
        sep + "dev" + sep + "shm" + sep + seg,
        sep + "(?:var" + sep + ")?run" + sep + "user" + sep + r"\d+(?:" + sep + seg + ")?",
    )
    posix_nested_mount = "(?:" + "|".join(nested_parts) + ")"

    home_roots = r"(?:home\d*|users)"
    posix_user_home = (
        "(?:"
        + sep
        + home_roots
        + sep
        + seg
        + sep
        + seg
        + "|"
        + r"(?:(?<![A-Za-z0-9._-])|(?<=-[IL]))"
        + sep
        + home_roots
        + sep
        + seg
        + ")"
    )
    posix_root_home = r"(?<![A-Za-z0-9._-])" + sep + "root" + sep + seg

    numbered_mounts = "|".join(
        f"{m}\\d*" if m in {"scratch", "data", "project", "projects", "work", "cluster"} else m
        for m in LOCAL_MOUNT_NAMES
    )
    posix_local_mount = (
        "(?:"
        + r"(?:(?<![A-Za-z0-9._-])|(?<=-[IL]))"
        + sep
        + f"(?:{numbered_mounts})"
        + sep
        + seg
        + sep
        + seg
        + "|"
        + r"(?<![A-Za-z0-9._-])"
        + sep
        + "tmp"
        + sep
        + "(?:"
        + r"(?:pytest-of-|slurm[-_](?:job[-_])?|tmux-)"
        + seg
        + "|"
        + seg
        + sep
        + seg
        + ")"
        + ")"
    )

    macos_var_folders = (
        r"(?<![A-Za-z0-9._-])" + sep + "var" + sep + "folders" + f"(?:{sep}{seg})?"
    )

    named_rules = (
        ("posix_n_mount", posix_n_mount),
        ("posix_nested_mount", posix_nested_mount),
        ("posix_user_home", posix_user_home),
        ("posix_root_home", posix_root_home),
        ("posix_local_mount", posix_local_mount),
        ("macos_var_folders", macos_var_folders),
    )
    combined = "|".join(f"(?P<{name}>{expr})" for name, expr in named_rules)
    return re.compile(combined, re.IGNORECASE)


SLASH_PATH_RE = _build_slash_pattern()
_WIN_SEP = r"(?:\\\\|\\|/)"
WINDOWS_USERS_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])[A-Za-z]:"
    + _WIN_SEP
    + r"(?:users|documents and settings)"
    + _WIN_SEP
    + r"[A-Za-z0-9._-]+"
    + r"|%(?:USERPROFILE|HOMEPATH|APPDATA|LOCALAPPDATA)%"
    + _WIN_SEP
    + r"[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
UNC_PATH_RE = re.compile(
    r"(?<![:\\])" + r"\\" + r"\\" + r"[A-Za-z0-9._-]+" + r"\\" + r"[A-Za-z0-9._-]+" + r"\\" + r"[A-Za-z0-9._-]+"
)
TILDE_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9._-])~" + "/" + r"(?=[A-Za-z0-9._-]*[A-Za-z])[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*"
)
TILDE_USER_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9._-])~[A-Za-z_][A-Za-z0-9._-]*" + "/" + r"[A-Za-z0-9._-]+"
    r"|(?:(?<=\bcd\s)|(?<=\bHOME=))~[A-Za-z_][A-Za-z0-9._-]{2,}\b"
    r")"
)
EXPANDUSER_RE = re.compile(
    r"""expanduser\(\s*["']~[A-Za-z0-9._-]*["']\s*\)\s*\+\s*["']/[A-Za-z0-9._-]+"""
)
DOLLAR_HOME_RE = re.compile(
    r"(?:\$(?:HOME|USERPROFILE)|\$\{(?:HOME|USERPROFILE)\})" + "/" + r"[A-Za-z0-9._-]+",
    re.IGNORECASE,
)
SBATCH_ACCOUNT_RE = re.compile(
    r"^\s*#SBATCH\s+(?:--account|--mail-user|-A)(?:=|\s+)\S+",
    re.IGNORECASE,
)
SSH_CMD_RE = re.compile(
    r"(?:\b(?:ssh|scp|sftp)\s+(?:-[A-Za-z0-9]+\s+)*[A-Za-z0-9._-]+@[A-Za-z0-9._-]+"
    r"|\[[A-Za-z0-9._-]+@(?:login|compute|headnode|hpc|node|cluster)[A-Za-z0-9._-]*\s+[^\]]*\][\$#])",
    re.IGNORECASE,
)
EMAIL_OR_SSH_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b",
    re.IGNORECASE,
)
# Linear-time O(N) dotted hostname scanner (zero nested quantifiers, immune to ReDoS).
_HOST_HINT_RE = re.compile(r"\.(?:rc\.|[a-z0-9-]*edu\b)", re.IGNORECASE)
_DOTTED_HOST_RE = re.compile(r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\b")
_CLUSTER_LABEL_RE = re.compile(
    r"^(?:login\d*|cluster\d*|hpc\d*|compute\d*|slurm\d*|transfer\d*|dtn\d*|headnode\d*|gateway\d*|ood\d*|ondemand\d*|rc)$",
    re.IGNORECASE,
)

_RULE_LABELS = {
    "posix_n_mount": "posix-n-mount",
    "posix_nested_mount": "posix-nested-mount",
    "posix_user_home": "posix-user-home",
    "posix_root_home": "posix-root-home",
    "posix_local_mount": "posix-local-mount",
    "macos_var_folders": "macos-var-folders",
}


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    rule: str
    match: str


@dataclass(frozen=True)
class SkippedFile:
    path: str
    reason: str


@dataclass(frozen=True)
class ScanError:
    path: str
    error: str


@dataclass(frozen=True)
class AllowlistedLineHit:
    path: str
    line: int
    sha256: str


@dataclass(frozen=True)
class ExpectedSkipSpec:
    sha256: str
    symlink: bool = False


@dataclass(frozen=True)
class Allowlist:
    allowed_lines: frozenset[tuple[str, str]] = field(default_factory=frozenset)
    expected_skips: dict[str, ExpectedSkipSpec] = field(default_factory=dict)


def _safe_display_str(raw: str) -> str:
    return raw.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="backslashreplace")


def _norm_candidate_path(raw: str) -> str:
    norm = raw.replace("\\", "/")
    if norm.startswith("./"):
        norm = norm[2:]
    return norm


def _validate_allowlist_rel_path(raw: str, source_desc: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"allowlist entry missing valid path in {source_desc}")
    if "\\" in raw:
        raise ValueError(f"allowlist path must use forward slashes, got {raw!r} in {source_desc}")
    if raw.startswith("/"):
        raise ValueError(f"allowlist path must be repo-relative, got {raw!r} in {source_desc}")
    norm = raw[2:] if raw.startswith("./") else raw
    parts = norm.split("/")
    if not norm or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"allowlist path contains invalid segment in {raw!r} ({source_desc})")
    return norm


def _parse_allowlist_json(raw_text: str, source_desc: str) -> Allowlist:
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in allowlist file {source_desc}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"allowlist file must contain a JSON object: {source_desc}")

    allowed_top_keys = {"version", "allowed_lines", "expected_skips"}
    unknown_keys = set(data.keys()) - allowed_top_keys
    if unknown_keys:
        raise ValueError(
            f"unknown top-level key(s) {sorted(unknown_keys)!r} in {source_desc}; "
            f"expected only {sorted(allowed_top_keys)!r}"
        )

    lines_set: set[tuple[str, str]] = set()
    raw_lines = data.get("allowed_lines", [])
    if not isinstance(raw_lines, list):
        raise ValueError(f"allowed_lines must be a list in {source_desc}")
    for entry in raw_lines:
        if not isinstance(entry, dict):
            raise ValueError(f"each allowed_lines entry must be an object in {source_desc}")
        extra = set(entry.keys()) - {"path", "sha256", "reason"}
        if extra:
            raise ValueError(f"unknown keys {sorted(extra)!r} in allowed_lines entry in {source_desc}")
        rel = _validate_allowlist_rel_path(entry.get("path"), source_desc)
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not _SHA256_HEX_RE.match(digest.lower()):
            raise ValueError(f"allowed_lines entry for {rel!r} must have a 64-hex sha256 in {source_desc}")
        lines_set.add((rel, digest.lower()))

    skips_map: dict[str, ExpectedSkipSpec] = {}
    raw_skips = data.get("expected_skips", [])
    if not isinstance(raw_skips, list):
        raise ValueError(f"expected_skips must be a list in {source_desc}")
    for entry in raw_skips:
        if not isinstance(entry, dict):
            raise ValueError(f"each expected_skips entry must be an object in {source_desc}")
        extra = set(entry.keys()) - {"path", "sha256", "symlink", "reason"}
        if extra:
            raise ValueError(f"unknown keys {sorted(extra)!r} in expected_skips entry in {source_desc}")
        rel = _validate_allowlist_rel_path(entry.get("path"), source_desc)
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not _SHA256_HEX_RE.match(digest.lower()):
            raise ValueError(f"expected_skips entry for {rel!r} must have a 64-hex sha256 in {source_desc}")
        is_symlink = entry.get("symlink", False)
        if not isinstance(is_symlink, bool):
            raise ValueError(f"expected_skips 'symlink' must be a boolean for {rel!r} in {source_desc}")
        if rel in skips_map:
            raise ValueError(f"duplicate expected_skips path {rel!r} in {source_desc}")
        skips_map[rel] = ExpectedSkipSpec(sha256=digest.lower(), symlink=is_symlink)

    return Allowlist(
        allowed_lines=frozenset(lines_set),
        expected_skips=skips_map,
    )


def load_allowlist(allowlist_file: Path | None, repo_root: Path) -> Allowlist:
    """Load tamper-evident verbatim-line and sha256-pinned expected-skip allowlist."""
    path: Path | None
    if allowlist_file is not None:
        if not allowlist_file.is_file():
            raise FileNotFoundError(f"allowlist file does not exist: {allowlist_file}")
        path = allowlist_file
    else:
        default_path = repo_root / "scripts" / "path_leak_allowlist.json"
        path = default_path if default_path.is_file() else None

    if path is None:
        return Allowlist()

    return _parse_allowlist_json(path.read_text(encoding="utf-8"), str(path))


def _git_object_exists(repo_root: Path, spec: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "-e", spec],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def _is_stdlib_shadow_script(rel: str) -> bool:
    parts = rel.split("/")
    if len(parts) == 2 and parts[0] == "scripts" and parts[1].endswith(".py"):
        return Path(parts[1]).stem in sys.stdlib_module_names
    if len(parts) == 3 and parts[0] == "scripts" and parts[2] == "__init__.py":
        return parts[1] in sys.stdlib_module_names
    return False


def _resolve_base_ref_guard(
    repo_root: Path,
    base_ref: str,
    working_allowlist: Allowlist,
    *,
    allow_guard_changes: bool,
    explicit_allowlist_file: Path | None,
    blocked_re: re.Pattern[str] | None = None,
) -> tuple[Allowlist, list[ScanError], str | None]:
    """Validate working tree against trusted --base-ref and return active allowlist."""
    verify = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", f"{base_ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if verify.returncode != 0:
        err = verify.stderr.strip() or "unknown git revision"
        raise ValueError(f"--base-ref {base_ref!r} could not be resolved in {repo_root}: {err}")

    guard_errors: list[ScanError] = []
    if explicit_allowlist_file is not None and not allow_guard_changes:
        guard_errors.append(
            ScanError(
                path=str(explicit_allowlist_file),
                error="--allowlist-file cannot override --base-ref without --allow-guard-changes",
            )
        )

    base_has_guard = _git_object_exists(repo_root, f"{base_ref}:scripts/check_path_leaks.py")
    base_has_allowlist = _git_object_exists(repo_root, f"{base_ref}:scripts/path_leak_allowlist.json")

    if not base_has_guard and not base_has_allowlist:
        notice = (
            f"base ref {base_ref} predates scripts/check_path_leaks.py; "
            "using working-tree guard and allowlist for initial bootstrap"
        )
        return working_allowlist, guard_errors, notice

    active_allowlist = working_allowlist
    if base_has_allowlist:
        show_proc = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"{base_ref}:scripts/path_leak_allowlist.json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if show_proc.returncode != 0:
            raise RuntimeError(
                f"failed reading {base_ref}:scripts/path_leak_allowlist.json: {show_proc.stderr.strip()}"
            )
        base_allowlist = _parse_allowlist_json(
            show_proc.stdout,
            f"{base_ref}:scripts/path_leak_allowlist.json",
        )
        if not allow_guard_changes:
            active_allowlist = base_allowlist
            added_lines = working_allowlist.allowed_lines - base_allowlist.allowed_lines
            changed_skips = [
                rel
                for rel, spec in working_allowlist.expected_skips.items()
                if base_allowlist.expected_skips.get(rel) != spec
            ]
            if added_lines or changed_skips:
                guard_errors.append(
                    ScanError(
                        path="scripts/path_leak_allowlist.json",
                        error=(
                            f"allowlist modified relative to {base_ref} "
                            f"(added_lines={len(added_lines)}, changed_skips={len(changed_skips)}); "
                            "requires owner review (--allow-guard-changes)"
                        ),
                    )
                )

    if base_has_guard and not allow_guard_changes:
        diff_proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "diff",
                "-z",
                "--name-status",
                "--no-renames",
                base_ref,
            ],
            capture_output=True,
            check=False,
        )
        if diff_proc.returncode != 0:
            err_txt = diff_proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git diff against {base_ref} failed: {err_txt}")
        tokens = diff_proc.stdout.decode("utf-8", errors="surrogateescape").split("\0")
        changed_protected: set[str] = set()
        idx = 0
        while idx + 1 < len(tokens) and tokens[idx]:
            status = tokens[idx]
            rel = tokens[idx + 1]
            idx += 2
            if rel == "scripts/path_leak_allowlist.json":
                continue
            if rel in PROTECTED_GUARD_PATHS or rel.startswith(".github/"):
                changed_protected.add(rel)
            elif status != "D" and _is_stdlib_shadow_script(rel):
                changed_protected.add(rel)
        for rel in sorted(changed_protected):
            guard_errors.append(
                ScanError(
                    path=_redact_path(rel, blocked_re),
                    error=(
                        f"protected guard/workflow file modified relative to {base_ref}; "
                        "requires owner review (--allow-guard-changes)"
                    ),
                )
            )

    return active_allowlist, guard_errors, None


def _candidate_allowlist_keys(path: Path, display_path: str, repo_root: Path | None) -> tuple[str, ...]:
    keys = [_norm_candidate_path(display_path)]
    if repo_root is not None:
        try:
            rel = path.resolve().relative_to(repo_root.resolve()).as_posix()
            if rel not in keys:
                keys.append(rel)
        except ValueError:
            pass
    return tuple(keys)


def _parse_terms_text(raw: str, source_desc: str = "blocked terms") -> list[str]:
    if raw.startswith("\ufeff"):
        raw = raw[1:]
    terms: list[str] = []
    seen: set[str] = set()

    def _add(term_str: str) -> None:
        collapsed = " ".join(term_str.split())
        if not collapsed:
            raise ValueError(f"empty blocked term entry in {source_desc}")
        key = collapsed.lower()
        if key not in seen:
            seen.add(key)
            terms.append(collapsed)

    for lineno, raw_line in enumerate(raw.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "#" in stripped:
            raise ValueError(
                f"inline '#' comment not allowed on term line {lineno} in {source_desc}; "
                "put comments on their own '#' line"
            )
        if any(ch in stripped for ch in ('"', "'", "`", ";", ":", "=")):
            raise ValueError(
                f"malformed syntax (quotes, semicolon, colon, or '=') on line {lineno} in {source_desc}"
            )
        if stripped.startswith("- ") or stripped.startswith("* ") or stripped in {"-", "*"}:
            raise ValueError(f"YAML bullet list syntax not allowed on line {lineno} in {source_desc}")
        if "," in raw_line or "\t" in raw_line:
            raise ValueError(
                f"comma or tab not allowed on line {lineno} in {source_desc}; put one term per line"
            )
        _add(stripped)
    return terms


def load_blocked_terms(
    blocked_names_file: Path | None,
    env_value: str | None,
) -> tuple[list[str], bool]:
    """Load blocked terms from file and/or environment with strict validation."""
    terms: list[str] = []
    seen: set[str] = set()
    configured = False

    if blocked_names_file is not None:
        if not blocked_names_file.is_file():
            raise FileNotFoundError(f"blocked names file does not exist: {blocked_names_file}")
        file_raw = blocked_names_file.read_text(encoding="utf-8")
        file_terms = _parse_terms_text(file_raw, str(blocked_names_file))
        if not file_terms:
            raise ValueError(f"blocked names file contains zero terms: {blocked_names_file}")
        configured = True
        for t in file_terms:
            key = " ".join(t.lower().split())
            if key not in seen:
                seen.add(key)
                terms.append(t)

    if env_value is not None and env_value.strip().lstrip("\ufeff"):
        env_terms = _parse_terms_text(env_value, "A4B_BLOCKED_TERMS")
        if env_terms:
            configured = True
            for t in env_terms:
                key = " ".join(t.lower().split())
                if key not in seen:
                    seen.add(key)
                    terms.append(t)

    return terms, configured


def compile_blocked_pattern(terms: list[str]) -> re.Pattern[str] | None:
    """Compile whole-word / whole-phrase case-insensitive blocked-term regex."""
    if not terms:
        return None
    parts: list[str] = []
    for term in sorted(terms, key=len, reverse=True):
        if "," in term:
            tokens = [tok for tok in term.split() if tok]
            if not tokens:
                continue
            body = r"\s+".join(re.escape(tok) for tok in tokens)
        else:
            tokens = [tok for tok in re.split(r"[\s_-]+", term) if tok]
            if not tokens:
                continue
            if len(tokens) == 2 and all(tok.isalpha() for tok in tokens):
                # Match "First Last", "First_Last", "First-Last", "First,Last" (CSV), and "Last, First".
                t0, t1 = re.escape(tokens[0]), re.escape(tokens[1])
                body = f"(?:{t0}(?:[\\s_-]+|,\\s*){t1}|{t1},\\s*{t0})"
            else:
                body = r"[\s_-]+".join(re.escape(tok) for tok in tokens)
        prefix = r"(?<![A-Za-z0-9])" if tokens[0][0].isalnum() else ""
        suffix = r"(?![A-Za-z0-9])" if tokens[-1][-1].isalnum() else ""
        parts.append(prefix + body + suffix)
    if not parts:
        return None
    return re.compile("|".join(parts), re.IGNORECASE)


def _compile_multiword_hint(terms: list[str]) -> re.Pattern[str] | None:
    """Fast pre-filter for multi-line wrapped blocked-term checks."""
    tokens: set[str] = set()
    for term in terms:
        split_toks = [tok for tok in re.split(r"[\s,_-]+", term) if tok]
        if len(split_toks) > 1:
            for tok in split_toks:
                tokens.add(re.escape(tok))
    if not tokens:
        return None
    # Also trigger if line ends with an escape/entity character that could encode a token.
    expr = "|".join(sorted(tokens, key=len, reverse=True)) + r"|[\\&%\uff21-\uff5a]"
    return re.compile(expr, re.IGNORECASE)


def verify_blocked_terms(terms: list[str], blocked_re: re.Pattern[str] | None) -> None:
    """Self-test every loaded blocked term against synthetic probe text at startup."""
    if not terms:
        return
    if blocked_re is None:
        raise ValueError("compiled blocked-term matcher is unexpectedly None")
    for idx, term in enumerate(terms, 1):
        probe = f"sentinel_before {term} sentinel_after"
        if not _match_blocked_only(probe, blocked_re):
            raise ValueError(
                f"blocked term #{idx} (length={len(term)}) failed startup self-test"
            )


def _detect_bom_encoding(head: bytes) -> str | None:
    if head.startswith(b"\xff\xfe\x00\x00") or head.startswith(b"\x00\x00\xfe\xff"):
        return "utf-32"
    if head.startswith(b"\xff\xfe") or head.startswith(b"\xfe\xff"):
        return "utf-16"
    if head.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    return None


def _detect_utf16_nobom(head: bytes) -> str | None:
    if len(head) >= 8 and b"\x00\x00" in head:
        quad_len = len(head) - (len(head) % 4)
        if quad_len >= 8:
            if all(head[i + 2] == 0 and head[i + 3] == 0 for i in range(0, quad_len, 4)):
                return "utf-32-le"
            if all(head[i] == 0 and head[i + 1] == 0 for i in range(0, quad_len, 4)):
                return "utf-32-be"
    if len(head) >= 4 and b"\x00" in head:
        even_len = len(head) - (len(head) % 2)
        evens = head[0:even_len:2]
        odds = head[1:even_len:2]
        n = len(evens)
        if n >= 2:
            even_nul = evens.count(0) / n
            odd_nul = odds.count(0) / n
            printable = lambda bs: sum(b in (9, 10, 13) or 32 <= b <= 126 for b in bs) / n
            if head[1] == 0 and head[3] == 0 and odd_nul >= 0.5 and printable(evens) >= 0.5:
                return "utf-16-le"
            if head[0] == 0 and head[2] == 0 and even_nul >= 0.5 and printable(odds) >= 0.5:
                return "utf-16-be"
    return None


def _is_bzip2_header(head: bytes) -> bool:
    return (
        len(head) >= 10
        and head[:3] == b"BZh"
        and 49 <= head[3] <= 57
        and head[4:10] in _BZ2_BLOCK_MAGICS
    )


def _is_zlib_candidate_header(head: bytes) -> bool:
    if len(head) < 6:
        return False
    cmf, flg = head[0], head[1]
    if (cmf & 0x0F) != 8 or (cmf >> 4) > 7:
        return False
    if (flg & 0x20) != 0:
        return False
    return ((cmf * 256 + flg) % 31) == 0


def _try_decompress_zlib(raw_bytes: bytes) -> bytes | None:
    if not _is_zlib_candidate_header(raw_bytes):
        return None
    try:
        decomp = zlib.decompressobj()
        payload = decomp.decompress(raw_bytes, _MAX_DECOMPRESS_BYTES)
        payload += decomp.flush()
    except zlib.error:
        return None
    if not decomp.eof or decomp.unconsumed_tail:
        return None
    return payload


def _magic_binary_reason(head: bytes) -> str | None:
    for magic, reason in _BINARY_MAGIC_REASONS:
        if head.startswith(magic):
            return reason
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] in (b"WEBP", b"WAVE", b"AVI "):
        return "binary content (RIFF/WebP)"
    if len(head) >= 262 and head[257:262] == b"ustar":
        return "binary archive (tar)"
    return None


def _has_binary_control_bytes(head: bytes) -> bool:
    if not head:
        return False
    if b"\x00" in head:
        return True
    cleaned = _ANSI_CSI_RE.sub("", head.decode("latin-1"))
    if not cleaned:
        return False
    ctrl = sum(
        1 for ch in cleaned if (ord(ch) < 32 and ch not in ("\t", "\n", "\x0c", "\r")) or ord(ch) == 127
    )
    return ctrl > 0 and (ctrl / len(cleaned)) > 0.02


def _is_valid_utf8_prefix(head: bytes) -> bool:
    try:
        head.decode("utf-8", errors="strict")
        return True
    except UnicodeDecodeError as exc:
        # Allow a multibyte UTF-8 sequence split right at the 8192-byte chunk boundary.
        return exc.end >= len(head) - 3 and head[: exc.start].decode("utf-8", errors="strict") is not None


def _decode_unicode_escape(match: re.Match[str]) -> str:
    hex_str = match.group(1) or match.group(2)
    code = int(hex_str, 16)
    if code > 0x10FFFF or (0xD800 <= code <= 0xDFFF):
        return match.group(0)
    return chr(code)


def _decode_named_unicode(match: re.Match[str]) -> str:
    try:
        return unicodedata.lookup(match.group(1))
    except KeyError:
        return match.group(0)


def _decode_octal_escape(match: re.Match[str]) -> str:
    code = int(match.group(1), 8)
    if 32 <= code <= 126:
        return chr(code)
    return match.group(0)


def _normalize_variants(text: str) -> list[str]:
    if _NEEDS_NORM_RE.search(text) is None:
        return [text]

    variants = [text]
    decoded = text

    if "\uff3c" in decoded:
        decoded = decoded.replace("\uff3c", "\\")
    if "&" in decoded:
        decoded = html.unescape(decoded)
    if "\\u" in decoded or "\\U" in decoded:
        decoded = _UNICODE_ESCAPE_RE.sub(_decode_unicode_escape, decoded)
    if "\\N{" in decoded:
        decoded = _NAMED_UNICODE_RE.sub(_decode_named_unicode, decoded)
    if "\\x" in decoded:
        decoded = _HEX_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), decoded)
    if "\\" in decoded:
        decoded = _OCTAL_ESCAPE_RE.sub(_decode_octal_escape, decoded)
    if "\x1b" in decoded:
        decoded = _ANSI_CSI_RE.sub("", decoded)
    if _ZERO_WIDTH_RE.search(decoded) is not None:
        decoded = _ZERO_WIDTH_RE.sub("", decoded)
    if _SLASH_HOMOGLYPH_RE.search(decoded) is not None:
        decoded = _SLASH_HOMOGLYPH_RE.sub("/", decoded)
    if "%" in decoded:
        for _ in range(5):
            if "%" not in decoded:
                break
            nxt = urllib.parse.unquote(decoded)
            if nxt == decoded:
                break
            decoded = nxt
    if "//" in decoded:
        decoded = _MULTI_SLASH_RE.sub("/", decoded)
    while "/./" in decoded:
        decoded = decoded.replace("/./", "/")
    if decoded != text:
        variants.append(decoded)

    if "\\" in decoded:
        # Decode C/JSON \t, \n, \r, \", \' escapes without turning source-code newline+tab into
        # a fake mount path, while preserving backslash-separated cluster mount roots.
        protected = _BACKSLASH_N_CLUSTER_RE.sub(r"/n/\1", decoded)
        c_unescaped = _C_ESCAPE_RE.sub(lambda m: _C_ESCAPE_MAP[m.group(1)], protected)
        if c_unescaped not in variants:
            variants.append(c_unescaped)
        slash_norm = c_unescaped.replace("\\\\", "/").replace("\\", "/")
        if "//" in slash_norm:
            slash_norm = _MULTI_SLASH_RE.sub("/", slash_norm)
        if slash_norm not in variants:
            variants.append(slash_norm)

    return variants


def _in_url_path(variant: str, start: int) -> bool:
    if "://" not in variant[:start]:
        return False
    return _URL_CONTEXT_RE.search(variant[:start]) is not None


def _is_allowlisted_match(group: str, matched: str, variant: str, start: int, end: int) -> bool:
    parts = matched.split("/")
    if group == "posix_n_mount":
        # Core cluster n-mounts (groups/scratch) are caught everywhere; other n-segments inside web URLs are routes.
        if len(parts) >= 3 and parts[2].lower() not in {"groups", "scratch"}:
            if _in_url_path(variant, start):
                return True
        return False

    if _in_url_path(variant, start):
        return True

    if group == "posix_user_home":
        if len(parts) >= 3 and parts[2].lower() in ALLOWLISTED_HOME_USERS:
            return True
        has_more = end < len(variant) and variant[end] == "/"
        if len(parts) == 3 and not has_more:
            root_word = parts[1].lower()
            leaf_word = parts[2].lower()
            if root_word == "home" and leaf_word in ALLOWLISTED_BARE_HOME_WORDS:
                return True
            if _HTTP_METHOD_PREFIX_RE.search(variant[:start]):
                return True
    elif group == "posix_root_home":
        has_more = end < len(variant) and variant[end] == "/"
        if len(parts) == 3 and not has_more and parts[2].lower() in ALLOWLISTED_BARE_ROOT_WORDS:
            return True
    elif group == "posix_local_mount":
        if len(parts) >= 3 and parts[1].lower().startswith("scratch") and parts[2].lower() in ALLOWLISTED_SCRATCH_USERS:
            return True
        if len(parts) >= 3 and parts[1].lower() == "tmp" and parts[2].lower() in ALLOWLISTED_TMP_DIRS:
            return True
    return False


def _is_allowlisted_tilde(matched: str) -> bool:
    parts = matched.split("/")
    return len(parts) == 2 and parts[1].lower() in ALLOWLISTED_TILDE_FILES


def _is_allowlisted_email(matched: str, variant: str, start: int) -> bool:
    low = matched.lower()
    if low in ALLOWLISTED_GIT_SSH:
        return True
    if low.endswith("@users.noreply.github.com"):
        return True
    local, _, domain = low.partition("@")
    if local in ALLOWLISTED_DOC_SSH_USERS and any(
        domain == d or domain.endswith("." + d) for d in ALLOWLISTED_DOC_DOMAINS
    ):
        return True
    if _CORRESPONDING_AUTHOR_RE.search(variant[:start]) and not domain.endswith(".edu") and ".rc." not in domain:
        return True
    return False


def _match_cluster_host(variant: str) -> str | None:
    if _HOST_HINT_RE.search(variant) is None:
        return None
    for m in _DOTTED_HOST_RE.finditer(variant):
        host = m.group(0)
        labels = host.lower().split(".")
        if len(labels) >= 4 and "rc" in labels[1:-2]:
            return host
        if len(labels) >= 3 and labels[-1] == "edu":
            if any(_CLUSTER_LABEL_RE.match(lbl) for lbl in labels[:-2]):
                return host
    return None


def _redact_match(matched: str, blocked_re: re.Pattern[str] | None) -> str:
    if blocked_re is None:
        return matched
    for variant in _normalize_variants(matched):
        if blocked_re.search(variant) is not None:
            return "[redacted]"
    return matched


def _redact_text(text: str, blocked_re: re.Pattern[str] | None) -> str:
    safe = _safe_display_str(text)
    if blocked_re is None or not safe:
        return safe
    redacted = blocked_re.sub("[redacted]", safe)
    if redacted != safe:
        return redacted
    for variant in _normalize_variants(safe):
        if blocked_re.search(variant) is not None:
            return "[redacted]"
    return safe


def _redact_path(path_str: str, blocked_re: re.Pattern[str] | None) -> str:
    safe = _safe_display_str(path_str)
    if blocked_re is None or not safe:
        return safe
    parts = safe.split("/")
    out_parts: list[str] = []
    for part in parts:
        sub = blocked_re.sub("[redacted]", part)
        if sub != part:
            out_parts.append(sub)
        elif any(blocked_re.search(v) is not None for v in _normalize_variants(part)):
            out_parts.append("[redacted]")
        else:
            out_parts.append(part)
    return "/".join(out_parts)


def _match_blocked_in_variant(variant: str, blocked_re: re.Pattern[str]) -> bool:
    if blocked_re.search(variant) is not None:
        return True
    if "*" in variant:
        stripped = _MD_EMPHASIS_RE.sub("", variant)
        if stripped != variant and blocked_re.search(stripped) is not None:
            return True
    return False


def _match_text(
    text: str,
    blocked_re: re.Pattern[str] | None,
) -> tuple[str, str] | None:
    for variant in _normalize_variants(text):
        if ("\\" in variant or "/" in variant) and (":" in variant or "%" in variant):
            m = WINDOWS_USERS_RE.search(variant)
            if m is not None:
                return ("windows-users", _redact_match(m.group(0), blocked_re))
        if "\\\\" in variant:
            m = UNC_PATH_RE.search(variant)
            if m is not None:
                return ("unc-network-path", _redact_match(m.group(0), blocked_re))
        if "/" in variant:
            for m in SLASH_PATH_RE.finditer(variant):
                group = m.lastgroup
                if group is None:
                    continue
                matched = m.group(0)
                if _is_allowlisted_match(group, matched, variant, m.start(), m.end()):
                    continue
                return (_RULE_LABELS[group], _redact_match(matched, blocked_re))
            if "~" in variant:
                for m in TILDE_HOME_RE.finditer(variant):
                    matched = m.group(0)
                    if _is_allowlisted_tilde(matched):
                        continue
                    return ("tilde-home", _redact_match(matched, blocked_re))
                m = TILDE_USER_RE.search(variant)
                if m is not None:
                    return ("tilde-home", _redact_match(m.group(0), blocked_re))
                m = EXPANDUSER_RE.search(variant)
                if m is not None:
                    return ("tilde-home", _redact_match(m.group(0), blocked_re))
            if "$" in variant:
                m = DOLLAR_HOME_RE.search(variant)
                if m is not None:
                    return ("dollar-home", _redact_match(m.group(0), blocked_re))
        elif "~" in variant:
            m = TILDE_USER_RE.search(variant)
            if m is not None:
                return ("tilde-home", _redact_match(m.group(0), blocked_re))
        if "#SBATCH" in variant or "#sbatch" in variant.lower():
            m = SBATCH_ACCOUNT_RE.search(variant)
            if m is not None:
                return ("slurm-account-or-user", _redact_match(m.group(0).strip(), blocked_re))
        if "@" in variant:
            m = SSH_CMD_RE.search(variant)
            if m is not None:
                return ("ssh-target", _redact_match(m.group(0), blocked_re))
            for m in EMAIL_OR_SSH_RE.finditer(variant):
                matched = m.group(0)
                if _is_allowlisted_email(matched, variant, m.start()):
                    continue
                return ("email-or-ssh-target", _redact_match(matched, blocked_re))
        if "." in variant:
            host_hit = _match_cluster_host(variant)
            if host_hit is not None:
                return ("institutional-or-cluster-host", _redact_match(host_hit, blocked_re))
        if blocked_re is not None:
            if _match_blocked_in_variant(variant, blocked_re):
                return ("blocked-term", "[redacted]")
    return None


def _match_blocked_only(text: str, blocked_re: re.Pattern[str]) -> bool:
    for variant in _normalize_variants(text):
        if _match_blocked_in_variant(variant, blocked_re):
            return True
    return False


def _match_path_name(
    path_check_name: str,
    blocked_re: re.Pattern[str] | None,
) -> tuple[str, str] | None:
    if not path_check_name:
        return None
    norm = _safe_display_str(path_check_name).replace("\\", "/")
    candidates = [norm]
    if not norm.startswith("/"):
        candidates.append("/" + norm)
    for cand in candidates:
        res = _match_text(cand, blocked_re)
        if res is not None:
            return res
    return None


def _strip_continuation_prefix(line: str) -> str:
    return _LINE_CONT_PREFIX_RE.sub("", line).strip()


def _scan_lines(
    lines: Iterator[str],
    display_path: str,
    blocked_re: re.Pattern[str] | None,
    *,
    multiword_hint_re: re.Pattern[str] | None = None,
    allowed_line_hashes: frozenset[str] = frozenset(),
) -> tuple[list[Hit], list[AllowlistedLineHit], str | None]:
    hits: list[Hit] = []
    allowlisted_hits: list[AllowlistedLineHit] = []
    prev_line: str | None = None
    prev_lineno = 0
    prev_hit = False
    prev2_line: str | None = None
    prev2_lineno = 0
    prev2_hit = False
    blank_gap = 0

    has_nul = False
    total_chars = 0
    ctrl_chars = 0

    for lineno, raw_line in enumerate(lines, 1):
        total_chars += len(raw_line)
        if _CTRL_CHAR_RE.search(raw_line) is not None:
            if "\x00" in raw_line:
                has_nul = True
            line_for_ctrl = _ANSI_CSI_RE.sub("", raw_line) if "\x1b" in raw_line else raw_line
            ctrl_chars += len(_CTRL_CHAR_RE.findall(line_for_ctrl))

        verbatim = raw_line.rstrip("\r\n")
        if allowed_line_hashes:
            digest = hashlib.sha256(verbatim.encode("utf-8", errors="surrogateescape")).hexdigest()
            if digest in allowed_line_hashes:
                allowlisted_hits.append(
                    AllowlistedLineHit(path=display_path, line=lineno, sha256=digest)
                )
                prev2_line = None
                prev_line = None
                prev_hit = False
                prev2_hit = False
                blank_gap = 0
                continue

        clean = verbatim.replace("\x00", "") if "\x00" in verbatim else verbatim
        if not clean.strip():
            blank_gap += 1
            if blank_gap > 1:
                prev2_line = None
                prev_line = None
                prev_hit = False
                prev2_hit = False
            continue

        cur_match = _match_text(clean, blocked_re)
        if cur_match is not None:
            rule, matched = cur_match
            hits.append(Hit(path=display_path, line=lineno, rule=rule, match=matched))
            cur_hit = True
        else:
            cur_hit = False

        if prev_line is not None and not prev_hit and not cur_hit:
            prev_r = prev_line.rstrip()
            clean_l = clean.lstrip()
            joined: str | None = None
            if blank_gap == 0:
                if prev_r.endswith("\\"):
                    joined = prev_r[:-1] + clean_l
                elif (
                    len(prev_r) >= 2
                    and prev_r.endswith("-")
                    and prev_r[-2].isalnum()
                    and clean_l
                    and clean_l[0].isalnum()
                ):
                    joined = prev_r[:-1] + clean_l
                elif prev_r.endswith("/") or (prev_r and clean_l.startswith("/")):
                    joined = prev_r + clean_l

            join_hit = False
            if joined is not None:
                j_match = _match_text(joined, blocked_re)
                if j_match is not None:
                    rule, matched = j_match
                    hits.append(Hit(path=display_path, line=prev_lineno, rule=rule, match=matched))
                    join_hit = True

            if (
                not join_hit
                and blocked_re is not None
                and multiword_hint_re is not None
                and prev_r
                and clean_l
                and (multiword_hint_re.search(prev_r) is not None or multiword_hint_re.search(clean_l) is not None)
            ):
                cont_l = _strip_continuation_prefix(clean_l)[:120]
                prev_tail = _strip_continuation_prefix(prev_r)[-120:]
                two_line = prev_tail + " " + cont_l
                if _match_blocked_only(two_line, blocked_re):
                    hits.append(Hit(path=display_path, line=prev_lineno, rule="blocked-term", match="[redacted]"))
                    join_hit = True
                elif prev2_line is not None and not prev2_hit:
                    prev2_tail = _strip_continuation_prefix(prev2_line.rstrip())[-80:]
                    if prev2_tail:
                        three_line = prev2_tail + " " + prev_tail[-80:] + " " + cont_l[:80]
                        if _match_blocked_only(three_line, blocked_re):
                            hits.append(
                                Hit(path=display_path, line=prev2_lineno, rule="blocked-term", match="[redacted]")
                            )

        blank_gap = 0
        prev2_line = prev_line
        prev2_lineno = prev_lineno
        prev2_hit = prev_hit
        prev_line = clean
        prev_lineno = lineno
        prev_hit = cur_hit

    non_clean_reason: str | None = None
    if has_nul:
        non_clean_reason = "binary or NUL-byte content"
    elif total_chars > 0 and (ctrl_chars / total_chars) > 0.02:
        non_clean_reason = "binary or control-byte content"

    return hits, allowlisted_hits, non_clean_reason


def _merge_hits(primary: list[Hit], secondary: list[Hit]) -> list[Hit]:
    seen = {(h.path, h.line, h.rule, h.match) for h in primary}
    merged = list(primary)
    for h in secondary:
        key = (h.path, h.line, h.rule, h.match)
        if key not in seen:
            seen.add(key)
            merged.append(h)
    return merged


def _scan_stream_factory(
    open_raw: Callable[[], io.BufferedReader | io.BytesIO | gzip.GzipFile | bz2.BZ2File | lzma.LZMAFile],
    head: bytes,
    display_path: str,
    blocked_re: re.Pattern[str] | None,
    *,
    multiword_hint_re: re.Pattern[str] | None,
    allowed_line_hashes: frozenset[str],
    container_label: str | None,
) -> tuple[list[Hit], list[AllowlistedLineHit], SkippedFile | None, ScanError | None]:
    suffix = f" inside {container_label}" if container_label else ""
    if head.startswith(_GZIP_MAGIC):
        return [], [], SkippedFile(path=display_path, reason=f"nested gzip archive{suffix if container_label != 'gzip' else ''}"), None
    if _is_bzip2_header(head):
        return [], [], SkippedFile(path=display_path, reason=f"nested bzip2 archive{suffix}"), None
    if head.startswith(_XZ_MAGIC):
        return [], [], SkippedFile(path=display_path, reason=f"nested xz archive{suffix}"), None

    magic_reason = _magic_binary_reason(head)
    if magic_reason is not None:
        return [], [], SkippedFile(path=display_path, reason=f"{magic_reason}{suffix}"), None

    bom_encoding = _detect_bom_encoding(head)
    dec_encoding = bom_encoding or "utf-8"

    try:
        with open_raw() as raw_fh:
            text_fh = io.TextIOWrapper(raw_fh, encoding=dec_encoding, errors="strict", newline=None)
            hits, allowlisted_hits, non_clean_reason = _scan_lines(
                text_fh,
                display_path,
                blocked_re,
                multiword_hint_re=multiword_hint_re,
                allowed_line_hashes=allowed_line_hashes,
            )
    except UnicodeDecodeError:
        # Never silently replace undecodable bytes or count as scanned; extract any detectable hits
        # via fallback encoding while marking the file as a binary/non-UTF-8 skip.
        fallback_enc = _detect_utf16_nobom(head) or "latin-1"
        fb_hits: list[Hit] = []
        try:
            with open_raw() as raw_fh2:
                fb_text = io.TextIOWrapper(raw_fh2, encoding=fallback_enc, errors="replace", newline=None)
                fb_hits, _, _ = _scan_lines(
                    fb_text,
                    display_path,
                    blocked_re,
                    multiword_hint_re=multiword_hint_re,
                    allowed_line_hashes=frozenset(),
                )
        except (OSError, EOFError, zlib.error, lzma.LZMAError) as exc:
            err_kind = container_label or "file"
            return [], [], None, ScanError(
                path=display_path,
                error=_redact_text(f"corrupt or unreadable {err_kind} file: {exc}", blocked_re),
            )
        reason = f"binary or non-UTF-8 payload inside {container_label}" if container_label else "non-UTF-8 or binary content"
        return fb_hits, [], SkippedFile(path=display_path, reason=reason), None
    except (OSError, EOFError, zlib.error, lzma.LZMAError) as exc:
        err_kind = container_label or "regular"
        return [], [], None, ScanError(
            path=display_path,
            error=_redact_text(f"corrupt or unreadable {err_kind} file: {exc}", blocked_re),
        )

    if non_clean_reason is not None:
        # Also probe no-BOM UTF-16/UTF-32 if NUL bytes were present so CJK UTF-16 without BOM still catches hits.
        nobom_enc = _detect_utf16_nobom(head)
        if nobom_enc is not None:
            try:
                with open_raw() as raw_fh3:
                    nb_text = io.TextIOWrapper(raw_fh3, encoding=nobom_enc, errors="replace", newline=None)
                    nb_hits, _, _ = _scan_lines(
                        nb_text,
                        display_path,
                        blocked_re,
                        multiword_hint_re=multiword_hint_re,
                        allowed_line_hashes=frozenset(),
                    )
                    hits = _merge_hits(hits, nb_hits)
            except (OSError, EOFError, zlib.error, lzma.LZMAError):
                pass
        reason = f"binary payload inside {container_label}" if container_label else non_clean_reason
        return hits, allowlisted_hits, SkippedFile(path=display_path, reason=reason), None

    return hits, allowlisted_hits, None, None


def _scan_compressed_file(
    path: Path,
    display_path: str,
    kind: str,
    opener: Callable[[Path, str], gzip.GzipFile | bz2.BZ2File | lzma.LZMAFile],
    blocked_re: re.Pattern[str] | None,
    *,
    multiword_hint_re: re.Pattern[str] | None = None,
    allowed_line_hashes: frozenset[str] = frozenset(),
) -> tuple[list[Hit], list[AllowlistedLineHit], SkippedFile | None, ScanError | None]:
    try:
        with opener(path, "rb") as raw_fh:
            inner_head = raw_fh.read(8192)
    except (OSError, EOFError, zlib.error, lzma.LZMAError) as exc:
        return (
            [],
            [],
            None,
            ScanError(
                path=display_path,
                error=_redact_text(f"corrupt or unreadable {kind} file: {exc}", blocked_re),
            ),
        )

    return _scan_stream_factory(
        lambda: opener(path, "rb"),
        inner_head,
        display_path,
        blocked_re,
        multiword_hint_re=multiword_hint_re,
        allowed_line_hashes=allowed_line_hashes,
        container_label=kind,
    )


def scan_target(
    path: Path,
    display_path: str,
    blocked_re: re.Pattern[str] | None = None,
    *,
    path_check_name: str | None = None,
    multiword_hint_re: re.Pattern[str] | None = None,
    allowlist: Allowlist | None = None,
    repo_root: Path | None = None,
) -> tuple[list[Hit], list[AllowlistedLineHit], SkippedFile | None, ScanError | None]:
    """Scan a single target path.

    Returns (hits, allowlisted_hits, skipped_entry, scan_error). When skipped_entry or
    scan_error is not None, the file must not be counted in scanned_count.
    """
    safe_display = _redact_path(display_path, blocked_re)
    hits: list[Hit] = []
    check_name = display_path if path_check_name is None else path_check_name
    name_match = _match_path_name(check_name, blocked_re)
    if name_match is not None:
        rule, matched = name_match
        hits.append(Hit(path=safe_display, line=0, rule=f"path-name:{rule}", match=matched))

    if path.is_symlink():
        link_target = os.readlink(path)
        match = _match_text(link_target, blocked_re)
        if match is not None:
            rule, matched = match
            hits.append(Hit(path=safe_display, line=0, rule=f"symlink-target:{rule}", match=matched))
        elif link_target.startswith("/"):
            hits.append(
                Hit(
                    path=safe_display,
                    line=0,
                    rule="symlink-target:absolute-symlink",
                    match=_redact_match(link_target, blocked_re),
                )
            )
        return hits, [], SkippedFile(path=safe_display, reason="symlink"), None

    if not path.is_file():
        return hits, [], SkippedFile(path=safe_display, reason="not a regular file"), None

    allowed_hashes: frozenset[str] = frozenset()
    if allowlist is not None and allowlist.allowed_lines:
        keys = set(_candidate_allowlist_keys(path, display_path, repo_root))
        allowed_hashes = frozenset(
            digest for rel, digest in allowlist.allowed_lines if rel in keys
        )

    try:
        with path.open("rb") as raw_fh:
            head = raw_fh.read(8192)
    except OSError as exc:
        return (
            hits,
            [],
            None,
            ScanError(path=safe_display, error=_redact_text(f"unreadable file: {exc}", blocked_re)),
        )

    if head.startswith(_GZIP_MAGIC):
        c_hits, al_hits, skipped_entry, scan_error = _scan_compressed_file(
            path,
            safe_display,
            "gzip",
            gzip.open,
            blocked_re,
            multiword_hint_re=multiword_hint_re,
            allowed_line_hashes=allowed_hashes,
        )
        hits.extend(c_hits)
        return hits, al_hits, skipped_entry, scan_error

    if _is_bzip2_header(head):
        c_hits, al_hits, skipped_entry, scan_error = _scan_compressed_file(
            path,
            safe_display,
            "bzip2",
            bz2.open,
            blocked_re,
            multiword_hint_re=multiword_hint_re,
            allowed_line_hashes=allowed_hashes,
        )
        hits.extend(c_hits)
        return hits, al_hits, skipped_entry, scan_error

    if head.startswith(_XZ_MAGIC):
        c_hits, al_hits, skipped_entry, scan_error = _scan_compressed_file(
            path,
            safe_display,
            "xz",
            lzma.open,
            blocked_re,
            multiword_hint_re=multiword_hint_re,
            allowed_line_hashes=allowed_hashes,
        )
        hits.extend(c_hits)
        return hits, al_hits, skipped_entry, scan_error

    magic_reason = _magic_binary_reason(head)
    if magic_reason is not None:
        return hits, [], SkippedFile(path=safe_display, reason=magic_reason), None

    if head.startswith(b"BZh") and _has_binary_control_bytes(head):
        return hits, [], SkippedFile(path=safe_display, reason="binary archive (bzip2)"), None

    if _is_zlib_candidate_header(head):
        try:
            fsize = path.stat().st_size
        except OSError:
            fsize = _MAX_ZLIB_PROBE_BYTES + 1
        if fsize <= _MAX_ZLIB_PROBE_BYTES:
            z_payload = _try_decompress_zlib(path.read_bytes())
            if z_payload is not None:
                z_hits, al_hits, skipped_entry, scan_error = _scan_stream_factory(
                    lambda: io.BytesIO(z_payload),
                    z_payload[:8192],
                    safe_display,
                    blocked_re,
                    multiword_hint_re=multiword_hint_re,
                    allowed_line_hashes=allowed_hashes,
                    container_label="zlib",
                )
                hits.extend(z_hits)
                return hits, al_hits, skipped_entry, scan_error

    ext = path.suffix.lower()
    if ext in {".gz", ".bz2", ".xz"}:
        if _detect_bom_encoding(head) is None and (
            not _is_valid_utf8_prefix(head) or _has_binary_control_bytes(head)
        ):
            return (
                hits,
                [],
                None,
                ScanError(
                    path=safe_display,
                    error=f"corrupt {ext[1:]} file (missing {ext[1:]} magic header)",
                ),
            )

    if ext in BINARY_EXTENSIONS:
        return hits, [], SkippedFile(path=safe_display, reason=f"binary extension ({ext})"), None

    if _detect_bom_encoding(head) is None and _has_binary_control_bytes(head) and not _is_valid_utf8_prefix(head):
        # Extract any detectable hits before skipping.
        c_hits, al_hits, skipped_entry, scan_error = _scan_stream_factory(
            lambda: path.open("rb"),
            head,
            safe_display,
            blocked_re,
            multiword_hint_re=multiword_hint_re,
            allowed_line_hashes=allowed_hashes,
            container_label=None,
        )
        hits.extend(c_hits)
        return hits, al_hits, skipped_entry or SkippedFile(path=safe_display, reason="binary content"), scan_error

    f_hits, al_hits, skipped_entry, scan_error = _scan_stream_factory(
        lambda: path.open("rb"),
        head,
        safe_display,
        blocked_re,
        multiword_hint_re=multiword_hint_re,
        allowed_line_hashes=allowed_hashes,
        container_label=None,
    )
    hits.extend(f_hits)
    return hits, al_hits, skipped_entry, scan_error


def _compute_skip_identity(path: Path) -> tuple[str | None, bool]:
    if path.is_symlink():
        try:
            target_bytes = os.fsencode(os.readlink(path))
        except OSError:
            return None, True
        return hashlib.sha256(target_bytes).hexdigest(), True
    if path.is_file():
        try:
            with path.open("rb") as fh:
                return hashlib.file_digest(fh, "sha256").hexdigest(), False
        except OSError:
            return None, False
    return None, False


def _tracked_files(repo_root: Path) -> list[tuple[Path, str, str]]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-files failed in {repo_root}: {err}")
    entries = [p for p in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if p]
    return [(repo_root / rel, rel, rel) for rel in entries]


def _expand_targets(targets: list[str]) -> list[tuple[Path, str, str]]:
    files: list[tuple[Path, str, str]] = []
    for raw in targets:
        p = Path(raw)
        if p.is_symlink():
            check_name = p.name if p.is_absolute() else raw
            files.append((p, raw, check_name))
            continue
        if not p.exists():
            raise FileNotFoundError(f"target path does not exist: {raw}")
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_symlink() or child.is_file():
                    rel_name = child.relative_to(p).as_posix() if p.is_absolute() else child.as_posix()
                    files.append((child, str(child), rel_name))
        else:
            check_name = p.name if p.is_absolute() else raw
            files.append((p, raw, check_name))
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--git",
        action="store_true",
        help="Scan all git-tracked files under --repo-root (default when no explicit paths are provided).",
    )
    ap.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Git repository root to scan in --git mode.",
    )
    ap.add_argument(
        "--base-ref",
        "--trusted-base-ref",
        dest="base_ref",
        default=None,
        help="Trusted git ref from which to load scripts/path_leak_allowlist.json and verify guard integrity.",
    )
    ap.add_argument(
        "--allow-guard-changes",
        action="store_true",
        help="Allow changes to protected guard/workflow/allowlist files when --base-ref is set (owner review).",
    )
    ap.add_argument(
        "--blocked-names-file",
        type=Path,
        default=None,
        help="Optional path to a validated file of blocked names or tokens.",
    )
    ap.add_argument(
        "--require-blocked-names",
        action="store_true",
        help="Fail non-zero if neither --blocked-names-file nor A4B_BLOCKED_TERMS is supplied.",
    )
    ap.add_argument(
        "--allowlist-file",
        type=Path,
        default=None,
        help="Optional JSON allowlist file (defaults to scripts/path_leak_allowlist.json if present).",
    )
    ap.add_argument(
        "--fail-on-unlisted-skips",
        dest="fail_on_unlisted_skips",
        action="store_true",
        default=True,
        help="Fail non-zero if any skipped file is not pinned by path+sha256 in expected_skips (default: enabled).",
    )
    ap.add_argument(
        "--allow-unlisted-skips",
        dest="fail_on_unlisted_skips",
        action="store_false",
        help="Allow skipped files that are not listed in expected_skips without failing.",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit structured JSON output including scanned_count, skipped_count, allowlisted_lines, and errors.",
    )
    ap.add_argument(
        "paths",
        nargs="*",
        help="Optional explicit files or directories to scan instead of git-tracked files.",
    )
    args = ap.parse_args(argv)

    if args.git and args.paths:
        ap.error("--git cannot be combined with explicit positional paths")

    is_git_scan = args.git or not args.paths

    terms, blocked_configured = load_blocked_terms(
        args.blocked_names_file,
        os.environ.get("A4B_BLOCKED_TERMS"),
    )
    blocked_re = compile_blocked_pattern(terms)
    verify_blocked_terms(terms, blocked_re)
    multiword_hint_re = _compile_multiword_hint(terms)

    working_allowlist = load_allowlist(args.allowlist_file, args.repo_root)
    errors: list[ScanError] = []
    bootstrap_notice: str | None = None
    if args.base_ref is not None:
        allowlist, guard_errors, bootstrap_notice = _resolve_base_ref_guard(
            args.repo_root,
            args.base_ref,
            working_allowlist,
            allow_guard_changes=args.allow_guard_changes,
            explicit_allowlist_file=args.allowlist_file,
            blocked_re=blocked_re,
        )
        errors.extend(guard_errors)
    else:
        allowlist = working_allowlist

    targets = _tracked_files(args.repo_root) if is_git_scan else _expand_targets(args.paths)
    all_hits: list[Hit] = []
    allowlisted_hits: list[AllowlistedLineHit] = []
    matched_allowed_line_keys: set[tuple[str, str]] = set()
    matched_expected_skip_paths: set[str] = set()
    skipped: list[SkippedFile] = []
    unlisted_skipped: list[SkippedFile] = []
    scanned_count = 0

    for path, display, check_name in targets:
        hits, al_hits, skipped_entry, scan_error = scan_target(
            path,
            display,
            blocked_re=blocked_re,
            path_check_name=check_name,
            multiword_hint_re=multiword_hint_re,
            allowlist=allowlist,
            repo_root=args.repo_root if is_git_scan or args.allowlist_file is None else None,
        )
        all_hits.extend(hits)
        if al_hits:
            allowlisted_hits.extend(al_hits)
            cand_keys = _candidate_allowlist_keys(path, display, args.repo_root)
            for al_hit in al_hits:
                for ck in cand_keys:
                    if (ck, al_hit.sha256) in allowlist.allowed_lines:
                        matched_allowed_line_keys.add((ck, al_hit.sha256))

        if scan_error is not None:
            errors.append(scan_error)
        elif skipped_entry is not None:
            skipped.append(skipped_entry)
            cand_keys = _candidate_allowlist_keys(path, display, args.repo_root)
            matched_key = next((ck for ck in cand_keys if ck in allowlist.expected_skips), None)
            if matched_key is None:
                unlisted_skipped.append(skipped_entry)
            else:
                matched_expected_skip_paths.add(matched_key)
                spec = allowlist.expected_skips[matched_key]
                actual_sha256, actual_symlink = _compute_skip_identity(path)
                if actual_sha256 != spec.sha256 or actual_symlink != spec.symlink:
                    mismatch_entry = SkippedFile(
                        path=skipped_entry.path,
                        reason=f"{skipped_entry.reason}; sha256 or type mismatch against expected_skips",
                    )
                    unlisted_skipped.append(mismatch_entry)
        else:
            scanned_count += 1

    stale_allowlist: list[str] = []
    if is_git_scan:
        for rel, digest in sorted(allowlist.allowed_lines - matched_allowed_line_keys):
            msg = f"allowed_lines:{_redact_path(rel, blocked_re)} (sha256={digest[:12]})"
            stale_allowlist.append(msg)
        for rel in sorted(set(allowlist.expected_skips.keys()) - matched_expected_skip_paths):
            spec = allowlist.expected_skips[rel]
            msg = f"expected_skips:{_redact_path(rel, blocked_re)} (sha256={spec.sha256[:12]})"
            stale_allowlist.append(msg)

    not_run_msg = "blocked_name_check (no --blocked-names-file or A4B_BLOCKED_TERMS supplied)"
    missing_required_blocked = args.require_blocked_names and not blocked_configured
    zero_scanned = scanned_count == 0
    has_unlisted_skips = args.fail_on_unlisted_skips and bool(unlisted_skipped)
    has_stale_allowlist = bool(stale_allowlist)
    failed = (
        bool(all_hits)
        or bool(errors)
        or missing_required_blocked
        or zero_scanned
        or has_unlisted_skips
        or has_stale_allowlist
    )

    if args.json_output:
        payload = {
            "status": "FAILED" if failed else "OK",
            "scanned_count": scanned_count,
            "skipped_count": len(skipped),
            "skipped": [asdict(s) for s in skipped],
            "unlisted_skipped_count": len(unlisted_skipped),
            "unlisted_skipped": [asdict(s) for s in unlisted_skipped],
            "allowlisted_line_count": len(allowlisted_hits),
            "allowlisted_lines": [asdict(a) for a in allowlisted_hits],
            "stale_allowlist_entries": stale_allowlist,
            "errors": [asdict(e) for e in errors],
            "blocked_name_check": (
                f"ran ({len(terms)} term(s))" if blocked_configured else f"not_run: {not_run_msg}"
            ),
            "hits": [asdict(h) for h in all_hits],
        }
        if bootstrap_notice is not None:
            payload["bootstrap_notice"] = bootstrap_notice
        print(json.dumps(payload, indent=2))
        return 1 if failed else 0

    if bootstrap_notice is not None:
        print(f"bootstrap_notice: {bootstrap_notice}")
    for al_hit in allowlisted_hits:
        print(f"ALLOWLISTED: {al_hit.path}:{al_hit.line} (sha256={al_hit.sha256[:12]})")
    for stale in stale_allowlist:
        print(f"stale_allowlist: {stale}")
    for hit in all_hits:
        print(f"{hit.path}:{hit.line}: forbidden leak ({hit.rule}): {hit.match}")
    for err in errors:
        print(f"error: {err.path}: {err.error}")
    unlisted_paths = {u.path for u in unlisted_skipped}
    unlisted_by_path = {u.path: u for u in unlisted_skipped}
    for entry in skipped:
        if args.fail_on_unlisted_skips and entry.path in unlisted_paths:
            shown = unlisted_by_path[entry.path]
            print(f"unlisted_skip: {shown.path} ({shown.reason})")
        else:
            print(f"skipped: {entry.path} ({entry.reason})")
    if not blocked_configured:
        print(f"not_run: {not_run_msg}")
    else:
        print(f"blocked_name_check: ran ({len(terms)} term(s))")

    if failed:
        reasons: list[str] = []
        if all_hits:
            reasons.append(f"{len(all_hits)} hit(s)")
        if errors:
            reasons.append(f"{len(errors)} scan error(s)")
        if missing_required_blocked:
            reasons.append("blocked_name_check required but not configured")
        if zero_scanned:
            reasons.append("zero files scanned")
        if has_unlisted_skips:
            reasons.append(f"{len(unlisted_skipped)} unlisted skipped file(s)")
        if has_stale_allowlist:
            reasons.append(f"{len(stale_allowlist)} stale allowlist entr(ies)")
        print(
            f"path leak check: FAILED ({'; '.join(reasons)}; "
            f"scanned_count={scanned_count}, skipped_count={len(skipped)}, "
            f"allowlisted_lines={len(allowlisted_hits)})"
        )
        return 1

    print(
        f"path leak check: OK (scanned_count={scanned_count}, skipped_count={len(skipped)}, "
        f"allowlisted_lines={len(allowlisted_hits)})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
