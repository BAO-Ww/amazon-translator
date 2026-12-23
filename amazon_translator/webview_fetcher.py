"""
真实浏览器内核抓取引擎（v2.12.10）。

背景：requests/curl_cffi 等请求库无论怎么伪装 UA/TLS 指纹，都会被 Amazon
识别并拦截（反爬页 / Continue shopping / 404 狗页）。唯一稳定的方案是
"像正常人一样浏览"——用系统真实浏览器内核加载页面：

- macOS：WKWebView（Safari 内核，系统自带，经 PyObjC 调用）——实测稳定拿到
  800KB+ 完整页面，反爬完全无感。
- Windows：pywebview（Edge WebView2 内核，Win10/11 自带运行时）。
- 都不可用时：调用方回退到旧的 requests 伪装路径。

设计约束（铁律）：
- 不硬刚：一次抓取最多 1 个页面请求（自愈时 +1 次搜索 +1 次 dp），
  由 Amazon 官方页面自然加载，不做任何循环重试。
- macOS 上 WebKit API 必须在主线程调用：
  * CLI/主线程场景 → 本线程内直接泵 NSRunLoop；
  * Tk 应用后台线程场景 → 经 AppHelper.callAfter 派发到主线程，
    工作线程用 Event 等结果，不阻塞 UI。
"""
from __future__ import annotations
import json
import re
import sys
import time
import threading


def webview_available() -> bool:
    """当前平台是否有真实浏览器内核可用。"""
    if sys.platform == "darwin":
        try:
            import WebKit  # noqa: F401
            return True
        except Exception:
            return False
    if sys.platform == "win32":
        try:
            import webview  # noqa: F401
            return True
        except Exception:
            return False
    return False


def is_bot_or_invalid(html: str) -> bool:
    """判定 webview 拿到的页面是否为 无效页(404狗页)/拦截页/空壳。

    真实商品页/搜索页都在几十 KB 以上。
    """
    if not html or len(html) < 20000:
        return True
    low = html.lower()
    for marker in (
        "api-services-support",          # 反爬注释
        "page not found",
        "找不到页面",                     # 中文 404
        "在寻找某商品",                   # 中文 404 正文
        "meet the dogs",                 # 狗页彩蛋
        "continue shopping</button>",    # JS 拦截页
        "captcha",
    ):
        if marker in low:
            return True
    return False


def is_transient_load_error(html: str) -> bool:
    """空壳（<1KB 空文档）= 网络瞬断/加载失败，不是 Amazon 拦截——
    像人一样刷新一次即可恢复。404 狗页（约 2KB 有完整结构）不算。"""
    return bool(html) and len(html) < 1000


# ---------------------------------------------------------------- macOS ----

_WK = {"wv": None}          # 进程级单例 WKWebView（cookie 跨请求复用，像真人续浏览）
_PROXY = {"url": ""}        # Amazon 抓取代理（用户本机 FlClash/Clash 混合端口等）
_WK_LOCK = threading.RLock()  # v2.12.16：串行化内核操作（登录 + 抓取并发会污染单例）

# v2.12.31：Tk 主循环注册 + 抓取消令牌。
# 冻结根因：WKWebView 回调依赖 Cocoa runloop（NSDefaultRunLoopMode），而
# Tk mainloop 不泵它；_mac_prepare 里同步 pump 又反过来堵住 Tk —— 两边互相等。
# 解决：所有主线程等待都走 _pump_events()，交替泵 Cocoa + Tk，UI 始终可点。
_UI = {"root": None, "pumping": False}
_TOKEN_LOCK = threading.Lock()
_CURRENT_TOKEN = {"token": None}
# v2.12.36：全局取消标志。cancel 一次 = 整条抓取链（dp→预热→重试→搜索→卡片）
# 全部立刻停，不再被"下一页新 token"吞掉取消效果。
_CANCEL_FLAG = {"flag": False}


def fetch_cancelled() -> bool:
    """查询用户是否刚按过「取消」（跨多个 webview_fetch 调用持续有效）。"""
    return _CANCEL_FLAG["flag"]


def reset_cancel_flag():
    """新任务开始时清取消标志（每个 fetch_product = 一个新任务）。"""
    _CANCEL_FLAG["flag"] = False

