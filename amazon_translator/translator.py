"""
翻译层。

- 主引擎：MyMemory（mymemory.translated.net），完全免 key，匹配度 score 公开
  可读；对亚马逊短标题非常稳，单日 5000 字符免费额度足矣。
- 兜底 1：Google translate 公开 endpoint（用户挂代理 / 直连国际网时生效）。
- 兜底 2：必应 Edge 翻译 API（如果调用方能带合法 token，无 key 时会被拒 401，
  这里捕获后直接返回，不影响主流程）。

任何异常都不会冒泡；都返回带引擎名前缀的字符串，方便 UI 显示哪一档成功。

**本地缓存**：同一标题 + 同一目标语 → 直接读本地 JSON 缓存，不走网络。
避免重复翻译浪费 MyMemory 匿名配额。
"""
from __future__ import annotations
import os
import re
import json
import time
import threading
from pathlib import Path
from typing import Optional
import requests

# 一些在亚马逊标题里高频、需要后处理保护的型号 / 品牌
_BRAND_PROTECT = [
    (re.compile(r"\bHunter Douglas\b", re.I), "Hunter Douglas"),
    (re.compile(r"\bBreezeway\b", re.I), "Breezeway"),
    (re.compile(r"\bPlantation\b", re.I), "Plantation"),
    (re.compile(r"\bVinyl\b", re.I), "Vinyl"),
    (re.compile(r"\bMagSafe\b", re.I), "MagSafe"),
    (re.compile(r"\bBluetooth\b", re.I), "Bluetooth"),
    (re.compile(r"\bDIY\b"), "DIY"),
]


def _post_polish(text: str) -> str:
    if not text:
        return text
    out = text
    for pat, repl in _BRAND_PROTECT:
        out = pat.sub(repl, out)
    out = re.sub(r"\s+", " ", out).strip()
    # MyMemory 有时返回 \uXXXX 转义残留：只解码转义序列，避免把中文误作 latin-1 解码成乱码
    out = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), out)
    return out


# ---------------------------- 本地缓存 ----------------------------
def _cache_path() -> Path:
    from .config import config_dir
    return config_dir() / "translation_cache.json"


class _Cache:
    """线程安全的简单 JSON 缓存，LRU 上限 1000 条"""

    _LIMIT = 1000
    _LOCK = threading.Lock()

    def __init__(self):
        self.path = _cache_path()
        self._data: dict[str, str] = {}
        self._load()

    def _load(self):
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = raw
        except Exception:
            self._data = {}

    def _save(self):
        try:
            self.path.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=0),
                encoding="utf-8",
            )
        except Exception:
            pass

    @staticmethod
    def _key(text: str, target: str) -> str:
        norm = re.sub(r"\s+", " ", text.strip().lower())
        return f"{target}::{norm}"

    def get(self, text: str, target: str) -> Optional[str]:
        k = self._key(text, target)
        with self._LOCK:
            return self._data.get(k)

    def put(self, text: str, target: str, value: str):
        if not value or value.startswith("[翻译失败"):
            return
        k = self._key(text, target)
        with self._LOCK:
            # LRU：超容量则丢最旧
            if k not in self._data and len(self._data) >= self._LIMIT:
                # 丢最早的 ~10%
                cut = max(1, self._LIMIT // 10)
                for old in list(self._data.keys())[:cut]:
                    self._data.pop(old, None)
            self._data[k] = value
            self._save()


_CACHE = _Cache()


# ------------------------------ 引擎 ------------------------------
_DEFAULT_TIMEOUT = 8.0


def _mymemory(text: str, target: str) -> tuple[str, str]:
    """(译文, 引擎名)"""
    langpair = f"en|{target}" if target != "auto" else "en|zh-CN"
    # 若用户希望"自动"，MyMemory 用 'auto'；但本软件目标语固定 zh-CN
    if target == "zh-CN":
        langpair = "en|zh-CN"
    elif target == "zh-TW":
        langpair = "en|zh-TW"
    else:
        langpair = f"en|{target}"
    r = requests.get(
        "https://api.mymemory.translated.net/get",
        params={"q": text, "langpair": langpair},
        timeout=_DEFAULT_TIMEOUT,
    )
    r.raise_for_status()
    j = r.json()
    if j.get("responseStatus") != 200:
        raise RuntimeError(f"MyMemory {j.get('responseStatus')}: {j.get('responseDetails')}")
    out = j.get("responseData", {}).get("translatedText", "")
    if not out:
        raise RuntimeError("MyMemory empty response")
    return _post_polish(out), "mymemory"


def _google(text: str, target: str) -> tuple[str, str]:
    r = requests.get(
        "https://translate.googleapis.com/translate_a/single",
        params={
            "client": "gtx",
            "sl": "en",
            "tl": target,
            "dt": "t",
            "q": text,
        },
        timeout=_DEFAULT_TIMEOUT,
    )
    r.raise_for_status()
    data = r.json()
    parts = []
    for chunk in data[0]:
        if chunk[0]:
            parts.append(chunk[0])
    if not parts:
        raise RuntimeError("Google empty response")
    return _post_polish("".join(parts)), "google"


def _bing_edge(text: str, target: str) -> tuple[str, str]:
    """
    必应翻译（Edge 接口）。该接口对无凭证请求返回 401；
    保留此处方便未来切到带 Edge 浏览器 cookie 调用的实现。
    当前 fallback 不实际启用（捕获 401 后会快速跳到下一档）。
    """
    r = requests.post(
        "https://api-edge.cognitive.microsofttranslator.com/translate",
        params={"from": "en", "to": target, "api-version": "3.0"},
        headers={
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.bing.com/translator/",
        },
        json=[{"Text": text}],
        timeout=_DEFAULT_TIMEOUT,
    )
    if r.status_code in (401, 403):
        raise PermissionError(f"Bing Edge {r.status_code}")
    r.raise_for_status()
    j = r.json()
    return _post_polish(j[0]["translations"][0]["text"]), "bing-edge"


_ENGINES = [_mymemory, _google, _bing_edge]


class Translator:
    def __init__(self, source: str = "auto", target: str = "zh-CN"):
        self.source = source
        self.target = target

    def translate(self, text: str) -> str:
        """
        翻译链路：
        1. 本地缓存命中 → 直接返回（节省 MyMemory 配额）
        2. MyMemory → Google → Bing Edge，按序尝试，每档 1 次重试
        3. 都不行 → 返回带错误前缀的字符串
        """
        if text is None:
            return ""
        text = text.strip()
        if not text:
            return ""

        # 1. 缓存
        cached = _CACHE.get(text, self.target)
        if cached:
            return cached

        # 2. 三引擎 fallback + 每档 1 次重试
        errors: list[str] = []
        for engine in _ENGINES:
            for attempt in (1, 2):
                try:
                    out, name = engine(text, self.target)
                    if out:
                        _CACHE.put(text, self.target, out)
                        return out
                except Exception as e:
                    msg = f"{engine.__name__}#{attempt}:{type(e).__name__}:{e}"[:140]
                    errors.append(msg)
                    if attempt == 1:
                        time.sleep(0.6)  # 短暂退避
                    continue
        _log("离线翻译三引擎全失败: " + " | ".join(errors))
        return "[翻译失败] " + " | ".join(errors)


def _log(msg: str):
    """失败路径写 app.log（不影响主流程）。"""
    try:
        from .applog import setup_logger
        setup_logger().warning(msg)
    except Exception:
        pass
