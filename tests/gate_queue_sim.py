"""Event-driven model of one author's burst of pull requests through the real push bound, queue job and sweep.

The decision code is the repository's own (run_pushbound, run_queue_job, run_sweep, seconds_until_next_sweep). Only
GitHub is modelled: runs and comments live in memory, a workflow concurrency group keeps one running and one pending
job, and each job takes a fixed time. Times are seconds from the start of the model.
"""

from __future__ import annotations

import heapq
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import ci_paper_gate as gate  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402

BOT = {"id": gate.GITHUB_ACTIONS_BOT_ID, "type": "Bot", "login": gate.GITHUB_ACTIONS_BOT_LOGIN}
AUTHOR = {"id": 42, "login": "mallory"}
PUSHBOUND_S = 10
MERGE_REPORT_QUEUE_S = 45
QUEUE_JOB_S = 25
KICK_START_S = 15
SWEEP_WORK_S = 30


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class Sim:
    def __init__(
        self,
        n_prs: int,
        gate_s: int,
        *,
        interval_s: int | None = None,
        other_open_prs: int = 0,
        k: int = gate.MAX_CONCURRENT_GATES_PER_AUTHOR,
        prior_counted_runs: int = 0,
        cron_s: int | None = None,
    ) -> None:
        self.base = datetime.now(timezone.utc).replace(microsecond=0)
        self.t = 0.0
        self.gate_s, self.k = gate_s, k
        self.other_open_prs = other_open_prs
        self.interval_s = interval_s if interval_s is not None else sweep.sweep_interval_s(n_prs + other_open_prs)
        self.labels: dict[int, set[str]] = {n: set() for n in range(100, 100 + n_prs)}
        self.heap: list[tuple[float, int, str, Any]] = []
        self.seq = 0
        self.next_run_id = 1000
        self.runs: list[dict[str, Any]] = []
        self.prs = {
            100 + i: {"number": 100 + i, "state": "open", "draft": False, "base": {"ref": "main"},
                      "head": {"sha": f"{i + 1:040x}"}, "body": f"Paper {i}", "user": dict(AUTHOR)}
            for i in range(n_prs)
        }
        self.comments: dict[int, list[dict[str, Any]]] = {n: [] for n in self.prs}
        self.pb_free = 0.0
        self.pb_pending: int | None = None
        self.sweep_runs: list[dict[str, Any]] = []
        self.sweep_running: dict[str, Any] | None = None
        self.sweep_pending: dict[str, Any] | None = None
        self.sweep_start_scheduled = False
        self.sweep_work_times: list[float] = []
        self.gate_starts: dict[int, float] = {}
        self.gates_done_at: dict[int, float] = {}
        self.max_active_gates = 0
        self.light_jobs = 0
        self.api_calls = 0
        self.dispatched_gates = 0
        for i in range(prior_counted_runs):
            self.runs.append({"id": 10 + i, "event": "pull_request_target", "actor": "mallory", "status": "completed",
                              "conclusion": "success", "created_at": _iso(self.base - timedelta(minutes=10)),
                              "display_title": f"Paper gate #{9000 + i}", "pull_requests": []})
        if cron_s:
            for c in range(cron_s, 6 * 3600, cron_s):
                self.at(c, "kick", None)

    # -- plumbing
    def now(self) -> datetime:
        return self.base + timedelta(seconds=self.t)

    def at(self, when: float, kind: str, payload: Any) -> None:
        self.seq += 1
        heapq.heappush(self.heap, (when, self.seq, kind, payload))

    def new_run(self, event: str, title: str, **extra: Any) -> dict[str, Any]:
        self.next_run_id += 1
        run = {"id": self.next_run_id, "event": event, "actor": "mallory", "status": "in_progress", "conclusion": None,
               "created_at": _iso(self.now()), "run_started_at": _iso(self.now()), "updated_at": _iso(self.now()),
               "display_title": title, "pull_requests": [], **extra}
        self.runs.append(run)
        return run

    def finish(self, run: dict[str, Any], conclusion: str) -> None:
        run["status"], run["conclusion"], run["updated_at"] = "completed", conclusion, _iso(self.now())

    def title(self, n: int, with_author: bool) -> str:
        pr = self.prs[n]
        base = f"Paper gate #{n} {pr['head']['sha']}"
        return f"{base} {sweep.compute_body_hash(pr['body'])} id-{AUTHOR['id']}" if with_author else base

    def gated(self, n: int) -> bool:
        return any(sweep.STICKY_MARKER in c["body"] for c in self.comments[n])

    def set_sticky(self, n: int) -> None:
        self.labels[n].discard(gate.QUEUED_LABEL)
        pr = self.prs[n]
        footer = f"_mode: new · sha: {pr['head']['sha']} · body: {sweep.compute_body_hash(pr['body'])}_"
        self.comments[n] = [c for c in self.comments[n] if sweep.STICKY_MARKER not in c["body"]]
        self.comments[n].append({"id": 5000 + n, "user": BOT, "updated_at": _iso(self.now()),
                                 "body": f"{sweep.STICKY_MARKER}\nok\n\n{footer}"})

    def active_gates(self) -> int:
        return sum(1 for r in self.runs if r["status"] == "in_progress" and r.get("gate_running"))

    # -- inputs
    def push(self, n: int, when: float) -> None:
        self.at(when, "push", n)

    # -- event handlers
    def on_push(self, n: int) -> None:
        run = self.new_run("pull_request_target", self.title(n, False), pr=n,
                           queued_label=gate.QUEUED_LABEL in self.labels[n])
        if self.pb_free <= self.t and self.pb_pending is None:
            self.at(self.t, "pb_start", run)
            self.pb_free = self.t + PUSHBOUND_S
        else:
            if self.pb_pending is not None:
                dropped = next(r for r in self.runs if r["id"] == self.pb_pending)
                self.finish(dropped, "cancelled")
            self.pb_pending = run["id"]
            self.at(max(self.pb_free, self.t), "pb_start_pending", run)

    def on_pb_start_pending(self, run: dict[str, Any]) -> None:
        if run["status"] != "in_progress" or self.pb_pending != run["id"]:
            return
        self.pb_pending = None
        self.pb_free = self.t + PUSHBOUND_S
        self.at(self.t, "pb_start", run)

    def on_pb_start(self, run: dict[str, Any]) -> None:
        self.light_jobs += 1
        self.at(self.t + PUSHBOUND_S, "pb_done", run)

    def on_pb_done(self, run: dict[str, Any]) -> None:
        api = _GateAPI(self)
        os.environ["GITHUB_RUN_ID"] = str(run["id"])
        try:
            ok = gate.run_pushbound(api, "mallory", author_id=AUTHOR["id"])
        finally:
            os.environ.pop("GITHUB_RUN_ID", None)
        if ok:
            run["gate_running"] = True
            self.gate_starts[run["pr"]] = self.t
            self.max_active_gates = max(self.max_active_gates, self.active_gates())
            self.at(self.t + self.gate_s, "gate_done", run)
        elif not run["queued_label"]:
            self.light_jobs += 1
            self.at(self.t + QUEUE_JOB_S, "queue_job", (run, True))
        else:
            self.finish(run, "success")

    def on_gate_done(self, run: dict[str, Any]) -> None:
        self.set_sticky(run["pr"])
        self.gates_done_at[run["pr"]] = self.t
        run["gate_running"] = False
        self.light_jobs += 1
        self.at(self.t + MERGE_REPORT_QUEUE_S, "queue_job", (run, False))

    def on_queue_job(self, payload: tuple[dict[str, Any], bool]) -> None:
        run, refused = payload
        gate.run_queue_job(_GateAPI(self), run["pr"], refused)
        self.finish(run, "success")

    def on_kick(self, _payload: Any) -> None:
        self.next_run_id += 1
        run = {"id": self.next_run_id, "event": "workflow_dispatch", "status": "queued", "conclusion": None,
               "created_at": _iso(self.now()), "run_started_at": _iso(self.now()), "updated_at": _iso(self.now())}
        self.sweep_runs.append(run)
        if self.sweep_pending is not None:
            self.finish(self.sweep_pending, "cancelled")
        self.sweep_pending = run
        if self.sweep_running is None and not self.sweep_start_scheduled:
            self.sweep_start_scheduled = True
            self.at(self.t + KICK_START_S, "sweep_start", None)

    def on_sweep_start(self, _payload: Any) -> None:
        self.sweep_start_scheduled = False
        run, self.sweep_pending = self.sweep_pending, None
        if run is None:
            return
        self.sweep_running = run
        run.update(status="in_progress", run_started_at=_iso(self.now()), updated_at=_iso(self.now()))
        self.api_calls += 1
        page = sorted(self.sweep_runs, key=lambda r: r["id"], reverse=True)[: sweep.SWEEP_RUNS_PER_PAGE]
        wait = sweep.seconds_until_next_sweep(page, run["id"], self.now(), self.interval_s)
        self.at(self.t + wait, "sweep_work", run)

    def on_sweep_work(self, run: dict[str, Any]) -> None:
        self.sweep_work_times.append(self.t)
        api = _SweepAPI(self)
        sweep.run_sweep(api, now=self.now(), max_concurrent_per_author=self.k, prs=api.list_open_prs())
        self.api_calls += self.other_open_prs
        self.at(self.t + SWEEP_WORK_S, "sweep_done", run)

    def on_sweep_done(self, run: dict[str, Any]) -> None:
        self.finish(run, "success")
        self.sweep_running = None
        if self.sweep_pending is not None and not self.sweep_start_scheduled:
            self.sweep_start_scheduled = True
            self.at(self.t + 1, "sweep_start", None)

    def on_dispatch_done(self, run: dict[str, Any]) -> None:
        self.set_sticky(run["pr"])
        self.gates_done_at[run["pr"]] = self.t
        run["gate_running"] = False
        self.at(self.t + MERGE_REPORT_QUEUE_S, "queue_job", (run, False))

    def run(self, limit_s: float = 6 * 3600) -> "Sim":
        while self.heap:
            when, _, kind, payload = heapq.heappop(self.heap)
            if when > limit_s:
                break
            self.t = when
            getattr(self, f"on_{kind}")(payload)
        return self

    def drain_time_s(self) -> float:
        return max(self.gates_done_at.values()) if len(self.gates_done_at) == len(self.prs) else float("inf")

    def sweeps_per_hour_max(self) -> int:
        times = sorted(self.sweep_work_times)
        return max((sum(1 for u in times if t <= u < t + 3600) for t in times), default=0)


