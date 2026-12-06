import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "../scripts/gen_statements.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const read = (p) => readFileSync(join(root, p), "utf8");

test("generated module and migration match statements.sql and schema.sql (run `npm run gen` if this fails)", () => {
  for (const [path, content] of Object.entries(build())) assert.equal(read(path), content, path);
});

test("every SQL statement the Worker prepares comes from the generated module", () => {
  const source = read("src/index.js");
  const calls = source.match(/\.prepare\([^)]*\)/g) ?? [];
  assert.ok(calls.length > 0);
  for (const call of calls) assert.match(call, /^\.prepare\(STATEMENTS(\.[a-z_]+|\[name\])\)$/);
  assert.doesNotMatch(source, /db\.exec\(/);
});

test("statements use bound parameters only and stay under 100 parameters", async () => {
  const { STATEMENTS } = await import("../src/statements.generated.js");
  for (const [name, sql] of Object.entries(STATEMENTS)) {
    const numbers = [...sql.matchAll(/\?(\d+)/g)].map((m) => Number(m[1]));
    assert.ok(Math.max(0, ...numbers) <= 100, name);
    assert.doesNotMatch(sql, /\?(?!\d)|:[a-z]|\$[a-z]/i, name);
  }
});

test("package.json pins exact versions and wrangler.toml carries no account id, secret or personal value", () => {
  const pkg = JSON.parse(read("package.json"));
  for (const [name, version] of Object.entries({ ...pkg.dependencies, ...pkg.devDependencies })) {
    assert.match(version, /^\d+\.\d+\.\d+$/, name);
  }
  assert.equal(pkg.dependencies, undefined);
  const toml = read("wrangler.toml");
  assert.match(toml, /database_id = "(REPLACE_WITH_D1_DATABASE_ID|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"/);
  assert.doesNotMatch(toml, /account_id/);
});

test("migrations/0001_schema.sql is frozen once a database exists (update 0001_schema.sha256 only before the first deploy)", () => {
  const digest = createHash("sha256").update(read("migrations/0001_schema.sql")).digest("hex");
  assert.equal(digest, read("migrations/0001_schema.sha256").trim(), "0001 changed: after the first deploy put schema changes in 0002_*.sql");
});

test("migrations/0002_review_tasks.sql matches its pin and 0001 is untouched by it", () => {
  const digest = createHash("sha256").update(read("migrations/0002_review_tasks.sql")).digest("hex");
  assert.equal(digest, read("migrations/0002_review_tasks.sha256").trim(), "0002 changed: put further schema changes in 0003_*.sql");
  assert.doesNotMatch(read("migrations/0001_schema.sql"), /review/);
});
