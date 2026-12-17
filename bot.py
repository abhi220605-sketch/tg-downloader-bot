import os
import re
import glob
import shutil
import asyncio
import logging
import tempfile
from urllib.parse import urlparse

import yt_dlp
from telegram import Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

import db
import keep_alive

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)

MAX_UPLOAD = 49 * 1024 * 1024  # Telegram bot upload limit is 50 MB
URL_RE = re.compile(r"https?://\S+")
ALLOWED_HOSTS = (
    "youtube.com", "youtu.be",
    "instagram.com",
    "facebook.com", "fb.watch", "fb.com",
    "pinterest.com", "pin.it",
)
STD_HEIGHTS = (240, 360, 480, 720, 1080)
AUDIO_BITRATES = (64, 128, 192, 320)

# max 2 downloads at the same time (Render free = 512 MB RAM)
slots = asyncio.Semaphore(2)

COOKIES = None


def prepare_cookies():
    """Optional: put cookies.txt as a Render Secret File -> /etc/secrets/cookies.txt"""
    global COOKIES
    src = "/etc/secrets/cookies.txt"
    if os.path.exists(src):
        COOKIES = "/tmp/cookies.txt"
        shutil.copyfile(src, COOKIES)  # secret files are read-only, yt-dlp needs a writable copy
        log.info("Cookies file loaded")


def is_allowed(url):
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in ALLOWED_HOSTS)


def short_err(e):
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
    return text.strip()[:250]


def fmt_duration(sec):
    if not sec:
        return "?"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def base_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
    }
    if COOKIES:
        opts["cookiefile"] = COOKIES
    return opts


def fetch_info(url):
    with yt_dlp.YoutubeDL(base_opts()) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if entries:
            info = entries[0]
    return info


def height_options(info):
    heights = {
        f["height"]
        for f in (info.get("formats") or [])
        if f.get("height") and f.get("vcodec") != "none"
    }
    if not heights:
        return []
    top = max(heights)
    opts = [h for h in STD_HEIGHTS if h <= top]
    if top <= 1080 and top not in opts:
        opts.append(top)
    return sorted(set(opts))


def download(url, kind, val):
    """Blocking download (runs in a thread). Returns (tmp_dir, file_path, info)."""
    tmp = tempfile.mkdtemp(prefix="dl_")
    opts = base_opts()
    opts["outtmpl"] = os.path.join(tmp, "%(id)s.%(ext)s")

    if kind == "v":
        h = int(val)
        if h:
            opts["format"] = (
                f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]"
                f"/best[height<={h}][ext=mp4]"
                f"/bestvideo[height<={h}]+bestaudio"
                f"/best[height<={h}]/best"
            )
        else:
            opts["format"] = "best"
        opts["merge_output_format"] = "mp4"
    else:
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(val),
            }
        ]
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        files = [
            f
            for f in glob.glob(os.path.join(tmp, "*"))
            if not f.endswith((".part", ".ytdl"))
        ]
        if not files:
            raise RuntimeError("Download ke baad file nahi mili")
        return tmp, max(files, key=os.path.getsize), info
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


# ---------------------------------------------------------------- handlers
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await asyncio.to_thread(db.save_user, update.effective_user)
    await update.message.reply_text(
        "Namaste! 👋\n"
        "YouTube, Instagram, Facebook ya Pinterest ka video link bhejo.\n"
        "Main Video ya Audio, aapki pasand ki quality me bhej dunga."
    )


async def stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ADMIN_ID or update.effective_user.id != ADMIN_ID:
        return
    s = await asyncio.to_thread(db.stats)
    await update.message.reply_text(
        f"👥 Users: {s['users']}\n⬇️ Downloads: {s['downloads']}\n💾 Storage: {s['backend']}"
    )


