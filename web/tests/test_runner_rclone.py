import io
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import run_sma_series as runner  # noqa: E402

FAKE_RCLONE = """#!/bin/sh
# fake rclone: copyto <remote> <dst> [flags]; remote "fake:<abs path>"
if [ "$1" = "lsf" ]; then
  dir="${3#fake:}"; [ -d "$dir" ] || exit 3; ls -1 "$dir"; exit 0
fi
if [ "$1" = "moveto" ]; then
  dst="${3#fake:}"; [ -d "$(dirname "$dst")" ] || mkdir -p "$(dirname "$dst")"; mv "$2" "$dst"; exit 0
fi
[ "$1" = "copyto" ] || exit 9
src="${2#fake:}"
[ -f "$src" ] || { echo "file not found" >&2; exit 4; }
echo "Transferred: 1 B / 2 B, 50%, 1 B/s, ETA 1s" >&2
cp "$src" "$3"
"""


class RemoteUploadTargetTests(unittest.TestCase):
    def test_folder_not_on_mount_goes_through_rclone(self):
        origin = Path(tempfile.gettempdir()) / "nao-existe-mm" / "Season 01" / "Show.S01E02.mkv"
        self.assertEqual(runner.remote_upload_target(origin, "gd:Series/Show (2025)/Season 01/Show.S01E02.mkv",
                                                     "Show.S01E02-FeliX.mkv"),
                         "gd:Series/Show (2025)/Season 01/Show.S01E02-FeliX.mkv")

    def test_folder_on_mount_uses_the_mount(self):
        with tempfile.TemporaryDirectory() as d:
            origin = Path(d) / "Show.S01E02.mkv"
            self.assertIsNone(runner.remote_upload_target(origin, "gd:x/Show.S01E02.mkv", "n.mkv"))

    def test_path_too_long_for_windows_goes_through_rclone(self):
        # Masters of the Universe S01E03: final name fit in 260, the ".partial.src" did not
        with tempfile.TemporaryDirectory() as d:
            origin = Path(d) / "Show.S01E03.mkv"
            name = "x" * (runner.MAX_MOUNT_PATH - len(str(Path(d))) - 1 - len(runner.PARTIAL_META_SUFFIX) + 1)
            self.assertTrue(runner.mount_path_too_long(Path(d) / name))
            self.assertEqual(runner.remote_upload_target(origin, "gd:S/Season 01/Show.S01E03.mkv", name),
                             f"gd:S/Season 01/{name}")
            short = name[:-1]
            self.assertFalse(runner.mount_path_too_long(Path(d) / short))
            self.assertIsNone(runner.remote_upload_target(origin, "gd:S/Season 01/Show.S01E03.mkv", short))

    def test_remote_sibling_at_remote_root(self):
        self.assertEqual(runner.remote_sibling("gd:a.mkv", "b.mkv"), "gd:b.mkv")

    def test_no_rclone_source_uses_the_mount(self):
        self.assertIsNone(runner.remote_upload_target(Path("/nao/existe/a.mkv"), None, "n.mkv"))


class FileListTests(unittest.TestCase):
    def test_parse_strings_and_dicts(self):
        paths, sources = runner.parse_file_list([
            "Y:/a.mkv",
            {"path": "Y:/b.mkv", "rclone": "gd:b.mkv"},
            {"path": "Y:/c.mkv"},
            {"rclone": "gd:sem-path.mkv"},
            42,
        ])
        self.assertEqual(paths, [Path("Y:/a.mkv"), Path("Y:/b.mkv"), Path("Y:/c.mkv")])
        self.assertEqual(sources, {str(Path("Y:/b.mkv")): "gd:b.mkv"})

    def test_reconvert_flag(self):
        self.assertEqual(runner.reconvert_paths(["Y:/a.mkv", {"path": "Y:/b.mkv", "reconvert": True},
                                                {"path": "Y:/c.mkv", "reconvert": False}]),
                         {str(Path("Y:/b.mkv"))})


