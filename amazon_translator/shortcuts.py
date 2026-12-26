"""自定义快捷键（v2.12.46）：规范键位串 + 平台映射 + 冲突检测（纯逻辑）。

规范串跨平台存进 config.json 的 shortcuts 字典，与操作系统无关：
    "mod+return"      mod = macOS Command / Windows Control
    "mod+shift+c"     alt = macOS Option / Windows Alt
    "escape"          无修饰键仅允许 Escape / F1~F12（不抢占打字）
    ""                空串 = 禁用该动作

Tk 事件串按平台生成：<Command-Shift-C> / <Control-Shift-C> / <Escape>。

Tk 键位大小写实测（Tk 9.0 Aqua）：
- 单字母键位必须大写：<Command-Shift-C>
- 命名功能键首字母大写：<Escape> <Return> <F5>
- 标点 keysym 全小写：<Command-comma> <Command-Shift-comma>
"""
from __future__ import annotations

import re

# 动作 id、设置面板显示名、默认规范键位（按日常使用频率排序）
ACTIONS = [
    ("translate", "立即翻译 / 抓取", "mod+return"),
    ("copy_output", "复制译文", "mod+shift+c"),
    ("copy_keywords", "复制全部关键词", "mod+shift+k"),
    ("clear", "清空全部", "mod+shift+l"),
    ("cancel", "取消当前任务", "escape"),
    ("focus_input", "聚焦输入框", "mod+shift+f"),
    ("settings", "打开设置", "mod+comma"),
]
ACTION_IDS = {a[0] for a in ACTIONS}
DEFAULT_SHORTCUTS = {a[0]: a[2] for a in ACTIONS}

_MODS = ("mod", "alt", "ctrl", "shift")

# 规范键名 → Tk keysym（用于 root.bind / event_generate）
_TK_KEYSYM = {
    "return": "Return", "escape": "Escape", "tab": "Tab",
    "space": "space", "backspace": "BackSpace", "delete": "Delete",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "pageup": "Prior", "pagedown": "Next",
    "comma": "comma", "period": "period", "slash": "slash",
    "semicolon": "semicolon", "apostrophe": "apostrophe",
    "bracketleft": "bracketleft", "bracketright": "bracketright",
    "backslash": "backslash", "minus": "minus", "equal": "equal",
    "grave": "grave",
}

# 规范键名 → 界面显示
_DISPLAY_KEY = {
    "return": "Enter", "escape": "Esc", "tab": "Tab", "space": "空格",
    "backspace": "⌫", "delete": "Del", "up": "↑", "down": "↓",
    "left": "←", "right": "→", "home": "Home", "end": "End",
    "pageup": "PgUp", "pagedown": "PgDn", "comma": ",", "period": ".",
    "slash": "/", "semicolon": ";", "apostrophe": "'",
    "bracketleft": "[", "bracketright": "]", "backslash": "\\",
    "minus": "-", "equal": "=", "grave": "`",
}

# 字符 → 规范键名（录制按键时把 event.keysym 转成规范名）
_CHAR_TO_KEY = {
    ",": "comma", ".": "period", "/": "slash", ";": "semicolon",
    "'": "apostrophe", "[": "bracketleft", "]": "bracketright",
    "\\": "backslash", "-": "minus", "=": "equal", "`": "grave",
    " ": "space",
}

_MODIFIER_KEYSYMS = {
    "shift_l", "shift_r", "control_l", "control_r",
    "alt_l", "alt_r", "meta_l", "meta_r", "super_l", "super_r",
    "command", "option", "shift", "control", "alt", "meta",
}

# 系统级保留 + 会破坏输入框基础编辑的组合，一律不允许录制
_RESERVED = {
    "mod+q", "mod+w", "mod+tab", "mod+space",
    "mod+alt+escape", "mod+alt+shift+escape",
    "mod+c", "mod+v", "mod+x", "mod+a", "mod+z", "mod+shift+z",
}


def _valid_key(key: str) -> bool:
    return bool(
        re.fullmatch(r"[a-z0-9]", key)
        or key in _TK_KEYSYM
        or re.fullmatch(r"f(?:[1-9]|1[0-2])", key)
    )


def normalize_spec(spec: str) -> str:
    """把用户录到的键位串规范成跨平台形式；非法/保留返回 ""。"""
    if not spec:
        return ""
    parts = [p.strip().lower() for p in str(spec).split("+") if p.strip()]
    if not parts:
        return ""
    mods = [p for p in parts if p in _MODS]
    keys = [p for p in parts if p not in _MODS]
    if len(keys) != 1 or len(mods) != len(parts) - 1:
        return ""
    key = keys[0]
    if not _valid_key(key):
        return ""
    # 无修饰键只允许 Escape / F1~F12，避免抢占正常打字
    if not mods and key != "escape" and not re.fullmatch(r"f(?:[1-9]|1[0-2])", key):
        return ""
    ordered = [m for m in _MODS if m in mods]
    out = "+".join(ordered + [key])
    if out in _RESERVED:
        return ""
    return out


