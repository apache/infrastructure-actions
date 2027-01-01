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
import subprocess
from pathlib import Path
from unittest import mock

from verify_action_build.unreachable_commit import (
    UnreachableCommitAssessment,
    assess_unreachable_commit,
    commit_reachable,
)
from verify_action_build.verification import verify_single_action

from .test_verification import _build_in_docker_result

# dtolnay/rust-toolchain@4cda84d5: an old head of the `stable` branch, which
# dtolnay rebuilds on top of master and force-pushes, so no branch reaches it.
SHA = "4cda84d5c5c54efe2404f9d843567869ab1699d4"
PARENT = "2c7215f132e9ebf062739d9130488b56d53c060c"
BASE = "repos/dtolnay/rust-toolchain"


class FakeGitHub:
    def __init__(self, responses: dict):
        self.responses = responses
        self.calls: list[str] = []

    def _get(self, endpoint):
        self.calls.append(endpoint)
        return self.responses.get(endpoint)


def _responses(*, verified=True, login="dtolnay", author="dtolnay", compare="ahead", own_commits=True):
    return {
        f"{BASE}/commits/{SHA}": {
            "commit": {"verification": {"verified": verified, "reason": "valid" if verified else "unsigned"}},
            "committer": {"login": login} if login else None,
            "author": {"login": author},
            "parents": [{"sha": PARENT}],
        },
        BASE: {"default_branch": "master"},
        f"{BASE}/compare/{PARENT}...master": {"status": compare},
        f"{BASE}/commits?sha=master&author={login}&per_page=1": [{"sha": "x"}] if own_commits else [],
    }


def _assess(**kwargs):
    return assess_unreachable_commit("dtolnay", "rust-toolchain", SHA, FakeGitHub(_responses(**kwargs)))


class TestAssessUnreachableCommit:
    def test_force_pushed_upstream_commit_passes(self):
        result = _assess()
        assert result.ok
        assert "parent 2c7215f132e9 is on master" in result.findings
        assert "dtolnay has commits on master" in result.findings

    def test_unsigned_commit_fails(self):
        result = _assess(verified=False)
        assert not result.ok
        assert "signature not verified (unsigned)" in result.findings

    def test_parent_off_the_default_branch_fails(self):
        result = _assess(compare="diverged")
        assert not result.ok
        assert "no parent is on master" in result.findings

    def test_signer_without_commits_on_the_default_branch_fails(self):
        # A fork owner can sign an impostor commit with their own key and
        # base it on a real master commit; they have no commits upstream.
        result = _assess(login="forker", own_commits=False)
        assert not result.ok
        assert "forker has no commits on master" in result.findings

    def test_signature_without_a_github_account_fails(self):
        assert not _assess(login=None).ok

    def test_author_is_not_the_signer(self):
        # GitHub checks the signature against the committer; an impostor can
        # write any author.  A maintainer named as author proves nothing.
        result = _assess(login="forker", author="dtolnay", own_commits=False)
        assert not result.ok
        assert "signature verified by GitHub for committer forker" in result.findings

    def test_web_flow_signature_proves_no_identity(self):
        # GitHub signs commits made through its web UI or API as web-flow,
        # whatever author the caller names.
        result = _assess(login="web-flow")
        assert not result.ok
        assert any("web-flow" in f for f in result.findings)

    def test_api_failure_fails_closed(self):
        result = assess_unreachable_commit("dtolnay", "rust-toolchain", SHA, FakeGitHub({}))
        assert not result.ok
        assert result.findings == ["the GitHub API did not return the commit"]


class TestVerifySingleActionUnreachableCommit:
    def _run(self, *, reachable: bool, assessment: UnreachableCommitAssessment):
        # The same stack as test_verification's clean-rebuild test.
        patches = [
            mock.patch("verify_action_build.verification.parse_action_ref",
                       return_value=("dtolnay", "rust-toolchain", "", SHA)),
            mock.patch("verify_action_build.verification.find_approved_versions", return_value=[]),
            mock.patch("verify_action_build.verification.build_in_docker",
                       return_value=_build_in_docker_result()),
            mock.patch("verify_action_build.verification.diff_js_files", return_value=True),
            mock.patch("verify_action_build.verification.show_approved_versions", return_value=None),
            mock.patch("verify_action_build.verification.show_commits_between"),
            mock.patch("verify_action_build.verification.diff_approved_vs_new"),
            mock.patch("verify_action_build.verification.commit_reachable", return_value=reachable),
        ]
        assess = mock.patch(
            "verify_action_build.verification.assess_unreachable_commit",
            return_value=assessment,
        )
        for p in patches:
            p.start()
        assess_mock = assess.start()
        try:
            result = verify_single_action(f"dtolnay/rust-toolchain@{SHA}", gh=mock.Mock(), ci_mode=True)
        finally:
            assess.stop()
            for p in reversed(patches):
                p.stop()
        return result, assess_mock

    def test_reachable_commit_is_not_assessed(self):
        result, assess_mock = self._run(reachable=True, assessment=UnreachableCommitAssessment(False))
        assert assess_mock.call_count == 0
        assert result is True

    def test_traced_unreachable_commit_passes_with_warning(self):
        result, assess_mock = self._run(
            reachable=False, assessment=UnreachableCommitAssessment(True, ["signature verified"]),
        )
        assert assess_mock.call_count == 1
        assert result is True

    def test_untraced_unreachable_commit_fails(self):
        result, _ = self._run(
            reachable=False, assessment=UnreachableCommitAssessment(False, ["signature not verified"]),
        )
        assert result is False


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false",
         "-c", "tag.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


class TestCommitReachable:
    def _upstream(self, tmp_path):
        """A repo with a reachable commit, a tag, and one a force-push left behind."""
        repo = tmp_path / "upstream"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
        base = _git(repo, "rev-parse", "HEAD")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "tagged")
        _git(repo, "tag", "v1")
        tagged = _git(repo, "rev-parse", "HEAD")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "orphaned")
        orphaned = _git(repo, "rev-parse", "HEAD")
        _git(repo, "reset", "-q", "--hard", base)
        # Serve filters and any object by SHA, as GitHub does: a lazy fetch of
        # the orphaned commit would succeed, so the check must never make one.
        _git(repo, "config", "uploadpack.allowFilter", "true")
        _git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
        return f"file://{repo}", base, tagged, orphaned

    def test_branch_and_tag_commits_are_reachable(self, tmp_path):
        url, base, tagged, _ = self._upstream(tmp_path)
        assert commit_reachable(url, base)
        assert commit_reachable(url, tagged)

    def test_force_pushed_commit_is_unreachable(self, tmp_path):
        url, _, _, orphaned = self._upstream(tmp_path)
        assert not commit_reachable(url, orphaned)

    def test_clone_failure_counts_as_unreachable(self, tmp_path):
        assert not commit_reachable(f"file://{tmp_path}/missing", "a" * 40)


def test_dockerfile_fetches_unreachable_commit_by_sha():
    dockerfile = (
        Path(__file__).resolve().parents[2] / "verify_action_build" / "dockerfiles" / "build_action.Dockerfile"
    ).read_text()
    clone = dockerfile[dockerfile.index('RUN git clone "$REPO_URL"'):]
    clone = clone[: clone.index("\n\n")]
    assert 'git cat-file -e "$COMMIT_HASH^{commit}"' in clone
    assert 'git fetch --quiet origin "$COMMIT_HASH"' in clone
    assert "exit 1" in clone
