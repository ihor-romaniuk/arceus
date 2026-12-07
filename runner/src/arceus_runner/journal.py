"""The action journal of a delivery: every write to the tracker or the code host is recorded before it is made and
marked done after, so a crash or an unwell service only delays it (retry_pending), and a refusal ends it once."""

from __future__ import annotations

import json

from arceus_runner.db import REVIEW_APPROVED, Task
from arceus_runner.http import BadRequest, NotFound, ServiceError
from arceus_runner.integrations import MergeRequest, Repo, key_part
from arceus_runner.texts import stopped_by

# Which client a journaled action goes through: one that fails holds back only its own actions (retry_pending).
# Reactions have their own client on the code host (GitLabHost.reactions_client); the rest go to the tracker.
ACTION_CLIENTS = {"reply": "code_host", "mr_react": "reactions", "merge": "code_host"}
# The journal's kinds retry_pending redoes; the others are followed by the steps that write them.
RETRIED = frozenset(("comment", "tag", "untag", "step_tag", "state", "reply", "react", "mr_react", "merge"))
TAKEN = "eyes"  # the reaction on a command the runner took: the person sees it was seen and will be done


class Journal:
    """Delivery's journal (Delivery's store, events, tracker and host)."""

    def taken(self, task: Task, comment_id: str) -> None:
        """Mark a person's command the runner has just taken with a reaction, so they see it is queued. Journaled
        with the change that takes it (call it inside that transaction); retry_pending() puts it there."""
        self.store.action_intent(f"{task.task_id}:react:{key_part(comment_id, keep_dash=True)}", task.task_id,
                                 "react", json.dumps({"comment": comment_id, "reaction": TAKEN}))

    def mr_taken(self, task: Task, mr, note_id) -> tuple[str, dict] | None:
        """The same for a request in a thread of one of the task's merge requests: a reaction on that note, by the
        bot. Journaled with the signal (call it inside that transaction); react_mr() puts it there. Returns the
        journal key and what it holds, or None when the code host has no reactions."""
        if not getattr(self.host, "react_note", None):
            return None
        key = f"{task.task_id}:mr_react:{key_part(mr.project_id)}-{key_part(note_id)}"
        data = {"repo": mr.repo, "project": mr.project_id, "iid": mr.iid, "note": note_id, "reaction": TAKEN}
        self.store.action_intent(key, task.task_id, "mr_react", json.dumps(data))
        return key, data

    def react_mr(self, task_id: str, key: str, data: dict) -> None:
        """Put a journaled reaction on its merge request note. A note that is gone or a reaction the host refuses
        ends it with an event; an outage raises and leaves it for retry_pending()."""
        if react := getattr(self.host, "react_note", None):
            try:
                react(data["project"], data["iid"], data["note"], data["reaction"])
            except (NotFound, BadRequest) as e:
                self.events.emit("reaction_refused", task_id=task_id, repo=data.get("repo"), note=data["note"],
                                 reason=str(e))
        self.store.action_done(key)

    # -- comments: once per (task, kind), even across a crash -----------------------------------


    def journal_merges(self, task: Task, published: list[tuple[Repo, MergeRequest, str]]) -> list[tuple[str, dict]]:
        """tracker.tags.merge on the ticket, put there by someone in allowed_users: each reviewed MR is to merge
        once its pipeline passes (where the default branch deploys dev by itself: "deploy it to dev"). Written to
        the action journal, one entry per published commit, before the ticket moves on (Publisher.publish), so a
        crash or an unwell host only delays it."""
        c = self.cfg.tracker
        tag = c.tags.merge
        if not published or tag not in self.tracker.tags(task.issue_db_id):
            return []
        who = self.tracker.tag_author(task.issue_db_id, tag)
        if who not in c.allowed_users:
            shas = "-".join(sha[:10] for _, _, sha in published)
            self.events.emit("merge_refused", task_id=task.task_id, by=who or None)
            self.comment_once(task, f"merge-refused:{shas}",
                              f"The `{tag}` tag was put on by {who or 'someone the tracker does not name'}, who is "
                              f"not among the people who may start the agent, so nothing was merged. The merge "
                              f"requests wait for people as usual.")
            return []
        out = []
        for repo, mr, sha in published:
            key = f"{task.task_id}:merge:{key_part(repo.id)}:{key_part(mr.iid)}:{sha[:12]}"
            act = self.store.action(key)
            if act and act[0] == "done":
                continue
            data = {"repo_id": repo.id, "repo": repo.relative_path, "iid": mr.iid, "url": mr.url, "sha": sha,
                    "target": repo.default_branch or "", "by": who, "tag": tag}
            if not act:
                self.store.action_intent(key, task.task_id, "merge", json.dumps(data))
            out.append((key, data))
        return out

    def arm_merges(self, task: Task, merges: list[tuple[str, dict]]) -> None:
        """The journaled merges of a publish, once the ticket is in Code Review. A host that is unwell leaves the
        rest in the journal for retry_pending."""
        for key, data in merges:
            try:
                self._arm_merge(task, key, data)
            except ServiceError as e:
                self.events.emit("notify_pending", task_id=task.task_id, action=key, reason=str(e))
                break
        self._redo([a for a in self.store.pending_actions() if a[1] == task.task_id and a[2] == "comment"
                    and ":comment:merge:" in a[0]], set())  # their comments, as the tracker's own writes

    def _arm_merge(self, task: Task, key: str, data: dict) -> None:
        """Set one journaled MR to merge when green, after checking it is still the reviewed change into the
        default branch. A refusal (by these checks or by the host, or a merge request the host answers 404 for) is
        final and said on the ticket; a host that is unwell raises ServiceError and the journal entry waits for the
        next try. The result and the ticket comment that tells it are journaled together, so a crash between them
        still says it."""
        try:
            st = self.host.mr_status(data["repo_id"], data["iid"])
        except NotFound as e:
            st, result = None, f"refused: the merge request cannot be read ({str(e)[:200]})"
        if st is None:
            pass  # result is set above
        elif st.state == "merged":
            result = "merged"
        elif st.state != "opened":
            result = "refused: the merge request is closed"
        elif not data["target"] or st.target != data["target"]:
            result = f"refused: it merges into `{st.target}`, not the default branch `{data['target'] or '?'}`"
        elif st.sha != data["sha"]:
            result = "refused: it has commits the review did not see"
        else:
            try:
                self.host.merge_when_green(data["repo_id"], data["iid"], data["sha"])
                result = "set"
            except (BadRequest, NotFound) as e:
                result = f"refused: {str(e)[:300]}"
        said = {"set": "merges into the default branch as soon as its pipeline passes",
                "merged": "is already merged"}.get(result, f"not set to merge ({result.removeprefix('refused: ')})")
        kind = f"merge:{key_part(data['repo_id'])}:{key_part(data['iid'])}:{data['sha'][:10]}"
        text = (f"Asked by {data['by']} with `{data['tag']}`: {data['url']} {said}. What the default branch deploys "
                f"by itself (dev) follows its merge.")
        with self.store.transaction():  # the comment is the tracker's own pending write, posted after the merges
            self.store.action_done(key, json.dumps({"result": result, "by": data["by"]}))
            self.store.action_intent(f"{task.task_id}:comment:{kind}", task.task_id, "comment",
                                     json.dumps({"kind": kind, "text": text}))
        self.events.emit("merge_when_green" if result in ("set", "merged") else "merge_when_green_refused",
                         task_id=task.task_id, repo=data["repo"], mr_iid=data["iid"], sha=data["sha"],
                         detail=None if result == "set" else result)

    def comment_once(self, task: Task, kind: str, text: str) -> tuple[str, int] | None:
        """Post a comment unless it is already there. Returns (id, created ms) of the comment."""
        key = f"{task.task_id}:comment:{kind}"
        marker = f"[arceus:{kind}]"
        act = self.store.action(key)
        if act and act[0] == "done":  # posted, or refused for good (retry_pending): no comment id then
            return tuple(json.loads(act[1])) if act[1] else None
        if act:  # intent without done: it may have been posted before a crash
            for c in self.tracker.comments(task.issue_db_id):
                if c.author == self.cfg.tracker.bot_user and marker in c.text:
                    self.store.action_done(key, json.dumps([c.id, c.created]))
                    return c.id, c.created
        self.store.action_intent(key, task.task_id, "comment", json.dumps({"kind": kind, "text": text}))
        cid, created = self.tracker.add_comment(task.issue_db_id, f"{text}\n\n{marker}")
        self.store.action_done(key, json.dumps([cid, created]))
        return cid, created

    def tag_once(self, task: Task, tag: str, key: str) -> None:
        act = self.store.action(key)
        if act and act[0] == "done":
            return
        self.store.action_intent(key, task.task_id, "tag", json.dumps({"tag": tag}))
        self.tracker.add_tag(task.issue_db_id, tag)
        self.store.action_done(key)

    # -- tags at the runner's own steps (tracker.tags_on) -----------------------------------------

    def tags_on_plan(self, task: Task, step: str, occurrence: str = "") -> list[tuple[str, dict]]:
        """The journal keys and payloads of the tags `tracker.tags_on.<step>` adds and removes, in the configured
        order. `occurrence` tells apart steps that happen again on the same ticket (a research ticket's runs)."""
        change = getattr(self.cfg.tracker.tags_on, step)
        at = f"{step}:{occurrence}" if occurrence else step
        return [(f"{task.task_id}:tags_on:{at}:{'add' if add else 'remove'}:{key_part(tag)}",
                 {"tag": tag, "add": add, "step": step})
                for add, names in ((True, change.add), (False, change.remove)) for tag in names]

    def journal_tags_on(self, task: Task, step: str, occurrence: str = "") -> list[str]:
        """Record the step's tags; call it inside the transaction of the step itself, so a crash cannot lose them.
        Returns their keys for apply_tags_on()."""
        plan = self.tags_on_plan(task, step, occurrence)
        for key, data in plan:
            self.store.action_intent(key, task.task_id, "step_tag", json.dumps(data))
        return [key for key, _ in plan]

    def journal_approval_tags(self, task: Task, review_id: str) -> list[str]:
        """`tracker.tags_on.approved` for a `/review` that approved every merge request of the ticket, journaled
        under that review. Returns their keys for apply_tags_on()."""
        return self.journal_tags_on(task, "approved", key_part(review_id))

    def journal_approval_withdrawn(self, task: Task) -> list[str]:
        """The tags `tracker.tags_on.approved` added for the ticket's newest approving `/review`, journaled to come
        off: that approval no longer stands. Nothing when that review added none, or they came off already.
        Call it inside the transaction of the step that ended the approval; returns the keys for apply_tags_on()."""
        approving = [r for r in self.store.reviews("done", task_id=task.task_id) if r.outcome in REVIEW_APPROVED]
        if not approving:
            return []
        at = key_part(approving[-1].id)
        if not self.store.count_actions(f"{task.task_id}:tags_on:approved:{at}:add:"):
            return []
        keys = []
        for tag in self.cfg.tracker.tags_on.approved.add:
            key = f"{task.task_id}:tags_on:approval-withdrawn:{at}:remove:{key_part(tag)}"
            self.store.action_intent(key, task.task_id, "step_tag",
                                     json.dumps({"tag": tag, "add": False, "step": "approved"}))
            keys.append(key)
        return keys

    def apply_tags_on(self, task: Task, keys: list[str]) -> None:
        """Put the journaled step tags on the ticket. A tracker outage leaves them, in order, to retry_pending()."""
        for key in keys:
            act = self.store.action(key)
            if not act or act[0] == "done":
                continue
            try:
                self._step_tag(task, key, json.loads(act[1]))
            except NotFound as e:  # this ticket cannot be seen now: this tag waits, the next one is tried
                self._action_waits_for(task.task_id, key, str(e))
            except ServiceError as e:
                self.events.emit("notify_pending", task_id=task.task_id, action=key, reason=str(e))
                return

    def _step_tag(self, task: Task, key: str, data: dict) -> None:
        """One step tag. A tag the tracker does not have or refuses ends it with an event (the health check names
        it); it never holds the task or the tags after it."""
        try:
            if data["add"]:
                self.tracker.add_tag(task.issue_db_id, data["tag"])
            else:
                self.tracker.remove_tag(task.issue_db_id, data["tag"])
        except (LookupError, BadRequest) as e:  # a 404 for the ticket raises: retry_pending keeps it waiting
            self.events.emit("ticket_tag_refused", task_id=task.task_id, step=data["step"], tag=data["tag"],
                             added=data["add"], reason=str(e)[:300])
            self._action_refused(task.task_id, key, "step_tag", str(e))
            return
        self.store.action_done(key)
        self.events.emit("ticket_tagged", task_id=task.task_id, step=data["step"], tag=data["tag"], added=data["add"])

    def retry_pending(self) -> None:
        """Finish ticket and merge request updates that a failure or a crash left half done. A service that fails
        keeps the rest of its own updates waiting, in their order, for the next tick; the others go on. One update
        the service refuses for good (a tag it does not have, a request it rejects) or that cannot be redone (an
        unreadable journal entry) ends with an event; one whose object the service answers 404 for waits
        alone, since a 404 does not tell a deleted ticket from one the bot may no longer see. The journal's other
        kinds belong to the steps that wrote them and are left to those."""
        unwell: set[str] = set()
        done: set[str] = set()
        while batch := [a for a in self.store.pending_actions() if a[0] not in done]:  # and what those journaled
            done |= {a[0] for a in batch}
            self._redo(batch, unwell)

    def _redo(self, entries: list[tuple[str, str, str, str | None]], unwell: set[str]) -> None:
        """Redo journal entries in order; `unwell` names the clients that failed, whose entries then wait."""
        for key, task_id, kind, payload in entries:
            side = ACTION_CLIENTS.get(kind, "tracker")
            task = self.store.task(task_id)
            if kind not in RETRIED or not task or side in unwell:
                continue
            if kind in ("reply", "mr_react") and task.state == "stopped" and stopped_by(task.reason):
                continue  # stopped with `/stop`: nothing more on its merge requests until a `/continue` (stops.py)
            try:
                data = json.loads(payload or "null")
                if not isinstance(data, dict):
                    raise ValueError(f"a journal entry is a JSON object, not {type(data).__name__}")
            except ValueError as e:
                self._unredoable(task_id, key, kind, f"unreadable journal entry: {e}")
                continue
            try:
                if kind == "comment":
                    self.comment_once(task, data["kind"], data["text"])
                elif kind == "tag":
                    self.tracker.add_tag(task.issue_db_id, data["tag"])
                    self.store.action_done(key)
                elif kind == "untag":
                    self.tracker.remove_tag(task.issue_db_id, data["tag"])
                    self.store.action_done(key)
                elif kind == "step_tag":
                    self._step_tag(task, key, data)
                elif kind == "state":
                    if task.state in data.get("while", [task.state]):  # never move a ticket back past a later step
                        self.tracker.set_state(task.issue_db_id, data["state"])
                    self.store.action_done(key)
                elif kind == "reply":
                    if self.review:  # always there in live mode (loop.Loop); a bare Delivery leaves replies be
                        self.review.retry_reply(task, key, data)
                elif kind == "react":
                    if react := getattr(self.tracker, "react", None):
                        try:
                            react(task.issue_db_id, data["comment"], data["reaction"])
                        except (NotFound, BadRequest) as e:  # the comment is gone, or the tracker refuses it
                            self.events.emit("reaction_refused", task_id=task_id, comment=data["comment"],
                                             reason=str(e))
                    self.store.action_done(key)
                elif kind == "mr_react":
                    self.react_mr(task_id, key, data)
                elif kind == "merge":
                    self._arm_merge(task, key, data)
            except (LookupError, BadRequest) as e:  # a tag the tracker does not have, a request it rejects
                self._unredoable(task_id, key, kind, str(e))
            except NotFound as e:  # this one object cannot be read: it alone waits
                self._action_waits_for(task_id, key, str(e))
            except OSError as e:  # a full disk, a file it may not read: it alone waits, said as a failed step
                self.events.emit("reconcile_failed", task_id=task_id, action=key, reason=str(e))
            except ServiceError as e:
                self.events.emit("notify_pending", task_id=task_id, action=key, reason=str(e))
                unwell.add(side)  # still unwell; the next tick tries again

    def _unredoable(self, task_id: str, key: str, kind: str, reason: str) -> None:
        """A journal entry that can never be done as written ends, said with action_refused. A thread reply's entry
        is kept as it is, never marked delivered (review._reply_once reads `done` as posted): refused once."""
        if kind != "reply":
            self._action_refused(task_id, key, kind, reason)
        elif self._action_waits.get(key) != reason:
            self._action_waits[key] = reason
            self.events.emit("action_refused", task_id=task_id, action=key, kind=kind, reason=reason[:300])

    def _action_waits_for(self, task_id: str, key: str, reason: str) -> None:
        if self._action_waits.get(key) != reason:  # said when the reason changes, not on every tick
            self._action_waits[key] = reason
            self.events.emit("action_waits", task_id=task_id, action=key, reason=reason[:300])

    def _action_refused(self, task_id: str, key: str, kind: str, reason: str) -> None:
        self.events.emit("action_refused", task_id=task_id, action=key, kind=kind, reason=reason[:300])
        # A comment's result is its id and time, read by those who follow it: a refused one has none.
        self.store.action_done(key, None if kind == "comment" else "refused")

    # -- taking a task --------------------------------------------------------------------------
