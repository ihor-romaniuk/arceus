"""Runner configuration: config.yaml (no secrets) and secrets.env (tokens).

Everything is validated strictly: an unknown key is an error, so a typo in a
field name is caught at start instead of silently falling back to a default.
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass
from datetime import time, timedelta
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

DEFAULT_CONFIG = Path("~/arceus/data/config.yaml")

_DURATION = re.compile(r"^\s*(\d+)\s*(s|m|h|d)\s*$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
# A model name goes onto the CLI's command line: what the engine's run-env accepts, never a leading dash.
MODEL_NAME = r"^[A-Za-z0-9][A-Za-z0-9._:@/-]*$"


def parse_duration(value: object) -> timedelta:
    if isinstance(value, timedelta):
        return value
    if isinstance(value, str):
        m = _DURATION.match(value)
        if m:
            return timedelta(**{_UNITS[m.group(2)]: int(m.group(1))})
    raise ValueError(f"expected a duration like 30s, 2m, 6h or 5d, got {value!r}")


Duration = Annotated[timedelta, BeforeValidator(parse_duration)]
Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


def _env_name(v: str | None) -> str | None:
    if v is not None and not _ENV_NAME.match(v):  # None: an optional name left empty (`token_env:`), none given
        raise ValueError(f"{v!r} is not an environment variable name (A-Z, 0-9, _)")
    return v


class TrackerTags(Strict):
    """Tags (labels, in some trackers) that mark an issue for the runner."""
    queue: str = "agent"
    needs_input: str = "agent-needs-input"
    failed: str = "agent-failed"
    # Next to the queue tag when the ticket is taken: a question to answer on the ticket, no merge request.
    # Who may start the agent is still read from the queue tag alone.
    research: str = "agent-research"
    merge: str = "agent-merge"

    @model_validator(mode="after")
    def _distinct(self) -> TrackerTags:
        names = [self.queue, self.needs_input, self.failed, self.research, self.merge]
        if len(set(names)) != len(names):
            raise ValueError(f"tags must be different, got {names}")
        return self


def _tag_name(v: str) -> str:
    if not v.strip() or v != v.strip():
        raise ValueError(f"a tag name must not be empty or start or end with a space, got {v!r}")
    return v


TagName = Annotated[str, BeforeValidator(_tag_name)]


class TagChange(Strict):
    """Tags the runner puts on a ticket and takes off it at one of its own steps."""
    add: list[TagName] = []
    remove: list[TagName] = []

    @model_validator(mode="after")
    def _clear(self) -> TagChange:
        for key in ("add", "remove"):
            names = getattr(self, key)
            if len(set(names)) != len(names):
                raise ValueError(f"{key} has duplicates: {names}")
        both = sorted(set(self.add) & set(self.remove))
        if both:
            raise ValueError(f"a tag cannot be both added and removed at the same step: {both}")
        return self

    @property
    def names(self) -> list[str]:
        return [*self.add, *self.remove]


class TagsOn(Strict):
    """`tracker.tags_on`: tags per step of the runner, on top of the state it moves the ticket to. Nothing by default.
    Only the runner's own steps are here: a move people make on the board is never seen by the runner."""
    # Every MR of the task is merged; one closed without merge sets none. Applies whether or not
    # tracker.states.merged moves the ticket; a ticket a person moved on before the merge is not the runner's then.
    # A ticket people worked on (a `/review` of their MRs) gets them too when all merged while still in Code Review.
    merged: TagChange = TagChange()
    # The answer to a research ticket is posted (each run, `/continue` included).
    answered: TagChange = TagChange()
    # A `/review` approved every merge request of the ticket. The tags it added come off once that approval no longer
    # stands: a later review does not approve them all, or an approval is taken back (new commits, another target, a
    # changed ticket). What it removed is not put back.
    approved: TagChange = TagChange()


class TrackerStates(Strict):
    """The tracker's names of the states a task moves through."""
    queued: str
    in_progress: str
    code_review: str
    # Where the ticket goes once every MR is merged. Most boards call it Testing; null leaves it in Code Review.
    merged: str | None = "Testing"
    # Where a research ticket goes once its answer is posted: unset, the code_review state, since the answer
    # waits for a person to read it the way an MR does. null leaves it in in_progress for a person to move.
    answered: str | None = None

    @property
    def answered_state(self) -> str | None:
        return self.answered if "answered" in self.model_fields_set else self.code_review


def _url(v: str) -> str:
    if not v.startswith(("https://", "http://")):
        raise ValueError("must start with https://")
    return v.rstrip("/")


class IssueTrackerConfig(Strict):
    """The `tracker:` section: what the runner needs from any issue tracker. A provider (youtrack.py)
    subclasses it with its own keys; `type` says which provider (integrations.py)."""
    type: str
    token_env: str  # name of the variable in secrets.env; each provider has its own default
    bot_user: str = Field(min_length=1)  # the bot's login: its own comments are never read as people's
    allowed_users: list[str] = Field(min_length=1)  # tracker logins who may start the agent with the queue tag
    platforms: dict[str, list[str]] = {}
    tags: TrackerTags = TrackerTags()
    tags_on: TagsOn = TagsOn()
    states: TrackerStates
    progress_comment: bool = True
    # The tracker's fields whose values decide which queued ticket starts first, the most significant first
    # ([Priority, Severity]): each by the position of its value in the field's own list, an empty value after every
    # other; tickets equal in all of them by when they were tagged. Empty: by when they were tagged alone.
    queue_order: list[str] = []

    _check_env = field_validator("token_env")(_env_name)

    @field_validator("queue_order")
    @classmethod
    def _queue_order(cls, v: list[str]) -> list[str]:
        for name in v:
            if not name.strip() or name.strip() != name:
                raise ValueError(f"tracker.queue_order: {name!r} is not a field name")
        if len(set(v)) != len(v):
            raise ValueError("tracker.queue_order names a field twice")
        return v

    @model_validator(mode="after")
    def _platforms(self) -> IssueTrackerConfig:
        from arceus_runner.platforms import runner_tags
        own = runner_tags(self.tags)
        seen: set[str] = set()
        for name, repos in self.platforms.items():
            key = name.strip().lower()
            if not key or key != name.lower():
                raise ValueError(f"tracker.platforms: {name!r} is not a tag name")
            if key in own:
                raise ValueError(f"tracker.platforms: {name!r} is one of the runner's own tags")
            if key in seen:
                raise ValueError(f"tracker.platforms: {name!r} is given twice")
            seen.add(key)
            if not repos or any(not r.strip() or r.strip() != r or r.startswith("/") for r in repos):
                raise ValueError(f"tracker.platforms.{name}: a list of repository paths in the workspace "
                                 f"(as `mobile/app-ios`), got {repos!r}")
        return self

    @model_validator(mode="after")
    def _users(self) -> IssueTrackerConfig:
        if self.bot_user in self.allowed_users:
            raise ValueError(f"allowed_users must not contain the bot itself ({self.bot_user})")
        if len(set(self.allowed_users)) != len(self.allowed_users):
            raise ValueError("allowed_users has duplicates")
        return self

    @model_validator(mode="after")
    def _own_tags(self) -> IssueTrackerConfig:
        # The runner's own tags drive what it does: the queue tag on a merged ticket would take it again.
        own = {self.tags.queue, self.tags.needs_input, self.tags.failed, self.tags.research, self.tags.merge}
        for step in TagsOn.model_fields:
            clash = sorted(own & set(getattr(self.tags_on, step).names))
            if clash:
                raise ValueError(f"tags_on.{step} must not use the runner's own tags (tracker.tags): {clash}")
        return self