# v2.12.33：单页加载上限。正常 Amazon 页面 3~8 秒加载完；超过 15 秒还没完
# 多半是代理断流/网络挂起，继续等只会把一次查询拖到几分钟（用户实测）。
_PAGE_LOAD_CAP = 15.0


class FetchToken:
    """一次（可能含多次自愈请求的）抓取的取消令牌。"""
    def __init__(self):
        self.cancelled = threading.Event()

    def cancel(self):
        self.cancelled.set()

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled.is_set()


def register_tk_root(root):
    """Tk 应用启动时注册根窗口；抓取期间用它交替泵事件，保证界面不冻结。"""
    _UI["root"] = root


def cancel_pending():
    """真取消：中断当前进行中的 webview 抓取（WKWebView stopLoading + 提前返回）。

    与 UI 层 _job_seq 的"丢弃旧结果"配合：这里负责让底层请求真的停下来。
    """
    with _TOKEN_LOCK:
        tok = _CURRENT_TOKEN["token"]
    if tok is not None:
        tok.cancel()
        _CANCEL_FLAG["flag"] = True   # v2.12.36：整条抓取链都停


def _pump_events(sec: float, token=None) -> bool:
    """主线程：交替泵 Cocoa runloop 与 Tk 事件，返回 False 表示已取消。

    - Cocoa 片：让 WKWebView 导航/JS completion handler 有机会执行；
    - Tk 片：让按钮点击、进度条、心跳照常响应（修复"抓取时点不动"）；
    - pumping 守卫：防止 root.update() 重入造成递归布局。
    """
    from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop
    end = time.monotonic() + max(0.0, sec)
    while True:
        if token is not None and token.is_cancelled:
            return False
        remain = end - time.monotonic()
        if remain <= 0:
            return True
        NSRunLoop.currentRunLoop().runMode_beforeDate_(
            NSDefaultRunLoopMode,
            NSDate.dateWithTimeIntervalSinceNow_(min(0.02, remain)))
        root = _UI.get("root")
        if root is not None and not _UI["pumping"]:
            _UI["pumping"] = True
            try:
                root.update_idletasks()
                root.update()
            except Exception:
                pass
            finally:
                _UI["pumping"] = False


def configure_proxy(proxy_url: str):
    """设置抓取代理（必须在首次 webview_fetch 之前调用生效最稳）。

    Amazon 按 IP 地域强制本地化：中国出口拿到中文页，代理（外国节点出口）
    才能拿英文原文页。传空串 = 直连。
    """
    _PROXY["url"] = (proxy_url or "").strip()


def _mac_apply_proxy(store):
    """把代理配置应用到 WKWebsiteDataStore（私有 API，自发布 app 可用）。

    代理格式 http://127.0.0.1:7890 → CFNetwork 系统代理字典。
    失败静默（最坏情况直连，页面可能为中文，功能仍可用）。
    """
    url = (_PROXY["url"] or "").strip()
    if not url:
        return
    try:
        m = re.match(r"https?://([^/:]+)(?::(\d+))?", url, re.I)
        if not m:
            return
        host = m.group(1)
        port = int(m.group(2) or 80)
        from Foundation import NSMutableDictionary, NSNumber
        pcfg = NSMutableDictionary.dictionary()
        pcfg["HTTPEnable"] = NSNumber.numberWithInt_(1)
        pcfg["HTTPProxy"] = host
        pcfg["HTTPPort"] = NSNumber.numberWithInt_(port)
        pcfg["HTTPSEnable"] = NSNumber.numberWithInt_(1)
        pcfg["HTTPSProxy"] = host
        pcfg["HTTPSPort"] = NSNumber.numberWithInt_(port)
        store._setProxyConfiguration_(pcfg)
    except Exception:
        pass


