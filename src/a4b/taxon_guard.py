"""Low-false-positive guard against bogus NCBITaxon:9606 (human) defaults on non-human papers (KAN-347)."""

from __future__ import annotations

import re
from typing import Any

HUMAN_TAXON = "NCBITaxon:9606"

HUMAN_MODEL_SYSTEMS = frozenset({
    "human_in_vivo",
    "human_primary_ex_vivo",
    "human_organoid_or_stem",
    "human_cell_line",
})

STRICT_NONHUMAN_MODEL_SYSTEMS = frozenset({
    "plant_whole_organism",
    "plant_cell_or_tissue_culture",
    "microbial_culture",
    "animal_primary_ex_vivo",
    "animal_cell_line",
})

NONHUMAN_CONTEXT_MODEL_SYSTEMS = STRICT_NONHUMAN_MODEL_SYSTEMS | frozenset({"animal_in_vivo"})
_STEP3_REFUSE_MODEL_SYSTEMS = frozenset({"animal_in_vivo", "human_in_vivo"})

_DASH_CHARS = r"\-\u2010-\u2015\u2212"
_DASH = rf"[{_DASH_CHARS}]"
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*$")
_LEADING_SECTION_NUM_RE = re.compile(r"^(?:\d+(?:\.\d+)*\.?|[IVXLC]+\.)\s+")

_METHODS_HEADING_RE = re.compile(
    r"(?i)^(?:"
    r"(?:materials?\s+(?:and|&)\s+|patients?\s+(?:and|&)\s+|subjects?\s+(?:and|&)\s+|"
    r"research\s+design\s+(?:and|&)\s+)?methods?(?:\s+(?:and|&)\s+materials?)?|"
    r"methodology|experimental\s+(?:procedures?|design|methods?|section)|"
    r"star\s*[★*]?\s*methods?|online\s+methods?|clinical\s+methods?"
    r")$"
)

_INCLUDED_TOP_HEADING_RE = re.compile(
    r"(?i)^(?:"
    r"main(?:\s+text)?|results?(?:\s+(?:and|&)\s+discussion)?|findings?"
    r")$"
)

_EXCLUDED_TOP_HEADING_RE = re.compile(
    r"(?i)^(?:"
    r"abstract|simple\s+summary|summary|introduction|background|"
    r"discussion(?:\s+(?:and|&)\s+conclusions?)?|"
    r"conclusions?(?:\s+(?:and|&)\s+(?:future\s+directions?|outlook|perspectives?))?|"
    r"concluding\s+remarks?|limitations?|"
    r"acknowledg(?:e)?ments?|funding|author'?s?\s+contributions?|"
    r"competing\s+interests?|conflicts?\s+of\s+interest|"
    r"supporting(?:\s+(?:information|materials?|data|files?))?|"
    r"supplementary(?:\s+(?:information|materials?|data|files?))?|"
    r"extended\s+data|abbreviations?|references?|bibliography|"
    r"literature\s+cited|works\s+cited|"
    r"generative\s+ai(?:\s+statement)?|publisher.?s?\s+note"
    r")$"
)

_EXCLUDED_SUB_HEADING_RE = re.compile(
    r"(?i)^(?:"
    r"ethics(?:\s+statement)?|institutional\s+review\s+board(?:\s+statement)?|"
    r"informed\s+consent(?:\s+statement)?|"
    r"data\s+availability(?:\s+statement)?|code\s+availability(?:\s+statement)?|"
    r"data\s+reporting|reporting\s+summary"
    r")$"
)

_NONHUMAN_DISCLAIMERS_AND_BOILERPLATE_RE = re.compile(
    rf"(?i)(?:"
    rf"\bno\s+(?:experiments?|studies|research|testing|work|procedures?)\s+"
    rf"(?:were\s+)?(?:performed|conducted|carried\s+out|done)\s+(?:on|in|with)\s+humans?\b|"
    rf"\bnot\s+involving\s+humans?(?:\s+subjects?)?\b|"
    rf"\bnon{_DASH}?\s*humans?\b|"
    rf"\bhuman\s+frontier\s+science\s+program\b|"
    rf"(?:acknowledg(?:e)?ments?|funding)\s*:[^\n]*"
    rf")"
)

