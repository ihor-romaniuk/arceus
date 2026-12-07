"""The main loop.

`observe` polls the issue tracker, works out which issues are queued and who
queued them, checks health and writes what it would do to events.jsonl. It sends
only GET requests and changes nothing in the tracker, the code host or the workspace.

`live` does the same and then delivers (delivery.py): takes one queued ticket at
a time, runs it in Bulava, publishes the reviewed commit as an MR, carries
questions to the ticket and answers back.

Every service has its own next-poll time: a paused or slow
code host does not delay the tracker, and the other way round.

The tracker and the code host are whatever config.yaml names (integrations.py); this module
never knows which.
"""

from __future__ import annotations

import contextlib
import os
import signal
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

from arceus_runner import __version__
from arceus_runner import bulava as bulava_mod
from arceus_runner import arch_report
from arceus_runner import architect as architect_mod
from arceus_runner import qa as qa_mod
from arceus_runner import qa_report
from arceus_runner import secops as secops_mod
from arceus_runner.checks import Check
from arceus_runner.cleanup import ClaudeAdvisor, Cleanup, Situation, release_note
from arceus_runner.code_review import ReviewAgent
from arceus_runner.architect import ArchitectAgent
from arceus_runner.qa import QaAgent
from arceus_runner.config import Config, Schedule, Secrets
from arceus_runner.db import ACTIVE_STATES, InstanceLock, ReviewStore, TaskStore
from arceus_runner.delivery import Delivery
from arceus_runner.dockerops import Docker
from arceus_runner.review import ReviewLoop
from arceus_runner.engine import Engine
from arceus_runner.events import EventLog
from arceus_runner.gitops import Git, write_git_credentials
from arceus_runner.health import engine_doctor, local_checks
from arceus_runner.metrics import Metrics
from arceus_runner import notify
from arceus_runner.notify import Notifier
from arceus_runner.progress import ProgressWatcher
from arceus_runner.task_history import TaskHistory
from arceus_runner.ticket_progress import TicketProgress
from arceus_runner.jev import build_jev
from arceus_runner.relevance import Relevance
from arceus_runner.screening import ClaudeClassifier, Classify, classifier_env
from arceus_runner.http import AuthError, BadRequest, NotFound, ServiceClient, ServiceError, TransientError
from arceus_runner.integrations import (
    AdvisoryRegister,
    CodeHost,
    Issue,
    IssueTracker,
    build_code_host,
    build_register,
    build_tracker,
)

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DOCTOR_EVERY = 600
TOKEN_CHECK_EVERY = 3600


class LiveModeUnavailable(Exception):
    pass


class IntegrationChanged(Exception):
    pass


def bind_integrations(store: TaskStore, tracker: IssueTracker, host: CodeHost) -> None:
    """runner.db holds tasks, journaled writes and review signals of one tracker and one code host. Another
    one in config.yaml would get them: a pending comment posted on a stranger's issue, an MR id read in
    another repository. The first start binds the database; a different integration later is refused."""
    for role, identity in (("tracker", tracker.identity()), ("code_host", host.identity())):
        bound = store.bind_integration(role, identity)
        if bound != identity:
            raise IntegrationChanged(
                f"{store.path} belongs to {role} {bound!r}, config.yaml now names {identity!r}. Its tasks and "
                "pending writes are for the first one. Point paths.db at a new file for the new one; if it is the "
                f"same {role} under a new address, run: arceus-runner rebind {role}")


def require_mode_ready(cfg: Config, probe: bulava_mod.Probe) -> None:
    """Live work needs the engine contracts it relies on, read from the installed engine itself."""
    if cfg.mode != "live":
        return
    missing = probe.missing_for_live()
    if cfg.bulava.model_env():
        missing += probe.missing_for_models()
    if cfg.qa.enabled or cfg.secops.enabled:  # both bring their own review of the closing report
        missing += probe.missing_for_test_runs()
    if not probe.installed or probe.problems or missing:
        why = "; ".join([*probe.problems, *(f"no {m}" for m in missing)]) or "engine not installed"
        raise LiveModeUnavailable(f"mode: live needs the Bulava server contract at {probe.root}: {why}. "
                                  "Install the pinned engine (setup.sh, BULAVA_SOURCE) or set mode: observe.")


