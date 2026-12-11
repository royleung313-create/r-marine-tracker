#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
R! Marine — AI 海事哨兵（第一批強化版：PDF 掃描 ＋ 自動精準換算 WGS84 坐標 ＋ 分級寄信）
- 數據源 1（主力）：海事處官方開放數據 CSV（DATA.GOV.HK 繁中／英文）
- 數據源 2（後備）：海事處網頁動態抓取（含 RSS XML 自動探索）
- 數據源 3（兜底）：R! Marine 氣象 Worker 已解析之 mdNotices
- AI 主力：Groq (openai/gpt-oss-120b → openai/gpt-oss-20b)
- AI 後備：Cloudflare Workers AI (@cf/meta/llama-3.3-70b-instruct-fp8-fast → @cf/qwen/qwen3-30b-a3b-fp8)
- 坐標引擎：由 Python 數學精準換算度分／度分秒／十進制 WGS84（含香港水域範圍防呆）
- 匿名寄信：經 Google Apps Script 中轉（公開日誌與倉庫零曝光個人 Email）
"""

import csv
import io
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

HKT = timezone(timedelta(hours=8))

MDN_CSV_URLS = [
    "https://www.mardep.gov.hk/filemanager/notice/tc/marine_department_notice_tc.csv",
    "https://www.mardep.gov.hk/filemanager/notice/en/marine_department_notice_en.csv",
]
MDN_PAGE_URLS = [
    "https://www.mardep.gov.hk/tc/legislation/notices/md-notices/index.html",
    "https://www.mardep.gov.hk/en/legislation/notices/md-notices/index.html",
]
WORKER_FALLBACK_URL = "https://r-marine-api.royyyy.workers.dev"

STATE_PATH = "data/mdn-state.json"
EVENTS_PATH = "data/temp-events.json"

# 增量掃描時只檢查最新 30 份通告，避免 CSV 載入舊年份通告時回頭重掃
RECENT_WINDOW = 30
MAX_SEEN_KEEP = 2000

# 香港水域 WGS84 防呆邊界
HK_LAT_MIN, HK_LAT_MAX = 22.10, 22.60
HK_LON_MIN, HK_LON_MAX = 113.80, 114.45

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept-Language": "zh-HK,zh-TW;q=0.9,en;q=0.8",
}

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
GAS_MAIL_URL = os.environ.get("GAS_MAIL_URL", "").strip()
GAS_MAIL_TOKEN = os.environ.get("GAS_MAIL_TOKEN", "").strip()

TEST_COUNT = int(os.environ.get("TEST_COUNT", "0") or "0")
FORCE_TEST_EMAIL = os.environ.get("FORCE_TEST_EMAIL", "false").lower() == "true"

SYSTEM_PROMPT = """你是香港海事安全分析員，專責閱讀香港海事處佈告（MD Notices）並以繁體中文（香港用語）輸出嚴格 JSON。

分級準則（必須嚴格執行，避免誤報）：
1. "high"（高優先 — 永久界線或海事規則改動）：
   - 設置、撤銷或更改：錨地（特別是危險品錨地）、避風塘、航速限制區、禁區／限制區永久界線、海岸公園、機場進口航道、分道航行制（TSS）、跨海大橋法定淨空高度、VTC 頻道分區。
   - 重要法例／長期航行新規。
2. "medium"（中優先 — 大型臨時封海或大型海上公眾活動）：
   - 維港或主要海域煙花匯演、大型無人機／燈光匯演、維港渡海泳、大型龍舟賽、大型帆船／滑浪風帆賽、大型海上巡遊、大範圍臨時封港或主要航道全面封閉。
   - 若新通告係「取消／改期／修訂」現有生效中嘅大型活動，亦歸為 "medium"，並喺 cancelsNoticeNos 填入被取代嘅舊通告編號。
3. "low"（低優先 — 日常零星工程或一般提示）：
   - 局部海事工程、海底鑽探／地盤勘測、鋪設海底電纜／水管、珊瑚或水質測量、單一碼頭／登岸梯級短暫維修封閉、小型局部限制區（非維港大型活動）、單宗海事意外安全通告、供船隻經營人一般參考。

坐標抽取規則（極重要）：
- 請直接原樣抄錄通告正文中主要限制區／封海區／比賽區的 WGS84 頂點坐標到 rawPolygonCoords，按順時針或原文順序 (A)(B)(C)(D)... 排列，切勿自行心算轉換十進制。
- 若正文沒有列出多邊形頂點坐標（例如只寫「見附圖」），rawPolygonCoords 請回傳空陣列 []。

