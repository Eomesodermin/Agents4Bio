"""KAN-347: low-false-positive guard against bogus NCBITaxon:9606 defaults on non-human papers."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import check_paper, paper_check_v02, paper_text  # noqa: E402
from a4b.taxon_guard import human_taxon_guard_marks, human_taxon_guard_problems  # noqa: E402

VALID_ENTRY = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"


def _make_entry(
    tmp_path: Path,
    *,
    pmcid: str = "PMC9900347",
    title: str,
    taxon: str = "NCBITaxon:9606",
    host_taxon: str | None = None,
    model_system: str = "animal_in_vivo",
    cell_line: dict[str, Any] | None = None,
    models: list[dict[str, Any]] | None = None,
    model_id: str | None = None,
    quote: str,
    strain: str | None = None,
    access_status: str = "open_access_reuse",
    extra_contexts: list[dict[str, Any]] | None = None,
) -> Path:
    folder = tmp_path / "entry"
    shutil.copytree(VALID_ENTRY, folder)
    docs = {n: yaml.safe_load((folder / f"{n}.yaml").read_text(encoding="utf-8")) for n in ("paper", "experiments", "claims")}
    for doc in docs.values():
        doc["schema_version"] = "0.4"
        doc["paper_id"] = pmcid
    docs["paper"].update(
        pmcid=pmcid,
        title=title,
        access_status=access_status,
        license="CC-BY-4.0" if access_status == "open_access_reuse" else None,
    )
    ctx: dict[str, Any] = {
        "context_id": "ctx1",
        "taxon": taxon,
        "anatomy": [],
        "cell_type": [],
        "model_system": model_system,
        "sex": "not_reported",
        "age_or_stage": "not_reported",
    }
    if host_taxon is not None:
        ctx["host_taxon"] = host_taxon
    if cell_line is not None:
        ctx["cell_line"] = cell_line
    if strain is not None:
        ctx["strain_or_population"] = strain
    if model_id is not None:
        ctx["model_id"] = model_id
    docs["experiments"]["models"] = models or []
    docs["experiments"]["contexts"] = [ctx, *(extra_contexts or [])]
    docs["experiments"]["experiments"] = [
        {
            "experiment_id": "e01",
            "locator": "Figure 1",
            "assay": "UNRESOLVED:phenotyping assay",
            "design": "controlled_laboratory_experiment",
            "context_id": "ctx1",
            "reported_n": 10,
            "reported_unit": "animal" if model_system.startswith("animal") else "plant",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
    ]
    claim = dict(docs["claims"]["claims"][0])
    if host_taxon is not None:
        for side in ("subject", "object"):
            if isinstance(claim.get(side), dict) and claim[side].get("kind") in ("gene", "rna", "protein"):
                claim[side] = {**claim[side], "taxon": taxon}
    claim.update(
        claim_id=f"{pmcid}.c01",
        context_id="ctx1",
        backed_by=["e01"],
        rests_on="text",
        locator={"section": "Results", "figure_or_table": "Figure 1", "quote": quote},
    )
    if access_status != "open_access_reuse":
        claim["locator"].pop("quote", None)
        claim["locator"].update(
            sentence_sha256=paper_check_v02.sentence_sha256(quote),
            short_anchor=" ".join(quote.split()[:4]),
        )
    docs["claims"]["claims"] = [claim]
    for name, doc in docs.items():
        (folder / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return folder


# ---------------------------------------------------------------- true-positive catches


def test_refuses_gryllus_lineaticeps_cricket_defaulting_to_9606(tmp_path: Path, no_paper_text_network: None) -> None:
    quote = "Therefore, we manipulated diet starting at the outset of adulthood in female variable field crickets (Gryllus lineaticeps)."
    full_text = (
        "# When Less Is Less: Dietary Restriction During Adulthood Shortens Lifespan in Field Crickets\n\n"
        "## Abstract\nDietary restriction shapes life-history tradeoffs across animals.\n\n"
        "## Introduction\nResearchers often study intermittent feeding, which is a more practical diet intervention for humans.\n\n"
        "## Methods\n## Study Animals\nAdult female Gryllus lineaticeps were housed individually.\n\n"
        f"## Experimental Design\n{quote}\n\n"
        f"## Results\n{quote}\n\n"
        "## Discussion\nThese findings inform how animals, including humans, balance lifespan and reproduction.\n\n"
        "## Funding\nSupported by the Human Frontier Science Program.\n\n"
        "## Ethics Statement\nNo experiments were performed on humans or vertebrate animals.\n"
    )
    txt = tmp_path / "paper.txt"
    txt.write_text(full_text, encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        pmcid="PMC13834934",
        title="When Less Is Less: Dietary Restriction During Adulthood Shortens Lifespan in Field Crickets",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert out["errors"] and all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "NCBITaxon:9606" in msg
    assert "Gryllus lineaticeps" in msg
    assert "host_taxon" in msg


def test_refuses_solanum_lycopersicum_plant_defaulting_to_9606(tmp_path: Path, no_paper_text_network: None) -> None:
    quote = "Tomato (Solanum lycopersicum 'AC') and transgenic lines were cultured on MS medium supplemented with sucrose."
    full_text = (
        "# Functional Characterization of PpLCYb in Physalis pubescens\n\n"
        "## Abstract\nCarotenoids contribute to fruit coloration in Solanaceae.\n\n"
        "## Introduction\nCarotenoids play essential roles in photosynthesis, photoprotection, and human nutrition [6].\n\n"
        "## Materials and Methods\nPhysalis pubescens and tomato plants were grown in a greenhouse; plasmids were cloned in E. coli DH5alpha.\n\n"
        f"## Results\n{quote}\n\n"
        "## Discussion\nPpLCYb promotes beta-carotene accumulation in Physalis pubescens.\n\n"
        "## Abbreviations\nGWAS\tgenome-wide association studies\n"
    )
    txt = tmp_path / "paper.txt"
    txt.write_text(full_text, encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        pmcid="PMC13861448",
        title="Functional Characterization of PpLCYb Reveals Its Role in Fruit Coloration in Physalis pubescens",
        taxon="NCBITaxon:9606",
        model_system="plant_whole_organism",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert out["errors"] and all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "NCBITaxon:9606" in msg
    assert "plant_whole_organism" in msg
    assert "correct `model_system` if mislabelled" in msg


def test_refuses_category2_mixed_goat_and_hek293t_paper(tmp_path: Path, no_paper_text_network: None) -> None:
    quote = "Liaoning cashmere goat secondary hair follicle stem cells showed elevated circHECA expression."
    full_text = (
        "# m6A-circHECA facilitates differentiation of hair follicle stem cells in cashmere goats\n\n"
        "## Materials and Methods\nSecondary hair follicle stem cells were isolated from Liaoning cashmere goats. "
        "Dual-luciferase assays were performed in HEK293T cells.\n\n"
        f"## Results\n{quote}\n"
    )
    txt = tmp_path / "paper.txt"
    txt.write_text(full_text, encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        pmcid="PMC13441224",
        title="circHECA facilitates hair follicle stem cell differentiation in cashmere goats",
        taxon="NCBITaxon:9606",
        model_system="animal_primary_ex_vivo",
        strain="Liaoning cashmere goat",
        quote=quote,
        extra_contexts=[
            {
                "context_id": "ctx3",
                "taxon": "NCBITaxon:9606",
                "anatomy": [],
                "cell_type": [],
                "cell_line": {"kind": "cell_line", "label": "HEK293T", "id": "CVCL_0063"},
                "model_system": "human_cell_line",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert out["errors"] and all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "animal_primary_ex_vivo" in msg
    assert "correct `model_system` if mislabelled" in msg


def test_refuses_category2_animal_in_vivo_context_by_context_metadata(tmp_path: Path, no_paper_text_network: None) -> None:
    quote = "Skin follicles from Liaoning cashmere goats were sampled across anagen and telogen."
    full_text = (
        "# circHECA in cashmere goats\n\n"
        "## Materials and Methods\nSkin tissue was collected from Liaoning cashmere goats; HEK293T cells were used for luciferase assays.\n\n"
        f"## Results\n{quote}\n"
    )
    txt = tmp_path / "paper.txt"
    txt.write_text(full_text, encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        pmcid="PMC13441225",
        title="circHECA in cashmere goats",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        strain="Liaoning cashmere goat",
        quote=quote,
        extra_contexts=[
            {
                "context_id": "ctx3",
                "taxon": "NCBITaxon:9606",
                "anatomy": [],
                "cell_type": [],
                "cell_line": {"kind": "cell_line", "label": "HEK293T", "id": "CVCL_0063"},
                "model_system": "human_cell_line",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert out["errors"] and all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "ctx1" in msg
    assert "Capra hircus" in msg
    assert "host_taxon" in msg


@pytest.mark.parametrize(
    ("title", "model_system", "quote", "body"),
    [
        (
            "Transcriptional regulation of monolignol O-methylation in Cleome hassleriana",
            "plant_whole_organism",
            "ChbHLH proteins share the conserved ([D/E]Lx2[R/K]x3Lx6Lx3R) motif in Cleome hassleriana.",
            "## Results\nChbHLH proteins share the conserved ([D/E]Lx2[R/K]x3Lx6Lx3R) motif in Cleome hassleriana.",
        ),
        (
            "Methionine metabolism in Bacillus subtilis",
            "microbial_culture",
            "Bacillus subtilis accumulated methyl donor S-adenosylmethionine after knockout.",
            "## Results\nBacillus subtilis accumulated methyl donor S-adenosylmethionine after knockout.",
        ),
        (
            "Magnetic Fields Disperse Escherichia coli from Biofilm",
            "microbial_culture",
            "Escherichia coli clinical isolates were grown in LB medium to evaluate biofilm dispersion.",
            "## Results\nEscherichia coli clinical isolates were grown in LB medium to evaluate biofilm dispersion.",
        ),
        (
            "NEK kinase TcRDK2 controls differentiation in Trypanosoma cruzi",
            "microbial_culture",
            "Trypanosoma cruzi epimastigotes were maintained using hFF feeder monolayers.",
            "## Results\nTrypanosoma cruzi epimastigotes were maintained using hFF feeder monolayers.",
        ),
        (
            "Quaternized compound ameliorates hypoxic pulmonary hypertension in mice",
            "animal_in_vivo",
            "PFKFB3 inhibition reduced glycolysis in mouse peritoneal macrophages.",
            "## Introduction\nHypoxic pulmonary hypertension causes premature death in affected patients.\n\n"
            "## Materials and Methods\nC57BL/6 mice were exposed to chronic hypoxia.\n\n"
            "## Results\nPFKFB3 inhibition reduced glycolysis in mouse peritoneal macrophages. hK2: hexokinase 2.\n",
        ),
        (
            "VDR-Wnt signaling axis in Mus musculus cementoblasts",
            "animal_in_vivo",
            "Mus musculus OCCM-30 cells exhibited reduced mineralization.",
            "## Introduction\nCementum loss affects millions of patients worldwide.\n\n"
            "## Results\nMus musculus OCCM-30 cells exhibited reduced mineralization.\n",
        ),
        (
            "Wnt gradient dynamics in Xenopus laevis embryos",
            "animal_in_vivo",
            "Xenopus laevis blastula patterning revealed BMP/Wnt coupling.",
            "## Results\nXenopus laevis blastula patterning revealed BMP/Wnt coupling.\n",
        ),
    ],
)
def test_refuses_false_friend_tokens_and_unlisted_nonhuman_species(
    tmp_path: Path,
    no_paper_text_network: None,
    title: str,
    model_system: str,
    quote: str,
    body: str,
) -> None:
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title=title,
        taxon="NCBITaxon:9606",
        model_system=model_system,
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert out["errors"] and all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "NCBITaxon:9606" in msg


def test_refuses_mouse_context_pointing_to_9606_model(tmp_path: Path, no_paper_text_network: None) -> None:
    quote = "C57BL/6 mice underwent partial hepatectomy and liver mass was measured."
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# C57BL/6 mouse liver regeneration\n\n## Results\n{quote}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="C57BL/6 mouse liver regeneration",
        taxon="NCBITaxon:10090",
        model_system="animal_in_vivo",
        model_id="m1",
        models=[
            {
                "model_id": "m1",
                "taxon": "NCBITaxon:9606",
                "perturbations": [],
                "delivery": {"mode": "not_stated"},
                "models_disease": [],
            }
        ],
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "ctx1" in msg
    assert "m1" in msg
    assert "NCBITaxon:9606" in msg


@pytest.mark.parametrize(
    ("species_name", "model_system", "title", "quote"),
    [
        (
            "Drosophila melanogaster",
            "animal_in_vivo",
            "BmS6K Regulates Growth in Drosophila melanogaster",
            "Drosophila melanogaster third-instar larvae were dissected for wing disc imaging.",
        ),
        (
            "Caenorhabditis elegans",
            "animal_in_vivo",
            "DAF-16 modulates lifespan in Caenorhabditis elegans",
            "Synchronized Caenorhabditis elegans L4 worms were scored for survival.",
        ),
        (
            "Arabidopsis thaliana",
            "plant_whole_organism",
            "Transcriptional regulation in Arabidopsis thaliana seedlings",
            "Arabidopsis thaliana Col-0 seedlings were grown under long-day conditions.",
        ),
        (
            "Escherichia coli",
            "microbial_culture",
            "Magnetic Fields Disperse Escherichia coli from Biofilm",
            "Escherichia coli BW25113 biofilm biomass decreased after magnetic treatment.",
        ),
        (
            "Saccharomyces cerevisiae",
            "microbial_culture",
            "Histone acetylation in Saccharomyces cerevisiae",
            "Saccharomyces cerevisiae BY4741 cultures were grown in YPD medium to mid-log phase.",
        ),
        (
            "Mus musculus",
            "animal_in_vivo",
            "VDR-Wnt signaling axis in Mus musculus cementoblasts",
            "Differential expression analysis of Mus musculus OCCM-30 RNA-seq data revealed Wnt enrichment.",
        ),
    ],
)
def test_refuses_nonhuman_model_organisms_with_9606_and_no_human_evidence(
    tmp_path: Path,
    no_paper_text_network: None,
    species_name: str,
    model_system: str,
    title: str,
    quote: str,
) -> None:
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# {title}\n\n## Results\n{quote}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title=title,
        taxon="NCBITaxon:9606",
        model_system=model_system,
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "NCBITaxon:9606" in msg
    assert species_name in msg


def test_refuses_when_fetched_text_is_mocked_and_cli_check_paper_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_paper_text_network: None
) -> None:
    quote = "Seeds of Physalis pubescens L. were germinated and grown in a greenhouse."
    paper_body = f"# Beta-Carotene Accumulation in Physalis pubescens\n\n## Results\n{quote}\n"
    entry = _make_entry(
        tmp_path,
        pmcid="PMC9900999",
        title="Beta-Carotene Accumulation in Physalis pubescens",
        taxon="NCBITaxon:9606",
        model_system="plant_whole_organism",
        quote=quote,
    )
    rec = paper_text.ArticleRecord(paper_body, "fetched", {"pmcid": "PMC9900999"}, "europepmc", [], None)
    monkeypatch.setattr(paper_check_v02, "fetch_open_access_record", lambda pmcid, cache_dir: rec)
    assert check_paper.main([str(entry), "--json"]) == 1


# ---------------------------------------------------------------- zero-false-positive guarantees


@pytest.mark.parametrize(
    ("title", "quote", "model_system", "host_taxon", "cell_line"),
    [
        (
            "Biomarkers in Alzheimer disease patients",
            "Serum NFL was elevated in Alzheimer disease patients compared with healthy control donors in our cohort.",
            "human_in_vivo",
            None,
            None,
        ),
        (
            "Comparative transcriptomics in Mus musculus and Homo sapiens",
            "Both Mus musculus cortex and human postmortem brain samples showed conserved splicing.",
            "human_in_vivo",
            None,
            None,
        ),
        (
            "Exercise Modulates miR-276a in Drosophila Heart",
            "Dual-luciferase assays in HEK293T cells showed reduced reporter activity.",
            "human_cell_line",
            None,
            {"kind": "cell_line", "label": "HEK293T", "id": "CVCL_0063"},
        ),
        (
            "Metabolic reprogramming in hiPSC-derived NK cells in U87 xenografts",
            "U87 glioma cells were implanted into mice and treated with human NK cells.",
            "animal_in_vivo",
            "NCBITaxon:10090",
            {"kind": "cell_line", "label": "U87MG", "id": "CVCL_0022"},
        ),
        (
            "CD112 Lactylation Drives Immune Evasion in Mouse Xenografts",
            "MDA-MB-231 tumors in NCG mice showed reduced NK cell infiltration.",
            "animal_in_vivo",
            None,
            None,
        ),
        (
            "PAX3 deficiency in a mouse model of Waardenburg syndrome",
            "Knockdown in PIG1 melanocytes increased NLRP3 activation alongside mouse cochlear findings.",
            "human_cell_line",
            None,
            {"kind": "cell_line", "label": "PIG1", "id": "CVCL_S410"},
        ),
        (
            "Immune profiling in Jurkat T cells and murine spleen",
            "Jurkat cells stimulated with anti-CD3 increased IL-2 secretion while mouse splenocytes served as controls.",
            "human_cell_line",
            None,
            {"kind": "cell_line", "label": "Jurkat", "id": "CVCL_0065"},
        ),
        (
            "VHL restoration suppresses migration in 786-O-Luc renal carcinoma cells",
            "786-O-Luc cells were cultured in 10% fetal bovine serum and probed with HRP goat anti\u2010mouse IgG after E. coli DH5alpha plasmid prep.",
            "human_cell_line",
            None,
            {"kind": "cell_line", "label": "786-O-Luc"},
        ),
        (
            "Transcriptomic profiling of NCI-H460 spheroids",
            "NCI-H460 cells grown in 10% fetal bovine serum were validated using mouse monoclonal antibodies.",
            "in_silico",
            None,
            None,
        ),
        (
            "786-O xenograft growth requires HIF2A activity in nude mice",
            "786-O tumor volume was measured after treatment.",
            "animal_in_vivo",
            None,
            None,
        ),
        (
            "Cytokine secretion in primary lymphocytes treated with rapamycin",
            "Peripheral lymphocytes were cultured with 10% fetal bovine serum and goat anti-mouse beads.",
            "human_primary_ex_vivo",
            None,
            None,
        ),
        (
            "Cathepsin B expression in atherosclerotic plaques and mouse carotid injury",
            "CTSB expression was elevated in advanced human atherosclerotic plaques compared to early lesions.",
            "human_in_vivo",
            None,
            None,
        ),
    ],
)
def test_zero_false_positives_on_human_clinical_cell_line_reagent_and_xenograft_papers(
    tmp_path: Path,
    no_paper_text_network: None,
    title: str,
    quote: str,
    model_system: str,
    host_taxon: str | None,
    cell_line: dict[str, Any] | None,
) -> None:
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# {title}\n\n## Results\n{quote}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title=title,
        taxon="NCBITaxon:9606",
        host_taxon=host_taxon,
        model_system=model_system,
        cell_line=cell_line,
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_allows_human_construct_with_host_taxon_on_animal_cell_line(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Mouse 3T3-L1 adipocytes were transduced with human IRF1 adenovirus."
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# IRF1 signaling in 3T3-L1 adipocytes\n\n## Results\n{quote}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="IRF1 signaling in 3T3-L1 adipocytes",
        taxon="NCBITaxon:9606",
        host_taxon="NCBITaxon:10090",
        model_system="animal_cell_line",
        cell_line={"kind": "cell_line", "label": "3T3-L1", "id": "CVCL_0123"},
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_allows_cvcl_human_cell_line_not_in_hardcoded_regex(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "KMS-11 cells were injected subcutaneously into BALB/c mice."
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# KMS-11 tumor growth in BALB/c mice\n\n## Results\n{quote}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="KMS-11 tumor growth in BALB/c mice",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        cell_line={"kind": "cell_line", "label": "KMS-11", "id": "CVCL_2989"},
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_allows_microbial_culture_with_host_taxon_9606(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Plasmodium falciparum asexual stages were assayed in vitro."
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# Plasmodium falciparum dynamics\n\n## Results\n{quote}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="Plasmodium falciparum dynamics",
        taxon="NCBITaxon:5833",
        host_taxon="NCBITaxon:9606",
        model_system="microbial_culture",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_allows_human_transgene_in_drosophila_context(tmp_path: Path, no_paper_text_network: None) -> None:
    quote = "Drosophila melanogaster expressing transgenic alpha-synuclein showed locomotor decline."
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# Drosophila Larval Model\n\n## Results\n{quote}\n", encoding="utf-8")
    models = [
        {
            "model_id": "m_snca",
            "taxon": "NCBITaxon:7227",
            "perturbations": [
                {
                    "action": "overexpression",
                    "entity": {"kind": "gene", "label": "SNCA", "id": "ENSG00000145335", "taxon": "NCBITaxon:9606"},
                }
            ],
            "delivery": {"mode": "germline"},
            "models_disease": [],
        }
    ]
    entry = _make_entry(
        tmp_path,
        title="Drosophila Larval Model of Synucleopathy",
        taxon="NCBITaxon:7227",
        model_system="animal_in_vivo",
        models=models,
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_skips_offline_without_text_even_with_nonhuman_title(tmp_path: Path, no_paper_text_network: None) -> None:
    quote = "Drosophila melanogaster larvae were scored in the dark."
    entry = _make_entry(
        tmp_path,
        title="Locomotion in Drosophila melanogaster",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, fetch=False)
    assert out["result"] == "not checked"
    assert out["errors"] == []


def test_passes_minimal_synthetic_fixture_without_nonhuman_species(tmp_path: Path, no_paper_text_network: None) -> None:
    quote = "FAKE_GENE_1 levels increased after treatment in fixture samples."
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# Fixture Study\n\n## Results\n{quote}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="Fixture Study",
        taxon="NCBITaxon:9606",
        model_system="human_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_guard_skips_none_and_empty_text_directly() -> None:
    entry = {
        "paper": {"title": "Solanum lycopersicum growth"},
        "experiments": {"models": [], "contexts": [{"context_id": "ctx1", "taxon": "NCBITaxon:9606", "model_system": "plant_whole_organism"}]},
    }
    assert human_taxon_guard_problems(entry, None) == []
    assert human_taxon_guard_problems(entry, "   \n") == []
    assert human_taxon_guard_marks(entry, None) == []
    assert human_taxon_guard_marks(entry, "   \n") == []


# ---------------------------------------------------------------- R3: B1 marks, mutant coverage, and polish


@pytest.mark.parametrize(
    ("title", "model_system", "quote", "body"),
    [
        (
            "Structural basis of XYZ kinase inhibition",
            "cell_free",
            "The inhibitor bound the ATP pocket of XYZ.",
            "## Materials and methods\nFull-length XYZ was cloned into pET28a and expressed in E. coli, then purified. "
            "Blots used a mouse monoclonal anti-His tag (Sigma).\n\n"
            "## Results\nThe inhibitor bound the ATP pocket of XYZ.\n",
        ),
        (
            "Genome-wide association study of resting heart rate",
            "in_silico",
            "Twelve loci were associated with resting heart rate.",
            "## Methods\nSummary statistics for 450,000 individuals of European ancestry were meta-analysed. "
            "Knockout phenotypes of orthologous mouse genes were obtained from MGI.\n\n"
            "## Results\nTwelve loci were associated with resting heart rate.\n",
        ),
        (
            "Cortical organoids model microcephaly",
            "human_organoid_or_stem",
            "Organoids were smaller after knockdown.",
            "## Methods\nHuman induced pluripotent stem cells were maintained on mouse embryonic fibroblast feeders "
            "and differentiated into cortical organoids.\n\n"
            "## Results\nOrganoids were smaller after knockdown.\n",
        ),
        (
            "XYZ controls angiogenic sprouting",
            "human_primary_ex_vivo",
            "XYZ knockdown reduced sprouting of HUVECs.",
            "## Methods\nHUVECs (Lonza) were cultured in EGM-2. Mouse monoclonal anti-CD31 was used.\n\n"
            "## Results\nXYZ knockdown reduced sprouting of HUVECs.\n",
        ),
        (
            "XYZ controls ciliogenesis",
            "human_cell_line",
            "XYZ depletion reduced cilia in RPE1 cells.",
            "## Methods\nRPE1 cells were grown in DMEM/F12. A mouse anti-acetylated tubulin antibody was used.\n\n"
            "## Results\nXYZ depletion reduced cilia in RPE1 cells.\n",
        ),
    ],
)
def test_b1_soft_contexts_pass_with_non_blocking_mark(
    tmp_path: Path,
    no_paper_text_network: None,
    title: str,
    model_system: str,
    quote: str,
    body: str,
) -> None:
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# {title}\n\n{body}", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title=title,
        taxon="NCBITaxon:9606",
        model_system=model_system,
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]
    marks = [m for m in out["marks"] if m["mark"] == "unverified_human_taxon"]
    assert len(marks) == 1
    assert "NCBITaxon:9606" in marks[0]["sentence"]


def test_b1_human_in_vivo_refused_while_in_silico_alone_passes(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Network pharmacology predicted target binding in mouse liver pathways."
    txt = tmp_path / "paper.txt"
    txt.write_text(
        "# Network pharmacology of compound X in liver fibrosis\n\n"
        "## Methods\nTargets were queried in SwissTargetPrediction; mouse C57BL/6 validation was performed.\n\n"
        f"## Results\n{quote}\n",
        encoding="utf-8",
    )
    entry_both = _make_entry(
        tmp_path / "both",
        pmcid="PMC13604512",
        title="Network pharmacology of compound X in liver fibrosis",
        taxon="NCBITaxon:9606",
        model_system="in_silico",
        quote=quote,
        extra_contexts=[
            {
                "context_id": "ctx_human_ali",
                "taxon": "NCBITaxon:9606",
                "anatomy": [],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
    )
    out_both = paper_check_v02.check_entry(entry_both, txt, fetch=False)
    assert out_both["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out_both["errors"]), out_both["errors"]
    msg = " ".join(e["message"] for e in out_both["errors"])
    assert "ctx_human_ali" in msg
    assert "ctx1" not in msg

    entry_insilico = _make_entry(
        tmp_path / "insilico",
        pmcid="PMC13604512",
        title="Network pharmacology of compound X in liver fibrosis",
        taxon="NCBITaxon:9606",
        model_system="in_silico",
        quote=quote,
    )
    out_insilico = paper_check_v02.check_entry(entry_insilico, txt, fetch=False)
    assert out_insilico["result"] == "passed", out_insilico["errors"]
    assert any(m["mark"] == "unverified_human_taxon" for m in out_insilico["marks"])


def test_step2_still_refuses_in_silico_with_nonhuman_strain_metadata(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "RNA-seq profiling revealed altered hepatic lipid pathways."
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# Hepatic transcriptomics\n\n## Results\n{quote}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="Hepatic transcriptomics",
        taxon="NCBITaxon:9606",
        model_system="in_silico",
        strain="C57BL/6",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "ctx1" in msg
    assert "Mus musculus" in msg
    assert "host_taxon" in msg


def test_m04_model_taxon_9606_triggers_step1_even_with_human_evidence_in_paper(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Primary hepatocytes isolated from liver tissue showed elevated lipid droplets."
    txt = tmp_path / "paper.txt"
    txt.write_text(
        "# Hepatocyte lipid accumulation\n\n"
        "## Methods\nHEK293T cells were used for luciferase validation.\n\n"
        f"## Results\n{quote}\n",
        encoding="utf-8",
    )
    entry = _make_entry(
        tmp_path,
        title="Hepatocyte lipid accumulation",
        taxon="NCBITaxon:10090",
        model_system="animal_primary_ex_vivo",
        model_id="m1",
        models=[
            {
                "model_id": "m1",
                "taxon": "NCBITaxon:9606",
                "perturbations": [],
                "delivery": {"mode": "not_stated"},
                "models_disease": [],
            }
        ],
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "ctx1" in msg
    assert "animal_primary_ex_vivo" in msg
    assert "correct `model_system` if mislabelled" in msg


def test_m05_hosted_only_9606_model_is_exempt_even_without_human_tokens(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Implanted cells formed tumors in C57BL/6 mice."
    txt = tmp_path / "paper.txt"
    txt.write_text(
        "# Graft growth in C57BL/6 mice\n\n"
        "## Methods\nC57BL/6 mice received subcutaneous implants.\n\n"
        f"## Results\n{quote}\n",
        encoding="utf-8",
    )
    entry = _make_entry(
        tmp_path,
        title="Graft growth in C57BL/6 mice",
        taxon="NCBITaxon:9606",
        host_taxon="NCBITaxon:10090",
        model_system="animal_in_vivo",
        model_id="m_graft",
        models=[
            {
                "model_id": "m_graft",
                "taxon": "NCBITaxon:9606",
                "perturbations": [],
                "delivery": {"mode": "not_stated"},
                "models_disease": [],
            }
        ],
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_m06_human_model_system_skipped_in_step2_when_strain_mentions_mouse_feeders(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Organoids derived from human patients showed restored polarity."
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# Organoid study\n\n## Results\n{quote}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="Organoid study",
        taxon="NCBITaxon:9606",
        model_system="human_organoid_or_stem",
        strain="maintained on C57BL/6 mouse feeders",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_m08_xenograft_host_nude_bypasses_step2(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Tumor volume in BALB/c nude hosts was measured weekly."
    txt = tmp_path / "paper.txt"
    txt.write_text(
        "# Tumor growth in BALB/c nude hosts\n\n"
        "## Methods\nHEK293T cells were implanted into BALB/c nude hosts.\n\n"
        f"## Results\n{quote}\n",
        encoding="utf-8",
    )
    entry = _make_entry(
        tmp_path,
        title="Tumor growth in BALB/c nude hosts",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        strain="BALB/c nude",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_m09_animal_in_vivo_quote_triggers_step2_despite_paper_human_evidence(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "C57BL/6 mice showed elevated serum cytokines."
    txt = tmp_path / "paper.txt"
    txt.write_text(
        "# Cytokine signaling in mouse and HEK293T\n\n"
        "## Methods\nHuman HEK293T cells were used for reporter assays.\n\n"
        f"## Results\n{quote}\n",
        encoding="utf-8",
    )
    entry = _make_entry(
        tmp_path,
        title="Cytokine signaling in mouse and HEK293T",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "ctx1" in msg
    assert "Mus musculus" in msg


def test_m12_human_in_vivo_reagents_stripped_passes(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Peripheral lymphocytes were treated with rapamycin."
    txt = tmp_path / "paper.txt"
    txt.write_text(
        "# Lymphocyte activation signaling\n\n"
        "## Methods\nCells were cultured in 10% fetal bovine serum and probed with goat anti-mouse IgG "
        "after E. coli DH5alpha plasmid prep.\n\n"
        f"## Results\n{quote}\n",
        encoding="utf-8",
    )
    entry = _make_entry(
        tmp_path,
        title="Lymphocyte activation signaling",
        taxon="NCBITaxon:9606",
        model_system="human_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_m13_m14_m15_m20_section_scoping_and_disclaimers_in_full_paper(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Fasting reduced hepatic triglycerides."
    # Exercises: Intro human patients (m14/m15), Methods disclaimer (m13),
    # Ethics Statement subsection inside Methods with informed consent (m20),
    # and Discussion human patients (m14/m15).
    full_text = (
        "# Metabolic adaptation to fasting\n\n"
        "## Abstract\nFasting alters lipid turnover.\n\n"
        "## Introduction\nThese pathways are studied in human patients with fatty liver disease.\n\n"
        "## Methods\nAll assays used non-human samples from Mus musculus.\n\n"
        "### Ethics Statement\nWritten informed consent was obtained from all human participants.\n\n"
        f"## Results\n{quote}\n\n"
        "## Discussion\nOur findings may inform clinical trials in human patients.\n"
    )
    txt = tmp_path / "paper.txt"
    txt.write_text(full_text, encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="Metabolic adaptation to fasting",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "Mus musculus" in msg


def test_m13_disclaimer_alone_in_methods_refused(tmp_path: Path, no_paper_text_network: None) -> None:
    quote = "Fasting reduced hepatic triglycerides."
    full_text = (
        "# Metabolic adaptation to fasting\n\n"
        "## Methods\nProtocols were approved as not involving human subjects; Mus musculus liver was harvested.\n\n"
        f"## Results\n{quote}\n"
    )
    txt = tmp_path / "paper.txt"
    txt.write_text(full_text, encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="Metabolic adaptation to fasting",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    assert "Mus musculus" in " ".join(e["message"] for e in out["errors"])


def test_m14_m15_excluded_intro_alone_cannot_rescue(tmp_path: Path, no_paper_text_network: None) -> None:
    quote = "Mus musculus liver mass declined after fasting."
    full_text = (
        "# Metabolic adaptation to fasting\n\n"
        "## Introduction\nThese pathways are studied in human patients with fatty liver disease.\n\n"
        f"## Results\n{quote}\n"
    )
    txt = tmp_path / "paper.txt"
    txt.write_text(full_text, encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="Metabolic adaptation to fasting",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    assert "Mus musculus" in " ".join(e["message"] for e in out["errors"])


def test_m20_excluded_sub_inside_methods_alone_cannot_rescue(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Mus musculus liver mass declined after fasting."
    full_text = (
        "# Metabolic adaptation to fasting\n\n"
        "## Methods\nAnimals were fasted overnight.\n\n"
        "### Ethics Statement\nWritten informed consent was obtained from all human participants.\n\n"
        f"## Results\n{quote}\n"
    )
    txt = tmp_path / "paper.txt"
    txt.write_text(full_text, encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="Metabolic adaptation to fasting",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    assert "Mus musculus" in " ".join(e["message"] for e in out["errors"])


def test_m16_and_item5_methods_headings_recognised_after_intro(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote_1 = "Neural firing increased after stimulation."
    txt_1 = tmp_path / "paper1.txt"
    txt_1.write_text(
        "# Neural circuit study\n\n"
        "## Introduction\nBackground on neural circuits.\n\n"
        "## Materials & Methods\nMus musculus animals were housed individually.\n\n"
        f"## Results\n{quote_1}\n",
        encoding="utf-8",
    )
    entry_1 = _make_entry(
        tmp_path / "e1",
        title="Neural circuit study",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        quote=quote_1,
    )
    out_1 = paper_check_v02.check_entry(entry_1, txt_1, fetch=False)
    assert out_1["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out_1["errors"]), out_1["errors"]
    assert "Mus musculus" in " ".join(e["message"] for e in out_1["errors"])

    quote_2 = "Control mouse serum showed baseline signal."
    txt_2 = tmp_path / "paper2.txt"
    txt_2.write_text(
        "# Biomarker study\n\n"
        "## Introduction\nBackground on biomarkers.\n\n"
        "## Research design and methods\nHuman patients were enrolled at two clinics.\n\n"
        f"## Results\n{quote_2}\n",
        encoding="utf-8",
    )
    entry_2 = _make_entry(
        tmp_path / "e2",
        title="Biomarker study",
        taxon="NCBITaxon:9606",
        model_system="human_in_vivo",
        quote=quote_2,
    )
    out_2 = paper_check_v02.check_entry(entry_2, txt_2, fetch=False)
    assert out_2["result"] == "passed", out_2["errors"]


def test_m18_claim_quote_from_abstract_provides_human_evidence(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Serum NFL was elevated in human patients."
    txt = tmp_path / "paper.txt"
    txt.write_text(
        "# Biomarker study\n\n"
        f"## Abstract\n{quote}\n\n"
        "## Results\nControl mouse cortex showed baseline splicing.\n",
        encoding="utf-8",
    )
    entry = _make_entry(
        tmp_path,
        title="Biomarker study",
        taxon="NCBITaxon:9606",
        model_system="human_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_m19_entry_title_provides_human_evidence(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Control mouse cortex showed baseline splicing."
    txt = tmp_path / "paper.txt"
    txt.write_text(
        "# Biomarker study\n\n"
        f"## Results\n{quote}\n",
        encoding="utf-8",
    )
    entry = _make_entry(
        tmp_path,
        title="Biomarkers in human patients",
        taxon="NCBITaxon:9606",
        model_system="human_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "passed", out["errors"]


def test_m22_mouse_common_name_alone_is_refused(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Adult male mice showed reduced hepatic triglycerides after fasting."
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# Fasting metabolism\n\n## Results\n{quote}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="Fasting metabolism",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    assert "Mus musculus" in " ".join(e["message"] for e in out["errors"])


def test_item1_cvcl_label_not_self_satisfying_when_absent_from_paper_text(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Murine cells from C57BL/6 mice showed elevated cytokine secretion."
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# Mouse macrophage signaling\n\n## Results\n{quote}\n", encoding="utf-8")
    entry_in_vivo = _make_entry(
        tmp_path / "invivo",
        title="Mouse macrophage signaling",
        taxon="NCBITaxon:9606",
        model_system="animal_in_vivo",
        cell_line={"kind": "cell_line", "label": "KMS-11", "id": "CVCL_2989"},
        quote=quote,
    )
    out_in_vivo = paper_check_v02.check_entry(entry_in_vivo, txt, fetch=False)
    assert out_in_vivo["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out_in_vivo["errors"]), out_in_vivo["errors"]
    assert "Mus musculus" in " ".join(e["message"] for e in out_in_vivo["errors"])

    entry_cell_line = _make_entry(
        tmp_path / "cellline",
        title="Mouse macrophage signaling",
        taxon="NCBITaxon:9606",
        model_system="human_cell_line",
        cell_line={"kind": "cell_line", "label": "KMS-11", "id": "CVCL_2989"},
        quote=quote,
    )
    out_cell_line = paper_check_v02.check_entry(entry_cell_line, txt, fetch=False)
    assert out_cell_line["result"] == "passed", out_cell_line["errors"]
    assert any(m["mark"] == "unverified_human_taxon" for m in out_cell_line["marks"])

    raw_entry = {
        "paper": {"title": "Mouse macrophage signaling"},
        "experiments": {
            "models": [],
            "contexts": [
                {
                    "context_id": "ctx1",
                    "taxon": "NCBITaxon:9606",
                    "model_system": "human_cell_line",
                    "cell_line": {"kind": "cell_line", "label": "RAW264.7", "id": "CVCL_0493"},
                }
            ],
        },
    }
    assert human_taxon_guard_problems(raw_entry, f"# Mouse macrophage signaling\n\n## Results\n{quote}\n") == []
    assert any(
        m["mark"] == "unverified_human_taxon"
        for m in human_taxon_guard_marks(raw_entry, f"# Mouse macrophage signaling\n\n## Results\n{quote}\n")
    )


def test_item4_refuses_host_taxon_equal_to_9606_primary_taxon(
    tmp_path: Path, no_paper_text_network: None
) -> None:
    quote = "Tomato (Solanum lycopersicum) seedlings were grown in a greenhouse."
    txt = tmp_path / "paper.txt"
    txt.write_text(f"# Tomato growth\n\n## Results\n{quote}\n", encoding="utf-8")
    entry = _make_entry(
        tmp_path,
        title="Tomato growth",
        taxon="NCBITaxon:9606",
        host_taxon="NCBITaxon:9606",
        model_system="plant_whole_organism",
        quote=quote,
    )
    out = paper_check_v02.check_entry(entry, txt, fetch=False)
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"]), out["errors"]
    msg = " ".join(e["message"] for e in out["errors"])
    assert "host_taxon" in msg
    assert "NCBITaxon:9606" in msg
