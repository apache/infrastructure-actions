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
import shutil
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import datetime

import ruyaml

from check_asf_allowlist import (
    apply_lockfile,
    build_gh_pr_command,
    collect_action_refs,
    find_action_refs,
    is_allowed,
    load_allowlist,
    load_expiry_map,
    main,
    upcoming_expiry_warnings,
)
from insert_actions import insert_actions


class TestFindActionRefs(unittest.TestCase):
    """Tests for recursive uses: extraction from parsed YAML trees."""

    def test_simple_step(self):
        tree = {"jobs": {"build": {"steps": [{"uses": "actions/checkout@v4"}]}}}
        self.assertEqual(list(find_action_refs(tree)), ["actions/checkout@v4"])

    def test_multiple_steps(self):
        tree = {
            "jobs": {
                "build": {
                    "steps": [
                        {"uses": "actions/checkout@v4"},
                        {"run": "echo hello"},
                        {"uses": "actions/setup-python@v5"},
                    ]
                }
            }
        }
        refs = list(find_action_refs(tree))
        self.assertEqual(refs, ["actions/checkout@v4", "actions/setup-python@v5"])

    def test_multiple_jobs(self):
        tree = {
            "jobs": {
                "build": {"steps": [{"uses": "actions/checkout@v4"}]},
                "test": {"steps": [{"uses": "actions/setup-java@v4"}]},
            }
        }
        refs = list(find_action_refs(tree))
        self.assertIn("actions/checkout@v4", refs)
        self.assertIn("actions/setup-java@v4", refs)

    def test_no_uses(self):
        tree = {"jobs": {"build": {"steps": [{"run": "echo hello"}]}}}
        self.assertEqual(list(find_action_refs(tree)), [])

    def test_empty_tree(self):
        self.assertEqual(list(find_action_refs({})), [])
        self.assertEqual(list(find_action_refs([])), [])
        self.assertEqual(list(find_action_refs(None)), [])

    def test_reusable_workflow(self):
        tree = {
            "jobs": {
                "call-workflow": {
                    "uses": "org/repo/.github/workflows/reusable.yml@main"
                }
            }
        }
        refs = list(find_action_refs(tree))
        self.assertEqual(refs, ["org/repo/.github/workflows/reusable.yml@main"])

    def test_deeply_nested(self):
        tree = {"a": {"b": {"c": {"d": [{"uses": "deep/action@v1"}]}}}}
        self.assertEqual(list(find_action_refs(tree)), ["deep/action@v1"])

    def test_uses_non_string_ignored(self):
        """uses: with a non-string value (e.g., int) should be ignored."""
        tree = {"jobs": {"build": {"steps": [{"uses": 42}]}}}
        self.assertEqual(list(find_action_refs(tree)), [])


