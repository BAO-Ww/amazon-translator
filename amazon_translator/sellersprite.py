"""
卖家精灵关键词数据（v2.12.12 新增，独立模块、非破坏式）

数据源：卖家精灵网页版「关键词挖掘」的 XHR 接口
  POST https://www.sellersprite.com/v3/api/keyword-miner
  body: {"keyword": ..., "market": 1(US), "pageNum": 1, "pageSize": 20,
         "orderBy": 21(相关度), "desc": true, "filterRootWord": 0}

关键结论（2026-12 实测）：
- 接口曾以游客（无 cookie）可用、返回完整字段；随后收紧为**必须登录**
  （未登录 POST 302 → /w/user/login，或返回 {"message":"登陆已失效"}）。
  因此本模块设计为两级路径：
    1) requests 直连（快路）：游客额度有效/有 IP 配额时直接成功；
    2) 真实内核会话路径：webview_eval_on 加载卖家精灵页面（用户在应用内
       登录一次，cookie 落 persistent DataStore），页面上下文里
       fetch(..., credentials:'include') 等价于真人在网页上点查询。
- 网页版 axios 对登录态只靠 cookie（withCredentials），`Auth-Sign` 请求头仅
  来自 URL query 的 `_sign`（合作方链接专用）——登录后无需任何签名。
- 失败不重试（礼貌 + 不拖慢翻译主流程），异常包装为 SellerspriteError
  由 UI 静默降级（卡片显示原因；未登录时给"点击登录"入口）。
"""
from __future__ import annotations

import datetime
import json
import logging
import re

import requests

log = logging.getLogger(__name__)

API_URL = "https://www.sellersprite.com/v3/api/keyword-miner"
PRODUCT_RESEARCH_URL = "https://www.sellersprite.com/v3/api/product-research"
MINER_PAGE_URL = "https://www.sellersprite.com/cn/v3/keyword-miner/"
PR_PAGE_URL = "https://www.sellersprite.com/cn/v3/product-research/"
LOGIN_URL = "https://www.sellersprite.com/w/user/login"
LOGIN_URL_MARKER = "/w/user/login"
TIMEOUT = 15
WEBVIEW_TIMEOUT = 35
PAGE_SIZE = 20  # 游客/低套餐每页上限，展示够用

AUTH_MSG = "需要登录卖家精灵"

# 站点 marketId（卖家精灵内部 id；先支持用户最常用的，缺省美区）
MARKETS = {
    "US": 1, "US GLOBAL": 1,
    "UK": 2, "GB": 2,
    "DE": 3, "FR": 4, "IT": 5, "ES": 6, "JP": 7, "CA": 8, "IN": 9,
}
DEFAULT_MARKET = 1

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15")


class SellerspriteError(Exception):
    """统一异常：UI 展示 message 即可，不区分内部细节。"""


def market_id(site: str | int | None = None) -> int:
    if isinstance(site, int):
        return site
    if not site:
        return DEFAULT_MARKET
    return MARKETS.get(str(site).strip().upper(), DEFAULT_MARKET)


# ---------------------------------------------------------------- 种子词 ----
# 标题 → 搜索种子词：卖家精灵对"自然短语"匹配最好，长标题整串搜不出东西。
_NOISE = re.compile(
    r"\b(\d{1,2}\s*(pcs|pack|packs|set|sets|pieces?|inch(?:es)?|ft|feet|mm|cm)"
    r"|[A-Z]{2,}[- ]?\d{2,}[A-Z]*|-?\d+\s*of\s*\d+)\b", re.I)

def derive_seed(title: str, max_words: int = 5) -> str:
    """从英文标题提取前几个有效词作为搜索种子。

    例：'Security Camera Mount 3 Pcs Wall Mount for Arlo ...'
      → 'security camera mount for arlo'（去掉规格噪音，取前 5 词）
    中文/空标题返回空串（调用方直接跳过查询）。
    """
    t = (title or "").strip()
    if not t:
        return ""
    # 纯中文/日文标题：卖家精灵关键词挖掘吃英文词，直接放弃
    if not re.search(r"[A-Za-z]{3,}", t):
        return ""
    # 标题常带副信息（for xx / with xx / compatible…），只取主段（逗号/竖线/破折号前）
    main = re.split(r"[,，|—–\-–]\s*", t)[0] if re.search(r"[,，|]", t) else t
    # 去掉 '3 Pcs' 这类规格噪音词组
    main = _NOISE.sub(" ", main)
    words = re.findall(r"[A-Za-z']+", main)
    words = [w for w in words if len(w) >= 2]
    # 太短或太长的词都跳过：只保留前 max_words 个有效词
    words = words[:max_words]
    # 查询词统一小写（接口大小写不敏感，卡片上 API 返回的词保持原样）
    return " ".join(words).lower().strip()