def parse_event(keysym: str, state: int, platform: str | None = None) -> str:
    """把 Tk <KeyPress> 的 keysym + state 转成规范键位串。

    macOS Aqua 实测：Command=0x8（Mod1）、Option=0x20000、Control=0x4、Shift=0x1；
    Windows/Linux：Control=0x4、Alt=0x8、Shift=0x1。
    """
    if platform is None:
        platform = "darwin" if __import__("sys").platform == "darwin" else "win32"
    ks = (keysym or "").strip().lower()
    if not ks or ks in _MODIFIER_KEYSYMS:
        return ""
    if len(ks) == 1 and ks in _CHAR_TO_KEY:
        key = _CHAR_TO_KEY[ks]
    elif ks in _TK_KEYSYM or re.fullmatch(r"[a-z0-9]", ks) or re.fullmatch(r"f(?:[1-9]|1[0-2])", ks):
        key = ks
    else:
        return ""

    state = int(state or 0)
    mods = []
    if platform == "darwin":
        if state & 0x8:
            mods.append("mod")
        if state & 0x20000:
            mods.append("alt")
        if state & 0x4:
            mods.append("ctrl")
    else:
        if state & 0x4:
            mods.append("mod")
        if state & 0x8:
            mods.append("alt")
        if state & 0x1:
            mods.append("shift")
    if platform == "darwin" and state & 0x1:
        mods.append("shift")
    return normalize_spec("+".join(mods + [key]))


def spec_to_tk(spec: str, platform: str | None = None) -> str:
    """规范键位串 → Tk root.bind() 事件序列；禁用或非法返回 ""。"""
    spec = normalize_spec(spec)
    if not spec:
        return ""
    if platform is None:
        platform = "darwin" if __import__("sys").platform == "darwin" else "win32"
    parts = spec.split("+")
    key, mods = parts[-1], parts[:-1]
    tk_mods = []
    for m in mods:
        if m == "mod":
            tk_mods.append("Command" if platform == "darwin" else "Control")
        elif m == "alt":
            tk_mods.append("Option" if platform == "darwin" else "Alt")
        elif m == "ctrl":
            tk_mods.append("Control")
        elif m == "shift":
            tk_mods.append("Shift")
    if re.fullmatch(r"[a-z]", key):
        tk_key = key.upper()
    elif key in _TK_KEYSYM:
        tk_key = _TK_KEYSYM[key]
    else:
        tk_key = key.upper() if key.startswith("f") else key
    return "<" + "-".join(tk_mods + [tk_key]) + ">"


def format_spec(spec: str, platform: str | None = None) -> str:
    """规范键位串 → 界面可读文本，如 ⌘⇧C / Ctrl+Shift+C。"""
    spec = normalize_spec(spec)
    if not spec:
        return "未设置"
    if platform is None:
        platform = "darwin" if __import__("sys").platform == "darwin" else "win32"
    parts = spec.split("+")
    key, mods = parts[-1], parts[:-1]
    names = {
        "mod": "⌘" if platform == "darwin" else "Ctrl",
        "alt": "⌥" if platform == "darwin" else "Alt",
        "ctrl": "Ctrl", "shift": "⇧" if platform == "darwin" else "Shift",
    }
    key_disp = _DISPLAY_KEY.get(key, key.upper() if re.fullmatch(r"[a-z]", key) else key)
    if key.startswith("f") and key[1:].isdigit():
        key_disp = key.upper()
    if not mods:
        return key_disp
    if platform == "darwin":
        return "".join(names[m] for m in mods) + key_disp
    return "+".join([names[m] for m in mods] + [key_disp])


def normalize_shortcuts(raw: dict | None) -> dict[str, str]:
    """把用户配置合并到默认值上：非法值忽略、空串禁用、冲突按 ACTIONS 顺序保留先到者。"""
    raw = raw if isinstance(raw, dict) else {}
    out: dict[str, str] = {}
    used: set[str] = set()
    for action, _label, default in ACTIONS:
        if action not in raw:
            spec = normalize_spec(default)
        else:
            val = raw.get(action)
            # 空串 = 用户明确禁用；非空但损坏的配置回落默认，不静默丢快捷键
            spec = "" if val is None or not str(val).strip() else (
                normalize_spec(val) or normalize_spec(default)
            )
        if spec and spec in used:
            out[action] = ""  # 冲突时先到者优先，后到者禁用
            continue
        if spec:
            used.add(spec)
        out[action] = spec
    return out


def find_conflict(spec: str, current: dict, exclude_action: str = "") -> str:
    """返回占用该键位的动作 id；未被占用返回 ""。"""
    spec = normalize_spec(spec)
    if not spec:
        return ""
    for action, _label, _default in ACTIONS:
        if action == exclude_action:
            continue
        if normalize_spec((current or {}).get(action, "")) == spec:
            return action
    return ""
