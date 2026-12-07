"""Coach's script: the server read against a real config and database, which merge requests count, the lessons it
refuses, the registry, and where a mark may go. Nothing reaches a network or a real server."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("coach", ROOT / "coach" / "skills" / "coach" / "coach.py")
coach = importlib.util.module_from_spec(spec)
spec.loader.exec_module(coach)
READ_SERVER = coach.read_server  # nothing_real stands in for it; a test that follows an address to ssh puts it back
TOKEN = coach.token  # the same for a test of where the token comes from

SERVER = {"code_host": {"url": "https://gitlab.example", "group": "acme", "projects": [], "exclude_repos": [],
                        "include_subgroups": True},
          "bots": ["agent"], "key": "GH", "files": {"project_notes": "notes", "qa": None}, "agent_notes": None,
          "tasks": [{"task_id": "GH-1400", "state": "failed", "reason": "not one of this task's repositories",
                     "updated_at": "2026-11-23T10:00:00.000Z"},  # as the runner writes it: %Y-%m-%dT%H:%M:%fZ
                    {"task_id": "GH-1401", "state": "done", "reason": "merge requests merged",
                     "updated_at": "2026-11-24T10:00:00.000Z"}]}


@pytest.fixture(autouse=True)
def nothing_real(tmp_path, monkeypatch):
    monkeypatch.setattr(coach, "HOME", tmp_path / "home")
    monkeypatch.setattr(coach, "token", lambda: "token")
    monkeypatch.setattr(coach.OPENER, "open", lambda *a, **k: pytest.fail("network"))  # GitLab.call's one way out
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
        return next(r for r in self.repos if path == f"projects/{coach.quote_path(r['path_with_namespace'])}")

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
        if path.startswith("groups/"):
            return self.repos
        if path.endswith("/merge_requests"):
            return [m for m in self.mrs if path == f"projects/{m['project_id']}/merge_requests"
                    and params.get("source_branch", m["source_branch"]) == m["source_branch"]
                    and params.get("state", m["state"]) == m["state"]]
        iid = int(path.split("/merge_requests/")[1].split("/")[0])
        return (self.commits if path.endswith("/commits") else self.discussions).get(iid, [])


def server_copy(tmp_path, tasks: list[tuple], question: bool = True) -> tuple[Path, dict]:
    """A server's home: the runner's config (the example one, its paths in the copy) with the project notes and the
    architect's instructions it names, and a database holding these tasks, without the question column as a runner
    before migration 17 has it when `question` is false."""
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
    with sqlite3.connect(data / "runner.db") as db:
        db.execute("CREATE TABLE tasks (task_id, state, summary, reason, review_rounds, ci_attempts, mr_urls,"
                   " updated_at" + ", question TEXT" * question + ")")
        db.executemany(f"INSERT INTO tasks VALUES ({', '.join('?' * (8 + question))})", tasks)
    return home, raw


def read_copy(home: Path, read: dict) -> dict:
    """What SERVER_READ prints on the server_copy at home, run as ssh runs it there."""
    done = subprocess.run([sys.executable, "-", json.dumps(read)], input=coach.SERVER_READ, capture_output=True,
                          text=True, check=True, env={**os.environ, "HOME": str(home),
                                                      "ARCEUS_RUNNER_CONFIG": str(home / "arceus/data/config.yaml")})
    return json.loads(done.stdout)


def test_the_server_is_read_through_the_runners_config_and_nothing_is_written(tmp_path):
    home, raw = server_copy(tmp_path, [
        ("GH-1", "done", "s", None, 0, 0, "[]", "2026-10-01", None),
        ("GH-1400", "failed", "s", "not one of this task's repositories", 3, 1, "[]", "2026-11-23", None)])
    # The workspace as the runner keeps it: a git repository of its own with the clones below, nested by subgroup,
    # and its own dot-folders beside them.
    ws = home / "workspace"
    for repo in (".", "app", "devbox/k3d", "sub/inner/deep/repo", ".arceus/reviews/GH-1"):
        (ws / repo / ".git").mkdir(parents=True)
    (ws / "worktree").mkdir()
    (ws / "worktree" / ".git").write_text("gitdir: /elsewhere/.git/worktrees/worktree\n")
    (ws / "shortcut").symlink_to(ws / "app", target_is_directory=True)
    (home / ".claude").mkdir()
    (home / ".claude" / "CLAUDE.md").write_text("mine\n<!-- arceus:agent-notes:begin -->\nrules\n"
                                               "<!-- arceus:agent-notes:end -->\n")
    before = sorted((p, p.stat().st_mtime_ns) for p in home.rglob("*"))
    got = read_copy(home, {"since": "2026-11-01", "full": True})
    assert sorted((p, p.stat().st_mtime_ns) for p in home.rglob("*")) == before
    assert got["code_host"]["exclude_repos"] == ["devbox/k3d"]
    assert got["key"] == raw["tracker"]["project"]
    assert set(got["bots"]) == {raw["tracker"]["bot_user"], raw["code_host"]["bot_user"]}
    assert got["files"]["project_notes"] == "notes"
    assert got["files"]["architect"] == "look harder at tests"
    assert got["agent_notes"] == "rules\n"
    assert got["clones"] == ["app", "devbox/k3d", "sub/inner/deep/repo", "worktree"]
    assert [t["task_id"] for t in got["tasks"]] == ["GH-1400"]
    assert coach.well_formed(got, {"since": "2026-11-01", "full": True})  # what the real read prints passes


def test_a_failed_or_waiting_task_carries_its_last_question_cut_to_its_words_with_every_flag_and_any_other_none(
        tmp_path):
    def asked(text, options=(), **flags):  # as Questions.ask stores it, with the flags given
        return json.dumps({"id": "q", "text": text, "options": list(options), **flags})
    long = "the reviewers wait for a check on Dev after the merge. " * 100  # 5500 characters, the flags after them
    home, _ = server_copy(tmp_path, [
        ("GH-2", "failed", "s", "no answer came", 1, 0, "[]", "2026-11-02", asked(long, blocked=False, review=True)),
        ("GH-3", "needs_input", "s", None, 0, 0, "[]", "2026-11-03",
         asked("Which database?", ["sqlite", "postgres"], blocked=True)),  # no review flag: a missing flag is false
        ("GH-4", "needs_input", "s", None, 0, 0, "[]", "2026-11-04",
         asked("Nothing to change.", blocked=False, review=False, no_change=True)),
        ("GH-5", "done", "s", "merge requests merged", 2, 0, "[]", "2026-11-05", asked("An earlier round's.")),
        ("GH-6", "failed", "s", "the agent stopped", 0, 0, "[]", "2026-11-06", None),
        ("GH-7", "needs_input", "s", None, 0, 0, "[]", "2026-11-07", '{"id": "q", "text": "cut sho')])
    got = read_copy(home, {"since": "2026-11-01", "full": False})
    questions = {t["task_id"]: t["question"] for t in got["tasks"]}
    assert questions == {
        "GH-2": {"text": long[:4000], "options": [], "blocked": False, "review": True, "no_change": False},
        "GH-3": {"text": "Which database?", "options": ["sqlite", "postgres"], "blocked": True, "review": False,
                 "no_change": False},
        "GH-4": {"text": "Nothing to change.", "options": [], "blocked": False, "review": False, "no_change": True},
        "GH-5": None, "GH-6": None, "GH-7": None}
    assert got["files"]["project_notes"] == "notes"  # a question that does not read leaves the rest of the read
    assert coach.well_formed(got, {"since": "2026-11-01", "full": False})


def test_a_runner_older_than_the_question_column_is_read_with_no_question_rather_than_not_at_all(tmp_path):
    home, _ = server_copy(tmp_path, [("GH-2", "failed", "s", "no answer came", 1, 0, "[]", "2026-11-02")],
                          question=False)
    got = read_copy(home, {"since": "2026-11-01", "full": False})
    assert [(t["task_id"], t["reason"], t["question"]) for t in got["tasks"]] == [("GH-2", "no answer came", None)]
    assert coach.well_formed(got, {"since": "2026-11-01", "full": False})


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
    got = coach.collect_mrs(gitlab, SERVER, coach.scope(gitlab, SERVER), {"acme/app!7"}, [], "2026-11-01")
    assert [m["ref"] for m in got] == ["acme/app!1", "acme/app!2", "acme/app!5"]
    assert [(n["id"], n["bot"]) for n in got[0]["threads"][0]] == [(10, False), (11, True), (13, False)]
    assert got[1]["threads"] == [] and "description" in got[1]  # closed: its reason may be the lesson
    assert "description" not in got[2]  # quiet and merged: only counted
    assert not any(p.endswith(("/1/commits", "/5/commits")) for p, _ in gitlab.read)  # named in title, branch


def test_merge_requests_and_the_audit_take_the_repositories_the_runner_takes():
    server = {**SERVER, "code_host": {**SERVER["code_host"], "exclude_repos": ["infra"], "include_subgroups": False}}
    gitlab = FakeGitLab([mr(1, title="GH-1"), mr(2, title="GH-2", repo="infra", pid=8)])
    repos = coach.scope(gitlab, server)
    assert sorted(repos) == ["app", "nested/web"]
    assert gitlab.read[0] == ("groups/acme/projects", {"with_shared": "false", "archived": "false",
                                                       "include_subgroups": "false"})
    got = coach.collect_mrs(gitlab, server, repos, set(), [], "2026-11-30T10:00:00+00:00")
    assert [m["ref"] for m in got] == ["acme/app!1"]  # never a discussion of an excluded repository
    assert ("projects/8/merge_requests", {"updated_after": "2026-11-30T10:00:00+00:00"}) not in gitlab.read


def test_the_cursor_reaches_gitlab_encoded(monkeypatch):
    sent = []
    monkeypatch.setattr(coach.GitLab, "call", lambda self, method, path, body=None: (sent.append(path), ([], None))[1])
    coach.GitLab("https://gitlab.example").paged("projects/7/merge_requests", updated_after="2026-11-30T10:00:00+00:00")
    assert "updated_after=2026-11-30T10%3A00%3A00%2B00%3A00" in sent[0]


def test_named_merge_requests_resolve_by_short_relative_or_full_name():
    gitlab = FakeGitLab([mr(4), mr(22, repo="nested/web", pid=9)], {4: [{"title": "chore"}]})
    repos = coach.scope(gitlab, SERVER)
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


def test_a_project_listed_by_repositories_resolves_its_short_names():
    server = {**SERVER, "code_host": {**SERVER["code_host"], "group": "", "projects": ["acme/app"]}}
    gitlab = FakeGitLab([mr(1, title="GH-1")])
    repos = coach.scope(gitlab, server)
    assert list(repos) == ["app"]
    assert [m["ref"] for m in coach.collect_mrs(gitlab, server, repos, set(), ["app!1"], "2026-11-01")] == ["acme/app!1"]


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


BASIC = {"code_host": SERVER["code_host"], "bots": ["agent"], "key": "GH", "files": {"project_notes": None}}
TASK = {"task_id": "GH-1", "state": "done", "summary": "s", "reason": None, "review_rounds": 0, "ci_attempts": 0,
        "mr_urls": "[]", "updated_at": "2026-11-02", "question": None}
WAITS = {**TASK, "task_id": "GH-2", "state": "needs_input",
         "question": {"text": "Which database?", "options": ["sqlite"], "blocked": False, "review": False,
                      "no_change": False}}


@pytest.mark.parametrize("answer, read", [
    ([], {}), (None, {}), ({"files": {}}, {}), ({"code_host": {}}, {}),
    ({**BASIC, "files": {}}, {}),  # no project notes at all
    ({**BASIC, "tasks": None}, {"since": "2026-11-01"}),
    ({**BASIC, "tasks": [{"state": "failed"}]}, {"since": "2026-11-01"}),
    ({**BASIC, "tasks": [{"task_id": "GH-1", "state": "failed"}]}, {"since": "2026-11-01"}),  # columns missing
    ({**BASIC, "tasks": [{**WAITS, "question": {k: v for k, v in WAITS["question"].items() if k != "review"}}]},
     {"since": "2026-11-01"}),  # a question without one of its flags
    ({**BASIC, "tasks": [{**WAITS, "question": {**WAITS["question"], "text": None}}]},
     {"since": "2026-11-01"}),  # a question without its words
    ({**BASIC, "tasks": [{**WAITS, "question": {**WAITS["question"], "options": [1]}}]},
     {"since": "2026-11-01"}),  # an option that is not words
    ({**BASIC, "bots": [None]}, {}),
    ({**BASIC, "code_host": {**BASIC["code_host"], "include_subgroups": "false"}}, {}),
    ({**BASIC, "code_host": {**BASIC["code_host"], "exclude_repos": [3]}}, {}),
    ({**BASIC, "agent_notes": None, "clones": []}, {"full": True}),  # the roles' instructions missing
])
def test_a_server_that_answers_less_than_it_was_asked_is_unreachable(monkeypatch, answer, read):
    printed = json.dumps(answer)
    monkeypatch.setattr(coach.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, printed, ""))
    assert "unreachable" in coach.ssh("u@vm", "", read)


def test_a_whole_answer_is_read():
    full = {**BASIC, "files": {"project_notes": "n", "architect": None, "qa": None, "secops": None},
            "agent_notes": None, "clones": [],
            "tasks": [TASK, WAITS]}  # a question, and none
    assert coach.well_formed(full, {"since": "2026-11-01", "full": True})


@pytest.mark.parametrize("address", ["ssh://raccoon@omnis-arceus:22834", "raccoon@omnis-arceus", "omnis-arceus",
                                     "raccoon@2001:db8::22"])  # a port, a user, a Host alias, an IPv6 literal
def test_the_registry_address_reaches_ssh_as_written_in_one_argument(monkeypatch, address):
    sent = []
    monkeypatch.setattr(coach, "read_server", READ_SERVER)
    monkeypatch.setattr(coach.subprocess, "run", lambda argv, **k: (
        sent.append(argv), subprocess.CompletedProcess(argv, 0, json.dumps(BASIC), ""))[1])
    assert coach.project_server({"projects": {"omnis": {"ssh": address}}}, "omnis") == BASIC
    assert sent[0][-2] == address  # the destination, whole, just before the command


@pytest.mark.parametrize("address", ["raccoon@omnis-arceus:22834", "omnis-arceus:22834"])
def test_a_port_after_a_colon_is_refused_with_the_form_ssh_takes_before_ssh_runs(tmp_path, monkeypatch, address):
    coach.save_json(coach.HOME / "registry.json", {"projects": {"omnis": {"ssh": address}}})
    monkeypatch.setattr(coach, "read_server", READ_SERVER)
    monkeypatch.setattr(coach.subprocess, "run", lambda *a, **k: pytest.fail("ssh ran"))
    with pytest.raises(SystemExit, match=f"write 'ssh://{address}' or a Host alias from ~/.ssh/config"):
        coach.main(["collect", "omnis", "--out", str(tmp_path / "runs")])


@pytest.mark.parametrize("entry", [{"language": "en"}, {"ssh": ""}, {"ssh": None}])
def test_a_project_without_an_ssh_address_is_named_with_the_registry_not_a_key_error(tmp_path, entry):
    coach.save_json(coach.HOME / "registry.json", {"projects": {"omnis": entry}})
    with pytest.raises(SystemExit, match="coach: no ssh address for the project 'omnis' in .*registry.json"):
        coach.main(["collect", "omnis", "--out", str(tmp_path / "runs")])


def test_another_project_without_a_usable_address_is_recorded_unreachable_and_the_run_goes_on(tmp_path, monkeypatch):
    coach.save_json(coach.HOME / "registry.json", {"projects": {
        "acme": {"ssh": "u@vm"}, "beta": {"ssh": "u@beta:2222"}, "gamma": {"language": "en"}, "delta": {"ssh": "u@d"}}})
    monkeypatch.setattr(coach, "GitLab", lambda url: FakeGitLab())
    monkeypatch.setattr(coach, "sync_repos", lambda repos, name: {})
    coach.main(["collect", "acme", "--out", str(tmp_path / "runs"), "--no-mrs"])
    others = coach.load_json(next((tmp_path / "runs").iterdir()) / "input.json")["others"]
    assert "write 'ssh://u@beta:2222'" in others["beta"]["unreachable"]
    assert "no ssh address for the project 'gamma'" in others["gamma"]["unreachable"]
    assert others["delta"] == SERVER


def test_a_run_records_whether_it_audited_apart_from_the_other_projects_it_read(tmp_path, monkeypatch):
    coach.save_json(coach.HOME / "registry.json", {"projects": {"acme": {"ssh": "u@vm"}, "beta": {"ssh": "u@b"}}})
    monkeypatch.setattr(coach, "GitLab", lambda url: FakeGitLab())
    monkeypatch.setattr(coach, "sync_repos", lambda repos, name: {})
    coach.main(["collect", "acme", "--out", str(tmp_path / "audit"), "--no-mrs"])
    coach.main(["collect", "acme", "--out", str(tmp_path / "review"), "--no-audit"])
    audit, review = (coach.load_json(next((tmp_path / run).iterdir()) / "input.json") for run in ("audit", "review"))
    assert (audit["audit"], audit["others"]) == (True, {"beta": SERVER})
    assert (review["audit"], review["others"]) == (False, {})  # beta is in the registry, but was not read


def collected(**over):
    data = {"project": "acme", "language": "en", "since": "2026-11-01T00:00:00Z", "first_run": False, "audit": True,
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


@pytest.mark.parametrize("enforce", ["lint", "test", "review", "runner", "instruction", None])  # None: not given
def test_enforce_when_given_is_one_of_the_five_ways_to_hold_a_lesson(enforce):
    assert coach.check(collected(), [lesson(**({"enforce": enforce} if enforce else {}))]) == []


def test_enforce_outside_the_five_is_refused():
    assert coach.check(collected(), [lesson(enforce="banana")]) == [
        "lesson 1 (waits): enforce is one of lint, test, review, runner, instruction"]


def run_folder(tmp_path, data, lessons, rendered=True):
    coach.save_json(coach.HOME / "registry.json", {"projects": {"acme": {"ssh": "u@vm", "language": "en"}}})
    coach.save_json(tmp_path / "run" / "input.json", data)
    coach.save_json(tmp_path / "run" / "lessons.json", lessons)
    if rendered:
        coach.save_json(tmp_path / "run" / "checked.json", lessons)
    return tmp_path / "run"


def later_run(tmp_path, body: str, lessons: list[dict]) -> tuple[Path, dict]:
    """A run a week later with the registry's lessons as earlier ones; its one new merge request is !3, note 30 body."""
    data = collected(collected_at="2026-12-07T10:00:00+00:00", earlier_lessons=coach.load_registry()["lessons"]["acme"],
                     mrs=[{"ref": "acme/app!3", "project_id": 7, "iid": 3, "url": "u3", "title": "t", "state": "merged",
                           "finished": "2026-12-04T10:00:00Z",
                           "threads": [[{"id": 30, "author": "qa", "at": "2026-12-03T10:00:00Z", "body": body}]]}])
    coach.save_json(tmp_path / "second" / "input.json", data)
    coach.save_json(tmp_path / "second" / "lessons.json", lessons)
    return tmp_path / "second", data


