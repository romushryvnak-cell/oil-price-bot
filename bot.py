import csv
import html
import io
import json
import os
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
DEFAULT_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()
SUBSCRIBERS_CSV_URL = os.environ.get("SUBSCRIBERS_CSV_URL", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

STATE_FILE = Path("oil_state.json")
KYIV_TZ = ZoneInfo("Europe/Kyiv")


def get_subscriber_ids() -> list[str]:
    chat_ids = {DEFAULT_CHAT_ID} if DEFAULT_CHAT_ID else set()
    if not SUBSCRIBERS_CSV_URL.startswith("http"):
        print("SUBSCRIBERS_CSV_URL не задано або не починається з https://")
        return list(chat_ids)

    try:
        resp = requests.get(SUBSCRIBERS_CSV_URL, timeout=15)
        resp.raise_for_status()
        reader = csv.DictReader(io.StringIO(resp.text))
        for row in reader:
            raw_id = (row.get("chat_id") or "").strip()
            if raw_id.lstrip("-").isdigit():
                chat_ids.add(raw_id)
    except Exception as exc:
        print(f"Помилка читання списку підписників із Google Sheets: {exc}")

    return list(chat_ids)


def fetch_brent_data() -> dict:
    """Отримує поточну ціну Brent (BZ=F), контекст тижня/місяця та дані для графіка."""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/BZ=F"
    headers = {"User-Agent": "Mozilla/5.0"}
    resp = requests.get(
        url,
        params={"interval": "1d", "range": "1mo"},
        headers=headers,
        timeout=15,
    )
    resp.raise_for_status()
    result = resp.json()["chart"]["result"][0]
    meta = result["meta"]
    current_price = float(meta["regularMarketPrice"])
    day_high = meta.get("regularMarketDayHigh")
    day_low = meta.get("regularMarketDayLow")

    timestamps = result.get("timestamp", [])
    closes = result.get("indicators", {}).get("quote", [{}])[0].get("close", [])

    history = []
    for ts, close in zip(timestamps, closes):
        if close is not None:
            dt = datetime.fromtimestamp(ts, tz=KYIV_TZ)
            history.append((dt.strftime("%d.%m"), float(close)))

    week_ref = history[-6][1] if len(history) >= 6 else (history[0][1] if history else current_price)
    month_ref = history[0][1] if history else current_price
    chart_points = history[-10:] if history else []

    return {
        "price": current_price,
        "day_high": float(day_high) if day_high is not None else current_price,
        "day_low": float(day_low) if day_low is not None else current_price,
        "week_diff": current_price - week_ref,
        "week_pct": ((current_price - week_ref) / week_ref * 100) if week_ref else 0.0,
        "month_diff": current_price - month_ref,
        "month_pct": ((current_price - month_ref) / month_ref * 100) if month_ref else 0.0,
        "chart_labels": [p[0] for p in chart_points],
        "chart_values": [round(p[1], 2) for p in chart_points],
    }


def fetch_nbu_rates() -> dict | None:
    """Отримує офіційний курс USD/UAH та EUR/UAH від НБУ."""
    try:
        resp = requests.get(
            "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?json",
            timeout=15,
        )
        resp.raise_for_status()
        rates = {}
        for item in resp.json():
            cc = item.get("cc")
            if cc in ("USD", "EUR"):
                rates[cc] = float(item["rate"])
        if "USD" in rates and "EUR" in rates:
            return rates
    except Exception as exc:
        print(f"Помилка отримання курсів НБУ: {exc}")
    return None


def fetch_chart_image(labels: list[str], values: list[float]) -> bytes | None:
    """Генерує міні-графік ціни Brent за 10 торгових днів через QuickChart.io."""
    if len(values) < 2:
        return None
    line_color = "#16a34a" if values[-1] >= values[0] else "#dc2626"
    bg_color = "rgba(22, 163, 74, 0.15)" if values[-1] >= values[0] else "rgba(220, 38, 38, 0.15)"

    chart_config = {
        "type": "line",
        "data": {
            "labels": labels,
            "datasets": [
                {
                    "label": "Brent (BZ=F), $",
                    "data": values,
                    "borderColor": line_color,
                    "backgroundColor": bg_color,
                    "fill": True,
                    "tension": 0.25,
                    "pointRadius": 3,
                }
            ],
        },
        "options": {
            "plugins": {
                "title": {
                    "display": True,
                    "text": "Динаміка Brent (BZ=F) за останні 10 торгових днів",
                    "font": {"size": 15},
                },
                "legend": {"display": False},
            },
            "scales": {
                "y": {"beginAtZero": False},
            },
        },
    }
    encoded = urllib.parse.quote(json.dumps(chart_config))
    url = f"https://quickchart.io/chart?w=720&h=360&bkg=white&c={encoded}"
    try:
        resp = requests.get(url, timeout=15)
        resp.raise_for_status()
        return resp.content
    except Exception as exc:
        print(f"Помилка генерації графіка: {exc}")
        return None


def fetch_raw_news(limit: int = 5) -> list[str]:
    rss_url = "https://oilprice.com/rss/main"
    try:
        resp = requests.get(rss_url, timeout=15)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        items = []
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            desc = (item.findtext("description") or "").strip()
            if title:
                items.append(f"{title} — {desc[:200]}")
            if len(items) >= limit:
                break
        return items
    except Exception as exc:
        print(f"Помилка завантаження RSS: {exc}")
        return []


def fallback_translate_uk(news_items: list[str]) -> str:
    translated = []
    for item in news_items[:2]:
        title = item.split(" — ")[0].strip()
        try:
            resp = requests.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "en", "tl": "uk", "dt": "t", "q": title},
                timeout=10,
            )
            resp.raise_for_status()
            uk_text = "".join(part[0] for part in resp.json()[0] if part[0])
            translated.append(f"• {html.escape(uk_text)}")
        except Exception:
            translated.append(f"• {html.escape(title)}")
    return "\n".join(translated)


