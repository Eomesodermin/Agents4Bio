# KAN-92: Prior art check, INDRA and EMMAA

Checked 2026-12-01 against primary sources (documentation, GitHub master branch, papers). Source versions are the `master` branch and `latest` docs as served on that date; no release was pinned. Section 3 lists what could not be verified.

## 1. Summary (for the project plan)

INDRA and EMMAA are the closest prior art to the claims layer, and neither covers the whole of it. INDRA collects causal statements from reading systems and curated databases, grounds the entities, merges duplicates and scores each assembled statement with a belief value. A statement has typed agents and a list of evidence objects that carry the source sentence and the PubMed ID. The 2023 paper reported about 900,000 unique statements built from about 6.7 million raw ones. Belief estimates whether the extraction is correct. It is not an effect size. EMMAA assembles INDRA statements into models, mainly PySB models of cancer biology, and updates them daily. It tests a model by checking whether a graph path satisfies a test statement. The test statements we found documented came from curated or literature-derived statements (the BEL corpora). We did not find a test that uses an effect size computed from deposited data.

This project's `Claim` overlaps with an INDRA statement. It differs by recording the author's asserted strength and certainty, the backing experiment, the reported statistics and a located quote. `Observation` and `Link` have no counterpart in either tool as far as the sources show. INDRA has no deposited-data effect sizes and no claim-to-data link. EMMAA's tests are statements, not data.

Decision. Import: nothing as claims. INDRA statements can enter later as `Citation`-style prior knowledge, with licences checked first. Align: map the mechanistic predicates (`binds`, `modifies`, `increases`, `decreases`, `localizes_to`, `component_of`) to INDRA types and keep the rest as "no equivalent". Record the INDRA type and grounding as export fields. New here: effect sizes from deposited data, a separately graded claim-to-data link, and author-asserted strength and certainty.

## 2. Details

### 2.1 INDRA

**What it is.** The README calls INDRA an "automated model assembly system" that collects causal assertions from natural language processing systems and structured databases, stores them as INDRA Statements, and assembles them into models. It was built for molecular systems biology and later generalised to other domains (README). Licence: BSD 2-Clause, "Copyright (c) 2025, INDRA Developers" (LICENSE on master).

**What a statement is.** The `statements.py` module docstring reads "Statements represent mechanistic relationships between biological agents." A statement is a typed relation between Agents. Its constructor takes `evidence`, `supports` and `supported_by`. The code sets `belief = 1` at creation, and the belief engine overwrites it later.

**Statement types** (from `statements.py` constructors and the docs index):
- Modification family: `Modification(enz, sub, residue, position)`, with add/remove pairs for phosphorylation, ubiquitination, sumoylation, hydroxylation, acetylation, glycosylation, farnesylation, geranylgeranylation, palmitoylation, myristoylation, ribosylation and methylation. `SelfModification(enz, residue, position)` covers `Autophosphorylation` and `Transphosphorylation`.
- Activity regulation: `Activation(subj, obj, obj_activity)`, `Inhibition(subj, obj, obj_activity)` (and `GtpActivation`).
- Amount regulation: `IncreaseAmount(subj, obj)`, `DecreaseAmount(subj, obj)`.
- Other: `ActiveForm`, `HasActivity`, `Gef`, `Gap`, `Complex(members)`, `Translocation(agent, from_location, to_location)`, `Conversion(subj, obj_from, obj_to)`.
- Open-domain: `Influence(subj, obj)`, `Event(concept, delta, context)`, `Migration`.
- `Unresolved` is a placeholder for an unresolved uuid.
- The paper says the readers produced 31 statement types in total (Table EV1). I did not open that table.

**Agents.** Constructor fields in the docs: `name`, `mods`, `activity`, `bound_conditions`, `mutations`, `location`, `db_refs`. Open-domain statements use a `Concept` as the argument.

**Evidence.** `Evidence(source_api, source_id, pmid, text, annotations, epistemics, context, text_refs)` plus computed `source_hash` and `stmt_tag` (evidence.py). `source_api` names the reader or database (for example "trips", "biopax", "bel"). `text` is the supporting sentence. `annotations` holds extras such as species or cell line. `epistemics` is a free dict. `context` is an optional `BioContext` with location, cell_line, cell_type, organ, disease and species.

**Docs and code, epistemics.** The docs describe `epistemics` as "a dictionary describing various forms of epistemic certainty" and list no keys. The code in evidence.py stores and serialises the dict and does not interpret any key. The belief code in `indra/belief/__init__.py` does read a `negated` flag. The paper says hypothesis-marked statements were filtered out ("we removed Statements that were supported by mentions indicative of a hypothesis rather than an assertion"). The key names for hypothesis and direct are not in what I read.

