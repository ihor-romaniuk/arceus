"""The runner's database schema, as the migrations that make it: append only, never edit one that has shipped. Each
runs in one transaction with the user_version it brings the database to (db.Store.migrate)."""

from __future__ import annotations

# Append only: never edit a migration that has shipped, add the next one.
MIGRATIONS: list[str] = [
    # 1: who triggered which issue, and what the runner decided about it.
    """
    CREATE TABLE trigger_decisions (
        issue_key        TEXT NOT NULL,
        tag_activity_id  TEXT NOT NULL,
        author           TEXT NOT NULL,
        accepted         INTEGER NOT NULL CHECK (accepted IN (0, 1)),
        tagged_at_ms     INTEGER NOT NULL,
        announced        INTEGER NOT NULL DEFAULT 0 CHECK (announced IN (0, 1)),
        decided_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        PRIMARY KEY (issue_key, tag_activity_id)
    );
    """,
    # 2: tasks the runner took, and a journal of its external actions.
    """
    CREATE TABLE tasks (
        task_id          TEXT PRIMARY KEY,
        issue_db_id      TEXT NOT NULL,
        state            TEXT NOT NULL,
        summary          TEXT NOT NULL DEFAULT '',
        tag_author       TEXT NOT NULL,
        repo             TEXT NOT NULL,
        repo_path        TEXT NOT NULL,
        branch           TEXT NOT NULL,
        base_branch      TEXT NOT NULL,
        question_id      TEXT,
        question_at_ms   INTEGER,
        reason           TEXT,
        mr_urls          TEXT NOT NULL DEFAULT '[]',
        attempt_started  TEXT,
        created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    CREATE INDEX tasks_state ON tasks (state);
    CREATE TABLE actions (
        idem_key         TEXT PRIMARY KEY,
        task_id          TEXT NOT NULL,
        kind             TEXT NOT NULL,
        status           TEXT NOT NULL CHECK (status IN ('intent', 'done')),
        result           TEXT,
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    """,
]

MIGRATIONS.append(
    # 3: the other repositories of the group a task's agent may change, next to the one it starts in.
    """
    ALTER TABLE tasks ADD COLUMN extra_repos TEXT NOT NULL DEFAULT '[]';
    """
)

MIGRATIONS.append(
    # 4: the review loop after the MR. Every MR of a task, every signal from it (a review note, a
    # failed pipeline, a conflict, a ticket comment) recorded once, and the batches sent to the agent.
    """
    CREATE TABLE task_mrs (
        task_id          TEXT NOT NULL,
        repo             TEXT NOT NULL,
        project_id       INTEGER NOT NULL,
        iid              INTEGER NOT NULL,
        url              TEXT NOT NULL,
        state            TEXT NOT NULL DEFAULT 'opened',
        published_sha    TEXT NOT NULL,
        handled_pipeline INTEGER,
        handled_conflict TEXT,
        PRIMARY KEY (task_id, repo)
    );
    CREATE TABLE signals (
        id               TEXT PRIMARY KEY,
        task_id          TEXT NOT NULL,
        kind             TEXT NOT NULL CHECK (kind IN ('review', 'ci', 'conflict', 'ticket', 'moved')),
        repo             TEXT,
        discussion_id    TEXT,
        author           TEXT NOT NULL,
        body             TEXT NOT NULL,
        seen_at          TEXT NOT NULL,
        batch_id         TEXT,
        replied          INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX signals_task ON signals (task_id, batch_id);
    CREATE TABLE batches (
        id               TEXT PRIMARY KEY,
        task_id          TEXT NOT NULL,
        source           TEXT NOT NULL,
        author           TEXT NOT NULL,
        text             TEXT NOT NULL,
        ci_only          INTEGER NOT NULL,
        created_at       TEXT NOT NULL,
        sent_at          TEXT
    );
    ALTER TABLE tasks ADD COLUMN review_rounds INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE tasks ADD COLUMN ci_attempts INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE tasks ADD COLUMN published_at_ms INTEGER;
    """
)


