<!--
   Licensed to the Apache Software Foundation (ASF) under one
   or more contributor license agreements.  See the NOTICE file
   distributed with this work for additional information
   regarding copyright ownership.  The ASF licenses this file
   to you under the Apache License, Version 2.0 (the
   "License"); you may not use this file except in compliance
   with the License.  You may obtain a copy of the License at
  
     http://www.apache.org/licenses/LICENSE-2.0
  
   Unless required by applicable law or agreed to in writing,
   software distributed under the License is distributed on an
   "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
   KIND, either express or implied.  See the License for the
   specific language governing permissions and limitations
   under the License.
-->

# Keep nested actions on the allow list while they are needed

## Why

Some allowed actions use other actions internally. `gateway.py` sets and removes expiry dates
without knowing about that, so a nested version can leave the list while an allowed action still
needs it. Workflows using the outer action are then rejected. #1314, #1675 and #1712 each fixed
one case by hand.

## Goal

The daily `remove_expired` job extends such nested versions itself, before it removes anything.

Non-goals:

- Looking inside entries that allow any version (`*`): there is no fixed version to read.
- Changing how the hourly transitive check works. It stays as the test against GitHub itself.

Must never happen: automation adds a version to the list. It only moves the date of an entry that
is already there and has not expired.

## Approaches

1. **Extend in the daily job and commit to `main` (chosen by Jarek).** Nothing breaks if nobody is
   around. An old version can stay allowed longer without a new approval.
2. **Open a PR with the extension.** Each one is reviewed, but a late merge still breaks projects.

## Behaviour

For every entry pinned to a commit, read its `action.yml` at that commit and list the actions it
uses. Then, for each nested version on the list:

- Act only if it expires within 4 weeks and before the action that needs it.
- New date: the outer action's expiry, or 12 weeks from today, whichever is earlier. An outer
  action without an expiry counts as needed indefinitely, so its nested versions keep rolling.
- If several actions need it, the latest date wins.
- Repeat until nothing changes, so that deeper levels follow. Every listed nested action is an
  entry itself, so this covers all depths.
- Dates only move later. `keep: true` entries are left alone.
- `no_extend: true` on an entry opts it out, for a date shortened on purpose. The run logs it.

Followed: `$/path` references, which mean the same repository at the same commit. The allow list
does not cover them, but it does cover the actions they use in turn.

Skipped: local (`./`) and `docker://` references, owners that are always allowed, and nested
actions covered by a `*` entry.

## Problems that need a person

These fail the job, after its changes are committed. `notify-main-failures.yml` already posts
failed `main` runs to Slack and reminds daily.

- A nested version is not on the list. The message names it and the action that needs it.
- An `action.yml` can't be read, after retries. The 4-week margin means one bad day breaks nothing.

## Safety

The job holds the token that pushes to `main`. Downloaded files are only parsed as text, never run,
and never supply a value written to `actions.yml`: they only select which existing entry to extend.

## Implementation

Settled while building: the code is `gateway/nested_expiry.py`. It does not reuse
`utils/verify_action_build`, whose line-based parser also matches commented-out examples and whose
`fetch_action_yml` returns `None` for both "missing" and "network error".

## Done when

- Tests cover: the chart-testing-action case, two levels of nesting, several users of one version,
  an outer action that expires first, `keep`, `no_extend`, a missing version and a failed read.
- A dry run on the real `actions.yml` gives the expected changes.
- The README's expiry section describes the behaviour and `no_extend`.
