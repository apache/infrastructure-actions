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

import ast
from datetime import date, timedelta
from pathlib import Path

import pytest

import nested_expiry
from gateway import write_yaml
from nested_expiry import (
    ReadError,
    extend_nested_actions,
    extend_nested_refs,
    fetch_definition,
    nested_uses,
)

TODAY = date(2026, 12, 30)
LIMIT = TODAY + timedelta(weeks=12)
SOON = date(2027, 1, 3)

OUTER, OUTER_2, MIDDLE, INNER = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)


def composite(*uses: str) -> str:
    steps = "".join(f"    - uses: {u}\n" for u in uses)
    return f"runs:\n  using: composite\n  steps:\n    - run: 'true'\n      shell: bash\n{steps}"


def fetcher(definitions: dict[str, str]):
    """Serve the given definitions; every other action uses nothing."""
    return lambda name, ref: definitions.get(f"{name}@{ref}", "runs:\n  using: node24\n")


def test_extends_nested_ref_of_current_version():
    # helm/chart-testing-action v2.9.0 pins setup-uv v10.2.0, see #1712.
    actions = {
        "helm/chart-testing-action": {OUTER: {"tag": "v2.9.0"}},
        "astral-sh/setup-uv": {INNER: {"tag": "v10.2.0", "expires_at": SOON}},
    }
    fetch = fetcher({f"helm/chart-testing-action@{OUTER}": composite(f"astral-sh/setup-uv@{INNER}")})
    result = extend_nested_refs(actions, TODAY, fetch)
    assert actions["astral-sh/setup-uv"][INNER] == {"tag": "v10.2.0", "expires_at": LIMIT}
    assert len(result.extended) == 1
    assert not result.problems
    assert extend_nested_refs(actions, TODAY, fetch).extended == []


def run_pair(outer: dict | None, inner: dict | None):
    actions = {"o/outer": {OUTER: outer}, "o/inner": {INNER: inner}}
    result = extend_nested_refs(actions, TODAY, fetcher({f"o/outer@{OUTER}": composite(f"o/inner@{INNER}")}))
    return actions["o/inner"][INNER], result


def test_follows_expiry_of_outer_action():
    outer_expiry = TODAY + timedelta(weeks=6)
    inner, _ = run_pair({"expires_at": outer_expiry}, {"expires_at": SOON})
    assert inner["expires_at"] == outer_expiry


def test_extends_by_at_most_twelve_weeks():
    inner, _ = run_pair({"expires_at": TODAY + timedelta(weeks=30)}, {"expires_at": SOON})
    assert inner["expires_at"] == LIMIT


@pytest.mark.parametrize("outer_expiry", [TODAY + timedelta(days=1), SOON])
def test_outer_action_expires_first(outer_expiry):
    inner, result = run_pair({"expires_at": outer_expiry}, {"expires_at": SOON})
    assert inner["expires_at"] == SOON
    assert not result.extended and not result.problems


@pytest.mark.parametrize("weeks, extended", [(4, True), (5, False)])
def test_only_extends_close_to_expiry(weeks, extended):
    _, result = run_pair({}, {"expires_at": TODAY + timedelta(weeks=weeks)})
    assert bool(result.extended) is extended


@pytest.mark.parametrize("inner", [None, {}, {"keep": True}, {"keep": True, "expires_at": SOON}])
def test_leaves_entries_without_end_date_alone(inner):
    before = None if inner is None else dict(inner)
    after, result = run_pair(None, inner)
    assert after == before
    assert not result.extended and not result.problems


def test_kept_outer_action_needs_nested_ref_indefinitely():
    inner, _ = run_pair({"keep": True, "expires_at": SOON}, {"expires_at": SOON})
    assert inner["expires_at"] == LIMIT


def test_no_extend():
    inner, result = run_pair({}, {"expires_at": SOON, "no_extend": True})
    assert inner["expires_at"] == SOON
    assert not result.extended and not result.problems
    assert len(result.opted_out) == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_two_levels(reverse, tmp_path):
    entries = [
        ("o/outer", {OUTER: {}}),
        ("o/middle", {MIDDLE: {"expires_at": SOON}}),
        ("o/inner", {INNER: {"expires_at": SOON}}),
    ]
    actions = dict(reversed(entries) if reverse else entries)
    result = extend_nested_refs(
        actions,
        TODAY,
        fetcher({
            f"o/outer@{OUTER}": composite(f"o/middle@{MIDDLE}"),
            f"o/middle@{MIDDLE}": composite(f"o/inner@{INNER}"),
        }),
    )
    assert actions["o/middle"][MIDDLE]["expires_at"] == LIMIT
    assert actions["o/inner"][INNER]["expires_at"] == LIMIT
    assert len(result.extended) == 2
    write_yaml(tmp_path / "actions.yml", actions)
    text = (tmp_path / "actions.yml").read_text()
    assert text.count(f"expires_at: {LIMIT}") == 2


