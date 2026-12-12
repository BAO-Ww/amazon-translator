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
    from AppKit import NSApplication, NSApplicationActivationPolicyAccessory
    from Foundation import NSUserDefaults, NSMakeRect
    from WebKit import WKWebView

    try:
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)  # 无 Dock 图标
    except Exception:
        pass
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
            _mac_apply_proxy(WKWebsiteDataStore.defaultDataStore())
        except Exception:
            pass
    return _WK["wv"]


def _mac_load_and_get(wv, url: str, timeout: float, box: dict,
                      done: threading.Event, on_main: bool):
    """主线程：加载 url → 等待完成+沉降 → evaluateJavaScript 取 HTML。

    on_main=True（CLI 场景）：本调用内泵 runloop 直至完成。
    on_main=False（Tk 应用场景）：异步链，完成时 set done。
    """
    from Foundation import NSURL, NSURLRequest

    def pump(sec: float):
        from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop
        end = time.time() + sec
        while time.time() < end:
            NSRunLoop.currentRunLoop().runMode_beforeDate_(
                NSDefaultRunLoopMode, NSDate.dateWithTimeIntervalSinceNow_(0.05))

    if on_main:
        from PyObjCTools import AppHelper  # noqa: F401  (确保 Cocoa 事件可用)
        wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
        t0 = time.time()
        while time.time() - t0 < timeout and wv.isLoading():
            pump(0.2)
        pump(2.5)  # 沉降：等 Amazon 自身 JS 渲染完
        _mac_eval(wv, box, done)
        pump(3.0)
        return

    # Tk 应用：主线程异步链
    from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop  # noqa: F401

    wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))

    state = {"t0": time.time(), "settled": False}

    def poll():
        # 已在主线程（AppHelper.callLater 的 NSTimer 触发）
        now = time.time()
        if now - state["t0"] > timeout:
            box["html"] = ""
            done.set()
            return
        if wv.isLoading():
            _mac_call_later(poll, 0.25)
            return
        if not state["settled"]:
            state["settled"] = True
            _mac_call_later(poll, 2.0)  # 沉降 2s 再取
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


def _mac_eval_on_page(wv, url: str, js: str, timeout: float, settle: float,
                      box: dict, done: threading.Event, on_main: bool):
    """加载 url（复用单例 cookie 会话）→ 沉降 → 执行 js → 轮询 window.__ss_result。

    约定：被调 JS 自己发起异步请求（fetch/XHR），把最终结果写入
    window.__ss_result（JSON 字符串）。这里只负责"等结果出现"。
    """
    from Foundation import NSURL, NSURLRequest

    def pump(sec: float):
        from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop
        end = time.time() + sec
        while time.time() < end:
            NSRunLoop.currentRunLoop().runMode_beforeDate_(
                NSDefaultRunLoopMode, NSDate.dateWithTimeIntervalSinceNow_(0.05))

    if on_main:
        wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
        t0 = time.time()
        while time.time() - t0 < timeout and wv.isLoading():
            pump(0.2)
        pump(settle)
        # 触发异步请求
        wv.evaluateJavaScript_completionHandler_(js, lambda *_: None)
        t1 = time.time()
        while time.time() - t1 < timeout:
            pump(0.4)
            wv.evaluateJavaScript_completionHandler_(
                "window.__ss_result || ''", _poll_handler(box, done))
            if done.is_set():
                break
            pump(0.2)
        return

    # Tk 应用后台线程：主线程异步链
    wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
    state = {"t0": time.time(), "settled": False, "fired": False}

    def poll():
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


def _mac_fetch(url: str, timeout: float = 45.0) -> str:
    """macOS：主线程直取；工作线程派发主线程后等待。失败返回空串。"""
    if threading.current_thread() is threading.main_thread():
        box: dict = {}
        done = threading.Event()
        try:
            wv = _mac_prepare()
            _mac_load_and_get(wv, url, timeout, box, done, on_main=True)
            return box.get("html", "")
        except Exception:
            return ""
    # Tk 应用后台线程 → 派发主线程
    from PyObjCTools import AppHelper
    box: dict = {}
    done = threading.Event()

    def start():
        try:
            wv = _mac_prepare()
            _mac_load_and_get(wv, url, timeout, box, done, on_main=False)
        except Exception as e:
            box["html"] = ""
            box["err"] = e
            done.set()

    AppHelper.callAfter(start)
    if not done.wait(timeout + 15):
        return ""
    return box.get("html", "") if isinstance(box.get("html"), str) else ""


# -------------------------------------------------------------- Windows ----

