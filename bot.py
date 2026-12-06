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
OILPRICEAPI_KEY = os.environ["OILPRICEAPI_KEY"]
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


def fetch_oil_price(code: str) -> float:
    url = "https://api.oilpriceapi.com/v1/prices/latest"
    resp = requests.get(
        url,
        params={"by_code": code},
        headers={"Authorization": f"Token {OILPRICEAPI_KEY}"},
        timeout=15,
    )
    resp.raise_for_status()
    return float(resp.json()["data"]["price"])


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


def summarize_reasons_uk(price_summary: str, news_items: list[str]) -> str:
    if not news_items:
        return "• Свіжі новини тимчасово недоступні."

    if not GEMINI_API_KEY:
        print("GEMINI_API_KEY не задано — використовую резервний переклад.")
        return fallback_translate_uk(news_items)

    prompt = (
        "Ти фінансовий аналітик. На основі наведених нижче свіжих новин ринку нафти "
        "поясни українською мовою у 2–3 коротких пунктах (маркер •), чому змінилася ціна на нафту.\n"
        "Пиши просто, без вступних фраз і без символів зірочки.\n\n"
        f"Зміна ціни: {price_summary}\n\n"
        "Останні новини:\n" + "\n".join(f"- {n}" for n in news_items)
    )

    try:
        candidates = get_candidate_models()
        for model_name in candidates[:5]:
            url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent?key={GEMINI_API_KEY}"
            for attempt in range(2):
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
        return {"brent": data.get("brent"), "wti": data.get("wti")}
    return {"brent": None, "wti": None}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def send_telegram(text: str) -> None:
    subscribers = get_subscriber_ids()
    print(f"Надсилання сповіщення для {len(subscribers)} підписників...")
    for chat_id in subscribers:
        resp = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
        if not resp.ok:
            print(f"Не вдалося надіслати користувачу {chat_id}: {resp.text}")


def main() -> None:
    brent = fetch_oil_price("BRENT_CRUDE_USD")
    wti = fetch_oil_price("WTI_CRUDE_USD")
    state = load_state()

    if state["brent"] is None or state["wti"] is None:
        state["brent"] = brent
        state["wti"] = wti
        save_state(state)
        send_telegram(
            "✅ <b>Моніторинг нафти запущено</b>\n"
            f"Базова ціна Brent: <b>${brent:.2f}</b>\n"
            f"Базова ціна WTI: <b>${wti:.2f}</b>\n"
            f"Поріг сповіщення: &gt; ${THRESHOLD:.2f} від попереднього сповіщення"
        )
        return

    brent_diff = brent - state["brent"]
    wti_diff = wti - state["wti"]

    brent_triggered = abs(brent_diff) > THRESHOLD
    wti_triggered = abs(wti_diff) > THRESHOLD

    if not (brent_triggered or wti_triggered):
        print(
            f"Змін > ${THRESHOLD:.2f} немає. "
            f"Brent: {brent:.2f} (diff {brent_diff:+.2f}), "
            f"WTI: {wti:.2f} (diff {wti_diff:+.2f})"
        )
        return

    lines = ["🛢 <b>Рух ціни на нафту понад $1</b>\n"]
    summary_parts = []

    if brent_triggered:
        icon = "📈" if brent_diff > 0 else "📉"
        lines.append(
            f"{icon} <b>Brent:</b> ${brent:.2f} ({brent_diff:+.2f}$ від ${state['brent']:.2f})"
        )
        summary_parts.append(f"Brent {brent_diff:+.2f}$ до ${brent:.2f}")

    if wti_triggered:
        icon = "📈" if wti_diff > 0 else "📉"
        lines.append(
            f"{icon} <b>WTI:</b> ${wti:.2f} ({wti_diff:+.2f}$ від ${state['wti']:.2f})"
        )
        summary_parts.append(f"WTI {wti_diff:+.2f}$ до ${wti:.2f}")

    news_items = fetch_raw_news(limit=5)
    reasons_uk = summarize_reasons_uk(", ".join(summary_parts), news_items)

    lines.append("\n<b>Основні причини:</b>")
    lines.append(reasons_uk)

    send_telegram("\n".join(lines))

    if brent_triggered:
        state["brent"] = brent
    if wti_triggered:
        state["wti"] = wti
    save_state(state)


if __name__ == "__main__":
    main()
