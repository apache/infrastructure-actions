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
"""Security analysis checks for GitHub Actions."""

import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import requests
from rich.markup import escape

from .console import console
from .github_client import GitHubClient
from .action_ref import (
    fetch_action_yml,
    fetch_file_from_github,
    extract_composite_uses,
    detect_action_type_from_yml,
)
from .approved_actions import find_approved_versions


# Orgs we trust to the point of not descending into their nested action graph.
TRUSTED_ORGS = {"actions", "github"}

# Verifier-action references that are treated as trust leaves. When a parent
# action.yml `uses:` one of these, the walker yields the visit as a stub and
# does not descend into the verifier's own action graph.
#
# Why: a verification action is itself the root of the artifact-trust chain
# from its caller's perspective. Descending in would surface its bootstrap
# installer (e.g. carabiner-dev/actions/install/ampel), which downloads the
# verifier binary without an inline checksum/signature — a chicken-and-egg
# problem the installer cannot solve. We accept the verifier ref's
# hash-pinned commit as the trust anchor instead.
#
# Each entry is (org, repo, sub_path). Keep in sync with
# `_VERIFICATION_USES_PATTERNS` below — same identities, different layer.
TRUSTED_VERIFIER_REFS: set[tuple[str, str, str]] = {
    ("carabiner-dev", "actions", "ampel/verify"),
    ("slsa-framework", "slsa-verifier-action", ""),
}

# Exemptions file for the lock-file-presence check.  Path matches the
# convention used by approved_actions.ACTIONS_YML.
LOCK_FILE_EXEMPTIONS_YML = (
    Path(__file__).resolve().parent.parent.parent / "lock_file_exemptions.yml"
)


def _load_lock_file_exemptions(
    path: Path = LOCK_FILE_EXEMPTIONS_YML,
) -> dict[tuple[str, str], set[str]]:
    """Parse lock_file_exemptions.yml into {(org, repo): {ecosystems}}.

    Uses a minimal line-based parser rather than PyYAML to keep the dependency
    surface small (the rest of this project also avoids pulling in yaml).
    Supported subset:
        org/repo:
          - ecosystem1
          - ecosystem2
    Comments (``#``) and blank lines are ignored.  Keys are lowercased so
    lookups are case-insensitive (``Pypa/cibuildwheel`` == ``pypa/cibuildwheel``).
    """
    result: dict[tuple[str, str], set[str]] = {}
    if not path.exists():
        return result

    current: tuple[str, str] | None = None
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line[0].isspace() and line.endswith(":"):
            orgrepo = line[:-1].strip().strip("'\"")
            if "/" in orgrepo:
                org, repo = orgrepo.split("/", 1)
                current = (org.lower(), repo.lower())
                result.setdefault(current, set())
            else:
                current = None
            continue
        if current is not None:
            stripped = line.lstrip()
            if stripped.startswith("- "):
                ecosystem = stripped[2:].strip().strip("'\"")
                if ecosystem:
                    result[current].add(ecosystem)
    return result


# Reviewed, content-pinned exemptions for the unverified-JS-download check.
JS_DOWNLOAD_EXEMPTIONS_YML = (
    Path(__file__).resolve().parent.parent.parent / "js_download_exemptions.yml"
)

_BLOB_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _load_js_download_exemptions(
    path: Path = JS_DOWNLOAD_EXEMPTIONS_YML,
) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """Parse js_download_exemptions.yml into {(org, repo): {(path, blob_sha)}}.

    Same minimal line-based subset as ``_load_lock_file_exemptions``::

        org/repo:
          - path/to/file.ts@<40-hex blob sha>

    An entry without a well-formed 40-hex blob SHA is ignored, so a typo can
    only leave a finding flagged, never exempt a file it didn't pin.
    """
    result: dict[tuple[str, str], set[tuple[str, str]]] = {}
    if not path.exists():
        return result

    current: tuple[str, str] | None = None
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line[0].isspace() and line.endswith(":"):
            orgrepo = line[:-1].strip().strip("'\"")
            if "/" in orgrepo:
                org, repo = orgrepo.split("/", 1)
                current = (org.lower(), repo.lower())
                result.setdefault(current, set())
            else:
                current = None
            continue
        if current is not None:
            stripped = line.lstrip()
            if stripped.startswith("- "):
                entry = stripped[2:].strip().strip("'\"")
                file_path, sep, blob = entry.rpartition("@")
                blob = blob.lower()
                if sep and file_path and _BLOB_SHA_RE.match(blob):
                    result[current].add((file_path, blob))
    return result


def _git_blob_sha(content: str) -> str:
    """Git blob SHA-1 of ``content`` encoded as UTF-8 (``git hash-object``)."""
    data = content.encode("utf-8")
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


@dataclass
class VisitedAction:
    """One node in a depth-first walk of a composite action graph.

    The root action is yielded with ``depth=0`` and ``incoming_ref=None``.
    Every nested action reached via a ``uses:`` ref is yielded with the
    raw ref info (``incoming_ref``) and its parent's ``action.yml`` body
    (``parent_yml``) so checks can report how it was reached (line number,
    tag comment, etc.) without re-fetching.

    For ``local`` and ``docker-ref`` terminals the walker yields a
    minimal stub (``action_yml=None``) since there's no corresponding
    ``action.yml`` to fetch. For trusted-org refs reached at depth > 0,
    the walker yields a stub as well and does not descend — matching
    the pre-refactor behaviour of the two per-check recursions.
    """
    org: str
    repo: str
    commit_hash: str
    sub_path: str
    depth: int
    action_yml: str | None
    action_type: str  # "composite", "docker", "node<N>", "local", "docker-ref", "trusted", "unknown"
    incoming_ref: dict | None
    parent_yml: str | None
    approved: bool
    trusted: bool


def walk_actions(
    org: str, repo: str, commit_hash: str, sub_path: str = "",
    max_depth: int = 3,
) -> Iterator[VisitedAction]:
    """Walk the composite action graph depth-first in pre-order.

    Yields each unique action once (keyed by ``org/repo/sub_path@commit``).
    Fetches each ``action.yml`` at most once per call — and the shared
    ``fetch_action_yml`` cache makes it free across multiple walks within
    a single CLI run. Each check can consume the stream as a pure
    function: ``for v in walk_actions(...): do_check(v)``.

    Descent rules (matching the two legacy per-check recursions):
      * Local (``./path``) and docker (``docker://…``) refs are terminal.
      * Non-hash-pinned refs are yielded but not descended.
      * Trusted-org refs at depth > 0 are yielded as stubs and not
        descended (no ``action.yml`` fetch).
      * Otherwise composite actions — and node actions that themselves
        reference other actions — are descended.
    """
    visited: set[str] = set()

    def _walk(
        o: str, r: str, c: str, s: str, depth: int,
        incoming_ref: dict | None, parent_yml: str | None,
    ) -> Iterator[VisitedAction]:
        if incoming_ref and incoming_ref.get("is_local"):
            yield VisitedAction(
                org=o, repo=r, commit_hash=c, sub_path=s, depth=depth,
                action_yml=None, action_type="local",
                incoming_ref=incoming_ref, parent_yml=parent_yml,
                approved=True, trusted=False,
            )
            return
        if incoming_ref and incoming_ref.get("is_docker"):
            yield VisitedAction(
                org=o, repo=r, commit_hash=c, sub_path=s, depth=depth,
                action_yml=None, action_type="docker-ref",
                incoming_ref=incoming_ref, parent_yml=parent_yml,
                approved=True, trusted=False,
            )
            return

        trusted = o in TRUSTED_ORGS or (o, r, s) in TRUSTED_VERIFIER_REFS
        if depth > 0 and trusted:
            yield VisitedAction(
                org=o, repo=r, commit_hash=c, sub_path=s, depth=depth,
                action_yml=None, action_type="trusted",
                incoming_ref=incoming_ref, parent_yml=parent_yml,
                approved=True, trusted=True,
            )
            return

        key = f"{o}/{r}/{s}@{c}"
        if key in visited:
            return
        visited.add(key)

        action_yml = fetch_action_yml(o, r, c, s)
        action_type = "unknown"
        if action_yml:
            action_type = detect_action_type_from_yml(action_yml)

        approved = False
        if incoming_ref and incoming_ref.get("is_hash_pinned"):
            approved_list = find_approved_versions(o, r)
            approved = c in {v["hash"] for v in approved_list}

        yield VisitedAction(
            org=o, repo=r, commit_hash=c, sub_path=s, depth=depth,
            action_yml=action_yml, action_type=action_type,
            incoming_ref=incoming_ref, parent_yml=parent_yml,
            approved=approved, trusted=trusted,
        )

        if depth >= max_depth:
            return
        if not action_yml:
            return
        if incoming_ref and not incoming_ref.get("is_hash_pinned"):
            return

        for nested in extract_composite_uses(action_yml):
            yield from _walk(
                nested.get("org", ""), nested.get("repo", ""),
                nested.get("ref", ""), nested.get("sub_path", ""),
                depth + 1, nested, action_yml,
            )

    yield from _walk(org, repo, commit_hash, sub_path, 0, None, None)


def analyze_nested_actions(
    org: str, repo: str, commit_hash: str, sub_path: str = "",
    ci_mode: bool = False, gh: GitHubClient | None = None,
) -> tuple[list[str], list[dict]]:
    """Analyze actions referenced in composite steps.

    Consumes :func:`walk_actions` in pre-order so each unique nested
    action is displayed exactly once (matching the legacy ordering)
    while sharing its ``action.yml`` fetches with every other check
    that walks the same graph.

    Returns ``(warnings, checked_actions)`` where ``checked_actions``
    is a list of dicts describing each nested action inspected
    (used by the verification summary).
    """
    warnings: list[str] = []
    checked: list[dict] = []

    first = True
    header_printed = False
    for visit in walk_actions(org, repo, commit_hash, sub_path):
        # The root visit is not "nested"; it only provides the action.yml
        # from which the first layer of uses: refs were resolved. Warn if
        # its action.yml could not be fetched — the graph is unreachable.
        if first:
            first = False
            if visit.action_yml is None and visit.action_type != "trusted":
                warnings.append(
                    f"Could not fetch action.yml for "
                    f"{visit.org}/{visit.repo}@{visit.commit_hash[:12]}"
                )
            continue

        if not header_printed:
            console.print()
            console.rule("[bold]Nested Action Analysis[/bold]")
            header_printed = True

        ref_info = visit.incoming_ref or {}
        parent_yml = visit.parent_yml or ""
        indent = "  " * visit.depth

        raw = ref_info.get("raw", "")
        line = ref_info.get("line_num", 0)

        if visit.action_type == "local":
            console.print(
                f"{indent}[dim]line {line}:[/dim] [cyan]{escape(raw)}[/cyan] [dim](local action)[/dim]"
            )
            checked.append({
                "action": raw, "type": "local", "pinned": True,
                "approved": True, "status": "ok",
            })
            continue

        if visit.action_type == "docker-ref":
            console.print(
                f"{indent}[dim]line {line}:[/dim] [cyan]{escape(raw)}[/cyan] [dim](docker reference)[/dim]"
            )
            checked.append({
                "action": raw, "type": "docker-ref", "pinned": True,
                "approved": True, "status": "ok",
            })
            continue

        r_org, r_repo, r_sub = visit.org, visit.repo, visit.sub_path
        ref_str = visit.commit_hash
        display_name = f"{r_org}/{r_repo}"
        if r_sub:
            display_name += f"/{r_sub}"

        entry: dict = {
            "action": display_name, "ref": ref_str,
            "pinned": ref_info.get("is_hash_pinned", False),
            "approved": False, "type": "unknown", "status": "ok",
            "depth": visit.depth,
        }

        if not ref_info.get("is_hash_pinned"):
            console.print(
                f"{indent}[dim]line {line}:[/dim] [red]✗[/red] "
                f"{escape(display_name)}@{escape(ref_str)} [red bold](NOT hash-pinned — uses tag/branch!)[/red bold]"
            )
            warnings.append(
                f"Nested action {display_name}@{ref_str} is NOT pinned to a commit hash"
            )
            entry["status"] = "fail"
            checked.append(entry)
            continue

        entry["approved"] = visit.approved
        tag_comment = ""
        for yml_line in parent_yml.splitlines():
            if ref_str in yml_line and "#" in yml_line:
                tag_comment = yml_line.split("#", 1)[1].strip()
                break
        entry["tag"] = tag_comment

        # ref_str is 40 hex chars here; org/repo come straight from the
        # uses: line, and a "]" in them would end the [link=] tag early.
        pinned_ref = f"{escape(display_name)}@{ref_str[:12]}"
        if _GITHUB_NAME.fullmatch(r_org) and _GITHUB_NAME.fullmatch(r_repo):
            pinned_ref = (
                f"[link=https://github.com/{r_org}/{r_repo}/commit/{ref_str}]"
                f"{pinned_ref}[/link]"
            )
        if visit.approved:
            console.print(
                f"{indent}[dim]line {line}:[/dim] [green]✓[/green] {pinned_ref} "
                f"[green](hash-pinned, in our approved list)[/green]"
            )
        else:
            tag_display = f" [dim]# {escape(tag_comment)}[/dim]" if tag_comment else ""
            console.print(
                f"{indent}[dim]line {line}:[/dim] [green]✓[/green] {pinned_ref}"
                f"{tag_display} [yellow](hash-pinned, NOT in our approved list)[/yellow]"
            )
            warnings.append(
                f"Nested action {display_name}@{ref_str[:12]} is not in our approved actions list"
            )
            entry["status"] = "warn"

        entry["trusted"] = visit.trusted

        if visit.action_type == "trusted":
            # Trusted-org refs are yielded as stubs (no action.yml fetch).
            # Fetch lazily just to attach the action type for the summary;
            # the shared cache means any other check that already walked
            # this repo gets a hit here.
            trusted_yml = fetch_action_yml(r_org, r_repo, ref_str, r_sub)
            nested_type = detect_action_type_from_yml(trusted_yml) if trusted_yml else "unknown"
            entry["type"] = nested_type
            console.print(
                f"{indent}  [dim]↳ {nested_type} action "
                f"(trusted org '{r_org}' — skipping deep inspection)[/dim]"
            )
        elif visit.action_type == "composite":
            entry["type"] = "composite"
            console.print(
                f"{indent}  [dim]↳ composite action — analyzing nested steps...[/dim]"
            )
        elif visit.action_type.startswith("node"):
            entry["type"] = visit.action_type
            node_ver = visit.action_type.replace("node", "")
            main_path = ""
            if visit.action_yml:
                for yml_line in visit.action_yml.splitlines():
                    main_m = re.match(r"\s+main:\s*['\"]?(\S+?)['\"]?\s*$", yml_line)
                    if main_m:
                        main_path = main_m.group(1)
                        break
            if main_path:
                has_dist = fetch_file_from_github(r_org, r_repo, ref_str, main_path) is not None
            else:
                has_dist = fetch_file_from_github(r_org, r_repo, ref_str, "dist/index.js") is not None
            dist_status = (
                f"[green]has {main_path or 'dist/'}[/green]" if has_dist
                else "[dim]no compiled JS found[/dim]"
            )
            console.print(
                f"{indent}  [dim]↳ {visit.action_type} action (Node.js {node_ver}), {dist_status}[/dim]"
            )
            if visit.action_yml and extract_composite_uses(visit.action_yml):
                nested_uses = extract_composite_uses(visit.action_yml)
                console.print(
                    f"{indent}  [dim]↳ node action also references "
                    f"{len(nested_uses)} other action(s) — inspecting...[/dim]"
                )
        elif visit.action_type == "docker":
            entry["type"] = "docker"
            if visit.action_yml:
                for yml_line in visit.action_yml.splitlines():
                    img_m = re.search(r"image:\s*['\"]?(\S+?)['\"]?\s*$", yml_line.strip())
                    if img_m:
                        image = img_m.group(1)
                        if image.startswith("Dockerfile") or image.startswith("./"):
                            console.print(f"{indent}  [dim]↳ docker action (local Dockerfile)[/dim]")
                        elif "@sha256:" in image:
                            console.print(f"{indent}  [dim]↳ docker action, image digest-pinned[/dim]")
                        else:
                            console.print(f"{indent}  [dim]↳ docker action, image: {escape(image)}[/dim]")
                        break
        else:
            entry["type"] = visit.action_type
            console.print(f"{indent}  [dim]↳ {visit.action_type} action[/dim]")

        checked.append(entry)

    return warnings, checked


