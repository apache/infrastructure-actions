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
# dependencies = [
#     "requests>=2.31",
#     "rich>=13.0",
#     "rich-argparse>=1.6",
# ]
# ///

"""
Report which ASF repositories currently have GitHub Actions jobs queued or running.

Answers "who is using the runners right now, and who is waiting" without org-admin
rights: the self-hosted runner endpoints need `admin:org`, but check-run state is
readable by anyone who can read the repo.

Two phases, both GraphQL:

1. Discovery — page through the org's repositories and read the `.github/workflows`
   tree directly, so a repo counts as using Actions only when it really has workflow
   files on its default branch. It is skipped when the org's repo list is already
   stored beside this script; --delete-cached-projects re-discovers and rewrites it.
   --repo-cache keeps a list of its own up to date instead, re-checking what changed.
2. Status — batch the surviving repos into aliased queries (one request covers many
   repos) and count check runs, which map one-to-one onto workflow jobs. A repo with
   more open PRs than the sample size cannot be covered that way, so those — and only
   those — are re-counted exactly over REST. --by-label sends every repo with jobs
   through that pass, because only REST says which runner labels a job asked for.

Progress and diagnostics go to stderr — a live progress bar per phase on a terminal, one
line per step when the output is piped — so stdout stays clean for `--json`.

Usage:
    uv run utils/actions-queue-status.py
    uv run utils/actions-queue-status.py --delete-cached-projects
    uv run utils/actions-queue-status.py --csv /tmp/asf-ci.csv
    uv run utils/actions-queue-status.py --repos-file /tmp/repos.txt --top 40
    uv run utils/actions-queue-status.py --repos-file utils/apache-actions-repos.txt
    uv run utils/actions-queue-status.py --save-repos utils/apache-actions-repos.txt
    uv run utils/actions-queue-status.py --by-label
    uv run utils/actions-queue-status.py --snapshot-dir snapshots
    uv run utils/actions-queue-status.py --verbose
"""

import argparse
import collections
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from rich.console import Console
from contextlib import contextmanager
from typing import Iterator

import requests
from rich.console import Console
from rich.markup import escape
from rich.padding import Padding
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich.table import Table
from rich_argparse import RichHelpFormatter

GITHUB_GRAPHQL_URL = "https://api.github.com/graphql"
GITHUB_REST_URL = "https://api.github.com"

# Run states that still hold — or are still waiting for — a runner. "waiting" and
# "action_required" are approval gates rather than capacity waits, and are counted
# separately so the two are not confused.
ACTIVE_RUN_STATES = {"queued", "in_progress", "waiting", "pending", "requested", "action_required"}
APPROVAL_RUN_STATES = {"waiting", "action_required", "requested", "pending"}

# GitHub answers a query it considers too expensive with a bare 502 rather than a typed
# error, and enforces the points budget per minute as well as per hour — so a burst
# trips it even when the hourly balance looks healthy. Both are worth waiting out.
RATE_LIMITED = ("rate limit", "rate-limit", "RATE_LIMIT", "HTTP 429")
UNREADABLE = "unreadable response"
RETRYABLE = ("502", "503", "504", "timeout", "connection failed", UNREADABLE, *RATE_LIMITED)

# Seconds every worker stays quiet once one of them is rate limited. GitHub asks for at
# least a minute unless it sends Retry-After; the cap keeps an hourly reset from stalling
# the sweep for longer than it is worth.
RATE_LIMIT_PAUSE = 60
RATE_LIMIT_PAUSE_MAX = 300

# Points held back so a sweep never leaves the caller's hourly budget at zero.
BUDGET_FLOOR = 200

# Repos per discovery page. Each node costs a tree lookup and an open-PR count, and at
# 100 the query times out server-side often enough to end a sweep: two consecutive full
# runs died on HTTP 502 — after 200 and 300 repos — with all four retries exhausted.
# The same paging at 50 walked the whole org without a single retry.
DISCOVERY_PAGE_SIZE = 50

# How old a stored list may get before the load says so. A stale list fails silently —
# the sweep reports totals across the repos it was handed, with nothing to show which
# ones it never looked at — so the age is worth a line of its own.
STALE_AFTER_DAYS = 30

# Above this the points balance is shown green, between this and BUDGET_FLOOR yellow, and
# below the floor red. Cosmetic, but an org sweep runs long enough that a glanceable
# signal beats reading the number.
POINTS_HEALTHY = 2000

# Repos per discovery page. Each node costs a tree lookup and an open-PR count, and at
# 100 the query times out server-side often enough to end a sweep: two consecutive full
# runs died on HTTP 502 -- after 200 and 300 repos -- with all four retries exhausted.
# The same paging at 50 walked the whole org without a single retry.
DISCOVERY_PAGE_SIZE = 50

REPO_PAGE_QUERY = """
query($org: String!, $after: String) {
  organization(login: $org) {
    repositories(first: %(page)d, after: $after, orderBy: {field: PUSHED_AT, direction: DESC}) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes {
        name
        isArchived
        isDisabled
        isPrivate
        defaultBranchRef { name }
        pullRequests(states: OPEN) { totalCount }
        workflows: object(expression: "HEAD:.github/workflows") {
          ... on Tree { entries { name } }
        }
      }
    }
  }
  rateLimit { cost remaining resetAt }
}
""" % {"page": DISCOVERY_PAGE_SIZE}

WORKFLOWS_FIELD = (
    'workflows: object(expression: "HEAD:.github/workflows") { ... on Tree { entries { name } } }'
)

# The org's repos with no file or PR lookups, which makes pages of 100 safe. By name, not by
# push: a push partway through would move a repo to a page already read, and lose it.
REPO_INDEX_QUERY = """
query($org: String!, $after: String) {
  organization(login: $org) {
    repositories(first: 100, after: $after, orderBy: {field: NAME, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes { name isArchived isDisabled isPrivate pushedAt defaultBranchRef { name } }
    }
  }
  rateLimit { cost remaining resetAt }
}
"""

STATUS_FRAGMENTS = """
fragment CI on Repository {
  nameWithOwner
  defaultBranchRef { target { ... on Commit { ...Suites } } }
  pullRequests(states: OPEN, first: %(prs)d, orderBy: {field: UPDATED_AT, direction: DESC}) {
    totalCount
    nodes { commits(last: 1) { nodes { commit { ...Suites } } } }
  }
}
fragment Suites on Commit {
  checkSuites(first: %(suites)d) {
    totalCount
    nodes {
      status
      workflowRun { workflow { name } }
      queued:  checkRuns(first: 1, filterBy: {status: QUEUED})      { totalCount }
      running: checkRuns(first: 1, filterBy: {status: IN_PROGRESS}) { totalCount }
    }
  }
}
"""

CSV_HEADER = [
    "repo",
    "queued_jobs",
    "running_jobs",
    "open_prs",
    "runs_awaiting_approval",
    "source",
    "workflows",
]

PMC_CSV_HEADER = [
    "pmc",
    "queued_jobs",
    "running_jobs",
    "repos",
    "repos_total",
    "open_prs",
    "runs_awaiting_approval",
    "source",
    "repositories",
]

LABEL_CSV_HEADER = ["label", "queued_jobs", "running_jobs", "repos", "repositories"]

# Buckets for jobs with no label to report, so the per-label counts still add up to the
# totals: REST listed the job without labels, or the repo's REST re-count failed and only
# its label-less GraphQL sample is left.
NO_LABEL = "(none)"
UNKNOWN_LABEL = "(unknown)"


class Tracker:
    """Progress handle for one phase of the sweep.

    Backed by a live `rich` bar when the reporter draws them, and by a line every
    `log_every` steps when it does not — so a redirected run still shows movement without
    a screenful of escape sequences.
    """

    def __init__(
        self,
        reporter: "Reporter",
        progress: Progress | None,
        task_id: int | None,
        description: str,
        total: int | None,
        log_every: int,
    ):
        self.reporter = reporter
        self.progress = progress
        self.task_id = task_id
        self.description = description
        self.total = total
        self.log_every = max(1, log_every)
        self.completed = 0
        self._lock = threading.Lock()

    def advance(self, step: int = 1, detail: str = "") -> None:
        """Move the bar on by `step`, annotating it with `detail` (points left, counts)."""
        with self._lock:
            self.completed += step
            completed = self.completed
        if self.progress is not None:
            self.progress.update(self.task_id, advance=step, detail=detail)
            return
        if completed % self.log_every and completed != self.total:
            return
        of_total = f"/{self.total}" if self.total else ""
        self.reporter.log(f"  {self.description} {completed}{of_total}  {detail}", "dim")


