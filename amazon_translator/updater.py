"""
自动更新检查：启动后查 GitHub Releases 最新版本号，与本地 __version__ 比对。

设计原则：
- 只查、不自动下载安装（个人工具，弹浏览器到 release 页让用户自己点，安全可控）
- 任何失败（私有仓 401/404、无网络、超时、限流）都静默返回 None，绝不打扰用户
- 比较用三元组数字（2.8.10 > 2.8.9），不比较字符串（"2.10" < "2.9" 的坑）
"""
from __future__ import annotations
import requests

from . import __version__

REPO = "BAO-Ww/amazon-translator"
RELEASE_URL = f"https://github.com/{REPO}/releases/latest"
_API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"


def check_latest(timeout: float = 6.0) -> str | None:
    """返回最新版本号（如 "2.8.9"）；失败 / 无新版 / 无法判断时返回 None。"""
    tag = _fetch_latest_tag(timeout)
    if not tag:
        return None
    latest = tag[1:] if tag.startswith("v") else tag
    if is_newer(latest, __version__):
        return latest
    return None


def _fetch_latest_tag(timeout: float) -> str | None:
    try:
        r = requests.get(
            _API_URL,
            timeout=timeout,
            headers={"Accept": "application/vnd.github+json"},
        )
        if r.status_code != 200:
            return None  # 私有仓 / 限流 / 无 release：静默
        return str((r.json() or {}).get("tag_name") or "").strip() or None
    except Exception:
        return None


def is_newer(latest: str, current: str) -> bool:
    """三元组数字比较：latest 严格大于 current 才算有更新。解析失败一律 False。"""
    try:
        def _t(s: str):
            return tuple(int(x) for x in s.strip().split("."))
        return _t(latest) > _t(current)
    except Exception:
        return False