def get_candidate_models() -> list[str]:
    resp = requests.get(
        f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}",
        timeout=15,
    )
    resp.raise_for_status()
    models = resp.json().get("models", [])
    excluded = ("tts", "image", "audio", "embedding", "robotics", "computer-use")
    supported = [
        m["name"]
        for m in models
        if "generateContent" in m.get("supportedGenerationMethods", [])
        and not any(tag in m["name"].lower() for tag in excluded)
    ]
    ordered = []
    for exact in (
        "models/gemini-3-flash-preview",
        "models/gemini-2.5-flash-lite",
        "models/gemini-2.5-pro",
    ):
        if exact in supported:
            ordered.append(exact)
    for name in supported:
        if "flash" in name and name not in ordered:
            ordered.append(name)
    for name in supported:
        if name not in ordered:
            ordered.append(name)
    return ordered


def summarize_with_forecast_uk(
    price_summary: str,
    fx_summary: str,
    news_items: list[str],
) -> str:
    if not news_items:
        return "• Свіжі новини тимчасово недоступні."

    if not GEMINI_API_KEY:
        return fallback_translate_uk(news_items)

    prompt = (
        "Ти фінансовий аналітик ринку нафтопродуктів в Україні.\n"
        "На основі новин і котирувань напиши стислу відповідь українською (до 600 символів), "
        "без вступних слів і без зірочок (*):\n"
        "1) 2 короткі пункти (маркер •), що саме вплинуло на ціну Brent.\n"
        "2) Останній рядок починай із '⛽ Вплив на гурт/стелу:' — 1 коротке речення про "
        "ймовірний тиск на гуртові та роздрібні ціни пального в Україні (врахуй нафту і курс).\n\n"
        f"Ситуація: {price_summary}. {fx_summary}\n\n"
        "Останні новини:\n" + "\n".join(f"- {n}" for n in news_items)
    )

    try:
        candidates = get_candidate_models()
        for model_name in candidates[:5]:
            url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent?key={GEMINI_API_KEY}"
            for _ in range(2):
                resp = requests.post(
                    url,
                    json={"contents": [{"parts": [{"text": prompt}]}]},
                    timeout=20,
                )
                if resp.status_code == 404:
                    break
                if resp.status_code in (429, 503):
                    time.sleep(2)
                    continue
                if not resp.ok:
                    break
                text = resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                print(f"Успішно використано модель: {model_name}")
                return html.escape(text)
    except Exception as exc:
        print(f"Помилка запиту до Gemini API: {exc}")

    print("Усі моделі Gemini тимчасово недоступні — вмикаю резервний переклад.")
    return fallback_translate_uk(news_items)