_REAGENT_AND_VECTOR_RE = re.compile(
    rf"(?i)(?:"
    rf"(?:heat{_DASH}?\s*inactivated\s+)?(?:fetal|foetal)\s+(?:bovine|calf)\s+serum(?:\s*\((?:fbs|fcs)\))?|"
    rf"bovine\s+serum\s+albumin(?:\s*\(bsa\))?|"
    rf"(?:normal\s+)?(?:goat|donkey|rabbit|horse|sheep|mouse|rat|chicken|bovine|swine|porcine)"
    rf"(?:\s+(?:or|and)\s+(?:goat|donkey|rabbit|horse|sheep|mouse|rat|chicken|bovine|swine|porcine))?\s+serum\b|"
    rf"(?:goat|donkey|rabbit|sheep|horse|mouse|rat|chicken|bovine|guinea\s+pig)\s+"
    rf"anti{_DASH}?\s*(?:mouse|rat|rabbit|human|goat|sheep|chicken|hamster|monkey|guinea\s+pig|pig|swine|bovine|ig[gmaey]|fitc|hrp|alexa|cy[35])"
    rf"(?:\s+ig[gmaey](?:\s*\([^)]*\))?)?|"
    rf"(?:mouse|rat|rabbit|goat|sheep|chicken|hamster)\s+"
    rf"(?:monoclonal|polyclonal|primary|secondary|isotype(?:\s+control)?)\s+antibod(?:y|ies)|"
    rf"anti{_DASH}?\s*(?:mouse|rat|rabbit|goat|sheep|chicken)\s+(?:secondary|ig[gmaey]|hrp|fitc|antibod(?:y|ies))|"
    rf"(?:mouse|rat|rabbit|goat)\s+ig[gmaey]\b|"
    rf"\t(?:goat|rabbit|mouse|rat|sheep|donkey|chicken)\t(?:wb|ihc|if|elisa|fc|ip)\b|"
    rf"horse\s*radish\s+peroxidase|"
    rf"(?:e\.?\s*coli|escherichia\s+coli)\s+"
    rf"(?:dh5\s*α|dh5a(?:lpha)?|dh10b|bl21(?:\s*\([^)]+\))?|top10|jm109|xl1{_DASH}?\s*blue|stbl[23]|"
    rf"neb\s*stable|mach1|rosetta|hb101|omni{_DASH}?\s*max|c41|c43|pir1|s17{_DASH}?1)\b|"
    rf"(?:competent|electrocompetent|chemically\s+competent)\s+(?:e\.?\s*coli|escherichia\s+coli)\b|"
    rf"(?:e\.?\s*coli|escherichia\s+coli)\s+(?:cloning|expression|transformation|plasmid|vector)\b"
    rf")"
)

_XENOGRAFT_HOST_RE = re.compile(
    rf"(?i)\b(?:xenografts?|pdx|nude|nsg\s+mice|ncg\s+mice|nod/?scid|scid\s+mice|"
    rf"athymic\s+(?:nude\s+)?mice|balb/c{_DASH}?\s*nu)\b"
)

