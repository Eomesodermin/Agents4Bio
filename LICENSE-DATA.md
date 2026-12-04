# Data licence

The data in this repository's open core is licensed under the Creative Commons Attribution 4.0 International licence (CC BY 4.0): https://creativecommons.org/licenses/by/4.0/

The code is licensed separately under the MIT licence. See `LICENSE`.

## What the open core covers

- Records written for this project: papers' metadata, experiments, claims, links, dataset manifests, contrasts, and the observations computed from them.
- The registry snapshot in `registry/`. It is built from third-party sources, each under its own terms. Their releases and licences are listed in `registry/registry_v1_sources.yaml`, and their attribution requirements continue to apply.

## What it does not cover

- Paper text. The project does not store or redistribute it.
- Imported sources under share-alike or non-commercial terms. These are kept in separate, labelled layers, each under its source's own licence, and are not merged into the open core.
- Third-party data that a dataset adapter reads. It stays under the terms of the repository it was deposited in.
- Data imported from Open Targets. The platform's own scores are CC0 1.0, but each evidence source keeps its own
  licence. `src/a4b/open_targets_sources.tsv` puts each source in a layer: `open_core`, `share_alike`, `restricted`
  (for example, no commercial use) or `unreviewed` (licence not yet read). Only `open_core` rows belong to the open
  core. The small Open Targets extracts in `tests/fixtures/kan123_open_targets_raw/` are test fixtures and stay under
  each source's own terms.

## Experimental Factor Ontology (Apache 2.0)

The registry in `registry/` holds a selection of assay terms from the Experimental Factor Ontology (EFO), release
v3.96.0 (https://www.ebi.ac.uk/efo/), converted to this project's format. EFO is licensed under the Apache License,
Version 2.0 (https://www.apache.org/licenses/LICENSE-2.0). Those terms are distributed under that licence, not CC BY
4.0.

## Attribution

Cite the project and, where a record comes from an imported source, that source and its release.
