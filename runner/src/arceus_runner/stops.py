"""`/stop <KEY>`: a person stops the runner's work on one ticket from the ticket itself, wherever the work is.

The command is a comment on ticket <KEY> whose first line is `/stop <KEY>`, from someone in `allowed_users`, written
after the run it stops was asked for (the task's `stop_after_ms`; the tag's time for a ticket still in the queue).
Anything else that reads as the command (another key, none, someone not on the list) is answered once and stops
nothing. Every comment that starts with `/stop` is the runner's: never an answer, a review note or the agent's text.

Where the ticket is decides what a stop does:
- in the queue, not taken: its decision is let go for good (TaskStore.mark_let_go), the tag comes off and the ticket
  says so. Putting the tag back queues it again: a new tag event is a decision of its own.
- at work (claimed, dispatched, publishing): the stop is journaled first (kind `stop`), and the task keeps its state,
  and with it the shared workspace, until its worker is confirmed ended: its session gone and no attempt of it live
  in the engine. Delivery.reconcile finishes it on every pass, a restarted runner's too, and does nothing else for the
  task meanwhile: no resume, no publishing, no timeout. The folder's worker is ended only when it is this task's.
- waiting (needs_input, security_hold, code_review) or with a `/continue` not yet sent: no worker runs, so it stops at
  once, with what waited for it called off (the `/continue`, a hold, merges not yet armed).

A stopped task is `stopped` with the reason `stopped with /stop by <who>` and `failed_at_ms`, so `/continue` picks it
up as after a failure. Its branches, commits and merge requests are kept; the agent's uncommitted work is committed
on its branch as after a failure."""

from __future__ import annotations

import json
from pathlib import Path

from arceus_runner.db import ACTIVE_STATES, REVIEW_UNDER_WAY, Task
from arceus_runner.engine import EngineError
from arceus_runner.gitops import GitError
from arceus_runner.http import BadRequest, NotFound, ServiceError
from arceus_runner.integrations import Comment, Issue, key_part
from arceus_runner.texts import CONTINUE, STOP, STOPPED, TICKET_KEY, parse_stop

# Where a task can be stopped. Done and failed tasks are over: nothing of theirs runs, unless a `/continue` waits.
WAITING = ("needs_input", "security_hold", "code_review")
CALLED_OFF = "refused: the ticket was stopped with /stop"  # a merge not yet armed when the ticket was stopped


