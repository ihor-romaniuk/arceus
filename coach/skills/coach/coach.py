#!/usr/bin/env python3
"""Coach's deterministic half: what it reads from the code host and the projects' servers, what it lets through of
the lessons the model wrote, and the few writes a person confirmed.

A project is known by the SSH address of its Arceus server and the language of its merge requests; everything else
(the code host, the group, the bot, the ticket prefix, where the notes and the database are) comes from the runner's
own config.yaml, read on the server by the runner's own loader, so the two never disagree. The server is only read:
the snippet opens the database read-only and writes nothing. The registry (~/.config/coach/registry.json, or
$COACH_HOME) keeps which merge requests were reviewed, where the next run starts and what was decided on each
lesson. Standard library only: the plugin runs on a laptop without the runner installed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import html
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import cache
from pathlib import Path

HOME = Path(os.environ.get("COACH_HOME", Path.home() / ".config" / "coach"))
CACHE = Path(os.environ.get("COACH_CACHE", Path.home() / ".cache" / "coach"))
RUNNER_PYTHON = "/opt/arceus-runner/venv/bin/python"  # setup.sh: RUNNER_OPT/venv
MAX_LESSONS = 10
ENFORCE = ("lint", "test", "review", "runner", "instruction")  # SKILL.md's order: cheapest first
HELD = ("lint", "test", "runner")  # what holds a lesson a sentence already failed to hold
WORKERS = 8
HISTORY = "history"  # reviewed in a project's first run: never marked
# The tasks columns SERVER_READ selects (schema.py: tasks), each with the types it may hold.
TASK_COLUMNS = {"task_id": str, "state": str, "summary": str, "reason": (str, type(None)),
                "question": (str, type(None)), "review_rounds": int, "ci_attempts": int, "mr_urls": str,
                "updated_at": str}
QUESTION_LIMIT = 4000  # characters of a task's question SERVER_READ prints
# What a repository is checked out with; anything else is read on demand with `git show HEAD:<path>`.
RULE_FILES = ["**/CLAUDE.md", "**/AGENTS.md", ".claude/", "pyproject.toml", "**/eslint.config.*", "**/.eslintrc*",
              "**/ruff.toml", "**/.importlinter", ".gitlab-ci.yml", "Makefile"]

# Run on the server with the runner's interpreter. The agent-notes markers are setup.sh's NOTES_BEGIN and NOTES_END.
SERVER_READ = r'''
import json, os, re, sqlite3, sys
from pathlib import Path
from arceus_runner.config import DEFAULT_CONFIG, load_config
args = json.loads(sys.argv[1])
cfg = load_config(Path(os.environ.get("ARCEUS_RUNNER_CONFIG") or DEFAULT_CONFIG))
def read(path):
    try:
        return Path(path).expanduser().read_text(encoding="utf-8") if path else None
    except OSError:
        return None
host, tracker = cfg.code_host, cfg.tracker
out = {"tracker_url": str(getattr(tracker, "url", "") or "").rstrip("/"), "code_host": {"url": host.url, "group": getattr(host, "group", ""), "projects": getattr(host, "projects", []),
                     "include_subgroups": getattr(host, "include_subgroups", True),
                     "exclude_repos": host.exclude_repos},
       "bots": sorted({host.bot_user, tracker.bot_user}), "key": getattr(tracker, "project", ""),
       "files": {"project_notes": read(cfg.paths.project_notes)}}
if args["full"]:
    for role in ("architect", "qa", "secops"):
        out["files"][role] = read(getattr(getattr(cfg, role, None), "instructions", None))
    claude = read("~/.claude/CLAUDE.md") or ""
    found = re.search(r"<!-- arceus:agent-notes:begin -->\n?(.*?)<!-- arceus:agent-notes:end -->", claude, re.S)
    out["agent_notes"] = found.group(1) if found else None
    # As the runner's Cleanup._repos: subgroups up to four folders deep, a .git folder or a worktree's .git file,
    # never the workspace itself (a git repository of the runner's own), a dot-folder or a symlink.
    ws, out["clones"] = cfg.paths.workspace, []
    for root, dirs, files in os.walk(ws):
        where = Path(root).relative_to(ws).parts
        if where and (".git" in dirs or ".git" in files):
            out["clones"].append("/".join(where))
            dirs[:] = []
        elif len(where) < 4:
            dirs[:] = [d for d in dirs if not d.startswith(".")]
        else:
            dirs[:] = []
    out["clones"].sort()
def question_text(task):
    # As the console's question(): the words of the question the task waits on now, never an earlier one's.
    if task["state"] != "needs_input" or not task["question"]:
        return None
    try:
        words = json.loads(task["question"])
    except ValueError:
        return None
    if not isinstance(words, dict) or words.get("id") != task["question_id"] or not isinstance(words.get("text"), str):
        return None
    return words["text"][:args["question_limit"]] or None
if args.get("repos"):
    # The repositories the agent gets, by the runner's own code: the scope with its subgroups, less exclude_repos.
    try:
        from arceus_runner import integrations
        from arceus_runner.config import load_secrets
        host_client = integrations.build_code_host(cfg, load_secrets(cfg))
        out["repos"] = []
        for r in integrations.usable_repos(cfg, host_client.repos()):
            # The runner's Repo keeps only the HTTPS address; the person clones over SSH as GitLab gives it.
            project = host_client.client.get_json(f"/api/v4/projects/{r.id}")
            out["repos"].append({"id": r.id, "path": r.path, "relative_path": r.relative_path,
                                 "default_branch": r.default_branch,
                                 "path_with_namespace": project["path_with_namespace"],
                                 "ssh_url": project["ssh_url_to_repo"]})
    except Exception as e:
        out["repos_error"] = f"{type(e).__name__}: {e}"[:500]
if args["since"]:
    db = sqlite3.connect(Path(cfg.paths.db).as_uri() + "?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
    question = "question" if "question" in columns else "NULL AS question"
    out["tasks"] = []
    for row in db.execute(
            f"SELECT task_id, state, summary, reason, {question}, question_id, review_rounds, ci_attempts, mr_urls,"
            " updated_at FROM tasks WHERE updated_at >= ? ORDER BY updated_at", (args["since"],)):
        task = dict(row)
        task["question"] = question_text(task)
        del task["question_id"]
        out["tasks"].append(task)
print(json.dumps(out))
'''


def write_atomic(path: Path, text: str) -> None:
    """As run_lifecycle.write_atomic: a reader never sees half a file."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, json.dumps(value, ensure_ascii=False, indent=1))


