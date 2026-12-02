import json
import os
import re
import smtplib
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

# ==================== 监控基础配置 ====================
CHECK_IN = "2027-02-17"
CHECK_OUT = "2027-02-18"
ADULTS = 2
CURRENCY = os.getenv("CURRENCY", "CNY")  # 如需减少汇率换算，可在 monitor.yml 改为 "NOK"
SERPAPI_MIN_INTERVAL_HOURS = 5.5  # 2 家酒店每 6 小时调一次 ≈ 240 次/月（不超 250 免费额度）
PRICE_DROP_THRESHOLD = 0.03  # 累计降幅达到 3% 以上才发降价提醒（过滤日常汇率波动）
DASHBOARD_URL = "https://jinmu8888.github.io/longyearbyen-hotel-monitor/"

DATA_FILE = Path("docs/data/history.json")
MAX_HISTORY = 500

G102_DIRECT_LIST_URL = (
    f"https://book.gjestehuset102.no/en/accommodation/list"
    f"?roomconfig=a{ADULTS}&year=2027&month=2&day=17&staylength=1"
)
G102_NO_AVAIL_URL = (
    f"https://book.gjestehuset102.no/no-availability/accommodation"
    f"?roomconfig=a{ADULTS}&year=2027&month=2&day=17&staylength=1"
)
CMC_OFFICIAL_URL = (
    f"https://hurtigrutensvalbard.com/en/book/room"
    f"?mode=hotel&hotelId=LYRCMC&from={CHECK_IN}&to={CHECK_OUT}&type=hotel"
)

HOTELS = [
    {
        "id": "gjestehuset_102",
        "name": "Gjestehuset 102",
        "room_target": "双床间 (Standard Twin Room)",
        "serpapi_query": "Gjestehuset 102 Longyearbyen",
        "match_mode": "g102_twin",
        "urls": {
            "官网直订": G102_DIRECT_LIST_URL,
            "Trip.com": (
                f"https://www.trip.com/hotels/longyearbyen-hotel-detail-4381126/gjestehuset-102/"
                f"?checkIn={CHECK_IN}&checkOut={CHECK_OUT}&adult={ADULTS}&crn=1&curr={CURRENCY}"
            ),
            "Agoda": (
                f"https://www.agoda.com/gjestehuset-102/hotel/longyearbyen-no.html"
                f"?checkIn={CHECK_IN}&los=1&rooms=1&adults={ADULTS}&currencyCode={CURRENCY}"
            ),
        },
        "official_url": G102_DIRECT_LIST_URL,
    },
    {
        "id": "coal_miners_cabins",
        "name": "Coal Miners' Cabins",
        "room_target": "13㎡ 带洗手池双床间 (Large Twin Room)",
        "serpapi_query": "Coal Miners' Cabins Longyearbyen",
        "match_mode": "cmc_large_twin",
        "urls": {
            "官网直订": CMC_OFFICIAL_URL,
            "Trip.com": (
                f"https://www.trip.com/hotels/longyearbyen-hotel-detail-10719318/coal-miners-cabins/"
                f"?checkIn={CHECK_IN}&checkOut={CHECK_OUT}&adult={ADULTS}&crn=1&curr={CURRENCY}"
            ),
            "Agoda": (
                f"https://www.agoda.com/coal-miners-cabins/hotel/longyearbyen-no.html"
                f"?checkIn={CHECK_IN}&los=1&rooms=1&adults={ADULTS}&currencyCode={CURRENCY}"
            ),
        },
        "official_url": CMC_OFFICIAL_URL,
    },
]

G102_TWIN_PATTERNS = [
    r"standard\s+twin\s+room(?:\s+with\s+private\s+sink)?",
    r"twin\s+room",
    r"2\s+single\s+beds",
    r"标准双床间|双床间|双床房",
]

CMC_LARGE_DIRECT_PATTERNS = [
    r"large\s+twin\s+room(?:\s+with\s+shared\s+bathroom)?",
    r"stort\s+twin\s+rom",
    r"豪华双床|大号双床|高级双床",
]

CMC_GENERIC_TWIN_PATTERNS = [
    r"twin\s+room(?:,\s*2\s+twin\s+beds)?",
    r"双床间|双床房",
]

CMC_EXCLUDE_RE = re.compile(
    r"economy|standard|triple|family|single\s+room|经济|标准|三人|家庭|\b(?:9|10)\s*(?:m²|m2|㎡)|\b(?:97|108)\s*(?:sq|ft)",
    re.IGNORECASE,
)

CMC_SINK_OR_13M2_RE = re.compile(
    r"large|stort|13\s*(?:m²|m2|㎡)|15\s*(?:m²|m2|㎡)|140\s*(?:sq|ft)|161\s*(?:sq|ft)|sink|washbasin|egen\s+vask|洗手池|洗漱台|洗脸盆",
    re.IGNORECASE,
)

CMC_NEXT_ROOM_RE = re.compile(
    r"\b(?:economy\s+twin|standard\s+twin|single\s+room|double\s+room|triple\s+room|family\s+room|arctic\s+room)\b",
    re.IGNORECASE,
)

BLOCK_KEYWORDS = [
    "verify you are human",
    "captcha",
    "access denied",
    "are you a robot",
    "security check",
    "cloudflare",
    "unusual traffic",
]

SOLD_OUT_KEYWORDS = [
    "sold out",
    "no rooms available",
    "no available rooms",
    "no availability",
    "ingen tilgjengelighet",
    "fully booked",
    "we're sold out",
    "change dates",
    "try different dates",
    "unavailable for your dates",
    "已售罄",
    "已订完",
    "无房",
    "暂无可订",
    "满房",
]


def clean_price_number(raw: str) -> Optional[float]:
    s = raw.strip().replace("\u00a0", " ")
    if re.search(r",\d{2}$", s) and "." not in s:
        s = re.sub(r"[\s.]", "", s).replace(",", ".")
    else:
        s = re.sub(r"[,\s]", "", s)
    try:
        return float(s)
    except ValueError:
        return None


