import asyncio
import logging
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.types.input_file import FSInputFile
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from dotenv import load_dotenv


load_dotenv()
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("video_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "48"))
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024

router = Router()


class DownloadFlow(StatesGroup):
    choose_format = State()
    choose_quality = State()


ALLOWED_HOSTS = {
    "tiktok.com",
    "instagram.com",
    "instagr.am",
    "youtube.com",
    "youtu.be",
    "pinterest.com",
    "pin.it",
}

FORMATS = {
    "source": "Исходный формат",
    "mp4": "MP4",
    "mp3": "MP3 (аудио)",
}

QUALITIES = {
    "best": "Максимум",
    "720": "720p",
    "480": "480p",
}

WEBHOOK_PATH = "/telegram/webhook"


def quality_label(output_format: str, quality: str) -> str:
    if output_format == "mp3":
        return {"best": "320 kbps", "720": "192 kbps", "480": "128 kbps"}[quality]
    return QUALITIES[quality]


def is_supported_url(value: str) -> bool:
    try:
        parsed = urlparse(value.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and any(host == domain or host.endswith(f".{domain}") for domain in ALLOWED_HOSTS)
    )


def format_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Исходный", callback_data="fmt:source"),
                InlineKeyboardButton(text="MP4", callback_data="fmt:mp4"),
                InlineKeyboardButton(text="MP3", callback_data="fmt:mp3"),
            ]
        ]
    )


def quality_keyboard(output_format: str) -> InlineKeyboardMarkup:
    labels = {key: quality_label(output_format, key) for key in QUALITIES}
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=labels["best"], callback_data="quality:best"),
                InlineKeyboardButton(text=labels["720"], callback_data="quality:720"),
                InlineKeyboardButton(text=labels["480"], callback_data="quality:480"),
            ],
            [InlineKeyboardButton(text="← Формат", callback_data="back:format")],
        ]
    )


def download_media(url: str, output_format: str, quality: str, folder: str) -> Path:
    height = {"720": 720, "480": 480}.get(quality)
    options: dict = {
        "outtmpl": str(Path(folder) / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "max_filesize": MAX_FILE_BYTES,
        "socket_timeout": 30,
        "retries": 2,
        "fragment_retries": 2,
    }

    if height:
        options["format"] = (
            f"bestvideo[height<={height}]+bestaudio/"
            f"best[height<={height}]/best"
        )
    if output_format == "mp4":
        options["merge_output_format"] = "mp4"
        options["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]
    elif output_format == "mp3":
        options["format"] = "bestaudio/best"
        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": {"best": "320", "720": "192", "480": "128"}[quality],
            }
        ]

    with yt_dlp.YoutubeDL(options) as downloader:
        downloader.extract_info(url, download=True)

    candidates = [path for path in Path(folder).iterdir() if path.is_file()]
    if not candidates:
        raise RuntimeError("Загрузчик не создал файл")
    # yt-dlp may leave sidecar files; select the largest media file.
    media = [path for path in candidates if path.suffix.lower() not in {".part", ".json", ".description"}]
    result = max(media or candidates, key=lambda path: path.stat().st_size)
    if result.stat().st_size > MAX_FILE_BYTES:
        raise FileTooLarge
    return result


class FileTooLarge(Exception):
    pass


def friendly_error(error: Exception) -> str:
    if isinstance(error, FileTooLarge):
        return f"Файл больше лимита {MAX_FILE_MB} МБ. Попробуй выбрать 720p или 480p."
    if isinstance(error, yt_dlp.utils.DownloadError):
        details = str(error).lower()
        if "unsupported url" in details or "not a valid url" in details:
            return "Не получилось распознать эту ссылку. Проверь, что публикация открыта и ссылка скопирована целиком."
        if "private" in details or "login" in details or "sign in" in details:
            return "Этот материал закрыт или требует входа. Я могу скачивать только открытые публикации."
    return "Не удалось скачать публикацию. Возможно, ссылка устарела, контент закрыт или площадка временно не отвечает."


@router.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Пришли открытую ссылку на TikTok, Reels, YouTube или Pinterest.\n\n"
        "Я предложу формат и качество. Для TikTok загрузится версия без водяного знака, "
        "если площадка отдаёт чистый исходник. Используй бот только для материалов, "
        "которые ты вправе скачивать."
    )


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Готово, выбор сброшен. Пришли новую ссылку.")


@router.message(F.text | F.caption)
async def receive_link(message: Message, state: FSMContext, bot: Bot) -> None:
    text = (message.text or message.caption or "").strip()
    match = re.search(r"https?://\S+", text)
    url = match.group(0).rstrip(".,);]}") if match else ""
    if not is_supported_url(url):
        await message.answer("Пришли ссылку с TikTok, Instagram Reels, YouTube или Pinterest.")
        return

    await state.clear()
    if message.chat.type in {"group", "supergroup"}:
        status_message = await message.answer(
            "Скачиваю в исходном формате и максимальном доступном качестве…"
        )
        await download_and_send(bot, status_message, url, "source", "best")
        return

    await state.update_data(url=url)
    await state.set_state(DownloadFlow.choose_format)
    await message.answer("Какой формат отправить?", reply_markup=format_keyboard())


@router.callback_query(DownloadFlow.choose_format, F.data.startswith("fmt:"))
async def choose_format(callback: CallbackQuery, state: FSMContext) -> None:
    output_format = callback.data.split(":", 1)[1]
    if output_format not in FORMATS:
        await callback.answer("Неизвестный формат", show_alert=True)
        return
    await state.update_data(output_format=output_format)
    await state.set_state(DownloadFlow.choose_quality)
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(
            f"Формат: {FORMATS[output_format]}. Выбери качество:",
            reply_markup=quality_keyboard(output_format),
        )


