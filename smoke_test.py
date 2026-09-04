"""
烟雾测：开主循环太久，只实例化 App、走关键代码路径。
用法：
    python smoke_test.py          # 业务流（4 项）
    python smoke_test.py --loop   # 含 2 秒 mainloop 烟雾（验证 GUI 真起来）
"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkinter as tk
from amazon_translator.ui import App, C_BRAND
from amazon_translator.translator import Translator
from amazon_translator.keywords import extract_keywords_tiered
from amazon_translator.amazon_scraper import extract_asin


def fake_root() -> tk.Tk:
    r = tk.Tk()
    r.withdraw()
    return r


def main():
    print("[1/5] Tkinter ...")
    print("     TkVersion:", tk.TkVersion)
    print("     Brand:", C_BRAND)

    print("[2/5] App 框架实例化 ...")
    root = fake_root()
    App(root)
    print("     OK")

    print("[3/5] 关键词分档 ...", end=" ")
    kws = extract_keywords_tiered(
        "Plantation Shutter Tilt Bar End Caps for Hunter Douglas, "
        "4 Pack Vinyl Repair Kit, Fits Breezeway Slider Bar",
    )
    print("总", sum(len(v) for v in kws.values()), "个")
    for tier, label in (("precise", "精准"), ("main", "主宽"), ("related", "相关")):
        items = kws.get(tier, [])
        print(f"     [{label}]", " · ".join(items) if items else "—")

    print("[4/5] ASIN 正则 ...", end=" ")
    cases = [
        "https://www.amazon.com/dp/B0FNRB27V9",
        "B0FNRB27V9",
        "https://example.com/?asin=B0FNRB27V9",
        "junk",
    ]
    for c in cases:
        asin = extract_asin(c)
        print(asin or "—", end="  ")
    print()

    print("[5/5] 翻译（含缓存） ...", end=" ")
    tr = Translator()
    out = tr.translate("Plantation Shutter End Caps for Hunter Douglas")
    print()
    print("       ->", out)

    root.destroy()
    print("smoke OK")


def mainloop_smoke():
    """独立运行：在子进程中进 mainloop 1.8 秒，避免被 sandbox SIGTERM。"""
    print("[*] mainloop 烟雾（1.8s 自动关闭）...")
    r = tk.Tk()
    App(r)
    sizes = {}

    def snap():
        r.update_idletasks()
        sizes["w"], sizes["h"] = r.winfo_width(), r.winfo_height()
        sizes["children"] = len(r.winfo_children())

    r.after(700, snap)
    r.after(1700, r.destroy)
    r.mainloop()
    print(f"    窗口: {sizes.get('w')}x{sizes.get('h')}, 子组件: {sizes.get('children')}")
    print("mainloop OK")


if __name__ == "__main__":
    main()
    if "--loop" in sys.argv:
        mainloop_smoke()
