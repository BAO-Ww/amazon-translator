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
from .keywords import extract_keywords_tiered, is_verbatim
from .amazon_scraper import fetch_product, extract_asin, fetch_image_by_title
from .webview_fetcher import (
    configure_proxy, register_tk_root, cancel_pending, fetch_cancelled,
)
from .llm import LLMClient, DEFAULT_MODEL
from . import config as app_config
from . import shortcuts as sc
from . import batch as batch_mod
from .tray import TrayIcon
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

# 四档关键词配色：档位卡白底；关键词胶囊用档位浅色底 + 深色字（v2.12.6 胶囊加回）
C_CARD_WHITE = "#ffffff"
C_TP_FG = "#1f6f3a"; C_TP_PILL = "#e2f0e8"   # 精准·绿
C_TM_FG = "#205494"; C_TM_PILL = "#e4edf8"   # 主宽·蓝
C_TR_FG = "#a95518"; C_TR_PILL = "#f9ecdc"   # 相关·橙
C_TS_FG = "#6b46b8"; C_TS_PILL = "#edeaf8"   # 同功能·紫
# 档位卡底色（白底，细边框区分格子）
C_TP_BG = C_TM_BG = C_TR_BG = C_TS_BG = C_CARD_WHITE
# 胶囊底色按档位映射（_reflow_tier 用）
_CHIP_PILL_BG = {
    "precise": C_TP_PILL, "main": C_TM_PILL,
    "related": C_TR_PILL, "similar": C_TS_PILL,
}
# 产品理解卡配色（白底）
C_UND_BG = "#ffffff"; C_UND_ACC = "#2b6fd6"
C_UND_H = 560  # 产品理解竖列初始高（v2.12.28 上下布局，可拖分隔条调整）
# v2.12.33：首图固定框（内壁 174×162，卡片约 196×180，对齐用户截图红框）
UND_IMG_BOX_W, UND_IMG_BOX_H = 174, 162

# v2.12.42：变体值中文词典——颜色/件数/常见规格，翻译前先查，不依赖网络
# 用户要求变体明细「要中文」，在线翻译慢且偶发错译（如 "1"→「第一章」），
# 本地词典命中即用，稳定且秒出。
_VARIANT_ZH = {
    # 颜色
    "green": "绿色", "black": "黑色", "gray": "灰色", "grey": "灰色",
    "red": "红色", "blue": "蓝色", "white": "白色", "yellow": "黄色",
    "orange": "橙色", "purple": "紫色", "pink": "粉色", "silver": "银色",
    "gold": "金色", "brown": "棕色", "beige": "米色", "clear": "透明",
    # 件数/单位
    "pack": "件装", "pcs": "件", "piece": "件", "pieces": "件",
    "set": "套装", "count": "数量",
}
# 颜色组合词（Green/Black 等已覆盖），带括号/连字符的用逐词替换兜底


