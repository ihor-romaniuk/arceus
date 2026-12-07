"""The loop after the MR: watch, gather, send back, publish again.

For every task in Code Review the runner reads each of its MRs on the code host (integrations.CodeHost):

- review notes by people, in every discussion, so a late reply in an old thread is seen too. A note that mentions
  the bot (`@<bot_user>`, as the host writes a mention) is a request to it. A note without the mention is people
  talking to each other and wakes nothing, unless the relevance classifier is on (relevance.py): then a note
  written after the MR was published and the classifier switched on, in a thread still open, is read by it once
  and goes to the agent as a mention does, unless the classifier is sure it is not for the agent. Such a note is
  recorded, so it is not asked about again; one the classifier gave no answer on is read as with it off, and asked
  about again on a later poll;
- the newest CI run: a failure of the commit the runner published is a CI signal, with the
  failed jobs and the end of their logs; a run still going, cancelled or for an older
  commit is not;
- a conflict that the host has confirmed (MRStatus.conflict is True; still being worked out is not);
- comments on the ticket by people on the allowlist. With the relevance classifier off, each one goes to the
  agent. With it on, one written after the MRs were published and the classifier switched on is read by it once,
  and one it is sure is not for the agent is recorded and wakes nothing; one that mentions the tracker's bot, or
  has only files, which the classifier cannot read, goes without asking it. A comment taken with the classifier
  on gets the bot's 👀, so a person sees what was taken and what was not; one the classifier gave no answer on
  goes as with it off, without the reaction;
- the MR's state: all merged ends the task, one closed without merge stops it.

Each signal is stored once (SQLite), so a repeated poll or a restart sends nothing twice. When
`review_debounce` has passed since the newest signal, they go through the security screen
(screening.py) and then to the agent as one follow-up of the same Bulava task (`worker-send --relation continue --source mr|ci|<tracker>`). Each MR thread
goes whole, earlier notes included, so a short "why?" keeps its context. A round with a comment on the ticket in it
also brings along what people said to each other that the agent has not read: the threads they left open on the MRs
(open_threads) and the ticket comments the relevance classifier was sure are not for the agent, written since the
ticket's comments last went to it (unaddressed), so "do what was suggested above" can be followed. The agent decides per
thread whether it asks for a code change or only for an answer, and leaves one answer per thread
in a file (replies.py). After Codex passes the fix, Delivery.publish pushes it to the same branch
and calls after_publish(), which posts those answers in their threads; a round that changed no
code posts them through answered_without_changes(). A round counts against `max_review_rounds`
only when it ends in published code; one answered without a change counts against
`max_review_answers`.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from arceus_runner import materials, replies
from arceus_runner.db import REVIEW_UNDER_WAY, ReviewStore, Signal, Task
from arceus_runner.engine import EngineError
from arceus_runner.gitops import GitError
from arceus_runner.http import BadRequest, NotFound, ServiceError
from arceus_runner.integrations import CodeHost, Comment, MRStatus, Note, key_part
from arceus_runner.relevance import FOR, NOT, UNADDRESSED, Item, Message, ticket_item
from arceus_runner.screening import is_decision
from arceus_runner.texts import is_stop
from arceus_runner.times import parse_time

KIND_TITLES = {
    "code_review": "What the code review found that has to change",
    "review": "Review comments on the MR",
    "ci": "Failed CI",
    "conflict": "Conflicts with the target branch",
    "moved": "New commits on the branch that you do not have",
    "closed": "Merge requests people closed without merging",
    "ticket": "Comments on the ticket",
}
TRACE_JOBS = 3
TRACE_CHARS = 2500
NOTE_CHARS = 2000    # one note of a thread, as the agent sees it
THREAD_CHARS = 8000  # one thread: its first note and the latest ones, the middle left out
REPLY_CHARS = 8000   # one reply in a thread: the agent's answer is cut to this
OPEN_THREADS_CHARS = 60000
MIN_OPEN_THREAD_CHARS = 1500
OPEN_THREADS_TITLE = "Open discussions on the merge requests"
UNADDRESSED_TITLE = "Comments on the ticket not addressed to you"
UNADDRESSED_CHARS = 20000  # the ticket comments a follow-up brings along (unaddressed_section), together
_OUR_MARKER = re.compile(r"\s*<!-- arceus:[^>]*-->")


def conflict_text(repo: str, target: str, default: str = "") -> str:
    """`default`: the branch the task branch was started from, when the MR now merges somewhere else."""
    if default and default != target:
        how = (f"The task branch was started from {default}; move only this ticket's commits onto the latest "
               f"{target}, none of {default}'s: git fetch origin && git rebase --onto origin/{target} <base>, "
               f"where <base> is the commit just below your first commit for this ticket (git log --oneline "
               f"origin/{target}..HEAD lists what moves; nothing of {default} may be in it afterwards).")
    else:
        how = f"Rebase the task branch onto the latest {target}: git fetch origin && git rebase origin/{target}."
    return (f"The MR in {repo} conflicts with {target}. {how} Resolve each conflict, git add the files and "
            f"git rebase --continue until the rebase is done; never leave it half done (git status shows no "
            f"rebase in progress), and do not merge {target} in. If earlier rounds merged {target} into the "
            f"branch, the rebase replays its commits without those merges and their conflicts may come up again: "
            f"resolve them the same way. "
            f"Then run the checks again. Do not push: the runner publishes the rebased branch to the same MR.")


def _pull_rebase(branch: str) -> str:
    return (f"Put your commits on top of theirs: git pull --rebase origin {branch}, resolving any conflicts and "
            f"finishing with git rebase --continue.")


_MOVED_TAIL = "Keep every one of their changes, and do not merge. Do not push: the runner publishes the branch."
_ROUND_RULE = ("- Make code changes with new commits on the same branch and commit everything. Rebase only "
               "as a conflict or a push by people above asks; never merge and never push. If nothing in this "
               "round needs a code change, change nothing and say why in your result.")
def _closed_id(mr) -> str:
    return f"closed-{key_part(mr.project_id)}-{key_part(mr.iid)}"


_ts = parse_time


def _note_signal(mr, note_id) -> str:
    return f"note-{key_part(mr.project_id)}-{key_part(note_id)}"


def ticket_signal(comment_id) -> str:
    """A ticket comment's signal: one key for the comment in a round, as an answer and as the classifier's record."""
    return f"yt-{comment_id}"


def ticket_text(x: Comment) -> str:
    """A ticket comment as a round shows it, and as the classifier's record of one it ruled out keeps it."""
    said = x.text.strip() or "(no text, only the files listed below)"
    return f"{x.author} on the ticket: {said}"


