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
import os
import re
import time
import json
import random
import threading
import requests
from bs4 import BeautifulSoup

from . import config as _config
from .webview_fetcher import (
    webview_available, webview_fetch, is_bot_or_invalid, configure_proxy,
    fetch_cancelled, reset_cancel_flag,
)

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


# ---------------------------------------------------------------- 真实内核 ----
# v2.12.10：requests 伪装指纹已被 Amazon 全面识别（实测无论 UA/TLS 都被拦），
# 唯一稳定方案是用系统真实浏览器内核加载页面（macOS WKWebView / Windows WebView2）。
# requests 路径仅作为内核不可用时的后备。

def _extract_slug_words(url_or_asin: str) -> str:
    """从商品 URL 里提取 /dp/ 前的商品名 slug，如
    amazon.com/Shimeyao-Heavy-Duty-Universal-Adjustable-Surveillance/dp/B0XXXX
    → "Shimeyao Heavy Duty Universal Adjustable Surveillance"（去掉短词）。"""
    m = re.search(
        r"amazon\.[a-z]{2,3}(?:\.[a-z]{2})?/([A-Za-z0-9][A-Za-z0-9\-]{3,}?)/dp/",
        url_or_asin, re.I)
    if not m:
        return ""
    words = [w for w in m.group(1).split("-") if len(w) >= 3]
    return " ".join(words)