def _variant_to_zh(text: str) -> str:
    """变体值转中文：本地词典优先 → 逐词替换 → 保留原文。纯数字不动。"""
    s = str(text or "").strip()
    if not s:
        return s
    if re.fullmatch(r"\d+(?:\.\d+)?", s):   # 纯数字（1/2/4 件数）保持原样
        return s
    low = s.lower()
    if low in _VARIANT_ZH:
        return _VARIANT_ZH[low]
    # 逐词替换："Gray (3 Pack)" → "灰色（3 件装）"、"2-arm" → "2-臂"
    out = s
    for en, zh in _VARIANT_ZH.items():
        out = re.sub(r"\b" + re.escape(en) + r"\b", zh, out, flags=re.I)
    return out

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
                 padx=14, pady=6, hover_bg=None, justify="center"):
        self.parent = parent
        self.text = text
        self.bg = bg
        self.fg = fg
        self.font = font
        self.on_click = on_click
        self.padx = padx
        self.pady = pady
        self.justify = justify  # 多行文字对齐：center 居中 / left 左对齐（长文胶囊用）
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
                       fill=self.fg, font=self.font, justify=self.justify)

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
                           fill=self.fg, font=self.font, justify=self.justify)
        except Exception:
            pass

    def _fire(self):
        if self.on_click:
            try:
                self.on_click()
            except Exception:
                pass

    # ---------- 对外 ----------
    def configure(self, text=None, bg=None, fg=None):
        """改文案/配色并立即重绘（toggle 类按钮用）。"""
        if text is not None:
            self.text = text
        if bg is not None:
            self.bg = bg
            self.hover_bg = _darker(bg, 0.88)
        if fg is not None:
            self.fg = fg
        try:
            self._rebuild()
        except Exception:
            pass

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
        # v2.12.31：抓取期间让 WKWebView 与 Tk 交替泵事件，界面不再点不动
        register_tk_root(root)
        # v2.12.31：首图 bytes 缓存——渲染时下载一次，复制/放大直接复用（复制慢的根因）
        self._image_cache: dict[str, bytes] = {}
        self.log = setup_logger()
        _init_fonts()  # 命名字体就绪（读 config 的 font_scale），后续所有控件引用共享 Font 对象
        self.translator = Translator(source="auto", target="zh-CN")
        self.llm_client = None
        self._init_llm()

        self._job_q: queue.Queue = queue.Queue()
        self._busy = False
        self._job_seq = 0          # 任务序号：取消/新任务后旧 worker 的结果按序号丢弃
        self._llm_cancel = threading.Event()   # v2.12.36：翻译阶段真取消（逐片检查）
        self._pending_translate = False  # busy 期间有新输入：idle 后自动补翻
        self._auto_timer = None
        self._auto_last = ""
        self._realtime = tk.BooleanVar(value=True)
        self._heartbeat = time.time()
        self._watchdog_stop = threading.Event()
        self._watchdog_started = False
        self._hang_reported = False
        self._last_fetch_bundle = None  # v2.12.48：最近一次链接抓取的完整结果快照
        self._all_keywords: list[str] = []
        self._tier_pills: dict = {}   # tier -> [Pill]（当前已布局的胶囊）
        self._tier_chips: dict = {}   # tier -> [(display, fg, kw)] 胶囊规格（reflow 两遍法用）
        self._reflow_widths: dict = {}  # tier -> 上次排布可用宽（防重复重排）
        self._status_clear_after = None
        self._update_available = None  # 新版本号（有值时状态栏可点击下载安装包）
        self._update_downloading = False  # 下载中标志：防重复点击
        self._update_dl_path = None      # 下载完成后的文件路径

        self._build_window()
        self._build()

        self.root.after(120, self._poll_jobs)
        self.root.after(1000, self._heartbeat_tick)
        self._bound_shortcuts: list[str] = []
        self._apply_shortcuts()
        # v2.12.49：系统托盘（点关闭只隐藏窗口，进程留后台；托盘菜单恢复/退出）
        self._tray = None
        self._wake_signal = str(app_config.config_dir() / "tray_wake.signal")
        try:  # 清理上次残留的唤醒信号，避免启动时误弹窗
            if os.path.exists(self._wake_signal):
                os.remove(self._wake_signal)
        except Exception:
            pass
        self.root.after(120, self._start_tray)
        self.root.after(400, self._poll_wake_signal)
        # mainloop 第一次 tick 后再启 watchdog（避免 import/测试期线程残留）
        self.root.after(50, self._start_watchdog)
        # 启动 2.5s 后查更新（后台线程，失败静默——私有仓/无网络不打扰）
        self.root.after(2500, self._check_update)

    # -------------------- 窗口 --------------------
    def _build_window(self):
        self.root.title(f"亚马逊翻译 · {APP_VERSION}")
        self.root.configure(bg=C_PAGE)
        # 记住上次的窗口大小/位置（v2.12.13）；配置损坏则回落默认
        saved_geo = app_config.get_window_geometry()
        try:
            self.root.geometry(saved_geo or "1720x1100")
        except Exception:
            self.root.geometry("1720x1100")
        self.root.minsize(1200, 780)
        # 运行中调整窗口也自动记住（防抖 1.5s；退出时再存一次兜底）
        self._geo_after = None

        def _remember_geometry():
            try:
                app_config.set_window_geometry(self.root.geometry())
            except Exception:
                pass

        def _on_root_configure(e):
            if e.widget is not self.root:
                return
            if self._geo_after:
                try:
                    self.root.after_cancel(self._geo_after)
                except Exception:
                    pass
            self._geo_after = self.root.after(1500, _remember_geometry)

        self._remember_geometry = _remember_geometry
        self.root.bind("<Configure>", _on_root_configure)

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

    # -------------------- 后台运行 / 托盘（v2.12.49） --------------------
    def _start_tray(self):
        """启动时挂菜单栏/托盘图标；失败则静默降级（仍可双击 App 唤醒）。"""
        if self._tray is not None:
            return
        try:
            png = _resource_path("assets/icon_square.png")
            ico = _resource_path("assets/icon.ico")
            # 托盘回调来自 AppKit / Win32 线程，统一切回 Tk 主线程执行
            self._tray = TrayIcon(
                on_show=lambda: self.root.after(0, self._restore_window),
                on_quit=lambda: self.root.after(0, self._quit_app),
                icon_png=png, icon_ico=ico,
            )
            self._tray.start()
        except Exception as e:
            self.log.warning("托盘初始化失败（不影响主程序）: %s", e)

    def _restore_window(self):
        """从后台恢复主窗口并置前；重排关键词胶囊校正宽度。"""
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(220, lambda: self.root.attributes("-topmost", False))
            self.root.after(80, self._reflow_all)
        except Exception:
            pass

    def _poll_wake_signal(self):
        """检测新实例双击 App 时留下的唤醒信号，有则恢复窗口。"""
        try:
            p = self._wake_signal
            sig = open(p, "r", encoding="utf-8").read().strip() if os.path.exists(p) else ""
            if sig and getattr(self, "_wake_sig_seen", "") != sig:
                self._wake_sig_seen = sig
                self._restore_window()
                try: os.remove(p)
                except Exception: pass
        except Exception:
            pass
        try:
            self.root.after(400, self._poll_wake_signal)
        except Exception:
            pass

    def _on_close(self):
        """点窗口关闭按钮：只隐藏窗口，进程与后台任务继续运行。"""
        try:
            self._remember_geometry()
        except Exception:
            pass
        try:
            self.root.withdraw()
        except Exception:
            pass
        self.log.info("主窗口已隐藏，程序在后台运行（托盘菜单可恢复/退出）")

    def _quit_app(self):
        """托盘菜单「退出程序」：真正清理并退出进程。"""
        try:
            self._remember_geometry()
        except Exception:
            pass
        try:
            if self._tray is not None:
                self._tray.stop()
        except Exception:
            pass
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
        # 布局：顶栏 / 主体（嵌套 PanedWindow，所有分区可拖拽调整大小）
        #   上区：原文 | 译文（左右并排）
        #   下区：产品理解竖列 | 关键词卡片列（四档在上、数据词/毛利率在下）
        #   三处分隔条：上↔下（竖）、原文↔译文（横）、理解列↔关键词列（横）
        self._build_header()

        main = tk.Frame(self.root, bg=C_PAGE)
        main.pack(fill="both", expand=True, padx=18, pady=(10, 4))

        # 主垂直分栏：上=原文/译文，下=产品理解+关键词卡（拖动中间分隔条调高度）
        self._main_pw = tk.PanedWindow(
            main, orient="vertical", bg=C_BORDER_FT,
            sashwidth=8, sashrelief="flat", bd=0,
        )
        self._main_pw.pack(fill="both", expand=True)

        top_frame = tk.Frame(self._main_pw, bg=C_PAGE)
        self._main_pw.add(top_frame, height=210)
        bottom_frame = tk.Frame(self._main_pw, bg=C_PAGE)
        self._main_pw.add(bottom_frame, stretch="always")

        self._build_body(top_frame)
        self._build_keyword_section(bottom_frame)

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
        # v2.12.31：进度条 + 取消按钮放进同一个容器，显隐时 pack 顺序不会乱
        self._busy_box = tk.Frame(right, bg=C_CARD)
        self._progress = _ProgressBar(self._busy_box, width=90, height=6)
        self._progress.pack(side="left")
        for _w in (self._progress, self._progress._bar):
            _w.configure(cursor="hand2")
            _w.bind("<Button-1>", lambda e: self._cancel_current_job())

        # 显式「取消」按钮：抓取/翻译中显示，配合
        # webview_fetcher.cancel_pending() 真中断底层 WKWebView 请求
        self._btn_cancel = Pill(
            self._busy_box, "取消", "#fde8e6", "#c0392b", _FONTS.f["sub"],
            on_click=self._cancel_current_job, padx=10, pady=3,
        )
        self._btn_cancel.widget.pack(side="left", padx=(6, 0))
        self._busy_box.pack(side="right", padx=(0, 6))
        self._busy_box.pack_forget()

        # API 状态（点击可改 key）
        self._api_lbl = tk.Label(
            right, text="", bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"], cursor="hand2",
        )
        self._api_lbl.pack(side="right", padx=(0, 12))
        self._api_lbl.bind("<Button-1>", lambda e: self._test_connection())

        # v2.12.48：批量链接入口（一次多条 /dp/ 链接 → 一键复制 Excel 行）
        Pill(right, "批量链接", "#e9eef6", C_BRAND,
             _FONTS.f["sub"], on_click=self._open_batch_dialog,
             padx=12, pady=4).widget.pack(side="right", padx=(0, 6))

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
        # 顶部并排：原文（左）+ 译文（右），中间横向分隔条可拖拽调宽度
        body_pw = tk.PanedWindow(
            parent, orient="horizontal", bg=C_BORDER_FT,
            sashwidth=8, sashrelief="flat", bd=0,
        )
        body_pw.pack(fill="both", expand=True)

        left_box = tk.Frame(body_pw, bg=C_PAGE)
        right_box = tk.Frame(body_pw, bg=C_PAGE)
        body_pw.add(left_box, stretch="always")
        body_pw.add(right_box, stretch="always")

        self.input_text = self._make_text_box(
            left_box, label="原文", text_lines=6, side="top",
            placeholder="单击空白处粘贴标题/亚马逊链接",
        )
        # v2.12.40：原文框改为「单击空白处直接粘贴」（用户指定）。
        # 原来的单击复制 / 双击粘贴已移除；点在文字上则是正常光标定位。
        self.input_text.bind("<Button-1>", self._on_input_click, add="+")

        self.output_text = self._make_text_box(
            right_box, label="译文", text_lines=5, readonly=True, side="top",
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

        # v2.12.28：改为上下布局——产品理解在上，关键词卡片放下来（下方）。
        #   中间横向分隔条可拖拽调高度（v2.12.14 全面板可拉伸）。
        content = tk.PanedWindow(
            kw_root, orient="vertical", bg=C_BORDER_FT,
            sashwidth=8, sashrelief="flat", bd=0,
        )
        content.pack(fill="both", expand=True)

        # ---- 上：产品理解竖列（初始高，内部可滚动，拖动分隔条可调高）----
        self._und_wrap = tk.Frame(content, bg=C_PAGE)
        content.add(self._und_wrap, height=C_UND_H, stretch="always")
        self._build_und_column(self._und_wrap)

        # ---- 下：关键词卡片列（全宽；标题行放关键词区顶部）----
        self._kw_wrap = tk.Frame(content, bg=C_PAGE)
        content.add(self._kw_wrap, stretch="always")

        head = tk.Frame(self._kw_wrap, bg=C_PAGE)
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

        self._kw_canvas = tk.Canvas(self._kw_wrap, bg=C_PAGE,
                                    highlightthickness=0, bd=0)
        kw_sb = tk.Scrollbar(self._kw_wrap, orient="vertical",
                             command=self._kw_canvas.yview, width=8, bd=0)
        self._kw_grid = tk.Frame(self._kw_canvas, bg=C_PAGE)
        self._kw_canvas.create_window((0, 0), window=self._kw_grid,
                                      anchor="nw", tags="grid")
        self._kw_grid.bind(
            "<Configure>",
            lambda e: self._kw_canvas.configure(
                scrollregion=self._kw_canvas.bbox("all")))
        self._kw_canvas.bind(
            "<Configure>",
            lambda e: self._kw_canvas.itemconfigure("grid", width=e.width))
        # v2.12.16：重排只跟"列宽真正变化"走。旧版把 group_box 的 <Configure>
        # 绑到 _schedule_reflow，而 _reflow_tier 自己销毁重建子胶囊又触发
        # Configure → 自激循环（日志实测每秒 30 次），主线程被反复打断。
        self._kw_canvas.bind("<Configure>", lambda e: self._schedule_reflow(), add="+")
        # v2.12.29：四档关键词改 4×1 横排格子铺满宽度（原单列右侧留白）
        for c in range(4):
            self._kw_grid.columnconfigure(c, weight=1, uniform="kwcol")

        def _on_kw_wheel(e):
            try:
                c = self._kw_canvas
                bbox = c.bbox("all")
                content_h = bbox[3] if bbox else 0
                top, bottom = c.yview()
                # v2.12.40（用户反馈）：内容已全部显示时不滚；到顶/到底不空滚
                if content_h <= c.winfo_height():
                    return
                delta = -1 if e.delta > 0 else 1
                if delta < 0 and top <= 0.001:
                    return
                if delta > 0 and bottom >= 0.999:
                    return
                c.yview_scroll(delta, "units")
            except Exception:
                pass
        self._kw_wheel = _on_kw_wheel
        self._kw_canvas.bind("<MouseWheel>", _on_kw_wheel)
        self._kw_grid.bind("<MouseWheel>", _on_kw_wheel)

        def _kw_wheel_all(e):
            # 全局滚轮：指针落在右列卡片区内才滚动（add=+ 不抢其它区域的滚轮）
            try:
                w = self.root.winfo_containing(e.x_root, e.y_root)
            except Exception:
                return
            if w is None:
                return
            base = str(self._kw_grid)
            p = str(w)
            if p == base or p.startswith(base + "."):
                _on_kw_wheel(e)

        self._kw_wheel_all = _kw_wheel_all
        self.root.bind_all("<MouseWheel>", _kw_wheel_all, add="+")

        self._kw_canvas.pack(side="left", fill="both", expand=True)
        kw_sb.pack(side="right", fill="y")

        # 四档卡片：4×1 横排格子；标题 Pill 注明档名 + 灰字注明"是什么"
        self.kw_chips = {}
        self._tier_head_rows = {}
        self._tier_cards = {}
        self._tier_rows = {}
        self._tier_cols = {}
        # v2.12.14 还原旧布局：四档关键词在上，毛利率卡在下
        # v2.12.26：卖家精灵数据词档已随在线功能一并移除
        for idx, (tier, label, sub, bg, fg, acc) in enumerate((
            ("precise", "精准词",   "标题原文直接定位产品的搜索词", C_TP_BG, C_TP_FG, "#1f6f3a"),
            ("main",    "主宽词",   "同类品 / 品类 / 材质宽泛词",   C_TM_BG, C_TM_FG, "#205494"),
            ("related", "相关词",   "其余词（型号 / 数量 / 特征）", C_TR_BG, C_TR_FG, "#a95518"),
            ("similar", "同功能词", "同类替代品的其它叫法",         C_TS_BG, C_TS_FG, "#6b46b8"),
        )):
            tier_card = tk.Frame(
                self._kw_grid, bg=bg,
                highlightthickness=1, highlightbackground=C_BORDER,
                padx=10, pady=6,
            )
            card_row, card_col = 0, idx  # 4×1：四档横排在同一行，各占一列
            tier_card.grid(row=card_row, column=card_col, sticky="nsew",
                           padx=(0, 10), pady=(0, 10))
            self._tier_cards[tier] = tier_card
            self._tier_rows[tier] = card_row
            self._tier_cols[tier] = card_col

            # 档内标题行：胶囊标签（acc 深底白字）+ 灰字说明
            head_row = tk.Frame(tier_card, bg=bg)
            head_row.pack(fill="x")
            Pill(head_row, label, acc, "#ffffff", _FONTS.f["sub"],
                 padx=12, pady=2).widget.pack(side="left", padx=(0, 8))
            tk.Label(head_row, text="· " + sub, bg=bg, fg=C_SUB,
                     font=_FONTS.f["sub"]).pack(side="left")
            self._tier_head_rows[tier] = head_row

            # chip group 容器（acc 色细边框圈住关键词组）
            group_box = tk.Frame(
                tier_card, bg=bg,
                highlightthickness=1, highlightbackground=C_BORDER,
                padx=6, pady=4,
            )
            group_box.pack(fill="both", expand=True, pady=(5, 0))
            # 不再给 group_box 绑 Configure：重排会重建子控件并再次触发 Configure，
            # 形成自激风暴（详见上方 _kw_canvas 绑定处注释）。
            self.kw_chips[tier] = group_box

    def _build_und_column(self, parent):
        """产品理解竖列：灰底面板 + 可滚动内容区（图片在顶，字段各自成白色小卡隔开）。
        内容可能超过列高（产品介绍全量显示），滚动条保证"显示全面"。"""
        self._und_card = tk.Frame(
            parent, bg=C_PAGE,
            highlightthickness=1, highlightbackground=C_BORDER,
            padx=8, pady=8,
        )
        self._und_card.pack(fill="both", expand=True)

        self._und_canvas = tk.Canvas(self._und_card, bg=C_PAGE,
                                     highlightthickness=0, bd=0)
        und_sb = tk.Scrollbar(self._und_card, orient="vertical",
                              command=self._und_canvas.yview, width=8, bd=0)
        self._und_inner = tk.Frame(self._und_canvas, bg=C_PAGE)
        self._und_canvas.create_window((0, 0), window=self._und_inner,
                                       anchor="nw", tags="inner")
        self._und_inner.bind(
            "<Configure>",
            lambda e: self._und_canvas.configure(
                scrollregion=self._und_canvas.bbox("all")))
        self._und_canvas.bind(
            "<Configure>",
            lambda e: self._und_canvas.itemconfigure("inner", width=e.width))

        def _on_wheel(e):
            try:
                c = self._und_canvas
                bbox = c.bbox("all")
                content_h = bbox[3] if bbox else 0
                top, bottom = c.yview()
                # v2.12.40（用户反馈）：内容已全部显示时滚轮不再空滚；
                # 已到顶/到底也不再继续滚（滚不动就是滚不动）
                if content_h <= c.winfo_height():
                    return
                delta = -1 if e.delta > 0 else 1
                if delta < 0 and top <= 0.001:
                    return
                if delta > 0 and bottom >= 0.999:
                    return
                c.yview_scroll(delta, "units")
            except Exception:
                pass
        self._und_wheel = _on_wheel
        self._und_canvas.bind("<MouseWheel>", _on_wheel)
        self._und_inner.bind("<MouseWheel>", _on_wheel)

        self._und_canvas.pack(side="left", fill="both", expand=True)
        und_sb.pack(side="right", fill="y")
        self._show_und_placeholder()

    def _show_und_placeholder(self):
        """理解列空态：占位提示。"""
        for w in self._und_inner.winfo_children():
            try:
                w.destroy()
            except Exception:
                pass
        tk.Label(self._und_inner, bg=C_PAGE, fg=C_PLACE,
                 font=_FONTS.f["sub"], justify="center",
                 text="粘贴标题或链接后\n这里显示 AI 读懂的产品信息\n（图片 / 用途 / 尺寸 / 建议）",
                 ).pack(pady=(self._und_wrap.winfo_height() // 3 or 80, 0))

    def _und_mini_card(self, parent, in_grid=False, grid_w=0):
        """理解列内的小白卡：每个字段/图片/产品介绍独立一张，卡间灰缝隔开。

        v2.12.24：in_grid=True 时按固定宽度放进多列容器（短字段排一排），
        否则整行独占（长字段/图片/产品介绍）。
        """
        card = tk.Frame(parent, bg=C_CARD, highlightthickness=1,
                        highlightbackground=C_BORDER, padx=10, pady=8)
        if in_grid:
            # 两格 expand=True 自动各占行宽一半；不设固定宽+propagate，
            # 否则与 expand 冲突导致某格塌陷或内容被裁。
            card.pack(side="left", fill="both", expand=True,
                      padx=(0, 8), pady=(0, 8))
        else:
            card.pack(fill="x", pady=(0, 8))
        try:
            card.bind("<MouseWheel>", self._und_wheel, add="+")
        except Exception:
            pass
        return card

    # -------------------- Footer --------------------
    # -------------------- LLM --------------------
    def _init_llm(self):
        self.llm_client = None
        key = app_config.get_api_key()
        if key:
            try:
                # v2.12.32：主力模型可在设置里选（默认 FlashX 极速档）
                model = app_config.get_llm_model() or DEFAULT_MODEL
                self.llm_client = LLMClient(key, model=model)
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
        dlg_w = 580
        dlg_h = min(900, max(620, int(self.root.winfo_screenheight() * 0.84)))
        dlg.geometry(f"{dlg_w}x{dlg_h}")
        dlg.resizable(False, False)
        try:
            dlg.grab_set()
        except Exception:
            pass

        card = _card(dlg, bd=1, padx=20, pady=20)
        card.pack(fill="both", expand=True, padx=14, pady=14)

        # ---- AI 模型（主力模型选择，选中即生效） ----
        model_row = tk.Frame(card, bg=C_CARD)
        model_row.pack(fill="x")
        tk.Label(model_row, text="AI 模型", bg=C_CARD, fg=C_TEXT,
                 font=_FONTS.f["ui"]).pack(side="left", padx=(0, 12))
        self._model_row = model_row
        self._model_pills = {}
        self._build_model_pills()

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

        # ---- Amazon 抓取代理（真实内核抓取出英文页的关键开关） ----
        tk.Frame(card, bg=C_CARD, height=18).pack(fill="x")

        # v2.12.40：亚马逊登录窗口——登录态 Cookie 与抓取内核共用同一持久
        # 存储，登录一次 = 抓取带"老熟人"身份，基本不再被拦截
        tk.Label(card, text="亚马逊账号登录（防拦截）", bg=C_CARD, fg=C_TEXT,
                 font=_FONTS.f["ui"]).pack(anchor="w")
        tk.Label(
            card,
            text="自己浏览器从不被拦、软件却被拦？因为亚马逊认'熟客'。点下面按钮"
                 "打开登录窗口，登录一次你的亚马逊账号（登录完直接关窗口即可），"
                 "之后抓取都带登录身份，基本不会再被拦截。",
            bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            wraplength=480, justify="left",
        ).pack(anchor="w", pady=(2, 6))
        Pill(card, "打开亚马逊登录窗口", C_BRAND, "#ffffff",
              _FONTS.f["sub"], on_click=self._open_amazon_login,
              padx=12, pady=6).widget.pack(anchor="w")

        tk.Label(card, text="Amazon 抓取代理", bg=C_CARD, fg=C_TEXT,
                 font=_FONTS.f["ui"]).pack(anchor="w")
        tk.Label(
            card,
            text="抓取亚马逊页面已改用真实浏览器内核（免反爬）。想让页面保持英文原文"
                 "（翻译与关键词需要），填本机代理的混合端口，如 http://127.0.0.1:7890"
                 "（FlClash / Clash 默认）。留空 = 直连，页面可能显示中文。",
            bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            wraplength=480, justify="left",
        ).pack(anchor="w", pady=(2, 6))

        proxy_row = tk.Frame(card, bg=C_CARD)
        proxy_row.pack(fill="x")
        self._amazon_proxy_var = tk.StringVar(value=app_config.get_amazon_proxy())
        proxy_entry = tk.Entry(
            proxy_row, textvariable=self._amazon_proxy_var,
            font=_FONTS.f["sub"], bg="#ffffff", fg=C_TEXT,
            relief="solid", bd=1, highlightthickness=1,
            highlightcolor=C_BRAND, highlightbackground=C_BORDER,
        )
        proxy_entry.pack(side="left", fill="x", expand=True, ipady=4)
        Pill(proxy_row, "保存", C_BRAND, "#ffffff",
              _FONTS.f["sub"], on_click=self._save_amazon_proxy,
              padx=12, pady=5).widget.pack(side="left", padx=(8, 0))

        # ---- 快捷键（v2.12.46：录制式自定义，存 config.json，即时生效） ----
        tk.Frame(card, bg=C_CARD, height=14).pack(fill="x")
        tk.Label(card, text="快捷键", bg=C_CARD, fg=C_TEXT,
                 font=_FONTS.f["ui"]).pack(anchor="w")
        tk.Label(
            card,
            text="点「录制」后按下想要的组合键即可改键；「清除」= 禁用；"
                 "修改立即生效，无需重启。系统保留键与基础编辑键（复制/粘贴等）不可占用。",
            bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            wraplength=500, justify="left",
        ).pack(anchor="w", pady=(2, 4))
        sc_bar = tk.Frame(card, bg=C_CARD)
        sc_bar.pack(fill="x")
        self._sc_hint = tk.Label(
            sc_bar, text="", bg=C_CARD, fg=C_SUCCESS, font=_FONTS.f["sub"],
        )
        self._sc_hint.pack(side="left")
        Pill(sc_bar, "恢复默认", C_BORDER, C_TEXT,
             _FONTS.f["sub"], on_click=self._reset_shortcuts,
             padx=10, pady=3).widget.pack(side="right")

        sc_frame = tk.Frame(card, bg=C_CARD)
        sc_frame.pack(fill="both", expand=True, pady=(6, 0))
        sc_canvas = tk.Canvas(
            sc_frame, bg=C_CARD, highlightthickness=0,
            height=min(260, max(160, dlg_h - 620)),
        )
        sc_scroll = ttk.Scrollbar(sc_frame, orient="vertical",
                                  command=sc_canvas.yview)
        sc_canvas.configure(yscrollcommand=sc_scroll.set)
        sc_canvas.pack(side="left", fill="both", expand=True)
        sc_scroll.pack(side="right", fill="y")
        sc_inner = tk.Frame(sc_canvas, bg=C_CARD)
        sc_canvas.create_window((0, 0), window=sc_inner, anchor="nw")
        sc_inner.bind(
            "<Configure>",
            lambda e: sc_canvas.configure(scrollregion=sc_canvas.bbox("all")),
        )
        self._build_shortcut_rows(sc_inner)

        # v2.12.26：卖家精灵数据词开关与账号配置已随在线功能一并移除
        self._settings_hint = tk.Label(
            card, text="", bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            anchor="w", wraplength=480, justify="left",
        )
        self._settings_hint.pack(fill="x", pady=(6, 0))

    # -------------------- 批量链接 → 表格行（v2.12.48） --------------------

    def _open_batch_dialog(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("批量链接 → 表格行")
        dlg.configure(bg=C_PAGE)
        dlg.geometry("780x640")
        card = _card(dlg, bd=1, padx=16, pady=16)
        card.pack(fill="both", expand=True, padx=12, pady=12)

        tk.Label(
            card,
            text="每行一条 Amazon 链接或 ASIN；抓完点「复制表格行」，直接粘贴进选品表 A1。"
                 "只填抓到的确定性字段，中文名/采购/销量/毛利留空由您判断。",
            bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            wraplength=720, justify="left",
        ).pack(anchor="w")

        txt = tk.Text(
            card, height=9, wrap="none", bg="#ffffff", fg=C_TEXT,
            font=_FONTS.f["sub"], relief="solid", bd=1,
            highlightthickness=1, highlightbackground=C_BORDER,
            highlightcolor=C_BRAND,
        )
        txt.pack(fill="x", pady=(8, 0))

        bar = tk.Frame(card, bg=C_CARD)
        bar.pack(fill="x", pady=(8, 4))
        self._batch_status = tk.Label(
            bar, text="", bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
        )
        self._batch_status.pack(side="left")
        Pill(bar, "复制表格行", C_BRAND, "#ffffff", _FONTS.f["sub"],
             on_click=self._copy_batch_rows, padx=12, pady=4).widget.pack(side="right")
        Pill(bar, "开始抓取", "#e9eef6", C_BRAND, _FONTS.f["sub"],
             on_click=lambda: self._run_batch(txt.get("1.0", "end")),
             padx=12, pady=4).widget.pack(side="right", padx=(0, 6))

        self._batch_list = tk.Listbox(
            card, bg="#ffffff", fg=C_TEXT, font=_FONTS.f["sub"],
            relief="solid", bd=1, highlightthickness=0,
        )
        self._batch_list.pack(fill="both", expand=True, pady=(4, 0))
        self._batch_rows = []

    def _run_batch(self, text: str):
        lines = batch_mod.parse_lines(text)
        if not lines:
            self._batch_status.configure(text="请先粘贴 Amazon 链接或 ASIN", fg="#c0392b")
            return
        self._batch_rows = []
        self._batch_list.delete(0, "end")
        self._batch_status.configure(text=f"共 {len(lines)} 条，抓取中…", fg=C_SUB)

        def worker():
            for idx, line in enumerate(lines, 1):
                extras = {}
                try:
                    title, _info, _img, dims, price = fetch_product(
                        line, extras_out=extras, with_reviews=False)
                    item = {
                        "title": title, "price": price, "dimensions": dims,
                        "weight": extras.get("weight"),
                        "ratings": extras.get("ratings") or {},
                        "url": extras.get("url") or line,
                        "asin": extract_asin(line) or str(extras.get("asin") or ""),
                        "ok": True,
                    }
                except Exception as e:
                    item = {"line": line, "ok": False,
                            "err": f"{type(e).__name__}: {str(e)[:70]}"}
                self._job_q.put(("batch_progress", (idx, len(lines), item)))

        threading.Thread(target=worker, daemon=True).start()

    def _copy_batch_rows(self):
        rows = [x for x in getattr(self, "_batch_rows", []) if x.get("ok")]
        if not rows:
            self._batch_status.configure(text="暂无可复制的抓取结果", fg="#c0392b")
            return
        self._copy_to_clipboard(batch_mod.to_tsv(rows),
                                note=f"✓ 已复制 {len(rows)} 行（12 列）")

    # -------------------- 快捷键设置（v2.12.46） --------------------

    def _build_shortcut_rows(self, parent):
        self._sc_key_labels = {}
        for action, label, _default in sc.ACTIONS:
            row = tk.Frame(parent, bg=C_CARD)
            row.pack(fill="x", pady=3)
            tk.Label(row, text=label, bg=C_CARD, fg=C_TEXT,
                     font=_FONTS.f["ui"], anchor="w", width=18).pack(side="left")
            key_lbl = tk.Label(
                row, text="", bg="#eef3ff", fg=C_BRAND,
                font=_FONTS.f["sub"], anchor="center", width=16,
            )
            key_lbl.pack(side="left", padx=(0, 8))
            self._sc_key_labels[action] = key_lbl
            Pill(row, "录制", C_BRAND, "#ffffff", _FONTS.f["sub"],
                 on_click=lambda a=action: self._record_shortcut(a),
                 padx=10, pady=3).widget.pack(side="left", padx=(0, 6))
            Pill(row, "清除", C_BORDER, C_TEXT, _FONTS.f["sub"],
                 on_click=lambda a=action: self._set_one_shortcut(a, ""),
                 padx=10, pady=3).widget.pack(side="left")
        self._refresh_shortcut_rows()

    def _refresh_shortcut_rows(self):
        cfg = app_config.get_shortcuts()
        for action, key_lbl in getattr(self, "_sc_key_labels", {}).items():
            try:
                key_lbl.configure(text=sc.format_spec(cfg.get(action, "")))
            except Exception:
                pass

    def _set_one_shortcut(self, action: str, spec: str) -> bool:
        if action not in sc.ACTION_IDS:
            return False
        cfg = app_config.get_shortcuts()
        spec = sc.normalize_spec(spec)
        if spec:
            conflict = sc.find_conflict(spec, cfg, exclude_action=action)
            if conflict:
                label = next((l for a, l, _ in sc.ACTIONS if a == conflict), conflict)
                self._sc_hint.configure(
                    text=f"与「{label}」冲突：{sc.format_spec(spec)}", fg="#c0392b")
                return False
        cfg[action] = spec
        app_config.set_shortcuts(cfg)
        self._apply_shortcuts()
        self._refresh_shortcut_rows()
        label = next((l for a, l, _ in sc.ACTIONS if a == action), action)
        self._sc_hint.configure(
            text=f"已生效：{label} → {sc.format_spec(spec)}"
            if spec else f"已禁用：{label}", fg=C_SUCCESS)
        return True

    def _reset_shortcuts(self):
        app_config.reset_shortcuts()
        self._apply_shortcuts()
        self._refresh_shortcut_rows()
        self._sc_hint.configure(text="已恢复全部默认快捷键", fg=C_SUCCESS)

    def _record_shortcut(self, action: str):
        """录制式改键：模态小窗捕获下一次按键，按平台解析后保存。"""
        label = next((l for a, l, _ in sc.ACTIONS if a == action), action)
        rec = tk.Toplevel(self.root)
        rec.title("录制快捷键")
        rec.configure(bg=C_CARD)
        rec.geometry("340x130")
        rec.resizable(False, False)
        try:
            rec.grab_set()
        except Exception:
            pass
        tip = tk.Label(
            rec, text=f"「{label}」：请按下新组合键…",
            bg=C_CARD, fg=C_TEXT, font=_FONTS.f["ui"],
            wraplength=310, justify="center",
        )
        tip.pack(fill="x", pady=(16, 4))
        hint = tk.Label(rec, text="Esc 也可直接设为快捷键；放弃请点「取消」",
                        bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"])
        hint.pack()
        Pill(rec, "取消", C_BORDER, C_TEXT, _FONTS.f["sub"],
             on_click=rec.destroy, padx=14, pady=4).widget.pack(pady=(10, 0))

        def on_key(e):
            spec = sc.parse_event(e.keysym, e.state)
            if not spec:
                tip.configure(text="该按键不可用（系统保留 / 会干扰输入），请重按",
                              fg="#c0392b")
                return
            ok = self._set_one_shortcut(action, spec)
            if ok:
                rec.destroy()
            else:
                tip.configure(text=hint.cget("text"), fg=C_TEXT)

        rec.bind("<KeyPress>", on_key)
        rec.focus_set()

    def _save_amazon_proxy(self):
        """保存 Amazon 抓取代理并立即对真实内核生效。"""
        url = (self._amazon_proxy_var.get() or "").strip()
        app_config.set_amazon_proxy(url)
        configure_proxy(url)
        self._settings_hint.configure(
            text="已保存抓取代理：" + (url or "直连（页面可能为中文）"),
            fg=C_SUCCESS)

    def _reset_update_source(self):
        """恢复默认更新源（删除本地配置项，回落到内置代理地址）。"""
        app_config.reset_update_source()
        self._update_src_var.set(app_config.get_update_source())
        self._settings_hint.configure(
            text=f"已恢复默认更新源：{app_config.get_update_source()}", fg=C_SUCCESS)

    def _open_amazon_login(self):
        """v2.12.40：启动独立登录进程（login_helper.py，pywebview）。

        不能在 Tk 进程里开原生 NSWindow——Tk autorelease pool 换代时会
        释放悬空 ObjC 对象 → SIGSEGV（历史崩溃 3 份日志栈顶一致）。
        独立进程自带完整 Cocoa 事件循环，与 Tk 零交集；config 里配了
        amazon_login 凭据时窗口会自动填表登录，成功后自动关窗并导出
        Cookie，主程序抓取前注入（见 webview_fetcher._inject_saved_login_cookies）。
        """
        try:
            import subprocess
            import sys as _sys
            # v2.12.41：冻结 exe 不是 python，`-m 包.模块` 子进程方式失效。
            # 改为复用同一个 exe + --login-helper 标志（见 main.py 分支）。
            # 源码运行时 sys.argv[0] 是 main.py，需用 python 解释器 + 脚本路径；
            # 冻结运行时 sys.executable 就是 exe 本身，直接带标志即可。
            if getattr(_sys, "frozen", False):
                cmd = [_sys.executable, "--login-helper"]
            else:
                cmd = [_sys.executable, os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "main.py"), "--login-helper"]
            subprocess.Popen(
                cmd,
                cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._flash_status("登录窗口已打开：自动登录中，成功后窗口自动关闭")
        except Exception as e:
            self._flash_status(f"登录窗口启动失败：{e}", color="#c0392b")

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

    # v2.12.33：可选主力模型（都走智谱同一个 key，无需换账号）
    _LLM_MODELS = [
        ("glm-4.7-flashx", "4.7-FlashX 推荐"),
        ("glm-4.7-flash", "4.7 免费"),
        ("glm-4-flashx-250414", "FlashX 老代"),
        ("glm-4-flash-250414", "4.0 免费稳"),
    ]

    def _build_model_pills(self):
        """渲染 AI 模型胶囊组：选中的蓝底白字。"""
        for w in self._model_row.winfo_children()[1:]:  # 跳过"AI 模型"label
            w.destroy()
        cur = app_config.get_llm_model() or DEFAULT_MODEL
        for model_id, label in self._LLM_MODELS:
            selected = (model_id == cur)
            p = Pill(
                self._model_row, label,
                C_BRAND if selected else C_BORDER,
                "#ffffff" if selected else C_TEXT,
                _FONTS.f["sub"],
                on_click=lambda mid=model_id: self._pick_llm_model(mid),
                padx=10, pady=4,
            )
            p.widget.pack(side="left", padx=(0, 6))
            self._model_pills[model_id] = p

    def _pick_llm_model(self, model_id: str):
        """切换主力模型：写配置 + 立即重建客户端（不重启）。"""
        app_config.set_llm_model(model_id)
        key = app_config.get_api_key()
        try:
            self.llm_client = LLMClient(key, model=model_id) if key else None
        except Exception:
            self.llm_client = None
        self._refresh_api_status()
        self._build_model_pills()
        self._settings_hint.configure(
            text=f"已切换主力模型：{model_id}（立即生效；限流/超时会自动降级备用模型）",
            fg=C_SUCCESS)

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
        # 字号变了胶囊宽度也变：关键词区强制重新流式换行
        self._reflow_widths = {}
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

    def _on_input_click(self, e=None):
        """v2.12.40：单击原文框空白处 → 直接粘贴剪贴板内容并翻译提取。

        判定"空白处"：框是空的（占位符状态）或点击位置在文字末尾之后。
        点在已有文字上 = 正常光标定位，不做任何特殊动作（复制功能已移除）。
        """
        txt = self.input_text
        if getattr(txt, "_placeholder_on", False):
            self._paste_to_input()
            return
        if e is None:
            return
        try:
            click_idx = txt.index(f"@{e.x},{e.y}")
            end_idx = txt.index("end-1c")
            if txt.compare(click_idx, ">=", end_idx):
                self._paste_to_input()
        except Exception:
            pass

    def _paste_to_input(self):
        """双击原文框真正执行的动作：剪贴板内容覆盖并立即翻译提取。
        智能判断：剪贴板内容和框里已有内容相同（刚粘贴过）时不覆盖——
        这时候双击通常是想选中/编辑，不该被反复打扰。"""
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

    # -------------------- 自定义快捷键（v2.12.46） --------------------

    def _shortcut_handlers(self) -> dict:
        return {
            "translate": lambda e=None: self.do_translate_now(),
            "copy_output": lambda e=None: self.copy_output(),
            "copy_keywords": lambda e=None: self._copy_all_keywords(),
            "clear": lambda e=None: self.clear_all(),
            "cancel": lambda e=None: self._cancel_current_job(),
            "focus_input": lambda e=None: self._focus_input(),
            "settings": lambda e=None: self._open_settings(),
        }

    def _focus_input(self):
        """聚焦输入框（占位符状态顺带切回可输入态）。"""
        txt = self.input_text
        if getattr(txt, "_placeholder_on", False):
            txt._placeholder_on = False
            txt.delete("1.0", "end")
            txt.configure(fg=C_TEXT)
        txt.focus_set()
        try:
            txt.see("end")
        except Exception:
            pass

    def _apply_shortcuts(self):
        """按 config.json 注册全局快捷键；先解绑旧键位，改完即时生效。"""
        for seq in getattr(self, "_bound_shortcuts", []):
            try:
                self.root.unbind(seq)
            except Exception:
                pass
        self._bound_shortcuts = []
        handlers = self._shortcut_handlers()
        cfg = app_config.get_shortcuts()
        for action, seq in cfg.items():
            tk_seq = sc.spec_to_tk(seq)
            if not tk_seq or action not in handlers:
                continue
            try:
                self.root.bind(tk_seq, handlers[action])
                self._bound_shortcuts.append(tk_seq)
            except Exception:
                pass

    # -------------------- 产品理解卡（竖列：图片在顶，胶囊顺下来） --------------------
    def _render_understanding(self, und: dict, product_info: str = "",
                              image_url: str = "", dimensions: str = "",
                              price: str = "", extras: dict | None = None):
        """产品理解竖列：首图在顶 + 理解胶囊逐行顺下来（全量显示，不截断）。

        v2.12.22：extras 带来 ASIN/重量/组件/变体数/评分/差评，逐项展示。
        """
        und = und or {}
        extras = extras or {}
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
        has_extras = any(extras.get(k) for k in (
            "asin", "weight", "components", "variants", "ratings", "reviews"))
        if (not any(fields.values()) and not pinfo and not image_url
                and not price and not dimensions and not has_extras):
            self._show_und_placeholder()
            return
        for w in self._und_inner.winfo_children():
            try:
                w.destroy()
            except Exception:
                pass

        body = self._und_inner
        # 胶囊可用宽度：列宽 - 卡 padx - 小卡 padx - 余量；列宽未就绪时用固定值兜底
        try:
            inner_w = self._und_wrap.winfo_width() - 24 - 16
        except Exception:
            inner_w = 0
        if inner_w < 200:
            inner_w = 1560  # 上下布局后理解列为全宽，兜底按全宽取值

        # ---- 四排布局（v2.12.40 用户截图指定重排）：
        #   首图在最左，高度 = 排1+排2 总高度
        #   排1(6列缩小)：产品 / 价格 / 尺寸 / 重量 / 评价 / ASIN
        #   排2(4列)：用途 / 场景 / 拓展 / 替代
        #   排3(4列)：变体规格(中文) / 改善建议 / 选品建议 / 商品链接
        #   排4(整行)：产品介绍
        rows: list[list[tuple[str, str, str]]] = [[], [], []]

        def add(row_idx, label, text, fg):
            text = (text or "").strip()
            if text:
                rows[row_idx].append((label, text, fg))

        def field_row(label, text, fg, parent=None, width=None):
            """长字段：独占整行（parent/width 用于放进图片右侧列）。"""
            text = (text or "").strip()
            if not text:
                return
            row = self._und_mini_card(parent or body)
            Pill(row, label, C_UND_ACC, "#ffffff", _FONTS.f["chip"],
                 padx=5, pady=1).widget.pack(side="top", anchor="w")
            self._plain_text(row, text, wrap_px=(width or inner_w) - 24,
                             pady=(6, 0), side="top", fixed_wrap=(parent is not None))

        # 短字段网格：grid + uniform 严格等宽，wrap 固定不反馈（否则两列参差）。
        # parent/avail：放进指定容器（首排与首图并排时用），缺省独占整行。
        def render_short_grid(items, ncols, tag, parent=None, avail=None):
            if not items:
                return
            grid_box = tk.Frame(parent or body, bg=C_PAGE)
            grid_box.pack(fill="x")
            gap = 8
            base_w = inner_w if avail is None else avail
            extra = max(200, base_w - gap * (ncols - 1))
            # v2.12.40 二次调整（用户截图指定）：不再强制等宽——
            # 按内容长度分配列宽，短值（价格/重量）小格、长文本大格
            def _est_w(s: str) -> int:
                w = 0
                for ch in str(s):
                    w += 14 if ord(ch) > 0x2E80 else 7  # 中文全宽 / ASCII 半宽
                return w
            desired = []
            for label, text, fg in items:
                lines = str(text).split("\n")
                lw = max((_est_w(ln) for ln in lines), default=40)
                desired.append(max(76, min(320, lw + 30)))
            # 按比例摊到整行宽度，过窄的托底、过宽的收顶
            sum_d = sum(desired) or 1
            widths = [max(84, int(extra * d / sum_d)) for d in desired]
            while sum(widths) > extra:
                im = max(range(len(widths)), key=lambda i: widths[i])
                widths[im] -= 8
            for c, w in enumerate(widths):
                grid_box.columnconfigure(c, weight=max(1, w))
            for idx, (label, text, fg) in enumerate(items):
                r, c = divmod(idx, ncols)
                cell = tk.Frame(grid_box, bg=C_CARD, highlightthickness=1,
                                highlightbackground=C_BORDER, padx=7, pady=5)
                cell.grid(row=r, column=c, sticky="nsew", padx=(0, gap), pady=(0, gap))
                cell.bind("<MouseWheel>", self._und_wheel, add="+")
                Pill(cell, label, C_UND_ACC, "#ffffff", _FONTS.f["chip"],
                     padx=5, pady=1).widget.pack(side="top", anchor="w")
                self._plain_text(cell, text, wrap_px=max(70, widths[c] - 24),
                                 pady=(3, 0), side="top", fixed_wrap=True)

        # 收集 4 排字段
        # v2.12.40 用户指定重排：
        #   排1（短格子 6 列缩小）：产品 / 价格 / 尺寸 / 重量 / 评价 / ASIN
        #   排2（长文本 4 列）：用途 / 场景 / 拓展 / 替代
        #   首图框高度 = 排1+排2 总高度
        add(0, "产品", fields["what"], C_UND_ACC)
        add(1, "用途", fields["use"], C_UND_ACC)
        add(1, "场景", fields["where"], C_UND_ACC)
        add(1, "拓展", fields["more"], C_UND_ACC)
        add(1, "替代", fields["alt"], C_UND_ACC)

        # 排1 续：短格子
        if price:
            price_num = self._only_number(price)
            if price_num:
                add(0, "价格", price_num, "#a95518")
        dim_text = self._dimensions_only_cm(dimensions) if dimensions else ""
        if not dim_text:
            dim_text = self._dimensions_only_cm(fields["size"])
        if dim_text:
            add(0, "尺寸", dim_text, "#a95518")
        if extras.get("weight"):
            wt_g = self._weight_to_grams(str(extras["weight"]).strip())
            if wt_g:
                add(0, "重量", wt_g, "#a95518")
        rt = extras.get("ratings") or {}
        if rt.get("avg") or rt.get("count"):
            rate_txt = f"{rt.get('avg', '—')} 星 · {rt.get('count', '0')} 条评价"
            add(0, "评价", rate_txt, "#a95518")
        asin_val = str(extras.get("asin", "") or "").strip()
        if asin_val:
            add(0, "ASIN", asin_val, "#6b4fa0")
        # v2.12.42：规格不再塞进第一排小格（一行摘要看不出有几个变体、
        # 每个是什么），改为下方独立整行卡片逐条列出。见 render 段 var_detail。

        # 排3：改善建议 / 选品建议 / 链接
        review_advice = str(und.get("review_advice", "") or "").strip()
        add(2, "改善建议", review_advice, C_SUCCESS)
        add(2, "选品建议", fields["advice"], C_SUCCESS)
        url_val = str(extras.get("url", "") or "").strip()
        if url_val:
            add(2, "链接", url_val, C_BRAND)

        # 排4：产品介绍（独占整行）
        intro_text = ""
        intro_zh = str(und.get("intro_zh", "") or "").strip()
        if intro_zh:
            _lines = [ln.strip().lstrip("· ").strip() for ln in intro_zh.split("\n") if ln.strip()]
            intro_text = "；".join(_lines)
        elif pinfo:
            _lines = [ln.strip().lstrip("· ").strip() for ln in pinfo.split("\n") if ln.strip()]
            intro_text = "；".join(_lines)

        # ---- 渲染：左侧首图（原始比例）+ 右侧 4 排 ----
        main_row = tk.Frame(body, bg=C_PAGE)
        main_row.pack(fill="x")

        # 先放左右两个容器（左窄右宽），右列先渲染，图片后按右列高度缩放填满
        img_col = tk.Frame(main_row, bg=C_PAGE)
        img_col.pack(side="left", fill="y", anchor="n", padx=(0, 8), pady=(0, 8))
        right_col = tk.Frame(main_row, bg=C_PAGE)
        right_col.pack(side="left", fill="both", expand=True)

        # 右列：前两排在图片右侧（v2.12.40：排1 短格子 7 列、排2 长文本 4 列）
        right_w = max(300, inner_w - 320)  # 预留左侧图片列 300px + padding
        render_short_grid(rows[0], 7, "r1", parent=right_col, avail=right_w)
        render_short_grid(rows[1], 4, "r2", parent=right_col, avail=right_w)

        # 第三/四排（及客户差评）：跳出左右分栏，占满整行宽度（图片下方区域延长）
        render_short_grid(rows[2], 3, "r3", avail=inner_w)
        if intro_text:
            field_row("产品介绍", intro_text, C_UND_ACC)

        # v2.12.42：变体明细独立整行卡片——「共几个变体 + 每个是什么/多少钱」
        # v2.12.46：竖排改横排胶囊，一行放得下就并排，超宽自动折到下一行。
        var = extras.get("variants") or {}
        if var.get("count"):
            vz = extras.get("variants_zh") or {}
            dim_name = str(var.get("dim") or "").strip()
            items = var.get("items") or []
            vcard = self._und_mini_card(body)
            Pill(vcard, "变体规格", C_UND_ACC, "#ffffff", _FONTS.f["chip"],
                 padx=5, pady=1).widget.pack(side="top", anchor="w")
            summary = f"共 {var['count']} 个变体" + (f"（{dim_name}）" if dim_name else "")
            self._plain_text(vcard, summary, wrap_px=inner_w - 24,
                             pady=(6, 0), side="top")
            chip_font = _FONTS.f["chip"]
            max_w = max(240, inner_w - 24)
            chip_row = tk.Frame(vcard, bg=C_CARD)
            chip_row.pack(side="top", anchor="w", fill="x", pady=(6, 0))
            used = 0
            for i, it in enumerate(items, 1):
                name = vz.get(str(it.get("name"))) or str(it.get("name") or "").strip()
                price = self._only_number(it.get("price"))
                seg = f"{i}. {name}"
                if price:
                    seg += f"  ${price}"
                cw = chip_font.measure(seg) + 18
                if used and used + cw > max_w:
                    chip_row = tk.Frame(vcard, bg=C_CARD)
                    chip_row.pack(side="top", anchor="w", fill="x")
                    used = 0
                chip = tk.Label(chip_row, text=seg, bg="#eef3ff", fg=C_BRAND,
                                font=chip_font, padx=8, pady=2, cursor="hand2")
                chip.pack(side="left", padx=(0, 6), pady=(0, 4))
                chip.bind("<Button-1>", lambda e, s=seg: self._copy_to_clipboard(s))
                try:
                    chip.bind("<MouseWheel>", self._und_wheel, add="+")
                except Exception:
                    pass
                used += cw + 6

        # v2.12.42：已移除「数据说明」降级提示行（用户要求不显示）。

        # 客户差评：保留为独占整行（未列入用户指定 4 排，但信息重要）
        rev = extras.get("reviews") or {}
        neg = rev.get("negative") or []
        if neg:
            neg_lines = []
            for item in neg[:5]:
                star = str(item.get("stars", "?"))
                rev_body = re.sub(r"\s+", " ", str(item.get("body", "")))[:180]
                neg_lines.append(f"[{star}星] {rev_body}")
            field_row("差评", "\n".join(neg_lines), "#c0392b")

        # 首图固定框：不管图片原始多大/什么比例，都等比缩放塞进这个固定框
        # 实测用户截图红框：196px 宽 × 180~195px 高（含卡片 padding）
        # 卡片 padding 10*2 + 描边 1*2 + pady 8*2 = 宽 +22 / 高 +18
        # → 内壁固定 174×162，卡片最终约 196×180，正好等于截图框
        # v2.12.33：图片下载移出主线程——原来主线程同步下载原图（代理慢时
        # 最长 2×15s），14:32:43 的"主循环卡死"就是它干的。现在渲染秒回，
        # 图先占位"加载中"，后台线程下好后再由 after 回主线程补上。
        IMG_BOX_W, IMG_BOX_H = UND_IMG_BOX_W, UND_IMG_BOX_H
        self._und_image_ref = None  # 防 GC
        self._und_image_url = (image_url or "").strip()
        self._und_click_after = None
        self._und_img_gen = getattr(self, "_und_img_gen", 0) + 1
        img_gen = self._und_img_gen
        img_card = self._und_mini_card(img_col)
        img_card.bind("<MouseWheel>", self._und_wheel, add="+")
        # 固定尺寸容器：撑住框，不随图片长宽塌陷
        box = tk.Frame(img_card, bg=C_CARD,
                       width=IMG_BOX_W, height=IMG_BOX_H)
        box.pack(side="top", anchor="w")
        box.pack_propagate(False)
        self._und_box = box  # 异步补图时按框当前实际尺寸取
        # v2.12.40 三次调整（用户截图要求"严格对齐"）：图片框高度 =
        # 两排格子总高度 - 图片卡内衬（pady 8*2 + 描边 2 = 18px）
        #                          - 最后一排格子自带的底部间隙（8px）。
        # 不扣这两处的话左列视觉上总比格子高出一小截。
        self.root.after_idle(self._sync_und_image_height, right_col)
        self.root.after(220, self._sync_und_image_height, right_col)  # 折行后二次校准
        if self._und_image_url:
            photo = None
            cached = self._image_cache.get(self._und_image_url)
            if cached:
                photo = self._photo_from_bytes(cached, fit_box=(IMG_BOX_W, IMG_BOX_H))
                if photo:
                    self._und_image_ref = photo
            if photo:
                lbl = tk.Label(box, image=photo, bg=C_CARD, cursor="hand2")
            else:
                lbl = tk.Label(box, text="首图\n加载中…", bg=C_CARD, fg=C_SUB,
                               font=_FONTS.f["sub"], cursor="hand2", justify="center")
            lbl.place(relx=0.5, rely=0.5, anchor="center")
            lbl.bind("<Button-1>", self._on_und_image_click)
            lbl.bind("<Double-Button-1>", self._on_und_image_double)
            lbl.bind("<MouseWheel>", self._und_wheel, add="+")
            if not photo:
                self._und_image_async_load(lbl, img_gen)
        else:
            tk.Label(box, text="无首图", bg=C_CARD, fg=C_SUB,
                     font=_FONTS.f["sub"]).place(relx=0.5, rely=0.5, anchor="center")

        # 回到顶部（新一轮结果从图片开始看）
        try:
            self._und_canvas.yview_moveto(0)
        except Exception:
            pass

        # 理解列高度自适应内容：内容少则收缩消除大片空白，内容多则给足空间。
        # 用 after_idle 延后测量（此时控件已完成布局），上限为窗口可用高度的一半。
        self.root.after_idle(self._fit_und_height)

    def _sync_und_image_height(self, right_col: tk.Frame):
        """v2.12.40：图片框高度严格 = 两排格子总高度 - 图片卡内衬 18px。

        测右列自然需求高度（两排 grid 的实际折行高度），设置图片框后
        把缓存图按新尺寸铺满。布局变化（文字折行、窗口缩放）后重复调用。
        """
        box = getattr(self, "_und_box", None)
        if box is None:
            return
        try:
            # -18 = 图片卡内衬（pady 8*2 + 描边 2）；-8 = 最后一排格子的底部间隙
            h = int(right_col.winfo_reqheight()) - 26
        except Exception:
            return
        h = max(90, min(420, h))
        try:
            cur = int(box.cget("height") or 0)
        except Exception:
            cur = 0
        if abs(cur - h) >= 3:
            box.configure(height=h)
        # 框尺寸在下次 idle 生效，图片铺满延后一拍
        self.root.after_idle(self._fill_und_image)

    def _photo_cover_from_bytes(self, data: bytes, w: int, h: int):
        """v2.12.42：图片 bytes → 适配式 PhotoImage（等比缩放完整放入 w×h，
        不裁切；不足处留白）。v2.12.40 曾用 cover 铺满裁切，细长图（如钳子）
        两端被切掉，用户要求「适配这个框」= 完整显示，故改为 contain。"""
        try:
            im = Image.open(io.BytesIO(data)).convert("RGB")
            iw, ih = im.size
            scale = min(w / iw, h / ih)   # contain：整图放得下，不裁切
            nw, nh = max(1, int(iw * scale + 0.5)), max(1, int(ih * scale + 0.5))
            im = im.resize((nw, nh), Image.LANCZOS)
            return ImageTk.PhotoImage(im)
        except Exception as e:
            self.log.warning(f"图片适配失败: {e}")
            return None

    def _fill_und_image(self):
        """v2.12.40：把缓存里的首图按图片框当前实际尺寸铺满填充。

        图片框随左列 fill+expand 与右侧两排等高；布局变化（折行、缩放）
        后重复调用即可重铺。无缓存图（还在下载）时由异步 apply 触发。
        """
        box = getattr(self, "_und_box", None)
        if box is None:
            return
        try:
            w, h = int(box.winfo_width()), int(box.winfo_height())
        except Exception:
            return
        if w < 60 or h < 60:
            return  # 布局还没就绪
        url = (getattr(self, "_und_image_url", "") or "").strip()
        data = self._image_cache.get(url) if url else None
        if not data:
            return
        photo = self._photo_cover_from_bytes(data, w, h)
        if photo:
            self._und_image_ref = photo
            for ch in box.winfo_children():
                try:
                    ch.configure(image=photo, text="")
                except Exception:
                    pass

    def _photo_from_bytes(self, data: bytes, fit_box=None):
        """图片 bytes → 等比缩放 PhotoImage（主线程调用）。失败返回 None。"""
        try:
            im = Image.open(io.BytesIO(data)).convert("RGB")
            if fit_box:
                im.thumbnail(fit_box, Image.LANCZOS)
            return ImageTk.PhotoImage(im)
        except Exception as e:
            self.log.warning(f"图片解码失败: {e}")
            return None

    def _und_image_async_load(self, lbl: tk.Label, img_gen: int):
        """后台线程下载首图，完成后回主线程补进固定框（过期渲染直接丢弃）。"""
        url = self._und_image_url

        def worker():
            data = self._image_cache.get(url)
            ok = False
            if not data:
                try:
                    r = self._image_http_get(url, timeout=10)
                    if r.status_code == 200 and r.content:
                        data = r.content
                        self._remember_image_bytes(url, data)
                except Exception as e:
                    self.log.warning(f"首图后台下载失败: {e}")
            ok = bool(data)

            def apply():
                # 渲染代号不匹配 = 用户已经换了新查询，旧图作废
                if img_gen != getattr(self, "_und_img_gen", -1):
                    return
                # v2.12.40：优先按框实际尺寸铺满填充；框还没布局好就先等比塞入
                try:
                    bw, bh = int(self._und_box.winfo_width()), int(self._und_box.winfo_height())
                except Exception:
                    bw, bh = 0, 0
                photo = None
                if data and bw >= 60 and bh >= 60:
                    photo = self._photo_cover_from_bytes(data, bw, bh)
                if photo is None and data:
                    photo = self._photo_from_bytes(data, fit_box=(UND_IMG_BOX_W, UND_IMG_BOX_H))
                if photo:
                    self._und_image_ref = photo
                    lbl.configure(image=photo, text="")
                else:
                    lbl.configure(text="首图加载失败\n（点我重试）")

            try:
                self.root.after(0, apply)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _fit_und_height(self):
        """把理解列分隔条调到刚好包住内容（消除内容下方的空白区）。"""
        try:
            pw = self._und_wrap.master  # content PanedWindow
            pw.update_idletasks()
            # 内容理想高度 = 子控件请求高度之和 + 面板 padding
            content_h = sum(w.winfo_reqheight() for w in self._und_inner.winfo_children())
            target = max(180, min(int(content_h) + 24, int(pw.winfo_height() * 0.62)))
            cur = pw.sash_coord(0)[1]
            if abs(cur - target) > 12:
                pw.sash_place(0, 0, target)
        except Exception:
            pass

    def _auto_wrap(self, label, pad=16, minw=100):
        """让 Label 的 wraplength 随父容器宽度变化（v2.12.15：面板可拉伸后文字自动换行）。
        绑定父容器 Configure，防抖刷新；仅当目标宽度明显变化时才重设，避免反复触发布局。"""
        parent = label.master

        def refresh(_e=None):
            try:
                avail = parent.winfo_width()
                if avail < minw:
                    return
                new_w = max(minw, avail - pad)
                cur = int(label.cget("wraplength") or 0)
                if abs(new_w - cur) >= 8:
                    label.configure(wraplength=new_w)
            except Exception:
                pass

        label._auto_wrap_refresh = refresh
        try:
            parent.bind("<Configure>", lambda e: self.root.after_idle(refresh), add="+")
        except Exception:
            pass
        return label

    def _plain_text(self, parent, text, wrap_px=300, pady=(0, 0), side="left",
                    fixed_wrap=False):
        """理解列内容纯文字（不用胶囊）：深色左对齐自动折行，点击复制整条。
        side="left" 用于字段行（跟在标签胶囊右侧）；side="top" 用于逐条竖排（产品介绍）。
        fixed_wrap=True（网格短字段）：wraplength 固定，不绑动态 wrap——否则
        内容宽度与 cell 宽度互相反馈，网格两列会宽窄不一（用户截图"太乱"）。"""
        lbl = tk.Label(parent, text=text, bg=C_CARD, fg=C_TEXT,
                       font=_FONTS.f["chip"], justify="left",
                       wraplength=max(80, int(wrap_px)), cursor="hand2")
        if side == "top":
            lbl.pack(side="top", anchor="w", pady=pady)
        else:
            lbl.pack(side="left", fill="x", expand=True, pady=pady)
        lbl.bind("<Button-1>", lambda e: self._copy_to_clipboard(text))
        try:
            lbl.bind("<MouseWheel>", self._und_wheel, add="+")
        except Exception:
            pass
        # 容器宽度变化（拖动分隔条）后重新按新宽度折行；网格内用固定宽度不绑
        if not fixed_wrap:
            self._auto_wrap(lbl, pad=24 if side == "top" else 12)

    @staticmethod
    def _wrap_text_px(text, max_px, font):
        """按字体实测像素宽贪心折行。
        分词单元：数字/小数（2.02 不拆）、英文单词、CJK 单字；英文优先在空格断行。
        单个词超宽时逐字硬拆，保证任何内容都完整显示（不裁边）。"""
        max_px = max(80, int(max_px))
        out = []
        for para in (text or "").split("\n"):
            para = para.strip()
            if not para:
                continue
            tokens = re.findall(
                r"[0-9]+(?:\.[0-9]+)?|[A-Za-z][A-Za-z'\-]*| |\S", para)
            cur = ""
            for tok in tokens:
                cand = cur + tok
                if cur and font.measure(cand) > max_px:
                    sp = cur.rfind(" ")
                    if sp > len(cur) // 2:
                        out.append(cur[:sp].strip())
                        cur = cur[sp + 1:] + tok
                    else:
                        out.append(cur.strip())
                        cur = tok.lstrip()
                    # 单元自己就超宽：逐字硬拆
                    while font.measure(cur) > max_px and len(cur) > 1:
                        # 找到能放下的最大前缀
                        lo = 1
                        while lo < len(cur) and font.measure(cur[:lo + 1]) <= max_px:
                            lo += 1
                        out.append(cur[:lo])
                        cur = cur[lo:]
                else:
                    cur = cand
            if cur.strip():
                out.append(cur.strip())
        return out or [""]

    @staticmethod
    def _dimensions_with_cm(text: str) -> str:
        """旧版：英寸后面追加括号厘米。v2.12.16 起展示改用 _dimensions_only_cm。"""
        s = (text or "").strip()
        nums = re.findall(r"\d+(?:\.\d+)?", s)
        if not nums:
            return s
        if "英寸" in s or "inch" in s.lower() or '"' in s:
            cm = [round(float(n) * 2.54, 1) for n in nums[:4]]
            return s + "（约" + " x ".join(f"{c:g}" for c in cm) + "厘米）"
        return s

    @staticmethod
    def _only_number(text: str) -> str:
        """只要数字：$9.99 / US$12.30 / ¥188 → '9.99' / '12.30' / '188'。"""
        m = re.search(r"(\d[\d,]*(?:\.\d+)?)", str(text or ""))
        return m.group(1).replace(",", "") if m else ""

    @staticmethod
    def _weight_to_grams(text: str) -> str:
        """重量统一换算成克：3.2 ounces → '91 克'；500 g → '500 克'；1.5 lb → '680 克'。"""
        s = str(text or "").strip()
        m = re.search(r"(\d[\d,]*(?:\.\d+)?)", s)
        if not m:
            return ""
        try:
            val = float(m.group(1).replace(",", ""))
        except ValueError:
            return ""
        low = s.lower()
        # v2.12.42：Amazon 用完整拼写 "pounds"（非 lb 缩写），旧判断只认 "lb"
        # → "7.99 pounds" 落 else 当克 → 显示 8 克（实际 3.62 千克）。补 pound 匹配。
        if "lb" in low or "pound" in low or "磅" in s:
            grams = val * 453.592
        elif "oz" in low or "ounce" in low or "盎司" in s:
            grams = val * 28.3495
        elif "kg" in low or "千克" in s or "公斤" in s:
            grams = val * 1000
        else:
            grams = val  # 默认按克
        if grams >= 1000:
            return f"{grams / 1000:.2f} 千克".rstrip("0").rstrip(".")
        return f"{grams:.0f} 克"

    @staticmethod
    def _dimensions_only_cm(text: str) -> str:
        """尺寸只显示一个、只用厘米：'16.93 x 4.33 x 4.33 英寸' → '43 x 11 x 11 厘米'。"""
        s = (text or "").strip()
        nums = re.findall(r"\d+(?:\.\d+)?", s)
        if not nums:
            return ""
        vals = [float(n) for n in nums[:3]]
        inch = ("英寸" in s or '"' in s
                or re.search(r"\binches\b|\binch\b|\bin\b", s, re.I))
        if inch:
            vals = [v * 2.54 for v in vals]
        return " x ".join(f"{v:.1f}".rstrip("0").rstrip(".") for v in vals) + " 厘米"

    def _remember_image_bytes(self, url: str, data: bytes):
        """缓存图片原始 bytes（最多留 12 张，防止长会话无限增长）。"""
        self._image_cache[url] = data
        if len(self._image_cache) > 12:
            for old in list(self._image_cache)[:-12]:
                self._image_cache.pop(old, None)

    @staticmethod
    def _image_http_get(url: str, timeout: int = 15):
        """图片下载统一走这里：GUI 从 Dock 启动没有代理环境变量，必须显式用配置代理。"""
        import requests
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
            "Referer": "https://www.amazon.com/",
        }
        try:
            proxy = (app_config.get_amazon_proxy() or "").strip()
        except Exception:
            proxy = ""
        proxies = {"http": proxy, "https": proxy} if proxy else None
        try:
            return requests.get(url, timeout=timeout, headers=headers, proxies=proxies)
        except Exception:
            # 代理不通时再直连一次（有些网络环境直连反而可用）
            return requests.get(url, timeout=timeout, headers=headers)

    def _load_web_image(self, url: str, size=(140, 140), natural: bool = False,
                        fit_h: int = 0, fit_w: int = 0, fit_box=None):
        """下载首图并缩放为 PhotoImage（主线程调用，tk 图片对象需主线程创建）。
        natural=True：按原始宽高比，不裁正方形；
        fit_h/fit_w：按目标高/宽等比缩放；
        fit_box=(w,h)：等比缩放装进固定框（不裁切、不拉伸）——两行高度展示用。"""
        try:
            # v2.12.31：渲染时下载一次并缓存 bytes，复制/放大不再重复走网络
            data = self._image_cache.get(url)
            if not data:
                r = self._image_http_get(url)
                if r.status_code != 200 or not r.content:
                    return None
                data = r.content
                self._remember_image_bytes(url, data)
            im = Image.open(io.BytesIO(data)).convert("RGB")
            if fit_box:
                bw, bh = fit_box
                im.thumbnail((bw, bh), Image.LANCZOS)
            elif fit_w and fit_w > 0:
                h = max(1, int(im.height * fit_w / im.width))
                im = im.resize((fit_w, h), Image.LANCZOS)
            elif fit_h and fit_h > 0:
                ratio = fit_h / im.height
                new_w = int(im.width * ratio)
                if new_w > 480:  # 宽度封顶，避免横图撑爆左列
                    new_w = 480
                    fit_h = max(1, int(im.height * 480 / im.width))
                im = im.resize((new_w, fit_h), Image.LANCZOS)
            elif natural:
                im.thumbnail((480, 480), Image.LANCZOS)
            else:
                im.thumbnail(size, Image.LANCZOS)
            return ImageTk.PhotoImage(im)
        except Exception as e:
            self.log.warning(f"首图下载失败: {e}")
            return None

    def _on_und_image_click(self, _e=None):
        """单击首图：延迟 260ms 复制图片本身（给双击留取消窗口）。"""
        if self._und_click_after:
            try:
                self.root.after_cancel(self._und_click_after)
            except Exception:
                pass
        self._und_click_after = self.root.after(260, self._copy_und_image)

    def _on_und_image_double(self, _e=None):
        """双击首图：取消单击复制，弹出大图窗口。"""
        if self._und_click_after:
            try:
                self.root.after_cancel(self._und_click_after)
            except Exception:
                pass
            self._und_click_after = None
        self._open_und_image_large()

    def _open_und_image_large(self):
        """大图查看窗：下载原图，缩放到屏幕内显示；点图/按 Esc 关闭。"""
        url = getattr(self, "_und_image_url", "")
        if not url:
            return
        # v2.12.33：下载移出主线程——先弹"加载中"窗口，图下好后再填
        data = self._image_cache.get(url)
        if not data:
            self._flash_status("大图加载中…", color=C_SUB)

        win = tk.Toplevel(self.root)
        win.title("首图大图")
        win.configure(bg="#222222")
        lbl = tk.Label(win, text="大图加载中…", bg="#222222", fg="#aaaaaa",
                       font=_FONTS.f["sub"], width=40, height=12)
        lbl.pack(padx=10, pady=10)
        tk.Label(win, text="点击图片或按 Esc 关闭 · 单击小图 = 复制图片", bg="#222222",
                 fg="#aaaaaa", font=_FONTS.f["sub"]).pack(pady=(0, 8))
        lbl.bind("<Button-1>", lambda e: win.destroy())
        win.bind("<Escape>", lambda e: win.destroy())
        win.transient(self.root)
        try:
            win.grab_set()
        except Exception:
            pass

        gen = getattr(self, "_und_img_gen", 0)

        def worker():
            nonlocal data
            if not data:
                try:
                    r = self._image_http_get(url, timeout=20)
                    if r.status_code == 200 and r.content:
                        data = r.content
                        self._remember_image_bytes(url, data)
                except Exception as e:
                    self.log.warning(f"大图下载失败: {e}")

            def apply():
                if not data:
                    lbl.configure(text="大图加载失败")
                    self._flash_status("大图加载失败", color="#c0392b")
                    return
                try:
                    im = Image.open(io.BytesIO(data)).convert("RGB")
                except Exception as e:
                    self.log.warning(f"大图解码失败: {e}")
                    lbl.configure(text="大图加载失败")
                    return
                sw = win.winfo_screenwidth() - 120
                sh = win.winfo_screenheight() - 120
                im.thumbnail((sw, sh), Image.LANCZOS)
                ph = ImageTk.PhotoImage(im)
                self._und_large_ref = ph  # 防 GC
                lbl.configure(image=ph, text="", width=1, height=1)

            try:
                self.root.after(0, apply)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _copy_und_image_url(self):
        url = getattr(self, "_und_image_url", "")
        if not url:
            self._flash_status("没有可复制的图片链接", color=C_SUB)
            return
        self._copy_to_clipboard(url)
        self._flash_status("已复制首图链接")

    def _copy_und_image(self):
        """把首图图片本身放进剪贴板。

        v2.12.33：缓存命中就地复制（毫秒级）；缓存未命中改走后台线程下载，
        下好再回主线程写剪贴板——原来主线程同步下载最长可卡 2×20s。
        """
        url = getattr(self, "_und_image_url", "")
        if not url:
            self._flash_status("没有可复制的图片", color=C_SUB)
            return
        data = self._image_cache.get(url)
        if data:
            self._write_und_image_clipboard(data)
            return
        self._flash_status("正在取图…", color=C_SUB)

        def worker():
            try:
                r = self._image_http_get(url, timeout=20)
                if r.status_code == 200 and r.content:
                    self._remember_image_bytes(url, r.content)

                def apply():
                    fresh = self._image_cache.get(url)
                    if fresh:
                        self._write_und_image_clipboard(fresh)
                    else:
                        self._flash_status("图片复制失败，可点『复制图链』",
                                           color="#c0392b")

                self.root.after(0, apply)
            except Exception as e:
                self.log.warning(f"复制图片下载失败: {e}")
                try:
                    self.root.after(
                        0, lambda: self._flash_status(
                            "图片复制失败，可点『复制图链』", color="#c0392b"))
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _write_und_image_clipboard(self, data: bytes):
        """图片 bytes → PNG → 平台粘贴板（数据就绪时调用，不联网）。"""
        try:
            im = Image.open(io.BytesIO(data)).convert("RGBA")
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            png = buf.getvalue()
            if sys.platform == "darwin":
                p = "/tmp/amazon_translator_img.png"
                with open(p, "wb") as f:
                    f.write(png)
                # v2.12.26：校验 osascript 结果，失败就走 except 给出"复制失败"提示
                r2 = subprocess.run(
                    ["osascript", "-e",
                     f'set the clipboard to (read (POSIX file "{p}") as «class PNGf» )'],
                    capture_output=True, timeout=10,
                )
                if r2.returncode != 0:
                    raise RuntimeError(
                        f"剪贴板写入失败: {r2.stderr.decode(errors='ignore')[:120]}")
            elif os.name == "nt":
                import win32clipboard
                buf2 = io.BytesIO()
                im.convert("RGB").save(buf2, format="BMP")
                dib = buf2.getvalue()[14:]
                win32clipboard.OpenClipboard()
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib)
                win32clipboard.CloseClipboard()
            else:
                self._copy_to_clipboard(getattr(self, "_und_image_url", ""), note="")
                self._flash_status("本平台不支持图片复制，已复制链接")
                self._copy_toast("✓ 已复制图片链接")
                return
            self._flash_status("已复制首图图片")
            self._copy_toast("✓ 已复制首图")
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
        # 新一轮查询开始：理解列恢复占位提示
        try:
            self._show_und_placeholder()
        except Exception:
            pass

    def _render_keywords(self, kws_by_tier: dict, engine: str = "",
                         kw_zh: dict | None = None, title: str = ""):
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
            # v2.12.39：大小写/空白容错查找（模型返回的键偶尔与关键词不完全一致）
            zh_ci = {str(k).strip().lower(): v for k, v in (kw_zh or {}).items()}
            specs = []
            for kw in kws:
                z = kw_zh.get(kw, "") or zh_ci.get(kw.strip().lower(), "")
                display = f"{kw}\n{z}" if z else kw
                # v2.12.43：精准词 verbatim 核对——只标记不过滤。
                # 精准铁律要求必须是标题原文连续片段；非原文词加浅色标记，
                # 词本身照常显示、复制仍用原 kw（_all_keywords 不变）。
                if tier == "precise" and title and not is_verbatim(str(kw), title):
                    display += "\n[非原文·核对]"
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
        # 关键词胶囊：档位浅色底 + 深色字（v2.12.6 胶囊加回）
        pill_bg = _CHIP_PILL_BG.get(tier, "#ffffff")
        specs = self._tier_chips.get(tier, [])
        try:
            avail = box.winfo_width() - 14  # 扣 group_box padx(6*2)+边框
        except Exception:
            avail = 0
        if avail < 100:
            avail = 500  # 布局未就绪时的兜底
        try:
            self._reflow_widths[tier] = avail
        except Exception:
            self._reflow_widths = {tier: avail}
        # 清空旧内容（行容器 + 旧胶囊）
        for w in box.winfo_children():
            try:
                w.destroy()
            except Exception:
                pass
        if not specs:
            card = self._tier_cards.get(tier)
            if card is not None and card.winfo_ismapped():
                try:
                    card.grid_remove()   # 空档整卡收起，不显示空框
                except Exception:
                    pass
            self._tier_pills[tier] = []
            return
        card = self._tier_cards.get(tier)
        if card is not None and not card.winfo_ismapped():
            try:
                card.grid(row=self._tier_rows.get(tier, 0),
                          column=self._tier_cols.get(tier, 0),
                          sticky="nsew", padx=(0, 10), pady=(0, 10))
            except Exception:
                pass
        # 关键词展示文字先按可用宽折行（长英文词组在胶囊内换行，不裁边、显示全面）
        wrapped_specs = []
        for display, fg, kw in specs:
            d2 = "\n".join(self._wrap_text_px(display, avail - 28, _FONTS.f["chip"]))
            wrapped_specs.append((d2, fg, kw))
        # 第一遍：建到 box（不 pack）只为测宽
        widths = []
        for display, fg, kw in wrapped_specs:
            tmp = Pill(box, display, pill_bg, fg, _FONTS.f["chip"], padx=12, pady=5)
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
        for (display, fg, kw), w in zip(wrapped_specs, widths):
            if row is None or (x > 0 and x + w > avail):
                row = tk.Frame(box, bg=bg_tier)
                row.pack(side="top", anchor="w")
                x = 0
            pill = Pill(row, display, pill_bg, fg, _FONTS.f["chip"], padx=12, pady=5)
            pill.on_click = lambda p=pill, k=kw: self._on_chip_click(p, k)
            pill.widget.pack(side="left", padx=(0, 6), pady=3)
            pills.append(pill)
            x += w + 6
        self._tier_pills[tier] = pills
        self._diag(f"reflow avail={avail} pills={len(pills)} box_w={box.winfo_width()}")

    def _reflow_all(self, force: bool = False):
        """所有档重新流式布局（窗口缩放 / 字号变化 / 渲染后调用）。

        v2.12.16：宽度未变且已有胶囊时直接跳过。重复渲染既浪费 CPU，
        也是旧版自激风暴的放大器；字号切换走 force=True 强制重排。
        """
        try:
            n = 0
            widths = getattr(self, "_reflow_widths", {})
            for tier in list(self._tier_chips.keys()):
                box = self.kw_chips.get(tier)
                cur_w = 0
                if box is not None:
                    try:
                        cur_w = box.winfo_width() - 14
                    except Exception:
                        cur_w = 0
                if (not force and self._tier_pills.get(tier)
                        and abs(cur_w - widths.get(tier, -9999)) < 4):
                    n += len(self._tier_pills[tier])
                    continue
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

    def _copy_to_clipboard(self, s: str, note: str = "✓ 已复制"):
        """复制到剪贴板（用户真实电脑需要 update_idletasks 落盘；沙箱会卡所以用容错包装）。

        note 非空时在窗口底部弹"已复制"提示条（用户要求：复制必须有反馈）。
        """
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(s)
            self.root.update_idletasks()  # 让剪贴板内容真正写入系统剪贴板
        except Exception:
            pass
        if note:
            self._copy_toast(note)

    def _copy_toast(self, msg: str = "✓ 已复制"):
        """窗口底部居中的浮动提示条，1.4 秒后自动消失（不打断操作）。"""
        try:
            w = getattr(self, "_copy_toast_win", None)
            if w is None or not w.winfo_exists():
                w = tk.Toplevel(self.root)
                w.overrideredirect(True)          # 无边框
                w.attributes("-topmost", True)
                lbl = tk.Label(w, text=msg, bg="#2e7d4f", fg="#ffffff",
                               font=_FONTS.f["ui"], padx=16, pady=8)
                lbl.pack()
                self._copy_toast_win = w
                self._copy_toast_lbl = lbl
            else:
                self._copy_toast_lbl.configure(text=msg)
            self.root.update_idletasks()
            tw = max(120, w.winfo_reqwidth())
            x = self.root.winfo_rootx() + (self.root.winfo_width() - tw) // 2
            y = self.root.winfo_rooty() + self.root.winfo_height() - 78
            w.geometry(f"+{max(x, 0)}+{max(y, 0)}")
            w.deiconify()
            w.lift()
            after_id = getattr(self, "_copy_toast_after", None)
            if after_id:
                try: self.root.after_cancel(after_id)
                except Exception: pass
            self._copy_toast_after = self.root.after(1400, w.withdraw)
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
    def _set_busy_ui(self, busy: bool):
        """统一显隐进度条与「取消」按钮（v2.12.31）。"""
        try:
            if busy:
                self._busy_box.pack(side="right", padx=(0, 6))
                self._progress.start()
            else:
                self._progress.stop()
                self._busy_box.pack_forget()
        except Exception:
            pass

    def _submit_job(self, kind: str, payload: str):
        # v2.12.48：回填标题被二次提交翻译时，复用已抓全的完整快照，
        # 防止退化为「只有标题、无 pinfo/extras」的通道覆盖理解卡
        if kind == "translate" and isinstance(payload, str):
            snap = getattr(self, "_last_fetch_bundle", None)
            if snap and payload.strip() == str(snap[0] or "").strip():
                payload = snap
            else:
                self._last_fetch_bundle = None
        if self._busy:
            return
        self._busy = True
        self._job_seq += 1
        seq = self._job_seq  # 本任务序号：取消/新任务后旧 worker 的消息按序号丢弃
        self._llm_cancel.clear()   # v2.12.39：新任务复位取消标志
        self._job_t0 = time.monotonic()
        self._job_kind = kind      # fetch / translate（计时器文案用）
        self._job_tick()
        if kind == "fetch":
            # v2.12.40：记住本次抓取链接，被反爬拦截后倒计时自动重试一次
            self._last_fetch_payload = payload
            self._last_fetch_seq = seq
            self._auto_retried_seq = 0
        # 显示并启动进度条 + 取消按钮（覆盖 _flash_status 2.5s 自动清空）
        self._set_busy_ui(True)

        def worker():
            try:
                if kind == "translate":
                    # payload 兼容：纯标题字符串 / (标题, 产品介绍, 首图URL, 尺寸, 标价[, ASIN])
                    if isinstance(payload, tuple):
                        title, pinfo, img_url, dims, price = (tuple(payload) + ("", "", "", "", ""))[:5]
                        asin = str(payload[5]) if len(payload) > 5 else ""
                        extras = payload[6] if len(payload) > 6 and isinstance(payload[6], dict) else {}
                    else:
                        title, pinfo, img_url, dims, price = payload, "", "", "", ""
                        asin, extras = "", {}
                    # 纯标题没有首图：按标题搜一次 Amazon 取主图（铁律：单请求，被拦即放弃）
                    # v2.12.32：与 LLM 翻译并行执行——图片走 webview 内核要好几秒，
                    # 串行时白白叠加在翻译耗时上；并行后整体取两者较慢者
                    img_thread = None

                    def _fetch_img():
                        nonlocal img_url
                        try:
                            img_url = fetch_image_by_title(title)
                        except Exception:
                            img_url = ""

                    if not img_url and title:
                        img_thread = threading.Thread(target=_fetch_img, daemon=True)
                        img_thread.start()
                    result, kws, kw_zh, und, engine = self._do_translate(title, pinfo)
                    if img_thread is not None:
                        img_thread.join(timeout=25)  # 翻译完等图片收尾（一般早已完成）
                    # 大模型偶尔漏掉整档（如主宽词为空）：用离线同档词回填，避免空卡
                    try:
                        if isinstance(kws, dict):
                            offline = extract_keywords_tiered(title)
                            for tier in ("precise", "main", "related", "similar"):
                                if not kws.get(tier):
                                    kws[tier] = offline.get(tier, [])[:4]
                            # v2.12.40（用户截图：主宽词整卡消失）：离线也补不出的
                            # 档位从标题前几个词派生，四档卡永远齐、不再缺卡
                            if not kws.get("main"):
                                toks = [t for t in re.split(r"[^A-Za-z0-9]+", title)
                                        if t]
                                if len(toks) >= 2:
                                    kws["main"] = [" ".join(toks[:3]),
                                                   " ".join(toks[:2])]
                                elif toks:
                                    kws["main"] = [toks[0]]
                            if not kws.get("similar") and kws.get("related"):
                                kws["similar"] = list(kws["related"])[:4]
                    except Exception:
                        pass
                    # v2.12.40：规格值中文化（如 2-arm → 双臂款）——后台线程逐条
                    # 翻译，不卡 UI；翻译结果挂 extras["variants_zh"]，渲染时映射
                    try:
                        var = extras.get("variants") or {}
                        vals = [str(v).strip() for v in (var.get("values") or [])
                                if str(v).strip()]
                        if vals:
                            vz = {}
                            for v in vals[:12]:
                                # v2.12.42：本地词典优先（颜色/件数秒出中文，稳）
                                zh_local = _variant_to_zh(v)
                                if zh_local != v:
                                    vz[v] = zh_local
                                    continue
                                # 纯数字（1/2/4 件数）跳过——机翻会译成「第一章」
                                if re.fullmatch(r"\d+(?:\.\d+)?", v):
                                    continue
                                try:
                                    zh = self.translator.translate(v)
                                except Exception:
                                    zh = ""
                                if zh and not zh.startswith("[翻译失败]") and zh != v:
                                    vz[v] = zh
                            if vz:
                                extras["variants_zh"] = vz
                    except Exception:
                        pass
                    # v2.12.26：卖家精灵数据词/自动毛利率查询已随在线功能移除
                    self._job_q.put(("done_translate", (
                        seq, result, kws, kw_zh, und,
                        (title, pinfo, img_url, dims, price), engine, extras)))
                    self._job_q.put(("idle", (seq,)))
                elif kind == "fetch":
                    # v2.12.40（用户要求"不要报错，要它自己搞定"+"不能落离线
                    # 数据，必须读到详情页"）：被亚马逊限流时不报错、不降级——
                    # 抓取链内部静默重试，间隔 30s→60s→90s 逐次放宽（限流一般
                    # 几分钟内解封），期间计时器一直显示"抓取中…Ns"，取消随时
                    # 可中断睡眠。四轮全失败才真正报错（之后还有 60s 自动重试）。
                    asin = extract_asin(str(payload or "")) or ""
                    waits = (0, 30, 60, 90)
                    title = pinfo = img_url = dims = price = ""
                    fetch_err: Exception | None = None
                    for wait in waits:
                        if wait:
                            for _ in range(wait * 2):
                                if fetch_cancelled():
                                    break
                                time.sleep(0.5)
                            if fetch_cancelled():
                                raise RuntimeError("任务已取消")
                        extras = {}
                        try:
                            try:
                                (title, pinfo, img_url, dims, price) = fetch_product(
                                    payload, extras_out=extras, with_reviews=True)
                            except TypeError:
                                # 兼容旧签名（防御性）：无 extras 参数时退回 5 元组
                                (title, pinfo, img_url, dims, price) = fetch_product(payload)
                            fetch_err = None
                            break
                        except Exception as ex:
                            fetch_err = ex
                            continue
                    if fetch_err is not None:
                        raise fetch_err
                    extras.setdefault("asin", asin)
                    self._job_q.put(("done_fetch", (seq, title, pinfo, img_url,
                                                    dims, price, asin, extras)))
                    # fetch 成功故意不 put idle：由 done_fetch 处理器启动 translate，translate 完成才统一 idle
            except Exception as e:
                self.log.warning("job[%s#%d] 异常: %s: %s", kind, seq, type(e).__name__, e)
                self._job_q.put(("error", (seq, str(e))))
                self._job_q.put(("idle", (seq,)))

        threading.Thread(target=worker, daemon=True).start()

    def _auto_retry_fetch(self, seconds: int = 60):
        """v2.12.40：被亚马逊拦截后倒计时自动重试同一条链接（一次）。

        限流是按 IP 的，dp→预热→搜索→卡片四道自愈都拦时只能等解封；
        与其让用户干盯着，软件自己倒计时重试。期间用户手动提交任何
        新任务（busy=True）倒计时自动作废。
        """
        self._auto_retry_deadline = time.monotonic() + seconds
        self._auto_retry_token = getattr(self, "_auto_retry_token", 0) + 1
        tok = self._auto_retry_token

        def tick():
            if tok != self._auto_retry_token or self._busy:
                return  # 用户已手动开始新任务，倒计时作废
            left = self._auto_retry_deadline - time.monotonic()
            if left <= 0:
                self._submit_job("fetch", self._last_fetch_payload)
                return
            try:
                self._status_lbl.configure(
                    text=f"被亚马逊拦截，{left:.0f} 秒后自动重试同一条链接",
                    fg="#c0392b")
            except Exception:
                pass
            self.root.after(500, tick)

        tick()

    def _job_tick(self):
        """v2.12.39：任务计时器——抓取/翻译期间状态栏实时跳秒。"""
        if not self._busy:
            return
        t = time.monotonic() - self._job_t0
        label = "抓取中" if getattr(self, "_job_kind", "") == "fetch" else "翻译中"
        try:
            self._status_lbl.configure(
                text=f"{label}… {t:.0f}s（点『取消』可中止）", fg=C_BRAND_PR)
            self._status_clear_after = self.root.after(500, self._job_tick)
        except Exception:
            pass

    def _cancel_current_job(self):
        """取消进行中的任务：
        1) 序号 +1，在途 worker 的结果按旧序号丢弃（原有机制）；
        2) v2.12.31：cancel_pending() 真中断底层抓取（WKWebView stopLoading），
           不再只是"假取消"等它跑完；
        3) LLM 请求本身无法中断，但结果不再落地——不白屏、不覆盖后续输入。
        """
        if not self._busy:
            return
        self._job_seq += 1
        self._busy = False
        self._pending_translate = False
        self._llm_cancel.set()   # v2.12.36：翻译流式循环逐片检查，秒停
        try:
            cancel_pending()
        except Exception:
            pass
        self._set_busy_ui(False)
        self._flash_status("已取消", color=C_SUB)

    def _do_translate(self, title: str, product_info: str = ""):
        client = self.llm_client
        if client:
            if self._llm_cancel.is_set():
                return ("", {}, "", {}, "cancelled")
            try:
                translation, kws, kw_zh, und = client.translate_and_keywords(
                    title, product_info, check_cancel=self._llm_cancel.is_set)
                # v2.12.39：模型漏配中文对照时逐条离线补齐（不再整排纯英文）
                miss = sum(1 for tks in kws.values() for kw in tks
                           if not (kw_zh or {}).get(kw))
                if miss:
                    extra = self._offline_kw_zh_for(kws)
                    if extra:
                        kw_zh = dict(kw_zh or {})
                        kw_zh.update(extra)
                        self.log.info(f"kw_zh 缺 {miss} 条，离线补齐 {len(extra)} 条")
                if translation and any(kws.values()):
                    return translation, kws, kw_zh, und, "llm"
                # LLM 返回空，明确告诉用户走了离线（不是静默）
                return self._fallback_with_flag(title, "llm_empty")
            except Exception as e:
                if self._llm_cancel.is_set():
                    return ("", {}, "", {}, "cancelled")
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

    def _offline_kw_zh_for(self, kws_by_tier: dict) -> dict:
        """v2.12.39：为 LLM 漏配中文的关键词逐条离线补翻译（带缓存与去重）。"""
        out: dict[str, str] = {}
        for tier_kws in (kws_by_tier or {}).values():
            for kw in tier_kws:
                if kw in out or len(out) >= 16:
                    continue
                try:
                    zh = self.translator.translate(kw)
                except Exception:
                    continue
                if zh and not zh.startswith("[翻译失败]"):
                    out[kw] = zh
        return out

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
        # v2.12.48：批量抓取进度（不进主任务状态机，独立更新弹窗）
        if kind == "batch_progress":
            idx, total, item = data
            rows = getattr(self, "_batch_rows", None)
            if rows is None:
                return
            rows.append(item)
            label = (f"[{idx}/{total}] " + str(item.get("title") or "")[:56]
                     + (f"  ${item['price']}" if item.get("price") else "")
                     if item.get("ok") else
                     f"[{idx}/{total}] ✗ {item.get('line','')[:40]} · {item.get('err','')}")
            try:
                self._batch_list.insert("end", label)
                self._batch_list.see("end")
                self._batch_status.configure(text=f"抓取中 {idx}/{total}…", fg=C_SUB)
            except Exception:
                pass
            return
        if kind == "batch_done":
            rows = [x for x in data if x.get("ok")]
            try:
                self._batch_status.configure(
                    text=f"完成：成功 {len(rows)}/{len(data)} 条，可点「复制表格行」",
                    fg=C_SUCCESS)
            except Exception:
                pass
            return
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
            # 隐藏并停止进度条 + 取消按钮
            self._set_busy_ui(False)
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
            result, kws, kw_zh, und, src_payload, engine = data[:6]
            extras = data[6] if len(data) > 6 and isinstance(data[6], dict) else {}
            self._set_output(result)
            # 顺序重要：_render_keywords 内部会 _clear_keywords（隐藏旧理解卡），
            # 所以必须先渲染关键词，最后再显示本次的理解卡，否则刚显示就被清掉。
            payload = src_payload if isinstance(src_payload, tuple) else (str(src_payload), "", "")
            title, pinfo, img_url, dims, price = (tuple(payload) + ("", "", "", "", ""))[:5]
            # v2.12.43：传标题给关键词区，精准词档做 verbatim 原文核对标记
            self._render_keywords(kws, engine, kw_zh, title=str(title))
            self._render_understanding(und, product_info=pinfo,
                                       image_url=str(img_url or ""),
                                       dimensions=str(dims or ""), price=str(price or ""),
                                       extras=extras)
            msg = f"完成 · {engine}"
            # v2.12.39：完成时显示全程耗时
            try:
                total_t = time.monotonic() - self._job_t0
                msg += f" · 全程 {total_t:.0f}s"
            except Exception:
                pass
            self._flash_status(msg)
        elif kind == "done_fetch":
            # data 是解包后的 (title, pinfo, img_url, dims, price) —— 取字符串本身，别把元组塞进 Text
            title = str(data[0]) if data else ""
            pinfo = str(data[1]) if len(data) > 1 else ""
            img_url = str(data[2]) if len(data) > 2 else ""
            dims = str(data[3]) if len(data) > 3 else ""
            price = str(data[4]) if len(data) > 4 else ""
            asin = str(data[5]) if len(data) > 5 else ""
            extras = data[6] if len(data) > 6 and isinstance(data[6], dict) else {}
            self.input_text.delete("1.0", "end")
            self.input_text._placeholder_on = False
            self.input_text.insert("1.0", title)
            self.input_text.configure(fg=C_TEXT)
            self._auto_last = title
            # v2.12.48：保存完整快照，回填标题再次触发翻译时复用，绝不退化成空壳卡
            self._last_fetch_bundle = (title, pinfo, img_url, dims, price, asin, extras)
            # fetch 已完成，释放 busy 以启动 translate（fetch 的 worker 故意不 put idle）
            self._busy = False
            self._submit_job("translate", (title, pinfo, img_url, dims, price, asin, extras))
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
            self._set_busy_ui(False)
            msg = str(data[0]) if data else "未知错误"
            self._flash_status(f"出错了：{msg}", color="#c0392b")
            # v2.12.40：被亚马逊反爬拦截 → 倒计时 60 秒后自动重试同一条链接
            # （每个链接只自动重试一次，避免反复撞墙加重限流）
            if ("反爬拦截" in msg and seq == getattr(self, "_last_fetch_seq", None)
                    and seq != getattr(self, "_auto_retried_seq", -1)):
                self._auto_retried_seq = seq
                self._auto_retry_fetch(60)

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
                    # v2.12.39：卡死现场全线程栈转储——下次卡死可精确归因
                    try:
                        import faulthandler
                        f2 = open(os.path.join(d, "hang.log"), "a", encoding="utf-8")
                        try:
                            f2.write("---- 全线程栈转储 ----\n")
                            faulthandler.dump_traceback(file=f2)
                            f2.write("--------------------\n")
                        finally:
                            f2.close()
                    except Exception:
                        pass
                    self.log.error("主循环疑似卡死（心跳停滞 >8s）")
            except Exception:
                pass


# ===================== 单实例锁 =====================
_MUTEX_NAME = "AmazonTranslator_SingleInstance_v28"
_MUTEX_HANDLE = None
_LOCK_FH = None  # macOS/Linux flock 句柄（保持引用防止 GC 释放锁）


def _write_wake_signal():
    """v2.12.49：已有实例在后台隐藏运行时，双击 App / exe 唤醒其窗口。"""
    try:
        from .config import config_dir
        p = config_dir() / "tray_wake.signal"
        p.write_text(f"{time.time()}", encoding="utf-8")
    except Exception:
        pass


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
                _write_wake_signal()  # 唤醒已在后台运行的旧实例
                sys.exit(0)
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
            _write_wake_signal()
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