# Strong experimental signals of human biology, clinical study populations, human databases, or human cell lines.
HUMAN_EVIDENCE_RE = re.compile(
    rf"(?:"
    rf"\b(?:homo\s+sapiens|h\.\s*sapiens|ncbitaxon:9606|ensg0+\d+)\b|"
    rf"\b(?:xenografts?|pdx|patient{_DASH}?\s*derived\b)|"
    rf"\brecombinant\s+human\b|\btotal\s+human\s+(?:rna|mrna|dna|cdna)\b|"
    rf"\bhuman\s+(?:[a-z0-9{_DASH_CHARS}]+\s+){{0,2}}(?:subjects?|participants?|volunteers?|patients?|donors?|cohorts?|"
    rf"samples?|specimens?|tissues?|biops(?:y|ies)|blood|serum|plasma|urine|csf|saliva|sputum|stool|fecal|feces|swabs?|"
    rf"brain|cortex|liver|lung|heart|kidney|skin|muscle|colon|cartilage|bone\s+marrow|placenta|umbilical|cord\s+blood|"
    rf"tumou?rs?|carcinoma|melanoma|leukemia|lymphoma|glioma|glioblastoma|plaques?|lesions?|"
    rf"cells?|cell\s+lines?|podocytes?|chondrocytes?|astrocytes?|adipocytes?|myocytes?|osteoblasts?|osteoclasts?|"
    rf"fibroblasts?|keratinocytes?|hepatocytes?|cardiomyocytes?|neurons?|macrophages?|monocytes?|"
    rf"lymphocytes?|t\s+cells?|b\s+cells?|nk\s+cells?|dendritic\s+cells?|endothelial\s+cells?|epithelial\s+cells?|"
    rf"crypts?|organoids?|embryos?|fetuses?|fetal|embryonic|neonates?|adults?|individuals?|populations?|"
    rf"bmscs?|pbmcs?|ipscs?|escs?|hescs?|hipscs?|mscs?|hbmscs?|primary|clinical|transcriptomic\s+datasets?)\b|"
    rf"\b(?:enrolled|recruited|diagnosed|treated|from|in|among)\s+(?:[a-z0-9/]+\s+){{0,2}}patients?\b|"
    rf"\b(?:tissue|samples?|blood|serum|plasma|biops(?:y|ies)|cohorts?|data|brain|liver|lung|heart|kidney)\s+"
    rf"of\s+(?:[a-z0-9{_DASH_CHARS}/]+\s+){{0,2}}patients?\b|"
    rf"\bpatients?\s+(?:with|undergoing|diagnosed|enrolled|recruited|samples?|cohorts?|biops(?:y|ies)|"
    rf"serum|plasma|blood|tissues?|were\s+(?:enrolled|recruited|included|diagnosed|treated|collected))\b|"
    rf"\bpatient\s+(?:samples?|cohorts?|tissues?|biops(?:y|ies)|derived|blood|serum|plasma|data|records?)\b|"
    rf"\b(?:healthy|normal)\s+(?:controls?|volunteers?|donors?|subjects?|participants?|adults?|individuals?|men|women)\b|"
    rf"\b(?:blood|organ|tissue|bone\s+marrow|pbmc|volunteer|patient|chondrocyte)\s+donors?\b|"
    rf"\bdonor\s+(?:cohorts?|samples?|tissues?|blood|serum|plasma|cells?|pbmcs?|ages?|sex)\b|"
    rf"\bclinical\s+(?:trials?|studies|cohorts?|samples?|specimens?|tissues?|biops(?:y|ies)|"
    rf"patients?|subjects?|participants?|data|records?|datasets?)\b|"
    rf"\b(?:cohort|cohorts|participant|participants|volunteer|volunteers|biopsy|biopsies|"
    rf"autopsy|autopsies|postmortem|post{_DASH}?\s*mortem|outpatient|outpatients|inpatient|inpatients|"
    rf"pediatric|neonatal|pregnant\s+women|centenarian|centenarians|case{_DASH}?\s*control|"
    rf"mendelian\s+randomi[sz]ation|uk\s+biobank|nhanes|framingham|"
    rf"tcga|gtex|gepia|cbioportal|gnomad|clinvar|dbsnp|hgnc|encori|starbase|"
    rf"pbmc|pbmcs|ipsc|ipscs|hesc|hescs|hipsc|hipscs|hmsc|hmscs|hbmsc|hbmscs|"
    rf"hela|hek\s*{_DASH}?\s*293(?:\s*(?:t|a|ft))?|293t|293a|293ft|mcf{_DASH}?7|mcf{_DASH}?10a|a549|hepg2|hep\s*3b|huh{_DASH}?7|"
    rf"jurkat|thp{_DASH}?1|u2os|k562|caco{_DASH}?2|sh{_DASH}?sy5y|ht{_DASH}?29|ht29|hct{_DASH}?116|mda{_DASH}mb{_DASH}231|mda{_DASH}mb{_DASH}468|mda{_DASH}mb{_DASH}453|"
    rf"lncap|pc{_DASH}?3|du{_DASH}?145|22rv1|u87(?:mg)?|u251|u138|huvec|hbmec|hacat|beas{_DASH}?2b|calu{_DASH}?3|"
    rf"imr{_DASH}?90|wi{_DASH}?38|sw1353|sw480|sw620|hk{_DASH}2|siha|bxpc{_DASH}?3|cfpac{_DASH}?1|t47d|bt{_DASH}?20|bt{_DASH}?549|"
    rf"sk{_DASH}?mel{_DASH}?3|a375|h1299|nci{_DASH}h1299|h1975|hl{_DASH}?60|u937|raji|ramos|lo{_DASH}?2|l02|lx{_DASH}2|ac16|"
    rf"sgbs|gbc{_DASH}?sd|kmrc{_DASH}?1|lad2|hmc{_DASH}?1|ishikawa|hec{_DASH}?1a|mm01|pig1|tpc{_DASH}?1|ihh{_DASH}?4|mhcc{_DASH}?97h|"
    rf"hcc{_DASH}?lm3|thle{_DASH}?2|cal{_DASH}?27|scc{_DASH}?25|hff|sudhl2|tmd8|kaimrc1|immkcl|c4{_DASH}?2r?|"
    rf"htert{_DASH}rpe{_DASH}?1|hasmc|hbvp|a2780(?:/ddp)?|skov3(?:/ddp)?|sk{_DASH}ov{_DASH}3|jeg{_DASH}?3|saos{_DASH}?2|mg{_DASH}63|"
    rf"molt{_DASH}?4|hc3716|car{_DASH}?1|h82r|h526r|sk{_DASH}n{_DASH}sh|sk{_DASH}br{_DASH}3|ovcar{_DASH}?3|panc{_DASH}?1|aspc{_DASH}?1|ln229|t98g|dld{_DASH}?1|"
    rf"lovo|colo\s*205|ncm460|nk{_DASH}?92|arpe{_DASH}?19|heparg|ccd{_DASH}?18co|hvsmc|daudi|mm\.?1[rs]|"
    rf"nci{_DASH}h460|miapaca{_DASH}?2|a431)\b"
    rf")",
    re.IGNORECASE,
)

