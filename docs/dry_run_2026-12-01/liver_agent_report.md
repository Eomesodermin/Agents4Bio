# DRYRUN_REPORT: PMC13543902 (mTORC1 loss in PiZ AATD liver disease)

Environment: `a4b` run as `PYTHONPATH=src <conda-env>/bin/python -m a4b.cli ...` from the worktree. Branch `dryrun-liver`, nothing pushed.

## 1. What I did
1. Read `docs/JOIN.md` (the only briefing), README, `schema/v0.1/*.json`, the demo paper (`papers/PMC_DEMO/PMC0000001`), demo dataset (`datasets/GSE_DEMO_01`), and the checker source (`src/a4b/checker.py`, `grounding.py`, `sdk.py`) to learn what is enforced.
2. Read `trusted_corpus/PMC13543902.txt`; found the Data Availability line (PXD061881 bulk/serum, PXD053427 spatial) and the preprocessing text for bulk proteomics (6797 proteins after filtering, QRILC imputation, median centering, DirectLFQ).
3. Ran `a4b lookup` for about 25 genes/terms. Only Rptor, Glul, Alb, Cyp2e1, Cps1, Ttr and Serpina1a (mouse) resolve; Mtor, Rictor, Ddit3, Otc, Arg1, Afp, Becn1, Atg7 and all assay/disease terms needed here (qPCR, immunofluorescence, ammonia, AATD) do not. They went in as `UNRESOLVED:<raw string>`.
4. Wrote `papers/PMC13543/PMC13543902/{paper,experiments,claims}.yaml`: 6 contexts, 11 experiments, 15 claims, each with a verbatim quote. `a4b check-paper` passed on first run.
5. Queried PRIDE REST (`https://www.ebi.ac.uk/pride/ws/archive/v2/projects/PXD061881` and `/files`, by accession only) to list the deposit (266 files). Downloaded only the three small metadata files into `raw_cache/PXD061881/`.
6. Wrote a draft dataset `datasets/PXD061881_BULK_LIVER/` (manifest, parse.py, one contrast, `fixtures/sample_sheet.tsv` built from the PRIDE experimental design template). The bulk protein table could not be obtained (section 5, blocker 1), so `check-dataset` fails on a missing source.
7. Wrote `links.yaml` (6 links, all `proposed` except one `proxy_only`) pointing at the draft contrast; `check-paper` still passes.
8. Commits: `8cf5fe3` (paper entry), plus a second commit for links, draft adapter, and this report.

