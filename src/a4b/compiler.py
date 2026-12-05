"""Nightly/local compiler: builds SQLite database, empirical specificity priors, and Question Views."""

from __future__ import annotations

from a4b._sqlite import sqlite3  # must precede pyarrow
import json
from pathlib import Path
import re
from typing import Any
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import yaml

from a4b.imports import (
    AGGREGATOR, LAYERS, STRICTNESS, load_licence_table, normalise_curie, prepare_out_dir, read_table, strictest,
)
from a4b.models import LARGE_SHIFT_STATUS
from a4b.normaliser import CURRENT_VERSIONS, check_unique_paper_ids, entry_version, read_entry, report, term_of
from a4b.registry import Registry, find_repo_root

PAPER_COLUMNS = ["paper_id", "title", "year", "access_status"]
CLAIM_COLUMNS = [
    "claim_id", "paper_id", "subject_json", "predicate", "object_id", "direction",
    "magnitude", "context_id", "backed_by", "quote_or_anchor",
]
CONTRAST_COLUMNS = [
    "contrast_id", "dataset_id", "question_title", "unit_of_replication",
    "donor_pool_id", "shared_control_group_id",
]
LINK_COLUMNS = [
    "paper_id", "claim_id", "contrast_id", "link_status", "link_type",
    "variable_match", "context_match", "modality_match", "feature_id", "notes",
]
NORMAL_CLAIM_COLUMNS = [
    "claim_id", "paper_id", "claim_key", "subject_json", "predicate", "object_json", "direction", "significance",
    "claim_type", "normalised", "dataset_ids", "named_dataset_ids", "entry_dataset_ids",
]
METHOD_CLAIM_COLUMNS = [
    "claim_id", "paper_id", "method_label", "method_version", "comparator_label", "comparator_version",
    "comparison_outcome", "task_label", "target_entity_id", "target_entity_label", "assay_ref",
    "significance", "evaluation_split", "split_notes", "is_authors_own_method", "context_id",
    "backed_by", "dataset_count", "quote_or_anchor",
]
METHOD_METRIC_COLUMNS = [
    "claim_id", "paper_id", "metric_index", "name", "higher_is_better", "method_value",
    "comparator_value", "delta", "unit", "uncertainty_json", "p_value_json", "p_adjust_json",
    "read_from_figure", "approximate",
]
HOUSE_MODEL_EVIDENCE_COLUMNS = [
    "claim_id", "paper_id", "setting", "relation", "note",
]


