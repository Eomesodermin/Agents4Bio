"""The text of an open-access paper at check time, fetched from Europe PMC and kept outside the repository.

``fetch_open_access_text`` makes one request per paper and keeps the converted text in a cache folder the caller
names. The folder must not be inside a git working tree, so no paper text is ever committed.
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from a4b.paper_search import CC_URL

REST = "https://www.ebi.ac.uk/europepmc/webservices/rest"
USER_AGENT = "python-urllib"
TIMEOUT_SECONDS = 60
TRIES = 3
PAUSE_SECONDS = 5
MAX_REPLY_BYTES = 50_000_000
CACHE_ENV = "A4B_TEXT_CACHE"
SKIP_INSIDE = {"ref-list", "tr", "front-stub", "object-id"}


class PaperTextError(Exception):
    """The text of a paper could not be had."""


class NoFullText(PaperTextError):
    """Europe PMC has no full text for this paper."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def _make_opener(*handlers: urllib.request.BaseHandler) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirect, *handlers)


_OPENER = _make_opener()


def article_ids(xml_bytes: bytes) -> dict[str, str]:
    """The identifiers the article states about itself: ``pmcid``, ``pmid`` and ``doi`` when present."""
    ids: dict[str, str] = {}
    for elem in ET.fromstring(xml_bytes).findall("./front/article-meta/article-id"):
        kind, value = elem.get("pub-id-type"), _text_of(elem)
        if kind in {"pmcid", "pmc"} and value:
            ids["pmcid"] = f"PMC{value[3:]}" if value.upper().startswith("PMC") else f"PMC{value}"
        elif kind in {"pmid", "doi"} and value:
            ids[kind] = value
    return ids


def article_cc_urls(xml_bytes: bytes) -> list[str]:
    """Creative Commons URLs found in the article's ``<permissions>`` metadata (text and attributes)."""
    root = ET.fromstring(xml_bytes)
    found: list[str] = []
    seen: set[str] = set()
    for perm in root.findall("./front/article-meta/permissions"):
        chunks: list[str] = []
        for elem in perm.iter():
            chunks.extend(str(v) for v in elem.attrib.values())
            if elem.text:
                chunks.append(elem.text)
            if elem.tail:
                chunks.append(elem.tail)
        for chunk in chunks:
            for match in CC_URL.finditer(chunk.lower()):
                url = match.group(0)
                if url not in seen:
                    seen.add(url)
                    found.append(url)
    return found


def _text_of(elem: ET.Element) -> str:
    return re.sub(r"\s+", " ", "".join(elem.itertext())).strip()


def jats_to_text(xml_bytes: bytes) -> str:
    """The article as plain text: title, section headings, figure and table labels, paragraphs and table rows
    (cells joined by tabs). A blank line comes before each heading, label and paragraph. The reference list is left
    out."""
    lines: list[str] = []
    stack = [(ET.fromstring(xml_bytes), None, False, False)]
    while stack:
        elem, parent_tag, in_paragraph, in_title_group = stack.pop()
        tag = elem.tag
        if tag == "article-title" and in_title_group:
            lines.append(f"# {_text_of(elem)}")
        elif tag == "title":
            lines.append(f"\n## {_text_of(elem)}")
        elif tag == "label" and parent_tag in {"fig", "table-wrap"}:
            lines.append(f"\n[{_text_of(elem)}]")
        elif tag == "p" and not in_paragraph:
            lines.append(f"\n{_text_of(elem)}")
        elif tag == "tr":
            lines.append("\t".join(_text_of(cell) for cell in elem if cell.tag in {"td", "th"}))
        if tag in SKIP_INSIDE:
            continue
        below = (tag, in_paragraph or tag == "p", in_title_group or tag == "title-group")
        stack.extend((child, *below) for child in reversed(elem))
    return "\n".join(line for line in lines if line.strip()) + "\n"


def _http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with _OPENER.open(req, timeout=TIMEOUT_SECONDS) as resp:
        body = resp.read(MAX_REPLY_BYTES + 1)
    if len(body) > MAX_REPLY_BYTES:
        raise OSError(f"the reply is larger than {MAX_REPLY_BYTES} bytes")
    return body


def _inside_git_tree(folder: Path) -> Path | None:
    for parent in (folder, *folder.parents):
        if (parent / ".git").exists():
            return parent
    return None


def cache_path(pmcid: str, cache_dir: str | Path) -> Path:
    return Path(cache_dir) / f"{pmcid}.txt"


def ids_path(pmcid: str, cache_dir: str | Path) -> Path:
    return Path(cache_dir) / f"{pmcid}.ids.json"