class _GateAPI(gate.GitHubAPI):
    def __init__(self, sim: Sim) -> None:
        super().__init__("owner/repo", token=None)
        self.sim = sim

    def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        raise AssertionError(f"unexpected request {method} {path}")

    def _listing(self, event: str, actor: str | None, per_page: int) -> list[dict[str, Any]]:
        self.sim.api_calls += 1
        hits = [r for r in self.sim.runs if r["event"] == event and (actor is None or r["actor"] == actor)]
        hits.sort(key=lambda r: r["id"], reverse=True)
        return [dict(r) for r in hits[:per_page]]

    def list_recent_workflow_runs(self, *, actor: str, event: str, since_iso: str, per_page: int = 100) -> list[dict[str, Any]]:
        return self._listing(event, actor, per_page)

    def list_recent_dispatch_runs(self, *, since_iso: str, per_page: int = 100) -> list[dict[str, Any]]:
        return self._listing("workflow_dispatch", None, per_page)

    def list_recent_closed_prs(self, per_page: int = 100) -> list[dict[str, Any]]:
        self.sim.api_calls += 1
        return []

    def list_issue_comments(self, pr_number: int, total: int | None = None) -> list[dict[str, Any]]:
        self.sim.api_calls += 1
        return [dict(c) for c in self.sim.comments[pr_number]]

    def add_labels(self, pr_number: int, labels: list[str]) -> None:
        self.sim.api_calls += 1
        self.sim.labels[pr_number].update(labels)

    def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
        self.sim.api_calls += 1
        c = {"id": 9000 + len(self.sim.comments[pr_number]) + pr_number * 10, "user": BOT, "body": body,
             "updated_at": _iso(self.sim.now())}
        self.sim.comments[pr_number].append(c)
        return c

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        self.sim.api_calls += 1
        for comments in self.sim.comments.values():
            for c in comments:
                if c["id"] == comment_id:
                    c["body"] = body
        return {}

    def dispatch_sweep(self, ref: str = "main") -> None:
        self.sim.api_calls += 1
        self.sim.at(self.sim.t, "kick", None)