def _dockerfile_from_action_yml(action_yml: str | None, sub_path: str = "") -> str | None:
    """Resolve the repo-relative Dockerfile a docker action's ``runs.image:`` names.

    A docker action is free to point ``image:`` at any path, under any name:
    ``google/oss-fuzz``'s cifuzz actions use
    ``image: '../../../build_fuzzers.Dockerfile'``, which both renames the file
    and places it three levels above the action directory. Probing only
    ``<sub_path>/Dockerfile`` misses those entirely.

    Returns ``None`` when there is no ``image:``, when it names a pre-built
    registry image (``docker://…`` — handled separately, since there is no
    Dockerfile to read), or when the path escapes the repository root.
    """
    if not action_yml:
        return None

    for line in action_yml.splitlines():
        img_m = re.search(r"image:\s*['\"]?(\S+?)['\"]?\s*$", line.strip())
        if not img_m:
            continue
        image = img_m.group(1)
        if image.startswith("docker://"):
            return None
        resolved = posixpath.normpath(posixpath.join(sub_path, image))
        # `..` that climbs past the repo root is not a path we can fetch.
        if resolved.startswith("..") or posixpath.isabs(resolved):
            return None
        return resolved

    return None


def resolve_dockerfile_candidates(
    org: str, repo: str, commit_hash: str, sub_path: str = "",
) -> list[str]:
    """Repo-relative paths that may hold this action's Dockerfile, best first.

    The path named by ``runs.image:`` wins over the conventional locations,
    because it is the one the runner actually builds.
    """
    candidates = ["Dockerfile"]
    if sub_path:
        candidates.insert(0, f"{sub_path}/Dockerfile")

    named = _dockerfile_from_action_yml(
        fetch_action_yml(org, repo, commit_hash, sub_path), sub_path
    )
    if named and named not in candidates:
        candidates.insert(0, named)

    return candidates


def analyze_dockerfile(
    org: str, repo: str, commit_hash: str, sub_path: str = "",
) -> list[str]:
    """Analyze Dockerfiles in the action for security concerns."""
    warnings: list[str] = []

    candidates = resolve_dockerfile_candidates(org, repo, commit_hash, sub_path)

    found_dockerfile = False
    for path in candidates:
        content = fetch_file_from_github(org, repo, commit_hash, path)
        if content is None:
            continue
        found_dockerfile = True

        console.print()
        console.rule(f"[bold]Dockerfile Analysis ({path})[/bold]")

        lines = content.splitlines()
        from_lines = []
        suspicious_cmds = []
        stage_names: set[str] = set()

        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue

            from_match = re.match(r"FROM\s+(\S+)(?:\s+AS\s+(\S+))?\s*$", stripped, re.IGNORECASE)
            if from_match:
                image = from_match.group(1).strip()
                stage_alias = from_match.group(2)
                from_lines.append((i, image))
                if image in stage_names:
                    console.print(
                        f"  [green]✓[/green] [dim]line {i}:[/dim] FROM {escape(image)} "
                        f"[green](multi-stage reference)[/green]"
                    )
                elif "@sha256:" in image:
                    console.print(
                        f"  [green]✓[/green] [dim]line {i}:[/dim] FROM {escape(image)} "
                        f"[green](digest-pinned)[/green]"
                    )
                elif ":" in image and not image.endswith(":latest"):
                    tag = image.split(":")[-1]
                    console.print(
                        f"  [yellow]~[/yellow] [dim]line {i}:[/dim] FROM {escape(image)} "
                        f"[yellow](tag-pinned to '{tag}', but not digest-pinned)[/yellow]"
                    )
                    warnings.append(f"Dockerfile FROM {image} is tag-pinned, not digest-pinned")
                else:
                    console.print(
                        f"  [red]✗[/red] [dim]line {i}:[/dim] FROM {escape(image)} "
                        f"[red bold](unpinned or :latest!)[/red bold]"
                    )
                    warnings.append(f"Dockerfile FROM {image} is not pinned")
                if stage_alias:
                    stage_names.add(stage_alias)
                continue

            lower = stripped.lower()
            if any(cmd in lower for cmd in ["curl ", "wget ", "git clone"]):
                if "requirements" not in lower and "pip" not in lower:
                    suspicious_cmds.append((i, stripped))
            if re.search(r"https?://(?!github\.com|pypi\.org|registry\.npmjs\.org|dl-cdn\.alpinelinux\.org)", lower):
                url_match = re.search(r"(https?://\S+)", stripped)
                if url_match:
                    suspicious_cmds.append((i, f"External URL: {url_match.group(1)}"))

        if suspicious_cmds:
            console.print()
            console.print("  [yellow]Potentially suspicious commands:[/yellow]")
            for line_num, cmd in suspicious_cmds:
                console.print(f"    [dim]line {line_num}:[/dim] [yellow]{escape(cmd)}[/yellow]")
                warnings.append(f"Dockerfile line {line_num}: {cmd[:80]}")
        elif from_lines:
            console.print(f"  [green]✓[/green] No suspicious commands detected")

    if not found_dockerfile:
        action_yml = fetch_action_yml(org, repo, commit_hash, sub_path)
        if action_yml:
            for line in action_yml.splitlines():
                m = re.search(r"image:\s*['\"]?(docker://\S+)['\"]?", line.strip())
                if m:
                    console.print()
                    console.rule("[bold]Docker Image Analysis[/bold]")
                    image = m.group(1)
                    console.print(f"  [dim]Docker image reference:[/dim] {escape(image)}")
                    if "@sha256:" in image:
                        console.print(f"  [green]✓[/green] Image is digest-pinned")
                    else:
                        console.print(f"  [yellow]![/yellow] Image is NOT digest-pinned")
                        warnings.append(f"Docker image {image} is not digest-pinned")

    return warnings


_EXPRESSION = re.compile(r"\$\{\{.*?\}\}")

# Characters GitHub allows in an owner or repository name.
_GITHUB_NAME = re.compile(r"[A-Za-z0-9_.-]+")