MIGRATIONS.append(
    # 5: a failed task can be picked up again. The moment it failed bounds the comments that count.
    """
    ALTER TABLE tasks ADD COLUMN failed_at_ms INTEGER;
    """
)

MIGRATIONS.append(
    # 6: review rounds the agent answered without changing code. They have a budget of their own,
    # so questions about the implementation do not use up the rounds that fix it.
    """
    ALTER TABLE tasks ADD COLUMN review_answers INTEGER NOT NULL DEFAULT 0;
    """
)

MIGRATIONS.append(
    # 7: how far the engine's step journal of a task's current attempt was written to events.jsonl
    # (progress.py), so a restart goes on from there instead of writing the attempt's steps again.
    """
    CREATE TABLE progress_cursors (
        task_id          TEXT PRIMARY KEY,
        dispatch_id      TEXT NOT NULL,
        last_ms          INTEGER NOT NULL,
        at_last_ms       INTEGER NOT NULL
    );
    """
)

MIGRATIONS.append(
    # 8: the security screen (screening.py). One verdict per exact text under the screen's policy
    # version (a rejection applies everywhere), and the holds a reviewer decides: an approval is for
    # that task only. Neither keeps the text itself; `author` of a hold is a JSON list of logins.
    # A review batch keeps everyone whose words it carries, earlier notes of its threads included.
    """
    CREATE TABLE screenings (
        digest           TEXT PRIMARY KEY,
        task_id          TEXT NOT NULL,
        kind             TEXT NOT NULL,
        verdict          TEXT NOT NULL CHECK (verdict IN ('allow', 'review', 'block', 'rejected')),
        categories       TEXT NOT NULL DEFAULT '[]',
        reason           TEXT NOT NULL DEFAULT '',
        model            TEXT NOT NULL DEFAULT '',
        policy           TEXT NOT NULL,
        screened_at      TEXT NOT NULL,
        decided_by       TEXT,
        decided_at       TEXT
    );
    CREATE TABLE security_holds (
        task_id          TEXT NOT NULL,
        digest           TEXT NOT NULL,
        kind             TEXT NOT NULL,
        author           TEXT NOT NULL,
        resume_state     TEXT NOT NULL,
        ref              TEXT,
        status           TEXT NOT NULL CHECK (status IN ('open', 'allowed', 'rejected')),
        held_at          TEXT NOT NULL,
        decided_by       TEXT,
        decided_at       TEXT,
        PRIMARY KEY (task_id, digest)
    );
    ALTER TABLE batches ADD COLUMN authors TEXT NOT NULL DEFAULT '[]';
    """
)

MIGRATIONS.append(
    # 9: a person closing one MR of the task is a signal for the agent (take that repository's changes
    # out), not the end of the task. SQLite cannot change a CHECK, so the table is rebuilt as it is.
    """
    CREATE TABLE signals_v9 (
        id               TEXT PRIMARY KEY,
        task_id          TEXT NOT NULL,
        kind             TEXT NOT NULL CHECK (kind IN ('review', 'ci', 'conflict', 'ticket', 'moved', 'closed')),
        repo             TEXT,
        discussion_id    TEXT,
        author           TEXT NOT NULL,
        body             TEXT NOT NULL,
        seen_at          TEXT NOT NULL,
        batch_id         TEXT,
        replied          INTEGER NOT NULL DEFAULT 0
    );
    INSERT INTO signals_v9 (id, task_id, kind, repo, discussion_id, author, body, seen_at, batch_id, replied)
        SELECT id, task_id, kind, repo, discussion_id, author, body, seen_at, batch_id, replied FROM signals;
    DROP TABLE signals;
    ALTER TABLE signals_v9 RENAME TO signals;
    CREATE INDEX signals_task ON signals (task_id, batch_id);
    """
)


