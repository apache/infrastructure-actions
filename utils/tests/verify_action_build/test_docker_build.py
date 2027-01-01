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
import subprocess
from unittest import mock

from verify_action_build.docker_build import (
    build_log_excerpt,
    detect_node_version,
    _read_dockerfile_template,
    _print_docker_build_steps,
)


class TestDetectNodeVersion:
    def test_detects_node20(self):
        response = mock.Mock()
        response.ok = True
        response.text = """\
name: Test
runs:
  using: node20
  main: dist/index.js
"""
        with mock.patch("verify_action_build.docker_build.requests.get", return_value=response):
            version = detect_node_version("org", "repo", "abc123")
        assert version == "20"

    def test_detects_node16(self):
        response = mock.Mock()
        response.ok = True
        response.text = """\
name: Test
runs:
  using: 'node16'
  main: dist/index.js
"""
        with mock.patch("verify_action_build.docker_build.requests.get", return_value=response):
            version = detect_node_version("org", "repo", "abc123")
        assert version == "16"

    def test_falls_back_to_20(self):
        response = mock.Mock()
        response.ok = False
        with mock.patch("verify_action_build.docker_build.requests.get", return_value=response):
            version = detect_node_version("org", "repo", "abc123")
        assert version == "20"

    def test_network_error_falls_back(self):
        import requests as req
        with mock.patch("verify_action_build.docker_build.requests.get", side_effect=req.RequestException):
            version = detect_node_version("org", "repo", "abc123")
        assert version == "20"

    def test_sub_path_tried_first(self):
        calls = []
        response_sub = mock.Mock()
        response_sub.ok = True
        response_sub.text = "  using: node22\n  main: dist/index.js\n"

        def track_get(url, **kwargs):
            calls.append(url)
            if "sub/action.yml" in url:
                return response_sub
            resp = mock.Mock()
            resp.ok = False
            return resp

        with mock.patch("verify_action_build.docker_build.requests.get", side_effect=track_get):
            version = detect_node_version("org", "repo", "abc123", sub_path="sub")
        assert version == "22"
        assert any("sub/action.yml" in c for c in calls)


class TestReadDockerfileTemplate:
    def test_reads_file(self):
        content = _read_dockerfile_template()
        assert "FROM node:" in content
        assert "WORKDIR /action" in content
        assert "ARG REPO_URL" in content
        assert "ARG COMMIT_HASH" in content

    def test_contains_build_steps(self):
        content = _read_dockerfile_template()
        assert "npm" in content or "yarn" in content or "pnpm" in content
        assert "/rebuilt-dist" in content
        assert "/original-dist" in content

    def test_dart_support_present(self):
        # Sanity check that the Dart branch wasn't accidentally removed.
        content = _read_dockerfile_template()
        assert "pubspec.yaml" in content
        assert "apt-get install -y --no-install-recommends dart" in content
        assert "dart pub get" in content

    def test_deno_support_present(self):
        content = _read_dockerfile_template()
        # Install branch runs the official installer into /usr/local.
        assert "deno.json" in content
        assert "deno.jsonc" in content
        assert "deno.land/install.sh" in content
        assert "DENO_INSTALL=/usr/local" in content
        # Build step invokes the conventional bundle task.
        assert "deno task bundle" in content

    def test_keeps_non_minified_compiled_js(self):
        """Pre-rebuild deletion must skip non-minified JS and record kept
        paths in /kept-js.log so they're diffed against the previously
        approved version instead of the noisy rebuild."""
        content = _read_dockerfile_template()
        assert "/kept-js.log" in content
        # Minified-detection heuristic must be present and mirror the
        # Python is_minified() in diff_js.py: avg line >500, OR <10 lines
        # with a line >500.
        assert "wc -l" in content
        assert "wc -c" in content
        assert '"$((chars / lines))" -gt 500' in content
        assert '"$maxlen" -gt 500' in content

    def test_deletion_loop_agrees_with_is_minified(self, tmp_path):
        """Run the Dockerfile's deletion loop and check each file lands where
        diff_js.is_minified() says it should."""
        from verify_action_build.diff_js import is_minified
        from .test_diff_js import SHA256_HEX_JS, SHELL_QUOTE_JS

        content = _read_dockerfile_template()
        start = content.rindex(
            "RUN OUT_DIR=$(cat /out-dir.txt)", 0, content.index(": > /deleted-js.log")
        )
        end = content.index("\n    fi\n", start) + len("\n    fi\n")
        script = content[start + len("RUN "):end]
        for path in ("/out-dir.txt", "/deleted-js.log", "/kept-js.log"):
            script = script.replace(path, str(tmp_path / path.lstrip("/")))

        files = {
            "shell-quote.js": SHELL_QUOTE_JS,
            "sha256-hex.js": SHA256_HEX_JS,
            "index.js": "!function(){" + "a();" * 200 + "}();",
            "banner.js": "/*! banner */\n'use strict';\n" + "var a=1;" * 100 + "\n",
            "readable.js": "const a = 1;\n" * 50,
        }
        out = tmp_path / "src"
        out.mkdir()
        for name, text in files.items():
            (out / name).write_text(text)
        (tmp_path / "out-dir.txt").write_text("src")

        subprocess.run(["sh", "-c", script], cwd=tmp_path, check=True)

        deleted = {line.split("/")[-1] for line in
                   (tmp_path / "deleted-js.log").read_text().split()}
        expected = {name for name, text in files.items() if is_minified(text)}
        assert deleted == expected == {"index.js", "banner.js"}


    def _install_script(self, tmp_path, npm: str) -> subprocess.CompletedProcess:
        """Run the Dockerfile's dependency install step with a fake npm."""
        content = _read_dockerfile_template()
        start = content.index("RUN ", content.index(
            "# Detect and install with the correct package manager"))
        end = content.index("\n    fi\n", start) + len("\n    fi\n")
        script = content[start + len("RUN "):end]
        for name in ("/build-dir.txt", "/build-info.log", "/install.log", "/install-failed.txt"):
            script = script.replace(name, str(tmp_path / name.lstrip("/")))
        (tmp_path / "build-dir.txt").write_text(".")
        fake = tmp_path / "bin" / "npm"
        fake.parent.mkdir()
        fake.write_text("#!/bin/sh\n" + npm)
        fake.chmod(0o755)
        return subprocess.run(
            ["sh", "-c", script], cwd=tmp_path, check=True,
            env={"PATH": f"{fake.parent}:/usr/bin:/bin"},
        )

    def test_failed_install_is_recorded(self, tmp_path):
        self._install_script(tmp_path, "echo 'npm error code E401' >&2; exit 1\n")
        assert (tmp_path / "install-failed.txt").exists()
        assert "E401" in (tmp_path / "install.log").read_text()

    def test_install_fallback_that_works_is_not_a_failure(self, tmp_path):
        self._install_script(tmp_path, '[ "$1" = install ]\n')
        assert not (tmp_path / "install-failed.txt").exists()


