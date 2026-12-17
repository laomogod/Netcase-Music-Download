"""完整性与接续的回归测试。下载器使用合成音频，不需要账号。"""
import csv
import contextlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import playlist_download
from audio_files import pcm_hash

SCRIPT = Path(__file__).with_name("ncm-flac-export.py")
spec = importlib.util.spec_from_file_location("exporter", SCRIPT)
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)


class ExportTests(unittest.TestCase):
    def setUp(self):
        fake_api = patch("lyrics.api", return_value={"lrc": {"lyric": "[00:00.00]测试歌词"}})
        self.lyric_api = fake_api.start()
        self.addCleanup(fake_api.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.source, self.output = root / "下载", root / "归档"
        self.lyrics = root / "归档_歌词"
        self.source.mkdir()
        self.fixture = root / "sample.flac"
        self.generate(self.fixture)
        self.tracks = [{"id": str(i), "name": f"歌曲{i}", "artists": ["测试"], "album": "", "ms": 2000}
                       for i in (101, 102)]

    def generate(self, path):
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", str(path)], check=True)

    def run_tool(self, *args):
        reports = self.output / "运行清单"
        before = set(reports.glob("*"))
        with patch("sys.argv", [str(SCRIPT), str(self.source), str(self.output), *args]):
            code = exporter.main()
        folder, = set(reports.glob("*")) - before
        return code, folder

    def rows(self, folder, kind):
        with (folder / (exporter.REPORTS[kind] + ".csv")).open(encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))

    def report_path(self, row):
        root, relative = row["文件路径"].split("/", 1)
        return {"音频": self.output, "下载": self.source, "歌词": self.lyrics}[root] / relative

    def truncate(self, path):
        data = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_packets",
                          "-show_entries", "packet=pos", "-of", "json", str(self.fixture)]))
        frames = data["packets"]
        path.write_bytes(self.fixture.read_bytes()[:int(frames[len(frames)//2]["pos"])])

    def test_truncation_and_all_three_export_lists(self):
        self.truncate(self.source / "断尾.flac")
        self.generate(self.source / "有损.mp3")
        self.generate(self.source / "无损.wav")
        code, folder = self.run_tool()
        self.assertEqual(code, 1)
        self.assertIn("采样数不符", self.rows(folder, 2)[0]["状态或原因"])
        self.assertEqual([r["歌名"] for r in self.rows(folder, 3)], ["有损"])
        mp3 = self.report_path(self.rows(folder, 3)[0])
        self.assertEqual(mp3.read_bytes(), (self.source / "有损.mp3").read_bytes())
        flac = self.report_path(self.rows(folder, 1)[0])
        self.assertEqual(flac.parent, self.output)
        self.assertEqual(mp3.parent, self.output)
        self.assertEqual(pcm_hash(flac), pcm_hash(self.source / "无损.wav"))
        stamps = [p.stat().st_mtime_ns for p in (mp3, flac)]
        (self.output / ".ncm-flac-state.json").unlink()
        _, folder = self.run_tool()
        self.assertEqual(len(self.rows(folder, 1)), 1)
        self.assertEqual(stamps, [p.stat().st_mtime_ns for p in (mp3, flac)])

    def test_nested_cache_and_filename_collision(self):
        self.generate(self.source / "录音.wav")
        _, report = self.run_tool()
        flat = self.report_path(self.rows(report, 1)[0])
        nested = self.output / "旧歌手" / "旧专辑" / flat.name
        nested.parent.mkdir(parents=True)
        flat.rename(nested)
        state_file = self.output / ".ncm-flac-state.json"
        state = json.loads(state_file.read_text())
        state["录音.wav"].update(output=str(nested.relative_to(self.output)),
                              output_sig=exporter.signature(nested))
        state_file.write_text(json.dumps(state))
        flat.write_bytes(b"occupied")
        _, report = self.run_tool()
        migrated = self.report_path(self.rows(report, 1)[0])
        self.assertEqual(migrated.parent, self.output)
        self.assertNotEqual(migrated, flat)
        self.assertEqual(migrated.read_bytes(), nested.read_bytes())
        self.assertEqual(flat.read_bytes(), b"occupied")
        with patch.object(exporter, "publish", side_effect=AssertionError("不应重复写入")):
            _, report = self.run_tool()
        self.assertEqual(self.report_path(self.rows(report, 1)[0]), migrated)

    def test_download_gate_then_resume(self):
        calls = []
        fixed = False

        def downloader(args):
            tid, temp = args[2], Path(args[-1])
            calls.append(tid)
            if tid == "102" and not fixed:
                self.truncate(temp / "test.flac")
            else:
                shutil.copyfile(self.fixture, temp / f"歌曲{tid}.flac")
            return ""

        with patch.object(exporter, "tracks", return_value=self.tracks), patch.object(playlist_download, "run", side_effect=downloader):
            code, folder = self.run_tool("--playlist", "1")
            self.assertEqual(code, 1)
            self.assertEqual([r["歌名"] for r in self.rows(folder, 0)], ["歌曲102"])
            self.assertFalse(list(self.output.rglob("*.flac")))
            self.assertFalse(list(self.lyrics.rglob("*.lrc")))
            self.assertFalse((folder / (exporter.REPORTS[1] + ".csv")).exists())
            fixed = True
            calls.clear()
            code, folder = self.run_tool("--playlist", "1")
            self.assertEqual(code, 0)
            self.assertEqual(calls, ["102"])
            self.assertEqual(len(self.rows(folder, 1)), 2)
            self.assertEqual(len(list(self.lyrics.glob("*.lrc"))), 2)
            self.assertFalse(list(self.output.rglob("*.lrc")))
            calls.clear()
            with patch.object(exporter, "publish", side_effect=AssertionError("不该再次导出")):
                code, folder = self.run_tool("--playlist", "1")
            self.assertEqual(code, 0)
            self.assertFalse(calls)
            self.assertEqual(len(self.rows(folder, 1)), 2)

    def test_lyrics_use_final_name_skip_existing_and_report_missing(self):
        source = self.source / "网易云歌曲" / "101" / "带空格 (Live).flac"
        source.parent.mkdir(parents=True)
        shutil.copyfile(self.fixture, source)
        _, report = self.run_tool()
        audio = self.report_path(self.rows(report, 1)[0])
        lyric = self.lyrics / audio.with_suffix(".lrc").name
        self.assertFalse(audio.with_suffix(".lrc").exists())
        self.assertEqual(lyric.read_text(), "[00:00.00]测试歌词\n")
        self.lyric_api.assert_called_once_with("/api/song/lyric", id="101", lv=-1)
        self.assertEqual(self.rows(report, 4), [])
        lyric.write_text("手工整理的歌词")
        self.lyric_api.reset_mock()
        _, report = self.run_tool()
        self.lyric_api.assert_not_called()
        self.assertEqual(lyric.read_text(), "手工整理的歌词")
        lyric.unlink()
        self.lyric_api.return_value = {"nolyric": True}
        code, report = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(report, 4)[0]["歌曲 ID"], "101")
        self.assertEqual(self.report_path(self.rows(report, 4)[0]), lyric)
        self.assertFalse(lyric.exists())

    def test_explicit_lyrics_dir_reuses_legacy_copy_and_current_audio(self):
        source = self.source / "网易云歌曲" / "101" / "歌曲.flac"
        source.parent.mkdir(parents=True)
        shutil.copyfile(self.fixture, source)
        self.output.mkdir()
        old_lyric = self.output / "歌曲.lrc"
        old_lyric.write_bytes("[00:01.00]旧版歌词\r\n".encode("utf-8-sig"))
        external = self.output.parent / "单独存放 LRC"
        code, report = self.run_tool("--lyrics-dir", str(external))
        self.assertEqual(code, 0)
        self.lyric_api.assert_not_called()
        self.assertEqual((external / old_lyric.name).read_bytes(), old_lyric.read_bytes())
        self.assertEqual(self.rows(report, 4), [])
        (external / old_lyric.name).write_text("独立目录手工编辑", encoding="utf-8")
        with patch.object(exporter, "publish", side_effect=AssertionError("不应重复导出")):
            self.run_tool("--lyrics-dir", str(external))
        self.assertEqual((external / old_lyric.name).read_text(), "独立目录手工编辑")
        self.lyric_api.assert_not_called()

    def test_local_lrc_follows_final_name_even_if_audio_is_renamed(self):
        self.generate(self.source / "试唱.wav")
        (self.source / "试唱.lrc").write_text("[00:00.10]本地歌词", encoding="utf-8")
        self.output.mkdir()
        (self.output / "试唱.flac").write_bytes(b"already occupied")
        code, report = self.run_tool()
        self.assertEqual(code, 0)
        final = self.report_path(self.rows(report, 1)[0])
        self.assertIn("__", final.name)
        self.assertEqual((self.lyrics / final.with_suffix(".lrc").name).read_text(), "[00:00.10]本地歌词")
        self.assertFalse(final.with_suffix(".lrc").exists())
        self.lyric_api.assert_not_called()

    def test_split_export_then_embed(self):
        (self.source / "原曲.flac").write_bytes(self.fixture.read_bytes())
        text = "[00:01.23]测试歌词\n"
        (self.source / "原曲.lrc").write_text(text, encoding="utf-8")
        separate = self.output.parent / "外置歌词"
        code, report = self.run_tool("--lyrics-dir", str(separate))
        self.assertEqual(code, 0)
        track = self.report_path(self.rows(report, 1)[0])
        self.assertFalse(list(self.output.glob("*.lrc")))
        self.assertEqual([p.name for p in separate.iterdir()], ["原曲.lrc"])
        final = self.output.parent / "内嵌副本"
        script = SCRIPT.parent / "FLAC歌词内嵌" / "embed_lyrics.py"
        subprocess.run([sys.executable, "-B", str(script), str(self.output), str(final),
                        "--lyrics-dir", str(separate)], check=True, capture_output=True)
        file = final / track.name
        tags = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                                                  "format_tags", "-of", "json", str(file)]))
        self.assertEqual(tags["format"]["tags"]["LYRICS"].splitlines(), text.splitlines())
        self.assertEqual(pcm_hash(file), pcm_hash(self.fixture))

    def test_reject_overlapping_directories_before_export(self):
        for path in (self.source, self.output, self.output / "歌词", self.source / "歌词", self.output.parent):
            with self.subTest(path=path), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.run_tool("--lyrics-dir", str(path))
        self.assertFalse(self.output.exists())

    def test_distinct_tracks_must_not_share_lyrics_path(self):
        for track in ("101", "102"):
            source = self.source / "网易云歌曲" / track / "同名歌曲.flac"
            source.parent.mkdir(parents=True)
            shutil.copyfile(self.fixture, source)
        _, report = self.run_tool()
        rows = self.rows(report, 4)
        self.assertEqual({r["歌曲 ID"] for r in rows}, {"101", "102"})
        self.assertTrue(all(self.report_path(r) == self.lyrics / "同名歌曲.lrc" for r in rows))
        self.assertFalse(list(self.lyrics.iterdir()))
        self.lyric_api.assert_not_called()

    def test_interrupted_download_lists_unverified_tracks(self):
        def interrupted(*args):
            raise KeyboardInterrupt()
        with patch.object(exporter, "tracks", return_value=self.tracks), patch.object(exporter, "download_all", side_effect=interrupted):
            code, folder = self.run_tool("--playlist", "1")
        self.assertEqual(code, 130)
        self.assertEqual([r["歌名"] for r in self.rows(folder, 0)], ["歌曲101", "歌曲102"])
        self.assertFalse(list(self.output.rglob("*.flac")))

    def test_reports_hide_local_roots_and_mark_formula_like_fields_as_text(self):
        from FLAC歌词内嵌.report_fields import csv_text

        for value in ("=歌名", "　＋歌手", "\t歌名", " @歌手", "－歌手", "\ufeff＝歌名"):
            with self.subTest(value=value):
                self.assertEqual(csv_text(value), "文本：" + value)
        self.assertEqual(csv_text("歌手 - 歌名"), "歌手 - 歌名")

        song = dict(self.tracks[0], name="＝测试", artists=["@歌手"])
        error = f"读取失败：{self.source}/歌曲.flac"
        with patch.object(exporter, "tracks", return_value=[song]), patch.object(
            exporter, "download_all", return_value=iter([(song, None, None, None, error, [])])
        ):
            code, folder = self.run_tool("--playlist", "1")
        self.assertEqual(code, 1)
        row, = self.rows(folder, 0)
        self.assertEqual((row["歌名"], row["歌手"]), ("文本：＝测试", "文本：@歌手"))
        self.assertIn("下载/歌曲.flac", row["状态或原因"])
        for report in folder.iterdir():
            self.assertNotIn(str(self.source), report.read_text(encoding="utf-8-sig"))

    def test_existing_state_migrates_without_repeating_work(self):
        download = self.source / "测试 - 歌曲101.flac"
        shutil.copyfile(self.fixture, download)
        song = self.tracks[0]
        download_state = self.source / ".ncm-download-state.json"
        download_state.write_text(json.dumps({str(download): {
            "stamp": exporter.signature(download), "audio": {"seconds": 2, "tags": {"comment": "本地标签"}},
            "ms": song["ms"], "track": song["id"],
        }}))
        with patch.object(exporter, "tracks", return_value=[song]):
            code, _ = self.run_tool("--playlist", "1")
        self.assertEqual(code, 0)
        self.assertEqual(set(json.loads(download_state.read_text())), {download.name})
        self.assertNotIn("本地标签", download_state.read_text())
        export_state = self.output / ".ncm-flac-state.json"
        records = json.loads(export_state.read_text())
        records[download.name]["source_path"] = str(download)
        export_state.write_text(json.dumps(records))
        with patch.object(exporter, "tracks", return_value=[song]), patch.object(
            exporter, "publish", side_effect=AssertionError("不应重复导出")
        ):
            code, _ = self.run_tool("--playlist", "1")
        self.assertEqual(code, 0)
        self.assertNotIn("source_path", json.loads(export_state.read_text())[download.name])

    def test_downloaded_mp3_is_reported_once_as_other_format(self):
        song = self.tracks[0]
        source = self.source / "测试 - 歌曲101.mp3"
        self.generate(source)
        with patch.object(exporter, "tracks", return_value=[song]), patch.object(playlist_download, "run", side_effect=AssertionError("不该下载")):
            code, folder = self.run_tool("--playlist", "1")
        self.assertEqual(code, 1)
        self.assertEqual(self.rows(folder, 0), [])
        self.assertEqual(self.rows(folder, 1), [])
        self.assertEqual(self.rows(folder, 2), [])
        rows = self.rows(folder, 3)
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.report_path(rows[0]).read_bytes(), source.read_bytes())
        audio = self.report_path(rows[0])
        self.assertTrue((self.lyrics / audio.with_suffix(".lrc").name).is_file())
        self.assertFalse(audio.with_suffix(".lrc").exists())

    def test_old_cache_cannot_bypass_new_check(self):
        source = self.source / "旧版.flac"
        self.truncate(source)
        self.output.mkdir()
        dest = self.output / "旧版.flac"
        shutil.copyfile(source, dest)
        def old_signature(p):
            return {"size": p.stat().st_size, "mtime_ns": p.stat().st_mtime_ns}
        state = {source.name: {"source": old_signature(source), "output": dest.name, "exported": old_signature(dest)}}
        (self.output / ".ncm-flac-state.json").write_text(json.dumps(state))
        _, folder = self.run_tool()
        self.assertEqual(len(self.rows(folder, 1)), 0)
        self.assertEqual(len(self.rows(folder, 2)), 1)

    def test_legacy_download_and_archive_without_any_state(self):
        song = self.tracks[0]
        source = self.source / "测试 - 歌曲101.flac"
        shutil.copyfile(self.fixture, source)
        dest = self.output / "我自己整理的目录" / "歌曲101.flac"
        dest.parent.mkdir(parents=True)
        shutil.copyfile(self.fixture, dest)
        stamp = dest.stat().st_mtime_ns
        with patch.object(exporter, "tracks", return_value=[song]), patch.object(playlist_download, "run", side_effect=AssertionError("不该下载")):
            code, folder = self.run_tool("--playlist", "1")
        self.assertEqual(code, 0)
        flat = self.report_path(self.rows(folder, 1)[0])
        self.assertEqual(flat, self.output / "测试 - 歌曲101.flac")
        self.assertEqual(flat.read_bytes(), dest.read_bytes())
        self.assertEqual(dest.stat().st_mtime_ns, stamp)

if __name__ == "__main__":
    unittest.main()
