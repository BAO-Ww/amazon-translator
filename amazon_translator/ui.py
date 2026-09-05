"""
亚马逊翻译 - 图形界面（v2.0 全新设计）。

设计原则：稳定 > 圆角。彻底抛弃 Canvas 自绘圆角矩形，
所有控件用原生 tkinter widget + ttk，避免 self._w 撑爆 / outline 关键字等坑。
"""
from __future__ import annotations

import os
import re
import sys
import time
import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox

from .translator import Translator
from .keywords import extract_keywords_tiered
from .amazon_scraper import fetch_title, extract_asin
from .llm import LLMClient
from . import config as app_config


# ===================== 配色 =====================
C_PAGE        = "#f4f5f7"   # 页面底色
C_CARD        = "#ffffff"   # 卡片底色
C_CARD_HOVER  = "#fafbfc"
C_BORDER      = "#e2e6ec"   # 卡片描边
C_BORDER_FT   = "#d0d6df"   # 聚焦描边
C_TEXT        = "#1f2733"   # 主文字
C_SUB         = "#8a93a4"   # 次文字
C_PLACE       = "#adb4c1"   # 占位符
C_BRAND       = "#2b6fd6"   # 主蓝
C_BRAND_HV    = "#4584e0"   # 主蓝悬停
C_BRAND_PR    = "#1f55b3"   # 主蓝按下
C_SUCCESS     = "#2e9e5b"   # 成功绿

# 三档关键词配色
C_TP_BG = "#e3f3e7"; C_TP_FG = "#1f6f3a"   # 精准·绿
C_TM_BG = "#e3edf8"; C_TM_FG = "#205494"   # 主宽·蓝
C_TR_BG = "#fdedda"; C_TR_FG = "#a95518"   # 相关·橙

# ===================== 自绘进度条 =====================
class _ProgressBar(tk.Frame):
    """自绘进度条：替代 ttk.Progressbar 避免 macOS aqua theme 下 indeterminate 模式的黑块渲染 bug。
    接口兼容 ttk.Progressbar：start() / stop() / pack() / pack_forget()。"""
    def __init__(self, parent, width=120, height=6, color="#4584e0"):
        super().__init__(parent, bg="#f4f5f7", width=width, height=height)
        self._width = width
        self._color = color
        self._running = False
        self._x = 0
        self._dx = 3
        self._after_id = None
        self._bar = tk.Frame(self, bg=color, width=30, height=height)
        self._bar.place(x=0, y=0, height=height)
        self.pack_propagate(False)

    def start(self):
        if self._running:
            return
        self._running = True
        self._after_id = self.after(30, self._animate)

    def stop(self):
        self._running = False
        if self._after_id:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        try:
            self._bar.place(x=0, y=0, width=30)
        except Exception:
            pass

    def _animate(self):
        if not self._running:
            return
        self._x += self._dx
        if self._x <= 0:
            self._x = 0
            self._dx = -self._dx
        elif self._x + 30 >= self._width:
            self._x = self._width - 30
            self._dx = -self._dx
        try:
            self._bar.place(x=self._x, y=0, width=30)
        except Exception:
            return
        self._after_id = self.after(30, self._animate)


# 跨平台字体：按平台选【单族名】。tkinter 的 font 只接受单族名，不能塞多族 tuple（v2.9 翻车教训）
if sys.platform == "darwin":
    _FONT_UI = "PingFang SC"
    _FONT_MONO = "Menlo"
else:
    _FONT_UI = "Microsoft YaHei UI"
    _FONT_MONO = "Consolas"

FONT_UI   = (_FONT_UI, 15)
FONT_H    = (_FONT_UI, 24, "bold")
FONT_SUB  = (_FONT_UI, 14)
FONT_BTN  = (_FONT_UI, 15, "bold")
FONT_BIG  = (_FONT_UI, 21, "bold")
FONT_MONO = (_FONT_MONO, 17)
FONT_CHIP = (_FONT_UI, 15)

APP_VERSION = "v2.8.7"


# ===================== 资源路径 =====================
def _resource_path(rel: str) -> str:
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, rel)
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), rel)


# ===================== 卡片工厂 =====================
def _card(parent, bg=C_CARD, bd=1, padx=14, pady=12, **kw):
    """普通白卡：用 highlightthickness 实现细描边，绝不用 Canvas"""
    return tk.Frame(
        parent, bg=bg, highlightthickness=bd, highlightbackground=C_BORDER,
        padx=padx, pady=pady, **kw,
    )