# Unambiguous non-human species and model organisms.
NONHUMAN_ORGANISM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Drosophila melanogaster", re.compile(r"\b(?:drosophila(?:\s+melanogaster)?|fruit\s+fl(?:y|ies))\b", re.I)),
    ("Caenorhabditis elegans", re.compile(r"\b(?:caenorhabditis\s+elegans|c\.\s*elegans)\b", re.I)),
    ("Arabidopsis thaliana", re.compile(r"\b(?:arabidopsis(?:\s+thaliana)?|a\.\s*thaliana)\b", re.I)),
    ("Gryllus lineaticeps", re.compile(r"\b(?:gryllus(?:\s+lineaticeps)?|field\s+crickets?)\b", re.I)),
    ("Solanum lycopersicum", re.compile(r"\b(?:solanum\s+lycopersicum|s\.\s*lycopersicum|tomato\s+(?:plants?|fruits?|leaves|seedlings?|roots?|cultivars?|lines?))\b", re.I)),
    ("Solanum tuberosum", re.compile(r"\b(?:solanum\s+tuberosum|s\.\s*tuberosum|potato\s+(?:plants?|tubers?|leaves|seedlings?|roots?|cultivars?))\b", re.I)),
    ("Physalis pubescens", re.compile(r"\b(?:physalis\s+pubescens|p\.\s*pubescens)\b", re.I)),
    ("Oryza sativa", re.compile(r"\b(?:oryza\s+sativa|o\.\s*sativa|rice\s+(?:plants?|leaves|roots?|grains?|seedlings?|cultivars?|protoplasts?|callus|mutants?|growth|blast|sheath|endosperm|panicles?))\b", re.I)),
    ("Zea mays", re.compile(r"\b(?:zea\s+mays|z\.\s*mays|maize)\b", re.I)),
    ("Mus musculus", re.compile(r"\b(?:mus\s+musculus|m\.\s*musculus|mice|mouse|murine|c57bl(?:/6[jn]?)?|balb/c)\b", re.I)),
    ("Rattus norvegicus", re.compile(r"\b(?:rattus\s+norvegicus|r\.\s*norvegicus|rats?|sprague[- ]dawley|wistar)\b", re.I)),
    ("Escherichia coli", re.compile(r"\b(?:escherichia\s+coli|e\.\s*coli)\b", re.I)),
    ("Saccharomyces cerevisiae", re.compile(r"\b(?:saccharomyces\s+cerevisiae|s\.\s*cerevisiae|budding\s+yeast|baker'?s?\s+yeast)\b", re.I)),
    ("Bombyx mori", re.compile(r"\b(?:bombyx\s+mori|b\.\s*mori|silkworms?)\b", re.I)),
    ("Ciona intestinalis", re.compile(r"\b(?:ciona\s+intestinalis|c\.\s*intestinalis)\b", re.I)),
    ("Capra hircus", re.compile(r"\b(?:capra\s+hircus|c\.\s*hircus|goats?|caprine)\b", re.I)),
    ("Ovis aries", re.compile(r"\b(?:ovis\s+aries|o\.\s*aries|sheep|ovine|lambs?|ewes?)\b", re.I)),
    ("Bos taurus", re.compile(r"\b(?:bos\s+taurus|b\.\s*taurus|bovine|cattle|cows?)\b", re.I)),
    ("Sus scrofa", re.compile(r"\b(?:sus\s+scrofa|s\.\s*scrofa|porcine|pigs?|swine|piglets?|african\s+swine\s+fever\s+virus|asfv)\b", re.I)),
    ("Gallus gallus / avian", re.compile(r"\b(?:gallus\s+gallus|chickens?|goslings?|ducks?|ducklings?|geese|anser\s+cygnoides)\b", re.I)),
    ("Danio rerio", re.compile(r"\b(?:danio\s+rerio|d\.\s*rerio|zebrafish)\b", re.I)),
    ("Xenopus", re.compile(r"\bxenopus(?:\s+(?:laevis|tropicalis))?\b", re.I)),
    ("Takifugu rubripes", re.compile(r"\b(?:takifugu\s+rubripes|t\.\s*rubripes)\b", re.I)),
    ("Plasmodium falciparum", re.compile(r"\b(?:plasmodium(?:\s+falciparum)?|malaria\s+parasites?)\b", re.I)),
    ("Trypanosoma cruzi", re.compile(r"\b(?:trypanosoma\s+cruzi|t\.\s*cruzi)\b", re.I)),
    ("Mycobacterium", re.compile(r"\b(?:mycobacterium\s+(?:abscessus|tuberculosis|smegmatis|bovis)|m\.\s*(?:abscessus|smegmatis))\b", re.I)),
    ("Streptomyces", re.compile(r"\bstreptomyces(?:\s+noursei)?\b", re.I)),
    ("Botrytis cinerea", re.compile(r"\b(?:botrytis\s+cinerea|b\.\s*cinerea)\b", re.I)),
    ("Aspergillus flavus", re.compile(r"\b(?:aspergillus\s+flavus|a\.\s*flavus)\b", re.I)),
    ("Colletotrichum siamense", re.compile(r"\b(?:colletotrichum\s+siamense|c\.\s*siamense)\b", re.I)),
    ("Methanosarcina acetivorans", re.compile(r"\b(?:methanosarcina\s+acetivorans|m\.\s*acetivorans)\b", re.I)),
    ("Lactiplantibacillus plantarum", re.compile(r"\b(?:lactiplantibacillus\s+plantarum|l\.\s*plantarum)\b", re.I)),
    ("Bacillus subtilis", re.compile(r"\b(?:bacillus\s+subtilis|b\.\s*subtilis)\b", re.I)),
    ("Echinochloa crus-galli", re.compile(r"\bechinochloa\s+crus[-\u2212]?galli\b", re.I)),
    ("Vitis vinifera", re.compile(r"\b(?:vitis\s+vinifera|grapevine)\b", re.I)),
    ("Nicotiana", re.compile(r"\b(?:nicotiana\s+(?:benthamiana|tabacum)|n\.\s*(?:benthamiana|tabacum))\b", re.I)),
    ("Populus", re.compile(r"\b(?:populus(?:\s+\w+)?|poplar)\b", re.I)),
    ("Brassica", re.compile(r"\b(?:brassica\s+(?:rapa|campestris|napus)|chinese\s+cabbage)\b", re.I)),
    ("Cleome hassleriana", re.compile(r"\bcleome\s+hassleriana\b", re.I)),
    ("Plumbago indica", re.compile(r"\bplumbago\s+indica\b", re.I)),
    ("Oryctes rhinoceros", re.compile(r"\boryctes\s+rhinoceros\b", re.I)),
    ("Mangifera indica", re.compile(r"\b(?:mangifera\s+indica|mango\s+(?:fruits?|trees?|leaves|peel|pulp|seedlings?|infection))\b", re.I)),
)