MIGRATIONS.append(
    # 10: cleanup (cleanup.py). Each pass and what it did to each leftover; who held the shared workspace
    # when, so a container or a process can be put down to the task that made it.
    """
    CREATE TABLE cleanups (
        id               TEXT PRIMARY KEY,
        trigger          TEXT NOT NULL,
        scope            TEXT NOT NULL CHECK (scope IN ('full', 'independent')),
        mode             TEXT NOT NULL CHECK (mode IN ('report', 'act')),
        status           TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'partial', 'failed', 'interrupted')),
        started_at       TEXT NOT NULL,
        finished_at      TEXT,
        summary          TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX cleanups_started ON cleanups (started_at);
    CREATE TABLE cleanup_items (
        run_id           TEXT NOT NULL,
        kind             TEXT NOT NULL,
        ref              TEXT NOT NULL,
        action           TEXT NOT NULL,
        result           TEXT NOT NULL,
        task_id          TEXT,
        detail           TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY (run_id, kind, ref)
    );
    CREATE TABLE workspace_holds (
        task_id          TEXT NOT NULL,
        started_at       TEXT NOT NULL,
        ended_at         TEXT
    );
    CREATE INDEX workspace_holds_open ON workspace_holds (ended_at);
    CREATE TABLE cleanup_projects (
        name             TEXT PRIMARY KEY,
        task_id          TEXT,
        seen_at          TEXT NOT NULL
    );
    """
)

MIGRATIONS.append(
    # 11: a hold is known only up to the last tick that saw it. While the runner is down nobody records who
    # works in the workspace, so what is made then is put down to no task.
    """
    ALTER TABLE workspace_holds ADD COLUMN seen_at TEXT;
    """
)


MIGRATIONS.append(
    # 12: the issue tracker and the code host this database's tasks belong to (loop.bind_integrations).
    """
    CREATE TABLE integrations (
        role             TEXT PRIMARY KEY,
        identity         TEXT NOT NULL,
        bound_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    """
)


MIGRATIONS.append(
    # 13: a code host's ids are opaque (integrations.Id): "00042" or "1e3" must come back as written, not as
    # 42 or 1000. Columns with no declared type keep each value as given; GitLab's numbers stay numbers.
    """
    CREATE TABLE task_mrs_v13 (
        task_id          TEXT NOT NULL,
        repo             TEXT NOT NULL,
        project_id       NOT NULL,
        iid              NOT NULL,
        url              TEXT NOT NULL,
        state            TEXT NOT NULL DEFAULT 'opened',
        published_sha    TEXT NOT NULL,
        handled_pipeline,
        handled_conflict TEXT,
        PRIMARY KEY (task_id, repo)
    );
    INSERT INTO task_mrs_v13 (task_id, repo, project_id, iid, url, state, published_sha, handled_pipeline,
                              handled_conflict)
        SELECT task_id, repo, project_id, iid, url, state, published_sha, handled_pipeline, handled_conflict
        FROM task_mrs;
    DROP TABLE task_mrs;
    ALTER TABLE task_mrs_v13 RENAME TO task_mrs;
    """
)


MIGRATIONS.append(
    # 14: the review agent (code_review.py). One row per review request on a ticket, also the engine task that
    # does it (`id`). While it is preparing, running or restoring, it holds the shared workspace. `snapshot`
    # is what was reviewed and how to put the workspace back; `result` the runner's decision per MR, fixed
    # before anything is posted, so a retry after a crash posts the same.
    """
    CREATE TABLE review_requests (
        id               TEXT PRIMARY KEY,
        task_id          TEXT NOT NULL,
        n                INTEGER NOT NULL,
        comment_id       TEXT NOT NULL,
        author           TEXT NOT NULL,
        asked_at_ms      INTEGER NOT NULL,
        request          TEXT NOT NULL DEFAULT '',
        state            TEXT NOT NULL CHECK (state IN ('pending', 'preparing', 'running', 'restoring', 'publishing',
                                                        'done', 'refused')),
        snapshot         TEXT NOT NULL DEFAULT '{}',
        verdict          TEXT,
        result           TEXT,
        outcome          TEXT,
        reason           TEXT,
        started_at       TEXT,
        created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        UNIQUE (task_id, comment_id)
    );
    CREATE INDEX review_requests_state ON review_requests (state);
    """
)


