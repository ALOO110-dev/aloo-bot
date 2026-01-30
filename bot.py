#!/usr/bin/env python3
import os
import re
import shutil
import tempfile
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess

from yt_dlp import YoutubeDL
from telegram import Update, InputFile
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

# Config: set TELEGRAM_TOKEN environment variable before running
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
if not TELEGRAM_TOKEN:
    raise RuntimeError("Please set TELEGRAM_TOKEN environment variable")

# Optional: maximum size (bytes) for sending as audio; Telegram bot max file size ~50 MB for normal accounts
MAX_FILE_SIZE = 49 * 1024 * 1024

# Executor for blocking IO (yt-dlp + ffmpeg)
executor = ThreadPoolExecutor(max_workers=2)

# Util: detect whether argument looks like a URL
URL_RE = re.compile(r"https?://", re.I)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Hi! Send /song <YouTube URL or search terms> and I'll download the audio and send it to you."
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("/song <query or url> — download audio and send it")


def yt_download_and_convert(query_or_url: str, tmpdir: str) -> dict:
    """
    Blocking function: uses yt-dlp to download best audio, then converts to mp3/m4a if needed.
    Returns dict: { 'filepath': str, 'title': str, 'ext': str, 'filesize': int }
    """
    # If not a URL, use ytsearch to find first match
    if URL_RE.search(query_or_url):
        ytdl_query = query_or_url
    else:
        ytdl_query = f"ytsearch1:{query_or_url}"

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": os.path.join(tmpdir, "%(title)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        # embed metadata where possible
        "addmetadata": True,
        "geo_bypass": True,
        "nocheckcertificate": True,
    }

    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(ytdl_query, download=False)
        # When ytsearch1 is used, info is a playlist-like dict with entries
        if "entries" in info:
            info = info["entries"][0]
        # Now download actual file
        # ydl.download expects a list
        ydl.download([info["webpage_url"]])

    # Find the downloaded file (match title)
    title = info.get("title", "audio")
    # The downloaded file extension from info
    ext = info.get("ext")
    # Construct expected path
    possible = list(Path(tmpdir).glob(f"{title}.*"))
    if not possible:
        # fallback: pick newest file in tmpdir
        files = sorted(Path(tmpdir).iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        if not files:
            raise RuntimeError("download failed: no file found")
        downloaded = files[0]
    else:
        downloaded = possible[0]

    filepath = str(downloaded)
    filesize = downloaded.stat().st_size

    # If file size is too big, we can still try (warning user), but Telegram might reject it.
    # Convert to mp3 (or keep as is if already a common audio)
    target_ext = "mp3"
    if downloaded.suffix.lower() in [".mp3", ".m4a", ".ogg", ".opus", ".flac", ".wav"]:
        # keep original
        return {"filepath": filepath, "title": title, "ext": downloaded.suffix.lstrip("."), "filesize": filesize}

    # Convert to mp3 using ffmpeg
    outpath = os.path.join(tmpdir, f"{title}.{target_ext}")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        filepath,
        "-vn",
        "-acodec",
        "libmp3lame",
        "-ab",
        "192k",
        outpath,
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    outsize = Path(outpath).stat().st_size
    return {"filepath": outpath, "title": title, "ext": target_ext, "filesize": outsize}


async def song_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return
    args = context.args
    if not args:
        await msg.reply_text("Usage: /song <YouTube URL or search query>")
        return

    query = " ".join(args)
    waiting = await msg.reply_text(f"Searching/downloading for: {query}\nThis may take a few seconds...")

    # Create temp dir
    tmpdir = tempfile.mkdtemp(prefix="tg-music-")
    loop = asyncio.get_running_loop()

    try:
        # run blocking download/convert in executor
        result = await loop.run_in_executor(executor, yt_download_and_convert, query, tmpdir)
        filepath = result["filepath"]
        title = result["title"]
        filesize = result["filesize"]

        if filesize > MAX_FILE_SIZE:
            await waiting.edit_text(
                f"Downloaded file is too large to send ({filesize/1024/1024:.1f} MB). Try a different query or stream solution."
            )
            return

        # Send file as audio (so Telegram treats it as music and shows player)
        with open(filepath, "rb") as f:
            await msg.reply_audio(audio=InputFile(f, filename=Path(filepath).name), caption=title)

        await waiting.delete()
    except Exception as e:
        await waiting.edit_text(f"Failed: {e}")
    finally:
        # cleanup
        try:
            shutil.rmtree(tmpdir)
        except Exception:
            pass


def main():
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("song", song_cmd))
    print("Bot running...")
    app.run_polling(allowed_updates=None)


if __name__ == "__main__":
    main()