@pytest.mark.parametrize("first, second", [(5, 9), (9, 5)])
def test_latest_user_wins(first, second):
    actions = {
        "o/outer": {
            OUTER: {"expires_at": TODAY + timedelta(weeks=first)},
            OUTER_2: {"expires_at": TODAY + timedelta(weeks=second)},
        },
        "o/inner": {INNER: {"expires_at": SOON}},
    }
    uses = composite(f"o/inner@{INNER}")
    result = extend_nested_refs(
        actions, TODAY, fetcher({f"o/outer@{OUTER}": uses, f"o/outer@{OUTER_2}": uses})
    )
    assert actions["o/inner"][INNER]["expires_at"] == TODAY + timedelta(weeks=9)
    assert len(result.extended) == 1
    assert f"{SOON} -> " in result.extended[0]


def test_reports_missing_and_never_adds():
    actions = {"o/outer": {OUTER: {}}, "o/inner": {MIDDLE: {}}}
    result = extend_nested_refs(actions, TODAY, fetcher({f"o/outer@{OUTER}": composite(f"o/inner@{INNER}")}))
    assert actions == {"o/outer": {OUTER: {}}, "o/inner": {MIDDLE: {}}}
    assert result.problems == [f"o/outer@{OUTER}: needs o/inner@{INNER}, which is not on the list"]


def test_expired_nested_ref_is_reported_not_revived():
    inner, result = run_pair({}, {"expires_at": TODAY})
    assert inner["expires_at"] == TODAY
    assert len(result.problems) == 1


def test_expired_outer_action_is_ignored():
    inner, result = run_pair({"expires_at": TODAY}, {"expires_at": SOON})
    assert inner["expires_at"] == SOON
    assert not result.problems


def test_trusted_wildcard_and_case():
    actions = {
        "o/outer": {OUTER: {}},
        "o/any": {"*": {"keep": True}},
        "o/inner": {INNER: {"expires_at": SOON}},
    }
    uses = composite("actions/checkout@v7", "o/any@v1", f"O/Inner@{INNER}")
    result = extend_nested_refs(actions, TODAY, fetcher({f"o/outer@{OUTER}": uses}))
    assert not result.problems
    assert actions["o/inner"][INNER]["expires_at"] == LIMIT


def test_trusted_owners_match_allowlist_check():
    source = Path(__file__).parent.parent / "allowlist-check" / "check_asf_allowlist.py"
    values = [
        ast.literal_eval(node.value)
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == "TRUSTED_OWNERS"
    ]
    assert values == [nested_expiry.TRUSTED_OWNERS]


@pytest.mark.parametrize(
    "entry, details, covered",
    [
        ("R-lib/actions/*", {"keep": True}, True),
        ("R-lib/actions/*", {"expires_at": SOON}, True),
        ("R-lib/actions/*", {"expires_at": TODAY}, False),
        ("r-lib/other/*", {"keep": True}, False),
    ],
)
def test_wildcard_names(entry, details, covered):
    actions = {"o/outer": {OUTER: {}}, entry: {"*": details}}
    uses = composite("r-lib/actions/setup-r@v2")
    result = extend_nested_refs(actions, TODAY, fetcher({f"o/outer@{OUTER}": uses}))
    assert (not result.problems) is covered


@pytest.mark.parametrize("wildcard, extended", [({"expires_at": TODAY + timedelta(weeks=2)}, True), ({}, False)])
def test_expiring_wildcard_does_not_hide_exact_entry(wildcard, extended):
    actions = {"o/outer": {OUTER: {}}, "o/inner": {"*": wildcard, INNER: {"expires_at": SOON}}}
    result = extend_nested_refs(actions, TODAY, fetcher({f"o/outer@{OUTER}": composite(f"o/inner@{INNER}")}))
    assert bool(result.extended) is extended
    assert not result.problems


@pytest.mark.parametrize("content", ["runs: !!bool foo", "runs: " + "[" * 3000, "- a"])
def test_malformed_definition_does_not_stop_the_others(content):
    actions = {
        "o/broken": {OUTER_2: {}},
        "o/outer": {OUTER: {}},
        "o/inner": {INNER: {"expires_at": SOON}},
    }
    definitions = {f"o/broken@{OUTER_2}": content, f"o/outer@{OUTER}": composite(f"o/inner@{INNER}")}
    result = extend_nested_refs(actions, TODAY, fetcher(definitions))
    assert len(result.extended) == 1
    assert len(result.problems) == 1 and result.problems[0].startswith(f"o/broken@{OUTER_2}: ")


def test_self_repository_reference_cannot_leave_the_repository():
    fetched = []

    def fetch(name, ref):
        fetched.append(name)
        return composite("$/../../other/repo")

    result = extend_nested_refs({"o/outer": {OUTER: {}}}, TODAY, fetch)
    assert fetched == ["o/outer"]
    assert len(result.problems) == 1


def test_extend_nested_actions_writes_files(tmp_path):
    soon = date.today() + timedelta(days=4)
    path, problems = tmp_path / "actions.yml", tmp_path / "problems.txt"
    text = f"""o/outer:
  {OUTER}:
    tag: v1
# keep this comment
o/inner:
  {INNER}:
    expires_at: {soon}
"""
    path.write_text(text)
    fetch = fetcher({f"o/outer@{OUTER}": composite(f"o/inner@{INNER}", "o/missing@v1")})
    extend_nested_actions(path, problems, fetch)
    assert path.read_text() == text.replace(str(soon), str(date.today() + timedelta(weeks=12)))
    assert problems.read_text() == f"o/outer@{OUTER}: needs o/missing@v1, which is not on the list\n"

    extend_nested_actions(path, problems, fetcher({}))
    assert problems.read_text() == ""