# A step-level ``env:`` entry whose whole value is the action path, e.g.
# ``ACTION_PATH: ${{ github.action_path }}``.
_ACTION_PATH_ENV_ALIAS = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(['\"]?)"
    r"\$\{\{\s*github\.action_path\s*\}\}\2\s*$",
    re.MULTILINE,
)


def _action_path_prefix(action_yml: str) -> re.Pattern[str]:
    """Build the regex matching an action-path prefix in ``action_yml``.

    Besides ``${{ github.action_path }}/`` and ``$GITHUB_ACTION_PATH/``, any
    variable the action aliases to the action path through ``env:`` counts:
    DigitalPebble/aspen v1.4.1 (#1585) sets ``ACTION_PATH`` and runs
    ``bash "$ACTION_PATH/scripts/install-binary.sh"``, which otherwise
    resolves to a nonexistent ``ACTION_PATH/...`` path and the script that
    downloads the binary is silently skipped.
    """
    names = {"GITHUB_ACTION_PATH"}
    names.update(m.group(1) for m in _ACTION_PATH_ENV_ALIAS.finditer(action_yml))
    alternation = "|".join(re.escape(n) for n in sorted(names))
    return re.compile(
        r"(?:\$\{\{\s*github\.action_path\s*\}\}|\$\{?(?:" + alternation + r")\}?)/"
    )


def _script_ref_text(line: str, action_path_prefix: re.Pattern[str]) -> str:
    """Normalise an ``action.yml`` line for script-path discovery.

    Action-path prefixes are dropped so ``$GITHUB_ACTION_PATH/scripts/x.sh``
    and ``${{ github.action_path }}/scripts/x.sh`` resolve to
    ``scripts/x.sh`` — the bare env-var form otherwise yields a bogus
    ``GITHUB_ACTION_PATH/...`` path.  Any other ``${{ }}`` expression is
    blanked rather than causing the whole line to be skipped, so an input
    or token passed to a script cannot hide the script itself.
    """
    return _EXPRESSION.sub(" ", action_path_prefix.sub("", line))


def analyze_scripts(
    org: str, repo: str, commit_hash: str, sub_path: str = "",
) -> list[str]:
    """Analyze scripts referenced by the action for suspicious patterns."""
    warnings: list[str] = []
    action_yml = fetch_action_yml(org, repo, commit_hash, sub_path)
    if not action_yml:
        return warnings

    script_files: set[str] = set()

    action_path_prefix = _action_path_prefix(action_yml)
    for line in action_yml.splitlines():
        stripped = _script_ref_text(line.strip(), action_path_prefix)
        for ext in (".py", ".sh", ".bash", ".rb", ".pl"):
            matches = re.findall(r"(?<![.\w])[\w][\w./-]*" + re.escape(ext) + r"\b", stripped)
            for m in matches:
                clean = m.lstrip("./").strip("'\"")
                if "steps." in clean or "outputs." in clean or "inputs." in clean:
                    continue
                if re.search(r"https?://.*" + re.escape(m), stripped):
                    continue
                if clean and ("/" not in clean or clean.count("/") <= 2):
                    script_files.add(clean)

    dockerfile_content = fetch_file_from_github(org, repo, commit_hash, "Dockerfile")
    if sub_path:
        sub_df = fetch_file_from_github(org, repo, commit_hash, f"{sub_path}/Dockerfile")
        if sub_df:
            dockerfile_content = sub_df
    if dockerfile_content:
        for line in dockerfile_content.splitlines():
            stripped = line.strip()
            if stripped.startswith("COPY") or stripped.startswith("ADD"):
                for ext in (".py", ".sh", ".bash"):
                    matches = re.findall(r"[\w./-]+" + re.escape(ext), stripped)
                    for m in matches:
                        clean = m.strip().lstrip("/")
                        if "/" in clean:
                            clean = clean.rsplit("/", 1)[-1]
                        if clean:
                            script_files.add(clean)
            if stripped.startswith("ENTRYPOINT") or stripped.startswith("CMD"):
                for ext in (".py", ".sh", ".bash"):
                    matches = re.findall(r"[\w./-]+" + re.escape(ext), stripped)
                    for m in matches:
                        clean = m.strip().lstrip("/")
                        if "/" in clean:
                            clean = clean.rsplit("/", 1)[-1]
                        if clean:
                            script_files.add(clean)

    # Scripts nothing references from action.yml or a Dockerfile still ship
    # with the action and still run when the entrypoint shells out to them.
    script_files.update(_discover_shell_script_files(org, repo, commit_hash, sub_path))

    if not script_files:
        return warnings

    console.print()
    console.rule("[bold]Script Analysis[/bold]")

    suspicious_patterns = [
        (r"eval\s*\(", "eval() call — potential code injection"),
        (r"exec\s*\(", "exec() call — potential code injection"),
        (r"subprocess\.call\(.*shell\s*=\s*True", "subprocess with shell=True"),
        (r"os\.system\s*\(", "os.system() call"),
        (r"base64\.b64decode|atob\(", "base64 decoding — potential obfuscation"),
        (r"\\x[0-9a-f]{2}", "hex-escaped strings — potential obfuscation"),
        (r"requests?\.(get|post|put|delete|patch)\s*\(", "HTTP request (review target URL)"),
        (r"urllib\.request", "urllib request (review target URL)"),
        (r"socket\.", "socket operations"),
    ]

    for script_path in sorted(script_files):
        base_path = f"{sub_path}/{script_path}" if sub_path else script_path
        content = fetch_file_from_github(org, repo, commit_hash, base_path)
        if content is None:
            content = fetch_file_from_github(org, repo, commit_hash, script_path)
        if content is None:
            console.print(f"  [dim]⊘ {script_path} (not found at commit)[/dim]")
            continue

        line_count = len(content.splitlines())
        console.print(
            f"  [green]✓[/green] [link=https://github.com/{org}/{repo}/blob/{commit_hash}/{base_path}]"
            f"{script_path}[/link] [dim]({line_count} lines)[/dim]"
        )

        findings: list[tuple[int, str, str]] = []
        for i, line in enumerate(content.splitlines(), 1):
            for pattern, description in suspicious_patterns:
                if re.search(pattern, line):
                    findings.append((i, description, line.strip()[:100]))

        if findings:
            seen_patterns: set[str] = set()
            for line_num, desc, snippet in findings:
                if desc not in seen_patterns:
                    seen_patterns.add(desc)
                    console.print(
                        f"    [yellow]![/yellow] [dim]line {line_num}:[/dim] "
                        f"[yellow]{desc}[/yellow]"
                    )
                    console.print(f"      [dim]{escape(snippet)}[/dim]")
            if len(findings) > len(seen_patterns):
                console.print(
                    f"    [dim]({len(findings)} total findings, "
                    f"{len(findings) - len(seen_patterns)} similar suppressed)[/dim]"
                )

    return warnings


def analyze_lock_files(
    org: str, repo: str, commit_hash: str, sub_path: str = "",
    exemptions: dict[tuple[str, str], set[str]] | None = None,
) -> list[str]:
    """Verify each detected dependency manifest has a matching lock file.

    Downstream build verification relies on a clean rebuild producing the same
    output as the published artifacts. That reproducibility depends on every
    transitive dependency being pinned — which is the lock file's job. A
    manifest (package.json, pyproject.toml, go.mod, ...) without a matching
    lock file means `npm install` / `pip install` / `go get` would resolve to
    whatever version is latest at build time, making verification impossible.

    A missing lock file when the corresponding manifest is present is
    returned as a hard error. Manifests that don't declare dependencies
    (e.g. a bare pyproject.toml with only tool config, a Rust library crate
    that conventionally doesn't commit Cargo.lock) are reported as skipped.

    ``exemptions`` maps ``(org, repo)`` to a set of ecosystem names where a
    missing lock file is tolerated — for library-first projects (cibuildwheel,
    setup-dart) that don't commit lock files per their ecosystem convention.
    Defaults to the contents of ``lock_file_exemptions.yml`` at the repo root.

    Returns a list of error strings (empty = pass).
    """
    if exemptions is None:
        exemptions = _load_lock_file_exemptions()
    exempted_ecosystems = exemptions.get((org.lower(), repo.lower()), set())

    errors: list[str] = []
    header_shown = False

    def _show_header() -> None:
        nonlocal header_shown
        if not header_shown:
            console.print()
            console.rule("[bold]Lock File Presence[/bold]")
            header_shown = True

    def _candidate_paths(name: str) -> list[str]:
        if sub_path:
            return [f"{sub_path}/{name}", name]
        return [name]

    def _find(name: str) -> tuple[str, str] | None:
        for p in _candidate_paths(name):
            c = fetch_file_from_github(org, repo, commit_hash, p)
            if c is not None:
                return p, c
        return None

    # (ecosystem, manifest, [acceptable lock files in priority order])
    ecosystems: list[tuple[str, str, list[str]]] = [
        # aube (jdx/aube) writes aube-lock.yaml in pnpm's lockfileVersion 9
        # format — same resolved-version + sha512-integrity guarantees the
        # other node lock files give, under a different filename.
        ("node",   "package.json",   ["package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb", "aube-lock.yaml"]),
        ("python", "pyproject.toml", ["uv.lock", "poetry.lock", "pdm.lock", "requirements.txt"]),
        ("python", "Pipfile",        ["Pipfile.lock"]),
        ("deno",   "deno.json",      ["deno.lock"]),
        ("deno",   "deno.jsonc",     ["deno.lock"]),
        ("dart",   "pubspec.yaml",   ["pubspec.lock"]),
        ("ruby",   "Gemfile",        ["Gemfile.lock"]),
        ("go",     "go.mod",         ["go.sum"]),
        ("rust",   "Cargo.toml",     ["Cargo.lock"]),
    ]

    for ecosystem, manifest, lock_options in ecosystems:
        found = _find(manifest)
        if found is None:
            continue
        mpath, mcontent = found

        # Rust libraries conventionally don't commit Cargo.lock — only binary
        # crates / workspaces do. Detect via [lib] without [[bin]] in the
        # root manifest (workspaces are treated as needing a lock).
        if ecosystem == "rust":
            has_lib = bool(re.search(r"(?m)^\s*\[lib\]", mcontent))
            has_bin = bool(re.search(r"(?m)^\s*\[\[bin\]\]", mcontent))
            has_workspace = bool(re.search(r"(?m)^\s*\[workspace\]", mcontent))
            if has_lib and not has_bin and not has_workspace:
                _show_header()
                console.print(
                    f"  [dim]⊘[/dim] {ecosystem}: {mpath} looks like a library crate — "
                    "Cargo.lock is not conventionally committed"
                )
                continue

        # pyproject.toml is often a bare config file (ruff/black/mypy settings)
        # with no dependencies. Skip if no deps section is declared.
        if manifest == "pyproject.toml":
            has_deps = bool(re.search(
                r"(?m)^\s*("
                r"dependencies\s*="
                r"|\[project\.optional-dependencies\]"
                r"|\[tool\.poetry\.dependencies\]"
                r"|\[tool\.poetry\.dev-dependencies\]"
                r"|\[tool\.poetry\.group\..+?\.dependencies\]"
                r"|\[tool\.pdm\.dev-dependencies\]"
                r")",
                mcontent,
            ))
            if not has_deps:
                _show_header()
                console.print(
                    f"  [dim]⊘[/dim] {ecosystem}: {mpath} declares no dependencies"
                )
                continue

        # go.mod without any `require` directives has no third-party deps and
        # thus no go.sum to generate.
        if manifest == "go.mod":
            has_require = bool(re.search(r"(?m)^\s*require\b", mcontent))
            if not has_require:
                _show_header()
                console.print(
                    f"  [dim]⊘[/dim] {ecosystem}: {mpath} has no require directives"
                )
                continue

        # package.json that declares no dependencies has no transitive deps
        # to pin — a lock file would describe an empty graph.  Bundled-action
        # release tags (release-please style) commonly ship a minimal
        # ``package.json`` like ``{"type": "module"}`` next to a self-
        # contained ``index.js``; the runtime behaviour comes from the
        # bundle, not from npm install.
        if manifest == "package.json":
            try:
                pkg = json.loads(mcontent)
            except json.JSONDecodeError:
                pkg = {}
            has_deps = isinstance(pkg, dict) and any(
                pkg.get(k) for k in (
                    "dependencies",
                    "devDependencies",
                    "peerDependencies",
                    "optionalDependencies",
                    "bundledDependencies",
                    "bundleDependencies",
                )
            )
            if not has_deps:
                _show_header()
                console.print(
                    f"  [dim]⊘[/dim] {ecosystem}: {mpath} declares no dependencies"
                )
                continue

        found_lock: str | None = None
        for lock in lock_options:
            lp = _find(lock)
            if lp is not None:
                found_lock = lp[0]
                break

        _show_header()
        manifest_link = (
            f"[link=https://github.com/{org}/{repo}/blob/{commit_hash}/{mpath}]"
            f"{mpath}[/link]"
        )
        if found_lock:
            lock_link = (
                f"[link=https://github.com/{org}/{repo}/blob/{commit_hash}/{found_lock}]"
                f"{found_lock}[/link]"
            )
            console.print(
                f"  [green]✓[/green] {ecosystem}: {manifest_link} → {lock_link}"
            )
        elif ecosystem in exempted_ecosystems:
            console.print(
                f"  [dim]⊘[/dim] {ecosystem}: {manifest_link} has no matching lock file "
                f"— exempted in lock_file_exemptions.yml (library-first project)"
            )
        else:
            console.print(
                f"  [red]✗[/red] {ecosystem}: {manifest_link} has no matching lock file "
                f"(expected one of: {', '.join(lock_options)})"
            )
            errors.append(
                f"{mpath}: missing lock file; expected one of "
                f"{', '.join(lock_options)} so transitive dependencies are pinned"
            )

    return errors


def analyze_dependency_pinning(
    org: str, repo: str, commit_hash: str, sub_path: str = "",
) -> list[str]:
    """Analyze dependency files for pinning practices."""
    warnings: list[str] = []

    req_candidates = [
        "requirements.txt", "requirements/runtime.txt",
        "requirements/runtime.in", "requirements/runtime-prerequisites.txt",
        "requirements/runtime-prerequisites.in",
    ]
    if sub_path:
        req_candidates = [f"{sub_path}/{r}" for r in req_candidates] + req_candidates

    found_reqs = False
    for req_path in req_candidates:
        content = fetch_file_from_github(org, repo, commit_hash, req_path)
        if content is None:
            continue

        if not found_reqs:
            console.print()
            console.rule("[bold]Dependency Pinning Analysis[/bold]")
            found_reqs = True

        lines = content.splitlines()
        total_deps = 0
        pinned_deps = 0
        unpinned_deps = []
        has_hashes = False

        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("-"):
                continue
            if stripped.startswith("-c "):
                continue

            total_deps += 1
            if "--hash=" in stripped or "\\$" in stripped:
                has_hashes = True

            if "==" in stripped:
                pinned_deps += 1
            elif "~=" in stripped or ">=" in stripped:
                pinned_deps += 1
                pkg_name = re.split(r"[~>=<!\s]", stripped)[0]
                if ".in" in req_path:
                    pass
                else:
                    unpinned_deps.append((pkg_name, stripped))
            else:
                pkg_name = re.split(r"[~>=<!\s\[]", stripped)[0]
                if pkg_name and not pkg_name.startswith("("):
                    unpinned_deps.append((pkg_name, stripped))

        is_compiled = req_path.endswith(".txt")
        file_type = "compiled" if is_compiled else "input"

        if total_deps > 0:
            pin_pct = (pinned_deps / total_deps) * 100
            status = "[green]✓[/green]" if pin_pct >= 90 else "[yellow]![/yellow]"
            console.print(
                f"  {status} [link=https://github.com/{org}/{repo}/blob/{commit_hash}/{req_path}]"
                f"{req_path}[/link] [dim]({file_type})[/dim]: "
                f"{pinned_deps}/{total_deps} deps pinned ({pin_pct:.0f}%)"
            )

            if unpinned_deps and is_compiled:
                for pkg, spec in unpinned_deps[:5]:
                    console.print(f"    [yellow]![/yellow] [dim]{escape(spec)}[/dim]")
                    warnings.append(f"{req_path}: {pkg} not strictly pinned")
                if len(unpinned_deps) > 5:
                    console.print(f"    [dim]... and {len(unpinned_deps) - 5} more[/dim]")

    pkg_json_path = f"{sub_path}/package.json" if sub_path else "package.json"
    content = fetch_file_from_github(org, repo, commit_hash, pkg_json_path)
    if content:
        if not found_reqs:
            console.print()
            console.rule("[bold]Dependency Pinning Analysis[/bold]")
            found_reqs = True

        try:
            pkg = json.loads(content)
            for dep_type in ("dependencies", "devDependencies"):
                deps = pkg.get(dep_type, {})
                if not deps:
                    continue
                unpinned = [
                    (name, ver) for name, ver in deps.items()
                    if not re.match(r"^\d+\.\d+\.\d+$", ver)
                ]
                total = len(deps)
                pinned = total - len(unpinned)
                pin_pct = (pinned / total) * 100 if total else 100
                status = "[green]✓[/green]" if pin_pct >= 80 else "[yellow]![/yellow]"
                console.print(
                    f"  {status} {pkg_json_path} {escape(f'[{dep_type}]')}: "
                    f"{pinned}/{total} deps exact-pinned ({pin_pct:.0f}%)"
                )
                if unpinned[:5]:
                    for name, ver in unpinned[:5]:
                        console.print(f"    [dim]{escape(f'{name}: {ver}')}[/dim]")
        except (json.JSONDecodeError, KeyError):
            pass

    lock_files = ["package-lock.json", "yarn.lock", "pnpm-lock.yaml", "aube-lock.yaml"]
    if sub_path:
        lock_files = [f"{sub_path}/{lf}" for lf in lock_files] + lock_files
    for lf_path in lock_files:
        content = fetch_file_from_github(org, repo, commit_hash, lf_path)
        if content is not None:
            if not found_reqs:
                console.print()
                console.rule("[bold]Dependency Pinning Analysis[/bold]")
                found_reqs = True
            console.print(f"  [green]✓[/green] Lock file present: {lf_path}")
            break

    return warnings


def analyze_action_metadata(
    org: str, repo: str, commit_hash: str, sub_path: str = "",
) -> list[str]:
    """Analyze action.yml metadata for security-relevant fields."""
    warnings: list[str] = []
    action_yml = fetch_action_yml(org, repo, commit_hash, sub_path)
    if not action_yml:
        return warnings

    console.print()
    console.rule("[bold]Action Metadata Analysis[/bold]")

    lines = action_yml.splitlines()

    sensitive_input_patterns = [
        (r"default:\s*\$\{\{\s*secrets\.", "input defaults to a secret"),
        (r"default:\s*\$\{\{\s*github\.token", "input defaults to github.token"),
    ]
    for i, line in enumerate(lines, 1):
        for pattern, desc in sensitive_input_patterns:
            if re.search(pattern, line):
                console.print(
                    f"  [yellow]![/yellow] [dim]line {i}:[/dim] "
                    f"[yellow]{desc}[/yellow]"
                )
                console.print(f"    [dim]{escape(line.strip()[:100])}[/dim]")
                warnings.append(f"action.yml line {i}: {desc}")

    dangerous_shell_patterns = [
        (r"curl\s+.*\|\s*(ba)?sh", "pipe-to-shell (curl | sh) — high risk"),
        (r"wget\s+.*\|\s*(ba)?sh", "pipe-to-shell (wget | sh) — high risk"),
        (r'\$\{\{\s*inputs\.', "direct input interpolation in shell (injection risk)"),
        (r'GITHUB_ENV', "writes to GITHUB_ENV (can affect subsequent steps)"),
        (r'GITHUB_PATH', "writes to GITHUB_PATH (can affect subsequent steps)"),
        (r'GITHUB_OUTPUT', None),
    ]

    shell_findings: list[tuple[int, str, str]] = []

    def scan_shell_line(line_num: int, raw: str, snippet: str) -> None:
        for pattern, desc in dangerous_shell_patterns:
            if desc is None:
                continue
            if re.search(pattern, raw):
                shell_findings.append((line_num, desc, snippet[:100]))

    in_run_block = False
    run_key_indent = 0
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        # Blank lines are part of a block scalar, so they never close one.
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())

        # `run: |` (or `>`) opens a block scalar whose body must be indented
        # deeper than the `run:` key itself.
        if re.match(r"(?:-\s+)?run:\s*[|>][-+\d]*\s*$", stripped):
            in_run_block = True
            run_key_indent = indent
            continue

        # `run: some-command` is self-contained: scan the command on this
        # line, but do not treat what follows as shell body.
        if re.match(r"(?:-\s+)?run:\s+\S", stripped):
            in_run_block = False
            scan_shell_line(i, line, stripped)
            continue

        # Content at or left of the `run:` key closes the block scalar. This
        # is what keeps sibling keys out of the shell body -- notably `env:`,
        # where binding an input to an environment variable is the
        # recommended way to keep it out of the script text. Scanning those
        # lines reports the mitigation as if it were the injection.
        if in_run_block and indent <= run_key_indent:
            in_run_block = False

        if in_run_block:
            scan_shell_line(i, line, stripped)

    if shell_findings:
        seen: set[str] = set()
        shown = 0
        for line_num, desc, snippet in shell_findings:
            key = desc
            if key not in seen:
                seen.add(key)
                console.print(
                    f"  [yellow]![/yellow] [dim]line {line_num}:[/dim] "
                    f"[yellow]{desc}[/yellow]"
                )
                console.print(f"    [dim]{escape(snippet)}[/dim]")
                if "high risk" in desc or "injection" in desc:
                    warnings.append(f"action.yml line {line_num}: {desc}")
                shown += 1
        if len(shell_findings) > shown:
            console.print(
                f"  [dim]({len(shell_findings)} total shell findings, "
                f"{len(shell_findings) - shown} similar suppressed)[/dim]"
            )
    else:
        console.print("  [green]✓[/green] No dangerous shell patterns in run: blocks")

    env_secrets = []
    for i, line in enumerate(lines, 1):
        if re.search(r"\$\{\{\s*secrets\.", line):
            env_secrets.append((i, line.strip()[:100]))
    if env_secrets:
        console.print(f"  [dim]ℹ[/dim] Secrets referenced in {len(env_secrets)} place(s):")
        for line_num, snippet in env_secrets[:5]:
            console.print(f"    [dim]line {line_num}: {escape(snippet)}[/dim]")
    else:
        console.print("  [green]✓[/green] No secrets referenced")

    step_count = sum(1 for line in lines if re.match(r"\s+- name:", line))
    run_count = sum(1 for line in lines if re.match(r"\s+run:", line.rstrip()))
    uses_count = sum(1 for line in lines if re.match(r"\s+uses:", line.rstrip()))
    console.print(
        f"  [dim]ℹ[/dim] {step_count} step(s): "
        f"{uses_count} uses: action(s) + {run_count} run: block(s)"
    )

    return warnings