**Docs and code, Association.** The docs page lists `Association` under the open-domain group as "Events associated with each other, without a causal link". `statements.py` defines `Association(members, evidence)` as a subclass of `Complex` that requires exactly 2 members. I could not tell whether both exist or the docs are stale. Not resolved.

**Where statements come from.**
- Reading systems (README list): TRIPS/DRUM, REACH, Sparser, Eidos, TEES, MedScan, RLIMS-P, ISI/AMR, Geneways, GNBR, SemRep, textToKnowledgeGraph.
- Curated databases (README list): PathwayCommons/BioPAX, BEL Large Corpus, SIGNOR, BioGRID, HPRD, TRRUST, Phospho.ELM, VirHostNet, CTD, DrugBank, OmniPath, DGI, CRoG, CREEDS, UbiBrowser, ACSN, WormBase, Target Affinity Spectrum.
- Custom stores: NDEx/CX, INDRA DB, Hypothes.is, Biofactoid, MINERVA.
- 2023 paper: six readers over 567,507 articles gave about 5.9 million raw statements. Structured sources added about 0.73 million, for about 6.7 million. Filtering and normalisation left about 2.9 million. Deduplication left about 0.9 million, with about 3 mentions per statement on average.
- INDRA DB (README of `indra_db`): REACH and Sparser run daily on all content. About 19 million abstracts, about 2.7 million PMC full texts and about 0.7 million Elsevier full texts ("requires special access"), plus about 15 database sources. The UI and REST service are at db.indra.bio.

**Grounding.** Entities are mapped with a grounding map, the Adeft and Gilda disambiguation systems and a cross-reference ontology. In the paper, ungrounded agents (38% of statements) were removed. About 1% of statements with non-canonical sequence positions were filtered out.

**Deduplication and assembly.** From the `Preassembler` source:
- `combine_duplicates` groups statements by `matches_key()` and keeps the first copy of each group. Evidence is merged, and evidence already seen (by evidence key plus raw agent text and grounding) is skipped.
- `combine_related` finds refinement pairs, using `OntologyRefinementFilter` then a confirmation step (`refinement_of`). The more specific statement goes in the `supports` list of the general one, and the general one in `supported_by`. Only statements with no `supports` entries are returned as top level.
- The refinement hierarchies are FamPlex (proteins and families), ChEBI, GO, PTM and location hierarchies (paper). In the paper, 38% of statements refine at least one other statement.

**Belief.** Belief is a probability that the statement is correct, computed from its evidence.
- `SimpleScorer` multiplies, across unique sources, `(systematic + product of random errors)` and takes belief as 1 minus the result. Per-source priors are in `resources/default_belief_probs.json`. Examples: reach rand 0.3 and syst 0.05; biopax rand 0.2 and syst 0.01; bel rand 0.1 and syst 0.01.
- Negated evidence lowers belief only if the positive evidence holds: final score `pp * (1 - np)`.
- `BayesianScorer` estimates the error rates from counts with a fixed syst of 0.05.
- Hierarchy belief pools non-negated evidence from the more specific statements.
- Paper: a curated corpus of 1,800 statements (6,022 mentions) was about 73% correct. A random forest over mention counts, refinements and database overlap gave AUPRC 0.942. The authors note reader errors are not independent and systematic errors persist, with one example of Sparser extracting "MAOA binds MAOB" from 10 publications, all wrong.

**Relation to data.** The paper used the Cancer Dependency Map to provide explanations for gene dependency correlations. This is a use of INDRA statements to explain data. It is not a record of effect sizes inside INDRA.

### 2.2 EMMAA

**What it is.** "Ecosystem of Machine-maintained Models with Automated Analysis". It keeps models current through automated reading, assembly and model generation. Dashboard at emmaa.indra.bio, code at gyorilab/emmaa. Licence: BSD 2-Clause ("Copyright (c) 2018, EMMAA developers, Harvard Medical School"). Funding is the DARPA ASKE programme (README).

**What a model is.** A model is an assembled set of INDRA statements for a defined scope. The architecture docs describe six cancer types (AML, BRCA, LUAD, PAAD, PRAD, SKCM). Each starts from genes mutated in TCGA studies (via cBioPortal), is expanded by heat diffusion on a background network, and then pulls INDRA DB statements for those entities. The only model type the docs name is PySB. Model-checking network types in the config docs: `pysb`, `pybel`, `signed_graph`, `unsigned_graph`, `dynamic`. The `model_tests.py` source says no checker exists for `dynamic` and that type is used for simulation.