def _mac_prepare():
    """主线程：NSApplication 上下文 + 英文语言偏好 + 单例 webview。

    Amazon 会按中国 IP 强制下发中文页（/-/en/ 路径、Accept-Language 头都
    压不住），而 WKWebView 的 Accept-Language 取自进程 AppleLanguages 偏好
    ——所以在这里把本 app 的语言偏好设为 en-US（只写本 app 自己的偏好域，
    不动系统全局设置），并 synchronize 立即生效。必须在创建 webview 之前做。
    """
    from Foundation import NSUserDefaults, NSMakeRect
    from WebKit import WKWebView

    # v2.12.16：删掉 setActivationPolicy_(Accessory)。
    # 根因：粘贴链接 → 后台抓取调 _mac_prepare → 把进程切到 Accessory，
    # macOS 随即隐藏 app 所有窗口 = 用户看到的"窗口消失"。
    # 登录窗口又切回 Regular，两种策略来回翻转还引发 NSTimer 回调里
    # 释放悬空 ObjC 对象 → SIGSEGV（3 份崩溃日志栈顶一致）。
    try:
        ud = NSUserDefaults.standardUserDefaults()
        cur = ud.arrayForKey_("AppleLanguages")
        if not cur or str(cur[0]).lower().startswith("zh"):
            ud.setObject_forKey_(["en-US"], "AppleLanguages")
            ud.synchronize()
    except Exception:
        pass  # 语言偏好设置失败不阻塞主流程（最坏情况拿到中文页，功能仍可用）

    if _WK["wv"] is None:
        _WK["wv"] = WKWebView.alloc().initWithFrame_(NSMakeRect(0, 0, 1400, 1000))
        try:
            from WebKit import WKWebsiteDataStore
            store = WKWebsiteDataStore.defaultDataStore()
            _mac_apply_proxy(store)
            # v2.12.18：必须写 WKWebView **自己的** httpCookieStore（写
            # NSHTTPCookieStorage.shared 无效，实测页面仍返回 CNY/中文）。
            # i18n-prefs=USD 让 Amazon 按美元标价，lc-main=en_US 拿英文原文页。
            from Foundation import NSHTTPCookie, NSDate, NSDefaultRunLoopMode, NSRunLoop
            for name, value in (("i18n-prefs", "USD"), ("lc-main", "en_US")):
                try:
                    cookie = NSHTTPCookie.cookieWithProperties_({
                        "Name": name, "Value": value,
                        "Domain": ".amazon.com", "Path": "/"})
                    done = {"ok": False}

                    def _cb(_unused=None, d=done):
                        d["ok"] = True

                    store.httpCookieStore().setCookie_completionHandler_(cookie, _cb)
                    t0 = time.time()
                    # v2.12.31：同步等 cookie 时也要泵 Tk，否则这 3 秒界面点不动
                    while not done["ok"] and time.time() - t0 < 3:
                        _pump_events(0.05)
                except Exception:
                    pass
            _inject_saved_login_cookies(store)
        except Exception:
            pass
    return _WK["wv"]


_LOGIN_COOKIE_MTIME = {"v": 0.0}


def _inject_saved_login_cookies(store) -> None:
    """v2.12.40：把 login_helper 导出的亚马逊登录 Cookie 注入抓取内核。

    用户在独立登录进程（login_helper.py，pywebview，与 Tk 隔离）里登录
    一次亚马逊，登录态 Cookie 导出到 config 目录 amazon_cookies.json；
    这里在内核初始化时按文件 mtime 增量注入（文件没变不重复注入）。
    登录态（at-main/x-main/session-id）= 亚马逊眼里的"老熟人"身份，
    直连抓取基本不再被拦。
    """
    try:
        import pathlib as _p
        cfg = _p.Path(_config_path())
        f = cfg / "amazon_cookies.json"
        if not f.exists():
            return
        mtime = f.stat().st_mtime
        if mtime <= _LOGIN_COOKIE_MTIME["v"]:
            return  # 没更新过，不重复注入
        cookies = json.loads(f.read_text(encoding="utf-8"))
        if not isinstance(cookies, list):
            return
        from Foundation import NSHTTPCookie
        n = 0
        for props in cookies:
            try:
                cookie = NSHTTPCookie.cookieWithProperties_(props)
                if cookie is None:
                    continue
                store.httpCookieStore().setCookie_completionHandler_(
                    cookie, lambda _u=None: None)   # 异步批量注入，不逐个等待
                n += 1
            except Exception:
                continue
        _LOGIN_COOKIE_MTIME["v"] = mtime
        from .applog import setup_logger
        setup_logger().info("已注入 %d 条亚马逊登录 Cookie（抓取带登录态）", n)
    except Exception:
        pass


