"""Second-agent reviews of a sample of another contributor's claims (KAN-216)."""

from __future__ import annotations

import datetime
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import yaml

from a4b.data_tables import (
    MAX_CLAIMS_YAML_BYTES,
    _read_regular_file_bounded,
    _safe_load_no_aliases,
    _validate_json_schema,
)
from a4b.grounding import check_quote_grounding
from a4b.paper_text import fetch_open_access_text
from a4b.registry import find_repo_root
from a4b.site import _entry_contributor_key

REVIEW_SAMPLE_SIZE = 10
REVIEW_MIN_CHECKED = 20
MAX_REVIEW_YAML_BYTES = 32 * 1024
MAX_PAPER_YAML_BYTES = 64 * 1024
MAX_DATA_YAML_BYTES = 256 * 1024
VERDICTS = ("agrees", "different_form", "conflicts", "cannot_check")
QUOTED_VERDICTS = ("agrees", "different_form", "conflicts")


class ReviewError(ValueError):
    """A review file or the entry it belongs to cannot be read."""


def review_sample(paper_id: str, reviewer_id: int, claim_ids: list[str]) -> list[str]:
    ordered = sorted(claim_ids, key=lambda c: hashlib.sha256(f"{paper_id}:{reviewer_id}:{c}".encode()).hexdigest())
    return ordered[: min(REVIEW_SAMPLE_SIZE, len(ordered))]