MIGRATIONS.append(
    # 15: what a code review found that has to change goes back to the author as a signal of its own
    # (code_review.py, review_agent.fix_rounds). The table is rebuilt as it is, as in 9, for the CHECK.
    """
    CREATE TABLE signals_v15 (
        id               TEXT PRIMARY KEY,
        task_id          TEXT NOT NULL,
        kind             TEXT NOT NULL CHECK (kind IN ('review', 'ci', 'conflict', 'ticket', 'moved', 'closed',
                                                       'code_review')),
        repo             TEXT,
        discussion_id    TEXT,
        author           TEXT NOT NULL,
        body             TEXT NOT NULL,
        seen_at          TEXT NOT NULL,
        batch_id         TEXT,
        replied          INTEGER NOT NULL DEFAULT 0
    );
    INSERT INTO signals_v15 (id, task_id, kind, repo, discussion_id, author, body, seen_at, batch_id, replied)
        SELECT id, task_id, kind, repo, discussion_id, author, body, seen_at, batch_id, replied FROM signals;
    DROP TABLE signals;
    ALTER TABLE signals_v15 RENAME TO signals;
    CREATE INDEX signals_task ON signals (task_id, batch_id);
    """
)

MIGRATIONS.append(
    # 16: what a task is for. `code` ends in merge requests; `research` (the research tag on the ticket when it
    # was taken) ends in an answer on the ticket and publishes nothing, also on a `/continue`.
    """
    ALTER TABLE tasks ADD COLUMN kind TEXT NOT NULL DEFAULT 'code' CHECK (kind IN ('code', 'research'));
    """
)

MIGRATIONS.append(
    # 17: the project channel in Slack (notify.py). The outbox holds every message until the webhook takes it or it
    # goes stale; `key` makes a message enqueued twice (a crash, a repeated tick) one row. `live_while` drops a
    # question or reminder whose task moved on before it went out. slack_task_state is the task state already told,
    # so a transition is told once, also when the runner died between the state change and the telling.
    # tasks.question: the open question's words and options (JSON), written with the needs_input state itself, so
    # the channel can quote them after any crash.
    """
    ALTER TABLE tasks ADD COLUMN question TEXT;
    CREATE TABLE slack_outbox (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        key         TEXT NOT NULL UNIQUE,
        kind        TEXT NOT NULL,
        priority    INTEGER NOT NULL,
        text        TEXT NOT NULL,
        task_id     TEXT,
        live_while  TEXT,
        created_at  REAL NOT NULL,
        expires_at  REAL NOT NULL,
        status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'rejected', 'dropped')),
        attempts    INTEGER NOT NULL DEFAULT 0,
        uncertain   INTEGER NOT NULL DEFAULT 0,
        last_error  TEXT,
        done_at     REAL
    );
    CREATE INDEX slack_outbox_pending ON slack_outbox (status, priority, id);
    CREATE TABLE slack_task_state (
        task_id     TEXT PRIMARY KEY,
        sig         TEXT NOT NULL
    );
    CREATE TABLE slack_meta (
        key         TEXT PRIMARY KEY,
        value       TEXT NOT NULL
    );
    """
)


