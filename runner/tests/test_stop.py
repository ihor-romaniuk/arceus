"""`/stop <KEY>` on a ticket: the runner stops working on it wherever it is, and nothing starts it again by itself."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from arceus_runner.engine import Engine
from arceus_runner.gitops import GitError
from arceus_runner.integrations import key_part

from .harness import git, take, World
from .test_review import later, published
from .test_security import EVIL, REVIEW, decide, hold_code, queue

EYES = [{"reaction": "eyes", "author": {"login": "agent-runner"}}]


def session(w: World) -> str:
    """The engine's tmux session of the shared workspace."""
    return Engine.folder_session(w.cfg.paths.workspace)


def said(w: World, marker: str, db_id: str = "2-1") -> list[str]:
    """The bot's comments on the ticket whose journal kind starts with `marker` (`stop:`, `stopped:`...)."""
    return [c for c in w.bot_comments(db_id) if f"[arceus:{marker}" in c]


def dispatched(w: World) -> list[str]:
    return [c["argv"][1] for c in w.calls("dispatch")]


def stop_calls(w: World) -> list[dict]:
    return [c for c in w.calls("night-shift") if c["argv"][:1] == ["stop"]]


def kills(w: World) -> list[str]:
    """The tmux sessions the runner ended. One folder has one session, whichever task runs in it next."""
    return [c["argv"][c["argv"].index("-t") + 1].lstrip("=") for c in w.calls("tmux") if "kill-session" in c["argv"]]


def asking(w: World) -> None:
    take(w)
    w.set_engine(lambda s: s["tasks"]["ACME-1"].update(
        state="needs_input", attempt_live=False,
        question={"id": "q-1", "text": "Postgres or SQLite?", "options": ["Postgres", "SQLite"]}))
    w.tick()
    assert w.store.task("ACME-1").state == "needs_input" and "agent-needs-input" in w.yt.issue_tags["2-1"]


def stopped_running(w: World, who: str = "a.smith") -> None:
    """ACME-1 taken and at work, then stopped by `who` while the agent works."""
    take(w)
    (w.repo / "half.txt").write_text("half done\n")
    w.yt.comment("2-1", who, "/stop ACME-1")
    w.tick()
    assert w.store.task("ACME-1").state == "stopped"


def test_a_stop_ends_the_running_attempt_and_nothing_starts_it_again(w):
    stopped_running(w)
    task = w.store.task("ACME-1")
    assert task.reason == "stopped with /stop by a.smith" and task.failed_at_ms
    # The worker is gone: the engine counts no attempt of it as live, and its session is ended.
    engine = w.engine_state()
    assert engine["tasks"]["ACME-1"]["attempt_live"] is False and session(w) not in engine.get("sessions", [])
    # What the agent left uncommitted is kept on the task branch, and the shared folder is clean for the next task.
    assert git(w.repo, "log", "-1", "--format=%s").startswith("WIP [ACME-1]")
    assert git(w.repo, "status", "--porcelain") == ""
    # Ended at once: one comment says so, with no "stopping" before it.
    [final] = said(w, "stopped:")
    assert said(w, "stop:") == []
    assert "as a.smith asked" in final and "`/continue`" in final and "`agent/ACME-1-fix-login-page`" in final
    assert "`WIP [ACME-1]` commit in `acme-platform`" in final
    [asked] = [c for c in w.yt.comments["2-1"] if c["text"].startswith("/stop")]
    assert w.yt.reactions[asked["id"]] == EYES
    assert w.events_named("stop_requested")[0]["author"] == "a.smith"

    w.restart()
    for _ in range(3):
        w.tick()
    # Not resumed although the engine's record still says `running` with no live session, not dispatched again.
    assert w.calls("worker-send") == [] and dispatched(w) == ["ACME-1"]
    assert w.store.task("ACME-1").state == "stopped"
    assert said(w, "stop:") == [] and len(said(w, "stopped:")) == 1


def test_the_next_ticket_starts_once_the_stopped_one_lets_the_folder_go(w):
    take(w)
    w.yt.add_issue(2, ("b1", "j.doe", "+agent"))
    w.tick()
    assert dispatched(w) == ["ACME-1"]
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "stopped" and dispatched(w) == ["ACME-1", "ACME-2"]


