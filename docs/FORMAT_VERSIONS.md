# Format versions

Each entry states its format in `paper.yaml` as `schema_version`. The released versions are those in `VERSIONS` in
`src/a4b/normaliser.py`: "0.1" and "0.2". The Python files named below are in `src/a4b/`.

## The rule

New entries are written in the current version, 0.2, and every released version stays readable: an entry stored
today reads the same way after any later change to the code or the schema. **Additive changes need no new version:**
a new optional field, or a new allowed value. **Anything else needs a version bump and an upgrade step:** a renamed or
removed field, a new required field, or a field whose meaning changes. The upgrade step turns an entry of the old
version into the new one, in memory and losing nothing, each time the entry is read. The file is never rewritten.

## Where each version is read, and where the upgrade step goes

- **0.2 in `a4b check-paper`:** `check_paper.py` hands the folder to `paper_check_v02.py`, which reads the files
  itself. Check-paper does not call the normaliser.
- **0.2 in the compile, the disease view and the claims map:** read through `load_entry` in `normaliser.py`.
- **0.1, not upgraded:** the migration leaves 106 markers in the one stored entry, `papers/PMC1072/PMC10724693`,
  nearly all for facts 0.1 did not record. Check-paper refuses a 0.1 entry as a new entry, and sends it to
  `check_paper_dir` in `checker.py` only when given `--stored-format-0.1`. The compile and the disease view read its
  files as they are, and the claims map counts its claims as left out (`V01_LEFT_OUT`).

Both 0.2 paths check the parsed files with `validate_entry_docs` in `schema_v02.py`. No upgrade step exists yet. The
first one works on the parsed files and is called on both paths, before that check: in `check_entry` of
`paper_check_v02.py` and in `load_entry` of `normaliser.py`.

`tests/test_format_versions.py` is the guard, and each of its failures names this file. Each released version has a
frozen entry in `tests/fixtures/format_versions/<version>/`, and from 0.2 on its frozen normal claim rows, which the
entry read through any later upgrade step must still give. The test also reads every entry under `papers/`. It fails
on a folder it cannot read or with no `paper.yaml`, and on an older entry not listed in `STORED_IN_AN_OLDER_VERSION`.

## Adding version 0.3

1. Add `schema/v0.3/` and "0.3" to `VERSIONS`. `schema_v02.py` reads `schema/v0.2`; point it at the new schema.
2. Write the upgrade step from 0.2 to 0.3 and call it on both 0.2 paths above.
3. Change every `== "0.2"` dispatch so that 0.2 and 0.3 both take the current path: `_version` and `main` in
   `check_paper.py`, `_old_format` in `paper_check_v02.py`, `compile_map` in `compiler.py`, `load_entries` in
   `disease_view.py` and `claims_map_input` in `site.py`. Each sends any other version down the 0.1 path or refuses it.
4. Freeze a 0.3 entry, its `paper.txt` and its rows in `tests/fixtures/format_versions/0.3/`. List each stored 0.2
   entry in `STORED_IN_AN_OLDER_VERSION`. Leave the 0.2 fixture and its rows as they are.
