#!/bin/bash
# Everything that proves this repository works, in one command, from its root: the runner's tests and the
# setup script's test. The sandbox (sandbox/) and its live scenarios are not part of it: they are for work on
# the pipeline itself and run by hand, sandbox/sandbox.sh test and sandbox/sandbox.sh live.
# Exits non-zero when a part fails. No model is called.
# --offline leaves out the steps that need the network (the console image's base image and PyPI, the engine's real
# upstream on GitHub): what CI runs on every pull request and merge, so a network hiccup never turns a change red.
set -uo pipefail
cd "$(dirname "$0")"

live=--live
case "${1:-}" in
  "") ;;
  --offline) live= ;;
  *) echo "usage: $0 [--offline]" >&2; exit 2 ;;
esac

fails=0
SKIP=77   # a step that had nothing to check: shown as skipped, never as ok
step() {   # $1=what, then the command
  local what="$1" rc; shift
  printf '\n== %s\n' "$what"
  "$@"; rc=$?
  case "$rc" in
    0) printf 'ok   %s\n' "$what" ;;
    "$SKIP") printf 'skip %s\n' "$what" ;;
    *) printf 'FAIL %s\n' "$what"; fails=$((fails + 1)) ;;
  esac
}

step "runner tests (Mac or wherever this runs)" bash -c 'cd runner && .venv/bin/pytest -q -n auto'
step "assistant tests: the chat, Slack, tickets, memory, attachments and its settings" \
  bash -c 'cd assistant && .venv/bin/python -m pytest -q -n auto'
step "coach: what it collects, the lessons it lets through, the registry, and marks only where allowed" \
  bash -c 'runner/.venv/bin/pytest -q coach/tests'
step "setup: running services are enabled for good, so they come back after a reboot" \
  bash setup/tests/test-autostart.sh
step "setup: the engine is swapped only when no attempt is live, whatever stale records say" \
  bash setup/tests/test-engine-busy.sh
step "setup: claude and codex are only the pinned ones, the sign-ins stay" \
  bash setup/tests/test-agent-tools.sh
step "setup: the agent's Google MCP server is read-only and acts as the service account" \
  bash setup/tests/test-google-mcp.sh
step "setup: the agent's comments server comes with a Google key or a Figma token, and they stay in their files" \
  bash setup/tests/test-comments-mcp.sh
step "setup: the console sees the data folder without its secrets; nginx trusts only the given proxies" \
  bash setup/tests/test-console.sh
step "setup: the install's own packages go into the runner, leave it with the list, and change nothing unset" \
  bash setup/tests/test-extra-packages.sh
step "setup: a package in a folder is built from a clean copy with real setuptools: a removed module is gone" \
  bash setup/tests/test-extra-build.sh
step "setup: the assistant runs as its project's user, never beside the old bot; its tokens' file is 600" \
  bash setup/tests/test-assistant.sh
step "setup: Grafana follows the console's project and never shows another project's history as its own" \
  bash setup/tests/test-observability-project.sh
step "setup: Prometheus, Loki and Alloy are recreated when their config changes, also one changed under them" \
  bash setup/tests/test-observability-reload.sh
if [ -n "$live" ]; then  # the base image and PyPI: the network, so not in --offline
  step "console: the image builds from console/Dockerfile, with the install's own packages, and runs without root, sudo or secrets" \
    bash setup/tests/test-console-image.sh
  step "console: nginx lets into Grafana only whom the console names, as Viewer or Admin" \
    bash setup/tests/test-console-proxy.sh
fi
step "setup: the engine's source survives a rewritten upstream${live:+, the pinned commit installs}" \
  bash setup/tests/test-bulava-source.sh $live

printf '\n'
[ "$fails" = 0 ] && { echo "verify: all passed"; exit 0; }
echo "verify: $fails failed"; exit 1
