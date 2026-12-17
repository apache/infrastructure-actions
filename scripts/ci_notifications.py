#!/usr/bin/env python3
#
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
#
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
#
"""Decide whether to post a Slack notification, and build the message.

Two checks share one notification state machine:

``main-failures``
    The latest completed run on ``main`` of every workflow in the
    repository (push, schedule and dispatch runs only). A workflow whose
    latest such run failed is failing.

``capacity``
    The number of entries in ``approved_patterns.yml`` against the
    org-wide limit of 1000. At the warning or critical threshold the
    allow list is "failing" at that level.

Each check compares what is failing now with the state saved by the last
notification (a workflow artifact) and picks one action:

``notify_new``      something new is failing (or the set changed)
``notify_reminder`` the same set is still failing after the reminder interval
``notify_recovery`` nothing is failing any more
``skip``            nothing to say

It writes ``action``, ``payload`` (the Slack message, JSON) and ``state``
(what to save once the message is posted) to ``$GITHUB_OUTPUT``. It never
posts anything itself and needs no Slack credential: the posting job runs
apart from it, in the ``slack-notify`` environment (see .asf.yaml).

The decision logic is kept in pure functions for unit testing; ``main``
reads the GitHub API through ``gh``.

Usage:
    GH_TOKEN=... python3 scripts/ci_notifications.py main-failures --repo OWNER/REPO
    GH_TOKEN=... python3 scripts/ci_notifications.py capacity --repo OWNER/REPO \\
        --patterns-file approved_patterns.yml
"""

from __future__ import annotations

import argparse
import io
import json
import os
import secrets
import subprocess
import sys
import zipfile
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path

ORG_LIMIT = 1000
DEFAULT_WARN = 800
DEFAULT_CRITICAL = 950

MAIN_EVENTS = frozenset({"push", "schedule", "workflow_dispatch"})
FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
# Runs that say nothing about whether main is healthy.
UNINFORMATIVE_CONCLUSIONS = frozenset({"cancelled", "skipped", "neutral", "stale"})

# Slack rejects a section block whose text is longer than 3000 characters.
SECTION_LIMIT = 3000

STATE_FILE = "state.json"

# The workflow that runs each check, and so the only one whose runs may
# save its notification state.
WORKFLOWS = {
    "main-failures": ".github/workflows/notify-main-failures.yml",
    "capacity": ".github/workflows/notify-allowlist-capacity.yml",
}


class GhError(RuntimeError):
    """A ``gh`` call failed."""


# --- gh access -------------------------------------------------------------


def gh_bytes(args: list[str]) -> bytes:
    result = subprocess.run(["gh", *args], capture_output=True, check=False)
    if result.returncode != 0:
        raise GhError(result.stderr.decode(errors="replace").strip())
    return result.stdout


def gh_json(args: list[str]):
    return json.loads(gh_bytes(args) or b"null")


# --- main-failures ---------------------------------------------------------


def latest_main_run(runs: Iterable[Mapping], repo: str) -> Mapping | None:
    """Return the newest run that tells whether ``main`` is healthy.

    ``runs`` is newest first, as the API lists them. Pull request runs are
    left out even when their head branch is called ``main``, and so are runs
    from another repository: a fork's ``main`` is not ours.
    """
    for run in runs:
        if run.get("event") not in MAIN_EVENTS:
            continue
        if run.get("head_branch") != "main":
            continue
        if (run.get("head_repository") or {}).get("full_name") != repo:
            continue
        conclusion = run.get("conclusion")
        if conclusion is None or conclusion in UNINFORMATIVE_CONCLUSIONS:
            continue
        return run
    return None


def failing_workflows(latest: Mapping[str, Mapping | None]) -> list[dict]:
    """The workflows whose latest main run failed, sorted by name."""
    failing = [
        {"name": name, "url": run.get("html_url", ""), "conclusion": run.get("conclusion")}
        for name, run in latest.items()
        if run is not None and run.get("conclusion") in FAILED_CONCLUSIONS
    ]
    return sorted(failing, key=lambda f: f["name"])


def fetch_latest_main_runs(repo: str) -> dict[str, Mapping | None]:
    workflows = gh_json(["api", f"repos/{repo}/actions/workflows?per_page=100"])["workflows"]
    latest: dict[str, Mapping | None] = {}
    for wf in workflows:
        # Leave out disabled workflows and the dynamic ones GitHub runs on
        # its own (Dependabot updates, CodeQL default setup).
        if wf.get("state") != "active" or not wf.get("path", "").startswith(".github/workflows/"):
            continue
        runs = gh_json(
            [
                "api",
                f"repos/{repo}/actions/workflows/{wf['id']}/runs"
                "?branch=main&status=completed&exclude_pull_requests=true&per_page=30",
            ]
        )["workflow_runs"]
        latest[wf["name"]] = latest_main_run(runs, repo)
    return latest