class Reporter:
    """Single owner of everything the sweep prints: colour, progress bars and counters.

    Bars are drawn only when stderr is a terminal and the run is neither quiet nor
    `--no-color`; everything else degrades to plain lines. All output goes to stderr, so
    `--json` on stdout stays machine-readable whatever the verbosity.
    """

    def __init__(self, console: Console, verbose: bool = False, quiet: bool = False, bars: bool = True):
        self.console = console
        # --quiet wins over --verbose: asking for silence and detail at once means silence.
        self.verbose = verbose and not quiet
        self.quiet = quiet
        self.use_bars = bars and console.is_terminal and not quiet
        self.counters: collections.Counter = collections.Counter()
        self.started = time.monotonic()
        self._lock = threading.Lock()
        self._points = lambda: None
        self._phase_index = 0
        self._phases_planned = 0

    def track_points(self, client: "GraphQLClient") -> None:
        """Let the reporter read the live points balance for its progress annotations."""
        self._points = lambda: client.remaining

    def plan_phases(self, phases: int) -> None:
        """Record how many phases this run intends, so banners can read `Phase 2/3`."""
        self._phases_planned = phases

    def count(self, name: str, amount: int = 1) -> None:
        """Bump a run counter from any worker thread."""
        with self._lock:
            self.counters[name] += amount

    def log(self, message: str, style: str = "") -> None:
        """Print a normal diagnostic line, unless the run is quiet."""
        if not self.quiet:
            self.console.print(message, style=style or None, highlight=False)

    def detail(self, message: str) -> None:
        """Print a per-batch / per-retry / per-repo line — only under --verbose."""
        if self.verbose:
            self.console.print(f"    {message}", style="dim", highlight=False)

    def warn(self, message: str) -> None:
        if not self.quiet:
            self.console.print(f"  ! {message}", style="yellow", highlight=False)

    def error(self, message: str) -> None:
        """Print a failure. Loud enough to survive even --quiet, since the run is ending."""
        self.console.print(f"  x {message}", style="bold red", highlight=False)

    def success(self, message: str) -> None:
        self.log(f"  {message}", "green")

    def points_markup(self) -> str:
        """Render the points balance as a traffic light: green plenty, red nearly spent."""
        remaining = self._points()
        if remaining is None:
            return "[dim]? pts[/]"
        if remaining > POINTS_HEALTHY:
            style = "green"
        elif remaining > BUDGET_FLOOR:
            style = "yellow"
        else:
            style = "bold red"
        return f"[{style}]{remaining} pts[/]"

    def _build_progress(self) -> Progress:
        return Progress(
            SpinnerColumn(style="cyan"),
            TextColumn("[bold cyan]{task.description}[/]"),
            BarColumn(complete_style="cyan", finished_style="green"),
            MofNCompleteColumn(),
            TaskProgressColumn(show_speed=True),
            TextColumn("{task.fields[detail]}"),
            TimeElapsedColumn(),
            TextColumn("[dim]eta[/]"),
            TimeRemainingColumn(),
            console=self.console,
        )

    @contextmanager
    def phase(self, title: str, subtitle: str = "") -> Iterator[None]:
        """Frame one phase: a banner going in, elapsed time and points spent coming out."""
        self._phase_index += 1
        label = f"Phase {self._phase_index}/{self._phases_planned}" if self._phases_planned else "Phase"
        started = time.monotonic()
        before = self._points()
        if not self.quiet:
            banner = f"\n[bold cyan]▸ {label}  {title}[/]"
            self.console.print(banner + (f"  [dim]{subtitle}[/]" if subtitle else ""), highlight=False)
        yield
        after = self._points()
        spent = f", {before - after} points" if before is not None and after is not None else ""
        self.success(f"{title} finished in {time.monotonic() - started:,.1f}s{spent}")

    @contextmanager
    def tracker(self, description: str, total: int | None, log_every: int = 1) -> Iterator[Tracker]:
        """Yield a progress handle for one phase — a live bar, or periodic lines."""
        if not self.use_bars:
            yield Tracker(self, None, None, description, total, log_every)
            return
        progress = self._build_progress()
        with progress:
            task_id = progress.add_task(description, total=total, detail="")
            yield Tracker(self, progress, task_id, description, total, log_every)

    def summary(self, client: "GraphQLClient") -> None:
        """Print the end-of-run accounting: work done, what went wrong, points spent."""
        if self.quiet:
            return
        counters = self.counters
        rows = [
            ("GraphQL queries", counters["graphql_queries"], "cyan"),
            ("GraphQL retries", counters["graphql_retries"], "yellow"),
            ("GraphQL give-ups", counters["graphql_failures"], "red"),
            ("Batches split", counters["batch_splits"], "yellow"),
            ("Repos skipped", counters["repos_skipped"], "yellow"),
            ("REST requests", counters["rest_requests"], "cyan"),
            ("REST retries", counters["rest_retries"], "yellow"),
            ("REST give-ups", counters["rest_failures"], "red"),
            ("Repos re-counted over REST", counters["repos_recounted"], "cyan"),
        ]
        table = Table(
            title="Run diagnostics",
            title_justify="left",
            title_style="bold cyan",
            box=None,
            show_header=False,
            pad_edge=False,
        )
        table.add_column(style="dim")
        table.add_column(justify="right")
        for label, value, style in rows:
            # A zero for a failure counter is the good outcome, so leave it dim rather
            # than painting it with the warning colour the non-zero case earns.
            table.add_row(label, f"[{style if value else 'dim'}]{value}[/]")
        spent = client.points_spent
        table.add_row("GraphQL points spent", f"[cyan]{spent}[/]" if spent is not None else "[dim]?[/]")
        table.add_row("GraphQL points left", self.points_markup())
        table.add_row("Wall time", f"[cyan]{time.monotonic() - self.started:,.1f}s[/]")
        self.console.print(table)


class BudgetExhausted(RuntimeError):
    """Raised when the GraphQL points budget runs too low to keep querying safely."""


