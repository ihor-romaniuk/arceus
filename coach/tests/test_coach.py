"""Coach's script: the server read against a real config and database, which merge requests count, the lessons it
refuses, the registry, and where a mark may go. Nothing reaches a network or a real server."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("coach", ROOT / "coach" / "skills" / "coach" / "coach.py")
coach = importlib.util.module_from_spec(spec)
spec.loader.exec_module(coach)

SERVER = {"tracker_url": "https://tracker.example",
          "code_host": {"url": "https://gitlab.example", "group": "acme", "projects": [], "exclude_repos": [],
                        "include_subgroups": True},
          "bots": ["agent"], "key": "GH", "files": {"project_notes": "notes", "qa": None}, "agent_notes": None,
          # As the runner lists them for its agent: subgroups in, exclude_repos already out.
          "repos": [{"id": 7, "path": "app", "relative_path": "app", "default_branch": "main",
                     "path_with_namespace": "acme/app", "ssh_url": "ssh://git@ssh.gitlab.example:2222/acme/app.git"},
                    {"id": 8, "path": "infra", "relative_path": "infra", "default_branch": "main",
                     "path_with_namespace": "acme/infra", "ssh_url": "ssh://git@ssh.gitlab.example:2222/acme/infra.git"},
                    {"id": 9, "path": "web", "relative_path": "nested/web", "default_branch": "main",
                     "path_with_namespace": "acme/nested/web",
                     "ssh_url": "ssh://git@ssh.gitlab.example:2222/acme/nested/web.git"}],
          "tasks": [{"task_id": "GH-1400", "state": "failed", "reason": "not one of this task's repositories",
                     "question": None},
                    {"task_id": "GH-1401", "state": "done", "reason": "merge requests merged", "question": None}]}


@pytest.fixture(autouse=True)
def nothing_real(tmp_path, monkeypatch):
    monkeypatch.setattr(coach, "HOME", tmp_path / "home")
    monkeypatch.setattr(coach, "token", lambda: "token")
    monkeypatch.setattr(coach.OPENER, "open", lambda *a, **k: pytest.fail("network"))  # where every GitLab call goes
    monkeypatch.setattr(coach, "read_server", lambda *a: SERVER)


REPOS = [{"id": 7, "path": "app", "path_with_namespace": "acme/app", "default_branch": "main", "ssh_url_to_repo": "a"},
         {"id": 8, "path": "infra", "path_with_namespace": "acme/infra", "default_branch": "main", "ssh_url_to_repo": "i"},
         {"id": 9, "path": "web", "path_with_namespace": "acme/nested/web", "default_branch": "main",
          "ssh_url_to_repo": "w"}]


def mr(iid, state="merged", branch="feature", title=None, repo="app", pid=7):
    return {"iid": iid, "project_id": pid, "state": state, "source_branch": branch, "title": title or f"MR {iid}",
            "web_url": f"https://gitlab.example/acme/{repo}/-/merge_requests/{iid}", "description": "",
            "references": {"full": f"acme/{repo}!{iid}"}, "merged_at": f"2026-11-{10 + iid:02d}T10:00:00Z",
            "updated_at": "2026-11-29T10:00:00Z"}


def note(nid, author="lead", system=False):
    return {"id": nid, "author": {"username": author} if author else None, "created_at": "2026-11-20T10:00:00Z",
            "body": "use a timeout", "system": system}


class FakeGitLab:
    url = "https://gitlab.example"

    def __init__(self, mrs=(), commits=None, discussions=None, repos=REPOS):
        self.mrs, self.commits, self.discussions, self.repos = list(mrs), commits or {}, discussions or {}, repos
        self.posted, self.read, self.notes = [], [], {}

    def get(self, path):
        if "/merge_requests/" in path:
            pid, iid = path.split("/")[1], int(path.rsplit("/", 1)[1])
            return next(m for m in self.mrs if str(m["project_id"]) == pid and m["iid"] == iid)
        pytest.fail(f"coach asked GitLab for {path}; the repositories come from the server")

    def post(self, path, body):
        self.posted.append(path)
        self.notes.setdefault(path, []).append(body)
        if path.endswith("/merge_requests"):
            self.mrs.append({**mr(100 + len(self.mrs), "opened", body["source_branch"], pid=int(path.split("/")[1])),
                             "web_url": f"https://gitlab.example/new/{len(self.posted)}"})
        return {"web_url": f"https://gitlab.example/new/{len(self.posted)}"}

    def paged(self, path, **params):
        self.read.append((path, params))
        if path.endswith("/notes"):
            return [{"body": b["body"]} for b in self.notes.get(path, [])]
        if path.endswith("/merge_requests"):
            return [m for m in self.mrs if path == f"projects/{m['project_id']}/merge_requests"
                    and params.get("source_branch", m["source_branch"]) == m["source_branch"]
                    and params.get("state", m["state"]) == m["state"]]
        iid = int(path.split("/merge_requests/")[1].split("/")[0])
        return (self.commits if path.endswith("/commits") else self.discussions).get(iid, [])


def test_the_server_is_read_through_the_runners_config_and_nothing_is_written(tmp_path):
    home, data = tmp_path / "server", tmp_path / "server" / "arceus" / "data"
    data.mkdir(parents=True)
    raw = yaml.safe_load((ROOT / "config" / "config.example.yaml").read_text())
    raw.pop("slack", None)
    raw["health"].pop("devstack_check", None)
    raw["code_host"]["exclude_repos"] = ["devbox/k3d"]
    raw["architect"]["instructions"] = str(data / "architect.md")
    raw["paths"] = {"workspace": str(home / "workspace"), "db": str(data / "runner.db"),
                    "project_notes": str(data / "project-notes.md")}
    (data / "config.yaml").write_text(yaml.safe_dump(raw))
    (data / "project-notes.md").write_text("notes")
    (data / "architect.md").write_text("look harder at tests")
    for repo in ("app", "devbox/k3d"):
        (home / "workspace" / repo / ".git").mkdir(parents=True)
    (home / ".claude").mkdir()
    (home / ".claude" / "CLAUDE.md").write_text("mine\n<!-- arceus:agent-notes:begin -->\nrules\n"
                                               "<!-- arceus:agent-notes:end -->\n")
    with sqlite3.connect(data / "runner.db") as db:
        db.execute("CREATE TABLE tasks (task_id, state, summary, reason, review_rounds, ci_attempts, mr_urls,"
                   " updated_at, question_id)")
        db.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)",
                       [("GH-1", "done", "s", None, 0, 0, "[]", "2026-10-01", None),
                        ("GH-1400", "failed", "s", "not one of this task's repositories", 3, 1, "[]", "2026-11-23",
                         None)])
    before = sorted((p, p.stat().st_mtime_ns) for p in home.rglob("*"))
    done = subprocess.run([sys.executable, "-", json.dumps({"since": "2026-11-01", "full": True})],
                          input=coach.SERVER_READ, capture_output=True, text=True, check=True,
                          env={**os.environ, "HOME": str(home), "ARCEUS_RUNNER_CONFIG": str(data / "config.yaml")})
    got = json.loads(done.stdout)
    assert sorted((p, p.stat().st_mtime_ns) for p in home.rglob("*")) == before
    assert got["code_host"]["exclude_repos"] == ["devbox/k3d"]
    assert got["key"] == raw["tracker"]["project"]
    assert set(got["bots"]) == {raw["tracker"]["bot_user"], raw["code_host"]["bot_user"]}
    assert got["files"]["project_notes"] == "notes"
    assert got["files"]["architect"] == "look harder at tests"
    assert got["agent_notes"] == "rules\n"
    assert sorted(got["clones"]) == ["app", "devbox/k3d"]
    assert [t["task_id"] for t in got["tasks"]] == ["GH-1400"]
    assert coach.well_formed(got, {"since": "2026-11-01", "full": True})  # what the real read prints passes


def test_an_unreachable_server_is_reported_not_raised(monkeypatch):
    refused = subprocess.CompletedProcess([], 255, "", "ssh: connect to host vm port 22: Connection refused")
    monkeypatch.setattr(coach.subprocess, "run", lambda *a, **k: refused)
    assert "Connection refused" in coach.ssh("u@vm", "", {})["unreachable"]


def test_the_projects_finished_work_is_read_and_the_rest_skipped():
    mrs = [mr(1, title="[GH-12] waits"), mr(2, "closed"), mr(3, branch="coach/2026-11-30", title="GH-3"),
           mr(4), mr(5, branch="GH-5-x"), mr(6, "opened", title="GH-6"), mr(7, title="GH-7")]
    commits = {2: [{"title": "x", "message": "GH-9 tried"}], 4: [{"title": "chore: bump deps"}]}
    discussions = {1: [{"notes": [note(10), note(11, "agent"), note(12, system=True), note(13, None)]}],
                   2: [{"notes": [note(20, system=True)]}]}
    gitlab = FakeGitLab(mrs, commits, discussions)
    got = coach.collect_mrs(gitlab, SERVER, coach.scope(SERVER), {"acme/app!7"}, [], "2026-11-01")
    assert [m["ref"] for m in got] == ["acme/app!1", "acme/app!2", "acme/app!5"]
    assert [(n["id"], n["bot"]) for n in got[0]["threads"][0]] == [(10, False), (11, True), (13, False)]
    assert got[1]["threads"] == [] and "description" in got[1]  # closed: its reason may be the lesson
    assert "description" not in got[2]  # quiet and merged: only counted
    assert not any(p.endswith(("/1/commits", "/5/commits")) for p, _ in gitlab.read)  # named in title, branch


def test_merge_requests_and_the_audit_take_the_repositories_the_runners_agent_gets():
    # The server already left out its exclude_repos and took its subgroups in; coach filters nothing again.
    server = {**SERVER, "code_host": {**SERVER["code_host"], "exclude_repos": ["nested/web"]},
              "repos": [r for r in SERVER["repos"] if r["relative_path"] != "infra"]}
    gitlab = FakeGitLab([mr(1, title="GH-1"), mr(2, title="GH-2", repo="infra", pid=8)])
    repos = coach.scope(server)
    assert sorted(repos) == ["app", "nested/web"]
    assert repos["nested/web"] == {"id": 9, "path": "web", "path_with_namespace": "acme/nested/web",
                                   "default_branch": "main",  # GitLab's own SSH address, its host and port kept
                                   "ssh_url_to_repo": "ssh://git@ssh.gitlab.example:2222/acme/nested/web.git"}
    got = coach.collect_mrs(gitlab, server, repos, set(), [], "2026-11-30T10:00:00+00:00")
    assert [m["ref"] for m in got] == ["acme/app!1"]  # never a discussion of a repository the agent does not get
    assert ("projects/8/merge_requests", {"updated_after": "2026-11-30T10:00:00+00:00"}) not in gitlab.read


def test_a_server_that_could_not_list_its_repositories_stops_the_run():
    with pytest.raises(SystemExit, match="could not list its repositories: TransientError: 429"):
        coach.scope({**SERVER, "repos_error": "TransientError: 429"})


def test_the_cursor_reaches_gitlab_encoded(monkeypatch):
    sent = []
    monkeypatch.setattr(coach.GitLab, "call", lambda self, method, path, body=None: (sent.append(path), ([], None))[1])
    coach.GitLab("https://gitlab.example").paged("projects/7/merge_requests", updated_after="2026-11-30T10:00:00+00:00")
    assert "updated_after=2026-11-30T10%3A00%3A00%2B00%3A00" in sent[0]


def test_named_merge_requests_resolve_by_short_relative_or_full_name():
    gitlab = FakeGitLab([mr(4), mr(22, repo="nested/web", pid=9)], {4: [{"title": "chore"}]})
    repos = coach.scope(SERVER)
    for named in (["app!4", "nested/web!22"], ["acme/app!4", "web!22"]):
        got = coach.collect_mrs(gitlab, SERVER, repos, {"acme/app!4"}, named, "2026-11-01")
        assert [m["ref"] for m in got] == ["acme/app!4", "acme/nested/web!22"]
    with pytest.raises(SystemExit, match="not a repository of the project"):
        coach.collect_mrs(gitlab, SERVER, repos, set(), ["other!1"], "2026-11-01")


def test_a_short_name_two_repositories_share_needs_the_full_path():
    repos = {"app": REPOS[0], "nested/app": {**REPOS[2], "path": "app", "path_with_namespace": "acme/nested/app"}}
    assert coach.find_repo(repos, "app")["path_with_namespace"] == "acme/app"  # its path in the project, exactly
    assert coach.find_repo(repos, "acme/nested/app")["id"] == 9
    with pytest.raises(SystemExit, match="give the full path"):
        coach.find_repo({"x/app": REPOS[0], "y/app": repos["nested/app"]}, "app")


def test_a_first_full_run_reads_what_a_named_run_reviewed_before_it(tmp_path, monkeypatch):
    coach.save_json(coach.HOME / "registry.json", {"projects": {"acme": {"ssh": "u@vm"}},
                                                    "reviewed": {"acme": {"acme/app!1": coach.HISTORY}}})
    gitlab = FakeGitLab([mr(1, title="GH-1")])
    monkeypatch.setattr(coach, "GitLab", lambda url: gitlab)
    coach.main(["collect", "acme", "--out", str(tmp_path / "runs"), "--no-audit"])
    coach.main(["collect", "acme", "--out", str(tmp_path / "runs"), "--no-audit"])  # the same second
    runs = sorted((tmp_path / "runs").iterdir())
    assert len(runs) == 2  # each run keeps its own folder
    assert [m["ref"] for m in coach.load_json(runs[0] / "input.json")["mrs"]] == ["acme/app!1"]


BASIC = {"tracker_url": "", "code_host": SERVER["code_host"], "bots": ["agent"], "key": "GH",
         "files": {"project_notes": None}}


@pytest.mark.parametrize("answer, read", [
    ([], {}), (None, {}), ({"files": {}}, {}), ({"code_host": {}}, {}),
    ({**BASIC, "files": {}}, {}),  # no project notes at all
    ({**BASIC, "tasks": None}, {"since": "2026-11-01"}),
    ({**BASIC, "tasks": [{"state": "failed"}]}, {"since": "2026-11-01"}),
    ({**BASIC, "tasks": [{"task_id": "GH-1", "state": "failed"}]}, {"since": "2026-11-01"}),  # columns missing
    ({**BASIC, "bots": [None]}, {}),
    ({**BASIC, "code_host": {**BASIC["code_host"], "include_subgroups": "false"}}, {}),
    ({**BASIC, "code_host": {**BASIC["code_host"], "exclude_repos": [3]}}, {}),
    ({**BASIC, "agent_notes": None, "clones": []}, {"full": True}),  # the roles' instructions missing
    ({**BASIC, "tracker_url": None}, {}),
    (BASIC, {"repos": True}),  # neither the repositories nor why they are missing
    ({**BASIC, "repos": [{"id": 7, "path": "app", "relative_path": "app", "path_with_namespace": "acme/app"}]},
     {"repos": True}),  # no SSH address
])
def test_a_server_that_answers_less_than_it_was_asked_is_unreachable(monkeypatch, answer, read):
    printed = json.dumps(answer)
    monkeypatch.setattr(coach.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, printed, ""))
    assert "unreachable" in coach.ssh("u@vm", "", read)


def test_a_whole_answer_is_read():
    full = {**BASIC, "files": {"project_notes": "n", "architect": None, "qa": None, "secops": None},
            "agent_notes": None, "clones": [],
            "tasks": [{"task_id": "GH-1", "state": "done", "summary": "s", "reason": None, "question": None,
                       "review_rounds": 0, "ci_attempts": 0, "mr_urls": "[]", "updated_at": "2026-11-02"}],
            "repos": SERVER["repos"]}
    assert coach.well_formed(full, {"since": "2026-11-01", "full": True, "repos": True})
    assert coach.well_formed({**full, "repos": None, "repos_error": "ConfigError: no token"}, {"repos": True})


def collected(**over):
    data = {"project": "acme", "language": "en", "since": "2026-11-01T00:00:00Z", "first_run": False,
            "collected_at": "2026-11-30T10:00:00+00:00", "continues": True, "earlier_lessons": [], "repos": {},
            "others": {}, "server": SERVER,
            "gitlab": "https://gitlab.example",
            "mrs": [{"ref": "acme/app!1", "project_id": 7, "iid": 1, "url": "u1", "title": "t", "state": "merged",
                     "finished": "2026-11-11",
                     "threads": [[{"id": 10, "author": "lead", "at": "2026-11-20T10:00:00Z", "body": "b"}]]},
                    {"ref": "acme/app!2", "project_id": 7, "iid": 2, "url": "u2", "title": "t", "state": "closed",
                     "finished": "2026-11-12", "threads": []},
                    {"ref": "acme/app!3", "project_id": 7, "iid": 3, "url": "u3", "title": "t", "state": "merged",
                     "finished": "2026-11-13", "threads": []}]}
    return {**data, **over}


def lesson(**over):
    return {"id": "waits", "kind": "review", "level": "project", "title": "Waits", "what": "w",
            "evidence": [{"mr": "acme/app!1", "note": 10}, {"mr": "acme/app!2"}], "target": "frontend/CLAUDE.md",
            "change": "+ use a timeout", **over}


def test_a_lesson_from_two_collected_merge_requests_passes():
    assert coach.check(collected(), [lesson()]) == []


@pytest.mark.parametrize("evidence", [
    [{"mr": "acme/app!1", "note": 99}, {"mr": "acme/app!2"}],  # a note that was not collected
    [{"mr": "acme/app!1"}, {"mr": "acme/app!4"}],  # a merge request that was not collected
    [{"mr": "acme/app!1"}],  # one merge request only
    [{"task": "GH-9"}],  # a task the server does not know
    [{"mr": "acme/app!1"}, {"file": "server:qa"}],  # a server file that was not there
    [{"file": "server:agent_notes"}],  # an agent-notes block the server does not have
    [{"task": "GH-1401"}],  # a task that went well proves nothing on its own
    None,  # no evidence at all
])
def test_evidence_that_was_not_collected_or_too_thin_is_refused(evidence):
    assert coach.check(collected(), [lesson(evidence=evidence)])


def test_a_task_that_failed_is_enough_and_a_file_must_exist_in_the_copied_repository(tmp_path):
    repo = tmp_path / "app"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "CLAUDE.md").write_text("rules")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
                   check=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (repo / "AGENTS.md").write_text("added after the run read it")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "y"],
                   check=True)
    data = collected(repos={"app": {"path": str(repo), "head": head}})  # the cache moved on after this run
    assert coach.check(data, [lesson(evidence=[{"mr": "acme/app!1"}, {"task": "GH-1400"}])]) == []
    assert coach.check(data, [lesson(kind="audit", evidence=[{"file": "app:CLAUDE.md"}])]) == []
    assert coach.check(data, [lesson(kind="audit", evidence=[{"file": "app:AGENTS.md"}])])


def test_level_kind_and_count_are_bounded():
    assert coach.check(collected(), [lesson(level="stack")])
    assert coach.check(collected(), [lesson(kind="other")])
    assert coach.check(collected(), [lesson(id=str(i)) for i in range(11)])


def run_folder(tmp_path, data, lessons, rendered=True):
    coach.save_json(coach.HOME / "registry.json", {"projects": {"acme": {"ssh": "u@vm", "language": "en"}}})
    coach.save_json(tmp_path / "run" / "input.json", data)
    coach.save_json(tmp_path / "run" / "lessons.json", lessons)
    if rendered:
        coach.save_json(tmp_path / "run" / "checked.json", lessons)
        coach.save_json(tmp_path / "run" / "checked-themes.json", [])
    return tmp_path / "run"


def test_render_writes_the_report_and_the_questions(tmp_path):
    folder = run_folder(tmp_path, collected(), [lesson(change="  ctx\n+ <b>add</b>")], rendered=False)
    coach.main(["render", str(folder)])
    page = (folder / "report.html").read_text()
    assert "&lt;b&gt;add&lt;/b&gt;" in page and 'class="strip"' in page
    assert json.loads((folder / "decisions.json").read_text())["items"][0]["id"] == "l1"


def test_a_run_without_lessons_asks_nothing_and_still_records_where_it_stopped(tmp_path):
    folder = run_folder(tmp_path, collected(), [], rendered=False)
    coach.main(["render", str(folder)])
    assert not (folder / "decisions.json").exists()
    coach.main(["record", str(folder)])
    assert coach.load_registry()["cursor"]["acme"] == "2026-11-30T10:00:00+00:00"


def test_record_takes_the_lessons_as_rendered_not_a_later_cache_or_edit(tmp_path):
    folder = run_folder(tmp_path, collected(repos={"app": {"path": str(tmp_path / "gone"), "head": "0" * 40}}), [
        lesson(kind="audit", evidence=[{"file": "app:CLAUDE.md"}])])
    coach.main(["record", str(folder), "--take", "1"])  # the cache moved on; the report was checked when rendered
    coach.save_json(folder / "lessons.json", [lesson(title="changed")])
    with pytest.raises(SystemExit, match="render it again"):
        coach.main(["record", str(folder), "--take", "1"])


def test_record_keeps_decisions_reasons_reviewed_merge_requests_and_where_to_start(tmp_path):
    folder = run_folder(tmp_path, collected(first_run=True), [lesson(), lesson(id="other")])
    coach.main(["record", str(folder), "--take", "1", "--reject", "2=one-off, not a pattern"])
    registry = coach.load_registry()
    assert {l["id"]: (l["decision"], l["reason"]) for l in registry["lessons"]["acme"]} == {
        "waits": ("taken", ""), "other": ("rejected", "one-off, not a pattern")}
    assert set(registry["reviewed"]["acme"].values()) == {coach.HISTORY} and len(registry["reviewed"]["acme"]) == 3
    assert registry["cursor"]["acme"] == "2026-11-30T10:00:00+00:00"


def test_a_run_that_did_not_read_everything_since_the_last_does_not_move_where_the_next_starts(tmp_path):
    folder = run_folder(tmp_path, collected(continues=False), [lesson()])
    coach.main(["record", str(folder), "--later", "1"])
    assert "acme" not in coach.load_registry()["cursor"]


def test_an_older_run_recorded_late_keeps_the_newer_start_and_history_stays_history(tmp_path):
    folder = run_folder(tmp_path, collected(collected_at="2026-11-01T00:00:00+00:00"), [lesson()])
    registry = coach.load_registry()
    registry["cursor"] = {"acme": "2026-11-30T10:00:00+00:00"}
    registry["reviewed"] = {"acme": {"acme/app!1": coach.HISTORY}}
    coach.save_json(coach.HOME / "registry.json", registry)
    registry["lessons"] = {"acme": [{"id": "waits", "decision": "rejected", "reason": "no", "at": "2026-11-30",
                                     "run": "2026-11-30T10:00:00+00:00"}]}
    coach.save_json(coach.HOME / "registry.json", registry)
    coach.main(["record", str(folder), "--take", "1"])
    registry = coach.load_registry()
    assert registry["cursor"]["acme"] == "2026-11-30T10:00:00+00:00"
    assert registry["lessons"]["acme"][0]["decision"] == "rejected"  # the later run's decision stands
    assert coach.load_json(folder / "recorded.json") == {"applied": [], "superseded": ["1"]}  # nothing to make
    assert registry["reviewed"]["acme"]["acme/app!1"] == coach.HISTORY  # a named rerun never makes it markable


@pytest.mark.parametrize("numbers", [["--take", "0"], ["--take", "99"], ["--reject", "x=why"]])
def test_a_lesson_number_that_does_not_exist_changes_nothing(tmp_path, numbers):
    folder = run_folder(tmp_path, collected(), [lesson()])
    before = (coach.HOME / "registry.json").read_text()
    with pytest.raises(SystemExit, match="no lesson"):
        coach.main(["record", str(folder), *numbers])
    assert (coach.HOME / "registry.json").read_text() == before


def test_a_rejected_lesson_comes_back_only_with_a_merge_request_finished_after_the_decision():
    data = collected()
    data["mrs"][1]["finished"] = "2026-11-12T15:00:00Z"
    rejected = {"id": "waits", "decision": "rejected", "at": "2026-11-12", "reason": "one-off"}
    assert coach.check({**data, "earlier_lessons": [{**rejected, "decided": "2026-11-12T14:00:00+00:00"}]},
                       [lesson()]) == []  # the same day, an hour later
    assert coach.check({**data, "earlier_lessons": [{**rejected, "decided": "2026-11-12T16:00:00+00:00"}]},
                       [lesson()])  # the same day, an hour earlier


def test_two_lessons_with_one_id_are_refused_and_one_lesson_gets_one_decision(tmp_path):
    assert coach.check(collected(), [lesson(), lesson(title="again")])
    folder = run_folder(tmp_path, collected(), [lesson(), lesson(id="other")])
    before = (coach.HOME / "registry.json").read_text()
    with pytest.raises(SystemExit, match="two decisions"):
        coach.main(["record", str(folder), "--take", "1", "--reject", "1=no"])
    shared = run_folder(tmp_path, collected(), [lesson(), lesson(title="again")])  # rendered before ids were checked
    with pytest.raises(SystemExit, match="share an id"):
        coach.main(["record", str(shared), "--take", "1", "--reject", "2=no"])
    assert (coach.HOME / "registry.json").read_text() == before and not (shared / "recorded.json").exists()


def test_the_token_goes_only_over_tls_and_never_follows_a_redirect(monkeypatch):
    monkeypatch.setattr(coach, "token", lambda: pytest.fail("the token was read for a plain http address"))
    with pytest.raises(SystemExit, match="not https"):
        coach.GitLab("http://gitlab.example").get("projects/1")
    request = coach.urllib.request.Request("https://gitlab.example/api/v4/projects/1", headers={"PRIVATE-TOKEN": "t"})
    assert coach.NoRedirect().redirect_request(request, None, 302, "Found", {}, "https://elsewhere/") is None
    assert any(isinstance(h, coach.NoRedirect) for h in coach.OPENER.handlers)


def test_errors_end_in_one_line_not_a_traceback(monkeypatch, tmp_path):
    coach.save_json(coach.HOME / "registry.json", {"projects": {"acme": {"ssh": "u@vm"}}})
    monkeypatch.setattr(coach, "read_server", lambda *a: {"unreachable": "Connection refused"})
    with pytest.raises(SystemExit, match="coach: u@vm cannot be read"):
        coach.main(["collect", "acme", "--out", str(tmp_path / "run")])
    with pytest.raises(SystemExit, match="is not a merge request"):
        coach.split_mr("app190")


def test_marks_go_only_on_finished_merge_requests_reviewed_after_the_first_run(tmp_path, monkeypatch):
    folder = run_folder(tmp_path, collected(), [lesson()])
    registry = coach.load_registry()
    registry["reviewed"] = {"acme": {"acme/app!1": "2026-11-30", "acme/app!2": coach.HISTORY,
                                     "acme/app!3": "2026-11-30", "acme/app!8": "2026-11-29"}}
    coach.save_json(coach.HOME / "registry.json", registry)
    gitlab = FakeGitLab([mr(1), mr(2, "closed"), mr(3, "opened"), mr(8)])
    monkeypatch.setattr(coach, "GitLab", lambda url: gitlab)
    text = tmp_path / "mark.txt"
    text.write_text("Coach: reviewed 01.12.")
    coach.main(["mark", str(folder), "--mrs", "app!1,app!2,app!3,app!8", "--text-file", str(text)])
    assert gitlab.posted == ["projects/7/merge_requests/1/notes"]  # !2 history, !3 reopened, !8 another run
    coach.main(["mark", str(folder), "--mrs", "app!1", "--text-file", str(text)])  # a retry after a lost answer
    assert len(gitlab.posted) == 1
    text.write_text("Coach: reviewed, @Agent see")
    with pytest.raises(SystemExit):
        coach.main(["mark", str(folder), "--mrs", "app!1", "--text-file", str(text)])


def test_marks_stop_when_the_project_moved_to_another_gitlab(tmp_path, monkeypatch):
    folder = run_folder(tmp_path, collected(gitlab="https://old.example"), [lesson()])
    monkeypatch.setattr(coach, "GitLab", lambda url: FakeGitLab([mr(1)]))
    (tmp_path / "mark.txt").write_text("Coach: reviewed.")
    with pytest.raises(SystemExit, match="nothing marked"):
        coach.main(["mark", str(folder), "--mrs", "app!1", "--text-file", str(tmp_path / "mark.txt")])


def test_a_merge_request_opens_in_the_repository_the_short_name_resolves_to(tmp_path, monkeypatch):
    gitlab = FakeGitLab()
    monkeypatch.setattr(coach, "GitLab", lambda url: gitlab)
    coach.save_json(coach.HOME / "registry.json", {"projects": {"acme": {"ssh": "u@vm"}}})
    (tmp_path / "d.md").write_text("why")
    command = ["mr", "acme", "web", "--branch", "coach/1", "--title", "t", "--description-file", str(tmp_path / "d.md")]
    coach.main(command)
    coach.main(command)  # a retry of the same run finds its merge request
    assert gitlab.posted == ["projects/9/merge_requests"]


SITE = '''
from arceus_runner import config, integrations
REPOS = __REPOS__
def secrets(cfg):
    if __FAIL__:
        raise config.ConfigError(["code_host.token_env: GITLAB_TOKEN is not set"])
    return None
class Client:
    def get_json(self, path):
        repo_id = int(path.rsplit("/", 1)[1])
        rel = dict(REPOS)[repo_id]
        return {"path_with_namespace": f"acme/{rel}", "ssh_url_to_repo": f"ssh://git@ssh.example:2222/acme/{rel}.git"}
class Host:
    client = Client()
    def repos(self):
        return [integrations.Repo(id=i, path=rel.rsplit("/", 1)[-1], relative_path=rel, default_branch="main",
                                  archived=False, http_url=f"https://gitlab.example/acme/{rel}.git") for i, rel in REPOS]
config.load_secrets = secrets
integrations.build_code_host = lambda cfg, secrets: Host()
'''


def server_home(tmp_path, with_question=True):
    home, data = tmp_path / "server", tmp_path / "server" / "arceus" / "data"
    data.mkdir(parents=True)
    raw = yaml.safe_load((ROOT / "config" / "config.example.yaml").read_text())
    raw.pop("slack", None)
    raw["health"].pop("devstack_check", None)
    raw["code_host"]["include_subgroups"] = True
    raw["code_host"]["exclude_repos"] = ["devbox/k3d", "openedx/edx-platform"]
    raw["architect"]["instructions"] = str(data / "architect.md")
    raw["paths"] = {"workspace": str(home / "workspace"), "db": str(data / "runner.db"),
                    "project_notes": str(data / "project-notes.md")}
    (data / "config.yaml").write_text(yaml.safe_dump(raw))
    (data / "project-notes.md").write_text("notes")
    (data / "architect.md").write_text("look")
    for repo in (".", "app", "openedx/frontend-app-authoring"):  # the workspace itself is the runner's repository
        (home / "workspace" / repo / ".git").mkdir(parents=True, exist_ok=True)
    question = ", question" if with_question else ""
    with sqlite3.connect(data / "runner.db") as db:
        db.execute(f"CREATE TABLE tasks (task_id, state, summary, reason, review_rounds, ci_attempts, mr_urls,"
                   f" updated_at, question_id{question})")
        rows = [("GH-2", "needs_input", "s", None, 1, 0, "[]", "2026-11-20", "q1",
                 json.dumps({"id": "q1", "text": "Which branch? " + "x" * 5000, "options": ["main"]})),
                # Answered, then failed: the runner cleared question_id and kept the old words.
                ("GH-3", "failed", "s", "review asked a person", 2, 0, "[]", "2026-11-21", None,
                 json.dumps({"id": "q0", "text": "An answered question"})),
                # Waiting on a newer question than the words kept.
                ("GH-5", "needs_input", "s", None, 0, 0, "[]", "2026-11-22", "q2",
                 json.dumps({"id": "q1", "text": "An earlier question"})),
                ("GH-4", "needs_input", "s", None, 0, 0, "[]", "2026-11-22", "q3", "not json")]
        if not with_question:
            rows = [row[:-1] for row in rows]
        db.executemany(f"INSERT INTO tasks VALUES ({', '.join('?' * len(rows[0]))})", rows)
    return home, data


def read_for_real(tmp_path, home, data, repos=(), fail=False):
    site = tmp_path / "site"
    site.mkdir(exist_ok=True)
    (site / "sitecustomize.py").write_text(SITE.replace("__REPOS__", repr(list(repos))).replace("__FAIL__", str(fail)))
    args = {"since": "2026-11-01", "full": True, "repos": True, "question_limit": coach.QUESTION_LIMIT}
    done = subprocess.run([sys.executable, "-", json.dumps(args)], input=coach.SERVER_READ, capture_output=True,
                          text=True, check=True, env={**os.environ, "HOME": str(home), "PYTHONPATH": str(site),
                                                      "ARCEUS_RUNNER_CONFIG": str(data / "config.yaml")})
    got = json.loads(done.stdout)
    assert coach.well_formed(got, args)
    return got


def test_the_server_lists_the_repositories_its_agent_gets_and_the_workspace_root_is_no_clone(tmp_path):
    home, data = server_home(tmp_path)
    listed = [(1, "app"), (2, "openedx/frontend-app-authoring"), (3, "openedx/edx-platform"), (4, "devbox/k3d")]
    got = read_for_real(tmp_path, home, data, listed)
    assert [r["relative_path"] for r in got["repos"]] == ["app", "openedx/frontend-app-authoring"]
    assert sorted(got["clones"]) == ["app", "openedx/frontend-app-authoring"]
    assert sorted(coach.scope(got)) == ["app", "openedx/frontend-app-authoring"]
    assert coach.scope(got)["app"]["ssh_url_to_repo"] == "ssh://git@ssh.example:2222/acme/app.git"


def test_a_failed_repository_listing_is_its_own_answer_not_an_empty_scope(tmp_path):
    home, data = server_home(tmp_path)
    got = read_for_real(tmp_path, home, data, fail=True)
    assert "repos" not in got and "GITLAB_TOKEN" in got["repos_error"]
    with pytest.raises(SystemExit, match="could not list its repositories"):
        coach.scope(got)


def test_a_tasks_question_is_read_as_its_words_cut_to_the_limit_and_an_old_database_has_none(tmp_path):
    home, data = server_home(tmp_path)
    tasks = {t["task_id"]: t for t in read_for_real(tmp_path, home, data)["tasks"]}
    assert tasks["GH-2"]["question"].startswith("Which branch? ")
    assert len(tasks["GH-2"]["question"]) == coach.QUESTION_LIMIT
    assert tasks["GH-3"]["question"] is None and tasks["GH-3"]["reason"] == "review asked a person"
    assert tasks["GH-5"]["question"] is None and tasks["GH-4"]["question"] is None
    assert "question_id" not in tasks["GH-2"]
    older = tmp_path / "older"
    home, data = server_home(older, with_question=False)
    assert all(t["question"] is None for t in read_for_real(older, home, data)["tasks"])


@pytest.mark.parametrize("address, argv", [
    ("raccoon@vm.example:22834", ["-p", "22834", "raccoon@vm.example"]),
    ("vm.example:2222", ["-p", "2222", "vm.example"]),
    ("ssh://raccoon@vm.example:22834", ["ssh://raccoon@vm.example:22834"]),
    ("omnis-arceus", ["omnis-arceus"]),
])
def test_an_ssh_address_may_carry_its_port(monkeypatch, address, argv):
    seen = []
    monkeypatch.setattr(coach.subprocess, "run", lambda command, **k: (
        seen.append(command), subprocess.CompletedProcess(command, 255, "", "refused"))[1])
    coach.ssh(address, "", {})
    assert seen[0][5:-1] == argv  # after ssh and its two options, before the command


def project_registry(others=None):
    projects = {"acme": {"ssh": "u@vm:22834", "language": "en"}, **(others or {})}
    coach.save_json(coach.HOME / "registry.json", {"projects": projects})


def only_folder(runs):
    folders = list(runs.iterdir())
    assert len(folders) == 1
    return folders[0]


def test_the_audit_needs_no_gitlab_token(tmp_path, monkeypatch):
    project_registry()
    monkeypatch.setattr(coach, "token", lambda: pytest.fail("the audit read the GitLab token"))
    monkeypatch.setattr(coach, "GitLab", lambda url: pytest.fail("the audit called GitLab"))
    monkeypatch.setattr(coach, "sync_repos", lambda repos, name: {rel: {"path": "", "head": ""} for rel in repos})
    coach.main(["collect", "acme", "--no-mrs", "--out", str(tmp_path / "runs")])
    data = coach.load_json(only_folder(tmp_path / "runs") / "input.json")
    assert sorted(data["repos"]) == ["app", "infra", "nested/web"] and data["mrs"] == []
    assert data["others_known"] == [] and data["others"] == {}


def file_mrs():
    return [{"ref": "acme/app!1", "project_id": 7, "iid": 1, "url": "u1", "title": "t", "state": "merged",
             "finished": "2026-11-11", "threads": [[{"id": 10, "author": "lead", "at": "2026-11-20", "body": "b"}]]},
            {"ref": "acme/nested/web!2", "project_id": 9, "iid": 2, "url": "u2", "title": "t", "state": "closed",
             "finished": "2026-11-12", "threads": [[{"id": 20, "author": "agent", "at": "2026-11-21", "body": "b"}]]}]


def test_merge_requests_from_a_file_need_no_token_and_say_where_they_came_from(tmp_path, monkeypatch):
    project_registry()
    monkeypatch.setattr(coach, "token", lambda: pytest.fail("the file run read the GitLab token"))
    source = tmp_path / "mrs.json"
    coach.save_json(source, file_mrs())
    coach.main(["collect", "acme", "--no-audit", "--mrs-file", str(source), "--out", str(tmp_path / "runs")])
    folder = only_folder(tmp_path / "runs")
    data = coach.load_json(folder / "input.json")
    assert [m["ref"] for m in data["mrs"]] == ["acme/app!1", "acme/nested/web!2"]
    assert data["mrs"][1]["threads"][0][0]["bot"] is True  # the server's bot, as read_mr marks it
    assert data["mrs_source"] == str(source.resolve()) and data["continues"] is False
    coach.save_json(folder / "lessons.json", [lesson(evidence=[{"mr": "acme/app!1", "note": 10},
                                                               {"mr": "acme/nested/web!2"}])])
    coach.main(["render", str(folder)])
    assert f"MR из файла {source.resolve()}" in (folder / "report.html").read_text()


@pytest.mark.parametrize("content, reason", [
    (None, "cannot be read"),
    ("{not json", "cannot be read"),
    ({"mrs": []}, "a list of merge requests"),
    ([{**file_mrs()[0], "ref": "other/app!1"}], "not in a repository of the project"),
    ([{**file_mrs()[0], "state": "opened"}], "only finished merge requests"),
    ([{**file_mrs()[0], "threads": [[{"id": "10"}]]}], "a note needs id, author, at and body"),
    ([{**file_mrs()[0], "ref": "acme/app!oops"}], "merge request 1: ref: 'acme/app!oops' is not"),
    ([file_mrs()[0], {**file_mrs()[1], "iid": 3}], "merge request 2: iid: 3 is not the number in ref"),
    ([{**file_mrs()[0], "finished": "invalid-date"}], "merge request 1: finished: 'invalid-date' is not an ISO"),
])
def test_a_merge_request_file_that_cannot_be_used_ends_the_run_naming_it(tmp_path, monkeypatch, content, reason):
    project_registry()
    monkeypatch.setattr(coach, "GitLab", lambda url: pytest.fail("a bad file fell back to GitLab"))
    source = tmp_path / "mrs.json"
    if isinstance(content, str):
        source.write_text(content)
    elif content is not None:
        coach.save_json(source, content)
    with pytest.raises(SystemExit, match=f"--mrs-file {source}.*{reason}"):
        coach.main(["collect", "acme", "--no-audit", "--mrs-file", str(source), "--out", str(tmp_path / "runs")])
    assert not (tmp_path / "runs").exists()


def test_the_report_says_honestly_how_many_other_projects_were_checked(tmp_path):
    arceus = lesson(level="arceus")
    alone = collected(others_known=[], others={})
    assert coach.check(alone, [arceus]) == []
    assert "Других проектов: 0" in coach.report(alone, [arceus])
    skipped = collected(others_known=["beta"], others={})
    assert any("were not read" in e for e in coach.check(skipped, [arceus]))
    assert "Другие проекты (1) не читались" in coach.report(skipped, [])
    down = collected(others_known=["beta", "gamma"], others={"beta": {"unreachable": "refused"}, "gamma": SERVER})
    assert any("say so in notes" in e for e in coach.check(down, [arceus]))
    assert coach.check(down, [{**arceus, "notes": ["beta unreachable"]}]) == []
    assert "Других проектов: 2, прочитано 1, недоступно: beta" in coach.report(down, [])


def test_the_report_shows_what_a_stopped_task_said_or_that_it_said_nothing():
    tasks = [{"task_id": "GH-2", "state": "needs_input", "reason": None, "question": "Which branch?"},
             {"task_id": "GH-3", "state": "failed", "reason": "review asked a person", "question": "Wait for <Dev>?"},
             {"task_id": "GH-4", "state": "failed", "reason": None, "question": None},
             {"task_id": "GH-5", "state": "done", "reason": "merged", "question": None}]
    page = coach.report(collected(server={**SERVER, "tasks": tasks}), [])
    assert "Which branch?" in page and "review asked a person" in page and "Wait for &lt;Dev&gt;?" in page
    assert '<a href="https://tracker.example/issue/GH-4"><b>GH-4</b></a>' in page and "Текста нет" in page
    assert "GH-5" not in page


def theme(tid, ref, fixed=False, run="2026-11-01T00:00:00+00:00"):
    return {"id": tid, "mr": ref, "fixed": fixed, "run": run}


def test_a_theme_seen_once_in_each_of_two_runs_makes_a_lesson():
    one = lesson(evidence=[{"mr": "acme/app!1", "note": 10}])
    assert coach.check(collected(), [one])  # one merge request in this run only
    earlier = collected(earlier_themes=[theme("waits", "acme/old!5")])
    assert coach.check(earlier, [one]) == []
    assert "acme/old!5 (2026-11-01)" in coach.report(earlier, [one])
    similar = collected(earlier_themes=[theme("waits-for-ci", "acme/old!5")])  # a like title, another theme
    assert coach.check(similar, [one])
    same_mr = collected(earlier_themes=[theme("waits", "acme/app!1")])  # this run's own merge request again
    assert coach.check(same_mr, [one])


def test_a_fixed_theme_that_came_back_and_grep_finds_needs_a_lint_or_test():
    back = collected(earlier_themes=[theme("waits", "acme/old!5", fixed=True)])
    returning = lesson(evidence=[{"mr": "acme/app!1", "note": 10}], grep="sleep(")
    assert any("enforce it with lint or test" in e for e in coach.check(back, [returning]))
    assert coach.check(back, [{**returning, "enforce": "lint"}]) == []
    assert coach.check(back, [{**returning, "grep": None}]) == []  # grep cannot find it: a sentence may do


@pytest.mark.parametrize("themes", [
    [{"id": "waits", "mr": "acme/app!9", "fixed": False}],  # not collected
    [{"id": "waits", "mr": "acme/app!1", "note": 99, "fixed": False}],
    [{"id": "", "mr": "acme/app!1", "fixed": False}],
    [{"id": "waits", "mr": "acme/app!1", "fixed": "yes"}],
])
def test_a_theme_must_rest_on_what_was_collected(themes):
    assert coach.check(collected(), [], themes)


def themed_run(tmp_path, name, collected_at, themes, lessons=()):
    folder = run_folder(tmp_path / name, collected(collected_at=collected_at), list(lessons))
    coach.save_json(folder / "themes.json", themes)
    coach.save_json(folder / "checked-themes.json", themes)
    return folder


def test_themes_are_remembered_and_a_late_older_run_keeps_the_newer_word(tmp_path):
    newer = themed_run(tmp_path, "newer", "2026-11-30T10:00:00+00:00",
                       [{"id": "waits", "mr": "acme/app!1", "fixed": True}])
    older = themed_run(tmp_path, "older", "2026-11-20T10:00:00+00:00",
                       [{"id": "waits", "mr": "acme/app!1", "fixed": False},
                        {"id": "keys", "mr": "acme/app!2", "fixed": False}])
    coach.main(["record", str(newer)])
    registry = coach.load_registry()
    coach.save_json(coach.HOME / "registry.json", {**registry, "projects": {"acme": {"ssh": "u@vm"}}})
    coach.main(["record", str(older)])
    kept = {(t["id"], t["mr"]): t for t in coach.load_registry()["themes"]["acme"]}
    assert kept[("waits", "acme/app!1")]["fixed"] is True
    assert kept[("keys", "acme/app!2")]["run"] == "2026-11-20T10:00:00+00:00"


def test_themes_changed_after_the_report_are_not_recorded(tmp_path):
    folder = themed_run(tmp_path, "run", "2026-11-30T10:00:00+00:00", [])
    coach.save_json(folder / "themes.json", [{"id": "waits", "mr": "acme/app!1", "fixed": False}])
    with pytest.raises(SystemExit, match="render it again"):
        coach.main(["record", str(folder)])


def test_a_broken_registry_stops_coach_and_is_never_written_over(tmp_path):
    coach.HOME.mkdir(parents=True)
    (coach.HOME / "registry.json").write_text("{broken")
    with pytest.raises(SystemExit, match="not valid JSON"):
        coach.load_registry()
    assert (coach.HOME / "registry.json").read_text() == "{broken"


def test_two_runs_recorded_at_once_both_keep_their_themes(tmp_path, monkeypatch):
    first = themed_run(tmp_path, "a", "2026-11-30T10:00:00+00:00", [{"id": "waits", "mr": "acme/app!1", "fixed": False}])
    second = themed_run(tmp_path, "b", "2026-11-30T11:00:00+00:00", [{"id": "keys", "mr": "acme/app!2", "fixed": False}])
    load = coach.load_registry

    def slow_load():
        registry = load()
        time.sleep(0.2)  # long enough for the other record to read the same file without the lock
        return registry

    monkeypatch.setattr(coach, "load_registry", slow_load)
    threads = [threading.Thread(target=coach.main, args=(["record", str(folder)],)) for folder in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert {t["id"] for t in load()["themes"]["acme"]} == {"waits", "keys"}


def test_the_server_finds_clones_as_the_runner_does(tmp_path):
    home, data = server_home(tmp_path)
    workspace = home / "workspace"
    (workspace / "group" / "sub" / "deep" / ".git").mkdir(parents=True)  # subgroups, up to four folders
    (workspace / "worktree").mkdir()
    (workspace / "worktree" / ".git").write_text("gitdir: elsewhere")  # a worktree's .git is a file
    (workspace / ".cache" / "hidden" / ".git").mkdir(parents=True)  # a dot-folder is never a clone
    (workspace / "linked").symlink_to(workspace / "app")  # nor is a symlink
    got = read_for_real(tmp_path, home, data)
    assert got["clones"] == ["app", "group/sub/deep", "openedx/frontend-app-authoring", "worktree"]


@pytest.mark.parametrize("found, message", [
    (FileNotFoundError(), "set GITLAB_TOKEN; merge requests"),  # Linux: no security, no Keychain
    (subprocess.CompletedProcess([], 44, "", "not found"), "set GITLAB_TOKEN or the Keychain item"),
    (subprocess.CompletedProcess([], 0, "  \n", ""), "set GITLAB_TOKEN or the Keychain item"),  # blank is none
])
def test_a_missing_token_is_said_plainly(monkeypatch, found, message):
    monkeypatch.undo()  # the autouse fixture replaced token()
    monkeypatch.setenv("GITLAB_TOKEN", "   ")
    coach.token.cache_clear()

    def run(*args, **kwargs):
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(coach.subprocess, "run", run)
    with pytest.raises(SystemExit, match=message):
        coach.token()
    coach.token.cache_clear()


def test_a_project_without_an_address_is_named_and_another_one_is_unreachable(tmp_path, monkeypatch):
    coach.save_json(coach.HOME / "registry.json", {"projects": {"acme": {"language": "en"}}})
    with pytest.raises(SystemExit, match="no ssh address for the project 'acme'"):
        coach.main(["collect", "acme", "--no-mrs", "--out", str(tmp_path / "runs")])
    assert "no ssh address" in coach.other_server("beta", {})["unreachable"]


def test_enforce_takes_only_the_known_ways():
    assert coach.check(collected(), [lesson(enforce="lint")]) == []
    assert any("enforce is one of" in e for e in coach.check(collected(), [lesson(enforce="banana")]))


def test_a_lesson_taken_before_comes_back_only_newer_and_held_by_a_check():
    taken = {"id": "waits", "decision": "taken", "at": "2026-11-11", "decided": "2026-11-11T12:00:00+00:00",
             "reason": ""}
    data = collected(earlier_lessons=[taken])
    back = coach.check(data, [lesson()])  # !2 finished on the 12th, after the decision
    assert any("a sentence did not hold it" in e for e in back)
    assert coach.check(data, [lesson(enforce="test")]) == []
    older = collected(earlier_lessons=[{**taken, "decided": "2026-11-30T00:00:00+00:00"}])
    assert any("only with a newer merge request" in e for e in coach.check(older, [lesson(enforce="test")]))
    assert "принят ранее" in coach.report(data, [lesson(enforce="test")])
