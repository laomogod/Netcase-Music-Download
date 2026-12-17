"""运行清单中的路径、诊断和电子表格文本。"""
from __future__ import annotations

import re
import tempfile
import unicodedata
from pathlib import Path


def csv_text(value: str) -> str:
    # 使用可见的纯文本前缀，避免 Excel 去掉引号或转义后将字段识别成公式。
    normalized = unicodedata.normalize("NFKC", value)
    if normalized.startswith(("\t", "\r", "\n")) or normalized.lstrip("\ufeff \t\r\n").startswith(("=", "+", "-", "@")):
        return f"文本：{value}"
    return value


def relative_path(path: Path, roots: dict[Path, str]) -> str:
    for root, label in roots.items():
        if path.is_relative_to(root):
            return str(Path(label) / path.relative_to(root))
    return "目录外文件"


def diagnostic(message: str, roots: dict[Path, str]) -> str:
    replacements = {
        Path.home(): "用户目录",
        Path(tempfile.gettempdir()): "临时目录",
        Path(tempfile.gettempdir()).resolve(): "临时目录",
        **roots,
    }
    for root, label in sorted(replacements.items(), key=lambda entry: -len(str(entry[0]))):
        message = re.sub(re.escape(str(root)) + r"""(?=$|[/\s'":,，；：])""", lambda _: label, message)
    return re.sub(r"https?://\S+", "网络地址", message, flags=re.IGNORECASE)
