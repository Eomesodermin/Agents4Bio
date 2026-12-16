"""Format 0.4 paper triage validation, deterministic work-unit cutting, and per-unit verification (KAN-150)."""

from __future__ import annotations

from collections import deque
import copy
import datetime
from functools import lru_cache
import hashlib
from importlib import resources
import json
import math
import os
from pathlib import Path
import re
import shlex
import tempfile
from typing import Any

from jsonschema import Draft202012Validator, validators
import yaml

from a4b._common import assert_no_symlink_components, import_datasets_module, read_regular_file
from a4b.charset import is_forbidden_char
from a4b.completeness import parse_claim_fig_table_refs, parse_claim_supp_figure_refs
from a4b.data_tables import check_data_entry
from a4b.grounding import normalize_text
from a4b.paper_text import PaperTextError, default_cache_dir, fetch_open_access_bundle, fetch_open_access_record
from a4b.registry import find_repo_root
from a4b.relay import (
    BLOCKER_HEADINGS,
    BLOCKER_HEADING_TEXT,
    BLOCKER_TO_DESK_REASON,
    BLOCKER_TO_RELAY_OUTCOME,
    UNIT_KIND_TO_RELAY_STAGE,
)
from a4b.schema_v02 import check_uniform_schema_version, entry_marks, validate as validate_v04_doc, validate_entry_docs
from a4b.yaml_bounds import MAX_INT_TEXT, AliasUsed, BoundedSafeLoader, IntTooLong, YamlTooDeep

SCHEMA_VERSION = "0.4"
CUTTING_RULE_VERSION = "0.4.0"
MAX_FIGURES_PER_SLICE = 3
MAX_SUPP_FIGURES_PER_SLICE = 4
MAX_TRIAGE_YAML_BYTES = 262_144
MAX_WORK_UNITS_YAML_BYTES = 524_288
MAX_TEXT_FILE_BYTES = 5_000_000

MAX_FIGURES = 100
MAX_MAIN_TABLES = 100
MAX_SUPP_TABLES = 200
MAX_ACCESSIONS = 100
MAX_UNITS = 300
MAX_MAIN_FINDINGS = 30
MAX_SIZE_MB = 10_000_000.0
BATCH_JOB_SIZE_MB = 50.0

PAPER_ID_RE = re.compile(r"^(PMC[0-9]{1,12}|PMID[0-9]{1,12}|DOI_[A-Za-z0-9_]{1,120})$")
ACCESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DATA_TABLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
UNIT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,79}$")
HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{16,64}$")
ISO8601_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")

_ROMAN_VALUES = {
    "I": 1, "II": 2, "III": 3, "IV": 4, "V": 5,
    "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10,
    "XI": 11, "XII": 12, "XIII": 13, "XIV": 14, "XV": 15,
    "XVI": 16, "XVII": 17, "XVIII": 18, "XIX": 19, "XX": 20,
}
_SUPP_HINT_RE = re.compile(
    r"(?i)(?:^(?:figs?\.?|figures?)?\s*s\s*\d+|"
    r"^(?:supp(?:lementary|lemental)?|supporting|extended\s+data|ed|appendix|additional\s+file|ev|expanded\s+view|online)\b|"
    r"^supp-\d+|"
    r"(?:-|—|\s)(?:figure|fig\.?)\s+supplement\b|"
    r"^\d+-supp\b)"
)
_SUPP_S_NUM_RE = re.compile(r"(?i)^(?:(?:figs?\.?|figures?|supplementary\s+(?:fig(?:ure)?s?)|si\s+appendix,?\s*figs?\.?)\s*)?s\s*(\d+)(.*)$")
_EXTENDED_DATA_NUM_RE = re.compile(r"(?i)^(?:extended\s+data|ed)\s*(?:fig(?:ure)?s?\.?\s*)?(\d+)(.*)$")
_SUPP_WORD_NUM_RE = re.compile(
    r"(?i)^(?:supp(?:lementary|lemental)?|supporting|appendix|additional\s+file|ev|expanded\s+view|supp-)\s*(?:fig(?:ure)?s?\.?\s*)?(\d+)(.*)$"
)
_ELIFE_SUPP_RE = re.compile(r"(?i)^(?:fig(?:ure)?\.?\s*)?(\d+)\s*(?:-|—)\s*(?:(?:fig(?:ure)?\.?\s*)?supplement\s*(\d*)|supp)(.*)$")
_MAIN_NUM_RE = re.compile(r"(?i)^(?:(?:fig(?:ure)?s?\.?|tables?\.?)\s*)?(\d+)(.*)$")
_MAIN_ROMAN_RE = re.compile(r"^(?:(?:fig(?:ure)?s?\.?|tables?\.?)\s*)?(XX|X(?:IX|IV|V?I{0,3})|IX|IV|V?I{1,3}|V)(?:\b|$)", re.IGNORECASE)
_PANEL_EXTRACT_RE = re.compile(
    r"(?i)(?:figures?|figs?\.?)\s*(?:s\s*)?\d+\s*([A-Za-z](?:\s*[-–—,&]\s*[A-Za-z])*(?:\s*,\s*[A-Za-z])*)"
)
_ROUTE_C_PROVIDERS = frozenset({"recount3", "archs4", "geo_rnaseq_counts", "cellxgene_census"})
_VALID_AUX_DISPOSITIONS = frozenset({
    "raw_only",
    "raw_only_unreanalyzable",
    "no_data",
    "reanalysis_not_requested",
    "source_data_for_figure",
    "metadata_without_matrix",
    "non_quantitative_supplement",
})
_UNIT_DEPENDENCY_DONE_STATUSES = frozenset({"done", "not_applicable"})


def _is_dependency_satisfied(dep_unit: dict[str, Any]) -> bool:
    """Return True when a prerequisite unit satisfies downstream execution/done invariants."""
    if dep_unit["status"] in _UNIT_DEPENDENCY_DONE_STATUSES:
        return True
    return dep_unit["kind"] == "auxiliary_data" and dep_unit["status"] == "blocked"


class TriageError(ValueError):
    """Base error for triage loading, cutting, and unit checks."""


class TriageValidationError(TriageError):
    """Raised when triage.yaml fails schema or adversarial validation."""


class WorkUnitsValidationError(TriageError):
    """Raised when units.yaml fails schema, DAG, or triage cross-validation."""


class DuplicateOrInvalidKeyError(yaml.YAMLError):
    """Raised on duplicate or non-string YAML mapping keys."""


class StrictBoundedSafeLoader(BoundedSafeLoader):
    """BoundedSafeLoader rejecting duplicate keys and non-string mapping keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[str, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None, None, f"expected a mapping node, but found {node.id}", node.start_mark
            )
        self.flatten_mapping(node)
        mapping: dict[str, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise DuplicateOrInvalidKeyError(
                    f"YAML mapping keys must be strings, got {type(key).__name__} ({key!r})"
                )
            if key in mapping:
                raise DuplicateOrInvalidKeyError(f"duplicate YAML key {key!r}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _is_finite_json_number(_checker: Any, instance: Any) -> bool:
    if isinstance(instance, bool) or not isinstance(instance, (int, float)):
        return False
    return not isinstance(instance, float) or math.isfinite(instance)


_VALIDATOR_CLS = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("number", _is_finite_json_number),
)


def _norm_id(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).casefold()


def _slug(value: str, max_len: int = 16) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")
    if not cleaned:
        return "item"
    return cleaned[:max_len].strip("_") or "item"


def _short_hash(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:6]


def _canonical_json_sha256(obj: Any, length: int = 16) -> str:
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:length]


def _check_printable_line(value: Any, path: str, *, max_len: int = 200) -> str | None:
    if not isinstance(value, str):
        return f"{path}: expected string, got {type(value).__name__}"
    if not value or value != value.strip():
        return f"{path}: must be a non-empty string without leading or trailing whitespace"
    if "\n" in value or "\r" in value:
        return f"{path}: must be a single line"
    if len(value) > max_len:
        return f"{path}: length {len(value)} exceeds {max_len}"
    for ch in value:
        if is_forbidden_char(ch):
            return f"{path}: contains disallowed control or format character U+{ord(ch):04X}"
    return None


def _tree_sanity_errors(node: Any, path: str = "$") -> list[str]:
    errors: list[str] = []
    stack: list[tuple[Any, str]] = [(node, path)]
    while stack:
        val, cur = stack.pop()
        if isinstance(val, dict):
            for k, v in val.items():
                if not isinstance(k, str):
                    errors.append(f"{cur}: non-string key {k!r} ({type(k).__name__}) is forbidden")
                    continue
                for ch in k:
                    if is_forbidden_char(ch):
                        errors.append(f"{cur}: key {k!r} contains disallowed character U+{ord(ch):04X}")
                        break
                stack.append((v, f"{cur}.{k}"))
        elif isinstance(val, list):
            for idx, item in enumerate(val):
                stack.append((item, f"{cur}[{idx}]"))
        elif isinstance(val, float) and not math.isfinite(val):
            errors.append(f"{cur}: non-finite number {val!r} is forbidden")
        elif isinstance(val, str):
            for ch in val:
                if is_forbidden_char(ch):
                    errors.append(f"{cur}: contains disallowed character U+{ord(ch):04X}")
                    break
    return errors


def _validate_size_mb(val: Any, path: str) -> str | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return f"{path}: size_mb must be a finite number or null, got {type(val).__name__}"
    fval = float(val)
    if not math.isfinite(fval):
        return f"{path}: size_mb must be finite, got {val!r}"
    if fval < 0 or fval > MAX_SIZE_MB:
        return f"{path}: size_mb {fval} out of range [0, {MAX_SIZE_MB}]"
    return None


def _validate_safe_accession_id(acc: Any, path: str) -> str | None:
    if not isinstance(acc, str):
        return f"{path}: accession_id must be a string"
    if "\n" in acc or "\r" in acc or acc != acc.strip():
        return f"{path}: accession_id {acc!r} must be a trimmed single-line identifier"
    if ".." in acc or "/" in acc or "\\" in acc or any(ch.isspace() for ch in acc):
        return f"{path}: accession_id {acc!r} contains forbidden path or whitespace characters"
    if not ACCESSION_ID_RE.fullmatch(acc):
        return f"{path}: accession_id {acc!r} does not match {ACCESSION_ID_RE.pattern}"
    return None


def _validate_safe_paper_id(pid: Any, path: str = "$.paper_id") -> str | None:
    if not isinstance(pid, str):
        return f"{path}: paper_id must be a string"
    if "\n" in pid or "\r" in pid or pid != pid.strip():
        return f"{path}: paper_id {pid!r} must be a trimmed single-line identifier"
    if not PAPER_ID_RE.fullmatch(pid):
        return f"{path}: paper_id {pid!r} does not match {PAPER_ID_RE.pattern}"
    return None


def _is_valid_utc_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or value != value.strip():
        return False
    if not ISO8601_UTC_RE.fullmatch(value):
        return False
    normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return dt.utcoffset() == datetime.timedelta(0)


def _done_verification_errors(unit: dict[str, Any], *, context: str) -> list[str]:
    if unit.get("status") != "done":
        return []
    uid = unit.get("unit_id", "<unknown>")
    errors: list[str] = []
    lcd = unit.get("last_check_digest")
    if not isinstance(lcd, str) or not HEX_DIGEST_RE.fullmatch(lcd):
        errors.append(
            f"{context}: unit {uid!r} has status 'done' without a verified last_check_digest; "
            "run `a4b check-unit --update-status`"
        )
    if not _is_valid_utc_timestamp(unit.get("last_checked_at")):
        errors.append(
            f"{context}: unit {uid!r} has status 'done' without a valid ISO-8601 UTC last_checked_at; "
            "run `a4b check-unit --update-status`"
        )
    return errors


@lru_cache(maxsize=16)
def _load_schema_cached(filename: str, repo_root_str: str | None) -> dict[str, Any]:
    if repo_root_str is not None:
        candidate = Path(repo_root_str) / "schema" / "v0.4" / filename
        if candidate.is_file():
            schema = json.loads(candidate.read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
            return schema
    try:
        root = find_repo_root(Path(__file__).resolve())
        candidate = root / "schema" / "v0.4" / filename
        if candidate.is_file():
            schema = json.loads(candidate.read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
            return schema
    except FileNotFoundError:
        pass
    pkg_schema = resources.files("a4b").joinpath(filename)
    schema = json.loads(pkg_schema.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return schema


def _schema_validator(filename: str, repo_root: Path | None = None) -> Draft202012Validator:
    root_str = str(Path(repo_root).resolve()) if repo_root is not None else None
    schema = _load_schema_cached(filename, root_str)
    return _VALIDATOR_CLS(schema)


def load_yaml_strict(path: str | Path, *, max_bytes: int, label: str | None = None) -> Any:
    """Safely load a regular UTF-8 YAML file rejecting symlinks, FIFOs, aliases, deep nesting, and duplicate/non-string keys."""
    p = Path(path)
    disp = label or p.name
    raw = read_regular_file(p, max_bytes=max_bytes, label=disp)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TriageError(f"{disp}: invalid UTF-8 at byte {exc.start}: {exc.reason}") from exc
    for idx, ch in enumerate(text):
        if is_forbidden_char(ch):
            raise TriageError(f"{disp}: disallowed character U+{ord(ch):04X} at offset {idx}")
    try:
        doc = yaml.load(text, Loader=StrictBoundedSafeLoader)
    except AliasUsed as exc:
        raise TriageError(f"{disp}: YAML aliases are forbidden") from exc
    except (RecursionError, YamlTooDeep) as exc:
        raise TriageError(f"{disp}: YAML nesting depth exceeded") from exc
    except IntTooLong as exc:
        raise TriageError(f"{disp}: integer literal exceeds {MAX_INT_TEXT} characters") from exc
    except (DuplicateOrInvalidKeyError, yaml.YAMLError, ValueError) as exc:
        raise TriageError(f"{disp}: invalid YAML: {exc}") from exc
    return doc


class _NoAliasSafeDumper(yaml.SafeDumper):
    """YAML SafeDumper that never emits anchors or aliases."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


