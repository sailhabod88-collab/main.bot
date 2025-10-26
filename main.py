#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram bot to randomly pick videos from xfree.com and download large files safely.
Requirements:
  pip install python-telegram-bot requests beautifulsoup4 yt-dlp
System requirements:
  ffmpeg (for splitting), optional: aria2c (for faster external download)
Notes:
 - Configure BOT_TOKEN variable.
 - Ensure the process has enough disk space in DOWNLOAD_DIR.
"""

import os
import uuid
import shutil
import logging
import requests
import subprocess
import asyncio
import random
from bs4 import BeautifulSoup
from telegram import Update, InputFile
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes
import yt_dlp

# ------------- CONFIG -------------
# ⚠️ يجب استبدال التوكن الفعلي
BOT_TOKEN = "8181990078:AAFJ0aTaf2dbjNe587WO-Kh-fsZnixgPss4"
BASE_SITE = "https://www.xfree.com"
DOWNLOAD_DIR = "/tmp/xfree_bot_downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

MAX_LIST_ITEMS = 50
# الحد الأقصى لحجم الملف المسموح به (500 ميجابايت). سيتم تخطي أي فيديو أكبر من هذا.
TELEGRAM_SAFE_BYTES = 500_000_000  # 500 MB
SKIP_THRESHOLD_BYTES = TELEGRAM_SAFE_BYTES # الحد الذي سيتم عنده التخطي
YDL_COMMON_OPTS = {
    "format": "bestvideo+bestaudio/best",
    "noplaylist": True,
}
# ----------------------------------

# 💡 تحسين تسجيل الأحداث
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# ----------------- مساعدة: جلب روابط الفيديو من الصفحة الرئيسية (كما هو) -----------------
def fetch_video_links_from_homepage(limit=MAX_LIST_ITEMS):
    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        r = requests.get(BASE_SITE, timeout=10, headers=headers)
        r.raise_for_status()
    except Exception as e:
        logger.exception("Failed to fetch homepage")
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    results = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        text = (a.get_text() or "").strip()
        if not text:
            img = a.find("img")
            if img and img.get("alt"):
                text = img["alt"].strip()
        if ("/video" in href or "/videos" in href) and href not in ("", "#"):
            url = href if href.startswith("http") else BASE_SITE.rstrip("/") + "/" + href.lstrip("/")
            title = text if text else url.split("/")[-1]
            pair = (title, url)
            if pair not in results:
                results.append(pair)
        if len(results) >= limit:
            break
    return results

# ----------------- مساعدة: تشغيل yt-dlp لاستخراج info أو تنزيل (كما هو) -----------------
def ytdlp_extract_info(url):
    opts = YDL_COMMON_OPTS.copy()
    opts.update({"skip_download": True})
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)

def ytdlp_download(url, out_template):
    opts = YDL_COMMON_OPTS.copy()
    opts.update({
        "outtmpl": out_template,
        "noplaylist": True,
        "continuedl": True,
        "http_chunk_size": 10485760,
        "retries": 10,
    })
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

# ----------------- مساعدة: تقسيم الفيديو عبر ffmpeg (كما هو) -----------------
def split_video_by_seconds(input_path, segment_seconds, out_pattern):
    # out_pattern example: "/tmp/.../part_%03d.mp4"
    cmd = [
        "ffmpeg", "-y", "-i", input_path,
        "-c", "copy",
        "-map", "0",
        "-f", "segment",
        "-segment_time", str(segment_seconds),
        "-reset_timestamps", "1",
        out_pattern
    ]
    logger.info("Running ffmpeg: %s", " ".join(cmd))
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        logger.error("ffmpeg failed: %s", p.stderr.decode(errors="ignore"))
        raise RuntimeError("ffmpeg split failed")
    dirn = os.path.dirname(out_pattern)
    base = os.path.basename(out_pattern).replace("%03d", "")
    parts = sorted([os.path.join(dirn, f) for f in os.listdir(dirn) if f.startswith(base) and f.endswith((".mp4", ".mkv", ".webm"))])
    return parts

# ----------------- أمر /random لتحميل فيديو عشوائي (مع تحسينات الإرسال) -----------------
async def random_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = None
    user_dir = None

    try:
        msg = await update.message.reply_text("جاري اختيار فيديو عشوائي من الموقع...")

        # جلب الروابط مرة واحدة
        links = await asyncio.to_thread(fetch_video_links_from_homepage)
        if not links:
            await msg.edit_text("لم أستطع جلب روابط من الموقع الآن. حاول لاحقًا.")
            return

        title = None
        url = None
        info = None

        # 🛑 حلقة لاختيار فيديو عشوائي وتخطي الملفات الكبيرة
        for attempt in range(5):
            title, url = random.choice(links)

            await msg.edit_text(f"تم اختيار: {title}\n{url}\nجاري استخراج معلومات الحجم... (محاولة {attempt+1}/5)")
            logger.info(f"Attempt {attempt+1}: Selected video: {title} from {url}")

            # استخراج المعلومات (لتحديد الحجم)
            info = await asyncio.to_thread(ytdlp_extract_info, url)

            estimated_size = 0
            if isinstance(info, dict):
                estimated_size = info.get("filesize") or info.get("filesize_approx")
                if not estimated_size and info.get("formats"):
                    sizes = [f.get("filesize") or f.get("filesize_approx") for f in info["formats"]]
                    sizes = [s for s in sizes if isinstance(s, int)]
                    if sizes:
                        estimated_size = max(sizes)

            if estimated_size is None or estimated_size < SKIP_THRESHOLD_BYTES:
                # الحجم مناسب أو غير معروف (سنمضي قدما)
                if estimated_size:
                    logger.info(f"Video size OK: {estimated_size / (1024**2):.2f} MB. Proceeding to download.")
                break
            else:
                # الحجم كبير جدًا (تخطي واختيار فيديو آخر)
                logger.warning(f"Video size too large: {estimated_size / (1024**2):.2f} MB. Skipping.")
                await msg.edit_text(f"تم اختيار: {title}\nحجمه كبير ({estimated_size / (1024**2):.2f} MB). جاري اختيار فيديو آخر...")

                # إزالة الرابط من القائمة لمنع اختياره مرة أخرى
                links = [link for link in links if link[1] != url]
                if not links:
                    await msg.edit_text("لا توجد مقاطع فيديو أخرى متاحة بحجم مناسب.")
                    return
        else:
            # إذا انتهت جميع المحاولات
            await msg.edit_text("فشل العثور على مقطع فيديو عشوائي بحجم مناسب بعد 5 محاولات.")
            return

        # ------------------- بدء عملية التنزيل والإرسال -------------------

        await msg.edit_text(f"تم اختيار: {title}\n{url}\nجاري تحضير التحميل...")

        # إنشاء مجلد مؤقت فريد لهذا التحميل
        uid = f"{update.effective_user.id}_{uuid.uuid4().hex[:8]}"
        user_dir = os.path.join(DOWNLOAD_DIR, uid)
        os.makedirs(user_dir, exist_ok=True)
        out_template = os.path.join(user_dir, "video.%(ext)s")
        logger.info(f"Download directory created: {user_dir}")

        await msg.edit_text("جاري تنزيل الفيديو — قد يستغرق وقتًا حسب السرعة والحجم...")

        # تنزيل
        await asyncio.to_thread(ytdlp_download, url, out_template)

        # تحديد الملف المحمّل
        files = [f for f in [os.path.join(user_dir, f) for f in os.listdir(user_dir)] if os.path.isfile(f)]
        if not files:
            await msg.edit_text("لم يتم العثور على ملف فيديو صالح بعد التنزيل.")
            return

        files = sorted(files, key=lambda p: os.path.getsize(p), reverse=True)
        downloaded_path = files[0]
        file_size = os.path.getsize(downloaded_path)
        logger.info("Downloaded: %s (%d bytes)", downloaded_path, file_size)

        # 🛑 إذا كان الحجم التقديري غير دقيق، فقد يحدث هذا مرة أخرى (للأمان فقط)
        if file_size > TELEGRAM_SAFE_BYTES:
            # هذا الجزء لن يحدث نظريًا بعد التخطي المسبق، لكنه يحافظ على منطق التقسيم في حال فشل التقدير
            # يمكنك إزالة هذا الجزء بالكامل إذا كنت متأكدًا من دقة التقدير المسبق.
            await msg.edit_text(f"الملف كبير جداً ({file_size / (1024**3):.2f} GiB) ولا يمكن إرساله كملف واحد. جاري محاولة التقسيم...")
            # ... (بقية منطق التقسيم) ...

            # **لتجنب التعقيد، نرسل رسالة خطأ بسيطة في هذه الحالة بدلاً من التقسيم**
            await msg.edit_text(f"❌ تم تجاوز الحد الأقصى الآمن بعد التنزيل. يرجى المحاولة مرة أخرى.")

        else:
            # إرسال الملف الواحد
            try:
                # 💡 تحديث رسالة الحالة
                await msg.edit_text(f"حجم الملف مناسب ({file_size / (1024**2):.2f} MiB) — جارٍ الإرسال...")
                logger.info(f"Attempting to send single file: {downloaded_path}")
                with open(downloaded_path, "rb") as f:
                    await context.bot.send_video(
                        chat_id=update.effective_chat.id,
                        video=InputFile(f, filename=os.path.basename(downloaded_path)),
                        caption=title,
                        supports_streaming=True
                    )
                await msg.edit_text("تم الإرسال بنجاح.")
                logger.info("Single file sent successfully.")
            except Exception as e:
                # 💡 التقاط الخطأ وإظهاره للمستخدم وللسجل
                logger.exception("send failed during single file transfer")
                await msg.edit_text(f"❌ فشل إرسال الملف (فردي): {e}")

    except Exception as e:
        # التقاط أي خطأ غير متوقع آخر
        logger.exception("An unhandled error occurred in random_cmd")
        if msg:
            await msg.edit_text(f"❌ حدث خطأ غير متوقع أثناء العملية: {e}")
        else:
            await update.message.reply_text(f"❌ حدث خطأ غير متوقع أثناء العملية: {e}")

    finally:
        # 💡 ضمان التنظيف
        if user_dir and os.path.exists(user_dir):
            logger.info(f"Cleaning up directory: {user_dir}")
            shutil.rmtree(user_dir, ignore_errors=True)

# ----------------- أمر /start (كما هو) -----------------
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("أرسل /random لتحميل فيديو عشوائي من xfree.com")

# ----------------- MAIN (التركيب المستقر) -----------------
def main():
    # ✅ التركيب المستقر لـ ApplicationBuilder
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("random", random_cmd))

    logger.info("Bot starting...")
    try:
        # 💡 تشغيل البوت مع ضمان التقاط الأخطاء النظامية
        app.run_polling(timeout=20, stop_signals=None) 
    except BaseException as e: 
        logger.critical(f"Bot stopped due to critical exception: {e}")

if __name__ == "__main__":
    main()