def test_a_worker_that_does_not_end_keeps_the_task_and_the_folder_until_it_does(w):
    take(w)
    w.set_engine(lambda s: s.update(unkillable=[session(w)]))
    w.yt.add_issue(2, ("b1", "j.doe", "+agent"))
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    w.tick()
    # Not confirmed: the task still holds the shared folder, nothing new starts in it, nothing resumes it.
    assert w.store.task("ACME-1").state == "dispatched" and dispatched(w) == ["ACME-1"]
    assert w.calls("worker-send") == [] and w.events_named("stop_unconfirmed")
    assert said(w, "stopped:") == [] and len(said(w, "stop:")) == 1

    w.restart()  # the stop is kept across a restart, and finished once the worker can be ended
    w.set_engine(lambda s: s.update(unkillable=[]))
    w.tick()
    assert w.store.task("ACME-1").state == "stopped"
    w.tick()
    assert dispatched(w) == ["ACME-1", "ACME-2"]
    assert len(said(w, "stop:")) == 1 and len(said(w, "stopped:")) == 1


def test_a_tmux_that_cannot_be_asked_is_never_taken_for_a_stopped_worker(w):
    take(w)
    w.set_engine(lambda s: s.update(tmux_fails=True))
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "dispatched" and said(w, "stopped:") == []
    w.set_engine(lambda s: s.update(tmux_fails=False))
    w.tick()
    assert w.store.task("ACME-1").state == "stopped" and len(said(w, "stopped:")) == 1


def test_a_stop_before_the_work_is_published_publishes_nothing(w):
    take(w)
    w.agent_commits()
    w.settle("ACME-1", "waiting_review")
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")  # read on the same tick, before the runner publishes
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "stopped"
    assert w.gl.mrs == [] and w.remote_branch("agent/ACME-1-fix-login-page") is None


def test_a_stop_while_the_agent_asks_wins_over_an_answer_in_the_same_poll(w):
    asking(w)
    w.yt.comment("2-1", "a.smith", "2")
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    w.tick()
    task = w.store.task("ACME-1")
    assert task.state == "stopped" and task.question_id is None and w.calls("worker-send") == []
    assert "agent-needs-input" not in w.yt.issue_tags["2-1"]
    assert said(w, "stop:") == [] and len(said(w, "stopped:")) == 1  # nothing to wait for: one comment says it


def test_a_stop_in_code_review_lists_the_merge_requests_and_answers_no_note(w):
    published(w)
    w.gl.note(1, "reviewer", "@acme-agent-bot Please rename this function", path="app/login.py", line=12)
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    later(w)
    later(w)
    assert w.store.task("ACME-1").state == "stopped" and w.calls("worker-send") == []
    [final] = said(w, "stopped:")
    assert w.gl.mrs[0]["web_url"] in final and "stay open" in final
    assert not [e for e in w.events_named("review_signal") if e.get("kind") == "ticket"]


def test_stopping_a_waiting_ticket_leaves_the_one_at_work_alone(w):
    published(w)  # ACME-1 waits in Code Review
    w.yt.add_issue(2, ("b1", "j.doe", "+agent"))
    w.tick()
    w.tick()
    assert w.store.task("ACME-2").state == "dispatched"
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    assert w.store.task("ACME-1").state == "stopped"
    engine = w.engine_state()
    assert engine["tasks"]["ACME-2"]["attempt_live"] is True and session(w) in engine["sessions"]
    assert stop_calls(w) == [] and w.store.task("ACME-2").state == "dispatched"


def test_a_queued_ticket_is_not_started_and_comes_back_when_tagged_again(w):
    take(w)  # ACME-1 holds the folder
    w.yt.add_issue(2, ("b1", "j.doe", "+agent"))
    w.tick()
    assert w.store.task("ACME-2") is None and [d.issue_key for d in w.store.accepted_untaken()] == ["ACME-2"]
    w.yt.comment("2-2", "j.doe", "/stop ACME-2")
    w.tick()
    assert "agent" not in w.yt.issue_tags["2-2"] and w.store.accepted_untaken() == []
    [note] = said(w, "stop-queued:", "2-2")
    assert "as j.doe asked" in note and "put the `agent` tag back" in note
    [asked] = [c for c in w.yt.comments["2-2"] if c["text"].startswith("/stop")]
    assert w.yt.reactions[asked["id"]] == EYES

    w.agent_commits()
    w.settle("ACME-1", "waiting_review")
    w.tick()
    w.restart()
    w.tick()
    w.tick()
    assert dispatched(w) == ["ACME-1"] and len(said(w, "stop-queued:", "2-2")) == 1

    # Tagged again: a new request, which the old `/stop` does not touch.
    w.yt.clock += 1000
    w.yt.activities["2-2"].append({"id": "b2", "timestamp": w.yt.clock, "author": {"login": "j.doe"},
                                   "added": [{"name": "agent"}], "removed": []})
    w.yt.issue_tags["2-2"].add("agent")
    w.tick()
    w.tick()
    assert dispatched(w) == ["ACME-1", "ACME-2"]


