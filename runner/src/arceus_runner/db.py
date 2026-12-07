"""SQLite state of the runner. Its schema is the numbered migrations in schema.py, applied by Store.migrate."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sqlite3
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from arceus_runner.integrations import Waiting
from arceus_runner.schema import MIGRATIONS

# Runner task states. Active ones hold the agent; the rest (needs_input, code_review, security_hold, failed, done,
# stopped) wait on people or are over. security_hold: a text for the agent waits for a security reviewer
# (screening.py); nothing runs meanwhile.
ACTIVE_STATES = ("claimed", "dispatched", "publishing")


class AlreadyRunning(Exception):
    pass


class FindingChanged(Exception):
    """A decision taken on a page older than the finding: someone decided, or a review saw it, meanwhile."""

    def __init__(self, finding):
        self.finding = finding
        super().__init__(f"finding {finding.n} changed at {finding.updated_at}")


class InstanceLock:
    """One runner per state directory. Held for the whole life of the process."""

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = os.read(fd, 64).decode(errors="replace").strip()
            os.close(fd)
            raise AlreadyRunning(f"another runner holds {self.path} (pid {holder or '?'})") from None
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


@dataclass(frozen=True)
class TriggerDecision:
    issue_key: str
    tag_activity_id: str
    author: str
    accepted: bool
    announced: bool
    # Its values of the queue's fields, as accepted_untaken() ordered it by: (field, the value's name or "" when empty).
    order: tuple[tuple[str, str], ...] = ()
    tagged_at_ms: int = 0  # when the tag was put on, as the tracker's history says: a `/stop` before it is older


# runner_state's key for the queue's fields as the tracker last gave them (TaskStore.set_queue_order).
QUEUE_ORDER = "queue_order"
# runner_state's key for whom queued tickets wait for, as their turns last found it (TaskStore.set_dependency_waits).
WAITING = "waiting"


def _queue_snapshot(raw: str | None) -> tuple[list[str], dict[str, list[tuple[int | None, str]]]]:
    """The fields and each queued issue's values in them, from runner_state's JSON; nothing when there is none or it
    is not what set_queue_order writes (the queue then goes by tag, as with no fields set)."""
    try:
        value = json.loads(raw) if raw else None
    except ValueError:
        return [], {}
    if not isinstance(value, dict) or not isinstance(value.get("fields"), list) \
            or not isinstance(value.get("issues"), dict):
        return [], {}
    fields = [str(f) for f in value["fields"]]
    issues: dict[str, list[tuple[int | None, str]]] = {}
    for key, order in value["issues"].items():
        if not isinstance(order, list) or len(order) != len(fields):
            continue
        pairs = []
        for item in order:
            place, name = (item + [None, ""])[:2] if isinstance(item, list) else (None, "")
            ok = isinstance(place, int) and not isinstance(place, bool)
            pairs.append((place if ok else None, str(name or "")))
        issues[str(key)] = pairs
    return fields, issues


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA synchronous=FULL")
        os.chmod(path, 0o600)
        self.migrate()

    @classmethod
    def read_only(cls, path: Path):
        """The runner's database for a command that only looks: no migration, no write, no file created."""
        if not path.exists():
            raise FileNotFoundError(f"{path}: no runner database yet")
        self = cls.__new__(cls)
        self.path = path
        self.conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        if self.version != len(MIGRATIONS):
            v = self.version
            self.conn.close()
            raise RuntimeError(f"{path} is schema v{v}, this runner knows v{len(MIGRATIONS)}: start this "
                               "version of the runner once first")
        return self

    @classmethod
    def existing(cls, path: Path):
        """The runner's database for writing what a person asked for in the web console (a run, a decision): never
        created, never migrated. A database of another schema than this code knows is refused, so a console of
        another version than the runner writes nothing into it."""
        if not path.exists():
            raise FileNotFoundError(f"{path}: no runner database yet")
        self = cls.__new__(cls)
        self.path = path
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA synchronous=FULL")
        if self.version != len(MIGRATIONS):
            v = self.version
            self.conn.close()
            raise RuntimeError(f"{path} is schema v{v}, this console knows v{len(MIGRATIONS)}: the runner and the "
                               "console are of different versions; run setup.sh so both are the same")
        return self

    def close(self) -> None:
        self.conn.close()

    @property
    def version(self) -> int:
        return self.conn.execute("PRAGMA user_version").fetchone()[0]

    def migrate(self) -> None:
        current = self.version
        if current > len(MIGRATIONS):
            raise RuntimeError(f"{self.path} is schema v{current}, this runner knows only v{len(MIGRATIONS)}")
        for n in range(current, len(MIGRATIONS)):
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                # executescript() would COMMIT first and break atomicity, so statements go one by one.
                for stmt in _split(MIGRATIONS[n]):
                    self.conn.execute(stmt)
                self.conn.execute(f"PRAGMA user_version = {n + 1}")
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    def trigger_decision(self, issue_key: str, tag_activity_id: str) -> TriggerDecision | None:
        row = self.conn.execute(
            "SELECT * FROM trigger_decisions WHERE issue_key = ? AND tag_activity_id = ?",
            (issue_key, tag_activity_id),
        ).fetchone()
        if not row:
            return None
        return TriggerDecision(row["issue_key"], row["tag_activity_id"], row["author"], bool(row["accepted"]),
                               bool(row["announced"]), tagged_at_ms=row["tagged_at_ms"])

    def record_trigger(self, issue_key: str, tag_activity_id: str, author: str, accepted: bool,
                       tagged_at_ms: int) -> TriggerDecision:
        """Store the decision once and return what is stored (the first decision wins)."""
        self.conn.execute(
            "INSERT OR IGNORE INTO trigger_decisions (issue_key, tag_activity_id, author, accepted, tagged_at_ms)"
            " VALUES (?, ?, ?, ?, ?)",
            (issue_key, tag_activity_id, author, int(accepted), tagged_at_ms),
        )
        stored = self.trigger_decision(issue_key, tag_activity_id)
        assert stored is not None
        return stored

    def bind_integration(self, role: str, identity: str) -> str:
        """The integration this database belongs to for `role`: `identity` on the first call, the stored one after."""
        self.conn.execute("INSERT OR IGNORE INTO integrations (role, identity) VALUES (?, ?)", (role, identity))
        return self.conn.execute("SELECT identity FROM integrations WHERE role = ?", (role,)).fetchone()[0]

    def rebind_integration(self, role: str, identity: str) -> str | None:
        """Bind `role` to `identity` whatever it was; returns what it was."""
        row = self.conn.execute("SELECT identity FROM integrations WHERE role = ?", (role,)).fetchone()
        self.conn.execute("INSERT OR REPLACE INTO integrations (role, identity) VALUES (?, ?)", (role, identity))
        return row[0] if row else None

    def mark_announced(self, issue_key: str, tag_activity_id: str) -> None:
        """The event for this decision is in events.jsonl. Until then it is announced again on every poll."""
        self.conn.execute(
            "UPDATE trigger_decisions SET announced = 1 WHERE issue_key = ? AND tag_activity_id = ?",
            (issue_key, tag_activity_id),
        )

    def mark_let_go(self, issue_key: str, tag_activity_id: str, at: str) -> None:
        """Its turn let this decision go for good (Delivery._not_taken): accepted_untaken no longer gives it, in this
        process or after a restart. The first time stays when it is marked again."""
        self.conn.execute(
            "UPDATE trigger_decisions SET let_go_at = ? WHERE issue_key = ? AND tag_activity_id = ?"
            " AND let_go_at IS NULL",
            (at, issue_key, tag_activity_id),
        )


