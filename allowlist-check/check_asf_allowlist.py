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

"""Check that all GitHub Actions uses: refs are on the ASF allowlist.

Usage:
    python3 check_asf_allowlist.py <allowlist_path>

The allowlist is the approved_patterns.yml file colocated at the root of
this repository (../approved_patterns.yml relative to this script).

The glob pattern for YAML files to scan can be overridden via the
GITHUB_YAML_GLOB environment variable (default: .github/**/*.yml).

If a workflow lockfile exists (LOCKFILE_PATH, default
.github/workflows/actions.lock), refs in locked workflows and every locked
dependency are checked by their locked commit, as the runner does.

Exits with code 1 if any action ref is not allowlisted, or, when the
FAIL_ON_EXPIRY environment variable is "true", if any allowlisted pin expires
within EXPIRY_WARNING_DAYS days.
"""

import datetime
import fnmatch
import glob
import os
import shlex
import sys
from typing import Any, Generator

import ruyaml

# actions/*, github/*, apache/* are implicitly trusted by GitHub/ASF
# See ../README.md ("Management of Organization-wide GitHub Actions Allow List")
TRUSTED_OWNERS = {"actions", "github", "apache"}

# Default glob pattern for YAML files to scan for action refs
DEFAULT_GITHUB_YAML_GLOB = ".github/**/*.yml"

# Prefixes that indicate local or non-GitHub refs (not subject to allowlist)
# ./         — local composite actions within the same repo
# docker://  — container actions pulled directly from a registry
# $/         - local composite actions self-repository syntax, similar to ./ but recommended by GitHub
SKIPPED_PREFIXES = ("./", "docker://", "$/")

# Default location of the workflow lockfile written by `gh actions-lock`.
# Overridable via the LOCKFILE_PATH environment variable.
DEFAULT_LOCKFILE_PATH = ".github/workflows/actions.lock"

# YAML key that references a GitHub Action
USES_KEY = "uses"

# How many days before an allowlisted pin's expiry to start warning about it.
DEFAULT_EXPIRY_WARNING_DAYS = 30