def test_a_queued_stop_finishes_after_a_tracker_outage(w):
    take(w)
    w.yt.add_issue(2, ("b1", "j.doe", "+agent"))
    w.tick()
    w.yt.comment("2-2", "j.doe", "/stop ACME-2")
    w.yt.fail_once[("DELETE", "/api/issues/2-2/tags/t-agent")] = 503
    w.tick()
    assert w.store.accepted_untaken() == []  # recorded first: it cannot start while the tag waits to come off
    w.tick()
    w.tick()
    assert "agent" not in w.yt.issue_tags["2-2"] and len(said(w, "stop-queued:", "2-2")) == 1


def test_only_a_stop_for_this_ticket_from_someone_allowed_stops_it(w):
    take(w)
    for who, text in (("j.doe", "> /stop ACME-1"), ("j.doe", "```\n/stop ACME-1\n```"), ("j.doe", "/stopper ACME-1"),
                      (w.yt.login, "/stop ACME-1"), ("j.doe", "We could /stop ACME-1 later")):
        w.yt.comment("2-1", who, text)
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "dispatched" and said(w, "stop") == []

    w.yt.comment("2-1", "mallory", "/stop ACME-1")
    w.yt.comment("2-1", "j.doe", "/stop ACME-2")
    w.yt.comment("2-1", "j.doe", "/stop")
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "dispatched" and stop_calls(w) == []
    refused = said(w, "stop-refused:")
    assert len(refused) == 3  # one each, however often the ticket is read
    assert any("@mallory" in c and "only the people who may start the agent" in c for c in refused)
    assert any("`/stop ACME-2` names another ticket" in c and "`/stop ACME-1`" in c for c in refused)
    assert any("needs this ticket's number" in c and "`/stop ACME-1`" in c for c in refused)

    w.yt.comment("2-1", "a.smith", "  /STOP acme-1  \nthe approach is wrong, we will rethink it")
    w.tick()
    assert w.store.task("ACME-1").state == "stopped"


def test_a_stop_that_does_not_stop_is_no_answer_and_no_review_note(w):
    asking(w)
    w.yt.comment("2-1", "j.doe", "/stop")
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "needs_input" and w.calls("worker-send") == []
    w.yt.comment("2-1", "j.doe", "Postgres")
    w.tick()
    [send] = w.calls("worker-send")
    assert "/stop" not in send["argv"][-1]


def test_a_stop_that_does_not_stop_is_no_review_note(w):
    published(w)
    w.yt.comment("2-1", "j.doe", "/stop ACME-2")
    later(w)
    later(w)
    assert w.store.task("ACME-1").state == "code_review" and w.calls("worker-send") == []
    assert not [e for e in w.events_named("review_signal") if e.get("kind") == "ticket"]


def test_a_stop_written_before_the_ticket_was_queued_does_not_stop_it(w):
    db_id = w.yt.add_issue(1, ("a1", "j.doe", "+agent"))
    w.yt.comment(db_id, "j.doe", "/stop ACME-1")
    w.yt.activities[db_id][0]["timestamp"] = w.yt.clock + 10  # tagged after the comment
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "dispatched" and said(w, "stop") == []


def test_continue_picks_a_stopped_task_up_and_the_old_stop_stays_spent(w):
    stopped_running(w)
    w.yt.comment("2-1", "j.doe", "/continue Only the login part, please")
    w.tick()
    w.tick()
    [send] = w.calls("worker-send")
    text = send["argv"][-1]
    assert "a.smith stopped it with /stop" in text and "closed every merge request" not in text
    assert text.endswith("Only the login part, please")
    assert w.store.task("ACME-1").state == "dispatched"
    for _ in range(3):
        w.tick()
    assert w.store.task("ACME-1").state == "dispatched" and len(said(w, "stopped:")) == 1


