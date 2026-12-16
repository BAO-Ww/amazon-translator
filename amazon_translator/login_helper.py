"""独立进程的亚马逊登录窗口（v2.12.40）。

为什么是独立进程：主程序是 Tk 主循环 + WKWebView 混跑，在 Tk 进程里
创建第二个原生 NSWindow/WKWebView 会在 Tk 的 autorelease pool 换代时
释放悬空 ObjC 对象 → SIGSEGV（历史崩溃日志 3 份栈顶一致，见
webview_fetcher._mac_prepare 注释）。独立进程用 pywebview 跑自己的
NSApplication 主循环，与 Tk 完全隔离，零崩溃风险。

Cookie 落地：pywebview 的 private_mode=False 使用
WKWebsiteDataStore.defaultDataStore()；窗口关闭后把 amazon.com 的
Cookie（含登录态 at-main/x-main/session-id）导出为 JSON，主程序抓取前
注入抓取内核的同一个 defaultDataStore → 抓取带"老熟人"身份。

用法：python3 -m amazon_translator.login_helper
（v2.12.40：账号密码在 config.json 的 amazon_login 里 → 打开窗口后
自动填表登录，检测到成功自动关窗导出 Cookie；需要验证码时窗口留着
由用户手动处理。）
"""
from __future__ import annotations

import json
import sys
import time


def _read_credentials():
    try:
        from .config import config_dir
        p = config_dir() / "config.json"
        cfg = json.loads(p.read_text(encoding="utf-8"))
        login = cfg.get("amazon_login") or {}
        return str(login.get("phone", "") or ""), str(login.get("password", "") or "")
    except Exception:
        return "", ""


def _auto_login(win, phone: str, password: str):
    """后台线程：自动填表登录（每步等元素就绪再动；全程不阻塞 UI 线程）。"""
    import time as _t

    def js(code):
        try:
            return win.evaluate_js(code)
        except Exception:
            return None

    def wait_elem(sel: str, timeout: float = 20.0) -> bool:
        deadline = _t.time() + timeout
        while _t.time() < deadline:
            try:
                if win.evaluate_js(f"!!document.querySelector('{sel}')"):
                    return True
            except Exception:
                pass
            _t.sleep(0.4)
        return False

    _t.sleep(4)   # 等首屏
    # 直接进登录页（email 参数预填手机号）
    try:
        win.load_url(
            "https://www.amazon.com/ap/signin?openid.pape.max_auth_age=0"
            "&openid.return_to=https%3A%2F%2Fwww.amazon.com%2F%3Fref_%3Dnav_signin"
            "&openid.identity=http%3A%2F%2Fspecs.openid.net%2Fauth%2F2.0%2Fidentifier_select"
            "&openid.assoc_handle=usflex&openid.mode=checkid_setup"
            "&openid.claimed_id=http%3A%2F%2Fspecs.openid.net%2Fauth%2F2.0%2Fidentifier_select"
            f"&email={phone}")
    except Exception:
        pass
    # 步骤 1：手机号/邮箱（可能已被 email 参数预填，兜底再填一次）
    if wait_elem("#ap_email", 25):
        js(f"var e=document.querySelector('#ap_email'); if(e && !e.value) e.value='{phone}';"
           "if(e) e.dispatchEvent(new Event('input',{bubbles:true}));")
        _t.sleep(1.2)
        js("var c=document.querySelector('#continue'); if(c) c.click();")
    # 步骤 2：密码
    if wait_elem("#ap_password", 25):
        _t.sleep(0.8)
        js(f"var p=document.querySelector('#ap_password'); if(p) p.value='{password}';"
           "if(p) p.dispatchEvent(new Event('input',{bubbles:true}));")
        _t.sleep(1.2)
        js("var s=document.querySelector('#signInSubmit'); if(s) s.click();")
    # 步骤 3：轮询登录成功（回到首页出现 Hello）→ 自动关窗导出 Cookie；
    # 出现 OTP/验证码页则窗口留给用户手动处理
    deadline = _t.time() + 120
    while _t.time() < deadline:
        try:
            hello = win.evaluate_js(
                "!!document.querySelector('#nav-link-accountList') && "
                "document.getElementById('nav-link-accountList').textContent"
                ".indexOf('Hello') >= 0")
            if hello:
                _t.sleep(2.5)   # 让首页 Cookie 写完
                try:
                    win.destroy()
                except Exception:
                    pass
                return
        except Exception:
            pass
        _t.sleep(1.0)


