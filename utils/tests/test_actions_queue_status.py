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
"""Tests for repository discovery in utils/actions-queue-status.py."""

import importlib.util
import io
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from rich.console import Console

SCRIPT = Path(__file__).resolve().parents[1] / "actions-queue-status.py"


@pytest.fixture(scope="module")
def status():
    # The script's hyphenated name rules out a plain import.
    spec = importlib.util.spec_from_file_location("actions_queue_status", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def repo(name, **overrides):
    return {
        "name": name,
        "isArchived": False,
        "isDisabled": False,
        "isPrivate": False,
        "defaultBranchRef": {"name": "main"},
        "pullRequests": {"totalCount": 0},
        "workflows": {"entries": [{"name": "ci.yml"}]},
        **overrides,
    }


class FakeClient:
    points_spent = 0
    remaining = 5000

    def __init__(self, nodes):
        self.nodes = nodes

    def query(self, query, variables=None):
        page = {"nodes": self.nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}
        return {"data": {"organization": {"repositories": page}}}


@pytest.mark.parametrize("include_archived", [False, True])
def test_discovery_skips_private_repos(status, include_archived):
    client = FakeClient(
        [
            repo("public"),
            repo("private", isPrivate=True),
            repo("private-archived", isPrivate=True, isArchived=True),
        ]
    )
    reporter = status.Reporter(Console(file=io.StringIO()), quiet=True, bars=False)

    assert status.discover_repos(client, reporter, "apache", include_archived) == ["public"]


def test_discovery_query_requests_privacy(status):
    assert "isPrivate" in status.REPO_PAGE_QUERY


def sample_row(name="apache/spark", queued=1, running=1, **overrides):
    return {
        "repo": name,
        "queued_jobs": queued,
        "running_jobs": running,
        "open_prs": 1,
        "max_suites_on_a_commit": 1,
        "source": "graphql",
        "workflows": {},
        **overrides,
    }


class RestClient:
    """Serves one active run whose jobs are given as (status, labels) pairs."""

    def __init__(self, jobs):
        self.jobs = jobs

    def rest(self, path):
        if self.jobs is None:
            return None
        if "/jobs" in path:
            return {"jobs": [{"status": state, "labels": labels} for state, labels in self.jobs]}
        return {"workflow_runs": [{"id": 1, "name": "CI", "status": "in_progress"}]}


@pytest.fixture
def reporter(status):
    return status.Reporter(Console(file=io.StringIO(), width=200), bars=False)


def test_rest_recount_splits_jobs_by_label_set(status, reporter):
    client = RestClient(
        [
            ("queued", ["ubuntu-latest"]),
            ("in_progress", ["ubuntu-latest"]),
            ("in_progress", ["ubuntu-slim"]),
            ("queued", ["self-hosted", "linux"]),
            ("queued", ["linux", "self-hosted"]),
            ("queued", []),
            ("completed", ["macos-latest"]),
        ]
    )

    row = status.recount_over_rest(client, reporter, "apache", sample_row())

    assert row["labels"] == {
        "ubuntu-latest": {"queued": 1, "running": 1},
        "ubuntu-slim": {"queued": 0, "running": 1},
        "linux, self-hosted": {"queued": 2, "running": 0},
        status.NO_LABEL: {"queued": 1, "running": 0},
    }
    assert (row["queued_jobs"], row["running_jobs"]) == (4, 2)


@pytest.mark.parametrize(
    "row, by_label, expected",
    [
        ({}, False, False),
        ({}, True, True),
        ({"queued": 0, "running": 0}, True, False),
        ({"queued": 0, "running": 0, "open_prs": 9}, True, True),
        ({"open_prs": 9}, False, True),
        ({"max_suites_on_a_commit": 9}, False, True),
    ],
)
def test_needs_recount(status, row, by_label, expected):
    assert status.needs_recount(sample_row(**row), prs=3, suites=5, by_label=by_label) is expected


def test_group_by_label_accounts_for_every_job(status, reporter):
    counted = status.recount_over_rest(
        RestClient([("queued", ["ubuntu-latest"]), ("in_progress", ["ubuntu-slim"])]),
        reporter,
        "apache",
        sample_row("apache/airflow"),
    )
    failed = status.recount_over_rest(
        RestClient(None), reporter, "apache", sample_row("apache/spark", queued=5, running=2)
    )
    rows = [status.with_labels(row) for row in (counted, failed)]

    groups = status.group_by_label(rows)

    assert [group["label"] for group in groups] == [
        status.UNKNOWN_LABEL,
        "ubuntu-latest",
        "ubuntu-slim",
    ]
    assert groups[0]["repos"] == ["spark"]
    assert sum(group["queued_jobs"] for group in groups) == 6
    assert sum(group["running_jobs"] for group in groups) == 3


def test_group_by_label_lists_heaviest_repo_first(status):
    rows = [
        sample_row("apache/a", labels={"ubuntu-latest": {"queued": 1, "running": 0}}),
        sample_row("apache/b", labels={"ubuntu-latest": {"queued": 2, "running": 3}}),
    ]

    assert status.group_by_label(rows)[0]["repos"] == ["b", "a"]


def test_pmc_rows_merge_labels(status):
    rows = [
        sample_row("apache/spark", labels={"ubuntu-latest": {"queued": 1, "running": 0}}),
        sample_row("apache/spark-docker", labels={"ubuntu-latest": {"queued": 2, "running": 3}}),
    ]

    (group,) = status.group_by_pmc(rows)

    assert group["labels"] == {"ubuntu-latest": {"queued": 3, "running": 3}}
    assert rows[0]["labels"] == {"ubuntu-latest": {"queued": 1, "running": 0}}


def test_by_label_rejects_no_rest_fallback(status, monkeypatch):
    monkeypatch.setattr("sys.argv", ["x", "--by-label", "--no-rest-fallback"])
    with pytest.raises(SystemExit):
        status.parse_args()


def run_main(status, monkeypatch, tmp_path, *flags):
    """Run a whole sweep of one repo whose GraphQL sample is complete."""
    repos = tmp_path / "repos.txt"
    repos.write_text("spark\n")
    client = RestClient([("queued", ["ubuntu-latest"]), ("in_progress", ["ubuntu-slim"])])
    client.remaining = client.points_spent = 1
    monkeypatch.setattr(status, "GraphQLClient", lambda **_: client)
    monkeypatch.setattr(status, "resolve_token", lambda _: None)
    monkeypatch.setattr(status, "run_batch", lambda *_: [sample_row()])
    monkeypatch.setattr("sys.argv", ["x", "--repos-file", str(repos), *flags])
    assert status.main() == 0


@pytest.mark.parametrize("extra", [[], ["--by-pmc"]])
def test_main_by_label_json(status, monkeypatch, tmp_path, capsys, extra):
    run_main(status, monkeypatch, tmp_path, "--json", "--by-label", *extra)

    payload = status.json.loads(capsys.readouterr().out)

    assert [row["label"] for row in payload["by_label"]] == ["ubuntu-latest", "ubuntu-slim"]
    assert payload["by_queued"][0]["labels"]["ubuntu-slim"] == {"queued": 0, "running": 1}


def test_main_without_by_label_is_unchanged(status, monkeypatch, tmp_path, capsys):
    run_main(status, monkeypatch, tmp_path, "--json", "--prs", "0")

    payload = status.json.loads(capsys.readouterr().out)

    assert "by_label" not in payload
    assert payload["by_queued"][0]["source"] == "rest"
    assert "labels" not in payload["by_queued"][0]


@pytest.mark.parametrize("extra", [[], ["--by-pmc"]])
def test_main_by_label_tables_and_csv(status, monkeypatch, tmp_path, capsys, extra):
    run_main(
        status, monkeypatch, tmp_path, "--by-label", "--csv", str(tmp_path / "out.csv"), *extra
    )

    assert "RUNNER" in capsys.readouterr().err
    by_label = (tmp_path / "out-by-label.csv").read_text().splitlines()
    assert by_label == [
        "label,queued_jobs,running_jobs,repos,repositories",
        "ubuntu-latest,1,0,1,spark",
        "ubuntu-slim,0,1,1,spark",
        "TOTAL,1,1,1,labels=2",
    ]
    by_queued = (tmp_path / "out-by-queued.csv").read_text().splitlines()
    assert by_queued[0].endswith(",labels")
    assert by_queued[1].endswith(",ubuntu-latest=1/0; ubuntu-slim=0/1")
    assert len({len(line) for line in status.csv.reader(by_queued)}) == 1


def test_run_id_in_label_does_not_split_the_bucket(status, reporter):
    """RunsOn and CodeBuild labels embed the run id, which would give every run its own row."""

    class TwoRuns:
        def rest(self, path):
            if "/jobs" not in path:
                return {
                    "workflow_runs": [
                        {"id": run_id, "name": "CI", "status": "in_progress"}
                        for run_id in (52493605473, 52493605999)
                    ]
                }
            run_id = path.split("/runs/")[1].split("/")[0]
            return {"jobs": [{"status": "queued", "labels": [f"runs-on={run_id}/env=flex/cpu=2+4"]}]}

    row = status.recount_over_rest(TwoRuns(), reporter, "apache", sample_row())

    assert row["labels"] == {"runs-on=*/env=flex/cpu=2+4": {"queued": 2, "running": 0}}


def test_labels_are_stripped_of_terminal_escapes(status, reporter):
    """Anyone who can open a PR picks the label text, and it ends up on a terminal."""
    client = RestClient([("queued", ["\x1b[2Jubuntu\r\n"])])

    row = status.recount_over_rest(client, reporter, "apache", sample_row())

    assert list(row["labels"]) == ["?[2Jubuntu??"]


@pytest.mark.parametrize("label", ["=1+1", "+1", "-1", "@SUM(A1)"])
def test_labels_cannot_start_a_csv_formula(status, reporter, tmp_path, label):
    row = sample_row(labels={label: {"queued": 1, "running": 1}})
    totals = {"queued_jobs": 1, "running_jobs": 1, "repos_active": 1}

    status.write_label_csv(reporter, tmp_path / "l.csv", status.group_by_label([row]), totals)
    status.write_csv(reporter, tmp_path / "r.csv", [row], totals, by_label=True)

    for name, column in (("l.csv", 0), ("r.csv", -1)):
        with open(tmp_path / name, newline="") as handle:
            assert list(status.csv.reader(handle))[1][column].startswith(f"'{label}")


def test_snapshot_name_sorts_by_time_and_has_no_colons(status):
    early = status.datetime(2026, 1, 2, 3, 4, 5, tzinfo=status.timezone.utc)
    late = status.datetime(2026, 1, 2, 13, 0, 0, tzinfo=status.timezone.utc)

    assert status.snapshot_name("apache", early) == "apache-actions-queue-2026-01-02T03-04-05Z.json"
    assert ":" not in status.snapshot_name("apache", early)
    assert status.snapshot_name("apache", early) < status.snapshot_name("apache", late)


def test_snapshot_keeps_every_repo_including_idle(status, monkeypatch, tmp_path, capsys):
    """Idle rows are what tells an idle repo apart from one the sweep never reached."""
    repos = tmp_path / "repos.txt"
    repos.write_text("spark\nidle\n")
    client = RestClient(None)
    client.remaining = client.points_spent = 1
    rows = [sample_row(), sample_row("apache/idle", queued=0, running=0)]
    monkeypatch.setattr(status, "GraphQLClient", lambda **_: client)
    monkeypatch.setattr(status, "resolve_token", lambda _: None)
    monkeypatch.setattr(status, "run_batch", lambda *_: [dict(row) for row in rows])
    out = tmp_path / "snapshots"
    monkeypatch.setattr(
        "sys.argv", ["x", "--repos-file", str(repos), "--json", "--snapshot-dir", str(out)]
    )

    assert status.main() == 0

    [written] = list(out.iterdir())
    assert status.re.fullmatch(r"apache-actions-queue-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\dZ\.json", written.name)
    snapshot = status.json.loads(written.read_text())
    assert snapshot["schema_version"] == 1
    assert snapshot["org"] == "apache"
    assert [row["repo"] for row in snapshot["repos"]] == ["apache/idle", "apache/spark"]
    assert snapshot["totals"]["repos_with_actions"] == 2
    assert snapshot["totals"]["repos_active"] == 1
    assert snapshot["totals"]["truncated"] is False
    assert snapshot["parameters"]["prs"] == 3
    assert snapshot["repo_list"] == {"source": str(repos), "repos": 2, "age_days": None}
    assert written.name.startswith("apache-actions-queue-" + snapshot["captured_at"][:10])
    # --json on stdout is unaffected by the snapshot.
    assert status.json.loads(capsys.readouterr().out)["totals"] == snapshot["totals"]


def test_snapshot_records_label_split(status, monkeypatch, tmp_path):
    out = tmp_path / "snapshots"
    run_main(status, monkeypatch, tmp_path, "--by-label", "--snapshot-dir", str(out))

    snapshot = status.json.loads(next(out.iterdir()).read_text())

    assert [row["label"] for row in snapshot["by_label"]] == ["ubuntu-latest", "ubuntu-slim"]
    assert snapshot["parameters"]["by_label"] is True


# The body order matters: GitHub puts the documentation URL first, so cutting the text
# short used to drop the only words that marked the response as a rate limit.
SECONDARY_LIMIT_BODY = (
    '{\n  "documentation_url": "https://docs.github.com/graphql/overview/rate-limits-and-node-'
    'limits-for-the-graphql-api#secondary-rate-limits",\n'
    '  "message": "You have exceeded a secondary rate limit. Please wait a few minutes."\n}'
)
GOOD_BODY = '{"data": {"rateLimit": {"cost": 1, "remaining": 4000}}}'


class FakeClock:
    """Stands in for the `time` module: sleeping only moves the clock."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeHttp:
    """A --no-gh client answered from `replies`; an exception in the list is raised."""

    def __init__(self, status):
        self.status = status
        self.clock = FakeClock()
        self.replies = []
        self.client = status.GraphQLClient(token="t", use_requests=True)

    def send(self, *_, **__):
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        code, body, *headers = reply
        response = self.status.requests.Response()
        response.status_code = code
        response._content = body.encode()
        response.headers.update(*headers)
        return response

    def call(self, api):
        return self.client.query("{ x }") if api == "graphql" else self.client.rest("x")


@pytest.fixture
def http(status, monkeypatch):
    fake = FakeHttp(status)
    monkeypatch.setattr(status, "time", fake.clock)
    for method in ("get", "post", "request"):
        monkeypatch.setattr(status.requests, method, fake.send)
    return fake


@pytest.mark.parametrize("api", ["graphql", "rest"])
@pytest.mark.parametrize(
    "reply", [(200, ""), (200, "<html>Unicorn!</html>"), (502, "<html>"), "timeout", "connection"]
)
def test_transient_http_failure_is_retried(status, http, api, reply):
    errors = {
        "timeout": status.requests.exceptions.ReadTimeout("slow"),
        "connection": status.requests.exceptions.ConnectionError("reset by peer"),
    }
    http.replies = [errors.get(reply, reply), (200, GOOD_BODY)]

    assert http.call(api) == status.json.loads(GOOD_BODY)


def test_persistent_garbage_gives_up_without_raising(http):
    http.replies = [(200, "")] * 10

    assert "__error__" in http.call("graphql")
    assert http.call("rest") is None


@pytest.mark.parametrize("api", ["graphql", "rest"])
@pytest.mark.parametrize(
    "code, headers, pause", [(403, {}, 60), (429, {}, 60), (403, {"Retry-After": "90"}, 90)]
)
def test_rate_limit_is_waited_out(status, http, api, code, headers, pause):
    http.replies = [(code, SECONDARY_LIMIT_BODY, headers), (200, GOOD_BODY)]

    assert http.call(api) == status.json.loads(GOOD_BODY)
    assert sum(http.clock.sleeps) == pause


def test_rate_limit_holds_back_every_later_query(http):
    http.replies = [(403, SECONDARY_LIMIT_BODY), (200, GOOD_BODY)]
    http.client.query("{ x }", attempts=1)
    assert http.clock.sleeps == []

    http.client.query("{ y }")  # Another worker's query: it must not hit the limit again.

    assert sum(http.clock.sleeps) == 60


@pytest.mark.parametrize("api", ["graphql", "rest"])
def test_permission_error_is_not_retried(http, api):
    http.replies = [(403, '{"message": "Resource not accessible by integration"}')]

    http.call(api)

    assert http.replies == [] and http.clock.sleeps == []


class FakeOrg:
    """An org that answers the index and workflow queries, recording what was checked."""

    points_spent = 0
    remaining = 5000

    def __init__(self):
        self.repos = {}
        self.checked = []
        self.index_down = False
        self.checks_down = False

    def add(self, name, workflows=True, pushed="2027-01-01T00:00:00Z", branch="main", **flags):
        self.repos[name] = {
            "name": name,
            "isArchived": False,
            "isDisabled": False,
            "isPrivate": False,
            "pushedAt": pushed,
            "defaultBranchRef": {"name": branch} if branch else None,
            "has": workflows,
            **flags,
        }

    def query(self, query, variables=None):
        if "organization(" in query:
            if self.index_down:
                return {"__error__": "HTTP 502"}
            # Pages of two, so that every test also pages.
            start = int((variables or {}).get("after", 0))
            names = sorted(self.repos)
            page = {
                "nodes": [self.repos[name] for name in names[start : start + 2]],
                "pageInfo": {"hasNextPage": start + 2 < len(names), "endCursor": str(start + 2)},
            }
            return {"data": {"organization": {"repositories": page}}}
        if self.checks_down:
            return {"__error__": "HTTP 502"}
        names = re.findall(r'(r\d+): repository\(owner: "apache", name: "([^"]+)"\)', query)
        self.checked += [name for _, name in names]
        tree = {"entries": [{"name": "ci.yml"}]}
        return {
            "data": {
                alias: {"workflows": tree if self.repos[name]["has"] else None}
                for alias, name in names
            }
        }


DAY_ONE = datetime(2027, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def org():
    org = FakeOrg()
    org.add("airflow")
    org.add("spark")
    org.add("no-actions", workflows=False)
    return org


@pytest.fixture
def load(status, reporter, org, tmp_path):
    """Read the cache `hours` after it was built; returns (repos, names checked)."""

    def load(hours=0):
        org.checked = []
        now = DAY_ONE + timedelta(hours=hours)
        cached = status.cached_repos(org, reporter, "apache", tmp_path / "c" / "repos.json", now)
        return (cached[0] if cached else None), sorted(org.checked)

    load.path = tmp_path / "c" / "repos.json"
    return load


def test_cache_is_built_then_reused_for_a_day(org, load):
    assert load() == (["airflow", "spark"], ["airflow", "no-actions", "spark"])

    org.index_down = org.checks_down = True  # Any query would now fail.

    assert load(23) == (["airflow", "spark"], [])


@pytest.mark.parametrize(
    "change, repos, checked",
    [
        (lambda org: None, ["airflow", "spark"], []),
        (lambda org: org.add("new"), ["airflow", "new", "spark"], ["new"]),
        (
            lambda org: org.add("no-actions", pushed="2027-01-02T00:00:00Z"),
            ["airflow", "no-actions", "spark"],
            ["no-actions"],
        ),
        (
            lambda org: org.add("spark", workflows=False, pushed="2027-01-02T00:00:00Z"),
            ["airflow"],
            ["spark"],
        ),
        (lambda org: org.add("spark", workflows=False, branch="site"), ["airflow"], ["spark"]),
        (lambda org: org.repos.pop("spark"), ["airflow"], []),
        (lambda org: org.add("spark", isArchived=True), ["airflow"], []),
        (lambda org: org.add("spark", isPrivate=True), ["airflow"], []),
        (lambda org: org.add("empty", branch=None), ["airflow", "spark"], []),
    ],
    ids="same new adopted dropped branch deleted archived private empty".split(),
)
def test_incremental_update_checks_only_what_changed(org, load, change, repos, checked):
    load()
    change(org)

    assert load(24) == (repos, checked)


def test_private_repos_never_reach_the_cache_file(org, load):
    org.add("secret", isPrivate=True)
    load()
    assert "secret" not in load.path.read_text()


def test_unarchived_repo_returns_without_a_push(org, load):
    org.add("spark", isArchived=True)
    load()
    org.add("spark")

    assert load(24) == (["airflow", "spark"], ["spark"])


def test_cache_is_rebuilt_after_a_month_of_updates(org, load):
    load()
    assert load(29 * 24)[1] == []
    assert load(30 * 24)[1] == ["airflow", "no-actions", "spark"]
    assert load(31 * 24)[1] == []


def test_failed_check_keeps_the_answer_and_is_retried_early(org, load):
    load()
    org.add("spark", workflows=False, pushed="2027-01-02T00:00:00Z")
    org.add("new")
    org.checks_down = True
    assert load(24)[0] == ["airflow", "spark"]

    org.checks_down = False

    assert load(27) == (["airflow", "new"], ["new", "spark"])


def test_failed_rebuild_check_is_retried_even_without_a_push(org, load):
    load()
    org.checks_down = True
    assert load(30 * 24)[0] == ["airflow", "spark"]
    org.checks_down = False

    assert load(30 * 24 + 3)[1] == ["airflow", "no-actions", "spark"]


def test_unlistable_org_leaves_the_cache_alone(org, load):
    load()
    before = load.path.read_text()
    org.index_down = True

    assert load(48)[0] == ["airflow", "spark"]
    assert load.path.read_text() == before


@pytest.mark.parametrize("content", ["", "{", "[]", '{"schema_version": 0}', "null"])
def test_unusable_cache_is_rebuilt(load, content):
    load.path.parent.mkdir()
    load.path.write_text(content)

    assert load() == (["airflow", "spark"], ["airflow", "no-actions", "spark"])


def test_no_cache_and_no_org_listing_falls_back(org, load):
    org.index_down = True

    assert load()[0] is None
    assert not load.path.exists()


@pytest.mark.parametrize(
    "flag", ["--repos-file=x", "--include-archived", "--delete-cached-projects", "--save-repos=x"]
)
def test_repo_cache_rejects_other_list_options(status, monkeypatch, flag):
    monkeypatch.setattr("sys.argv", ["x", "--repo-cache", "c.json", flag])
    with pytest.raises(SystemExit):
        status.parse_args()


@pytest.mark.parametrize("index_down", [False, True])
def test_main_sweeps_the_cached_list(status, monkeypatch, tmp_path, org, index_down):
    """With no cache to be had, the sweep still runs, on the stored list."""
    org.index_down = index_down
    stored = tmp_path / "stored.txt"
    stored.write_text("from-stored-list\n")
    swept = []
    monkeypatch.setattr(status, "GraphQLClient", lambda **_: org)
    monkeypatch.setattr(status, "resolve_token", lambda _: None)
    monkeypatch.setattr(status, "default_repos_file", lambda _: stored)
    monkeypatch.setattr(status, "run_batch", lambda *args: swept.extend(args[3]) or [])
    monkeypatch.setattr(
        "sys.argv", ["x", "--repo-cache", str(tmp_path / "c.json"), "--snapshot-dir", str(tmp_path / "s")]
    )

    assert status.main() == 0

    assert swept == (["from-stored-list"] if index_down else ["airflow", "spark"])
    (snapshot,) = (tmp_path / "s").iterdir()
    source = status.json.loads(snapshot.read_text())["repo_list"]["source"]
    assert (source == "cache") is not index_down


def test_partly_failed_first_build_falls_back_but_is_kept(status, monkeypatch, org, load):
    """A list with holes is worse than the stored one, yet what it learned saves work later."""
    monkeypatch.setattr(status, "WORKFLOW_CHECK_BATCH_SIZE", 1)
    answer = org.query
    monkeypatch.setattr(
        org, "query", lambda q, v=None: {"__error__": "502"} if '"spark"' in q else answer(q, v)
    )
    assert load() == (None, ["airflow", "no-actions"])
    monkeypatch.setattr(org, "query", answer)

    assert load(3) == (["airflow", "spark"], ["spark"])