# ---------------------------------------------------------------- 数据拉取 ----
def _normalize_item(raw: dict) -> dict:
    """接口原始字段 → 展示字段（缺省补空，绝不抛错）。"""
    purchase_rate = raw.get("purchaseRate")
    try:
        purchase_rate = float(purchase_rate) if purchase_rate is not None else None
    except (TypeError, ValueError):
        purchase_rate = None
    bid = raw.get("bid")
    try:
        bid = float(bid) if bid is not None else None
    except (TypeError, ValueError):
        bid = None
    return {
        "keyword": str(raw.get("keyword") or "").strip(),
        "keyword_cn": str(raw.get("keywordCn") or "").strip(),
        "searches": raw.get("searches"),
        "purchases": raw.get("purchases"),
        "purchase_rate": purchase_rate,
        "aba_rank": raw.get("searchRank") or 0,   # 0 = 未进 ABA 前 100 万
        "relevancy": raw.get("relevancy"),
        "avg_price": raw.get("avgPrice"),
        "bid": bid,                                # 建议 CPC（美元）
        "products": raw.get("products"),
        "ad_products": raw.get("adProducts"),
        "growth": raw.get("searchesGrowth"),       # 月搜索量环比 %
        "amazon_choice": bool(raw.get("amazonChoice")),
    }


def fetch_keyword_data(keyword: str, market: int | str | None = None,
                       timeout: int = TIMEOUT) -> dict:
    """查询关键词挖掘数据。返回 {"total", "month", "items":[...]}。

    路径：requests 快路 → 鉴权失败时自动切真实内核 cookie 会话。
    都不行抛 SellerspriteError（UI 静默降级 / 给登录入口）。
    """
    kw = (keyword or "").strip()
    if not kw:
        raise SellerspriteError("关键词为空")

    body = {
        "keyword": kw,
        "market": market_id(market),
        "pageNum": 1,
        "pageSize": PAGE_SIZE,
        "orderBy": 21,     # 21 = 相关度（与网页版默认排序一致）
        "desc": True,
        "filterRootWord": 0,
    }
    # ① requests 快路
    try:
        resp = requests.post(
            API_URL, json=body,
            headers={
                "User-Agent": _UA,
                "Content-Type": "application/json;charset=UTF-8",
                "Origin": "https://www.sellersprite.com",
                "Referer": "https://www.sellersprite.com/cn/v3/keyword-miner/",
                "Accept": "application/json, text/plain, */*",
            },
            timeout=timeout, allow_redirects=False)
    except requests.RequestException as e:
        raise SellerspriteError(f"网络请求失败：{type(e).__name__}") from e
    try:
        if resp.status_code in (301, 302, 303, 307, 401, 403):
            raise _AuthNeeded()          # 未登录 → 302 到 /w/user/login
        if resp.status_code != 200:
            raise SellerspriteError(f"HTTP {resp.status_code}")
        payload = _parse_payload(resp.text)
        return _payload_to_result(payload, kw)
    except _AuthNeeded:
        pass                              # 落到内核会话路径
    except SellerspriteError as e:
        if _is_auth_message(str(e)):
            pass                          # 「登陆已失效」等 → 内核会话路径
        else:
            raise

    # ② 真实内核 cookie 会话路径
    return fetch_keyword_data_webview(kw, market, timeout=WEBVIEW_TIMEOUT)


class _AuthNeeded(Exception):
    pass


def _is_auth_message(msg: str) -> bool:
    m = (msg or "").lower()
    return ("登陆" in msg or "登录" in msg or "login" in m
            or "失效" in msg or "unauthorized" in m or "forbidden" in m)


