"""KAN-132: a catalogue of the papers cited on one disease's imported edges, with metadata, status and ranked views.

Papers are seeded from the publication IDs on the imported `assertions` and `evidence` tables, extended by a
hand-written list of IDs, and described by metadata only (title, year, journal, IDs, access fields, data-accession
mentions). No abstract and no paper text is requested into the output or kept in the cache. Metadata comes from
Europe PMC, with NCBI E-utilities as a fallback for PubMed IDs Europe PMC does not return.

`papers.csv` holds what comes from the paper itself. Everything derived from which sources cite a paper (sources,
genes, edge counts, text-mining mark, rank) is written per licence view, and each citing source is a link that
carries its own licence layer.
"""

from __future__ import annotations

import csv
from datetime import date
import hashlib
import html
import http.client
import io
import json
from pathlib import Path
import re
import subprocess
import time
import urllib.parse
import urllib.request

from a4b._common import LAYERS, import_datasets_module, prepare_out_dir, read_regular_file, strictest, write_bytes_new

EPMC_SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
EPMC_ANNOTATIONS = "https://www.ebi.ac.uk/europepmc/annotations_api/annotationsByArticleIds"
NCBI_ESUMMARY = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
USER_AGENT = "Python-urllib/3"
EPMC_PAUSE = 0.25
NCBI_PAUSE = 0.4
RETRIES = 3
RETRY_PAUSE = 5.0
SEARCH_BATCH = 25
ANNOTATION_BATCH = 8
NCBI_BATCH = 100
CACHE_SHAPE = 3

STATUSES = ["listed", "taken", "claims_extracted", "data_recomputed", "verified"]
TEXT_MINING_SOURCES = {"europepmc"}
# Data-repository accession types in Europe PMC's accession-number annotations, kept whether or not a given slice
# contains them. ENA counts only for project, study, sample, experiment and run accessions, not single sequences.
REPOSITORY_TYPES = {"GEO", "EGA", "dbGaP", "ArrayExpress", "BioProject", "BioSample", "SRA", "PRIDE", "MetaboLights",
                    "BioStudies", "EMDB", "EMPIAR"}
ENA_DATA_ID = re.compile(r"PRJ[EDN][A-Z]\d+|[EDS]R[PRSXA]\d+")
STRUCTURE_TYPES = {"PDBe"}
# Repository DOIs arrive from the annotation service typed as DOI and are recognised by prefix. Each is only a
# repository DOI mentioned (it may be software, a preregistration or another paper's files); the second field says
# whether it counts as a data-accession mention for ranking.
REPOSITORY_DOI_PREFIXES = {
    "10.17632": ("MendeleyData", True), "10.5061": ("Dryad", True), "10.7910": ("Dataverse", True),
    "10.1594": ("PANGAEA", True), "10.5281": ("Zenodo", False), "10.6084": ("Figshare", False),
    "10.17605": ("OSF", False), "10.7303": ("Synapse", False),
}
RELATION_TYPES = {"Preprint of", "Update in", "Preprint in", "Update of"}
PREPRINT_SIDE = {"Preprint of", "Update in"}

VIEWS = {
    "open_core": ["open_core"],
    "combined_open_core_share_alike": ["open_core", "share_alike"],
    "internal_all_layers": list(LAYERS),
}
VIEW_FILES = {
    "open_core": "view_open_core.csv",
    "combined_open_core_share_alike": "view_combined_open_core_share_alike.csv",
    "internal_all_layers": "view_internal_all_layers_NOT_FOR_PUBLISHING.csv",
}
PUBLIC_VIEWS = ["open_core", "combined_open_core_share_alike"]
LINKS_FILE = "paper_source_links_internal_NOT_FOR_PUBLISHING.csv"
INTERNAL_EXCLUSIONS_FILE = "exclusions_internal_NOT_FOR_PUBLISHING.csv"
LEFT_FILE = "left_the_edges_internal_NOT_FOR_PUBLISHING.csv"
INTERNAL_SUMMARY_FILES = ("summary_internal_NOT_FOR_PUBLISHING.md", "summary_internal_NOT_FOR_PUBLISHING.json")
RANK_RULE = (
    "Only papers whose status is `listed` are ranked. A paper with any other status is already in the map: it "
    "appears in a block at the top of each view, with its status and no rank. Among listed papers, within each view "
    "and using only the links whose licence layer is in that view: (1) papers with at least one link from a "
    "curated source come first, then papers whose visible links are all text mining, then papers with no visible "
    "link; (2) within each, open access in Europe PMC's flag with at least one data-accession mention first; (3) "
    "then the number of edges the visible links bear on, larger first; (4) then the paper ID. rank_group is 1 for "
    "curated, open access with a data-accession mention; 2 for other curated papers; 3 for text-mining only, open "
    "access with a mention; 4 for other text-mining-only papers; 5 for papers with no visible link (including "
    "papers added by hand). A data-accession mention is an accession string found in the paper's text; it is not "
    "proof that the paper deposited data. Structure IDs are listed in structure_ids and do not count. A repository "
    "DOI mentioned is listed in repository_dois and counts only for Mendeley Data, Dryad, Dataverse and PANGAEA."
)
PAPER_COLUMNS = [
    "paper_id", "pmid", "pmcid", "doi", "other_ids", "title", "year", "journal", "record_type",
    "europe_pmc_open_access", "pmc_copy", "open_access_licence", "data_accession_mentioned", "data_accessions",
    "repository_dois", "structure_ids", "status", "status_note", "hand_added", "metadata_source",
]
VIEW_COLUMNS = [
    "block", "rank", "rank_group", "paper_id", "title", "year", "status", "published_version", "preprint",
    "evidence_link", "n_edges", "genes", "sources", "text_mining_only", "europe_pmc_open_access",
    "data_accession_mentioned",
]
LINK_COLUMNS = ["paper_id", "source", "licence_layer", "text_mining", "n_edges", "edges"]
EXCLUSION_COLUMNS = ["id", "reason", "in_catalogue"]
INTERNAL_EXCLUSION_COLUMNS = ["id", "reason", "in_catalogue", "n_edges", "sources"]
PAIR_COLUMNS = ["preprint_id", "published_id", "preprint_paper_id", "published_paper_id", "both_in_catalogue",
                "relation_found_on"]
