# KAN-88: pilot paper shortlist (mTOR / nutrient-sensing question)

Compiled 2026-12-01. Read-only literature check. Every field is marked `verified` (opened in a primary source during this task: Europe PMC, PMC, PubMed, GEO, PRIDE) or `not verified`. Nothing was downloaded, so all sizes are indirect.

## 1. Summary (revised in round 2)

Revised recommended set. None of the four is an ageing study. Each row says what was verified in round 2; details are in section 5 (Round 2).

| Slot | Recommended paper | Ageing study? | Licence | Data |
|---|---|---|---|---|
| 1 Organismal | Loss of intestinal Akt elicits rapid mortality, rescued by mTORC1 activation (Nat Commun 2026, PMC13690743). Rptor, Tsc1 and Akt intestinal deletion; survival, body weight | No | CC BY (verified) | Bulk RNA-seq SRA PRJNA1467868 (verified to exist), Supplementary Data 1-6, Source Data (contents not verified) |
| 2 Proteomics | Hepatocyte Raptor/mTOR/Rictor KO liver proteomics (CMGH 2026, PMC13543902) | No | CC BY (resolved, section 5.2) | PRIDE PXD061881 (CC0), 5 livers per genotype |
| 3 Screen | V-ATPase and mitochondrial dysfunction CRISPR screen (Nat Commun 2025, PMC12769673) | No | CC BY (verified) | GEO GSE261899 (3 replicates per condition), PRIDE PXD057148, PXD050818 |
| 4 Single-nucleus + bulk RNA | Tsc2 coordinates neuroprogenitor differentiation (iScience 2023, PMC10724693). V-SVZ snRNA-seq, 4 vs 4 mice, plus bulk RNA-seq of cultured NSCs | No (neurodevelopment) | CC BY (verified) | GEO GSE229549 (snRNA, 8 samples), GSE229552 (bulk, 6 samples), GSE229276 (polysome) |

Alternates: slot 1 Statzer 2022 (ageing, PMC8857226); slot 4 Choi 2023 Aging Cell (PMC10186593, GSE210669, in vivo rapamycin, 3 mice per group; ageing study); slot 3 Condon 2021 PNAS (best topical fit, but PNAS licence, not CC).

Weak spot: the ATF4 targets named in the pilot question are essentially absent from the recommended papers (section 5.4). The set tests animal-level replication and bulk-versus-single-cell sensitivity better than it tests the ATF4 regulon.

Tempting mismatch (one): the CMGH 2026 claims about hepatocyte zonation rest on laser-microdissected spatial proteomics (PXD053427). Whole-liver bulk data, either its own bulk proteomics (PXD061881) or whole-liver bulk RNA-seq from the liver Tsc1-KO study (GSE318879, Zhang 2026 JCI, CC BY, n=4 per genotype), would be the wrong evidence for a zone- or cell-type-specific protein claim. Hukelmann 2016 (purified CTL protein, not CC licensed) is the reserve option from round 1.

## 1b. Round 1 summary (superseded, kept for the record)


No slot has a perfect candidate. Slot 4 has no candidate that meets the brief (see section 2.4), and the licence for the best on-topic screen (slot 3) could not be verified. Recommended set, with ageing status as requested:

| Slot | Recommended paper | Ageing study? |
|---|---|---|
| 1 Organismal | Statzer 2022, Nat Commun, C. elegans ATF-4 / mTORC1 lifespan (PMC8857226). Non-ageing alternative: Raptor-loss survival in CMGH 2026 (same paper as slot 2 pick) | Yes (lifespan). The alternative is not |
| 2 Proteomics | Raptor/mTOR hepatocyte knockout liver proteomics, CMGH 2026 (PMC13543902, PXD061881) | No (alpha-1 antitrypsin liver disease) |
| 3 Screen | Genome-wide CRISPR, V-ATPase and mitochondrial dysfunction, Nat Commun 2025 (PMC12769673, GSE261899) | No |
| 4 Bulk + single-cell RNA | Closest miss only: Zhang 2026 JCI, liver Tsc1-KO (PMC13626827, GSE318879 bulk, n=4 per genotype). Single-cell is not from the same perturbation | No |

