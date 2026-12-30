# bot.py
import html
import json
import logging
import os
import re
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import telebot
from dotenv import load_dotenv
from instagrapi import Client
from instagrapi.exceptions import (
    ChallengeRequired,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    UnknownError,
)
from playwright.sync_api import Page, sync_playwright
from telebot.apihelper import ApiTelegramException
from telebot.types import LinkPreviewOptions, ReplyParameters

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

DATA = Path("data")
PER_MINUTE = 10
RECENT = 50  # jumlah followers terbaru yang dicek /follbaru
# tiap browser makan RAM besar, batasi yang jalan bersamaan
BROWSERS = threading.Semaphore(2)
# opsional: pakai browser sendiri, hanya untuk ID Telegram pemilik bot
BROWSER_CDP = os.getenv("BROWSER_CDP", "")  # http://127.0.0.1:9222
OWNER_ID = os.getenv("OWNER_ID", "")
BLOCKED = (ChallengeRequired, FeedbackRequired, LoginRequired, PleaseWaitFewMinutes)
SARAN = {
    "ChallengeRequired": "Instagram minta verifikasi. Selesaikan di aplikasi Instagram.",
    "FeedbackRequired": "Aksi dibatasi Instagram. Istirahatkan akun 24-48 jam.",
    "LoginRequired": "Sesi sudah tidak berlaku. Silakan /login ulang.",
    "PleaseWaitFewMinutes": "Terlalu banyak permintaan. Tunggu dulu sebelum mencoba lagi.",
}

bot = telebot.TeleBot(os.environ["BOT_TOKEN"], num_threads=8)


class User:
    """Data dan status milik satu pengguna Telegram."""

    def __init__(self, uid: int):
        self.dir = DATA / str(uid)
        self.session = self.dir / "session.json"
        self.stop = threading.Event()
        self.busy = threading.Lock()
        self.job: dict[str, Any] | None = None  # progres proses yang sedang berjalan
        self.last: str | None = None  # ringkasan proses terakhir
        self.stop_msg: int | None = None  # pesan "Menghentikan proses..."
        self.status_id: int | None = None  # pesan "Melihat story"


users: dict[int, User] = {}
users_lock = threading.Lock()


def get_user(uid: int) -> User:
    with users_lock:
        return users.setdefault(uid, User(uid))


def private(message) -> bool:
    return message.chat.type == "private"


NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def link(username: str) -> str:
    """@username yang bisa diklik (dipakai dengan parse_mode HTML)."""
    name = html.escape(username)
    return f'<a href="https://instagram.com/{name}">@{name}</a>'


def send(
    chat_id: int,
    text: str,
    parse_mode: str | None = None,
    reply_to: int | None = None,
) -> int | None:
    """Kirim pesan tanpa menghentikan proses kalau Telegram error."""
    # allow_sending_without_reply: tetap terkirim walau pesan yang di-reply sudah hilang
    reply = (
        ReplyParameters(reply_to, allow_sending_without_reply=True)
        if reply_to
        else None
    )
    try:
        return bot.send_message(
            chat_id,
            text,
            parse_mode=parse_mode,
            reply_parameters=reply,
            link_preview_options=NO_PREVIEW,
        ).message_id
    except Exception:
        logging.warning("gagal kirim pesan ke %s", chat_id, exc_info=True)
        return None


def edit(chat_id: int, message_id: int, text: str) -> int | None:
    """Edit pesan. Kalau pesannya hilang, kirim baru. Kembalikan ID yang dipakai."""
    try:
        bot.edit_message_text(
            text,
            chat_id,
            message_id,
            parse_mode="HTML",
            link_preview_options=NO_PREVIEW,
        )
    except ApiTelegramException as e:
        error = e.description.lower()
        if "message is not modified" in error:
            return message_id
        if any(
            x in error
            for x in (
                "message to edit not found",
                "can't be edited",
                "message_id_invalid",
            )
        ):
            return send(chat_id, text, "HTML")
        logging.warning("gagal edit pesan di %s: %s", chat_id, error)
    except Exception:
        logging.warning("gagal edit pesan di %s", chat_id, exc_info=True)
    return message_id


