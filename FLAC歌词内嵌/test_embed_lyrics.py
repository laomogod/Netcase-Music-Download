"""用合成音频验证写入、回读、重跑及异常保护。测试需要 FFmpeg 和 ffprobe。"""
import contextlib
import csv
import errno
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import embed_lyrics as tool


class EmbedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "原曲"
        self.lyrics_dir = self.root / "独立歌词"
        self.output = self.root / "副本"
        folder = self.source / "专辑"
        folder.mkdir(parents=True)
        self.audio = folder / "歌手 - 歌名.1 (Live)__5432.flac"
        self.lrc = self.audio.with_suffix(".LRC")
        self.text = "[ar:歌手]\n[00:01.23][00:03.456]测试中\n[00:04.25]已结束\n"
        self.lrc.write_bytes(self.text.encode("utf-8-sig"))
        self.dest = self.output / self.audio.relative_to(self.source)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=5",
                        "-metadata", "artist=歌手", "-metadata", "lyrics=旧歌词", str(self.audio)], check=True)

    def invoke(self, lyrics_dir=None):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return tool.run(self.source, self.output, lyrics_dir)

    def rows(self):
        with max(self.output.glob("*.csv")).open(encoding="utf-8-sig", newline="") as handle:
            return {row["音频相对路径"]: row for row in csv.DictReader(handle)}

    def check_tags(self):
        result = subprocess.check_output(["ffprobe", "-v", "error", "-of", "json",
                                          "-show_entries", "format_tags", str(self.dest)])
        tags = json.loads(result)["format"]["tags"]
        self.assertEqual(tags["LYRICS"], self.text.replace("\n", "\r\n"))
        return {k.lower(): v for k, v in tags.items()}

    def test_nested_copy_and_rerun(self):
        originals = self.audio.read_bytes(), self.lrc.read_bytes()
        self.audio.with_name("._副本.flac").write_bytes(b"ignored")
        self.audio.with_suffix(".mp3").write_bytes(b"ignored")
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.check_tags()["artist"], "歌手")
        self.assertEqual(len(list(self.output.rglob("*.flac"))), 1)
        self.assertFalse(list(self.output.rglob("*.mp3")))
        stamp = self.dest.stat().st_mtime_ns
        self.assertEqual(self.invoke(self.source), 0)
        self.assertEqual(self.dest.stat().st_mtime_ns, stamp)
        self.assertEqual((self.audio.read_bytes(), self.lrc.read_bytes()), originals)
        self.lrc.write_text("[00:00.00]新的歌词", encoding="utf-8")
        self.assertEqual(self.invoke(), 1)
        self.check_tags()

    def test_separate_lyrics_use_only_exact_relative_path(self):
        self.lyrics_dir.mkdir()
        relative = self.audio.relative_to(self.source)
        external = self.lyrics_dir / self.lrc.relative_to(self.source)
        # 音频旁边、歌词根目录都有同名歌词，不能用来替代专辑目录内的歌词。
        (self.lyrics_dir / self.lrc.name).write_text(self.text, encoding="utf-8")
        self.assertEqual(self.invoke(self.lyrics_dir), 1)
        row = self.rows()[str(relative)]
        self.assertEqual(row["状态"], "缺少歌词")
        self.assertIn(str(external.with_suffix(".lrc").relative_to(self.lyrics_dir)), row["原因"])
        self.assertFalse(self.dest.exists())
        external.parent.mkdir()
        external.write_bytes(self.lrc.read_bytes())
        self.lrc.write_text("[00:00.00]音频目录中的旧歌词", encoding="utf-8")
        self.assertEqual(self.invoke(self.lyrics_dir), 0)
        self.check_tags()
        self.assertEqual(self.rows()[str(relative)]["歌词文件"], str(external.relative_to(self.lyrics_dir)))
        self.assertEqual(self.invoke(self.lyrics_dir), 0)
        self.assertEqual(self.rows()[str(relative)]["状态"], "已核对")

    def test_separate_lyrics_symlinks_and_overlapping_folders(self):
        self.lyrics_dir.mkdir()
        nested = self.source / "专辑"
        for lyrics, output in [(self.root, self.output), (nested, self.output),
                               (self.lyrics_dir, self.lyrics_dir), (self.lyrics_dir, self.lyrics_dir / "子目录")]:
            with self.subTest(lyrics=lyrics, output=output), self.assertRaises(ValueError):
                tool.run(self.source, output, lyrics)
        alias = self.root / "链接"
        alias.symlink_to(self.lyrics_dir, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.invoke(alias)
        link = self.lyrics_dir / nested.name
        link.symlink_to(nested, target_is_directory=True)
        self.assertEqual(self.invoke(self.lyrics_dir), 1)
        link.unlink()
        link.mkdir()
        (link / self.lrc.name).symlink_to(self.lrc)
        self.assertEqual(self.invoke(self.lyrics_dir), 1)
        self.assertFalse(self.dest.exists())

    def test_ambiguous_lyrics_do_not_block_other_tracks(self):
        external = self.lyrics_dir / self.lrc.relative_to(self.source)
        external.parent.mkdir(parents=True)
        external.write_bytes(self.lrc.read_bytes())
        other = self.source / "另一首.flac"
        other.write_bytes(self.audio.read_bytes())
        other_lyrics = self.lyrics_dir / "另一首.lrc"
        other_lyrics.write_bytes(self.lrc.read_bytes())
        # 在大小写不敏感的磁盘上也能模拟同时存在 .LRC 和 .lrc 的目录。
        with patch.object(tool, "media_files", side_effect=[
            [external, external.with_suffix(".lrc"), other_lyrics], [self.audio, other]
        ]):
            self.assertEqual(self.invoke(self.lyrics_dir), 1)
        rows = self.rows()
        failed = rows[str(self.audio.relative_to(self.source))]
        self.assertEqual(failed["状态"], "失败")
        self.assertIn(str(external.relative_to(self.lyrics_dir)), failed["歌词文件"])
        self.assertIn(str(external.with_suffix(".lrc").relative_to(self.lyrics_dir)), failed["歌词文件"])
        self.assertFalse(self.dest.exists())
        self.assertEqual(rows[other.name]["状态"], "已生成")
        self.assertTrue((self.output / other.name).is_file())

    def test_separate_lyrics_cli_and_default_destination(self):
        external = self.lyrics_dir / self.lrc.relative_to(self.source)
        external.parent.mkdir(parents=True)
        self.lrc.rename(external)
        result = subprocess.run([sys.executable, "-B", str(Path(tool.__file__).resolve()),
                                 str(self.source), "--lyrics-dir", str(self.lyrics_dir)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.dest = self.root / "原曲_内嵌歌词" / self.audio.relative_to(self.source)
        self.check_tags()

    def test_missing_bad_lyrics_and_damaged_header(self):
        for value in [b"", b"no timestamps", b"[00:01.00][00:02.00]", b"\xff\xff",
                      "[00:00.00]暂无歌词".encode()]:
            self.lrc.write_bytes(value)
            self.assertEqual(self.invoke(), 1)
            self.assertFalse(self.dest.exists())
        self.lrc.rename(self.root / "不同目录.lrc")
        self.assertEqual(self.invoke(), 1)
        self.lrc.write_text(self.text, encoding="utf-8")
        self.audio.write_bytes(b"fLaC\x00\x00\x00\x22")
        self.assertEqual(self.invoke(), 1)
        self.assertFalse(self.dest.exists())

    def test_no_comment_block(self):
        with self.audio.open("rb") as stream:
            header = bytearray(stream.read(42))
            while not header[4] & 128:
                block = stream.read(4)
                stream.seek(int.from_bytes(block[1:], "big"), 1)
                if block[0] & 128:
                    break
            header[4] |= 128
            self.audio.write_bytes(header + stream.read())
        self.assertEqual(self.invoke(), 0)
        self.check_tags()

    def test_folder_protection_and_symlink(self):
        for other in (self.source, self.source / "子目录", self.root):
            with self.assertRaises(ValueError):
                tool.run(self.source, other)
        self.output.mkdir()
        (self.output / "专辑").symlink_to(self.audio.parent, target_is_directory=True)
        self.assertEqual(self.invoke(), 1)

    def test_usb_fallback_and_interruption(self):
        with patch("embed_lyrics.os.link", side_effect=OSError(errno.ENOTSUP, "no link")):
            with patch("embed_lyrics.os.replace", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.invoke()
            self.assertFalse(self.dest.exists())
            self.assertEqual(self.invoke(), 0)
            self.check_tags()


if __name__ == "__main__":
    unittest.main()