def test_a_task_stopped_before_it_started_starts_from_the_ticket_on_continue(w):
    w.yt.state_rules["In Progress"] = {"error": "bad request", "error_description": "Estimation is required"}
    take(w)
    assert w.store.task("ACME-1").state == "claimed" and w.calls("dispatch") == []
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    assert w.store.task("ACME-1").state == "stopped" and stop_calls(w) == []
    [final] = said(w, "stopped:")
    assert "had not started" in final

    del w.yt.state_rules["In Progress"]
    w.yt.comment("2-1", "j.doe", "/continue")
    w.tick()
    w.tick()
    [d] = w.calls("dispatch")
    assert "/stop" not in d["argv"][-1] and w.store.task("ACME-1").state == "dispatched"


def test_a_pending_continue_is_called_off(w):
    from .test_continue import failed
    failed(w)
    w.set_engine(lambda s: s["next_rc"].update({"worker-send": 6}))
    w.yt.comment("2-1", "j.doe", "/continue")
    w.tick()
    assert w.store.pending_continues()
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    w.tick()
    assert w.store.pending_continues() == [] and w.store.task("ACME-1").state == "stopped"
    assert len(w.calls("worker-send")) == 1  # only the try Bulava answered busy
    assert w.engine_state()["tasks"]["ACME-1"]["attempts"][-1]["kind"] == "initial"  # never resumed


def test_a_merge_not_yet_armed_is_called_off_and_one_armed_is_said(w):
    published(w)
    [mr] = w.store.task_mrs("ACME-1")
    armed = f"ACME-1:merge:{key_part(mr.project_id)}:{key_part(mr.iid)}:aaaaaaaaaaaa"
    waiting = f"ACME-1:merge:{key_part(mr.project_id)}:{key_part(mr.iid)}:bbbbbbbbbbbb"
    with w.store.transaction():
        w.store.action_intent(armed, "ACME-1", "merge", json.dumps({"url": mr.url}))
        w.store.action_done(armed, json.dumps({"result": "set", "by": "j.doe"}))
        # Journaled at publishing, not yet set on the code host (it was unwell then).
        w.store.action_intent(waiting, "ACME-1", "merge", json.dumps({"repo_id": mr.project_id, "iid": mr.iid,
                                                                       "url": mr.url, "sha": "b" * 40, "by": "j.doe"}))
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    status, result = w.store.action(waiting)
    assert status == "done" and json.loads(result) == {"result": "refused: the ticket was stopped with /stop",
                                                       "by": "j.doe"}
    [final] = said(w, "stopped:")
    assert "set to merge once their pipeline passes before the stop, and still are" in final and mr.url in final


def test_a_stop_while_a_text_is_held_drops_the_hold(w):
    w.screen.rules.append((EVIL, REVIEW))
    queue(w, description=EVIL)
    w.tick()
    assert w.store.task("ACME-1").state == "security_hold"
    code = hold_code(w)
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    assert w.store.task("ACME-1").state == "stopped" and w.store.open_hold_of("ACME-1") is None
    decide(w, "allow", code)  # a decision after the stop starts nothing
    w.tick()
    assert w.calls("dispatch") == [] and w.store.task("ACME-1").state == "stopped"


def instance(w: World) -> Path:
    """The engine's record of the shared workspace's folder: which task it last started there."""
    return w.cfg.paths.bulava_state / "instances" / session(w).removeprefix("night-")


def starting(w: World) -> Path:
    """A start under way in the shared workspace: the engine's folder lock, held by a live process (this one)."""
    lock = w.cfg.paths.bulava_state / "locks" / f"task-life-{session(w).removeprefix('night-')}"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(f"{os.getpid()}\n")
    return lock


@pytest.mark.parametrize("folder", ["another task's", "starting", "nobody's"])
def test_a_folder_session_that_is_not_the_task_s_is_never_ended(w, folder):
    take(w)
    if folder == "starting":  # and no task named yet
        (instance(w) / "task-id").unlink()
        starting(w)
    elif folder == "nobody's":  # the engine names no task in it, and no start is under way: not shown to be this one
        (instance(w) / "task-id").unlink()
    else:
        (instance(w) / "task-id").write_text("ACME-9\n")
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    w.tick()
    assert stop_calls(w) == [] and session(w) in w.engine_state()["sessions"]
    assert w.store.task("ACME-1").state == "dispatched" and w.events_named("stop_unconfirmed")


def test_a_stop_written_while_the_task_had_failed_does_not_stop_the_continued_run(w):
    from .test_continue import failed
    failed(w)
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")  # nothing of it runs: not read, not answered
    w.tick()
    w.yt.comment("2-1", "j.doe", "/continue")
    w.tick()
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "dispatched" and said(w, "stop") == []


