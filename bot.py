# bot.py
import json
import logging
import os
import threading
import time
from pathlib import Path

import telebot
from dotenv import load_dotenv
from instagrapi import Client
from instagrapi.exceptions import (
    ChallengeRequired,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
)
from telebot.apihelper import ApiTelegramException

load_dotenv()
logging.basicConfig(level=logging.INFO)

SESSION = Path("session.json")
DONE = Path("done.json")
PER_MINUTE = 10
BLOCKED = (ChallengeRequired, FeedbackRequired, LoginRequired, PleaseWaitFewMinutes)

bot = telebot.TeleBot(os.environ["BOT_TOKEN"])
stop = threading.Event()
busy = threading.Lock()
progress = ""


def private(message) -> bool:
    return message.chat.type == "private"


def new_client() -> Client:
    return Client(delay_range=[1, 3])


def process(chat_id: int, name: str, items: list, action):
    """Jalankan action untuk tiap item, PER_MINUTE item per menit."""
    global progress
    total, success, failed_in_row = len(items), 0, 0
    bot.send_message(chat_id, f"{name}: {total} akun.")

    for number, item in enumerate(items, 1):
        if stop.is_set():
            break
        started = time.monotonic()

        try:
            action(item)
            success += 1
            failed_in_row = 0
        except BLOCKED:
            raise
        except Exception:
            logging.exception("%s gagal", name)
            failed_in_row += 1
            if failed_in_row == 3:
                bot.send_message(chat_id, f"{name}: gagal 3 kali berturut-turut.")
                break

        progress = f"{name}: {number}/{total}"
        if number % PER_MINUTE == 0:
            bot.send_message(chat_id, progress)
        if number < total:
            stop.wait(max(0, 60 / PER_MINUTE - (time.monotonic() - started)))

    bot.send_message(chat_id, f"{name} selesai: {success}/{total} berhasil.")


def follback(cl: Client, chat_id: int):
    done = set(json.loads(DONE.read_text())) if DONE.exists() else set()
    bot.send_message(chat_id, "Mengambil daftar followers...")
    followers = cl.user_followers(str(cl.user_id), use_cache=False, amount=0)
    following = cl.user_following(str(cl.user_id), use_cache=False, amount=0)
    targets = [pk for pk in followers if pk not in following and pk not in done]

    def follow(pk: str):
        if not cl.user_follow(pk):
            raise RuntimeError(f"follow ditolak: {pk}")
        done.add(pk)
        DONE.write_text(json.dumps(list(done)))

    process(chat_id, "Follback", targets, follow)


def story(cl: Client, chat_id: int):
    tray = cl.get_reels_tray_feed().get("tray", [])
    targets = [
        str(t["user"]["pk"])
        for t in tray
        if t.get("user") and t.get("latest_reel_media", 0) > (t.get("seen") or 0)
    ]

    def view(pk: str):
        stories = cl.user_stories(pk)
        if not stories:
            return

        now = int(time.time())
        reels = {
            f"{s.id}_{pk}": [f"{int(s.taken_at.timestamp())}_{now}"] for s in stories
        }
        data = {
            "container_module": "feed_timeline",
            "live_vods_skipped": {},
            "nuxes_skipped": {},
            "nuxes": {},
            "reels": reels,
            "live_vods": {},
            "reel_media_skipped": {},
        }
        result = cl.private_request(
            "/v2/media/seen/?reel=1&live_vod=0", cl.with_default_data(data)
        )
        logging.info("seen %s: %s", pk, result)
        cl.private_request(
            "/v2/media/seen/?reel=1&live_vod=0", cl.with_default_data(data)
        )
        status = cl.last_json.get("status")
        logging.info("seen %s: %s", pk, status)
        if status != "ok":
            raise RuntimeError(f"story tidak tercatat: {pk}")

    process(chat_id, "Story", targets, view)


def run_job(job, chat_id: int):
    global progress
    try:
        cl = new_client()
        cl.load_settings(SESSION)
        job(cl, chat_id)
    except BLOCKED as e:
        bot.send_message(chat_id, f"Berhenti: {type(e).__name__}. Cek Instagram.")
    except Exception as e:
        logging.exception("job")
        bot.send_message(chat_id, f"Berhenti karena error: {type(e).__name__}")
    finally:
        progress = ""
        busy.release()


def launch(message, job):
    if not SESSION.exists():
        bot.reply_to(message, "Belum login. Pakai /login.")
    elif not busy.acquire(blocking=False):
        bot.reply_to(message, "Masih ada proses berjalan. Cek /status atau /stop.")
    else:
        stop.clear()
        threading.Thread(
            target=run_job, args=(job, message.chat.id), daemon=True
        ).start()


@bot.message_handler(commands=["start", "help"], func=private)
def start_command(message):
    bot.reply_to(
        message,
        "Perintah:\n"
        "/login - kirim sessionid\n"
        "/follback - follow back semua\n"
        "/story - lihat semua story\n"
        "/status - cek progres\n"
        "/stop - hentikan proses\n"
        "/logout - hapus sesi",
    )


@bot.message_handler(commands=["follback"], func=private)
def follback_command(message):
    launch(message, follback)


@bot.message_handler(commands=["story"], func=private)
def story_command(message):
    launch(message, story)


@bot.message_handler(commands=["status"], func=private)
def status_command(message):
    bot.reply_to(
        message, progress or ("Menyiapkan..." if busy.locked() else "Tidak ada proses.")
    )


@bot.message_handler(commands=["stop"], func=private)
def stop_command(message):
    stop.set()
    bot.reply_to(message, "Menghentikan proses.")


@bot.message_handler(commands=["login"], func=private)
def login_command(message):
    msg = bot.reply_to(message, "Kirim sessionid. /batal untuk membatalkan.")
    bot.register_next_step_handler(msg, do_login)


def do_login(message):
    try:
        bot.delete_message(message.chat.id, message.message_id)
    except ApiTelegramException:
        pass

    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        bot.send_message(message.chat.id, "Login dibatalkan.")
        return

    stop.set()
    cl = new_client()
    try:
        cl.login_by_sessionid(text)
    except Exception as e:
        logging.warning("login gagal: %s", type(e).__name__)
        bot.send_message(message.chat.id, f"Login gagal: {type(e).__name__}")
        return

    cl.dump_settings(SESSION)
    SESSION.chmod(0o600)
    bot.send_message(message.chat.id, "Login berhasil.")


@bot.message_handler(commands=["logout"], func=private)
def logout_command(message):
    stop.set()
    SESSION.unlink(missing_ok=True)
    bot.reply_to(message, "Sesi dihapus.")


bot.infinity_polling()