**Statement source and update.** PubMed is searched with the model's terms. Papers are read with REACH and Sparser, and a daily INDRA DB job now does the reading. The config accepts readers `indra_db_pmid`, `indra_db_doi`, `elsevier_eidos` and `aws`, and sources `pubmed`, `biorxiv` and `elsevier`.

**Assembly steps** (`assembly.rst`): filter hypotheses; map grounding and sequences; drop ungrounded statements; preassemble exact and partial redundancy; compute belief; apply a belief threshold; filter subsumed statements; optionally filter indirect mechanisms. Statements below the threshold stay in the raw store.

**How a model is tested.**
- A test is an `EmmaaTest`. The one concrete class is `StatementCheckingTest`, which wraps a single INDRA statement.
- Docs (`analysis.rst`): tests are "observational Statements that relate a perturbation to a potentially indirect downstream readout". Example given: "treatment with Vemurafenib leads to decreased phosphorylation of MAPK1".
- Sources of test statements (`analysis.rst`): INDRA statements from human-curated databases or literature extractions. The proof of concept used the BEL Small Corpus. Collecting observations directly from the literature is listed as future work. Config examples of test corpora: `covid19_curated_tests`, `covid19_mitre_tests`, `large_corpus_tests`. The docs do not list which corpora exist.
- Applicability: a `TestConnector` decides whether a test applies to a model. `ScopeTestConnector` requires the perturbation and the readout to be in the model. `RefinementTestConnector` checks whether the test entities or their refinements are in the model. The default connector is `refinement`.
- Execution: the model is assembled to the chosen type, and the model checker searches for a path satisfying the statement. For PySB the docs describe export to Kappa and a signed, directed influence map. Defaults are `max_path_length` 5 and `max_paths` 1.
- Result: pass when a matching path exists. Otherwise one of 12 result codes explains the failure (for example `NO_PATHS_FOUND`, `SUBJECT_NOT_FOUND`, `MAX_PATH_LENGTH_EXCEEDED`, `STATEMENT_TYPE_NOT_HANDLED`). The dashboard shows each test as a tick or a cross with a plain-English explanation.
- Queries: users can also run and register path, open-search, dynamic and intervention queries (config docs, architecture page).
- The architecture page says models are "tested against experimental observations (also automatically gathered and associated with models)". The test sources the docs name are curated or literature-derived statements. I did not find a documented test corpus built from deposited-data effect sizes. See section 3.

**Docs and code.** `analysis.rst` says tests are run on the PySB to Kappa influence map. `model_tests.py` and the config docs show the same checker interface works for pybel, signed and unsigned graph models as well. The docs are older than the code on this point. A typo in `analysis.rst` ("assumed to to satisfy the test" where "not satisfy" is meant) is a docs error, not a design difference.

### 2.3 Field-by-field comparison

| Project record and field | Closest INDRA or EMMAA element | Match |
|---|---|---|
| `Claim.claim_id` | Statement `uuid`; `matches_key` and hash for identity | Different. INDRA identity is content-based, ours is a stable ID per paper. |
| `subject`, `object` (typed, with ontology ID) | `Agent` (`name`, `db_refs`, `mods`, `mutations`, `location`) or `Concept` | Partial. Ours allow non-molecular types (perturbation, trait) in the schema; INDRA agents are molecular, with `Concept` for open-domain use. |
| `predicate` (22 values) | Statement class | Partial. See 2.4. |
| `direction` (`increase`, `decrease`, `null`, `bidirectional`, `present`) | Encoded in the class (Activation vs Inhibition); `Event.delta` for open-domain | Different. INDRA has no separate null or bidirectional value. |
| `magnitude` | `Event.delta` (open-domain only; contents not verified) | Mostly none. |
| `context_id` and `Context` record (taxon, anatomy, cell type, disease, etc.) | `Evidence.context` (`BioContext`) and `Evidence.annotations` | Partial. INDRA context attaches to evidence and is free-form; ours is a first-class record. |
| `qualifiers` | `residue`, `position`, `obj_activity`, `bound_conditions`, `mods` | Partial. INDRA qualifiers are typed and mechanistic. |
| `claim_type` (quantitative, qualitative, interpretation, hypothesis, method) | `epistemics` (free dict); hypothesis statements filtered at assembly | Weak. |
| `asserted_strength` (causal, associational, descriptive) | None found. `Association` vs the causal types is the nearest | No equivalent field. |
| `author_certainty` (demonstrated, suggested, speculated) | `epistemics` negated and hypothesis flags (hypothesis key not verified) | Partial. |
| `backed_by` (experiment ID) | None. `Evidence` points to a paper (`pmid`, `text_refs`) and a sentence, not an experiment | No equivalent. |
| `reported_stats` | None found in the `Evidence` fields | No equivalent. |
| `locator` (section, figure, quote, hash, anchor) | `Evidence.text`, `pmid`, `text_refs` | Partial. INDRA keeps the sentence. It has no section or figure field. Ours adds a hash and anchor for closed access. |
| Belief or confidence | `Statement.belief` (probability the extraction is correct, from source priors) | Different. Ours has no belief. We grade verification state, and links separately. |
| Deduplication | `combine_duplicates` by `matches_key`; `supports` and `supported_by` for refinement | We send restated prior work to `Citation` records instead of merging. |
| `Observation` (effect, SE, z_stat, n_eff, coverage mask) | None. EMMAA tests are statements, with outcome path found or not | No equivalent as far as I found. |
| `Link` (`link_status`, variable, context and modality match) | EMMAA test connectors (`ScopeTestConnector`, `RefinementTestConnector`) decide applicability by entity overlap. The result is pass or a failure code | Partial analogue for applicability only. No graded status and no match rubric. |