class GraphQLClient:
    """Minimal GraphQL client over the `gh` CLI, or `requests` when `--no-gh` is given.

    Tracks the points balance reported by each query. The in-query `rateLimit` block is
    the only trustworthy source: the REST `/rate_limit` endpoint keeps reporting a full
    GraphQL budget while the API is actively rejecting queries as rate limited.
    """

    def __init__(
        self,
        token: str | None = None,
        use_requests: bool = False,
        reporter: Reporter | None = None,
    ):
        self.token = token
        self.use_requests = use_requests
        self.reporter = reporter
        self._lock = threading.Lock()
        self._remaining: int | None = None
        self._first_remaining: int | None = None
        self._quiet_until = 0.0
        if use_requests and not token:
            raise SystemExit(
                "--no-gh requires --github-token, GH_TOKEN, GITHUB_TOKEN or an authenticated gh CLI"
            )
        if not use_requests and not shutil.which("gh"):
            raise SystemExit("gh CLI not found — install it, or use --no-gh with a token")

    @property
    def remaining(self) -> int | None:
        """Return the points balance reported by the most recent successful query."""
        with self._lock:
            return self._remaining

    @property
    def points_spent(self) -> int | None:
        """Points burned since the first query that reported a balance. None if unknown."""
        with self._lock:
            if self._first_remaining is None or self._remaining is None:
                return None
            return self._first_remaining - self._remaining

    def _note_budget(self, payload: dict) -> None:
        limit = (payload.get("data") or {}).get("rateLimit")
        if limit:
            with self._lock:
                self._remaining = limit["remaining"]
                if self._first_remaining is None:
                    self._first_remaining = limit["remaining"]

    def _count(self, name: str, amount: int = 1) -> None:
        if self.reporter:
            self.reporter.count(name, amount)

    def _detail(self, message: str) -> None:
        if self.reporter:
            self.reporter.detail(message)

    def _call_gh(self, query: str, variables: dict) -> tuple[dict | None, str]:
        cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
        for key, value in variables.items():
            cmd.extend(["-f", f"{key}={value}"])
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            return None, (result.stderr or result.stdout).strip()[:200]
        try:
            return json.loads(result.stdout), ""
        except json.JSONDecodeError:
            return None, f"{UNREADABLE}: {result.stdout.strip()[:150]}"

    def _call_requests(self, method: str, url: str, **kwargs) -> tuple[dict | None, str]:
        """Send one request, returning the payload, or None and why there is none."""
        headers = {"Authorization": f"bearer {self.token}", "Accept": "application/json"}
        try:
            response = requests.request(method, url, headers=headers, timeout=60, **kwargs)
        except requests.exceptions.Timeout as exc:
            return None, f"timeout: {exc}"[:200]
        except requests.exceptions.RequestException as exc:
            return None, f"connection failed: {exc}"[:200]
        try:
            payload = response.json()
        except requests.exceptions.JSONDecodeError:
            payload = None
        if response.status_code == 200:
            if payload is None:
                # Seen under load: a 200 whose body is empty or an HTML error page.
                return None, f"HTTP 200, {UNREADABLE}: {response.text[:150]}"
            return payload, ""
        # The message goes first: the raw body can open with a long documentation URL, and
        # cutting that short loses the words that tell a rate limit from a refusal.
        reason = response.text[:150]
        if isinstance(payload, dict) and payload.get("message"):
            reason = f"{payload['message']} ({payload.get('documentation_url')})"
        error = f"HTTP {response.status_code}: {reason}"
        retry_after = response.headers.get("Retry-After", "")
        if retry_after.isdecimal():
            self._go_quiet(int(retry_after))
        return None, error

    def _go_quiet(self, seconds: int) -> None:
        """Hold back every worker's next request: the limit is on the token, not the thread."""
        until = time.monotonic() + min(seconds, RATE_LIMIT_PAUSE_MAX)
        with self._lock:
            self._quiet_until = max(self._quiet_until, until)

    def _wait_while_quiet(self) -> None:
        while True:
            with self._lock:
                left = self._quiet_until - time.monotonic()
            if left <= 0:
                return
            time.sleep(left)

    def _backoff(self, error: str, delay: int) -> int:
        """Return how long to sleep before a retry; a rate limit pauses all workers instead."""
        if not any(marker in error for marker in RATE_LIMITED):
            return delay
        self._go_quiet(RATE_LIMIT_PAUSE)
        return 0

    def query(self, query: str, variables: dict | None = None, attempts: int = 4) -> dict:
        """Run a query, retrying transient failures, and return the payload.

        On give-up the returned dict carries `__error__` instead of raising: callers
        decide whether a failed repo is fatal or merely skipped.
        """
        variables = variables or {}
        error = "no attempt made"
        for attempt in range(attempts):
            self._wait_while_quiet()
            self._count("graphql_queries")
            payload, error = (
                self._call_requests(
                    "POST", GITHUB_GRAPHQL_URL, json={"query": query, "variables": variables}
                )
                if self.use_requests
                else self._call_gh(query, variables)
            )
            if payload is not None and not payload.get("errors"):
                self._note_budget(payload)
                return payload
            if payload is not None and payload.get("errors"):
                error = json.dumps(payload["errors"])[:200]
            if not any(marker in error for marker in RETRYABLE):
                self._detail(f"[yellow]query failed, not retryable:[/] {escape(error)}")
                break
            # 4s, 16s, 64s, so a struggling server gets real time to recover. Worked out
            # even for the last attempt: other workers, and the halves of a split batch,
            # have to sit out a rate limit that this query gives up on.
            delay = self._backoff(error, 4 ** (attempt + 1))
            if attempt == attempts - 1:
                # Nothing follows the last attempt, so sleeping its backoff would only
                # delay the give-up by minutes.
                break
            self._count("graphql_retries")
            self._detail(
                f"[yellow]query attempt {attempt + 1}/{attempts} failed, retrying "
                f"{f'in {delay}s' if delay else 'after the rate-limit pause'}:[/] {escape(error)}"
            )
            time.sleep(delay)
        self._count("graphql_failures")
        return {"__error__": error}

    def rest(self, path: str, attempts: int = 3) -> dict | None:
        """GET a REST endpoint, retrying transient failures. None when it cannot be read."""
        for attempt in range(attempts):
            self._wait_while_quiet()
            self._count("rest_requests")
            if self.use_requests:
                payload, error = self._call_requests("GET", f"{GITHUB_REST_URL}/{path}")
                if payload is not None:
                    return payload
            else:
                result = subprocess.run(
                    ["gh", "api", "--method", "GET", path], capture_output=True, text=True, check=False
                )
                if result.returncode == 0:
                    try:
                        return json.loads(result.stdout)
                    except json.JSONDecodeError:
                        self._count("rest_failures")
                        self._detail(f"[yellow]REST {escape(path)} returned unparseable JSON[/]")
                        return None
                error = (result.stderr or "")[:150]
            if not any(marker in error for marker in RETRYABLE):
                self._count("rest_failures")
                self._detail(f"[yellow]REST {escape(path)} failed:[/] {escape(error)}")
                return None
            delay = self._backoff(error, 5 * (attempt + 1))
            if attempt == attempts - 1:
                break  # As above: no attempt follows, so the backoff would buy nothing.
            self._count("rest_retries")
            self._detail(
                f"[yellow]REST {escape(path)} attempt {attempt + 1}/{attempts} failed, "
                f"retrying {f'in {delay}s' if delay else 'after the rate-limit pause'}:[/] "
                f"{escape(error)}"
            )
            time.sleep(delay)
        self._count("rest_failures")
        return None

    def check_budget(self) -> None:
        """Stop the sweep before it drains the caller's hourly GraphQL allowance."""
        remaining = self.remaining
        if remaining is not None and remaining < BUDGET_FLOOR:
            raise BudgetExhausted(f"stopping with {remaining} GraphQL points left")


def gh_auth_token() -> str | None:
    """Return the token the `gh` CLI is logged in with, or None if it cannot supply one.

    Lets the script work out of the box for anyone already running `gh auth login`, without
    minting a second PAT just to set GH_TOKEN.
    """
    gh = shutil.which("gh")
    if not gh:
        return None
    try:
        result = subprocess.run([gh, "auth", "token"], capture_output=True, text=True, check=True)
    except (subprocess.CalledProcessError, OSError):
        return None
    return result.stdout.strip() or None


def resolve_token(args: argparse.Namespace) -> str | None:
    """Resolve the token: --github-token, then GH_TOKEN / GITHUB_TOKEN, then `gh auth token`."""
    if args.github_token:
        return args.github_token
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(name)
        if value:
            return value
    return gh_auth_token()


def has_workflows(node: dict) -> bool:
    """Report whether the repo's default branch carries at least one workflow file."""
    tree = node.get("workflows")
    if not tree:
        return False
    return any(entry["name"].endswith((".yml", ".yaml")) for entry in tree.get("entries", []))


def report_pr_distribution(reporter: Reporter, open_pr_counts: list[int]) -> None:
    """Show how many repos each candidate --prs value would cover outright.

    The knee of this curve is what --prs should be set to: below it, GraphQL cannot cover
    the repo and REST re-counts it anyway; above it, the sweep pays node cost for PRs that
    almost no repository has.
    """
    if not open_pr_counts or reporter.quiet:
        return
    total = len(open_pr_counts)
    reporter.log("  Open-PR distribution (repos GraphQL could cover outright):", "cyan")
    table = Table(box=None, pad_edge=False)
    table.add_column("--prs", style="dim", justify="right")
    table.add_column("covered", justify="right")
    table.add_column("share", justify="right")
    for threshold in (1, 3, 5, 10, 25, 50):
        covered = sum(1 for count in open_pr_counts if count <= threshold)
        share = covered / total
        # Green once a setting covers most of the org, so the knee of the curve stands out.
        style = "green" if share >= 0.9 else "yellow" if share >= 0.5 else "dim"
        table.add_row(str(threshold), f"{covered} / {total}", f"[{style}]{share:.0%}[/]")
    reporter.console.print(Padding(table, (0, 0, 0, 2), expand=False))


def discover_repos(client: GraphQLClient, reporter: Reporter, org: str, include_archived: bool) -> list[str]:
    """Return every public, non-archived repo in the org that defines workflow files.

    Private repos are always skipped, even though the caller's token may see them: the
    result gets written to a list that is committed to a public repository.
    """
    repos: list[str] = []
    open_pr_counts: list[int] = []
    scanned = 0
    skipped = 0
    cursor = None
    page_number = 0
    with reporter.tracker("Discovery", total=None) as tracker:
        while True:
            variables = {"org": org}
            if cursor:
                variables["after"] = cursor
            payload = client.query(REPO_PAGE_QUERY, variables)
            if "__error__" in payload:
                # Partial discovery silently under-reports the org, which is worse than no
                # answer at all — fail loudly and say how far the paging got.
                reporter.error(f"discovery failed after {scanned} repos (cursor {cursor})")
                raise SystemExit(
                    f"discovery failed after {scanned} repos (cursor {cursor}): {payload['__error__']}"
                )
            page = payload["data"]["organization"]["repositories"]
            page_number += 1
            for node in page["nodes"]:
                scanned += 1
                if node["isPrivate"]:
                    skipped += 1
                    continue
                if node["isDisabled"] or (node["isArchived"] and not include_archived):
                    skipped += 1
                    continue
                if not node.get("defaultBranchRef"):
                    skipped += 1
                    continue
                if has_workflows(node):
                    repos.append(node["name"])
                    open_pr_counts.append((node.get("pullRequests") or {}).get("totalCount", 0))
            tracker.advance(
                len(page["nodes"]),
                detail=f"[cyan]{len(repos)}[/] with workflows · {reporter.points_markup()}",
            )
            reporter.detail(f"page {page_number}: {len(page['nodes'])} repos, cursor {cursor or 'start'}")
            if not page["pageInfo"]["hasNextPage"]:
                break
            cursor = page["pageInfo"]["endCursor"]
    reporter.log(
        f"  {scanned} repos scanned, [bold]{len(repos)}[/] use GitHub Actions "
        f"([dim]{skipped} private, archived, disabled or empty[/])",
        "cyan",
    )
    report_pr_distribution(reporter, open_pr_counts)
    return repos


