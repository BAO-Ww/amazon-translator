"""
自动更新：查最新版本 + 下载安装包 + 静默安装升级。

支持两种更新源，自动降级：
1. **自建代理源**（推荐，仓库私有时唯一可行）：Cloudflare Worker 等中转服务，
   服务端持有 GitHub PAT，客户端不含任何凭证。配置项 update_source。
2. **GitHub 官方直连**：仓库公开时可用。私有仓匿名访问返回 404，静默跳过。

Windows 上装的是 Inno Setup 打的安装包（AmazonTranslator-Setup-<版本>.exe），
所以更新链是「下载 Setup → SHA-256 校验 → 杀旧实例 → 静默安装 → 拉起新版」，
不是「下载个 exe 放那让你自己点」。macOS 沿用 dmg：下载后打开所在文件夹，
由用户拖进「应用程序」（dmg 覆盖 .app 无法可靠自动化，强行做反而容易坏）。

设计原则：
- 任何失败（私有仓 404、无网络、超时、限流、代理挂了）都静默返回 None，绝不打扰用户
- 比较用三元组数字（2.8.10 > 2.8.9），不比较字符串（"2.10" < "2.9" 的坑）
- 安装包下载完必须过 SHA-256：GitHub API 的 assets[].digest 直接给 sha256，
  校验不通过就删包不装（更新链任一环被篡改，装包前就拦下）
"""
from __future__ import annotations
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Callable, Optional

import requests

from . import __version__

REPO = "BAO-Ww/amazon-translator"
RELEASE_URL = f"https://github.com/{REPO}/releases/latest"
_API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"

# 安装后的程序路径（Inno Setup 的 DefaultDirName，per-user 安装）
_WIN_INSTALL_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or "", "Programs", "AmazonTranslator"
)
_WIN_EXE_NAME = "AmazonTranslator.exe"
# 进程名（不含版本号 —— Inno Setup 用 DestName 固定成这个名字）
_WIN_PROCESS_NAME = "AmazonTranslator.exe"


def _log(msg: str):
    """写 app.log（失败路径可追溯）。"""
    try:
        from .applog import setup_logger
        setup_logger().info(msg)
    except Exception:
        pass


