"""
系统托盘（v2.12.49）：点窗口关闭按钮后隐藏主窗口、程序留在后台运行，
通过菜单栏/托盘图标恢复窗口或真正退出。

零新增依赖：
- macOS：pyobjc-framework-Cocoa（requirements 已有）的 NSStatusBar
- Windows：ctypes 调 shell32 / user32 的 Shell_NotifyIconW
任何平台的托盘初始化失败都静默降级，不影响主程序启动。
"""
from __future__ import annotations

import os
import sys
import threading


class _BaseTray:
    def __init__(self, on_show, on_quit, icon_png: str = "", icon_ico: str = ""):
        self.on_show = on_show
        self.on_quit = on_quit
        self.icon_png = icon_png
        self.icon_ico = icon_ico
        self._started = False

    def start(self):
        pass

    def stop(self):
        pass


def _make_mac_delegate():
    from AppKit import NSObject

    class _MacDelegate(NSObject):
        def initWithCallbacks_(self, callbacks):
            self = self.init()
            if self is not None:
                self._callbacks = callbacks
            return self

        def showWindow_(self, sender):
            cb = getattr(self, "_callbacks", {}).get("show")
            if cb:
                cb()

        def quitApp_(self, sender):
            cb = getattr(self, "_callbacks", {}).get("quit")
            if cb:
                cb()

    return _MacDelegate


class _MacTray(_BaseTray):
    """macOS 菜单栏图标：点图标弹出菜单（显示窗口 / 退出程序）。"""

    def start(self):
        if self._started:
            return
        try:
            from AppKit import (
                NSStatusBar, NSVariableStatusItemLength, NSImage,
                NSMenu, NSMenuItem, NSMakeSize,
            )
            from PIL import Image
            from .config import config_dir

            small = ""
            if self.icon_png and os.path.exists(self.icon_png):
                small = str(config_dir() / "tray_icon_18.png")
                try:
                    Image.open(self.icon_png).resize((18, 18), Image.LANCZOS).save(small)
                except Exception:
                    small = self.icon_png

            delegate_cls = _make_mac_delegate()
            app = delegate_cls.alloc().initWithCallbacks_({
                "show": self.on_show,
                "quit": self.on_quit,
            })
            self._delegate = app  # 保持引用，防止 GC 后 selector 失效
            self._status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(
                NSVariableStatusItemLength)
            if small and os.path.exists(small):
                img = NSImage.alloc().initWithContentsOfFile_(small)
                if img:
                    img.setSize_(NSMakeSize(18, 18))
                    self._status_item.button().setImage_(img)

            menu = NSMenu.alloc().init()
            item_show = menu.addItemWithTitle_action_keyEquivalent_(
                "显示窗口", "showWindow:", "")
            item_show.setTarget_(app)
            menu.addItem_(NSMenuItem.separatorItem())
            item_quit = menu.addItemWithTitle_action_keyEquivalent_(
                "退出程序", "quitApp:", "")
            item_quit.setTarget_(app)
            self._status_item.setMenu_(menu)
            self._started = True
        except Exception:
            self._started = False

    def stop(self):
        if not self._started:
            return
        try:
            from AppKit import NSStatusBar
            NSStatusBar.systemStatusBar().removeStatusItem_(self._status_item)
        except Exception:
            pass
        self._started = False