def _normalize_heading(raw_heading: str) -> str:
    clean = raw_heading.strip().rstrip(":")
    return _LEADING_SECTION_NUM_RE.sub("", clean).strip()


def _focused_paper_text(paper_text: str) -> str:
    """Extract Title, Methods, and Results text, excluding Intro, Discussion, and back-matter boilerplate."""
    blocks = [b.strip() for b in re.split(r"\n+", paper_text) if b.strip()]
    kept: list[str] = []
    in_methods = False
    in_excluded = False
    in_excluded_sub = False

    for block in blocks:
        if block.startswith("# ") and not block.startswith("##"):
            kept.append(block)
            in_methods = False
            in_excluded = False
            in_excluded_sub = False
            continue
        hm = _HEADING_RE.match(block)
        if hm:
            hd = _normalize_heading(hm.group(1))
            if _METHODS_HEADING_RE.fullmatch(hd):
                in_methods = True
                in_excluded = False
                in_excluded_sub = False
                kept.append(block)
            elif _INCLUDED_TOP_HEADING_RE.fullmatch(hd):
                in_methods = False
                in_excluded = False
                in_excluded_sub = False
                kept.append(block)
            elif _EXCLUDED_TOP_HEADING_RE.fullmatch(hd):
                in_methods = False
                in_excluded = True
                in_excluded_sub = False
            elif _EXCLUDED_SUB_HEADING_RE.fullmatch(hd):
                in_excluded_sub = True
            else:
                in_excluded_sub = False
                if in_methods or not in_excluded:
                    kept.append(block)
            continue
        if not in_excluded and not in_excluded_sub:
            kept.append(block)

    return "\n".join(kept)


def _strip_nonhuman_disclaimers(text: str) -> str:
    return _NONHUMAN_DISCLAIMERS_AND_BOILERPLATE_RE.sub(" ", text)


def _strip_reagents(text: str) -> str:
    return _REAGENT_AND_VECTOR_RE.sub(" ", text)


def _human_cell_line_labels(contexts: list[dict[str, Any]]) -> list[str]:
    """Return labels of Cellosaurus-verified human cell lines declared on NCBITaxon:9606 contexts."""
    labels: list[str] = []
    for ctx in contexts:
        if ctx.get("taxon") != HUMAN_TAXON or ctx.get("host_taxon"):
            continue
        cl = ctx.get("cell_line")
        if not isinstance(cl, dict):
            continue
        cid = cl.get("id")
        label = cl.get("label")
        if isinstance(cid, str) and cid.startswith("CVCL_") and isinstance(label, str) and len(label.strip()) >= 2:
            labels.append(label.strip())
    return labels


def _has_human_evidence(text: str, contexts: list[dict[str, Any]]) -> bool:
    cleaned = _strip_nonhuman_disclaimers(text)
    if HUMAN_EVIDENCE_RE.search(cleaned):
        return True
    for label in _human_cell_line_labels(contexts):
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(label)}(?![A-Za-z0-9])", cleaned, re.IGNORECASE):
            return True
    return False