MIGRATIONS.append(
    # 18: a ticket people worked on, whose merge requests a person asked the review agent to review (code_review.py):
    # kind `review`. The runner wrote none of its code; it only reviews it. SQLite cannot change a CHECK, so the
    # table is rebuilt as it is.
    """
    CREATE TABLE tasks_v18 (
        task_id          TEXT PRIMARY KEY,
        issue_db_id      TEXT NOT NULL,
        state            TEXT NOT NULL,
        summary          TEXT NOT NULL DEFAULT '',
        tag_author       TEXT NOT NULL,
        repo             TEXT NOT NULL,
        repo_path        TEXT NOT NULL,
        branch           TEXT NOT NULL,
        base_branch      TEXT NOT NULL,
        question_id      TEXT,
        question_at_ms   INTEGER,
        reason           TEXT,
        mr_urls          TEXT NOT NULL DEFAULT '[]',
        attempt_started  TEXT,
        created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        extra_repos      TEXT NOT NULL DEFAULT '[]',
        review_rounds    INTEGER NOT NULL DEFAULT 0,
        ci_attempts      INTEGER NOT NULL DEFAULT 0,
        published_at_ms  INTEGER,
        failed_at_ms     INTEGER,
        review_answers   INTEGER NOT NULL DEFAULT 0,
        kind             TEXT NOT NULL DEFAULT 'code' CHECK (kind IN ('code', 'research', 'review')),
        question         TEXT
    );
    INSERT INTO tasks_v18 (task_id, issue_db_id, state, summary, tag_author, repo, repo_path, branch, base_branch,
                           question_id, question_at_ms, reason, mr_urls, attempt_started, created_at, updated_at,
                           extra_repos, review_rounds, ci_attempts, published_at_ms, failed_at_ms, review_answers,
                           kind, question)
        SELECT task_id, issue_db_id, state, summary, tag_author, repo, repo_path, branch, base_branch,
               question_id, question_at_ms, reason, mr_urls, attempt_started, created_at, updated_at,
               extra_repos, review_rounds, ci_attempts, published_at_ms, failed_at_ms, review_answers,
               kind, question FROM tasks;
    DROP TABLE tasks;
    ALTER TABLE tasks_v18 RENAME TO tasks;
    CREATE INDEX tasks_state ON tasks (state);
    """
)


MIGRATIONS.append(
    # 19: test runs of the whole platform (qa.py), queued by `arceus-runner qa run` or a scenario's schedule. One row per run,
    # also the engine task that does it (`id`, qa-<n>). While it is preparing, running or restoring, it holds the
    # shared workspace. `slot` is the scheduled time a run was queued for, so a restart never queues it twice;
    # `stop_requested` is set by `arceus-runner qa stop` and acted on by the runner.
    """
    CREATE TABLE qa_runs (
        id               TEXT PRIMARY KEY,
        n                INTEGER NOT NULL UNIQUE,
        source           TEXT NOT NULL CHECK (source IN ('command', 'schedule')),
        requested_by     TEXT NOT NULL,
        slot             TEXT UNIQUE,
        state            TEXT NOT NULL CHECK (state IN ('pending', 'preparing', 'running', 'restoring', 'publishing',
                                                        'done')),
        stop_requested   INTEGER NOT NULL DEFAULT 0 CHECK (stop_requested IN (0, 1)),
        snapshot         TEXT NOT NULL DEFAULT '{}',
        result           TEXT,
        outcome          TEXT,
        reason           TEXT,
        started_at       TEXT,
        finished_at      TEXT,
        created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    CREATE INDEX qa_runs_state ON qa_runs (state);
    """
)