class TestIsAllowed(unittest.TestCase):
    """Tests for allowlist matching logic."""

    def setUp(self):
        self.allowlist = [
            "astral-sh/setup-uv@681c641aba71e4a1c380be3ab5e12ad51f415867",
            "codecov/codecov-action@*",
            "golangci/*@*",
        ]

    def test_trusted_owner_actions(self):
        self.assertTrue(is_allowed("actions/checkout@v4", self.allowlist))

    def test_trusted_owner_github(self):
        self.assertTrue(is_allowed("github/codeql-action/init@v3", self.allowlist))

    def test_trusted_owner_apache(self):
        self.assertTrue(
            is_allowed("apache/infrastructure-actions/stash@main", self.allowlist)
        )

    def test_exact_sha_match(self):
        self.assertTrue(
            is_allowed(
                "astral-sh/setup-uv@681c641aba71e4a1c380be3ab5e12ad51f415867",
                self.allowlist,
            )
        )

    def test_exact_sha_no_match(self):
        self.assertFalse(
            is_allowed(
                "astral-sh/setup-uv@0000000000000000000000000000000000000000",
                self.allowlist,
            )
        )

    def test_wildcard_ref(self):
        self.assertTrue(
            is_allowed("codecov/codecov-action@v4", self.allowlist)
        )
        self.assertTrue(
            is_allowed(
                "codecov/codecov-action@abc123def456",
                self.allowlist,
            )
        )

    def test_wildcard_repo_and_ref(self):
        self.assertTrue(
            is_allowed("golangci/golangci-lint-action@abc123", self.allowlist)
        )
        self.assertTrue(
            is_allowed("golangci/some-other-action@v1", self.allowlist)
        )

    def test_owner_casing_is_ignored(self):
        # apache/infrastructure-actions#1304: GitHub resolves owner and repo
        # identifiers case-insensitively, but fnmatch applies os.path.normcase,
        # which is identity on POSIX. apache/sedona-spatialbench was rejected
        # for writing the canonical "Swatinem" against a lower-cased entry.
        allowlist = ["swatinem/rust-cache@*"]
        self.assertTrue(is_allowed("Swatinem/rust-cache@v2", allowlist))
        self.assertTrue(is_allowed("swatinem/rust-cache@v2", allowlist))

    def test_owner_casing_is_ignored_in_the_entry(self):
        # The same holds the other way round: a capitalised entry must accept
        # the lower-cased form a consumer may have written.
        allowlist = ["Swatinem/rust-cache@*"]
        self.assertTrue(is_allowed("swatinem/rust-cache@v2", allowlist))

    def test_trusted_owner_casing_is_ignored(self):
        self.assertTrue(is_allowed("Actions/checkout@v4", self.allowlist))
        self.assertTrue(is_allowed("GitHub/codeql-action/init@v3", self.allowlist))

    def test_ref_casing_still_matters(self):
        # Precision guard: only owner/repo folds. Tags and SHAs are
        # case-sensitive on GitHub, so an exactly-pinned ref must not match
        # a ref that differs only in case.
        allowlist = ["owner/action@v1.0.0-RC1"]
        self.assertTrue(is_allowed("owner/action@v1.0.0-RC1", allowlist))
        self.assertFalse(is_allowed("owner/action@v1.0.0-rc1", allowlist))

    def test_repo_casing_does_not_leak_across_repos(self):
        # Precision guard: folding case must not make a different repo match.
        allowlist = ["swatinem/rust-cache@*"]
        self.assertFalse(is_allowed("Swatinem/rust-cache-evil@v2", allowlist))
        self.assertFalse(is_allowed("evil/rust-cache@v2", allowlist))

    def test_not_allowed(self):
        self.assertFalse(
            is_allowed("evil-org/evil-action@v1", self.allowlist)
        )

    def test_empty_allowlist(self):
        self.assertFalse(is_allowed("some/action@v1", []))

    def test_owner_only_no_slash(self):
        """An action ref that is just an owner name (edge case) should still work."""
        self.assertFalse(is_allowed("random", self.allowlist))


