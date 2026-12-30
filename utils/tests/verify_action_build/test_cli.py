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
import os
import subprocess
from unittest import mock

import pytest

from verify_action_build.cli import main

from .test_pr_extraction import IN_PLACE_DIFF, NEW_SHA, PR_1585_DIFF, SYNC_9462538D_DIFF
from .test_security import _stderr_text


class TestMain:
    def test_no_args_shows_help_and_exits(self):
        with mock.patch("sys.argv", ["verify-action-build"]):
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == 1

    def test_missing_docker_exits(self):
        with mock.patch("sys.argv", ["verify-action-build", "org/repo@" + "a" * 40]):
            with mock.patch("shutil.which", return_value=None):
                with pytest.raises(SystemExit) as exc_info:
                    main()
                assert exc_info.value.code == 1

    def test_no_gh_without_token_exits(self):
        with mock.patch("sys.argv", ["verify-action-build", "--no-gh", "org/repo@" + "a" * 40]):
            with mock.patch("shutil.which", return_value="/usr/bin/docker"):
                with mock.patch.dict("os.environ", {}, clear=True):
                    with mock.patch("verify_action_build.cli.gh_auth_token", return_value=None):
                        with pytest.raises(SystemExit) as exc_info:
                            main()
                        assert exc_info.value.code == 1

    def test_no_gh_borrows_token_from_gh_cli(self):
        """With no token given, --no-gh should fall back to `gh auth token`."""
        with mock.patch("sys.argv", ["verify-action-build", "--no-gh", "org/repo@" + "a" * 40]):
            with mock.patch("shutil.which", return_value="/usr/bin/docker"):
                with mock.patch.dict("os.environ", {}, clear=True):
                    with mock.patch(
                        "verify_action_build.cli.gh_auth_token", return_value="ghp_borrowed"
                    ) as borrow:
                        with mock.patch("verify_action_build.cli.GitHubClient") as gh_cls:
                            with mock.patch(
                                "verify_action_build.cli.verify_single_action", return_value=True
                            ):
                                with pytest.raises(SystemExit) as exc_info:
                                    main()
            assert exc_info.value.code == 0
            assert gh_cls.call_args.kwargs["token"] == "ghp_borrowed"
            # Primed for the raw api.github.com calls the checks make, and reused by the
            # --no-gh branch — so the CLI is only shelled out to once.
            assert borrow.call_count == 1

    def test_env_token_primed_for_raw_api_calls(self):
        """A borrowed token also lands in the environment the security checks read."""
        seen = {}
        with mock.patch("sys.argv", ["verify-action-build", "org/repo@" + "a" * 40]):
            with mock.patch("shutil.which", return_value="/usr/bin/docker"):
                with mock.patch.dict("os.environ", {}, clear=True):
                    with mock.patch(
                        "verify_action_build.cli.gh_auth_token", return_value="ghp_borrowed"
                    ):
                        with mock.patch("verify_action_build.cli.GitHubClient"):
                            with mock.patch(
                                "verify_action_build.cli.verify_single_action",
                                side_effect=lambda *a, **k: seen.update(
                                    token=os.environ.get("GITHUB_TOKEN")
                                )
                                or True,
                            ):
                                with pytest.raises(SystemExit):
                                    main()
                    assert seen["token"] == "ghp_borrowed"

    def test_from_pr_with_no_added_refs_passes(self):
        removal_only_diff = (
            "diff --git a/actions.yml b/actions.yml\n"
            "--- a/actions.yml\n"
            "+++ b/actions.yml\n"
            "@@ -10,5 +10,0 @@\n"
            "-some-org/some-action:\n"
            "-  " + "a" * 40 + ":\n"
            "-    tag: v1.0.0\n"
        )
        with mock.patch("sys.argv", ["verify-action-build", "--from-pr", "999"]):
            with mock.patch("shutil.which", return_value="/usr/bin/docker"):
                with mock.patch(
                    "verify_action_build.cli.GitHubClient"
                ) as gh_cls:
                    gh_cls.return_value.get_pr_diff.return_value = removal_only_diff
                    with pytest.raises(SystemExit) as exc_info:
                        main()
                    assert exc_info.value.code == 0

    def _run_from_pr(self, diff):
        with mock.patch("sys.argv", ["verify-action-build", "--from-pr", "1585"]):
            with mock.patch("shutil.which", return_value="/usr/bin/docker"):
                with mock.patch(
                    "verify_action_build.cli.GitHubClient"
                ) as gh_cls:
                    gh_cls.return_value.get_pr_diff.return_value = diff
                    with pytest.raises(SystemExit) as exc_info:
                        main()
        return exc_info.value.code

    def test_from_pr_tag_pinned_pattern_entry_fails(self, capsys):
        assert self._run_from_pr(PR_1585_DIFF) == 1
        # The console writes to stderr and wraps long lines.
        out = " ".join(capsys.readouterr().err.split())
        assert "DigitalPebble/aspen@v1" in out
        assert "actions.yml instead" in out
        assert "nothing to verify" not in out

    def test_from_pr_unparsed_pattern_line_fails(self, capsys):
        diff = PR_1585_DIFF.replace("+- DigitalPebble/aspen@v1", "+[DigitalPebble/aspen@v1]")
        assert self._run_from_pr(diff) == 1
        assert "not a recognised" in " ".join(capsys.readouterr().err.split())

    def test_from_pr_wildcard_pattern_entry_is_a_note(self, capsys):
        diff = PR_1585_DIFF.replace("+- DigitalPebble/aspen@v1", "+- some-org/tool@*")
        assert self._run_from_pr(diff) == 0
        assert "some-org/tool@*" in " ".join(capsys.readouterr().err.split())

    def test_from_pr_in_place_replacement_is_verified(self):
        verified = []
        with mock.patch(
            "verify_action_build.cli.verify_single_action",
            side_effect=lambda ref, **k: verified.append(ref) or True,
        ):
            assert self._run_from_pr(IN_PLACE_DIFF) == 0
        assert verified == ["advanced-security/dismiss-alerts@" + NEW_SHA]

    def _run_three_refs(self, outcomes):
        """Run a PR adding three actions; each outcome is a result or an exception."""
        diff = (
            "diff --git a/actions.yml b/actions.yml\n"
            "--- a/actions.yml\n"
            "+++ b/actions.yml\n"
            "@@ -0,0 +1,9 @@\n"
        )
        for name, char in (("one", "1"), ("two", "2"), ("three", "3")):
            diff += f"+org/{name}:\n+  {char * 40}:\n+    tag: v1.0.0\n"
        with mock.patch(
            "verify_action_build.cli.verify_single_action", side_effect=outcomes,
        ) as verify:
            code = self._run_from_pr(diff)
        return code, [call.args[0].split("@")[0] for call in verify.call_args_list]

    def test_from_pr_checks_every_action_after_a_failure(self, capsys):
        code, verified = self._run_three_refs([False, True, False])
        assert code == 1
        assert verified == ["org/one", "org/two", "org/three"]
        summary = _stderr_text(capsys).split("2 of 3 actions failed verification")[1]
        assert "org/one@" in summary
        assert "org/two@" not in summary
        assert "org/three@" in summary

    @pytest.mark.parametrize(
        "error", [subprocess.CalledProcessError(1, ["docker", "build"]), SystemExit(0)],
    )
    def test_from_pr_error_in_one_action_fails_but_checks_the_rest(self, error, capsys):
        code, verified = self._run_three_refs([error, True, True])
        assert code == 1
        assert verified == ["org/one", "org/two", "org/three"]
        assert "1 of 3 actions failed verification" in _stderr_text(capsys)

    def test_from_pr_all_actions_pass(self, capsys):
        code, verified = self._run_three_refs([True, True, True])
        assert code == 0
        assert len(verified) == 3
        assert "failed verification" not in _stderr_text(capsys)

    def test_from_pr_unattributed_hash_fails(self, capsys):
        assert self._run_from_pr(SYNC_9462538D_DIFF) == 1
        out = _stderr_text(capsys)
        assert "e544b780808654ba8ceba5fb2fe2897103d92ff4" in out
        assert "cannot be verified" in out
        assert "nothing to verify" not in out

    def test_from_pr_unparseable_diff_fails(self, capsys):
        diff = IN_PLACE_DIFF.replace("@@ -44,7 +44,7 @@", "@@ -44,5 +44,5 @@")
        assert self._run_from_pr(diff) == 1
        out = _stderr_text(capsys)
        assert "could not be parsed" in out
        assert "nothing to verify" not in out

    def test_from_pr_when_diff_fetch_fails_errors(self):
        with mock.patch("sys.argv", ["verify-action-build", "--from-pr", "999"]):
            with mock.patch("shutil.which", return_value="/usr/bin/docker"):
                with mock.patch(
                    "verify_action_build.cli.GitHubClient"
                ) as gh_cls:
                    gh_cls.return_value.get_pr_diff.return_value = None
                    with pytest.raises(SystemExit) as exc_info:
                        main()
                    assert exc_info.value.code == 1