def seed_lessons(*entries: dict) -> None:
    """acme's lessons in the registry, as earlier runs recorded them."""
    coach.save_json(coach.HOME / "registry.json", {**coach.load_registry(), "lessons": {"acme": list(entries)}})


def test_render_writes_the_report_and_the_questions(tmp_path):
    folder = run_folder(tmp_path, collected(), [lesson(change="  ctx\n+ <b>add</b>")], rendered=False)
    coach.main(["render", str(folder)])
    page = (folder / "report.html").read_text()
    assert "&lt;b&gt;add&lt;/b&gt;" in page and 'class="strip"' in page
    assert json.loads((folder / "decisions.json").read_text())["items"][0]["id"] == "l1"


@pytest.mark.parametrize("audit, others, said", [
    (True, {"beta": {"unreachable": "timed out"}, "gamma": SERVER, "delta": SERVER},
     "Других проектов в реестре: 3, сверен с 2; недоступен: beta."),
    (True, {"beta": {"unreachable": "timed out"}, "gamma": {"unreachable": "exit 255"}},
     "Других проектов в реестре: 2, сверен с 0; недоступны: beta, gamma."),
    (True, {"beta": SERVER}, "Других проектов в реестре: 1, сверен с 1."),
    (True, {}, "Других проектов в реестре нет: урок ни с чем не сверен."),
    (False, {}, "Запуск без аудита: другие проекты не читались, урок ни с чем не сверен."),
], ids=["one-unreachable", "all-unreachable", "all-read", "none-in-the-registry", "no-audit"])
def test_an_arceus_lesson_says_against_how_many_other_projects_it_was_checked_and_a_project_lesson_says_nothing(
        audit, others, said):
    page = coach.report(collected(audit=audit, others=others),
                        [lesson(level="arceus", notes=["Conflicts with beta."]), lesson(id="mine")])
    arceus, project = page.split('<article class="lesson">')[1:]
    assert f'<p class="note">{said}</p><p class="note">Conflicts with beta.</p>' in arceus  # the model's notes after
    assert 'class="note"' not in project


