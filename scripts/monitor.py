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

# ==================== 监控目标配置 ====================
HOTEL_NAME = "Gjestehuset 102"
CHECK_IN = "2027-02-17"
CHECK_OUT = "2027-02-18"
ADULTS = 2
CURRENCY = os.getenv("CURRENCY", "CNY")  # 可改为 EUR / NOK / USD

TRIP_URL = (
    f"https://www.trip.com/hotels/longyearbyen-hotel-detail-4381126/gjestehuset-102/"
    f"?checkIn={CHECK_IN}&checkOut={CHECK_OUT}&adult={ADULTS}&crn=1&curr={CURRENCY}"
)
AGODA_URL = (
    f"https://www.agoda.com/gjestehuset-102/hotel/longyearbyen-no.html"
    f"?checkIn={CHECK_IN}&los=1&rooms=1&adults={ADULTS}&currencyCode={CURRENCY}"
)
OFFICIAL_URL = "https://book.gjestehuset102.no/en/accommodation/list"

DATA_FILE = Path("docs/data/history.json")
MAX_HISTORY = 500

# 匹配双床间的关键词（覆盖英/中文常见命名）
TWIN_PATTERNS = [
    r"standard\s+twin\s+room(?:\s+with\s+private\s+sink)?",
    r"twin\s+room",
    r"2\s+single\s+beds",
    r"标准双床间|双床间|双床房",
]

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


def parse_price_from_text(text: str) -> Optional[float]:
    """从文本片段中提取最像房价的数值"""
    patterns = [
        r"(?:CNY|RMB|¥|￥|EUR|€|USD|\$|NOK|kr)\s*([\d,]+(?:\.\d{1,2})?)",
        r"([\d,]+(?:\.\d{1,2})?)\s*(?:CNY|EUR|USD|NOK|元)",
    ]
    prices = []
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            val = float(m.group(1).replace(",", ""))
            # 过滤明显不合理的极小数字（如面积 10m²、评分 9.0）
            if val >= 50:
                prices.append(val)
    return min(prices) if prices else None


def parse_remaining_from_text(text: str) -> Optional[int]:
    """提取剩余房间数（如 'Only 2 left' / '仅剩 1 间'）"""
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


def analyze_page_for_twin(body_text: str, platform: str, url: str) -> Dict[str, Any]:
    """基于语义窗口解析双床间价格与余量，降低页面样式改版导致的失效风险"""
    lower_text = body_text.lower()

    if len(body_text.strip()) < 300 or any(k in lower_text for k in BLOCK_KEYWORDS):
        return {
            "platform": platform,
            "status": "blocked",
            "price": None,
            "currency": CURRENCY,
            "remaining": None,
            "room_name": None,
            "note": "触发站点风控或页面未完整加载",
            "url": url,
        }

    # 查找所有包含双床间关键词的位置，截取其后 600 字符作为该房型卡片的上下文
    twin_matches = []
    for pat in TWIN_PATTERNS:
        for m in re.finditer(pat, body_text, re.IGNORECASE):
            snippet = body_text[m.start() : m.start() + 650]
            price = parse_price_from_text(snippet)
            remaining = parse_remaining_from_text(snippet)
            snippet_sold_out = any(k in snippet.lower() for k in SOLD_OUT_KEYWORDS)
            twin_matches.append(
                {
                    "room_name": m.group(0).strip(),
                    "price": price,
                    "remaining": remaining,
                    "sold_out": snippet_sold_out,
                }
            )

    priced = [x for x in twin_matches if x["price"] is not None and not x["sold_out"]]
    if priced:
        best = min(priced, key=lambda x: x["price"])
        return {
            "platform": platform,
            "status": "available",
            "price": best["price"],
            "currency": CURRENCY,
            "remaining": best["remaining"],
            "room_name": best["room_name"],
            "note": "检测到双床间可订",
            "url": url,
        }

    if any(k in lower_text for k in SOLD_OUT_KEYWORDS) or twin_matches:
        return {
            "platform": platform,
            "status": "sold_out",
            "price": None,
            "currency": CURRENCY,
            "remaining": 0,
            "room_name": "Standard Twin Room",
            "note": "该日期双床间暂无可订房源",
            "url": url,
        }

    return {
        "platform": platform,
        "status": "unknown",
        "price": None,
        "currency": CURRENCY,
        "remaining": None,
        "room_name": None,
        "note": "页面已打开但未匹配到双床间字段",
        "url": url,
    }