Balance: 1 of 4 is an ageing study (slot 1 pick), and that can be swapped for the non-ageing alternative. Two picks overlap in one paper if the CMGH survival data are used for slot 1; that would leave slot 1 and slot 2 as the same paper, so it is a fallback only.

Tempting mismatch (one): the primary-cell proteomics claim in Hukelmann 2016 (PMC4685757) that rapamycin changes SLC7A5 protein in purified cytotoxic T cells, set against whole-liver bulk RNA from the slot 4 pick (GSE318879, Tsc1-KO whole liver). Whole-organ RNA from a different cell type and perturbation would be offered as evidence for a purified-cell protein claim. It is a cross-paper mismatch built for the pilot. Hukelmann is NOT CC licensed (see 2.2), so using it needs a decision. A within-paper alternative that needs no non-CC paper: CMGH 2026 uses whole-liver bulk proteomics, but its claims about hepatocyte zonation come from laser-microdissected spatial proteomics, so bulk data could be wrongly offered for the zonal claim.

## 2. Candidates by slot

### 2.1 Slot 1: Organismal / survival

| Field | A. Statzer 2022 (recommended, ageing) | B. CMGH 2026 hepatocyte Raptor KO survival (non-ageing) |
|---|---|---|
| Citation | Statzer C et al. ATF-4 and hydrogen sulfide signalling mediate longevity in response to inhibition of translation or mTORC1. Nat Commun 2022 | Loss of mTORC1 causes a lethal alpha-1 antitrypsin deficiency-associated liver disease. Cell Mol Gastroenterol Hepatol 2026;20(10):101824 |
| PMCID / PMID / DOI | PMC8857226 / 35181679 / 10.1038/s41467-022-28599-9 (verified, Europe PMC) | PMC13543902 / 42248552 / 10.1016/j.jcmgh.2026.101824 (verified, Europe PMC + PubMed) |
| Licence | CC BY 4.0 (verified, Europe PMC field "cc by" and PMC text) | PMC page text states CC BY 4.0 (verified from the PMC page). CONFLICT: PubMed copyright tool returned "All rights reserved". Needs a look at the journal page before use |
| Data | RNA-seq GSE173799 (verified, GEO: 9 samples, 3 genotypes x 3 replicates, one xlsx RPKM table). Lifespan data in Source Data xlsx (5.3 MB) and Supplementary Data 1 (both listed on the page) | Survival is a figure (n=10, from PMC text). A per-animal survival table was not seen. Supplementary: Tables 1-4 as mmc1.pdf, extended PDF mmc2.pdf (38 MB) |
| Replicate units | About 100 L4 worms per strain, about 500 in lifespan-machine runs (text). Per-animal times in the Source Data: not verified. Strains: atf-4(tm4397), raga-1(ok386), overexpression lines. daf-2 is not named in the text, so it is not a daf-2 paper | Mice: n=10 for survival; the data show only the group size |
| Size | Small (GEO supplementary is one xlsx; Source Data 5.3 MB) | Not verified |
| Testable claim | atf-4 is required for the lifespan extension from raga-1 / mTORC1 inhibition, and ATF-4 overexpression extends lifespan (lifespan Figs 2, 3, 6, 7; text) | Raptor loss in hepatocytes shortens survival in the alpha-1 antitrypsin (PiZ) background (survival figure in the paper; figure number not verified) |
| Status | Citation, licence, GEO verified. Lifespan table structure not verified | Citation, PRIDE verified. Licence conflicting. Survival figure number not verified |
| Concerns | Ageing study. Per-animal survival rows may not be in the Source Data. ATF4 target genes (Asns, Gdf15 and so on) are not named in the text I read | PiZ transgenic background confounds a general Raptor claim. Same paper as slot 2 pick |

I did not find a third candidate. A non-ageing worm, fly or stress-survival paper with per-animal data was not located in the searches I ran. Europe PMC and PubMed searches were noisy and I did not exhaust them.

### 2.2 Slot 2: Proteomics with supplementary table

