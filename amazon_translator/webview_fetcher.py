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
_WK_LOCK = threading.RLock()  # v2.12.16：串行化内核操作（登录 + 抓取并发会污染单例）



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
                    while not done["ok"] and time.time() - t0 < 3:
                        NSRunLoop.currentRunLoop().runMode_beforeDate_(
                            NSDefaultRunLoopMode,
                            NSDate.dateWithTimeIntervalSinceNow_(0.05))
                except Exception:
                    pass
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
    with _WK_LOCK:
        return _mac_fetch_locked(url, timeout)


def _mac_fetch_locked(url: str, timeout: float = 45.0) -> str:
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
        with _WK_LOCK:
            return _mac_eval_on_locked(url, js, timeout, settle)
    if sys.platform == "win32":
        return _win_eval_on(url, js, timeout, settle)
    return ""


def _mac_eval_on_locked(url: str, js: str, timeout: float, settle: float) -> str:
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


# ------------------------------------------------ 卖家精灵登录（安全路径）----
def _js_ss_post_login(email: str, password: str) -> str:
    """绕过登录页 UI（站点有异步滑块验证码会卡住 btn.click()），
    在页面上下文里直接 POST /w/user/signin —— 用页面自带的 CryptoJS 算
    MD5(email + MD5(pwd)) 作为 salt，和站点 submit handler 完全一致。
    cookie 落在同一个 WKWebView data store，后续接口调用直接带登录态。
    """
    import json as _json
    e = _json.dumps(str(email or ""))
    p = _json.dumps(str(password or ""))
    return f"""
(function() {{
  var email = {e}, pwd = {p};
  function md5(s) {{ return CryptoJS.MD5(s).toString(); }}
  var p = md5(pwd);
  var params = 'callback=&email=' + encodeURIComponent(email)
      + '&password=' + p
      + '&autoLogin=Y&entry_point=direct_access'
      + '&salt=' + encodeURIComponent(md5(email + p));
  var out = '';
  var x = new XMLHttpRequest();
  x.open('POST', '/w/user/signin', false);
  x.setRequestHeader('Content-Type', 'application/x-www-form-urlencoded; charset=UTF-8');
  x.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
  x.onload = function() {{ out = x.status + '|' + (x.responseText || '').slice(0, 300); }};
  try {{ x.send(params); }} catch (err) {{ out = 'ERR:' + err; }}
  window.__ss_result = out;
  return out;
}})()
"""


def login_with_credentials(url: str, email: str, password: str,
                           marker: str = "/w/user/login",
                           timeout: int = 60, ui_pump=None) -> bool:
    """内置内核自动登录卖家精灵，返回是否成功离开登录页。

    v2.12.22 死机修复：登录工作在主线程的 runloop 泵里跑，旧版最长泵
    60+8+15=83 秒且只泵 Cocoa、不驱动 Tk → 界面冻结（用户说"下线就死机"）。
    三处改动：
      ① ui_pump 回调：每轮泵 Cocoa 后驱动一次 Tk（update_idletasks），界面不冻结；
      ② 砍掉已验证无效的兜底填表循环（站点走滑块验证码，btn.click 卡住，空耗 15s）；
      ③ 超时收紧：加载 60→20s、POST 8→6s，失败快速返回。
    """
    if sys.platform != "darwin":
        return False

    def start():
        try:
            from Foundation import NSURL, NSURLRequest, NSDate, NSDefaultRunLoopMode, NSRunLoop

            def pump(sec):
                end = time.time() + sec
                while time.time() < end:
                    NSRunLoop.currentRunLoop().runMode_beforeDate_(
                        NSDefaultRunLoopMode, NSDate.dateWithTimeIntervalSinceNow_(0.05))
                    # 关键：让 Tk 主循环也能处理事件，否则界面冻结 = 死机
                    if ui_pump is not None:
                        try:
                            ui_pump()
                        except Exception:
                            pass

            load_timeout = min(timeout, 20)
            with _WK_LOCK:
                wv = _mac_prepare()
                wv.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
                t0 = time.time()
                while time.time() - t0 < load_timeout and wv.isLoading():
                    pump(0.2)
                pump(1.0)
                # 直接在页面上下文 POST 登录接口，cookie 落进同一个 data store。
                # 不再依赖站点表单 submit（异步滑块验证码会卡住）。
                box: dict = {}
                wv.evaluateJavaScript_completionHandler_(
                    _js_ss_post_login(email, password),
                    lambda r, e: box.update(r=r, e=e))
                t1 = time.time()
                while time.time() - t1 < 6 and not box.get("r"):
                    pump(0.4)
                resp = str(box.get("r") or "")
                # 服务器返回后台欢迎页（含 /v2/welcome）= 登录成功
                if ("200|" in resp and
                        ("卖家精灵后台" in resp or "/v2/welcome" in resp)):
                    _LOGIN_RESULT["ok"] = True
                    # 让内核真的进后台，后续 webview_eval_on 带登录态 cookie
                    wv.loadRequest_(NSURLRequest.requestWithURL_(
                        NSURL.URLWithString_("https://www.sellersprite.com/v2/welcome")))
                    pump(2.0)
                    return
                # POST 失败即返回 False（旧的填表兜底走滑块验证码，只会空耗 15 秒）
                _LOGIN_RESULT["ok"] = False
        except Exception as e:
            print(f"[ss-login] inner error: {type(e).__name__}: {e}", flush=True)

    from PyObjCTools import AppHelper
    _LOGIN_RESULT["ok"] = False
    AppHelper.callAfter(start)
    t0 = time.time()
    while time.time() - t0 < min(timeout, 20) + 12:
        if _LOGIN_RESULT["ok"]:
            return True
        # 等待循环在 worker 线程，绝不在这里碰 Tk（跨线程调用会崩）；
        # Tk 刷新只由主线程 start().pump 里的 ui_pump 驱动。
        time.sleep(0.2)
    return False


