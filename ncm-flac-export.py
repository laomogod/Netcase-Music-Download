#!/usr/bin/env python3
"""网易云歌单下载与无损归档。Finder 入口和命令行使用同一套规则。"""
from __future__ import annotations

import argparse
import csv
import fcntl
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path

from audio_files import (DEFAULT_DURATION_TOLERANCE, check_playlist_duration, component, convertible, digest, files, inspect_audio, pcm_hash, publish,
                         same_bytes, signature, suffix, unpack)
from FLAC歌词内嵌.report_fields import csv_text, diagnostic, relative_path
from lyrics import supplement
from playlist_download import TRACK_FOLDER, download_all, tracks

REPORTS = ["未下载或下载不完整", "成功导出FLAC", "未导出FLAC且无其他格式", "未导出FLAC但已保存其他格式", "未下载到歌词"]
HEADERS = ["歌曲 ID", "歌名", "歌手", "状态或原因", "文件路径"]


def read_state(path):
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"状态文件格式错误：{path}")
    return data


def save_state(path, data):
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


@contextmanager
def directory_lock(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"另一批任务正在使用该目录：{folder}") from exc
        yield
    finally:
        os.close(fd)


class Reports:
    def __init__(self, source, output, lyrics, stack):
        parent = output / "运行清单"
        parent.mkdir(exist_ok=True)
        self.folder = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d-%H%M%S-"), dir=parent))
        self.stack = stack
        self.writers = {}
        self.roots = {source: "下载", output: "音频", lyrics: "歌词"}
        print(f"本次清单：{self.folder}", flush=True)

    def start(self, kinds):
        for kind in kinds:
            handle = self.stack.enter_context((self.folder / (REPORTS[kind] + ".csv")).open(
                "w", encoding="utf-8-sig", newline=""))
            writer = csv.writer(handle)
            writer.writerow(HEADERS)
            handle.flush()
            self.writers[kind] = writer, handle

    def download_pending(self, pending):
        # 中断时也能从磁盘看见尚未核验的歌；每次替换一份完整清单。
        with tempfile.NamedTemporaryFile("w", encoding="utf-8-sig", newline="", dir=self.folder,
                                         prefix=".pending-", delete=False) as handle:
            tmp = Path(handle.name)
            try:
                writer = csv.writer(handle)
                writer.writerow(HEADERS)
                for song, reason in pending.values():
                    writer.writerow(self.fields(song, reason))
                handle.flush()
                os.replace(tmp, self.folder / (REPORTS[0] + ".csv"))
            finally:
                tmp.unlink(missing_ok=True)

    def row(self, kind, song, reason, path=""):
        writer, handle = self.writers[kind]
        writer.writerow(self.fields(song, reason, path))
        handle.flush()

    def fields(self, song, reason, path=""):
        path = relative_path(path, self.roots) if path else ""
        return [csv_text(value) for value in (
            song["id"], song["name"], "、".join(song["artists"]), diagnostic(reason, self.roots), path
        )]


def output_path(folder, relative):
    if isinstance(relative, str):
        candidate = (folder / relative).resolve()
        if folder in candidate.parents:
            return candidate
    return None