def _pick_asin_from_search(search_html: str, slug_words: str) -> str:
    """在搜索结果页里找与 slug 词重合度最高的商品 ASIN（自愈失效 ASIN）。"""
    if not search_html:
        return ""
    words = [w.lower() for w in slug_words.split() if len(w) >= 3]
    if not words:
        return ""
    best, best_score = "", 0
    seen = set()
    for m in re.finditer(r'data-asin="(B0[A-Z0-9]{8})"', search_html):
        asin = m.group(1)
        if asin in seen:
            continue
        seen.add(asin)
        seg = search_html[m.end():m.end() + 6000].lower()
        score = sum(1 for w in words if w in seg)
        if score > best_score:
            best, best_score = asin, score
    need = max(2, len(words) // 2)  # 至少对上一半关键词才算命中
    return best if best_score >= need else ""


def _synthetic_card_html(search_html: str, asin: str, url_or_asin: str = "") -> str:
    """v2.12.35：dp 页被拦时，直接从搜索结果卡合成最小商品页 HTML。

    直连模式下 dp 页稳定被拦，旧自愈要再开一次 dp 页（第三次请求，
    又慢又可能再被拦）。搜索结果卡本身就带完整标题、高清图和价格——
    抠出来合成一个最小商品页，交给现有 _extract_title/_extract_image/
    _extract_price 解析，省掉第三页请求。

    v2.12.40（用户实测标题变成 7 个字符的品牌名）：同一 ASIN 可能命中
    多张卡（主卡/广告卡），第一张卡的 h2 可能是品牌名或短语——改为
    收集所有卡的 h2 候选（含 aria-label）取最长的；仍太短（<15 字符）
    就用 URL 里的商品名 slug 兜底。
    """
    if not search_html or not asin:
        return ""
    import html as _html
    best_title = ""
    for m in re.finditer(r'data-asin="' + re.escape(asin) + r'"', search_html):
        seg = search_html[m.end():m.end() + 8000]
        # 标题：搜索卡的 h2（aria-label 常带完整标题，内文是渲染版）
        for mt in re.finditer(r"<h2([^>]*)>(.*?)</h2>", seg, re.S):
            attrs, inner = mt.group(1), mt.group(2)
            ma = re.search(r'aria-label="([^"]+)"', attrs)
            cand = _html.unescape(re.sub(r"\s+", " ", re.sub(
                r"<[^>]+>", " ", ma.group(1) if ma else inner))).strip()
            if cand and len(cand) > len(best_title):
                best_title = cand
        if len(best_title) >= 15:
            break   # 够长 = 真标题，不用再翻后面的卡
    title = best_title
    # 最后兜底：URL 路径里的商品名 slug（搜索自愈就是靠它搜到的）
    if len(title) < 15:
        slug_words = _extract_slug_words(url_or_asin)
        if slug_words and len(" ".join(slug_words)) > len(title):
            title = " ".join(slug_words)
    for m in re.finditer(r'data-asin="' + re.escape(asin) + r'"', search_html):
        seg = search_html[m.end():m.end() + 8000]
        # 图片：data-old-hires 最高清 → dynamic-image 第一键 → 普通 src
        img = ""
        mi = (re.search(r'data-old-hires="([^"]+)"', seg)
              or re.search(r'data-a-dynamic-image="[^"]*?(https://[^&"]+)', seg)
              or re.search(r'src="(https://m\.media-amazon\.com/images/I/[^"]+)"', seg))
        if mi:
            img = _html.unescape(mi.group(1)).split()[0]
        # 价格：卡内第一个 a-price 的 a-offscreen（可能是本地币种，
        # 交给 _extract_price 的币种过滤把关）
        price = ""
        mp = re.search(r'class="a-price".{0,300}?class="a-offscreen">\s*([^<]+?)\s*<',
                       seg, re.S)
        if mp:
            price = _html.unescape(mp.group(1)).strip()
        # 评分/评论数（搜索卡普遍带；容错正则，卡上没有就空着）
        rating = ""
        mr = re.search(r'([\d.]+)\s*out of 5', seg, re.I)
        if mr:
            rating = mr.group(1)
        count = ""
        mc = re.search(r'([\d,]+)\s*(?:global\s+)?ratings', seg, re.I)
        if mc:
            count = mc.group(1)
        esc = lambda s: _html.escape(s, quote=True)
        parts = ["<html><head><title>", esc(title), " : Amazon.com</title>",
                 '<meta property="og:title" content="', esc(title), '">',
                 '<meta property="og:image" content="', esc(img), '">',
                 '</head><body><span id="productTitle">', esc(title), "</span>"]
        if img:
            parts += ['<img id="landingImage" src="', esc(img), '">']
        if price:
            parts += ['<span class="a-price"><span class="a-offscreen">',
                      esc(price), "</span></span>"]
        # 评分标记：_extract_ratings 读这两个 id，评分行直连也能显示
        if rating:
            parts += ['<span id="acrPopover"><span class="a-icon-alt">',
                      esc(rating), " out of 5 stars</span></span>"]
        if count:
            parts += ['<span id="acrCustomerReviewText">', esc(count),
                      " ratings</span>"]
        parts.append("</body></html>")
        return "".join(parts)
    return ""


# v2.12.35：会话预热标记（每进程只暖一次；Cookie 持久化到磁盘，跨启动仍有效）
_WARM_FLAG = {"done": False}


def _warm_up_session(timeout: float) -> None:
    """模拟真人"先逛首页再进商品页"：被拦后访问一次亚马逊首页领会话 Cookie。

    抓取内核用持久化 Cookie 存储（WKWebsiteDataStore.defaultDataStore），
    但干净会话直奔 dp 页容易被风控甩拦截页。先逛首页让亚马逊下发正常
    会话 Cookie（session-id 等），随后 dp 重试的拦截率明显下降；Cookie
    落盘持久化，之后每次抓取都带着，越用越像"熟客"。
    """
    if _WARM_FLAG["done"]:
        return
    _WARM_FLAG["done"] = True
    try:
        h = webview_fetch("https://www.amazon.com/", min(8.0, max(5.0, timeout)))
        if h:
            print("[抓取] 会话预热完成：首页 Cookie 已入持久存储", flush=True)
    except Exception:
        pass


def _webview_fetch_product_page(url_or_asin: str, timeout: float,
                                deadline: float | None = None):
    """真实内核抓 dp 页。返回 (html, engine)；引擎失败返回 ("", "")。

    流程：dp 页 → 被拦则首页预热+重试 dp → 搜索自愈 → 搜索卡直接合成数据
    → 卡片拿不到才开第三页 dp。
    v2.12.36：卡片合成提前（dp 连续被拦时不再开第三页）；每阶段检查用户
    取消（取消一次整条链立刻停）；每阶段耗时写 app.log。
    v2.12.33：deadline 总预算——每页实际超时取 min(timeout, 剩余预算)，
    剩余不足 8 秒就不再自愈，杜绝"一次查询跑几分钟"。
    """
    asin = extract_asin(url_or_asin)
    m = re.search(r"(?:www\.|smile\.)?amazon\.([a-z]{2,3}(?:\.[a-z]{2})?)",
                  url_or_asin, re.I)
    tld = m.group(1).lower() if m else "com"

    def _left() -> float:
        if deadline is None:
            return timeout
        return max(0.0, deadline - time.monotonic())

    def _human_pause(lo: float = 1.2, hi: float = 2.6):
        """v2.12.40 真人节奏：抓取链各阶段之间随机停顿。

        零间隔连发是机器人最显眼的特征，也是触发限流的主因；
        停顿同时给限流一个冷却窗口。取消或预算不足（<15s）时跳过。
        """
        if fetch_cancelled() or _left() < 15.0:
            return
        time.sleep(random.uniform(lo, hi))

    # 语言由 webview_fetcher 里的 AppleLanguages 偏好控制（en-US），
    # Amazon 会按中国 IP 强制下发中文页，URL 参数压不住，必须从偏好层解决
    from .applog import setup_logger
    log = setup_logger()
    target = f"https://www.amazon.{tld}/dp/{asin}"
    t_dp = time.monotonic()
    html = webview_fetch(target, min(timeout, max(5.0, _left())))
    if fetch_cancelled():
        log.info("抓取被用户取消（dp 阶段）")
        return "", ""
    if html and not is_bot_or_invalid(html):
        return html, "webview"
    blocked_t = time.monotonic() - t_dp
    if html:
        _FETCH_DIAG["dog"] = True   # dp 页被拦/404 狗页，记入诊断
        log.info("dp 页被拦（耗时 %.1fs）→ 首页预热+重试", blocked_t)

    # v2.12.35：先逛首页领会话 Cookie（假真人预热，每进程一次），
    # 再带 Cookie 重试 dp——重试成功率显著高于裸重试
    if _left() >= 12.0:
        _human_pause(1.2, 2.4)      # 真人节奏：dp 被拦后像人一样歇口气再动
        _warm_up_session(min(timeout, max(5.0, _left())))
        t_retry = time.monotonic()
        html = webview_fetch(target, min(timeout, max(5.0, _left())))
        if fetch_cancelled():
            log.info("抓取被用户取消（dp 重试阶段）")
            return "", ""
        retry_t = time.monotonic() - t_retry
        if html and not is_bot_or_invalid(html):
            log.info("预热后 dp 重试成功（耗时 %.1fs）", retry_t)
            return html, "webview"
        log.info("dp 重试仍被拦（耗时 %.1fs）→ 搜索自愈", retry_t)

    # ASIN 失效自愈 + 直连被拦兜底：用 URL 里的商品名 slug 搜索
    slug = _extract_slug_words(url_or_asin)
    if slug and _left() >= 8.0:
        _human_pause(1.5, 3.0)      # 真人节奏：换搜索页前像人一样翻一下
        t_search = time.monotonic()
        search_html = webview_fetch(
            f"https://www.amazon.{tld}/s?k=" + requests.utils.quote(slug),
            min(timeout, max(5.0, _left())))
        if fetch_cancelled():
            log.info("抓取被用户取消（搜索阶段）")
            return "", ""
        real_asin = _pick_asin_from_search(search_html, slug)
        if real_asin:
            # v2.12.36：搜索卡合成 = 保底数据（标题/图/价格，秒出）
            card = _synthetic_card_html(search_html, real_asin)
            if card and _left() >= 10.0:
                # 弊端缓解：仍试一次详情页——预热攒的 Cookie 可能已让它放行；
                # 放行 = 全量数据（尺寸/重量/评价），仍被拦才落卡片（只亏 3~5s）
                _human_pause(1.2, 2.4)   # 真人节奏：搜索结果点进详情的动作间隔
                html = webview_fetch(
                    f"https://www.amazon.{tld}/dp/{real_asin}",
                    min(timeout, max(5.0, _left())))
                if fetch_cancelled():
                    log.info("抓取被用户取消（详情页争取阶段）")
                    return "", ""
                if html and not is_bot_or_invalid(html):
                    log.info("搜索卡保底就绪，详情页争取成功 → 全量数据")
                    return html, "webview"
            if card:
                # v2.12.40（用户指定"不能离线模式，一定要读取到的"）：
                # 搜索卡保底撤销——不落降级数据（尺寸/重量/介绍会缺）。
                # 详情页被拦就抛错，交给外层静默重试链（30s→60s→90s）
                # 继续读到全量数据为止。
                _FETCH_DIAG["card"] = True
                log.info("详情页仍被拦 → 不落搜索卡（要求全量数据），外层静默重试")
            # 卡片拿不到（搜索页结构异常，罕见）→ 最后再试一次 dp
            if _left() >= 5.0:
                _human_pause(1.2, 2.4)
                html = webview_fetch(
                    f"https://www.amazon.{tld}/dp/{real_asin}",
                    min(timeout, max(5.0, _left())))
                if fetch_cancelled():
                    log.info("抓取被用户取消（dp 兜底阶段）")
                    return "", ""
                if html and not is_bot_or_invalid(html):
                    return html, "webview"
    # v2.12.40：走到这里 = 详情页所有自愈手段都被拦。明确抛反爬错误，
    # 交给 worker 外层静默重试链（30s→60s→90s），不落降级数据
    log.info("详情页全链路被拦 → 抛反爬错误，外层静默重试接手")
    raise RuntimeError(
        "Amazon 反爬拦截（详情页持续被拦），正在自动重试，请稍候")
    return "", ""


def _ensure_engine_proxy():
    """把 config 里的 Amazon 抓取代理同步给真实内核（每次抓取前调用，幂等）。"""
    try:
        configure_proxy(_config.get_amazon_proxy())
    except Exception:
        pass


def _get_page_html(url_or_asin: str, timeout: float = 10.0,
                   deadline: float | None = None):
    """抓产品页 HTML：真实内核优先，requests 伪装路径后备。返回 (html, engine)。

    v2.12.33：webview 总超时受 deadline 约束（原 max(30, timeout*3)=90s
    会把慢网络下的一次查询拖到几分钟）。
    """
    _ensure_engine_proxy()
    global _LAST_FETCH_END
    # v2.12.40 真人节奏：距上次页面加载不足 2.5 秒先补足间隔——机器人特征是
    # 连续粘贴链接时"秒接秒抓"零间隔连发，这是触发限流的主因；预算充裕才停
    gap = time.monotonic() - _LAST_FETCH_END
    if gap < 2.5 and (deadline is None or deadline - time.monotonic() > 30):
        time.sleep(2.5 - gap)
    if webview_available():
        wv_timeout = min(max(30.0, timeout * 3), 45.0)
        if deadline is not None:
            wv_timeout = min(wv_timeout, max(5.0, deadline - time.monotonic()))
        try:
            html, engine = _webview_fetch_product_page(url_or_asin, timeout=wv_timeout,
                                                       deadline=deadline)
            if html:
                return html, engine
        finally:
            _LAST_FETCH_END = time.monotonic()
    soup, html = _fetch_page(url_or_asin, timeout)  # 旧 requests 路径兜底
    return html, "requests"


def _extract_title(soup) -> str:
    """从页面里识别产品标题（多层兜底 + 反爬假标题识别）。

    v2.12.28 修复"标题只抓到第一段"：
    - #productTitle 可能被变体 JS 改写成短标题，或精简页只渲染一部分；
    - og:title 是 Amazon 官方"品牌+品名"短版（不含卖点尾巴）；
    - ld+json (Product schema) 的 name 几乎总是完整标题（服务端渲染，不受
      页面 JS/精简版影响）；
    - <title> 标签也是完整标题（"完整标题 : 品类 : Amazon.com"格式）。
    策略：productTitle / og:title / ld+json name 三个候选都取、取最长的；
    都失败时 <title> 兜底（取第一个 " : " 分段）。
    """
    candidates: list[str] = []

    el = soup.select_one("#productTitle")
    if el:
        candidates.append(el.get_text(strip=True))

    og = soup.find("meta", attrs={"property": "og:title"})
    if og and og.get("content"):
        candidates.append(og["content"].strip())

    # ld+json Product schema 的 name（完整标题，最可靠的兜底来源）
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or script.get_text() or "")
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for d in items:
            if isinstance(d, dict) and d.get("@type") in ("Product", "ItemList") \
                    and isinstance(d.get("name"), str):
                candidates.append(d["name"].strip())

    # 反爬假标题过滤（Amazon.com / Spend less. Smile more.）
    candidates = [c for c in candidates if c and not (
        re.match(r"^Amazon\.com(\s*[\.\-:].*)?$", c, re.I)
        or "spend less" in c.lower())]

    # v2.12.34：<title> 提升为正式候选。精简版页面（直连被拦后自愈拿到的）
    # og:title/productTitle 都只剩短标题，但 <title> 常保留完整标题
    # （"完整标题 : 品类 : Amazon.com"），参与"取最长"竞争。
    if soup.title:
        raw = soup.title.get_text(strip=True)
        # v2.12.37：<title> 尾巴有 "– Amazon.com"（短横线分隔）变体，一并剥离
        raw = re.sub(r"\s*[–—-]\s*Amazon\.com\s*$", "", raw, flags=re.I)
        seg = re.split(r"\s+:\s+", raw)[0].strip()
        low = seg.lower()
        if len(seg) >= 15 and "not found" not in low and "error" not in low \
                and " unavailable" not in low:
            candidates.append(seg)

    title = max(candidates, key=len) if candidates else ""
    if title:
        print(f"[title] len={len(title)} candidates={[len(c) for c in candidates]}",
              flush=True)

    if not title and soup.title and soup.title.string:
        # <title> 格式："完整标题 : 品类 : Amazon.com" —— 取第一个 " : " 分段
        raw = soup.title.string.strip()
        seg = re.split(r"\s+:\s+", raw)[0].strip()
        low = seg.lower()
        if len(seg) >= 10 and "not found" not in low and "error" not in low:
            title = seg

    return title