@router.callback_query(DownloadFlow.choose_quality, F.data == "back:format")
async def back_to_format(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(DownloadFlow.choose_format)
    await callback.answer()
    if callback.message:
        await callback.message.edit_text("Какой формат отправить?", reply_markup=format_keyboard())


@router.callback_query(DownloadFlow.choose_quality, F.data.startswith("quality:"))
async def choose_quality(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    quality = callback.data.split(":", 1)[1]
    if quality not in QUALITIES:
        await callback.answer("Неизвестное качество", show_alert=True)
        return
    data = await state.get_data()
    url = data.get("url")
    output_format = data.get("output_format")
    if not url or output_format not in FORMATS:
        await state.clear()
        await callback.answer("Ссылка устарела. Пришли её ещё раз.", show_alert=True)
        return

    await callback.answer("Начинаю загрузку…")
    await state.clear()
    if callback.message:
        await callback.message.edit_text(
            f"Скачиваю: {FORMATS[output_format]}, {quality_label(output_format, quality)}. Это может занять время…"
        )
        await download_and_send(bot, callback.message, url, output_format, quality)


async def download_and_send(
    bot: Bot,
    status_message: Message,
    url: str,
    output_format: str,
    quality: str,
) -> None:
    try:
        with tempfile.TemporaryDirectory(prefix="social-downloader-") as folder:
            automatic_group = status_message.chat.type in {"group", "supergroup"}
            attempts = [quality]
            if automatic_group and output_format == "source" and quality == "best":
                attempts.extend(["720", "480"])

            file_path = None
            delivered_quality = quality
            for attempt in attempts:
                attempt_folder = Path(folder) / attempt
                attempt_folder.mkdir()
                try:
                    file_path = await asyncio.to_thread(
                        download_media, url, output_format, attempt, str(attempt_folder)
                    )
                    delivered_quality = attempt
                    break
                except FileTooLarge:
                    if attempt == attempts[-1]:
                        raise
                except yt_dlp.utils.DownloadError as error:
                    too_large = "max-filesize" in str(error).lower() or "larger than max" in str(error).lower()
                    if too_large and attempt != attempts[-1]:
                        continue
                    if too_large:
                        raise FileTooLarge from error
                    raise

            if file_path is None:
                raise FileTooLarge

            caption = f"Готово · {quality_label(output_format, delivered_quality)} · {FORMATS[output_format]}"
            media_file = FSInputFile(file_path, filename=file_path.name)
            if file_path.suffix.lower() == ".mp4":
                try:
                    await bot.send_video(
                        chat_id=status_message.chat.id,
                        message_thread_id=status_message.message_thread_id,
                        video=media_file,
                        caption=caption,
                        supports_streaming=True,
                    )
                except TelegramBadRequest:
                    # Some MP4 files use codecs Telegram cannot play inline.
                    await bot.send_document(
                        chat_id=status_message.chat.id,
                        message_thread_id=status_message.message_thread_id,
                        document=media_file,
                        caption=caption,
                    )
            else:
                await bot.send_document(
                    chat_id=status_message.chat.id,
                    message_thread_id=status_message.message_thread_id,
                    document=media_file,
                    caption=caption,
                )
            try:
                await status_message.delete()
            except TelegramBadRequest:
                pass
    except FileTooLarge as error:
        if status_message.chat.type in {"group", "supergroup"}:
            await status_message.edit_text(
                f"Видео превышает лимит {MAX_FILE_MB} МБ даже в 480p. Пришли ссылку боту в личные сообщения, чтобы выбрать качество вручную."
            )
        else:
            await status_message.edit_text(friendly_error(error))
    except Exception as error:
        logger.warning("Download failed: %s", error)
        await status_message.edit_text(friendly_error(error))


def create_dispatcher() -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    return dispatcher


async def configure_webhook(bot: Bot) -> None:
    base_url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if not base_url:
        raise RuntimeError("Render не передал RENDER_EXTERNAL_URL")
    if not secret:
        raise RuntimeError("Укажи WEBHOOK_SECRET в настройках Render")

    await bot.set_webhook(
        url=f"{base_url}{WEBHOOK_PATH}",
        secret_token=secret,
        allowed_updates=["message", "callback_query"],
    )
    logger.info("Telegram webhook configured")


async def health_check(_: web.Request) -> web.Response:
    return web.Response(text="ok")


def create_web_app() -> web.Application:
    if not BOT_TOKEN:
        raise RuntimeError("Укажи BOT_TOKEN в настройках Render")
    if not os.getenv("WEBHOOK_SECRET", "").strip():
        raise RuntimeError("Укажи WEBHOOK_SECRET в настройках Render")

    bot = Bot(token=BOT_TOKEN)
    dispatcher = create_dispatcher()
    dispatcher.startup.register(configure_webhook)

    app = web.Application()
    app.router.add_get("/healthz", health_check)
    SimpleRequestHandler(
        dispatcher=dispatcher,
        bot=bot,
        handle_in_background=True,
        secret_token=os.environ["WEBHOOK_SECRET"].strip(),
    ).register(app, path=WEBHOOK_PATH)
    setup_application(app, dispatcher, bot=bot)
    return app


async def run_polling() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Укажи BOT_TOKEN в переменных окружения или в .env")
    bot = Bot(token=BOT_TOKEN)
    dispatcher = create_dispatcher()
    await dispatcher.start_polling(bot)


if __name__ == "__main__":
    if os.getenv("RENDER") == "true":
        web.run_app(
            create_web_app(),
            host="0.0.0.0",
            port=int(os.getenv("PORT", "10000")),
        )
    else:
        asyncio.run(run_polling())
