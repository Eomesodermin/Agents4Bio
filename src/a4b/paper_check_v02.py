"""The one check of a version 0.2 entry: format and identifiers, then quotes against the paper's text, then marks.

usage: python -m a4b.paper_check_v02 <entry_dir> [--text FILE] [--no-fetch] [--json]

The result is ``passed``, ``refused`` or ``not checked``. ``not checked`` means the format is clean and the quotes
could not be checked because no text could be had; it is never reported as passed. Exit codes: 0 passed, 1 refused,
2 not checked, 3 the command was used wrongly (for example, a --text file that does not exist or is empty), 4 the
check itself failed unexpectedly (a traceback goes to stderr). ``--help`` exits 3 as well, since 0 means passed.

The paper's identity is checked against the identifiers the fetched article states about itself (pmcid, and the pmid or
doi when ``paper_id`` is one). A ``--text`` file states none, so the result says its identity was not checked.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
import traceback
from typing import Any, NoReturn

import yaml

from a4b.grounding import check_closed_access_grounding, check_quote_grounding, sentence_sha256
from a4b.paper_text import PaperTextError, default_cache_dir, fetch_open_access_article
from a4b.schema_v02 import ENTRY_FILES, entry_marks, validate_entry_docs

EXIT = {"passed": 0, "refused": 1, "not checked": 2, "error": 4}
USAGE_EXIT = 3
OPEN_ACCESS = "open_access_reuse"
MAX_ENTRY_FILE_BYTES = 5_000_000
EMPTY_SENTENCE_SHA256 = sentence_sha256("")


class UsageError(Exception):
    """The command was used wrongly."""


class _Parser(argparse.ArgumentParser):
    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if message:
            sys.stderr.write(message)
        sys.exit(USAGE_EXIT)

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(USAGE_EXIT, f"{self.prog}: error: {message}\n")


class _AliasUsed(Exception):
    pass


class _NoAliasLoader(yaml.SafeLoader):
    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise _AliasUsed
        return super().compose_node(parent, index)


def _read_entry_file(name: str, path: Path) -> tuple[Any, str | None]:
    """(document, problem) for one entry file, refusing a link, a file that is not regular, a file over the size
    limit and aliases before any object is built."""
    label = f"{name}.yaml"
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None, f"{label}: missing"
    if stat.S_ISLNK(mode):
        return None, f"{label}: is a symbolic link, not a regular file"
    if stat.S_ISDIR(mode):
        return None, f"{label}: is a folder, not a file"
    if not stat.S_ISREG(mode):
        return None, f"{label}: is not a regular file"
    with open(path, "rb") as handle:
        raw = handle.read(MAX_ENTRY_FILE_BYTES + 1)
    if len(raw) > MAX_ENTRY_FILE_BYTES:
        return None, f"{label}: is larger than {MAX_ENTRY_FILE_BYTES} bytes"
    try:
        return yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader), None
    except UnicodeDecodeError as exc:
        return None, f"{label}: not UTF-8 text (byte {exc.start}: {exc.reason})"
    except _AliasUsed:
        return None, f"{label}: YAML aliases are not used in entries; write each value out"
    except RecursionError:
        return None, f"{label}: nested too deeply"
    except (yaml.YAMLError, ValueError) as exc:
        return None, f"{label}: invalid YAML: {exc}"


def _load_entry(entry_dir: Path) -> tuple[dict[str, Any], list[str]]:
    if not entry_dir.is_dir():
        return {}, [f"{entry_dir}: not a folder"]
    entry: dict[str, Any] = {}
    problems = []
    for name in ENTRY_FILES:
        path = entry_dir / f"{name}.yaml"
        if name == "links" and not os.path.lexists(path):
            continue
        doc, problem = _read_entry_file(name, path)
        if problem:
            problems.append(problem)
        else:
            entry[name] = doc
    return entry, problems


def _old_format(paper: Any) -> str | None:
    if not isinstance(paper, dict) or paper.get("schema_version") == "0.2":
        return None
    version = paper.get("schema_version")
    if isinstance(version, (int, float)) and not isinstance(version, bool) and version == 0.2:
        return "schema_version is the number 0.2; write it in quotes: schema_version: \"0.2\""
    return f"schema_version is {version!r}, not '0.2'; an entry in the older format is checked with `a4b check-paper`"


def _identifier_problems(paper: dict[str, Any]) -> list[str]:
    pmcid, paper_id = paper.get("pmcid"), paper["paper_id"]
    if pmcid is not None and not re.fullmatch(r"PMC[0-9]+", pmcid):
        return [f"paper.yaml: pmcid {pmcid!r} is not a PMCID (PMC followed by ASCII digits)"]
    if re.match(r"PMC[0-9]", paper_id) and pmcid != paper_id:
        return [f"paper.yaml: paper_id is {paper_id!r} but pmcid is {pmcid!r}; for a paper_id that is a PMCID the pmcid must be the same"]
    pmid = (paper.get("pmid") or "").strip()
    if (match := re.fullmatch(r"(?i)pmid[:_ -]?([0-9]+)", paper_id)) and pmid and pmid != match[1]:
        return [f"paper.yaml: paper_id is {paper_id!r} but pmid is {pmid!r}; for a paper_id that is a PMID the pmid must be the same"]
    doi = re.sub(r"(?i)^(https?://(dx\.)?doi\.org/|doi:)", "", (paper.get("doi") or "").strip())
    if paper_id.startswith("DOI_") and doi and _normalized(doi) != _normalized(re.sub(r"(?i)^doi[:_ -]?", "", paper_id)):
        return [f"paper.yaml: paper_id is {paper_id!r} but doi is {paper['doi']!r}; for a paper_id that is a DOI the doi must be the same"]
    return []


def _normalized(value: str) -> str:
    return re.sub(r"[^0-9a-z]", "", value.lower())


def _identity_problems(paper: dict[str, Any], ids: dict[str, str]) -> tuple[list[str], str | None]:
    """(mismatches, why identity cannot be verified) between what the entry states and what the article states."""
    problems: list[str] = []
    unverifiable: str | None = None
    pmcid, paper_id = paper["pmcid"], paper["paper_id"]
    stated = [("pmcid", pmcid, ids.get("pmcid"))]
    if paper_id.startswith("PMC"):
        if paper_id != pmcid:
            stated.append(("pmcid", paper_id, ids.get("pmcid")))
    elif match := re.fullmatch(r"(?i)pmid[:_ -]?([0-9]+)", paper_id):
        stated.append(("pmid", match[1], ids.get("pmid")))
    else:
        stated.append(("doi", re.sub(r"(?i)^doi[:_ -]?", "", paper_id), ids.get("doi")))
    for kind in ("pmid", "doi"):
        field = re.sub(r"(?i)^(https?://(dx\.)?doi\.org/|doi:)", "", (paper.get(kind) or "").strip())
        if field and ids.get(kind) is not None and (kind, field, ids[kind]) not in stated:
            stated.append((kind, field, ids[kind]))
    for kind, entry_value, article_value in stated:
        if article_value is None:
            unverifiable = unverifiable or f"the article states no {kind}, so paper_id {paper_id!r} and pmcid {pmcid!r} cannot be checked against it"
            continue
        same = _normalized(entry_value) == _normalized(article_value) if kind == "doi" else entry_value == article_value
        if not same:
            problems.append(f"the article is {kind} {article_value!r} but the entry names {kind} {entry_value!r}")
    return problems, unverifiable


def _structure_problems(claims: list[dict[str, Any]], access_status: str) -> tuple[list[str], dict[str, int]]:
    problems: list[str] = []
    counts = {"text": 0, "figure": 0, "both": 0}
    for claim in claims:
        cid, rests_on, locator = claim["claim_id"], claim["rests_on"], claim["locator"]
        counts[rests_on] += 1
        if access_status != OPEN_ACCESS and locator.get("quote") is not None:
            problems.append(
                f"{cid}: the paper is {access_status}, which does not permit reuse, so the locator must not hold a quote; "
                "store sentence_sha256 and short_anchor instead"
            )
        if locator.get("sentence_sha256") == EMPTY_SENTENCE_SHA256:
            problems.append(f"{cid}: sentence_sha256 is the fingerprint of an empty sentence")
        if rests_on in ("text", "both") and not ((locator.get("quote") or "").strip() or (locator.get("sentence_sha256") or "").strip()):
            problems.append(f"{cid}: rests_on is {rests_on} but locator has neither quote nor sentence_sha256")
        if rests_on in ("figure", "both") and not (locator.get("figure_or_table") or "").strip():
            problems.append(f"{cid}: rests_on is {rests_on} but locator.figure_or_table is empty")
    return problems, counts


def _quote_problems(entry: dict[str, Any], text: str) -> list[str]:
    problems: list[str] = []
    for claim in entry["claims"]["claims"]:
        locator = claim["locator"]
        quote, sha = locator.get("quote"), locator.get("sentence_sha256")
        if quote and not check_quote_grounding(quote, text):
            problems.append(f"{claim['claim_id']}: quote not found in the paper: {quote[:70]!r}")
        if sha and not check_closed_access_grounding(sha, locator.get("short_anchor"), text):
            problems.append(f"{claim['claim_id']}: no sentence in the paper matches sentence_sha256 {sha[:12]}... and its short_anchor")
    for disc in entry["claims"].get("discrepancies") or []:
        for statement in disc["statements"]:
            if statement.get("read_from_figure"):
                continue
            if "locator" in statement and not check_quote_grounding(statement["quote"], text):
                problems.append(f"discrepancy {disc['discrepancy_id']}: statement quote not found in the paper: {statement['quote'][:70]!r}")
    for model in entry["experiments"].get("models") or []:
        for disease in model["models_disease"]:
            if not check_quote_grounding(disease["quote"], text):
                problems.append(f"model {model['model_id']}: models_disease quote not found in the paper: {disease['quote'][:70]!r}")
    return problems


def _read_text_file(path: Path) -> str:
    if not path.is_file():
        raise UsageError(f"{path}: not a file")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise UsageError(f"{path}: not UTF-8 text (byte {exc.start}: {exc.reason})") from exc
    except OSError as exc:
        raise UsageError(f"{path}: cannot be read: {exc}") from exc
    if not text.strip():
        raise UsageError(f"{path}: the file is empty")
    return text


def _get_text(entry: dict[str, Any], text: str | None, fetch: bool) -> tuple[str | None, str, str | None, dict[str, str] | None]:
    """(text, where it came from, why there is none, identifiers the article states; None for a text file)."""
    if text is not None:
        return text, "file", None, None
    paper = entry["paper"]
    if paper["access_status"] != OPEN_ACCESS:
        return None, "none", f"the paper is {paper['access_status']}, so its text is not fetched; pass --text FILE", None
    if not fetch:
        return None, "none", "--no-fetch was given and there is no --text FILE", None
    pmcid = paper.get("pmcid")
    if not pmcid:
        return None, "none", "paper.yaml has no pmcid, so there is nothing to fetch; pass --text FILE", None
    try:
        fetched, source, ids = fetch_open_access_article(pmcid, default_cache_dir())
    except PaperTextError as exc:
        return None, "none", f"the text could not be fetched: {exc}", None
    return fetched, source, None, ids


def _format_problems(entry: dict[str, Any], file_problems: list[str]) -> list[str]:
    old = _old_format(entry.get("paper"))
    if old:
        return [old]
    if file_problems:
        return file_problems
    try:
        return validate_entry_docs(entry) or _identifier_problems(entry["paper"])
    except RecursionError:
        return ["entry: nested too deeply"]


def check_entry(entry_dir: Path, text_file: Path | None = None, fetch: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "result": "refused", "errors": [], "marks": [], "reason": None,
        "counts": {"text": 0, "figure": 0, "both": 0}, "text_source": "none", "identity": "not checked: no text",
        "statements_read_from_figure": 0,
    }

    def error(kind: str, message: str) -> None:
        out["errors"].append({"kind": kind, "message": message})

    given_text = None if text_file is None else _read_text_file(text_file)
    entry, file_problems = _load_entry(entry_dir)
    format_problems = _format_problems(entry, file_problems)
    for problem in format_problems:
        error("FORMAT", problem)
    if format_problems:
        return out
    problems, out["counts"] = _structure_problems(entry["claims"]["claims"], entry["paper"]["access_status"])
    for problem in problems:
        error("QUOTE", problem)
    out["statements_read_from_figure"] = sum(
        bool(statement.get("read_from_figure"))
        for disc in entry["claims"].get("discrepancies") or [] for statement in disc["statements"]
    )
    text, out["text_source"], out["reason"], ids = _get_text(entry, given_text, fetch)
    if text is not None and ids is None:
        out["identity"] = "not checked: a --text file states no identifiers to compare"
    elif text is not None:
        mismatches, unverifiable = _identity_problems(entry["paper"], ids)
        for problem in mismatches:
            error("IDENTITY", problem)
        if mismatches:
            out["identity"], text = "mismatch", None
        elif unverifiable:
            out["identity"], out["reason"], text = f"not checked: {unverifiable}", unverifiable, None
        else:
            out["identity"] = "checked against the article's own identifiers"
    if text is not None:
        for problem in _quote_problems(entry, text):
            error("QUOTE", problem)
    out["marks"] = [{"claim_id": c, "mark": m, "sentence": s} for c, m, s in entry_marks(entry)]
    if out["errors"]:
        pass
    elif text is None:
        out["result"] = "not checked"
    else:
        out["result"] = "passed"
    return out


def _say(line: str) -> None:
    encoding = sys.stdout.encoding or "utf-8"
    print(line.encode(encoding, "backslashreplace").decode(encoding))


def _print_result(out: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(out, indent=2))
        return
    for e in out["errors"]:
        _say(f"{e['kind']:<7} {e['message']}")
    for m in out["marks"]:
        _say(f"MARK    {m['claim_id']}: {m['mark']}: {m['sentence']}")
    if out["statements_read_from_figure"]:
        _say(f"NOTE    {out['statements_read_from_figure']} discrepancy statement(s) read from a figure, not matched against the paper's text")
    if out["result"] == "not checked":
        _say(f"RESULT: not checked: {out['reason']}")
    elif out["result"] == "refused":
        _say(f"RESULT: refused ({len(out['errors'])} problem(s))")
    else:
        _say(f"RESULT: passed (text from {out['text_source']}; paper identity {out['identity']})")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(
        prog="python -m a4b.paper_check_v02", description=__doc__.split("\n\n")[0],
        epilog="Exit codes: 0 passed, 1 refused, 2 not checked, 3 wrong usage or --help, 4 unexpected failure.",
    )
    parser.add_argument("entry_dir", type=Path)
    parser.add_argument("--text", type=Path, default=None, help="the paper's text, as a file; used instead of a fetch")
    parser.add_argument("--no-fetch", action="store_true", help="do not fetch the paper's text")
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    args = parser.parse_args(argv)
    try:
        out = check_entry(args.entry_dir, args.text, fetch=not args.no_fetch)
    except UsageError as exc:
        print(exc, file=sys.stderr)
        return USAGE_EXIT
    except Exception as exc:
        traceback.print_exc()
        if args.json:
            print(json.dumps({"result": "error", "error_type": type(exc).__name__, "message": str(exc)}, indent=2))
        return EXIT["error"]
    _print_result(out, args.json)
    return EXIT[out["result"]]


if __name__ == "__main__":
    sys.exit(main())