# 介绍文本里常见的噪声片段（不是产品内容，别喂给大模型）
_INFO_NOISE_RE = re.compile(
    r"(see more|show less|see less|share\s*v?\w*|add to (cart|list)|"
    r"report an issue|translated by)",
    re.I,
)
# 喂给大模型的介绍上限（v2.12.22：要带差评/重量/组件/变体，1200 会把末尾差评截断，提到 2600）
_INFO_MAX_CHARS = 2600


_DIMS_TEXT_RE = re.compile(
    r'(\d+(?:\.\d+)?)\s*(?:x|×)\s*(\d+(?:\.\d+)?)\s*(?:x|×)\s*(\d+(?:\.\d+)?)'
    r'\s*(英寸|inches|in\b|centimeters|cm\b|毫米|mm\b|inch|″|"|\'\')',
    re.I)


# 真正表示三围/包装尺寸的字段名关键词；只认这些，别把规格当尺寸
_DIMS_KEYS_RE = re.compile(
    r"(product\s+dimensions?|item\s+dimensions?|package\s+dimensions?|"
    r"product\s+size|商品尺寸|产品尺寸|包装尺寸|外包装尺寸|尺寸)",
    re.I)
# 这些是规格/单维字段，绝不能当三围
_DIMS_EXCLUDE_RE = re.compile(
    r"^(size|item\s+size|item\s+width|item\s+length|item\s+height|"
    r"item\s+package\s+quantity|number\s+of\s+items|型号|规格)$",
    re.I)