LEFT_COLUMNS = ["paper_id", "title", "previous_status", "kept_in_new_catalogue", "reason"]

_EPMC_FIELDS = ["id", "source", "pmid", "pmcid", "doi", "title", "pubYear", "isOpenAccess", "license"]
_ID_FORMS = {"pmid": re.compile(r"\d+"), "pmcid": re.compile(r"PMC\d+"), "ppr": re.compile(r"PPR\d+")}


def http_get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def id_kind(raw: str) -> str | None:
    for kind, pattern in _ID_FORMS.items():
        if pattern.fullmatch(raw):
            return kind
    return None


def normalise_id(raw: str) -> str:
    raw = raw.strip()
    if raw.upper().startswith("PMID:"):
        raw = raw[5:].strip()
    return raw.upper() if raw.upper().startswith(("PMC", "PPR")) else raw


def read_id_list(path: str | Path) -> list[str]:
    ids = []
    for line in read_regular_file(path).decode().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            ids.append(normalise_id(line))
    return ids


def read_statuses(path: str | Path) -> dict[str, tuple[str, str]]:
    """Read a CSV with columns id, status and optionally note; every status must be in STATUSES, one line per ID."""
    rows = list(csv.DictReader(read_regular_file(path).decode().splitlines()))
    if not rows or not {"id", "status"} <= set(rows[0]):
        raise ValueError(f"{path}: needs the columns id and status")
    out = {}
    for r in rows:
        if r["status"] not in STATUSES:
            raise ValueError(f"{path}: status {r['status']!r} for {r['id']} is not one of {STATUSES}")
        key = normalise_id(r["id"])
        if key in out:
            raise ValueError(f"{path}: {key} has more than one status line")
        out[key] = (r["status"], r.get("note") or "")
    return out


def seed_from_tables(assertions, evidence) -> dict[str, dict]:
    """Map each publication ID on the imported rows to its links: one per citing source, with that source's layers,
    edges and genes.

    An edge is an assertion. An evidence row bears on the assertion it hangs from, so its papers count for that edge.
    """
    a = {r["assertion_id"]: r for r in assertions.to_pylist()}
    seeds: dict[str, dict] = {}

    def add(pub_ids, assertion_id, source, layer):
        row = a[assertion_id]
        genes = {row[f"{end}_name"] or row[f"{end}_id"] for end in ("subject", "object") if row[f"{end}_type"] == "gene"}
        for pub in pub_ids:
            link = seeds.setdefault(normalise_id(pub), {}).setdefault(
                source, {"layers": set(), "edges": set(), "genes": set()})
            link["layers"].add(layer)
            link["edges"].add(assertion_id)
            link["genes"] |= genes

    for r in assertions.to_pylist():
        add(r["publication_ids"], r["assertion_id"], r["original_source"], r["licence_layer"])
    for r in evidence.to_pylist():
        add(r["publication_ids"], r["assertion_id"], r["datasource_id"], r["licence_layer"])
    return seeds


class Cache:
    """Sanitised API responses, one JSON file per request with its fetch date.

    Files are written only to `directory`. `read_dir`, an earlier build's cache, is only read: the entries used are
    copied into `directory`. An entry is reused when its shape is in `accept_shapes`; an old unwrapped file is
    re-trimmed by `migrate`; anything else is fetched again.
    """

    def __init__(self, directory: str | Path, read_dir: str | Path | None = None, refetch: set[str] | None = None):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.read_dir = Path(read_dir) if read_dir else None
        if self.read_dir and not self.read_dir.is_dir():
            raise FileNotFoundError(f"cache folder to read is missing: {self.read_dir}")
        self.refetch = refetch or set()
        self.dates: set[str] = set()

    def get(self, url: str, sanitise, migrate=None, force: bool = False, accept_shapes=(CACHE_SHAPE,)):
        name = hashlib.sha256(url.encode()).hexdigest()[:24] + ".json"
        path = self.dir / name
        if not force:
            if path.exists():
                entry = json.loads(path.read_text())
                self.dates.add(entry["fetched"])
                return entry["data"]
            if self.read_dir and (self.read_dir / name).exists():
                old = self.read_dir / name
                raw = json.loads(old.read_text())
                if isinstance(raw, dict) and raw.get("shape") in accept_shapes:
                    entry = {k: v for k, v in raw.items() if k != "endpoint"}
                    entry["request"] = url.split("?")[0].rsplit("/", 1)[-1]
                elif isinstance(raw, dict) and "shape" in raw:
                    entry = None
                elif migrate is not None:
                    entry = {"shape": CACHE_SHAPE, "fetched": date.fromtimestamp(old.stat().st_mtime).isoformat(),
                             "request": url.split("?")[0].rsplit("/", 1)[-1], "data": migrate(raw)}
                else:
                    entry = None
                if entry is not None:
                    path.write_text(json.dumps(entry, sort_keys=True))
                    self.dates.add(entry["fetched"])
                    return entry["data"]
        last = None
        for attempt in range(RETRIES):
            try:
                data = sanitise(json.loads(http_get(url)))
                break
            except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
                last = e
                time.sleep(RETRY_PAUSE * (attempt + 1))
        else:
            raise RuntimeError(f"{RETRIES} attempts failed for {url.split('?')[0].rsplit('/', 1)[-1]}: {type(last).__name__}: {last}")
        today = date.today().isoformat()
        path.write_text(json.dumps({"shape": CACHE_SHAPE, "fetched": today, "request": url.split("?")[0].rsplit("/", 1)[-1],
                                    "data": data}, sort_keys=True))
        self.dates.add(today)
        return data