@pytest.mark.parametrize("server, others, said", [
    ({**SERVER, "clones": []}, {"beta": SERVER}, "Других проектов в реестре: 1, сверен с 1."),
    (SERVER, {}, "Запуск без аудита: другие проекты не читались, урок ни с чем не сверен."),
], ids=["full-read", "no-audit"])
def test_a_run_collected_before_audit_was_kept_is_taken_as_audited_when_it_read_the_clones(server, others, said):
    data = collected(server=server, others=others)
    del data["audit"]  # as the previous coach wrote input.json
    assert f'<p class="note">{said}</p>' in coach.report(data, [lesson(level="arceus")])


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
    stood = {"id": "waits", "decision": "rejected", "reason": "no", "at": "2026-11-30",
             "run": "2026-11-30T10:00:00+00:00"}
    registry["lessons"] = {"acme": [stood]}
    coach.save_json(coach.HOME / "registry.json", registry)
    coach.main(["record", str(folder), "--take", "1"])
    registry = coach.load_registry()
    assert registry["cursor"]["acme"] == "2026-11-30T10:00:00+00:00"
    [entry] = registry["lessons"]["acme"]  # the later run's decision stands, with what this run saw the lesson in
    assert {**entry, "evidence": [(item["mr"], item.get("note")) for item in entry["evidence"]]} == {
        **stood, "evidence": [("acme/app!1", 10), ("acme/app!2", None)]}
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


