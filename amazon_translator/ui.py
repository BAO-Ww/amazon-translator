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
from .amazon_scraper import fetch_product, extract_asin, fetch_image_by_title
from .webview_fetcher import configure_proxy
from .llm import LLMClient
from .sellersprite import (
    SellerspriteError, derive_seed, fetch_keyword_data, format_chip_line,
    calc_margin, parse_price_usd, fetch_product_margin, fetch_product_margin_by_title,
    LOGIN_URL, LOGIN_URL_MARKER,
)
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
    "ss": "#fdeeda",   # 卖家精灵数据词 · 金橙
}
# 卖家精灵数据词档配色（v2.12.12：真实市场数据，区别于四档"从标题提取"的词）
C_SS_FG = "#8a4a00"; C_SS_BG = C_CARD_WHITE; C_SS_ACC = "#c96a00"
# 产品理解卡配色（白底）
C_UND_BG = "#ffffff"; C_UND_ACC = "#2b6fd6"
C_UND_W = 560  # 产品理解竖列固定宽（用户令放宽）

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
        self._reflow_widths: dict = {}  # tier -> 上次排布可用宽（防重复重排）
        self._status_clear_after = None
        self._update_available = None  # 新版本号（有值时状态栏可点击下载安装包）
        self._update_downloading = False  # 下载中标志：防重复点击
        self._update_dl_path = None      # 下载完成后的文件路径
        self._ss_logging_in = False      # 登录进行中，防重复触发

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

    def _on_close(self):
        # 退出前保存窗口大小/位置（v2.12.13）
        try:
            self._remember_geometry()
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

        # 卖家精灵登录告警条（常驻醒目：登录失效时显示，点击重新登录；默认隐藏）
        self._ss_alert_lbl = tk.Label(
            right, text="", bg="#fff2e0", fg="#c04400",
            font=_FONTS.f["sub"], cursor="hand2", padx=10, pady=2)
        self._ss_alert_lbl.bind("<Button-1>", lambda e: self._open_ss_login())
        self._ss_alert_lbl.pack(side="right", padx=(0, 12))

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
            placeholder="双击粘贴标题/亚马逊链接 · 单击复制",
        )
        # v2.12.22：原文框改为「单击复制 / 双击粘贴」（原单击直接粘贴）。
        # 单击延迟 260ms 执行复制，给双击留取消窗口；双击时取消复制定时器再粘贴。
        self._input_click_after = None
        self.input_text.bind("<Button-1>", self._on_input_click, add="+")
        self.input_text.bind("<Double-Button-1>", self._on_input_double, add="+")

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

        # 左右分区：左=产品理解竖列，右=关键词卡片列
        #   中间横向分隔条可拖拽调宽度（v2.12.14 全面板可拉伸）
        content = tk.PanedWindow(
            kw_root, orient="horizontal", bg=C_BORDER_FT,
            sashwidth=8, sashrelief="flat", bd=0,
        )
        content.pack(fill="both", expand=True)

        # ---- 左：产品理解竖列（初始宽，内部可滚动，拖动分隔条可调宽）----
        self._und_wrap = tk.Frame(content, bg=C_PAGE)
        content.add(self._und_wrap, width=C_UND_W, stretch="always")
        self._build_und_column(self._und_wrap)

        # ---- 右：卡片竖排（v2.12.12 加了数据词+毛利率卡，总高可超窗口：
        #      整列放进可滚动画布，滚轮跟随指针位置生效）----
        self._kw_wrap = tk.Frame(content, bg=C_PAGE)
        content.add(self._kw_wrap, stretch="always")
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
        self._kw_grid.columnconfigure(0, weight=1)

        def _on_kw_wheel(e):
            try:
                delta = -1 if e.delta > 0 else 1
                self._kw_canvas.yview_scroll(delta, "units")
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

        # 四档卡片：单列；标题 Pill 注明档名 + 灰字注明"是什么"
        self.kw_chips = {}
        self._tier_head_rows = {}
        self._tier_cards = {}
        self._tier_rows = {}
        # v2.12.14 还原旧布局：四档关键词在上，数据词/毛利率在下
        for idx, (tier, label, sub, bg, fg, acc) in enumerate((
            ("precise", "精准词",   "是什么：标题原文里直接定位这个产品的搜索词", C_TP_BG, C_TP_FG, "#1f6f3a"),
            ("main",    "主宽词",   "是什么：同类品 / 品类 / 材质的宽泛词",       C_TM_BG, C_TM_FG, "#205494"),
            ("related", "相关词",   "是什么：标题里其余搜索词（型号/数量/特征）", C_TR_BG, C_TR_FG, "#a95518"),
            ("similar", "同功能词", "是什么：读懂产品后同类替代品的其它叫法",     C_TS_BG, C_TS_FG, "#6b46b8"),
            ("ss",      "数据词",   "是什么：卖家精灵的真实市场数据（月搜/月买/ABA排名/PPC竞价），点击复制", C_SS_BG, C_SS_FG, C_SS_ACC),
        )):
            tier_card = tk.Frame(
                self._kw_grid, bg=bg,
                highlightthickness=1, highlightbackground=C_BORDER,
                padx=10, pady=6,
            )
            card_row = idx  # 四档在上(row0-3)、数据词(row4)、毛利率(row5)
            tier_card.grid(row=card_row, column=0, sticky="ew", pady=(0, 10))
            self._tier_cards[tier] = tier_card
            self._tier_rows[tier] = card_row

            # 档内标题行：胶囊标签（acc 深底白字）+ 灰字说明
            head_row = tk.Frame(tier_card, bg=bg)
            head_row.pack(fill="x")
            Pill(head_row, label, acc, "#ffffff", _FONTS.f["sub"],
                 padx=12, pady=2).widget.pack(side="left", padx=(0, 8))
            tk.Label(head_row, text="· " + sub, bg=bg, fg=C_SUB,
                     font=_FONTS.f["sub"]).pack(side="left")
            self._tier_head_rows[tier] = head_row

            # 数据词的说明/登录入口单独占一行：放在标题下、胶囊组上，
            # 不会被长标题挤没（v2.12.13 修"数据词卡什么都没有"）
            if tier == "ss":
                self._ss_note_lbl = tk.Label(
                    tier_card, text="", bg=bg, fg=C_SUB, font=_FONTS.f["sub"],
                    anchor="w", justify="left", wraplength=420)
                self._ss_note_lbl.pack(fill="x", pady=(3, 0))
                self._auto_wrap(self._ss_note_lbl, pad=24)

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

        # ---- 毛利率试算卡（v2.12.12）：不进 kw_chips（控件常驻，查询不清空）----
        self._build_margin_card(self._kw_grid)

    def _build_margin_card(self, parent):
        """毛利率卡：上半区自动读取卖家精灵数据（按 ASIN），下半区手动试算兜底。"""
        card = tk.Frame(parent, bg=C_CARD_WHITE, highlightthickness=1,
                        highlightbackground=C_BORDER, padx=10, pady=6)
        card.grid(row=5, column=0, sticky="ew", pady=(0, 10))  # 数据词下方（v2.12.14 还原旧布局）

        head_row = tk.Frame(card, bg=C_CARD_WHITE)
        head_row.pack(fill="x")
        Pill(head_row, "毛利率", "#0e7c66", "#ffffff", _FONTS.f["sub"],
             padx=12, pady=2).widget.pack(side="left", padx=(0, 8))
        tk.Label(head_row, text="· 链接查询自动读取卖家精灵数据；纯标题可用下方试算",
                 bg=C_CARD_WHITE, fg=C_SUB, font=_FONTS.f["sub"]).pack(side="left")

        # 自动数据行（卖家精灵产品研究：profit/fba/price）
        self._ss_margin_lbl = tk.Label(
            card, text="贴链接或标题自动读取毛利率（首次需点数据词卡的登录入口）",
            bg="#edfaf4", fg=C_SUB, font=_FONTS.f["ui"],
            anchor="w", justify="left", wraplength=900, padx=6, pady=4)
        self._ss_margin_lbl.pack(fill="x", pady=(4, 0))
        self._auto_wrap(self._ss_margin_lbl, pad=24)

        preset = app_config.get_margin_preset()

        def preset_val(key, default=""):
            v = str(preset.get(key, "") or "")
            return v if v else default

        self._margin_vars = {}
        body = tk.Frame(card, bg=C_CARD_WHITE)
        body.pack(fill="x", pady=(5, 0))
        fields = [("标价$", "price"), ("采购¥", "purchase"), ("头程¥", "freight"),
                  ("FBA$", "fba"), ("佣金%", "commission"), ("汇率", "fx")]
        defaults = {"commission": "15", "fx": "7.2"}
        for i, (label, key) in enumerate(fields):
            cell = tk.Frame(body, bg=C_CARD_WHITE)
            cell.grid(row=i // 3, column=i % 3, sticky="w",
                      padx=(0, 14), pady=2)
            tk.Label(cell, text=label, bg=C_CARD_WHITE, fg=C_TEXT,
                     font=_FONTS.f["sub"]).pack(side="left")
            var = tk.StringVar(value=preset_val(key, defaults.get(key, "")))
            tk.Entry(cell, textvariable=var, width=8, font=_FONTS.f["sub"],
                     bg="#ffffff", fg=C_TEXT, relief="solid", bd=1,
                     highlightthickness=1, highlightcolor=C_BRAND,
                     highlightbackground=C_BORDER,
                     ).pack(side="left", padx=(4, 0), ipady=2)
            self._margin_vars[key] = var
            var.trace_add("write", lambda *a, k=key: self._on_margin_input(k))

        self._margin_result_lbl = tk.Label(
            card, text="", bg=C_CARD_WHITE, fg=C_SUB, font=_FONTS.f["ui"],
            anchor="w", justify="left", wraplength=900)
        self._margin_result_lbl.pack(fill="x", pady=(4, 0))
        self._auto_wrap(self._margin_result_lbl, pad=24)
        self._margin_prev_auto_price = None
        self._margin_after = None
        self._recompute_margin()

    def _on_margin_input(self, key):
        """任一成本输入变化：防抖后重算 + 记住输入。"""
        if getattr(self, "_margin_after", None):
            try:
                self.root.after_cancel(self._margin_after)
            except Exception:
                pass
        self._margin_after = self.root.after(300, self._recompute_margin)

    def _recompute_margin(self):
        """按当前输入实时计算毛利率并写回结果行（同时持久化预设）。"""
        if not hasattr(self, "_margin_vars"):
            return
        g = lambda k: self._margin_vars[k].get().strip()
        try:
            app_config.set_margin_preset({k: g(k) for k in self._margin_vars})
        except Exception:
            pass
        lbl = self._margin_result_lbl
        if not g("price") or not g("purchase"):
            lbl.configure(
                text="填采购价即自动计算；标价在抓取商品页后自动带入"
                     "（佣金/FBA费不填按 0 算，佣金默认 15%）",
                fg=C_SUB)
            return
        res = calc_margin(g("price") or None, g("purchase") or None,
                          g("freight") or 0, g("fba") or 0,
                          g("commission") or 15, g("fx") or 7.2)
        if res is None:
            lbl.configure(text="输入有误：标价/汇率需为正数，其余可为 0",
                          fg="#c0392b")
            return
        color = C_SUCCESS if res["margin_pct"] >= 0 else "#c0392b"
        # v2.12.16：结果行不再显示 ¥ 换算，也不堆货币符号，只给数字
        lbl.configure(
            text=(f"毛利率 {res['margin_pct']:.1f}%   ·   每件毛利 "
                  f"{res['profit']:.2f}   ·   "
                  f"佣金 {res['commission']:.2f} + FBA + 折算成本 "
                  f"{res['cost_usd']:.2f}"),
            fg=color)

    def _auto_fill_margin_price(self, price_text):
        """抓取到的页面标价自动带入试算卡（不覆盖用户手改的值）。"""
        if not hasattr(self, "_margin_vars"):
            return
        v = parse_price_usd(price_text)
        if v is None:
            return
        var = self._margin_vars["price"]
        cur = var.get().strip()
        prev = self._margin_prev_auto_price
        # 空着，或仍是上一次自动带入的值 → 更新；用户手改过则不动
        if cur == "" or (prev is not None and cur == prev):
            new = f"{v:g}"
            var.set(new)
            self._margin_prev_auto_price = new

    def _render_ss_margin(self, data):
        """显示卖家精灵自动读取的毛利率；自动填入标价/FBA到试算输入。"""
        lbl = getattr(self, "_ss_margin_lbl", None)
        if lbl is None or not lbl.winfo_exists():
            return
        try:
            lbl.unbind("<Button-1>")
        except Exception:
            pass
        lbl.configure(bg="#edfaf4", fg=C_SUB, cursor="arrow")
        if not data:
            lbl.configure(text="贴链接或标题自动读取毛利率（首次需点数据词卡的登录入口）")
            return
        err = str(data.get("error") or "").strip()
        if err:
            if data.get("auth"):
                lbl.configure(text="未登录卖家精灵 —— 点这里登录后自动读取毛利率",
                              fg=C_BRAND, cursor="hand2")
                lbl.bind("<Button-1>", lambda e: self._open_ss_login())
                self._on_ss_auth_failed()
            else:
                lbl.configure(text=f"毛利率未获取：{err}")
            return
        profit = float(data.get("profit_pct") or 0)
        price = data.get("price")
        fba = data.get("fba")
        units = data.get("total_units")
        parts = [f"卖家精灵毛利率 {profit:.1f}%"]
        if data.get("estimated"):
            parts.append("匹配商品估算")
        # v2.12.16：价格只给数字，不加货币符号、不换算人民币
        if price is not None:
            parts.append(f"标价 {float(price):.2f}")
        if fba is not None:
            parts.append(f"FBA费 {float(fba):.2f}")
        if units:
            parts.append(f"月销 {int(units):,}")
        lbl.configure(text="   ·   ".join(parts),
                      fg=C_SUCCESS if profit >= 0 else "#c0392b")
        # 自动填入试算输入（标价/FBA），用户仍可手改
        if price is not None:
            self._auto_fill_margin_price(f"${float(price):.2f}")
        if fba is not None:
            fv = f"{float(fba):g}"
            var = self._margin_vars.get("fba")
            if var is not None and (not var.get().strip() or str(var.get().strip()) == "0"):
                var.set(fv)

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
                delta = -1 if e.delta > 0 else 1
                self._und_canvas.yview_scroll(delta, "units")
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
        dlg.geometry("560x540")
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

        # ---- Amazon 抓取代理（真实内核抓取出英文页的关键开关） ----
        tk.Frame(card, bg=C_CARD, height=18).pack(fill="x")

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

        # ---- 卖家精灵数据词开关（v2.12.12） ----
        tk.Frame(card, bg=C_CARD, height=18).pack(fill="x")

        tk.Label(card, text="卖家精灵数据词", bg=C_CARD, fg=C_TEXT,
                 font=_FONTS.f["ui"]).pack(anchor="w")
        tk.Label(
            card,
            text="翻译完成后自动查询卖家精灵「关键词挖掘」：月搜索量 / 月购买量 / "
                 "ABA 排名 / 中文翻译 / PPC 建议竞价（游客额度每词 20 条，无需登录）。",
            bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            wraplength=480, justify="left",
        ).pack(anchor="w", pady=(2, 6))

        self._ss_toggle_pill = Pill(
            card, "开启中（点击关闭）" if app_config.get_sellersprite_enabled()
            else "已关闭（点击开启）",
            C_SUCCESS if app_config.get_sellersprite_enabled() else C_BORDER,
            "#ffffff" if app_config.get_sellersprite_enabled() else C_TEXT,
            _FONTS.f["sub"], on_click=self._toggle_sellersprite,
            padx=12, pady=5,
        )
        self._ss_toggle_pill.widget.pack(anchor="w")

        # ---- 卖家精灵账号（保存后登录失效时自动填写登录）----
        tk.Frame(card, bg=C_CARD, height=14).pack(fill="x")
        tk.Label(card, text="卖家精灵账号（自动登录）", bg=C_CARD, fg=C_TEXT,
                 font=_FONTS.f["ui"]).pack(anchor="w")
        tk.Label(
            card,
            text="存本机，仅用于登录失效时自动填写；账号密码不会上传。",
            bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            wraplength=480, justify="left",
        ).pack(anchor="w", pady=(2, 4))

        cred = app_config.get_ss_credentials()
        self._ss_email_var = tk.StringVar(value=cred.get("email", ""))
        self._ss_pwd_var = tk.StringVar(value=cred.get("password", ""))
        cred_row = tk.Frame(card, bg=C_CARD)
        cred_row.pack(fill="x", anchor="w")
        tk.Label(cred_row, text="账号", bg=C_CARD, fg=C_SUB,
                 font=_FONTS.f["sub"]).pack(side="left")
        tk.Entry(cred_row, textvariable=self._ss_email_var, width=22,
                 font=_FONTS.f["sub"], bg="#ffffff", fg=C_TEXT,
                 relief="solid", bd=1, highlightthickness=1,
                 highlightcolor=C_BRAND, highlightbackground=C_BORDER,
                 ).pack(side="left", padx=(4, 12), ipady=2)
        tk.Label(cred_row, text="密码", bg=C_CARD, fg=C_SUB,
                 font=_FONTS.f["sub"]).pack(side="left")
        tk.Entry(cred_row, textvariable=self._ss_pwd_var, width=20, show="•",
                 font=_FONTS.f["sub"], bg="#ffffff", fg=C_TEXT,
                 relief="solid", bd=1, highlightthickness=1,
                 highlightcolor=C_BRAND, highlightbackground=C_BORDER,
                 ).pack(side="left", padx=(4, 0), ipady=2)
        Pill(card, "保存账号并登录", C_BRAND, "#ffffff", _FONTS.f["sub"],
             on_click=self._save_ss_credentials, padx=12, pady=5,
             ).widget.pack(anchor="w", pady=(6, 0))

        self._settings_hint = tk.Label(
            card, text="", bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
            anchor="w", wraplength=480, justify="left",
        )
        self._settings_hint.pack(fill="x", pady=(6, 0))

    def _save_ss_credentials(self):
        """保存卖家精灵账号密码，并立即用其自动登录一次。"""
        email = (self._ss_email_var.get() or "").strip()
        pwd = self._ss_pwd_var.get() or ""
        if not email or not pwd:
            self._settings_hint.configure(text="账号和密码都要填", fg="#c0392b")
            return
        app_config.set_ss_credentials(email, pwd)
        self._settings_hint.configure(
            text="账号已保存到本机，正在登录…", fg=C_SUCCESS)
        # 用户主动点保存才登录（非后台自动）；不再需要 _ss_auto_login_tried 标志
        self.root.after(200, self._open_ss_login)

    def _save_amazon_proxy(self):
        """保存 Amazon 抓取代理并立即对真实内核生效。"""
        url = (self._amazon_proxy_var.get() or "").strip()
        app_config.set_amazon_proxy(url)
        configure_proxy(url)
        self._settings_hint.configure(
            text="已保存抓取代理：" + (url or "直连（页面可能为中文）"),
            fg=C_SUCCESS)

    def _toggle_sellersprite(self):
        """切换卖家精灵数据词：即时保存，按钮自改文案/配色。"""
        enabled = not app_config.get_sellersprite_enabled()
        app_config.set_sellersprite_enabled(enabled)
        p = self._ss_toggle_pill
        p.configure(
            text="开启中（点击关闭）" if enabled else "已关闭（点击开启）",
            bg=C_SUCCESS if enabled else C_BORDER,
            fg="#ffffff" if enabled else C_TEXT,
        )
        self._settings_hint.configure(
            text="数据词已开启" if enabled else "数据词已关闭（本轮查询不再拉取）",
            fg=C_SUCCESS)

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

    def _on_input_click(self, _e=None):
        """v2.12.22：单击原文框 → 延迟 260ms 复制框内文字（给双击留取消窗口）。"""
        if getattr(self, "_input_click_after", None):
            try:
                self.root.after_cancel(self._input_click_after)
            except Exception:
                pass
        self._input_click_after = self.root.after(260, self._copy_input_text)

    def _on_input_double(self, _e=None):
        """v2.12.22：双击原文框 → 取消单击复制，粘贴剪贴板内容并翻译提取。"""
        if getattr(self, "_input_click_after", None):
            try:
                self.root.after_cancel(self._input_click_after)
            except Exception:
                pass
            self._input_click_after = None
        self._paste_to_input()

    def _copy_input_text(self):
        """单击原文框真正执行的动作：把框里现有文字复制到剪贴板。"""
        self._input_click_after = None
        text = self.input_text.get("1.0", "end").strip()
        if not text or getattr(self.input_text, "_placeholder_on", False):
            return
        self._copy_to_clipboard(text, note="✓ 已复制原文")
        self._flash_status("已复制原文")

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
            inner_w = C_UND_W - 40

        # ---- 顶部一行：首图（左，尺寸保持原样）+ 产品介绍（右）----
        # v2.12.16：按用户要求把产品介绍挪到图片右边，不再堆在理解字段下面。
        self._und_image_ref = None  # 防 GC
        self._und_image_url = (image_url or "").strip()
        top_card = self._und_mini_card(body)
        top_row = tk.Frame(top_card, bg=C_CARD)
        top_row.pack(fill="x")

        # v2.12.19：必须显式给 height，否则 pack_propagate(False) 下 Frame
        # 高度只有默认 1px，图片被裁成一条细线（用户截图反馈"图片没显示"）。
        img_holder = tk.Frame(top_row, bg=C_CARD, width=180, height=180)
        img_holder.pack(side="left", anchor="n")
        img_holder.pack_propagate(False)
        self._und_click_after = None  # 单击延迟复制定时器（双击时取消）
        if self._und_image_url:
            photo = self._load_web_image(self._und_image_url, size=(180, 180))
            if photo:
                self._und_image_ref = photo
                lbl = tk.Label(img_holder, image=photo, bg=C_CARD, cursor="hand2")
                lbl.pack(anchor="w")
                # 单击=复制图片（延迟 260ms），双击=看大图（取消单击）
                lbl.bind("<Button-1>", self._on_und_image_click)
                lbl.bind("<Double-Button-1>", self._on_und_image_double)
                lbl.bind("<MouseWheel>", self._und_wheel, add="+")
            else:
                tk.Label(img_holder, text="首图加载失败\n（点我重试）", bg=C_CARD,
                         fg=C_SUB, font=_FONTS.f["sub"], cursor="hand2",
                         width=18).pack(anchor="w")
        else:
            tk.Label(img_holder, text="无首图", bg=C_CARD, fg=C_SUB,
                     font=_FONTS.f["sub"], width=18, height=10).pack(anchor="w")

        intro_holder = tk.Frame(top_row, bg=C_CARD)
        intro_holder.pack(side="left", fill="both", expand=True, padx=(10, 0))
        Pill(intro_holder, "产品介绍", "#6b4fa0", "#ffffff", _FONTS.f["sub"],
             padx=8, pady=2).widget.pack(side="top", anchor="w")
        intro_zh = str(und.get("intro_zh", "") or "").strip()
        if intro_zh:
            lines = [ln.strip().lstrip("· ").strip() for ln in intro_zh.split("\n") if ln.strip()]
        else:
            lines = [ln.strip().lstrip("· ").strip() for ln in pinfo.split("\n") if ln.strip()]
        if lines:
            self._plain_text(intro_holder, "；".join(lines),
                             wrap_px=inner_w - 210, pady=(6, 0), side="top")
        else:
            tk.Label(intro_holder, text="（该页面未抓到产品介绍）", bg=C_CARD,
                     fg=C_PLACE, font=_FONTS.f["sub"],
                     anchor="w", justify="left").pack(side="top", anchor="w", pady=(6, 0))

        # v2.12.20：用户要求"用在哪里 / 还能用在"也放上顶部卡（跟首图+介绍同排）
        for _lbl, _key in (("用在哪里", "where"), ("还能用在", "more")):
            _txt = fields[_key].strip()
            if not _txt:
                continue
            Pill(intro_holder, _lbl, C_UND_ACC, "#ffffff", _FONTS.f["sub"],
                 padx=8, pady=2).widget.pack(side="top", anchor="w", pady=(6, 0))
            self._plain_text(intro_holder, _txt,
                             wrap_px=inner_w - 210, pady=(4, 0), side="top")

        # ---- v2.12.25：核心四字段(是什么/尺寸/价格/ASIN)一排4列，其余短字段2列 ----
        top_items: list[tuple[str, str, str]] = []     # 首排 4 列核心字段
        short_items: list[tuple[str, str, str]] = []   # 其余短字段 2 列

        def add_short(label, text, fg, top=False):
            text = (text or "").strip()
            if text:
                (top_items if top else short_items).append((label, text, fg))

        def field_row(label, text, fg):
            """长字段：独占整行。"""
            text = (text or "").strip()
            if not text:
                return
            row = self._und_mini_card(body)
            Pill(row, label, C_UND_ACC, "#ffffff", _FONTS.f["sub"],
                 padx=8, pady=2).widget.pack(side="top", anchor="w")
            self._plain_text(row, text, wrap_px=inner_w - 24,
                             pady=(6, 0), side="top")

        add_short("是什么", fields["what"], C_UND_ACC, top=True)
        add_short("干什么用", fields["use"], C_UND_ACC)
        # 尺寸：只显示详情页尺寸，且只换算成厘米
        dim_text = self._dimensions_only_cm(dimensions) if dimensions else ""
        if not dim_text:
            dim_text = self._dimensions_only_cm(fields["size"])
        if dim_text:
            add_short("尺寸大小", dim_text, "#a95518", top=True)
        # 页面标价：只要数字
        if price:
            price_num = self._only_number(price)
            if price_num:
                add_short("页面标价", price_num, "#a95518", top=True)
        # where / more 已移到顶部卡，这里不再重复
        add_short("选品建议", fields["advice"], C_SUCCESS)
        add_short("替代品", fields["alt"], C_UND_ACC)

        # v2.12.22 新增字段：产品重量进首排（用户要求与是什么/尺寸/价格/ASIN同排）
        if extras.get("weight"):
            add_short("产品重量", str(extras["weight"]).strip(), "#a95518", top=True)
        asin_val = str(extras.get("asin", "") or "").strip()
        if asin_val:
            add_short("ASIN", asin_val, "#6b4fa0", top=True)
        if extras.get("components"):
            add_short("包含组件", str(extras["components"]).strip(), C_UND_ACC)
        var = extras.get("variants") or {}
        if var.get("count"):
            var_txt = f"共 {var['count']} 种规格（{var.get('dim', '变体')}）：" + ", ".join(
                str(v) for v in var.get("values", []))
            add_short("变体规格", var_txt, C_UND_ACC)
        rt = extras.get("ratings") or {}
        if rt.get("avg") or rt.get("count"):
            rate_txt = f"平均 {rt.get('avg', '—')} 星 · {rt.get('count', '0')} 条评价"
            add_short("客户评价", rate_txt, "#a95518")

        # 短字段网格：grid + uniform 严格等宽，wrap 固定不反馈（否则两列参差）。
        def render_short_grid(items, ncols, tag):
            if not items:
                return
            grid_box = tk.Frame(body, bg=C_PAGE)
            grid_box.pack(fill="x")
            for c in range(ncols):
                grid_box.columnconfigure(c, weight=1, uniform=tag)
            gap = 8
            col_w = max(90, (inner_w - gap * (ncols - 1)) // ncols)
            for idx, (label, text, fg) in enumerate(items):
                r, c = divmod(idx, ncols)
                cell = tk.Frame(grid_box, bg=C_CARD, highlightthickness=1,
                                highlightbackground=C_BORDER, padx=9, pady=8)
                cell.grid(row=r, column=c, sticky="nsew", padx=(0, gap), pady=(0, gap))
                cell.bind("<MouseWheel>", self._und_wheel, add="+")
                Pill(cell, label, C_UND_ACC, "#ffffff", _FONTS.f["sub"],
                     padx=8, pady=2).widget.pack(side="top", anchor="w")
                self._plain_text(cell, text, wrap_px=col_w - 26,
                                 pady=(6, 0), side="top", fixed_wrap=True)

        # 首排：是什么/尺寸/价格/ASIN/产品重量 五个核心字段一排 5 列
        render_short_grid(top_items, 5, "topcol")
        # 其余短字段两列
        render_short_grid(short_items, 2, "shortcol")

        # 长字段：客户差评、差评改善建议独占整行
        rev = extras.get("reviews") or {}
        neg = rev.get("negative") or []
        if neg:
            neg_lines = []
            for item in neg[:5]:
                star = str(item.get("stars", "?"))
                body = re.sub(r"\s+", " ", str(item.get("body", "")))[:180]
                neg_lines.append(f"[{star}星] {body}")
            field_row("客户差评", "\n".join(neg_lines), "#c0392b")
        review_advice = str(und.get("review_advice", "") or "").strip()
        if review_advice:
            field_row("差评改善建议", review_advice, C_SUCCESS)

        # 回到顶部（新一轮结果从图片开始看）
        try:
            self._und_canvas.yview_moveto(0)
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

    def _load_web_image(self, url: str, size=(140, 140)):
        """下载首图并缩放为 PhotoImage（主线程调用，tk 图片对象需主线程创建）。"""
        try:
            r = self._image_http_get(url)
            if r.status_code != 200 or not r.content:
                return None
            im = Image.open(io.BytesIO(r.content)).convert("RGB")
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
        try:
            r = self._image_http_get(url, timeout=20)
            if r.status_code != 200 or not r.content:
                raise RuntimeError("下载失败")
            im = Image.open(io.BytesIO(r.content)).convert("RGB")
        except Exception as e:
            self.log.warning(f"大图下载失败: {e}")
            self._flash_status("大图加载失败", color="#c0392b")
            return
        win = tk.Toplevel(self.root)
        win.title("首图大图")
        win.configure(bg="#222222")
        sw = win.winfo_screenwidth() - 120
        sh = win.winfo_screenheight() - 120
        im.thumbnail((sw, sh), Image.LANCZOS)
        ph = ImageTk.PhotoImage(im)
        self._und_large_ref = ph  # 防 GC
        lbl = tk.Label(win, image=ph, bg="#222222", cursor="hand2")
        lbl.pack(padx=10, pady=10)
        tk.Label(win, text="点击图片或按 Esc 关闭 · 单击小图 = 复制图片", bg="#222222",
                 fg="#aaaaaa", font=_FONTS.f["sub"]).pack(pady=(0, 8))
        lbl.bind("<Button-1>", lambda e: win.destroy())
        win.bind("<Escape>", lambda e: win.destroy())
        win.transient(self.root)
        win.grab_set()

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
            r = self._image_http_get(url)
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
                self._copy_to_clipboard(url, note="")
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
        # 数据词说明（月份/错误）也一并清掉，避免上一轮残留
        note_lbl = getattr(self, "_ss_note_lbl", None)
        if note_lbl is not None:
            try:
                if note_lbl.winfo_exists():
                    note_lbl.configure(text="")
            except Exception:
                pass
        # 新一轮查询开始：理解列恢复占位提示
        try:
            self._show_und_placeholder()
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

    def _render_ss_data(self, ss_data):
        """卖家精灵数据词卡（v2.12.12）：真实市场数据胶囊 + 月份说明。

        ss_data: {"keyword","total","month","items":[...]} 或 {"error": msg}；
        None = 功能关闭或本轮未查询（卡片留空即可，不显示噪音）。
        """
        box = self.kw_chips.get("ss")
        if box is None:
            return
        bg = box.cget("bg")
        for w in box.winfo_children():
            try:
                w.destroy()
            except Exception:
                pass
        self._tier_chips.pop("ss", None)
        self._tier_pills.pop("ss", None)

        # 标题下方的独立说明行（v2.12.13：不再塞在 head 右侧被挤没）
        note_lbl = getattr(self, "_ss_note_lbl", None)
        if note_lbl is None or not note_lbl.winfo_exists():
            return

        if not ss_data:
            note_lbl.configure(text="")
            return
        err = str(ss_data.get("error") or "").strip()
        if err:
            if ss_data.get("auth"):
                # 未登录：说明行变成登录入口（点击弹登录窗，成功后自动重查）
                note_lbl.configure(
                    text="未登录卖家精灵 —— 点这里登录后自动查询",
                    fg=C_BRAND, cursor="hand2")
                try:
                    note_lbl.unbind("<Button-1>")
                except Exception:
                    pass
                note_lbl.bind("<Button-1>", lambda e: self._open_ss_login())
                self._on_ss_auth_failed()
            else:
                note_lbl.configure(text=f"未获取（{err}）", fg=C_SUB, cursor="arrow")
            return
        items = ss_data.get("items") or []
        total = int(ss_data.get("total") or 0)
        month = str(ss_data.get("month") or "").strip()
        note = f"共 {total:,} 个相关词"
        if month:
            note = f"数据月份 {month} · {note}"
        if not items:
            note_lbl.configure(text=note + " · 游客额度未返回数据", cursor="arrow")
            return
        note_lbl.configure(text=note, cursor="arrow")
        # 拿到真实数据 = 登录有效，清掉顶部告警
        try:
            self._clear_ss_alert()
        except Exception:
            pass

        # 胶囊规格：显示文案两行（词 + 数据摘要），点击复制英文词
        specs = []
        for it in items:
            kw = it.get("keyword") or ""
            if not kw:
                continue
            display = format_chip_line(it)
            specs.append((display, C_SS_FG, kw))
        self._tier_chips["ss"] = specs
        self._all_keywords_ss = [kw for _, _, kw in specs]
        # 复用四档的两遍法流式换行渲染
        try:
            self.root.after_idle(self._reflow_all)
            self.root.after(80, self._reflow_all)
        except Exception:
            self._reflow_tier("ss")

    def _clear_ss_alert(self):
        """登录成功后隐藏顶部告警条。"""
        lbl = getattr(self, "_ss_alert_lbl", None)
        if lbl is not None:
            try:
                lbl.configure(text="")
                lbl.pack_forget()
            except Exception:
                pass

    def _on_ss_auth_failed(self):
        """卖家精灵登录失效：顶部常驻醒目告警，点它重新登录。

        v2.12.23：删除「有账号就自动登录一次」的触发——自动登录在主线程跑
        WKWebView runloop 泵，用户下线时必然失败走满超时，界面冻结（死机）。
        改为纯手动：只显示告警条，用户点一下才登录（告警条已绑定 _open_ss_login）。
        """
        lbl = getattr(self, "_ss_alert_lbl", None)
        if lbl is not None:
            try:
                lbl.configure(text="⚠ 卖家精灵登录已失效 —— 点这里重新登录")
                lbl.pack(side="right", padx=(0, 12))
            except Exception:
                pass
        # 不再自动登录：登录完全由用户点击告警条触发，避免后台偷偷跑内核卡死界面

    def _open_ss_login(self):
        """登录卖家精灵：有保存账号则自动填表提交；否则弹可见窗口让用户手输。
        成功（URL 离开登录页）后自动清告警并重查数据词/毛利率。"""
        from .webview_fetcher import open_login_window
        cred = app_config.get_ss_credentials()
        auto = bool(cred.get("email") and cred.get("password"))
        try:
            self._flash_status(
                "正在用已存账号自动登录卖家精灵…" if auto else "已打开登录窗口，登录成功后会自动查询",
                color=C_BRAND_PR)
        except Exception:
            pass

        on_success = self._on_ss_login_success

        # v2.12.16：新登录实现返回 True=内置内核已自动提交；False=已开系统浏览器，
        # 需要弹确认框让用户登录完点"我已登录"。不再创建原生 NSWindow（崩溃根因）。
        try:
            # v2.12.22：登录内核在主线程跑 runloop 泵时驱动 Tk 刷新，
            # 否则 Cocoa 泵独占主线程 → 界面冻结（"下线就死机"）。
            def _ui_pump():
                try:
                    self.root.update_idletasks()
                except Exception:
                    pass

            submitted = open_login_window(
                LOGIN_URL, "登录卖家精灵",
                login_url_marker=LOGIN_URL_MARKER,
                on_success=on_success,
                credentials=cred if auto else None,
                ui_pump=_ui_pump)
        except Exception:
            submitted = False
        if not submitted:
            self.root.after(150, self._show_manual_login_dialog)

    def _on_ss_login_success(self):
        """登录成功回调（可能在 worker 线程）：回 Tk 主循环清告警并重查。"""
        try:
            self.root.after(100, self._clear_ss_alert)
            self.root.after(200, self._requery_ss)
            self.root.after(200, lambda: self._flash_status(
                "卖家精灵已登录，数据已刷新", color=C_SUCCESS))
        except Exception:
            pass

    def _show_manual_login_dialog(self):
        """无保存账号：纯 Tk 输入账号密码，交给内置隐藏内核登录（无原生窗、无崩溃）。"""
        if getattr(self, "_ss_login_dlg", None) is not None:
            try:
                if self._ss_login_dlg.winfo_exists():
                    self._ss_login_dlg.lift()
                    return
            except Exception:
                pass
        dlg = tk.Toplevel(self.root)
        dlg.title("登录卖家精灵")
        dlg.configure(bg=C_PAGE)
        dlg.geometry("520x280")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        self._ss_login_dlg = dlg
        card = _card(dlg, bd=1, padx=18, pady=16)
        card.pack(fill="both", expand=True, padx=14, pady=14)
        tk.Label(card, text="登录卖家精灵（账号密码只用于本机内置浏览器登录）",
                 bg=C_CARD, fg=C_TEXT, font=_FONTS.f["head"]).pack(anchor="w")
        tk.Label(card, text="登录在软件的隐藏内核里完成，登录后数据词/毛利率即可自动读取。",
                 bg=C_CARD, fg=C_SUB, font=_FONTS.f["sub"],
                 wraplength=460, justify="left").pack(anchor="w", pady=(4, 10))

        row1 = tk.Frame(card, bg=C_CARD)
        row1.pack(fill="x")
        tk.Label(row1, text="账号", bg=C_CARD, fg=C_SUB,
                 font=_FONTS.f["sub"]).pack(side="left")
        email_var = tk.StringVar()
        tk.Entry(row1, textvariable=email_var, width=30, font=_FONTS.f["sub"],
                 bg="#ffffff", fg=C_TEXT, relief="solid", bd=1,
                 highlightthickness=1, highlightcolor=C_BRAND,
                 highlightbackground=C_BORDER).pack(side="left", padx=(8, 0), ipady=3)

        row2 = tk.Frame(card, bg=C_CARD)
        row2.pack(fill="x", pady=(10, 0))
        tk.Label(row2, text="密码", bg=C_CARD, fg=C_SUB,
                 font=_FONTS.f["sub"]).pack(side="left")
        pwd_var = tk.StringVar()
        tk.Entry(row2, textvariable=pwd_var, width=30, show="•",
                 font=_FONTS.f["sub"], bg="#ffffff", fg=C_TEXT,
                 relief="solid", bd=1, highlightthickness=1,
                 highlightcolor=C_BRAND, highlightbackground=C_BORDER
                 ).pack(side="left", padx=(8, 0), ipady=3)

        remember = tk.BooleanVar(value=True)
        tk.Checkbutton(card, text="记住账号密码（下次自动登录）", variable=remember,
                       bg=C_CARD, fg=C_SUB, activebackground=C_CARD,
                       selectcolor=C_CARD, font=_FONTS.f["sub"],
                       relief="flat", bd=0, highlightthickness=0).pack(anchor="w", pady=(10, 0))

        def do_login():
            email = (email_var.get() or "").strip()
            pwd = pwd_var.get() or ""
            if not email or not pwd:
                self._flash_status("账号和密码都要填", color="#c0392b")
                return
            if remember.get():
                try:
                    app_config.set_ss_credentials(email, pwd)
                except Exception:
                    pass
            try:
                self._ss_login_dlg = None
                dlg.destroy()
            except Exception:
                pass
            submitted = open_login_window(
                LOGIN_URL, "登录卖家精灵",
                login_url_marker=LOGIN_URL_MARKER,
                on_success=self._on_ss_login_success,
                credentials={"email": email, "password": pwd})
            if submitted:
                self._flash_status("正在用内置浏览器登录卖家精灵…", color=C_BRAND_PR)
            else:
                self._flash_status("登录失败，请在设置里检查账号", color="#c0392b")

        row3 = tk.Frame(card, bg=C_CARD)
        row3.pack(fill="x", pady=(14, 0))
        Pill(row3, "登录", C_BRAND, "#ffffff", _FONTS.f["ui"],
             on_click=do_login, padx=18, pady=6).widget.pack(side="left")

    def _requery_ss(self):
        """登录成功后单独重查数据词 + 毛利率（不重跑翻译）。"""
        seed = getattr(self, "_ss_last_seed", "") or ""
        asin = getattr(self, "_ss_last_asin", "") or ""
        if not seed and not asin:
            return
        box = self.kw_chips.get("ss")
        if box is None:
            return
        note_lbl = getattr(self, "_ss_note_lbl", None)
        if seed and note_lbl is not None and note_lbl.winfo_exists():
            note_lbl.configure(text="正在查询数据词…", fg=C_SUB)

        def worker():
            if seed:
                data = None
                try:
                    data = fetch_keyword_data(seed)
                except SellerspriteError as e:
                    data = {"error": str(e), "auth": "登录" in str(e) or "登陆" in str(e)}
                except Exception as e:
                    data = {"error": f"{type(e).__name__}"}
                self._job_q.put(("done_ss", data))
            if asin or getattr(self, "_ss_margin_seed", ""):
                margin = None
                try:
                    if asin:
                        margin = fetch_product_margin(asin)
                    else:
                        margin = fetch_product_margin_by_title(self._ss_margin_seed)
                except SellerspriteError as e:
                    margin = {"error": str(e), "auth": "登录" in str(e) or "登陆" in str(e)}
                except Exception as e:
                    margin = {"error": f"{type(e).__name__}"}
                self._job_q.put(("done_ss_margin", margin))

        threading.Thread(target=worker, daemon=True).start()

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
                card.grid(row=self._tier_rows.get(tier, 0), column=0,
                          sticky="ew", pady=(0, 10))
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
                    # payload 兼容：纯标题字符串 / (标题, 产品介绍, 首图URL, 尺寸, 标价[, ASIN])
                    if isinstance(payload, tuple):
                        title, pinfo, img_url, dims, price = (tuple(payload) + ("", "", "", "", ""))[:5]
                        asin = str(payload[5]) if len(payload) > 5 else ""
                        extras = payload[6] if len(payload) > 6 and isinstance(payload[6], dict) else {}
                    else:
                        title, pinfo, img_url, dims, price = payload, "", "", "", ""
                        asin, extras = "", {}
                    # 纯标题没有首图：按标题搜一次 Amazon 取主图（铁律：单请求，被拦即放弃）
                    if not img_url and title:
                        try:
                            img_url = fetch_image_by_title(title)
                        except Exception:
                            img_url = ""
                    result, kws, kw_zh, und, engine = self._do_translate(title, pinfo)
                    # 大模型偶尔漏掉整档（如主宽词为空）：用离线同档词回填，避免空卡
                    try:
                        if isinstance(kws, dict):
                            offline = extract_keywords_tiered(title)
                            for tier in ("precise", "main", "related", "similar"):
                                if not kws.get(tier):
                                    kws[tier] = offline.get(tier, [])[:4]
                    except Exception:
                        pass
                    # 卖家精灵数据词（v2.12.12）：标题种子词 → 关键词挖掘接口。
                    # 失败一律静默降级（卡片显示原因），绝不拖垮翻译主流程。
                    ss_data = None
                    ss_seed = derive_seed(title)
                    self._ss_last_seed = ss_seed
                    if app_config.get_sellersprite_enabled() and ss_seed:
                        try:
                            ss_data = fetch_keyword_data(ss_seed)
                        except SellerspriteError as e:
                            ss_data = {"error": str(e),
                                       "auth": "登录" in str(e) or "登陆" in str(e)}
                        except Exception as e:
                            self.log.warning("卖家精灵查询失败: %s: %s",
                                             type(e).__name__, e)
                            ss_data = {"error": f"{type(e).__name__}"}
                    # 卖家精灵毛利率（v2.12.13）：链接→按 ASIN 精确读；纯标题→按标题关键词
                    # 搜最匹配商品（estimated=True）。都不需要用户填任何成本。
                    ss_margin = None
                    self._ss_last_asin = asin
                    self._ss_margin_seed = title
                    if app_config.get_sellersprite_enabled():
                        try:
                            if asin:
                                ss_margin = fetch_product_margin(asin)
                            elif title:
                                ss_margin = fetch_product_margin_by_title(title)
                        except SellerspriteError as e:
                            ss_margin = {"error": str(e),
                                         "auth": "登录" in str(e) or "登陆" in str(e)}
                        except Exception as e:
                            ss_margin = {"error": f"{type(e).__name__}"}
                    self._job_q.put(("done_translate", (
                        seq, result, kws, kw_zh, und,
                        (title, pinfo, img_url, dims, price), engine, ss_data, ss_margin,
                        extras)))
                    self._job_q.put(("idle", (seq,)))
                elif kind == "fetch":
                    # 链接 → 抓标题 + 产品介绍 + 首图 URL + 尺寸 + 标价
                    # v2.12.22：额外抓 ASIN/重量/组件/变体/评分/评论差评（extras_out）
                    asin = extract_asin(str(payload or "")) or ""
                    extras: dict = {}
                    try:
                        title, pinfo, img_url, dims, price = fetch_product(
                            payload, extras_out=extras, with_reviews=True)
                    except TypeError:
                        # 兼容旧签名（防御性）：无 extras 参数时退回 5 元组
                        title, pinfo, img_url, dims, price = fetch_product(payload)
                    extras.setdefault("asin", asin)
                    self._job_q.put(("done_fetch", (seq, title, pinfo, img_url,
                                                    dims, price, asin, extras)))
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
            result, kws, kw_zh, und, src_payload, engine = data[:6]
            ss_data = data[6] if len(data) > 6 else None
            ss_margin = data[7] if len(data) > 7 else None
            extras = data[8] if len(data) > 8 and isinstance(data[8], dict) else {}
            self._set_output(result)
            # 顺序重要：_render_keywords 内部会 _clear_keywords（隐藏旧理解卡），
            # 所以必须先渲染关键词，最后再显示本次的理解卡，否则刚显示就被清掉。
            self._render_keywords(kws, engine, kw_zh)
            self._render_ss_data(ss_data)
            payload = src_payload if isinstance(src_payload, tuple) else (str(src_payload), "", "")
            title, pinfo, img_url, dims, price = (tuple(payload) + ("", "", "", "", ""))[:5]
            # 页面标价 → 毛利率试算卡自动带入（用户手改过就不覆盖）
            try:
                self._auto_fill_margin_price(str(price or ""))
            except Exception:
                pass
            # 卖家精灵毛利率自动拉取结果（覆盖试算卡顶行的自动数据区）
            self._render_ss_margin(ss_margin)
            self._render_understanding(und, product_info=pinfo,
                                       image_url=str(img_url or ""),
                                       dimensions=str(dims or ""), price=str(price or ""),
                                       extras=extras)
            self._flash_status(f"完成 · {engine}")
        elif kind == "done_ss":
            # 登录成功后的数据词重查结果（无 seq：不参与任务陈旧竞争）
            self._render_ss_data(data)
        elif kind == "done_ss_margin":
            self._render_ss_margin(data)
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