def _keep_epmc(result: dict) -> dict:
    kept = {k: result[k] for k in _EPMC_FIELDS if k in result}
    kept["journal"] = (((result.get("journalInfo") or {}).get("journal") or {}).get("title")
                       or (result.get("bookOrReportDetails") or {}).get("publisher"))
    kept["pub_types"] = list((result.get("pubTypeList") or {}).get("pubType") or [])
    kept["relations"] = [{"type": c["type"], "source": c.get("source"), "id": c.get("id")}
                         for c in (result.get("commentCorrectionList") or {}).get("commentCorrection") or []
                         if c.get("type") in RELATION_TYPES]
    return kept


def _data_accession(a: dict) -> tuple[str, str] | None:
    """Classify an accession annotation as ("data" | "structure" | "doi" | "doi_rank", label), or None for others.

    "doi" is a repository DOI mentioned; "doi_rank" is one that also counts as a data-accession mention.
    """
    if a["type"] in REPOSITORY_TYPES or (a["type"] == "ENA" and ENA_DATA_ID.fullmatch(a["id"])):
        return "data", f"{a['type']}:{a['id']}"
    if a["type"] in STRUCTURE_TYPES:
        return "structure", f"{a['type']}:{a['id']}"
    if a["type"] == "DOI":
        doi = a["id"].split("#")[0]
        for prefix, (name, raises) in REPOSITORY_DOI_PREFIXES.items():
            if doi.startswith(prefix + "/"):
                return ("doi_rank" if raises else "doi"), f"{name}:{doi}"
    return None


def _filter_annotations(payload: list) -> list:
    return [{"source": r["source"], "extId": r["extId"],
             "accessions": [a for a in r["accessions"] if _data_accession(a)]} for r in payload]


def _keep_annotations(payload: list) -> list:
    return _filter_annotations([
        {"source": r["source"], "extId": r["extId"],
         "accessions": [{"id": a["exact"], "type": a.get("subType")} for a in r.get("annotations") or []]}
        for r in payload])


def _keep_ncbi(payload: dict) -> dict:
    result = payload["result"]
    keep = ("title", "pubdate", "source", "articleids", "error")
    return {uid: {k: result[uid][k] for k in keep if k in result[uid]} for uid in result.get("uids", [])}


def _search_query(kind: str, ids: list[str]) -> str:
    if kind == "pmcid":
        return " OR ".join(f"PMCID:{i}" for i in ids)
    source = "MED" if kind == "pmid" else "PPR"
    return f"SRC:{source} AND (" + " OR ".join(f"EXT_ID:{i}" for i in ids) + ")"


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", html.unescape(text or ""))).strip()


def _record_from_epmc(r: dict) -> dict:
    flag = r.get("isOpenAccess")
    return {
        "pmid": r.get("pmid") or (r["id"] if r.get("source") == "MED" else ""),
        "pmcid": r.get("pmcid") or "", "doi": r.get("doi") or "", "title": clean_text(r.get("title")),
        "year": r.get("pubYear") or "", "journal": clean_text(r.get("journal")),
        "record_type": ";".join(r.get("pub_types") or []),
        "europe_pmc_open_access": {"Y": "yes", "N": "no"}.get(flag, "unknown"),
        "open_access_licence": r.get("license") or "", "metadata_source": "europe_pmc",
        "ppr": r["id"] if r.get("source") == "PPR" else "", "ext": f"{r['source']}:{r['id']}",
        "relations": r.get("relations") or [],
    }


def _record_from_ncbi(pmid: str, r: dict) -> dict:
    ids = {a["idtype"]: a["value"] for a in r.get("articleids", [])}
    return {
        "pmid": pmid, "pmcid": ids.get("pmc", ""), "doi": ids.get("doi", ""), "title": clean_text(r.get("title")),
        "year": (r.get("pubdate") or "")[:4], "journal": clean_text(r.get("source")), "record_type": "",
        "europe_pmc_open_access": "unknown", "open_access_licence": "", "metadata_source": "pubmed", "ppr": "",
        "ext": f"MED:{pmid}", "relations": [],
    }