def build_status_query(org: str, names: list[str], prs: int, suites: int) -> str:
    """Build one aliased query covering every repo in the batch."""
    aliases = "\n".join(
        f'  r{index}: repository(owner: "{org}", name: "{name}") {{ ...CI }}'
        for index, name in enumerate(names)
    )
    budget = "  rateLimit { cost remaining resetAt }"
    fragments = STATUS_FRAGMENTS % {"prs": prs, "suites": suites}
    return f"query {{\n{aliases}\n{budget}\n}}\n{fragments}"


def collect_commits(repo_node: dict) -> list[dict]:
    """Flatten a repo's default-branch head and open-PR heads into a commit list."""
    commits = []
    head = (repo_node.get("defaultBranchRef") or {}).get("target")
    if head:
        commits.append(head)
    for pull_request in (repo_node.get("pullRequests") or {}).get("nodes", []):
        for entry in (pull_request.get("commits") or {}).get("nodes", []):
            if entry.get("commit"):
                commits.append(entry["commit"])
    return commits


def summarize_repo(repo_node: dict) -> dict:
    """Reduce one repo's check suites to queued/running job counts."""
    queued = running = suites_queued = suites_running = 0
    max_suites_on_a_commit = 0
    workflows: dict[str, int] = {}
    for commit in collect_commits(repo_node):
        suite_page = commit.get("checkSuites") or {}
        max_suites_on_a_commit = max(max_suites_on_a_commit, suite_page.get("totalCount", 0))
        for suite in suite_page.get("nodes", []):
            suite_queued = suite["queued"]["totalCount"]
            suite_running = suite["running"]["totalCount"]
            queued += suite_queued
            running += suite_running
            if suite["status"] == "QUEUED":
                suites_queued += 1
            elif suite["status"] == "IN_PROGRESS":
                suites_running += 1
            run = suite.get("workflowRun")
            if run and (suite_queued + suite_running):
                name = run["workflow"]["name"]
                workflows[name] = workflows.get(name, 0) + suite_queued + suite_running
    return {
        "repo": repo_node["nameWithOwner"],
        "queued_jobs": queued,
        "running_jobs": running,
        "suites_queued": suites_queued,
        "suites_in_progress": suites_running,
        "open_prs": (repo_node.get("pullRequests") or {}).get("totalCount", 0),
        "max_suites_on_a_commit": max_suites_on_a_commit,
        "source": "graphql",
        "workflows": workflows,
    }


def run_batch(
    client: GraphQLClient, reporter: Reporter, org: str, names: list[str], prs: int, suites: int
) -> list[dict]:
    """Query one batch, halving it on failure so one heavy repo cannot sink the rest.

    Halving is why the budget has to be checked here and not only by the caller: a batch
    that splits all the way down issues far more queries than the plan accounted for.
    """
    client.check_budget()
    payload = client.query(build_status_query(org, names, prs, suites))
    if "__error__" in payload or not payload.get("data"):
        error = escape(str(payload.get("__error__")))
        if len(names) == 1:
            reporter.count("repos_skipped")
            reporter.warn(f"skipped [bold]{names[0]}[/]: {error}")
            return []
        middle = len(names) // 2
        reporter.count("batch_splits")
        reporter.detail(f"[yellow]batch of {len(names)} failed, splitting in two:[/] {error}")
        return run_batch(client, reporter, org, names[:middle], prs, suites) + run_batch(
            client, reporter, org, names[middle:], prs, suites
        )
    return [
        summarize_repo(node) for key, node in payload["data"].items() if node and key != "rateLimit"
    ]


def printable(text: str) -> str:
    """Replace control characters: a PR author picks its labels, and they reach a terminal."""
    return "".join(char if char.isprintable() else "?" for char in text)


def needs_recount(row: dict, prs: int, suites: int, by_label: bool) -> bool:
    """Report whether a repo's GraphQL sample has to be replaced by a REST re-count.

    The GraphQL pass covered a repo exhaustively only if *both* of its sampling limits
    held: no more open PRs than --prs, and no commit carrying more check suites than
    --suites. Checking only the first is not enough — a repo with a single open PR can
    still have a dozen suites on its head commit, and reading five of them under-counts
    it badly.

    Runner labels exist only in REST, so --by-label also needs every repo that has jobs,
    however well the sample covered it. Idle repos have nothing to split and stay free.
    """
    if row.get("open_prs", 0) > prs or row.get("max_suites_on_a_commit", 0) > suites:
        return True
    return by_label and bool(row["queued_jobs"] or row["running_jobs"])


def recount_over_rest(client: GraphQLClient, reporter: Reporter, org: str, row: dict) -> dict:
    """Re-count one repo exactly over REST, for repos the PR window cannot cover.

    GraphQL caps `pullRequests(first:)` at 100 and the sweep samples far fewer, so a repo
    with more open PRs than the sample size is necessarily under-counted. REST has no
    org-wide equivalent, but per repo it is exact: list the runs that are still active and
    count their jobs.
    """
    name = row["repo"].split("/", 1)[1]
    runs = client.rest(f"repos/{org}/{name}/actions/runs?per_page=100")
    if not runs:
        reporter.count("rest_recount_failures")
        reporter.warn(f"REST re-count of [bold]{escape(name)}[/] failed — keeping the GraphQL sample")
        return row  # Keep the GraphQL sample rather than reporting a repo as idle.
    active = [run for run in runs.get("workflow_runs", []) if run.get("status") in ACTIVE_RUN_STATES]
    queued = running = awaiting_approval = 0
    workflows: dict[str, int] = {}
    labels: dict[str, dict[str, int]] = {}
    for run in active:
        if run["status"] in APPROVAL_RUN_STATES:
            awaiting_approval += 1
        jobs = client.rest(f"repos/{org}/{name}/actions/runs/{run['id']}/jobs?per_page=100&filter=latest")
        if not jobs:
            continue
        for job in jobs.get("jobs", []):
            if job["status"] not in {"queued", "in_progress"}:
                continue
            # The whole set is one bucket: a runner must match every label, and counting
            # the job once per label would count it several times over. Some self-hosted
            # providers (RunsOn, CodeBuild) embed the run id in the label; masking it keeps
            # every run from getting a bucket of its own.
            label = ", ".join(sorted(job.get("labels") or [])) or NO_LABEL
            label = printable(label.replace(str(run["id"]), "*"))
            counts = labels.setdefault(label, {"queued": 0, "running": 0})
            if job["status"] == "in_progress":
                running += 1
                counts["running"] += 1
            else:
                queued += 1
                counts["queued"] += 1
            name_of_run = run.get("name") or "?"
            workflows[name_of_run] = workflows.get(name_of_run, 0) + 1
    reporter.count("repos_recounted")
    reporter.detail(
        f"{escape(name)}: {len(active)} active runs → [cyan]{running}[/] running, "
        f"[cyan]{queued}[/] queued"
        + (f", [yellow]{awaiting_approval}[/] awaiting approval" if awaiting_approval else "")
        + f" (GraphQL sampled {row['running_jobs']} running, {row['queued_jobs']} queued)"
    )
    return {
        **row,
        "queued_jobs": queued,
        "running_jobs": running,
        "runs_awaiting_approval": awaiting_approval,
        "source": "rest",
        "workflows": workflows,
        "labels": labels,
    }


def with_labels(row: dict) -> dict:
    """Return the row with a label split, booking its jobs as unknown if REST gave none."""
    if "labels" in row:
        return row
    counts = {"queued": row["queued_jobs"], "running": row["running_jobs"]}
    return {**row, "labels": {UNKNOWN_LABEL: counts} if any(counts.values()) else {}}


def labels_by_load(labels: dict[str, dict[str, int]]) -> list[tuple[str, dict[str, int]]]:
    """Order a label split by total jobs, heaviest first, then by name."""
    return sorted(labels.items(), key=lambda item: (-sum(item[1].values()), item[0]))


def group_by_label(rows: list[dict]) -> list[dict]:
    """Aggregate per-repo label splits into one row per label set, most queued first."""
    groups: dict[str, dict] = {}
    for row in rows:
        name = row["repo"].split("/")[-1]
        for label, counts in row["labels"].items():
            group = groups.setdefault(
                label, {"label": label, "queued_jobs": 0, "running_jobs": 0, "load": {}}
            )
            group["queued_jobs"] += counts["queued"]
            group["running_jobs"] += counts["running"]
            group["load"][name] = counts
    for group in groups.values():
        # Heaviest first, so the repos holding a label up survive the table's truncation.
        group["repos"] = [name for name, _ in labels_by_load(group.pop("load"))]
    return sorted(
        groups.values(), key=lambda row: (-row["queued_jobs"], -row["running_jobs"], row["label"])
    )


