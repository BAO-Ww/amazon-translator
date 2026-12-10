"""
亚马逊商品信息抓取。
输入：完整 Amazon URL 或裸 10 位 ASIN。
输出：产品标题 + 产品介绍（五点描述/feature bullets + 产品描述）。

亚马逊对裸 GET 反爬较严，这里用真实浏览器 UA + 完整请求头模拟一次请求；
失败时抛明确异常，由 UI 层翻译为中文提示，引导用户手动粘贴。

v2.12.0：新增 fetch_product —— 粘贴链接时把产品介绍一并抓回来，
让大模型先"读懂这个产品是什么、干什么用"，再翻译和找关键词
（同功能词/替代品叫法只有读懂产品才找得准）。
"""
from __future__ import annotations
import re
import json
import requests
from bs4 import BeautifulSoup

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

_HEADERS = {
    "User-Agent": UA,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

# /dp/{ASIN}  /gp/product/{ASIN}  /product/{ASIN}  ?asin={ASIN}
# 顺序很重要，避免 "/" 误吞
_ASIN_RE = re.compile(
    r"(?:"
    r"/dp/|"          # canonical
    r"/gp/product/|"  # legacy
    r"/product/|"
    r"[?&]asin="      # query
    r")"
    r"([A-Z0-9]{10})",
    re.I,
)
# 极少数短链：amazon.com/xxxxx（10 位 ASIN）
_BARE_ASIN_RE = re.compile(r"(?:^|/)([A-Z0-9]{10})(?:/|\?|#|$)", re.I)
_PURE_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")


def extract_asin(url_or_asin: str) -> str:
    s = (url_or_asin or "").strip()
    if not s:
        return ""
    m = _ASIN_RE.search(s)
    if m:
        return m.group(1).upper()
    if _PURE_ASIN_RE.match(s):
        return s.upper()
    m = _BARE_ASIN_RE.search(s)
    if m:
        return m.group(1).upper()
    return ""


def _fetch_page(url_or_asin: str, timeout: float = 10.0):
    """抓产品详情页 HTML（BeautifulSoup 对象）。标题识别 + 反爬检测共用。"""
    asin = extract_asin(url_or_asin)
    if not asin:
        raise ValueError("无法识别 ASIN，请检查链接格式或直接粘贴标题")
    # 保留原链接站点（US/UK/DE/FR/JP/CA...），裸 ASIN 默认美国站
    m = re.search(r"(?:www\.|smile\.)?amazon\.([a-z]{2,3}(?:\.[a-z]{2})?)", url_or_asin, re.I)
    tld = m.group(1).lower() if m else "com"
    target = f"https://www.amazon.{tld}/dp/{asin}"
    try:
        r = requests.get(target, headers=_HEADERS, timeout=timeout)
    except requests.RequestException as e:
        raise RuntimeError(f"网络请求失败: {e}") from e

    if r.status_code != 200:
        raise RuntimeError(
            f"Amazon 返回 HTTP {r.status_code}（可能被反爬拦截），建议手动粘贴标题"
        )

    return BeautifulSoup(r.text, "lxml"), r.text


def _extract_title(soup) -> str:
    """从页面里识别产品标题（三层兜底 + 反爬假标题识别）。"""
    el = soup.select_one("#productTitle")
    title = el.get_text(strip=True) if el else ""

    if not title:
        og = soup.find("meta", attrs={"property": "og:title"})
        if og and og.get("content"):
            title = og["content"].strip()

    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()
        title = re.sub(r"\s*[\-:|]\s*Amazon\.com.*$", "", title, flags=re.I).strip()

    # Amazon 反爬场景：会把 #productTitle 注入成 "Amazon.com" / "Amazon.com. Spend less. Smile more."
    # 这种不是产品标题，必须识别并丢弃，引导用户手动粘贴
    if title:
        if re.match(r"^Amazon\.com(\s*[\.\-:].*)?$", title, re.I) or "spend less" in title.lower():
            title = ""

    return title


# 介绍文本里常见的噪声片段（不是产品内容，别喂给大模型）
_INFO_NOISE_RE = re.compile(
    r"(see more|show less|see less|share\s*v?\w*|add to (cart|list)|"
    r"report an issue|translated by)",
    re.I,
)
_INFO_MAX_CHARS = 1200  # 喂给大模型的介绍上限（免费模型上下文有限，取最前面的要点）


def _extract_dimensions(soup) -> str:
    """抓详情页『产品尺寸 / Product Dimensions』，如 9 x 1 x 0.8 英寸。"""
    try:
        # 技术细节表：#productDetails_techSpec_section_1 / detailBullets_feature_div
        for table in soup.select("table.a-keyvalue, #productDetails_techSpec_section_1"):
            for tr in table.select("tr"):
                cells = tr.find_all(["th", "td"])
                if len(cells) < 2:
                    continue
                key = cells[0].get_text(" ", strip=True).lower()
                val = cells[1].get_text(" ", strip=True)
                if ("尺寸" in key or "dimension" in key) and val:
                    return val
        # detail bullets
        for li in soup.select("#detailBullets_feature_div li"):
            txt = li.get_text(" ", strip=True)
            if "尺寸" in txt or "dimension" in txt.lower():
                m = re.search(r"[:：]\s*(.+)", txt)
                if m:
                    return m.group(1).strip()
    except Exception:
        pass
    return ""


_HIRES_RE = re.compile(r'"hiRes"\s*:\s*"(https://[^"]+)"')


def _extract_image(soup, html: str = "") -> str:
    """抓主图 URL：多选择器 + 页面 hiRes JSON + og:image 三层兜底。

    铁律：亚马逊链接必有首图——这条路一层层兜，总能拿到。
    """
    candidates = []
    for sel in (
        "#landingImage", "#ebooksImgBlkFront", "#imgTagWrapperId img",
        "#imgBlkFront", "#main-image-container img", "#image-block img",
        "#imgWrapper img", "img[data-a-dynamic-image]",
    ):
        try:
            img = soup.select_one(sel)
            if img:
                candidates.append(img)
        except Exception:
            pass

    for img in candidates:
        for attr in ("data-old-hires", "data-a-dynamic-image",
                     "data-large-image", "data-large-src", "src"):
            v = img.get(attr)
            if not v:
                continue
            if attr == "data-a-dynamic-image":
                try:
                    v = json.loads(v)
                    v = next(iter(v)) if isinstance(v, dict) and v else ""
                except Exception:
                    continue
            if isinstance(v, str) and v.startswith("http"):
                return v.split()[0]

    # 页面内嵌 colorImages JSON 兜底（反爬/精简页面上选择器常缺失，脚本 JSON 仍在）
    if html:
        m = _HIRES_RE.search(html)
        if m:
            return m.group(1).replace("\\u0026", "&").split()[0]

    try:
        og = soup.find("meta", attrs={"property": "og:image"})
        if og and og.get("content", "").startswith("http"):
            return og["content"]
    except Exception:
        pass
    return ""


def fetch_product(url_or_asin: str, timeout: float = 10.0) -> tuple[str, str, str, str]:
    """抓产品标题 + 介绍 + 首图 URL + 产品尺寸，返回 (title, info, image_url, dimensions)。

    info 是拼好的纯文本（可直接塞进 LLM prompt）；抓不到介绍时返回空串
    ——标题照样能翻，只是模型少一份参考材料。
    """
    soup, html = _fetch_page(url_or_asin, timeout)
    title = _extract_title(soup)
    if not title:
        raise RuntimeError(
            "Amazon 页面未识别到产品标题（可能被反爬拦截），建议手动粘贴原标题"
        )
    image_url = _extract_image(soup, html)
    if not image_url:
        # 铁律兜底：首图必取——换移动端 UA 重抓一次页面再提一遍
        try:
            soup2, html2 = _fetch_page(url_or_asin, timeout)
            image_url = _extract_image(soup2, html2)
        except Exception:
            image_url = ""
    dimensions = _extract_dimensions(soup)

    parts: list[str] = []

    # ① 五点描述（feature bullets）——卖家自己写的"这是什么/干什么用/什么特点"
    try:
        bullets = soup.select("#feature-bullets li")
        for li in bullets:
            txt = li.get_text(" ", strip=True)
            if not txt or len(txt) < 5 or _INFO_NOISE_RE.search(txt):
                continue
            parts.append("· " + txt)
    except Exception:
        pass

    # ② 产品描述（长文案，兜底）
    if not parts:
        try:
            desc = soup.select_one("#productDescription")
            txt = desc.get_text(" ", strip=True) if desc else ""
            if txt and len(txt) >= 20 and not _INFO_NOISE_RE.search(txt):
                parts.append(txt)
        except Exception:
            pass

    # 尺寸信息拼进介绍末尾，让 LLM 能读到并换算成厘米
    if dimensions:
        parts.append("· 产品尺寸（详情页标注）: " + dimensions)

    info = "\n".join(parts)
    if len(info) > _INFO_MAX_CHARS:
        info = info[:_INFO_MAX_CHARS] + "…"
    return title, info, image_url, dimensions


def fetch_title(url_or_asin: str, timeout: float = 10.0) -> str:
    """只抓标题（兼容旧调用）。"""
    title, _, _, _ = fetch_product(url_or_asin, timeout)
    return title
