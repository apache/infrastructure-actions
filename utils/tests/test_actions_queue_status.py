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