def _tier_card(parent, accent_bg, tier_bg, pady=10):
    """三档关键词卡：左侧带 3px 竖直色条（视觉上的'圆角'起点）"""
    wrap = tk.Frame(
        parent, bg=tier_bg,
        highlightthickness=1, highlightbackground=C_BORDER,
        padx=14, pady=pady,
    )
    bar = tk.Frame(wrap, bg=accent_bg, width=3)
    bar.pack(side="left", fill="y", padx=(0, 12), pady=2)
    body = tk.Frame(wrap, bg=tier_bg)
    body.pack(side="left", fill="both", expand=True)
    return wrap, body


# ===================== 主按钮（不用 Canvas） =====================
def _primary_button(parent, text, command, width=None):
    """主蓝按钮：tk.Button flat，无需 Canvas 自绘"""
    btn = tk.Button(
        parent, text=text, command=command,
        bg=C_BRAND, fg="#ffffff",
        activebackground=C_BRAND_PR, activeforeground="#ffffff",
        relief="flat", bd=0, highlightthickness=0,
        font=FONT_BTN, padx=20, pady=8, cursor="hand2",
        width=width,
    )

    def on_enter(_):
        try: btn.configure(bg=C_BRAND_HV)
        except Exception: pass

    def on_leave(_):
        try: btn.configure(bg=C_BRAND)
        except Exception: pass

    btn.bind("<Enter>", on_enter)
    btn.bind("<Leave>", on_leave)
    return btn


def _ghost_button(parent, text, command, width=None):
    """次按钮：白底+蓝字+细边"""
    btn = tk.Button(
        parent, text=text, command=command,
        bg="#ffffff", fg=C_BRAND,
        activebackground="#eef2f7", activeforeground=C_BRAND_PR,
        relief="flat", bd=0, highlightthickness=1,
        highlightbackground=C_BORDER,
        font=(_FONT_UI, 15), padx=16, pady=6, cursor="hand2",
        width=width,
    )

    def on_enter(_):
        try: btn.configure(bg=C_CARD_HOVER)
        except Exception: pass

    def on_leave(_):
        try: btn.configure(bg="#ffffff")
        except Exception: pass

    btn.bind("<Enter>", on_enter)
    btn.bind("<Leave>", on_leave)
    return btn


def _inline_link(parent, text, command, color=C_BRAND):
    """蓝色文字链接"""
    lbl = tk.Label(
        parent, text=text, bg=C_CARD, fg=color,
        font=(_FONT_UI, 15), cursor="hand2",
    )

    def _go(_):
        command()

    lbl.bind("<Button-1>", _go)
    return lbl


# ===================== Chip =====================
def _chip(parent, text, bg, fg, on_click=None, copy_text=None):
    """色块 chip：tk.Button flat，bg=tier 颜色，hover 加深。
    text=显示文本（可含中文翻译），copy_text=点击后复制的文本（默认=text）。
    注意：内层回调函数不能叫 on_click（会遮盖外层参数，导致无限递归不触发实际复制）。"""
    btn = tk.Button(
        parent, text=text,
        bg=bg, fg=fg,
        activebackground=bg, activeforeground=fg,
        relief="flat", bd=0, highlightthickness=0,
        font=FONT_CHIP, padx=12, pady=4, cursor="hand2",
        justify="left",
    )
    _copy = copy_text if copy_text is not None else text

    def _handler(_evt):
        if on_click:
            try:
                on_click(btn, _copy, text)
            except Exception:
                pass

    btn.bind("<Button-1>", _handler)

    darker = _darker(bg, 0.9)

    def on_enter(_):
        try: btn.configure(bg=darker)
        except Exception: pass

    def on_leave(_):
        try: btn.configure(bg=bg)
        except Exception: pass

    btn.bind("<Enter>", on_enter)
    btn.bind("<Leave>", on_leave)
    return btn


def _darker(hex_color: str, factor: float = 0.9) -> str:
    try:
        h = hex_color.lstrip("#")
        r = max(0, int(int(h[0:2], 16) * factor))
        g = max(0, int(int(h[2:4], 16) * factor))
        b = max(0, int(int(h[4:6], 16) * factor))
        return f"#{r:02x}{g:02x}{b:02x}"
    except Exception:
        return hex_color