def is_working_time(now: datetime, schedule: Schedule) -> bool:
    local = now.astimezone(schedule.tz)
    wh = schedule.working_hours
    return DAYS[local.weekday()] in wh.days and wh.start <= local.time() < wh.end


class Runner:
    def __init__(
        self,
        cfg: Config,
        store: TaskStore,
        events: EventLog,
        tracker: IssueTracker,
        code_host: CodeHost,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        mono: Callable[[], float] = time.monotonic,
        engine: Engine | None = None,
        git: Git | None = None,
        metrics: Metrics | None = None,
        classify: Classify | None = None,
        cleanup: Cleanup | None = None,
        notifier: Notifier | None = None,
        register: AdvisoryRegister | None = None,
        relevance: Relevance | None = None,
    ):
        self.cfg = cfg
        self.notifier = notifier  # the project's Slack channel (notify.py), when config.yaml has a webhook
        self.metrics = metrics
        self.bulava_commit = ""
        self.store = store
        self.events = events
        self.now = now
        self.mono = mono
        self.tracker = tracker
        self.code_host = code_host
        self.delivery: Delivery | None = None
        if cfg.mode == "live":
            assert engine is not None and git is not None and classify is not None
            self.delivery = Delivery(cfg, store, events, tracker, code_host, engine, git, classify, now=now,
                                     relevance=relevance)
            self.review = ReviewLoop(self.delivery)
            self.delivery.review = self.review
            self.reviewer = ReviewAgent(self.delivery)
            self.delivery.reviewer = self.reviewer
            self.qa = QaAgent(self.delivery.agent_context())
            self.architect = ArchitectAgent(self.delivery.agent_context())
            self.secops = secops_mod.SecOpsAgent(self.delivery.agent_context(), register)
            self.background = [self.qa, self.architect, self.secops]
            # Who else holds the workspace, asked in this order: a code review, then the background runs.
            self.delivery.workspace.holders = [self.reviewer, *self.background]
        self.progress = ProgressWatcher(cfg.paths.bulava_state, cfg.paths.workspace, store, events, now,
                                        quiet_after=cfg.limits.agent_quiet_after,
                                        others=(cfg.qa.workspace,) if cfg.qa.workspace else ()) if self.delivery else None
        # The story of each task's attempt, kept whatever the tracker allows; the ticket's Progress section shows it.
        self.task_history = TaskHistory(store, events, self.progress, now) if self.progress else None
        self.ticket_progress = TicketProgress(self.delivery, self.task_history, now) if self.progress else None
        if self.progress:
            self.delivery.liveness = self.progress.liveness  # an attempt's timeout counts from its newest sign of life
        self.last_tick: float | None = None  # wall clock of the last finished tick, for the metrics
        self.cleanup = cleanup
        self.engine = engine
        if engine is not None:  # what cleanup removed while a task waited goes with the next message it is sent
            engine.notes = lambda task_id: release_note(store, task_id)
        self.health: dict[str, str] = {}
        self._drain_acked: str | None = None
        self.health_detail: dict[str, tuple[str, str]] = {}  # check -> (status, detail), as last written
        self.health_since: dict[str, str] = {}               # check -> when its status last changed
        self.next_due: dict[str, float] = {"local": 0.0, "tracker": 0.0, "code_host": 0.0, "doctor": 0.0,
                                           "token": 0.0, "progress": 0.0}
        self._unknown_trigger: set[str] = set()
        self._unobservable: dict[str, str] = {}  # issue key → why the tracker would not let the poll read it (said)
        # The queue's order read under another tracker.queue_order (or with it off) says nothing now: dropped before
        # the first pass, so a failed first read of the tracker cannot leave the queue in an order nobody asked for.
        if store.forget_queue_order(cfg.tracker.queue_order):
            events.emit("queue_order_reset", fields=cfg.tracker.queue_order)
        # Whom queued tickets wait for is known again only once their turns come: what the last process wrote is
        # dropped, so the console and the channel do not show it as now.
        store.set_dependency_waits({})

    # -- health -------------------------------------------------------------

    def _record_health(self, checks: list[Check]) -> None:
        changed = False
        for c in checks:
            before = self.health.get(c.name)
            if before != c.status:
                self.events.emit("health_changed", check=c.name, status_from=before, status_to=c.status,
                                 detail=c.detail)
            self.health[c.name] = c.status
            if self.health_detail.get(c.name) != (c.status, c.detail):
                if c.name not in self.health_detail or self.health_detail[c.name][0] != c.status:
                    self.health_since[c.name] = self.now().isoformat(timespec="seconds")
                self.health_detail[c.name] = (c.status, c.detail)
                changed = True
            if self.notifier:
                self.notifier.health(c)
        if changed:
            # The checks as they stand, with why: the console's home page shows a failure's reason however long
            # ago it began (health_changed in events.jsonl is written once, when the status changes).
            self.store.set_state("health", {name: {"status": s, "detail": d, "since": self.health_since.get(name)}
                                            for name, (s, d) in self.health_detail.items()})

    def _service_failed(self, client: ServiceClient, err: ServiceError) -> None:
        if isinstance(err, AuthError):
            self._record_health([Check(f"service.{client.name}", "fail", str(err))])
            return
        if isinstance(err, TransientError):
            self.events.emit("service_paused", service=client.name, reason=str(err),
                             pause_s=round(client.state.pause_seconds))
        else:  # our request is wrong (400/404/422): no pause, needs a fix in the runner
            self.events.emit("request_failed", service=client.name, reason=str(err))
        self._record_health([Check(f"service.{client.name}", "warn", str(err))])

    # -- polls ----------------------------------------------------------------

    def poll_local(self) -> None:
        probe = bulava_mod.probe(self.cfg.paths.bulava)
        self.bulava_commit = probe.commit or probe.version or ""
        checks = local_checks(self.cfg, probe)
        # The engine's doctor talks to the CLIs; every DOCTOR_EVERY is enough to notice a lost sign-in.
        if self.engine and self.mono() >= self.next_due["doctor"]:
            self.engine.refresh_usage()
            self._doctor = engine_doctor(self.engine)
            self.next_due["doctor"] = self.mono() + DOCTOR_EVERY
        screening = self.delivery.gate.health() if self.delivery else None
        relevance = self.delivery.addressing.health() if self.delivery else None
        sender = self.notifier.sender if self.notifier else None
        self._record_health(checks + getattr(self, "_doctor", []) + ([screening] if screening else [])
                            + ([relevance] if relevance else []) + ([sender.check()] if sender else []))

    def poll_code_host(self) -> None:
        # The code host as a health signal: reachable, token accepted, and (hourly) not about to expire.
        host = self.code_host
        try:
            host.ping()
            checks = [Check(f"service.{host.client.name}", "ok", "reachable")]
            if self.mono() >= self.next_due["token"]:
                expiry = host.token_check(self.cfg.health.token_expiry_warn_days)
                checks += [expiry] if expiry else []
                self.next_due["token"] = self.mono() + TOKEN_CHECK_EVERY
        except ServiceError as e:
            self._service_failed(host.client, e)
            return
        self._record_health(checks)

    def poll_tracker(self) -> None:
        try:
            issues = self.tracker.queued()
        except ServiceError as e:
            self._service_failed(self.tracker.client, e)
            return  # the queue's order stays as the last successful read left it
        refused: set[str] = set()
        for issue in issues:
            if self.delivery and self.delivery.gone(issue.key):
                continue  # the tracker said it is gone: a search that still lists it is not followed up
            try:
                self._observe_issue(issue)
                self._unobservable.pop(issue.key, None)
                if self.delivery:
                    self.delivery.readable(issue.key, "history")
            except (NotFound, BadRequest) as e:
                # One broken or deleted issue is skipped; the rest are still processed. Said once while it lasts:
                # with delivery, once with what its turn met too, and not tried until a poll reads every ticket.
                refused.add(issue.key)
                if self.delivery:
                    self.delivery.refused_by_poll(issue.key, e)
                elif self._unobservable.get(issue.key) != str(e):
                    self._unobservable[issue.key] = str(e)
                    self.events.emit("issue_skipped", task_id=issue.key, reason=str(e))
            except ServiceError as e:
                self._service_failed(self.tracker.client, e)
                return
        if self.cfg.tracker.queue_order:
            # The queue as this whole poll gave it replaces the last one, before any ticket of it can be taken; a
            # poll that fails part way keeps the last one.
            self.store.set_queue_order(self.cfg.tracker.queue_order, {i.key: i.order for i in issues})
        self._record_health([Check(f"service.{self.tracker.client.name}", "ok", f"{len(issues)} queued")])
        if self.delivery:
            self.delivery.retry_unreadable(refused)  # the tracker answered: a ticket it refused is tried again
            # `/stop` first: a stop read in this poll wins over an answer, a `/continue` or a release read with it.
            self.delivery.check_stops(issues)
            self.delivery.check_answers()
            self.delivery.check_continue()
            self.reviewer.check_requests()
            self.delivery.gate.check_decisions()

    def _observe_issue(self, issue: Issue) -> None:
        c = self.cfg.tracker
        # Who queued it is the authorization of the whole run: only the tracker's own record of it counts.
        setter = self.tracker.trigger(issue)
        if setter is None:
            # The search says the tag is there, the history does not say who set it.
            if issue.key not in self._unknown_trigger:
                self._unknown_trigger.add(issue.key)
                self.events.emit("trigger_unknown", task_id=issue.key,
                                 reason="tag present but its author is not in the issue history; not taken")
            return
        decision = self.store.record_trigger(issue.key, setter.id, setter.author,
                                             bool(setter.author) and setter.author in c.allowed_users,
                                             setter.timestamp)
        if decision.announced:
            return
        # Event first, then the mark: a crash in between repeats the event, it never loses it.
        self.events.emit(
            "task_queued" if decision.accepted else "trigger_rejected",
            task_id=issue.key,
            author=decision.author,
            tag_activity_id=decision.tag_activity_id,
            summary=issue.summary[:200],
            mode=self.cfg.mode,
            action="none: observe mode" if self.cfg.mode == "observe" else None,
            reason=None if decision.accepted else f"tag set by {decision.author}, who is not in allowed_users",
        )
        self.store.mark_announced(issue.key, setter.id)
        if self.delivery and not decision.accepted:
            self.delivery.notice_rejected(issue.db_id, issue.key, decision.author, setter.id)

    # -- scheduling -----------------------------------------------------------

    def _interval(self, client: ServiceClient) -> float:
        s = self.cfg.schedule
        base = (s.poll_working if is_working_time(self.now(), s) else s.poll_off_hours).total_seconds()
        if client.state.slow:
            base *= 2  # answered slowly: skip one regular poll of this service
        return max(base, client.seconds_left())

    def tick(self) -> None:
        """Run every poll that is due. Each one schedules its own next time."""
        now = self.mono()
        started = self.now()
        if self.engine:
            self.acknowledge_drain()  # first: whatever this pass would start, the engine holds from here on
        if self.delivery:
            self.delivery.addressing.new_tick()  # a classifier that did not answer last tick is asked again
        local_due = now >= self.next_due["local"]
        host_due = now >= self.next_due["code_host"]
        # The next time is set in `finally`: an unexpected error must not turn into a hot loop.
        if local_due:
            try:
                self.poll_local()
            finally:
                self.next_due["local"] = self.mono() + self.cfg.schedule.poll_local.total_seconds()
        for name, client, poll in (
            ("tracker", self.tracker.client, self.poll_tracker),
            ("code_host", self.code_host.client, self.poll_code_host),
        ):
            if now < self.next_due[name]:
                continue
            try:
                if client.available():
                    client.begin_poll()
                    poll()
            finally:
                self.next_due[name] = self.mono() + self._interval(client)
        if self.delivery and host_due and self.code_host.client.available() and self.tracker.client.available():
            # The open MRs: review notes, CI, conflicts, merges (on the code host's poll cadence).
            self.delivery.published.clear()
            self.review.poll()
        if self.delivery and local_due:
            # Reconcile with `task show` every poll_local, then take new work if nothing is running.
            self.delivery.reconcile()
            self.reviewer.reconcile()  # code reviews under way: followed, the workspace put back, published
            for agent in self.background:
                agent.reconcile()  # runs under way: followed, the workspace put back, the report written
                agent.queue_scheduled()
            if self.delivery.published and self.code_host.client.available() and self.tracker.client.available():
                # A task published in this tick has MR notes this tick's poll could not see (they were written
                # while it worked): read them now, so its fixes go before the next ticket as they should.
                just, self.delivery.published = self.delivery.published, set()
                self.review.poll(only=just)
            can_take = self.can_take()
            self.clean_up(can_take, started)  # before new work: an overdue pass goes ahead of the next ticket
            if can_take:
                self.delivery.send_continue()  # a resumed task is new work for the workspace
            self.reviewer.start(can_take)  # a requested code review, before a new ticket
            for agent in self.background:
                agent.start(can_take)  # a queued test run or architecture review, before a new ticket too
            self.delivery.maybe_start(can_take)
            self.delivery.save_waiting()  # whom the queued tickets wait for, for the console and the channel
        elif local_due:
            self.clean_up(False, started)  # observe: nothing runs; the pass only reports
        if self.cleanup and local_due:
            # Who holds the workspace: a change happened somewhere in this tick, so the hold before ends at its
            # start and the new one starts now; what was made in between is nobody's.
            try:
                self.cleanup.note_holder(self._holder(), started, began=self.cleanup.now())
            except Exception as e:
                self.events.emit("cleanup_failed", error=f"{type(e).__name__}: {e}")
        if self.progress and (local_due or now >= self.next_due["progress"]):
            # What the running task is doing: the engine's steps and the agent's transcript (files only).
            try:
                self.progress.poll()
            finally:
                self.next_due["progress"] = self.mono() + self.cfg.schedule.poll_progress.total_seconds()
            if self.task_history:
                try:
                    self.task_history.tick()
                except Exception as e:
                    self.events.emit("task_progress_failed", error=f"{type(e).__name__}: {e}")
            if self.ticket_progress:
                try:
                    self.ticket_progress.tick()
                except Exception as e:
                    self.events.emit("progress_comment_failed", error=f"{type(e).__name__}: {e}")
        if self.notifier:
            try:
                self.notifier.tick(self.situation(),
                                   queue_known=self.health.get(f"service.{self.tracker.client.name}") == "ok")
            except Exception as e:  # telling must never stop the loop it tells about
                self.events.emit("slack_notify_failed", error=f"{type(e).__name__}: {e}")
        self.last_tick = self.now().timestamp()
        if self.metrics:
            self.metrics.update(self)

    def clean_up(self, can_take: bool, since: datetime | None = None) -> None:
        """A cleanup pass if one is due (cleanup.py). In the tick itself, so nothing switches the workspace
        meanwhile; it does not depend on health, which is often what low disk has broken."""
        if not self.cleanup:
            return
        holder = self._holder()
        waiting = bool(self.delivery and can_take and (
            self.delivery.has_work_to_take()
            or self.delivery._continues_waiting()
            or self.delivery.workspace.others_waiting()
            or (hasattr(self.store, "has_pending_review") and self.store.has_pending_review())))
        try:
            self.cleanup.maybe_run(Situation(holder, waiting, self.health.get("disk_free") in ("warn", "fail"),
                                             since, apart=self._apart() is not None))
        except Exception as e:  # cleanup must never stop the work it cleans up after
            self.events.emit("cleanup_failed", error=f"{type(e).__name__}: {e}")

    def _holder(self):
        """The task in the shared workspace now: a running task, the ticket whose code review runs there, or a test
        run of the platform."""
        if self.delivery:
            return self.delivery.workspace.taken()
        return next(iter(self.store.tasks(*ACTIVE_STATES)), None)

    def _apart(self):
        """A test run at work in a folder of its own (qa.workspace), if any: it holds nothing of the workspace, but
        work is under way all the same."""
        return next((held for agent in getattr(self, "background", []) if (held := agent.apart()) is not None), None)

    def drain(self) -> dict | None:
        """The console's request to start nothing in the engine (it restarts it once its tasks end), if any."""
        found = self.store.state("drain") if hasattr(self.store, "state") else None
        return found[0] if found and found[0] else None

    def engine_held(self) -> str | None:
        d = self.drain()
        return f"the engine is to be restarted from the console ({d.get('by') or 'someone'})" if d else None

    def acknowledge_drain(self) -> None:
        """Say the runner has seen the request: from now on nothing new reaches the engine. The console's operation
        waits for this before it counts the engine's running tasks."""
        d = self.drain()
        token = d.get("token") if d else None
        if token != self._drain_acked:
            self.store.set_state("drain_ack", {"token": token, "at": self.now().isoformat(timespec="seconds")})
            self._drain_acked = token
            self.events.emit("drain_acknowledged" if token else "drain_ended", token=token)

    def can_take(self) -> bool:
        """New work only when nothing is failing, both the tracker and the code host answer, and the console is not
        waiting to restart the engine."""
        return (all(s != "fail" for s in self.health.values()) and not (self.engine and self.drain())
                and self.tracker.client.available() and self.code_host.client.available())

    def situation(self) -> str:
        """For the channel: working, waiting (on people), idle, unknown (the queue cannot be read, or health keeps
        new work out: not idle, whatever it looks like) or observe."""
        if not self.delivery:
            return "observe"
        if self._holder() or self._apart() or self.delivery._continues_waiting():
            return "working"
        if self.health.get(f"service.{self.tracker.client.name}") != "ok" or not self.can_take():
            return "unknown"
        if self.delivery.has_work_to_take() or self.delivery.workspace.others_waiting():
            return "working"  # taken on this tick or the next
        if self.store.tasks("needs_input", "security_hold"):
            return "waiting"
        return "idle"

    def seconds_to_next(self) -> float:
        due = [t for k, t in self.next_due.items() if k not in ("doctor", "token")]  # ride on other polls
        return max(0.0, min(due) - self.mono())