def resolve_ids(ids: list[str], cache: Cache) -> tuple[dict[str, dict], dict[str, str]]:
    """Look up metadata for each ID. Returns (records by ID, reason by unresolved ID)."""
    records: dict[str, dict] = {}
    failures: dict[str, str] = {}
    by_kind: dict[str, list[str]] = {"pmid": [], "pmcid": [], "ppr": []}
    for i in sorted(set(ids)):
        kind = id_kind(i)
        if kind is None:
            failures[i] = "ID is not a PubMed ID, PMC ID or preprint ID"
        else:
            by_kind[kind].append(i)

    def search(kind: str, batch: list[str], force: bool = False) -> None:
        params = {"query": _search_query(kind, batch), "format": "json", "resultType": "core", "pageSize": 100}
        url = EPMC_SEARCH + "?" + urllib.parse.urlencode(params)
        try:
            payload = cache.get(url, lambda p: [_keep_epmc(r) for r in p["resultList"]["result"]], force=force,
                                accept_shapes=(2, CACHE_SHAPE))
        except RuntimeError as e:
            failures.update({i: f"Europe PMC request failed: {e}" for i in batch})
            return
        time.sleep(EPMC_PAUSE)
        field = {"pmid": "pmid", "pmcid": "pmcid", "ppr": "id"}[kind]
        hits = {r.get(field): r for r in payload}
        records.update({i: _record_from_epmc(hits[i]) for i in batch if i in hits})

    for kind, group in by_kind.items():
        forced = [i for i in group if i in cache.refetch]
        for i in forced:
            search(kind, [i], force=True)
        rest = [i for i in group if i not in cache.refetch]
        for start in range(0, len(rest), SEARCH_BATCH):
            search(kind, rest[start:start + SEARCH_BATCH])
        # a batch query can silently omit records that a single-ID query returns
        for i in rest:
            if i not in records and i not in failures:
                search(kind, [i])
    missing = [i for i in by_kind["pmid"] if i not in records and i not in failures]
    for start in range(0, len(missing), NCBI_BATCH):
        batch = missing[start:start + NCBI_BATCH]
        params = {"db": "pubmed", "id": ",".join(batch), "retmode": "json"}
        url = NCBI_ESUMMARY + "?" + urllib.parse.urlencode(params)
        try:
            payload = cache.get(url, _keep_ncbi, migrate=lambda d: d, force=any(i in cache.refetch for i in batch),
                                accept_shapes=(2, CACHE_SHAPE))
        except RuntimeError as e:
            failures.update({i: f"Europe PMC had no record and the PubMed request failed: {e}" for i in batch})
            continue
        time.sleep(NCBI_PAUSE)
        for i in batch:
            if i in payload and "error" not in payload[i]:
                records[i] = _record_from_ncbi(i, payload[i])
    for i in sorted(set(ids)):
        if i not in records and i not in failures:
            failures[i] = ("no record in Europe PMC or PubMed" if id_kind(i) == "pmid"
                           else "no record in Europe PMC (PubMed is not queried for this ID form)")
    return records, failures


def fetch_accessions(records: dict[str, dict], cache: Cache) -> tuple[dict[str, dict], dict[str, str]]:
    """Accession mentions by ID, from Europe PMC's accession-number annotations.

    These are accessions mentioned in the paper, not a check that the paper deposited them. Only the accession text
    and its type are kept, and only for types this module uses; the annotation context text is dropped. An article
    missing from a batch response is asked for again alone. Returns ({id: {"data": [...], "structure": [...]}},
    {id: reason} for IDs whose lookup failed or returned nothing).
    """
    refs = {i: (f"MED:{r['pmid']}" if r["pmid"] else f"PPR:{r['ppr']}" if r["ppr"] else f"PMC:{r['pmcid']}")
            for i, r in records.items()}
    found = {i: {"data": [], "structure": [], "doi": [], "doi_rank": []} for i in records}
    problems: dict[str, str] = {}

    def lookup(ids: list[str], force: bool = False) -> dict[str, dict]:
        params = {"articleIds": ",".join(refs[i] for i in ids), "type": "Accession Numbers", "format": "JSON"}
        url = EPMC_ANNOTATIONS + "?" + urllib.parse.urlencode(params)
        payload = cache.get(url, _keep_annotations, migrate=_filter_annotations, force=force)
        time.sleep(EPMC_PAUSE)
        return {f"{p['source']}:{p['extId']}": p for p in payload}

    def take(i: str, hit: dict) -> None:
        for a in hit["accessions"]:
            kind, label = _data_accession(a)
            found[i][kind].append(label)
        found[i] = {k: sorted(set(v)) for k, v in found[i].items()}

    ids = sorted(refs)
    forced = [i for i in ids if i in cache.refetch]
    for i in forced:
        try:
            hit = lookup([i], force=True).get(refs[i])
        except RuntimeError as e:
            problems[i] = f"accession lookup request failed: {e}"
            continue
        if hit:
            take(i, hit)
        else:
            problems[i] = "no annotation record returned for this article"
    ids = [i for i in ids if i not in cache.refetch]
    for start in range(0, len(ids), ANNOTATION_BATCH):
        batch = ids[start:start + ANNOTATION_BATCH]
        try:
            by_ref = lookup(batch)
        except RuntimeError as e:
            problems.update({i: f"accession lookup request failed: {e}" for i in batch})
            continue
        for i in batch:
            if refs[i] in by_ref:
                take(i, by_ref[refs[i]])
                continue
            try:
                hit = lookup([i]).get(refs[i])
            except RuntimeError as e:
                problems[i] = f"accession lookup request failed: {e}"
                continue
            if hit:
                take(i, hit)
            else:
                problems[i] = "no annotation record returned for this article, also on a single-ID retry"
    return found, problems


def _code_state() -> str:
    here = Path(__file__).resolve().parent
    try:
        commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=here, capture_output=True, text=True,
                                check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=here,
                               capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown (not a git checkout)"
    return commit + (" (uncommitted changes)" if dirty else "")


