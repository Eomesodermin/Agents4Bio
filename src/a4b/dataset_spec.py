"""Declarative `dataset_spec.yaml` reader and validator for Route B datasets (KAN-310).

Replaces bespoke `parse.py` adapters for standard tabular and GEO series matrix shapes with
a strictly declarative, zero-code YAML specification. All file reads enforce regular-file
checks, path-containment, manifest SHA-256 pinning, bounded gzip/XLSX decompression,
ReDoS-safe regex validation, and explicit exclusion logging (`exclusions.csv`).
"""

from __future__ import annotations

import csv
import datetime
import gzip
import hashlib
import io
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any

import numpy as np
import pandas as pd
import yaml

from a4b._common import import_datasets_module, read_regular_file, sanitize_csv_cell
from a4b.contributors import LEADERBOARD_EXCLUDED_CONTRIBUTORS, _normalise_contributor_name
from a4b.data_fetch import (
    DataFetchError,
    size_tier_cap as _size_tier_cap,
    validate_safe_relative_name,
)
from a4b.registry import find_repo_root
from a4b.schema_validator import load_and_validate
from a4b.yaml_bounds import BoundedSafeLoader

DATASET_SPEC_FILENAME = "dataset_spec.yaml"
EXCLUSIONS_FILENAME = "exclusions.csv"
EXCLUSIONS_COLUMNS = ("dataset_id", "kind", "id", "reason", "detail")

MAX_SPEC_YAML_BYTES = 256 * 1024  # 256 KiB
MAX_DECOMPRESSED_BYTES = 200 * 1024 * 1024  # 200 MiB
MAX_MATRIX_ROWS = 250_000
MAX_MATRIX_COLS = 20_000
MAX_REGEX_CHARS = 128
MAX_FEATURE_STR_CHARS = 512
MAX_EXCLUSIONS_ROWS = 1_000_000
MAX_EXCLUSIONS_BYTES = 100 * 1024 * 1024

ALLOWED_ENCODINGS = frozenset({"utf-8", "utf-8-sig", "latin-1", "cp1252", "ascii"})
_NUM_DOT_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_NUM_COMMA_RE = re.compile(r"^[+-]?(?:[0-9]+(?:,[0-9]*)?|,[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_NON_FINITE_TEXT = frozenset({"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"})
_DEFAULT_NA_TEXT = frozenset({"", "na", "n/a", "null", "none", "nan"})
_ENSEMBL_GENE_VERSION_RE = re.compile(r"^(ENS[A-Z]*G[0-9]{6,})\.[0-9]+$", re.IGNORECASE)
_TECH_SUFFIX_RE = re.compile(r"([_.-](?:l|lane|rep|tech|run|lib)[0-9]+)$", re.IGNORECASE)
_CELL_RANGE_RE = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*):([A-Z]{1,3})([1-9][0-9]*)$")
_MONTHS = "(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_EXCEL_DATE_MANGLED_RE = re.compile(
    rf"^(?:[0-9]{{1,2}}-{_MONTHS}|{_MONTHS}-[0-9]{{1,2}}|"
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[ T]00:00:00)?|"
    r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})$",
    re.IGNORECASE,
)


class DatasetSpecError(ValueError):
    """Raised when a declarative dataset_spec.yaml or its input files fail validation."""