def make_cleanup(cfg: Config, store: TaskStore, events: EventLog, engine: Engine | None) -> Cleanup:
    advise = None
    if cfg.cleanup.llm == "advise":
        advise = ClaudeAdvisor(classifier_env((engine or Engine(cfg)).token_env()), cfg.cleanup.llm_model,
                               cfg.cleanup.llm_timeout.total_seconds())
    # Local git only (status, stash, branches): no credentials.
    git = Git(None, cfg.code_host.git_author.name, cfg.code_host.git_author.email)
    return Cleanup(cfg, store, events, docker=Docker(), git=git, engine=engine, advise=advise)


def run(cfg: Config, secrets: Secrets, once: bool = False, config_sha: str | None = None) -> int:
    probe = bulava_mod.probe(cfg.paths.bulava)
    require_mode_ready(cfg, probe)
    stop = threading.Event()
    with contextlib.ExitStack() as stack:
        lock = InstanceLock(cfg.paths.db.with_suffix(".lock"))
        lock.acquire()
        stack.callback(lock.release)
        store = ReviewStore(cfg.paths.db)
        stack.callback(store.close)
        # Which config.yaml this process runs with: the console shows settings saved but not applied yet.
        store.set_state("config", {"sha256": config_sha, "loaded_at": datetime.now(UTC).isoformat(timespec="seconds"),
                                   "pid": os.getpid(), "version": __version__})
        events = EventLog(cfg.paths.events, cfg.project, redact=secrets.values())
        stack.callback(events.close)
        tracker = build_tracker(cfg, secrets)
        stack.callback(tracker.client.close)
        host = build_code_host(cfg, secrets)
        stack.callback(host.client.close)
        for extra in ("approver_client", "reactions_client"):
            if getattr(host, extra, None):
                stack.callback(getattr(host, extra).close)
        bind_integrations(store, tracker, host)
        engine = git = classify = relevance = None
        if cfg.mode == "live":
            engine = Engine(cfg, events=events)
            classify = ClaudeClassifier(classifier_env(engine.token_env()), cfg.security.model,
                                        cfg.security.timeout.total_seconds())
            git = Git(host.git_auth(), cfg.code_host.git_author.name, cfg.code_host.git_author.email)
            if cfg.relevance.provider == "jev" and secrets.relevance:
                # Whom people's comments are meant for: only live work reads them for the agent (relevance.py).
                # Without its key there is none, and comments are read as with it off; health says why.
                jev = build_jev(cfg, secrets)
                stack.callback(jev.close)
                relevance = Relevance(cfg.relevance, jev)
        metrics = None
        if cfg.metrics.enabled:
            metrics = Metrics()
            stack.callback(metrics.serve(cfg.metrics.address, cfg.metrics.port))
        # With the console on, it shows the reports and takes the decisions, behind its sign-in (docs/console.md).
        if cfg.qa.enabled and not cfg.console.enabled:
            # The test runs' reports, on localhost like the metrics: an SSH tunnel shows them (qa_report.py).
            port, stop_reports = qa_report.serve(cfg.qa.reports, cfg.qa.address, cfg.qa.port,
                                                 index=lambda: qa_mod.index_page(cfg))
            stack.callback(stop_reports)
            events.emit("qa_reports_served", address=cfg.qa.address, port=port, folder=str(cfg.qa.reports))
        if cfg.architect.enabled and not cfg.console.enabled:
            # The architecture reviews' pages, built from runner.db on every visit; decisions are taken there.
            a = cfg.architect
            port, stop_reports = arch_report.serve(a.reports, a.address, a.port, architect_mod.pages(cfg, host),
                                                   architect_mod.decider(cfg, events))
            stack.callback(stop_reports)
            events.emit("arch_reports_served", address=a.address, port=port, folder=str(a.reports))
        register = None
        if cfg.secops.enabled:
            # The advisory register (secops.register), with its secret if it names one: the runner's calls only.
            register = build_register(cfg, secrets)
            stack.callback(register.close)
        if cfg.secops.enabled and not cfg.console.enabled:
            a = cfg.secops
            port, stop_reports = qa_report.serve(a.reports, a.address, a.port,
                                                 index=lambda: secops_mod.index_page(cfg))
            stack.callback(stop_reports)
            events.emit("secops_reports_served", address=a.address, port=port, folder=str(a.reports))
        cleanup = make_cleanup(cfg, store, events, engine) if cfg.cleanup.enabled else None
        if cleanup:
            cleanup.recover()
        notifier = None
        if cfg.slack and cfg.slack.webhook_env and secrets.slack_webhook:
            # Before runner_started is emitted: the channel hears the start. Its sender stops after
            # runner_stopped is emitted (callbacks run last first), so the stop goes out too.
            notifier = notify.build(cfg, store, events, secrets.slack_webhook, tracker.issue_url)
            notifier.sender.start()
            stack.callback(notifier.sender.close)
        runner = Runner(cfg, store, events, tracker, host, engine=engine, git=git, metrics=metrics,
                        classify=classify, cleanup=cleanup, notifier=notifier, register=register, relevance=relevance)
        if engine:
            engine.held = runner.engine_held

        def _stop(signum, _frame):
            stop.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.signal(sig, _stop)
            stack.callback(signal.signal, sig, previous)

        events.emit("runner_started", mode=cfg.mode, db_schema=store.version, bulava=probe.as_dict(),
                    tracker=tracker.identity(), code_host=host.identity())
        # Plain git works for the runner and the agent: the bot's credentials for the code host only.
        auth = host.git_auth()
        if write_git_credentials(auth.base_url, auth.username, auth.token):
            events.emit("git_credentials_written", host=auth.base_url)
        stack.callback(lambda: events.emit("runner_stopped", reason="signal" if stop.is_set() else "exit"))
        while not stop.is_set():
            try:
                runner.tick()
            except Exception as e:  # one bad tick must not kill the service
                events.emit("tick_failed", error=f"{type(e).__name__}: {e}")
                if once:
                    raise
            if once:
                break
            stop.wait(max(1.0, runner.seconds_to_next()))
    return 0