def parse_all_prices(text: str) -> List[tuple[float, str]]:
    """提取文本中所有带币种标记的合理价格（支持 NOK/EUR/GBP/CNY/USD）"""
    num_pat = r"(\d{1,3}(?:[,\s\u00a0]\d{3})+(?:[.,]\d{1,2})?|\d{2,6}(?:[.,]\d{1,2})?)"
    patterns = [
        (r"(NOK|kr)\s*" + num_pat, "NOK"),
        (num_pat + r"\s*(NOK|kr)\b", "NOK"),
        (r"(EUR|€)\s*" + num_pat, "EUR"),
        (num_pat + r"\s*(EUR|€)", "EUR"),
        (r"(GBP|£)\s*" + num_pat, "GBP"),
        (num_pat + r"\s*(GBP|£)", "GBP"),
        (r"(CNY|RMB|¥|￥)\s*" + num_pat, "CNY"),
        (num_pat + r"\s*(CNY|RMB|元)", "CNY"),
        (r"(USD|\$)\s*" + num_pat, "USD"),
        (num_pat + r"\s*USD\b", "USD"),
    ]
    candidates = []
    for pat, curr in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            first_group = m.group(1)
            raw_num = m.group(2) if (first_group.isalpha() or first_group in "¥￥€$£") else first_group
            val = clean_price_number(raw_num)
            if val is not None and val >= 50:
                candidates.append((val, curr))
    return candidates


def parse_price_and_currency(text: str, default_currency: str) -> tuple[Optional[float], str]:
    candidates = parse_all_prices(text)
    if not candidates:
        return None, default_currency
    best = min(candidates, key=lambda x: x[0])
    return best[0], best[1]


def parse_remaining_from_text(text: str) -> Optional[int]:
    patterns = [
        r"only\s+(\d+)\s+(?:room|rooms|left)",
        r"(\d+)\s+rooms?\s+left",
        r"仅剩\s*(\d+)\s*间",
        r"最后\s*(\d+)\s*间",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return int(m.group(1))
    return None


def dismiss_cookie_banners(page) -> None:
    selectors = [
        "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
        "button:has-text('Accept all')",
        "button:has-text('Allow all')",
        "button:has-text('Accept cookies')",
        "button:has-text('Accept')",
        "button:has-text('Agree')",
        "button:has-text('Got it')",
        "button:has-text('OK')",
    ]
    for sel in selectors:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=800):
                btn.click(timeout=1200)
                page.wait_for_timeout(600)
                return
        except Exception:
            continue


