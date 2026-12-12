"""
配置读写：API key 等持久化到 %APPDATA%\\AmazonTranslator\\config.json

设计：轻量 JSON，不加密。key 是本机个人工具自用，保持简单即可。
"""
from __future__ import annotations
import os
import re
import sys
import json
from pathlib import Path


# 内置默认 API key（智谱开放平台，配 GLM-4.7-Flash 当前免费档）。
# 源码里**不再明文存放**（防仓库泄露 / exe 反编译提取）：
#   - 构建时 GitHub Actions 用 secrets.LLM_API_KEY 注入到这一行，成品 exe 开箱即用；
#   - 从源码直接跑（未注入）则为空 → 离线模式，用户可在 config.json 里自配 api_key。
# 用户在本机 config.json 设置 api_key 后优先用本机的。
DEFAULT_API_KEY = ""  # CI 注入占位：secrets.LLM_API_KEY

# 内置默认更新源（自建 Cloudflare Worker 代理）。
# 为什么硬编码：仓库转私有后 GitHub 匿名 API 返回 404，软件会**静默失去**更新能力，
# 而同事装上后根本不知道要去设置里手填地址。硬编码 = 开箱即用，行为与 ModelLookup 一致
# （它的 CLOUD_HOST 也是写死在客户端代码里的）。
# 服务端持有 PAT，客户端不含任何凭证；地址公开无妨（下载走 GitHub 签名直链）。
DEFAULT_UPDATE_SOURCE = "https://at.tingjiabaobao.de5.net"


def config_dir() -> Path:
    if sys.platform == "darwin":
        # macOS 规范路径：~/Library/Application Support/AmazonTranslator/
        d = Path.home() / "Library" / "Application Support" / "AmazonTranslator"
    elif os.name == "nt":
        # Windows：%APPDATA%\AmazonTranslator\（保持不变）
        base = os.environ.get("APPDATA") or str(Path.home())
        d = Path(base) / "AmazonTranslator"
    else:
        # Linux：$XDG_CONFIG_HOME/AmazonTranslator/ 或 ~/.config/AmazonTranslator/
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        d = Path(base) / "AmazonTranslator"
    d.mkdir(parents=True, exist_ok=True)
    return d


def config_path() -> Path:
    return config_dir() / "config.json"


def load_config() -> dict:
    p = config_path()
    try:
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_config(cfg: dict):
    try:
        config_path().write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def get_api_key() -> str:
    cfg = load_config()
    if "api_key" in cfg:
        # config 里显式存在该键（含空值）：空值 = 用户点了"清除 Key"，明确选择离线，
        # 不再偷偷 fallback 到内置 key。键不存在（全新设备）才用内置 key 实现开箱即用。
        return str(cfg.get("api_key", "") or "").strip()
    return DEFAULT_API_KEY.strip()


def set_api_key(key: str):
    cfg = load_config()
    key = (key or "").strip()
    if key:
        cfg["api_key"] = key
    else:
        # 显式写空值（不 pop）：保留"用户主动清除"的语义，get_api_key 据此不再回退内置 key
        cfg["api_key"] = ""
    save_config(cfg)


def get_update_source() -> str:
    """更新源地址（Cloudflare Worker 等中转服务）。

    仓库转私有后，GitHub API 匿名访问返回 404，自动更新会失效；
    配了这个地址就改走代理源，服务端持有 PAT，客户端不含任何凭证。

    语义（**空值也回落默认**）：
    - 没有 update_source 键，或值为空 → 用内置默认代理
    - 有非空地址 → 用它（用户自建代理）
    ⚠ 为什么空值不能表示"禁用代理"：老版本（v2.10.0）写进 config.json 的就是空串，
      若按"空=禁用"处理，升级后的同事仍会走 GitHub 直连，仓库一转私有就静默失效 ——
      正是要避免的情况。要换代理直接填地址即可，不需要"禁用"这个选项。
    """
    url = str(load_config().get("update_source", "") or "").strip().rstrip("/")
    return url or DEFAULT_UPDATE_SOURCE.strip().rstrip("/")


def set_update_source(url: str):
    """设置更新源地址。传空串 = 恢复默认（删除该项，让取值回落到内置默认）。"""
    cfg = load_config()
    url = (url or "").strip().rstrip("/")
    if url:
        cfg["update_source"] = url
    else:
        cfg.pop("update_source", None)
    save_config(cfg)


def reset_update_source():
    """恢复默认更新源（删除配置项，让 get_update_source 回落到内置默认值）。"""
    cfg = load_config()
    if "update_source" in cfg:
        cfg.pop("update_source", None)
        save_config(cfg)


def get_update_access_key() -> str:
    """代理访问密钥（可选）。Worker 里 ACCESS_KEY 设了就必须带。"""
    return str(load_config().get("update_access_key", "") or "").strip()


