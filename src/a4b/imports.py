"""Imported sources as tables: Open Targets raw responses to `assertions`, `evidence` and `levels` Parquet tables.

An imported edge is an assertion by its source at tier T0, never a constraint on the schema. Each row keeps the
source's own relationship name, the original source, the aggregator, the release and a licence layer taken from
`open_targets_sources.tsv`. A source missing from that table is `unreviewed`, which is kept out of the open core.
The tables are checked in code against fixed pyarrow schemas (docs/schema_design_imports.md, choice 9).
"""

from __future__ import annotations

import collections
import csv
import hashlib
from importlib import resources
import io
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any

from a4b._sqlite import sqlite3  # noqa: F401  (must precede pyarrow)

import pyarrow as pa
import pyarrow.parquet as pq

# LAYERS is the display order (view files, CLI choices). STRICTNESS orders layers from least to most restrictive:
# a known-restricted input makes a row restricted, and unreviewed is never open_core or share_alike.
LAYERS = ("open_core", "share_alike", "restricted", "unreviewed")
STRICTNESS = ("open_core", "share_alike", "unreviewed", "restricted")
SOURCE_TIERS = ("T0", "T1", "T2", "T3", "T4")
LICENCE_TABLE = Path(str(resources.files("a4b").joinpath("open_targets_sources.tsv")))
AGGREGATOR = "open_targets"
UNLISTED_LICENCE = "not in the licence table"

_S, _F, _I, _LS = pa.string(), pa.float64(), pa.int64(), pa.list_(pa.string())
SCHEMAS: dict[str, pa.Schema] = {
    "assertions": pa.schema([
        ("assertion_id", _S), ("subject_id", _S), ("subject_type", _S), ("subject_name", _S),
        ("object_id", _S), ("object_type", _S), ("object_name", _S),
        ("relationship_type", _S), ("relationship_source", _S), ("tissue_id", _S), ("cell_type_id", _S),
        ("original_source", _S), ("aggregator", _S), ("release", _S), ("score", _F), ("evidence_type", _S),
        ("publication_ids", _LS), ("source_detail", _S), ("source_tier", _S), ("licence", _S), ("licence_layer", _S),
    ]),
    "evidence": pa.schema([
        ("evidence_id", _S), ("assertion_id", _S), ("target_id", _S), ("disease_id", _S), ("evidence_disease_id", _S),
        ("datasource_id", _S), ("datatype_id", _S), ("score", _F), ("publication_ids", _LS), ("study_id", _S),
        ("confidence", _S), ("n_total_for_source", _I), ("n_sampled_for_source", _I),
        ("release", _S), ("source_tier", _S), ("licence", _S), ("licence_layer", _S),
    ]),
    "levels": pa.schema([
        ("level_id", _S), ("feature_id", _S), ("feature_name", _S),
        ("tissue_id", _S), ("tissue_name", _S), ("tissue_from_source", _S),
        ("cell_type_id", _S), ("cell_type_name", _S), ("cell_type_from_source", _S),
        ("value", _F), ("statistic", _S), ("unit", _S), ("datatype_id", _S),
        ("original_source", _S), ("aggregator", _S), ("release", _S), ("source_tier", _S),
        ("licence", _S), ("licence_layer", _S),
    ]),
}
REQUIRED = {
    "assertions": ["assertion_id", "subject_id", "subject_type", "object_id", "object_type", "relationship_source",
                   "original_source", "release", "publication_ids", "source_tier", "licence", "licence_layer"],
    "evidence": ["evidence_id", "assertion_id", "target_id", "disease_id", "datasource_id", "publication_ids",
                 "n_total_for_source", "n_sampled_for_source", "release", "source_tier", "licence", "licence_layer"],
    "levels": ["level_id", "feature_id", "value", "statistic", "unit", "original_source", "aggregator", "release",
               "source_tier", "licence", "licence_layer"],
}
ID_COLUMN = {"assertions": "assertion_id", "evidence": "evidence_id", "levels": "level_id"}