class TestLoadAllowlist(unittest.TestCase):
    """Tests for loading allowlist from a YAML file."""

    def test_load_valid_file(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            f.write("- owner/action@abc123\n- other/action@*\n")
            f.flush()
            result = load_allowlist(f.name)
        os.unlink(f.name)
        self.assertEqual(result, ["owner/action@abc123", "other/action@*"])

    def test_load_empty_file(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as f:
            f.write("")
            f.flush()
            result = load_allowlist(f.name)
        os.unlink(f.name)
        self.assertEqual(result, [])


class TestCollectActionRefs(unittest.TestCase):
    """Tests for collecting action refs from workflow files."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.github_dir = os.path.join(self.tmpdir, ".github", "workflows")
        os.makedirs(self.github_dir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _write_workflow(self, filename, content):
        filepath = os.path.join(self.github_dir, filename)
        with open(filepath, "w") as f:
            f.write(textwrap.dedent(content))
        return filepath

    def test_collects_refs(self):
        self._write_workflow(
            "ci.yml",
            """\
            name: CI
            on: push
            jobs:
              build:
                runs-on: ubuntu-latest
                steps:
                  - uses: actions/checkout@v4
                  - uses: codecov/codecov-action@v4
            """,
        )
        scan_glob = os.path.join(self.tmpdir, ".github/**/*.yml")
        refs = collect_action_refs(scan_glob)
        self.assertIn("actions/checkout@v4", refs)
        self.assertIn("codecov/codecov-action@v4", refs)

    def test_skips_local_refs(self):
        self._write_workflow(
            "ci.yml",
            """\
            name: CI
            on: push
            jobs:
              build:
                runs-on: ubuntu-latest
                steps:
                  - uses: ./local-action
                  - uses: actions/checkout@v4
                  - uses: $/local-self-repo-action
            """,
        )
        scan_glob = os.path.join(self.tmpdir, ".github/**/*.yml")
        refs = collect_action_refs(scan_glob)
        self.assertNotIn("./local-action", refs)
        self.assertIn("actions/checkout@v4", refs)

    def test_skips_docker_refs(self):
        self._write_workflow(
            "ci.yml",
            """\
            name: CI
            on: push
            jobs:
              build:
                runs-on: ubuntu-latest
                steps:
                  - uses: docker://alpine:3.18
                  - uses: actions/checkout@v4
            """,
        )
        scan_glob = os.path.join(self.tmpdir, ".github/**/*.yml")
        refs = collect_action_refs(scan_glob)
        self.assertNotIn("docker://alpine:3.18", refs)
        self.assertIn("actions/checkout@v4", refs)

    def test_empty_yaml(self):
        self._write_workflow("empty.yml", "")
        scan_glob = os.path.join(self.tmpdir, ".github/**/*.yml")
        refs = collect_action_refs(scan_glob)
        self.assertEqual(refs, {})

    def test_invalid_yaml_errors(self):
        self._write_workflow("bad.yml", ":\n  - :\n  invalid: [")
        scan_glob = os.path.join(self.tmpdir, ".github/**/*.yml")
        with self.assertRaises(SystemExit):
            collect_action_refs(scan_glob)

    def test_tracks_multiple_files(self):
        self._write_workflow(
            "ci.yml",
            """\
            name: CI
            on: push
            jobs:
              build:
                runs-on: ubuntu-latest
                steps:
                  - uses: actions/checkout@v4
            """,
        )
        self._write_workflow(
            "release.yml",
            """\
            name: Release
            on: push
            jobs:
              release:
                runs-on: ubuntu-latest
                steps:
                  - uses: actions/checkout@v4
            """,
        )
        scan_glob = os.path.join(self.tmpdir, ".github/**/*.yml")
        refs = collect_action_refs(scan_glob)
        self.assertEqual(len(refs["actions/checkout@v4"]), 2)

    def test_no_matching_files(self):
        scan_glob = os.path.join(self.tmpdir, ".github/**/*.yml")
        # no files written — github_dir exists but is empty
        refs = collect_action_refs(scan_glob)
        self.assertEqual(refs, {})


class TestInsertActions(unittest.TestCase):
    """Tests for the insert_actions helper script."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.actions_yml = os.path.join(self.tmpdir, "actions.yml")

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def test_inserts_alphabetically(self):
        with open(self.actions_yml, "w") as f:
            f.write("aaa/action:\n  'sha1':\n    keep: true\nzzz/action:\n  'sha2':\n    keep: true\n")
        insert_actions(self.actions_yml, ["mmm/middle@sha3"])
        content = open(self.actions_yml).read()
        lines = content.splitlines()
        top_keys = [l for l in lines if not l.startswith(" ") and l.endswith(":")]
        self.assertEqual(top_keys, ["aaa/action:", "mmm/middle:", "zzz/action:"])

    def test_does_not_overwrite_existing(self):
        with open(self.actions_yml, "w") as f:
            f.write("org/action:\n  'existing-sha':\n    keep: true\n")
        insert_actions(self.actions_yml, ["org/action@new-sha"])
        content = open(self.actions_yml).read()
        self.assertIn("existing-sha", content)
        self.assertNotIn("new-sha", content)

    def test_multiple_refs_same_action(self):
        with open(self.actions_yml, "w") as f:
            f.write("")
        insert_actions(self.actions_yml, ["org/act@sha1", "org/act@sha2"])
        content = open(self.actions_yml).read()
        self.assertIn("sha1", content)
        self.assertIn("sha2", content)
        self.assertEqual(content.count("org/act:"), 1)

    def test_case_insensitive_sort(self):
        with open(self.actions_yml, "w") as f:
            f.write("Bbb/action:\n  'sha1':\n    keep: true\n")
        insert_actions(self.actions_yml, ["aaa/action@sha2"])
        content = open(self.actions_yml).read()
        self.assertTrue(content.index("aaa/action:") < content.index("Bbb/action:"))


class TestBuildGhPrCommand(unittest.TestCase):
    """Tests for the generated gh PR command."""

    def test_single_action(self):
        script = build_gh_pr_command(
            "evil-org/evil-action", ["evil-org/evil-action@abc123"], "apache/test-repo"
        )
        self.assertIn("gh repo fork apache/infrastructure-actions --clone", script)
        self.assertIn("allowlist-add-evil-org-evil-action", script)
        self.assertIn("insert_actions.py", script)
        self.assertIn("evil-org/evil-action@abc123", script)
        self.assertIn("gh pr create --repo apache/infrastructure-actions", script)
        self.assertIn("apache/test-repo", script)

    def test_no_repo_name(self):
        script = build_gh_pr_command(
            "some-org/some-action", ["some-org/some-action@sha1"], ""
        )
        self.assertNotIn("Needed by:", script)

    def test_multiple_shas_same_action(self):
        script = build_gh_pr_command(
            "org/action", ["org/action@sha1", "org/action@sha2"], ""
        )
        self.assertIn("org/action@sha1", script)
        self.assertIn("org/action@sha2", script)
        self.assertIn("allowlist-add-org-action", script)

    def test_downloads_inserter_from_raw_github(self):
        """The generated script must download insert_actions.py."""
        script = build_gh_pr_command(
            "zoo/action", ["zoo/action@abc123"], ""
        )
        self.assertIn(
            "https://raw.githubusercontent.com/apache/infrastructure-actions/"
            "main/allowlist-check/insert_actions.py",
            script,
        )
        self.assertIn("curl -fsSL", script)
        self.assertIn("python3 -", script)


APPROVED_SHA = "1c37ad07" + "0" * 32
UNAPPROVED_SHA = "ae62891f" + "0" * 32
NESTED_SHA = "59d89421" + "0" * 32


class TestApplyLockfile(unittest.TestCase):
    """Tests for resolving workflow refs through actions.lock."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.workflows = os.path.join(self.tmpdir, ".github", "workflows")
        os.makedirs(self.workflows)
        self.lockfile = os.path.join(self.workflows, "actions.lock")
        self.ci = os.path.join(self.workflows, "ci.yml")
        self.other = os.path.join(self.workflows, "other.yml")

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _write_lock(self, content):
        with open(self.lockfile, "w") as f:
            f.write(textwrap.dedent(content))

    def _standard_lock(self):
        self._write_lock(
            f"""\
            version: 'v0.0.3'
            workflows:
                '.github/workflows/ci.yml':
                    - 'astral-sh/setup-uv@v10.3.0'
            dependencies:
                'astral-sh/setup-uv@v10.3.0':
                    ref: 'v10.3.0'
                    commit: 'sha1-{APPROVED_SHA}'
                    uses:
                        - 'some/nested@{NESTED_SHA}'
                'some/nested@{NESTED_SHA}':
                    ref: 'v1.0.0'
                    commit: 'sha1-{NESTED_SHA}'
            """
        )

    def test_missing_lockfile_is_noop(self):
        refs = {"astral-sh/setup-uv@v10.3.0": [self.ci]}
        resolved, locked_from = apply_lockfile(refs, self.lockfile)
        self.assertEqual(resolved, refs)
        self.assertEqual(locked_from, {})

    def test_locked_ref_resolves_to_commit(self):
        self._standard_lock()
        refs = {"astral-sh/setup-uv@v10.3.0": [self.ci]}
        resolved, locked_from = apply_lockfile(refs, self.lockfile)
        target = f"astral-sh/setup-uv@{APPROVED_SHA}"
        self.assertEqual(resolved[target], [self.ci])
        self.assertNotIn("astral-sh/setup-uv@v10.3.0", resolved)
        self.assertEqual(locked_from[target], "astral-sh/setup-uv@v10.3.0")

    def test_same_ref_in_unlocked_workflow_is_checked_as_written(self):
        self._standard_lock()
        refs = {"astral-sh/setup-uv@v10.3.0": [self.ci, self.other]}
        resolved, _ = apply_lockfile(refs, self.lockfile)
        self.assertEqual(resolved["astral-sh/setup-uv@v10.3.0"], [self.other])
        self.assertEqual(resolved[f"astral-sh/setup-uv@{APPROVED_SHA}"], [self.ci])

    def test_nested_dependencies_are_checked(self):
        self._standard_lock()
        resolved, _ = apply_lockfile({"astral-sh/setup-uv@v10.3.0": [self.ci]}, self.lockfile)
        self.assertEqual(resolved[f"some/nested@{NESTED_SHA}"], [self.lockfile])

    def test_malformed_commit_is_not_resolved(self):
        self._write_lock(
            """\
            workflows:
                '.github/workflows/ci.yml':
                    - 'astral-sh/setup-uv@v10.3.0'
            dependencies:
                'astral-sh/setup-uv@v10.3.0':
                    ref: 'v10.3.0'
                    commit: 'not-a-sha!'
            """
        )
        refs = {"astral-sh/setup-uv@v10.3.0": [self.ci]}
        resolved, locked_from = apply_lockfile(refs, self.lockfile)
        self.assertEqual(resolved, refs)
        self.assertEqual(locked_from, {})

    def _run_main(self, allowlist, uses="astral-sh/setup-uv@v10.3.0"):
        allowlist_path = os.path.join(self.tmpdir, "allowlist.yml")
        with open(allowlist_path, "w") as f:
            f.write("".join(f"- {entry}\n" for entry in allowlist))
        with open(self.ci, "w") as f:
            f.write(
                textwrap.dedent(
                    f"""\
                    on: push
                    jobs:
                      build:
                        runs-on: ubuntu-latest
                        steps:
                          - uses: {uses}
                    """
                )
            )
        scan_glob = os.path.join(self.tmpdir, ".github/**/*.yml")
        env = {"GITHUB_YAML_GLOB": scan_glob, "LOCKFILE_PATH": self.lockfile}
        with (
            patch.dict(os.environ, env),
            patch("sys.argv", ["check_asf_allowlist.py", allowlist_path]),
            patch("sys.stdout") as mock_stdout,
        ):
            try:
                main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        output = "".join(call.args[0] for call in mock_stdout.write.call_args_list)
        return code, output

    def test_main_passes_tag_locked_to_approved_commits(self):
        self._standard_lock()
        code, output = self._run_main(
            [f"astral-sh/setup-uv@{APPROVED_SHA}", f"some/nested@{NESTED_SHA}"]
        )
        self.assertEqual(code, 0, output)
        self.assertIn("locked from astral-sh/setup-uv@v10.3.0", output)

    def test_main_fails_tag_locked_to_unapproved_commit(self):
        self._standard_lock()
        code, output = self._run_main(
            [f"astral-sh/setup-uv@{UNAPPROVED_SHA}", f"some/nested@{NESTED_SHA}"]
        )
        self.assertEqual(code, 1)
        self.assertIn(f"astral-sh/setup-uv@{APPROVED_SHA} is not on the ASF allowlist", output)

    def test_main_fails_unapproved_nested_dependency(self):
        self._standard_lock()
        code, output = self._run_main([f"astral-sh/setup-uv@{APPROVED_SHA}"])
        self.assertEqual(code, 1)
        self.assertIn(f"some/nested@{NESTED_SHA} is not on the ASF allowlist", output)

    def _sub_path_lock(self):
        self._write_lock(
            f"""\
            version: 'v0.0.3'
            workflows:
                '.github/workflows/ci.yml':
                    - 'r-lib/actions@{APPROVED_SHA}'
            dependencies:
                'r-lib/actions@{APPROVED_SHA}':
                    ref: 'v2.14.0'
                    commit: 'sha1-{APPROVED_SHA}'
                    uses:
                        - 'r-lib/actions@{NESTED_SHA}'
                'r-lib/actions@{NESTED_SHA}':
                    ref: 'v2-branch'
                    commit: 'sha1-{NESTED_SHA}'
            """
        )

    def test_main_passes_sub_path_actions_locked_to_approved_commits(self):
        self._sub_path_lock()
        code, output = self._run_main(
            [
                f"r-lib/actions/setup-r@{APPROVED_SHA}",
                f"r-lib/actions/setup-pandoc@{NESTED_SHA}",
            ],
            uses=f"r-lib/actions/setup-r@{APPROVED_SHA}",
        )
        self.assertEqual(code, 0, output)

    def test_main_fails_sub_path_action_locked_to_unapproved_commit(self):
        self._sub_path_lock()
        code, output = self._run_main(
            [f"r-lib/actions/setup-r@{APPROVED_SHA}"],
            uses=f"r-lib/actions/setup-r@{APPROVED_SHA}",
        )
        self.assertEqual(code, 1)
        self.assertIn(f"r-lib/actions@{NESTED_SHA} is not on the ASF allowlist", output)

    def test_main_fails_workflow_ref_allowed_only_for_a_sub_path(self):
        self._sub_path_lock()
        code, output = self._run_main(
            [
                f"r-lib/actions/setup-r@{APPROVED_SHA}",
                f"r-lib/actions/setup-pandoc@{NESTED_SHA}",
            ],
            uses=f"r-lib/actions@{APPROVED_SHA}",
        )
        self.assertEqual(code, 1)
        self.assertIn(f"r-lib/actions@{APPROVED_SHA} is not on the ASF allowlist", output)

    def test_main_passes_dependency_matching_allowlist_as_written(self):
        self._write_lock(
            f"""\
            workflows: {{}}
            dependencies:
                'r-lib/actions/setup-r@{APPROVED_SHA}':
                    ref: 'v2.14.0'
                    commit: 'sha1-{APPROVED_SHA}'
            """
        )
        code, output = self._run_main(
            [f"r-lib/actions/setup-r@{APPROVED_SHA}"],
            uses="actions/checkout@v4",
        )
        self.assertEqual(code, 0, output)


class TestMainGhPrCommand(unittest.TestCase):
    """Tests that main() prints a gh PR command on violations."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.github_dir = os.path.join(self.tmpdir, ".github", "workflows")
        os.makedirs(self.github_dir)

        filepath = os.path.join(self.github_dir, "ci.yml")
        with open(filepath, "w") as f:
            f.write(
                textwrap.dedent(
                    """\
                    name: CI
                    on: push
                    jobs:
                      build:
                        runs-on: ubuntu-latest
                        steps:
                          - uses: actions/checkout@v4
                          - uses: evil-org/evil-action@abc123
                    """
                )
            )

        self.allowlist_path = os.path.join(self.tmpdir, "allowlist.yml")
        with open(self.allowlist_path, "w") as f:
            f.write("")
        # The fixture repo's own lockfile path, which does not exist: without
        # it, main() reads the default relative path and picks up this repo's
        # real .github/workflows/actions.lock.
        self.lockfile = os.path.join(self.github_dir, "actions.lock")

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "apache/test-repo"})
    def test_main_prints_pr_command(self):
        scan_glob = os.path.join(self.tmpdir, ".github/**/*.yml")
        with (
            patch.dict(os.environ, {"GITHUB_YAML_GLOB": scan_glob, "LOCKFILE_PATH": self.lockfile}),
            patch("sys.argv", ["check_asf_allowlist.py", self.allowlist_path]),
            patch("sys.stdout") as mock_stdout,
            self.assertRaises(SystemExit) as cm,
        ):
            main()

        self.assertEqual(cm.exception.code, 1)
        output = "".join(
            call.args[0] for call in mock_stdout.write.call_args_list
        )
        self.assertIn("gh pr create --repo apache/infrastructure-actions", output)
        self.assertIn("evil-org/evil-action", output)
        self.assertIn("apache/test-repo", output)
        self.assertIn("Please create one PR per action", output)

    @patch.dict(os.environ, {"GITHUB_REPOSITORY": "apache/test-repo"})
    def test_main_prints_verbose_check_output(self):
        scan_glob = os.path.join(self.tmpdir, ".github/**/*.yml")
        with (
            patch.dict(os.environ, {"GITHUB_YAML_GLOB": scan_glob, "LOCKFILE_PATH": self.lockfile}),
            patch("sys.argv", ["check_asf_allowlist.py", self.allowlist_path]),
            patch("sys.stdout") as mock_stdout,
            self.assertRaises(SystemExit),
        ):
            main()

        output = "".join(
            call.args[0] for call in mock_stdout.write.call_args_list
        )
        # Trusted action should show as allowed with reason
        self.assertIn("actions/checkout@v4", output)
        self.assertIn("trusted owner", output)
        # Violation should show as not allowed
        self.assertIn("evil-org/evil-action@abc123", output)
        self.assertIn("NOT ON ALLOWLIST", output)
        # Header line
        self.assertIn("Checking 2 unique action ref(s)", output)


