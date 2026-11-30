"""Owner-approved Tsukiverse motion decks with a required X video attachment."""
import asyncio
import html
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

import requests
from tweepy import TweepyException

from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

HANDLE = "tsukiverseai"
MAX_VIDEO_BYTES = 20_000_000  # Telegram's hosted Bot API download limit.


class UploadFailure(Exception):
    """An upload failed before X was asked to create a post."""


def _x_status(error):
    response = getattr(error, "response", None)
    return f"HTTP {response.status_code}" if response is not None else type(error).__name__


def _upload_v2(api, filename):
    root = "https://api.x.com/2/media/upload"
    with requests.Session() as session:
        session.auth = api.auth.apply_auth()

        def request(stage, method, url, **kwargs):
            try:
                response = session.request(method, url, timeout=30, **kwargs)
                response.raise_for_status()
                return response.json().get("data", {}) if response.content else {}
            except (requests.RequestException, ValueError) as error:
                raise UploadFailure(f"X {stage} failed ({_x_status(error)}).") from None

        initialized = request("initialize", "POST", f"{root}/initialize", json={
            "media_type": "video/mp4",
            "media_category": "tweet_video",
            "total_bytes": Path(filename).stat().st_size,
        })
        media_id = initialized.get("id")
        if not isinstance(media_id, str) or not media_id.isdecimal():
            raise UploadFailure("X did not return a video media ID.")
        with open(filename, "rb") as video:
            for index, chunk in enumerate(iter(lambda: video.read(4 * 1024 * 1024), b"")):
                request("append", "POST", f"{root}/{media_id}/append",
                        data={"segment_index": index},
                        files={"media": ("chunk.mp4", chunk, "video/mp4")})

        finalized = request("finalize", "POST", f"{root}/{media_id}/finalize")
        processing = finalized.get("processing_info")
        deadline = time.monotonic() + 90
        while processing and processing.get("state") in ("pending", "in_progress"):
            if time.monotonic() >= deadline:
                raise UploadFailure("X timed out processing the video.")
            time.sleep(min(10, max(1, processing.get("check_after_secs", 1))))
            status = request("status", "GET", root,
                             params={"command": "STATUS", "media_id": media_id})
            processing = status.get("processing_info")
            if not processing:
                raise UploadFailure("X did not return a video processing status.")
        if processing and processing.get("state") != "succeeded":
            raise UploadFailure("X rejected the video during processing.")
        return media_id


def _caption(text):
    return "\n\n".join(line.strip() for line in text.splitlines() if line.strip())


def publish_video(client, api, filename, caption, before_create):
    """Resolve the account and upload the video before attempting a public write."""
    try:
        identity = client.get_me(user_auth=True).data
    except TweepyException as error:
        detail = str(error)
        if detail.startswith("today's budget:"):
            raise UploadFailure(detail) from None
        raise UploadFailure(f"X account verification failed ({_x_status(error)}).") from None
    if not identity or identity.username.casefold() != HANDLE:
        raise UploadFailure("X credentials do not belong to @tsukiverseai.")
    try:
        media = api.media_upload(
            filename=str(filename), chunked=True, media_category="tweet_video",
            wait_for_async_finalize=True,
        )
    except TweepyException:
        media_id = _upload_v2(api, filename)
    else:
        processing = getattr(media, "processing_info", None)
        if processing and processing.get("state") != "succeeded":
            raise UploadFailure("X did not finish processing the video.")
        media_id = getattr(media, "media_id_string", None)
        if not media_id:
            raise UploadFailure("X did not return a video media ID.")
    before_create()
    result = client.create_tweet(text=caption, media_ids=[media_id], user_auth=True)
    post_id = (result.data or {}).get("id")
    if not post_id:
        raise RuntimeError("X did not return a post ID.")
    return f"https://x.com/{HANDLE}/status/{post_id}"


def register(app, *, owner_id, read_state, write_state, publish, allowed, record_post):
    """Install the private deck queue without changing other posting modes."""
    locks = set()

    def owner(update):
        chat, user = update.effective_chat, update.effective_user
        return (owner_id > 0 and chat and user and chat.type == "private"
                and chat.id == user.id == owner_id)

    async def queue(update, context):
        if not owner(update):
            return
        message = update.effective_message
        raw = message.caption or message.text or ""
        caption = _caption(re.sub(r"^/xdeck(?:@\w+)?\s*", "", raw))
        source = message if message.video or message.document else message.reply_to_message
        video = source.video if source else None
        if source and source.document and source.document.mime_type == "video/mp4":
            video = source.document
        if (not video or not video.file_size or video.file_size > MAX_VIDEO_BYTES
                or not caption or len(caption) > 256 or not allowed(caption)):
            await message.reply_text(
                "Send an MP4 under 20 MB with /xdeck followed by the X caption, "
                "or reply to the MP4 with /xdeck and the caption (256 characters max)."
            )
            return
        key = f"xdeck:{message.chat_id}:{message.message_id}"
        buttons = InlineKeyboardMarkup([[
            InlineKeyboardButton("Post to X", callback_data=key),
            InlineKeyboardButton("Copy post", copy_text=CopyTextButton(caption)),
        ]])
        card = {
            "caption": f"@{HANDLE}\n\n<pre>{html.escape(caption)}</pre>",
            "parse_mode": "HTML",
            "reply_markup": buttons,
        }
        if source.document and video is source.document:
            await message.reply_document(video.file_id, **card)
        else:
            await message.reply_video(video.file_id, supports_streaming=True, **card)

    async def xdeck_callback(update, context):
        query = update.callback_query
        if not owner(update):
            await query.answer("Owner only.")
            return
        key = query.data
        state = read_state(key)
        if key in locks or state == "sending":
            await query.answer("A publish is in progress or needs an X check.")
            return
        if state.startswith("https://"):
            await query.answer("Already published.")
            await query.message.reply_text(state)
            return
        message = query.message
        video = message.video or message.document
        heading, _, caption = (message.caption or "").partition("\n\n")
        caption = _caption(caption)
        if (not message.from_user or message.from_user.id != context.bot.id or heading != f"@{HANDLE}"
                or not caption or not allowed(caption) or not video):
            await query.answer("This deck card is invalid.")
            return
        locks.add(key)
        try:
            await query.answer("Uploading the deck to X…")
            with TemporaryDirectory(prefix="tsuki-deck-") as folder:
                path = Path(folder) / "deck.mp4"
                telegram_file = await context.bot.get_file(video.file_id)
                await telegram_file.download_to_drive(path)
                url = await asyncio.to_thread(
                    publish, path, caption, lambda: write_state(key, "sending"),
                )
            write_state(key, url)
        except Exception as error:
            if read_state(key) == "sending":
                await message.reply_text(
                    "X did not confirm the post. Check @tsukiverseai before retrying."
                )
            else:
                await message.reply_text(
                    str(error) if isinstance(error, UploadFailure) else
                    f"The video post failed before publishing ({type(error).__name__})."
                )
            return
        finally:
            locks.discard(key)
        await message.reply_text(f"Posted to @{HANDLE} with the deck attached.\n\n{url}")
        record_post(caption, url)
        await query.edit_message_reply_markup()

    app.add_handler(CommandHandler("xdeck", queue, filters=filters.ChatType.PRIVATE))
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & (filters.VIDEO | filters.Document.VIDEO)
        & filters.CaptionRegex(r"^/xdeck(?:@\w+)?(?:\s|$)"), queue,
    ))
    app.add_handler(CallbackQueryHandler(xdeck_callback, pattern=r"^xdeck:\d+:\d+$"))