class GitAuthor(Strict):
    name: str = Field(min_length=1)
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$")


class Approver(Strict):
    """A second account on the code host that approves merge requests for the review agent. The bot
    opens the MRs, and a host usually does not let an author approve their own (GitLab's default)."""
    user: str = Field(min_length=1)
    token_env: str  # its token in secrets.env

    _check_env = field_validator("token_env")(_env_name)


class CodeHostConfig(Strict):
    """The `code_host:` section: what the runner needs from any host of git repositories with merge
    requests. A provider (gitlab.py) subclasses it with its own keys; `type` says which provider."""
    type: str
    token_env: str  # name of the variable in secrets.env; each provider has its own default
    bot_user: str = Field(min_length=1)  # the bot's username: whose notes are its own, who a mention addresses
    git_author: GitAuthor
    exclude_repos: list[str] = []  # repositories of the scope the agent never gets
    branch_prefix: str = "agent/"
    mr_label: str = "agent"
    approver: Approver | None = None  # review_agent: who approves; without it the review only comments

    _check_env = field_validator("token_env")(_env_name)

    @field_validator("branch_prefix")
    @classmethod
    def _prefix(cls, v: str) -> str:
        if not v.endswith("/") or v.startswith("/") or " " in v:
            raise ValueError("must look like 'agent/'")
        return v

    @model_validator(mode="after")
    def _approver(self) -> CodeHostConfig:
        if self.approver and self.approver.user == self.bot_user:
            raise ValueError("approver.user must be another account than bot_user: the bot authors the MRs")
        if self.approver and self.approver.token_env == self.token_env:
            raise ValueError("approver.token_env must name the approver's own token, not the bot's")
        return self


class AdvisoryRegisterConfig(Strict):
    """The `secops.register:` section: which advisory register advisory triage reads (integrations.AdvisoryRegister).
    A provider (advisory_files.py) subclasses it with its own keys; `type` says which provider."""
    type: str
    token_env: str | None = None  # a register that needs a secret names it in secrets.env; the agent never sees it

    _check_env = field_validator("token_env")(_env_name)


def _provider_section(kind: str, example: str, lookup: str):
    """The section's provider model, picked by its `type:` (integrations.py: `lookup` finds it), validated as that
    model."""
    def pick(cls, value, handler):
        if not isinstance(value, dict):
            return handler(value)
        if "type" not in value:
            raise ValueError(f"type: required: which {kind} this is, e.g. {example}")
        from arceus_runner import integrations
        return getattr(integrations, lookup)(value["type"]).config.model_validate(value)
    return classmethod(pick)


class SlackNotify(Strict):
    """How often the runner writes to the project's channel (notify.py). Task transitions, questions and failures
    go as soon as they are seen; these are the routine ones."""
    summary_every: Duration = timedelta(minutes=30)     # what a running task did, only when it did something
    summaries_off_hours: bool = False                   # off hours the summary waits for the working day
    idle_after: Duration = timedelta(minutes=15)        # nothing to take this long, in working hours: said once
    question_reminder: Duration = timedelta(hours=24)   # an unanswered question or held text: again, in working hours
    # The tracker or code host unreachable this long, or the relevance classifier answering no call: a warning.
    service_down_after: Duration = timedelta(minutes=10)
    runner_lifecycle: bool = False                      # tell the runner's starts and stops (off: events.jsonl only)
    restart_quiet: Duration = timedelta(minutes=10)     # starts and stops closer than this are counted, not told
    daily_status: bool = True                           # one status at the start of each working day
    routine_expire: Duration = timedelta(hours=2)       # a summary not delivered by then is dropped as stale
    expire: Duration = timedelta(days=7)                # any other message


_SLACK_MEMBER = re.compile(r"^[UW][A-Z0-9]{2,}$")
WEBHOOK_URL = re.compile(r"^https://hooks\.slack(-gov)?\.com/services/[A-Za-z0-9_/-]+$")


class SlackConfig(Strict):
    token_env: str = "SLACK_BOT_TOKEN"  # name of the variable in secrets.env; there is rarely a reason to change it
    alerts_channel: str | None = Field(default=None, min_length=2)  # with the bot token: `check` finds the channel
    # The incoming webhook of the project's channel (its URL in secrets.env): where the runner reports.
    webhook_env: str | None = None
    # Tracker login -> Slack member ID (U0123ABCD): who a question, a failure or a held text mentions.
    people: dict[str, str] = {}
    notify: SlackNotify = SlackNotify()

    _check_env = field_validator("token_env", "webhook_env")(_env_name)

    @field_validator("people")
    @classmethod
    def _people(cls, v: dict[str, str]) -> dict[str, str]:
        bad = [f"{login}: {sid!r}" for login, sid in v.items() if not _SLACK_MEMBER.match(sid)]
        if bad:
            raise ValueError(f"Slack member IDs look like U0123ABCD (profile, ⋮, Copy member ID): {', '.join(bad)}")
        return v

    @model_validator(mode="after")
    def _something(self) -> SlackConfig:
        if not self.alerts_channel and not self.webhook_env:
            raise ValueError("needs webhook_env (where the runner reports) or alerts_channel, or remove the section")
        return self


class WorkingHours(Strict):
    days: list[Weekday] = Field(min_length=1)
    start: time = Field(alias="from")
    end: time = Field(alias="to")

    @model_validator(mode="after")
    def _order(self) -> WorkingHours:
        if self.start >= self.end:
            raise ValueError("'from' must be earlier than 'to'")
        return self


class Schedule(Strict):
    timezone: str = "Europe/Kyiv"
    working_hours: WorkingHours
    poll_working: Duration = timedelta(minutes=2)
    poll_off_hours: Duration = timedelta(minutes=10)
    poll_local: Duration = timedelta(minutes=2)
    poll_progress: Duration = timedelta(seconds=30)  # engine steps and agent activity: local files only
    progress_comment_every: Duration = timedelta(minutes=5)
    review_debounce: Duration = timedelta(minutes=5)


    @model_validator(mode="after")
    def _not_too_often(self) -> Schedule:
        """The tracker and the code host are the company's: asked no more often than once a minute, and the local
        pass (which follows tasks and reads their tickets) no more often than every half minute."""
        for name, least in (("poll_working", "1m"), ("poll_off_hours", "1m"), ("poll_local", "30s")):
            if getattr(self, name) < parse_duration(least):
                raise ValueError(f"{name} must be at least {least}")
        return self

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown time zone {v!r}") from None
        return v

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