TAKEN = {"id": "waits", "title": "Waits", "level": "project", "at": "2026-11-05",  # as record keeps it
         "decided": "2026-11-05T09:00:00+00:00", "run": "2026-11-04T10:00:00+00:00", "decision": "taken", "reason": "",
         "evidence": [{"mr": "acme/app!0", "url": "u0", "finished": "2026-11-01", "quote": "t"}]}


@pytest.mark.parametrize("enforce, held", [("lint", True), ("test", True), ("runner", True),
                                           ("review", False), ("instruction", False), (None, False)])  # None: not given
def test_a_review_lesson_taken_before_that_comes_back_is_held_only_by_a_check(enforce, held):
    data = collected(earlier_lessons=[TAKEN])
    errors = coach.check(data, [lesson(**({"enforce": enforce} if enforce else {}))])
    assert errors == ([] if held else ["lesson 1 (waits): taken on 2026-11-05T09:00:00+00:00 and came back, so a "
                                       "sentence did not hold it; enforce is lint, test or runner"])


def test_a_review_lesson_taken_before_comes_back_only_with_a_merge_request_newer_than_its_decision():
    reread = collected(earlier_lessons=[{**TAKEN, "at": "2026-11-20", "decided": "2026-11-20T09:00:00+00:00"}])
    assert coach.check(reread, [lesson(enforce="lint")]) == [  # its merge requests closed before it was taken
        "lesson 1 (waits): taken on 2026-11-20T09:00:00+00:00; it comes back only with a newer merge request or "
        "failed task"]
    later = collected(earlier_lessons=[{**TAKEN, "at": "2026-11-12", "decided": "2026-11-12T09:00:00+00:00"}])
    assert coach.check(later, [lesson(enforce="lint", evidence=[{"mr": "acme/app!1"}, {"mr": "acme/app!3"}])]) == []


@pytest.mark.parametrize("decision", ["taken", "rejected"])
def test_a_lesson_decided_before_comes_back_with_a_task_that_failed_after_the_decision_not_before_it(decision):
    server = {**SERVER, "tasks": [{"task_id": "GH-1500", "state": "failed", "updated_at": "2026-11-05T10:00:00.000Z"},
                                  {"task_id": "GH-1300", "state": "failed", "updated_at": "2026-11-05T08:00:00.000Z"}]}
    data = collected(server=server, earlier_lessons=[{**TAKEN, "decision": decision}])  # decided 2026-11-05 09:00
    assert coach.check(data, [lesson(evidence=[{"task": "GH-1500"}], enforce="lint")]) == []
    assert coach.check(data, [lesson(evidence=[{"task": "GH-1300"}], enforce="lint")]) == [
        f"lesson 1 (waits): {decision} on 2026-11-05T09:00:00+00:00; it comes back only with a newer merge request "
        "or failed task"]


def test_only_a_review_lesson_taken_before_is_held_by_a_check_not_an_audit_one_or_another_decision():
    data = collected(earlier_lessons=[TAKEN, {**TAKEN, "id": "later", "decision": "later"}])
    audit = lesson(kind="audit", evidence=[{"file": "server:project_notes"}], enforce="instruction")
    assert coach.check(data, [audit]) == []  # its change was not merged or was undone: a check would not mend that
    assert coach.check(data, [lesson(id="later", enforce="instruction"), lesson(id="new", enforce="review")]) == []


def test_a_review_lesson_taken_before_that_came_back_is_tagged_and_says_a_check_holds_it_now():
    page = coach.report(collected(earlier_lessons=[TAKEN, {**TAKEN, "id": "stale"}]), [
        lesson(enforce="lint"), lesson(id="new", enforce="lint"),
        lesson(id="stale", kind="audit", evidence=[{"file": "server:project_notes"}], enforce="instruction")])
    back, new, audit = page.split('<article class="lesson">')[1:]
    assert '<span class="tag warn">принят ранее</span>' in back
    assert ('<p class="note">Принят 2026-11-05, но повторился: текст правила не удержал, держим проверкой.</p>'
            in back)
    assert "принят ранее" not in new + audit and 'class="note"' not in new + audit