def _quotes_by_context(entry: dict[str, Any]) -> dict[str, list[str]]:
    claims_doc = entry.get("claims")
    if not isinstance(claims_doc, dict):
        return {}
    by_ctx: dict[str, list[str]] = {}
    for claim in claims_doc.get("claims") or []:
        if not isinstance(claim, dict):
            continue
        cid = claim.get("context_id")
        loc = claim.get("locator")
        if isinstance(cid, str) and isinstance(loc, dict):
            q = loc.get("quote")
            if isinstance(q, str) and q.strip():
                by_ctx.setdefault(cid, []).append(q.strip())
    return by_ctx


def _context_metadata_text(ctx: dict[str, Any]) -> str:
    strain = ctx.get("strain_or_population")
    if isinstance(strain, str) and strain.strip():
        return strain.strip()
    return ""


def _prepare_guard_inputs(entry: dict[str, Any], paper_text: str | None) -> dict[str, Any] | None:
    if paper_text is None or not paper_text.strip():
        return None

    exp_doc = entry.get("experiments")
    if not isinstance(exp_doc, dict):
        return None

    models_list = [m for m in (exp_doc.get("models") or []) if isinstance(m, dict)]
    models_by_id = {
        m["model_id"]: m for m in models_list if isinstance(m.get("model_id"), str)
    }
    contexts_list = [c for c in (exp_doc.get("contexts") or []) if isinstance(c, dict)]

    same_host_cids: list[str] = []
    for ctx in contexts_list:
        mid = ctx.get("model_id")
        model = models_by_id.get(mid) if isinstance(mid, str) else None
        mtaxon = model.get("taxon") if isinstance(model, dict) else None
        primary_taxon = ctx.get("taxon") or mtaxon
        if ctx.get("host_taxon") and ctx.get("host_taxon") == primary_taxon == HUMAN_TAXON:
            same_host_cids.append(str(ctx.get("context_id") or ""))

    # Guard contexts and models whose primary organism is NCBITaxon:9606 (excluding explicit host_taxon contexts).
    guarded_contexts: list[dict[str, Any]] = []
    guarded_context_ids: list[str] = []
    for ctx in contexts_list:
        if ctx.get("host_taxon"):
            continue
        mid = ctx.get("model_id")
        model = models_by_id.get(mid) if isinstance(mid, str) else None
        mtaxon = model.get("taxon") if isinstance(model, dict) else None
        if ctx.get("taxon") == HUMAN_TAXON or mtaxon == HUMAN_TAXON:
            guarded_contexts.append(ctx)
            cid = ctx.get("context_id")
            if isinstance(cid, str) and cid:
                guarded_context_ids.append(cid)

    guarded_model_ids = [
        str(m.get("model_id") or "")
        for m in models_list
        if m.get("taxon") == HUMAN_TAXON and m.get("model_id")
    ]
    referenced_by_hosted_only = {
        str(c.get("model_id"))
        for c in contexts_list
        if c.get("host_taxon") and isinstance(c.get("model_id"), str)
    } - {
        str(c.get("model_id"))
        for c in contexts_list
        if not c.get("host_taxon") and isinstance(c.get("model_id"), str)
    }
    guarded_model_ids = [mid for mid in guarded_model_ids if mid not in referenced_by_hosted_only]

    if not same_host_cids and not guarded_contexts and not guarded_model_ids:
        return None

    paper_doc = entry.get("paper") if isinstance(entry.get("paper"), dict) else {}
    title = str(paper_doc.get("title") or "")
    focused_body = _focused_paper_text(paper_text)
    quotes_map = _quotes_by_context(entry)
    all_guarded_quotes = "\n".join(
        q for cid in guarded_context_ids for q in quotes_map.get(cid, ())
    )
    all_guarded_meta = "\n".join(
        t for c in guarded_contexts if (t := _context_metadata_text(c))
    )
    focused_text = "\n".join(part for part in (title, focused_body, all_guarded_meta, all_guarded_quotes) if part)

    species_search_text = _strip_reagents(focused_text)
    nonhuman_species = [name for name, pat in NONHUMAN_ORGANISM_PATTERNS if pat.search(species_search_text)]
    return {
        "paper_doc": paper_doc,
        "same_host_cids": same_host_cids,
        "guarded_contexts": guarded_contexts,
        "guarded_context_ids": guarded_context_ids,
        "guarded_model_ids": guarded_model_ids,
        "quotes_map": quotes_map,
        "focused_text": focused_text,
        "nonhuman_species": nonhuman_species,
    }