def load_registry() -> dict:
    path = HOME / "registry.json"
    try:
        registry = load_json(path) if path.exists() else {}
    except ValueError as e:
        # Never read as empty: the next record would write over every decision it holds.
        sys.exit(f"coach: {path} is not valid JSON ({e}); fix it or move it away, nothing was changed")
    for key in ("projects", "reviewed", "cursor", "lessons", "themes"):
        registry.setdefault(key, {})
    return registry


def project_of(registry: dict, name: str) -> dict:
    if name not in registry["projects"]:
        known = ", ".join(registry["projects"]) or "none"
        sys.exit(f"coach: no project {name!r} in {HOME / 'registry.json'} (known: {known})")
    return registry["projects"][name]


@cache
def token() -> str:
    """GITLAB_TOKEN, else the Keychain item coach-gitlab where there is a Keychain (macOS); a blank one is none."""
    env = os.environ.get("GITLAB_TOKEN", "").strip()
    if env:
        return env
    why = "merge requests are read from GitLab, opened and marked with it; the audit and --mrs-file need none"
    try:
        found = subprocess.run(["security", "find-generic-password", "-s", "coach-gitlab", "-w"],
                               capture_output=True, text=True)
    except FileNotFoundError:  # no security, so no Keychain: not macOS
        sys.exit(f"coach: set GITLAB_TOKEN; {why} (docs/coach.md)")
    if found.returncode or not found.stdout.strip():
        sys.exit(f"coach: set GITLAB_TOKEN or the Keychain item coach-gitlab; {why} (docs/coach.md)")
    return found.stdout.strip()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to wherever it points; the runner's client follows none either."""

    def redirect_request(self, *args):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class GitLab:
    """The few GitLab REST calls coach makes, with the paging GitLab.paged() in gitlab.py does."""

    def __init__(self, url: str):
        if not url.startswith("https://"):
            sys.exit(f"coach: {url} is not https; the token is sent only over TLS")
        self.url = url.rstrip("/")
        self.base = self.url + "/api/v4/"

    def call(self, method: str, path: str, body: dict | None = None):
        request = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body else None,
                                         headers={"PRIVATE-TOKEN": token(), "Content-Type": "application/json"})
        with OPENER.open(request, timeout=60) as response:
            return json.load(response), response.headers.get("X-Next-Page")

    def get(self, path: str):
        return self.call("GET", path)[0]

    def post(self, path: str, body: dict):
        return self.call("POST", path, body)[0]

    def paged(self, path: str, **params) -> list:
        items, page = [], "1"
        while page:
            batch, page = self.call("GET", f"{path}?{urllib.parse.urlencode({**params, 'per_page': 100, 'page': page})}")
            items += batch
            if not batch:
                break
        return items


def scope(server: dict) -> dict[str, dict]:
    """The project's repositories by their path in it, as the server's runner lists them for its agent."""
    if "repos_error" in server:
        sys.exit(f"coach: the server could not list its repositories: {server['repos_error']}")
    repos = {}
    for repo in server["repos"]:
        repos[repo["relative_path"]] = {"id": repo["id"], "path": repo["path"],
                                        "path_with_namespace": repo["path_with_namespace"],
                                        "default_branch": repo["default_branch"], "ssh_url_to_repo": repo["ssh_url"]}
    return repos


def find_repo(repos: dict[str, dict], name: str) -> dict:
    """A repository of the project by its path in it or its full path, else by its own name when only one has it."""
    exact = repos.get(name) or next((p for p in repos.values() if p["path_with_namespace"] == name), None)
    if exact:
        return exact
    named = [p for p in repos.values() if p["path"] == name]
    if len(named) > 1:
        sys.exit(f"coach: {name!r} names {', '.join(p['path_with_namespace'] for p in named)}; give the full path")
    if not named:
        sys.exit(f"coach: {name!r} is not a repository of the project ({', '.join(sorted(repos))})")
    return named[0]


def split_mr(item: str) -> tuple[str, str]:
    repo, _, iid = item.strip().partition("!")
    if not repo or not iid.isdigit():
        sys.exit(f"coach: {item!r} is not a merge request (omnis!190)")
    return repo, iid


def ssh_destination(address: str) -> list[str]:
    """`user@host:port` becomes ssh's own `-p`; `ssh://user@host:port` and an alias of ~/.ssh/config pass as they are."""
    with_port = re.fullmatch(r"([^/:\s]+):(\d+)", address)
    if with_port:
        return ["-p", with_port.group(2), with_port.group(1)]
    return [address]


def ssh(address: str, script: str, args: dict) -> dict:
    command = f"{RUNNER_PYTHON} - {shlex.quote(json.dumps(args))}"
    try:
        done = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", *ssh_destination(address),
                               command],
                              input=script, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return {"unreachable": "timed out"}
    if done.returncode:
        return {"unreachable": done.stderr.strip()[-500:] or f"exit {done.returncode}"}
    try:
        answer = json.loads(done.stdout)
    except json.JSONDecodeError:
        answer = None
    if not well_formed(answer, args):
        return {"unreachable": f"answered something else than its read: {done.stdout[:200]!r}"}
    return answer


def well_formed(answer, args: dict) -> bool:
    """Whether a server's answer has everything SERVER_READ prints for this read, of the types it prints them."""
    if not isinstance(answer, dict):
        return False
    host, files = answer.get("code_host"), answer.get("files")
    shaped = (isinstance(answer.get("tracker_url"), str) and isinstance(host, dict) and isinstance(host.get("url"), str) and isinstance(host.get("group"), str)
              and isinstance(host.get("include_subgroups"), bool) and names(host.get("projects")) and names(host.get("exclude_repos")) and names(answer.get("bots"))
              and isinstance(answer.get("key"), str) and isinstance(files, dict) and "project_notes" in files
              and all(isinstance(value, (str, type(None))) for value in files.values()))
    if shaped and args.get("full"):
        shaped = (all(role in files for role in ("architect", "qa", "secops")) and "agent_notes" in answer
                  and isinstance(answer["agent_notes"], (str, type(None))) and names(answer.get("clones")))
    if shaped and args.get("repos"):
        shaped = isinstance(answer.get("repos_error"), str) or (
            isinstance(answer.get("repos"), list) and all(repo_shaped(repo) for repo in answer["repos"]))
    if shaped and args.get("since"):
        tasks = answer.get("tasks")
        shaped = isinstance(tasks, list) and all(isinstance(task, dict) and set(task) == set(TASK_COLUMNS) and all(
            isinstance(task[column], kinds) for column, kinds in TASK_COLUMNS.items()) for task in tasks)
    return shaped