def _win_fetch(url: str, timeout: float = 45.0) -> str:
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
                    time.sleep(2.0)  # 沉降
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
    """
    html = _do_fetch(url, timeout)
    if is_transient_load_error(html):
        time.sleep(2.0)
        html = _do_fetch(url, timeout)
    return html


def webview_eval_on(url: str, js: str, timeout: float = 30.0,
                    settle: float = 2.0) -> str:
    """在真实内核加载 url（带 cookie 会话）后执行 js，返回其写入的
    window.__ss_result 字符串；失败返回空串。

    用途：卖家精灵等"登录态才给数据"的接口 —— 页面上下文里的
    fetch(..., credentials:'include') 自动带 cookie，等价于真人在网页上点查询。
    """
    if sys.platform == "darwin":
        box: dict = {}
        done = threading.Event()
        try:
            if threading.current_thread() is threading.main_thread():
                wv = _mac_prepare()
                _mac_eval_on_page(wv, url, js, timeout, settle, box, done,
                                  on_main=True)
            else:
                from PyObjCTools import AppHelper

                def start():
                    try:
                        wv = _mac_prepare()
                        _mac_eval_on_page(wv, url, js, timeout, settle, box,
                                          done, on_main=False)
                    except Exception as e:
                        box["out"] = ""
                        box["err"] = e
                        done.set()

                AppHelper.callAfter(start)
                done.wait(timeout + 20)
            return box.get("out", "") if isinstance(box.get("out"), str) else ""
        except Exception:
            return ""
    if sys.platform == "win32":
        return _win_eval_on(url, js, timeout, settle)
    return ""


def _win_eval_on(url: str, js: str, timeout: float, settle: float) -> str:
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


# ----------------------------------------------------- 可见登录窗口（macOS）----
# 卖家精灵等站点需要登录才有数据：弹一个真实内核的可见窗口让用户登录一次，
# cookie 落进默认 persistent DataStore（与抓取单例共享），之后接口调用直接可用。

_LOGIN_WIN = {"win": None, "wv": None}


def open_login_window(url: str, title: str = "登录",
                      login_url_marker: str = "/w/user/login",
                      on_success=None, timeout: int = 600,
                      credentials: dict | None = None):
    """macOS：打开可见登录窗口，成功登录（URL 离开登录页）时自动关窗并回调。

    credentials={"email","password"} 时自动填入并提交表单（本机保存的账号）。
    on_success 在主线程被调用。非 macOS 平台仅打开窗口（pywebview），
    登录成功与否由用户自己重试判断。
    """
    if sys.platform == "darwin":
        _mac_open_login_window(url, title, login_url_marker, on_success,
                               timeout, credentials)
        return
    if sys.platform == "win32":
        import threading as _th
        _th.Thread(target=_win_eval_on, args=(url, "window.__ss_result=1;",
                                              1, 0.5), daemon=True).start()


def _js_fill_login(email: str, password: str) -> str:
    """在卖家精灵登录页注入：填 email/password_otn → 点提交。
    页面自身的 submit handler 会把 password 做 MD5、算 salt 再 POST。"""
    import json as _json
    e = _json.dumps(str(email or ""))
    p = _json.dumps(str(password or ""))

    return f"""
(function() {{
  var email = {e}, pwd = {p};
  if (!email || !pwd) return 'no-creds';
  var form = document.querySelector('#form_signin') || document.querySelector('form');
  if (!form) return 'no-form';
  var ei = form.querySelector('input[name=email]');
  var pi = form.querySelector('input[name=password_otn]');
  if (!ei || !pi) return 'no-input';
  function put(el, val) {{
    el.value = val;
    el.dispatchEvent(new Event('input', {{bubbles:true}}));
    el.dispatchEvent(new Event('change', {{bubbles:true}}));
  }}
  put(ei, email);
  put(pi, pwd);
  var btn = form.querySelector('.login_btn') || form.querySelector('button[type=submit]');
  if (!btn) return 'no-btn';
  btn.click();
  return 'submitted';
}})()
"""


def _mac_open_login_window(url: str, title: str, marker: str,
                           on_success, timeout: int, credentials=None):
    from PyObjCTools import AppHelper

    def start():
        try:
            from AppKit import (NSApplication, NSWindow,
                                NSApplicationActivationPolicyRegular,
                                NSBackingStoreBuffered, NSTitledWindowMask)
            from Foundation import NSMakeRect, NSURL, NSURLRequest
            from WebKit import WKWebView

            app = NSApplication.sharedApplication()
            app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
            frame = NSMakeRect(0, 0, 520, 720)
            wv = WKWebView.alloc().initWithFrame_(frame)  # 默认共享 cookie 库
            win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                frame, NSTitledWindowMask, NSBackingStoreBuffered, False)
            win.setTitle_(title)
            win.setContentView_(wv)
            win.center()
            win.makeKeyAndOrderFront_(None)
            app.activateIgnoringOtherApps_(True)
            wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
            _LOGIN_WIN["win"] = win
            _LOGIN_WIN["wv"] = wv
            _LOGIN_WIN["success_cb"] = on_success

            state = {"t0": time.time(), "filled": False}

            def poll():
                w = _LOGIN_WIN.get("win")
                v = _LOGIN_WIN.get("wv")
                if w is None:
                    return
                if time.time() - state["t0"] > timeout:
                    _close_login_window()
                    return
                try:
                    cur = str(v.URL().absoluteString() or "")
                except Exception:
                    cur = ""
                if cur and "sellersprite.com" in cur and marker not in cur:
                    cb = _LOGIN_WIN.get("success_cb")
                    _close_login_window()
                    if cb:
                        try:
                            cb()
                        except Exception:
                            pass
                    return
                # 有保存的账号 → 页面表单就绪后自动填入并提交（只做一次）
                if (credentials and not state["filled"]
                        and cur and marker in cur):
                    def _done(result):
                        try:
                            if result and "submitted" in str(result):
                                state["filled"] = True
                        except Exception:
                            pass

                    v.evaluateJavaScript_completionHandler_(
                        _js_fill_login(credentials.get("email", ""),
                                       credentials.get("password", "")),
                        _done)
                _mac_call_later(poll, 1.0)

            _mac_call_later(poll, 1.5)
        except Exception:
            pass

    AppHelper.callAfter(start)


def _close_login_window():
    try:
        w = _LOGIN_WIN.get("win")
        if w is not None:
            w.orderOut_(None)
            w.close()
    except Exception:
        pass
    _LOGIN_WIN["win"] = None
    _LOGIN_WIN["wv"] = None


def _do_fetch(url: str, timeout: float) -> str:
    if sys.platform == "darwin":
        return _mac_fetch(url, timeout)
    if sys.platform == "win32":
        return _win_fetch(url, timeout)
    return ""