MIGRATIONS.append(
    # 20: the architecture review (architect.py) runs the way test runs do, so both live in one table: `kind` says
    # which (qa-<n>, arch-<n>; each kind numbered on its own), and `reviewing` is the architecture review's step
    # between the agent and the report, when Codex gives its second opinion on the findings. `arch_findings` is
    # what the reviews found, kept across runs: a finding seen again is the same row, and a person's decision on it
    # (risk accepted, false positive) stays with it until they take it back.
    """
    CREATE TABLE agent_runs (
        id               TEXT PRIMARY KEY,
        kind             TEXT NOT NULL CHECK (kind IN ('qa', 'arch')),
        n                INTEGER NOT NULL,
        source           TEXT NOT NULL CHECK (source IN ('command', 'schedule')),
        requested_by     TEXT NOT NULL,
        slot             TEXT,
        state            TEXT NOT NULL CHECK (state IN ('pending', 'preparing', 'running', 'reviewing', 'restoring',
                                                        'publishing', 'done')),
        stop_requested   INTEGER NOT NULL DEFAULT 0 CHECK (stop_requested IN (0, 1)),
        snapshot         TEXT NOT NULL DEFAULT '{}',
        result           TEXT,
        outcome          TEXT,
        reason           TEXT,
        started_at       TEXT,
        finished_at      TEXT,
        created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        UNIQUE (kind, n),
        UNIQUE (kind, slot)
    );
    INSERT INTO agent_runs (id, kind, n, source, requested_by, slot, state, stop_requested, snapshot, result, outcome,
                            reason, started_at, finished_at, created_at, updated_at)
        SELECT id, 'qa', n, source, requested_by, slot, state, stop_requested, snapshot, result, outcome, reason,
               started_at, finished_at, created_at, updated_at FROM qa_runs;
    DROP TABLE qa_runs;
    CREATE INDEX agent_runs_state ON agent_runs (kind, state);
    CREATE TABLE arch_findings (
        n                INTEGER PRIMARY KEY,
        title            TEXT NOT NULL,
        body             TEXT NOT NULL,
        first_run        INTEGER NOT NULL,
        last_run         INTEGER NOT NULL,
        status           TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'fixed')),
        fixed_run        INTEGER,
        decision         TEXT CHECK (decision IN ('accepted', 'false_positive')),
        decision_note    TEXT,
        decided_at       TEXT,
        created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    """
)


MIGRATIONS.append(
    # 21: what the runner says about itself for the web console (console/), one value per key, JSON: the health
    # checks as they stand now with their detail (`health`), so a failure that has lasted a week still shows why.
    """
    CREATE TABLE runner_state (
        key              TEXT PRIMARY KEY,
        value            TEXT NOT NULL,
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    """
)


MIGRATIONS.append(
    # 22: who decided on an architecture finding, and every decision on it in order (the web console). A decision
    # taken back is a row too: what stood before stays readable after the next person changes it.
    """
    ALTER TABLE arch_findings ADD COLUMN decided_by TEXT;
    CREATE TABLE arch_decisions (
        id               INTEGER PRIMARY KEY,
        finding          INTEGER NOT NULL REFERENCES arch_findings (n),
        decision         TEXT NOT NULL CHECK (decision IN ('accepted', 'false_positive', 'open')),
        note             TEXT NOT NULL DEFAULT '',
        decided_by       TEXT NOT NULL,
        at               TEXT NOT NULL,
        before_decision  TEXT,
        before_note      TEXT
    );
    CREATE INDEX arch_decisions_finding ON arch_decisions (finding, id);
    """
)


MIGRATIONS.append(
    # 23: anonymous volumes (cleanup.py). Which task's labelled container was seen using each one, kept after the
    # container is gone: a `docker rm` without `-v` leaves the volume and nothing on it says whose it is. And when a
    # pass first saw each one unused by any container.
    """
    CREATE TABLE cleanup_volume_owners (
        name             TEXT PRIMARY KEY,
        task_id          TEXT,
        disposable       INTEGER NOT NULL DEFAULT 0,
        seen_at          TEXT NOT NULL
    );
    CREATE TABLE cleanup_orphans (
        name             TEXT PRIMARY KEY,
        created          TEXT,
        unused_since     TEXT NOT NULL
    );
    """
)


MIGRATIONS.append(
    # 24: a background run's own clock and how far it has got (workspace_run.py). `deadline` is when the run is
    # stopped and `test_until` when a test run's agent is told to stop testing and write its report: both fixed when
    # the run is prepared, so the agent's brief, the runner's stop and the console's page give the same times however
    # config.yaml changes later. `progress` (JSON) is what the runner last counted in a test run's plan.md, kept with
    # the run because the console cannot read the workspace and the plan goes with it.
    """
    ALTER TABLE agent_runs ADD COLUMN deadline TEXT;
    ALTER TABLE agent_runs ADD COLUMN test_until TEXT;
    ALTER TABLE agent_runs ADD COLUMN progress TEXT;
    """
)