def archive_one(source, root, output, song, state, tolerance):
    key = str(source.relative_to(root))
    old = state.get(key, {})
    old = old if isinstance(old, dict) else {}
    if old.get("track_id", song["id"]) != song["id"]:
        old = {}
    stamp = signature(source)
    dest = output_path(output, old.get("output"))
    cached = (old.get("version") == 2 and old.get("track_id") == song["id"] and old.get("source_sig") == stamp
            and dest and dest.is_file() and signature(dest) == old.get("output_sig")
            and not old.get("retry_flac") and (not song["ms"] or "seconds" in old))
    if cached:
        if song["ms"]:
            check_playlist_duration(old["seconds"], song["ms"], tolerance)
        if dest.parent == output:
            return old["flac"], dest, "复用已验证文件", old, old.get("title", song["name"])

    # 旧版已验证的文件可以直接复制到根目录，包括已由 WAV 转好的 FLAC。
    with unpack(dest if cached else source) as candidate:
        info = inspect_audio(candidate, song["ms"], tolerance)
        tags = info["tags"]
        title = tags.get("title") or song["name"]
        artist = tags.get("artist") or "、".join(song["artists"])
        name = title
        if artist and not title.casefold().startswith((artist + " - ").casefold()):
            name = f"{artist} - {title}"
        # 给同名后缀和扩展名留出空间，包括多字节的中文文件名。
        name = component(name).encode("utf-8")[:230].decode("utf-8", errors="ignore")
        lossless = convertible(info)
        reason = "已导出"
        def write(flac):
            ext = ".flac" if flac else suffix(info, candidate)
            # 其他容器内的 FLAC 若无法重封装，保留容器的原始后缀。
            if not flac and info["codec"] == "flac" and info["container"] != "flac":
                ext = candidate.suffix.lower()
            previous = dest if (dest and dest.parent == output and dest.suffix.lower() == ext
                                and old.get("flac", True) == flac) else None
            path = previous or (output / (name + ext))
            def matches(existing):
                if existing.is_symlink() or not existing.is_file():
                    return False
                if same_bytes(existing, candidate):
                    return not flac or info["container"] == "flac"
                if flac:
                    try:
                        prior = inspect_audio(existing)
                        return prior["container"] == "flac" and pcm_hash(existing) == pcm_hash(candidate)
                    except (OSError, ValueError):
                        return False
                return False

            if matches(path):
                return path, "复用已有文件"
            repair_previous = False
            if previous and path.is_file():
                try:
                    inspect_audio(path)
                except ValueError:
                    repair_previous = True
            if (path.exists() or path.is_symlink()) and not repair_previous:
                path = path.with_name(f"{path.stem}__{digest(song['id'] or str(source))}{ext}")
                if path.exists() or path.is_symlink():
                    if matches(path):
                        return path, "复用同名归档"
                    raise ValueError(f"同名归档内容不符：{path}")
            publish(candidate, info, path, flac, source, stamp)
            return path, "已导出" if flac else "已保存其他格式"

        if lossless:
            try:
                target, reason = write(True)
                result_flac = True
            except (OSError, ValueError) as exc:
                if info["container"] == "flac":
                    raise
                target, _ = write(False)
                reason, result_flac = f"FLAC 导出失败：{exc}；保留原格式", False
        else:
            target, result = write(False)
            reason, result_flac = f"{result}（{info['codec']}）", False
        if signature(source) != stamp:
            raise ValueError("处理时源文件发生变化，请重试")
        record = {"version": 2, "seconds": info["seconds"], "track_id": song["id"], "source_sig": stamp,
                  "output": str(target.relative_to(output)), "output_sig": signature(target),
                  "flac": result_flac, "retry_flac": lossless and not result_flac, "title": title}
        return result_flac, target, reason, record, title


def local_groups(source):
    groups = defaultdict(list)
    for path in files(source):
        relative = path.relative_to(source)
        if len(relative.parts) >= 3 and relative.parts[0] == TRACK_FOLDER and relative.parts[1].isdigit():
            key = (relative.parts[1], "")
        else:
            key = ("", str(relative.with_suffix("")))
        groups[key].append(path)
    for (tid, _), paths in groups.items():
        yield {"id": tid, "name": paths[0].stem, "artists": [], "ms": 0}, paths


def add_lyrics(jobs, lyrics_dir, reports):
    reports.start([4])
    return supplement(jobs, lyrics_dir, lambda song, reason, path: reports.row(4, song, reason, path))


