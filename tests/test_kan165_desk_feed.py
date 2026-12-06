"""KAN-165 part 3: the feed script. Every network call is replaced; a test fails if one gets through."""

from datetime import date, datetime, timedelta, timezone
import json
import socket
import urllib.error
import urllib.request

import pytest
import yaml

from a4b import desk_feed, paper_search
from a4b.desk_feed import FeedError
from a4b.paper_search import SearchError

TODAY = date(2026, 12, 5)
NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
SETS = {"alpha": {"query": "qa", "description": "d"}, "beta": {"query": "qb", "description": "d"}}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a test reached the network")
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)
    monkeypatch.setattr(desk_feed, "_today", lambda: TODAY)
    monkeypatch.setattr(desk_feed, "_now", lambda: NOW)


def topics_file(tmp_path, topics):
    path = tmp_path / "topics.yaml"
    path.write_text(yaml.safe_dump({"topics": topics}))
    return path


def topic(**over):
    return {"id": "t1", "label": "Priority topic (test)", "query": "qt", "expires": TODAY + timedelta(days=10), **over}


def pmc(n, title=None):
    return {"pmcid": f"PMC{n}", "title": title or f"Title {n}", "status": "open"}


def fake_search(monkeypatch, results):
    calls = []

    def search(query, limit, papers_root, **kw):
        calls.append((query, limit, kw))
        rows = [dict(r) for r in results.get(query, [])]
        return {"papers": rows, "hit_count": len(rows)}

    monkeypatch.setattr(paper_search, "search", search)
    return calls


def fake_github(monkeypatch, pulls=(), pull_by_number=None):
    asked = []

    def github(path):
        asked.append(path)
        if path.startswith("pulls?"):
            page = int(path.rsplit("page=", 1)[1])
            return list(pulls)[(page - 1) * 100: page * 100]
        return (pull_by_number or {})[int(path.split("/")[1])]

    monkeypatch.setattr(paper_search, "_github", github)
    return asked


class FakeDesk:
    """The Worker's feed route, in memory."""

    def __init__(self):
        self.papers, self.leases, self.requests = {}, {}, []

    def post(self, body):
        self.requests.append(body)
        op = body["op"]
        if op == "papers":
            rows = sorted(r for r in self.papers if r > body["after"] and self.papers[r]["state"] == "queued")[:480]
            return {"papers": [{"paper": p, **{k: self.papers[p].get(k) for k in ("title", "lane", "topic", "set", "rank")}} for p in rows],
                    "more": len(rows) == 480}
        if op == "leases":
            rows = sorted(pr for pr in self.leases if pr > body["after"])[:480]
            return {"leases": [{"pr": pr, "paper": self.leases[pr]} for pr in rows], "more": len(rows) == 480}
        assert len(sum((v for k, v in body.items() if k != "op"), [])) <= 480
        changed = {"upserted": 0, "done": 0, "removed": 0, "returned": 0}
        for p in body.get("done", []):
            self.leases = {pr: q for pr, q in self.leases.items() if q != p}
            if p in self.papers and self.papers[p]["state"] == "queued":
                self.papers[p]["state"] = "done"
                changed["done"] += 1
        for pr in body.get("return_prs", []):
            changed["returned"] += self.leases.pop(pr, None) is not None
        for p in body.get("remove", []):
            if p in self.papers and self.papers[p]["state"] == "queued" and p not in self.leases.values():
                del self.papers[p]
                changed["removed"] += 1
        for r in body.get("upsert", []):
            new = {"title": r["title"], "lane": r["lane"], "topic": r.get("topic"), "set": r.get("set"), "rank": r["rank"], "state": "queued"}
            old = self.papers.get(r["paper"])
            if old is None or (old["state"] == "queued" and {k: old[k] for k in new} != new):
                self.papers[r["paper"]] = new
                changed["upserted"] += 1
        return {"ok": True, "changed": changed}


def setup_run(monkeypatch, tmp_path, results, *, topics=(), pulls=(), merged=(), pull_by_number=None):
    monkeypatch.setattr(paper_search, "load_sets", lambda: SETS)
    fake_search(monkeypatch, results)
    asked = fake_github(monkeypatch, pulls, pull_by_number)
    root = tmp_path / "papers"
    for n in merged:
        (root / f"PMC{n}").mkdir(parents=True)
        (root / f"PMC{n}" / "paper.yaml").write_text(f"paper_id: PMC{n}\n")
    root.mkdir(exist_ok=True)
    monkeypatch.setenv("DESK_ORIGIN", "https://desk.example")
    monkeypatch.setenv("DESK_FEED_SECRET", "s" * 40)
    desk = FakeDesk()
    monkeypatch.setattr(desk_feed.Desk, "post", lambda self, body: desk.post(body))
    return {"topics": topics_file(tmp_path, list(topics)), "root": root, "desk": desk, "asked": asked,
            "env": {"DESK_ORIGIN": "https://desk.example", "DESK_FEED_SECRET": "s" * 40}}


