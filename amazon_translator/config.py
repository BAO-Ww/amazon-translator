"""
配置读写：API key 等持久化到 %APPDATA%\\AmazonTranslator\\config.json

设计：轻量 JSON，不加密。key 是本机个人工具自用，保持简单即可。
"""
from __future__ import annotations
import os
import json
from pathlib import Path


# 内置默认 API key（智谱 GLM-4-Flash 永久免费额度）。
# 用户在本机 config.json 设置 api_key 后优先用本机的；没设置则 fallback 到这里，
# 实现跨设备下载即用，无需每台电脑输入。GitHub repo 私有 + 智谱免费额度 = 风险可控。
DEFAULT_API_KEY = 'eedf0a7a971d4a46823185dbabf8b04a.4AraKMykpsOerINf'


def config_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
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
    key = str(load_config().get("api_key", "") or "").strip()
    if key:
        return key
    return DEFAULT_API_KEY.strip()


def set_api_key(key: str):
    cfg = load_config()
    key = (key or "").strip()
    if key:
        cfg["api_key"] = key
    else:
        cfg.pop("api_key", None)
    save_config(cfg)
