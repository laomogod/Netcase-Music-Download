"""本地音频识别、完整性校验和原子导出。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path

DEFAULT_DURATION_TOLERANCE = 5.0

EXTENSIONS = {".flac", ".ncm", ".mp3", ".m4a", ".aac", ".wav", ".aif", ".aiff",
              ".ape", ".ogg", ".opus", ".wma", ".wv"}


def run(args):
    result = subprocess.run(args, capture_output=True, text=True, errors="replace")
    if result.returncode:
        if args[0] == "ncrust-core":
            raise ValueError(f"ncrust-core {args[1]} 执行失败（退出码 {result.returncode}）")
        raise ValueError((result.stderr or result.stdout or f"{args[0]} 执行失败").strip()[-500:])
    return result.stdout


def signature(path):
    s = path.stat()
    return [s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino]


def component(value):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", value).strip(" .")[:100] or "未知"


def files(folder):
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            path = Path(root) / name
            if not name.startswith(".") and path.suffix.lower() in EXTENSIONS and path.is_file():
                yield path


def probe(path):
    data = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_streams",
                           "-show_format", "-of", "json", str(path)]))
    streams = data.get("streams", [])
    if len(streams) != 1:
        raise ValueError("无法确认唯一音轨")
    stream = streams[0]
    fmt = data["format"]
    tags = {k.lower(): str(v) for obj in (stream, fmt) for k, v in obj.get("tags", {}).items()}
    return stream, fmt, tags


@contextmanager
def unpack(source):
    if source.suffix.lower() != ".ncm":
        yield source
        return
    with tempfile.TemporaryDirectory(prefix="ncm-unpack-") as temp:
        run(["ncmdump", str(source), "-o", temp])
        result = [p for p in Path(temp).rglob("*") if p.is_file()]
        if len(result) != 1:
            raise ValueError("NCM 解包未产生唯一的音频文件")
        yield result[0]


def flac_samples(path):
    # STREAMINFO 的最后 36 个采样计数位。直接读头，避免使用按文件大小估算的时长。
    with path.open("rb") as f:
        header = f.read(10)
        if header[:3] == b"ID3":
            size = 0
            for byte in header[6:10]:
                size = (size << 7) | (byte & 127)
            f.seek(10 + size + (10 if header[5] & 16 else 0))
        else:
            f.seek(0)
        header = f.read(8)
        if len(header) != 8 or header[:4] != b"fLaC" or header[4] & 127 or header[5:] != b"\x00\x00\x22":
            raise ValueError("缺少 FLAC STREAMINFO")
        block = f.read(34)
        if len(block) != 34:
            raise ValueError("FLAC STREAMINFO 不完整")
        count = int.from_bytes(block[13:18], "big") & ((1 << 36) - 1)
        if not count:
            raise ValueError("FLAC 未声明总采样数，无法核实完整性")
        return count


def check_playlist_duration(seconds, expected_ms, tolerance):
    if expected_ms and abs(seconds - expected_ms / 1000) > tolerance:
        raise ValueError(f"歌单时长 {expected_ms / 1000:.3f} 秒，实际 {seconds:.3f} 秒，容差 {tolerance:g} 秒")


def inspect_audio(path, expected_ms=0, tolerance=DEFAULT_DURATION_TOLERANCE):
    stream, fmt, tags = probe(path)
    codec = stream["codec_name"]
    rate = int(stream["sample_rate"])
    frames = run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
                  "-i", str(path), "-map", "0:a:0", "-c:a", "pcm_s16le", "-f", "framecrc", "-"])
    samples = sum(int(line.split(",")[3]) for line in frames.splitlines() if line.startswith("0,"))
    if not samples or rate <= 0:
        raise ValueError("未能解码出有效音频")
    seconds = samples / rate
    if codec == "flac" and fmt["format_name"] == "flac":
        expected = flac_samples(path)
        if samples != expected:
            raise ValueError(f"FLAC 采样数不符：声明 {expected}，实际 {samples}")
    elif stream.get("duration_ts") is not None:
        declared = float(int(stream["duration_ts"]) * Fraction(stream["time_base"]))
        if abs(declared - seconds) > 0.12:
            raise ValueError(f"音轨时长不符：声明 {declared:.3f} 秒，实际 {seconds:.3f} 秒")
    check_playlist_duration(seconds, expected_ms, tolerance)
    return {"codec": codec, "container": fmt["format_name"], "tags": tags, "seconds": seconds}


def convertible(info):
    codec = info["codec"]
    return codec in {"flac", "alac", "ape"} or bool(re.fullmatch(r"pcm_(?:[su](?:8|16|24|32))(?:le|be)?", codec))


def pcm_hash(path):
    stream, _, _ = probe(path)
    audio_hash = run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path), "-map",
                "0:a:0", "-c:a", "pcm_s32le", "-f", "hash", "-hash", "sha256", "-"]).strip()
    channels = stream["channels"]
    layout = stream.get("channel_layout") or {1: "mono", 2: "stereo"}.get(channels)
    return stream["sample_rate"], channels, layout, audio_hash


def same_bytes(a, b):
    if a.stat().st_size != b.stat().st_size:
        return False
    with a.open("rb") as left, b.open("rb") as right:
        while True:
            block = left.read(1024 * 1024)
            if block != right.read(1024 * 1024):
                return False
            if not block:
                return True


def publish(source, info, dest, as_flac, original, original_stamp):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".export-", dir=dest.parent) as temp:
        staged = Path(temp) / dest.name
        if as_flac and info["container"] != "flac":
            run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(source), "-map",
                 "0:a:0", "-map_metadata", "0", "-c:a", "flac", str(staged)])
            if pcm_hash(source) != pcm_hash(staged):
                raise ValueError("转换前后 PCM 采样不一致")
            inspect_audio(staged)
        else:
            shutil.copyfile(source, staged)
            if not same_bytes(source, staged):
                raise ValueError("复制前后字节不一致")
        if signature(original) != original_stamp:
            raise ValueError("处理时源文件发生变化，请重试")
        os.replace(staged, dest)


def suffix(info, candidate):
    return {"mp3": ".mp3", "flac": ".flac", "opus": ".opus", "vorbis": ".ogg",
            "alac": ".m4a", "aac": ".m4a" if "mp4" in info["container"] else ".aac"}.get(
                info["codec"], candidate.suffix.lower())


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()[:10]