def go(ctx, dry_run=False, env=None):
    return desk_feed.run(ctx["topics"], ctx["root"], dry_run, ctx["env"] if env is None else env)


RESULTS = {"qa": [pmc(1), pmc(2), pmc(3)], "qb": [pmc(4), pmc(2), pmc(5)], "qt": [pmc(6), pmc(1), pmc(7)]}


class TestTopics:
    def test_the_committed_file_is_valid_and_has_no_topics(self):
        assert desk_feed.load_topics(desk_feed.TOPICS_FILE, TODAY) == ([], 0)

    def test_zero_topics_in_either_spelling(self, tmp_path):
        for text in ("topics: []\n", "topics:\n"):
            path = tmp_path / "t.yaml"
            path.write_text(text)
            assert desk_feed.load_topics(path, TODAY) == ([], 0)

    def test_active_and_expired_topics(self, tmp_path):
        path = topics_file(tmp_path, [topic(), topic(id="t2", expires=TODAY - timedelta(days=1)), topic(id="t3", expires=TODAY + timedelta(days=30))])
        active, expired = desk_feed.load_topics(path, TODAY)
        assert [t["id"] for t in active] == ["t1", "t3"] and expired == 1

    @pytest.mark.parametrize("bad", [
        topic(label="Bad <label>"), topic(label=""), topic(label="x" * 81), topic(id="bad id"), topic(id="x" * 41), topic(query="(open"),
        topic(query=" "), topic(expires="2026-12-20"), topic(expires=TODAY + timedelta(days=31)), {**topic(), "extra": 1}, {"id": "t1"},
    ])
    def test_a_malformed_topic_stops_the_feed(self, tmp_path, bad):
        with pytest.raises(FeedError):
            desk_feed.load_topics(topics_file(tmp_path, [bad]), TODAY)

    def test_duplicate_ids_too_many_topics_and_a_missing_file(self, tmp_path):
        with pytest.raises(FeedError, match="unique"):
            desk_feed.load_topics(topics_file(tmp_path, [topic(), topic()]), TODAY)
        with pytest.raises(FeedError, match="at most 5"):
            desk_feed.load_topics(topics_file(tmp_path, [topic(id=f"t{i}") for i in range(6)]), TODAY)
        with pytest.raises(FeedError, match="not found"):
            desk_feed.load_topics(tmp_path / "none.yaml", TODAY)


class TestQueue:
    def test_sources_interleave_and_the_first_source_keeps_a_shared_paper(self, monkeypatch, tmp_path):
        calls = fake_search(monkeypatch, RESULTS)
        queue, counts = desk_feed.build_queue(SETS, [{"id": "t1", "query": "qt"}], tmp_path, set())
        assert list(queue) == ["PMC1", "PMC4", "PMC6", "PMC2", "PMC5", "PMC7", "PMC3"]
        assert queue["PMC1"] == {"paper": "PMC1", "title": "Title 1", "lane": "general", "set": "alpha"}
        assert queue["PMC6"] == {"paper": "PMC6", "title": "Title 6", "lane": "sponsor", "topic": "t1"}
        assert queue["PMC2"]["set"] == "alpha" and queue["PMC4"]["set"] == "beta"
        assert counts["by_source"] == {"alpha": 3, "beta": 2, "t1": 2}
        assert [c[0] for c in calls] == ["qa", "qb", "qt"]
        assert all(c[1] == desk_feed.PER_SOURCE and c[2] == {"order": "relevance", "upstream": False} for c in calls)

    def test_merged_and_claimed_papers_are_left_out_and_bad_titles_are_named(self, monkeypatch, tmp_path, capsys):
        fake_search(monkeypatch, {"qa": [pmc(1), pmc(2), pmc(3, "bad\ntitle"), pmc(4, "x" * 301), pmc(5, " "), pmc(6, "‮")]})
        queue, counts = desk_feed.build_queue({"alpha": SETS["alpha"]}, [], tmp_path, {"PMC1"})
        assert list(queue) == ["PMC2", "PMC4"] and counts["skipped"] == 1 and counts["invalid"] == 3
        assert queue["PMC4"]["title"] == "x" * 200
        err = capsys.readouterr().err
        assert all(f"PMC{n}" in err for n in (3, 5, 6)) and "PMC4" not in err

    def test_titles_are_measured_in_utf16_units_and_sent_as_printable_ascii(self, monkeypatch, tmp_path, capsys):
        emoji = "a" * 290 + "\U0001F600" * 8
        fake_search(monkeypatch, {"qa": [pmc(1, emoji), pmc(2, "x" * 290 + "\U0001F600" * 5), pmc(3, "bad\ud800x"), pmc(4, "Caf\u00e9  au   lait"),
                                         pmc(5, "\u03b1\u03b2"), pmc(6)]})
        queue, counts = desk_feed.build_queue({"alpha": SETS["alpha"]}, [], tmp_path, set())
        assert list(queue) == ["PMC1", "PMC2", "PMC4", "PMC6"] and counts["invalid"] == 2
        assert queue["PMC4"]["title"] == "Caf au lait" and queue["PMC2"]["title"] == "x" * 200 and queue["PMC1"]["title"] == "a" * 200
        err = capsys.readouterr().err
        assert all(f"PMC{n}" in err for n in (3, 5)) and "PMC2" not in err and "PMC1" not in err
        assert desk_feed.title_problem("\ud800") and desk_feed.title_problem("a" * 3000) is None

    def test_a_source_that_returns_fewer_rows_than_expected_is_listed_as_short(self, monkeypatch, tmp_path):
        monkeypatch.setattr(paper_search, "search", lambda *a, **k: {"papers": [pmc(n) for n in range(1, 101)], "hit_count": 5000})
        queue, counts = desk_feed.build_queue({"alpha": SETS["alpha"]}, [], tmp_path, set())
        assert counts["short"] == {"alpha": (100, 200)} and len(queue) == 100
        monkeypatch.setattr(paper_search, "search", lambda *a, **k: {"papers": [pmc(n) for n in range(1, 101)], "hit_count": 100})
        assert desk_feed.build_queue({"alpha": SETS["alpha"]}, [], tmp_path, set())[1]["short"] == {}

    def test_non_open_rows_are_ignored(self, monkeypatch, tmp_path):
        fake_search(monkeypatch, {"qa": [{**pmc(1), "status": "entered"}, pmc(2)]})
        assert list(desk_feed.build_queue({"alpha": SETS["alpha"]}, [], tmp_path, set())[0]) == ["PMC2"]