def _extract_dimensions(soup, html: str = "") -> str:
    """抓详情页真正的三围字段（Product/Package Dimensions），返回如 16.93 x 4.33 x 4.33 英寸。

    v2.12.21：严格收紧。旧逻辑把 'Size 1 Inch' / 'Item Width 1 inches'
    这类单维规格当三围，UI 转换后显示误导性的 '2.5 厘米'。现在：
    ① 表格/detailBullets 键值行：键必须含真正尺寸词且不在排除表；
    ② 值必须是三段 'x' 数字，或键明确是 Dimensions 且值为单段也接受（极少）；
    ③ 整页兜底只扫三段 x 英寸/厘米，避免误抓单维规格。
    没有真实三围就返回空串 —— 不显示比显示错的好。
    """
    def _valid(key: str, val: str) -> bool:
        # v2.12.37：剥离亚马逊键值里混入的方向标记（‎ ‏），否则正则匹配不上
        key = (key or "").replace("\u200e", "").replace("\u200f", " ")
        val = (val or "").replace("\u200e", "").replace("\u200f", " ")
        k = key.strip()
        v = val.strip()
        if not v:
            return False
        # 数量类字段永不当作尺寸（哪怕值碰巧是三段数字）
        if re.search(r"quantity|number of items|件数", k, re.I):
            return False
        # v2.12.38：值本身就是标准三段（数字 x 数字 x 数字 + 单位）时，
        # 只要不是"数量"类字段就认——有些商品把三围写在 Size/规格 键下
        if _DIMS_TEXT_RE.search(v):
            return True
        if _DIMS_EXCLUDE_RE.match(k):
            return False
        if not _DIMS_KEYS_RE.search(k) and not _DIMS_TEXT_RE.search(v):
            return False
        # Product/Package Dimensions 明确字段：值哪怕是单段也认（比如 '8 x 6 in' 两段）
        if _DIMS_KEYS_RE.search(k) and "dimension" in k.lower():
            return bool(re.search(r"\d", v))
        # 其他字段（如中文"尺寸"）必须出现三段 x
        return bool(_DIMS_TEXT_RE.search(v))

    # ① 全部表格键值行
    try:
        for table in soup.find_all("table"):
            for tr in table.select("tr"):
                cells = tr.find_all(["th", "td"])
                if len(cells) < 2:
                    continue
                key = cells[0].get_text(" ", strip=True)
                val = cells[1].get_text(" ", strip=True)
                if _valid(key, val):
                    return val
    except Exception:
        pass
    # ② detail bullets / 新版「测量」区
    try:
        for li in soup.select("#detailBullets_feature_div li"):
            txt = li.get_text(" ", strip=True)
            txt = txt.replace("\u200e", "").replace("\u200f", " ")
            m = re.search(r"^(.+?)\s*[:：]\s*(.+)$", txt)
            if m and _valid(m.group(1), m.group(2)):
                return m.group(2).strip()
            # v2.12.37：无冒号变体（"Item Dimensions LxWxH 3.5 x 2.2 x 1.1 in"）
            if "dimension" in txt.lower() or "尺寸" in txt:
                m2 = _DIMS_TEXT_RE.search(txt)
                if m2:
                    return m2.group(0).strip()
        for div in soup.select('[class*="detailBullets"], [id*="productDetails"]'):
            txt = div.get_text(" ", strip=True)
            txt = txt.replace("\u200e", "").replace("\u200f", " ")
            if len(txt) < 400:
                m = _DIMS_TEXT_RE.search(txt)
                if m:
                    return m.group(0).strip()
    except Exception:
        pass
    # ③ 整页兜底：只认三段 x 英寸/厘米（不会误抓单维 Size 1 Inch）
    if html:
        m = _DIMS_TEXT_RE.search(html)
        if m:
            return m.group(0).strip()
        # v2.12.38：页面内嵌 JSON 兜底（"dimensions": "3.5 x 2.2 x 1.1 in"）
        for m in re.finditer(r'"[^"]*[Dd]imensions[^"]*"\s*:\s*"([^"]{4,80})"', html):
            v = m.group(1)
            if _DIMS_TEXT_RE.search(v):
                return v.strip()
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

    v2.12.10：真实内核优先（反爬免疫）；requests 仅作后备。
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

    def _pick(html: str) -> str:
        m1 = _SEARCH_IMG_RE.search(html)
        url = ""
        if m1:
            url = m1.group(1)
        else:
            for cand in _PRODUCT_IMG_RE.findall(html):
                # 滤掉图标/占位图（透明像素、加载圈、播放键）
                if any(x in cand for x in ("transparent-pixel", "play-icon",
                                           "loading", "sprite", "nav-", "gray-pixel")):
                    continue
                url = cand
                break
        if not url:
            return ""
        # 高清化：._AC_UY218_ 之类规格统一替换成 ._AC_SL1500_
        return re.sub(r"\._AC_[A-Z0-9]+_\.", "._AC_SL1500_.", url)

    # 真实内核路径（英文页由代理出口决定：中国出口 Amazon 强制中文）
    if webview_available():
        _ensure_engine_proxy()
        html = webview_fetch(
            f"https://www.amazon.{tld}/s?k=" + requests.utils.quote(title.strip()),
            max(30.0, timeout * 3))
        if html and not is_bot_or_invalid(html):
            return _pick(html)

    # requests 后备
    sess = _get_session()
    try:
        p = _config.get_amazon_proxy()
    except Exception:
        p = ""
    if p and not (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
                  or os.environ.get("http_proxy") or os.environ.get("HTTP_PROXY")):
        sess.proxies.update({"http": p, "https": p})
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
        return _pick(r.text)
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


def _num_price(t: str) -> str:
    """从价格文本里抽出第一个数字（去掉千分位逗号），如 '$1,299.99' → '1299.99'。"""
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)", str(t or ""))
    return m.group(1).replace(",", "") if m else ""


def _extract_buybox_price(soup, html: str = "") -> str:
    """v2.12.42：从 Amazon 新版权威隐藏结构取『当前选中变体』买盒价。

    Amazon 详情页在 twister 容器旁放置隐藏 div：
      <div class="a-section aok-hidden twister-plus-buying-options-price-data">
        {"desktop_buybox_group_1":[{"displayPrice":"$19.99","priceAmount":19.99,
          "currencySymbol":"$",
          "offerListingId":"...","buyingOptionType":"NEW"}]}
      </div>
    该结构对应当前选中变体，不会混入「Customers also viewed」广告位价格。
    实测 2026-12-17 存储页 priceAmount 共 22 处，仅此处是商品真实价
    （其余是广告推荐位 18.69 / 35.98 / 14.24 等），旧版全页首个
    priceAmount 兜底会取错。
    """
    try:
        for div in soup.find_all(
                "div", class_=re.compile(r"twister-plus-buying-options-price-data", re.I)):
            raw = div.get_text(strip=True)
            if not raw:
                continue
            obj = None
            try:
                obj = json.loads(raw)
            except Exception:
                m = re.search(r"\{.*\}", raw, re.S)
                if m:
                    try:
                        obj = json.loads(m.group(0))
                    except Exception:
                        pass
            if not isinstance(obj, dict):
                continue
            for key in ("desktop_buybox_group_1", "desktop_buybox_group_0",
                        "desktop_buybox_group"):
                entries = obj.get(key)
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    sym = str(entry.get("currencySymbol") or "").strip()
                    if sym and sym != "$":
                        continue  # 非美元价，不给误导数字
                    amt = entry.get("priceAmount")
                    if amt not in (None, ""):
                        v = _num_price(str(amt))
                        if v:
                            return v
                    disp = str(entry.get("displayPrice") or "")
                    if "$" in disp:
                        v = _num_price(disp)
                        if v:
                            return v
    except Exception:
        pass
    # HTML 被截断/类名变化时正则兜底（仍限定在该隐藏结构附近）
    try:
        m = re.search(
            r"twister-plus-buying-options-price-data[^>]*>\s*(\{.*?\})\s*</div>",
            html, re.I | re.S)
        if m:
            obj = json.loads(m.group(1))
            for entries in (obj or {}).values():
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    if str(entry.get("currencySymbol") or "").strip() not in ("", "$"):
                        continue
                    v = _num_price(str(entry.get("priceAmount") or entry.get("displayPrice") or ""))
                    if v:
                        return v
    except Exception:
        pass
    return ""


