"""KAN-168: find papers on a topic that an agent may enter today, through the Europe PMC search service.

Nothing is indexed or cached here. Each call asks Europe PMC for the topic plus fixed filters and keeps a short list of
metadata fields per paper. The abstract and every other free-text field of the response are dropped.

`priority_sets.yaml`, beside this module, names topic queries worth working through first.
"""

from __future__ import annotations

import http.client
from importlib import resources
import json
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

from a4b import catalogue
from a4b.imports import read_regular_file

SETS_FILE = Path(str(resources.files("a4b").joinpath("priority_sets.yaml")))
REUSE_LICENCES = ("cc0", "cc by")
PAGE_SIZE = 100
MAX_LIMIT = 1000
MAX_PAGES = 30
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
REUSE_FILTER = "(" + " OR ".join(f'LICENSE:"{name}"' for name in REUSE_LICENCES) + ")"
ACCESS_FILTERS = {"reuse": [REUSE_FILTER], "free": [f"NOT {REUSE_FILTER}"], "any": []}
FILTERS = [
    "OPEN_ACCESS:y",
    "IN_EPMC:y",
    "HAS_FT:y",
    REUSE_FILTER,
    'PUB_TYPE:"research-article"',
    "NOT PUB_TYPE:review",
    'NOT PUB_TYPE:"retracted publication"',
    "NOT SRC:PPR",
]
SORT = "SCORE desc"
SET_NAME = re.compile(r"[A-Za-z0-9_-]+")
PREPRINT_JOURNAL = re.compile(r"rxiv|preprint|^research square$", re.IGNORECASE)
PMCID = re.compile(r"PMC\d+")
IDENTIFIER = re.compile(r"[^\s\x00-\x1f\x7f-\x9f]+")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
COLUMNS = ["pmcid", "pmid", "doi", "year", "journal", "licence", "access_status", "preprint", "has_suppl", "has_data",
           "has_accessions", "title"]


_VERSION = r"[0-9]+(?:\.[0-9]+)?"
CC_URL = re.compile(
    rf"https?://creativecommons\.org/(?:licenses/(by(?:-(?:nc|nd|sa))*)|publicdomain/(zero))/{_VERSION}"
    r"(?:/[a-z]{2,3})?(?:/(?:deed|legalcode)(?:\.[a-z-]+)?)?/?")
CC_NAME = re.compile(rf"cc-?(?:(0)|(by(?:-(?:nc|nd|sa))*))(?:-{_VERSION})?(?:-igo)?")
CC_TITLE = re.compile(
    rf"creative-commons-(?:(zero|cc0)|attribution(-sharealike)?)(?:-{_VERSION})?"
    r"(?:-(?:international|unported|generic|universal|igo))?(?:-public-domain-dedication)?(?:-licen[cs]e)?")


def _cc_name(text: str) -> str | None:
    """The Creative Commons licence one lower-case phrase names ("cc by", "cc by-nc", "cc0"), else None. The phrase is
    a short identifier, the name as Europe PMC gives it, a creativecommons.org URL or the licence's full title."""
    if m := CC_URL.fullmatch(text):
        name = "cc0" if m[2] else f"cc {m[1]}"
        return name
    words = re.sub(r"[\s_-]+", "-", text)
    if m := CC_NAME.fullmatch(words):
        return "cc0" if m[1] else f"cc {m[2]}"
    if m := CC_TITLE.fullmatch(words):
        return "cc0" if m[1] else "cc by-sa" if m[2] else "cc by"
    return None


def reuse_licence(licence: object) -> str | None:
    """The member of REUSE_LICENCES that `licence` names, else None. This is the one judge of whether a licence
    permits reuse. A note in brackets after the name is accepted only when each of its parts, split at commas and
    semicolons, names the same licence."""
    if not isinstance(licence, str):
        return None
    text = re.sub(r"[‐-―]", "-", licence.strip().lower())
    note = re.fullmatch(r"(.*?)\s*\(([^()]*)\)", text)
    name = _cc_name(note[1] if note else text)
    if note and any(_cc_name(part.strip()) != name for part in re.split(r"[,;]", note[2])):
        return None
    return name if name in REUSE_LICENCES else None