MIGRATIONS.append(
    # 25: test scenarios (qa_scenarios.py): any number of named test runs, each with its own instructions file and its
    # own schedule, kept here so that one made in the web console is scheduled on the runner's next pass, without a
    # restart. Scenario 1 is the one test runs had before, reading `qa.instructions` (`own_file` 0). A deleted scenario keeps its row (`deleted_at`), so its past
    # runs still name it. `version` goes up on every change: a save made from a page opened before is refused.
    # `agent_runs.scenario` is the scenario a test run is of (0 for an architecture review), and the scheduled time
    # is unique per scenario, so two scenarios set for the same minute are both queued. A test run must name its
    # scenario: a console or command of the version before, which inserts none, is refused here, not counted as one.
    """
    CREATE TABLE qa_scenarios (
        n                INTEGER PRIMARY KEY,
        name             TEXT NOT NULL,
        days             TEXT NOT NULL DEFAULT '[]',
        at               TEXT,
        scheduled        INTEGER NOT NULL DEFAULT 0 CHECK (scheduled IN (0, 1)),
        own_file         INTEGER NOT NULL DEFAULT 1 CHECK (own_file IN (0, 1)),
        version          INTEGER NOT NULL DEFAULT 1,
        created_by       TEXT NOT NULL,
        updated_by       TEXT NOT NULL,
        deleted_at       TEXT,
        created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    INSERT INTO qa_scenarios (n, name, own_file, created_by, updated_by) VALUES (1, 'Main', 0, 'runner', 'runner');
    CREATE TABLE agent_runs_v25 (
        id               TEXT PRIMARY KEY,
        kind             TEXT NOT NULL CHECK (kind IN ('qa', 'arch')),
        n                INTEGER NOT NULL,
        scenario         INTEGER NOT NULL DEFAULT 0,
        source           TEXT NOT NULL CHECK (source IN ('command', 'schedule')),
        requested_by     TEXT NOT NULL,
        slot             TEXT,
        state            TEXT NOT NULL CHECK (state IN ('pending', 'preparing', 'running', 'reviewing', 'restoring',
                                                        'publishing', 'done')),
        stop_requested   INTEGER NOT NULL DEFAULT 0 CHECK (stop_requested IN (0, 1)),
        snapshot         TEXT NOT NULL DEFAULT '{}',
        result           TEXT,
        outcome          TEXT,
        reason           TEXT,
        started_at       TEXT,
        finished_at      TEXT,
        created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        deadline         TEXT,
        test_until       TEXT,
        progress         TEXT,
        CHECK ((kind = 'qa' AND scenario > 0) OR (kind = 'arch' AND scenario = 0)),
        UNIQUE (kind, n),
        UNIQUE (kind, scenario, slot)
    );
    INSERT INTO agent_runs_v25 (id, kind, n, scenario, source, requested_by, slot, state, stop_requested, snapshot,
                                result, outcome, reason, started_at, finished_at, created_at, updated_at, deadline,
                                test_until, progress)
        SELECT id, kind, n, CASE kind WHEN 'qa' THEN 1 ELSE 0 END, source, requested_by, slot, state, stop_requested,
               snapshot, result, outcome, reason, started_at, finished_at, created_at, updated_at, deadline,
               test_until, progress FROM agent_runs;
    DROP TABLE agent_runs;
    ALTER TABLE agent_runs_v25 RENAME TO agent_runs;
    CREATE INDEX agent_runs_state ON agent_runs (kind, state);
    """
)