def validate_table(table: pa.Table, name: str) -> None:
    """Raise ValueError naming every missing, extra or wrongly typed column, null in a required column, or bad value."""
    expected = SCHEMAS[name]
    have = {f.name: f.type for f in table.schema}
    problems = [f"missing column {f.name!r}" for f in expected if f.name not in have]
    problems += [f"unexpected column {c!r}" for c in have if c not in expected.names]
    problems += [
        f"column {f.name!r} has type {have[f.name]}, expected {f.type}"
        for f in expected if f.name in have and not have[f.name].equals(f.type)
    ]
    if problems:
        raise ValueError(f"{name} table: " + "; ".join(problems))
    for col in REQUIRED[name]:
        if table.column(col).null_count:
            raise ValueError(f"{name} table: column {col!r} has {table.column(col).null_count} nulls")
    layers = set(table.column("licence_layer").to_pylist())
    if layers - set(LAYERS):
        raise ValueError(f"{name} table: unknown licence_layer values {sorted(layers - set(LAYERS))}")
    tiers = set(table.column("source_tier").to_pylist())
    if tiers - set(SOURCE_TIERS):
        raise ValueError(f"{name} table: unknown source_tier values {sorted(tiers - set(SOURCE_TIERS))}")
    ids = table.column(ID_COLUMN[name]).to_pylist()
    if len(ids) != len(set(ids)):
        dup = [k for k, n in collections.Counter(ids).items() if n > 1][:5]
        raise ValueError(f"{name} table: duplicate {ID_COLUMN[name]} values, e.g. {dup}")
    if "publication_ids" in have:
        bad = [i for i, v in zip(ids, table.column("publication_ids").to_pylist()) if any(p is None for p in v)]
        if bad:
            raise ValueError(f"{name} table: publication_ids holds a null item in rows {bad[:10]}")
    if name == "assertions":
        bad = [i for i, d in zip(ids, table.column("source_detail").to_pylist())
               if d is not None and not isinstance(_json_or_none(d), dict)]
        if bad:
            raise ValueError(f"assertions table: source_detail must be absent or a JSON object; rows {bad[:10]}")


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def read_regular_file(path: str | Path) -> bytes:
    """Read a file, refusing a symlink or anything that is not a regular file."""
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"{path} is a symlink; refused")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path} is not a regular file; refused")
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read()
    finally:
        os.close(fd)


def read_table(path: str | Path, name: str) -> pa.Table:
    table = pq.read_table(io.BytesIO(read_regular_file(path)))
    validate_table(table, name)
    return table


def prepare_out_dir(out_dir: str | Path, names: list[str]) -> Path:
    """Create out_dir if needed; refuse a symlinked folder or any existing output file."""
    out = Path(out_dir)
    if out.is_symlink():
        raise ValueError(f"{out} is a symlink; refused")
    out.mkdir(parents=True, exist_ok=True)
    existing = [n for n in names if (out / n).exists() or (out / n).is_symlink()]
    if existing:
        raise FileExistsError(f"{out} already holds {existing}; remove them first, results are never overwritten")
    return out


def write_bytes_new(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o644)
        os.link(tmp, path)
    finally:
        os.unlink(tmp)


def write_table(table: pa.Table, path: Path, name: str) -> None:
    validate_table(table, name)
    buf = io.BytesIO()
    pq.write_table(table, buf)
    write_bytes_new(path, buf.getvalue())


def load_licence_table(path: str | Path = LICENCE_TABLE) -> dict[str, dict[str, str]]:
    rows = list(csv.DictReader(io.StringIO(read_regular_file(path).decode("utf-8")), delimiter="\t"))
    table: dict[str, dict[str, str]] = {}
    for r in rows:
        if r["licence_layer"] not in LAYERS:
            raise ValueError(f"{path}: {r['source_id']} has unknown licence_layer {r['licence_layer']!r}")
        if not r["url"].startswith("https://"):
            raise ValueError(f"{path}: {r['source_id']} has no source URL")
        if r["source_id"] in table:
            raise ValueError(f"{path}: {r['source_id']} is listed twice")
        table[r["source_id"]] = r
    return table


def normalise_curie(raw: str | None) -> str | None:
    """MONDO_0001734 -> MONDO:0001734, UBERON_0000007 -> UBERON:0000007; Ensembl and ChEMBL IDs are unchanged."""
    if raw is None:
        return None
    m = re.fullmatch(r"([A-Za-z][A-Za-z0-9]*)_(\w+)", raw)
    return f"{m.group(1)}:{m.group(2)}" if m else raw


def _id(prefix: str, *parts: Any) -> str:
    return prefix + hashlib.sha1("|".join("" if p is None else str(p) for p in parts).encode()).hexdigest()[:20]


def strictest(layers) -> str:
    return max(layers, key=STRICTNESS.index)