| Field | A. CMGH 2026 (recommended) | B. Ham 2020, J Cachexia Sarcopenia Muscle (muscle Raptor KO) | C. Hukelmann 2016, Nat Immunol (sorted primary CTLs) |
|---|---|---|---|
| Citation | as in 2.1 B | Ham AS et al. mTORC1 signalling is not essential for the maintenance of muscle mass and function in adult sedentary mice. JCSM 2020;11(1):259-273 | Hukelmann JL et al. The cytotoxic T cell proteome and its shaping by the kinase mTOR. Nat Immunol 2016;17(1):104-112 |
| PMCID / PMID / DOI | PMC13543902 / 42248552 / 10.1016/j.jcmgh.2026.101824 (verified) | PMC7015237 / 31697050 / 10.1002/jcsm.12505 (verified, PubMed + Europe PMC) | PMC4685757 / 26551880 / 10.1038/ni.3314 (verified, Europe PMC) |
| Licence | See 2.1 B (conflict). PRIDE record: CC0 (verified) | CC BY 4.0 (verified, Europe PMC XML). PRIDE: CC0 (verified) | NOT CC. Europe PMC: no licence field; text allows academic text-mining only under publisher conditions (verified). PRIDE: "EBI terms of use" |
| Accession / table | PRIDE PXD061881 (bulk liver and serum), PXD053427 (spatial; reviewer token, not checked). Tables: only Supplementary Tables 1-4 PDF listed. A protein-level table is probably only in the PRIDE MaxQuant output | PRIDE PXD013294 (verified). Data S1 holds the MS spreadsheet (listed on page) | PRIDE PXD002928 (verified), GEO microarray GSE70925 (verified: 9 samples, 3 spleens x control/rapamycin/KU-0063794). No supplementary protein table named in the text I read |
| Replicates | 5 individual livers per genotype (PRIDE protocol, verified). Genotypes: Raptor, mTOR, Rictor hepatocyte KO and controls. Livers identified per individual in PRIDE: not checked | Group size for proteomics not stated in text. Gastrocnemius, 3-month iRAmKO, label-free. Polysome n=3 per group | 3 biological replicates (CTLs from separate spleens), rapamycin 20 nM vs control at 48 h (text) |
| Size | Not verified | Not verified (MS spreadsheet inside Data S1) | Not verified (raw files with 12 fractions per sample; MaxQuant output is small) |
| Testable claim | Raptor loss changes the liver proteome and zonation; stress-response proteins CHOP, GRP78, Cbr3, Ho-1, Nqo1 (stress markers in text). Atf4, Gdf15, Fgf21 are not mentioned | Raptor loss lowers mitochondrial proteins (iRAmKO gastrocnemius) while mass is maintained (title claim; figure number not verified) | Rapamycin represses and promotes about 10% of CTL proteins (GEO summary, verified). SLC7A5 is mentioned in the text; Atf4, Asns, Psat1 are not |
| Status | Citation, PRIDE verified. Licence conflict | Citation, licence, PRIDE verified. n for proteomics not verified | Citation, PRIDE, GEO verified. Licence not CC |
| Concerns | PiZ disease background. Protein table may need MaxQuant parsing | No Atf4 regulon genes in the text. Whole-muscle, mixed fibre types | Non-CC licence. Cell culture (not tissue). Older (2016) |

### 2.3 Slot 3: Perturbation screen

