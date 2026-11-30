# Arceus

Arceus runs AI coding agents on a server instead of a developer's laptop. A person tags a ticket in the issue tracker; an agent (Claude Code, reviewed by Codex) does the work on its own branch in the project's repositories on the code host; a merge request with exactly the commit Codex reviewed comes back for people to merge.

The issue tracker and the code host are interfaces, and so is advisory triage's register. YouTrack, GitLab and a folder of OSV files ship; another tracker, host or register is a module of its own ([docs/integrations.md](docs/integrations.md)).

## How it fits together

```
issue tracker ──tag "agent"──▶ runner ──dispatch / worker-send──▶ Bulava ──▶ Claude Code (writes, commits)
 (YouTrack)                     │  ▲                                  └──▶ Codex (reviews)
   ▲                            │  │
   │ comments, state            │  └── task show: state, verdict, reviewed commits
   └────────────────────────────┤
                                └──push reviewed commit, open MR──▶ code host ──▶ CI, people merge
                                                                    (GitLab)
runner + Bulava events ──▶ Loki ─┐
runner metrics, VM ──▶ Prometheus ┴──▶ Grafana
```

- **Runner** (`runner/`, Python, a systemd service). The deterministic bridge: it takes tickets tagged `agent` by someone on the project's allowlist, prepares the repositories, starts the task in Bulava, and once Codex has passed the work pushes exactly the reviewed commit, opens the merge request and moves the ticket to Code Review. Review comments that mention the bot (or, with the optional classifier below, any meant for it), red CI and conflicts go back to the agent until the MRs are merged. It also screens every text before the agent sees it and cleans up what finished tasks left behind. State is in SQLite; every external step can be repeated after a crash without doing anything twice. How a ticket travels: [docs/task-lifecycle.md](docs/task-lifecycle.md).
- **Bulava** ([Stepanokdev/bulava](https://github.com/Stepanokdev/bulava) at a pinned commit, `BULAVA_REF` in [setup/setup.conf.example](setup/setup.conf.example); `engine/SERVER.md` is the contract). The engine that runs the agent: a Claude Code session in tmux, Codex as the only reviewer ([docs/reviews.md](docs/reviews.md)), the task record that outlives sessions, usage limits, the server profile that keeps the agent away from credentials.
- **Setup** (`setup/`). One idempotent script that prepares the VM; `--check` reports what is not done without changing anything. [setup/README.md](setup/README.md) is the operator's guide.
- **Observability** (`observability/`). Grafana with Prometheus and Loki on the VM.
- **Console** (`console/`, `runner/src/arceus_runner/console`). One web address with a sign-in and roles, instead of SSH tunnels: [docs/console.md](docs/console.md).
- **Coach** (`coach/`). A Claude Code plugin for whoever runs the projects: lessons from their merge requests and an audit of the agent's rules, turned into merge requests a person picks: [docs/coach.md](docs/coach.md).

Tickets do not say which repository to change. The session starts in a workspace folder with every repository of the project's group; the agent works out which ones the ticket needs, and merge requests are opened only where it changed something.

## Status

Working on Ubuntu 24.04 and 26.04 (x86_64), the two releases `setup.sh` accepts, and checked against a real YouTrack project and GitLab group:

- setup, sign-in with the usual `/login` of Claude and Codex, `arceus-runner check` and `doctor`;
- ticket → branches → Bulava → Codex verdict → push of the reviewed commit → MR → Code Review, with questions and answers, failures explained on the ticket, research tickets answered on the ticket, and recovery after a crash or a reboot;
- the loop after the MR: review threads, red pipelines, conflicts and ticket comments go back to the agent; fixes go to the same MR, each thread gets its own answer, the task is done when all its MRs are merged;
- the Slack channel of the project, Grafana dashboards, cleanup between tasks.

Optional, off by default:

- **Code review on request** (`review_agent`): `/review` on a ticket in Code Review reviews its MRs against the ticket, approves through a second GitLab account when the review, CI and the commit all agree, and sends what has to change back to the agent. Also reviews MRs people wrote. [docs/reviews.md](docs/reviews.md#code-review-on-request).
- **Testing the platform** (`qa`): on command or a schedule, the agent tests the whole platform in a browser by an instructions file kept on the server and writes a report with steps, screenshots and the suspected cause in the code. [docs/qa.md](docs/qa.md).
- **Architecture reviews** (`architect`): on command or a weekly schedule, the agent reads what changed since the last review and how it fits with the rest: features that clash, code written to look busy, tests that prove little, modules worth deepening, drift from the team's rules. Codex checks each finding before the report goes out; a person accepts the risk or marks a false positive on the report's page, and the next review is told. [docs/architect.md](docs/architect.md).
- **Advisory triage** (`secops`): on command or a schedule, the SecOps agent reads the code against the open security advisories of a register and gives a verdict per advisory and repository (affected, fixed, not affected, needs review) with evidence checked against the code; the runner sends the verdicts to the register when `post` is on. Built in: a folder of OSV records, with the verdicts written as an OpenVEX document; a company's own register is a module of its own. The web console shows the runs and their reports; a run is started on the server or by the schedule. [docs/secops.md](docs/secops.md).
- **Comments meant for the agent** (`relevance`): TypeSafe's Jev, a hosted classifier, reads the comments people write on the task's merge requests, and on its ticket in Code Review or under the agent's question, and keeps from the agent only those it is sure are not for it. A merge request note then needs no mention of the bot, and "Ann, the MR is ready" on the ticket starts no round, though it comes along, as context, with the next comment that goes to the agent; the comments it reads go to TypeSafe, in the US ([docs/security.md](docs/security.md#the-relevance-classifier)). [docs/task-lifecycle.md](docs/task-lifecycle.md#comments-meant-for-the-agent).

Not there yet: the agent pushing its own branch (Bulava's server profile refuses `git push` inside a run, so the runner pushes the reviewed commit), an outbound traffic allowlist, an alert when the runner itself is down, and the metrics that need MR history.

## Repository

| Path | What |
|---|---|
| [`runner/`](runner) | the runner: `arceus-runner` with `check`, `doctor`, `probe-bulava`, `cleanup`, `rebind`, `qa`, `arch`, `secops`, `console`, `assistant`, `slack-test` and `run`; tests in `runner/tests` |
| [`assistant/`](assistant) | the project's assistant in Slack and the web chat ([docs/assistant.md](docs/assistant.md)), tests in `assistant/tests` |
| [`setup/`](setup) | `setup.sh`, `setup.conf.example` and checks; **[setup/README.md](setup/README.md) is the operator's guide** |
| [`docs/`](docs) | how the parts work: the [task lifecycle](docs/task-lifecycle.md), [reviews](docs/reviews.md), [testing the platform](docs/qa.md), [architecture reviews](docs/architect.md), [advisory triage](docs/secops.md), [cleanup](docs/cleanup.md), the [security screen](docs/security.md), [what the agent is told](docs/agent-instructions.md), [trackers, code hosts and advisory registers](docs/integrations.md) |
| [`config/`](config) | example `config.yaml`, `secrets.env`, `bulava.env`, project notes and the background agents' instructions; `agent-notes.md`, the agent's server rules |
| [`observability/`](observability) | Docker Compose stack and the generator of the Grafana dashboards |
| [`console/`](console) | the web console's image and Docker Compose project (the code is `runner/src/arceus_runner/console`) |
| `sandbox/` | local only, git-ignored: the server in a Docker container on a Mac, for the tests that need no model and the review cycles with the real Claude and Codex; `sandbox/README.md` beside it says how |

Running the tests locally:

```bash
# each from the repository's root
(cd runner && uv venv && uv pip install -e '.[test,console]' && .venv/bin/pytest -q -n auto)
(cd assistant && uv venv && uv pip install -e ../runner -e '.[test]' && .venv/bin/python -m pytest -q -n auto)
(cd runner && ARCEUS_REAL_ENGINE=/opt/bulava/engine .venv/bin/pytest -q -n 4 tests/test_real_engine.py tests/test_real_gate.py)   # with Bulava installed
```

`./verify.sh` from the root runs the runner's tests, the assistant's tests and the setup script's tests; no model is called. `./verify.sh --offline` leaves out three steps that need the network: building the console image (its base image and PyPI), the console proxy test, and installing the pinned engine commit from GitHub. The build test of the install's own packages (`setup/tests/test-extra-build.sh`) still runs and asks PyPI for setuptools; without PyPI it says so and is skipped. The offline run is what GitHub Actions runs on every pull request and every push to `main`, on Python 3.12 and 3.13 ([.github/workflows/tests.yml](.github/workflows/tests.yml)). Tests that need the installed engine, Docker or a real model skip there and say why. The sandbox's scenarios are run by hand (`sandbox/sandbox.sh test`, `sandbox/sandbox.sh live`).

## Licence

**FSL-1.1-ALv2**: the Functional Source License with an Apache 2.0 future grant. See
[LICENSE](LICENSE).

In plain words: read it, change it, run it, use it inside your company, teach and research with
it. What you may not do is sell a competing product or service built on it. Two years after each
version is published, that version becomes available under Apache 2.0 as well, and the restriction
no longer applies to it.

The licence covers Arceus's own code. Bulava is not part of this repository: `setup.sh` fetches it
from `BULAVA_SOURCE`, and it comes under its own licence, FSL-1.1-ALv2 as well.
