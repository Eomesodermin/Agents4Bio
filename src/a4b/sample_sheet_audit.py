"""Second-agent sample-sheet (`samples.tsv`) audit schema validation and tally helpers."""

from __future__ import annotations

import functools
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any

import jsonschema
import yaml

from a4b._common import read_regular_file
from a4b.charset import scan_bytes, scan_parsed_values
from a4b.contributors import _entry_contributor_key, _normalise_contributor_name
from a4b.yaml_bounds import BoundedSafeLoader

SAMPLE_SHEET_AUDIT_SCHEMA_VERSION = "sample-sheet-audit-0.1"
SAMPLE_SHEET_AUDITS_DIRNAME = "sample_sheet_audits"
MAX_SAMPLE_SHEET_AUDIT_YAML_BYTES = 64 * 1024
MAX_SAMPLE_SHEET_BYTES = 8 * 1024 * 1024
MAX_AUX_YAML_BYTES = 256 * 1024
AUDIT_CHECK_FIELDS: tuple[str, ...] = (
    "arm_assignment",
    "replicate_unit",
    "donor_grouping",
    "covariates",
    "sex_concordance",
)
_SCHEMA_FILE = Path(__file__).with_name("sample_sheet_audit.schema.json")
_LOGIN_LOWER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?$")
_GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_DATASET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_NOREPLY_ID_RE = re.compile(r"^([1-9][0-9]*)\+([A-Za-z0-9-]+)@users\.noreply\.github\.com$", re.IGNORECASE)
_NOREPLY_LOGIN_RE = re.compile(r"^([A-Za-z0-9-]+)@users\.noreply\.github\.com$", re.IGNORECASE)
_PLACEHOLDER_GIT_NAMES = frozenset({"test", "tester", "fake", "contributor", "user", "unknown"})
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def parse_audit_filename(filename: str) -> tuple[str, str | None] | None:
    """Parse `<lowercase_login>.yaml` or `<lowercase_login>.<dataset_id>.yaml` into `(login, dataset_id)`."""
    if not filename.endswith(".yaml"):
        return None
    stem = filename[:-5]
    if "." in stem:
        login_part, ds_part = stem.split(".", 1)
        if "." in ds_part:
            return None
        if not _LOGIN_LOWER_RE.fullmatch(login_part) or not _DATASET_ID_RE.fullmatch(ds_part):
            return None
        return login_part, ds_part
    if not _LOGIN_LOWER_RE.fullmatch(stem):
        return None
    return stem, None


class SampleSheetAuditError(ValueError):
    """Raised when a sample-sheet audit receipt or its parent paper/sample sheet fails validation."""


class SelfAuditError(SampleSheetAuditError):
    """Raised when the paper, data, or dataset author attempts to audit their own sample sheet."""


