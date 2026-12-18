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
"""Judge a commit that no branch or tag of its repository reaches.

Two very different things look the same from a clone:

* an upstream branch was force-pushed past the commit (``dtolnay/rust-toolchain``
  rebuilds its ``stable`` branch this way), so the commit is genuine but
  orphaned; and
* the commit only exists in a fork.  GitHub serves fork commits through the
  parent repository's URL and Actions runs them, so a pin to one looks like a
  pin to the upstream action (an "impostor" commit).

Reachability is decided on the host, before the build, from a commits-only
clone: the build runs the action's own code, which must not be able to change
the answer.

Only evidence outside the commit graph tells the two cases apart.  The commit
passes when GitHub verified its signature, the signer (the committer, whose
key GitHub checks; never the free-text author) has commits of their own on the
default branch, and its parent is on that branch; anything less fails.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass, field

from .github_client import GitHubClient

#: GitHub signs commits it creates for any web or API caller as this account,
#: whatever author the caller names, so it proves no maintainer's identity.
WEB_FLOW = "web-flow"


def commit_reachable(repo_url: str, commit_hash: str) -> bool:
    """Whether a branch or tag of *repo_url* reaches *commit_hash*.

    A bare ``--filter=tree:0`` clone holds every commit reachable from every
    branch and tag, and no trees or files.  ``rev-list --all`` walks only those
    local commits.  Never ask such a clone for a missing object (``cat-file``,
    ``show``): git would fetch it from the remote by SHA, and a fork's commit
    would then look reachable.  Any failure counts as unreachable, so the
    commit is checked rather than trusted.
    """
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    with tempfile.TemporaryDirectory(prefix="verify-reach-") as tmp:
        clone = subprocess.run(
            ["git", "clone", "--bare", "--filter=tree:0", "--quiet", repo_url, tmp],
            capture_output=True, text=True, env=env,
        )
        if clone.returncode != 0:
            return False
        commits = subprocess.run(
            ["git", "-C", tmp, "rev-list", "--all"],
            capture_output=True, text=True, env=env,
        )
        if commits.returncode != 0:
            return False
        return commit_hash in commits.stdout.split()


@dataclass
class UnreachableCommitAssessment:
    """What the GitHub API says about an unreachable commit."""

    ok: bool
    findings: list[str] = field(default_factory=list)


def assess_unreachable_commit(
    org: str, repo: str, commit_hash: str, gh: GitHubClient,
) -> UnreachableCommitAssessment:
    """Decide whether an unreachable commit can be trusted as upstream's own."""
    findings: list[str] = []
    commit = gh._get(f"repos/{org}/{repo}/commits/{commit_hash}")
    if not isinstance(commit, dict):
        return UnreachableCommitAssessment(False, ["the GitHub API did not return the commit"])

    verification = (commit.get("commit") or {}).get("verification") or {}
    # GitHub checks the signature against the committer's keys; the author is
    # whatever the commit says, so it never identifies the signer.
    signer = (commit.get("committer") or {}).get("login")
    signed = bool(verification.get("verified")) and verification.get("reason") == "valid"
    if not signed:
        findings.append(f"signature not verified ({verification.get('reason') or 'unsigned'})")
    elif not signer:
        signed = False
        findings.append("signature verified, but the committer has no GitHub account")
    elif signer == WEB_FLOW:
        signed = False
        findings.append(
            "signed by GitHub (web-flow) on behalf of a web or API caller, "
            "which proves no maintainer's identity"
        )
    else:
        findings.append(f"signature verified by GitHub for committer {signer}")

    meta = gh._get(f"repos/{org}/{repo}")
    default_branch = meta.get("default_branch") if isinstance(meta, dict) else None
    if not default_branch:
        findings.append("the default branch could not be read")
        return UnreachableCommitAssessment(False, findings)

    parents = [p.get("sha") for p in commit.get("parents") or [] if p.get("sha")]
    parent_on_default = False
    for parent in parents:
        compare = gh._get(f"repos/{org}/{repo}/compare/{parent}...{default_branch}")
        if isinstance(compare, dict) and compare.get("status") in ("ahead", "identical"):
            parent_on_default = True
            findings.append(f"parent {parent[:12]} is on {default_branch}")
            break
    if not parent_on_default:
        findings.append(f"no parent is on {default_branch}")

    signer_on_default = False
    if signed and signer:
        own = gh._get(
            f"repos/{org}/{repo}/commits?sha={default_branch}&author={signer}&per_page=1"
        )
        signer_on_default = isinstance(own, list) and bool(own)
        findings.append(
            f"{signer} {'has' if signer_on_default else 'has no'} commits on {default_branch}"
        )

    ok = signed and parent_on_default and signer_on_default
    return UnreachableCommitAssessment(ok, findings)
