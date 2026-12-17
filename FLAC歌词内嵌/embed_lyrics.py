#!/usr/bin/env python3
"""按相对路径和主文件名配对 LRC，将时间轴歌词内嵌到 FLAC 副本。"""
from __future__ import annotations

import argparse
import csv
import errno
import hashlib
import os
import re
import sys
import tempfile
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from report_fields import csv_text, diagnostic

CHUNK = 1024 * 1024
TIMED = re.compile(r"^\s*(?:\[\d+:[0-5]\d(?:[.:]\d{1,3})?\]\s*)+")
PLACEHOLDERS = {"", "暂无歌词", "纯音乐，请欣赏", "纯音乐，请您欣赏"}


def read_lyrics(path: Path) -> bytes:
    if path.stat().st_size >= 1 << 24:
        raise ValueError("歌词文件过大")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("歌词不是 UTF-8，请先另存为 UTF-8") from exc
    lines = text.splitlines()
    if "\x00" in text or not any(
        (m := TIMED.match(line)) and line[m.end():].strip() not in PLACEHOLDERS for line in lines
    ):
        raise ValueError("没有有效的时间轴歌词正文")
    # 按 T01 样本使用 CRLF，不截断毫秒，不拆分多时间戳，不丢弃原有 LRC 头。
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def read_exact(stream: BinaryIO, length: int) -> bytes:
    data = stream.read(length)
    if len(data) != length:
        raise ValueError("FLAC 元数据被截断")
    return data


def set_lyrics(block: bytes, lyrics: bytes) -> bytes:
    # RFC 9639 §8.6，Vorbis Comment 内的长度和字段个数为小端整数。
    pos = 0

    def number():
        nonlocal pos
        if pos + 4 > len(block):
            raise ValueError("FLAC 标签长度缺失")
        pos += 4
        return int.from_bytes(block[pos - 4:pos], "little")

    def field():
        nonlocal pos
        size = number()
        pos += size
        if pos > len(block):
            raise ValueError("FLAC 标签内容被截断")
        return block[pos - size:pos]

    vendor = field()
    count = number()
    if count > (len(block) - pos) // 4:
        raise ValueError("FLAC 标签数量异常")
    result = bytearray(len(vendor).to_bytes(4, "little") + vendor)
    count_at = len(result)
    result.extend(bytes(4))
    kept = 0
    for _ in range(count):
        start = pos
        item = field()
        if item.partition(b"=")[0].upper() != b"LYRICS":
            result.extend(block[start:pos])
            kept += 1
    if pos != len(block):
        raise ValueError("FLAC 标签区含未识别数据")
    new_field = b"LYRICS=" + lyrics
    result[count_at:count_at + 4] = (kept + 1).to_bytes(4, "little")
    result.extend(len(new_field).to_bytes(4, "little") + new_field)
    if len(result) >= 1 << 24:
        raise ValueError("合并后的标签超出 FLAC 单块大小限制")
    return bytes(result)


def embed_stream(source: BinaryIO, lyrics: bytes):
    """原样保留音频帧和其他元数据块，只重写 Vorbis Comment。"""
    if source.read(4) != b"fLaC":
        raise ValueError("文件不是以 fLaC 开头的原生 FLAC")
    yield b"fLaC"
    first = True
    found = False
    while True:
        header = read_exact(source, 4)
        kind, last = header[0] & 127, bool(header[0] & 128)
        size = int.from_bytes(header[1:], "big")
        if first and (kind != 0 or size != 34):
            raise ValueError("FLAC 缺少正确的 STREAMINFO")
        if kind == 127 or (not first and kind == 0):
            raise ValueError("FLAC 元数据块异常")
        first = False
        data = read_exact(source, size)
        if kind == 4:
            if found:
                raise ValueError("FLAC 存在多个 Vorbis Comment 块")
            data = set_lyrics(data, lyrics)
            found = True
        # 没有标签块时追加一个，并把末块标记移到新块。
        yield bytes([kind | (128 if last and found else 0)]) + len(data).to_bytes(3, "big")
        yield data
        if last:
            if not found:
                comment = set_lyrics(bytes(8), lyrics)
                yield b"\x84" + len(comment).to_bytes(3, "big") + comment
            break
    sync = source.read(2)
    if sync not in (b"\xff\xf8", b"\xff\xf9"):
        raise ValueError("缺少 FLAC 音频帧")
    yield sync
    yield from iter(lambda: source.read(CHUNK), b"")


