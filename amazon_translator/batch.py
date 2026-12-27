"""批量链接 → Excel 行（v2.12.48）：纯逻辑，不碰网络与 GUI。

对齐用户选品表（宝.xlsx）12 列：
    日期 | 关键词 | 中文名 | 规格 | 图片 | 链接 | 备注 | 售价 | 市场体量 | 销量 | 毛利率 | 反馈
批量抓取只填从详情页确定性拿到的字段，其余留空交给用户判断，不臆造销量/毛利。
"""
from __future__ import annotations

import re


def parse_lines(text: str) -> list[str]:
    """每行一条 Amazon 链接或 ASIN；去空、去重、保序。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in str(text or "").splitlines():
        s = raw.strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def _clean(s) -> str:
    """单元格内换行/制表符会破坏 TSV 列对齐，压成空格。"""
    return re.sub(r"\s+", " ", str(s or "").strip())


def to_excel_row(item: dict) -> list[str]:
    """一条抓取结果 → 12 列字符串列表（对应宝.xlsx A–L 列）。"""
    specs = []
    if item.get("dimensions"):
        specs.append("尺寸 " + _clean(item["dimensions"]))
    if item.get("weight"):
        specs.append("重量 " + _clean(item["weight"]))
    rating = item.get("ratings") or {}
    if rating.get("avg") or rating.get("count"):
        specs.append(f"评价 {rating.get('avg', '?')}星/{rating.get('count', '?')}条")
    return [
        "",                         # A 日期（用户自填）
        _clean(item.get("title")),  # B 关键词（抓到的原标题）
        "",                         # C 中文名（留给用户/单次翻译）
        "；".join(specs),            # D 规格
        "",                         # E 图片
        _clean(item.get("url")),    # F 链接
        "",                         # G 备注
        _clean(item.get("price")),  # H 售价
        "",                         # I 市场体量（不臆造）
        "",                         # J 销量（不臆造）
        "",                         # K 毛利率（不臆造）
        "",                         # L 反馈
    ]


def to_tsv(items: list[dict]) -> str:
    """把成功条目拼成可直接粘贴进 Excel A1 的 Tab 分隔文本。"""
    return "\n".join("\t".join(to_excel_row(it)) for it in items)
