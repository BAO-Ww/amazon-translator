"""
自动更新：查最新版本 + 下载安装包。

支持两种更新源，自动降级：
1. **自建代理源**（推荐，仓库私有时唯一可行）：Cloudflare Worker 等中转服务，
   服务端持有 GitHub PAT，客户端不含任何凭证。配置项 update_source。
2. **GitHub 官方直连**：仓库公开时可用。私有仓匿名访问返回 404，静默跳过。

设计原则：
- 只查、不自动安装（个人工具，弹浏览器/打开文件夹让用户自己点，安全可控）
- 任何失败（私有仓 404、无网络、超时、限流、代理挂了）都静默返回 None，绝不打扰用户
- 比较用三元组数字（2.8.10 > 2.8.9），不比较字符串（"2.10" < "2.9" 的坑）
"""
from __future__ import annotations
import os
import shutil
import tempfile
from typing import Callable, Optional

import requests

from . import __version__

REPO = "BAO-Ww/amazon-translator"
RELEASE_URL = f"https://github.com/{REPO}/releases/latest"
_API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"

# 各平台安装包的后缀（Worker /version 返回的 assets 里按平台给出）
_ASSET_SUFFIX = {
    "win32": ".exe",
    "darwin": ".dmg",
}


def _log(msg: str):
    """写 app.log（失败路径可追溯）。"""
    try:
        from .applog import setup_logger
        setup_logger().info(msg)
    except Exception:
        pass


def _proxy_source() -> str:
    """读取用户配置的自建更新源地址（Worker）。没配返回空串。"""
    try:
        from .config import load_config
        return str(load_config().get("update_source", "") or "").strip().rstrip("/")
    except Exception:
        return ""


def _access_key() -> str:
    """代理的访问密钥（可选）。Worker 里 ACCESS_KEY 设了就必须带。"""
    try:
        from .config import load_config
        return str(load_config().get("update_access_key", "") or "").strip()
    except Exception:
        return ""


# ============================ 版本查询 ============================

def check_latest(timeout: float = 6.0) -> Optional[str]:
    """返回最新版本号（如 "2.8.9"）；失败 / 无新版 / 无法判断时返回 None。

    依次尝试：自建代理源 → GitHub 官方直连。任一成功即返回。
    """
    for tag in _fetch_tags(timeout):
        latest = tag[1:] if tag.startswith("v") else tag
        if is_newer(latest, __version__):
            return latest
        return None
    return None


def _fetch_tags(timeout: float) -> list[str]:
    """按优先级取候选 tag 列表（第一个成功的排前面）。"""
    tags: list[str] = []

    proxy = _proxy_source()
    if proxy:
        t = _fetch_tag_from_proxy(proxy, timeout)
        if t:
            tags.append(t)

    t = _fetch_latest_tag(timeout)
    if t:
        tags.append(t)

    return tags


def _fetch_latest_tag(timeout: float) -> Optional[str]:
    """直连 GitHub API 取 latest tag（公开仓才行；私有仓 404 → None）。"""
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


def _fetch_tag_from_proxy(base: str, timeout: float) -> Optional[str]:
    """从自建代理源取最新 tag。"""
    try:
        r = requests.get(
            f"{base}/version",
            timeout=timeout,
            headers=_proxy_headers(),
        )
        if r.status_code != 200:
            _log(f"代理源返回 HTTP {r.status_code}: {base}")
            return None
        data = r.json() or {}
        tag = str(data.get("tag") or data.get("version") or "").strip()
        if tag and not tag.startswith("v"):
            tag = "v" + tag
        return tag or None
    except Exception as e:
        _log(f"代理源查询失败 {base}: {type(e).__name__}: {e}")
        return None


def _proxy_headers() -> dict:
    """代理请求头（带访问密钥，如果有）。"""
    h = {"Accept": "application/json"}
    key = _access_key()
    if key:
        h["X-Access-Key"] = key
    return h


def is_newer(latest: str, current: str) -> bool:
    """三元组数字比较：latest 严格大于 current 才算有更新。解析失败一律 False。"""
    try:
        def _t(s: str):
            return tuple(int(x) for x in s.strip().split("."))
        return _t(latest) > _t(current)
    except Exception:
        return False


# ============================ 下载安装包 ============================

def _asset_name_for_platform() -> str:
    """当前平台期望的安装包后缀。"""
    return _ASSET_SUFFIX.get(os.name if os.name == "nt" else "sys.platform", ".exe")