def test_a_start_still_under_way_is_waited_for_then_ended_and_never_resumed(w):
    take(w)
    record = w.engine_state()["tasks"]["ACME-1"]
    # As after a crash in the middle of the dispatch: the runner has the task taken, the engine's start of it is not
    # done yet (its session is up, its record and the folder's task not written).
    w.store.update_task("ACME-1", state="claimed")
    w.set_engine(lambda s: s["tasks"].pop("ACME-1"))
    (instance(w) / "task-id").unlink()
    lock = starting(w)
    w.yt.add_issue(2, ("b1", "j.doe", "+agent"))
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "claimed" and stop_calls(w) == [] and dispatched(w) == ["ACME-1"]
    assert session(w) in w.engine_state()["sessions"] and said(w, "stopped:") == []

    shutil.rmtree(lock)  # the start is done: the engine names the task in the folder and keeps its record
    (instance(w) / "task-id").write_text("ACME-1\n")
    w.set_engine(lambda s: s["tasks"].update({"ACME-1": record}))
    w.tick()
    assert w.store.task("ACME-1").state == "stopped" and kills(w) == [session(w)]
    w.restart()
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "stopped" and w.calls("worker-send") == []
    assert dispatched(w) == ["ACME-1", "ACME-2"]


def test_a_continue_the_engine_took_before_a_crash_is_ended_like_any_work(w):
    from .test_continue import failed
    failed(w)
    w.yt.comment("2-1", "j.doe", "/continue")
    [asked] = [c for c in w.yt.comments["2-1"] if c["text"] == "/continue"]
    with w.store.transaction():  # journaled, then taken by the engine; the runner went down before it wrote so
        w.store.action_intent(f"ACME-1:continue:{key_part(asked['id'], keep_dash=True)}", "ACME-1", "continue",
                              json.dumps({"comment": asked["id"], "author": "j.doe", "created": asked["created"],
                                          "text": ""}))
    w.set_engine(lambda s: s["tasks"]["ACME-1"].update(state="running", attempt_live=True))
    w.yt.add_issue(2, ("b1", "j.doe", "+agent"))
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    assert w.store.task("ACME-1").state == "stopped" and w.store.pending_continues() == []
    assert len(stop_calls(w)) == 1 and kills(w) == [session(w)]
    assert w.calls("worker-send") == []


def test_a_stop_after_a_continue_read_in_the_same_poll_calls_it_off(w):
    from .test_continue import failed
    failed(w)
    w.yt.comment("2-1", "j.doe", "/continue")
    w.yt.comment("2-1", "a.smith", "/stop ACME-1")
    w.tick()
    w.tick()
    assert w.calls("worker-send") == [] and w.store.pending_continues() == []
    assert w.store.task("ACME-1").state == "stopped" and len(said(w, "stopped:")) == 1


def test_a_stop_before_a_continue_read_in_the_same_poll_leaves_the_continue_alone(w):
    from .test_continue import failed
    failed(w)
    w.yt.comment("2-1", "a.smith", "/stop ACME-1")
    w.yt.comment("2-1", "j.doe", "/continue")
    w.tick()
    w.tick()
    assert len(w.calls("worker-send")) == 1 and w.store.task("ACME-1").state == "dispatched"
    assert said(w, "stop") == []


def test_work_that_cannot_be_saved_keeps_the_stop_open_and_the_ticket_is_told(w, monkeypatch):
    take(w)
    (w.repo / "half.txt").write_text("half done\n")
    git_ = w.runner.delivery.git
    real = git_.commit_all

    def refuse(path, message):
        raise GitError("git commit: a hook refused it")

    monkeypatch.setattr(git_, "commit_all", refuse)
    w.yt.add_issue(2, ("b1", "j.doe", "+agent"))
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    w.tick()
    # The worker is gone, its work is not saved: the task keeps the workspace, nothing new starts there.
    assert session(w) not in w.engine_state()["sessions"] and w.store.task("ACME-1").state == "dispatched"
    assert dispatched(w) == ["ACME-1"] and said(w, "stopped:") == [] and said(w, "stop:") == []
    [unsaved] = said(w, "stop-unsaved:")
    assert "a hook refused it" in unsaved and "`acme-platform`" in unsaved

    monkeypatch.setattr(git_, "commit_all", real)
    w.tick()
    assert w.store.task("ACME-1").state == "stopped"
    assert git(w.repo, "log", "-1", "--format=%s", "agent/ACME-1-fix-login-page").startswith("WIP [ACME-1]")
    assert dispatched(w) == ["ACME-1", "ACME-2"] and len(said(w, "stop-unsaved:")) == 1