def scrape_g102_official(context, hotel: Dict[str, Any], url: str) -> Dict[str, Any]:
    """Gjestehuset 102 官网直订：直接带日期参数访问，并用周历第4格（2/17）兜底"""
    page = context.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(5500)
        dismiss_cookie_banners(page)
        page.wait_for_timeout(1500)

        curr_url = page.url
        body_text = page.inner_text("body")
        lower_text = body_text.lower()
        preview = re.sub(r"\s+", " ", body_text)[:260]
        print(f"[DEBUG G102官网] URL={curr_url} | 摘要={preview}")

        if (
            "no-availability" in curr_url.lower()
            or "no rooms available for the selected dates" in lower_text
            or "unfortunately, there are no rooms available" in lower_text
        ):
            return {
                "hotel_id": hotel["id"],
                "hotel": hotel["name"],
                "platform": "官网直订",
                "status": "sold_out",
                "price": None,
                "currency": "NOK",
                "remaining": 0,
                "room_name": hotel["room_target"],
                "note": "官网确认 2/17-2/18 全部无房",
                "url": curr_url,
            }

        if "haven't selected any dates" not in lower_text and re.search(
            r"feb\s*17|17\s*feb|2027-02-17", lower_text
        ):
            top_section = re.split(r"previous\s+week", body_text, maxsplit=1, flags=re.IGNORECASE)[0]
            matches = []
            for pat in G102_TWIN_PATTERNS:
                for m in re.finditer(pat, top_section, re.IGNORECASE):
                    snippet = top_section[m.start() : m.start() + 500]
                    if any(k in snippet[:220].lower() for k in SOLD_OUT_KEYWORDS):
                        continue
                    price, curr = parse_price_and_currency(snippet, "NOK")
                    if price is not None:
                        matches.append(
                            {
                                "room_name": m.group(0).strip(),
                                "price": price,
                                "currency": curr,
                                "remaining": parse_remaining_from_text(snippet),
                            }
                        )
            if matches:
                best = min(matches, key=lambda x: x["price"])
                return {
                    "hotel_id": hotel["id"],
                    "hotel": hotel["name"],
                    "platform": "官网直订",
                    "status": "available",
                    "price": best["price"],
                    "currency": best["currency"],
                    "remaining": best["remaining"],
                    "room_name": best["room_name"],
                    "note": "官网检测到 2/17 双床间可订",
                    "url": curr_url,
                }
            return {
                "hotel_id": hotel["id"],
                "hotel": hotel["name"],
                "platform": "官网直订",
                "status": "sold_out",
                "price": None,
                "currency": "NOK",
                "remaining": 0,
                "room_name": hotel["room_target"],
                "note": "官网 2/17 双床间暂无可订",
                "url": curr_url,
            }

        page.goto(G102_NO_AVAIL_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(5500)
        cal_text = page.inner_text("body")
        norm_cal = re.sub(r"\s+", " ", cal_text)
        m_row = re.search(
            r"Standard Twin Room with Private Sink(.*?)(?:A Bed in a Mixed Dormitory|Previous week|$)",
            norm_cal,
            re.IGNORECASE,
        )
        if m_row:
            row_chunk = m_row.group(1)
            cells = re.findall(
                r"(?:not\s+available|[\d,\s]+\s*(?:NOK|kr|EUR|€))",
                row_chunk,
                re.IGNORECASE,
            )
            if len(cells) >= 4:
                feb17_cell = cells[3].strip()
                if "not available" in feb17_cell.lower():
                    return {
                        "hotel_id": hotel["id"],
                        "hotel": hotel["name"],
                        "platform": "官网直订",
                        "status": "sold_out",
                        "price": None,
                        "currency": "NOK",
                        "remaining": 0,
                        "room_name": hotel["room_target"],
                        "note": "官网周历确认 2/17 双床间无房",
                        "url": G102_NO_AVAIL_URL,
                    }
                price, curr = parse_price_and_currency(feb17_cell, "NOK")
                if price is not None:
                    return {
                        "hotel_id": hotel["id"],
                        "hotel": hotel["name"],
                        "platform": "官网直订",
                        "status": "available",
                        "price": price,
                        "currency": curr,
                        "remaining": None,
                        "room_name": "Standard Twin Room with Private Sink",
                        "note": "官网周历检测到 2/17 双床间放房！",
                        "url": G102_DIRECT_LIST_URL,
                    }

        return {
            "hotel_id": hotel["id"],
            "hotel": hotel["name"],
            "platform": "官网直订",
            "status": "unknown",
            "price": None,
            "currency": "NOK",
            "remaining": None,
            "room_name": None,
            "note": "官网页面结构未匹配（请看 Actions 日志）",
            "url": url,
        }
    except Exception as exc:
        return {
            "hotel_id": hotel["id"],
            "hotel": hotel["name"],
            "platform": "官网直订",
            "status": "error",
            "price": None,
            "currency": "NOK",
            "remaining": None,
            "room_name": None,
            "note": f"官网抓取异常: {str(exc)[:100]}",
            "url": url,
        }
    finally:
        page.close()


def extract_cmc_when_text(body_text: str) -> str:
    norm = re.sub(r"\s+", " ", body_text)
    m = re.search(r"\bWhen\s+(.+?)\s+Who\b", norm, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def is_cmc_target_date(when_text: str) -> bool:
    if not when_text:
        return False
    return re.search(r"02[./-]17|17[./-]02|feb(?:ruary)?\s*17|17\s*feb", when_text, re.IGNORECASE) is not None


def _collect_json_prices(obj: Any, inherited_curr: str, found: List[tuple[float, str]]) -> None:
    if isinstance(obj, dict):
        curr = inherited_curr
        for ck in ("currency", "currencyCode", "Currency", "CurrencyCode"):
            if isinstance(obj.get(ck), str) and len(obj[ck].strip()) == 3:
                curr = obj[ck].strip().upper()
                break
        for k, v in obj.items():
            kl = k.lower()
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                is_price_key = any(p in kl for p in ("price", "amount", "rate", "total", "cost"))
                is_bad_key = any(
                    b in kl
                    for b in ("id", "code", "count", "index", "tax", "fee", "discount", "area", "size", "guest", "person", "night", "day", "qty", "quantity", "percent")
                )
                if is_price_key and not is_bad_key and 50 <= float(v) <= 50000:
                    found.append((round(float(v), 2), curr))
            elif isinstance(v, (dict, list)):
                _collect_json_prices(v, curr, found)
    elif isinstance(obj, list):
        for item in obj:
            _collect_json_prices(item, inherited_curr, found)


def _find_large_twin_in_json(obj: Any, inherited_curr: str, out: List[Dict[str, Any]]) -> None:
    if isinstance(obj, dict):
        curr = inherited_curr
        for ck in ("currency", "currencyCode", "Currency", "CurrencyCode"):
            if isinstance(obj.get(ck), str) and len(obj[ck].strip()) == 3:
                curr = obj[ck].strip().upper()
                break

        direct_strings = " ".join(str(v) for v in obj.values() if isinstance(v, str))
        if re.search(r"large\s+twin", direct_strings, re.IGNORECASE):
            sold_out = False
            for bk in ("available", "isAvailable", "bookable", "isBookable"):
                if obj.get(bk) is False:
                    sold_out = True
            for sk in ("soldOut", "isSoldOut"):
                if obj.get(sk) is True:
                    sold_out = True
            for qk in ("availableRooms", "availability", "roomsLeft", "allotment"):
                if isinstance(obj.get(qk), (int, float)) and obj[qk] <= 0:
                    sold_out = True

            prices: List[tuple[float, str]] = []
            _collect_json_prices(obj, curr, prices)
            out.append({"sold_out": sold_out, "prices": prices})
            return

        for v in obj.values():
            if isinstance(v, (dict, list)):
                _find_large_twin_in_json(v, curr, out)
    elif isinstance(obj, list):
        for item in obj:
            _find_large_twin_in_json(item, inherited_curr, out)


def try_set_cmc_dates_via_ui(page, when_str: str) -> None:
    """点击实际显示的日期文字（如 12.02 - 12.05）并翻到 2027 年 2 月 17-18 日"""
    opened = False
    click_candidates = []
    if when_str:
        click_candidates.append(page.get_by_text(when_str, exact=False).first)
    click_candidates.extend([
        page.locator("text=/\\d{2}\\.\\d{2}\\s*-\\s*\\d{2}\\.\\d{2}/").first,
        page.locator("[data-testid*='date' i]").first,
        page.locator("button:has-text('When')").first,
    ])
    for loc in click_candidates:
        try:
            if loc.is_visible(timeout=1200):
                loc.click(timeout=2000)
                page.wait_for_timeout(1200)
                opened = True
                break
        except Exception:
            continue

    if not opened:
        return

    for _ in range(18):
        txt = page.inner_text("body")
        if re.search(r"february\s*2027|feb\s*2027", txt, re.IGNORECASE):
            break
        moved = False
        for next_sel in [
            "button[aria-label*='next' i]",
            "button[aria-label*='forward' i]",
            "[class*='next' i] button",
            "button[class*='next' i]",
            "button:has-text('›')",
            "button:has-text('>')",
        ]:
            try:
                nb = page.locator(next_sel).first
                if nb.is_visible(timeout=600):
                    nb.click(timeout=1000)
                    page.wait_for_timeout(250)
                    moved = True
                    break
            except Exception:
                continue
        if not moved:
            break

    for day_num, iso_date in [("17", CHECK_IN), ("18", CHECK_OUT)]:
        clicked = False
        for d_sel in [
            f"[data-date='{iso_date}']",
            f"button[aria-label*='February {day_num}, 2027' i]",
            f"button[aria-label*='{day_num} February 2027' i]",
        ]:
            try:
                dl = page.locator(d_sel).first
                if dl.is_visible(timeout=500):
                    dl.click(timeout=1000)
                    page.wait_for_timeout(300)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            try:
                cal = page.locator("div, section, table").filter(
                    has_text=re.compile(r"February\s*2027", re.IGNORECASE)
                ).last
                cal.get_by_text(day_num, exact=True).first.click(timeout=1500)
                page.wait_for_timeout(350)
            except Exception:
                pass

    for btn_sel in ["button:has-text('Check availability')", "text=Check availability"]:
        try:
            cb = page.locator(btn_sel).first
            if cb.is_visible(timeout=1500):
                cb.click(timeout=2000)
                page.wait_for_timeout(6500)
                break
        except Exception:
            continue


def replay_cmc_api_for_target_date(
    page, captured_api: List[Dict[str, Any]], hotel: Dict[str, Any], url: str
) -> Optional[Dict[str, Any]]:
    """当官网前端强制重置地址栏为默认日期时，直接重放捕获到的房态 JSON 接口并替换日期"""
    m_from = re.search(r"from=(\d{4}-\d{2}-\d{2})", page.url)
    m_to = re.search(r"to=(\d{4}-\d{2}-\d{2})", page.url)
    if not (m_from and m_to):
        return None
    def_from, def_to = m_from.group(1), m_to.group(1)

    js_fetch = """
    async ({url, method, body, contentType}) => {
      const opts = { method, credentials: 'include', headers: {} };
      if (contentType) opts.headers['Content-Type'] = contentType;
      if (body && method !== 'GET' && method !== 'HEAD') opts.body = body;
      const r = await fetch(url, opts);
      const text = await r.text();
      return { ok: r.ok, status: r.status, text };
    }
    """

    for req_info in captured_api:
        req_url = req_info["url"]
        req_body = req_info.get("post_data") or ""
        if def_from not in req_url and def_from not in req_body:
            continue

        new_url = req_url.replace(def_from, CHECK_IN).replace(def_to, CHECK_OUT)
        new_body = req_body.replace(def_from, CHECK_IN).replace(def_to, CHECK_OUT) if req_body else None
        print(f"[DEBUG CMC API重放] {req_info['method']} {new_url[:180]}")

        try:
            res = page.evaluate(
                js_fetch,
                {
                    "url": new_url,
                    "method": req_info["method"],
                    "body": new_body,
                    "contentType": req_info.get("content_type"),
                },
            )
            if not res.get("ok"):
                continue
            data = json.loads(res["text"])
            found_rooms: List[Dict[str, Any]] = []
            _find_large_twin_in_json(data, "EUR", found_rooms)
            if not found_rooms:
                continue

            avail_prices = [p for r in found_rooms if not r["sold_out"] for p in r["prices"]]
            if avail_prices:
                low_p, low_c = min(avail_prices, key=lambda x: x[0])
                high_p, _ = max(avail_prices, key=lambda x: x[0])
                note = (
                    f"官网接口实时价（含早）：预付 {low_p} / 到店付 {high_p} {low_c}"
                    if high_p > low_p
                    else f"官网接口实时价（含早）：{low_p} {low_c}"
                )
                return {
                    "hotel_id": hotel["id"],
                    "hotel": hotel["name"],
                    "platform": "官网直订",
                    "status": "available",
                    "price": low_p,
                    "currency": low_c,
                    "remaining": None,
                    "room_name": "Large Twin Room (13㎡带水池)",
                    "note": note,
                    "url": url,
                }
            return {
                "hotel_id": hotel["id"],
                "hotel": hotel["name"],
                "platform": "官网直订",
                "status": "sold_out",
                "price": None,
                "currency": "EUR",
                "remaining": 0,
                "room_name": hotel["room_target"],
                "note": "官网接口确认 2/17 Large Twin Room 无房",
                "url": url,
            }
        except Exception as exc:
            print(f"[DEBUG CMC API重放失败] {str(exc)[:100]}")
    return None


def scrape_cmc_official(context, hotel: Dict[str, Any], url: str) -> Dict[str, Any]:
    """Coal Miners' Cabins 官网直订：带 type=hotel 直达 + UI切换 + JSON接口重放三重保障"""
    page = context.new_page()
    captured_api: List[Dict[str, Any]] = []

    def on_response(resp):
        try:
            ct = resp.headers.get("content-type", "")
            if "json" not in ct.lower():
                return
            req = resp.request
            r_url = resp.url
            r_body = req.post_data or ""
            combined = (r_url + " " + r_body).lower()
            if any(k in combined for k in ("lyrcmc", "room", "avail", "hotel", "book", "2026-", "2027-")):
                captured_api.append(
                    {
                        "url": r_url,
                        "method": req.method,
                        "post_data": r_body,
                        "content_type": req.headers.get("content-type"),
                    }
                )
        except Exception:
            pass

    page.on("response", on_response)

    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(7500)
        dismiss_cookie_banners(page)
        page.wait_for_timeout(1500)

        body_text = page.inner_text("body")
        when_str = extract_cmc_when_text(body_text)
        print(f"[DEBUG CMC官网] 首次URL={page.url} | When={when_str} | 捕获JSON数={len(captured_api)}")

        if not is_cmc_target_date(when_str):
            try_set_cmc_dates_via_ui(page, when_str)
            body_text = page.inner_text("body")
            when_str = extract_cmc_when_text(body_text)
            print(f"[DEBUG CMC官网] UI切换后URL={page.url} | When={when_str}")

        # 若页面日期仍被重置为默认 3 晚，尝试直接重放捕获到的后端房态 JSON 接口
        if not is_cmc_target_date(when_str):
            api_urls = [c["url"][:140] for c in captured_api[:8]]
            print(f"[DEBUG CMC API列表] {api_urls}")
            replayed = replay_cmc_api_for_target_date(page, captured_api, hotel, url)
            if replayed:
                return replayed
            return {
                "hotel_id": hotel["id"],
                "hotel": hotel["name"],
                "platform": "官网直订",
                "status": "unknown",
                "price": None,
                "currency": "EUR",
                "remaining": None,
                "room_name": None,
                "note": f"官网日期停留在 {when_str or '默认日期'}（已拦截防误报，详见日志API列表）",
                "url": url,
            }

        page.mouse.wheel(0, 1200)
        page.wait_for_timeout(2000)
        body_text = page.inner_text("body")
        lower_text = body_text.lower()

        if len(body_text.strip()) < 250 or any(k in lower_text for k in BLOCK_KEYWORDS):
            return {
                "hotel_id": hotel["id"],
                "hotel": hotel["name"],
                "platform": "官网直订",
                "status": "blocked",
                "price": None,
                "currency": "EUR",
                "remaining": None,
                "room_name": None,
                "note": "官网触发风控或未完整加载",
                "url": url,
            }

        matches = []
        for m in re.finditer(r"large\s+twin\s+room", body_text, re.IGNORECASE):
            raw_chunk = body_text[m.start() : m.start() + 1200]
            next_room = CMC_NEXT_ROOM_RE.search(raw_chunk, pos=30)
            card_text = raw_chunk[: next_room.start()] if next_room else raw_chunk
            card_preview = re.sub(r"\s+", " ", card_text)[:360]
            print(f"[DEBUG CMC官网] Large Twin 卡片={card_preview}")

            if any(k in card_text[:220].lower() for k in SOLD_OUT_KEYWORDS):
                continue

            all_prices = parse_all_prices(card_text)
            if all_prices:
                low_price, low_curr = min(all_prices, key=lambda x: x[0])
                high_price, _ = max(all_prices, key=lambda x: x[0])
                if len(all_prices) >= 2 and high_price > low_price:
                    note = f"官网含早：预付 {low_price} / 到店付(48h免费退) {high_price} {low_curr}"
                else:
                    note = "官网含早可订（请确认取消政策）"
                matches.append(
                    {
                        "room_name": "Large Twin Room (13㎡带水池)",
                        "price": low_price,
                        "currency": low_curr,
                        "remaining": parse_remaining_from_text(card_text),
                        "note": note,
                    }
                )

        if matches:
            best = min(matches, key=lambda x: x["price"])
            return {
                "hotel_id": hotel["id"],
                "hotel": hotel["name"],
                "platform": "官网直订",
                "status": "available",
                "price": best["price"],
                "currency": best["currency"],
                "remaining": best["remaining"],
                "room_name": best["room_name"],
                "note": best["note"],
                "url": url,
            }

        if any(k in lower_text for k in SOLD_OUT_KEYWORDS):
            return {
                "hotel_id": hotel["id"],
                "hotel": hotel["name"],
                "platform": "官网直订",
                "status": "sold_out",
                "price": None,
                "currency": "EUR",
                "remaining": 0,
                "room_name": hotel["room_target"],
                "note": "官网该日期 Large Twin Room 暂无可订",
                "url": url,
            }

        return {
            "hotel_id": hotel["id"],
            "hotel": hotel["name"],
            "platform": "官网直订",
            "status": "unknown",
            "price": None,
            "currency": "EUR",
            "remaining": None,
            "room_name": None,
            "note": "官网已打开但未匹配到 Large Twin Room",
            "url": url,
        }
    except Exception as exc:
        return {
            "hotel_id": hotel["id"],
            "hotel": hotel["name"],
            "platform": "官网直订",
            "status": "error",
            "price": None,
            "currency": "EUR",
            "remaining": None,
            "room_name": None,
            "note": f"官网抓取异常: {str(exc)[:100]}",
            "url": url,
        }
    finally:
        page.close()


def analyze_ota_page(body_text: str, hotel: Dict[str, Any], platform: str, url: str) -> Dict[str, Any]:
    lower_text = body_text.lower()
    default_curr = CURRENCY

    if len(body_text.strip()) < 250 or any(k in lower_text for k in BLOCK_KEYWORDS):
        return {
            "hotel_id": hotel["id"],
            "hotel": hotel["name"],
            "platform": platform,
            "status": "blocked",
            "price": None,
            "currency": default_curr,
            "remaining": None,
            "room_name": None,
            "note": "触发站点风控或页面未完整加载",
            "url": url,
        }

    matches = []
    if hotel["match_mode"] == "g102_twin":
        for pat in G102_TWIN_PATTERNS:
            for m in re.finditer(pat, body_text, re.IGNORECASE):
                snippet = body_text[m.start() : m.start() + 600]
                head_sold_out = any(k in snippet[:260].lower() for k in SOLD_OUT_KEYWORDS)
                price, curr = (None, default_curr) if head_sold_out else parse_price_and_currency(snippet, default_curr)
                matches.append(
                    {
                        "room_name": m.group(0).strip(),
                        "price": price,
                        "currency": curr,
                        "remaining": parse_remaining_from_text(snippet),
                        "sold_out": head_sold_out,
                    }
                )
    else:
        for pat in CMC_LARGE_DIRECT_PATTERNS:
            for m in re.finditer(pat, body_text, re.IGNORECASE):
                snippet = body_text[m.start() : m.start() + 550]
                head_sold_out = any(k in snippet[:260].lower() for k in SOLD_OUT_KEYWORDS)
                price, curr = (None, default_curr) if head_sold_out else parse_price_and_currency(snippet, default_curr)
                matches.append(
                    {
                        "room_name": m.group(0).strip(),
                        "price": price,
                        "currency": curr,
                        "remaining": parse_remaining_from_text(snippet),
                        "sold_out": head_sold_out,
                    }
                )

        for pat in CMC_GENERIC_TWIN_PATTERNS:
            for m in re.finditer(pat, body_text, re.IGNORECASE):
                prefix = body_text[max(0, m.start() - 60) : m.start() + 80]
                snippet = body_text[m.start() : m.start() + 550]
                if CMC_EXCLUDE_RE.search(prefix) or CMC_EXCLUDE_RE.search(snippet[:200]):
                    continue
                if not CMC_SINK_OR_13M2_RE.search(snippet[:320]):
                    continue
                head_sold_out = any(k in snippet[:260].lower() for k in SOLD_OUT_KEYWORDS)
                price, curr = (None, default_curr) if head_sold_out else parse_price_and_currency(snippet, default_curr)
                matches.append(
                    {
                        "room_name": f"{m.group(0).strip()} (13㎡带水池)",
                        "price": price,
                        "currency": curr,
                        "remaining": parse_remaining_from_text(snippet),
                        "sold_out": head_sold_out,
                    }
                )

    priced = [x for x in matches if x["price"] is not None and not x["sold_out"]]
    if priced:
        best = min(priced, key=lambda x: x["price"])
        return {
            "hotel_id": hotel["id"],
            "hotel": hotel["name"],
            "platform": platform,
            "status": "available",
            "price": best["price"],
            "currency": best["currency"],
            "remaining": best["remaining"],
            "room_name": best["room_name"],
            "note": "检测到目标房型可订",
            "url": url,
        }

    if hotel["id"] == "coal_miners_cabins" and platform == "Agoda":
        twin_idx = lower_text.find("twin")
        agoda_dbg = re.sub(r"\s+", " ", body_text[max(0, twin_idx - 40) : twin_idx + 320]) if twin_idx >= 0 else re.sub(r"\s+", " ", body_text)[:260]
        print(f"[DEBUG Agoda CMC] 匹配数={len(matches)} | 片段={agoda_dbg}")

    if any(k in lower_text for k in SOLD_OUT_KEYWORDS) or matches:
        return {
            "hotel_id": hotel["id"],
            "hotel": hotel["name"],
            "platform": platform,
            "status": "sold_out",
            "price": None,
            "currency": default_curr,
            "remaining": 0,
            "room_name": hotel["room_target"],
            "note": "该日期目标房型暂无可订",
            "url": url,
        }

    return {
        "hotel_id": hotel["id"],
        "hotel": hotel["name"],
        "platform": platform,
        "status": "unknown",
        "price": None,
        "currency": default_curr,
        "remaining": None,
        "room_name": None,
        "note": "页面已打开但未匹配到目标房型（可能已售罄或文案变化）",
        "url": url,
    }


def scrape_all_with_playwright() -> List[Dict[str, Any]]:
    results = []
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        # 欧洲语区给挪威酒店官网，减少日期与币种偏移
        eu_context = browser.new_context(
            user_agent=ua,
            viewport={"width": 1366, "height": 900},
            locale="en-IE",
            timezone_id="Europe/Oslo",
            extra_http_headers={"Accept-Language": "en-IE,en;q=0.9"},
        )
        eu_context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )

        # 美区语区给 Agoda / Trip.com（与之前稳定抓出 134 USD 的环境保持一致）
        us_context = browser.new_context(
            user_agent=ua,
            viewport={"width": 1366, "height": 900},
            locale="en-US",
        )
        us_context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )

        for hotel in HOTELS:
            for platform, url in hotel["urls"].items():
                if hotel["id"] == "gjestehuset_102" and platform == "官网直订":
                    results.append(scrape_g102_official(eu_context, hotel, url))
                    continue
                if hotel["id"] == "coal_miners_cabins" and platform == "官网直订":
                    results.append(scrape_cmc_official(eu_context, hotel, url))
                    continue

                page = us_context.new_page()
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(8500)
                    page.mouse.wheel(0, 1400)
                    page.wait_for_timeout(3000)
                    body_text = page.inner_text("body")
                    results.append(analyze_ota_page(body_text, hotel, platform, url))
                except PlaywrightTimeout:
                    results.append(
                        {
                            "hotel_id": hotel["id"],
                            "hotel": hotel["name"],
                            "platform": platform,
                            "status": "blocked",
                            "price": None,
                            "currency": CURRENCY,
                            "remaining": None,
                            "room_name": None,
                            "note": "页面加载超时",
                            "url": url,
                        }
                    )
                except Exception as exc:
                    results.append(
                        {
                            "hotel_id": hotel["id"],
                            "hotel": hotel["name"],
                            "platform": platform,
                            "status": "error",
                            "price": None,
                            "currency": CURRENCY,
                            "remaining": None,
                            "room_name": None,
                            "note": f"抓取异常: {str(exc)[:100]}",
                            "url": url,
                        }
                    )
                finally:
                    page.close()

        browser.close()
    return results


