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
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "ruyaml",
# ]
# ///

import os
import re
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from typing import Dict, NotRequired, TypedDict

import ruyaml

class RefDetails(TypedDict):
    """
    Type definition for reference details of GitHub Actions for actions.yml

    Attributes:
        expires_at: After this date the reference will be removed
        keep: Optional flag to retain the reference, regardless of expiry, and not start the clock on expiry when new tags appear
        no_extend: Optional flag to let the reference expire even if another listed action uses it, see nested_expiry.py
    """

    expires_at: date
    keep: NotRequired[bool]
    no_extend: NotRequired[bool]
    tag: NotRequired[str]
    # Action tags check: Ignore invalid Git SHA and GitHub API errors.
    # Some actions are allowed to use branches.
    # This should really be used in only very exceptional cases
    # and MUST NEVER be used for new actions.
    ignore_invalid_git_sha: NotRequired[bool]
    # Action tags check: Ignore GitHub API errors in special situations,
    # when for example the repository has an IP allow list enabled preventing checks using the GH API
    # against such repositories. Sample error message in such cases:
    # 'Although you appear to have the correct authorization credentials, the `ScaCap` organization has an IP allow list enabled, and your IP address is not permitted to access this resource.'
    ignore_gh_api_errors: NotRequired[bool]


ActionRefs = Dict[str, RefDetails]
"""Dictionary mapping action references to their details"""

ActionsYAML = Dict[str, ActionRefs]
"""Dictionary mapping action names to their reference details"""

ZIZMOR_UNPINNED_TOOLS_IGNORE = "zizmor: ignore[unpinned-tools] generated sentinel step is never executed"
ZIZMOR_UNPINNED_TOOLS_ACTIONS = {
    "1Password/load-secrets-action",
}


def calculate_expiry(weeks=4):
    """
    Calculate an expiration date from today.

    Args:
        weeks: Number of weeks from today (default: 4)

    Returns:
        date: The calculated expiry date
    """
    return date.today() + timedelta(weeks=weeks)


def load_yaml(path: Path) -> dict:
    """
    Load and parse a YAML file.

    Args:
        path: Path to the YAML file

    Returns:
        dict: Parsed YAML content
    """
    with open(path, "r") as file:
        yaml = ruyaml.YAML()
        actions = yaml.load(file)
    return actions


def write_yaml(path: Path, yaml_dict: dict | list):
    """
    Write data as YAML to a file using custom indentation.

    Args:
        path: Path to write the YAML file
        yaml_dict: Data to write as YAML
    """
    with open(path, "w") as file:
        yaml = ruyaml.YAML()
        yaml.dump(yaml_dict, file)

def to_yaml_string(yaml_dict: dict | list):
    yaml = ruyaml.YAML()
    stream = StringIO()
    yaml.dump(yaml_dict, stream)
    return stream.getvalue()

def write_str(path: Path, content: str):
    with open(path, "w") as file:
        file.write(content)


def on_gha():
    """
    Check if the code is running in a GitHub Actions environment.

    Returns:
        bool: True if running in GitHub Actions, False otherwise
    """
    return os.environ.get("GITHUB_ACTION") is not None


def gha_print(content: str, title: str = ""):
    """
    Print content in GitHub Actions with group formatting.
    Does nothing if not running in GitHub Actions.

    Args:
        content: The content to print
        title: Optional title for the group (default: empty string)
    """
    if not on_gha():
        return

    print(f"::group::{title}")
    print(content)
    print("::endgroup::")