def repo_shaped(repo) -> bool:
    return (isinstance(repo, dict) and isinstance(repo.get("id"), (int, str)) and names([repo.get("path")])
            and names([repo.get("relative_path")]) and isinstance(repo.get("default_branch"), (str, type(None)))
            and names([repo.get("path_with_namespace")]) and names([repo.get("ssh_url")]))


def names(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def read_server(address: str, since: str | None, full: bool, repos: bool = False) -> dict:
    return ssh(address, SERVER_READ, {"since": since, "full": full, "repos": repos, "question_limit": QUESTION_LIMIT})


def address_problem(name: str, project: dict) -> str:
    address = project.get("ssh")
    if not isinstance(address, str) or not address:
        return f"no ssh address for the project {name!r} in {HOME / 'registry.json'}"
    return ""


def other_server(name: str, project: dict) -> dict:
    """Another project's server, which a run goes on without: one that cannot be read is recorded as such."""
    wrong = address_problem(name, project)
    if wrong:
        return {"unreachable": wrong}
    return read_server(project["ssh"], None, False)


def project_server(registry: dict, name: str, since: str | None = None, full: bool = False) -> dict:
    """The project's own server, which coach cannot work without, with the repositories its agent gets."""
    project = project_of(registry, name)
    wrong = address_problem(name, project)
    if wrong:
        sys.exit(f"coach: {wrong}")
    address = project["ssh"]
    server = read_server(address, since, full, True)
    if "unreachable" in server:
        sys.exit(f"coach: {address} cannot be read: {server['unreachable']}")
    return server



def keyed(texts: list[str], key: str) -> bool:
    return bool(re.search(rf"\b{re.escape(key)}-\d+\b", "\n".join(texts)))


def finished(mr: dict) -> str:
    return mr.get("merged_at") or mr.get("closed_at") or mr["updated_at"]


def moment(text: str) -> dt.datetime:
    """An ISO time or date as an aware time: GitLab writes Z, coach writes +00:00, a bare date is its midnight UTC."""
    value = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def read_mr(gitlab: GitLab, mr: dict, key: str, bots: set[str], named: bool) -> dict | None:
    """One merge request as the model reads it, or None when it is not the project's work."""
    pid, iid = mr["project_id"], mr["iid"]
    if not named and not keyed([mr["title"], mr["source_branch"], mr.get("description") or ""], key):
        commits = gitlab.paged(f"projects/{pid}/merge_requests/{iid}/commits")
        if not keyed([c["title"] + "\n" + c.get("message", "") for c in commits], key):
            return None
    threads = []
    for discussion in gitlab.paged(f"projects/{pid}/merge_requests/{iid}/discussions"):
        notes = [{"id": n["id"], "author": (n.get("author") or {}).get("username", ""), "at": n["created_at"],
                  "body": n["body"]} for n in discussion["notes"] if not n.get("system")]
        for note in notes:
            note["bot"] = note["author"] in bots
        if notes:
            threads.append(notes)
    read = {"ref": mr["references"]["full"], "project_id": pid, "iid": iid, "url": mr["web_url"], "title": mr["title"],
            "state": mr["state"], "finished": finished(mr), "threads": threads}
    if threads or mr["state"] == "closed":  # a quiet merged one is only counted
        read["description"] = mr.get("description") or ""
    return read


def collect_mrs(gitlab: GitLab, server: dict, repos: dict[str, dict], skip: set[str], named: list[str],
                since: str) -> list[dict]:
    """The finished merge requests of the project's repositories: the named ones, or those updated since `since`
    and not in `skip`."""
    with ThreadPoolExecutor(WORKERS) as pool:
        if named:
            found = [gitlab.get(f"projects/{find_repo(repos, repo)['id']}/merge_requests/{iid}")
                     for repo, iid in map(split_mr, named)]
        else:
            listed = pool.map(lambda p: gitlab.paged(f"projects/{p['id']}/merge_requests", updated_after=since),
                              repos.values())
            found = [mr for batch in listed for mr in batch if mr["references"]["full"] not in skip]
        candidates = [mr for mr in found if mr["state"] in ("merged", "closed")
                      and not mr["source_branch"].startswith("coach/")]
        bots = set(server["bots"])
        read = pool.map(lambda mr: read_mr(gitlab, mr, server["key"], bots, bool(named)), candidates)
        return [mr for mr in read if mr]


def sync_repo(url: str, dest: Path, branch: str) -> None:
    """A blobless, sparse copy of the default branch: the rule files checked out, the rest fetched when read."""
    if (dest / ".git").exists():
        run(["git", "-C", str(dest), "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", branch])
        run(["git", "-C", str(dest), "reset", "-q", "--hard", "FETCH_HEAD"])
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    run(["git", "clone", "-q", "--depth", "1", "--filter=blob:none", "--no-checkout", "--branch", branch, url,
         str(dest)])
    run(["git", "-C", str(dest), "sparse-checkout", "set", "--no-cone", *RULE_FILES])
    run(["git", "-C", str(dest), "checkout", "-q", branch])


def sync_repos(repos: dict[str, dict], name: str) -> dict[str, str]:
    found = {rel: (p["ssh_url_to_repo"], CACHE / name / rel, p["default_branch"])
             for rel, p in repos.items() if p.get("default_branch")}
    with ThreadPoolExecutor(WORKERS) as pool:
        list(pool.map(lambda job: sync_repo(*job), found.values()))
    # The commit read is kept: a later run moves the cache, and the evidence of this one is checked at its commit.
    return {rel: {"path": str(dest), "head": run(["git", "-C", str(dest), "rev-parse", "HEAD"]).strip()}
            for rel, (_, dest, _) in found.items()}


def run(command: list[str]) -> str:
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"{' '.join(command)}: {done.stderr.strip()}")
    return done.stdout


