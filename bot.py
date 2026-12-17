import os
import re
import glob
import time
import shutil
import asyncio
import logging
import tempfile
from urllib.parse import urlparse

import yt_dlp
from telegram import (
    Update,
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup as Markup,
)
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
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


def env_int(name, default):
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ config
TOKEN = os.getenv("BOT_TOKEN")
# ADMIN_ID can be one id or several separated by commas: 12345,67890
ADMIN_IDS = {int(x) for x in re.split(r"[,\s]+", os.getenv("ADMIN_ID", "")) if x.isdigit()}
FORCE_SUB = os.getenv("FORCE_SUB", "").strip()  # optional channel, e.g. @mychannel
if FORCE_SUB and not FORCE_SUB.startswith("@") and not FORCE_SUB.lstrip("-").isdigit():
    FORCE_SUB = "@" + FORCE_SUB
DAILY_LIMIT = env_int("DAILY_LIMIT", 30)  # downloads per user per day, 0 = unlimited
COOLDOWN = env_int("COOLDOWN", 5)  # seconds between two links of a user

MAX_UPLOAD = 49 * 1024 * 1024  # Telegram bot upload limit is 50 MB
MAX_DOWNLOAD = 200 * 1024 * 1024  # safety limit for the server disk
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
BANNED = set()
ACTIVE = {}  # user_id -> {"cancel": bool, "t": float}   (one download per user)
LAST = {}  # user_id -> time of last link (cooldown)

CANCEL_MARKUP = Markup([[Btn("❌ Cancel", callback_data="c:1")]])


# ------------------------------------------------------------------ helpers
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


def is_admin(update):
    return bool(update.effective_user) and update.effective_user.id in ADMIN_IDS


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


def fmt_size(n):
    if not n:
        return "?"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f}KB"
    if n < 1024 ** 3:
        return f"{n / 1024 / 1024:.1f}MB"
    return f"{n / 1024 ** 3:.2f}GB"


def qlabel(kind, quality):
    if kind == "audio":
        return f"{quality}kbps"
    return "best" if str(quality) in ("0", "", "None") else f"{quality}p"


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


def _fsize(f):
    return f.get("filesize") or f.get("filesize_approx") or 0


