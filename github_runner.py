import asyncio
import html
import json
import logging
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import feedparser
from bs4 import BeautifulSoup

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
log = logging.getLogger("hotbot-actions")

BOT_TOKEN = os.environ["BOT_TOKEN"]
USER_ID = int(os.environ["USER_ID"])
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
STATE_PATH = Path("bot_state.json")

KEYWORDS = [
    "умер", "умер актер", "зеленская", "умер писатель", "туристка",
    "умер заслуженный", "умер певец", "умер артист", "мертвым", "тело",
    "скончался", "ушел из жизни", "dead", "passed away",
]
RSS_URLS = [
    "https://www.tass.ru/rss/v2.xml",
    "https://ria.ru/export/rss2/index.xml",
    "https://www.interfax.ru/rss.asp",
    "https://russian.rt.com/rss",
    "https://lenta.ru/rss/news",
    "http://feeds.reuters.com/Reuters/worldNews",
    "https://apnews.com/apf-topnews?format=rss",
]
TOPIC_URLS = {
    "Брижит Макрон": "https://news.google.com/rss/search?q=%22Brigitte%20Macron%22%20OR%20%22Брижит%20Макрон%22%20OR%20%22Brigitte%20Trogneux%22%20when:2d&hl=ru&gl=RU&ceid=RU:ru",
    "Елена Зеленская": "https://news.google.com/rss/search?q=%22Олена%20Зеленська%22%20OR%20%22Елена%20Зеленская%22%20OR%20%22Olena%20Zelenska%22%20OR%20%22Elena%20Zelenskaya%22%20when:2d&hl=ru&gl=RU&ceid=RU:ru",
    "Усольцевы": "https://news.google.com/rss/search?q=%22Усольцевы%22%20OR%20%22семья%20Усольцевых%22%20OR%20%22пропажа%20Усольцевых%22%20OR%20%22Сергей%20Усольцев%22%20OR%20%22Ирина%20Усольцева%22%20when:2d&hl=ru&gl=RU&ceid=RU:ru",
}


def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"sent_links": [], "offset": None, "initialized": False}


async def api(session, method, payload=None, timeout=20):
    async with session.post(f"{API}/{method}", json=payload or {},
                            timeout=aiohttp.ClientTimeout(total=timeout)) as response:
        data = await response.json(content_type=None)
        if response.status != 200 or not data.get("ok"):
            raise RuntimeError(f"Telegram {method}: {data}")
        return data.get("result")


async def send(session, chat_id, text, parse_mode=None):
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    await api(session, "sendMessage", payload)


async def fetch_feed(session, url):
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=20),
                           headers={"User-Agent": "HotBot1 RSS monitor/1.0"}) as response:
        response.raise_for_status()
        body = await response.read()
    return feedparser.parse(body).entries


def entry_link_title(entry):
    return (entry.get("link") or "").strip(), (entry.get("title") or "").strip()


async def process_updates(session, state):
    payload = {"timeout": 1, "allowed_updates": ["message", "edited_message"]}
    if state.get("offset") is not None:
        payload["offset"] = state["offset"]
    updates = await api(session, "getUpdates", payload, timeout=8)
    for update in updates:
        message = update.get("message") or update.get("edited_message") or {}
        text = (message.get("text") or "").strip()
        chat_id = (message.get("chat") or {}).get("id")
        match = re.match(r"^/ping(?:@([A-Za-z0-9_]+))?(?:\\s|$)", text)
        if match and chat_id:
            await send(session, chat_id, "pong ✅")
            log.info("Ответ на /ping отправлен")
        state["offset"] = update["update_id"] + 1


async def process_rss(session, state):
    sent = set(state.get("sent_links", []))
    first_run = not state.get("initialized", False)

    for index, url in enumerate(RSS_URLS, 1):
        try:
            entries = await fetch_feed(session, url)
            for entry in entries:
                link, title = entry_link_title(entry)
                if not link or not title:
                    continue
                if first_run:
                    sent.add(link)
                elif link not in sent and any(word in title.lower() for word in KEYWORDS):
                    await send(session, USER_ID, f"⚡ [RSS] {title}\n{link}")
                    sent.add(link)
                    log.info("[RSS] %s", title)
        except Exception:
            log.exception("Ошибка основной RSS-ленты %s/%s: %s", index, len(RSS_URLS), url)

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=48)
    for topic, url in TOPIC_URLS.items():
        try:
            entries = await fetch_feed(session, url)
            recent = []
            for entry in entries:
                link, title = entry_link_title(entry)
                published = entry.get("published_parsed") or entry.get("updated_parsed")
                if not link or not title or not published:
                    continue
                published_at = datetime(*published[:6], tzinfo=timezone.utc)
                if cutoff <= published_at <= now:
                    recent.append((published_at, title, link))
            recent.sort(key=lambda item: item[0], reverse=True)
            if first_run:
                sent.update(item[2] for item in recent)
                continue
            sent_count = 0
            for _, title, link in recent:
                if link in sent or sent_count >= 3:
                    continue
                safe_topic = html.escape(topic)
                safe_title = html.escape(title)
                safe_link = html.escape(link, quote=True)
                message = (f"📰 <b>{safe_topic}</b>\n{safe_title}\n"
                           f'<a href="{safe_link}">Открыть источник</a>')
                await send(session, USER_ID, message, parse_mode="HTML")
                sent.add(link)
                sent_count += 1
                log.info("[ТЕМА: %s] %s", topic, title)
        except Exception:
            log.exception("Ошибка тематической ленты %s", topic)

    # TASS page scraper retained from the current bot.
    try:
        async with session.get("https://tass.ru/feed",
                               timeout=aiohttp.ClientTimeout(total=20)) as response:
            response.raise_for_status()
            page = await response.text()
        soup = BeautifulSoup(page, "html.parser")
        if not first_run:
            for article in soup.find_all("article"):
                tag = article.find("a")
                if not tag:
                    continue
                title = tag.get_text(" ", strip=True)
                link = tag.get("href", "")
                if not title or not link:
                    continue
                if not link.startswith("http"):
                    link = "https://tass.ru" + link
                if link not in sent and any(word in title.lower() for word in KEYWORDS):
                    await send(session, USER_ID, f"⚡ [TASS] {title}\n{link}")
                    sent.add(link)
    except Exception:
        log.exception("Ошибка проверки TASS")

    state["initialized"] = True
    state["sent_links"] = list(sent)[-5000:]


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")


def commit_state():
    subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=True)
    subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], check=True)
    subprocess.run(["git", "add", str(STATE_PATH)], check=True)
    changed = subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode != 0
    if changed:
        subprocess.run(["git", "commit", "-m", "Update HotBot delivery state [skip ci]"], check=True)
        subprocess.run(["git", "push"], check=True)


async def main():
    state = load_state()
    connector = aiohttp.TCPConnector(limit=20, keepalive_timeout=20)
    async with aiohttp.ClientSession(connector=connector) as session:
        await process_updates(session, state)
        await process_rss(session, state)
    save_state(state)
    commit_state()


if __name__ == "__main__":
    asyncio.run(main())
