"""
亚马逊翻译 - 图形界面（v2.0 全新设计）。

设计原则：稳定 > 圆角。彻底抛弃 Canvas 自绘圆角矩形，
所有控件用原生 tkinter widget + ttk，避免 self._w 撑爆 / outline 关键字等坑。
"""
from __future__ import annotations

import os
import re
import io
import sys
import time
import base64
import queue
import subprocess
import threading
import tkinter as tk
from tkinter import ttk, messagebox, font as tkfont
from PIL import Image, ImageDraw, ImageTk

from .translator import Translator
from .keywords import extract_keywords_tiered
from .amazon_scraper import fetch_product, extract_asin
from .llm import LLMClient
from . import config as app_config
from . import __version__
from .updater import (
    check_latest, RELEASE_URL, download_update, open_in_file_manager,
    install_update, is_installed_instance, mac_auto_update_possible,
)
from .applog import setup_logger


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

# 四档关键词配色：格子与胶囊统一白底，只用文字色 + 细边框区分档位（用户要求去底色）
C_CARD_WHITE = "#ffffff"
C_TP_FG = "#1f6f3a"   # 精准·绿
C_TM_FG = "#205494"   # 主宽·蓝
C_TR_FG = "#a95518"   # 相关·橙
C_TS_FG = "#6b46b8"   # 同功能·紫
# 兼容旧引用（布局/渲染里的 *_BG 统一指白底）
C_TP_BG = C_TM_BG = C_TR_BG = C_TS_BG = C_CARD_WHITE
# 产品理解卡配色（同样去底色）
C_UND_BG = "#ffffff"; C_UND_ACC = "#2b6fd6"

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


class _Fonts:
    """命名字体管理：全部控件共享 tkfont.Font 对象，
    set_scale() 改 size 后所有原生控件即时刷新（Pill 胶囊单独 refresh_all）。"""

    # 名称 -> (基准字号, 是否粗体)；scale=1.0 即 v2.8.6 放大后的现状
    _BASE = {
        "ui":    (15, False),   # 通用 label
        "sub":   (14, False),   # 小字/说明
        "mono":  (17, False),   # 输入框（原文/译文/URL/Key）
        "head":  (15, True),    # 卡片小标题（原文/译文/三档头）
        "kwhd":  (17, True),    # 关键词区大标题
        "title": (20, True),    # 设置框标题
        "btn":   (15, True),    # 胶囊按钮文字
        "chip":  (13, False),   # 关键词胶囊文字
    }

    # 缩放 < 1.0 时这些字体自动加粗（小字号细字发虚，加粗保可读）
    _BOLD_WHEN_SMALL = ("ui", "sub", "chip")

    def __init__(self):
        # 读持久化缩放
        try:
            scale = float(app_config.load_config().get("font_scale", 1.0))
        except Exception:
            scale = 1.0
        self.scale = max(0.5, min(2.0, scale))
        self.f = {}
        for key, (base, bold) in self._BASE.items():
            self.f[key] = tkfont.Font(
                family=_FONT_UI if key != "mono" else _FONT_MONO,
                size=self._sz(base),
            )
        self._apply()

    def _sz(self, base: float) -> int:
        return max(9, round(base * self.scale))

    def _apply(self):
        for key, (base, bold) in self._BASE.items():
            weight = "bold" if (bold or (self.scale < 1.0 and key in self._BOLD_WHEN_SMALL)) else "normal"
            self.f[key].configure(size=self._sz(base), weight=weight)

    def set_scale(self, scale: float):
        self.scale = max(0.5, min(2.0, scale))
        self._apply()


_FONTS = None


def _init_fonts():
    global _FONTS
    if _FONTS is None:
        _FONTS = _Fonts()
    return _FONTS


APP_VERSION = f"v{__version__}"  # 版本号唯一出处：amazon_translator/__init__.py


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


# ===================== 胶囊（Pillow 渲染 + Canvas 文字） =====================
def _darker(hex_color: str, factor: float = 0.9) -> str:
    try:
        h = hex_color.lstrip("#")
        r = max(0, int(int(h[0:2], 16) * factor))
        g = max(0, int(int(h[2:4], 16) * factor))
        b = max(0, int(int(h[4:6], 16) * factor))
        return f"#{r:02x}{g:02x}{b:02x}"
    except Exception:
        return hex_color