def _config_path() -> str:
    try:
        from .config import config_dir
        return str(config_dir())
    except Exception:
        import os
        return os.path.expanduser("~/Library/Application Support/AmazonTranslator")


def _mac_load_and_get(wv, url: str, timeout: float, box: dict,
                      done: threading.Event, on_main: bool, token=None):
    """主线程：加载 url → 等待完成+沉降 → evaluateJavaScript 取 HTML。

    v2.12.31：主线程分支改为 _pump_events() 交替泵 Cocoa + Tk。
    旧实现只泵 Cocoa runloop，Tk mainloop 完全停摆 → 抓取期间按钮点不动、
    app.log 出现"心跳停滞 >8s"。现在等待期间用户仍可点击「取消」。
    """
    from Foundation import NSURL, NSURLRequest

    if on_main:
        try:
            from PyObjCTools import AppHelper  # noqa: F401
            wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
        except Exception as e:
            box["html"] = ""
            box["err"] = e
            done.set()
            return

        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout and wv.isLoading():
            if not _pump_events(0.15, token):
                try:
                    wv.stopLoading()
                except Exception:
                    pass
                box["html"] = ""
                done.set()
                return
            # 单页加载上限：超时未完成 → 主动放弃本页（返回空串走重试/自愈）
            if time.monotonic() - t0 > _PAGE_LOAD_CAP:
                try:
                    wv.stopLoading()
                except Exception:
                    pass
                box["html"] = ""
                done.set()
                return
        # 沉降：等 Amazon 自身 JS 渲染完（v2.12.32：2.0s → 1.2s，实测 1.2s 足够）
        if not _pump_events(1.2, token):
            box["html"] = ""
            done.set()
            return
        # v2.12.44：详情页再等买盒/价格/库存节点出现，避免截到半成品页
        if _is_product_url(url):
            _mac_wait_detail_ready(
                wv, token, max_wait=min(4.0, max(0.0, timeout - (time.monotonic() - t0))))
        _mac_eval(wv, box, done)
        # completion handler 回来前继续交替泵事件，不能"泵固定 3 秒就不管"
        t1 = time.monotonic()
        while not done.is_set() and time.monotonic() - t1 < 6.0:
            if not _pump_events(0.1, token):
                box["html"] = ""
                done.set()
                return
        if not done.is_set():
            box["html"] = ""
        done.set()
        return

    # 兼容旧调用：无 Tk root 时的异步 NSTimer 链（CLI/无注册场景）
    wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
    state = {"t0": time.time(), "settled": False}

    def poll():
        now = time.time()
        if token is not None and token.is_cancelled:
            box["html"] = ""
            done.set()
            return
        if now - state["t0"] > min(timeout, _PAGE_LOAD_CAP):
            box["html"] = ""
            done.set()
            return
        if wv.isLoading():
            _mac_call_later(poll, 0.25)
            return
        if not state["settled"]:
            state["settled"] = True
            state["ready_t0"] = time.time()
            _mac_call_later(poll, 2.0)
            return
        # v2.12.44：详情页等买盒节点就绪（与主线程分支同策略）
        if _is_product_url(url) and not state.get("ready", False):
            b: dict = {}
            d = threading.Event()
            _mac_eval_js_once(wv, _DETAIL_READY_JS, b, d)

            def _check_ready(b=b):
                if b.get("out") or time.time() - state["ready_t0"] >= 4.0:
                    state["ready"] = True
                    _mac_call_later(poll, 0.1)
                else:
                    _mac_call_later(poll, 0.3)
            _mac_call_later(_check_ready, 0.15)
            return
        _mac_eval(wv, box, done)

    _mac_call_later(poll, 0.3)


def _mac_eval(wv, box: dict, done: threading.Event):
    def handler(html, err):
        box["html"] = html if isinstance(html, str) else (html or "")
        done.set()
    try:
        wv.evaluateJavaScript_completionHandler_(
            "document.documentElement.outerHTML", handler)
    except Exception as e:
        box["html"] = ""
        box["err"] = e
        done.set()


