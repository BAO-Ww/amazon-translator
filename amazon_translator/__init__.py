"""
亚马逊翻译 - 核心入口
提供：
- Translator: 翻译引擎（基于 deep-translator / Google 免费接口）
- KeywordExtractor: 亚马逊标题关键词精准提取
- AmazonScraper: 通过 ASIN / 链接抓取产品标题
"""
from .translator import Translator
from .keywords import extract_keywords, extract_keywords_display
from .amazon_scraper import fetch_title, extract_asin

__all__ = ["Translator", "extract_keywords", "extract_keywords_display", "fetch_title", "extract_asin"]
__version__ = "1.0.0"