class TestPlan:
    def queue(self, *ns):
        return {f"PMC{n}": {"paper": f"PMC{n}", "title": f"Title {n}", "lane": "general", "set": "alpha"} for n in ns}

    def held(self, n, rank, **over):
        return {"paper": f"PMC{n}", "title": f"Title {n}", "lane": "general", "topic": None, "set": "alpha", "rank": rank, **over}

    def test_only_new_or_changed_rows_are_sent_and_ranks_never_move(self):
        plan = desk_feed.plan_changes([self.held(1, 7), self.held(2, 3, title="Old"), self.held(3, 9)], [], set(), set())
        items, refusals = desk_feed.build_items(plan, self.queue(1, 2, 4, 5), [], {"alpha": 4}, set())
        assert refusals == []
        assert [(k, v["paper"], v["rank"]) for k, v in items if k == "upsert"] == [("upsert", "PMC2", 3), ("upsert", "PMC4", 10), ("upsert", "PMC5", 11)]
        assert [v for k, v in items if k == "remove"] == ["PMC3"]

    def test_a_merged_paper_goes_done_not_removed(self):
        plan = desk_feed.plan_changes([self.held(1, 1), self.held(2, 2)], [], {"PMC1"}, set())
        items, _ = desk_feed.build_items(plan, self.queue(2), [], {"alpha": 1}, set())
        assert items == [("done", "PMC1")]

    def test_a_paper_marked_done_is_not_upserted_in_the_same_run(self):
        plan = desk_feed.plan_changes([self.held(1, 1)], [], set(), set())
        plan["done"].add("PMC1")
        items, _ = desk_feed.build_items(plan, self.queue(1), [], {"alpha": 1}, set())
        assert items == [("done", "PMC1")]

    def test_leases_with_an_open_pull_request_are_left_alone(self):
        leases = [{"pr": 5, "paper": "PMC1"}, {"pr": 6, "paper": "PMC2"}, {"pr": 7, "paper": "PMC3"}]
        plan = desk_feed.plan_changes([self.held(n, n) for n in (1, 2, 3)], leases, {"PMC2"}, {5})
        assert plan["done"] == {"PMC2"} and plan["check"] == [{"pr": 7, "paper": "PMC3"}] and plan["leased"] == {"PMC1", "PMC2", "PMC3"}

    def test_closed_leases_are_checked_newest_first(self):
        leases = [{"pr": n, "paper": f"PMC{n}"} for n in (3, 9, 5)]
        assert [l["pr"] for l in desk_feed.plan_changes([], leases, set(), set())["check"]] == [9, 5, 3]

    def settle(self, pulls, checks, merged=("PMC3",)):
        plan = {"done": set(), "merged": set(merged), "check": [{"pr": pr, "paper": p} for pr, p in checks]}
        returned, left = desk_feed.settle_closed(plan, lambda pr: {"number": pr, **pulls[pr]})
        return plan, returned, left

    def test_only_a_pull_request_that_says_closed_settles_its_lease(self):
        pulls = {7: {"state": "closed", "merged": True, "base": {"ref": "main"}}, 8: {"state": "closed", "merged": False},
                 9: {"state": "open", "merged": False}, 10: {"merged": False}, 11: {"state": "closed", "merged": True, "base": {"ref": "dev"}},
                 12: {"state": "closed", "merged": True, "base": {"ref": "main"}}}
        plan, returned, left = self.settle(pulls, [(7, "PMC3"), (8, "PMC4"), (9, "PMC5"), (10, "PMC6"), (11, "PMC3"), (12, "PMC8")])
        assert returned == [8] and plan["done"] == {"PMC3"} and left == 4

    def test_a_pull_request_with_another_number_leaves_the_lease(self):
        plan = {"done": set(), "merged": set(), "check": [{"pr": 31, "paper": "PMC1"}]}
        assert desk_feed.settle_closed(plan, lambda pr: {"number": 99, "state": "closed", "merged": False}) == ([], 1)

    def test_an_open_pull_request_missing_from_the_list_is_not_returned(self, monkeypatch, tmp_path):
        results = {"qa": [pmc(1), pmc(2)], "qb": []}
        pulls = {31: {"number": 31, "state": "open", "merged": False, "head": {"ref": "PMC1"}, "title": "PMC1: x"}}
        ctx = setup_run(monkeypatch, tmp_path, results, pull_by_number=pulls)
        go(ctx)
        ctx["desk"].leases = {31: "PMC1"}
        summary = go(ctx)
        assert summary["sent"]["return_prs"] == 0 and ctx["desk"].leases == {31: "PMC1"} and summary["closed_checks_deferred"] == 1

    def test_a_list_that_shifts_by_one_does_not_return_the_skipped_pull_request(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1)], "qb": []})
        go(ctx)
        ctx["desk"].leases = {500: "PMC1"}
        victim = {"number": 500, "state": "open", "merged": False, "head": {"ref": "PMC1"}, "title": "PMC1: x"}
        listing = [{"number": 1000 + i, "state": "open"} for i in range(100)] + [victim]
        seen = {"shifted": False}

        def github(path):
            if not path.startswith("pulls?"):
                return victim
            page = int(path.rsplit("page=", 1)[1])
            if page == 2 and not seen["shifted"]:
                listing.pop(0)
                seen["shifted"] = True
            return listing[(page - 1) * 100: page * 100]

        monkeypatch.setattr(paper_search, "_github", github)
        assert go(ctx)["sent"]["return_prs"] == 0 and ctx["desk"].leases == {500: "PMC1"}

    def test_checks_per_run_are_bounded(self):
        plan = {"done": set(), "merged": set(), "check": [{"pr": n, "paper": f"PMC{n}"} for n in range(1, 131)]}
        asked = []
        returned, left = desk_feed.settle_closed(plan, lambda pr: asked.append(pr) or {"number": pr, "state": "closed", "merged": False})
        assert len(asked) == len(returned) == desk_feed.MAX_PR_CHECKS and left == 30

    def test_batches_respect_the_item_and_byte_limits(self):
        items = [("upsert", {"paper": f"PMC{i}", "title": "t", "lane": "general", "set": "a", "rank": i}) for i in range(1100)]
        sizes = [sum(len(v) for v in b.values()) for b in desk_feed.batches(items)]
        assert sizes == [480, 480, 140]
        big = [("upsert", {"title": "é" * 300}) for _ in range(400)]
        for b in desk_feed.batches(big):
            assert len(json.dumps(b, ensure_ascii=False).encode()) < 256 * 1024
        assert len(list(desk_feed.batches(big))) > 1
        assert list(desk_feed.batches([])) == []