def _mac_eval_js_once(wv, js: str, box: dict, done: threading.Event):
    """执行任意 JS，返回字符串结果（None → 空串）。"""
    def handler(out, err):
        box["out"] = out if isinstance(out, str) else ("" if out is None else str(out))
        done.set()
    try:
        wv.evaluateJavaScript_completionHandler_(js, handler)
    except Exception as e:
        box["out"] = ""
        box["err"] = e
        done.set()


def _poll_handler(box: dict, done: threading.Event):
    def handler(out, err):
        if isinstance(out, str) and out:
            box["out"] = out
            done.set()
    return handler


# v2.12.44：详情页关键节点探针。
# 标题/首图是服务端渲染、最先到达；价格/买盒/库存常由异步 XHR 注入。
# 旧版固定 1.2s 沉降就取 outerHTML，容易截到「标题有、详情空」的半成品页。
_DETAIL_READY_JS = (
    "(function(){"
    "var s=['#corePrice_feature_div','#corePriceDisplay_desktop_feature_div',"
    "'#apex_desktop .a-price','#availability',"
    "'#availabilityInsideBuyBox_feature_div','#buybox','#newBuyBoxPrice',"
    "'#detailBullets_feature_div','#productDetails_detailBullets_sections1'];"
    "for(var i=0;i<s.length;i++){"
    "if(document.querySelector(s[i]))return s[i];}"
    "return '';})()"
)


def _is_product_url(url: str) -> bool:
    """是否 Amazon 商品详情页（只有详情页才需要等买盒节点）。"""
    return bool(re.search(r"/(?:dp|gp/product|product)/[A-Z0-9]{10}",
                          str(url or ""), re.I))


def _mac_wait_detail_ready(wv, token, max_wait: float = 4.0) -> bool:
    """主线程：等详情页买盒/价格/库存节点渲染出来（最多 max_wait 秒）。

    每轮用 _mac_eval_js_once + _pump_events 交替泵 Cocoa 与 Tk，
    UI 保持可点、取消随时生效。返回 True=就绪，False=超时/取消。
    """
    t0 = time.monotonic()
    while time.monotonic() - t0 < max_wait:
        box: dict = {}
        done = threading.Event()
        _mac_eval_js_once(wv, _DETAIL_READY_JS, box, done)
        tw = time.monotonic()
        while not done.is_set() and time.monotonic() - tw < 0.5:
            if not _pump_events(0.08, token):
                return False
        if box.get("out"):
            return True
        if not _pump_events(0.3, token):
            return False
    return False


def _mac_eval_on_page(wv, url: str, js: str, timeout: float, settle: float,
                      box: dict, done: threading.Event, on_main: bool, token=None):
    """加载 url（复用单例 cookie 会话）→ 沉降 → 执行 js → 轮询 window.__ss_result。

    v2.12.31：等待同样走 _pump_events()，避免登录/卖家精灵查询期间 Tk 冻结。
    """
    from Foundation import NSURL, NSURLRequest

    if on_main:
        wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout and wv.isLoading():
            if not _pump_events(0.2, token):
                try:
                    wv.stopLoading()
                except Exception:
                    pass
                box["out"] = ""
                done.set()
                return
        if not _pump_events(max(0.5, settle), token):
            box["out"] = ""
            done.set()
            return
        wv.evaluateJavaScript_completionHandler_(js, lambda *_: None)
        t1 = time.monotonic()
        while time.monotonic() - t1 < timeout:
            if not _pump_events(0.3, token):
                box["out"] = ""
                done.set()
                return
            wv.evaluateJavaScript_completionHandler_(
                "window.__ss_result || ''", _poll_handler(box, done))
            if done.is_set():
                break
        done.set()
        return

    # Tk 应用后台线程：主线程异步链
    wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
    state = {"t0": time.time(), "settled": False, "fired": False}

    def poll():
        if token is not None and token.is_cancelled:
            box["out"] = ""
            done.set()
            return
        now = time.time()
        if now - state["t0"] > timeout + 10:
            box["out"] = ""
            done.set()
            return
        if wv.isLoading():
            _mac_call_later(poll, 0.25)
            return
        if not state["settled"]:
            state["settled"] = True
            _mac_call_later(poll, max(0.5, settle))
            return
        if not state["fired"]:
            state["fired"] = True
            wv.evaluateJavaScript_completionHandler_(js, lambda *_: None)
            _mac_call_later(poll, 0.5)
            return
        wv.evaluateJavaScript_completionHandler_(
            "window.__ss_result || ''", _poll_handler(box, done))
        if not done.is_set():
            _mac_call_later(poll, 0.4)

    _mac_call_later(poll, 0.3)