def load_state() -> dict:
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "brent": data.get("brent"),
            "last_daily_date": data.get("last_daily_date"),
        }
    return {"brent": None, "last_daily_date": None}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def send_telegram(text: str, chart_bytes: bytes | None = None) -> None:
    subscribers = get_subscriber_ids()
    print(f"Надсилання ранкового зведення для {len(subscribers)} підписників...")

    for chat_id in subscribers:
        if chart_bytes and len(text) <= 1024:
            resp = requests.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                data={"chat_id": chat_id, "caption": text, "parse_mode": "HTML"},
                files={"photo": ("brent_chart.png", chart_bytes, "image/png")},
                timeout=20,
            )
            if resp.ok:
                continue
            print(f"Не вдалося надіслати фото користувачу {chat_id}: {resp.text}")

        resp = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
        if not resp.ok:
            print(f"Не вдалося надіслати повідомлення користувачу {chat_id}: {resp.text}")


def main() -> None:
    now_kyiv = datetime.now(KYIV_TZ)
    today_str = now_kyiv.strftime("%Y-%m-%d")

    state = load_state()

    is_manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    if not is_manual and state.get("last_daily_date") == today_str:
        print(f"Ранкове зведення за {today_str} уже було надіслано.")
        return

    market = fetch_brent_data()
    brent = market["price"]
    prev_brent = state.get("brent") or brent
    brent_diff = brent - prev_brent

    fx = fetch_nbu_rates()
    if fx:
        fx_block = (
            f"💵 <b>USD/UAH:</b> {fx['USD']:.2f} | "
            f"<b>EUR/UAH:</b> {fx['EUR']:.2f}"
        )
        fx_summary = f"НБУ USD={fx['USD']:.2f} грн, EUR={fx['EUR']:.2f} грн"
    else:
        fx_block = "💵 Курс НБУ тимчасово недоступний"
        fx_summary = "курс НБУ недоступний"

    icon = "📈" if brent_diff >= 0 else "📉"
    price_line = f"{icon} <b>Brent:</b> ${brent:.2f} ({brent_diff:+.2f}$ від ${prev_brent:.2f})"
    context_line = (
        f"📊 <b>День:</b> ${market['day_low']:.2f}–${market['day_high']:.2f}\n"
        f"🗓 <b>Тиждень:</b> {market['week_diff']:+.2f}$ ({market['week_pct']:+.1f}%) | "
        f"<b>Місяць:</b> {market['month_diff']:+.2f}$ ({market['month_pct']:+.1f}%)"
    )

    news_items = fetch_raw_news(limit=5)
    summary_text = f"Brent {brent:.2f}$ ({brent_diff:+.2f}$ від попереднього звіту, тиждень {market['week_pct']:+.1f}%, місяць {market['month_pct']:+.1f}%)"
    analysis_uk = summarize_with_forecast_uk(summary_text, fx_summary, news_items)

    message = (
        f"☀️ <b>Ранкове зведення ({now_kyiv.strftime('%d.%m.%Y')})</b>\n\n"
        f"{price_line}\n"
        f"{context_line}\n"
        f"{fx_block}\n\n"
        "<b>Фактори та прогноз:</b>\n"
        f"{analysis_uk}"
    )

    chart_bytes = fetch_chart_image(market["chart_labels"], market["chart_values"])
    send_telegram(message, chart_bytes)

    state["brent"] = brent
    state["last_daily_date"] = today_str
    save_state(state)


if __name__ == "__main__":
    main()
