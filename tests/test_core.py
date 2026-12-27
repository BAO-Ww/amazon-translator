# -*- coding: utf-8 -*-
"""纯逻辑单元测试：不碰网络、不启 GUI（CI 必须能离线跑）。

覆盖：
- LLM 输出 JSON 解析（整体 / 代码块 / 混杂文本三种形态）
- 版本比较（三元组数字，防 "2.10" < "2.9" 字符串坑）
- ASIN 提取（/dp/ /gp/product/ ?asin= 裸 ASIN）
- 离线关键词提取（全部来自标题原文、三档结构完整）
- config key 语义（空值=离线，键不存在=内置 key）
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from amazon_translator.llm import LLMClient, LLMError
from amazon_translator.updater import is_newer
from amazon_translator.amazon_scraper import (
    extract_asin, _extract_price, _extract_dimensions,
    _extract_weight, _extract_components, _extract_variants,
    _extract_ratings, _parse_reviews_html, _is_partial_detail_page,
)
from amazon_translator.webview_fetcher import _is_product_url
from amazon_translator.keywords import extract_keywords_tiered, is_verbatim
from amazon_translator import shortcuts as sc


# ---------------- LLM JSON 解析 ----------------

def test_extract_json_plain():
    out = LLMClient._extract_json('{"translation": "译", "precise": ["A B"]}')
    assert out["translation"] == "译"
    assert out["precise"] == ["A B"]


def test_extract_json_fenced():
    src = '```json\n{"translation": "译", "main": ["X"]}\n```'
    out = LLMClient._extract_json(src)
    assert out["main"] == ["X"]


def test_extract_json_with_surrounding_text():
    src = '好的，结果是：{"translation": "译", "related": ["Y"]} 以上。'
    out = LLMClient._extract_json(src)
    assert out["related"] == ["Y"]


def test_extract_json_garbage_raises():
    try:
        LLMClient._extract_json("完全不是 JSON 的输出")
        assert False, "应抛 LLMError"
    except LLMError:
        pass


def test_parse_dedup_and_kwzh():
    """_parse：跨档去重 + kw_zh 只保留留下的关键词 + understanding/similar 透传。"""
    c = LLMClient.__new__(LLMClient)  # 不走 __init__（避免要求 api_key）
    content = ('{"translation": "译文", "product_type": "配件", '
               '"precise": ["Tilt Bar End Caps", "Tilt Bar End Caps"], '
               '"main": ["Tilt Bar End Caps", "Vinyl Repair Kit"], '
               '"related": ["4 Pack"], '
               '"similar": ["Shutter Repair Kit", "4 Pack"], '
               '"understanding": {"what": "百叶窗端盖", "use": "固定倾斜杆", "alt": "杆夹、杆帽"}, '
               '"kw_zh": {"Tilt Bar End Caps": "倾斜杆端盖", '
               '"Vinyl Repair Kit": "乙烯基维修套件", "4 Pack": "4件装", '
               '"Ghost Kw": "幽灵词"}}')
    translation, kws, kw_zh, und = c._parse(content, "any title")
    assert translation == "译文"
    # 跨档去重：Tilt Bar End Caps 只出现在 precise 一次
    assert kws["precise"].count("Tilt Bar End Caps") == 1
    assert "Tilt Bar End Caps" not in kws["main"]
    # similar 是同功能联想档，允许与其它档去重（4 Pack 已在 related）
    assert kws["similar"] == ["Shutter Repair Kit"]
    # 产品理解透传
    assert und["what"] == "百叶窗端盖"
    assert und["use"] == "固定倾斜杆"
    assert und["alt"] == "杆夹、杆帽"
    # 幽灵词不在结果里，kw_zh 不含它
    assert "Ghost Kw" not in kw_zh
    assert kw_zh["4 Pack"] == "4件装"


def test_parse_understanding_missing_is_tolerant():
    """模型没输出 understanding 时不炸；product_type 兜底 what。"""
    c = LLMClient.__new__(LLMClient)
    content = '{"translation": "译", "product_type": "端盖（配件）", "precise": ["End Caps"]}'
    translation, kws, kw_zh, und = c._parse(content, "any title")
    assert und.get("what") == "端盖（配件）"
    assert kws["similar"] == []


# ---------------- 版本比较 ----------------

def test_is_newer():
    assert is_newer("2.8.9", "2.8.8") is True
    assert is_newer("2.9.0", "2.8.9") is True
    # 经典字符串坑："2.10" > "2.9" 按字符串比较是 False，按数字是 True
    assert is_newer("2.10.0", "2.9.9") is True
    assert is_newer("2.8.8", "2.8.8") is False
    assert is_newer("2.8.7", "2.8.8") is False
    assert is_newer("垃圾", "2.8.8") is False


# ---------------- ASIN 提取 ----------------

def test_extract_asin():
    assert extract_asin("https://www.amazon.com/dp/B08XYZ1234") == "B08XYZ1234"
    assert extract_asin("https://www.amazon.com/gp/product/B07ABCDE1F") == "B07ABCDE1F"
    assert extract_asin("https://www.amazon.com/product/B08JKLMN2P?th=1") == "B08JKLMN2P"
    assert extract_asin("https://www.amazon.com/whatever?asin=B09QRSTU3V") == "B09QRSTU3V"
    assert extract_asin("B08XYZ1234") == "B08XYZ1234"
    assert extract_asin("") == ""
    assert extract_asin("没有 ASIN 的普通文本") == ""


# ---------------- 离线关键词 ----------------

def test_keywords_tiered_structure():
    title = ("Plantation Shutter Tilt Bar End Caps for Hunter Douglas, "
             "4 Pack Vinyl Repair Kit, Fits Breezeway Slider Bar")
    kws = extract_keywords_tiered(title)
    assert set(kws.keys()) == {"precise", "main", "related"}
    all_kws = [k for v in kws.values() for k in v]
    assert len(all_kws) > 0
    # 铁律：每条关键词都来自标题原文（忽略大小写）
    low = title.lower()
    for kw in all_kws:
        assert kw.lower() in low, f"臆造关键词: {kw}"


def test_keywords_empty_title():
    assert extract_keywords_tiered("") == {"precise": [], "main": [], "related": []}


def test_is_verbatim_normalizes_punctuation():
    title = "2-Arm Alligator Clips, Laminate Flooring Tools, Wood & Tile Spacers"
    # 原文片段（含连字符/大小写差异）→ True
    assert is_verbatim("2-Arm Alligator Clips", title)
    assert is_verbatim("2 arm alligator", title)
    assert is_verbatim("Wood & Tile Spacers", title)
    # AI 编造 / 组合词 → False（只标记不过滤，词本身仍显示）
    assert not is_verbatim("flooring installation kit", title)
    assert not is_verbatim("heavy duty puller", title)


def test_is_verbatim_empty_inputs():
    assert not is_verbatim("", "some title")
    assert not is_verbatim("abc", "")


# ---------------- config key 语义 ----------------

def test_config_key_semantics(tmp_path, monkeypatch):
    """空值=离线；键不存在=内置 key；设置=用设置的。用临时目录，不碰本机 config。"""
    import json
    from amazon_translator import config as cfg
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")

    # 全新设备（无 config 文件）→ 内置 key
    assert cfg.get_api_key() == cfg.DEFAULT_API_KEY.strip()

    # 设置 key → 用设置的
    cfg.set_api_key("my-key-123")
    assert cfg.get_api_key() == "my-key-123"

    # 清除 key（显式空值）→ 离线，不回退内置
    cfg.set_api_key("")
    assert cfg.get_api_key() == ""


# ---------------- 更新源配置 ----------------

def test_update_source_config(tmp_path, monkeypatch):
    """更新源配置读写：存进去能读出来，尾部斜杠会被规整。

    语义：内置默认值是自建 Worker 代理（仓库转私有后仍能更新），
    空值也回落到默认 —— 老版本 config.json 里写的就是空串。
    """
    from amazon_translator import config as cfg
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")

    # 全新设备 → 内置默认代理（不是空）
    assert cfg.get_update_source() == cfg.DEFAULT_UPDATE_SOURCE
    assert cfg.get_update_access_key() == ""

    cfg.set_update_source("https://proxy.example.com/")
    assert cfg.get_update_source() == "https://proxy.example.com"

    cfg.set_update_access_key("secret-123")
    assert cfg.get_update_access_key() == "secret-123"

    # 清空 = 恢复默认（不是"禁用代理"）
    cfg.set_update_source("")
    assert cfg.get_update_source() == cfg.DEFAULT_UPDATE_SOURCE


def test_update_source_default_survives_legacy_empty_value(tmp_path, monkeypatch):
    """老版本 config.json 里 update_source="" → 升级后仍用默认代理（转私有不失效）。"""
    import json
    from amazon_translator import config as cfg
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")
    (tmp_path / "config.json").write_text(
        json.dumps({"api_key": "k", "update_source": ""}), encoding="utf-8")
    assert cfg.get_update_source() == cfg.DEFAULT_UPDATE_SOURCE


def test_reset_update_source_restores_default(tmp_path, monkeypatch):
    """恢复默认：删除配置项 → 取值回落到内置默认值。"""
    from amazon_translator import config as cfg
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")
    cfg.set_update_source("https://proxy.example.com")
    assert cfg.get_update_source() == "https://proxy.example.com"
    cfg.reset_update_source()
    assert cfg.get_update_source() == cfg.DEFAULT_UPDATE_SOURCE


# ---------------- 更新源降级逻辑 ----------------

def test_fetch_tags_prefers_proxy(monkeypatch):
    """代理源和 GitHub 都可用时，代理源优先（私有仓场景的关键）。"""
    from amazon_translator import updater
    monkeypatch.setattr(updater, "_proxy_source", lambda: "https://proxy.example.com")
    monkeypatch.setattr(updater, "_fetch_tag_from_proxy", lambda base, t: "v9.9.9")
    monkeypatch.setattr(updater, "_fetch_latest_tag", lambda t: "v2.8.9")
    tags = updater._fetch_tags(1.0)
    assert tags[0] == "v9.9.9"
    assert "v2.8.9" in tags


def test_fetch_tags_falls_back_to_github(monkeypatch):
    """代理源挂了 → 回退 GitHub 直连（公开仓时仍能更新）。"""
    from amazon_translator import updater
    monkeypatch.setattr(updater, "_proxy_source", lambda: "https://proxy.example.com")
    monkeypatch.setattr(updater, "_fetch_tag_from_proxy", lambda base, t: None)
    monkeypatch.setattr(updater, "_fetch_latest_tag", lambda t: "v2.8.9")
    tags = updater._fetch_tags(1.0)
    assert tags == ["v2.8.9"]


def test_fetch_tags_empty_when_all_fail(monkeypatch):
    """两边都挂 → 空列表（静默跳过，不打扰用户）。"""
    from amazon_translator import updater
    monkeypatch.setattr(updater, "_proxy_source", lambda: "https://proxy.example.com")
    monkeypatch.setattr(updater, "_fetch_tag_from_proxy", lambda base, t: None)
    monkeypatch.setattr(updater, "_fetch_latest_tag", lambda t: None)
    assert updater._fetch_tags(1.0) == []
    assert updater.check_latest(1.0) is None


def test_check_latest_uses_newer_only(monkeypatch):
    """代理源版本比当前旧 → 不提示更新。"""
    from amazon_translator import updater
    monkeypatch.setattr(updater, "_fetch_tags", lambda t: ["v1.0.0"])
    assert updater.check_latest(1.0) is None


def test_check_latest_does_not_miss_newer_source(monkeypatch):
    """代理源返回旧版本、GitHub 直连有新版 → 仍要报更新。

    回归：早期实现"第一个源不新就 return None"，代理源一旦缓存旧版本
    （或被限流返回旧 tag），真实的新版本就被漏报，用户永远收不到更新提醒。
    """
    from amazon_translator import updater
    monkeypatch.setattr(updater, "_fetch_tags", lambda t: ["v1.0.0", "v99.0.0"])
    assert updater.check_latest(1.0) == "99.0.0"


def test_check_latest_takes_highest_across_sources(monkeypatch):
    """多个源都有新版 → 取最高那个。"""
    from amazon_translator import updater
    monkeypatch.setattr(updater, "_fetch_tags", lambda t: ["v99.0.0", "v98.0.0"])
    assert updater.check_latest(1.0) == "99.0.0"


# ---------------- 死机回归（v2.10.0 的 idle 消息格式不匹配） ----------------

def _ui_source() -> str:
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "amazon_translator", "ui.py")
    with open(p, encoding="utf-8") as f:
        return f.read()


def test_idle_message_uses_tuple_contract():
    """idle 消息必须传 (seq,) 元组。

    回归（v2.10.0 死机）：idle 传裸整数 seq，消费端 data[0] 抛 TypeError，
    异常被吞掉后 _busy 永远为 True → 之后输入什么都不翻译、进度条一直转。
    """
    import re
    src = _ui_source()
    puts = re.findall(r'put\(\("idle",\s*(\([^)]*\))', src)
    assert puts, "找不到 idle 投递点"
    assert all(p == "(seq,)" for p in puts), f"idle 消息格式不对: {puts}"
    assert 'put(("idle", seq))' not in src


def test_handle_job_guards_against_bad_message_shape():
    """消费端必须有防御性解包：格式错也不能把状态机锁死。"""
    src = _ui_source()
    assert "job 消息格式异常" in src, "缺少防御性解包"
    # idle 消息异常时必须复位 busy
    assert 'if kind == "idle":' in src


def test_done_fetch_inserts_plain_string():
    """done_fetch 要取 data[0] 的字符串，不能把整个元组塞进 Text。

    回归：曾把元组直接 insert，界面渲染成 "{'Shutter End Caps'}"，
    翻译请求也收到元组而不是标题字符串。
    """
    src = _ui_source()
    block = src.split('elif kind == "done_fetch":')[1].split("elif kind ==")[0]
    assert 'insert("1.0", data)' not in block, "done_fetch 仍在直接插入元组"
    assert "data[0]" in block


def test_asset_kind_classification():
    """按文件名区分：安装包（可静默升级）/ 便携裸 exe / mac dmg。"""
    from amazon_translator import updater
    assert updater._asset_kind("AmazonTranslator-Setup-2.9.0.exe") == "installer"
    assert updater._asset_kind("AmazonTranslator-v2.9.0.exe") == "portable"
    assert updater._asset_kind("AmazonTranslator-macOS-v2.9.0.dmg") == "dmg"
    assert updater._asset_kind("checksum.txt") == "other"


def test_pick_windows_asset_prefers_installer():
    """Windows 选包：优先安装包（能静默升级），没有才回退裸 exe。"""
    from amazon_translator import updater
    assets = [
        {"name": "AmazonTranslator-v2.9.0.exe"},
        {"name": "AmazonTranslator-Setup-2.9.0.exe"},
    ]
    assert updater._pick_windows_asset(assets)["name"] == "AmazonTranslator-Setup-2.9.0.exe"
    only_portable = [{"name": "AmazonTranslator-v2.9.0.exe"}]
    assert updater._pick_windows_asset(only_portable)["name"] == "AmazonTranslator-v2.9.0.exe"
    assert updater._pick_windows_asset([]) is None


def test_asset_info_extracts_sha256():
    """GitHub 的 digest 字段 "sha256:xxx" → 抽出纯 hex；没有则空串（跳过校验）。"""
    from amazon_translator import updater
    info = updater._asset_info("AmazonTranslator-Setup-2.9.0.exe", "https://x/y.exe",
                               100, "sha256:abc123")
    assert info["sha256"] == "abc123"
    assert info["kind"] == "installer"
    assert info["size"] == 100
    assert updater._asset_info("a.exe", "u", 1, None)["sha256"] == ""
    assert updater._asset_info("a.exe", "u", 1, "")["sha256"] == ""


def test_verify_sha256(tmp_path):
    """SHA-256 校验：对则通过，错则拒绝；期望值为空时放行（不卡住用户）。"""
    import hashlib
    from amazon_translator import updater
    p = tmp_path / "a.bin"
    p.write_bytes(b"hello world")
    good = hashlib.sha256(b"hello world").hexdigest()
    assert updater.verify_sha256(str(p), good) is True
    assert updater.verify_sha256(str(p), "0" * 64) is False
    assert updater.verify_sha256(str(p), "") is True


def test_update_bat_has_kill_and_silent_install():
    """更新批处理：先杀旧实例、再静默安装，且不含 start（cmd 退出会连带杀掉 start 起的进程）。"""
    from amazon_translator import updater
    setup = "C:/Users/中文用户/Downloads/AmazonTranslator-Setup-2.9.0.exe"
    tmp = "C:/Users/中文用户/AppData/Local/Temp"
    lines = updater._build_update_bat(setup, tmp)
    text = "\n".join(lines)
    # 杀旧实例必须在安装之前
    assert text.index("taskkill") < text.index("/VERYSILENT")
    # 静默安装参数齐全
    assert "/VERYSILENT" in text and "/SUPPRESSMSGBOXES" in text and "/NORESTART" in text
    # 路径带引号（含中文的路径也不会被 cmd 拆错）
    assert '"%s"' % setup in text
    # 绝不能有 start：cmd 退出时会连带杀掉 start 起来的 GUI 进程；
    # 拉起新版由 Inno Setup 的 [Run] postinstall 负责（实测可靠）
    assert 'start ""' not in text, text
    assert "if exist" not in text.lower(), text
    assert lines[0] == "@echo off"
def test_resolve_asset_from_proxy_picks_platform(monkeypatch):
    """代理源返回 assets → 按当前平台挑出安装包并拼出下载地址。"""
    from amazon_translator import updater
    monkeypatch.setattr(updater, "_proxy_source", lambda: "https://proxy.example.com")
    monkeypatch.setattr(updater, "_access_key", lambda: "")
    monkeypatch.setattr(updater, "_proxy_headers", lambda: {})
    monkeypatch.setattr(updater, "requests", _FakeRequests({
        "https://proxy.example.com/version": {
            "version": "2.8.9", "tag": "v2.8.9",
            "assets": {
                "windows": {"name": "AmazonTranslator-Setup-2.8.9.exe",
                            "digest": "sha256:deadbeef"},
                "macos": {"name": "AmazonTranslator-macOS-v2.8.9.dmg",
                          "digest": "sha256:cafebabe"},
            },
        }
    }))
    # 两个平台分支都要覆盖：CI 里 Windows 和 macOS 都会跑这份单测，
    # 写成依赖 os.name 的断言会只在其中一种机器上失败（macOS 上就挂过一次）。
    for plat, expect_plat, expect_name, expect_sha in (
        ("nt", "platform=win", "AmazonTranslator-Setup-2.8.9.exe", "deadbeef"),
        ("posix", "platform=mac", "AmazonTranslator-macOS-v2.8.9.dmg", "cafebabe"),
    ):
        monkeypatch.setattr(updater.os, "name", plat)
        asset = updater._resolve_asset_from_proxy("https://proxy.example.com", 5.0)
        assert asset is not None, plat
        # 新协议：platform+version 锁定 release（消除查版本与下载之间发新版的竞态）
        assert "download?" in asset["url"], plat
        assert expect_plat in asset["url"], (plat, asset["url"])
        assert "version=2.8.9" in asset["url"], (plat, asset["url"])
        # 不允许再走 asset= 旧协议（旧协议在新 release 发布后会 404）
        assert "asset=" not in asset["url"], (plat, asset["url"])
        assert asset["sha256"] == expect_sha, (plat, asset)


def test_updater_never_reports_or_downloads_other_platform(monkeypatch):
    """v2.12.45：tag 先于某平台资产出现时，不报新版、不跨平台误下安装包。

    CI 双平台并行，实测 v2.12.44 macOS runner 排队时 Release 只有 Windows exe，
    Mac 客户端因此下载了 Setup.exe 且无法自动安装。两个版本源和选包函数都
    必须先确认当前平台资产就绪。
    """
    from amazon_translator import updater
    only_win = {
        "version": "9.9.9", "tag": "v9.9.9",
        "assets": {
            "windows": {"name": "AmazonTranslator-Setup-9.9.9.exe",
                        "digest": "sha256:" + "a" * 64},
        },
    }
    monkeypatch.setattr(updater, "_proxy_headers", lambda: {})
    monkeypatch.setattr(updater, "_access_key", lambda: "")
    monkeypatch.setattr(updater, "requests", _FakeRequests({
        "https://proxy.example.com/version": only_win,
        updater._API_URL: {
            "tag_name": "v9.9.9",
            "assets": [
                {"name": "AmazonTranslator-Setup-9.9.9.exe",
                 "browser_download_url": "https://x/setup.exe"},
            ],
        },
    }))
    # macOS 视角：只有 Windows 资产 → 不报新版、不选包
    monkeypatch.setattr(updater.os, "name", "posix")
    assert updater._has_platform_asset(only_win["assets"]) is False
    assert updater._fetch_tag_from_proxy("https://proxy.example.com", 1.0) is None
    assert updater._fetch_latest_tag(1.0) is None
    assert updater._resolve_asset_from_proxy("https://proxy.example.com", 1.0) is None
    assert updater.check_latest(1.0) is None

    # Windows 视角：同一响应应当正常报新版并选到 Setup
    monkeypatch.setattr(updater.os, "name", "nt")
    assert updater._has_platform_asset(only_win["assets"]) is True
    assert updater._fetch_tag_from_proxy("https://proxy.example.com", 1.0) == "v9.9.9"
    assert updater._fetch_latest_tag(1.0) == "v9.9.9"
    assert updater.check_latest(1.0) == "9.9.9"
    asset = updater._resolve_asset_from_proxy("https://proxy.example.com", 1.0)
    assert asset and asset["name"] == "AmazonTranslator-Setup-9.9.9.exe"


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {}
        self.text = str(payload)

    def json(self):
        return self._payload


class _FakeRequests:
    """只够 updater 用的极简 requests 替身。"""

    def __init__(self, routes):
        self.routes = routes
        from urllib.parse import quote
        self.utils = type("U", (), {"quote": staticmethod(quote)})()

    def get(self, url, **kw):
        if url in self.routes:
            return _FakeResponse(self.routes[url])
        return _FakeResponse({"error": "not found"}, status=404)



def test_build_mac_update_sh_script():
    """macOS 升级脚本：挂载 → 覆盖 → 清属性 → 卸载 → 重启，顺序与引号都对。"""
    from amazon_translator import updater
    lines = updater._build_mac_update_sh(
        "/tmp/my x.dmg", "/Applications/AmazonTranslator.app", "/tmp")
    text = "\n".join(lines)
    assert lines[0] == "#!/bin/bash"
    assert "hdiutil attach" in text and "ditto" in text
    assert "hdiutil detach" in text and "open " in text
    # 顺序：先挂载、再覆盖、再卸载、最后重启
    assert (text.index("hdiutil attach") < text.index("ditto")
            < text.index("hdiutil detach") < text.index("open "))
    # 路径必须经 shlex.quote（防空格路径被拆词）
    assert "'/tmp/my x.dmg'" in text
    assert "/Applications/AmazonTranslator.app" in text
    # 带日志落盘，失败可追溯
    assert "AmazonTranslator-Update-mac.log" in text


def test_mac_auto_update_possible_non_mac(monkeypatch):
    from amazon_translator import updater
    monkeypatch.setattr(updater.sys, "platform", "win32")
    assert updater.mac_auto_update_possible() is False


# ---------------- v2.12.21：变体价格 / 详情页尺寸 ----------------

_TWISTER_JSON = ('{"sortedDimValuesForAllDims":{"item_package_quantity":['
    '{"indexInDimList":0,"defaultAsin":"B0HG1BQV8P",'
    '"dimensionValueState":"SELECTED","dimensionValueDisplayText":"10",'
    '"slots":[{"displayData":{"priceWithoutCurrencySymbol":"19.99"}}]},'
    '{"indexInDimList":1,"defaultAsin":"B0H5KBK61H",'
    '"dimensionValueState":"AVAILABLE","dimensionValueDisplayText":"20",'
    '"slots":[{"displayData":{"priceWithoutCurrencySymbol":"27.99"}}]}]}}')


def test_variant_price_selected_not_recommend_offer():
    """当前规格价格来自 twister SELECTED，不能抓推荐 offer 8.99。"""
    from bs4 import BeautifulSoup
    html = (
        '<script type="a-state" data-a-state=\'{"key":"desktop-twister-sort-filter-data"}\'>'
        + _TWISTER_JSON + '</script>'
        + '<span class="a-price"><span class="a-offscreen">$8.99</span></span>'
    )
    soup = BeautifulSoup(html, "lxml")
    assert _extract_price(soup, html, "B0HG1BQV8P") == "19.99"


def test_variant_price_switched_20():
    """切换到规格 20 后取 27.99。"""
    from bs4 import BeautifulSoup
    twister = _TWISTER_JSON.replace('"dimensionValueState":"SELECTED","dimensionValueDisplayText":"10"',
                                     '"dimensionValueState":"AVAILABLE","dimensionValueDisplayText":"10"') \
                    .replace('"dimensionValueState":"AVAILABLE","dimensionValueDisplayText":"20"',
                             '"dimensionValueState":"SELECTED","dimensionValueDisplayText":"20"')
    html = '<script type="a-state" data-a-state=\'{"key":"desktop-twister-sort-filter-data"}\'>' \
           + twister + '</script>'
    soup = BeautifulSoup(html, "lxml")
    assert _extract_price(soup, html, "B0H5KBK61H") == "27.99"


def test_dimensions_reject_size_spec():
    """Size / Item Width 属规格字段，不能当三围。"""
    from bs4 import BeautifulSoup
    html = (
        '<table><tr><th>Size</th><td>1 Inch</td></tr>'
        '<tr><th>Item Width</th><td>1 inches</td></tr></table>'
    )
    soup = BeautifulSoup(html, "lxml")
    assert _extract_dimensions(soup, html) == ""


def test_dimensions_accept_product_dimensions():
    """真正的 Product Dimensions 三围字段可识别。"""
    from bs4 import BeautifulSoup
    html = '<table><tr><th>Product Dimensions</th><td>8 x 6 x 1.5 inches</td></tr></table>'
    soup = BeautifulSoup(html, "lxml")
    assert _extract_dimensions(soup, html) == "8 x 6 x 1.5 inches"


# ---------------- v2.12.22：重量 / 组件 / 变体 / 评分 / 差评 ----------------

def test_extract_weight():
    from bs4 import BeautifulSoup
    html = '<table><tr><th>Item Weight</th><td>12.3 ounces</td></tr></table>'
    assert _extract_weight(BeautifulSoup(html, "lxml")) == "12.3 ounces"


def test_extract_components():
    from bs4 import BeautifulSoup
    html = ('<table><tr><th>Included Components</th>'
            '<td>10 x Alligator Clips</td></tr></table>')
    assert _extract_components(BeautifulSoup(html, "lxml")) == "10 x Alligator Clips"


def test_extract_variants_from_twister():
    from bs4 import BeautifulSoup
    twister = ('{"key":"x","sortedDimValuesForAllDims":{"item_package_quantity":['
               '{"dimensionValueDisplayText":"1"},{"dimensionValueDisplayText":"4"},'
               '{"dimensionValueDisplayText":"8"}]},'
               '"variationDisplayLabels":{"item_package_quantity":"商品包装数量"}}')
    html = '<script type="a-state" data-a-state=\'{"key":"x"}\'>' + twister + '</script>'
    v = _extract_variants(BeautifulSoup(html, "lxml"), html)
    assert v["count"] == 3
    assert v["values"] == ["1", "4", "8"]
    assert v["dim"] == "商品包装数量"


def test_extract_ratings():
    from bs4 import BeautifulSoup
    html = ('<div id="acrPopover"><span data-hook="average-star-rating">'
            '<span class="a-icon-alt">4.5 out of 5 stars</span></span></div>'
            '<span id="acrCustomerReviewText">1,234 ratings</span>')
    r = _extract_ratings(BeautifulSoup(html, "lxml"))
    assert r["avg"] == "4.5"
    assert r["count"] == "1234"


def test_parse_reviews_html_separates_negative():
    html = "<div>" * 2
    for stars, body in (("5.0", "Great product"), ("2.0", "Broke after one use")):
        html += (
            '<div data-hook="review">'
            '<span data-hook="review-star-rating"><span class="a-icon-alt">'
            + stars + ' out of 5 stars</span></span>'
            '<a data-hook="review-title">title</a>'
            '<span data-hook="review-body"><span>' + body + '</span></span>'
            '<span data-hook="review-date">January 1, 2026</span>'
            '</div>')
    html += "</div>" * 2 + "padding" * 500
    r = _parse_reviews_html(html)
    assert len(r["reviews"]) == 2
    assert len(r["negative"]) == 1 and r["negative"][0]["stars"] == "2.0"
    assert len(r["positive"]) == 1 and "Great" in r["positive"][0]["body"]


# ---------------- v2.12.44 残缺详情页保护 ----------------

def test_is_partial_detail_page_detects_title_only_page():
    # 标题有 + 首图有，但价格/尺寸/重量/评价/介绍全空 → 残缺页
    assert _is_partial_detail_page("Amazon.com: Zoon 8 Spring Clip Gripper",
                                   "", "", {"ratings": {}}, "")


def test_is_partial_detail_page_keeps_real_products():
    ex = {"weight": "11.2 ounces", "ratings": {"avg": "4.5", "count": "265"}}
    assert not _is_partial_detail_page("Some Product", "", "", ex, "")
    assert not _is_partial_detail_page("Some Product", "43.73", "", {}, "")
    assert not _is_partial_detail_page("Some Product", "", "", {}, "· Bullet one")
    # 标题为空时不判残缺（由原有"未识别到标题"逻辑处理）
    assert not _is_partial_detail_page("", "", "", {}, "")


def test_is_product_url_only_matches_dp():
    assert _is_product_url("https://www.amazon.com/dp/B0HVBXBB52")
    assert _is_product_url("https://www.amazon.com/gp/product/B0HVBXBB52")
    assert not _is_product_url("https://www.amazon.com/s?k=spring+clips")
    assert not _is_product_url("https://www.amazon.com/")


# ---------------- v2.12.46 自定义快捷键 ----------------

def test_shortcut_spec_normalize_and_reserved():
    assert sc.normalize_spec("Mod+Shift+C") == "mod+shift+c"
    assert sc.normalize_spec("shift+mod+c") == "mod+shift+c"
    assert sc.normalize_spec("escape") == "escape"
    assert sc.normalize_spec("f5") == "f5"
    # 无修饰键的普通字母 / 系统保留 / 基础编辑键一律拒绝
    assert sc.normalize_spec("c") == ""
    assert sc.normalize_spec("mod+q") == ""
    assert sc.normalize_spec("mod+v") == ""
    assert sc.normalize_spec("mod+c") == ""
    assert sc.normalize_spec("mod+shift+z") == ""
    assert sc.normalize_spec("mod+???") == ""


def test_shortcut_platform_mapping_and_display():
    # Tk 实测：字母必须大写，命名键首字母大写，标点全小写
    assert sc.spec_to_tk("mod+shift+c", "darwin") == "<Command-Shift-C>"
    assert sc.spec_to_tk("mod+shift+c", "win32") == "<Control-Shift-C>"
    assert sc.spec_to_tk("mod+comma", "darwin") == "<Command-comma>"
    assert sc.spec_to_tk("escape", "darwin") == "<Escape>"
    assert sc.spec_to_tk("f5", "darwin") == "<F5>"
    assert sc.spec_to_tk("") == ""
    assert sc.format_spec("mod+shift+c", "darwin") == "⌘⇧C"
    assert sc.format_spec("mod+shift+c", "win32") == "Ctrl+Shift+C"
    assert sc.format_spec("mod+comma", "darwin") == "⌘,"
    assert sc.format_spec("", "darwin") == "未设置"


def test_shortcut_parse_event_macos_and_windows():
    # macOS Aqua 实测 state：Command=0x8, Shift=0x1, Control=0x4, Option=0x20000
    assert sc.parse_event("C", 0x9, "darwin") == "mod+shift+c"
    assert sc.parse_event("Escape", 0x0, "darwin") == "escape"
    assert sc.parse_event("comma", 0x9, "darwin") == "mod+shift+comma"
    assert sc.parse_event("Shift_L", 0x1, "darwin") == ""
    # Windows：Control=0x4, Alt=0x8, Shift=0x1
    assert sc.parse_event("C", 0x5, "win32") == "mod+shift+c"
    assert sc.parse_event("c", 0x4, "win32") == ""  # mod+c 是保留键
    assert sc.parse_event("c", 0x6, "win32") == ""


def test_shortcut_config_merge_and_conflict():
    cfg = sc.normalize_shortcuts({
        "copy_output": "mod+shift+k",   # 与 copy_keywords 默认冲突 → 后到者让位
        "clear": "",                    # 禁用
        "cancel": "bad+key",            # 非法 → 回落默认
    })
    assert cfg["translate"] == "mod+return"
    assert cfg["copy_output"] == "mod+shift+k"
    assert cfg["copy_keywords"] == ""
    assert cfg["clear"] == ""
    assert cfg["cancel"] == "escape"
    assert sc.find_conflict("mod+shift+k", sc.DEFAULT_SHORTCUTS, "copy_output") == "copy_keywords"
    assert sc.find_conflict("mod+shift+k", sc.DEFAULT_SHORTCUTS, "copy_keywords") == ""


# ---------------- v2.12.47 关键词提示词自检 ----------------

def test_llm_prompt_examples_are_consistent():
    """提示词里的示例必须自身合规：JSON 可解析、precise 1-3 条、无重复、
    precise/main/related 全部原文连续片段、kw_zh 全覆盖。防提示词改坏带偏模型。"""
    import json
    from amazon_translator.llm import _PROMPT_TEMPLATE
    blocks = _PROMPT_TEMPLATE.split("【示例")[1:]
    assert len(blocks) >= 2
    for b in blocks:
        title = b.split("标题：", 1)[1].split("\n", 1)[0]
        raw = b.split("输出：", 1)[1].split("现在处理这条标题")[0].strip()
        obj = json.loads(raw.replace("{{", "{").replace("}}", "}"))
        tiers = ("precise", "main", "related", "similar")
        all_kw = [k for t in tiers for k in obj[t]]
        assert 1 <= len(obj["precise"]) <= 3
        assert all(obj[t] for t in tiers)
        assert len(all_kw) == len(set(all_kw))
        for t in tiers[:3]:
            for kw in obj[t]:
                assert is_verbatim(kw, title), (t, kw)
        for kw in all_kw:
            assert kw in obj["kw_zh"], kw


# ---------------- v2.12.48 批量链接 → Excel 行 ----------------

def test_batch_parse_lines_dedupe_and_tsv():
    from amazon_translator import batch as bm
    lines = bm.parse_lines(
        " https://www.amazon.com/dp/B0FNRB27V9 \n\n"
        "B0FNRB27V9\n"
        "https://www.amazon.com/dp/B0HVBXBB52\n"
    )
    assert lines == ["https://www.amazon.com/dp/B0FNRB27V9",
                     "B0FNRB27V9", "https://www.amazon.com/dp/B0HVBXBB52"]
    item = {
        "title": "Ball Valve Wrench\n1-1/2 Inch",
        "price": "12.99",
        "dimensions": "6.18 x 2.24 in",
        "weight": "2.39 ounces",
        "ratings": {"avg": "4.2", "count": "49"},
        "url": "https://www.amazon.com/dp/B0HVBXBB52",
    }
    row = bm.to_excel_row(item)
    assert len(row) == 12
    assert row[1] == "Ball Valve Wrench 1-1/2 Inch"   # 换行压平，不破 TSV
    assert "尺寸 6.18 x 2.24 in" in row[3]
    assert "重量 2.39 ounces" in row[3]
    assert "评价 4.2星/49条" in row[3]
    assert row[5] == "https://www.amazon.com/dp/B0HVBXBB52"
    assert row[7] == "12.99"
    assert row[8] == row[9] == row[10] == row[11] == ""  # 不臆造体量/销量/毛利
    tsv = bm.to_tsv([item, item])
    assert len(tsv.splitlines()) == 2
    assert all(len(ln.split("\t")) == 12 for ln in tsv.splitlines())
