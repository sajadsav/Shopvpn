# -*- coding: utf-8 -*-
"""آپدیت پروژه از طریق خود بات تلگرام.

جریان کار:
  ۱. بات هر چند ساعت (پیش‌فرض ۶) آخرین commit شاخه‌ی GitHub را می‌خواند؛ اگر با commit
     نصب‌شده فرق داشت، به مالک و مدیران کامل پیام می‌دهد (با دکمه‌ی «آپدیت الان»).
     تغییر ``VERSION`` برای انتشار آپدیت لازم نیست.
  ۳. با تأیید مدیر، ``update_runner.sh`` جدا از پروسه‌ی بات (با systemd-run) اجرا می‌شود:
     بکاپ دیتابیس و کد ← دریافت کد جدید ← نصب پکیج‌ها ← بررسی نحو ← ری‌استارت سرویس‌ها
     ← بررسی سلامت. اگر هر مرحله خراب شود، خودکار به نسخه‌ی قبل برمی‌گردد.
  ۴. بات بعد از بالا آمدن نتیجه را به همان مدیر اعلام می‌کند.

هیچ داده‌ای به سمت توسعه‌دهنده ارسال نمی‌شود؛ فقط چند فایل متنی از GitHub خوانده می‌شود.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time

from config import BASE_DIR

logger = logging.getLogger(__name__)

REPO_OWNER = os.getenv("SHOPVPN_UPDATE_OWNER", "sajadsav")
REPO_NAME = os.getenv("SHOPVPN_UPDATE_REPO", "Shopvpn")
REPO_BRANCH = os.getenv("SHOPVPN_UPDATE_BRANCH", "main")
COMMIT_FILE = os.path.join(BASE_DIR, ".shopvpn_commit")

STATE_FILE = os.path.join(BASE_DIR, "update_state.json")
RESULT_FILE = os.path.join(BASE_DIR, "update_result.txt")
RUNNER = os.path.join(BASE_DIR, "update_runner.sh")
BACKUP_DIR = os.path.join(BASE_DIR, "backups")

# کلیدهای تنظیمات (جدول settings)
K_NOTIFY = "update_notify_enabled"          # "1"/"0" — اعلان خودکار نسخه‌ی جدید
K_NOTIFIED = "update_notified_version"      # آخرین نسخه‌ای که برایش اعلان رفته
K_NOTIFIED_AT = "update_notified_at"        # زمان آخرین اعلان (epoch)
K_LATEST = "update_latest_info"             # JSON آخرین اطلاعات دریافتی
K_LAST_CHECK = "update_last_check"          # epoch آخرین بررسی موفق
K_INTERVAL = "update_check_hours"           # فاصله‌ی بررسی (ساعت)

DEFAULT_INTERVAL_HOURS = 6
CRITICAL_REMIND_HOURS = 12

_RUN_LOCK = asyncio.Lock()


# ---------------------------------------------------------------------------
# شناسه‌ی کد
# ---------------------------------------------------------------------------
def current_commit() -> str:
    """Installed source revision; archive installs use the marker written by update_runner.sh."""
    try:
        with open(COMMIT_FILE, encoding="utf-8") as fh:
            marker = fh.read().strip()
        if re.fullmatch(r"[0-9a-f]{40}", marker):
            return marker
    except OSError:
        pass
    try:
        result = subprocess.run(
            ["git", "-C", BASE_DIR, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        commit = (result.stdout or "").strip().lower()
        return commit if result.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", commit) else ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# دریافت اطلاعات آخرین commit از GitHub
# ---------------------------------------------------------------------------
def commit_url(commit: str) -> str:
    return f"https://github.com/{REPO_OWNER}/{REPO_NAME}/commit/{commit}"


async def fetch_latest():
    """Latest commit metadata from GitHub, or None when GitHub is unreachable."""
    import aiohttp
    url = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/commits/{REPO_BRANCH}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ShopVPN-Updater"}
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    logger.warning("GitHub commit check returned HTTP %s", resp.status)
                    return None
                data = await resp.json(content_type=None)
    except Exception:
        logger.exception("گرفتن آخرین commit از GitHub ناموفق بود.")
        return None

    commit = str(data.get("sha") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    message = str((data.get("commit") or {}).get("message") or "").strip()
    notes = [line.strip()[:300] for line in message.splitlines() if line.strip()][:5]
    return {
        "commit": commit,
        "latest": commit[:12],
        "critical": message.lower().startswith("[critical]"),
        "notes": notes,
        "url": commit_url(commit),
    }


def _load_cached(db) -> dict:
    try:
        return json.loads(db.get_setting(K_LATEST, "") or "{}")
    except ValueError:
        return {}


async def check(db, force: bool = False) -> dict:
    """Compare installed source commit with the latest commit on the configured GitHub branch."""
    cur = await asyncio.to_thread(current_commit)
    cached = await asyncio.to_thread(_load_cached, db)
    checked = False
    if force or not cached.get("commit"):
        fetched = await fetch_latest()
        if fetched:
            cached = fetched
            checked = True
            await asyncio.to_thread(db.set_setting, K_LATEST, json.dumps(fetched, ensure_ascii=False))
            await asyncio.to_thread(db.set_setting, K_LAST_CHECK, str(int(time.time())))
    latest_commit = str(cached.get("commit", "") or "") if cached else ""
    return {
        "current": cur[:12] if cur else "نامشخص",
        "latest": latest_commit[:12],
        "commit": latest_commit,
        "available": bool(latest_commit) and (not cur or latest_commit != cur),
        "critical": bool(cached.get("critical")) if cached else False,
        "notes": cached.get("notes", []) if cached else [],
        "url": (cached.get("url") or commit_url(latest_commit)) if latest_commit else "",
        "checked": checked,
    }


# ---------------------------------------------------------------------------
# اعلان به مدیران
# ---------------------------------------------------------------------------
def senior_admin_ids(db) -> list:
    ids = []
    try:
        for row in db.list_admins_with_roles():
            if row["role"] in ("owner", "admin"):
                ids.append(int(row["telegram_id"]))
    except Exception:
        logger.exception("خواندن لیست ادمین‌ها برای اعلان آپدیت ناموفق بود.")
    return list(dict.fromkeys(ids))


def format_notes(notes: list) -> str:
    import html
    return "\n".join(f"• {html.escape(n)}" for n in notes) if notes else ""


def build_notice(info: dict) -> str:
    head = "🚨 آپدیت مهم" if info["critical"] else "🆕 کد جدیدی در GitHub موجود است"
    lines = [head, "", f"commit نصب‌شده: {info['current']}", f"آخرین commit: {info['latest']}"]
    notes = format_notes(info["notes"])
    if notes:
        lines += ["", "تغییرات:", notes]
    if info.get("url"):
        lines += ["", f"🔗 جزئیات کامل: {info['url']}"]
    lines += ["", "قبل از آپدیت خودکار از دیتابیس و کد بکاپ گرفته می‌شود و اگر مشکلی پیش بیاید به نسخه‌ی قبل برمی‌گردد. "
                  "ربات حدود ۳۰ ثانیه آفلاین می‌شود."]
    return "\n".join(lines)


async def notify_admins(bot, db, info: dict) -> int:
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    link_row = [[InlineKeyboardButton(text="📄 مشاهده‌ی commit", url=info["url"])]] if info.get("url") else []
    markup = InlineKeyboardMarkup(inline_keyboard=[
        *link_row,
        [InlineKeyboardButton(text="🔄 آپدیت الان", callback_data="adm_update_ask")],
        [InlineKeyboardButton(text="🔕 بعداً", callback_data="adm_update_later"),
         InlineKeyboardButton(text="⚙️ تنظیمات آپدیت", callback_data="adm_update")],
    ])
    sent = 0
    text = build_notice(info)
    for admin_id in senior_admin_ids(db):
        try:
            await bot.send_message(admin_id, text, reply_markup=markup)
            sent += 1
        except Exception:
            logger.debug("ارسال اعلان آپدیت به %s ناموفق بود.", admin_id, exc_info=True)
    return sent


async def check_loop(bot, db):
    """حلقه‌ی پس‌زمینه — فقط روی بات اصلی اجرا می‌شود."""
    await asyncio.sleep(120)
    while True:
        try:
            if str(await asyncio.to_thread(db.get_setting, K_NOTIFY, "1")) != "0":
                info = await check(db, force=True)
                if info["available"]:
                    notified = await asyncio.to_thread(db.get_setting, K_NOTIFIED, "")
                    last_at = float(await asyncio.to_thread(db.get_setting, K_NOTIFIED_AT, "0") or 0)
                    first_time = notified != info["commit"]
                    remind = info["critical"] and time.time() - last_at >= CRITICAL_REMIND_HOURS * 3600
                    if first_time or remind:
                        if await notify_admins(bot, db, info):
                            await asyncio.to_thread(db.set_setting, K_NOTIFIED, info["commit"])
                            await asyncio.to_thread(db.set_setting, K_NOTIFIED_AT, str(int(time.time())))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("بررسی خودکار commit جدید ناموفق بود.")
        try:
            hours = max(1, min(168, int(await asyncio.to_thread(db.get_setting, K_INTERVAL, str(DEFAULT_INTERVAL_HOURS)) or DEFAULT_INTERVAL_HOURS)))
        except (TypeError, ValueError):
            hours = DEFAULT_INTERVAL_HOURS
        await asyncio.sleep(hours * 3600)


# ---------------------------------------------------------------------------
# اجرای آپدیت
# ---------------------------------------------------------------------------
def detect_service_name() -> str:
    """نام سرویس systemd که همین پروسه داخلش اجرا می‌شود (None اگر با systemd اجرا نشده)."""
    env = os.getenv("SHOPVPN_SERVICE_NAME", "").strip()
    if env:
        return env
    try:
        with open("/proc/self/cgroup", encoding="utf-8") as fh:
            for line in fh:
                m = re.search(r"/([A-Za-z0-9_.@-]+)\.service(?:/|$)", line.strip())
                if m:
                    return m.group(1)
    except OSError:
        pass
    return ""


def list_snapshots() -> list:
    try:
        names = sorted(n for n in os.listdir(BACKUP_DIR) if n.startswith("code_before_update_") and n.endswith(".tar.gz"))
    except OSError:
        return []
    return [os.path.join(BACKUP_DIR, n) for n in names]


def _can_run() -> str:
    """رشته‌ی خالی یعنی مشکلی نیست؛ وگرنه دلیل (فارسی)."""
    if os.name != "posix":
        return "آپدیت از داخل بات فقط روی سرور لینوکسی پشتیبانی می‌شود."
    if not os.path.isfile(RUNNER):
        return "فایل update_runner.sh کنار پروژه پیدا نشد."
    if not detect_service_name():
        return "بات با systemd اجرا نشده؛ آپدیت را از «bash manage.sh» انجام بده."
    if os.geteuid() != 0:
        if not shutil.which("sudo"):
            return "دسترسی sudo در دسترس نیست؛ آپدیت را از «bash manage.sh» انجام بده."
        try:
            ok = subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=10).returncode == 0
        except Exception:
            ok = False
        if not ok:
            return "کاربر سرویس sudo بدون رمز ندارد؛ آپدیت را از «bash manage.sh» انجام بده."
    return ""


def _spawn_runner(mode: str, target_commit: str = "") -> str:
    """runner را جدا از cgroup بات اجرا می‌کند؛ رشته‌ی خالی = موفق، وگرنه متن خطا."""
    service = detect_service_name()
    env = {
        "INSTALL_DIR": BASE_DIR, "SERVICE_NAME": service,
        "REPO_OWNER": REPO_OWNER, "REPO_NAME": REPO_NAME, "REPO_BRANCH": REPO_BRANCH,
        "REPO_COMMIT": target_commit,
    }
    import pwd
    me = pwd.getpwuid(os.getuid())
    unit = f"{service}-updater-{int(time.time())}"
    if shutil.which("systemd-run"):
        cmd = [] if os.geteuid() == 0 else ["sudo", "-n"]
        cmd += ["systemd-run", "--unit", unit, "--collect", "--quiet",
                "-p", f"WorkingDirectory={BASE_DIR}"]
        if os.geteuid() != 0:
            cmd += ["--uid", me.pw_name, "--gid", str(me.pw_gid)]
        for k, v in env.items():
            cmd += [f"--setenv={k}={v}"]
        cmd += ["--setenv=UPDATE_DETACHED=1", "bash", RUNNER, mode]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if res.returncode == 0:
                return ""
            logger.warning("systemd-run ناموفق بود: %s", (res.stderr or res.stdout).strip()[:300])
        except Exception:
            logger.exception("اجرای systemd-run ناموفق بود.")
    # جایگزین: پروسه‌ی جداشده؛ ممکن است هنگام ری‌استارت سرویس کشته شود، ولی runner
    # سرویس بات را آخرین مرحله ری‌استارت می‌کند پس کار اصلی قبل از آن تمام شده است.
    try:
        subprocess.Popen(["setsid", "bash", RUNNER, mode], cwd=BASE_DIR, env={**os.environ, **env},
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return ""
    except Exception as exc:
        return f"اجرای آپدیت شروع نشد: {exc}"


async def start(mode: str, initiator_id: int, chat_id: int, message_id: int, target_commit: str = "") -> str:
    """mode: update | rollback. رشته‌ی خالی = شروع شد؛ وگرنه دلیل خطا."""
    if _RUN_LOCK.locked():
        return "یک آپدیت هم‌اکنون در حال اجراست."
    async with _RUN_LOCK:
        problem = await asyncio.to_thread(_can_run)
        if problem:
            return problem
        if mode == "rollback" and not list_snapshots():
            return "نسخه‌ی پشتیبانی برای برگشت پیدا نشد."
        try:
            os.remove(RESULT_FILE)
        except OSError:
            pass
        state = {"mode": mode, "initiator": initiator_id, "chat_id": chat_id, "message_id": message_id,
                 "from": (await asyncio.to_thread(current_commit))[:12], "to": target_commit[:12],
                 "started": int(time.time())}
        with open(STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        err = await asyncio.to_thread(_spawn_runner, mode, target_commit)
        if err:
            try:
                os.remove(STATE_FILE)
            except OSError:
                pass
        return err


def _read_result() -> dict:
    out = {}
    try:
        with open(RESULT_FILE, encoding="utf-8") as fh:
            for line in fh:
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


async def announce_result(bot, db):
    """بعد از بالا آمدن بات: نتیجه‌ی آپدیت/برگشت قبلی را به مدیری که شروع کرده اعلام می‌کند."""
    await asyncio.sleep(6)
    if not os.path.isfile(STATE_FILE):
        return
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    result = _read_result()
    # اگر runner هنوز کارش تمام نشده (نتیجه‌ای ننوشته) و کمتر از ۱۰ دقیقه گذشته، منتظر می‌مانیم
    for _ in range(60):
        if result.get("status"):
            break
        if time.time() - int(state.get("started", 0) or 0) > 600:
            break
        await asyncio.sleep(5)
        result = _read_result()
    status = result.get("status", "")
    now = (await asyncio.to_thread(current_commit))[:12] or "نامشخص"
    if status == "ok":
        text = f"✅ آخرین کد با موفقیت دریافت شد.\ncommit: {state.get('from', '?')} ← {now}"
    elif status == "rollback_ok":
        text = f"↩️ برگشت کد به بکاپ قبلی انجام شد.\ncommit فعلی: {now}"
    elif status == "rolled_back":
        text = ("⚠️ دریافت کد ناموفق بود و خودکار به بکاپ قبلی برگشتیم؛ ربات روی commit "
                f"{now} سالم کار می‌کند.\nدلیل: {result.get('reason', 'نامشخص')}\n"
                "جزئیات: logs/update.log روی سرور.")
    elif status == "failed":
        text = f"❌ آپدیت ناموفق بود.\nدلیل: {result.get('reason', 'نامشخص')}\nجزئیات: logs/update.log روی سرور."
    else:
        text = "ℹ️ نتیجه‌ی آپدیت قبلی مشخص نشد. لطفاً logs/update.log را روی سرور بررسی کن."
    targets = [state.get("chat_id")] if state.get("chat_id") else []
    for admin_id in senior_admin_ids(db) if not targets else []:
        targets.append(admin_id)
    for chat in targets:
        try:
            await bot.send_message(chat, text)
        except Exception:
            logger.debug("اعلام نتیجه‌ی آپدیت ناموفق بود.", exc_info=True)
    for path in (STATE_FILE, RESULT_FILE):
        try:
            os.remove(path)
        except OSError:
            pass