def _step2_per_context_bad(
    guarded_contexts: list[dict[str, Any]],
    guarded_model_ids: list[str],
    quotes_map: dict[str, list[str]],
) -> tuple[list[str], list[str], list[str]]:
    per_ctx_bad_cids: list[str] = []
    per_ctx_bad_mids: list[str] = []
    per_ctx_species: list[str] = []
    for ctx in guarded_contexts:
        ms = ctx.get("model_system")
        if ms in HUMAN_MODEL_SYSTEMS:
            continue
        cid = str(ctx.get("context_id") or "")
        ctx_meta = _context_metadata_text(ctx)
        if ms == "animal_in_vivo":
            ctx_quotes = "\n".join(quotes_map.get(cid, ())) if cid else ""
            ctx_local = "\n".join(p for p in (ctx_meta, ctx_quotes) if p)
        else:
            ctx_local = ctx_meta
        if not ctx_local:
            continue
        if _has_human_evidence(ctx_local, [ctx]) or _XENOGRAFT_HOST_RE.search(ctx_local):
            continue
        ctx_hits = [
            name for name, pat in NONHUMAN_ORGANISM_PATTERNS if pat.search(_strip_reagents(ctx_local))
        ]
        if ctx_hits:
            if cid:
                per_ctx_bad_cids.append(cid)
            mid = ctx.get("model_id")
            if isinstance(mid, str) and mid in guarded_model_ids and mid not in per_ctx_bad_mids:
                per_ctx_bad_mids.append(mid)
            for name in ctx_hits:
                if name not in per_ctx_species:
                    per_ctx_species.append(name)
    return per_ctx_bad_cids, per_ctx_bad_mids, per_ctx_species


def human_taxon_guard_problems(entry: dict[str, Any], paper_text: str | None) -> list[str]:
    """Refuse entries claiming NCBITaxon:9606 when model_system or focused paper text indicates non-human organisms.

    Skips cleanly when ``paper_text`` is None or empty so offline checks without text are unaffected.
    """
    prep = _prepare_guard_inputs(entry, paper_text)
    if prep is None:
        return []

    same_host_cids: list[str] = prep["same_host_cids"]
    if same_host_cids:
        bad_cids = [c for c in same_host_cids if c]
        where = f"context(s) {', '.join(bad_cids[:5])}" if bad_cids else "experiments.yaml"
        return [
            f"experiments.yaml: {where} set both primary taxon and `host_taxon` to {HUMAN_TAXON} (Homo sapiens); "
            f"`host_taxon` must differ from the primary organism's taxon (remove `host_taxon` or set distinct graft/host taxa)"
        ]

    guarded_contexts: list[dict[str, Any]] = prep["guarded_contexts"]
    guarded_model_ids: list[str] = prep["guarded_model_ids"]
    quotes_map: dict[str, list[str]] = prep["quotes_map"]
    focused_text: str = prep["focused_text"]
    nonhuman_species: list[str] = prep["nonhuman_species"]

    # 1. Unconditional check for strictly non-human model_system values (without host_taxon).
    strict_nonhuman_contexts = [
        c for c in guarded_contexts if c.get("model_system") in STRICT_NONHUMAN_MODEL_SYSTEMS
    ]
    if strict_nonhuman_contexts:
        bad_cids = [str(c.get("context_id")) for c in strict_nonhuman_contexts if c.get("context_id")]
        bad_ms = sorted({str(c["model_system"]) for c in strict_nonhuman_contexts})
        where = f"context(s) {', '.join(bad_cids[:5])}" if bad_cids else "experiments.yaml"
        org_part = f" and paper indicates {', '.join(nonhuman_species[:4])}" if nonhuman_species else ""
        return [
            f"experiments.yaml: {where} claim {HUMAN_TAXON} (Homo sapiens) with incompatible "
            f"non-human model_system ({', '.join(bad_ms)}){org_part}; "
            f"set the actual organism's NCBITaxon ID (check with `a4b lookup-taxon`), "
            f"correct `model_system` if mislabelled, or set `host_taxon`"
        ]

    # 2. Per-context non-human check: for animal_in_vivo check metadata + quotes, for in_silico/cell_free check metadata.
    per_ctx_bad_cids, per_ctx_bad_mids, per_ctx_species = _step2_per_context_bad(
        guarded_contexts, guarded_model_ids, quotes_map
    )

    if per_ctx_bad_cids or per_ctx_bad_mids:
        targets_2: list[str] = []
        if per_ctx_bad_cids:
            targets_2.append(f"context(s) {', '.join(per_ctx_bad_cids[:5])}")
        if per_ctx_bad_mids:
            targets_2.append(f"model(s) {', '.join(per_ctx_bad_mids[:5])}")
        where = " and ".join(targets_2)
        return [
            f"experiments.yaml: {where} claim {HUMAN_TAXON} (Homo sapiens), "
            f"but the focused paper text has no human, clinical, cohort, or human cell-line evidence and instead indicates {', '.join(per_ctx_species[:4])}; "
            f"set the actual organism's NCBITaxon ID (check with `a4b lookup-taxon`) or set `host_taxon` if this is a graft"
        ]

    # 3. Focused paper-level check: refuse only animal_in_vivo and human_in_vivo contexts.
    non_refused_only_mids = {
        str(c.get("model_id"))
        for c in guarded_contexts
        if c.get("model_system") not in _STEP3_REFUSE_MODEL_SYSTEMS and isinstance(c.get("model_id"), str)
    } - {
        str(c.get("model_id"))
        for c in guarded_contexts
        if c.get("model_system") in _STEP3_REFUSE_MODEL_SYSTEMS and isinstance(c.get("model_id"), str)
    }
    guarded_contexts = [c for c in guarded_contexts if c.get("model_system") in _STEP3_REFUSE_MODEL_SYSTEMS]
    guarded_context_ids = [
        str(c.get("context_id"))
        for c in guarded_contexts
        if isinstance(c.get("context_id"), str) and c.get("context_id")
    ]
    guarded_model_ids = [mid for mid in guarded_model_ids if mid not in non_refused_only_mids]
    if not guarded_contexts and not guarded_model_ids:
        return []
    if _has_human_evidence(focused_text, guarded_contexts):
        return []

    if not nonhuman_species:
        return []

    targets: list[str] = []
    if guarded_context_ids:
        targets.append(f"context(s) {', '.join(guarded_context_ids[:5])}")
    if guarded_model_ids:
        targets.append(f"model(s) {', '.join(guarded_model_ids[:5])}")
    where = " and ".join(targets)

    nonhuman_ms = sorted({
        str(c["model_system"])
        for c in guarded_contexts
        if c.get("model_system") in NONHUMAN_CONTEXT_MODEL_SYSTEMS
    })
    details = [", ".join(nonhuman_species[:4])]
    if nonhuman_ms:
        details.append(f"non-human model_system ({', '.join(nonhuman_ms)})")
    org_desc = "; ".join(details)

    return [
        f"experiments.yaml: {where} claim {HUMAN_TAXON} (Homo sapiens), "
        f"but the focused paper text has no human, clinical, cohort, or human cell-line evidence and instead indicates {org_desc}; "
        f"set the actual organism's NCBITaxon ID (check with `a4b lookup-taxon`) or set `host_taxon` if this is a graft"
    ]