def _union_groups(raw_ids: list[str], records: dict[str, dict]) -> list[list[str]]:
    """Group raw IDs whose records share a PubMed ID, PMC ID, preprint ID or DOI."""
    parent = {i: i for i in raw_ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner: dict[str, str] = {}
    for raw in raw_ids:
        rec = records[raw]
        for ident in (rec["pmid"] and "pmid:" + rec["pmid"], rec["pmcid"] and "pmc:" + rec["pmcid"],
                      rec["ppr"] and "ppr:" + rec["ppr"], rec["doi"] and "doi:" + rec["doi"].lower(), "raw:" + raw):
            if ident:
                if ident in owner:
                    parent[find(raw)] = find(owner[ident])
                else:
                    owner[ident] = raw
    groups: dict[str, list[str]] = {}
    for raw in raw_ids:
        groups.setdefault(find(raw), []).append(raw)
    return list(groups.values())


def _merge_group(group: list[str], records: dict[str, dict]) -> tuple[str, dict, list[str]]:
    """Return (paper_id, merged record, all IDs of the records) for raw IDs that are one work."""
    recs = [records[r] for r in group]
    with_pmid = sorted((r for r in recs if r["pmid"]), key=lambda r: int(r["pmid"]))
    lead = (with_pmid or sorted(recs, key=lambda r: (not r["pmcid"], r["pmcid"], r["ppr"])))[0]
    merged = dict(lead)
    for field in ("pmcid", "doi", "title", "year", "journal"):
        merged[field] = lead[field] or next((r[field] for r in recs if r[field]), "")
    ids = sorted({x for r in recs for x in (r["pmid"], r["pmcid"], r["ppr"]) if x})
    paper_id = f"PMID:{merged['pmid']}" if merged["pmid"] else merged["pmcid"] or merged["ppr"]
    return paper_id, merged, ids


def _read_previous(previous_dir: Path) -> list[dict]:
    path = previous_dir / "papers.csv"
    if not path.is_file():
        raise FileNotFoundError(f"required input missing: {path}")
    return list(csv.DictReader(read_regular_file(path).decode().splitlines()))


def _previous_idents(row: dict) -> list[str]:
    idents = [row["paper_id"], row.get("pmid", ""), row.get("pmcid", ""), row.get("doi", "").lower(),
              *row.get("other_ids", "").split(";")]
    return [i for i in idents if i]


def _rank_view(papers: list[dict], layers: list[str], versions: dict[str, dict[str, set]]) -> list[dict]:
    rows = []
    for p in papers:
        visible = {s: l for s, l in p["links"].items() if l["layer"] in layers}
        tm_only = bool(visible) and set(visible) <= TEXT_MINING_SOURCES
        top = p["europe_pmc_open_access"] == "yes" and p["data_accession_mentioned"]
        group = 5 if not visible else 2 * tm_only + (1 if top else 2)
        edges = set().union(*(l["edges"] for l in visible.values())) if visible else set()
        genes = set().union(*(l["genes"] for l in visible.values())) if visible else set()
        listed = p["status"] == "listed"
        rows.append({
            "block": "to_read_next" if listed else "already_in_map",
            "rank_group": group if listed else "", "paper_id": p["paper_id"], "title": p["title"], "year": p["year"],
            "status": p["status"], "published_version": ";".join(sorted(versions["published"].get(p["paper_id"], ()))),
            "preprint": ";".join(sorted(versions["preprint"].get(p["paper_id"], ()))),
            "evidence_link": "yes" if visible else "no_visible_link_in_this_view", "n_edges": len(edges),
            "genes": ";".join(sorted(genes)), "sources": ";".join(sorted(visible)),
            "text_mining_only": tm_only if visible else "", "europe_pmc_open_access": p["europe_pmc_open_access"],
            "data_accession_mentioned": p["data_accession_mentioned"],
            "_key": (listed, (group - 1) // 2 if group < 5 else 2, not top, -len(edges), p["paper_id"]),
        })
    rows.sort(key=lambda r: r["_key"])
    rank = 0
    for r in rows:
        if r["block"] == "to_read_next":
            rank += 1
        r["rank"] = rank if r["block"] == "to_read_next" else ""
        del r["_key"]
    return rows


def _open_core_visible(links: dict[str, dict]) -> bool:
    return any(strictest(l["layers"]) in VIEWS["open_core"] for l in links.values())


def build_catalogue(tables_dir: str | Path, out_dir: str | Path, added_ids: list[str] | None = None,
                    statuses: dict[str, tuple[str, str]] | None = None, cache_dir: str | Path | None = None,
                    previous_dir: str | Path | None = None, refetch: list[str] | None = None) -> dict:
    """Build the catalogue. Returns the internal summary, which holds every count."""
    read_table = import_datasets_module("a4b.imports", "build_paper_catalogue").read_table
    tables_dir = Path(tables_dir)
    summary_path = tables_dir / "build_summary.json"
    for name in ("assertions.parquet", "evidence.parquet", "build_summary.json"):
        if not (tables_dir / name).is_file():
            raise FileNotFoundError(f"required input missing: {tables_dir / name}")
    build = json.loads(read_regular_file(summary_path))

    assertions = read_table(tables_dir / "assertions.parquet", "assertions")
    evidence = read_table(tables_dir / "evidence.parquet", "evidence")
    seeds = seed_from_tables(assertions, evidence)
    added = [normalise_id(i) for i in (added_ids or [])]
    statuses = statuses or {}
    previous = _read_previous(Path(previous_dir)) if previous_dir else None
    prev_alias = {}
    for row in previous or []:
        for ident in _previous_idents(row):
            prev_alias[ident] = row

    out = prepare_out_dir(out_dir, ["papers.csv", LINKS_FILE, "exclusions.csv", INTERNAL_EXCLUSIONS_FILE,
                                    "preprint_pairs.csv", LEFT_FILE, "summary.md", "summary.json",
                                    *INTERNAL_SUMMARY_FILES, *VIEW_FILES.values()])
    cache = Cache(out / "cache", read_dir=cache_dir, refetch={normalise_id(i) for i in refetch or []})

    kept_from_previous = set()
    for given in statuses:
        row = prev_alias.get(given) or prev_alias.get(given.lower())
        if row:
            raw = next((i for i in (row.get("pmid", ""), row.get("pmcid", ""), *row.get("other_ids", "").split(";"))
                        if i and id_kind(i)), None)
            if raw:
                kept_from_previous.add(raw)
    wanted = set(seeds) | set(added) | kept_from_previous
    records, failures = resolve_ids(sorted(wanted), cache)
    accessions, accession_problems = fetch_accessions(records, cache)

    groups = _union_groups(sorted(records), records)
    papers: list[dict] = []
    alias: dict[str, str] = {}
    for group in groups:
        paper_id, rec, ids = _merge_group(group, records)
        links: dict[str, dict] = {}
        for raw in group:
            for src, l in seeds.get(raw, {}).items():
                m = links.setdefault(src, {"layers": set(), "edges": set(), "genes": set()})
                for k in m:
                    m[k] |= l[k]
        for l in links.values():
            l["layer"] = strictest(l["layers"])
        found = {k: sorted({x for raw in group for x in accessions[raw][k]}) for k in accessions[group[0]]}
        papers.append({
            **{k: rec[k] for k in ("pmid", "pmcid", "doi", "title", "year", "journal", "record_type",
                                   "europe_pmc_open_access", "open_access_licence", "metadata_source")},
            "paper_id": paper_id, "other_ids": ";".join(ids), "pmc_copy": "yes" if rec["pmcid"] else "no",
            "data_accession_mentioned": bool(found["data"] or found["doi_rank"]),
            "data_accessions": ";".join(found["data"]), "repository_dois": ";".join(found["doi"] + found["doi_rank"]),
            "structure_ids": ";".join(found["structure"]), "status": "listed", "status_note": "",
            "hand_added": any(raw in added for raw in group), "links": links, "records": [records[r] for r in group],
            "problem": next((accession_problems[r] for r in group if r in accession_problems), ""),
        })
        for a in [paper_id, *group, *ids, rec["doi"].lower()]:
            if a:
                alias[a] = paper_id
    by_id = {p["paper_id"]: p for p in papers}

    given_to_paper: dict[str, str] = {}
    for given, (status, note) in statuses.items():
        key = alias.get(given) or alias.get(given.lower())
        if key is None:
            raise ValueError(f"status given for {given}, which is never known: it is not on any imported edge, not "
                             f"in the ID list and not in the previous catalogue")
        if key in given_to_paper:
            raise ValueError(f"{given} and {given_to_paper[key]} are the same paper ({key}) and both carry a status")
        given_to_paper[key] = given
        by_id[key]["status"], by_id[key]["status_note"] = status, note

    papers.sort(key=lambda p: p["paper_id"])
    paper_rows = [{**{c: p[c] for c in PAPER_COLUMNS if c != "hand_added"},
                   "hand_added": "yes" if p["hand_added"] else "no"} for p in papers]

    ext_paper = {r["ext"]: p["paper_id"] for p in papers for r in p["records"]}
    ext_paper.update({f"MED:{r['pmid']}": p["paper_id"] for p in papers for r in p["records"] if r["pmid"]})
    pairs: dict[tuple[str, str], dict] = {}
    for p in papers:
        for r in p["records"]:
            for rel in r["relations"]:
                other = f"{rel['source']}:{rel['id']}"
                pre, pub = (r["ext"], other) if rel["type"] in PREPRINT_SIDE else (other, r["ext"])
                a, b = ext_paper.get(pre, ""), ext_paper.get(pub, "")
                if a and a == b:
                    continue
                pairs.setdefault((a, b) if a and b else (pre, pub), {
                    "preprint_id": pre, "published_id": pub, "preprint_paper_id": a, "published_paper_id": b,
                    "both_in_catalogue": "yes" if a and b else "no", "relation_found_on": r["ext"]})
    pair_rows = [pairs[k] for k in sorted(pairs)]
    versions: dict[str, dict[str, set]] = {"published": {}, "preprint": {}}
    for r in pair_rows:
        if r["both_in_catalogue"] == "yes":
            versions["published"].setdefault(r["preprint_paper_id"], set()).add(r["published_paper_id"])
            versions["preprint"].setdefault(r["published_paper_id"], set()).add(r["preprint_paper_id"])

    view_rows = {v: _rank_view(papers, layers, versions) for v, layers in VIEWS.items()}
    links_rows = [{"paper_id": p["paper_id"], "source": s, "licence_layer": l["layer"],
                   "text_mining": s in TEXT_MINING_SOURCES, "n_edges": len(l["edges"]),
                   "edges": ";".join(sorted(l["edges"]))}
                  for p in papers for s, l in sorted(p["links"].items())]

    private = set(added) | kept_from_previous
    excl, public_excl = [], []
    for i, reason in sorted(failures.items()):
        links = seeds.get(i, {})
        row = {"id": i, "reason": reason, "in_catalogue": "no",
               "n_edges": len(set().union(*(l["edges"] for l in links.values()))) if links else 0,
               "sources": ";".join(sorted(links))}
        excl.append(row)
        if i in private or _open_core_visible(links):
            public_excl.append(row)
    for p in papers:
        if p["problem"]:
            row = {"id": p["paper_id"], "reason": p["problem"] + "; paper kept, its data-accession mentions may be "
                   "missing", "in_catalogue": "yes",
                   "n_edges": len(set().union(*(l["edges"] for l in p["links"].values()))) if p["links"] else 0,
                   "sources": ";".join(sorted(p["links"]))}
            excl.append(row)
            public_excl.append(row)

    left_rows = None
    if previous is not None:
        left_rows = []
        for old in previous:
            key = next((alias[i] for i in _previous_idents(old) if i in alias), None)
            on_edges = key is not None and bool(by_id[key]["links"])
            deliberately_listed = key is not None and by_id[key]["hand_added"]
            if on_edges or deliberately_listed:
                continue
            was_added = old.get("hand_added") == "yes" or old.get("origin") == "hand_added"
            left_rows.append({
                "paper_id": old["paper_id"], "title": old["title"], "previous_status": old["status"],
                "kept_in_new_catalogue": "yes" if key else "no",
                "reason": ("no longer in the ID list" if was_added else "no longer on any imported edge")
                + (", and no longer on any edge" if was_added else "")
                + ("; kept because it has a status" if key else "; not kept")})

    public, internal = _summaries(build, seeds, added, papers, view_rows, public_excl, excl, failures, pair_rows,
                                  left_rows, records, cache)
    _write_csv(out / "papers.csv", PAPER_COLUMNS, paper_rows)
    for v, fname in VIEW_FILES.items():
        _write_csv(out / fname, VIEW_COLUMNS, view_rows[v])
    _write_csv(out / LINKS_FILE, LINK_COLUMNS, links_rows)
    _write_csv(out / "exclusions.csv", EXCLUSION_COLUMNS, [{k: r[k] for k in EXCLUSION_COLUMNS} for r in public_excl])
    _write_csv(out / INTERNAL_EXCLUSIONS_FILE, INTERNAL_EXCLUSION_COLUMNS, excl)
    _write_csv(out / "preprint_pairs.csv", PAIR_COLUMNS, pair_rows)
    if left_rows is not None:
        _write_csv(out / LEFT_FILE, LEFT_COLUMNS, left_rows)
    write_bytes_new(out / "summary.json", (json.dumps(public, indent=2) + "\n").encode())
    write_bytes_new(out / "summary.md", _summary_md(public, None).encode())
    write_bytes_new(out / INTERNAL_SUMMARY_FILES[1], (json.dumps(internal, indent=2) + "\n").encode())
    write_bytes_new(out / INTERNAL_SUMMARY_FILES[0], _summary_md(internal, internal).encode())
    return internal


def _write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=columns, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    write_bytes_new(path, buf.getvalue().encode())


def _summaries(build, seeds, added, papers, view_rows, public_excl, excl, failures, pair_rows, left_rows, records,
               cache) -> tuple[dict, dict]:
    """The public summary (nothing derived from non-public layers) and the internal one (every count)."""
    n_records = len({r["ext"] for r in records.values()})
    dates = sorted(cache.dates)
    group_counts = lambda rows: {str(g): sum(r["rank_group"] == g for r in rows) for g in range(1, 6)}
    view_summary = lambda rows: {"by_rank_group": group_counts(rows),
                                 "already_in_map": sum(r["block"] == "already_in_map" for r in rows),
                                 "papers_with_no_visible_link": sum(r["evidence_link"] != "yes" for r in rows)}
    public = {
        "disease_id": build.get("disease_id"), "tables_release": build.get("release"),
        "code_commit": _code_state(), "fetch_dates": {"first": dates[0], "last": dates[-1]} if dates else None,
        "hand_added_ids": len(set(added)),
        "papers_in_catalogue": len(papers),
        "records_merged_by_shared_identifier": n_records - len(papers),
        "preprint_pairs": len(pair_rows),
        "preprint_pairs_with_both_in_catalogue": sum(r["both_in_catalogue"] == "yes" for r in pair_rows),
        "europe_pmc_open_access": {k: sum(p["europe_pmc_open_access"] == k for p in papers) for k in ("yes", "no", "unknown")},
        "pmc_copy": sum(p["pmc_copy"] == "yes" for p in papers),
        "not_open_access_flag_but_pmc_copy": sum(p["europe_pmc_open_access"] == "no" and p["pmc_copy"] == "yes"
                                                 for p in papers),
        "with_data_accession_mention": sum(p["data_accession_mentioned"] for p in papers),
        "with_structure_id_only": sum(bool(p["structure_ids"]) and not p["data_accession_mentioned"] for p in papers),
        "exclusion_rows": len(public_excl),
        "by_status": {s: sum(p["status"] == s for p in papers) for s in STATUSES},
        "views": {v: view_summary(view_rows[v]) for v in PUBLIC_VIEWS},
        "rank_rule": RANK_RULE,
        "accession_types_used": sorted(REPOSITORY_TYPES | STRUCTURE_TYPES | {"ENA"}),
        "repository_doi_prefixes": {k: list(v) for k, v in REPOSITORY_DOI_PREFIXES.items()},
    }
    internal = {
        **public,
        "views": {v: view_summary(rows) for v, rows in view_rows.items()},
        "distinct_publication_ids_on_edges": len(seeds),
        "text_mining_only_ids_on_edges": sum(set(links) <= TEXT_MINING_SOURCES for links in seeds.values()),
        "text_mining_sources": sorted(TEXT_MINING_SOURCES),
        "ids_unresolved": len(failures), "internal_exclusion_rows": len(excl),
        "left_the_edges": None if left_rows is None else len(left_rows),
    }
    return public, internal


def _summary_md(s: dict, internal: dict | None) -> str:
    views = "\n".join(f"- `{v}`: rank groups " + ", ".join(f"{g}={n}" for g, n in d["by_rank_group"].items())
                      + f"; already in the map: {d['already_in_map']}; papers with no visible link: "
                      f"{d['papers_with_no_visible_link']}" for v, d in s["views"].items())
    oa = s["europe_pmc_open_access"]
    title = ("# Internal build summary" if internal else "# Build summary")
    lines = [f"{title} for {s['disease_id']} (Open Targets release {s['tables_release']})", ""]
    if internal:
        lines += ["This summary counts across every licence layer and is NOT FOR PUBLISHING.", "",
                  f"- Distinct publication IDs on imported edges: {s['distinct_publication_ids_on_edges']}",
                  f"- Of those, cited only by text mining ({', '.join(s['text_mining_sources'])}): "
                  f"{s['text_mining_only_ids_on_edges']}",
                  f"- IDs unresolved and left out of the catalogue: {s['ids_unresolved']}; rows in "
                  f"`{INTERNAL_EXCLUSIONS_FILE}`: {s['internal_exclusion_rows']}",
                  "- Papers that left the edges since the previous catalogue: " +
                  ("not compared (no previous catalogue given)" if s["left_the_edges"] is None else
                   f"{s['left_the_edges']} (`{LEFT_FILE}`)"), ""]
    lines += [
        f"- Code: {s['code_commit']}",
        f"- Metadata fetched: {s['fetch_dates']['first']} to {s['fetch_dates']['last']}" if s["fetch_dates"] else
        "- Metadata fetched: nothing",
        f"- IDs added by hand: {s['hand_added_ids']}",
        f"- Papers in the catalogue: {s['papers_in_catalogue']}",
        f"- Records merged because they share an identifier (same DOI, PubMed, PMC or preprint ID): "
        f"{s['records_merged_by_shared_identifier']}",
        f"- Preprint and journal-version pairs found in Europe PMC's relations, written to `preprint_pairs.csv` and "
        f"not merged: {s['preprint_pairs']} ({s['preprint_pairs_with_both_in_catalogue']} with both in the catalogue)",
        f"- Europe PMC open-access flag: yes {oa['yes']}, no {oa['no']}, unknown {oa['unknown']}",
        f"- With a PMC copy: {s['pmc_copy']} ({s['not_open_access_flag_but_pmc_copy']} of them flagged not open access)",
        f"- With a data-accession mention (not proof of deposit): {s['with_data_accession_mention']}; with only a "
        f"structure ID: {s['with_structure_id_only']}",
        f"- Rows in `exclusions.csv`: {s['exclusion_rows']}",
        f"- Status counts: {', '.join(f'{k} {v}' for k, v in s['by_status'].items())}", "",
        "## Files", "",
        "`papers.csv` holds only what comes from the paper itself: IDs, metadata, access fields, data-accession "
        "mentions and status. It says nothing about which sources cite a paper. Each view file lists every paper "
        "and ranks the listed ones using only the links whose licence layer is in that view; a paper with no "
        "visible link stays listed, ranked last, marked `no_visible_link_in_this_view`; a paper with a status other "
        "than `listed` is in the block `already_in_map` at the top, without a rank. `published_version` and "
        "`preprint` give the catalogue paper that is the other form of the same work. The views are:", "", views, "",
        "Every file whose name contains NOT_FOR_PUBLISHING carries source names, licence layers or all-layer counts; "
        "every other file is safe to publish.", "",
        "## Access fields", "",
        "`europe_pmc_open_access` is Europe PMC's own open-access flag. `pmc_copy` says whether the record carries a "
        "PMC ID, so a free copy exists in PMC; a paper flagged `no` can still have one, as an author manuscript or "
        "under a licence, and `open_access_licence` is the licence Europe PMC lists, when it lists one. Neither "
        "field says what reuse the licence allows.", "",
        "## Ranking rule", "", s["rank_rule"], "",
        "## Data accessions", "",
        f"Accession strings come from Europe PMC's accession-number annotations of the full text, kept for these "
        f"types: {', '.join(s['accession_types_used'])}; ENA only for project, study, sample, experiment and "
        f"run IDs. A DOI with a repository prefix is a repository DOI mentioned: "
        f"{', '.join(f'{p} {v[0]}' + (' (counts)' if v[1] else ' (does not count)') for p, v in s['repository_doi_prefixes'].items())}. "
        "It may be software, a preregistration or another paper's files. Structure IDs are cited reference "
        "structures as often as deposits and do not raise a rank. Europe PMC's `hasDbCrossReferences` flag is not "
        "fetched.", "",
        "## Refreshing for the next quarterly release", "",
        "Import the new release's tables for the same disease, then run `scripts/build_paper_catalogue.py` with the "
        "new tables folder, a new output folder, the earlier catalogue folder as `--previous-dir`, and its `cache` "
        "folder as `--cache-dir` (read only; the entries used are copied into the new cache). Pass the "
        "hand-written ID list and status file again. A status applies to a paper that is on the edges, in the ID "
        "list or in the previous catalogue; any other status ID is an error. A paper that is no longer on any edge "
        "and not in the ID list drops out and is written to the internal left-the-edges file with a count. To "
        "fetch one paper again, pass `--refetch ID`.", "",
    ]
    return "\n".join(lines)