MIGRATIONS.append(
    # 26: advisory triage (secops.py), runs of kind `secops`, which have no scenario (0, as an architecture review);
    # SQLite cannot change a CHECK, so agent_runs is rebuilt as 25 left it, every column and row as they were, with
    # only its checks admitting `secops`. `advisory_verdicts` is what each run decided to send to the advisory
    # register, one row per advisory and repository: `sending` is written before the request and settled after it
    # (`sent`, or `refused` with the register's words), `known` is a verdict the register had already from an earlier
    # run. `changed` is the advisory's marker when the run read it: the same verdict is sent again only once it moved.
    # `advisory` is the register's id, opaque (integrations.Id): no declared type, as in 13, so "0042" comes back as
    # written.
    """
    CREATE TABLE agent_runs_v26 (
        id               TEXT PRIMARY KEY,
        kind             TEXT NOT NULL CHECK (kind IN ('qa', 'arch', 'secops')),
        n                INTEGER NOT NULL,
        scenario         INTEGER NOT NULL DEFAULT 0,
        source           TEXT NOT NULL CHECK (source IN ('command', 'schedule')),
        requested_by     TEXT NOT NULL,
        slot             TEXT,
        state            TEXT NOT NULL CHECK (state IN ('pending', 'preparing', 'running', 'reviewing', 'restoring',
                                                        'publishing', 'done')),
        stop_requested   INTEGER NOT NULL DEFAULT 0 CHECK (stop_requested IN (0, 1)),
        snapshot         TEXT NOT NULL DEFAULT '{}',
        result           TEXT,
        outcome          TEXT,
        reason           TEXT,
        started_at       TEXT,
        finished_at      TEXT,
        created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        deadline         TEXT,
        test_until       TEXT,
        progress         TEXT,
        CHECK ((kind = 'qa' AND scenario > 0) OR (kind IN ('arch', 'secops') AND scenario = 0)),
        UNIQUE (kind, n),
        UNIQUE (kind, scenario, slot)
    );
    INSERT INTO agent_runs_v26 (id, kind, n, scenario, source, requested_by, slot, state, stop_requested, snapshot,
                                result, outcome, reason, started_at, finished_at, created_at, updated_at, deadline,
                                test_until, progress)
        SELECT id, kind, n, scenario, source, requested_by, slot, state, stop_requested, snapshot, result, outcome,
               reason, started_at, finished_at, created_at, updated_at, deadline, test_until, progress FROM agent_runs;
    DROP TABLE agent_runs;
    ALTER TABLE agent_runs_v26 RENAME TO agent_runs;
    CREATE INDEX agent_runs_state ON agent_runs (kind, state);
    CREATE TABLE advisory_verdicts (
        run              INTEGER NOT NULL,
        advisory         NOT NULL,
        repo             TEXT NOT NULL,
        verdict          TEXT NOT NULL,
        evidence         TEXT NOT NULL,
        changed          TEXT NOT NULL,
        state            TEXT NOT NULL CHECK (state IN ('sending', 'sent', 'known', 'refused')),
        answer           TEXT,
        updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        PRIMARY KEY (run, advisory, repo)
    );
    """
)


MIGRATIONS.append(
    # 27: an attempt's pauses for a used-up usage limit, so its ceiling (limits.attempt_ceiling) counts only the time
    # it could work: JSON {dispatch, since, total}, the attempt it is about, when the pause now running began (null
    # when none runs) and the seconds of the pauses that ended. Another attempt's is no pause of this one.
    """
    ALTER TABLE tasks ADD COLUMN attempt_pause TEXT;
    """
)


MIGRATIONS.append(
    # 28: when a queued ticket's turn let its decision go for good (Delivery._not_taken: no longer queued, the tag set
    # again since or its author no longer allowed, the ticket gone). Such a decision is out of the queue for the
    # runner, the console and the channel alike, after a restart too, and its turn does not come again: the ticket is
    # queued again only by a new tag event, which is a decision of its own. A decision of an older runner is not let go.
    """
    ALTER TABLE trigger_decisions ADD COLUMN let_go_at TEXT;
    """
)


MIGRATIONS.append(
    # 29: `/stop <KEY>` on a ticket (stops.py). A task is stopped only by a `/stop` written at or after
    # `stop_after_ms`, when its current run was asked for: the tag's time when it was taken, the `/continue` comment's
    # when it was resumed. So an older `/stop` never stops a later run. A task already there counts from the upgrade.
    """
    ALTER TABLE tasks ADD COLUMN stop_after_ms INTEGER;
    UPDATE tasks SET stop_after_ms = CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER)
    """
)