def unaddressed_section(said: list[Signal]) -> tuple[str, list[str]]:
    """`said`, ticket comments the relevance classifier was sure are not for the agent, oldest first, as a section of
    a follow-up, and whose words are in it. Each is cut to NOTE_CHARS, and as many of the latest as fit in
    UNADDRESSED_CHARS are kept: a comment that points to them most likely points to the ones just above it. Empty
    for none."""
    shown: list[tuple[str, str]] = []
    used = 0
    for s in reversed(said):
        body = s.body.strip()
        if len(body) > NOTE_CHARS:
            body = body[:NOTE_CHARS].rstrip() + " …"
        line = "- " + body.replace("\n", "\n  ")
        if used + len(line) > UNADDRESSED_CHARS:
            break
        shown.insert(0, (s.author, line))
        used += len(line) + 1
    if not shown:
        return "", []
    lines = ["", f"## {UNADDRESSED_TITLE}", "",
             "People wrote these on the ticket since its comments last came to you. They wrote them to each other, "
             "not to you, so on their own they ask nothing of you. What you are asked here may point to them (for "
             "example \"do what was suggested above\"): then they are part of what you are asked, as if each had "
             "been written to you.", ""]
    left_out = len(said) - len(shown)
    if left_out:
        lines.append(f"- … {left_out} earlier {'comment' if left_out == 1 else 'comments'} left out for length …")
    lines += [line for _, line in shown]
    return "\n".join(lines) + "\n", list(dict.fromkeys(author for author, _ in shown))


def _pipeline_signal(mr, ci_id) -> str:
    return f"pipeline-{key_part(mr.project_id)}-{key_part(ci_id)}"


def _conflict_signal(mr, sha: str) -> str:
    return f"conflict-{key_part(mr.project_id)}-{key_part(sha)}"


def _written_since(task: Task, n: Note, since: datetime) -> bool:
    """Written after both the task's MRs were published and `since`. A note without a time it can be read by is not."""
    try:
        written = parse_time(n.created_at)
    except ValueError:
        return False
    return written > max(datetime.fromtimestamp((task.published_at_ms or 0) / 1000, UTC), since)


def _thread_labels(signals: list[Signal]) -> dict[tuple[str, str], str]:
    """`T1`, `T2`, … for the MR threads of a round, the same each time the round's signals are read."""
    keys = sorted({(s.repo, s.discussion_id) for s in signals if s.kind == "review" and s.repo and s.discussion_id})
    return {k: f"T{i}" for i, k in enumerate(keys, 1)}


def _fit(lines: list[str], limit: int = THREAD_CHARS) -> list[str]:
    """The first line and as many of the latest as fit, so the question and the newest notes stay."""
    if sum(len(x) + 1 for x in lines) <= limit:
        return lines
    tail: list[str] = []
    room = limit - len(lines[0]) - 60
    for line in reversed(lines[1:]):
        if len(line) + 1 > room:
            break
        tail.insert(0, line)
        room -= len(line) + 1
    left_out = len(lines) - 1 - len(tail)
    return [lines[0], f"- … {left_out} earlier {'note' if left_out == 1 else 'notes'} left out …", *tail]


def _with_section(text: str, section: str) -> str:
    """`section` before the round's "What to do", so the instructions stay last."""
    head, sep, tail = text.partition("\n## What to do\n")
    return f"{head.rstrip()}\n{section}{sep}{tail}" if sep else f"{text.rstrip()}\n{section}"