def _atomic_write_yaml(path: Path, doc: Any) -> None:
    if path.is_symlink():
        raise TriageError(f"Refusing to write to symlink: {path}")
    assert_no_symlink_components(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = yaml.dump(doc, Dumper=_NoAliasSafeDumper, sort_keys=False, allow_unicode=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
        os.chmod(tmp_name, 0o644)
        if path.is_symlink():
            raise TriageError(f"Refusing to replace symlink: {path}")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _schema_error_messages(validator: Draft202012Validator, doc: Any, label: str) -> list[str]:
    errs: list[str] = []
    for err in sorted(validator.iter_errors(doc), key=lambda e: (list(map(str, e.absolute_path)), e.message)):
        path = "$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in err.absolute_path)
        errs.append(f"{label}: {path}: {err.message}")
        if len(errs) >= 50:
            break
    return errs


def _shared_ref_id(item: Any) -> str | None:
    if isinstance(item, str):
        return item
    if isinstance(item, dict) and isinstance(item.get("id"), str):
        return item["id"]
    return None


def validate_triage(doc: Any, repo_root: Path | None = None) -> list[str]:
    """Validate a parsed triage.yaml document against schema/v0.4/triage.schema.json and adversarial rules."""
    if not isinstance(doc, dict):
        return [f"triage.yaml: must be a YAML mapping, got {type(doc).__name__}"]
    errors = _tree_sanity_errors(doc, "$")
    if errors:
        return errors

    ver = doc.get("schema_version")
    if not isinstance(ver, str) or ver != SCHEMA_VERSION:
        errors.append(f"$.schema_version: expected string {SCHEMA_VERSION!r}, got {ver!r}")

    pid_err = _validate_safe_paper_id(doc.get("paper_id"), "$.paper_id")
    if pid_err:
        errors.append(pid_err)

    validator = _schema_validator("triage.schema.json", repo_root=repo_root)
    errors.extend(_schema_error_messages(validator, doc, "triage.yaml"))
    if errors:
        return errors

    if doc.get("licence_label") is not None:
        err = _check_printable_line(doc["licence_label"], "$.licence_label", max_len=200)
        if err:
            errors.append(err)

    # Figures: case/whitespace-normalized uniqueness & panel uniqueness
    known_targets: set[str] = set()
    seen_figs: dict[str, str] = {}
    for idx, fig in enumerate(doc.get("figures", [])):
        fid = fig["figure_id"]
        err = _check_printable_line(fid, f"$.figures[{idx}].figure_id", max_len=200)
        if err:
            errors.append(err)
            continue
        nf = _norm_id(fid)
        if nf in seen_figs:
            errors.append(f"$.figures[{idx}].figure_id: duplicate figure_id {fid!r} (collides with {seen_figs[nf]!r})")
        else:
            seen_figs[nf] = fid
            known_targets.add(nf)
        seen_panels: dict[str, str] = {}
        for p_idx, panel in enumerate(fig.get("panels", [])):
            perr = _check_printable_line(panel, f"$.figures[{idx}].panels[{p_idx}]", max_len=64)
            if perr:
                errors.append(perr)
                continue
            np = _norm_id(panel)
            if np in seen_panels:
                errors.append(
                    f"$.figures[{idx}].panels[{p_idx}]: duplicate panel {panel!r} (collides with {seen_panels[np]!r})"
                )
            else:
                seen_panels[np] = panel

    seen_tables: dict[str, str] = {}
    for idx, tbl in enumerate(doc.get("main_tables") or []):
        tid = tbl["table_id"]
        err = _check_printable_line(tid, f"$.main_tables[{idx}].table_id", max_len=200)
        if err:
            errors.append(err)
            continue
        nt = _norm_id(tid)
        if nt in seen_tables:
            errors.append(f"$.main_tables[{idx}].table_id: duplicate table_id {tid!r} (collides with {seen_tables[nt]!r})")
        else:
            seen_tables[nt] = tid
            known_targets.add(nt)
        serr = _validate_size_mb(tbl.get("size_mb"), f"$.main_tables[{idx}].size_mb")
        if serr:
            errors.append(serr)

    seen_accs: dict[str, str] = {}
    for idx, acc in enumerate(doc.get("accessions", [])):
        aid = acc["accession_id"]
        aerr = _validate_safe_accession_id(aid, f"$.accessions[{idx}].accession_id")
        if aerr:
            errors.append(aerr)
            continue
        na = _norm_id(aid)
        if na in seen_accs:
            errors.append(
                f"$.accessions[{idx}].accession_id: duplicate accession_id {aid!r} (collides with {seen_accs[na]!r})"
            )
        else:
            seen_accs[na] = aid
            known_targets.add(na)
        serr = _validate_size_mb(acc.get("size_mb"), f"$.accessions[{idx}].size_mb")
        if serr:
            errors.append(serr)

    for idx, tbl in enumerate(doc.get("supplementary_tables", [])):
        tid = tbl["table_id"]
        err = _check_printable_line(tid, f"$.supplementary_tables[{idx}].table_id", max_len=200)
        if err:
            errors.append(err)
            continue
        nt = _norm_id(tid)
        if nt in seen_tables:
            errors.append(
                f"$.supplementary_tables[{idx}].table_id: duplicate table_id {tid!r} (collides with {seen_tables[nt]!r})"
            )
        else:
            seen_tables[nt] = tid
            known_targets.add(nt)
        if tbl.get("contents_kind") in ("author_results", "summary_statistics") and not DATA_TABLE_ID_RE.fullmatch(tid):
            errors.append(
                f"$.supplementary_tables[{idx}].table_id: {tid!r} must match {DATA_TABLE_ID_RE.pattern} "
                f"for contents_kind {tbl.get('contents_kind')!r}"
            )
        serr = _validate_size_mb(tbl.get("size_mb"), f"$.supplementary_tables[{idx}].size_mb")
        if serr:
            errors.append(serr)
        if tbl.get("accession_id") is not None:
            aerr = _validate_safe_accession_id(tbl["accession_id"], f"$.supplementary_tables[{idx}].accession_id")
            if aerr:
                errors.append(aerr)
            elif _norm_id(tbl["accession_id"]) not in seen_accs:
                errors.append(
                    f"$.supplementary_tables[{idx}].accession_id: {tbl['accession_id']!r} not declared in accessions"
                )
        if tbl.get("target_figure") is not None:
            tf = tbl["target_figure"]
            terr = _check_printable_line(tf, f"$.supplementary_tables[{idx}].target_figure", max_len=200)
            if terr:
                errors.append(terr)
            elif _norm_id(tf) not in seen_figs:
                errors.append(
                    f"$.supplementary_tables[{idx}].target_figure: {tf!r} not declared in figures"
                )

    scm = doc.get("shared_contexts_and_models", {})
    for group in ("contexts", "models"):
        seen_refs: dict[str, str] = {}
        for idx, item in enumerate(scm.get(group, [])):
            ref_id = _shared_ref_id(item)
            rerr = _check_printable_line(ref_id, f"$.shared_contexts_and_models.{group}[{idx}]", max_len=200)
            if rerr:
                errors.append(rerr)
                continue
            assert ref_id is not None
            nr = _norm_id(ref_id)
            if nr in seen_refs:
                errors.append(
                    f"$.shared_contexts_and_models.{group}[{idx}]: duplicate id {ref_id!r} (collides with {seen_refs[nr]!r})"
                )
            else:
                seen_refs[nr] = ref_id

    seen_findings: dict[str, str] = {}
    for idx, item in enumerate(doc.get("main_findings", [])):
        text = item if isinstance(item, str) else item["finding"]
        ferr = _check_printable_line(text, f"$.main_findings[{idx}]", max_len=500)
        if ferr:
            errors.append(ferr)
            continue
        nf = _norm_id(text)
        if nf in seen_findings:
            errors.append(f"$.main_findings[{idx}]: duplicate finding {text!r}")
        else:
            seen_findings[nf] = text
        if isinstance(item, dict) and item.get("targets"):
            for t_idx, tgt in enumerate(item["targets"]):
                terr = _check_printable_line(tgt, f"$.main_findings[{idx}].targets[{t_idx}]", max_len=200)
                if terr:
                    errors.append(terr)
                elif _norm_id(tgt) not in known_targets:
                    errors.append(f"$.main_findings[{idx}].targets[{t_idx}]: unknown target {tgt!r}")

    return errors


def _classify_figure(fig: dict[str, Any]) -> str:
    explicit = fig.get("figure_kind")
    if explicit in ("main", "supplementary"):
        return explicit
    fid = fig["figure_id"].strip()
    if _SUPP_HINT_RE.search(fid):
        return "supplementary"
    return "main"


def _main_fig_sort_key(fig: dict[str, Any]) -> tuple[int, int, str, str]:
    fid = fig["figure_id"].strip()
    m = _MAIN_NUM_RE.match(fid)
    if m:
        return (0, int(m.group(1)), m.group(2).strip().casefold(), fid.casefold())
    mr = _MAIN_ROMAN_RE.match(fid)
    if mr and mr.group(1).upper() in _ROMAN_VALUES:
        return (0, _ROMAN_VALUES[mr.group(1).upper()], "", fid.casefold())
    return (1, 0, fid.casefold(), fid)


def _supp_fig_canonical_info(fig: dict[str, Any]) -> tuple[tuple[int, int, str, str], str]:
    fid = fig["figure_id"].strip()
    m = _SUPP_S_NUM_RE.match(fid)
    if m:
        num = int(m.group(1))
        rest = m.group(2).strip().casefold()
        return (0, num, rest, fid.casefold()), f"S{num}"
    m = _EXTENDED_DATA_NUM_RE.match(fid)
    if m:
        num = int(m.group(1))
        rest = m.group(2).strip().casefold()
        return (1, num, rest, fid.casefold()), f"supp-{num}"
    m = _SUPP_WORD_NUM_RE.match(fid)
    if m:
        num = int(m.group(1))
        rest = m.group(2).strip().casefold()
        return (2, num, rest, fid.casefold()), f"supp-{num}"
    m = _ELIFE_SUPP_RE.match(fid)
    if m:
        num = int(m.group(1))
        sub = m.group(2) or ""
        rest = (sub + m.group(3)).strip().casefold()
        return (3, num, rest, fid.casefold()), f"{num}-supp"
    parsed = parse_claim_supp_figure_refs(fid)
    if parsed:
        first_ref = sorted(parsed)[0]
        return (4, 0, first_ref.casefold(), fid.casefold()), first_ref
    return (5, 0, fid.casefold(), fid), fid


def _main_table_sort_key(tbl: dict[str, Any]) -> tuple[int, int, str, str]:
    tid = tbl["table_id"].strip()
    m = _MAIN_NUM_RE.match(tid)
    if m:
        return (0, int(m.group(1)), m.group(2).strip().casefold(), tid.casefold())
    mr = _MAIN_ROMAN_RE.match(tid)
    if mr and mr.group(1).upper() in _ROMAN_VALUES:
        return (0, _ROMAN_VALUES[mr.group(1).upper()], "", tid.casefold())
    return (1, 0, tid.casefold(), tid)


def _sort_panels(panels: list[str]) -> list[str]:
    return sorted(panels, key=lambda p: (0, int(p), "") if p.isdigit() else (1, 0, p.casefold()))


def _canonical_fig_key(fig: dict[str, Any]) -> str:
    kind = _classify_figure(fig)
    if kind == "main":
        sk = _main_fig_sort_key(fig)
        if sk[0] == 0:
            return f"main:{sk[1]}:{sk[2]}"
        return f"main:raw:{_norm_id(fig['figure_id'])}"
    sk_supp, canon_ref = _supp_fig_canonical_info(fig)
    return f"supp:{sk_supp[0]}:{canon_ref}:{sk_supp[2]}:{_norm_id(fig['figure_id'])}"


def _default_paper_rel(paper_id: str, paper_rel_path: str | Path | None) -> str:
    if paper_rel_path is not None:
        raw = Path(paper_rel_path).as_posix()
        return raw if raw else "."
    if paper_id.startswith("PMC"):
        return f"papers/{paper_id[:7]}/{paper_id}"
    return f"papers/{paper_id}"


def expected_done_check(kind: str, unit_id: str, inputs: dict[str, Any], paper_rel: str) -> str:
    """Compute the canonical done_check command string for a work unit."""
    q_rel = shlex.quote(paper_rel)
    if kind in ("claims_slice", "supp_claims_slice", "citations", "auxiliary_data"):
        return f"a4b check-unit {q_rel} --unit {unit_id}"
    if kind == "author_table":
        tid = inputs.get("table_id")
        if isinstance(tid, str) and tid:
            return f"a4b check-data {q_rel} --table-id {shlex.quote(tid)}"
        return f"a4b check-unit {q_rel} --unit {unit_id}"
    if kind == "dataset_reanalysis":
        acc = inputs.get("accession_id")
        if isinstance(acc, str) and acc:
            return f"a4b check-dataset datasets/{acc} --static-only"
        return f"a4b check-unit {q_rel} --unit {unit_id}"
    if kind == "paper_check":
        return f"a4b check-paper {q_rel} --verify-licence"
    raise TriageError(f"Unknown unit kind: {kind!r}")


def _extract_findings(triage_doc: dict[str, Any]) -> tuple[list[str], dict[str, list[str]]]:
    all_findings: list[str] = []
    by_target: dict[str, list[str]] = {}
    for item in triage_doc.get("main_findings", []):
        if isinstance(item, str):
            all_findings.append(item)
        else:
            ftext = item["finding"]
            all_findings.append(ftext)
            for tgt in item.get("targets") or []:
                by_target.setdefault(_norm_id(tgt), []).append(ftext)
    return all_findings, by_target


def _resolve_accession_route(acc: dict[str, Any]) -> tuple[str, str | None]:
    hint = acc.get("route_hint")
    provider = acc.get("provider")
    repo = (acc.get("repository") or "").strip().lower()
    if hint == "route_c" or (provider and provider.strip().lower() in _ROUTE_C_PROVIDERS) or repo in _ROUTE_C_PROVIDERS:
        return "route_c", (provider or acc.get("repository"))
    if hint == "dataset_spec":
        return "dataset_spec", provider
    return "route_b", provider


def _finalize_unit(
    *,
    unit_id: str,
    kind: str,
    inputs: dict[str, Any],
    depends_on_triage: list[str],
    depends_on_units: list[str],
    weight: str,
    status: str,
    paper_rel: str,
    blocker: str | None = None,
    blocker_detail: str | None = None,
    disposition: str | None = None,
) -> dict[str, Any]:
    inputs_copy = copy.deepcopy(inputs)
    deps_triage = sorted(set(depends_on_triage))
    digest = _canonical_json_sha256({"inputs": inputs_copy, "depends_on_triage": deps_triage}, length=16)
    unit: dict[str, Any] = {
        "unit_id": unit_id,
        "kind": kind,
        "inputs": inputs_copy,
        "inputs_digest": digest,
        "depends_on_triage": deps_triage,
        "depends_on_units": list(depends_on_units),
        "weight": weight,
        "status": status,
        "blocker": blocker,
        "blocker_detail": blocker_detail,
        "disposition": disposition,
        "done_check": expected_done_check(kind, unit_id, inputs_copy, paper_rel),
        "last_checked_at": None,
        "last_check_digest": None,
    }
    return unit


def cut_paper_units(
    triage_doc: dict[str, Any],
    paper_rel_path: str | Path | None = None,
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Deterministically cut a validated triage.yaml document into work units."""
    errors = validate_triage(triage_doc, repo_root=repo_root)
    if errors:
        raise TriageValidationError("Invalid triage.yaml:\n" + "\n".join(errors))

    paper_id = triage_doc["paper_id"]
    paper_kind = triage_doc["paper_kind"]
    access_status = triage_doc["access_status"]
    licence_label = triage_doc.get("licence_label")
    paper_rel = _default_paper_rel(paper_id, paper_rel_path)

    all_findings, findings_by_target = _extract_findings(triage_doc)
    scm = triage_doc["shared_contexts_and_models"]
    shared_contexts = sorted((_shared_ref_id(c) or "" for c in scm.get("contexts", [])), key=_norm_id)
    shared_models = sorted((_shared_ref_id(m) or "" for m in scm.get("models", [])), key=_norm_id)

    base_triage_deps = ["access_status", "shared_contexts_and_models", "main_findings"]
    if licence_label is not None:
        base_triage_deps.append("licence_label")

    if paper_kind == "review":
        uid = f"citations_{_slug(paper_id, 48)}"
        units = [
            _finalize_unit(
                unit_id=uid,
                kind="citations",
                inputs={
                    "paper_id": paper_id,
                    "access_status": access_status,
                    "main_findings_count": len(all_findings),
                },
                depends_on_triage=["access_status", "main_findings"] + (["licence_label"] if licence_label else []),
                depends_on_units=[],
                weight="text_only",
                status="open",
                paper_rel=paper_rel,
            )
        ]
        return {
            "schema_version": SCHEMA_VERSION,
            "paper_id": paper_id,
            "paper_kind": paper_kind,
            "cutting_rule_version": CUTTING_RULE_VERSION,
            "units": units,
        }

    # Separate & sort figures and tables deterministically.
    main_figs = sorted((f for f in triage_doc["figures"] if _classify_figure(f) == "main"), key=_main_fig_sort_key)
    supp_figs = sorted(
        (f for f in triage_doc["figures"] if _classify_figure(f) == "supplementary"),
        key=lambda f: _supp_fig_canonical_info(f)[0],
    )
    main_tables = sorted(triage_doc.get("main_tables") or [], key=_main_table_sort_key)
    supp_tables = sorted(triage_doc.get("supplementary_tables", []), key=lambda t: _norm_id(t["table_id"]))
    accessions = sorted(triage_doc.get("accessions", []), key=lambda a: _norm_id(a["accession_id"]))

    # Route accessions first so supplementary tables can attach to dataset_reanalysis units.
    data_units: list[dict[str, Any]] = []
    reanalysis_by_acc: dict[str, dict[str, Any]] = {}
    reanalysis_aux_tables: dict[str, list[str]] = {}
    fig_source_tables: dict[str, list[str]] = {}
    unattached_supp_tables: list[dict[str, Any]] = []

    for acc in accessions:
        aid = acc["accession_id"]
        dk = acc["deposit_kind"]
        cand = bool(acc["reanalysis_candidate"])
        size_mb = acc.get("size_mb")
        repo = acc.get("repository")
        assigned = sorted(set(findings_by_target.get(_norm_id(aid), [])))

        if dk == "author_results_table" and cand:
            uid = f"table_{_slug(aid, 16)}_{_short_hash('author_table_acc\0' + _norm_id(aid))}"
            weight = "batch_job" if size_mb is not None and float(size_mb) >= BATCH_JOB_SIZE_MB else "small_file"
            data_units.append(
                _finalize_unit(
                    unit_id=uid,
                    kind="author_table",
                    inputs={
                        "accession_id": aid,
                        "source_kind": "paper_named_repository",
                        "route": "data_yaml",
                        "deposit_kind": dk,
                        "repository": repo,
                        "size_mb": size_mb,
                        "assigned_findings": assigned,
                    },
                    depends_on_triage=["accessions", "shared_contexts_and_models"],
                    depends_on_units=[],
                    weight=weight,
                    status="open",
                    paper_rel=paper_rel,
                )
            )
        elif dk in ("processed_matrix", "single_cell_matrix") and cand:
            route, provider = _resolve_accession_route(acc)
            uid = f"reanalysis_{_slug(aid, 16)}_{_short_hash('dataset_reanalysis\0' + _norm_id(aid))}"
            is_batch = dk == "single_cell_matrix" or (size_mb is not None and float(size_mb) >= BATCH_JOB_SIZE_MB)
            weight = "batch_job" if is_batch else "small_file"
            reanalysis_aux_tables[uid] = []
            reanalysis_by_acc[_norm_id(aid)] = {
                "unit_id": uid,
                "inputs": {
                    "accession_id": aid,
                    "deposit_kind": dk,
                    "route": route,
                    "provider": provider,
                    "repository": repo,
                    "size_mb": size_mb,
                    "auxiliary_tables": reanalysis_aux_tables[uid],
                    "assigned_findings": assigned,
                },
                "weight": weight,
            }
        elif dk == "raw_only" and cand:
            uid = f"aux_{_slug(aid, 16)}_{_short_hash('auxiliary_data\0accession\0' + _norm_id(aid))}"
            data_units.append(
                _finalize_unit(
                    unit_id=uid,
                    kind="auxiliary_data",
                    inputs={
                        "accession_id": aid,
                        "deposit_kind": dk,
                        "repository": repo,
                        "size_mb": size_mb,
                        "reanalysis_candidate": cand,
                    },
                    depends_on_triage=["accessions"],
                    depends_on_units=[],
                    weight="text_only",
                    status="blocked",
                    blocker="no_route_for_data",
                    blocker_detail=f"accession {aid} has deposit_kind 'raw_only' with reanalysis_candidate=true",
                    disposition="raw_only_unreanalyzable",
                    paper_rel=paper_rel,
                )
            )
        else:
            uid = f"aux_{_slug(aid, 16)}_{_short_hash('auxiliary_data\0accession\0' + _norm_id(aid))}"
            if dk == "raw_only":
                disp = "raw_only"
            elif dk == "none":
                disp = "no_data"
            else:
                disp = "reanalysis_not_requested"
            data_units.append(
                _finalize_unit(
                    unit_id=uid,
                    kind="auxiliary_data",
                    inputs={
                        "accession_id": aid,
                        "deposit_kind": dk,
                        "repository": repo,
                        "size_mb": size_mb,
                        "reanalysis_candidate": cand,
                    },
                    depends_on_triage=["accessions"],
                    depends_on_units=[],
                    weight="text_only",
                    status="not_applicable",
                    disposition=disp,
                    paper_rel=paper_rel,
                )
            )

    # Route supplementary tables without silent drops.
    supplement_reanalysis_specs: list[dict[str, Any]] = []
    for tbl in supp_tables:
        tid = tbl["table_id"]
        ck = tbl["contents_kind"]
        size_mb = tbl.get("size_mb")
        assigned = sorted(set(findings_by_target.get(_norm_id(tid), [])))

        if ck in ("author_results", "summary_statistics"):
            uid = f"table_{_slug(tid, 16)}_{_short_hash('author_table\0' + _norm_id(tid))}"
            weight = "batch_job" if size_mb is not None and float(size_mb) >= BATCH_JOB_SIZE_MB else "small_file"
            data_units.append(
                _finalize_unit(
                    unit_id=uid,
                    kind="author_table",
                    inputs={
                        "table_id": tid,
                        "source_kind": "pmc_supplement",
                        "route": "data_yaml",
                        "contents_kind": ck,
                        "description": tbl["description"],
                        "size_mb": size_mb,
                        "assigned_findings": assigned,
                    },
                    depends_on_triage=["supplementary_tables", "shared_contexts_and_models"],
                    depends_on_units=[],
                    weight=weight,
                    status="open",
                    paper_rel=paper_rel,
                )
            )
        elif ck == "processed_matrix":
            acc_ref = tbl.get("accession_id")
            if acc_ref and _norm_id(acc_ref) in reanalysis_by_acc:
                target_uid = reanalysis_by_acc[_norm_id(acc_ref)]["unit_id"]
                reanalysis_aux_tables[target_uid].append(tid)
            else:
                uid = f"reanalysis_{_slug(tid, 16)}_{_short_hash('dataset_reanalysis_table\0' + _norm_id(tid))}"
                weight = "batch_job" if size_mb is not None and float(size_mb) >= BATCH_JOB_SIZE_MB else "small_file"
                reanalysis_aux_tables[uid] = []
                supplement_reanalysis_specs.append({
                    "unit_id": uid,
                    "inputs": {
                        "table_id": tid,
                        "contents_kind": ck,
                        "route": "route_b",
                        "adapter_kind": "dataset_spec",
                        "description": tbl["description"],
                        "size_mb": size_mb,
                        "auxiliary_tables": reanalysis_aux_tables[uid],
                        "assigned_findings": assigned,
                    },
                    "weight": weight,
                })
        elif ck == "figure_source_data":
            tgt_fig = tbl.get("target_figure")
            if tgt_fig:
                fig_source_tables.setdefault(_norm_id(tgt_fig), []).append(tid)
            else:
                unattached_supp_tables.append({**tbl, "_disposition": "source_data_for_figure"})
        elif ck == "sample_metadata":
            acc_ref = tbl.get("accession_id")
            if acc_ref and _norm_id(acc_ref) in reanalysis_by_acc:
                target_uid = reanalysis_by_acc[_norm_id(acc_ref)]["unit_id"]
                reanalysis_aux_tables[target_uid].append(tid)
            elif acc_ref is None and (reanalysis_by_acc or supplement_reanalysis_specs):
                for spec in [*reanalysis_by_acc.values(), *supplement_reanalysis_specs]:
                    reanalysis_aux_tables[spec["unit_id"]].append(tid)
            else:
                unattached_supp_tables.append({**tbl, "_disposition": "metadata_without_matrix"})
        else:
            unattached_supp_tables.append({**tbl, "_disposition": "non_quantitative_supplement"})

    for spec in [*reanalysis_by_acc.values(), *supplement_reanalysis_specs]:
        uid = spec["unit_id"]
        spec["inputs"]["auxiliary_tables"] = sorted(set(reanalysis_aux_tables[uid]), key=_norm_id)
        triage_deps = ["accessions", "shared_contexts_and_models"]
        if "table_id" in spec["inputs"] or spec["inputs"]["auxiliary_tables"]:
            triage_deps.append("supplementary_tables")
        data_units.append(
            _finalize_unit(
                unit_id=uid,
                kind="dataset_reanalysis",
                inputs=spec["inputs"],
                depends_on_triage=triage_deps,
                depends_on_units=[],
                weight=spec["weight"],
                status="open",
                paper_rel=paper_rel,
            )
        )

    for tbl in unattached_supp_tables:
        tid = tbl["table_id"]
        uid = f"aux_{_slug(tid, 16)}_{_short_hash('auxiliary_data\0table\0' + _norm_id(tid))}"
        data_units.append(
            _finalize_unit(
                unit_id=uid,
                kind="auxiliary_data",
                inputs={
                    "table_id": tid,
                    "contents_kind": tbl["contents_kind"],
                    "description": tbl["description"],
                    "size_mb": tbl.get("size_mb"),
                },
                depends_on_triage=["supplementary_tables"],
                depends_on_units=[],
                weight="text_only",
                status="not_applicable",
                disposition=tbl["_disposition"],
                paper_rel=paper_rel,
            )
        )

    # Cut main claims_slice units (fixed-size blocks of MAX_FIGURES_PER_SLICE = 3).
    claim_units: list[dict[str, Any]] = []
    if main_figs:
        for idx in range(0, len(main_figs), MAX_FIGURES_PER_SLICE):
            chunk = main_figs[idx : idx + MAX_FIGURES_PER_SLICE]
            canon_keys = [_canonical_fig_key(f) for f in chunk]
            h6 = _short_hash("claims_slice\0" + "\0".join(canon_keys))
            first_slug = _slug(chunk[0]["figure_id"], 12)
            last_slug = _slug(chunk[-1]["figure_id"], 12)
            uid = f"claims_{first_slug}_{h6}" if len(chunk) == 1 else f"claims_{first_slug}_{last_slug}_{h6}"
            chunk_tables = [t["table_id"] for t in main_tables] if idx == 0 else []
            aux_for_slice: list[str] = []
            assigned: list[str] = []
            panels_map: dict[str, list[str]] = {}
            for f in chunk:
                fid = f["figure_id"]
                panels_map[fid] = _sort_panels(list(f.get("panels", [])))
                aux_for_slice.extend(fig_source_tables.get(_norm_id(fid), []))
                assigned.extend(findings_by_target.get(_norm_id(fid), []))
            for tid in chunk_tables:
                assigned.extend(findings_by_target.get(_norm_id(tid), []))
            triage_deps = [*base_triage_deps, "figures"]
            if chunk_tables:
                triage_deps.append("main_tables")
            if aux_for_slice:
                triage_deps.append("supplementary_tables")
            claim_units.append(
                _finalize_unit(
                    unit_id=uid,
                    kind="claims_slice",
                    inputs={
                        "figures": [f["figure_id"] for f in chunk],
                        "panels": panels_map,
                        "main_tables": chunk_tables,
                        "auxiliary_tables": sorted(set(aux_for_slice), key=_norm_id),
                        "access_status": access_status,
                        "shared_contexts": shared_contexts,
                        "shared_models": shared_models,
                        "main_findings_count": len(all_findings),
                        "assigned_findings": sorted(set(assigned)),
                    },
                    depends_on_triage=triage_deps,
                    depends_on_units=[],
                    weight="text_only",
                    status="open",
                    paper_rel=paper_rel,
                )
            )
    elif main_tables:
        table_ids = [t["table_id"] for t in main_tables]
        h6 = _short_hash("claims_slice_tables\0" + "\0".join(_norm_id(t) for t in table_ids))
        uid = f"claims_tables_{h6}"
        assigned = [ftext for tid in table_ids for ftext in findings_by_target.get(_norm_id(tid), [])]
        claim_units.append(
            _finalize_unit(
                unit_id=uid,
                kind="claims_slice",
                inputs={
                    "figures": [],
                    "panels": {},
                    "main_tables": table_ids,
                    "auxiliary_tables": [],
                    "access_status": access_status,
                    "shared_contexts": shared_contexts,
                    "shared_models": shared_models,
                    "main_findings_count": len(all_findings),
                    "assigned_findings": sorted(set(assigned)),
                },
                depends_on_triage=[*base_triage_deps, "main_tables"],
                depends_on_units=[],
                weight="text_only",
                status="open",
                paper_rel=paper_rel,
            )
        )
    elif not supp_figs:
        uid = f"claims_text_{_short_hash(f'claims_text\0{paper_id}')}"
        claim_units.append(
            _finalize_unit(
                unit_id=uid,
                kind="claims_slice",
                inputs={
                    "figures": [],
                    "panels": {},
                    "main_tables": [],
                    "auxiliary_tables": [],
                    "text_only_findings": True,
                    "access_status": access_status,
                    "shared_contexts": shared_contexts,
                    "shared_models": shared_models,
                    "main_findings_count": len(all_findings),
                    "assigned_findings": sorted(set(all_findings)),
                },
                depends_on_triage=base_triage_deps,
                depends_on_units=[],
                weight="text_only",
                status="open",
                paper_rel=paper_rel,
            )
        )

    # Cut supplementary figure slices (fixed-size blocks of MAX_SUPP_FIGURES_PER_SLICE = 4).
    supp_claim_units: list[dict[str, Any]] = []
    for idx in range(0, len(supp_figs), MAX_SUPP_FIGURES_PER_SLICE):
        chunk = supp_figs[idx : idx + MAX_SUPP_FIGURES_PER_SLICE]
        canon_keys = [_canonical_fig_key(f) for f in chunk]
        h6 = _short_hash("supp_claims_slice\0" + "\0".join(canon_keys))
        first_slug = _slug(chunk[0]["figure_id"], 12)
        last_slug = _slug(chunk[-1]["figure_id"], 12)
        uid = f"supp_claims_{first_slug}_{h6}" if len(chunk) == 1 else f"supp_claims_{first_slug}_{last_slug}_{h6}"
        aux_for_slice = []
        assigned = []
        panels_map = {}
        supp_keys: list[str] = []
        for f in chunk:
            fid = f["figure_id"]
            panels_map[fid] = _sort_panels(list(f.get("panels", [])))
            _, supp_ref = _supp_fig_canonical_info(f)
            supp_keys.append(supp_ref)
            aux_for_slice.extend(fig_source_tables.get(_norm_id(fid), []))
            assigned.extend(findings_by_target.get(_norm_id(fid), []))
        triage_deps = [*base_triage_deps, "figures"]
        if aux_for_slice:
            triage_deps.append("supplementary_tables")
        supp_claim_units.append(
            _finalize_unit(
                unit_id=uid,
                kind="supp_claims_slice",
                inputs={
                    "supp_figures": [f["figure_id"] for f in chunk],
                    "supp_keys": supp_keys,
                    "panels": panels_map,
                    "auxiliary_tables": sorted(set(aux_for_slice), key=_norm_id),
                    "access_status": access_status,
                    "shared_contexts": shared_contexts,
                    "shared_models": shared_models,
                    "main_findings_count": len(all_findings),
                    "assigned_findings": sorted(set(assigned)),
                },
                depends_on_triage=triage_deps,
                depends_on_units=[],
                weight="text_only",
                status="open",
                paper_rel=paper_rel,
            )
        )

    prereq_units = [*claim_units, *supp_claim_units, *data_units]
    check_uid = f"paper_check_{_slug(paper_id, 48)}"
    check_inputs = {
        "paper_id": paper_id,
        "paper_kind": paper_kind,
        "access_status": access_status,
        "claims_units": [u["unit_id"] for u in claim_units],
        "supp_claims_units": [u["unit_id"] for u in supp_claim_units],
        "author_table_units": [u["unit_id"] for u in data_units if u["kind"] == "author_table"],
        "reanalysis_units": [u["unit_id"] for u in data_units if u["kind"] == "dataset_reanalysis"],
        "auxiliary_units": [u["unit_id"] for u in data_units if u["kind"] == "auxiliary_data"],
    }
    paper_check_unit = _finalize_unit(
        unit_id=check_uid,
        kind="paper_check",
        inputs=check_inputs,
        depends_on_triage=base_triage_deps,
        depends_on_units=[u["unit_id"] for u in prereq_units],
        weight="text_only",
        status="open",
        paper_rel=paper_rel,
    )

    units = [*prereq_units, paper_check_unit]
    if len(units) > MAX_UNITS:
        raise TriageValidationError(f"Generated {len(units)} units, exceeding MAX_UNITS={MAX_UNITS}")
    seen_uids: set[str] = set()
    for u in units:
        if u["unit_id"] in seen_uids:
            raise TriageValidationError(f"Duplicate generated unit_id {u['unit_id']!r}")
        seen_uids.add(u["unit_id"])

    return {
        "schema_version": SCHEMA_VERSION,
        "paper_id": paper_id,
        "paper_kind": paper_kind,
        "cutting_rule_version": CUTTING_RULE_VERSION,
        "units": units,
    }


def _check_dependency_dag(units: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    by_id: dict[str, dict[str, Any]] = {}
    for idx, unit in enumerate(units):
        uid = unit["unit_id"]
        if uid in by_id:
            errors.append(f"$.units[{idx}].unit_id: duplicate unit_id {uid!r}")
            continue
        by_id[uid] = unit

    indegree: dict[str, int] = {uid: 0 for uid in by_id}
    dependents: dict[str, list[str]] = {uid: [] for uid in by_id}

    for idx, unit in enumerate(units):
        uid = unit["unit_id"]
        if uid not in by_id:
            continue
        deps = unit.get("depends_on_units", [])
        seen_deps: set[str] = set()
        for d_idx, dep in enumerate(deps):
            if dep == uid:
                errors.append(f"$.units[{idx}].depends_on_units[{d_idx}]: unit {uid!r} cannot depend on itself")
                continue
            if dep not in by_id:
                errors.append(f"$.units[{idx}].depends_on_units[{d_idx}]: unknown dependency {dep!r}")
                continue
            if dep in seen_deps:
                errors.append(f"$.units[{idx}].depends_on_units[{d_idx}]: duplicate dependency {dep!r}")
                continue
            seen_deps.add(dep)
            dependents[dep].append(uid)
            indegree[uid] += 1
            if unit["status"] == "done" and not _is_dependency_satisfied(by_id[dep]):
                errors.append(
                    f"$.units[{idx}]: unit {uid!r} has status 'done' while dependency {dep!r} is {by_id[dep]['status']!r}"
                )

    queue = deque(uid for uid, deg in indegree.items() if deg == 0)
    visited = 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in dependents[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)

    if visited < len(by_id):
        cycle_nodes = sorted(uid for uid, deg in indegree.items() if deg > 0)
        errors.append(f"$.units: dependency cycle detected among units: {', '.join(cycle_nodes)}")
    return errors


def validate_work_units(doc: Any, repo_root: Path | None = None) -> list[str]:
    """Validate a parsed units.yaml document against schema/v0.4/work_units.schema.json and DAG/blocker invariants."""
    if not isinstance(doc, dict):
        return [f"units.yaml: must be a YAML mapping, got {type(doc).__name__}"]
    errors = _tree_sanity_errors(doc, "$")
    if errors:
        return errors

    ver = doc.get("schema_version")
    if not isinstance(ver, str) or ver != SCHEMA_VERSION:
        errors.append(f"$.schema_version: expected string {SCHEMA_VERSION!r}, got {ver!r}")

    crv = doc.get("cutting_rule_version")
    if not isinstance(crv, str) or crv != CUTTING_RULE_VERSION:
        errors.append(f"$.cutting_rule_version: expected string {CUTTING_RULE_VERSION!r}, got {crv!r}")

    pid_err = _validate_safe_paper_id(doc.get("paper_id"), "$.paper_id")
    if pid_err:
        errors.append(pid_err)

    validator = _schema_validator("work_units.schema.json", repo_root=repo_root)
    errors.extend(_schema_error_messages(validator, doc, "units.yaml"))
    if errors:
        return errors

    units = doc.get("units", [])
    seen_norm_ids: dict[str, str] = {}
    for idx, unit in enumerate(units):
        uid = unit["unit_id"]
        if not UNIT_ID_RE.fullmatch(uid) or "\n" in uid:
            errors.append(f"$.units[{idx}].unit_id: invalid unit_id {uid!r}")
        nuid = _norm_id(uid)
        if nuid in seen_norm_ids:
            errors.append(f"$.units[{idx}].unit_id: duplicate unit_id {uid!r} (collides with {seen_norm_ids[nuid]!r})")
        else:
            seen_norm_ids[nuid] = uid

        status = unit["status"]
        blocker = unit.get("blocker")
        bdetail = unit.get("blocker_detail")
        if status == "blocked":
            if blocker not in BLOCKER_HEADINGS:
                errors.append(f"$.units[{idx}].blocker: blocked unit requires canonical blocker, got {blocker!r}")
            if not isinstance(bdetail, str) or not bdetail.strip():
                errors.append(f"$.units[{idx}].blocker_detail: blocked unit requires non-empty blocker_detail")
        else:
            if blocker is not None:
                errors.append(f"$.units[{idx}].blocker: status {status!r} must have blocker=null, got {blocker!r}")
            if bdetail is not None:
                errors.append(f"$.units[{idx}].blocker_detail: status {status!r} must have blocker_detail=null")

        if unit["kind"] == "auxiliary_data" and status == "done":
            errors.append(f"$.units[{idx}]: auxiliary_data unit {uid!r} cannot have status 'done' (use 'not_applicable' or 'blocked')")

        if unit["kind"] != "auxiliary_data" and status == "not_applicable":
            errors.append(f"$.units[{idx}]: unit {uid!r} of kind {unit['kind']!r} cannot have status 'not_applicable'")

        if unit["kind"] == "author_table":
            tid = unit["inputs"].get("table_id")
            if tid is not None and (not isinstance(tid, str) or not DATA_TABLE_ID_RE.fullmatch(tid)):
                errors.append(f"$.units[{idx}].inputs.table_id: {tid!r} must match {DATA_TABLE_ID_RE.pattern}")

    errors.extend(_check_dependency_dag(units))
    return errors


def verify_units_against_triage(
    units_doc: dict[str, Any],
    triage_doc: dict[str, Any],
    *,
    paper_rel_path: str | Path | None = None,
    repo_root: Path | None = None,
    require_done_digests: bool = True,
) -> list[str]:
    """Cross-validate units.yaml against triage.yaml and canonical cut_paper_units() output."""
    errors: list[str] = []
    t_errs = validate_triage(triage_doc, repo_root=repo_root)
    if t_errs:
        return [f"triage.yaml: {e}" for e in t_errs]
    u_errs = validate_work_units(units_doc, repo_root=repo_root)
    if u_errs:
        return [f"units.yaml: {e}" for e in u_errs]

    if units_doc["paper_id"] != triage_doc["paper_id"]:
        errors.append(
            f"paper_id mismatch: units.yaml has {units_doc['paper_id']!r}, triage.yaml has {triage_doc['paper_id']!r}"
        )
    if units_doc["paper_kind"] != triage_doc["paper_kind"]:
        errors.append(
            f"paper_kind mismatch: units.yaml has {units_doc['paper_kind']!r}, triage.yaml has {triage_doc['paper_kind']!r}"
        )
    if errors:
        return errors

    expected_doc = cut_paper_units(triage_doc, paper_rel_path=paper_rel_path, repo_root=repo_root)
    expected_by_id = {u["unit_id"]: u for u in expected_doc["units"]}
    actual_by_id = {u["unit_id"]: u for u in units_doc["units"]}

    missing = sorted(set(expected_by_id) - set(actual_by_id))
    extra = sorted(set(actual_by_id) - set(expected_by_id))
    if missing:
        errors.append(f"units.yaml missing canonical unit(s) from triage.yaml: {', '.join(missing)}")
    if extra:
        errors.append(f"units.yaml contains non-triage unit(s): {', '.join(extra)}")
    if errors:
        return errors

    for uid, exp in expected_by_id.items():
        act = actual_by_id[uid]
        for field in ("kind", "inputs", "inputs_digest", "depends_on_triage", "depends_on_units", "weight", "done_check"):
            if act.get(field) != exp.get(field):
                errors.append(
                    f"unit {uid!r} field {field!r} tampered or stale relative to triage.yaml "
                    f"(expected {exp.get(field)!r}, got {act.get(field)!r})"
                )
        if exp["kind"] == "auxiliary_data" and act["status"] != exp["status"]:
            errors.append(
                f"auxiliary unit {uid!r} must retain canonical status {exp['status']!r}, got {act['status']!r}"
            )
        if exp["disposition"] is not None and act.get("disposition") != exp["disposition"]:
            errors.append(
                f"unit {uid!r} disposition mismatch (expected {exp['disposition']!r}, got {act.get('disposition')!r})"
            )
        if require_done_digests and act["status"] == "done":
            errors.extend(_done_verification_errors(act, context="units.yaml"))

    return errors


def merge_work_units(
    prior_doc: dict[str, Any],
    new_doc: dict[str, Any],
    *,
    repo_root: Path | None = None,
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """Preserve unit progress from prior_doc into new_doc only when unit_id and inputs_digest match."""
    prior_errs = validate_work_units(prior_doc, repo_root=repo_root)
    if prior_errs:
        raise WorkUnitsValidationError("Existing units.yaml is invalid:\n" + "\n".join(prior_errs))
    done_errs = [
        err
        for u in prior_doc.get("units", [])
        for err in _done_verification_errors(u, context="existing units.yaml")
    ]
    if done_errs:
        raise WorkUnitsValidationError("Existing units.yaml has unverified 'done' unit(s):\n" + "\n".join(done_errs))
    new_errs = validate_work_units(new_doc, repo_root=repo_root)
    if new_errs:
        raise WorkUnitsValidationError("Newly cut units.yaml is invalid:\n" + "\n".join(new_errs))
    if prior_doc["paper_id"] != new_doc["paper_id"]:
        raise WorkUnitsValidationError(
            f"Cannot merge units.yaml for {prior_doc['paper_id']!r} into {new_doc['paper_id']!r}"
        )

    merged = copy.deepcopy(new_doc)
    prior_by_id = {u["unit_id"]: u for u in prior_doc["units"]}
    preserved: list[str] = []
    invalidated: list[str] = []
    downgraded: list[str] = []

    for unit in merged["units"]:
        uid = unit["unit_id"]
        prior = prior_by_id.get(uid)
        if prior is None:
            continue
        if prior["inputs_digest"] != unit["inputs_digest"]:
            invalidated.append(uid)
            continue
        if unit["kind"] == "auxiliary_data":
            if prior.get("notes") is not None:
                unit["notes"] = prior["notes"]
            preserved.append(uid)
            continue
        for key in ("status", "blocker", "blocker_detail", "last_checked_at", "last_check_digest", "notes"):
            if key in prior:
                unit[key] = copy.deepcopy(prior[key])
        if "unextractable_targets" in prior:
            unit["unextractable_targets"] = copy.deepcopy(prior["unextractable_targets"])
        preserved.append(uid)

    by_id = {u["unit_id"]: u for u in merged["units"]}
    changed = True
    while changed:
        changed = False
        for unit in merged["units"]:
            if unit["status"] != "done":
                continue
            for dep in unit["depends_on_units"]:
                if not _is_dependency_satisfied(by_id[dep]):
                    unit["status"] = "open"
                    unit["last_checked_at"] = None
                    unit["last_check_digest"] = None
                    downgraded.append(unit["unit_id"])
                    changed = True
                    break

    new_ids = {u["unit_id"] for u in merged["units"]}
    superseded = sorted(uid for uid in prior_by_id if uid not in new_ids)
    added = sorted(uid for uid in new_ids if uid not in prior_by_id)

    return merged, {
        "preserved_units": sorted(preserved),
        "invalidated_units": sorted(invalidated),
        "downgraded_units": sorted(set(downgraded)),
        "superseded_units": superseded,
        "added_units": added,
    }


def _resolve_paper_rel(paper_dir: Path, repo_root: Path | None) -> str:
    resolved_dir = paper_dir.resolve()
    root = repo_root
    if root is None:
        try:
            root = find_repo_root(resolved_dir)
        except FileNotFoundError:
            root = None
    if root is not None:
        resolved_root = root.resolve()
        if resolved_dir.is_relative_to(resolved_root):
            rel = resolved_dir.relative_to(resolved_root).as_posix()
            return rel if rel else "."
    return resolved_dir.name or "."


def cut_paper_file(
    paper_dir: str | Path,
    *,
    triage_path: str | Path | None = None,
    out_path: str | Path | None = None,
    merge_existing: bool = False,
    dry_run: bool = False,
    validate_only: bool = False,
    paper_rel_path: str | Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Read triage.yaml (read-only), cut deterministic work units, and safely write/merge units.yaml."""
    pdir = Path(paper_dir)
    t_path = Path(triage_path) if triage_path is not None else (pdir / "triage.yaml")
    u_path = Path(out_path) if out_path is not None else (pdir / "units.yaml")

    triage_doc = load_yaml_strict(t_path, max_bytes=MAX_TRIAGE_YAML_BYTES, label="triage.yaml")
    t_errs = validate_triage(triage_doc, repo_root=repo_root)
    if t_errs:
        raise TriageValidationError("Invalid triage.yaml:\n" + "\n".join(t_errs))

    rel = _default_paper_rel(
        triage_doc["paper_id"],
        paper_rel_path if paper_rel_path is not None else _resolve_paper_rel(pdir, repo_root),
    )
    new_units = cut_paper_units(triage_doc, paper_rel_path=rel, repo_root=repo_root)

    if validate_only:
        existing_checked = False
        if u_path.exists() or u_path.is_symlink():
            existing = load_yaml_strict(u_path, max_bytes=MAX_WORK_UNITS_YAML_BYTES, label="units.yaml")
            cross_errs = verify_units_against_triage(
                existing,
                triage_doc,
                paper_rel_path=rel,
                repo_root=repo_root,
                require_done_digests=True,
            )
            if cross_errs:
                raise WorkUnitsValidationError("units.yaml failed cross-validation:\n" + "\n".join(cross_errs))
            existing_checked = True
        return {
            "status": "valid",
            "paper_id": triage_doc["paper_id"],
            "triage_path": str(t_path),
            "units_path": str(u_path),
            "existing_units_checked": existing_checked,
            "units_doc": new_units,
            "summary": summarize_work_units(new_units),
        }

    merge_report: dict[str, list[str]] = {
        "preserved_units": [],
        "invalidated_units": [],
        "downgraded_units": [],
        "superseded_units": [],
        "added_units": [u["unit_id"] for u in new_units["units"]],
    }
    final_units = new_units

    if u_path.is_symlink():
        raise TriageError(f"Refusing symlinked units output path: {u_path}")
    exists = u_path.exists()
    if exists:
        if merge_existing:
            prior_doc = load_yaml_strict(u_path, max_bytes=MAX_WORK_UNITS_YAML_BYTES, label="units.yaml")
            final_units, merge_report = merge_work_units(prior_doc, new_units, repo_root=repo_root)
        elif not dry_run:
            raise FileExistsError(
                "refusing to overwrite existing units.yaml; pass --merge-existing to preserve unit progress or --dry-run to preview"
            )

    if not dry_run:
        _atomic_write_yaml(u_path, final_units)

    return {
        "status": "dry_run" if dry_run else ("merged" if exists else "written"),
        "paper_id": triage_doc["paper_id"],
        "triage_path": str(t_path),
        "units_path": str(u_path),
        "units_doc": final_units,
        "merge_report": merge_report,
        "summary": summarize_work_units(final_units),
    }


def _extract_panel_letters_for_fig(figure_or_table: str | None, target_fig_num: int) -> tuple[bool, set[str]]:
    """Return (saw_whole_fig_without_panel, declared_panel_letters) for target_fig_num."""
    if not isinstance(figure_or_table, str) or not figure_or_table.strip():
        return False, set()
    norm = normalize_text(figure_or_table)
    panels: set[str] = set()
    saw_bare = False
    panel_pat = re.compile(
        rf"(?i)(?:^|(?<!table\s))\b(?:(?:figures?|figs?\.?)\s*)?{target_fig_num}\s*"
        rf"(?:\(\s*([A-Za-z](?:\s*[-–—,&]\s*[A-Za-z]|\s*,\s*[A-Za-z])*)\s*\)|"
        rf"([A-Za-z](?:\s*[-–—,&]\s*[A-Za-z]|\s*,\s*[A-Za-z])*))(?![A-Za-z0-9])"
    )
    for clause in re.split(r"[;]", norm):
        figs, _ = parse_claim_fig_table_refs(clause)
        if target_fig_num not in figs:
            continue
        matched_panel = False
        cleaned_clause = re.sub(r"(?i)\btables?\s*\d+(?:\s*(?:,|&|and|-)\s*\d+)*", "", clause)
        for m in panel_pat.finditer(cleaned_clause):
            matched_panel = True
            token = (m.group(1) or m.group(2) or "").strip()
            range_m = re.fullmatch(r"([A-Za-z])\s*-\s*([A-Za-z])", token)
            if range_m:
                lo, hi = range_m.group(1).upper(), range_m.group(2).upper()
                if ord(lo) <= ord(hi) and ord(hi) - ord(lo) <= 15:
                    for code in range(ord(lo), ord(hi) + 1):
                        panels.add(chr(code))
                    continue
            for ch in re.findall(r"[A-Za-z]", token):
                panels.add(ch.upper())
        if not matched_panel:
            saw_bare = True
    return saw_bare, panels


def _load_entry_docs_strict(paper_dir: Path) -> tuple[dict[str, Any], list[str]]:
    entry: dict[str, Any] = {}
    errors: list[str] = []
    for stem in ("paper", "experiments", "claims", "links"):
        fpath = paper_dir / f"{stem}.yaml"
        if stem == "links" and not os.path.lexists(fpath):
            continue
        if not os.path.lexists(fpath):
            errors.append(f"{stem}.yaml: missing")
            continue
        try:
            doc = load_yaml_strict(fpath, max_bytes=MAX_TEXT_FILE_BYTES, label=f"{stem}.yaml")
        except TriageError as exc:
            errors.append(str(exc))
            continue
        if not isinstance(doc, dict):
            errors.append(f"{stem}.yaml: must hold a YAML mapping")
            continue
        entry[stem] = doc
    return entry, errors


def _read_text_input(text_file: Path | None) -> str | None:
    if text_file is None:
        return None
    raw = read_regular_file(text_file, max_bytes=MAX_TEXT_FILE_BYTES, label=str(text_file))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TriageError(f"{text_file}: not UTF-8 text: {exc}") from exc
    if not text.strip():
        raise TriageError(f"{text_file}: text file is empty")
    return text


def _obtain_paper_text(
    paper_doc: dict[str, Any],
    *,
    text_file: Path | None,
    fetch: bool,
    verify_licence: bool,
) -> tuple[str | None, str | None]:
    if text_file is not None:
        return _read_text_input(text_file), None
    if paper_doc.get("access_status") == "closed_access":
        return None, "paper is closed_access and no --text file was supplied"
    if not fetch:
        return None, "--no-fetch was specified and no --text file was supplied"
    pmcid = paper_doc.get("pmcid")
    if not pmcid:
        return None, "paper.yaml has no pmcid and no --text file was supplied"
    try:
        rec = fetch_open_access_bundle(pmcid) if verify_licence else fetch_open_access_record(pmcid, default_cache_dir())
        return rec.text, None
    except PaperTextError as exc:
        return None, f"could not fetch paper text: {exc}"


def _split_fot_clauses(figure_or_table: str | None) -> list[str]:
    if not isinstance(figure_or_table, str) or not figure_or_table.strip():
        return []
    return [norm for clause in re.split(r"[;]", figure_or_table) if (norm := normalize_text(clause))]


def _parse_main_target_num(target_id: str) -> tuple[int | None, str]:
    s = target_id.strip()
    m = _MAIN_NUM_RE.match(s)
    if m:
        return int(m.group(1)), m.group(2).strip().casefold()
    mr = _MAIN_ROMAN_RE.match(s)
    if mr and mr.group(1).upper() in _ROMAN_VALUES:
        return _ROMAN_VALUES[mr.group(1).upper()], ""
    return None, ""


def _clause_matches_target_phrase(clause: str, target_id: str) -> bool:
    norm_clause = _norm_id(clause)
    norm_target = _norm_id(normalize_text(target_id))
    if not norm_clause or not norm_target:
        return False
    end_boundary = r"(?![0-9])" if norm_target[-1].isdigit() else r"(?![a-z0-9])"
    pat = rf"(?<![a-z0-9]){re.escape(norm_target)}{end_boundary}"
    return re.search(pat, norm_clause) is not None


def _clause_matches_num_suffix(clause: str, num: int, suffix: str, *, kind: str) -> bool:
    norm_clause = _norm_id(clause)
    prefix = r"(?:tables?\.?\s*)" if kind == "tab" else r"(?:fig(?:ure)?s?\.?\s*)"
    pat = rf"(?<![a-z0-9]){prefix}{num}\s*{re.escape(suffix.casefold())}(?![a-z0-9])"
    return re.search(pat, norm_clause) is not None


def _clause_matches_any_other_suffix(
    clause: str, num: int, entries: list[dict[str, Any]], *, kind: str
) -> bool:
    for other in entries:
        if other["num"] == num and other["suffix"]:
            if _clause_matches_target_phrase(clause, other["id"]) or _clause_matches_num_suffix(
                clause, num, other["suffix"], kind=kind
            ):
                return True
    return False


def _extract_panel_letters_for_phrase(
    clause: str,
    target_id: str,
    *,
    extra_target_pat: str | None = None,
    allow_attached_panel: bool = False,
) -> tuple[bool, set[str]]:
    norm_clause = _norm_id(clause)
    norm_target = _norm_id(normalize_text(target_id))
    if not norm_clause or not norm_target:
        return False, set()
    end_boundary = r"(?![0-9])" if (allow_attached_panel and norm_target[-1].isdigit()) else r"(?![a-z0-9])"
    target_expr = (
        rf"(?:{re.escape(norm_target)}{end_boundary}|{extra_target_pat})"
        if extra_target_pat
        else rf"{re.escape(norm_target)}{end_boundary}"
    )
    panel_seq = r"[A-Za-z](?:\s*[-–—,&]\s*[A-Za-z]|\s*,\s*[A-Za-z])*"
    attached_alt = rf"|({panel_seq})(?=$|\s*[;,]|\s+(?:and|&)\b)" if allow_attached_panel else ""
    pat = re.compile(
        rf"(?<![a-z0-9]){target_expr}"
        rf"(?:\s*\(\s*(?:panels?\s+)?({panel_seq})\s*\)"
        rf"|(?:,\s*panels?\s+|\s+panels?\s+|,\s*|\s+)({panel_seq})(?=$|\s*[;,]|\s+(?:and|&)\b)"
        rf"{attached_alt})?"
    )
    panels: set[str] = set()
    saw_bare = False
    for m in pat.finditer(norm_clause):
        token = next((g for g in m.groups() if g), "").strip()
        if not token:
            saw_bare = True
            continue
        range_m = re.fullmatch(r"([A-Za-z])\s*[-–—]\s*([A-Za-z])", token)
        if range_m:
            lo, hi = range_m.group(1).upper(), range_m.group(2).upper()
            if ord(lo) <= ord(hi) and ord(hi) - ord(lo) <= 15:
                for code in range(ord(lo), ord(hi) + 1):
                    panels.add(chr(code))
                continue
        for ch in re.findall(r"[A-Za-z]", token):
            panels.add(ch.upper())
    if not panels:
        saw_bare = True
    return saw_bare, panels


def _supp_target_match_info(fid: str) -> dict[str, Any]:
    sk_supp, skey = _supp_fig_canonical_info({"figure_id": fid})
    match_rank = sk_supp[0]
    num: int | None = sk_supp[1]
    suffix = sk_supp[2]
    if match_rank == 4:
        num = None
        suffix = ""
        stripped = fid.strip()
        if skey.startswith("S") and skey[1:].isdigit():
            m = re.search(rf"(?i)(?<![a-z0-9])s\s*{int(skey[1:])}(.*)$", stripped)
            if m:
                match_rank = 0
                num = int(skey[1:])
                suffix = m.group(1).strip().casefold()
        elif skey.startswith("supp-") and skey[5:].isdigit():
            m = re.search(rf"(?i)(?<![a-z0-9]){int(skey[5:])}(.*)$", stripped)
            if m:
                match_rank = 2
                num = int(skey[5:])
                suffix = m.group(1).strip().casefold()
        elif skey.endswith("-supp") and skey[:-5].isdigit():
            match_rank = 3
            num = int(skey[:-5])
    elif match_rank == 5:
        num = None
        suffix = ""
    return {
        "id": fid,
        "match_rank": match_rank,
        "num": num,
        "suffix": suffix,
        "skey": skey,
    }


def _supp_canonical_pattern(
    match_rank: int,
    num: int | None,
    suffix: str,
    *,
    allow_attached_panel: bool = False,
) -> str | None:
    if num is None or match_rank >= 4:
        return None
    end_boundary = r"(?![0-9])" if (not suffix and allow_attached_panel) else r"(?![a-z0-9])"
    tail = rf"\s*{re.escape(suffix)}{end_boundary}" if suffix else end_boundary
    if match_rank == 0:
        return rf"(?:(?:supp(?:lementary|lemental)?\.?\s*)?(?:fig(?:ure)?s?\.?\s*)?)?s\s*{num}{tail}"
    if match_rank == 1:
        return rf"(?:extended\s+data|ed)\s*(?:fig(?:ure)?s?\.?\s*)?{num}{tail}"
    if match_rank == 2:
        return (
            r"(?:supp(?:lementary|lemental)?\.?|supporting|appendix|additional\s+file|ev|expanded\s+view|supp-)"
            rf"\s*(?:fig(?:ure)?s?\.?\s*)?{num}{tail}"
        )
    if match_rank == 3:
        return rf"(?:fig(?:ure)?\.?\s*)?{num}\s*(?:-|—)\s*(?:(?:fig(?:ure)?\.?\s*)?supplement|supp){tail}"
    return None


def _clause_matches_any_other_supp_suffix(
    clause: str, skey: str, entries: list[dict[str, Any]]
) -> bool:
    norm_clause = _norm_id(clause)
    for other in entries:
        if other["skey"] == skey and other["suffix"]:
            if _clause_matches_target_phrase(clause, other["id"]):
                return True
            pat = _supp_canonical_pattern(other["match_rank"], other["num"], other["suffix"])
            if pat and re.search(rf"(?<![a-z0-9]){pat}", norm_clause):
                return True
    return False


def _validate_entry_panels(unit_id: str, entry: dict[str, Any]) -> list[str]:
    declared_panels = entry["panels"]
    if not declared_panels:
        return []
    errors: list[str] = []
    declared_upper = {p.upper() for p in declared_panels}
    seen_upper = entry["panels_seen"]
    unknown_panels = sorted(seen_upper - declared_upper)
    if unknown_panels:
        errors.append(
            f"unit {unit_id}: claim references undeclared panel(s) {unknown_panels} for {entry['id']!r} (declared: {declared_panels})"
        )
    if not seen_upper and not entry["saw_bare"]:
        errors.append(f"unit {unit_id}: figure {entry['id']!r} has no matching panel or figure reference")
    return errors


def _filter_claims_for_slice(
    unit: dict[str, Any],
    claims_list: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return (matching_claims, coverage_errors) for claims_slice or supp_claims_slice."""
    kind = unit["kind"]
    inputs = unit["inputs"]
    unextractable = unit.get("unextractable_targets") or {}
    errors: list[str] = []

    if kind == "claims_slice":
        if inputs.get("text_only_findings"):
            if not claims_list:
                errors.append(f"unit {unit['unit_id']}: text_only_findings slice requires >= 1 valid claim")
            return list(claims_list), errors

        fig_ids = list(inputs.get("figures") or [])
        tab_ids = list(inputs.get("main_tables") or [])
        if not fig_ids and not tab_ids:
            errors.append(f"unit {unit['unit_id']}: claims_slice has no assigned figures or main_tables")
            return [], errors

        fig_entries: list[dict[str, Any]] = []
        fig_key_counts: dict[tuple[int, str], int] = {}
        for fid in fig_ids:
            num, suffix = _parse_main_target_num(fid)
            if num is not None:
                fig_key_counts[(num, suffix)] = fig_key_counts.get((num, suffix), 0) + 1
            fig_entries.append({
                "id": fid,
                "num": num,
                "suffix": suffix,
                "panels": list((inputs.get("panels") or {}).get(fid, [])),
                "matched": False,
                "saw_bare": False,
                "panels_seen": set(),
            })

        tab_entries: list[dict[str, Any]] = []
        tab_key_counts: dict[tuple[int, str], int] = {}
        for tid in tab_ids:
            num, suffix = _parse_main_target_num(tid)
            if num is not None:
                tab_key_counts[(num, suffix)] = tab_key_counts.get((num, suffix), 0) + 1
            tab_entries.append({
                "id": tid,
                "num": num,
                "suffix": suffix,
                "matched": False,
            })

        slice_claims: list[dict[str, Any]] = []
        for claim in claims_list:
            loc = claim.get("locator") or {}
            clauses = _split_fot_clauses(loc.get("figure_or_table"))
            claim_matched = False
            for clause in clauses:
                c_figs, c_tabs = parse_claim_fig_table_refs(clause)
                for entry in fig_entries:
                    fid = entry["id"]
                    num = entry["num"]
                    suffix = entry["suffix"]
                    matched_clause = False
                    if (
                        num is not None
                        and suffix == ""
                        and fig_key_counts.get((num, ""), 0) == 1
                        and not _clause_matches_any_other_suffix(clause, num, fig_entries, kind="fig")
                    ):
                        matched_clause = num in c_figs
                    elif num is not None and suffix != "" and fig_key_counts.get((num, suffix), 0) == 1:
                        matched_clause = _clause_matches_target_phrase(clause, fid) or _clause_matches_num_suffix(
                            clause, num, suffix, kind="fig"
                        )
                    elif _clause_matches_target_phrase(clause, fid):
                        matched_clause = not (
                            num is not None
                            and suffix == ""
                            and _clause_matches_any_other_suffix(clause, num, fig_entries, kind="fig")
                        )
                    if matched_clause:
                        claim_matched = True
                        entry["matched"] = True
                        if num is not None and suffix == "":
                            saw_bare, pletters = _extract_panel_letters_for_fig(clause, num)
                        else:
                            extra_pat = (
                                rf"(?:fig(?:ure)?s?\.?\s*){num}\s*{re.escape(suffix)}(?![a-z0-9])"
                                if (num is not None and suffix != "" and fig_key_counts.get((num, suffix), 0) == 1)
                                else None
                            )
                            saw_bare, pletters = _extract_panel_letters_for_phrase(
                                clause, fid, extra_target_pat=extra_pat
                            )
                        if saw_bare:
                            entry["saw_bare"] = True
                        if pletters:
                            entry["panels_seen"].update(pletters)

                for entry in tab_entries:
                    tid = entry["id"]
                    num = entry["num"]
                    suffix = entry["suffix"]
                    matched_clause = False
                    if (
                        num is not None
                        and suffix == ""
                        and tab_key_counts.get((num, ""), 0) == 1
                        and not _clause_matches_any_other_suffix(clause, num, tab_entries, kind="tab")
                    ):
                        matched_clause = num in c_tabs
                    elif num is not None and suffix != "" and tab_key_counts.get((num, suffix), 0) == 1:
                        matched_clause = _clause_matches_target_phrase(clause, tid) or _clause_matches_num_suffix(
                            clause, num, suffix, kind="tab"
                        )
                    elif _clause_matches_target_phrase(clause, tid):
                        matched_clause = not (
                            num is not None
                            and suffix == ""
                            and _clause_matches_any_other_suffix(clause, num, tab_entries, kind="tab")
                        )
                    if matched_clause:
                        claim_matched = True
                        entry["matched"] = True

            if claim_matched:
                slice_claims.append(claim)

        for entry in fig_entries:
            fid = entry["id"]
            if not entry["matched"]:
                reason = unextractable.get(fid)
                if not (isinstance(reason, str) and reason.strip()):
                    errors.append(
                        f"unit {unit['unit_id']}: assigned figure {fid!r} has 0 matching claims and no unextractable_targets reason"
                    )
                continue
            errors.extend(_validate_entry_panels(unit["unit_id"], entry))

        for entry in tab_entries:
            tid = entry["id"]
            if not entry["matched"]:
                reason = unextractable.get(tid)
                if not (isinstance(reason, str) and reason.strip()):
                    errors.append(
                        f"unit {unit['unit_id']}: assigned main table {tid!r} has 0 matching claims and no unextractable_targets reason"
                    )
        return slice_claims, errors

    # supp_claims_slice
    supp_targets = list(inputs.get("supp_figures") or inputs.get("supplementary_figures") or [])
    if not supp_targets:
        errors.append(f"unit {unit['unit_id']}: supp_claims_slice has no assigned supplementary figures")
        return [], errors

    supp_entries: list[dict[str, Any]] = []
    skey_suffix_counts: dict[tuple[str, str], int] = {}
    for fid in supp_targets:
        info = _supp_target_match_info(fid)
        skey = info["skey"]
        suffix = info["suffix"]
        skey_suffix_counts[(skey, suffix)] = skey_suffix_counts.get((skey, suffix), 0) + 1
        supp_entries.append({
            **info,
            "panels": list((inputs.get("panels") or {}).get(fid, [])),
            "matched": False,
            "saw_bare": False,
            "panels_seen": set(),
        })

    slice_claims = []
    for claim in claims_list:
        loc = claim.get("locator") or {}
        clauses = _split_fot_clauses(loc.get("figure_or_table"))
        claim_matched = False
        for clause in clauses:
            c_supp = parse_claim_supp_figure_refs(clause)
            norm_clause = _norm_id(clause)
            for entry in supp_entries:
                fid = entry["id"]
                skey = entry["skey"]
                suffix = entry["suffix"]
                match_rank = entry["match_rank"]
                num = entry["num"]
                matched_clause = False
                if (
                    match_rank < 5
                    and not suffix
                    and skey_suffix_counts.get((skey, ""), 0) == 1
                    and not _clause_matches_any_other_supp_suffix(clause, skey, supp_entries)
                ):
                    matched_clause = (skey in c_supp) or _clause_matches_target_phrase(clause, fid)
                elif match_rank < 5 and suffix and skey_suffix_counts.get((skey, suffix), 0) == 1:
                    pat = _supp_canonical_pattern(match_rank, num, suffix)
                    matched_clause = _clause_matches_target_phrase(clause, fid) or (
                        pat is not None and re.search(rf"(?<![a-z0-9]){pat}", norm_clause) is not None
                    )
                elif _clause_matches_target_phrase(clause, fid):
                    matched_clause = not (
                        not suffix and _clause_matches_any_other_supp_suffix(clause, skey, supp_entries)
                    )
                if matched_clause:
                    claim_matched = True
                    entry["matched"] = True
                    allow_attached = not suffix and match_rank < 4
                    use_canonical = match_rank < 4 and skey_suffix_counts.get((skey, suffix), 0) == 1
                    extra_pat = (
                        _supp_canonical_pattern(match_rank, num, suffix, allow_attached_panel=allow_attached)
                        if use_canonical
                        else None
                    )
                    saw_bare, pletters = _extract_panel_letters_for_phrase(
                        clause, fid, extra_target_pat=extra_pat, allow_attached_panel=allow_attached
                    )
                    if saw_bare:
                        entry["saw_bare"] = True
                    if pletters:
                        entry["panels_seen"].update(pletters)
        if claim_matched:
            slice_claims.append(claim)

    for entry in supp_entries:
        fid = entry["id"]
        skey = entry["skey"]
        if not entry["matched"]:
            reason = unextractable.get(fid)
            if not (isinstance(reason, str) and reason.strip()):
                errors.append(
                    f"unit {unit['unit_id']}: assigned supplementary figure {fid!r} ({skey}) has 0 matching claims and no unextractable_targets reason"
                )
            continue
        errors.extend(_validate_entry_panels(unit["unit_id"], entry))
    return slice_claims, errors


def _validate_slice_entry_format(
    entry: dict[str, Any],
    slice_claims: list[dict[str, Any]],
    text: str | None,
    *,
    repo_root: Path | None,
    unit: dict[str, Any] | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    """Validate slice claims against Format 0.4 rules without relaxing whole-entry minItems for final gate."""
    from a4b import paper_check_v02

    errors: list[str] = []
    mixed = check_uniform_schema_version(entry)
    if mixed:
        return mixed, []

    for c_idx, claim in enumerate(slice_claims):
        if "sentence_ids" in claim:
            errors.append(
                f"claims.yaml: $.claims[{c_idx}]: unexpanded draft field 'sentence_ids' is forbidden; run `a4b ground-claims`"
            )

    paper_doc = entry["paper"]
    if not slice_claims:
        if unit is not None:
            inputs = unit.get("inputs") or {}
            unextractable = unit.get("unextractable_targets") or {}
            if inputs.get("text_only_findings"):
                errors.append(f"unit {unit['unit_id']}: text_only_findings slice requires >= 1 valid claim")
            for fid in inputs.get("figures") or []:
                reason = unextractable.get(fid)
                if not (isinstance(reason, str) and reason.strip()):
                    errors.append(
                        f"unit {unit['unit_id']}: assigned figure {fid!r} has 0 matching claims and no unextractable_targets reason"
                    )
            for tid in inputs.get("main_tables") or []:
                reason = unextractable.get(tid)
                if not (isinstance(reason, str) and reason.strip()):
                    errors.append(
                        f"unit {unit['unit_id']}: assigned main table {tid!r} has 0 matching claims and no unextractable_targets reason"
                    )
            for sfid in inputs.get("supp_figures") or inputs.get("supplementary_figures") or []:
                reason = unextractable.get(sfid)
                if not (isinstance(reason, str) and reason.strip()):
                    _, skey = _supp_fig_canonical_info({"figure_id": sfid})
                    errors.append(
                        f"unit {unit['unit_id']}: assigned supplementary figure {sfid!r} ({skey}) has 0 matching claims and no unextractable_targets reason"
                    )
        for stem in ("paper", "experiments", "claims"):
            errors.extend(f"{stem}.yaml: {e}" for e in validate_v04_doc(entry[stem], stem, repo_root=repo_root))
        errors.extend(paper_check_v02._identifier_problems(paper_doc))
        errors.extend(paper_check_v02._licence_problems(paper_doc))
        return errors, []

    slice_entry = {
        "paper": paper_doc,
        "experiments": entry["experiments"],
        "claims": {**entry["claims"], "claims": slice_claims},
    }
    errors.extend(validate_entry_docs(slice_entry, repo_root=repo_root, strict_unresolved=True))
    if errors:
        return errors, []

    errors.extend(paper_check_v02._identifier_problems(paper_doc))
    errors.extend(paper_check_v02._licence_problems(paper_doc))
    q_probs, _ = paper_check_v02._structure_problems(slice_claims, paper_doc["access_status"])
    errors.extend(q_probs)
    errors.extend(paper_check_v02._empty_fingerprint_problems(slice_entry))
    if paper_doc["access_status"] != "open_access_reuse":
        errors.extend(paper_check_v02._no_reuse_problems(slice_entry))
    if text is not None:
        errors.extend(paper_check_v02._quote_problems(slice_entry, text))
        errors.extend(paper_check_v02._figure_label_problems(slice_claims, text))
        if paper_doc["access_status"] != "open_access_reuse" and not errors:
            errors.extend(paper_check_v02._copied_text_problems(slice_entry, text))

    marks = [{"claim_id": c, "mark": m, "sentence": s} for c, m, s in entry_marks(slice_entry)]
    return errors, marks


def _resolve_datasets_root_parent(paper_dir: Path, repo_root: Path | None) -> Path:
    if repo_root is not None:
        return repo_root
    try:
        return find_repo_root(paper_dir.resolve())
    except FileNotFoundError:
        return paper_dir.resolve().parent


def _compute_unit_artifact_digest(
    paper_dir: Path,
    unit: dict[str, Any],
    *,
    repo_root: Path | None,
) -> str:
    """Compute a deterministic digest of the target artifacts verified by this unit."""
    kind = unit["kind"]
    raw_unext = unit.get("unextractable_targets")
    unext_canon = (
        {str(k): str(raw_unext[k]) for k in sorted(raw_unext)}
        if isinstance(raw_unext, dict) and raw_unext
        else {}
    )
    parts: dict[str, Any] = {
        "unit_id": unit["unit_id"],
        "kind": kind,
        "inputs_digest": unit["inputs_digest"],
        "done_check": unit["done_check"],
        "unextractable_targets": unext_canon,
    }

    def _file_sha(p: Path) -> str | None:
        if not os.path.lexists(p):
            return None
        return hashlib.sha256(read_regular_file(p, max_bytes=MAX_TEXT_FILE_BYTES)).hexdigest()

    if kind in ("claims_slice", "supp_claims_slice", "citations", "paper_check"):
        parts["entry_files"] = {
            stem: _file_sha(paper_dir / f"{stem}.yaml")
            for stem in ("paper", "experiments", "claims", "links")
            if os.path.lexists(paper_dir / f"{stem}.yaml")
        }
        if kind == "paper_check" and os.path.lexists(paper_dir / "data.yaml"):
            parts["data_yaml"] = _file_sha(paper_dir / "data.yaml")
    elif kind == "author_table":
        parts["data_yaml"] = _file_sha(paper_dir / "data.yaml")
        if os.path.lexists(paper_dir / "claims.yaml"):
            parts["claims_yaml"] = _file_sha(paper_dir / "claims.yaml")
    elif kind == "dataset_reanalysis":
        acc = unit["inputs"].get("accession_id")
        if acc:
            root = _resolve_datasets_root_parent(paper_dir, repo_root)
            ddir = (root / "datasets" / acc).resolve()
            ds_files: dict[str, str | None] = {}
            for fname in ("manifest.yaml", "dataset_spec.yaml", "parse.py"):
                fpath = ddir / fname
                if os.path.lexists(fpath):
                    ds_files[fname] = _file_sha(fpath)
            cdir = ddir / "contrasts"
            if cdir.is_dir() and not cdir.is_symlink():
                for cf in sorted(cdir.glob("*.yaml")):
                    ds_files[f"contrasts/{cf.name}"] = _file_sha(cf)
            parts["dataset_files"] = ds_files

    return _canonical_json_sha256(parts, length=16)


def _check_dataset_unit(
    unit: dict[str, Any],
    paper_dir: Path,
    *,
    repo_root: Path | None,
) -> tuple[str, list[str]]:
    acc = unit["inputs"].get("accession_id")
    if not acc:
        spec_path = paper_dir / "dataset_spec.yaml"
        if not spec_path.is_file() or spec_path.is_symlink():
            return "refused", [f"unit {unit['unit_id']}: missing dataset_spec.yaml for matrix supplement"]
        try:
            spec = load_yaml_strict(spec_path, max_bytes=MAX_WORK_UNITS_YAML_BYTES, label="dataset_spec.yaml")
        except TriageError as exc:
            return "refused", [str(exc)]
        if not isinstance(spec, dict) or not spec:
            return "refused", ["dataset_spec.yaml: must be a non-empty YAML mapping"]
        return "passed", []

    err = _validate_safe_accession_id(acc, "unit.inputs.accession_id")
    if err:
        return "refused", [err]

    root = _resolve_datasets_root_parent(paper_dir, repo_root)
    datasets_root = (root / "datasets").resolve()
    ddir = (datasets_root / acc).resolve()
    if not ddir.is_relative_to(datasets_root) or ddir == datasets_root:
        return "refused", [f"accession_id {acc!r} escapes datasets/ directory"]
    if not ddir.exists() or ddir.is_symlink() or not ddir.is_dir():
        return "refused", [f"missing dataset directory datasets/{acc}"]

    parse_py = ddir / "parse.py"
    manifest_path = ddir / "manifest.yaml"
    spec_path = ddir / "dataset_spec.yaml"

    if os.path.lexists(parse_py):
        try:
            checker = import_datasets_module("a4b.checker", "a4b check-unit")
        except ImportError as exc:
            return "not_checked", [str(exc)]
        res, _ = checker.check_dataset_dir(ddir, repo_root=root, static_only=True)
        if not res.passed:
            return "refused", list(res.hard_errors) or [f"datasets/{acc}: static dataset check failed"]
        return "passed", []

    if os.path.lexists(manifest_path):
        try:
            manifest = load_yaml_strict(manifest_path, max_bytes=MAX_WORK_UNITS_YAML_BYTES, label="manifest.yaml")
        except TriageError as exc:
            return "refused", [str(exc)]
        if not isinstance(manifest, dict):
            return "refused", [f"datasets/{acc}/manifest.yaml: must be a YAML mapping"]
        if manifest.get("dataset_id") != acc:
            return "refused", [f"datasets/{acc}/manifest.yaml: dataset_id {manifest.get('dataset_id')!r} != {acc!r}"]

        has_route_c = isinstance(manifest.get("route_c"), dict) and bool(manifest["route_c"])
        has_spec = os.path.lexists(spec_path)
        if has_spec:
            try:
                spec_doc = load_yaml_strict(spec_path, max_bytes=MAX_WORK_UNITS_YAML_BYTES, label="dataset_spec.yaml")
            except TriageError as exc:
                return "refused", [str(exc)]
            if not isinstance(spec_doc, dict) or not spec_doc:
                return "refused", [f"datasets/{acc}/dataset_spec.yaml: must be a non-empty mapping"]
        if not has_route_c and not has_spec:
            return "refused", [f"datasets/{acc}: missing parse.py, dataset_spec.yaml, or route_c block in manifest.yaml"]

        cdir = ddir / "contrasts"
        if not cdir.is_dir() or cdir.is_symlink():
            return "refused", [f"datasets/{acc}: missing contrasts/ directory"]
        contrast_files = sorted(cdir.glob("*.yaml"))
        if not contrast_files:
            return "refused", [f"datasets/{acc}/contrasts: contains no contrast YAML files"]
        for cf in contrast_files:
            try:
                cdoc = load_yaml_strict(cf, max_bytes=MAX_WORK_UNITS_YAML_BYTES, label=f"contrasts/{cf.name}")
            except TriageError as exc:
                return "refused", [str(exc)]
            if not isinstance(cdoc, dict) or not cdoc.get("contrast_id"):
                return "refused", [f"datasets/{acc}/contrasts/{cf.name}: invalid contrast YAML"]
        return "passed", []

    if os.path.lexists(spec_path):
        try:
            spec_doc = load_yaml_strict(spec_path, max_bytes=MAX_WORK_UNITS_YAML_BYTES, label="dataset_spec.yaml")
        except TriageError as exc:
            return "refused", [str(exc)]
        if not isinstance(spec_doc, dict) or not spec_doc:
            return "refused", [f"datasets/{acc}/dataset_spec.yaml: must be a non-empty mapping"]
        return "passed", []

    return "refused", [f"datasets/{acc}: missing manifest.yaml, parse.py, and dataset_spec.yaml"]


def _verify_units_for_dir(
    pdir: Path,
    units_doc: dict[str, Any],
    triage_doc: dict[str, Any],
    *,
    repo_root: Path | None,
    require_done_digests: bool,
) -> list[str]:
    pid = triage_doc.get("paper_id") if isinstance(triage_doc, dict) else None
    rel_resolved = _default_paper_rel(pid or pdir.name, _resolve_paper_rel(pdir, repo_root))
    errs = verify_units_against_triage(
        units_doc,
        triage_doc,
        paper_rel_path=rel_resolved,
        repo_root=repo_root,
        require_done_digests=require_done_digests,
    )
    if errs and isinstance(pid, str):
        default_rel = _default_paper_rel(pid, None)
        if default_rel != rel_resolved:
            alt_errs = verify_units_against_triage(
                units_doc,
                triage_doc,
                paper_rel_path=default_rel,
                repo_root=repo_root,
                require_done_digests=require_done_digests,
            )
            if not alt_errs:
                return []
    return errs


def check_unit(
    paper_dir: str | Path,
    unit_id: str,
    *,
    units_file: str | Path | None = None,
    triage_file: str | Path | None = None,
    text_file: str | Path | None = None,
    fetch: bool = True,
    verify_licence: bool = False,
    update_status: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Execute and verify one work unit's real done_check against triage.yaml and paper artifacts."""
    pdir = Path(paper_dir)
    t_path = Path(triage_file) if triage_file is not None else (pdir / "triage.yaml")
    u_path = Path(units_file) if units_file is not None else (pdir / "units.yaml")

    try:
        triage_doc = load_yaml_strict(t_path, max_bytes=MAX_TRIAGE_YAML_BYTES, label="triage.yaml")
        units_doc = load_yaml_strict(u_path, max_bytes=MAX_WORK_UNITS_YAML_BYTES, label="units.yaml")
    except (FileNotFoundError, TriageError, OSError, ValueError) as exc:
        return {
            "result": "refused",
            "unit_id": unit_id,
            "errors": [str(exc)],
            "marks": [],
            "updated": False,
        }

    cross_errs = _verify_units_for_dir(
        pdir,
        units_doc,
        triage_doc,
        repo_root=repo_root,
        require_done_digests=False,
    )
    if cross_errs:
        return {
            "result": "refused",
            "unit_id": unit_id,
            "errors": cross_errs,
            "marks": [],
            "updated": False,
        }

    by_id = {u["unit_id"]: u for u in units_doc["units"]}
    unit = by_id.get(unit_id)
    if unit is None:
        return {
            "result": "refused",
            "unit_id": unit_id,
            "errors": [f"unknown unit_id {unit_id!r} in units.yaml"],
            "marks": [],
            "updated": False,
        }

    dep_errs = [
        f"prerequisite unit {dep!r} has status {by_id[dep]['status']!r}, must be 'done' or 'not_applicable'"
        for dep in unit["depends_on_units"]
        if not _is_dependency_satisfied(by_id[dep])
    ]
    if dep_errs:
        return {
            "result": "refused",
            "unit_id": unit_id,
            "kind": unit["kind"],
            "errors": dep_errs,
            "marks": [],
            "blocked_auxiliary_units": [],
            "updated": False,
        }

    kind = unit["kind"]
    errors: list[str] = []
    marks: list[dict[str, str]] = []
    blocked_auxiliary_units: list[dict[str, Any]] = []
    status_result = "passed"
    reason: str | None = None

    if kind == "auxiliary_data":
        if unit["status"] == "blocked":
            status_result = "refused"
            errors.append(
                f"unit {unit_id!r} is blocked ({unit.get('blocker')}): {unit.get('blocker_detail')}"
            )
        elif unit.get("disposition") not in _VALID_AUX_DISPOSITIONS:
            status_result = "refused"
            errors.append(f"unit {unit_id!r} has invalid disposition {unit.get('disposition')!r}")
    elif kind == "author_table":
        tid = unit["inputs"].get("table_id")
        acc_id = unit["inputs"].get("accession_id")
        res = check_data_entry(pdir, repo_root=repo_root, verify_sources=False, table_id=tid)
        if not res["passed"]:
            status_result = "not_checked" if res.get("not_checked") else "refused"
            reason = res.get("reason")
            errors.extend(res["errors"])
        elif acc_id is not None:
            data_doc = load_yaml_strict(pdir / "data.yaml", max_bytes=MAX_TRIAGE_YAML_BYTES, label="data.yaml")
            matched = any(
                isinstance(tbl, dict)
                and isinstance(tbl.get("source"), dict)
                and tbl["source"].get("kind") == "paper_named_repository"
                and tbl["source"].get("accession") == acc_id
                for tbl in data_doc.get("tables", [])
            )
            if not matched:
                status_result = "refused"
                errors.append(f"data.yaml does not contain a paper_named_repository table for accession {acc_id!r}")
    elif kind == "dataset_reanalysis":
        status_result, ds_errs = _check_dataset_unit(unit, pdir, repo_root=repo_root)
        errors.extend(ds_errs)
    elif kind in ("claims_slice", "supp_claims_slice", "citations"):
        entry, load_errs = _load_entry_docs_strict(pdir)
        if load_errs:
            status_result = "refused"
            errors.extend(load_errs)
        else:
            paper_doc = entry["paper"]
            if paper_doc.get("paper_id") != triage_doc["paper_id"]:
                errors.append(
                    f"paper.yaml paper_id {paper_doc.get('paper_id')!r} != triage.yaml {triage_doc['paper_id']!r}"
                )
            if paper_doc.get("kind") != triage_doc["paper_kind"]:
                errors.append(
                    f"paper.yaml kind {paper_doc.get('kind')!r} != triage.yaml {triage_doc['paper_kind']!r}"
                )
            if paper_doc.get("access_status") != triage_doc["access_status"]:
                errors.append(
                    f"paper.yaml access_status {paper_doc.get('access_status')!r} != triage.yaml {triage_doc['access_status']!r}"
                )

            if kind == "citations":
                if paper_doc.get("kind") != "review":
                    errors.append(f"citations unit requires paper_kind 'review', got {paper_doc.get('kind')!r}")
                claims_doc = entry["claims"]
                if claims_doc.get("claims"):
                    errors.append("review paper claims.yaml must have claims: []")
                if not claims_doc.get("citations"):
                    errors.append("review paper claims.yaml must contain >= 1 citation")
                errors.extend(validate_entry_docs(entry, repo_root=repo_root, strict_unresolved=True))
                if errors:
                    status_result = "refused"
            else:
                text, no_text_reason = _obtain_paper_text(
                    paper_doc,
                    text_file=Path(text_file) if text_file is not None else None,
                    fetch=fetch,
                    verify_licence=verify_licence,
                )
                raw_claims = entry["claims"].get("claims")
                claims_list = raw_claims if isinstance(raw_claims, list) else []
                slice_claims, cov_errs = _filter_claims_for_slice(unit, claims_list)
                errors.extend(cov_errs)
                fmt_errs, marks = _validate_slice_entry_format(
                    entry, slice_claims, text, repo_root=repo_root, unit=unit
                )
                for err_msg in fmt_errs:
                    if err_msg not in errors:
                        errors.append(err_msg)
                if errors:
                    status_result = "refused"
                elif text is None and slice_claims:
                    status_result = "not_checked"
                    reason = no_text_reason
    elif kind == "paper_check":
        from a4b import paper_check_v02

        for dep in unit["depends_on_units"]:
            dep_unit = by_id[dep]
            if dep_unit["kind"] == "auxiliary_data" and dep_unit["status"] == "blocked":
                blocked_auxiliary_units.append({
                    "unit_id": dep,
                    "accession_id": dep_unit.get("inputs", {}).get("accession_id"),
                    "disposition": dep_unit.get("disposition"),
                    "blocker": dep_unit.get("blocker"),
                    "blocker_detail": dep_unit.get("blocker_detail"),
                })
            if dep_unit["status"] == "done":
                errors.extend(_done_verification_errors(dep_unit, context="paper_check"))
                expected_digest = _compute_unit_artifact_digest(pdir, dep_unit, repo_root=repo_root)
                if dep_unit.get("last_check_digest") != expected_digest:
                    errors.append(
                        f"prerequisite unit {dep!r} has stale or tampered last_check_digest; re-run `a4b check-unit --unit {dep}`"
                    )
        if errors:
            status_result = "refused"
        else:
            cp_out = paper_check_v02.check_entry(
                pdir,
                text_file=Path(text_file) if text_file is not None else None,
                fetch=fetch,
                verify_licence=verify_licence,
            )
            marks = list(cp_out.get("marks") or [])
            if cp_out["result"] != "passed":
                status_result = "not_checked" if cp_out["result"] == "not checked" else "refused"
                reason = cp_out.get("reason")
                errors.extend(e["message"] for e in cp_out.get("errors") or [])
            elif os.path.lexists(pdir / "data.yaml"):
                d_res = check_data_entry(pdir, repo_root=repo_root, verify_sources=False)
                if not d_res["passed"]:
                    status_result = "refused"
                    errors.extend(d_res["errors"])
    else:
        status_result = "refused"
        errors.append(f"Unsupported unit kind {kind!r}")

    updated = False
    digest: str | None = None
    checked_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if status_result == "passed":
        digest = _compute_unit_artifact_digest(pdir, unit, repo_root=repo_root)

    if update_status:
        if status_result == "passed":
            if kind != "auxiliary_data":
                unit["status"] = "done"
                unit["blocker"] = None
                unit["blocker_detail"] = None
            unit["last_checked_at"] = checked_at
            unit["last_check_digest"] = digest
            _atomic_write_yaml(u_path, units_doc)
            updated = True
        elif status_result == "refused":
            if kind != "auxiliary_data" and unit["status"] != "blocked":
                unit["status"] = "in_progress"
            unit["last_checked_at"] = checked_at
            unit["last_check_digest"] = None
            changed = True
            while changed:
                changed = False
                for dep_target in units_doc["units"]:
                    if dep_target["status"] != "done":
                        continue
                    for dep_id in dep_target.get("depends_on_units", []):
                        if not _is_dependency_satisfied(by_id[dep_id]):
                            dep_target["status"] = "open"
                            dep_target["last_checked_at"] = None
                            dep_target["last_check_digest"] = None
                            changed = True
                            break
            post_errs = validate_work_units(units_doc, repo_root=repo_root)
            if post_errs:
                raise WorkUnitsValidationError(
                    "Refusing to write invalid units.yaml after status update:\n" + "\n".join(post_errs)
                )
            _atomic_write_yaml(u_path, units_doc)
            updated = True

    return {
        "result": status_result,
        "unit_id": unit_id,
        "kind": kind,
        "done_check": unit["done_check"],
        "errors": errors,
        "marks": marks,
        "blocked_auxiliary_units": blocked_auxiliary_units,
        "reason": reason,
        "last_check_digest": digest,
        "updated": updated,
    }


def check_units_dir(
    paper_dir: str | Path,
    *,
    units_file: str | Path | None = None,
    triage_file: str | Path | None = None,
    text_file: str | Path | None = None,
    fetch: bool = True,
    verify_licence: bool = False,
    verify_done: bool = True,
    allow_open_units: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Validate triage.yaml + units.yaml cross-consistency, verify any done digests, and summarize unit states."""
    pdir = Path(paper_dir)
    t_path = Path(triage_file) if triage_file is not None else (pdir / "triage.yaml")
    u_path = Path(units_file) if units_file is not None else (pdir / "units.yaml")

    try:
        triage_doc = load_yaml_strict(t_path, max_bytes=MAX_TRIAGE_YAML_BYTES, label="triage.yaml")
        units_doc = load_yaml_strict(u_path, max_bytes=MAX_WORK_UNITS_YAML_BYTES, label="units.yaml")
    except (FileNotFoundError, TriageError, OSError, ValueError) as exc:
        return {"result": "refused", "errors": [str(exc)], "unverified_units": [], "summary": None}

    errors = _verify_units_for_dir(
        pdir,
        units_doc,
        triage_doc,
        repo_root=repo_root,
        require_done_digests=True,
    )

    if not errors and (pdir / "paper.yaml").exists():
        try:
            paper_doc = load_yaml_strict(pdir / "paper.yaml", max_bytes=MAX_TEXT_FILE_BYTES, label="paper.yaml")
            if isinstance(paper_doc, dict):
                if paper_doc.get("paper_id") != triage_doc["paper_id"]:
                    errors.append(
                        f"paper.yaml paper_id {paper_doc.get('paper_id')!r} != triage.yaml {triage_doc['paper_id']!r}"
                    )
                if paper_doc.get("kind") != triage_doc["paper_kind"]:
                    errors.append(
                        f"paper.yaml kind {paper_doc.get('kind')!r} != triage.yaml {triage_doc['paper_kind']!r}"
                    )
        except (TriageError, OSError, ValueError) as exc:
            errors.append(str(exc))

    unverified_units: list[str] = []
    if not errors:
        for unit in units_doc["units"]:
            if unit["status"] != "done":
                continue
            expected_digest = _compute_unit_artifact_digest(pdir, unit, repo_root=repo_root)
            if unit.get("last_check_digest") != expected_digest:
                errors.append(
                    f"unit {unit['unit_id']!r} has stale or invalid last_check_digest; re-run `a4b check-unit --unit {unit['unit_id']}`"
                )
                continue
            if verify_done:
                res = check_unit(
                    pdir,
                    unit["unit_id"],
                    units_file=u_path,
                    triage_file=t_path,
                    text_file=text_file,
                    fetch=fetch,
                    verify_licence=verify_licence,
                    update_status=False,
                    repo_root=repo_root,
                )
                if res["result"] == "refused":
                    errors.extend(f"unit {unit['unit_id']}: {e}" for e in res["errors"])
                elif res["result"] != "passed":
                    unverified_units.append(unit["unit_id"])
                    detail = res.get("reason") or "; ".join(res.get("errors") or []) or f"status {res['result']}"
                    errors.append(
                        f"unit {unit['unit_id']} unverified ({res['result']}: {detail}); supply --text or enable fetch"
                    )

    summary = summarize_work_units(units_doc) if not errors else None
    if not errors and not allow_open_units:
        incomplete = summary["by_status"]["open"] + summary["by_status"]["in_progress"] + summary["by_status"]["blocked"]
        if incomplete > 0:
            errors.append(
                f"{incomplete} work unit(s) remain incomplete "
                f"(open={summary['open_units']}, in_progress={summary['in_progress_units']}, blocked={summary['blocked_units']})"
            )

    return {
        "result": "passed" if not errors else "refused",
        "errors": errors,
        "unverified_units": unverified_units,
        "summary": summary,
    }


def summarize_work_units(units_doc: dict[str, Any]) -> dict[str, Any]:
    """Summarize unit counts by status, blockers, and relay stages."""
    by_status = {"open": 0, "in_progress": 0, "done": 0, "blocked": 0, "not_applicable": 0}
    open_units: list[str] = []
    in_progress_units: list[str] = []
    done_units: list[str] = []
    blocked_units: list[dict[str, str | None]] = []
    not_applicable_units: list[str] = []
    stages: dict[str, str] = {}

    for u in units_doc.get("units", []):
        uid = u["unit_id"]
        st = u["status"]
        by_status[st] = by_status.get(st, 0) + 1
        stages[uid] = UNIT_KIND_TO_RELAY_STAGE.get(u["kind"], "SCOUT")
        if st == "open":
            open_units.append(uid)
        elif st == "in_progress":
            in_progress_units.append(uid)
        elif st == "done":
            done_units.append(uid)
        elif st == "blocked":
            blocker = u.get("blocker")
            blocked_units.append({
                "unit_id": uid,
                "kind": u["kind"],
                "disposition": u.get("disposition"),
                "blocker": blocker,
                "procedure_heading": BLOCKER_HEADING_TEXT.get(blocker) if blocker else None,
                "relay_outcome": BLOCKER_TO_RELAY_OUTCOME.get(blocker) if blocker else None,
                "desk_reason": BLOCKER_TO_DESK_REASON.get(blocker) if blocker else None,
                "blocker_detail": u.get("blocker_detail"),
            })
        elif st == "not_applicable":
            not_applicable_units.append(uid)

    return {
        "paper_id": units_doc.get("paper_id"),
        "paper_kind": units_doc.get("paper_kind"),
        "total_units": len(units_doc.get("units", [])),
        "by_status": by_status,
        "open_units": open_units,
        "in_progress_units": in_progress_units,
        "done_units": done_units,
        "blocked_units": blocked_units,
        "not_applicable_units": not_applicable_units,
        "relay_stages": stages,
    }