def _mac_call_later(fn, delay: float):
    from PyObjCTools import AppHelper
    AppHelper.callLater(delay, fn)


def _mac_fetch(url: str, timeout: float = 45.0, token=None) -> str:
    """macOS：主线程直取；工作线程派发主线程后等待。失败返回空串。"""
    with _WK_LOCK:
        return _mac_fetch_locked(url, timeout, token)


def _dispatch_to_main(fn):
    """把 fn 派发到主线程。

    优先 root.after(0, ...)：Tk mainloop 一定会执行，不依赖 Cocoa runloop 当前模式；
    没注册 root（CLI）时才用 AppHelper.callAfter。
    """
    root = _UI.get("root")
    if root is not None:
        try:
            root.after(0, fn)
            return
        except Exception:
            pass
    from PyObjCTools import AppHelper
    AppHelper.callAfter(fn)


def _mac_fetch_locked(url: str, timeout: float = 45.0, token=None) -> str:
    # v2.12.41 修复闪退：此处原先在后台线程直接调用
    # WKWebsiteDataStore.defaultDataStore() —— WebKit 初始化只能在主线程，
    # 后台线程首次触发会 EXC_BREAKPOINT(SIGKILL) 崩溃（try/except 拦不住）。
    # 登录 Cookie 注入已由主线程的 _mac_prepare()（第 254 行）负责，
    # 且 _inject_saved_login_cookies 内部按 mtime 增量判断，重复调用无害。
    if threading.current_thread() is threading.main_thread():
        box: dict = {}
        done = threading.Event()
        try:
            wv = _mac_prepare()
            _mac_load_and_get(wv, url, timeout, box, done, on_main=True, token=token)
            return box.get("html", "")
        except Exception:
            return ""
    # Tk 应用后台线程 → 主线程同步跑完整抓取（内部交替泵 Tk，UI 不冻结）
    box: dict = {}
    done = threading.Event()

    def start():
        try:
            wv = _mac_prepare()
            _mac_load_and_get(wv, url, timeout, box, done, on_main=True, token=token)
        except Exception as e:
            box["html"] = ""
            box["err"] = e
            done.set()

    _dispatch_to_main(start)
    deadline = time.monotonic() + timeout + 15
    while not done.is_set():
        if time.monotonic() > deadline:
            return ""
        if token is not None and token.is_cancelled:
            return ""
        done.wait(0.2)  # 分片等待：取消能立刻生效
    return box.get("html", "") if isinstance(box.get("html"), str) else ""


# -------------------------------------------------------------- Windows ----

def _win_fetch(url: str, timeout: float = 45.0, token=None) -> str:
    """Windows：pywebview + Edge WebView2 隐藏窗口加载。失败返回空串。"""
    try:
        import webview
    except Exception:
        return ""
    box: dict = {}

    def runner():
        try:
            w = webview.create_window(
                "AmazonTranslator", url, hidden=True,
                width=1280, height=1000)

            def grab():
                try:
                    time.sleep(1.2)  # 沉降（v2.12.32：2.0 → 1.2s）
                    if token is not None and token.is_cancelled:
                        return
                    box["html"] = w.evaluate_js(
                        "document.documentElement.outerHTML") or ""
                finally:
                    try:
                        w.destroy()
                    except Exception:
                        pass

            w.events.loaded += lambda: threading.Thread(
                target=grab, daemon=True).start()
        except Exception as e:
            box["err"] = e

    try:
        webview.start(runner, private_mode=False)
    except Exception:
        pass
    return box.get("html", "") if isinstance(box.get("html"), str) else ""


# ---------------------------------------------------------------- 对外 ----