class Backoff(Strict):
    start: Duration = timedelta(minutes=1)
    max: Duration = timedelta(minutes=15)
    jitter: float = Field(default=0.2, ge=0, lt=1)

    @model_validator(mode="after")
    def _start_within_max(self) -> Backoff:
        if not timedelta(0) < self.start <= self.max:
            raise ValueError("'start' must be more than 0 and no more than 'max'")
        return self


class HttpConfig(Strict):
    connect_timeout: Duration = timedelta(seconds=10)
    read_timeout: Duration = timedelta(seconds=30)
    slow_response: Duration = timedelta(seconds=10)
    backoff: Backoff = Backoff()


class Limits(Strict):
    max_review_rounds: int = Field(default=5, ge=1)        # rounds that changed code
    max_review_answers: int = Field(default=20, ge=1)      # rounds answered without a code change
    max_ci_fix_attempts: int = Field(default=3, ge=1)
    needs_input_reminder: Duration = timedelta(hours=24)
    needs_input_fail_after: Duration = timedelta(days=5)
    attempt_timeout: Duration = timedelta(hours=8)  # no sign of activity this long, no verdict: "agent hung"
    attempt_ceiling: Duration = timedelta(hours=24)  # no verdict this long, however busy: "ran out of time"
    agent_quiet_after: Duration = timedelta(minutes=20)  # nothing in the transcript this long: agent_quiet
    # How long after a failure a `/continue` comment on the ticket still resumes the task.
    continue_window: Duration = timedelta(days=14)



class HealthConfig(Strict):
    disk_warn_percent: int = Field(default=25, ge=1, le=99)
    disk_fail_percent: int = Field(default=10, ge=1, le=99)
    ram_warn_gb: float = Field(default=2, ge=0)
    token_expiry_warn_days: int = Field(default=14, ge=1)
    devstack_check: str | None = None

    @model_validator(mode="after")
    def _order(self) -> HealthConfig:
        if self.disk_fail_percent >= self.disk_warn_percent:
            raise ValueError("disk_fail_percent must be lower than disk_warn_percent")
        return self


def _expand(v: object) -> object:
    return Path(os.path.expanduser(v)) if isinstance(v, str) else v


ExpandedPath = Annotated[Path, BeforeValidator(_expand)]


class BulavaConfig(Strict):
    # The agent's fallback language for its reports, commits and MR summary. Bulava follows the
    # language of each message first; this applies when a message has none of its own.
    report_language: str = Field(default="English", min_length=2)
    codex_unavailable: Literal["fail", "wait"] = "fail"
    codex_unavailable_after_hours: int = Field(default=3, ge=1)
    mcp_config: ExpandedPath | None = Path("/opt/bulava-local/mcp.json")
    # The models and their depth. `auto` passes nothing: the engine's default depth (high) and the
    # CLI's default model for the server's account. Codex settings cover every Codex call of a task:
    # review, consultations, preflight and the report. A task keeps what it started with (the
    # engine's run-env); a change here applies to tasks dispatched after it.
    claude_model: str = Field(default="auto", pattern=MODEL_NAME)
    claude_effort: Literal["auto", "none", "low", "medium", "high", "xhigh", "max", "ultracode"] = "auto"
    codex_model: str = Field(default="auto", pattern=MODEL_NAME)
    codex_effort: Literal["auto", "low", "medium", "high", "xhigh", "max", "ultra"] = "auto"
    # How long the engine waits for a new session's hooks to confirm its run before it rolls the start
    # back (SUPERVISOR_HANDSHAKE_WAIT, the engine's own default 5 s). A cold Claude on a busy machine
    # takes longer, and a rolled-back start fails the ticket for a person.
    start_handshake_wait: Duration = timedelta(seconds=30)

    @field_validator("start_handshake_wait")
    @classmethod
    def _handshake(cls, v: timedelta) -> timedelta:
        if not timedelta(seconds=5) <= v <= timedelta(minutes=2):
            raise ValueError("between 5s and 2m")
        return v

    def model_env(self) -> dict[str, str]:
        """The engine's variables for every setting that is not `auto`."""
        chosen = {"SUPERVISOR_CLAUDE_MODEL": self.claude_model, "SUPERVISOR_CLAUDE_EFFORT": self.claude_effort,
                  "SUPERVISOR_CODEX_MODEL": self.codex_model, "SUPERVISOR_CODEX_EFFORT": self.codex_effort}
        return {k: v for k, v in chosen.items() if v != "auto"}

    def model_profile(self) -> dict[str, str]:
        """What was asked for, for the event log: `auto` stays `auto`, never a guess at the default."""
        return {"claude_model": self.claude_model, "claude_effort": self.claude_effort,
                "codex_model": self.codex_model, "codex_effort": self.codex_effort}


class SecurityConfig(Strict):
    """The security screen (screening.py): every text from people or CI is classified before the agent gets it."""
    # Tracker logins who release (`/security-allow <code>`) or reject a held text. Required in live mode.
    # Better a short list of people who answer for the client's data than everyone who may start the agent.
    reviewers: list[str] = []
    model: str = Field(default="auto", pattern=MODEL_NAME)  # the classifier's Claude model; auto: the CLI's default
    timeout: Duration = timedelta(minutes=3)


class RelevanceConfig(Strict):
    """Whether a person's comment is meant for the agent (relevance.py): a classifier says how likely it is, and the
    runner decides by the two thresholds. Off by default: where a comment is written alone decides."""
    # jev: TypeSafe's hosted classifier, which reads the comments people write. YAML reads a bare `off` as false.
    provider: Annotated[Literal["off", "jev"], BeforeValidator(lambda v: "off" if v is False else v)] = "off"
    # A version, not the jev-latest alias: TypeSafe moves the alias to each new release, and the thresholds below are
    # tuned on one version.
    model: str = Field(default="jev-1.14.0", pattern=MODEL_NAME)
    token_env: str = "TYPESAFE_API_KEY"  # the provider's API key in secrets.env
    timeout: Duration = timedelta(seconds=10)
    # A probability this high or higher: the comment is for the agent; this low or lower: it is not, and only then is
    # it kept from the agent. In between the runner is not sure: the comment goes to the agent, marked so in the log.
    addressed_at: float = Field(default=0.8, ge=0, le=1)
    not_addressed_at: float = Field(default=0.2, ge=0, le=1)

    _check_env = field_validator("token_env")(_env_name)

    @field_validator("timeout")
    @classmethod
    def _timeout(cls, v: timedelta) -> timedelta:
        if not timedelta(seconds=1) <= v <= timedelta(minutes=1):
            raise ValueError("between 1s and 1m: the runner waits for the answer in its tick")
        return v

    @model_validator(mode="after")
    def _order(self) -> RelevanceConfig:
        if self.not_addressed_at >= self.addressed_at:
            raise ValueError("not_addressed_at must be lower than addressed_at: in between, the runner is not sure")
        return self