def quality_options(info):
    """[{'h': 720, 's': estimated_bytes_or_0}, ...]"""
    fmts = info.get("formats") or []
    audio = max(
        (_fsize(f) for f in fmts if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")),
        default=0,
    )
    out = []
    for h in height_options(info):
        cands = [f for f in fmts if f.get("height") == h and f.get("vcodec") != "none"]
        size = 0
        if cands:
            best = max(cands, key=_fsize)
            size = _fsize(best)
            if size and best.get("acodec") == "none":  # video-only stream, audio added later
                size += audio
        out.append({"h": h, "s": int(size)})
    return out


def pick_height(opts):
    """Best video quality that should fit into Telegram's 50 MB limit."""
    if not opts:
        return 0
    known = [o for o in opts if 0 < o["s"] <= MAX_UPLOAD]
    if known:
        return max(o["h"] for o in known)
    unknown = [o for o in opts if o["s"] == 0]
    if unknown:
        return min(o["h"] for o in unknown)
    return min(o["h"] for o in opts)


def pick_bitrate(duration):
    for b in sorted(AUDIO_BITRATES, reverse=True):
        if not duration or duration * b * 125 <= MAX_UPLOAD:
            return b
    return min(AUDIO_BITRATES)


def card_text(p):
    return (
        f"📌 {p['title'][:150]}\n"
        f"👤 {p.get('uploader') or '-'}\n"
        f"⏱ {fmt_duration(p.get('duration'))}"
    )


def type_markup():
    return Markup([[Btn("🎬 Video", callback_data="t:video"), Btn("🎵 Audio", callback_data="t:audio")]])


def quality_markup(p, kind):
    btns = []
    if kind == "video":
        opts = p.get("opts") or []
        if not opts:
            btns = [Btn("Best", callback_data="v:0")]
        for o in opts:
            big = o["s"] > MAX_UPLOAD
            label = ("🚫 " if big else "") + f"{o['h']}p"
            if o["s"]:
                label += f" · {fmt_size(o['s'])}"
            btns.append(Btn(label, callback_data="x:big" if big else f"v:{o['h']}"))
    else:
        dur = p.get("duration") or 0
        for b in AUDIO_BITRATES:
            size = dur * b * 125
            big = size > MAX_UPLOAD
            label = ("🚫 " if big else "") + f"{b} kbps"
            if size:
                label += f" · ~{fmt_size(size)}"
            btns.append(Btn(label, callback_data="x:big" if big else f"a:{b}"))
    rows = [btns[i: i + 2] for i in range(0, len(btns), 2)]
    rows.append([Btn("⬅️ Back", callback_data="t:back")])
    return Markup(rows)


def settings_markup(cur):
    def lbl(v, t):
        return ("✅ " if cur == v else "") + t

    return Markup(
        [[
            Btn(lbl("off", "Ask me"), callback_data="s:off"),
            Btn(lbl("video", "Auto Video"), callback_data="s:video"),
            Btn(lbl("audio", "Auto Audio"), callback_data="s:audio"),
        ]]
    )


SETTINGS_TEXT = (
    "⚙️ Settings\n\n"
    "• Ask me: link ke baad aap Video/Audio aur quality chunte ho\n"
    "• Auto Video: link bhejte hi best quality (50MB ke andar) me video\n"
    "• Auto Audio: link bhejte hi audio (mp3)"
)


async def edit(msg, text, markup=None):
    """Edit a text message or a photo caption, ignore harmless errors."""
    try:
        if getattr(msg, "photo", None):
            await msg.edit_caption(caption=text[:1000], reply_markup=markup)
        else:
            await msg.edit_text(text[:4000], reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("edit failed: %s", e)
    except TelegramError as e:
        log.warning("edit failed: %s", e)


# ------------------------------------------------------------------ gate / limits
async def is_subscribed(bot, uid):
    try:
        m = await bot.get_chat_member(FORCE_SUB, uid)
        return m.status in ("member", "administrator", "creator")
    except Exception as e:  # bot not admin in channel etc. -> do not block users
        log.warning("force-sub check failed: %s", e)
        return True


async def gate(update, ctx):
    """Ban + force-subscribe check. Returns True if the user may continue."""
    user = update.effective_user
    msg = update.effective_message
    if user.id in BANNED:
        await msg.reply_text("🚫 Aapko is bot se block kiya gaya hai.")
        return False
    if FORCE_SUB and user.id not in ADMIN_IDS and not await is_subscribed(ctx.bot, user.id):
        markup = None
        if FORCE_SUB.startswith("@"):
            markup = Markup([[Btn("📢 Channel join karo", url=f"https://t.me/{FORCE_SUB.lstrip('@')}")]])
        await msg.reply_text(
            "Bot use karne ke liye pehle hamara channel join karo, phir link dobara bhejo.",
            reply_markup=markup,
        )
        return False
    return True


def cooldown_left(uid):
    if COOLDOWN <= 0 or uid in ADMIN_IDS:
        return 0
    left = COOLDOWN - (time.time() - LAST.get(uid, 0))
    return int(left) + 1 if left > 0 else 0


async def over_limit(uid):
    if not DAILY_LIMIT or uid in ADMIN_IDS:
        return False
    return await asyncio.to_thread(db.count_today, uid) >= DAILY_LIMIT


# ------------------------------------------------------------------ downloading
def make_hook(loop, status, state):
    """Progress hook (runs inside the download thread)."""

    def hook(d):
        if state["cancel"]:
            raise RuntimeError("cancelled")
        if d.get("status") != "downloading":
            return
        now = time.time()
        if now - state["t"] < 4:  # edit at most every 4 seconds
            return
        state["t"] = now
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        done = d.get("downloaded_bytes") or 0
        text = "⏬ Download ho raha hai..."
        if total:
            text += f" {done * 100 / total:.0f}%"
        if d.get("speed"):
            text += f"\n⚡ {fmt_size(d['speed'])}/s"
        asyncio.run_coroutine_threadsafe(edit(status, text, CANCEL_MARKUP), loop)

    return hook


def download(url, kind, val, hook=None):
    """Blocking download (runs in a thread). kind: 'v' or 'a'. Returns (tmp_dir, file_path, info)."""
    tmp = tempfile.mkdtemp(prefix="dl_")
    opts = base_opts()
    opts["outtmpl"] = os.path.join(tmp, "%(id)s.%(ext)s")
    opts["max_filesize"] = MAX_DOWNLOAD
    if hook:
        opts["progress_hooks"] = [hook]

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
            raise RuntimeError("File nahi bani (shayad bahut badi hai). Kam quality try karo.")
        return tmp, max(files, key=os.path.getsize), info
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


async def send_file(bot, chat_id, path, kind, title):
    """Upload a file. Returns (file_id, type)."""
    caption = f"{title[:900]}\n\n🤖 via @{bot.username}" if bot.username else title[:1000]
    kw = dict(read_timeout=300, write_timeout=300, connect_timeout=30)
    with open(path, "rb") as f:
        if kind == "a":
            m = await bot.send_audio(chat_id, f, title=title[:100], caption=caption, **kw)
            return m.audio.file_id, "audio"
        if path.endswith(".mp4"):
            m = await bot.send_video(chat_id, f, caption=caption, supports_streaming=True, **kw)
            return m.video.file_id, "video"
        m = await bot.send_document(chat_id, f, caption=caption, **kw)
        return m.document.file_id, "document"


async def send_cached(bot, chat_id, hit, title):
    caption = f"{title[:900]}\n\n🤖 via @{bot.username}" if bot.username else title[:1000]
    if hit["type"] == "audio":
        await bot.send_audio(chat_id, hit["file_id"], title=title[:100], caption=caption)
    elif hit["type"] == "video":
        await bot.send_video(chat_id, hit["file_id"], caption=caption, supports_streaming=True)
    else:
        await bot.send_document(chat_id, hit["file_id"], caption=caption)


async def run_download(ctx, user, status, p, kind, val):
    """Download + send. `status` is the message that shows progress. kind: 'v' / 'a'."""
    if user.id in ACTIVE:
        return await edit(status, "⏳ Aapka ek download pehle se chal raha hai.")
    state = {"cancel": False, "t": 0.0}
    ACTIVE[user.id] = state
    tmp = None
    chat_id = status.chat_id
    url = p["url"]
    title = p.get("title") or "Video"
    vid = p.get("vid")
    kind_name = "video" if kind == "v" else "audio"
    val = str(val)
    try:
        if await over_limit(user.id):
            return await edit(
                status, f"🚫 Aaj ki limit ({DAILY_LIMIT} downloads) poori ho gayi. Kal dobara try karo."
            )

        # 1) already sent before? reuse Telegram's file_id (instant, no server work)
        cache_key = f"{vid}:{kind}:{val}" if vid else None
        if cache_key:
            hit = await asyncio.to_thread(db.cache_get, cache_key)
            if hit:
                try:
                    await edit(status, "⚡ Bhej raha hoon...")
                    await send_cached(ctx.bot, chat_id, hit, title)
                    await edit(status, "✅ Ho gaya! Nayi link bhej sakte ho.")
                    await asyncio.to_thread(db.log_download, user.id, url, kind_name, val, title, 0)
                    return
                except Exception as e:
                    log.warning("cache send failed (%s), downloading again", e)

        # 2) download
        queued = slots.locked()
        await edit(status, "⏳ Queue me hai..." if queued else "⏳ Download shuru...", CANCEL_MARKUP)
        loop = asyncio.get_running_loop()
        async with slots:
            tmp, path, info = await asyncio.to_thread(
                download, url, kind, val, make_hook(loop, status, state)
            )
        size = os.path.getsize(path)
        if size > MAX_UPLOAD:
            return await edit(
                status,
                f"❌ File {fmt_size(size)} hai, Telegram bots 50MB tak hi bhej sakte hain.\n"
                "Kam quality ke saath link dobara bhejo.",
            )

        # 3) upload
        await edit(status, "📤 Upload ho raha hai...")
        file_id, ftype = await send_file(ctx.bot, chat_id, path, kind, title)
        await edit(status, "✅ Ho gaya! Nayi link bhej sakte ho.")
        await asyncio.to_thread(db.log_download, user.id, url, kind_name, val, title, size)
        if cache_key:
            await asyncio.to_thread(db.cache_put, cache_key, file_id, ftype, title)
    except Exception as e:
        if state["cancel"]:
            await edit(status, "❌ Download cancel kar diya.")
        else:
            log.warning("download failed: %s", e)
            await edit(status, f"❌ Error: {short_err(e)}")
    finally:
        ACTIVE.pop(user.id, None)
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ link flow
async def process_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE, url, mode=None):
    """mode: None (ask / auto from settings), 'video' or 'audio' (from /video /audio)."""
    msg = update.effective_message
    user = update.effective_user
    if not await gate(update, ctx):
        return
    if not is_allowed(url):
        return await msg.reply_text(
            "Sirf YouTube, Instagram, Facebook aur Pinterest ke links supported hain."
        )
    if user.id in ACTIVE:
        return await msg.reply_text("⏳ Aapka ek download chal raha hai, pehle wo khatam hone do.")
    left = cooldown_left(user.id)
    if left:
        return await msg.reply_text(f"⏱ Thoda ruko, {left} second baad dobara link bhejo.")
    LAST[user.id] = time.time()
    if len(LAST) > 5000:
        LAST.clear()

    wait = await msg.reply_text("🔍 Link check ho raha hai...")
    try:
        info = await asyncio.to_thread(fetch_info, url)
    except Exception as e:
        log.warning("fetch_info failed: %s", e)
        return await edit(wait, f"❌ Is link se video nahi mil paya.\n{short_err(e)}")

    p = {
        "url": url,
        "title": info.get("title") or "Video",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration") or 0,
        "thumb": info.get("thumbnail") or "",
        "vid": f"{info.get('extractor_key') or 'x'}:{info.get('id')}" if info.get("id") else "",
        "opts": quality_options(info),
    }
    await asyncio.to_thread(db.save_user, user)
    await asyncio.to_thread(db.set_pending, user.id, p)

    # auto mode (from /settings) -> download directly
    if mode is None:
        settings = await asyncio.to_thread(db.get_settings, user.id)
        auto = settings.get("auto", "off")
        if auto == "video":
            return await run_download(ctx, user, wait, p, "v", pick_height(p["opts"]))
        if auto == "audio":
            return await run_download(ctx, user, wait, p, "a", pick_bitrate(p["duration"]))

    if mode == "video":
        text, markup = card_text(p) + "\n\nQuality chuno:", quality_markup(p, "video")
    elif mode == "audio":
        text, markup = card_text(p) + "\n\nQuality chuno:", quality_markup(p, "audio")
    else:
        text, markup = card_text(p) + "\n\nKya chahiye?", type_markup()

    # nice card with thumbnail, fall back to plain text if Telegram cannot load it
    if p["thumb"].startswith("http"):
        try:
            await msg.reply_photo(p["thumb"], caption=text[:1000], reply_markup=markup)
            try:
                await wait.delete()
            except TelegramError:
                pass
            return
        except Exception as e:
            log.info("thumbnail failed: %s", e)
    await edit(wait, text, markup)


async def got_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = URL_RE.search(update.message.text or "")
    if not m:
        return await update.message.reply_text("Valid video link bhejo 🙂\nMadad ke liye /help")
    await process_link(update, ctx, m.group(0))


async def _cmd_mode(update, ctx, mode):
    msg = update.message
    text = " ".join(ctx.args) if ctx.args else ""
    if not text and msg.reply_to_message and msg.reply_to_message.text:
        text = msg.reply_to_message.text
    m = URL_RE.search(text)
    if not m:
        return await msg.reply_text(f"Use: /{mode} <link>\nYa kisi link wale message ko reply karke /{mode} likho.")
    await process_link(update, ctx, m.group(0), mode=mode)


async def cmd_video(update, ctx):
    await _cmd_mode(update, ctx, "video")


async def cmd_audio(update, ctx):
    await _cmd_mode(update, ctx, "audio")


# ------------------------------------------------------------------ buttons
async def buttons(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    kind, _, val = q.data.partition(":")
    user = q.from_user
    msg = q.message

    if user.id in BANNED:
        return await q.answer("Aapko block kiya gaya hai.", show_alert=True)
    if kind == "x":
        return await q.answer("Ye file 50MB se badi hai, kam quality chuno.", show_alert=True)
    if kind == "c":
        st = ACTIVE.get(user.id)
        if st:
            st["cancel"] = True
        return await q.answer("Cancel kar raha hoon...")
    if kind in ("v", "a") and user.id in ACTIVE:
        return await q.answer("⏳ Ek download pehle se chal raha hai.", show_alert=True)
    await q.answer()

    if kind == "s":  # settings
        if val in ("off", "video", "audio"):
            await asyncio.to_thread(db.set_setting, user.id, "auto", val)
            await edit(msg, SETTINGS_TEXT, settings_markup(val))
        return
    if kind == "d":  # delete my data
        if val == "yes":
            await asyncio.to_thread(db.delete_user, user.id)
            await edit(msg, "🗑 Aapka saara data delete kar diya gaya.")
        else:
            await edit(msg, "Theek hai, data delete nahi kiya.")
        return

    p = await asyncio.to_thread(db.get_pending, user.id)
    if not p:
        return await edit(msg, "Link purana ho gaya, dobara bhejo.")

    if kind == "t":
        if val == "back":
            return await edit(msg, card_text(p) + "\n\nKya chahiye?", type_markup())
        return await edit(msg, card_text(p) + "\n\nQuality chuno:", quality_markup(p, val))

    if kind in ("v", "a"):
        await run_download(ctx, user, msg, p, kind, val)


# ------------------------------------------------------------------ user commands
def help_text():
    limit = f"{DAILY_LIMIT} downloads/din" if DAILY_LIMIT else "unlimited"
    return (
        "📖 Commands\n\n"
        "/start - bot shuru karo\n"
        "/video <link> - sirf video (MP4)\n"
        "/audio <link> - sirf audio (MP3)\n"
        "/history - aapke pichle 10 downloads\n"
        "/stats - aapka usage\n"
        "/settings - auto mode on/off\n"
        "/feedback <message> - suggestion ya problem bhejo\n"
        "/privacy - data policy\n"
        "/deletedata - apna saara data delete karo\n"
        "/about - bot ke bare me\n\n"
        "🌐 Supported: YouTube, Instagram, Facebook, Pinterest\n"
        f"📦 Limit: 50MB per file, {limit}\n"
        "💡 Tip: Bas link bhejo, baaki bot sambhal lega."
    )


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, ctx):
        return
    user = update.effective_user
    await asyncio.to_thread(db.save_user, user)
    await update.message.reply_text(
        f"Namaste {user.first_name}! 👋\n\n"
        "Main YouTube, Instagram, Facebook aur Pinterest ke videos Video (MP4) "
        "ya Audio (MP3) me download karke deta hoon.\n\n"
        "👉 Bas koi link bhejo.\n"
        "Saari commands ke liye /help dabao."
    )


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(help_text())


async def about(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🤖 Video & Audio Downloader Bot\n\n"
        "• Quality choose karo, size pehle hi dikhta hai\n"
        "• Progress bar aur cancel button\n"
        "• Auto mode, history, fast cache\n\n"
        "Sirf wahi content download karo jiska aapko haq ho."
    )


async def privacy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🔒 Privacy\n\n"
        "Hum sirf ye save karte hain: aapka Telegram ID, naam, settings aur download history "
        "(link, title). Downloaded files server pe save nahi hoti, bhejne ke baad delete ho jati hain.\n\n"
        "Apna saara data hatane ke liye /deletedata use karo."
    )


