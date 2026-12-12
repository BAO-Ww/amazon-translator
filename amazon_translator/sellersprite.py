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

import json
import logging
import re

import requests

log = logging.getLogger(__name__)

API_URL = "https://www.sellersprite.com/v3/api/keyword-miner"
MINER_PAGE_URL = "https://www.sellersprite.com/cn/v3/keyword-miner/"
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


_JS_API_CALL = """
(function(){
  window.__ss_result = null;
  fetch('/v3/api/keyword-miner', {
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


def fetch_keyword_data_webview(kw: str, market: int | str | None = None,
                               timeout: int = WEBVIEW_TIMEOUT) -> dict:
    """真实内核 cookie 会话路径：页面上下文 fetch 带登录 cookie。

    未登录 → 抛 SellerspriteError(AUTH_MSG)，UI 显示"点击登录"。
    """
    from .webview_fetcher import webview_available, webview_eval_on
    if not webview_available():
        raise SellerspriteError(AUTH_MSG + "（且本机没有可用的真实内核）")

    body = json.dumps({
        "keyword": (kw or "").strip(),
        "market": market_id(market),
        "pageNum": 1,
        "pageSize": PAGE_SIZE,
        "orderBy": 21,
        "desc": True,
        "filterRootWord": 0,
    }, ensure_ascii=False)
    js = _JS_API_CALL.replace("__SS_BODY__", json.dumps(body))
    out = webview_eval_on(MINER_PAGE_URL, js, timeout=timeout, settle=2.0)
    if not out:
        raise SellerspriteError("内核会话请求超时")
    try:
        res = json.loads(out)
    except ValueError as e:
        raise SellerspriteError("内核会话响应异常") from e
    status = int(res.get("s") or 0)
    body_text = str(res.get("b") or "")
    if status == 0:
        raise SellerspriteError(f"内核会话网络失败：{body_text[:60]}")
    try:
        payload = json.loads(body_text)
    except ValueError:
        # fetch 跟随 302 到登录页 → 拿到 HTML
        raise SellerspriteError(AUTH_MSG)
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


# ---------------------------------------------------------------- 毛利率试算 ----
# 卖家精灵的毛利率有两个来源：产品研究表（按 ASIN 估算，高套餐字段，子账号无权限）
# 和利润计算器（输入成本算出来）。本工具取后者思路本地实现：页面标价自动带入，
# 用户填采购价/头程/FBA费，实时算毛利与毛利率 —— 不依赖任何卖家精灵权限。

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
