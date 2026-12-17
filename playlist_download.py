"""按歌单曲目 ID 核对下载，只有通过校验的文件才能离开暂存目录。"""
from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode, urlparse, parse_qs
from urllib.request import Request, urlopen

from audio_files import check_playlist_duration, component, files, inspect_audio, probe, run, signature, unpack

TRACK_FOLDER = "网易云歌曲"


def api(path, **query):
    url = "https://music.163.com" + path + "?" + urlencode(query)
    req = Request(url, headers={"Referer": "https://music.163.com/", "User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=25) as response:
        data = json.load(response)
    if data.get("code") != 200:
        raise ValueError(f"网易云曲目接口返回 {data.get('code')}")
    return data


def playlist_id(target):
    if target.isascii() and target.isdigit():
        return target
    url = urlparse(target.replace("/#/", "/"))
    ids = parse_qs(url.query).get("id", [])
    if url.hostname == "music.163.com" and "playlist" in url.path and ids and ids[0].isdigit():
        return ids[0]
    # ncrust-core 负责解析其支持的网易云分享短链。
    info = run(["ncrust-core", "info", target])
    match = re.search(r"^\s*ID\s*[:：]\s*(\d+)\s*$", info, re.M)
    if "歌单信息" not in info or not match:
        raise ValueError("无法解析歌单 ID")
    return match[1]


def tracks(target):
    pid = playlist_id(target)
    playlist = api("/api/v6/playlist/detail", id=pid, n=1000, s=0).get("playlist")
    if not playlist or not isinstance(playlist.get("trackIds"), list):
        raise ValueError("无法读取完整歌单曲目，请确认歌单可访问")
    ids = [int(item["id"]) for item in playlist["trackIds"]]
    if len(ids) != int(playlist["trackCount"]) or len(set(ids)) != len(ids):
        raise ValueError(f"歌单声明 {playlist['trackCount']} 首，取得 {len(set(ids))} 个独立曲目 ID")
    details = {int(t["id"]): t for t in playlist.get("tracks", [])}
    missing = [i for i in ids if i not in details]
    for start in range(0, len(missing), 100):
        batch = missing[start:start + 100]
        try:
            extra = api("/api/song/detail", ids=json.dumps(batch))["songs"]
        except (OSError, ValueError, KeyError):
            continue  # 仍逐首报告未返回详情的 ID。
        details.update({int(t["id"]): t for t in extra})
    result = []
    for tid in ids:
        t = details.get(tid, {})
        artists = [a["name"] for a in (t.get("ar") or t.get("artists") or [])]
        result.append({"id": str(tid), "name": t.get("name") or f"曲目 ID {tid}（歌名未返回）",
                       "artists": artists, "album": (t.get("al") or t.get("album") or {}).get("name", ""),
                       "ms": t.get("dt") or t.get("duration") or 0})
    return result


def norm(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def legacy_index(paths, songs):
    # 旧版文件通常没有 ID。仅认唯一的曲名与歌手组合，避免混入同名曲。
    titles, stems = defaultdict(set), defaultdict(set)
    by_id = {s["id"]: s for s in songs}
    for song in songs:
        titles[norm(song["name"])].add(song["id"])
        for artist in [*song["artists"], ", ".join(song["artists"]), "、".join(song["artists"])]:
            if artist:
                for name in (artist + " - " + song["name"], song["name"] + " - " + artist):
                    stems[norm(component(name))].add(song["id"])
    result = defaultdict(list)
    for path in paths:
        stem = norm(path.stem)
        if stem in by_id:
            matches = {stem}
        else:
            matches = stems.get(stem, set())
            if len(matches) != 1:
                try:
                    _, _, tags = probe(path)
                except (OSError, ValueError, KeyError):
                    tags = {}
                matches = {i for i in titles.get(norm(tags.get("title", "")), ())
                           if norm(tags.get("artist", "")) in {norm(a) for a in by_id[i]["artists"]}
                           and (not tags.get("album") or norm(tags["album"]) == norm(by_id[i]["album"]))}
        if len(matches) == 1:
            result[next(iter(matches))].append(path)
    return result


def checked(path, song, cache, tolerance, source):
    key = str(path.relative_to(source))
    stamp = signature(path)
    saved = cache.get(key, {})
    if saved.get("stamp") == stamp and saved.get("ms") == song["ms"] and saved.get("track") == song["id"]:
        check_playlist_duration(saved["seconds"], song["ms"], tolerance)
        return {"seconds": saved["seconds"]}, stamp
    with unpack(path) as audio:
        info = inspect_audio(audio, song["ms"], tolerance)
    if signature(path) != stamp:
        raise ValueError("校验期间下载文件有变化")
    return info, stamp


def obtain(song, source, existing, cache, tolerance):
    if not song["ms"]:
        raise ValueError("缺少官方时长，无法确认下载完整")
    folder = source / TRACK_FOLDER / song["id"]
    candidates = list(files(folder)) + existing
    errors = []
    for path in sorted(candidates, key=lambda p: p.suffix.lower() not in (".flac", ".ncm", ".wav")):
        try:
            info, stamp = checked(path, song, cache, tolerance, source)
            return path, info, stamp, "复用下载", [p for p in candidates if p != path]
        except (OSError, ValueError, KeyError) as exc:
            errors.append(f"{path.name}：{exc}")
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder, prefix=".download-") as temp:
        try:
            run(["ncrust-core", "download", song["id"], "-q", "lossless", "-o", temp])
            found = list(files(Path(temp)))
            if len(found) != 1:
                raise ValueError(f"下载器产出 {len(found)} 个音频文件")
            downloaded = found[0]
            info, _ = checked(downloaded, song, {}, tolerance, source)
            target = folder / downloaded.name
            os.replace(downloaded, target)
            return target, info, signature(target), "已下载", [p for p in candidates if p != target]
        except (OSError, ValueError) as exc:
            raise ValueError("；".join([*errors, f"补下载失败：{exc}"])) from exc


def download_all(songs, source, cache, concurrency, tolerance):
    managed = source / TRACK_FOLDER
    legacy = legacy_index((p for p in files(source) if managed not in p.parents), songs)
    def worker(song):
        try:
            path, info, stamp, status, alternatives = obtain(song, source, legacy[song["id"]], cache, tolerance)
            return song, path, info, stamp, status, alternatives
        except (OSError, ValueError, KeyError) as exc:
            return song, None, None, None, str(exc), []
    pool = ThreadPoolExecutor(max_workers=concurrency)
    try:
        yield from pool.map(worker, songs)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