def _extract_variant_price(soup, html: str = "", asin: str = "") -> str:
    """v2.12.21：从 inline twister JSON 取『当前选中规格』对应的价格。

    Amazon 多变体页的买盒价 .a-price .a-offscreen 抓到的常是推荐 offer
    （B0HG1BQV8P 抓到 8.99），不是当前规格价格（10→19.99 / 20→27.99）。
    真实变体价藏在 a-state 脚本里：
      sortedDimValuesForAllDims[维度][].dimensionValueState = SELECTED
      → slots[].displayData.priceWithoutCurrencySymbol

    SELECTED 优先；若页面无 SELECTED 标记，用链接 ASIN 匹配 defaultAsin。
    """
    if not html:
        return ""

    def _scan(node):
        """递归找 SELECTED 的 priceWithoutCurrencySymbol，或 defaultAsin 匹配的项。"""
        if isinstance(node, dict):
            state = str(node.get("dimensionValueState") or "").upper()
            default_asin = str(node.get("defaultAsin") or "").upper()
            price = ""
            for slot in node.get("slots") or []:
                if not isinstance(slot, dict):
                    continue
                data = slot.get("displayData") or {}
                if isinstance(data, dict):
                    p = data.get("priceWithoutCurrencySymbol")
                    if p:
                        price = _num_price(p)
                        break
            if price and (state == "SELECTED" or (asin and default_asin == asin.upper())):
                return price
            for child in node.values():
                found = _scan(child)
                if found:
                    return found
        elif isinstance(node, list):
            for child in node:
                found = _scan(child)
                if found:
                    return found
        return ""

    # ① <script type="a-state"> 的 data-a-state JSON（结构最可靠）
    try:
        for script in soup.find_all("script", type="a-state"):
            raw = (script.string or script.get_text() or "").strip()
            if not raw:
                continue
            # a-state 内容有时是 HTML 转义后的 JSON（&quot;），先反转义
            if "&quot;" in raw or "&#34;" in raw:
                import html as _html
                raw = _html.unescape(raw)
            try:
                data = json.loads(raw)
            except Exception:
                continue
            found = _scan(data)
            if found:
                return found
    except Exception:
        pass

    # ② 整页正则：抓 SELECTED 变体块里的价格（a-state 被 HTML 转义时的兜底）
    # v2.12.42：旧写法 .{0,800}? 会跨越变体边界，把『下一个变体』的价格
    # 当成 SELECTED 变体的价（用户反馈价格不对的根因之一）。现在按
    # defaultAsin / dimensionValueState 截断，只在同一个变体块内找价。
    try:
        for sel in re.finditer(
                r"dimensionValueState\s*:\s*[\"']SELECTED[\"']", html, re.I):
            block = html[sel.end():sel.end() + 800]
            boundary = re.search(
                r"dimensionValueState\s*:|defaultAsin\s*:", block, re.I)
            if boundary:
                block = block[:boundary.start()]
            pm = re.search(
                r"priceWithoutCurrencySymbol\s*:\s*[\"']([^\"']+)[\"']", block, re.I)
            if pm:
                v = _num_price(pm.group(1))
                if v:
                    return v
    except Exception:
        pass
    return ""


def _extract_price(soup, html: str = "", asin: str = "") -> str:
    """抓详情页标价；v2.12.21 只返回数字本身（如 29.99），不带 $/¥/人民币换算。

    优先级：当前规格变体价（twister JSON）→ 买盒价格选择器 → 页面 JSON。
    """
    def _num(t: str) -> str:
        return _num_price(t)

    # v2.12.42：新版隐藏 twister 买盒结构最权威（当前选中变体专属）
    buybox = _extract_buybox_price(soup, html)
    if buybox:
        return buybox

    variant = _extract_variant_price(soup, html, asin)
    if variant:
        return variant

    for sel in (
        "#corePrice_feature_div .a-offscreen",       # 主买盒价格（最普遍）
        "#apex_desktop .a-price .a-offscreen",
        "#corePriceDisplay_desktop_feature_div .a-offscreen",
        "#priceblock_ourprice",                       # 旧版
        "#price_inside_buybox",
        "#newBuyBoxPrice",
        "#buyNewSection .a-offscreen",
        "span.a-price .a-offscreen",                  # 通用兜底
    ):
        try:
            el = soup.select_one(sel)
        except Exception:
            el = None
        if el:
            txt = el.get_text(strip=True)
            # 非美元标价（如 CNY/¥）不是用户要的美元价，宁可不显示也别给错数字
            if re.search(r"CNY|¥|￥", txt, re.I):
                continue
            v = _num(txt)
            if v:
                return v
    if html:
        cur = re.search(r'"currencySymbol"\s*:\s*"([^"]+)"', html)
        symbol = cur.group(1) if cur else ""
        if symbol and symbol != "$":
            return ""  # 页面仍是本地币种 → 不给误导性数字
        # 页面内嵌 JSON：displayAmount 带 currency 前缀（最准）
        m = re.search(r'"displayAmount"\s*:\s*"([^"]*?\d[^"]*?)"', html)
        if m:
            return _num(m.group(1))
        # v2.12.42：不能全页抓首个 priceAmount——实测广告推荐位也有该字段，
        # 顺序靠前时会把广告价当商品价。必须带 USD 符号上下文才采信。
        m = re.search(
            r'"priceAmount"\s*:\s*([\d.]+)\s*,\s*"currencySymbol"\s*:\s*"\$"', html)
        if m:
            return _num(m.group(1))
    return ""


# ---------------------------------------------------------------- v2.12.22 ----
# 用户要求：产品重量、ASIN、客户评价（含组件）、变体数量都要读出来。
# 重量/组件/变体/评分都在详情页 HTML 里（无需额外请求）；评论正文在独立评论页。

