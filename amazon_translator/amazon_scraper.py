"""
亚马逊商品标题抓取。
输入：完整 Amazon URL 或裸 10 位 ASIN。
输出：纯产品标题字符串。

亚马逊对裸 GET 反爬较严，这里用真实浏览器 UA + 完整请求头模拟一次请求；
失败时抛明确异常，由 UI 层翻译为中文提示，引导用户手动粘贴。
"""
from __future__ import annotations
import re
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


def fetch_title(url_or_asin: str, timeout: float = 10.0) -> str:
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

    soup = BeautifulSoup(r.text, "lxml")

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

    if not title:
        raise RuntimeError(
            "Amazon 页面未识别到产品标题（可能被反爬拦截），建议手动粘贴原标题"
        )

    return title