# --- capacity --------------------------------------------------------------


def count_patterns(text: str) -> int:
    """Entries in approved_patterns.yml: one top-level ``- `` line each."""
    return sum(1 for line in text.splitlines() if line.startswith("- "))


def capacity_level(count: int, warn: int, critical: int) -> str:
    if count >= critical:
        return "critical"
    if count >= warn:
        return "warning"
    return "ok"


def capacity_keys(level: str) -> list[str]:
    """What counts as failing for the state machine: the level, if not ok.

    Keyed on the level rather than the count, so the allow list growing by
    one entry is not news; crossing a threshold is.
    """
    return [] if level == "ok" else [level]


# --- state machine ---------------------------------------------------------


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def determine_action(
    current: list[str], prev_state: Mapping | None, now: datetime, reminder_hours: float
) -> str:
    prev = sorted((prev_state or {}).get("failures", []))
    current = sorted(current)
    if not current:
        return "notify_recovery" if prev else "skip"
    if current != prev:
        return "notify_new"
    last = _parse_time((prev_state or {}).get("last_notified"))
    if last is None:
        # The same failures, but no record of telling anyone: tell them.
        return "notify_new" if "last_notified" not in (prev_state or {}) else "notify_reminder"
    if (now - last).total_seconds() >= reminder_hours * 3600:
        return "notify_reminder"
    return "skip"


def new_state(current: list[str], now: datetime) -> dict:
    """The state to save once the notification has been posted."""
    return {"failures": sorted(current), "last_notified": now.isoformat()}


def is_trusted_state_run(run: Mapping, workflow_path: str) -> bool:
    """Whether a run is one of our notification runs on main.

    Pull request runs, a fork's among them, store their artifacts in this
    repository too, and could upload one under the state's name to silence
    notifications. Only a non-PR run of the notification workflow itself, on
    main of this repository, saves state that counts.
    """
    return (
        run.get("path") == workflow_path
        and run.get("event") in MAIN_EVENTS
        and run.get("head_branch") == "main"
        and (run.get("head_repository") or {}).get("id") == (run.get("repository") or {}).get("id")
    )