def retag(w: World, db_id: str, activity: str) -> None:
    w.yt.clock += 1000
    w.yt.activities[db_id].append({"id": activity, "timestamp": w.yt.clock, "author": {"login": "j.doe"},
                                   "added": [{"name": "agent"}], "removed": []})
    w.yt.issue_tags[db_id].add("agent")


@pytest.mark.parametrize("lost", ["the comment", "the untag"])
def test_a_queued_stop_finished_after_an_outage_leaves_a_tag_put_on_again(w, lost):
    take(w)
    w.yt.add_issue(2, ("b1", "j.doe", "+agent"))
    w.tick()
    w.yt.comment("2-2", "j.doe", "/stop ACME-2")
    if lost == "the comment":  # the tag came off, the comment did not go
        w.yt.fail_once[("POST", "/api/issues/2-2/comments")] = 503
    else:  # the tag could not be taken off yet
        w.yt.fail_once[("DELETE", "/api/issues/2-2/tags/t-agent")] = 503
    w.tick()
    assert said(w, "stop-queued:", "2-2") == []
    retag(w, "2-2", "b2")  # a person queues it again before the runner finished
    w.tick()
    assert "agent" in w.yt.issue_tags["2-2"]
    [note] = said(w, "stop-queued:", "2-2")
    assert ("is taken off" in note) if lost == "the comment" else ("put on again since" in note)
    w.agent_commits()
    w.settle("ACME-1", "waiting_review")
    w.tick()
    w.tick()
    assert dispatched(w) == ["ACME-1", "ACME-2"]


def test_a_text_held_again_after_a_stop_waits_for_a_decision_on_its_new_notice(w):
    w.screen.rules.append((EVIL, REVIEW))
    queue(w, description=EVIL)
    w.tick()
    code = hold_code(w)
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    w.yt.comment("2-1", "a.smith", f"/security-allow {code}")  # after the stop: nothing waits for it
    w.yt.comment("2-1", "j.doe", "/continue")
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "security_hold" and w.calls("dispatch") == []
    assert len([c for c in w.bot_comments() if f"[arceus:security:{code}" in c]) == 2  # a notice of its own
    decide(w, "allow", code)
    w.tick()
    assert len(w.calls("dispatch")) == 1


def test_a_stop_while_publishing_lists_what_already_reached_the_code_host(w, monkeypatch):
    take(w)
    w.agent_commits()
    w.settle("ACME-1", "waiting_review")
    real = w.store.upsert_mr

    def lost(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(w.store, "upsert_mr", lost)
    w.tick()  # pushed and the merge request made on the host, then the runner could not write it down
    assert w.store.task("ACME-1").state == "publishing" and len(w.gl.mrs) == 1 and w.store.task_mrs("ACME-1") == []
    monkeypatch.setattr(w.store, "upsert_mr", real)
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    assert w.store.task("ACME-1").state == "stopped" and len(w.gl.mrs) == 1
    [final] = said(w, "stopped:")
    assert "It was publishing when it stopped" in final and w.gl.mrs[0]["web_url"] in final


def test_a_thread_reply_not_posted_yet_waits_while_the_task_is_stopped(w):
    published(w)
    [mr] = w.store.task_mrs("ACME-1")
    thread = w.gl.note(mr.iid, "reviewer", "Why this name?")
    w.yt.comment("2-1", "j.doe", "/stop ACME-1")
    w.tick()
    assert w.store.task("ACME-1").state == "stopped"
    with w.store.transaction():  # a round's answer the code host had not taken when the ticket was stopped
        w.store.action_intent("ACME-1:reply:s-1", "ACME-1", "reply", json.dumps(
            {"signal": "s-1", "repo": mr.repo, "discussion": thread, "body": "Because the module says so.",
             "project_id": mr.project_id, "iid": mr.iid, "mr_url": mr.url}))
    for _ in range(3):
        w.tick()
    notes = next(d for d in w.gl.discussions[mr.iid] if d["id"] == thread)["notes"]
    assert len(notes) == 1 and w.store.action("ACME-1:reply:s-1")[0] == "intent"  # not posted, not dropped