class TestRun:
    def test_dry_run_reads_and_counts_and_sends_nothing(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS, topics=[topic()], merged=[7])
        summary = go(ctx, dry_run=True, env={})
        assert ctx["desk"].requests == []
        assert summary["wanted"] == 6 and summary["topics"] == 1 and summary["merged_papers"] == 1
        assert "sent" not in summary

    def test_dry_run_through_the_command_line_prints_json(self, monkeypatch, tmp_path, capsys):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS)
        monkeypatch.delenv("DESK_FEED_SECRET", raising=False)
        assert desk_feed.main(["--dry-run", "--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 0
        assert json.loads(capsys.readouterr().out)["wanted"] == 5
        assert ctx["desk"].requests == []

    def test_a_missing_origin_or_secret_is_an_error_and_a_failure_exits_1(self, monkeypatch, tmp_path, capsys):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS)
        for env in ({}, {"DESK_ORIGIN": "https://desk.example"}, {"DESK_FEED_SECRET": "x"}, {"DESK_ORIGIN": "http://desk.example", "DESK_FEED_SECRET": "x"},
                    {"DESK_ORIGIN": "https://desk.example/path", "DESK_FEED_SECRET": "x"}):
            with pytest.raises(FeedError):
                go(ctx, env=env)
        monkeypatch.delenv("DESK_ORIGIN", raising=False)
        assert desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 1
        assert "DESK_ORIGIN" in capsys.readouterr().err
        assert ctx["desk"].requests == []

    def test_first_run_fills_the_queue_and_the_second_run_sends_nothing(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS, topics=[topic()], merged=[7])
        first = go(ctx)
        assert first["changed"]["upserted"] == 6 and first["requests"] == 1
        assert sorted(ctx["desk"].papers) == ["PMC1", "PMC2", "PMC3", "PMC4", "PMC5", "PMC6"]
        assert {p["lane"] for p in ctx["desk"].papers.values()} == {"general", "sponsor"}
        assert {n: p["rank"] for n, p in ctx["desk"].papers.items()} == {"PMC1": 1, "PMC4": 2, "PMC6": 3, "PMC2": 4, "PMC5": 5, "PMC3": 6}
        ctx["desk"].requests.clear()
        second = go(ctx)
        assert second["requests"] == 0 and second["sent"] == {"done": 0, "return_prs": 0, "remove": 0, "upsert": 0}
        assert {r["op"] for r in ctx["desk"].requests} == {"papers", "leases"}

    def test_leases_are_listed_before_the_pull_request_snapshot(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS)
        order = []
        real_post, real_github = desk_feed.Desk.post, paper_search._github
        monkeypatch.setattr(desk_feed.Desk, "post", lambda self, body: order.append(body["op"]) or real_post(self, body))
        monkeypatch.setattr(paper_search, "_github", lambda path: order.append("github") or real_github(path))
        go(ctx)
        assert order.index("leases") < order.index("github")

    def test_a_merged_pull_request_ends_done_and_a_closed_one_returns_the_paper(self, monkeypatch, tmp_path):
        results = {"qa": [pmc(1), pmc(2), pmc(3)], "qb": []}
        pulls = {31: {"number": 31, "state": "closed", "merged": True, "base": {"ref": "main"}, "head": {"ref": "PMC1"}, "title": "PMC1: x"},
                 32: {"number": 32, "state": "closed", "merged": False, "head": {"ref": "PMC2"}, "title": "PMC2: x"}}
        ctx = setup_run(monkeypatch, tmp_path, results, pull_by_number=pulls)
        go(ctx)
        (tmp_path / "papers" / "PMC1").mkdir()
        (tmp_path / "papers" / "PMC1" / "paper.yaml").write_text("paper_id: PMC1\n")
        ctx["desk"].leases = {31: "PMC1", 32: "PMC2", 33: "PMC3"}
        open_pull = {"number": 33, "state": "open", "head": {"ref": "PMC3"}, "title": "PMC3: x"}
        monkeypatch.setattr(paper_search, "_github", lambda path: [open_pull] if path.startswith("pulls?") else pulls[int(path.split("/")[1])])
        summary = go(ctx)
        assert summary["changed"] == {"upserted": 0, "done": 1, "removed": 0, "returned": 1}
        assert ctx["desk"].papers["PMC1"]["state"] == "done"
        assert ctx["desk"].leases == {33: "PMC3"}
        assert ctx["desk"].papers["PMC2"]["state"] == "queued"

    def test_an_open_pull_request_by_someone_else_takes_its_paper_off_the_queue(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1), pmc(2)], "qb": []})
        go(ctx)
        other = {"number": 40, "state": "open", "head": {"ref": "PMC2"}, "title": "PMC2: x"}
        fake_github(monkeypatch, [other])
        assert go(ctx)["changed"]["removed"] == 1
        assert list(ctx["desk"].papers) == ["PMC1"]

    def test_a_pull_request_takes_a_paper_only_when_branch_and_title_both_name_it(self):
        pulls = [{"number": 1, "head": {"ref": "PMC1"}, "title": "PMC2: x"}, {"number": 2, "head": {"ref": "PMC3"}, "title": "unrelated"},
                 {"number": 3, "head": {"ref": "other"}, "title": "PMC4: x"}, {"number": 4, "head": {"ref": "PMC5"}, "title": "PMC5: x"}]
        assert desk_feed.claimed_papers(pulls, NOW) == {"PMC5"}

    def test_a_paper_that_reached_main_is_marked_done(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1), pmc(2)], "qb": []})
        go(ctx)
        (tmp_path / "papers" / "PMC2").mkdir()
        (tmp_path / "papers" / "PMC2" / "paper.yaml").write_text("paper_id: PMC2\n")
        assert go(ctx)["changed"]["done"] == 1
        assert ctx["desk"].papers["PMC2"]["state"] == "done"

    def broken_search(self, monkeypatch, make):
        monkeypatch.setattr(paper_search, "search", lambda query, *a, **k: make(query))

    def test_removals_up_to_a_tenth_of_the_held_papers_are_sent(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 101)], "qb": []})
        go(ctx)
        fake_search(monkeypatch, {"qa": [pmc(n) for n in range(1, 91)], "qb": []})
        summary = go(ctx)
        assert summary["changed"]["removed"] == 10 and len(ctx["desk"].papers) == 90 and summary["refusals"] == []

    def test_a_search_error_a_short_answer_or_zero_rows_never_delete_the_queue(self, monkeypatch, tmp_path, capsys):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 31)], "qb": []})
        go(ctx)
        held = dict(ctx["desk"].papers)

        def refuse(query):
            raise SearchError("connection reset")

        short = lambda q: {"papers": [pmc(n) for n in range(1, 11)] if q == "qa" else [], "hit_count": 5000 if q == "qa" else 0}
        zero = lambda q: {"papers": [], "hit_count": 0}
        for make, message in ((refuse, "connection reset"), (short, "fewer than the 200 expected"), (zero, "returned no rows")):
            self.broken_search(monkeypatch, make)
            summary = go(ctx)
            assert ctx["desk"].papers == held and any(message in r for r in summary["refusals"])
            assert not [r for r in ctx["desk"].requests if r["op"] == "apply" and "remove" in r]
        self.broken_search(monkeypatch, refuse)
        assert desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 1
        assert "connection reset" in capsys.readouterr().err

    def test_a_dry_run_search_error_still_stops(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS)
        self.broken_search(monkeypatch, lambda q: (_ for _ in ()).throw(SearchError("connection reset")))
        with pytest.raises(SearchError):
            go(ctx, dry_run=True, env={})
        assert desk_feed.main(["--dry-run", "--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 1

    def test_a_failed_search_still_sends_done_and_returned_but_no_upserts_or_removals(self, monkeypatch, tmp_path, capsys):
        pulls = {32: {"number": 32, "state": "closed", "merged": False}}
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(1), pmc(2), pmc(3)], "qb": []}, pull_by_number=pulls)
        go(ctx)
        (tmp_path / "papers" / "PMC1").mkdir()
        (tmp_path / "papers" / "PMC1" / "paper.yaml").write_text("paper_id: PMC1\n")
        ctx["desk"].leases = {32: "PMC2"}
        self.broken_search(monkeypatch, lambda q: (_ for _ in ()).throw(SearchError("connection reset")))
        assert desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 1
        assert ctx["desk"].papers["PMC1"]["state"] == "done" and ctx["desk"].leases == {} and sorted(ctx["desk"].papers) == ["PMC1", "PMC2", "PMC3"]
        assert "connection reset" in capsys.readouterr().err

    def test_the_cap_withholds_only_removals_and_exits_1(self, monkeypatch, tmp_path, capsys):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 101)], "qb": []})
        go(ctx)
        fake_search(monkeypatch, {"qa": [pmc(n) for n in range(1, 80)] + [pmc(500)], "qb": []})
        (tmp_path / "papers" / "PMC1").mkdir()
        (tmp_path / "papers" / "PMC1" / "paper.yaml").write_text("paper_id: PMC1\n")
        assert desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 1
        assert len(ctx["desk"].papers) == 101 and ctx["desk"].papers["PMC1"]["state"] == "done" and "PMC500" in ctx["desk"].papers
        err = capsys.readouterr().err
        assert "21 papers to delete of 100 held exceed the limit of 10" in err and "21 remove items withheld" in err

    def test_a_short_source_sends_its_rows_and_withholds_removals(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 21)], "qb": []})
        go(ctx)
        rows = {"qa": {"papers": [pmc(n) for n in range(1, 6)] + [pmc(99)], "hit_count": 5000}, "qb": {"papers": [], "hit_count": 0}}
        monkeypatch.setattr(paper_search, "search", lambda q, *a, **k: rows[q])
        summary = go(ctx)
        assert "PMC99" in ctx["desk"].papers and len(ctx["desk"].papers) == 21 and summary["sent"]["remove"] == 0
        assert any("fewer than the 200 expected" in r for r in summary["refusals"])

    def test_leased_papers_under_open_pull_requests_do_not_count_and_the_feed_runs_twice(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 101)], "qb": []})
        go(ctx)
        opened = [{"number": 1000 + n, "head": {"ref": f"PMC{n}"}, "title": f"PMC{n}: x", "state": "open"} for n in range(1, 31)]
        pulls = {2000: {"number": 2000, "state": "closed", "merged": True, "base": {"ref": "main"}},
                 2001: {"number": 2001, "state": "closed", "merged": False}}
        (tmp_path / "papers" / "PMC90").mkdir()
        (tmp_path / "papers" / "PMC90" / "paper.yaml").write_text("paper_id: PMC90\n")
        ctx["desk"].leases = {**{1000 + n: f"PMC{n}" for n in range(1, 31)}, 2000: "PMC90", 2001: "PMC91"}
        fake_search(monkeypatch, {"qa": [pmc(n) for n in range(1, 101)], "qb": []})
        monkeypatch.setattr(paper_search, "_github", lambda path: opened if path.startswith("pulls?") else pulls[int(path.split("/")[1])])
        codes = [desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) for _ in range(2)]
        assert codes == [0, 0]
        assert ctx["desk"].papers["PMC90"]["state"] == "done" and 2000 not in ctx["desk"].leases and 2001 not in ctx["desk"].leases
        assert all(f"PMC{n}" in ctx["desk"].papers for n in range(1, 31))

    def test_stranger_pull_requests_naming_queued_papers_do_not_freeze_the_feed(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 201)], "qb": []})
        go(ctx)
        strangers = [{"number": 1000 + n, "head": {"ref": f"PMC{n}"}, "title": f"PMC{n}: x", "state": "open"} for n in range(1, 42)]
        fake_github(monkeypatch, strangers)
        assert [desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) for _ in range(2)] == [0, 0]
        assert len(ctx["desk"].papers) == 159

    def test_a_topic_that_expired_with_sixty_held_rows_is_removed_without_a_refusal(self, monkeypatch, tmp_path, capsys):
        results = {"qa": [pmc(n) for n in range(1, 201)], "qb": [], "qt": [pmc(n) for n in range(1001, 1061)]}
        ctx = setup_run(monkeypatch, tmp_path, results, topics=[topic()])
        go(ctx)
        assert len(ctx["desk"].papers) == 260
        ctx["topics"] = topics_file(tmp_path, [topic(expires=TODAY - timedelta(days=1))])
        assert desk_feed.main(["--topics", str(ctx["topics"]), "--papers-root", str(ctx["root"])]) == 0
        assert len(ctx["desk"].papers) == 200 and "60 papers of source 't1'" in capsys.readouterr().err

    def test_21_of_200_drifting_out_of_a_full_window_withhold_removals_and_exit_1(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 201)], "qb": []})
        go(ctx)
        fake_search(monkeypatch, {"qa": [pmc(n) for n in range(22, 222)], "qb": []})
        summary = go(ctx)
        assert len(ctx["desk"].papers) == 221 and summary["sent"]["upsert"] == 21 and summary["sent"]["remove"] == 0
        assert any("21 papers to delete of 200 held exceed the limit of 20" in r for r in summary["refusals"])

    def test_a_small_queue_may_lose_up_to_the_floor(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, {"qa": [pmc(n) for n in range(1, 9)], "qb": []})
        go(ctx)
        fake_search(monkeypatch, {"qa": [pmc(20)], "qb": []})
        assert go(ctx)["changed"]["removed"] == 8

    def test_an_incomplete_pull_request_snapshot_stops_the_run_before_anything_is_sent(self, monkeypatch, tmp_path):
        ctx = setup_run(monkeypatch, tmp_path, RESULTS)
        full = [{"number": n} for n in range(1, 1001)]
        fake_github(monkeypatch, full)
        with pytest.raises(FeedError, match="partial"):
            go(ctx)
        assert not [r for r in ctx["desk"].requests if r["op"] == "apply"]

    def test_stale_drafts_do_not_claim_papers(self):
        old = (NOW - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        new = (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        pulls = [{"number": 1, "draft": True, "updated_at": old, "head": {"ref": "PMC1"}, "title": "PMC1: x"},
                 {"number": 2, "draft": True, "updated_at": new, "head": {"ref": "PMC2"}, "title": "PMC2: x"},
                 {"number": 3, "draft": False, "updated_at": old, "head": {"ref": "PMC3"}, "title": "PMC3: x"},
                 {"number": 4, "head": {"ref": "PPR9"}, "title": "PPR9: x"}]
        assert desk_feed.claimed_papers(pulls, NOW) == {"PMC2", "PMC3"}


class TestRealSearch:
    """The feed reaches Europe PMC only through paper_search.search, so its query builder and licence check apply."""

    def record(self, n, licence):
        return {"pmcid": f"PMC{n}", "id": f"{n}", "title": f"Title {n}", "license": licence, "source": "MED", "journalInfo": {"journal": {"title": "J"}}}

    def run_with(self, monkeypatch, tmp_path, records):
        queries = []

        def page(query, cursor, size):
            queries.append(query)
            return {"hitCount": len(records), "resultList": {"result": records}, "nextCursorMark": None}

        monkeypatch.setattr(paper_search, "_page", page)
        monkeypatch.setattr(paper_search, "load_sets", lambda: {"alpha": SETS["alpha"]})
        fake_github(monkeypatch)
        root = tmp_path / "papers"
        root.mkdir()
        monkeypatch.setattr(desk_feed.Desk, "post", lambda self, body: pytest.fail("sent"))
        summary = desk_feed.run(topics_file(tmp_path, [topic(query='cancer OR "x y"')]), root, True, {})
        return summary, queries

    def test_queries_are_built_with_the_licence_filter_and_the_topic_in_parentheses(self, monkeypatch, tmp_path):
        summary, queries = self.run_with(monkeypatch, tmp_path, [self.record(1, "cc by")])
        assert queries[0].startswith("(qa) AND ") and queries[1].startswith('(cancer OR "x y") AND ')
        assert all('LICENSE:"cc0" OR LICENSE:"cc by"' in q for q in queries)
        assert summary["wanted"] == 1

    def test_a_record_outside_the_reuse_licences_stops_the_feed(self, monkeypatch, tmp_path):
        with pytest.raises(SearchError, match="outside"):
            self.run_with(monkeypatch, tmp_path, [self.record(1, "cc by-nc")])


class TestDeskTransport:
    def real_post(self, monkeypatch, behaviour):
        seen = {}

        def opened(self, request, timeout=None):
            seen.update(url=request.full_url, headers=dict(request.header_items()), body=request.data)
            return behaviour(request)

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", opened)
        return seen

    class Reply:
        def __init__(self, raw):
            self.raw = raw

        def read(self, n=-1):
            return self.raw[:n]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def test_a_request_goes_to_the_desk_only_with_the_secret_and_no_other_detail(self, monkeypatch):
        seen = self.real_post(monkeypatch, lambda r: self.Reply(b'{"ok": true}'))
        assert desk_feed.Desk("https://desk.example", "s3cret").post({"op": "papers", "after": ""}) == {"ok": True}
        assert seen["url"] == "https://desk.example/v1/feed"
        headers = {k.lower(): v for k, v in seen["headers"].items()}
        assert headers["authorization"] == "Bearer s3cret" and headers["user-agent"] == "Python-urllib/3"
        assert set(headers) == {"content-type", "authorization", "user-agent"}

    def test_errors_carry_a_status_and_a_fixed_code_never_desk_text_or_the_secret(self, monkeypatch):
        def refuse(request):
            raise urllib.error.HTTPError(request.full_url, 400, "x", {}, __import__("io").BytesIO(b'{"error": "bad_request"}'))

        self.real_post(monkeypatch, refuse)
        with pytest.raises(FeedError) as e:
            desk_feed.Desk("https://desk.example", "s3cret").post({})
        assert str(e.value) == "the desk answered 400 bad_request"

        def hostile(request):
            raise urllib.error.HTTPError(request.full_url, 500, "x", {}, __import__("io").BytesIO(b'{"error": "<script>s3cret"}'))

        self.real_post(monkeypatch, hostile)
        with pytest.raises(FeedError) as e:
            desk_feed.Desk("https://desk.example", "s3cret").post({})
        assert str(e.value) == "the desk answered 500" and "s3cret" not in str(e.value)

    def test_an_answer_that_is_not_an_object_is_an_error(self, monkeypatch):
        self.real_post(monkeypatch, lambda r: self.Reply(b"[1]"))
        with pytest.raises(FeedError, match="not a JSON object"):
            desk_feed.Desk("https://desk.example", "x").post({})

    def test_paging_follows_the_cursor_and_refuses_a_malformed_page(self, monkeypatch):
        desk = desk_feed.Desk("https://desk.example", "x")
        pages = iter([{"papers": [{"paper": "PMC1"}], "more": True}, {"papers": [{"paper": "PMC2"}], "more": False}])
        cursors = []
        monkeypatch.setattr(desk_feed.Desk, "post", lambda self, body: cursors.append(body["after"]) or next(pages))
        assert [r["paper"] for r in desk.pages("papers", "papers", "paper")] == ["PMC1", "PMC2"] and cursors == ["", "PMC1"]
        monkeypatch.setattr(desk_feed.Desk, "post", lambda self, body: {"papers": "x", "more": False})
        with pytest.raises(FeedError, match="malformed"):
            desk.pages("papers", "papers", "paper")