def find_action_refs(node: Any) -> Generator[str, None, None]:
    """Recursively find all `uses:` values from a parsed YAML tree.

    Args:
        node: A parsed YAML node (any type returned by ruyaml)

    Yields:
        str: Each `uses:` string value found in the tree
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if key == USES_KEY and isinstance(value, str):
                yield value
            else:
                yield from find_action_refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from find_action_refs(item)


def collect_action_refs(
    scan_glob: str = DEFAULT_GITHUB_YAML_GLOB,
) -> dict[str, list[str]]:
    """Collect all third-party action refs from YAML files.

    Skips local (./) and Docker (docker://) refs, as these are not
    subject to the org-level allowlist.

    Args:
        scan_glob: Glob pattern for files to scan.

    Returns:
        dict: Mapping of each action ref to the list of file paths that use it.
    """

    action_refs = {}
    for filepath in sorted(glob.glob(scan_glob, recursive=True)):
        try:
            yaml = ruyaml.YAML()
            with open(filepath) as f:
                content = yaml.load(f)
        except ruyaml.YAMLError as exc:
            print(f"::error file={filepath}::Failed to parse YAML: {exc}")
            sys.exit(1)
        if not content:
            continue
        for ref in find_action_refs(content):
            if ref.startswith(SKIPPED_PREFIXES):
                continue
            action_refs.setdefault(ref, []).append(filepath)
    return action_refs


def locked_commit(entry: Any) -> str | None:
    """Return the commit SHA a lockfile dependency entry pins, or None.

    Lockfile commits are written as ``<algorithm>-<hex>`` (``sha1-3d3c42e...``).
    Anything that does not have that shape is treated as unlocked, so a
    malformed entry fails the check instead of passing it.
    """
    if not isinstance(entry, dict):
        return None
    commit = entry.get("commit")
    if not isinstance(commit, str):
        return None
    _, separator, digest = commit.partition("-")
    if not separator or not digest or not all(c in "0123456789abcdef" for c in digest):
        return None
    return digest


def apply_lockfile(
    action_refs: dict[str, list[str]], lockfile_path: str
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Resolve workflow refs through a `gh actions-lock` lockfile.

    With a lockfile, the runner runs the locked commit instead of resolving
    the ref in `uses:`, and the org allowlist is enforced against that commit.
    So a ref like ``owner/action@v1`` in a locked workflow is checked as
    ``owner/action@<locked sha>``. Refs in workflows the lockfile does not
    cover, and files that are not workflows (composite ``action.yml``), are
    checked as written, matching what the runner does.

    Every dependency in the lockfile, including actions that locked composite
    actions use in turn, is also checked by its locked commit: the runner
    enforces the allowlist on those too.

    Args:
        action_refs: Mapping of each action ref to the files that use it.
        lockfile_path: Path to ``actions.lock``. A missing file is a no-op.

    Returns:
        A tuple of the ref -> files mapping to check, and a mapping of each
        resolved ref to the ref it was locked from, for display.
    """
    if not os.path.isfile(lockfile_path):
        return action_refs, {}
    try:
        with open(lockfile_path) as f:
            lock = ruyaml.YAML(typ="safe").load(f) or {}
    except ruyaml.YAMLError as exc:
        print(f"::error file={lockfile_path}::Failed to parse lockfile: {exc}")
        sys.exit(1)
    workflows = lock.get("workflows") or {}
    dependencies = lock.get("dependencies") or {}
    # Workflow keys are relative to the repository root, and the lockfile
    # always lives at <root>/.github/workflows/actions.lock.
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(lockfile_path))))
    locked_uses = {
        os.path.normpath(os.path.join(repo_root, path)): set(uses or [])
        for path, uses in workflows.items()
    }

    resolved: dict[str, list[str]] = {}
    locked_from: dict[str, str] = {}
    for ref, filepaths in action_refs.items():
        for filepath in filepaths:
            target = ref
            if ref in locked_uses.get(os.path.normpath(os.path.abspath(filepath)), set()):
                sha = locked_commit(dependencies.get(ref))
                if sha:
                    target = f"{ref.partition('@')[0]}@{sha}"
                    locked_from[target] = ref
            resolved.setdefault(target, []).append(filepath)

    for key, entry in dependencies.items():
        sha = locked_commit(entry)
        if not isinstance(key, str) or not sha or key.startswith(SKIPPED_PREFIXES):
            continue
        target = f"{key.partition('@')[0]}@{sha}"
        if target not in resolved:
            resolved[target] = [lockfile_path]
            if key != target:
                locked_from[target] = key
    return resolved, locked_from


def load_allowlist(allowlist_path: str) -> list[str]:
    """Load the ASF approved_patterns.yml file.

    The file is a flat YAML list of entries like:
      - owner/action@<sha>       (exact SHA match)
      - owner/action@*           (any ref allowed)
      - golangci/*@*             (any repo under owner, any ref)

    Python's fnmatch.fnmatch matches "/" with "*" (unlike shell globs),
    so these patterns work directly without transformation.

    Args:
        allowlist_path: Path to the approved_patterns.yml file

    Returns:
        list[str]: List of allowlist patterns (empty list if file is empty)
    """
    yaml = ruyaml.YAML()
    with open(allowlist_path) as f:
        result = yaml.load(f)
    return result if result else []


def fold_ref_case(value: str) -> str:
    """Lower-case the owner/repo half of an action ref or pattern.

    GitHub resolves owner and repository identifiers case-insensitively, so
    `Swatinem/rust-cache` and `swatinem/rust-cache` are the same action and
    `uses:` accepts either. fnmatch applies os.path.normcase, which is the
    identity on POSIX, so matching would otherwise reject a correctly-cased
    ref against a lower-cased entry (see issue #1304).

    The part after "@" keeps its case: tags and SHAs *are* case-sensitive, so
    folding them would let an exactly-pinned entry match a ref it never
    approved.
    """
    repo, separator, ref = value.partition("@")
    return repo.lower() + separator + ref