def human_taxon_guard_marks(entry: dict[str, Any], paper_text: str | None) -> list[dict[str, str]]:
    """Emit non-blocking marks for non-refused NCBITaxon:9606 contexts lacking listed human evidence."""
    prep = _prepare_guard_inputs(entry, paper_text)
    if prep is None or prep["same_host_cids"]:
        return []

    guarded_contexts: list[dict[str, Any]] = prep["guarded_contexts"]
    if any(c.get("model_system") in STRICT_NONHUMAN_MODEL_SYSTEMS for c in guarded_contexts):
        return []

    guarded_model_ids: list[str] = prep["guarded_model_ids"]
    per_ctx_bad_cids, _, _ = _step2_per_context_bad(
        guarded_contexts, guarded_model_ids, prep["quotes_map"]
    )
    bad_cid_set = set(per_ctx_bad_cids)
    soft_contexts = [
        c
        for c in guarded_contexts
        if c.get("model_system") not in _STEP3_REFUSE_MODEL_SYSTEMS
        and str(c.get("context_id") or "") not in bad_cid_set
    ]
    if not soft_contexts:
        return []
    if _has_human_evidence(prep["focused_text"], soft_contexts):
        return []
    nonhuman_species: list[str] = prep["nonhuman_species"]
    if not nonhuman_species:
        return []

    soft_cids = [
        str(c.get("context_id"))
        for c in soft_contexts
        if isinstance(c.get("context_id"), str) and c.get("context_id")
    ]
    soft_model_refs = {
        str(c.get("model_id")) for c in soft_contexts if isinstance(c.get("model_id"), str)
    }
    soft_mids = [mid for mid in guarded_model_ids if mid in soft_model_refs]
    targets: list[str] = []
    if soft_cids:
        targets.append(f"context(s) {', '.join(soft_cids[:5])}")
    if soft_mids:
        targets.append(f"model(s) {', '.join(soft_mids[:5])}")
    where = " and ".join(targets) or "experiments.yaml"
    paper_id = str(prep["paper_doc"].get("paper_id") or "")
    claim_id = paper_id or (f"context:{soft_cids[0]}" if soft_cids else "experiments")

    return [{
        "claim_id": claim_id,
        "mark": "unverified_human_taxon",
        "sentence": (
            f"experiments.yaml: {where} claim {HUMAN_TAXON} (Homo sapiens), "
            f"and the focused paper text has no listed human evidence while mentioning {', '.join(nonhuman_species[:4])}; "
            f"verify that {HUMAN_TAXON} is intended rather than a non-human organism"
        ),
    }]
