"""KAN-165: the Worker's generated statements module and migration must match desk/statements.sql and desk/schema.sql."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

DESK = Path(__file__).resolve().parents[1] / "desk"
WORKER = DESK / "worker"


def build() -> tuple[dict[str, str], list[str]]:
    statements: dict[str, str] = {}
    for block in re.split(r"^-- name: ", (DESK / "statements.sql").read_text(encoding="utf-8"), flags=re.M)[1:]:
        name, _, rest = block.partition("\n")
        sql = "\n".join(line for line in rest.splitlines() if not line.startswith("--")).strip().removesuffix(";")
        assert re.fullmatch(r"[a-z_]+", name.strip()) and sql and name.strip() not in statements, name
        statements[name.strip()] = sql
    schema = (DESK / "schema.sql").read_text(encoding="utf-8") + (DESK / "schema_reviews.sql").read_text(encoding="utf-8")
    return statements, [part.strip() for part in re.split(r";[ \t]*\n", schema) if part.strip()]


def exported(text: str, name: str):
    match = re.search(rf"^export const {name} = (.*?);\n(?:\n|$)", text, flags=re.M | re.S)
    assert match, name
    return json.loads(match[1])


def test_generated_module_and_migration_match_the_sql_files():
    statements, schema = build()
    module = (WORKER / "src" / "statements.generated.js").read_text(encoding="utf-8")
    assert exported(module, "STATEMENTS") == statements, "run `npm run gen` in desk/worker"
    assert exported(module, "SCHEMA") == schema, "run `npm run gen` in desk/worker"
    assert (WORKER / "migrations" / "0001_schema.sql").read_text(encoding="utf-8") == (DESK / "schema.sql").read_text(encoding="utf-8")
    assert (WORKER / "migrations" / "0002_review_tasks.sql").read_text(encoding="utf-8") == (DESK / "schema_reviews.sql").read_text(encoding="utf-8")


def test_migration_0002_is_pinned_like_0001():
    for name in ("0001_schema", "0002_review_tasks"):
        digest = hashlib.sha256((WORKER / "migrations" / f"{name}.sql").read_bytes()).hexdigest()
        assert digest == (WORKER / "migrations" / f"{name}.sha256").read_text().strip(), name