def is_allowed(action_ref: str, allowlist: list[str]) -> bool:
    """Check whether a single action ref is allowed.

    An action ref is allowed if its owner is in TRUSTED_OWNERS or it
    matches any pattern in the allowlist via fnmatch. Owner and repository
    are compared case-insensitively; the ref after "@" is not.

    Args:
        action_ref: The action reference string (e.g., "owner/action@ref")
        allowlist: List of allowlist patterns to match against

    Returns:
        bool: True if the action ref is allowed
    """
    owner = action_ref.split("/")[0]
    if owner.lower() in TRUSTED_OWNERS:
        return True
    folded_ref = fold_ref_case(action_ref)
    return any(fnmatch.fnmatch(folded_ref, fold_ref_case(pattern)) for pattern in allowlist)


def repository_pattern(pattern: str) -> str:
    """Drop the sub-path from an allowlist pattern, as actions.lock does.

    actions.lock records a dependency by the repository the runner downloads
    (``r-lib/actions@<sha>``), not by the sub-path action that runs, so
    entries that come only from the lockfile are also matched against these
    patterns. The lockfile does not say which sub-path of a nested dependency
    runs: an unreviewed sub-path used inside a locked composite at an allowed
    commit passes this check, and only the runner rejects it, at job start.
    """
    name, separator, ref = pattern.partition("@")
    return "/".join(name.split("/")[:2]) + separator + ref


def load_expiry_map(actions_path: str) -> dict[str, datetime.date]:
    """Map each exactly-pinned, expiring allowlist ref to its expiry date.

    Parses ``actions.yml`` (the source of truth, which -- unlike
    ``approved_patterns.yml`` -- carries ``expires_at`` metadata) and returns a
    mapping of ``owner/action@<sha>`` -> expiry date for every ref that has an
    ``expires_at``. Wildcard / ``keep`` entries never expire and are omitted.

    Returns an empty dict if the file is missing or unparseable, so expiry
    warnings are strictly best-effort and never break the check.

    Args:
        actions_path: Path to the ``actions.yml`` source file.

    Returns:
        dict: Mapping of ``owner/action@ref`` to its expiry ``datetime.date``.
    """
    try:
        yaml = ruyaml.YAML()
        with open(actions_path) as f:
            actions = yaml.load(f)
    except (OSError, ruyaml.YAMLError):
        return {}
    if not actions:
        return {}

    expiry: dict[str, datetime.date] = {}
    for name, refs in actions.items():
        if not isinstance(refs, dict):
            continue
        for ref, details in refs.items():
            if not isinstance(details, dict):
                continue
            when = details.get("expires_at")
            if isinstance(when, datetime.date):
                expiry[f"{name}@{ref}"] = when
            elif isinstance(when, str):
                try:
                    expiry[f"{name}@{ref}"] = datetime.date.fromisoformat(when)
                except ValueError:
                    continue
    return expiry


def upcoming_expiry_warnings(
    action_refs: dict[str, list[str]],
    expiry_map: dict[str, datetime.date],
    warning_days: int,
    today: datetime.date,
) -> list[tuple[str, str, datetime.date, int]]:
    """Find caller refs whose allowlisted pin expires within ``warning_days``.

    Only refs that exactly match an expiring ``actions.yml`` entry are
    considered (a ref allowed via a ``@*`` wildcard has no expiry).

    Args:
        action_refs: Mapping of action ref -> files that use it.
        expiry_map: Output of :func:`load_expiry_map`.
        warning_days: Warn when a pin expires within this many days.
        today: Reference date for the countdown (injected for testability).

    Returns:
        list: ``(filepath, action_ref, expiry_date, days_left)`` tuples, one per
        (ref, file) pair, soonest expiry first. ``days_left`` is negative for a
        pin that is already past its expiry but still listed.
    """
    warnings: list[tuple[str, str, datetime.date, int]] = []
    for ref, filepaths in action_refs.items():
        expiry_date = expiry_map.get(ref)
        if expiry_date is None:
            continue
        days_left = (expiry_date - today).days
        if days_left <= warning_days:
            for filepath in filepaths:
                warnings.append((filepath, ref, expiry_date, days_left))
    warnings.sort(key=lambda w: (w[3], w[1], w[0]))
    return warnings


