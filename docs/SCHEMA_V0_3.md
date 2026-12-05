# Schema v0.3 (`method_performance` claims)

Format `0.3` extends format `0.2` (`docs/SCHEMA_V0_2.md`) with first-class `method_performance` claims alongside biological claims, while keeping every existing `0.2` biological field unchanged. Untouched stored `0.2` entries remain readable via the lossless in-memory upgrader `a4b.schema_v02.upgrade_v02_to_v03`.

## What changed from 0.2

1. **`schema_version: "0.3"`** on `paper.yaml`, `experiments.yaml`, `claims.yaml` (and optional `links.yaml`). Mixed `0.2`/`0.3` files inside one paper folder are refused.
2. **`method` participant shape** restricted strictly to `method_performance` claims (`$defs/method_participant` in `schema/v0.3/claims.schema.json`; never allowed in biological claims or `task.target_entity`):
   - `label`: required non-empty single-line free-text string (`1..200` chars).
   - `version`: optional non-empty single-line free-text string (`1..100` chars).
   - `id`: optional (omitted by contributors; no registry lookup required; reserved for post-processing taxonomy normalization).
3. **`claim_kind` discriminator** on each item in `claims.yaml -> claims[]`:
   - `"biological"` (default when omitted in `0.3`, and injected in memory by `upgrade_v02_to_v03`): exact existing `0.2` biological claim schema.
   - `"method_performance"`: validated against `#/$defs/method_performance_claim`.
   - Biological-only fields are forbidden on `method_performance` claims; method-only fields are forbidden on biological claims.

## `method_performance` claim fields

| Field | Required | Type / Values |
| --- | --- | --- |
| `claim_id` | Yes | string (`1..200`, unique across `claims[]`) |
| `claim_kind` | Yes | `"method_performance"` |
| `method` | Yes | `{kind: "method", label, version?, id?}` |
| `task` | Yes | `{label (1..500), outcome_ref?, assay_ref?, target_entity?}` |
| `comparator` | Conditional | `{kind: "method", label, version?, id?}` — required for `outperforms`, `underperforms`, `equivalent`, `mixed`; forbidden for `standalone` |
| `comparison_outcome` | Yes | `outperforms` \| `underperforms` \| `equivalent` \| `mixed` \| `standalone` |
| `metrics` | Yes | array of `1..20` metric objects |
| `significance` | Yes | `$defs/significance` (`significant`, `not_significant`, `nominal`, `asserted_without_test`, `not_tested`, `not_reported`) |
| `evaluation_split` | Yes | `held_out_external` \| `held_out_internal` \| `cross_validation` \| `authors_own_data` \| `synthetic_or_simulation` \| `unclear` |
| `split_notes` | No | string (`1..500`) |
| `is_authors_own_method` | No | boolean |
| `context_id` | Yes | string (resolves in `experiments.yaml -> contexts[]`) |
| `backed_by` | Yes | non-empty array of `experiment_id`s (at least one in `context_id`) |
| `dataset_count` | No | integer `>= 1` |
| `house_model_setting_ref` | No | array (`1..10`) of `{setting, relation, note?}` |
| `rests_on` | Yes | `text` \| `figure` \| `both` |
| `locator` | Yes | same `locator` object as biological claims |
| `verification_status` | No | `"unverified"` only in contributor files |
| `notes` | No | string (`1..2000`) |

### `metrics[]` shape and cross-field rules

Each metric requires `name` (free text, `1..100` chars, lowercase snake_case preferred), `higher_is_better` (boolean), and at least one numeric `method_value` or numeric `delta`. Optional fields: `comparator_value`, `delta`, `unit` (`1..100`), `uncertainty` (`{ci?: {low, high, level?}, sd?, se?}`), `p_value`, `p_adjust`, `read_from_figure`, `approximate`.

Cross-field checks in `a4b.schema_v02`:
- All numeric values must be finite.
- `p_value` and `p_adjust` follow the `reported_stats.p_value` rule: finite number in `[0, 1]` or `{value, relation}` (`below`, `equal`, `above`), refusing `{value: 0, relation: below}` and `{value: 1, relation: above}`.
- `uncertainty.ci` requires `low <= high` and `0 < level < 100` (percentage, e.g. `95`, not `0.95`).
- If comparative metrics disagree in direction given `higher_is_better`, `comparison_outcome` must be `mixed`. If all comparative metrics contradict `outperforms` or `underperforms`, the claim is refused.

### `house_model_setting_ref` controlled keys

`models.count_normalization`, `models.log_transform`, `models.m0_unadjusted`, `models.m1_covariates`, `models.m2_composition`, `models.fdr_method`, `models.pseudobulk_aggregation`, `models.survival_model`.

Allowed `relation` values: `supports`, `challenges`, `informs`.

## Hard graph isolation

No `method_performance` claim ever becomes an edge between biological entities:
- `a4b.normaliser.read_entry` separates biological `claims` from `method_performance_claims`.
- `a4b.compiler.compile_map` writes only biological claims into `claims` and `claims_normalised`, and stores method claims in `method_performance_claims`, `method_performance_metrics`, and `house_model_evidence`.
- `a4b.site.claims_map` and `a4b.disease_view` never emit biological edges from `method_performance` claims.

## Migration from 0.2

- New entries and pull requests require `schema_version: "0.3"` immediately.
- All stored entries under `papers/` and `examples/papers/` were converted to `schema_version: "0.3"` in one pass when format `0.3` landed; the frozen `0.2` test fixture remains readable via `upgrade_v02_to_v03`.
- Mixed `0.2`/`0.3` files inside one paper folder are refused.
