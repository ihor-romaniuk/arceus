#!/usr/bin/env python3
"""Coach's deterministic half: what it reads from the code host and the projects' servers, what it lets through of
the lessons the model wrote, and the few writes a person confirmed.

A project is known by the SSH address of its Arceus server and the language of its merge requests; everything else
(the code host, the group, the bot, the ticket prefix, where the notes and the database are) comes from the runner's
own config.yaml, read on the server by the runner's own loader, so the two never disagree. The server is only read:
the snippet opens the database read-only and writes nothing. The registry (~/.config/coach/registry.json, or
$COACH_HOME) keeps which merge requests were reviewed, where the next run starts, what was decided on each lesson and
the merge requests each lesson cited over the runs, with what the report quoted of them. A review topic seen in one
merge request is kept there too, as watched, until a later run sees it again and it is a lesson, or for WATCH_DAYS
after its last merge request. Standard library only: the plugin runs on a laptop without the runner installed.
"""
from __future__ import annotations

import argparse
import datetime as dt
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
from functools import cache
from pathlib import Path

HOME = Path(os.environ.get("COACH_HOME", Path.home() / ".config" / "coach"))
CACHE = Path(os.environ.get("COACH_CACHE", Path.home() / ".cache" / "coach"))
RUNNER_PYTHON = "/opt/arceus-runner/venv/bin/python"  # setup.sh: RUNNER_OPT/venv
MAX_LESSONS = 10
ENFORCE = ("lint", "test", "review", "runner", "instruction")  # SKILL.md's order: cheapest first
CHECKS = ("lint", "test", "runner")  # of those, the ones a check holds rather than a sentence
MAX_WATCHED = 20  # topics seen in one merge request, which nobody is asked about
WATCH_DAYS = 180  # a watched topic whose last merge request finished longer before the run is forgotten
WORKERS = 8
HISTORY = "history"  # reviewed in a project's first run: never marked
# The tasks columns SERVER_READ selects (schema.py: tasks), each with the types it may hold; a question it reads, when
# there is one, holds QUESTION_FIELDS and its options are words.
TASK_COLUMNS = {"task_id": str, "state": str, "summary": str, "reason": (str, type(None)), "review_rounds": int,
                "ci_attempts": int, "mr_urls": str, "updated_at": str, "question": (dict, type(None))}
QUESTION_FIELDS = {"text": str, "options": list, "blocked": bool, "review": bool, "no_change": bool}
# What a repository is checked out with; anything else is read on demand with `git show HEAD:<path>`.
RULE_FILES = ["**/CLAUDE.md", "**/AGENTS.md", ".claude/", "pyproject.toml", "**/eslint.config.*", "**/.eslintrc*",
              "**/ruff.toml", "**/.importlinter", ".gitlab-ci.yml", "Makefile"]