THIN = ("lesson 1 (waits): a review lesson needs two merge requests, at least one of this run, or a task that failed; "
        "the ones earlier_lessons keeps for its id count toward the two")


def test_two_runs_of_one_lesson_keep_the_merge_requests_of_both_and_the_newer_decision(tmp_path):
    first = run_folder(tmp_path, collected(), [lesson()])  # !1 with its note, !2 whole
    coach.main(["record", str(first), "--later", "1"])
    second, _ = later_run(tmp_path, "x" * 700, [lesson(evidence=[{"mr": "acme/app!3", "note": 30}])])  # seen once
    coach.main(["render", str(second)])  # passes the threshold with the two merge requests run 1 kept
    assert '<a href="u1">acme/app!1</a> · lead · 2026-11-20' in (second / "report.html").read_text()
    coach.main(["record", str(second), "--take", "1"])
    [kept] = coach.load_registry()["lessons"]["acme"]
    assert (kept["decision"], kept["run"]) == ("taken", "2026-12-07T10:00:00+00:00")
    assert kept["evidence"] == [
        {"mr": "acme/app!1", "url": "u1", "finished": "2026-11-11", "quote": "b", "note": 10, "author": "lead",
         "at": "2026-11-20T10:00:00Z"},
        {"mr": "acme/app!2", "url": "u2", "finished": "2026-11-12", "quote": "t"},
        {"mr": "acme/app!3", "url": "u3", "finished": "2026-12-04T10:00:00Z", "quote": "x" * 600, "note": 30,
         "author": "qa", "at": "2026-12-03T10:00:00Z"}]  # cut as the report cuts it
    coach.main(["record", str(second), "--take", "1"])  # the same run recorded again
    assert coach.load_registry()["lessons"]["acme"][0]["evidence"] == kept["evidence"]


@pytest.mark.parametrize("decision", ["later", "taken", "rejected"])
def test_a_review_lesson_counts_toward_two_the_merge_requests_kept_for_its_id_whatever_was_decided(decision):
    data = collected(earlier_lessons=[{**TAKEN, "decision": decision}])  # !0, kept before the decision
    assert coach.check(data, [lesson(evidence=[{"mr": "acme/app!3"}], enforce="lint")]) == []


def test_merge_requests_kept_for_a_lesson_make_none_without_one_of_this_run_and_are_never_cited():
    two = {**TAKEN, "decision": "later", "evidence": [*TAKEN["evidence"], {**TAKEN["evidence"][0], "mr": "acme/app!9"}]}
    data = collected(earlier_lessons=[two])
    assert coach.check(data, [lesson(evidence=[{"file": "server:project_notes"}])]) == [THIN]
    assert coach.check(data, [lesson(evidence=[{"mr": "acme/app!0"}, {"mr": "acme/app!3"}])]) == [
        "lesson 1 (waits): {'mr': 'acme/app!0'} was not collected"]  # the registry counts it; the model cites this run


@pytest.mark.parametrize("earlier", [
    [],
    [{**TAKEN, "id": "other", "decision": "later"}],
    [{**TAKEN, "decision": "later", "evidence": [{"mr": "acme/app!3"}]}],  # the same merge request, read again
], ids=["none-kept", "kept-for-another-id", "the-same-one-kept"])
def test_one_merge_request_of_this_run_without_another_kept_for_its_id_is_refused(earlier):
    assert coach.check(collected(earlier_lessons=earlier), [lesson(evidence=[{"mr": "acme/app!3"}])]) == [THIN]


def test_an_older_registrys_refs_count_show_as_refs_and_record_keeps_them_beside_the_new_items(tmp_path):
    old = {**TAKEN, "decision": "later", "evidence": ["acme/app!0"]}  # as the registry kept a lesson's evidence before
    data, thin = collected(earlier_lessons=[old]), lesson(evidence=[{"mr": "acme/app!3"}])
    assert coach.check(data, [thin]) == []
    page = coach.report(data, [thin])
    assert '<div class="label">Раньше</div><blockquote><cite>acme/app!0</cite></blockquote>' in page
    assert 'class="strip"' not in page  # the old one has no date: one date is no strip
    folder = run_folder(tmp_path, data, [thin])
    seed_lessons(old)
    coach.main(["record", str(folder), "--take", "1"])
    assert coach.load_registry()["lessons"]["acme"][0]["evidence"] == [
        {"mr": "acme/app!0"}, {"mr": "acme/app!3", "url": "u3", "finished": "2026-11-13", "quote": "t"}]


def test_a_bare_ref_an_older_registry_kept_goes_once_its_merge_request_is_kept_whole(tmp_path):
    old = {**TAKEN, "decision": "later", "evidence": ["acme/app!1", "acme/app!0"]}
    data = collected(earlier_lessons=[old])
    folder = run_folder(tmp_path, data, [lesson()])  # cites !1 with its note 10, and !2
    seed_lessons(old)
    coach.main(["record", str(folder), "--later", "1"])
    kept = coach.load_registry()["lessons"]["acme"][0]["evidence"]
    assert [(item["mr"], item.get("note")) for item in kept] == [
        ("acme/app!0", None), ("acme/app!1", 10), ("acme/app!2", None)]  # !1 once, whole; !0 stays a bare ref


def test_the_report_shows_what_the_registry_kept_of_earlier_merge_requests_and_dates_them_on_the_strip():
    kept = {**TAKEN, "decision": "later", "evidence": [
        {"mr": "acme/app!0", "url": "u0", "finished": "2026-10-01T10:00:00Z", "quote": "use a <b>timeout</b>",
         "note": 5, "author": "lead", "at": "2026-09-30T10:00:00Z"},
        {"mr": "acme/app!1", "url": "u1", "finished": "2026-11-11", "quote": "t"}]}  # cited again in this run
    page = coach.report(collected(earlier_lessons=[kept]), [lesson()])  # !0 is not among this run's merge requests
    assert ('<div class="label">Раньше</div><blockquote>use a &lt;b&gt;timeout&lt;/b&gt;<cite><a href="u0">acme/app!0'
            '</a> · lead · 2026-09-30</cite></blockquote><div class="label">Куда</div>') in page
    assert '<div class="ends"><span>2026-10-01</span><span>2026-11-12</span></div>' in page
    assert page.count('<b style="left:') == 3  # !0 kept, !1 and !2 of this run


def topic(**over):
    return {"id": "keys", "title": "Ticket keys in code", "evidence": [{"mr": "acme/app!1", "note": 10}], **over}


WATCHED = {**TAKEN, "id": "keys", "title": "Ticket keys in code", "level": None, "decided": None,
           "decision": "watching"}  # as record keeps a watched topic, here one seen in !0