def scrape_with_playwright() -> List[Dict[str, Any]]:
    results = []
    targets = [("Trip.com", TRIP_URL), ("Agoda", AGODA_URL)]

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1366, "height": 900},
            locale="en-US",
        )
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )

        for platform, url in targets:
            page = context.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(8000)
                # 轻度向下滚动以触发房型列表懒加载
                page.mouse.wheel(0, 1200)
                page.wait_for_timeout(3000)
                body_text = page.inner_text("body")
                results.append(analyze_page_for_twin(body_text, platform, url))
            except PlaywrightTimeout:
                results.append(
                    {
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
                        "platform": platform,
                        "status": "error",
                        "price": None,
                        "currency": CURRENCY,
                        "remaining": None,
                        "room_name": None,
                        "note": f"抓取异常: {str(exc)[:120]}",
                        "url": url,
                    }
                )
            finally:
                page.close()

        browser.close()
    return results


def fetch_serpapi_google_hotels(
    api_key: str, cached_token: Optional[str]
) -> tuple[List[Dict[str, Any]], Optional[str]]:
    """通过 SerpApi Google Hotels 获取 Trip.com / Agoda 聚合报价（防反爬兜底）"""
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
        params["q"] = f"{HOTEL_NAME} Longyearbyen"

    resp = requests.get(endpoint, params=params, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    token = cached_token
    if not token and "properties" in data and data["properties"]:
        for prop in data["properties"]:
            if "102" in prop.get("name", ""):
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
    for offer in offers:
        source = offer.get("source", "Unknown")
        # 优先提取房型级报价（若 Google Hotels 返回 rooms 数组）
        rooms = offer.get("rooms") or []
        twin_room = None
        for r in rooms:
            r_name = r.get("name", "")
            if any(re.search(pat, r_name, re.IGNORECASE) for pat in TWIN_PATTERNS):
                twin_room = r
                break

        if twin_room:
            rate = twin_room.get("rate_per_night", {}).get("extracted_lowest")
            room_label = twin_room.get("name")
            note = "Google Hotels 聚合（已匹配双床间）"
        else:
            rate = offer.get("rate_per_night", {}).get("extracted_lowest")
            room_label = "酒店起价（请点链接确认双床间）"
            note = "Google Hotels 聚合报价"

        if rate is not None and any(
            k in source.lower() for k in ["trip", "agoda", "booking", "gjestehuset"]
        ):
            parsed.append(
                {
                    "platform": f"GoogleHotels ({source})",
                    "status": "available",
                    "price": float(rate),
                    "currency": CURRENCY,
                    "remaining": None,
                    "room_name": room_label,
                    "note": note,
                    "url": offer.get("link") or TRIP_URL,
                }
            )

    if not parsed:
        parsed.append(
            {
                "platform": "GoogleHotels (聚合)",
                "status": "sold_out",
                "price": None,
                "currency": CURRENCY,
                "remaining": 0,
                "room_name": None,
                "note": "Google Hotels 未返回该日期的可用报价",
                "url": TRIP_URL,
            }
        )
    return parsed, token


def load_history() -> Dict[str, Any]:
    if DATA_FILE.exists():
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    return {
        "meta": {
            "hotel": HOTEL_NAME,
            "check_in": CHECK_IN,
            "check_out": CHECK_OUT,
            "room_target": "双床间 (Standard Twin Room)",
            "currency": CURRENCY,
            "property_token": None,
        },
        "records": [],
    }


def evaluate_alerts(
    prev_record: Optional[Dict[str, Any]], curr_results: List[Dict[str, Any]]
) -> List[str]:
    """对比上一次监控状态，只在放房、降价或余量减少时触发邮件"""
    alerts = []
    prev_map = {}
    if prev_record:
        for item in prev_record.get("results", []):
            prev_map[item["platform"]] = item

    for item in curr_results:
        plat = item["platform"]
        prev = prev_map.get(plat)
        curr_status = item["status"]
        curr_price = item["price"]
        curr_rem = item["remaining"]

        if curr_status == "available":
            if not prev or prev.get("status") != "available":
                rem_txt = f"（仅剩 {curr_rem} 间）" if curr_rem else ""
                alerts.append(
                    f"🎉 [{plat}] 检测到放房！价格: {curr_price} {CURRENCY} {rem_txt}"
                )
            else:
                prev_price = prev.get("price")
                if prev_price and curr_price and curr_price < prev_price:
                    diff = round(prev_price - curr_price, 2)
                    alerts.append(
                        f"📉 [{plat}] 降价提醒：{prev_price} → {curr_price} {CURRENCY}（降 {diff}）"
                    )
                prev_rem = prev.get("remaining")
                if prev_rem and curr_rem and curr_rem < prev_rem:
                    alerts.append(
                        f"⚠️ [{plat}] 余量减少：从 {prev_rem} 间降至仅剩 {curr_rem} 间"
                    )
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
            f"<td style='padding:8px;border:1px solid #ddd;'>{r['platform']}</td>"
            f"<td style='padding:8px;border:1px solid #ddd;'>{r['status']}</td>"
            f"<td style='padding:8px;border:1px solid #ddd;'><b>{price_str}</b></td>"
            f"<td style='padding:8px;border:1px solid #ddd;'>{rem_str}</td>"
            f"<td style='padding:8px;border:1px solid #ddd;'>{r.get('room_name') or r.get('note', '')}</td>"
            f"</tr>"
        )

    alert_list_html = "".join(f"<li>{a}</li>" for a in alerts) or "<li>手动触发测试通知</li>"
    html_body = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; color: #1e293b;">
      <h2>🏨 {HOTEL_NAME} 双床间监控提醒</h2>
      <p><b>入住日期：</b>{CHECK_IN} → {CHECK_OUT}（1晚，{ADULTS}人）</p>
      <ul>{alert_list_html}</ul>
      <table style="border-collapse:collapse; width:100%; margin:16px 0; font-size:14px;">
        <thead>
          <tr style="background:#f1f5f9;">
            <th style="padding:8px;border:1px solid #ddd;text-align:left;">平台</th>
            <th style="padding:8px;border:1px solid #ddd;text-align:left;">状态</th>
            <th style="padding:8px;border:1px solid #ddd;text-align:left;">价格</th>
            <th style="padding:8px;border:1px solid #ddd;text-align:left;">余量</th>
            <th style="padding:8px;border:1px solid #ddd;text-align:left;">房型/说明</th>
          </tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
      <p>
        <a href="{TRIP_URL}" style="margin-right:16px;">👉 前往 Trip.com 预订</a>
        <a href="{AGODA_URL}" style="margin-right:16px;">👉 前往 Agoda 预订</a>
        <a href="{OFFICIAL_URL}">👉 前往酒店官网</a>
      </p>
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
    history = load_history()
    prev_record = history["records"][-1] if history["records"] else None

    curr_results = scrape_with_playwright()

    serpapi_key = os.getenv("SERPAPI_KEY", "").strip()
    if serpapi_key:
        try:
            serp_results, token = fetch_serpapi_google_hotels(
                serpapi_key, history["meta"].get("property_token")
            )
            if token:
                history["meta"]["property_token"] = token
            curr_results.extend(serp_results)
        except Exception as exc:
            curr_results.append(
                {
                    "platform": "GoogleHotels (聚合)",
                    "status": "error",
                    "price": None,
                    "currency": CURRENCY,
                    "remaining": None,
                    "room_name": None,
                    "note": f"SerpApi 调用失败: {str(exc)[:100]}",
                    "url": TRIP_URL,
                }
            )

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = {"timestamp": timestamp, "results": curr_results}

    alerts = evaluate_alerts(prev_record, curr_results)
    force_notify = os.getenv("FORCE_NOTIFY", "false").lower() == "true"

    if alerts or force_notify:
        subject = (
            f"【放房/降价提醒】Gjestehuset 102 双床间 ({CHECK_IN})"
            if alerts
            else f"【监控测试】Gjestehuset 102 双床间状态报告 ({CHECK_IN})"
        )
        send_email(subject, alerts, curr_results)
    else:
        print("本次无放房或降价变动，不发送邮件。")

    history["records"].append(record)
    history["records"] = history["records"][-MAX_HISTORY:]
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(
        json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(record, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