def _parse_payload(text: str) -> dict:
    """把 HTTP 响应体解析为卖家精灵 JSON payload；非 JSON 视为鉴权跳转页。"""
    try:
        return json.loads(text)
    except ValueError as e:
        if "login" in (text or "")[:2000].lower() or "登陆" in text[:2000]:
            raise _AuthNeeded() from e
        raise SellerspriteError("响应不是 JSON") from e


def _payload_to_result(payload: dict, kw: str) -> dict:
    code = str(payload.get("code") or "").upper()
    if code and code != "OK":
        msg = str(payload.get("message") or "").strip() or code
        if _is_auth_message(msg):
            raise _AuthNeeded()
        raise SellerspriteError(msg)
    data = payload.get("data") or {}
    items = data.get("items") or []
    return {
        "keyword": kw,
        "total": int(data.get("total") or 0),
        "month": str(data.get("month") or "").strip(),
        "items": [_normalize_item(x) for x in items if isinstance(x, dict)],
    }


_JS_API_CALL_TMPL = """
(function(){
  window.__ss_result = null;
  fetch(__SS_PATH__, {
    method: 'POST',
    credentials: 'include',
    headers: {'Content-Type': 'application/json;charset=UTF-8'},
    body: __SS_BODY__
  }).then(function(r){ return r.text(); }).then(function(t){
    window.__ss_result = JSON.stringify({s: 200, b: t});
  }).catch(function(e){
    window.__ss_result = JSON.stringify({s: 0, b: String(e)});
  });
  return 'pending';
})()
"""


def _webview_api(path: str, body: dict, page_url: str,
                 timeout: int = WEBVIEW_TIMEOUT) -> dict:
    """在卖家精灵页面上下文里 POST 接口（带登录 cookie），返回 JSON payload。"""
    from .webview_fetcher import webview_available, webview_eval_on
    if not webview_available():
        raise SellerspriteError(AUTH_MSG + "（且本机没有可用的真实内核）")
    js = (_JS_API_CALL_TMPL
          .replace("__SS_PATH__", json.dumps(path))
          .replace("__SS_BODY__", json.dumps(json.dumps(body, ensure_ascii=False))))
    out = webview_eval_on(page_url, js, timeout=timeout, settle=2.0)
    if not out:
        # 页面没加载出来 / 跳转登录页导致 fetch 没结果 → 让用户登录最省事
        raise SellerspriteError(AUTH_MSG + "（或页面加载失败）")
    try:
        res = json.loads(out)
    except ValueError as e:
        raise SellerspriteError("内核会话响应异常") from e
    status = int(res.get("s") or 0)
    body_text = str(res.get("b") or "")
    if status == 0:
        raise SellerspriteError(f"内核会话网络失败：{body_text[:60]}")
    try:
        return json.loads(body_text)
    except ValueError:
        # fetch 跟随 302 到登录页 → 拿到 HTML
        raise SellerspriteError(AUTH_MSG)


def fetch_keyword_data_webview(kw: str, market: int | str | None = None,
                               timeout: int = WEBVIEW_TIMEOUT) -> dict:
    """真实内核 cookie 会话路径：页面上下文 fetch 带登录 cookie。

    未登录 → 抛 SellerspriteError(AUTH_MSG)，UI 显示"点击登录"。
    """
    body = {
        "keyword": (kw or "").strip(),
        "market": market_id(market),
        "pageNum": 1,
        "pageSize": PAGE_SIZE,
        "orderBy": 21,
        "desc": True,
        "filterRootWord": 0,
    }
    payload = _webview_api("/v3/api/keyword-miner", body, MINER_PAGE_URL, timeout)
    try:
        return _payload_to_result(payload, kw)
    except _AuthNeeded:
        raise SellerspriteError(AUTH_MSG)


def format_chip_line(item: dict) -> str:
    """把一条数据词压成胶囊两行文案：第一行英文词，第二行中文 + 核心数据。"""
    kw = item.get("keyword") or ""
    cn = item.get("keyword_cn") or ""
    bits = []
    if cn:
        bits.append(cn)
    s = item.get("searches")
    if s is not None:
        bits.append(f"月搜{int(s):,}" if isinstance(s, (int, float)) else f"月搜{s}")
    p = item.get("purchases")
    if p is not None:
        bits.append(f"月买{int(p):,}" if isinstance(p, (int, float)) else f"月买{p}")
    rank = item.get("aba_rank") or 0
    if rank:
        bits.append(f"ABA {int(rank):,}")
    b = item.get("bid")
    if b:
        bits.append(f"PPC ${b:.2f}")
    second = " · ".join(bits)
    return f"{kw}\n{second}" if second else kw


