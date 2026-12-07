"""The review agent: a person asks for a code review on the ticket, and a separate Bulava task does it.

Off unless `review_agent.enabled`; with it off, nothing here runs and every comment goes where it went
before. With it on, for a ticket whose task has merge requests, or a ticket in Code Review whose merge requests
people wrote:

- **Who it is for.** A comment that starts with `review_agent.command` (`/review`), or that mentions the
  tracker bot first and then says `review` (`@agent-runner review`), is a request to the reviewer. The
  runner tells it apart by those words alone, before any other handler reads the comment: it never goes
  to the agent that wrote the code (review.py, Delivery.check_answers), and nothing else goes to the
  reviewer. A merge request note is never a request; the same words there are not sent to the author
  either. Only people on `allowed_users` may ask, and only while the ticket is in Code Review.
- **A task of its own.** The review is the engine task `<KEY>.review-<n>`, never a follow-up of the
  author's session, so the author does not review itself. It gets the ticket whole (description and
  every comment, oldest first, nothing cut: an overlong text goes to a person through the security
  screen instead) and the open MRs, each repository checked out at the commit the code host has, on a
  local branch `arceus-review/<KEY>-<n>` that is never pushed. Its repositories are not writable for it:
  it may build and run tests, not change the code. It asks nobody anything, and writes its verdict to
  `.arceus/reviews/<KEY>/<id>.json`.
- **Merge requests people wrote.** A request on a ticket in Code Review that the runner never worked on makes it
  a task of kind `review` (Task.people_work): the runner reviews the merge requests the ticket links to (its
  description and people's comments) that are in the code host's scope, each at the head the host has for it
  (also one from a fork), and says which links it did not review and why. Nothing goes to an author: there is
  no agent session behind the code, so there is no fix loop, and the ticket is not in the runner's other
  work (answers, `/continue`, the channel). The runner lets go of it once the ticket leaves Code Review or none
  of its merge requests is open; a later request takes it up again. Given to the agent later (the queue tag,
  To Do), it becomes an ordinary task, its reviews kept.
- **The workspace.** From the switch to the end of the run it holds the shared workspace like a task does
  (db.REVIEW_HOLDS): nothing else changes a branch there, cleanup counts it as the ticket's work. Then the
  runner stashes what the run left, checks every repository out where it was and frees the workspace. A
  crash at any point resumes from the stored state.
- **The runner decides, the model advises.** An MR is approved only when the reviewer found it ready
  (requirements met, build passed, tests passed or fail only as they did on the target branch without the
  change, no blocker, what people see looked at or unchanged, and no finding of fit while the ticket has fix
  rounds left), the code host's CI passed on the reviewed
  commit (`require_green_ci`), the MR still points at that commit and the same target, the ticket is
  still in Code Review with the text the review read, the engine's Codex accepted the reviewer's closing
  report without objections only a person can settle (OUTSIDE_REASON), and the feature is still on. The approver account
  then approves exactly that commit, and the MR gets a note that the review found nothing that has to
  change before merge. When a changed file matches `attention_paths` (the security boundary, secrets) or the
  reviewer named something a person has to decide (its prompt, point 3), it is approved all the
  same, and the note says instead which changes a person has to look at before merge. What only whoever
  deploys it has to know (an environment variable, a runtime upgrade the ticket asked for) is listed in the
  note under its own heading and leaves the outcome as it is. Any other outcome gets a note that says what has to change or why it could not be confirmed,
  and an approval the approver gave before is taken back.
- **The fix loop.** What has to change goes to the author as a round of its own (`fix_rounds` per ticket),
  and once the author has pushed new commits the runner asks for the same review again on them, nobody
  writing anything. A round that changes no code ends the loop: its answer is for a person. Past the
  limit, or with `fix_rounds: 0`, people pass findings on the usual way. A request for commits that
  already have a final review is answered with that review.

Every external step goes through the action journal and carries a marker, so a restart neither loses
the result nor posts it twice.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from arceus_runner import materials
from arceus_runner.merges import MergeWatch
from arceus_runner.review_text import (AUTO_PREFIX, FIX_KIND, REPORT_CRITERIA, ReviewTexts, _auto_of, _when,
                                       attention_matches)
from arceus_runner.run_lifecycle import STEP_ERRORS, changed, past, step_each, write_atomic
from arceus_runner.config import DOC_PATHS, TEST_PATHS, RepoChecks
from arceus_runner.db import ACTIVE_STATES, REVIEW_APPROVED, REVIEW_UNDER_WAY, ReviewRequest, ReviewStore, Task
from arceus_runner.texts import ProjectNotesError, is_stop
from arceus_runner.engine import ReportReview
from arceus_runner.gitops import HOME_BRANCH, restore_workspace
from arceus_runner.http import AuthError, NotFound, ServiceError
from arceus_runner.integrations import Approval, Comment, Issue, IssueDetails, MRStatus, Note, key_part
from arceus_runner.screening import is_decision, trusted
from arceus_runner.times import parse_time
from arceus_runner.verdict import (
    _fit_key,
    _fit_only,
    _in_change,
    _judged,
    _paths,
    _PLACE,
    _plain,
    _quoted,
    _said,
    _ticks,
    load_verdict,
    NO_UI,
)

REVIEWS_DIR = Path(".arceus") / "reviews"
BRANCH_PREFIX = "arceus-review/"
# A ticket may ask for a review while its task waits on people: the MRs are open, nobody works on them.
REVIEWABLE = ("code_review", "needs_input", "failed")
# A review with one of these outcomes stands for the commits it read: asking again for them gets it back.
FINAL = ("approved", "attention", "changes")
# "attention" is an approval that also asks a person to look at named changes; "ready" is one that was refused.
ORDER = ("changes", "unverified", "ready", "attention", "approved")  # the overall outcome is the first one found
RESUME = "The session was interrupted (a reboot or a crash). Continue the review from where you stopped."
UNBACKED = ("the reviewer asks for changes without naming, for each, the requirement it breaks and how ordinary use "
            "reaches it, so a person decides whether they are needed")
REPORT_ROUNDS = 5
# On a server Codex checks the reviewer's closing report by REPORT_CRITERIA (the engine's report review, at its own
# round limit). When it still disputes the report at that limit, the run ends `failed`/`needs-user` (`--report-at-limit
# ask`) and nothing in it can be approved. The
# reviewer gets the objections back this many times before the review is settled as it stands: a report fixed, or a
# verdict changed, that Codex then passes counts like any other; one it still disputes is never approved.
REPORT_REPAIRS = 1
MAX_OBJECTIONS = 6000
REPORT_RETURNED = (
    "Codex checked your closing report against the code and your logs and did not accept it. Its objections are "
    "below. Answer each one: correct the report where it is wrong or unsupported; when an objection shows that your "
    "verdict itself is wrong (a requirement not met, a test that does not pass, a defect), change the verdict file "
    "too. State only what you verified, each claim with its evidence, and for anything you ran that changed data or "
    "state, where it ran. Then finish with the outcome succeeded_research again.\n\n"
    "## Codex's objections\n\n")
_REPORT_FAIL = re.compile(r"^\s*VERDICT:\s*FAIL\b", re.MULTILINE)
UNSEEN = "it changes what people see, and the reviewer could not look at it"
# Codex accepted the closing report with objections no edit of it can meet (texts.outside_notes): nothing is approved
# on it, and the objections are the reason.
OUTSIDE_REASON = ("its closing report was accepted with objections only a person can settle (a new run, an "
                  "access the review did not have, or something already done to be undone): ")
# How the runner judges a verdict. A final review stands for its commits only under the rules it was judged by: after
# a change of them (2: tests that failed before the change no longer stop it; 3: each repository's build and tests are
# judged by its own review_agent.repos; 5: a change people see is not approved unseen, and "fit" findings go back to
# the author), the same commits may be reviewed again.
RULES = 5
_WORD = re.compile(r"[\w-]")
_REVIEW_WORD = re.compile(r"(?:code[ -]?)?review\b", re.IGNORECASE)
# A link to a merge request (GitLab), a pull request (GitHub, Gitea) or a Bitbucket one, wherever it points.
_MR_LINK = re.compile(r"https?://[^\s<>()\[\]{}\"'`|]+?/(?:merge_requests|pull|pull-requests)/\d+", re.IGNORECASE)




def parse_request(text: str, command: str, mention: str | None) -> str | None:
    """What a comment asks of the reviewer, or None when it is not a request to the reviewer.

    `/review …` at the start; or the bot mentioned first, then `/review` or the word `review`
    (`@agent-runner review, mostly the migration`). What follows is the request's own text.
    """
    s = text.strip()
    if mention and s[:len(mention)].lower() == mention.lower() and not _WORD.match(s[len(mention):len(mention) + 1]):
        rest = s[len(mention):].lstrip(" \t,:")
        word = _REVIEW_WORD.match(rest)
        if word:
            return rest[word.end():].lstrip(" \t,:.").strip()
        s = rest
    if s[:len(command)].lower() == command and not _WORD.match(s[len(command):len(command) + 1]):
        return s[len(command):].lstrip(" \t,:.").strip()
    return None


FIX_SIGNAL = "fix-"


def _fix_signal(row) -> str:
    return f"{FIX_SIGNAL}{row.id}"








def _digest(issue: IssueDetails) -> str:
    return hashlib.sha256(f"{issue.summary}\n{issue.description}".encode()).hexdigest()




class ReviewAgent(ReviewTexts, MergeWatch):
    def __init__(self, delivery):
        self.d = delivery
        self.cfg = delivery.cfg
        self.rc = delivery.cfg.review_agent
        self.store: ReviewStore = delivery.store
        self.events = delivery.events
        self.host = delivery.host
        self.tracker = delivery.tracker
        self._waiting: dict[str, tuple] = {}
        self._held_back: dict[str, str] = {}  # review id: why its findings did not go to the author
        self._read: dict[str, int] = {}  # ticket people worked on: when it had changed as its comments were read

    @property
    def enabled(self) -> bool:
        return self.rc.enabled

    # -- who a comment is for --------------------------------------------------------------------

    def request(self, text: str) -> str | None:
        """A ticket comment's request to the reviewer, or None (not one, or the feature is off)."""
        if not self.enabled:
            return None
        return parse_request(text, self.rc.command, self.tracker.mention(self.cfg.tracker.bot_user))

    def claims(self, task_id: str, comment: Comment) -> bool:
        """The comment is the reviewer's: a request now, or one recorded while the feature was on."""
        return self.request(comment.text) is not None or self.store.review_of_comment(task_id, comment.id) is not None

    def is_mr_command(self, text: str) -> bool:
        """The review command written on a merge request: not a request (only the ticket starts a review),
        and not something for the author either."""
        return self.enabled and parse_request(text, self.rc.command, f"@{self.cfg.code_host.bot_user}") is not None

    # -- the workspace ----------------------------------------------------------------------------

    def holding(self) -> Task | None:
        """The ticket whose review holds the shared workspace now, if any."""
        row = self.store.review_holding()
        return self.store.task(row.task_id) if row else None

    def waiting(self) -> bool:
        """A request waits for the workspace: it goes before new tickets. One held for a security reviewer
        does not keep them waiting."""
        return any((t := self.store.task(r.task_id)) and t.state != "security_hold" for r in self.store.reviews("pending"))

    def _branch(self, row: ReviewRequest) -> str:
        return f"{BRANCH_PREFIX}{row.task_id}-{row.n}"

    def _ticket_comments(self, task: Task) -> list[Comment]:
        """The ticket's comments as the reviewer reads them: without the security screen's own exchange (the
        runner's hold notice, a reviewer's decision, the release), so a request a reviewer released is the
        same text when it is screened again, and is let through instead of held once more; and without `/stop`
        commands, which are the runner's (stops.py)."""
        bot = self.cfg.tracker.bot_user
        return [x for x in self.tracker.comments(task.issue_db_id)
                if not is_decision(x.text) and not is_stop(x.text)
                and not (x.author == bot and "[arceus:security" in x.text)]

    def _mr_comments(self, mrs: list[dict]) -> list[tuple[str, Note]]:
        """What people wrote on the merge requests under review, oldest first, with each one's repository: a decision
        made there narrows the ticket as much as one on the ticket. The runner's notes and the review's are left out."""
        ours = {self.cfg.code_host.bot_user, self.host.reviewer}
        said = [(m["repo"], n) for m in mrs for n in self.host.notes(m["project_id"], m["iid"], m["url"])
                if not n.system and n.author not in ours and n.body.strip()]
        return sorted(said, key=lambda x: x[1].created_at)

    def _context(self, task: Task, issue: IssueDetails) -> str:
        """What people asked for, as one digest: the summary, the description and every comment people wrote
        (by id, author and text, so an edit or a deletion counts), the requests to the reviewer left out."""
        bot = self.cfg.tracker.bot_user
        people = [[str(x.id), x.author, x.text] for x in self._ticket_comments(task)
                  if x.author != bot and self.request(x.text) is None]
        # The files people attached count too: a mockup replaced or removed is a changed requirement.
        files = [[a.id, a.name, a.size, a.created, a.comment_id] for a in self._attachments(task) if a.author != bot]
        return hashlib.sha256(json.dumps([_digest(issue), people, *([files] if files else [])]).encode()).hexdigest()

    def _requirements(self, task: Task, issue: IssueDetails) -> str:
        """What the ticket asks for, without the conversation: the summary, the description and the files people
        attached. An approval outlives a comment ("merged, thanks"), not a change of these."""
        bot = self.cfg.tracker.bot_user
        files = [[a.id, a.name, a.size, a.created, a.comment_id] for a in self._attachments(task) if a.author != bot]
        return hashlib.sha256(json.dumps([_digest(issue), files]).encode()).hexdigest()

    def _attachments(self, task: Task) -> list:
        return self.tracker.attachments(task.issue_db_id) if getattr(self.tracker, "reads_attachments", False) else []

    def _files(self, task: Task, comments: list[Comment]) -> list[materials.Material]:
        """The ticket's files for the reviewer, as the author got them at the start."""
        bot = self.cfg.tracker.bot_user
        return self.d.ticket_files(task, None, [x for x in comments if x.author != bot])

    def _ticket_problem(self, task: Task, snap: dict) -> str | None:
        """Why the ticket no longer backs the review's verdict, or None."""
        c = self.cfg.tracker
        issue = self.tracker.issue(task.task_id)
        if issue.state != c.states.code_review:
            return f"the ticket is no longer in {c.states.code_review} (it is in {issue.state or 'no state'})"
        return self._context_problem(task, snap, issue)

    def _context_problem(self, task: Task, snap: dict, issue: IssueDetails | None = None) -> str | None:
        """What people asked for changed while the review ran, so its verdict answers an older question; or None."""
        issue = issue or self.tracker.issue(task.task_id)
        if self._context(task, issue) != snap["ticket"]["context"]:
            return "the ticket's description or comments changed while the review ran"
        if "mr_comments" in snap and _said(self._mr_comments(snap["mrs"])) != snap["mr_comments"]:
            return "people commented on the merge requests while the review ran"
        return None

    def _verdict_file(self, row: ReviewRequest) -> Path:
        return self.cfg.paths.workspace.resolve() / REVIEWS_DIR / row.task_id / f"{row.id}.json"

    def _extra_dirs(self, row: ReviewRequest) -> Path:
        return self.cfg.paths.db.parent / "tasks" / row.id / "extra-dirs.txt"

    def _report_review(self, row: ReviewRequest) -> ReportReview:
        """How the engine's Codex reviews the closing report: by REPORT_CRITERIA, and still disputed at the last
        round, `ask` (failed / needs-user), so that nothing it disputes is approved (_return_report). The criteria
        go beside the extra directories, outside the workspace; the engine copies them when it takes the task."""
        path = self._extra_dirs(row).parent / "report-criteria.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, REPORT_CRITERIA)
        return ReportReview(rounds=REPORT_ROUNDS, criteria=path, at_limit="ask")

    def _note_waiting(self, row: ReviewRequest, reason: str, **fields) -> None:
        if changed(self._waiting, row.id, reason, fields):
            self.events.emit("review_waits", task_id=row.task_id, review=row.id, reason=reason, **fields)

    # -- requests (the tracker's poll) ------------------------------------------------------------

    def check_requests(self) -> None:
        if not self.enabled:
            return
        c = self.cfg.tracker
        # A task the author is fixing is read too: a request written meanwhile is answered now (the ticket is
        # not in Code Review), not left lying until the task comes back and then run on other commits.
        for task in self.store.tasks(*REVIEWABLE, *ACTIVE_STATES):
            if task.people_work:
                continue  # read below, with the other tickets in Code Review
            if not self.store.task_mrs(task.task_id):
                continue  # the runner opened no merge request for this ticket: nothing of its own to review
            if task.state == "failed" and not (task.failed_at_ms and self.d.now() - datetime.fromtimestamp(
                    task.failed_at_ms / 1000, UTC) <= self.cfg.limits.continue_window):
                continue
            try:
                comments = self.tracker.comments(task.issue_db_id)
                for x in comments:
                    if x.author == c.bot_user or x.created < (task.published_at_ms or 0):
                        continue
                    asked = self.request(x.text)
                    if asked is None or self.store.review_of_comment(task.task_id, x.id):
                        continue
                    if self.store.signal(f"yt-{x.id}"):
                        continue  # read as an ordinary comment before the reviewer was switched on
                    self._record(task, x, asked)
                self._review_again(task)  # after people's requests: one of theirs reviews the new commits instead
            except ServiceError as e:
                self.events.emit("reconcile_failed", task_id=task.task_id, reason=str(e))
                return
        self._people_requests()

    def _people_requests(self) -> None:
        """Requests on tickets in Code Review the runner did not work on: people wrote their merge requests. A
        ticket's comments are read only when it changed since they were last read (and once after a start). A
        request older than `limits.continue_window` is left alone: a person has answered it by now."""
        find = getattr(self.tracker, "in_state", None)
        if find is None or getattr(self.host, "mr_link", None) is None:
            return  # the tracker cannot list a state, or the host cannot read a link: only the runner's own MRs
        c = self.cfg.tracker
        oldest = int((self.d.now() - self.cfg.limits.continue_window).timestamp() * 1000)
        try:
            for issue in find(c.states.code_review):
                task = self.store.task(issue.key)
                if task is not None and not task.people_work:
                    continue  # the runner's own ticket: read above, with its task
                if self._read.get(issue.key) == issue.updated:
                    continue
                for x in self.tracker.comments(issue.db_id):
                    if x.author == c.bot_user or x.created < oldest:
                        continue
                    asked = self.request(x.text)
                    if asked is None or (task and self.store.review_of_comment(task.task_id, x.id)):
                        continue
                    task = self._people_task(issue, task, x)
                    self._record(task, x, asked)
                self._read[issue.key] = issue.updated
        except ServiceError as e:
            self.events.emit("reconcile_failed", task_id=None, reason=str(e))

    def _people_task(self, issue: Issue, task: Task | None, x: Comment) -> Task:
        """The `review` task of a ticket people worked on: made at its first request, taken up again by a later one."""
        if task is None:
            task = self.store.create_task(
                task_id=issue.key, issue_db_id=issue.db_id, state="code_review", summary=issue.summary[:300],
                tag_author=x.author, repo="", repo_path=str(self.cfg.paths.workspace), branch="", base_branch="",
                question_id=None, question_at_ms=None, reason=None, mr_urls="[]", attempt_started=None,
                extra_repos="[]", kind="review")
            self.events.emit("review_ticket_watched", task_id=task.task_id, author=x.author)
        elif task.state == "done":
            task = self.store.update_task(task.task_id, state="code_review", reason=None)
            self.events.emit("review_ticket_watched", task_id=task.task_id, author=x.author, again=True)
        return task

    def watch(self, task: Task) -> None:
        """A ticket whose merge requests people wrote, on the code host's poll: an approval that no longer holds is
        taken back, a merge the review did not let through is reported, and the runner lets go of the ticket once no review of it is under way and it has left Code
        Review or none of its merge requests is open."""
        opened = False
        merged = []
        for m in self.store.task_mrs(task.task_id):
            st = self.host.mr_status(m.project_id, m.iid)
            if st.state != m.state:
                self.store.update_mr(task.task_id, m.repo, state=st.state)
            if st.state == "opened":
                opened = True
                self.approval_outlived(task, m.project_id, m.iid, st)
            elif st.state == "merged":
                merged.append(m)
                self.merged_check(task, m.project_id, m.iid, st)
        if self.store.reviews(*REVIEW_UNDER_WAY, task_id=task.task_id):
            return
        state = self.tracker.issue(task.task_id).state
        in_review = state == self.cfg.tracker.states.code_review
        if opened and in_review:
            return
        why = "no merge request of it is open" if in_review else f"the ticket is in {state or 'no state'}"
        keys = []
        with self.store.transaction():
            self.store.update_task(task.task_id, state="done", reason=why)
            if in_review and merged and len(merged) == len(self.store.task_mrs(task.task_id)):
                # Every MR merged while the ticket waited in Code Review: tracker.tags_on.merged, as for the agent's
                # own work (the runner never moves a ticket people worked on). One closed without merge, or a ticket
                # a person moved on, gets none. The merged MRs tell a later round of the same ticket from this one.
                keys = self.d.journal_tags_on(task, "merged", "-".join(
                    f"{key_part(m.project_id)}.{key_part(m.iid)}" for m in sorted(merged, key=lambda m: m.repo)))
        self.events.emit("review_ticket_released", task_id=task.task_id, reason=why)
        self.d.apply_tags_on(task, keys)

    def _people_mrs(self, task: Task, issue: IssueDetails, comments: list[Comment]) -> list[dict]:
        """The merge requests a ticket people worked on links to, kept as its task's; the links that are not
        reviewed come back with why. The description and people's comments count, the runner's own do not."""
        bot = self.cfg.tracker.bot_user
        group = self.d.workspace.group()
        found: dict[str, tuple] = {}  # repository: (its Repo, the MR's number, the link, the MR's state)
        skipped: list[dict] = []
        texts = [issue.description, *(x.text for x in comments if x.author != bot)]
        for url in dict.fromkeys(_MR_LINK.findall("\n".join(texts))):
            hit = self.host.mr_link(url, group)
            if hit is None:
                skipped.append({"url": url, "why": f"it is not a merge request of the {self.host.label} "
                                                   f"{self.host.scope_kind} {self.host.scope}"})
                continue
            repo, iid = hit
            try:
                st = self.host.mr_status(repo.id, iid)
            except (NotFound, AuthError):
                skipped.append({"url": url, "why": f"{self.host.label} does not show it to the bot (deleted, or no "
                                                   "access)"})
                continue
            mr = (repo, iid, url, st.state)
            other = found.get(repo.relative_path)
            if other and str(other[1]) != str(iid):
                # One head per repository can be checked out at a time: the first open one is reviewed.
                keep, drop = (mr, other) if other[3] != "opened" and st.state == "opened" else (other, mr)
                found[repo.relative_path] = keep
                if drop[3] == "opened":
                    skipped.append({"url": drop[2], "why": f"{keep[2]} in the same repository is reviewed this "
                                                           "time; ask again once that one is merged or closed"})
                continue
            found[repo.relative_path] = mr
        with self.store.transaction():
            self.store.drop_mrs(task.task_id, keep=set(found))
            for path, (repo, iid, url, _) in found.items():
                # Nothing of it was pushed by the runner: no published commit.
                self.store.upsert_mr(task.task_id, path, repo.id, iid, url, "")
        return skipped

    def _record(self, task: Task, x: Comment, asked: str) -> None:
        c = self.cfg.tracker
        who = self.tracker.mention(x.author)
        refusal = None
        if x.author not in c.allowed_users:
            refusal = ("not_allowed", f"{who}, only people on the project's list can ask for a code review; "
                                      "none was started.")
        # Only reviews that were taken count against the limit: a refused request (someone off the list, a ticket
        # outside Code Review, a held text rejected) started nothing and must not use up the ticket's reviews.
        elif sum(r.state != "refused" for r in self.store.reviews(task_id=task.task_id)) >= self.rc.max_per_ticket:
            refusal = ("limit", f"{who}, this ticket has had all the code reviews it may have "
                                f"({self.rc.max_per_ticket}); none was started. A person reviews it from here.")
        elif self.store.reviews("pending", "preparing", "running", "restoring", "publishing", task_id=task.task_id):
            refusal = ("busy", f"{who}, a code review of this ticket is already under way; its result will be "
                               "posted here.")
        else:
            state = self.tracker.issue(task.task_id).state
            if state != c.states.code_review:
                refusal = ("not_in_code_review", f"{who}, a code review starts only while the ticket is in "
                                                 f"{c.states.code_review}; it is in {state or 'no state'}. "
                                                 f"Move it there and write `{self.rc.command}` again.")
        if refusal is None:
            with self.store.transaction():
                row = self.store.add_review(task.task_id, x.id, x.author, x.created, asked)
                if row:
                    self.d.taken(task, x.id)
            if row:
                self.events.emit("review_requested", task_id=task.task_id, review=row.id, author=x.author)
                self.d.retry_pending()
            return
        with self.store.transaction():
            row = self.store.add_review(task.task_id, x.id, x.author, x.created, asked, state="refused",
                                        outcome="refused", reason=refusal[0])
            if row:
                self._comment_intent(task, f"review:{row.id}", refusal[1])
        if row:
            self.events.emit("review_refused", task_id=task.task_id, review=row.id, author=x.author,
                             reason=refusal[0])
            self.d.retry_pending()

    def _comment_intent(self, task: Task, kind: str, text: str) -> None:
        """A ticket comment journaled with the change that implies it; retry_pending() posts it."""
        self.store.action_intent(f"{task.task_id}:comment:{kind}", task.task_id, "comment",
                                 json.dumps({"kind": kind, "text": text}))

    def _refuse(self, row: ReviewRequest, task: Task | None, reason: str, text: str,
                outcome: str = "refused") -> None:
        with self.store.transaction():
            self.store.update_review(row.id, state="refused" if outcome == "refused" else "done", outcome=outcome,
                                     reason=reason)
            if task:
                self._comment_intent(task, f"review:{row.id}", f"{self.tracker.mention(row.author)}, {text}")
        self.events.emit("review_refused", task_id=row.task_id, review=row.id, reason=reason)
        self.d.retry_pending()

    # -- starting one (the local poll) --------------------------------------------------------------

    def start(self, can_take: bool) -> None:
        """The oldest waiting request, when the workspace is free: prepared, screened, dispatched."""
        for row in self.store.reviews("pending"):
            task = self.store.task(row.task_id)
            if not self.enabled:
                self._refuse(row, task, "switched_off", "the code review was switched off before it started; "
                                                        "nothing was reviewed.")
                continue
            if task is None or task.state in ("done", "stopped"):
                self._refuse(row, task, "task_over", "the ticket's work is over, so there is nothing to review.")
                continue
            if task.state not in REVIEWABLE:
                continue  # the author is working on it, or a security reviewer decides: the review waits
            if not can_take:
                return
            holder = self.d.workspace.taken()
            if holder is not None:
                self._note_waiting(row, "workspace_taken", holder=holder.task_id)
                return
            try:
                self._prepare(row, task)
            except STEP_ERRORS as e:
                self.events.emit("review_step_failed", task_id=row.task_id, review=row.id, step="prepare",
                                 reason=str(e))
            return  # one at a time

    def _prepare(self, row: ReviewRequest, task: Task) -> None:
        issue = self.tracker.issue(task.task_id)
        if issue.state != self.cfg.tracker.states.code_review:
            self._refuse(row, task, "not_in_code_review", f"the ticket left {self.cfg.tracker.states.code_review} "
                                                          "before the review could start; none was run.")
            return
        skipped = self._people_mrs(task, issue, self._ticket_comments(task)) if task.people_work else []
        open_mrs = []
        for m in self.store.task_mrs(task.task_id):
            st = self.host.mr_status(m.project_id, m.iid)
            if st.state == "opened":
                open_mrs.append((m, st))
        if not open_mrs:
            where = (f"no open merge request of the {self.host.label} {self.host.scope_kind} {self.host.scope} is "
                     "linked on the ticket" if task.people_work else "this ticket has no open merge request")
            self._refuse(row, task, "nothing", f"{where}, so there is nothing to review."
                         + "".join(f"\n- Not reviewed: {x['url']}: {x['why']}." for x in skipped), outcome="nothing")
            return
        group = {r.relative_path: r for r in self.d.workspace.group()}
        try:
            self.d.workspace.task_notes(task)  # the task's own, for the reviewer to judge by the rules the work had
        except ProjectNotesError as e:
            self._refuse(row, task, "project_notes", f"the project's notes for the agent cannot be given to the "
                                                     f"reviewer ({e}); no review was run.", outcome="unverified")
            return
        ws = self.cfg.paths.workspace
        branch = self._branch(row)
        mrs, dirty = [], []
        for i, (m, st) in enumerate(open_mrs, 1):
            repo = group.get(m.repo)
            if repo is None:
                self._refuse(row, task, "repo_gone", f"{m.repo} is no longer in the {self.host.label} "
                                                     f"{self.host.scope_kind}; no review was run.",
                             outcome="unverified")
                return
            path = ws / m.repo
            self.d.workspace.ensure_repo(repo, path)
            if self.git.current_branch(path) != branch and not self.git.is_clean(path):
                dirty.append(m.repo)
                continue
            target = st.target or repo.default_branch or "main"
            if task.people_work:
                # The head the host has for the MR, from the target repository: also a fork's, which origin has no
                # branch of. Nothing else stands in for it.
                self.git.fetch_ref(path, self.host.mr_head_ref(m.iid))
                sha, source = st.sha, st.source or f"merge request {m.iid}"
            else:
                self.git.fetch_branch(path, task.branch)
                sha, source = st.sha or self.git.remote_sha(path, task.branch) or "", task.branch
            if not sha or not self.git.has_commit(path, sha):
                self._refuse(row, task, "no_commit", f"the head of {m.url} could not be fetched; no review was run.",
                             outcome="unverified")
                return
            current = self.git.current_branch(path)
            mrs.append({"label": f"M{i}", "repo": m.repo, "project_id": m.project_id, "iid": m.iid, "url": m.url,
                        "sha": sha, "target": target, "source": source,
                        "files": self.git.changed_files(path, f"origin/{target}", sha),
                        "lines": self.git.changed_lines(path, f"origin/{target}", sha),
                        "target_sha": self.git.ref_sha(path, f"origin/{target}"),
                        "prev": current if current != branch else None, "prev_head": self.git.head(path)})
        home = ws
        if (home / ".git").exists() and self.git.current_branch(home) != branch and not self.git.is_clean(home):
            dirty.append(".")
        if dirty:
            self._note_waiting(row, "uncommitted_changes", repos=dirty)
            return
        # The same commits, merged into the same branches, against the same ticket: the earlier verdict stands.
        context = self._context(task, issue)
        mr_comments = self._mr_comments(mrs)
        said = _said(mr_comments)
        reviewed = ({(m["repo"], m["sha"], m["target"], m["target_sha"]) for m in mrs}, context, said)
        for earlier in self.store.reviews("done", task_id=task.task_id):
            then = json.loads(earlier.snapshot)
            # Findings of fit alone stand only while they can still go back: asked again for the same commits, the
            # review is run again and judges them by where the fix rounds are now.
            fit_only = earlier.outcome == "changes" and all(
                _fit_only(m) for m in json.loads(earlier.result or "{}").get("mrs", []) if m["kind"] == "changes")
            if earlier.outcome in FINAL and not fit_only and then.get("rules", 1) == RULES and (
                    {(m["repo"], m["sha"], m["target"], m.get("target_sha")) for m in then.get("mrs", [])},
                    then.get("ticket", {}).get("context"), then.get("mr_comments")) == reviewed:
                self._refuse(row, task, "already_reviewed", f"these commits were already reviewed (see the review "
                                                            f"{earlier.id} above); nothing changed since, so it "
                                                            "stands.", outcome="refused")
                return
        comments = self._ticket_comments(task)
        files = self._files(task, comments)
        text = self._compose(row, task, issue, comments, mrs, mr_comments)
        if files:
            texts = [("the description", None, issue.description),
                     *((f"the comment by {x.author} of {_when(x.created)}", str(x.id), x.text) for x in comments)]
            text, files = materials.with_section(text, files, self.d._files_folder(task), texts)
        authors = [row.author, *issue.writers, *(x.author for x in comments), *(n.author for _, n in mr_comments),
                   *(m.attachment.author for m in files)]
        clearance = self.d.gate.clear(task, "review_request", text, authors=authors, resume_state=task.state,
                                      ref=row.id, files=materials.screen_files(files))
        if clearance is None:
            return  # held for a security reviewer, refused, or the screen is down: nothing switched
        snapshot = {"branch": branch, "text": text, "authors": authors, "skipped": skipped,
                    "home_prev": self.git.current_branch(home) if (home / ".git").exists() else None,
                    "ticket": {"context": context, "requirements": self._requirements(task, issue)}, "mrs": mrs,
                    "mr_comments": said, "rules": RULES}
        row = self.store.update_review(row.id, state="preparing", snapshot=json.dumps(snapshot),
                                       started_at=self.d.now().isoformat())
        self._waiting.pop(row.id, None)
        self.events.emit("review_preparing", task_id=row.task_id, review=row.id, mrs=[m["url"] for m in mrs])
        self._dispatch(row)

    @property
    def git(self):
        return self.d.git

    def _dispatch(self, row: ReviewRequest) -> None:
        """Switch the workspace to what is reviewed and hand the review to the engine. Safe to repeat."""
        snap = json.loads(row.snapshot)
        task = self.store.task(row.task_id)
        ws = self.cfg.paths.workspace
        branch = snap["branch"]
        # The review's branch of the home starts from main: main gets the task's notes, not the newest.
        try:
            notes = self.d.workspace.task_notes(task)
        except ProjectNotesError as e:  # kept when the review was prepared, then removed by hand
            self._settled(row, None, f"the project's notes for the agent cannot be given to the reviewer ({e})")
            return
        self.d.workspace.prepare_home(self.d.workspace.group(), notes)
        for m in snap["mrs"]:
            self.git.start_branch(ws / m["repo"], branch, m["sha"])
        extra = self._extra_dirs(row)
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_text("".join(f"{ws / m['repo']}\n" for m in snap["mrs"]))
        # Read, build and test there, never edit: no writable-directories.txt beside the list.
        (extra.parent / "writable-directories.txt").unlink(missing_ok=True)
        self._verdict_file(row).parent.mkdir(parents=True, exist_ok=True)
        # The files the brief names, fetched again (or kept from the fetch above): screened with it once more.
        files = self._files(task, self._ticket_comments(task)) if materials.SECTION_HEAD in snap["text"] else []
        files = materials.given_in(snap["text"], files, self.d._files_folder(task))
        clearance = self.d.gate.clear(task, "review_request", snap["text"], authors=snap["authors"],
                                      resume_state=task.state, ref=row.id, files=materials.screen_files(files))
        if clearance is None:
            return  # the screen is down right now: the switched workspace stays held, tried again next tick
        self.d.publish_files(task, files)
        reply = self.d.engine.dispatch(task_id=row.id, message_id=f"review-{row.id}", author=row.author,
                                       source=self.tracker.engine_source, branch=branch, base=HOME_BRANCH,
                                       repo=Path(ws), text=snap["text"], clearance=clearance, extra_dirs=extra,
                                       report_review=self._report_review(row))
        if reply.accepted:
            self.store.update_review(row.id, state="running", started_at=self.d.now().isoformat())
            self.events.emit("review_dispatched", task_id=row.task_id, review=row.id, tier=reply.tier,
                             **self.cfg.bulava.model_profile())
        elif reply.rc == 6 and not self._overdue(row):
            self.events.emit("review_busy", task_id=row.task_id, review=row.id, reason=reply.why())
        else:
            self._settled(row, None, f"the execution engine did not accept the review ({reply.why()})")

    def _overdue(self, row: ReviewRequest) -> bool:
        return past(self.d.now(), row.started_at, self.rc.timeout)

    # -- following one ------------------------------------------------------------------------------

    def reconcile(self) -> None:
        """Every review past its start, each where it stands: dispatched, followed, put back, published."""
        step_each(self.store.reviews("preparing", "running", "restoring", "publishing"),
                  {"preparing": self._step_preparing, "running": self._follow, "restoring": self._restore,
                   "publishing": self._publish},
                  lambda row, e: self.events.emit("review_step_failed", task_id=row.task_id, review=row.id,
                                                  step=row.state, reason=str(e)))

    def _step_preparing(self, row: ReviewRequest) -> None:
        if self.d.engine.show(row.id) is not None:  # dispatched before a crash, never recorded
            self.store.update_review(row.id, state="running")
        else:
            self._dispatch(row)

    def _follow(self, row: ReviewRequest) -> None:
        show = self.d.engine.show(row.id)
        if show is None:
            self._settled(row, None, "the execution engine lost track of the review")
            return
        state = show.get("state")
        if state in ("queued", "running"):
            if state == "queued" or show.get("attempt_live"):
                if self._overdue(row):
                    self.d.engine.stop(Path(self.cfg.paths.workspace))
                    hours = self.rc.timeout.total_seconds() / 3600
                    self._settled(row, show, f"the review gave no verdict in {hours:g} h and was stopped")
                return
            attempt = len(show.get("attempts") or [])
            reply = self.d.engine.send(task_id=row.id, message_id=f"resume-{row.id}-{attempt}", source="other",
                                       author=self.cfg.tracker.bot_user, repo=Path(self.cfg.paths.workspace),
                                       text=RESUME, clearance=trusted(RESUME), extra_dirs=self._extra_dirs(row))
            if not reply.accepted and reply.rc != 6:
                self._settled(row, show, f"the execution engine did not take the review up again ({reply.why()})")
            return
        if self._report_disputed(show) and self._return_report(row, show):
            return
        self._settled(row, show)

    @staticmethod
    def _report_disputed(show: dict) -> bool:
        """The run ended because Codex did not accept the reviewer's closing report at its round limit. A review
        commits nothing, so the engine's report review is the only gate that can end it this way."""
        receipt = show.get("receipt") or {}
        return (show.get("state") == "failed" and show.get("state_reason") == "needs-user"
                and receipt.get("result") == "succeeded_research"
                and bool(_REPORT_FAIL.search(receipt.get("review_why") or "")))

    def _return_report(self, row: ReviewRequest, show: dict) -> bool:
        """Codex's objections back to the reviewer for one more attempt, at most REPORT_REPAIRS times. True while
        that is under way (sent, or waiting for the screen or the engine); False when the review is to be settled.

        The attempt is counted before it is sent and marked sent after: a runner that restarts in between sends the
        same message again (the engine takes a message id once), never a second attempt."""
        snap = json.loads(row.snapshot)
        n = int(snap.get("report_repairs", 0))
        if snap.get("report_repair_sent", True):
            if n >= REPORT_REPAIRS or self._overdue(row):
                return False
            n += 1
            snap = {**snap, "report_repairs": n, "report_repair_sent": False}
            row = self.store.update_review(row.id, snapshot=json.dumps(snap))
        elif self._overdue(row):
            return False
        why = ((show.get("receipt") or {}).get("review_why") or "").strip()[:MAX_OBJECTIONS]
        text = REPORT_RETURNED + why
        task = self.store.task(row.task_id)
        # Codex's words quote the repository and the reviewer's logs: screened like any text from outside.
        clearance = self.d.gate.clear(task, "review_request", text, authors=[], resume_state=task.state,
                                      ref=row.id)
        if clearance is None:
            return True  # held for a security reviewer or the screen is down: tried again next tick, until overdue
        reply = self.d.engine.send(task_id=row.id, message_id=f"report-{row.id}-{n}", source="other",
                                   author=self.cfg.tracker.bot_user, repo=Path(self.cfg.paths.workspace), text=text,
                                   clearance=clearance, extra_dirs=self._extra_dirs(row))
        if reply.rc == 6:
            return True   # busy: the same message again next tick
        if not reply.accepted:
            return False
        self.store.update_review(row.id, snapshot=json.dumps({**snap, "report_repair_sent": True}))
        self.events.emit("review_report_returned", task_id=row.task_id, review=row.id, attempt=n)
        return True

    def _settled(self, row: ReviewRequest, show: dict | None, problem: str | None = None) -> None:
        """The run is over (or never took place): keep what it found, then put the workspace back."""
        snap = json.loads(row.snapshot)
        found, summary, problems = load_verdict(self._verdict_file(row), {m["label"] for m in snap["mrs"]},
                                                self.rc.max_suggestions)
        # What makes the run's verdict untrustworthy as a whole: it never finished as asked.
        fatal = [problem] if problem else []
        if show and show.get("state") in ("needs_input", "blocked"):
            fatal.append("the reviewer stopped to ask instead of finishing")
        elif show and not problem and not self._finished_well(show):
            fatal.append(f"the review run did not finish as it should ({show.get('state')}"
                         + (f", {show['state_reason']}" if show.get("state_reason") else "") + ")")
        problems = [*fatal, *problems]
        # Codex accepted the closing report with objections no edit of it could meet: the verdict stands, but no MR
        # is approved on it, and the objections go to people beside it.
        outside = self.d.outside_of(show) if show and show.get("state") == "done" else ""
        verdict = {"mrs": found, "summary": summary, "problems": problems, "fatal": fatal,
                   **({"outside": outside} if outside else {}),
                   "engine": (show or {}).get("state"), "settled_at": self.d.now().isoformat()}
        row = self.store.update_review(row.id, state="restoring", verdict=json.dumps(verdict))
        self.events.emit("review_finished", task_id=row.task_id, review=row.id, engine_state=verdict["engine"],
                         verdicts={k: v["verdict"] for k, v in found.items()}, problems=problems or None)
        self._restore(row)

    @staticmethod
    def _finished_well(show: dict) -> bool:
        """The run ended the way a review ends: settled as a result (`done`), or banked as debt only because
        the engine cannot verify a run that changed nothing while its review passed it. Anything else (a
        failure, a stall, commits waiting to be published) leaves the verdict file unbacked."""
        if show.get("state") == "done":
            return True
        receipt = show.get("receipt") or {}
        why = receipt.get("review_why") or ""
        # The engine's review gate banks a research run with an empty diff as debt without asking Codex
        # (hooks/review-gate.sh: "Declared '…' with an empty diff — no machine verification …"); that is
        # how every review that changed nothing ends. No repository may hold a commit of the run. A dirty
        # tree alone does not count: files another task's .gitignore hid turn up as untracked at the MR's
        # commit, and whatever the run left is stashed by _restore and never reaches the MR.
        unchanged = all(r.get("reviewed_sha") == r.get("base_sha") for r in receipt.get("repos") or [])
        return (show.get("state") == "failed" and show.get("state_reason") == "debt"
                and (show.get("outcome") or {}).get("result") in ("succeeded_research", "succeeded_no_change")
                and ("VERDICT: PASS" in why or (unchanged and "with an empty diff" in why)))

    def _restore(self, row: ReviewRequest) -> None:
        """Every repository back on the branch it was on, what the run left stashed, the review branch gone.
        Each step looks at where things are first, so a crash halfway is finished on the next tick."""
        snap = json.loads(row.snapshot)
        restore_workspace(
            self.git, self.cfg.paths.workspace, snap["branch"], snap["mrs"], snap.get("home_prev"),
            stash_message=f"arceus: what the review {row.id} left",
            on_stashed=lambda repo, stash: self.events.emit("review_leftovers_stashed", task_id=row.task_id,
                                                            review=row.id, repo=repo, stash=stash),
            on_committed=lambda repo, sha: self.events.emit("review_committed", task_id=row.task_id, review=row.id,
                                                            repo=repo, sha=sha))
        row = self.store.update_review(row.id, state="publishing")
        self.events.emit("review_workspace_restored", task_id=row.task_id, review=row.id)
        self._publish(row)

    # -- the result ---------------------------------------------------------------------------------

    def _publish(self, row: ReviewRequest) -> None:
        task = self.store.task(row.task_id)
        result = json.loads(row.result) if row.result else None
        if result is None or result.get("rules") != RULES:
            # Decided by other rules (a publication cut off by a change of RULES): decided again by today's rules
            # before anything is approved or posted.
            result = self._decide(row, task)
            if result is None:
                return  # CI is still running on the reviewed commit: decided on a later tick
            row = self.store.update_review(row.id, result=json.dumps(result))
        # The flag as it is now, not as it was when the result was decided: a retry after it was switched off
        # touches no merge request.
        off = result["off"] or not self.enabled
        if not off:
            if any(mr["kind"] == "changes" for mr in result["mrs"]):
                self._send_back(row, task, result)
            for mr in result["mrs"]:
                self._act(row, task, mr)
        result = {**result, "off": off}
        outcomes = [self._mr_outcome(row, task, mr) for mr in result["mrs"] if mr["kind"] != "closed"]
        overall = "switched_off" if off else next((o for o in ORDER if o in outcomes), "nothing")
        self.d.comment_once(task, f"review:{row.id}", self._ticket_text(row, task, result, overall))
        with self.store.transaction():
            if overall in REVIEW_APPROVED:
                tags = self.d.journal_approval_tags(task, row.id)
            elif overall in ORDER:  # judged, and not every merge request approved
                tags = self.d.journal_approval_withdrawn(task)
            else:
                tags = []
            self.store.update_review(row.id, state="done", outcome=overall)
        self.events.emit("review_published", task_id=row.task_id, review=row.id, outcome=overall,
                         mrs={mr["url"]: self._mr_outcome(row, task, mr) for mr in result["mrs"]})
        self.d.apply_tags_on(task, tags)

    # -- the fix loop: what has to change goes to the author, and its new commits are reviewed again ----------

    def _send_back(self, row: ReviewRequest, task: Task, result: dict) -> None:
        """The review's findings as a round for the agent that wrote the code, while the ticket has fix rounds
        left and the findings still describe the code and the ticket. Recorded once per review: a retry of the
        publication sends nothing twice."""
        if task.people_work or self.store.signal(_fix_signal(row)) is not None:
            return  # people wrote the code: no agent to send it to
        used = len(self.store.signals_of_kind(task.task_id, FIX_KIND))
        if not self.rc.fix_rounds or used >= self.rc.fix_rounds:
            return
        held = None
        if task.state != "code_review":
            held = "the task is not waiting in Code Review"  # failed or waiting for an answer: a person decides
        elif problem := self._ticket_problem(task, json.loads(row.snapshot)):
            held = problem
        else:
            for mr in result["mrs"]:
                st = self.host.mr_status(mr["project_id"], mr["iid"])
                if mr["kind"] == "changes" and st.sha and st.sha != mr["sha"]:
                    held = f"{mr['url']} has new commits since the review"
        if held:
            self._held_back[row.id] = held
            self.events.emit("review_not_sent_back", task_id=task.task_id, review=row.id, reason=held)
            return
        if self.store.add_signal(_fix_signal(row), task.task_id, FIX_KIND, self.host.reviewer or row.author,
                                 self._fix_text(row, result), self.d.now().isoformat()):
            self.events.emit("review_sent_back", task_id=task.task_id, review=row.id, round=used + 1,
                             of=self.rc.fix_rounds)

    def _fix_text(self, row: ReviewRequest, result: dict) -> str:
        sent = self._sent_fits(self.store.task(row.task_id), json.loads(row.snapshot))
        parts = []
        for mr in result["mrs"]:
            if mr["kind"] != "changes":
                continue
            v = mr["verdict"] or {}
            items = [self._finding(f) for f in v.get("findings", []) if f.get("severity") == "blocker"]
            for what in ("build", "tests"):
                if v.get(what) == "failed":
                    items.append(f"The {what} failed when the reviewer ran them.")
            items += [f"To fit the project: {self._finding(f)} Remove it or bring it in line with what it names; add "
                      "nothing. If a person on the ticket or the merge request decided it this way, keep it and say "
                      "so in your result." for f in v.get("findings", [])
                      if f.get("severity") == "fit" and _fit_key(mr, f) not in sent]
            items += [f"Note: {r}." for r in mr["reasons"]]
            if v.get("verdict") == "unsure" and (v.get("question") or v.get("unsure_because")):
                asked = " ".join(x for x in (v.get("question"), v.get("unsure_because")) if x)
                items.append(f"Left open for people, not for you to decide in code: {asked} Keep the "
                             "change to what the ticket asks and say in your result what stays open.")
            parts.append(f"{mr['repo']} ({mr['url']}), reviewed at `{mr['sha'][:12]}`:\n"
                         + "\n".join(f"  - {i}" for i in items or ["see the review note on the MR"]))
        return (f"The code review {row.id} found these; the whole review is the note on the MR.\n"
                + "\n".join(parts) + "\n  Fix each one with new commits, changing only what it names: add nothing "
                "the ticket does not ask for. If one is wrong, change nothing for it and say why in your result. The "
                "runner reviews your new commits again.")

    def _fix_round(self, row: ReviewRequest, task: Task) -> int | None:
        """Which fix round this review's findings went to the author as, or None if they did not."""
        ids = [s.id for s in self.store.signals_of_kind(task.task_id, FIX_KIND)]
        return ids.index(_fix_signal(row)) + 1 if _fix_signal(row) in ids else None

    def _sent_back_words(self, row: ReviewRequest, task: Task) -> str:
        if task.people_work:
            return (f"People wrote this code, so nothing goes to an agent: its author makes these changes and writes "
                    f"`{self.rc.command}` on the ticket for another review.")
        n = self._fix_round(row, task)
        if n is not None:
            return (f"Sent to the agent to fix (round {n} of {self.rc.fix_rounds}). Its new commits are reviewed "
                    "again without anyone asking.")
        if not self.rc.fix_rounds:
            why = "findings go back only when a person passes them on"
        elif len(self.store.signals_of_kind(task.task_id, FIX_KIND)) >= self.rc.fix_rounds:
            why = f"the {self.rc.fix_rounds} automatic fix rounds of this ticket are used up"
        else:
            why = self._held_back.get(row.id) or "the findings may no longer match the code or the ticket"
        return ("Nothing was sent to the agent (" + why + "): to have it make these changes, reply in a thread "
                f"here mentioning the bot (`@{self.cfg.code_host.bot_user}`), or comment on the ticket.")

    def _review_again(self, task: Task) -> None:
        """The agent pushed commits after a review's findings went to it: the same request again, on them.
        Once per fix round; a re-review the runner refused (the commits were not there yet) may go again."""
        if not self.rc.fix_rounds or task.state != "code_review" or task.people_work:
            return
        rows = self.store.reviews(task_id=task.task_id)
        if any(r.state not in ("done", "refused") for r in rows):
            return  # one under way, or a person's request waiting: that one reviews the new commits
        sent = [s for s in self.store.signals_of_kind(task.task_id, FIX_KIND)
                if s.batch_id and (b := self.store.batch(s.batch_id)) and b.sent_at and b.sent_at != "stale"]
        if not sent:
            return
        first = self.store.review(sent[-1].id[len(FIX_SIGNAL):])
        if first is None:
            return
        heads = {m.repo: m.published_sha for m in self.store.task_mrs(task.task_id)}
        if heads == {m["repo"]: m["sha"] for m in json.loads(first.snapshot or "{}").get("mrs", [])}:
            return  # the round changed no code: the agent's answer is for a person to read
        for r in rows:
            if r.state == "done" and (r.comment_id.startswith(AUTO_PREFIX) and _auto_of(r) == first.id
                                      or {m["repo"]: m["sha"] for m in json.loads(r.snapshot or "{}").get("mrs", [])}
                                      == heads):
                return  # this fix round was reviewed again, or these commits were reviewed anyway
        if self.tracker.issue(task.task_id).state != self.cfg.tracker.states.code_review:
            return
        if sum(r.state != "refused" for r in rows) >= self.rc.max_per_ticket:
            self.d.comment_once(task, f"review-again:{first.id}",
                                f"{self.tracker.mention(first.author)}, the agent pushed fixes for the review "
                                f"{first.id}, but this ticket has had all the code reviews it may have "
                                f"({self.rc.max_per_ticket}). A person reviews it from here.")
            return
        digest = hashlib.sha256(json.dumps(sorted(heads.items())).encode()).hexdigest()[:12]
        row = self.store.add_review(task.task_id, f"{AUTO_PREFIX}{digest}-{first.id}", first.author,
                                    int(self.d.now().timestamp() * 1000), first.request)
        if row:
            self.events.emit("review_requested", task_id=task.task_id, review=row.id, author=first.author,
                             after=first.id)

    def _decide(self, row: ReviewRequest, task: Task) -> dict | None:
        """Per MR: what the review found (kind) and whether every condition for an approval holds. The
        conditions are the runner's own reading of the code host and the ticket, never the reviewer's."""
        snap = json.loads(row.snapshot)
        verdict = json.loads(row.verdict or "{}")
        found = verdict.get("mrs") or {}
        ticket = self._ticket_problem(task, snap)
        changed = self._context_problem(task, snap) if ticket else None
        fatal = verdict.get("fatal") or []
        settled = parse_time(verdict.get("settled_at") or self.d.now().isoformat())
        can_wait = self.d.now() - settled < self.rc.timeout
        mrs = []
        for m in snap["mrs"]:
            one = self._decide_mr(task, snap, m, found.get(m["label"]), fatal, ticket, changed, can_wait,
                                  verdict.get("outside") or "")
            if one is None:
                return None  # decided on a later tick
            mrs.append(one)
        # A run that did not finish as asked backs none of its words: its summary may ask people for what it never
        # settled, so the ticket shows what got in the way instead.
        return {"off": not self.enabled, "rules": RULES, "mrs": mrs,
                "summary": "" if verdict.get("fatal") else verdict.get("summary") or "",
                "problems": verdict.get("problems") or [], "stale": changed or ""}

    def _decide_mr(self, task: Task, snap: dict, m: dict, v: dict | None, fatal: list, ticket: str, changed: str | None,
                   can_wait: bool, outside: str = "") -> dict | None:
        """One MR of _decide: what the review found in it and whether it may be approved. None: CI jobs that count
        for it still run on the reviewed commit, so the whole review is decided on a later tick."""
        st = self.host.mr_status(m["project_id"], m["iid"])
        if v is not None and "ui" not in v:
            # Read before the review had to say whether it looked at what people see: not a pass.
            v = {**v, "ui": "not_run", "ui_checked": "", "doubts": [*v.get("doubts", []), NO_UI]}
        risky = self._always_attention(m["files"])
        reasons: list[str] = []
        checks = self.rc.checks(m["repo"])
        # What the reviewer could not run here, CI ran on the reviewed commit: those jobs count instead.
        in_ci: dict[str, list[str]] = {}
        if v is not None and st.state == "opened":
            for what, patterns in (("build", checks.ci_build_jobs), ("tests", checks.ci_test_jobs)):
                if v[what] != "not_run" or not patterns:
                    continue
                jobs = self._ci_jobs(st, m, patterns)
                if jobs is None and can_wait:
                    return None  # those jobs are still running on the reviewed commit: decided on a later tick
                if jobs:
                    in_ci[what] = jobs
        unseen = UNSEEN + (f" ({v['ui_checked']})" if v["ui_checked"] else "") \
            if v is not None and v["ui"] == "not_run" and not v.get("doubts") else ""
        if v is not None and "lines" not in m:
            # A review record without the lines the change touches cannot place a finding: it backs nothing.
            fatal = [*fatal, "the review's record of this merge request has no changed lines; ask for the review again"]
            v = {**v, "findings": []}
        if v is not None:
            # A finding of fit goes to the author only when the runner finds what it stands on: a line the change
            # touches, and the rule, the existing code or the entry of `scope` it names. Otherwise it is the
            # reviewer's idea, and a suggestion.
            v = {**v, "findings": [f if f["severity"] != "fit" or self._fit_holds(task, m, v, f)
                                   else {**f, "severity": "suggestion"} for f in v["findings"]]}
        fits = [(m, f) for f in v["findings"] if f["severity"] == "fit"] if v is not None else []
        build = "passed" if "build" in in_ci else v and v["build"]
        tests = "passed" if "tests" in in_ci else v and v["tests"]
        # What the repository's rules do not ask for stops nothing when it was not run; seen failing, it still does.
        not_needed = [w for w, need, got in (("build", checks.build, build), ("tests", checks.tests, tests))
                      if need == "none" and got == "not_run"]
        build_ok = build == "passed" or "build" in not_needed
        tests_ok = tests in ("passed", "none", "failed_before") or "tests" in not_needed
        if st.state != "opened":
            kind = "closed"
        elif v is None:
            kind = "unverified"
            reasons.append("the reviewer left no verdict for it")
        elif fatal:
            # A run that never finished as asked (a closing report Codex still disputes, a stop to ask) backs
            # none of its verdict: no approval, and none of its blockers go to the author either.
            kind = "unverified"
            reasons += [*fatal, *v.get("doubts", [])]
        elif build == "failed" or tests == "failed" or any(f["severity"] == "blocker" for f in v["findings"]):
            # Only what the agent can act on goes back to it: a failure seen, or a blocker that names what it
            # breaks and how ordinary use reaches it.
            kind = "changes"
            reasons += v.get("doubts", [])
        elif v["verdict"] in ("unsure", "changes") or v["requirements_met"] is not True or not build_ok \
                or not tests_ok or any(f["severity"] == "unsupported" for f in v["findings"]):
            # "Unsure" with nothing that must change is a question for people (an open product decision, a fact
            # outside the repository): the agent cannot answer it, so it is never sent back as a fix. So is a
            # call for changes that names no broken requirement or no ordinary way to reach it: a person
            # decides whether it is needed, rather than the agent building what nobody asked for.
            kind = "unverified"
            unbacked = v["verdict"] == "changes" or any(f["severity"] == "unsupported" for f in v["findings"]) \
                or (v["requirements_met"] is False and v["verdict"] != "unsure")
            if v["verdict"] == "unsure":
                reasons.append(v["unsure_because"] or "the reviewer could not tell whether it is right, and did "
                                                       "not say why")
            if unbacked:
                reasons.append(UNBACKED)
            if v["requirements_met"] is None:
                reasons.append("the reviewer did not say whether it meets the ticket")
            elif v["requirements_met"] is False and v["verdict"] == "unsure":
                reasons.append("until that is answered, the reviewer cannot say it meets the ticket")
            if not build_ok:
                reasons.append(self._not_run("build", checks.ci_build_jobs))
            if not tests_ok:
                reasons.append(self._not_run("tests", checks.ci_test_jobs))
            if unseen:
                reasons.append(unseen)
            if fits and not unbacked and build_ok and tests_ok and not v.get("doubts") \
                    and v["requirements_met"] is not None and self._fit_goes_back(task, snap, fits):
                # The open question stays with people and nothing is approved, but what does not fit the
                # project is not theirs to decide: it goes to the author now, the question marked as theirs.
                kind = "changes"
                reasons = [r for r in reasons if r != v["unsure_because"]]
        elif v.get("doubts"):
            # A verdict the runner could not read whole is not a pass.
            kind = "unverified"
            reasons += v.get("doubts", [])
        elif fits and self._fit_goes_back(task, snap, fits):
            # Nothing is broken, but the change does not fit the project (a rule it breaks, a job the code
            # already does another way, code that does nothing, work nobody asked for): the author brings it in
            # line in a round of its own. Once the rounds are used up it no longer holds up the merge. What
            # people see still waits for someone to look at it.
            kind = "changes"
            if unseen:
                reasons.append(unseen)
        elif unseen:
            # Tests and a reading of the code do not show a column squeezed off the screen or a label a screen
            # reader no longer matches: a change people see is approved only once someone saw it.
            kind = "unverified"
            reasons.append(unseen)
        else:
            kind = "ready"
        if changed and kind != "closed":
            # Whatever it found answers what people asked before: no approval on it, no fixes passed on that the
            # newer word may rule out; a person asks for the review again.
            kind = "unverified"
            reasons.append(changed)
        if outside and kind != "closed":
            reasons.append(OUTSIDE_REASON + outside)
        moved = bool(st.sha) and st.sha != m["sha"]
        retargeted = bool(st.target) and st.target != m["target"]
        if moved:
            reasons.append(f"it has new commits since the review (now at `{st.sha[:12]}`), which nobody reviewed")
        if retargeted:
            reasons.append(f"it now merges into {st.target}, not {m['target']}")
        ci = self._ci(st, m["sha"])
        if kind == "ready":
            if self.rc.require_green_ci and ci != "passed":
                if ci == "running" and not moved and can_wait:
                    return None
                reasons.append(f"CI {self._ci_words(ci)}")
            if ticket:
                reasons.append(ticket)
            if not getattr(self.host, "supports_approval", False):
                reasons.append(f"Arceus has no approver account on {self.host.label}, so it cannot approve")
        return ({k: m[k] for k in ("label", "repo", "project_id", "iid", "url", "sha", "target")} | {
            "kind": kind, "approve": kind == "ready" and not reasons and self.enabled, "reasons": reasons,
            # A run that did not finish as asked: its question may be half-formed, so nobody is asked it.
            "partial": bool(fatal),
            "stale": bool(changed) and kind != "closed",
            "risky": risky, "ci": ci, "verdict": v, "in_ci": in_ci, "not_needed": not_needed})

    def _fit_goes_back(self, task: Task, snap: dict | None = None, fits: list[dict] | None = None) -> bool:
        """Whether findings of fit alone send the change back: only to an agent waiting in Code Review, while the
        ticket has fix rounds left, and once per set of commits: an author that kept them (a person decided so, or
        they were wrong) is not asked again for the same code. Otherwise they are notes, and the approval goes by
        its usual checks."""
        if task.people_work or not self.rc.fix_rounds or task.state != "code_review" \
                or len(self.store.signals_of_kind(task.task_id, FIX_KIND)) >= self.rc.fix_rounds:
            return False
        if snap is None:
            return True
        if self._ticket_problem(task, snap):
            return False
        sent = self._sent_fits(task, snap)
        return any(_fit_key(mr, f) not in sent for mr, f in fits or [])

    def _fit_holds(self, task: Task, mr: dict, v: dict, f: dict) -> bool:
        """Whether a finding of fit stands on what it names, checked in the code: the place in the change, then by its
        basis the rule quoted from the project's notes or from a file of the target branch (not the change's own),
        the line of existing code, or the entry of `scope` that nobody asked for."""
        if not _in_change(f, mr):
            return False
        path = self.cfg.paths.workspace / mr["repo"]
        target = mr.get("target_sha") or f"origin/{mr['target']}"
        if f["basis"] == "rule":
            # The whole quote, in the project's notes or in a file of rules of the target branch that applies to the
            # changed file (one at the root or in a folder above it); a file the evidence names has to be such a file
            # and to be there. The change's own rules never count.
            quote = _quoted(f["evidence"])
            if not quote:
                return False
            folder = f["file"].rsplit("/", 1)[0] + "/" if "/" in f["file"] else ""
            applies = [r for r in self.git.rule_files(path, target)
                       if folder.startswith(r.rsplit("/", 1)[0] + "/" if "/" in r else "")]
            named = list(dict.fromkeys(re.findall(r"[\w./-]+\.md\b", f["evidence"])))
            texts = []
            try:
                notes = self.d.workspace.task_notes(task)
            except OSError:
                notes = ""
            home = str(self.cfg.paths.workspace.resolve() / "AGENTS.md")
            for n in named or applies:
                if n in (home, "AGENTS.md") and n not in applies:
                    texts.append(notes)  # the project's notes, in the workspace's AGENTS.md
                    continue
                lines = self.git.text_lines(path, target, n)
                is_rules = n.rsplit("/", 1)[-1] in ("CLAUDE.md", "AGENTS.md")
                if lines is None or is_rules and n not in applies:
                    return False  # a source it names is not on the target branch, or not one for this file
                texts.append("\n".join(lines))
            if not named:
                texts.append(notes)
            return any(quote in _plain(t) for t in texts)
        if f["basis"] == "existing":
            # The line exists in a text file and holds a name the evidence gives for the code doing that job.
            place = _PLACE.search(f["evidence"])
            if not place:
                return False
            where, line = place.group(0).rsplit(":", 1)
            names = set(re.findall(r"[A-Za-z_]\w{2,}", f["evidence"].replace(place.group(0), " ")))
            for ref in (mr["sha"], target):
                lines = self.git.text_lines(path, ref, where)
                if lines and int(line) <= len(lines) and any(
                        re.search(rf"\b{re.escape(n)}\b", lines[int(line) - 1]) for n in names):
                    return True
            return False
        if f["basis"] == "unasked":
            # The entries of `scope` about the same thing (the same `name`, or the same file when the evidence names
            # none) all say nobody asked for it.
            marks = set(_ticks(f["evidence"])) or {f["file"].lower()}
            about = [x for x in v.get("scope", []) if marks & (set(_ticks(x["what"])) | _paths(x["what"]))]
            return bool(about) and all(x["asked_by"].lower().startswith("nobody") for x in about)
        return True

    def _sent_fits(self, task: Task, snap: dict) -> set:
        """The findings of fit earlier reviews of the same code, read against the same ticket and comments, sent to
        the author."""
        sent = set()
        for r in self.store.reviews("done", task_id=task.task_id):
            if self.store.signal(_fix_signal(r)) is None or _judged(json.loads(r.snapshot or "{}")) != _judged(snap):
                continue
            for mr in json.loads(r.result or "{}").get("mrs", []):
                if mr["kind"] == "changes":
                    sent |= {_fit_key(mr, f) for f in (mr.get("verdict") or {}).get("findings", [])
                             if f.get("severity") == "fit"}
        return sent

    def _ci_jobs(self, st: MRStatus, m: dict, patterns: list[str]) -> list[str] | None:
        """The jobs of the reviewed commit's CI run that match `patterns`, when there is one and all of them
        succeeded; [] when they do not count (no run for that commit, no match, one failed or was skipped); None
        while one of them is still running."""
        if st.ci_id is None or st.ci_sha != m["sha"]:
            return []
        jobs = [j for j in self.host.ci_jobs(m["project_id"], st.ci_id)
                if any(fnmatch.fnmatchcase(j.name, p) for p in patterns)]
        if any(j.status in ("created", "waiting_for_resource", "preparing", "pending", "running", "scheduled")
               for j in jobs):
            return None
        return [j.name for j in jobs] if jobs and all(j.status == "success" for j in jobs) else []

    @staticmethod
    def _checks_hint(checks: RepoChecks) -> str:
        """What this repository's rules (review_agent.repos) mean for the reviewer, or "" when they are the default."""
        said = []
        none = [w for w, need in (("no build", checks.build), ("none of its own tests", checks.tests))
                if need == "none"]
        if none:
            said.append(f"For this repository the runner needs {' and '.join(none)}: what of them you do not run is "
                        "\"not_run\" and stops nothing, what you run and see fail still does.")
        jobs = [f"{what} {', '.join(f'`{p}`' for p in patterns)}" for what, patterns in
                (("the build", checks.ci_build_jobs), ("the tests", checks.ci_test_jobs)) if patterns]
        if jobs:
            said.append("For what you could not run, the runner counts these jobs of the reviewed commit's CI run "
                        "instead: " + "; ".join(jobs) + ".")
        return " ".join(said) + " Still report only what you saw yourself." if said else ""

    @staticmethod
    def _not_run(what: str, patterns: list[str]) -> str:
        said = f"the {what} {'was' if what == 'build' else 'were'} not run"
        if not patterns:
            return said
        return f"{said}, and no CI job of the reviewed commit matching {', '.join(f'`{p}`' for p in patterns)} passed"

    @staticmethod
    def _ci(st, sha: str) -> str:
        if st.ci_id is None:
            return "none"
        if st.ci_sha != sha:
            return "other_commit"
        return {"success": "passed", "failed": "failed", "running": "running"}.get(st.ci_status or "", "other")

    @staticmethod
    def _ci_words(ci: str) -> str:
        return {"passed": "passed", "failed": "failed", "running": "is still running", "none": "has no pipeline",
                "other_commit": "has no run for the reviewed commit",
                "other": "did not finish (cancelled, skipped or manual)"}[ci]

    def _keys(self, row: ReviewRequest, mr: dict) -> str:
        return f"{row.task_id}:review:{row.id}:{key_part(mr['project_id'])}:{key_part(mr['iid'])}"

    def _act(self, row: ReviewRequest, task: Task, mr: dict) -> None:
        """Approve (or take back an earlier approval), then the note: each once, across crashes."""
        if mr["kind"] == "closed" or not self.enabled:
            return
        key = self._keys(row, mr)
        if mr["approve"]:
            act = self.store.action(f"{key}:approve")
            if not act or act[0] != "done":
                if not act:
                    self.store.action_intent(f"{key}:approve", task.task_id, "review-approve")
                # The decision may be older than this tick (a retry after a failure or a crash): every condition
                # is read again right before the approval, never taken from what was stored.
                late = self._approval_blocked(row, task, mr)
                a = Approval(False, late, stale=late.startswith("it has new commits")) if late else \
                    self.host.approve(mr["project_id"], mr["iid"], mr["sha"])
                self.store.action_done(f"{key}:approve", json.dumps({"done": a.done, "detail": a.detail,
                                                                       "stale": a.stale, "by": self.host.reviewer}))
                self.events.emit("review_approved" if a.done else "review_approval_refused", task_id=task.task_id,
                                 review=row.id, url=mr["url"], sha=mr["sha"], detail=a.detail or None)
        elif getattr(self.host, "supports_approval", False):
            act = self.store.action(f"{key}:revoke")
            if not act or act[0] != "done":
                if not act:
                    self.store.action_intent(f"{key}:revoke", task.task_id, "review-revoke")
                revoked = self.host.revoke(mr["project_id"], mr["iid"])
                self.store.action_done(f"{key}:revoke", json.dumps({"revoked": revoked}))
                if revoked:
                    self.events.emit("review_approval_revoked", task_id=task.task_id, review=row.id, url=mr["url"])
        note = f"{key}:note"
        act = self.store.action(note)
        if act and act[0] == "done":
            return
        approval = self._approval(row, task, mr)
        if approval and approval["done"]:
            # Approved, the note not posted yet (a failure or a crash in between): it says "ready to merge" only
            # while that still holds. If the MR moved on meanwhile, the approval is taken back and the note says why.
            late = self._approval_blocked(row, task, mr)
            if late:
                revoked = self.host.revoke(mr["project_id"], mr["iid"])
                self.store.action_done(f"{key}:approve", json.dumps({
                    "done": False, "detail": f"{late}; the approval given before was taken back" if revoked else late,
                    "stale": late.startswith("it has new commits")}))
                self.events.emit("review_approval_revoked", task_id=task.task_id, review=row.id, url=mr["url"],
                                 reason=late)
        marker = f"<!-- arceus:{row.id}:{mr['label']} -->"
        if not act:
            self.store.action_intent(note, task.task_id, "review-note")
        signer = {self.host.reviewer, self.cfg.code_host.bot_user}  # the bot posts it when the approver cannot
        if not any(marker in n.body and n.author in signer
                   for n in self.host.notes(mr["project_id"], mr["iid"], mr["url"])):
            self.host.note_review(mr["project_id"], mr["iid"], f"{self._mr_text(row, task, mr)}\n\n{marker}")
        self.store.action_done(note)

    def _approval_blocked(self, row: ReviewRequest, task: Task, mr: dict) -> str:
        """Why an MR decided ready may not be approved now, or "" when it still may."""
        if not self.enabled:
            return "the code review was switched off"
        st = self.host.mr_status(mr["project_id"], mr["iid"])
        if st.state != "opened":
            return f"it is {st.state} now"
        if st.sha and st.sha != mr["sha"]:
            return f"it has new commits since the review (now at `{st.sha[:12]}`), which nobody reviewed"
        if st.target and st.target != mr["target"]:
            return f"it now merges into {st.target}, not {mr['target']}"
        ci = self._ci(st, mr["sha"])
        if self.rc.require_green_ci and ci != "passed":
            return f"CI {self._ci_words(ci)}"
        return self._ticket_problem(task, json.loads(row.snapshot)) or ""

    def _approval(self, row: ReviewRequest, task: Task, mr: dict) -> dict | None:
        act = self.store.action(f"{self._keys(row, mr)}:approve")
        return json.loads(act[1]) if act and act[0] == "done" and act[1] else None

    def _mr_outcome(self, row: ReviewRequest, task: Task, mr: dict) -> str:
        if mr["kind"] != "ready":
            return mr["kind"]
        approval = self._approval(row, task, mr)
        if not (approval and approval["done"]):
            return "ready"
        return "attention" if self._attention(mr) else "approved"

    def _always_attention(self, files: list[str]) -> dict[str, str]:
        """Changed files that go to a person whatever the reviewer says (`attention_paths`). Ordinary test code and
        prose are left out of the default list; a list set in config.yaml is taken as it is."""
        if "attention_paths" not in self.rc.model_fields_set:
            skip = attention_matches(files, TEST_PATHS + DOC_PATHS)
            files = [f for f in files if f not in skip]
        return attention_matches(files, self.rc.attention_paths)

    @staticmethod
    def _attention(mr: dict) -> list[tuple[str, str]]:
        """The changes a person has to look at: files matching `attention_paths`, then what the reviewer named."""
        return [(f, f"matches `{p}`") for f, p in mr["risky"].items()] + \
            [(a["file"], a["why"]) for a in (mr["verdict"] or {}).get("attention", []) if a["file"] or a["why"]]

    # -- what people read ---------------------------------------------------------------------------