| Field | A. Nat Commun 2025 V-ATPase screen (recommended) | B. Life Metab 2024 (CHOP / ISR screen) | C. Condon 2021 PNAS (mTORC1, mitochondria) |
|---|---|---|---|
| Citation | v-ATPase-mediated extra-organellar buffering resolves mitochondrial dysfunction. Nat Commun 2025 | Li et al. Genome-wide CRISPR screens identify PTPN21 and WDR26 as modulators of the mitochondrial stress-induced ISR. Life Metab 2024 (letter) | Genome-wide CRISPR screens reveal multitiered mechanisms through which mTORC1 senses mitochondrial dysfunction. PNAS 2021;118(4) |
| PMCID / PMID / DOI | PMC12769673 / 41339359 / 10.1038/s41467-025-66656-1 (verified) | PMC11749115 / 39872503 / 10.1093/lifemeta/loae020 (verified) | PMC7848693 / 33483422 / 10.1073/pnas.2022120118 (verified IDs) |
| Licence | CC BY 4.0 (verified, PMC text) | CC BY 4.0 (verified, PubMed/PMC) | NOT verified. Europe PMC: not stated, isOpenAccess N. PNAS page returned 403. |
| Accession / table | GEO GSE261899 (verified: 12 samples, MAGeCK MLE gene_summary txt.gz). PRIDE PXD057148, PXD050818 (named in text, not opened). Source Data xlsx 11.7 MB | Tables S1, S2 (xlsx: normalised sgRNA counts, control vs CHOP-low/high). No repository accession | Datasets in SI (not opened). Accession not verified |
| Replicates | HEK293 Brunello library, 4 conditions x 3 replicates (GEO: 12 samples; text: three independent replicates) | HEK293T, FACS-sorted CHOP-high/low, two biological replicates | Not verified |
| Size | Small (gene summary file); sgRNA count tables not seen | Small (two xlsx) | Not verified |
| Testable claim | Loss of v-ATPase subunits (for example ATP6AP1) is a vulnerability under mitochondrial translation inhibition; serine-synthesis enzymes stay up (text; figure number not verified) | PTPN21 and WDR26 loss lowers the mitochondrial-stress ISR (CHOP) via DELE1-HRI (text) | HRI acts through ATF4 to raise Sestrin2 and Redd1 and so inhibit mTORC1 under mitochondrial stress (abstract, verified via Europe PMC) |
| Status | Citation, licence, GEO verified | Citation, licence, design verified | Citation verified; licence and data not verified |
| Concerns | ISR link is indirect (proteomics, not an ATF4 reporter). Human cell line, no animals | No repository, only two replicates, letter-length | Best topical fit (ATF4 and mTORC1) but licence unknown |

### 2.4 Slot 4: Bulk plus single-cell RNA, several animals, mTOR perturbation

No candidate met all requirements (mTOR perturbation in a mammalian tissue, at least 3 animals per group, deposited counts, bulk and single-cell in one study). Closest misses, each partly verified:

| Field | A. Zhang 2026 JCI (liver Tsc1-KO) | B. Xu 2026 JCI Insight (KPC cachexia, muscle) | C. Sci Adv 2026 (CTHRC1 fibroblasts) |
|---|---|---|---|
| Citation | Noncanonical mTORC1-TFEB activation promotes hepatocyte plasticity and high-grade malignancy in hepatocellular carcinoma. J Clin Invest 2026;136(19) | Fiber-type vulnerability and proteostasis reprogramming in skeletal muscle during pancreatic cancer cachexia. JCI Insight 2026;11(6) | Critical role for the TGF-b1/mTORC1 signaling axis in defining the transcriptional identity of CTHRC1+ pathologic fibroblasts. Sci Adv 2026 |
| PMCID / PMID / DOI | PMC13626827 / 42560776 / 10.1172/JCI206334 (verified) | PMC13043100 / 41591818 / 10.1172/jci.insight.200396 (verified) | PMC13537237 / 42685210 / 10.1126/sciadv.adx9868 (verified) |
| Licence | CC BY 4.0 (verified, Europe PMC XML) | CC BY 4.0 (verified, Europe PMC XML) | CC BY 4.0 (verified, PMC page) |
| Accession | Bulk: GEO GSE318879 (verified: 12 samples, gene counts csv; series itself lists no publication). Single-cell: GSE189903 is a HUMAN liver cancer dataset (34 samples), not the Tsc1-KO model | snRNA and bulk in SRA PRJNA1255232 and PRJNA1330413 (named in text, SRA not opened). Source data xlsx listed | Human: GSE272972 (new RNA-seq, RPTOR/RICTOR CRISPR fibroblasts), GSE102674, GSE136831, GSE135893 (named in text, not opened) |
| Replicate units | n=4 per genotype (WT, Tsc1-KO, Tsc1/Tfeb DKO), 2-month livers (Fig 1C legend). GEO sample titles do not list genotypes (checked), so mapping needs the paper | snRNA: nuclei pooled from 5 control and 5 KPC mice (animal identity lost). Bulk n not stated in the text I read | Primary human fibroblast donors, no animals |
| Size | Small (12-sample count matrix) | About 18,700 nuclei (small) | Not verified |
| Testable claim | Hepatic Tsc1 loss gives TFEB activation and hepatocyte plasticity (Fig 1) | Raptor-deficient muscle loses more mass in tumour-bearing mice (text); tumour raises mTORC1-linked programs by snRNA | RPTOR knockout alters fibroblast identity (text) |
| Status | Citation, licence, bulk GEO verified; single-cell pairing fails | Citation, licence verified; SRA not verified | Citation, licence verified; no animals |
| Concerns | Not Rptor, no matched single-cell. Atf4 regulon genes not seen in the part of the text I read (truncated) | mTORC1 knockout has no sequencing. snRNA pooled across animals, so animal-level replication is impossible. Muscle cachexia model | Human cells, not a mouse tissue |