def method_performance_rows(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows of `method_performance_claims` for one entry read by a4b.normaliser.read_entry."""
    rows = []
    for item in entry.get("method_performance_claims", []):
        cl = item["stored"]
        method = cl["method"]
        comp = cl.get("comparator") or {}
        task = cl["task"]
        target = task.get("target_entity") or {}
        rows.append({
            "claim_id": item["claim_id"],
            "paper_id": entry["paper_id"],
            "method_label": method["label"],
            "method_version": method.get("version"),
            "comparator_label": comp.get("label"),
            "comparator_version": comp.get("version"),
            "comparison_outcome": cl["comparison_outcome"],
            "task_label": task["label"],
            "target_entity_id": target.get("id"),
            "target_entity_label": target.get("label"),
            "assay_ref": task.get("assay_ref"),
            "significance": cl["significance"],
            "evaluation_split": cl["evaluation_split"],
            "split_notes": cl.get("split_notes"),
            "is_authors_own_method": cl.get("is_authors_own_method"),
            "context_id": cl["context_id"],
            "backed_by": ",".join(cl["backed_by"]),
            "dataset_count": cl.get("dataset_count"),
            "quote_or_anchor": cl["locator"].get("quote") or cl["locator"].get("short_anchor") or "",
        })
    return rows


def method_metric_rows(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows of `method_performance_metrics` for one entry read by a4b.normaliser.read_entry."""
    rows = []
    for item in entry.get("method_performance_claims", []):
        cl = item["stored"]
        for idx, m in enumerate(cl["metrics"]):
            rows.append({
                "claim_id": item["claim_id"],
                "paper_id": entry["paper_id"],
                "metric_index": idx,
                "name": m["name"],
                "higher_is_better": m["higher_is_better"],
                "method_value": m.get("method_value"),
                "comparator_value": m.get("comparator_value"),
                "delta": m.get("delta"),
                "unit": m.get("unit"),
                "uncertainty_json": json.dumps(m["uncertainty"], sort_keys=True) if m.get("uncertainty") is not None else None,
                "p_value_json": json.dumps(m["p_value"], sort_keys=True) if m.get("p_value") is not None else None,
                "p_adjust_json": json.dumps(m["p_adjust"], sort_keys=True) if m.get("p_adjust") is not None else None,
                "read_from_figure": m.get("read_from_figure"),
                "approximate": m.get("approximate"),
            })
    return rows


def house_model_evidence_rows(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows of `house_model_evidence` for one entry read by a4b.normaliser.read_entry."""
    rows = []
    for item in entry.get("method_performance_claims", []):
        cl = item["stored"]
        for ref in cl.get("house_model_setting_ref") or []:
            rows.append({
                "claim_id": item["claim_id"],
                "paper_id": entry["paper_id"],
                "setting": ref["setting"],
                "relation": ref["relation"],
                "note": ref.get("note"),
            })
    return rows


_DATASET_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_UNICODE_ASCII_FOLD_CHARS = ("\u0130", "\u0131", "\u017f", "\u212a")


def _dataset_id_pattern(dataset_id: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(dataset_id)}(?![A-Za-z0-9_])", flags=re.IGNORECASE)


def dataset_ids_seen(entries: list[dict[str, Any]]) -> dict[str, list[str]]:
    """For each entry read by a4b.normaliser.read_entry, by paper_id: the dataset IDs named by an experiment of any of
    the entries that appear anywhere in this entry's experiments file or claims, in any letter case."""
    named = {d["dataset_id"] for e in entries for x in e["experiments"] for d in x.get("datasets") or []
             if d.get("dataset_id")}
    if not named:
        return {e["paper_id"]: [] for e in entries}

    simple_by_token: dict[str, list[str]] = {}
    compounds: list[tuple[str, list[str], re.Pattern[str]]] = []
    compound_tok_freq: dict[str, int] = {}
    always_check: list[tuple[str, re.Pattern[str]]] = []

    for d in named:
        if d.isascii():
            tokens = [m.group(0).lower() for m in _DATASET_WORD_RE.finditer(d)]
            if len(tokens) == 1 and len(tokens[0]) == len(d):
                simple_by_token.setdefault(tokens[0], []).append(d)
                continue
            if tokens:
                compounds.append((d, tokens, _dataset_id_pattern(d)))
                for tok in set(tokens):
                    compound_tok_freq[tok] = compound_tok_freq.get(tok, 0) + 1
                continue
        always_check.append((d, _dataset_id_pattern(d)))

    compound_by_anchor: dict[str, list[tuple[str, frozenset[str], re.Pattern[str]]]] = {}
    for d, tokens, pat in compounds:
        anchor = min(tokens, key=lambda t: (compound_tok_freq[t], -len(t)))
        compound_by_anchor.setdefault(anchor, []).append((d, frozenset(tokens), pat))

    legacy_patterns: list[tuple[str, re.Pattern[str]]] | None = None
    seen = {}
    for e in entries:
        text = json.dumps([e["models"], e["contexts"], e["experiments"], [c["stored"] for c in e["claims"]]],
                          ensure_ascii=False)
        if not text.isascii() and any(ch in text for ch in _UNICODE_ASCII_FOLD_CHARS):
            if legacy_patterns is None:
                legacy_patterns = [(d, _dataset_id_pattern(d)) for d in named]
            seen[e["paper_id"]] = sorted(d for d, pat in legacy_patterns if pat.search(text))
            continue

        text_tokens = {m.group(0).lower() for m in _DATASET_WORD_RE.finditer(text)}
        matched: list[str] = []
        for tok in text_tokens:
            if tok in simple_by_token:
                matched.extend(simple_by_token[tok])
            if tok in compound_by_anchor:
                for d, req_tokens, pat in compound_by_anchor[tok]:
                    if req_tokens <= text_tokens and pat.search(text):
                        matched.append(d)
        for d, pat in always_check:
            if pat.search(text):
                matched.append(d)
        seen[e["paper_id"]] = sorted(matched)
    return seen


def normal_claim_rows(entry: dict[str, Any], seen: list[str]) -> list[dict[str, Any]]:
    """The rows of `claims_normalised` for one entry read by a4b.normaliser.read_entry, given the dataset IDs seen in
    it (`dataset_ids_seen`).

    dataset_ids is a JSON list of the dataset IDs of the experiments behind the claim, or None when one of those
    experiments names no dataset or a dataset without an ID, so that the data behind the claim are not all known.
    named_dataset_ids lists the dataset IDs that are named behind the claim, all of them or some. entry_dataset_ids
    is `seen`, the same on every row of the entry."""
    used = {x["experiment_id"]: [d.get("dataset_id") for d in x.get("datasets") or []] for x in entry["experiments"]}
    rows = []
    for item in entry["claims"]:
        normal = item["normal"]
        behind = [used[eid] for eid in normal["backed_by"]]
        rows.append({
            "claim_id": item["claim_id"], "paper_id": entry["paper_id"], "claim_key": item["key"],
            "subject_json": json.dumps(normal["subject"], sort_keys=True),
            "predicate": normal["predicate"],
            "object_json": json.dumps(normal["object"], sort_keys=True),
            "direction": normal["direction"],
            "significance": normal.get("significance"),
            "claim_type": normal["claim_type"],
            "normalised": ",".join(c["kind"] for c in item["changes"]),
            "dataset_ids": json.dumps(sorted({i for ids in behind for i in ids}))
            if all(ids and all(ids) for ids in behind) else None,
            "named_dataset_ids": json.dumps(sorted({i for ids in behind for i in ids if i})),
            "entry_dataset_ids": json.dumps(seen),
        })
    return rows


def classify_model_comparison(beta_ref: float, se_ref: float, beta_alt: float, se_alt: float) -> str:
    """Separate magnitude shift from precision loss (never call unchanged beta with wider SE 'attenuated')."""
    if not np.isfinite(beta_alt) or not np.isfinite(se_alt):
        return "not_estimable"
    if not np.isfinite(beta_ref) or abs(beta_ref) < 1e-6:
        return "estimable"
    if np.sign(beta_alt) != np.sign(beta_ref):
        return "sign_reversed"

    mag_ratio = abs(beta_alt) / abs(beta_ref)
    alt_excludes_zero = abs(beta_alt) - 1.96 * se_alt > 0

    if alt_excludes_zero and mag_ratio >= 0.65:
        return "holds"
    if not alt_excludes_zero and mag_ratio >= 0.75:
        return "magnitude_preserved_precision_low"
    if mag_ratio < 0.50:
        return "magnitude_attenuated"
    return "partially_attenuated"


def compile_map(
    vectors_dir: str | Path,
    out_db_path: str | Path,
    repo_root: Path | None = None,
    prior_overrides: dict[str, float] | None = None,
    include_examples: bool = False,
) -> dict[str, Any]:
    """Compile papers/ and datasets/; the synthetic demo under examples/ is read only when include_examples is set.

    A version 0.2 entry is checked by a4b.schema_v02. Its claims go into `claims` as written and into
    `claims_normalised` in their normal form with their key. What was normalised is counted in the summary and
    written in full beside the database, as <database name>.normalisation.json."""
    root = find_repo_root(repo_root)
    content_roots = [root, root / "examples"] if include_examples else [root]
    reg = Registry.load(root)
    vdir = Path(vectors_dir).resolve()
    db_path = Path(out_db_path).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    papers, claims, links, contrasts = [], [], [], []
    normal_claims, changes, entries_v02 = [], [], []
    method_claims, method_metrics, house_model_ev = [], [], []
    for p_yaml in sorted(p for r in content_roots for p in (r / "papers").rglob("paper.yaml")):
        pdir = p_yaml.parent
        if entry_version(pdir) in CURRENT_VERSIONS:
            entry = read_entry(pdir, reg, root)
            papers.append({k: entry["paper"][k] for k in PAPER_COLUMNS})
            for item in entry["claims"]:
                cl = item["stored"]
                claims.append({
                    "claim_id": item["claim_id"], "paper_id": entry["paper_id"],
                    "subject_json": json.dumps(cl["subject"]),
                    "predicate": cl["predicate"],
                    "object_id": term_of(cl["object"]),
                    "direction": cl["direction"],
                    "magnitude": cl.get("magnitude"),
                    "context_id": cl["context_id"],
                    "backed_by": ",".join(cl["backed_by"]),
                    "quote_or_anchor": cl["locator"].get("quote") or cl["locator"].get("short_anchor") or "",
                })
                changes.append((entry["paper_id"], item["claim_id"], item["changes"]))
            method_claims += method_performance_rows(entry)
            method_metrics += method_metric_rows(entry)
            house_model_ev += house_model_evidence_rows(entry)
            entries_v02.append(entry)
            links += [{"paper_id": entry["paper_id"], **lk} for lk in entry["links"]]
            continue
        pdoc = yaml.safe_load(p_yaml.read_text(encoding="utf-8"))
        papers.append(
            {
                "paper_id": pdoc["paper_id"],
                "title": pdoc["title"],
                "year": pdoc["year"],
                "access_status": pdoc["access_status"],
            }
        )
        cdoc = yaml.safe_load((pdir / "claims.yaml").read_text(encoding="utf-8"))
        for cl in cdoc.get("claims", []):
            claims.append(
                {
                    "claim_id": cl["claim_id"],
                    "paper_id": pdoc["paper_id"],
                    "subject_json": json.dumps(cl["subject"]),
                    "predicate": cl["predicate"],
                    "object_id": cl["object"]["id"],
                    "direction": cl["direction"],
                    "magnitude": cl.get("magnitude"),
                    "context_id": cl["context_id"],
                    "backed_by": ",".join(cl["backed_by"]),
                    "quote_or_anchor": cl["locator"].get("quote") or cl["locator"].get("short_anchor") or "",
                }
            )
        lpath = pdir / "links.yaml"
        if lpath.exists():
            ldoc = yaml.safe_load(lpath.read_text(encoding="utf-8"))
            for lk in ldoc.get("links", []):
                links.append({"paper_id": pdoc["paper_id"], **lk})

    for c_yaml in sorted(p for r in content_roots for p in (r / "datasets").rglob("contrasts/*.yaml")):
        cdoc = yaml.safe_load(c_yaml.read_text(encoding="utf-8"))
        contrasts.append(
            {
                "contrast_id": cdoc["contrast_id"],
                "dataset_id": cdoc["dataset_id"],
                "question_title": cdoc["question_title"],
                "unit_of_replication": cdoc["unit_of_replication"],
                "donor_pool_id": cdoc.get("donor_pool_id"),
                "shared_control_group_id": cdoc.get("shared_control_group_id"),
            }
        )
    check_unique_paper_ids([p["paper_id"] for p in papers], root / "papers")
    seen = dataset_ids_seen(entries_v02)
    normal_claims = [r for entry in entries_v02 for r in normal_claim_rows(entry, seen[entry["paper_id"]])]

    pq_files = sorted(vdir.rglob("*.parquet"))
    obs_df = pd.concat([pq.read_table(p).to_pandas() for p in pq_files], ignore_index=True) if pq_files else pd.DataFrame()
    n_uncertain_excluded = 0
    if not obs_df.empty:
        unknown = sorted(set(obs_df["contrast_id"]) - {c["contrast_id"] for c in contrasts})
        if unknown:
            raise ValueError(
                f"Vectors in {vdir} belong to contrasts that are not being compiled: {unknown}. "
                "Remove them, or pass include_examples (--include-examples) if they are demo vectors."
            )
        # Compute empirical background DE frequency across compiled m1 contrasts (>=5 contrasts),
        # falling back to imported priors or neutral uniform baseline when <5 contrasts exist.
        priors_map = dict(reg.specificity_priors)
        if prior_overrides:
            priors_map.update(prior_overrides)
        m1_rows = obs_df["model_id"] == "m1_replicate_adjusted"
        uncertain = obs_df["model_status"] == LARGE_SHIFT_STATUS
        n_uncertain_excluded = int((m1_rows & uncertain).sum())
        m1_only = obs_df[m1_rows & ~uncertain]
        n_total_contrasts = m1_only["contrast_id"].nunique()
        if n_total_contrasts >= 5:
            emp = m1_only.groupby("feature_id")["q_value"].apply(lambda s: float((s < 0.05).mean())).to_dict()
            for fid, freq in emp.items():
                if fid not in priors_map:
                    priors_map[fid] = freq

        priors = obs_df["feature_id"].map(lambda fid: priors_map.get(fid, 0.05)).to_numpy(dtype=float)
        prior_penalty = np.clip(-np.log10(np.clip(priors, 0.01, 0.90)), 0.05, 2.0)
        obs_df["specificity_z"] = (obs_df["z_stat"].abs().to_numpy(dtype=float) * prior_penalty).astype(np.float32)
        obs_df["is_generic_responder"] = priors >= 0.30

    conn = sqlite3.connect(db_path)
    try:
        pd.DataFrame(list(reg.terms.values())).drop(columns=["synonyms"], errors="ignore").to_sql("entities", conn, index=False)
        pd.DataFrame(reg.relations).to_sql("entity_relations", conn, index=False)
        pd.DataFrame(papers, columns=PAPER_COLUMNS).to_sql("papers", conn, index=False)
        pd.DataFrame(claims, columns=CLAIM_COLUMNS).to_sql("claims", conn, index=False)
        pd.DataFrame(normal_claims, columns=NORMAL_CLAIM_COLUMNS).to_sql("claims_normalised", conn, index=False)
        pd.DataFrame(method_claims, columns=METHOD_CLAIM_COLUMNS).to_sql("method_performance_claims", conn, index=False)
        pd.DataFrame(method_metrics, columns=METHOD_METRIC_COLUMNS).to_sql("method_performance_metrics", conn, index=False)
        pd.DataFrame(house_model_ev, columns=HOUSE_MODEL_EVIDENCE_COLUMNS).to_sql("house_model_evidence", conn, index=False)
        pd.DataFrame(contrasts, columns=CONTRAST_COLUMNS).to_sql("contrasts", conn, index=False)
        pd.DataFrame(links, columns=LINK_COLUMNS).to_sql("links", conn, index=False)
        if not obs_df.empty:
            obs_df.to_sql("observations", conn, index=False)
    finally:
        conn.close()

    normalisation = report(changes)
    report_path = db_path.with_name(db_path.name + ".normalisation.json")
    report_path.write_text(json.dumps(normalisation, indent=2), encoding="utf-8")
    return {
        "db_path": str(db_path),
        "n_papers": len(papers),
        "n_claims": len(claims),
        "n_method_performance_claims": len(method_claims),
        "n_contrasts": len(contrasts),
        "n_observations": len(obs_df),
        "n_m1_rows_excluded_normalization_uncertain": n_uncertain_excluded,
        "normalisation_report": str(report_path),
        "normalisation": {k: normalisation[k] for k in ("n_claims_read", "n_claims_normalised", "normalised",
                                                        "not_normalised")},
    }


def render_question_view(db_path: str | Path, target_feature_id: str | None = None) -> str:
    """Render a human-readable Question & Sensitivity summary from the compiled SQLite DB."""
    conn = sqlite3.connect(db_path)
    try:
        claims_df = pd.read_sql_query("SELECT * FROM claims", conn)
        links_df = pd.read_sql_query("SELECT * FROM links", conn)
        obs_df = pd.read_sql_query("SELECT * FROM observations", conn)
        ents_df = pd.read_sql_query("SELECT * FROM entities", conn).set_index("id")
    finally:
        conn.close()

    lines: list[str] = ["=== AGENTS FOR BIOLOGY (Biology, Revisited): COMPILED EVIDENCE & SENSITIVITY VIEW ==="]
    if target_feature_id and target_feature_id in ents_df.index:
        lines.append(f"Focus Entity: {target_feature_id} ({ents_df.loc[target_feature_id, 'name']})")

    lines.append("\n1. EXTRACTED CLAIMS:")
    for _, cl in claims_df.iterrows():
        if target_feature_id and cl["object_id"] != target_feature_id:
            continue
        oname = ents_df.loc[cl["object_id"], "name"] if cl["object_id"] in ents_df.index else cl["object_id"]
        lines.append(f"  - [{cl['claim_id']}] {cl['predicate']} -> {oname} ({cl['direction']}) | Backed by: {cl['backed_by']}")

    lines.append("\n2. MODEL SENSITIVITY & LINK STATUS (Only RUBRIC_CONFIRMED count toward public claim rollups):")
    for _, lk in links_df.iterrows():
        if target_feature_id and lk["feature_id"] != target_feature_id:
            continue
        sub = obs_df[(obs_df["contrast_id"] == lk["contrast_id"]) & (obs_df["feature_id"] == lk["feature_id"])].set_index("model_id")
        if sub.empty:
            continue
        m0 = sub.loc["m0_author"] if "m0_author" in sub.index else None
        m1 = sub.loc["m1_replicate_adjusted"] if "m1_replicate_adjusted" in sub.index else None
        m2 = sub.loc["m2_composition_adjusted"] if "m2_composition_adjusted" in sub.index else None
        status = (
            classify_model_comparison(float(m0["effect"]), float(m0["std_error"]), float(m1["effect"]), float(m1["std_error"]))
            if (m0 is not None and m1 is not None)
            else "n/a"
        )
        m0_str = f"{m0['effect']:.2f}±{m0['std_error']:.2f}" if m0 is not None else "n/a"
        m1_str = f"{m1['effect']:.2f}±{m1['std_error']:.2f} (q={m1['q_value']:.3g}, N={m1['n_units_case']}v{m1['n_units_ref']})" if m1 is not None else "n/a"
        m2_str = (
            f"{m2['effect']:.2f}±{m2['std_error']:.2f}"
            if (m2 is not None and np.isfinite(m2["effect"]))
            else (str(m2["model_status"]) if m2 is not None else "n/a")
        )
        m0_str, m1_str, m2_str = (
            f"{txt} [{LARGE_SHIFT_STATUS}]" if (m is not None and m["model_status"] == LARGE_SHIFT_STATUS and np.isfinite(m["effect"])) else txt
            for m, txt in ((m0, m0_str), (m1, m1_str), (m2, m2_str))
        )
        lines.append(
            f"  - Link [{lk['link_status'].upper()}] {lk['claim_id']} <-> {lk['contrast_id']}:\n"
            f"      m0={m0_str} | m1={m1_str} | m2={m2_str} -> Replicate comparison: [{status}]"
        )

    lines.append("\n3. MEASURED IN DATASET & ABSENT FROM EXTRACTED CLAIMS (FDR q < 0.05):")
    claimed_ids = set(claims_df["object_id"])
    m1_obs = obs_df[
        (obs_df["model_id"] == "m1_replicate_adjusted")
        & (~obs_df["feature_id"].isin(claimed_ids))
        & (obs_df["q_value"] < 0.05)
    ].copy()
    withheld = m1_obs["model_status"] == LARGE_SHIFT_STATUS
    if withheld.any():
        lines.append(f"  ({int(withheld.sum())} q < 0.05 hits withheld: their contrasts are {LARGE_SHIFT_STATUS})")
    m1_obs = m1_obs[~withheld]
    m1_obs = m1_obs.sort_values("specificity_z", ascending=False)
    for _, row in m1_obs.head(10).iterrows():
        fid = row["feature_id"]
        fname = ents_df.loc[fid, "name"] if fid in ents_df.index else fid
        tag = "GENERIC_RESPONDER_FLAGGED" if row["is_generic_responder"] else "UNMENTIONED_IN_SOURCE_PAPER"
        lines.append(
            f"  - {fname} ({fid}) in {row['contrast_id']}: effect={row['effect']:.2f}±{row['std_error']:.2f}, "
            f"q={row['q_value']:.3g}, specificity_z={row['specificity_z']:.2f} [{tag}]"
        )

    return "\n".join(lines)


EXPRESSION_LABEL = (
    "Expression of associated genes in healthy tissue (baseline levels). "
    "This is not a statement that the disease affects these tissues or cell types."
)


def _layer_label(layer: str, licences: list[str]) -> str:
    return f"{layer}: " + ("; ".join(sorted(set(licences))) if licences else "no rows")


def _check_contributed_layers(tables: list[pa.Table]) -> None:
    """Refuse a contributed row that declares a less restrictive layer than its source has on import."""
    licences = load_licence_table()
    bad = []
    for table in tables:
        for r in table.to_pylist():
            src = r["original_source"]
            if src in licences:
                required = licences[src]["licence_layer"]
            elif r["aggregator"] == AGGREGATOR:
                required = "unreviewed"
            else:
                continue
            if STRICTNESS.index(r["licence_layer"]) < STRICTNESS.index(required):
                bad.append(f"{r['assertion_id']} ({src}: declares {r['licence_layer']}, source is {required})")
    if bad:
        raise ValueError(f"{len(bad)} contributed rows declare a less restrictive licence layer than their source: "
                         + "; ".join(bad[:20]))


def compile_edge_views(
    tables_dir: str | Path,
    out_dir: str | Path,
    contributed: list[str | Path] | None = None,
    combine: list[str] | None = None,
) -> dict[str, Any]:
    """Write one SQLite edges view per licence layer (edges_<layer>.sqlite, tables `edges`, `levels`, `view_meta`).

    `contributed` adds the project's own rows in the assertions layout. Rows are only appended: a contributed row
    that contradicts an imported one sits beside it, and an assertion_id used twice is an error. A combined view of
    the layers in `combine` is written only when asked, labelled with the most restrictive layer in it.
    """
    tdir = Path(tables_dir)
    if tdir.is_symlink():
        raise ValueError(f"{tdir} is a symlink; refused")
    assertions = read_table(tdir / "assertions.parquet", "assertions")
    levels = read_table(tdir / "levels.parquet", "levels")
    contrib = [read_table(p, "assertions") for p in (contributed or [])]
    _check_contributed_layers(contrib)
    edges_tbl = pa.concat_tables([assertions] + contrib)
    ids = edges_tbl.column("assertion_id").to_pylist()
    if len(ids) != len(set(ids)):
        raise ValueError("a contributed row reuses an existing assertion_id; rows are appended, never overwritten")
    if combine and set(combine) - set(LAYERS):
        raise ValueError(f"unknown layers to combine: {sorted(set(combine) - set(LAYERS))}")

    edges = edges_tbl.to_pylist()
    for r in edges:
        r["publication_ids"] = ";".join(r["publication_ids"])
    lv = levels.to_pylist()
    views = {f"edges_{layer}.sqlite": [layer] for layer in LAYERS}
    if combine:
        views["edges_combined.sqlite"] = sorted(set(combine), key=LAYERS.index)
    out = prepare_out_dir(out_dir, list(views))

    summary: dict[str, Any] = {"out_dir": str(out), "views": {}}
    for fname, layers in views.items():
        e = [r for r in edges if r["licence_layer"] in layers]
        l = [r for r in lv if r["licence_layer"] in layers]
        present = {r["licence_layer"] for r in e + l}
        top = strictest(present or layers)
        label = _layer_label(top, [r["licence"] for r in e + l if r["licence_layer"] == top])
        meta = [("layers", ",".join(layers)), ("licence_label", label), ("n_edges", str(len(e))),
                ("n_levels", str(len(l))), ("sources", ",".join(sorted({r["original_source"] for r in e + l})))]
        conn = sqlite3.connect(out / fname)
        try:
            for name, schema, rows in (("edges", edges_tbl.schema, e), ("levels", levels.schema, l)):
                cols = schema.names
                sql_types = {f.name: "REAL" if pa.types.is_floating(f.type) else
                             "INTEGER" if pa.types.is_integer(f.type) else "TEXT" for f in schema}
                conn.execute(f"CREATE TABLE {name} (" + ", ".join(f"{c} {sql_types[c]}" for c in cols) + ")")
                conn.executemany(f"INSERT INTO {name} VALUES ({', '.join('?' * len(cols))})",
                                 [tuple(r[c] for c in cols) for r in rows])
            conn.execute("CREATE TABLE view_meta (key TEXT, value TEXT)")
            conn.executemany("INSERT INTO view_meta VALUES (?, ?)", meta)
            conn.commit()
            found = {r[0] for t in ("edges", "levels") for r in conn.execute(f"SELECT DISTINCT licence_layer FROM {t}")}
        finally:
            conn.close()
        if found - set(layers):
            raise RuntimeError(f"{fname} holds rows from layers {sorted(found - set(layers))}")
        summary["views"][fname] = {"layers": layers, "licence_label": label, "n_edges": len(e), "n_levels": len(l)}
    return summary


def _open_view(views_dir: Path, layer: str) -> sqlite3.Connection:
    if layer != "combined" and layer not in LAYERS:
        raise ValueError(f"layer must be one of {LAYERS + ('combined',)}, got {layer!r}")
    if views_dir.is_symlink():
        raise ValueError(f"{views_dir} is a symlink; refused")
    path = views_dir / f"edges_{layer}.sqlite"
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{path} is a symlink or not a file; refused")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def disease_query(
    views_dir: str | Path, disease_id: str, layer: str = "open_core", n_expression_genes: int = 5, n_top: int = 5
) -> dict[str, Any]:
    """Genes associated with a disease, drugs acting on them, and where the top genes are expressed, from one view."""
    disease = normalise_curie(disease_id)
    conn = _open_view(Path(views_dir), layer)
    conn.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM view_meta")}
        edges = [dict(r) for r in conn.execute("SELECT * FROM edges")]
        levels = [dict(r) for r in conn.execute("SELECT * FROM levels")]
    finally:
        conn.close()
    by_score = lambda r: (r["score"] is None, -(r["score"] or 0.0))

    gene_edges: dict[str, list[dict[str, Any]]] = {}
    for r in edges:
        if r["object_id"] == disease and r["subject_type"] == "gene":
            gene_edges.setdefault(r["subject_id"], []).append(r)
    genes = []
    for gene, rows in gene_edges.items():
        scores = [r["score"] for r in rows if r["score"] is not None]
        overall = [r["score"] for r in rows if r["original_source"] == "open_targets" and r["score"] is not None]
        genes.append({
            "gene_id": gene,
            "symbol": rows[0]["subject_name"],
            "rank_score": overall[0] if overall else (max(scores) if scores else None),
            "rank_basis": "open_targets overall score" if overall else "highest source score in this view",
            "edges": [{"source": r["original_source"], "relationship_source": r["relationship_source"],
                       "relationship_type": r["relationship_type"], "score": r["score"], "release": r["release"],
                       "source_tier": r["source_tier"], "licence_layer": r["licence_layer"]}
                      for r in sorted(rows, key=by_score)],
        })
    genes.sort(key=lambda g: (g["rank_score"] is None, -(g["rank_score"] or 0.0), g["gene_id"]))
    gene_ids = {g["gene_id"] for g in genes}

    dd = [r for r in edges if r["object_id"] == disease and r["subject_type"] == "drug"]
    linked = {r["subject_id"] for r in dd}
    dt = [r for r in edges if r["subject_type"] == "drug" and r["object_type"] == "gene"
          and (r["subject_id"] in linked or r["object_id"] in gene_ids)]
    drugs = []
    for drug in sorted(linked | {r["subject_id"] for r in dt}):
        links = [r for r in dd if r["subject_id"] == drug]
        targets = [r for r in dt if r["subject_id"] == drug]
        drugs.append({
            "drug_id": drug,
            "name": (links + targets)[0]["subject_name"],
            "disease_links": [_disease_link(r) for r in links],
            "targets": [{"gene_id": r["object_id"], "symbol": r["object_name"], "action": r["relationship_source"],
                         "source": r["original_source"], "licence_layer": r["licence_layer"],
                         "target_associated_in_view": r["object_id"] in gene_ids} for r in targets],
        })

    def top(rows: list[dict[str, Any]], cell: bool) -> list[dict[str, Any]]:
        out = []
        for r in sorted(rows, key=lambda r: -r["value"])[:n_top]:
            item = {"tissue_id": r["tissue_id"], "tissue": r["tissue_name"] or r["tissue_from_source"],
                    "tissue_from_source": r["tissue_from_source"], "value": r["value"]}
            if cell:
                item.update(cell_type_id=r["cell_type_id"], cell_type=r["cell_type_name"] or r["cell_type_from_source"])
            out.append(item)
        return out

    levels_by_gene: dict[str, list[dict[str, Any]]] = {}
    for r in levels:
        levels_by_gene.setdefault(r["feature_id"], []).append(r)
    expression = []
    for gene in [g["gene_id"] for g in genes if g["gene_id"] in levels_by_gene][:n_expression_genes]:
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in levels_by_gene[gene]:
            groups.setdefault((r["original_source"], r["unit"]), []).append(r)
        by_source = []
        for (src, unit), rows in sorted(groups.items()):
            has_cell = [r["cell_type_id"] is not None or r["cell_type_from_source"] is not None for r in rows]
            cell_rows = [r for r, c in zip(rows, has_cell) if c]
            tissue_rows = [r for r, c in zip(rows, has_cell) if not c]
            by_source.append({"source": src, "unit": unit, "licence_layer": rows[0]["licence_layer"], "n_rows": len(rows),
                              "top_tissues": top(tissue_rows, False), "top_cell_types": top(cell_rows, True)})
        expression.append({"gene_id": gene, "symbol": levels_by_gene[gene][0]["feature_name"], "by_source": by_source})

    return {
        "disease_id": disease,
        "view": layer,
        "layers": meta["layers"].split(","),
        "licence_label": meta["licence_label"],
        "genes": genes,
        "drugs": drugs,
        "expression_label": EXPRESSION_LABEL,
        "expression": expression,
    }


def _disease_link(r: dict[str, Any]) -> dict[str, Any]:
    detail = json.loads(r["source_detail"]) if r["source_detail"] is not None else None
    stages = detail.get("clinicalStages") if isinstance(detail, dict) else None
    if not (isinstance(stages, list) and stages and all(isinstance(s, str) for s in stages)):
        stages = None
    return {"source": r["original_source"], "detail": detail, "clinical_stages": stages,
            "licence_layer": r["licence_layer"]}


def _render_link(link: dict[str, Any]) -> str:
    if link["detail"] is None:
        return f"{link['source']} (no detail given)"
    if link["clinical_stages"] is not None:
        return f"{link['source']} ({'/'.join(link['clinical_stages'])})"
    return f"{link['source']} (no clinical stage given; detail: {json.dumps(link['detail'], sort_keys=True)})"


def render_disease_query(result: dict[str, Any], n_genes: int = 10) -> str:
    fmt = lambda v: "n/a" if v is None else f"{v:.3f}"
    lines = [f"=== {result['disease_id']} in view '{result['view']}' ({result['licence_label']}) ==="]
    lines.append(f"\n1. GENES ASSOCIATED WITH THE DISEASE: {len(result['genes'])} (top {n_genes})")
    for g in result["genes"][:n_genes]:
        srcs = ", ".join(f"{e['source']}={fmt(e['score'])}"
                         + (f" [{e['relationship_type']}]" if e["relationship_type"] else "") for e in g["edges"])
        release = ",".join(sorted({e["release"] for e in g["edges"]}))
        lines.append(f"  - {g['symbol'] or 'no symbol given'} ({g['gene_id']}) rank={fmt(g['rank_score'])} by {g['rank_basis']}, "
                     f"release={release}: {srcs}")
    lines.append(f"\n2. DRUGS ACTING ON THESE GENES OR LINKED TO THE DISEASE: {len(result['drugs'])}")
    for d in result["drugs"]:
        links = ", ".join(_render_link(l) for l in d["disease_links"])
        tg = ", ".join(f"{t['action']} {t['symbol'] or t['gene_id']}" + ("" if t["target_associated_in_view"] else " (not associated in this view)")
                       for t in d["targets"])
        lines.append(f"  - {d['name'] or 'no name given'} ({d['drug_id']}): disease links [{links or 'none in this view'}]; targets [{tg or 'none in this view'}]")
    lines.append(f"\n3. {result['expression_label']}")
    for g in result["expression"]:
        lines.append(f"  {g['symbol'] or 'no symbol given'} ({g['gene_id']}):")
        for s in g["by_source"]:
            tis = ", ".join(f"{t['tissue']} ({t['tissue_from_source']}) {t['value']:.4g}" for t in s["top_tissues"]) or "none"
            cel = ", ".join(f"{t['cell_type']}" + (f" in {t['tissue']}" if t["tissue"] else " (no tissue given)")
                            + f" {t['value']:.4g}" for t in s["top_cell_types"]) or "none"
            lines.append(f"    {s['source']} [{s['unit']}], {s['n_rows']} rows. Tissues: {tis}. Cell types: {cel}")
    return "\n".join(lines)