def mrs_from_file(path: Path, server: dict, repos: dict[str, dict]) -> list[dict]:
    """Merge requests collected outside coach, in the shape read_mr gives them; any fault ends the run."""
    try:
        mrs = load_json(path)
    except (OSError, ValueError) as e:
        sys.exit(f"coach: --mrs-file {path} cannot be read: {e}")
    if not isinstance(mrs, list):
        sys.exit(f"coach: --mrs-file {path}: a list of merge requests is expected")
    ours = {repo["path_with_namespace"] for repo in repos.values()}
    bots = set(server["bots"])
    for i, mr in enumerate(mrs, 1):
        fault = mr_fault(mr, ours)
        if fault:
            sys.exit(f"coach: --mrs-file {path}: merge request {i}: {fault}")
        for thread in mr["threads"]:
            for note in thread:
                note["bot"] = note["author"] in bots
    return mrs


def mr_fault(mr, ours: set[str]) -> str:
    if not isinstance(mr, dict):
        return "not an object"
    for field, kinds in (("ref", str), ("project_id", int), ("iid", int), ("url", str), ("title", str),
                         ("state", str), ("finished", str), ("threads", list)):
        if not isinstance(mr.get(field), kinds):
            return f"no {field}"
    ref = re.fullmatch(r"([\w.-]+(?:/[\w.-]+)+)!(\d+)", mr["ref"])
    if not ref:
        return f"ref: {mr['ref']!r} is not <group>/<repository>!<number>"
    if int(ref.group(2)) != mr["iid"]:
        return f"iid: {mr['iid']} is not the number in ref {mr['ref']}"
    try:
        moment(mr["finished"])
    except ValueError:
        return f"finished: {mr['finished']!r} is not an ISO date or time"
    if mr["state"] not in ("merged", "closed"):
        return f"state: {mr['ref']} is {mr['state']}; only finished merge requests are read"
    if mr["ref"].rpartition("!")[0] not in ours:
        return f"ref: {mr['ref']} is not in a repository of the project"
    for thread in mr["threads"]:
        if not isinstance(thread, list):
            return f"{mr['ref']}: a thread is not a list of notes"
        for note in thread:
            if not (isinstance(note, dict) and isinstance(note.get("id"), int) and isinstance(note.get("author"), str)
                    and isinstance(note.get("at"), str) and isinstance(note.get("body"), str)):
                return f"{mr['ref']}: a note needs id, author, at and body"
    return ""


def cmd_collect(args) -> int:
    registry = load_registry()
    project = project_of(registry, args.project)
    started = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")  # before anything is read
    first = args.project not in registry["cursor"]
    since = args.since or registry["cursor"].get(args.project) or "2000-01-01T00:00:00Z"
    full = not args.no_audit
    server = project_server(registry, args.project, since, full)
    repos = scope(server)
    named = numbers(args.mrs or "")
    from_file = Path(args.mrs_file) if args.mrs_file else None
    # Only a run that read every merge request since the last one moves where the next one starts.
    data = {"project": args.project, "gitlab": server["code_host"]["url"].rstrip("/"),
            "language": project.get("language", "en"), "since": since, "collected_at": started, "first_run": first,
            "continues": not (named or from_file or args.no_mrs or args.since),
            "mrs_source": str(from_file.resolve()) if from_file else "gitlab",
            "earlier_lessons": registry["lessons"].get(args.project, []),
            "earlier_themes": registry["themes"].get(args.project, []), "server": server,
            "others_known": sorted(other for other in registry["projects"] if other != args.project)}
    with ThreadPoolExecutor(WORKERS) as pool:
        others = {other: pool.submit(other_server, other, registry["projects"][other])
                  for other in data["others_known"]} if full else {}
        copies = pool.submit(sync_repos, repos, args.project) if full else None
        if args.no_mrs:
            data["mrs"] = []
        elif from_file:
            data["mrs"] = mrs_from_file(from_file, server, repos)
        else:
            # A first run reads the whole history, also what a named run reviewed before it.
            skip = set() if first else set(registry["reviewed"].get(args.project, {}))
            data["mrs"] = collect_mrs(GitLab(data["gitlab"]), server, repos, skip, named, since)
        data["others"] = {other: future.result() for other, future in others.items()}
        data["repos"] = copies.result() if copies else {}
    Path(args.out).mkdir(parents=True, exist_ok=True)
    stamp = started[:19].replace("-", "").replace(":", "").replace("T", "-")
    out = Path(tempfile.mkdtemp(prefix=f"{args.project}-{stamp}-", dir=args.out))  # its own folder, made atomically
    save_json(out / "input.json", data)
    print(f"{len(data['mrs'])} merge requests from {data['mrs_source']}, audit {'on' if full else 'off'}, "
          f"{len(repos)} repositories; the run's folder: {out}")
    return 0


