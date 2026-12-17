#!/usr/bin/env python3
"""将 FLAC 批量无损转换为 ALAC（M4A）。"""
from __future__ import annotations

import argparse
import os
import shutil
import tempfile
from pathlib import Path

from audio_files import files, pcm_hash, probe, run, signature


def convert(source: Path, target: Path) -> None:
    stamp = signature(source)
    stream, _, tags = probe(source)
    if stream["codec_name"] != "flac":
        raise ValueError("输入音轨的编码不是 FLAC")

    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".alac-", dir=target.parent) as directory:
        staged = Path(directory) / target.name
        run([
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(source),
            "-map", "0:a:0", "-map_metadata", "0", "-c:a", "alac", str(staged),
        ])
        converted, _, converted_tags = probe(staged)
        if converted["codec_name"] != "alac" or pcm_hash(source) != pcm_hash(staged):
            raise ValueError("转换前后 PCM 采样不一致，或输出编码不是 ALAC")
        if tags.get("lyrics", "") != converted_tags.get("lyrics", ""):
            raise ValueError("转换前后内嵌歌词不一致")
        if signature(source) != stamp:
            raise ValueError("转换期间源文件发生变化，请重试")
        os.link(staged, target)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="FLAC 文件或目录")
    parser.add_argument("output", type=Path, help="ALAC 输出目录，保留相对目录结构")
    args = parser.parse_args()
    source, output = args.source.expanduser().resolve(), args.output.expanduser().resolve()
    if not source.exists():
        parser.error(f"输入路径不存在：{source}")
    if source.is_dir() and (output.is_relative_to(source) or source.is_relative_to(output)):
        parser.error("输入目录和输出目录必须分开，不能互相包含")
    if output.exists() and not output.is_dir():
        parser.error(f"输出路径不是目录：{output}")
    for dependency in ("ffmpeg", "ffprobe"):
        if not shutil.which(dependency):
            parser.error(f"找不到 {dependency}")

    candidates = files(source) if source.is_dir() else [source]
    root = source if source.is_dir() else source.parent
    converted = failed = 0
    for path in candidates:
        if path.suffix.lower() != ".flac":
            continue
        target = output / path.relative_to(root).with_suffix(".m4a")
        try:
            convert(path, target)
        except FileExistsError:
            failed += 1
            print(f"跳过 {path}：已存在 {target}")
        except (OSError, ValueError) as error:
            failed += 1
            print(f"失败 {path}：{error}")
        else:
            converted += 1
            print(f"已转换 {target}")
    if not (converted or failed):
        print("未找到 FLAC 文件")
        return 1
    print(f"已转换 {converted} 个，未转换 {failed} 个")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
