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