# What a person reviews before merge whatever the review agent thinks of it: a changed file that matches
# one of these is never approved by the runner alone. A pattern without `/` matches the file name at any
# depth; `**` crosses folders, `*` does not.
# Changed files a person is always asked to look at, whatever the reviewer says: the security boundary and secrets.
# A short list on purpose (staging, STG: a list with Makefile, Dockerfile and package.json turned 7 of 9 clean
# reviews into "a person has to look", for verified changes the tickets asked for). Migrations are read with care
# instead: one that drops, rewrites or narrows data reaches a person through the reviewer (its prompt, point 3), one
# that only adds is a note for whoever deploys it (STG-42: an Alembic setup the ticket asked for, held by path).
ATTENTION_PATHS = [
    "**/auth/**", "*auth*", "*permission*", "*security*", "*crypt*", "*secret*", ".env*",
]
# Files the reviewer is told to read with extra care. They reach a person only when the reviewer names them by the
# rules of its prompt (point 3): a deployment or production change of substance, a major runtime upgrade, a removed or
# weakened check.
REVIEW_HINT_PATHS = [
    # CI, build and delivery
    ".gitlab-ci.yml", ".github/**", "Jenkinsfile", "Dockerfile*", "docker-compose*", "compose*.y*ml", "Makefile",
    "*.tf", "**/helm/**", "**/k8s/**", "**/deploy/**", "**/infra/**",
    # dependencies
    "requirements*.txt", "pyproject.toml", "setup.py", "setup.cfg", "package.json", "*.lock", "package-lock.json",
    "go.mod", "Gemfile", "pom.xml", "build.gradle*",
    # configuration
    "settings*.py", "**/settings/**", "*.ini", "*.conf", "*.cfg",
    # schema and stored data
    "**/migrations/**", "*.sql",
]
# Ordinary test code: left out of the default ATTENTION_PATHS (`test_auth.py` is not the auth boundary). A list set in
# config.yaml applies to tests as well.
TEST_PATHS = ["**/tests/**", "**/test/**", "**/__tests__/**", "**/e2e/**", "e2e/**", "tests/**", "test/**",
              "test_*", "*_test.*", "*.spec.*", "*.test.*", "conftest.py"]
# Prose: left out of the default ATTENTION_PATHS the same way (`docs/auth.md` describes the boundary, it is not it).
DOC_PATHS = ["*.md", "*.rst", "docs/**", "**/docs/**"]


class RepoChecks(Strict):
    """What a review needs to see of one repository's build and tests (review_agent.repos). The runner decides by
    these, whatever the reviewer writes, so a repository's rules hold for every review of it."""
    # none: nothing is built from the repository in a review (its image is built at deploy, it is configuration):
    # a build the reviewer did not run then stops nothing. A build the reviewer saw fail still does.
    build: Literal["required", "none"] = "required"
    # none: the repository's own tests are not part of a review here (it has none, or another repository's tests
    # exercise it): tests the reviewer did not run then stop nothing. Tests it saw fail still do.
    tests: Literal["required", "none"] = "required"
    # Jobs of the reviewed commit's CI run that stand for the build and the tests when the reviewer cannot run them
    # itself (a private image, a service it cannot reach): job names, `*` and `?` allowed. They count when at least one
    # job of the run matches and every matching job succeeded; the note names them. Empty: only what the reviewer
    # ran counts.
    ci_build_jobs: list[str] = []
    ci_test_jobs: list[str] = []

    @field_validator("ci_build_jobs", "ci_test_jobs")
    @classmethod
    def _jobs(cls, v: list[str]) -> list[str]:
        if any(not p.strip() for p in v):
            raise ValueError("job names: no empty ones")
        return v


class ReviewAgentConfig(Strict):
    """The review agent (code_review.py): a person writes `command` (or mentions the tracker bot and says
    `review`) on a ticket in Code Review, and a separate Bulava task reviews the task's open MRs against
    the ticket, or the merge requests a ticket people worked on links to. The runner approves only what the review
    passed and the rules below allow; anything else gets a note saying why. Off by default: with it off, such a
    comment is an ordinary comment."""
    enabled: bool = False
    command: str = Field(default="/review", pattern=r"^/[a-z][a-z0-9-]*$")
    attention_paths: list[str] = ATTENTION_PATHS
    review_hint_paths: list[str] = REVIEW_HINT_PATHS
    # true: an MR is approved only when the code host's newest CI run is for the reviewed commit and passed.
    require_green_ci: bool = True
    timeout: Duration = timedelta(hours=2)  # the review's run; past it the run is stopped, nothing approved
    max_suggestions: int = Field(default=5, ge=0, le=20)  # non-blocking ideas per MR the reviewer may list
    max_per_ticket: int = Field(default=10, ge=1)  # reviews of one ticket, refused or not
    # A review that finds something to change sends it to the agent that wrote the code, and once the agent has
    # pushed new commits the runner reviews them again, without anyone asking. This many times per ticket;
    # after that a person takes over. 0: findings only go back when a person passes them on.
    fix_rounds: int = Field(default=3, ge=0, le=10)
    # The build and tests each repository needs, by its path in the code host's group (`services/api`; `*` and `?`
    # allowed, `services/*`). The exact path wins, then the first pattern in the order written; a repository none
    # matches needs both, from the reviewer.
    repos: dict[str, RepoChecks] = {}


    @field_validator("command")
    @classmethod
    def _command(cls, v: str) -> str:
        if v in ("/continue", "/security-allow", "/security-reject"):
            raise ValueError(f"{v} is already a command of the runner")
        return v

    @field_validator("repos")
    @classmethod
    def _repos(cls, v: dict[str, RepoChecks]) -> dict[str, RepoChecks]:
        if any(not p.strip() or p != p.strip("/ ") for p in v):
            raise ValueError("repositories: paths in the group, no empty ones, none starting or ending with /")
        return v

    def checks(self, repo: str) -> RepoChecks:
        """The rules for the repository at this path in the group."""
        if repo in self.repos:
            return self.repos[repo]
        return next((c for p, c in self.repos.items() if fnmatch.fnmatchcase(repo, p)), RepoChecks())

    @field_validator("attention_paths", "review_hint_paths")
    @classmethod
    def _paths(cls, v: list[str]) -> list[str]:
        if any(not p.strip() or p.startswith("/") for p in v):
            raise ValueError("patterns are relative to the repository: no empty ones, none starting with /")
        return v


class RunSchedule(Strict):
    """When a background agent queues a run by itself: these days, at this time of `schedule.timezone`."""
    days: list[Weekday] = Field(min_length=1)
    at: time