# Commands that fetch resources over HTTP(S). Dockerfile ADD <url> is also a download.
_DOWNLOAD_LINE_PATTERNS = [
    re.compile(r"\bcurl\b", re.IGNORECASE),
    re.compile(r"\bwget\b", re.IGNORECASE),
    re.compile(r"\bInvoke-WebRequest\b", re.IGNORECASE),
    re.compile(r"\biwr\b", re.IGNORECASE),
    re.compile(r"^\s*ADD\s+https?://", re.IGNORECASE),
]

# Extensions that typically indicate binary or executable downloads.
_BINARY_EXTS = (
    ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar", ".zip",
    ".exe", ".msi", ".deb", ".rpm", ".dmg", ".pkg", ".appimage",
    ".jar", ".so", ".dylib", ".dll", ".bin",
)

# --- Variable-URL downloads -------------------------------------------------
#
# The common "resolve, then fetch" installer shape never puts a literal URL
# on the download line:
#
#     LOCATION="$(curl -s "$RELEASE_URL" | jq -r '.assets[].browser_download_url' | grep "$TARGET$")"
#     curl -sSfL --output "$TARGET" "$LOCATION"
#     tar -xf "$TARGET" && mv tool ./bin/
#
# orhun/git-cliff-action's install.sh (apache/infrastructure-actions#1311)
# is exactly this, and the literal-URL scan reported "no downloads" for it.
# A download line whose URL is a shell variable counts when it is written
# to a file (not piped or command-substituted as data) and the same file
# then treats the result as a binary: extracts it, marks it executable,
# moves it into a ``bin/`` dir, or prepends it to ``GITHUB_PATH``.

# ``$URL`` / ``${URL}`` on the download line.
_SHELL_VAR_REF = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?")

# curl only writes to a file with an explicit output flag: ``-o``/``-O`` in
# any short-flag cluster (``-fsSLo``), or the long forms.
_CURL_TO_FILE = re.compile(
    r"(?:^|\s)(?:-[a-zA-Z]*[oO][a-zA-Z]*|--output|--remote-name(?:-all)?)(?=\s|=|$)"
)
# wget writes to a file by default; only ``-O-`` / ``--output-document=-``
# send the body to stdout.
_WGET_TO_STDOUT = re.compile(
    r"(?:^|\s)-[a-zA-Z]*O\s*-(?=\s|$)|--output-document(?:=|\s+)-(?=\s|$)"
)
# PowerShell writes to a file only with ``-OutFile``.
_IWR_TO_FILE = re.compile(r"-OutFile\b", re.IGNORECASE)

# File-level "the download is a binary" markers for shell scripts.
_SHELL_BINARY_HANDLE_PATTERNS = [
    re.compile(r"\btar\s+(?:-|x|--extract)"),
    re.compile(r"\b(?:unzip|gunzip|unxz|bunzip2)\b"),
    re.compile(r"\b7z\s+[xe]\b"),
    re.compile(r"\bExpand-Archive\b", re.IGNORECASE),
    re.compile(r"\bchmod\s+(?:[ugoa]*\+x|[0-7]*[1357][0-7]*)\b"),
    re.compile(r"\binstall\s+-m\b"),
    re.compile(r"\b(?:mv|cp)\b[^\n]*\bbin/"),
    re.compile(r"\$\{?GITHUB_PATH\b"),
]


def _is_variable_url_download(stripped: str) -> bool:
    """True when a download-command line fetches a shell-variable URL into a file."""
    if not _SHELL_VAR_REF.search(stripped):
        return False
    lower = stripped.lower()
    if re.search(r"\bcurl\b", lower):
        return bool(_CURL_TO_FILE.search(stripped))
    if re.search(r"\bwget\b", lower):
        return not _WGET_TO_STDOUT.search(stripped)
    if re.search(r"\b(?:iwr|invoke-webrequest)\b", lower):
        return bool(_IWR_TO_FILE.search(stripped))
    return False


# Pipe-to-shell: curl/wget output piped straight into a shell interpreter.
_PIPE_TO_SHELL = re.compile(
    r"\b(curl|wget|iwr|Invoke-WebRequest)\b[^\n]*\|\s*(ba|z|k|a)?sh\b",
    re.IGNORECASE,
)

# Package-manager invocations that bring their own integrity verification —
# skip these so we don't flag `curl` mentioned as an arg to a package manager.
_PKG_MANAGER_MARKERS = (
    "apt-get", "apt install", "apt update", "apt-cache",
    "apk add", "apk update", "yum install", "dnf install",
    "zypper install", "pacman -s", "brew install",
    "pip install", "pip3 install", "pipx install", "uv pip", "uv tool",
    "npm install", "npm ci", "pnpm install", "yarn install", "yarn add",
    "gem install", "go install ", "go get ", "cargo install ",
    "choco install", "scoop install",
    "tdnf install", "microdnf install",
)

# Patterns indicating cryptographic verification of a downloaded artifact.
_VERIFICATION_PATTERNS = [
    re.compile(r"\bsha(1|256|384|512)sum\b"),
    re.compile(r"\bmd5sum\b"),
    re.compile(r"\bb2sum\b"),
    re.compile(r"\bshasum\s+-a\s+(1|256|384|512)\b"),
    re.compile(r"\bopenssl\s+(dgst|sha256|sha512)", re.IGNORECASE),
    re.compile(r"\bgpg2?\b[^\n]*--verify", re.IGNORECASE),
    re.compile(r"\bcosign\s+verify", re.IGNORECASE),
    re.compile(r"\bslsa-verifier\b"),
    re.compile(r"\bgh\s+attestation\s+verify\b"),
    re.compile(r"\bminisign\b"),
    re.compile(r"\bssh-keygen\s+-Y\s+verify\b"),
    re.compile(r"\bCertUtil\b[^\n]*-hashfile", re.IGNORECASE),
    re.compile(r"\bGet-FileHash\b", re.IGNORECASE),
    # Inline checksum compare:  echo "<hash>  file" | sha256sum -c
    re.compile(r'["\'][a-f0-9]{32,}\s+\*?\S+["\']', re.IGNORECASE),
]

# `uses:` references to external composite/JS actions that perform
# cryptographic verification of a downloaded artifact. When a step in an
# action.yml invokes one of these, downloads in sibling run blocks (or in
# scripts referenced from the same action.yml) are considered verified —
# the verification just happens in a separate step rather than inline.
_VERIFICATION_USES_PATTERNS = [
    # carabiner-dev Ampel: policy-driven signature/attestation verification.
    re.compile(r"\buses:\s*[\"']?carabiner-dev/actions/ampel/verify\b", re.IGNORECASE),
    # SLSA provenance verifier.
    re.compile(r"\buses:\s*[\"']?slsa-framework/slsa-verifier-action\b", re.IGNORECASE),
    # GitHub-native attestation verification.
    re.compile(r"\buses:\s*[\"']?actions/attest-verify\b", re.IGNORECASE),
]


# Patterns indicating a JS/TS download of a remote artifact. Most JS actions
# that fetch binaries go through @actions/tool-cache's downloadTool (which
# does NOT verify checksums), or via node's http/https, fetch, axios, or
# @actions/http-client. Each of these should have a companion hash/signature
# check in the same file to count as verified.
_JS_DOWNLOAD_PATTERNS = [
    re.compile(r"\btc\.downloadTool\s*\("),
    re.compile(r"(?<![a-zA-Z_.])downloadTool\s*\("),
    re.compile(r"\bfetch\s*\([^)]*['\"`]https?://"),
    re.compile(r"\bhttps?\.(?:get|request)\s*\("),
    re.compile(r"\baxios(?:\.(?:get|post|request))?\s*\("),
    re.compile(r"\bnew\s+HttpClient\s*\("),
    re.compile(r"\brequire\(\s*['\"`]node-fetch['\"`]"),
]

# Markers indicating the response of an HTTP call is consumed as *data* —
# parsed for a value rather than written to disk and executed/extracted.
# A "data fetch" with these markers and no binary-handling markers (see
# below) anywhere in the file is exempt from the unverified-download check,
# since there is no binary or executable to verify in the first place.
_JS_DATA_PARSE_PATTERNS = [
    re.compile(r"\.match\s*\("),
    re.compile(r"\.matchAll\s*\("),
    re.compile(r"\.replace\s*\("),
    re.compile(r"\.test\s*\("),
    re.compile(r"\bJSON\.parse\s*\("),
    re.compile(r"\bparseInt\s*\("),
    re.compile(r"\bparseFloat\s*\("),
    re.compile(r"\bNumber\s*\("),
    re.compile(r"\.split\s*\("),
    re.compile(r"\.includes\s*\("),
    re.compile(r"\.startsWith\s*\("),
    re.compile(r"\.endsWith\s*\("),
    re.compile(r"\.toLowerCase\s*\(\)"),
    re.compile(r"\.toUpperCase\s*\(\)"),
    # @actions/http-client JSON helpers (postJson/getJson/putJson/patchJson/
    # delJson/requestJson) auto-parse the response body as JSON. Reaching for
    # these is an explicit "treat the response as structured data" signal
    # — typical of OIDC/RPC token-exchange calls, not binary downloads.
    # The optional ``<...>`` admits TypeScript generic type parameters
    # (``http.postJson<IdToken>(...)``); without it the regex misses the
    # exact call shape rubygems/configure-rubygems-credentials uses.
    re.compile(r"\.(?:get|post|put|patch|del|request)Json(?:\s*<[^>]*>)?\s*\("),
    # An ``Accept: application/json`` header on the same line as an HTTP
    # call is an unambiguous "I'm asking for JSON, not bytes" signal.
    # graalvm/setup-graalvm's GDS metadata calls
    # (``http.get(requestUrl, { accept: 'application/json' })``) hit this.
    re.compile(r"['\"`]accept['\"`]\s*:\s*['\"`]application/json", re.IGNORECASE),
    # Authorization header with token/Bearer auth: the file is making
    # an authenticated API call, not pulling a public binary.  Public
    # release-asset downloads from S3/CDN/GitHub Releases don't use
    # bearer auth, so this is a strong "API client, not downloader"
    # signal. manusa/actions-setup-minikube's ``src/github.js`` helper
    # — a thin axios wrapper that sets ``headers.Authorization =
    # `token ${githubToken}`` and returns the raw response — hits this.
    re.compile(
        r"\bAuthorization\b\s*[:=]\s*[`\"'](?:token |Bearer )",
        re.IGNORECASE,
    ),
]

# Markers indicating the response is treated as a binary or executable —
# extracted, written to disk, made executable, or executed.  If any of these
# appear anywhere in the file the download stays subject to the verification
# requirement, regardless of any data-parse markers also present.
_JS_BINARY_HANDLE_PATTERNS = [
    re.compile(r"\btc\.extract(?:Tar|Zip|7z|Xar)\s*\("),
    re.compile(r"\btc\.cache(?:File|Dir)\s*\("),
    re.compile(r"\bfs\.(?:writeFile|writeFileSync|createWriteStream|copyFile|copyFileSync|rename|renameSync)\b"),
    re.compile(r"\bexec\.exec(?:Async)?\s*\("),
    re.compile(r"\bchild_process\b"),
    re.compile(r"\bspawn(?:Sync)?\s*\("),
    re.compile(r"\bchmod(?:Sync)?\s*\("),
    re.compile(r"['\"`]chmod\s+\+x"),
]