def load_download_cache(cache_file, source):
    previous = read_state(cache_file)
    cache = {}
    for key, record in previous.items():
        path = Path(key)
        if path.is_absolute():
            if not path.is_relative_to(source):
                continue
            path = path.relative_to(source)
        if ".." in path.parts or not isinstance(record, dict):
            continue
        try:
            seconds = record["seconds"] if "seconds" in record else record["audio"]["seconds"]
            cache[str(path)] = {"stamp": record["stamp"], "seconds": seconds,
                                "ms": record["ms"], "track": record["track"]}
        except (KeyError, TypeError):
            continue
    if cache != previous:
        save_state(cache_file, cache)
    return cache


def load_export_state(state_file, source):
    state = read_state(state_file)
    changed = False
    for key, record in list(state.items()):
        if isinstance(record, dict) and "source_path" in record:
            changed = True
            if record.pop("source_path") != str(source / key):
                del state[key]
    if changed:
        save_state(state_file, state)
    return state


def execute(args, source, output, lyrics_dir, stack):
    print(f"音频目录：{output}\n歌词目录：{lyrics_dir}", flush=True)
    reports = Reports(source, output, lyrics_dir, stack)
    jobs = []
    if args.playlist:
        try:
            if args.login:
                subprocess.run(["ncrust-core", "login"], check=True)
            songs = tracks(args.playlist)
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
            reports.start([0])
            reports.row(0, {"id": "", "name": "歌单级错误（未取得完整曲目表）", "artists": []}, str(exc))
            print(f"未进入导出：{exc}", file=sys.stderr)
            return 1
        pending = {s["id"]: (s, "本轮尚未核验") for s in songs}
        reports.download_pending(pending)
        cache_file = source / ".ncm-download-state.json"
        cache = load_download_cache(cache_file, source)
        verified = []
        log = stack.enter_context((reports.folder / "ncm-flac-download.log").open("w", encoding="utf-8"))
        for song, path, info, stamp, message, alternatives in download_all(songs, source, cache, args.concurrency, args.duration_tolerance):
            line = f"{song['id']} {song['name']}：{message}"
            print(line, flush=True)
            print(diagnostic(line, reports.roots), file=log, flush=True)
            if path is None:
                pending[song["id"]] = (song, message)
            else:
                key = str(path.relative_to(source))
                record = {"stamp": stamp, "seconds": info["seconds"], "ms": song["ms"], "track": song["id"]}
                if record != cache.get(key):
                    cache[key] = record
                    save_state(cache_file, cache)
                verified.append((song, path, stamp))
                jobs.append((song, [path, *alternatives]))
                del pending[song["id"]]
            reports.download_pending(pending)
        for song, path, stamp in verified:
            try:
                unchanged = signature(path) == stamp
            except OSError:
                unchanged = False
            if not unchanged:
                pending[song["id"]] = (song, "下载核验后文件被移动或修改，请重新运行")
        if pending:
            reports.download_pending(pending)
            print(f"{len(pending)} 首下载不完整，本轮未进入导出。")
            return 1
    else:
        jobs = local_groups(source)

    reports.start([1, 2, 3])
    state_file = output / ".ncm-flac-state.json"
    state = load_export_state(state_file, source)
    counts = [0, 0, 0, 0]
    legacy_failures = []
    lyric_jobs = []
    for song, paths in jobs:
        errors, other = [], None
        for path in sorted(paths, key=lambda p: (p.suffix.lower() not in (".flac", ".ncm", ".wav", ".aiff", ".ape", ".m4a"), str(p))):
            try:
                flac, target, reason, record, title = archive_one(path, source, output, song, state, args.duration_tolerance)
                previous_record = state.get(str(path.relative_to(source)))
                state[str(path.relative_to(source))] = record
                if record != previous_record:
                    save_state(state_file, state)
                if not song["id"]:
                    song["name"] = title
                if flac:
                    break
                other = (target, reason, path)
            except (OSError, ValueError, KeyError) as exc:
                errors.append(f"{path.name}：{exc}")
                # 写入归档失败时，完整、可播放的原格式也算保留，并列出实际路径。
                if path.suffix.lower() != ".ncm":
                    try:
                        original = inspect_audio(path, song["ms"], args.duration_tolerance)
                        if original["codec"] != "flac":
                            other = other or (path, "原格式保留在下载目录", path)
                    except (OSError, ValueError, KeyError):
                        pass
        else:
            kind = 3 if other else 2
            target, reason, original = other or ("", "", None)
            reason = "；".join([*errors, reason] if reason else errors)
            legacy_failures.append((str(paths[0].relative_to(source)), reason))
            if other:
                lyric_jobs.append((song, target, original))
            reports.row(kind, song, reason, target)
            counts[kind] += 1
            continue
        lyric_jobs.append((song, target, path))
        reports.row(1, song, reason, target)
        counts[1] += 1
    # 兼容原脚本的最近一次导出失败清单。
    with (output / "ncm-flac-failures.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["源文件", "原因"])
        writer.writerows((csv_text(path), csv_text(diagnostic(reason, reports.roots)))
                         for path, reason in legacy_failures)
    print(f"完成：FLAC {counts[1]} 首，无其他格式 {counts[2]} 首，保留其他格式 {counts[3]} 首。")
    add_lyrics(lyric_jobs, lyrics_dir, reports)
    return int(bool(counts[2] or counts[3]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="下载目录")
    parser.add_argument("output", type=Path, help="音频导出目录，保存 FLAC 和保留的其他音频")
    parser.add_argument("--lyrics-dir", type=Path, help="独立 LRC 目录，默认在音频目录旁创建「音频目录名_歌词」")
    parser.add_argument("--playlist", help="网易云歌单 ID 或链接")
    parser.add_argument("--login", action="store_true", help="下载前扫码登录")
    parser.add_argument("--concurrency", type=int, default=3, help="并发下载数 1～10")
    parser.add_argument("--duration-tolerance", type=float, default=DEFAULT_DURATION_TOLERANCE, metavar="秒",
                        help="歌单标注与实际时长的最大允许差值，默认 %(default)s 秒")
    args = parser.parse_args()
    if not math.isfinite(args.duration_tolerance) or args.duration_tolerance < 0:
        parser.error("--duration-tolerance 必须为非负有限秒数")
    source, output = (p.expanduser().resolve() for p in (args.source, args.output))
    lyrics_dir = (args.lyrics_dir or output.parent / (output.name + "_歌词")).expanduser().resolve()
    if args.login and not args.playlist:
        parser.error("--login 需要歌单")
    if not 1 <= args.concurrency <= 10:
        parser.error("并发数需在 1～10 之间")
    folders = [source, output, lyrics_dir]
    if len(set(folders)) != 3 or any(a in b.parents for a in folders for b in folders):
        parser.error("下载目录、音频目录、歌词目录必须不同且互不包含")
    if not args.playlist and not source.is_dir():
        parser.error("下载目录不存在")
    for tool in ["ffmpeg", "ffprobe"] + (["ncrust-core"] if args.playlist else []):
        if not shutil.which(tool):
            parser.error(f"缺少 {tool}")
    try:
        for folder in folders:
            folder.mkdir(parents=True, exist_ok=True)
        # 在大小写不敏感的文件系统上，不同拼写仍可能指向同一目录。
        if len({(p.stat().st_dev, p.stat().st_ino) for p in folders}) != 3:
            raise ValueError("下载目录、音频目录、歌词目录不能指向同一位置")
        with ExitStack() as stack:
            for folder in sorted(folders):
                stack.enter_context(directory_lock(folder))
            return execute(args, source, output, lyrics_dir, stack)
    except KeyboardInterrupt:
        print("任务已中断，使用相同目录重新运行即可接续。", file=sys.stderr)
        return 130
    except (OSError, ValueError) as exc:
        print(f"本次任务中止：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
