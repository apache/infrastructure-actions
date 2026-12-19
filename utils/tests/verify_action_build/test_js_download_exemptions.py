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
"""Content-pinned exemptions for reviewed unverified-JS-download findings.

google-github-actions/auth v3.1.0 (#1687): ``src/client/client.ts`` only
constructs an ``HttpClient`` for its subclasses.  Rather than narrowing the
download patterns by heuristic (which opens gaps an action author can aim
for), the reviewed file is pinned by its git blob SHA.
"""
from unittest import mock

from verify_action_build import security
from verify_action_build.security import (
    _git_blob_sha,
    _load_js_download_exemptions,
    analyze_binary_downloads,
)

# Byte-exact copy of src/client/client.ts at 9f734086 (v3.1.0), identical at
# 7c6bc770 (v3.0.0): git blob 64d58220bbc648cfccb5a4efce2675398d4d539d.
GOOGLE_AUTH_CLIENT_TS = (
    "// Copyright 2023 Google LLC\n"
    "//\n"
    '// Licensed under the Apache License, Version 2.0 (the "License");\n'
    "// you may not use this file except in compliance with the License.\n"
    "// You may obtain a copy of the License at\n"
    "//\n"
    "//     http://www.apache.org/licenses/LICENSE-2.0\n"
    "//\n"
    "// Unless required by applicable law or agreed to in writing, software\n"
    '// distributed under the License is distributed on an "AS IS" BASIS,\n'
    "// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.\n"
    "// See the License for the specific language governing permissions and\n"
    "// limitations under the License.\n"
    "\n"
    "import { HttpClient } from '@actions/http-client';\n"
    "\n"
    "import { expandUniverseEndpoints } from '@google-github-actions/actions-utils';\n"
    "\n"
    "import { Logger } from '../logger';\n"
    "import { userAgent } from '../utils';\n"
    "\n"
    "/**\n"
    " * AuthClient is the default HTTP client for interacting with the IAM credentials\n"
    " * API.\n"
    " */\n"
    "export interface AuthClient {\n"
    "  /**\n"
    "   * getToken() gets or generates the best token for the auth client.\n"
    "   */\n"
    "  getToken(): Promise<string>;\n"
    "\n"
    "  /**\n"
    "   * createCredentialsFile creates a credential file (for use with gcloud and\n"
    "   * other Google Cloud tools) that instructs the tool how to perform identity\n"
    "   * federation.\n"
    "   */\n"
    "  createCredentialsFile(outputPath: string): Promise<string>; // eslint-disable-line no-unused-vars\n"
    "\n"
    "  /**\n"
    "   * signJWT signs a JWT using the auth provider.\n"
    "   */\n"
    "  signJWT(claims: any): Promise<string>; // eslint-disable-line no-unused-vars\n"
    "}\n"
    "\n"
    "export interface ClientParameters {\n"
    "  logger: Logger;\n"
    "  universe: string;\n"
    "  requestReason?: string;\n"
    "}\n"
    "\n"
    "export abstract class Client {\n"
    "  protected readonly _logger: Logger;\n"
    "  protected readonly _httpClient: HttpClient;\n"
    "  private readonly _requestReason: string | undefined;\n"
    "\n"
    "  protected readonly _endpoints = {\n"
    "    iam: 'https://iam.{universe}/v1',\n"
    "    iamcredentials: 'https://iamcredentials.{universe}/v1',\n"
    "    oauth2: 'https://oauth2.{universe}',\n"
    "    sts: 'https://sts.{universe}/v1',\n"
    "    www: 'https://www.{universe}',\n"
    "  };\n"
    "\n"
    "  constructor(child: string, opts: ClientParameters) {\n"
    "    this._logger = opts.logger.withNamespace(child);\n"
    "\n"
    "    // Create the http client with our user agent.\n"
    "    this._httpClient = new HttpClient(userAgent, undefined, {\n"
    "      allowRedirects: true,\n"
    "      allowRetries: true,\n"
    "      keepAlive: true,\n"
    "      maxRedirects: 5,\n"
    "      maxRetries: 3,\n"
    "    });\n"
    "\n"
    "    this._endpoints = expandUniverseEndpoints(this._endpoints, opts.universe);\n"
    "    this._requestReason = opts.requestReason;\n"
    "  }\n"
    "\n"
    "  /**\n"
    "   * _headers returns any added headers to apply to HTTP API calls.\n"
    "   */\n"
    "  protected _headers(): Record<string, string> {\n"
    "    const headers: Record<string, string> = {};\n"
    "    if (this._requestReason) {\n"
    "      headers['X-Goog-Request-Reason'] = this._requestReason;\n"
    "    }\n"
    "    return headers;\n"
    "  }\n"
    "}\n"
    "export { IAMCredentialsClient, IAMCredentialsClientParameters } from './iamcredentials';\n"
    "\n"
    "export {\n"
    "  ServiceAccountKeyClient,\n"
    "  ServiceAccountKeyClientParameters,\n"
    "} from './service_account_key_json';\n"
    "\n"
    "export {\n"
    "  WorkloadIdentityFederationClient,\n"
    "  WorkloadIdentityFederationClientParameters,\n"
    "} from './workload_identity_federation';\n"
)
BLOB = "64d58220bbc648cfccb5a4efce2675398d4d539d"
PIN = f"google-github-actions/auth:\n  - src/client/client.ts@{BLOB}\n"


