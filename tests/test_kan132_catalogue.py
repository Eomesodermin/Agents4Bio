"""KAN-132: the paper catalogue seeded from imported edges, with metadata, status, licence views and exclusions.

Fixture tables are built here; metadata responses are served by a fake in the shape of the Europe PMC, NCBI and
annotation responses, with free text in them to show it never reaches the output. No test touches the network.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
import re
import sys
import urllib.parse

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import catalogue
from a4b.imports import SCHEMAS, read_table

FIXTURES = REPO_ROOT / "tests" / "fixtures"
ABSTRACT = "SECRET ABSTRACT TEXT"
OPEN_VIEW = catalogue.VIEW_FILES["open_core"]
COMBINED_VIEW = catalogue.VIEW_FILES["combined_open_core_share_alike"]
ALL_VIEW = catalogue.VIEW_FILES["internal_all_layers"]


def _row(schema_name, **kw):
    base = {f.name: None for f in SCHEMAS[schema_name]}
    base.update(kw)
    return base


def _write(path, name, rows):
    pq.write_table(pa.Table.from_pylist(rows, schema=SCHEMAS[name]), path)


def _assertion(aid, source, layer, pubs, subject=("gene", "G1"), obj=("disease", "D")):
    return _row("assertions", assertion_id=aid, subject_id=subject[1], subject_type=subject[0],
                subject_name=subject[1], object_id=obj[1], object_type=obj[0], object_name=obj[1],
                relationship_source="r", original_source=source, release="26.09", publication_ids=pubs,
                source_tier="T0", licence="l", licence_layer=layer)


def _evidence(eid, aid, source, layer, pubs):
    return _row("evidence", evidence_id=eid, assertion_id=aid, target_id="t", disease_id="D", datasource_id=source,
                publication_ids=pubs, n_total_for_source=1, n_sampled_for_source=1, release="26.09",
                source_tier="T0", licence="l", licence_layer=layer)


def _tables(path, assertions, evidence):
    path.mkdir()
    _write(path / "assertions.parquet", "assertions", assertions)
    _write(path / "evidence.parquet", "evidence", evidence)
    (path / "build_summary.json").write_text(json.dumps({"disease_id": "D", "release": "26.09"}))
    return path


@pytest.fixture
def tables(tmp_path):
    return _tables(tmp_path / "tables", [
        _assertion("a1", "eva", "open_core", []),
        _assertion("a2", "europepmc", "unreviewed", [], subject=("gene", "G2")),
        _assertion("a3", "chembl", "share_alike", ["300"], subject=("drug", "DRUG"), obj=("gene", "G1")),
    ], [
        _evidence("e1", "a1", "eva", "open_core", ["100", "200"]),
        _evidence("e2", "a2", "europepmc", "unreviewed", ["200", "400", "500"]),
        _evidence("e3", "a2", "europepmc", "unreviewed", ["400"]),
    ])


def _epmc(pmid, pmcid, title, oa, licence=None, source="MED", doi=None, types=("research-article",), relations=()):
    r = {"id": pmid, "source": source, "pmcid": pmcid, "doi": doi or f"10.1/{pmid}", "title": title,
         "pubYear": "2020", "journalInfo": {"journal": {"title": "J Test"}}, "isOpenAccess": oa,
         "abstractText": ABSTRACT, "authorList": {"author": []}, "pubTypeList": {"pubType": list(types)},
         "commentCorrectionList": {"commentCorrection": [
             {"source": s, "id": i, "type": t, "reference": ABSTRACT} for t, s, i in relations]}}
    if source == "MED":
        r["pmid"] = pmid
    if licence:
        r["license"] = licence
    return r


EPMC = {r["id"]: r for r in [
    _epmc("100", "PMC1000", "Paper 100", "Y", "cc by"),
    _epmc("200", "", "Paper 200", "N"),
    _epmc("700", "PMC9999", "Paper 700", "Y", "cc by"),
]}
NCBI = {"300": {"title": "Paper 300", "pubdate": "2019 Jan", "source": "J Old",
                "articleids": [{"idtype": "doi", "value": "10.1/300"}]}}
ACCESSIONS = {"MED:100": [("GSE1", "GEO"), ("RRID:AB_1", "RRID"), ("6WM2", "PDBe")], "MED:700": [("PRJEB1", "ENA")]}
ANNOT_OMIT_IN_BATCH: set = set()
ANNOT_OMIT_ALWAYS: set = set()


class FakeNet:
    def __init__(self, fail=()):
        self.urls = []
        self.fail = set(fail)

    def __call__(self, url):
        self.urls.append(url)
        parsed = urllib.parse.urlparse(url)
        kind = "search" if parsed.path.endswith("/search") else "annotations" if "annotations" in parsed.path else "ncbi"
        if "all" in self.fail or kind in self.fail:
            raise OSError("network down")
        q = urllib.parse.parse_qs(parsed.query)
        if kind == "search":
            query = q["query"][0]
            if "PMCID:" in query:
                wanted = re.findall(r"PMCID:(\w+)", query)
                hits = [r for r in EPMC.values() if r["pmcid"] in wanted]
            else:
                hits = [EPMC[i] for i in re.findall(r"EXT_ID:(\w+)", query) if i in EPMC]
            return json.dumps({"hitCount": len(hits), "resultList": {"result": hits}}).encode()
        if kind == "annotations":
            refs = q["articleIds"][0].split(",")
            out = []
            for ref in refs:
                if ref in ANNOT_OMIT_ALWAYS or (ref in ANNOT_OMIT_IN_BATCH and len(refs) > 1):
                    continue
                src, ext = ref.split(":")
                out.append({"source": src, "extId": ext, "annotations": [
                    {"exact": a, "subType": t, "prefix": ABSTRACT, "postfix": ABSTRACT}
                    for a, t in ACCESSIONS.get(ref, [])]})
            return json.dumps(out).encode()
        ids = q["id"][0].split(",")
        result = {i: NCBI[i] for i in ids if i in NCBI}
        return json.dumps({"result": {"uids": list(result), **result}}).encode()


@pytest.fixture
def net(monkeypatch):
    fake = FakeNet()
    monkeypatch.setattr(catalogue, "http_get", fake)
    monkeypatch.setattr(catalogue.time, "sleep", lambda s: None)
    monkeypatch.setattr(catalogue, "_code_state", lambda: "test")
    ANNOT_OMIT_IN_BATCH.clear()
    ANNOT_OMIT_ALWAYS.clear()
    yield fake
    ANNOT_OMIT_IN_BATCH.clear()
    ANNOT_OMIT_ALWAYS.clear()


def _read(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def _build(tables, tmp_path, name="out", **kw):
    out = tmp_path / name
    summary = catalogue.build_catalogue(tables, out, **kw)
    papers = {r["paper_id"]: r for r in _read(out / "papers.csv")}
    return out, summary, papers


def _view(out, fname):
    return {r["paper_id"]: r for r in _read(out / fname)}


def test_seed_collects_ids_and_one_link_per_source(tables):
    seeds = catalogue.seed_from_tables(read_table(tables / "assertions.parquet", "assertions"),
                                       read_table(tables / "evidence.parquet", "evidence"))
    assert set(seeds) == {"100", "200", "300", "400", "500"}
    assert set(seeds["200"]) == {"eva", "europepmc"}
    assert seeds["200"]["eva"] == {"layers": {"open_core"}, "edges": {"a1"}, "genes": {"G1"}}
    assert seeds["200"]["europepmc"]["genes"] == {"G2"}
    assert seeds["300"]["chembl"]["edges"] == {"a3"} and seeds["300"]["chembl"]["genes"] == {"G1"}


def test_paper_rows_hold_only_what_comes_from_the_paper(tables, tmp_path, net):
    out, summary, papers = _build(tables, tmp_path)
    assert set(papers) == {"PMID:100", "PMID:200", "PMID:300"}
    assert list(_read(out / "papers.csv")[0]) == catalogue.PAPER_COLUMNS
    for forbidden in ("sources", "genes", "n_edges", "rank", "rank_group", "text_mining_only", "licence_layer"):
        assert forbidden not in catalogue.PAPER_COLUMNS
    p100, p200, p300 = papers["PMID:100"], papers["PMID:200"], papers["PMID:300"]
    assert (p100["title"], p100["year"], p100["journal"], p100["pmcid"]) == ("Paper 100", "2020", "J Test", "PMC1000")
    assert p100["europe_pmc_open_access"] == "yes" and p100["pmc_copy"] == "yes"
    assert p100["open_access_licence"] == "cc by" and p100["record_type"] == "research-article"
    assert p100["data_accessions"] == "GEO:GSE1" and p100["structure_ids"] == "PDBe:6WM2"
    assert p200["europe_pmc_open_access"] == "no" and p200["pmc_copy"] == "no"
    assert p300["metadata_source"] == "pubmed" and p300["europe_pmc_open_access"] == "unknown"
    assert summary["text_mining_only_ids_on_edges"] == 2


def test_views_use_only_visible_links(tables, tmp_path, net):
    out, summary, papers = _build(tables, tmp_path, added_ids=["PMC9999"])
    open_view = _view(out, OPEN_VIEW)
    assert [r["paper_id"] for r in _read(out / OPEN_VIEW)] == ["PMID:100", "PMID:200", "PMID:700", "PMID:300"]
    assert open_view["PMID:100"]["rank_group"] == "1" and open_view["PMID:200"]["rank_group"] == "2"
    assert open_view["PMID:200"]["sources"] == "eva" and open_view["PMID:200"]["n_edges"] == "1"
    assert open_view["PMID:300"]["rank_group"] == "5"
    assert open_view["PMID:300"]["evidence_link"] == "no_visible_link_in_this_view"
    assert open_view["PMID:300"]["sources"] == "" and open_view["PMID:700"]["rank_group"] == "5"
    combined = _view(out, COMBINED_VIEW)
    assert combined["PMID:300"]["rank_group"] == "2" and combined["PMID:300"]["sources"] == "chembl"
    allv = _view(out, ALL_VIEW)
    assert allv["PMID:200"]["sources"] == "europepmc;eva" and allv["PMID:200"]["n_edges"] == "2"
    assert summary["views"]["open_core"]["papers_with_no_visible_link"] == 2
    assert "at least one link from a curated source" in summary["rank_rule"]
    assert "not proof" in summary["rank_rule"]


def test_text_mining_only_paper_is_marked_and_kept(tables, tmp_path, net, monkeypatch):
    monkeypatch.setitem(EPMC, "400", _epmc("400", "", "Paper 400", "N"))
    out, summary, papers = _build(tables, tmp_path)
    allv = _view(out, ALL_VIEW)
    assert allv["PMID:400"]["text_mining_only"] == "True" and allv["PMID:400"]["sources"] == "europepmc"
    assert allv["PMID:200"]["text_mining_only"] == "False"
    assert "PMID:400" in papers and "sources" not in papers["PMID:400"]


def test_text_mining_only_paper_ranks_below_curated_even_when_open_access_with_data(tables, tmp_path, net, monkeypatch):
    monkeypatch.setitem(EPMC, "400", _epmc("400", "PMC4000", "Paper 400", "Y", "cc by"))
    monkeypatch.setitem(ACCESSIONS, "MED:400", [("GSE9", "GEO")])
    out, summary, papers = _build(tables, tmp_path)
    allv = _view(out, ALL_VIEW)
    assert [r["paper_id"] for r in _read(out / ALL_VIEW)] == ["PMID:100", "PMID:200", "PMID:300", "PMID:400"]
    assert allv["PMID:400"]["rank_group"] == "3" and allv["PMID:200"]["rank_group"] == "2"
    assert summary["views"]["internal_all_layers"]["by_rank_group"] == {"1": 1, "2": 2, "3": 1, "4": 0, "5": 0}


def test_paper_cited_by_open_and_restricted_sources_is_one_row_with_two_links(tmp_path, net):
    d = _tables(tmp_path / "t", [_assertion("a1", "eva", "open_core", []),
                                  _assertion("a2", "genomics_england", "restricted", [])],
                [_evidence("e1", "a1", "eva", "open_core", ["100"]),
                 _evidence("e2", "a2", "genomics_england", "restricted", ["100"])])
    out, summary, papers = _build(d, tmp_path)
    assert list(papers) == ["PMID:100"]
    links = _read(out / catalogue.LINKS_FILE)
    assert {(r["source"], r["licence_layer"]) for r in links} == {("eva", "open_core"), ("genomics_england", "restricted")}
    assert all(r["paper_id"] == "PMID:100" and r["n_edges"] == "1" for r in links)
    open_row = _view(out, OPEN_VIEW)["PMID:100"]
    assert open_row["sources"] == "eva" and open_row["n_edges"] == "1"


def test_restricted_only_paper_leaves_no_trace_in_papers_or_open_core_view(tmp_path, net):
    d = _tables(tmp_path / "t", [_assertion("a1", "eva", "open_core", []),
                                  _assertion("a2", "genomics_england", "restricted", []),
                                  _assertion("a3", "genomics_england", "restricted", [])],
                [_evidence("e1", "a1", "eva", "open_core", ["100"]),
                 _evidence("e2", "a2", "genomics_england", "restricted", ["200"]),
                 _evidence("e3", "a3", "genomics_england", "restricted", ["200"])])
    out, summary, papers = _build(d, tmp_path)
    assert "PMID:200" in papers
    for fname in ("papers.csv", OPEN_VIEW, COMBINED_VIEW):
        text = (out / fname).read_text()
        assert "genomics_england" not in text and "restricted" not in text
    row = _view(out, OPEN_VIEW)["PMID:200"]
    assert (row["rank_group"], row["n_edges"], row["sources"], row["genes"]) == ("5", "0", "", "")
    assert row["evidence_link"] == "no_visible_link_in_this_view"
    assert _view(out, ALL_VIEW)["PMID:200"]["n_edges"] == "2"


def test_within_one_source_the_strictest_layer_is_kept(tmp_path, net):
    d = _tables(tmp_path / "t", [_assertion("a1", "src", "open_core", []), _assertion("a2", "src", "restricted", [])],
                [_evidence("e1", "a1", "src", "open_core", ["100"]), _evidence("e2", "a2", "src", "restricted", ["100"])])
    out, _, _ = _build(d, tmp_path)
    assert [r["licence_layer"] for r in _read(out / catalogue.LINKS_FILE)] == ["restricted"]
    assert _view(out, OPEN_VIEW)["PMID:100"]["evidence_link"] == "no_visible_link_in_this_view"


def test_unresolved_ids_land_in_exclusions_with_a_reason_that_matches_what_was_asked(tables, tmp_path, net):
    out, summary, papers = _build(tables, tmp_path, added_ids=["PMC5555"])
    excl = {r["id"]: r for r in _read(out / catalogue.INTERNAL_EXCLUSIONS_FILE)}
    assert set(excl) == {"400", "500", "PMC5555"}
    assert {r["id"] for r in _read(out / "exclusions.csv")} == {"PMC5555"}
    assert list(_read(out / "exclusions.csv")[0]) == ["id", "reason", "in_catalogue"]
    assert excl["400"]["reason"] == "no record in Europe PMC or PubMed"
    assert "PubMed is not queried" in excl["PMC5555"]["reason"]
    assert excl["400"]["in_catalogue"] == "no" and excl["400"]["n_edges"] == "1"
    assert "PMID:400" not in papers and summary["ids_unresolved"] == 3


def test_failed_requests_are_recorded_as_unresolved(tables, tmp_path, monkeypatch):
    monkeypatch.setattr(catalogue, "http_get", FakeNet(fail={"all"}))
    monkeypatch.setattr(catalogue.time, "sleep", lambda s: None)
    out, summary, papers = _build(tables, tmp_path)
    assert papers == {}
    excl = _read(out / catalogue.INTERNAL_EXCLUSIONS_FILE)
    assert len(excl) == 5 and all("request failed" in r["reason"] for r in excl)
    assert {r["id"] for r in _read(out / "exclusions.csv")} == {"100", "200"}


def test_pubmed_request_failure_is_recorded_not_ignored(tables, tmp_path, monkeypatch):
    monkeypatch.setattr(catalogue, "http_get", FakeNet(fail={"ncbi"}))
    monkeypatch.setattr(catalogue.time, "sleep", lambda s: None)
    out, summary, papers = _build(tables, tmp_path)
    excl = {r["id"]: r for r in _read(out / catalogue.INTERNAL_EXCLUSIONS_FILE)}
    assert "PubMed request failed" in excl["300"]["reason"] and "PMID:300" not in papers


def test_accession_lookup_failure_keeps_the_paper_and_records_the_gap(tables, tmp_path, monkeypatch):
    monkeypatch.setattr(catalogue, "http_get", FakeNet(fail={"annotations"}))
    monkeypatch.setattr(catalogue.time, "sleep", lambda s: None)
    out, summary, papers = _build(tables, tmp_path)
    assert {"PMID:100", "PMID:200", "PMID:300"} <= set(papers)
    gaps = [r for r in _read(out / "exclusions.csv") if r["in_catalogue"] == "yes"]
    assert {r["id"] for r in gaps} == {"PMID:100", "PMID:200", "PMID:300"}
    assert all("accession lookup request failed" in r["reason"] for r in gaps)


def test_article_missing_from_an_annotation_batch_is_asked_for_alone(tables, tmp_path, net):
    ANNOT_OMIT_IN_BATCH.add("MED:100")
    ANNOT_OMIT_ALWAYS.add("MED:200")
    out, summary, papers = _build(tables, tmp_path)
    assert papers["PMID:100"]["data_accessions"] == "GEO:GSE1"
    gaps = {r["id"]: r["reason"] for r in _read(out / "exclusions.csv") if r["in_catalogue"] == "yes"}
    assert set(gaps) == {"PMID:200"} and "single-ID retry" in gaps["PMID:200"]


def test_hand_added_paper_and_hand_set_status(tables, tmp_path, net):
    statuses = {"PMC9999": ("claims_extracted", "drafted in a dry run"), "100": ("taken", "")}
    out, summary, papers = _build(tables, tmp_path, added_ids=["PMC9999", "100"], statuses=statuses)
    assert papers["PMID:700"]["hand_added"] == "yes" and papers["PMID:700"]["status"] == "claims_extracted"
    assert papers["PMID:700"]["status_note"] == "drafted in a dry run"
    assert papers["PMID:100"]["hand_added"] == "yes" and papers["PMID:100"]["status"] == "taken"
    assert papers["PMID:200"]["status"] == "listed" and papers["PMID:200"]["hand_added"] == "no"


def test_status_for_an_id_on_no_edge_and_in_no_list_is_an_error(tables, tmp_path, net):
    with pytest.raises(ValueError, match="never known"):
        _build(tables, tmp_path, statuses={"PMC9999": ("verified", "")})


def test_status_for_an_id_nothing_knows_fails_and_says_so(tables, tmp_path, net):
    with pytest.raises(ValueError, match="never known"):
        _build(tables, tmp_path, statuses={"123456": ("verified", "")})


def test_two_status_lines_for_one_paper_is_an_error(tables, tmp_path, net, tmp_path_factory):
    f = tmp_path / "s.csv"
    f.write_text("id,status,note\n100,taken,\n100,verified,\n")
    with pytest.raises(ValueError, match="more than one status"):
        catalogue.read_statuses(f)
    with pytest.raises(ValueError, match="same paper"):
        _build(tables, tmp_path, statuses={"100": ("taken", ""), "PMC1000": ("verified", "")})


def test_status_file_rejects_unknown_status(tmp_path):
    f = tmp_path / "s.csv"
    f.write_text("id,status,note\n100,done,\n")
    with pytest.raises(ValueError, match="not one of"):
        catalogue.read_statuses(f)


def test_records_sharing_a_doi_merge_and_a_status_by_doi_reaches_one_paper(tmp_path, net, monkeypatch):
    monkeypatch.setitem(EPMC, "PPR9", _epmc("PPR9", "", "Preprint form", "N", source="PPR", doi="10.9/x"))
    monkeypatch.setitem(EPMC, "900", _epmc("900", "", "Same work", "N", doi="10.9/X"))
    d = _tables(tmp_path / "t", [_assertion("a1", "eva", "open_core", []), _assertion("a2", "chembl", "share_alike", [])],
                [_evidence("e1", "a1", "eva", "open_core", ["900"]), _evidence("e2", "a2", "chembl", "share_alike", ["PPR9"])])
    out, summary, papers = _build(d, tmp_path, statuses={"10.9/x": ("taken", "")})
    assert list(papers) == ["PMID:900"]
    assert papers["PMID:900"]["other_ids"] == "900;PPR9" and papers["PMID:900"]["status"] == "taken"
    assert summary["records_merged_by_shared_identifier"] == 1
    links = _read(out / catalogue.LINKS_FILE)
    assert {r["source"] for r in links} == {"eva", "chembl"} and {r["paper_id"] for r in links} == {"PMID:900"}


def test_preprint_and_journal_version_are_paired_not_merged(tmp_path, net, monkeypatch):
    monkeypatch.setitem(EPMC, "800", _epmc("800", "", "Preprint", "N", doi="10.1/pre",
                                           relations=[("Update in", "MED", "801")]))
    monkeypatch.setitem(EPMC, "801", _epmc("801", "", "Journal version", "N", doi="10.1/pub",
                                           relations=[("Update of", "MED", "800"), ("Preprint in", "PPR", "PPR77")]))
    d = _tables(tmp_path / "t", [_assertion("a1", "eva", "open_core", [])],
                [_evidence("e1", "a1", "eva", "open_core", ["800", "801"])])
    out, summary, papers = _build(d, tmp_path)
    assert set(papers) == {"PMID:800", "PMID:801"} and summary["records_merged_by_shared_identifier"] == 0
    pairs = {(r["preprint_id"], r["published_id"]): r for r in _read(out / "preprint_pairs.csv")}
    assert pairs[("MED:800", "MED:801")]["both_in_catalogue"] == "yes"
    assert pairs[("PPR:PPR77", "MED:801")]["both_in_catalogue"] == "no"
    assert summary["preprint_pairs"] == 2 and summary["preprint_pairs_with_both_in_catalogue"] == 1


def test_data_accession_filters_and_structure_ids_do_not_raise_rank(tables, tmp_path, net, monkeypatch):
    assert catalogue._data_accession({"type": "ENA", "id": "PRJEB12345"}) == ("data", "ENA:PRJEB12345")
    assert catalogue._data_accession({"type": "ENA", "id": "BC022539"}) is None
    assert catalogue._data_accession({"type": "UniProt", "id": "P01009"}) is None
    assert catalogue._data_accession({"type": "DOI", "id": "10.5281/zenodo.1#x"}) == ("doi", "Zenodo:10.5281/zenodo.1")
    assert catalogue._data_accession({"type": "DOI", "id": "10.5061/dryad.9"}) == ("doi_rank", "Dryad:10.5061/dryad.9")
    assert catalogue._data_accession({"type": "DOI", "id": "10.1016/j.cell.2020.1"}) is None
    assert catalogue._data_accession({"type": "PDBe", "id": "8q21"}) == ("structure", "PDBe:8q21")
    for kept in ("ArrayExpress", "BioProject", "BioSample", "PRIDE", "MetaboLights", "BioStudies", "EMDB", "EMPIAR",
                 "SRA", "GEO", "EGA", "dbGaP"):
        assert catalogue._data_accession({"type": kept, "id": "X1"}) == ("data", f"{kept}:X1")
    monkeypatch.setitem(ACCESSIONS, "MED:100", [("6WM2", "PDBe")])
    out, _, papers = _build(tables, tmp_path)
    assert papers["PMID:100"]["data_accession_mentioned"] == "False" and papers["PMID:100"]["structure_ids"] == "PDBe:6WM2"
    assert _view(out, OPEN_VIEW)["PMID:100"]["rank_group"] == "2"


def test_only_some_repository_dois_raise_the_rank_group(tables, tmp_path, net, monkeypatch):
    monkeypatch.setitem(ACCESSIONS, "MED:100", [("10.5281/zenodo.1#a", "DOI"), ("10.5281/zenodo.1#b", "DOI")])
    monkeypatch.setitem(ACCESSIONS, "MED:200", [("10.5061/dryad.1", "DOI")])
    out, _, papers = _build(tables, tmp_path)
    assert papers["PMID:100"]["repository_dois"] == "Zenodo:10.5281/zenodo.1"
    assert papers["PMID:100"]["data_accession_mentioned"] == "False" and papers["PMID:100"]["data_accessions"] == ""
    assert papers["PMID:200"]["data_accession_mentioned"] == "True"


def test_flag_and_pmc_copy_are_separate_and_markup_is_stripped_from_titles(tables, tmp_path, net, monkeypatch):
    monkeypatch.setitem(EPMC, "200", _epmc("200", "PMC2000", "H&lt;sup&gt;+&lt;/sup&gt;-ATPase &amp; <i>Tsc2</i>", "N",
                                           "cc by", types=("Book Chapter",)))
    out, summary, papers = _build(tables, tmp_path)
    p = papers["PMID:200"]
    assert p["title"] == "H+-ATPase & Tsc2"
    assert (p["europe_pmc_open_access"], p["pmc_copy"], p["open_access_licence"], p["record_type"]) == (
        "no", "yes", "cc by", "Book Chapter")
    assert summary["not_open_access_flag_but_pmc_copy"] == 1


def test_untrimmed_record_is_trimmed_to_ids_and_short_fields():
    raw = json.loads((FIXTURES / "kan132_untrimmed_record.json").read_text())
    kept = catalogue._keep_epmc(raw)
    assert set(kept) == {"id", "source", "pmid", "pmcid", "doi", "title", "pubYear", "isOpenAccess", "license",
                         "journal", "pub_types", "relations"}
    assert kept["relations"] == [{"type": "Update in", "source": "MED", "id": "2"}]
    assert kept["journal"] == "JOURNAL" and kept["pub_types"] == ["research-article", "Preprint"]
    assert "PLACEHOLDER-FREE-TEXT" not in json.dumps(kept)
    ann = catalogue._keep_annotations([{"source": "MED", "extId": "1", "annotations": [
        {"exact": "GSE1", "subType": "GEO", "prefix": "PLACEHOLDER-FREE-TEXT"},
        {"exact": "1234", "subType": "OMIM"}, {"exact": "rs1", "subType": "RefSNP"}]}])
    assert ann == [{"source": "MED", "extId": "1", "accessions": [{"id": "GSE1", "type": "GEO"}]}]


def test_no_abstract_or_context_text_is_stored(tables, tmp_path, net):
    out, _, _ = _build(tables, tmp_path)
    for f in out.rglob("*"):
        if f.is_file():
            assert ABSTRACT not in f.read_text(), f


def test_requests_carry_no_identity_in_url_or_headers(monkeypatch):
    seen = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    monkeypatch.setattr(catalogue.urllib.request, "urlopen", lambda req, timeout=None: seen.append(req) or Response())
    catalogue.http_get("https://example.org/x?query=1")
    headers = {k.lower(): v for k, v in seen[0].header_items()}
    assert headers == {"user-agent": "Python-urllib/3"}
    assert seen[0].full_url == "https://example.org/x?query=1"


def test_cache_prevents_refetch_and_a_read_only_cache_is_copied_not_written(tables, tmp_path, net):
    first, _, _ = _build(tables, tmp_path)
    n = len(net.urls)
    before = {p.name: p.read_bytes() for p in (first / "cache").iterdir()}
    second, _, _ = _build(tables, tmp_path, name="out2", cache_dir=first / "cache")
    assert len(net.urls) == n
    assert {p.name: p.read_bytes() for p in (first / "cache").iterdir()} == before
    assert {p.name for p in (second / "cache").iterdir()} == set(before)
    assert all("fetched" in json.loads(p.read_text()) for p in (second / "cache").iterdir())


def test_old_cache_entries_are_retrimmed_or_fetched_again(tmp_path, net):
    old = tmp_path / "old"
    old.mkdir()
    ids = ["100"]
    params = {"articleIds": "MED:100", "type": "Accession Numbers", "format": "JSON"}
    url = catalogue.EPMC_ANNOTATIONS + "?" + urllib.parse.urlencode(params)
    name = catalogue.hashlib.sha256(url.encode()).hexdigest()[:24] + ".json"
    (old / name).write_text(json.dumps([{"source": "MED", "extId": "100", "accessions": [
        {"id": "GSE1", "type": "GEO"}, {"id": "1234", "type": "OMIM"}]}]))
    cache = catalogue.Cache(tmp_path / "new", read_dir=old)
    records, _ = catalogue.resolve_ids(ids, cache)
    n = len(net.urls)
    found, problems = catalogue.fetch_accessions(records, cache)
    assert len(net.urls) == n and found["100"]["data"] == ["GEO:GSE1"] and problems == {}
    entry = json.loads((tmp_path / "new" / name).read_text())
    assert entry["data"][0]["accessions"] == [{"id": "GSE1", "type": "GEO"}] and entry["fetched"]
    assert any("search" in u for u in net.urls)


def test_refetch_forces_a_single_request_for_that_id(tables, tmp_path, net):
    out, _, _ = _build(tables, tmp_path)
    net.urls.clear()
    cache = catalogue.Cache(out / "cache", refetch={"100"})
    catalogue.resolve_ids(["100", "200"], cache)
    searches = [urllib.parse.parse_qs(urllib.parse.urlparse(u).query)["query"][0] for u in net.urls]
    assert any(q.count("EXT_ID") == 1 and "100" in q for q in searches)


def test_left_the_edges_keeps_statused_previous_papers_and_reports_every_loss(tables, tmp_path, net):
    first, _, _ = _build(tables, tmp_path, added_ids=["PMC9999"], statuses={"200": ("taken", "")})
    d = _tables(tmp_path / "t2", [_assertion("a1", "eva", "open_core", [])],
                [_evidence("e1", "a1", "eva", "open_core", ["100"])])
    out, summary, papers = _build(d, tmp_path, name="out2", previous_dir=first, cache_dir=first / "cache",
                                  statuses={"200": ("taken", "")})
    left = {r["paper_id"]: r for r in _read(out / catalogue.LEFT_FILE)}
    assert set(left) == {"PMID:200", "PMID:300", "PMID:700"}
    assert left["PMID:200"]["kept_in_new_catalogue"] == "yes" and left["PMID:300"]["kept_in_new_catalogue"] == "no"
    assert left["PMID:700"]["kept_in_new_catalogue"] == "no" and "ID list" in left["PMID:700"]["reason"]
    assert "PMID:200" in papers and papers["PMID:200"]["status"] == "taken" and "PMID:300" not in papers
    assert summary["left_the_edges"] == 3


def test_previous_paper_is_matched_on_other_ids_too(tmp_path, net, monkeypatch):
    monkeypatch.setitem(EPMC, "PPR9", _epmc("PPR9", "", "Preprint form", "N", source="PPR", doi="10.9/x"))
    prev = tmp_path / "prev"
    prev.mkdir()
    (prev / "papers.csv").write_text("paper_id,pmid,pmcid,doi,other_ids,title,status,hand_added\n"
                                     "PPR9,,,,PPR9,Preprint form,listed,no\n")
    d = _tables(tmp_path / "t", [_assertion("a1", "eva", "open_core", [])],
                [_evidence("e1", "a1", "eva", "open_core", ["PPR9"])])
    out, summary, _ = _build(d, tmp_path, previous_dir=prev)
    assert _read(out / catalogue.LEFT_FILE) == [] and summary["left_the_edges"] == 0


def test_papers_with_a_status_are_in_a_separate_block_and_not_ranked(tables, tmp_path, net):
    out, summary, _ = _build(tables, tmp_path, added_ids=["PMC9999"], statuses={"PMC9999": ("claims_extracted", ""),
                                                                                "200": ("taken", "")})
    rows = _read(out / OPEN_VIEW)
    assert [r["block"] for r in rows] == ["already_in_map", "already_in_map", "to_read_next", "to_read_next"]
    assert [r["paper_id"] for r in rows[:2]] == ["PMID:200", "PMID:700"]
    assert all(r["rank"] == "" and r["rank_group"] == "" for r in rows[:2])
    assert [r["rank"] for r in rows[2:]] == ["1", "2"]
    assert summary["views"]["open_core"]["already_in_map"] == 2
    assert "already in the map" in summary["rank_rule"] or "already in the map" in (out / "summary.md").read_text()


def test_preprint_and_published_papers_point_at_each_other_in_each_view(tmp_path, net, monkeypatch):
    monkeypatch.setitem(EPMC, "800", _epmc("800", "", "Preprint", "N", doi="10.1/pre",
                                           relations=[("Update in", "MED", "801")]))
    monkeypatch.setitem(EPMC, "801", _epmc("801", "", "Journal version", "N", doi="10.1/pub",
                                           relations=[("Update of", "MED", "800")]))
    d = _tables(tmp_path / "t", [_assertion("a1", "eva", "open_core", [])],
                [_evidence("e1", "a1", "eva", "open_core", ["800", "801"])])
    out, summary, _ = _build(d, tmp_path)
    for fname in (OPEN_VIEW, COMBINED_VIEW, ALL_VIEW):
        v = _view(out, fname)
        assert v["PMID:800"]["published_version"] == "PMID:801" and v["PMID:801"]["preprint"] == "PMID:800"
    assert len(_read(out / "preprint_pairs.csv")) == 1


def test_every_file_without_not_for_publishing_in_its_name_is_free_of_non_public_layers(tmp_path, net, monkeypatch):
    monkeypatch.setitem(EPMC, "400", _epmc("400", "", "Paper 400", "N"))
    d = _tables(tmp_path / "t", [_assertion("a1", "eva", "open_core", []),
                                  _assertion("a2", "genomics_england", "restricted", [], subject=("gene", "G2")),
                                  _assertion("a3", "europepmc", "unreviewed", [], subject=("gene", "G3"))],
                [_evidence("e1", "a1", "eva", "open_core", ["100", "200"]),
                 _evidence("e2", "a2", "genomics_england", "restricted", ["200", "300"]),
                 _evidence("e3", "a3", "europepmc", "unreviewed", ["200", "400", "500"])])
    out, internal, _ = _build(d, tmp_path)
    public_files = [f for f in out.rglob("*") if f.is_file() and "NOT_FOR_PUBLISHING" not in f.name]
    assert {f.name for f in public_files} >= {"papers.csv", "exclusions.csv", "summary.md", "summary.json",
                                              OPEN_VIEW, COMBINED_VIEW, "preprint_pairs.csv"}
    for f in public_files:
        text = f.read_text()
        for name in ("genomics_england", "europepmc", "restricted", "unreviewed"):
            assert name not in text, (f.name, name)
    open_rows, all_rows = _view(out, OPEN_VIEW), _view(out, ALL_VIEW)
    differing = {pid for pid in open_rows if open_rows[pid]["n_edges"] != all_rows[pid]["n_edges"]}
    assert differing
    public_summary = json.loads((out / "summary.json").read_text())
    assert set(public_summary["views"]) == set(catalogue.PUBLIC_VIEWS)
    assert internal["views"]["internal_all_layers"] != public_summary["views"]["open_core"]
    assert "internal_all_layers" not in (out / "summary.md").read_text()
    for key in ("distinct_publication_ids_on_edges", "text_mining_only_ids_on_edges", "ids_unresolved"):
        assert key not in public_summary and key in internal


def test_nothing_is_written_into_the_cache_folder_given_to_read(tables, tmp_path, net):
    first, _, _ = _build(tables, tmp_path)

    def snapshot():
        return {str(p.relative_to(first / "cache")): (p.stat().st_mtime_ns, p.read_bytes())
                for p in (first / "cache").rglob("*")} | {"": (0, b"".join(sorted(
                    p.name.encode() for p in (first / "cache").iterdir())))}

    before = snapshot()
    _build(tables, tmp_path, name="out2", cache_dir=first / "cache", refetch=["100"])
    assert snapshot() == before


@pytest.mark.parametrize("missing", ["assertions.parquet", "evidence.parquet", "build_summary.json"])
def test_missing_input_fails_hard(tables, tmp_path, net, missing):
    (tables / missing).unlink()
    with pytest.raises(FileNotFoundError, match=missing):
        _build(tables, tmp_path)
    assert not (tmp_path / "out" / "papers.csv").exists()


def test_existing_outputs_are_not_overwritten(tables, tmp_path, net):
    _build(tables, tmp_path)
    with pytest.raises(FileExistsError):
        _build(tables, tmp_path)


def test_summary_records_code_release_and_fetch_date_without_paths(tables, tmp_path, net):
    out, summary, _ = _build(tables, tmp_path)
    data = json.loads((out / "summary.json").read_text())
    assert data["code_commit"] == "test" and data["tables_release"] == "26.09"
    assert data["fetch_dates"]["first"] == data["fetch_dates"]["last"] and re.fullmatch(r"\d{4}-\d\d-\d\d", data["fetch_dates"]["first"])
    assert "/" not in json.dumps({k: v for k, v in data.items() if k != "rank_rule" and k != "repository_doi_prefixes"})
    assert str(tmp_path) not in (out / "summary.md").read_text()


def test_batch_search_omission_is_retried_singly(tmp_path, monkeypatch):
    def get(url):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["query"][0]
        ids = re.findall(r"EXT_ID:(\w+)", query)
        hits = [EPMC[i] for i in ids if i in EPMC and (len(ids) == 1 or i != "200")]
        return json.dumps({"resultList": {"result": hits}}).encode()

    monkeypatch.setattr(catalogue, "http_get", get)
    monkeypatch.setattr(catalogue.time, "sleep", lambda s: None)
    records, failures = catalogue.resolve_ids(["100", "200"], catalogue.Cache(tmp_path))
    assert failures == {} and records["200"]["metadata_source"] == "europe_pmc"


def test_recorded_responses_parse(tmp_path, monkeypatch):
    rec = json.loads((FIXTURES / "kan132_recorded_responses.json").read_text())

    def get(url):
        parsed = urllib.parse.urlparse(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path.endswith("/search"):
            hits = []
            for r in rec["search"]:
                raw = {k: v for k, v in r.items() if k not in ("journal", "pub_types", "relations")}
                raw["journalInfo"] = {"journal": {"title": r["journal"]}}
                raw["pubTypeList"] = {"pubType": r["pub_types"]}
                if f"EXT_ID:{r['pmid']}" in q["query"][0]:
                    hits.append(raw)
            return json.dumps({"resultList": {"result": hits}}).encode()
        if parsed.path.endswith("annotationsByArticleIds"):
            refs = [x.split(":") for x in q["articleIds"][0].split(",")]
            raw = [{"source": r["source"], "extId": r["extId"],
                    "annotations": [{"exact": x["id"], "subType": x["type"]} for x in r["accessions"]]}
                   for r in rec["annotations"] if [r["source"], r["extId"]] in refs]
            return json.dumps(raw).encode()
        ids = q["id"][0].split(",")
        result = {i: rec["esummary"][i] for i in ids}
        return json.dumps({"result": {"uids": ids, **result}}).encode()

    monkeypatch.setattr(catalogue, "http_get", get)
    monkeypatch.setattr(catalogue.time, "sleep", lambda s: None)
    cache = catalogue.Cache(tmp_path)
    records, failures = catalogue.resolve_ids(["26703369", "29449635", "38895266"], cache)
    assert failures == {}
    assert records["26703369"]["europe_pmc_open_access"] == "yes" and records["26703369"]["open_access_licence"] == "cc by"
    assert records["29449635"]["open_access_licence"] == ""
    assert records["38895266"]["metadata_source"] == "pubmed" and records["38895266"]["pmcid"] == "PMC11185654"
    found, problems = catalogue.fetch_accessions(records, cache)
    assert found["26703369"]["data"] == ["GEO:GSE30611"] and found["29449635"]["data"] == []
    assert found["38895266"]["data"] == ["GEO:GSE264590", "GEO:GSE269086"] and problems == {}


def test_copied_cache_entries_carry_no_endpoint_url(tables, tmp_path, net):
    first, _, _ = _build(tables, tmp_path)
    for f in (first / "cache").iterdir():
        entry = json.loads(f.read_text())
        entry["shape"], entry["endpoint"] = 2, "https://example.org/europepmc/x"
        entry.pop("request")
        f.write_text(json.dumps(entry))
    second, _, _ = _build(tables, tmp_path, name="out2", cache_dir=first / "cache")
    for f in (second / "cache").iterdir():
        text = f.read_text()
        assert "endpoint" not in text and "europepmc" not in text and "request" in json.loads(text)