class _WinTray(_BaseTray):
    """Windows 托盘图标：双击显示窗口，右键菜单「显示窗口 / 退出程序」。"""

    _WM_TRAY = 0x0400 + 20

    def start(self):
        if self._started:
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32
            kernel32 = ctypes.windll.kernel32

            class NOTIFYICONDATAW(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("hWnd", wintypes.HWND),
                    ("uID", wintypes.UINT),
                    ("uFlags", wintypes.UINT),
                    ("uCallbackMessage", wintypes.UINT),
                    ("hIcon", wintypes.HICON),
                    ("szTip", wintypes.WCHAR * 128),
                    ("dwState", wintypes.DWORD),
                    ("dwStateMask", wintypes.DWORD),
                    ("szInfo", wintypes.WCHAR * 256),
                    ("uTimeout", wintypes.UINT),
                    ("szInfoTitle", wintypes.WCHAR * 64),
                    ("dwInfoFlags", wintypes.DWORD),
                    ("guidItem", wintypes.GUID),
                    ("hBalloonIcon", wintypes.HICON),
                ]

            self._ctypes = ctypes
            self._user32 = user32
            self._shell32 = shell32
            self._NOTIFYICONDATAW = NOTIFYICONDATAW
            self._stop_flag = threading.Event()
            self._hwnd = None

            def _winproc(hwnd, msg, wparam, lparam):
                if msg == self._WM_TRAY:
                    ev = lparam & 0xFFFF
                    if ev == 0x0203:  # WM_LBUTTONDBLCLK
                        self.on_show()
                    elif ev == 0x0205:  # WM_RBUTTONUP
                        menu = user32.CreatePopupMenu()
                        user32.AppendMenuW(menu, 0x0000, 1, "显示窗口")
                        user32.AppendMenuW(menu, 0x0000, 2, "退出程序")
                        pt = wintypes.POINT()
                        user32.GetCursorPos(ctypes.byref(pt))
                        user32.SetForegroundWindow(hwnd)
                        cmd = user32.TrackPopupMenuEx(
                            menu, 0x0100, pt.x, pt.y, hwnd, None)
                        user32.DestroyMenu(menu)
                        if cmd == 1:
                            self.on_show()
                        elif cmd == 2:
                            self.on_quit()
                    return 0
                if msg == 0x0010:  # WM_CLOSE
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            WNDPROC = ctypes.WINFUNCTYPE(
                wintypes.LRESULT, wintypes.HWND, wintypes.UINT,
                wintypes.WPARAM, wintypes.LPARAM)
            self._winproc_ref = WNDPROC(_winproc)

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [
                    ("style", wintypes.UINT),
                    ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HCURSOR),
                    ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR),
                ]

            cls = WNDCLASSW()
            cls.lpfnWndProc = self._winproc_ref
            cls.hInstance = kernel32.GetModuleHandleW(None)
            cls.lpszClassName = "AmazonTranslatorTrayClass"
            user32.RegisterClassW(ctypes.byref(cls))
            hwnd = user32.CreateWindowExW(
                0, cls.lpszClassName, "AmazonTranslatorTray", 0, 0, 0, 0, 0,
                None, None, cls.hInstance, None)
            self._hwnd = hwnd

            hicon = None
            if self.icon_ico and os.path.exists(self.icon_ico):
                hicon = user32.LoadImageW(
                    None, self.icon_ico, 1, 16, 16, 0x00000010)  # IMAGE_ICON, LR_LOADFROMFILE

            data = NOTIFYICONDATAW()
            data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            data.hWnd = hwnd
            data.uID = 1
            data.uFlags = 0x0002 | 0x0001 | 0x0008  # NIF_ICON | NIF_MESSAGE | NIF_TIP
            data.uCallbackMessage = self._WM_TRAY
            data.hIcon = hicon
            data.szTip = "亚马逊翻译"
            shell32.Shell_NotifyIconW(0x0000, ctypes.byref(data))  # NIM_ADD

            def _loop():
                msg = wintypes.MSG()
                while not self._stop_flag.is_set():
                    ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if ret <= 0:
                        break
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))

            self._thread = threading.Thread(target=_loop, daemon=True, name="tray-win")
            self._thread.start()
            self._started = True
        except Exception:
            self._started = False

    def stop(self):
        if not self._started:
            return
        try:
            data = self._NOTIFYICONDATAW()
            data.cbSize = ctypes.sizeof(self._NOTIFYICONDATAW)
            data.hWnd = self._hwnd
            data.uID = 1
            self._shell32.Shell_NotifyIconW(0x0002, ctypes.byref(data))  # NIM_DELETE
            self._stop_flag.set()
            self._user32.PostMessageW(self._hwnd, 0x0010, 0, 0)  # WM_CLOSE
        except Exception:
            pass
        self._started = False


class TrayIcon:
    """跨平台托盘封装。on_show / on_quit 回调由调用方切回 Tk 主线程执行。"""

    def __init__(self, on_show, on_quit, icon_png: str = "", icon_ico: str = ""):
        if sys.platform == "darwin":
            self._impl = _MacTray(on_show, on_quit, icon_png, icon_ico)
        elif os.name == "nt":
            self._impl = _WinTray(on_show, on_quit, icon_png, icon_ico)
        else:
            self._impl = _BaseTray(on_show, on_quit, icon_png, icon_ico)

    def start(self):
        try:
            self._impl.start()
        except Exception:
            pass

    def stop(self):
        try:
            self._impl.stop()
        except Exception:
            pass