# Verification patterns in JS/TS source: node crypto, WebCrypto, or common
# sigstore/cosign / custom "verify" helper names.
_JS_VERIFICATION_PATTERNS = [
    re.compile(r"\bcrypto\.createHash\s*\("),
    re.compile(r"\bcrypto\.subtle\.digest\b"),
    re.compile(r"\bsubtle\.verify\s*\("),
    re.compile(r"\b@noble/hashes\b"),
    re.compile(r"\bsigstore\b", re.IGNORECASE),
    re.compile(r"\bcosign\b", re.IGNORECASE),
    re.compile(r"\bverifySignature\b"),
    re.compile(r"\bverifyChecksum\b"),
    re.compile(r"\bcomputeHash\b"),
    # Bare ``createHash('sha…')`` — the function imported via
    # ``import { createHash } from 'crypto'`` rather than dereferenced
    # off the module object.  Common in TypeScript actions
    # (e.g. graalvm/setup-graalvm's ``calculateSHA256``).  Require a
    # ``sha`` literal so we don't false-positive on unrelated
    # ``createHash`` identifiers from other libraries.
    re.compile(r"\bcreateHash\s*\(\s*['\"`]sha", re.IGNORECASE),
    # Custom helper-function names that imply a SHA computation or
    # checksum comparison.  Catches ``calculateSHA256(...)``, ``verifyHash``,
    # ``computeChecksum``, etc. when they're defined or called within
    # the file under inspection.
    re.compile(r"\bcalculate(?:SHA[\d]+|Checksum|Digest)\b", re.IGNORECASE),
    re.compile(r"\bverifyHash\b"),
    re.compile(r"\bcomputeChecksum\b"),
    # ``validate*`` checksum helpers — the call site counts as verification
    # even when the helper's implementation lives in a sibling module.
    # astral-sh/setup-uv's ``src/download/download-version.ts`` downloads via
    # ``tc.downloadTool`` then immediately calls ``validateChecksum(checksum,
    # downloadPath, …)`` (imported from ``./checksum/checksum``), which SHA-256s
    # the artifact against a provided checksum or the built-in KNOWN_CHECKSUMS
    # table.  v8.2.0 extracted that validation into the sibling module, moving
    # the ``createHash`` token out of this file and tripping the same-file
    # heuristic — the call name is the evidence that survives the refactor.
    re.compile(
        r"\bvalidate(?:Checksum|Hash|Digest|SHA\d*|FileChecksum)\b",
        re.IGNORECASE,
    ),
    # Same idea under the ``verify*`` prefix (``verifyChecksum`` / ``verifyHash``
    # are matched above).  biomejs/setup-biome's ``src/setup.ts`` downloads via
    # ``downloadTool(asset.url)`` and then calls ``verifyDigest(cliPath,
    # asset.digest)``, whose SHA-256 body lives in the sibling ``./digest.ts``
    # (biomejs/setup-biome#509, after the #1571 bypass merge).
    re.compile(r"\bverify(?:Digest|SHA\d*)\b", re.IGNORECASE),
    # Helper call whose name denotes hashing a file with an explicit SHA
    # algorithm — e.g. ``fileSHA256(path)``, ``getSHA512(...)``.  As with the
    # ``validate*`` helpers above, the ``createHash`` implementation often
    # lives in a sibling util module, so within the downloader file the call
    # name is the surviving verification evidence.  opentofu/setup-opentofu's
    # ``lib/setup-tofu.js`` computes ``await fileSHA256(pathToCLIZip)`` (the
    # ``createHash('sha256')`` body is in ``lib/util.js``) and throws when the
    # hash isn't in the release's ``SHA256SUMS`` list; without this the v2.0.2
    # bump (#980) false-flagged the download as unverified.
    re.compile(r"\b\w*SHA(?:1|256|384|512)\w*\s*\(", re.IGNORECASE),
]

_JS_SOURCE_EXTENSIONS = (".ts", ".js", ".mjs", ".cjs")
_SHELL_SCRIPT_EXTENSIONS = (".sh", ".bash", ".ps1")
_JS_SCAN_DIR_PREFIXES = ("src/", "lib/", "source/", "sources/", "scripts/")
_JS_EXCLUDE_DIR_PREFIXES = (
    "dist/", "build/", "out/", "node_modules/", "coverage/",
    "__tests__/", "test/", "tests/", "examples/", "example/",
    "docs/", ".github/",
)


def _line_is_pkg_manager(line: str) -> bool:
    lower = line.lower()
    return any(marker in lower for marker in _PKG_MANAGER_MARKERS)


def _file_is_pure_data_fetch(content: str) -> bool:
    """Return True if the file fetches HTTP responses purely as data.

    Heuristic: the file has at least one data-parse marker (regex .match,
    JSON.parse, parseInt, etc.) AND no binary-handling marker (tc.extractTar,
    fs.writeFile, exec.exec, chmod +x, etc.).  When both hold, the response
    is being consumed as a string/number rather than persisted or executed,
    so there is no binary to verify in the first place.

    This is intentionally a per-file heuristic rather than per-finding: a
    file that mixes a real binary download with a metadata fetch should
    keep the strict check, since we cannot reliably scope which usage
    follows which call without a real AST.
    """
    has_parse = any(p.search(content) for p in _JS_DATA_PARSE_PATTERNS)
    if not has_parse:
        return False
    has_binary_handle = any(p.search(content) for p in _JS_BINARY_HANDLE_PATTERNS)
    return not has_binary_handle


# Function-definition shapes — the regex below matches any of these on
# their own line, so the download-pattern scanner can skip them.  Without
# this guard ``async function downloadTool(...)`` would be mis-flagged as
# a download call simply because the regex sees ``downloadTool(``.
_JS_FUNCTION_DEFINITION_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?"
    r"(?:async\s+)?function\s*\*?\s*\w+\s*[(<]"
)


def _find_binary_downloads_js(content: str) -> list[tuple[int, str]]:
    """Find lines in JS/TS source that fetch remote artifacts.

    Flags calls to ``tc.downloadTool`` / ``downloadTool``, bare ``fetch`` to
    an http(s) URL, node's ``http(s).get`` / ``.request``, ``axios.*``, and
    ``new HttpClient()``. Skips comment-only lines and function definitions
    (a ``function downloadTool(...)`` declaration isn't itself a download).

    Files that look like pure data fetches (response parsed as a value, not
    persisted or executed) return no findings — see ``_file_is_pure_data_fetch``
    for the heuristic.
    """
    if _file_is_pure_data_fetch(content):
        return []
    findings: list[tuple[int, str]] = []
    for i, line in enumerate(content.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("*"):
            continue
        if _JS_FUNCTION_DEFINITION_RE.match(line):
            continue
        if any(p.search(line) for p in _JS_DOWNLOAD_PATTERNS):
            findings.append((i, stripped[:120]))
    return findings


def _list_repo_files(org: str, repo: str, commit_hash: str) -> list[str]:
    """List every blob path in the repo at ``commit_hash`` via the trees API.

    Returns an empty list on error, auth failure, or truncated results (the
    caller should treat "no files discovered" as best-effort, not canonical).
    """
    url = f"https://api.github.com/repos/{org}/{repo}/git/trees/{commit_hash}?recursive=1"
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = requests.get(url, timeout=15, headers=headers)
        if not resp.ok:
            return []
        data = resp.json()
        if data.get("truncated"):
            return []
        return [t["path"] for t in data.get("tree", []) if t.get("type") == "blob"]
    except requests.RequestException:
        return []


def _discover_js_source_files(
    org: str, repo: str, commit_hash: str, sub_path: str,
) -> list[tuple[str, str]]:
    """Return ``(path, content)`` for JS/TS source files worth scanning.

    Includes files at the repo root and under conventional source dirs
    (``src/``, ``lib/``, …). Excludes compiled output, vendored modules,
    test/example dirs, and generated docs. For monorepo sub-actions the
    ``sub_path`` acts as a prefix filter.
    """
    files: list[tuple[str, str]] = []
    all_paths = _list_repo_files(org, repo, commit_hash)
    if not all_paths:
        return files

    prefix = f"{sub_path.rstrip('/')}/" if sub_path else ""
    for path in all_paths:
        if prefix and not path.startswith(prefix):
            continue
        rel = path[len(prefix):] if prefix else path
        if not rel.endswith(_JS_SOURCE_EXTENSIONS):
            continue
        if any(rel.startswith(d) for d in _JS_EXCLUDE_DIR_PREFIXES):
            continue
        if "/" in rel and not any(rel.startswith(d) for d in _JS_SCAN_DIR_PREFIXES):
            continue
        content = fetch_file_from_github(org, repo, commit_hash, path)
        if content is not None:
            files.append((rel, content))
    return files


def _discover_shell_script_files(
    org: str, repo: str, commit_hash: str, sub_path: str,
) -> list[str]:
    """Return repo paths of committed shell/interpreter scripts worth scanning.

    ``analyze_scripts`` otherwise only learns about a script when action.yml or
    a Dockerfile names it.  A node action's entrypoint is free to shell out to
    a script that neither file mentions -- uraimo/run-on-arch-action declares
    ``main: src/run-on-arch.js``, which then ``exec()``s ``src/run-on-arch.sh``
    -- so the script that actually invokes docker went unscanned.  Discover
    them from the tree instead.

    Unlike JS discovery there is no allow-list of source directories: a
    script in ``bin/`` or ``tools/`` runs just as well, and the download
    check relies on this list to cover scripts action.yml reaches through a
    path it can't resolve.  Only the build-output, vendored, test, example,
    docs and ``.github/`` trees are left out.
    """
    paths: list[str] = []
    all_paths = _list_repo_files(org, repo, commit_hash)
    if not all_paths:
        return paths

    prefix = f"{sub_path.rstrip('/')}/" if sub_path else ""
    for path in all_paths:
        if prefix and not path.startswith(prefix):
            continue
        rel = path[len(prefix):] if prefix else path
        if not rel.endswith(_SHELL_SCRIPT_EXTENSIONS):
            continue
        if any(rel.startswith(d) for d in _JS_EXCLUDE_DIR_PREFIXES):
            continue
        paths.append(rel)
    return paths


# Marks a download warning from a script action.yml doesn't reference, so the
# summary can say so instead of "verification present".
UNREFERENCED_SCRIPT_DOWNLOAD = "unverified download in a script action.yml does not reference"


def _fetch_action_file(
    org: str, repo: str, commit_hash: str, sub_path: str, path: str,
) -> str | None:
    """Fetch ``path`` relative to the action directory, then the repo root."""
    if sub_path:
        content = fetch_file_from_github(org, repo, commit_hash, f"{sub_path}/{path}")
        if content is not None:
            return content
    return fetch_file_from_github(org, repo, commit_hash, path)


def _match_shipped_script(reference: str, shipped: list[str]) -> str | None:
    """Return the shipped script that ``reference`` names, if any.

    ``reference`` is a path from action.yml whose prefix didn't expand, such
    as ``TOOLS/scripts/x.sh``.  It names the longest shipped path it ends
    with on a segment boundary: ``scripts/x.sh`` over a root ``x.sh``.
    """
    matches = [s for s in shipped if reference.endswith("/" + s)]
    return max(matches, key=len) if matches else None


def _continued_commands(content: str) -> list[tuple[int, int, str]]:
    """Join backslash-continued shell lines into one logical command.

    Returns ``(first_line_num, last_line_num, line)`` for each command that
    spans more than one physical line.  Long ``curl`` calls routinely put the
    output flag and URL on continuation lines, which a per-line scan never
    sees together with the command name.  A comment ends at its newline even
    with a trailing backslash, so a comment never starts a continuation.
    """
    result: list[tuple[int, int, str]] = []
    start, parts = 0, []
    for i, line in enumerate(content.splitlines(), 1):
        body = line.strip()
        if not parts:
            start = i
            if body.startswith("#"):
                continue
        if body.endswith("\\"):
            parts.append(body[:-1].strip())
            continue
        if parts:
            parts.append(body)
            result.append((start, i, " ".join(p for p in parts if p)))
            parts = []
    if len(parts) > 1:
        result.append((start, start + len(parts) - 1, " ".join(p for p in parts if p)))
    return result


def _is_binary_download_line(line: str, handles_binary: bool) -> bool:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return False
    if _line_is_pkg_manager(stripped):
        return False

    if _PIPE_TO_SHELL.search(line):
        return True

    if not any(p.search(stripped) for p in _DOWNLOAD_LINE_PATTERNS):
        return False

    url_match = re.search(r"https?://\S+", stripped)
    if not url_match:
        return handles_binary and _is_variable_url_download(stripped)
    url = url_match.group(0).rstrip(",;'\")}\\")

    if url.lower().endswith(_BINARY_EXTS):
        return True
    if stripped.upper().startswith("ADD "):
        return True
    return any(m in url for m in ("/releases/download/", "/bin/", "/binaries/", "/dist/"))


def _find_binary_downloads(content: str) -> list[tuple[int, str]]:
    """Find lines that download binaries or scripts over HTTP(S).

    Returns a list of ``(line_num, snippet)`` tuples. Lines that are part of a
    package-manager invocation are skipped.

    A download line needs either a literal URL that looks like a binary, or a
    shell-variable URL written to a file in a script that goes on to extract
    or install what it fetched (see :func:`_is_variable_url_download`).

    Every physical line is scanned on its own; a backslash-continued command
    is then scanned joined, and reported at its first line, only when none of
    its physical lines was already flagged.  Joining can therefore add
    findings but never hide one — e.g. a package-manager call earlier in the
    same ``RUN`` must not shield a ``curl`` on a continuation line.
    """
    handles_binary = any(p.search(content) for p in _SHELL_BINARY_HANDLE_PATTERNS)
    findings: list[tuple[int, str]] = [
        (i, line.strip()[:120])
        for i, line in enumerate(content.splitlines(), 1)
        if _is_binary_download_line(line, handles_binary)
    ]
    flagged = {i for i, _ in findings}
    for first, last, joined in _continued_commands(content):
        if flagged.isdisjoint(range(first, last + 1)) and _is_binary_download_line(joined, handles_binary):
            findings.append((first, joined[:120]))
    return sorted(findings)


def _has_verification(content: str) -> bool:
    return any(p.search(content) for p in _VERIFICATION_PATTERNS)


# Subset of the verification signal that specifically denotes GitHub build
# attestation verification (``gh attestation verify``). When a downloader
# script carries this we surface a dedicated, explicit note — it is the
# strongest of the verification mechanisms, but also one whose *enforcement*
# this static scan cannot prove (see the printed assumptions).
_ATTESTATION_VERIFY_PATTERN = re.compile(r"\bgh\s+attestation\s+verify\b")


def _has_attestation_verification(content: str) -> bool:
    return bool(_ATTESTATION_VERIFY_PATTERN.search(content))


def _print_attestation_note(path: str) -> None:
    """Explain, in green, that attestation verification was detected and what
    the static scan did (and did not) confirm by detecting it."""
    console.print(
        f"    [green]✓ GitHub build attestation verification detected "
        f"(`gh attestation verify`) in {escape(path)}[/green]"
    )
    console.print(
        "    [dim]Assumptions: this is a static text match. It confirms an "
        "attestation-verify command is present in the same file as the "
        "download; it does NOT run the installer, does NOT confirm the verify "
        "call targets the artifact that gets downloaded, and does NOT detect "
        "fail-open behaviour (e.g. verification skipped/warned when `gh` is "
        "unavailable). Treat it as 'verification mechanism present', not "
        "'verification proven to be enforced'.[/dim]"
    )


# Ampel run directly from a binary bootstrapped by
# carabiner-dev/actions/install/ampel-bootstrap rather than through the
# ampel/verify action.  install/download-and-verify v1.3.1 does this: the
# bootstrap step pins ampel by hash, and a later run block calls the
# bootstrapped binary (via the step's ``ampel-path`` output) as
# ``"$AMPEL" "${args[@]}"`` with ``args=(verify --subject=...)``, looping over
# candidate organizations.  No ``ampel verify`` text ever appears on one line,
# so the plain-text patterns above cannot see it.
_AMPEL_BOOTSTRAP_USES = re.compile(
    r"\buses:\s*[\"']?(?:carabiner-dev/actions/|\$/|\./)install/ampel-bootstrap\b",
    re.IGNORECASE,
)
_AMPEL_PATH_OUTPUT = re.compile(r"\bsteps\.[\w-]+\.outputs\.ampel-path\b")
_AMPEL_VERIFY_ARGS = re.compile(r"(?:\(\s*verify\b|\bverify\s+--subject\b)")
_AMPEL_SUBJECT_ARG = re.compile(r"--subject[=\s]")


def _uses_bootstrapped_ampel_verify(action_yml: str) -> bool:
    """True when the action bootstraps ampel and runs ``verify --subject`` with it.

    All three must hold: a ``uses:`` of the ampel-bootstrap installer, a
    reference to its ``ampel-path`` output, and a run block that builds a
    ``verify`` invocation with a ``--subject``.  The bootstrap alone proves
    nothing about the download; it has to be used to verify something.
    """
    if not _AMPEL_BOOTSTRAP_USES.search(action_yml):
        return False
    if not _AMPEL_PATH_OUTPUT.search(action_yml):
        return False
    return any(
        _AMPEL_VERIFY_ARGS.search(block) and _AMPEL_SUBJECT_ARG.search(block)
        for block in _extract_run_blocks(action_yml)
    )


def _action_yml_uses_external_verification(action_yml: str) -> bool:
    return any(
        p.search(action_yml) for p in _VERIFICATION_USES_PATTERNS
    ) or _uses_bootstrapped_ampel_verify(action_yml)


def _extract_run_blocks(action_yml: str) -> list[str]:
    """Return the textual contents of every ``run:`` block in an action.yml."""
    blocks: list[str] = []
    lines = action_yml.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"(\s*)run:\s*[|>][+-]?\s*$", line)
        if m:
            indent = len(m.group(1))
            i += 1
            block_lines: list[str] = []
            while i < len(lines):
                nxt = lines[i]
                if nxt.strip() == "":
                    block_lines.append("")
                    i += 1
                    continue
                leading = len(nxt) - len(nxt.lstrip())
                if leading <= indent:
                    break
                block_lines.append(nxt)
                i += 1
            blocks.append("\n".join(block_lines))
            continue
        m2 = re.match(r"\s*run:\s+(\S.*)$", line)
        if m2:
            blocks.append(m2.group(1))
        i += 1
    return blocks


