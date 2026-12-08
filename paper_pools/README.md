# Paper pools

Candidate papers for future Agents4Bio batches, grouped by PI lab. Batch threads pick PMCIDs from the CSVs here.

Build / refresh (needs Europe PMC + api.github.com, so run on the laptop):

    python3 paper_pools/build_pool.py            # writes paper_pools/<YYMMDD>_pi_pool.csv

Columns: `pi`, `pi_position` (last / senior_near = within last 3 / first / middle), `pmcid`, `pmid`, `doi`, `year`,
`journal`, `licence`, `reuse_ok` (CC BY or CC0, the a4b reuse rule), `type` (research / review / other),
`relevant_nk_ilc_t` (keyword hit in title/abstract), `figures` (main-text `<fig>` count, research papers with the PI
first/senior only), `cited_by`, `upstream` (entered / pr_merged / pr_open / pr_open_draft / pr_closed / free), `title`.

Namesakes are dropped by requiring the PI's affiliation on the paper to match the lab's known institutions
(see `PIS` in `build_pool.py`). Upstream status is a snapshot: re-check with `a4b find-papers` before claiming.

## 261208_pubmed_pool.csv (PubMed connector build)

Built from the cloud with the PubMed connector because Europe PMC is unreachable there. Lists (`list` column):
- `pi_pool`: PMC open-access subset, 2016 to 2026, not reviews. Wherry, Colonna, Vivier: PI as last author.
  Kallies, Huntington, Bald: PI in any position (they are often not last), so filter on `pi_position`.
  Namesakes were dropped by affiliation (e.g. Colonna M in vet science / radiology, Bald T in plant biology).
- `nkg7_title`: every PubMed record with NKG7 in the title (all access levels).
- `nk_top_journals`: "NK cell(s)" or "natural killer" in title, PMC OA, 2020 to 2026, not reviews, in Nature,
  Science, Cell, Immunity, Nat Immunol, Sci Immunol, JEM, Nat Med, Cancer Cell, Nat Cancer. PubMed gives no citation
  counts, so top-journal placement is the proxy for "top cited".

Caveats: `licence` comes from PubMed's copyright metadata, which is missing for many papers (`unknown`, `reuse_ok=check`);
those are in the PMC OA subset and many will be CC BY. `in_a4b_main` checks the fork's main (synced 2026-12-08); upstream
PRs were not checked. Run `a4b find-papers --from-file` on the laptop to confirm licence and claim status before claiming.
