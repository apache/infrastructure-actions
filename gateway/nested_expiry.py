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
"""Extend the expiry of allow-listed actions that other allow-listed actions use internally.

See designs/extend-nested-expiry.md. Downloaded files are only parsed. They select which
existing entries to extend and never supply a value written to actions.yml.
"""

import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Callable

import requests
import ruyaml

from gateway import ActionsYAML, RefDetails, load_yaml, write_yaml

EXTEND_WITHIN = timedelta(weeks=4)
EXTEND_BY = timedelta(weeks=12)

# Owners the organisation allows without an entry in actions.yml.
# Keep in sync with TRUSTED_OWNERS in allowlist-check/check_asf_allowlist.py.
TRUSTED_OWNERS = {"actions", "github", "apache"}

FULL_SHA = re.compile(r"[0-9a-f]{40}")
USES = re.compile(r"(?P<name>[\w.-]+/[\w.-]+(?:/[\w./-]+)?)@(?P<ref>[\w./+-]+)")
OWN_PATH = re.compile(r"\$/[\w./-]*")

FETCH_ATTEMPTS = 4
FETCH_WORKERS = 8


class ReadError(Exception):
    """The definition of an action could not be read."""


@dataclass
class Result:
    extended: list[str] = field(default_factory=list)
    opted_out: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _quote(text: str) -> str:
    """Make downloaded text safe to log: no line breaks and no `##[command]` markers."""
    return repr(text).replace("##[", "# #[")


def _get(url: str) -> str | None:
    """Return the body, None if the file does not exist, or raise ReadError."""
    error = ""
    for attempt in range(FETCH_ATTEMPTS):
        if attempt:
            time.sleep(2**attempt)
        try:
            response = requests.get(url, timeout=20)
        except requests.RequestException as e:
            error = type(e).__name__
            continue
        if response.ok:
            return response.text
        if response.status_code == 404:
            return None
        error = f"HTTP {response.status_code}"
    raise ReadError(f"{error} after {FETCH_ATTEMPTS} attempts")


def fetch_definition(name: str, ref: str) -> str:
    """Download the file that defines an action (or reusable workflow) at a commit."""
    owner, repo, *rest = name.split("/")
    path = "/".join(rest)
    base = f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}"
    if path.endswith((".yml", ".yaml")):
        content = _get(f"{base}/{path}")
        if content is None:
            raise ReadError("no such file at this commit")
        return content

    prefix = f"{path}/" if path else ""
    candidates = [f"{prefix}action.yml", f"{prefix}action.yaml"]
    for candidate in candidates:
        content = _get(f"{base}/{candidate}")
        if content is not None:
            return content
    # Without a definition file, the runner builds the Dockerfile. That uses no other action.
    for dockerfile in ("Dockerfile", "dockerfile"):
        if _get(f"{base}/{prefix}{dockerfile}") is not None:
            return "runs: {using: docker}"
    raise ReadError(f"no {' or '.join(candidates)} at this commit")


def nested_uses(content: str) -> list[str]:
    """List the actions used by an action definition or a reusable workflow.

    Local (`./`) and `docker://` references are left out: the allow list does not cover them.
    """
    try:
        definition = ruyaml.YAML(typ="safe", pure=True).load(content)
    except (ruyaml.error.YAMLError, ValueError) as e:
        raise ReadError(f"invalid YAML ({type(e).__name__})") from e
    if not isinstance(definition, dict):
        raise ReadError("not a YAML mapping")

    runs = definition.get("runs")
    jobs = definition.get("jobs")
    users = [runs] if isinstance(runs, dict) else []
    if isinstance(jobs, dict):
        users.extend(job for job in jobs.values() if isinstance(job, dict))

    found = []
    for user in users:
        steps = user.get("steps")
        for item in [user, *(steps if isinstance(steps, list) else [])]:
            uses = item.get("uses") if isinstance(item, dict) else None
            if isinstance(uses, str) and not uses.startswith(("./", "docker://")):
                found.append(uses)
    return list(dict.fromkeys(found))


def external_uses(name: str, ref: str, fetch: Callable[[str, str], str]) -> list[str]:
    """List the actions from other places that an action uses.

    `$/path` means the same repository at the same commit. The allow list does not cover such a
    reference, but it does cover what the action behind it uses, so those are followed.
    """
    repository = "/".join(name.split("/")[:2])
    found: list[str] = []
    seen = {name}
    pending = [name]
    while pending:
        for uses in nested_uses(fetch(pending.pop(), ref)):
            if not uses.startswith("$/"):
                found.append(uses)
                continue
            if not OWN_PATH.fullmatch(uses) or ".." in uses.split("/"):
                raise ReadError(f"can't parse {_quote(uses)}")
            own = f"{repository}/{uses[2:]}".rstrip("/")
            if own not in seen:
                seen.add(own)
                pending.append(own)
    return list(dict.fromkeys(found))


def _expiry(details: RefDetails | None) -> date | None:
    """Return when an entry leaves the list, or None if it has no end date."""
    if not details or details.get("keep"):
        return None
    return details.get("expires_at")