class _Licences:
    def __init__(self, table: dict[str, dict[str, str]]):
        self.table = table
        self.unlisted: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)

    def __call__(self, source: str, table_name: str) -> tuple[str, str]:
        row = self.table.get(source)
        if row is None:
            self.unlisted[source][table_name] += 1
            return UNLISTED_LICENCE, "unreviewed"
        return row["licence_as_read"], row["licence_layer"]


def _load_raw(raw_dir: Path) -> tuple[dict, dict[str, list[tuple[dict, dict]]]]:
    if raw_dir.is_symlink():
        raise ValueError(f"{raw_dir} is a symlink; refused")
    manifest = json.loads(read_regular_file(raw_dir / "manifest.json"))
    by_kind: dict[str, list[tuple[dict, dict]]] = collections.defaultdict(list)
    for req in manifest["requests"]:
        name = req["file"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.json", name) or name.startswith("."):
            raise ValueError(f"manifest names an unsafe file {name!r}")
        data = read_regular_file(raw_dir / name)
        if hashlib.sha256(data).hexdigest() != manifest["sha256"][name]:
            raise ValueError(f"{raw_dir / name} does not match the sha256 in the manifest")
        by_kind[req["kind"]].append((req, json.loads(data)["response"]))
    for kind in ("meta", "associations", "drugs"):
        if not by_kind.get(kind):
            raise ValueError(f"{raw_dir} has no {kind} response")
    for gene in manifest["top_genes"]:
        if not any(r["variables"]["gene"] == gene for r, _ in by_kind["expression"]):
            raise ValueError(f"{raw_dir} has no expression response for top gene {gene}")
    return manifest, by_kind


def build_open_targets_tables(
    raw_dir: str | Path, out_dir: str | Path, licence_table: str | Path = LICENCE_TABLE
) -> dict[str, Any]:
    """Turn one fetched slice into assertions/evidence/levels Parquet tables; return and write a summary."""
    raw = Path(raw_dir)
    manifest, by_kind = _load_raw(raw)
    out = prepare_out_dir(out_dir, ["assertions.parquet", "evidence.parquet", "levels.parquet",
                                    "build_summary.json", "exclusions.csv"])
    lic = _Licences(load_licence_table(licence_table))
    release = manifest["release"]
    disease_id = normalise_curie(manifest["disease_id"])
    exclusions: list[dict[str, Any]] = []

    def exclude(table: str, reason: str, items: list[str], count: int | None = None) -> None:
        if items:
            exclusions.append({"table": table, "reason": reason, "count": len(items) if count is None else count,
                               "examples": items[:10]})

    def assertion(**kw: Any) -> dict[str, Any]:
        row = {name: None for name in SCHEMAS["assertions"].names}
        row.update({"aggregator": AGGREGATOR, "release": release, "source_tier": "T0", "publication_ids": [], **kw})
        row["assertion_id"] = _id("ot-a-", release, row["original_source"], row["subject_id"],
                                  row["relationship_source"], row["object_id"], row["source_detail"])
        return row

    evidence_docs = by_kind.get("evidence", [])
    datatype_of: dict[str, str] = {}
    for _, doc in evidence_docs:
        for e in doc["data"]["disease"]["evidences"]["rows"]:
            datatype_of.setdefault(e["datasourceId"], e["datatypeId"])

    assoc_pages = [doc["data"]["disease"] for _, doc in by_kind["associations"]]
    disease_name = assoc_pages[0]["name"]
    assoc_rows = [r for page in assoc_pages for r in page["associatedTargets"]["rows"]]
    if len(assoc_rows) != assoc_pages[0]["associatedTargets"]["count"]:
        raise ValueError(f"associations: {len(assoc_rows)} rows for count {assoc_pages[0]['associatedTargets']['count']}")
    if len({r["target"]["id"] for r in assoc_rows}) != len(assoc_rows):
        raise ValueError("associations: a target appears twice")

    assertions: list[dict[str, Any]] = []
    source_assertion: dict[tuple[str, str], str] = {}
    gene_names: dict[str, str] = {}
    n_datatype_scores = 0
    for r in assoc_rows:
        gene, symbol = r["target"]["id"], r["target"]["approvedSymbol"]
        gene_names[gene] = symbol
        common = dict(subject_id=gene, subject_type="gene", subject_name=symbol,
                      object_id=disease_id, object_type="disease", object_name=disease_name)
        layers = []
        for s in r["datasourceScores"]:
            licence, layer = lic(s["id"], "assertions")
            layers.append(layer)
            row = assertion(**common, relationship_source="associatedTargets.datasourceScores",
                            original_source=s["id"], score=float(s["score"]), evidence_type=datatype_of.get(s["id"]),
                            licence=licence, licence_layer=layer)
            source_assertion[(gene, s["id"])] = row["assertion_id"]
            assertions.append(row)
        sources = sorted(s["id"] for s in r["datasourceScores"])
        assertions.append(assertion(
            **common, relationship_source="associatedTargets.score", original_source="open_targets",
            score=float(r["score"]), evidence_type="overall",
            source_detail=json.dumps({"combines_datasources": sources}),
            licence="Open Targets score (CC0 1.0), layer of its most restrictive input source",
            licence_layer=strictest(layers),
        ))
        n_datatype_scores += len(r["datatypeScores"])
    exclude("assertions", "association datatype scores not imported (aggregates of the per-source rows)",
            ["datatypeScores of every associated target"] if n_datatype_scores else [], count=n_datatype_scores)

    drug_doc = by_kind["drugs"][0][1]["data"]["disease"]["drugAndClinicalCandidates"]
    no_target, no_report = [], []
    for cand in drug_doc["rows"]:
        drug = cand["drug"]
        dcommon = dict(subject_id=drug["id"], subject_type="drug", subject_name=drug["name"])
        by_provider: dict[str, list[dict]] = collections.defaultdict(list)
        for rep in cand["clinicalReports"]:
            by_provider[rep["provider"].lower()].append(rep)
        if not by_provider:
            no_report.append(drug["id"])
        for provider, reps in sorted(by_provider.items()):
            licence, layer = lic(provider, "assertions")
            detail = {"clinicalStages": sorted({r["clinicalStage"] for r in reps}),
                      "reportIds": sorted(r["id"] for r in reps),
                      "reportSources": sorted({r["source"] for r in reps})}
            assertions.append(assertion(
                **dcommon, object_id=disease_id, object_type="disease", object_name=disease_name,
                relationship_source="drugAndClinicalCandidates.clinicalReports", original_source=provider,
                evidence_type="clinical", source_detail=json.dumps(detail), licence=licence, licence_layer=layer,
            ))
        moa_rows = (drug.get("mechanismsOfAction") or {}).get("rows") or []
        if not any(m["targets"] for m in moa_rows):
            no_target.append(f"{drug['id']} {drug['name']}")
        for m in moa_rows:
            pmids = sorted({i for ref in (m["references"] or []) if ref["source"] == "PubMed" for i in ref["ids"] if i})
            licence, layer = lic("chembl", "assertions")
            for t in m["targets"]:
                gene_names.setdefault(t["id"], t["approvedSymbol"])
                assertions.append(assertion(
                    **dcommon, object_id=t["id"], object_type="gene", object_name=t["approvedSymbol"],
                    relationship_source=m["actionType"] or "mechanismOfAction", original_source="chembl",
                    evidence_type="mechanism_of_action", publication_ids=pmids,
                    source_detail=json.dumps({"mechanismOfAction": m["mechanismOfAction"], "actionType": m["actionType"]}),
                    licence=licence, licence_layer=layer,
                ))
    exclude("assertions", "drug candidate has no mechanism-of-action target, so no drug-to-gene row", no_target)
    exclude("assertions", "drug candidate has no clinical report, so no drug-to-disease row", no_report)

    evidence: list[dict[str, Any]] = []
    empty_pmids = []
    for req, doc in evidence_docs:
        gene, ds = req["variables"]["gene"], req["variables"]["ds"]
        if (gene, ds) not in source_assertion:
            raise ValueError(f"evidence for {gene}/{ds} has no matching association row")
        ev = doc["data"]["disease"]["evidences"]
        licence, layer = lic(ds, "evidence")
        for e in ev["rows"]:
            if e["datasourceId"] != ds:
                raise ValueError(f"evidence {e['id']} is from {e['datasourceId']}, requested {ds}")
            lit = e["literature"] or []
            if any(not p for p in lit):
                empty_pmids.append(e["id"])
            evidence.append({
                "evidence_id": e["id"], "assertion_id": source_assertion[(gene, ds)], "target_id": gene,
                "disease_id": disease_id, "evidence_disease_id": normalise_curie(e["diseaseFromSourceMappedId"]),
                "datasource_id": ds, "datatype_id": e["datatypeId"],
                "score": None if e["score"] is None else float(e["score"]),
                "publication_ids": [p for p in lit if p], "study_id": e["studyId"], "confidence": e["confidence"],
                "n_total_for_source": int(ev["count"]), "n_sampled_for_source": len(ev["rows"]),
                "release": release, "source_tier": "T0", "licence": licence, "licence_layer": layer,
            })
    exclude("evidence", "empty publication ID strings removed from these records", empty_pmids)

    levels: list[dict[str, Any]] = []
    no_median, no_ontology_id = [], 0
    expr_by_gene: dict[str, list[tuple[str, dict]]] = collections.defaultdict(list)
    for req, doc in by_kind.get("expression", []):
        expr_by_gene[req["variables"]["gene"]].append((req["file"], doc["data"]["target"]))
    for gene, pages in expr_by_gene.items():
        rows = [(f, i, row) for f, t in pages for i, row in enumerate(t["baselineExpression"]["rows"])]
        if len(rows) != pages[0][1]["baselineExpression"]["count"]:
            raise ValueError(f"expression {gene}: {len(rows)} rows for count {pages[0][1]['baselineExpression']['count']}")
        symbol = pages[0][1]["approvedSymbol"]
        for f, i, x in rows:
            if x["median"] is None:
                no_median.append(f"{gene} {x['datasourceId']} {x['tissueBiosampleFromSource']}")
                continue
            tissue, cell = x["tissueBiosample"] or {}, x["celltypeBiosample"] or {}
            if not tissue and not cell:
                no_ontology_id += 1
            licence, layer = lic(x["datasourceId"], "levels")
            levels.append({
                "level_id": _id("ot-l-", release, f, i), "feature_id": gene, "feature_name": symbol,
                "tissue_id": normalise_curie(tissue.get("biosampleId")), "tissue_name": tissue.get("biosampleName"),
                "tissue_from_source": x["tissueBiosampleFromSource"],
                "cell_type_id": normalise_curie(cell.get("biosampleId")), "cell_type_name": cell.get("biosampleName"),
                "cell_type_from_source": x["celltypeBiosampleFromSource"],
                "value": float(x["median"]), "statistic": "median", "unit": x["unit"], "datatype_id": x["datatypeId"],
                "original_source": x["datasourceId"], "aggregator": AGGREGATOR, "release": release,
                "source_tier": "T0", "licence": licence, "licence_layer": layer,
            })
    exclude("levels", "expression row has no median value", no_median)

    tables = {
        "assertions": pa.Table.from_pylist(assertions, schema=SCHEMAS["assertions"]),
        "evidence": pa.Table.from_pylist(evidence, schema=SCHEMAS["evidence"]),
        "levels": pa.Table.from_pylist(levels, schema=SCHEMAS["levels"]),
    }
    for name, table in tables.items():
        validate_table(table, name)
    for name, table in tables.items():
        write_table(table, out / f"{name}.parquet", name)

    unreviewed: dict[str, dict[str, int]] = collections.defaultdict(dict)
    for name, table in tables.items():
        src_col = "datasource_id" if name == "evidence" else "original_source"
        for src, layer in zip(table.column(src_col).to_pylist(), table.column("licence_layer").to_pylist()):
            if layer == "unreviewed" and src != "open_targets":
                unreviewed[src][name] = unreviewed[src].get(name, 0) + 1
    summary = {
        "raw_dir": str(raw),
        "disease_id": disease_id,
        "release": release,
        "api_version": manifest["api_version"],
        "rows": {n: t.num_rows for n, t in tables.items()},
        "bytes": {n: (out / f"{n}.parquet").stat().st_size for n in tables},
        "rows_by_layer": {n: dict(collections.Counter(t.column("licence_layer").to_pylist())) for n, t in tables.items()},
        "unreviewed_sources": {k: unreviewed[k] for k in sorted(unreviewed)},
        "open_targets_overall_rows_by_layer": dict(collections.Counter(
            r["licence_layer"] for r in assertions if r["original_source"] == "open_targets")),
        "sources_not_in_licence_table": {k: dict(v) for k, v in sorted(lic.unlisted.items())},
        "levels_without_tissue_or_cell_type_id": no_ontology_id,
        "exclusions": exclusions,
    }
    write_bytes_new(out / "build_summary.json", json.dumps(summary, indent=2).encode())
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["table", "reason", "count", "examples"])
    for e in exclusions:
        w.writerow([e["table"], e["reason"], e["count"], "; ".join(e["examples"])])
    write_bytes_new(out / "exclusions.csv", buf.getvalue().encode())
    return summary