def test_a_topic_seen_in_one_merge_request_is_watched_and_one_more_in_a_later_run_makes_it_a_lesson(tmp_path):
    first = run_folder(tmp_path, collected(), [], rendered=False)
    coach.save_json(first / "watch.json", [topic()])  # !1 with its note, and in no other merge request of the run
    coach.main(["render", str(first)])
    assert ('<div class="label">Наблюдаем</div><ul><li>Ticket keys in code · <a href="u1">acme/app!1</a></li></ul>'
            in (first / "report.html").read_text())
    assert not (first / "decisions.json").exists()  # nobody is asked about a watched topic
    coach.main(["record", str(first)])
    coach.main(["record", str(first)])  # the same run recorded again
    [watched] = coach.load_registry()["lessons"]["acme"]
    assert (watched["decision"], watched["level"], watched["run"]) == ("watching", None, "2026-11-30T10:00:00+00:00")
    assert watched["evidence"] == [{"mr": "acme/app!1", "url": "u1", "finished": "2026-11-11", "quote": "b", "note": 10,
                                    "author": "lead", "at": "2026-11-20T10:00:00Z"}]
    assert coach.load_json(first / "recorded.json") == {"applied": [], "superseded": [], "watching": ["keys"]}

    keys = lesson(id="keys", title="Ticket keys in code", evidence=[{"mr": "acme/app!3", "note": 30}])
    second, data = later_run(tmp_path, "again", [keys])  # the topic is in !3, the one new merge request
    assert coach.check(data, [keys]) == []  # its one merge request of this run and the one run 1 watched make two
    coach.main(["render", str(second)])
    assert ('<div class="label">Раньше</div><blockquote>b<cite><a href="u1">acme/app!1</a> · lead · 2026-11-20'
            in (second / "report.html").read_text())
    coach.main(["record", str(second), "--take", "1"])
    [kept] = coach.load_registry()["lessons"]["acme"]
    assert (kept["decision"], kept["level"]) == ("taken", "project")
    assert [(item["mr"], item["note"]) for item in kept["evidence"]] == [("acme/app!1", 10), ("acme/app!3", 30)]


def test_a_topic_whose_id_was_decided_on_a_failed_task_is_watched_under_that_decision_until_a_new_one_makes_two(
        tmp_path):
    taken = {**TAKEN, "id": "keys", "title": "Ticket keys in code", "evidence": []}  # taken on a failed task alone
    first = run_folder(tmp_path, collected(earlier_lessons=[taken]), [], rendered=False)
    coach.save_json(first / "watch.json", [topic()])  # in !1 only: no lesson yet
    seed_lessons(taken)
    coach.main(["render", str(first)])
    coach.main(["record", str(first)])
    [kept] = coach.load_registry()["lessons"]["acme"]
    assert {**kept, "evidence": [item["mr"] for item in kept["evidence"]]} == {**taken, "evidence": ["acme/app!1"]}

    keys = lesson(id="keys", title="Ticket keys in code", evidence=[{"mr": "acme/app!3", "note": 30}], enforce="lint")
    _, data = later_run(tmp_path, "again", [keys])  # in !3, after it was taken
    assert coach.check(data, [keys]) == []  # !1, kept under the decision, and !3 make two


def test_an_older_run_recorded_after_a_newer_one_adds_the_merge_request_it_watched_a_topic_in(tmp_path):
    older = run_folder(tmp_path, collected(), [], rendered=False)
    coach.save_json(older / "watch.json", [topic()])  # in !1
    seed_lessons()  # neither run was recorded when both were collected
    newer, _ = later_run(tmp_path, "again", [])
    coach.save_json(newer / "watch.json", [topic(evidence=[{"mr": "acme/app!3", "note": 30}])])
    for folder in (older, newer):
        coach.main(["render", str(folder)])
    coach.main(["record", str(newer)])
    coach.main(["record", str(older)])
    [kept] = coach.load_registry()["lessons"]["acme"]
    assert (kept["decision"], kept["run"]) == ("watching", "2026-12-07T10:00:00+00:00")  # the newer run's entry
    assert [(item["mr"], item["note"]) for item in kept["evidence"]] == [("acme/app!1", 10), ("acme/app!3", 30)]


@pytest.mark.parametrize("earlier, lessons, topics, error", [
    ([], [], [topic(evidence=[{"mr": "acme/app!1", "note": 10}, {"mr": "acme/app!2"}])],
     "topic 1 (keys): cites 2 merge requests; a topic is seen in one, two make a lesson"),
    ([], [], [topic(evidence=[{"mr": "acme/app!4"}])], "topic 1 (keys): {'mr': 'acme/app!4'} was not collected"),
    ([], [], [topic(evidence=[{"mr": "acme/app!1", "note": 99}])],
     "topic 1 (keys): {'mr': 'acme/app!1', 'note': 99} was not collected"),
    ([], [], [topic(evidence=[{"task": "GH-1400"}])],
     """topic 1 (keys): {'task': 'GH-1400'}: a topic's evidence is {"mr"[, "note"]}"""),
    ([], [], [topic(evidence=[{"mr": "acme/app!1", "quote": "b"}])],
     """topic 1 (keys): {'mr': 'acme/app!1', 'quote': 'b'}: a topic's evidence is {"mr"[, "note"]}"""),
    ([], [], [topic(title="")], "topic 1 (keys): no title"),
    ([], [lesson(id="keys")], [topic()],
     "topic 1 (keys): a lesson of this run has the same id; a topic is a lesson or watched, not both"),
    ([{**TAKEN, "id": "keys", "decision": "later"}], [], [topic()],
     "topic 1 (keys): later on 2026-11-05T09:00:00+00:00 and came back; with acme/app!0, which earlier_lessons keeps "
     "for its id, it has two merge requests: write it in lessons.json"),
    ([WATCHED], [], [topic()],
     "topic 1 (keys): came back; with acme/app!0, which earlier_lessons keeps for its id, it has two merge requests: "
     "write it in lessons.json"),
    ([], [], [topic(), topic(title="again")], "two topics share the id keys"),
    ([], [], [topic(id=f"t{i}") for i in range(21)], "21 topics to watch, at most 20"),
], ids=["two-merge-requests", "merge-request-not-collected", "note-not-collected", "not-a-merge-request",
        "a-merge-request-with-more", "no-title", "a-lessons-id", "decided-and-back", "watched-and-back", "one-id-twice",
        "more-than-twenty"])
def test_a_topic_to_watch_is_one_collected_merge_request_under_an_id_nothing_else_holds(
        earlier, lessons, topics, error):
    assert coach.check_watch(collected(earlier_lessons=earlier), lessons, topics) == [error]


@pytest.mark.parametrize("earlier", [
    [], [{**WATCHED, "evidence": [{"mr": "acme/app!1"}]}], [{**WATCHED, "id": "other"}],
    [{**TAKEN, "id": "keys", "evidence": []}], [{**TAKEN, "id": "keys", "decision": "rejected", "evidence": [
        {"mr": "acme/app!1"}]}]],
    ids=["new", "watched-in-the-same-merge-request", "another-topic-watched", "decided-with-no-merge-request-kept",
         "decided-in-the-same-merge-request"])
