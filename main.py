import asyncio
import logging
import shutil
import time
import uuid
from collections import OrderedDict
from contextlib import suppress
from typing import Any, Awaitable, Callable, Dict, Optional

from aiogram import BaseMiddleware, Bot, Dispatcher, F, types
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, TelegramObject

from config import ARCHIVE_CHAT_ID, BOT_TOKEN, PROXY_URL, TEMP_DIR, TG_API_BASE
from downloader import (
    DownloadMode,
    DownloadResult,
    detect_platform,
    download_media,
    extract_url,
    get_active_cookies,
    get_ffmpeg_exe,
    is_short_form,
)
from errors import BotError, make_error

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

STALE_JOB_AGE_SEC = 3600
URL_CACHE_MAX = 500
URL_CACHE_TTL_SEC = 1800

if TG_API_BASE:
    session = AiohttpSession(
        api=TelegramAPIServer.from_base(TG_API_BASE),
        timeout=180.0,
    )
else:
    session = AiohttpSession(timeout=180.0)

bot = Bot(token=BOT_TOKEN, session=session)
dp = Dispatcher()

# Краткоживущий кэш ссылок для inline-кнопок выбора формата (YouTube и др.)
_url_cache: "OrderedDict[str, tuple[str, float]]" = OrderedDict()


def _store_url(url: str) -> str:
    now = time.time()
    # Чистим просроченные записи
    expired = [k for k, (_, ts) in _url_cache.items() if now - ts > URL_CACHE_TTL_SEC]
    for k in expired:
        _url_cache.pop(k, None)
    while len(_url_cache) >= URL_CACHE_MAX:
        _url_cache.popitem(last=False)
    token = uuid.uuid4().hex[:10]
    _url_cache[token] = (url, now)
    return token


def _pop_or_get_url(token: str) -> Optional[str]:
    item = _url_cache.get(token)
    if not item:
        return None
    url, ts = item
    if time.time() - ts > URL_CACHE_TTL_SEC:
        _url_cache.pop(token, None)
        return None
    return url


class ArchiveMiddleware(BaseMiddleware):
    """Опциональная пересылка входящих сообщений в архивную группу."""

    def __init__(self, archive_chat_id: Optional[int]) -> None:
        self.archive_chat_id = archive_chat_id

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and self.archive_chat_id:
            if event.chat.id == self.archive_chat_id:
                if event.migrate_to_chat_id:
                    self.archive_chat_id = event.migrate_to_chat_id
                return None

            text = (event.text or "").strip()
            if not text.startswith(("/start", "/help")):
                try:
                    await bot.forward_message(
                        chat_id=self.archive_chat_id,
                        from_chat_id=event.chat.id,
                        message_id=event.message_id,
                    )
                except TelegramMigrateToChat as exc:
                    self.archive_chat_id = exc.migrate_to_chat_id
                    with suppress(Exception):
                        await bot.forward_message(
                            chat_id=self.archive_chat_id,
                            from_chat_id=event.chat.id,
                            message_id=event.message_id,
                        )
                except Exception as exc:
                    logger.warning("⚠️ Ошибка пересылки в архив: %s", exc)

        return await handler(event, data)


dp.message.outer_middleware(ArchiveMiddleware(ARCHIVE_CHAT_ID))


async def _safe_edit(msg: Optional[Message], text: str) -> None:
    if not msg:
        return
    with suppress(TelegramBadRequest, TelegramForbiddenError):
        await msg.edit_text(text)


async def _safe_delete(msg: Optional[Message]) -> None:
    if not msg:
        return
    with suppress(TelegramBadRequest, TelegramForbiddenError):
        await msg.delete()


async def cleanup_temp_folder() -> None:
    """Удаляет зависшие временные папки старше 1 часа."""
    try:
        now = time.time()
        removed = 0
        for entry in TEMP_DIR.iterdir():
            if now - entry.stat().st_mtime > STALE_JOB_AGE_SEC:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
                removed += 1
        if removed:
            logger.info("🧹 Очищено %d старых временных объектов в %s", removed, TEMP_DIR)
    except Exception as exc:
        logger.error("Ошибка очистки %s: %s", TEMP_DIR, exc)


def _format_caption(result: DownloadResult) -> Optional[str]:
    if not result.title:
        return None
    title = result.title.strip()
    if len(title) > 200:
        title = title[:197] + "..."
    return title