# ---------------------------------------------------------------- 毛利率自动拉取 ----
# 卖家精灵「产品研究」接口按 ASIN 直接返回 profit（毛利率%）、fba（FBA费）、
# price（亚马逊标价）——这些是真实数据，不用用户手填。
# 游客请求只返回 10 条演示数据（ASIN 不匹配）；登录后走内核 cookie 会话，
# 按 ASIN 精确匹配才认。匹配不到就报 AUTH_MSG，UI 弹登录入口。

def _research_month() -> str:
    """卖家精灵数据滞后一个月：当前 2026-12 → bsr_sales_monthly_202611。"""
    today = datetime.date.today()
    y, m = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    return f"bsr_sales_monthly_{y}{m:02d}"


def _research_body(asin: str, market) -> dict:
    return {
        "market": market_id(market),
        "monthName": _research_month(),
        "asins": [str(asin).strip().upper()],
        "query_type": "asin",
        "page": 1,
        "pageSize": 20,
        "order": {"field": "total_units", "desc": True},
    }


def _parse_product_margin(payload: dict, asin: str) -> dict | None:
    code = str(payload.get("code") or "").upper()
    if code and code != "OK":
        return None
    data = payload.get("data") or {}
    target = str(asin).strip().upper()
    for item in (data.get("items") or []):
        if not isinstance(item, dict):
            continue
        if str(item.get("asin") or "").strip().upper() != target:
            continue
        profit = item.get("profit")
        if profit is None:
            continue
        try:
            return {
                "asin": target,
                "profit_pct": float(profit),
                "price": float(item.get("price")) if item.get("price") is not None else None,
                "fba": float(item.get("fba")) if item.get("fba") is not None else None,
                "average_price": (float(item.get("averagePrice"))
                                  if item.get("averagePrice") is not None else None),
                "total_units": item.get("totalUnits"),
                "month": str(item.get("monthName") or ""),
            }
        except (TypeError, ValueError):
            return None
    return None