class Pill:
    """胶囊按钮：Pillow 画抗锯齿胶囊背景图，Canvas 叠命名字体文字。
    - 宽高自适应文字（含多行：英文+中文两行 chip）
    - hover 自动换深色背景；flash() 做点击反馈
    - 字号缩放后 Pill.refresh_all() 全部重绘
    刻意只用 create_image + create_text，不 create_window 装 widget（避开老 Canvas 自绘坑）。"""

    _IMG: dict = {}   # (w, h, color) -> PhotoImage 缓存
    _ALL: list = []   # 存活实例注册表（refresh_all 用）

    def __init__(self, parent, text, bg, fg, font, on_click=None,
                 padx=14, pady=6, hover_bg=None):
        self.parent = parent
        self.text = text
        self.bg = bg
        self.fg = fg
        self.font = font
        self.on_click = on_click
        self.padx = padx
        self.pady = pady
        self.hover_bg = hover_bg or _darker(bg, 0.88)
        self._flashing = False
        try:
            pbg = parent.cget("bg")
        except Exception:
            pbg = C_PAGE
        self.widget = tk.Canvas(parent, highlightthickness=0, bd=0,
                                bg=pbg, cursor="hand2")
        self._rebuild()
        Pill._ALL.append(self)
        self.widget.bind("<Button-1>", lambda e: self._fire())
        self.widget.bind("<Enter>", lambda e: self._paint(self.hover_img))
        self.widget.bind("<Leave>", lambda e: self._paint(self.img))

    # ---------- 内部 ----------
    def _rebuild(self):
        lines = self.text.split("\n")
        tw = max(self.font.measure(l) for l in lines)
        th = self.font.metrics("linespace") * len(lines)
        self.w = int(tw + self.padx * 2)
        self.h = int(th + self.pady * 2)
        self.img = self._get_img(self.w, self.h, self.bg)
        self.hover_img = self._get_img(self.w, self.h, self.hover_bg)
        cv = self.widget
        cv.configure(width=self.w, height=self.h)
        cv.delete("all")
        cv.create_image(0, 0, image=self.img, anchor="nw")
        cv.create_text(self.w // 2, self.h // 2, text=self.text,
                       fill=self.fg, font=self.font, justify="center")

    @classmethod
    def _get_img(cls, w, h, color):
        key = (w, h, color)
        if key in cls._IMG:
            return cls._IMG[key]
        S = 4  # 4x 超采样 → LANCZOS 缩小，抗锯齿圆角
        img = Image.new("RGBA", (w * S, h * S), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([0, 0, w * S - 1, h * S - 1],
                            radius=(h * S) // 2, fill=color)
        img = img.resize((w, h), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        ph = tk.PhotoImage(data=base64.b64encode(buf.getvalue()))
        cls._IMG[key] = ph
        return ph

    def _paint(self, img):
        if self._flashing:
            return
        try:
            cv = self.widget
            cv.delete("all")
            cv.create_image(0, 0, image=img, anchor="nw")
            cv.create_text(self.w // 2, self.h // 2, text=self.text,
                           fill=self.fg, font=self.font, justify="center")
        except Exception:
            pass

    def _fire(self):
        if self.on_click:
            try:
                self.on_click()
            except Exception:
                pass

    # ---------- 对外 ----------
    def flash(self, text, bg, fg, ms=900):
        """点击反馈：临时换成 text/bg/fg，ms 后自动恢复。"""
        old = (self.text, self.bg, self.fg)
        self._flashing = True
        self.text, self.bg, self.fg = text, bg, fg
        try:
            self._rebuild()
        except Exception:
            pass

        def _restore():
            self.text, self.bg, self.fg = old
            self._flashing = False
            try:
                self._rebuild()
            except Exception:
                pass

        try:
            self.widget.after(ms, _restore)
        except Exception:
            _restore()

    def refresh(self):
        try:
            self._rebuild()
        except Exception:
            pass

    @classmethod
    def refresh_all(cls):
        alive = []
        for p in cls._ALL:
            try:
                if p.widget.winfo_exists():
                    alive.append(p)
            except Exception:
                pass
        cls._ALL[:] = alive
        for p in alive:
            p.refresh()


# ===================== 胶囊按钮工厂 =====================
def _primary_button(parent, text, command, width=None):
    """主蓝胶囊按钮（width 参数保留兼容旧调用点，实际自适应宽度）"""
    return Pill(parent, text, C_BRAND, "#ffffff", _FONTS.f["btn"],
                on_click=command, padx=22, pady=7)


def _ghost_button(parent, text, command, width=None):
    """白底蓝字胶囊按钮"""
    return Pill(parent, text, "#ffffff", C_BRAND, _FONTS.f["ui"],
                on_click=command, padx=18, pady=6)


def _inline_link(parent, text, command, color=C_BRAND):
    """蓝色文字链接（原生 Label）"""
    lbl = tk.Label(
        parent, text=text, bg=C_CARD, fg=color,
        font=_FONTS.f["ui"], cursor="hand2",
    )

    def _go(_):
        command()

    lbl.bind("<Button-1>", _go)
    return lbl


# ===================== Chip（关键词胶囊） =====================
def _chip(parent, text, bg, fg, on_click=None, copy_text=None):
    """关键词胶囊：显示 text（可多行），点击回调 on_click(copy_text, text)。"""
    _copy = copy_text if copy_text is not None else text
    return Pill(parent, text, bg, fg, _FONTS.f["chip"],
                on_click=(lambda: on_click(_copy, text)) if on_click else None,
                padx=12, pady=5)


# ===================== App =====================
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.log = setup_logger()
        _init_fonts()  # 命名字体就绪（读 config 的 font_scale），后续所有控件引用共享 Font 对象
        self.translator = Translator(source="auto", target="zh-CN")
        self.llm_client = None
        self._init_llm()

        self._job_q: queue.Queue = queue.Queue()
        self._busy = False
        self._job_seq = 0          # 任务序号：取消/新任务后旧 worker 的结果按序号丢弃
        self._pending_translate = False  # busy 期间有新输入：idle 后自动补翻
        self._auto_timer = None
        self._auto_last = ""
        self._realtime = tk.BooleanVar(value=True)
        self._heartbeat = time.time()
        self._watchdog_stop = threading.Event()
        self._watchdog_started = False
        self._hang_reported = False
        self._all_keywords: list[str] = []
        self._tier_pills: dict = {}   # tier -> [Pill]（当前已布局的胶囊）
        self._tier_chips: dict = {}   # tier -> [(display, fg, kw)] 胶囊规格（reflow 两遍法用）
        self._status_clear_after = None
        self._update_available = None  # 新版本号（有值时状态栏可点击下载安装包）
        self._update_downloading = False  # 下载中标志：防重复点击
        self._update_dl_path = None      # 下载完成后的文件路径

        self._build_window()
        self._build()

        self.root.after(120, self._poll_jobs)
        self.root.after(1000, self._heartbeat_tick)
        self.root.bind("<Control-Return>", lambda e: self.do_translate_now())
        # mainloop 第一次 tick 后再启 watchdog（避免 import/测试期线程残留）
        self.root.after(50, self._start_watchdog)
        # 启动 2.5s 后查更新（后台线程，失败静默——私有仓/无网络不打扰）
        self.root.after(2500, self._check_update)

    # -------------------- 窗口 --------------------
    def _build_window(self):
        self.root.title(f"亚马逊翻译 · {APP_VERSION}")
        self.root.configure(bg=C_PAGE)
        self.root.geometry("1280x840")
        self.root.minsize(1040, 660)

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
            self._progress.stop()  # 先停自绘进度条的 after 动画链，再销毁窗口
        except Exception:
            pass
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
        # 布局：顶栏(精简) / 主体左右分栏[左=原文+译文(固定窄宽) | 右=关键词三档(弹性宽)] / 底部无按钮
        self._build_header()

        main = tk.Frame(self.root, bg=C_PAGE)
        main.pack(fill="both", expand=True, padx=18, pady=(10, 4))

        # 左列：原文 + 译文（上下叠，固定窄宽——按用户红框宽度）
        left = tk.Frame(main, bg=C_PAGE, width=330)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)

        # 右列：产品关键词三档（吃剩余宽度，越宽一行能放的胶囊越多）
        right = tk.Frame(main, bg=C_PAGE)
        right.pack(side="left", fill="both", expand=True, padx=(14, 0))

        self._build_body(left)
        self._build_keyword_section(right)

    def _build_footer(self):
        pass  # 底部按钮已移除：译文点击即复制；清空=全选删除

    # -------------------- Header --------------------
    def _build_header(self):
        header = tk.Frame(self.root, bg=C_CARD, height=42)
        header.pack(fill="x", padx=0, pady=0)
        header.pack_propagate(False)

        # 左侧：小标识（只一行小字，不占面积）
        tk.Label(
            header, text="亚马逊翻译",
            bg=C_CARD, fg=C_TEXT,
            font=_FONTS.f["head"],
        ).pack(side="left", padx=(18, 0), pady=10)

        # 右侧（最右先 pack，其余向左排）
        right = tk.Frame(header, bg=C_CARD)
        right.pack(side="right", padx=18, pady=8)

        # 状态条（不限宽，长提示完整显示；2.5s 自动清空；有新版本时可点击下载安装包）
        self._status_lbl = tk.Label(
            right, text="", bg=C_CARD, fg=C_SUCCESS, font=_FONTS.f["sub"],
            anchor="e", cursor="hand2",
        )
        self._status_lbl.pack(side="right", padx=(0, 12))
        self._status_lbl.bind("<Button-1>", lambda e: self._start_update_download())

        # 更新横幅：独立标签（不与 _flash_status 共享状态栏——
        # 否则 ping 完成 / 复制完成等 flash 会把横幅顶掉，用户永远看不见）
        self._update_lbl = tk.Label(
            right, text="", bg=C_CARD, fg=C_BRAND_PR, font=_FONTS.f["sub"],
            anchor="e", cursor="hand2",
        )
        self._update_lbl.pack(side="right", padx=(0, 10))
        self._update_lbl.bind("<Button-1>", lambda e: self._start_update_download())

        # 翻译进度条（默认隐藏；翻译时显示并持续转圈，点击可取消当前翻译）
        # 自绘进度条：替代 ttk.Progressbar，避免 macOS aqua theme 下 indeterminate 模式的黑块渲染 bug
        self._progress = _ProgressBar(right, width=90, height=6)
        self._progress.pack(side="right", padx=(0, 6))
        self._progress.pack_forget()
        for _w in (self._progress, self._progress._bar):
            _w.configure(cursor="hand2")
            _w.bind("<Button-1>", lambda e: self._cancel_current_job())

        # API 状态（点击可改 key）
        self._api_lbl = tk.Label(
            right, text="", bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"], cursor="hand2",
        )
        self._api_lbl.pack(side="right", padx=(0, 12))
        self._api_lbl.bind("<Button-1>", lambda e: self._test_connection())

        # 设置入口（显式胶囊按钮：API Key / 字体大小都在里面）
        self._btn_settings = Pill(right, "⚙ 设置", "#e9eef6", C_BRAND,
                                  _FONTS.f["sub"], on_click=self._open_settings,
                                  padx=14, pady=4)
        self._btn_settings.widget.pack(side="right", padx=(0, 6))

        # 实时翻译开关
        tk.Checkbutton(
            right, text="实时翻译", variable=self._realtime,
            bg=C_CARD, fg=C_TEXT, activebackground=C_CARD,
            selectcolor=C_CARD, font=_FONTS.f["sub"], relief="flat", bd=0, highlightthickness=0,
        ).pack(side="right", padx=(0, 12))

        # 细灰线分隔
        tk.Frame(self.root, bg=C_BORDER, height=1).pack(fill="x")

        self._refresh_api_status()

    # -------------------- Body --------------------
    # 注：独立 URL 输入行已移除——直接把亚马逊链接 / ASIN 粘到原文框，
    # _auto_translate_now / do_translate_now 会自动识别并抓标题。
    def _build_body(self, parent):
        # 左列：原文（上）+ 译文（下），卡高贴合内容行数（内部无大片空白）
        self.input_text = self._make_text_box(
            parent, label="原文", text_lines=6, side="top",
            placeholder="粘贴英文标题，或直接粘贴亚马逊链接 / ASIN 自动取标题",
        )
        self.input_text.bind("<Button-1>", self._on_input_click_paste, add="+")

        self.output_text = self._make_text_box(
            parent, label="译文", text_lines=5, readonly=True, side="top",
            on_top=self._make_word_count,
        )
        self.output_text.bind("<Button-1>", self._on_output_click_copy, add="+")

    def _make_word_count(self, top):
        """译文卡头部右侧的词数。"""
        self.word_count_lbl = tk.Label(
            top, text="", bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
        )
        self.word_count_lbl.pack(side="right")

    def _make_text_box(self, parent, label, placeholder=None, readonly=False,
                       text_lines=6, side="left", on_top=None):
        """白卡 + 左上小灰 label + Text。卡拉伸填满列高（宽度由左列固定）；
        side 控制排布方向；on_top(top_frame) 在头部行右侧挂额外控件。"""
        wrap = tk.Frame(parent, bg=C_PAGE)
        wrap.pack(side=side, fill="both", expand=True, padx=4, pady=(0, 8))
        wrap.pack_propagate(False)

        card = _card(wrap, bg=C_CARD, bd=1, padx=0, pady=0)
        card.pack(fill="both", expand=True)

        top = tk.Frame(card, bg=C_CARD)
        top.pack(fill="x", padx=14, pady=(8, 0))
        tk.Label(top, text=label, bg=C_CARD, fg=C_SUB, font=_FONTS.f["head"]).pack(side="left")
        if on_top:
            try:
                on_top(top)
            except Exception:
                pass

        box = tk.Frame(card, bg=C_CARD)
        box.pack(fill="both", expand=True, padx=10, pady=(4, 10))

        text = tk.Text(
            box,
            font=_FONTS.f["mono"], bg=C_CARD, fg=C_TEXT,
            wrap="word", relief="flat", borderwidth=0,
            highlightthickness=0, padx=6, pady=6,
            insertbackground=C_BRAND, undo=True,
            spacing1=2, spacing3=4, height=text_lines,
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
    def _build_keyword_section(self, parent):
        kw_root = tk.Frame(parent, bg=C_PAGE)
        kw_root.pack(fill="both", expand=True, padx=0, pady=(2, 4))

        head = tk.Frame(kw_root, bg=C_PAGE)
        head.pack(fill="x", pady=(2, 4))
        tk.Label(head, text="产品关键词", bg=C_PAGE, fg=C_TEXT,
                 font=_FONTS.f["head"]).pack(side="left")
        self.kw_count_lbl = tk.Label(head, text="", bg=C_PAGE, fg=C_SUB, font=_FONTS.f["sub"])
        self.kw_count_lbl.pack(side="left", padx=(10, 0))
        self._copy_all_lbl = tk.Label(
            head, text="复制全部", bg=C_PAGE, fg=C_BRAND,
            font=_FONTS.f["sub"], cursor="hand2",
        )
        self._copy_all_lbl.pack(side="right")
        self._copy_all_lbl.bind("<Button-1>", lambda e: self._copy_all_keywords())
        self._copy_all_lbl.bind("<Enter>", lambda e: self._copy_all_lbl.configure(fg=C_BRAND_PR))
        self._copy_all_lbl.bind("<Leave>", lambda e: self._copy_all_lbl.configure(fg=C_BRAND))

        # 两列格子布局：铺满窗口宽度，每格注明"是什么"（v2.12.2）
        self._kw_grid = tk.Frame(kw_root, bg=C_PAGE)
        self._kw_grid.pack(fill="both", expand=True)
        self._kw_grid.columnconfigure(0, weight=1, uniform="kwcol")
        self._kw_grid.columnconfigure(1, weight=1, uniform="kwcol")
        # 行高按内容自适应（不 weight 撑满），避免格子内部大片空白
        self._kw_grid.rowconfigure(1, weight=0)
        self._kw_grid.rowconfigure(2, weight=0)

        # 产品理解卡：横跨第一行整宽（AI 第零步"读懂产品"的可视化输出）
        self._und_card = tk.Frame(
            self._kw_grid, bg=C_UND_BG,
            highlightthickness=1, highlightbackground=C_BORDER,
            padx=10, pady=7,
        )
        self._und_card.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))

        # 四档格子：2×2；标题 Pill 注明档名 + 灰字注明"是什么"
        self.kw_chips = {}
        for idx, (tier, label, sub, bg, fg, acc) in enumerate((
            ("precise", "精准词",   "是什么：标题原文里直接定位这个产品的搜索词", C_TP_BG, C_TP_FG, "#1f6f3a"),
            ("main",    "主宽词",   "是什么：同类品 / 品类 / 材质的宽泛词",       C_TM_BG, C_TM_FG, "#205494"),
            ("related", "相关词",   "是什么：标题里其余搜索词（型号/数量/特征）", C_TR_BG, C_TR_FG, "#a95518"),
            ("similar", "同功能词", "是什么：读懂产品后同类替代品的其它叫法",     C_TS_BG, C_TS_FG, "#6b46b8"),
        )):
            row, col = 1 + idx // 2, idx % 2
            tier_card = tk.Frame(
                self._kw_grid, bg=bg,
                highlightthickness=1, highlightbackground=C_BORDER,
                padx=8, pady=6,
            )
            tier_card.grid(row=row, column=col, sticky="nw",
                           padx=(0, 5) if col == 0 else (5, 0), pady=3)

            # 档内标题行：胶囊标签（acc 深底白字）+ 灰字说明
            head_row = tk.Frame(tier_card, bg=bg)
            head_row.pack(fill="x")
            Pill(head_row, label, acc, "#ffffff", _FONTS.f["sub"],
                 padx=12, pady=2).widget.pack(side="left", padx=(0, 8))
            tk.Label(head_row, text="· " + sub, bg=bg, fg=C_SUB,
                     font=_FONTS.f["sub"]).pack(side="left")

            # chip group 容器（acc 色细边框圈住关键词组）
            group_box = tk.Frame(
                tier_card, bg=bg,
                highlightthickness=1, highlightbackground=C_BORDER,
                padx=6, pady=4,
            )
            group_box.pack(fill="both", expand=True, pady=(5, 0))
            group_box.bind("<Configure>", lambda e: self._schedule_reflow())
            self.kw_chips[tier] = group_box

    # -------------------- Footer --------------------
    def _build_footer(self):
        bar = tk.Frame(self.root, bg=C_PAGE)
        bar.pack(fill="x", padx=18, pady=(0, 12))

        left = tk.Frame(bar, bg=C_PAGE)
        left.pack(side="left")

        self._btn_copy   = _ghost_button(left, "复制译文", self.copy_output, width=8)
        self._btn_copy.widget.pack(side="left", padx=(0, 8))
        self._btn_clear  = _ghost_button(left, "清空",     self.clear_all, width=6)
        self._btn_clear.widget.pack(side="left", padx=(0, 8))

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

    def _test_connection(self):
        """点击'大模型已连接'：测试连接（不打开设置），完成后显示连接的 AI 型号。
        结果走 _job_q 队列（worker 线程禁止直接操作 UI / after）。"""
        if not self.llm_client:
            self._api_lbl.configure(text="● 未配置 API（离线模式）", fg=C_SUB)
            return
        self._api_lbl.configure(text="● 测试连接中…", fg=C_BRAND_PR)
        client = self.llm_client

        def worker():
            try:
                ok = client.ping()
            except Exception:
                ok = False
            self._job_q.put(("ping_done", (ok, client.model)))

        threading.Thread(target=worker, daemon=True).start()

    # -------------------- 更新检查 --------------------
    def _check_update(self, manual: bool = False):
        """后台查最新 release；有新版走 _job_q 提示。

        - 启动 2.5s 后自动查一次；此后每 30 分钟链式重查
          （横幅只显示 10 分钟，用户错过了下一轮还会弹）
        - manual=True（设置里的「检查更新」按钮）时，没新版也给明确反馈
        失败（私有仓 404 / 无网络 / 超时）静默，不打扰。
        """
        def worker():
            try:
                latest = check_latest()
            except Exception:
                latest = None
            if latest:
                self._job_q.put(("update_found", latest))
            elif manual:
                self._job_q.put(("update_none", None))
        threading.Thread(target=worker, daemon=True).start()
        try:
            self.root.after(30 * 60 * 1000, lambda: self._check_update(False))
        except Exception:
            pass

    def _start_update_download(self):
        """状态栏点击「有新版」：直接在软件里下载安装包，不用跳网页。

        私有仓时 GitHub release 页面同事根本打不开（未登录 404），
        所以必须走软件内下载：自建代理源 → GitHub 直连（公开仓）自动降级。
        """
        if not self._update_available:
            return
        if self._update_downloading:
            self._flash_status("正在下载新版本，请稍候…")
            return

        self._update_downloading = True
        self._update_lbl.configure(text="⏬ 正在下载新版本…")
        self.log.info("开始下载新版本 v%s", self._update_available)

        def worker():
            def on_progress(got: int, total: int):
                # 进度回调在 worker 线程 → 通过队列回主线程更新（不能直接碰 UI）
                # 节流：每收到 256KB 或进度跨 1% 才投一次，避免 26MB 产生 400+ 条队列消息
                if total > 0:
                    pct = got * 100 // total
                    last = getattr(self, "_update_last_pct", -1)
                    if pct == last and got != total:
                        return
                    self._update_last_pct = pct
                self._job_q.put(("update_progress", (got, total)))
            try:
                asset = download_update(progress=on_progress, version=self._update_available)
            except Exception as e:
                self.log.warning("下载新版本异常: %s: %s", type(e).__name__, e)
                asset = None
            self._job_q.put(("update_downloaded", asset))

        threading.Thread(target=worker, daemon=True).start()

    def _open_update_page(self):
        """备用路径：直接开 release 页（代理源不可用时给用户一个手动出口）。"""
        if self._update_available:
            import webbrowser
            try:
                webbrowser.open(RELEASE_URL)
            except Exception:
                pass

    def _show_update_banner(self, latest: str):
        """独立横幅标签提示新版本（常驻不消失，点击即在软件内下载安装包）。

        历史坑：横幅曾写在共享状态栏上，ping 完成 / 复制完成等 flash_status
        会把它覆盖并 2.5s 后清空 → 用户永远看不到。独立标签根治。
        """
        self._update_available = latest
        try:
            self._update_lbl.configure(
                text=f"🆕 新版本 v{latest} 可用，点击升级")
        except Exception:
            pass
        self.log.info("发现新版本: v%s（当前 v%s）", latest, __version__)

    def _update_download_progress(self, got: int, total: int):
        """下载进度刷新（主线程）。"""
        try:
            if total > 0:
                pct = min(100, int(got * 100 / total))
                self._update_lbl.configure(
                    text=f"⏬ 下载中 {pct}%（{got // 1048576} / {total // 1048576} MB）")
            else:
                self._update_lbl.configure(
                    text=f"⏬ 下载中 {got // 1048576} MB")
        except Exception:
            pass

    def _update_download_done(self, asset):
        """下载完成：能自动装就静默升级，否则弹窗让用户手动运行安装包。"""
        self._update_downloading = False
        if not asset:
            self._flash_status("新版本下载失败，请检查网络或更新源配置", color="#c0392b")
            self.log.warning("新版本下载失败")
            # 恢复横幅让用户可以再点一次
            try:
                self._update_lbl.configure(
                    text=f"🆕 新版本 v{self._update_available} 可用，点击升级")
            except Exception:
                pass
            return

        path = str(asset.get("path") or "")
        self._update_dl_path = path
        self.log.info("新版本已下载: %s（类型 %s）", path, asset.get("kind"))

        # Windows 安装版 / macOS .app 形态 → 自动升级：杀旧实例 → 装 → 自动重开
        mac_auto = asset.get("kind") == "dmg" and mac_auto_update_possible()
        if (asset.get("kind") == "installer" and is_installed_instance()) or mac_auto:
            try:
                self._update_lbl.configure(text="⚙ 正在安装新版，软件即将关闭…")
            except Exception:
                pass
            threading.Thread(
                target=self._do_silent_install, args=(asset,), daemon=True).start()
            return

        # 便携版 / macOS dmg → 只能手动处理
        try:
            self._update_lbl.configure(text="✅ 新版本已下载，弹窗里有安装位置")
        except Exception:
            pass
        self._show_update_ready_dialog(asset)

    def _do_silent_install(self, asset):
        """静默安装（worker 线程）。

        install_update 成功后会起独立帮助进程并 os._exit(0) 让位给安装器
        （安装器要覆盖本 exe，文件被占用会失败）。
        """
        try:
            ok = install_update(asset)
        except Exception as e:
            self.log.warning("静默安装失败: %s: %s", type(e).__name__, e)
            ok = False
        if not ok:
            self._job_q.put(("update_install_failed", asset))

    def _show_update_ready_dialog(self, asset):
        """弹窗告知安装包位置，一键打开所在文件夹（便携版 / macOS 手动升级路径）。"""
        path = str(asset.get("path") or "")
        kind = str(asset.get("kind") or "")
        tip = ("请退出当前程序后运行安装包完成更新。"
               if kind == "installer"
               else "请退出当前程序后，把 dmg 里的「亚马逊翻译」拖进「应用程序」完成更新。")

        dlg = tk.Toplevel(self.root)
        dlg.title("新版本已下载")
        dlg.configure(bg=C_PAGE)
        dlg.geometry("460x210")
        dlg.resizable(False, False)
        try:
            dlg.grab_set()
        except Exception:
            pass

        card = _card(dlg, bd=1, padx=20, pady=20)
        card.pack(fill="both", expand=True, padx=14, pady=14)

        tk.Label(
            card,
            text=f"v{self._update_available} 安装包已下载完成",
            bg=C_CARD, fg=C_TEXT, font=_FONTS.f["head"],
        ).pack(anchor="w")
        tk.Label(
            card,
            text=path,
            bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            wraplength=400, justify="left",
        ).pack(anchor="w", pady=(8, 14))
        tk.Label(
            card,
            text=tip,
            bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            wraplength=400, justify="left",
        ).pack(anchor="w")

        btn_row = tk.Frame(card, bg=C_CARD)
        btn_row.pack(fill="x", pady=(16, 0))

        def do_open_folder():
            try:
                open_in_file_manager(path)
            except Exception:
                pass
            try:
                dlg.destroy()
            except Exception:
                pass

        Pill(btn_row, "打开所在文件夹", C_BRAND, "#ffffff",
              _FONTS.f["ui"], on_click=do_open_folder,
              padx=16, pady=6).widget.pack(side="left")
        Pill(btn_row, "稍后再说", "#eef1f6", C_SUB,
              _FONTS.f["ui"], on_click=lambda: dlg.destroy(),
              padx=16, pady=6).widget.pack(side="left", padx=(10, 0))

    def _open_settings(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("设置")
        dlg.configure(bg=C_PAGE)
        dlg.geometry("560x330")
        dlg.resizable(False, False)
        try:
            dlg.grab_set()
        except Exception:
            pass

        card = _card(dlg, bd=1, padx=20, pady=20)
        card.pack(fill="both", expand=True, padx=14, pady=14)

        # ---- 字体大小（胶囊按钮组，选中态高亮，即时生效） ----
        fs_row = tk.Frame(card, bg=C_CARD)
        fs_row.pack(fill="x")
        tk.Label(fs_row, text="字体大小", bg=C_CARD, fg=C_TEXT,
                 font=_FONTS.f["ui"]).pack(side="left", padx=(0, 12))
        self._scale_var = tk.StringVar(value={
            0.7: "极小", 0.85: "小", 1.0: "标准", 1.15: "大", 1.3: "特大",
        }.get(_FONTS.scale, "标准"))
        self._scale_pills = {}
        self._scale_row = fs_row
        self._build_scale_pills()

        # ---- 更新源（自建代理地址；仓库转私有时靠它才能自动更新 + 下载） ----
        tk.Frame(card, bg=C_CARD, height=18).pack(fill="x")

        tk.Label(card, text="更新源", bg=C_CARD, fg=C_TEXT,
                 font=_FONTS.f["ui"]).pack(anchor="w")
        tk.Label(
            card,
            text="已内置默认更新源（仓库转私有后也能查版本、直接下载安装包）。"
                 "换自建代理就填这里；清空 = 只走 GitHub 直连（仅公开仓可用）。",
            bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            wraplength=480, justify="left",
        ).pack(anchor="w", pady=(2, 6))

        src_row = tk.Frame(card, bg=C_CARD)
        src_row.pack(fill="x")
        self._update_src_var = tk.StringVar(value=app_config.get_update_source())
        entry = tk.Entry(
            src_row, textvariable=self._update_src_var,
            font=_FONTS.f["sub"], bg="#ffffff", fg=C_TEXT,
            relief="solid", bd=1, highlightthickness=1,
            highlightcolor=C_BRAND, highlightbackground=C_BORDER,
        )
        entry.pack(side="left", fill="x", expand=True, ipady=4)
        Pill(src_row, "保存并测试", C_BRAND, "#ffffff",
              _FONTS.f["sub"], on_click=self._save_update_source,
              padx=12, pady=5).widget.pack(side="left", padx=(8, 0))
        Pill(src_row, "恢复默认", C_BORDER, C_TEXT,
              _FONTS.f["sub"], on_click=self._reset_update_source,
              padx=12, pady=5).widget.pack(side="left", padx=(6, 0))
        Pill(src_row, "检查更新", "#eef3ff", C_BRAND,
              _FONTS.f["sub"], on_click=lambda: self._check_update(True),
              padx=12, pady=5).widget.pack(side="left", padx=(6, 0))

        self._settings_hint = tk.Label(
            card, text="", bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            anchor="w", wraplength=480, justify="left",
        )
        self._settings_hint.pack(fill="x", pady=(6, 0))

    def _reset_update_source(self):
        """恢复默认更新源（删除本地配置项，回落到内置代理地址）。"""
        app_config.reset_update_source()
        self._update_src_var.set(app_config.get_update_source())
        self._settings_hint.configure(
            text=f"已恢复默认更新源：{app_config.get_update_source()}", fg=C_SUCCESS)

    def _save_update_source(self):
        """保存更新源地址并立即测试连通性（后台线程，结果回主线程）。"""
        url = (self._update_src_var.get() or "").strip().rstrip("/")
        app_config.set_update_source(url)
        self._settings_hint.configure(text="已保存，正在测试…", fg=C_SUB)

        def worker():
            try:
                import requests
                from .updater import _proxy_headers
                if not url:
                    # 清空 = 恢复默认更新源，测一下默认地址通不通
                    url2 = app_config.get_update_source()
                    r = requests.get(f"{url2}/version", timeout=8.0, headers=_proxy_headers())
                    if r.status_code == 200:
                        data = r.json() or {}
                        ok = True
                        msg = f"✓ 已恢复默认更新源，连接成功（最新 v{data.get('version', '?')}）"
                    else:
                        ok = False
                        msg = f"✗ 默认更新源返回 HTTP {r.status_code}"
                else:
                    r = requests.get(f"{url}/version", timeout=8.0, headers=_proxy_headers())
                    if r.status_code == 200:
                        data = r.json() or {}
                        ok = True
                        msg = f"✓ 连接成功，代理源最新版本 v{data.get('version', '?')}"
                    else:
                        ok = False
                        msg = f"✗ 代理返回 HTTP {r.status_code}，请检查地址与密钥"
            except Exception as e:
                ok = False
                msg = f"✗ 连接失败：{type(e).__name__}: {e}"
            self._job_q.put(("settings_hint", (ok, msg)))

        threading.Thread(target=worker, daemon=True).start()

    def _build_scale_pills(self):
        """渲染字号胶囊组：选中的蓝底白字，未选中白底灰字。"""
        for w in self._scale_row.winfo_children()[1:]:  # 跳过"字体大小"label
            try: w.destroy()
            except Exception: pass
        self._scale_pills = {}
        for label, s in (("极小", 0.7), ("小", 0.85), ("标准", 1.0), ("大", 1.15), ("特大", 1.3)):
            selected = (self._scale_var.get() == label)
            pill = Pill(
                self._scale_row, label,
                bg=C_BRAND if selected else "#ffffff",
                fg="#ffffff" if selected else C_SUB,
                font=_FONTS.f["sub"],
                on_click=lambda l=label, sc=s: self._select_scale(l, sc),
                padx=16, pady=4,
            )
            pill.widget.pack(side="left", padx=(0, 8))
            self._scale_pills[label] = pill

    def _select_scale(self, label, scale):
        self._scale_var.set(label)
        self._apply_font_scale(scale)
        # 重绘选中态
        for l, p in self._scale_pills.items():
            sel = (l == label)
            p.bg = C_BRAND if sel else "#ffffff"
            p.fg = "#ffffff" if sel else C_SUB
            p.hover_bg = _darker(p.bg, 0.88)
            p.refresh()

    def _apply_font_scale(self, scale: float):
        """设置框里选字号：存 config + 命名字体即时刷新 + 胶囊全部重绘。"""
        scale = max(0.5, min(2.0, float(scale)))
        try:
            cfg = app_config.load_config()
            cfg["font_scale"] = scale
            app_config.save_config(cfg)
        except Exception:
            pass
        _FONTS.set_scale(scale)
        Pill.refresh_all()
        # 字号变了胶囊宽度也变：关键词区重新流式换行
        self._reflow_all()
        self._flash_status(f"字体已切换（{scale:.0%}）")

    # -------------------- 输入 / 触发 --------------------
    def _on_input_focus_in(self, _e=None):
        txt = self.input_text
        if getattr(txt, "_placeholder_on", False):
            txt.delete("1.0", "end")
            txt._placeholder_on = False
            txt.configure(fg=C_TEXT)

    def _on_input_focus_out(self, _e=None):
        # 空框失焦时恢复占位符提示
        txt = self.input_text
        if getattr(txt, "_placeholder", None) and not txt.get("1.0", "end").strip():
            txt._placeholder_on = True
            txt.insert("1.0", txt._placeholder)
            txt.configure(fg=C_PLACE)

    def _on_input_click_paste(self, _e=None):
        """点击原文框：剪贴板内容直接覆盖并立即翻译提取。
        智能判断：剪贴板内容和框里已有内容相同（刚粘贴过）时不覆盖——
        这时候点框通常是想编辑/选中/移动光标，不该被反复打扰。"""
        try:
            content = self.root.clipboard_get()
        except Exception:
            return
        if not content or not content.strip():
            return
        txt = self.input_text
        current = txt.get("1.0", "end").strip()
        if content.strip() == current:
            # 剪贴板没更新过：视为用户想编辑已粘贴的内容，不动
            return
        txt.delete("1.0", "end")
        if getattr(txt, "_placeholder_on", False):
            txt._placeholder_on = False
            txt.configure(fg=C_TEXT)
        txt.insert("1.0", content)
        # 直接翻译提取（不做 600ms 防抖等待）；busy 时记待办，idle 后自动补翻
        self._auto_last = content
        s = content.strip()
        if extract_asin(s) and (s.startswith(("http://", "https://", "www.")) or re.fullmatch(r"[A-Z0-9]{10}", s)):
            if self._busy:
                self._pending_translate = True
                self._auto_last = ""
            self._submit_job("fetch", s)
        else:
            if self._busy:
                self._pending_translate = True
                self._auto_last = ""
            self._submit_job("translate", content)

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
            # 翻译进行中又输入了新内容：记下待办，idle 后自动补翻（不丢输入）
            self._pending_translate = True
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

    # -------------------- 产品理解卡（全胶囊） --------------------
    def _render_understanding(self, und: dict, product_info: str = "",
                              image_url: str = "", dimensions: str = ""):
        """全胶囊展示：产品理解 / 尺寸 / 产品介绍 / 首图（可点击复制图链或图片）。"""
        und = und or {}
        fields = {
            "what": str(und.get("what", "") or "").strip(),
            "use": str(und.get("use", "") or "").strip(),
            "size": str(und.get("size", "") or "").strip(),
            "where": str(und.get("where", "") or "").strip(),
            "more": str(und.get("more", "") or "").strip(),
            "advice": str(und.get("advice", "") or "").strip(),
            "alt": str(und.get("alt", "") or "").strip(),
        }
        pinfo = (product_info or "").strip()
        if not any(fields.values()) and not pinfo and not image_url:
            try:
                self._und_card.grid_remove()
            except Exception:
                pass
            return
        for w in self._und_card.winfo_children():
            try:
                w.destroy()
            except Exception:
                pass

        # 布局：首图（左，固定 150px）+ 胶囊区（右，两栏铺满宽度）
        body = tk.Frame(self._und_card, bg=C_UND_BG)
        body.pack(fill="x")
        img_col = tk.Frame(body, bg=C_UND_BG, width=150)
        img_col.pack(side="left", fill="y", padx=(0, 12))
        img_col.pack_propagate(False)
        caps_col = tk.Frame(body, bg=C_UND_BG)
        caps_col.pack(side="left", fill="both", expand=True)
        caps_col.columnconfigure(0, weight=1, uniform="undcap")
        caps_col.columnconfigure(1, weight=1, uniform="undcap")
        cap_left = tk.Frame(caps_col, bg=C_UND_BG)
        cap_left.grid(row=0, column=0, sticky="nw", padx=(0, 8))
        cap_right = tk.Frame(caps_col, bg=C_UND_BG)
        cap_right.grid(row=0, column=1, sticky="nw", padx=(8, 0))

        # ---- 首图（点击复制图片链接 / 按钮复制图片本身）----
        self._und_image_ref = None  # 防 GC
        self._und_image_url = (image_url or "").strip()
        img_holder = tk.Frame(img_col, bg=C_UND_BG)
        img_holder.pack(fill="x")
        if self._und_image_url:
            photo = self._load_web_image(self._und_image_url, size=(140, 140))
            if photo:
                self._und_image_ref = photo
                lbl = tk.Label(img_holder, image=photo, bg=C_UND_BG, cursor="hand2")
                lbl.pack()
                lbl.bind("<Button-1>", lambda e: self._copy_und_image_url())
                Pill(img_holder, "复制图链", C_UND_ACC, "#ffffff", _FONTS.f["sub"],
                     on_click=self._copy_und_image_url, padx=8, pady=2).widget.pack(pady=(3, 0))
                # 图片本身复制到剪贴板（macOS/Windows 均可）
                Pill(img_holder, "复制图片", C_SUCCESS, "#ffffff", _FONTS.f["sub"],
                     on_click=self._copy_und_image, padx=8, pady=2).widget.pack(pady=(3, 0))
            else:
                tk.Label(img_holder, text="首图加载失败", bg=C_UND_BG, fg=C_SUB,
                         font=_FONTS.f["sub"]).pack()
                Pill(img_holder, "复制图链", C_UND_ACC, "#ffffff", _FONTS.f["sub"],
                     on_click=self._copy_und_image_url, padx=8, pady=2).widget.pack(pady=(3, 0))
        else:
            tk.Label(img_holder, text="无首图", bg=C_UND_BG, fg=C_SUB,
                     font=_FONTS.f["sub"]).pack()

        # ---- 胶囊区：理解字段 + 尺寸 + 产品介绍（两栏铺满）----
        def add_caps(parent, label, text, bg, fg):
            if not text:
                return
            row = tk.Frame(parent, bg=C_UND_BG)
            row.pack(fill="x", pady=(3, 0))
            head = Pill(row, label + "：", bg, "#ffffff", _FONTS.f["sub"], padx=8, pady=2)
            head.widget.pack(side="left", padx=(0, 5))
            pill = Pill(row, text, "#ffffff", fg, _FONTS.f["chip"],
                        on_click=lambda p=text: self._copy_to_clipboard(p),
                        padx=10, pady=4)
            pill.widget.pack(side="left")

        # 左栏：是什么 / 干什么用 / 尺寸 / 用在哪里
        add_caps(cap_left, "是什么", fields["what"], C_UND_ACC, C_UND_ACC)
        add_caps(cap_left, "干什么用", fields["use"], C_UND_ACC, C_UND_ACC)
        add_caps(cap_left, "尺寸大小", fields["size"], "#a95518", "#a95518")
        add_caps(cap_left, "用在哪里", fields["where"], C_UND_ACC, C_UND_ACC)
        # 详情页原始尺寸（如 9 x 1 x 0.8 英寸）→ 自动换算成厘米
        if dimensions:
            add_caps(cap_left, "详情页尺寸",
                     self._dimensions_with_cm(dimensions), "#a95518", "#a95518")        # 右栏：还能用在 / 选品建议 / 替代品 / 产品介绍
        add_caps(cap_right, "还能用在", fields["more"], C_UND_ACC, C_UND_ACC)
        add_caps(cap_right, "选品建议", fields["advice"], C_SUCCESS, C_SUCCESS)
        add_caps(cap_right, "替代品", fields["alt"], C_UND_ACC, C_UND_ACC)

        # 产品介绍（卖家原文，右栏逐条胶囊，可复制；最多 4 条，每条截断 90 字）
        if pinfo:
            intro_row = tk.Frame(cap_right, bg=C_UND_BG)
            intro_row.pack(fill="x", pady=(4, 0))
            Pill(intro_row, "产品介绍：", "#6b4fa0", "#ffffff", _FONTS.f["sub"],
                 padx=8, pady=2).widget.pack(side="left", padx=(0, 5))
            lines = [ln.strip().lstrip("· ").strip() for ln in pinfo.split("\n") if ln.strip()]
            for ln in lines[:4]:
                txt = ln if len(ln) <= 90 else ln[:90] + "…"
                pill = Pill(intro_row, txt, "#ffffff", "#6b4fa0", _FONTS.f["chip"],
                            on_click=lambda p=ln: self._copy_to_clipboard(p),
                            padx=10, pady=4)
                pill.widget.pack(side="left", padx=(0, 5), pady=2)

        self._und_card.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))

    @staticmethod
    def _dimensions_with_cm(text: str) -> str:
        """详情页尺寸英寸→厘米：9 x 1 x 0.8 英寸 → 9 x 1 x 0.8 英寸（约22.9 x 2.5 x 2.0厘米）。"""
        s = (text or "").strip()
        nums = re.findall(r"\d+(?:\.\d+)?", s)
        if not nums:
            return s
        if "英寸" in s or "inch" in s.lower() or '"' in s:
            cm = [round(float(n) * 2.54, 1) for n in nums[:4]]
            return s + "（约" + " x ".join(f"{c:g}" for c in cm) + "厘米）"
        return s

    def _load_web_image(self, url: str, size=(140, 140)):
        """下载首图并缩放为 PhotoImage（主线程调用，tk 图片对象需主线程创建）。"""
        try:
            import requests
            r = requests.get(url, timeout=10, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"})
            if r.status_code != 200 or not r.content:
                return None
            im = Image.open(io.BytesIO(r.content)).convert("RGB")
            im.thumbnail(size, Image.LANCZOS)
            return ImageTk.PhotoImage(im)
        except Exception as e:
            self.log.warning(f"首图下载失败: {e}")
            return None

    def _copy_und_image_url(self):
        url = getattr(self, "_und_image_url", "")
        if not url:
            self._flash_status("没有可复制的图片链接", color=C_SUB)
            return
        self._copy_to_clipboard(url)
        self._flash_status("已复制首图链接")

    def _copy_und_image(self):
        """把首图图片本身放进剪贴板（PIL → PNG → 平台粘贴板）。"""
        url = getattr(self, "_und_image_url", "")
        if not url:
            self._flash_status("没有可复制的图片", color=C_SUB)
            return
        try:
            import requests
            r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200 or not r.content:
                raise RuntimeError("图片下载失败")
            im = Image.open(io.BytesIO(r.content)).convert("RGBA")
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            png = buf.getvalue()
            if sys.platform == "darwin":
                p = "/tmp/amazon_translator_img.png"
                with open(p, "wb") as f:
                    f.write(png)
                subprocess.run(
                    ["osascript", "-e",
                     f'set the clipboard to (read (POSIX file "{p}") as «class PNGf» )'],
                    capture_output=True, timeout=10,
                )
            elif os.name == "nt":
                import win32clipboard
                buf2 = io.BytesIO()
                im.convert("RGB").save(buf2, format="BMP")
                data = buf2.getvalue()[14:]
                win32clipboard.OpenClipboard()
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32clipboard.CF_DIB, data)
                win32clipboard.CloseClipboard()
            else:
                self._copy_to_clipboard(url)
                self._flash_status("本平台不支持图片复制，已复制链接")
                return
            self._flash_status("已复制首图图片")
        except Exception as e:
            self.log.warning(f"复制图片失败: {e}")
            self._flash_status("图片复制失败，可点『复制图链』", color="#c0392b")

    # -------------------- 关键词渲染 --------------------
    def _clear_keywords(self):
        for box in self.kw_chips.values():
            for child in box.winfo_children():
                child.destroy()
        self.kw_count_lbl.configure(text="")
        self._all_keywords = []
        self._tier_chips = {}
        self._tier_pills = {}
        # 新一轮查询开始：隐藏旧的产品理解卡
        try:
            self._und_card.grid_remove()
        except Exception:
            pass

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
            "similar": C_TS_BG,
        }
        tier_fg = {
            "precise": C_TP_FG, "main": C_TM_FG, "related": C_TR_FG,
            "similar": C_TS_FG,
        }
        for tier, kws in kws_by_tier.items():
            fg = tier_fg.get(tier, C_TEXT)
            # 只收集规格（display/fg/原文），胶囊由 _reflow_tier 两遍法重建到行容器
            specs = []
            for kw in kws:
                z = kw_zh.get(kw, "")
                display = f"{kw}\n{z}" if z else kw
                specs.append((display, fg, kw))
            self._tier_chips[tier] = specs
            self._all_keywords.extend(kws)
        # 渲染后延迟再排两次（容器宽度就绪后校正；双保险防偶发空白）
        try:
            self.root.after_idle(self._reflow_all)
            self.root.after(80, self._reflow_all)
        except Exception:
            self._reflow_all()
        self._diag(f"render total={total} engine={engine}")

    # chip 可用行宽兜底值（右列弹性宽，实际以 group_box.winfo_width() 动态计算）
    _CHIP_AVAIL_W = 430

    def _reflow_tier(self, tier):
        """流式换行（两遍法）：第一遍测每颗胶囊宽度，计算分行；
        第二遍把胶囊直接创建到行容器里（master=row）。
        不用 pack(in_=row) 重定向——实测该特性在 Windows 上 Canvas 渲染失效（空框根因）。"""
        box = self.kw_chips[tier]
        bg_tier = box.cget("bg")
        specs = self._tier_chips.get(tier, [])
        try:
            avail = box.winfo_width() - 14  # 扣 group_box padx(6*2)+边框
        except Exception:
            avail = 0
        if avail < 100:
            avail = 500  # 布局未就绪时的兜底
        # 清空旧内容（行容器 + 旧胶囊）
        for w in box.winfo_children():
            try:
                w.destroy()
            except Exception:
                pass
        if not specs:
            self._tier_pills[tier] = []
            return
        # 第一遍：建到 box（不 pack）只为测宽
        widths = []
        for display, fg, kw in specs:
            tmp = Pill(box, display, "#ffffff", fg, _FONTS.f["chip"], padx=12, pady=5)
            widths.append(tmp.w)
        for w in box.winfo_children():
            try:
                w.destroy()
            except Exception:
                pass
        # 第二遍：分行重建，master=row（和能正常显示的标题胶囊同款路径）
        pills = []
        row = None
        x = 0
        for (display, fg, kw), w in zip(specs, widths):
            if row is None or (x > 0 and x + w > avail):
                row = tk.Frame(box, bg=bg_tier)
                row.pack(side="top", anchor="w")
                x = 0
            pill = Pill(row, display, "#ffffff", fg, _FONTS.f["chip"], padx=12, pady=5)
            pill.on_click = lambda p=pill, k=kw: self._on_chip_click(p, k)
            pill.widget.pack(side="left", padx=(0, 6), pady=3)
            pills.append(pill)
            x += w + 6
        self._tier_pills[tier] = pills
        self._diag(f"reflow avail={avail} pills={len(pills)} box_w={box.winfo_width()}")

    def _reflow_all(self):
        """所有档重新流式布局（窗口缩放 / 字号变化 / 渲染后调用）。"""
        try:
            n = 0
            for tier in list(self._tier_chips.keys()):
                self._reflow_tier(tier)
                n += len(self._tier_pills.get(tier, []))
            self._diag(f"reflow_all ok pills={n}")
        except Exception as e:
            self._diag(f"reflow_all ERROR: {type(e).__name__}: {e}")

    def _diag(self, msg):
        """渲染链路诊断日志：写 config_dir/render_diag.log（排查用户环境关键词空白）。"""
        try:
            from .config import config_dir
            with open(os.path.join(str(config_dir()), "render_diag.log"),
                      "a", encoding="utf-8") as f:
                f.write(time.strftime("[%m-%d %H:%M:%S] ") + msg + "\n")
        except Exception:
            pass

    def _schedule_reflow(self):
        """窗口/容器尺寸变化时的防抖重排。"""
        if getattr(self, "_reflow_after", None):
            try:
                self.root.after_cancel(self._reflow_after)
            except Exception:
                pass
        try:
            self._reflow_after = self.root.after(150, self._reflow_all)
        except Exception:
            pass

    def _on_chip_click(self, pill, kw):
        self._copy_to_clipboard(kw)
        pill.flash("✓ 已复制", C_SUCCESS, "#ffffff")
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
        self._job_seq += 1
        seq = self._job_seq  # 本任务序号：取消/新任务后旧 worker 的消息按序号丢弃
        self._flash_status("翻译中…（点击进度条取消）", color=C_BRAND_PR)
        # 显示并启动进度条（覆盖原 _flash_status 2.5 秒自动清空的问题——慢翻译时也能看到在跑）
        try:
            self._progress.pack(side="right", padx=(0, 6))
            self._progress.start()
        except Exception:
            pass

        def worker():
            try:
                if kind == "translate":
                    # payload 兼容：纯标题字符串 / (标题, 产品介绍, 首图URL)
                    if isinstance(payload, tuple):
                        title, pinfo, img_url, dims = (tuple(payload) + ("", "", "", ""))[:4]
                    else:
                        title, pinfo, img_url, dims = payload, "", "", ""
                    result, kws, kw_zh, und, engine = self._do_translate(title, pinfo)
                    self._job_q.put(("done_translate", (
                        seq, result, kws, kw_zh, und, (title, pinfo, img_url, dims), engine)))
                    self._job_q.put(("idle", (seq,)))
                elif kind == "fetch":
                    # 链接 → 抓标题 + 产品介绍 + 首图 URL
                    title, pinfo, img_url, dims = fetch_product(payload)
                    self._job_q.put(("done_fetch", (seq, title, pinfo, img_url, dims)))
                    # fetch 成功故意不 put idle：由 done_fetch 处理器启动 translate，translate 完成才统一 idle
            except Exception as e:
                self.log.warning("job[%s#%d] 异常: %s: %s", kind, seq, type(e).__name__, e)
                self._job_q.put(("error", (seq, str(e))))
                self._job_q.put(("idle", (seq,)))

        threading.Thread(target=worker, daemon=True).start()

    def _cancel_current_job(self):
        """取消进行中的翻译：序号 +1 让在途 worker 的结果被丢弃，立即恢复可输入。
        （LLM 请求本身无法中断，但结果不再落地——不白屏、不覆盖后续输入）"""
        if not self._busy:
            return
        self._job_seq += 1
        self._busy = False
        self._pending_translate = False
        try:
            self._progress.stop()
            self._progress.pack_forget()
        except Exception:
            pass
        self._flash_status("已取消", color=C_SUB)

    def _do_translate(self, title: str, product_info: str = ""):
        client = self.llm_client
        if client:
            try:
                translation, kws, kw_zh, und = client.translate_and_keywords(title, product_info)
                if translation and any(kws.values()):
                    return translation, kws, kw_zh, und, "llm"
                # LLM 返回空，明确告诉用户走了离线（不是静默）
                return self._fallback_with_flag(title, "llm_empty")
            except Exception as e:
                # LLM 抛错，明确告诉用户走了离线 + 错误原因（不要静默 pass）
                return self._fallback_with_flag(title, f"llm_error: {str(e)[:80]}")
        result = self.translator.translate(title)
        kws, kw_zh = self._offline_keywords_with_zh(title)
        return result, kws, kw_zh, {}, "no_api_key"

    def _offline_keywords_with_zh(self, title: str):
        """离线词典关键词 + 中文对照。

        离线路径没有 LLM 的 kw_zh，用内置多端点翻译器把每条关键词
        翻成中文（带本地缓存；单条失败就跳过，不给 chip 添垃圾）。
        """
        kws = extract_keywords_tiered(title)
        kw_zh: dict[str, str] = {}
        seen: set[str] = set()
        for tier_kws in kws.values():
            for kw in tier_kws:
                if kw in seen or len(seen) >= 12:
                    continue
                seen.add(kw)
                try:
                    zh = self.translator.translate(kw)
                except Exception:
                    continue
                if zh and not zh.startswith("[翻译失败]"):
                    kw_zh[kw] = zh
        return kws, kw_zh

    def _fallback_with_flag(self, title: str, reason: str):
        """LLM 失败时返回离线结果，并把失败原因塞进 engine 标记，UI 会显示出来。"""
        result = self.translator.translate(title)
        kws, kw_zh = self._offline_keywords_with_zh(title)
        return result, kws, kw_zh, {}, reason

    def _poll_jobs(self):
        try:
            try:
                while True:
                    kind, data = self._job_q.get_nowait()
                    try:
                        self._handle_job(kind, data)
                    except Exception as e:
                        self._diag(f"handle_job[{kind}] ERROR: {type(e).__name__}: {e}")
                        self.log.exception("handle_job[%s] 失败", kind)
            except queue.Empty:
                pass
        finally:
            self.root.after(120, self._poll_jobs)

    def _handle_job(self, kind, data):
        # 带序号的消息先做陈旧检查：取消/新任务后旧 worker 的结果直接丢弃
        if kind in ("done_translate", "done_fetch", "error", "idle"):
            # 格式契约：带序号的消息，data 必须是 (seq, ...) 的元组。
            # ⚠ 历史坑（v2.10.0 死机）：idle 消息曾传裸整数 seq，data[0] 抛 TypeError，
            # 异常被 _poll_jobs 的 try/except 吞掉，而 _busy 永远停在 True →
            # 之后输入什么都不翻译、进度条一直转，界面表现为"卡死"。
            # 这里做防御性解包：任何格式问题都不允许把状态机锁死（idle 尤其要复位 busy）。
            try:
                seq, data = data[0], data[1:]
            except Exception as e:
                self.log.warning("job 消息格式异常 [%s]: %s: %s", kind, type(e).__name__, e)
                if kind == "idle":
                    self._busy = False
                return
            if seq != self._job_seq:
                return  # 已取消或已被新任务取代

        if kind == "idle":
            self._busy = False
            # 隐藏并停止进度条
            try:
                self._progress.stop()
                self._progress.pack_forget()
            except Exception:
                pass
            # busy 期间用户输入过新内容：现在空闲了，自动补翻
            if self._pending_translate:
                self._pending_translate = False
                text = self._get_input()
                if text:
                    self._auto_last = text
                    s = text.strip()
                    if extract_asin(s) and (s.startswith(("http://", "https://", "www.")) or re.fullmatch(r"[A-Z0-9]{10}", s)):
                        self._submit_job("fetch", s)
                    else:
                        self._submit_job("translate", text)
        elif kind == "done_translate":
            result, kws, kw_zh, und, src_payload, engine = data
            self._set_output(result)
            # 顺序重要：_render_keywords 内部会 _clear_keywords（隐藏旧理解卡），
            # 所以必须先渲染关键词，最后再显示本次的理解卡，否则刚显示就被清掉。
            self._render_keywords(kws, engine, kw_zh)
            payload = src_payload if isinstance(src_payload, tuple) else (str(src_payload), "", "")
            title, pinfo, img_url, dims = (tuple(payload) + ("", "", "", ""))[:4]
            self._render_understanding(und, product_info=pinfo, image_url=str(img_url or ""))
            self._flash_status(f"完成 · {engine}")
        elif kind == "done_fetch":
            # data 是解包后的 (title, pinfo, img_url) —— 取字符串本身，别把元组塞进 Text
            title = str(data[0]) if data else ""
            pinfo = str(data[1]) if len(data) > 1 else ""
            img_url = str(data[2]) if len(data) > 2 else ""
            dims = str(data[3]) if len(data) > 3 else ""
            self.input_text.delete("1.0", "end")
            self.input_text._placeholder_on = False
            self.input_text.insert("1.0", title)
            self.input_text.configure(fg=C_TEXT)
            self._auto_last = title
            # fetch 已完成，释放 busy 以启动 translate（fetch 的 worker 故意不 put idle）
            self._busy = False
            self._submit_job("translate", (title, pinfo, img_url, dims))
        elif kind == "update_found":
            self._show_update_banner(data)
        elif kind == "update_none":
            # 手动「检查更新」的明确反馈：优先写进设置框提示行
            msg = f"已是最新版本 v{__version__}"
            try:
                self._settings_hint.configure(text=msg, fg=C_SUCCESS)
            except Exception:
                self._flash_status(msg)
        elif kind == "settings_hint":
            ok, msg = data
            try:
                self._settings_hint.configure(
                    text=msg, fg=C_SUCCESS if ok else "#c0392b")
            except Exception:
                pass
        elif kind == "update_progress":
            got, total = data
            self._update_download_progress(got, total)
        elif kind == "update_downloaded":
            self._update_download_done(data)
        elif kind == "update_install_failed":
            # 静默安装没起来 → 退回手动路径（弹窗让用户自己运行安装包）
            self._show_update_ready_dialog(data)
        elif kind == "ping_done":
            ok, model = data
            if ok:
                self._api_lbl.configure(text=f"● 已连接 · {model}", fg=C_SUCCESS)
                self._flash_status(f"测试成功：当前使用 {model}")
            else:
                self._api_lbl.configure(text="● 连接失败", fg="#c0392b")
                self._flash_status("连接失败，请检查网络", color="#c0392b")
        elif kind == "error":
            self._busy = False
            msg = str(data[0]) if data else "未知错误"
            self._flash_status(f"出错了：{msg}", color="#c0392b")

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
                    self.log.error("主循环疑似卡死（心跳停滞 >8s）")
            except Exception:
                pass