@unittest.skipIf(os.name == "nt", "fake rclone is a shell script")
class RcloneCopyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.bin = self.dir / "rclone"
        self.bin.write_text(FAKE_RCLONE)
        self.bin.chmod(self.bin.stat().st_mode | stat.S_IEXEC)

    def tearDown(self):
        self.tmp.cleanup()

    def test_copy_to_partial_then_rename(self):
        src = self.dir / "src.mkv"
        src.write_bytes(b"video")
        dst = self.dir / "work" / "src.mkv"
        dst.parent.mkdir()
        out = io.StringIO()
        with mock.patch.object(runner, "RCLONE_BIN", str(self.bin)), redirect_stdout(out):
            runner._rclone_copy(f"fake:{src}", dst, "1.1 Baixando via rclone")
        self.assertEqual(dst.read_bytes(), b"video")
        self.assertFalse(dst.with_name(dst.name + runner.PARTIAL_SUFFIX).exists())
        self.assertIn("50%", out.getvalue())

    def test_copy_failure_raises_and_cleans_partial(self):
        dst = self.dir / "x.mkv"
        with mock.patch.object(runner, "RCLONE_BIN", str(self.bin)), redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                runner._rclone_copy(f"fake:{self.dir / 'nao-existe.mkv'}", dst, "x")
        self.assertFalse(dst.exists())
        self.assertFalse(dst.with_name(dst.name + runner.PARTIAL_SUFFIX).exists())

    def test_upload_moves_result_to_drive(self):
        out_file = self.dir / "work" / "Show.S01E02-FeliX.mkv"
        out_file.parent.mkdir()
        out_file.write_bytes(b"novo")
        remote_dir = self.dir / "drive" / "Show (2025)" / "Season 01"
        with mock.patch.object(runner, "RCLONE_BIN", str(self.bin)), redirect_stdout(io.StringIO()):
            runner._rclone_upload(out_file, f"fake:{remote_dir}/Show.S01E02-FeliX.mkv", "1.4 rclone")
        self.assertEqual((remote_dir / "Show.S01E02-FeliX.mkv").read_bytes(), b"novo")
        self.assertFalse(out_file.exists())

    def test_remote_sidecars_fetched_when_mount_does_not_show_folder(self):
        # War of the Worlds 2026-12-11: the mount did not show the season folder, the .pt-br.srt stayed behind
        drive = self.dir / "drive" / "Season 01"
        drive.mkdir(parents=True)
        (drive / "Show - S01E03.mkv").write_bytes(b"v")
        (drive / "Show - S01E03.pt-br.srt").write_bytes("1\n00:00:01,000 --> 00:00:02,000\nOl\xe1\n".encode("cp1252"))
        (drive / "Show - S01E04.pt-br.srt").write_bytes(b"x")
        work = self.dir / "work"
        work.mkdir()
        with mock.patch.object(runner, "RCLONE_BIN", str(self.bin)), redirect_stdout(io.StringIO()):
            got = runner.remote_related_files(f"fake:{drive}/Show - S01E03.mkv", work)
        self.assertEqual([p.name for p in got], ["Show - S01E03.pt-br.srt"])
        self.assertIn("Olá", (work / "Show - S01E03.pt-br.srt").read_text(encoding="utf-8"))

    def test_prefetch_via_rclone(self):
        src = self.dir / "drive.mkv"
        src.write_bytes(b"pack")
        work = self.dir / "work"
        work.mkdir()
        origin = self.dir / "mount" / "drive.mkv"  # not visible on the mount
        out = io.StringIO()
        with mock.patch.object(runner, "RCLONE_BIN", str(self.bin)), redirect_stdout(out):
            pre = runner._Prefetcher(work, 2)
            pre.start(origin, f"fake:{src}")
            self.assertTrue(pre.wait(origin))
        self.assertEqual((work / "drive.mkv").read_bytes(), b"pack")
        self.assertNotIn("%", out.getvalue())  # background lines must not look like progress


if __name__ == "__main__":
    unittest.main()
