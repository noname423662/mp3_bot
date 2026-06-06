"""MP3 toolBot — Telegram-бот для редагування треків.

Запуск:
    export BOT_TOKEN="<токен від @BotFather>"
    python bot.py

Залежності: python-telegram-bot, mutagen, ffmpeg (системний).
"""
from __future__ import annotations

import html
import logging
import os
import re
import uuid

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import audio
from audio import TrackState

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("mp3bot")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
DEFAULT_COVER = os.path.join(BASE_DIR, "assets", "default_cover.jpg")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

MAX_AUDIO_MB = 50  # ліміт завантаження через Bot API

GREETING = (
    "\U0001f44b Привіт! Я <b>MP3 toolBot</b>.\n\n"
    "Надішли мені трек (аудіо) і я допоможу його відредагувати:\n"
    "\U0001f5bc обкладинка, \U0001f3f7 теги, \u2702 обрізка, "
    "\U0001f50a бас, \U0001f39a висота тону, "
    "\u26a1 швидкість, \U0001f399 голосове.\n\n"
    "\U0001f3a7 Чекаю на твій трек!"
)


# ---------------------------------------------------------------------------
# Допоміжні функції
# ---------------------------------------------------------------------------

def fmt_duration(seconds: float) -> str:
    seconds = int(round(seconds or 0))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _esc(value: str) -> str:
    return html.escape(value) if value else "\u2014"


def _voice_text(voice: bool) -> str:
    if voice:
        return "вкл \u2705 (трек буде у голосовому форматі)"
    return "викл \u274c (трек буде у звичайному вигляді)"


def build_caption(st: TrackState) -> str:
    return (
        "\U0001f3b5 <b>Информация о музыке</b>\n\n"
        f"\U0001f3bc Название трека: <code>{_esc(st.title)}</code>\n"
        f"\U0001f464 Исполнитель: <code>{_esc(st.artist)}</code>\n"
        f"\U0001f4bf Альбом: <code>{_esc(st.album)}</code>\n"
        f"\u23f1 Длительность: <code>{fmt_duration(st.duration)}</code>\n\n"
        "\u2796\u2796\u2796\u2796\u2796\u2796\u2796\u2796\u2796\u2796\n\n"
        f"\u26a1 Швидкість: {st.speed_label}\n"
        f"\U0001f50a Бас: {st.bass_label}\n"
        f"\U0001f39a Висота тону: {st.pitch_label}\n"
        f"\U0001f399 Голосове: {_voice_text(st.voice)}"
    )


def main_keyboard(st: TrackState) -> InlineKeyboardMarkup:
    voice_btn_text = "\U0001f399 Голосове: вкл \u2705" if st.voice else "\U0001f399 Голосове: викл \u274c"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("\U0001f5bc Фото", callback_data="menu_photo"),
         InlineKeyboardButton("\U0001f3f7 Теги", callback_data="menu_tags")],
        [InlineKeyboardButton("\u2702 Обрізати", callback_data="menu_trim"),
         InlineKeyboardButton("\U0001f50a Додати бас", callback_data="menu_bass")],
        [InlineKeyboardButton("\U0001f39a Висота звуку", callback_data="menu_pitch"),
         InlineKeyboardButton("\u26a1 Швидкість", callback_data="menu_speed")],
        [InlineKeyboardButton(voice_btn_text, callback_data="toggle_voice")],
        [InlineKeyboardButton("\U0001f4be Зберегти", callback_data="save")],
    ])


BACK_ONLY = InlineKeyboardMarkup(
    [[InlineKeyboardButton("\u2b05 Назад", callback_data="back")]]
)


def bass_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("\u274c Прибрати зміни", callback_data="bass:off")],
        [InlineKeyboardButton("\U0001f7e2 Легкий", callback_data="bass:light"),
         InlineKeyboardButton("\U0001f7e1 Середній", callback_data="bass:mid")],
        [InlineKeyboardButton("\U0001f7e0 Нормальний", callback_data="bass:normal"),
         InlineKeyboardButton("\U0001f534 Потужний", callback_data="bass:strong")],
        [InlineKeyboardButton("\u2b05 Назад", callback_data="back")],
    ])


def pitch_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("\u274c Прибрати зміни", callback_data="pitch:off")],
        [InlineKeyboardButton("-6", callback_data="pitch:-6"),
         InlineKeyboardButton("-4", callback_data="pitch:-4"),
         InlineKeyboardButton("-2", callback_data="pitch:-2")],
        [InlineKeyboardButton("+2", callback_data="pitch:2"),
         InlineKeyboardButton("+4", callback_data="pitch:4"),
         InlineKeyboardButton("+6", callback_data="pitch:6")],
        [InlineKeyboardButton("\u2b05 Назад", callback_data="back")],
    ])