## 2. Claims
15 claims extracted (all from this paper's own experiments, none from cited background). Examples in plain words:
- c04: Hepatocyte Raptor loss in PiZ mice gave 60% mortality by 10 weeks (Fig 4C); no deaths in other genotypes.
- c06: In bulk liver proteomics, PiZ-Raptor-KO livers had 519 proteins up and 992 down versus all control groups (Fig 10D, FDR<0.05).
- c05: Knocking out CHOP did not rescue liver enzymes, histology or survival of PiZ-Raptor-KO mice (Fig 7); recorded as a null result.
Others cover mTOR KO liver injury (c01), Rictor KO no effect (c02), OTC/BECN1/ATG7/LAMP2 changes (c07-c10), loss of zonation (c11), GS-positive cell loss (c12), hyperammonemia (c13), SERPINA1 transgene decrease (c14), serum proteome (c15).

Final paper check, exact output:
```
{
  "passed": true,
  "hard_errors": [],
  "soft_flags": [],
  "info": {
    "n_claims": 15
  }
}
```
No `reported_stats` were filled (the text gives counts and "P <= .05" only, no test statistics), so statcheck/GRIM had nothing to test.

## 3. Data files found
PXD061881 (PRIDE, bulk liver + serum, 266 files; all listed via PRIDE API):
| File | Format | Size | Downloaded |
|---|---|---|---|
| MaxQuant_bulk.zip | MaxQuant search output archive | 7,990,131,754 B (7.99 GB) | NO (over 200 MB cap) |
| MaxQuant_serum.zip | MaxQuant search output archive | 882,497,221 B | NO (over cap) |
| uniprotkb_taxonomy_id_10090_..._human_Z-AAT.fasta | FASTA | 11,841,070 B | no (not needed) |
| experimentalDesignTemplate_bulk.txt | TSV | 8,030 B | yes, `raw_cache/PXD061881/` |
| experimentalDesignTemplate_serum.txt | TSV | 4,480 B | yes |
| PXD061881_community_annotated.sdrf.tsv | SDRF TSV | 178,900 B | yes |
| about 100 bulk liver `.raw` fraction files (20 animals x 8 fractions, ~0.9-1.4 GB each) and 80 serum `.raw` (~0.27-0.33 GB each) | Thermo RAW | see PRIDE | NO (raw mass-spec banned) |

There is no processed protein-level table (no standalone proteinGroups, Perseus or supplementary table) in the deposit; the only protein tables are inside the zips.
PXD053427 (spatial): not queried (not asked for, and Deep Visual Proteomics is a different modality). Reviewer token in the paper text was not used.
Paper supplementary tables: Supp Table 1 (serum proteomics), Supp Table 2 (metabolites), 3 (primers), 4 (antibodies). None is a bulk liver table. I did not fetch them (Elsevier-hosted).

## 4. Adapter
Built (draft, committed): `datasets/PXD061881_BULK_LIVER/` with
- `contrasts/piz_raptor_ko_vs_piz_cre_liver.yaml`: two_group, `genotype` PiZ_RaptorKO (case) vs PiZ_Cre (reference), unit animal, n=5 vs 5, target Rptor (ENSMUSG00000025583), kind knockout, test `welch_t`.
- `parse.py`: reads `sample_sheet.tsv` and `bulk_liver_protein_lfq.tsv` via `sdk.read_tsv`, maps `gene_symbol` with `sdk.map_features`.
- `fixtures/sample_sheet.tsv` (20 animals: Cre, RaptorKO, PiZ_Cre, PiZ_RaptorKO x 5), real sha256 pinned.
- `manifest.yaml`: the protein-table source has a placeholder sha256 of 64 zeros and `bytes: 0`, because the file does not exist. This is deliberate and must not be read as a pinned file.

Final dataset check output (both `--static-only` and `--i-wrote-this-adapter` give the same error; second shown):
```
{
  "passed": false,
  "hard_errors": [
    "Missing source input file: bulk_liver_protein_lfq.tsv"
  ],
  "soft_flags": [],
  "info": {
    "mode": "failed_pre_exec"
  }
}
```
Models produced no numbers (adapter never ran, `run-dataset` not attempted).
Comparison chosen: PiZ-RaptorKO vs PiZ Cre+ (Fig 10D, 11B). See section 7 for why.

## 5. Where I got stuck
1. **No obtainable protein table.** Tried: PRIDE file listing (all 266 files), Europe PMC supplementary endpoint (returned a figure-image zip only; I aborted it and deleted the partial file from scratch space). Missing piece: the processed protein-level table exists only inside `MaxQuant_bulk.zip`, 7.99 GB, and the rules cap files at 200 MB and forbid raw MS. I did not use HTTP range requests to extract one member from the zip, since that would be working around the cap. Would have unblocked: permission to fetch a single zip member (proteinGroups.txt) by range request, a tool in `a4b` for that, or the authors depositing a protein-level table.
2. **Registry too small for proteomics.** `sdk.map_features` only maps symbols present in `registry/seed_terms.yaml` (about 50 mouse genes). A 6797-protein table would drop nearly every feature at mapping, with no exclusions written, which conflicts with the "counted, named, written out" rule. Of the genes the claims name, only Rptor and Glul resolve; Mtor, Rictor, Ddit3, Otc, Becn1, Atg7, Lamp2 do not. Would have unblocked: a UniProt/gene-symbol-to-Ensembl mapping file or a registry build step for contributors, and `map_features` returning/recording the dropped list.
3. **Human transgene vs mouse registry.** `lookup Serpina1` returns the mouse gene Serpina1a (ENSMUSG00000066366), but the PiZ transgene is human SERPINA1 (not in the registry). I used `UNRESOLVED:` for it instead of the mouse ID. Also the contributor cannot add registry terms.
4. **Sample sheet columns not defined by the demo for proteomics.** `sex` is absent from the PRIDE SDRF and the paper says only "sex-matched", so I could not provide it and the mandatory Xist/Ddx3y check cannot run.
5. Spatial proteomics (PXD053427) not attempted: out of the asked scope and not a bulk comparison.

## 6. Instructions that were unclear, missing or wrong
- JOIN.md does not say how to name the `papers/<shard>/` folder; the demo uses `PMC_DEMO/PMC0000001`.
- JOIN.md says to use `a4b ...` but the command is not installed here (handled by the instruction I was given; a contributor without that note would be stuck, README says `pip install -e .`).
- JOIN.md does not say where to get data, how to download, what size is acceptable, or how to turn a PRIDE deposit into the TSV the adapter expects. `map_features`/`read_tsv` imply a gene-by-sample table with a `gene_symbol` column, but this is only visible in the demo parse.py.
- No guidance for `declared_scale` of proteomics (log2_intensity exists in the enum, but the checker only validates `raw_counts`; model `hurdle_proteomics` exists in the contrast schema but is not described). Paper data are already log2, QRILC-imputed and median-centred, so the hurdle (detected/not detected) model cannot be applied faithfully to such a table.
- JOIN.md and the schema do not say how to record claims that are group-level counts ("519 up, 992 down"), "null" claims, or multi-object sentences (I split the BECN1/ATG7/LAMP2 sentence into three claims sharing one quote).
- The docs do not say what `object.type` values are allowed or what `subject` should look like for a genotype that is a combination (PiZ + Raptor KO). I put the background in `qualifiers`.
- Schema comment mismatch: `experiments.reported_n` accepts integer or string, but the demo shows only integers; I used strings like "5-8".
- No instruction for how many claims to extract or which to prioritise.
- `check-paper` would accept `UNRESOLVED:` for nearly every field, so a passing check says little about identifier quality (all 6 contexts' disease terms, 5 of 11 experiment assays, 13 of 15 claim objects and 3 of 15 perturbation targets are UNRESOLVED).
- Link `variable_match`/`context_match` rubric is described in JOIN.md only as "proxy_only for whole tissue or cross-modality"; the correct choice for "all controls vs one control" (c06) is not covered.

## 7. Choices I had to guess
- Shard folder `papers/PMC13543/` (first 5 digits of the PMC number). Dataset ID `PXD061881_BULK_LIVER`; contrast ID `...piz_raptor_ko_vs_piz_cre_liver`.
- Comparison: the paper states "Compared with all control groups, 519 up, 992 down" (text) and Fig 10D compares PiZ-Raptor-KO with PiZ Cre+. The contrast schema offers two_group or multi_level; I took the two-group PiZ vs PiZ-Raptor-KO contrast because it isolates Raptor loss in the disease background. Pooling the three controls was the alternative.
- Group mapping from MaxQuant experiment names: `AAT#` = PiZ Cre+, `Rptor_AAT#` = PiZ RaptorKO, `Cre#` = Cre+, `Rptor#` = RaptorKO. Inferred from names and legends, not confirmed.
- Sex set to `mixed` ("sex-matched" in text); age 2 months (text says 8 weeks).
- Context anatomy for serum: UBERON:0000178 (blood) as the closest registry term (no serum term; plasma is not serum).
- PMID 42248552 taken from the header string of the corpus file.
- Assay IDs: OBI:0000615 for proteomics, OBI:0000616 for immunoblot/Fig 5D-E (the locator also includes qPCR panel D; slight mismatch), OBI:0002186 for survival. Others UNRESOLVED.
- Claim 04 coded as predicate `decreases` on lifespan UPHENO:0001001 even though the paper says "mortality"; the sample sizes for Fig 4A come as "5-8".
- Designs: all `controlled_laboratory_experiment`, `reported_unit` animal.
- `link_status`: `proposed` for the bulk-proteomics links, `proxy_only` for the GS claim (immunofluorescence vs bulk protein).
- Gene `Glul` used for glutamine synthetase (GS); no registry entry for protein, so gene ID was used for the object.
