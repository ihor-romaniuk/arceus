"""People's part in a task: a question on the ticket and the answer that takes the work on, and a /continue that
picks a failed or stopped task up again, sent once and before new tickets."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from arceus_runner import materials
from arceus_runner.db import Task
from arceus_runner.engine import EngineError
from arceus_runner.gitops import GitError
from arceus_runner.http import ServiceError
from arceus_runner.integrations import Comment, key_part
from arceus_runner.relevance import AS_OFF, NOT, UNADDRESSED, ticket_item
from arceus_runner.review import ticket_signal, ticket_text
from arceus_runner.screening import is_decision, trusted
from arceus_runner.texts import (
    CONTINUE,
    QUESTION_KEEP,
    is_stop,
    no_change_foot,
    no_change_question,
    review_question,
    short_text,
    stop_question,
    stopped_by,
)


class Questions:
    """Delivery's questions and /continue (Delivery's store, events, tracker, engine, workspace and addressing)."""

    def ask(self, task: Task, show: dict, review_asked: str = "", no_change: bool = False) -> None:
        """The question on the ticket, tagged needs-input: the agent's own, or what the reviewers asked when they
        stopped the work (`review_asked`). A stop with no question in words says that nothing is published and
        what the agent named as needed, so the ticket never reads as a report with nothing asked. `no_change`: the
        agent's conclusion that nothing needs changing, for a person to accept by closing the ticket."""
        q = show.get("question") or {}
        outcome = show.get("outcome") or {}
        attempt = len(show.get("attempts") or [])
        report = outcome.get("summary") or ""
        mrs = [m.url for m in self.store.task_mrs(task.task_id) if m.url]  # a later round: these stay as they were
        if no_change:
            q = {}
            text = no_change_question(report)
        elif review_asked:
            q = {}
            text = review_question(review_asked, report, mrs)
        elif q.get("text") and show.get("state_reason") == "spec_conflict":
            # The review gate's question (spec_conflict): the reviewer's own line, quoting the task, through the same
            # redaction as any other review text that reaches the ticket.
            text = self.events.redact(q["text"])
        elif q.get("text"):
            text = q["text"]
        else:
            needs = [str(f.get("text") or "") for f in (show.get("receipt") or {}).get("findings") or []
                     if isinstance(f, dict) and f.get("kind") == "blocker" and f.get("text")]
            text = stop_question(needs, report, mrs)
        options = list(q.get("options") or [])
        # The question goes whole, with the screenshots it is about: what is cut off is what the person never sees.
        foot = "\n".join([*(f"{i}. {opt}" for i, opt in enumerate(options, 1)), "",
                          "Reply with a comment on this ticket: the option's number or your own words." if options
                          else "Reply with a comment on this ticket: your decision on each point. The agent "
                               "continues with it, and the work is reviewed again before anything is published."
                          if review_asked else "Reply with a comment on this ticket."]).strip()
        if no_change:
            foot = no_change_foot()
        ask_head = "the agent found nothing to change and needs your decision:" if no_change else \
            "the agent needs an answer to continue:"
        # Bulava names a review's spec_conflict question by its words, so the same dispute in a later attempt has the
        # same id: its comment, and the time answers are read from, are that attempt's own. The id stays Bulava's.
        kind = f"question:{q.get('id')}:{attempt}" if show.get("state_reason") == "spec_conflict" and q.get("id") \
            else f"question:{q.get('id') or attempt}"
        posted = self.post_whole(task, kind,
                                 f"{self.tracker.mention(task.tag_author)}, {ask_head}",
                                 text, foot, visuals=self.publisher.task_media(task))[0]
        self.tracker.add_tag(task.issue_db_id, self.cfg.tracker.tags.needs_input)
        # The words go with the state, whole as the ticket got them: the console's task page shows them, and the
        # project's channel (notify.py) quotes them, cut to its own length, whenever it tells the question.
        words = {"id": q.get("id"), "text": short_text(text, QUESTION_KEEP), "options": list(q.get("options") or []),
                 "blocked": show.get("state") == "blocked", "review": bool(review_asked),
                 **({"no_change": True} if no_change else {})}
        self.store.update_task(task.task_id, state="needs_input", question_id=q.get("id"),
                               question_at_ms=posted[1] if posted else None, question=json.dumps(words))
        self.events.emit("task_needs_input", task_id=task.task_id, question_id=q.get("id"),
                         blocked=words["blocked"], **({"review": True} if review_asked else {}),
                         **({"no_change": True} if no_change else {}))

    def open_threads(self, task: Task, ref: str) -> tuple[str, list[str]]:
        """The open MR discussions not addressed to the agent, for the comment on the ticket `ref`
        (ReviewLoop.open_threads). Read once and kept: a retry under the same message id, or the same text waiting
        for a security reviewer, must not change because someone wrote on the MR meanwhile."""
        review = getattr(self, "review", None)
        if not review:
            return "", []
        return self._read_once(task, f"{task.task_id}:mr-context:{ref}", "mr_context", review.open_threads)

    def unaddressed(self, task: Task, answer_id: str) -> tuple[str, list[str]]:
        """The ticket comments the relevance classifier ruled out since the ticket's comments last went to the agent,
        the replies people worked the answer out in among them, for the answer, comment `answer_id`
        (ReviewLoop.unaddressed). Read once and kept, as open_threads keeps the MR discussions."""
        review = getattr(self, "review", None)
        if not review:
            return "", []
        return self._read_once(task, f"{task.task_id}:ticket-context:answer:{answer_id}", "ticket_context",
                               lambda t: review.unaddressed(t, {ticket_signal(answer_id)}))

    def _read_once(self, task: Task, key: str, kind: str, read) -> tuple[str, list[str]]:
        """What `read(task)` gives, a section of a follow-up and whose words are in it, kept in the journal under
        `key` the first time it is read, and the same from then on."""
        kept = self.store.action(key)
        if kept:
            data = json.loads(kept[1] or "{}")
            return data.get("text", ""), data.get("writers", [])
        text, writers = read(task)
        payload = json.dumps({"text": text, "writers": writers})
        with self.store.transaction():
            self.store.action_intent(key, task.task_id, kind, payload)
            self.store.action_done(key, payload)
        return text, writers

    def check_answers(self) -> None:
        """A comment from an allowed person after the question is the answer: with text or with files, and neither a
        security reviewer's decision nor a request for a code review. With the relevance classifier off it is the
        first such comment. With it on, people may be talking to each other while the agent waits: the first one the
        classifier does not rule out is the answer (_answer), and it gets the bot's 👀 once the engine has it, unless
        it went as it would with the classifier off. The replies it ruled out go with the answer, as what people
        worked it out in (unaddressed), as the open MR discussions do. Until there is an answer the question waits as
        it does without any comment: the reminder and the deadline count from when it was asked."""
        c = self.cfg.tracker
        for task in self.store.tasks("needs_input"):
            try:
                if task.no_change_asked and self._closed_on_no_change(task):
                    continue
                after = task.question_at_ms or 0
                comments = self.tracker.comments(task.issue_db_id)
                # >=: a reply in the same millisecond as the question counts. The engine dedups by
                # message id, so a comment seen twice is sent once.
                # A request for a code review is the reviewer's (code_review.py), never an answer to the agent;
                # nor is a `/stop`, even one that stops nothing (stops.py).
                candidates = [x for x in comments
                              if x.created >= after and x.author != c.bot_user and x.author in c.allowed_users
                              and not is_decision(x.text) and not is_stop(x.text)
                              and not (self.reviewer and self.reviewer.claims(task.task_id, x))]
                # A comment with a file and no text (a screenshot) is an answer too.
                with_files = self.commented_files(task) if any(not x.text.strip() for x in candidates) else set()
                answer, eyes = self._answer(task, [x for x in candidates if x.text.strip() or str(x.id) in with_files],
                                            comments)
                if not answer:
                    self._unanswered(task)
                    continue
                if self.workspace.waits(task):
                    continue  # the answer is read again on a later tick; the task stays in needs_input
                files = self.ticket_files(task, {str(answer.id)}, [answer])
                text = self._spelled_option(task, answer.text) if answer.text.strip() \
                    else f"{answer.author} answered with files only."
                tags, new_tags = self._changed_tags(task)
                if tags:
                    text += f"\n\n{tags}"
                said, talkers = self.unaddressed(task, answer.id)
                if said:
                    text += f"\n{said}"
                threads, writers = self.open_threads(task, f"answer:{answer.id}")
                if threads:
                    text += f"\n{threads}"
                if files:
                    text, files = materials.with_section(
                        text, files, self._files_folder(task),
                        [(f"the answer by {answer.author}", str(answer.id), answer.text)])
                clearance = self.gate.clear(task, "answer", text, authors=[answer.author, *talkers, *writers,
                                                                           *(m.attachment.author for m in files)],
                                            resume_state="needs_input", files=materials.screen_files(files))
                if clearance is None or not self.workspace.followup_ready(task):
                    continue
                self.publish_files(task, files)
                # The engine dedups by message id: the comment's id escaped (unchanged for YouTrack's), and the
                # plain retry after a `:`, which an escaped id never contains.
                comment = key_part(answer.id, keep_dash=True)
                reply = self.engine.send(task_id=task.task_id, message_id=f"yt-comment-{comment}",
                                         source=self.tracker.engine_source, author=answer.author,
                                         repo=Path(task.repo_path),
                                         text=text, clearance=clearance, answers=task.question_id,
                                         extra_dirs=self.workspace.extra_dirs_file(task))
                if reply.rc == 4 and task.question_id:
                    # The question is no longer open on the engine's side: send it as plain follow-up.
                    reply = self.engine.send(task_id=task.task_id, message_id=f"yt-comment-{comment}:plain",
                                             source=self.tracker.engine_source, author=answer.author,
                                             repo=Path(task.repo_path),
                                             text=text, clearance=clearance,
                                             extra_dirs=self.workspace.extra_dirs_file(task))
                if self._after_send(task, reply, "answer_sent", untag=c.tags.needs_input, author=answer.author):
                    if new_tags is not None:
                        self._remember_tags(task, new_tags)
                    with self.store.transaction():  # the answer used and its reaction, together or not at all
                        if hasattr(self.store, "consume_signal"):
                            sig_id, at = ticket_signal(answer.id), self.now().isoformat()
                            # One the classifier ruled out, edited since to mention the bot, is the answer after all.
                            self.store.reopen_signal(sig_id, UNADDRESSED, answer.text, at)
                            self.store.consume_signal(sig_id, task.task_id, "ticket", answer.author, answer.text, at,
                                                      "answer")
                        if eyes:
                            self.taken(task, answer.id)
                    self.retry_pending()  # takes the needs-input tag off now, and puts the 👀, or on a later tick
            except (ServiceError, EngineError, GitError, OSError) as e:  # OSError: a full disk, a file it may not write
                self.events.emit("reconcile_failed", task_id=task.task_id, reason=str(e))

    def _answer(self, task: Task, replies: list[Comment], comments: list[Comment]) -> tuple[Comment | None, bool]:
        """The answer among the replies to the question, oldest first, and whether it gets the bot's 👀.

        With the relevance classifier off it is the first reply, without the reaction. With it on it is the first
        reply the classifier does not rule out. One that mentions the bot or has only files is not asked about and
        gets the reaction, as does one the classifier takes for the answer or is not sure about. One it is sure is
        not the answer is recorded, marked UNADDRESSED, as a round shows a ticket comment, and never asked about
        again: it is not the answer while the classifier is on, even after it was switched off and on again since,
        and never comes up as a request in a review round later (ReviewLoop). It goes with the answer as context
        (ReviewLoop.unaddressed). Any other written before the classifier was switched on, or one it gave no answer on
        (it is not asked again in this tick then), is the answer as with it off, without the reaction.

        With the classifier on, the reply taken is kept with the question, with whether it gets the reaction, however
        it was taken, as open_threads keeps what it read. The answer is read again on every tick until the engine
        takes it (the workspace, the security screen or the engine may hold it back, and a crash may come between the
        engine taking it and the runner recording that), and a later word of the classifier, which may differ for the
        same reply, must never make another reply the answer. The one kept is the answer while it is still among the
        replies; one deleted since leaves the choice to be made again. A reply is not asked about while another task
        holds the workspace: it stands for the answer then, as with the classifier off, nothing goes before a later
        tick, and nothing is kept."""
        addressing = self.addressing
        if not addressing.on():
            return next(iter(replies), None), False
        # By when the question was posted: a review's spec_conflict question keeps its id in a later attempt.
        key = f"{task.task_id}:answer-of:{task.question_at_ms or key_part(task.question_id or '', keep_dash=True)}"
        kept = self.store.action(key)
        if kept:
            data = json.loads(kept[1] or "{}")
            answer = next((x for x in replies if str(x.id) == str(data.get("comment"))), None)
            if answer:
                return answer, bool(data.get("eyes"))
        for x in replies:
            if addressing.mentions_tracker_bot(x.text) or not x.text.strip():
                return self._keep_answer(task, key, x, eyes=True)
            sig_id = ticket_signal(x.id)
            recorded = self.store.signal(sig_id)
            if recorded and recorded.batch_id == UNADDRESSED:
                continue  # people talking to each other, decided on an earlier tick
            if x.created <= addressing.since_ms:
                return self._keep_answer(task, key, x, eyes=False)
            if self.workspace.waits(task):
                return x, False
            if not addressing.asks():
                return self._keep_answer(task, key, x, eyes=False)
            said = addressing.read(ticket_item("answer", task, x, comments, self.cfg.tracker.bot_user),
                                   {"url": self.tracker.issue_url(task.task_id), "comment": x.id}, sig_id, "ticket",
                                   ticket_text(x), self.now().isoformat())
            if said == NOT:
                continue
            return self._keep_answer(task, key, x, eyes=said != AS_OFF)
        return None, False

    def _keep_answer(self, task: Task, key: str, answer: Comment, eyes: bool) -> tuple[Comment, bool]:
        """The reply taken for the answer, kept under `key` until the engine has it (_answer)."""
        payload = json.dumps({"comment": answer.id, "eyes": eyes})
        with self.store.transaction():
            self.store.action_intent(key, task.task_id, "answer_of", payload)
            self.store.action_done(key, payload)
        return answer, eyes

    # -- picking a failed task up again ---------------------------------------------------------

    def check_continue(self) -> None:
        """A `/continue` comment from an allowed person after a failure, after people closed every MR of the task,
        or after the answer to a research ticket (a follow-up question): recorded, sent by send_continue()."""
        c = self.cfg.tracker
        window = self.cfg.limits.continue_window
        for task in [*self.store.tasks("failed", "stopped"), *(t for t in self.store.tasks("done") if t.research)]:
            # A task stopped because its ticket was moved on by hand has no `failed_at_ms`: the review stopped there.
            since = task.published_at_ms if task.state == "done" else task.failed_at_ms
            if not since or not task.branch:
                continue  # failed before any work existed (no repositories), or before this was possible
            if self.now() - datetime.fromtimestamp(since / 1000, UTC) > window:
                continue
            try:
                comments = self.tracker.comments(task.issue_db_id)
            except ServiceError as e:
                self.events.emit("reconcile_failed", task_id=task.task_id, reason=str(e))
                return
            for x in comments:
                if x.created < since or x.author == c.bot_user or x.author not in c.allowed_users:
                    continue
                if not x.text.strip().lower().startswith(CONTINUE):
                    continue
                key = f"{task.task_id}:continue:{key_part(x.id, keep_dash=True)}"
                if self.store.action(key):
                    continue  # this one was handled (or is waiting to be)
                with self.store.transaction():
                    self.store.action_intent(key, task.task_id, "continue", json.dumps(
                        {"comment": x.id, "author": x.author, "created": x.created,
                         "text": x.text.strip()[len(CONTINUE):].strip()}))
                    self.taken(task, x.id)
                self.events.emit("continue_requested", task_id=task.task_id, author=x.author, comment=x.id)
                if stop := self.stop_after(task, comments, x.created):
                    # A `/stop` written after it, read in the same poll: the `/continue` is called off before it is
                    # sent, as it would be had the polls fallen between them (stops.py).
                    self._record_stop(self.store.task(task.task_id), stop, unsent=True)
                self.retry_pending()
                break  # one request per failure: the next failure sets a new boundary

    def send_continue(self) -> None:
        """Hand a recorded `/continue` to Bulava as the next attempt of the same task."""
        for key, task_id, payload in self.store.pending_continues():
            task = self.store.task(task_id)
            data = json.loads(payload or "{}")
            if task and task.state == "security_hold":
                continue  # the request itself waits for a security reviewer
            if not task or not self._continuable(task):
                self.store.action_done(key, "stale")  # it moved on by another way meanwhile
                continue
            if self.workspace.waits(task):
                return  # the workspace is shared: wait until the running task is over
            try:
                self._send_continue(task, key, data)
            except (ServiceError, EngineError, GitError, OSError) as e:  # OSError: a full disk, a file it may not write
                self.events.emit("reconcile_failed", task_id=task.task_id, reason=str(e))
            return  # one at a time

    @staticmethod
    def _continuable(task: Task) -> bool:
        # A task stops with `failed_at_ms` only when people closed every MR (stop_closed).
        return task.state == "failed" or (task.state == "stopped" and bool(task.failed_at_ms)) \
            or (task.research and task.state == "done")

    def _send_continue(self, task: Task, key: str, data: dict) -> None:
        if self.workspace.waits(task):
            return  # before either way below: both switch the workspace
        if self.engine.show(task.task_id) is None:
            # Bulava never had it (the start was refused) or lost it: start it again from the ticket,
            # on the same branches, which keep whatever was committed on them.
            self._resumed(task, key, data, state="claimed", attempt="new")
            self.reconcile()
            return
        if not self.workspace.followup_ready(task):
            return  # the request stays pending
        # A research ticket's `/continue` is its next run, with an answer file of its own (_new_research_run).
        answer = self.answer_file(task, self.research_run(task) + 1) if task.research else None
        if task.state == "done":
            text = (f"{data['author']} has a follow-up to your answer on the ticket. Answer it the same way: the "
                    f"full answer in `{answer}`, then the outcome succeeded_research. Commit nothing.")
        elif task.state == "stopped" and (who := stopped_by(task.reason)):
            text = (f"{data['author']} asked you to continue this task. It had stopped because {who} stopped it with "
                    "/stop on the ticket: read the ticket for why, then pick it up from where the work stands and "
                    "finish it.")
        elif task.state == "stopped":
            text = (f"{data['author']} asked you to continue this task. It had stopped because people closed every "
                    "merge request of it without merging any: read on the MRs and the ticket why, then pick it up "
                    "from where the work stands and finish it.")
        else:
            text = (f"{data['author']} asked you to continue this task after it failed ({task.reason}). "
                    f"Pick it up from where the work stands and finish it.")
            if answer:
                text += (f" This run's answer goes to `{answer}`, whatever an earlier run wrote elsewhere; then "
                         "declare the outcome succeeded_research. Commit nothing.")
        asked = Comment(str(data["comment"]), "", data["author"], data.get("created") or 0)
        files = self.ticket_files(task, {asked.id}, [asked])
        if data.get("text"):
            text += f"\n\n{data['text']}"
        tags, new_tags = self._changed_tags(task)
        if tags:
            text += f"\n\n{tags}"
        threads, writers = self.open_threads(task, key)
        if threads:
            text += f"\n{threads}"
        if files:
            text, files = materials.with_section(
                text, files, self._files_folder(task),
                [(f"the request by {data['author']}", asked.id, data.get("text") or "")])
        if data.get("text") or files or tags or threads:
            clearance = self.gate.clear(task, "continue", text, authors=[data["author"], *writers,
                                                                         *(m.attachment.author for m in files)],
                                        resume_state=task.state, ref=key, files=materials.screen_files(files))
            if clearance is None:
                return
        else:
            clearance = trusted(text)  # a bare `/continue`: only the runner's words
        self.publish_files(task, files)
        reply = self.engine.send(task_id=task.task_id, message_id=f"yt-continue-{data['comment']}",
                                 source=self.tracker.engine_source, author=data["author"], repo=Path(task.repo_path),
                                 text=text, clearance=clearance, extra_dirs=self.workspace.extra_dirs_file(task))
        if reply.accepted:  # dispatched, or a duplicate of what Bulava took before a crash
            if new_tags is not None:
                self._remember_tags(task, new_tags)
            self._resumed(task, key, data, state="dispatched", attempt=reply.data.get("attempt"))
        elif reply.rc == 6:
            self.events.emit("send_busy", task_id=task.task_id, reason=reply.why())
        elif reply.rc == 2:
            self._resumed(task, key, data, state="claimed", attempt="new")
            self.reconcile()
        else:
            self.store.action_done(key, "refused")
            self.comment_once(task, f"continue-refused:{key_part(data['comment'], keep_dash=True)}",
                              f"{self.tracker.mention(data['author'])}, the execution engine did not accept the "
                              f"request to continue: {reply.why()}.")

    def _resumed(self, task: Task, key: str, data: dict, state: str, attempt) -> None:
        """The task runs again: a person's request overrides the review and CI budgets it ran out of."""
        c = self.cfg.tracker
        tag = c.tags.failed
        with self.store.transaction():
            # An older pending "add agent-failed" must not put the tag back after it is taken off.
            for k, tid, kind, p in self.store.pending_actions():
                if tid == task.task_id and kind == "tag" and json.loads(p or "{}").get("tag") == tag:
                    self.store.action_done(k, "superseded")
            # What the ticket said up to the `/continue` is in the request or behind it: only later comments
            # go to the agent as review once the work is published again.
            # A `/stop` from before this `/continue` is not for the run it starts (stops.py).
            asked_at = data.get("created") or int(self.now().timestamp() * 1000)
            self.store.update_task(task.task_id, state=state, reason=None, failed_at_ms=None,
                                   attempt_started=self.now().isoformat(), review_rounds=0, ci_attempts=0,
                                   review_answers=0, published_at_ms=asked_at, stop_after_ms=asked_at)
            if hasattr(self.store, "signals"):
                self.store.drop_signals([sg.id for sg in self.store.signals(task.task_id, unbatched=True)
                                         if sg.kind in ("ticket", "code_review")], "continue")
            self.store.action_done(key, json.dumps({"attempt": attempt}))
            cid = key_part(data["comment"], keep_dash=True)
            self._new_research_run(task, cid)
            self.store.action_intent(f"{task.task_id}:untag:{tag}:{cid}", task.task_id, "untag",
                                     json.dumps({"tag": tag}))
            self.store.action_intent(f"{task.task_id}:state:continue:{cid}", task.task_id, "state", json.dumps(
                {"state": c.states.in_progress, "while": ["claimed", "dispatched"]}))
            self.store.action_intent(f"{task.task_id}:comment:continue:{cid}", task.task_id, "comment",
                                     json.dumps({"kind": f"continue:{cid}", "text": (
                                         f"The agent is picking this up again, as {data['author']} asked."
                                         if state == "dispatched" else
                                         f"The agent is starting this again from the ticket, as {data['author']} "
                                         "asked; its branches and commits are kept.")}))
        self.events.emit("task_continued", task_id=task.task_id, author=data["author"], attempt=attempt,
                         fresh=state == "claimed")
        self.retry_pending()

    def _continues_waiting(self) -> bool:
        """A `/continue` ready to go; one held for a security reviewer does not keep new tickets waiting."""
        return any((t := self.store.task(task_id)) and t.state != "security_hold"
                   for _, task_id, _ in self.store.pending_continues())

    def _closed_on_no_change(self, task: Task) -> bool:
        """A person closed the ticket while it held the agent's no-change conclusion: they accepted it. Closed is what
        the tracker itself says (YouTrack's `resolved`), never a guess from the state's name: a ticket moved to another
        open state, or with no state, still waits and a reply still takes the work on. The task is done, without a
        failure, and the needs-input tag comes off (journaled with the state, so a tracker outage leaves it to
        retry_pending()). A comment on a ticket that is closed is not sent to the agent: closing is the decision."""
        c = self.cfg.tracker
        issue = self.tracker.issue(task.task_id)
        if not issue.closed:
            return False
        where = f" (\"{issue.state}\")" if issue.state else ""
        with self.store.transaction():
            self.store.update_task(task.task_id, state="done", question_id=None, question_at_ms=None,
                                   reason=f"no code changes: a person closed the ticket{where}")
            self.store.action_intent(f"{task.task_id}:untag:{c.tags.needs_input}:closed:{task.question_at_ms}",
                                     task.task_id, "untag", json.dumps({"tag": c.tags.needs_input}))
        self.events.emit("task_done", task_id=task.task_id, reason="no change accepted", state=issue.state)
        self.retry_pending()
        return True

    def _unanswered(self, task: Task) -> None:
        """No answer yet: a reminder after needs_input_reminder, Failed after needs_input_fail_after. The agent's
        no-change conclusion never fails: it waits for the ticket to be closed or for a reply, with one reminder."""
        if not task.question_at_ms:
            return
        asked = datetime.fromtimestamp(task.question_at_ms / 1000, UTC)
        waited = self.now() - asked
        lim = self.cfg.limits
        if task.no_change_asked:
            if waited > lim.needs_input_reminder:
                self.comment_once(task, f"reminder:{task.question_at_ms}",
                                  f"{self.tracker.mention(task.tag_author)}, the agent's conclusion above still waits "
                                  "for your decision: close the ticket if you agree, or reply with what still needs "
                                  "doing.")
            return
        if waited > lim.needs_input_fail_after:
            days = lim.needs_input_fail_after.total_seconds() / 86400
            self.fail(task, f"no answer to the agent's question in {days:g} days")
            return
        if waited > lim.needs_input_reminder:
            self.comment_once(task, f"reminder:{task.question_id or task.question_at_ms}",
                              f"{self.tracker.mention(task.tag_author)}, the agent is still waiting for an answer to "
                              "the question above. "
                              f"Without one the task will be closed as failed in "
                              f"{(lim.needs_input_fail_after - waited).days + 1} days.")

    def notice_rejected(self, issue_db_id: str, key: str, author: str, activity_id: str) -> None:
        """Tag set by someone not on the allowlist: said once on the ticket."""
        action = f"{key}:rejected:{key_part(activity_id, keep_dash=True)}"
        if (self.store.action(action) or ("",))[0] == "done":
            return
        marker = f"[arceus:rejected:{key_part(activity_id, keep_dash=True)}]"
        self.store.action_intent(action, key, "rejected")
        if not any(c.author == self.cfg.tracker.bot_user and marker in c.text
                   for c in self.tracker.comments(issue_db_id)):
            tag = self.cfg.tracker.tags.queue
            who = author or "someone the tracker does not name"
            self.tracker.add_comment(issue_db_id, f"The `{tag}` tag was set by {who}, but only people on the project's "
                                             f"list can start the agent. The ticket was not taken. To start it, the "
                                             f"tag has to be set by someone on the list.\n\n{marker}")
        self.store.action_done(action)

    # -- publishing the reviewed commit ---------------------------------------------------------