def delete(chat_id: int, message_id: int | None):
    if message_id is None:
        return
    try:
        bot.delete_message(chat_id, message_id)
    except Exception:
        logging.warning("gagal hapus pesan di %s", chat_id, exc_info=True)


@contextmanager
def loading(chat_id: int, text: str = "⏳ Memproses..."):
    """Kirim pesan loading, lalu edit pesan itu menjadi hasilnya."""
    message_id = None
    try:
        message_id = bot.send_message(chat_id, text).message_id
    except Exception:
        logging.warning("gagal kirim pesan ke %s", chat_id, exc_info=True)

    def done(result: str, parse_mode: str | None = None):
        if message_id is not None:
            try:
                bot.edit_message_text(
                    result,
                    chat_id,
                    message_id,
                    parse_mode=parse_mode,
                    link_preview_options=NO_PREVIEW,
                )
                return
            except Exception:
                logging.warning("gagal edit pesan di %s", chat_id, exc_info=True)
        send(chat_id, result, parse_mode)

    try:
        yield done
    except Exception:
        done("❌ Gagal memproses.")
        raise


def new_client() -> Client:
    return Client(delay_range=[1, 3])


def load_client(user: User) -> Client:
    cl = new_client()
    cl.load_settings(user.session)
    return cl


@contextmanager
def browser_page(cl: Client, uid: str):
    """Tab browser yang sudah login ke akun Instagram pengguna."""
    with BROWSERS, sync_playwright() as p:
        if BROWSER_CDP and uid == OWNER_ID:
            context = p.chromium.connect_over_cdp(BROWSER_CDP).contexts[0]
            cookies = context.cookies("https://www.instagram.com")
            active = next(
                (c.get("value") for c in cookies if c.get("name") == "ds_user_id"), None
            )
            if active != str(cl.user_id):
                raise RuntimeError("akun di browser beda dengan akun di bot")
            page = context.new_page()
            try:
                page.bring_to_front()
                yield page
            finally:
                page.close()
            return

        # BROWSER_PATH kosong = Chromium bawaan Playwright
        browser = p.chromium.launch(
            executable_path=os.getenv("BROWSER_PATH") or None,
            headless=os.getenv("HEADLESS", "1") != "0",
        )
        try:
            context = browser.new_context(
                locale="en-US", viewport={"width": 1280, "height": 800}
            )
            context.add_cookies(
                [
                    {
                        "name": name,
                        "value": value,
                        "domain": ".instagram.com",
                        "path": "/",
                        "secure": True,
                    }
                    for name, value in (
                        ("sessionid", cl.sessionid),
                        ("ds_user_id", str(cl.user_id)),
                    )
                ]
            )
            yield context.new_page()
        finally:
            browser.close()


# media story ada di tengah layar; yang di samping (preload) dan foto profil diabaikan
STORY_LOADED = """() => {
    const x = innerWidth / 2, y = innerHeight / 2;
    const media = [...document.querySelectorAll('video, img')].filter(el => {
        const r = el.getBoundingClientRect();
        return r.height > 300 && r.left < x && r.right > x && r.top < y && r.bottom > y;
    });
    const video = media.find(el => el.tagName === 'VIDEO');
    if (video) return video.readyState >= 3 && video.currentTime > 0.3;
    return media.some(el => el.complete && el.naturalWidth > 0);
}"""