def file_digest(file: Path) -> bytes:
    digest = hashlib.sha256()
    with file.open("rb") as stream:
        for data in iter(lambda: stream.read(CHUNK), b""):
            digest.update(data)
    return digest.digest()


def publish(temp: Path, target: Path):
    """同盘发布已校验的副本，目标已存在时不覆盖。"""
    try:
        os.link(temp, target)
        return
    except OSError as exc:
        if exc.errno not in (errno.ENOTSUP, errno.EPERM, errno.ENOSYS, errno.EINVAL, errno.EACCES):
            raise
    # FAT、exFAT 等不支持硬链接时，先排他创建目标。中断时只清理自己的空占位文件。
    with target.open("xb") as placeholder:
        stamp = os.fstat(placeholder.fileno())
    try:
        os.replace(temp, target)
    finally:
        if target.exists():
            current = target.lstat()
            if current.st_size == 0 and os.path.samestat(stamp, current):
                target.unlink()


def embed(audio: Path, lrc: Path, target: Path) -> str:
    before = [p.stat() for p in (audio, lrc)]
    lyrics = read_lyrics(lrc)
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("输出路径被占用")
    exists = target.exists()
    digest = hashlib.sha256()
    with tempfile.TemporaryDirectory(prefix=".lyrics-", dir=target.parent) as work:
        temp = Path(work) / "new.flac"
        with audio.open("rb") as src, (temp.open("wb") if not exists else open(os.devnull, "wb")) as dst:
            for part in embed_stream(src, lyrics):
                digest.update(part)
                dst.write(part)
        if file_digest(target if exists else temp) != digest.digest():
            if exists:
                raise ValueError("同名文件内容不同，未覆盖，请更换输出目录")
            raise ValueError("副本写入校验失败")
        for path, old in zip((audio, lrc), before):
            now = path.stat()
            if not os.path.samestat(old, now) or (old.st_size, old.st_mtime_ns) != (now.st_size, now.st_mtime_ns):
                raise ValueError("处理期间输入文件发生变化，请重试")
        if exists:
            return "已核对"
        publish(temp, target)
        return "已生成"


def media_files(root: Path, suffixes: tuple[str, ...]):
    def on_error(exc):
        raise exc

    for folder, dirs, names in os.walk(root, onerror=on_error):
        base = Path(folder)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not (base / d).is_symlink())
        for name in sorted(names):
            path = base / name
            if name.startswith(".") or path.suffix.lower() not in suffixes:
                continue
            if not path.is_symlink() and path.is_file():
                yield path


def jobs(root: Path, lyrics_dir: Path | None = None):
    def key(path: Path, base: Path):
        # 同步 macOS 和 U 盘的 Unicode 表示，保留子目录、大小写和所有版本信息。
        return unicodedata.normalize("NFC", str(path.relative_to(base).with_suffix("")))

    lyrics_dir = lyrics_dir or root
    lyrics = defaultdict(list)
    for path in media_files(lyrics_dir, (".lrc",)):
        lyrics[key(path, lyrics_dir)].append(path)
    for track in media_files(root, (".flac", ".mp3")):
        yield track, lyrics.get(key(track, root), [])


def overlaps(first: Path, second: Path) -> bool:
    # 忽略大小写的文件系统上，同一目录可能有多个不同拼写。
    def contains(root, path):
        return root.exists() and any(
            p.exists() and p.samefile(root) for p in (path, *path.parents)
        )

    return contains(first, second) or contains(second, first)


