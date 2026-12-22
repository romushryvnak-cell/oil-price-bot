import csv
import html
import io
import json
import os
import time
import xml.etree.ElementTree as ET
from pathlib import Path
import requests

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
DEFAULT_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()
SUBSCRIBERS_CSV_URL = os.environ.get("SUBSCRIBERS_CSV_URL", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

STATE_FILE = Path("oil_state.json")
THRESHOLD = 1.0  # поріг: зміна > $1.00 від попереднього сповіщення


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


def fetch_brent_price() -> float:
    url = "https://query1.finance.yahoo.com/v8/finance/chart/BZ=F"
    headers = {"User-Agent": "Mozilla/5.0"}
    resp = requests.get(
        url,
        params={"interval": "1m", "range": "1d"},
        headers=headers,
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    meta = data["chart"]["result"][0]["meta"]
    return float(meta["regularMarketPrice"])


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
    for item in news_items[:3]:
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
    supported =
