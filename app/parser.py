"""Conservative deterministic parser for explicit housing comparison queries.

This module extracts ONLY conditions explicitly written by the user. It never
infers user identity, income, household status, or unstated preferences.
"""
from __future__ import annotations

import re
from typing import Any

PING_TO_M2 = 3.305785

TAICHUNG_DISTRICTS: tuple[str, ...] = (
    "中區", "東區", "南區", "西區", "北區", "北屯區", "西屯區", "南屯區",
    "太平區", "大里區", "霧峰區", "烏日區", "豐原區", "后里區", "石岡區",
    "東勢區", "和平區", "新社區", "潭子區", "大雅區", "神岡區", "大肚區",
    "沙鹿區", "龍井區", "梧棲區", "清水區", "大甲區", "外埔區", "大安區",
)
# Match longer names first so 北屯 matches before 北
_DISTRICT_BASES = sorted((d[:-1] for d in TAICHUNG_DISTRICTS), key=len, reverse=True)

UNSUPPORTED_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"保證(?:獲利|賺錢|增值|上漲|成交)", "系統不提供任何獲利、增值或成交價保證。"),
    (r"穩賺|一定漲|一定賺|必漲|會不會漲|未來會漲", "系統不預測保證漲跌或提供投機結論。"),
    (r"推薦買|建議買|該買哪|買哪裡(?:比較好|最好)|幫我選", "系統僅提供描述性比較，不提供個人化買賣或投資建議。"),
    (r"投資建議|投資報酬率|投報率|該不該投資", "系統不提供個人化投資建議。"),
    (r"幫我算(?:稅|房地合一|土增稅|契稅|貸款|房貸)|要繳多少稅", "系統不提供個人化稅務或貸款個案試算。"),
)

LISTING_PRICE_RE = re.compile(r"開價|刊登價|掛牌價|591")
TIME_FILTER_RE = re.compile(r"(?:今年|去年|前年|最近\s*\d+\s*(?:個?月|年|季)|11[0-5]\s*年|\d{4}\s*年|Q[1-4]|第[一二三四1-4]季)")

CHINESE_NUM = {"零": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def check_unsupported_request(query_text: str) -> str | None:
    """Return a refusal message if query_text requests guarantees or personal advice."""
    if not query_text:
        return None
    for pattern, reason in UNSUPPORTED_PATTERNS:
        if re.search(pattern, query_text):
            return reason
    return None


def parse_explicit_query(query_text: str) -> dict[str, Any]:
    """Parse explicitly stated fields from natural language without guessing defaults."""
    text = (query_text or "").strip()
    extracted: dict[str, Any] = {
        "districts": [],
        "rooms": None,
        "building_type": None,
        "parking": None,
        "budget_ntd": None,
        "area_min_m2": None,
        "area_max_m2": None,
        "warnings": [],
    }
    if not text:
        return extracted

    # 1. Districts (preserve first-mention order, avoid double-matching substrings)
    found_spans: list[tuple[int, int, str]] = []
    for base in _DISTRICT_BASES:
        full = base + "區"
        # Require 區 for single-char directions (中/東/南/西/北) to avoid false hits like "其中"/"東北"
        pat = re.escape(full) if len(base) == 1 else rf"{re.escape(base)}區?"
        for m in re.finditer(pat, text):
            s, e = m.start(), m.end()
            if any(not (e <= fs or s >= fe) for fs, fe, _ in found_spans):
                continue
            found_spans.append((s, e, full))
    found_spans.sort(key=lambda item: item[0])
    seen_d: set[str] = set()
    for _, _, full in found_spans:
        if full not in seen_d:
            seen_d.add(full)
            extracted["districts"].append(full)

    # 2. Rooms (e.g. 三房, 3房, 2 房)
    m_room = re.search(r"([一二兩三四五六七八九\d])\s*房", text)
    if m_room:
        tok = m_room.group(1)
        extracted["rooms"] = int(tok) if tok.isdigit() else CHINESE_NUM.get(tok)

    # 3. Building type
    if re.search(r"住宅大樓|大樓", text):
        extracted["building_type"] = "住宅大樓"
    elif "華廈" in text:
        extracted["building_type"] = "華廈"
    elif "公寓" in text:
        extracted["building_type"] = "公寓"
    elif "透天" in text:
        extracted["building_type"] = "透天厝"

    # 4. Parking
    if re.search(r"不含車位|無車位|不要車位|沒車位", text):
        extracted["parking"] = "without"
    elif re.search(r"含車位|有車位|附車位", text):
        extracted["parking"] = "with"

    # 5. Budget (e.g. 1,500 萬, 1500萬, 15,000,000 元)
    m_wan = re.search(r"(?:預算|總價|上限|NT\$)?\s*([\d,]+(?:\.\d+)?)\s*萬(?:元)?", text)
    if m_wan:
        val = float(m_wan.group(1).replace(",", ""))
        if val > 0:
            extracted["budget_ntd"] = int(round(val * 10_000))
    else:
        m_ntd = re.search(r"(?:預算|總價|上限|NT\$)\s*([\d,]{5,})\s*元?", text)
        if m_ntd:
            val = int(m_ntd.group(1).replace(",", ""))
            if val > 0:
                extracted["budget_ntd"] = val

    # 6. Area range (m2 / 平方公尺 or 坪)
    m_m2 = re.search(r"(\d+(?:\.\d+)?)\s*[-~～到至]\s*(\d+(?:\.\d+)?)\s*(?:m2|m²|㎡|平方公尺|平米)", text, re.I)
    if m_m2:
        a, b = float(m_m2.group(1)), float(m_m2.group(2))
        extracted["area_min_m2"] = min(a, b)
        extracted["area_max_m2"] = max(a, b)
    else:
        m_ping = re.search(r"(\d+(?:\.\d+)?)\s*[-~～到至]\s*(\d+(?:\.\d+)?)\s*坪", text)
        if m_ping:
            a, b = float(m_ping.group(1)), float(m_ping.group(2))
            extracted["area_min_m2"] = round(min(a, b) * PING_TO_M2, 2)
            extracted["area_max_m2"] = round(max(a, b) * PING_TO_M2, 2)
            extracted["warnings"].append("已將「坪」依 1 坪 = 3.305785 平方公尺換算為登記移轉面積（非室內面積）。")

    # 7. Caveat checks
    if LISTING_PRICE_RE.search(text):
        extracted["warnings"].append("注意：本系統僅使用官方已揭露「成交」紀錄，不包含刊登價／開價（兩者不可混為同一標籤）。")
    if TIME_FILTER_RE.search(text):
        extracted["warnings"].append("注意：因『民國年月』業務語義仍為 UNKNOWN，本版不支援依交易日期篩選，僅於單一鎖定快照內進行描述性比較。")

    return extracted
