# Coach

A Claude Code plugin for whoever runs projects on Arceus, used by hand from a laptop. Every merge request leaves remarks behind, and the same ones come back until a rule changes: in a repository's `CLAUDE.md`, in the project's notes, or in Arceus's own `config/agent-notes.md`. Coach reads a project's merged and closed merge requests and the rules its agent works by, and reports a short list of lessons with their evidence. The person picks; coach opens the merge requests. It changes nothing on a server.

**What it reads.** From the code host: the project's merged and closed merge requests whose title, branch or commits name one of its tickets, every discussion on them whole. From the project's server, over SSH and with the runner's own interpreter and config loader: the code host and group, the bot, the ticket prefix, the project notes and the roles' instructions, the `arceus:agent-notes` block the agent actually reads, which repositories the workspace holds, and the tasks the runner recorded since the last run (why one failed, the question a failed or waiting one last asked, how many review and CI rounds it took). The database is opened read-only. From the other projects' servers: their notes, to check a lesson meant for every project against them. The repositories are copied into coach's cache with only their rule files checked out.

**What it reports.** At most ten lessons, each with quotes and links, where it should change (the project's repositories or project notes, or Arceus for every project), the cheapest way to hold it (a lint rule or test before a sentence), and the change itself. A lesson that cites anything coach did not collect is refused before the report is shown. A lesson for Arceus says how many of the other projects' servers were read to check it, and which could not be; with one project in the registry, or without the audit, it says it was checked against none. Duplicates between Arceus and a project are reported with where the rule belongs, never removed unasked. A lesson rejected before comes back only when it happened again, with the reason it was rejected.

**What it writes, after the person picks.** One merge request per touched repository of the project, one open pull request on Arceus collecting every project's shared lessons, and text for the project notes to paste in the console. Then, if the person confirms, a short mark on each reviewed merge request in the project's language saying what came of it. A project's first run reads its whole history and leaves no marks; an open merge request is never marked, and a mark never mentions the bot.

**Install.** Once per machine, in Claude Code: `/plugin marketplace add <this repository's URL>`, then `/plugin install coach@arceus`. Coach needs `ssh` to each project's server, `git` to the code host, `gh` signed in for the Arceus pull request, and a GitLab token with `api` scope, which coach sends only to an `https` address and never along a redirect. Both halves need it, the audit too: it lists the project's repositories on the code host. The token is `GITLAB_TOKEN`, or on macOS once in the Keychain with `security add-generic-password -s coach-gitlab -a "$USER" -w`; on Linux, which has no Keychain, only `GITLAB_TOKEN`.

**The registry.** `~/.config/coach/registry.json` (or `$COACH_HOME/registry.json`) names the projects by their server and language, and the Arceus checkout shared lessons go into. Coach keeps in the same file what it reviewed, where the next run starts and what was decided on each lesson. A server's `ssh` is what `ssh` takes as its destination: `user@host`, `ssh://user@host:port` when the server listens on another port, or a `Host` alias from `~/.ssh/config`. `user@host:port` is refused: `ssh` would read it as port 22 of a host named `host:port`.

```json
{"arceus": "~/Dev/arceus",
 "projects": {"omnis": {"ssh": "raccoon@omnis-arceus", "language": "en"},
              "acme": {"ssh": "ssh://raccoon@acme-arceus:22834", "language": "en"}}}
```

**Running it.** `/coach omnis` reviews the merge requests since the last run and audits the rules; `/coach omnis !190 !191` reviews those; `/coach review omnis` and `/coach audit omnis` do one half. In a project's chat the name can be left out. The skill's steps and what a lesson must hold are in [coach/skills/coach/SKILL.md](../coach/skills/coach/SKILL.md).

**Tests.** `coach/tests`, run by `verify.sh` with the runner's interpreter: the reading of the server against a real config and database, which merge requests count, the lessons it refuses, the registry, and where a mark may go.
