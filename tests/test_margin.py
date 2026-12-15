# -*- coding: utf-8 -*-
"""毛利率本地试算测试（v2.12.26 从 test_sellersprite.py 迁出）。

卖家精灵在线功能已移除，calc_margin / parse_price_usd 迁至 margin.py。
"""
import unittest

from amazon_translator.margin import calc_margin, parse_price_usd


class TestParsePriceUsd(unittest.TestCase):
    def test_parse_price(self):
        self.assertEqual(parse_price_usd("$9.99"), 9.99)
        self.assertEqual(parse_price_usd("US$12.30"), 12.30)
        self.assertEqual(parse_price_usd("1,299.00 USD"), 1299.00)
        self.assertIsNone(parse_price_usd("无价格"))
        self.assertIsNone(parse_price_usd(""))


class TestMarginCalc(unittest.TestCase):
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