class TestBuildLogExcerpt:
    def test_failed_install_shows_the_install_log(self, tmp_path):
        (tmp_path / "install-failed.txt").write_text("npm")
        (tmp_path / "install.log").write_text("npm error code E401\n")
        (tmp_path / "build.log").write_text("ncc: not found\n")
        title, lines = build_log_excerpt(tmp_path)
        assert "install" in title
        assert lines == ["npm error code E401"]

    def test_failed_build_shows_the_build_log(self, tmp_path):
        (tmp_path / "install.log").write_text("added 10 packages\n")
        (tmp_path / "build.log").write_text("error TS2304\n")
        title, lines = build_log_excerpt(tmp_path)
        assert "build" in title
        assert lines == ["error TS2304"]

    def test_long_log_is_cut_to_its_end(self, tmp_path):
        (tmp_path / "build.log").write_text("".join(f"line {i}\n" for i in range(500)))
        _, lines = build_log_excerpt(tmp_path)
        assert lines[-1] == "line 499"
        assert len(lines) <= 40

    def test_terminal_escapes_are_removed(self, tmp_path):
        (tmp_path / "build.log").write_text("\x1b[31mred\x1b[0m\x07\n")
        assert build_log_excerpt(tmp_path)[1] == ["red"]

    def test_symlink_is_not_followed(self, tmp_path):
        secret = tmp_path / "host-file"
        secret.write_text("secret\n")
        (tmp_path / "build.log").symlink_to(secret)
        assert build_log_excerpt(tmp_path)[1] == []

    def test_no_logs(self, tmp_path):
        assert build_log_excerpt(tmp_path)[1] == []


class TestPrintDockerBuildSteps:
    def test_parses_build_output(self):
        result = mock.Mock()
        result.stdout = ""
        result.stderr = """\
#5 [3/12] RUN apt-get update
#5 DONE 1.2s
#6 [4/12] RUN git clone
#6 CACHED
"""
        # Just verify it doesn't crash
        _print_docker_build_steps(result)

    def test_handles_empty_output(self):
        result = mock.Mock()
        result.stdout = ""
        result.stderr = ""
        _print_docker_build_steps(result)