# ===================== App =====================
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.translator = Translator(source="auto", target="zh-CN")
        self.llm_client = None
        self._init_llm()

        self._job_q: queue.Queue = queue.Queue()
        self._busy = False
        self._auto_timer = None
        self._auto_last = ""
        self._realtime = tk.BooleanVar(value=True)
        self._heartbeat = time.time()
        self._watchdog_stop = threading.Event()
        self._watchdog_started = False
        self._hang_reported = False
        self._all_keywords: list[str] = []
        self._status_clear_after = None

        self._build_window()
        self._build()

        self.root.after(120, self._poll_jobs)
        self.root.after(1000, self._heartbeat_tick)
        self.root.bind("<Control-Return>", lambda e: self.do_translate_now())
        # mainloop 第一次 tick 后再启 watchdog（避免 import/测试期线程残留）
        self.root.after(50, self._start_watchdog)

    # -------------------- 窗口 --------------------
    def _build_window(self):
        self.root.title(f"亚马逊翻译 · {APP_VERSION}")
        self.root.configure(bg=C_PAGE)
        self.root.geometry("1180x720")
        self.root.minsize(1000, 600)

        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

        # 图标：Windows 用 .ico（iconbitmap），macOS 用 PNG（iconphoto，Dock 图标）
        if sys.platform == "darwin":
            png = _resource_path("assets/icon_square.png")
            if not os.path.exists(png):
                png = _resource_path("assets/icon.png")
            if os.path.exists(png):
                try:
                    self.root.iconphoto(True, tk.PhotoImage(file=png))
                except Exception:
                    pass
        else:
            ico = _resource_path("assets/icon.ico")
            if os.path.exists(ico):
                try:
                    self.root.iconbitmap(default=ico)
                except Exception:
                    pass

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_close(self):
        try:
            self._watchdog_stop.set()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    # -------------------- 整体布局 --------------------
    def _build(self):
        # 用 grid 划四段：header(0) / URL 行(1) / 双栏(2, 矮) / 关键词区(3) / 操作栏(4)
        # 但为简化做成 pack 流式
        self._build_header()
        self._build_url_row()
        self._build_body()
        self._build_keyword_section()
        self._build_footer()

    # -------------------- Header --------------------
    def _build_header(self):
        header = tk.Frame(self.root, bg=C_CARD, height=42)
        header.pack(fill="x", padx=0, pady=0)
        header.pack_propagate(False)

        # 左侧：小标识（只一行小字，不占面积）
        tk.Label(
            header, text="亚马逊翻译",
            bg=C_CARD, fg=C_TEXT,
            font=(_FONT_UI, 15, "bold"),
        ).pack(side="left", padx=(18, 0), pady=10)

        # 右侧（最右先 pack，其余向左排）
        right = tk.Frame(header, bg=C_CARD)
        right.pack(side="right", padx=18, pady=8)

        # 词数挪到这里（替代原翻译按钮位置）
        self.word_count_lbl = tk.Label(
            right, text="0 词", bg=C_CARD, fg=C_SUB, font=FONT_SUB,
            width=8, anchor="e",
        )
        self.word_count_lbl.pack(side="right", padx=(12, 0))

        # 状态条
        self._status_lbl = tk.Label(
            right, text="", bg=C_CARD, fg=C_SUCCESS, font=FONT_SUB,
            width=18, anchor="e",
        )
        self._status_lbl.pack(side="right", padx=(0, 12))

        # 翻译进度条（默认隐藏；翻译时显示并持续转圈，让用户明确知道"在跑"）
        # 自绘进度条：替代 ttk.Progressbar，避免 macOS aqua theme 下 indeterminate 模式的黑块渲染 bug
        self._progress = _ProgressBar(right, width=90, height=6)
        self._progress.pack(side="right", padx=(0, 6))
        self._progress.pack_forget()

        # API 状态（点击可改 key）
        self._api_lbl = tk.Label(
            right, text="", bg=C_CARD, fg=C_SUB, font=FONT_SUB, cursor="hand2",
        )
        self._api_lbl.pack(side="right", padx=(0, 12))
        self._api_lbl.bind("<Button-1>", lambda e: self._open_settings())

        # 实时翻译开关
        tk.Checkbutton(
            right, text="实时翻译", variable=self._realtime,
            bg=C_CARD, fg=C_TEXT, activebackground=C_CARD,
            selectcolor=C_CARD, font=FONT_SUB, relief="flat", bd=0, highlightthickness=0,
        ).pack(side="right", padx=(0, 12))

        # 细灰线分隔
        tk.Frame(self.root, bg=C_BORDER, height=1).pack(fill="x")

        self._refresh_api_status()

    # -------------------- URL 输入行 --------------------
    def _build_url_row(self):
        row = tk.Frame(self.root, bg=C_PAGE)
        row.pack(fill="x", padx=18, pady=(8, 0))

        tk.Label(
            row, text="链接 / ASIN", bg=C_PAGE, fg=C_SUB,
            font=(_FONT_UI, 14),
        ).pack(side="left", padx=(0, 8))

        self._url_var = tk.StringVar()
        self._url_entry = tk.Entry(
            row, textvariable=self._url_var,
            font=(_FONT_MONO, 17), relief="flat", bd=0,
            highlightthickness=1, highlightbackground=C_BORDER,
            bg="#ffffff", fg=C_TEXT,
        )
        self._url_entry.pack(side="left", fill="x", expand=True, ipady=5)
        self._url_entry.insert(0, "粘贴亚马逊商品链接或 ASIN，回车自动取标题")
        self._url_entry.configure(fg=C_PLACE)
        self._url_entry._placeholder_on = True
        self._url_entry._placeholder_text = "粘贴亚马逊商品链接或 ASIN，回车自动取标题"
        self._url_entry.bind("<FocusIn>", self._on_url_focus_in)
        self._url_entry.bind("<FocusOut>", self._on_url_focus_out)
        self._url_entry.bind("<Return>", lambda e: self._fetch_from_url())

        # 取标题按钮
        _primary_button(row, "取标题并翻译", self._fetch_from_url, width=10).pack(side="left", padx=(8, 0))

    def _on_url_focus_in(self, _e=None):
        e = self._url_entry
        if getattr(e, "_placeholder_on", False):
            e.delete(0, "end")
            e._placeholder_on = False
            e.configure(fg=C_TEXT)

    def _on_url_focus_out(self, _e=None):
        e = self._url_entry
        if not e.get().strip():
            e._placeholder_on = True
            e.insert(0, e._placeholder_text)
            e.configure(fg=C_PLACE)

    def _fetch_from_url(self):
        url = self._url_var.get().strip()
        # 占位符文本过滤
        if not url or url == self._url_entry._placeholder_text:
            self._flash_status("请先粘贴链接或 ASIN", color=C_BRAND_PR)
            return
        if self._busy:
            self._flash_status("上一个任务进行中…", color=C_BRAND_PR)
            return
        self._auto_last = url
        self._submit_job("fetch", url)
        # 清空输入位（保留占位符）
        self._url_var.set("")
        self._on_url_focus_out()

    # -------------------- Body --------------------
    def _build_body(self):
        body = tk.Frame(self.root, bg=C_PAGE)
        body.pack(fill="x", padx=18, pady=(10, 8))

        # 左：原文（无占位符提示；点击空白框时直接从剪贴板粘贴填入）
        self.input_text = self._make_text_box(body, label="原文", height=120)
        self.input_text.bind("<Button-1>", self._on_input_click_paste, add="+")

        # 右：译文（点击直接复制到剪贴板）
        self.output_text = self._make_text_box(body, label="译文", height=120, readonly=True)
        self.output_text.bind("<Button-1>", self._on_output_click_copy, add="+")

    def _make_text_box(self, parent, label, placeholder=None, readonly=False, height=130):
        """圆角白卡 + 左上小灰 label + Text。height 限定卡片高度（不让双栏占太多面积）。"""
        wrap = tk.Frame(parent, bg=C_PAGE)
        wrap.pack(side="left", fill="both", expand=True, padx=4)
        wrap.configure(height=height)
        wrap.pack_propagate(False)

        card = _card(wrap, bg=C_CARD, bd=1, padx=0, pady=0)
        card.pack(fill="both", expand=True)

        top = tk.Frame(card, bg=C_CARD)
        top.pack(fill="x", padx=14, pady=(8, 0))
        tk.Label(top, text=label, bg=C_CARD, fg=C_SUB, font=(_FONT_UI, 15, "bold")).pack(side="left")

        box = tk.Frame(card, bg=C_CARD)
        box.pack(fill="both", expand=True, padx=10, pady=(4, 10))

        text = tk.Text(
            box,
            font=FONT_MONO, bg=C_CARD, fg=C_TEXT,
            wrap="word", relief="flat", borderwidth=0,
            highlightthickness=0, padx=6, pady=6,
            insertbackground=C_BRAND, undo=True,
            spacing1=2, spacing3=4, height=4,
        )
        text.pack(side="left", fill="both", expand=True)

        sb = tk.Scrollbar(box, orient="vertical", command=text.yview, width=8, bd=0)
        sb.pack(side="right", fill="y")
        text.configure(yscrollcommand=sb.set)

        if readonly:
            text.configure(state="disabled")
        elif placeholder:
            text._placeholder = placeholder
            text._placeholder_on = True
            text.insert("1.0", placeholder)
            text.configure(fg=C_PLACE)
            text.bind("<FocusIn>", self._on_input_focus_in)
            text.bind("<FocusOut>", self._on_input_focus_out)
            text.bind("<<Paste>>", self._on_text_modified)
            text.bind("<KeyRelease>", self._on_text_modified)

        return text

    # -------------------- 关键词区 --------------------
    def _build_keyword_section(self):
        kw_root = tk.Frame(self.root, bg=C_PAGE)
        kw_root.pack(fill="x", padx=18, pady=(4, 6))

        head = tk.Frame(kw_root, bg=C_PAGE)
        head.pack(fill="x", pady=(2, 4))
        tk.Label(head, text="产品关键词", bg=C_PAGE, fg=C_TEXT,
                 font=(_FONT_UI, 17, "bold")).pack(side="left")
        self.kw_count_lbl = tk.Label(head, text="", bg=C_PAGE, fg=C_SUB, font=FONT_SUB)
        self.kw_count_lbl.pack(side="left", padx=(10, 0))
        self._copy_all_lbl = tk.Label(
            head, text="复制全部", bg=C_PAGE, fg=C_BRAND,
            font=(_FONT_UI, 15), cursor="hand2",
        )
        self._copy_all_lbl.pack(side="right")
        self._copy_all_lbl.bind("<Button-1>", lambda e: self._copy_all_keywords())
        self._copy_all_lbl.bind("<Enter>", lambda e: self._copy_all_lbl.configure(fg=C_BRAND_PR))
        self._copy_all_lbl.bind("<Leave>", lambda e: self._copy_all_lbl.configure(fg=C_BRAND))

        # 三档：每档 chip 用一个边框 Frame 圈起来作为"关键词组"
        self.kw_chips = {}
        for tier, label, sub, bg, fg, acc in (
            ("precise", "精准词", "直接定位这个品",  C_TP_BG, C_TP_FG, "#1f6f3a"),
            ("main",    "主宽词", "同类品一片",       C_TM_BG, C_TM_FG, "#205494"),
            ("related", "相关词", "标题中其余搜索词", C_TR_BG, C_TR_FG, "#a95518"),
        ):
            # 外层卡片（保留细边 + tier 背景）
            tier_card = tk.Frame(
                kw_root, bg=bg,
                highlightthickness=1, highlightbackground=C_BORDER,
                padx=10, pady=8,
            )
            tier_card.pack(fill="x", pady=3)

            # 档内标题行
            head_row = tk.Frame(tier_card, bg=bg)
            head_row.pack(fill="x")
            tk.Frame(head_row, bg=acc, width=3, height=12).pack(side="left", padx=(0, 6))
            tk.Label(head_row, text=label, bg=bg, fg=fg,
                     font=(_FONT_UI, 15, "bold")).pack(side="left")
            tk.Label(head_row, text="  · " + sub, bg=bg, fg=C_SUB,
                     font=FONT_SUB).pack(side="left")

            # chip group 容器（用 acc 色边框把所有 chip 圈成一组"关键词组合"）
            group_box = tk.Frame(
                tier_card, bg=bg,
                highlightthickness=1, highlightbackground=acc,
                padx=8, pady=6,
            )
            group_box.pack(fill="x", pady=(6, 0))
            self.kw_chips[tier] = group_box

    # -------------------- Footer --------------------
    def _build_footer(self):
        bar = tk.Frame(self.root, bg=C_PAGE)
        bar.pack(fill="x", padx=18, pady=(0, 12))

        left = tk.Frame(bar, bg=C_PAGE)
        left.pack(side="left")

        self._btn_copy   = _ghost_button(left, "复制译文", self.copy_output, width=8)
        self._btn_copy.pack(side="left", padx=(0, 8))
        self._btn_clear  = _ghost_button(left, "清空",     self.clear_all, width=6)
        self._btn_clear.pack(side="left", padx=(0, 8))

    # -------------------- LLM --------------------
    def _init_llm(self):
        self.llm_client = None
        key = app_config.get_api_key()
        if key:
            try:
                self.llm_client = LLMClient(key)
            except Exception:
                self.llm_client = None

    def _refresh_api_status(self):
        if self.llm_client:
            self._api_lbl.configure(text="● 大模型已连接", fg=C_SUCCESS)
        else:
            self._api_lbl.configure(text="● 未配置 API（离线模式）", fg=C_SUB)

    def _open_settings(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("API Key 设置")
        dlg.configure(bg=C_PAGE)
        dlg.geometry("560x320")
        dlg.resizable(False, False)
        try:
            dlg.grab_set()
        except Exception:
            pass

        card = _card(dlg, bd=1, padx=20, pady=20)
        card.pack(fill="both", expand=True, padx=14, pady=14)

        tk.Label(card, text="接入智谱大模型 GLM-4-Flash（永久免费）",
                 bg=C_CARD, fg=C_TEXT, font=(_FONT_UI, 20, "bold")).pack(anchor="w")
        tk.Label(card,
                 text=("在 bigmodel.cn 实名 → 控制台「API Keys」→ 创建并复制 → 粘贴到下方。\n"
                       "接入后关键词按「精准 / 主宽 / 相关」三档识别，未填写则用离线兜底。"),
                 bg=C_CARD, fg=C_SUB, justify="left", font=FONT_SUB).pack(anchor="w", pady=(6, 12))

        row = tk.Frame(card, bg=C_CARD)
        row.pack(fill="x")
        self._key_var = tk.StringVar(value=app_config.get_api_key())
        entry = tk.Entry(row, textvariable=self._key_var, show="*",
                         font=(_FONT_MONO, 17), relief="flat", bd=0,
                         highlightthickness=1, highlightbackground=C_BORDER,
                         bg="#ffffff", fg=C_TEXT)
        entry.pack(side="left", fill="x", expand=True, ipady=6)
        self._show_key = tk.BooleanVar(value=False)
        tk.Checkbutton(row, text="显示", variable=self._show_key,
                       command=lambda: entry.configure(show="" if self._show_key.get() else "*"),
                       bg=C_CARD, fg=C_SUB, activebackground=C_CARD,
                       selectcolor=C_CARD, font=FONT_SUB, relief="flat", bd=0,
                       highlightthickness=0).pack(side="left", padx=(8, 0))

        btns = tk.Frame(card, bg=C_CARD)
        btns.pack(fill="x", pady=(16, 0))

        link1 = tk.Label(btns, text="清除 Key", bg=C_CARD, fg=C_BRAND,
                         font=(_FONT_UI, 15), cursor="hand2")
        link1.pack(side="left")
        link1.bind("<Button-1>", lambda e: self._save_key("", dlg))

        _ghost_button(btns, "取消", dlg.destroy, width=6).pack(side="right", padx=(8, 0))
        _primary_button(btns, "保存",
                        command=lambda: self._save_key(self._key_var.get(), dlg),
                        width=6).pack(side="right")

    def _save_key(self, key, dlg):
        app_config.set_api_key(key)
        self._init_llm()
        self._refresh_api_status()
        try: dlg.destroy()
        except Exception: pass

    # -------------------- 输入 / 触发 --------------------
    def _on_input_focus_in(self, _e=None):
        txt = self.input_text
        if getattr(txt, "_placeholder_on", False):
            txt.delete("1.0", "end")
            txt._placeholder_on = False
            txt.configure(fg=C_TEXT)

    def _on_input_focus_out(self, _e=None):
        # 已移除占位符提示文本，失焦时不做恢复
        pass

    def _on_input_click_paste(self, _e=None):
        """点击原文框：若为空，从剪贴板读取填入并触发翻译；非空则不打扰（保留默认设光标行为）。"""
        txt = self.input_text
        is_empty = getattr(txt, "_placeholder_on", False) or not txt.get("1.0", "end").strip()
        if not is_empty:
            return
        try:
            content = self.root.clipboard_get()
        except Exception:
            return
        if not content or not content.strip():
            return
        txt.delete("1.0", "end")
        if getattr(txt, "_placeholder_on", False):
            txt._placeholder_on = False
            txt.configure(fg=C_TEXT)
        txt.insert("1.0", content)
        self._schedule_auto_translate()

    def _on_output_click_copy(self, _e=None):
        """点击译文框：复制译文到剪贴板（保留默认设光标行为，add="+"）。"""
        text = self.output_text.get("1.0", "end").strip()
        if not text or text.startswith("[翻译失败"):
            return
        self._copy_to_clipboard(text)
        self._flash_status("已复制译文")

    def _on_text_modified(self, _e=None):
        if not self._realtime.get():
            return
        if getattr(self.input_text, "_placeholder_on", False):
            return
        self._schedule_auto_translate()

    def _schedule_auto_translate(self, delay_ms: int = 600):
        if self._busy:
            return
        if self._auto_timer:
            try:
                self.root.after_cancel(self._auto_timer)
            except Exception:
                pass
            self._auto_timer = None
        self._auto_timer = self.root.after(delay_ms, self._auto_translate_now)

    def _auto_translate_now(self):
        self._auto_timer = None
        if self._busy:
            return
        text = self._get_input()
        if not text:
            return
        if text == self._auto_last:
            return
        self._auto_last = text
        s = text.strip()
        if extract_asin(s) and (s.startswith(("http://", "https://", "www.")) or re.fullmatch(r"[A-Z0-9]{10}", s)):
            self._submit_job("fetch", s)
        else:
            self._submit_job("translate", text)

    def _get_input(self) -> str:
        txt = self.input_text.get("1.0", "end").strip()
        if getattr(self.input_text, "_placeholder_on", False):
            return ""
        return txt

    def _set_output(self, text: str):
        self.output_text.configure(state="normal")
        self.output_text.delete("1.0", "end")
        self.output_text.insert("1.0", text)
        self.output_text.configure(state="disabled")
        n = len([w for w in text.split() if w])
        try:
            self.word_count_lbl.configure(text=f"{n} 词")
        except Exception:
            pass

    def do_translate_now(self):
        if self._auto_timer:
            try:
                self.root.after_cancel(self._auto_timer)
            except Exception:
                pass
            self._auto_timer = None
        text = self._get_input()
        if not text:
            self._flash_status("请先粘贴英文标题 / 商品链接", color=C_BRAND_PR)
            return
        self._auto_last = text
        s = text.strip()
        if extract_asin(s) and (s.startswith(("http://", "https://", "www.")) or re.fullmatch(r"[A-Z0-9]{10}", s)):
            self._submit_job("fetch", s)
            return
        self._submit_job("translate", text)

    def copy_output(self):
        text = self.output_text.get("1.0", "end").strip()
        if not text or text.startswith("[翻译失败"):
            self._flash_status("暂无译文可复制", color=C_BRAND_PR)
            return
        self._copy_to_clipboard(text)
        self._flash_status("已复制译文")

    def clear_all(self):
        self.input_text.delete("1.0", "end")
        self._set_output("")
        self._clear_keywords()
        self._auto_last = ""
        self._on_input_focus_out()
        self._flash_status("已清空")

    # -------------------- 关键词渲染 --------------------
    def _clear_keywords(self):
        for box in self.kw_chips.values():
            for child in box.winfo_children():
                child.destroy()
        self.kw_count_lbl.configure(text="")
        self._all_keywords = []

    def _render_keywords(self, kws_by_tier: dict, engine: str = "", kw_zh: dict | None = None):
        self._clear_keywords()
        kw_zh = kw_zh or {}
        total = sum(len(v) for v in kws_by_tier.values())
        if total == 0:
            self.kw_count_lbl.configure(text="未识别到关键词")
            return
        if engine == "llm":
            tag = "大模型精准提取"
        elif engine == "no_api_key":
            tag = "离线词典提取（未配置 API Key）"
        elif engine == "llm_empty":
            tag = "离线词典提取（大模型返回空）"
        elif engine and engine.startswith("llm_error"):
            tag = f"离线词典提取（大模型出错：{engine[10:]}）"
        else:
            tag = "离线词典提取"
        self.kw_count_lbl.configure(text=f"共 {total} 个 · 点击即复制 · {tag}")
        self._all_keywords = []
        tier_bg = {
            "precise": C_TP_BG, "main": C_TM_BG, "related": C_TR_BG,
        }
        tier_fg = {
            "precise": C_TP_FG, "main": C_TM_FG, "related": C_TR_FG,
        }
        for tier, kws in kws_by_tier.items():
            bg = tier_bg[tier]
            fg = tier_fg[tier]
            for kw in kws:
                self._make_chip(tier, kw, bg, fg, zh=kw_zh.get(kw, ""))
                self._all_keywords.append(kw)

    def _make_chip(self, tier, kw, bg, fg, zh: str = ""):
        def on_click(btn, copy_text, display_text):
            self._on_chip_click(btn, copy_text, display_text, bg, fg)

        # 显示「英文 + 中文翻译」两行；点击只复制英文
        display = f"{kw}\n{zh}" if zh else kw
        c = _chip(self.kw_chips[tier], display, bg, fg, on_click=on_click, copy_text=kw)
        c.pack(side="left", padx=4, pady=2)

    def _on_chip_click(self, btn, kw, display, original_bg, original_fg):
        self._copy_to_clipboard(kw)
        try:
            btn.configure(text="✓ 已复制", bg=C_SUCCESS, fg="#ffffff")
        except Exception:
            pass

        def restore():
            try:
                btn.configure(text=display, bg=original_bg, fg=original_fg)
            except Exception:
                pass

        self.root.after(900, restore)
        self._flash_status(f"已复制：{kw}")

    def _copy_all_keywords(self):
        if not self._all_keywords:
            return
        self._copy_to_clipboard(", ".join(self._all_keywords))
        self._flash_status(f"已复制全部 {len(self._all_keywords)} 个关键词")

    def _copy_to_clipboard(self, s: str):
        """复制到剪贴板（用户真实电脑需要 update_idletasks 落盘；沙箱会卡所以用容错包装）"""
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(s)
            self.root.update_idletasks()  # 让剪贴板内容真正写入系统剪贴板
        except Exception:
            pass

    def _flash_status(self, msg, color=C_SUCCESS):
        try:
            self._status_lbl.configure(text=msg, fg=color)
            if self._status_clear_after:
                try: self.root.after_cancel(self._status_clear_after)
                except Exception: pass
            self._status_clear_after = self.root.after(2500, lambda: self._status_lbl.configure(text=""))
        except Exception:
            pass

    # -------------------- 后台任务 --------------------
    def _submit_job(self, kind: str, payload: str):
        if self._busy:
            return
        self._busy = True
        self._flash_status("翻译中…", color=C_BRAND_PR)
        # 显示并启动进度条（覆盖原 _flash_status 2.5 秒自动清空的问题——慢翻译时也能看到在跑）
        try:
            self._progress.pack(side="right", padx=(0, 6))
            self._progress.start()
        except Exception:
            pass

        def worker():
            try:
                if kind == "translate":
                    result, kws, kw_zh, engine = self._do_translate(payload)
                    self._job_q.put(("done_translate", (result, kws, kw_zh, payload, engine)))
                    self._job_q.put(("idle", None))
                elif kind == "fetch":
                    title = fetch_title(payload)
                    self._job_q.put(("done_fetch", title))
                    # fetch 成功故意不 put idle：由 done_fetch 处理器启动 translate，translate 完成才统一 idle
            except Exception as e:
                self._job_q.put(("error", str(e)))
                self._job_q.put(("idle", None))

        threading.Thread(target=worker, daemon=True).start()

    def _do_translate(self, title: str):
        client = self.llm_client
        if client:
            try:
                translation, kws, kw_zh = client.translate_and_keywords(title)
                if translation and any(kws.values()):
                    return translation, kws, kw_zh, "llm"
                # LLM 返回空，明确告诉用户走了离线（不是静默）
                return self._fallback_with_flag(title, "llm_empty")
            except Exception as e:
                # LLM 抛错，明确告诉用户走了离线 + 错误原因（不要静默 pass）
                return self._fallback_with_flag(title, f"llm_error: {str(e)[:80]}")
        result = self.translator.translate(title)
        kws = extract_keywords_tiered(title)
        return result, kws, {}, "no_api_key"

    def _fallback_with_flag(self, title: str, reason: str):
        """LLM 失败时返回离线结果，并把失败原因塞进 engine 标记，UI 会显示出来。"""
        result = self.translator.translate(title)
        kws = extract_keywords_tiered(title)
        return result, kws, {}, reason

    def _poll_jobs(self):
        try:
            try:
                while True:
                    kind, data = self._job_q.get_nowait()
                    try:
                        self._handle_job(kind, data)
                    except Exception:
                        pass
            except queue.Empty:
                pass
        finally:
            self.root.after(120, self._poll_jobs)

    def _handle_job(self, kind, data):
        if kind == "idle":
            self._busy = False
            # 隐藏并停止进度条
            try:
                self._progress.stop()
                self._progress.pack_forget()
            except Exception:
                pass
        elif kind == "done_translate":
            result, kws, kw_zh, _src, engine = data
            self._set_output(result)
            self._render_keywords(kws, engine, kw_zh)
            self._flash_status(f"完成 · {engine}")
        elif kind == "done_fetch":
            self.input_text.delete("1.0", "end")
            self.input_text._placeholder_on = False
            self.input_text.insert("1.0", data)
            self.input_text.configure(fg=C_TEXT)
            self._auto_last = data
            # fetch 已完成，释放 busy 以启动 translate（fetch 的 worker 故意不 put idle）
            self._busy = False
            self._submit_job("translate", data)
        elif kind == "error":
            self._busy = False
            self._flash_status(f"出错了：{data}", color="#c0392b")

    # -------------------- 心跳 / 看门狗 --------------------
    def _start_watchdog(self):
        if self._watchdog_started:
            return
        self._watchdog_started = True
        t = threading.Thread(target=self._watchdog_loop, daemon=True, name="watchdog")
        t.start()

    def _heartbeat_tick(self):
        self._heartbeat = time.time()
        try:
            self.root.after(1000, self._heartbeat_tick)
        except Exception:
            pass

    def _watchdog_loop(self):
        STALL_SECONDS = 8.0
        CHECK_INTERVAL = 2.0
        while not self._watchdog_stop.wait(CHECK_INTERVAL):
            if time.time() - self._heartbeat <= STALL_SECONDS:
                self._hang_reported = False
                continue
            try:
                if not self._hang_reported:
                    self._hang_reported = True
                    from .config import config_dir
                    d = str(config_dir())
                    with open(os.path.join(d, "hang.log"), "a", encoding="utf-8") as f:
                        f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                                f"主循环疑似卡死（心跳停滞 >8s）\n")
            except Exception:
                pass


# ===================== 单实例锁 =====================
_MUTEX_NAME = "AmazonTranslator_SingleInstance_v28"
_MUTEX_HANDLE = None


def _ensure_single_instance():
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        ERROR_ALREADY_EXISTS = 183
        handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            _focus_existing_window()
            sys.exit(0)
        global _MUTEX_HANDLE
        _MUTEX_HANDLE = handle
    except Exception:
        pass


def _focus_existing_window():
    try:
        import ctypes
        user32 = ctypes.windll.user32
        SW_RESTORE = 9
        hwnd = user32.FindWindowW(None, f"亚马逊翻译 · {APP_VERSION}")
        if hwnd:
            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def main():
    _ensure_single_instance()
    root = tk.Tk()
    App(root)
    root.mainloop()