def speed_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for v in audio.SPEED_VALUES:
        row.append(InlineKeyboardButton(f"{v:g}x", callback_data=f"speed:{v:g}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("\u2b05 Назад", callback_data="back")])
    return InlineKeyboardMarkup(rows)


def get_state(context: ContextTypes.DEFAULT_TYPE) -> TrackState | None:
    return context.user_data.get("track")


async def show_main(context: ContextTypes.DEFAULT_TYPE, st: TrackState) -> None:
    """Повертає інформаційну картку (caption + головне меню)."""
    st.awaiting = None
    await context.bot.edit_message_caption(
        chat_id=st.info_chat_id,
        message_id=st.info_message_id,
        caption=build_caption(st),
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(st),
    )


# ---------------------------------------------------------------------------
# Хендлери
# ---------------------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(GREETING, parse_mode=ParseMode.HTML)


async def on_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    audio_obj = msg.audio
    doc = msg.document

    file_id = None
    if audio_obj is not None:
        file_id = audio_obj.file_id
        file_size = audio_obj.file_size or 0
    elif doc is not None and (doc.mime_type or "").lower() in ("audio/mpeg", "audio/mp3"):
        file_id = doc.file_id
        file_size = doc.file_size or 0
    else:
        await msg.reply_text(
            "\u26a0\ufe0f Надішли, будь ласка, саме трек у форматі аудіо (MP3)."
        )
        return

    if file_size and file_size > MAX_AUDIO_MB * 1024 * 1024:
        await msg.reply_text(
            f"\u26a0\ufe0f Файл завеликий. Максимум для бота \u2014 {MAX_AUDIO_MB} МБ."
        )
        return

    # прибираємо попередній стан (якщо був)
    old = get_state(context)
    if old:
        old.cleanup()

    status = await msg.reply_text("\u23f3 Завантажую та аналізую трек\u2026")

    token = uuid.uuid4().hex
    src_path = os.path.join(DOWNLOAD_DIR, f"{token}.mp3")
    tg_file = await context.bot.get_file(file_id)
    await tg_file.download_to_drive(src_path)

    meta = audio.read_metadata(src_path)
    st = TrackState(
        src_path=src_path,
        title=meta["title"],
        artist=meta["artist"],
        album=meta["album"],
        duration=meta["duration"],
    )

    cover_out = os.path.join(DOWNLOAD_DIR, f"{token}_cover.jpg")
    cover = audio.extract_cover(src_path, cover_out)
    st.cover_path = cover  # None якщо немає вшитої обкладинки

    context.user_data["track"] = st

    cover_to_send = cover if cover else DEFAULT_COVER
    with open(cover_to_send, "rb") as f:
        sent = await msg.reply_photo(
            photo=f,
            caption=build_caption(st),
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(st),
        )
    st.info_chat_id = sent.chat_id
    st.info_message_id = sent.message_id

    try:
        await status.delete()
    except Exception:
        pass


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    st = get_state(context)
    if not st or st.awaiting != "photo":
        return  # ігноруємо фото поза режимом заміни обкладинки

    photo = update.message.photo[-1]  # найбільший розмір
    token = uuid.uuid4().hex
    cover_path = os.path.join(DOWNLOAD_DIR, f"{token}_usercover.jpg")
    tg_file = await context.bot.get_file(photo.file_id)
    await tg_file.download_to_drive(cover_path)
    st.cover_path = cover_path

    # оновлюємо зображення картки
    with open(cover_path, "rb") as f:
        await context.bot.edit_message_media(
            chat_id=st.info_chat_id,
            message_id=st.info_message_id,
            media=InputMediaPhoto(
                media=f, caption=build_caption(st), parse_mode=ParseMode.HTML
            ),
            reply_markup=main_keyboard(st),
        )
    st.awaiting = None
    try:
        await update.message.delete()
    except Exception:
        pass


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    st = get_state(context)
    if not st or st.awaiting not in ("tags", "trim"):
        await update.message.reply_text(
            "\U0001f3a7 Надішли трек у форматі аудіо (MP3), щоб почати редагування."
        )
        return

    text = update.message.text or ""

    if st.awaiting == "tags":
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if lines:
            st.title = lines[0]
        if len(lines) >= 2:
            st.artist = lines[1]
        if len(lines) >= 3:
            st.album = lines[2]
        await show_main(context, st)

    elif st.awaiting == "trim":
        times = re.findall(r"(\d{1,2}):(\d{2})", text)
        if len(times) < 2:
            await update.message.reply_text(
                "\u26a0\ufe0f Введи два значення у форматі 00:00 00:00 (від і до)."
            )
            return
        start = int(times[0][0]) * 60 + int(times[0][1])
        end = int(times[1][0]) * 60 + int(times[1][1])
        if end <= start:
            await update.message.reply_text("\u26a0\ufe0f Кінець має бути більшим за початок.")
            return
        if st.duration and end > st.duration + 1:
            await update.message.reply_text(
                f"\u26a0\ufe0f Трек триває лише {fmt_duration(st.duration)}."
            )
            return
        st.trim_start = float(start)
        st.trim_end = float(end)
        await show_main(context, st)

    try:
        await update.message.delete()
    except Exception:
        pass


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data
    st = get_state(context)

    if not st:
        await query.answer("Спочатку надішли трек \U0001f3a7", show_alert=True)
        return

    async def edit_prompt(caption: str, markup: InlineKeyboardMarkup) -> None:
        await context.bot.edit_message_caption(
            chat_id=st.info_chat_id,
            message_id=st.info_message_id,
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )

    # --- підменю ---
    if data == "menu_photo":
        st.awaiting = "photo"
        await edit_prompt(
            "\U0001f5bc Надішли фото, яке хочеш поставити на обкладинку.\n\n"
            "Або натисни \u00abНазад\u00bb, щоб повернутись до редагування.",
            BACK_ONLY,
        )
    elif data == "menu_tags":
        st.awaiting = "tags"
        await edit_prompt(
            "\U0001f3f7 Надішли теги трьома рядками:\n\n"
            "<code>Назва треку\nВиконавець\nАльбом</code>\n\n"
            "Наприклад:\n1\n2\n3\n\n"
            "Або натисни \u00abНазад\u00bb.",
            BACK_ONLY,
        )
    elif data == "menu_trim":
        st.awaiting = "trim"
        await edit_prompt(
            "\u2702 Введи числа від 00:00 до 00:00, щоб обрізати трек.\n\n"
            f"Тривалість треку: <code>{fmt_duration(st.duration)}</code>\n"
            "Наприклад: <code>00:15 01:30</code>\n\n"
            "Або натисни \u00abНазад\u00bb.",
            BACK_ONLY,
        )
    elif data == "menu_bass":
        st.awaiting = None
        await edit_prompt(
            "\U0001f50a Виберіть потрібний вам бас:",
            bass_keyboard(),
        )
    elif data == "menu_pitch":
        st.awaiting = None
        await edit_prompt(
            "\U0001f39a Виберіть потрібний вам тон:",
            pitch_keyboard(),
        )
    elif data == "menu_speed":
        st.awaiting = None
        await edit_prompt(
            "\u26a1 Виберіть потрібну вам швидкість:",
            speed_keyboard(),
        )

    # --- вибір значень ---
    elif data.startswith("bass:"):
        val = data.split(":", 1)[1]
        st.bass = None if val == "off" else val
        await show_main(context, st)
    elif data.startswith("pitch:"):
        val = data.split(":", 1)[1]
        st.pitch = None if val == "off" else int(val)
        await show_main(context, st)
    elif data.startswith("speed:"):
        st.speed = float(data.split(":", 1)[1])
        await show_main(context, st)

    elif data == "toggle_voice":
        st.voice = not st.voice
        await show_main(context, st)

    elif data == "back":
        await show_main(context, st)

    elif data == "save":
        await do_save(update, context, st)


async def do_save(update: Update, context: ContextTypes.DEFAULT_TYPE, st: TrackState) -> None:
    chat_id = st.info_chat_id
    status = await context.bot.send_message(chat_id, "\U0001f4be Обробляю та зберігаю трек\u2026")
    try:
        out_path = await audio.render(st, DOWNLOAD_DIR)
    except Exception as exc:
        logger.exception("render failed")
        await status.edit_text(f"\u274c Помилка обробки:\n{exc}")
        return

    duration = int(round(st.effective_duration))
    safe_title = re.sub(r"[^\w\-. ]", "_", (st.title or "track")).strip() or "track"

    try:
        if st.voice:
            with open(out_path, "rb") as f:
                await context.bot.send_voice(chat_id, voice=f, duration=duration or None)
        else:
            thumb = st.cover_path if (st.cover_path and os.path.exists(st.cover_path)) else None
            with open(out_path, "rb") as audio_f:
                kwargs: dict = {
                    "chat_id": chat_id,
                    "audio": audio_f,
                    "title": st.title or None,
                    "performer": st.artist or None,
                    "duration": duration or None,
                    "filename": f"{safe_title}.mp3",
                }
                if thumb:
                    with open(thumb, "rb") as th:
                        await context.bot.send_audio(thumbnail=th, **kwargs)
                else:
                    await context.bot.send_audio(**kwargs)
        await status.delete()
    except Exception as exc:
        logger.exception("send failed")
        await status.edit_text(f"\u274c Не вдалося надіслати файл:\n{exc}")
    finally:
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except OSError:
            pass


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Помилка обробки оновлення", exc_info=context.error)


def main() -> None:
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit(
            "Не знайдено BOT_TOKEN. Встанови змінну середовища:\n"
            '  export BOT_TOKEN="<токен від @BotFather>"'
        )
    if not audio.ffmpeg_available():
        raise SystemExit(
            "Не знайдено ffmpeg/ffprobe. У Termux встанови: pkg install ffmpeg"
        )

    app = Application.builder().token(token).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(MessageHandler(filters.AUDIO | filters.Document.AUDIO, on_audio))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_error_handler(on_error)

    logger.info("MP3 toolBot запущено. Очікую повідомлення...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
