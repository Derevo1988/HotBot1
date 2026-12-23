import os
import sys
import re
import time
import asyncio
import logging
import html
import feedparser
import aiohttp
from aiohttp import web
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
logger = logging.getLogger("hotbot")


def get_env_var(name, cast_type=str):
    value = os.getenv(name)
    if value is None:
        raise ValueError(f"Переменная {name} не найдена в окружении")
    try:
        return cast_type(value)
    except ValueError as exc:
        raise ValueError(
            f"Значение переменной {name} не соответствует типу {cast_type.__name__}"
        ) from exc


bot_token = get_env_var("BOT_TOKEN")
user_id = get_env_var("USER_ID", int)
BOT_API = f"https://api.telegram.org/bot{bot_token}"

keywords = [
    "умер", "умер актер", "зеленская", "умер писатель", "туристка",
    "умер заслуженный", "умер певец", "умер артист", "мертвым", "тело",
    "скончался", "ушел из жизни", "dead", "passed away"
]

# Основная лента о смертях — отдельно от тематических лент.
rss_urls = [
    "https://www.tass.ru/rss/v2.xml",
    "https://ria.ru/export/rss2/index.xml",
    "https://www.interfax.ru/rss.asp",
    "https://russian.rt.com/rss",
    "https://lenta.ru/rss/news",
    "http://feeds.reuters.com/Reuters/worldNews",
    "https://apnews.com/apf-topnews?format=rss",
]

# Тематические ленты содержат все новости по темам, не только сообщения о смерти.
topic_rss_urls = {
    "Брижит Макрон": (
        "https://news.google.com/rss/search?q=%22Brigitte%20Macron%22%20OR%20"
        "%22Брижит%20Макрон%22%20OR%20%22Brigitte%20Trogneux%22"
        "%20when:2d&hl=ru&gl=RU&ceid=RU:ru"
    ),
    "Елена Зеленская": (
        "https://news.google.com/rss/search?q=%22Олена%20Зеленська%22%20OR%20"
        "%22Елена%20Зеленская%22%20OR%20%22Olena%20Zelenska%22%20OR%20"
        "%22Elena%20Zelenskaya%22%20when:2d"
        "&hl=ru&gl=RU&ceid=RU:ru"
    ),
    "Усольцевы": (
        "https://news.google.com/rss/search?q=%22Усольцевы%22%20OR%20"
        "%22семья%20Усольцевых%22%20OR%20%22пропажа%20Усольцевых%22%20OR%20"
        "%22Сергей%20Усольцев%22%20OR%20%22Ирина%20Усольцева%22%20when:2d"
        "&hl=ru&gl=RU&ceid=RU:ru"
    ),
}

sent_links = set()
topic_feeds_initialized = False
http_session = None
bot_username = None
last_poll_success = 0.0
last_update_at = None
monitor_last_progress = 0.0
monitor_stage = "запуск"
monitor_last_cycle = None


def mark_monitor_progress(stage):
    global monitor_last_progress, monitor_stage
    monitor_last_progress = time.monotonic()
    monitor_stage = stage


async def telegram_api(method, payload=None, timeout=20):
    if http_session is None:
        raise RuntimeError("HTTP-сессия Telegram ещё не создана")
    request_timeout = aiohttp.ClientTimeout(total=timeout)
    async with http_session.post(
        f"{BOT_API}/{method}", json=payload or {}, timeout=request_timeout
    ) as response:
        data = await response.json(content_type=None)
        if response.status != 200 or not data.get("ok"):
            raise RuntimeError(
                f"Telegram API {method}: HTTP {response.status}, "
                f"{data.get('description', data)}"
            )
        return data.get("result")


async def send_message(chat_id, text, parse_mode=None, link_preview=True):
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": not link_preview}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    await telegram_api("sendMessage", payload, timeout=20)


async def check_rss():
    new_links_count = 0
    for index, url in enumerate(rss_urls, start=1):
        mark_monitor_progress(f"основной RSS {index}/{len(rss_urls)}")
        try:
            parsed = await asyncio.wait_for(
                asyncio.to_thread(feedparser.parse, url), timeout=35
            )
            for entry in parsed.entries:
                title = entry.get("title", "")
                link = entry.get("link", "")
                if not title or not link:
                    continue
                if any(word in title.lower() for word in keywords) and link not in sent_links:
                    sent_links.add(link)
                    new_links_count += 1
                    logger.info("[RSS] Новость: %s", title)
                    await send_message(user_id, f"⚡ [RSS] {title}\n{link}")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка при обработке RSS %s", url)
    logger.info("Проверка RSS завершена. Новых ссылок: %s", new_links_count)