# Run on the server with the runner's interpreter. The agent-notes markers are setup.sh's NOTES_BEGIN and NOTES_END.
# The clones are found as the runner's Cleanup._repos finds them: never the workspace itself, a dot-folder or a symlink.
# A question is read only for a task that failed or waits, its words cut once the JSON is read so the flags after
# them stay; one that does not read is none, so one bad row never makes the server unreadable, and a runner older than
# the column (migration 17) has none.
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
out = {"code_host": {"url": host.url, "group": getattr(host, "group", ""), "projects": getattr(host, "projects", []),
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
    ws, out["clones"] = cfg.paths.workspace, []
    for root, dirs, files in os.walk(ws):
        rel = Path(root).relative_to(ws)
        if rel.parts and (".git" in dirs or ".git" in files):
            out["clones"].append(rel.as_posix())
            dirs[:] = []
        else:
            dirs[:] = [d for d in dirs if not d.startswith(".")] if len(rel.parts) < 4 else []
    out["clones"].sort()
def question(task):
    try:
        q = json.loads(task["question"] or "null") if task["state"] in ("failed", "needs_input") else None
    except ValueError:
        q = None
    if not isinstance(q, dict):
        return None
    text, options = q.get("text"), q.get("options")
    return {"text": text[:4000] if isinstance(text, str) else "",
            "options": [o for o in options if isinstance(o, str)] if isinstance(options, list) else [],
            **{flag: bool(q.get(flag)) for flag in ("blocked", "review", "no_change")}}
if args["since"]:
    db = sqlite3.connect(Path(cfg.paths.db).as_uri() + "?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    columns = {c["name"] for c in db.execute("PRAGMA table_info(tasks)")}
    asked = "question" if "question" in columns else "NULL AS question"
    out["tasks"] = [{**dict(r), "question": question(r)} for r in db.execute(
        f"SELECT task_id, state, summary, reason, review_rounds, ci_attempts, mr_urls, updated_at, {asked} FROM tasks"
        " WHERE updated_at >= ? ORDER BY updated_at", (args["since"],))]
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
    registry = load_json(path) if path.exists() else {}
    for key in ("projects", "reviewed", "cursor", "lessons"):
        registry.setdefault(key, {})
    return registry


def project_of(registry: dict, name: str) -> dict:
    if name not in registry["projects"]:
        known = ", ".join(registry["projects"]) or "none"
        sys.exit(f"coach: no project {name!r} in {HOME / 'registry.json'} (known: {known})")
    return registry["projects"][name]


@cache
def token() -> str:
    """GITLAB_TOKEN, else the Keychain item coach-gitlab where there is a Keychain (macOS's security); blank is
    missing. The audit needs it too: the project's repositories are listed on the code host."""
    if env := os.environ.get("GITLAB_TOKEN", "").strip():
        return env
    why = "every run reads the code host with it, the audit too, which lists the project's repositories there"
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


def quote_path(path: str) -> str:
    return urllib.parse.quote(path, safe="")


def scope(gitlab: GitLab, server: dict) -> dict[str, dict]:
    """The project's repositories by their path in it, taken as the runner takes them: gitlab.py group_repos or
    project_repos, then without exclude_repos."""
    host = server["code_host"]
    if host["group"]:
        prefix = host["group"].rstrip("/") + "/"
        found = gitlab.paged(f"groups/{quote_path(host['group'])}/projects", with_shared="false", archived="false",
                             include_subgroups="true" if host.get("include_subgroups", True) else "false")
        repos = {p["path_with_namespace"].removeprefix(prefix): p for p in found}
    else:
        repos = {p["path"]: p for p in (gitlab.get(f"projects/{quote_path(path)}") for path in host["projects"])
                 if not p.get("archived")}
    return {rel: p for rel, p in repos.items() if rel not in host["exclude_repos"] and p["path"] not in host["exclude_repos"]}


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


def ssh(address: str, script: str, args: dict) -> dict:
    command = f"{RUNNER_PYTHON} - {shlex.quote(json.dumps(args))}"
    try:
        done = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", address, command],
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
    shaped = (isinstance(host, dict) and isinstance(host.get("url"), str) and isinstance(host.get("group"), str)
              and isinstance(host.get("include_subgroups"), bool) and names(host.get("projects")) and names(host.get("exclude_repos")) and names(answer.get("bots"))
              and isinstance(answer.get("key"), str) and isinstance(files, dict) and "project_notes" in files
              and all(isinstance(value, (str, type(None))) for value in files.values()))
    if shaped and args.get("full"):
        shaped = (all(role in files for role in ("architect", "qa", "secops")) and "agent_notes" in answer
                  and isinstance(answer["agent_notes"], (str, type(None))) and names(answer.get("clones")))
    if shaped and args.get("since"):
        tasks = answer.get("tasks")
        shaped = isinstance(tasks, list) and all(typed(task, TASK_COLUMNS) and (task["question"] is None or (
            typed(task["question"], QUESTION_FIELDS) and all(isinstance(o, str) for o in task["question"]["options"])))
            for task in tasks)
    return shaped


def typed(row, kinds: dict) -> bool:
    """Whether a row has exactly these keys, each of its types."""
    return isinstance(row, dict) and set(row) == set(kinds) and all(isinstance(row[k], t) for k, t in kinds.items())


def names(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def read_server(address: str, since: str | None, full: bool) -> dict:
    return ssh(address, SERVER_READ, {"since": since, "full": full})


def address_problem(name: str, project: dict) -> str:
    """What is wrong with a project's SSH address as the registry gives it, "" when nothing. ssh takes the address
    whole as its destination and reads a port only in ssh://user@host:port; user@host:port would be port 22 of a host
    named host:port."""
    address, registry = project.get("ssh"), HOME / "registry.json"
    if not isinstance(address, str) or not address:
        return f"no ssh address for the project {name!r} in {registry}"
    if re.fullmatch(r"(?:[^@:/]+@)?[^@:/]+:\d+", address):  # one colon: never an IPv6 literal
        return (f"{address!r} of {name!r} in {registry}: ssh takes no port after a colon; "
                f"write 'ssh://{address}' or a Host alias from ~/.ssh/config")
    return ""


def project_server(registry: dict, name: str, since: str | None = None, full: bool = False) -> dict:
    """The project's own server, which coach cannot work without."""
    project = project_of(registry, name)
    if wrong := address_problem(name, project):
        sys.exit(f"coach: {wrong}")
    server = read_server(project["ssh"], since, full)
    if "unreachable" in server:
        sys.exit(f"coach: {project['ssh']} cannot be read: {server['unreachable']}")
    return server


def other_server(name: str, project: dict) -> dict:
    """Another project's server, which a run goes on without: one that cannot be read is recorded as such."""
    wrong = address_problem(name, project)
    return {"unreachable": wrong} if wrong else read_server(project["ssh"], None, False)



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


def cmd_collect(args) -> int:
    registry = load_registry()
    project = project_of(registry, args.project)
    started = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")  # before anything is read
    first = args.project not in registry["cursor"]
    since = args.since or registry["cursor"].get(args.project) or "2000-01-01T00:00:00Z"
    full = not args.no_audit
    server = project_server(registry, args.project, since, full)
    gitlab = GitLab(server["code_host"]["url"])
    repos = scope(gitlab, server)
    named = numbers(args.mrs or "")
    # Only a run that read every merge request since the last one moves where the next one starts. Whether it
    # audited is kept apart from what it read: an empty `others` is also a registry with one project. A watched topic
    # this run's record would forget is no earlier lesson of it.
    earlier = [entry for entry in registry["lessons"].get(args.project, []) if not forgotten(entry, started)]
    data = {"project": args.project, "gitlab": gitlab.url, "language": project.get("language", "en"), "since": since,
            "collected_at": started, "first_run": first, "audit": full,
            "continues": not (named or args.no_mrs or args.since), "earlier_lessons": earlier, "server": server}
    with ThreadPoolExecutor(WORKERS) as pool:
        others = {other: pool.submit(other_server, other, p)
                  for other, p in registry["projects"].items() if other != args.project} if full else {}
        copies = pool.submit(sync_repos, repos, args.project) if full else None
        # A first run reads the whole history, also what a named run reviewed before it.
        skip = set() if first else set(registry["reviewed"].get(args.project, {}))
        data["mrs"] = [] if args.no_mrs else collect_mrs(gitlab, server, repos, skip, named, since)
        data["others"] = {other: future.result() for other, future in others.items()}
        data["repos"] = copies.result() if copies else {}
    Path(args.out).mkdir(parents=True, exist_ok=True)
    stamp = started[:19].replace("-", "").replace(":", "").replace("T", "-")
    out = Path(tempfile.mkdtemp(prefix=f"{args.project}-{stamp}-", dir=args.out))  # its own folder, made atomically
    save_json(out / "input.json", data)
    print(f"{len(data['mrs'])} merge requests, audit {'on' if full else 'off'}; the run's folder: {out}")
    return 0


def kept_item(mr: dict, note_id: int | None) -> dict:
    """A cited merge request as the registry keeps it, so a later run shows it without the code host: its link, when
    it finished, and the note's words with who wrote them when, else its title."""
    item = {"mr": mr["ref"], "url": mr["url"], "finished": mr["finished"], "quote": mr["title"]}
    note = next((n for thread in mr["threads"] for n in thread if n["id"] == note_id), None)
    if note:
        item.update(note=note["id"], author=note["author"], at=note["at"], quote=note["body"][:600])
    return item


def kept_evidence(entry: dict) -> list[dict]:
    """The merge requests the registry keeps for a lesson. An older registry kept only their refs: such a ref reads as
    a merge request with nothing else known of it."""
    return [{"mr": item} if isinstance(item, str) else item for item in entry.get("evidence") or []]


def evidence_to_keep(data: dict, lesson: dict, entry: dict) -> list[dict]:
    """The merge requests a lesson cites in this run with those `entry` kept, one per merge request and note (this
    run's over an earlier one), in the order they finished; a bare ref goes once its merge request is kept whole."""
    collected = {mr["ref"]: mr for mr in data["mrs"]}
    now = [kept_item(collected[item["mr"]], item.get("note")) for item in lesson["evidence"] if "mr" in item]
    items = {(item["mr"], item.get("note")): item for item in kept_evidence(entry) + now}
    whole = {item["mr"] for item in items.values() if "url" in item}
    return sorted((item for item in items.values() if "url" in item or item["mr"] not in whole),
                  key=lambda item: (item.get("finished", ""), item["mr"], item.get("note", 0)))


def too_old(finished_at: str, collected_at: str) -> bool:
    """Whether a merge request finished more than WATCH_DAYS before the run collected at `collected_at`, by the run's
    time, not this machine's."""
    return moment(collected_at) - moment(finished_at) > dt.timedelta(days=WATCH_DAYS)


def forgotten(entry: dict, collected_at: str) -> bool:
    """Whether a registry entry is a watched topic whose last merge request is too old for the run collected at
    `collected_at`. An entry a person decided on stays."""
    dates = [item["finished"] for item in kept_evidence(entry) if item.get("finished")]
    return entry.get("decision") == "watching" and bool(dates) and all(too_old(d, collected_at) for d in dates)


def note_ids(data: dict) -> dict[str, set[int]]:
    """The ids of the notes of each merge request this run collected, by its ref."""
    return {mr["ref"]: {note["id"] for thread in mr["threads"] for note in thread} for mr in data["mrs"]}


def was_collected(notes: dict[str, set[int]], item: dict) -> bool:
    """Whether a cited merge request, and its note when the item names one, is among `notes`."""
    return item["mr"] in notes and ("note" not in item or item["note"] in notes[item["mr"]])


def decided_on(entry: dict) -> str:
    """When a person decided on a registry entry: its time, else its day."""
    return entry.get("decided") or entry["at"]


def taken_before(lesson: dict, entry: dict) -> bool:
    """Whether a review lesson back is one taken before, so the sentence it became did not hold it. An audit lesson
    back is a change not merged or undone, which a check would not mend."""
    return lesson.get("kind") == "review" and entry.get("decision") == "taken"


def check(data: dict, lessons: list[dict]) -> list[str]:
    """What is wrong with the model's lessons, judged against what was collected."""
    errors = [f"{len(lessons)} lessons, at most {MAX_LESSONS}"] if len(lessons) > MAX_LESSONS else []
    notes = note_ids(data)
    tasks = {task["task_id"]: task for task in data["server"].get("tasks", [])}
    finished_on = {mr["ref"]: mr["finished"] for mr in data["mrs"]}
    earlier = {entry["id"]: entry for entry in data["earlier_lessons"]}

    def newer(happened: list[str], than: str) -> bool:
        return any(moment(at) > moment(than) for at in happened)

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
        if "enforce" in lesson and lesson["enforce"] not in ENFORCE:  # optional: an audit may have none
            errors.append(f"{where}: enforce is one of {', '.join(ENFORCE)}")
        cited, failed = set(), []  # failed: when each cited task that failed was last updated
        for item in lesson.get("evidence") or []:
            if "mr" in item:
                if not was_collected(notes, item):
                    errors.append(f"{where}: {item} was not collected")
                cited.add(item["mr"])
            elif "task" in item:
                task = tasks.get(item["task"])
                if not task:
                    errors.append(f"{where}: task {item['task']} is not in the server's records")
                elif task["state"] == "failed":
                    failed.append(task["updated_at"])
            elif not exists(data, item.get("file", "")):
                errors.append(f"{where}: {item} names nothing that was read")
        # The merge requests earlier runs kept for its id count toward the two, beside one this run cites, which may
        # be one of them read again: a rerun raises a lesson left for later again, and one taken or rejected comes
        # back only with newer evidence.
        entry = earlier.get(lesson.get("id"), {})
        seen = cited | {item["mr"] for item in kept_evidence(entry)}
        if lesson.get("kind") == "review" and not failed and not (cited and len(seen) >= 2):
            errors.append(f"{where}: a review lesson needs two merge requests, at least one of this run, or a task "
                          "that failed; the ones earlier_lessons keeps for its id count toward the two")
        happened = [finished_on[ref] for ref in cited if ref in finished_on] + failed
        if entry.get("decision") == "rejected" and not newer(happened, decided_on(entry)):
            errors.append(f"{where}: rejected on {decided_on(entry)}; it comes back only with a newer merge request "
                          "or failed task")
        back = taken_before(lesson, entry)  # then back only with newer evidence, and held only by a check
        if back and not newer(happened, decided_on(entry)):
            errors.append(f"{where}: taken on {decided_on(entry)}; it comes back only with a newer merge request or "
                          "failed task")
        elif back and lesson.get("enforce") not in CHECKS:
            errors.append(f"{where}: taken on {decided_on(entry)} and came back, so a sentence did not hold it; "
                          "enforce is lint, test or runner")
    return errors


def check_watch(data: dict, lessons: list[dict], topics) -> list[str]:
    """What is wrong with the topics the model watches: review topics seen in one merge request of this run that are
    no lesson. A topic is a lesson once its merge request and those earlier_lessons keeps for its id make two, whatever
    was decided on the id; it is never both in one run. One from a merge request record would forget is not watched."""
    if not isinstance(topics, list):
        return ["watch.json is not a list of topics"]
    errors = [f"{len(topics)} topics to watch, at most {MAX_WATCHED}"] if len(topics) > MAX_WATCHED else []
    notes = note_ids(data)
    finished_on = {mr["ref"]: mr["finished"] for mr in data["mrs"]}
    earlier = {entry["id"]: entry for entry in data["earlier_lessons"]}
    lesson_ids = {lesson.get("id") for lesson in lessons}
    ids = [topic.get("id") for topic in topics if isinstance(topic, dict)]
    errors += [f"two topics share the id {i}" for i in sorted({i for i in ids if i and ids.count(i) > 1})]
    for i, topic in enumerate(topics, 1):
        if not isinstance(topic, dict):
            errors.append(f'topic {i}: {topic!r} is not a topic; a topic is {{"id", "title", "evidence"}}')
            continue
        where = f"topic {i} ({topic.get('id', '?')})"
        errors += [f"{where}: no {field}" for field in ("id", "title", "evidence") if not topic.get(field)]
        cited = set()
        for item in topic.get("evidence") or []:
            if not (isinstance(item, dict) and "mr" in item and set(item) <= {"mr", "note"}):
                errors.append(f'{where}: {item}: a topic\'s evidence is {{"mr"[, "note"]}}')
                continue
            if not was_collected(notes, item):
                errors.append(f"{where}: {item} was not collected")
            cited.add(item["mr"])
        if len(cited) > 1:
            errors.append(f"{where}: cites {len(cited)} merge requests; a topic is seen in one, two make a lesson")
        old = sorted(ref for ref in cited if ref in finished_on and too_old(finished_on[ref], data["collected_at"]))
        if old:
            errors.append(f"{where}: {', '.join(old)} finished more than {WATCH_DAYS} days before this run: too old "
                          "to watch")
        entry = earlier.get(topic.get("id"), {})
        back = {item["mr"] for item in kept_evidence(entry)} - cited
        if topic.get("id") and topic["id"] in lesson_ids:
            errors.append(f"{where}: a lesson of this run has the same id; a topic is a lesson or watched, not both")
        elif len(cited) == 1 and back and (entry["decision"] not in ("rejected", "taken") or any(
                moment(finished_on[ref]) > moment(decided_on(entry)) for ref in cited if ref in finished_on)):
            # One taken or rejected comes back only with a merge request newer than that, as check() asks; an older
            # one is kept with that decision
            was = f"{entry['decision']} on {decided_on(entry)} and " if entry["decision"] != "watching" else ""
            errors.append(f"{where}: {was}came back; with {', '.join(sorted(back))}, which earlier_lessons keeps "
                          "for its id, it has two merge requests: write it in lessons.json")
    return errors


def exists(data: dict, file: str) -> bool:
    """`<repo>:<path>` in a copied repository, or `server:<name>` among the server's files."""
    repo, _, path = file.partition(":")
    if repo == "server":
        server = data["server"]
        return (server.get("agent_notes") if path == "agent_notes" else server.get("files", {}).get(path)) is not None
    copy = data["repos"].get(repo)
    return bool(copy) and subprocess.run(["git", "-C", copy["path"], "cat-file", "-e", f"{copy['head']}:{path}"],
                                         capture_output=True).returncode == 0


def load_optional(path: Path) -> list:
    """A list the model may leave out: a missing file is none."""
    return load_json(path) if path.exists() else []


def load_lessons(folder: Path) -> tuple[dict, list[dict], list[dict]]:
    """The run's input, its lessons and the topics it watches, each checked against what was collected."""
    data, lessons = load_json(folder / "input.json"), load_json(folder / "lessons.json")
    topics = load_optional(folder / "watch.json")
    wrong = {"lessons.json": check(data, lessons), "watch.json": check_watch(data, lessons, topics)}
    files = [name for name, errors in wrong.items() if errors]
    if files:
        sys.exit(f"coach: {' and '.join(files)} {'are' if len(files) > 1 else 'is'} not usable:\n  "
                 + "\n  ".join(wrong["lessons.json"] + wrong["watch.json"]))
    return data, lessons, topics


def cmd_render(args) -> int:
    folder = Path(args.dir)
    data, lessons, topics = load_lessons(folder)
    write_atomic(folder / "report.html", report(data, lessons, topics))
    save_json(folder / "checked.json", lessons)  # what record reads: the cache may move on before the answer
    save_json(folder / "checked-watch.json", topics)
    watched = f", {len(topics)} topics watched" if topics else ""
    if not lessons:
        print(f"no lessons{watched} -> {folder / 'report.html'}; record {folder} to finish the run")
        return 0
    save_json(folder / "decisions.json", {
        "title": f"Coach · {data['project']}",
        "items": [{"id": f"l{i}", "title": f"#{i} {lesson['title']}", "detail": lesson["what"][:300],
                   "options": ["Берём", "Не берём", "Позже"], "recommended": "Берём", "comment": True}
                  for i, lesson in enumerate(lessons, 1)]})
    print(f"{len(lessons)} lessons{watched} -> {folder / 'report.html'}")
    return 0


def registry_entry(data: dict, item: dict, entry: dict, decision: str, today: str, decided: str | None = None,
                   reason: str = "") -> dict:
    """A lesson or a watched topic as the registry keeps it, with the merge requests `entry` kept for its id."""
    return {"id": item["id"], "title": item["title"], "level": item.get("level"), "at": today, "decided": decided,
            "run": data["collected_at"], "decision": decision, "reason": reason,
            "evidence": evidence_to_keep(data, item, entry)}


def stands(entry: dict, decision: str, run: str) -> bool:
    """Whether a registry entry outranks this run's `decision`: a person's decision over a watch, then the later run."""
    return bool(entry) and (entry["decision"] != "watching", entry.get("run", "")) > (decision != "watching", run)


def cmd_record(args) -> int:
    folder = Path(args.dir)
    data = load_json(folder / "input.json")
    if not (folder / "checked.json").exists() or load_json(folder / "lessons.json") != load_json(folder / "checked.json"):
        sys.exit("coach: lessons.json changed after the report; render it again and ask again")
    topics = load_optional(folder / "checked-watch.json")
    if load_optional(folder / "watch.json") != topics:
        sys.exit("coach: watch.json changed after the report; render it again and ask again")
    lessons = load_json(folder / "checked.json")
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
    registry = load_registry()
    # What this run forgets goes first, so nothing of this run is kept beside it. Render refused a topic from a
    # merge request that old, so nothing this run keeps is forgotten after.
    earlier = registry["lessons"].get(name, [])
    dropped = sorted(entry["id"] for entry in earlier if forgotten(entry, data["collected_at"]))
    kept = {entry["id"]: entry for entry in earlier if entry["id"] not in dropped}
    applied, superseded = [], []
    for number, decision, reason in decided:
        lesson = lessons[int(number) - 1]
        entry = kept.get(lesson["id"], {})
        if stands(entry, decision, data["collected_at"]):
            superseded.append(number)  # a later run's decision on the same lesson stands; watching it is none
            kept[lesson["id"]] = {**entry, "evidence": evidence_to_keep(data, lesson, entry)}  # beside its own
            continue
        applied.append({"number": int(number), "id": lesson["id"], "decision": decision})
        kept[lesson["id"]] = registry_entry(data, lesson, entry, decision, today, decided=decided_at, reason=reason)
    # A watched topic is kept without asking anyone. A decision on its id or a later run's entry stands, and keeps the
    # merge request this run saw it in beside its own: the registry may hold either only since this run read it, and
    # a topic whose id holds a decision is watched under it until its merge requests make two.
    watching = []
    for topic in topics:
        entry = kept.get(topic["id"], {})
        watching.append(topic["id"])
        if stands(entry, "watching", data["collected_at"]):
            kept[topic["id"]] = {**entry, "evidence": evidence_to_keep(data, topic, entry)}
        else:
            kept[topic["id"]] = registry_entry(data, topic, entry, "watching", today)
    registry["lessons"][name] = list(kept.values())
    reviewed = registry["reviewed"].setdefault(name, {})
    for mr in data["mrs"]:
        if reviewed.get(mr["ref"]) != HISTORY:
            reviewed[mr["ref"]] = HISTORY if data["first_run"] else today
    if data["continues"]:
        registry["cursor"][name] = max(registry["cursor"].get(name, ""), data["collected_at"])
    save_json(HOME / "registry.json", registry)
    topics_kept = {key: ids for key, ids in (("watching", watching), ("dropped", dropped)) if ids}
    save_json(folder / "recorded.json", {"applied": applied, "superseded": superseded, **topics_kept})
    taken = [str(a["number"]) for a in applied if a["decision"] == "taken"]
    said = [f"decided later by a newer run: {', '.join(superseded)}"] * bool(superseded)
    said += [f"topics watched: {len(watching)}"] * bool(watching)
    said += [f"forgotten, unseen for {WATCH_DAYS} days: {', '.join(dropped)}"] * bool(dropped)
    print(f"recorded for {name}: {len(applied)} decisions, {len(data['mrs'])} merge requests; to make: "
          f"{', '.join(taken) or 'none'}" + "".join(f"; {part}" for part in said))
    return 0


def cmd_mr(args) -> int:
    server = project_server(load_registry(), args.project)
    gitlab = GitLab(server["code_host"]["url"])
    repo = find_repo(scope(gitlab, server), args.repo)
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
    repos = scope(gitlab, server)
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


def blockquote(words: str, cite: str) -> str:
    """Words quoted, then `cite`, which is HTML already."""
    return f"<blockquote>{esc(words)}<cite>{cite}</cite></blockquote>"


def quote_html(item: dict, otherwise: str) -> str:
    """A merge request as kept_item keeps it, quoted: its words, then its link and who wrote them when, or
    `otherwise` for a merge request cited whole. An item an older registry kept is only its ref."""
    link = f'<a href="{esc(item["url"])}">{esc(item["mr"])}</a>' if item.get("url") else esc(item["mr"])
    who = f"{item['author']} · {item['at'][:10]}" if "note" in item else otherwise
    return blockquote(item.get("quote", ""), f'{link}{" · " * bool(who)}{esc(who)}')


def evidence_html(data: dict, item: dict) -> str:
    if "mr" not in item:
        return blockquote(item.get("quote", ""), esc(item.get("task") or item.get("file")))
    mr = next(mr for mr in data["mrs"] if mr["ref"] == item["mr"])
    return quote_html(kept_item(mr, item.get("note")), mr["state"])


def strip_html(data: dict, cited: set[str], earlier: list[dict]) -> str:
    """Where the lesson's merge requests fell in time, those earlier runs kept for it too (an older registry kept
    them without a date), when there are two or more."""
    finished = {item["mr"]: item["finished"] for item in earlier if item.get("finished")}
    finished |= {mr["ref"]: mr["finished"] for mr in data["mrs"] if mr["ref"] in cited}
    dates = sorted(dt.date.fromisoformat(when[:10]) for when in finished.values())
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


def checked_against(data: dict) -> str:
    """Against how many other projects an `arceus` lesson was checked, counted from what this run read of their
    servers rather than said by the model; checked against none, the lesson keeps its level and the note says so. A
    run collected before `audit` was kept audited when it read the clones, which only a full read does."""
    if not data.get("audit", "clones" in data["server"]):
        return "Запуск без аудита: другие проекты не читались, урок ни с чем не сверен."
    if not data["others"]:
        return "Других проектов в реестре нет: урок ни с чем не сверен."
    down = [name for name, server in data["others"].items() if "unreachable" in server]
    said = f"Других проектов в реестре: {len(data['others'])}, сверен с {len(data['others']) - len(down)}"
    return said + (f"; {'недоступен' if len(down) == 1 else 'недоступны'}: {', '.join(down)}." if down else ".")


def watched_html(data: dict, topics: list[dict]) -> str:
    """The topics this run watches, by title and the one merge request each was seen in; nobody decides on them."""
    links = {mr["ref"]: mr["url"] for mr in data["mrs"]}
    items = "".join(f'<li>{esc(topic["title"])} · <a href="{esc(links[ref])}">{esc(ref)}</a></li>'
                    for topic in topics for ref in [topic["evidence"][0]["mr"]])
    return f'<div class="label">Наблюдаем</div><ul>{items}</ul>' if topics else ""


def report(data: dict, lessons: list[dict], topics: list[dict] | tuple = ()) -> str:
    servers = [(data["project"], data["server"]), *data["others"].items()]
    tiles = [("MR разобрано", len(data["mrs"])),
             ("Уроки для проекта", sum(lesson["level"] == "project" for lesson in lessons)),
             ("Уроки для Arceus", sum(lesson["level"] == "arceus" for lesson in lessons)),
             ("Находки аудита", sum(lesson["kind"] == "audit" for lesson in lessons))]
    first = " · первый запуск, без отметок" if data["first_run"] else ""
    parts = [f"<h1>Coach · {esc(data['project'])}</h1>",
             f'<p class="muted">MR с {esc(data["since"][:10])}{first} · собрано {esc(data["collected_at"][:10])}</p>',
             '<div class="tiles">' + "".join(f'<div class="tile">{t}<b>{n}</b></div>' for t, n in tiles) + "</div>",
             '<div class="servers">' + "".join(
                 f'<div class="server"><b>{esc(name)}</b> <span class="tag {"bad" if "unreachable" in s else "good"}">'
                 f'{"недоступен" if "unreachable" in s else "прочитан"}</span></div>' for name, s in servers) + "</div>"]
    earlier = {entry["id"]: entry for entry in data["earlier_lessons"]}
    for i, lesson in enumerate(lessons, 1):
        entry = earlier.get(lesson["id"], {})
        cited = {item["mr"] for item in lesson["evidence"] if "mr" in item}
        before = [item for item in kept_evidence(entry) if item["mr"] not in cited]  # this run may not read them
        rejected = entry.get("decision") == "rejected"
        back = taken_before(lesson, entry)  # check() holds it by a check
        tags = f'<span class="tag {lesson["level"]}">{LEVEL[lesson["level"]]}</span>'
        tags += '<span class="tag warn">аудит</span>' * (lesson["kind"] == "audit")
        tags += '<span class="tag bad">отклонён ранее</span>' * rejected
        tags += '<span class="tag warn">принят ранее</span>' * back
        notes = [f'Отклонён {entry["at"]}: {entry["reason"] or "без причины"}. Повторился после этого.'] \
            if rejected else []
        if back:
            notes.append(f"Принят {entry['at']}, но повторился: текст правила не удержал, держим проверкой.")
        if lesson["level"] == "arceus":
            notes.append(checked_against(data))
        enforce = f' · {esc(lesson["enforce"])}' if lesson.get("enforce") else ""
        parts += [f'<article class="lesson"><div class="head"><span class="muted">#{i}</span>'
                  f'<h3>{esc(lesson["title"])}</h3>{tags}</div><p>{esc(lesson["what"])}</p>',
                  strip_html(data, cited, before),
                  '<div class="label">Доказательства</div>' + "".join(evidence_html(data, e) for e in lesson["evidence"]),
                  ('<div class="label">Раньше</div>' + "".join(quote_html(item, item.get("finished", "")[:10])
                                                              for item in before)) * bool(before),
                  f'<div class="label">Куда</div><p><code>{esc(lesson["target"])}</code>{enforce}</p>',
                  diff_html(lesson["change"]),
                  "".join(f'<p class="note">{esc(note)}</p>' for note in notes + lesson.get("notes", [])),
                  "</article>"]
    parts.append(watched_html(data, topics))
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
    p.add_argument("--mrs", help="only these merge requests: omnis!190,omnis!191")
    p.add_argument("--since", help="merge requests updated since this ISO date instead of the last run")
    p.add_argument("--no-mrs", action="store_true", help="the audit only")
    p.add_argument("--no-audit", action="store_true", help="the merge requests only")
    p.set_defaults(fn=cmd_collect)
    p = sub.add_parser("render", help="check DIR/lessons.json and DIR/watch.json and write report.html and "
                                      "decisions.json")
    p.add_argument("dir")
    p.set_defaults(fn=cmd_render)
    p = sub.add_parser("record", help="keep the person's decisions, the watched topics and the reviewed merge "
                                      "requests")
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
