"""A reviewed merge request after the review: an approval that newer commits outlived is taken back, and a merge of
commits no review passed, or over the review's blockers, is said on the ticket once."""

from __future__ import annotations

import json

from arceus_runner.db import REVIEW_UNDER_WAY, ReviewRequest, Task
from arceus_runner.http import ServiceError
from arceus_runner.integrations import MRStatus
from arceus_runner.verdict import _fit_only


class MergeWatch:
    """ReviewAgent's watch over the merge requests it reviewed (its delivery, store, host and events)."""

    def approval_outlived(self, task: Task, project_id, iid, st: MRStatus) -> None:
        """The newest finished review approved this MR, and what it approved is no longer what the MR is: new
        commits, another target branch, or a ticket that now asks for something else (its description or files).
        Take the approval back, once, and say so on the MR. GitLab keeps an approval across pushes unless the
        project resets approvals on push, which not every edition offers; the runner's own approval stands for one
        commit, one target and one version of the ticket."""
        if not st.sha or not getattr(self.host, "supports_approval", False):
            return
        done = [r for r in self.store.reviews("done", task_id=task.task_id) if r.result]
        for row in reversed(done):
            mr = next((m for m in json.loads(row.result).get("mrs", [])
                       if str(m["project_id"]) == str(project_id) and str(m["iid"]) == str(iid)), None)
            if mr is None:
                continue
            approval = self._approval(row, task, mr)
            if not (approval and approval["done"]):
                return  # the newest review of this MR gave no approval
            key = f"{self._keys(row, mr)}:outlived"
            act = self.store.action(key)
            if act and act[0] == "done":
                return
            # A revoke begun before a failure or a crash is finished for the reason it began with.
            why = json.loads(act[1])["why"] if act and act[1] else self._outlived_by(row, task, mr, st)
            if not why:
                return
            if not act:
                self.store.action_intent(key, task.task_id, "review-revoke", json.dumps({"why": why}))
            by = approval.get("by") or self.host.reviewer
            # Begun before (act): the approval may be gone already, taken back by that attempt; the note still says so.
            revoked = self.host.revoke(mr["project_id"], mr["iid"]) or (act is not None and by == self.host.reviewer)
            if revoked or by != self.host.reviewer:
                # An approval given by an account the runner no longer approves as (the approver was changed in the
                # config) cannot be taken back by the runner: the note says so and who has to remove it.
                marker = f"<!-- arceus:{row.id}:{mr['label']}:outlived -->"
                signer = {self.host.reviewer, self.cfg.code_host.bot_user}  # the bot posts it when the approver cannot
                head_line = f"It was given for commit `{mr['sha'][:12]}`; {why}."
                text = (f"**Code review: the approval was taken back.** {head_line}" if revoked else
                        f"**Code review: the approval by {by} is out of date.** {head_line} The runner now approves "
                        f"as {self.host.reviewer} and cannot take it back: {by}, remove it on the merge request.")
                if not any(marker in n.body and n.author in signer
                           for n in self.host.notes(mr["project_id"], mr["iid"], mr["url"])):
                    self.host.note_review(mr["project_id"], mr["iid"],
                                          f"{text} Write `{self.rc.command}` on the ticket to review it again.\n\n"
                                          f"{marker}")
                self.events.emit("review_approval_revoked" if revoked else "review_approval_outdated",
                                 task_id=task.task_id, review=row.id, url=mr["url"], reason=why, sha=st.sha, by=by)
            # Outlived even when the code host had already dropped it (a project that resets approvals on push).
            with self.store.transaction():
                tags = self.d.journal_approval_withdrawn(task)
                self.store.action_done(key)
            self.d.apply_tags_on(task, tags)
            return

    def merged_check(self, task: Task, project_id, iid, st: MRStatus) -> None:
        """A merge request the code review judged is merged: if what was merged is not what the review let through
        (the newest finished review asked for changes, or the merge is at commits the review never saw), say so
        on the ticket and in Slack, once per merge request across failures and restarts. A merge request no review
        judged, or one merged at the commit (or the same source diff) the review found ready, is left alone. What
        the merge did against a target branch that moved on is not compared: the check is of the source diff. While a
        review of the ticket is under way nothing is decided: its own result says it was merged meanwhile."""
        key = f"{task.task_id}:merged-check:{project_id}:{iid}"
        act = self.store.action(key)
        if act and act[0] == "done":
            return
        if act and act[1]:  # begun before a failure or a crash: finished for the reason it began with
            begun = json.loads(act[1])
            row, mr, why = self.store.review(begun["review"]), begun["mr"], begun["why"]
        else:
            if self.store.reviews(*REVIEW_UNDER_WAY, task_id=task.task_id):
                return
            row, mr = self._last_judged(task, project_id, iid)
            why = self._merged_unchecked(row, mr, project_id, iid, st) if row else ""
            if not why:
                self.store.action_intent(key, task.task_id, "merged-check")
                self.store.action_done(key, json.dumps({"why": "", "review": row.id if row else None}))
                return
            self.store.action_intent(key, task.task_id, "merged-check",
                                     json.dumps({"review": row.id, "mr": mr, "why": why, "sha": st.sha}))
        # Only blockers the review stood by: an unconfirmed one (people changed what they asked for while it ran, or
        # its run never finished as asked) found nothing anyone should still act on.
        findings = [f for f in (mr.get("verdict") or {}).get("findings", [])
                    if f.get("severity") == "blocker"] if mr["kind"] == "changes" else []
        lines = [f"**Merged without a passing code review.** {mr['url']} ({mr['repo']}) was merged {why}."]
        if findings:
            lines += ["", "What the review found that blocks the merge:",
                      *(f"- {self._finding(f)}" for f in findings[:10])]
        lines += ["", "Decide whether it needs a fix in a follow-up."]
        self.d.comment_once(task, f"merged-unchecked:{project_id}:{iid}", "\n".join(lines))
        self.events.emit("review_merged_unchecked", task_id=task.task_id, review=row.id if row else None,
                         url=mr["url"], repo=mr["repo"], reason=why, sha=st.sha, reviewed=mr["sha"])
        self.store.action_done(key)

    def watch_merges(self) -> None:
        """The merge requests a review judged, of tickets the runner has let go of (moved out of Code Review, for
        instance back to In Progress for the fixes, or a task that ended): each open one is read on the code
        host's poll until it is merged or closed, so a later merge the review did not let through is still
        reported (merged_check). Tickets in Code Review are watched by their own poll; a task under way is left to
        it as well, since it comes back to Code Review before its MRs can be merged by the runner's loop."""
        for task in self.store.tasks("done", "stopped", "failed"):
            for m in self.store.task_mrs(task.task_id):
                if m.state != "opened" or self._last_judged(task, m.project_id, m.iid)[0] is None:
                    continue
                if (act := self.store.action(f"{task.task_id}:merged-check:{m.project_id}:{m.iid}")) \
                        and act[0] == "done":
                    continue
                try:
                    st = self.host.mr_status(m.project_id, m.iid)
                    if st.state == "merged":
                        self.merged_check(task, m.project_id, m.iid, st)
                    if st.state != "opened" and not self.store.reviews(*REVIEW_UNDER_WAY, task_id=task.task_id):
                        self.store.update_mr(task.task_id, m.repo, state=st.state)
                except ServiceError as e:
                    self.events.emit("review_poll_failed", task_id=task.task_id, reason=str(e))

    def _last_judged(self, task: Task, project_id, iid) -> tuple[ReviewRequest | None, dict | None]:
        """The newest finished review that judged this MR, and its entry for it. A review whose MR was merged or
        closed while it ran judged nothing."""
        for row in reversed([r for r in self.store.reviews("done", task_id=task.task_id) if r.result]):
            mr = next((m for m in json.loads(row.result).get("mrs", [])
                       if str(m["project_id"]) == str(project_id) and str(m["iid"]) == str(iid)), None)
            if mr is not None and mr["kind"] != "closed":
                return row, mr
        return None, None

    def _merged_unchecked(self, row: ReviewRequest, mr: dict, project_id, iid, st: MRStatus) -> str:
        """Why the merge is not what the review let through, in words for the ticket, or "" when it is."""
        then = f"commit `{mr['sha'][:12]}`"
        # Findings of fit alone do not hold up a merge: merged as they stood, the people decided.
        asked = mr["kind"] == "changes" and not _fit_only(mr)
        if not st.sha:  # the host does not say what was merged: only a review that asked for changes is news
            return f"although the code review asked for changes at {then}" if asked else ""
        moved = st.sha != mr["sha"]
        if moved:
            same = getattr(self.host, "same_change", None)
            if same is not None and same(project_id, iid, mr["sha"], st.sha) is True:
                moved = False  # rebased: the source diff the review read is the one that was merged
        if asked:
            if moved:
                return (f"after the code review asked for changes at {then}; the commits pushed since (merged at "
                        f"`{st.sha[:12]}`) were never reviewed")
            return f"although the code review asked for changes at {then}, and the code was not changed after it"
        if moved:
            return (f"at `{st.sha[:12]}`, but the code review read {then}; the changes between them were never "
                    "reviewed")
        return ""

    def _outlived_by(self, row: ReviewRequest, task: Task, mr: dict, st: MRStatus) -> str:
        """Why the approval no longer holds, in words for the MR note, or "" while it does."""
        if st.sha != mr["sha"]:
            return f"the merge request now has new commits (head `{st.sha[:12]}`) that nobody reviewed"
        if st.target and mr.get("target") and st.target != mr["target"]:
            return f"the merge request now merges into {st.target}, not {mr['target']}, which the review checked"
        then = json.loads(row.snapshot or "{}").get("ticket", {}).get("requirements")
        if then and self._requirements(task, self.tracker.issue(task.task_id)) != then:
            return "the ticket's description or attached files changed since the review"
        return ""
