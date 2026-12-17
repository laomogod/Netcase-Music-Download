# Netcase-Music-Download
用自己的账号下载歌单无损歌曲，转flac格式、下载歌词、整合到flac文件，适配Apple music，支持将flac转alac格式

先用 `ncm-flac-export.py` 下载歌单或处理本地歌曲，将音频和同名 LRC 分开保存。用 `FLAC歌词内嵌/embed_lyrics.py` 把时间轴歌词写入 FLAC 副本的 `LYRICS` 标签。需要 ALAC 时，再用 `flac-to-alac.py` 生成 `.m4a` 文件。

- **导出时**优先生成 FLAC。只有 MP3 等有损音源时保留原格式，脚本也会返回退出码 1。逐首结果见音频目录下的 `运行清单/`。
- **内嵌时**按相同的子目录和主文件名配对，例如 `音频/许嵩 - 燕归巢.flac` 对应 `歌词/许嵩 - 燕归巢.lrc`。只处理 FLAC，保留原曲和外置歌词。
- **转 ALAC 时**逐首核对转换前后的 PCM 采样和内嵌歌词，校验通过后才发布文件。遇到同名目标文件时跳过并报告，退出码为 1。

## 运行环境

下载、导出及转 ALAC 需要 Python 3.10+、FFmpeg 和 ffprobe。下载歌单另需 `ncrust-core`，解包 NCM 另需 `ncmdump`。单独内嵌歌词只需 Python 3.9+。

## 如何运行

### 在 Mac 上双击运行

1. 打开本目录的 `右键打开运行.command`，选择「下载歌单并导出」或「处理本地文件」。按提示依次选择下载目录、音频目录、歌词目录。首次下载或登录过期时选「扫码登录」。
2. 如需内嵌歌词，打开 `FLAC歌词内嵌/右键打开运行.command`，依次选择音频目录、歌词目录和内嵌副本目录。

各目录请分开存放，避免互相包含。使用旧版混放目录做内嵌时，前两次选择同一个目录即可。

### 命令行参数

| 参数 | 用法 |
| --- | --- |
| 导出脚本的两个位置参数 | 依次为原始下载目录、音频导出目录 |
| `--playlist` | 歌单 ID 或链接，链接用引号包裹。省略时只处理本地歌曲 |
| `--login` | 与 `--playlist` 一起使用，扫码登录，无需填写账号密码。已有登录时省略，也可单独执行 `ncrust-core login` |
| `--concurrency` | 并发下载数，默认 3，可选 1～10 |
| `--duration-tolerance` | 歌单标注时长与实际时长的最大允许差值，默认 5 秒，可设为 0 或正数 |
| 内嵌脚本的两个位置参数 | 依次为音频目录、内嵌副本目录。省略后者时，在音频目录旁创建「音频目录名_内嵌歌词」 |
| `--lyrics-dir` | 导出时指定 LRC 保存目录，默认在音频目录旁创建「音频目录名_歌词」。内嵌时指定 LRC 读取目录，默认从音频目录读取 |
| `-h` 或 `--help` | 查看当前脚本的完整参数说明 |

### 终端示例

在终端进入工具目录后设置路径。下载歌单时，把 `playlist` 的值换成实际歌单 ID 或链接。

```bash
base="$HOME/Music/网易云歌单"
audio="$base/flac导出_分目录/音频"
lyrics="$base/flac导出_分目录/歌词"
playlist="替换为歌单ID或链接"
```

**首次扫码登录并下载导出**

```bash
python3 ncm-flac-export.py "$base/download" "$audio" --lyrics-dir "$lyrics" \
  --playlist "$playlist" --login --concurrency 3 --duration-tolerance 5
```

**使用已有登录下载或中断后接续**

```bash
python3 ncm-flac-export.py "$base/download" "$audio" --lyrics-dir "$lyrics" --playlist "$playlist"
```

**只导出本地已有歌曲**

```bash
python3 ncm-flac-export.py "$base/download" "$audio" --lyrics-dir "$lyrics"
```

**将已导出的歌词内嵌到 FLAC 副本**

```bash
python3 FLAC歌词内嵌/embed_lyrics.py "$audio" "$base/flac导出_内嵌歌词" --lyrics-dir "$lyrics"
```

**将带内嵌歌词的 FLAC 批量转为 ALAC**

```bash
python3 flac-to-alac.py "$base/flac导出_内嵌歌词" "$base/ALAC"
```

第一个参数也可以是单个 FLAC 文件。批量处理会保留相对目录结构。输出目录使用支持硬链接的本地文件系统，例如 macOS 的 APFS。