# 重量字段：Item Weight / Product Weight / 商品重量
_WEIGHT_KEYS_RE = re.compile(r"(item\s+weight|product\s+weight|商品重量|产品重量|重量)", re.I)
# 组件/包装清单字段
_COMPONENTS_KEYS_RE = re.compile(
    r"(included\s+components?|what'?s\s+in\s+the\s+box|components?|"
    r"included\s+items?|包装清单|包含组件|所含部件)", re.I)


def _kv_from_tables(soup, key_re) -> str:
    """遍历所有详情页表格 / detailBullets 的键值行，命中键正则返回值。"""
    try:
        for table in soup.find_all("table"):
            for tr in table.select("tr"):
                cells = tr.find_all(["th", "td"])
                if len(cells) < 2:
                    continue
                key = cells[0].get_text(" ", strip=True)
                val = cells[1].get_text(" ", strip=True)
                if val and key_re.search(key):
                    return val
    except Exception:
        pass
    try:
        for li in soup.select("#detailBullets_feature_div li, .a-list-item"):
            txt = li.get_text(" ", strip=True)
            m = re.match(r"^(.{2,40}?)\s*[:：]\s*(.+)$", txt)
            if m and key_re.search(m.group(1)) and m.group(2).strip():
                return m.group(2).strip()
    except Exception:
        pass
    return ""


def _extract_weight(soup) -> str:
    """产品重量：如 12.3 ounces / 350 g。只取详情页明确标注。"""
    return _kv_from_tables(soup, _WEIGHT_KEYS_RE)


def _extract_components(soup) -> str:
    """包含组件/包装清单：如 10 x Alligator Clips。只取详情页明确标注。"""
    return _kv_from_tables(soup, _COMPONENTS_KEYS_RE)


def _extract_variants(soup, html: str = "") -> dict:
    """从 twister JSON 取变体维度与规格列表。

    返回 {"dim": "商品包装数量/Item Package Quantity", "values": ["1","4","8","16","2"],
           "count": 5}；无变体返回空 dict。
    """
    if not html:
        return {}
    result: dict = {}
    try:
        for script in soup.find_all("script", type="a-state"):
            raw = (script.string or script.get_text() or "").strip()
            if not raw:
                continue
            if "&quot;" in raw or "&#34;" in raw:
                import html as _html
                raw = _html.unescape(raw)
            try:
                data = json.loads(raw)
            except Exception:
                continue
            js = json.dumps(data, ensure_ascii=False)
            if "sortedDimValuesForAllDims" not in js:
                continue
            dims = (data.get("sortedDimValuesForAllDims") or {}) if isinstance(data, dict) else {}
            labels = (data.get("variationDisplayLabels") or {}) if isinstance(data, dict) else {}
            if not dims or not isinstance(dims, dict):
                continue
            # v2.12.42：按业务优先级选主变体维度——颜色/尺寸/款式优先，
            # 纯数量维度（1/2/4 件）靠后。旧代码取第一个有值维度就 break，
            # 件数维度排在颜色前时被误选中 → 界面显示「3 种：1、2、4」而
            # 真实变体是颜色 4 种，用户看不懂。
            _DIM_PRI = {
                "color_name": 0, "color": 0, "colour_name": 0,
                "style_name": 1, "style": 1,
                "size_name": 2, "size": 2,
                "pattern_name": 3, "model_name": 3, "material": 3,
                "package_size_name": 8, "count": 9, "number_of_items": 9,
            }
            _DIM_ZH = {
                "color_name": "颜色", "color": "颜色", "colour_name": "颜色",
                "size_name": "尺寸", "size": "尺寸",
                "style_name": "款式", "style": "款式",
                "pattern_name": "图案", "model_name": "型号",
                "material": "材质", "package_size_name": "包装规格",
                "count": "数量", "number_of_items": "数量",
            }
            candidates = []  # (优先级, dim_key, dim_label, vals, items)
            for dim_key, items in dims.items():
                if not isinstance(items, list):
                    continue
                vals = []
                for it in items:
                    if isinstance(it, dict):
                        v = str(it.get("dimensionValueDisplayText") or "").strip()
                        if v:
                            vals.append(v)
                if not vals:
                    continue
                raw_label = str(labels.get(dim_key) or dim_key).strip()
                dim_label = _DIM_ZH.get(raw_label.lower(), raw_label)
                pri = _DIM_PRI.get(str(dim_key).lower(),
                                   _DIM_PRI.get(raw_label.lower(), 5))
                candidates.append((pri, str(dim_key), dim_label, vals, items))
            if candidates:
                candidates.sort(key=lambda x: x[0])
                _, _, dim_label, vals, main_items = candidates[0]
                # v2.12.42：逐变体明细（名称/ASIN/价格/缩略图）——用户要求说清
                # 「有几个变体、每个变体是什么、什么价」，不再只给一句摘要。
                details = []
                for it in main_items:
                    if not isinstance(it, dict):
                        continue
                    name = str(it.get("dimensionValueDisplayText") or "").strip()
                    if not name:
                        continue
                    price = ""
                    for sl in (it.get("slots") or []):
                        if not isinstance(sl, dict):
                            continue
                        dd = sl.get("displayData") or {}
                        if not isinstance(dd, dict):
                            continue
                        # v2.12.42：统一抽成纯数字，避免 '$19.99' 再被 UI 拼成 '$$19.99'
                        for pkey in ("priceWithoutCurrencySymbol", "priceAmount"):
                            raw_p = dd.get(pkey)
                            if raw_p:
                                pv = _num_price(str(raw_p))
                                if pv:
                                    price = pv
                                    break
                        if price:
                            break
                    img = ""
                    ia = it.get("imageAttribute") or {}
                    if isinstance(ia, dict):
                        img = str(ia.get("url") or "").strip()
                    details.append({
                        "name": name,
                        "asin": str(it.get("defaultAsin") or "").strip(),
                        "price": price,
                        "image": img,
                    })
                result = {"dim": dim_label, "values": vals,
                          "count": len(vals), "items": details}
            if result:
                break
    except Exception:
        pass
    # 兜底：正则扫 dimensionValueDisplayText（a-state 被转义时）
    if not result:
        try:
            vals = re.findall(r'dimensionValueDisplayText\s*:\s*"([^"]+)"', html)
            vals = [v.strip() for v in vals if v.strip()]
            if vals:
                # v2.12.42：兜底也尽量带出维度名（如 color_name → 颜色）
                dm = re.search(r'"(color_name|size_name|style_name|pattern_name|model_name)"\s*:', html)
                dkey = dm.group(1) if dm else ""
                dim_zh = {"color_name": "颜色", "size_name": "尺寸", "style_name": "款式",
                          "pattern_name": "图案", "model_name": "型号"}.get(dkey, "变体规格")
                result = {"dim": dim_zh, "values": vals[:20], "count": len(vals[:20]),
                          "items": [{"name": v, "asin": "", "price": "", "image": ""}
                                    for v in vals[:20]]}
        except Exception:
            pass
    return result