def fetch_serpapi_for_hotel(
    api_key: str, hotel: Dict[str, Any], cached_token: Optional[str]
) -> tuple[List[Dict[str, Any]], Optional[str]]:
    endpoint = "https://serpapi.com/search.json"
    params = {
        "engine": "google_hotels",
        "check_in_date": CHECK_IN,
        "check_out_date": CHECK_OUT,
        "adults": ADULTS,
        "currency": CURRENCY,
        "hl": "en",
        "api_key": api_key,
    }
    if cached_token:
        params["property_token"] = cached_token
    else:
        params["q"] = hotel["serpapi_query"]

    resp = requests.get(endpoint, params=params, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    token = cached_token
    if not token and "properties" in data and data["properties"]:
        keyword = "102" if hotel["id"] == "gjestehuset_102" else "coal"
        for prop in data["properties"]:
            if keyword in prop.get("name", "").lower():
                token = prop.get("property_token")
                break
        if token:
            params.pop("q", None)
            params["property_token"] = token
            resp = requests.get(endpoint, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()

    offers = data.get("prices", []) or data.get("featured_prices", [])
    parsed = []
    allowed_sources = ["trip.com", "ctrip", "agoda", "booking", "gjestehuset", "hurtigruten", "svalbard", "coal"]

    for offer in offers:
        source = offer.get("source", "Unknown")
        if not any(k in source.lower() for k in allowed_sources):
            continue

        rooms = offer.get("rooms") or []
        matched_room = None
        for r in rooms:
            r_name = r.get("name", "")
            if hotel["match_mode"] == "g102_twin":
                if any(re.search(pat, r_name, re.IGNORECASE) for pat in G102_TWIN_PATTERNS):
                    matched_room = r
                    break
            else:
                if any(re.search(pat, r_name, re.IGNORECASE) for pat in CMC_LARGE_DIRECT_PATTERNS):
                    matched_room = r
                    break

        if matched_room:
            rate = matched_room.get("rate_per_night", {}).get("extracted_lowest")
            room_label = matched_room.get("name")
            note = "Google Hotels 聚合（已精准匹配目标房型）"
        else:
            rate = offer.get("rate_per_night", {}).get("extracted_lowest")
            room_label = (
                "酒店起价（请点链接确认 13㎡ 带水池房型）"
                if hotel["id"] == "coal_miners_cabins"
                else "酒店起价（请点链接确认双床间）"
            )
            note = "Google Hotels 聚合报价"

        if rate is not None:
            parsed.append(
                {
                    "hotel_id": hotel["id"],
                    "hotel": hotel["name"],
                    "platform": f"GoogleHotels ({source})",
                    "status": "available",
                    "price": float(rate),
                    "currency": CURRENCY,
                    "remaining": None,
                    "room_name": room_label,
                    "note": note,
                    "url": offer.get("link") or hotel["official_url"],
                }
            )

    if not parsed:
        parsed.append(
            {
                "hotel_id": hotel["id"],
                "hotel": hotel["name"],
                "platform": "GoogleHotels (聚合)",
                "status": "sold_out",
                "price": None,
                "currency": CURRENCY,
                "remaining": 0,
                "room_name": None,
                "note": "Google Hotels 未返回该日期的可用报价",
                "url": hotel["official_url"],
            }
        )
    return parsed, token


def load_history() -> Dict[str, Any]:
    if DATA_FILE.exists():
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        meta = data.setdefault("meta", {})
        tokens = meta.setdefault("property_tokens", {})
        if meta.get("property_token") and "gjestehuset_102" not in tokens:
            tokens["gjestehuset_102"] = meta["property_token"]
        meta.setdefault("last_state", {})
        meta["check_in"] = CHECK_IN
        meta["check_out"] = CHECK_OUT
        meta["hotels"] = [
            {"id": h["id"], "name": h["name"], "room_target": h["room_target"]}
            for h in HOTELS
        ]
        return data

    return {
        "meta": {
            "check_in": CHECK_IN,
            "check_out": CHECK_OUT,
            "currency": CURRENCY,
            "hotels": [
                {"id": h["id"], "name": h["name"], "room_target": h["room_target"]}
                for h in HOTELS
            ],
            "property_tokens": {},
            "last_serpapi_ts": None,
            "last_state": {},
        },
        "records": [],
    }


def should_call_serpapi(last_ts: Optional[str], now: datetime, force: bool) -> bool:
    if force or not last_ts:
        return True
    try:
        prev = datetime.fromisoformat(last_ts.replace("Z", "+00:00"))
        return (now - prev).total_seconds() >= SERPAPI_MIN_INTERVAL_HOURS * 3600
    except ValueError:
        return True


def evaluate_and_update_state(
    last_state: Dict[str, Any], curr_results: List[Dict[str, Any]]
) -> List[str]:
    """以“上次通知价 (ref_price)”为基准，降幅达到阈值才提醒，避免汇率抖动误报"""
    alerts = []
    for item in curr_results:
        if item.get("cached"):
            continue
        key = f"{item['hotel_id']}||{item['platform']}"
        prev = last_state.get(key)
        status = item["status"]
        price = item["price"]
        rem = item["remaining"]
        curr = item["currency"]
        label = f"{item['hotel']} · {item['platform']}"

        if status == "available":
            if not prev or prev.get("status") != "available":
                rem_txt = f"（仅剩 {rem} 间）" if rem else ""
                alerts.append(
                    f"🎉 [{label}] 检测到放房！价格: {price} {curr} {rem_txt} — {item.get('room_name') or ''}"
                )
                new_ref_price = price
            else:
                ref_price = prev.get("ref_price")
                if ref_price is None:
                    ref_price = prev.get("price")
                new_ref_price = ref_price if ref_price is not None else price

                if ref_price and price and prev.get("currency") == curr:
                    drop_pct = (ref_price - price) / ref_price
                    if drop_pct >= PRICE_DROP_THRESHOLD:
                        diff = round(ref_price - price, 2)
                        alerts.append(
                            f"📉 [{label}] 降价提醒：{ref_price} → {price} {curr}（降 {diff}，约 -{drop_pct * 100:.1f}%）"
                        )
                        new_ref_price = price
                elif price and prev.get("currency") != curr:
                    new_ref_price = price

                prev_rem = prev.get("remaining")
                if prev_rem and rem and rem < prev_rem:
                    alerts.append(
                        f"⚠️ [{label}] 余量减少：从 {prev_rem} 间降至仅剩 {rem} 间"
                    )

            last_state[key] = {
                "status": status,
                "price": price,
                "ref_price": new_ref_price,
                "currency": curr,
                "remaining": rem,
            }
        elif status == "sold_out":
            last_state[key] = {
                "status": status,
                "price": None,
                "ref_price": None,
                "currency": curr,
                "remaining": 0,
            }
    return alerts


def send_email(subject: str, alerts: List[str], results: List[Dict[str, Any]]) -> None:
    host = os.getenv("SMTP_HOST")
    port = int(os.getenv("SMTP_PORT", "465"))
    user = os.getenv("SMTP_USER")
    password = os.getenv("SMTP_PASS")
    to_addr = os.getenv("NOTIFY_TO") or user

    if not all([host, user, password, to_addr]):
        print("未完整配置 SMTP 环境变量，跳过发信。")
        return

    rows_html = ""
    for r in results:
        price_str = f"{r['price']} {r['currency']}" if r["price"] is not None else "-"
        rem_str = f"{r['remaining']} 间" if r["remaining"] is not None else "-"
        rows_html += (
            f"<tr>"
            f"<td style='padding:8px;border:1px solid #ddd;'><b>{r['hotel']}</b></td>"
            f"<td style='padding:8px;border:1px solid #ddd;'>{r['platform']}</td>"
            f"<td style='padding:8px;border:1px solid #ddd;'>{r['status']}</td>"
            f"<td style='padding:8px;border:1px solid #ddd;'><b>{price_str}</b></td>"
            f"<td style='padding:8px;border:1px solid #ddd;'>{rem_str}</td>"
            f"<td style='padding:8px;border:1px solid #ddd;'>{r.get('room_name') or r.get('note', '')}</td>"
            f"</tr>"
        )

    alert_list_html = "".join(f"<li>{a}</li>" for a in alerts) or "<li>手动触发测试通知</li>"
    links_html = "".join(
        f"<p><b>{h['name']}</b>："
        + " · ".join(f"<a href='{u}'>{p}</a>" for p, u in h["urls"].items())
        + "</p>"
        for h in HOTELS
    )

    html_body = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; color: #1e293b;">
      <h2>❄️ 朗伊尔城双酒店监控提醒</h2>
      <p><b>入住日期：</b>{CHECK_IN} → {CHECK_OUT}（1晚，{ADULTS}人）</p>
      <ul>{alert_list_html}</ul>
      <table style="border-collapse:collapse; width:100%; margin:16px 0; font-size:13px;">
        <thead>
          <tr style="background:#f1f5f9;">
            <th style="padding:8px;border:1px solid #ddd;text-align:left;">酒店</th>
            <th style="padding:8px;border:1px solid #ddd;text-align:left;">平台</th>
            <th style="padding:8px;border:1px solid #ddd;text-align:left;">状态</th>
            <th style="padding:8px;border:1px solid #ddd;text-align:left;">价格</th>
            <th style="padding:8px;border:1px solid #ddd;text-align:left;">余量</th>
            <th style="padding:8px;border:1px solid #ddd;text-align:left;">房型/说明</th>
          </tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
      {links_html}
      <div style="margin-top:20px; padding-top:14px; border-top:1px solid #e2e8f0;">
        <a href="{DASHBOARD_URL}" style="display:inline-block; padding:10px 18px; background:#1d4ed8; color:#ffffff; text-decoration:none; border-radius:8px; font-weight:600; font-size:14px;">
          📊 打开实时监控看板
        </a>
      </div>
    </div>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to_addr
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=20) as server:
            server.login(user, password)
            server.sendmail(user, [to_addr], msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=20) as server:
            server.starttls()
            server.login(user, password)
            server.sendmail(user, [to_addr], msg.as_string())
    print("邮件已发送至:", to_addr)


def main() -> None:
    now_utc = datetime.now(timezone.utc)
    timestamp = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    history = load_history()
    force_notify = os.getenv("FORCE_NOTIFY", "false").lower() == "true"

    curr_results = scrape_all_with_playwright()

    serpapi_key = os.getenv("SERPAPI_KEY", "").strip()
    if serpapi_key:
        if should_call_serpapi(history["meta"].get("last_serpapi_ts"), now_utc, force_notify):
            for hotel in HOTELS:
                try:
                    cached_token = history["meta"]["property_tokens"].get(hotel["id"])
                    serp_results, token = fetch_serpapi_for_hotel(api_key=serpapi_key, hotel=hotel, cached_token=cached_token)
                    if token:
                        history["meta"]["property_tokens"][hotel["id"]] = token
                    curr_results.extend(serp_results)
                except Exception as exc:
                    curr_results.append(
                        {
                            "hotel_id": hotel["id"],
                            "hotel": hotel["name"],
                            "platform": "GoogleHotels (聚合)",
                            "status": "error",
                            "price": None,
                            "currency": CURRENCY,
                            "remaining": None,
                            "room_name": None,
                            "note": f"SerpApi 调用失败: {str(exc)[:100]}",
                            "url": hotel["official_url"],
                        }
                    )
            history["meta"]["last_serpapi_ts"] = timestamp
        else:
            if history["records"]:
                prev_serp = [
                    r for r in history["records"][-1].get("results", [])
                    if r.get("platform", "").startswith("GoogleHotels")
                ]
                for item in prev_serp:
                    copied = dict(item)
                    copied["cached"] = True
                    if "(节流缓存)" not in (copied.get("note") or ""):
                        copied["note"] = f"{copied.get('note', '')} (节流缓存)".strip()
                    curr_results.append(copied)

    alerts = evaluate_and_update_state(history["meta"]["last_state"], curr_results)
    if alerts or force_notify:
        subject = (
            f"【放房/降价提醒】朗伊尔城双酒店监控 ({CHECK_IN})"
            if alerts
            else f"【监控测试】朗伊尔城双酒店状态报告 ({CHECK_IN})"
        )
        send_email(subject, alerts, curr_results)
    else:
        print("本次无放房或降价变动，不发送邮件。")

    record = {"timestamp": timestamp, "results": curr_results}
    history["records"].append(record)
    history["records"] = history["records"][-MAX_HISTORY:]
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(record, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