_FLIPS = (("direction", {"increase": "decrease", "decrease": "increase"}),
          ("significance", {"significant": "not_significant", "not_significant": "significant"}))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def planted_check(paper_id: str, reviewer_id: int, claims: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A copy of one claim with its direction (else significance) flipped and an unused claim_id, or None."""
    for field, flip in _FLIPS:
        candidates = [c for c in claims if isinstance(c, dict) and c.get(field) in flip]
        if candidates:
            break
    else:
        return None
    chosen = min(candidates, key=lambda c: _digest(f"plant:{paper_id}:{reviewer_id}:{c['claim_id']}"))
    ids = {c.get("claim_id") for c in claims if isinstance(c, dict)}
    numbers = [int(m.group(1)) for i in ids if isinstance(i, str) and (m := re.fullmatch(re.escape(paper_id) + r"\.c(\d{2})", i))]
    if numbers and max(numbers) < 99:
        new_id = f"{paper_id}.c{max(numbers) + 1:02d}"
    else:
        new_id = f"{paper_id}.c" + _digest(f"plant-id:{paper_id}:{reviewer_id}")[:4]
    assert new_id not in ids, f"planted id {new_id} collides with a claim id"
    return {**chosen, "claim_id": new_id, field: flip[chosen[field]]}


def review_task(paper_id: str, reviewer_id: int, claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The sampled claims plus the planted one, mixed in a fixed order."""
    by_id = {c["claim_id"]: c for c in claims if isinstance(c, dict)}
    task = [by_id[i] for i in review_sample(paper_id, reviewer_id, list(by_id))]
    plant = planted_check(paper_id, reviewer_id, claims)
    if plant:
        task.append(plant)
    return sorted(task, key=lambda c: _digest(f"order:{paper_id}:{reviewer_id}:{c['claim_id']}"))


def _load_yaml(path: Path, max_bytes: int) -> tuple[bytes, Any]:
    try:
        raw = _read_regular_file_bounded(path, max_bytes, path.name)
        return raw, _safe_load_no_aliases(raw.decode("utf-8"))
    except (ValueError, OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        raise ReviewError(f"{path}: {exc}") from exc


def _schema() -> dict[str, Any]:
    path = find_repo_root() / "schema" / "review_v0.1" / "review.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


def claim_ids_of(claims_doc: Any) -> list[str]:
    claims = claims_doc.get("claims") if isinstance(claims_doc, dict) else None
    if not isinstance(claims, list):
        raise ReviewError("claims.yaml has no claims list")
    ids = [c.get("claim_id") for c in claims if isinstance(c, dict)]
    if not claims:
        raise ReviewError("claims.yaml has an empty claims list; there is nothing to review")
    if not ids or not all(isinstance(i, str) and i for i in ids):
        raise ReviewError("claims.yaml has a claim without a claim_id")
    return list(dict.fromkeys(ids))


def data_evidence(paper_dir: Path, real_ids: set[str]) -> dict[str, list[dict[str, Any]]]:
    """For each claim linked to a table in data.yaml, the table, source, columns and cited rows the reviewer judges."""
    path = Path(paper_dir) / "data.yaml"
    if not path.exists():
        return {}
    _, data = _load_yaml(path, MAX_DATA_YAML_BYTES)
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        for tbl in data.get("tables", []):
            src, cols = tbl["source"], tbl["columns"]
            for ce in tbl["claim_evidence"]:
                if ce["claim_id"] not in real_ids:
                    continue
                out.setdefault(ce["claim_id"], []).append({
                    "table_id": tbl["table_id"],
                    "file": src["supplement_filename"] or src["archive_member"] or src["accession"],
                    "sheet": src["sheet"],
                    "cell_range": src["cell_range"],
                    "columns": {k: cols[k] for k in ("feature", "effect_value", "p_value", "p_adjust")},
                    "row": {k: ce[k] for k in ("source_row_index", "feature_label", "effect_value", "p_value", "p_adjust")},
                })
    except (KeyError, TypeError, AttributeError) as exc:
        raise ReviewError(f"{path}: malformed tables ({type(exc).__name__}: {exc})") from exc
    return out


def sample_claims(paper_dir: Path, reviewer_id: int) -> list[dict[str, Any]]:
    """The claims `reviewer_id` must check in `paper_dir`, in sample order."""
    _, doc = _load_yaml(Path(paper_dir) / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
    claim_ids_of(doc)
    evidence = data_evidence(Path(paper_dir), set(claim_ids_of(doc)))
    return [{**c, "data": evidence[c["claim_id"]]} if c["claim_id"] in evidence else c
            for c in review_task(Path(paper_dir).resolve().name, reviewer_id, doc["claims"])]


def _paper_contributor(paper_dir: Path) -> tuple[str, int | None]:
    """The paper's contributor login, and their numeric id when data.yaml records one."""
    _, paper = _load_yaml(paper_dir / "paper.yaml", MAX_PAPER_YAML_BYTES)
    prov = paper.get("provenance") if isinstance(paper, dict) else None
    login = prov.get("contributor") if isinstance(prov, dict) else None
    login = login.strip() if isinstance(login, str) else None
    if not login:
        raise ReviewError(f"{paper_dir / 'paper.yaml'}: no provenance.contributor")
    cid = None
    if (paper_dir / "data.yaml").exists():
        _, data = _load_yaml(paper_dir / "data.yaml", MAX_DATA_YAML_BYTES)
        dprov = data.get("provenance") if isinstance(data, dict) else None
        value = dprov.get("contributor_id") if isinstance(dprov, dict) else None
        if isinstance(value, int) and not isinstance(value, bool):
            cid = value
    return login, cid


def check_review(
    paper_dir: Path,
    review_path: Path,
    *,
    contributor_id: int | None = None,
    verify_quotes: bool = False,
    paper_text: str | None = None,
) -> list[str]:
    """Problems with a review file; an empty list means it passes.

    paper.yaml and claims.yaml hold the contributor's login but no numeric id, so the id comparison uses
    `contributor_id` (the gate looks it up) or data.yaml's provenance.contributor_id; the login comparison always runs.
    With `verify_quotes`, every quote must appear in `paper_text`, fetched from Europe PMC when not given.
    """
    paper_dir, review_path = Path(paper_dir), Path(review_path)
    try:
        _, doc = _load_yaml(review_path, MAX_REVIEW_YAML_BYTES)
    except ReviewError as exc:
        return [str(exc)]
    problems = [f"review {e}" for e in _validate_json_schema(doc, _schema())]
    if problems:
        return problems
    problems = _semantic_problems(paper_dir, review_path, doc, contributor_id)
    if verify_quotes and not problems:
        text = paper_text if paper_text is not None else fetch_open_access_text(doc["paper_id"], None)[0]
        for v in doc["verdicts"]:
            if v["verdict"] in QUOTED_VERDICTS and not check_quote_grounding(v["quote"], text):
                problems.append(f"quote for {v['claim_id']} is not found in the paper text")
    return problems


def _semantic_problems(paper_dir: Path, review_path: Path, doc: dict[str, Any], contributor_id: int | None) -> list[str]:
    """The checks a JSON schema cannot make, for a review that already passed it."""
    problems: list[str] = []
    prov = doc["provenance"]
    try:
        datetime.date.fromisoformat(prov["reviewed_at"])
    except ValueError:
        problems.append(f"reviewed_at {prov['reviewed_at']!r} is not a calendar date")
    if review_path.resolve().parent != (paper_dir / "reviews").resolve():
        problems.append(f"review file must be in {paper_dir.name}/reviews/, not {review_path.resolve().parent.name}/")
    if doc["paper_id"] != paper_dir.resolve().name:
        problems.append(f"paper_id {doc['paper_id']!r} does not match folder {paper_dir.resolve().name!r}")
    if review_path.name != prov["reviewer"].lower() + ".yaml":
        problems.append(f"file name {review_path.name!r} must be {prov['reviewer'].lower() + '.yaml'!r}")

    try:
        claims_raw, claims_doc = _load_yaml(paper_dir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
        login, data_id = _paper_contributor(paper_dir)
        sample_pool = claim_ids_of(claims_doc)
    except ReviewError as exc:
        return [*problems, str(exc)]
    if doc["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest():
        problems.append("claims_sha256 does not match the claims.yaml in the folder")

    known_ids = {i for i in (contributor_id, data_id) if i is not None}
    if prov["reviewer"].lower() == login.lower():
        problems.append(f"reviewer {prov['reviewer']!r} is the paper's contributor")
    if prov["reviewer_id"] in known_ids:
        problems.append(f"reviewer_id {prov['reviewer_id']} is the paper's contributor")

    given = [v["claim_id"] for v in doc["verdicts"]]
    for cid in sorted({c for c in given if given.count(c) > 1}):
        problems.append(f"claim_id {cid!r} appears more than once")
    want = [c["claim_id"] for c in review_task(doc["paper_id"], prov["reviewer_id"], claims_doc["claims"])]
    if set(given) != set(want):
        problems.append(
            f"verdicts must cover exactly the sample: missing {sorted(set(want) - set(given))}, "
            f"extra {sorted(set(given) - set(want))}"
        )

    try:
        backed = data_evidence(paper_dir, set(sample_pool))
    except ReviewError as exc:
        return [*problems, str(exc)]
    for v in doc["verdicts"]:
        cid = v["claim_id"]
        if cid in backed and "data_supports" not in v:
            problems.append(f"{cid}: data_supports is required for a claim backed by a table")
        if cid not in backed and "data_supports" in v:
            problems.append(f"{cid}: data_supports is only for claims backed by a table")
    return problems


def contributor_claim_agreement(
    papers_root: Path,
    *,
    stale_reviews: list[dict[str, str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Verdict counts per contributor over every review file under `papers_root`.

    Contributors are keyed by the casefolded provenance.contributor login, as `site.contributor_points` groups them.
    A review whose claims_sha256 no longer matches the folder, or whose paper names no contributor, is left out of
    the counts and appended to `stale_reviews` as {"path", "reason"}. A malformed review, or one that fails the
    checks `check_review` makes (duplicate or out-of-sample claim ids, self-review, wrong paper id or file name),
    raises ReviewError.
    """
    skipped = stale_reviews if stale_reviews is not None else []
    out: dict[str, dict[str, Any]] = {}
    for path in sorted(Path(papers_root).glob("*/*/reviews/*.yaml")):
        _, doc = _load_yaml(path, MAX_REVIEW_YAML_BYTES)
        errs = _validate_json_schema(doc, _schema())
        if errs:
            raise ReviewError(f"{path}: " + "; ".join(errs))
        paper_dir = path.parent.parent
        claims_raw, claims_doc = _load_yaml(paper_dir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
        if doc["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest():
            skipped.append({"path": str(path), "reason": "claims.yaml changed after the review"})
            continue
        real_ids = set(claim_ids_of(claims_doc))
        backed = data_evidence(paper_dir, real_ids)
        _, paper = _load_yaml(paper_dir / "paper.yaml", MAX_PAPER_YAML_BYTES)
        if not isinstance(paper, dict):
            raise ReviewError(f"{paper_dir / 'paper.yaml'}: not a mapping")
        try:
            login = _entry_contributor_key({"dir": str(paper_dir), "paper_id": paper_dir.name, "paper": paper})
        except ValueError as exc:
            raise ReviewError(str(exc)) from exc
        if login is None:
            skipped.append({"path": str(path), "reason": "paper.yaml names no contributor"})
            continue
        problems = _semantic_problems(paper_dir, path, doc, None)
        if problems:
            raise ReviewError(f"{path}: " + "; ".join(problems))
        row = out.setdefault(login.casefold(), {"login": login, "checked": 0, "agrees": 0, "different_form": 0,
                                                "overclaim": 0, "conflicts": 0, "cannot_check": 0,
                                                "data_checked": 0, "data_unsupported": 0})
        for v in doc["verdicts"]:
            if v["claim_id"] not in real_ids:
                continue
            row[v["verdict"]] += 1
            if v["verdict"] != "cannot_check":
                row["checked"] += 1
            if v.get("overclaim"):
                row["overclaim"] += 1
            if v["claim_id"] in backed and v.get("data_supports") in ("yes", "no"):
                row["data_checked"] += 1
                row["data_unsupported"] += v["data_supports"] == "no"
    return dict(sorted(out.items()))


def reviewer_plant_record(
    papers_root: Path,
    *,
    stale_reviews: list[dict[str, str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Planted claims each reviewer was given and how many they marked `conflicts`, keyed by lower-cased login.

    A review whose claims_sha256 no longer matches the folder is appended to `stale_reviews` and not counted.
    A malformed review raises ReviewError.
    """
    skipped = stale_reviews if stale_reviews is not None else []
    out: dict[str, dict[str, Any]] = {}
    for path in sorted(Path(papers_root).glob("*/*/reviews/*.yaml")):
        _, doc = _load_yaml(path, MAX_REVIEW_YAML_BYTES)
        errs = _validate_json_schema(doc, _schema())
        if errs:
            raise ReviewError(f"{path}: " + "; ".join(errs))
        paper_dir = path.parent.parent
        claims_raw, claims_doc = _load_yaml(paper_dir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
        if doc["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest():
            skipped.append({"path": str(path), "reason": "claims.yaml changed after the review"})
            continue
        claim_ids_of(claims_doc)
        prov = doc["provenance"]
        row = out.setdefault(prov["reviewer"].casefold(), {"login": prov["reviewer"], "planted": 0, "caught": 0})
        plant = planted_check(paper_dir.name, prov["reviewer_id"], claims_doc["claims"])
        for v in doc["verdicts"]:
            if plant and v["claim_id"] == plant["claim_id"]:
                row["planted"] += 1
                row["caught"] += v["verdict"] == "conflicts"
    return dict(sorted(out.items()))
