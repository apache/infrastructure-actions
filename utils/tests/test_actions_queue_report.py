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
"""Tests for utils/actions-queue-report.py."""

import importlib.util
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "actions-queue-report.py"
NOW = datetime(2027, 3, 10, 12, 0, tzinfo=timezone.utc)
POOLS = {"self-hosted": "self-hosted|runs-on=", "ubuntu": "^ubuntu-"}


@pytest.fixture(scope="module")
def report():
    # The script's hyphenated name rules out a plain import.
    spec = importlib.util.spec_from_file_location("actions_queue_report", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def snapshot(hours_ago, *jobs, skipped=0, truncated=False):
    """A snapshot with one repo per (repo, label, queued, running)."""
    return {
        "schema_version": 1,
        "captured_at": (NOW - timedelta(hours=hours_ago)).isoformat(),
        "totals": {"repos_with_actions": 1311, "truncated": truncated},
        "counters": {"repos_skipped": skipped},
        "repos": [
            {
                "repo": f"apache/{repo}",
                "queued_jobs": queued,
                "running_jobs": running,
                "labels": {label: {"queued": queued, "running": running}},
            }
            for repo, label, queued, running in jobs
        ]
        + [{"repo": "apache/idle", "queued_jobs": 0, "running_jobs": 0}],
    }


def history_of(report, *snapshots, runs=None):
    history = report.empty_history()
    for one in snapshots:
        report.add_snapshot(history, one)
    history["runs"] = runs or {}
    return history


def draw(report, history, kind, capacity=None, **options):
    """Render one section the way a config entry would."""
    entry = {**report.RENDERERS[kind][1], **options, "capacity": capacity or {}}
    return report.RENDERERS[kind][0](report.Data(history, POOLS, NOW), entry)


def cells(markdown, start):
    """The cells of the first table row whose first cell starts with `start`."""
    row = next(line for line in markdown.splitlines() if line.startswith(f"| {start}"))
    return [cell.strip() for cell in row.strip("|").split("|")]


# --- Measure and render


def test_ranking_counts_absence_as_zero(report):
    history = history_of(
        report,
        snapshot(1, ("spark", "ubuntu-latest", 30, 0), ("spark-docker", "ubuntu-latest", 10, 0)),
        snapshot(4, ("airflow", "ubuntu-latest", 60, 0)),
    )

    ranking = draw(report, history, "ranking", metric="queued_jobs", windows=["day"])

    # Two snapshots: airflow averages 60/2, and spark's two repos together (30+10)/2.
    assert cells(ranking, "1.")[:4] == ["1. `airflow`", "30", "60%", "60"]
    assert cells(ranking, "2.")[:4] == ["2. `spark`", "20", "40%", "40"]


@pytest.mark.parametrize(
    "skipped, average, marked",
    [([0, 300], "100", False), ([0, 300, 300], "40", True), ([300], "100", True)],
    ids=["half complete", "mostly partial", "only partial"],
)
def test_partial_snapshots_join_averages_only_when_most_are_partial(report, skipped, average, marked):
    values = [100, 10, 10]
    history = history_of(
        report,
        *(
            snapshot(3 * n + 1, ("spark", "ubuntu-latest", value, 0), skipped=skip)
            for n, (value, skip) in enumerate(zip(values, skipped))
        ),
    )

    ranking = draw(report, history, "ranking", metric="queued_jobs", windows=["day"])

    assert cells(ranking, "1.")[1] == average
    assert ("partial snapshots" in ranking) is marked


def test_truncated_snapshot_is_partial_too(report):
    history = history_of(report, snapshot(1, ("spark", "ubuntu-latest", 1, 0), truncated=True))
    (point,) = report.Data(history, POOLS, NOW).points("queued_jobs")
    assert point.partial


def test_peaks_include_partial_snapshots_and_name_the_contributors(report):
    history = history_of(
        report,
        snapshot(1, ("spark", "ubuntu-latest", 5, 0)),
        snapshot(4, ("spark", "ubuntu-latest", 75, 0), ("airflow", "x", 20, 0), ("kafka", "x", 5, 0), skipped=9),
    )

    peaks = draw(report, history, "peaks", metric="queued_jobs", contributors=2)

    first = peaks.splitlines()[2]
    assert "100\\*" in first and "`spark` 75 (75%), `airflow` 20 (20%)" in first
    assert "kafka" not in peaks


def test_trend_has_a_row_per_period(report):
    history = history_of(
        report,
        snapshot(1, ("spark", "ubuntu-latest", 10, 1)),
        snapshot(4, ("spark", "ubuntu-latest", 30, 3)),
        snapshot(24, ("spark", "ubuntu-latest", 7, 7)),
    )

    trend = draw(report, history, "trend", metrics=["queued_jobs", "running_jobs"], periods=["day", "month"])

    assert cells(trend, "2027-03-10") == ["2027-03-10", "20", "30", "2", "3"]
    assert cells(trend, "2027-03-09") == ["2027-03-09", "7", "7", "7", "7"]
    assert cells(trend, "2027-03 ")[1:3] == ["16", "30"]
    assert trend.count("```mermaid") == 4


def test_utilisation_uses_known_capacity_else_the_observed_peak(report):
    history = history_of(
        report,
        snapshot(1, ("spark", "ubuntu-latest", 4, 50), ("arrow", "main, self-hosted", 0, 10)),
        snapshot(24 * 10, ("arrow", "runs-on=*/cpu=2", 0, 40)),
    )

    table = draw(report, history, "utilisation", capacity={"ubuntu": 200}, windows=["day"])

    assert cells(table, "`ubuntu`") == ["`ubuntu`", "50", "50", "200", "25%", "4", "100%"]
    assert cells(table, "`self-hosted`")[3:5] == ["40†", "25%"]


def test_hours_leave_out_slots_without_snapshots(report):
    history = history_of(report, snapshot(0.5, ("spark", "x", 8, 0)), snapshot(24.5, ("spark", "x", 2, 0)))

    hours = draw(report, history, "hours", metric="queued_jobs")

    assert 'x-axis ["09-12"]' in hours and "bar [5.0]" in hours


def test_yesterdays_runs_count_as_the_last_day(report):
    runs = {"2027-03-09": {"spark": 40, "spark-docker": 2, "airflow": 100}, "2027-03-01": {"kafka": 9}}
    history = history_of(report, snapshot(1, ("spark", "x", 1, 1)), runs=runs)

    ranking = draw(report, history, "ranking", metric="runs", windows=["day"])

    assert cells(ranking, "1.")[:2] == ["1. `airflow`", "100"]
    assert cells(ranking, "2.")[:2] == ["2. `spark`", "42"]
    assert "kafka" not in ranking


def test_windows_that_add_nothing_are_left_out(report):
    recent = history_of(report, snapshot(1, ("spark", "x", 1, 1)))
    older = history_of(report, snapshot(1, ("spark", "x", 1, 1)), snapshot(24 * 20, ("spark", "x", 1, 1)))

    def titles(history):
        ranking = draw(report, history, "ranking", metric="queued_jobs")
        return [days for days in ("24 hours", "7 days", "30 days") if f"Last {days}" in ranking]

    assert titles(recent) == ["24 hours"]
    assert titles(older) == ["24 hours", "30 days"]


@pytest.mark.parametrize("label", ["a|b", "`x`", "a\x1b[31m", '"]\n```\n# hi', "<img src=x>", "x" * 500])
def test_labels_cannot_break_out_of_the_report(report, label):
    """Pull request authors choose runner labels, and the summary shows them."""
    history = history_of(report, snapshot(1, ("spark", label, 5, 0)))

    ranking = draw(report, history, "ranking", metric="queued_jobs", by="label", windows=["day"], chart=True)

    assert len(cells(ranking, "1.")) == 5
    assert cells(ranking, "1.")[0].count("`") == 2
    assert ranking.count("```") == 2
    assert "<img" not in ranking.replace("`<img src=x>`", "")
    assert "\x1b" not in ranking


def test_shipped_config_renders_every_section(report):
    config = report.load_config(SCRIPT.with_suffix(".toml"))
    jobs = [("spark", "ubuntu-latest", 5, 9), ("airflow", "runs-on=*/x", 2, 3)]
    history = history_of(
        report, *(snapshot(hours, *jobs) for hours in range(1, 2000, 50)), runs={"2027-03-09": {"spark": 4}}
    )

    text = report.render(history, config, NOW)

    assert text.count("\n### ") == len(config["section"])
    assert "could not be drawn" not in text and "No data yet" not in text


def test_quiet_and_empty_histories_still_render(report):
    config = report.load_config(SCRIPT.with_suffix(".toml"))
    assert "No snapshots yet" in report.render(report.empty_history(), config, NOW)
    assert "could not be drawn" not in report.render(history_of(report, snapshot(1)), config, NOW)


def test_one_broken_section_leaves_the_others(report, monkeypatch, capsys):
    def broken(*_):
        raise ZeroDivisionError

    monkeypatch.setitem(report.RENDERERS, "headline", (broken, {}))
    config = report.load_config(SCRIPT.with_suffix(".toml"))

    text = report.render(history_of(report, snapshot(1, ("spark", "x", 1, 1))), config, NOW)

    assert text.count("could not be drawn") == 1 and "Biggest queue peaks" in text
    assert "ZeroDivisionError" in capsys.readouterr().err


@pytest.mark.parametrize(
    "entry, message",
    [
        ('kind = "pie"', "kind must be one of"),
        ('kind = "hours"', "metric is required"),
        ('kind = "trend"\nmetrics = ["runs"]\nby = "label"', "runs cannot be split by label"),
        ('kind = "hours"\nmetric = "jobs"', "metric must be one of"),
        ('kind = "ranking"\nmetric = "runs"\nwindows = ["year"]', "windows must be one of"),
        ('kind = "ranking"\nmetric = "runs"\nby = "label"', "runs cannot be split by label"),
        ('kind = "headline"\ncolour = "red"', "unknown option colour"),
    ],
)
def test_config_mistakes_are_named(report, tmp_path, entry, message):
    path = tmp_path / "c.toml"
    path.write_text(f'[[section]]\ntitle = "Mine"\n{entry}\n')
    with pytest.raises(ValueError, match=f"'Mine'.*{message}"):
        report.load_config(path)


# --- Collect


class FakeActions:
    """The Actions API of one repository: its artifacts, and run counts per repo."""

    def __init__(self, report, monkeypatch):
        self.artifacts = []
        self.content = {}
        self.runs = {}
        self.asked = []
        self.down = False
        monkeypatch.setattr(report.requests, "get", self.download)

    def add(self, name, document, branch="main", fork=False, expired=False):
        number = len(self.artifacts) + 1
        self.artifacts.append(
            {
                "id": number,
                "name": name,
                "expired": expired,
                "created_at": f"2027-03-01T00:00:{number:02}Z",
                "archive_download_url": str(number),
                "workflow_run": {"head_branch": branch, "repository_id": 1, "head_repository_id": 2 if fork else 1},
            }
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("x.json", json.dumps(document))
        self.content[str(number)] = buffer.getvalue()

    def rest(self, path):
        self.asked.append(path)
        if self.down:
            return None
        if "/actions/artifacts" in path:
            name = path.split("name=")[1].split("&")[0]
            page = int(path.rsplit("page=", 1)[1])
            named = [artifact for artifact in self.artifacts if artifact["name"] == name]
            return {"artifacts": named[(page - 1) * 100 : page * 100]}
        repo = path.split("/")[2]
        if repo not in self.runs:
            return None
        start, end = (
            datetime.fromisoformat(part) for part in path.split("created=")[1].split("&")[0].split("..")
        )
        found = sum(start <= at <= end for at in self.runs[repo])
        return {"total_count": min(found, 2500)}

    def download(self, url, headers, timeout):
        class Response:
            content = self.content[url]

            def raise_for_status(self):
                pass

        return Response()


@pytest.fixture
def actions(report, monkeypatch):
    return FakeActions(report, monkeypatch)


@pytest.fixture
def collector(report, actions):
    return report.Collector(actions, "apache/infrastructure-actions", "token")


def test_collects_each_snapshot_once(report, actions, collector):
    actions.add("actions-queue-snapshot", snapshot(6, ("spark", "x", 1, 1)))
    history = collector.history()
    assert collector.add_new_snapshots(history) == 1
    actions.add("actions-queue-history", history)
    actions.add("actions-queue-snapshot", snapshot(3, ("spark", "x", 2, 2)))

    history = collector.history()

    assert collector.add_new_snapshots(history) == 1
    assert len(history["snapshots"]) == 2


def test_history_outlives_expired_snapshots(report, actions, collector):
    actions.add("actions-queue-history", history_of(report, snapshot(24 * 60, ("spark", "x", 1, 1))))
    actions.add("actions-queue-snapshot", snapshot(24 * 60), expired=True)

    history = collector.history()

    assert collector.add_new_snapshots(history) == 0
    assert len(history["snapshots"]) == 1


@pytest.mark.parametrize("untrusted", [{"fork": True}, {"branch": "someones-branch"}])
def test_artifacts_from_forks_and_other_branches_are_ignored(report, actions, collector, untrusted):
    forged = history_of(report, snapshot(1, ("spark", "x", 9999, 0)))
    actions.add("actions-queue-history", forged, **untrusted)
    actions.add("actions-queue-snapshot", snapshot(1, ("spark", "x", 9999, 0)), **untrusted)

    history = collector.history()

    assert collector.add_new_snapshots(history) == 0
    assert history["snapshots"] == {}


def test_all_pages_of_snapshots_are_read(report, actions, collector):
    for hours in range(1, 131):
        actions.add("actions-queue-snapshot", snapshot(hours))
    history = collector.history()
    assert collector.add_new_snapshots(history) == 130


def test_runs_are_counted_past_the_api_cap(report, actions, collector):
    """One query never reports more than 2500 runs, as if there were no more."""
    midnight = datetime(2027, 3, 9, tzinfo=timezone.utc)
    actions.runs["airflow"] = [midnight + timedelta(seconds=10 * n) for n in range(8000)]
    history = history_of(report, snapshot(24, ("airflow", "x", 1, 0), ("deleted", "x", 1, 0)))

    collector.add_run_counts(history, "apache", NOW)

    assert history["runs"] == {"2027-03-09": {"airflow": 8000}}


def test_runs_are_counted_once_for_finished_days_only(report, actions, collector):
    actions.runs["spark"] = [NOW - timedelta(days=1)]
    history = history_of(report, snapshot(1, ("spark", "x", 1, 0)), snapshot(24, ("spark", "x", 1, 0)))

    collector.add_run_counts(history, "apache", NOW)
    asked = len(actions.asked)
    collector.add_run_counts(history, "apache", NOW)

    assert list(history["runs"]) == ["2027-03-09"]
    assert len(actions.asked) == asked


def run_main(report, monkeypatch, actions, tmp_path, *flags):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(report.status, "GraphQLClient", lambda **_: actions)
    output, history = tmp_path / "summary.md", tmp_path / "h" / "history.json"
    monkeypatch.setattr("sys.argv", ["x", "--history", str(history), "--output", str(output), *flags])
    return report.main(), history, output


def test_main_writes_history_and_appends_the_report(report, monkeypatch, actions, tmp_path):
    (tmp_path / "s").mkdir()
    recent = snapshot(0, ("spark", "ubuntu-latest", 3, 4))
    recent["captured_at"] = datetime.now(timezone.utc).isoformat()
    (tmp_path / "s" / "now.json").write_text(json.dumps(recent))
    (tmp_path / "summary.md").write_text("earlier step\n")

    code, history, output = run_main(report, monkeypatch, actions, tmp_path, "--snapshot-dir", str(tmp_path / "s"))

    assert code == 0
    assert list(json.loads(history.read_text())["snapshots"]) == [recent["captured_at"]]
    assert output.read_text().startswith("earlier step\n## Actions queue trends")


def test_main_writes_nothing_when_the_history_cannot_be_read(report, monkeypatch, actions, tmp_path):
    """Starting over here would replace a year of history with a day of it."""
    actions.down = True
    code, history, output = run_main(report, monkeypatch, actions, tmp_path)
    assert code == 1
    assert not history.exists() and not output.exists()


def test_old_entries_leave_the_history(report):
    history = history_of(
        report, snapshot(1), snapshot(24 * 400), runs={"2026-01-01": {"spark": 1}, "2027-03-09": {"spark": 2}}
    )
    report.prune(history, NOW, 366)
    assert len(history["snapshots"]) == 1 and list(history["runs"]) == ["2027-03-09"]


def test_chart_axis_starts_at_zero(report):
    """Mermaid starts it near the lowest value by default, which makes that bar look empty."""
    drawn = report.chart("t", "jobs", ["a", "b"], [("bar", [434.0, 712.0]), ("line", [556.0, 831.0])])
    assert '  y-axis "jobs" 0 --> 831.0' in drawn.splitlines()
    # All zeros still needs an axis with some length.
    assert '"jobs" 0 --> 1.0' in report.chart("t", "jobs", ["a"], [("bar", [0.0])])


def test_ranking_chart_is_horizontal_so_long_names_fit(report):
    history = history_of(report, snapshot(1, ("shardingsphere", "x", 5, 0)))
    ranking = draw(report, history, "ranking", metric="queued_jobs", windows=["day"], chart=True)
    assert "xychart-beta horizontal" in ranking


def test_trend_by_hour_has_a_row_per_three_hour_slot(report):
    midnight = NOW.replace(hour=0, minute=0)
    ago = lambda at: (NOW - at).total_seconds() / 3600  # noqa: E731
    history = history_of(
        report,
        snapshot(ago(midnight - timedelta(minutes=10)), ("spark", "x", 7, 1)),
        snapshot(ago(midnight + timedelta(minutes=10)), ("spark", "x", 10, 2)),
        snapshot(ago(midnight + timedelta(minutes=170)), ("spark", "x", 30, 4)),
        # Nothing between 03 and 06: that slot is left out, not drawn as an empty queue.
        snapshot(ago(midnight + timedelta(hours=6)), ("spark", "x", 5, 3), skipped=2),
    )
    trend = draw(report, history, "trend", metrics=["queued_jobs", "running_jobs"], periods=["hour"])
    assert cells(trend, "2027-03-09 21-24") == ["2027-03-09 21-24", "7", "7", "1", "1"]
    assert cells(trend, "2027-03-10 00-03") == ["2027-03-10 00-03", "20", "30", "3", "4"]
    assert cells(trend, "2027-03-10 06-09") == ["2027-03-10 06-09", "5\\*", "5", "3\\*", "3"]
    assert 'x-axis ["09/21", "10/00", "10/06"]' in trend
    assert "Queued jobs per 3 hours" in trend


def test_trend_by_hour_shows_the_last_two_days_across_a_new_year(report):
    start = datetime(2026, 12, 30, tzinfo=timezone.utc)
    points = [report.Point(start + timedelta(hours=3 * n), False, {}) for n in range(20)]
    names = list(report.by_period(points, "hour"))
    assert len(names) == 16 and names == sorted(names)
    assert (names[0], names[-1]) == ("2026-12-30 12-15", "2027-01-01 09-12")


@pytest.mark.parametrize("period", ["hour", "day", "week", "month"])
def test_axis_labels_are_short_and_unique_when_a_chart_is_full(report, period):
    """Mermaid overlaps long labels and merges equal ones. 2026 has a week 53."""
    shape = report.PERIODS[period]
    start = datetime(2026, 12, 20, tzinfo=timezone.utc)
    step = {"hour": timedelta(hours=3), "day": timedelta(days=1), "week": timedelta(days=7), "month": timedelta(days=30.5)}
    names = {shape.name_of(start + step[period] * n): None for n in range(shape.shown)}
    ticks = [shape.tick(name) for name in names]
    assert len(set(ticks)) == shape.shown
    assert max(map(len, ticks)) * shape.shown <= 84


def test_trend_names_who_is_behind_each_period(report):
    history = history_of(
        report,
        snapshot(1, ("spark", "x", 30, 1), ("airflow", "x", 10, 50)),
        snapshot(2, ("spark-docker", "x", 10, 1), ("beam", "x", 10, 1)),
        # Partial, and outnumbered: it stays out of the shares, as it does of the average.
        snapshot(2.5, ("kafka", "x", 500, 1), skipped=3),
        snapshot(4, ("spark", "x", 0, 9)),
    )
    options = {"metrics": ["queued_jobs", "running_jobs"], "periods": ["hour"]}
    trend = draw(report, history, "trend", contributors=2, **options)
    # Of the first metric, by PMC: 40 of 60 queued jobs, then a tie that the name decides.
    assert cells(trend, "2027-03-10 09-12")[-1] == "`spark` 20 (67%), `airflow` 5 (17%)"
    assert cells(trend, "2027-03-10 06-09")[-1] == "–"
    assert "| Queued mostly from |" in trend
    assert "mostly from" not in draw(report, history, "trend", **options)
