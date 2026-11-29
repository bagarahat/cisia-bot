"""
CISIA CEnT@HOME slot watcher -> Telegram.
Uses only the Python standard library.
Env: TG_TOKEN, TG_CHAT_ID, TEST_MODE ("1" = test message), INCLUDE_UNI ("1" = also CENT@UNI)
"""
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from html.parser import HTMLParser

URLS = [
    "https://testcisia.it/calendario.php?tolc=cents&l=gb&lingua=inglese",
    "https://testcisia.it/calendario.php?tolc=cents&l=it&lingua=inglese",
]
BOOKING_URL = "https://testcisia.it/studenti_tolc/login_sso.php"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")

AVAILABLE_WORDS = ("available seats", "posti disponibili", "prenota", "book now")
CLOSED_WORDS = ("closed", "chiuse", "not longer", "no longer", "non più",
                "esauriti", "sold out", "full")


class TableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self._row = None
        self._cell = None
        self._links = None
        self._strike = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "tr":
            self._row, self._links = [], []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "a" and self._row is not None and a.get("href"):
            self._links.append(a["href"])
        elif tag in ("s", "strike", "del"):
            self._strike += 1

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append({"cells": self._row, "links": self._links})
            self._row, self._links = None, None
        elif tag in ("s", "strike", "del") and self._strike:
            self._strike -= 1

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(f"~~{data}~~" if self._strike else data)


def fetch(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (cisia-slot-watcher)",
        "Accept-Language": "en,it;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")


def parse(html):
    p = TableParser()
    p.feed(html)
    sessions = []
    for row in p.rows:
        cells = row["cells"]
        text = " | ".join(cells)
        low = text.lower()
        if "cent@" not in low.replace(" ", ""):
            continue
        mode = "CENT@HOME" if "home" in low or "casa" in low else "CENT@UNI"
        dates = re.findall(r"\d{2}/\d{2}/\d{4}", text)
        seats = None
        for c in cells:
            if re.fullmatch(r"\d{1,4}", c):
                seats = int(c)
        uni = max(cells, key=len) if cells else ""
        for c in cells:
            if re.search(r"universit|politecnico|sapienza|ateneo|scuola", c, re.I):
                uni = c
                break
        deadline_closed = any("~~" in c and re.search(r"\d{2}/\d{2}/\d{4}", c) for c in cells)
        status_open = any(w in low for w in AVAILABLE_WORDS)
        status_closed = any(w in low for w in CLOSED_WORDS)
        has_booking_link = any(
            re.search(r"prenot|book|iscri|login|studenti", l, re.I) for l in row["links"]
        )
        is_open = (
            not deadline_closed
            and not status_closed
            and (status_open or has_booking_link)
            and (seats is None or seats > 0)
        )
        sessions.append({
            "mode": mode,
            "university": uni.replace("~~", ""),
            "deadline": dates[0] if dates else "?",
            "exam_date": dates[-1] if dates else "?",
            "seats": seats,
            "open": is_open,
        })
    return sessions


def send_telegram(text):
    token = os.environ["TG_TOKEN"]
    for chat_id in os.environ["TG_CHAT_ID"].split(","):
        data = urllib.parse.urlencode({
            "chat_id": chat_id.strip(),
            "text": text,
            "disable_web_page_preview": "true",
        }).encode()
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        with urllib.request.urlopen(url, data=data, timeout=30) as r:
            r.read()


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)


def fmt(s):
    seats = s["seats"] if s["seats"] is not None else "?"
    return (f"• {s['mode']} — {s['university']}\n"
            f"  экзамен {s['exam_date']}, мест: {seats}, запись до {s['deadline']}")


def main():
    include_uni = os.environ.get("INCLUDE_UNI") == "1"
    test_mode = os.environ.get("TEST_MODE") == "1"
    state = load_state()

    sessions, error = None, None
    for url in URLS:
        try:
            sessions = parse(fetch(url))
            if sessions:
                break
        except Exception as e:
            error = f"{type(e).__name__}: {e}"

    if not sessions:
        if not state.get("broken") or test_mode:
            send_telegram("⚠️ Бот CISIA не смог прочитать календарь "
                          f"({error or 'таблица не найдена'}). Проверь вручную:\n{URLS[0]}")
            state["broken"] = True
            save_state(state)
        print("No sessions parsed:", error)
        return 1

    state["broken"] = False
    watched = [s for s in sessions if include_uni or s["mode"] == "CENT@HOME"]
    open_now = [s for s in watched if s["open"]]

    if test_mode:
        lines = [fmt(s) for s in open_now] or ["(сейчас открытых мест нет)"]
        others = [fmt(s) for s in sessions if s["open"] and s not in open_now]
        msg = (f"✅ Тест: бот работает. Сессий в календаре: {len(sessions)}.\n\n"
               "Отслеживаемые открытые:\n" + "\n".join(lines))
        if others:
            msg += "\n\nДругие открытые (не отслеживаются):\n" + "\n".join(others)
        send_telegram(msg)

    prev = state.get("seen", {})
    seen, new = {}, []
    for s in open_now:
        key = hashlib.sha1(f"{s['mode']}|{s['university']}|{s['exam_date']}".encode()).hexdigest()[:12]
        seen[key] = s["seats"]
        if key not in prev:
            new.append(s)

    if new and not test_mode:
        send_telegram("🔔 Появились места на CEnT-S!\n\n" + "\n".join(fmt(s) for s in new)
                      + f"\n\nБронировать: {BOOKING_URL}\nКалендарь: {URLS[0]}")

    state["seen"] = seen
    save_state(state)
    print(f"Parsed {len(sessions)} sessions, open watched: {len(open_now)}, new: {len(new)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