class QaConfig(Strict):
    """The agent tests the whole platform (qa.py) by test scenarios (qa_scenarios.py), each a name, an instructions
    file and a schedule of its own, kept in runner.db and made in the console or with `arceus-runner qa scenario`.
    The console's button, `arceus-runner qa run` or a scenario's schedule queues a run; a Bulava task of its own tests
    the platform by the scenario's instructions with the workspace's code at hand; each run gets a report of its own
    under `reports`, served on `address:port` (an SSH tunnel, like Grafana)."""
    enabled: bool = False
    # The first scenario's file: the platform's URL, its test accounts and what to test, in any shape. Each scenario
    # made later has its own beside it, in `scenarios/<n>.md`. Read when a run starts and kept with the run, so a later
    # edit never changes what a run was asked.
    instructions: ExpandedPath = Path("~/arceus/data/qa/instructions.md").expanduser()
    reports: ExpandedPath = Path("~/arceus/data/qa/runs").expanduser()
    # A folder of the test runs' own, outside paths.workspace: a run then reads the code there, in a checkout of each
    # repository at its default branch that borrows the clone's objects (git clone --shared), and works beside a ticket.
    # None: runs share the workspace and take turns with tickets.
    workspace: ExpandedPath | None = None
    max_scenarios: int = Field(default=20, ge=1, le=100)  # scenarios that exist at once, deleted ones not counted
    timeout: Duration = timedelta(hours=8)  # the run's own; past it the run is stopped and reported as unfinished
    # How much of the agent's report one run keeps. They guard the report page and the disk against an agent that
    # runs away, not the testing: raise them for long instructions. The agent is told them; whatever goes past one is
    # left out and the report names it, so the run is never "No problems found".
    max_checks: int = Field(default=1000, ge=1, le=10_000)    # entries of `tested`
    max_findings: int = Field(default=300, ge=1, le=2_000)
    max_files: int = Field(default=1000, ge=1, le=10_000)     # screenshots and recordings
    max_report_mb: int = Field(default=8, ge=1, le=64)        # findings.json itself
    max_media_mb: int = Field(default=1024, ge=1, le=20_480)  # all screenshots and recordings together
    max_note_chars: int = Field(default=1500, ge=50, le=50_000)      # a check's or case's note: why it was blocked
    max_summary_chars: int = Field(default=1500, ge=50, le=50_000)   # the run's summary on the report
    max_blocked_chars: int = Field(default=1500, ge=50, le=50_000)   # why the agent could not test at all
    max_step_chars: int = Field(default=500, ge=50, le=50_000)       # one step to reproduce a finding
    max_expected_chars: int = Field(default=1500, ge=50, le=50_000)  # a finding's expected and actual, each
    max_cause_chars: int = Field(default=2000, ge=50, le=50_000)     # a finding's likely cause
    max_spec_chars: int = Field(default=1000, ge=50, le=50_000)      # the requirement's quoted text
    address: str = "127.0.0.1"            # the reports page; never open it outside
    port: int = Field(default=3300, ge=0, le=65535)  # 0: any free port (tests). Loki has 3100, Grafana 3000


def _repo_patterns(v: list[str]) -> list[str]:
    if any(not p.strip() or p.startswith("/") or p.count(":") > 1 for p in v):
        raise ValueError("patterns are paths in the group, `repo` or `repo:path`: no empty ones, none starting "
                         "with /, at most one :")
    return v


class ArchitectConfig(Strict):
    """The agent reviews how the code fits together (architect.py): `arceus-runner arch run`, or `schedule`, queues
    a review of the repositories that changed since the last one; each run gets a report of its own under `reports`,
    and what it finds is kept across runs for a person to decide on, on the reports page at `address:port`."""
    enabled: bool = False
    # Optional: the runner's own criteria stand without it. What to look at harder, what to leave alone, the team's
    # rules. Read when a run starts and kept with the run.
    instructions: ExpandedPath = Path("~/arceus/data/architect/instructions.md").expanduser()
    reports: ExpandedPath = Path("~/arceus/data/architect/runs").expanduser()
    schedule: RunSchedule | None = None   # none: runs start only by the command
    timeout: Duration = timedelta(hours=4)
    # Which repositories of the group are reviewed at all: patterns of their paths in the group. Empty: every one.
    repos: list[str] = []
    # `<repository pattern>` or `<repository pattern>:<path pattern>`: never reviewed, not even read as a change
    # (generated code, vendored copies, dependencies kept in the group).
    skip: list[str] = []
    # The same patterns: code the team builds on but does not own (an upstream platform, a fork kept in step with
    # its origin). Read for context; a finding never asks to change it, and a change the team made inside it is a
    # finding when it could have lived outside, where the next upgrade will not undo it.
    not_ours: list[str] = []
    # The first review, with nothing to compare with, looks at what changed in this long before it.
    first_look: Duration = timedelta(days=30)
    max_findings: int = Field(default=7, ge=1, le=20)
    # Codex reads the findings against the code before the report goes out and says whether each holds.
    second_opinion: bool = True
    second_opinion_timeout: Duration = timedelta(minutes=20)
    address: str = "127.0.0.1"            # the reports page; never open it outside
    port: int = Field(default=3301, ge=0, le=65535)  # 0: any free port (tests). The test runs' page has 3300

    _patterns = field_validator("repos", "skip", "not_ours")(_repo_patterns)


class SecOpsConfig(Strict):
    """The agent reads the code against the open advisories of the company's advisory register (secops.py):
    `arceus-runner secops run`, or `schedule`, queues a triage run; the agent gives a verdict per advisory and
    repository, the runner sends them to the register when `post` says so, and each run gets a report under
    `reports`, served on `address:port` while the console is off (with it on, its section shows them)."""
    enabled: bool = False
    # `register:` in config.yaml (`register` is a name pydantic keeps): `type` and the provider's keys
    register_section: AdvisoryRegisterConfig | None = Field(default=None, alias="register")
    # Optional: the team's notes on its stack (what is deployed where, which repositories are legacy).
    instructions: ExpandedPath = Path("~/arceus/data/secops/instructions.md").expanduser()
    reports: ExpandedPath = Path("~/arceus/data/secops/runs").expanduser()
    schedule: RunSchedule | None = None   # none: runs start only by the command
    timeout: Duration = timedelta(hours=4)
    repos: list[str] = []   # which repositories are checked: patterns as architect.repos; empty: every one
    skip: list[str] = []    # never checked
    post: bool = False      # false: the verdicts stay in the run's report; true: they go to the register
    slack: bool = False     # false: the project's channel hears nothing of these runs (events.jsonl still has them)
    address: str = "127.0.0.1"            # the reports page; never open it outside
    port: int = Field(default=3302, ge=0, le=65535)

    _patterns = field_validator("repos", "skip")(_repo_patterns)
    _register = field_validator("register_section", mode="wrap")(
        _provider_section("advisory register", "files", "register_type"))

    @model_validator(mode="after")
    def _required(self) -> SecOpsConfig:
        if self.enabled and self.register_section is None:
            raise ValueError("register: required when enabled: which advisory register to read, like "
                             "{type: files, advisories: ~/arceus/data/secops/advisories}")
        return self


class CleanupProtect(Strict):
    """What cleanup never touches, besides the observability stack and anything labelled arceus.keep=true."""
    compose_projects: list[str] = []  # e.g. the project's dev stack: [acme-dev]
    containers: list[str] = []        # container names
    volumes: list[str] = []           # volume names
    # Images by repository or tag, shell patterns (`postgres`, `node:*`, `registry.example.com/base/*`): never
    # removed by any rule, a task's label included.
    images: list[str] = []