def build_gh_pr_command(action_name: str, refs: list[str], repo_name: str) -> str:
    """Build a shell command that creates a PR adding one action to the allowlist.

    The generated script forks ``apache/infrastructure-actions``, inserts
    pinned version entries into ``actions.yml`` in alphabetical order, and
    opens a pull request — all via the ``gh`` CLI with no manual file editing
    required.

    Args:
        action_name: The action name (e.g. ``"owner/action"``).
        refs: Full action refs for this action (e.g. ``["owner/action@sha"]``).
        repo_name: Value of ``$GITHUB_REPOSITORY`` (may be empty).

    Returns:
        str: A copy-pasteable shell script.
    """
    branch = f"allowlist-add-{action_name.replace('/', '-')}"
    title = f"Add {action_name} to the GitHub Actions allowlist"

    body_lines = [f"Add `{action_name}` to the allowlist:", ""]
    for ref in sorted(refs):
        body_lines.append(f"- `{ref}`")
    if repo_name:
        body_lines.extend(["", f"Needed by: `{repo_name}`"])
    body = "\n".join(body_lines)

    ref_args = " ".join(shlex.quote(r) for r in sorted(refs))

    inserter_url = (
        "https://raw.githubusercontent.com/apache/infrastructure-actions/"
        "main/allowlist-check/insert_actions.py"
    )

    return (
        f"( set -e; _d=$(mktemp -d); trap 'rm -rf \"$_d\"' EXIT; cd \"$_d\"\n"
        f"  gh repo fork apache/infrastructure-actions --clone -- --depth=1\n"
        f"  cd infrastructure-actions\n"
        f"  git checkout -b {shlex.quote(branch)}\n"
        f"  curl -fsSL {shlex.quote(inserter_url)} | python3 - actions.yml {ref_args}\n"
        f"  git add actions.yml\n"
        f"  git commit -m {shlex.quote(f'Add {action_name} to allowlist')}\n"
        f"  git push -u origin {shlex.quote(branch)}\n"
        f"  gh pr create --repo apache/infrastructure-actions --head \"$(gh api user -q .login):{shlex.quote(branch)}\""
        f" --title {shlex.quote(title)}"
        f" --body {shlex.quote(body)} )\n"
    )


def report_expiring_refs(
    action_refs: dict[str, list[str]], actions_path: str, level: str = "warning"
) -> int:
    """Print GitHub annotations for soon-to-expire pins.

    Best-effort: a missing/unparseable ``actions.yml`` yields no annotations,
    and a bad ``EXPIRY_WARNING_DAYS`` value falls back to the default.

    Args:
        action_refs: Mapping of action ref -> files that use it.
        actions_path: Path to the ``actions.yml`` source file.
        level: Annotation level, ``warning`` or ``error``.

    Returns:
        int: Number of annotations printed.
    """
    try:
        warning_days = int(
            os.environ.get("EXPIRY_WARNING_DAYS", "") or DEFAULT_EXPIRY_WARNING_DAYS
        )
    except ValueError:
        warning_days = DEFAULT_EXPIRY_WARNING_DAYS

    expiry_map = load_expiry_map(actions_path)
    warnings = upcoming_expiry_warnings(
        action_refs, expiry_map, warning_days, datetime.date.today()
    )
    if not warnings:
        return 0

    print(
        f"\n{len(warnings)} allowlisted ref(s) expiring within {warning_days} day(s) "
        "-- bump these to a newer approved version before they are removed:"
    )
    for filepath, ref, expiry_date, days_left in warnings:
        if days_left < 0:
            detail = (
                f"its approved pin EXPIRED on {expiry_date.isoformat()} "
                f"({-days_left} day(s) ago)"
            )
        else:
            detail = (
                f"its approved pin expires on {expiry_date.isoformat()} "
                f"(in {days_left} day(s))"
            )
        print(
            f"::{level} file={filepath}::{ref} is allowlisted but {detail}; "
            "bump to a newer approved version to avoid a future CI failure."
        )
    return len(warnings)