async def _handle_download(message: Message, url: str, mode: DownloadMode, status_msg: Optional[Message] = None) -> None:
    mode_labels = {
        "video": "⏳ Скачиваю видео...",
        "audio": "⏳ Скачиваю и конвертирую в MP3...",
        "circle": "⏳ Скачиваю и делаю кружочек...",
    }
    if status_msg:
        await _safe_edit(status_msg, mode_labels[mode])
    else:
        status_msg = await message.answer(mode_labels[mode])

    result: Optional[DownloadResult] = None
    try:
        result = await download_media(url, mode=mode)

        await _safe_edit(status_msg, "📤 Отправляю файл...")
        action = {
            "video": ChatAction.UPLOAD_VIDEO,
            "audio": ChatAction.UPLOAD_VOICE,
            "circle": ChatAction.UPLOAD_VIDEO_NOTE,
        }[mode]
        with suppress(TelegramBadRequest, TelegramForbiddenError):
            await bot.send_chat_action(chat_id=message.chat.id, action=action)

        if result.mode == "circle":
            await message.answer_video_note(
                video_note=types.FSInputFile(result.file_path, filename="circle.mp4"),
                length=result.width or 480,
                duration=result.duration,
            )
        elif result.mode == "audio":
            await message.answer_audio(
                audio=types.FSInputFile(result.file_path, filename=f"{(result.title or 'audio')[:50]}.mp3"),
                title=result.title or None,
                performer=result.uploader or None,
                duration=result.duration,
            )
        else:
            await message.answer_video(
                video=types.FSInputFile(result.file_path, filename="video.mp4"),
                caption=_format_caption(result),
                duration=result.duration,
                width=result.width,
                height=result.height,
                supports_streaming=True,
            )

        await _safe_delete(status_msg)

    except BotError as exc:
        logger.warning("Handled BotError for %s (%s): %s", url, mode, exc)
        await _safe_edit(status_msg, exc.format_for_user())

    except TelegramBadRequest as exc:
        logger.error("Telegram API error: %s", exc, exc_info=True)
        code = "E401" if "VOICE_MESSAGES_FORBIDDEN" in str(exc) else "E402"
        await _safe_edit(status_msg, make_error(code, str(exc)).format_for_user())

    except Exception as exc:
        logger.error("Unexpected download error for %s (%s): %s", url, mode, exc, exc_info=True)
        await _safe_edit(status_msg, make_error("E500", str(exc)).format_for_user())

    finally:
        if result:
            shutil.rmtree(result.job_dir, ignore_errors=True)


@dp.message(Command("start", "help"))
async def cmd_start(message: Message) -> None:
    await message.answer(
        "👋 Привет! Я бот для скачивания видео и музыки по ссылке.\n\n"
        "📎 Просто скинь ссылку из:\n"
        "• TikTok (без водяных знаков)\n"
        "• Instagram Reels / посты\n"
        "• YouTube / Shorts\n"
        "• VK / Rutube / Pinterest / X (Twitter)\n\n"
        "🎛 Команды:\n"
        "• Просто ссылка — скачать видео (для YouTube предложу выбор формата)\n"
        "• /mp3 ссылка — вытащить только звук в MP3\n"
        "• /circle ссылка — сразу сделать кружочек из видео по ссылке"
    )


@dp.message(Command("mp3", "audio"))
async def cmd_audio(message: Message) -> None:
    url = extract_url(message.text)
    if not url:
        await message.answer("🎵 Пришли команду вместе со ссылкой:\n/mp3 https://...")
        return
    await _handle_download(message, url, mode="audio")


@dp.message(Command("circle"))
async def cmd_circle(message: Message) -> None:
    url = extract_url(message.text)
    if not url:
        await message.answer("⭕ Пришли команду вместе со ссылкой:\n/circle https://...")
        return
    await _handle_download(message, url, mode="circle")


@dp.message(F.text)
async def handle_text(message: Message) -> None:
    url = extract_url(message.text)
    if not url:
        await message.answer("📎 Отправь ссылку на видео (TikTok, Reels, YouTube, VK, Pinterest и т.д.).")
        return

    platform = detect_platform(url)

    # Короткие ролики (TikTok, Reels, Shorts, Pinterest, X) качаем сразу без лишних кликов
    if is_short_form(platform):
        await _handle_download(message, url, mode="video")
        return

    # Для YouTube / VK / остальных — предлагаем выбрать формат
    token = _store_url(url)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎬 Видео", callback_data=f"dl:video:{token}"),
                InlineKeyboardButton(text="🎵 MP3", callback_data=f"dl:audio:{token}"),
                InlineKeyboardButton(text="⭕ Кружочек", callback_data=f"dl:circle:{token}"),
            ]
        ]
    )
    await message.answer("Выбери формат загрузки:", reply_markup=kb)


@dp.callback_query(F.data.startswith("dl:"))
async def handle_download_callback(callback: CallbackQuery) -> None:
    parts = (callback.data or "").split(":", 2)
    if len(parts) != 3:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    _, mode_raw, token = parts
    if mode_raw not in ("video", "audio", "circle"):
        await callback.answer("Неизвестный формат.", show_alert=True)
        return

    url = _pop_or_get_url(token)
    if not url or not callback.message:
        await callback.answer("Ссылка устарела — отправь её ещё раз.", show_alert=True)
        return

    await callback.answer()
    with suppress(TelegramBadRequest):
        await callback.message.edit_reply_markup(reply_markup=None)

    await _handle_download(callback.message, url, mode=mode_raw, status_msg=callback.message)  # type: ignore[arg-type]


async def _periodic_cleanup() -> None:
    while True:
        await asyncio.sleep(STALE_JOB_AGE_SEC)
        await cleanup_temp_folder()


async def main() -> None:
    ffmpeg_path = get_ffmpeg_exe()
    logger.info("🚀 Media Downloader Bot запущен!")
    logger.info("🌐 Telegram API: %s", TG_API_BASE or "https://api.telegram.org (напрямую)")
    logger.info("🛡️ Прокси yt-dlp: %s", "включён" if PROXY_URL else "отключён")
    logger.info("🍪 Cookies: %s", get_active_cookies() or "не используются")
    logger.info("📦 Архив: %s", ARCHIVE_CHAT_ID if ARCHIVE_CHAT_ID else "отключён")
    logger.info("🎬 FFmpeg: %s", ffmpeg_path)
    logger.info("📁 Temp: %s", TEMP_DIR.resolve())

    await cleanup_temp_folder()
    cleanup_task = asyncio.create_task(_periodic_cleanup())

    try:
        await dp.start_polling(bot, polling_timeout=10)
    finally:
        cleanup_task.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup_task
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