def _extract_ratings(soup) -> dict:
    """详情页评分分布：平均星级 + 评论总数 + 各星级百分比。"""
    out: dict = {"avg": "", "count": "", "histogram": {}}
    try:
        el = soup.select_one("#acrPopover [data-hook=average-star-rating] .a-icon-alt, "
                             "#acrPopover .a-icon-alt")
        if el:
            m = re.search(r"([\d.]+)\s*out of 5", el.get_text(" ", strip=True), re.I)
            if m:
                out["avg"] = m.group(1)
        el = soup.select_one("#acrCustomerReviewText")
        if el:
            m = re.search(r"([\d,]+)", el.get_text(" ", strip=True))
            if m:
                out["count"] = m.group(1).replace(",", "")
    except Exception:
        pass
    return out


def _review_star(text: str) -> str:
    m = re.search(r"([\d.]+)\s*out of 5", str(text or ""), re.I)
    return m.group(1) if m else ""


_REVIEW_HTML_SKIP = re.compile(r"read more|see more|top reviews|filter by|recent", re.I)


def _parse_reviews_html(html: str) -> dict:
    """解析评论页 HTML：每条评论的星级/标题/正文/日期 + 差评(1-3星)列表。"""
    out: dict = {"reviews": [], "negative": [], "positive": []}
    if not html or len(html) < 2000:
        return out
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        return out
    for div in soup.select('[data-hook="review"]'):
        try:
            star_el = div.select_one('[data-hook="review-star-rating"] .a-icon-alt, '
                                     '[data-hook="cmps-review-star-rating"] .a-icon-alt, '
                                     '.a-icon-alt')
            stars = _review_star(star_el.get_text(" ", strip=True)) if star_el else ""
            title_el = div.select_one('[data-hook="review-title"]')
            title = title_el.get_text(" ", strip=True) if title_el else ""
            body_el = div.select_one('[data-hook="review-body"]')
            body = body_el.get_text(" ", strip=True) if body_el else ""
            date_el = div.select_one('[data-hook="review-date"]')
            date = date_el.get_text(" ", strip=True) if date_el else ""
            body = re.sub(r"\s+", " ", body).strip()
            if not body or _REVIEW_HTML_SKIP.fullmatch(body):
                continue
            item = {"stars": stars, "title": title, "body": body[:500], "date": date}
            try:
                score = float(stars)
            except (TypeError, ValueError):
                score = 0.0
            if score and score <= 3:
                out["negative"].append(item)
            elif score >= 4:
                out["positive"].append(item)
            out["reviews"].append(item)
        except Exception:
            continue
    return out


def fetch_reviews(asin: str, timeout: float = 30.0) -> dict:
    """抓评论页正文（登录态内核）。失败静默返回空结构，绝不拖垮主流程。

    Amazon 评论正文不在详情页（只有评分分布），需单独抓 product-reviews 页。
    用户已登录 Amazon → WKWebView 复用登录 cookie 能抓到；抓不到就只显示评分分布。
    """
    if not (asin or "").strip():
        return {"reviews": [], "negative": [], "positive": []}
    url = (f"https://www.amazon.com/product-reviews/{asin}/"
           "?sortBy=recent&reviewerType=all_reviews")
    try:
        _ensure_engine_proxy()
        if webview_available():
            html = webview_fetch(url, max(30.0, timeout))
            if html and not is_bot_or_invalid(html):
                return _parse_reviews_html(html)
    except Exception:
        pass
    return {"reviews": [], "negative": [], "positive": []}


# v2.12.32：同商品结果缓存（内存级，TTL 2 小时）。
# LLM 缓存只覆盖翻译；页面抓取（webview 内核 + 可能的自愈搜索）才是耗时大头，
# 同一 ASIN/链接第二次查询直接命中缓存秒出，不再重抓。
_PRODUCT_CACHE: dict[str, tuple[float, tuple, dict]] = {}
_PRODUCT_CACHE_TTL = 2 * 3600          # 2 小时：价格/评分/变体这类数据保持新鲜
_PRODUCT_CACHE_MAX = 200
_PRODUCT_CACHE_LOCK = threading.Lock()

# v2.12.34：本次抓取诊断——dp 页是否撞上狗页/拦截页（用于提示用户配代理）
_FETCH_DIAG = {"dog": False, "card": False}
_LAST_FETCH_END = 0.0   # v2.12.40：上次页面加载完成时刻（全局真人节奏用）


def _product_cache_key(url_or_asin: str, with_reviews: bool) -> str:
    asin = extract_asin(url_or_asin)
    base = asin or str(url_or_asin or "").strip().lower()
    return f"{base}::rev={1 if with_reviews else 0}"


def _is_partial_detail_page(title: str, price: str, dimensions: str,
                            extras: dict | None, info: str) -> bool:
    """v2.12.44：判定「标题抓到、核心详情全缺」的残缺/精简页。

    Amazon 偶尔下发只有标题与首图的半成品页（异步 XHR 未渲染完或软拦精简页）。
    这类页面绝不能当有效详情页缓存，否则用户会反复看到「标题有、价格/重量/
    ASIN/变体/产品介绍全空」。

    判据刻意保守：仅当*多项核心详情同时为空*才判残缺，避免把真正无价/无货
    但 description/评价完整的特殊商品误判为软拦。首图(image_url)不作为判据
    ——残缺页通常仍带首图。
    """
    if not str(title or "").strip():
        return False
    ex = extras or {}
    rt = ex.get("ratings") or {}
    var = ex.get("variants") or {}
    signals = (
        price, dimensions,
        ex.get("weight"), ex.get("components"),
        rt.get("avg"), rt.get("count"), var.get("count"),
        info,
    )
    return not any(str(x or "").strip() for x in signals)


