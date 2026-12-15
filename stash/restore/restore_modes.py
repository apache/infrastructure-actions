# Copyright (c) The stash contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Re-apply executable bits after a streamed stash download.

``actions/download-artifact`` unzips while it downloads, so it only sees
the zip's local file headers. A zip records Unix file modes only in the
central directory at the *end* of the archive, so a streamed restore
writes every file as non-executable. ``gh run download`` saves the
whole zip first and does read those modes.

This module reads just the central directory, using HTTP range requests
against the artifact's blob URL, and adds the executable bits that
``gh run download`` would have set. It never downloads the file data
again.

Required env vars:
  GH_TOKEN       - token with ``actions: read`` on REPO
  REPO           - owner/name of the repository holding the artifact
  STASH_ID       - artifact id
  STASH_DIR      - directory the stash was extracted into
  GITHUB_API_URL - REST API root (set by the runner)
"""

import io
import os
import stat
import sys
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Mapping

# The end-of-central-directory record is 22 bytes plus a comment of up
# to 64 KiB, so this tail always contains it; for most stashes it also
# holds the whole central directory, which makes one request enough.
TAIL_SIZE = 22 + 0xFFFF
ATTEMPTS = 3
# Zip "version made by" host system for Unix, the only one whose
# external attributes carry a st_mode.
ZIP_HOST_UNIX = 3

# fetch(url, start, end) -> (data, total_size). ``start`` is None for a
# suffix range of ``end`` bytes; otherwise ``end`` is inclusive.
RangeFetch = Callable[[str, int | None, int], tuple[bytes, int]]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def artifact_blob_url(api_url: str, repo: str, artifact_id: str, token: str) -> str:
    """Return the signed blob URL the artifact zip endpoint redirects to.

    The redirect is not followed: the blob store rejects the GitHub token,
    and following it would download the whole zip.
    """
    req = urllib.request.Request(
        f"{api_url}/repos/{repo}/actions/artifacts/{artifact_id}/zip",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=60) as resp:
            raise RuntimeError(f"expected a redirect, got HTTP {resp.status}")
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location")
        if e.code in (301, 302, 303, 307, 308) and location:
            return location
        raise


def http_range_fetch(url: str, start: int | None, end: int) -> tuple[bytes, int]:
    """Fetch a byte range of ``url``, see :data:`RangeFetch`."""
    spec = f"bytes=-{end}" if start is None else f"bytes={start}-{end}"
    req = urllib.request.Request(url, headers={"Range": spec})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read()
        if resp.status == 206:
            total = int(resp.headers["Content-Range"].rsplit("/", 1)[1])
            return data, total
    # The server ignored the range and sent the whole object.
    if start is None:
        return data[-end:], len(data)
    return data[start : end + 1], len(data)


class RangeReader(io.RawIOBase):
    """A seekable, read-only file over HTTP range requests.

    The tail is fetched up front and served from memory; ``zipfile``
    reads the end-of-central-directory record and, usually, the central
    directory itself from it.
    """

    def __init__(self, url: str, fetch: RangeFetch, tail_size: int = TAIL_SIZE):
        super().__init__()
        self._url = url
        self._fetch = fetch
        self._tail, self._size = fetch(url, None, tail_size)
        self._tail_start = self._size - len(self._tail)
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self._pos = offset
        elif whence == io.SEEK_CUR:
            self._pos += offset
        elif whence == io.SEEK_END:
            self._pos = self._size + offset
        else:
            raise ValueError(f"invalid whence: {whence}")
        if self._pos < 0:
            raise ValueError("negative seek position")
        return self._pos

    def read(self, size: int = -1) -> bytes:
        end = self._size if size is None or size < 0 else min(self._size, self._pos + size)
        if end <= self._pos:
            return b""
        if self._pos >= self._tail_start:
            data = self._tail[self._pos - self._tail_start : end - self._tail_start]
        else:
            data, _ = self._fetch(self._url, self._pos, end - 1)
        self._pos += len(data)
        return data

    def readinto(self, buffer) -> int:
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)


def executable_entries(zf: zipfile.ZipFile) -> list[str]:
    """Names of regular-file entries stored with any executable bit."""
    names = []
    for info in zf.infolist():
        if info.create_system != ZIP_HOST_UNIX or info.is_dir():
            continue
        mode = info.external_attr >> 16
        if stat.S_ISREG(mode) and mode & 0o111:
            names.append(info.filename)
    return names


def apply_exec_bits(stash_dir: str, names: list[str]) -> int:
    """Add ``x`` wherever ``r`` is set, as ``gh run download`` would.

    Entries that would resolve outside ``stash_dir``, or are not regular
    files on disk, are skipped. Returns the number of files changed.
    """
    root = os.path.realpath(stash_dir)
    changed = 0
    for name in names:
        path = os.path.realpath(os.path.join(root, name))
        if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
            continue
        mode = os.stat(path).st_mode
        wanted = mode | ((mode & 0o444) >> 2)
        if wanted != mode:
            os.chmod(path, stat.S_IMODE(wanted))
            changed += 1
    return changed


def restore_modes(
    env: Mapping[str, str],
    resolve_url: Callable[[str, str, str, str], str] = artifact_blob_url,
    fetch: RangeFetch = http_range_fetch,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Re-apply executable bits under STASH_DIR; return a process exit code."""
    last_error: Exception | None = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            url = resolve_url(
                env.get("GITHUB_API_URL", "https://api.github.com"),
                env["REPO"],
                env["STASH_ID"],
                env["GH_TOKEN"],
            )
            with zipfile.ZipFile(RangeReader(url, fetch)) as zf:
                names = executable_entries(zf)
            break
        except (OSError, zipfile.BadZipFile, RuntimeError) as e:
            last_error = e
            print(f"::warning ::Reading stash file modes failed on attempt {attempt}: {e}")
            if attempt < ATTEMPTS:
                sleep(2**attempt)
    else:
        print(f"::error ::Could not restore file modes of the streamed stash: {last_error}")
        return 1

    changed = apply_exec_bits(env["STASH_DIR"], names)
    print(f"Restored the executable bit on {changed} of {len(names)} executable file(s).")
    return 0


if __name__ == "__main__":
    sys.exit(restore_modes(os.environ))
