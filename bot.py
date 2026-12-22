def send_telegram(text: str) -> None:
    subscribers = get_subscriber_ids()
    print(f"Надсилання сповіщення для {len(subscribers)} підписників...")
    for chat_id in subscribers:
        for attempt in range(3):
            try:
                resp = requests.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                    json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
                    timeout=15,
                )
                if not resp.ok:
                    print(f"Не вдалося надіслати користувачу {chat_id}: {resp.text}")
                break  # успіх або помилка Telegram API (наприклад, 403 block) — йдемо до наступного
            except requests.exceptions.RequestException as exc:
                print(f"Спроба {attempt + 1}/3 для {chat_id} не вдалася: {exc}")
                if attempt < 2:
                    time.sleep(2)