def webview_fetch(url: str, timeout: float = 45.0) -> str:
    """用真实浏览器内核加载页面，返回最终 HTML；失败返回空串（调用方自行回退）。

    空壳加载失败（网络瞬断）时像人一样刷新一次，仅此一次，不做循环。
    v2.12.31：注册本次抓取 token，UI 的 cancel_pending() 可真中断底层请求。
    """
    tok = FetchToken()
    with _TOKEN_LOCK:
        _CURRENT_TOKEN["token"] = tok
    try:
        html = _do_fetch(url, timeout, tok)
        if is_transient_load_error(html) and not tok.is_cancelled:
            time.sleep(1.5)
            html = _do_fetch(url, timeout, tok)
        return html
    finally:
        with _TOKEN_LOCK:
            if _CURRENT_TOKEN["token"] is tok:
                _CURRENT_TOKEN["token"] = None


def webview_eval_on(url: str, js: str, timeout: float = 30.0,
                    settle: float = 2.0) -> str:
    """在真实内核加载 url（带 cookie 会话）后执行 js，返回其写入的
    window.__ss_result 字符串；失败返回空串。

    用途：卖家精灵等"登录态才给数据"的接口 —— 页面上下文里的
    fetch(..., credentials:'include') 自动带 cookie，等价于真人在网页上点查询。
    """
    tok = FetchToken()
    with _TOKEN_LOCK:
        _CURRENT_TOKEN["token"] = tok
    try:
        if sys.platform == "darwin":
            with _WK_LOCK:
                return _mac_eval_on_locked(url, js, timeout, settle, tok)
        if sys.platform == "win32":
            return _win_eval_on(url, js, timeout, settle, tok)
        return ""
    finally:
        with _TOKEN_LOCK:
            if _CURRENT_TOKEN["token"] is tok:
                _CURRENT_TOKEN["token"] = None


def _mac_eval_on_locked(url: str, js: str, timeout: float, settle: float,
                        token=None) -> str:
    box: dict = {}
    done = threading.Event()
    try:
        if threading.current_thread() is threading.main_thread():
            wv = _mac_prepare()
            _mac_eval_on_page(wv, url, js, timeout, settle, box, done,
                              on_main=True, token=token)
        else:
            def start():
                try:
                    wv = _mac_prepare()
                    _mac_eval_on_page(wv, url, js, timeout, settle, box,
                                      done, on_main=True, token=token)
                except Exception as e:
                    box["out"] = ""
                    box["err"] = e
                    done.set()

            _dispatch_to_main(start)
            deadline = time.monotonic() + timeout + 20
            while not done.is_set():
                if time.monotonic() > deadline or (token is not None
                                                   and token.is_cancelled):
                    break
                done.wait(0.2)
        return box.get("out", "") if isinstance(box.get("out"), str) else ""
    except Exception:
        return ""


def _win_eval_on(url: str, js: str, timeout: float, settle: float,
                 token=None) -> str:
    """Windows：pywebview 窗口加载页面后执行 js，轮询 __ss_result。"""
    try:
        import webview
    except Exception:
        return ""
    box: dict = {}
    evt = threading.Event()

    def runner():
        try:
            w = webview.create_window("AmazonTranslator", url, hidden=True,
                                      width=1280, height=1000)

            def grab():
                try:
                    time.sleep(settle)
                    w.evaluate_js(js)
                    t0 = time.time()
                    while time.time() - t0 < timeout:
                        if token is not None and token.is_cancelled:
                            break
                        out = w.evaluate_js("window.__ss_result || ''")
                        if out:
                            box["out"] = str(out)
                            break
                        time.sleep(0.4)
                finally:
                    evt.set()
                    try:
                        w.destroy()
                    except Exception:
                        pass

            w.events.loaded += lambda: threading.Thread(
                target=grab, daemon=True).start()
        except Exception:
            evt.set()

    try:
        webview.start(runner, private_mode=False)
    except Exception:
        pass
    evt.wait(timeout + 10)
    return box.get("out", "") if isinstance(box.get("out"), str) else ""


def _do_fetch(url: str, timeout: float, token=None) -> str:
    if sys.platform == "darwin":
        return _mac_fetch(url, timeout, token)
    if sys.platform == "win32":
        return _win_fetch(url, timeout, token)
    return ""