def fetch_product_margin(asin: str, market: int | str | None = None,
                         timeout: int = WEBVIEW_TIMEOUT) -> dict:
    """按 ASIN 自动拉取卖家精灵毛利率 / FBA费 / 标价。

    游客演示数据与 ASIN 不匹配 → 自动切内核登录会话；仍匹配不到抛
    SellerspriteError（UI 给"点击登录"或直接说明套餐无权限）。
    """
    asin = (asin or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{10}", asin):
        raise SellerspriteError("ASIN 无效")
    body = _research_body(asin, market)
    headers = {
        "User-Agent": _UA,
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://www.sellersprite.com",
        "Referer": "https://www.sellersprite.com/cn/v3/product-research/",
        "Accept": "application/json, text/plain, */*",
    }
    # 游客快路：可能返回演示数据，_parse_product_margin 会过滤掉（ASIN 不匹配）
    try:
        resp = requests.post(PRODUCT_RESEARCH_URL, json=body, headers=headers,
                             timeout=timeout, allow_redirects=False)
        if resp.status_code == 200:
            try:
                result = _parse_product_margin(json.loads(resp.text), asin)
            except ValueError:
                result = None
            if result:
                return result
    except requests.RequestException:
        pass
    # 登录会话路径
    payload = _webview_api("/v3/api/product-research", body, PR_PAGE_URL, timeout)
    result = _parse_product_margin(payload, asin)
    if result:
        return result
    raise SellerspriteError("卖家精灵未返回该 ASIN 的毛利率（可能需登录或套餐无权限）")


def fetch_product_margin_by_title(title: str, market: int | str | None = None,
                                  timeout: int = WEBVIEW_TIMEOUT) -> dict:
    """纯标题输入（无 ASIN）时：按标题关键词搜产品研究，取标题最匹配的商品毛利率。

    返回的 profit/fba/price 来自卖家精灵真实商品行，但商品可能与原帖不是同一
    Listing → 标 estimated=True，UI 注明"匹配商品估算"。
    """
    kw = derive_seed(title, max_words=8) or (title or "").strip()
    if not kw:
        raise SellerspriteError("标题为空")
    body = {
        "market": market_id(market),
        "monthName": _research_month(),
        "keywords": kw,            # 字符串（数组会被服务端 400）
        "page": 1,
        "pageSize": 20,
    }
    headers = {
        "User-Agent": _UA,
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://www.sellersprite.com",
        "Referer": "https://www.sellersprite.com/cn/v3/product-research/",
        "Accept": "application/json, text/plain, */*",
    }
    try:
        resp = requests.post(PRODUCT_RESEARCH_URL, json=body, headers=headers,
                             timeout=timeout, allow_redirects=False)
        if resp.status_code == 200:
            try:
                result = _match_margin_by_title(json.loads(resp.text), title)
            except ValueError:
                result = None
            if result:
                return result
    except requests.RequestException:
        pass
    payload = _webview_api("/v3/api/product-research", body, PR_PAGE_URL, timeout)
    result = _match_margin_by_title(payload, title)
    if result:
        return result
    raise SellerspriteError("卖家精灵未返回匹配商品的毛利率（可能需登录或套餐无权限）")


_STOPWORDS = {"the", "for", "with", "and", "of", "to", "in", "a", "an",
              "pcs", "pack", "set", "tool", "tools", "removal", "valve"}


def _match_margin_by_title(payload: dict, title: str) -> dict | None:
    """按词重合度从产品研究列表里挑标题最接近的商品。"""
    code = str(payload.get("code") or "").upper()
    if code and code != "OK":
        return None
    words = set(re.findall(r"[a-z0-9]+", (title or "").lower()))
    words = {w for w in words if len(w) >= 2 and w not in _STOPWORDS}
    best = None
    best_score = 0
    for item in ((payload.get("data") or {}).get("items") or []):
        if not isinstance(item, dict) or item.get("profit") is None:
            continue
        t = set(re.findall(r"[a-z0-9]+", str(item.get("title") or "").lower()))
        score = len(words & t)
        if score > best_score:
            best_score, best = score, item
    if best is None or best_score < 2:
        return None
    try:
        return {
            "asin": str(best.get("asin") or ""),
            "profit_pct": float(best.get("profit")),
            "price": (float(best.get("price"))
                      if best.get("price") is not None else None),
            "fba": float(best.get("fba")) if best.get("fba") is not None else None,
            "total_units": best.get("totalUnits"),
            "month": str(best.get("monthName") or ""),
            "estimated": True,
            "matched_title": str(best.get("title") or "")[:100],
        }
    except (TypeError, ValueError):
        return None


def parse_price_usd(text: str) -> float | None:
    """'$9.99' / 'US$12.30' / '9.99 USD' → 9.99；解析不出返回 None。"""
    m = re.search(r"([\d,]+(?:\.\d+)?)", str(text or ""))
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def calc_margin(price_usd, purchase_cny, freight_cny=0.0, fba_usd=0.0,
                commission_pct=15.0, fx_rate=7.2) -> dict | None:
    """毛利率试算。任一关键输入无效返回 None（UI 显示提示，不抛错）。

    口径（与卖家精灵利润计算器一致）：
      佣金     = 标价 × 佣金比例%
      采购成本 = (采购价¥ + 头程运费¥) ÷ 汇率
      毛利     = 标价 − 佣金 − FBA运费 − 采购成本（USD）
      毛利率   = 毛利 ÷ 标价
    """
    try:
        price = float(price_usd)
        purchase = float(purchase_cny)
        freight = float(freight_cny or 0)
        fba = float(fba_usd or 0)
        comm_pct = float(commission_pct)
        fx = float(fx_rate)
    except (TypeError, ValueError):
        return None
    if price <= 0 or purchase < 0 or fx <= 0 or freight < 0 or fba < 0:
        return None
    commission = price * comm_pct / 100.0
    cost_usd = (purchase + freight) / fx
    profit = price - commission - fba - cost_usd
    margin = profit / price * 100.0 if price else 0.0
    return {
        "price": price,
        "commission": commission,
        "cost_usd": cost_usd,
        "profit": profit,
        "profit_cny": profit * fx,
        "margin_pct": margin,
    }
