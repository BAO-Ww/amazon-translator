"""
配置读写：API key 等持久化到 %APPDATA%\\AmazonTranslator\\config.json

设计：轻量 JSON，不加密。key 是本机个人工具自用，保持简单即可。
"""
from __future__ import annotations
import os
import sys
import json
from pathlib import Path


# 内置默认 API key（智谱 GLM-4-Flash 永久免费额度）。
# 源码里**不再明文存放**（防仓库泄露 / exe 反编译提取）：
#   - 构建时 GitHub Actions 用 secrets.LLM_API_KEY 注入到这一行，成品 exe 开箱即用；
#   - 从源码直接跑（未注入）则为空 → 离线模式，用户可在 config.json 里自配 api_key。
# 用户在本机 config.json 设置 api_key 后优先用本机的。
DEFAULT_API_KEY = ""  # CI 注入占位：secrets.LLM_API_KEY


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
    """自建更新源地址（Cloudflare Worker 等中转服务）。

    仓库转私有后，GitHub API 匿名访问返回 404，自动更新会失效；
    配了这个地址就改走代理源，服务端持有 PAT，客户端不含任何凭证。
    留空 = 只用 GitHub 官方直连（公开仓时可用）。
    """
    return str(load_config().get("update_source", "") or "").strip().rstrip("/")


def set_update_source(url: str):
    cfg = load_config()
    url = (url or "").strip().rstrip("/")
    if url:
        cfg["update_source"] = url
    else:
        cfg["update_source"] = ""
    save_config(cfg)


def get_update_access_key() -> str:
    """代理访问密钥（可选）。Worker 里 ACCESS_KEY 设了就必须带。"""
    return str(load_config().get("update_access_key", "") or "").strip()


def set_update_access_key(key: str):
    cfg = load_config()
    cfg["update_access_key"] = (key or "").strip()
    save_config(cfg)