class SearchError(RuntimeError):
    """The search could not be run or its answer could not be trusted."""


def syntax_problem(query: str) -> str | None:
    """What stops `query` sitting safely inside parentheses: an unpaired quote or parenthesis, or a dangling escape."""
    depth, quoted, chars = 0, False, iter(query)
    for c in chars:
        if c == "\\":
            if next(chars, None) is None:
                return "ends in a backslash that escapes nothing"
        elif c == '"':
            quoted = not quoted
        elif c in "()" and not quoted:
            depth += 1 if c == "(" else -1
            if depth < 0:
                return "closes a parenthesis it did not open"
    if quoted:
        return "leaves a double quote open"
    if depth:
        return "leaves a parenthesis open"
    return None


def build_query(topic: str, access: str = "reuse") -> str:
    topic = topic.strip()
    if not topic:
        raise SearchError("the topic is empty")
    problem = syntax_problem(topic)
    if problem:
        raise SearchError(f"the topic {problem}: {topic!r}")
    if access not in ACCESS_FILTERS:
        raise SearchError(f"--access must be one of {list(ACCESS_FILTERS)}, not {access!r}")
    filters = [g for f in FILTERS for g in (ACCESS_FILTERS[access] if f == REUSE_FILTER else [f])]
    return " AND ".join([f"({topic})"] + filters)


