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

Only evidence outside the commit graph tells them apart.  The commit passes
when GitHub verified its signature, its parent is on the default branch, and
the signer has commits of their own on that branch; anything less fails.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .github_client import GitHubClient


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
    signer = (commit.get("author") or {}).get("login")
    signed = bool(verification.get("verified"))
    if signed:
        findings.append(f"signature verified by GitHub (author: {signer or 'no GitHub account'})")
    else:
        findings.append(f"signature not verified ({verification.get('reason') or 'unsigned'})")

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