class ReviewLoop:
    def __init__(self, delivery):
        self.d = delivery
        self.cfg = delivery.cfg
        self.store: ReviewStore = delivery.store
        self.host: CodeHost = delivery.host
        self.events = delivery.events
        self._waiting: dict[str, str] = {}  # reply key -> why it waits, said once per reason (reply_waits)

    # -- watching -------------------------------------------------------------------------------

    def poll(self, only: set[str] | None = None) -> None:
        for task in self.store.tasks("code_review"):
            if only is not None and task.task_id not in only:
                continue
            try:
                if task.people_work:  # people wrote its code: only the code review follows it
                    if self.d.reviewer:
                        self.d.reviewer.watch(task)
                    continue
                if self._watch(task):
                    self._maybe_send(self.store.task(task.task_id))
            except (ServiceError, EngineError, GitError) as e:
                self.events.emit("review_poll_failed", task_id=task.task_id, reason=str(e))
        if self.d.reviewer and only is None:
            # MRs a review judged, of tickets the runner let go of: a merge after them is still checked.
            self.d.reviewer.watch_merges()
        if only is None:
            self.watch_failed()

    def watch_failed(self) -> None:
        """A failed task whose MRs people merged anyway is done, as if they had been merged from Code Review: its
        branches, notes and containers are then over for cleanup at once, not kept for a `/continue` nobody needs.
        Only within `continue_window` (later the task is over for cleanup anyway), never while a `/review` of the
        ticket is under way (its own result follows the MRs), and only once no MR is left open."""
        window = self.cfg.limits.continue_window
        for task in self.store.tasks("failed"):
            if task.people_work or task.research or not task.failed_at_ms:
                continue
            if self.d.now() - datetime.fromtimestamp(task.failed_at_ms / 1000, UTC) > window:
                continue
            mrs = self.store.task_mrs(task.task_id)
            if not mrs or self.store.reviews(*REVIEW_UNDER_WAY, task_id=task.task_id):
                continue
            try:
                states: dict[str, str] = {}
                for mr in mrs:
                    states[mr.repo] = mr.state
                    if mr.state != "opened":
                        continue
                    st = self.host.mr_status(mr.project_id, mr.iid)
                    if st.state == "opened":
                        break  # one still open is enough to wait: the rest are read on a later poll
                    states[mr.repo] = st.state
                    self.store.update_mr(task.task_id, mr.repo, state=st.state)
                    self.events.emit("mr_state", task_id=task.task_id, repo=mr.repo, mr_iid=mr.iid, state=st.state)
                    if st.state == "merged" and self.d.reviewer:
                        self.d.reviewer.merged_check(task, mr.project_id, mr.iid, st)
                else:
                    merged = [m for m in mrs if states[m.repo] == "merged"]
                    if merged:  # every MR closed and none merged: still a failure, `/continue` picks it up
                        self._finished(task, merged, [m for m in mrs if states[m.repo] == "closed"])
            except ServiceError as e:
                self.events.emit("review_poll_failed", task_id=task.task_id, reason=str(e))

    def _watch(self, task: Task) -> bool:
        """Read every MR of the task. False once the task is over (merged, closed, moved on)."""
        mrs = self.store.task_mrs(task.task_id)
        if not mrs:
            return False
        now = self.d.now().isoformat()
        statuses: dict[str, MRStatus] = {}
        for mr in mrs:
            st = self.host.mr_status(mr.project_id, mr.iid)
            statuses[mr.repo] = st
            if st.state != mr.state:
                self.store.update_mr(task.task_id, mr.repo, state=st.state)
                self.events.emit("mr_state", task_id=task.task_id, repo=mr.repo, mr_iid=mr.iid, state=st.state)
                if st.state == "opened":  # reopened before the agent got to it: nothing to take out
                    self.store.withdraw_signal(_closed_id(mr))
            if st.state == "merged" and self.d.reviewer:
                self.d.reviewer.merged_check(task, mr.project_id, mr.iid, st)
            if st.state != "opened":
                continue
            if self.d.reviewer:
                self.d.reviewer.approval_outlived(task, mr.project_id, mr.iid, st)
            self._notes(task, mr, now)
            self._pipeline(task, mr, st, now)
            self._conflict(task, mr, st, now)

        states = {s.state for s in statuses.values()}
        if "opened" not in states:  # nothing left to review: people decided on every MR
            merged = [m for m in mrs if statuses[m.repo].state == "merged"]
            closed = [m for m in mrs if statuses[m.repo].state == "closed"]
            if merged:
                self._finished(task, merged, closed)
            else:  # people did not want the work: a stop, not a failure, and `/continue` still picks it up
                self.d.stop_closed(task, [(m.url, statuses[m.repo].closed_by) for m in closed])
            return False
        for mr in mrs:
            if statuses[mr.repo].state == "closed" and not self._closed(task, mr, statuses[mr.repo], now):
                return False
        if self._ticket_moved_on(task):
            return False
        self._ticket_comments(task, now)
        return True

    def _notes(self, task: Task, mr, now: str) -> None:
        """The requests to the agent among the MR's notes: one that mentions the bot, and one the relevance
        classifier takes for the agent's (_for_agent). Each is a signal once, with the bot's 👀 on it."""
        reviewer = self.d.reviewer
        notes = self.host.notes(mr.project_id, mr.iid, mr.url)
        for n in notes:
            if n.system or n.author == self.cfg.code_host.bot_user:
                continue  # the host's own notes and the bot's are never a request
            if self._approvers(n):
                continue  # the code review's own note, signed by the approver; the person behind it may still ask
            if reviewer and reviewer.is_mr_command(n.body):
                continue  # the code review command: started from the ticket, and never a change request
            if not self.host.mentions_bot(n.body) and not self._for_agent(task, mr, n, notes, now):
                continue  # people talking to each other
            sig_id, text = _note_signal(mr, n.id), self._note_text(mr, n)
            with self.store.transaction():  # the request and its reaction are recorded together or not at all
                # A note the classifier was sure is not for the agent, edited since to mention the bot, is one now.
                if not self.store.add_signal(sig_id, task.task_id, "review", n.author, text, now,
                                             repo=mr.repo, discussion_id=n.discussion_id) \
                        and not self.store.reopen_signal(sig_id, UNADDRESSED, text, now):
                    continue
                react = self.d.mr_taken(task, mr, n.id)
            self.events.emit("review_signal", task_id=task.task_id, kind="review", author=n.author,
                             repo=mr.repo, url=n.url)
            if react:  # now, so the person sees it was taken while the follow-up still waits for quiet
                try:
                    self.d.react_mr(task.task_id, *react)
                except ServiceError as e:
                    self.events.emit("notify_pending", task_id=task.task_id, action=react[0], reason=str(e))

    def _approvers(self, n: Note) -> bool:
        """The code review's own note, signed by the approver rather than by the bot."""
        return n.author == getattr(self.host, "approver", "") and "<!-- arceus:" in n.body

    @staticmethod
    def _note_text(mr, n: Note) -> str:
        where = f" ({n.path}:{n.line})" if n.path else ""
        return f"{n.author} in {mr.repo}{where}: {n.body.strip()}\n{n.url}"

    def _for_agent(self, task: Task, mr, n: Note, notes: list[Note], now: str) -> bool:
        """A note without the bot's mention, as the relevance classifier reads it: for the agent unless the classifier
        is sure it is not. Asked about once, and only when it was written after the MR was published and the
        classifier switched on, in a thread still open: switching it on wakes nothing on old discussion. A sure "not
        for it" is recorded, marked UNADDRESSED, so it is never asked about again and never goes in a round as a
        request; its thread, and open_threads, still show it. With the classifier off or without an answer from it,
        the note is left as before it, and asked about on a later poll."""
        addressing = self.d.addressing
        if not addressing.asks():
            return False
        thread = [x for x in notes if x.discussion_id == n.discussion_id and not x.system]
        if not _written_since(task, n, addressing.since) or all(x.resolved for x in thread):
            return False
        sig_id = _note_signal(mr, n.id)
        if self.store.signal(sig_id):
            return False  # decided on an earlier poll
        return addressing.read(self._item(task, mr, n, thread), {"repo": mr.repo, "url": n.url}, sig_id, "review",
                               self._note_text(mr, n), now, repo=mr.repo, discussion_id=n.discussion_id) == FOR

    def _item(self, task: Task, mr, n: Note, thread: list[Note]) -> Item:
        """The note for the classifier, with the notes of its thread before it, the runner's own marked."""
        bot = self.cfg.code_host.bot_user
        before = thread[:next(i for i, x in enumerate(thread) if x.id == n.id)]
        earlier = tuple(Message(x.author, _OUR_MARKER.sub("", x.body).strip(),
                                own=x.author == bot or self._approvers(x)) for x in before)
        on = n if n.path else thread[0]  # a reply in a thread on the diff is on the line its first note is
        return Item("mr_note", task.task_id, task.summary, n.author, n.body.strip(), earlier=earlier,
                    agent_said=next((m.text for m in reversed(earlier) if m.own), ""),
                    where=f"{mr.repo} {on.path}:{on.line}" if on.path else "")

    def _pipeline(self, task: Task, mr, st: MRStatus, now: str) -> None:
        if st.ci_sha != mr.published_sha or st.ci_id is None:
            return  # no CI run yet, or one for an older commit
        if st.ci_status == "success" and task.ci_attempts:
            self.d.store.update_task(task.task_id, ci_attempts=0)
        if st.ci_status != "failed" or str(st.ci_id) == str(mr.handled_pipeline):
            return
        jobs = self.host.failed_jobs(mr.project_id, st.ci_id)
        parts = [f"Pipeline {st.ci_url or st.ci_id} in {mr.repo} failed on commit {mr.published_sha[:12]}."]
        for job in jobs[:TRACE_JOBS]:
            try:
                tail = self.d.git._scrub(self.host.job_log_tail(mr.project_id, job.id, TRACE_CHARS))
            except ServiceError as e:
                tail = f"(could not read the log: {e})"
            parts.append(f"Job {job.name} (stage {job.stage}): {job.url}\n```\n{tail.strip()}\n```")
        if len(jobs) > TRACE_JOBS:
            parts.append(f"{len(jobs) - TRACE_JOBS} more failed jobs: " + ", ".join(j.name for j in jobs[TRACE_JOBS:]))
        with self.store.transaction():
            self.store.add_signal(_pipeline_signal(mr, st.ci_id), task.task_id, "ci", f"{self.host.name}-ci",
                                  "\n\n".join(parts), now, repo=mr.repo)
            self.store.update_mr(task.task_id, mr.repo, handled_pipeline=st.ci_id)
        self.events.emit("review_signal", task_id=task.task_id, kind="ci", repo=mr.repo, pipeline=st.ci_id)

    def _closed(self, task: Task, mr, st: MRStatus, now: str) -> bool:
        """A person closed one MR while others are open: the agent takes that repository's changes out.

        The next publish then leaves the MR closed and drops it from the task. False (the task failed)
        when the agent already had its round for this and the MR still carries its changes.
        """
        sig = self.store.signal(_closed_id(mr))
        if sig and sig.batch_id:
            batch = self.store.batch(sig.batch_id)
            if batch and batch.sent_at and batch.sent_at != "stale":
                self.d.fail(task, f"{mr.url} was closed without merge, and the agent kept its changes in {mr.repo}",
                            "Reopen the MR, or have the agent take those changes out with /continue.")
                return False
            return True  # sent on a later tick
        who = st.closed_by or "a person"
        target = self._target(mr)
        text = (f"{who} closed the MR in {mr.repo} without merging it: {mr.url}. Its changes are not wanted in this "
                f"task. Take them out: git revert your commits for this ticket in {mr.repo} on {task.branch} (no reset, "
                f"no force push), so that the branch has no difference from origin/{target}. The runner then leaves "
                f"that MR closed and drops it from the task. Keep the rest of the work correct without those "
                f"changes; if the ticket or the MRs say where they belong instead, move them there.")
        if self.store.add_signal(_closed_id(mr), task.task_id, "closed", self.host.name, text, now, repo=mr.repo):
            self.events.emit("review_signal", task_id=task.task_id, kind="closed", repo=mr.repo, by=who)
        return True

    def _conflict(self, task: Task, mr, st: MRStatus, now: str) -> None:
        # Hosts work mergeability out asynchronously: only a confirmed conflict counts, never "not known yet".
        if st.conflict is False and mr.handled_conflict:
            # It merges cleanly now. The target may still move on and conflict with the same commit again:
            # that is a new conflict, so the next one is sent too.
            self.store.update_mr(task.task_id, mr.repo, handled_conflict=None)
            return
        if st.conflict is not True or mr.handled_conflict == st.sha:
            return
        default = self._target(mr)
        text = conflict_text(mr.repo, st.target or default, default)
        sig_id = _conflict_signal(mr, st.sha)
        if self.store.signal(sig_id):  # this commit conflicted before, then merged cleanly until the target moved
            sig_id += f"-{key_part(now)}"
        with self.store.transaction():
            self.store.add_signal(sig_id, task.task_id, "conflict", self.host.name, text, now, repo=mr.repo)
            self.store.update_mr(task.task_id, mr.repo, handled_conflict=st.sha)
        self.events.emit("review_signal", task_id=task.task_id, kind="conflict", repo=mr.repo)

    def _stale(self, task: Task, signals: list[Signal]) -> bool:
        """Every signal is a CI run or a conflict that is over: the pipeline passed or was replaced, or the host
        now says the MR merges cleanly (a `/continue` or another round rebased the branch meanwhile). A
        conflict the host cannot judge yet still counts."""
        if not signals or any(s.kind not in ("ci", "conflict") for s in signals):
            return False
        mrs = {m.repo: m for m in self.store.task_mrs(task.task_id)}
        for s in signals:
            if s.kind == "ci":
                if self._ci_still_failing(task, [s]):
                    return False
                continue
            mr = mrs.get(s.repo)
            if mr and self.host.mr_status(mr.project_id, mr.iid).conflict is not False:
                return False
        return True

    def _ci_still_failing(self, task: Task, signals: list[Signal]) -> bool:
        """A CI signal is worth sending only while that very pipeline is still the MR's, and red."""
        mrs = {m.repo: m for m in self.store.task_mrs(task.task_id)}
        for s in signals:
            if s.kind != "ci":
                continue
            mr = mrs.get(s.repo)
            if not mr:
                return False
            st = self.host.mr_status(mr.project_id, mr.iid)
            if st.ci_id is None or s.id != _pipeline_signal(mr, st.ci_id) or st.ci_status != "failed" \
                    or st.ci_sha != mr.published_sha:
                return False
        return True

    def _target(self, mr) -> str:
        for r in self.d.workspace.group():
            if r.relative_path == mr.repo:
                return r.default_branch or "main"
        return "main"

    def _ticket_comments(self, task: Task, now: str) -> None:
        """The requests to the agent among the ticket's comments by people on the allowlist since the MRs were
        published: each a signal once. With the relevance classifier on (_ticket_for_agent), one it is sure is not
        for the agent is recorded instead, and one that goes gets the bot's 👀, journaled with the signal. With it
        off every comment goes, and none gets a reaction: taking each, the runner would say nothing by it."""
        c = self.cfg.tracker
        since = task.published_at_ms or 0
        reviewer = self.d.reviewer
        everything = self.d.tracker.comments(task.issue_db_id)
        comments = [x for x in everything
                    if x.created > since and x.author != c.bot_user and x.author in c.allowed_users]
        # A comment with a file and no text (a screenshot) asks something too: its files go with the round.
        with_files = self.d.commented_files(task) if any(not x.text.strip() for x in comments) else set()
        reacted = False
        for x in comments:
            if x.text.strip() or str(x.id) in with_files:
                if reviewer and reviewer.claims(task.task_id, x):
                    continue  # a request to the reviewer (code_review.py), not to the agent that wrote the code
                if is_decision(x.text):
                    continue  # a security reviewer's decision on a held text: the runner's, not a review comment
                if is_stop(x.text):
                    continue  # `/stop`, even one that stops nothing: the runner's (stops.py), never a request or context
                mention = self.d.addressing.mentions_tracker_bot(x.text)
                eyes = self._ticket_for_agent(task, x, everything, mention, now)
                if eyes is None:
                    continue  # people talking to each other
                sig_id, text = ticket_signal(x.id), ticket_text(x)
                with self.store.transaction():  # the request and its reaction are recorded together or not at all
                    # A comment the classifier was sure is not for the agent, edited since to mention the bot, is one.
                    if not self.store.add_signal(sig_id, task.task_id, "ticket", x.author, text, now) \
                            and not (mention and self.store.reopen_signal(sig_id, UNADDRESSED, text, now)):
                        continue
                    if eyes:
                        self.d.taken(task, x.id)
                self.events.emit("review_signal", task_id=task.task_id, kind="ticket", author=x.author)
                reacted = reacted or eyes
        if reacted:
            self.d.retry_pending()  # the 👀 now, while the round still waits for quiet, or on a later tick

    def _ticket_for_agent(self, task: Task, x: Comment, comments: list[Comment], mention: bool,
                          now: str) -> bool | None:
        """A person's comment on the ticket, as the relevance classifier reads it: None when the classifier is sure
        it is not for the agent, else whether it goes with the bot's 👀. With the classifier off it goes without the
        reaction, as it always did. With it on it goes with the reaction when it mentions the bot or has only files
        (neither is asked about), and when the classifier does not say it is not for the agent. A sure "not for it"
        is recorded, marked UNADDRESSED, so it is never asked about again and never goes in a round as a request: it
        comes along, as context, with the next comment that goes to the agent (unaddressed). A comment is asked about
        once, and only when written after the classifier was switched on; one written before, or one the classifier
        gave no answer on (it is not asked again in this tick then), goes as with it off."""
        addressing = self.d.addressing
        if not addressing.on():
            return False
        if mention or not x.text.strip():
            return True
        sig_id = ticket_signal(x.id)
        if not addressing.asks() or self.store.signal(sig_id) or x.created <= addressing.since_ms:
            return False
        said = addressing.read(ticket_item("ticket_comment", task, x, comments, self.cfg.tracker.bot_user),
                               {"url": self.d.tracker.issue_url(task.task_id), "comment": x.id}, sig_id, "ticket",
                               ticket_text(x), now)
        return None if said == NOT else said == FOR

    def _ticket_moved_on(self, task: Task) -> bool:
        """Someone moved the ticket past Code Review by hand: the automated review stops there."""
        c = self.cfg.tracker
        state = self.d.tracker.issue(task.task_id).state
        if state in (c.states.code_review, c.states.in_progress):
            return False
        self.store.update_task(task.task_id, state="stopped", reason=f"the ticket was moved to \"{state}\" by hand")
        self.events.emit("task_stopped", task_id=task.task_id, reason="ticket moved on", state=state)
        return True

    def _finished(self, task: Task, mrs, closed=()) -> None:
        c = self.cfg.tracker
        # Only from where the runner put it: a ticket a person already moved on (even between two polls, together
        # with the merge) stays where they put it, untagged.
        ours = self.d.tracker.issue(task.task_id).state in (c.states.code_review, c.states.in_progress)
        # tracker.tags_on.merged, with or without a move: a board that keeps merged tickets in Code Review marks
        # them by a tag. Journaled before the move, so a later poll finds them after the runner's own move too
        # (the ticket is in states.merged then) and finishes them, as retry_pending() does.
        keys = [key for key, _ in self.d.tags_on_plan(task, "merged")]
        if ours and not closed:  # every MR merged: one closed without merge means the work is not all in
            with self.store.transaction():
                self.d.journal_tags_on(task, "merged")
        if c.states.merged and ours:
            # A passing failure raises and the next poll tries again, since the task is not done yet; a board
            # without that state does not keep the task open.
            try:
                self.d.tracker.set_state(task.issue_db_id, c.states.merged)
                self.events.emit("ticket_moved", task_id=task.task_id, state=c.states.merged, reason="merged")
            except (BadRequest, NotFound) as e:
                self.events.emit("ticket_move_failed", task_id=task.task_id, state=c.states.merged, error=str(e)[:300])
        self.d.apply_tags_on(task, keys)  # only what was journaled: nothing for a ticket a person moved on
        links = "\n".join(f"- {m.url}" for m in mrs)
        if closed:
            text = ("Every merge request of this task is merged or closed; the runner has stopped following it."
                    f"\n\nMerged:\n{links}\n\nClosed without merge:\n" + "\n".join(f"- {m.url}" for m in closed))
        else:
            text = f"All merge requests of this task are merged; the runner has stopped following it:\n{links}"
        self.d.comment_once(task, "merged", text)
        self.store.update_task(task.task_id, state="done", reason="merge requests merged")
        self.events.emit("task_merged", task_id=task.task_id, mrs=[m.url for m in mrs])

    # -- sending back ---------------------------------------------------------------------------

    def _maybe_send(self, task: Task) -> None:
        if self.store.open_batch(task.task_id) is None and not self.store.signals(task.task_id, unbatched=True):
            return  # nothing to send, so nothing waits for the workspace either
        if self.d.workspace.waits(task):
            return  # the workspace is shared: nothing is switched while another task works in it
        batch = self.store.open_batch(task.task_id)
        if batch is not None and self._stale(task, self.store.signals(task.task_id, batch.id)):
            self.store.batch_sent(batch.id, "stale")  # the pipeline passed or the conflict went while we waited
            self.events.emit("review_batch_dropped", task_id=task.task_id, batch=batch.id,
                             reason="CI no longer red" if batch.ci_only else "nothing left to repair")
            batch = None
        if batch is None:
            pending = self.store.signals(task.task_id, unbatched=True)
            if not pending:
                return
            newest = max(_ts(s.seen_at) for s in pending)
            if self.d.now() - newest < self.cfg.schedule.review_debounce:
                return  # people may still be writing: wait for quiet (review_debounce)
            stale = [s.id for s in pending if self._stale(task, [s])]
            if stale:
                self.store.drop_signals(stale, "stale")
                pending = [s for s in pending if s.id not in stale]
                if not pending:
                    return
            ci_only = {s.kind for s in pending} == {"ci"}
            has_ci = any(s.kind == "ci" for s in pending)
            lim = self.cfg.limits
            if has_ci and task.ci_attempts >= lim.max_ci_fix_attempts:
                self.events.emit("limit_reached", task_id=task.task_id, limit="ci_fix_attempts",
                                 used=task.ci_attempts, max=lim.max_ci_fix_attempts)
                self.d.fail(task, "CI was still failing after the allowed number of repair attempts; a person is needed",
                            self._compose(task, pending)[:1500])
                return
            if not ci_only and task.review_rounds >= lim.max_review_rounds:
                self.events.emit("limit_reached", task_id=task.task_id, limit="review_rounds",
                                 used=task.review_rounds, max=lim.max_review_rounds)
                self.d.fail(task, "the review rounds allowed for this task are used up; a person is needed",
                            self._compose(task, pending)[:1500])
                return
            if not ci_only and task.review_answers >= lim.max_review_answers:
                self.events.emit("limit_reached", task_id=task.task_id, limit="review_answers",
                                 used=task.review_answers, max=lim.max_review_answers)
                self.d.fail(task, "the review rounds that may be answered without a code change are used up; "
                                  "a person is needed",
                            self._compose(task, pending)[:1500])
                return
            ids = [s.id for s in pending]
            batch_id = "review-" + hashlib.sha1("\n".join(sorted(ids)).encode()).hexdigest()[:16]
            humans = [s.author for s in pending if s.kind in ("review", "ticket")]
            source = "ci" if ci_only else (self.d.tracker.engine_source if {s.kind for s in pending} == {"ticket"}
                                           else "mr")
            threads, writers = self._threads(task, pending)
            text = self._compose(task, pending, batch_id, threads)
            if any(s.kind == "ticket" for s in pending):
                addressed = {(s.repo, s.discussion_id) for s in pending if s.kind == "review" and s.discussion_id}
                for section, others in (self.unaddressed(task), self.open_threads(task, addressed)):
                    if section:
                        text = _with_section(text, section)
                        writers += others
            batch = self.store.make_batch(batch_id, task.task_id, source, humans[0] if humans else
                                          self.cfg.tracker.bot_user, text, ci_only, self.d.now().isoformat(), ids,
                                          authors=list(dict.fromkeys([*humans, *writers])))
            self.events.emit("review_batch", task_id=task.task_id, batch=batch.id, signals=len(ids), source=source)
        self._send(task, batch)

    def _send(self, task: Task, batch) -> None:
        if self.d.workspace.waits(task):
            return  # the batch stays open and goes on a later tick
        # The batch is stored, so a held round is screened once and waits as it is; others go on meanwhile.
        signals = self.store.signals(task.task_id, batch.id)
        authors = [*json.loads(batch.authors or "[]"), *(s.author for s in signals if s.kind in ("review", "ticket"))]
        # Files people attached to the round's ticket comments go with it (the start had the ones before).
        asked = [Comment(s.id.removeprefix("yt-"), "", s.author, 0) for s in signals if s.kind == "ticket" and s.id.startswith("yt-")]
        files = self.d.ticket_files(task, {x.id for x in asked}, asked) if asked else []
        if files:
            texts = [(f"the comment by {s.author}", s.id.removeprefix("yt-"), s.body) for s in signals if s.kind == "ticket"]
            text, files = materials.with_section(batch.text, files, self.d._files_folder(task), texts)
        else:
            text = batch.text
        clearance = self.d.gate.clear(task, "review", text,
                                      authors=[*authors, *(m.attachment.author for m in files)] or [batch.author],
                                      resume_state="code_review", ref=batch.id, files=materials.screen_files(files))
        if clearance is None or not self.d.workspace.followup_ready(task):
            return
        self.d.publish_files(task, files)
        reply = self.d.engine.send(task_id=task.task_id, message_id=batch.id, source=batch.source,
                                   author=batch.author, repo=Path(task.repo_path), text=text,
                                   clearance=clearance, extra_dirs=self.d.workspace.extra_dirs_file(task))
        if reply.accepted:
            c = self.cfg.tracker
            has_ci = any(s.kind == "ci" for s in self.store.signals(task.task_id, batch.id))
            state_key = f"{task.task_id}:state:{batch.id}"
            with self.store.transaction():
                self.store.batch_sent(batch.id, self.d.now().isoformat())
                # A review round is counted when it ends: in published code (count_round) or in an answer.
                self.store.update_task(task.task_id, state="dispatched", attempt_started=self.d.now().isoformat(),
                                       ci_attempts=task.ci_attempts + (1 if has_ci else 0))
                # The ticket shows In Progress again; journaled, so a tracker failure is retried.
                self.store.action_intent(state_key, task.task_id, "state", json.dumps(
                    {"state": c.states.in_progress, "while": ["dispatched"]}))
            try:
                self.d.tracker.set_state(task.issue_db_id, c.states.in_progress)
                self.store.action_done(state_key)
            except ServiceError as e:
                self.events.emit("notify_pending", task_id=task.task_id, action=state_key, reason=str(e))
            self.events.emit("review_sent", task_id=task.task_id, batch=batch.id, tier=reply.tier,
                             attempt=reply.data.get("attempt"))
        elif reply.rc == 6:
            self.events.emit("review_busy", task_id=task.task_id, batch=batch.id)  # kept, sent next tick
        else:
            self.d.fail(task, f"the execution engine did not accept the review follow-up ({reply.why()})")

    def _threads(self, task: Task, signals: list[Signal]) -> tuple[list[str], list[str]]:
        """Each MR thread addressed to the agent in this round, whole: the earlier notes are its context.
        Also who wrote them: none of those people may release the round from a security hold."""
        labels = _thread_labels(signals)
        if not labels:
            return [], []
        mrs = {m.repo: m for m in self.store.task_mrs(task.task_id)}
        new = {s.id for s in signals if s.kind == "review"}
        notes: dict[tuple[str, str], list[Note]] = {}
        for repo in sorted({repo for repo, _ in labels}):
            mr = mrs.get(repo)
            if mr:
                for n in self.host.notes(mr.project_id, mr.iid, mr.url):
                    if not n.system:
                        notes.setdefault((repo, n.discussion_id), []).append(n)
        out, writers = [], []
        for key, label in labels.items():
            thread = notes.get(key)
            if thread:
                writers += [n.author for n in thread if n.author != self.cfg.code_host.bot_user]
                fresh = {str(n.id) for n in thread if _note_signal(mrs[key[0]], n.id) in new}
                out.append(self._render_thread(label, key[0], thread, fresh))
            else:  # the thread is gone from the code host since: what was asked is still in the signals
                asked = [s.body for s in signals if (s.repo, s.discussion_id) == key]
                out.append(f"### {label} · {key[0]}\n" + "\n".join(f"- NEW: {b}" for b in asked))
        return out, writers

    def _render_thread(self, label: str, repo: str, thread: list[Note], new: set[str],
                       limit: int = THREAD_CHARS, had: set[str] = frozenset()) -> str:
        """`new`: the ids of the notes that ask something of the agent in this round. `had`: the ids of the notes
        already asked of it on their own, shown as context (open_threads)."""
        bot = self.cfg.code_host.bot_user
        first = thread[0]
        where = f" · {first.path}:{first.line}" if first.path else ""
        version = f" (on commit {first.commit[:12]})" if first.commit else ""
        lines = []
        for n in thread:
            who = "you (the runner posted this for you)" if n.author == bot else n.author
            body = _OUR_MARKER.sub("", n.body).strip()
            most = min(NOTE_CHARS, max(500, limit - 300))
            if len(body) > most:
                body = body[:most].rstrip() + " …"
            mark = "NEW, to you: " if str(n.id) in new else "ALREADY ASKED OF YOU: " if str(n.id) in had else ""
            lines.append(f"- {mark}{who}: " + body.replace("\n", "\n  "))
        return "\n".join([f"### {label} · {repo}{where}{version}", first.url, *_fit(lines, limit)])

    def unaddressed(self, task: Task, skip: set[str] = frozenset()) -> tuple[str, list[str]]:
        """The comments on the ticket the relevance classifier was sure are not for the agent, written since the
        ticket's comments last went to it, as a section of a follow-up (unaddressed_section), and whose words are in
        it. `skip`: the signal ids of comments the follow-up carries as what it asks.

        They wake nothing on their own: people talk to each other there. But a comment that goes to the agent may
        point to them ("do what was suggested above"), and people often work an answer to the agent's question out
        between themselves before they turn to it. So, as open_threads brings the MR threads, every comment on the
        ticket that goes to the agent, in a round or as the answer, brings these, each once: what a round or an
        answer brought, the next one does not. With the classifier off there are none, unless it was on before.
        The texts are the classifier's records (Addressing.read), so nothing is read from the tracker here.
        """
        comments = self.store.signals_of_kind(task.task_id, "ticket")
        since = self._ticket_heard(comments)
        said = [s for s in comments
                if s.batch_id == UNADDRESSED and s.id not in skip and (since is None or _ts(s.seen_at) > since)]
        return unaddressed_section(said)

    def _ticket_heard(self, comments: list[Signal]) -> datetime | None:
        """When the task's ticket `comments` last went to the agent, by the runner's clock, which the ones the
        classifier ruled out were recorded by: the making of its latest round with a ticket comment in it (what was
        ruled out until then is in the round's stored text), or the latest answer to its question the engine took
        (what was ruled out before it went with it). A round dropped before it was sent brought nothing. None before
        either: every comment ruled out is new to the agent then."""
        times = [_ts(s.seen_at) for s in comments if s.batch_id == "answer"]  # Questions.check_answers
        rounds = {s.batch_id for s in comments if s.batch_id}  # the other marks name no batch
        for b in filter(None, map(self.store.batch, sorted(rounds))):
            if b.sent_at != "stale":
                times.append(_ts(b.created_at))
        return max(times, default=None)

    def _sent_notes(self, task: Task) -> set[str]:
        """The signal ids of the task's MR notes the engine took as requests: each in a round it accepted. One still
        waiting, in a round not sent, or dropped (stale, ruled out by the classifier) is not among them."""
        signals = self.store.signals_of_kind(task.task_id, "review")
        sent = {b for b in {s.batch_id for s in signals if s.batch_id}
                if (batch := self.store.batch(b)) and batch.sent_at and batch.sent_at != "stale"}
        return {s.id for s in signals if s.batch_id in sent}

    def open_threads(self, task: Task, skip: set[tuple[str, str]] = frozenset()) -> tuple[str, list[str]]:
        """The threads people left open on the task's MRs with a note the agent does not have, as a section of a
        follow-up, and whose words are in it. The agent has a note once it went to it as a request, in a round the
        engine accepted (_sent_notes): one that mentions the bot, or one the relevance classifier let through. A note
        not read on the MR yet (the task waited for an answer meanwhile, and its MRs were not read), or read and still
        waiting for its round (held back by the review budget, say), is not had. A thread whose every note by people is had is left
        out; one with a note the agent does not have (none addressed to it, a reply people wrote to each other after
        one that was, a note the classifier was sure is not for the agent or has not answered on yet) comes along
        whole, so the reply is read with what it answers, the notes it has marked as already asked of it: context,
        not a second request.

        They wake nothing on their own: people talk to each other there. But a comment on the ticket that sends the
        agent to them ("discussions have been added to the MR") can only be followed when they come along,
        since the agent cannot read the code host itself. So every comment on the ticket that goes to the agent, as
        review, as an answer or as a `/continue`, brings them. `skip`: (repo, discussion) already in the round.

        The MRs' state is read afresh: outside Code Review nothing else keeps it current. A code host that does not
        answer raises ServiceError, so the comment waits for a later tick rather than going without what it is
        about; an MR the host no longer has is left out.
        """
        bot = self.cfg.code_host.bot_user
        taken = self._sent_notes(task)
        blocks: list[tuple[str, list[Note], set[str]]] = []
        urls = []
        for mr in self.store.task_mrs(task.task_id):
            try:
                if self.host.mr_status(mr.project_id, mr.iid).state != "opened":
                    continue
                notes = self.host.notes(mr.project_id, mr.iid, mr.url)
            except NotFound:
                continue
            urls.append(mr.url)
            threads: dict[str, list[Note]] = {}
            for n in notes:
                if not n.system:
                    threads.setdefault(n.discussion_id, []).append(n)
            for did, thread in threads.items():
                if (mr.repo, did) in skip or all(n.resolved for n in thread):
                    continue
                people = [n for n in thread if n.author != bot and not self._approvers(n)]
                had = {str(n.id) for n in people if _note_signal(mr, n.id) in taken}
                if len(had) < len(people):
                    blocks.append((mr.repo, thread, had))
        if not blocks:
            return "", []
        lines = ["", f"## {OPEN_THREADS_TITLE}", "",
                 "People left these threads open on the merge requests of this task, with notes that were not "
                 "addressed to you, so on their own they ask nothing of you. A comment on the ticket may send you to them (for "
                 "example \"see the discussions on the MR\"): then they are what you are asked to do, as if each "
                 "had been written to you. A note marked ALREADY ASKED OF YOU came to you as a request of its own in an "
                 "earlier round: here it is context for what people wrote after it, not a second request. You cannot read "
                 "the merge requests yourself; this is their text now. "
                 "Say in your result, for each thread you acted on, its file and line and what you did, or why you "
                 "left it as it is.", ""]
        room = max(MIN_OPEN_THREAD_CHARS, min(THREAD_CHARS, OPEN_THREADS_CHARS // len(blocks)))
        used, writers = 0, []
        for i, (repo, thread, had) in enumerate(blocks, 1):
            block = self._render_thread(f"D{i}", repo, thread, set(), limit=room, had=had)
            if used + len(block) > OPEN_THREADS_CHARS:
                lines.append(f"- … {len(blocks) - i + 1} more open threads left out for length, on "
                             + ", ".join(urls) + ". Ask on the ticket for the ones you need.")
                break
            lines += [block, ""]
            used += len(block)
            writers += [n.author for n in thread if n.author != bot]
        return "\n".join(lines).rstrip() + "\n", list(dict.fromkeys(writers))

    def _compose(self, task: Task, signals: list[Signal], batch_id: str | None = None,
                 threads: list[str] | None = None) -> str:
        lines = [f"Review of the MRs of task {task.task_id}."]
        if threads:
            lines += ["", "## Threads on the MRs addressed to you", "",
                      "Each thread is shown whole: earlier notes are its context; the notes marked NEW are "
                      "what is asked of you now.", ""]
            lines += "\n\n".join(threads).split("\n")
        for kind, title in KIND_TITLES.items():
            if kind == "review" and threads:
                continue
            mine = [s for s in signals if s.kind == kind]
            if mine:
                lines += ["", f"## {title}", *(f"- {s.body}" for s in mine)]
        lines += ["", "## What to do", ""]
        if threads and batch_id:
            home = self.cfg.paths.workspace.resolve()
            lines += [
                "- Read each thread whole and decide what it asks. A request to change the code: change it. "
                "A question about the implementation, or about why you chose one approach over another: "
                "answer it, and do not change code for it. Do not change code only to have something to commit.",
                f"- What you decided while working on this ticket, and why, is in your notes, "
                f"{replies.decisions_file(home, task.task_id)}, if you kept them. When the reason for a choice "
                "is not written down there, say that you are reconstructing it from the code; never present "
                "a guess as the reason you had.",
                f"- Answer every thread in {replies.replies_file(home, task.task_id, batch_id)}, as JSON: "
                '{"replies": [{"thread": "T1", "changed": true, "text": "…"}]}. `changed` is true when your '
                "answer to that thread is a code change. `text` is your reply in that thread, to the person "
                "who asked, in English: what you changed, or the answer to their question. The runner posts "
                f"each answer in its thread; you cannot post in {self.host.label} yourself.",
            ]
        lines += [_ROUND_RULE]
        return "\n".join(lines)

    # -- after the round ------------------------------------------------------------------------

    def count_round(self, task: Task) -> Task:
        """The round just published changed code: it counts against max_review_rounds, once."""
        batch = self.store.last_sent_batch(task.task_id)
        if batch is None or batch.ci_only:
            return task
        return self._count(task, batch.id, "code")

    def _count(self, task: Task, batch_id: str, how: str) -> Task:
        key = f"{task.task_id}:round:{batch_id}"
        if self.store.action(key):
            return task
        with self.store.transaction():
            self.store.action_intent(key, task.task_id, "round")
            self.store.action_done(key, how)
            if how == "code":
                return self.store.update_task(task.task_id, review_rounds=task.review_rounds + 1)
            return self.store.update_task(task.task_id, review_answers=task.review_answers + 1)

    def _answers(self, task: Task, batch) -> dict[tuple[str, str], replies.Reply]:
        """The agent's answer for each thread of the round, keyed by (repo, discussion)."""
        signals = self.store.signals(task.task_id, batch.id)
        labels = _thread_labels(signals)
        path = replies.replies_file(self.cfg.paths.workspace.resolve(), task.task_id, batch.id)
        found, problems = replies.load(path, set(labels.values()))
        for line in problems:
            self.events.emit("reply_skipped", task_id=task.task_id, batch=batch.id, detail=line)
        return {key: found[label] for key, label in labels.items() if label in found}

    def _answer_threads(self, task: Task, batch, body, tail: str = "") -> None:
        """One reply in each thread of the round: `body(answer or None, repo)` says what it is, with `tail` below it."""
        mrs = {m.repo: m for m in self.store.task_mrs(task.task_id)}
        answers = self._answers(task, batch)
        delivered: dict[tuple[str, str], bool] = {}  # thread -> its one reply is there
        for s in self.store.signals(task.task_id, batch.id):
            if not s.discussion_id or s.repo not in mrs:
                continue
            key = (s.repo, s.discussion_id)
            if key in delivered:
                if delivered[key]:
                    self.store.mark_replied(s.id)  # two notes in one thread get one reply
                continue  # a reply still pending answers them all once it goes out (retry_reply)
            if s.replied:
                delivered[key] = True
                continue
            # A reply is cut to REPLY_CHARS; `tail` (the objections a person settles) is kept whole after the cut.
            text = replies.unattributed(body(answers.get(key), s.repo))[:REPLY_CHARS - len(tail)] + tail
            delivered[key] = self._reply_once(task, s, mrs[s.repo], text)

    def after_publish(self, task: Task, published: dict[str, str]) -> None:
        """Answer in each thread of the last round: the agent's answer, and the commit if it changed code."""
        batch = self.store.last_sent_batch(task.task_id)
        if not batch:
            return
        mrs = {m.repo: m for m in self.store.task_mrs(task.task_id)}

        def body(answer: replies.Reply | None, repo: str) -> str:
            sha = (published.get(repo) or mrs[repo].published_sha)[:12]
            if answer is None:
                return f"Fixed in {sha}."
            if answer.changed:
                return f"{answer.text}\n\nChanged in {sha}."
            return answer.text

        self._answer_threads(task, batch, body)

    def answered_without_changes(self, task: Task, summary: str, outside: str = "") -> None:
        """The agent decided nothing had to change: its answers go to the threads, the task stays in Code Review.
        `outside`: the objections only a person can settle that its answer was accepted with (Delivery.outside_said),
        put once below whatever each thread and the ticket get."""
        batch = self.store.last_sent_batch(task.task_id)
        head = "The agent looked into this and did not change the code:"
        why = replies.unattributed(summary).strip() or "no explanation given"
        if batch:
            # A thread gets the explanation whole too: a merge request note holds far more than any summary.
            self._answer_threads(task, batch, lambda answer, repo: answer.text if answer else f"{head} {why}",
                                 tail=f"\n\n{outside}" if outside else "")
            if not batch.ci_only:
                task = self._count(task, batch.id, "answer")
        visuals = self.d.publisher.refresh_media(task)
        self.d.post_whole(task, f"nochange:{batch.id if batch else 'none'}", head, why, foot=outside, visuals=visuals)
        self.d.tracker.set_state(task.issue_db_id, self.cfg.tracker.states.code_review)
        self.store.update_task(task.task_id, state="code_review", reason=None)
        self.events.emit("review_answered", task_id=task.task_id, changed=False)

    def _reply_once(self, task: Task, s: Signal, mr, body: str) -> bool:
        key = f"{task.task_id}:reply:{s.id}"
        act = self.store.action(key)
        if not act or act[0] != "done":
            # The merge request is pinned in the journal: a later round may drop it from the task or open another.
            payload = {"signal": s.id, "repo": s.repo, "discussion": s.discussion_id, "body": body,
                       "project_id": mr.project_id, "iid": mr.iid, "mr_url": mr.url}
            if not act:
                self.store.action_intent(key, task.task_id, "reply", json.dumps(payload))
            if not self.retry_reply(task, key, json.loads(act[1]) if act and act[1] else payload):
                return False  # not delivered now: the reply stays journaled, retry_pending tries it again
            return True  # retry_reply marked the thread's notes with the journal entry
        self.store.mark_replied(s.id)
        return True

    def retry_reply(self, task: Task, key: str, payload: dict) -> bool:
        """Post a thread reply unless it is already there: the marker survives a crash after the post.

        True once the reply is posted or found there. False while it cannot be delivered: its thread is not to be
        found, in the listing or by its id, or the host answers 404 to reading the merge request or to the post. The
        reply then stays journaled for retry_pending while the task and its other replies go on. Nothing is posted
        into a thread the runner cannot see, since a reply posted before a crash could not be checked for there. It is
        never dropped: a 404 does not tell a deleted thread from one the bot may not see, and no answer of the host
        proves a deletion. Other failures (5xx, timeouts) raise as before and are retried on the next tick."""
        if payload.get("project_id") is None or payload.get("iid") is None:
            return self._reply_waits(task, key, payload, "its journal entry names no merge request")
        project_id, iid, url = payload["project_id"], payload["iid"], payload.get("mr_url") or ""
        marker = f"<!-- arceus:{payload['signal']} -->"
        try:
            thread = [n for n in self.host.notes(project_id, iid, url) if n.discussion_id == payload["discussion"]]
            by_id = getattr(self.host, "thread", None)
            if not thread and by_id:
                thread = by_id(project_id, iid, url, payload["discussion"]) or []
                if not thread:
                    return self._reply_waits(task, key, payload, "thread not found")
            # A host that cannot look a thread up by its id gets the reply as before: posting is all it can do.
            if not any(marker in n.body and n.author == self.cfg.code_host.bot_user for n in thread):
                self.host.reply(project_id, iid, payload["discussion"], f"{payload['body']}\n\n{marker}")
        except NotFound as e:
            return self._reply_waits(task, key, payload, str(e))
        self._waiting.pop(key, None)
        with self.store.transaction():  # the journal and the notes it answers move together, or neither does
            self.store.action_done(key)
            for sig_id in self._thread_signals(task, payload):
                self.store.mark_replied(sig_id)
        return True

    def _thread_signals(self, task: Task, payload: dict) -> list[str]:
        """The notes the reply answers: its own and every other note of its thread from the same round."""
        s = self.store.signal(payload["signal"])
        if not s or not s.batch_id:
            return [payload["signal"]]
        return [o.id for o in self.store.signals(task.task_id, s.batch_id)
                if (o.repo, o.discussion_id) == (s.repo, s.discussion_id)]

    def _reply_waits(self, task: Task, key: str, payload: dict, reason: str) -> bool:
        if self._waiting.get(key) != reason:  # said when the reason changes, not on every tick
            self._waiting[key] = reason
            self.events.emit("reply_waits", task_id=task.task_id, repo=payload["repo"], signal=payload["signal"],
                             discussion=payload["discussion"], reason=reason)
        return False

    def note_moved(self, task: Task, repo: str, remote: str, sha: str, published: str | None = None,
                   rewritten: bool = False) -> None:
        """People pushed to the MR branch while the agent worked: hand it to the agent to bring their commits in.

        `rewritten`: the agent's work no longer builds on the runner's last push there (it rebased the branch).
        Their commits then go on top of it, so the runner may publish it over theirs (publish.Publisher._replaceable);
        otherwise the agent's own commits go on top of theirs and the push is a plain one.
        """
        now = self.d.now().isoformat()
        host = self.host.label
        sig_id = f"moved-{repo}-{remote}"
        sig = self.store.signal(sig_id)
        if sig and sig.batch_id:
            batch = self.store.batch(sig.batch_id)
            if batch and batch.sent_at and batch.sent_at != "stale":
                self.d.fail(task, f"the agent's work in {repo} does not visibly keep the commits people pushed "
                                  "to the MR branch",
                            f"on {host} {remote[:12]}, reviewed {sha[:12]}; nothing was pushed, their commits stay.")
                return
        if rewritten and published:
            how = (f"Your branch is rebased, so put their commits on top of it: git fetch origin && "
                   f"git cherry-pick {published[:12]}..origin/{task.branch}, resolving any conflicts.")
        else:
            how = _pull_rebase(task.branch)
        text = (f"Branch {task.branch} of {repo} on {host} has commits that you do not have "
                f"({host} {remote[:12]}, yours {sha[:12]}). {how} {_MOVED_TAIL}")
        self.store.add_signal(sig_id, task.task_id, "moved", self.host.name, text, now, repo=repo)
        self.store.update_task(task.task_id, state="code_review")
        self.events.emit("review_signal", task_id=task.task_id, kind="moved", repo=repo)