def check(data: dict, lessons: list[dict], themes: list[dict] | None = None) -> list[str]:
    """What is wrong with the model's lessons and themes, judged against what was collected and remembered."""
    errors = [f"{len(lessons)} lessons, at most {MAX_LESSONS}"] if len(lessons) > MAX_LESSONS else []
    notes = {(mr["ref"], note["id"]) for mr in data["mrs"] for thread in mr["threads"] for note in thread}
    refs = {mr["ref"] for mr in data["mrs"]}
    errors += theme_errors(themes or [], refs, notes)
    earlier = earlier_themes(data)
    unreachable = [name for name, server in data["others"].items() if "unreachable" in server]
    unchecked = [name for name in data.get("others_known", []) if name not in data["others"]]
    tasks = {task["task_id"]: task for task in data["server"].get("tasks", [])}
    finished_on = {mr["ref"]: mr["finished"] for mr in data["mrs"]}
    rejected = {lesson["id"]: lesson.get("decided") or lesson["at"]
                for lesson in data["earlier_lessons"] if lesson["decision"] == "rejected"}
    taken = {lesson["id"]: lesson.get("decided") or lesson["at"]
             for lesson in data["earlier_lessons"] if lesson["decision"] == "taken"}
    ids = [lesson.get("id") for lesson in lessons]
    errors += [f"two lessons share the id {i}" for i in sorted({i for i in ids if i and ids.count(i) > 1})]
    allowed = {"kind": ("review", "audit"), "level": ("project", "arceus")}
    for i, lesson in enumerate(lessons, 1):
        where = f"lesson {i} ({lesson.get('id', '?')})"
        for field in ("id", "kind", "level", "title", "what", "target", "change", "evidence"):
            if not lesson.get(field):
                errors.append(f"{where}: no {field}")
            elif field in allowed and lesson[field] not in allowed[field]:
                errors.append(f"{where}: {field} is one of {', '.join(allowed[field])}")
        if "enforce" in lesson and lesson["enforce"] not in ENFORCE:  # optional: an audit lesson may have none
            errors.append(f"{where}: enforce is one of {', '.join(ENFORCE)}")
        cited, failed = set(), False
        for item in lesson.get("evidence") or []:
            if "mr" in item:
                if item["mr"] not in refs or ("note" in item and (item["mr"], item["note"]) not in notes):
                    errors.append(f"{where}: {item} was not collected")
                cited.add(item["mr"])
            elif "task" in item:
                task = tasks.get(item["task"])
                if not task:
                    errors.append(f"{where}: task {item['task']} is not in the server's records")
                failed |= bool(task and task["state"] == "failed")
            elif not exists(data, item.get("file", "")):
                errors.append(f"{where}: {item} names nothing that was read")
        seen_before = earlier.get(lesson.get("id"), [])
        if lesson.get("kind") == "review" and len(cited | {theme["mr"] for theme in seen_before}) < 2 and not failed:
            errors.append(f"{where}: a review lesson needs two merge requests, in this run or remembered from an "
                          "earlier one, or a task that failed")
        came_back = cited and any(theme["fixed"] and theme["mr"] not in cited for theme in seen_before)
        if came_back and lesson.get("grep") and lesson.get("enforce") not in ("lint", "test"):
            errors.append(f"{where}: fixed before and back again, and grep finds it: enforce it with lint or test")
        if lesson.get("level") == "arceus" and unchecked:
            errors.append(f"{where}: an arceus lesson is checked against the other projects, and "
                          f"{', '.join(unchecked)} were not read in this run (run it with the audit)")
        if lesson.get("level") == "arceus" and unreachable and not lesson.get("notes"):
            errors.append(f"{where}: {', '.join(unreachable)} could not be read; say so in notes")
        if lesson.get("kind") == "review" and lesson.get("id") in taken:
            decided = taken[lesson["id"]]
            if not any(moment(finished_on[ref]) > moment(decided) for ref in cited if ref in finished_on):
                errors.append(f"{where}: taken on {decided}; it comes back only with a newer merge request")
            elif lesson.get("enforce") not in HELD:
                errors.append(f"{where}: taken on {decided} and back again, so a sentence did not hold it; "
                              f"enforce it with {', '.join(HELD)}")
        if lesson.get("id") in rejected and not any(
                moment(finished_on[ref]) > moment(rejected[lesson["id"]]) for ref in cited if ref in finished_on):
            errors.append(f"{where}: rejected on {rejected[lesson['id']]}; it comes back only with a newer merge request")
    return errors


def theme_errors(themes: list[dict], refs: set[str], notes: set[tuple]) -> list[str]:
    """A theme is one remark seen on one collected merge request: its id is the id a lesson on it carries."""
    errors = []
    for i, theme in enumerate(themes, 1):
        where = f"theme {i} ({theme.get('id', '?') if isinstance(theme, dict) else '?'})"
        if not isinstance(theme, dict) or not isinstance(theme.get("id"), str) or not theme["id"]:
            errors.append(f"{where}: no id")
        elif theme.get("mr") not in refs:
            errors.append(f"{where}: {theme.get('mr')} was not collected")
        elif "note" in theme and (theme["mr"], theme["note"]) not in notes:
            errors.append(f"{where}: note {theme['note']} was not collected")
        elif not isinstance(theme.get("fixed"), bool):
            errors.append(f"{where}: fixed is true or false")
    return errors


def earlier_themes(data: dict) -> dict[str, list[dict]]:
    """The themes earlier runs recorded, by id, without this run's own merge requests."""
    refs = {mr["ref"] for mr in data["mrs"]}
    by_id: dict[str, list[dict]] = {}
    for theme in data.get("earlier_themes", []):
        if theme["mr"] not in refs:
            by_id.setdefault(theme["id"], []).append(theme)
    return by_id


def exists(data: dict, file: str) -> bool:
    """`<repo>:<path>` in a copied repository, or `server:<name>` among the server's files."""
    repo, _, path = file.partition(":")
    if repo == "server":
        server = data["server"]
        return (server.get("agent_notes") if path == "agent_notes" else server.get("files", {}).get(path)) is not None
    copy = data["repos"].get(repo)
    return bool(copy) and subprocess.run(["git", "-C", copy["path"], "cat-file", "-e", f"{copy['head']}:{path}"],
                                         capture_output=True).returncode == 0


def load_themes(folder: Path) -> list[dict]:
    path = folder / "themes.json"
    return load_json(path) if path.exists() else []


def load_lessons(folder: Path) -> tuple[dict, list[dict], list[dict]]:
    data, lessons, themes = load_json(folder / "input.json"), load_json(folder / "lessons.json"), load_themes(folder)
    errors = check(data, lessons, themes)
    if errors:
        sys.exit("coach: lessons.json or themes.json is not usable:\n  " + "\n  ".join(errors))
    return data, lessons, themes


def cmd_render(args) -> int:
    folder = Path(args.dir)
    data, lessons, themes = load_lessons(folder)
    write_atomic(folder / "report.html", report(data, lessons))
    save_json(folder / "checked.json", lessons)  # what record reads: the cache may move on before the answer
    save_json(folder / "checked-themes.json", themes)
    if not lessons:
        print(f"no lessons -> {folder / 'report.html'}; record {folder} to finish the run")
        return 0
    save_json(folder / "decisions.json", {
        "title": f"Coach · {data['project']}",
        "items": [{"id": f"l{i}", "title": f"#{i} {lesson['title']}", "detail": lesson["what"][:300],
                   "options": ["Берём", "Не берём", "Позже"], "recommended": "Берём", "comment": True}
                  for i, lesson in enumerate(lessons, 1)]})
    print(f"{len(lessons)} lessons -> {folder / 'report.html'}")
    return 0


