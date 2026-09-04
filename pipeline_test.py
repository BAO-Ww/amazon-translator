"""纯离线链路测试：不碰外网，验证翻译渲染 + 关键词渲染 + chip 点击。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkinter as tk
from amazon_translator.ui import App
from amazon_translator.keywords import extract_keywords_tiered


def main():
    r = tk.Tk()
    app = App(r)
    r.update_idletasks()

    TITLE = "Plantation Shutter Tilt Bar End Caps for Hunter Douglas 4 Pack Vinyl Repair Kit"

    # 模拟粘贴
    txt = app.input_text
    txt.delete("1.0", "end")
    txt.insert("1.0", TITLE)
    txt.configure(fg="#1f2733")
    txt._placeholder_on = False

    # 纯离线关键词
    kws = extract_keywords_tiered(TITLE)
    for t in ("precise", "main", "related"):
        print(f"[{t}]", kws[t])

    # 渲染
    app._set_output("Hunter Douglas 种植园百叶窗端盖 4 件套")
    app._render_keywords(kws, "fallback")
    r.update_idletasks()

    print("原文框:", repr(app.input_text.get("1.0", "end").strip())[:40])
    print("译文框:", repr(app.output_text.get("1.0", "end").strip())[:40])
    print("精准 chip 数:", len(app.kw_chips["precise"].winfo_children()))
    print("主宽 chip 数:", len(app.kw_chips["main"].winfo_children()))
    print("相关 chip 数:", len(app.kw_chips["related"].winfo_children()))

    # chip 点击
    chips = app.kw_chips["precise"].winfo_children()
    if chips:
        app._on_chip_click(chips[0], "TEST", "#e3f3e7", "#1f6f3a")
        r.update_idletasks()
        print("chip 点击后文本:", repr(chips[0].cget("text")))

    r.destroy()
    print("=== 全链路通 ===")


if __name__ == "__main__":
    main()