Other misses: Seq-Scope spatial paper on muscle Tsc1/Depdc5 double KO (JCI Insight 2026, PMC13726413, GEO GSE338936, n=4 vs 4 mice; spatial transcriptomics, not scRNA-seq, no Atf4 regulon genes).

I did not find a study where rapamycin or Rptor loss has both bulk and single-cell counts with identifiable animals. A deliberate GEO search (rapamycin or Rptor with scRNA-seq in mice) is the next step; PubMed text searches returned few results.

## 3. Not verified / could not check

- Licence of Condon 2021 PNAS (PNAS page 403, Europe PMC blank).
- Licence conflict on CMGH 2026: PMC page says CC BY, PubMed copyright tool says "All rights reserved". Check the journal page.
- Per-animal survival or lifespan tables for Statzer 2022 (Source Data xlsx and Supplementary Data 1 not opened) and CMGH survival (figure only, n=10).
- Whether Statzer 2022 contains daf-2 lifespans (text names raga-1, atf-4; daf-2 not named).
- Data sizes for every PRIDE project (record gave no file counts).
- PRIDE PXD053427, PXD057148, PXD050818 were not opened. SRA PRJNA1255232, PRJNA1330413 not opened.
- Condon 2021 PNAS data accession and datasets.
- Whether Atf4 regulon genes (Asns, Psat1, Slc7a5, Gdf15, Fgf21) appear in any recommended paper. None of the text I read named them except SLC7A5 in Hukelmann; the XML fetches were truncated at about 100,000 characters, so some papers were only partly read.
- Individual GEO sample titles (genotype labels) for GSE173799, GSE261899, GSE318879, GSE70925: the GEO brief pages list only sample accessions.
- ILF3 CRISPR screen (Nat Cell Biol 2023, PMID 37037994): not open access (Springer Nature exclusive licence, no PMCID), so excluded.
- Tool limits: PMC pages and the PNAS site intermittently blocked the fetcher; Europe PMC full-text XML worked. Europe PMC search was noisy, so the candidate pool is small and not exhaustive.

## 4. Sources

- https://www.ebi.ac.uk/europepmc/webservices/rest/search (record lookups and searches)
- https://www.ebi.ac.uk/europepmc/webservices/rest/PMC7015237/fullTextXML
- https://www.ebi.ac.uk/europepmc/webservices/rest/PMC13043100/fullTextXML
- https://www.ebi.ac.uk/europepmc/webservices/rest/PMC13626827/fullTextXML
- https://www.ebi.ac.uk/europepmc/webservices/rest/PMC13726413/fullTextXML
- https://www.ebi.ac.uk/europepmc/webservices/rest/PMC4685757/fullTextXML
- https://pmc.ncbi.nlm.nih.gov/articles/PMC13543902/
- https://pmc.ncbi.nlm.nih.gov/articles/PMC8857226/
- https://pmc.ncbi.nlm.nih.gov/articles/PMC12769673/
- https://pmc.ncbi.nlm.nih.gov/articles/PMC11749115/
- https://pmc.ncbi.nlm.nih.gov/articles/PMC13537237/
- https://pubmed.ncbi.nlm.nih.gov/ (via the PubMed tool: PMIDs 42248552, 35181679, 26551880, 33483422, 41339359, 39872503, 31697050, 41591818, 42560776)
- https://www.ebi.ac.uk/pride/ws/archive/v2/projects/PXD061881, PXD013294, PXD002928
- https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE173799, GSE261899, GSE318879, GSE70925, GSE189903
- Project context: docs/PROJECT_PLAN.md (section "Scope, Converging Pilot, and Phasing")