def load_sets(path: str | Path = SETS_FILE) -> dict[str, dict[str, str]]:
    """Priority sets by name, each `{query, description}`; raise on any other shape."""
    path = Path(path)
    if not path.is_file():
        raise SearchError(f"priority sets file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as e:
        raise SearchError(f"{path.name} is not UTF-8 text: {e}") from e
    except yaml.YAMLError as e:
        raise SearchError(f"{path.name} is not valid YAML: {e}") from e
    if not isinstance(data, dict) or set(data) != {"sets"} or not isinstance(data["sets"], dict) or not data["sets"]:
        raise SearchError(f"{path.name} must hold one key, `sets`, mapping at least one set name to its entry")
    for name, entry in data["sets"].items():
        if not isinstance(name, str) or not isinstance(entry, dict) or set(entry) != {"query", "description"}:
            raise SearchError(f"{path.name}: set {name!r} must be a name with exactly `query` and `description`")
        if not SET_NAME.fullmatch(name):
            raise SearchError(f"{path.name}: set name {name!r} must be letters, digits, '_' or '-'")
        for key, value in entry.items():
            if not isinstance(value, str) or not value.strip():
                raise SearchError(f"{path.name}: set {name!r} needs a non-empty text `{key}`")
        problem = syntax_problem(entry["query"])
        if problem:
            raise SearchError(f"{path.name}: the query of set {name!r} {problem}")
    return data["sets"]


def id_key(value: object) -> tuple[str, str] | None:
    """("pmcid" | "pmid" | "doi", normalised value) for an identifier in any usual spelling, else None."""
    text = str(value).strip()
    if PMCID.fullmatch(text.upper()):
        return "pmcid", text.upper()
    if m := re.fullmatch(r"(?:PMID:?\s*)?(\d+)", text, re.IGNORECASE):
        return "pmid", m.group(1)
    text = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", text, flags=re.IGNORECASE)
    return ("doi", text.lower()) if text.startswith("10.") else None


def entered_ids(papers_root: str | Path) -> set[tuple[str, str]]:
    """The identifiers of every paper under papers_root: its folder name and the paper_id, pmcid, pmid and doi of its
    paper.yaml. A paper.yaml that is a symlink, not a regular file or not a YAML mapping stops the search."""
    root = Path(papers_root)
    if not root.is_dir():
        raise SearchError(f"papers root not found: {root}")
    ids = set()
    for path in root.rglob("paper.yaml"):
        try:
            doc = yaml.safe_load(read_regular_file(path).decode("utf-8"))
        except (OSError, ValueError, yaml.YAMLError) as e:
            raise SearchError(f"cannot read the entered paper {path}: {e}") from e
        if not isinstance(doc, dict):
            raise SearchError(f"the entered paper {path} is not a YAML mapping")
        values = [path.parent.name] + [doc.get(k) for k in ("paper_id", "pmcid", "pmid", "doi")]
        ids.update(id_key(v) for v in values if v is not None)
    ids.discard(None)
    return ids


def _row(record: dict, access: str = "reuse") -> dict:
    if not isinstance(record, dict):
        raise SearchError("unexpected response: a result is not an object")
    pmcid, licence = record.get("pmcid"), record.get("license")
    if not pmcid:
        raise SearchError(f"unexpected response: result {record.get('id')!r} has no PMCID")
    if not isinstance(pmcid, str) or not PMCID.fullmatch(pmcid):
        raise SearchError(f"unexpected response: result {record.get('id')!r} has a malformed PMCID {pmcid!r}")
    if licence is not None and not isinstance(licence, str):
        raise SearchError(f"unexpected response: {pmcid} has a licence that is not text: {licence!r}")
    reuse = reuse_licence(licence) is not None
    if access == "reuse" and not reuse:
        raise SearchError(f"unexpected response: {pmcid} has licence {licence!r}, outside {list(REUSE_LICENCES)}")
    if access == "free" and reuse:
        raise SearchError(f"unexpected response: {pmcid} has licence {licence!r}, which the search left out")
    licence = CONTROL.sub("", catalogue.clean_text(licence)) or None
    info = record.get("journalInfo")
    if not isinstance(info, (dict, type(None))) or not isinstance((info or {}).get("journal"), (dict, type(None))):
        raise SearchError(f"unexpected response: {pmcid} has a malformed journalInfo")
    journal = ((record.get("journalInfo") or {}).get("journal") or {}).get("title")
    text = {"pmid": record.get("pmid"), "doi": record.get("doi"), "year": record.get("pubYear"), "journal": journal,
            "title": record.get("title")}
    for key, value in text.items():
        if value is not None and not isinstance(value, str):
            raise SearchError(f"unexpected response: {pmcid} has a {key} that is not text: {value!r}")
        if key in ("pmid", "doi", "year") and value and not IDENTIFIER.fullmatch(value.strip()):
            raise SearchError(f"unexpected response: {pmcid} has a {key} with spaces or control characters: {value!r}")
    ids = {key: (text[key] or "").strip() or None for key in ("pmid", "doi", "year")}
    journal = CONTROL.sub("", catalogue.clean_text(journal)) or None
    return {
        "pmcid": pmcid, "pmid": ids["pmid"], "doi": ids["doi"], "year": ids["year"],
        "journal": journal, "preprint": bool(journal and PREPRINT_JOURNAL.search(journal)),
        "title": CONTROL.sub("", catalogue.clean_text(record.get("title") or "")), "licence": licence,
        "access_status": "open_access_reuse" if reuse else "free_to_read_no_reuse",
        "has_suppl": record.get("hasSuppl") == "Y", "has_data": record.get("hasData") == "Y",
        "has_accessions": record.get("hasTMAccessionNumbers") == "Y",
    }


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"redirect to {newurl!r} not followed", headers, fp)


_CATALOGUE_GET = catalogue.http_get


def _get(url: str) -> bytes:
    """GET `url` without following a redirect and reading at most MAX_RESPONSE_BYTES.

    When `catalogue.http_get` has been replaced, the replacement is called instead, so a fake of the catalogue's fetch
    stands in for this one too."""
    if catalogue.http_get is not _CATALOGUE_GET:
        return catalogue.http_get(url)
    request = urllib.request.Request(url, headers={"User-Agent": catalogue.USER_AGENT})
    with urllib.request.build_opener(_RefuseRedirect).open(request, timeout=60) as response:
        body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise SearchError(f"unexpected response: larger than {MAX_RESPONSE_BYTES} bytes")
    return body