def _yml(tmp_path, body):
    yml = tmp_path / "js_download_exemptions.yml"
    yml.write_text(body)
    return yml


def _scan(js_files, yml, org="google-github-actions", repo="auth"):
    real_loader = _load_js_download_exemptions
    with mock.patch.object(security, "fetch_file_from_github", return_value=None), \
            mock.patch.object(security, "fetch_action_yml", return_value=None), \
            mock.patch.object(security, "_discover_shell_script_files", return_value=[]), \
            mock.patch.object(security, "_discover_js_source_files", return_value=js_files), \
            mock.patch.object(
                security, "_load_js_download_exemptions",
                side_effect=lambda: real_loader(yml),
            ):
        return analyze_binary_downloads(org, repo, "a" * 40)


def test_blob_sha_matches_git():
    assert _git_blob_sha(GOOGLE_AUTH_CLIENT_TS) == BLOB


def test_pinned_file_is_exempted(tmp_path):
    warnings, failures = _scan(
        [("src/client/client.ts", GOOGLE_AUTH_CLIENT_TS)], _yml(tmp_path, PIN),
    )
    assert failures == []
    assert any("exempted" in w and BLOB[:12] in w for w in warnings)


def test_changed_file_is_flagged_again(tmp_path):
    changed = GOOGLE_AUTH_CLIENT_TS + "export const x = 1;\n"
    _, failures = _scan([("src/client/client.ts", changed)], _yml(tmp_path, PIN))
    assert any("unverified JS download" in f for f in failures)


def test_exemption_is_scoped_to_repo_and_path(tmp_path):
    yml = _yml(tmp_path, PIN)
    files = [("src/client/client.ts", GOOGLE_AUTH_CLIENT_TS)]
    _, other_repo = _scan(files, yml, org="someone-else", repo="auth")
    _, other_path = _scan([("src/other.ts", GOOGLE_AUTH_CLIENT_TS)], yml)
    assert other_repo
    assert other_path


def test_loader_ignores_malformed_entries(tmp_path):
    yml = _yml(
        tmp_path,
        "Org/Repo:\n"
        "  - a.ts@" + "A" * 40 + "  # uppercase is normalised\n"
        "  - b.ts\n"
        "  - c.ts@abc123\n"
        "  - @" + "b" * 40 + "\n",
    )
    assert _load_js_download_exemptions(yml) == {("org", "repo"): {("a.ts", "a" * 40)}}


def test_shipped_file_pins_google_auth_client():
    entries = _load_js_download_exemptions()
    assert ("src/client/client.ts", BLOB) in entries[("google-github-actions", "auth")]
