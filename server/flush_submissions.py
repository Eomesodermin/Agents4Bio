#!/usr/bin/env python3
"""Separate privileged batch flusher for validated submissions in `submit_queue.sqlite`.

Reads `status='queued'` rows in FIFO order under an exclusive non-blocking `flock`
on `.flush.lock`, re-verifies SHA-256 blob integrity and PMCID/PMID/DOI uniqueness
against fresh `origin/main`, builds clean index-only git commit(s) without ever
checking out untrusted files into the working tree, and optionally pushes / opens PRs.
"""

from __future__ import annotations

import argparse
import base64
from bisect import bisect_right
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import http.client
import importlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_MAX_BATCH = 25
DEFAULT_BASE_REF = "origin/main"
DEFAULT_REMOTE = "origin"
DEFAULT_AUTHOR_NAME = "a4b-submit-bot"
DEFAULT_AUTHOR_EMAIL = "a4b-submit-bot@users.noreply.github.com"
DEFAULT_PR_TIMEOUT_SECONDS = 86400
DEFAULT_PR_ALERT_SECONDS = 21600
MAX_PRIVATE_KEY_BYTES = 64 * 1024
FLUSH_USER_AGENT = "Python-urllib/3"

_APP_ID_RE = re.compile(r"^[1-9][0-9]{0,19}$")
_GATE_VAL_CACHE: dict[Path, Any] = {}

PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
SUBMISSION_ID_RE = re.compile(
    r"^(?:sub_[0-9a-f]{16,32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
)
ALLOWED_TOP_FILES = frozenset({"paper.yaml", "experiments.yaml", "claims.yaml", "data.yaml"})
REQUIRED_TOP_FILES = frozenset({"paper.yaml", "experiments.yaml", "claims.yaml"})
_REFUSED_SUBDIRS = frozenset({"reviews", "confirmations", "reproductions"})
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

MAX_YAML_DEPTH = 12
MAX_INT_TEXT = 64

_YAML_BOOL_MAP: dict[str, bool] = {
    "true": True,
    "True": True,
    "TRUE": True,
    "yes": True,
    "Yes": True,
    "YES": True,
    "on": True,
    "On": True,
    "ON": True,
    "false": False,
    "False": False,
    "FALSE": False,
    "no": False,
    "No": False,
    "NO": False,
    "off": False,
    "Off": False,
    "OFF": False,
}
_YAML_NULL_WORDS = frozenset({"", "null", "Null", "NULL", "~"})
_YAML_DEC_INT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9_]*)$")
_YAML_OCT_INT_RE = re.compile(r"^[+-]?0o[0-7_]+$")
_YAML_HEX_INT_RE = re.compile(r"^[+-]?0x[0-9a-fA-F_]+$")
_YAML_FLOAT_RE = re.compile(
    r"^[+-]?(?:(?:[0-9][0-9_]*\.[0-9_]*|\.[0-9][0-9_]*)(?:[eE][+-]?[0-9_]+)?|[0-9][0-9_]*[eE][+-]?[0-9_]+)$"
)
_YAML_FORBIDDEN_START_CHARS = ("&", "*", "!", "%", "?")
_BLOCK_SCALAR_HEADER_RE = re.compile(r"^([|>])(?:([+-])([1-9])?|([1-9])([+-])?)?$")


class FlushError(RuntimeError):
    """Raised when flusher configuration, lock acquisition, or git operation fails."""