async def stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    s = await asyncio.to_thread(db.user_stats, uid)
    limit = "∞" if (not DAILY_LIMIT or uid in ADMIN_IDS) else DAILY_LIMIT
    since = s["first_seen"].strftime("%d %b %Y") if s.get("first_seen") else "-"
    await update.message.reply_text(
        "📊 Aapka usage\n\n"
        f"⬇️ Total downloads: {s['downloads']}\n"
        f"📅 Aaj: {s['today']} / {limit}\n"
        f"🗓 Member since: {since}"
    )


async def history_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    rows = await asyncio.to_thread(db.history, update.effective_user.id, 10)
    if not rows:
        return await update.message.reply_text("Abhi tak koi download nahi hua.")
    lines = []
    for i, r in enumerate(rows, 1):
        icon = "🎬" if r.get("kind") == "video" else "🎵"
        when = r["time"].strftime("%d %b") if r.get("time") else ""
        lines.append(f"{i}. {icon} {qlabel(r.get('kind'), r.get('quality'))} - {(r.get('title') or '')[:40]} ({when})")
    await update.message.reply_text("🕘 Aapke pichle downloads\n\n" + "\n".join(lines))


async def settings_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    s = await asyncio.to_thread(db.get_settings, update.effective_user.id)
    await update.message.reply_text(SETTINGS_TEXT, reply_markup=settings_markup(s.get("auto", "off")))


