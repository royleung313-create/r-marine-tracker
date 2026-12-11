#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
R! Marine — AI 海事哨兵（第一批：每日自動掃描海事處通告 PDF ＋ 分級寄信）
- 主力 AI：Groq (llama-3.3-70b-versatile)
- 後備 AI：Cloudflare Workers AI (@cf/meta/llama-3.3-70b-instruct-fp8-fast)
- 匿名寄信：經 Google Apps Script 中轉（公開日誌與倉庫零曝光個人 Email）
"""

import io
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

HKT = timezone(timedelta(hours=8))

MDN_TC_URL = "https://www.mardep.gov.hk/tc/legislation/notices/md-notices/index.html"
MDN_EN_URL = "https://www.mardep.gov.hk/en/legislation/notices/md-notices/index.html"
STATE_PATH = "data/mdn-state.json"
EVENTS_PATH = "data/temp-events.json"

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; R-Marine-Sentinel/1.0)"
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
   - 維港或主要海域煙花匯演、大型無人機／燈光匯演、維港渡海泳、大型龍舟賽、大型海上巡遊、大範圍臨時封港或主要航道全面封閉。
   - 若新通告係「取消／改期／修訂」現有生效中嘅大型活動，亦歸為 "medium"，並喺 cancelsNoticeNos 填入被取代嘅舊通告編號。
3. "low"（低優先 — 日常零星工程或一般提示）：
   - 局部海事工程、海底鑽探／地盤勘測、鋪設海底電纜／水管、珊瑚或水質測量、單一碼頭／登岸梯級短暫維修封閉、小型局部限制區（非維港大型活動）、單宗海事意外安全通告、供船隻經營人一般參考。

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


def fetch_mdn_list():
    """抓取海事處佈告首頁列表，回傳 [{noticeNo, date, title, pdfUrl}, ...]（由最新到舊）。"""
    last_err = None
    for page_url in (MDN_TC_URL, MDN_EN_URL):
        try:
            r = requests.get(page_url, headers=HTTP_HEADERS, timeout=25)
            r.raise_for_status()
            r.encoding = "utf-8"
            soup = BeautifulSoup(r.text, "html.parser")
            notices = []
            seen_nos = set()

            for tr in soup.find_all("tr"):
                a = tr.find("a", href=re.compile(r"\.pdf(\?|$)", re.I))
                if not a:
                    continue
                row_text = " ".join(tr.get_text(" ", strip=True).split())
                m_no = re.search(r"\b(\d{1,4}/\d{4})\b", row_text)
                if not m_no:
                    continue
                notice_no = m_no.group(1)
                if notice_no in seen_nos:
                    continue
                seen_nos.add(notice_no)

                tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                date_str = tds[0] if len(tds) >= 1 else ""
                title = re.sub(r"\s*PDF\s*$", "", a.get_text(" ", strip=True), flags=re.I).strip()
                if not title and len(tds) >= 3:
                    title = re.sub(r"\s*PDF\s*$", "", tds[2], flags=re.I).strip()
                pdf_url = urljoin(page_url, a.get("href", "").strip())

                notices.append({
                    "noticeNo": notice_no,
                    "date": date_str,
                    "title": title,
                    "pdfUrl": pdf_url,
                })

            if notices:
                print(f"[MDN] Fetched {len(notices)} notices from {page_url}")
                return notices
        except Exception as e:
            last_err = e
            print(f"[MDN] Fetch failed for {page_url}: {e}")

    raise RuntimeError(f"Unable to fetch MDN index: {last_err}")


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


def call_groq(user_prompt: str) -> dict:
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY not configured")
    url = "https://api.groq.com/openai/v1/chat/completions"
    payload = {
        "model": "llama-3.3-70b-versatile",
        "temperature": 0.1,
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
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    return parse_json_from_llm(content)


def call_cf_workers_ai(user_prompt: str) -> dict:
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
                "max_tokens": 1200,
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
                return content
            return parse_json_from_llm(str(content or ""))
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

    provider = "groq"
    try:
        res = call_groq(user_prompt)
    except Exception as e:
        print(f"[AI] Groq failed for {notice['noticeNo']} ({e}); switching to Cloudflare Workers AI")
        provider = "cloudflare-workers-ai"
        res = call_cf_workers_ai(user_prompt)

    priority = str(res.get("priority", "low")).lower().strip()
    if priority not in ("high", "medium", "low"):
        priority = "low"

    tw = res.get("timeWindows")
    if not isinstance(tw, list):
        tw = []

    cancels = res.get("cancelsNoticeNos")
    if not isinstance(cancels, list):
        cancels = []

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
        "presetZone": res.get("presetZone") if res.get("presetZone") in ("vic_fireworks", "wanchai_drone", "westk_drone", "vic_swim") else None,
        "hasCoordinatesInText": bool(res.get("hasCoordinatesInText", False)),
        "coordinatesSummary": str(res.get("coordinatesSummary", "")).strip(),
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

        text_lines.append(
            f"\n[{label}] {item['noticeNo']} {item['title']}\n"
            f"發出日期：{item['date']}\n"
            f"摘要：{item['summary']}\n"
            f"受影響水域：{item['affectedWaters'] or '-'}\n"
            f"時段：{tw_text}\n"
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
        preset_html = (
            f"<span style='display:inline-block;margin-left:6px;padding:2px 7px;border-radius:999px;background:#e0f2fe;color:#0369a1;font-size:11px;'>預設區：{item['presetZone']}</span>"
            if item.get("presetZone") else ""
        )

        html_cards.append(
            f"<div style='border:1px solid {border_col};border-left:5px solid {border_col};background:{bg_col};border-radius:10px;padding:14px;margin-bottom:14px;'>"
            f"<div style='font-size:12px;font-weight:700;color:{border_col};margin-bottom:4px;'>{label}{preset_html}</div>"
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
        to_process = [n for n in notices if n["noticeNo"] not in seen_set][:12]
        print(f"[Mode] Incremental scan: {len(to_process)} unread notice(s).")

    results = []
    alerts = []

    for notice in to_process:
        no = notice["noticeNo"]
        try:
            pdf_text, has_map_hint = extract_pdf_text(notice["pdfUrl"])
            analyzed = analyze_notice(notice, pdf_text, has_map_hint, active_events)
            results.append(analyzed)
            print(f"[Analyzed] {no} -> priority={analyzed['priority']}, category={analyzed['category']}, engine={analyzed['aiProvider']}")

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

    state["seen"] = seen_list[:400]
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