def default_cache_dir() -> Path | None:
    value = os.environ.get(CACHE_ENV)
    return Path(value) if value else None


def _fetch_bundle(pmcid: str) -> tuple[str, dict[str, str], list[str]]:
    url = f"{REST}/{pmcid}/fullTextXML"
    last: Exception | None = None
    for attempt in range(TRIES):
        if attempt:
            time.sleep(PAUSE_SECONDS)
        try:
            xml = _http_get(url)
            text, ids, cc_urls = jats_to_text(xml), article_ids(xml), article_cc_urls(xml)
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise NoFullText(f"{pmcid}: Europe PMC has no full text for this paper") from exc
            last = exc
        except (OSError, http.client.HTTPException, ET.ParseError) as exc:
            last = exc
    else:
        raise PaperTextError(f"{pmcid}: fetch failed after {TRIES} tries; last failure: {type(last).__name__}: {last}") from last
    if not text.strip():
        raise NoFullText(f"{pmcid}: Europe PMC returned an article with no text")
    return text, ids, cc_urls


def _fetch_text(pmcid: str) -> tuple[str, dict[str, str]]:
    text, ids, _ = _fetch_bundle(pmcid)
    return text, ids


def fetch_open_access_bundle(pmcid: str) -> tuple[str, str, dict[str, str], list[str]]:
    """Fetch ``(text, "fetched", ids, cc_urls)`` directly from Europe PMC in memory (no cache)."""
    if not re.fullmatch(r"PMC[0-9]+", str(pmcid)):
        raise PaperTextError(f"{pmcid!r}: not a PMCID (PMC followed by ASCII digits)")
    text, ids, cc_urls = _fetch_bundle(pmcid)
    return text, "fetched", ids, cc_urls


def fetch_open_access_text(pmcid: str, cache_dir: str | Path | None) -> tuple[str, str]:
    """(text, where it came from) for ``pmcid``; see ``fetch_open_access_article``."""
    return fetch_open_access_article(pmcid, cache_dir)[:2]


def fetch_open_access_article(pmcid: str, cache_dir: str | Path | None) -> tuple[str, str, dict[str, str]]:
    """(text, where it came from, identifiers the article states about itself) for ``pmcid``: ``cache`` when
    ``cache_dir`` holds both the text and the identifiers, else ``fetched`` from Europe PMC (kept in ``cache_dir``
    afterwards; with no ``cache_dir`` it is held in memory only). Raises ``NoFullText`` when Europe PMC has none and
    ``PaperTextError`` for any other failure, including a cache folder that cannot be used."""
    if not re.fullmatch(r"PMC[0-9]+", str(pmcid)):
        raise PaperTextError(f"{pmcid!r}: not a PMCID (PMC followed by ASCII digits)")
    if cache_dir is None:
        text, ids = _fetch_text(pmcid)
        return text, "fetched", ids
    folder = Path(cache_dir).resolve()
    tree = _inside_git_tree(folder)
    if tree is not None:
        raise PaperTextError(f"{cache_dir}: the text cache is inside a git working tree ({tree}); name a folder outside any repository")
    cached, cached_ids = cache_path(pmcid, folder), ids_path(pmcid, folder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for path in (cached, cached_ids):
            if path.is_dir():
                raise IsADirectoryError(f"{path} is a folder")
        if cached.is_file():
            text = cached.read_text(encoding="utf-8")
            if text.strip() and cached_ids.is_file():
                ids = json.loads(cached_ids.read_text(encoding="utf-8"))
                if not isinstance(ids, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in ids.items()):
                    raise ValueError(f"{cached_ids} does not hold a JSON object of string identifiers")
                return text, "cache", ids
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=f"{pmcid}.", suffix=".tmp")
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise PaperTextError(f"{cache_dir}: the text cache cannot be used: {type(exc).__name__}: {exc}") from exc
    tmp_ids: str | None = None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            text, ids = _fetch_text(pmcid)
            handle.write(text)
        fd_ids, tmp_ids = tempfile.mkstemp(dir=folder, prefix=f"{pmcid}.ids.", suffix=".tmp")
        with os.fdopen(fd_ids, "w", encoding="utf-8") as ids_handle:
            ids_handle.write(json.dumps(ids))
        os.replace(tmp_ids, cached_ids)
        os.replace(tmp, cached)
    except OSError as exc:
        raise PaperTextError(f"{cache_dir}: the text cache cannot be used: {type(exc).__name__}: {exc}") from exc
    finally:
        Path(tmp).unlink(missing_ok=True)
        if tmp_ids is not None:
            Path(tmp_ids).unlink(missing_ok=True)
    return text, "fetched", ids