def generate_composite_action(actions: ActionsYAML) -> str:
    """
    Generate a composite GitHub action file as a string from the actions.yml dictionary.

    Args:
        actions: Dictionary of actions and their references

    Returns:
        str: Generated action file content
    """
    # Github Workflow 'yaml' has slight deviations from the yaml spec. (e.g. keys with no values)
    # Because of that it's much easier to generate this as a string rather
    # then use pyyaml to dump this from a dict.
    header = """#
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

# This file was generated from /actions.yml by gateway/gateway.py.
# It will be regenerated and committed as part of various workflows.
# DO NOT UPDATE MANUALLY. Update /actions.yml instead.

# This action has two purposes:
# - dependabot will propose updates to this file, which after
# review will automatically flow into /actions.yml through a
# workflow
# - GHA will periodically 'run' this action (skipping every
# step), which will fail when any of the listed actions have
# a transitive action dependency that is not allowlisted
# (or is not anymore).
# Sadly the error message does not tell you *which* action
# has a missing transitive dependency, see
# https://github.com/apache/infrastructure-actions/issues/606
name: Gateway Action

runs:
  using: "composite"
  steps:
"""
    steps = []
    for name, refs in actions.items():
        def is_updatable(ref):
            details = refs[ref]
            return len(ref) >= 40 and (
                    not details or (
                        not "keep" in details and
                        not "expires_at" in details))

        ref_to_update = list(filter(is_updatable, refs))

        if len(ref_to_update) > 1:
            raise ValueError(f"multiple candidates for auto-updates for {name}")
        elif len(ref_to_update) == 1:
            ref = ref_to_update[0]
            details = refs[ref]
            tag_comment = f"  # {details['tag']}" if details and 'tag' in details else ''
            steps.append(f"    - uses: {name}@{ref}{tag_comment}")
            # The zizmor `unpinned-tools` ignore is emitted on the `if: false`
            # line -- within the sentinel step's finding span, per
            # https://docs.zizmor.sh/usage/#ignoring-results -- rather than on
            # the `uses:` line. That keeps the version tag as the trailing token
            # of the `uses:` comment, so Dependabot's comment-updater keeps
            # `# <tag>` in sync when it bumps the hash (it skips comments with
            # text after the version). See #952.
            if_comment = (
                f"  # {ZIZMOR_UNPINNED_TOOLS_IGNORE}"
                if name in ZIZMOR_UNPINNED_TOOLS_ACTIONS
                else ''
            )
            steps.append(f"      if: false{if_comment}")
            # zizmor's `unpinned-tools` audit flags certain actions whose
            # default behavior is to install the "latest" version of an
            # external tool. The remediation is to set `with.version` to
            # a specific value. These steps never execute (`if: false`);
            # the value is cosmetic, only here so the static analyser is
            # satisfied. See https://docs.zizmor.sh/audits/#unpinned-tools
            pin = _unpinned_tool_version_pin(name)
            if pin is not None:
                steps.append("      with:")
                steps.append(f'        version: "{pin}"')

    return header + "\n".join(steps) + "\n" + "    - run: echo Success!\n" + "      shell: bash\n"


# zizmor's `unpinned-tools` audit (zizmor source:
# crates/zizmor/src/audit/unpinned_tools.rs) reports a Medium finding when one
# of these actions is used without a static `with.version`. Keys are matched
# case-insensitively against the bare repo name and any subpath under it.
_UNPINNED_TOOLS_VERSION_PINS = {
    "1password/load-secrets-action": "2.30.0",
    "aquasecurity/setup-trivy": "v0.55.0",
}


def _unpinned_tool_version_pin(name: str) -> str | None:
    name_l = name.lower()
    for prefix, version in _UNPINNED_TOOLS_VERSION_PINS.items():
        if name_l == prefix or name_l.startswith(prefix + "/"):
            return version
    return None