def pmc_of(repo: str) -> str:
    """Return the PMC a repository name belongs to: the text before the first hyphen.

    The same rule actions-audit.py's --pmc filter uses, so the two scripts agree on what
    `spark` covers. It is a naming convention rather than authoritative ownership -- an
    `incubator-` repo groups under `incubator`, not under the podling's eventual PMC --
    but every ASF repo is named this way, and it needs no network call to apply.
    """
    return repo.split("/")[-1].split("-", 1)[0]


def group_by_pmc(rows: list[dict], population: list[str] | None = None) -> list[dict]:
    """Aggregate per-repo summaries into one row per PMC.

    `population` is every repo the sweep covered, active or not. It is what makes the
    active count mean something: four busy repos is a different picture for a PMC of
    four than for a PMC of forty-seven. Without it a PMC's total is just its active
    repos, which is what a caller with no wider list can honestly say.
    """
    totals: dict[str, int] = collections.Counter(pmc_of(name) for name in population or [])
    groups: dict[str, dict] = {}
    for row in rows:
        name = row["repo"].split("/")[-1]
        group = groups.setdefault(
            pmc_of(name),
            {
                "pmc": pmc_of(name),
                "queued_jobs": 0,
                "running_jobs": 0,
                "open_prs": 0,
                "runs_awaiting_approval": 0,
                "repos": [],
                "sources": set(),
            },
        )
        group["queued_jobs"] += row["queued_jobs"]
        group["running_jobs"] += row["running_jobs"]
        group["open_prs"] += row.get("open_prs", 0) or 0
        group["runs_awaiting_approval"] += row.get("runs_awaiting_approval", 0) or 0
        group["repos"].append(name)
        group["sources"].add(row.get("source", "graphql"))
        if "labels" in row:
            merged = group.setdefault("labels", {})
            for label, counts in row["labels"].items():
                total = merged.setdefault(label, {"queued": 0, "running": 0})
                total["queued"] += counts["queued"]
                total["running"] += counts["running"]
    for group in groups.values():
        group["repos"].sort()
        # A repo with jobs is by definition part of its PMC's estate, so the count can
        # never be smaller than what was found active -- even if the population somehow
        # did not list it.
        group["repos_total"] = max(totals.get(group["pmc"], 0), len(group["repos"]))
        # A PMC counted partly each way is neither: say so rather than pick a winner.
        group["source"] = group["sources"].pop() if len(group["sources"]) == 1 else "mixed"
        del group["sources"]
    return list(groups.values())


def csv_path(base: str, ordering: str) -> str:
    """Derive the per-ordering CSV filename from the --csv argument."""
    stem, dot, extension = base.rpartition(".")
    return f"{stem}-{ordering}{dot}{extension}" if dot else f"{base}-{ordering}"


def csv_row(row: dict) -> list:
    """Flatten one repo summary into CSV cells."""
    workflows = "; ".join(f"{name}={count}" for name, count in sorted(row["workflows"].items()))
    return [
        row["repo"],
        row["queued_jobs"],
        row["running_jobs"],
        row.get("open_prs", 0),
        row.get("runs_awaiting_approval", ""),
        row.get("source", "graphql"),
        workflows,
    ]


def pmc_csv_row(row: dict) -> list:
    """Flatten one PMC summary into CSV cells."""
    return [
        row["pmc"],
        row["queued_jobs"],
        row["running_jobs"],
        len(row["repos"]),
        row["repos_total"],
        row["open_prs"],
        row["runs_awaiting_approval"],
        row["source"],
        "; ".join(row["repos"]),
    ]


def csv_text(text: str) -> str:
    """Quote text a spreadsheet would otherwise run as a formula."""
    return f"'{text}" if text.startswith(("=", "+", "-", "@")) else text


def labels_cell(row: dict) -> str:
    """Flatten a label split into one CSV cell of `label=queued/running` entries."""
    return "; ".join(
        f"{label}={counts['queued']}/{counts['running']}"
        for label, counts in labels_by_load(row["labels"])
    )


ASF_HEADER = """\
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
"""


def default_repos_file(org: str) -> Path:
    """Path of the repo list stored beside this script for an organisation.

    Naming the file after the org is what keeps the default honest: a sweep of another
    org finds no file of its own and discovers, rather than answering from apache's.
    """
    return Path(__file__).with_name(f"{org}-actions-repos.txt")


