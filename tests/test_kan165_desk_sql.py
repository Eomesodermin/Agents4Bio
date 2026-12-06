"""KAN-165: the desk's schema and named statements, run against SQLite through Python's sqlite3."""

from __future__ import annotations

from pathlib import Path
import re
import sqlite3
import threading

import pytest

DESK = Path(__file__).resolve().parents[1] / "desk"
HOUR, DAY = 3600, 86400
GRACE = 120
T0 = 1_800_000_000
CAP = 2


def load_statements() -> dict[str, str]:
    out = {}
    for block in re.split(r"^-- name: ", (DESK / "statements.sql").read_text(encoding="utf-8"), flags=re.M)[1:]:
        name, _, rest = block.partition("\n")
        out[name.strip()] = "\n".join(line for line in rest.splitlines() if not line.startswith("--")).strip()
    return out


STATEMENTS = load_statements()


class Desk:
    def __init__(self, path):
        self.path = str(path)
        self.con = self.connect()
        self.con.executescript((DESK / "schema.sql").read_text(encoding="utf-8"))

    def connect(self):
        return sqlite3.connect(self.path, isolation_level=None, timeout=30, check_same_thread=False)

    def run(self, name, *params, con=None):
        return (con or self.con).execute(STATEMENTS[name], params).fetchall()

    def sql(self, text, *params):
        return self.con.execute(text, params).fetchall()

    def paper(self, pid, rank, lane="general", topic=None, state="queued"):
        self.sql("INSERT INTO papers VALUES (?,?,?,?,?,?,?)", pid, f"Invented title {pid}", lane, topic, "starter", rank + 1, state)

    def take(self, gh, now, lid=None, cap=CAP, **kw):
        lid = lid or f"{gh}{now}".ljust(32, "0")[:32]
        if "paper" in kw:
            return self.run("take_paper", lid, gh, now, cap, kw["paper"])
        if kw.get("lane") == "sponsor":
            return self.run("take_sponsor", lid, gh, now, cap, kw["topic"])
        if "set" in kw:
            return self.run("take_general_set", lid, gh, now, cap, kw["set"])
        return self.run("take_general", lid, gh, now, cap)

    def retake(self, gh, now, via):
        return self.take(gh, now, **({"paper": "PMC1"} if via == "paper" else {}))

    def lease(self, pid):
        return self.sql("SELECT gh_id, lease_id, expires_at, max_until, pr FROM leases WHERE paper_id=?", pid)


VIA = pytest.mark.parametrize("via", ["paper", "next"])


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path / "desk.db")


def test_statements_parse_and_stay_under_the_parameter_limit(desk):
    assert {"take_general", "take_general_set", "take_sponsor", "take_paper", "beat", "release_delete", "expire_to_hold", "stats"} <= set(STATEMENTS)
    for name, text in STATEMENTS.items():
        assert not re.search(r":[A-Za-z]", text.replace("':'", "")), f"{name} uses a named parameter"
        indexes = [int(n) for n in re.findall(r"\?(\d+)", text)]
        assert max(indexes, default=0) <= 100
        desk.con.execute("EXPLAIN " + text, tuple(range(max(indexes, default=0))))


def test_exactly_one_of_two_takers_gets_the_paper(desk):
    desk.paper("PMC1", 1)
    assert len(desk.take(1, T0)) == 1
    assert desk.take(2, T0) == []
    assert desk.lease("PMC1")[0][0] == 1