async def got_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    m = URL_RE.search(msg.text or "")
    if not m:
        return await msg.reply_text("Valid video link bhejo 🙂")
    url = m.group(0)
    if not is_allowed(url):
        return await msg.reply_text(
            "Sirf YouTube, Instagram, Facebook aur Pinterest ke links supported hain."
        )

    user = update.effective_user
    wait = await msg.reply_text("🔍 Link check ho raha hai...")
    try:
        info = await asyncio.to_thread(fetch_info, url)
    except Exception as e:
        log.warning("fetch_info failed: %s", e)
        return await wait.edit_text(f"❌ Is link se video nahi mil paya.\n{short_err(e)}")

    title = info.get("title") or "Video"
    await asyncio.to_thread(db.save_user, user)
    await asyncio.to_thread(
        db.set_pending,
        user.id,
        {"url": url, "title": title, "heights": height_options(info)},
    )
    kb = [[Btn("🎬 Video", callback_data="t:video"), Btn("🎵 Audio", callback_data="t:audio")]]
    await wait.edit_text(
        f"📌 {title[:150]}\n⏱ {fmt_duration(info.get('duration'))}\n\nKya chahiye?",
        reply_markup=Markup(kb),
    )


async def buttons(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    kind, val = q.data.split(":", 1)
    user = q.from_user
    chat_id = q.message.chat_id

    pending = await asyncio.to_thread(db.get_pending, user.id)
    if not pending:
        return await q.edit_message_text("Link purana ho gaya, dobara bhejo.")

    # step 2: choose quality
    if kind == "t":
        if val == "video":
            heights = pending.get("heights") or []
            if heights:
                row = [Btn(f"{h}p", callback_data=f"v:{h}") for h in heights]
            else:
                row = [Btn("Best", callback_data="v:0")]
        else:
            row = [Btn(f"{b} kbps", callback_data=f"a:{b}") for b in AUDIO_BITRATES]
        rows = [row[i : i + 3] for i in range(0, len(row), 3)]
        return await q.edit_message_text("Quality chuno:", reply_markup=Markup(rows))

    # step 3: download + send
    url = pending["url"]
    title = pending.get("title", "")
    await q.edit_message_text("⏳ Download ho raha hai, thoda wait karo...")
    tmp = None
    try:
        async with slots:
            tmp, path, info = await asyncio.to_thread(download, url, kind, val)
        size = os.path.getsize(path)
        if size > MAX_UPLOAD:
            await q.edit_message_text(
                f"❌ File {size // (1024 * 1024)}MB hai, Telegram bots 50MB tak hi bhej sakte hain.\n"
                "Kam quality try karo (link dobara bhejo)."
            )
            return

        await q.edit_message_text("📤 Upload ho raha hai...")
        caption = title[:1000]
        with open(path, "rb") as f:
            if kind == "a":
                await ctx.bot.send_audio(
                    chat_id, f, title=title[:100], caption=caption,
                    read_timeout=300, write_timeout=300, connect_timeout=30,
                )
            elif path.endswith(".mp4"):
                await ctx.bot.send_video(
                    chat_id, f, caption=caption, supports_streaming=True,
                    read_timeout=300, write_timeout=300, connect_timeout=30,
                )
            else:
                await ctx.bot.send_document(
                    chat_id, f, caption=caption,
                    read_timeout=300, write_timeout=300, connect_timeout=30,
                )
        await q.edit_message_text("✅ Ho gaya! Nayi link bhej sakte ho.")
        await asyncio.to_thread(
            db.log_download, user.id, url, "video" if kind == "v" else "audio", val, title, size
        )
    except Exception as e:
        log.warning("download failed: %s", e)
        await q.edit_message_text(f"❌ Error: {short_err(e)}")
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=ctx.error)


def main():
    if not TOKEN:
        raise SystemExit("BOT_TOKEN environment variable set karo")
    prepare_cookies()
    db.init()
    port = keep_alive.start()
    log.info("Health server on port %s", port)

    app = (
        ApplicationBuilder()
        .token(TOKEN)
        .concurrent_updates(True)  # so one long download does not block other users
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, got_link))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_error_handler(on_error)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
