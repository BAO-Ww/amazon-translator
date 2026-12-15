"""毛利率本地试算（v2.12.26 从 sellersprite.py 迁出）。

卖家精灵在线功能已从软件移除（登录常被风控且拖垮界面），
但毛利率手动试算卡是纯本地计算、对选品有用，保留于此独立模块。
"""


def parse_price_usd(text: str) -> float | None:
    """'$9.99' / 'US$12.30' / '9.99 USD' → 9.99；解析不出返回 None。"""
    import re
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