def analyze_binary_downloads(
    org: str, repo: str, commit_hash: str, sub_path: str = "",
) -> tuple[list[str], list[str]]:
    """Scan Dockerfile, ``action.yml`` run blocks and referenced scripts for
    binary/script downloads that lack a detectable verification step.

    Returns ``(warnings, failures)``:
      * ``failures`` — downloads in a file with no verification patterns at all.
        These cause the check to fail.
      * ``warnings`` — downloads in a file that does contain verification
        (informational; reviewer should confirm coverage).
    """
    warnings: list[str] = []
    failures: list[str] = []

    files_to_scan: list[tuple[str, str]] = []
    # Paths whose verification context is the surrounding action.yml — i.e.
    # run blocks of the action.yml itself and scripts it invokes. A sibling
    # `uses:` step (e.g. carabiner-dev/actions/ampel/verify) or a sibling
    # run block with shell verification covers all of these.
    action_yml_paths: set[str] = set()

    df_candidates = [f"{sub_path}/Dockerfile", "Dockerfile"] if sub_path else ["Dockerfile"]
    for df_path in df_candidates:
        content = fetch_file_from_github(org, repo, commit_hash, df_path)
        if content:
            files_to_scan.append((df_path, content))
            break

    action_yml = fetch_action_yml(org, repo, commit_hash, sub_path)
    action_yml_provides_verify = bool(action_yml) and (
        _has_verification(action_yml)
        or _action_yml_uses_external_verification(action_yml)
    )
    if action_yml:
        for idx, block in enumerate(_extract_run_blocks(action_yml), start=1):
            if block.strip():
                path = f"action.yml [run block #{idx}]"
                files_to_scan.append((path, block))
                action_yml_paths.add(path)

    script_files: set[str] = set()
    if action_yml:
        action_path_prefix = _action_path_prefix(action_yml)
        for line in action_yml.splitlines():
            stripped = _script_ref_text(line.strip(), action_path_prefix)
            for ext in (".sh", ".bash", ".py", ".ps1"):
                for m in re.findall(r"(?<![.\w])[\w][\w./-]*" + re.escape(ext) + r"\b", stripped):
                    clean = m.lstrip("./").strip("'\"")
                    if any(p in clean for p in ("steps.", "outputs.", "inputs.")):
                        continue
                    if re.search(r"https?://.*" + re.escape(m), stripped):
                        continue
                    if clean and clean.count("/") <= 3:
                        script_files.add(clean)

    # Every script the action ships, so one action.yml reaches only through an
    # indirection we can't expand is still scanned.
    shipped_scripts = _discover_shell_script_files(org, repo, commit_hash, sub_path)
    not_in_repo: list[str] = []
    for script_path in sorted(script_files):
        content = _fetch_action_file(org, repo, commit_hash, sub_path, script_path)
        if content is None:
            # "$TOOLS/scripts/x.sh", "${{ env.DIR }}/x.sh": the prefix didn't
            # expand, but the path still names a script the action ships.
            shipped = _match_shipped_script(script_path, shipped_scripts)
            if shipped is not None:
                script_path = shipped
                content = _fetch_action_file(org, repo, commit_hash, sub_path, shipped)
        if content is None:
            not_in_repo.append(script_path)
        elif script_path not in action_yml_paths:
            files_to_scan.append((script_path, content))
            action_yml_paths.add(script_path)

    # Shipped scripts action.yml doesn't name (called from another script, or
    # through a path we can't resolve).  An unverified download in one is a
    # warning, not a failure: dev and release tooling lives here too.
    unreferenced_paths: set[str] = set()
    for script_path in shipped_scripts:
        if script_path in action_yml_paths:
            continue
        content = _fetch_action_file(org, repo, commit_hash, sub_path, script_path)
        if content is not None:
            files_to_scan.append((script_path, content))
            unreferenced_paths.add(script_path)

    # JS/TS source files: shell-pattern downloads (curl/wget) are rare here
    # but JS actions commonly fetch binaries via @actions/tool-cache etc.,
    # so discover those separately and scan with JS-specific patterns.
    js_files_to_scan = _discover_js_source_files(org, repo, commit_hash, sub_path)

    if not files_to_scan and not js_files_to_scan and not not_in_repo:
        return warnings, failures

    console.print()
    console.rule("[bold]Binary Download Verification[/bold]")

    for script_path in not_in_repo:
        console.print(
            f"  [dim]⊘ {escape(script_path)}: referenced in action.yml but not "
            f"found among the action's scripts; not scanned[/dim]"
        )

    any_downloads = False
    for path, content in files_to_scan:
        downloads = _find_binary_downloads(content)
        if not downloads:
            continue
        any_downloads = True
        verified_via_action_yml = (
            path in action_yml_paths and action_yml_provides_verify
        )
        if _has_verification(content) or verified_via_action_yml:
            note = (
                "verification present in file"
                if not verified_via_action_yml or _has_verification(content)
                else "verification present in sibling step of action.yml"
            )
            console.print(
                f"  [green]✓[/green] {escape(path)}: {len(downloads)} download(s), {note}"
            )
            if _has_attestation_verification(content):
                _print_attestation_note(path)
            for line_num, snippet in downloads[:3]:
                console.print(f"    [dim]line {line_num}:[/dim] [dim]{escape(snippet)}[/dim]")
            if len(downloads) > 3:
                console.print(f"    [dim]... and {len(downloads) - 3} more[/dim]")
            for line_num, snippet in downloads:
                warnings.append(
                    f"{path} line {line_num}: download present (review coverage): {snippet[:80]}"
                )
        elif path in unreferenced_paths:
            console.print(
                f"  [yellow]![/yellow] {escape(path)}: {len(downloads)} unverified download(s) "
                f"[yellow](script not referenced from action.yml; check whether "
                f"the action runs it)[/yellow]"
            )
            for line_num, snippet in downloads[:5]:
                console.print(f"    [dim]line {line_num}:[/dim] [yellow]{escape(snippet)}[/yellow]")
            if len(downloads) > 5:
                console.print(f"    [dim]... and {len(downloads) - 5} more[/dim]")
            for line_num, snippet in downloads:
                warnings.append(
                    f"{path} line {line_num}: {UNREFERENCED_SCRIPT_DOWNLOAD}: {snippet[:80]}"
                )
        else:
            console.print(
                f"  [red]✗[/red] {escape(path)}: {len(downloads)} unverified download(s) "
                f"[red bold](no checksum/signature check in file)[/red bold]"
            )
            for line_num, snippet in downloads[:5]:
                console.print(f"    [dim]line {line_num}:[/dim] [red]{escape(snippet)}[/red]")
            if len(downloads) > 5:
                console.print(f"    [dim]... and {len(downloads) - 5} more[/dim]")
            for line_num, snippet in downloads:
                failures.append(
                    f"{path} line {line_num}: unverified download: {snippet[:80]}"
                )

    js_exemptions = _load_js_download_exemptions().get(
        (org.lower(), repo.lower()), set(),
    )
    for path, content in js_files_to_scan:
        downloads = _find_binary_downloads_js(content)
        if not downloads:
            continue
        any_downloads = True
        blob = _git_blob_sha(content)
        if (path, blob) in js_exemptions:
            console.print(
                f"  [green]✓[/green] {escape(path)}: {len(downloads)} JS download "
                f"pattern(s) — exempted in js_download_exemptions.yml "
                f"(reviewed, pinned to blob {blob[:12]})"
            )
            for line_num, snippet in downloads:
                warnings.append(
                    f"{path} line {line_num}: JS download pattern exempted "
                    f"(reviewed, blob {blob[:12]}): {snippet[:80]}"
                )
            continue
        if any(p == path for p, _ in js_exemptions):
            console.print(
                f"  [yellow]![/yellow] {escape(path)}: exemption in "
                f"js_download_exemptions.yml is pinned to a different blob "
                f"(now {blob[:12]}); file changed, scanning it normally"
            )
        has_verify = any(p.search(content) for p in _JS_VERIFICATION_PATTERNS)
        if has_verify:
            console.print(
                f"  [green]✓[/green] {escape(path)}: {len(downloads)} JS download(s), "
                f"verification present in file"
            )
            for line_num, snippet in downloads[:3]:
                console.print(f"    [dim]line {line_num}:[/dim] [dim]{escape(snippet)}[/dim]")
            if len(downloads) > 3:
                console.print(f"    [dim]... and {len(downloads) - 3} more[/dim]")
            for line_num, snippet in downloads:
                warnings.append(
                    f"{path} line {line_num}: JS download present (review coverage): {snippet[:80]}"
                )
        else:
            console.print(
                f"  [red]✗[/red] {escape(path)}: {len(downloads)} unverified JS download(s) "
                f"[red bold](no checksum/signature check in file)[/red bold]"
            )
            for line_num, snippet in downloads[:5]:
                console.print(f"    [dim]line {line_num}:[/dim] [red]{escape(snippet)}[/red]")
            if len(downloads) > 5:
                console.print(f"    [dim]... and {len(downloads) - 5} more[/dim]")
            for line_num, snippet in downloads:
                failures.append(
                    f"{path} line {line_num}: unverified JS download: {snippet[:80]}"
                )

    if not any_downloads:
        console.print("  [green]✓[/green] No binary downloads detected")

    # Per-action trusted-download escape hatch: if every failure on this
    # action can be reattributed to a download path whose trust anchor is
    # GitHub-level (immutable release + GitHub-attested Sigstore bundle),
    # downgrade the failures to warnings.  The check is opt-in per action
    # via :data:`TRUSTED_DOWNLOAD_PROVENANCE` — actions without an entry
    # see no behaviour change.  The provenance is verified at scan time;
    # an entry alone is not enough.
    if failures and f"{org}/{repo}" in TRUSTED_DOWNLOAD_PROVENANCE:
        passed, reason = verify_trusted_download_provenance(org, repo)
        config = TRUSTED_DOWNLOAD_PROVENANCE[f"{org}/{repo}"]
        if passed:
            console.print()
            console.print(
                f"  [yellow]![/yellow] [bold]Trusted-download provenance accepted[/bold]: "
                f"{reason}"
            )
            console.print(
                f"  [dim]Rationale: {config['rationale']}[/dim]"
            )
            console.print(
                f"  [yellow]![/yellow] {len(failures)} unverified-download "
                f"finding(s) reclassified as warnings"
            )
            warnings.extend(
                f"trusted via GitHub release provenance ({reason}): {f}"
                for f in failures
            )
            failures = []
        else:
            console.print()
            console.print(
                f"  [red]✗[/red] [bold]Trusted-download provenance check FAILED[/bold]: "
                f"{reason}"
            )
            console.print(
                f"  [dim]Action {org}/{repo} is in TRUSTED_DOWNLOAD_PROVENANCE but "
                f"the runtime check did not confirm the trust anchor; treating "
                f"failures as unverified.[/dim]"
            )

    return warnings, failures