class FlushLockHeldError(FlushError):
    """Raised when `.flush.lock` is already held by another flusher process."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r}")


def _strip_yaml_comment(text: str) -> str:
    """Strip inline `#` comment at start or preceded by space/tab."""
    if text.startswith("#"):
        return ""
    m = re.search(r"[ \t]#", text)
    return text[: m.start()] if m else text


def _parse_yaml_plain_scalar(raw: str) -> Any:
    s = raw.strip(" \t")
    if s in _YAML_NULL_WORDS:
        return None
    if s in _YAML_BOOL_MAP:
        return _YAML_BOOL_MAP[s]
    if _YAML_DEC_INT_RE.fullmatch(s):
        if len(s) > MAX_INT_TEXT:
            raise ValueError(f"YAML integer exceeds {MAX_INT_TEXT} characters")
        return int(s.replace("_", ""), 10)
    if _YAML_OCT_INT_RE.fullmatch(s):
        if len(s) > MAX_INT_TEXT:
            raise ValueError(f"YAML integer exceeds {MAX_INT_TEXT} characters")
        return int(s.replace("_", ""), 8)
    if _YAML_HEX_INT_RE.fullmatch(s):
        if len(s) > MAX_INT_TEXT:
            raise ValueError(f"YAML integer exceeds {MAX_INT_TEXT} characters")
        return int(s.replace("_", ""), 16)
    if s in {".inf", ".Inf", ".INF", "+.inf", "+.Inf", "+.INF"}:
        return float("inf")
    if s in {"-.inf", "-.Inf", "-.INF"}:
        return float("-inf")
    if s in {".nan", ".NaN", ".NAN"}:
        return float("nan")
    if _YAML_FLOAT_RE.fullmatch(s):
        return float(s.replace("_", ""))
    return s


def _scan_double_quoted_at(text: str, pos: int) -> tuple[str, int]:
    assert text[pos] == '"'
    i = pos + 1
    n = len(text)
    out: list[str] = []
    simple_escapes = {
        '"': '"',
        "\\": "\\",
        "/": "/",
        "0": "\x00",
        "a": "\a",
        "b": "\b",
        "t": "\t",
        "\t": "\t",
        "n": "\n",
        "v": "\v",
        "f": "\f",
        "r": "\r",
        "e": "\x1b",
        " ": " ",
        "N": "\x85",
        "_": "\xa0",
        "L": "\u2028",
        "P": "\u2029",
    }
    while i < n:
        ch = text[i]
        if ch == '"':
            return "".join(out), i + 1
        if ch == "\\":
            i += 1
            if i >= n:
                raise ValueError("unterminated escape in double-quoted YAML string")
            esc = text[i]
            if esc == "\n":
                i += 1
                while i < n and text[i] in (" ", "\t"):
                    i += 1
                continue
            if esc in simple_escapes:
                out.append(simple_escapes[esc])
                i += 1
                continue
            if esc in ("x", "u", "U"):
                width = {"x": 2, "u": 4, "U": 8}[esc]
                hex_part = text[i + 1 : i + 1 + width]
                if len(hex_part) != width or not re.fullmatch(r"[0-9a-fA-F]+", hex_part):
                    raise ValueError(f"invalid \\{esc} escape in double-quoted YAML string")
                out.append(chr(int(hex_part, 16)))
                i += 1 + width
                continue
            raise ValueError(f"unsupported escape \\{esc} in double-quoted YAML string")
        if ch == "\n":
            # YAML folds single newlines to spaces and keeps blank lines.
            while out and out[-1] in (" ", "\t"):
                out.pop()
            newlines = 0
            while i < n and text[i] in (" ", "\t", "\n"):
                if text[i] == "\n":
                    newlines += 1
                i += 1
            out.append(" " if newlines == 1 else "\n" * (newlines - 1))
            continue
        out.append(ch)
        i += 1
    raise ValueError("unterminated double-quoted YAML string")


def _scan_single_quoted_at(text: str, pos: int) -> tuple[str, int]:
    assert text[pos] == "'"
    i = pos + 1
    n = len(text)
    out: list[str] = []
    while i < n:
        ch = text[i]
        if ch == "'":
            if i + 1 < n and text[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            return "".join(out), i + 1
        if ch == "\n":
            while out and out[-1] in (" ", "\t"):
                out.pop()
            newlines = 0
            while i < n and text[i] in (" ", "\t", "\n"):
                if text[i] == "\n":
                    newlines += 1
                i += 1
            out.append(" " if newlines == 1 else "\n" * (newlines - 1))
            continue
        out.append(ch)
        i += 1
    raise ValueError("unterminated single-quoted YAML string")


def _skip_flow_ws_and_comments(text: str, pos: int) -> int:
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch in (" ", "\t", "\n"):
            pos += 1
        elif ch == "#" and (pos == 0 or text[pos - 1] in (" ", "\t", "\n", "{", "[", ",")):
            nl = text.find("\n", pos)
            if nl < 0:
                return n
            pos = nl + 1
        else:
            break
    return pos


def _parse_flow_node(text: str, pos: int, depth: int, *, as_key: bool = False) -> tuple[Any, int]:
    pos = _skip_flow_ws_and_comments(text, pos)
    n = len(text)
    if pos >= n:
        raise ValueError("unexpected end of YAML flow collection")
    ch = text[pos]
    if ch in _YAML_FORBIDDEN_START_CHARS:
        raise ValueError(f"unsupported YAML syntax {ch!r} in flow collection")
    if ch == '"':
        return _scan_double_quoted_at(text, pos)
    if ch == "'":
        return _scan_single_quoted_at(text, pos)
    if ch == "{":
        if depth + 1 > MAX_YAML_DEPTH:
            raise ValueError(f"YAML nesting depth exceeds {MAX_YAML_DEPTH}")
        pos += 1
        mapping: dict[Any, Any] = {}
        pos = _skip_flow_ws_and_comments(text, pos)
        if pos < n and text[pos] == "}":
            return mapping, pos + 1
        while True:
            pos = _skip_flow_ws_and_comments(text, pos)
            if pos >= n:
                raise ValueError("unterminated YAML flow mapping")
            if text[pos] == "}":
                return mapping, pos + 1
            key_was_quoted = text[pos] in ('"', "'")
            key, pos = _parse_flow_node(text, pos, depth + 1, as_key=True)
            if key == "<<":
                raise ValueError("YAML merge keys ('<<') are not allowed")
            try:
                hash(key)
            except TypeError as exc:
                raise ValueError(f"unhashable YAML mapping key ({exc})") from exc
            if key in mapping:
                raise ValueError(f"duplicate YAML mapping key {key!r}")
            pos = _skip_flow_ws_and_comments(text, pos)
            if pos >= n or text[pos] != ":":
                raise ValueError(f"expected ':' after flow mapping key {key!r}")
            pos += 1
            if not key_was_quoted and pos < n and text[pos] not in (" ", "\t", "\n", ",", "}", "]", "#"):
                raise ValueError(f"expected space after ':' in flow mapping for key {key!r}")
            pos = _skip_flow_ws_and_comments(text, pos)
            if pos < n and text[pos] in (",", "}"):
                val: Any = None
            else:
                val, pos = _parse_flow_node(text, pos, depth + 1, as_key=False)
            mapping[key] = val
            pos = _skip_flow_ws_and_comments(text, pos)
            if pos < n and text[pos] == ",":
                pos += 1
                continue
            if pos < n and text[pos] == "}":
                return mapping, pos + 1
            raise ValueError("expected ',' or '}' in YAML flow mapping")
    if ch == "[":
        if depth + 1 > MAX_YAML_DEPTH:
            raise ValueError(f"YAML nesting depth exceeds {MAX_YAML_DEPTH}")
        pos += 1
        items: list[Any] = []
        pos = _skip_flow_ws_and_comments(text, pos)
        if pos < n and text[pos] == "]":
            return items, pos + 1
        while True:
            pos = _skip_flow_ws_and_comments(text, pos)
            if pos >= n:
                raise ValueError("unterminated YAML flow sequence")
            if text[pos] == "]":
                return items, pos + 1
            item, pos = _parse_flow_node(text, pos, depth + 1, as_key=False)
            items.append(item)
            pos = _skip_flow_ws_and_comments(text, pos)
            if pos < n and text[pos] == ",":
                pos += 1
                continue
            if pos < n and text[pos] == "]":
                return items, pos + 1
            raise ValueError("expected ',' or ']' in YAML flow sequence")

    # Plain flow scalar
    start = pos
    while pos < n:
        c = text[pos]
        if c in (",", "}", "]", "\n"):
            break
        if c == "#" and pos > start and text[pos - 1] in (" ", "\t"):
            break
        if as_key and c == ":" and (pos + 1 >= n or text[pos + 1] in (" ", "\t", "\n", ",", "}", "]", "#")):
            break
        if c in ("{", "["):
            raise ValueError(f"unexpected {c!r} inside plain flow scalar")
        pos += 1
    raw = text[start:pos].strip(" \t")
    if not raw:
        raise ValueError("empty scalar in YAML flow collection")
    return _parse_yaml_plain_scalar(raw), pos


class _StdlibYamlParser:
    """Pure-stdlib YAML parser supporting block/flow mappings, sequences, block scalars, and strict duplicate keys."""

    def __init__(self, raw_text: str) -> None:
        if "\x00" in raw_text:
            raise ValueError("NUL byte is not allowed in YAML")
        text = raw_text.replace("\r\n", "\n")
        if "\r" in text:
            raise ValueError("bare carriage return is not allowed in YAML")
        self.text = text
        self.lines = text.split("\n")
        self.line_starts: list[int] = []
        offset = 0
        for ln in self.lines:
            self.line_starts.append(offset)
            offset += len(ln) + 1
        self.idx = 0

    def _indent_and_rest(self, line_idx: int) -> tuple[int, str]:
        line = self.lines[line_idx]
        i = 0
        n = len(line)
        while i < n and line[i] == " ":
            i += 1
        if i < n and line[i] == "\t":
            raise ValueError(f"line {line_idx + 1}: tabs are not allowed in YAML indentation")
        return i, line[i:]

    def _is_ignorable(self, line_idx: int) -> bool:
        _, rest = self._indent_and_rest(line_idx)
        return not rest.strip(" \t") or rest.startswith("#")

    def _skip_ignorable(self) -> None:
        while self.idx < len(self.lines) and self._is_ignorable(self.idx):
            self.idx += 1

    def _is_doc_marker(self, line_idx: int) -> str | None:
        indent, rest = self._indent_and_rest(line_idx)
        if indent != 0:
            return None
        s = rest.rstrip(" \t")
        if s == "---" or s.startswith("--- ") or s.startswith("---\t"):
            return "---"
        if s == "..." or s.startswith("... ") or s.startswith("...\t"):
            return "..."
        return None

    def _next_content_indent(self) -> int | None:
        saved = self.idx
        self._skip_ignorable()
        if self.idx >= len(self.lines) or self._is_doc_marker(self.idx) is not None:
            self.idx = saved
            return None
        indent, _ = self._indent_and_rest(self.idx)
        self.idx = saved
        return indent

    def _split_mapping_text(self, rest: str, line_idx: int, col: int) -> tuple[Any, int] | None:
        """If `rest` starts with a mapping key, return `(key, value_start_col_in_line)`."""
        if not rest:
            return None
        if rest[0] in ("'", '"'):
            abs_start = self.line_starts[line_idx] + col
            key, abs_end = (
                _scan_double_quoted_at(self.text, abs_start)
                if rest[0] == '"'
                else _scan_single_quoted_at(self.text, abs_start)
            )
            end_line = bisect_right(self.line_starts, abs_end - 1) - 1
            if end_line != line_idx:
                raise ValueError(f"line {line_idx + 1}: multiline quoted mapping keys are not supported")
            end_col = abs_end - self.line_starts[line_idx]
            line = self.lines[line_idx]
            while end_col < len(line) and line[end_col] in (" ", "\t"):
                end_col += 1
            if end_col < len(line) and line[end_col] == ":":
                if end_col + 1 == len(line) or line[end_col + 1] in (" ", "\t"):
                    return key, end_col + 1
            return None

        if rest[0] in ("-", "{", "[", "|", ">", *_YAML_FORBIDDEN_START_CHARS):
            return None
        for i, ch in enumerate(rest):
            if ch == "#" and (i == 0 or rest[i - 1] in (" ", "\t")):
                return None
            if ch == ":" and (i + 1 == len(rest) or rest[i + 1] in (" ", "\t")):
                raw_key = rest[:i].rstrip(" \t")
                if any(c in raw_key for c in ("{", "}", "[", "]")):
                    return None
                return _parse_yaml_plain_scalar(raw_key), col + i + 1
        return None

    def _parse_block_scalar(self, header: str, parent_indent: int, line_idx: int) -> str:
        clean = _strip_yaml_comment(header).strip(" \t")
        m = _BLOCK_SCALAR_HEADER_RE.fullmatch(clean)
        if not m:
            raise ValueError(f"line {line_idx + 1}: invalid block scalar header {clean!r}")
        style = m.group(1)
        chomp = m.group(2) or m.group(5) or ""
        indent_digit = m.group(3) or m.group(4)

        i = line_idx + 1
        content_indent: int | None = (max(0, parent_indent) + int(indent_digit)) if indent_digit else None
        max_blank_spaces = 0
        raw_lines: list[str] = []

        if content_indent is None:
            while i < len(self.lines):
                ln = self.lines[i]
                if "\t" in ln[: len(ln) - len(ln.lstrip(" \t"))]:
                    raise ValueError(f"line {i + 1}: tabs are not allowed in YAML indentation")
                stripped = ln.lstrip(" ")
                if not stripped:
                    max_blank_spaces = max(max_blank_spaces, len(ln))
                    raw_lines.append("")
                    i += 1
                    continue
                ind = len(ln) - len(stripped)
                if ind <= parent_indent:
                    break
                content_indent = ind
                break
            if content_indent is None:
                self.idx = i
                return "\n" * len(raw_lines) if chomp == "+" and raw_lines else ""
            if max_blank_spaces > content_indent:
                raise ValueError(f"line {i + 1}: leading blank line indentation exceeds block scalar indent")

        while i < len(self.lines):
            ln = self.lines[i]
            lead_ws = len(ln) - len(ln.lstrip(" \t"))
            if "\t" in ln[:lead_ws]:
                raise ValueError(f"line {i + 1}: tabs are not allowed in YAML indentation")
            stripped = ln.lstrip(" ")
            if not stripped:
                if len(ln) > content_indent:
                    raw_lines.append(ln[content_indent:])
                else:
                    raw_lines.append("")
                i += 1
                continue
            ind = len(ln) - len(stripped)
            if ind < content_indent:
                break
            raw_lines.append(ln[content_indent:])
            i += 1

        self.idx = i
        trailing_empty = 0
        while raw_lines and raw_lines[-1] == "":
            raw_lines.pop()
            trailing_empty += 1

        if not raw_lines:
            return ("\n" * trailing_empty) if chomp == "+" else ""

        if style == "|":
            body = "\n".join(raw_lines)
        else:
            # Folded block scalar: single newlines between non-indented lines become spaces.
            parts: list[str] = []
            idx = 0
            while idx < len(raw_lines):
                cur = raw_lines[idx]
                if cur == "":
                    parts.append("\n")
                    idx += 1
                    continue
                parts.append(cur)
                if idx + 1 < len(raw_lines):
                    nxt = raw_lines[idx + 1]
                    cur_ind = cur.startswith((" ", "\t"))
                    nxt_ind = nxt.startswith((" ", "\t"))
                    if nxt == "" or cur_ind or nxt_ind:
                        parts.append("\n")
                    else:
                        parts.append(" ")
                idx += 1
            body = "".join(parts)

        if chomp == "-":
            return body
        if chomp == "+":
            return body + "\n" + ("\n" * trailing_empty)
        return body + "\n"

    def _parse_inline_or_multiline_value(self, line_idx: int, val_col: int, min_cont_indent: int, depth: int) -> Any:
        line = self.lines[line_idx]
        n = len(line)
        while val_col < n and line[val_col] in (" ", "\t"):
            val_col += 1
        rest = line[val_col:]

        if not rest or rest.startswith("#"):
            self.idx = line_idx + 1
            nxt_ind = self._next_content_indent()
            if nxt_ind is not None and nxt_ind > min_cont_indent:
                return self._parse_block_at(nxt_ind, depth + 1)
            if nxt_ind is not None and nxt_ind == min_cont_indent:
                self._skip_ignorable()
                _, nxt_rest = self._indent_and_rest(self.idx)
                if nxt_rest == "-" or nxt_rest.startswith(("- ", "-\t")):
                    return self._parse_block_sequence(nxt_ind, depth + 1)
            return None

        if rest[0] in _YAML_FORBIDDEN_START_CHARS:
            raise ValueError(f"line {line_idx + 1}: unsupported YAML syntax {rest[0]!r}")

        if rest[0] in ("|", ">"):
            return self._parse_block_scalar(rest, min_cont_indent, line_idx)

        if rest[0] in ("{", "["):
            abs_pos = self.line_starts[line_idx] + val_col
            val, abs_end = _parse_flow_node(self.text, abs_pos, depth, as_key=False)
            end_line = bisect_right(self.line_starts, max(abs_pos, abs_end - 1)) - 1
            end_col = abs_end - self.line_starts[end_line]
            trailing = self.lines[end_line][end_col:].lstrip(" \t")
            if trailing and not trailing.startswith("#"):
                raise ValueError(f"line {end_line + 1}: unexpected trailing content after YAML flow collection")
            self.idx = end_line + 1
            return val

        if rest[0] in ('"', "'"):
            abs_pos = self.line_starts[line_idx] + val_col
            val, abs_end = (
                _scan_double_quoted_at(self.text, abs_pos)
                if rest[0] == '"'
                else _scan_single_quoted_at(self.text, abs_pos)
            )
            end_line = bisect_right(self.line_starts, max(abs_pos, abs_end - 1)) - 1
            end_col = abs_end - self.line_starts[end_line]
            trailing = self.lines[end_line][end_col:].lstrip(" \t")
            if trailing and not trailing.startswith("#"):
                raise ValueError(f"line {end_line + 1}: unexpected trailing content after quoted YAML scalar")
            self.idx = end_line + 1
            return val

        # Plain scalar (with possible multiline continuation lines indented deeper than min_cont_indent)
        first_chunk = _strip_yaml_comment(rest).strip(" \t")
        chunks: list[str] = [first_chunk]
        i = line_idx + 1
        pending_blanks = 0
        while i < len(self.lines):
            if self._is_doc_marker(i) is not None:
                break
            ind, nxt_rest = self._indent_and_rest(i)
            if not nxt_rest.strip(" \t"):
                pending_blanks += 1
                i += 1
                continue
            if nxt_rest.startswith("#"):
                break
            if ind <= min_cont_indent:
                break
            if nxt_rest == "-" or nxt_rest.startswith(("- ", "-\t")):
                break
            if nxt_rest[0] in _YAML_FORBIDDEN_START_CHARS:
                raise ValueError(f"line {i + 1}: unsupported YAML syntax {nxt_rest[0]!r}")
            cont = _strip_yaml_comment(nxt_rest).strip(" \t")
            if not cont:
                break
            if pending_blanks:
                chunks.append("\n" * pending_blanks + cont)
                pending_blanks = 0
            else:
                chunks.append(" " + cont)
            i += 1
        self.idx = i - pending_blanks if pending_blanks and i == len(self.lines) else i
        return _parse_yaml_plain_scalar("".join(chunks))

    def _parse_block_mapping(
        self,
        base_indent: int,
        depth: int,
        *,
        first_line: tuple[int, Any, int] | None = None,
    ) -> dict[Any, Any]:
        if depth > MAX_YAML_DEPTH:
            raise ValueError(f"YAML nesting depth exceeds {MAX_YAML_DEPTH}")
        mapping: dict[Any, Any] = {}
        pending_first = first_line
        while True:
            if pending_first is not None:
                line_idx, key, val_col = pending_first
                pending_first = None
            else:
                self._skip_ignorable()
                if self.idx >= len(self.lines) or self._is_doc_marker(self.idx) is not None:
                    break
                indent, rest = self._indent_and_rest(self.idx)
                if indent < base_indent:
                    break
                if indent > base_indent:
                    raise ValueError(f"line {self.idx + 1}: unexpected indentation in YAML mapping")
                if rest == "-" or rest.startswith(("- ", "-\t")):
                    break
                kv = self._split_mapping_text(rest, self.idx, indent)
                if kv is None:
                    raise ValueError(f"line {self.idx + 1}: expected 'key: value' mapping entry")
                line_idx = self.idx
                key, val_col = kv

            if key == "<<":
                raise ValueError(f"line {line_idx + 1}: YAML merge keys ('<<') are not allowed")
            try:
                hash(key)
            except TypeError as exc:
                raise ValueError(f"line {line_idx + 1}: unhashable YAML mapping key ({exc})") from exc
            if key in mapping:
                raise ValueError(f"line {line_idx + 1}: duplicate YAML mapping key {key!r}")
            mapping[key] = self._parse_inline_or_multiline_value(line_idx, val_col, base_indent, depth)
        return mapping

    def _parse_block_sequence(self, base_indent: int, depth: int) -> list[Any]:
        if depth > MAX_YAML_DEPTH:
            raise ValueError(f"YAML nesting depth exceeds {MAX_YAML_DEPTH}")
        items: list[Any] = []
        while True:
            self._skip_ignorable()
            if self.idx >= len(self.lines) or self._is_doc_marker(self.idx) is not None:
                break
            indent, rest = self._indent_and_rest(self.idx)
            if indent < base_indent:
                break
            if indent > base_indent:
                raise ValueError(f"line {self.idx + 1}: unexpected indentation in YAML sequence")
            if not (rest == "-" or rest.startswith(("- ", "-\t"))):
                break

            line_idx = self.idx
            col = indent + 1
            line = self.lines[line_idx]
            while col < len(line) and line[col] in (" ", "\t"):
                col += 1
            after_dash = line[col:]

            if not after_dash or after_dash.startswith("#"):
                self.idx = line_idx + 1
                nxt_ind = self._next_content_indent()
                if nxt_ind is not None and nxt_ind > base_indent:
                    items.append(self._parse_block_at(nxt_ind, depth + 1))
                else:
                    items.append(None)
                continue

            if after_dash == "-" or after_dash.startswith(("- ", "-\t")):
                raise ValueError(f"line {line_idx + 1}: compact nested sequence syntax is unsupported")

            kv = self._split_mapping_text(after_dash, line_idx, col)
            if kv is not None:
                key, val_col = kv
                items.append(self._parse_block_mapping(col, depth + 1, first_line=(line_idx, key, val_col)))
                continue

            items.append(self._parse_inline_or_multiline_value(line_idx, col, base_indent, depth))
        return items

    def _parse_block_at(self, base_indent: int, depth: int) -> Any:
        self._skip_ignorable()
        if self.idx >= len(self.lines) or self._is_doc_marker(self.idx) is not None:
            return None
        indent, rest = self._indent_and_rest(self.idx)
        if indent != base_indent:
            raise ValueError(f"line {self.idx + 1}: unexpected indentation {indent} (expected {base_indent})")
        if rest == "-" or rest.startswith(("- ", "-\t")):
            return self._parse_block_sequence(base_indent, depth)
        if rest[0] in ("{", "["):
            abs_pos = self.line_starts[self.idx] + indent
            val, abs_end = _parse_flow_node(self.text, abs_pos, depth, as_key=False)
            end_line = bisect_right(self.line_starts, max(abs_pos, abs_end - 1)) - 1
            end_col = abs_end - self.line_starts[end_line]
            trailing = self.lines[end_line][end_col:].lstrip(" \t")
            if trailing and not trailing.startswith("#"):
                raise ValueError(f"line {end_line + 1}: unexpected trailing content after YAML flow collection")
            self.idx = end_line + 1
            return val
        kv = self._split_mapping_text(rest, self.idx, indent)
        if kv is not None:
            return self._parse_block_mapping(base_indent, depth)
        return self._parse_inline_or_multiline_value(self.idx, indent, base_indent - 1, depth)

    def parse(self) -> Any:
        self._skip_ignorable()
        if self.idx >= len(self.lines):
            return None
        if self._is_doc_marker(self.idx) == "---":
            _, rest = self._indent_and_rest(self.idx)
            trailing = rest[3:].lstrip(" \t")
            if trailing and not trailing.startswith("#"):
                val = self._parse_inline_or_multiline_value(self.idx, 3, -1, 0)
            else:
                self.idx += 1
                self._skip_ignorable()
                if self.idx >= len(self.lines) or self._is_doc_marker(self.idx) == "...":
                    val = None
                elif self._is_doc_marker(self.idx) == "---":
                    raise ValueError("multiple YAML documents are not allowed")
                else:
                    indent, _ = self._indent_and_rest(self.idx)
                    val = self._parse_block_at(indent, 1)
        elif self._is_doc_marker(self.idx) == "...":
            val = None
        else:
            indent, _ = self._indent_and_rest(self.idx)
            val = self._parse_block_at(indent, 1)

        self._skip_ignorable()
        if self.idx < len(self.lines):
            marker = self._is_doc_marker(self.idx)
            if marker == "...":
                trailing = self.lines[self.idx][3:].lstrip(" \t")
                if trailing and not trailing.startswith("#"):
                    raise ValueError(f"line {self.idx + 1}: unexpected content after '...' document end marker")
                self.idx += 1
                self._skip_ignorable()
                if self.idx < len(self.lines):
                    raise ValueError(f"line {self.idx + 1}: unexpected trailing content after '...'")
            elif marker == "---":
                raise ValueError(f"line {self.idx + 1}: multiple YAML documents are not allowed")
            else:
                raise ValueError(f"line {self.idx + 1}: unexpected trailing YAML content")
        return val


def parse_yaml_stdlib(raw_text: str) -> Any:
    """Parse a single YAML/JSON document using pure stdlib, rejecting duplicate mapping keys."""
    return _StdlibYamlParser(raw_text).parse()


def _norm_optional_scalar(val: Any) -> str | None:
    if val is None or isinstance(val, (bool, dict, list)):
        return None
    s = str(val).strip()
    return s or None


def _extract_paper_ids_from_doc(doc: Any) -> dict[str, str | None]:
    if not isinstance(doc, dict):
        raise ValueError("paper.yaml must be a YAML mapping")
    prov = doc.get("provenance")
    if "provenance" in doc and prov is not None and not isinstance(prov, dict):
        raise ValueError("paper.yaml provenance must be a YAML mapping")
    contributor: str | None = None
    contributor_id: str | None = None
    if isinstance(prov, dict):
        contributor = _norm_optional_scalar(prov.get("contributor"))
        raw_cid = prov.get("contributor_id")
        if raw_cid is not None:
            if isinstance(raw_cid, bool) or not isinstance(raw_cid, int):
                raise ValueError("paper.yaml provenance.contributor_id must be an integer")
            contributor_id = str(raw_cid)
    return {
        "pmcid": _norm_optional_scalar(doc.get("pmcid")),
        "pmid": _norm_optional_scalar(doc.get("pmid")),
        "doi": _norm_optional_scalar(doc.get("doi")),
        "paper_id": _norm_optional_scalar(doc.get("paper_id")),
        "contributor": contributor,
        "contributor_id": contributor_id,
    }


def _extract_paper_ids_stdlib(raw_text: str) -> dict[str, str | None]:
    return _extract_paper_ids_from_doc(parse_yaml_stdlib(raw_text))


def _load_gate_validation_module(repo_root: Path | None = None) -> Any:
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(repo_root.resolve())
    candidates.append(Path(__file__).resolve().parents[1])
    for root in candidates:
        scripts_dir = root / "scripts"
        common_py = scripts_dir / "_paper_gate" / "common.py"
        val_py = scripts_dir / "_paper_gate" / "validation.py"
        if (
            common_py.is_file()
            and not common_py.is_symlink()
            and val_py.is_file()
            and not val_py.is_symlink()
        ):
            cached = _GATE_VAL_CACHE.get(root)
            if cached is not None:
                return cached
            scripts_str = str(scripts_dir)
            if scripts_str not in sys.path:
                sys.path.insert(0, scripts_str)
            mod = importlib.import_module("_paper_gate.validation")
            _GATE_VAL_CACHE[root] = mod
            return mod
    raise FlushError("required scripts/_paper_gate/validation.py module not found")


def _norm_doi(doi: str | None) -> str | None:
    if not doi:
        return None
    cleaned = re.sub(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", doi.strip())
    return cleaned.lower() or None


def _validate_rel_filename(raw_name: Any) -> str:
    if not isinstance(raw_name, str) or not raw_name:
        raise ValueError("filename must be a non-empty string")
    if "\x00" in raw_name or "\\" in raw_name or ":" in raw_name:
        raise ValueError(f"disallowed character in filename {raw_name!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name):
        raise ValueError(f"control character in filename {raw_name!r}")
    if raw_name.startswith("/") or raw_name.endswith("/"):
        raise ValueError(f"filename must be relative: {raw_name!r}")
    parts = raw_name.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        raise ValueError(f"path traversal refused in {raw_name!r}")
    if parts[0] in _REFUSED_SUBDIRS:
        raise ValueError(f"{raw_name!r}: reviews/, confirmations/, and reproductions/ are not accepted")
    if raw_name in ALLOWED_TOP_FILES:
        return raw_name
    raise ValueError(f"disallowed entry file {raw_name!r}")


def _git(
    repo_root: Path,
    *args: str,
    input_bytes: bytes | None = None,
    env_extra: dict[str, str] | None = None,
    check: bool = True,
    redact_secrets: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[bytes]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "GIT_TERMINAL_PROMPT": "0",
    }
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        input=input_bytes,
        capture_output=True,
        env=env,
        timeout=120,
        check=False,
    )
    if check and proc.returncode != 0:
        cmd_desc = " ".join(args)
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        for secret in redact_secrets:
            if secret:
                cmd_desc = cmd_desc.replace(secret, "<redacted>")
                err = err.replace(secret, "<redacted>")
        raise FlushError(f"git {cmd_desc} failed (rc={proc.returncode}): {err[:400]}")
    return proc


def _resolve_git_dir(repo_root: Path) -> Path:
    raw = _git(repo_root, "rev-parse", "--git-dir").stdout.decode("utf-8").strip()
    p = Path(raw)
    return p if p.is_absolute() else (repo_root / p).resolve()


def _read_blobs_cat_file_batch(repo_root: Path, blob_shas: list[str]) -> dict[str, bytes]:
    """Read many git blob objects in a single `git cat-file --batch` call."""
    if not blob_shas:
        return {}
    unique_shas = list(dict.fromkeys(blob_shas))
    input_bytes = ("\n".join(unique_shas) + "\n").encode("ascii")
    proc = _git(repo_root, "cat-file", "--batch", input_bytes=input_bytes)
    raw = proc.stdout
    out: dict[str, bytes] = {}
    pos = 0
    total = len(raw)
    for expected_sha in unique_shas:
        nl = raw.find(b"\n", pos)
        if nl < 0:
            raise FlushError("unexpected EOF in git cat-file --batch output")
        header = raw[pos:nl].decode("ascii", errors="replace")
        pos = nl + 1
        if header.endswith(" missing"):
            continue
        parts = header.split()
        if len(parts) != 3 or not parts[2].isdigit():
            raise FlushError(f"unexpected git cat-file --batch header {header!r}")
        obj_sha, _obj_type, size_str = parts
        size = int(size_str)
        end = pos + size
        if end > total:
            raise FlushError(f"truncated blob payload for {obj_sha} in git cat-file --batch")
        out[obj_sha] = raw[pos:end]
        pos = end + 1 if end < total and raw[end : end + 1] == b"\n" else end
    return out


def _collect_main_index(
    repo_root: Path,
    base_ref: str,
) -> tuple[str, dict[str, dict[str, str | None]], set[str], set[str], set[str], list[dict[str, str]]]:
    """Inspect `<base_ref>` tree via single `git cat-file --batch` pass without touching working tree.

    Unparseable pre-existing `paper.yaml` entries are recorded and skipped rather than aborting.
    Returns `(base_sha, folders_by_rel, seen_pmcids, seen_pmids, seen_dois, skipped_main_papers)`.
    """
    base_sha = _git(repo_root, "rev-parse", "--verify", f"{base_ref}^{{commit}}").stdout.decode("ascii").strip()
    ls_proc = _git(repo_root, "ls-tree", "-r", "-z", base_sha, "--", "papers/")

    paper_yaml_entries: list[tuple[str, str, str]] = []
    folders_by_rel: dict[str, dict[str, str | None]] = {}
    seen_pmcids: set[str] = set()
    for entry in ls_proc.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        meta_parts = meta.split()
        blob_sha = meta_parts[2] if len(meta_parts) >= 3 else ""
        parts = path.split("/")
        if len(parts) >= 3 and parts[0] == "papers":
            folder_rel = f"papers/{parts[1]}/{parts[2]}"
            folders_by_rel.setdefault(folder_rel, {})
            if PMCID_RE.fullmatch(parts[2]):
                seen_pmcids.add(parts[2])
            if len(parts) == 4 and parts[3] == "paper.yaml" and blob_sha:
                paper_yaml_entries.append((folder_rel, path, blob_sha))

    seen_pmids: set[str] = set()
    seen_dois: set[str] = set()
    skipped_main_papers: list[dict[str, str]] = []
    gate_val = _load_gate_validation_module(repo_root)

    blobs_by_sha = _read_blobs_cat_file_batch(repo_root, [sha for _, _, sha in paper_yaml_entries])
    for folder_rel, rel_path, blob_sha in paper_yaml_entries:
        raw_blob = blobs_by_sha.get(blob_sha)
        if raw_blob is None:
            reason = f"missing blob {blob_sha} for {rel_path}"
            skipped_main_papers.append({"path": rel_path, "reason": reason})
            print(f"warning: skipping {rel_path} on {base_ref}: {reason}", file=sys.stderr)
            continue
        blob_text = raw_blob.decode("utf-8", errors="replace")
        try:
            ids = _extract_paper_ids_stdlib(blob_text)
        except ValueError as exc:
            reason = str(exc)
            skipped_main_papers.append({"path": rel_path, "reason": reason})
            print(f"warning: falling back to regex for {rel_path} on {base_ref}: {reason}", file=sys.stderr)
            try:
                ids = gate_val._extract_paper_ids_yaml_safe(blob_text, rel_path)
            except ImportError:
                ids = gate_val.extract_paper_ids_regex(blob_text)
            for id_key in ("pmcid", "pmid", "doi", "paper_id", "contributor"):
                raw_val = ids.get(id_key)
                if isinstance(raw_val, str):
                    cleaned = re.sub(r"^(?:!![A-Za-z0-9_.-]+|![^\s]+)\s+", "", raw_val).strip()
                    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
                        cleaned = cleaned[1:-1].strip()
                    ids[id_key] = cleaned or None
        folders_by_rel[folder_rel] = ids
        folder_pmcid = Path(rel_path).parent.name
        if PMCID_RE.fullmatch(folder_pmcid):
            seen_pmcids.add(folder_pmcid)
        if ids.get("pmcid"):
            seen_pmcids.add(str(ids["pmcid"]))
        if ids.get("pmid"):
            seen_pmids.add(str(ids["pmid"]))
        nd = _norm_doi(ids.get("doi"))
        if nd:
            seen_dois.add(nd)

    return base_sha, folders_by_rel, seen_pmcids, seen_pmids, seen_dois, skipped_main_papers


def _collect_main_folder_hashes(
    repo_root: Path,
    base_ref: str,
    target_folders: set[str],
) -> dict[str, dict[str, str]]:
    """Return `{folder_rel: {rel_file: sha256_hex}}` for `target_folders` present on `<base_ref>`."""
    if not target_folders:
        return {}
    base_sha = _git(repo_root, "rev-parse", "--verify", f"{base_ref}^{{commit}}").stdout.decode("ascii").strip()
    ls_proc = _git(repo_root, "ls-tree", "-r", "-z", base_sha, "--", "papers/")

    wanted_entries: list[tuple[str, str, str]] = []
    for entry in ls_proc.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        meta_parts = meta.split()
        blob_sha = meta_parts[2] if len(meta_parts) >= 3 else ""
        parts = path.split("/")
        if len(parts) >= 4 and parts[0] == "papers" and blob_sha:
            folder_rel = f"papers/{parts[1]}/{parts[2]}"
            if folder_rel in target_folders:
                wanted_entries.append((folder_rel, "/".join(parts[3:]), blob_sha))

    if not wanted_entries:
        return {}
    blobs_by_sha = _read_blobs_cat_file_batch(repo_root, [sha for _, _, sha in wanted_entries])
    hashes_by_folder: dict[str, dict[str, str]] = {}
    for folder_rel, rel_name, blob_sha in wanted_entries:
        raw_blob = blobs_by_sha.get(blob_sha)
        if raw_blob is None:
            continue
        hashes_by_folder.setdefault(folder_rel, {})[rel_name] = hashlib.sha256(raw_blob).hexdigest()
    return hashes_by_folder


def _acquire_flush_lock(lock_path: Path) -> Any:
    if lock_path.is_symlink():
        raise FlushError(f"refusing symlinked lock file: {lock_path}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    fh = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fh.close()
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            raise FlushLockHeldError(f"another flush_submissions process holds {lock_path}") from exc
        raise FlushError(f"failed to lock {lock_path}: {exc}") from exc
    return fh


def _verify_queued_row(
    row: sqlite3.Row,
    *,
    folders_by_rel: dict[str, dict[str, str | None]],
    seen_pmcids: set[str],
    seen_pmids: set[str],
    seen_dois: set[str],
) -> tuple[bool, str | None, dict[str, str] | None, str | None, str | None]:
    """Re-verify blob hashes, allowed paths, ownership/provenance, and uniqueness on main."""
    sub_id = str(row["submission_id"] or "")
    pmcid = str(row["pmcid"] or "")
    contributor = str(row["contributor"] or "")
    contributor_id = row["contributor_id"]

    if not SUBMISSION_ID_RE.fullmatch(sub_id):
        return False, "invalid submission_id format", None, None, None
    if not PMCID_RE.fullmatch(pmcid):
        return False, f"invalid pmcid {pmcid!r}", None, None, None
    if not contributor or isinstance(contributor_id, bool) or not isinstance(contributor_id, int) or contributor_id < 1:
        return False, "invalid contributor identity metadata in queue", None, None, None

    try:
        files_obj = json.loads(str(row["files_json"]), parse_constant=_reject_json_constant)
        hashes_obj = json.loads(str(row["file_hashes_json"]), parse_constant=_reject_json_constant)
    except Exception as exc:
        return False, f"corrupt queued JSON payload: {exc}", None, None, None

    if not isinstance(files_obj, dict) or not isinstance(hashes_obj, dict):
        return False, "queued files_json/file_hashes_json must be JSON objects", None, None, None

    clean_files: dict[str, str] = {}
    computed_hashes: dict[str, str] = {}
    for raw_name, raw_text in files_obj.items():
        try:
            rel_name = _validate_rel_filename(raw_name)
        except ValueError as exc:
            return False, f"unsafe queued filename: {exc}", None, None, None
        if not isinstance(raw_text, str):
            return False, f"queued file {rel_name} content is not a string", None, None, None
        actual_sha = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        expected_sha = hashes_obj.get(rel_name)
        if not isinstance(expected_sha, str) or expected_sha != actual_sha:
            return False, f"blob SHA-256 mismatch for {rel_name} (tampered or corrupt queue entry)", None, None, None
        clean_files[rel_name] = raw_text
        computed_hashes[rel_name] = actual_sha

    if set(clean_files.keys()) != set(hashes_obj.keys()):
        return False, "file_hashes_json key mismatch against files_json", None, None, None
    if not REQUIRED_TOP_FILES.issubset(clean_files.keys()):
        return False, "queued submission missing required entry files", None, None, None

    expected_payload_sha = hashlib.sha256(
        json.dumps(computed_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if str(row["payload_sha256"] or "") != expected_payload_sha:
        return False, "payload_sha256 mismatch against stored file hashes", None, None, None

    parsed_docs: dict[str, dict[str, Any]] = {}
    for rel_name, text_val in sorted(clean_files.items()):
        try:
            doc = parse_yaml_stdlib(text_val)
        except ValueError as exc:
            return False, f"invalid YAML in {rel_name}: {exc}", None, None, None
        if not isinstance(doc, dict):
            return False, f"{rel_name} must be a YAML mapping", None, None, None
        parsed_docs[rel_name] = doc

    try:
        paper_ids = _extract_paper_ids_from_doc(parsed_docs["paper.yaml"])
    except ValueError as exc:
        return False, f"invalid paper.yaml: {exc}", None, None, None

    if paper_ids.get("paper_id") != pmcid or paper_ids.get("pmcid") != pmcid:
        return False, f"paper.yaml paper_id/pmcid mismatch against {pmcid}", None, None, None
    paper_contrib = paper_ids.get("contributor")
    if not isinstance(paper_contrib, str) or paper_contrib.lower() != contributor.lower():
        return False, "paper.yaml provenance.contributor does not match queued contributor", None, None, None
    raw_pid = paper_ids.get("contributor_id")
    if raw_pid is not None and raw_pid != str(contributor_id):
        return False, "paper.yaml provenance.contributor_id does not match queued contributor_id", None, None, None

    folder_rel = f"papers/{pmcid[:7]}/{pmcid}"
    if folder_rel in folders_by_rel:
        existing_ids = folders_by_rel[folder_rel]
        existing_contrib = existing_ids.get("contributor")
        if existing_contrib and existing_contrib.lower() != contributor.lower():
            return (
                False,
                f"conflict: {folder_rel} already exists on main owned by {existing_contrib}",
                None,
                None,
                None,
            )
        return False, f"duplicate pmcid {pmcid} already exists on main at {folder_rel}", None, None, None

    if pmcid in seen_pmcids:
        return False, f"duplicate pmcid {pmcid} already exists on main or earlier in batch", None, None, None

    pmid = paper_ids.get("pmid")
    if pmid and pmid in seen_pmids:
        return False, f"duplicate pmid {pmid} already exists on main or earlier in batch", None, None, None

    norm_doi = _norm_doi(paper_ids.get("doi"))
    if norm_doi and norm_doi in seen_dois:
        return False, f"duplicate doi {norm_doi} already exists on main or earlier in batch", None, None, None

    return True, None, clean_files, pmid, norm_doi


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise FlushError(f"refusing unexpected HTTP redirect ({code}) from GitHub API")


def _github_api_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _fetch_github_pr_status(
    *,
    repo: str,
    token: str,
    pr_number: int,
    api_base_url: str = "https://api.github.com",
) -> dict[str, Any]:
    if not REPO_RE.fullmatch(repo):
        raise FlushError(f"invalid GitHub repo {repo!r}")
    url = f"{api_base_url.rstrip('/')}/repos/{repo}/pulls/{int(pr_number)}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": FLUSH_USER_AGENT,
        },
        method="GET",
    )
    try:
        with _github_api_opener().open(req, timeout=30) as resp:
            doc = json.loads(resp.read(1024 * 1024).decode("utf-8"))
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        raise FlushError(f"failed to fetch GitHub PR #{pr_number}: {exc}") from exc
    if not isinstance(doc, dict):
        raise FlushError(f"GitHub PR #{pr_number} response is not a JSON object")
    return doc


def _find_open_github_pr(
    *,
    repo: str,
    token: str,
    head_branch: str,
    base_branch: str = "main",
    api_base_url: str = "https://api.github.com",
) -> int | None:
    if not REPO_RE.fullmatch(repo):
        raise FlushError(f"invalid GitHub repo {repo!r}")
    owner = repo.split("/", 1)[0]
    query = urllib.parse.urlencode(
        {"state": "open", "head": f"{owner}:{head_branch}", "base": base_branch, "per_page": "10"}
    )
    url = f"{api_base_url.rstrip('/')}/repos/{repo}/pulls?{query}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": FLUSH_USER_AGENT,
        },
        method="GET",
    )
    try:
        with _github_api_opener().open(req, timeout=30) as resp:
            doc = json.loads(resp.read(1024 * 1024).decode("utf-8"))
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        raise FlushError(f"failed to query open PRs for {head_branch}: {exc}") from exc
    if isinstance(doc, list):
        for pr in doc:
            if isinstance(pr, dict) and (pr.get("head") or {}).get("ref") == head_branch:
                pr_num = pr.get("number")
                if not isinstance(pr_num, bool) and isinstance(pr_num, int) and pr_num >= 1:
                    return pr_num
    return None


def _create_github_pr(
    *,
    repo: str,
    token: str,
    head_branch: str,
    base_branch: str,
    title: str,
    body: str,
    api_base_url: str = "https://api.github.com",
) -> int:
    if not REPO_RE.fullmatch(repo):
        raise FlushError(f"invalid GitHub repo {repo!r}")
    url = f"{api_base_url.rstrip('/')}/repos/{repo}/pulls"
    payload = json.dumps(
        {"title": title, "head": head_branch, "base": base_branch, "body": body},
        ensure_ascii=True,
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": FLUSH_USER_AGENT,
        },
        method="POST",
    )
    try:
        with _github_api_opener().open(req, timeout=30) as resp:
            doc = json.loads(resp.read(1024 * 1024).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 422:
            existing_pr = _find_open_github_pr(
                repo=repo,
                token=token,
                head_branch=head_branch,
                base_branch=base_branch,
                api_base_url=api_base_url,
            )
            if existing_pr is not None:
                return existing_pr
        raise FlushError(f"failed to create GitHub PR: {exc}") from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        raise FlushError(f"failed to create GitHub PR: {exc}") from exc
    pr_num = doc.get("number") if isinstance(doc, dict) else None
    if isinstance(pr_num, bool) or not isinstance(pr_num, int) or pr_num < 1:
        raise FlushError("GitHub PR creation response missing valid PR number")
    return pr_num


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _build_github_app_jwt(app_id: str, private_key_path: Path) -> str:
    clean_id = app_id.strip()
    if not _APP_ID_RE.fullmatch(clean_id):
        raise FlushError(f"invalid A4B_APP_ID {app_id!r}")
    if private_key_path.is_symlink() or not private_key_path.is_file():
        raise FlushError(f"GitHub App private key must be a regular non-symlink file: {private_key_path}")
    if private_key_path.stat().st_size > MAX_PRIVATE_KEY_BYTES:
        raise FlushError(f"GitHub App private key exceeds {MAX_PRIVATE_KEY_BYTES}-byte limit")

    now = int(time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64url(
        json.dumps({"iat": now - 60, "exp": now + 540, "iss": clean_id}, separators=(",", ":")).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    proc = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(private_key_path)],
        input=signing_input,
        capture_output=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise FlushError("failed to sign GitHub App JWT with openssl")
    return f"{header}.{payload}.{_b64url(proc.stdout)}"


def _mint_github_app_installation_token(
    *,
    app_id: str,
    private_key_path: Path,
    repo: str,
    api_base_url: str = "https://api.github.com",
    installation_id: str | None = None,
) -> str:
    if not REPO_RE.fullmatch(repo):
        raise FlushError(f"invalid GitHub repo {repo!r}")
    jwt_token = _build_github_app_jwt(app_id, private_key_path)
    base_url = api_base_url.rstrip("/")

    if installation_id:
        clean_inst = installation_id.strip()
        if not _APP_ID_RE.fullmatch(clean_inst):
            raise FlushError(f"invalid A4B_APP_INSTALLATION_ID {installation_id!r}")
        inst_id = int(clean_inst)
    else:
        inst_req = urllib.request.Request(
            f"{base_url}/repos/{repo}/installation",
            headers={
                "Authorization": f"Bearer {jwt_token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": FLUSH_USER_AGENT,
            },
            method="GET",
        )
        try:
            with _github_api_opener().open(inst_req, timeout=30) as resp:
                inst_doc = json.loads(resp.read(1024 * 1024).decode("utf-8"))
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
            raise FlushError(f"failed to resolve GitHub App installation for {repo}: {exc}") from exc
        raw_inst_id = inst_doc.get("id") if isinstance(inst_doc, dict) else None
        if isinstance(raw_inst_id, bool) or not isinstance(raw_inst_id, int) or raw_inst_id < 1:
            raise FlushError("GitHub App installation response missing valid installation id")
        inst_id = raw_inst_id

    tok_req = urllib.request.Request(
        f"{base_url}/app/installations/{inst_id}/access_tokens",
        data=json.dumps(
            {"permissions": {"contents": "write", "pull_requests": "write", "issues": "write"}},
            ensure_ascii=True,
        ).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {jwt_token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": FLUSH_USER_AGENT,
        },
        method="POST",
    )
    try:
        with _github_api_opener().open(tok_req, timeout=30) as resp:
            tok_doc = json.loads(resp.read(1024 * 1024).decode("utf-8"))
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        raise FlushError(f"failed to mint GitHub App installation token: {exc}") from exc
    token = tok_doc.get("token") if isinstance(tok_doc, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise FlushError("GitHub App access_tokens response missing token")
    return token.strip()


def _reject_pat_when_submit_enabled() -> None:
    if os.environ.get("A4B_SUBMIT_ENABLE", "").strip() == "1" and os.environ.get("A4B_FLUSH_GITHUB_TOKEN", "").strip():
        raise FlushError(
            "A4B_FLUSH_GITHUB_TOKEN cannot be used when A4B_SUBMIT_ENABLE=1; configure A4B_APP_ID and A4B_APP_PRIVATE_KEY_PATH"
        )


def _resolve_github_token(
    *,
    repo: str | None,
    github_token_env: str,
    api_base_url: str,
    app_id: str | None = None,
    app_private_key_path: str | Path | None = None,
    app_installation_id: str | None = None,
    allow_local_remote: bool = False,
) -> str | None:
    _reject_pat_when_submit_enabled()
    eff_app_id = (app_id if app_id is not None else os.environ.get("A4B_APP_ID", "")).strip()
    eff_key = (
        str(app_private_key_path)
        if app_private_key_path is not None
        else os.environ.get("A4B_APP_PRIVATE_KEY_PATH", "")
    ).strip()
    eff_inst = (
        app_installation_id if app_installation_id is not None else os.environ.get("A4B_APP_INSTALLATION_ID", "")
    ).strip() or None
    if bool(eff_app_id) != bool(eff_key):
        raise FlushError("A4B_APP_ID and A4B_APP_PRIVATE_KEY_PATH must both be set for GitHub App auth")
    if eff_app_id and eff_key:
        if not repo:
            raise FlushError("--github-repo is required for GitHub App authentication")
        return _mint_github_app_installation_token(
            app_id=eff_app_id,
            private_key_path=Path(eff_key),
            repo=repo,
            api_base_url=api_base_url,
            installation_id=eff_inst,
        )
    tok = os.environ.get(github_token_env, "").strip()
    if not tok and github_token_env != "A4B_FLUSH_GITHUB_TOKEN":
        tok = os.environ.get("A4B_FLUSH_GITHUB_TOKEN", "").strip()
    if tok and not allow_local_remote:
        raise FlushError(
            "PAT fallback (GITHUB_TOKEN / A4B_FLUSH_GITHUB_TOKEN) is disabled without allow_local_remote=True; configure A4B_APP_ID and A4B_APP_PRIVATE_KEY_PATH"
        )
    return tok or None


def _close_github_pr(
    *,
    repo: str,
    token: str,
    pr_number: int,
    api_base_url: str = "https://api.github.com",
) -> None:
    if not REPO_RE.fullmatch(repo):
        raise FlushError(f"invalid GitHub repo {repo!r}")
    url = f"{api_base_url.rstrip('/')}/repos/{repo}/pulls/{int(pr_number)}"
    payload = json.dumps({"state": "closed"}, ensure_ascii=True).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": FLUSH_USER_AGENT,
        },
        method="PATCH",
    )
    try:
        with _github_api_opener().open(req, timeout=30) as resp:
            _ = resp.read(64 * 1024)
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise FlushError(f"failed to close stale GitHub PR #{pr_number}: {exc}") from exc


def _create_github_alert_issue(
    *,
    repo: str,
    token: str,
    pr_number: int,
    pmcids: list[str],
    submission_ids: list[str],
    age_hours: float,
    status: str,
    api_base_url: str = "https://api.github.com",
) -> int:
    if not REPO_RE.fullmatch(repo):
        raise FlushError(f"invalid GitHub repo {repo!r}")
    clean_pmcids = [p for p in pmcids if PMCID_RE.fullmatch(p)]
    clean_subs = [s for s in submission_ids if SUBMISSION_ID_RE.fullmatch(s)]
    title = f"[a4b-submit] Stalled submit-batch PR #{int(pr_number)}"
    body_lines = [
        f"Submit-batch PR #{int(pr_number)} has remained unchecked/unmerged for ~{age_hours:.1f}h (status={status}).",
        f"PMCIDs ({len(clean_pmcids)}): {', '.join(clean_pmcids) if clean_pmcids else 'none'}",
        f"Submission IDs: {', '.join(clean_subs) if clean_subs else 'none'}",
        "",
        "Action: inspect paper_gate / merge_worker logs; close the PR cleanly if it cannot land (never hand-merge, as human merge strips attribution).",
    ]
    url = f"{api_base_url.rstrip('/')}/repos/{repo}/issues"
    payload = json.dumps({"title": title, "body": "\n".join(body_lines)}, ensure_ascii=True).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": FLUSH_USER_AGENT,
        },
        method="POST",
    )
    try:
        with _github_api_opener().open(req, timeout=30) as resp:
            doc = json.loads(resp.read(1024 * 1024).decode("utf-8"))
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        raise FlushError(f"failed to create owner alert issue for PR #{pr_number}: {exc}") from exc
    issue_num = doc.get("number") if isinstance(doc, dict) else None
    if isinstance(issue_num, bool) or not isinstance(issue_num, int) or issue_num < 1:
        raise FlushError("GitHub issue creation response missing valid issue number")
    return issue_num


def _fetch_remote(repo_root: Path, remote: str, *, allow_local_remote: bool) -> None:
    fetch_args: list[str] = []
    if not allow_local_remote:
        fetch_args += ["-c", "protocol.file.allow=never"]
    fetch_args += ["fetch", "--no-tags", "--no-recurse-submodules", remote]
    _git(repo_root, *fetch_args)


def _parse_utc_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _reconcile_batched_in_db(
    qpath: Path,
    *,
    repo_root: Path | None = None,
    base_ref: str = DEFAULT_BASE_REF,
    pr_status_fetcher: Callable[[int], dict[str, Any]] | None = None,
    pr_closer: Callable[[int], None] | None = None,
    pr_timeout_seconds: float | None = None,
    pr_alerter: Callable[[int, dict[str, Any]], int | None] | None = None,
    pr_alert_seconds: float | None = None,
    now_utc: datetime | None = None,
    dry_run: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """Reconcile `batched` rows individually against `origin/main` blob hashes, PR status, and open-PR timeout."""
    result: dict[str, list[dict[str, Any]]] = {"merged": [], "rejected": [], "open": [], "alerted": []}
    if not qpath.exists():
        return result

    if pr_timeout_seconds is None:
        raw_timeout = os.environ.get("A4B_FLUSH_PR_TIMEOUT_S", str(DEFAULT_PR_TIMEOUT_SECONDS)).strip()
        try:
            timeout_s = float(raw_timeout)
        except ValueError as exc:
            raise FlushError(f"invalid A4B_FLUSH_PR_TIMEOUT_S {raw_timeout!r}") from exc
    else:
        timeout_s = float(pr_timeout_seconds)
    if timeout_s < 0:
        raise FlushError(f"pr_timeout_seconds must be >= 0, got {timeout_s}")

    if pr_alert_seconds is None:
        raw_alert = os.environ.get("A4B_FLUSH_PR_ALERT_S", str(DEFAULT_PR_ALERT_SECONDS)).strip()
        try:
            alert_s = float(raw_alert)
        except ValueError as exc:
            raise FlushError(f"invalid A4B_FLUSH_PR_ALERT_S {raw_alert!r}") from exc
    else:
        alert_s = float(pr_alert_seconds)
    if alert_s < 0:
        raise FlushError(f"pr_alert_seconds must be >= 0, got {alert_s}")
    if alert_s > 0 and timeout_s > 0 and alert_s >= timeout_s:
        raise FlushError(
            f"pr_alert_seconds ({alert_s}) must be strictly less than pr_timeout_seconds ({timeout_s})"
        )

    now_dt = now_utc or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    conn = sqlite3.connect(qpath, timeout=5.0, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        if not dry_run:
            conn.executescript(
                """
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
        batched_rows = conn.execute(
            """
            SELECT id, submission_id, pmcid, file_hashes_json, pr_number, batched_at, created_at
            FROM submissions
            WHERE status = 'batched'
            ORDER BY id ASC
            """
        ).fetchall()
        has_pending_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_pr_closes'"
        ).fetchone() is not None
        pending_close_prs: set[int] = (
            {
                int(r["pr_number"])
                for r in conn.execute("SELECT pr_number FROM pending_pr_closes").fetchall()
                if r["pr_number"] is not None
            }
            if has_pending_tbl
            else set()
        )
        has_alert_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stalled_pr_alerts'"
        ).fetchone() is not None
        already_alerted_prs: set[int] = (
            {
                int(r["pr_number"])
                for r in conn.execute("SELECT pr_number FROM stalled_pr_alerts").fetchall()
                if r["pr_number"] is not None
            }
            if has_alert_tbl
            else set()
        )
    finally:
        conn.close()

    target_folders = {
        f"papers/{pm[:7]}/{pm}"
        for row in batched_rows
        if (pm := str(row["pmcid"] or "")) and PMCID_RE.fullmatch(pm)
    }
    main_hashes_by_folder = (
        _collect_main_folder_hashes(repo_root, base_ref, target_folders) if repo_root is not None else {}
    )

    pr_cache: dict[int, dict[str, Any]] = {}
    pr_failed: set[int] = set()
    remaining_open_by_pr: dict[int, int] = {}
    timed_out_prs: set[int] = set()
    stalled_by_pr: dict[int, dict[str, Any]] = {}
    updates: list[tuple[str, str | None, int]] = []

    def _record_stalled(pr_num_val: int, pmcid_val: str, sub_id_val: str, row_age_s: float, pr_state_tag: str) -> None:
        if alert_s <= 0 or row_age_s < alert_s:
            return
        entry = stalled_by_pr.setdefault(
            pr_num_val,
            {"pmcids": [], "submission_ids": [], "age_s": row_age_s, "status": pr_state_tag},
        )
        if pmcid_val not in entry["pmcids"]:
            entry["pmcids"].append(pmcid_val)
        if sub_id_val not in entry["submission_ids"]:
            entry["submission_ids"].append(sub_id_val)
        if row_age_s > entry["age_s"]:
            entry["age_s"] = row_age_s

    for row in batched_rows:
        row_id = int(row["id"])
        sub_id = str(row["submission_id"])
        pmcid = str(row["pmcid"])
        pr_num = int(row["pr_number"]) if row["pr_number"] is not None else None

        try:
            expected_hashes = json.loads(str(row["file_hashes_json"]), parse_constant=_reject_json_constant)
        except Exception as exc:
            reason = f"corrupt file_hashes_json: {exc}"
            result["rejected"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": pr_num, "reason": reason})
            updates.append(("rejected", reason, row_id))
            continue

        if (
            not isinstance(expected_hashes, dict)
            or not expected_hashes
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in expected_hashes.items())
        ):
            reason = "corrupt file_hashes_json: expected non-empty string hash mapping"
            result["rejected"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": pr_num, "reason": reason})
            updates.append(("rejected", reason, row_id))
            continue

        folder_rel = f"papers/{pmcid[:7]}/{pmcid}" if PMCID_RE.fullmatch(pmcid) else ""
        main_folder_hashes = main_hashes_by_folder.get(folder_rel) if folder_rel else None
        if main_folder_hashes is not None and all(
            main_folder_hashes.get(rel) == sha for rel, sha in expected_hashes.items()
        ):
            result["merged"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": pr_num})
            updates.append(("merged", None, row_id))
            continue

        ts_dt = _parse_utc_iso(row["batched_at"]) or _parse_utc_iso(row["created_at"])
        age_s = (now_dt - ts_dt).total_seconds() if ts_dt is not None else 0.0

        if pr_num is None:
            if age_s >= timeout_s:
                reason = f"timed_out_open_pr: batched submission {sub_id} without PR exceeded {int(timeout_s)}s timeout"
                result["rejected"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": None, "reason": reason})
                updates.append(("rejected", reason, row_id))
            else:
                result["open"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": None})
            continue

        if pr_status_fetcher is None:
            if age_s >= timeout_s:
                reason = (
                    f"timed_out_open_pr: batch PR #{pr_num} remained open without merging {pmcid} "
                    f"after {int(timeout_s)}s"
                )
                result["rejected"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": pr_num, "reason": reason})
                updates.append(("rejected", reason, row_id))
                timed_out_prs.add(pr_num)
            else:
                result["open"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": pr_num})
                remaining_open_by_pr[pr_num] = remaining_open_by_pr.get(pr_num, 0) + 1
                _record_stalled(pr_num, pmcid, sub_id, age_s, "open")
            continue

        if pr_num not in pr_cache and pr_num not in pr_failed:
            try:
                pr_cache[pr_num] = pr_status_fetcher(pr_num)
            except Exception as exc:
                pr_failed.add(pr_num)
                print(f"warning: failed to reconcile PR #{pr_num}: {exc}", file=sys.stderr)

        if pr_num in pr_failed:
            if age_s >= timeout_s:
                reason = (
                    f"timed_out_open_pr: batch PR #{pr_num} status fetch failed and {pmcid} "
                    f"exceeded {int(timeout_s)}s timeout"
                )
                result["rejected"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": pr_num, "reason": reason})
                updates.append(("rejected", reason, row_id))
                timed_out_prs.add(pr_num)
            else:
                result["open"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": pr_num})
                remaining_open_by_pr[pr_num] = remaining_open_by_pr.get(pr_num, 0) + 1
                _record_stalled(pr_num, pmcid, sub_id, age_s, "status_fetch_failed")
            continue

        pr_doc = pr_cache[pr_num]
        is_merged = bool(pr_doc.get("merged_at")) or (pr_doc.get("merged") is True)
        state = str(pr_doc.get("state") or "").lower()
        if is_merged:
            result["merged"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": pr_num})
            updates.append(("merged", None, row_id))
        elif state == "closed":
            reason = f"batch PR #{pr_num} closed without merge"
            result["rejected"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": pr_num, "reason": reason})
            updates.append(("rejected", reason, row_id))
        elif age_s >= timeout_s:
            reason = (
                f"timed_out_open_pr: batch PR #{pr_num} remained open without merging {pmcid} "
                f"after {int(timeout_s)}s"
            )
            result["rejected"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": pr_num, "reason": reason})
            updates.append(("rejected", reason, row_id))
            timed_out_prs.add(pr_num)
        else:
            result["open"].append({"submission_id": sub_id, "pmcid": pmcid, "pr_number": pr_num})
            remaining_open_by_pr[pr_num] = remaining_open_by_pr.get(pr_num, 0) + 1
            _record_stalled(pr_num, pmcid, sub_id, age_s, "open")

    now_iso = _utc_now_iso()
    if updates and not dry_run:
        conn = sqlite3.connect(qpath, timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("BEGIN IMMEDIATE")
            for new_st, err_msg, row_id in updates:
                if new_st == "merged":
                    conn.execute(
                        "UPDATE submissions SET status = 'merged', updated_at = ?, error = NULL WHERE id = ? AND status = 'batched'",
                        (now_iso, row_id),
                    )
                else:
                    conn.execute(
                        "UPDATE submissions SET status = 'rejected', error = ?, updated_at = ? WHERE id = ? AND status = 'batched'",
                        (err_msg, now_iso, row_id),
                    )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    if not dry_run and pr_closer is not None:
        prs_to_close = {
            pr_num
            for pr_num in (timed_out_prs | pending_close_prs)
            if remaining_open_by_pr.get(pr_num, 0) == 0
        }
        if prs_to_close:
            close_succeeded: set[int] = set()
            close_failed: dict[int, str] = {}
            for pr_num in sorted(prs_to_close):
                try:
                    pr_closer(pr_num)
                    close_succeeded.add(pr_num)
                except Exception as exc:
                    close_failed[pr_num] = str(exc)[:400]
                    print(f"warning: failed to close timed-out PR #{pr_num}: {exc}", file=sys.stderr)
            conn = sqlite3.connect(qpath, timeout=5.0, isolation_level=None)
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("BEGIN IMMEDIATE")
                for pr_num in close_succeeded:
                    conn.execute("DELETE FROM pending_pr_closes WHERE pr_number = ?", (pr_num,))
                for pr_num, err_txt in close_failed.items():
                    conn.execute(
                        """
                        INSERT INTO pending_pr_closes (pr_number, last_error, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(pr_number) DO UPDATE SET last_error = excluded.last_error, updated_at = excluded.updated_at
                        """,
                        (pr_num, err_txt, now_iso),
                    )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    if not dry_run and pr_alerter is not None and stalled_by_pr:
        alerted_rows: list[tuple[int, int | None]] = []
        for pr_num in sorted(stalled_by_pr):
            if pr_num in already_alerted_prs or pr_num in timed_out_prs:
                continue
            info = stalled_by_pr[pr_num]
            info["pmcids"] = sorted(info["pmcids"])
            info["submission_ids"] = sorted(info["submission_ids"])
            try:
                issue_num = pr_alerter(pr_num, info)
            except Exception as exc:
                print(f"warning: failed to send stalled-PR alert for PR #{pr_num}: {exc}", file=sys.stderr)
                continue
            alerted_rows.append((pr_num, issue_num if isinstance(issue_num, int) and not isinstance(issue_num, bool) else None))
            result["alerted"].append(
                {
                    "pr_number": pr_num,
                    "issue_number": issue_num,
                    "pmcids": info["pmcids"],
                    "status": info["status"],
                }
            )
        if alerted_rows:
            conn = sqlite3.connect(qpath, timeout=5.0, isolation_level=None)
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("BEGIN IMMEDIATE")
                for pr_num, issue_num in alerted_rows:
                    conn.execute(
                        "INSERT OR IGNORE INTO stalled_pr_alerts (pr_number, issue_number, alerted_at) VALUES (?, ?, ?)",
                        (pr_num, issue_num, now_iso),
                    )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    return result


def reconcile_batched_submissions(
    *,
    queue_db_path: str | Path,
    repo_root: str | Path | None = None,
    lock_file: str | Path | None = None,
    base_ref: str = DEFAULT_BASE_REF,
    remote: str = DEFAULT_REMOTE,
    fetch: bool = False,
    allow_local_remote: bool = False,
    github_repo: str | None = None,
    github_token_env: str = "GITHUB_TOKEN",
    api_base_url: str = "https://api.github.com",
    pr_status_fetcher: Callable[[int], dict[str, Any]] | None = None,
    pr_closer: Callable[[int], None] | None = None,
    pr_timeout_seconds: float | None = None,
    pr_alerter: Callable[[int, dict[str, Any]], int | None] | None = None,
    pr_alert_seconds: float | None = None,
    now_utc: datetime | None = None,
    app_id: str | None = None,
    app_private_key_path: str | Path | None = None,
    app_installation_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Acquire `.flush.lock` and reconcile `batched` rows against `origin/main` and GitHub PR status."""
    _reject_pat_when_submit_enabled()
    qpath = Path(queue_db_path)
    rroot = Path(repo_root).resolve() if repo_root is not None else None
    lpath = Path(lock_file) if lock_file is not None else (qpath.parent / ".flush.lock")
    if qpath.is_symlink():
        raise FlushError(f"refusing symlinked queue database: {qpath}")
    if rroot is not None and not rroot.is_dir():
        raise FlushError(f"repo_root directory not found: {rroot}")
    lock_fh = _acquire_flush_lock(lpath)
    try:
        if fetch and not dry_run:
            if rroot is None:
                raise FlushError("repo_root is required with fetch=True")
            _fetch_remote(rroot, remote, allow_local_remote=allow_local_remote)

        resolved_repo = github_repo or (os.environ.get("A4B_FLUSH_GITHUB_REPO", "").strip() or None)
        fetcher = pr_status_fetcher
        closer = pr_closer
        alerter = pr_alerter
        if fetcher is None:
            token = _resolve_github_token(
                repo=resolved_repo,
                github_token_env=github_token_env,
                api_base_url=api_base_url,
                app_id=app_id,
                app_private_key_path=app_private_key_path,
                app_installation_id=app_installation_id,
                allow_local_remote=allow_local_remote,
            )
            if not token:
                raise FlushError(f"missing GitHub token in env {github_token_env} / A4B_FLUSH_GITHUB_TOKEN for reconciliation")
            if not resolved_repo:
                raise FlushError("--github-repo is required for reconciliation")
            fetcher = lambda pr_num: _fetch_github_pr_status(
                repo=resolved_repo, token=token, pr_number=pr_num, api_base_url=api_base_url
            )
            if closer is None:
                closer = lambda pr_num: _close_github_pr(
                    repo=resolved_repo, token=token, pr_number=pr_num, api_base_url=api_base_url
                )
            if alerter is None:
                alerter = lambda pr_num, info: _create_github_alert_issue(
                    repo=resolved_repo,
                    token=token,
                    pr_number=pr_num,
                    pmcids=info["pmcids"],
                    submission_ids=info["submission_ids"],
                    age_hours=info["age_s"] / 3600.0,
                    status=info["status"],
                    api_base_url=api_base_url,
                )
        reconciled = _reconcile_batched_in_db(
            qpath,
            repo_root=rroot,
            base_ref=base_ref,
            pr_status_fetcher=fetcher,
            pr_closer=closer,
            pr_timeout_seconds=pr_timeout_seconds,
            pr_alerter=alerter,
            pr_alert_seconds=pr_alert_seconds,
            now_utc=now_utc,
            dry_run=dry_run,
        )
        return {"status": "ok", "dry_run": bool(dry_run), "reconciled": reconciled}
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fh.close()


def flush_submissions(
    *,
    queue_db_path: str | Path,
    repo_root: str | Path,
    lock_file: str | Path | None = None,
    max_batch: int = DEFAULT_MAX_BATCH,
    base_ref: str = DEFAULT_BASE_REF,
    remote: str = DEFAULT_REMOTE,
    target_branch: str | None = None,
    fetch: bool = False,
    push: bool = False,
    create_pr: bool = False,
    github_repo: str | None = None,
    github_token_env: str = "GITHUB_TOKEN",
    api_base_url: str = "https://api.github.com",
    pr_status_fetcher: Callable[[int], dict[str, Any]] | None = None,
    pr_closer: Callable[[int], None] | None = None,
    pr_timeout_seconds: float | None = None,
    pr_alerter: Callable[[int, dict[str, Any]], int | None] | None = None,
    pr_alert_seconds: float | None = None,
    now_utc: datetime | None = None,
    app_id: str | None = None,
    app_private_key_path: str | Path | None = None,
    app_installation_id: str | None = None,
    allow_local_remote: bool = False,
    dry_run: bool = False,
    author_name: str = DEFAULT_AUTHOR_NAME,
    author_email: str = DEFAULT_AUTHOR_EMAIL,
) -> dict[str, Any]:
    """Flush up to `max_batch` queued submissions via a single index-only git batch commit."""
    _reject_pat_when_submit_enabled()
    qpath = Path(queue_db_path)
    rroot = Path(repo_root).resolve()
    lpath = Path(lock_file) if lock_file is not None else (qpath.parent / ".flush.lock")

    if qpath.is_symlink():
        raise FlushError(f"refusing symlinked queue database: {qpath}")
    if not rroot.is_dir():
        raise FlushError(f"repo_root directory not found: {rroot}")

    gate_val = _load_gate_validation_module(rroot)
    if max_batch < 1 or max_batch > gate_val._SUBMIT_BATCH_MAX_PAPERS:
        raise ValueError(f"max_batch must be in 1..{gate_val._SUBMIT_BATCH_MAX_PAPERS}, got {max_batch}")

    resolved_repo = github_repo or (os.environ.get("A4B_FLUSH_GITHUB_REPO", "").strip() or None)

    lock_fh = _acquire_flush_lock(lpath)
    try:
        if fetch and not dry_run:
            _fetch_remote(rroot, remote, allow_local_remote=allow_local_remote)

        gh_token: str | None = None
        if not dry_run and (create_pr or push or (qpath.exists() and pr_status_fetcher is None and resolved_repo)):
            gh_token = _resolve_github_token(
                repo=resolved_repo,
                github_token_env=github_token_env,
                api_base_url=api_base_url,
                app_id=app_id,
                app_private_key_path=app_private_key_path,
                app_installation_id=app_installation_id,
                allow_local_remote=allow_local_remote,
            )

        reconciled: dict[str, list[dict[str, Any]]] = {"merged": [], "rejected": [], "open": [], "alerted": []}
        if qpath.exists():
            rec_fetcher = pr_status_fetcher
            rec_closer = pr_closer
            rec_alerter = pr_alerter
            if rec_fetcher is None and not dry_run and resolved_repo and gh_token:
                rec_fetcher = lambda pr_num: _fetch_github_pr_status(
                    repo=resolved_repo, token=gh_token, pr_number=pr_num, api_base_url=api_base_url
                )
            if rec_closer is None and not dry_run and resolved_repo and gh_token:
                rec_closer = lambda pr_num: _close_github_pr(
                    repo=resolved_repo, token=gh_token, pr_number=pr_num, api_base_url=api_base_url
                )
            if rec_alerter is None and not dry_run and resolved_repo and gh_token:
                rec_alerter = lambda pr_num, info: _create_github_alert_issue(
                    repo=resolved_repo,
                    token=gh_token,
                    pr_number=pr_num,
                    pmcids=info["pmcids"],
                    submission_ids=info["submission_ids"],
                    age_hours=info["age_s"] / 3600.0,
                    status=info["status"],
                    api_base_url=api_base_url,
                )
            reconciled = _reconcile_batched_in_db(
                qpath,
                repo_root=rroot,
                base_ref=base_ref,
                pr_status_fetcher=rec_fetcher,
                pr_closer=rec_closer,
                pr_timeout_seconds=pr_timeout_seconds,
                pr_alerter=rec_alerter,
                pr_alert_seconds=pr_alert_seconds,
                now_utc=now_utc,
                dry_run=dry_run,
            )

        if not qpath.exists():
            return {
                "status": "noop",
                "dry_run": bool(dry_run),
                "base_ref": base_ref,
                "accepted": [],
                "rejected": [],
                "skipped_main_papers": [],
                "reconciled": reconciled,
                "counts": {"queued_read": 0, "accepted": 0, "rejected": 0},
            }

        base_sha, folders_by_rel, seen_pmcids, seen_pmids, seen_dois, skipped_main_papers = _collect_main_index(
            rroot, base_ref
        )

        conn = sqlite3.connect(qpath, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT id, submission_id, pmcid, pmid, doi, contributor, contributor_id,
                       files_json, file_hashes_json, payload_sha256, created_at
                FROM submissions
                WHERE status = 'queued'
                ORDER BY id ASC
                LIMIT ?
                """,
                (int(max_batch),),
            ).fetchall()
        finally:
            conn.close()

        if not rows:
            return {
                "status": "noop",
                "dry_run": bool(dry_run),
                "base_ref": base_ref,
                "base_sha": base_sha,
                "accepted": [],
                "rejected": [],
                "skipped_main_papers": skipped_main_papers,
                "reconciled": reconciled,
                "counts": {"queued_read": 0, "accepted": 0, "rejected": 0},
            }

        accepted_items: list[dict[str, Any]] = []
        rejected_items: list[dict[str, Any]] = []

        for row in rows:
            ok, reason, clean_files, pmid, norm_doi = _verify_queued_row(
                row,
                folders_by_rel=folders_by_rel,
                seen_pmcids=seen_pmcids,
                seen_pmids=seen_pmids,
                seen_dois=seen_dois,
            )
            sub_id = str(row["submission_id"])
            pmcid = str(row["pmcid"])
            if not ok or clean_files is None:
                rejected_items.append(
                    {
                        "row_id": int(row["id"]),
                        "submission_id": sub_id,
                        "pmcid": pmcid,
                        "reason": reason or "verification failed",
                    }
                )
                continue

            seen_pmcids.add(pmcid)
            if pmid:
                seen_pmids.add(pmid)
            if norm_doi:
                seen_dois.add(norm_doi)
            folders_by_rel[f"papers/{pmcid[:7]}/{pmcid}"] = {"contributor": str(row["contributor"])}
            accepted_items.append(
                {
                    "row_id": int(row["id"]),
                    "submission_id": sub_id,
                    "pmcid": pmcid,
                    "contributor": str(row["contributor"]),
                    "contributor_id": int(row["contributor_id"]),
                    "created_at": str(row["created_at"]),
                    "files": clean_files,
                }
            )

        committed_items: list[dict[str, Any]] = []
        head_sha = base_sha
        batch_id: str | None = None
        if accepted_items:
            real_git_dir = _resolve_git_dir(rroot)
            with tempfile.TemporaryDirectory(prefix="a4b_flush_idx_") as tmp_dir:
                tmp_path = Path(tmp_dir)
                tmp_index = tmp_path / "index"
                env_extra: dict[str, str] = {
                    "GIT_INDEX_FILE": str(tmp_index),
                    "GIT_AUTHOR_NAME": author_name,
                    "GIT_AUTHOR_EMAIL": author_email,
                    "GIT_COMMITTER_NAME": author_name,
                    "GIT_COMMITTER_EMAIL": author_email,
                }
                if dry_run:
                    dry_obj_dir = tmp_path / "objects"
                    dry_obj_dir.mkdir(mode=0o700)
                    env_extra["GIT_OBJECT_DIRECTORY"] = str(dry_obj_dir)
                    env_extra["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(real_git_dir / "objects")

                _git(rroot, "read-tree", base_sha, env_extra=env_extra)
                index_lines: list[str] = []
                paper_contributors: list[tuple[str, int]] = []
                for item in accepted_items:
                    pmcid = item["pmcid"]
                    shard = pmcid[:7]
                    folder_rel = f"papers/{shard}/{pmcid}"
                    paper_contributors.append((folder_rel, int(item["contributor_id"])))
                    for rel_name, content_str in sorted(item["files"].items()):
                        blob_sha = (
                            _git(
                                rroot,
                                "hash-object",
                                "-w",
                                "--stdin",
                                input_bytes=content_str.encode("utf-8"),
                                env_extra=env_extra,
                            )
                            .stdout.decode("ascii")
                            .strip()
                        )
                        index_lines.append(f"100644 blob {blob_sha}\t{folder_rel}/{rel_name}")

                _git(
                    rroot,
                    "update-index",
                    "--index-info",
                    input_bytes=("\n".join(index_lines) + "\n").encode("utf-8"),
                    env_extra=env_extra,
                )
                tree_sha = _git(rroot, "write-tree", env_extra=env_extra).stdout.decode("ascii").strip()
                batch_seed = f"{base_sha}:{tree_sha}:" + ",".join(item["submission_id"] for item in accepted_items)
                batch_id = hashlib.sha256(batch_seed.encode("utf-8")).hexdigest()[:16]
                trailers_text = gate_val.format_submit_batch_attribution_trailers(batch_id, paper_contributors)
                if len(accepted_items) == 1:
                    subject = f"Add paper {accepted_items[0]['pmcid']}"
                else:
                    subject = f"Add submit batch {batch_id} ({len(accepted_items)} papers)"
                commit_msg = f"{subject}\n\n{trailers_text}"
                commit_date = max(item["created_at"] for item in accepted_items)
                commit_env = {
                    **env_extra,
                    "GIT_AUTHOR_DATE": commit_date,
                    "GIT_COMMITTER_DATE": commit_date,
                }
                commit_sha = (
                    _git(
                        rroot,
                        "commit-tree",
                        tree_sha,
                        "-p",
                        base_sha,
                        input_bytes=commit_msg.encode("utf-8"),
                        env_extra=commit_env,
                    )
                    .stdout.decode("ascii")
                    .strip()
                )
                head_sha = commit_sha
                for item in accepted_items:
                    pmcid = item["pmcid"]
                    folder_rel = f"papers/{pmcid[:7]}/{pmcid}"
                    committed_items.append(
                        {
                            "row_id": item["row_id"],
                            "submission_id": item["submission_id"],
                            "pmcid": pmcid,
                            "contributor": item["contributor"],
                            "contributor_id": item["contributor_id"],
                            "tree_sha": tree_sha,
                            "commit_sha": commit_sha,
                            "trailers": {
                                "A4B-Source-Submit": batch_id,
                                "A4B-Submit-Paper": f"{folder_rel} {item['contributor_id']}",
                            },
                        }
                    )

        pr_number: int | None = None
        new_status = "batched"
        branch_name = (target_branch or f"{gate_val._SUBMIT_BATCH_BRANCH_PREFIX}{batch_id}") if committed_items else None
        if not dry_run:
            now_iso = _utc_now_iso()
            if committed_items:
                assert branch_name is not None
                if push:
                    push_target = remote
                    push_env: dict[str, str] = {}
                    redact_list: list[str] = []
                    if not allow_local_remote:
                        if not gh_token:
                            raise FlushError(
                                "missing GitHub App installation token (A4B_APP_ID + A4B_APP_PRIVATE_KEY_PATH) for HTTPS --push"
                            )
                        if resolved_repo:
                            https_url = f"https://github.com/{resolved_repo}.git"
                            remote_url_proc = _git(rroot, "remote", "get-url", remote, check=False)
                            cur_remote_url = (
                                remote_url_proc.stdout.decode("utf-8", errors="replace").strip()
                                if remote_url_proc.returncode == 0
                                else ""
                            )
                            if cur_remote_url not in (https_url, f"https://github.com/{resolved_repo}"):
                                push_target = https_url
                    if gh_token:
                        auth_b64 = base64.b64encode(f"x-access-token:{gh_token}".encode("ascii")).decode("ascii")
                        push_env["GIT_CONFIG_COUNT"] = "1"
                        push_env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
                        push_env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {auth_b64}"
                        redact_list.extend([gh_token, auth_b64])
                    push_args = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
                    if not allow_local_remote:
                        push_args += ["-c", "protocol.file.allow=never"]
                    push_args += ["push", push_target, f"{head_sha}:refs/heads/{branch_name}"]
                    _git(rroot, *push_args, env_extra=push_env or None, redact_secrets=tuple(redact_list))
                    if create_pr:
                        if not gh_token:
                            raise FlushError(
                                f"missing GitHub token in env {github_token_env} / A4B_FLUSH_GITHUB_TOKEN "
                                "(or A4B_APP_ID + A4B_APP_PRIVATE_KEY_PATH) for --create-pr"
                            )
                        if not resolved_repo:
                            raise FlushError("--github-repo is required with --create-pr")
                        pmc_list = ", ".join(c["pmcid"] for c in committed_items[:5])
                        suffix = f" (+{len(committed_items) - 5} more)" if len(committed_items) > 5 else ""
                        if len(committed_items) == 1:
                            header_lines = [f"Paper: {committed_items[0]['pmcid']}", "Blocked: none", ""]
                        else:
                            header_lines = [
                                f"Papers: {', '.join(c['pmcid'] for c in committed_items)}",
                                "Blocked: none",
                                "",
                            ]
                        body_lines = header_lines + [
                            f"- {c['pmcid']} ({c['submission_id']}, contributor_id={c['contributor_id']})"
                            for c in committed_items
                        ]
                        pr_number = _create_github_pr(
                            repo=resolved_repo,
                            token=gh_token,
                            head_branch=branch_name,
                            base_branch="main",
                            title=f"Batch submit: {pmc_list}{suffix}",
                            body="\n".join(body_lines),
                            api_base_url=api_base_url,
                        )
                        new_status = "batched"
                    elif branch_name == "main":
                        new_status = "merged"
                    else:
                        new_status = "batched"
                elif target_branch:
                    ref_name = f"refs/heads/{target_branch}"
                    existing = _git(rroot, "rev-parse", "--verify", "-q", ref_name, check=False)
                    if existing.returncode == 0 and existing.stdout.decode("ascii").strip() == base_sha:
                        _git(rroot, "update-ref", ref_name, head_sha, base_sha)
                    else:
                        _git(rroot, "update-ref", ref_name, head_sha)

            conn = sqlite3.connect(qpath, timeout=5.0, isolation_level=None)
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("BEGIN IMMEDIATE")
                for rej in rejected_items:
                    conn.execute(
                        """
                        UPDATE submissions
                        SET status = 'rejected', error = ?, updated_at = ?
                        WHERE id = ? AND status = 'queued'
                        """,
                        (rej["reason"], now_iso, rej["row_id"]),
                    )
                for acc in committed_items:
                    conn.execute(
                        """
                        UPDATE submissions
                        SET status = ?, commit_sha = ?, pr_number = ?, batched_at = ?, updated_at = ?, error = NULL
                        WHERE id = ? AND status = 'queued'
                        """,
                        (new_status, acc["commit_sha"], pr_number, now_iso, now_iso, acc["row_id"]),
                    )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

        return {
            "status": "ok",
            "dry_run": bool(dry_run),
            "base_ref": base_ref,
            "base_sha": base_sha,
            "head_sha": head_sha if committed_items else None,
            "batch_id": batch_id,
            "branch": branch_name,
            "pr_number": pr_number,
            "accepted": [
                {k: v for k, v in item.items() if k != "row_id"}
                for item in committed_items
            ],
            "rejected": [
                {k: v for k, v in item.items() if k != "row_id"}
                for item in rejected_items
            ],
            "skipped_main_papers": skipped_main_papers,
            "reconciled": reconciled,
            "counts": {
                "queued_read": len(rows),
                "accepted": len(committed_items),
                "rejected": len(rejected_items),
            },
        }
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fh.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Flush validated queued submissions into clean index-only git commits.")
    parser.add_argument("--queue-db", required=True, help="Path to submit_queue.sqlite")
    parser.add_argument("--repo-root", required=True, help="Path to git repository root")
    parser.add_argument("--lock-file", default=None, help="Path to .flush.lock (default: <queue-db dir>/.flush.lock)")
    parser.add_argument("--max-batch", type=int, default=DEFAULT_MAX_BATCH, help="Max queued rows per flush (default: 25)")
    parser.add_argument("--base-ref", default=DEFAULT_BASE_REF, help="Git base ref to verify against (default: origin/main)")
    parser.add_argument("--remote", default=DEFAULT_REMOTE, help="Git remote name (default: origin)")
    parser.add_argument("--target-branch", default=None, help="Target branch name for local update or --push")
    parser.add_argument("--fetch", action="store_true", help="Fetch from --remote before verifying")
    parser.add_argument("--push", action="store_true", help="Push resulting commit(s) to --remote")
    parser.add_argument("--create-pr", action="store_true", help="Open a GitHub PR after --push")
    parser.add_argument("--github-repo", default=None, help="GitHub OWNER/REPO for --create-pr / reconciliation")
    parser.add_argument("--github-token-env", default="GITHUB_TOKEN", help="Env var holding GitHub token for --create-pr / reconciliation")
    parser.add_argument("--api-base-url", default="https://api.github.com", help="GitHub REST API base URL")
    parser.add_argument("--reconcile-only", action="store_true", help="Only reconcile batched PR statuses without flushing queued rows")
    parser.add_argument("--allow-local-remote", action="store_true", help="Allow file:// or local git remotes")
    parser.add_argument("--author-name", default=DEFAULT_AUTHOR_NAME, help="Git commit author/committer name")
    parser.add_argument("--author-email", default=DEFAULT_AUTHOR_EMAIL, help="Git commit author/committer email")
    parser.add_argument("--dry-run", action="store_true", help="Verify and compute deterministic summary without mutating git or SQLite")
    args = parser.parse_args(argv)

    try:
        _reject_pat_when_submit_enabled()
        if args.reconcile_only:
            summary = reconcile_batched_submissions(
                queue_db_path=args.queue_db,
                repo_root=args.repo_root,
                lock_file=args.lock_file,
                base_ref=args.base_ref,
                remote=args.remote,
                fetch=args.fetch,
                allow_local_remote=args.allow_local_remote,
                github_repo=args.github_repo,
                github_token_env=args.github_token_env,
                api_base_url=args.api_base_url,
                dry_run=args.dry_run,
            )
        else:
            summary = flush_submissions(
                queue_db_path=args.queue_db,
                repo_root=args.repo_root,
                lock_file=args.lock_file,
                max_batch=args.max_batch,
                base_ref=args.base_ref,
                remote=args.remote,
                target_branch=args.target_branch,
                fetch=args.fetch,
                push=args.push,
                create_pr=args.create_pr,
                github_repo=args.github_repo,
                github_token_env=args.github_token_env,
                api_base_url=args.api_base_url,
                allow_local_remote=args.allow_local_remote,
                dry_run=args.dry_run,
                author_name=args.author_name,
                author_email=args.author_email,
            )
    except FlushLockHeldError as exc:
        print(json.dumps({"status": "locked", "error": str(exc)}), file=sys.stderr)
        return 2
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 1

    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