def _proxy_source() -> str:
    """更新源地址：用户配置优先，否则用内置默认代理（config.get_update_source）。

    默认值是硬编码的自建 Worker —— 仓库转私有后 GitHub 直连会静默失效，
    而同事装上后不可能知道要去设置里手填。默认有值 = 开箱即用。
    """
    try:
        from .config import get_update_source
        return (get_update_source() or "").strip().rstrip("/")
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

    依次尝试：自建代理源 → GitHub 官方直连。
    ⚠ 不要在第一个源就 return None：代理源可能是缓存/受限（返回旧版本），
      而 GitHub 直连才是最新的 —— 那样会漏报更新。改成"任一源有新版就报"。
    """
    newest = None
    for tag in _fetch_tags(timeout):
        latest = tag[1:] if tag.startswith("v") else tag
        if not is_newer(latest, __version__):
            continue
        if newest is None or is_newer(latest, newest):
            newest = latest
    return newest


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


def _has_platform_asset(assets) -> bool:
    """v2.12.45：响应里是否已有当前平台可安装资产。

    双平台 CI 并行，tag 可能先于某一平台构建完成出现（实测 v2.12.44 macOS
    runner 排队时 Release 只有 Windows exe）。此时若报新版本，Mac 客户端会
    误下 Windows 安装包且无法自动安装。故两个取版本源都必须先确认当前平台
    资产就绪，否则当作该源暂无更新。

    兼容代理源 assets 字典（windows/macos）与 GitHub API assets 列表。
    """
    if os.name == "nt":
        ext, plat_keys = ".exe", ("windows", "win")
    else:
        ext, plat_keys = ".dmg", ("macos", "mac")

    if isinstance(assets, dict):
        for k in plat_keys:
            info = assets.get(k)
            if isinstance(info, dict) and str(info.get("name") or "").lower().endswith(ext):
                return True
            if isinstance(info, str) and info.lower().endswith(ext):
                return True
        return False
    if isinstance(assets, list):
        for a in assets:
            name = str((a or {}).get("name") if isinstance(a, dict) else (a or "")).lower()
            if name.endswith(ext):
                if os.name == "nt" or "mac" in name:
                    return True
        return False
    return False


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
        data = r.json() or {}
        # v2.12.45：tag 可能早于当前平台资产出现，未就绪时不报新版
        if not _has_platform_asset(data.get("assets")):
            return None
        return str(data.get("tag_name") or "").strip() or None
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
        # v2.12.45：只报当前平台资产已就绪的 tag，避免 Mac 白下 Windows exe
        if not _has_platform_asset(data.get("assets")):
            return None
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


# ============================ 安装包选包 ============================

def _asset_kind(name: str) -> str:
    """按文件名判断资产类型。

    Windows:
      - AmazonTranslator-Setup-2.9.0.exe → "installer"（Inno Setup 安装包，可静默安装）
      - AmazonTranslator-v2.9.0.exe       → "portable"（裸 exe，只能手动替换）
    macOS:
      - *.dmg → "dmg"
    """
    low = name.lower()
    if low.endswith(".dmg"):
        return "dmg"
    if low.endswith(".exe"):
        if "-setup-" in low:
            return "installer"
        return "portable"
    return "other"


def _pick_windows_asset(assets: list[dict]) -> Optional[dict]:
    """Windows 选包：优先安装包（能静默升级），回退裸 exe。"""
    exes = [a for a in assets if str(a.get("name") or "").lower().endswith(".exe")]
    if not exes:
        return None
    for a in exes:
        if _asset_kind(str(a.get("name") or "")) == "installer":
            return a
    return exes[0]


def resolve_asset(timeout: float = 8.0) -> Optional[dict]:
    """拿到当前平台该下载哪个安装包。

    返回 {"name","url","size","sha256","kind"}；拿不到返回 None。
    优先自建代理源（私有仓必需），回退 GitHub 官方直连（公开仓可用）。
    """
    proxy = _proxy_source()
    if proxy:
        a = _resolve_asset_from_proxy(proxy, timeout)
        if a:
            return a

    # GitHub 官方直连：公开仓时 assets[].browser_download_url 可匿名访问
    try:
        r = requests.get(
            _API_URL,
            timeout=timeout,
            headers={"Accept": "application/vnd.github+json"},
        )
        if r.status_code != 200:
            return None
        data = r.json() or {}
        assets = list(data.get("assets") or [])
        if os.name == "nt":
            a = _pick_windows_asset(assets)
        else:
            a = next(
                (x for x in assets
                 if _asset_kind(str(x.get("name") or "")) == "dmg"),
                None,
            )
        if not a:
            return None
        url = str(a.get("browser_download_url") or "").strip()
        if not url:
            return None
        return _asset_info(a["name"], url, a.get("size"), a.get("digest"))
    except Exception as e:
        _log(f"直连 GitHub 取下载地址失败: {type(e).__name__}: {e}")
    return None


def _resolve_asset_from_proxy(base: str, timeout: float) -> Optional[dict]:
    """从代理源取当前平台安装包信息（含 sha256）。"""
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
        # v2.12.45：绝不跨平台按后缀兜底 —— 当前平台没资产就返回 None
        if not name:
            return None
        key = _access_key()
        # 用 platform+version 锁定版本，而不是 asset=文件名：
        # /version 和 /download 之间若恰好发了新 release，旧 asset 名会 404
        # （竞态窗口）。Worker 支持 download?platform=...&version=...，
        # version 就取这次 /version 响应里的版本号 → 查和下必然同一个 release。
        ver = str(data.get("version") or "").strip()
        if not ver:
            ver = str(data.get("tag") or "").strip().lstrip("v")
        plat = "win" if os.name == "nt" else "mac"
        if ver:
            url = f"{base}/download?platform={plat}&version={requests.utils.quote(ver)}"
        else:
            # 极旧 Worker 不回 version 字段时退回旧协议
            url = f"{base}/download?asset={requests.utils.quote(name)}"
        if key:
            url += f"&key={requests.utils.quote(key)}"
        return _asset_info(name, url, info.get("size"), info.get("digest"))
    except Exception as e:
        _log(f"代理源取下载地址失败: {type(e).__name__}: {e}")
        return None


def _asset_info(name: str, url: str, size, digest) -> dict:
    """组装资产信息。digest 形如 "sha256:abcd…" → 只留十六进制部分。"""
    sha = ""
    d = str(digest or "").strip().lower()
    if d.startswith("sha256:"):
        sha = d[7:].strip()
    elif len(d) == 64 and all(c in "0123456789abcdef" for c in d):
        sha = d
    try:
        size_int = int(size or 0)
    except Exception:
        size_int = 0
    return {
        "name": name,
        "url": url,
        "size": size_int,
        "sha256": sha,
        "kind": _asset_kind(name),
    }


# ============================ 下载安装包 ============================

# v2.12.37：GitHub 加速镜像（Range 206 实测可用；SHA-256 校验兜底保证安全）
_RANGE_MIRRORS = ("https://ghfast.top/", "https://gh-proxy.com/",
                  "https://ghproxy.net/")


def _probe_total(url: str, timeout: float = 6.0) -> int:
    """Range 探测：源支持 206 → 返回文件总大小；不支持/不可达 → 0。"""
    try:
        r = requests.get(url, headers={"Range": "bytes=0-0"},
                         timeout=(5, timeout), stream=True)
        r.close()
        if r.status_code != 206:
            return 0
        cr = r.headers.get("Content-Range") or ""
        m = re.search(r"/(\d+)\s*$", cr)
        if m:
            return int(m.group(1))
        return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return 0


def _parallel_download(url: str, part_path: str, total: int,
                       progress=None, workers: int = 6,
                       timeout=(10, 30)) -> tuple[bool, int, int]:
    """Range 206 并发分块下载（6 线程）。任一分块失败 → 整体失败走兜底。"""
    import concurrent.futures as cf
    import threading
    if total <= 0:
        return False, 0, 0
    bounds = [(total * i // workers, total * (i + 1) // workers - 1)
              for i in range(workers)]
    state = {"got": 0, "lock": threading.Lock()}

    def fetch_seg(bound):
        s, e = bound
        want = e - s + 1
        for attempt in range(3):
            buf = bytearray()
            try:
                with requests.get(url, headers={"Range": f"bytes={s}-{e}"},
                                  stream=True, timeout=timeout) as r:
                    if r.status_code != 206:
                        time.sleep(1.0)
                        continue
                    for chunk in r.iter_content(256 * 1024):
                        if chunk:
                            buf.extend(chunk)
                            with state["lock"]:
                                state["got"] += len(chunk)
                                if progress:
                                    try:
                                        progress(state["got"], total)
                                    except Exception:
                                        pass
                if len(buf) == want:
                    return bytes(buf)
            except Exception:
                time.sleep(1.5 * (attempt + 1))
        return None

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        parts = list(ex.map(fetch_seg, bounds))
    if any(p is None for p in parts):
        return False, 0, total
    with open(part_path, "wb") as f:
        for p in parts:
            f.write(p)
    return True, total, total


def _single_stream_download(url: str, part_path: str, progress=None,
                            timeout: float = 20.0, stall: float = 20.0,
                            attempts: int = 3) -> tuple[bool, int, int]:
    """单线程兜底（服务器不支持 Range 时）。卡死看门狗：stall 秒无新字节断线重来。"""
    for attempt in range(attempts):
        got = 0
        last_t = time.time()
        try:
            with requests.get(url, stream=True, timeout=timeout) as r:
                if r.status_code != 200:
                    _log(f"下载返回 HTTP {r.status_code}: {url[:120]}")
                    return False, 0, 0
                total = int(r.headers.get("Content-Length") or 0)
                with open(part_path, "wb") as f:
                    for chunk in r.iter_content(64 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        got += len(chunk)
                        now = time.time()
                        if now - last_t > stall:
                            raise TimeoutError(
                                f"下载卡死（{stall:.0f}s 无新字节 @{got}）")
                        last_t = now
                        if progress:
                            try:
                                progress(got, total)
                            except Exception:
                                pass
                if total and got != total:
                    raise IOError(f"长度不齐 {got}/{total}")
                return True, got, total
        except Exception as e:
            _log(f"下载尝试 {attempt + 1}/{attempts} 失败: "
                 f"{type(e).__name__}: {str(e)[:80]}")
            time.sleep(1.5 * (attempt + 1))
    return False, 0, 0


def download_update(
    dest_dir: Optional[str] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    timeout: float = 20.0,
    version: Optional[str] = None,
) -> Optional[dict]:
    """下载最新安装包，返回资产信息（含落地路径）；失败返回 None。

    - progress(downloaded_bytes, total_bytes) 用于 UI 进度条
    - 落地文件名带目标版本号：AmazonTranslator-Setup-<新版本>.exe
    - 先写 .part 临时文件，下完再改名，避免半截文件被当成完整包
    - 下载完立刻做 SHA-256 校验（期望值来自 GitHub assets[].digest），不过就删包
    - v2.12.37：三级提速策略 ——
      ① GitHub 加速镜像（Range 206）→ 6 线程分块并发（实测 3~6 倍速）
      ② 代理源若支持 Range → 同样分块并发
      ③ 兜底：代理源单线程 + 卡死看门狗（20s 无新字节断线重来 ×3）
      SHA-256 校验兜底保证任何来源的文件完整性。
    """
    t_dl = time.time()
    asset = resolve_asset(timeout=timeout)
    if not asset:
        _log("无法解析下载地址（代理源与 GitHub 直连均失败）")
        return None

    if dest_dir:
        os.makedirs(dest_dir, exist_ok=True)
    else:
        dest_dir = os.path.join(os.path.expanduser("~"), "Downloads")

    # 版本号：优先用传入的（最新版本），否则用当前版本（一般是没查到新版的情况）
    ver = (version or "").strip() or __version__
    suffix = ".dmg" if asset["kind"] == "dmg" else ".exe"
    stem = os.path.splitext(asset["name"])[0] or f"AmazonTranslator-{ver}"
    final_path = os.path.join(dest_dir, f"{stem}{suffix}")
    part_path = final_path + ".part"

    # ---- v2.12.37 三级下载策略 ----
    gh_url = f"https://github.com/{REPO}/releases/download/v{ver}/{asset['name']}"
    ok = got = total = 0
    strategy = ""

    # ① 镜像 6 线程分块（Range 206 才启用）
    for base in _RANGE_MIRRORS:
        total = _probe_total(base + gh_url)
        if not total:
            continue
        ok, got, total = _parallel_download(base + gh_url, part_path, total,
                                            progress)
        if ok:
            strategy = f"镜像6线程({base.split('/')[2]})"
            break
        _log(f"镜像 {base.split('/')[2]} 分块下载失败，换下一个源")

    # ② 代理源 Range 探测（当前不支持则自动跳过；服务端未来支持即自动提速）
    if not ok:
        total = _probe_total(asset["url"])
        if total:
            ok, got, total = _parallel_download(asset["url"], part_path, total,
                                                progress)
            if ok:
                strategy = "代理源分块"

    # ③ 单线程兜底 + 卡死看门狗
    if not ok:
        ok, got, total = _single_stream_download(asset["url"], part_path,
                                                 progress, timeout)
        if ok:
            strategy = "单线程"

    if not ok:
        _log(f"新版本下载失败（全部策略用尽）: {asset['url'][:120]}")
        try:
            if os.path.exists(part_path):
                os.remove(part_path)
        except Exception:
            pass
        return None

    try:
        os.replace(part_path, final_path)
        _log(f"安装包已下载: {final_path}（{got} 字节，{strategy}，"
             f"耗时 {time.time() - t_dl:.0f}s）")
    except Exception as e:
        _log(f"下载落地失败: {type(e).__name__}: {e}")
        return None

    # SHA-256 校验：期望值来自 GitHub assets[].digest，校验不过绝不安装
    expected = asset.get("sha256") or ""
    if expected:
        if not verify_sha256(final_path, expected):
            _log("安装包 SHA-256 校验失败，已删除不安装")
            try:
                os.remove(final_path)
            except Exception:
                pass
            return None
        _log("安装包 SHA-256 校验通过")

    asset = dict(asset)
    asset["path"] = final_path
    asset["version"] = ver
    return asset


def verify_sha256(path: str, expected: str) -> bool:
    """校验文件 SHA-256。expected 为空（云端没给校验值）时一律放行。"""
    expected = (expected or "").strip().lower()
    if not expected:
        return True
    try:
        h = hashlib.sha256()
        with io.open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        got = h.hexdigest()
        if got != expected:
            _log(f"SHA-256 不匹配: want={expected[:16]}… got={got[:16]}…")
            return False
        return True
    except Exception as e:
        _log(f"SHA-256 校验异常: {type(e).__name__}: {e}")
        return False


# ============================ 安装 / 升级 ============================

def is_installed_instance() -> bool:
    """当前运行的 exe 是否是「安装版」（装在 %LOCALAPPDATA%\\Programs 下）。

    便携版（用户自己把 exe 放别处）返回 False —— 那种情况不自动静默安装，
    避免把用户的程序"搬家"到程序目录，只提示手动运行安装包。
    """
    if os.name != "nt":
        return False
    try:
        exe = os.path.abspath(sys.executable)  # type: ignore[name-defined]
        base = os.path.abspath(_WIN_INSTALL_DIR)
        return os.path.dirname(exe).lower() == base.lower()
    except Exception:
        return False


# --------------------------- macOS 自动升级 ---------------------------

def _mac_app_bundle() -> str:
    """当前运行中的 .app 包路径；不在 macOS / 不在 .app 里 / 位置不可写返回空串。

    PyInstaller onedir 的 macOS 产物：sys.executable =
    <X>.app/Contents/MacOS/<bin>，往上三级就是 .app 包。
    从 DMG 卷（/Volumes，只读）里直接运行时不支持自动覆盖。
    """
    if sys.platform != "darwin":
        return ""
    try:
        exe = os.path.abspath(sys.executable)
        parts = exe.split(os.sep)
        for i in range(len(parts) - 1, -1, -1):
            if parts[i].endswith(".app"):
                bundle = os.sep.join(parts[:i + 1])
                parent = os.path.dirname(bundle)
                if bundle.startswith("/Volumes/") or not os.access(parent, os.W_OK):
                    return ""
                return bundle
    except Exception:
        pass
    return ""


def mac_auto_update_possible() -> bool:
    """macOS 当前形态是否支持下载后自动升级（dmg 覆盖本 .app 并重启）。"""
    return sys.platform == "darwin" and bool(_mac_app_bundle())


def _build_mac_update_sh(dmg_path: str, app_path: str, tmp: str) -> list[str]:
    """生成 macOS 升级帮助脚本（纯函数，便于单测）。

    顺序：等 2 秒（本进程退出）→ 挂载 dmg（只读）→ ditto 覆盖 .app
    → 清 xattr（Gatekeeper 兜底）→ 卸载 → 重启新版。
    全程写日志，失败可追溯。
    """
    import shlex
    logf = os.path.join(tmp, "AmazonTranslator-Update-mac.log")
    q = lambda p: shlex.quote(p)
    return [
        "#!/bin/bash",
        f"echo \"[$(date)] mac update start\" > {q(logf)}",
        "sleep 2",
        f"MNT=$(hdiutil attach -nobrowse -readonly {q(dmg_path)} "
        f"| awk '$NF ~ /^\\/Volumes\\// {{print $NF}}' | tail -1) >> {q(logf)} 2>&1",
        f'if [ -z "$MNT" ]; then echo "mount failed" >> {q(logf)}; exit 1; fi',
        f'APP_NAME=$(basename {q(app_path)})',
        f'ditto "$MNT/$APP_NAME" {q(app_path)} >> {q(logf)} 2>&1 || '
        f'{{ echo "ditto failed" >> {q(logf)}; hdiutil detach "$MNT" -quiet; exit 1; }}',
        f'xattr -cr {q(app_path)} >> {q(logf)} 2>&1',
        f'hdiutil detach "$MNT" -quiet >> {q(logf)} 2>&1',
        f'open {q(app_path)} >> {q(logf)} 2>&1',
        f'echo "[$(date)] mac update done" >> {q(logf)}',
    ]


def _launch_mac_install(dmg_path: str) -> bool:
    """起一个脱离本进程的 bash 帮助进程：挂载 dmg → 覆盖 .app → 重启新版。

    本进程随后 os._exit(0) 让位（脚本先 sleep 2 等本进程完全退出再动文件）。
    """
    if sys.platform != "darwin":
        return False
    bundle = _mac_app_bundle()
    if not bundle:
        return False
    tmp = tempfile.gettempdir()
    sh_path = os.path.join(tmp, "at_update_mac.sh")
    lines = _build_mac_update_sh(dmg_path, bundle, tmp)
    try:
        with io.open(sh_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(sh_path, 0o755)
    except Exception as e:
        _log(f"写 mac 升级脚本失败: {type(e).__name__}: {e}")
        return False

    try:
        clean_env = {
            k: v for k, v in os.environ.items()
            if not (k.startswith("_PYI") or k == "_MEIPASS2")
        }
        subprocess.Popen(
            ["/bin/bash", sh_path],
            start_new_session=True,
            env=clean_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        _log(f"启动 mac 升级帮助进程失败: {type(e).__name__}: {e}")
        return False

    _log("mac 升级帮助进程已启动，软件即将关闭并覆盖安装新版")
    time.sleep(1.5)
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)
    except Exception:
        pass
    return True


def install_update(asset: dict) -> bool:
    """把下载好的安装包装上。

    Windows 安装版：写一个独立 .cmd 帮助进程 → 杀旧实例 → 静默安装 → 拉起新版。
    macOS dmg：写一个独立 .sh 帮助进程 → 挂载 dmg → ditto 覆盖本 .app → 重启新版。
    本进程随后 os._exit 让位（安装器要覆盖本程序，文件被占用会失败）。
    返回 False 表示无法自动安装，调用方应改为提示用户手动运行。
    """
    path = str(asset.get("path") or "")
    if not path or not os.path.exists(path):
        return False
    if os.name == "nt":
        if asset.get("kind") != "installer":
            # 裸 exe 装不了（不是安装包），交给用户手动处理
            return False
        return _launch_silent_install(path)
    if sys.platform == "darwin":
        if asset.get("kind") != "dmg":
            return False
        return _launch_mac_install(path)
    return False


def _build_update_bat(setup_path: str, tmp: str) -> list[str]:
    """生成更新帮助进程的批处理命令（纯函数，便于单测）。

    顺序：等 2 秒 → 杀旧实例 → 再等 2 秒放句柄 → 静默安装 → 结束。

    ⚠ 这里**故意不写 start "new.exe"**：cmd 退出时会把 console 附着的子进程一起杀掉
    （实测：cmd /c start 起的 GUI，cmd 一退出进程就没了；PowerShell Start-Process、
    wscript 同样会被连带带走）。而且 Inno 的 postinstall 已经在装完后启动了新版，
    bat 再 start 一个会跟它抢单实例锁 —— 先拿到锁的活下来、后拿到的被单实例逻辑踢掉
    退出，最后 cmd 退出再把活下来的那个带走，结果两个都死。
    所以启动新版这一件事，**只交给 Inno Setup 的 [Run] postinstall**（实测可靠）。
    """
    logf = os.path.join(tmp, "AmazonTranslator-Update.log")
    setlog = os.path.join(tmp, "AmazonTranslator-Setup.log")
    q = lambda p: '"' + p + '"'
    return [
        "@echo off",
        "echo [%date% %time%] update helper start > " + q(logf),
        "ping -n 3 127.0.0.1 >nul",
        "taskkill /F /IM " + _WIN_PROCESS_NAME + " >>" + q(logf) + " 2>&1",
        "echo taskkill rc=%errorlevel% >> " + q(logf),
        "ping -n 4 127.0.0.1 >nul",
        q(setup_path) + " /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /LOG="
        + q(setlog) + " >>" + q(logf) + " 2>&1",
        "echo setup rc=%errorlevel% >> " + q(logf),
        "echo [%date% %time%] update helper done >> " + q(logf),
    ]


def _launch_silent_install(setup_path: str) -> bool:
    """起一个脱离本进程的 cmd 帮助进程，执行「杀旧实例 → 静默安装 → 拉起新版」。

    踩过的坑（都照 ModelLookup 的成熟做法规避）：
    - 用独立 .cmd 而不是 cmd /c 单行长命令：多层引号经 list2cmdline 转义后
      cmd 的引号剥离规则会把命令行搞乱 → 安装器从未运行（TEMP 无 /LOG 文件实锤）。
    - .cmd 必须用 mbcs（Windows ANSI/GBK）写：用 ascii+ignore 的话，中文用户名
      机器上 TEMP/安装路径里的中文会被静默剥掉 → taskkill/setup 变无效命令，
      自更新永远失败且毫无感知。
    - CREATE_NO_WINDOW：全程不弹黑色控制台窗口。
    - 清掉 _PYI_* / _MEIPASS2：PyInstaller 6.22.x 引导器会校验父进程，
      带脏环境会弹 Security validation failure 起不来。
    - 安装器 InitializeSetup 里另有一次 taskkill（双保险），且 /LOG 留痕。
    """
    tmp = os.environ.get("TEMP") or tempfile.gettempdir()
    bat = os.path.join(tmp, "at_update.cmd")
    batlines = _build_update_bat(setup_path, tmp)
    try:
        with io.open(bat, "w", encoding="mbcs", errors="strict") as f:
            f.write("\r\n".join(batlines) + "\r\n")
    except Exception as e:
        _log(f"写更新批处理失败: {type(e).__name__}: {e}")
        return False

    try:
        clean_env = {
            k: v for k, v in os.environ.items()
            if not (k.startswith("_PYI") or k == "_MEIPASS2")
        }
        subprocess.Popen(
            ["cmd", "/d", "/c", bat],
            creationflags=0x08000000,   # CREATE_NO_WINDOW
            env=clean_env,
        )
    except Exception as e:
        _log(f"启动更新帮助进程失败: {type(e).__name__}: {e}")
        return False

    _log("更新帮助进程已启动，软件即将关闭并静默安装新版")
    time.sleep(1.5)   # 帮助进程先起来，本进程再退
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)      # 让位给安装器（正常会被 taskkill 杀掉，这里是兜底）
    except Exception:
        pass
    return True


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
