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
"""CLI argument parsing and entry point."""

import argparse
import os
import shutil
import sys

from rich_argparse import RichHelpFormatter

from .console import console
from .dependabot import check_dependabot_prs
from .github_client import GitHubClient, gh_auth_token
from .pr_extraction import (
    PATTERNS_FILE,
    DiffParseError,
    extract_action_refs_from_diff,
    extract_pattern_entries_from_diff,
    extract_unattributed_hashes_from_diff,
)
from .verification import SECURITY_CHECKLIST_URL, verify_single_action


def _exit(code: int) -> None:
    console.print(f"Exit code: {code}")
    sys.exit(code)


def main() -> None:
    parser = argparse.ArgumentParser(
        formatter_class=RichHelpFormatter,
        description="Verify compiled JS in a GitHub Action matches a local rebuild.",
        usage="uv run %(prog)s [org/repo@commit_hash | --check-dependabot-prs | --from-pr N]",
        epilog=f"Security review checklist: {SECURITY_CHECKLIST_URL}",
    )
    parser.add_argument(
        "action_ref",
        nargs="?",
        help="Action reference in org/repo@commit_hash format",
    )
    parser.add_argument(
        "--check-dependabot-prs",
        action="store_true",
        help="Review open dependabot PRs: verify each action, optionally approve and merge",
    )
    parser.add_argument(
        "--no-gh",
        action="store_true",
        help="Use the GitHub REST API via requests instead of the gh CLI",
    )
    parser.add_argument(
        "--github-token",
        default=os.environ.get("GITHUB_TOKEN"),
        help="GitHub token for API access (default: $GITHUB_TOKEN env var, then `gh auth token`). "
             "Required with --no-gh",
    )
    parser.add_argument(
        "--from-pr",
        type=int,
        metavar="N",
        help="Extract action reference from PR #N and verify it",
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help="Non-interactive mode: skip all prompts, auto-select defaults (for CI pipelines)",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Build Docker image from scratch without using layer cache",
    )
    parser.add_argument(
        "--show-build-steps",
        action="store_true",
        help="Show Docker build step summary on successful builds (always shown on failure)",
    )
    parser.add_argument(
        "--no-binary-download-check",
        action="store_true",
        help=(
            "Disable the binary download verification check (enabled by default). "
            "The check scans Dockerfiles, run: blocks and referenced scripts for "
            "curl/wget/ADD downloads of binaries or scripts and fails the run if "
            "the file has no detectable checksum/signature verification."
        ),
    )
    args = parser.parse_args()

    # Several checks (lockfile discovery, in-tree binary lookups) call api.github.com
    # directly and read GITHUB_TOKEN from the environment. Unauthenticated they share a
    # 60-requests/hour budget, which a single run can exhaust — so borrow the gh CLI's
    # token when the caller has not set one. Env only: it must not flip GitHubClient into
    # requests mode, which keys off --github-token being present.
    if not os.environ.get("GITHUB_TOKEN"):
        inherited = args.github_token or gh_auth_token()
        if inherited:
            os.environ["GITHUB_TOKEN"] = inherited

    ci_mode = args.ci
    cache = not args.no_cache
    show_build_steps = args.show_build_steps
    check_binary_downloads = not args.no_binary_download_check

    if not shutil.which("docker"):
        console.print("[red]Error:[/red] docker is required but not found in PATH")
        _exit(1)

    # Build the GitHub client
    if args.no_gh:
        # Reads back what the priming block above resolved, so the fallback costs at most
        # one `gh auth token` subprocess per run.
        if not args.github_token:
            args.github_token = os.environ.get("GITHUB_TOKEN") or gh_auth_token()
        if not args.github_token:
            console.print(
                "[red]Error:[/red] --no-gh requires a GitHub token. "
                "Pass --github-token TOKEN, set the GITHUB_TOKEN environment variable, "
                "or run `gh auth login`."
            )
            _exit(1)
        gh = GitHubClient(token=args.github_token)
    else:
        if not shutil.which("gh"):
            console.print(
                "[red]Error:[/red] gh (GitHub CLI) is not installed. "
                "Either install gh or use --no-gh with a --github-token."
            )
            _exit(1)
        gh = GitHubClient(token=args.github_token)

    if args.from_pr:
        diff_text = gh.get_pr_diff(args.from_pr)
        if diff_text is None:
            console.print(f"[red]Error:[/red] could not fetch diff for PR #{args.from_pr}")
            _exit(1)
        try:
            action_refs = extract_action_refs_from_diff(diff_text)
            patterns = extract_pattern_entries_from_diff(diff_text)
            unattributed = extract_unattributed_hashes_from_diff(diff_text)
        except DiffParseError as error:
            console.print(
                f"[red]Error:[/red] the diff of PR #{args.from_pr} could not be parsed "
                f"({error}), so nothing in it can be verified."
            )
            _exit(1)
        for entry in patterns["wildcard"]:
            console.print(
                f"  [yellow]Note:[/yellow] PR #{args.from_pr} adds the wildcard entry "
                f"[bold]{entry}[/bold] to {PATTERNS_FILE}; there is no build to verify, "
                "so it needs an explicit policy decision by the reviewer."
            )
        for content in patterns["unparsed"]:
            console.print(
                f"[red]Error:[/red] PR #{args.from_pr} adds a line to {PATTERNS_FILE} that is "
                f"not a recognised `- org/repo@ref` entry: [bold]{content.strip()!r}[/bold]"
            )
        if patterns["unpinned"] or patterns["unparsed"]:
            for entry in patterns["unpinned"]:
                console.print(
                    f"[red]Error:[/red] PR #{args.from_pr} adds [bold]{entry}[/bold] to "
                    f"{PATTERNS_FILE}, pinned to a tag or branch that can move after review. "
                    "Pin it to a full 40-character commit SHA."
                )
            console.print(
                f"  {PATTERNS_FILE} is generated from actions.yml by the update job: "
                "add the action to actions.yml instead (`org/repo:` key with the commit SHA "
                "and its `tag:`), and leave the generated file to the sync."
            )
            _exit(1)
        if unattributed:
            for content in unattributed:
                console.print(
                    f"[red]Error:[/red] PR #{args.from_pr} adds the commit "
                    f"[bold]{content.strip()}[/bold] to actions.yml, but the action it "
                    "belongs to cannot be worked out from the diff, so it cannot be verified."
                )
            console.print(
                "  Verify it by hand (`uv run utils/verify-action-build.py org/repo@<sha>`), "
                "or report the diff shape as a bug in pr_extraction.py."
            )
            _exit(1)
        if not action_refs:
            console.print(
                f"No added action references in PR #{args.from_pr} — nothing to verify "
                "(removal-only or non-action changes)."
            )
            _exit(0)
        for ref in action_refs:
            console.print(f"  Extracted action reference from PR #{args.from_pr}: [bold]{ref}[/bold]")
        # Check every action even after one fails, so that a PR adding several
        # shows all its problems in one run.
        failed = []
        for ref in action_refs:
            try:
                passed = verify_single_action(
                    ref, gh=gh, ci_mode=ci_mode, cache=cache,
                    show_build_steps=show_build_steps,
                    check_binary_downloads=check_binary_downloads,
                )
            except (Exception, SystemExit):
                # An error, such as a failed Docker build, is a failure of this
                # action only. SystemExit counts too, whatever its code: the
                # action was not checked to the end.
                console.print_exception()
                passed = False
            if not passed:
                failed.append(ref)
        if failed:
            console.print(
                f"\n[red bold]{len(failed)} of {len(action_refs)} actions "
                "failed verification:[/red bold]"
            )
            for ref in failed:
                console.print(f"  [red]✗[/red] {ref}")
        _exit(1 if failed else 0)
    elif args.check_dependabot_prs:
        check_dependabot_prs(
            gh=gh, cache=cache, show_build_steps=show_build_steps,
            check_binary_downloads=check_binary_downloads,
        )
    elif args.action_ref:
        passed = verify_single_action(
            args.action_ref, gh=gh, ci_mode=ci_mode, cache=cache,
            show_build_steps=show_build_steps,
            check_binary_downloads=check_binary_downloads,
        )
        _exit(0 if passed else 1)
    else:
        parser.print_help()
        _exit(1)