def set_update_access_key(key: str):
    cfg = load_config()
    cfg["update_access_key"] = (key or "").strip()
    save_config(cfg)


# ---------------------------------------------------------------- Amazon 抓取代理 ----
# v2.12.10：Amazon 按 IP 地域强制本地化——中国出口拿到的是中文页（cookie/URL 参数
# 全压不住），而本工具的翻译/关键词流程需要英文原文。真实浏览器内核抓取已免疫反爬，
# 但要出英文页必须让内核走代理（用户本机 FlClash/Clash 类工具的混合端口）。

def get_amazon_proxy() -> str:
    """Amazon 抓取代理（HTTP 代理地址，如 http://127.0.0.1:7890）。

    优先级：config.json 的 amazon_proxy > 环境变量 > 空（直连，页面可能为中文）。
    """
    cfg = load_config()
    url = str(cfg.get("amazon_proxy", "") or "").strip()
    if url:
        return url
    for k in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
        v = os.environ.get(k, "").strip()
        if v:
            return v
    return ""


def set_amazon_proxy(url: str):
    """设置 Amazon 抓取代理。传空串 = 直连（删除配置项）。"""
    cfg = load_config()
    url = (url or "").strip()
    if url:
        cfg["amazon_proxy"] = url
    else:
        cfg.pop("amazon_proxy", None)
    save_config(cfg)


# ------------------------------------------------------------- 卖家精灵数据词 ----
# v2.12.12：翻译完成后自动向卖家精灵「关键词挖掘」接口查询该产品的
# 真实市场数据（月搜索量/购买量/ABA排名/中文翻译/PPC竞价），游客额度即可用。
# 默认开启；设置里可一键关闭（config.json: ss_enabled = false）。

def get_sellersprite_enabled() -> bool:
    """未配置 = 开启（开箱即用）；显式 false = 用户在设置里关掉了。"""
    cfg = load_config()
    v = cfg.get("ss_enabled", True)
    if isinstance(v, str):
        return v.strip().lower() not in ("0", "false", "no", "off")
    return bool(v)


def set_sellersprite_enabled(enabled: bool):
    cfg = load_config()
    cfg["ss_enabled"] = bool(enabled)
    save_config(cfg)


# ------------------------------------------------------------- 窗口位置尺寸 ----
# 记住用户上次调整的主窗口大小与位置，下次启动直接还原（v2.12.13）。

def get_window_geometry() -> str:
    g = str(load_config().get("window_geometry", "") or "").strip()
    # 合法形式：宽x高(+X+Y)；防止配置损坏导致启动异常
    if re.fullmatch(r"\d{3,5}x\d{3,5}(?:[-+]\d+[-+]\d+)?", g):
        w, h = g.split("x")[0], g.split("x")[1].split("+")[0].split("-")[0]
        if int(w) >= 800 and int(h) >= 600:
            return g
    return ""


def set_window_geometry(geometry: str):
    g = str(geometry or "").strip()
    if not re.fullmatch(r"\d{3,5}x\d{3,5}(?:[-+]\d+[-+]\d+)?", g):
        return
    cfg = load_config()
    cfg["window_geometry"] = g
    save_config(cfg)


# ------------------------------------------------------------- 毛利率试算预设 ----
# 毛利率试算卡的成本输入（采购价/头程/FBA费/佣金比例/汇率）——
# 记住上次输入，下次打开软件不用重填。

_SS_COST_KEYS = ("price", "purchase", "freight", "fba", "commission", "fx")


def get_margin_preset() -> dict:
    cfg = load_config()
    preset = cfg.get("margin_preset")
    out = {}
    if isinstance(preset, dict):
        for k in _SS_COST_KEYS:
            try:
                out[k] = str(preset.get(k, ""))
            except Exception:
                pass
    return out


def set_margin_preset(preset: dict):
    cfg = load_config()
    cfg["margin_preset"] = {k: str(preset.get(k, "")) for k in _SS_COST_KEYS}
    save_config(cfg)


# -------------------- 卖家精灵账号（自动登录用）--------------------
# 本机个人工具自用，与 API key 同样明文存于 config.json（不上传、不进仓库）。
def get_ss_credentials() -> dict:
    """返回 {"email": str, "password": str}；未设置则两项为空。"""
    cfg = load_config()
    cred = cfg.get("ss_credentials")
    out = {"email": "", "password": ""}
    if isinstance(cred, dict):
        try:
            out["email"] = str(cred.get("email", "") or "").strip()
            out["password"] = str(cred.get("password", "") or "")
        except Exception:
            pass
    return out


def set_ss_credentials(email: str, password: str):
    cfg = load_config()
    cfg["ss_credentials"] = {
        "email": str(email or "").strip(),
        "password": str(password or ""),
    }
    save_config(cfg)


def has_ss_credentials() -> bool:
    c = get_ss_credentials()
    return bool(c["email"] and c["password"])