def _read_all(
    parents: list[tuple[str, str]], fetch: Callable[[str, str], str]
) -> tuple[dict[tuple[str, str], list[str]], list[str]]:
    def read(parent: tuple[str, str]) -> list[str] | ReadError:
        try:
            return external_uses(*parent, fetch)
        except ReadError as e:
            return e
        except Exception as e:
            # Malformed files make the YAML parser raise all sorts of errors. One bad file must
            # not stop the other entries from being extended.
            return ReadError(f"unexpected {type(e).__name__}")

    uses_by_parent = {}
    problems = []
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        for (name, ref), outcome in zip(parents, pool.map(read, parents)):
            if isinstance(outcome, ReadError):
                problems.append(f"{name}@{ref}: can't read what it uses: {outcome}")
            else:
                uses_by_parent[name, ref] = outcome
    return uses_by_parent, problems


def extend_nested_refs(
    actions: ActionsYAML, today: date, fetch: Callable[[str, str], str] = fetch_definition
) -> Result:
    """Move `expires_at` of nested actions later, in place, while a listed action needs them.

    Never adds an entry: a nested action that is missing or expired is reported as a problem.
    """

    def is_live(details: RefDetails | None) -> bool:
        expiry = _expiry(details)
        return expiry is None or expiry > today

    # GitHub treats owner and repository names as case-insensitive.
    live = {
        (name.lower(), ref): (name, ref)
        for name, refs in actions.items()
        for ref, details in refs.items()
        if is_live(details)
    }
    wildcards = {
        f"{key[0]}@{key[1]}": _expiry(actions[name][ref])
        for key, (name, ref) in live.items()
        if "*" in key[0] or "*" in key[1]
    }

    parents = [
        (name, ref)
        for name, ref in live.values()
        if FULL_SHA.fullmatch(ref) and not name.startswith("docker://")
    ]
    uses_by_parent, problems = _read_all(parents, fetch)
    result = Result(problems=problems)

    # (nested entry, entry that uses it)
    needs: list[tuple[tuple[str, str], tuple[str, str]]] = []
    for parent, all_uses in uses_by_parent.items():
        parent_label = "@".join(parent)
        for uses in all_uses:
            match = USES.fullmatch(uses)
            if not match:
                result.problems.append(f"{parent_label}: can't parse nested action {_quote(uses)}")
                continue
            name, ref = match["name"].lower(), match["ref"]
            if name.split("/")[0] in TRUSTED_OWNERS:
                continue
            covering = [end for pattern, end in wildcards.items() if fnmatchcase(f"{name}@{ref}", pattern)]
            if None in covering:
                continue
            nested = live.get((name, ref))
            if nested is not None:
                needs.append((nested, parent))
            elif not covering:
                result.problems.append(f"{parent_label}: needs {uses}, which is not on the list")

    # An extended action needs its own nested actions for longer, so repeat until stable. Dates
    # only move later and never past the limit, so this ends.
    limit = today + EXTEND_BY
    original: dict[tuple[str, str], date] = {}
    needed_by: dict[tuple[str, str], str] = {}
    opted_out: dict[tuple[str, str], str] = {}
    changed = True
    while changed:
        changed = False
        for nested, parent in needs:
            details = actions[nested[0]][nested[1]]
            expiry = _expiry(details)
            # Judge the window on the date before this run, so that every user of the entry counts.
            before = original.get(nested, expiry)
            if expiry is None or before > today + EXTEND_WITHIN:
                continue
            target = min(_expiry(actions[parent[0]][parent[1]]) or limit, limit)
            if target <= expiry:
                continue
            if details.get("no_extend"):
                opted_out[nested] = "@".join(parent)
                continue
            original.setdefault(nested, expiry)
            # A date object of its own: YAML writes a shared one as an anchor and aliases.
            details["expires_at"] = date.fromordinal(target.toordinal())
            needed_by[nested] = "@".join(parent)
            changed = True

    for nested, before in original.items():
        after = actions[nested[0]][nested[1]]["expires_at"]
        result.extended.append(f"{'@'.join(nested)}: {before} -> {after}, needed by {needed_by[nested]}")
    for nested, parent_label in opted_out.items():
        result.opted_out.append(f"{'@'.join(nested)}: no_extend is set, but {parent_label} needs it")
    return result


def extend_nested_actions(
    actions_path: Path,
    problems_path: Path | None = None,
    fetch: Callable[[str, str], str] = fetch_definition,
) -> Result:
    """Extend nested actions in actions.yml, and write any problems to a file, one per line."""
    actions: ActionsYAML = load_yaml(actions_path)
    result = extend_nested_refs(actions, date.today(), fetch)
    if result.extended:
        write_yaml(actions_path, actions)

    for title, lines in (
        ("Extended", result.extended),
        ("Opted out", result.opted_out),
        ("Problems", result.problems),
    ):
        print(f"{title}: {len(lines)}")
        for line in lines:
            print(f"  {line}")
    if problems_path is not None:
        Path(problems_path).write_text("".join(f"{line}\n" for line in result.problems))
    return result