def cmd_record(args) -> int:
    folder = Path(args.dir)
    data = load_json(folder / "input.json")
    rendered = (folder / "checked.json").exists() and (folder / "checked-themes.json").exists()
    if not rendered or load_json(folder / "lessons.json") != load_json(folder / "checked.json") \
            or load_themes(folder) != load_json(folder / "checked-themes.json"):
        sys.exit("coach: lessons.json or themes.json changed after the report; render it again and ask again")
    lessons, themes = load_json(folder / "checked.json"), load_json(folder / "checked-themes.json")
    name, today = data["project"], dt.date.today().isoformat()
    decided = [(n, "taken", "") for n in args.take] + [(n, "later", "") for n in args.later]
    decided += [(n.partition("=")[0], "rejected", n.partition("=")[2].strip()) for n in args.reject]
    wrong = [n for n, _, _ in decided if not (n.isdigit() and 1 <= int(n) <= len(lessons))]
    if wrong:
        sys.exit(f"coach: no lesson {', '.join(wrong)}; there are {len(lessons)}")
    ids = [lesson["id"] for lesson in lessons]
    if len(set(ids)) != len(ids):
        sys.exit("coach: two lessons of this report share an id; render it again and ask again")
    given = [int(n) for n, _, _ in decided]
    twice = sorted({str(n) for n in given if given.count(n) > 1})
    if twice:
        sys.exit(f"coach: lesson {', '.join(twice)} has two decisions; give one")
    decided_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    with registry_lock():
        return record_locked(data, lessons, themes, decided, today, decided_at, folder)


def record_locked(data, lessons, themes, decided, today, decided_at, folder) -> int:
    name = data["project"]
    registry = load_registry()
    kept = {lesson["id"]: lesson for lesson in registry["lessons"].get(name, [])}
    applied, superseded = [], []
    for number, decision, reason in decided:
        lesson = lessons[int(number) - 1]
        if kept.get(lesson["id"], {}).get("run", "") > data["collected_at"]:
            superseded.append(number)  # a later run's decision on the same lesson stands
            continue
        applied.append({"number": int(number), "id": lesson["id"], "decision": decision})
        kept[lesson["id"]] = {"id": lesson["id"], "title": lesson["title"], "level": lesson["level"], "at": today,
                              "decided": decided_at,
                              "run": data["collected_at"], "decision": decision, "reason": reason,
                              "evidence": sorted({item["mr"] for item in lesson["evidence"] if "mr" in item})}
    registry["lessons"][name] = list(kept.values())
    registry["themes"][name] = merged_themes(registry["themes"].get(name, []), themes, data["collected_at"])
    reviewed = registry["reviewed"].setdefault(name, {})
    for mr in data["mrs"]:
        if reviewed.get(mr["ref"]) != HISTORY:
            reviewed[mr["ref"]] = HISTORY if data["first_run"] else today
    if data["continues"]:
        registry["cursor"][name] = max(registry["cursor"].get(name, ""), data["collected_at"])
    save_json(HOME / "registry.json", registry)
    save_json(folder / "recorded.json", {"applied": applied, "superseded": superseded})
    taken = [str(a["number"]) for a in applied if a["decision"] == "taken"]
    print(f"recorded for {name}: {len(applied)} decisions, {len(data['mrs'])} merge requests; to make: "
          f"{', '.join(taken) or 'none'}" + (f"; decided later by a newer run: {', '.join(superseded)}" if superseded else ""))
    return 0