class CleanupConfig(Strict):
    """cleanup.py: what agents leave behind (containers, test data, dirty trees, dev servers), removed when
    it provably belongs to a task that is over. Everything else is only reported."""
    enabled: bool = True
    # report: work out and log what would go, change nothing. act: remove it. `mode: observe` is always report.
    mode: Literal["report", "act"] = "report"
    idle_after: Duration = timedelta(minutes=15)   # the workspace free and no work waiting this long: a pass
    min_interval: Duration = timedelta(hours=6)    # never more often than this on idle alone
    force_every: Duration = timedelta(hours=24)    # a pass at least this often, busy or not
    retry_after: Duration = timedelta(hours=1)     # after a pass with errors (doubles each time), and on low disk
    max_duration: Duration = timedelta(minutes=10)
    stopped_after: Duration = timedelta(minutes=30)  # an exited container this long is a leftover, not a step
    # A task that waits (a review, an answer, `/continue`) this long with no work loses what can be made again:
    # containers and volumes marked `arceus.disposable=true` (or run with `--rm`), its networks, images and dev
    # servers. Its other containers and volumes, branch, uncommitted files and notes stay. None: all kept until
    # the task is over.
    release_after: Duration | None = None
    # An anonymous volume no container (running or stopped) has used this long, that a task's labelled container
    # was seen using: what `docker rm` without `-v` leaves. It goes by that task's rules (over, or waiting with the
    # container marked disposable). None: only counted in the report.
    orphaned_volumes_after: Duration | None = timedelta(hours=24)
    # Also anonymous volumes no task's container was seen using, host-wide, as `docker volume prune` does. Such a
    # volume can still be mounted by its ID and may hold the only copy of something: only when that is accepted.
    prune_unowned_volumes: bool = False
    # Build cache no build has used this long goes (`docker builder prune --all --filter until=`). None: only its
    # size is reported. In days, not hours: the next build after a prune downloads and builds it all again.
    build_cache_after: Duration | None = timedelta(days=7)
    # Untagged (dangling) images made this long ago that no container uses, stopped ones included, and nothing
    # labels for a task or protects: each removed by its ID. None: only counted.
    dangling_images_after: Duration | None = timedelta(days=7)
    # Tagged images without a task label made this long ago that no container uses: base images, another
    # project's, the dev stack's. Age is when the image was made, not when it was last used: a base image pulled
    # long ago goes whenever no container uses it. None (the default): only reported.
    unused_images_after: Duration | None = None
    keep_media: Duration = timedelta(days=14)     # .arceus/media/<KEY> after the task is over
    keep_notes: Duration = timedelta(days=90)     # .arceus/notes/<KEY>: reviewers ask weeks later
    stash: bool = True       # uncommitted leftovers on a finished task's branch go to `git stash`
    branches: bool = True    # local branches of finished tasks, when the code host has their commits
    processes: bool = True   # dev servers whose agent session is gone
    # advise: Claude (no tools) comments on what the rules cannot place. YAML reads a bare `off` as false.
    llm: Annotated[Literal["off", "advise"], BeforeValidator(lambda v: "off" if v is False else v)] = "off"
    llm_model: str = Field(default="auto", pattern=MODEL_NAME)
    llm_timeout: Duration = timedelta(minutes=3)
    protect: CleanupProtect = CleanupProtect()

    @field_validator("release_after")
    @classmethod
    def _release_after(cls, v: timedelta | None) -> timedelta | None:
        if v is not None and v < timedelta(hours=1):
            raise ValueError("at least 1h: a shorter wait is a pause between two answers, not a task left waiting")
        return v

    @field_validator("build_cache_after", "dangling_images_after", "unused_images_after")
    @classmethod
    def _image_age(cls, v: timedelta | None) -> timedelta | None:
        if v is not None and v < timedelta(days=1):
            raise ValueError("at least 1d: what goes is downloaded and built again by the next task")
        return v

    @field_validator("orphaned_volumes_after")
    @classmethod
    def _orphaned_after(cls, v: timedelta | None) -> timedelta | None:
        if v is not None and v < timedelta(hours=1):
            raise ValueError("at least 1h: a stack being recreated leaves its volumes unused for a moment")
        return v


PRIVATE_NETWORKS = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.1/32"]


class ConsoleConfig(Strict):
    """The web console (console/ beside the runner, setup.sh's `console` phase): one address with a sign-in for the
    status, the test runs, the architecture reviews, advisory triage, Grafana, the settings and the operations. nginx
    listens on `port` on every address of the machine; whatever is in front of it (a load balancer that ends TLS)
    forwards `public_url` there. While it is on, the runner does not serve the old report pages on qa.port,
    architect.port and secops.port."""
    enabled: bool = False
    public_url: str | None = Field(default=None, pattern=r"^https?://[^/\s?#]+$")  # https://console.example.com
    port: int = Field(default=80, ge=1, le=65535)
    # The address nginx listens on. None: every address of the machine, for a load balancer elsewhere. A reverse
    # proxy on the same machine (Traefik in Docker) reaches it on the Docker bridge's gateway, e.g. 172.18.0.1, and
    # then nothing outside reaches the port past it.
    listen: str | None = None
    # nginx speaks TLS on `port`, with a certificate setup.sh makes for it: for a load balancer that talks HTTPS to
    # its backends (and, as they usually do, does not check the backend's certificate). Off: plain HTTP.
    tls: bool = False
    # Who may say who the visitor is (X-Forwarded-For): the proxies in front of nginx. Anything else is the visitor.
    trusted_proxies: list[str] = PRIVATE_NETWORKS
    session_idle: Duration = timedelta(hours=24)   # signed out after this long without a page opened
    session_max: Duration = timedelta(days=14)     # and after this long in any case

    @field_validator("listen")
    @classmethod
    def _listen(cls, v: str | None) -> str | None:
        import ipaddress
        if v is None:
            return v
        try:
            return str(ipaddress.ip_address(v))
        except ValueError:
            raise ValueError(f"{v!r} is not an IP address of this machine, like 127.0.0.1 or 172.18.0.1") from None

    @field_validator("trusted_proxies")
    @classmethod
    def _networks(cls, v: list[str]) -> list[str]:
        import ipaddress
        for net in v:
            try:
                ipaddress.ip_network(net, strict=False)
            except ValueError:
                raise ValueError(f"{net!r} is not an address or a network like 10.0.0.0/8") from None
        return v

    @model_validator(mode="after")
    def _url(self) -> ConsoleConfig:
        if self.enabled and not self.public_url:
            raise ValueError("public_url: required when the console is on: the address people open, "
                             "like https://console.example.com")
        return self