def fetch_product(url_or_asin: str, timeout: float = 10.0,
                  extras_out: dict | None = None,
                  with_reviews: bool = False,
                  _partial_retry: bool = True) -> tuple[str, str, str, str, str]:
    """抓产品标题 + 介绍 + 首图 URL + 产品尺寸 + 标价。

    返回 (title, info, image_url, dimensions, price) —— 保持 5 元组向后兼容。
    info 是拼好的纯文本（可直接塞进 LLM prompt）；抓不到介绍时返回空串。

    v2.12.10：改用真实浏览器内核加载（反爬免疫），requests 仅作后备。
    v2.12.11：新增 price（页面标价）。
    v2.12.22：新增 extras_out（填充 ASIN/重量/组件/变体/评分/评论）与
              with_reviews（是否额外抓评论页）。不传则行为与旧版完全一致。
    v2.12.32：同商品 2 小时内存缓存——命中直接返回（extras_out 用缓存快照回填）。
    v2.12.33：整体 60 秒预算——页面/自愈/评论都在预算内跑，超预算即放弃
              （评论拿不到就空着，不让用户等几分钟）。
    """
    t_start = time.monotonic()
    _FETCH_BUDGET = 60.0
    deadline = t_start + _FETCH_BUDGET
    reset_cancel_flag()   # v2.12.36：新任务清全局取消标志

    def _left() -> float:
        return max(0.0, deadline - time.monotonic())

    key = _product_cache_key(url_or_asin, with_reviews)
    _FETCH_DIAG["dog"] = False
    _FETCH_DIAG["card"] = False
    with _PRODUCT_CACHE_LOCK:
        hit = _PRODUCT_CACHE.get(key)
    if hit and time.time() - hit[0] < _PRODUCT_CACHE_TTL:
        _, cached_result, cached_extras = hit
        if extras_out is not None:
            extras_out.clear()
            extras_out.update(dict(cached_extras))
        return cached_result

    html, engine = _get_page_html(url_or_asin, timeout, deadline=deadline)
    soup = BeautifulSoup(html, "lxml")
    title = _extract_title(soup)
    if not title:
        raise RuntimeError(
            "Amazon 页面未识别到产品标题，建议手动粘贴原标题"
        )
    image_url = _extract_image(soup, html)
    dimensions = _extract_dimensions(soup, html)
    # v2.12.38：自诊断——详情页拿到了但尺寸为空 → 把页面存下来，
    # 下次抓取后可直接精确定位该商品页的尺寸标记写法
    if not dimensions and html and len(html) > 20000 \
            and not _FETCH_DIAG.get("card"):
        try:
            import pathlib as _p
            diag = _p.Path(_config.config_path()).parent / "last_dp.html"
            diag.write_text(html, errors="ignore")
            from .applog import setup_logger
            setup_logger().info("详情页已拿到但尺寸未提取，页面已存 last_dp.html（诊断用）")
        except Exception:
            pass
    asin = extract_asin(url_or_asin)
    price = _extract_price(soup, html, asin)

    # v2.12.22：填充扩展数据（重量/组件/变体/评分来自本页，评论正文需另抓评论页）
    if extras_out is not None:
        try:
            extras_out.update({
                "asin": asin,
                "weight": _extract_weight(soup),
                "components": _extract_components(soup),
                "variants": _extract_variants(soup, html),
                "ratings": _extract_ratings(soup),
            })
            # v2.12.28：规范化商品链接（用户要在界面留着复制）
            m_tld = re.search(r"(?:www\.|smile\.)?amazon\.([a-z]{2,3}(?:\.[a-z]{2})?)",
                              url_or_asin, re.I)
            tld = m_tld.group(1).lower() if m_tld else "com"
            if asin:
                extras_out["url"] = f"https://www.amazon.{tld}/dp/{asin}"
            elif str(url_or_asin).lower().startswith("http"):
                extras_out["url"] = str(url_or_asin).strip()
            # v2.12.36：本次数据来自搜索卡（详情页被拦）→ UI 显示降级说明
            if _FETCH_DIAG.get("card"):
                extras_out["_lite"] = True
        except Exception:
            pass
        if with_reviews and _left() >= 12.0:
            try:
                extras_out["reviews"] = fetch_reviews(asin, timeout=min(timeout, 25.0))
            except Exception:
                extras_out["reviews"] = {"reviews": [], "negative": [], "positive": []}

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

    # v2.12.22：重量/组件/变体/评分/差评也拼进介绍，让 LLM 读懂产品并给改善建议
    if extras_out is not None:
        if extras_out.get("weight"):
            parts.append("· 产品重量: " + str(extras_out["weight"]))
        if extras_out.get("components"):
            parts.append("· 包含组件: " + str(extras_out["components"]))
        var = extras_out.get("variants") or {}
        if var.get("count"):
            parts.append(f"· 变体规格（{var.get('dim', '规格')}）共 {var['count']} 种: "
                         + ", ".join(var.get("values", [])))
        rt = extras_out.get("ratings") or {}
        if rt.get("avg") or rt.get("count"):
            parts.append(f"· 客户评价: 平均 {rt.get('avg', '?')} 星 / {rt.get('count', '?')} 条评价")
        rev = extras_out.get("reviews") or {}
        neg = rev.get("negative") or []
        if neg:
            parts.append("· 差评（1-3星，供改善参考）:")
            for item in neg[:6]:
                star = item.get("stars", "?")
                body = re.sub(r"\s+", " ", item.get("body", ""))[:220]
                parts.append(f"    - [{star}星] {body}")

    info = "\n".join(parts)
    if len(info) > _INFO_MAX_CHARS:
        info = info[:_INFO_MAX_CHARS] + "…"

    # v2.12.44：残缺页保护——标题有但核心详情全缺 = 半成品/精简页。
    # ① 即时重抓一次（大概率是异步区块尚未渲染完，重抓即可拿到完整页）；
    # ② 仍残缺则存档诊断、不写 _PRODUCT_CACHE、抛错交外层自愈重试链，
    #    绝不让「标题有、详情空」的残缺结果被缓存 2 小时反复显示。
    if _is_partial_detail_page(title, price, dimensions, extras_out, info):
        try:
            from .applog import setup_logger
            _log_partial = setup_logger()
        except Exception:
            _log_partial = None
        if _log_partial:
            _log_partial.info("抓取到残缺详情页（仅标题无详情，engine=%s）", engine)
        if _partial_retry:
            return fetch_product(url_or_asin, timeout=timeout,
                                 extras_out=extras_out, with_reviews=with_reviews,
                                 _partial_retry=False)
        try:
            import pathlib as _p
            diag = _p.Path(_config.config_path()).parent / "last_dp.html"
            diag.write_text(html, errors="ignore")
            if _log_partial:
                _log_partial.info("重抓仍残缺，页面已存 last_dp.html（诊断用）")
        except Exception:
            pass
        raise RuntimeError(
            "Amazon 返回精简页（仅标题无详情），正在自动重试，请稍候")

    result = (title, info, image_url, dimensions, price)
    # v2.12.33：抓取耗时落日志（以后"怎么这么久"直接看日志定位环节）
    try:
        from .applog import setup_logger
        setup_logger().info("抓取完成 engine=%s 耗时=%.1fs 标题长度=%d",
                            engine, time.monotonic() - t_start, len(title))
    except Exception:
        pass
    with _PRODUCT_CACHE_LOCK:
        if len(_PRODUCT_CACHE) >= _PRODUCT_CACHE_MAX:
            for old in sorted(_PRODUCT_CACHE)[:len(_PRODUCT_CACHE) - _PRODUCT_CACHE_MAX + 1]:
                _PRODUCT_CACHE.pop(old, None)
        _PRODUCT_CACHE[key] = (time.time(), result,
                               dict(extras_out) if extras_out is not None else {})
    return result


def fetch_title(url_or_asin: str, timeout: float = 10.0) -> str:
    """只抓标题（兼容旧调用）。"""
    title, _, _, _, _ = fetch_product(url_or_asin, timeout)
    return title
