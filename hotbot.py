import os
import sys
import time
import asyncio
import logging
import html
import feedparser
import aiohttp
from aiohttp import web
from telethon import TelegramClient, events
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
from dotenv import load_dotenv

# Загружаем .env для локального запуска.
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


api_id = get_env_var("API_ID", int)
api_hash = get_env_var("API_HASH")
bot_token = get_env_var("BOT_TOKEN")
user_id = get_env_var("USER_ID", int)

# Telethon сам переподключается при временных сетевых сбоях.
client = TelegramClient(
    "monitor_session",
    api_id,
    api_hash,
    connection_retries=None,
    retry_delay=5,
    auto_reconnect=True,
    request_retries=5,
    timeout=10,
)

keywords = [
    "умер", "умер актер", "зеленская", "умер писатель", "туристка",
    "умер заслуженный", "умер певец", "умер артист", "мертвым", "тело",
    "скончался", "ушел из жизни", "dead", "passed away"
]

rss_urls = [
    "https://www.tass.ru/rss/v2.xml",
    "https://ria.ru/export/rss2/index.xml",
    "https://www.interfax.ru/rss.asp",
    "https://russian.rt.com/rss",
    "https://lenta.ru/rss/news",
    "http://feeds.reuters.com/Reuters/worldNews",
    "https://apnews.com/apf-topnews?format=rss",
]

# Отдельные тематические RSS Google News: здесь нужны все новости о людях,
# а не только публикации со словами о смерти. Запросы включают варианты
# написания имён на русском, украинском, английском и французском.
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

# Отдельный watchdog следит за задачей мониторинга, а не только за сокетом Telegram.
monitor_last_progress_at = time.monotonic()
monitor_stage = "запуск"


def mark_monitor_progress(stage):
    global monitor_last_progress_at, monitor_stage
    monitor_last_progress_at = time.monotonic()
    monitor_stage = stage

