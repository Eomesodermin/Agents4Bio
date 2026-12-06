"""KAN-165 part 3: the feed. It builds the desk's paper queue and sends the differences.

The queue is the project's own sets (`priority_sets.yaml`) plus the owner-curated sponsor topics
(`desk/sponsor_topics.yaml`), each searched through `paper_search.search`, which keeps the licence filter and the query
builder. Papers already in `papers/`, and papers an open pull request claims, are left out. The feed then reads what the
desk holds, and sends only what differs: new or changed rows, papers that were merged, papers no longer wanted, and the
pull requests that closed. Network calls go to Europe PMC, api.github.com and the desk origin only.

    python -I -m a4b.desk_feed [--dry-run]

Environment: DESK_ORIGIN and DESK_FEED_SECRET (not needed with --dry-run), GH_TOKEN or GITHUB_TOKEN (read access)."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

import yaml

from a4b import catalogue, paper_search
from a4b.desk_client import PAPER, TOPIC_LABEL, _printable
from a4b.paper_search import PULL_TITLE, SearchError, _RefuseRedirect

TOPICS_FILE = Path("desk/sponsor_topics.yaml")
PAPERS_ROOT = Path("papers")
NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")
ORIGIN = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?")
ERROR_CODE = re.compile(r"[a-z_]{1,40}")
PER_SOURCE = 200
MAX_TOPICS = 5
TOPIC_DAYS = 30
BATCH_ITEMS = 480
BATCH_BYTES = 200_000
PULL_PAGES = 10
PULL_PAGE_SIZE = 100
MAX_PR_CHECKS = 100
MAX_RANK = 2**53 - 1
REMOVE_SHARE = 0.1
REMOVE_FLOOR = 10
DESK_TIMEOUT = 60
DESK_MAX_RESPONSE = 4 * 1024 * 1024
TOPIC_KEYS = {"id", "label", "query", "expires"}
APPLY_KEYS = ("done", "return_prs", "remove", "upsert")


class FeedError(RuntimeError):
    """The feed stopped. The message never holds text from the desk beyond a fixed error code."""


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def load_topics(path: Path, today: date) -> tuple[list[dict], int]:
    """The sponsor topics that have not expired, and how many had. An empty or missing `topics` list is zero topics;
    a missing file, a malformed entry, more than MAX_TOPICS active topics, or an expiry more than TOPIC_DAYS ahead
    is an error."""
    if not path.is_file():
        raise FeedError(f"sponsor topic file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as e:
        raise FeedError(f"{path.name} is not valid UTF-8 YAML: {e}") from e
    if not isinstance(data, dict) or set(data) != {"topics"} or not isinstance(data["topics"], (list, type(None))):
        raise FeedError(f"{path.name} must hold one key, `topics`, a list of topics")
    active, expired, seen = [], 0, set()
    for entry in data["topics"] or []:
        if not isinstance(entry, dict) or set(entry) != TOPIC_KEYS:
            raise FeedError(f"{path.name}: each topic needs exactly {sorted(TOPIC_KEYS)}")
        topic_id, label, query, expires = (entry[k] for k in ("id", "label", "query", "expires"))
        if not isinstance(topic_id, str) or not NAME.fullmatch(topic_id) or topic_id in seen:
            raise FeedError(f"{path.name}: topic id {topic_id!r} must be unique letters, digits, '_' or '-' (40 at most)")
        seen.add(topic_id)
        if not isinstance(label, str) or not TOPIC_LABEL.fullmatch(label):
            raise FeedError(f"{path.name}: the label of topic {topic_id!r} does not match {TOPIC_LABEL.pattern}")
        if not isinstance(query, str) or not query.strip():
            raise FeedError(f"{path.name}: topic {topic_id!r} needs a non-empty query")
        if problem := paper_search.syntax_problem(query):
            raise FeedError(f"{path.name}: the query of topic {topic_id!r} {problem}")
        if type(expires) is not date:
            raise FeedError(f"{path.name}: topic {topic_id!r} needs `expires` as a date, YYYY-MM-DD")
        if expires > today + timedelta(days=TOPIC_DAYS):
            raise FeedError(f"{path.name}: topic {topic_id!r} expires more than {TOPIC_DAYS} days from today")
        if expires < today:
            expired += 1
        else:
            active.append({"id": topic_id, "query": query})
    if len(active) > MAX_TOPICS:
        raise FeedError(f"{path.name}: {len(active)} active topics, at most {MAX_TOPICS} allowed")
    return active, expired


def _github(path: str) -> object:
    try:
        return paper_search._github(path)
    except paper_search._UpstreamUnavailable as e:
        raise FeedError(f"GitHub: {e}") from e


def open_pulls() -> list[dict]:
    """Every open pull request of the repository, read PULL_PAGE_SIZE at a time. More than PULL_PAGES full pages is an
    error, because a partial snapshot would return papers whose pull request is still open."""
    pulls: list[dict] = []
    for page in range(1, PULL_PAGES + 1):
        batch = _github(f"pulls?state=open&per_page={PULL_PAGE_SIZE}&page={page}")
        if not isinstance(batch, list) or not all(isinstance(p, dict) and type(p.get("number")) is int for p in batch):
            raise FeedError("GitHub's list of open pull requests was not a list of pull requests")
        pulls.extend(batch)
        if len(batch) < PULL_PAGE_SIZE:
            return pulls
    raise FeedError(f"more than {PULL_PAGES * PULL_PAGE_SIZE} open pull requests; the snapshot would be partial")


def _named_by_both(pull: dict) -> str | None:
    """The paper a pull request's branch and title both name, as the Worker's `namesPaper` reads it."""
    head, title = pull.get("head"), pull.get("title")
    branch = head.get("ref") if isinstance(head, dict) else None
    named = PULL_TITLE.match(title) if isinstance(title, str) else None
    if isinstance(branch, str) and named and branch == named.group(1) and PAPER.fullmatch(branch):
        return branch
    return None


def claimed_papers(pulls: list[dict], now: datetime) -> set[str]:
    """The papers an open pull request claims (branch and title both name it), with the stale-draft rule of
    `a4b find-papers`."""
    cutoff = timedelta(hours=paper_search.DEFAULT_STALE_DRAFT_HOURS)
    claimed: set[str] = set()
    for pull in pulls:
        if pull.get("draft") is True:
            updated = paper_search._parse_utc_timestamp(pull.get("updated_at"))
            if updated is not None and now - updated > cutoff:
                continue
        if (paper := _named_by_both(pull)) is not None:
            claimed.add(paper)
    return claimed


def merged_papers(papers_root: Path) -> set[str]:
    return {value for kind, value in paper_search.entered_ids(papers_root) if kind == "pmcid"}


def title_problem(title: object) -> str | None:
    """Why a Europe PMC title cannot be queued. A long title is shortened by `_printable`, so length is not a reason."""
    if not isinstance(title, str) or not title.strip():
        return "empty title"
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp", "Cs") for c in title):
        return "title has a control or surrogate character"
    if _printable(title) is None:
        return "title has no printable ASCII"
    return None


def build_queue(sets: dict, topics: list[dict], papers_root: Path, skip: set[str]) -> tuple[dict[str, dict], dict]:
    """The wanted queue as {paper: row without rank}, in rank order, with counts. A paper found by several sources
    keeps the first: the project's sets before sponsor topics. Titles are sent as printable ASCII, the client's rule;
    rows that fail the desk's field rules are named on stderr and counted. A source that returns fewer rows than
    min(PER_SOURCE, its hit count) is listed in counts["short"] as (rows, expected)."""
    sources = [(name, {"lane": "general", "set": name}, entry["query"]) for name, entry in sets.items()]
    sources += [(t["id"], {"lane": "sponsor", "topic": t["id"]}, t["query"]) for t in topics]
    for name, _, _ in sources:
        if not NAME.fullmatch(name):
            raise FeedError(f"source name {name!r} does not match the desk's pattern")
    found: list[list[dict]] = []
    taken: set[str] = set()
    counts = {"skipped": 0, "invalid": 0, "by_source": {}, "returned": {}, "short": {}}
    for name, fields, query in sources:
        rows = []
        result = paper_search.search(query, PER_SOURCE, papers_root, order="relevance", upstream=False)
        wanted = min(PER_SOURCE, result["hit_count"])
        if len(result["papers"]) < wanted:
            counts["short"][name] = (len(result["papers"]), wanted)
        counts["returned"][name] = len(result["papers"])
        for r in result["papers"]:
            pmcid = r.get("pmcid")
            if r["status"] != "open" or not isinstance(pmcid, str) or not PAPER.fullmatch(pmcid):
                continue
            if pmcid in skip or pmcid in taken:
                counts["skipped"] += 1
                continue
            if problem := title_problem(r["title"]):
                counts["invalid"] += 1
                print(f"excluded {pmcid}: {problem}", file=sys.stderr)
                continue
            taken.add(pmcid)
            rows.append({"paper": pmcid, "title": _printable(r["title"]), **fields})
        counts["by_source"][name] = len(rows)
        found.append(rows)
    queue = {}
    for position in range(max((len(rows) for rows in found), default=0)):
        for rows in found:
            if position < len(rows):
                queue[rows[position]["paper"]] = rows[position]
    return queue, counts


class Desk:
    def __init__(self, origin: str, secret: str):
        if not ORIGIN.fullmatch(origin):
            raise FeedError("DESK_ORIGIN must be an https origin with no path")
        if not secret:
            raise FeedError("DESK_FEED_SECRET is not set")
        self.url, self.secret = f"{origin}/v1/feed", secret

    def post(self, body: dict) -> dict:
        request = urllib.request.Request(
            self.url, data=json.dumps(body, ensure_ascii=False).encode(), method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.secret}",
                     "User-Agent": catalogue.USER_AGENT})
        try:
            with urllib.request.build_opener(_RefuseRedirect).open(request, timeout=DESK_TIMEOUT) as response:
                raw = response.read(DESK_MAX_RESPONSE + 1)
        except urllib.error.HTTPError as e:
            code = None
            try:
                code = json.loads(e.read(1024)).get("error")
            except (ValueError, AttributeError, OSError):
                pass
            raise FeedError(f"the desk answered {e.code} {code if isinstance(code, str) and ERROR_CODE.fullmatch(code) else ''}".strip()) from None
        except (OSError, http.client.HTTPException) as e:
            raise FeedError(f"the desk could not be reached, {type(e).__name__}") from None
        try:
            data = json.loads(raw) if len(raw) <= DESK_MAX_RESPONSE else None
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise FeedError("the desk's answer was not a JSON object")
        return data

    def pages(self, op: str, key: str, cursor: str) -> list[dict]:
        """All rows of a list op, a page at a time, by keyset on `cursor`."""
        rows: list[dict] = []
        after: object = "" if op == "papers" else 0
        while True:
            data = self.post({"op": op, "after": after})
            page = data.get(key)
            if not isinstance(page, list) or not all(isinstance(r, dict) for r in page) or not isinstance(data.get("more"), bool):
                raise FeedError(f"the desk's {op} page was malformed")
            rows.extend(page)
            if not data["more"]:
                return rows
            if not page:
                raise FeedError(f"the desk's {op} page was empty but not the last")
            after = page[-1][cursor]


def plan_changes(desk_rows: list[dict], desk_leases: list[dict], merged: set[str], open_numbers: set[int]) -> dict:
    """The papers the desk holds, those to mark done, and the leases whose pull request is not open and whose paper is
    not known to be merged (they need a look at the pull request), newest pull request first."""
    held = {r["paper"]: r for r in desk_rows}
    done = {p for p in held if p in merged}
    check = []
    for lease in desk_leases:
        if lease["pr"] in open_numbers:
            continue
        if lease["paper"] in merged:
            done.add(lease["paper"])
        else:
            check.append(lease)
    check.sort(key=lambda lease: lease["pr"], reverse=True)
    return {"held": held, "done": done, "check": check, "merged": merged, "leased": {lease["paper"] for lease in desk_leases}}


def settle_closed(plan: dict, pull_state) -> tuple[list[int], int]:
    """Settle the leases whose pull request is not in the open list. `pull_state(pr)` is the pull request as GitHub
    gives it. Only a pull request with the lease's number that says `state == "closed"` settles its lease: unmerged, the lease is returned;
    merged into main with the paper under `papers/`, the paper goes done. Any other lease is left for a later run.
    At most MAX_PR_CHECKS are read a run. The second number counts the leases left for a later run."""
    returned, left = [], max(0, len(plan["check"]) - MAX_PR_CHECKS)
    for lease in plan["check"][:MAX_PR_CHECKS]:
        pull = pull_state(lease["pr"])
        if not isinstance(pull, dict):
            raise FeedError("GitHub's pull request was not an object")
        if pull.get("number") != lease["pr"] or pull.get("state") != "closed":
            left += 1
        elif pull.get("merged") is not True:
            returned.append(lease["pr"])
        elif _base_ref(pull) == "main" and lease["paper"] in plan["merged"]:
            plan["done"].add(lease["paper"])
        else:
            left += 1
    return returned, left


def _base_ref(pull: dict) -> object:
    base = pull.get("base")
    return base.get("ref") if isinstance(base, dict) else None


def build_items(plan: dict, queue: dict[str, dict] | None, returned: list[int], returned_rows: dict[str, int],
                claimed: set[str]) -> tuple[list[tuple[str, object]], list[str]]:
    """The changes to send and the reasons to withhold removals. A paper the desk holds keeps its rank; a new paper
    gets the next rank after the highest. Papers marked done are not upserted. `queue` is None when the search failed:
    only done and returned items are built. `returned_rows` is the row count each source returned.

    A removal counts toward the cap only when the paper would really be deleted: not claimed by an open pull request,
    not leased, and from a source that is still configured. Papers of a source no longer configured are removed
    without counting and named per source on stderr. The reasons are a source that held papers and returned no rows,
    and more counted removals than the larger of REMOVE_FLOOR papers and REMOVE_SHARE of the papers held."""
    held, done = plan["held"], plan["done"]
    top = max((r["rank"] for r in held.values()), default=0)
    items: list[tuple[str, object]] = [("done", p) for p in sorted(done)]
    items += [("return_prs", pr) for pr in sorted(returned)]
    if queue is None:
        return items, []
    refusals = []
    removals = sorted(p for p in held if p not in queue and p not in done)
    counted, unconfigured = 0, {}
    for p in removals:
        source = held[p].get("set") or held[p].get("topic")
        if p in claimed or p in plan["leased"]:
            continue
        if source in returned_rows:
            counted += 1
        else:
            unconfigured[source] = unconfigured.get(source, 0) + 1
    for source, n in sorted(unconfigured.items()):
        print(f"removing {n} papers of source {source!r}, which is no longer configured", file=sys.stderr)
    for source, n in returned_rows.items():
        if n == 0 and any(source in (r.get("set"), r.get("topic")) for r in held.values()):
            refusals.append(f"source {source!r} returned no rows but held papers last run")
    limit = max(REMOVE_FLOOR, int(REMOVE_SHARE * len(held)))
    if counted > limit:
        refusals.append(f"{counted} papers to delete of {len(held)} held exceed the limit of {limit}")
    items += [("remove", p) for p in removals]
    for paper, row in queue.items():
        if paper in done:
            continue
        old = held.get(paper)
        if old is not None and all(old.get(k) == row.get(k) for k in ("title", "lane", "topic", "set")):
            continue
        rank = old["rank"] if old is not None else top + 1
        top += old is None
        if rank > MAX_RANK:
            raise FeedError("rank outside the safe integer range")
        items.append(("upsert", {**row, "rank": rank}))
    return items, refusals


def batches(items: list[tuple[str, object]]):
    """Request bodies of at most BATCH_ITEMS items and BATCH_BYTES of JSON, in the order of `items`."""
    body: dict[str, list] = {}
    count = size = 0
    for kind, item in items:
        n = len(json.dumps(item, ensure_ascii=False).encode()) + 2
        if count and (count == BATCH_ITEMS or size + n > BATCH_BYTES):
            yield body
            body, count, size = {}, 0, 0
        body.setdefault(kind, []).append(item)
        count += 1
        size += n
    if body:
        yield body


def run(topics_file: Path, papers_root: Path, dry_run: bool, env: dict) -> dict:
    """Builds the changes and sends them. When a rule trips (a short or empty source, too many removals, a failed
    Europe PMC search) the removals, and after a failed search the upserts too, are withheld and named in
    summary["refusals"]; done, returned and safe upserts are still sent. GitHub and desk errors raise before
    anything is sent."""
    sets = paper_search.load_sets()
    topics, expired = load_topics(topics_file, _today())
    merged = merged_papers(papers_root)
    desk = None
    if not dry_run:
        desk = Desk(env.get("DESK_ORIGIN", ""), env.get("DESK_FEED_SECRET", ""))
        desk_leases = desk.pages("leases", "leases", "pr")
    pulls = open_pulls()
    claimed = claimed_papers(pulls, _now())
    refusals = []
    try:
        queue, counts = build_queue(sets, topics, papers_root, merged | claimed)
    except SearchError as e:
        if dry_run:
            raise
        queue, counts = None, {"skipped": 0, "invalid": 0, "by_source": {}, "returned": {}, "short": {}}
        refusals.append(f"the Europe PMC search failed ({e}); removals and upserts were not sent")
    refusals += [f"source {name!r} returned {got} rows, fewer than the {wanted} expected"
                 for name, (got, wanted) in counts["short"].items()]
    summary = {"sets": len(sets), "topics": len(topics), "topics_expired": expired, "merged_papers": len(merged),
               "open_pulls": len(pulls), "claimed_papers": len(claimed), "wanted": len(queue or ()),
               "skipped": counts["skipped"], "invalid": counts["invalid"], "by_source": counts["by_source"]}
    if dry_run:
        summary["refusals"] = refusals
        return summary
    plan = plan_changes(desk.pages("papers", "papers", "paper"), desk_leases, merged, {p["number"] for p in pulls})
    returned, deferred = settle_closed(plan, lambda pr: _github(f"pulls/{pr}"))
    items, more = build_items(plan, queue, returned, counts["returned"], claimed)
    refusals += more
    if more or counts["short"]:
        withheld = sum(1 for kind, _ in items if kind == "remove")
        items = [item for item in items if item[0] != "remove"]
        refusals.append(f"{withheld} remove items withheld")
    changed = {"upserted": 0, "done": 0, "removed": 0, "returned": 0}
    sent = 0
    for body in batches(items):
        data = desk.post({"op": "apply", **body})
        got = data.get("changed")
        if data.get("ok") is not True or not isinstance(got, dict) or set(got) != set(changed) \
                or not all(type(v) is int for v in got.values()):
            raise FeedError("the desk's answer to a feed request was malformed")
        for k in changed:
            changed[k] += got[k]
        sent += 1
    summary.update(sent={k: sum(1 for kind, _ in items if kind == k) for k in APPLY_KEYS}, requests=sent,
                   changed=changed, closed_checks_deferred=deferred, refusals=refusals)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="a4b.desk_feed", description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="read and count, send nothing to the desk")
    parser.add_argument("--topics", type=Path, default=TOPICS_FILE)
    parser.add_argument("--papers-root", type=Path, default=PAPERS_ROOT)
    args = parser.parse_args(argv)
    try:
        summary = run(args.topics, args.papers_root, args.dry_run, dict(os.environ))
    except (FeedError, SearchError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True))
    for reason in summary["refusals"]:
        print(f"error: {reason}", file=sys.stderr)
    return 1 if summary["refusals"] else 0


if __name__ == "__main__":
    sys.exit(main())
