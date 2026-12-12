"""卖家精灵数据词模块测试（v2.12.12）。"""
import json
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from amazon_translator import sellersprite as ss
from amazon_translator.sellersprite import (
    SellerspriteError, derive_seed, fetch_keyword_data, format_chip_line,
    market_id, _normalize_item, calc_margin, parse_price_usd,
    fetch_product_margin, _parse_product_margin, _research_body,
    _match_margin_by_title,
)


SAMPLE_ITEM = {
    "market": "GLOBAL", "marketId": 1,
    "keyword": "security camera mount",
    "keywordCn": "安全摄像机支架",
    "searches": 1995, "purchases": 62, "purchaseRate": 0.0313,
    "searchRank": 731333, "relevancy": 100.0,
    "avgPrice": 6.99, "bid": 0.69, "products": 17538,
    "adProducts": 141, "searchesGrowth": -10.135,
    "amazonChoice": True,
}


SAMPLE_ITEMS = [SAMPLE_ITEM]


class TestDeriveSeed(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(derive_seed("Security Camera Mount 3 Pcs Wall Mount for Arlo"),
                         "security camera mount wall mount")

    def test_noise_removed(self):
        # 规格噪音（3 Pcs / 16.93 inches）不该进种子词
        s = derive_seed("Water Bottle Holder 2 Pack for Bike, Leakproof")
        self.assertNotIn("pack", s.lower())
        self.assertIn("water", s.lower())

    def test_chinese_title_returns_empty(self):
        self.assertEqual(derive_seed("不锈钢相机支架壁挂"), "")

    def test_empty(self):
        self.assertEqual(derive_seed(""), "")
        self.assertEqual(derive_seed(None), "")

    def test_max_words(self):
        s = derive_seed("one two three four five six seven eight nine ten", max_words=5)
        self.assertEqual(len(s.split()), 5)


class TestMarketId(unittest.TestCase):
    def test_default(self):
        self.assertEqual(market_id(None), 1)
        self.assertEqual(market_id(""), 1)

    def test_named(self):
        self.assertEqual(market_id("US"), 1)
        self.assertEqual(market_id("jp"), 7)
        self.assertEqual(market_id("UK"), 2)

    def test_int_passthrough(self):
        self.assertEqual(market_id(7), 7)


class TestNormalizeItem(unittest.TestCase):
    def test_full(self):
        it = _normalize_item(SAMPLE_ITEM)
        self.assertEqual(it["keyword"], "security camera mount")
        self.assertEqual(it["keyword_cn"], "安全摄像机支架")
        self.assertEqual(it["searches"], 1995)
        self.assertAlmostEqual(it["purchase_rate"], 0.0313)
        self.assertEqual(it["aba_rank"], 731333)
        self.assertAlmostEqual(it["bid"], 0.69)
        self.assertTrue(it["amazon_choice"])

    def test_bad_values_dont_raise(self):
        it = _normalize_item({"keyword": "x", "purchaseRate": "abc", "bid": None,
                              "searchRank": 0})
        self.assertIsNone(it["purchase_rate"])
        self.assertIsNone(it["bid"])
        self.assertEqual(it["aba_rank"], 0)


class TestFetchKeywordData(unittest.TestCase):
    def _ok_response(self, items=None, total=320, month="2026.11"):
        items = SAMPLE_ITEMS if items is None else items
        resp = mock.Mock()
        resp.status_code = 200
        resp.text = json.dumps({
            "code": "OK", "message": "",
            "data": {"total": total, "month": month, "page": 1,
                     "size": 20, "items": items},
        }, ensure_ascii=False)
        return resp

    @mock.patch.object(ss.requests, "post")
    def test_success(self, post):
        post.return_value = self._ok_response()
        d = fetch_keyword_data("security camera mount")
        self.assertEqual(d["total"], 320)
        self.assertEqual(d["month"], "2026.11")
        self.assertEqual(len(d["items"]), 1)
        # 请求体契约：游客可用的最小 payload
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["keyword"], "security camera mount")
        self.assertEqual(body["market"], 1)
        self.assertEqual(body["pageNum"], 1)
        self.assertEqual(body["pageSize"], ss.PAGE_SIZE)
        self.assertEqual(body["orderBy"], 21)
        self.assertTrue(body["desc"])

    @mock.patch.object(ss.requests, "post")
    def test_auth_redirect_falls_to_webview(self, post):
        post.return_value = mock.Mock(status_code=302)
        with mock.patch("amazon_translator.webview_fetcher.webview_available",
                        return_value=False):
            with self.assertRaises(SellerspriteError) as ctx:
                fetch_keyword_data("kw")
            self.assertIn("登录", str(ctx.exception))

    @mock.patch.object(ss.requests, "post")
    def test_http_error(self, post):
        post.return_value = mock.Mock(status_code=500, text="server error")
        with self.assertRaises(SellerspriteError):
            fetch_keyword_data("kw")

    @mock.patch.object(ss.requests, "post")
    def test_api_error_code(self, post):
        resp = mock.Mock(status_code=200)
        resp.text = json.dumps({"code": "LIMIT", "message": "游客次数已用完",
                                "data": None}, ensure_ascii=False)
        post.return_value = resp
        with self.assertRaises(SellerspriteError) as ctx:
            fetch_keyword_data("kw")
        self.assertIn("游客次数", str(ctx.exception))

    @mock.patch.object(ss.requests, "post")
    def test_network_error(self, post):
        post.side_effect = ss.requests.ConnectionError("boom")
        with self.assertRaises(SellerspriteError):
            fetch_keyword_data("kw")

    def test_empty_keyword(self):
        with self.assertRaises(SellerspriteError):
            fetch_keyword_data("  ")