class _StrictSpecYamlLoader(BoundedSafeLoader):
    """Bounded SafeLoader that refuses duplicate mapping keys in declarative dataset specs."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                if key in mapping:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"found duplicate key {key!r}",
                        key_node.start_mark,
                    )
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"unhashable mapping key {key_node.value!r}",
                    key_node.start_mark,
                ) from exc
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _strict_yaml_load(text: str) -> Any:
    return yaml.load(text, Loader=_StrictSpecYamlLoader)


def is_declarative_dataset_dir(ddir: Path, manifest: dict[str, Any] | None = None) -> bool:
    """Return True when `ddir` or `manifest` declares a declarative `dataset_spec.yaml`."""
    if isinstance(manifest, dict) and manifest.get("dataset_spec") == DATASET_SPEC_FILENAME:
        return True
    spec_path = Path(ddir) / DATASET_SPEC_FILENAME
    return spec_path.exists() or spec_path.is_symlink()


def validate_safe_regex(pattern: str, *, max_groups: int = 1) -> re.Pattern[str]:
    """Compile a regex only after rejecting ReDoS patterns (nested quantifiers, quantified alternation, lookarounds, backrefs)."""
    if not isinstance(pattern, str) or not pattern:
        raise DatasetSpecError("Regex pattern must be a non-empty string")
    if len(pattern) > MAX_REGEX_CHARS:
        raise DatasetSpecError(f"Regex pattern exceeds {MAX_REGEX_CHARS} character cap")

    # Scan pattern structure linearly to reject nested quantifiers, quantified alternation,
    # polynomial/cubic multi-quantifier backtracking, exponential optional chains, backreferences, and (? extensions.
    stack: list[dict[str, bool]] = [
        {"has_quant": False, "has_branch": False, "has_dot": False, "has_quant_since_sep": False, "had_sep": False}
    ]
    in_char_class = False
    char_class_content_start = -1
    char_class_negated = False
    char_class_escapes: set[str] = set()
    i = 0
    n = len(pattern)
    prev_was_quant = False
    prev_atom_is_dot = False
    pending_consuming = False
    unbounded_count = 0
    has_wildcard_unbounded = False

    def _flush_pending_as_sep() -> None:
        nonlocal pending_consuming
        if pending_consuming:
            stack[-1]["has_quant_since_sep"] = False
            stack[-1]["had_sep"] = True
            pending_consuming = False

    def _record_unbounded(is_dot: bool) -> None:
        nonlocal unbounded_count, has_wildcard_unbounded
        unbounded_count += 1
        if is_dot:
            has_wildcard_unbounded = True
        if unbounded_count > 2 or (has_wildcard_unbounded and unbounded_count > 1):
            raise DatasetSpecError(
                f"Unsafe regex rejected (too many unbounded quantifiers): {pattern!r}"
            )

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n:
                raise DatasetSpecError(f"Trailing backslash in regex {pattern!r}")
            nxt = pattern[i + 1]
            if in_char_class:
                char_class_escapes.add(nxt)
            elif nxt.isdigit() or nxt == "g":
                raise DatasetSpecError(f"Backreferences are forbidden in declarative regex: {pattern!r}")
            else:
                _flush_pending_as_sep()
                pending_consuming = nxt not in ("b", "B", "A", "Z")
            prev_was_quant = False
            prev_atom_is_dot = False
            i += 2
            continue
        if in_char_class:
            if ch == "]" and i > char_class_content_start:
                in_char_class = False
                is_broad_class = (
                    ("s" in char_class_escapes and "S" in char_class_escapes)
                    or ("d" in char_class_escapes and "D" in char_class_escapes)
                    or ("w" in char_class_escapes and "W" in char_class_escapes)
                    or (
                        char_class_negated
                        and pattern[char_class_content_start:i]
                        in (r"\n", r"\r", r"\r\n", r"\n\r", "\n", "\r", "\r\n", "\n\r", r"\x00", r"\0")
                    )
                )
                if is_broad_class:
                    stack[-1]["has_dot"] = True
                    prev_atom_is_dot = True
                else:
                    prev_atom_is_dot = False
                prev_was_quant = False
                pending_consuming = True
            i += 1
            continue
        if ch == "[":
            _flush_pending_as_sep()
            in_char_class = True
            char_class_negated = i + 1 < n and pattern[i + 1] == "^"
            char_class_content_start = i + 2 if char_class_negated else i + 1
            char_class_escapes = set()
            prev_was_quant = False
            prev_atom_is_dot = False
            i = char_class_content_start
            continue
        if ch == "(":
            _flush_pending_as_sep()
            if i + 1 < n and pattern[i + 1] == "?":
                if not pattern.startswith("(?:", i):
                    raise DatasetSpecError(f"Unsupported regex extension '(?' in {pattern!r}; only '(?:' is permitted")
                i += 3
            else:
                i += 1
            stack.append(
                {
                    "has_quant": False,
                    "has_branch": False,
                    "has_dot": False,
                    "has_quant_since_sep": stack[-1]["has_quant_since_sep"],
                    "had_sep": False,
                }
            )
            prev_was_quant = False
            prev_atom_is_dot = False
            continue
        if ch == ")":
            if len(stack) <= 1:
                raise DatasetSpecError(f"Unmatched ')' in regex {pattern!r}")
            _flush_pending_as_sep()
            grp = stack.pop()
            # Check if this group is immediately quantified.
            j = i + 1
            group_quantified = j < n and pattern[j] in ("*", "+", "?", "{")
            if group_quantified and (grp["has_quant"] or grp["has_branch"]):
                raise DatasetSpecError(
                    f"Unsafe regex rejected (nested quantifier or quantified alternation): {pattern!r}"
                )
            if grp["has_quant"]:
                stack[-1]["has_quant"] = True
            if grp["has_branch"]:
                stack[-1]["has_branch"] = True
            if grp["has_dot"]:
                stack[-1]["has_dot"] = True
            if group_quantified:
                pending_consuming = True
            elif not grp["has_quant"] and not grp["has_branch"] and grp["had_sep"]:
                stack[-1]["has_quant_since_sep"] = False
                stack[-1]["had_sep"] = True
            elif grp["has_quant_since_sep"]:
                stack[-1]["has_quant_since_sep"] = True
            prev_was_quant = False
            prev_atom_is_dot = grp["has_dot"]
            i += 1
            continue
        if ch == "|":
            _flush_pending_as_sep()
            stack[-1]["has_branch"] = True
            prev_was_quant = False
            prev_atom_is_dot = False
            i += 1
            continue
        if ch in ("*", "+", "?"):
            if ch == "?" and prev_was_quant:
                # Lazy quantifier modifier (e.g. +?) is allowed once; forbid ??+ etc.
                prev_was_quant = False
                prev_atom_is_dot = False
                i += 1
                continue
            if prev_was_quant:
                raise DatasetSpecError(f"Unsafe consecutive quantifiers in regex {pattern!r}")
            _record_unbounded(prev_atom_is_dot)
            if stack[-1]["has_quant_since_sep"]:
                raise DatasetSpecError(
                    f"Unsafe regex rejected (adjacent variable quantifiers): {pattern!r}"
                )
            stack[-1]["has_quant"] = True
            stack[-1]["has_quant_since_sep"] = True
            pending_consuming = False
            prev_was_quant = True
            prev_atom_is_dot = False
            i += 1
            continue
        if ch == "{":
            close = pattern.find("}", i + 1)
            if close == -1:
                raise DatasetSpecError(f"Unclosed quantifier '{{' in regex {pattern!r}")
            body = pattern[i + 1 : close]
            if not re.fullmatch(r"(?:[0-9]+(?:,[0-9]*)?|,[0-9]+)", body):
                raise DatasetSpecError(f"Invalid quantifier '{{{body}}}' in regex {pattern!r}")
            if prev_was_quant:
                raise DatasetSpecError(f"Unsafe consecutive quantifiers in regex {pattern!r}")
            is_variable = False
            exact_count = 0
            if "," in body:
                m_str, n_str = body.split(",", 1)
                if not m_str or not n_str or int(m_str) != int(n_str):
                    is_variable = True
                    _record_unbounded(prev_atom_is_dot)
                else:
                    exact_count = int(m_str)
            else:
                exact_count = int(body)
            if is_variable:
                if stack[-1]["has_quant_since_sep"]:
                    raise DatasetSpecError(
                        f"Unsafe regex rejected (adjacent variable quantifiers): {pattern!r}"
                    )
                stack[-1]["has_quant_since_sep"] = True
            elif exact_count >= 1 and pending_consuming:
                stack[-1]["has_quant_since_sep"] = False
                stack[-1]["had_sep"] = True
            pending_consuming = False
            stack[-1]["has_quant"] = True
            prev_was_quant = True
            prev_atom_is_dot = False
            i = close + 1
            continue
        if ch in ("^", "$"):
            _flush_pending_as_sep()
            prev_atom_is_dot = False
            prev_was_quant = False
            i += 1
            continue
        _flush_pending_as_sep()
        if ch == ".":
            stack[-1]["has_dot"] = True
            prev_atom_is_dot = True
        else:
            prev_atom_is_dot = False
        pending_consuming = True
        prev_was_quant = False
        i += 1

    if in_char_class or len(stack) != 1:
        raise DatasetSpecError(f"Unbalanced brackets or parentheses in regex {pattern!r}")
    if unbounded_count > 1 and (
        stack[0]["has_branch"] or not (pattern.startswith("^") or pattern.startswith(r"\A"))
    ):
        raise DatasetSpecError(
            f"Unsafe regex rejected (multi-quantifier pattern must be start-anchored without top-level alternation): {pattern!r}"
        )

    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise DatasetSpecError(f"Invalid regex {pattern!r}: {exc}") from exc
    if compiled.groups > max_groups:
        raise DatasetSpecError(
            f"Regex {pattern!r} defines {compiled.groups} capture groups (max allowed: {max_groups})"
        )
    return compiled


def _validate_regex_replace(pattern: str, repl: str, *, max_groups: int = 1) -> tuple[re.Pattern[str], str]:
    """Compile a safe regex_replace pattern and verify `repl` template is valid for its capture groups."""
    compiled = validate_safe_regex(pattern, max_groups=max_groups)
    if not isinstance(repl, str):
        raise DatasetSpecError("regex_replace.repl must be a string")
    try:
        compiled.sub(repl, "")
    except (re.error, IndexError) as exc:
        raise DatasetSpecError(f"Invalid regex_replace.repl {repl!r} for pattern {pattern!r}: {exc}") from exc
    return compiled, repl


def _safe_resolve_regular(base_dir: Path, rel_name: str, *, max_bytes: int, label: str) -> bytes:
    try:
        validate_safe_relative_name(rel_name, label)
    except DataFetchError as exc:
        raise DatasetSpecError(str(exc)) from exc
    cur = base_dir
    for part in rel_name.split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise DatasetSpecError(f"Refusing symlink for {label}: {rel_name}")
    base_res = base_dir.resolve()
    target_res = cur.resolve()
    if base_res not in target_res.parents and target_res != base_res:
        raise DatasetSpecError(f"Path traversal blocked for {label}: {rel_name}")
    try:
        return read_regular_file(
            cur,
            max_bytes=max_bytes,
            label=label,
            symlink_error=lambda: DatasetSpecError(f"Refusing symlink for {label}: {rel_name}"),
            non_regular_error=lambda _st: DatasetSpecError(f"Refusing non-regular file for {label}: {rel_name}"),
            size_error=lambda sz: DatasetSpecError(
                f"{label} ({rel_name}) exceeds size cap of {max_bytes} bytes"
                + (f" (got {sz})" if sz is not None else "")
            ),
        )
    except FileNotFoundError as exc:
        raise DatasetSpecError(f"Missing source input file for {label}: {rel_name}") from exc
    except OSError as exc:
        raise DatasetSpecError(f"Cannot read {label} ({rel_name}): {exc}") from exc


def _decompress_gzip_bounded(raw_bytes: bytes, *, max_decompressed_bytes: int, label: str) -> bytes:
    out = bytearray()
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes), mode="rb") as gz:
            while True:
                chunk = gz.read(65536)
                if not chunk:
                    break
                if len(out) + len(chunk) > max_decompressed_bytes:
                    raise DatasetSpecError(
                        f"Decompressed {label} exceeds {max_decompressed_bytes} byte cap (decompression bomb refused)"
                    )
                out.extend(chunk)
    except DatasetSpecError:
        raise
    except (OSError, EOFError, ValueError) as exc:
        raise DatasetSpecError(f"Corrupt or unsafe gzip payload for {label}: {exc}") from exc
    return bytes(out)


def _load_source_bytes(
    base_dir: Path,
    src_entry: dict[str, Any],
    *,
    compression: str = "auto",
    max_raw_bytes: int | None = None,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> bytes:
    lname = src_entry["local_name"]
    tier_cap = _size_tier_cap(src_entry.get("kind"))
    cap = min(tier_cap, max_raw_bytes) if max_raw_bytes is not None else tier_cap
    raw = _safe_resolve_regular(base_dir, lname, max_bytes=cap, label=f"source {lname}")

    expected_bytes = src_entry.get("bytes")
    if expected_bytes is not None and len(raw) != expected_bytes:
        raise DatasetSpecError(f"Byte size mismatch on {lname}: expected {expected_bytes}, got {len(raw)}")
    expected_sha = src_entry.get("sha256")
    if expected_sha:
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha:
            raise DatasetSpecError(f"SHA256 mismatch on {lname}: expected {expected_sha}, got {actual_sha}")

    is_gz = compression == "gzip" or (
        compression == "auto" and (lname.lower().endswith(".gz") or raw[:2] == b"\x1f\x8b")
    )
    if is_gz:
        return _decompress_gzip_bounded(raw, max_decompressed_bytes=max_decompressed_bytes, label=lname)
    return raw


def load_dataset_spec(ddir: Path, manifest: dict[str, Any], repo_root: Path) -> tuple[dict[str, Any], list[str]]:
    """Load, schema-validate, and cross-check `dataset_spec.yaml` against `manifest.yaml`."""
    errors: list[str] = []
    spec_path = Path(ddir) / DATASET_SPEC_FILENAME
    if spec_path.is_symlink():
        return {}, [f"Refusing {DATASET_SPEC_FILENAME} that is a symlink: {spec_path}"]
    try:
        raw = read_regular_file(spec_path, max_bytes=MAX_SPEC_YAML_BYTES, label=DATASET_SPEC_FILENAME)
    except FileNotFoundError:
        return {}, [f"Missing {DATASET_SPEC_FILENAME} in {ddir}"]
    except (ValueError, OSError) as exc:
        return {}, [f"Cannot read {DATASET_SPEC_FILENAME}: {exc}"]

    try:
        spec = _strict_yaml_load(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        return {}, [f"{DATASET_SPEC_FILENAME} is not valid UTF-8: {exc}"]
    except Exception as exc:
        return {}, [f"YAML parse error in {DATASET_SPEC_FILENAME}: {exc}"]

    if not isinstance(spec, dict):
        return {}, [f"{DATASET_SPEC_FILENAME} must be a YAML mapping"]

    for serr in load_and_validate(spec, "dataset_spec.schema.json", repo_root):
        errors.append(f"SCHEMA[{DATASET_SPEC_FILENAME}]: {serr}")
    if errors:
        return spec, errors

    if spec["dataset_id"] != manifest["dataset_id"]:
        errors.append(
            f"{DATASET_SPEC_FILENAME}: dataset_id {spec['dataset_id']!r} differs from manifest.yaml dataset_id {manifest['dataset_id']!r}"
        )
    if ".." in spec["dataset_id"] or "/" in spec["dataset_id"] or "\\" in spec["dataset_id"]:
        errors.append(f"{DATASET_SPEC_FILENAME}: unsafe dataset_id {spec['dataset_id']!r}")

    declared_sources = {s["local_name"]: s for s in manifest.get("sources", [])}
    samples_cfg = spec["samples"]
    matrix_cfg = spec["matrix"]

    for section_name, cfg in (("samples", samples_cfg), ("matrix", matrix_cfg)):
        delim = cfg.get("delimiter")
        if delim is not None and (not isinstance(delim, str) or len(delim) != 1):
            errors.append(f"{DATASET_SPEC_FILENAME}: {section_name}.delimiter must be a single character, got {delim!r}")
        src_name = cfg["source"]
        if src_name not in declared_sources:
            errors.append(
                f"{DATASET_SPEC_FILENAME}: {section_name}.source {src_name!r} is not declared in manifest.yaml sources"
            )
            continue
        src_entry = declared_sources[src_name]
        if cfg.get("format") == "excel" and src_entry.get("sheets"):
            sheet = cfg.get("sheet")
            cell_range = cfg.get("cell_range")
            allowed_sheets = src_entry["sheets"]
            if not any(
                item.get("sheet") == sheet and (item.get("cell_range") is None or item.get("cell_range") == cell_range)
                for item in allowed_sheets
            ):
                errors.append(
                    f"{DATASET_SPEC_FILENAME}: {section_name} Excel (sheet={sheet!r}, cell_range={cell_range!r}) "
                    f"does not match manifest.yaml sources[{src_name!r}].sheets"
                )

    feat_cfg = matrix_cfg.get("feature_id") or {}
    if "split_delimiter" in feat_cfg and "split_index" not in feat_cfg:
        errors.append(f"{DATASET_SPEC_FILENAME}: matrix.feature_id.split_delimiter requires split_index")
    if "split_index" in feat_cfg and "split_delimiter" not in feat_cfg:
        errors.append(f"{DATASET_SPEC_FILENAME}: matrix.feature_id.split_index requires split_delimiter")
    if "regex_extract" in feat_cfg:
        try:
            validate_safe_regex(feat_cfg["regex_extract"], max_groups=1)
        except DatasetSpecError as exc:
            errors.append(f"{DATASET_SPEC_FILENAME}: matrix.feature_id.regex_extract: {exc}")
    if "regex_replace" in feat_cfg:
        try:
            _validate_regex_replace(
                feat_cfg["regex_replace"]["pattern"],
                feat_cfg["regex_replace"]["repl"],
                max_groups=1,
            )
        except DatasetSpecError as exc:
            errors.append(f"{DATASET_SPEC_FILENAME}: matrix.feature_id.regex_replace: {exc}")

    probe_map_cfg = feat_cfg.get("probe_map")
    if probe_map_cfg is not None:
        pm_src = probe_map_cfg["source"]
        if pm_src not in declared_sources:
            errors.append(
                f"{DATASET_SPEC_FILENAME}: matrix.feature_id.probe_map.source {pm_src!r} is not declared in manifest.yaml sources"
            )
        else:
            pm_entry = declared_sources[pm_src]
            if not pm_entry.get("sha256") or pm_entry.get("bytes") is None:
                errors.append(
                    f"{DATASET_SPEC_FILENAME}: matrix.feature_id.probe_map.source {pm_src!r} must be pinned with sha256 and bytes in manifest.yaml sources"
                )

    if matrix_cfg.get("layout", "wide_matrix") == "wide_matrix":
        if "feature_column" not in matrix_cfg and "feature_column_index" not in matrix_cfg and matrix_cfg.get("format") != "geo_series_matrix":
            errors.append(
                f"{DATASET_SPEC_FILENAME}: matrix.feature_column (or feature_column_index) is required for wide_matrix"
            )
        if "feature_column" in matrix_cfg and "feature_column_index" in matrix_cfg:
            errors.append(
                f"{DATASET_SPEC_FILENAME}: matrix.feature_column and matrix.feature_column_index are mutually exclusive"
            )

    num_cfg = matrix_cfg.get("numeric") or {}
    errors.extend(_validate_na_values(num_cfg.get("na_values")))

    col_renames = samples_cfg.get("column_renames")
    if col_renames is not None:
        if not isinstance(col_renames, dict) or not all(
            isinstance(k, str) and k and isinstance(v, str) and v for k, v in col_renames.items()
        ):
            errors.append(f"{DATASET_SPEC_FILENAME}: samples.column_renames must map non-empty strings to non-empty strings")

    val_maps = samples_cfg.get("value_maps")
    if val_maps is not None:
        if not isinstance(val_maps, dict) or not all(
            isinstance(col, str) and col and isinstance(mp, dict) for col, mp in val_maps.items()
        ):
            errors.append(f"{DATASET_SPEC_FILENAME}: samples.value_maps must map column names to replacement dicts")

    col_to_sample = matrix_cfg.get("column_to_sample")
    if col_to_sample is not None:
        if not isinstance(col_to_sample, dict) or not col_to_sample or not all(
            isinstance(k, str) and k and isinstance(v, str) and v for k, v in col_to_sample.items()
        ):
            errors.append(f"{DATASET_SPEC_FILENAME}: matrix.column_to_sample must map non-empty column names to sample IDs")

    return spec, errors


def _validate_na_values(na_values: list[Any] | None) -> list[str]:
    """Refuse infinity spellings and numeric-looking tokens in `matrix.numeric.na_values`."""
    if not na_values:
        return []
    errors: list[str] = []
    for bad_na in na_values:
        if isinstance(bad_na, str) and bad_na.strip().lower() in {"inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
            errors.append(f"{DATASET_SPEC_FILENAME}: matrix.numeric.na_values cannot treat {bad_na!r} as NA")
        elif isinstance(bad_na, str):
            stripped = bad_na.strip()
            if _NUM_DOT_RE.fullmatch(stripped) or _NUM_COMMA_RE.fullmatch(stripped):
                errors.append(
                    f"{DATASET_SPEC_FILENAME}: matrix.numeric.na_values cannot treat numeric text {bad_na!r} as NA"
                )
    return errors


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx


def _decode_text(payload: bytes, encoding: str, label: str) -> str:
    if encoding not in ALLOWED_ENCODINGS:
        raise DatasetSpecError(f"Unsupported text encoding {encoding!r} for {label}")
    try:
        return payload.decode(encoding, errors="strict")
    except UnicodeDecodeError as exc:
        raise DatasetSpecError(f"Failed to decode {label} as {encoding!r}: {exc}") from exc


def _read_delimited_rows(
    text: str,
    *,
    delimiter: str,
    skip_rows: int = 0,
    comment_prefix: str | None = None,
    max_rows: int = MAX_MATRIX_ROWS,
    max_cols: int = MAX_MATRIX_COLS,
    label: str = "table",
    dropped_comments: list[tuple[int, str]] | None = None,
    quoting: int = csv.QUOTE_MINIMAL,
) -> tuple[list[str], list[tuple[int, list[Any]]]]:
    if not isinstance(delimiter, str) or len(delimiter) != 1:
        raise DatasetSpecError(f"{label}: delimiter must be a single character, got {delimiter!r}")
    lines = text.splitlines()
    if skip_rows:
        if skip_rows >= len(lines):
            raise DatasetSpecError(f"{label}: skip_rows={skip_rows} skips entire file ({len(lines)} lines)")
        lines = lines[skip_rows:]
    if comment_prefix:
        kept_lines: list[str] = []
        for offset, ln in enumerate(lines, start=skip_rows + 1):
            if ln.startswith(comment_prefix):
                if dropped_comments is not None:
                    dropped_comments.append((offset, ln))
            else:
                kept_lines.append(ln)
        lines = kept_lines
    filtered = "\n".join(lines)
    try:
        reader = csv.reader(io.StringIO(filtered, newline=""), delimiter=delimiter, quoting=quoting)
        header: list[str] | None = None
        rows: list[tuple[int, list[Any]]] = []
        for raw_idx, row in enumerate(reader, start=1):
            if not row or (len(row) == 1 and row[0] == ""):
                continue
            if header is None:
                if len(row) > max_cols:
                    raise DatasetSpecError(f"{label}: header has {len(row)} columns, exceeding cap {max_cols}")
                header = [h.strip() for h in row]
                seen_cols: set[str] = set()
                dup_cols: list[str] = []
                for h in header:
                    if h in seen_cols:
                        dup_cols.append(h)
                    seen_cols.add(h)
                if dup_cols:
                    raise DatasetSpecError(f"{label}: duplicate column names in header: {sorted(set(dup_cols))}")
                continue
            data_idx = len(rows) + 1
            if data_idx > max_rows:
                raise DatasetSpecError(f"{label}: row count exceeds cap of {max_rows}")
            if len(row) != len(header):
                raise DatasetSpecError(
                    f"{label}: row {raw_idx} has {len(row)} fields, expected {len(header)} matching header"
                )
            rows.append((data_idx, list(row)))
    except DatasetSpecError:
        raise
    except (csv.Error, TypeError) as exc:
        raise DatasetSpecError(f"{label}: failed to parse delimited table: {exc}") from exc
    if header is None or not rows:
        raise DatasetSpecError(f"{label}: table is empty or missing data rows")
    return header, rows


def _read_geo_series_matrix_rows(
    text: str,
    *,
    max_rows: int = MAX_MATRIX_ROWS,
    max_cols: int = MAX_MATRIX_COLS,
    label: str = "geo_series_matrix",
) -> tuple[list[str], list[tuple[int, list[Any]]], list[str] | None]:
    lines = text.splitlines()
    begin_idx: int | None = None
    end_idx: int | None = None
    geo_accessions: list[str] | None = None

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "!series_matrix_table_begin":
            if begin_idx is not None:
                raise DatasetSpecError(f"{label}: duplicate '!series_matrix_table_begin' marker")
            begin_idx = idx
        elif stripped == "!series_matrix_table_end":
            if end_idx is not None:
                raise DatasetSpecError(f"{label}: duplicate '!series_matrix_table_end' marker")
            end_idx = idx
        elif begin_idx is None and line.startswith("!Sample_geo_accession\t"):
            parsed = next(csv.reader([line], delimiter="\t", quotechar='"'))
            geo_accessions = [c.strip() for c in parsed[1:] if c.strip()]

    if begin_idx is None or end_idx is None or end_idx <= begin_idx + 1:
        raise DatasetSpecError(
            f"{label}: valid '!series_matrix_table_begin' / '!series_matrix_table_end' block is required"
        )
    block_text = "\n".join(lines[begin_idx + 1 : end_idx])
    header, rows = _read_delimited_rows(
        block_text,
        delimiter="\t",
        max_rows=max_rows,
        max_cols=max_cols,
        label=label,
    )
    return header, rows, geo_accessions


def _read_geo_platform_annot_rows(
    text: str,
    *,
    max_rows: int = MAX_MATRIX_ROWS,
    max_cols: int = MAX_MATRIX_COLS,
    label: str = "geo_platform_annot",
) -> tuple[list[str], list[tuple[int, list[Any]]]]:
    """Parse a GEO platform annotation table bounded by `!platform_table_begin` and `!platform_table_end`."""
    lines = text.splitlines()
    begin_idx: int | None = None
    end_idx: int | None = None

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "!platform_table_begin":
            if begin_idx is not None:
                raise DatasetSpecError(f"{label}: duplicate '!platform_table_begin' marker")
            begin_idx = idx
        elif stripped == "!platform_table_end":
            if end_idx is not None:
                raise DatasetSpecError(f"{label}: duplicate '!platform_table_end' marker")
            end_idx = idx

    if begin_idx is None or end_idx is None or end_idx <= begin_idx + 1:
        raise DatasetSpecError(
            f"{label}: valid '!platform_table_begin' / '!platform_table_end' block is required"
        )
    block_text = "\n".join(lines[begin_idx + 1 : end_idx])
    return _read_delimited_rows(
        block_text,
        delimiter="\t",
        max_rows=max_rows,
        max_cols=max_cols,
        label=label,
        quoting=csv.QUOTE_NONE,
    )


def _load_probe_map(
    base_dir: Path,
    src_entry: dict[str, Any],
    pm_cfg: dict[str, Any],
    *,
    max_raw_bytes: int | None = None,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> dict[str, str]:
    """Load and validate a pinned probe-to-gene mapping source into `{probe_id: raw_target}`."""
    lname = src_entry["local_name"]
    payload = _load_source_bytes(
        base_dir,
        src_entry,
        compression=pm_cfg.get("compression", "auto"),
        max_raw_bytes=max_raw_bytes,
        max_decompressed_bytes=max_decompressed_bytes,
    )
    text = _decode_text(payload, pm_cfg.get("encoding", "utf-8"), lname)
    fmt = pm_cfg["format"]
    if fmt == "geo_platform_annot":
        header, rows = _read_geo_platform_annot_rows(text, label=lname)
    elif fmt == "csv":
        header, rows = _read_delimited_rows(text, delimiter=",", label=lname)
    elif fmt == "tsv":
        header, rows = _read_delimited_rows(text, delimiter="\t", label=lname)
    else:
        raise DatasetSpecError(f"Unsupported probe_map format: {fmt!r}")

    probe_col = pm_cfg["probe_column"]
    target_col = pm_cfg["target_column"]
    if probe_col not in header:
        raise DatasetSpecError(f"probe_map {lname!r} missing probe_column {probe_col!r}; columns: {header[:20]}")
    if target_col not in header:
        raise DatasetSpecError(f"probe_map {lname!r} missing target_column {target_col!r}; columns: {header[:20]}")
    p_idx = header.index(probe_col)
    t_idx = header.index(target_col)

    probe_to_target: dict[str, str] = {}
    for row_idx, row in rows:
        pid = "" if row[p_idx] is None else str(row[p_idx]).strip()
        if not pid:
            raise DatasetSpecError(f"probe_map {lname!r} has blank probe ID at row {row_idx}")
        tval = "" if row[t_idx] is None else str(row[t_idx]).strip()
        if pid in probe_to_target and probe_to_target[pid] != tval:
            raise DatasetSpecError(
                f"probe_map {lname!r} has conflicting targets for probe {pid!r}: {probe_to_target[pid]!r} vs {tval!r}"
            )
        probe_to_target[pid] = tval
    return probe_to_target


def _apply_probe_map(
    raw_series: pd.Series,
    mat_df: pd.DataFrame,
    pm_cfg: dict[str, Any],
    probe_to_target: dict[str, str],
    dataset_id: str,
    exclusions: list[dict[str, str]],
) -> tuple[pd.Series, pd.DataFrame]:
    """Map matrix probe IDs to target gene IDs via `probe_to_target`, logging dropped probes to `exclusions`."""
    unmapped_policy = pm_cfg.get("unmapped_probe_policy", "error")
    multi_policy = pm_cfg.get("multi_target_policy", "error")
    multi_delim = pm_cfg.get("multi_target_delimiter")
    target_prefix = pm_cfg.get("target_prefix") or ""
    pm_source = pm_cfg["source"]

    keep_mask: list[bool] = []
    kept_targets: list[str] = []
    for probe_id in raw_series.tolist():
        raw_target = probe_to_target.get(probe_id, "").strip()
        if multi_delim:
            tokens = list(dict.fromkeys(tok.strip() for tok in raw_target.split(multi_delim) if tok.strip()))
        else:
            tokens = [raw_target] if raw_target else []

        if not tokens:
            if unmapped_policy == "drop":
                exclusions.append(
                    {
                        "dataset_id": dataset_id,
                        "kind": "feature",
                        "id": str(probe_id),
                        "reason": "unmapped_probe",
                        "detail": f"probe_map={pm_source}",
                    }
                )
                keep_mask.append(False)
                continue
            raise DatasetSpecError(f"Unmapped probe ID {probe_id!r} in probe_map {pm_source!r}")

        if len(tokens) > 1:
            if multi_policy == "drop_ambiguous":
                exclusions.append(
                    {
                        "dataset_id": dataset_id,
                        "kind": "feature",
                        "id": str(probe_id),
                        "reason": "ambiguous_multi_target_probe",
                        "detail": f"targets={raw_target}",
                    }
                )
                keep_mask.append(False)
                continue
            raise DatasetSpecError(
                f"Ambiguous multi-target probe ID {probe_id!r} -> {raw_target!r} in probe_map {pm_source!r}"
            )

        tok = tokens[0]
        mapped_tok = tok if (not target_prefix or tok.startswith(target_prefix)) else f"{target_prefix}{tok}"
        kept_targets.append(mapped_tok)
        keep_mask.append(True)

    mask_arr = np.asarray(keep_mask, dtype=bool)
    filtered_df = mat_df.loc[mask_arr].copy()
    if filtered_df.empty:
        raise DatasetSpecError("No feature rows remained after probe_map mapping")
    return pd.Series(kept_targets, index=filtered_df.index), filtered_df


def _read_excel_rows(
    payload_bytes: bytes,
    *,
    sheet: str,
    cell_range: str | None = None,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    max_rows: int = MAX_MATRIX_ROWS,
    max_cols: int = MAX_MATRIX_COLS,
    label: str = "excel",
) -> tuple[list[str], list[tuple[int, list[Any]]]]:
    from a4b.data_tables import _inspect_xlsx_zip_safety

    _inspect_xlsx_zip_safety(payload_bytes, max_decompressed_bytes=max_decompressed_bytes)
    openpyxl = import_datasets_module("openpyxl", "a4b dataset_spec (.xlsx)")

    wb_vals = openpyxl.load_workbook(io.BytesIO(payload_bytes), read_only=True, data_only=True, keep_links=False)
    wb_forms = openpyxl.load_workbook(io.BytesIO(payload_bytes), read_only=True, data_only=False, keep_links=False)
    try:
        if sheet not in wb_vals.sheetnames:
            raise DatasetSpecError(f"{label}: sheet {sheet!r} not found; available: {wb_vals.sheetnames}")
        ws_vals = wb_vals[sheet]
        ws_forms = wb_forms[sheet]
        ws_vals.reset_dimensions()
        ws_forms.reset_dimensions()

        if cell_range is not None:
            m = _CELL_RANGE_RE.fullmatch(cell_range)
            if not m:
                raise DatasetSpecError(f"{label}: invalid Excel cell_range {cell_range!r}")
            min_col = _col_letters_to_index(m[1])
            min_row = int(m[2])
            max_col = _col_letters_to_index(m[3])
            max_row = int(m[4])
            if min_col > max_col or min_row > max_row:
                raise DatasetSpecError(f"{label}: cell_range {cell_range!r} must give top-left first")
            if (max_col - min_col + 1) > max_cols:
                raise DatasetSpecError(f"{label}: cell_range exceeds column cap {max_cols}")
            if (max_row - min_row) > max_rows:
                raise DatasetSpecError(f"{label}: cell_range exceeds row cap {max_rows}")
            val_iter = ws_vals.iter_rows(min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col)
            form_iter = ws_forms.iter_rows(min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col)
        else:
            val_iter = ws_vals.iter_rows()
            form_iter = ws_forms.iter_rows()

        header: list[str] | None = None
        rows: list[tuple[int, list[Any]]] = []
        for row_idx, (vrow, frow) in enumerate(zip(val_iter, form_iter)):
            if len(vrow) > max_cols:
                raise DatasetSpecError(f"{label}: worksheet exceeds column cap {max_cols}")
            for col_i, (vc, fc) in enumerate(zip(vrow, frow)):
                if fc.data_type == "f" and vc.value is None and vc.data_type != "str":
                    raise DatasetSpecError(
                        f"{label}: formula cell at row {row_idx + 1} col {col_i + 1} has no stored value; formulas are not evaluated"
                    )
            vals = [c.value for c in vrow]
            if header is None:
                header = [f"Unnamed: {i}" if v is None else str(v).strip() for i, v in enumerate(vals)]
                if len(set(header)) != len(header):
                    dups = sorted({h for h in header if header.count(h) > 1})
                    raise DatasetSpecError(f"{label}: duplicate header column names: {dups}")
                continue
            data_idx = len(rows) + 1
            if data_idx > max_rows:
                raise DatasetSpecError(f"{label}: worksheet exceeds row cap {max_rows}")
            rows.append((data_idx, vals))
        if header is None or not rows:
            raise DatasetSpecError(f"{label}: sheet {sheet!r} has no header or data rows")
        return header, rows
    finally:
        wb_vals.close()
        wb_forms.close()


def _read_tabular_source(
    base_dir: Path,
    src_entry: dict[str, Any],
    cfg: dict[str, Any],
    *,
    default_format: str | None = None,
    max_raw_bytes: int | None = None,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    dropped_comments: list[tuple[int, str]] | None = None,
) -> tuple[list[str], list[tuple[int, list[Any]]], list[str] | None]:
    lname = src_entry["local_name"]
    fmt = cfg.get("format") or default_format
    if fmt is None:
        low = lname[:-3].lower() if lname.lower().endswith(".gz") else lname.lower()
        if low.endswith(".xlsx"):
            fmt = "excel"
        elif low.endswith(".csv"):
            fmt = "csv"
        else:
            fmt = "tsv"

    payload = _load_source_bytes(
        base_dir,
        src_entry,
        compression=cfg.get("compression", "auto"),
        max_raw_bytes=max_raw_bytes,
        max_decompressed_bytes=max_decompressed_bytes,
    )
    if fmt == "excel":
        header, rows = _read_excel_rows(
            payload,
            sheet=cfg["sheet"],
            cell_range=cfg.get("cell_range"),
            max_decompressed_bytes=max_decompressed_bytes,
            label=lname,
        )
        return header, rows, None

    text = _decode_text(payload, cfg.get("encoding", "utf-8"), lname)
    if fmt == "geo_series_matrix":
        return _read_geo_series_matrix_rows(text, label=lname)

    delim = cfg.get("delimiter")
    if delim is None:
        delim = "," if fmt == "csv" else "\t"
    header, rows = _read_delimited_rows(
        text,
        delimiter=delim,
        skip_rows=int(cfg.get("skip_rows", 0)),
        comment_prefix=cfg.get("comment_prefix"),
        label=lname,
        dropped_comments=dropped_comments,
    )
    return header, rows, None


def _parse_numeric_scalar(
    raw: Any,
    *,
    decimal_separator: str,
    na_set: frozenset[str],
    row_label: Any,
    col_label: Any,
) -> float:
    if raw is None:
        return float("nan")
    if isinstance(raw, (bool, np.bool_, datetime.date, datetime.datetime)):
        raise DatasetSpecError(
            f"Non-numeric {type(raw).__name__} value {raw!r} at feature {row_label!r}, sample {col_label!r}"
        )
    if isinstance(raw, (int, float, np.integer, np.floating)):
        fval = float(raw)
        if math.isinf(fval):
            raise DatasetSpecError(f"Infinite value {raw!r} at feature {row_label!r}, sample {col_label!r}")
        return fval
    if isinstance(raw, str):
        s = raw.strip()
        low = s.lower()
        if low in {"inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
            raise DatasetSpecError(f"Infinite text value {raw!r} at feature {row_label!r}, sample {col_label!r}")
        if low in na_set:
            return float("nan")
        if low in _NON_FINITE_TEXT:
            return float("nan")
        if decimal_separator == ",":
            if not _NUM_COMMA_RE.fullmatch(s):
                raise DatasetSpecError(
                    f"Malformed numeric text {raw!r} (decimal_separator=',') at feature {row_label!r}, sample {col_label!r}"
                )
            fval = float(s.replace(",", "."))
        else:
            if not _NUM_DOT_RE.fullmatch(s):
                raise DatasetSpecError(
                    f"Malformed numeric text {raw!r} at feature {row_label!r}, sample {col_label!r}"
                )
            fval = float(s)
        if math.isinf(fval):
            raise DatasetSpecError(f"Overflow/infinite numeric text {raw!r} at feature {row_label!r}, sample {col_label!r}")
        return fval
    raise DatasetSpecError(f"Unsupported matrix value {raw!r} at feature {row_label!r}, sample {col_label!r}")


def _is_excel_date_mangled(raw: Any) -> bool:
    if isinstance(raw, (datetime.date, datetime.datetime)):
        return True
    if isinstance(raw, str):
        return _EXCEL_DATE_MANGLED_RE.fullmatch(raw.strip()) is not None
    return False


def _clean_feature_string(
    raw: Any,
    feat_cfg: dict[str, Any],
    *,
    extract_re: re.Pattern[str] | None,
    replace_re: tuple[re.Pattern[str], str] | None,
    row_idx: int,
) -> str:
    if raw is None or (isinstance(raw, float) and math.isnan(raw)):
        return ""
    s = str(raw)
    if len(s) > MAX_FEATURE_STR_CHARS:
        raise DatasetSpecError(f"Feature identifier at row {row_idx} exceeds {MAX_FEATURE_STR_CHARS} characters")
    if feat_cfg.get("strip_whitespace", True):
        s = s.strip()
    if not s:
        return ""
    if "split_delimiter" in feat_cfg:
        parts = s.split(feat_cfg["split_delimiter"])
        idx = int(feat_cfg["split_index"])
        if idx < 0 or idx >= len(parts):
            raise DatasetSpecError(
                f"Row {row_idx}: split_index {idx} out of range for feature {s!r} with delimiter {feat_cfg['split_delimiter']!r}"
            )
        s = parts[idx].strip()
    if "strip_prefix" in feat_cfg and s.startswith(feat_cfg["strip_prefix"]):
        s = s[len(feat_cfg["strip_prefix"]) :]
    if "strip_suffix" in feat_cfg and s.endswith(feat_cfg["strip_suffix"]):
        s = s[: -len(feat_cfg["strip_suffix"])]
    if feat_cfg.get("strip_ensembl_version", False):
        m_ens = _ENSEMBL_GENE_VERSION_RE.fullmatch(s)
        if m_ens:
            s = m_ens.group(1)
    if extract_re is not None:
        if len(s) > MAX_FEATURE_STR_CHARS:
            raise DatasetSpecError(f"Feature identifier at row {row_idx} exceeds {MAX_FEATURE_STR_CHARS} characters")
        m_ext = extract_re.search(s)
        if m_ext is None:
            raise DatasetSpecError(f"Row {row_idx}: feature {s!r} did not match regex_extract")
        s = m_ext.group(1) if extract_re.groups >= 1 else m_ext.group(0)
    if replace_re is not None:
        if len(s) > MAX_FEATURE_STR_CHARS:
            raise DatasetSpecError(f"Feature identifier at row {row_idx} exceeds {MAX_FEATURE_STR_CHARS} characters")
        pat, repl = replace_re
        try:
            s = pat.sub(repl, s)
        except (re.error, IndexError) as exc:
            raise DatasetSpecError(f"Row {row_idx}: invalid regex_replace.repl {repl!r}: {exc}") from exc
        if len(s) > MAX_FEATURE_STR_CHARS:
            raise DatasetSpecError(
                f"Feature identifier at row {row_idx} exceeds {MAX_FEATURE_STR_CHARS} characters after regex_replace"
            )
    if feat_cfg.get("strip_whitespace", True):
        s = s.strip()
    case_mode = feat_cfg.get("case", "preserve")
    if case_mode == "upper":
        s = s.upper()
    elif case_mode == "lower":
        s = s.lower()
    return s


def _build_samples_df(
    base_dir: Path,
    manifest: dict[str, Any],
    spec: dict[str, Any],
    *,
    max_raw_bytes: int | None = None,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> tuple[pd.DataFrame, dict[str, str], list[dict[str, str]]]:
    """Read and validate `samples` table; return (samples_df, matrix_col -> sample_id, exclusions)."""
    samples_cfg = spec["samples"]
    declared_sources = {s["local_name"]: s for s in manifest.get("sources", [])}
    src_entry = declared_sources[samples_cfg["source"]]

    header, rows, _ = _read_tabular_source(
        base_dir,
        src_entry,
        samples_cfg,
        max_raw_bytes=max_raw_bytes,
        max_decompressed_bytes=max_decompressed_bytes,
    )
    df = pd.DataFrame([r for _, r in rows], columns=header)

    renames = samples_cfg.get("column_renames") or {}
    for src_col, dst_col in renames.items():
        if src_col not in df.columns:
            raise DatasetSpecError(f"samples.column_renames references missing column {src_col!r}")
        if dst_col != src_col and dst_col in df.columns and dst_col not in renames:
            raise DatasetSpecError(f"samples.column_renames target {dst_col!r} collides with existing column")
    if renames:
        df = df.rename(columns=renames)
        if df.columns.duplicated().any():
            raise DatasetSpecError("samples.column_renames produced duplicate column names")

    sid_col = samples_cfg.get("sample_id_column", "sample_id")
    if sid_col not in df.columns:
        raise DatasetSpecError(f"samples table missing sample_id column {sid_col!r}; columns: {list(df.columns)}")
    if sid_col != "sample_id":
        if "sample_id" in df.columns:
            raise DatasetSpecError(f"samples table already has 'sample_id' alongside sample_id_column {sid_col!r}")
        df = df.rename(columns={sid_col: "sample_id"})
    df["sample_id"] = df["sample_id"].map(lambda v: "" if v is None else str(v).strip())
    if (df["sample_id"] == "").any():
        raise DatasetSpecError("samples table contains blank sample_id values")
    if df["sample_id"].duplicated().any():
        dups = sorted(set(df.loc[df["sample_id"].duplicated(), "sample_id"]))
        raise DatasetSpecError(f"samples table has duplicate sample_id values: {dups[:5]}")

    rep_col = samples_cfg.get("replicate_unit_column", "replicate_unit_id")
    tech_grp = samples_cfg.get("technical_replicate_grouping")
    if rep_col in df.columns:
        if rep_col != "replicate_unit_id":
            if "replicate_unit_id" in df.columns:
                raise DatasetSpecError(f"samples table already has 'replicate_unit_id' alongside {rep_col!r}")
            df = df.rename(columns={rep_col: "replicate_unit_id"})
    elif tech_grp is not None:
        if "group_by_column" in tech_grp:
            gcol = tech_grp["group_by_column"]
            if gcol not in df.columns:
                raise DatasetSpecError(f"technical_replicate_grouping.group_by_column {gcol!r} not in samples table")
            df["replicate_unit_id"] = df[gcol]
        else:
            scol = tech_grp.get("source_column", "sample_id")
            if scol not in df.columns:
                raise DatasetSpecError(f"technical_replicate_grouping.source_column {scol!r} not in samples table")
            vals = df[scol].astype(str).str.strip()
            if "split_delimiter" in tech_grp:
                delim = tech_grp["split_delimiter"]
                idx = int(tech_grp.get("split_index", 0))
                grouped: list[str] = []
                for v in vals:
                    parts = v.split(delim)
                    if idx < 0 or idx >= len(parts):
                        raise DatasetSpecError(f"technical_replicate_grouping split_index {idx} out of range for {v!r}")
                    grouped.append(parts[idx].strip())
                df["replicate_unit_id"] = grouped
            elif tech_grp.get("strip_tech_suffix"):
                df["replicate_unit_id"] = [_TECH_SUFFIX_RE.sub("", v) for v in vals]
            else:
                raise DatasetSpecError("technical_replicate_grouping must set group_by_column, split_delimiter, or strip_tech_suffix")
    elif samples_cfg.get("replicate_unit_from_sample"):
        df["replicate_unit_id"] = df["sample_id"]
    else:
        raise DatasetSpecError(
            f"samples table missing replicate_unit_id column {rep_col!r} (set replicate_unit_from_sample or technical_replicate_grouping)"
        )

    df["replicate_unit_id"] = df["replicate_unit_id"].map(lambda v: "" if v is None else str(v).strip())
    if (df["replicate_unit_id"] == "").any():
        raise DatasetSpecError("samples table contains blank replicate_unit_id values")

    for col, mapping in (samples_cfg.get("value_maps") or {}).items():
        if col not in df.columns:
            raise DatasetSpecError(f"samples.value_maps references missing column {col!r}")
        norm_map = {str(k): v for k, v in mapping.items()}
        df[col] = df[col].map(lambda v: norm_map.get(str(v).strip(), v) if v is not None else v)

    # Apply manifest/spec sample exclusions explicitly and record every dropped sample.
    exclusions: list[dict[str, str]] = []
    manifest_excl_reasons = {
        str(item["sample_id"]): str(item["reason"])
        for item in (manifest.get("exclusions") or [])
        if isinstance(item, dict) and item.get("sample_id") is not None
    }
    spec_excl_ids = [str(s) for s in (samples_cfg.get("exclude_samples") or [])]
    all_excl_ids = dict(manifest_excl_reasons)
    for sid in spec_excl_ids:
        all_excl_ids.setdefault(sid, "excluded_by_dataset_spec")

    if all_excl_ids:
        keep_mask = ~df["sample_id"].isin(all_excl_ids)
        for sid in df.loc[~keep_mask, "sample_id"]:
            exclusions.append(
                {
                    "dataset_id": manifest["dataset_id"],
                    "kind": "sample",
                    "id": str(sid),
                    "reason": all_excl_ids[str(sid)],
                    "detail": "excluded_from_samples",
                }
            )
        df = df.loc[keep_mask].reset_index(drop=True)

    if df.empty:
        raise DatasetSpecError("samples table has 0 remaining samples after exclusions")

    mat_col_name = samples_cfg.get("matrix_column")
    matrix_col_to_sample: dict[str, str] = {}
    if mat_col_name is not None:
        if mat_col_name not in df.columns:
            raise DatasetSpecError(f"samples.matrix_column {mat_col_name!r} not found in samples table")
        mcols = df[mat_col_name].map(lambda v: "" if v is None else str(v).strip())
        if (mcols == "").any():
            raise DatasetSpecError(f"samples.matrix_column {mat_col_name!r} contains blank entries")
        if mcols.duplicated().any():
            dups = sorted(set(mcols[mcols.duplicated()]))
            raise DatasetSpecError(f"samples.matrix_column {mat_col_name!r} contains duplicates: {dups[:5]}")
        matrix_col_to_sample = dict(zip(mcols, df["sample_id"]))
    else:
        matrix_col_to_sample = {sid: sid for sid in df["sample_id"]}

    return df, matrix_col_to_sample, exclusions


def _resolve_source_base(src_entry: dict[str, Any], ddir: Path, in_dir: Path) -> Path:
    if src_entry.get("kind") == "contributor_sample_sheet":
        lname = src_entry["local_name"]
        if (ddir / lname).exists() or (ddir / lname).is_symlink():
            return ddir
    return in_dir


def _execute_dataset_spec_in_process(
    dataset_dir: str | Path,
    input_dir: str | Path | None,
    manifest: dict[str, Any],
    repo_root: Path | None = None,
    *,
    max_raw_bytes: int | None = None,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> tuple[pd.DataFrame, pd.DataFrame, list[dict[str, str]]]:
    """In-process implementation of declarative `dataset_spec.yaml` execution."""
    from a4b import sdk

    ddir = Path(dataset_dir)
    in_dir = Path(input_dir) if input_dir is not None else (ddir / "fixtures")
    root = find_repo_root(repo_root) if repo_root is not None else find_repo_root(None)

    spec, spec_errors = load_dataset_spec(ddir, manifest, root)
    if spec_errors:
        raise DatasetSpecError("; ".join(spec_errors))

    declared_sources = {s["local_name"]: s for s in manifest.get("sources", [])}
    s_src_entry = declared_sources[spec["samples"]["source"]]
    samples_base = _resolve_source_base(s_src_entry, ddir, in_dir)
    samples_df, s_col_to_sample, exclusions = _build_samples_df(
        samples_base,
        manifest,
        spec,
        max_raw_bytes=max_raw_bytes,
        max_decompressed_bytes=max_decompressed_bytes,
    )
    recorded_sample_exclusions = {item["id"] for item in exclusions if item.get("kind") == "sample"}

    matrix_cfg = spec["matrix"]
    m_src_entry = declared_sources[matrix_cfg["source"]]
    matrix_base = _resolve_source_base(m_src_entry, ddir, in_dir)
    dropped_comments: list[tuple[int, str]] = []
    header, rows, geo_accessions = _read_tabular_source(
        matrix_base,
        m_src_entry,
        matrix_cfg,
        max_raw_bytes=max_raw_bytes,
        max_decompressed_bytes=max_decompressed_bytes,
        dropped_comments=dropped_comments,
    )
    if dropped_comments:
        fmt = matrix_cfg.get("format")
        delim = matrix_cfg.get("delimiter") or ("," if fmt == "csv" else "\t")
        prefix = matrix_cfg.get("comment_prefix", "")
        for line_no, line_text in dropped_comments:
            lead = line_text.split(delim, 1)[0].strip()[:128] if isinstance(delim, str) and len(delim) == 1 else ""
            exclusions.append(
                {
                    "dataset_id": manifest["dataset_id"],
                    "kind": "feature_row",
                    "id": lead or f"line:{line_no}",
                    "reason": "comment_prefix_skipped",
                    "detail": f"line={line_no};prefix={prefix}",
                }
            )

    layout = matrix_cfg.get("layout", "wide_matrix")
    num_cfg = matrix_cfg.get("numeric") or {}
    dec_sep = num_cfg.get("decimal_separator", ".")
    na_list = num_cfg.get("na_values")
    na_errs = _validate_na_values(na_list)
    if na_errs:
        raise DatasetSpecError("; ".join(na_errs))
    na_set = frozenset(str(x).strip().lower() for x in na_list) if na_list is not None else _DEFAULT_NA_TEXT

    feat_cfg = matrix_cfg.get("feature_id") or {}
    extract_re = validate_safe_regex(feat_cfg["regex_extract"], max_groups=1) if "regex_extract" in feat_cfg else None
    replace_re = (
        _validate_regex_replace(
            feat_cfg["regex_replace"]["pattern"],
            feat_cfg["regex_replace"]["repl"],
            max_groups=1,
        )
        if "regex_replace" in feat_cfg
        else None
    )
    excel_date_policy = feat_cfg.get("excel_date_policy", "error")
    drop_blank_feature = bool(feat_cfg.get("drop_blank_feature", False))
    dup_feat_policy = feat_cfg.get("duplicate_feature_policy", "error")
    map_to_registry = bool(feat_cfg.get("map_to_registry", True))

    col_to_idx = {name: i for i, name in enumerate(header)}
    sample_ids = list(samples_df["sample_id"])
    all_excl_reasons = {
        str(item["sample_id"]): str(item["reason"])
        for item in (manifest.get("exclusions") or [])
        if isinstance(item, dict) and item.get("sample_id") is not None
    }
    for s in spec["samples"].get("exclude_samples") or []:
        all_excl_reasons.setdefault(str(s), "excluded_by_dataset_spec")
    excluded_sample_ids = set(all_excl_reasons)
    require_exact = bool(spec["samples"].get("require_exact_sample_match", True))

    if layout == "wide_matrix":
        if "feature_column_index" in matrix_cfg:
            f_idx = int(matrix_cfg["feature_column_index"])
            if f_idx < 0 or f_idx >= len(header):
                raise DatasetSpecError(f"matrix.feature_column_index {f_idx} out of range (header has {len(header)} columns)")
            f_col_name = header[f_idx]
        else:
            f_col_name = matrix_cfg.get("feature_column", "ID_REF" if matrix_cfg["format"] == "geo_series_matrix" else "")
            if f_col_name not in col_to_idx:
                raise DatasetSpecError(f"Missing matrix feature_column {f_col_name!r}; header columns: {header[:20]}")
            f_idx = col_to_idx[f_col_name]

        drop_cols_list = list(matrix_cfg.get("drop_columns") or [])
        drop_cols = set(drop_cols_list)
        for dc in drop_cols_list:
            if dc not in col_to_idx:
                raise DatasetSpecError(f"matrix.drop_columns names missing column {dc!r}")
            if dc == f_col_name:
                raise DatasetSpecError(f"matrix.drop_columns cannot include feature_column {dc!r}")
        for dc in drop_cols_list:
            exclusions.append(
                {
                    "dataset_id": manifest["dataset_id"],
                    "kind": "matrix_column",
                    "id": str(dc),
                    "reason": "dropped_matrix_column",
                    "detail": "matrix.drop_columns",
                }
            )

        explicit_col_map = matrix_cfg.get("column_to_sample")
        if explicit_col_map is not None:
            if len(set(explicit_col_map.values())) != len(explicit_col_map):
                raise DatasetSpecError("matrix.column_to_sample values must be unique sample IDs")
            col_map = dict(explicit_col_map)
        elif "sample_columns" in matrix_cfg:
            scols = list(matrix_cfg["sample_columns"])
            if len(set(scols)) != len(scols):
                raise DatasetSpecError("matrix.sample_columns contains duplicate column names")
            col_map = {c: s_col_to_sample.get(c, c) for c in scols}
        else:
            col_map = dict(s_col_to_sample)

        if geo_accessions is not None:
            matrix_non_feat = [c for i, c in enumerate(header) if i != f_idx and c not in drop_cols]
            if geo_accessions != matrix_non_feat:
                raise DatasetSpecError(
                    "GEO !Sample_geo_accession order/IDs do not match series matrix table header columns"
                )

        # Verify all expected sample columns exist in matrix header.
        missing_in_matrix = [mcol for mcol in col_map if mcol not in col_to_idx]
        if missing_in_matrix:
            raise DatasetSpecError(f"Matrix missing declared sample columns: {missing_in_matrix[:10]}")

        extra_matrix_cols = [
            c for i, c in enumerate(header)
            if i != f_idx and c not in drop_cols and c not in col_map and c not in excluded_sample_ids
        ]
        if require_exact and extra_matrix_cols:
            raise DatasetSpecError(
                f"Matrix has unmapped columns not in samples table or drop_columns: {extra_matrix_cols[:10]}"
            )
        for c in extra_matrix_cols:
            exclusions.append(
                {
                    "dataset_id": manifest["dataset_id"],
                    "kind": "matrix_column",
                    "id": str(c),
                    "reason": "unmatched_matrix_column",
                    "detail": "require_exact_sample_match=false",
                }
            )
        for c in [
            col_name
            for i, col_name in enumerate(header)
            if i != f_idx
            and col_name not in drop_cols
            and col_name not in col_map
            and col_name in excluded_sample_ids
            and col_name not in recorded_sample_exclusions
        ]:
            exclusions.append(
                {
                    "dataset_id": manifest["dataset_id"],
                    "kind": "matrix_column",
                    "id": str(c),
                    "reason": all_excl_reasons.get(c, "excluded_by_dataset_spec"),
                    "detail": "excluded_matrix_column",
                }
            )

        selected_pairs = [(mcol, sid) for mcol, sid in col_map.items() if sid in set(sample_ids)]
        if set(sid for _, sid in selected_pairs) != set(sample_ids):
            missing_sids = sorted(set(sample_ids) - {sid for _, sid in selected_pairs})
            raise DatasetSpecError(f"Samples missing from matrix columns: {missing_sids[:10]}")

        raw_features: list[str] = []
        numeric_rows: list[list[float]] = []
        selected_indices = [(col_to_idx[mcol], sid) for mcol, sid in selected_pairs]

        for row_idx, row in rows:
            raw_feat = row[f_idx]
            if _is_excel_date_mangled(raw_feat):
                if excel_date_policy == "exclude":
                    exclusions.append(
                        {
                            "dataset_id": manifest["dataset_id"],
                            "kind": "feature",
                            "id": str(raw_feat),
                            "reason": "excel_date_mangled_feature",
                            "detail": f"row={row_idx}",
                        }
                    )
                    continue
                raise DatasetSpecError(f"Excel-date-mangled feature cell {raw_feat!r} at row {row_idx}")

            clean_feat = _clean_feature_string(
                raw_feat, feat_cfg, extract_re=extract_re, replace_re=replace_re, row_idx=row_idx
            )
            if not clean_feat:
                if drop_blank_feature:
                    exclusions.append(
                        {
                            "dataset_id": manifest["dataset_id"],
                            "kind": "feature",
                            "id": f"row:{row_idx}",
                            "reason": "blank_feature",
                            "detail": f"row={row_idx}",
                        }
                    )
                    continue
                raise DatasetSpecError(f"Empty feature ID at row {row_idx}")

            parsed_vals = [
                _parse_numeric_scalar(
                    row[cidx],
                    decimal_separator=dec_sep,
                    na_set=na_set,
                    row_label=clean_feat,
                    col_label=sid,
                )
                for cidx, sid in selected_indices
            ]
            raw_features.append(clean_feat)
            numeric_rows.append(parsed_vals)

        if not raw_features:
            raise DatasetSpecError("No feature rows remained after declarative extraction")

        mat_df = pd.DataFrame(numeric_rows, columns=[sid for _, sid in selected_pairs], dtype="float64")
        raw_series = pd.Series(raw_features, index=mat_df.index)

    elif layout == "long_to_wide":
        f_col = matrix_cfg["feature_column"]
        s_col = matrix_cfg["sample_column"]
        v_col = matrix_cfg["value_column"]
        for req in (f_col, s_col, v_col):
            if req not in col_to_idx:
                raise DatasetSpecError(f"long_to_wide missing column {req!r}; header columns: {header[:20]}")
        f_idx, s_idx, v_idx = col_to_idx[f_col], col_to_idx[s_col], col_to_idx[v_col]
        dup_cell_policy = matrix_cfg.get("duplicate_cell_policy", "error")

        long_records: list[tuple[str, str, float]] = []
        valid_sids = set(sample_ids)
        seen_matrix_sids: set[str] = set()

        for row_idx, row in rows:
            raw_feat = row[f_idx]
            if _is_excel_date_mangled(raw_feat):
                if excel_date_policy == "exclude":
                    exclusions.append(
                        {
                            "dataset_id": manifest["dataset_id"],
                            "kind": "feature",
                            "id": str(raw_feat),
                            "reason": "excel_date_mangled_feature",
                            "detail": f"row={row_idx}",
                        }
                    )
                    continue
                raise DatasetSpecError(f"Excel-date-mangled feature cell {raw_feat!r} at row {row_idx}")
            clean_feat = _clean_feature_string(
                raw_feat, feat_cfg, extract_re=extract_re, replace_re=replace_re, row_idx=row_idx
            )
            if not clean_feat:
                if drop_blank_feature:
                    exclusions.append(
                        {
                            "dataset_id": manifest["dataset_id"],
                            "kind": "feature",
                            "id": f"row:{row_idx}",
                            "reason": "blank_feature",
                            "detail": f"row={row_idx}",
                        }
                    )
                    continue
                raise DatasetSpecError(f"Empty feature ID at row {row_idx}")

            raw_samp = "" if row[s_idx] is None else str(row[s_idx]).strip()
            if not raw_samp:
                raise DatasetSpecError(f"Empty sample ID at row {row_idx}")
            mapped_sid = s_col_to_sample.get(raw_samp, raw_samp)
            if mapped_sid in excluded_sample_ids:
                if mapped_sid not in recorded_sample_exclusions:
                    exclusions.append(
                        {
                            "dataset_id": manifest["dataset_id"],
                            "kind": "feature_row",
                            "id": f"{clean_feat}:{raw_samp}",
                            "reason": all_excl_reasons.get(mapped_sid, "excluded_by_dataset_spec"),
                            "detail": f"row={row_idx};excluded_sample_row",
                        }
                    )
                continue
            if mapped_sid not in valid_sids:
                if require_exact:
                    raise DatasetSpecError(f"long_to_wide row {row_idx}: sample {raw_samp!r} not in samples table")
                exclusions.append(
                    {
                        "dataset_id": manifest["dataset_id"],
                        "kind": "feature_row",
                        "id": f"{clean_feat}:{raw_samp}",
                        "reason": "unmatched_sample_row",
                        "detail": f"row={row_idx};require_exact_sample_match=false",
                    }
                )
                continue
            seen_matrix_sids.add(mapped_sid)
            val = _parse_numeric_scalar(
                row[v_idx], decimal_separator=dec_sep, na_set=na_set, row_label=clean_feat, col_label=mapped_sid
            )
            long_records.append((clean_feat, mapped_sid, val))

        missing_sids = sorted(valid_sids - seen_matrix_sids)
        if missing_sids:
            raise DatasetSpecError(f"long_to_wide missing observations for samples: {missing_sids[:10]}")
        if not long_records:
            raise DatasetSpecError("No rows remained in long_to_wide matrix after extraction")

        long_df = pd.DataFrame(long_records, columns=["_raw_feature", "_sample_id", "_value"])
        if dup_cell_policy == "error" and long_df.duplicated(subset=["_raw_feature", "_sample_id"]).any():
            dups = long_df.loc[long_df.duplicated(subset=["_raw_feature", "_sample_id"], keep=False), ["_raw_feature", "_sample_id"]]
            first = dups.iloc[0]
            raise DatasetSpecError(
                f"Duplicate (feature, sample) cell in long_to_wide: ({first['_raw_feature']!r}, {first['_sample_id']!r})"
            )
        if dup_cell_policy == "sum":
            long_df = long_df.groupby(["_raw_feature", "_sample_id"], sort=False, as_index=False)["_value"].sum(min_count=1)
        elif dup_cell_policy == "mean":
            long_df = long_df.groupby(["_raw_feature", "_sample_id"], sort=False, as_index=False)["_value"].mean()

        pivoted = long_df.pivot(index="_raw_feature", columns="_sample_id", values="_value")
        # Preserve first-seen feature order and sample_ids column order
        ordered_feats = list(dict.fromkeys(r[0] for r in long_records))
        mat_df = pivoted.loc[ordered_feats, sample_ids].astype("float64").reset_index(drop=True)
        raw_series = pd.Series(ordered_feats, index=mat_df.index)
    else:
        raise DatasetSpecError(f"Unsupported matrix layout: {layout!r}")

    num_transform = num_cfg.get("transform", "none")
    if num_transform != "none":
        vals = mat_df.to_numpy(dtype="float64")
        finite = vals[np.isfinite(vals)]
        if num_transform == "log2":
            if (finite <= 0.0).any():
                raise DatasetSpecError(
                    "matrix.numeric.transform='log2' encountered non-positive values (<= 0)"
                )
            with np.errstate(invalid="ignore"):
                mat_df = pd.DataFrame(np.log2(vals), index=mat_df.index, columns=mat_df.columns, dtype="float64")
        elif num_transform == "log2p1":
            if (finite < 0.0).any():
                raise DatasetSpecError(
                    "matrix.numeric.transform='log2p1' encountered negative values (< 0)"
                )
            with np.errstate(invalid="ignore"):
                mat_df = pd.DataFrame(np.log2(vals + 1.0), index=mat_df.index, columns=mat_df.columns, dtype="float64")
        else:
            raise DatasetSpecError(f"Unsupported matrix.numeric.transform: {num_transform!r}")

    probe_map_cfg = feat_cfg.get("probe_map")
    if probe_map_cfg is not None:
        pm_src_entry = declared_sources[probe_map_cfg["source"]]
        pm_base = _resolve_source_base(pm_src_entry, ddir, in_dir)
        probe_to_target = _load_probe_map(
            pm_base,
            pm_src_entry,
            probe_map_cfg,
            max_raw_bytes=max_raw_bytes,
            max_decompressed_bytes=max_decompressed_bytes,
        )
        raw_series, mat_df = _apply_probe_map(
            raw_series,
            mat_df,
            probe_map_cfg,
            probe_to_target,
            manifest["dataset_id"],
            exclusions,
        )

    if map_to_registry:
        strip_ws = bool(feat_cfg.get("strip_whitespace", True))
        if strip_ws:
            mapping, _ = sdk.map_features(raw_series.tolist(), taxon=manifest["taxon"], repo_root=root, keep_unmapped=True)
        else:
            clean_ids: list[str] = []
            unstripped_map: dict[str, str] = {}
            for raw_id in raw_series.tolist():
                if not raw_id.strip():
                    raise DatasetSpecError(
                        "Whitespace-only feature ID cannot be mapped when feature_id.strip_whitespace is false"
                    )
                if raw_id != raw_id.strip():
                    unstripped_map[raw_id] = (
                        raw_id if raw_id.startswith("UNRESOLVED:") else f"UNRESOLVED:{raw_id}"
                    )
                else:
                    clean_ids.append(raw_id)
            mapping, _ = sdk.map_features(clean_ids, taxon=manifest["taxon"], repo_root=root, keep_unmapped=True)
            mapping.update(unstripped_map)
        mapped_series = raw_series.map(mapping)
        if mapped_series.isna().any():
            raise DatasetSpecError("Internal error: feature mapping produced missing IDs")
    else:
        mapped_series = raw_series

    # Resolve duplicate/shared features deterministically, logging any drops to exclusions.
    if mapped_series.duplicated().any():
        if dup_feat_policy == "error":
            dups = sorted(set(mapped_series[mapped_series.duplicated()]))
            raise DatasetSpecError(f"Duplicate feature_id(s) after mapping: {dups[:10]}")
        elif dup_feat_policy == "drop_shared":
            shared_mask = mapped_series.duplicated(keep=False)
            for idx in mapped_series[shared_mask].index:
                exclusions.append(
                    {
                        "dataset_id": manifest["dataset_id"],
                        "kind": "feature",
                        "id": str(mapped_series.loc[idx]),
                        "reason": "shared_feature_id",
                        "detail": f"raw={raw_series.loc[idx]}",
                    }
                )
            keep_mask = ~shared_mask
            mat_df = mat_df.loc[keep_mask].copy()
            mapped_series = mapped_series.loc[keep_mask]
        elif dup_feat_policy == "keep_first":
            dup_mask = mapped_series.duplicated(keep="first")
            for idx in mapped_series[dup_mask].index:
                exclusions.append(
                    {
                        "dataset_id": manifest["dataset_id"],
                        "kind": "feature",
                        "id": str(mapped_series.loc[idx]),
                        "reason": "duplicate_feature_keep_first",
                        "detail": f"raw={raw_series.loc[idx]}",
                    }
                )
            keep_mask = ~dup_mask
            mat_df = mat_df.loc[keep_mask].copy()
            mapped_series = mapped_series.loc[keep_mask]
        elif dup_feat_policy == "sum":
            mat_df["_fid"] = mapped_series.values
            mat_df = mat_df.groupby("_fid", sort=False).sum(min_count=1)
            mapped_series = pd.Series(mat_df.index, index=mat_df.index)
        elif dup_feat_policy == "mean":
            mat_df["_fid"] = mapped_series.values
            mat_df = mat_df.groupby("_fid", sort=False).mean()
            mapped_series = pd.Series(mat_df.index, index=mat_df.index)
        else:
            raise DatasetSpecError(f"Unsupported duplicate_feature_policy: {dup_feat_policy!r}")

    if mat_df.empty:
        raise DatasetSpecError("No features remained after duplicate_feature_policy handling")

    if dup_feat_policy not in ("sum", "mean"):
        mat_df.index = pd.Index(list(mapped_series), name="feature_id")
    else:
        mat_df.index.name = "feature_id"

    # Reorder matrix columns to match samples_df['sample_id'] exactly.
    mat_df = mat_df[sample_ids].astype("float64")
    return samples_df.reset_index(drop=True), mat_df, exclusions


def execute_dataset_spec(
    dataset_dir: str | Path,
    input_dir: str | Path | None,
    manifest: dict[str, Any],
    repo_root: Path | None = None,
    *,
    max_raw_bytes: int | None = None,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    timeout_seconds: float | None = None,
    max_memory_gb: float | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, list[dict[str, str]]]:
    """Deterministically execute `dataset_spec.yaml` in a resource-bounded child process."""
    if os.environ.get("_A4B_INSIDE_SPEC_RUNNER") == "1":
        return _execute_dataset_spec_in_process(
            dataset_dir,
            input_dir,
            manifest,
            repo_root=repo_root,
            max_raw_bytes=max_raw_bytes,
            max_decompressed_bytes=max_decompressed_bytes,
        )

    from a4b import checker
    from a4b.registry import Registry

    ddir = Path(dataset_dir)
    in_dir = Path(input_dir) if input_dir is not None else (ddir / "fixtures")
    root = find_repo_root(repo_root) if repo_root is not None else find_repo_root(None)
    limits = checker.load_spec_limits(root, timeout_seconds=timeout_seconds, max_memory_gb=max_memory_gb)

    if ddir.is_symlink():
        raise DatasetSpecError(f"Refusing dataset_dir that is a symlink: {ddir}")
    spec, spec_errors = load_dataset_spec(ddir, manifest, root)
    if spec_errors:
        raise DatasetSpecError("; ".join(spec_errors))

    feat_cfg = (spec.get("matrix") or {}).get("feature_id") or {}
    if feat_cfg.get("map_to_registry", True):
        Registry.load(root)

    return checker._execute_dataset_spec_supervised(
        ddir,
        in_dir,
        manifest,
        repo_root=root,
        max_raw_bytes=max_raw_bytes,
        max_decompressed_bytes=max_decompressed_bytes,
        limits=limits,
    )


def write_dataset_exclusions_csv(
    out_dir: str | Path,
    dataset_id: str,
    exclusions: list[dict[str, str]],
    *,
    max_rows: int = MAX_EXCLUSIONS_ROWS,
    max_bytes: int = MAX_EXCLUSIONS_BYTES,
) -> Path:
    """Atomically write `exclusions.csv` in `out_dir`, refusing symlinks and neutralizing formula prefixes."""
    if len(exclusions) > max_rows:
        raise DatasetSpecError(f"exclusions has {len(exclusions)} rows, exceeding cap {max_rows}")
    out_path = Path(out_dir)
    if out_path.is_symlink():
        raise DatasetSpecError(f"Refusing output directory that is a symlink: {out_path}")
    out_path.mkdir(parents=True, exist_ok=True)
    target = out_path / EXCLUSIONS_FILENAME
    try:
        st = target.lstat()
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise DatasetSpecError(f"Refusing {EXCLUSIONS_FILENAME} that is a symlink: {target}")
        if not stat.S_ISREG(st.st_mode):
            raise DatasetSpecError(f"Refusing {EXCLUSIONS_FILENAME} that is not a regular file: {target}")

    safe_dataset_id = sanitize_csv_cell(dataset_id)
    fd, tmp_name = tempfile.mkstemp(dir=out_path, prefix=f".{EXCLUSIONS_FILENAME}.")
    total_bytes = 0
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=list(EXCLUSIONS_COLUMNS), lineterminator="\n")

            def _flush() -> None:
                nonlocal total_bytes
                chunk = buf.getvalue()
                buf.seek(0)
                buf.truncate(0)
                total_bytes += len(chunk.encode("utf-8"))
                if total_bytes > max_bytes:
                    raise DatasetSpecError(f"{EXCLUSIONS_FILENAME} exceeds byte cap {max_bytes}")
                fh.write(chunk)

            writer.writeheader()
            _flush()
            for item in exclusions:
                writer.writerow(
                    {
                        "dataset_id": safe_dataset_id,
                        "kind": sanitize_csv_cell(str(item.get("kind", ""))),
                        "id": sanitize_csv_cell(str(item.get("id", ""))),
                        "reason": sanitize_csv_cell(str(item.get("reason", ""))),
                        "detail": sanitize_csv_cell(str(item.get("detail", ""))),
                    }
                )
                _flush()
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target


def _dataset_source_fingerprint(manifest_doc: dict[str, Any], spec_doc: dict[str, Any]) -> tuple[str, ...] | None:
    """Canonical SHA-256 fingerprint of a dataset's data sources for duplicate-credit prevention."""
    sources = manifest_doc.get("sources")
    if not isinstance(sources, list) or not sources:
        return None
    non_sample_shas = sorted(
        str(s.get("sha256")).lower()
        for s in sources
        if isinstance(s, dict)
        and s.get("kind") != "contributor_sample_sheet"
        and isinstance(s.get("sha256"), str)
        and s.get("sha256")
    )
    if non_sample_shas:
        return tuple(non_sample_shas)
    matrix_src = (spec_doc.get("matrix") or {}).get("source")
    all_shas = sorted(
        str(s.get("sha256")).lower()
        for s in sources
        if isinstance(s, dict) and isinstance(s.get("sha256"), str) and s.get("sha256")
    )
    if matrix_src:
        for s in sources:
            if isinstance(s, dict) and s.get("local_name") == matrix_src and isinstance(s.get("sha256"), str):
                return (str(s["sha256"]).lower(), *all_shas)
    return tuple(all_shas) if all_shas else None