def analyze_binary_downloads_recursive(
    org: str, repo: str, commit_hash: str, sub_path: str = "",
) -> tuple[list[str], list[str]]:
    """Run :func:`analyze_binary_downloads` against every action reached by
    :func:`walk_actions` starting from the given root.

    Skips the terminal stub visits (``local``/``docker-ref``/``trusted``)
    since they have no ``action.yml`` to scan. Descent into composite,
    nested-node, and non-trusted sub-actions is handled by the walker,
    so this function no longer tracks ``_depth`` or ``_visited``.
    """
    warnings: list[str] = []
    failures: list[str] = []
    for v in walk_actions(org, repo, commit_hash, sub_path):
        if v.action_type in ("local", "docker-ref", "trusted"):
            continue
        w, f = analyze_binary_downloads(v.org, v.repo, v.commit_hash, v.sub_path)
        warnings.extend(w)
        failures.extend(f)
    return warnings, failures


def analyze_repo_metadata(
    org: str, repo: str, commit_hash: str,
) -> list[str]:
    """Check repo-level signals: license, recent commits, contributor count."""
    warnings: list[str] = []

    console.print()
    console.rule("[bold]Repository Metadata[/bold]")

    # LICENSE-APACHE / LICENSE-MIT is the Rust-ecosystem dual-license layout
    # (orhun/git-cliff-action has no bare LICENSE at all).
    for license_name in (
        "LICENSE", "LICENSE.md", "LICENSE.txt", "LICENCE", "COPYING",
        "LICENSE-APACHE", "LICENSE-MIT",
    ):
        content = fetch_file_from_github(org, repo, commit_hash, license_name)
        if content is not None:
            first_lines = content[:500].lower()
            license_type = "unknown"
            for name, pattern in [
                ("MIT", "mit license"),
                ("Apache 2.0", "apache license"),
                ("BSD", "bsd"),
                ("GPL", "gnu general public"),
                ("ISC", "isc license"),
                ("MPL", "mozilla public"),
            ]:
                if pattern in first_lines:
                    license_type = name
                    break
            console.print(f"  [green]✓[/green] License: {license_name} ({license_type})")
            break
    else:
        console.print(f"  [yellow]![/yellow] No LICENSE file found")
        warnings.append("No LICENSE file found in repository")

    for sec_name in ("SECURITY.md", ".github/SECURITY.md"):
        content = fetch_file_from_github(org, repo, commit_hash, sec_name)
        if content is not None:
            console.print(f"  [green]✓[/green] Security policy: {sec_name}")
            break
    else:
        console.print(f"  [dim]ℹ[/dim] No SECURITY.md found")

    well_known_orgs = {
        "actions", "github", "google-github-actions", "aws-actions",
        "azure", "docker", "hashicorp", "pypa", "gradle",
    }
    if org in well_known_orgs:
        console.print(f"  [green]✓[/green] Well-known org: [bold]{org}[/bold]")
    else:
        console.print(f"  [dim]ℹ[/dim] Org: {org} (not in well-known list)")

    return warnings


# Extensions that strongly indicate a pre-compiled native binary.  An action
# shipping any of these in its tree is running opaque executable code that
# the JS-rebuild check cannot reconcile with source.
_IN_TREE_BINARY_EXTENSIONS = (
    ".exe", ".dll", ".so", ".dylib", ".bin",
    ".deb", ".rpm", ".pkg", ".dmg", ".msi", ".appimage",
    ".o", ".a", ".lib", ".obj",
    ".class", ".jar", ".war",
    ".wasm",
)

# Binaries a JS bundler copies into the output directory as dependency assets
# rather than the action committing them by hand.  These are deleted before
# the rebuild (see build_action.Dockerfile) so that a byte-identical file
# coming back proves the rebuild produced it.
_REBUILDABLE_BINARY_EXTENSIONS = (
    ".wasm", ".node", ".so", ".dll", ".dylib", ".exe",
)

# Cross-compiled binary naming convention used by Go, Rust, and similar
# toolchains: ``<name>-<os>-<arch>`` with an optional ``.exe``.  Catches
# the runs-on/action shape (main-linux-amd64, main-windows-amd64.exe).
_PLATFORM_ARCH_BINARY_RE = re.compile(
    r"-(?:linux|darwin|windows|freebsd|openbsd|netbsd|aix)"
    r"-(?:amd64|arm64|386|i386|arm|armv7|riscv64|x86_64|aarch64|ppc64le|s390x)"
    r"(?:\.exe)?$"
)

# Some toolchains drop platform info into the *parent directory* rather
# than the filename, so the cross-compile regex above misses them.
# MATLAB's launcher ships at ``dist/bin/<platform>/run-matlab-command``
# where ``<platform>`` is MATLAB's own identifier (``glnxa64`` = Linux
# x86_64, ``maca64`` = macOS arm64, ``maci64`` = macOS x86_64).  The
# Windows sibling has a ``.exe`` and is already caught by extension.
_PLATFORM_DIR_NAMES = frozenset({
    "glnxa64",
    "maca64",
    "maci64",
})

# Filename patterns that LOOK binary but are conventional in JS/TS or other
# textual sources — don't false-positive these.
_IN_TREE_BINARY_EXEMPT_NAMES = {
    # Webpack's licenses txt that ships in dist/ for some actions.
    "licenses.txt",
}

# Repo-relative path suffixes for binaries that are build-time tooling of
# the *upstream* repo rather than action-runtime code, and are themselves
# independently verifiable — so flagging them as opaque runtime binaries
# is a false positive.  Matched by full canonical suffix (not bare name)
# so a same-named blob dropped elsewhere is still caught.
_IN_TREE_BINARY_EXEMPT_PATH_SUFFIXES = (
    # Gradle's build wrapper, committed to virtually every Gradle project.
    # It is invoked by ``./gradlew`` during the upstream repo's own build —
    # never executed on a consumer's runner when the action runs — and is
    # checksum-verifiable against Gradle's published list (cf.
    # gradle/wrapper-validation-action).  Seen on JetBrains/qodana-action,
    # a node24 action that never shells out to Gradle at runtime.
    "gradle/wrapper/gradle-wrapper.jar",
    # 7-Zip's standalone decoder, bundled inside the first-party
    # @actions/tool-cache npm package (it backs ``tc.extractZip`` on
    # Windows).  It is not the action's own code: any action that vendors
    # its node_modules ships it verbatim from the published tarball, and
    # the Vendored npm Registry Check verifies that package's bytes against
    # the lockfile integrity hash.  Seen on reactivecircus/android-emulator-
    # runner.  The general fix — crediting any binary under a node_modules
    # package the registry check already verified — needs the two checks
    # reordered, so this keeps the narrow, reviewable form used above.
    "node_modules/@actions/tool-cache/scripts/externals/7zdec.exe",
)

# Directory segments that mark a test tree, and the fixture / sample-data
# subtrees inside one.  A binary under BOTH (or under a ``testdata``
# segment, Go's convention for the same thing) is test *input*: the
# action's entrypoint never reaches it, so it never runs on a consumer's
# runner and is not a supply-chain vector.  Same reasoning already
# applied to only-in-rebuild output (cf. the #1123 precedent).
#
# Requiring both a test segment and a fixture segment keeps this narrow.
# A top-level ``fixtures/`` tree, or a genuine helper binary sitting at
# ``tests/bin/tool``, still gets flagged.
_TEST_DIR_SEGMENTS = frozenset({"test", "tests", "spec", "specs", "__tests__"})
_FIXTURE_DIR_SEGMENTS = frozenset({"fixture", "fixtures", "__fixtures__"})
_TESTDATA_DIR_SEGMENTS = frozenset({"testdata", "test-data"})


def _is_test_fixture_binary(path: str) -> bool:
    """Return True if ``path`` sits inside a test-fixture tree.

    Only the *directory* segments are considered, so a file merely named
    like a fixture does not qualify.
    """
    segments = set(path.lower().split("/")[:-1])
    if segments & _TESTDATA_DIR_SEGMENTS:
        return True
    return bool(segments & _TEST_DIR_SEGMENTS) and bool(
        segments & _FIXTURE_DIR_SEGMENTS
    )


def _looks_like_in_tree_binary(path: str) -> bool:
    """Return True if ``path`` (a repo-relative blob path) looks like a
    pre-compiled native binary by name alone.

    Cheap path-only heuristic — no fetch, no magic-byte sniff.  Known
    binary extensions, cross-compile platform/arch suffixes and
    platform-named parent directories all trigger; conventional text
    artifacts are exempted.
    """
    name = path.rsplit("/", 1)[-1]
    if name in _IN_TREE_BINARY_EXEMPT_NAMES:
        return False
    if path.lower().endswith(_IN_TREE_BINARY_EXEMPT_PATH_SUFFIXES):
        return False
    if _is_test_fixture_binary(path):
        return False
    lower = name.lower()
    if lower.endswith(_IN_TREE_BINARY_EXTENSIONS):
        return True
    if _PLATFORM_ARCH_BINARY_RE.search(lower):
        return True
    parts = path.split("/")
    if len(parts) >= 2 and parts[-2] in _PLATFORM_DIR_NAMES:
        return True
    return False


def _fetch_blob_bytes(org: str, repo: str, commit_hash: str, path: str) -> bytes | None:
    """Fetch a file's *raw bytes* from GitHub at ``commit_hash``.

    Uses raw.githubusercontent.com which serves any file size (the
    Contents API caps at 1 MB and the in-tree binaries we want to verify
    are several MB).  Returns ``None`` on any failure.
    """
    url = f"https://raw.githubusercontent.com/{org}/{repo}/{commit_hash}/{path}"
    try:
        resp = requests.get(url, timeout=30)
        if resp.ok:
            return resp.content
    except requests.RequestException:
        pass
    return None


def _fetch_release_asset_text(
    org: str, repo: str, tag: str, asset_name: str,
) -> str | None:
    """Fetch a named release asset's text content from a tag.

    Two-hop: first the release lookup gives us the asset's API id; then
    we GET the asset URL with ``Accept: application/octet-stream`` to
    follow the binary redirect.  Used to fetch the small text-format
    ``SHA256SUMS`` artifact, not the binaries themselves.
    """
    url = f"https://api.github.com/repos/{org}/{repo}/releases/tags/{tag}"
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if not resp.ok:
            return None
        for asset in resp.json().get("assets", []):
            if asset.get("name") != asset_name:
                continue
            asset_url = asset.get("url")
            if not asset_url:
                return None
            asset_headers = {**headers, "Accept": "application/octet-stream"}
            resp2 = requests.get(asset_url, headers=asset_headers, timeout=30)
            if resp2.ok:
                return resp2.text
            return None
    except requests.RequestException:
        pass
    return None


def _parse_sha256sums(content: str) -> dict[str, str]:
    """Parse standard ``SHA256SUMS`` format (``<sha>  <filename>``) into
    ``{filename: sha256_hex_lowercase}``.

    Tolerant of:
      * ``<sha> *<filename>`` (binary-mode marker prefix on the name).
      * Comments (``#`` at line start) and blank lines.
      * Trailing whitespace.

    Lines that don't parse cleanly (wrong length, non-hex digest) are
    silently skipped — the caller treats "unknown filename" as a fail
    further down.
    """
    result: dict[str, str] = {}
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(maxsplit=1)
        if len(parts) != 2:
            continue
        digest = parts[0].lower()
        name = parts[1].lstrip("*").strip()
        if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
            result[name] = digest
    return result


def _resolve_tag_for_commit(
    org: str, repo: str, commit_hash: str,
) -> str | None:
    """Most-specific tag pointing at ``commit_hash``, or None.

    Wraps the existing ``release_lookup._find_tags_for_commit`` so the
    binary-verification path doesn't have to reach into that module's
    private API directly.  Local import avoids a top-level cycle.
    """
    from .release_lookup import _find_tags_for_commit
    tags = _find_tags_for_commit(org, repo, commit_hash)
    return tags[0] if tags else None


def _verify_via_gh_attestation(
    org: str, content: bytes,
) -> bool:
    """Verify a binary's content has a SLSA attestation on GitHub.

    Saves the bytes to a temp file, calls ``gh attestation verify <path>
    --owner <org>`` and returns whether the gh CLI succeeded.  Returns
    False on any failure, including ``gh`` not installed or the
    attestations API returning no match for the artifact's digest.
    """
    if not shutil.which("gh"):
        return False
    fd, tmp_path = tempfile.mkstemp(prefix="verify-action-bin-", suffix=".bin")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        result = subprocess.run(
            ["gh", "attestation", "verify", tmp_path, "--owner", org],
            capture_output=True, text=True, timeout=60,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError):
        return False
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


# Per-action declarative trust for runtime binary downloads that the action
# does NOT verify with an in-source checksum but which we accept on the basis
# of GitHub-level release provenance (release marked ``immutable`` on GitHub
# + Sigstore attestation published by ``actions/attest-build-provenance``).
#
# Adding an entry here is a security review decision: it asserts that the
# trust anchor for binaries this action downloads at runtime lives at the
# GitHub / Sigstore layer rather than in the action's own source.  At scan
# time the verify pipeline confirms both halves of that assertion before
# downgrading any unverified-download finding for the action.
#
# Schema:
#   "<org>/<repo>": {
#       "release_repo": "<org>/<repo>",   # repo whose releases publish the binaries
#       "rationale":    "<why we accept this — link the upstream confirmation>",
#   }
TRUSTED_DOWNLOAD_PROVENANCE: dict[str, dict[str, str]] = {
    "golangci/golangci-lint-action": {
        "release_repo": "golangci/golangci-lint",
        "rationale": (
            "Maintainer @ldez confirmed in "
            "https://github.com/golangci/golangci-lint-action/issues/1396 "
            "that golangci-lint releases since v2.12.2 are immutable on "
            "GitHub and publish SLSA attestations via actions/attest, and "
            "that the action itself is immutable since v9.2.1. Trust anchor "
            "is GitHub release immutability + Sigstore attestation rather "
            "than an in-source checksum check."
        ),
    },
}


