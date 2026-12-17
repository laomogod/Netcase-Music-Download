"""为已确定网易云曲目 ID 的音频保存同名 LRC。"""
from __future__ import annotations

import errno
import os
import re
import tempfile
import time
import unicodedata
from collections import Counter, defaultdict
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError

from playlist_download import api

TIMED_LINE = re.compile(r"^\s*(?:\[\d+:\d{2}(?:[.:]\d{1,3})?\])+\s*(.*)$")


def get_lrc(track_id):
    for attempt in range(2):
        try:
            data = api("/api/song/lyric", id=track_id, lv=-1)
            break
        except (OSError, HTTPException) as exc:
            if attempt or isinstance(exc, HTTPError) and exc.code not in (408, 500, 502, 503, 504):
                raise
            time.sleep(1)
    if data.get("nolyric"):
        raise ValueError("网易云标记为纯音乐或无歌词")
    value = (data.get("lrc") or {}).get("lyric") or ""
    lines = value.lstrip("\ufeff").splitlines()
    timed_text = [m[1].strip() for line in lines if (m := TIMED_LINE.match(line)) and m[1].strip()]
    if not timed_text or all(t in {"纯音乐，请欣赏", "纯音乐，请您欣赏", "暂无歌词"} for t in timed_text):
        raise ValueError("网易云未提供带时间戳的歌词正文")
    return "\n".join(lines) + "\n"


def save_lrc(song, audio, target, source):
    if not audio.is_file():
        raise ValueError("找不到对应音频文件")
    if target.is_symlink():
        raise ValueError("歌词目标为符号链接，未写入")
    if target.is_file():
        return "跳过"
    # 旧版导出和本地原曲可能已有同名歌词。复制到新目录，保留手工编辑和原文件。
    for path in (audio.with_suffix(".lrc"), source.with_suffix(".lrc")):
        if not path.is_symlink() and path.is_file() and path.stat().st_size:
            content = path.read_bytes()
            break
    else:
        if not song["id"] or not str(song["id"]).isascii() or not str(song["id"]).isdigit():
            raise ValueError("缺少可确认版本的网易云曲目 ID")
        content = get_lrc(song["id"]).encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".lyric-", delete=False) as handle:
        staged = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            try:
                os.link(staged, target)
            except OSError as exc:
                if exc.errno == errno.EEXIST and target.is_file():
                    return "跳过"
                if exc.errno not in (errno.ENOTSUP, errno.EPERM, errno.ENOSYS):
                    raise
                # FAT 等文件系统不支持硬链接。排他创建，保留用户已有歌词。
                try:
                    new_file = target.open("xb")
                except FileExistsError:
                    if target.is_file():
                        return "跳过"
                    raise
                try:
                    with new_file:
                        new_file.write(content)
                except BaseException:
                    target.unlink(missing_ok=True)
                    raise
        finally:
            staged.unlink(missing_ok=True)
    return "新增"


def supplement(jobs, lyrics_dir: Path, report_missing):
    ids = defaultdict(set)
    planned = []
    for song, audio, source in jobs:
        target = lyrics_dir / audio.with_suffix(".lrc").name
        key = unicodedata.normalize("NFC", target.name).casefold()
        ids[key].add(song["id"] or str(source))
        planned.append((song, audio, source, target, key))
    counts = Counter()
    for song, audio, source, target, key in planned:
        try:
            if len(ids[key]) > 1:
                raise ValueError("多个曲目对应同一个歌词文件名，无法唯一匹配")
            status = save_lrc(song, audio, target, source)
        except (OSError, ValueError, HTTPException) as exc:
            report_missing(song, str(exc), target)
            status = "未取得"
        counts[status] += 1
    print(f"歌词：新增 {counts['新增']} 首，跳过 {counts['跳过']} 首，未取得 {counts['未取得']} 首。", flush=True)
    return counts