TASK_FIELDS = ("task_id", "issue_db_id", "state", "summary", "tag_author", "repo", "repo_path", "branch",
               "base_branch", "question_id", "question_at_ms", "reason", "mr_urls", "attempt_started",
               "extra_repos", "review_rounds", "ci_attempts", "published_at_ms", "failed_at_ms",
               "review_answers", "kind", "question", "attempt_pause", "stop_after_ms")
TASK_COLUMNS = (*TASK_FIELDS, "updated_at")  # read: the last change is set by the store itself, never written


@dataclass(frozen=True)
class Task:
    task_id: str
    issue_db_id: str
    state: str
    summary: str
    tag_author: str
    repo: str
    repo_path: str
    branch: str
    base_branch: str
    question_id: str | None
    question_at_ms: int | None
    reason: str | None
    mr_urls: str
    attempt_started: str | None
    extra_repos: str  # JSON list of paths below the group, e.g. ["acme-theme"]
    review_rounds: int = 0  # review rounds after the first MR that ended in published code
    ci_attempts: int = 0    # CI-only repairs in a row, reset when the pipeline passes
    published_at_ms: int | None = None  # the MR comment, or the last `/continue`: later comments are review
    failed_at_ms: int | None = None     # when the task failed, or stopped as people closed every MR: a later
                                        # `/continue` from a person resumes it
    review_answers: int = 0  # review rounds answered without a code change
    kind: str = "code"       # code: merge requests; research: an answer on the ticket, nothing published;
                             # review: people's merge requests, which the runner only reviews (code_review.py)
    question: str | None = None  # JSON {id, text, options, blocked[, review, no_change]}: the last question asked
    attempt_pause: str | None = None  # JSON {dispatch, since, total}: the attempt's pauses for a usage limit
    stop_after_ms: int | None = None  # a `/stop` written before this (ms) is not for the run now (stops.py)
    updated_at: str = ""     # when the record last changed: for a task that is over, when it ended

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES

    @property
    def research(self) -> bool:
        return self.kind == "research"

    @property
    def no_change_asked(self) -> bool:
        """It waits on the agent's conclusion that nothing needs changing (Delivery.ask with no_change), which a
        person accepts by closing the ticket: no deadline, never a failure."""
        if self.state != "needs_input":
            return False
        try:
            q = json.loads(self.question or "{}")
        except ValueError:
            return False
        return isinstance(q, dict) and bool(q.get("no_change"))

    @property
    def people_work(self) -> bool:
        """People wrote the code and the runner only reviews it: no agent session, nothing for an author."""
        return self.kind == "review"