async def check_topic_rss():
    global topic_feeds_initialized
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=48)
    max_per_topic = 3
    new_links_count = 0

    for topic, url in topic_rss_urls.items():
        mark_monitor_progress(f"тематический RSS: {topic}")
        try:
            parsed = await asyncio.wait_for(
                asyncio.to_thread(feedparser.parse, url), timeout=35
            )
            recent_entries = []
            for entry in parsed.entries:
                title = entry.get("title", "").strip()
                link = entry.get("link", "").strip()
                published = entry.get("published_parsed") or entry.get("updated_parsed")
                if not title or not link or not published:
                    continue
                published_at = datetime(*published[:6], tzinfo=timezone.utc)
                if cutoff <= published_at <= now:
                    recent_entries.append((published_at, title, link))
            recent_entries.sort(key=lambda item: item[0], reverse=True)

            if not topic_feeds_initialized:
                for _, _, link in recent_entries:
                    sent_links.add(link)
                logger.info(
                    "[ТЕМА: %s] Начальная синхронизация: сохранено %s ссылок без рассылки",
                    topic, len(recent_entries)
                )
                continue

            sent_for_topic = 0
            for _, title, link in recent_entries:
                if link in sent_links or sent_for_topic >= max_per_topic:
                    continue
                safe_title = html.escape(title)
                await send_message(
                    user_id,
                    f"📰 <b>{html.escape(topic)}</b>\n{safe_title}\n"
                    f'<a href="{html.escape(link, quote=True)}">Открыть источник</a>',
                    parse_mode="HTML",
                    link_preview=False,
                )
                sent_links.add(link)
                sent_for_topic += 1
                new_links_count += 1
                logger.info("[ТЕМА: %s] Новая публикация: %s", topic, title)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка тематического RSS для %s (%s)", topic, url)

    if not topic_feeds_initialized:
        topic_feeds_initialized = True
    logger.info("Проверка тематических RSS завершена. Новых ссылок: %s", new_links_count)


async def check_tass_keywords():
    mark_monitor_progress("RSS ТАСС")
    try:
        timeout = aiohttp.ClientTimeout(total=25)
        async with http_session.get("https://tass.ru/feed", timeout=timeout) as resp:
            if resp.status != 200:
                logger.warning("Ошибка загрузки TASS: HTTP %s", resp.status)
                return
            page = await resp.text()
        soup = BeautifulSoup(page, "html.parser")
        for article in soup.find_all("article"):
            title_tag = article.find("a")
            if not title_tag:
                continue
            title = title_tag.get_text(" ", strip=True)
            link = title_tag.get("href", "")
            if not title or not link:
                continue
            if not link.startswith("http"):
                link = "https://tass.ru" + link
            if any(word in title.lower() for word in keywords) and link not in sent_links:
                await send_message(user_id, f"⚡ [TASS] {title}\n{link}")
                sent_links.add(link)
                logger.info("[TASS] Новость: %s", title)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Ошибка при проверке TASS")


