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
"""Tests for scripts/ci_notifications.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "ci_notifications", Path(__file__).with_name("ci_notifications.py")
)
cn = importlib.util.module_from_spec(_spec)
sys.modules["ci_notifications"] = cn
_spec.loader.exec_module(cn)

REPO = "apache/infrastructure-actions"
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


def _run(event="push", conclusion="success", branch="main", repo=REPO, url="https://x/run/1"):
    return {
        "event": event,
        "conclusion": conclusion,
        "head_branch": branch,
        "head_repository": {"full_name": repo},
        "html_url": url,
        "updated_at": "2026-12-18T10:00:00Z",
    }


# --- latest_main_run -------------------------------------------------------


def test_latest_main_run_takes_newest_main_run():
    runs = [_run(conclusion="failure", url="new"), _run(conclusion="success", url="old")]
    assert cn.latest_main_run(runs, REPO)["html_url"] == "new"


@pytest.mark.parametrize(
    "noise",
    [
        _run(event="pull_request", conclusion="failure"),
        _run(event="pull_request_review", conclusion="failure"),
        # A fork whose branch is also called main must not count.
        _run(repo="someone/infrastructure-actions", conclusion="failure"),
        _run(branch="feature", conclusion="failure"),
        _run(conclusion="cancelled"),
        _run(conclusion="skipped"),
        _run(conclusion=None),
    ],
)
def test_latest_main_run_ignores_runs_that_say_nothing_about_main(noise):
    runs = [noise, _run(conclusion="success", url="real")]
    assert cn.latest_main_run(runs, REPO)["html_url"] == "real"


def test_latest_main_run_none_when_no_main_run():
    assert cn.latest_main_run([_run(event="pull_request")], REPO) is None


# --- failing_workflows -----------------------------------------------------


def test_failing_workflows_reports_failed_conclusions_sorted():
    latest = {
        "zizmor": _run(conclusion="success"),
        "Update": _run(conclusion="failure", url="u"),
        "Canary": _run(conclusion="timed_out", url="c"),
        "Release": _run(conclusion="startup_failure", url="r"),
        "Idle": None,
    }
    failing = cn.failing_workflows(latest)
    assert [f["name"] for f in failing] == ["Canary", "Release", "Update"]
    assert failing[0] == {"name": "Canary", "url": "c", "conclusion": "timed_out"}


# --- capacity --------------------------------------------------------------


def test_count_patterns_counts_list_entries_only():
    text = "# header\n- a/b@1\n- c/d@*\n\n  - nested\n"
    assert cn.count_patterns(text) == 2


@pytest.mark.parametrize(
    ("count", "level"),
    [(0, "ok"), (799, "ok"), (800, "warning"), (949, "warning"), (950, "critical"), (1000, "critical")],
)
def test_capacity_level(count, level):
    assert cn.capacity_level(count, warn=800, critical=950) == level


def test_capacity_keys():
    assert cn.capacity_keys("ok") == []
    assert cn.capacity_keys("warning") == ["warning"]


# --- determine_action ------------------------------------------------------


def _state(failures, hours_ago=1):
    return {"failures": failures, "last_notified": (NOW - timedelta(hours=hours_ago)).isoformat()}


@pytest.mark.parametrize(
    ("current", "prev", "expected"),
    [
        ([], None, "skip"),
        ([], _state([]), "skip"),
        (["A"], None, "notify_new"),
        (["A"], _state([]), "notify_new"),
        (["A", "B"], _state(["A"]), "notify_new"),
        (["A"], _state(["A"], hours_ago=1), "skip"),
        (["A"], _state(["A"], hours_ago=24), "notify_reminder"),
        (["A"], {"failures": ["A"]}, "notify_new"),
        ([], _state(["A"]), "notify_recovery"),
    ],
)
def test_determine_action(current, prev, expected):
    assert cn.determine_action(current, prev, NOW, reminder_hours=24) == expected


def test_determine_action_survives_bad_timestamp():
    prev = {"failures": ["A"], "last_notified": "not-a-date"}
    assert cn.determine_action(["A"], prev, NOW, reminder_hours=24) == "notify_reminder"


def test_new_state_records_post_time():
    assert cn.new_state(["A"], NOW) == {"failures": ["A"], "last_notified": NOW.isoformat()}


# --- payloads --------------------------------------------------------------


def test_escape_neutralises_slack_control_sequences():
    assert cn.escape("<!channel> & <https://evil|x>") == "&lt;!channel&gt; &amp; &lt;https://evil|x&gt;"


def test_main_failures_payload_lists_each_failure_as_link():
    failing = [{"name": "Update <x>", "url": "https://github.com/r/1", "conclusion": "failure"}]
    payload = cn.main_failures_payload("notify_new", failing, REPO, "https://github.com")
    text = payload["blocks"][0]["text"]["text"]
    assert "<https://github.com/r/1|Update &lt;x&gt;>" in text
    assert payload["text"].startswith(":rotating_light:")
    # The fallback text is what notifications show; it carries no mrkdwn links.
    assert "https://github.com/r/1" not in payload["text"]


def test_main_failures_payload_recovery_and_reminder():
    rec = cn.main_failures_payload("notify_recovery", [], REPO, "https://github.com")
    assert rec["text"].startswith(":white_check_mark:")
    rem = cn.main_failures_payload(
        "notify_reminder", [{"name": "A", "url": "u", "conclusion": "failure"}], REPO, "https://github.com"
    )
    assert "Still failing" in rem["text"]


def test_main_failures_payload_stays_under_slack_section_limit():
    failing = [{"name": "W" * 80, "url": "https://github.com/" + "u" * 80, "conclusion": "failure"}] * 60
    payload = cn.main_failures_payload("notify_new", failing, REPO, "https://github.com")
    assert len(payload["blocks"][0]["text"]["text"]) <= cn.SECTION_LIMIT


@pytest.mark.parametrize(
    ("action", "level", "marker"),
    [
        ("notify_new", "warning", ":warning:"),
        ("notify_new", "critical", ":rotating_light:"),
        ("notify_reminder", "warning", ":warning:"),
        ("notify_recovery", "ok", ":white_check_mark:"),
    ],
)
def test_capacity_payload(action, level, marker):
    payload = cn.capacity_payload(action, level, 812, warn=800, critical=950, repo=REPO, server_url="https://github.com")
    assert payload["text"].startswith(marker)
    assert "812" in payload["text"]


# --- outputs ---------------------------------------------------------------


def test_write_outputs_uses_unique_delimiter(tmp_path):
    out = tmp_path / "out"
    cn.write_outputs(out, {"action": "skip", "payload": json.dumps({"text": "EOF\nx"})})
    content = out.read_text()
    assert "action<<" in content
    assert "EOF\\nx" in content


# --- previous state --------------------------------------------------------


WF = ".github/workflows/notify-main-failures.yml"


def _state_run(path=WF, event="schedule", branch="main", head_repo_id=1, repo_id=1):
    return {
        "path": path,
        "event": event,
        "head_branch": branch,
        "head_repository": {"id": head_repo_id},
        "repository": {"id": repo_id},
    }


@pytest.mark.parametrize(
    ("run", "trusted"),
    [
        (_state_run(), True),
        (_state_run(event="workflow_dispatch"), True),
        # A pull request, even one whose branch is called main, or one from a fork.
        (_state_run(event="pull_request"), False),
        (_state_run(head_repo_id=2), False),
        # Another workflow uploading an artifact under the same name.
        (_state_run(path=".github/workflows/pytest.yml"), False),
        # Our workflow dispatched from another branch.
        (_state_run(event="workflow_dispatch", branch="feature"), False),
    ],
)
def test_is_trusted_state_run(run, trusted):
    assert cn.is_trusted_state_run(run, WF) is trusted


def _zip_state(state):
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("state.json", json.dumps(state))
    return buf.getvalue()


def _fake_gh(monkeypatch, artifacts, runs, blobs):
    def gh_json(args):
        endpoint = next(a for a in args if a.startswith("repos/"))
        if endpoint.endswith("/actions/artifacts"):
            return {"artifacts": artifacts}
        return runs[int(endpoint.rsplit("/", 1)[1])]

    monkeypatch.setattr(cn, "gh_json", gh_json)
    monkeypatch.setattr(cn, "gh_bytes", lambda args: blobs[int(args[1].split("/")[-2])])


def test_read_previous_state_missing_artifact(monkeypatch):
    _fake_gh(monkeypatch, [], {}, {})
    assert cn.read_previous_state(REPO, "slack-state-x", WF) is None


def test_read_previous_state_expired_artifact(monkeypatch):
    _fake_gh(monkeypatch, [{"id": 1, "expired": True, "workflow_run": {"id": 10}}], {10: _state_run()}, {})
    assert cn.read_previous_state(REPO, "slack-state-x", WF) is None


def test_read_previous_state_reads_state_json(monkeypatch):
    state = {"failures": ["A"], "last_notified": "t"}
    _fake_gh(
        monkeypatch,
        [{"id": 7, "expired": False, "workflow_run": {"id": 10}}],
        {10: _state_run()},
        {7: _zip_state(state)},
    )
    assert cn.read_previous_state(REPO, "slack-state-x", WF) == state


def test_read_previous_state_skips_forged_artifact(monkeypatch):
    """A newer artifact from a pull request run must not silence notifications."""
    forged = {"failures": ["A"], "last_notified": "2999-01-01T00:00:00+00:00"}
    real = {"failures": [], "last_notified": "t"}
    _fake_gh(
        monkeypatch,
        [
            {"id": 8, "expired": False, "workflow_run": {"id": 20}},
            {"id": 7, "expired": False, "workflow_run": {"id": 10}},
        ],
        {20: _state_run(event="pull_request", head_repo_id=99), 10: _state_run()},
        {8: _zip_state(forged), 7: _zip_state(real)},
    )
    assert cn.read_previous_state(REPO, "slack-state-x", WF) == real


def test_read_previous_state_tolerates_api_errors(monkeypatch):
    def boom(args):
        raise cn.GhError("HTTP 500")

    monkeypatch.setattr(cn, "gh_json", boom)
    assert cn.read_previous_state(REPO, "slack-state-x", WF) is None


def test_workflow_paths_exist():
    root = Path(__file__).resolve().parent.parent
    for path in cn.WORKFLOWS.values():
        assert (root / path).is_file(), path