class Stops:
    """Delivery's `/stop` (Delivery's store, events, tracker, engine and workspace)."""

    _stop_read: dict[str, tuple[int, str]]  # queued ticket → (when it changed, its tag) as its comments were read

    def check_stops(self, queued: list[Issue] = ()) -> None:
        """The tracker's poll, before anything that could hand the agent more work: answers, `/continue`, a security
        reviewer's release. `queued`: the queue as this poll read it. The tasks first: their work runs."""
        waiting = {task_id for _, task_id, _ in self.store.pending_continues()}
        pending = self.store.pending_stops()
        for task in self.store.tasks(*ACTIVE_STATES, *WAITING, "failed", "stopped", "done"):
            if task.people_work or task.task_id in pending:
                continue  # people's merge requests: no work of the runner's; or stopping already
            if task.state in ("failed", "stopped", "done") and task.task_id not in waiting:
                continue
            try:
                self._stops_on(task)
            except (NotFound, BadRequest, EngineError) as e:  # this one cannot be read now: the others still are
                self.events.emit("reconcile_failed", task_id=task.task_id, reason=str(e))
            except ServiceError as e:
                self.events.emit("reconcile_failed", task_id=task.task_id, reason=str(e))
                return
        try:
            self._finish_queued_stops()
            self._stops_in_queue(list(queued))
        except ServiceError as e:
            self.events.emit("reconcile_failed", reason=f"/stop: {e}")

    # -- who may stop what ----------------------------------------------------------------------

    def _stop_refusal(self, key: str, x: Comment, named: str) -> str | None:
        """Why this `/stop` stops nothing, in words for the ticket; None when it stops ticket `key`."""
        who = self.tracker.mention(x.author)
        if x.author not in self.cfg.tracker.allowed_users:
            return f"{who}, only the people who may start the agent can stop it, so nothing was stopped."
        if not TICKET_KEY.fullmatch(named):
            return (f"{who}, `{STOP}` needs this ticket's number: to stop the agent here, write `{STOP} {key}`. "
                    "Nothing was stopped.")
        if named.upper() != key.upper():
            return (f"{who}, `{STOP} {named}` names another ticket. A stop works only on the ticket it is written on: "
                    f"to stop this one, write `{STOP} {key}`. Nothing was stopped.")
        return None

    def _commands(self, db_id: str, since: int) -> list[tuple[Comment, str]]:
        """The ticket's `/stop` comments by people, written at or after `since` (ms), oldest first."""
        bot = self.cfg.tracker.bot_user
        return [(x, named) for x in self.tracker.comments(db_id)
                if x.author != bot and x.created >= since and (named := parse_stop(x.text)) is not None]

    # -- a ticket in the queue ------------------------------------------------------------------

    def _stops_in_queue(self, queued: list[Issue]) -> None:
        """A `/stop` on a ticket that waits in the queue. Its comments are read only when it changed since they were
        last read (once after a start), as a new comment changes it."""
        by_key = {i.key: i for i in queued}
        for decision in self.store.accepted_untaken():
            issue = by_key.get(decision.issue_key)
            seen = (issue.updated, decision.tag_activity_id) if issue else None
            if issue is None or self._stop_read.get(issue.key) == seen:
                continue
            try:
                self._stop_queued(issue, decision.tag_activity_id, decision.tagged_at_ms)
            except (NotFound, BadRequest) as e:
                self.events.emit("reconcile_failed", task_id=issue.key, reason=str(e))
                continue
            self._stop_read[issue.key] = seen

    def _stop_queued(self, issue: Issue, tag: str, tagged_at_ms: int) -> None:
        for x, named in self._commands(issue.db_id, tagged_at_ms):
            cid = key_part(x.id, keep_dash=True)
            if self.store.action(f"{issue.key}:comment:stop-refused:{cid}"):
                continue
            why = self._stop_refusal(issue.key, x, named)
            if why:
                self._say(issue.key, issue.db_id, f"stop-refused:{cid}", why)
                self.events.emit("stop_refused", task_id=issue.key, author=x.author, comment=x.id, reason=why)
                continue
            key = f"{issue.key}:stop-queued:{tag}"
            data = {"comment": x.id, "author": x.author, "created": x.created, "db_id": issue.db_id, "tag": tag}
            with self.store.transaction():  # from here the tag no longer queues it, whatever the tracker does next
                self.store.action_intent(key, issue.key, "stop_queued", json.dumps(data))
                self.store.mark_let_go(issue.key, tag, self.now().isoformat())
            self.events.emit("stop_requested", task_id=issue.key, author=x.author, comment=x.id, state="queued")
            self._finish_queued(key, issue.key, data)
            return

    def _finish_queued_stops(self) -> None:
        """Queued stops a tracker outage left half done: the tag off and the ticket told."""
        for key, issue_key, kind, payload in self.store.pending_actions():
            if kind != "stop_queued":
                continue
            try:
                self._finish_queued(key, issue_key, json.loads(payload or "{}"))
            except (NotFound, BadRequest) as e:  # this ticket cannot be seen now: it alone waits (Journal)
                self._action_waits_for(issue_key, key, str(e))

    def _finish_queued(self, key: str, issue_key: str, data: dict) -> None:
        """The tag off, then the ticket told what became of it. What the tag did is kept in the journal entry before
        the comment, so a retry after a lost answer never takes off a tag a person put on again since."""
        tag = self.cfg.tracker.tags.queue
        db_id = data["db_id"]
        if react := getattr(self.tracker, "react", None):
            try:
                react(db_id, data["comment"], "eyes")
            except (NotFound, BadRequest) as e:
                self.events.emit("reaction_refused", task_id=issue_key, comment=data["comment"], reason=str(e))
        if "untag" not in data:
            if tag not in self.tracker.tags(db_id):
                data["untag"] = "done"  # off already: by this stop before a crash, or by a person
            elif (now := self.tracker.trigger(Issue(db_id, issue_key, "", 0, 0))) is None or now.id != data["tag"]:
                data["untag"] = "again"  # put on again since the stop: that is a new request, left as it is
            else:
                try:
                    self.tracker.remove_tag(db_id, tag)
                    data["untag"] = "done"
                except (LookupError, BadRequest) as e:
                    self.events.emit("action_refused", task_id=issue_key, action=key, kind="untag",
                                     reason=str(e)[:300])
                    data["untag"] = "refused"
            self.store.action_payload(key, json.dumps(data))
        said = {"done": f"the `{tag}` tag is taken off. To queue it again, put the `{tag}` tag back.",
                "again": f"the `{tag}` tag that queued it then no longer does. It was put on again since, and that "
                         "queues the ticket again.",
                "refused": f"{self.tracker.label} would not take the `{tag}` tag off, but it no longer queues the "
                           f"ticket. To queue it again, take the `{tag}` tag off and put it back."}[data["untag"]]
        self._say(issue_key, db_id, f"stop-queued:{key_part(data['comment'], keep_dash=True)}",
                  f"Arceus will not start this ticket, as {data['author']} asked: {said}")
        self.store.action_done(key)
        self.events.emit("task_stopped", task_id=issue_key, reason=STOPPED, by=data["author"], state="queued",
                         tag=data["untag"])

    def _say(self, key: str, db_id: str, kind: str, text: str) -> None:
        """A comment on the ticket once, with or without a task of the runner's for it (a ticket in the queue)."""
        task = self.store.task(key)
        if task is not None:
            self.comment_once(task, kind, text)
            return
        act_key = f"{key}:comment:{kind}"
        act = self.store.action(act_key)
        if act and act[0] == "done":
            return
        marker = f"[arceus:{kind}]"
        self.store.action_intent(act_key, key, "note")  # not one retry_pending redoes: it needs a task
        if not any(c.author == self.cfg.tracker.bot_user and marker in c.text for c in self.tracker.comments(db_id)):
            self.tracker.add_comment(db_id, f"{text}\n\n{marker}")
        self.store.action_done(act_key)

    # -- a task -----------------------------------------------------------------------------------

    def _stops_on(self, task: Task) -> None:
        for x, named in self._commands(task.issue_db_id, task.stop_after_ms or 0):
            cid = key_part(x.id, keep_dash=True)
            if self.store.action(f"{task.task_id}:stop:{cid}") \
                    or self.store.action(f"{task.task_id}:comment:stop-refused:{cid}"):
                continue  # handled: a stop of an earlier run (it was continued since), or answered
            why = self._stop_refusal(task.task_id, x, named)
            if why:
                self.comment_once(task, f"stop-refused:{cid}", why)
                self.events.emit("stop_refused", task_id=task.task_id, author=x.author, comment=x.id, reason=why)
                continue
            self._record_stop(task, x)
            return

    def stop_after(self, task: Task, comments: list[Comment], after_ms: int) -> Comment | None:
        """A `/stop` for this task written after `after_ms` and not handled yet: a `/continue` read in the same poll
        is called off by it (Questions.check_continue) before anything is sent."""
        bot = self.cfg.tracker.bot_user
        for x in comments:
            named = parse_stop(x.text)
            if named is None or x.author == bot or x.created <= after_ms:
                continue
            if self.store.action(f"{task.task_id}:stop:{key_part(x.id, keep_dash=True)}"):
                continue
            if self._stop_refusal(task.task_id, x, named) is None:
                return x
        return None

    def _record_stop(self, task: Task, x: Comment, unsent: bool = False) -> None:
        """The stop journaled with whatever it calls off, in one transaction. A task that waits stops right here; one
        at work is finished now if its worker can be ended now, else by reconcile.

        A `/continue` journaled but not marked sent may have reached the engine before a crash: when the engine names
        this task in the folder with an attempt at work, the task is at work (as `_send_continue` would have found),
        and its worker is ended like any other. An engine that cannot say leaves the stop for the next poll.
        `unsent`: the `/continue` was journaled in this very poll, so it cannot have reached the engine."""
        key = f"{task.task_id}:stop:{key_part(x.id, keep_dash=True)}"
        hold = self.store.open_hold_of(task.task_id) if task.state == "security_hold" else None
        data = {"comment": x.id, "author": x.author, "created": x.created, "from": task.state,
                "asking": task.state == "needs_input" or bool(hold and hold["resume_state"] == "needs_input")}
        works = task.active or (not unsent and any(t == task.task_id for _, t, _ in self.store.pending_continues())
                                and self._continue_at_work(task))
        with self.store.transaction():
            self.store.action_intent(key, task.task_id, "stop", json.dumps(data))
            self.taken(task, x.id)
            self._call_off(task, hold)
            if works and not task.active:
                task = self.store.update_task(task.task_id, state="dispatched")  # holds the workspace, as it runs
            if not works:
                self._stopped(task, key, data, [], [])
        self.events.emit("stop_requested", task_id=task.task_id, author=x.author, comment=x.id, state=data["from"])
        if not works:
            self.events.emit("task_stopped", task_id=task.task_id, reason=STOPPED, by=x.author, state=data["from"])
        self.retry_pending()
        if works:
            self.finish_stop(task, key, data)

    def _continue_at_work(self, task: Task) -> bool:
        show = self.engine.show(task.task_id)
        if not show or show.get("state") not in ("queued", "running") or not show.get("attempt_live"):
            return False
        return self.engine.session_task(self.engine.folder_session(Path(task.repo_path))) == task.task_id

    def _call_off(self, task: Task, hold) -> None:
        """What would take the stopped task further, called off: a `/continue` not yet sent, merges not yet armed,
        the text a security reviewer was to decide on. Inside the stop's transaction. Thread replies not yet posted
        wait while it is stopped (Journal._redo)."""
        for k, task_id, kind, payload in self.store.pending_actions():
            if task_id != task.task_id:
                continue
            if kind == "continue":
                self.store.action_done(k, "stopped")
            elif kind == "merge":
                by = json.loads(payload or "{}").get("by")
                self.store.action_done(k, json.dumps({"result": CALLED_OFF, "by": by}))
        if hold is None:
            return
        if hold["kind"] == "review" and hold["ref"]:
            self.store.batch_sent(hold["ref"], "stale")
        elif hold["kind"] == "review_request" and hold["ref"] and hasattr(self.store, "update_review"):
            review = self.store.review(hold["ref"])
            if review and review.state == "pending":
                self.store.update_review(hold["ref"], state="refused", outcome="refused", reason="stopped")
        self.store.drop_hold(task.task_id, hold["digest"])
        # Held again later, the same text is a new hold with a notice of its own: no decision from before counts.
        prefix = f"{task.task_id}:hold-dropped:{hold['digest'][:12]}:"
        dropped = f"{prefix}{self.store.count_actions(prefix) + 1}"
        self.store.action_intent(dropped, task.task_id, "hold_dropped")
        self.store.action_done(dropped)

    def finish_stop(self, task: Task, key: str, data: dict) -> bool:
        """End the worker of a task stopped at work, and then the task. True once it is `stopped`. Called again on
        every pass until then (Delivery.reconcile); errors are said and leave it for the next one."""
        cid = key_part(data["comment"], keep_dash=True)
        unsaved = False
        try:
            ended = self._end_worker(task, key, data)
            if ended is not None and ended[1]:
                unsaved = True
                # The worker is gone, but what it left could not be committed: the workspace stays this task's until
                # it is, and the ticket says why once.
                self.comment_once(task, f"stop-unsaved:{cid}", (
                    f"The agent's session on this ticket has ended, as {data['author']} asked, but what it had not "
                    "committed could not be saved on its branch:\n" + "\n".join(f"- {f}" for f in ended[1]) +
                    "\n\nNothing else starts in the shared workspace until it is; the runner keeps trying."))
                ended = None
            published = self._published(task) if ended is not None and data["from"] == "publishing" else []
        except (ServiceError, EngineError, GitError, OSError) as e:  # never taken for "ended"
            self.events.emit("stop_unconfirmed", task_id=task.task_id, reason=str(e)[:300])
            ended = None
        if ended is None:
            if unsaved:
                return False
            # Said once, only when the stop takes longer than one look: the person knows it was seen.
            self.store.action_intent(f"{task.task_id}:comment:stop:{cid}", task.task_id, "comment", json.dumps(
                {"kind": f"stop:{cid}", "text": f"Stopping the agent on this ticket, as {data['author']} asked. Its "
                                                "session has not ended yet; a comment here will say when it has."}))
            self.retry_pending()
            return False
        with self.store.transaction():
            self._stopped(self.store.task(task.task_id) or task, key, data, ended[0], published)
        self.events.emit("task_stopped", task_id=task.task_id, reason=STOPPED, by=data["author"], state=data["from"],
                         saved=ended[0] or None)
        self.retry_pending()
        return True

    def _end_worker(self, task: Task, key: str, data: dict) -> tuple[list[str], list[str]] | None:
        """The task's worker ended, and then its uncommitted work committed on the task branch: (the repositories
        saved, the ones that could not be), or None while the end cannot be confirmed (said as `stop_unconfirmed`).

        A folder's session is ended only when it is this task's: the engine names this task in it, or it is the very
        session an earlier look found named so (its name and the time tmux made it, kept with the stop: a stop cut off
        after the engine let the folder go). Never while a start is under way in the folder, never another's, and a
        session no task is named in that is not that one leaves the stop unconfirmed. The task holds the workspace
        until then, so no other task can have started there meanwhile."""
        repo = Path(task.repo_path)
        session = self.engine.folder_session(repo)
        if self.engine.folder_starting(session):
            self.events.emit("stop_unconfirmed", task_id=task.task_id, reason="a start is under way in its folder")
            return None
        show = self.engine.show(task.task_id)
        named = self.engine.session_task(session)
        created = self.engine.session_created(session)  # None: no such session
        if named == task.task_id and created is not None and data.get("session") != [session, created]:
            data["session"] = [session, created]
            self.store.action_payload(key, json.dumps(data))
        mine = created is not None and data.get("session") == [session, created] and named in (task.task_id, None)
        if created is not None and named is None and not mine and show is not None:
            self.events.emit("stop_unconfirmed", task_id=task.task_id,
                             reason="a session no task is named in stays in its folder")
            return None
        gone = self.engine.stop_worker(repo, session) if mine else True
        show = self.engine.show(task.task_id)
        if not gone or (show and show.get("attempt_live")):
            self.events.emit("stop_unconfirmed", task_id=task.task_id,
                             reason="its worker is still running" if not gone
                             else "the engine still counts its attempt as live")
            return None
        if show is None or (named not in (task.task_id, None)) or not task.branch:
            return [], []  # nothing of it ran here, or the folder is another's: nothing of this task to save
        # Its uncommitted work, kept as a failure keeps it; the workspace is this task's (it held it all along).
        return self._save_progress(task, "stopped")

    def _published(self, task: Task) -> list[str]:
        """What a stop during publishing finds on the code host, read only: the task's open merge requests and its
        branches pushed without one. The runner's own record may lack them, as a crash or a lost answer of the host
        can come between the host's step and the record."""
        group = {r.relative_path: r for r in self.host.repos()}
        out = []
        for name in self.workspace.names(task):
            repo = group.get(name)
            if repo is None:
                continue
            mr = self.host.branch_mr(repo.id, task.branch)
            if mr is not None and mr.state == "opened":
                out.append(mr.url)
            elif (self.cfg.paths.workspace / name / ".git").exists() \
                    and self.git.remote_sha(self.cfg.paths.workspace / name, task.branch):
                out.append(f"branch `{task.branch}` in `{name}`, pushed with no merge request")
        return out

    def _stopped(self, task: Task, key: str, data: dict, saved: list[str], published: list[str]) -> None:
        """The task is `stopped`, said on the ticket: inside a transaction."""
        c = self.cfg.tracker
        cid = key_part(data["comment"], keep_dash=True)
        self.store.update_task(task.task_id, state="stopped", reason=f"{STOPPED} by {data['author']}",
                               failed_at_ms=int(self.now().timestamp() * 1000), question_id=None, question_at_ms=None)
        self.store.action_done(key, json.dumps({"saved": saved}))
        if data.get("asking"):
            self.store.action_intent(f"{task.task_id}:untag:{c.tags.needs_input}:stop:{cid}", task.task_id, "untag",
                                     json.dumps({"tag": c.tags.needs_input}))
        self.store.action_intent(f"{task.task_id}:comment:stopped:{cid}", task.task_id, "comment", json.dumps(
            {"kind": f"stopped:{cid}", "text": self._stopped_text(task, data["author"], saved, published)}))

    def _stopped_text(self, task: Task, who: str, saved: list[str], published: list[str]) -> str:
        lines = [f"Arceus has stopped working on this ticket, as {who} asked."]
        if not task.attempt_started:
            lines.append("The agent had not started on it yet.")
        elif task.branch and not task.research:
            kept = f"Its work so far stays on branch `{task.branch}`"
            if saved:
                kept += (f"; what it had not committed yet is there too, as a `WIP [{task.task_id}]` commit in "
                         + ", ".join(f"`{name}`" for name in saved))
            lines.append(kept + ".")
        mrs = [m for m in self.store.task_mrs(task.task_id) if m.state == "opened"]
        known = {m.url for m in mrs}
        if mrs:
            lines += ["", "Its merge requests stay open for people; the agent no longer answers on them:",
                      *(f"- {m.url}" for m in mrs)]
        found = [p for p in published if p not in known]
        if found:
            lines += ["", f"It was publishing when it stopped. Already on {self.host.label}, and left there:",
                      *(f"- {p}" for p in found)]
        armed = [m.url for m in mrs if self._armed(task, m)]
        if armed:
            lines += ["", "These were set to merge once their pipeline passes before the stop, and still are:",
                      *(f"- {url}" for url in armed)]
        if hasattr(self.store, "reviews") and self.store.reviews(*REVIEW_UNDER_WAY, task_id=task.task_id):
            lines += ["", "A code review asked for with `/review` is still under way on this ticket; `/stop` does "
                          "not cancel it."]
        lines += ["", f"To have Arceus pick this up again, reply with a comment that starts with `{CONTINUE}`, "
                      "followed by anything it should know."]
        return "\n".join(lines)

    def _armed(self, task: Task, mr) -> bool:
        """The merge request was set to merge when green (Journal._arm_merge): a stop does not take that back."""
        prefix = f"{task.task_id}:merge:{key_part(mr.project_id)}:{key_part(mr.iid)}:"
        for status, result in self.store.actions_from(prefix):
            try:
                said = json.loads(result or "{}")
            except ValueError:
                continue
            if status == "done" and isinstance(said, dict) and said.get("result") == "set":
                return True
        return False