## 5. Round 2 (2026-12-01)

### 5.1 Slot 4: search from the GEO side

Method: NCBI E-utilities query of GEO DataSets (mouse, expression profiling by sequencing, mTOR / Rptor / Tsc1 / Tsc2 / rapamycin / everolimus in the title or text, plus single-cell or single-nucleus). 48 series returned for the narrow query; I read titles, sample counts and sample lists for the ones that looked usable and opened sample pages for the finalists. GEO "brief" pages list only GSM IDs, so group labels come from the E-utilities sample list and from GSM pages.

| Field | A. Tsc2 coordinates neuroprogenitor differentiation (recommended) | B. Choi 2023, intestinal stem cell ageing (alternate) |
|---|---|---|
| Citation | iScience 2023 (Tsc2 loss in V-SVZ neural stem cells) | Aging Cell 2023, "Intestinal stem cell aging at single-cell resolution: transcriptional perturbations alter cell developmental trajectory reversed by gerotherapeutics" |
| PMCID / PMID / DOI | PMC10724693 / 38107199 / 10.1016/j.isci.2023.108442 (verified, Europe PMC ID converter) | PMC10186593 / 36864750 / 10.1111/acel.13802 (verified) |
| Licence | CC BY 4.0 (verified, licence text in the XML permissions) | CC BY 4.0 (verified, XML text) |
| Perturbation | Tsc2 conditional loss in neonatal V-SVZ neural stem cells by electroporation of Cre; mTORC1 hyperactivation; P30 and P60 | In vivo microencapsulated rapamycin (42 ppm in diet, 3 months, from 21 months) and metformin, vs young and old controls |
| Accession | snRNA-seq GEO GSE229549 (verified: 8 samples, 10x matrix/features/barcodes per sample, RAW.tar). Bulk RNA-seq GSE229552 (verified: 6 samples, one xlsx of the bulk transcriptome; cultured primary NSCs). Polysome profiling GSE229276 (named in text) | GEO GSE210669 (verified: 12 samples, one filtered_feature_bc_matrix.h5 per sample) |
| Replicate units | Four mice per genotype (text: N = 8 total). GEO sample titles "1-4 Control scRNA" and "1-4 TSC scRNA". File names carry distinct numeric IDs (GSM7165379 = 2488_WTWT, GSM7165383 = 2476_FLFL), which suggests one animal per library, but the paper and GEO do not say whether libraries were pooled: not verified. Each library was sorted for 100k tdTomato-positive nuclei | Three mice per group, four groups (text). GEO titles M1A to M4C. M1A is "24 months, treatment None", M4C is "5 months". The mapping of letters to individual mice is not in the characteristics fields: not verified |
| Characteristics fields (GSM pages opened) | GSM7165379: tissue brain, genotype "Tsc2 wild". GSM7165383: tissue brain, genotype "Tsc2 mutant/mutant". No animal ID, sex or age | GSM6435265: small intestine, strain CB6F1, age 24 months, male, epithelial cells, treatment None. GSM6435276: same fields, age 5 months. Rapamycin arm sample pages not opened |
| Size | Nuclei number not stated in the text I read: not verified. Four-plus-four 10x libraries, so small | 5,000 to 8,000 cells per sample (text), about 12 samples |
| Animal vs cell comparison | Yes: 4 vs 4 animals with cells nested inside; plus a bulk NSC experiment of the same perturbation | Yes: paper itself plots per-mouse module scores and runs MANOVA treating each mouse as independent (text) |
| Testable claim | Tsc2 loss delays differentiation and retains immature NSC states (abstract) | Rapamycin and metformin reverse ageing-related shifts in the stem cell cluster (title and text) |
| Concerns | Neural tissue, no rapamycin arm. Bulk data come from cultured NSCs, not tissue. snRNA sorted on a reporter, so tissue composition is fixed by the sort | Ageing study. No animal ID. Rapamycin dose in food, so not a mTOR-specific genetic perturbation |