def read_previous_state(repo: str, artifact_name: str, workflow_path: str) -> dict | None:
    """The state saved by the last posted notification, if any.

    Any problem reading it counts as no state: at worst that repeats a
    notification, which beats missing one.
    """
    try:
        listing = gh_json(
            ["api", "--method", "GET", f"repos/{repo}/actions/artifacts", "-f", f"name={artifact_name}", "-f", "per_page=20"]
        )
        artifact = None
        for candidate in (listing or {}).get("artifacts") or []:
            if candidate.get("expired"):
                continue
            run_id = (candidate.get("workflow_run") or {}).get("id")
            if run_id and is_trusted_state_run(gh_json(["api", f"repos/{repo}/actions/runs/{run_id}"]), workflow_path):
                artifact = candidate
                break
            print(f"::warning::Ignoring state artifact {candidate.get('id')} from untrusted run {run_id}", file=sys.stderr)
        if artifact is None:
            return None
        blob = gh_bytes(["api", f"repos/{repo}/actions/artifacts/{artifact['id']}/zip"])
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            state = json.loads(zf.read(STATE_FILE))
    except (GhError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        print(f"::warning::Could not read previous notification state: {exc}", file=sys.stderr)
        return None
    return state if isinstance(state, dict) else None


# --- Slack payloads --------------------------------------------------------


def escape(text: str) -> str:
    """Escape the characters Slack mrkdwn treats as control sequences."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _payload(fallback: str, body: str) -> dict:
    if len(body) > SECTION_LIMIT:
        body = body[: SECTION_LIMIT - 2].rsplit("\n", 1)[0] + "\n…"
    return {"text": fallback, "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": body}}]}


def main_failures_payload(action: str, failing: list[dict], repo: str, server_url: str) -> dict:
    actions_url = f"{server_url}/{repo}/actions"
    repo_link = f"<{server_url}/{repo}|{escape(repo)}>"
    if action == "notify_recovery":
        fallback = f":white_check_mark: All workflows on main of {repo} pass again"
        return _payload(fallback, f":white_check_mark: All workflows on `main` of {repo_link} pass again.")
    head = "Still failing" if action == "notify_reminder" else "Failing"
    emoji = ":repeat: :rotating_light:" if action == "notify_reminder" else ":rotating_light:"
    names = ", ".join(f["name"] for f in failing)
    fallback = f"{emoji} {head} on main of {repo}: {names}"
    lines = [f"{emoji} {head} on `main` of {repo_link}:"]
    lines += [f"• <{f['url']}|{escape(f['name'])}> ({escape(str(f['conclusion']))})" for f in failing]
    lines.append(f"<{actions_url}|All workflow runs>")
    return _payload(fallback, "\n".join(lines))


def capacity_payload(
    action: str, level: str, count: int, warn: int, critical: int, repo: str, server_url: str
) -> dict:
    patterns_url = f"{server_url}/{repo}/blob/main/approved_patterns.yml"
    usage = f"{count}/{ORG_LIMIT}"
    if action == "notify_recovery":
        fallback = f":white_check_mark: Allow list back under {warn} entries ({usage})"
        body = f":white_check_mark: The <{patterns_url}|allow list> is back under {warn} entries ({usage})."
        return _payload(fallback, body)
    emoji = ":rotating_light:" if level == "critical" else ":warning:"
    threshold = critical if level == "critical" else warn
    still = "Still at" if action == "notify_reminder" else "Reached"
    fallback = f"{emoji} {still} {level} level: allow list has {usage} entries"
    body = (
        f"{emoji} {still} the {level} level ({threshold}) of the org-wide <{patterns_url}|allow list>: "
        f"{usage} entries. GitHub refuses more than {ORG_LIMIT}; time to drop unused or expired refs."
    )
    return _payload(fallback, body)


# --- outputs and CLI -------------------------------------------------------


def write_outputs(path: str | os.PathLike, outputs: Mapping[str, str]) -> None:
    with open(path, "a", encoding="utf-8") as f:
        for key, value in outputs.items():
            delimiter = f"EOF_{secrets.token_hex(8)}"
            f.write(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")


def _decide_and_emit(
    repo: str, artifact: str, workflow_path: str, current: list[str], payload_for, reminder_hours: float
) -> str:
    now = datetime.now(UTC)
    prev = read_previous_state(repo, artifact, workflow_path)
    action = determine_action(current, prev, now, reminder_hours)
    print(f"Previous state: {prev}")
    print(f"Currently failing: {current}")
    print(f"Action: {action}")
    payload = payload_for(action) if action != "skip" else {}
    outputs = {
        "action": action,
        "payload": json.dumps(payload),
        "state": json.dumps(new_state(current, now)),
    }
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        write_outputs(github_output, outputs)
    else:
        print(json.dumps(outputs, indent=2))
    return action


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="check", required=True)
    for name, workflow in WORKFLOWS.items():
        p = sub.add_parser(name)
        p.add_argument("--repo", required=True)
        p.add_argument("--artifact", default=f"slack-state-{name}")
        p.add_argument(
            "--workflow-path", default=workflow, help="The workflow whose runs may save the notification state."
        )
        p.add_argument("--server-url", default=os.environ.get("GITHUB_SERVER_URL", "https://github.com"))
    sub.choices["main-failures"].add_argument("--reminder-hours", type=float, default=24)
    cap = sub.choices["capacity"]
    cap.add_argument("--patterns-file", default="approved_patterns.yml")
    cap.add_argument("--warn", type=int, default=DEFAULT_WARN)
    cap.add_argument("--critical", type=int, default=DEFAULT_CRITICAL)
    cap.add_argument("--reminder-hours", type=float, default=7 * 24)
    args = parser.parse_args(argv)

    if args.check == "main-failures":
        failing = failing_workflows(fetch_latest_main_runs(args.repo))
        current = [f["name"] for f in failing]
        payload_for = lambda action: main_failures_payload(action, failing, args.repo, args.server_url)  # noqa: E731
    else:
        count = count_patterns(Path(args.patterns_file).read_text(encoding="utf-8"))
        level = capacity_level(count, args.warn, args.critical)
        print(f"Approved patterns: {count}/{ORG_LIMIT} (warning {args.warn}, critical {args.critical}): {level}")
        current = capacity_keys(level)
        payload_for = lambda action: capacity_payload(  # noqa: E731
            action, level, count, args.warn, args.critical, args.repo, args.server_url
        )

    _decide_and_emit(args.repo, args.artifact, args.workflow_path, current, payload_for, args.reminder_hours)
    return 0


if __name__ == "__main__":
    sys.exit(main())