@contextmanager
def registry_lock():
    """One record at a time: two runs recorded together would each write over the other's decisions."""
    HOME.mkdir(parents=True, exist_ok=True)
    with open(HOME / "registry.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def merged_themes(kept: list[dict], themes: list[dict], run: str) -> list[dict]:
    """One entry per theme and merge request; a later run's word on it stands, whatever order runs are recorded in."""
    by_key = {(theme["id"], theme["mr"]): theme for theme in kept}
    for theme in themes:
        key = (theme["id"], theme["mr"])
        if by_key.get(key, {}).get("run", "") <= run:
            by_key[key] = {"id": theme["id"], "mr": theme["mr"], "fixed": theme["fixed"], "run": run}
    return sorted(by_key.values(), key=lambda theme: (theme["id"], theme["mr"]))


def cmd_mr(args) -> int:
    server = project_server(load_registry(), args.project)
    gitlab = GitLab(server["code_host"]["url"])
    repo = find_repo(scope(server), args.repo)
    opened = gitlab.paged(f"projects/{repo['id']}/merge_requests", source_branch=args.branch, state="opened")
    if opened:  # a retry of the same run
        print(opened[0]["web_url"])
        return 0
    mr = gitlab.post(f"projects/{repo['id']}/merge_requests", {
        "source_branch": args.branch, "target_branch": repo["default_branch"],
        "title": args.title, "description": Path(args.description_file).read_text(encoding="utf-8"),
        "remove_source_branch": True})
    print(mr["web_url"])
    return 0


def cmd_mark(args) -> int:
    data = load_json(Path(args.dir) / "input.json")
    registry = load_registry()
    server = project_server(registry, data["project"])
    text = Path(args.text_file).read_text(encoding="utf-8")
    # As gitlab.mentions(): GitLab usernames match whatever their case.
    if any(re.search(rf"(?<![\w.@-])@{re.escape(bot)}(?![\w-])", text, re.I) for bot in server["bots"]):
        sys.exit("coach: the mark mentions the bot, which would start the agent")
    sign = f"<!-- coach {data['collected_at']} -->"  # the same run never marks one merge request twice
    gitlab, reviewed = GitLab(server["code_host"]["url"]), registry["reviewed"].get(data["project"], {})
    if gitlab.url != data["gitlab"]:
        sys.exit(f"coach: the project now uses {gitlab.url}, the run read {data['gitlab']}; nothing marked")
    repos = scope(server)
    for item in numbers(args.mrs):
        repo, iid = split_mr(item)
        ref = f"{find_repo(repos, repo)['path_with_namespace']}!{iid}"
        ran = next((mr for mr in data["mrs"] if mr["ref"] == ref), None)
        if not ran or reviewed.get(ran["ref"], HISTORY) == HISTORY:
            print(f"skipped {item}: not reviewed in this run, or reviewed in the first run, which leaves no marks")
            continue
        where = f"projects/{ran['project_id']}/merge_requests/{ran['iid']}"
        mr = gitlab.get(where)
        if mr["references"]["full"] != ran["ref"]:
            sys.exit(f"coach: {where} is now {mr['references']['full']}, not {ran['ref']}; nothing more marked")
        if mr["state"] not in ("merged", "closed"):
            print(f"skipped {item}: {mr['state']}, an open merge request is the reviewer's")
        elif any(sign in note["body"] for note in gitlab.paged(f"{where}/notes")):
            print(f"skipped {item}: already marked by this run")
        else:
            gitlab.post(f"{where}/notes", {"body": f"{text.rstrip()}\n\n{sign}"})
            print(f"marked {item}")
    return 0


# The palette, type and focus outline mirror qa_report.STYLE; keep them in step.
CSS = """
:root{--bg:#f4f5f7;--surface:#fff;--ink:#1f2430;--muted:#5d6576;--line:#dfe3ea;--blue:#2f74c8;--good:#157f5b;
--warn:#a66e00;--bad:#c03333;--quiet:#7a7f88;--bad-soft:#fbeaea;--warn-soft:#fbf3e2;--good-soft:#e6f4ee;
--blue-soft:#e9f1fb;color-scheme:light}
@media (prefers-color-scheme:dark){:root{--bg:#181b1f;--surface:#22252b;--ink:#e4e7ec;--muted:#a2a9b6;--line:#343840;
--blue:#6ea8f0;--good:#3fbf8f;--warn:#e3a92c;--bad:#ef6b6b;--quiet:#8d929b;--bad-soft:#3a2326;--warn-soft:#3a3121;
--good-soft:#1e352d;--blue-soft:#1f2d40;color-scheme:dark}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Inter,"Helvetica Neue",Arial,sans-serif}
main{max-width:920px;margin:0 auto;padding:32px 16px 64px}a{color:var(--blue);text-underline-offset:2px}
a:focus-visible{outline:2px solid var(--blue);outline-offset:2px;border-radius:3px}
code,pre{font:.85rem/1.55 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}h1{font-size:1.6rem;margin:0 0 4px}
h3{font-size:1.05rem;margin:0;flex:1 1 240px}.muted{color:var(--muted)}
.tiles,.servers{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin:16px 0}
.tile,.server,.lesson{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:12px 14px}
.tile b{display:block;font-size:1.5rem}.server{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.lesson{padding:18px;margin:0 0 14px}.head{display:flex;gap:8px;flex-wrap:wrap;align-items:baseline}
.tag{font-size:.78rem;font-weight:600;padding:1px 8px;border-radius:999px;background:var(--bg);color:var(--muted)}
.project{color:var(--blue);background:var(--blue-soft)}.arceus,.good{color:var(--good);background:var(--good-soft)}
.warn{color:var(--warn);background:var(--warn-soft)}.bad{color:var(--bad);background:var(--bad-soft)}
.label{font-size:.78rem;font-weight:600;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);
margin:14px 0 6px}blockquote{margin:0 0 8px;padding:8px 12px;border-left:3px solid var(--line);background:var(--bg);
font-size:.92rem;white-space:pre-wrap}blockquote cite{display:block;font-style:normal;font-size:.82rem;color:var(--muted)}
pre{margin:0;padding:10px 12px;background:var(--bg);border:1px solid var(--line);border-radius:8px;overflow-x:auto}
.add{display:block;background:var(--good-soft)}.del{display:block;background:var(--bad-soft)}
.note{margin:10px 0 0;padding:8px 12px;border-radius:6px;background:var(--warn-soft);font-size:.9rem}
.strip{position:relative;height:28px}.strip i{position:absolute;left:0;right:0;top:12px;height:2px;background:var(--line)}
.strip b{position:absolute;top:7px;width:12px;height:12px;margin-left:-6px;border-radius:50%;background:var(--blue)}
.ends{display:flex;justify-content:space-between;font-size:.8rem;color:var(--muted)}
"""
LEVEL = {"project": "проект", "arceus": "Arceus"}


def esc(text) -> str:
    return html.escape(str(text))


def evidence_html(data: dict, item: dict) -> str:
    if "mr" not in item:
        return f'<blockquote>{esc(item.get("quote", ""))}<cite>{esc(item.get("task") or item.get("file"))}</cite></blockquote>'
    mr = next(mr for mr in data["mrs"] if mr["ref"] == item["mr"])
    note = next((n for thread in mr["threads"] for n in thread if n["id"] == item.get("note")), None)
    body, who = (note["body"][:600], f"{note['author']} · {note['at'][:10]}") if note else (mr["title"], mr["state"])
    return f'<blockquote>{esc(body)}<cite><a href="{esc(mr["url"])}">{esc(item["mr"])}</a> · {esc(who)}</cite></blockquote>'


def strip_html(data: dict, evidence: list[dict]) -> str:
    """Where the lesson's merge requests fell in time, when there are two or more."""
    cited = {item.get("mr") for item in evidence}
    dates = sorted(dt.date.fromisoformat(mr["finished"][:10]) for mr in data["mrs"] if mr["ref"] in cited)
    if len(dates) < 2:
        return ""
    span = max((dates[-1] - dates[0]).days, 1)
    dots = "".join(f'<b style="left:{(d - dates[0]).days / span * 100:.0f}%"></b>' for d in dates)
    return (f'<div class="label">Где встречалось</div><div class="strip"><i></i>{dots}</div>'
            f'<div class="ends"><span>{dates[0]}</span><span>{dates[-1]}</span></div>')


def diff_html(change: str) -> str:
    kinds = {"+": "add", "-": "del"}
    return "<pre>" + "\n".join(f'<span class="{kinds[line[0]]}">{esc(line)}</span>' if line[:1] in kinds else esc(line)
                               for line in change.splitlines()) + "</pre>"


def others_line(data: dict) -> str:
    known = data.get("others_known", [])
    if known and not data["others"]:
        return f"Другие проекты ({len(known)}) не читались: запуск без аудита"
    unreachable = [name for name, server in data["others"].items() if "unreachable" in server]
    line = f"Других проектов: {len(known)}"
    if known:
        line += f", прочитано {len(known) - len(unreachable)}"
    if unreachable:
        line += f", недоступно: {', '.join(unreachable)}"
    return line


def task_link(data: dict, task_id: str) -> str:
    base = data["server"].get("tracker_url", "")
    if not base:
        return f"<b>{esc(task_id)}</b>"
    return f'<a href="{esc(base)}/issue/{urllib.parse.quote(task_id)}"><b>{esc(task_id)}</b></a>'


def stopped_tasks_html(data: dict) -> str:
    """The failed and waiting tasks with the words they stopped on: a reason code alone has misled before."""
    stopped = [task for task in data["server"].get("tasks", []) if task["state"] in ("failed", "needs_input")]
    if not stopped:
        return ""
    rows = []
    for task in stopped:
        texts = [text for text in (task.get("reason"), task.get("question")) if text]
        said = "".join(f"<blockquote>{esc(text)}</blockquote>" for text in texts) or \
            '<p class="muted">Текста нет: открой задачу.</p>'
        rows.append(f'<div class="lesson">{task_link(data, task["task_id"])} '
                    f'<span class="tag {"bad" if task["state"] == "failed" else "warn"}">{esc(task["state"])}</span>'
                    f'{said}</div>')
    return '<div class="label">Остановившиеся задачи</div>' + "".join(rows)


def earlier_html(data: dict, lesson: dict) -> str:
    seen = earlier_themes(data).get(lesson["id"], [])
    if not seen:
        return ""
    items = ", ".join(f'{esc(theme["mr"])} ({esc(theme["run"][:10])}{", исправлено" if theme["fixed"] else ""})'
                      for theme in seen)
    return f'<p class="note">Встречалось в прошлых запусках: {items}</p>'


def report(data: dict, lessons: list[dict]) -> str:
    servers = [(data["project"], data["server"]), *data["others"].items()]
    tiles = [("MR разобрано", len(data["mrs"])),
             ("Уроки для проекта", sum(lesson["level"] == "project" for lesson in lessons)),
             ("Уроки для Arceus", sum(lesson["level"] == "arceus" for lesson in lessons)),
             ("Находки аудита", sum(lesson["kind"] == "audit" for lesson in lessons))]
    first = " · первый запуск, без отметок" if data["first_run"] else ""
    source = data.get("mrs_source", "gitlab")
    origin = "" if source == "gitlab" else f" · MR из файла {esc(source)}"
    parts = [f"<h1>Coach · {esc(data['project'])}</h1>",
             f'<p class="muted">MR с {esc(data["since"][:10])}{first}{origin} · собрано '
             f'{esc(data["collected_at"][:10])}</p>',
             '<div class="tiles">' + "".join(f'<div class="tile">{t}<b>{n}</b></div>' for t, n in tiles) + "</div>",
             '<div class="servers">' + "".join(
                 f'<div class="server"><b>{esc(name)}</b> <span class="tag {"bad" if "unreachable" in s else "good"}">'
                 f'{"недоступен" if "unreachable" in s else "прочитан"}</span></div>' for name, s in servers) + "</div>",
             f'<p class="muted">{esc(others_line(data))}</p>', stopped_tasks_html(data)]
    earlier = {lesson["id"]: lesson for lesson in data["earlier_lessons"] if lesson["decision"] == "rejected"}
    taken_before = {lesson["id"] for lesson in data["earlier_lessons"] if lesson["decision"] == "taken"}
    for i, lesson in enumerate(lessons, 1):
        rejected = earlier.get(lesson["id"])
        tags = f'<span class="tag {lesson["level"]}">{LEVEL[lesson["level"]]}</span>'
        tags += '<span class="tag warn">аудит</span>' * (lesson["kind"] == "audit")
        tags += '<span class="tag bad">отклонён ранее</span>' * bool(rejected)
        tags += '<span class="tag warn">принят ранее</span>' * (lesson["id"] in taken_before)
        notes = [f'Отклонён {rejected["at"]}: {rejected["reason"] or "без причины"}. Повторился после этого.'] \
            if rejected else []
        enforce = f' · {esc(lesson["enforce"])}' if lesson.get("enforce") else ""
        parts += [f'<article class="lesson"><div class="head"><span class="muted">#{i}</span>'
                  f'<h3>{esc(lesson["title"])}</h3>{tags}</div><p>{esc(lesson["what"])}</p>',
                  strip_html(data, lesson["evidence"]), earlier_html(data, lesson),
                  '<div class="label">Доказательства</div>' + "".join(evidence_html(data, e) for e in lesson["evidence"]),
                  f'<div class="label">Куда</div><p><code>{esc(lesson["target"])}</code>{enforce}</p>',
                  diff_html(lesson["change"]),
                  "".join(f'<p class="note">{esc(note)}</p>' for note in notes + lesson.get("notes", [])),
                  "</article>"]
    return (f'<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width, initial-scale=1"><title>Coach · {esc(data["project"])}</title>'
            f'<style>{CSS}</style></head><body><main>{"".join(parts)}</main></body></html>')


def numbers(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="coach.py", description="Lessons from a project's merge requests and an "
                                                                   "audit of its agent rules.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("collect", help="read GitLab and the servers into DIR/input.json")
    p.add_argument("project", help="a project of the registry")
    p.add_argument("--out", required=True, help="where the run's own folder is made")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--mrs", help="only these merge requests: omnis!190,omnis!191")
    which.add_argument("--mrs-file", help="merge requests collected outside coach (JSON, as input.json holds them)")
    which.add_argument("--no-mrs", action="store_true", help="the audit only")
    p.add_argument("--since", help="merge requests updated since this ISO date instead of the last run")
    p.add_argument("--no-audit", action="store_true", help="the merge requests only")
    p.set_defaults(fn=cmd_collect)
    p = sub.add_parser("render", help="check DIR/lessons.json and write report.html and decisions.json")
    p.add_argument("dir")
    p.set_defaults(fn=cmd_render)
    p = sub.add_parser("record", help="keep the person's decisions and the reviewed merge requests")
    p.add_argument("dir")
    p.add_argument("--take", type=numbers, default=[], help="lesson numbers taken: 1,3")
    p.add_argument("--later", type=numbers, default=[], help="lesson numbers left for later")
    p.add_argument("--reject", action="append", default=[], help="a rejected lesson and why: '2=one-off'")
    p.set_defaults(fn=cmd_record)
    p = sub.add_parser("mr", help="open a merge request from a pushed branch")
    p.add_argument("project")
    p.add_argument("repo", help="the repository's path in the group")
    p.add_argument("--branch", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--description-file", required=True)
    p.set_defaults(fn=cmd_mr)
    p = sub.add_parser("mark", help="leave the confirmed mark on merge requests reviewed in a later run")
    p.add_argument("dir")
    p.add_argument("--mrs", required=True, help="omnis!190,omnis!191")
    p.add_argument("--text-file", required=True)
    p.set_defaults(fn=cmd_mark)
    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except urllib.error.HTTPError as e:
        hint = "; rate limited, nothing was recorded: run it again later" if e.code == 429 else ""
        sys.exit(f"coach: GitLab answered {e.code} to {e.url}{hint}")
    except (urllib.error.URLError, RuntimeError, OSError) as e:
        sys.exit(f"coach: {e}")


if __name__ == "__main__":
    sys.exit(main())