class TestFormatChipLine(unittest.TestCase):
    def test_two_lines(self):
        line = format_chip_line(_normalize_item(SAMPLE_ITEM))
        l1, l2 = line.split("\n")
        self.assertEqual(l1, "security camera mount")
        self.assertIn("安全摄像机支架", l2)
        self.assertIn("月搜1,995", l2)
        self.assertIn("月买62", l2)
        self.assertIn("ABA 731,333", l2)
        self.assertIn("PPC $0.69", l2)

    def test_minimal(self):
        line = format_chip_line({"keyword": "kw only", "keyword_cn": "",
                                 "searches": None, "purchases": None,
                                 "aba_rank": 0, "bid": None})
        self.assertEqual(line, "kw only")


class TestProductMargin(unittest.TestCase):
    def test_research_body(self):
        b = _research_body("b07z82895w", "US")
        self.assertEqual(b["asins"], ["B07Z82895W"])
        self.assertEqual(b["market"], 1)
        self.assertTrue(b["monthName"].startswith("bsr_sales_monthly_"))
        self.assertEqual(b["query_type"], "asin")

    def test_parse_margin_match(self):
        payload = {"code": "OK", "data": {"items": [
            {"asin": "B0HDT143FQ", "profit": 20.0},   # 游客演示数据，不该匹配
            {"asin": "B07Z82895W", "profit": 58.84, "price": 15.99,
             "fba": 4.64, "averagePrice": 15.62, "totalUnits": 23161,
             "monthName": "202611"},
        ]}}
        r = _parse_product_margin(payload, "B07Z82895W")
        self.assertAlmostEqual(r["profit_pct"], 58.84)
        self.assertAlmostEqual(r["price"], 15.99)
        self.assertAlmostEqual(r["fba"], 4.64)
        self.assertEqual(r["total_units"], 23161)

    def test_parse_margin_no_match(self):
        payload = {"code": "OK", "data": {"items": [
            {"asin": "B0HDT143FQ", "profit": 20.0}]}}
        self.assertIsNone(_parse_product_margin(payload, "B07Z82895W"))

    def test_match_margin_by_title(self):
        payload = {"code": "OK", "data": {"items": [
            {"asin": "B000000001", "title": "Phone case iPhone 15",
             "profit": 30.0, "price": 9.0, "fba": 3.0},
            {"asin": "B000000002", "title": "Valve Stem Removal Tool and Tire Core",
             "profit": 52.7, "price": 9.99, "fba": 3.85, "totalUnits": 1234},
        ]}}
        r = _match_margin_by_title(payload, "2 PCS Valve Stem Removal Tool & Valve Core Tool")
        self.assertEqual(r["asin"], "B000000002")
        self.assertAlmostEqual(r["profit_pct"], 52.7)
        self.assertTrue(r["estimated"])

    def test_invalid_asin(self):
        with self.assertRaises(SellerspriteError):
            fetch_product_margin("not-an-asin")


class TestMarginCalc(unittest.TestCase):
    def test_parse_price(self):
        self.assertEqual(parse_price_usd("$9.99"), 9.99)
        self.assertEqual(parse_price_usd("US$12.30"), 12.30)
        self.assertEqual(parse_price_usd("1,299.00 USD"), 1299.00)
        self.assertIsNone(parse_price_usd("无价格"))
        self.assertIsNone(parse_price_usd(""))

    def test_margin_positive(self):
        # 标价 $9.99，佣金15%，FBA $1.0，采购+头程 ¥14.4 / 汇率7.2 = $2.0 成本
        r = calc_margin(9.99, 14.4, 0, 1.0, 15, 7.2)
        self.assertAlmostEqual(r["commission"], 9.99 * 0.15, places=4)
        self.assertAlmostEqual(r["cost_usd"], 2.0, places=4)
        expected = 9.99 - 9.99 * 0.15 - 1.0 - 2.0
        self.assertAlmostEqual(r["profit"], expected, places=4)
        self.assertAlmostEqual(r["margin_pct"], expected / 9.99 * 100, places=4)
        self.assertAlmostEqual(r["profit_cny"], expected * 7.2, places=4)

    def test_margin_negative(self):
        r = calc_margin(5.0, 100, 0, 0, 15, 7.2)
        self.assertLess(r["margin_pct"], 0)

    def test_freight_added(self):
        r1 = calc_margin(10, 10, 0, 0, 15, 7.2)
        r2 = calc_margin(10, 10, 7.2, 0, 15, 7.2)   # 头程 ¥7.2 = $1
        self.assertAlmostEqual(r2["cost_usd"] - r1["cost_usd"], 1.0, places=4)

    def test_invalid_inputs(self):
        self.assertIsNone(calc_margin(None, 10))
        self.assertIsNone(calc_margin("", ""))
        self.assertIsNone(calc_margin(0, 10))
        self.assertIsNone(calc_margin(-5, 10))
        self.assertIsNone(calc_margin(10, 10, fx_rate=0))
        self.assertIsNone(calc_margin(10, -10, fx_rate=7.2))
        # 采购价 0 允许（还没填成本时的半成品计算）
        r = calc_margin(10, 0, fx_rate=7.2)
        self.assertAlmostEqual(r["cost_usd"], 0.0, places=4)
        # 缺省可选参数可省略
        r = calc_margin(10, 10, commission_pct=15)
        self.assertAlmostEqual(r["commission"], 1.5, places=4)

    def test_minimal_defaults(self):
        # 只填标价+采购价，佣金默认 15%、汇率默认 7.2（UI 层传）
        r = calc_margin(10, 7.2, commission_pct=15, fx_rate=7.2)
        self.assertAlmostEqual(r["cost_usd"], 1.0, places=4)


if __name__ == "__main__":
    unittest.main()