# ===================== 单实例锁 =====================
_MUTEX_NAME = "AmazonTranslator_SingleInstance_v28"
_MUTEX_HANDLE = None
_LOCK_FH = None  # macOS/Linux flock 句柄（保持引用防止 GC 释放锁）


def _ensure_single_instance():
    if os.name != "nt":
        # macOS / Linux：config 目录独占锁文件，锁不到 = 已有实例在跑
        try:
            import fcntl
            from .config import config_dir
            global _LOCK_FH
            _LOCK_FH = open(config_dir() / "single_instance.lock", "w")
            try:
                fcntl.flock(_LOCK_FH, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (OSError, IOError):
                sys.exit(0)  # 已有实例：静默退出
        except ImportError:
            pass
        except Exception:
            pass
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


def _set_dpi_awareness():
    """必须在 tk.Tk() 创建**之前**调用：窗口创建后再设置 DPI 感知不会生效（已建的
    窗口按旧 DPI 渲染，高分屏上模糊）。放 main() 最开头。"""
    if os.name == "nt":
        try:
            import ctypes
            try:
                # Per-Monitor V2（Win10 1703+），失败再退到 System
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


def main():
    _set_dpi_awareness()  # 必须在 Tk() 之前（晚了高 DPI 屏模糊）
    setup_logger()
    _ensure_single_instance()
    root = tk.Tk()
    App(root)
    root.mainloop()