@functools.cache
def _audit_validator() -> jsonschema.Draft202012Validator:
    schema = json.loads(_SCHEMA_FILE.read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


def _validate_schema(doc: Any) -> list[str]:
    errs = sorted(_audit_validator().iter_errors(doc), key=lambda e: list(e.path))
    out: list[str] = []
    for err in errs:
        loc = ".".join(str(p) for p in err.path) or "$"
        out.append(f"{loc}: {err.message}")
    return out


class _StrictAuditYamlLoader(BoundedSafeLoader):
    """Bounded SafeLoader that refuses duplicate mapping keys."""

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


def _read_yaml_bounded(path: Path, max_bytes: int, label: str) -> Any:
    try:
        raw = read_regular_file(path, max_bytes=max_bytes)
    except (ValueError, OSError) as exc:
        raise SampleSheetAuditError(f"{label}: {exc}") from exc
    char_errs = scan_bytes(label, raw)
    if char_errs:
        raise SampleSheetAuditError("; ".join(char_errs))
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_StrictAuditYamlLoader)
    except (UnicodeDecodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
        raise SampleSheetAuditError(f"{label}: {exc}") from exc
    val_errs = scan_parsed_values(doc, label)
    if val_errs:
        raise SampleSheetAuditError("; ".join(val_errs))
    return doc


def compute_samples_sha256(samples_path: str | Path) -> str:
    """Read a regular non-symlink `samples.tsv` file safely and return its lowercase SHA-256 hex digest."""
    path = Path(samples_path)
    try:
        raw = read_regular_file(path, max_bytes=MAX_SAMPLE_SHEET_BYTES)
    except (ValueError, OSError) as exc:
        raise SampleSheetAuditError(f"samples.tsv ({path}): {exc}") from exc
    return hashlib.sha256(raw).hexdigest()


def _extract_provenance_from_doc(
    doc: Any,
    label: str,
    logins: set[str],
    ids: set[int],
) -> None:
    if not isinstance(doc, dict):
        return
    prov = doc.get("provenance")
    if isinstance(prov, dict):
        login = _normalise_contributor_name(prov.get("contributor"), label)
        if login:
            logins.add(login.casefold())
        uid = prov.get("contributor_id")
        if isinstance(uid, int) and not isinstance(uid, bool):
            ids.add(uid)
    raw_author = doc.get("author")
    if isinstance(raw_author, str):
        login = _normalise_contributor_name(raw_author, label, field="author")
        if login:
            logins.add(login.casefold())


def _git_add_authors(path: Path, logins: set[str], ids: set[int], *, rev: str = "HEAD") -> None:
    """Extract GitHub author logins/IDs from first-parent add/modify commits of `path` in `rev`."""
    if not path.exists() or path.is_symlink():
        return
    try:
        proc = subprocess.run(
            ["git", "-C", str(path.parent), "log", "--first-parent", "--follow", "-M100%", "--format=%an%x00%ae", rev, "--", path.name],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return
    if proc.returncode != 0:
        return
    for line in proc.stdout.splitlines():
        if "\x00" not in line:
            continue
        an, ae = line.split("\x00", 1)
        an = an.strip()
        ae = ae.strip()
        if m := _NOREPLY_ID_RE.fullmatch(ae):
            ids.add(int(m.group(1)))
            logins.add(m.group(2).casefold())
        elif m := _NOREPLY_LOGIN_RE.fullmatch(ae):
            logins.add(m.group(1).casefold())
        if an and _GITHUB_LOGIN_RE.fullmatch(an) and an.casefold() not in _PLACEHOLDER_GIT_NAMES:
            logins.add(an.casefold())


def _audit_commit_rev(audit_path: Path, ds_dir: Path) -> str | None:
    """Return the clean first-parent commit SHA of `audit_path` if shared with `ds_dir`, else None."""
    if not audit_path.is_file() or audit_path.is_symlink() or not ds_dir.is_dir() or ds_dir.is_symlink():
        return None
    try:
        st = subprocess.run(
            ["git", "-C", str(audit_path.parent), "status", "--porcelain", "--", audit_path.name],
            capture_output=True, text=True, check=False, timeout=15,
        )
        if st.returncode != 0 or st.stdout.strip():
            return None
        lg = subprocess.run(
            ["git", "-C", str(audit_path.parent), "log", "--first-parent", "-n", "1", "--format=%H", "--", audit_path.name],
            capture_output=True, text=True, check=False, timeout=15,
        )
        sha = lg.stdout.strip()
        if lg.returncode != 0 or not _SHA_RE.fullmatch(sha):
            return None
        top_a = subprocess.run(
            ["git", "-C", str(audit_path.parent), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=False, timeout=15,
        )
        top_d = subprocess.run(
            ["git", "-C", str(ds_dir), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=False, timeout=15,
        )
        if top_a.returncode != 0 or top_d.returncode != 0 or top_a.stdout.strip() != top_d.stdout.strip():
            return None
        anc = subprocess.run(
            ["git", "-C", str(ds_dir), "merge-base", "--is-ancestor", sha, "HEAD"],
            capture_output=True, text=True, check=False, timeout=15,
        )
        if anc.returncode != 0:
            return None
        return sha
    except (OSError, subprocess.SubprocessError):
        return None


def _paper_experiment_dataset_ids(pdir: Path) -> set[str] | None:
    """Return dataset_ids listed in `pdir/experiments.yaml`, or None if `experiments.yaml` is absent."""
    exp_path = pdir / "experiments.yaml"
    if exp_path.is_symlink():
        raise SampleSheetAuditError(f"{exp_path}: must not be a symbolic link")
    if not exp_path.exists():
        return None
    exp_doc = _read_yaml_bounded(exp_path, MAX_AUX_YAML_BYTES, "experiments.yaml")
    if not isinstance(exp_doc, dict):
        raise SampleSheetAuditError(f"{exp_path}: must be a YAML mapping")
    experiments = exp_doc.get("experiments")
    if not isinstance(experiments, list):
        return set()
    ids: set[str] = set()
    for exp in experiments:
        if not isinstance(exp, dict):
            continue
        for ds in exp.get("datasets") or []:
            if isinstance(ds, dict):
                ds_id = ds.get("dataset_id")
                if isinstance(ds_id, str) and ds_id:
                    ids.add(ds_id)
    return ids


def _collect_original_authors(
    pdir: Path,
    dataset_id: str,
    datasets_root: Path | None,
    *,
    dataset_author: str | None = None,
    dataset_author_id: int | None = None,
    allow_stale: bool = False,
    audit_path: Path | None = None,
) -> tuple[dict[str, Any], set[str], set[int], set[str], set[int]]:
    paper_path = pdir / "paper.yaml"
    paper_doc = _read_yaml_bounded(paper_path, MAX_AUX_YAML_BYTES, "paper.yaml")
    if not isinstance(paper_doc, dict):
        raise SampleSheetAuditError(f"{paper_path}: must be a YAML mapping")

    logins: set[str] = set()
    ids: set[int] = set()
    later_logins: set[str] = set()
    later_ids: set[int] = set()
    paper_login = _entry_contributor_key(
        {"dir": str(pdir), "paper_id": paper_doc.get("paper_id") or pdir.name, "paper": paper_doc}
    )
    if not paper_login:
        raise SampleSheetAuditError(f"{paper_path}: provenance.contributor is required")
    logins.add(paper_login.casefold())

    aux_path = pdir / "data.yaml"
    if aux_path.is_symlink():
        raise SampleSheetAuditError(f"{aux_path}: must not be a symbolic link")
    if aux_path.exists():
        aux_doc = _read_yaml_bounded(aux_path, MAX_AUX_YAML_BYTES, "data.yaml")
        _extract_provenance_from_doc(aux_doc, "data.yaml", logins, ids)

    if datasets_root is not None:
        ds_dir = datasets_root / dataset_id
        if ds_dir.is_symlink():
            raise SampleSheetAuditError(f"{ds_dir}: must not be a symbolic link")
        if ds_dir.is_dir():
            audit_rev = _audit_commit_rev(audit_path, ds_dir) if (allow_stale and audit_path is not None) else None
            orig_rev = audit_rev if audit_rev is not None else "HEAD"
            sheet_names = {"samples.tsv"}
            manifest_path = ds_dir / "manifest.yaml"
            if manifest_path.is_symlink():
                raise SampleSheetAuditError(f"{manifest_path}: must not be a symbolic link")
            if manifest_path.exists():
                ydoc = _read_yaml_bounded(manifest_path, MAX_AUX_YAML_BYTES, f"{dataset_id}/manifest.yaml")
                _extract_provenance_from_doc(ydoc, f"{dataset_id}/manifest.yaml", logins, ids)
                _git_add_authors(manifest_path, logins, ids, rev=orig_rev)
                if audit_rev is not None:
                    _git_add_authors(manifest_path, later_logins, later_ids, rev=f"{audit_rev}..HEAD")
                if isinstance(ydoc, dict):
                    for src in ydoc.get("sources") or []:
                        if isinstance(src, dict) and src.get("kind") == "contributor_sample_sheet":
                            lname = src.get("local_name")
                            if (
                                isinstance(lname, str)
                                and lname
                                and not lname.startswith(("/", "\\"))
                                and "\\" not in lname
                                and ".." not in lname.split("/")
                            ):
                                sheet_names.add(lname)
            for sname in sorted(sheet_names):
                _git_add_authors(ds_dir / sname, logins, ids, rev=orig_rev)
                if audit_rev is not None:
                    _git_add_authors(ds_dir / sname, later_logins, later_ids, rev=f"{audit_rev}..HEAD")

    if dataset_author is not None:
        norm = _normalise_contributor_name(dataset_author, "dataset_author", field="dataset_author")
        if norm:
            logins.add(norm.casefold())
    if dataset_author_id is not None:
        if isinstance(dataset_author_id, bool) or not isinstance(dataset_author_id, int) or dataset_author_id < 1:
            raise SampleSheetAuditError(f"dataset_author_id must be a positive integer, got {dataset_author_id!r}")
        ids.add(dataset_author_id)

    return paper_doc, logins, ids, later_logins, later_ids


def _resolve_default_datasets_root(pdir: Path, datasets_root: str | Path | None) -> tuple[Path | None, bool]:
    if datasets_root is not None:
        return Path(datasets_root), True
    resolved = pdir.resolve()
    if len(resolved.parents) >= 3 and resolved.parent.parent.name == "papers":
        candidate = resolved.parent.parent.parent / "datasets"
        if candidate.is_dir() and not candidate.is_symlink():
            return candidate, False
    return None, False


def _verify_samples_hash(
    doc: dict[str, Any],
    pdir: Path,
    ds_root: Path | None,
    explicit_ds_root: bool,
    samples_path: str | Path | None,
    problems: list[str],
    label: str,
    *,
    allow_stale: bool = False,
) -> str | None:
    """Check `samples_sha256` against explicit `samples_path` and `ds_root`. Returns stale reason if stale, else None."""
    expected_sha = doc["samples_sha256"]
    dataset_id = doc["dataset_id"]
    stale_reason: str | None = None

    if samples_path is not None:
        actual_sha = compute_samples_sha256(samples_path)
        if actual_sha != expected_sha:
            problems.append(
                f"{label}: samples_sha256 mismatch for {samples_path}: "
                f"expected {expected_sha}, got {actual_sha}"
            )
    if ds_root is not None:
        ds_dir = ds_root / dataset_id
        if ds_dir.is_symlink():
            problems.append(f"{label}: dataset directory {ds_dir} must not be a symbolic link")
            return stale_reason
        if not ds_dir.is_dir():
            if explicit_ds_root:
                msg = f"{label}: dataset directory not found: {ds_dir}"
                if allow_stale:
                    stale_reason = stale_reason or msg
                else:
                    problems.append(msg)
            else:
                stale_reason = stale_reason or f"{label}: dataset directory not found: {ds_dir}"
            return stale_reason

        checked_any = False
        manifest_path = ds_dir / "manifest.yaml"
        sample_sheet_names: list[str] = []
        if manifest_path.is_symlink():
            problems.append(f"{label}: manifest.yaml ({manifest_path}) must not be a symbolic link")
            return stale_reason
        if manifest_path.is_file():
            try:
                manifest = _read_yaml_bounded(manifest_path, MAX_AUX_YAML_BYTES, f"{dataset_id}/manifest.yaml")
            except SampleSheetAuditError as exc:
                problems.append(str(exc))
                return stale_reason
            if isinstance(manifest, dict):
                for src in manifest.get("sources") or []:
                    if isinstance(src, dict) and src.get("kind") == "contributor_sample_sheet":
                        lname = src.get("local_name")
                        if isinstance(lname, str) and lname:
                            sample_sheet_names.append(lname)
                            pinned_sha = src.get("sha256")
                            if isinstance(pinned_sha, str) and pinned_sha != expected_sha:
                                msg = (
                                    f"{label}: samples_sha256 {expected_sha} does not match manifest.yaml "
                                    f"pinned sha256 {pinned_sha} for {lname}"
                                )
                                if allow_stale:
                                    stale_reason = stale_reason or msg
                                else:
                                    problems.append(msg)
                            checked_any = True

        for rel_name in sample_sheet_names or ["samples.tsv"]:
            candidate = ds_dir / rel_name
            if candidate.is_symlink():
                problems.append(f"{label}: sample sheet {candidate} must not be a symbolic link")
                checked_any = True
                continue
            if candidate.exists():
                actual_sha = compute_samples_sha256(candidate)
                if actual_sha != expected_sha:
                    msg = (
                        f"{label}: samples_sha256 mismatch for {candidate}: "
                        f"expected {expected_sha}, got {actual_sha}"
                    )
                    if allow_stale:
                        stale_reason = stale_reason or msg
                    else:
                        problems.append(msg)
                checked_any = True
            else:
                msg = f"{label}: sample sheet not found at {candidate}"
                if allow_stale:
                    stale_reason = stale_reason or msg
                else:
                    problems.append(msg)
                checked_any = True

        if not checked_any:
            msg = f"{label}: no samples.tsv found under {ds_dir}"
            if allow_stale:
                stale_reason = stale_reason or msg
            else:
                problems.append(msg)

    return stale_reason


def _format_discrepancies(discrepancies: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in discrepancies[:5]:
        field = item.get("field", "?")
        sid = item.get("sample_id")
        prefix = f"{field}[{sid}]" if sid else str(field)
        parts.append(f"{prefix}: expected {item.get('expected')!r}, observed {item.get('observed')!r} ({item.get('note')})")
    if len(discrepancies) > 5:
        parts.append(f"+{len(discrepancies) - 5} more")
    return "; ".join(parts)


def _inspect_audit_file(
    paper_dir: str | Path,
    audit_path: str | Path,
    *,
    samples_path: str | Path | None = None,
    datasets_root: str | Path | None = None,
    dataset_author: str | None = None,
    dataset_author_id: int | None = None,
    require_pass: bool = True,
    allow_stale: bool = False,
) -> tuple[dict[str, Any] | None, list[str], bool, str | None]:
    pdir = Path(paper_dir)
    apath = Path(audit_path)
    label = f"{SAMPLE_SHEET_AUDITS_DIRNAME}/{apath.name}"
    problems: list[str] = []
    is_self_audit = False
    stale_reason: str | None = None

    if pdir.is_symlink() or not pdir.is_dir():
        return None, [f"{pdir}: paper_dir must be a regular directory"], False, None
    if apath.parent.is_symlink():
        return None, [f"{apath.parent}: {SAMPLE_SHEET_AUDITS_DIRNAME} directory must not be a symbolic link"], False, None

    parsed_name = parse_audit_filename(apath.name)
    if parsed_name is None:
        problems.append(f"{label}: filename must be <lowercase_login>.yaml or <lowercase_login>.<dataset_id>.yaml")
        stem_login, stem_dataset = apath.stem, None
    else:
        stem_login, stem_dataset = parsed_name

    try:
        doc = _read_yaml_bounded(apath, MAX_SAMPLE_SHEET_AUDIT_YAML_BYTES, label)
    except SampleSheetAuditError as exc:
        return None, [str(exc)], False, None

    schema_errs = _validate_schema(doc)
    if schema_errs:
        problems.extend(f"{label} {e}" for e in schema_errs)
        return None, problems, False, None

    if doc["paper_id"] != pdir.name and pdir.name.startswith("PMC"):
        problems.append(f"{label}: paper_id {doc['paper_id']!r} does not match folder name {pdir.name!r}")

    if stem_dataset is not None and stem_dataset != doc["dataset_id"]:
        problems.append(
            f"{label}: filename dataset_id {stem_dataset!r} does not match doc dataset_id {doc['dataset_id']!r}"
        )

    prov = doc["provenance"]
    raw_contrib = prov["contributor"]
    norm_contrib = _normalise_contributor_name(raw_contrib, label, field="provenance.contributor")
    if norm_contrib is None or norm_contrib != raw_contrib or not _GITHUB_LOGIN_RE.fullmatch(norm_contrib):
        problems.append(f"{label}: provenance.contributor {raw_contrib!r} is not a normalized GitHub login")
    elif norm_contrib.casefold() != stem_login:
        problems.append(f"{label}: provenance.contributor {norm_contrib!r} does not match filename {stem_login!r}")

    unlinked_reason: str | None = None
    try:
        exp_ds_ids = _paper_experiment_dataset_ids(pdir)
    except SampleSheetAuditError as exc:
        problems.append(str(exc))
    else:
        if exp_ds_ids is not None and doc["dataset_id"] not in exp_ds_ids:
            msg = f"{label}: dataset_id {doc['dataset_id']!r} is not listed in experiments.yaml"
            if allow_stale:
                unlinked_reason = msg
            else:
                problems.append(msg)

    later_edit_reason: str | None = None
    ds_root, explicit_ds_root = _resolve_default_datasets_root(pdir, datasets_root)
    try:
        paper_doc, orig_logins, orig_ids, later_logins, later_ids = _collect_original_authors(
            pdir,
            doc["dataset_id"],
            ds_root,
            dataset_author=dataset_author,
            dataset_author_id=dataset_author_id,
            allow_stale=allow_stale,
            audit_path=apath,
        )
    except SampleSheetAuditError as exc:
        problems.append(str(exc))
    else:
        paper_id_doc = paper_doc.get("paper_id")
        if isinstance(paper_id_doc, str) and paper_id_doc != doc["paper_id"]:
            problems.append(f"{label}: paper_id {doc['paper_id']!r} does not match paper.yaml paper_id {paper_id_doc!r}")
        if norm_contrib is not None and norm_contrib.casefold() in orig_logins:
            is_self_audit = True
            problems.append(
                f"{label}: self-audit refused; contributor {norm_contrib!r} matches original paper/dataset author"
            )
        uid = prov.get("contributor_id")
        if isinstance(uid, int) and not isinstance(uid, bool) and uid in orig_ids:
            is_self_audit = True
            problems.append(
                f"{label}: self-audit refused; contributor_id {uid} matches original paper/dataset author"
            )
        if allow_stale and not is_self_audit and (
            (norm_contrib is not None and norm_contrib.casefold() in later_logins)
            or (isinstance(uid, int) and not isinstance(uid, bool) and uid in later_ids)
        ):
            later_edit_reason = f"{label}: dataset was modified by auditor {norm_contrib!r} after audit was added"

    try:
        stale_reason = _verify_samples_hash(
            doc,
            pdir,
            ds_root,
            explicit_ds_root,
            samples_path,
            problems,
            label,
            allow_stale=allow_stale,
        )
    except SampleSheetAuditError as exc:
        problems.append(str(exc))
    if unlinked_reason is not None and stale_reason is None:
        stale_reason = unlinked_reason
    if later_edit_reason is not None and stale_reason is None:
        stale_reason = later_edit_reason

    checks = doc["checks"]
    substantive_checks = [
        k
        for k in AUDIT_CHECK_FIELDS
        if checks[k]["status"] != "not_applicable"
        and (
            (
                isinstance(checks[k].get("n_checked"), int)
                and not isinstance(checks[k].get("n_checked"), bool)
                and checks[k]["n_checked"] >= 1
            )
            or (isinstance(checks[k].get("note"), str) and bool(checks[k]["note"].strip()))
        )
    ]
    if not substantive_checks:
        problems.append(
            f"{label}: audit must include at least one non-'not_applicable' check with evidence (n_checked >= 1 or note)"
        )

    failed_checks = [k for k in AUDIT_CHECK_FIELDS if checks[k]["status"] == "fail"]
    verdict = doc["verdict"]
    discrepancies = doc["discrepancies"]
    if verdict == "pass":
        if failed_checks:
            problems.append(
                f"{label}: verdict is 'pass' but check(s) {failed_checks} have status 'fail'"
            )
        if discrepancies:
            problems.append(f"{label}: verdict is 'pass' but discrepancies list is non-empty")
    elif verdict == "fail":
        if not discrepancies:
            problems.append(f"{label}: verdict is 'fail' with empty discrepancies list")
        elif require_pass:
            problems.append(
                f"{label}: sample-sheet audit failed for {doc['dataset_id']}: {_format_discrepancies(discrepancies)}"
            )

    return doc, problems, is_self_audit, stale_reason


def check_sample_sheet_audit(
    paper_dir: str | Path,
    audit_path: str | Path,
    *,
    samples_path: str | Path | None = None,
    datasets_root: str | Path | None = None,
    dataset_author: str | None = None,
    dataset_author_id: int | None = None,
    require_pass: bool = True,
) -> list[str]:
    """Validate a `sample_sheet_audits/<login>.yaml` receipt and return error messages (empty means passed)."""
    _, problems, _, _ = _inspect_audit_file(
        paper_dir,
        audit_path,
        samples_path=samples_path,
        datasets_root=datasets_root,
        dataset_author=dataset_author,
        dataset_author_id=dataset_author_id,
        require_pass=require_pass,
        allow_stale=False,
    )
    return problems


def validate_sample_sheet_audit(
    paper_dir: str | Path,
    audit_path: str | Path,
    *,
    samples_path: str | Path | None = None,
    datasets_root: str | Path | None = None,
    dataset_author: str | None = None,
    dataset_author_id: int | None = None,
    require_pass: bool = True,
) -> dict[str, Any]:
    """Validate a `sample_sheet_audits/<login>.yaml` receipt, raising loudly on any failure."""
    doc, problems, is_self_audit, _ = _inspect_audit_file(
        paper_dir,
        audit_path,
        samples_path=samples_path,
        datasets_root=datasets_root,
        dataset_author=dataset_author,
        dataset_author_id=dataset_author_id,
        require_pass=require_pass,
        allow_stale=False,
    )
    if problems:
        msg = "; ".join(problems)
        if is_self_audit:
            raise SelfAuditError(msg)
        raise SampleSheetAuditError(msg)
    assert doc is not None
    return doc


def validate_paper_sample_sheet_audits(
    paper_dir: str | Path,
    *,
    datasets_root: str | Path | None = None,
    require_pass: bool = True,
    allow_stale: bool = True,
) -> list[str]:
    """Validate all `sample_sheet_audits/*.yaml` files inside `paper_dir`, returning error messages."""
    pdir = Path(paper_dir)
    adir = pdir / SAMPLE_SHEET_AUDITS_DIRNAME
    if not adir.exists() and not adir.is_symlink():
        return []
    if adir.is_symlink() or not adir.is_dir():
        return [f"{SAMPLE_SHEET_AUDITS_DIRNAME}: must be a regular directory"]

    problems: list[str] = []
    seen_stems: set[str] = set()
    seen_uid_datasets: set[tuple[int, str]] = set()
    seen_login_datasets: set[tuple[str, str]] = set()
    for child in sorted(adir.iterdir()):
        mode = os.lstat(child).st_mode
        if stat.S_ISLNK(mode):
            problems.append(f"{SAMPLE_SHEET_AUDITS_DIRNAME}/{child.name}: must not be a symbolic link")
            continue
        if stat.S_ISDIR(mode):
            problems.append(f"{SAMPLE_SHEET_AUDITS_DIRNAME}/{child.name}: is a directory, not a .yaml file")
            continue
        if not stat.S_ISREG(mode):
            problems.append(f"{SAMPLE_SHEET_AUDITS_DIRNAME}/{child.name}: must be a regular file")
            continue
        if child.suffix != ".yaml":
            problems.append(f"{SAMPLE_SHEET_AUDITS_DIRNAME}/{child.name}: only .yaml files are permitted")
            continue
        stem_cf = child.stem.casefold()
        if stem_cf in seen_stems:
            problems.append(f"{SAMPLE_SHEET_AUDITS_DIRNAME}/{child.name}: case-colliding auditor filename")
            continue
        seen_stems.add(stem_cf)
        doc, file_problems, _, _ = _inspect_audit_file(
            pdir,
            child,
            datasets_root=datasets_root,
            require_pass=require_pass,
            allow_stale=allow_stale,
        )
        problems.extend(file_problems)
        if doc is not None:
            ds_id = doc["dataset_id"]
            login_cf = str(doc["provenance"]["contributor"]).casefold()
            if (login_cf, ds_id) in seen_login_datasets:
                problems.append(
                    f"{SAMPLE_SHEET_AUDITS_DIRNAME}/{child.name}: duplicate audit for contributor {login_cf!r} and dataset {ds_id!r}"
                )
            seen_login_datasets.add((login_cf, ds_id))
            uid = doc["provenance"].get("contributor_id")
            if isinstance(uid, int) and not isinstance(uid, bool):
                if (uid, ds_id) in seen_uid_datasets:
                    problems.append(
                        f"{SAMPLE_SHEET_AUDITS_DIRNAME}/{child.name}: duplicate contributor_id {uid} for dataset {ds_id!r}"
                    )
                seen_uid_datasets.add((uid, ds_id))
    return problems


def count_sample_sheet_audits_by_login(
    papers_root: str | Path,
    dirs: set[Path],
    *,
    datasets_root: str | Path | None = None,
    stale_audits: list[dict[str, str]] | None = None,
) -> dict[str, tuple[str, int]]:
    """Count validated fresh passing sample-sheet audits per casefolded provenance.contributor.

    `dirs` are resolved paper folders under `papers_root`. Raises `SampleSheetAuditError`
    if any audit directory or receipt is malformed, self-audited, duplicate, or fails.
    Stale or unlinked audits (whose `samples_sha256` no longer matches `datasets/<id>/samples.tsv`
    or whose `dataset_id` is no longer listed in `experiments.yaml`) are skipped from the fresh
    count, recorded in `stale_audits` when provided, and logged to stderr.
    """
    root = Path(papers_root)
    resolved_root = root.resolve()
    counts: dict[str, tuple[str, int]] = {}
    candidates = sorted(
        pdir
        for pdir in dirs
        if pdir.parent.parent.resolve() == resolved_root
        and (
            (pdir / SAMPLE_SHEET_AUDITS_DIRNAME).exists()
            or (pdir / SAMPLE_SHEET_AUDITS_DIRNAME).is_symlink()
        )
    )
    for pdir in candidates:
        errs = validate_paper_sample_sheet_audits(pdir, datasets_root=datasets_root, require_pass=True, allow_stale=True)
        if errs:
            raise SampleSheetAuditError(f"{pdir}: sample-sheet audit validation failed: {'; '.join(errs)}")
        adir = pdir / SAMPLE_SHEET_AUDITS_DIRNAME
        for apath in sorted(adir.glob("*.yaml")):
            doc, file_errs, _, stale_reason = _inspect_audit_file(
                pdir,
                apath,
                datasets_root=datasets_root,
                require_pass=True,
                allow_stale=True,
            )
            if file_errs or doc is None:
                raise SampleSheetAuditError(f"{apath}: sample-sheet audit validation failed: {'; '.join(file_errs)}")
            login = _normalise_contributor_name(
                doc["provenance"]["contributor"],
                str(apath),
                field="provenance.contributor",
            )
            if login is None:
                raise SampleSheetAuditError(f"{apath}: provenance.contributor is empty")
            if stale_reason is not None:
                print(f"note: skipping stale sample-sheet audit {apath}: {stale_reason}", file=sys.stderr)
                if stale_audits is not None:
                    stale_audits.append(
                        {
                            "paper_id": str(doc["paper_id"]),
                            "path": str(apath),
                            "dataset_id": str(doc["dataset_id"]),
                            "contributor": login,
                            "reason": stale_reason,
                        }
                    )
                continue
            name, n = counts.get(login.casefold(), (login, 0))
            counts[login.casefold()] = (name, n + 1)
    return counts