def test_a_topic_in_one_collected_merge_request_passes_beside_the_lessons(earlier):
    topics = [topic(evidence=[{"mr": "acme/app!1", "note": 10}, {"mr": "acme/app!1"}]),  # one merge request, twice
              topic(id="naming", evidence=[{"mr": "acme/app!3"}])]
    assert coach.check_watch(collected(earlier_lessons=earlier), [lesson()], topics) == []


def test_render_lists_what_is_wrong_with_lessons_and_topics_together_and_writes_no_report(tmp_path):
    folder = run_folder(tmp_path, collected(), [lesson(evidence=[{"mr": "acme/app!3"}])], rendered=False)
    coach.save_json(folder / "watch.json", [topic(evidence=[{"mr": "acme/app!4"}])])
    with pytest.raises(SystemExit) as stop:
        coach.main(["render", str(folder)])
    assert stop.value.code == ("coach: lessons.json and watch.json are not usable:\n  " + THIN +
                               "\n  topic 1 (keys): {'mr': 'acme/app!4'} was not collected")
    coach.save_json(folder / "lessons.json", [])  # a run without lessons checks its topics all the same
    with pytest.raises(SystemExit, match="^coach: watch.json is not usable:\n  topic 1"):
        coach.main(["render", str(folder)])
    assert not (folder / "report.html").exists()


@pytest.mark.parametrize("topics, error", [
    ({"topics": [topic()]}, "watch.json is not a list of topics"),
    ([topic(), "keys"], """topic 2: 'keys' is not a topic; a topic is {"id", "title", "evidence"}"""),
], ids=["an-object", "a-word"])
def test_a_watch_file_that_is_not_a_list_of_topics_is_refused_in_one_line_not_a_traceback(tmp_path, topics, error):
    folder = run_folder(tmp_path, collected(), [], rendered=False)
    coach.save_json(folder / "watch.json", topics)
    with pytest.raises(SystemExit) as stop:
        coach.main(["render", str(folder)])
    assert stop.value.code == f"coach: watch.json is not usable:\n  {error}"


def test_watched_topics_are_listed_in_the_report_and_asked_about_nowhere(tmp_path):
    topics = [topic(title="Ticket <keys>"), topic(id="naming", title="Naming", evidence=[{"mr": "acme/app!3"}])]
    folder = run_folder(tmp_path, collected(), [lesson()], rendered=False)
    coach.save_json(folder / "watch.json", topics)
    coach.main(["render", str(folder)])
    assert ('<div class="label">Наблюдаем</div><ul><li>Ticket &lt;keys&gt; · <a href="u1">acme/app!1</a></li>'
            '<li>Naming · <a href="u3">acme/app!3</a></li></ul>') in (folder / "report.html").read_text()
    assert [item["id"] for item in coach.load_json(folder / "decisions.json")["items"]] == ["l1"]
    assert coach.load_json(folder / "checked-watch.json") == topics  # what record keeps


def test_record_refuses_topics_to_watch_changed_after_the_report(tmp_path):
    folder = run_folder(tmp_path, collected(), [], rendered=False)
    coach.save_json(folder / "watch.json", [topic()])
    coach.main(["render", str(folder)])
    before = (coach.HOME / "registry.json").read_text()
    coach.save_json(folder / "watch.json", [topic(title="changed")])
    with pytest.raises(SystemExit, match="watch.json changed after the report; render it again and ask again"):
        coach.main(["record", str(folder)])
    (folder / "watch.json").unlink()  # gone after the report is a change too
    with pytest.raises(SystemExit, match="watch.json changed after the report"):
        coach.main(["record", str(folder)])
    assert (coach.HOME / "registry.json").read_text() == before and not (folder / "recorded.json").exists()


def test_a_watched_topic_never_replaces_a_decision_or_a_later_runs_entry_and_a_decision_replaces_a_watch(tmp_path):
    folder = run_folder(tmp_path, collected(), [lesson()], rendered=False)
    coach.save_json(folder / "watch.json", [topic(), topic(id="naming", evidence=[{"mr": "acme/app!3"}])])
    coach.main(["render", str(folder)])
    # Since this run read the registry, an older run was decided on keys, and a later run watched naming and waits.
    later = "2026-12-07T10:00:00+00:00"
    decided = {**TAKEN, "id": "keys", "decision": "later", "run": "2026-11-29T10:00:00+00:00"}
    naming = {**WATCHED, "id": "naming", "run": later}
    seed_lessons(decided, naming, {**WATCHED, "id": "waits", "run": later})
    coach.main(["record", str(folder), "--take", "1"])
    kept = {entry["id"]: entry for entry in coach.load_registry()["lessons"]["acme"]}
    stood = {i: {**kept[i], "evidence": [item["mr"] for item in kept[i]["evidence"]]} for i in ("keys", "naming")}
    assert stood == {"keys": {**decided, "evidence": ["acme/app!0", "acme/app!1"]},  # with what this run saw it in
                     "naming": {**naming, "evidence": ["acme/app!0", "acme/app!3"]}}
    assert kept["waits"]["decision"] == "taken"  # watching is no decision a later run made
    assert [item["mr"] for item in kept["waits"]["evidence"]] == ["acme/app!0", "acme/app!1", "acme/app!2"]
    assert coach.load_json(folder / "recorded.json") == {  # both topics are watched, each in the entry that stands
        "applied": [{"number": 1, "id": "waits", "decision": "taken"}], "superseded": [], "watching": ["keys", "naming"]}


def test_a_topic_whose_id_was_taken_or_rejected_and_its_merge_request_closed_before_that_is_kept_with_the_decision():
    # The topic's !1 finished 2026-11-11, before the decision; the entry keeps !0. As a lesson check() would refuse it
    # (no evidence newer than the decision), so as a topic it is watched under that decision.
    for decision in ("taken", "rejected"):
        before = {**TAKEN, "decision": decision, "at": "2026-11-20", "decided": "2026-11-20T09:00:00+00:00"}
        data = collected(earlier_lessons=[{**before, "id": "keys"}])
        assert coach.check_watch(data, [], [topic()]) == []
        assert coach.check(data, [lesson(id="keys", evidence=[{"mr": "acme/app!1", "note": 10}], enforce="lint")])
    after = {**TAKEN, "id": "keys", "at": "2026-11-10", "decided": "2026-11-10T09:00:00+00:00"}  # !1 is newer
    assert "taken on 2026-11-10T09:00:00+00:00 and came back" in coach.check_watch(
        collected(earlier_lessons=[after]), [], [topic()])[0]