def update_refs(
    composite_steps: list[dict[str, str]], action_refs: ActionsYAML
) -> ActionsYAML:
    """
    Update action references based on steps from the composite action.

    Args:
        composite_steps: List of steps from the composite action
        action_refs: Current action references

    Returns:
        ActionsYAML: Updated action references
    """
    for step in composite_steps:
        uses = step.get("uses", None)
        if uses is None:
            # The last step is - run:
            continue

        name, new_ref = uses.split("@")
        new_tag = None
        if hasattr(step, 'ca') and 'uses' in step.ca.items:
            uses_comment = step.ca.items['uses'][2].value[1:].strip()
            if (
                not uses_comment.startswith("zizmor:")
                and (match := re.match(r"(?P<tag>\S+)(?:\s+#?\s*zizmor:.*)?$", uses_comment))
            ):
                new_tag = match.group("tag")

        if name not in action_refs:
            action_refs[name] = {}

        refs = action_refs[name]
        if new_ref not in refs:
            for ref_key, details in list(refs.items()):
                if details is None:
                    refs[ref_key] = details = {}
                if not details.get("keep"):
                    new_expiry = calculate_expiry(12)
                    if "expires_at" not in details or details["expires_at"] > new_expiry:
                        details["expires_at"] = new_expiry

            refs[new_ref] = {}
            if new_tag:
                refs[new_ref]['tag'] = new_tag

    return action_refs


def update_actions(composite_action_path: Path, actions_path: Path):
    """
    Update actions file based on the composite actions.

    Args:
        composite_action_path: Path to the composite action file
        actions_path: Path to the actions list file
    """
    composite_action = load_yaml(composite_action_path)
    steps: list[dict[str, str]] = composite_action["runs"]["steps"]

    actions: ActionsYAML = load_yaml(actions_path)

    update_refs(steps, actions)
    gha_print(to_yaml_string(actions), "Generated List")
    write_yaml(actions_path, actions)

def create_pattern(actions: ActionsYAML) -> list[str]:
    """
    Create a pattern list of valid action references.

    Args:
        actions: Dictionary of actions and their references

    Returns:
        list[str]: List of action patterns (name@ref)
    """
    pattern: list[str] = []

    pattern.extend(
        f"{name}@{ref}"
        for name, refs in actions.items()
        for ref, details in refs.items()
        if (not details or "expires_at" not in details or date.today() < details["expires_at"]) or details.get("keep")
    )
    return pattern


def update_patterns(pattern_path: Path, list_path: Path):
    """
    Update the patterns file based on the actions list.
    This will overwrite the existing file, so any manual changes will be lost!

    Args:
        pattern_path: Path to write the patterns file
        list_path: Path to the actions list file
    """
    actions: ActionsYAML = load_yaml(list_path)
    patterns = create_pattern(actions)
    license_header = """#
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
"""
    comment = f"""# This file was generated from {list_path} by gateway/gateway.py.
# It will be regenerated and committed as part of various workflows.
# DO NOT UPDATE MANUALLY. Update /actions.yml instead.\n"""
    patterns_str = license_header + comment + to_yaml_string(patterns)
    gha_print(patterns_str, "Generated Patterns")
    write_str(pattern_path, patterns_str)


def update_workflow(composite_action_path: Path, list_path: Path):
    """
    Update the composite action file based on the actions list.
    This will overwrite the existing file, so any manual changes will be lost!

    Args:
        composite_action_path: Path to write the composite action file
        list_path: Path to the actions list file
    """
    actions: ActionsYAML = load_yaml(list_path)
    workflow = generate_composite_action(actions)
    gha_print(workflow, "Generated Workflow")
    write_str(composite_action_path, workflow)


def remove_expired_refs(actions: ActionsYAML):
    """
    Remove expired references from the actions dictionary.

    Args:
        actions: Dictionary of actions and their references
    """
    refs_to_remove: list[tuple[str, str]] = []

    for name, action in actions.items():
        refs_to_remove.extend(
            (name, ref)
            for ref, details in action.items()
            if details and "expires_at" in details and details["expires_at"] <= date.today() and not details.get("keep")
        )

    # Changing the iterable during iteration raises a RuntimeError
    for name, ref in refs_to_remove:
        del actions[name][ref]

        # remove Actions without refs
        if not actions[name]:
            del actions[name]


def clean_actions(actions_path: Path):
    """
    Clean up expired actions from the actions file.

    Args:
        actions_path: Path to the actions list file
    """
    actions: ActionsYAML = load_yaml(actions_path)
    remove_expired_refs(actions)
    gha_print(to_yaml_string(actions), "Cleaned Actions")
    write_yaml(actions_path, actions)