class _SweepAPI:
    def __init__(self, sim: Sim) -> None:
        self.sim = sim

    def list_open_prs(self) -> list[dict[str, Any]]:
        self.sim.api_calls += -(-(len(self.sim.prs) + self.sim.other_open_prs) // 100)
        return [dict(p) for p in self.sim.prs.values() if p["state"] == "open"]

    def list_issue_comments(self, n: int) -> list[dict[str, Any]]:
        self.sim.api_calls += 1
        return [dict(c) for c in self.sim.comments[n]]

    def list_pr_files(self, n: int) -> list[dict[str, Any]]:
        self.sim.api_calls += 1
        return [{"filename": f"papers/PMC{n}/paper.yaml"}]

    def list_active_workflow_runs(self) -> list[dict[str, Any]]:
        self.sim.api_calls += 2
        return [dict(r) for r in self.sim.runs if r["status"] == "in_progress"]

    def list_dispatch_workflow_runs(self, since: datetime) -> list[dict[str, Any]]:
        self.sim.api_calls += 1
        return [dict(r) for r in self.sim.runs if r["event"] == "workflow_dispatch"]

    def dispatch_paper_gate(self, n: int, sha: str, body_hash: str = "", ref: str = "main", author_key: str = "") -> None:
        sim = self.sim
        sim.api_calls += 1
        sim.dispatched_gates += 1
        run = sim.new_run("workflow_dispatch", sim.title(n, True), pr=n, gate_running=True)
        sim.gate_starts.setdefault(n, sim.t)
        sim.max_active_gates = max(sim.max_active_gates, sim.active_gates())
        sim.at(sim.t + sim.gate_s, "dispatch_done", run)


def burst(n_prs: int, gate_s: int, *, spacing_s: float = 0.0, **kw: Any) -> Sim:
    sim = Sim(n_prs, gate_s, **kw)
    for i, n in enumerate(sim.prs):
        sim.push(n, i * spacing_s)
    return sim.run()
