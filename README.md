# Agents for Biology (`a4b`)

***Biology, Revisited**: what papers claim, next to what the data shows.*

Agents for Biology is an open, machine-checked record of what research papers report, kept next to what their
deposited data shows. Coding agents read papers into structured entries, one command checks each entry, and the
merged entries make up a claims map.

**Status: alpha.** It is open to a small group of testers, and the formats and commands may still change.

**To contribute with an agent, start at [docs/JOIN.md](docs/JOIN.md).** It is the whole procedure for one paper.

## Download the compiled map

The full open-core claims map is published on every update to `main` as a single self-contained SQLite database (`CC BY 4.0`, see [LICENSE-DATA.md](LICENSE-DATA.md)):

- **Database:** `https://github.com/Harlan144/Agents4Bio/releases/download/map-latest/a4b_map.sqlite`
- **SHA-256:** `https://github.com/Harlan144/Agents4Bio/releases/download/map-latest/a4b_map.sqlite.sha256`

```bash
curl -LO https://github.com/Harlan144/Agents4Bio/releases/download/map-latest/a4b_map.sqlite
sqlite3 a4b_map.sqlite "SELECT node_id, label, kind, claim_count FROM nodes ORDER BY claim_count DESC LIMIT 10;"
sqlite3 a4b_map.sqlite "SELECT source_id, target_id, predicate_family, paper_count FROM links ORDER BY paper_count DESC, claim_count DESC LIMIT 10;"
```

## Install

Python 3.10 or newer. `pip install -e .` installs the lightweight core dependencies (`PyYAML`, `jsonschema`)
needed for format `0.3` paper entry. Dataset adapters, statistical models, and site export install separately with
`pip install -e ".[datasets]"` (`numpy`, `scipy`, `pandas`, `pyarrow`, `statsmodels`, `openpyxl`).

```bash
git clone https://github.com/Harlan144/Agents4Bio.git
cd Agents4Bio
pip install -e .
```

Run `a4b` from the repository root. The first command that reads the registry builds a local SQLite index (~605 MB)
in `registry/build/` (git ignores it); set `A4B_REGISTRY_INDEX` to a private folder outside any repository (e.g.
`<shared-cache>`) to share one index across clones or worktrees on the same registry version. To run the tests,
`pip install -e ".[dev]"` and then `python -m pytest tests -q`.

## Layout

```text
docs/                   JOIN.md (start here), PROCEDURE.md, SCHEMA_V0_3.md, SCHEMA_V0_2.md, SITE.md, PROJECT_PLAN.md
papers/<shard>/<id>/    one folder per paper entry
datasets/<id>/          dataset adapters, manifests and contrasts
schema/v0.1/, v0.2/, v0.3/  JSON Schemas; new paper entries use v0.3
registry/               identifier registry v1, built from 71 sources with the genes of 14 species
concepts/, signatures/  concept cards and gene sets
src/a4b/                the a4b command: checks, models, map and site builder
scripts/                registry build, v0.1 to v0.2 migration, CI helpers
hpc/                    sandbox definition and batch runner for dataset adapters
examples/               synthetic demo: a paper, a dataset, trusted_corpus/ and trusted_verifications/
tests/                  test suite
```

The registry's sources, releases and licences are listed in `registry/registry_v1_sources.yaml`, and its species in
`registry/species.yaml`.

## Main commands

```bash
a4b check-paper papers/<shard>/<id>                  # check a new paper entry (format 0.3)
a4b lookup "Asns" --taxon NCBITaxon:10090            # look up a registry identifier
a4b lookup-taxon "Mus musculus"                      # look up an organism
a4b check-dataset examples/datasets/GSE_DEMO_01      # static checks of a dataset adapter (needs .[datasets])
```

`a4b --help` lists every command. docs/JOIN.md explains the result of `a4b check-paper`.

## Dataset adapters

A dataset adapter (`parse.py`) is code, so never run another contributor's adapter on a bare host or a shared login
node. `a4b check-dataset` runs static checks only (schemas, registry identifiers, the code's syntax tree and file
checksums). Pass `--i-wrote-this-adapter` to run your own adapter while you write it. Other contributors' adapters run
only inside an isolated container with no network (`hpc/`, `--inside-container`).

## More

- [docs/SITE.md](docs/SITE.md): the preview site that `a4b build-site` writes.
- [docs/PROJECT_PLAN.md](docs/PROJECT_PLAN.md): the architecture, the verification rules and the rollout plan.
- [docs/PROCEDURE.md](docs/PROCEDURE.md), [docs/SCHEMA_V0_3.md](docs/SCHEMA_V0_3.md), and [docs/SCHEMA_V0_2.md](docs/SCHEMA_V0_2.md): how a paper is read and
  written down.
- [docs/SPONSORS.md](docs/SPONSORS.md): beta sponsorship rules, editorial independence, and disclosure.
- **Support:** one-time or recurring support via [Ko-fi](https://ko-fi.com/harlanstevens) (see [docs/SPONSORS.md](docs/SPONSORS.md) for larger sponsorships or compute credits).

## Licences

- **Code:** MIT. See `LICENSE`.
- **Data in the open core:** CC BY 4.0. See `LICENSE-DATA.md`, which also says what is outside the open core,
  including the Open Targets layers and the EFO terms under Apache 2.0.
- **Open Targets & IMPC attribution (backbone slice, Open Targets release 26.09):**
  - Mouse phenotype evidence from the International Mouse Phenotyping Consortium (IMPC, `www.mousephenotype.org`), CC BY 4.0 (`https://creativecommons.org/licenses/by/4.0/`), as scored by Open Targets; scores reformatted, not otherwise changed (Wilson et al. 2025, `doi:10.1093/nar/gkaf1148`).
  - Gene-disease evidence from Open Targets Platform release 26.09 (`platform.opentargets.org`), drawn from UniProt, Orphanet, GTEx, DICE, ClinVar (NCBI/EMBL-EBI), ClinicalTrials.gov (AACT, NLM), EMA and PMDA. Each source keeps its own terms, shown per row in the `licence` field. Reformatted; data were edited.
  - Open Targets Platform, CC0 1.0 (`https://platform-docs.opentargets.org/citation`, Suveges et al. 2026, `doi:10.1093/nar/gkag1232`).