def test_race_for_one_paper_has_one_winner(desk):
    desk.paper("PMC1", 1)
    barrier, wins = threading.Barrier(8), []

    def taker(gh):
        con = desk.connect()
        barrier.wait()
        wins.append((gh, desk.run("take_paper", f"{gh:032x}", gh, T0, CAP, "PMC1", con=con)))

    threads = [threading.Thread(target=taker, args=(gh,)) for gh in range(1, 9)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(bool(rows) for _, rows in wins) == 1


def test_cap_applies_to_a_named_take_too(desk):
    for i in range(4):
        desk.paper(f"PMC{i}", i)
    assert [len(desk.take(1, T0 + i, paper=f"PMC{i}")) for i in range(4)] == [1, 1, 0, 0]


def test_cap_holds_in_one_statement_even_under_a_race(desk):
    for i in range(6):
        desk.paper(f"PMC{i}", i)
    barrier = threading.Barrier(6)

    def taker(i):
        con = desk.connect()
        barrier.wait()
        desk.run("take_general", f"{i:032x}", 7, T0, CAP, con=con)

    threads = [threading.Thread(target=taker, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert desk.sql("SELECT COUNT(*) FROM leases WHERE gh_id=7") == [(CAP,)]


def test_cap_counts_pr_open_leases_and_ignores_expired_ones(desk):
    for i in range(4):
        desk.paper(f"PMC{i}", i)
    a, b = desk.take(1, T0)[0], desk.take(1, T0 + 1)[0]
    assert desk.take(1, T0 + 2) == []
    desk.run("mark_pr_open", a[1], 1, T0 + 3, 12)
    later = T0 + 2 * DAY
    assert len(desk.lease(a[0])) == 1 and desk.lease(a[0])[0][4] == 12
    assert len(desk.take(1, later)) == 1
    assert desk.take(1, later + 1) == []


def test_expired_lease_is_overwritten_by_another_account_and_the_old_one_gets_a_hold(desk):
    desk.paper("PMC1", 1)
    first = desk.take(1, T0)[0]
    assert desk.take(2, T0 + 5400 + 119) == []
    second = desk.take(2, T0 + 5400 + 120)[0]
    assert second[1] != first[1] and desk.lease("PMC1")[0][0] == 2
    assert desk.sql("SELECT gh_id, until FROM holds WHERE paper_id='PMC1'") == [(1, first[2] + DAY)]


@VIA
def test_same_account_cannot_retake_during_its_hold(desk, via):
    desk.paper("PMC1", 1)
    first = desk.take(1, T0)[0]
    expiry = first[2]
    assert desk.retake(1, expiry, via) == []
    desk.run("expire_to_hold", expiry + 1)
    desk.run("sweep_leases", expiry + 1)
    assert desk.lease("PMC1") == []
    assert desk.retake(1, expiry + HOUR, via) == []
    assert desk.retake(1, expiry + DAY - 1, via) == []
    assert len(desk.retake(1, expiry + DAY, via)) == 1
    assert len(desk.retake(2, expiry + HOUR, via)) == 0


@VIA
def test_hold_after_takeover_blocks_the_old_account_but_not_others(desk, via):
    desk.paper("PMC1", 1)
    desk.take(1, T0)
    second = desk.take(2, T0 + 6000)[0]
    assert desk.retake(1, second[2] + 1, via) == []
    assert len(desk.retake(3, second[2] + GRACE, via)) == 1


@VIA
def test_hold_after_the_twelve_hour_cap(desk, via):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    now = T0
    while now < lease[3]:
        now = min(now + HOUR, lease[3])
        desk.run("beat", lease[1], 1, now)
    assert desk.retake(1, lease[3], via) == []
    desk.run("expire_to_hold", lease[3] + 1)
    desk.run("sweep_leases", lease[3] + 1)
    assert desk.retake(1, lease[3] + HOUR, via) == []


@VIA
def test_decline_affects_only_that_account_and_expires(desk, via):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    now = T0 + 10
    desk.run("release_hold", lease[1], 1, now)
    desk.run("release_decline", lease[1], 1, now, 20)
    desk.run("release_delete", lease[1], 1, now)
    assert desk.lease("PMC1") == []
    assert desk.retake(1, now + 2 * DAY, via) == []
    assert desk.retake(1, now + 29 * DAY, via) == []
    assert len(desk.take(2, now + 1)) == 1
    desk.sql("DELETE FROM leases")
    desk.run("sweep_holds", now + 31 * DAY)
    assert len(desk.retake(1, now + 31 * DAY, via)) == 1


def test_an_account_at_its_most_active_declines_records_no_further_decline(desk):
    for i in range(1, 4):
        desk.paper(f"PMC{i}", i)
    for i in range(3):
        lease = desk.take(1, T0 + i)[0]
        desk.run("release_hold", lease[1], 1, T0 + i)
        desk.run("release_decline", lease[1], 1, T0 + i, 2)
        desk.run("release_delete", lease[1], 1, T0 + i)
    assert [r[0] for r in desk.sql("SELECT paper_id FROM declines ORDER BY paper_id")] == ["PMC1", "PMC2"]
    assert len(desk.sql("SELECT * FROM holds")) == 3
    desk.run("sweep_declines", T0 + 31 * DAY)
    lease = desk.take(1, T0 + 31 * DAY, paper="PMC1")
    desk.run("release_decline", lease[0][1], 1, T0 + 31 * DAY, 2)
    assert len(desk.sql("SELECT * FROM declines")) == 1


def test_decline_by_a_non_owner_writes_nothing(desk):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    desk.run("release_decline", lease[1], 2, T0 + 1, 20)
    assert desk.sql("SELECT * FROM declines") == []


def test_beat_extends_but_never_past_max_until(desk):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    assert desk.run("beat", lease[1], 1, T0 + 3000) == [(T0 + 3000 + 5400, lease[3], 0)]
    now = T0
    while now + 5400 < lease[3] - 100:
        now += 5000
        assert desk.run("beat", lease[1], 1, now)
    assert desk.run("beat", lease[1], 1, lease[3] - 100) == [(lease[3], lease[3], 0)]
    assert desk.lease("PMC1")[0][2] == lease[3]


def test_beat_fails_for_a_non_owner_or_an_expired_lease(desk):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    assert desk.run("beat", lease[1], 2, T0 + 10) == []
    assert desk.run("beat", "0" * 32, 1, T0 + 10) == []
    assert desk.run("beat", lease[1], 1, lease[2]) == []
    assert desk.lease("PMC1")[0][2] == lease[2]


def test_release_by_a_non_owner_changes_nothing(desk):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    before = desk.lease("PMC1")
    for name in ("release_hold", "release_decline", "release_delete"):
        desk.run(name, lease[1], 2, T0 + 10, *([20] if name == "release_decline" else []))
    assert desk.lease("PMC1") == before
    assert desk.sql("SELECT * FROM holds") == [] and desk.sql("SELECT * FROM declines") == []


@VIA
def test_release_by_the_owner_frees_the_paper_for_others_not_for_itself(desk, via):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    for name in ("release_hold", "release_delete"):
        desk.run(name, lease[1], 1, T0 + 10)
    assert desk.retake(1, T0 + 20, via) == []
    assert len(desk.retake(2, T0 + 20, via)) == 1


@VIA
def test_releasing_just_before_the_cap_does_not_reset_it(desk, via):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    now = lease[3] - 60
    desk.run("release_hold", lease[1], 1, now)
    desk.run("release_delete", lease[1], 1, now)
    assert desk.retake(1, now + 1, via) == []


@VIA
def test_releasing_an_expired_lease_keeps_the_hold(desk, via):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    for name in ("release_hold", "release_delete"):
        desk.run(name, lease[1], 1, lease[2] + 5)
    assert len(desk.lease("PMC1")) == 1
    assert desk.retake(1, lease[2] + 10, via) == []


def test_a_fake_pr_number_alone_never_sets_pr_open(desk):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    assert "SET expires_at" in STATEMENTS["beat"] and "pr =" not in STATEMENTS["beat"]
    desk.run("beat", lease[1], 1, T0 + 10)
    assert desk.lease("PMC1")[0][4] is None
    assert desk.run("mark_pr_open", lease[1], 2, T0 + 10, 99) == []
    assert desk.run("mark_pr_open", lease[1], 1, desk.lease("PMC1")[0][2], 99) == []
    assert desk.lease("PMC1")[0][4] is None
    assert desk.run("mark_pr_open", lease[1], 1, T0 + 10, 99) == [("PMC1", 99)]


def test_pr_checks_are_limited_to_three_per_lease(desk):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    assert [bool(desk.run("pr_check", lease[1], 1, T0 + i)) for i in range(5)] == [True] * 3 + [False] * 2
    assert desk.run("pr_check", lease[1], 2, T0 + 1) == []


def test_pr_open_lease_is_not_overwritten_swept_or_released_and_is_counted(desk):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    desk.run("mark_pr_open", lease[1], 1, T0 + 1, 5)
    late = T0 + 3 * DAY
    assert desk.take(2, late, paper="PMC1") == []
    desk.run("expire_to_hold", late)
    desk.run("sweep_leases", late)
    for name in ("release_hold", "release_decline", "release_delete"):
        desk.run(name, lease[1], 1, T0 + 2, *([20] if name == "release_decline" else []))
    assert desk.lease("PMC1")[0][4] == 5
    desk.run("meta_leases_held", late)
    assert desk.run("stats") == [("leases_held", 1)]


@VIA
def test_done_paper_is_never_leased(desk, via):
    desk.paper("PMC1", 1, state="done")
    assert desk.retake(1, T0, via) == []
    assert desk.lease("PMC1") == []


def test_take_follows_rank_lane_and_topic(desk):
    desk.paper("PMC1", 3)
    desk.paper("PMC2", 1, lane="sponsor", topic="t1")
    desk.paper("PMC3", 2, lane="sponsor", topic="t2")
    assert desk.take(1, T0)[0][0] == "PMC1"
    assert desk.take(2, T0, lane="sponsor", topic="t2")[0][0] == "PMC3"
    assert desk.take(3, T0, lane="sponsor", topic="t1")[0][0] == "PMC2"


def test_sweep_clears_expired_rows_and_meta_feeds_stats(desk):
    for i, state in enumerate(("queued", "queued", "done")):
        desk.paper(f"PMC{i}", i, state=state)
    desk.take(1, T0)
    desk.sql("INSERT INTO counters VALUES ('next:1:1', 3, ?)", T0 + 10)
    desk.sql("INSERT INTO verifies VALUES ('v', 1, 0, ?)", T0 + 10)
    desk.sql("INSERT INTO declines VALUES ('PMC9', 1, ?)", T0 + 10)
    now = T0 + 10 * DAY
    for name in ("expire_to_hold", "sweep_leases", "sweep_holds", "sweep_declines", "sweep_counters", "sweep_verifies"):
        desk.run(name, now)
    for table in ("leases", "holds", "declines", "counters", "verifies"):
        assert desk.sql(f"SELECT COUNT(*) FROM {table}") == [(0,)]
    for name in ("meta_leases_held", "meta_queue_length", "meta_updated"):
        desk.run(name, now)
    desk.run("meta_done")
    desk.run("meta_by_set")
    assert dict(desk.run("stats")) == {"leases_held": 0, "queue_length": 2, "done": 1, "set:starter": 2, "updated_at": now}
    assert "FROM meta" in STATEMENTS["stats"] and "papers" not in STATEMENTS["stats"]


def live(desk, gh, now):
    return desk.sql("SELECT COUNT(*) FROM leases WHERE gh_id=? AND expires_at > ?", gh, now)[0][0]


def test_cap_holds_when_the_bound_time_arrives_out_of_order(desk):
    for i in range(4):
        desk.paper(f"PMC{i}", i)
    a = desk.take(1, T0, lid="1" * 32)[0]
    desk.take(1, T0, lid="2" * 32)
    expiry = a[2]
    assert desk.take(1, expiry, lid="3" * 32) == []
    assert desk.run("beat", a[1], 1, expiry - 1)
    assert live(desk, 1, expiry - 1) == CAP
    assert desk.take(1, expiry + GRACE - 1, lid="4" * 32) == []


def test_cap_does_not_grow_with_backwards_now(desk):
    for i in range(8):
        desk.paper(f"PMC{i}", i)
    lids = [desk.take(1, T0, lid=f"{i:032x}")[0][1] for i in range(2)]
    now = T0
    for rnd in range(4):
        expiry = now + 5400
        for lid in lids:
            desk.run("beat", lid, 1, now)
        got = desk.take(1, expiry, lid=f"{100 + rnd:032x}")
        for lid in lids:
            desk.run("beat", lid, 1, expiry - 1)
        lids += [r[1] for r in got]
        now = expiry - 1
        assert live(desk, 1, now) <= CAP


@VIA
def test_a_stale_hold_does_not_abort_a_takeover(desk, via):
    desk.paper("PMC1", 1)
    desk.paper("PMC2", 2)
    first = desk.take(1, T0, lid="a" * 32)[0]
    desk.run("release_hold", first[1], 1, T0 + 60)
    desk.run("release_delete", first[1], 1, T0 + 60)
    again = desk.take(1, T0 + 60 + DAY, lid="b" * 32)[0]
    assert again[0] == "PMC1"
    taker = desk.retake(2, again[2] + GRACE, via)
    assert [r[0] for r in taker] == ["PMC1"]
    assert desk.sql("SELECT gh_id, until FROM holds WHERE paper_id='PMC1'") == [(1, again[2] + DAY)]


@VIA
def test_a_takeover_between_the_sweep_steps_does_not_abort(desk, via):
    desk.paper("PMC1", 1)
    first = desk.take(1, T0)[0]
    desk.run("expire_to_hold", first[2] + 5)
    assert len(desk.retake(2, first[2] + GRACE + 5, via)) == 1
    assert desk.sql("SELECT gh_id FROM holds WHERE paper_id='PMC1'") == [(1,)]


def test_a_new_holder_does_not_inherit_spent_pr_checks(desk):
    desk.paper("PMC1", 1)
    first = desk.take(1, T0)[0]
    assert [bool(desk.run("pr_check", first[1], 1, T0 + i)) for i in range(4)] == [True] * 3 + [False]
    second = desk.take(2, first[2] + GRACE)[0]
    assert desk.run("pr_check", second[1], 2, first[2] + GRACE + 1) == [("PMC1", 1)]


def test_mark_pr_open_refuses_bad_numbers_and_never_overwrites(desk):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    for bad in (0, -5, "12", 1.5, None):
        assert desk.run("mark_pr_open", lease[1], 1, T0 + 1, bad) == []
    assert desk.run("mark_pr_open", lease[1], 1, T0 + 1, 12) == [("PMC1", 12)]
    assert desk.run("mark_pr_open", lease[1], 1, T0 + 2, 13) == []
    assert desk.lease("PMC1")[0][4] == 12


def pr_open_leases(desk, n=2):
    out = []
    for i in range(n):
        desk.paper(f"PMC{i}", i)
        lease = desk.take(1, T0 + i)[0]
        desk.run("mark_pr_open", lease[1], 1, T0 + i, 10 + i)
        out.append(lease)
    return out


def test_pr_open_leases_count_toward_the_cap_of_a_named_take(desk):
    pr_open_leases(desk)
    desk.paper("PMC9", 9)
    later = T0 + 5 * DAY
    assert desk.take(1, later, paper="PMC9") == [] and desk.take(1, later) == []


def test_pr_open_leases_get_no_checks_holds_or_declines(desk):
    lease = pr_open_leases(desk, 1)[0]
    assert desk.run("pr_check", lease[1], 1, T0 + 5) == []
    desk.run("release_hold", lease[1], 1, T0 + 5)
    desk.run("release_decline", lease[1], 1, T0 + 5, 20)
    assert desk.sql("SELECT * FROM holds") == [] and desk.sql("SELECT * FROM declines") == []
    assert desk.sql("SELECT pr_checks FROM leases") == [(0,)]


def test_expire_to_hold_writes_holds_only_inside_the_window(desk):
    desk.paper("PMC1", 1)
    desk.paper("PMC2", 2)
    old = desk.take(1, T0)[0]
    recent = desk.take(2, T0 + 3 * DAY, paper="PMC2")[0]
    now = recent[2] + 10
    desk.run("expire_to_hold", now)
    assert desk.sql("SELECT paper_id, gh_id, until FROM holds") == [("PMC2", 2, recent[2] + DAY)]
    assert old[2] + DAY < now


def test_a_pull_request_lease_counts_and_holds_for_seven_days_then_the_sweep_ends_it_with_a_hold(desk):
    desk.paper("PMC1", 1)
    desk.paper("PMC2", 2)
    desk.paper("PMC3", 3)
    lease = desk.take(1, T0)[0]
    desk.run("mark_pr_open", lease[1], 1, T0 + 1, 5)
    desk.take(1, T0 + 2, paper="PMC2")
    inside = T0 + 7 * DAY - 1
    assert desk.run("lease_count", 1, inside) == [(1,)]
    assert desk.take(2, inside, paper="PMC1") == []
    after = T0 + 7 * DAY + GRACE
    assert desk.run("lease_count", 1, after) == [(0,)]
    desk.run("expire_pr_to_hold", after - GRACE)
    assert desk.sql("SELECT paper_id, gh_id, until FROM holds") == [("PMC1", 1, T0 + 8 * DAY)]
    desk.run("sweep_pr_leases", after - GRACE)
    assert desk.lease("PMC1") == []
    assert desk.take(1, after, paper="PMC1") == []
    assert desk.take(2, after, paper="PMC1")[0][0] == "PMC1"


def test_a_takeover_of_an_old_pull_request_lease_holds_off_its_account(desk):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    desk.run("mark_pr_open", lease[1], 1, T0 + 1, 5)
    late = T0 + 7 * DAY + GRACE + 1
    assert desk.take(2, late, paper="PMC1")[0][0] == "PMC1"
    assert desk.sql("SELECT gh_id, until FROM holds WHERE paper_id='PMC1'") == [(1, T0 + 8 * DAY)]


def test_a_pull_request_number_is_on_one_lease_only(desk):
    desk.paper("PMC1", 1)
    desk.paper("PMC2", 2)
    one, two = desk.take(1, T0)[0], desk.take(1, T0 + 1)[0]
    assert desk.run("mark_pr_open", one[1], 1, T0 + 2, 5) != []
    assert desk.run("mark_pr_open", two[1], 1, T0 + 2, 5) == []
    assert desk.run("mark_pr_open", two[1], 1, T0 + 2, 6) != []


def test_a_pr_check_can_be_refunded_but_never_below_zero(desk):
    desk.paper("PMC1", 1)
    lease = desk.take(1, T0)[0]
    desk.run("pr_check", lease[1], 1, T0 + 1)
    desk.run("pr_check_refund", lease[1], 1)
    desk.run("pr_check_refund", lease[1], 1)
    assert desk.sql("SELECT pr_checks FROM leases") == [(0,)]
    desk.run("pr_check_refund", lease[1], 2)
    assert desk.sql("SELECT pr_checks FROM leases") == [(0,)]


def test_the_sweep_removes_expired_keys(desk):
    desk.sql("INSERT INTO accounts VALUES (1, 'a', 0, 0)")
    desk.sql("INSERT INTO keys VALUES ('old', 1, 'lease', 0, ?)", T0 - 1)
    desk.sql("INSERT INTO keys VALUES ('live', 1, 'lease', 0, ?)", T0 + 1)
    desk.run("sweep_keys", T0)
    assert desk.sql("SELECT key_hash FROM keys") == [("live",)]


def test_set_and_topic_meta_rows_are_rebuilt_not_accumulated(desk):
    desk.sql("INSERT INTO papers VALUES ('PMC1', 't', 'sponsor', 't1', 'oldset', 1, 'queued')")
    desk.run("meta_by_set")
    desk.run("meta_topics")
    assert desk.run("active_topics") == [("topic:t1",)]
    desk.sql("UPDATE papers SET state='done'")
    desk.run("meta_clear_sets")
    desk.run("meta_by_set")
    desk.run("meta_clear_topics")
    desk.run("meta_topics")
    assert desk.run("active_topics") == []
    assert desk.sql("SELECT k FROM meta WHERE k LIKE 'set:%'") == []


@pytest.mark.parametrize("name, args", [("take_general", (1, 2)), ("take_general_set", (1, 2, "starter")), ("take_sponsor", (1, 2, "t1"))])
def test_the_pick_walks_an_index_in_rank_order_with_no_sort(desk, name, args):
    params = ("a" * 32, 1, T0, CAP, *args[2:])
    plan = " ".join(r[3] for r in desk.con.execute("EXPLAIN QUERY PLAN " + STATEMENTS[name], params))
    assert re.search(r"SEARCH p USING (COVERING )?INDEX papers_(lane|set|pick)", plan), plan
    assert "TEMP B-TREE" not in plan, plan
