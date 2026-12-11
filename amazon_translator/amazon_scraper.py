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
import time
import json
import requests
from bs4 import BeautifulSoup

# 真人浏览器指纹：UA 池（桌面 Chrome / Edge / 移动 Safari），同一次会话内固定一个
_UA_POOL = [
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
     "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
     '"Chromium";v="131", "Not_A Brand";v="24", "Google Chrome";v="131"', '"Windows"'),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
     "Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
     '"Chromium";v="130", "Not_A Brand";v="24", "Microsoft Edge";v="130"', '"Windows"'),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
     "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
     '"Chromium";v="131", "Not_A Brand";v="24", "Google Chrome";v="131"', '"macOS"'),
]
_UA_IDX = 0  # 进程内固定用同一个指纹（真人不会每次访问换浏览器）


def _build_headers() -> dict:
    """完整 Chrome 指纹头：sec-ch-ua / sec-fetch-* 一应俱全，看起来就是浏览器。"""
    ua, ch_ua, platform = _UA_POOL[_UA_IDX % len(_UA_POOL)]
    return {
        "User-Agent": ua,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,image/apng,*/*;q=0.8,"
            "application/signed-exchange;v=b3;q=0.7"
        ),
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Upgrade-Insecure-Requests": "1",
        "sec-ch-ua": ch_ua,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": platform,
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Cache-Control": "max-age=0",
    }

_HEADERS = _build_headers()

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


_SESSION = None          # 进程级单会话：cookie 复用（真人行为：先逛首页再进详情页）
_SESSION_WARMED = False


def _get_session() -> requests.Session:
    """单例会话 + 一次性的 cookie 预热（只做一次，不打第二遍）。"""
    global _SESSION, _SESSION_WARMED, _UA_IDX
    if _SESSION is None:
        _SESSION = requests.Session()
        _SESSION.headers.update(_build_headers())
    if not _SESSION_WARMED:
        _SESSION_WARMED = True
        try:
            m = re.search(r"(?:www\.|smile\.)?amazon\.([a-z]{2,3}(?:\.[a-z]{2})?)",
                          url_or_asin_global, re.I)
            tld = m.group(1).lower() if m else "com"
            _SESSION.get(f"https://www.amazon.{tld}/", timeout=timeout_global,
                         allow_redirects=True)
        except Exception:
            pass  # 预热失败不阻塞主流程
    return _SESSION


url_or_asin_global = ""
timeout_global = 10.0


def _looks_like_bot_page(text: str, status: int) -> bool:
    """识别反爬拦截页（Robot check / Continue shopping），命中就不硬刚。"""
    if status in (202, 429, 503):
        return True
    if len(text) < 20000:  # 真实商品页都是几十 KB 起
        return True
    low = text.lower()
    return ("captcha" in low or "api-services-support@amazon.com" in low)


def _fetch_page(url_or_asin: str, timeout: float = 10.0):
    """抓产品详情页 HTML（BeautifulSoup 对象, 原始 html）。

    铁律：不硬刚——同一会话最多两次请求（间隔 2.5 秒），第二次仍被拦截就
    抛出明确异常让用户稍后重试或手动粘贴标题，绝不反复爬。
    """
    global url_or_asin_global, timeout_global
    url_or_asin_global = url_or_asin
    timeout_global = timeout

    asin = extract_asin(url_or_asin)
    if not asin:
        raise ValueError("无法识别 ASIN，请检查链接格式或直接粘贴标题")
    m = re.search(r"(?:www\.|smile\.)?amazon\.([a-z]{2,3}(?:\.[a-z]{2})?)", url_or_asin, re.I)
    tld = m.group(1).lower() if m else "com"
    target = f"https://www.amazon.{tld}/dp/{asin}"

    sess = _get_session()
    last_err = ""
    for attempt in range(2):  # 铁律：最多两次，绝不循环硬爬
        try:
            r = sess.get(target, timeout=timeout)
        except requests.RequestException as e:
            raise RuntimeError(f"网络请求失败: {e}") from e
        if not _looks_like_bot_page(r.text, r.status_code):
            return BeautifulSoup(r.text, "lxml"), r.text
        last_err = f"HTTP {r.status_code}" if r.status_code != 200 else "反爬拦截页"
        if attempt == 0:
            time.sleep(2.5)  # 礼貌间隔：像人一样停一下，只再来一次
    raise RuntimeError(
        f"Amazon 反爬拦截（{last_err}），请等几分钟后重试，或手动粘贴产品标题"
    )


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


_LARGE_RE = re.compile(r'"large"\s*:\s*"(https://m\.media-amazon\.com/images/I/[^"]+)"')
_HIRES_RE = re.compile(r'"hiRes"\s*:\s*"(https://[^"]+)"')


# 商品主图 URL 特征：m.media-amazon.com/images/I/<id>._<规格>.jpg
_PRODUCT_IMG_RE = re.compile(
    r'https://m\.media-amazon\.com/images/I/[A-Za-z0-9%+\-._]+\.(?:jpg|png)',
    re.I)
_SEARCH_IMG_RE = re.compile(
    r'"hiRes"\s*:\s*"(https://m\.media-amazon\.com/images/I/[^"]+)"')


def fetch_image_by_title(title: str, timeout: float = 10.0) -> str:
    """纯标题翻译时按标题搜 Amazon，取第一个结果的商品主图。

    铁律：最多两次请求（间隔 2.5s），被反爬拦截直接放弃返回空串，绝不硬爬。
    返回高清图 URL（._AC_* 规格统一放大为 _AC_SL1500_）。
    """
    if not (title or "").strip():
        return ""
    m = re.search(r"(?:www\.|smile\.)?amazon\.([a-z]{2,3}(?:\.[a-z]{2})?)",
                  title, re.I)
    # title 里一般不含域名，默认美国站
    tld = m.group(1).lower() if m else "com"
    target = f"https://www.amazon.{tld}/s?k=" + requests.utils.quote(title.strip())

    sess = _get_session()
    for attempt in range(2):
        try:
            r = sess.get(target, timeout=timeout)
        except requests.RequestException:
            return ""
        if _looks_like_bot_page(r.text, r.status_code):
            if attempt == 0:
                time.sleep(2.5)
                continue
            return ""
        m1 = _SEARCH_IMG_RE.search(r.text)
        if m1:
            url = m1.group(1)
        else:
            for cand in _PRODUCT_IMG_RE.findall(r.text):
                # 滤掉图标/占位图（透明像素、加载圈、播放键）
                if any(x in cand for x in ("transparent-pixel", "play-icon",
                                           "loading", "sprite", "nav-", "gray-pixel")):
                    continue
                url = cand
                break
            else:
                return ""
        # 高清化：._AC_UY218_ 之类规格统一替换成 ._AC_SL1500_
        return re.sub(r"\._AC_[A-Z0-9]+_\.", "._AC_SL1500_.", url)
    return ""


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
        # hiRes 缺失的普遍情况：colorImages 里只有 "large"
        m2 = _LARGE_RE.search(html)
        if m2:
            return m2.group(1).replace("\\u0026", "&").split()[0]

    try:
        og = soup.find("meta", attrs={"property": "og:image"})
        content = (og.get("content") or "") if og else ""
        if content:
            if content.startswith("//"):     # 协议相对路径补 https
                content = "https:" + content
            if content.startswith("http"):
                return content
    except Exception:
        pass

    # 最后一层：全页扫第一个像商品主图的 URL（滤图标/占位图）
    if html:
        for cand in _PRODUCT_IMG_RE.findall(html):
            if any(x in cand for x in ("transparent-pixel", "play-icon", "loading",
                                       "sprite", "nav-", "gray-pixel", "no-img",
                                       "media-icon", "_SL75_", "_SS40_")):
                continue
            return cand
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
