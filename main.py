"""
亚马逊翻译 - 应用入口。
运行方式：
    python main.py           # 直接启动 GUI
    python -m amazon_translator  # 等价
    <frozen-exe> --login-helper  # 登录子进程（独立进程跑亚马逊登录窗口）
"""
import sys
import os

# 允许以 `python main.py` 启动时把包根加入路径
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# v2.12.41：冻结后的 exe 不是 python 解释器，`-m amazon_translator.login_helper`
# 子进程方式在 onefile/onedir 下都不可用。改为复用同一个 exe、靠命令行标志
# 走登录分支——这样打包后子进程能正确启动，同时保持进程隔离（避开 Tk 崩溃）。
if "--login-helper" in sys.argv:
    from amazon_translator.login_helper import main as _login_main
    sys.exit(_login_main())

from amazon_translator.ui import main

if __name__ == "__main__":
    main()