async def feedback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = " ".join(ctx.args).strip() if ctx.args else ""
    if not text:
        return await update.message.reply_text("Use: /feedback <aapka message>")
    user = update.effective_user
    await asyncio.to_thread(db.add_feedback, user.id, user.full_name, text[:1000])
    for aid in ADMIN_IDS:
        try:
            await ctx.bot.send_message(
                aid, f"💬 Feedback from {user.full_name} (id {user.id}):\n\n{text[:1000]}"
            )
        except Exception as e:
            log.warning("could not forward feedback: %s", e)
    await update.message.reply_text("Thanks! Aapka feedback mil gaya 🙏")


async def deletedata(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    kb = Markup([[Btn("🗑 Haan, delete karo", callback_data="d:yes"), Btn("Nahi", callback_data="d:no")]])
    await update.message.reply_text(
        "Aapka saara saved data (history, settings) delete ho jayega. Pakka?", reply_markup=kb
    )


# ------------------------------------------------------------------ admin commands
async def admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    s = await asyncio.to_thread(db.stats)
    await update.message.reply_text(
        "🛠 Admin dashboard\n\n"
        f"👥 Users: {s['users']}\n"
        f"⬇️ Total downloads: {s['downloads']}\n"
        f"📅 Aaj ke downloads: {s['today']}\n"
        f"🚫 Banned: {s['banned']}\n"
        f"⚙️ Abhi active: {len(ACTIVE)}\n"
        f"💾 Storage: {s['backend']}\n\n"
        "/broadcast <msg> - sabko message\n"
        "/ban <id>  /unban <id>"
    )


async def _send_one(bot, uid, reply, text):
    if reply:
        await bot.copy_message(uid, reply.chat_id, reply.message_id)
    else:
        await bot.send_message(uid, text)


async def broadcast(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    m = update.message
    reply = m.reply_to_message
    text = (m.text or "").partition(" ")[2].strip()
    if not reply and not text:
        return await m.reply_text("Use: /broadcast <message>\nYa kisi message ko reply karke /broadcast likho.")
    ids = await asyncio.to_thread(db.all_user_ids)
    status = await m.reply_text(f"📣 {len(ids)} users ko bhej raha hoon...")
    ok = fail = 0
    for uid in ids:
        try:
            try:
                await _send_one(ctx.bot, uid, reply, text)
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                await _send_one(ctx.bot, uid, reply, text)
            ok += 1
        except Forbidden:
            fail += 1
            await asyncio.to_thread(db.mark_blocked, uid)
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)  # ~20 messages/second, under Telegram's limit
    await edit(status, f"✅ Broadcast done.\nSent: {ok}\nFailed: {fail}")


async def ban_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    if not ctx.args or not ctx.args[0].lstrip("-").isdigit():
        return await update.message.reply_text("Use: /ban <user_id>")
    uid = int(ctx.args[0])
    if uid in ADMIN_IDS:
        return await update.message.reply_text("Admin ko ban nahi kar sakte.")
    BANNED.add(uid)
    await asyncio.to_thread(db.ban, uid)
    await update.message.reply_text(f"🚫 {uid} ban ho gaya.")


async def unban_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    if not ctx.args or not ctx.args[0].lstrip("-").isdigit():
        return await update.message.reply_text("Use: /unban <user_id>")
    uid = int(ctx.args[0])
    BANNED.discard(uid)
    await asyncio.to_thread(db.unban, uid)
    await update.message.reply_text(f"✅ {uid} unban ho gaya.")


# ------------------------------------------------------------------ setup
USER_COMMANDS = [
    BotCommand("start", "Bot shuru karo"),
    BotCommand("help", "Saari commands"),
    BotCommand("video", "Link se video download"),
    BotCommand("audio", "Link se audio (MP3) download"),
    BotCommand("history", "Pichle downloads"),
    BotCommand("stats", "Aapka usage"),
    BotCommand("settings", "Auto mode settings"),
    BotCommand("feedback", "Feedback bhejo"),
    BotCommand("privacy", "Privacy policy"),
    BotCommand("deletedata", "Apna data delete karo"),
    BotCommand("about", "Bot ke bare me"),
]
ADMIN_COMMANDS = [
    BotCommand("admin", "Admin dashboard"),
    BotCommand("broadcast", "Sabko message bhejo"),
    BotCommand("ban", "User ban karo"),
    BotCommand("unban", "User unban karo"),
]


async def post_init(app):
    try:
        await app.bot.set_my_commands(USER_COMMANDS)
        for aid in ADMIN_IDS:
            try:
                await app.bot.set_my_commands(
                    USER_COMMANDS + ADMIN_COMMANDS, scope=BotCommandScopeChat(aid)
                )
            except Exception as e:
                log.warning("admin commands for %s failed: %s", aid, e)
    except Exception as e:
        log.warning("set_my_commands failed: %s", e)


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=ctx.error)


def main():
    if not TOKEN:
        raise SystemExit("BOT_TOKEN environment variable set karo")
    prepare_cookies()
    db.init()
    BANNED.update(db.banned_ids())
    port = keep_alive.start()
    log.info("Health server on port %s", port)

    app = (
        ApplicationBuilder()
        .token(TOKEN)
        .concurrent_updates(True)  # one long download must not block other users
        .post_init(post_init)
        .build()
    )
    for name, fn in [
        ("start", start), ("help", help_cmd), ("about", about), ("privacy", privacy),
        ("stats", stats), ("history", history_cmd), ("settings", settings_cmd),
        ("feedback", feedback), ("deletedata", deletedata),
        ("video", cmd_video), ("audio", cmd_audio),
        ("admin", admin), ("broadcast", broadcast), ("ban", ban_cmd), ("unban", unban_cmd),
    ]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, got_link))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_error_handler(on_error)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