def main() -> int:
    try:
        import webview  # pywebview
    except Exception:
        print("pywebview 未安装，无法打开登录窗口", file=sys.stderr)
        return 1

    phone, password = _read_credentials()
    # 后台启动的进程默认拿不到前台焦点，强制切到 Regular 策略并抢前台，
    # 否则窗口一闪而过/无法交互
    try:
        from AppKit import (NSApplication,
                            NSApplicationActivationPolicyRegular)
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
        app.activateIgnoringOtherApps_(True)
    except Exception:
        pass
    win = webview.create_window(
        "亚马逊登录窗口：登录一次，抓取不再被拦（登录完自动关闭）",
        "https://www.amazon.com/",
        width=1080, height=760,
    )
    if phone and password:
        # 自动登录线程（pywebview 的窗口事件循环在主线程，填表走后台线程）
        import threading
        threading.Thread(target=_auto_login, args=(win, phone, password),
                         daemon=True).start()
    else:
        print("[login_helper] config 里没有 amazon_login 凭据，请手动登录",
              file=sys.stderr)
    # 本机 pywebview 的 cocoa 后端固定使用 WKWebsiteDataStore.defaultDataStore()
    # （cocoa.py: self.datastore = WebKit.WKWebsiteDataStore.defaultDataStore()），
    # 与抓取内核同源，登录态天然共享，无需额外参数
    webview.start()   # 阻塞直到用户关闭窗口

    # ---- 关窗后导出 amazon.com 的 Cookie（含登录态） ----
    try:
        from WebKit import WKWebsiteDataStore
        from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop

        store = WKWebsiteDataStore.defaultDataStore()
        holder: dict = {}
        done = {"ok": False}

        def _got(cookies, _h=holder, _d=done):
            _h["cs"] = list(cookies)
            _d["ok"] = True

        # 不同 PyObjC 版本的方法名不同：getAllCookies_ / getAllCookies_completionHandler_
        hcs = store.httpCookieStore()
        getter = None
        for name in ("getAllCookies_completionHandler_", "getAllCookies_",
                     "getAllCookieData_completionHandler_", "getAllCookieData_"):
            if hasattr(hcs, name):
                getter = getattr(hcs, name)
                break
        if getter is not None:
            getter(_got)
        deadline = time.time() + 6
        while not done["ok"] and time.time() < deadline:
            NSRunLoop.currentRunLoop().runMode_beforeDate_(
                NSDefaultRunLoopMode, NSDate.dateWithTimeIntervalSinceNow_(0.05))

        out_cookies = []
        for c in holder.get("cs", []):
            try:
                p = dict(c.properties() or {})
                if "amazon" in str(p.get("Domain", "")):
                    out_cookies.append({k: str(v) for k, v in p.items()})
            except Exception:
                continue

        # 写入主程序 config 目录（与主程序同一项目包结构，config_dir 可用）
        from .config import config_dir
        out = config_dir() / "amazon_cookies.json"
        out.write_text(json.dumps(out_cookies, ensure_ascii=False))
        names = {str(c.get("Name", "")) for c in out_cookies}
        if "at-main" in names or "x-main" in names:
            print(f"[login_helper] ✓ 登录成功：已导出 {len(out_cookies)} 条 Cookie"
                  f"（含登录态）→ {out}", flush=True)
        else:
            print(f"[login_helper] ✗ 登录未完成：导出了 {len(out_cookies)} 条匿名"
                  f" Cookie（无 at-main/x-main 登录态）→ {out}", flush=True)
        return 0
    except Exception as e:
        print(f"[login_helper] Cookie 导出失败: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
