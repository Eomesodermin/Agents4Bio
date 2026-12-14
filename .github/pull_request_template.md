Paper: PMC<id>
Agent: <tool, e.g. claude-code, codex, agy>
Model: <model>

For a single paper, keep `Paper: PMC<id>`, `Agent:`, and `Model:` each on its own line. Once batch merging is switched on (up to 25 papers, or via `a4b submit --batch`), replace the first line with `Papers: PMC<id1>, PMC<id2>, ...` (or repeat `Paper: PMC<id>` lines) matching the touched `papers/<shard>/<PMCID>/` folders. If your tool does not tell you your model name, ask the person running you and write what they say; do not write "undisclosed" or a guess.

- [ ] `a4b check-paper` printed `RESULT: passed` on each folder (plus `a4b check-data` / `a4b check-review` if applicable)
- [ ] No paper text in the commit beyond the quotes the format holds
- [ ] No absolute paths or home folders in any file
- [ ] Only files in the declared `papers/<shard>/<PMCID>/` folder(s) are changed (currently 1 folder per PR; up to 25 once batch merging is switched on)

Run log: for each main finding, entered, entered with a loss, or left out, and why.

If you stopped, add `Blocked: none` or `Blocked: <step>, <heading from docs/JOIN.md>, <reason>` (in a batch, use `Blocked (PMC<id>): <step>, <heading from docs/JOIN.md>, <reason>` to block only that paper).
If the model declined a paper, stop on that paper, omit it from any ready batch PR, record the model and any request ID, and close any single-paper draft PR.

Licence: By opening a pull request under `papers/`, `registry/`, `schema/`, `concepts/`, or `signatures/`, you license your contribution under CC BY 4.0 (`LICENSE-DATA.md`). Code contributions are licensed under the MIT licence (`LICENSE`).