def run(source: Path, output: Path, lyrics_dir: Path | None = None) -> int:
    source, output = source.expanduser(), output.expanduser()
    lyrics_dir = lyrics_dir.expanduser() if lyrics_dir is not None else source
    if any(p.is_symlink() for p in (source, lyrics_dir, output)):
        raise ValueError("请选择实际的文件夹，不能使用符号链接")
    source = source.resolve(strict=True)
    lyrics_dir = lyrics_dir.resolve(strict=True)
    output = output.resolve()
    if not source.is_dir():
        raise ValueError("请选择存放 FLAC 的目录")
    if not lyrics_dir.is_dir():
        raise ValueError("请选择存放 LRC 的目录")
    if not source.samefile(lyrics_dir) and overlaps(source, lyrics_dir):
        raise ValueError("分开存放时，音频和歌词目录不能互相包含")
    if overlaps(source, output) or overlaps(lyrics_dir, output):
        raise ValueError("输出目录须独立，不能与音频或歌词目录相同或互相包含")
    output.mkdir(parents=True, exist_ok=True)
    report = output / f"歌词内嵌清单-{datetime.now():%Y%m%d-%H%M%S-%f}.csv"
    counts = Counter()
    print(f"音频目录  {source}\n歌词目录  {lyrics_dir}\n输出目录  {output}\n运行清单  {report}", flush=True)
    with report.open("x", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["状态", "音频相对路径", "歌词文件", "原因"])
        for audio, matches in jobs(source, lyrics_dir):
            relative = audio.relative_to(source)
            reason = ""
            try:
                if audio.suffix.lower() == ".mp3":
                    status = "跳过 MP3"
                elif not matches:
                    status = "缺少歌词"
                    reason = f"预期文件  {lyrics_dir / relative.with_suffix('.lrc')}"
                elif len(matches) > 1:
                    raise ValueError("同目录中有多个同名 LRC，无法确定使用哪份")
                else:
                    parent = output / relative.parent
                    if parent.resolve() != parent:
                        raise ValueError("输出子目录含符号链接")
                    parent.mkdir(parents=True, exist_ok=True)
                    status = embed(audio, matches[0], parent / audio.name)
            except (ValueError, OSError) as exc:
                status, reason = "失败", str(exc)
            counts[status] += 1
            lyrics_paths = " | ".join(str(path.relative_to(lyrics_dir)) for path in matches)
            writer.writerow([status, csv_text(str(relative)), csv_text(lyrics_paths),
                             csv_text(diagnostic(reason, {source: "音频", output: "副本", lyrics_dir: "歌词"}))])
            handle.flush()
            print(f"{status}  {relative}  {reason}".rstrip(), flush=True)
    print("  ".join(f"{key} {counts[key]} 首" for key in ("已生成", "已核对", "缺少歌词", "失败", "跳过 MP3")))
    if not counts["已生成"] and not counts["已核对"]:
        print("没有成功配对的 FLAC，请检查输入目录和同名 LRC。", file=sys.stderr)
        return 1
    return int(bool(counts["失败"] or counts["缺少歌词"]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="存放 FLAC 的文件夹（含子目录）")
    parser.add_argument("output", nargs="?", type=Path, help="独立输出文件夹，默认在原目录旁创建")
    parser.add_argument("--lyrics-dir", type=Path, help="按相同相对路径查找同名 LRC 的目录，默认使用音频目录")
    args = parser.parse_args()
    try:
        source = args.source.expanduser().resolve(strict=True)
        output = args.output or source.with_name(source.name + "_内嵌歌词")
        return run(args.source, output, args.lyrics_dir)
    except (OSError, ValueError) as exc:
        print(f"无法完成本次处理，{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已停止。使用相同的两个目录再次运行即可核对并继续。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