def wait_loaded(page: Page, stop: threading.Event, timeout: float = 20) -> bool:
    """Tunggu media story tampil. False kalau waktunya habis atau dihentikan."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not stop.is_set():
        try:
            if page.evaluate(STORY_LOADED):
                return True
        except Exception:
            pass  # halaman sedang berpindah
        page.wait_for_timeout(500)
    return False


def watch_story(
    page: Page, username: str, story_ids: list, stop: threading.Event, on_story
) -> bool:
    """Putar story satu akun. False kalau story-nya tidak terbuka."""
    seen = []

    def on_response(response):
        if "graphql" not in response.url and "seen" not in response.url:
            return
        try:
            if "xdt_mark_story_reel_seen" in response.text():
                seen.append(True)
        except Exception:
            pass

    path = f"/stories/{username}/"
    page.on("response", on_response)
    try:
        page.goto(f"https://www.instagram.com{path}", wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        if "/accounts/login" in page.url:
            raise LoginRequired()
        if "/challenge" in page.url:
            raise ChallengeRequired()
        if path not in page.url:
            return False

        button = page.get_by_role(
            "button", name=re.compile("View story|Lihat cerita", re.I)
        )
        if button.count():
            button.first.click()

        current = 0
        for _ in range(100):
            if stop.is_set() or path not in page.url:
                break
            # alamatnya /stories/<username>/<id story>/
            found = re.search(r"/stories/[^/]+/(\d+)", page.url)
            if found and found.group(1) in story_ids:
                number = story_ids.index(found.group(1)) + 1
            else:
                # story pertama sering belum punya id di alamat
                number = current or 1
            if number != current:
                current = number
                on_story(number, len(story_ids))
            if not wait_loaded(page, stop) and not stop.is_set():
                logging.warning("story %s/%s belum termuat", username, number)
            # beri waktu tayang setelah termuat
            page.wait_for_timeout(2000)
            if stop.is_set() or path not in page.url:
                break
            page.keyboard.press("ArrowRight")
            # tunggu alamat berubah sebelum dibaca lagi
            page.wait_for_timeout(1000)
        # beri waktu request seen terakhir terkirim
        page.wait_for_timeout(3000)
    finally:
        page.remove_listener("response", on_response)

    if not seen and not stop.is_set():
        raise RuntimeError(f"browser tidak mengirim seen untuk {username}")
    return True


def duration(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} jam {minutes} menit"
    if minutes:
        return f"{minutes} menit {seconds} detik"
    return f"{seconds} detik"


def report(job: dict) -> str:
    total, number = job["total"], job["number"]
    percent = number * 100 // total if total else 100
    filled = percent // 10
    lines = [
        f"📊 {job['name']}",
        f"{'█' * filled}{'░' * (10 - filled)} {percent}% ({number}/{total})",
        f"✅ Berhasil: {job['success']}",
        f"⏭ Dilewati: {job['skipped']}",
        f"❌ Gagal: {job['failed']}",
        f"⏱ Berjalan: {duration(time.monotonic() - job['start'])}",
    ]
    if number < total:
        sisa = (total - number) * 60 / PER_MINUTE
        lines.append(f"⏳ Perkiraan sisa: {duration(sisa)}")
    if job["current"]:
        lines.append(f"👤 Terakhir: {link(job['current'])}")
    return "\n".join(lines)


def process(user: User, chat_id: int, name: str, items: list, action):
    """Jalankan action untuk tiap (pk, username), PER_MINUTE item per menit.

    action mengembalikan False kalau item dilewati.
    """
    total, failed_in_row = len(items), 0
    job = user.job = {
        "name": name,
        "total": total,
        "number": 0,
        "success": 0,
        "skipped": 0,
        "failed": 0,
        "current": "",
        "start": time.monotonic(),
    }
    if not total:
        send(chat_id, f"{name}: tidak ada akun yang perlu diproses. 👍")
        return

    send(
        chat_id,
        f"▶️ {name} dimulai\n"
        f"Target: {total} akun\n"
        f"Kecepatan: {PER_MINUTE} akun/menit\n"
        f"Perkiraan selesai: {duration(total * 60 / PER_MINUTE)}\n\n"
        "/status untuk cek, /stop untuk berhenti.",
    )

    result = "selesai"
    try:
        for number, (pk, username) in enumerate(items, 1):
            if user.stop.is_set():
                result = "dihentikan"
                break
            started = time.monotonic()

            try:
                if action(pk) is False:
                    job["skipped"] += 1
                else:
                    job["success"] += 1
                failed_in_row = 0
            except BLOCKED:
                result = "diblokir Instagram"
                raise
            except Exception:
                logging.exception("%s gagal untuk %s", name, username)
                job["failed"] += 1
                failed_in_row += 1

            job["number"] = number
            job["current"] = username
            if failed_in_row == 3:
                result = "dihentikan karena gagal 3 kali berturut-turut"
                break
            if number % PER_MINUTE == 0 and number < total:
                send(chat_id, report(job), "HTML", reply_to=user.status_id)
            if number < total:
                user.stop.wait(max(0, 60 / PER_MINUTE - (time.monotonic() - started)))
        # /stop saat akun terakhir tetap dilaporkan "dihentikan"
        if user.stop.is_set() and result == "selesai":
            result = "dihentikan"
    finally:
        user.last = f"Proses terakhir: {result}\n{report(job)}"
        send(
            chat_id,
            f"🏁 {name} {result}\n\n{report(job)}",
            "HTML",
            reply_to=user.status_id,
        )
    return result


def show_status(user: User, chat_id: int, text: str):
    """Kirim pesan status, lalu edit pesan yang sama pada panggilan berikutnya."""
    if user.status_id is None:
        user.status_id = send(chat_id, text, "HTML")
    else:
        user.status_id = edit(chat_id, user.status_id, text)


def pending_requests(cl: Client, ids: list) -> set:
    """ID yang sudah di-follow atau permintaan follow-nya masih menunggu."""
    found = set()
    try:
        for i in range(0, len(ids), 100):
            # baca respons mentah: model instagrapi gagal kalau ada field yang tidak dikirim
            result = cast(
                dict[str, Any],
                cl.private_request(
                    "friendships/show_many/",
                    data={"user_ids": ",".join(ids[i : i + 100]), "_uuid": cl.uuid},
                    with_signature=False,
                ),
            )
            for pk, status in result.get("friendship_statuses", {}).items():
                if status.get("following") or status.get("outgoing_request"):
                    found.add(str(pk))
    except BLOCKED:
        raise
    except Exception:
        # kalau gagal, tiap akun tetap dicek saat di-follow
        logging.warning("gagal cek status follow", exc_info=True)
    logging.info("cek status: %s akun, %s sudah diikuti/diminta", len(ids), len(found))
    return found


# akun dengan kata ini di nama/username tidak di-follback
EXCLUDE_WORDS = ("lrp",)
# nama file foto profil bawaan Instagram (tanpa foto)
DEFAULT_AVATAR = "44884218_345707102882519_2446069589734326272"


def excluded(u) -> bool:
    """True kalau akun berisi kata terlarang atau tidak punya foto profil."""
    # NFKC: huruf bergaya seperti 𝐋𝐑𝐏 ikut terbaca sebagai lrp
    names = unicodedata.normalize("NFKC", f"{u.username} {u.full_name}").lower()
    if any(word in names for word in EXCLUDE_WORDS):
        return True
    return bool(u.has_anonymous_profile_picture) or (
        DEFAULT_AVATAR in str(u.profile_pic_url or "")
    )


def follback(user: User, cl: Client, chat_id: int, recent: bool = False):
    # disimpan per akun Instagram, jadi ganti akun tidak tercampur
    done_file = user.dir / f"done_{cl.user_id}.json"
    done = set(json.loads(done_file.read_text())) if done_file.exists() else set()

    # akun yang ditahan dialog peringatan Instagram, tidak dicoba lagi
    held_file = user.dir / f"held_{cl.user_id}.json"
    held = set(json.loads(held_file.read_text())) if held_file.exists() else set()
    held_names = []
    held_in_row = 0

    first = (
        f"⏳ Mengambil {RECENT} followers terbaru..."
        if recent
        else "⏳ [1/3] Mengambil followers..."
    )
    with loading(chat_id, first) as done_msg:
        if recent:
            latest = cl.user_followers_v1(
                str(cl.user_id), amount=RECENT, order="date_followed_latest"
            )
            followers = {u.pk: u for u in latest}
            following = {}  # tidak diambil, cukup dicek lewat pending_requests
        else:
            followers = cl.user_followers(str(cl.user_id), use_cache=False, amount=0)
            done_msg(f"✅ Followers: {len(followers)}\n⏳ [2/3] Mengambil following...")
            following = cl.user_following(str(cl.user_id), use_cache=False, amount=0)
            done_msg(
                f"✅ Followers: {len(followers)}\n"
                f"✅ Following: {len(following)}\n"
                "⏳ [3/3] Menyaring akun..."
            )
        targets = [
            (pk, u.username or pk)
            for pk, u in followers.items()
            if pk not in following and pk not in done and pk not in held
        ]
        skipped_ids = {pk for pk, _ in targets if excluded(followers[pk])}
        targets = [t for t in targets if t[0] not in skipped_ids]
        pending = pending_requests(cl, [pk for pk, _ in targets])
        targets = [t for t in targets if t[0] not in pending]
        done_msg(
            f"Followers dicek: {len(followers)}\n"
            + ("" if recent else f"Following: {len(following)}\n")
            + f"Sudah diminta/diikuti: {len(pending)}\n"
            f"Dikecualikan (lrp/tanpa foto): {len(skipped_ids)}\n"
            f"Belum di-follback: {len(targets)}"
        )

    usernames = dict(targets)
    user.status_id = None  # dikirim setelah "Follback dimulai"

    def follow(pk: str):
        job = user.job
        account = f"Akun {job['number'] + 1}/{job['total']}" if job else ""
        name = link(usernames[pk])
        show_status(user, chat_id, f"⏳ Mem-follow {name}\n{account}")
        nonlocal held_in_row
        try:
            followed = cl.user_follow(pk)
        except UnknownError as e:
            if "growth_friction_dialog" not in str(e):
                raise
            held.add(pk)
            held_file.write_text(json.dumps(list(held)))
            held_names.append(usernames[pk])
            held_in_row += 1
            if held_in_row >= 3:
                # beruntun: anggap akun dibatasi, hentikan proses
                raise FeedbackRequired("growth_friction_dialog")
            show_status(user, chat_id, f"⚠️ Ditahan Instagram {name}\n{account}")
            return False
        held_in_row = 0
        if not followed:
            # False juga berarti sudah di-follow atau permintaannya masih menunggu
            status = cl.user_friendship_v1(pk)
            if not status or not (status.following or status.outgoing_request):
                raise RuntimeError(f"follow ditolak: {pk}")
        done.add(pk)
        done_file.write_text(json.dumps(list(done)))
        result = "✅ Berhasil follow" if followed else "⏭ Dilewati"
        show_status(user, chat_id, f"{result} {name}\n{account}")
        return followed  # False = dihitung "Dilewati"

    try:
        result = process(user, chat_id, "Follback", targets, follow)
        if targets:
            show_status(
                user,
                chat_id,
                f"🏁 Follback {result}\nJika ada yang belum di follback, silahkan jalankan ulang perintah /follbaru.",
            )
    finally:
        if held_names:
            names = "\n".join(link(n) for n in held_names[:20])
            send(
                chat_id,
                f"⚠️ {len(held_names)} akun ditahan Instagram. "
                f"Cek manual di aplikasi:\n{names}",
                "HTML",
            )


def follback_new(user: User, cl: Client, chat_id: int):
    follback(user, cl, chat_id, recent=True)


def unseen_stories(cl: Client) -> list:
    """Daftar (pk, username) yang story-nya belum dilihat."""
    tray = cl.get_reels_tray_feed().get("tray", [])
    targets = [
        (str(t["user"]["pk"]), t["user"].get("username", "?"))
        for t in tray
        if t.get("user") and t.get("latest_reel_media", 0) > (t.get("seen") or 0)
    ]
    logging.info("tray: %s akun, %s belum dilihat", len(tray), len(targets))
    return targets


def story(user: User, cl: Client, chat_id: int):
    with loading(chat_id, "⏳ Memproses... mengambil daftar story.") as done_msg:
        targets = unseen_stories(cl)
        done_msg(f"Ditemukan {len(targets)} akun dengan story baru.")

    if not targets:
        return

    prep_id = send(chat_id, "👀 Menyiapkan browser...")
    user.status_id = None  # dikirim setelah "Lihat story dimulai", lalu terus diedit

    def show(text: str):
        nonlocal prep_id
        delete(chat_id, prep_id)
        prep_id = None
        show_status(user, chat_id, text)

    processed = set()
    with browser_page(cl, user.dir.name) as page:
        # Instagram hanya memberi sebagian daftar, jadi ambil ulang (maks 10 kali)
        for _ in range(10):
            usernames = dict(targets)

            def view(pk: str):
                username = usernames[pk]
                stories = sorted(cl.user_stories(pk), key=lambda x: x.taken_at)
                if not stories:
                    return False

                job = user.job
                account = f"\nAkun {job['number'] + 1}/{job['total']}" if job else ""

                def on_story(number: int, total: int):
                    show(
                        f"👀 Melihat story {link(username)}\n"
                        f"Story {number}/{total}{account}"
                    )

                show(
                    f"⏳ Membuka story {link(username)}\n"
                    f"{len(stories)} story{account}"
                )
                ids = [str(x.pk) for x in stories]
                return watch_story(page, username, ids, user.stop, on_story)

            result = process(user, chat_id, "Lihat story", targets, view)
            processed.update(usernames)
            if result != "selesai" or user.stop.wait(10):
                break
            targets = [t for t in unseen_stories(cl) if t[0] not in processed]
            if not targets:
                break
            send(chat_id, f"Masih ada {len(targets)} akun lagi, lanjut...")
            # pesan status baru muncul di bawah "dimulai" berikutnya
            delete(chat_id, user.status_id)
            user.status_id = None

    if user.stop.is_set():
        show("⏹ Berhenti melihat story.")
        return
    show("🏁 Selesai melihat story.")

    # "ok" hanya berarti request diterima, jadi cek ulang daftar story
    with loading(chat_id, "⏳ Memproses... mengecek hasil di Instagram.") as done_msg:
        time.sleep(10)
        unseen = [
            t["user"].get("username", "?")
            for t in cl.get_reels_tray_feed().get("tray", [])
            if t.get("user")
            and str(t["user"]["pk"]) in processed
            and t.get("latest_reel_media", 0) > (t.get("seen") or 0)
        ]
        if unseen:
            names = ", ".join(link(n) for n in unseen[:20])
            done_msg(
                f"⚠️ {len(unseen)} akun masih belum tercatat dilihat:\n{names}",
                "HTML",
            )
        else:
            done_msg(
                "✅ Tidak ada akun yang diproses yang masih tercatat belum dilihat."
            )


def run_job(job_func, user: User, chat_id: int):
    try:
        job_func(user, load_client(user), chat_id)
    except BLOCKED as e:
        kind = type(e).__name__
        send(chat_id, f"⚠️ Berhenti: {kind}\n{SARAN.get(kind, 'Cek Instagram.')}")
    except Exception as e:
        logging.exception("job")
        send(chat_id, f"⚠️ Berhenti karena error: {type(e).__name__}")
    finally:
        # dihapus setelah pesan "... dihentikan" terkirim
        delete(chat_id, user.stop_msg)
        user.stop_msg = None
        user.status_id = None
        user.job = None
        user.busy.release()


def launch(message, job_func):
    user = get_user(message.from_user.id)
    if not user.session.exists():
        bot.reply_to(message, "Belum login. Pakai /login.")
    elif not user.busy.acquire(blocking=False):
        bot.reply_to(message, "Masih ada proses berjalan. Cek /status atau /stop.")
    else:
        user.stop.clear()
        threading.Thread(
            target=run_job, args=(job_func, user, message.chat.id), daemon=True
        ).start()


@bot.message_handler(commands=["start", "help"], func=private)
def start_command(message):
    bot.reply_to(
        message,
        f"Halo {message.from_user.first_name}! 👋\n\n"
        "/login - masuk pakai sessionid\n"
        "/akun - info akun Instagram\n"
        "/follback - follow back semua followers\n"
        "/follbaru - follow back followers terbaru saja\n"
        "/story - lihat semua story baru\n"
        "/status - cek progres\n"
        "/stop - hentikan proses\n"
        "/logout - hapus sesi\n\n"
        f"Kecepatan proses: {PER_MINUTE} akun/menit.\n"
        "⚠️ Otomatisasi melanggar aturan Instagram, akun bisa dibatasi "
        "atau diblokir.\n",
    )


@bot.message_handler(commands=["akun"], func=private)
def account_command(message):
    user = get_user(message.from_user.id)
    if not user.session.exists():
        bot.reply_to(message, "Belum login. Pakai /login.")
        return
    if not user.busy.acquire(blocking=False):
        bot.reply_to(message, "Masih ada proses berjalan. Cek /status.")
        return
    try:
        with loading(message.chat.id) as done:
            try:
                cl = load_client(user)
                info = cl.user_info_v1(str(cl.user_id))
                done(
                    f"👤 {link(info.username or '')}\n"
                    f"Nama: {html.escape(info.full_name or '-')}\n"
                    f"Followers: {info.follower_count}\n"
                    f"Following: {info.following_count}\n"
                    f"Postingan: {info.media_count}",
                    "HTML",
                )
            except Exception as e:
                kind = type(e).__name__
                done(f"Gagal ambil info: {kind}\n{SARAN.get(kind, '')}")
    finally:
        user.busy.release()


@bot.message_handler(commands=["follback"], func=private)
def follback_command(message):
    launch(message, follback)


@bot.message_handler(commands=["follbaru"], func=private)
def follback_new_command(message):
    launch(message, follback_new)


@bot.message_handler(commands=["story"], func=private)
def story_command(message):
    launch(message, story)


@bot.message_handler(commands=["status"], func=private)
def status_command(message):
    user = get_user(message.from_user.id)
    job = user.job
    if job:
        text = report(job)
    elif user.busy.locked():
        text = "Menyiapkan..."
    else:
        text = user.last or "Tidak ada proses."
    bot.reply_to(message, text, parse_mode="HTML", link_preview_options=NO_PREVIEW)


@bot.message_handler(commands=["stop"], func=private)
def stop_command(message):
    user = get_user(message.from_user.id)
    if not user.busy.locked():
        bot.reply_to(message, "Tidak ada proses yang berjalan.")
        return
    if not user.stop.is_set():
        # kirim dulu dan simpan ID-nya, baru hentikan
        user.stop_msg = send(message.chat.id, "⏹ Menghentikan proses...")
        user.stop.set()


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

    user = get_user(message.from_user.id)
    user.stop.set()
    with loading(message.chat.id, "⏳ Sedang login...") as done:
        cl = new_client()
        try:
            cl.login_by_sessionid(text)
        except Exception as e:
            kind = type(e).__name__
            logging.warning("login gagal: %s", kind)
            done(f"Login gagal: {kind}\n{SARAN.get(kind, '')}")
            return

        user.dir.mkdir(parents=True, exist_ok=True)
        cl.dump_settings(user.session)
        user.session.chmod(0o600)
        done(
            f"✅ Login berhasil sebagai {link(cl.username or '')}.\nCek /akun.", "HTML"
        )


@bot.message_handler(commands=["logout"], func=private)
def logout_command(message):
    user = get_user(message.from_user.id)
    user.stop.set()
    user.session.unlink(missing_ok=True)
    bot.reply_to(message, "Sesi dihapus.")


DATA.mkdir(mode=0o700, exist_ok=True)
bot.infinity_polling()
