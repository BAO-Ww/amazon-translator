"""
亚马逊翻译 - 核心入口
提供：
- Translator: 翻译引擎（MyMemory / Google / Bing Edge 多端点自实现，带本地缓存）
- KeywordExtractor: 亚马逊标题关键词精准提取（含离线词典兜底）
- AmazonScraper: 通过 ASIN / 链接抓取产品标题（支持多站点）
"""
from .translator import Translator
from .keywords import extract_keywords, extract_keywords_display
from .amazon_scraper import fetch_title, fetch_product, extract_asin

__all__ = ["Translator", "extract_keywords", "extract_keywords_display", "fetch_title", "fetch_product", "extract_asin"]

# 版本号唯一出处：UI 标题 / 自动更新比对 / CI 发版都以它为准。
# 发版流程：改这里 → push → 打 tag（v{__version__}）触发构建，版本号不再手动同步多处。
__version__ = "2.12.18"