def resolve_download_url(timeout: float = 8.0) -> Optional[str]:
    """拿到当前平台安装包的下载地址。

    优先自建代理源（私有仓必需），回退 GitHub 官方直链（公开仓可用）。
    返回 None 表示拿不到。
    """
    proxy = _proxy_source()
    if proxy:
        url = _resolve_url_from_proxy(proxy, timeout)
        if url:
            return url

    # GitHub 官方直链：公开仓时 assets[].browser_download_url 可匿名访问
    try:
        r = requests.get(
            _API_URL,
            timeout=timeout,
            headers={"Accept": "application/vnd.github+json"},
        )
        if r.status_code != 200:
            return None
        data = r.json() or {}
        suffix = _asset_name_for_platform()
        for a in data.get("assets") or []:
            name = str(a.get("name") or "")
            if name.lower().endswith(suffix.lower()):
                url = str(a.get("browser_download_url") or "").strip()
                if url:
                    return url
    except Exception as e:
        _log(f"直连 GitHub 取下载地址失败: {type(e).__name__}: {e}")
    return None


def _resolve_url_from_proxy(base: str, timeout: float) -> Optional[str]:
    """从代理源取当前平台安装包的下载地址。"""
    try:
        r = requests.get(
            f"{base}/version",
            timeout=timeout,
            headers=_proxy_headers(),
        )
        if r.status_code != 200:
            return None
        data = r.json() or {}
        assets = data.get("assets") or {}
        platform = "windows" if os.name == "nt" else "macos"
        info = assets.get(platform) or {}
        name = str(info.get("name") or "").strip()
        if not name:
            # 没按平台给就按后缀兜底
            suffix = _asset_name_for_platform()
            for v in assets.values():
                if str((v or {}).get("name", "")).lower().endswith(suffix.lower()):
                    name = str(v["name"])
                    break
        if not name:
            return None
        key = _access_key()
        url = f"{base}/download?asset={requests.utils.quote(name)}"
        if key:
            url += f"&key={requests.utils.quote(key)}"
        return url
    except Exception as e:
        _log(f"代理源取下载地址失败: {type(e).__name__}: {e}")
        return None


def download_update(
    dest_dir: Optional[str] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    timeout: float = 20.0,
    version: Optional[str] = None,
) -> Optional[str]:
    """下载最新安装包到指定目录，返回落地文件路径；失败返回 None。

    - progress(downloaded_bytes, total_bytes) 用于 UI 进度条
    - 落地文件名带目标版本号：AmazonTranslator-<新版本>-new.exe
    - 先写 .part 临时文件，下完再改名，避免半截文件被当成完整包
    """
    url = resolve_download_url(timeout=timeout)
    if not url:
        _log("无法解析下载地址（代理源与 GitHub 直连均失败）")
        return None

    if dest_dir:
        os.makedirs(dest_dir, exist_ok=True)
    else:
        dest_dir = os.path.join(os.path.expanduser("~"), "Downloads")

    # 版本号：优先用传入的（最新版本），否则用当前版本（一般是没查到新版的情况）
    ver = (version or "").strip() or __version__
    suffix = _asset_name_for_platform()
    final_path = os.path.join(dest_dir, f"AmazonTranslator-{ver}-new{suffix}")
    part_path = final_path + ".part"

    try:
        with requests.get(url, stream=True, timeout=timeout) as r:
            if r.status_code != 200:
                _log(f"下载返回 HTTP {r.status_code}: {url[:120]}")
                return None
            total = int(r.headers.get("Content-Length") or 0)
            got = 0
            with open(part_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    f.write(chunk)
                    got += len(chunk)
                    if progress:
                        try:
                            progress(got, total)
                        except Exception:
                            pass
        os.replace(part_path, final_path)
        _log(f"安装包已下载: {final_path}（{got} 字节）")
        return final_path
    except Exception as e:
        _log(f"下载失败: {type(e).__name__}: {e}")
        try:
            if os.path.exists(part_path):
                os.remove(part_path)
        except Exception:
            pass
        return None


def open_in_file_manager(path: str):
    """打开所在文件夹并选中文件（Windows 资源管理器 / macOS 访达）。"""
    try:
        if os.name == "nt":
            subprocess_dir = os.path.dirname(path)
            os.startfile(subprocess_dir)  # type: ignore[attr-defined]
        else:
            os.system(f'open -R "{path}"')
    except Exception as e:
        _log(f"打开文件夹失败: {type(e).__name__}: {e}")