def days_before(days: int) -> str:
    """That many days before collected()'s run."""
    return (dt.datetime.fromisoformat(collected()["collected_at"]) - dt.timedelta(days=days)).isoformat()


def test_a_watched_topic_unseen_for_more_than_180_days_of_the_runs_time_is_forgotten_and_a_decided_one_never(tmp_path):
    def entry(id, decision, *days):
        return {**WATCHED, "id": id, "decision": decision, "evidence": [
            {**WATCHED["evidence"][0], "mr": f"acme/app!{d}", "finished": days_before(d)} for d in days]}
    folder = run_folder(tmp_path, collected(), [])  # collected 2026-11-30T10:00; by today's clock fresh is past 180
    seed_lessons(entry("stale", "watching", 181), entry("fresh", "watching", 400, 179),  # its last merge request counts
                 entry("later", "later", 400), entry("rejected", "rejected", 400), entry("taken", "taken", 400))
    coach.main(["record", str(folder)])
    assert [entry["id"] for entry in coach.load_registry()["lessons"]["acme"]] == [
        "fresh", "later", "rejected", "taken"]
    assert coach.load_json(folder / "recorded.json") == {"applied": [], "superseded": [], "dropped": ["stale"]}


def test_a_topic_from_a_merge_request_finished_more_than_180_days_before_the_run_is_refused_at_render(tmp_path):
    data = collected()
    data["mrs"][0]["finished"] = days_before(179)
    assert coach.check_watch(data, [], [topic()]) == []
    data["mrs"][0]["finished"] = days_before(181)  # record would forget it at once
    folder = run_folder(tmp_path, data, [], rendered=False)
    coach.save_json(folder / "watch.json", [topic()])
    with pytest.raises(SystemExit) as stop:
        coach.main(["render", str(folder)])
    assert stop.value.code == ("coach: watch.json is not usable:\n  topic 1 (keys): acme/app!1 finished more than "
                               "180 days before this run: too old to watch")
    assert not (folder / "report.html").exists()


def test_a_watched_topic_past_180_days_is_no_earlier_lesson_of_a_new_run_so_its_merge_request_counts_toward_nothing(
        tmp_path, monkeypatch):
    old = {**WATCHED["evidence"][0], "finished": "2020-01-01T10:00:00Z"}  # past 180 days by any run's clock
    stale, later = {**WATCHED, "evidence": [old]}, {**TAKEN, "decision": "later", "evidence": [old]}
    coach.save_json(coach.HOME / "registry.json", {"projects": {"acme": {"ssh": "u@vm"}},
                                                    "lessons": {"acme": [stale, later]}})
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    monkeypatch.setattr(coach, "GitLab", lambda url: FakeGitLab([{**mr(1, title="GH-1"), "merged_at": now}]))
    coach.main(["collect", "acme", "--out", str(tmp_path / "runs"), "--no-audit"])
    data = coach.load_json(next((tmp_path / "runs").iterdir()) / "input.json")
    assert data["earlier_lessons"] == [later]  # a decision is never forgotten
    assert coach.check(data, [lesson(id="keys", evidence=[{"mr": "acme/app!1"}])]) == [THIN.replace("waits", "keys")]


def test_record_forgets_a_stale_watched_topic_before_it_keeps_this_runs_topic_of_the_same_id(tmp_path):
    folder = run_folder(tmp_path, collected(), [], rendered=False)  # collected without the stale topic
    coach.save_json(folder / "watch.json", [topic()])  # keys again, in !1
    coach.main(["render", str(folder)])
    seed_lessons({**WATCHED, "evidence": [{**WATCHED["evidence"][0], "finished": days_before(181)}]})  # keys in !0
    coach.main(["record", str(folder)])
    [kept] = coach.load_registry()["lessons"]["acme"]
    assert [item["mr"] for item in kept["evidence"]] == ["acme/app!1"]  # the forgotten !0 is not carried into it
    assert coach.load_json(folder / "recorded.json") == {"applied": [], "superseded": [], "watching": ["keys"],
                                                       "dropped": ["keys"]}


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


@pytest.fixture
def real_token(monkeypatch):
    """The real token(), read afresh, with none of the machine's own GITLAB_TOKEN."""
    monkeypatch.setattr(coach, "token", TOKEN)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    TOKEN.cache_clear()
    yield TOKEN
    TOKEN.cache_clear()


def no_keychain(argv, **kwargs):
    assert argv[0] == "security"
    raise FileNotFoundError(2, "No such file or directory", "security")


@pytest.mark.parametrize("variable", [None, "  \n"])  # unset, or only spaces
def test_an_audit_without_a_token_where_there_is_no_keychain_asks_for_gitlab_token_in_one_line(
        tmp_path, monkeypatch, real_token, variable):
    coach.save_json(coach.HOME / "registry.json", {"projects": {"acme": {"ssh": "u@vm"}}})
    if variable is not None:
        monkeypatch.setenv("GITLAB_TOKEN", variable)
    monkeypatch.setattr(coach.subprocess, "run", no_keychain)  # Linux: no security
    with pytest.raises(SystemExit) as stop:
        coach.main(["collect", "acme", "--out", str(tmp_path / "runs"), "--no-mrs"])
    assert stop.value.code == ("coach: set GITLAB_TOKEN; every run reads the code host with it, the audit too, which "
                               "lists the project's repositories there (docs/coach.md)")
    assert not (tmp_path / "runs").exists()


@pytest.mark.parametrize("answer", [
    subprocess.CompletedProcess([], 44, "", "The specified item could not be found in the keychain."),
    subprocess.CompletedProcess([], 0, " \n", ""),  # an item without a token
])
def test_without_a_token_or_the_keychain_item_the_refusal_names_both(monkeypatch, real_token, answer):
    monkeypatch.setattr(coach.subprocess, "run", lambda *a, **k: answer)
    with pytest.raises(SystemExit) as stop:
        real_token()
    assert stop.value.code == ("coach: set GITLAB_TOKEN or the Keychain item coach-gitlab; every run reads the code "
                               "host with it, the audit too, which lists the project's repositories there "
                               "(docs/coach.md)")


def test_the_token_is_gitlab_token_else_the_keychain_item_trimmed_and_spaces_are_no_token(monkeypatch, real_token):
    asked = []
    monkeypatch.setattr(coach.subprocess, "run", lambda argv, **k: (
        asked.append(argv), subprocess.CompletedProcess(argv, 0, "glpat-keychain\n", ""))[1])
    monkeypatch.setenv("GITLAB_TOKEN", " glpat-variable\n")
    assert real_token() == "glpat-variable" and not asked
    real_token.cache_clear()
    monkeypatch.setenv("GITLAB_TOKEN", "  ")
    assert real_token() == "glpat-keychain"
    assert asked == [["security", "find-generic-password", "-s", "coach-gitlab", "-w"]]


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
