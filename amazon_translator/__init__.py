"""
亚马逊翻译 - 核心入口
提供：
- Translator: 翻译引擎（MyMemory / Google / Bing Edge 多端点自实现，带本地缓存）
- KeywordExtractor: 亚马逊标题关键词精准提取（含离线词典兜底）
- AmazonScraper: 通过 ASIN / 链接抓取产品标题（支持多站点）
"""
from .translator import Translator
from .keywords import extract_keywords, extract_keywords_display
from .amazon_scraper import fetch_title, extract_asin

__all__ = ["Translator", "extract_keywords", "extract_keywords_display", "fetch_title", "extract_asin"]
__version__ = "2.8.6"
