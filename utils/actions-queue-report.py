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
Report trends across the snapshots that actions-queue-status.py --snapshot-dir writes.

Three steps, kept apart so that each can change alone:

1. Collect — merge new snapshots into a compact history file. In CI both come from the
   workflow's own artifacts; the history outlives the snapshots, which expire in a month.
2. Measure — turn the history into points: a time, and a value per PMC, repo or runner.
3. Render — draw the sections listed in actions-queue-report.toml as Markdown with Mermaid
   charts, for a job summary.

Usage:
    uv run utils/actions-queue-report.py --offline --snapshot-dir snapshots
    uv run utils/actions-queue-report.py --history history.json --output report.md
"""

import argparse
import collections
import importlib.util
import io
import json
import os
import re
import statistics
import sys
import tomllib
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from rich.console import Console

HISTORY_SCHEMA_VERSION = 1
SNAPSHOT_SCHEMA_VERSION = 1
SNAPSHOT_ARTIFACT = "actions-queue-snapshot"
HISTORY_ARTIFACT = "actions-queue-history"

# Days whose workflow runs are counted per report. Normally one, yesterday, is missing; more
# only after an outage, and then the rest follow with the next reports.
RUN_COUNT_DAYS = 3
# GitHub reports no more than this many runs for one query, without saying that it stopped.
RUN_COUNT_CAP = 2500

WINDOWS = {"day": ("24 hours", 1), "week": ("7 days", 7), "month": ("30 days", 30)}
SLOT_HOURS = 3  # How often snapshots are taken, so the finest step worth showing.


def slot(hour: int) -> str:
    """Name the slot of the day an hour falls in, such as 09-12."""
    start = hour // SLOT_HOURS * SLOT_HOURS
    return f"{start:02}-{start + SLOT_HOURS:02}"


@dataclass(frozen=True)
class Period:
    name_of: Callable[[datetime], str]  # Names the period a moment falls in; has to sort by time.
    shown: int  # How many of the latest ones to show.
    header: str
    per: str
    tick: Callable[[str], str] = str  # Shortens a name to fit under a bar; has to stay unique.


PERIODS = {
    "hour": Period(
        lambda at: f"{at:%Y-%m-%d} {slot(at.hour)}",
        48 // SLOT_HOURS,
        "Hours (UTC)",
        f"{SLOT_HOURS} hours (day/hour)",
        tick=lambda name: f"{name[8:10]}/{name[11:13]}",
    ),
    "day": Period(lambda at: f"{at:%Y-%m-%d}", 14, "Day", "day", tick=lambda name: name[5:]),
    "week": Period(lambda at: f"{at:%G-W%V}", 12, "Week", "week", tick=lambda name: name[5:]),
    "month": Period(lambda at: f"{at:%Y-%m}", 12, "Month", "month"),
}
METRICS = {"queued_jobs": "queued jobs", "running_jobs": "running jobs", "runs": "runs started per day"}
SPARKS = "▁▂▃▄▅▆▇█"


def load_status_module():
    """Import actions-queue-status.py, whose hyphenated name rules out a plain import.

    Sharing its client keeps the rate-limit handling in one place, and sharing `pmc_of`
    keeps the two scripts agreeing on what belongs to a PMC.
    """
    path = Path(__file__).with_name("actions-queue-status.py")
    spec = importlib.util.spec_from_file_location("actions_queue_status", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


status = load_status_module()


# --- Collect ---------------------------------------------------------------------------


def empty_history() -> dict:
    return {"schema_version": HISTORY_SCHEMA_VERSION, "snapshots": {}, "runs": {}}


def compact(snapshot: dict) -> dict:
    """Reduce a snapshot to what the report needs: a row per repo and runner with jobs."""
    if snapshot["schema_version"] != SNAPSHOT_SCHEMA_VERSION:
        raise ValueError(f"unknown snapshot schema {snapshot['schema_version']}")
    rows = []
    for repo in snapshot["repos"]:
        unsplit = {"queued": repo["queued_jobs"], "running": repo["running_jobs"]}
        for label, count in (repo.get("labels") or {status.UNKNOWN_LABEL: unsplit}).items():
            if count["queued"] or count["running"]:
                rows.append([repo["repo"].split("/")[-1], label, count["queued"], count["running"]])
    return {
        "repos": snapshot["totals"]["repos_with_actions"],
        "skipped": snapshot["counters"].get("repos_skipped", 0),
        "truncated": snapshot["totals"]["truncated"],
        "rows": rows,
    }


def add_snapshot(history: dict, snapshot: dict) -> None:
    # Keyed by capture time, so that merging the same snapshot twice changes nothing.
    history["snapshots"][snapshot["captured_at"]] = compact(snapshot)


def prune(history: dict, now: datetime, days: int) -> None:
    oldest = now - timedelta(days=days)
    history["snapshots"] = {
        at: kept for at, kept in history["snapshots"].items() if datetime.fromisoformat(at) >= oldest
    }
    history["runs"] = {
        day: kept for day, kept in history["runs"].items() if date.fromisoformat(day) >= oldest.date()
    }


class CollectError(RuntimeError):
    """Something could not be read, so a history written now would have lost data."""


class Collector:
    """Reads the workflow's artifacts and run counts from one repository's Actions API."""

    def __init__(self, client, repo: str, token: str, branch: str = "main"):
        self.client = client
        self.repo = repo
        self.token = token
        self.branch = branch

    def _rest(self, path: str) -> dict:
        payload = self.client.rest(path)
        if payload is None:
            raise CollectError(f"cannot read {path}")
        return payload

    def artifacts(self, name: str) -> list[dict]:
        """Return the unexpired artifacts of that name from the trusted branch, newest first.

        A fork's pull request can upload an artifact under any name, so only those of runs
        on this repository's own branch count.
        """
        found, page = [], 1
        while True:
            batch = self._rest(f"repos/{self.repo}/actions/artifacts?name={name}&per_page=100&page={page}")
            for artifact in batch["artifacts"]:
                run = artifact.get("workflow_run") or {}
                own = run.get("head_repository_id") == run.get("repository_id") is not None
                if own and run.get("head_branch") == self.branch and not artifact["expired"]:
                    found.append(artifact)
            if len(batch["artifacts"]) < 100:
                return sorted(found, key=lambda artifact: artifact["created_at"], reverse=True)
            page += 1

    def read(self, artifact: dict) -> list[dict]:
        """Return the JSON documents inside an artifact."""
        try:
            response = requests.get(
                artifact["archive_download_url"],
                headers={"Authorization": f"bearer {self.token}"},
                timeout=60,
            )
            response.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                return [json.loads(archive.read(name)) for name in archive.namelist() if name.endswith(".json")]
        except (requests.exceptions.RequestException, zipfile.BadZipFile, ValueError) as exc:
            raise CollectError(f"cannot read artifact {artifact['id']}: {exc}") from exc

    def history(self) -> dict:
        """Return the latest stored history, or an empty one if none was ever stored."""
        stored = self.artifacts(HISTORY_ARTIFACT)
        if not stored:
            return empty_history()
        (history,) = self.read(stored[0])
        if history["schema_version"] != HISTORY_SCHEMA_VERSION:
            raise CollectError(f"unknown history schema {history['schema_version']}")
        return history

    def add_new_snapshots(self, history: dict) -> int:
        """Merge the snapshots whose runs the history does not know yet."""
        seen = set(history.setdefault("artifacts", []))
        available = self.artifacts(SNAPSHOT_ARTIFACT)
        new = [artifact for artifact in available if artifact["id"] not in seen]
        for artifact in new:
            for snapshot in self.read(artifact):
                add_snapshot(history, snapshot)
        # Expired artifacts are dropped from the list: they can no longer come back.
        history["artifacts"] = [artifact["id"] for artifact in available]
        return len(new)

    def count_runs(self, repo: str, start: datetime, end: datetime) -> int | None:
        """Count the runs created from `start` up to, but not including, `end`."""
        span = f"{start:%Y-%m-%dT%H:%M:%SZ}..{end - timedelta(seconds=1):%Y-%m-%dT%H:%M:%SZ}"
        found = self.client.rest(f"repos/{repo}/actions/runs?created={span}&per_page=1")
        if not found:
            return None
        if found["total_count"] < RUN_COUNT_CAP or end - start <= timedelta(minutes=1):
            return found["total_count"]
        middle = start + (end - start) / 2
        halves = self.count_runs(repo, start, middle), self.count_runs(repo, middle, end)
        return None if None in halves else sum(halves)

    def add_run_counts(self, history: dict, org: str, now: datetime) -> None:
        """Count the workflow runs started on recent finished days, for repos seen busy then.

        Asking about every repo would cost over a thousand requests a day. One that had no
        job in any of a day's snapshots is not what fills the queue.
        """
        busy: dict[str, set[str]] = collections.defaultdict(set)
        for at, snapshot in history["snapshots"].items():
            busy[at[:10]].update(row[0] for row in snapshot["rows"])
        today = f"{now:%Y-%m-%d}"
        missing = sorted((day for day in busy if day < today and day not in history["runs"]), reverse=True)
        for day in missing[:RUN_COUNT_DAYS]:
            start = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
            counts = {
                repo: self.count_runs(f"{org}/{repo}", start, start + timedelta(days=1))
                for repo in sorted(busy[day])
            }
            # A repo that could not be read, a deleted one say, is left out.
            history["runs"][day] = {repo: count for repo, count in counts.items() if count}


# --- Measure ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Point:
    """One observation: a snapshot, or a day for metrics counted per day."""

    at: datetime
    partial: bool
    values: Counter

    @property
    def total(self) -> int:
        return sum(self.values.values())


class Data:
    """Answers "this metric, split by that" from a history, as points in time order."""

    def __init__(self, history: dict, pools: dict[str, str], now: datetime):
        self.history = history
        self.now = now
        self.pools = [(name, re.compile(pattern)) for name, pattern in pools.items()]
        self.dimensions: dict[str, Callable[[str, str], str]] = {
            "pmc": lambda repo, label: status.pmc_of(repo),
            "repo": lambda repo, label: repo,
            "label": lambda repo, label: label,
            "pool": lambda repo, label: self.pool_of(label),
        }

    def pool_of(self, label: str) -> str:
        return next((name for name, pattern in self.pools if pattern.search(label)), "other")

    def points(self, metric: str, by: str = "repo") -> list[Point]:
        key = self.dimensions[by]
        points = []
        if metric == "runs":
            for day, counts in self.history["runs"].items():
                values: Counter = Counter()
                for repo, count in counts.items():
                    values[key(repo, "")] += count
                # The end of the day, so that yesterday is within the last 24 hours.
                end = datetime.fromisoformat(day).replace(tzinfo=timezone.utc) + timedelta(days=1, seconds=-1)
                points.append(Point(end, False, values))
        else:
            column = {"queued_jobs": 2, "running_jobs": 3}[metric]
            for at, snapshot in self.history["snapshots"].items():
                values = Counter()
                for row in snapshot["rows"]:
                    values[key(row[0], row[1])] += row[column]
                partial = bool(snapshot["skipped"] or snapshot["truncated"])
                points.append(Point(datetime.fromisoformat(at), partial, +values))
        return sorted(points, key=lambda point: point.at)

    def window(self, points: list[Point], window: str) -> list[Point]:
        start = self.now - timedelta(days=WINDOWS[window][1])
        return [point for point in points if point.at > start]

    def windows(self, points: list[Point], windows: list[str]) -> Iterable[tuple[str, list[Point]]]:
        """Yield each window's points, leaving out empty ones and repeats.

        While the history is short, the last 30 days hold nothing the last 7 did not.
        """
        shown: list[list[Point]] = []
        for window in windows:
            recent = self.window(points, window)
            if recent and recent not in shown:
                shown.append(recent)
                yield window, recent


def representative(points: list[Point]) -> tuple[list[Point], bool]:
    """Return the points to average, and whether partial ones are among them.

    A partial snapshot under-counts, so it drags an average down. But the few complete ones
    of a period would stand for hours they never saw, so they must be at least half of it.
    """
    complete = [point for point in points if not point.partial]
    if len(complete) * 2 >= len(points):
        return complete, False
    return points, True


def mean(points: list[Point], key: str | None = None) -> float:
    if not points:
        return 0.0
    return statistics.fmean(point.total if key is None else point.values[key] for point in points)


def leading(points: list[Point], top: int) -> dict[str, float]:
    """Return the highest averages by key, highest first."""
    averages = {key: mean(points, key) for key in {key for point in points for key in point.values}}
    return {key: averages[key] for key in sorted(averages, key=lambda key: (-averages[key], key))[:top]}


def peak(points: list[Point], key: str | None = None) -> tuple[int, datetime | None]:
    """Return the highest value and when. Partial points count: they are a lower bound."""
    best = max(points, key=lambda p: p.total if key is None else p.values[key], default=None)
    if best is None:
        return 0, None
    return (best.total if key is None else best.values[key]), best.at


def by_period(points: list[Point], period: str) -> dict[str, list[Point]]:
    """Group points into the latest periods of that length, oldest first."""
    groups: dict[str, list[Point]] = {}
    for point in points:
        groups.setdefault(PERIODS[period].name_of(point.at), []).append(point)
    return dict(list(groups.items())[-PERIODS[period].shown :])


# --- Render: Markdown and Mermaid -------------------------------------------------------


def number(value: float) -> str:
    return f"{value:,.0f}" if value >= 10 or value == int(value) else f"{value:.1f}"


def percent(part: float, whole: float) -> str:
    return f"{part / whole:.0%}" if whole else "–"


def when(at: datetime | None) -> str:
    return f"{at:%a %d %b %H:%M}" if at else "–"


def text(value: str) -> str:
    """Make a name safe in Markdown: pull request authors choose the runner labels."""
    clean = "".join(char if char.isprintable() else "?" for char in value)
    if len(clean) > 60:
        clean = clean[:59] + "…"
    return "`" + clean.replace("`", "'").replace("|", "¦") + "`"


def table(headers: list[str], rows: Iterable[list[str]], prose: tuple[str, ...] = ()) -> str:
    """Draw a table of figures. The first column and those named in `prose` align left."""
    lines = [headers, ["---" if n == 0 or name in prose else "--:" for n, name in enumerate(headers)], *rows]
    return "\n".join("| " + " | ".join(line) + " |" for line in lines)


def chart(
    title: str, unit: str, labels: list[str], series: list[tuple[str, list[float]]], horizontal: bool = False
) -> str:
    """Draw bars and lines on one axis. `horizontal` leaves room for long labels.

    Mermaid shows no legend, so the title has to say which series is which. Left alone it
    also starts the axis near the lowest value, which makes that bar look empty.
    """
    top = max((value for _, values in series for value in values), default=0) or 1.0

    def quoted(value: str) -> str:
        return '"' + re.sub(r"[^\w .,:;/=*+()%-]", "?", value) + '"'

    lines = [
        "```mermaid",
        "xychart-beta horizontal" if horizontal else "xychart-beta",
        f"  title {quoted(title)}",
        f"  x-axis [{', '.join(quoted(label) for label in labels)}]",
        f"  y-axis {quoted(unit)} 0 --> {top:.1f}",
        *(f"  {kind} [{', '.join(f'{value:.1f}' for value in values)}]" for kind, values in series),
        "```",
    ]
    return "\n".join(lines)


def sparkline(values: list[float]) -> str:
    top = max(values, default=0)
    return "".join(SPARKS[round(value / top * (len(SPARKS) - 1))] if top else SPARKS[0] for value in values)


def folded(title: str, body: str, is_open: bool) -> str:
    return f"<details{' open' if is_open else ''}><summary><b>{title}</b></summary>\n\n{body}\n\n</details>"


PARTIAL_NOTE = (
    "\\* Includes partial snapshots, which missed some repositories: the real figure is likely higher."
)


# --- Render: sections -------------------------------------------------------------------

Renderer = Callable[[Data, dict], str]
RENDERERS: dict[str, tuple[Renderer, dict]] = {}


def section(kind: str, **defaults) -> Callable[[Renderer], Renderer]:
    """Register a section kind with its options. A default of None makes one required."""

    def register(render: Renderer) -> Renderer:
        RENDERERS[kind] = (render, defaults)
        return render

    return register


@section("headline")
def render_headline(data: Data, options: dict) -> str:
    """The latest snapshot next to what is usual."""
    queued, running = data.points("queued_jobs", "pmc"), data.points("running_jobs", "pmc")
    rows = []
    for name, points in (("Queued jobs", queued), ("Running jobs", running)):
        usual, _ = representative(data.window(points, "week"))
        most, at = peak(data.window(points, "month"))
        rows.append([name, f"**{number(points[-1].total)}**", number(mean(usual)), f"{number(most)} ({when(at)})"])
    latest = queued[-1]
    leaders = ", ".join(f"{text(name)} {number(count)}" for name, count in latest.values.most_common(3))
    partial = sum(point.partial for point in queued)
    return "\n\n".join(
        [
            table(["", "Latest", "7-day average", "30-day peak"], rows),
            f"Queueing the most at {latest.at:%Y-%m-%d %H:%M} UTC: {leaders or 'nobody'}.",
            f"Based on {len(queued)} snapshots since {queued[0].at:%Y-%m-%d}"
            + (f", {partial} of them partial. Averages leave partial ones out where they can." if partial else "."),
        ]
    )


@section("trend", metrics=None, periods=["day", "week", "month"], by="pmc", contributors=0)
def render_trend(data: Data, options: dict) -> str:
    """Average and peak of each metric, period by period, and who is behind the first metric."""
    blocks = []
    for period in options["periods"]:
        groups = {metric: by_period(data.points(metric, options["by"]), period) for metric in options["metrics"]}
        shape = PERIODS[period]
        names = sorted({name for group in groups.values() for name in group})[-shape.shown :]
        ticks = [shape.tick(name) for name in names]
        charts, rows, any_partial = [], {name: [name] for name in names}, False
        for metric, group in groups.items():
            means, peaks = [], []
            for name in names:
                points = group.get(name, [])
                usual, partial = representative(points)
                any_partial |= partial
                means.append(mean(usual))
                peaks.append(peak(points)[0])
                rows[name] += [number(means[-1]) + ("\\*" if partial else ""), number(peaks[-1])]
            title = f"{METRICS[metric].capitalize()} per {shape.per}: bars average, line peak"
            charts.append(chart(title, METRICS[metric], ticks, [("bar", means), ("line", peaks)]))
        headers = [shape.header]
        for metric in groups:
            headers += [f"{METRICS[metric].capitalize()}, average", "peak"]
        if options["contributors"]:
            first = options["metrics"][0]
            headers.append(f"{METRICS[first].split()[0].capitalize()} mostly from")
            for name in names:
                usual, _ = representative(groups[first].get(name, []))
                behind = leading(usual, options["contributors"])
                shares = [f"{text(key)} {number(value)} ({percent(value, mean(usual))})" for key, value in behind.items()]
                rows[name].append(", ".join(shares) or "–")
        body = [*charts, table(headers, rows.values(), prose=(headers[-1],) if options["contributors"] else ()), *([PARTIAL_NOTE] if any_partial else [])]
        blocks.append(folded(f"By {period}", "\n\n".join(body), is_open=not blocks))
    return "\n\n".join(blocks)


@section("ranking", metric=None, by="pmc", windows=["day", "week", "month"], top=10, chart=False)
def render_ranking(data: Data, options: dict) -> str:
    """Who accounts for most of a metric, by average, with their peaks and daily trend."""
    points = data.points(options["metric"], options["by"])
    unit = METRICS[options["metric"]]
    blocks = []
    for window, recent in data.windows(points, options["windows"]):
        usual, partial = representative(recent)
        leaders = leading(usual, options["top"])
        title = f"Last {WINDOWS[window][0]}"
        if not leaders:
            blocks.append(folded(title, "None.", is_open=not blocks))
            continue
        days = by_period(recent, "day")
        rows = []
        for rank, (key, average) in enumerate(leaders.items(), start=1):
            most, at = peak(recent, key)
            row = [f"{rank}. {text(key)}", number(average), percent(average, mean(usual)), number(most), when(at)]
            if len(days) > 1:
                row.append(sparkline([mean(representative(day)[0], key) for day in days.values()]))
            rows.append(row)
        headers = [options["by"].upper() if options["by"] == "pmc" else options["by"].capitalize()]
        headers += ["Average", "Share", "Peak", "Peak at (UTC)", *(["Daily trend"] if len(days) > 1 else [])]
        body = [table(headers, rows, prose=("Daily trend",))]
        if options["chart"]:
            name = f"Average {unit}, last {WINDOWS[window][0]}"
            body.insert(0, chart(name, unit, list(leaders), [("bar", list(leaders.values()))], horizontal=True))
        if partial:
            body.append(PARTIAL_NOTE.replace("\\* ", ""))
        blocks.append(folded(title, "\n\n".join(body), is_open=not blocks))
    return "\n\n".join(blocks) or "No data yet."


@section("peaks", metric=None, by="pmc", window="month", top=10, contributors=3)
def render_peaks(data: Data, options: dict) -> str:
    """The highest moments of a metric, and who was behind each."""
    points = data.window(data.points(options["metric"], options["by"]), options["window"])
    highest = sorted(points, key=lambda point: (-point.total, point.at))[: options["top"]]
    if not highest:
        return "No data yet."
    rows = []
    for point in highest:
        behind = ", ".join(
            f"{text(key)} {number(count)} ({percent(count, point.total)})"
            for key, count in point.values.most_common(options["contributors"])
        )
        rows.append([when(point.at), number(point.total) + ("\\*" if point.partial else ""), behind or "–"])
    body = [table(["When (UTC)", METRICS[options["metric"]].capitalize(), "Mostly from"], rows, prose=("Mostly from",))]
    if any(point.partial for point in highest):
        body.append(PARTIAL_NOTE)
    return "\n\n".join(body)


@section("utilisation", by="pool", windows=["day", "week", "month"], top=10)
def render_utilisation(data: Data, options: dict) -> str:
    """How full each group of runners is, and how often jobs wait for it."""
    running, queued = data.points("running_jobs", options["by"]), data.points("queued_jobs", options["by"])
    blocks, guessed = [], False
    for window, used in data.windows(running, options["windows"]):
        waiting = data.window(queued, window)
        usual, _ = representative(used)
        usual_waiting, _ = representative(waiting)
        keys = {key for point in used + waiting for key in point.values}
        rows = []
        for key in sorted(keys, key=lambda key: (-mean(usual, key), key))[: options["top"]]:
            known = options["capacity"].get(key)
            limit = known or peak(running, key)[0]
            guessed |= not known
            busy = sum(1 for point in waiting if point.values[key])
            rows.append(
                [
                    text(key),
                    number(mean(usual, key)),
                    number(peak(used, key)[0]),
                    number(limit) + ("" if known else "†"),
                    percent(mean(usual, key), limit),
                    number(mean(usual_waiting, key)),
                    percent(busy, len(waiting)),
                ]
            )
        headers = [options["by"].capitalize(), "Running, average", "peak", "Capacity", "Utilisation"]
        headers += ["Queued, average", "Snapshots with a queue"]
        blocks.append(folded(f"Last {WINDOWS[window][0]}", table(headers, rows), is_open=not blocks))
    if guessed:
        blocks.append("† Capacity is not known: this is the most jobs ever seen running at once.")
    return "\n\n".join(blocks) or "No data yet."


@section("hours", metric=None, window="month")
def render_hours(data: Data, options: dict) -> str:
    """The usual level of a metric through the day."""
    usual, partial = representative(data.window(data.points(options["metric"]), options["window"]))
    hours: dict[str, list[Point]] = collections.defaultdict(list)
    for point in usual:
        hours[slot(point.at.hour)].append(point)
    if not hours:
        return "No data yet."
    unit = METRICS[options["metric"]]
    slots = sorted(hours)  # One with no snapshot yet is left out: a zero would read as no queue.
    title = f"Average {unit} by hour, last {WINDOWS[options['window']][0]}"
    body = [chart(title, unit, slots, [("bar", [mean(hours[name]) for name in slots])])]
    if partial:
        body.append(PARTIAL_NOTE.replace("\\* ", ""))
    return "\n\n".join(body)


# --- Configuration ----------------------------------------------------------------------

CHOICES = {"metric": METRICS, "metrics": METRICS, "window": WINDOWS, "windows": WINDOWS, "periods": PERIODS}
DIMENSIONS = ("pmc", "repo", "label", "pool")


def load_config(path: Path) -> dict:
    """Read and check the configuration, so that a typo fails by name, not halfway through."""
    config = tomllib.loads(path.read_text())
    config = {"title": "Actions queue trends", "history_days": 366, "pools": {}, "capacity": {}, **config}
    for entry in config.get("section", []):
        name = f"section {entry.get('title', '?')!r}"
        if entry.get("kind") not in RENDERERS:
            raise ValueError(f"{name}: kind must be one of {', '.join(RENDERERS)}")
        defaults = RENDERERS[entry["kind"]][1]
        if unknown := set(entry) - set(defaults) - {"kind", "title"}:
            raise ValueError(f"{name}: unknown option {', '.join(sorted(unknown))}")
        entry.update({key: value for key, value in defaults.items() if key not in entry})
        for key, value in entry.items():
            if value is None:
                raise ValueError(f"{name}: {key} is required")
            allowed = DIMENSIONS if key == "by" else CHOICES.get(key)
            for choice in value if isinstance(value, list) else [value]:
                if allowed and choice not in allowed:
                    raise ValueError(f"{name}: {key} must be one of {', '.join(allowed)}, not {choice!r}")
        if "runs" in (entry.get("metric"), *entry.get("metrics", [])) and entry.get("by") in ("label", "pool"):
            raise ValueError(f"{name}: runs cannot be split by {entry['by']}")
    return config


def render(history: dict, config: dict, now: datetime) -> str:
    """Draw every configured section. One that fails says so and leaves the others alone."""
    parts = [f"## {config['title']}"]
    if not history["snapshots"]:
        return "\n\n".join([*parts, "No snapshots yet."]) + "\n"
    data = Data(history, config["pools"], now)
    for entry in config.get("section", []):
        draw, _ = RENDERERS[entry["kind"]]
        try:
            body = draw(data, {**entry, "capacity": config["capacity"]})
        except Exception as exc:  # noqa: BLE001 - the remaining sections are still worth having
            print(f"section {entry.get('title')!r} failed: {exc!r}", file=sys.stderr)
            body = f"This section could not be drawn: {type(exc).__name__}."
        parts += [f"### {entry.get('title', entry['kind'].capitalize())}", body]
    return "\n\n".join(parts) + "\n"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Report trends across Actions queue snapshots.")
    parser.add_argument("--org", default="apache", help="organisation the snapshots cover (default: apache)")
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", "apache/infrastructure-actions"),
        help="repository whose workflow keeps the snapshots",
    )
    parser.add_argument("--config", type=Path, default=Path(__file__).with_suffix(".toml"), help="sections to draw")
    parser.add_argument("--snapshot-dir", type=Path, help="also read the snapshots in this directory")
    parser.add_argument("--history", type=Path, help="write the merged history to this file")
    parser.add_argument("--output", type=Path, help="append the report to this file instead of printing it")
    parser.add_argument(
        "--offline", action="store_true", help="use only --snapshot-dir and an existing --history file"
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    now = datetime.now(timezone.utc)
    config = load_config(args.config)
    if args.offline:
        known = args.history and args.history.exists()
        history = json.loads(args.history.read_text()) if known else empty_history()
    else:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or status.gh_auth_token()
        reporter = status.Reporter(Console(stderr=True), bars=False)
        client = status.GraphQLClient(token=token, use_requests=True, reporter=reporter)
        collector = Collector(client, args.repo, token)
        try:
            history = collector.history()
            added = collector.add_new_snapshots(history)
        except CollectError as exc:
            # Writing what there is would replace the stored history with a shorter one.
            print(f"No report: {exc}", file=sys.stderr)
            return 1
        print(f"{added} new snapshots, {len(history['snapshots'])} in the history", file=sys.stderr)
    for path in sorted(args.snapshot_dir.glob("*.json")) if args.snapshot_dir else []:
        add_snapshot(history, json.loads(path.read_text()))
    if not args.offline:
        collector.add_run_counts(history, args.org, now)
    prune(history, now, config["history_days"])

    if args.history:
        args.history.parent.mkdir(parents=True, exist_ok=True)
        args.history.write_text(json.dumps(history, separators=(",", ":"), sort_keys=True))
    report = render(history, config, now)
    if args.output:
        with args.output.open("a") as handle:
            handle.write(report)
    else:
        print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
