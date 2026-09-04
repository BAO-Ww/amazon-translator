"""把用户提供的 PNG 图标转成 Windows 多尺寸 ICO（每层正方形）。
如果原图非正方形，居中放置到正方形透明画布上，避免 ICO 显示畸变。
"""
import os
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
PNG = os.path.join(HERE, "assets", "icon.png")
ICO = os.path.join(HERE, "assets", "icon.ico")

SIZES = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]


def to_square(img: Image.Image, side: int) -> Image.Image:
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    # 保持宽高比缩放，居中贴到正方形画布
    img.thumbnail((side, side), Image.LANCZOS)
    x = (side - img.width) // 2
    y = (side - img.height) // 2
    canvas.paste(img, (x, y), img)
    return canvas


def main():
    src = Image.open(PNG)
    w, h = src.size
    print(f"src size: {w}x{h}")

    # 最高分辨率版（按正方形居中缩放）
    big = to_square(src, SIZES[0][0])
    big.save(ICO, format="ICO", sizes=SIZES)
    print("Wrote", ICO, os.path.getsize(ICO), "bytes")

    # 同步回写一份居中正方形 PNG（运行期 logo / 标题栏用），避免图标侧栽
    squared = to_square(src, max(w, h))
    squared.save(os.path.join(HERE, "assets", "icon_square.png"))
    print("Wrote assets/icon_square.png", squared.size)


if __name__ == "__main__":
    main()