def display_path(path: str | Path) -> str:
    """Render a path the way the caller would type it: relative to the working directory."""
    try:
        return str(Path(path).relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def read_repos_file(path: str | Path) -> list[str]:
    """Read a repo list, ignoring the '#' header that lets the file be committed."""
    with open(path) as handle:
        return [
            line.strip() for line in handle if line.strip() and not line.lstrip().startswith("#")
        ]


def write_repos_file(path: str | Path, org: str, repos: list[str]) -> None:
    """Write a discovered repo list, with the header that lets it be committed.

    The list is worth keeping under version control — discovery is the slowest and
    most rate-limit-hungry phase of a sweep — so the file carries the ASF header RAT
    expects and records when it was generated, since it goes stale as repos appear,
    are archived, or adopt Actions.

    Names are sorted rather than left in discovery's push order, which reshuffles on
    every run: a refresh should diff as the repos that joined and left, nothing else.
    """
    with open(path, "w") as handle:
        handle.write(ASF_HEADER)
        handle.write(
            f"#\n"
            f"# Repositories in the {org} organisation that define GitHub Actions workflows.\n"
            f"# {len(repos)} repos, discovered {time.strftime('%Y-%m-%d', time.gmtime())} (UTC).\n"
            f"#\n"
            f"# Generated by:  uv run utils/actions-queue-status.py --delete-cached-projects\n"
            f"# Read by default, and by --repos-file. Refresh it periodically — a stale list\n"
            f"# silently omits repos that have since adopted Actions.\n"
            f"#\n"
        )
        handle.write("\n".join(sorted(repos)) + "\n")


def repos_file_age_days(path: Path) -> int | None:
    """Days since the list was discovered, per its header, or None if it records no date."""
    with open(path) as handle:
        for line in handle:
            if not line.lstrip().startswith("#"):
                return None
            found = re.search(r"discovered (\d{4}-\d{2}-\d{2})", line)
            if found:
                return (datetime.now(timezone.utc).date() - date.fromisoformat(found.group(1))).days
    return None


def stored_repos_file(reporter: "Reporter", args: argparse.Namespace) -> Path | None:
    """Return the stored repo list this run should read, or None to discover afresh."""
    path = default_repos_file(args.org)
    if not path.exists():
        return None
    if args.delete_cached_projects:
        reporter.warn(f"Rediscovering {args.org} and rewriting {path.name}")
        return None
    if args.include_archived:
        # The stored list was discovered without archived repos, so it cannot answer
        # --include-archived — discovering is the only way to honour the flag.
        reporter.warn(f"{path.name} holds no archived repos — discovering afresh")
        return None
    return path


def write_csv(
    reporter: Reporter,
    path: str,
    rows: list[dict],
    totals: dict,
    by_pmc: bool = False,
    by_label: bool = False,
) -> None:
    """Write one ordering of the snapshot as CSV."""
    with open(path, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow((PMC_CSV_HEADER if by_pmc else CSV_HEADER) + (["labels"] if by_label else []))
        for row in rows:
            cells = pmc_csv_row(row) if by_pmc else csv_row(row)
            writer.writerow(cells + ([csv_text(labels_cell(row))] if by_label else []))
        total_row = ["TOTAL", totals["queued_jobs"], totals["running_jobs"]]
        if by_pmc:
            total_row += [
                totals["repos_active"],
                totals["repos_with_actions"],
                "",
                "",
                "",
                f"pmcs={totals['pmcs_active']}",
            ]
        else:
            total_row += ["", "", "", f"repos={totals['repos_active']}"]
        writer.writerow(total_row + ([""] if by_label else []))
    reporter.success(f"Wrote {path} ({len(rows)} rows)")


# Bump when the cache's fields change: an older file is then rebuilt, not misread.
REPO_CACHE_SCHEMA_VERSION = 1
# A cache this fresh is used as it is; an older one is brought up to date.
REPO_CACHE_REFRESH_AFTER = timedelta(hours=24)
# Updates should never drift, but checking every repo again now and then costs little and
# puts a bound on how long any mistake can last.
REPO_CACHE_REBUILD_AFTER = timedelta(days=30)
WORKFLOW_CHECK_BATCH_SIZE = 50


def read_repo_cache(reporter: "Reporter", path: Path, org: str) -> dict | None:
    """Return the cache at `path`, or None when there is none this version can use."""
    try:
        cache = json.loads(path.read_text())
        if cache["schema_version"] != REPO_CACHE_SCHEMA_VERSION or cache["org"] != org:
            raise ValueError("written for another org or version")
        cache["complete"] = bool(cache["complete"])
        cache["built_at"] = datetime.fromisoformat(cache["built_at"])
        cache["refreshed_at"] = datetime.fromisoformat(cache["refreshed_at"])
        if not all({"pushed_at", "branch", "uses_actions"} <= set(e) for e in cache["repos"].values()):
            raise ValueError("incomplete entries")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        reporter.warn(f"Ignoring the repo cache {escape(display_path(path))}: {escape(str(exc))}")
        return None
    return cache


def write_repo_cache(path: Path, cache: dict) -> None:
    """Write the cache in one step, so that an interrupted run leaves the old one intact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stamps = {name: cache[name].isoformat(timespec="seconds") for name in ("built_at", "refreshed_at")}
    partial = path.with_name(path.name + ".tmp")
    partial.write_text(json.dumps({**cache, **stamps}, separators=(",", ":"), sort_keys=True))
    partial.replace(path)


def index_repos(client: GraphQLClient, reporter: Reporter, org: str) -> dict[str, dict] | None:
    """Return every public, active repo with its last push and default branch.

    Reading no files keeps this far lighter than discovery. None if any page fails: a
    partial index would read as repos having left the org.
    """
    index: dict[str, dict] = {}
    cursor = None
    with reporter.tracker("Index", total=None, log_every=500) as tracker:
        while True:
            variables = {"org": org, **({"after": cursor} if cursor else {})}
            payload = client.query(REPO_INDEX_QUERY, variables)
            if "__error__" in payload:
                reporter.warn(f"could not list the repos of {org}: {escape(payload['__error__'])}")
                return None
            page = payload["data"]["organization"]["repositories"]
            for node in page["nodes"]:
                hidden = node["isPrivate"] or node["isDisabled"] or node["isArchived"]
                if node["defaultBranchRef"] and not hidden:
                    index[node["name"]] = {
                        "pushed_at": node["pushedAt"],
                        "branch": node["defaultBranchRef"]["name"],
                    }
            tracker.advance(len(page["nodes"]), detail=reporter.points_markup())
            if not page["pageInfo"]["hasNextPage"]:
                return index
            cursor = page["pageInfo"]["endCursor"]


def check_workflows(client: GraphQLClient, reporter: Reporter, org: str, names: list[str]) -> dict[str, bool]:
    """Report which of the named repos have workflow files, leaving out any that failed."""
    found: dict[str, bool] = {}
    with reporter.tracker("Check", total=len(names), log_every=500) as tracker:
        for start in range(0, len(names), WORKFLOW_CHECK_BATCH_SIZE):
            batch = names[start : start + WORKFLOW_CHECK_BATCH_SIZE]
            aliases = "\n".join(
                f'  r{number}: repository(owner: "{org}", name: "{name}") {{ {WORKFLOWS_FIELD} }}'
                for number, name in enumerate(batch)
            )
            payload = client.query(f"query {{\n{aliases}\n  rateLimit {{ cost remaining resetAt }}\n}}")
            if "__error__" in payload:
                reporter.warn(f"workflow check of {len(batch)} repos failed: {escape(payload['__error__'])}")
            else:
                for number, name in enumerate(batch):
                    found[name] = has_workflows(payload["data"][f"r{number}"] or {})
            tracker.advance(len(batch), detail=reporter.points_markup())
    return found


def update_repo_cache(
    client: GraphQLClient, reporter: Reporter, org: str, old: dict | None, now: datetime, rebuild: bool
) -> dict | None:
    """Bring the cache up to date, reading workflows only where the answer can have changed.

    Workflow files change only with a push, or when another branch becomes the default. So
    an entry stands while both match, and every other case needs no rule of its own: new,
    renamed and unarchived repos have no entry and are checked, while deleted, archived and
    private ones are missing from the index and drop out. None if the org cannot be listed.
    """
    index = index_repos(client, reporter, org)
    if index is None:
        return None
    known = old["repos"] if old else {}

    def unchanged(name: str) -> bool:
        entry = known.get(name)
        return bool(entry) and all(entry[key] == index[name][key] for key in ("pushed_at", "branch"))

    to_check = {name for name in index if rebuild or not unchanged(name)}
    found = check_workflows(client, reporter, org, sorted(to_check))
    repos = {}
    for name, state in index.items():
        if name in found:
            repos[name] = {**state, "uses_actions": found[name]}
        elif name in known:
            repos[name] = known[name]
            if name in to_check:
                # Its check failed: keep the old answer, but let no push time match it, so
                # that the next run checks it again.
                repos[name] = {**known[name], "pushed_at": None}
    failed = len(to_check) - len(found)
    if failed:
        reporter.warn(f"{failed} repos could not be checked — the next run tries again")
    before = {name for name, entry in known.items() if entry["uses_actions"]}
    after = {name for name, entry in repos.items() if entry["uses_actions"]}
    reporter.log(
        f"  {len(index)} active repos, {len(to_check)} checked, [bold]{len(after)}[/] use GitHub "
        f"Actions ([dim]{len(after - before)} joined, {len(before - after)} left[/])",
        "cyan",
    )
    return {
        "schema_version": REPO_CACHE_SCHEMA_VERSION,
        "org": org,
        "built_at": now if rebuild else old["built_at"],
        "refreshed_at": now,
        # False brings the next update forward instead of leaving the gaps for a day.
        "complete": not failed,
        "repos": repos,
    }


def cached_repos(
    client: GraphQLClient, reporter: Reporter, org: str, path: Path, now: datetime
) -> tuple[list[str], int] | None:
    """Return the repos using Actions per the cache, updated when due, and its age in days.

    None when there is no cache to trust, for the caller to fall back: none could be built, or
    the first build has gaps with no older answers to fill them.
    """
    cache = read_repo_cache(reporter, path, org)
    rebuild = cache is None or now - cache["built_at"] >= REPO_CACHE_REBUILD_AFTER
    if rebuild or not cache["complete"] or now - cache["refreshed_at"] >= REPO_CACHE_REFRESH_AFTER:
        with reporter.phase("Repo cache", "full rebuild" if rebuild else "checking what changed"):
            updated = update_repo_cache(client, reporter, org, cache, now, rebuild)
        if updated:
            write_repo_cache(path, updated)
            if cache is None and not updated["complete"]:
                return None
            cache = updated
        elif cache:
            reporter.warn("Keeping the repo cache as it was")
    if cache is None:
        return None
    repos = sorted(name for name, entry in cache["repos"].items() if entry["uses_actions"])
    return (repos, (now - cache["refreshed_at"]).days) if repos else None


SNAPSHOT_SCHEMA_VERSION = 1


def snapshot_name(org: str, captured: datetime) -> str:
    """File name of one raw snapshot: the org, then the UTC capture time.

    ISO 8601 with the colons swapped for hyphens — artifact uploads and some filesystems
    refuse colons — so the names still sort chronologically as plain strings.
    """
    return f"{org}-actions-queue-{captured.astimezone(timezone.utc):%Y-%m-%dT%H-%M-%SZ}.json"


def write_snapshot(reporter: Reporter, directory: str | Path, captured: datetime, payload: dict) -> Path:
    """Write one sweep's raw data as JSON, for analysis across many snapshots.

    Compact rather than indented: a scheduled job keeps hundreds of these, and they are
    read by scripts, not people.
    """
    path = Path(directory) / snapshot_name(payload["org"], captured)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, separators=(",", ":")) + "\n")
    reporter.success(f"Wrote snapshot {display_path(path)} ({len(payload['repos'])} repos)")
    return path


def write_label_csv(reporter: Reporter, path: str, rows: list[dict], totals: dict) -> None:
    """Write the per-label split as CSV."""
    with open(path, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(LABEL_CSV_HEADER)
        for row in rows:
            writer.writerow(
                [
                    csv_text(row["label"]),
                    row["queued_jobs"],
                    row["running_jobs"],
                    len(row["repos"]),
                    "; ".join(row["repos"]),
                ]
            )
        writer.writerow(
            [
                "TOTAL",
                totals["queued_jobs"],
                totals["running_jobs"],
                totals["repos_active"],
                f"labels={len(rows)}",
            ]
        )
    reporter.success(f"Wrote {path} ({len(rows)} rows)")


def render_label_table(reporter: Reporter, rows: list[dict], top: int, totals: dict) -> None:
    """Print the per-label split as a rich table."""
    table = Table(title="Split by RUNNER label", title_justify="left", title_style="bold")
    table.add_column("Runner label", style="bold")
    table.add_column("Queued", justify="right", style="yellow")
    table.add_column("Running", justify="right", style="green")
    table.add_column("Repos", justify="right")
    table.add_column("Heaviest repositories", style="dim")
    for row in rows[:top]:
        table.add_row(
            escape(row["label"]),
            str(row["queued_jobs"]),
            str(row["running_jobs"]),
            str(len(row["repos"])),
            escape(", ".join(row["repos"])[:50]),
        )
    table.add_section()
    table.add_row(
        "[bold]TOTAL[/]",
        f"[bold]{totals['queued_jobs']}[/]",
        f"[bold]{totals['running_jobs']}[/]",
        f"[bold]{totals['repos_active']}[/]",
        f"[dim]{len(rows)} label{'' if len(rows) == 1 else 's'}[/]",
    )
    if len(rows) > top:
        table.caption = f"showing top {top} of {len(rows)} labels — raise --top for more"
        table.caption_justify = "left"
    reporter.console.print(table)


def render_table(
    reporter: Reporter,
    title: str,
    rows: list[dict],
    top: int,
    totals: dict,
    by_pmc: bool = False,
    by_label: bool = False,
) -> None:
    """Print one ordering of the snapshot as a rich table."""
    table = Table(title=title, title_justify="left", title_style="bold")
    table.add_column("PMC" if by_pmc else "Repository", style="bold")
    table.add_column("Queued", justify="right", style="yellow")
    table.add_column("Running", justify="right", style="green")
    if by_pmc:
        # Which API counted a row is a per-repo fact that a PMC of several repos can only
        # blur, so the grouped table spends the column on the repo count instead. The CSV
        # still carries it, as "mixed" where the repos disagree.
        table.add_column("Repos", justify="right")
        table.add_column("Labels (queued/running)" if by_label else "Repositories", style="dim")
    else:
        # The source column says how the row was counted: an exact REST re-count reads
        # differently from a GraphQL sample, so it is worth colouring the two apart.
        table.add_column("Source")
        table.add_column("Labels (queued/running)" if by_label else "Workflows", style="dim")
    for row in rows[:top]:
        # Left whole rather than cut at 50 characters: a dropped label would read as a
        # label with no jobs.
        split = escape(labels_cell(row)) if by_label else ""
        if by_pmc:
            table.add_row(
                row["pmc"],
                str(row["queued_jobs"]),
                str(row["running_jobs"]),
                f"{len(row['repos'])} / {row['repos_total']}",
                split or escape(", ".join(row["repos"])[:50]),
            )
            continue
        workflows = ", ".join(sorted(row["workflows"])) or "-"
        source = row.get("source", "graphql")
        table.add_row(
            row["repo"],
            str(row["queued_jobs"]),
            str(row["running_jobs"]),
            f"[cyan]{source}[/]" if source == "rest" else f"[dim]{source}[/]",
            split or escape(workflows[:50]),
        )
    # The org-wide total is printed once above the tables, which has scrolled away by the
    # time a long table has been read — so each table closes with it. When the table is
    # truncated the visible rows are subtotalled too, since what --top leaves out is the
    # question the total otherwise raises.
    table.add_section()
    if len(rows) > top:
        table.add_row(
            f"[dim]shown (top {top})[/]",
            f"[dim]{sum(row['queued_jobs'] for row in rows[:top])}[/]",
            f"[dim]{sum(row['running_jobs'] for row in rows[:top])}[/]",
            "",
            "",
        )
    active = totals["pmcs_active"] if by_pmc else totals["repos_active"]
    unit = "PMC" if by_pmc else "repo"
    table.add_row(
        "[bold]TOTAL[/]",
        f"[bold]{totals['queued_jobs']}[/]",
        f"[bold]{totals['running_jobs']}[/]",
        f"[bold]{totals['repos_active']} / {totals['repos_with_actions']}[/]" if by_pmc else "",
        f"[dim]{active} {unit}{'' if active == 1 else 's'}[/]",
    )
    if len(rows) > top:
        table.caption = (
            f"showing top {top} of {len(rows)} active {unit}s — raise --top for more"
        )
        table.caption_justify = "left"
    reporter.console.print(table)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        formatter_class=RichHelpFormatter,
        description="Report repos with GitHub Actions jobs queued or running right now.",
        epilog=(
            "Repos the GraphQL sample cannot cover — more open PRs than --prs, or more "
            "check suites on a commit than --suites — are re-counted exactly over REST, so "
            "the totals are not a sample. Remaining caveat: neither API attributes a job to a "
            "runner, so a job held by a concurrency group cannot be told apart from one "
            "waiting for capacity — runs blocked on approval are reported separately in "
            "runs_awaiting_approval. Use the REST runner endpoints (admin:org) for true "
            "runner state."
        ),
    )
    parser.add_argument("--org", default="apache", help="organisation to sweep (default: apache)")
    # GitHub caps the work one query may do, whatever its points cost. At 20 a sweep
    # had dozens of batches fail with RESOURCE_LIMITS_EXCEEDED, to be split and sent again:
    # wasted load on top of the rate limits. At 10 the same repos went through first time.
    parser.add_argument("--batch-size", type=int, default=10, help="repos per GraphQL query")
    # GraphQL's node cost climbs sharply with this: measured over the ~1250 apache repos
    # with workflows, a sweep costs ~250 points at 3, ~2700 at 5 and ~21000 at 10, against
    # a 5000/hour budget. Raising it only buys coverage of quiet repos, and those cost one
    # cheap REST call each — so the low value is both cheaper and no less accurate.
    parser.add_argument("--prs", type=int, default=3, help="open PRs sampled per repo")
    parser.add_argument("--suites", type=int, default=5, help="check suites read per commit")
    # Three is about the most this survives: GitHub enforces a per-minute points cap as
    # well as the hourly one, and six workers tripped it partway through an org sweep.
    parser.add_argument("--workers", type=int, default=3, help="batched queries in flight")
    parser.add_argument("--top", type=int, default=25, help="rows shown per table")
    parser.add_argument(
        "--by-pmc",
        action="store_true",
        help="group rows by PMC: the repo name's prefix before the first hyphen",
    )
    parser.add_argument(
        "--by-label",
        action="store_true",
        help="also split jobs by the runner labels they request (ubuntu-latest, ubuntu-slim, ...); "
        "re-counts every repo with jobs over REST",
    )
    parser.add_argument("--include-archived", action="store_true", help="include archived repos")
    parser.add_argument(
        "--repos-file",
        help="skip discovery; newline-separated repo names, '#' lines ignored",
    )
    parser.add_argument("--save-repos", help="write the discovered repo list here")
    parser.add_argument(
        "--delete-cached-projects",
        action="store_true",
        help="ignore the stored repo list, discover afresh, and rewrite it",
    )
    parser.add_argument(
        "--repo-cache",
        metavar="PATH",
        help="keep the repo list in this file instead of reading the stored one: built on first "
        "use, then updated daily by checking only the repos that changed",
    )
    parser.add_argument("--csv", metavar="PATH", help="write both orderings as CSV next to PATH")
    parser.add_argument("--json", action="store_true", help="print JSON instead of tables")
    parser.add_argument(
        "--snapshot-dir",
        metavar="DIR",
        help="also write the raw sweep — every repo, idle ones included — as "
        "DIR/<org>-actions-queue-<UTC time>.json, for analysis across runs",
    )
    parser.add_argument(
        "--github-token",
        help="GitHub token (default: GH_TOKEN / GITHUB_TOKEN, then `gh auth token`)",
    )
    parser.add_argument("--no-gh", action="store_true", help="use requests instead of the gh CLI")
    parser.add_argument(
        "--no-rest-fallback",
        action="store_true",
        help="skip the exact REST re-count for repos the GraphQL sample could not cover",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="add per-batch, per-retry and per-repo diagnostics to the progress output",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="suppress progress and diagnostics; print only the result (overrides --verbose)",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="disable colour and progress bars (NO_COLOR in the environment does the same)",
    )
    args = parser.parse_args()
    # Both of these would let --delete-cached-projects claim a refresh it did not do, or
    # do one that leaves the stored list describing something other than what it says.
    if args.delete_cached_projects and args.repos_file:
        parser.error("--delete-cached-projects contradicts --repos-file: nothing would be rewritten")
    if args.delete_cached_projects and args.include_archived:
        parser.error(
            "--delete-cached-projects contradicts --include-archived: the stored list holds "
            "no archived repos, and the default sweep reads it as if none exist"
        )
    for flag in ("repos_file", "include_archived", "delete_cached_projects", "save_repos"):
        if args.repo_cache and getattr(args, flag):
            parser.error(f"--repo-cache contradicts --{flag.replace('_', '-')}")
    if args.by_label and args.no_rest_fallback:
        parser.error("--by-label contradicts --no-rest-fallback: only REST reports runner labels")
    return args


def main() -> int:
    args = parse_args()
    # The snapshot's moment is when the sweep started: it takes minutes, and the busy
    # repos are counted in its first batches.
    captured = datetime.now(timezone.utc)
    # rich drops colour on NO_COLOR by itself, but not the bars — and a bar redrawing in
    # monochrome is exactly what someone setting NO_COLOR is trying to avoid.
    plain = args.no_color or bool(os.environ.get("NO_COLOR"))
    console = Console(stderr=True, no_color=plain)
    reporter = Reporter(console, verbose=args.verbose, quiet=args.quiet, bars=not plain)
    # Discovery is skipped when a repo list is supplied, and the REST pass only runs when
    # the GraphQL sample turned out partial — so the phase count reflects this run's plan.
    reporter.plan_phases((0 if args.repos_file else 1) + 1 + (0 if args.no_rest_fallback else 1))
    client = GraphQLClient(token=resolve_token(args), use_requests=args.no_gh, reporter=reporter)
    reporter.track_points(client)
    reporter.log(
        f"Sweeping [bold]{args.org}[/] via {'requests' if args.no_gh else 'the gh CLI'} "
        f"([dim]--prs {args.prs} --suites {args.suites} --batch-size {args.batch_size} "
        f"--workers {args.workers}[/])",
        "cyan",
    )

    cached = None
    if args.repo_cache:
        cached = cached_repos(client, reporter, args.org, Path(args.repo_cache), captured)
        if not cached:
            reporter.warn("No usable repo cache — falling back to the stored list or discovery")
    stored = None if args.repos_file or cached else stored_repos_file(reporter, args)
    list_source, age = "discovery", None
    if cached:
        list_source = "cache"
        repos, age = cached
        reporter.log(f"Loaded [bold]{len(repos)}[/] repos from the repo cache", "cyan")
    elif args.repos_file or stored:
        source = args.repos_file or stored
        list_source = display_path(source)
        repos = read_repos_file(source)
        reporter.log(f"Loaded [bold]{len(repos)}[/] repos from {escape(list_source)}", "cyan")
        age = repos_file_age_days(Path(source))
        if age is not None and age > STALE_AFTER_DAYS:
            reporter.warn(
                f"That list was discovered {age} days ago — repos that have adopted "
                f"Actions since are missing from this sweep. Refresh it with "
                f"--delete-cached-projects."
            )
        elif age is not None:
            reporter.detail(f"Discovered {age} days ago — --delete-cached-projects refreshes it.")
    else:
        with reporter.phase("Discovery", f"org {args.org}, reading .github/workflows per repo"):
            repos = discover_repos(client, reporter, args.org, args.include_archived)
        if args.delete_cached_projects:
            # Rewritten only once discovery has succeeded: a sweep that dies partway
            # through should cost the caller time, not the list they already had.
            stored_path = default_repos_file(args.org)
            write_repos_file(stored_path, args.org, repos)
            reporter.success(f"Wrote {display_path(stored_path)} ({len(repos)} repos)")
        if args.save_repos:
            write_repos_file(args.save_repos, args.org, repos)
            reporter.success(f"Wrote {args.save_repos} ({len(repos)} repos)")

    batches = [repos[index : index + args.batch_size] for index in range(0, len(repos), args.batch_size)]

    results: list[dict] = []
    truncated = False
    with reporter.phase("Status", f"{len(batches)} queries of up to {args.batch_size} repos"):
        with reporter.tracker("Status", total=len(batches), log_every=10) as tracker:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = [
                    pool.submit(run_batch, client, reporter, args.org, batch, args.prs, args.suites)
                    for batch in batches
                ]
                for done, future in enumerate(futures, start=1):
                    try:
                        results.extend(future.result())
                    except BudgetExhausted as exhausted:
                        truncated = True
                        for pending in futures:
                            pending.cancel()
                        reporter.warn(f"{exhausted} — reporting {done - 1} completed batches")
                        break
                    tracker.advance(detail=reporter.points_markup())

    incomplete = [
        row for row in results if needs_recount(row, args.prs, args.suites, args.by_label)
    ]
    if incomplete and not args.no_rest_fallback:
        subtitle = (
            f"{len(incomplete)} repos with more than {args.prs} open PRs or more than "
            f"{args.suites} check suites on a commit"
            + (", or with jobs to split by label" if args.by_label else "")
        )
        with reporter.phase("REST re-count", subtitle):
            exact_by_repo = {}
            with reporter.tracker("REST", total=len(incomplete), log_every=10) as tracker:

                def recount(item: dict) -> dict:
                    row = recount_over_rest(client, reporter, args.org, item)
                    tracker.advance(detail=f"[bold]{escape(row['repo'])}[/]")
                    return row

                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    for row in pool.map(recount, incomplete):
                        exact_by_repo[row["repo"]] = row
            results = [exact_by_repo.get(row["repo"], row) for row in results]
    elif incomplete:
        reporter.warn(
            f"{len(incomplete)} repos are only sampled (--no-rest-fallback): counts are a lower bound"
        )
    elif not args.no_rest_fallback:
        # Says why the planned REST phase never appeared: the sample covered everything.
        reporter.log("  No REST re-count needed — the GraphQL sample covered every repo", "green")

    if args.by_label:
        results = [with_labels(row) for row in results]
    else:
        # Only the re-counted rows carry a split, so without the flag it would be partial.
        for row in results:
            row.pop("labels", None)

    active = [row for row in results if row["queued_jobs"] or row["running_jobs"]]
    grouped = group_by_pmc(active, repos)
    if args.by_pmc:
        key = "pmc"
        rows = grouped
    else:
        key = "repo"
        rows = active
    by_running = sorted(rows, key=lambda row: (-row["running_jobs"], -row["queued_jobs"], row[key]))
    by_queued = sorted(rows, key=lambda row: (-row["queued_jobs"], -row["running_jobs"], row[key]))
    by_label = group_by_label(active) if args.by_label else []
    totals = {
        "org": args.org,
        "repos_with_actions": len(results),
        "repos_active": len(active),
        "pmcs_active": len(grouped),
        "queued_jobs": sum(row["queued_jobs"] for row in results),
        "running_jobs": sum(row["running_jobs"] for row in results),
        "truncated": truncated,
    }

    if args.snapshot_dir:
        write_snapshot(
            reporter,
            args.snapshot_dir,
            captured,
            {
                "schema_version": SNAPSHOT_SCHEMA_VERSION,
                "captured_at": captured.isoformat(timespec="seconds"),
                "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "org": args.org,
                "parameters": {
                    "prs": args.prs,
                    "suites": args.suites,
                    "batch_size": args.batch_size,
                    "workers": args.workers,
                    "by_label": args.by_label,
                    "rest_fallback": not args.no_rest_fallback,
                    "include_archived": args.include_archived,
                },
                # Which repos the sweep was asked about, so a later reader can spot a
                # stale stored list instead of reading its gaps as idle repos.
                "repo_list": {"source": list_source, "repos": len(repos), "age_days": age},
                "totals": totals,
                # repos_skipped, batch_splits, repos_recounted: how complete this run was.
                "counters": dict(reporter.counters),
                "graphql_points_spent": client.points_spent,
                "repos": sorted(results, key=lambda row: row["repo"]),
                **({"by_label": by_label} if args.by_label else {}),
            },
        )

    if args.json:
        reporter.summary(client)
        payload = {"totals": totals, "by_running": by_running, "by_queued": by_queued}
        if args.by_label:
            payload["by_label"] = by_label
        print(json.dumps(payload, indent=2))
        return 0

    reporter.summary(client)
    console.print(
        f"\n[bold]{args.org}[/]: [green]{totals['running_jobs']}[/] jobs running, "
        f"[yellow]{totals['queued_jobs']}[/] queued across {totals['repos_active']} of "
        f"{totals['repos_with_actions']} repos with Actions"
        + (f" in {totals['pmcs_active']} PMCs" if args.by_pmc else ""),
        highlight=False,
    )
    if truncated:
        console.print("[bold yellow]Counts are partial: the run stopped on the points budget.[/]")
    render_table(reporter, "Sorted by RUNNING jobs", by_running, args.top, totals, args.by_pmc, args.by_label)
    render_table(reporter, "Sorted by QUEUED jobs", by_queued, args.top, totals, args.by_pmc, args.by_label)
    if args.by_label:
        render_label_table(reporter, by_label, args.top, totals)

    if args.csv:
        write_csv(
            reporter, csv_path(args.csv, "by-running"), by_running, totals, args.by_pmc, args.by_label
        )
        write_csv(
            reporter, csv_path(args.csv, "by-queued"), by_queued, totals, args.by_pmc, args.by_label
        )
        if args.by_label:
            write_label_csv(reporter, csv_path(args.csv, "by-label"), by_label, totals)
    return 0


if __name__ == "__main__":
    sys.exit(main())