def main():
    if len(sys.argv) not in (2, 3):
        print(
            f"Usage: {sys.argv[0]} <allowlist_path> [actions_yml_path]",
            file=sys.stderr,
        )
        sys.exit(2)

    allowlist_path = sys.argv[1]
    actions_path = sys.argv[2] if len(sys.argv) == 3 else None
    allowlist = load_allowlist(allowlist_path)
    scan_glob = os.environ.get("GITHUB_YAML_GLOB", DEFAULT_GITHUB_YAML_GLOB)
    action_refs = collect_action_refs(scan_glob)
    lockfile_path = os.environ.get("LOCKFILE_PATH") or DEFAULT_LOCKFILE_PATH
    action_refs, locked_from = apply_lockfile(action_refs, lockfile_path)
    if locked_from:
        print(f"Resolving locked refs through {lockfile_path}.")

    print(f"Checking {len(action_refs)} unique action ref(s) against the ASF allowlist:\n")
    violations = []
    lockfile_allowlist = allowlist + [repository_pattern(pattern) for pattern in allowlist]
    for action_ref, filepaths in sorted(action_refs.items()):
        if filepaths == [lockfile_path]:
            allowed = is_allowed(action_ref, lockfile_allowlist)
        else:
            allowed = is_allowed(action_ref, allowlist)
        owner = action_ref.split("/")[0]
        if owner.lower() in TRUSTED_OWNERS:
            reason = f"trusted owner ({owner})"
        elif allowed:
            reason = "matches allowlist"
        else:
            reason = "NOT ON ALLOWLIST"
        status = "✅" if allowed else "❌"
        files_str = ", ".join(filepaths)
        if action_ref in locked_from:
            reason += f", locked from {locked_from[action_ref]}"
        print(f"  {status} {action_ref} — {reason}  ({files_str})")
        if not allowed:
            for filepath in filepaths:
                violations.append((filepath, action_ref))

    # Shown whether or not there are hard violations, so projects get advance
    # notice to bump pins. Expiring pins fail the check only on request.
    fail_on_expiry = os.environ.get("FAIL_ON_EXPIRY", "").strip().lower() == "true"
    expiring = 0
    if actions_path:
        expiring = report_expiring_refs(
            action_refs, actions_path, "error" if fail_on_expiry else "warning"
        )

    if violations:
        print(
            f"::error::Found {len(violations)} action ref(s) not on the ASF allowlist:"
        )
        for filepath, action_ref in violations:
            print(f"::error file={filepath}::{action_ref} is not on the ASF allowlist")
        print(
            "::error::To resolve, open a PR in apache/infrastructure-actions to add"
            " the action or version to the allowlist:"
            " https://github.com/apache/infrastructure-actions#adding-a-new-action-to-the-allow-list"
        )

        missing_refs = sorted({ref for _, ref in violations})
        repo_name = os.environ.get("GITHUB_REPOSITORY", "")

        # Group by action name so we can suggest one PR per action
        by_action: dict[str, list[str]] = {}
        for ref in missing_refs:
            name = ref.split("@")[0]
            by_action.setdefault(name, []).append(ref)

        print(
            "\n::notice::Please create one PR per action."
            " You can create the PRs by running the commands below:"
        )
        for action_name in sorted(by_action):
            script = build_gh_pr_command(action_name, by_action[action_name], repo_name)
            print(f"\n# {action_name}\n{script}")

        sys.exit(1)
    else:
        print(f"All {len(action_refs)} unique action refs are on the ASF allowlist")
        if fail_on_expiry and expiring:
            sys.exit(1)


if __name__ == "__main__":
    main()