請只回傳一個合法 JSON 物件（唔要 Markdown 標記、唔要多餘解釋），欄位固定如下：
{
  "priority": "high" | "medium" | "low",
  "category": "permanent_change" | "fireworks" | "drone" | "swim" | "race" | "parade" | "temporary_closure" | "cancellation" | "minor_works" | "safety_advisory",
  "shortBadge": "若為 medium 寫簡短膠囊文字（最多14字，例如：🎆 維港煙花封海），否則留空字串",
  "summary": "繁體中文精簡摘要（60-120字，講清楚做咩、邊度、幾時）",
  "affectedWaters": "受影響水域名稱（例如：維多利亞港中環至灣仔一帶）",
  "timeWindows": [
    {
      "start": "ISO-8601 香港時間（例如 2026-12-31T20:00:00+08:00），如屬永久改動或無明確時段則回傳空陣列 []",
      "end": "ISO-8601 香港時間（例如 2027-01-01T01:00:00+08:00）",
      "note": "時段說明（例如：正日封海／預演／後備日）"
    }
  ],
  "presetZone": "僅當屬常見標準活動區時填 vic_fireworks / wanchai_drone / westk_drone / vic_swim，否則填 null",
  "hasCoordinatesInText": true 或 false,
  "rawPolygonCoords": ["若正文有主要限制區／封海區頂點坐標，逐點原樣抄錄如 22° 17.860' N 114° 10.983' E；否則空陣列 []"],
  "coordinatesSummary": "如為 high 或 medium 且正文有重要 WGS84 坐標，簡潔列出重點；否則留空字串",
  "needsManualMapCheck": true 或 false（若為 high 或 medium，但正文寫『見附圖』或未列出清楚坐標則填 true）,
  "cancelsNoticeNos": ["若此通告取消或取代現有臨時活動，填入對應舊通告編號如 230/2026，否則空陣列 []"]
}
"""


def now_hkt() -> datetime:
    return datetime.now(HKT)


def load_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path: str, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def _normalize_coord_text(text: str) -> str:
    """統一全形與各類度分秒符號，方便正則精準解析。"""
    s = str(text or "")
    replacements = {
        "°": "°", "º": "°", "˚": "°", "度": "°",
        "′": "'", "’": "'", "‘": "'", "`": "'", "´": "'", "分": "'",
        "″": '"', "”": '"', "“": '"', "''": '"', "秒": '"',
        "，": ",", "；": ";", "：": ":", "（": "(", "）": ")",
        "\u00a0": " ", "\u3000": " ",
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    return re.sub(r"\s+", " ", s)


def _in_hk_waters(lat: float, lon: float) -> bool:
    return (HK_LAT_MIN <= lat <= HK_LAT_MAX) and (HK_LON_MIN <= lon <= HK_LON_MAX)


def _dedup_points(points: list) -> list:
    cleaned = []
    for lat, lon in points:
        pt = [round(float(lat), 6), round(float(lon), 6)]
        if not _in_hk_waters(pt[0], pt[1]):
            continue
        if cleaned and abs(cleaned[-1][0] - pt[0]) < 1e-6 and abs(cleaned[-1][1] - pt[1]) < 1e-6:
            continue
        cleaned.append(pt)
    # 若首尾完全相同（閉合多邊形重覆起點），移除尾點由 Leaflet 自動閉合
    if len(cleaned) >= 4 and abs(cleaned[0][0] - cleaned[-1][0]) < 1e-6 and abs(cleaned[0][1] - cleaned[-1][1]) < 1e-6:
        cleaned.pop()
    return cleaned


def extract_hk_wgs84_points(text: str) -> list:
    """
    由文字精準解析香港水域 WGS84 坐標點，回傳 [[lat, lon], ...]（十進制度）。
    支援格式：
    1) 度分秒 DMS：22° 17' 51.6" N 114° 10' 58.9" E ／ 北緯 22度17分51.6秒 東經 114度10分58.9秒
    2) 度十進分 DDM（海事處最常用）：22° 17.860' N 114° 10.983' E ／ 北緯 22° 17.860' 東經 114° 10.983'
    3) 十進制度 DD：22.29767° N 114.18305° E 或 22.29767, 114.18305
    """
    s = _normalize_coord_text(text)
    if not s:
        return []

    found = []

    # 1) 度分秒 DMS（例：22° 17' 51.6" N 114° 10' 58.9" E 或 北緯 22° 17' 51.6" 東經 114° 10' 58.9"）
    pat_dms = re.compile(
        r"(?:北緯|N)?\s*(22)\s*°\s*(\d{1,2})\s*'\s*(\d{1,2}(?:\.\d+)?)\s*\"?\s*(?:N|北緯)?"
        r"[\s,;、/及與and-]*"
        r"(?:東經|E)?\s*(11[34])\s*°\s*(\d{1,2})\s*'\s*(\d{1,2}(?:\.\d+)?)\s*\"?\s*(?:E|東經)?",
        re.I,
    )
    for m in pat_dms.finditer(s):
        lat_d, lat_m, lat_s = int(m.group(1)), int(m.group(2)), float(m.group(3))
        lon_d, lon_m, lon_s = int(m.group(4)), int(m.group(5)), float(m.group(6))
        if lat_m < 60 and lat_s < 60 and lon_m < 60 and lon_s < 60:
            lat = lat_d + lat_m / 60.0 + lat_s / 3600.0
            lon = lon_d + lon_m / 60.0 + lon_s / 3600.0
            if _in_hk_waters(lat, lon):
                found.append((m.start(), lat, lon))

    # 2) 度十進分 DDM（海事處佈告標準格式：22° 17.860' N 114° 10.983' E）
    if not found:
        pat_ddm = re.compile(
            r"(?:北緯|N)?\s*(22)\s*°\s*(\d{1,2}(?:\.\d+)?)\s*'?\s*(?:N|北緯)?"
            r"[\s,;、/及與and-]*"
            r"(?:東經|E)?\s*(11[34])\s*°\s*(\d{1,2}(?:\.\d+)?)\s*'?\s*(?:E|東經)?",
            re.I,
        )
        for m in pat_ddm.finditer(s):
            lat_d, lat_m = int(m.group(1)), float(m.group(2))
            lon_d, lon_m = int(m.group(3)), float(m.group(4))
            if lat_m < 60 and lon_m < 60:
                lat = lat_d + lat_m / 60.0
                lon = lon_d + lon_m / 60.0
                if _in_hk_waters(lat, lon):
                    found.append((m.start(), lat, lon))

    # 3) 十進制度 DD（例：22.29767, 114.18305）
    if not found:
        pat_dd = re.compile(
            r"(?:北緯|N)?\s*(22\.\d{3,7})\s*°?\s*(?:N|北緯)?"
            r"[\s,;、/]+"
            r"(?:東經|E)?\s*(11[34]\.\d{3,7})\s*°?\s*(?:E|東經)?",
            re.I,
        )
        for m in pat_dd.finditer(s):
            lat, lon = float(m.group(1)), float(m.group(2))
            if _in_hk_waters(lat, lon):
                found.append((m.start(), lat, lon))

    found.sort(key=lambda x: x[0])
    return _dedup_points([(lat, lon) for _, lat, lon in found])


def resolve_event_geometry(raw_coord_list: list, coord_summary: str, pdf_text: str, preset_zone):
    """
    混合精準解析策略（不靠 AI 心算）：
    1. 優先解析 AI 原樣抄錄的 rawPolygonCoords（最能聚焦主要封海區頂點）
    2. 其次解析 coordinatesSummary
    3. 最後直接掃描 PDF 原文
    """
    polygon = []

    if isinstance(raw_coord_list, list) and raw_coord_list:
        joined = " ; ".join(str(x) for x in raw_coord_list if str(x).strip())
        polygon = extract_hk_wgs84_points(joined)

    if len(polygon) < 3 and coord_summary:
        pts_sum = extract_hk_wgs84_points(coord_summary)
        if len(pts_sum) > len(polygon):
            polygon = pts_sum

    if len(polygon) < 3 and pdf_text:
        pts_pdf = extract_hk_wgs84_points(pdf_text)
        # 防止把過多零散測點（例如 30 個獨立鑽探點）誤當單一多邊形
        if 3 <= len(pts_pdf) <= 20:
            polygon = pts_pdf
        elif not polygon and 1 <= len(pts_pdf) <= 2:
            polygon = pts_pdf

    center = None
    if polygon:
        avg_lat = round(sum(p[0] for p in polygon) / len(polygon), 6)
        avg_lon = round(sum(p[1] for p in polygon) / len(polygon), 6)
        center = [avg_lat, avg_lon]

    if len(polygon) >= 3:
        coord_source = "wgs84_polygon"
    elif len(polygon) >= 1:
        coord_source = "wgs84_point"
    elif preset_zone:
        coord_source = "preset_approx"
    else:
        coord_source = "none"

    return polygon, center, coord_source


def extract_notice_no(text: str, pdf_url: str = "") -> str:
    """從文字或 PDF 檔名（如 mdn26219c.pdf）提取標準通告編號 N/YYYY。"""
    m = re.search(r"\b(\d{1,4})\s*/\s*(20\d{2})\b", text or "")
    if m:
        return f"{int(m.group(1))}/{m.group(2)}"
    m2 = re.search(r"mdn(\d{2})(\d{3,4})", pdf_url or "", re.I)
    if m2:
        year = 2000 + int(m2.group(1))
        num = int(m2.group(2))
        return f"{num}/{year}"
    return ""


def notice_sort_key(item: dict):
    m = re.match(r"^(\d+)/(\d{4})$", str(item.get("noticeNo", "")))
    if m:
        return (int(m.group(2)), int(m.group(1)))
    return (0, 0)


def normalize_and_sort_notices(raw_list: list) -> list:
    dedup = {}
    for item in raw_list:
        no = str(item.get("noticeNo") or "").strip()
        pdf_url = str(item.get("pdfUrl") or "").strip()
        if not no or not pdf_url:
            continue
        if no not in dedup:
            dedup[no] = {
                "noticeNo": no,
                "date": str(item.get("date") or "").strip(),
                "title": re.sub(r"\s*PDF\s*$", "", str(item.get("title") or "").strip(), flags=re.I).strip() or f"海事處佈告 {no}",
                "pdfUrl": pdf_url,
            }
    return sorted(dedup.values(), key=notice_sort_key, reverse=True)


def fetch_from_official_csv() -> list:
    """主力數據源：海事處官方開放數據 CSV（DATA.GOV.HK 實時同步）。"""
    for csv_url in MDN_CSV_URLS:
        try:
            r = requests.get(csv_url, headers=HTTP_HEADERS, timeout=25)
            r.raise_for_status()
            text = r.content.decode("utf-8-sig", errors="replace")
            rows = list(csv.reader(io.StringIO(text)))
            if len(rows) < 2:
                print(f"[MDN CSV] Too few rows ({len(rows)}) from {csv_url}")
                continue

            headers = [h.strip().lower() for h in rows[0]]
            idx_date = next((i for i, h in enumerate(headers) if any(k in h for k in ("日期", "date"))), -1)
            idx_no = next((i for i, h in enumerate(headers) if any(k in h for k in ("編號", "number", "no"))), -1)
            idx_title = next((i for i, h in enumerate(headers) if any(k in h for k in ("標題", "title", "subject"))), -1)
            idx_url = next((i for i, h in enumerate(headers) if any(k in h for k in ("網址", "連結", "url", "link"))), -1)

            raw_items = []
            for row in rows[1:]:
                if not row or not any(c.strip() for c in row):
                    continue
                cells = [c.strip() for c in row]

                pdf_url = cells[idx_url] if (0 <= idx_url < len(cells)) else ""
                if not re.search(r"\.pdf(\?|$)", pdf_url, re.I):
                    pdf_url = next((c for c in cells if re.search(r"https?://.*\.pdf(\?|$)", c, re.I)), "")
                if not pdf_url:
                    continue
                pdf_url = urljoin("https://www.mardep.gov.hk/", pdf_url)

                no_cell = cells[idx_no] if (0 <= idx_no < len(cells)) else ""
                notice_no = extract_notice_no(no_cell, pdf_url) or extract_notice_no(" ".join(cells), pdf_url)
                if not notice_no:
                    continue

                date_str = cells[idx_date] if (0 <= idx_date < len(cells)) else ""
                if not date_str:
                    date_str = next((c for c in cells if re.search(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}", c)), "")

                title = cells[idx_title] if (0 <= idx_title < len(cells)) else ""
                if not title:
                    candidates = [
                        c for c in cells
                        if c and c != date_str and c != no_cell and not c.lower().startswith("http")
                    ]
                    title = max(candidates, key=len) if candidates else f"海事處佈告 {notice_no}"

                raw_items.append({
                    "noticeNo": notice_no,
                    "date": date_str,
                    "title": title,
                    "pdfUrl": pdf_url,
                })

            notices = normalize_and_sort_notices(raw_items)
            if notices:
                print(f"[MDN CSV] Loaded {len(notices)} notices from {csv_url} (latest: {notices[0]['noticeNo']})")
                return notices
            print(f"[MDN CSV] Parsed 0 notices from {csv_url} (headers={headers})")
        except Exception as e:
            print(f"[MDN CSV] Failed {csv_url}: {e}")
    return []


def parse_rss_xml(xml_bytes: bytes, base_url: str) -> list:
    root = ET.fromstring(xml_bytes)
    raw_items = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        desc = (item.findtext("description") or "").strip()
        pdf_url = link
        if not re.search(r"\.pdf(\?|$)", pdf_url, re.I):
            m_pdf = re.search(r"https?://[^\s\"'<>]+\.pdf", desc, re.I)
            if m_pdf:
                pdf_url = m_pdf.group(0)
        if not pdf_url or not re.search(r"\.pdf(\?|$)", pdf_url, re.I):
            continue
        pdf_url = urljoin(base_url, pdf_url)
        notice_no = extract_notice_no(f"{title} {desc}", pdf_url)
        if notice_no:
            raw_items.append({
                "noticeNo": notice_no,
                "date": pub_date,
                "title": title,
                "pdfUrl": pdf_url,
            })
    return normalize_and_sort_notices(raw_items)


def fetch_from_html_or_rss() -> list:
    """後備數據源：掃描海事處佈告網頁內嘅 PDF 連結或自動探索頁內 RSS XML。"""
    for page_url in MDN_PAGE_URLS:
        try:
            r = requests.get(page_url, headers=HTTP_HEADERS, timeout=25)
            r.raise_for_status()
            r.encoding = "utf-8"
            soup = BeautifulSoup(r.text, "html.parser")

            raw_items = []
            for a in soup.find_all("a", href=re.compile(r"\.pdf(\?|$)", re.I)):
                pdf_url = urljoin(page_url, a.get("href", "").strip())
                if "mdn" not in pdf_url.lower() and "notice" not in pdf_url.lower():
                    continue
                parent_txt = " ".join(a.parent.get_text(" ", strip=True).split()) if a.parent else ""
                notice_no = extract_notice_no(parent_txt, pdf_url)
                if not notice_no:
                    continue
                title = re.sub(r"\s*PDF\s*$", "", a.get_text(" ", strip=True), flags=re.I).strip()
                m_date = re.search(r"(\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}\s+[A-Za-z]{3}\s+\d{4}|\d{4}[-/]\d{1,2}[-/]\d{1,2})", parent_txt)
                raw_items.append({
                    "noticeNo": notice_no,
                    "date": m_date.group(1) if m_date else "",
                    "title": title,
                    "pdfUrl": pdf_url,
                })

            notices = normalize_and_sort_notices(raw_items)
            if notices:
                print(f"[MDN HTML] Loaded {len(notices)} notices from {page_url} (latest: {notices[0]['noticeNo']})")
                return notices

            for a in soup.find_all("a", href=re.compile(r"(rss|\.xml)", re.I)):
                rss_url = urljoin(page_url, a.get("href", "").strip())
                try:
                    rr = requests.get(rss_url, headers=HTTP_HEADERS, timeout=20)
                    rr.raise_for_status()
                    rss_notices = parse_rss_xml(rr.content, rss_url)
                    if rss_notices:
                        print(f"[MDN RSS] Loaded {len(rss_notices)} notices from {rss_url} (latest: {rss_notices[0]['noticeNo']})")
                        return rss_notices
                except Exception as re_err:
                    print(f"[MDN RSS] Skip {rss_url}: {re_err}")
        except Exception as e:
            print(f"[MDN HTML] Failed {page_url}: {e}")
    return []


def fetch_from_worker_fallback() -> list:
    """兜底數據源：向 R! Marine 現有 Cloudflare Worker 讀取已整理之 mdNotices。"""
    try:
        r = requests.get(WORKER_FALLBACK_URL, headers=HTTP_HEADERS, timeout=25)
        r.raise_for_status()
        data = r.json()
        md_list = ((data.get("hko") or {}).get("mdNotices")) or []
        raw_items = []
        for item in md_list:
            link = str(item.get("link") or "").strip()
            title = str(item.get("title") or "").strip()
            date_str = str(item.get("date") or "").strip()
            notice_no = extract_notice_no(title, link)
            if notice_no and link:
                raw_items.append({
                    "noticeNo": notice_no,
                    "date": date_str,
                    "title": title,
                    "pdfUrl": link,
                })
        notices = normalize_and_sort_notices(raw_items)
        if notices:
            print(f"[MDN Worker] Loaded {len(notices)} notices from Worker fallback (latest: {notices[0]['noticeNo']})")
            return notices
    except Exception as e:
        print(f"[MDN Worker] Fallback failed: {e}")
    return []


def fetch_mdn_list() -> list:
    """三層備援抓取海事處佈告列表，回傳由新到舊排序的清單。"""
    for fn in (fetch_from_official_csv, fetch_from_html_or_rss, fetch_from_worker_fallback):
        notices = fn()
        if notices:
            return notices
    raise RuntimeError("All 3 MDN index sources (Official CSV, HTML/RSS, Worker fallback) returned 0 notices.")


def extract_pdf_text(pdf_url: str):
    """下載 PDF 並抽取純文字（最多取前 8 頁，截斷於 12,000 字元以節省 Token）。"""
    r = requests.get(pdf_url, headers=HTTP_HEADERS, timeout=30)
    r.raise_for_status()
    reader = PdfReader(io.BytesIO(r.content))
    pages_text = []
    for idx, page in enumerate(reader.pages[:8]):
        try:
            txt = page.extract_text() or ""
            if txt.strip():
                pages_text.append(f"--- Page {idx + 1} ---\n{txt.strip()}")
        except Exception:
            continue
    full_text = "\n\n".join(pages_text).strip()
    has_map_hint = (
        len(full_text) < 180
        or bool(re.search(r"(附圖|附錄圖|圖則|attached\s+plan|drawing\s+attached)", full_text, re.I))
    )
    return full_text[:12000], has_map_hint


def parse_json_from_llm(raw_text: str) -> dict:
    txt = (raw_text or "").strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.I)
    txt = re.sub(r"\s*```$", "", txt)
    start = txt.find("{")
    end = txt.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("No JSON object found in AI response")
    return json.loads(txt[start:end + 1])


def call_groq(user_prompt: str) -> tuple:
    """使用 Groq 免費層現行主力模型（openai/gpt-oss-120b → openai/gpt-oss-20b）。"""
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY not configured")
    url = "https://api.groq.com/openai/v1/chat/completions"
    models = [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
    ]
    last_err = None
    for model in models:
        try:
            payload = {
                "model": model,
                "temperature": 0.1,
                "reasoning_effort": "low",
                "max_completion_tokens": 2048,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
            }
            r = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {GROQ_API_KEY}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=45,
            )
            if not r.ok:
                detail = r.text[:220].replace("\n", " ")
                raise RuntimeError(f"HTTP {r.status_code} ({model}): {detail}")
            content = r.json()["choices"][0]["message"]["content"]
            return parse_json_from_llm(content), f"groq ({model})"
        except Exception as e:
            last_err = e
            print(f"[AI] Groq ({model}) failed: {e}")
    raise RuntimeError(f"Groq all models failed: {last_err}")


def call_cf_workers_ai(user_prompt: str) -> tuple:
    if not CF_ACCOUNT_ID or not CF_API_TOKEN:
        raise RuntimeError("Cloudflare Workers AI credentials not configured")
    models = [
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        "@cf/qwen/qwen3-30b-a3b-fp8",
    ]
    last_err = None
    for model in models:
        try:
            url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/{model}"
            payload = {
                "temperature": 0.1,
                "max_tokens": 1400,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
            }
            r = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {CF_API_TOKEN}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=60,
            )
            r.raise_for_status()
            data = r.json()
            result = data.get("result") or {}
            content = result.get("response")
            if not content and isinstance(result.get("choices"), list) and result["choices"]:
                content = result["choices"][0].get("message", {}).get("content", "")
            if isinstance(content, dict):
                return content, "cloudflare-workers-ai"
            return parse_json_from_llm(str(content or "")), "cloudflare-workers-ai"
        except Exception as e:
            last_err = e
            print(f"[AI] Workers AI fallback ({model}) failed: {e}")
    raise RuntimeError(f"Workers AI failed: {last_err}")


def analyze_notice(notice: dict, pdf_text: str, has_map_hint: bool, active_events: list):
    active_brief = [
        {"noticeNo": ev.get("noticeNo"), "title": ev.get("title"), "shortBadge": ev.get("shortBadge")}
        for ev in active_events
    ]
    user_prompt = (
        f"今日香港日期：{now_hkt().strftime('%Y-%m-%d %H:%M +08:00')}\n"
        f"通告編號：{notice['noticeNo']}\n"
        f"發出日期：{notice['date']}\n"
        f"通告標題：{notice['title']}\n"
        f"系統偵測附圖提示：{'是' if has_map_hint else '否'}\n"
        f"目前生效中臨時活動清單（供核對有冇取消或改期）：{json.dumps(active_brief, ensure_ascii=False)}\n\n"
        f"通告 PDF 內容：\n{pdf_text or '(無法抽取文字，可能為純圖像 PDF)'}"
    )

    try:
        res, provider = call_groq(user_prompt)
    except Exception as e:
        print(f"[AI] Groq unavailable for {notice['noticeNo']} ({e}); switching to Cloudflare Workers AI")
        res, provider = call_cf_workers_ai(user_prompt)

    priority = str(res.get("priority", "low")).lower().strip()
    if priority not in ("high", "medium", "low"):
        priority = "low"

    tw = res.get("timeWindows")
    if not isinstance(tw, list):
        tw = []

    cancels = res.get("cancelsNoticeNos")
    if not isinstance(cancels, list):
        cancels = []

    preset_zone = res.get("presetZone") if res.get("presetZone") in (
        "vic_fireworks", "wanchai_drone", "westk_drone", "vic_swim"
    ) else None

    raw_coords = res.get("rawPolygonCoords") if isinstance(res.get("rawPolygonCoords"), list) else []
    coord_summary = str(res.get("coordinatesSummary", "")).strip()

    polygon, center, coord_source = ([], None, "none")
    if priority in ("high", "medium"):
        polygon, center, coord_source = resolve_event_geometry(raw_coords, coord_summary, pdf_text, preset_zone)

    return {
        "noticeNo": notice["noticeNo"],
        "date": notice["date"],
        "title": notice["title"],
        "pdfUrl": notice["pdfUrl"],
        "priority": priority,
        "category": str(res.get("category", "minor_works")),
        "shortBadge": str(res.get("shortBadge", "")).strip()[:24],
        "summary": str(res.get("summary", "")).strip(),
        "affectedWaters": str(res.get("affectedWaters", "")).strip(),
        "timeWindows": tw,
        "presetZone": preset_zone,
        "hasCoordinatesInText": bool(res.get("hasCoordinatesInText", False)) or (len(polygon) > 0),
        "coordinatesSummary": coord_summary,
        "polygon": polygon,
        "center": center,
        "coordSource": coord_source,
        "needsManualMapCheck": bool(res.get("needsManualMapCheck", False)) or (has_map_hint and priority in ("high", "medium")),
        "cancelsNoticeNos": [str(x).strip() for x in cancels if str(x).strip()],
        "aiProvider": provider,
        "analyzedAt": now_hkt().isoformat(timespec="seconds"),
    }


def is_event_expired(ev: dict, ref_now: datetime) -> bool:
    windows = ev.get("timeWindows") or []
    valid_ends = []
    for w in windows:
        end_str = str(w.get("end") or w.get("start") or "").strip()
        if not end_str:
            continue
        try:
            dt = datetime.fromisoformat(end_str.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=HKT)
            valid_ends.append(dt)
        except Exception:
            continue
    if valid_ends:
        return max(valid_ends) < (ref_now - timedelta(hours=6))
    analyzed = str(ev.get("analyzedAt") or "")
    try:
        adt = datetime.fromisoformat(analyzed)
        if adt.tzinfo is None:
            adt = adt.replace(tzinfo=HKT)
        return adt < (ref_now - timedelta(days=10))
    except Exception:
        return False


def build_email_payload(alerts: list, all_results: list, is_test_only: bool):
    highs = [a for a in alerts if a["priority"] == "high"]
    mediums = [a for a in alerts if a["priority"] == "medium"]

    if is_test_only:
        subject = f"🧪 [R! Marine] 海事哨兵試跑報告（掃描 {len(all_results)} 份 · 無高/中優先改動）"
    else:
        parts = []
        if highs:
            parts.append(f"🔴 永久改動 {len(highs)}")
        if mediums:
            parts.append(f"🎆 臨時封海/活動 {len(mediums)}")
        subject = f"[R! Marine] 海事哨兵警報：{' · '.join(parts)}"

    items_to_show = alerts if alerts else all_results
    text_lines = [
        f"R! Marine 海事哨兵報告（{now_hkt().strftime('%Y-%m-%d %H:%M HKT')}）",
        "=" * 46,
    ]
    html_cards = []

    badge_map = {
        "high": ("🔴 高優先｜永久界線／規則改動", "#dc2626", "#fef2f2"),
        "medium": ("🟠 中優先｜大型臨時封海／活動", "#d97706", "#fffbeb"),
        "low": ("⚪ 低優先｜一般工程／參考（試跑檢視）", "#475569", "#f8fafc"),
    }

    for item in items_to_show:
        label, border_col, bg_col = badge_map.get(item["priority"], badge_map["low"])
        tw_strs = []
        for w in item.get("timeWindows") or []:
            s = w.get("start", "")
            e = w.get("end", "")
            n = w.get("note", "")
            tw_strs.append(f"{s} 至 {e}" + (f"（{n}）" if n else ""))
        tw_text = "；".join(tw_strs) if tw_strs else "詳見官方 PDF"

        poly_pts = item.get("polygon") or []
        geo_note = (
            f"已精準換算 {len(poly_pts)} 個 WGS84 地圖頂點"
            if len(poly_pts) >= 3 else (
                f"已定位 {len(poly_pts)} 個坐標點"
                if len(poly_pts) >= 1 else (
                    f"套用預設區：{item['presetZone']}"
                    if item.get("presetZone") else "無正文坐標（前端僅提供 PDF）"
                )
            )
        )

        text_lines.append(
            f"\n[{label}] {item['noticeNo']} {item['title']}\n"
            f"發出日期：{item['date']}\n"
            f"摘要：{item['summary']}\n"
            f"受影響水域：{item['affectedWaters'] or '-'}\n"
            f"時段：{tw_text}\n"
            f"地圖坐標：{geo_note}\n"
            f"PDF：{item['pdfUrl']}"
        )

        map_warn_html = (
            "<div style='margin-top:8px;padding:6px 10px;background:#fef3c7;border-radius:6px;color:#92400e;font-size:12px;'>"
            "⚠️ 通告可能附帶海圖／附圖，建議點開官方 PDF 人手核對界線。</div>"
            if item.get("needsManualMapCheck") else ""
        )
        coord_html = (
            f"<div style='margin-top:6px;font-size:12px;color:#334155;'><b>坐標重點：</b>{item['coordinatesSummary']}</div>"
            if item.get("coordinatesSummary") else ""
        )
        geo_badge_col = "#047857" if len(poly_pts) >= 3 else "#0369a1"
        geo_badge_bg = "#d1fae5" if len(poly_pts) >= 3 else "#e0f2fe"
        geo_html = (
            f"<span style='display:inline-block;margin-left:6px;padding:2px 7px;border-radius:999px;background:{geo_badge_bg};color:{geo_badge_col};font-size:11px;'>📍 {geo_note}</span>"
            if item["priority"] in ("high", "medium") else ""
        )

        html_cards.append(
            f"<div style='border:1px solid {border_col};border-left:5px solid {border_col};background:{bg_col};border-radius:10px;padding:14px;margin-bottom:14px;'>"
            f"<div style='font-size:12px;font-weight:700;color:{border_col};margin-bottom:4px;'>{label}{geo_html}</div>"
            f"<div style='font-size:16px;font-weight:800;color:#0f172a;margin-bottom:6px;'>{item['noticeNo']}｜{item['title']}</div>"
            f"<div style='font-size:13px;color:#1e293b;line-height:1.6;'>{item['summary']}</div>"
            f"<div style='margin-top:8px;font-size:12.5px;color:#334155;'><b>受影響水域：</b>{item['affectedWaters'] or '見原文'}</div>"
            f"<div style='margin-top:4px;font-size:12.5px;color:#334155;'><b>生效時段：</b>{tw_text}</div>"
            f"{coord_html}{map_warn_html}"
            f"<div style='margin-top:10px;'>"
            f"<a href='{item['pdfUrl']}' style='display:inline-block;padding:7px 14px;background:#0f172a;color:#ffffff;text-decoration:none;border-radius:6px;font-size:12.5px;font-weight:700;'>📄 開啟海事處官方 PDF</a>"
            f"<span style='margin-left:10px;font-size:11px;color:#64748b;'>分析引擎：{item['aiProvider']} · 發出：{item['date']}</span>"
            f"</div></div>"
        )

    html_body = (
        "<div style='font-family:-apple-system,BlinkMacSystemFont,PingFang HK,Noto Sans TC,sans-serif;max-width:640px;margin:0 auto;padding:12px;color:#0f172a;'>"
        f"<h2 style='margin:0 0 12px;font-size:18px;'>🚨 R! Marine 海事哨兵報告</h2>"
        f"<p style='margin:0 0 14px;font-size:12.5px;color:#64748b;'>掃描時間：{now_hkt().strftime('%Y-%m-%d %H:%M HKT')}｜共檢查 {len(all_results)} 份通告</p>"
        + "".join(html_cards)
        + "<p style='font-size:11px;color:#94a3b8;margin-top:16px;'>此電郵由 R! Marine 海事哨兵自動經 GAS 匿名中轉寄出。</p></div>"
    )
    return subject, "\n".join(text_lines), html_body


def send_via_gas(subject: str, text_body: str, html_body: str):
    if not GAS_MAIL_URL or not GAS_MAIL_TOKEN:
        print("[Mail] Skipped: GAS mail relay secrets not configured.")
        return False
    payload = {
        "token": GAS_MAIL_TOKEN,
        "subject": subject,
        "textBody": text_body,
        "htmlBody": html_body,
    }
    r = requests.post(GAS_MAIL_URL, json=payload, timeout=30)
    r.raise_for_status()
    res = r.json()
    if not res.get("ok"):
        raise RuntimeError(f"GAS relay returned error: {res.get('error', 'unknown')}")
    print("[Mail] Alert email dispatched via GAS relay successfully.")
    return True


def main():
    state = load_json(STATE_PATH, {"seen": [], "lastRunAt": ""})
    events_doc = load_json(EVENTS_PATH, {"updatedAt": "", "events": []})
    seen_list = list(state.get("seen") or [])
    seen_set = set(seen_list)
    active_events = [
        ev for ev in (events_doc.get("events") or [])
        if not is_event_expired(ev, now_hkt())
    ]

    notices = fetch_mdn_list()
    is_bootstrap = (len(seen_set) == 0 and TEST_COUNT == 0)

    if TEST_COUNT > 0:
        to_process = notices[:TEST_COUNT]
        print(f"[Mode] Manual test scan of latest {len(to_process)} notices.")
    elif is_bootstrap:
        to_process = notices[:3]
        for older in notices[3:]:
            if older["noticeNo"] not in seen_set:
                seen_list.append(older["noticeNo"])
                seen_set.add(older["noticeNo"])
        print(f"[Mode] First-run bootstrap: analyzing latest {len(to_process)}, marking {max(0, len(notices) - 3)} older notices as seen.")
    else:
        # 只從最新 RECENT_WINDOW 份通告入面搵未讀，永唔回頭重掃舊年份通告
        to_process = [n for n in notices[:RECENT_WINDOW] if n["noticeNo"] not in seen_set][:12]
        print(f"[Mode] Incremental scan (latest {RECENT_WINDOW}): {len(to_process)} unread notice(s).")

    results = []
    alerts = []

    for notice in to_process:
        no = notice["noticeNo"]
        try:
            pdf_text, has_map_hint = extract_pdf_text(notice["pdfUrl"])
            analyzed = analyze_notice(notice, pdf_text, has_map_hint, active_events)
            results.append(analyzed)
            print(
                f"[Analyzed] {no} -> priority={analyzed['priority']}, category={analyzed['category']}, "
                f"geo={analyzed['coordSource']}({len(analyzed['polygon'])}pts), engine={analyzed['aiProvider']}"
            )

            if analyzed["priority"] in ("high", "medium"):
                alerts.append(analyzed)

            if analyzed["cancelsNoticeNos"]:
                cancel_set = set(analyzed["cancelsNoticeNos"])
                active_events = [ev for ev in active_events if ev.get("noticeNo") not in cancel_set]

            if analyzed["priority"] == "medium" and analyzed["category"] != "cancellation":
                active_events = [ev for ev in active_events if ev.get("noticeNo") != no]
                active_events.insert(0, {
                    "noticeNo": no,
                    "date": analyzed["date"],
                    "title": analyzed["title"],
                    "category": analyzed["category"],
                    "shortBadge": analyzed["shortBadge"] or f"⚠️ {analyzed['title'][:10]}",
                    "summary": analyzed["summary"],
                    "affectedWaters": analyzed["affectedWaters"],
                    "timeWindows": analyzed["timeWindows"],
                    "presetZone": analyzed["presetZone"],
                    "polygon": analyzed["polygon"],
                    "center": analyzed["center"],
                    "coordSource": analyzed["coordSource"],
                    "coordinatesSummary": analyzed["coordinatesSummary"],
                    "needsManualMapCheck": analyzed["needsManualMapCheck"],
                    "pdfUrl": analyzed["pdfUrl"],
                    "analyzedAt": analyzed["analyzedAt"],
                })

            if no not in seen_set:
                seen_list.insert(0, no)
                seen_set.add(no)
        except Exception as e:
            print(f"[Error] Failed processing {no}: {e}")

    if alerts:
        subj, tb, hb = build_email_payload(alerts, results, is_test_only=False)
        send_via_gas(subj, tb, hb)
    elif FORCE_TEST_EMAIL and results:
        subj, tb, hb = build_email_payload([], results, is_test_only=True)
        send_via_gas(subj, tb, hb)
    else:
        print(f"[Mail] No high/medium alerts ({len(results)} analyzed). No email sent.")

    state["seen"] = seen_list[:MAX_SEEN_KEEP]
    state["lastRunAt"] = now_hkt().isoformat(timespec="seconds")
    save_json(STATE_PATH, state)

    events_doc["updatedAt"] = now_hkt().isoformat(timespec="seconds")
    events_doc["events"] = [ev for ev in active_events if not is_event_expired(ev, now_hkt())]
    save_json(EVENTS_PATH, events_doc)
    print(f"[Done] State saved ({len(state['seen'])} seen), active temp events: {len(events_doc['events'])}.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[Fatal] {exc}")
        sys.exit(1)