_SLACK_CHANNEL = re.compile(r"^[CG][A-Z0-9]{2,}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _channels(v: list[str]) -> list[str]:
    bad = [c for c in v if not _SLACK_CHANNEL.match(c)]
    if bad:
        raise ValueError(f"Slack channel IDs look like C0123ABCD (channel details, at the bottom): {', '.join(bad)}")
    return v


def _emails(v: list[str]) -> list[str]:
    bad = [e for e in v if not _EMAIL.match(e)]
    if bad:
        raise ValueError(f"expected e-mail addresses, got {', '.join(map(repr, bad))}")
    out = [e.lower() for e in v]
    if len(set(out)) != len(out):
        raise ValueError("has duplicates")
    return out


class AssistantSlack(Strict):
    """The assistant in Slack, over Socket Mode (the server opens the connection; nothing listens on the internet).
    Its two tokens are SLACK_APP_TOKEN (xapp-…, connections:write) and SLACK_BOT_TOKEN (xoxb-…) in assistant.env."""
    web_url: str = Field(default="", pattern=r"^(https?://\S+)?$")
    read_channels: list[str] = []
    internal_channels: list[str] = []
    listen_channels: list[str] = []
    partner_channels: list[str] = []
    creator_channels: list[str] = []
    creator_domain: str = Field(default="", pattern=r"^([a-z0-9-]+\.)+[a-z]{2,}$|^$")
    history_days: int = Field(default=120, ge=1, le=3650)
    call_names: list[str] = []

    _check_channels = field_validator("read_channels", "internal_channels", "listen_channels", "partner_channels",
                                      "creator_channels")(_channels)

    @model_validator(mode="after")
    def _creators(self) -> AssistantSlack:
        if bool(self.creator_channels) != bool(self.creator_domain):
            raise ValueError("creator_channels and creator_domain go together: members of those channels with an "
                             "e-mail of that domain may have tickets made")
        both = set(self.listen_channels) & set(self.partner_channels)
        if both:
            raise ValueError(f"a channel is either listened to or a partner's, not both: {', '.join(sorted(both))}")
        return self


class AssistantYouTrack(Strict):
    """Where the tickets the assistant drafts are made: the tracker's own address (tracker.url), from the bot account
    whose token is YOUTRACK_TOKEN in assistant.env. Without the token she still drafts them; nobody can make them."""
    project: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    board: str = ""
    queue_tag: str = ""
    state_field: str = Field(default="State", min_length=1)
    queued_state: str = Field(default="To Do", min_length=1)
    type_field: str = ""
    types: dict[Literal["bug", "feature", "research"], str] = {"bug": "Bug", "feature": "Feature",
                                                                "research": "Task"}


class AssistantTicketEngine(Strict):
    """Tickets written and checked by the assistant's own Night Shift desk (assistant/deploy/ticket-engine)."""
    bridge: str = Field(pattern=r"^\S+( \S+)*$")
    timeout: Duration = timedelta(minutes=25)


class AssistantConfig(Strict):
    """The project's assistant (assistant/ beside the runner): a web chat behind the console at /assistant/ and,
    with `slack`, a colleague in the project's Slack. It reads the code (a read-only mirror), the project's tickets
    and channels, drafts tickets for the factory and tells how the factory works from this file.
    Its own process (arceus-assistant@<run user>), set up by setup.sh's `assistant` phase. Its tokens are in
    `secrets` (assistant.env), never here."""
    enabled: bool = False
    project: str = ""
    name: str = Field(default="Assistant", min_length=1)
    gender: Literal["f", "m"] = "f"
    intro: str = ""
    persona_file: ExpandedPath | None = None
    knowledge_file: ExpandedPath | None = None
    home: ExpandedPath = Field(default="~/assistant", validate_default=True)
    secrets: ExpandedPath = Field(default="~/arceus/data/assistant.env", validate_default=True)
    port: int = Field(default=8190, ge=1024, le=65535)
    web: bool = True
    allowed_users: list[str] = []
    ticket_creators: list[str] = []
    expert: str = Field(default="", pattern=r"^([^@\s]+@[^@\s]+\.[^@\s]+)?$")
    expert_name: str = Field(default="the project's expert", min_length=2)
    provider: Literal["claude", "codex"] = "claude"
    auth: Literal["subscription", "api_key"] = "subscription"
    key_owner: str = Field(default="", max_length=200)
    model: str = Field(default="sonnet", pattern=MODEL_NAME)
    codex_model: str = Field(default="gpt-6.1-terra", pattern=MODEL_NAME)
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    reply_timeout: Duration = timedelta(minutes=10)
    voice_model: str = Field(default="medium", pattern=r"^[a-z0-9.-]*$")
    claude_bin: str = Field(default="claude", min_length=1)
    codex_bin: str = Field(default="codex", min_length=1)
    youtrack: AssistantYouTrack | None = None
    ticket_engine: AssistantTicketEngine | None = None
    slack: AssistantSlack | None = None

    _check_emails = field_validator("allowed_users", "ticket_creators")(_emails)

    @field_validator("expert")
    @classmethod
    def _expert(cls, v: str) -> str:
        return v.lower()

    @model_validator(mode="after")
    def _who(self) -> AssistantConfig:
        if self.enabled and self.web and not self.allowed_users:
            raise ValueError("allowed_users: name who may open the web chat (console e-mails), or set web: false; "
                             "the console may show other projects' people too")
        return self


class MetricsConfig(Strict):
    enabled: bool = True
    address: str = "127.0.0.1"  # Prometheus scrapes it on the same machine; never open it outside
    port: int = Field(default=9464, ge=0, le=65535)  # 0: any free port (tests)


class Paths(Strict):
    workspace: ExpandedPath = Path("~/arceus/workspace").expanduser()
    bulava: ExpandedPath = Path("/opt/bulava/engine")  # the engine folder: bin/dispatch.sh lives in it
    bulava_state: ExpandedPath = Path("~/.claude/supervisor").expanduser()
    bulava_env: ExpandedPath = Path("~/arceus/data/bulava.env").expanduser()
    secrets: ExpandedPath = Path("~/arceus/data/secrets.env").expanduser()
    db: ExpandedPath = Path("~/arceus/data/runner.db").expanduser()
    events: ExpandedPath = Path("~/arceus/data/events.jsonl").expanduser()
    # The project's own notes for the agent, put into the workspace's AGENTS.md (texts.home_files)
    project_notes: ExpandedPath | None = None


class Config(Strict):
    project: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    # observe: read the tracker and the code host, log what would happen, change nothing.
    # live: take tasks, run Bulava, push the reviewed commit and open MRs.
    mode: Literal["observe", "live"] = "observe"
    tracker: IssueTrackerConfig
    code_host: CodeHostConfig
    slack: SlackConfig | None = None
    schedule: Schedule
    http: HttpConfig = HttpConfig()
    limits: Limits = Limits()
    health: HealthConfig = HealthConfig()
    bulava: BulavaConfig = BulavaConfig()
    security: SecurityConfig = SecurityConfig()
    relevance: RelevanceConfig = RelevanceConfig()
    review_agent: ReviewAgentConfig = ReviewAgentConfig()
    qa: QaConfig = QaConfig()
    architect: ArchitectConfig = ArchitectConfig()
    secops: SecOpsConfig = SecOpsConfig()
    cleanup: CleanupConfig = CleanupConfig()
    console: ConsoleConfig = ConsoleConfig()
    assistant: AssistantConfig = AssistantConfig()
    metrics: MetricsConfig = MetricsConfig()
    paths: Paths = Paths()

    _tracker = field_validator("tracker", mode="wrap")(_provider_section("issue tracker", "youtrack", "tracker_type"))
    _code_host = field_validator("code_host", mode="wrap")(_provider_section("code host", "gitlab", "code_host_type"))

    @model_validator(mode="after")
    def _security(self) -> Config:
        s = self.security
        if self.mode == "live" and not s.reviewers:
            raise ValueError("security.reviewers: required in live mode: the tracker logins who decide on a text "
                             "the security screen held")
        if self.tracker.bot_user in s.reviewers:
            raise ValueError(f"security.reviewers must not contain the bot itself ({self.tracker.bot_user})")
        if len(set(s.reviewers)) != len(s.reviewers):
            raise ValueError("security.reviewers has duplicates")
        return self

    @model_validator(mode="after")
    def _assistant(self) -> Config:
        a = self.assistant
        if a.enabled and a.youtrack and self.tracker.type != "youtrack":
            raise ValueError(f"assistant.youtrack: the assistant makes tickets in YouTrack only; this tracker is "
                             f"{self.tracker.type}")
        if a.secrets == self.paths.secrets:
            raise ValueError("assistant.secrets must be a file of its own, not the runner's secrets.env: the runner "
                             "and its agents must never get the assistant's keys")
        return self

    @model_validator(mode="after")
    def _qa_workspace(self) -> Config:
        own = self.qa.workspace
        if own is None:
            return self
        own, ws = own.resolve(), self.paths.workspace.resolve()
        if own == ws or own.is_relative_to(ws) or ws.is_relative_to(own):
            raise ValueError(f"qa.workspace ({own}) must be a folder of its own beside paths.workspace ({ws}), not "
                             "it, inside it or above it: a ticket's agent works there")
        return self

    @model_validator(mode="after")
    def _report_ports(self) -> Config:
        seen: dict[tuple[str, int], str] = {}
        for name in ("qa", "architect", "secops"):
            s = getattr(self, name)
            if not (s.enabled and s.port):
                continue
            if (s.address, s.port) in seen:
                raise ValueError(f"{seen[s.address, s.port]}.port and {name}.port are both {s.port}: each reports "
                                 "page needs a port of its own")
            seen[s.address, s.port] = name
        return self


class ConfigError(Exception):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("\n".join(problems))


def _format(err: ValidationError) -> list[str]:
    out = []
    for e in err.errors():
        where = ".".join(str(p) for p in e["loc"]) or "(top level)"
        msg = e["msg"].removeprefix("Value error, ")
        if e["type"] == "extra_forbidden":
            msg = "unknown key (typo?)"
        elif e["type"] == "missing":
            msg = "required"
        out.append(f"{where}: {msg}")
    return out


def load_config(path: Path) -> Config:
    path = path.expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError([f"{path}: file not found"]) from None
    return parse_config(text, path)


_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)  # libyaml where PyYAML was built with it: the same safe
                                                         # loading, several times faster than the pure Python one