Series examined and rejected (reason from the GEO sample lists): GSE242065 (Tsc2 lung; 12 samples labelled only WT or KD with sorted fraction, text says lung samples pooled, so no animal identity); GSE250508 (Tsc2 in CD11c cells, skin; 2 WT and 2 KO libraries plus 2 10x pools, too few); GSE263009 (sarcoidosis Tsc1/2, 2 samples); GSE328924 (Tsc1 kidney scRNA, 3 samples, no paper); GSE298518 (organoid Torin bulk RNA-seq, not animals); GSE206664 (C9FTD/ALS snRNA, 4 samples, not tested for animal identity).

### 5.2 Licences

CMGH 2026 (PMC13543902), exactly what each source says:
- PMC full-text XML licence block (fetched through Europe PMC): "© 2026 The Author(s)" and "This is an open access article under the CC BY license (http://creativecommons.org/licenses/by/4.0/)." No ali:license_ref element was present in what I read.
- Europe PMC record: licence field "cc by", isOpenAccess Y.
- PubMed copyright line (the round 1 tool): "Copyright © 2026 The Author(s). Published by Elsevier Inc. All rights reserved." The "All rights reserved" phrase is Elsevier boilerplate in the PubMed citation and conflicts with, but does not override, the article's own CC BY statement.
- PMC OA web service (oa.fcgi): HTTP 404 for PMC13543902 and PMC7848693, so no answer from that service.
- Publisher page: not opened.
Verdict: CC BY per the article's own licence block and Europe PMC. The PRIDE records are CC0 (round 1). Verified, with the caveat that the publisher page itself was not opened.

Condon 2021 PNAS (PMC7848693):
- PMC XML licence block: "Published under the PNAS license" with link https://www.pnas.org/site/aboutpnas/licenses.xhtml. This is not a Creative Commons licence.
- Europe PMC: licence field absent, isOpenAccess N, free full text in Europe PMC listed.
- Data accession or screen table: the PMC XML I could retrieve contained only front matter and the abstract (about 17 KB), so there is no Data Availability text or SI list. PNAS site returned 403 earlier. Not verified.
- Note: the abstract states HRI acts through ATF4 to raise Sestrin2 and Redd1; the XML contained ATF4 three times (abstract area) and none of the other ATF4 targets.
Verdict: not CC; do not use without a decision. Data location unknown.

### 5.3 Slot 1: non-ageing organismal paper

Found one that qualifies on the readout and licence.

| Field | Value |
|---|---|
| Citation | Loss of intestinal Akt elicits rapid mortality via intestinal damage which is rescued by mTORC1 activation. Nat Commun 2026 |
| PMCID / PMID / DOI | PMC13690743 / 42918758 / 10.1038/s41467-026-77283-9 (verified, Europe PMC search record) |
| Licence | CC BY 4.0 (verified, text: "licensed under a Creative Commons Attribution 4.0 International License") |
| Perturbation | Adult intestinal Akt1/Akt2 deletion (Villin-CreERT2), rescued by Tsc1 or FoxO1 deletion (mTORC1 activation), phenocopied by Rptor deletion (Fig. 7). No rapamycin |
| Organismal readouts | Kaplan-Meier survival: Fig. 1e n=10, Fig. 3d n=8 (PI3K/Akt inhibitor), Fig. 4d n=16, Fig. 5c n=14 per group, Fig. 6d n=18; body weight Figs. 1c (n=10, 15, 10), 3c, 4c, 5b, 6c; food intake, blood glucose, FITC-dextran permeability. Fig. 7 includes Raptor body weight and n=4 mice per group histology |
| Data | Text: "Source data are provided as a Source Data file". Supplementary Data 1-6 (differential expression tables). Bulk RNA-seq in SRA BioProject PRJNA1467868 (BioProject exists, verified by E-utilities; run list and sample count not opened) |
| Per-animal values | Source Data file not opened, so per-animal survival times or weights are not verified. Figure legends give group n only |
| Testable claim | 100% of Akt-deleted mice die within 7 to 10 days (Fig. 1e); Tsc1 deletion rescues survival (Fig. 6d); Raptor deletion phenocopies the Akt loss (Fig. 7) |
| Size | Not verified. Bulk RNA-seq plus an xlsx Source Data file |
| Status | Citation and licence verified. Per-animal values and SRA run size not verified |
| Concerns | Intestinal damage is a strong, tissue-level phenotype; the bulk RNA-seq is whole tissue. This paper has no ATF4 target genes in its text |

