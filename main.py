"""
亚马逊翻译 - 应用入口。
运行方式：
    python main.py           # 直接启动 GUI
    python -m amazon_translator  # 等价
"""
import sys
import os

# 允许以 `python main.py` 启动时把包根加入路径
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from amazon_translator.ui import main

if __name__ == "__main__":
    main()