async def check_rss():
    new_links_count = 0
    for index, url in enumerate(rss_urls, start=1):
        mark_monitor_progress(f"основной RSS {index}/{len(rss_urls)}")
        try:
            # feedparser.parse(url) синхронно блокировал event loop на время сети.
            parsed = await asyncio.wait_for(
                asyncio.to_thread(feedparser.parse, url),
                timeout=40,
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
                    await client.send_message(user_id, f"⚡ [RSS] {title}\n{link}")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка при обработке RSS %s", url)

    logger.info("Проверка RSS завершена. Новых ссылок: %s", new_links_count)


async def check_topic_rss():
    """Отправляет только новые публикации тематических лент за последние 48 часов."""
    global topic_feeds_initialized
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=48)
    max_per_topic = 3
    new_links_count = 0

    for topic, url in topic_rss_urls.items():
        mark_monitor_progress(f"тематический RSS: {topic}")
        try:
            parsed = await asyncio.wait_for(
                asyncio.to_thread(feedparser.parse, url),
                timeout=40,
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

            # Первый запуск после деплоя: запоминаем текущую выдачу как базовую,
            # чтобы не засыпать пользователя архивными публикациями.
            if not topic_feeds_initialized:
                for _, _, link in recent_entries:
                    sent_links.add(link)
                logger.info(
                    "[ТЕМА: %s] Начальная синхронизация: сохранено %s свежих ссылок без рассылки",
                    topic, len(recent_entries)
                )
                continue

            sent_for_topic = 0
            for published_at, title, link in recent_entries:
                if link in sent_links or sent_for_topic >= max_per_topic:
                    continue
                sent_links.add(link)
                sent_for_topic += 1
                new_links_count += 1
                logger.info("[ТЕМА: %s] Новая публикация: %s", topic, title)
                safe_title = html.escape(title)
                await client.send_message(
                    user_id,
                    f"📰 <b>{html.escape(topic)}</b>\n{safe_title}\n"
                    f'<a href="{html.escape(link, quote=True)}">Открыть источник</a>',
                    parse_mode="html",
                    link_preview=False,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка тематического RSS для %s (%s)", topic, url)

    if not topic_feeds_initialized:
        topic_feeds_initialized = True
    logger.info("Проверка тематических RSS завершена. Новых ссылок: %s", new_links_count)


async def check_tass_keywords():
    mark_monitor_progress("RSS ТАСС")
    url = "https://tass.ru/feed"
    try:
        timeout = aiohttp.ClientTimeout(total=25)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    logger.warning("Ошибка загрузки TASS: HTTP %s", resp.status)
                    return
                html = await resp.text()
                soup = BeautifulSoup(html, "html.parser")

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
                        sent_links.add(link)
                        logger.info("[TASS] Новость: %s", title)
                        await client.send_message(user_id, f"⚡ [TASS] {title}\n{link}")
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Ошибка при проверке TASS")


async def periodic_rss_check():
    while True:
        started = datetime.now()
        try:
            logger.info("Начинаю цикл проверки источников")
            await check_rss()
            await check_topic_rss()
            await check_tass_keywords()
            logger.info("Цикл проверки источников завершён за %.1f сек",
                        (datetime.now() - started).total_seconds())
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Сбой цикла мониторинга; следующая попытка через 10 секунд")
            await asyncio.sleep(10)
            continue
        await asyncio.sleep(60)


async def monitor_supervisor():
    """Перезапускает только зависшую задачу мониторинга, не трогая HTTP и Telegram."""
    while True:
        worker = asyncio.create_task(periodic_rss_check(), name="news-monitor-worker")
        logger.info("Watchdog мониторинга запустил рабочую задачу")
        while not worker.done():
            await asyncio.sleep(30)
            stalled_for = time.monotonic() - monitor_last_progress_at
            if stalled_for > 180:
                logger.error(
                    "Мониторинг не продвигался %.0f сек (этап: %s); перезапускаю задачу",
                    stalled_for, monitor_stage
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
                logger.exception("Рабочая задача мониторинга аварийно завершилась")
            else:
                logger.error("Рабочая задача мониторинга неожиданно завершилась без ошибки")
        mark_monitor_progress("перезапуск мониторинга")
        await asyncio.sleep(5)


async def telegram_connection_guard():
    """Проверяет живость Telegram-соединения и восстанавливает его при сбое."""
    retry_delay = 5
    while True:
        try:
            if not client.is_connected():
                logger.warning("Соединение Telethon потеряно; пробую подключиться")
                await client.connect()

            if not await client.is_user_authorized():
                logger.error("Сессия Telegram не авторизована; повторная авторизация бота")
                await client.start(bot_token=bot_token)

            # RPC-проверка выявляет ситуацию, когда сокет формально подключён,
            # но запросы к Telegram уже не проходят.
            await asyncio.wait_for(client.get_me(), timeout=20)
            if retry_delay != 5:
                logger.info("Соединение с Telegram восстановлено")
            retry_delay = 5
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Проверка Telegram не прошла; повтор через %s сек", retry_delay)
            try:
                await client.disconnect()
            except Exception:
                logger.exception("Ошибка при отключении нерабочего соединения")
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)
            continue

        await asyncio.sleep(30)


async def clear_unused_webhook():
    """Бот получает обновления через Telethon, поэтому Bot API webhook не нужен."""
    url = f"https://api.telegram.org/bot{bot_token}/deleteWebhook"
    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json={"drop_pending_updates": False}) as resp:
                result = await resp.json()
                if resp.status == 200 and result.get("ok"):
                    logger.info("Неиспользуемый Bot API webhook отключён")
                else:
                    logger.warning("Не удалось отключить Bot API webhook: %s", result)
    except Exception:
        # Ошибка очистки webhook не должна мешать запуску Telethon.
        logger.exception("Не удалось проверить/отключить Bot API webhook")


async def health(request):
    connected = client.is_connected()
    progress_age = time.monotonic() - monitor_last_progress_at
    monitor_stalled = progress_age > 180
    healthy = connected and not monitor_stalled
    return web.json_response({
        "status": "ok" if healthy else "degraded",
        "telegram_connected": connected,
        "monitor_stalled": monitor_stalled,
        "monitor_stage": monitor_stage,
        "monitor_progress_seconds_ago": round(progress_age, 1),
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
    })


async def main():
    logger.info("Запуск HotBot1")
    await client.start(bot_token=bot_token)
    me = await client.get_me()
    logger.info("Telethon подключён. Бот авторизован: %s", getattr(me, "username", None))

    await clear_unused_webhook()

    monitor_task = asyncio.create_task(monitor_supervisor(), name="news-monitor-watchdog")
    guard_task = asyncio.create_task(telegram_connection_guard(), name="telegram-watchdog")

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("HTTP health server запущен на порту %s (/health)", port)
    logger.info("Мониторинг новостей запущен; интервал проверки — 60 секунд")

    try:
        await asyncio.gather(monitor_task, guard_task)
    finally:
        for task in (monitor_task, guard_task):
            task.cancel()
        await asyncio.gather(monitor_task, guard_task, return_exceptions=True)
        await runner.cleanup()
        await client.disconnect()
        logger.info("HotBot1 остановлен")


@client.on(events.NewMessage(pattern=r"^/ping(?:@\w+)?(?:\s|$)"))
async def ping_handler(event):
    logger.info("Получена команда /ping")
    try:
        await event.respond("pong ✅")
        logger.info("Ответ pong отправлен")
    except Exception:
        logger.exception("Не удалось отправить ответ на /ping")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Получен сигнал остановки")