def test_failed_read_is_reported_and_others_continue():
    actions = {
        "o/broken": {OUTER_2: {}},
        "o/outer": {OUTER: {}},
        "o/inner": {INNER: {"expires_at": SOON}},
    }

    def fetch(name, ref):
        if name == "o/broken":
            raise ReadError("HTTP 500")
        return fetcher({f"o/outer@{OUTER}": composite(f"o/inner@{INNER}")})(name, ref)

    result = extend_nested_refs(actions, TODAY, fetch)
    assert len(result.extended) == 1
    assert len(result.problems) == 1 and "HTTP 500" in result.problems[0]


def test_wildcards_and_docker_entries_are_not_fetched():
    def fetch(name, ref):
        raise AssertionError(f"fetched {name}@{ref}")

    actions = {"o/any": {"*": {"keep": True}}, "docker://o/image": {f"sha256:{'a' * 64}": {}}}
    assert not extend_nested_refs(actions, TODAY, fetch).problems


def test_follows_self_repository_references():
    # carabiner-dev/actions uses `$/`; `o/outer/part` is deliberately not on the list.
    actions = {
        "o/outer/main": {OUTER: {}},
        "o/inner": {INNER: {"expires_at": SOON}},
    }
    result = extend_nested_refs(
        actions,
        TODAY,
        fetcher({
            f"o/outer/main@{OUTER}": composite("$/part"),
            f"o/outer/part@{OUTER}": composite("$/main", f"o/inner@{INNER}"),
        }),
    )
    assert not result.problems
    assert actions["o/inner"][INNER]["expires_at"] == LIMIT


def test_downloaded_text_cannot_add_log_lines():
    actions = {"o/outer": {OUTER: {}}}
    content = 'runs:\n  steps:\n    - uses: "o/x@v1\\n::error::##[error]fake"\n'
    result = extend_nested_refs(actions, TODAY, fetcher({f"o/outer@{OUTER}": content}))
    assert len(result.problems) == 1
    assert "\n" not in result.problems[0] and "##[" not in result.problems[0]


def test_nested_uses():
    content = """
description: |
  Example:
    - uses: not/real@v1
runs:
  steps:
    # - uses: commented/out@v1
    - uses: o/a@v1  # v1
    - uses: ./local
    - uses: docker://alpine
    - uses: o/a@v1
"""
    assert nested_uses(content) == ["o/a@v1"]


def test_nested_uses_of_reusable_workflow():
    content = """
jobs:
  call:
    uses: o/r/.github/workflows/w.yml@v1
  build:
    steps:
      - uses: o/b@v2
"""
    assert nested_uses(content) == ["o/r/.github/workflows/w.yml@v1", "o/b@v2"]


@pytest.mark.parametrize("content", ["", "- a", "a: [", "runs: 2026-99-99"])
def test_nested_uses_unreadable(content):
    if content.startswith("runs"):
        # A malformed date must not escape as an unexpected exception.
        try:
            nested_uses(content)
        except ReadError:
            pass
    else:
        with pytest.raises(ReadError):
            nested_uses(content)


class Response:
    def __init__(self, status_code, text=""):
        self.status_code, self.text, self.ok = status_code, text, status_code < 400


def serve(monkeypatch, *responses):
    urls = []
    queue = list(responses)

    def get(url, timeout):
        urls.append(url)
        return queue.pop(0)

    monkeypatch.setattr(nested_expiry.requests, "get", get)
    monkeypatch.setattr(nested_expiry.time, "sleep", lambda _: None)
    return urls


def test_fetch_falls_back_to_yaml_extension(monkeypatch):
    urls = serve(monkeypatch, Response(404), Response(200, "x"))
    assert fetch_definition("o/r/sub", OUTER) == "x"
    assert [u.rsplit(OUTER, 1)[1] for u in urls] == ["/sub/action.yml", "/sub/action.yaml"]


def test_fetch_retries_server_errors(monkeypatch):
    serve(monkeypatch, Response(500), Response(429), Response(200, "x"))
    assert fetch_definition("o/r", OUTER) == "x"


def test_fetch_tells_missing_from_failed(monkeypatch):
    serve(monkeypatch, *[Response(404)] * 4)
    with pytest.raises(ReadError, match="no action.yml"):
        fetch_definition("o/r", OUTER)
    serve(monkeypatch, *[Response(500)] * nested_expiry.FETCH_ATTEMPTS)
    with pytest.raises(ReadError, match="HTTP 500"):
        fetch_definition("o/r", OUTER)


def test_fetch_accepts_dockerfile_only_action(monkeypatch):
    serve(monkeypatch, Response(404), Response(404), Response(200, "FROM scratch"))
    assert nested_uses(fetch_definition("o/r", OUTER)) == []
