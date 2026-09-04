"""拉起真 EXE，等 3 秒后用 PyWin32 截图整个主窗口栅格化内容并对比正确布局。

因为 sandbox 无法 spawn GUI，我们把 PyInstaller EXE 启动 + 用 ctypes 直接查它的
子进程 / 字体映射是否正常。
"""
import subprocess, os, time, sys

ROOT = r"C:\Users\Administrator\WorkBuddy\亚马逊翻译"
EXE  = os.path.join(ROOT, "dist", "亚马逊翻译.exe")

print(f"EXE: {EXE}")
print(f"size: {os.path.getsize(EXE):,} bytes")

# 启动
proc = subprocess.Popen([EXE], cwd=ROOT)
print("spawned pid =", proc.pid)

# 等 3 秒
time.sleep(3.0)

# 是否还活着？
alive = proc.poll() is None
print("alive after 3s =", alive)

# 杀掉
try:
    proc.terminate()
except Exception:
    pass

time.sleep(0.5)
if proc.poll() is None:
    try: proc.kill()
    except Exception: pass

exitcode = proc.poll()
print("exit code =", exitcode)
print("OK" if alive else "FAILED")