def count_dataset_specs_by_login(
    papers_root: Path,
    dirs: set[Path],
    *,
    datasets_root: Path | None = None,
    repo_root: Path | None = None,
    excluded_contributors: frozenset[str] | None = None,
    require_executed: bool = False,
) -> dict[str, tuple[str, int]]:
    """Count verified passing declarative `datasets/<id>/` (`dataset_spec.yaml`) entries per casefolded login.

    When `datasets_root` is omitted, derives `<papers_root>/../datasets`. `dirs` is accepted for
    compatibility with `site.review_and_rerun_tallies`. Credits strict `attributed_to` or
    `provenance.contributor` only (never git commit author fallback), deduplicating identical
    source SHA-256 pins, excluding maintainers in `LEADERBOARD_EXCLUDED_CONTRIBUTORS`, any folder
    containing `parse.py`, symlinks, and any dataset failing strict static/execution verification.
    """
    from a4b import checker

    _ = dirs
    root = (
        Path(papers_root).resolve().parent / "datasets"
        if datasets_root is None
        else Path(datasets_root)
    )
    if root.is_symlink():
        raise ValueError(f"Refusing datasets_root that is a symlink: {root}")
    if not root.is_dir():
        return {}

    excl_src = LEADERBOARD_EXCLUDED_CONTRIBUTORS if excluded_contributors is None else excluded_contributors
    excl_cf = frozenset(h.casefold() for h in excl_src)
    resolved_repo = Path(repo_root).resolve() if repo_root is not None else None
    counts: dict[str, tuple[str, int]] = {}
    seen_source_fingerprints: set[tuple[str, ...]] = set()

    for ddir in sorted(root.iterdir()):
        if ddir.is_symlink() or not ddir.is_dir():
            continue
        manifest_path = ddir / "manifest.yaml"
        spec_path = ddir / DATASET_SPEC_FILENAME
        parse_path = ddir / "parse.py"
        if parse_path.exists() or parse_path.is_symlink():
            continue
        if (
            manifest_path.is_symlink()
            or not manifest_path.is_file()
            or spec_path.is_symlink()
            or not spec_path.is_file()
        ):
            continue
        try:
            manifest_doc = _strict_yaml_load(
                read_regular_file(manifest_path, max_bytes=MAX_SPEC_YAML_BYTES).decode("utf-8")
            )
            spec_doc = _strict_yaml_load(
                read_regular_file(spec_path, max_bytes=MAX_SPEC_YAML_BYTES).decode("utf-8")
            )
        except Exception:
            continue
        if not isinstance(manifest_doc, dict) or not isinstance(spec_doc, dict):
            continue
        if manifest_doc.get("dataset_spec") != DATASET_SPEC_FILENAME:
            continue
        if "parser" in manifest_doc or "route_c" in manifest_doc:
            continue

        raw_login: Any = manifest_doc.get("attributed_to")
        if not isinstance(raw_login, str) or not raw_login.strip():
            m_prov = manifest_doc.get("provenance")
            raw_login = m_prov.get("contributor") if isinstance(m_prov, dict) else None
        if not isinstance(raw_login, str) or not raw_login.strip():
            raw_login = spec_doc.get("attributed_to")
        if not isinstance(raw_login, str) or not raw_login.strip():
            s_prov = spec_doc.get("provenance")
            raw_login = s_prov.get("contributor") if isinstance(s_prov, dict) else None

        try:
            login = _normalise_contributor_name(raw_login, str(ddir), field="attributed_to")
        except ValueError:
            continue
        if login is None or login.casefold() in excl_cf:
            continue

        static_res, _ = checker.check_dataset_dir(ddir, repo_root=resolved_repo, static_only=True)
        if not static_res.passed:
            continue

        sources = manifest_doc.get("sources") or []
        fixtures_dir = ddir / "fixtures"
        all_local_present = all(
            (ddir / s["local_name"]).is_file()
            if s.get("kind") == "contributor_sample_sheet"
            else (fixtures_dir / s["local_name"]).is_file()
            for s in sources
            if isinstance(s, dict) and isinstance(s.get("local_name"), str)
        )
        if require_executed or fixtures_dir.exists() or all_local_present:
            full_res, _ = checker.check_dataset_dir(ddir, repo_root=resolved_repo, static_only=False)
            if not full_res.passed:
                continue

        fingerprint = _dataset_source_fingerprint(manifest_doc, spec_doc)
        if fingerprint is not None:
            if fingerprint in seen_source_fingerprints:
                continue
            seen_source_fingerprints.add(fingerprint)

        name, n = counts.get(login.casefold(), (login, 0))
        counts[login.casefold()] = (name, n + 1)

    return counts
