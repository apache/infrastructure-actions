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
"""Unit tests for restore_modes."""

import io
import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path

from restore_modes import RangeReader, executable_entries, restore_modes


def make_zip(entries, create_system=3):
    """Build a zip; ``entries`` maps name -> (st_mode, data)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, (mode, data) in entries.items():
            info = zipfile.ZipInfo(name)
            info.create_system = create_system
            info.external_attr = mode << 16
            zf.writestr(info, data)
    return buf.getvalue()


class FakeBlob:
    """Serves ``data`` through the RangeFetch interface and records calls."""

    def __init__(self, data):
        self.data = data
        self.calls = []

    def __call__(self, url, start, end):
        self.calls.append((start, end))
        if start is None:
            return self.data[-end:], len(self.data)
        return self.data[start : end + 1], len(self.data)


EXEC = stat.S_IFREG | 0o755
PLAIN = stat.S_IFREG | 0o644


@unittest.skipIf(os.name == "nt", "Unix file modes only")
class TestRestoreModes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "stash"
        self.root.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def extract_like_stream(self, data):
        """Write the files the way download-artifact does: 0644."""
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                path = self.root / info.filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(zf.read(info))
                path.chmod(0o644)

    def run_restore(self, blob, **env):
        base = {
            "GH_TOKEN": "t",
            "REPO": "o/r",
            "STASH_ID": "1",
            "STASH_DIR": str(self.root),
        }
        base.update(env)
        return restore_modes(
            base,
            resolve_url=lambda *a: "https://blob.example/x",
            fetch=blob,
            sleep=lambda s: None,
        )

    def mode(self, name):
        return stat.S_IMODE((self.root / name).stat().st_mode)

    def test_sets_exec_bit_only_where_stored(self):
        data = make_zip(
            {
                "bin/mvn": (EXEC, b"#!/bin/sh\n"),
                "lib/a.jar": (PLAIN, b"jar"),
            }
        )
        self.extract_like_stream(data)
        self.assertEqual(self.run_restore(FakeBlob(data)), 0)
        self.assertEqual(self.mode("bin/mvn"), 0o755)
        self.assertEqual(self.mode("lib/a.jar"), 0o644)

    def test_does_not_refetch_file_data(self):
        payload = os.urandom(200_000)  # incompressible: data sits outside the tail
        data = make_zip({"big.bin": (PLAIN, payload), "run.sh": (EXEC, b"x")})
        self.extract_like_stream(data)
        blob = FakeBlob(data)
        self.assertEqual(self.run_restore(blob), 0)
        self.assertEqual(blob.calls, [(None, 22 + 0xFFFF)])
        self.assertEqual(self.mode("run.sh"), 0o755)

    def test_central_directory_outside_tail(self):
        names = {f"d/file{i:05d}.sh": (EXEC, b"") for i in range(1500)}
        data = make_zip(names)
        self.extract_like_stream(data)
        blob = FakeBlob(data)
        self.assertEqual(self.run_restore(blob), 0)
        self.assertGreater(len(blob.calls), 1)
        self.assertEqual(self.mode("d/file01499.sh"), 0o755)

    def test_ignores_non_unix_entries(self):
        data = make_zip({"tool.exe": (EXEC, b"MZ")}, create_system=0)
        self.extract_like_stream(data)
        self.assertEqual(self.run_restore(FakeBlob(data)), 0)
        self.assertEqual(self.mode("tool.exe"), 0o644)

    def test_skips_entries_outside_stash_dir(self):
        outside = self.root.parent / "outside.sh"
        outside.write_bytes(b"")
        outside.chmod(0o644)
        data = make_zip({"../outside.sh": (EXEC, b"")})
        self.assertEqual(self.run_restore(FakeBlob(data)), 0)
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o644)

    def test_missing_file_is_skipped(self):
        data = make_zip({"gone.sh": (EXEC, b"")})
        self.assertEqual(self.run_restore(FakeBlob(data)), 0)

    def test_fails_after_retries(self):
        def broken(url, start, end):
            raise OSError("connection reset")

        self.assertEqual(self.run_restore(broken), 1)


class TestHelpers(unittest.TestCase):
    def test_executable_entries_skips_dirs(self):
        data = make_zip({"bin/": (stat.S_IFDIR | 0o755, b""), "bin/x": (EXEC, b"")})
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            self.assertEqual(executable_entries(zf), ["bin/x"])

    def test_range_reader_matches_bytes(self):
        data = bytes(range(256)) * 1000
        reader = RangeReader("u", FakeBlob(data), tail_size=1000)
        reader.seek(5)
        self.assertEqual(reader.read(10), data[5:15])
        reader.seek(-20, io.SEEK_END)
        self.assertEqual(reader.read(), data[-20:])
        self.assertEqual(reader.read(5), b"")


if __name__ == "__main__":
    unittest.main()