def _page(query: str, cursor: str, size: int) -> dict:
    url = catalogue.EPMC_SEARCH + "?" + urllib.parse.urlencode(
        {"query": query, "format": "json", "resultType": "core", "pageSize": size, "cursorMark": cursor,
         "sort": SORT})
    try:
        payload = json.loads(_get(url))
    except (OSError, http.client.HTTPException) as e:
        raise SearchError(f"Europe PMC could not be reached: {type(e).__name__}: {e}") from e
    except ValueError as e:
        raise SearchError(f"unexpected response: not JSON ({e})") from e
    if (not isinstance(payload, dict) or type(payload.get("hitCount")) is not int or payload["hitCount"] < 0
            or not isinstance(payload.get("resultList"), dict)
            or not isinstance(payload["resultList"].get("result"), list)):
        raise SearchError("unexpected response: no hitCount of 0 or more with a resultList.result list")
    if not isinstance(payload.get("nextCursorMark"), (str, type(None))):
        raise SearchError(f"unexpected response: nextCursorMark {payload['nextCursorMark']!r} is not text")
    return payload


def search(topic: str, limit: int, papers_root: str | Path, access: str = "reuse") -> dict:
    """Up to `limit` papers not yet entered, most relevant first, then the entered papers met on the way, marked.

    Paging goes on until `limit` open papers are found, the hits run out, or MAX_PAGES pages have been read; the last
    case sets `page_cap_reached`. `shown` counts the open papers and `entered` the entered ones."""
    if type(limit) is not int:
        raise SearchError(f"--limit must be a whole number, not {limit!r}")
    if limit < 1:
        raise SearchError("--limit must be at least 1")
    if limit > MAX_LIMIT:
        raise SearchError(f"--limit must be at most {MAX_LIMIT}")
    query = build_query(topic, access)
    entered = entered_ids(papers_root)
    rows: list[dict] = []
    cursor, hit_count, capped = "*", None, False
    for _ in range(MAX_PAGES):
        any_entered = any(r["status"] == "entered" for r in rows)
        payload = _page(query, cursor, PAGE_SIZE if any_entered else min(PAGE_SIZE, limit - len(rows)))
        results = payload["resultList"]["result"]
        if hit_count is None:
            hit_count = payload["hitCount"]
            if hit_count and not results:
                raise SearchError(f"unexpected response: {hit_count} hits reported and an empty first page")
        for record in results:
            if len(rows) >= limit:
                break
            row = _row(record, access)
            keys = {id_key(row[k]) for k in ("pmcid", "pmid", "doi") if row[k]}
            row["status"] = "entered" if keys & entered else "open"
            # An entered paper is listed but does not take one of the `limit` places.
            limit += row["status"] == "entered"
            rows.append(row)
        following = payload.get("nextCursorMark")
        if len(rows) >= min(limit, hit_count) or not results or not following or following == cursor:
            break
        cursor = following
        time.sleep(catalogue.EPMC_PAUSE)
    else:
        capped = True
    rows.sort(key=lambda r: r["status"] == "entered")
    n_entered = sum(r["status"] == "entered" for r in rows)
    return {"query": query, "hit_count": hit_count, "shown": len(rows) - n_entered, "entered": n_entered,
            "page_cap_reached": capped, "papers": rows}


def render(result: dict) -> str:
    lines = [f"query: {result['query']}",
             f"Europe PMC reports {result['hit_count']} hits; {result['shown']} open papers shown, "
             f"{result['entered']} already entered skipped and not listed."]
    if result["page_cap_reached"]:
        lines.append(f"Stopped at the cap of {MAX_PAGES} pages with fewer open papers than asked for; "
                     "later hits were not read.")
    open_rows = [r for r in result["papers"] if r["status"] == "open"]
    if not open_rows:
        return "\n".join(lines)
    cells = [[{True: "yes", False: "no", None: "-"}.get(r[c], r[c]) for c in COLUMNS] for r in open_rows]
    widths = [max(len(str(x)) for x in col) for col in zip(COLUMNS, *cells)]
    for line in [COLUMNS] + cells:
        lines.append("  ".join(str(x).ljust(w) for x, w in zip(line, widths)).rstrip())
    return "\n".join(lines)


def render_sets(sets: dict[str, dict[str, str]]) -> str:
    return "\n".join(f"{name}\t{entry['query']}\t{entry['description']}" for name, entry in sets.items())