Other non-ageing organismal options seen but not checked: Nat Commun 2022 "Raptor downregulation rescues neuronal phenotypes in mouse models of TSC" (PMC9363483) and Nat Commun 2026 "Acute rapamycin treatment reveals distinct mechanisms of dysfunction in a maternal inflammation mouse model" (PMC13396360); not opened. Statzer 2022 stays as the ageing alternative.

### 5.4 ATF4-target genes in the recommended set

Counts are case-insensitive whole-word matches in the Europe PMC full-text XML (body, legends and back matter, not supplementary files). Deposited results tables were not downloaded, so absence in the text does not mean absence in the data.

| Paper | Atf4 | Asns | Psat1 | Slc7a5 | Gdf15 | Fgf21 | Comment |
|---|---|---|---|---|---|---|---|
| Akt / mTORC1 intestine (slot 1) | 0 | 0 | 0 | 0 | 0 | 0 | none in text; Supplementary Data 1-6 and SRA not checked |
| CMGH 2026 (slot 2) | 0 | 0 | 0 | 0 | 0 | 0 | CHOP appears 24 times; protein table (PXD061881) not checked |
| V-ATPase screen (slot 3) | 2 | 0 | 1 | 0 | 0 | 0 | ISR and serine-synthesis context; gene-level GSE261899 table could contain ASNS, PSAT1 |
| Tsc2 iScience (slot 4) | 2 | 0 | 0 | 0 | 0 | 0 | Atf4 is only in the antibody table (Cat# 11815); GSE229552 xlsx not checked |
| Statzer 2022 (slot 1 alternate) | 33 | 0 | 0 | 0 | 0 | 0 | worm atf-4 is central; mouse gene names do not apply |
| Hukelmann 2016 (reserve) | 0 | 0 | 0 | 2 | 0 | 0 | SLC7A5 with SLC3A2 |
| Life Metab 2024 (screen alternate) | 8 | 0 | 0 | 0 | 0 | 0 | CHOP 46 times |

Result: only the V-ATPase screen and the ageing alternate engage ATF4 directly in the text, and no recommended paper names Gdf15, Fgf21 or Asns. The set is a weak fit for the ATF4 regulon half of the pilot question. Whether these genes are in the deposited tables is the first thing to check once downloads are allowed (the GSE229552 xlsx, GSE261899 gene summary, Supplementary Data 1-6 of the intestine paper, and PXD061881 output).

### 5.5 Round 2 not verified

- Per-animal values in the intestine paper Source Data file and its SRA run list/size.
- Whether GSE229549 libraries are one animal each (suggested by file names only) and the nuclei counts.
- Letter-to-mouse mapping in GSE210669 and the rapamycin-arm GSM characteristics.
- Publisher page licence for CMGH 2026 (XML and Europe PMC agree on CC BY).
- Condon 2021 data accession and SI tables.
- ATF4-target genes in all deposited results tables.
- Raptor-downregulation (PMC9363483) and maternal-inflammation rapamycin (PMC13396360) papers not opened.
- PMC OA web service returned 404, so no answer from that source.
- I did not try to bypass the PNAS and PMC access blocks.

### 5.6 Round 2 sources

- https://eutils.ncbi.nlm.nih.gov/entrez/eutils/ (GEO DataSets esearch/esummary; BioProject esearch; PMC efetch for PMC7848693)
- https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE229549, GSE229552, GSE210669, GSM7165379, GSM7165383, GSM6435265, GSM6435276
- https://www.ebi.ac.uk/europepmc/webservices/rest/ (search records for 42248552 and 33483422; full-text XML for PMC13543902, PMC13690743, PMC10724693, PMC10186593, PMC8857226, PMC12769673, PMC11749115, PMC4685757, PMC13626827)
- https://www.ncbi.nlm.nih.gov/pmc/utils/oa/oa.fcgi (404)
- PubMed ID converter for 38107199, 36864750, 38353578