### 2.4 Draft predicate mapping

This is a judgement draft, not a verified equivalence. INDRA types are those listed in 2.1.

| Predicate | Closest INDRA type | Note |
|---|---|---|
| `increases` | `Activation` or `IncreaseAmount`; `Influence` (positive) for non-molecular objects | Choose by the object: activity vs amount. |
| `decreases` | `Inhibition` or `DecreaseAmount`; `Influence` (negative) | As above. |
| `required_for` | No equivalent | |
| `sufficient_for` | No equivalent | |
| `no_effect_on` | No statement type. A negated evidence flag on `Activation` or `IncreaseAmount` is the nearest | `negated` is an evidence flag, not a type. |
| `positively_associated_with` | `Association` (unsigned) | Sign is lost. `Association` constructor differs between docs and code (2.1). |
| `negatively_associated_with` | `Association` (unsigned) | Sign is lost. |
| `differs_between` | No equivalent | |
| `not_associated_with` | No equivalent | |
| `binds` | `Complex` | |
| `modifies` | `Modification` subtypes (Phosphorylation and others) | Needs the modification type in `qualifiers`. |
| `localizes_to` | `Translocation` (`to_location`) | Partial. Translocation is a movement, not a state. The `Agent.location` field holds a state. |
| `marker_of` | No equivalent | |
| `expressed_in` | No equivalent | `IncreaseAmount` is a regulated amount, not presence. |
| `component_of` | `Complex` | Partial. Covers complexes only. |
| `predicts` | No equivalent | |
| `mediates` | No equivalent | INDRA statements have one subject and one object. |
| `moderates` | No equivalent | |
| `under_selection_in` | No equivalent | |
| `conserved_across` | No equivalent | |
| `gained_in` | No equivalent | |
| `lost_in` | No equivalent | |

Result: 6 predicates map directly or partly to a mechanistic INDRA type (`increases`, `decreases`, `binds`, `modifies`, `localizes_to`, `component_of`), 2 map to the unsigned `Association`, and 14 have no equivalent.

### 2.5 Decision

**Import.**
- Do not import INDRA statements as `Claim` records. They carry no experiment link, no figure locator and no reported statistics, and the plan sends restated prior work to `Citation` anyway.
- Possible later use: INDRA statements and their evidence as prior-knowledge `Citation`-type records. This needs a licence check first.
- Licences found: INDRA code BSD 2-Clause. EMMAA code BSD 2-Clause. `indra_db` code GPL-3.0. The licence of the statement and evidence content served from db.indra.bio is not stated in anything I read. The licences of the underlying databases (SIGNOR, Pathway Commons, BEL, DrugBank and others) were not checked. Evidence sentences come from publications and may be copyrighted. Follow the project's own rule for closed access: store a sentence hash and a short anchor, not the sentence.
- Grounding: we can reuse INDRA's approach and sources (Gilda, FamPlex, ChEBI, GO), but I did not check Gilda's or FamPlex's licences. The project already grounds to registry IDs, so I would add INDRA's `db_refs` as optional cross-references and not depend on it.

**Align.**
- Add an optional export field `indra_type` per claim, using the table in 2.4. Keep "no equivalent" for 14 of 22 predicates. Do not narrow the predicate list to fit INDRA.
- Keep direction separate. INDRA folds sign into the class, so the export must combine `predicate` and `direction` (for example `increases` with direction `increase` gives `Activation`; `no_effect_on` has no export).