def load_yaml(text: str):
    """yaml.safe_load, through libyaml when it is there. Raises yaml.YAMLError as safe_load does."""
    return yaml.load(text, Loader=_LOADER)


def parse_config(text: str, path: Path | str = "config.yaml") -> Config:
    """config.yaml's text as the runner reads it: the same YAML loader, the same checks, the same words for what is
    wrong. The web console checks an edit with this before it writes the file."""
    try:
        raw = load_yaml(text)
    except yaml.YAMLError as e:
        raise ConfigError([f"{path}: not valid YAML: {e}"]) from None
    if not isinstance(raw, dict):
        raise ConfigError([f"{path}: expected a mapping at the top level"])
    try:
        return Config.model_validate(raw)
    except ValidationError as e:
        raise ConfigError(_format(e)) from None


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a systemd-style KEY=VALUE file. Comments and blank lines are skipped."""
    out: dict[str, str] = {}
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if not sep or not _ENV_NAME.match(key):
            raise ConfigError([f"{path}:{n}: expected KEY=VALUE"])
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


@dataclass(frozen=True)
class Secrets:
    tracker: str
    code_host: str
    slack: str | None
    approver: str | None = None  # code_host.approver's token
    slack_webhook: str | None = None  # slack.webhook_env's URL: a secret as a whole and by its last part
    register: str | None = None  # secops.register.token_env's, for an advisory register that names one
    relevance: str | None = None  # relevance.token_env's, with relevance.provider: jev in live mode, if it is set

    def values(self) -> list[str]:
        hook = [self.slack_webhook, self.slack_webhook.rstrip("/").rsplit("/", 1)[-1]] if self.slack_webhook else []
        return [v for v in (self.tracker, self.code_host, self.slack, self.approver, self.register, self.relevance,
                            *hook) if v]

    def __repr__(self) -> str:  # never print tokens by accident
        return "Secrets(<redacted>)"


def load_secrets(cfg: Config, environ: dict[str, str] | None = None) -> Secrets:
    """Tokens come from paths.secrets; the process environment is a fallback for development.

    The runner reads the file itself instead of getting it through systemd's
    EnvironmentFile, so the tokens never sit in its environment and are not
    inherited by Bulava or any other child process.
    """
    environ = dict(os.environ if environ is None else environ)
    problems: list[str] = []
    file_values: dict[str, str] = {}
    path = cfg.paths.secrets
    if path.exists():
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            problems.append(f"{path}: permissions are {mode:o}, must be 600")
        file_values = read_env_file(path)

    def get(name: str) -> str | None:
        return file_values.get(name) or environ.get(name) or None

    wanted = {"tracker": cfg.tracker.token_env, "code_host": cfg.code_host.token_env}
    if cfg.slack and cfg.slack.alerts_channel:
        wanted["slack"] = cfg.slack.token_env
    if cfg.code_host.approver:
        wanted["code_host.approver"] = cfg.code_host.approver.token_env
    if cfg.secops.enabled and cfg.secops.register_section.token_env:
        wanted["secops.register"] = cfg.secops.register_section.token_env
    # Read when live work asks the classifier (loop.run), never required: without it the runner reads comments as
    # with the classifier off, and its health and `check` say why.
    relevance = get(cfg.relevance.token_env) if cfg.relevance.provider == "jev" and cfg.mode == "live" else None
    found = {k: get(v) for k, v in wanted.items()}
    for k, v in wanted.items():
        if not found[k]:
            problems.append(f"{k}.token_env: {v} is not set in {path} or the environment")
    webhook = None
    if cfg.slack and cfg.slack.webhook_env:
        webhook = get(cfg.slack.webhook_env)
        if not webhook:
            problems.append(f"slack.webhook_env: {cfg.slack.webhook_env} is not set in {path} or the environment")
        elif not WEBHOOK_URL.match(webhook):
            # Not the URL itself: it is a secret, and this goes to a terminal.
            problems.append(f"slack.webhook_env: {cfg.slack.webhook_env} is not a Slack incoming webhook "
                            "(https://hooks.slack.com/services/…); a Workflow Builder trigger takes other messages")
    if problems:
        raise ConfigError(problems)
    return Secrets(tracker=found["tracker"], code_host=found["code_host"], slack=found.get("slack"),
                   approver=found.get("code_host.approver"), slack_webhook=webhook,
                   register=found.get("secops.register"), relevance=relevance)