_LOGIN_RESULT = {"ok": False}

# v2.12.16：彻底删除原生 NSWindow 登录窗。
# 崩溃证据（3 份 .ips 栈顶完全一致）：
#   objc_release → autoreleasePoolPop → CFRunLoop NSTimer 回调 → Tk 主循环
# 来自旧登录窗的 AppHelper.callLater 轮询链 + 关窗后悬空的 WKWebView 引用；
# 同时 setActivationPolicy_(Regular/Accessory) 来回翻转导致窗口消失。
# 新方案：有保存账号 → 用单例隐藏内核自动填表提交（无窗口、无轮询链）；
#         无账号 → 系统浏览器打开登录页，UI 弹确认框由用户点"我已登录"。


def open_login_window(url: str, title: str = "登录",
                      login_url_marker: str = "/w/user/login",
                      on_success=None, timeout: int = 600,
                      credentials: dict | None = None, ui_pump=None) -> bool:
    """返回 True = 已用内置内核自动提交登录；False = 已用系统浏览器打开，需用户确认。"""
    if credentials and credentials.get("email") and credentials.get("password"):
        def worker():
            ok = False
            try:
                # 提交表单后写 window.__ss_result 会随页面跳转丢失，
                # 所以改用专用 login_with_credentials：检查跳转后的 URL 判定成功。
                ok = login_with_credentials(
                    url, credentials.get("email", ""),
                    credentials.get("password", ""),
                    login_url_marker, timeout=min(60, timeout), ui_pump=ui_pump)
            except Exception as e:
                print(f"[ss-login] error: {type(e).__name__}: {e}", flush=True)
                ok = False
            if ok and on_success:
                try:
                    on_success()
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True).start()
        return True
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass
    return False


def _js_fill_login(email: str, password: str) -> str:
    """卖家精灵登录页自动填表提交（v2.12.20 适配新版表单）。

    v2.12.19 之前找的是 #form_signin + input[name=password_otn]，站点改版后
    这两个选择器都没了（实测 2026-12 页面）：
      form  = #form_signin_passW
      email = input[name=email]
      pwd   = input[type=password]（无 name，外层 hidden[name=password] 由页面 JS 加密）
      btn   = #login_btn / button.login-btn
    页面自身 submit handler 会做 MD5+salt 再 POST，这里只负责填值+点击。
    """
    import json as _json
    e = _json.dumps(str(email or ""))
    p = _json.dumps(str(password or ""))

    return f"""
(function() {{
  var email = {e}, pwd = {p};
  // webview_eval_on 只认 window.__ss_result；旧版只用 return，结果被丢弃，
  // 自动登录"看着在跑其实没成功"。所有分支都写进去。
  function done(r) {{ window.__ss_result = r; return r; }}
  if (!email || !pwd) return done('no-creds');
  var form = document.querySelector('#form_signin_passW')
          || document.querySelector('form.form_signin')
          || document.querySelector('form');
  if (!form) return done('no-form');
  var ei = form.querySelector('input[name=email]');
  var pi = form.querySelector('input[type=password]:not([name=password])')
        || form.querySelector('input[type=password]');
  if (!ei || !pi) return done('no-input');
  function put(el, val) {{
    el.value = val;
    el.dispatchEvent(new Event('input', {{bubbles:true}}));
    el.dispatchEvent(new Event('change', {{bubbles:true}}));
  }}
  put(ei, email);
  put(pi, pwd);
  var btn = document.querySelector('#login_btn')
         || form.querySelector('button.login-btn')
         || form.querySelector('.login_btn')
         || form.querySelector('button[type=submit]');
  if (!btn) return done('no-btn');
  btn.click();
  return done('submitted');
}})()
"""




def _do_fetch(url: str, timeout: float) -> str:
    if sys.platform == "darwin":
        return _mac_fetch(url, timeout)
    if sys.platform == "win32":
        return _win_fetch(url, timeout)
    return ""