# Asset-name preferences for the attestation spot-check. ``gh attestation
# verify`` filters by the SLSA-provenance predicate type by default, so the
# spot-check asset must have a SLSA attestation attached — not every release
# asset does. SBOM JSON files published by ``actions/attest-build-provenance``
# carry a SLSA attestation and are typically a few hundred KB (vs tens of
# MB for the per-platform binary tarballs), so they make the cheapest valid
# probe; binary tarballs are the durable fallback when no SBOM is present.
# A combined ``checksums.txt`` / ``SHA256SUMS`` file is intentionally NOT
# preferred — those usually carry only an in-toto release attestation, not
# SLSA provenance, and would cause ``gh attestation verify`` to 404.
_PROVENANCE_ASSET_PREFERENCES = (
    ".sbom.json",
    ".intoto.jsonl",
    ".tar.gz",
    ".zip",
)


def _fetch_release_metadata(
    org: str, repo: str, tag_or_latest: str = "latest",
) -> dict | None:
    """Fetch the GitHub release metadata for ``tag_or_latest``.

    ``tag_or_latest="latest"`` resolves to the ``releases/latest`` endpoint;
    any other value is treated as a tag name and resolved via
    ``releases/tags/<tag>``.  Returns the parsed JSON dict on success or
    None on any error (network, 404, JSON parse failure).
    """
    if tag_or_latest == "latest":
        url = f"https://api.github.com/repos/{org}/{repo}/releases/latest"
    else:
        url = f"https://api.github.com/repos/{org}/{repo}/releases/tags/{tag_or_latest}"
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if not resp.ok:
            return None
        return resp.json()
    except requests.RequestException:
        return None


def _fetch_release_asset_bytes(
    org: str, repo: str, release: dict, name_preferences: tuple[str, ...] = (),
) -> tuple[str | None, bytes | None]:
    """Fetch the raw bytes of one asset from a fetched release dict.

    Strategy:
      * Prefer the first asset whose name contains any of
        ``name_preferences`` substrings (case-insensitive), in order.
      * Fall back to the smallest available asset by reported size.
      * Download via the API id with ``Accept: application/octet-stream``
        so GitHub redirects to the binary content.

    Returns ``(asset_name, bytes)`` on success, ``(None, None)`` on any
    failure.  Bounded by a 60s timeout to keep CI predictable.
    """
    assets = release.get("assets") or []
    if not assets:
        return None, None

    chosen = None
    for substr in name_preferences:
        substr_lower = substr.lower()
        for asset in assets:
            if substr_lower in (asset.get("name") or "").lower():
                chosen = asset
                break
        if chosen:
            break
    if chosen is None:
        chosen = min(assets, key=lambda a: a.get("size") or (1 << 30))

    asset_url = chosen.get("url")
    if not asset_url:
        return None, None

    headers = {
        "Accept": "application/octet-stream",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = requests.get(asset_url, headers=headers, timeout=60)
        if resp.ok:
            return chosen.get("name"), resp.content
        return None, None
    except requests.RequestException:
        return None, None


def verify_trusted_download_provenance(
    action_org: str, action_repo: str,
) -> tuple[bool, str]:
    """Verify GitHub release provenance for an action's runtime downloads.

    For actions listed in :data:`TRUSTED_DOWNLOAD_PROVENANCE`, the trust
    anchor for binaries the action downloads at runtime is the GitHub /
    Sigstore layer rather than an in-source checksum.  This function
    confirms both halves of that anchor at scan time:

      1. The configured release repo's ``releases/latest`` is marked
         ``immutable`` on GitHub — i.e. the release metadata and assets
         cannot be silently modified after publication.
      2. At least one asset of that release has a valid GitHub-attested
         Sigstore bundle retrievable via ``gh attestation verify``.

    Returns ``(passed, reason)``.  ``passed`` is False (with an empty
    reason) when the action has no entry in
    :data:`TRUSTED_DOWNLOAD_PROVENANCE` — the caller should treat that as
    "no opinion" and keep the existing failure.  When an entry exists,
    ``passed`` reflects whether both checks succeeded and ``reason`` is a
    one-line summary suitable for the check-result display.

    The asset attestation spot-check downloads exactly one small asset
    (SBOM / in-toto / archive by preference — see
    :data:`_PROVENANCE_ASSET_PREFERENCES`; a combined ``checksums.txt`` /
    ``SHA256SUMS`` is intentionally *not* preferred, as it usually carries
    only an in-toto release attestation rather than SLSA provenance and
    would 404 under ``gh attestation verify``).  Downloading the smallest
    available asset otherwise is enough to confirm the release's
    publishing process emits attestations without paying the cost of
    every per-platform binary.

    Scope caveat: this proves the *release repo's publishing pipeline*
    emits attestations and that its latest release is immutable.  It does
    **not** machine-verify the binding asserted in
    :data:`TRUSTED_DOWNLOAD_PROVENANCE` — that the action actually
    downloads from ``release_repo``, nor that the *specific version* it
    fetches is itself immutable (only ``releases/latest`` is checked).
    Those remain review-time assertions backed by the entry's
    ``rationale``.
    """
    config = TRUSTED_DOWNLOAD_PROVENANCE.get(f"{action_org}/{action_repo}")
    if not config:
        return False, ""

    release_repo = config["release_repo"]
    release_org, release_name = release_repo.split("/", 1)

    release = _fetch_release_metadata(release_org, release_name, "latest")
    if release is None:
        return False, (
            f"could not fetch latest release of {release_repo} "
            f"(network failure or repo unavailable)"
        )
    tag = release.get("tag_name") or "unknown"
    if not release.get("immutable"):
        return False, (
            f"latest release {release_repo}@{tag} is NOT marked immutable "
            f"on GitHub (release.immutable=false)"
        )

    asset_name, asset_bytes = _fetch_release_asset_bytes(
        release_org, release_name, release, _PROVENANCE_ASSET_PREFERENCES,
    )
    if not asset_bytes:
        return False, (
            f"{release_repo}@{tag} is immutable but no asset could be "
            f"downloaded for the attestation spot-check"
        )

    if not _verify_via_gh_attestation(release_org, asset_bytes):
        return False, (
            f"{release_repo}@{tag} is immutable but `gh attestation verify` "
            f"failed for asset {asset_name} — no Sigstore bundle found or "
            f"signature did not verify"
        )

    return True, (
        f"{release_repo}@{tag} is GitHub-immutable and asset {asset_name} "
        f"has GitHub-attested Sigstore provenance"
    )


def find_rebuild_reproduced_binaries(
    original_dir: Path, rebuilt_dir: Path, out_dir_name: str,
) -> set[str]:
    """Repo-relative paths of output-dir binaries the rebuild reproduced.

    The rebuild deletes bundler-copied binaries (``*.wasm``, ``*.node``,
    native libraries) from the output directory before building, exactly as
    it deletes minified JS.  A file that comes back byte-identical was
    therefore regenerated from the lockfile-pinned dependency tree rather
    than read back off the committed tree — the same guarantee the JS
    rebuild check provides, so the in-tree binary check can credit it.

    Returns paths prefixed with *out_dir_name* (e.g. ``dist/core_bg.wasm``)
    so they line up with the repo-relative paths the in-tree check uses.
    """
    reproduced: set[str] = set()
    if not original_dir.is_dir() or not rebuilt_dir.is_dir():
        return reproduced

    for original in original_dir.rglob("*"):
        if not original.is_file():
            continue
        rel = original.relative_to(original_dir)
        if not rel.name.lower().endswith(_REBUILDABLE_BINARY_EXTENSIONS):
            continue
        rebuilt = rebuilt_dir / rel
        if not rebuilt.is_file():
            continue
        if original.read_bytes() == rebuilt.read_bytes():
            reproduced.add(f"{out_dir_name}/{rel.as_posix()}")
    return reproduced


def analyze_in_tree_binaries(
    org: str, repo: str, commit_hash: str, sub_path: str = "",
    reproduced_by_rebuild: set[str] | None = None,
) -> list[str]:
    """Flag pre-compiled native binaries shipped in the action's tree
    that lack verifiable upstream provenance.

    An action that commits a Go/Rust/C binary alongside ``action.yml``
    and exec's it from a small launcher is running opaque executable
    code on the runner that no rebuild check can reconcile with source.
    Verifiable provenance closes that gap; without it, the binary is
    untrustworthy.

    Each detected binary is verified through this cascade (first hit
    wins):

      1. ``gh attestation verify`` — bytes saved to a temp file and
         checked against the GitHub attestation transparency log,
         scoped to ``--owner <org>``.  Strongest signal: ties the
         artifact's SHA256 digest to the workflow run that produced it.
      2. ``SHA256SUMS`` release asset — tag's release asset is fetched
         and parsed, and each binary's filename is matched + its
         SHA256 hash compared.  Slightly weaker (no signature on the
         checksum file itself; that's a future enhancement).

    Binaries that pass either step are reported as ✓.  Binaries that
    pass neither become hard errors.  An action that ships in-tree
    binaries with no verification chain at all returns one error per
    unverified binary; reviewers should treat that as "reject unless
    upstream adds provenance".

    Returns a list of error strings (empty = pass).
    """
    errors: list[str] = []

    paths = _list_repo_files(org, repo, commit_hash)
    if not paths:
        return errors

    prefix = f"{sub_path.rstrip('/')}/" if sub_path else ""
    binaries: list[str] = []
    for path in paths:
        if prefix and not path.startswith(prefix):
            continue
        rel = path[len(prefix):] if prefix else path
        if _looks_like_in_tree_binary(rel):
            binaries.append(rel)

    if not binaries:
        return errors

    console.print()
    console.rule("[bold]In-tree Binary Check[/bold]")

    # Binaries the clean rebuild regenerated byte-for-byte are build output
    # from the lockfile-pinned dependency tree, not opaque code the action
    # committed — upstream release provenance is the wrong thing to ask of
    # them.  Settle these first so a fully-reproduced action skips the
    # release lookups entirely.
    reproduced = reproduced_by_rebuild or set()
    verified_rebuild = [b for b in binaries if b in reproduced]
    pending = [b for b in binaries if b not in reproduced]

    tag_name: str | None = None
    sha256sums: dict[str, str] | None = None
    if pending:
        # Look up the tag once — both remaining verification paths key off
        # the release for this commit.
        tag_name = _resolve_tag_for_commit(org, repo, commit_hash)
        if tag_name:
            text = _fetch_release_asset_text(org, repo, tag_name, "SHA256SUMS")
            if text:
                sha256sums = _parse_sha256sums(text)

    verified_attestation: list[str] = []
    verified_sha256sums: list[str] = []
    unverified: list[tuple[str, str]] = []  # (path, reason)

    for binary in pending:
        full_path = f"{prefix}{binary}"
        content = _fetch_blob_bytes(org, repo, commit_hash, full_path)
        if content is None:
            unverified.append((binary, "could not fetch from repo"))
            continue

        # 1. Attestation (preferred).
        if _verify_via_gh_attestation(org, content):
            verified_attestation.append(binary)
            continue

        # 2. SHA256SUMS fallback.
        if sha256sums is not None:
            name = binary.rsplit("/", 1)[-1]
            expected = sha256sums.get(name)
            if expected is None:
                unverified.append((
                    binary,
                    f"not listed in SHA256SUMS at release {tag_name}",
                ))
                continue
            actual = hashlib.sha256(content).hexdigest()
            if actual != expected:
                unverified.append((
                    binary,
                    f"SHA256 mismatch (expected {expected[:12]}…, got {actual[:12]}…)",
                ))
                continue
            verified_sha256sums.append(binary)
            continue

        # Neither mechanism available.
        if tag_name:
            reason = (
                f"no SLSA attestation and release {tag_name} has no SHA256SUMS"
            )
        else:
            reason = (
                "no tag found for this commit; cannot fetch release SHA256SUMS"
            )
        unverified.append((binary, reason))

    # Summary block.
    if verified_rebuild:
        console.print(
            f"  [green]✓[/green] {len(verified_rebuild)} binary(ies) "
            f"reproduced byte-for-byte by the clean rebuild (bundler-copied "
            f"dependency assets):"
        )
        for path in verified_rebuild:
            console.print(f"    [green]✓[/green] {path}")
    if verified_attestation:
        console.print(
            f"  [green]✓[/green] {len(verified_attestation)} binary(ies) "
            f"verified via gh attestation (SLSA provenance):"
        )
        for path in verified_attestation:
            console.print(f"    [green]✓[/green] {path}")
    if verified_sha256sums:
        console.print(
            f"  [green]✓[/green] {len(verified_sha256sums)} binary(ies) "
            f"verified against [bold]{tag_name}[/bold] release SHA256SUMS:"
        )
        for path in verified_sha256sums:
            console.print(f"    [green]✓[/green] {path}")
    if unverified:
        console.print(
            f"  [red]✗[/red] {len(unverified)} pre-compiled binary file(s) "
            f"could not be verified:"
        )
        for path, reason in unverified[:10]:
            console.print(f"    [red]{path}[/red]: [dim]{reason}[/dim]")
        if len(unverified) > 10:
            console.print(f"    [dim]    ... and {len(unverified) - 10} more[/dim]")

    if not unverified:
        return errors

    console.print(
        "  [dim]Action ships opaque executable code without verifiable "
        "provenance for[/dim]"
    )
    console.print(
        "  [dim]the listed binaries.  Reject unless upstream adds SLSA "
        "attestations[/dim]"
    )
    console.print(
        "  [dim](actions/attest-build-provenance) or a SHA256SUMS file at "
        "the release.[/dim]"
    )

    sample = ", ".join(p for p, _ in unverified[:3])
    if len(unverified) > 3:
        sample += f", ... ({len(unverified) - 3} more)"
    errors.append(
        f"action ships {len(unverified)} unverified pre-compiled binary "
        f"file(s) in-tree ({sample}) — no SLSA attestation and no "
        f"matching SHA256SUMS at the release"
    )
    return errors
