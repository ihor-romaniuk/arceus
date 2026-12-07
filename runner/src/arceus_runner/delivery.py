"""Live delivery: a queued ticket becomes an MR with the commit Codex reviewed.

Every step can be repeated. The runner's own state is in SQLite, Bulava's in
`task show`; after a crash the next tick looks at both and finishes what is
missing instead of doing anything twice:

- a ticket comment goes through the action journal and carries a marker, so a
  comment posted just before a crash is found instead of posted again;
- a dispatch or a follow-up has a stable message id, Bulava answers a repeat
  with `duplicate`;
- a push is checked against the remote first, an MR is looked up before it is
  created.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from arceus_runner import materials, media, platforms
from arceus_runner.replies import unattributed
from arceus_runner.config import Config
from arceus_runner.db import REVIEW_UNDER_WAY, TaskStore, Task, TriggerDecision
from arceus_runner.dependencies import Dependencies
from arceus_runner.engine import Engine, EngineError, Reply
from arceus_runner.events import EventLog
from arceus_runner.gitops import HOME_BRANCH, Git, GitError
from arceus_runner.progress import Liveness, task_key
from arceus_runner.http import BadRequest, NotFound, ServiceError, encodable
from arceus_runner.journal import Journal
from arceus_runner.integrations import (
    CodeHost,
    Comment,
    Issue,
    IssueDetails,
    IssueTracker,
    Repo,
    Waiting,
)
from arceus_runner.questions import Questions
from arceus_runner.relevance import Addressing, Relevance
from arceus_runner.research import ResearchRuns
from arceus_runner.screening import Classify, Gate, is_decision, trusted
from arceus_runner.publish import Publisher
from arceus_runner.stops import Stops
from arceus_runner.workspace import AgentContext, Workspace
from arceus_runner.texts import (
    CONTINUE,
    OUTSIDE_LEAD,
    OUTSIDE_UNREAD,
    START_REFUSED,
    accepted_outside,
    comments_section,
    is_stop,
    log_hint,
    outside_notes,
    parent_section,
    parse_ts,
    piece_kind,
    research_brief,
    review_findings,
    review_said,
    review_stop,
    run_report,
    short_text,
    slugify,
    ticket_media_text,
    ticket_pieces,
    waiting_line,
)

FAIL_REASONS = {
    "debt": "the work did not pass review",
    "codex_unavailable": "the review step is unavailable",
    "scope_violation": "the agent went outside the task's scope",
    "stalled": "the agent's session stopped at its prompt without finishing, again after being asked to finish",
}
# How Bulava's review gate words the stops the runner tells apart (hooks/review-gate.sh, `receipt.review_why` and the
# headings in `blocked.md`). tests/test_real_gate.py fails when an engine update changes one of them.
GATE_NO_CHANGE = "Declared 'succeeded_no_change' with an empty diff"
GATE_UNREACHABLE = "reviewer unreachable"
GATE_UNCOMMITTED = "uncommitted work after"
GATE_WORKER_FAILED = "worker declared: failed"
GATE_WORKER_BLOCKER = "worker blocker finding:"
GATE_STALLED = "(stalled:"
GATE_FAIL = "VERDICT: FAIL"
GATE_VERIFIER = "[VERIFIER OVERRIDE]"
# Two stops at acceptance, after a PASS (Bulava 1.20.10, guard_block and guard_park_unreadable): the gate appends its line
# to the end of the findings, so a long review can push it past the 4000 bytes the receipt keeps (_gate_said).
GATE_MOVED = "[GATE] The review passed, but the work changed after it was read"
GATE_UNREADABLE = re.compile(r"\[GATE\] The review passed, but the state of .+ could not be read")
GATE_STOPPED = "the review stopped the work without a decision the runner can act on"  # any other `needs-user`
STALLED_NUDGE = ("Your previous session stopped at its prompt without finishing the turn, and Bulava parked it. "
                 "Pick the task up from where the work stands: finish it, commit in every repository you "
                 "changed, and declare the outcome.")
RESUME = "The session was interrupted (a reboot or a crash). Continue the task from where you stopped."


# The review gate's block in its findings for the heavy checks registered with `add-check --final`
# (engine/hooks/review-gate.sh).
GATE_FINAL = "[FINAL CHECKS]"
STALL_LIMIT = 2  # the gate's SUPERVISOR_STALL_LIMIT by default: rounds without progress before it parks the run


def _hours(d) -> str:
    """A limit as the ticket says it: "8 h", "90 min"."""
    s = d.total_seconds()
    return f"{s / 3600:.0f} h" if s >= 3600 and s % 3600 == 0 else f"{s / 60:.0f} min"


FETCHED_KEPT = 4  # deliveries whose fetched files are kept in memory while they wait (Delivery._fetched): at most
                  # 4 × materials.MAX_TOTAL_BYTES
class Delivery(Questions, ResearchRuns, Journal, Stops):
    def __init__(self, cfg: Config, store: TaskStore, events: EventLog, tracker: IssueTracker, host: CodeHost,
                 engine: Engine, git: Git, classify: Classify, now: Callable[[], datetime] = lambda: datetime.now(UTC),
                 relevance: Relevance | None = None):
        self.cfg = cfg
        self.store = store
        self.events = events
        self.tracker = tracker
        self.host = host
        self.engine = engine
        self.git = git
        self.now = now
        # (issue key, tag event) its turn did not take for now: the tracker would not let part of it be read (a tag
        # history, comments, what it depends on), or it waits for tickets it depends on. Passed over until the
        # tracker's next successful poll (retry_unreadable), then checked again on its turn.
        self._held_until_poll: set[tuple[str, str]] = set()
        # Issue key → (what was refused, the refusal) last said of it (issue_skipped), whichever read met it: the poll,
        # a ticket's turn or a claimed task's start. The same refusal is said once while it lasts: until that read
        # succeeds, or the ticket is taken or let go.
        self._said_unreadable: dict[str, tuple[str, str]] = {}
        # Issue keys the tracker's polls could not read since the last whole one: not tried until the next one.
        self._poll_refused: set[str] = set()
        # Whom a queued ticket waits for, and whether each is ready (dependencies.py): asked on its turn.
        self.dependencies = Dependencies(tracker, store, events, cfg.tracker.bot_user, cfg.tracker.states)
        # Issue key → the tag event it was queued by and what it waits for, as a turn of that queueing last found it
        # (task_waiting said so): kept until a turn finds it free or the ticket is let go, so a poll that makes it due
        # again does not make it work to take (has_work_to_take). A newer tag event is a new queueing: its first turn
        # says task_waiting again, and it is work to take until that turn.
        self.waiting: dict[str, tuple[str, tuple[Waiting, ...]]] = {}
        self._gone: set[str] = set()  # issue keys the tracker answered 404 for: deleted, never asked for again
        # Claimed tasks set aside (workspace.set_aside) that the last whole poll made due to be read again.
        self._claims_due: set[str] = set()
        self._engine_seen: dict[str, tuple] = {}  # task id → the engine's state last written as engine_state
        self._action_waits: dict[str, str] = {}  # journal key → why it waits, said once (retry_pending)
        self.published: set[str] = set()  # tasks published since the loop last read their MRs (loop.tick)
        self._stop_read: dict[str, tuple[int, str]] = {}  # queued ticket → (changed, tag) as read for `/stop`
        # (task id, comment ids) → the files as fetched, and what the tracker said of them: a follow-up that waits
        # for the workspace is not downloaded again on every tick.
        self._fetched: dict[tuple, tuple[tuple, list[materials.Material]]] = {}
        self.gate = Gate(self, classify)  # every text from people or CI passes it before the engine sees it
        # Whether a person's comment is meant for the agent, when the relevance classifier is on (relevance.py).
        self.addressing = Addressing(self, relevance)
        self.workspace = Workspace(cfg, store, events, git, engine, host, now)
        self.publisher = Publisher(cfg, store, events, git, host, tracker, self.workspace, fail=self.fail,
                                   comment_with_media=self.comment_with_media, hold_back=self.platforms_missing,
                                   journal_merges=self.journal_merges, arm_merges=self.arm_merges)
        self.reviewer = None  # code_review.ReviewAgent, set by the loop: told of MRs and merges (review.py)
        # progress.ProgressWatcher.liveness, set by the loop: an attempt's newest sign of life, for its timeout.
        # Without it an attempt is timed from its start.
        self.liveness: Callable[[str, str], Liveness | None] | None = None

    @property
    def review(self):
        """review.ReviewLoop, set by the loop: the MRs' review rounds. Publishing reports to it too."""
        return self.publisher.review

    @review.setter
    def review(self, loop) -> None:
        self.publisher.review = loop

    def agent_context(self) -> AgentContext:
        """What a background agent works with (workspace_run.py): the services and the workspace, not this."""
        return AgentContext(cfg=self.cfg, store=self.store, events=self.events, now=self.now, engine=self.engine,
                            git=self.git, host=self.host, workspace=self.workspace, gate=self.gate)

    def maybe_start(self, can_take: bool) -> None:
        if not can_take or self.workspace.taken():
            return
        if self.store.has_pending_review() or self._continues_waiting() or self.workspace.others_waiting():
            return  # fixes for open MRs, resumed tasks, requested code reviews and background runs go first
        for decision in self.store.accepted_untaken():  # by tracker.queue_order's fields, then by tag
            if self.skipped(decision):
                continue
            if self.start(decision):
                return

    def skipped(self, decision: TriggerDecision) -> bool:
        """Passed over for now: the tracker refused part of the ticket, or it waits for tickets it depends on. One its
        turn let go for good is not queued at all (TaskStore.accepted_untaken)."""
        key = (decision.issue_key, decision.tag_activity_id)
        return key in self._held_until_poll or decision.issue_key in self._poll_refused

    def has_work_to_take(self) -> bool:
        """Whether the queue holds work to take, for the cleanup and the channel: a ticket not passed over (skipped)
        that a turn of the same queueing did not last find waiting for tickets it depends on. One that waits stays no
        work to take once a poll made it due to be checked again, until its turn finds otherwise."""
        return any(not self.skipped(d) and self.waiting.get(d.issue_key, ("",))[0] != d.tag_activity_id
                   for d in self.store.accepted_untaken())

    def save_waiting(self) -> None:
        """Whom tickets wait for, as their turns last found it, for the console and the channel (runner_state
        `waiting`, TaskStore.set_dependency_waits). Written as it is, a ticket whose decision left the queue without its
        turn coming again included: TaskStore.dependency_waits gives only those still queued. Written when it
        changed."""
        self.store.set_dependency_waits({key: waiting for key, (_, waiting) in self.waiting.items()})

    def retry_unreadable(self, refused: set[str]) -> None:
        """The tracker answered a whole poll: the tickets it would not let be read, and those that wait for tickets
        they depend on, are tried again on their turn, and claimed tasks set aside for a refusal are read again once
        the workspace is free. `refused`: the tickets this poll itself could not read, which wait for the next one
        without being asked again now."""
        self._held_until_poll.clear()
        self._claims_due = set(self.workspace.set_aside)
        self._poll_refused = set(refused)

    def refused_by_poll(self, key: str, error: Exception) -> None:
        """The poll could not read this ticket's tag history: not tried until a poll reads every ticket, even when this
        one stops part way."""
        self._poll_refused.add(key)
        self.say_unreadable(key, "history", "the poll cannot read its tag history", error)

    def gone(self, key: str) -> bool:
        """The tracker said the ticket is gone: a search that still lists it is not followed up."""
        return key in self._gone

    def start(self, decision: TriggerDecision) -> bool:
        """Take one queued ticket. False if it is not takeable now (and was skipped)."""
        c = self.cfg.tracker
        try:
            details = self.tracker.issue(decision.issue_key)
        except NotFound as e:
            self._gone.add(decision.issue_key)
            return self._not_taken(decision, f"the ticket is gone ({e})")
        except BadRequest as e:
            return self._not_readable(decision, "issue", "the ticket cannot be read", e)
        self.readable(decision.issue_key, "issue")
        try:
            tags = self.tracker.tags(details.db_id)
        except (NotFound, BadRequest) as e:
            return self._not_readable(decision, "tags", "its tags cannot be read", e)
        self.readable(decision.issue_key, "tags")
        try:
            # The decision was made when the tag was seen. Whoever put it on since is who queued the ticket now:
            # someone the tracker cannot name, or someone not on the list, does not inherit an earlier approval.
            now = self.tracker.trigger(Issue(details.db_id, details.key, details.summary, 0, 0)) \
                if details.state == c.states.queued and c.tags.queue in tags else None
        except (NotFound, BadRequest) as e:
            return self._not_readable(decision, "history", "its tag history cannot be read", e)
        if now is not None:
            self.readable(decision.issue_key, "history")
        if details.state != c.states.queued or c.tags.queue not in tags:
            return self._not_taken(decision, f"no longer queued (state {details.state!r}, "
                                             f"tag present: {c.tags.queue in tags})")
        if now is None or now.id != decision.tag_activity_id:
            return self._not_taken(decision, "the tag was set again since it was approved, "
                                             f"{f'by {now.author}' if now and now.author else 'by someone unknown'}")
        if now.author not in c.allowed_users:
            return self._not_taken(decision, f"{now.author} is no longer in allowed_users")
        if self._held_by_dependencies(decision, details):
            return False
        known = self.store.task(details.key)
        taken_over = known is not None and known.people_work
        if taken_over and (known.state == "security_hold"
                           or self.store.reviews(*REVIEW_UNDER_WAY, task_id=known.task_id)):
            # Only its merge requests were reviewed so far (people wrote them). It becomes the agent's task once no
            # review of it runs or waits; the reviews and what they posted stay on record.
            return False

        # A question instead of a change: decided once, here, and kept for every follow-up and restart.
        kind = "research" if c.tags.research in tags else "code"
        base = dict(task_id=details.key, issue_db_id=details.db_id, summary=details.summary[:300],
                    tag_author=decision.author, base_branch="", question_id=None, question_at_ms=None,
                    reason=None, mr_urls="[]", attempt_started=None, kind=kind,
                    stop_after_ms=decision.tagged_at_ms)  # a `/stop` from before the tag is not for this run
        repos = self.workspace.group()
        if not repos:
            if taken_over:
                self._take_over_review(known)
            task = self.store.create_task(**base, state="claimed", repo="", repo_path="", branch="",
                                          extra_repos="[]")
            self.fail(task, f"the {self.host.scope_kind} {self.host.scope} has no repositories (after exclude_repos)")
            return True

        # The ticket does not say where the work is, and no repository is "the main one": the session
        # starts in the workspace folder holding all of them, and the agent changes whichever the
        # ticket needs. MRs follow only real changes.
        names = sorted(r.relative_path for r in repos)
        base.update(base_branch=HOME_BRANCH, state="claimed", repo="", repo_path=str(self.cfg.paths.workspace),
                    branch=f"{self.cfg.code_host.branch_prefix}{details.key}-{slugify(details.summary)}",
                    extra_repos=json.dumps(names))
        try:
            # Read whole before anything is recorded or changed: a refusal leaves the ticket in the queue, the
            # workspace free for the next one and a reviewed ticket's records as they were.
            ticket = self._ticket(Task(**base), details)
        except (NotFound, BadRequest) as e:
            return self._not_readable(decision, "materials", "its comments or files cannot be read", e)
        self._said_unreadable.pop(decision.issue_key, None)
        if taken_over:
            self._take_over_review(known)
        task = self.store.create_task(**base)
        self.workspace.notes_file(task).unlink(missing_ok=True)  # left by a runner.db made anew: not this task's
        # queue_order: the values of tracker.queue_order's fields it was put ahead by ("" for an empty one).
        self.events.emit("task_claimed", task_id=task.task_id, author=task.tag_author, repos=names,
                         branch=task.branch, kind=task.kind, queue_order=dict(decision.order) or None)
        self._take(task, repos, details, ticket)
        return True

    def _take_over_review(self, known: Task) -> None:
        self.store.forget_task(known.task_id)
        self.events.emit("review_ticket_taken_over", task_id=known.task_id)

    def _not_taken(self, decision: TriggerDecision, reason: str) -> bool:
        """Its turn lets the queued ticket go for good: no longer queued, the tag set again since or its author no
        longer allowed, the ticket gone. Recorded on its decision, so it leaves the queue (accepted_untaken) for the
        runner, the console and the channel, also after a restart, and its turn does not come again; nothing brings it
        back but a new tag event, a decision of its own. Event first, then the mark: a crash in between says it once
        more, it never loses it."""
        self._said_unreadable.pop(decision.issue_key, None)
        self.waiting.pop(decision.issue_key, None)
        self.events.emit("task_not_taken", task_id=decision.issue_key, reason=reason)
        self.store.mark_let_go(decision.issue_key, decision.tag_activity_id, self.now().isoformat())
        return False

    def _not_readable(self, decision: TriggerDecision, resource: str, what: str, error: Exception) -> bool:
        """The tracker refused part of the ticket on its turn: the next ticket goes now, this one again after the
        tracker's next successful poll."""
        self._held_until_poll.add((decision.issue_key, decision.tag_activity_id))
        self.say_unreadable(decision.issue_key, resource, what, error)
        return False

    def _held_by_dependencies(self, decision: TriggerDecision, details: IssueDetails) -> bool:
        """Whether the ticket waits for tickets it depends on that are not ready (dependencies.py), or the tracker
        refuses to say: either way the next ticket goes now and this one is checked again after the tracker's next
        successful poll. task_waiting names what it waits for once per queueing (tag event), and again when that list
        changes; the ticket is told once per queueing, and again for one it waits for that it was not told of
        (Dependencies.tell)."""
        try:
            waiting = self.dependencies.waiting(details)
        except BadRequest as e:
            self._not_readable(decision, "dependencies", "its dependencies cannot be read", e)
            return True
        self.readable(decision.issue_key, "dependencies")
        if not waiting:
            self.waiting.pop(decision.issue_key, None)
            return False
        self._held_until_poll.add((decision.issue_key, decision.tag_activity_id))
        keys = [w.key for w in waiting]
        tag, was = self.waiting.get(decision.issue_key, ("", ()))
        if tag != decision.tag_activity_id or keys != [w.key for w in was]:
            self.events.emit("task_waiting", task_id=decision.issue_key, waiting_for=keys,
                             reason="; ".join(waiting_line(w) for w in waiting))
        self.waiting[decision.issue_key] = (decision.tag_activity_id, waiting)
        self.dependencies.tell(details, decision.author, decision.tag_activity_id, waiting)
        return True

    def say_unreadable(self, key: str, resource: str, what: str, error: Exception) -> None:
        """`issue_skipped` for a refusal of the tracker to read `resource` of the ticket (issue, tags, history,
        dependencies, materials), once while the same refusal lasts, from whichever read met it."""
        if self._said_unreadable.get(key, ("", ""))[1] != str(error):
            self._said_unreadable[key] = (resource, str(error))
            self.events.emit("issue_skipped", task_id=key, reason=f"{what} ({error})")

    def readable(self, key: str, resource: str) -> None:
        """The tracker gave `resource` of the ticket: a refusal of it said before is over, and one again is news."""
        if self._said_unreadable.get(key, ("", ""))[0] == resource:
            del self._said_unreadable[key]

    def _ticket(self, task: Task, details: IssueDetails) -> tuple[str, list[materials.Material], list[str], list[str]]:
        """What the ticket asks as it is now, read whole for the screen: the text, the files fetched, everyone who
        wrote any of it, and its tags. Only reads: a refusal of the tracker here leaves nothing done."""
        comments = self._people_comments(task)
        parent = self._parent(details)
        files = self.ticket_files(task, None, comments)
        text = f"{task.task_id}: {details.summary}\n\n{details.description}".strip()
        tags = self._ticket_tags(task)
        if tags:
            text += "\n\n" + self._tags_section(tags)
        if parent:
            text += "\n\n" + parent_section(parent)
        if comments:
            text += "\n\n" + comments_section(comments)
        brief = research_brief(self.answer_file(task, self.research_run(task))) if task.research else ""
        if files:
            texts = [("the description", None, details.description),
                     *((f"the comment by {x.author} of {materials._when(x.created)}", str(x.id), x.text) for x in comments)]
            # The research brief goes below the files and counts with them against what the screen reads.
            text, files = materials.with_section(text, files, self._files_folder(task), texts, after=brief)
        elif brief:
            text += "\n\n" + brief
        authors = [task.tag_author, *details.writers, *(parent.writers if parent else ()), *(x.author for x in comments),
                   *(m.attachment.author for m in files)]
        return text, files, authors, tags

    def _take(self, task: Task, repos: list[Repo], details: IssueDetails,
              ticket: tuple[str, list[materials.Material], list[str], list[str]] | None = None) -> None:
        # Screened as it is now, at the start, not when it was tagged: anyone may have edited it since.
        # A held ticket is not claimed: it stays in the queue state, its workspace untouched.
        # The comments and the files people attached are part of what the ticket asks: screened with it, in one go.
        text, files, authors, tags = ticket or self._ticket(task, details)
        clearance = self.gate.clear(task, "ticket", text, authors=authors, resume_state="claimed",
                                    files=materials.screen_files(files))
        if clearance is None:
            return
        why = self.workspace.prepare(task, repos)
        if why:
            self.fail(task, why)
            return
        self.publish_files(task, files, fresh=True)
        self._remember_tags(task, tags)
        if not self.claim_on_ticket(task):
            return
        self.dispatch(task, text, clearance)


    def _ticket_tags(self, task: Task) -> list[str]:
        """The ticket's tags as they are now, the runner's own left out."""
        return platforms.ticket_tags(self.tracker.tags(task.issue_db_id), self.cfg.tracker.tags)

    def _tags_section(self, tags: list[str], reviewer: bool = False) -> str:
        present = [r.relative_path for r in self.workspace.group()] if self.cfg.tracker.platforms and not reviewer else []
        return platforms.section(tags, self.cfg.tracker.platforms, present, reviewer=reviewer)

    def _remember_tags(self, task: Task, tags: list[str]) -> None:
        """The tags the agent was last told of, so a follow-up says so when people changed them."""
        key = f"{task.task_id}:tags"
        with self.store.transaction():
            self.store.action_intent(key, task.task_id, "tags")
            self.store.action_done(key, json.dumps(tags))

    def _changed_tags(self, task: Task) -> tuple[str, list[str] | None]:
        """For a follow-up: the tags section when the ticket's tags are not the ones the agent was told of, and
        the tags to remember once the follow-up is sent ("", None when they are the same)."""
        tags = self._ticket_tags(task)
        known = self.store.action(f"{task.task_id}:tags")
        told = json.loads(known[1]) if known and known[1] else []
        if tags == told:
            return "", None
        if not tags:
            return "The ticket's tags changed since you started: it has no tags now.", tags
        return "The ticket's tags changed since you started.\n\n" + self._tags_section(tags), tags

    def platforms_missing(self, task: Task, changed: set[str], attempt: int) -> bool:
        """The ticket's tags name a platform (tracker.platforms) none of whose repositories has changes (`changed`:
        the repositories of this round's commits and of the task's MRs): nothing is published. The first time the
        work goes back to the agent with what is missing; after that the ticket comes back to people, who can
        /continue it or take the tag off. True when publishing stops here (Publisher.publish asks before any push)."""
        if not self.cfg.tracker.platforms:
            return False
        tags = self._ticket_tags(task)
        gaps = platforms.missing(tags, self.cfg.tracker.platforms, changed)
        if not gaps:
            return False
        what = platforms.describe_missing(gaps)
        done = ", ".join(f"`{r}`" for r in sorted(changed))
        self.events.emit("platforms_missing", task_id=task.task_id, attempt=attempt, missing=sorted(gaps),
                         changed=sorted(changed))
        key = f"{task.task_id}:platforms"
        if not self.store.action(key):
            sent = self._platforms_back(task, key, what, done, tags)
            if sent != "refused":
                return True
        self.fail(task, "the ticket's tags name a platform the work did not change, so nothing was published",
                  f"Tagged, with no changes: {what}.\nThe changes are in: {done}.\n"
                  "If the ticket needs no work for that platform, take its tag off before you continue.",
                  attempt=attempt)
        return True

    def _platforms_back(self, task: Task, key: str, what: str, done: str, tags: list[str]) -> str:
        """The work back to the agent once, with what the tags ask: "sent", "wait" (the workspace or Bulava is
        busy: the task stays in publishing and is looked at again) or "refused"."""
        text = (f"The runner did not publish your work. The ticket is tagged for platforms your changes do not "
                f"touch: {what}. You changed only {done}. Do this ticket's work for each tagged platform in its "
                "repository, then finish as before; the work you already did stays. If a tagged platform truly "
                "needs no change, do not finish: ask (needs_input) and say why.\n\n"
                + self._tags_section(list(platforms.tagged_platforms(tags, self.cfg.tracker.platforms))))
        if not self.workspace.followup_ready(task):
            return "wait"
        reply = self.engine.send(task_id=task.task_id, message_id=f"platforms-{task.task_id}", source="other",
                                 author=self.cfg.tracker.bot_user, repo=Path(task.repo_path), text=text,
                                 clearance=trusted(text), extra_dirs=self.workspace.extra_dirs_file(task))
        if reply.rc == 6:
            self.events.emit("send_busy", task_id=task.task_id, reason=reply.why())
            return "wait"
        if not reply.accepted:
            self.events.emit("platforms_back_refused", task_id=task.task_id, reason=reply.why())
            return "refused"
        with self.store.transaction():
            self.store.action_intent(key, task.task_id, "platforms")
            self.store.action_done(key, json.dumps({"attempt": reply.data.get("attempt")}))
            self.store.update_task(task.task_id, state="dispatched", attempt_started=self.now().isoformat())
        self._remember_tags(task, tags)
        self.events.emit("platforms_sent_back", task_id=task.task_id, attempt=reply.data.get("attempt"))
        return "sent"

    # -- what people wrote and attached on the ticket ---------------------------------------------

    def _people_comments(self, task: Task) -> list[Comment]:
        """The ticket's comments from people, oldest first: not the runner's own, not a security reviewer's decision,
        not a bare `/continue` (a command to the runner that says nothing of the work, and would make a text a
        reviewer rejected look new), not a `/stop` (the runner's, stops.py), not a request to the code reviewer (its,
        as for an answer: check_answers)."""
        bot = self.cfg.tracker.bot_user
        return [x for x in self.tracker.comments(task.issue_db_id) if x.author != bot and not is_decision(x.text)
                and x.text.strip().lower() != CONTINUE and not is_stop(x.text)
                and not (self.reviewer and self.reviewer.claims(task.task_id, x))]

    def _parent(self, details: IssueDetails) -> IssueDetails | None:
        """The ticket this one is a subtask of, when this one has no description: a "Development" subtask of a
        feature says nothing itself, and what it asks is in its parent."""
        if details.description.strip() or not details.parent:
            return None
        try:
            return self.tracker.issue(details.parent)
        except NotFound:
            return None

    def _files_folder(self, task: Task) -> Path:
        return materials.folder(self.cfg.paths.workspace.resolve(), task.task_id)

    def ticket_files(self, task: Task, only: set[str] | None, comments: list[Comment]) -> list[materials.Material]:
        """The files on the ticket for one delivery, fetched: on the ticket itself and on `comments` when `only` is
        None (the start), or only those on the comments with the ids in `only` (a follow-up). Files the runner
        attached itself are its own screenshots, not material. Empty when the tracker cannot read attachments."""
        if not getattr(self.tracker, "reads_attachments", False):
            return []
        bot = self.cfg.tracker.bot_user
        where: dict[str | None, str] = {None: "the ticket"}
        where |= {str(x.id): f"a comment by {x.author}" + (f" of {materials._when(x.created)}" if x.created else "")
                  for x in comments}
        mine = [a for a in self.tracker.attachments(task.issue_db_id) if a.author != bot
                and (a.comment_id in only if only is not None else (a.comment_id is None or a.comment_id in where))]
        if not mine:
            return []
        key = (task.task_id, None if only is None else frozenset(only))
        seen = tuple((a.id, a.name, a.size, a.created, a.comment_id) for a in mine)
        kept = self._fetched.get(key)
        if kept and kept[0] == seen:
            return kept[1]
        items = materials.fetch(self.tracker, mine, where)
        self._fetched.pop(key, None)
        if all(m.status != "unavailable" for m in items):  # a file the bot could not read is asked for again
            self._fetched[key] = (seen, items)
            while len(self._fetched) > FETCHED_KEPT:
                del self._fetched[next(iter(self._fetched))]
        self.events.emit("ticket_files_fetched", task_id=task.task_id, files=len(items),
                         given=sum(m.status == "ok" for m in items),
                         skipped=[f"{m.attachment.id}: {m.reason}" for m in items if m.status != "ok"])
        return items

    def publish_files(self, task: Task, files: list[materials.Material], fresh: bool = False) -> None:
        """The screened files into the workspace, right before the text that names them goes to the agent."""
        if files or fresh:
            materials.publish(files, self.cfg.paths.workspace.resolve(), task.task_id, fresh=fresh)
        for key in [k for k in self._fetched if k[0] == task.task_id]:
            del self._fetched[key]  # delivered: the bytes are on disk, nothing waits for them any more

    def commented_files(self, task: Task) -> set[str]:
        """The ids of the comments people attached files to: such a comment says something even without text."""
        if not getattr(self.tracker, "reads_attachments", False):
            return set()
        bot = self.cfg.tracker.bot_user
        return {a.comment_id for a in self.tracker.attachments(task.issue_db_id) if a.comment_id and a.author != bot}

    def answer_file(self, task: Task, run: int) -> Path:
        """Where the agent writes its answer to a research ticket in run `run`: the workspace's notes folder for the
        ticket, which no repository holds and the cleanup knows. A file of its own per run, so what an earlier run
        left there can never be taken for this run's answer."""
        return self.cfg.paths.workspace.resolve() / ".arceus" / "notes" / task.task_id / f"answer-{run}.md"

    def claim_on_ticket(self, task: Task) -> bool:
        """The ticket shows the agent took it. False when the tracker refuses In Progress (a workflow rule that wants
        a field filled first): the ticket is told why once per refusal, and the task waits, claimed, for the next
        look; the agent does not start on a ticket its tracker says may not be started yet."""
        state = self.cfg.tracker.states.in_progress
        try:
            self.tracker.set_state(task.issue_db_id, state)
        except BadRequest as e:
            words = refusal_words(e)
            self.events.emit("claim_refused", task_id=task.task_id, state=state, reason=str(e))
            self.comment_once(task, f"claim-refused:{hashlib.sha256(words.encode()).hexdigest()[:12]}",
                              f"The agent cannot start on this ticket yet: {self.tracker.label} refused to move it "
                              f"to {state}.\n\n" + "\n".join(f"> {line}" for line in words.splitlines()) +
                              f"\n\nOnce the ticket can be moved to {state} (as a rule, by filling in what "
                              f"{self.tracker.label} asks for above), the agent starts at the runner's next look. "
                              "Nothing else is needed.")
            return False
        try:
            self.tracker.assign_to_bot(task.issue_db_id)
        except BadRequest as e:
            self.events.emit("assignee_not_set", task_id=task.task_id, reason=str(e))
        n = len(self.workspace.names(task))
        if task.research:
            self.comment_once(task, "claim", f"The agent has taken this ticket as a question: it reads the code of the "
                                             f"{n} {'repository' if n == 1 else 'repositories'} of "
                                             f"{self.host.scope_kind} `{self.host.scope}` and answers here. No merge "
                                             "request will be opened.")
            return True
        self.comment_once(task, "claim", f"The agent has taken this ticket: branch `{task.branch}` in the "
                                         f"{n} {'repository' if n == 1 else 'repositories'} of "
                                         f"{self.host.scope_kind} `{self.host.scope}`. It decides which of them "
                                         "the ticket needs; merge requests will appear wherever it changes something.")
        return True

    def dispatch(self, task: Task, text: str, clearance) -> None:
        # Message ids keep the `yt-` prefix they had before trackers were pluggable: the engine dedups by them.
        reply = self.engine.dispatch(task_id=task.task_id, message_id=f"yt-{task.task_id}", author=task.tag_author,
                                     source=self.tracker.engine_source,
                                     branch=task.branch,
                                     base=HOME_BRANCH,
                                     repo=Path(task.repo_path), text=text, clearance=clearance,
                                     extra_dirs=self.workspace.extra_dirs_file(task))
        if reply.accepted:
            self.store.update_task(task.task_id, state="dispatched", attempt_started=self.now().isoformat())
            # What was asked for. The task keeps it through every follow-up (the engine's run-env);
            # `auto` means the CLI chose, and only its own transcripts say what that was.
            self.events.emit("task_dispatched", task_id=task.task_id, tier=reply.tier,
                             attempt=reply.data.get("attempt"), dispatch_id=reply.data.get("dispatch_id"),
                             **self.cfg.bulava.model_profile())
        elif reply.rc == 6:
            self.events.emit("dispatch_busy", task_id=task.task_id, reason=reply.why())
        else:
            self.fail(task, START_REFUSED.get(reply.rc) or f"the execution engine did not accept the task ({reply.why()})")

    # -- following a task -----------------------------------------------------------------------

    def reconcile(self) -> None:
        try:
            self.retry_pending()
        except OSError as e:  # the journal itself cannot be read: the tasks are followed all the same
            self.events.emit("reconcile_failed", reason=str(e))
        try:
            stopping = self.store.pending_stops()
        except OSError:  # the journal cannot be read (said above): the tasks are followed all the same
            stopping = {}
        for task in self.store.tasks("claimed", "dispatched", "publishing"):
            try:
                if task.task_id in stopping:
                    # Stopped with `/stop`: its worker ended and nothing else, however its engine record reads.
                    key, payload = stopping[task.task_id]
                    self.finish_stop(task, key, json.loads(payload or "{}"))
                    continue
                self._reconcile(task)
            except (ServiceError, EngineError, GitError, OSError) as e:  # OSError: a full disk, a file it may not write
                self.events.emit("reconcile_failed", task_id=task.task_id, reason=str(e))

    def _reconcile(self, task: Task) -> None:
        show = self.engine.show(task.task_id)
        if task.state == "claimed":
            if show is None:  # crashed between taking it and the dispatch, or released by a security reviewer
                # Another task, a code review or a background run works in the shared workspace: it waits. Other
                # claimed tasks do not count here, or two of them would wait for each other.
                # Set aside, it holds nothing until a whole poll made it due and the task working meanwhile let go.
                if task.task_id in self.workspace.set_aside and task.task_id not in self._claims_due:
                    return
                if self.workspace.taken(task, states=("dispatched", "publishing")):
                    return
                try:
                    details = self.tracker.issue(task.task_id)
                    ticket = self._ticket(task, details)
                except (NotFound, BadRequest) as e:
                    # Nothing reached the engine and nothing is screened without the whole ticket: the task keeps
                    # what it did so far and lets the next ticket have the workspace until the tracker's next
                    # successful poll, then it is read whole again.
                    self.workspace.set_aside.add(task.task_id)
                    self._claims_due.discard(task.task_id)
                    self.say_unreadable(task.task_id, "materials", "the ticket of a claimed task cannot be read whole",
                                        e)
                    return
                self.workspace.set_aside.discard(task.task_id)
                self._claims_due.discard(task.task_id)
                self._said_unreadable.pop(task.task_id, None)
                self._take(task, self.workspace.group(), details, ticket)
                return
            # The engine has it: the dispatch went through before a crash. Start the clock now if the
            # runner never saw the acceptance, so a record stuck in `queued` still times out.
            task = self.store.update_task(task.task_id, state="dispatched",
                                          attempt_started=task.attempt_started or self.now().isoformat())
        if show is None:
            self.fail(task, "the execution engine lost track of this task (its state was lost)")
            return

        state = show.get("state")
        attempts = show.get("attempts") or []
        self._note_engine_state(task, show)
        if state in ("queued", "running"):
            if state == "queued" or show.get("attempt_live"):
                self._check_timeout(task, attempts)
            else:
                self._resume(task, len(attempts))
        elif state == "waiting_review":
            self.publish(task, show)
        elif state == "done" and task.research:
            self.answer(task, show, reviewed=True)
        elif state == "done" and self.store.task_mrs(task.task_id):
            # A follow-up the agent answered without changing code: say why, stay in Code Review.
            self.review.answered_without_changes(task, (show.get("outcome") or {}).get("summary") or "",
                                                 self.outside_said(show))
        elif state == "done":
            # succeeded_no_change / succeeded_research, reviewed by Codex: a result, nothing to push.
            summary = (show.get("outcome") or {}).get("summary") or "No code changes were needed."
            outside = self.outside_said(show)
            self.post_whole(task, f"done:{len(attempts)}",
                            "Arceus finished without code changes; the result passed review"
                            + (" with notes for a person, below." if outside else "."),
                            summary, foot=outside, visuals=self.publisher.task_media(task))
            self.store.update_task(task.task_id, state="done", reason="no code changes")
            self.events.emit("task_done", task_id=task.task_id)
        elif state in ("needs_input", "blocked"):
            self.ask(task, show)
        elif state == "failed":
            why = show.get("state_reason") or "failed"
            outcome = show.get("outcome") or {}
            receipt = show.get("receipt") or {}
            if why == "stalled" and self._nudge_stalled(task, len(attempts)):
                return
            if why == "debt" and task.research \
                    and outcome.get("result") in ("succeeded_no_change", "succeeded_research"):
                # The engine reviews code; an answer that changed none it cannot verify and banks as debt.
                # That is how a research ticket normally ends, so the answer goes out, marked as not reviewed.
                self.answer(task, show, reviewed=False)
                return
            if why == "debt" and self.store.task_mrs(task.task_id) \
                    and outcome.get("result") in ("succeeded_no_change", "succeeded_research"):
                # A review round answered without a code change. Bulava cannot verify an empty diff and
                # banks it as debt; nothing is pushed either way, so it is an answer, not a failure.
                self.review.answered_without_changes(task, outcome.get("summary") or "")
                return
            if why == "debt" and self._passed_before(task, receipt, outcome):
                # The work was committed and passed review in an earlier attempt that ended without a declared
                # outcome; this one only said so. Bulava banks the empty diff as debt, but every commit in it
                # is one a passing review saw, so it is published as that review left it.
                self.events.emit("published_earlier_pass", task_id=task.task_id, attempt=len(attempts))
                self.publish(task, show | {"receipt": receipt | {"review": "passed"}})
                return
            if why == "debt" and "VERDICT: PASS" in (receipt.get("review_why") or ""):
                # Codex passed it; Bulava's own verifier did not prove it with a build/test run.
                failed, unproven = self._verifier_gaps(receipt)
                if failed or (not unproven and "[VERIFIER OVERRIDE]" in receipt["review_why"]):
                    verdict = "but the automated checks failed"
                elif unproven:
                    verdict = "but the automated checks were inconclusive"
                else:
                    verdict = "but the automated checks did not confirm it with the project's build and tests"
                self.fail(task, f"The change passed review, {verdict}, so it was not published",
                          self._debt_details(task, receipt, outcome, failed + unproven), attempt=len(attempts))
                return
            if why == "debt" and self._nothing_changed(receipt, outcome):
                # The agent concluded that nothing needs changing, and no repository moved off its base. Bulava reviews
                # no such claim and banks it as debt; it is not a failure but a conclusion for a person to accept
                # (closing the ticket) or send back (a reply).
                self.ask(task, show, no_change=True)
                return
            if why == "needs-user":
                asked = self._review_asked(receipt, attempts)
                if asked:
                    # The reviewers stopped the work for a person's decision: that is a question, put whole on the
                    # ticket, and a plain reply takes the work on, as with any other question.
                    self.ask(task, show, review_asked=asked)
                    return
                said = receipt.get("review_why") or ""
                if said.startswith(GATE_WORKER_BLOCKER):
                    # The agent filed a `blocker` finding: it waits for a person to give or do something (a log, an
                    # access, a re-run), as when it declares `blocked`. A question, and a plain reply takes it on.
                    needs = [f for f in receipt.get("findings") or []
                             if isinstance(f, dict) and f.get("kind") == "blocker"]
                    if not needs:
                        needs = [{"kind": "blocker", "text": said.removeprefix(GATE_WORKER_BLOCKER).strip()}]
                    self.ask(task, show | {"receipt": receipt | {"findings": needs}})
                    return
            reason, details = self._gate_stop(task, why, receipt, outcome, attempts)
            self.fail(task, reason, details, attempt=len(attempts))
        else:
            self.events.emit("unknown_engine_state", task_id=task.task_id, state=state)

    def _passed_without_outcome(self, task: Task, show: dict) -> bool:
        """`waiting_review` with a passed last attempt but no receipt: every repository `task show` lists is at
        its base or at the commit the engine recorded as passed (`repo_reviewed`), and one of them moved."""
        attempts = show.get("attempts") or []
        if show.get("state_reason") != "passed" or not attempts or attempts[-1].get("review") != "passed":
            return False
        repos = show.get("repos") or []
        changed = [r for r in repos if (r.get("reviewed_sha") or "") != (r.get("base_sha") or "")]
        passed = self._repo_reviewed(task)
        return bool(changed) and all(r.get("clean") and passed.get(r.get("path")) == r.get("reviewed_sha")
                                     for r in changed)

    def _repo_reviewed(self, task: Task) -> dict:
        """The engine's record of what the last passing review saw in each repository (tasks.sh, on a pass only)."""
        try:
            data = json.loads((self.cfg.paths.bulava_state / "tasks" / task_key(task.task_id) / "task.json")
                              .read_text())
        except (OSError, ValueError):
            return {}
        return data.get("repo_reviewed") or {}

    def _passed_before(self, task: Task, receipt: dict, outcome: dict) -> bool:
        """An attempt that only declared the outcome an earlier one left out: no MR yet, an empty-diff no-change
        or research claim, and every repository at the commit the last passing review saw (the engine records
        it as `repo_reviewed`, on a pass only), with at least one of them past its base."""
        if self.store.task_mrs(task.task_id) or outcome.get("result") not in ("succeeded_no_change",
                                                                              "succeeded_research"):
            return False
        if "with an empty diff" not in (receipt.get("review_why") or ""):
            return False
        passed = self._repo_reviewed(task)
        repos = receipt.get("repos") or []
        changed = [r for r in repos if (r.get("reviewed_sha") or "") != (r.get("base_sha") or "")]
        return bool(changed) and all(r.get("clean") and passed.get(r.get("path")) == r.get("reviewed_sha")
                                     for r in changed)

    def _note_engine_state(self, task: Task, show: dict) -> None:
        """An `engine_state` line when what `task show` says changes; nothing on a tick where it does not.
        A restarted runner writes the current state once."""
        attempts = show.get("attempts") or []
        seen = (show.get("state"), show.get("state_reason") or "", len(attempts), bool(show.get("attempt_live")))
        if self._engine_seen.get(task.task_id) == seen:
            return
        self._engine_seen[task.task_id] = seen
        last = attempts[-1] if attempts else {}
        self.events.emit("engine_state", task_id=task.task_id, state=seen[0], state_reason=seen[1] or None,
                         attempt=seen[2], attempt_live=seen[3], attempt_kind=last.get("kind"),
                         attempt_started=last.get("started_at"))

    def _nudge_stalled(self, task: Task, attempt: int) -> bool:
        """A stalled attempt gets one `continue` asking it to finish; a stall right after that goes to a person.

        True while the nudge is sent or waits for Bulava; False when the task should fail now.
        """
        if attempt > 1 and self.store.action(f"{task.task_id}:stalled:{attempt - 1}"):
            return False  # the attempt that stalled was itself the nudge
        key = f"{task.task_id}:stalled:{attempt}"
        if not self.store.action(key):
            self.store.action_intent(key, task.task_id, "stalled")
        if not self.workspace.followup_ready(task):
            return True  # the nudge waits for the workspace: not a refusal
        reply = self.engine.send(task_id=task.task_id, message_id=f"stalled-{task.task_id}-{attempt}", source="other",
                                 author=self.cfg.tracker.bot_user, repo=Path(task.repo_path), text=STALLED_NUDGE,
                                 clearance=trusted(STALLED_NUDGE), extra_dirs=self.workspace.extra_dirs_file(task))
        if reply.rc == 6:
            self.events.emit("send_busy", task_id=task.task_id, reason=reply.why())
            return True
        if not reply.accepted:
            self.store.action_done(key, "refused")
            return False
        with self.store.transaction():
            self.store.update_task(task.task_id, state="dispatched", attempt_started=self.now().isoformat())
            self.store.action_done(key, json.dumps({"attempt": reply.data.get("attempt")}))
        self.events.emit("stalled_nudged", task_id=task.task_id, attempt=attempt, tier=reply.tier)
        try:
            self.comment_once(task, f"stalled:{attempt}",
                              "The agent's session stopped at its prompt without finishing. The runner asked it "
                              "once to pick the work up and finish; if it stalls again, the ticket comes back to you.")
        except ServiceError as e:
            self.events.emit("notify_pending", task_id=task.task_id, reason=str(e))
        return True

    def _nothing_changed(self, receipt: dict, outcome: dict) -> bool:
        """An unreviewed `succeeded_no_change` with nothing on the branch at all: every repository the receipt lists
        clean and still at its base. Commits an earlier attempt left, or checks that failed, are not this case."""
        said = receipt.get("review_why") or ""
        if outcome.get("result") != "succeeded_no_change" or GATE_VERIFIER in said:
            return False
        if (receipt.get("codex") or {}).get("status") != "unreviewed" and not said.startswith(GATE_NO_CHANGE):
            return False
        repos = receipt.get("repos") or []
        if not repos or self._verifier_gaps(receipt, causes=False)[0]:
            return False
        return all(r.get("clean") and r.get("base_sha") and r.get("reviewed_sha") == r.get("base_sha") for r in repos)

    def _run_report(self, receipt: dict, attempts: list[dict], name: str) -> str:
        """A file the review gate wrote for this attempt (texts.run_report), or nothing."""
        return run_report(self.cfg.paths.bulava_state, receipt, attempts, name)

    def _gate_note(self, receipt: dict, attempts: list[dict]) -> str:
        """The review gate's notes for this attempt (`blocked.md`), or nothing."""
        return self._run_report(receipt, attempts, "blocked.md")

    def _gate_said(self, receipt: dict, attempts: list[dict]) -> str:
        """The review's findings with the gate's own line at their end: the receipt's `review_why` is the first 4000
        bytes of them, and when a stop at acceptance is not in it, the whole findings from this attempt's
        `review.json`. A report that cannot be read, or is another run's, adds nothing."""
        said = receipt.get("review_why") or ""
        if GATE_MOVED in said or GATE_UNREADABLE.search(said):
            return said
        return review_said(self.cfg.paths.bulava_state, receipt, attempts)

    def outside_of(self, show: dict) -> str:
        """The objections only a person can settle that a result was accepted with (texts.outside_notes), or nothing
        for any other result. They are Codex's words about the agent's report: cleaned like the agent's own, cut when
        long, and said to be unreadable when the gate's list cannot be found."""
        receipt = show.get("receipt") or {}
        full = self._gate_said(receipt, show.get("attempts") or [])
        if not accepted_outside(receipt, full, at_limit=False):  # a ticket is sent without --report-at-limit
            return ""
        notes = re.sub(r"\[arceus:", "[arceus :", short_text(outside_notes(full), 3000))
        return self.events.redact(notes) if notes else OUTSIDE_UNREAD

    def outside_said(self, show: dict) -> str:
        """What a result accepted with objections only a person can settle puts on the ticket beside it, or nothing."""
        notes = self.outside_of(show)
        return f"**Left for a person to decide.** {OUTSIDE_LEAD}\n\n{notes}" if notes else ""

    @staticmethod
    def _spelled_option(task: Task, text: str) -> str:
        """An answer that is only an option's number, as the question on the ticket asks for, goes on with the option's
        words: the brief the agent gets has the question's text, not its options."""
        m = re.fullmatch(r"\s*(\d{1,2})\s*[.)]?\s*", text)
        try:
            options = (json.loads(task.question or "{}") or {}).get("options") or []
        except (ValueError, AttributeError):
            options = []
        if m and 1 <= int(m[1]) <= len(options):
            return f"{m[1]}. {options[int(m[1]) - 1]}"
        return text

    def _review_churned(self, task_id: str) -> bool:
        """Whether the review stopped because every fix brought a new blocker: the task's review list
        (`review-ledger-<task key>` under bulava_state, kept across attempts) counts such rounds as `churn` beside the
        rounds without progress (`stall`), and when all of those were churn the gate said so (review-gate.sh,
        stall_why). Its words are only in the run's journal, which goes with the session."""
        try:
            d = json.loads((self.cfg.paths.bulava_state / f"review-ledger-{task_key(task_id)}").read_text())
            churn, stall = int(d.get("churn") or 0), int(d.get("stall") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            return False
        return churn >= STALL_LIMIT and churn >= stall

    def _review_asked(self, receipt: dict, attempts: list[dict]) -> str:
        """What the reviewers asked a person when they stopped this attempt (`texts.review_stop`), from the review
        gate's note; empty for any other `needs-user`."""
        return self.events.redact(review_stop(self._gate_note(receipt, attempts)))

    def _gate_stop(self, task: Task, why: str, receipt: dict, outcome: dict, attempts: list[dict]) -> tuple[str, str]:
        """The reason and the details a failed attempt puts on the ticket. `needs-user` and `debt` cover several
        different stops of the review gate; each one Bulava names in its receipt gets words of its own, so the ticket
        says what happened rather than that a review wanted something. Only what the runner picked out goes on the
        ticket, never `review_why` whole: it can hold a CLI's stderr and paths on the server."""
        summary = outcome.get("summary") or ""
        said = receipt.get("review_why") or ""
        # Names and exit codes only: what a check printed stays in the run's own logs on the server.
        if why == "needs-user":
            # The review passed, and then the gate would not accept it (hooks/review-gate.sh, guard_before_accept):
            # this is why the attempt stopped, whatever the findings above that line say.
            full = self._gate_said(receipt, attempts)
            if GATE_MOVED in full:
                n = re.search(r"(\d+) times in a row", full.partition(GATE_MOVED)[2])
                times = f"{n[1]} times in a row" if n else "several times in a row"
                return ("the work kept changing after the review read it, so nothing was published",
                        "\n\n".join(x for x in (
                            f"The review finished {times}, and each time the branch had moved by the time its verdict "
                            "was to be acted on: a new commit or a change in the working tree. Something keeps changing "
                            "the work after the review (the agent, or a process it left running). A `/continue` has "
                            "the work reviewed again as it stands.", summary) if x))
            if GATE_UNREADABLE.search(full):
                return ("the state of the work could not be read after the review, so nothing was published",
                        "\n\n".join(x for x in (
                            "The review cannot be shown to cover the work as it is now, and the agent cannot fix "
                            "that. Someone with access to the server should check that the user Arceus runs as can "
                            "read the task's repositories with git (objects borrowed from another clone through git "
                            "alternates are a common cause), then reply `/continue` to have the work reviewed again.",
                            summary) if x))
        if why == "needs-user" and GATE_FINAL in said:
            # The heavy checks registered with `add-check --final` run once the review accepts the work; they did not
            # pass in this attempt or left nothing readable, and nothing is accepted without them. Their evidence is
            # the verifier's too (a check that could not start is a `fail` there): this, not that, is why it stopped.
            self._log_verifier_gaps(task, receipt)
            return ("the review accepted the work, but its final checks did not pass or left no readable result, "
                    "so nothing was published"), summary
        failed, unproven = self._verifier_gaps(receipt, causes=False) if why in ("debt", "needs-user") else ([], [])
        if failed or GATE_VERIFIER in said:
            self._log_verifier_gaps(task, receipt)
            # The project's own checks failed in this attempt's last round, so Bulava turned whatever Codex said into
            # a FAIL until the gate's limit (which banks it as debt with no words of its own): the failing checks are
            # the reason, not the review.
            return ("the project's automated checks kept failing, so the work was not accepted",
                    self._debt_details(task, receipt, outcome, failed + unproven))
        if why == "debt" and outcome.get("result") == "succeeded_no_change" and (
                (receipt.get("codex") or {}).get("status") == "unreviewed" or said.startswith(GATE_NO_CHANGE)):
            # Bulava reviews no claim that nothing needs changing (engine/SERVER.md, "unreviewed"). With nothing on
            # the branch it is a question (_nothing_changed); here the branch has commits no review passed.
            moved = [r for r in receipt.get("repos") or [] if r.get("reviewed_sha") != r.get("base_sha")]
            if moved:
                return ("the agent's last attempt said nothing more needed changing, but the commits it made earlier "
                        "were never reviewed, so nothing was published", self._debt_details(task, receipt, outcome))
            return ("the agent changed no code, saying none was needed, and that conclusion was not reviewed "
                    "in this attempt", summary)
        if why == "needs-user":
            if said.startswith(GATE_UNREACHABLE):
                return "the reviewer (Codex) could not be reached, so the work was not reviewed", summary
            if said.startswith(GATE_UNCOMMITTED):
                where = sorted({Path(p).name for p in said.partition(":")[2].split() if p.startswith("/")})
                left = f"Left uncommitted in: {', '.join(where)}." if where else ""
                return ("the agent left work uncommitted after being asked to commit it",
                        "\n\n".join(x for x in (left, summary) if x))
            if said.startswith(GATE_WORKER_FAILED):
                return "the agent reported that it could not finish the task", summary
            last = re.split(r"(?m)^(?=## )", self._gate_note(receipt, attempts).strip())[-1].partition("\n")[0]
            if (GATE_STALLED in last or GATE_FAIL in said) and self._review_churned(task.task_id):
                found = review_findings(said)
                listed = ["The review's findings still open:", *(f"- {self.events.redact(f)}" for f in found)]
                return ("the review stopped because every fix brought a new blocking problem, so a person has to "
                        "decide how to go on",
                        "\n\n".join(x for x in ("\n".join(listed) if found else "", summary) if x))
            if GATE_STALLED in last:
                found = review_findings(said)
                listed = ["The review's findings that kept coming back:",
                          *(f"- {self.events.redact(f)}" for f in found)]
                return ("the review kept finding the same problems, with no progress between rounds",
                        "\n\n".join(x for x in ("\n".join(listed) if found else "", summary) if x))
            if GATE_FAIL in said:
                # Rounds ran out (the gate's hard limit) with findings the fix check never saw closed.
                found = review_findings(said)
                listed = ["The review's findings still open:", *(f"- {self.events.redact(f)}" for f in found)]
                return ("the review still found problems when its rounds ran out",
                        "\n\n".join(x for x in ("\n".join(listed) if found else "", summary) if x))
            return GATE_STOPPED, summary
        return FAIL_REASONS.get(why) or FAIL_REASONS.get(outcome.get("reason") or "") or why, summary

    def _verifier_criteria(self, receipt: dict) -> list[tuple[Path, dict]]:
        """The verifier's failed and inconclusive checks for this run, as its evidence.json files have them."""
        run_id = receipt.get("run_id") or ""
        if not run_id or "/" in run_id:
            return []
        out = []
        for path in sorted((self.cfg.paths.bulava_state / "runs" / run_id / "evidence").glob("*/evidence.json")):
            try:
                criteria = json.loads(path.read_text()).get("criteria") or []
            except (OSError, ValueError, AttributeError):
                continue
            out += [(path, c) for c in criteria if isinstance(c, dict) and c.get("status") in ("fail", "inconclusive")]
        return out

    def _verifier_gaps(self, receipt: dict, causes: bool = True) -> tuple[list[str], list[str]]:
        """The verifier's failed and inconclusive checks, one line each for the ticket, never with a check's command
        (it can carry a token or an address). `causes`: the check's name as its author wrote it, and the line of its log
        (or its note) that names the cause, through the runner's redaction. Without it only a neutral label ("check 2",
        in the evidence's order) and the exit code: what the agent or the project wrote stays in the run's evidence on
        the server (`_log_verifier_gaps` says which run)."""
        failed, unproven = [], []
        for n, (path, c) in enumerate(self._verifier_criteria(receipt), 1):
            name = short_text(str(c.get("criterion") or "").strip(), 200) if causes else ""
            line = f"`{name}`" if name else f"check {n}"
            line += f" failed (exit {c.get('exit_code')})" if c.get("status") == "fail" else " was inconclusive"
            hint = (c.get("note") or log_hint(path.parent / Path(c.get("artifact") or "").name)) if causes else ""
            if hint:
                line += f": {hint}"
            (failed if c.get("status") == "fail" else unproven).append(self.events.redact(line))
        return failed, unproven

    def _log_verifier_gaps(self, task: Task, receipt: dict) -> None:
        """Which check a ticket's label stands for, in the event log: its number, status and exit code, and the run whose
        evidence has the rest. The event log goes on to Loki, so a check's name, command, note and output stay in the
        run's own evidence on the server (`runs/<run_id>/evidence/*/evidence.json`), never in the event."""
        for n, (_, c) in enumerate(self._verifier_criteria(receipt), 1):
            self.events.emit("verifier_gap", task_id=task.task_id, run_id=receipt.get("run_id"), check=n,
                             status=c.get("status"), exit_code=c.get("exit_code"))

    def _debt_details(self, task: Task, receipt: dict, outcome: dict, gaps: list[str] = ()) -> str:
        """Where the unpublished work is and what the review noted, for the person who decides next."""
        home = self.cfg.paths.workspace.resolve()
        changed = [Path(r["path"]).name for r in receipt.get("repos") or []
                   if r.get("reviewed_sha") and r.get("reviewed_sha") != r.get("base_sha")
                   and Path(r["path"]).resolve() != home]
        lines = []
        if gaps:
            lines += ["Automated checks that did not pass:", *(f"- {g}" for g in gaps[:8]), ""]
        lines += [f"The work is committed on branch `{task.branch}` in: {', '.join(changed) or 'no repository'}."]
        notes = [unattributed(f.get("text", "")).strip() for f in receipt.get("findings") or [] if f.get("text")]
        if notes:
            lines += ["", "Review notes:", *(f"- {n}" for n in notes[:5])]
        if outcome.get("summary"):
            lines += ["", f"Summary of the work: {unattributed(outcome['summary']).strip()}"]
        return "\n".join(lines)

    def _limits_exhausted(self) -> list[str]:
        """Which subscription windows Bulava last read as used up (usage.json, codex-usage.json)."""
        out = []
        for provider, name in (("claude", "usage.json"), ("codex", "codex-usage.json")):
            try:
                data = json.loads((self.cfg.paths.bulava_state / name).read_text())
            except (OSError, ValueError):
                continue
            for window in ("five_hour", "seven_day"):
                used = (data.get(window) or {}).get("used_percentage")
                if isinstance(used, (int, float)) and used >= 100:
                    out.append(f"{provider} {window}")
        return out

    def _check_timeout(self, task: Task, attempts: list[dict]) -> None:
        # A usage-limit pause is not a hang: the clock stops while the attempt waits for a usage window, as the engine
        # records it for this very attempt (paused-for-limit.json). One that goes on working while a limit is out (a
        # final check beating, background agents) is not paused. Without the progress watcher a used-up limit is
        # all there is to go by.
        out = self._limits_exhausted()
        last_attempt = attempts[-1] if attempts else {}
        did = last_attempt.get("dispatch_id") or ""
        lim, now = self.cfg.limits, self.now()
        alive = self.liveness(task.task_id, did) if self.liveness else None
        waits = alive.paused if self.liveness and alive else bool(out)
        paused, resumed = self._pause(task, did, now, waits, out, alive.pause_cleared_at if alive else None,
                                      alive.pause_recorded_at if alive else None)
        if waits:
            return
        began = parse_ts(last_attempt.get("started_at"))
        times = [t for t in (began, parse_ts(task.attempt_started)) if t]
        started = max(times) if times else None
        if not started:
            return
        # Silence is measured from the attempt's newest sign of life: a review that keeps going back and forth for
        # hours is working, not hung. The ceiling bounds the attempt however busy it is, counted from its start in the
        # engine without its pauses for a usage limit (a pause neither counts nor starts the count again).
        if (now - (began or started)).total_seconds() - paused > lim.attempt_ceiling.total_seconds():
            self.engine.stop(Path(task.repo_path))
            self.fail(task, f"the attempt ran out of time: no verdict in {_hours(lim.attempt_ceiling)}, still working"
                            f"{self._where(task, alive)}", attempt=len(attempts))
            return
        # A pause that ended is a fresh start for the silence: the attempt could not have shown life while it waited.
        last = max([started, *([datetime.fromtimestamp(alive.at, UTC)] if alive and alive.at else []),
                    *([resumed] if resumed else [])])
        if now - last > lim.attempt_timeout:
            self.engine.stop(Path(task.repo_path))
            self.fail(task, f"the agent hung: no sign of activity for {_hours(lim.attempt_timeout)}"
                            f"{self._where(task, alive)}", attempt=len(attempts))

    def _pause(self, task: Task, dispatch_id: str, now: datetime, waits: bool, limits: list[str],
               cleared_at: float | None, recorded_at: float | None = None) -> tuple[float, datetime | None]:
        """The seconds attempt `dispatch_id` has stood paused for a usage window, the pause now running included, and
        when its last pause ended. Kept with the task (attempt_pause: {dispatch, since, total, ended}), so a restart
        neither loses nor restarts them; another attempt's is dropped, and so on disk too. A pause begins when the engine
        recorded it (its marker's recorded_at, not before the last one ended), else when the runner first sees it; it
        ends when the engine cleared it (`pause-last.json` cleared_at, after it began), else when the runner sees it
        over. So a runner that was down counts the pause the engine kept, no more and no less."""
        try:
            p = json.loads(task.attempt_pause or "{}")
        except ValueError:
            p = {}
        changed = not isinstance(p, dict) or p.get("dispatch") != dispatch_id
        if changed:
            p = {"dispatch": dispatch_id, "since": None, "total": 0.0}
        since = parse_ts(p.get("since"))
        if waits and not since:
            floor = parse_ts(p.get("ended"))
            rec = datetime.fromtimestamp(recorded_at, UTC) if recorded_at else None
            since = rec if rec and rec <= now and not (floor and rec < floor) else now
            p["since"], changed = since.isoformat(), True
            self.events.emit("attempt_paused_for_limit", task_id=task.task_id, limits=limits)
        elif waits and since and recorded_at and cleared_at:
            # Still paused to the runner, but the engine took that pause off and recorded a new one meanwhile (the
            # runner was down between them): two pauses, the time between them worked.
            cleared, rec = datetime.fromtimestamp(cleared_at, UTC), datetime.fromtimestamp(recorded_at, UTC)
            if since < cleared <= rec <= now:
                p["total"] = float(p.get("total") or 0) + (cleared - since).total_seconds()
                p["ended"], p["since"], since, changed = cleared.isoformat(), rec.isoformat(), rec, True
        elif not waits and since:
            cleared = datetime.fromtimestamp(cleared_at, UTC) if cleared_at else None
            end = cleared if cleared and since < cleared <= now else now
            p["total"] = float(p.get("total") or 0) + (end - since).total_seconds()
            p["since"], p["ended"], since, changed = None, end.isoformat(), None, True
        if changed:
            self.store.update_task(task.task_id, attempt_pause=json.dumps(p))
        return (float(p.get("total") or 0) + ((now - since).total_seconds() if since else 0.0),
                parse_ts(p.get("ended")))

    def _where(self, task: Task, alive: Liveness | None) -> str:
        """Where a stopped attempt was, for its reason: the step, the review round, the review's open items."""
        parts = [*([f"last step: {alive.step}"] if alive and alive.step else []),
                 *([f"review round {alive.round}"] if alive and alive.round else [])]
        open_ids = self._open_review_ids(task.task_id)
        if open_ids:
            parts.append("open review items: " + ", ".join(open_ids))
        return f" ({'; '.join(parts)})" if parts else ""

    def _open_review_ids(self, task_id: str) -> list[str]:
        """The ids still open in the task's review list (`review-ledger-<task key>`, kept across attempts)."""
        try:
            d = json.loads((self.cfg.paths.bulava_state / f"review-ledger-{task_key(task_id)}").read_text())
            return [str(i["id"]) for i in d.get("items") or []
                    if isinstance(i, dict) and i.get("open") and not i.get("same_as") and i.get("id")]
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            return []

    def _resume(self, task: Task, attempt: int) -> None:
        if not self.workspace.followup_ready(task):
            return  # sent on a later tick, once the workspace is free
        reply = self.engine.send(task_id=task.task_id, message_id=f"resume-{task.task_id}-{attempt}", source="other",
                                 author=self.cfg.tracker.bot_user, repo=Path(task.repo_path),
                                 extra_dirs=self.workspace.extra_dirs_file(task), text=RESUME, clearance=trusted(RESUME))
        self._after_send(task, reply, "attempt_resumed")

    def _after_send(self, task: Task, reply: Reply, event: str, untag: str | None = None, **fields) -> bool:
        if reply.accepted:
            with self.store.transaction():
                self.store.update_task(task.task_id, state="dispatched", question_id=None, question_at_ms=None,
                                       attempt_started=self.now().isoformat())
                if untag:
                    self.store.action_intent(f"{task.task_id}:untag:{untag}:{reply.data.get('attempt')}",
                                             task.task_id, "untag", json.dumps({"tag": untag}))
            self.events.emit(event, task_id=task.task_id, tier=reply.tier, attempt=reply.data.get("attempt"), **fields)
            return True
        if reply.rc == 6:
            self.events.emit("send_busy", task_id=task.task_id, reason=reply.why())
            return False
        self.fail(task, f"the execution engine did not accept the follow-up ({reply.why()})")
        return False

    # -- outcomes -------------------------------------------------------------------------------

    def fail(self, task: Task, reason: str, details: str = "", attempt: int | None = None,
             also: Callable[[], None] | None = None) -> None:
        """`also` runs inside the same transaction: what has to land with the failure or not at all."""
        # A failure outside an attempt is numbered among the task's failure comments, never named by its
        # words: a new wording in a later version must not make the same failure a new comment. A failure
        # recorded before is never named again (its intent keeps its own kind), and one that never reached
        # the transaction below gets the same number when it is seen again.
        kind = f"failed:{attempt}" if attempt is not None else \
            f"failed:n{self.store.count_actions(f'{task.task_id}:comment:failed:') + 1}"
        if task.state in ("dispatched", "needs_input") and task.branch:
            self._save_progress(task)
        head = (f"Arceus could not answer this ticket: {reason}." if task.research else
                f"Arceus could not take this ticket to a merge request: {reason}.")
        foot = ""
        if task.branch and task.research:
            foot = (f"To have Arceus try again, reply with a comment that starts with `{CONTINUE}`, followed "
                    "by anything it should know.")
        elif task.branch:
            foot = (f"To have Arceus pick this up again, reply with a comment that starts with "
                    f"`{CONTINUE}`, followed by anything it should know (what was fixed, what to do "
                    f"differently). Its branches and commits are kept.")
        # The details whole, in parts when long: every part is journaled with the failure, below.
        pieces = [(piece_kind(kind, i), p) for i, p in enumerate(ticket_pieces(head, details, foot), 1)]
        # Our own state first: it must not depend on the tracker being up. The comment and the tag go
        # through the journal, and retry_pending() finishes them if the tracker fails right now.
        # The state and both intents in one transaction: a crash or a tracker failure after it
        # leaves the comment and the tag to retry_pending(), never lost.
        tag = self.cfg.tracker.tags.failed
        tag_key = f"{task.task_id}:tag:{tag}:{kind}"
        with self.store.transaction():
            task = self.store.update_task(task.task_id, state="failed", reason=reason,
                                          failed_at_ms=int(self.now().timestamp() * 1000))
            self.store.action_intent(tag_key, task.task_id, "tag", json.dumps({"tag": tag}))
            for k, text in pieces:
                self.store.action_intent(f"{task.task_id}:comment:{k}", task.task_id, "comment",
                                         json.dumps({"kind": k, "text": text}))
            if also:
                also()
        self.events.emit("task_failed", task_id=task.task_id, reason=reason)
        try:
            for k, text in pieces:
                self.comment_once(task, k, text)
            self.tag_once(task, tag, tag_key)
        except ServiceError as e:
            self.events.emit("notify_pending", task_id=task.task_id, reason=str(e))

    def stop_closed(self, task: Task, closed: list[tuple[str, str]]) -> None:
        """People closed every MR of the task without merging any: their decision, not a failure. The task stops,
        with no failure tag; a `/continue` still picks it up, as after a failure. `closed`: (url, who closed it)."""
        # Numbered like a failure: the task may be continued and closed again, and that is another comment.
        kind = f"closed:n{self.store.count_actions(f'{task.task_id}:comment:closed:') + 1}"
        who = sorted({by for _, by in closed if by})
        by = f" by {', '.join(who)}" if who else ""
        body = (f"Every merge request of this task was closed without merge{by}, "
                "so Arceus has stopped working on it:\n" + "\n".join(f"- {url}" for url, _ in closed) +
                f"\n\nTo have Arceus pick this up again, reply with a comment that starts with `{CONTINUE}`, followed "
                "by what it should do differently. Its branches and commits are kept.")
        with self.store.transaction():
            task = self.store.update_task(task.task_id, state="stopped", reason="every merge request was closed "
                                          "without merge", failed_at_ms=int(self.now().timestamp() * 1000))
            self.store.action_intent(f"{task.task_id}:comment:{kind}", task.task_id, "comment",
                                     json.dumps({"kind": kind, "text": body}))
        self.events.emit("task_stopped", task_id=task.task_id, reason="merge requests closed",
                         mrs=[url for url, _ in closed])
        try:
            self.comment_once(task, kind, body)
        except ServiceError as e:
            self.events.emit("notify_pending", task_id=task.task_id, reason=str(e))

    def _save_progress(self, task: Task, how: str = "failed") -> tuple[list[str], list[str]]:
        """The failed (or `/stop`ped: `how`) attempt's uncommitted work, committed on the task branch where it
        stands. Returns the repositories where there was some, and those where it could not be committed (with why).

        Nothing is lost for a later `/continue`, and the shared workspace is clean for the next task
        (Bulava refuses to start on a dirty tree). It is reviewed with the rest before anything is
        published; the runner never pushes a commit Codex did not accept.
        """
        saved, failed = [], []
        for name in self.workspace.names(task):
            path = self.cfg.paths.workspace / name
            try:
                self._end_unfinished(task, name, path)
                if not (path / ".git").exists() or self.git.current_branch(path) != task.branch \
                        or self.git.is_clean(path):
                    continue
                sha = self.git.commit_all(path, f"WIP [{task.task_id}]: uncommitted work of a {how} attempt, "
                                                "kept by the Arceus runner")
                self.events.emit("progress_saved", task_id=task.task_id, repo=name, sha=sha)
                saved.append(name)
            except GitError as e:
                self.events.emit("progress_not_saved", task_id=task.task_id, repo=name, reason=str(e))
                failed.append(f"`{name}`: {str(e)[:300]}")
        return saved, failed

    def _end_unfinished(self, task: Task, name: str, path: Path) -> str | None:
        """A rebase, cherry-pick, revert or merge the attempt left half done is undone: the branch is back as it
        was before it, with every commit it had.

        Committing in the middle of one would commit conflict markers (on a detached HEAD, in a rebase), and a
        checkout would leave it hanging over the next task in this repository."""
        if not (path / ".git").exists():
            return None
        operation = self.git.unfinished(path)
        if operation:
            self.git.abort(path, operation)
            self.events.emit("git_operation_aborted", task_id=task.task_id, repo=name, operation=operation)
        return operation

    def publish(self, task: Task, show: dict) -> None:
        if task.research:
            # Whatever the agent committed, a research ticket publishes nothing: its answer is the result.
            self.answer(task, show, reviewed=False)
            return
        attempt = len(show.get("attempts") or [])
        receipt = show.get("receipt") or {}
        if not receipt.get("review") and self._passed_without_outcome(task, show):
            # The attempt passed review but ended without a declared outcome, so Bulava wrote no receipt (staging,
            # STG-29 and STG-37). What the review accepted is in `task show` and in `repo_reviewed`.
            self.events.emit("published_without_outcome", task_id=task.task_id, attempt=attempt)
            receipt = {"review": "passed", "repos": show["repos"], "no_outcome": True}
            show = show | {"receipt": receipt}
        if receipt.get("review") != "passed":
            self.fail(task, f"the review verdict is \"{receipt.get('review')}\", nothing to publish", attempt=attempt)
            return
        # Nothing half done is published, and nothing half done stays behind in the shared workspace either.
        left = [f"{name}: a {op} was left half done; it is undone, the branch is back as it was before it"
                for name in self.workspace.names(task)
                if (op := self._end_unfinished(task, name, self.cfg.paths.workspace / name))]
        if left:
            self.fail(task, "the attempt left a git operation half done, nothing was pushed", "\n".join(left),
                      attempt=attempt)
            return
        if self.publisher.publish(task, show, attempt):
            self.published.add(task.task_id)

    def comment_with_media(self, task: Task, kind: str, text: str,
                           visuals: list[media.MediaItem]) -> tuple[str, int] | None:
        """comment_once, with the screenshots and recordings not yet on the ticket attached to it."""
        return self.post_whole(task, kind, text, visuals=visuals)[0]

    def post_whole(self, task: Task, kind: str, head: str, text: str = "", foot: str = "",
                   visuals: list[media.MediaItem] = ()) -> list[tuple[str, int] | None]:
        """A comment whose `text` (the agent's words) reaches the ticket whole: split into parts when long
        (ticket_pieces), never cut. The screenshots not yet on the ticket go with the last part. Each part goes
        through comment_once, so a retry posts only the parts that are missing. Returns each part's (id, ms)."""
        fresh = [m for m in visuals if (self.store.action(self._attach_key(task, m)) or ("",))[0] != "done"] \
            if self.tracker.supports_attachments else []
        tail = ticket_media_text(self.tracker, fresh) if fresh else ""
        pieces = ticket_pieces(head, text, foot, tail)
        posted = [self.comment_once(task, piece_kind(kind, i), p) for i, p in enumerate(pieces, 1)]
        if posted[-1] and fresh:
            self._ticket_media(task, posted[-1][0], fresh)
        return posted

    @staticmethod
    def _attach_key(task: Task, m: media.MediaItem) -> str:
        return f"{task.task_id}:attach:{m.sha256}"

    def _ticket_media(self, task: Task, comment_id: str, items: list[media.MediaItem]) -> None:
        """Attach the files to the runner's comment on the ticket; a file already on the ticket is not sent again."""
        for m in items:
            key = self._attach_key(task, m)
            if (self.store.action(key) or ("",))[0] == "done":
                continue
            self.store.action_intent(key, task.task_id, "attach", m.upload_name)
            try:
                self.tracker.attach(task.issue_db_id, comment_id, m.upload_name, m.data(), m.mime)
            except (BadRequest, NotFound) as e:
                self.events.emit("media_skipped", task_id=task.task_id, detail=f"{m.path.name} on the ticket: {e}")
                continue
            self.store.action_done(key)


def refusal_words(e: ServiceError) -> str:
    """What a service said when it refused a request, for people: the message in its JSON body (YouTrack's
    `error_description`, a `message` or an `error`), else the body, else the error. The body is only its start
    (http.py keeps 500 characters), so a cut-off JSON is read for the message too. The message is made encodable
    (http.encodable) as the services' JSON is: half an emoji escaped in it would fail the comment that quotes it."""
    body = (e.body or "").strip()
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    for key in ("error_description", "message", "error"):
        if isinstance(data, dict):
            value = data.get(key)
        else:
            m = re.search(rf'"{key}"\s*:\s*("(?:[^"\\]|\\.)*")', body)
            try:
                value = json.loads(m.group(1)) if m else None
            except ValueError:
                value = None
        if isinstance(value, str) and value.strip():
            return encodable(value.strip())
    return body or str(e)