async def periodic_rss_check():
    global monitor_last_cycle
    while True:
        started = time.monotonic()
        try:
            logger.info("Начинаю цикл проверки источников")
            mark_monitor_progress("основной RSS")
            await check_rss()
            await check_topic_rss()
            await check_tass_keywords()
            monitor_last_cycle = datetime.now(timezone.utc).isoformat()
            logger.info(
                "Цикл проверки источников завершён за %.1f сек",
                time.monotonic() - started
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Сбой цикла мониторинга; следующая попытка через 10 секунд")
            await asyncio.sleep(10)
            continue
        await asyncio.sleep(60)


async def supervise_monitor():
    while True:
        worker = asyncio.create_task(periodic_rss_check(), name="rss-worker")
        logger.info("Watchdog мониторинга запущен")
        while not worker.done():
            await asyncio.sleep(20)
            stalled_for = time.monotonic() - monitor_last_progress
            if stalled_for > 150:
                logger.error(
                    "RSS-мониторинг завис на этапе '%s' на %.0f сек; перезапускаю",
                    monitor_stage, stalled_for
                )
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                break
        if worker.done():
            try:
                worker.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("RSS-задача аварийно завершилась")
            else:
                logger.error("RSS-задача неожиданно завершилась")
        await asyncio.sleep(3)


async def handle_update(update):
    global last_update_at
    last_update_at = datetime.now(timezone.utc).isoformat()
    message = update.get("message") or update.get("edited_message")
    if not message:
        return
    text = (message.get("text") or "").strip()
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if not text or not chat_id:
        return
    match = re.match(r"^/ping(?:@([A-Za-z0-9_]+))?(?:\s|$)", text)
    if match:
        target_bot = match.group(1)
        if target_bot and bot_username and target_bot.lower() != bot_username.lower():
            return
        logger.info("Получена команда /ping от chat_id=%s", chat_id)
        await send_message(chat_id, "pong ✅")
        logger.info("Ответ pong отправлен в chat_id=%s", chat_id)


async def telegram_polling():
    global last_poll_success
    offset = None
    delay = 3
    logger.info("Запущен приём Telegram-команд через Bot API long polling")
    while True:
        try:
            payload = {"timeout": 25, "allowed_updates": ["message", "edited_message"]}
            if offset is not None:
                payload["offset"] = offset
            updates = await telegram_api("getUpdates", payload, timeout=40)
            last_poll_success = time.monotonic()
            delay = 3
            for update in updates:
                await handle_update(update)
                offset = update["update_id"] + 1
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка получения обновлений Telegram; повтор через %s сек", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


async def supervise_polling():
    while True:
        worker = asyncio.create_task(telegram_polling(), name="telegram-long-poll")
        try:
            await worker
        except asyncio.CancelledError:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            raise
        except Exception:
            logger.exception("Приём Telegram обновлений завершился; перезапуск через 3 сек")
            await asyncio.sleep(3)


async def health(request):
    now = time.monotonic()
    poll_age = now - last_poll_success if last_poll_success else None
    monitor_age = now - monitor_last_progress if monitor_last_progress else None
    poll_ok = poll_age is not None and poll_age < 90
    monitor_ok = monitor_age is not None and monitor_age < 180
    healthy = poll_ok and monitor_ok
    return web.json_response({
        "status": "ok" if healthy else "degraded",
        "telegram_polling_ok": poll_ok,
        "telegram_last_success_seconds_ago": round(poll_age, 1) if poll_age is not None else None,
        "last_update_at": last_update_at,
        "monitor_ok": monitor_ok,
        "monitor_stage": monitor_stage,
        "monitor_progress_seconds_ago": round(monitor_age, 1) if monitor_age is not None else None,
        "monitor_last_cycle": monitor_last_cycle,
        "time": datetime.now(timezone.utc).isoformat(),
    })


async def main():
    global http_session, bot_username, last_poll_success
    logger.info("Запуск HotBot1 (Telegram Bot API polling)")
    http_session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=45),
        connector=aiohttp.TCPConnector(limit=20, keepalive_timeout=30),
    )

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("HTTP health server запущен на порту %s", port)

    try:
        # Удаляем webhook: long polling несовместим с активным webhook.
        try:
            await telegram_api("deleteWebhook", {"drop_pending_updates": False}, timeout=12)
            logger.info("Webhook отключён; включён режим long polling")
        except Exception:
            logger.exception("Не удалось отключить webhook; polling будет повторять попытки")
        try:
            me = await telegram_api("getMe", timeout=12)
            bot_username = me.get("username")
            logger.info("Telegram Bot API авторизован: @%s", bot_username)
        except Exception:
            logger.exception("Первичная проверка Telegram API не прошла; запущу повторные попытки")

        last_poll_success = time.monotonic()
        mark_monitor_progress("запуск RSS")
        tasks = [
            asyncio.create_task(supervise_monitor(), name="rss-supervisor"),
            asyncio.create_task(supervise_polling(), name="telegram-supervisor"),
        ]
        logger.info("HotBot1 запущен: RSS-проверка раз в 60 секунд")
        await asyncio.gather(*tasks)
    finally:
        await runner.cleanup()
        await http_session.close()
        logger.info("HotBot1 остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Получен сигнал остановки")
