"""The figure images of an open-access paper, fetched from the PMC Cloud Service and kept outside the repository.

``fetch_figures`` asks the PMC Article Datasets bucket (the route NLM names for automated retrieval) for the paper's
metadata, refuses a paper that is not in the PMC Open Access Subset, and downloads only the image files that the
article XML names inside its ``<fig>`` elements. Every file is checked against the MD5 the metadata states. Nothing
is tried twice. The files are for reading; the index says whether the paper's licence permits reuse.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.error
import xml.etree.ElementTree as ET

from a4b import paper_text
from a4b.paper_search import REUSE_LICENCES

BUCKET = "pmc-oa-opendata"
BASE = f"https://{BUCKET}.s3.amazonaws.com"
SOURCE = ("Data source: U.S. National Library of Medicine (NLM). NIH NLM NCBI PubMed Central (PMC) Article Datasets - "
          "Full-Text Biomedical and Life Sciences Journal Articles on AWS was accessed on {date} from "
          "https://registry.opendata.aws/ncbi-pmc.")
PAUSE_SECONDS = 0.5
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff", ".svg", ".webp", ".bmp"}
SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
HREF = "{http://www.w3.org/1999/xlink}href"
S3_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"


class FigureError(Exception):
    """The figures of a paper could not be fetched."""


class FigureRefused(FigureError):
    """The request is one this command does not serve: the paper is not in the PMC Open Access Subset, or the
    output folder is inside a git working tree."""


def _get(url: str, what: str) -> bytes:
    try:
        return paper_text._http_get(url)
    except urllib.error.HTTPError as exc:
        raise FigureError(f"{what}: the PMC Cloud Service answered HTTP {exc.code} for {url}") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise FigureError(f"{what}: request failed for {url}: {type(exc).__name__}: {exc}") from exc


def _latest_version(pmcid: str) -> int:
    url = f"{BASE}/?list-type=2&prefix=metadata/{pmcid}.&delimiter=/"
    body = _get(url, f"{pmcid}: listing versions")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise FigureError(f"{pmcid}: the version listing is not XML (a block or challenge page?); not retried") from exc
    if root.tag != f"{S3_NS}ListBucketResult":
        raise FigureError(f"{pmcid}: the version listing is not a bucket listing (a block or challenge page?); not retried")
    versions = []
    for key in root.iter(f"{S3_NS}Key"):
        match = re.fullmatch(rf"metadata/{pmcid}\.([0-9]+)\.json", key.text or "")
        if match:
            versions.append(int(match.group(1)))
    if not versions:
        raise FigureRefused(f"{pmcid}: the PMC open-access service does not offer this paper, so nothing is fetched")
    return max(versions)


def _media(meta: dict, prefix: str, key: str) -> dict[str, str]:
    """File name -> MD5 for the S3 addresses under ``key``; every address must sit under ``prefix`` and state an MD5."""
    value = meta.get(key)
    if value is None:
        return {}
    if not isinstance(value, (str, list)):
        raise FigureError(f"{key} is not a string or list of addresses: {value!r}")
    files: dict[str, str] = {}
    for url in [value] if isinstance(value, str) else value:
        match = re.fullmatch(re.escape(prefix) + r"(.+)\?md5=([0-9a-f]{32})", url if isinstance(url, str) else "")
        if not match:
            raise FigureError(f"{key} holds an address outside {prefix} or without an MD5: {url!r}")
        name, md5 = match.group(1), match.group(2)
        if files.get(name, md5) != md5:
            raise FigureError(f"{key} lists {name!r} more than once with different MD5s")
        files[name] = md5
    return files


def _figure_files(xml: bytes, media: dict[str, str], pmcid: str) -> list[dict]:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise FigureError(f"{pmcid}: the article XML does not parse (a block or challenge page?); not retried") from exc
    figures = []
    for fig in root.iter("fig"):
        label = fig.find("label")
        names = []
        for graphic in fig.iter("graphic"):
            href = graphic.get(HREF) or ""
            found = [href] if href in media else [n for n in media if Path(n).stem == href and Path(n).suffix.lower() in IMAGE_SUFFIXES]
            if len(found) != 1:
                raise FigureError(f"{pmcid}: figure graphic {href!r} matches {len(found)} files of the package, expected 1")
            name = found[0]
            if not SAFE_NAME.fullmatch(name):
                raise FigureError(f"{pmcid}: unsafe file name in the package, nothing written: {name!r}")
            if Path(name).suffix.lower() not in IMAGE_SUFFIXES:
                raise FigureError(f"{pmcid}: figure graphic {name!r} is not an image file")
            names.append(name)
        if names:
            text = paper_text._text_of(label) if label is not None else ""
            figures.append({"label": text or fig.get("id") or f"figure {len(figures) + 1}", "files": names})
    if not figures:
        raise FigureError(f"{pmcid}: the article XML names no figure image")
    seen: dict[str, str] = {}
    for name in (n for fig in figures for n in fig["files"]):
        if seen.setdefault(name.lower(), name) != name:
            raise FigureError(f"{pmcid}: figure file names differ only by case: {seen[name.lower()]!r} and {name!r}")
    return figures


def fetch_figures(pmcid: str, out_dir: str | Path) -> dict:
    """Download the figure images of ``pmcid`` into ``out_dir`` and return the index (figure label -> files).
    Raises ``FigureRefused`` for a paper or folder this command does not serve and ``FigureError`` for any failure."""
    if not re.fullmatch(r"PMC[0-9]+", str(pmcid)):
        raise ValueError(f"{pmcid!r}: not a PMCID (PMC followed by ASCII digits)")
    if not str(out_dir).strip():
        raise ValueError("--out must name a folder")
    out = Path(out_dir).resolve()
    tree = paper_text._inside_git_tree(Path(os.path.abspath(out_dir))) or paper_text._inside_git_tree(out)
    if tree is not None:
        raise FigureRefused(f"{out_dir}: this folder is inside a git repository ({tree}); paper files must not be "
                            "committed, so name a folder outside any repository")
    version = _latest_version(pmcid)
    prefix = f"s3://{BUCKET}/{pmcid}.{version}/"
    time.sleep(PAUSE_SECONDS)
    try:
        meta = json.loads(_get(f"{BASE}/metadata/{pmcid}.{version}.json", f"{pmcid}: metadata"))
    except ValueError as exc:
        raise FigureError(f"{pmcid}: the metadata is not JSON (a block or challenge page?); not retried") from exc
    if not isinstance(meta, dict) or meta.get("pmcid") != pmcid:
        raise FigureError(f"{pmcid}: the metadata is not about this paper")
    licence = meta.get("license_code")
    if meta.get("is_pmc_openaccess") is not True:
        raise FigureRefused(f"{pmcid}: the service does not list this paper in the PMC Open Access Subset "
                            f"(is_pmc_openaccess: {meta.get('is_pmc_openaccess')!r}), so nothing is fetched")
    xml_name, xml_md5 = next(iter(_media(meta, prefix, "xml_url").items()), (None, None))
    if xml_name != f"{pmcid}.{version}.xml":
        raise FigureError(f"{pmcid}: the metadata names no article XML")
    media = _media(meta, prefix, "media_urls")
    time.sleep(PAUSE_SECONDS)
    xml = _get(f"{BASE}/{pmcid}.{version}/{xml_name}", f"{pmcid}: article XML")
    if hashlib.md5(xml).hexdigest() != xml_md5:
        raise FigureError(f"{pmcid}: the article XML does not match its stated MD5 (a block or challenge page?); not retried")
    figures = _figure_files(xml, media, pmcid)
    to_fetch = []
    try:
        for name in dict.fromkeys(n for fig in figures for n in fig["files"]):
            target = out / name
            if target.parent != out:
                raise FigureError(f"{pmcid}: unsafe file name in the package: {name!r}")
            if target.is_symlink():
                raise FigureError(f"{target}: already there as a symbolic link; it is not overwritten")
            if target.exists():
                if not target.is_file() or hashlib.md5(target.read_bytes()).hexdigest() != media[name]:
                    raise FigureError(f"{target}: already there and not the file the service states; it is not overwritten")
                continue
            to_fetch.append(name)
        out.mkdir(parents=True, exist_ok=True)
        for name in to_fetch:
            time.sleep(PAUSE_SECONDS)
            body = _get(f"{BASE}/{pmcid}.{version}/{name}", f"{pmcid}: {name}")
            if hashlib.md5(body).hexdigest() != media[name]:
                raise FigureError(f"{pmcid}: {name} does not match its stated MD5 (a block or challenge page where an "
                                  "image was expected?); not written and not retried")
            fd, tmp = tempfile.mkstemp(dir=out, prefix=f"{name}.", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(body)
                os.replace(tmp, out / name)
            finally:
                Path(tmp).unlink(missing_ok=True)
    except OSError as exc:
        raise FigureError(f"{out_dir}: the output folder cannot be used: {type(exc).__name__}: {exc}") from exc
    known = isinstance(licence, str) and bool(licence.strip())
    return {"pmcid": pmcid, "version": version, "licence": licence if known else "unknown",
            "licence_permits_reuse": known and licence.lower() in REUSE_LICENCES,
            "source": SOURCE.format(date=datetime.now(timezone.utc).date().isoformat()),
            "selection": "images named by <graphic> inside <fig> elements of the article XML", "figures": figures}