**New here.** Stated only where the sources I read support it.
- Effect sizes (`Observation`) computed from deposited data, with standard errors, z-statistics and coverage masks. I found no such record in INDRA or EMMAA.
- A separately graded `Link` between a claim and a contrast. EMMAA applies a test to a model by entity overlap and returns pass or a failure code. I found no graded status or match rubric.
- Author-asserted strength and certainty, the backing experiment and reported statistics on each claim.
- Belief in INDRA estimates extraction correctness from sources and mention counts. The project's grading is of verification state and of the claim-to-data link. These answer different questions.
- Caveat. EMMAA's architecture page says models are tested against "experimental observations". I could not find in the docs I read how those are produced beyond curated and literature statements. I have not checked the EMMAA code for dataset-derived tests.

## 3. Not verified

- Whether the `Association` class in INDRA is a two-member `Complex` subclass (code) or an Event-based statement (docs page). Not resolved.
- The key names inside `Evidence.epistemics` for hypothesis and direct. Only `negated` was seen, in belief code.
- What `Event.delta` can hold (magnitude or polarity only). Not read.
- The 31 statement types in the paper's Table EV1. Not opened.
- The INDRA DB content licence, terms of use and whether evidence text is withheld for copyrighted full text. Neither the REST docs nor the `indra_db` README says.
- Licences of Gilda, Adeft, FamPlex, the REACH and Sparser readers, and the curated databases INDRA imports.
- The paper's data availability and INDRA DB sections: the second half of the PMC text was read only to about 200,000 characters of 222,627. The Zenodo benchmark and curation corpora carry no stated licence in the text I read.
- Whether EMMAA has any test built from deposited-data effect sizes. The docs name only curated and literature-derived corpora. The EMMAA code and all test corpora on S3 were not enumerated.
- The `make_links` testing option in the config docs: no description found.
- The EMMAA paper or preprint, if one exists. I used the docs and code only.
- Current status of the deployed dashboard and DB (running, number of models, sizes today). Not checked.
- The `docs` and `master` branches were not pinned to a release, so details may change.

## 4. Sources

- https://indra.readthedocs.io/en/latest/modules/statements.html
- https://indra.readthedocs.io/en/latest/modules/belief/index.html
- https://indra.readthedocs.io/en/latest/modules/belief/belief_engine.html
- https://indra.readthedocs.io/en/latest/modules/preassembler/index.html
- https://indra.readthedocs.io/en/latest/modules/sources/indra_db_rest/index.html
- https://raw.githubusercontent.com/gyorilab/indra/master/README.md
- https://raw.githubusercontent.com/gyorilab/indra/master/LICENSE
- https://raw.githubusercontent.com/gyorilab/indra/master/indra/statements/statements.py
- https://raw.githubusercontent.com/gyorilab/indra/master/indra/statements/evidence.py
- https://raw.githubusercontent.com/gyorilab/indra/master/indra/belief/__init__.py
- https://raw.githubusercontent.com/gyorilab/indra/master/indra/preassembler/__init__.py
- https://raw.githubusercontent.com/gyorilab/indra/master/indra/resources/default_belief_probs.json
- https://raw.githubusercontent.com/gyorilab/indra/master/indra/sources/indra_db_rest/api.py
- https://raw.githubusercontent.com/gyorilab/indra/master/doc/modules/statements.rst
- https://github.com/gyorilab/indra_db
- https://pmc.ncbi.nlm.nih.gov/articles/PMC10167483 (Bachman, Gyori, Sorger 2023, Mol Syst Biol, doi 10.15252/msb.202211325)
- https://github.com/gyorilab/emmaa
- https://raw.githubusercontent.com/gyorilab/emmaa/master/README.md
- https://raw.githubusercontent.com/gyorilab/emmaa/master/LICENSE
- https://raw.githubusercontent.com/gyorilab/emmaa/master/emmaa/model_tests.py
- https://raw.githubusercontent.com/gyorilab/emmaa/master/doc/architecture/index.rst
- https://raw.githubusercontent.com/gyorilab/emmaa/master/doc/architecture/analysis.rst
- https://raw.githubusercontent.com/gyorilab/emmaa/master/doc/architecture/assembly.rst
- https://raw.githubusercontent.com/gyorilab/emmaa/master/doc/model_config.rst
- https://emmaa.readthedocs.io/en/latest/
- https://emmaa.readthedocs.io/en/latest/modules/model_tests.html
- https://emmaa.readthedocs.io/en/1.16.0/
- https://emmaa.readthedocs.io/en/1.16.0/architecture/index.html
- Project files read: `docs/PROJECT_PLAN.md`, `schema/v0.1/claims.schema.json`, `papers/PMC_DEMO/PMC0000001/claims.yaml`