class TaskStore(Store):
    """Tasks and the action journal, on top of the trigger decisions."""

    @contextlib.contextmanager
    def transaction(self):
        """A state change and the intents it implies land together or not at all."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def task(self, task_id: str) -> Task | None:
        row = self.conn.execute(f"SELECT {', '.join(TASK_COLUMNS)} FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return Task(*row) if row else None

    def tasks(self, *states: str) -> list[Task]:
        q = f"SELECT {', '.join(TASK_COLUMNS)} FROM tasks"
        args: tuple = ()
        if states:
            q += f" WHERE state IN ({', '.join('?' * len(states))})"
            args = states
        return [Task(*r) for r in self.conn.execute(q + " ORDER BY created_at", args).fetchall()]

    def create_task(self, **fields) -> Task:
        unknown = set(fields) - set(TASK_FIELDS)
        if unknown:
            raise ValueError(f"unknown task fields {unknown}")
        cols = ", ".join(fields)
        self.conn.execute(f"INSERT OR IGNORE INTO tasks ({cols}) VALUES ({', '.join('?' * len(fields))})",
                          tuple(fields.values()))
        task = self.task(fields["task_id"])
        assert task is not None
        return task

    def update_task(self, task_id: str, **fields) -> Task:
        unknown = set(fields) - set(TASK_FIELDS)
        if unknown or "task_id" in fields:
            raise ValueError(f"cannot update {unknown or 'task_id'}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(
            f"UPDATE tasks SET {sets}, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE task_id = ?",
            (*fields.values(), task_id),
        )
        task = self.task(task_id)
        assert task is not None
        return task

    def accepted_untaken(self) -> list[TriggerDecision]:
        """Accepted triggers whose issue the runner has not taken yet, in the order they are to start: by the
        queue's fields as last read (set_queue_order), most significant first, an empty value after every other;
        tickets equal in all of them, and every ticket when no fields are set, oldest tag first. Only an issue's
        newest decision counts: a later tag by someone not on the list overrides an earlier approval. A decision its
        turn let go for good (mark_let_go) is not in it, and does not bring back an older one: the ticket is queued
        again by a newer tag. A ticket whose merge requests the runner only reviewed has not been taken: the agent
        may still be given it.

        The decisions and the queue's order come from one statement, so a reader in another process (the console)
        never pairs a queue with an order written after it."""
        rows = self.conn.execute(
            # The saved order comes with the first row only: it is one value however long the queue is.
            "SELECT d.*, CASE WHEN row_number() OVER (ORDER BY d.tagged_at_ms) = 1"
            " THEN (SELECT value FROM runner_state WHERE key = ?) END AS queue_order"
            " FROM trigger_decisions d LEFT JOIN tasks t ON t.task_id = d.issue_key"
            " WHERE d.accepted = 1 AND d.let_go_at IS NULL AND (t.task_id IS NULL OR t.kind = 'review')"
            " AND NOT EXISTS (SELECT 1 FROM trigger_decisions n"
            " WHERE n.issue_key = d.issue_key AND n.tagged_at_ms > d.tagged_at_ms) ORDER BY d.tagged_at_ms",
            (QUEUE_ORDER,),
        ).fetchall()
        # On one row, not always the first when two tags share a time: the window and the ORDER BY may break the tie
        # apart.
        fields, issues = _queue_snapshot(next((r["queue_order"] for r in rows if r["queue_order"] is not None), None))
        empty: list[tuple[int | None, str]] = [(None, "")] * len(fields)

        def order(key: str) -> list[tuple[int | None, str]]:
            return issues.get(key, empty)  # not seen in the queue by the last read: empty in every field

        decisions = [TriggerDecision(r["issue_key"], r["tag_activity_id"], r["author"], True, bool(r["announced"]),
                                     tuple((f, name) for f, (_, name) in zip(fields, order(r["issue_key"]))),
                                     r["tagged_at_ms"])
                     for r in rows]
        if fields:
            # Stable: tickets equal in every field keep the tag order of the statement.
            decisions.sort(key=lambda d: [(1, 0) if place is None else (0, place) for place, _ in order(d.issue_key)])
        return decisions

    def set_queue_order(self, fields: list[str], issues: dict[str, tuple[tuple[int | None, str], ...]]) -> None:
        """What the tracker said of the queue's fields, for exactly the issues queued now (Issue.order by key): it
        replaces what was there. Not written again when nothing changed."""
        value = {"fields": list(fields), "issues": {k: [list(v) for v in order] for k, order in issues.items()}}
        if self._queue_order_raw() != json.dumps(value, ensure_ascii=False, default=str):
            self.set_state(QUEUE_ORDER, value)

    def forget_queue_order(self, keep_for: list[str]) -> bool:
        """Drop the queue's order unless it was read for exactly the fields `keep_for` (the config changed, or the
        order is off): it no longer says anything, and the queue goes by tag until the tracker is read again. True
        when it was dropped."""
        raw = self._queue_order_raw()
        if raw is None or raw == "null":
            return False
        if keep_for and _queue_snapshot(raw)[0] == list(keep_for):
            return False
        self.set_state(QUEUE_ORDER, None)
        return True

    def _queue_order_raw(self) -> str | None:
        row = self.conn.execute("SELECT value FROM runner_state WHERE key = ?", (QUEUE_ORDER,)).fetchone()
        return row[0] if row else None

    def set_dependency_waits(self, waiting: dict[str, Sequence[Waiting]]) -> None:
        """Whom tickets wait for, as their turns last found it (dependencies.py), for the console and the channel:
        ticket key → each ticket it depends on that is not ready, its own first, as {key, why, via}. It replaces
        what was there; not written again when nothing changed."""
        value = {key: [asdict(w) for w in ws] for key, ws in waiting.items()}
        found = self.state(WAITING)
        if found is None or found[0] != value:
            self.set_state(WAITING, value)

    def dependency_waits(self) -> dict[str, list[Waiting]]:
        """What set_dependency_waits last wrote, for the tickets queued now (accepted_untaken): ticket key → each
        ticket it waits for, its own first. A ticket that left the queue or was taken since is not in it, whatever was
        written of it. Nothing when none was written, and an entry that is not what set_dependency_waits writes is
        left out. Not the tickets waiting on people (needs_input, security_hold): only those that wait for others."""
        found = self.state(WAITING)
        value = found[0] if found else None
        if not isinstance(value, dict):
            return {}
        queued = {d.issue_key for d in self.accepted_untaken()}
        out: dict[str, list[Waiting]] = {}
        for key, items in value.items():
            rows = [Waiting(str(w["key"]), str(w.get("why") or ""), str(w.get("via") or ""))
                    for w in (items if isinstance(items, list) else []) if isinstance(w, dict) and w.get("key")]
            if rows and key in queued:
                out[str(key)] = rows
        return out

    # -- what the runner says about itself (the console reads it) --

    def set_state(self, key: str, value: object) -> None:
        self.conn.execute("INSERT INTO runner_state (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET "
                          "value = excluded.value, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
                          (key, json.dumps(value, ensure_ascii=False, default=str)))

    def state(self, key: str) -> tuple[object, str] | None:
        """The value and when it was written, or None."""
        row = self.conn.execute("SELECT value, updated_at FROM runner_state WHERE key = ?", (key,)).fetchone()
        return (json.loads(row["value"]), row["updated_at"]) if row else None

    # -- how far a task's engine steps were written out (progress.py) --

    def progress_cursor(self, task_id: str) -> tuple[str, int, int] | None:
        row = self.conn.execute("SELECT dispatch_id, last_ms, at_last_ms FROM progress_cursors WHERE task_id = ?",
                                (task_id,)).fetchone()
        return (row["dispatch_id"], row["last_ms"], row["at_last_ms"]) if row else None

    def save_progress_cursor(self, task_id: str, dispatch_id: str, last_ms: int, at_last_ms: int) -> None:
        self.conn.execute(
            "INSERT INTO progress_cursors (task_id, dispatch_id, last_ms, at_last_ms) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (task_id) DO UPDATE SET dispatch_id = excluded.dispatch_id, last_ms = excluded.last_ms,"
            " at_last_ms = excluded.at_last_ms",
            (task_id, dispatch_id, last_ms, at_last_ms))

    # -- action journal: an external effect is marked before and after it happens --

    def action(self, idem_key: str) -> tuple[str, str | None] | None:
        row = self.conn.execute("SELECT status, result FROM actions WHERE idem_key = ?", (idem_key,)).fetchone()
        return (row["status"], row["result"]) if row else None

    def action_intent(self, idem_key: str, task_id: str, kind: str, payload: str | None = None) -> None:
        """Record what is about to happen; `payload` is what is needed to redo it (the comment text)."""
        self.conn.execute(
            "INSERT OR IGNORE INTO actions (idem_key, task_id, kind, status, result) VALUES (?, ?, ?, 'intent', ?)",
            (idem_key, task_id, kind, payload),
        )

    def pending_stops(self) -> dict[str, tuple[str, str | None]]:
        """`/stop` requests recorded for a task at work whose worker is not confirmed ended yet: task id → (key,
        payload). The task keeps its state, and with it the workspace, until then (stops.py)."""
        return {t: (k, p) for k, t, kind, p in self.pending_actions() if kind == "stop"}

    def pending_continues(self) -> list[tuple[str, str, str | None]]:
        """`/continue` requests recorded but not yet taken by Bulava: (key, task id, payload)."""
        return [(k, t, p) for k, t, kind, p in self.pending_actions() if kind == "continue"]

    def actions_from(self, prefix: str) -> list[tuple[str, str | None]]:
        """(status, result) of every action whose idempotency key starts with `prefix`."""
        return [(r["status"], r["result"]) for r in self.conn.execute(
            "SELECT status, result FROM actions WHERE substr(idem_key, 1, ?) = ?", (len(prefix), prefix)).fetchall()]

    def count_actions(self, prefix: str) -> int:
        """How many actions have an idempotency key that starts with `prefix`, done or not."""
        return self.conn.execute("SELECT COUNT(*) FROM actions WHERE substr(idem_key, 1, ?) = ?",
                                 (len(prefix), prefix)).fetchone()[0]

    def pending_actions(self) -> list[tuple[str, str, str, str | None]]:
        """Unfinished actions in the order they were recorded: the parts of a long comment journaled in one
        transaction share a timestamp, and are redone in order by their rowid."""
        rows = self.conn.execute(
            "SELECT idem_key, task_id, kind, result FROM actions WHERE status = 'intent' ORDER BY updated_at, rowid"
        ).fetchall()
        return [(r["idem_key"], r["task_id"], r["kind"], r["result"]) for r in rows]

    def action_payload(self, idem_key: str, payload: str) -> None:
        """Rewrite what an unfinished action needs to be redone (a journal entry completed with what it lacked)."""
        self.conn.execute("UPDATE actions SET result = ? WHERE idem_key = ? AND status = 'intent'", (payload, idem_key))

    def action_done(self, idem_key: str, result: str | None = None) -> None:
        self.conn.execute(
            "UPDATE actions SET status = 'done', result = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
            " WHERE idem_key = ?",
            (result, idem_key),
        )

    # -- the security screen (screening.py) --

    def screening(self, digest: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM screenings WHERE digest = ?", (digest,)).fetchone()

    def save_screening(self, digest: str, task_id: str, kind: str, verdict: str, categories: list[str], reason: str,
                       model: str, policy: str, at: str) -> sqlite3.Row:
        """The first verdict for a text wins: a second screening of it never replaces a rejection."""
        self.conn.execute(
            "INSERT OR IGNORE INTO screenings (digest, task_id, kind, verdict, categories, reason, model, policy,"
            " screened_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (digest, task_id, kind, verdict, json.dumps(categories), reason, model, policy, at))
        row = self.screening(digest)
        assert row is not None
        return row

    def decide_screening(self, digest: str, verdict: str, by: str, at: str) -> None:
        self.conn.execute("UPDATE screenings SET verdict = ?, decided_by = ?, decided_at = ? WHERE digest = ?",
                          (verdict, by, at, digest))

    def open_hold(self, task_id: str, digest: str, kind: str, author: str, resume_state: str, ref: str | None,
                  at: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO security_holds (task_id, digest, kind, author, resume_state, ref, status, held_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'open', ?)", (task_id, digest, kind, author, resume_state, ref, at))

    def hold(self, task_id: str, digest: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM security_holds WHERE task_id = ? AND digest = ?",
                                 (task_id, digest)).fetchone()

    def open_hold_of(self, task_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM security_holds WHERE task_id = ? AND status = 'open'"
                                 " ORDER BY held_at DESC LIMIT 1", (task_id,)).fetchone()

    def drop_hold(self, task_id: str, digest: str) -> None:
        """A hold nothing waits on any more: its task was stopped with `/stop` (stops.py). Should the same text come
        back for the task after a `/continue`, it is held again, as a new hold."""
        self.conn.execute("DELETE FROM security_holds WHERE task_id = ? AND digest = ?", (task_id, digest))

    def close_hold(self, task_id: str, digest: str, status: str, by: str, at: str) -> None:
        self.conn.execute("UPDATE security_holds SET status = ?, decided_by = ?, decided_at = ?"
                          " WHERE task_id = ? AND digest = ?", (status, by, at, task_id, digest))

    # -- cleanup (cleanup.py) --

    def hold_workspace(self, task_id: str | None, at: str, began: str | None = None) -> None:
        """`task_id` works in the shared workspace (None: nobody). A change: the hold before it ends at `at`, the
        new one starts at `began` (`at` when not given); in between nobody is known to hold it. The same task
        again: its hold is seen up to `began`."""
        began = began or at
        with self.transaction():
            row = self.conn.execute("SELECT rowid, task_id FROM workspace_holds WHERE ended_at IS NULL"
                                    " ORDER BY started_at DESC LIMIT 1").fetchone()
            if row and row["task_id"] == task_id:
                self.conn.execute("UPDATE workspace_holds SET seen_at = ? WHERE rowid = ?", (began, row["rowid"]))
                return
            self.conn.execute("UPDATE workspace_holds SET ended_at = ? WHERE ended_at IS NULL", (at,))
            if task_id:
                self.conn.execute("INSERT INTO workspace_holds (task_id, started_at, seen_at) VALUES (?, ?, ?)",
                                  (task_id, began, began))

    def close_open_holds(self) -> None:
        """At start: a hold left open by a crash or a stop ended when a tick last saw it, not now."""
        self.conn.execute("UPDATE workspace_holds SET ended_at = COALESCE(seen_at, started_at) WHERE ended_at IS NULL")

    def workspace_holds(self) -> list[tuple[str, str, str]]:
        """(task id, from, to), oldest first. An open hold reaches as far as the last tick that saw it."""
        rows = self.conn.execute("SELECT task_id, started_at, COALESCE(ended_at, seen_at, started_at) AS until"
                                 " FROM workspace_holds ORDER BY started_at")
        return [(r["task_id"], r["started_at"], r["until"]) for r in rows.fetchall()]

    def cleanup_projects(self) -> dict[str, tuple[str | None, str]]:
        """Compose projects seen as the workspace's: the one task that labelled all their containers, and when
        they were last seen so."""
        return {r["name"]: (r["task_id"], r["seen_at"])
                for r in self.conn.execute("SELECT name, task_id, seen_at FROM cleanup_projects")}

    def remember_projects(self, projects: dict[str, str | None], at: str) -> None:
        """Kept after their containers are gone, so their networks stay tied to the workspace. Two tasks seen
        for one project: no single task owns it."""
        with self.transaction():
            for name, task_id in projects.items():
                self.conn.execute(
                    "INSERT INTO cleanup_projects (name, task_id, seen_at) VALUES (?, ?, ?) ON CONFLICT (name) DO UPDATE"
                    " SET task_id = CASE WHEN cleanup_projects.task_id IS excluded.task_id THEN excluded.task_id"
                    " ELSE NULL END, seen_at = excluded.seen_at", (name, task_id, at))

    def volume_owners(self) -> dict[str, tuple[str | None, bool]]:
        """Anonymous volume → (the task whose labelled container used it, None when two tasks' did; whether that
        container was marked disposable)."""
        return {r["name"]: (r["task_id"], bool(r["disposable"]))
                for r in self.conn.execute("SELECT name, task_id, disposable FROM cleanup_volume_owners")}

    def remember_volume_owners(self, seen: list[tuple[str, bool, list[str]]], at: str) -> None:
        """(task, disposable, volumes) as containers were seen. A volume used by two tasks' containers is nobody's;
        one used by an unmarked container stays unmarked."""
        with self.transaction():
            for task, disposable, names in seen:
                for name in names:
                    self.conn.execute(
                        "INSERT INTO cleanup_volume_owners (name, task_id, disposable, seen_at) VALUES (?, ?, ?, ?)"
                        " ON CONFLICT (name) DO UPDATE SET task_id = CASE WHEN cleanup_volume_owners.task_id IS"
                        " excluded.task_id THEN excluded.task_id ELSE NULL END, disposable = MIN("
                        "cleanup_volume_owners.disposable, excluded.disposable), seen_at = excluded.seen_at",
                        (name, task, int(disposable), at))

    def forget_volume_owners(self, existing: set[str]) -> None:
        """A pass listed every volume: owners of volumes that are gone are not needed any more."""
        with self.transaction():
            for (name,) in self.conn.execute("SELECT name FROM cleanup_volume_owners").fetchall():
                if name not in existing:
                    self.conn.execute("DELETE FROM cleanup_volume_owners WHERE name = ?", (name,))

    def orphan_volumes(self) -> dict[str, tuple[str | None, str]]:
        """Anonymous volumes seen unused: name → (its creation time, when a pass first saw it unused)."""
        return {r["name"]: (r["created"], r["unused_since"])
                for r in self.conn.execute("SELECT name, created, unused_since FROM cleanup_orphans")}

    def remember_orphans(self, seen: dict[str, str | None], at: str) -> None:
        """The anonymous volumes a pass found unused (name → creation time). One seen before keeps its first time;
        a volume of the same name made anew starts again; one no longer unused (or gone) is forgotten."""
        with self.transaction():
            known = self.orphan_volumes()
            for name, created in seen.items():
                if name not in known or known[name][0] != created:
                    self.conn.execute("INSERT INTO cleanup_orphans (name, created, unused_since) VALUES (?, ?, ?)"
                                      " ON CONFLICT (name) DO UPDATE SET created = excluded.created,"
                                      " unused_since = excluded.unused_since", (name, created, at))
            for name in set(known) - set(seen):
                self.conn.execute("DELETE FROM cleanup_orphans WHERE name = ?", (name,))

    def cleanup_started(self, run_id: str, trigger: str, scope: str, mode: str, at: str) -> None:
        self.conn.execute("INSERT INTO cleanups (id, trigger, scope, mode, status, started_at)"
                          " VALUES (?, ?, ?, ?, 'running', ?)", (run_id, trigger, scope, mode, at))

    def cleanup_item(self, run_id: str, kind: str, ref: str, action: str, result: str, task_id: str | None,
                     detail: dict) -> None:
        self.conn.execute(
            "INSERT INTO cleanup_items (run_id, kind, ref, action, result, task_id, detail) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (run_id, kind, ref) DO UPDATE SET action = excluded.action, result = excluded.result,"
            " detail = excluded.detail", (run_id, kind, ref, action, result, task_id, json.dumps(detail, default=str)))

    def cleanup_removed(self, task_id: str) -> list[tuple[str, str, dict]]:
        """What passes that acted removed of a task: (pass start, kind, detail), oldest first."""
        rows = self.conn.execute(
            "SELECT c.started_at, i.kind, i.detail FROM cleanup_items i JOIN cleanups c ON c.id = i.run_id"
            " WHERE i.task_id = ? AND i.result = 'done' AND c.mode = 'act' ORDER BY c.started_at, i.kind, i.ref",
            (task_id,)).fetchall()
        return [(r[0], r[1], json.loads(r[2] or "{}")) for r in rows]

    def cleanup_finished(self, run_id: str, status: str, at: str, summary: dict) -> None:
        self.conn.execute("UPDATE cleanups SET status = ?, finished_at = ?, summary = ? WHERE id = ?",
                          (status, at, json.dumps(summary, default=str), run_id))

    def cleanup_runs(self, limit: int = 50) -> list[sqlite3.Row]:
        """The latest passes first."""
        return self.conn.execute("SELECT * FROM cleanups ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()

    def cleanup_items(self, run_id: str) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM cleanup_items WHERE run_id = ? ORDER BY kind, ref", (run_id,)).fetchall()

    def forget_cleanups(self, before: str) -> None:
        with self.transaction():
            self.conn.execute("DELETE FROM cleanup_items WHERE run_id IN (SELECT id FROM cleanups WHERE started_at < ?)",
                              (before,))
            self.conn.execute("DELETE FROM cleanups WHERE started_at < ?", (before,))

    def interrupt_cleanups(self, at: str) -> list[str]:
        """Passes a crash or a stop cut short: never counted as done. Returns their ids."""
        ids = [r["id"] for r in self.conn.execute("SELECT id FROM cleanups WHERE status = 'running'").fetchall()]
        self.conn.execute("UPDATE cleanups SET status = 'interrupted', finished_at = ? WHERE status = 'running'", (at,))
        return ids


@dataclass(frozen=True)
class TaskMR:
    task_id: str
    repo: str
    project_id: int | str  # the code host's ids, opaque (integrations.Id): GitLab's are numbers
    iid: int | str
    url: str
    state: str
    published_sha: str
    handled_pipeline: int | str | None
    handled_conflict: str | None


@dataclass(frozen=True)
class Signal:
    id: str
    task_id: str
    kind: str
    repo: str | None
    discussion_id: str | None
    author: str
    body: str
    seen_at: str
    batch_id: str | None
    replied: bool


@dataclass(frozen=True)
class Batch:
    id: str
    task_id: str
    source: str
    author: str
    text: str
    ci_only: bool
    created_at: str
    sent_at: str | None
    authors: str = "[]"  # JSON: everyone whose words are in `text`, earlier notes of its threads included


# A review in these states has the shared workspace switched to what it reviews (code_review.py).
REVIEW_HOLDS = ("preparing", "running", "restoring")
REVIEW_UNDER_WAY = ("pending", *REVIEW_HOLDS, "publishing")  # asked for and not settled yet
REVIEW_APPROVED = ("approved", "attention")  # outcomes of a review that approved every merge request it judged
REVIEW_FIELDS = ("state", "snapshot", "verdict", "result", "outcome", "reason", "started_at")


@dataclass(frozen=True)
class ReviewRequest:
    id: str              # also the engine task's id: <ticket key>.review-<n>
    task_id: str         # the ticket's task
    n: int
    comment_id: str
    author: str
    asked_at_ms: int
    request: str         # what the comment said after the command
    state: str
    snapshot: str        # JSON
    verdict: str | None  # JSON: what the reviewer wrote, as read
    result: str | None   # JSON: the runner's decision per MR
    outcome: str | None  # approved | ready | attention | changes | unverified | nothing | refused | …
    reason: str | None
    started_at: str | None
    created_at: str = ""
    updated_at: str = ""


# A run of a background agent (workspace_run.py: a test run of the platform, an architecture review) in these states
# has the shared workspace switched to the code it reads; a run in a folder of its own (AgentRun.folder) has that one.
RUN_HOLDS = ("preparing", "running", "reviewing", "restoring")
RUN_UNDER_WAY = ("pending", *RUN_HOLDS, "publishing")
RUN_FIELDS = ("state", "stop_requested", "snapshot", "result", "outcome", "reason", "started_at", "finished_at",
              "deadline", "test_until", "progress")
RUN_KINDS = ("qa", "arch", "secops")
SCENARIO_FIELDS = ("name", "days", "at", "scheduled")
FINDING_FIELDS = ("title", "body", "last_run", "status", "fixed_run", "decision", "decision_note", "decided_at",
                  "decided_by")


@dataclass(frozen=True)
class AgentRun:
    id: str              # also the engine task's id: <kind>-<n>
    kind: str            # qa | arch | secops
    n: int               # numbered per kind
    source: str          # command | schedule
    requested_by: str
    slot: str | None     # the scheduled time it was queued for
    state: str
    stop_requested: int
    snapshot: str        # JSON: the instructions, the commits read, how to put the workspace back
    result: str | None   # JSON: what the run found, as the runner read it
    outcome: str | None  # the kind's own words: qa.OUTCOMES, architect.OUTCOMES
    reason: str | None
    started_at: str | None
    finished_at: str | None
    created_at: str = ""
    updated_at: str = ""
    deadline: str | None = None    # when the run is stopped, fixed when it is prepared
    test_until: str | None = None  # a test run's: when its agent stops testing and writes the report
    progress: str | None = None    # JSON: a test run's plan as the runner last counted it (qa.plan_progress)
    scenario: int = 0              # a test run's scenario (qa_scenarios), 0 for the kinds without them

    @property
    def folder(self) -> str | None:
        """The folder of its own the run works in (a test run beside a ticket: config qa.workspace), as its snapshot
        has kept it since it was prepared; None for a run in the shared workspace."""
        try:
            snap = json.loads(self.snapshot or "{}")
        except ValueError:
            return None
        found = snap.get("workspace") if isinstance(snap, dict) else None
        return found if isinstance(found, str) and found else None


@dataclass(frozen=True)
class QaScenario:
    """A named test run with its own instructions and schedule (qa_scenarios.py)."""
    n: int
    name: str
    days: str            # JSON list of weekdays, mon..sun
    at: str | None       # HH:MM in schedule.timezone
    scheduled: int       # 1: queued by itself at `at` on `days`
    own_file: int        # 0: reads qa.instructions (the scenario test runs had before), 1: a file of its own
    version: int
    created_by: str
    updated_by: str
    deleted_at: str | None
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class ArchFinding:
    n: int                     # shown as #<n>
    title: str
    body: str                  # JSON: the finding as the latest run that saw it wrote it
    first_run: int
    last_run: int              # the latest review that still saw it
    status: str                # open | fixed (a later review checked and found it gone)
    fixed_run: int | None
    decision: str | None       # a person's: accepted (the risk) | false_positive | None
    decision_note: str | None  # why, in their words
    decided_at: str | None
    created_at: str = ""
    updated_at: str = ""
    decided_by: str | None = None  # who: a console account's email, or "the reports page" (the SSH tunnel's)


class ReviewStore(TaskStore):
    """The review loop's records, next to the tasks."""

    # -- the review agent (code_review.py) --

    def add_review(self, task_id: str, comment_id: str, author: str, asked_at_ms: int, request: str,
                   state: str = "pending", outcome: str | None = None, reason: str | None = None) -> ReviewRequest | None:
        """A new request, numbered after the ticket's earlier ones. None when this comment was recorded before."""
        if self.review_of_comment(task_id, comment_id):
            return None
        n = self.conn.execute("SELECT COUNT(*) FROM review_requests WHERE task_id = ?", (task_id,)).fetchone()[0] + 1
        rid = f"{task_id}.review-{n}"
        self.conn.execute(
            "INSERT INTO review_requests (id, task_id, n, comment_id, author, asked_at_ms, request, state, outcome,"
            " reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rid, task_id, n, str(comment_id), author, asked_at_ms, request, state, outcome, reason))
        return self.review(rid)

    def review(self, review_id: str) -> ReviewRequest | None:
        r = self.conn.execute("SELECT * FROM review_requests WHERE id = ?", (review_id,)).fetchone()
        return ReviewRequest(**dict(r)) if r else None

    def review_of_comment(self, task_id: str, comment_id: str) -> ReviewRequest | None:
        r = self.conn.execute("SELECT id FROM review_requests WHERE task_id = ? AND comment_id = ?",
                              (task_id, str(comment_id))).fetchone()
        return self.review(r["id"]) if r else None

    def reviews(self, *states: str, task_id: str | None = None) -> list[ReviewRequest]:
        q, args = "SELECT * FROM review_requests WHERE 1 = 1", []
        if states:
            q += f" AND state IN ({', '.join('?' * len(states))})"
            args += states
        if task_id:
            q += " AND task_id = ?"
            args.append(task_id)
        return [ReviewRequest(**dict(r)) for r in self.conn.execute(q + " ORDER BY created_at, n", args).fetchall()]

    def update_review(self, review_id: str, **fields) -> ReviewRequest:
        unknown = set(fields) - set(REVIEW_FIELDS)
        if unknown:
            raise ValueError(f"cannot update {unknown}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE review_requests SET {sets}, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
                          " WHERE id = ?", (*fields.values(), review_id))
        review = self.review(review_id)
        assert review is not None
        return review

    def review_holding(self) -> ReviewRequest | None:
        """The review that has the shared workspace now, if any."""
        found = self.reviews(*REVIEW_HOLDS)
        return found[0] if found else None

    # -- runs of the background agents (workspace_run.py) --

    def add_run(self, kind: str, source: str, requested_by: str, slot: str | None = None,
                scenario: int = 0) -> AgentRun | None:
        """A new run of this kind (of this test scenario), numbered after the kind's earlier ones. None when a run of
        the kind and scenario for this scheduled slot exists already."""
        assert kind in RUN_KINDS
        with contextlib.nullcontext() if self.conn.in_transaction else self.transaction():
            if slot and self.conn.execute("SELECT 1 FROM agent_runs WHERE kind = ? AND scenario = ? AND slot = ?",
                                          (kind, scenario, slot)).fetchone():
                return None
            n = self.conn.execute("SELECT COALESCE(MAX(n), 0) FROM agent_runs WHERE kind = ?", (kind,)).fetchone()[0] + 1
            self.conn.execute("INSERT INTO agent_runs (id, kind, n, scenario, source, requested_by, slot, state)"
                              " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (f"{kind}-{n}", kind, n, scenario, source,
                                                                   requested_by, slot, "pending"))
        return self.run(f"{kind}-{n}")

    def queue_run(self, kind: str, source: str, requested_by: str, slot: str | None = None,
                  scenario: int = 0) -> tuple[AgentRun | None, AgentRun | None]:
        """A new run, unless one of the kind (of the scenario, for a test run) is queued or under way already: the
        new run, or None and the run that is (None for both when this scheduled slot was queued before). Checked and
        written in one transaction, so a person and the schedule never queue the same scenario twice at once.
        LookupError for a test scenario that does not exist or was deleted."""
        with self.transaction():
            if kind == "qa" and not self.conn.execute("SELECT 1 FROM qa_scenarios WHERE n = ? AND deleted_at IS NULL",
                                                      (scenario,)).fetchone():
                raise LookupError(f"there is no test scenario {scenario}")
            q, args = "SELECT * FROM agent_runs WHERE kind = ? AND scenario = ?", [kind, scenario]
            q += f" AND state IN ({', '.join('?' * len(RUN_UNDER_WAY))}) ORDER BY n LIMIT 1"
            busy = self.conn.execute(q, (*args, *RUN_UNDER_WAY)).fetchone()
            if busy:
                return None, AgentRun(**dict(busy))
            return self.add_run(kind, source, requested_by, slot=slot, scenario=scenario), None

    def run(self, run_id: str) -> AgentRun | None:
        r = self.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
        return AgentRun(**dict(r)) if r else None

    def runs(self, kind: str | None, *states: str, limit: int | None = None) -> list[AgentRun]:
        """A kind's runs (every kind's with None), oldest first; with `limit`, the newest ones."""
        q, args = "SELECT * FROM agent_runs WHERE 1 = 1", []
        if kind:
            q += " AND kind = ?"
            args.append(kind)
        if states:
            q += f" AND state IN ({', '.join('?' * len(states))})"
            args += states
        if limit:
            rows = self.conn.execute(q + " ORDER BY created_at DESC, n DESC LIMIT ?", (*args, limit)).fetchall()[::-1]
        else:
            rows = self.conn.execute(q + " ORDER BY created_at, n", args).fetchall()
        return [AgentRun(**dict(r)) for r in rows]

    def update_run(self, run_id: str, **fields) -> AgentRun:
        unknown = set(fields) - set(RUN_FIELDS)
        if unknown:
            raise ValueError(f"cannot update {unknown}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE agent_runs SET {sets}, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
                          " WHERE id = ?", (*fields.values(), run_id))
        run = self.run(run_id)
        assert run is not None
        return run

    # -- test scenarios (qa_scenarios.py) --

    def scenarios(self, deleted: bool = False) -> list[QaScenario]:
        """The test scenarios in the order they were made; with `deleted`, the deleted ones too."""
        q = "SELECT * FROM qa_scenarios" + ("" if deleted else " WHERE deleted_at IS NULL") + " ORDER BY n"
        return [QaScenario(**dict(r)) for r in self.conn.execute(q).fetchall()]

    def scenario(self, n: int) -> QaScenario | None:
        """A scenario by its number, deleted or not."""
        r = self.conn.execute("SELECT * FROM qa_scenarios WHERE n = ?", (n,)).fetchone()
        return QaScenario(**dict(r)) if r else None

    def add_scenario(self, name: str, days: str, at: str | None, scheduled: bool, by: str) -> QaScenario:
        """A new scenario with an instructions file of its own; its number is never given to another one."""
        cur = self.conn.execute(
            "INSERT INTO qa_scenarios (n, name, days, at, scheduled, own_file, created_by, updated_by) VALUES "
            "((SELECT COALESCE(MAX(n), 0) + 1 FROM qa_scenarios), ?, ?, ?, ?, 1, ?, ?)",
            (name, days, at, int(scheduled), by, by))
        scenario = self.scenario(cur.lastrowid)  # n is the rowid
        assert scenario is not None
        return scenario

    def update_scenario(self, n: int, version: int, by: str, **fields) -> QaScenario | None:
        """Change a scenario that is at `version` still; None when it is not (changed or deleted since)."""
        unknown = set(fields) - set(SCENARIO_FIELDS)
        if unknown:
            raise ValueError(f"cannot update {unknown}")
        if "scheduled" in fields:
            fields["scheduled"] = int(fields["scheduled"])
        sets = "".join(f"{k} = ?, " for k in fields)
        cur = self.conn.execute(f"UPDATE qa_scenarios SET {sets}version = version + 1, updated_by = ?, "
                                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                                "WHERE n = ? AND version = ? AND deleted_at IS NULL",
                                (*fields.values(), by, n, version))
        return self.scenario(n) if cur.rowcount else None

    def delete_scenario(self, n: int, version: int, by: str) -> bool:
        """Mark a scenario deleted, if it is at `version` still. Its row stays, so its past runs still name it."""
        cur = self.conn.execute("UPDATE qa_scenarios SET deleted_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), "
                                "scheduled = 0, version = version + 1, updated_by = ?, "
                                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                                "WHERE n = ? AND version = ? AND deleted_at IS NULL", (by, n, version))
        return bool(cur.rowcount)

    def run_holding(self, kind: str | None = None) -> AgentRun | None:
        """The run (of this kind, or of any) that has the shared workspace now, if any. A run in a folder of its own
        does not hold it."""
        found = [r for r in self.runs(kind, *RUN_HOLDS) if not r.folder]
        return found[0] if found else None

    def run_apart(self, kind: str | None = None) -> AgentRun | None:
        """The run (of this kind, or of any) at work in a folder of its own now, if any: beside whatever holds the
        shared workspace."""
        found = [r for r in self.runs(kind, *RUN_HOLDS) if r.folder]
        return found[0] if found else None

    # -- what advisory triage sent to the register (secops.py) --

    def advisory_verdicts(self, run: int) -> dict[tuple[int | str, str], sqlite3.Row]:
        """Run n's verdicts as it decided to send them, by (advisory, repository)."""
        rows = self.conn.execute("SELECT * FROM advisory_verdicts WHERE run = ?", (run,)).fetchall()
        return {(r["advisory"], r["repo"]): r for r in rows}

    def last_sent(self, before: int) -> dict[tuple[int | str, str], sqlite3.Row]:
        """The latest verdict on each (advisory, repository) sent before run `before`, or that may have been: one
        still `sending` counts, so a verdict whose answer was lost is never sent twice."""
        rows = self.conn.execute(
            "SELECT *, MAX(run) FROM advisory_verdicts WHERE state IN ('sent', 'sending') AND run < ? "
            "GROUP BY advisory, repo", (before,)).fetchall()
        return {(r["advisory"], r["repo"]): r for r in rows}

    def keep_advisory_verdict(self, run: int, advisory: int | str, repo: str, verdict: str, evidence: str,
                              changed: str, state: str) -> None:
        self.conn.execute("INSERT INTO advisory_verdicts (run, advisory, repo, verdict, evidence, changed, state)"
                          " VALUES (?, ?, ?, ?, ?, ?, ?)", (run, advisory, repo, verdict, evidence, changed, state))

    def settle_advisory_verdict(self, run: int, advisory: int | str, repo: str, state: str,
                                answer: str | None = None) -> None:
        self.conn.execute("UPDATE advisory_verdicts SET state = ?, answer = ?, updated_at = "
                          "strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE run = ? AND advisory = ? AND repo = ?",
                          (state, answer, run, advisory, repo))

    # -- what the architecture reviews found (architect.py) --

    def add_finding(self, title: str, body: str, run: int) -> ArchFinding:
        cur = self.conn.execute("INSERT INTO arch_findings (title, body, first_run, last_run) VALUES (?, ?, ?, ?)",
                                (title, body, run, run))
        found = self.finding(cur.lastrowid)
        assert found is not None
        return found

    def finding(self, n: int) -> ArchFinding | None:
        r = self.conn.execute("SELECT * FROM arch_findings WHERE n = ?", (n,)).fetchone()
        return ArchFinding(**dict(r)) if r else None

    def findings(self, *statuses: str) -> list[ArchFinding]:
        q, args = "SELECT * FROM arch_findings", list(statuses)
        if statuses:
            q += f" WHERE status IN ({', '.join('?' * len(statuses))})"
        return [ArchFinding(**dict(r)) for r in self.conn.execute(q + " ORDER BY n", args).fetchall()]

    def update_finding(self, n: int, **fields) -> ArchFinding:
        unknown = set(fields) - set(FINDING_FIELDS)
        if unknown:
            raise ValueError(f"cannot update {unknown}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE arch_findings SET {sets}, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
                          " WHERE n = ?", (*fields.values(), n))
        found = self.finding(n)
        assert found is not None
        return found

    def decide_finding(self, n: int, decision: str, note: str, by: str, at: str,
                       expected: str | None = None) -> ArchFinding:
        """A person's decision on finding n (accepted, false_positive, or open: taken back), kept in its history.
        With `expected` (the finding's updated_at the person's page showed), a finding changed since is refused:
        FindingChanged names what is there now."""
        with contextlib.nullcontext() if self.conn.in_transaction else self.transaction():
            found = self.finding(n)
            if found is None:
                raise LookupError(f"no finding {n}")
            if expected is not None and found.updated_at != expected:
                raise FindingChanged(found)
            self.conn.execute("INSERT INTO arch_decisions (finding, decision, note, decided_by, at, before_decision,"
                              " before_note) VALUES (?, ?, ?, ?, ?, ?, ?)",
                              (n, decision, note, by, at, found.decision, found.decision_note))
            if decision == "open":
                return self.update_finding(n, decision=None, decision_note=None, decided_at=None, decided_by=None)
            return self.update_finding(n, decision=decision, decision_note=note, decided_at=at, decided_by=by)

    def decisions(self, n: int | None = None) -> list[dict]:
        """The decisions on finding n (on every finding with None), oldest first."""
        q, args = "SELECT * FROM arch_decisions", ()
        if n is not None:
            q, args = q + " WHERE finding = ?", (n,)
        return [dict(r) for r in self.conn.execute(q + " ORDER BY id", args).fetchall()]

    def task_mrs(self, task_id: str) -> list[TaskMR]:
        rows = self.conn.execute("SELECT * FROM task_mrs WHERE task_id = ? ORDER BY repo", (task_id,)).fetchall()
        return [TaskMR(**dict(r)) for r in rows]

    def drop_mrs(self, task_id: str, keep: set[str] = frozenset()) -> None:
        """Forget the task's merge requests, except those in the repositories in `keep`."""
        repos = [m.repo for m in self.task_mrs(task_id) if m.repo not in keep]
        self.conn.executemany("DELETE FROM task_mrs WHERE task_id = ? AND repo = ?", [(task_id, r) for r in repos])

    def forget_task(self, task_id: str) -> None:
        """A ticket the runner only reviewed, now given to the agent: it starts as a task of its own. The reviews and
        the journal of what they did stay, so a request is never answered twice."""
        self.conn.execute("DELETE FROM task_mrs WHERE task_id = ?", (task_id,))
        self.conn.execute("DELETE FROM tasks WHERE task_id = ? AND kind = 'review'", (task_id,))
        # The channel was told nothing of it (notify.py): the new task's start is news, not a step after review.
        self.conn.execute("DELETE FROM slack_task_state WHERE task_id = ?", (task_id,))

    def upsert_mr(self, task_id: str, repo: str, project_id: int | str, iid: int | str, url: str, sha: str) -> None:
        # Another MR in the same repository (a new one next to the MR a person closed) starts afresh: the old one's
        # state and what was handled on it are not the new one's. The same MR keeps them.
        self.conn.execute(
            "INSERT INTO task_mrs (task_id, repo, project_id, iid, url, published_sha) VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (task_id, repo) DO UPDATE SET iid = excluded.iid, url = excluded.url,"
            " published_sha = excluded.published_sha,"
            " state = CASE WHEN task_mrs.iid = excluded.iid THEN task_mrs.state ELSE 'opened' END,"
            " handled_pipeline = CASE WHEN task_mrs.iid = excluded.iid THEN task_mrs.handled_pipeline END,"
            " handled_conflict = CASE WHEN task_mrs.iid = excluded.iid THEN task_mrs.handled_conflict END",
            (task_id, repo, project_id, iid, url, sha))

    def drop_mr(self, task_id: str, repo: str) -> None:
        self.conn.execute("DELETE FROM task_mrs WHERE task_id = ? AND repo = ?", (task_id, repo))

    def update_mr(self, task_id: str, repo: str, **fields) -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE task_mrs SET {sets} WHERE task_id = ? AND repo = ?", (*fields.values(), task_id, repo))

    def add_signal(self, sig_id: str, task_id: str, kind: str, author: str, body: str, seen_at: str,
                   repo: str | None = None, discussion_id: str | None = None) -> bool:
        """Record a signal once. False if it was seen before (a repeated poll)."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO signals (id, task_id, kind, repo, discussion_id, author, body, seen_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (sig_id, task_id, kind, repo, discussion_id, author, body, seen_at))
        return cur.rowcount == 1

    def signals(self, task_id: str, batch_id: str | None = "", unbatched: bool = False) -> list[Signal]:
        if unbatched:
            rows = self.conn.execute("SELECT * FROM signals WHERE task_id = ? AND batch_id IS NULL ORDER BY seen_at, id",
                                     (task_id,)).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM signals WHERE task_id = ? AND batch_id = ? ORDER BY seen_at, id",
                                     (task_id, batch_id)).fetchall()
        return [Signal(**{**dict(r), "replied": bool(r["replied"])}) for r in rows]

    def batch(self, batch_id: str) -> Batch | None:
        r = self.conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
        return Batch(**{**dict(r), "ci_only": bool(r["ci_only"])}) if r else None

    def open_batch(self, task_id: str) -> Batch | None:
        """A batch made but not yet accepted by the engine (busy, or a crash before the answer)."""
        r = self.conn.execute("SELECT id FROM batches WHERE task_id = ? AND sent_at IS NULL ORDER BY created_at",
                              (task_id,)).fetchone()
        return self.batch(r["id"]) if r else None

    def last_sent_batch(self, task_id: str) -> Batch | None:
        # A batch dropped before sending is marked `stale`, which is not a time and sorts after every one.
        r = self.conn.execute("SELECT id FROM batches WHERE task_id = ? AND sent_at IS NOT NULL AND sent_at != 'stale'"
                              " ORDER BY sent_at DESC LIMIT 1", (task_id,)).fetchone()
        return self.batch(r["id"]) if r else None

    def make_batch(self, batch_id: str, task_id: str, source: str, author: str, text: str, ci_only: bool,
                   created_at: str, signal_ids: list[str], authors: list[str] = ()) -> Batch:
        with self.transaction():
            self.conn.execute("INSERT INTO batches (id, task_id, source, author, text, ci_only, created_at, authors)"
                              " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (batch_id, task_id, source, author, text,
                                                                   int(ci_only), created_at, json.dumps(list(authors))))
            for sid in signal_ids:
                self.conn.execute("UPDATE signals SET batch_id = ? WHERE id = ?", (batch_id, sid))
        return self.batch(batch_id)

    def batch_sent(self, batch_id: str, at: str) -> None:
        self.conn.execute("UPDATE batches SET sent_at = ? WHERE id = ?", (at, batch_id))

    def consume_signal(self, sig_id: str, task_id: str, kind: str, author: str, body: str, at: str,
                       how: str) -> None:
        """A comment already used another way (an answer to the agent's question): never a review."""
        self.add_signal(sig_id, task_id, kind, author, body, at)
        self.conn.execute("UPDATE signals SET batch_id = ? WHERE id = ? AND batch_id IS NULL", (how, sig_id))

    def signals_of_kind(self, task_id: str, kind: str) -> list[Signal]:
        rows = self.conn.execute("SELECT * FROM signals WHERE task_id = ? AND kind = ? ORDER BY seen_at, id",
                                 (task_id, kind)).fetchall()
        return [Signal(**{**dict(r), "replied": bool(r["replied"])}) for r in rows]

    def signal(self, sig_id: str) -> Signal | None:
        r = self.conn.execute("SELECT * FROM signals WHERE id = ?", (sig_id,)).fetchone()
        return Signal(**{**dict(r), "replied": bool(r["replied"])}) if r else None

    def withdraw_signal(self, sig_id: str) -> None:
        """A signal that no longer holds, before it reached the agent: as if it was never seen.

        A batch that holds it and is not sent yet is dropped; its other signals wait for the next one.
        """
        with self.transaction():
            row = self.conn.execute("SELECT s.batch_id FROM signals s LEFT JOIN batches b ON b.id = s.batch_id"
                                    " WHERE s.id = ? AND (s.batch_id IS NULL OR (b.id IS NOT NULL AND b.sent_at IS NULL))",
                                    (sig_id,)).fetchone()
            if row is None:
                return  # unknown, or the agent has it already
            if row["batch_id"]:
                self.conn.execute("UPDATE batches SET sent_at = 'stale' WHERE id = ?", (row["batch_id"],))
                self.conn.execute("UPDATE signals SET batch_id = NULL WHERE batch_id = ? AND id != ?",
                                  (row["batch_id"], sig_id))
            self.conn.execute("DELETE FROM signals WHERE id = ?", (sig_id,))

    def drop_signals(self, ids: list[str], why: str) -> None:
        for sid in ids:
            self.conn.execute("UPDATE signals SET batch_id = ? WHERE id = ? AND batch_id IS NULL", (why, sid))

    def reopen_signal(self, sig_id: str, why: str, body: str, seen_at: str) -> bool:
        """A signal dropped as `why` that holds after all (a note edited to mention the bot): it waits for the agent
        again, with what it says now and seen now. False when it was not dropped so."""
        cur = self.conn.execute("UPDATE signals SET batch_id = NULL, body = ?, seen_at = ?"
                                " WHERE id = ? AND batch_id = ?", (body, seen_at, sig_id, why))
        return cur.rowcount == 1

    def mark_replied(self, sig_id: str) -> None:
        self.conn.execute("UPDATE signals SET replied = 1 WHERE id = ?", (sig_id,))

    def pending_review_tasks(self) -> set[str]:
        """Tasks in review with comments or a batch not yet given to the agent: a round that is about to start."""
        rows = self.conn.execute(
            "SELECT s.task_id FROM signals s JOIN tasks t ON t.task_id = s.task_id"
            " WHERE t.state = 'code_review' AND s.batch_id IS NULL"
            " UNION SELECT b.task_id FROM batches b JOIN tasks t ON t.task_id = b.task_id"
            " WHERE t.state = 'code_review' AND b.sent_at IS NULL").fetchall()
        return {r[0] for r in rows}

    def has_pending_review(self) -> bool:
        """Anything from an open MR waiting for the agent: it goes before new tasks."""
        return self.conn.execute(
            "SELECT 1 FROM signals s JOIN tasks t ON t.task_id = s.task_id"
            " WHERE t.state = 'code_review' AND s.batch_id IS NULL"
            " UNION SELECT 1 FROM batches b JOIN tasks t ON t.task_id = b.task_id"
            " WHERE t.state = 'code_review' AND b.sent_at IS NULL LIMIT 1").fetchone() is not None


def _split(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]