class TestLoadExpiryMap(unittest.TestCase):
    """Tests for parsing expires_at metadata out of actions.yml."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.actions_yml = os.path.join(self.tmpdir, "actions.yml")

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _write(self, text):
        with open(self.actions_yml, "w") as f:
            f.write(textwrap.dedent(text))

    def test_extracts_only_expiring_exact_refs(self):
        self._write(
            """\
            org/a:
              '1111':
                tag: v1
                expires_at: 2026-08-16
              '2222':
                keep: true
            org/wild:
              '*':
                keep: true
            org/empty:
              '3333': {}
            """
        )
        result = load_expiry_map(self.actions_yml)
        self.assertEqual(result, {"org/a@1111": datetime.date(2026, 8, 16)})

    def test_string_dates_are_parsed(self):
        # ruyaml normally yields datetime.date, but a quoted value stays a str.
        self._write(
            """\
            org/a:
              '1111':
                expires_at: "2026-09-18"
            """
        )
        self.assertEqual(
            load_expiry_map(self.actions_yml),
            {"org/a@1111": datetime.date(2026, 9, 18)},
        )

    def test_missing_file_returns_empty(self):
        self.assertEqual(load_expiry_map("/no/such/actions.yml"), {})

    def test_empty_file_returns_empty(self):
        self._write("")
        self.assertEqual(load_expiry_map(self.actions_yml), {})


class TestUpcomingExpiryWarnings(unittest.TestCase):
    """Tests for the pure expiry-window selection logic."""

    TODAY = datetime.date(2026, 7, 13)

    def _refs(self):
        return {
            "org/soon@aaa": ["a.yml"],
            "org/later@bbb": ["b.yml"],
            "org/nope@ccc": ["c.yml"],  # not in expiry_map
        }

    def _map(self):
        return {
            "org/soon@aaa": datetime.date(2026, 7, 20),   # 7 days away
            "org/later@bbb": datetime.date(2026, 12, 1),  # far off
        }

    def test_only_within_window(self):
        result = upcoming_expiry_warnings(self._refs(), self._map(), 30, self.TODAY)
        self.assertEqual(len(result), 1)
        filepath, ref, expiry, days = result[0]
        self.assertEqual((filepath, ref, days), ("a.yml", "org/soon@aaa", 7))

    def test_wider_window_includes_more(self):
        result = upcoming_expiry_warnings(self._refs(), self._map(), 365, self.TODAY)
        self.assertEqual({r[1] for r in result}, {"org/soon@aaa", "org/later@bbb"})

    def test_already_expired_has_negative_days(self):
        refs = {"org/x@aaa": ["w.yml"]}
        emap = {"org/x@aaa": datetime.date(2026, 7, 10)}  # 3 days ago
        result = upcoming_expiry_warnings(refs, emap, 30, self.TODAY)
        self.assertEqual(result[0][3], -3)

    def test_sorted_soonest_first(self):
        refs = {"org/b@2": ["b"], "org/a@1": ["a"]}
        emap = {
            "org/b@2": datetime.date(2026, 7, 15),  # 2 days
            "org/a@1": datetime.date(2026, 7, 14),  # 1 day
        }
        result = upcoming_expiry_warnings(refs, emap, 30, self.TODAY)
        self.assertEqual([r[1] for r in result], ["org/a@1", "org/b@2"])

    def test_no_expiry_data_no_warnings(self):
        self.assertEqual(
            upcoming_expiry_warnings(self._refs(), {}, 30, self.TODAY), []
        )


class TestMainExpiryWarnings(unittest.TestCase):
    """Integration: main() emits ::warning:: annotations for expiring pins."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.github_dir = os.path.join(self.tmpdir, ".github", "workflows")
        os.makedirs(self.github_dir)
        self.sha = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
        with open(os.path.join(self.github_dir, "ci.yml"), "w") as f:
            f.write(
                textwrap.dedent(
                    f"""\
                    name: CI
                    on: push
                    jobs:
                      build:
                        runs-on: ubuntu-latest
                        steps:
                          - uses: actions/checkout@v4
                          - uses: some-org/some-action@{self.sha}
                    """
                )
            )
        # allowlist contains the pin, so it is NOT a violation.
        self.allowlist_path = os.path.join(self.tmpdir, "allowlist.yml")
        with open(self.allowlist_path, "w") as f:
            f.write(f"- some-org/some-action@{self.sha}\n")

        self.actions_path = os.path.join(self.tmpdir, "actions.yml")
        soon = (datetime.date.today() + datetime.timedelta(days=10)).isoformat()
        with open(self.actions_path, "w") as f:
            f.write(f"some-org/some-action:\n  '{self.sha}':\n    expires_at: {soon}\n")

        self.scan_glob = os.path.join(self.tmpdir, ".github/**/*.yml")
        # See TestMainGhPrCommand.setUp: keep main() off this repo's lockfile.
        self.lockfile = os.path.join(self.github_dir, "actions.lock")

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _run(self):
        with (
            patch.dict(
                os.environ,
                {"GITHUB_YAML_GLOB": self.scan_glob, "LOCKFILE_PATH": self.lockfile},
            ),
            patch(
                "sys.argv",
                ["check_asf_allowlist.py", self.allowlist_path, self.actions_path],
            ),
            patch("sys.stdout") as mock_stdout,
        ):
            # No violations -> main() returns without SystemExit.
            main()
        return "".join(c.args[0] for c in mock_stdout.write.call_args_list)

    def test_warns_on_upcoming_expiry(self):
        output = self._run()
        self.assertIn("::warning", output)
        self.assertIn(f"some-org/some-action@{self.sha}", output)
        self.assertIn("expires on", output)

    def test_expiry_does_not_fail_by_default(self):
        with patch("sys.exit") as mock_exit:
            self._run()
        mock_exit.assert_not_called()

    def test_fail_on_expiry_fails_the_check(self):
        with (
            patch.dict(os.environ, {"FAIL_ON_EXPIRY": "true", "EXPIRY_WARNING_DAYS": "30"}),
            patch("sys.exit") as mock_exit,
        ):
            output = self._run()
        mock_exit.assert_called_once_with(1)
        self.assertIn("::error file=", output)
        self.assertNotIn("::warning", output)
        self.assertIn("(in 10 day(s))", output)

    def test_fail_on_expiry_passes_outside_window(self):
        with (
            patch.dict(os.environ, {"FAIL_ON_EXPIRY": "true", "EXPIRY_WARNING_DAYS": "3"}),
            patch("sys.exit") as mock_exit,
        ):
            output = self._run()
        mock_exit.assert_not_called()
        self.assertNotIn("::error", output)

    def test_action_passes_fail_on_expiry_to_the_script(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "action.yml")
        with open(path) as f:
            action = ruyaml.YAML(typ="safe").load(f)
        self.assertEqual(action["inputs"]["fail-on-expiry"]["default"], "false")
        env = action["runs"]["steps"][-1]["env"]
        self.assertEqual(env["FAIL_ON_EXPIRY"], "${{ inputs.fail-on-expiry }}")

    def test_no_warning_outside_window(self):
        with patch.dict(os.environ, {"EXPIRY_WARNING_DAYS": "3"}):
            output = self._run()
        self.assertNotIn("::warning", output)


if __name__ == "__main__":
    unittest.main()
