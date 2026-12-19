# -*- coding: utf-8 -*-
"""دروازه‌ی اختیاری تأیید ثبت‌نام کاربران جدید توسط ادمین."""

import asyncio
import html
import logging

from aiogram import BaseMiddleware, F, Router
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, TelegramObject,
)

logger = logging.getLogger(__name__)
SETTING = "registration_approval_enabled"


def _request_keyboard(user_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ قبول", callback_data=f"regreq:approve:{user_id}"),
        InlineKeyboardButton(text="❌ رد", callback_data=f"regreq:reject:{user_id}"),
    ]])


async def notify_admins(bot, db, user_id: int):
    row = await asyncio.to_thread(db.get_user, user_id)
    name = html.escape((row["first_name"] if row else "") or "—")
    username = (row["username"] if row else "") or ""
    handle = f" (@{html.escape(username)})" if username else ""
    text = f"📝 درخواست ثبت‌نام جدید\n\n👤 {name}{handle}\n🆔 <code>{user_id}</code>"
    for admin_id in await asyncio.to_thread(db.list_admins):
        try:
            await bot.send_message(admin_id, text, reply_markup=_request_keyboard(user_id))
        except Exception:
            logger.debug("ارسال درخواست ثبت‌نام به ادمین %s ناموفق بود.", admin_id, exc_info=True)


def user_status_text(status: str) -> str:
    if status == "approved":
        return "✅ ثبت‌نام شما تأیید شده است. حالا /start را بزنید تا وارد ربات شوید."
    if status == "rejected":
        return "❌ درخواست ثبت‌نام شما رد شده است. برای پیگیری با پشتیبانی تماس بگیرید."
    return "⏳ درخواست ثبت‌نام شما برای ادمین ارسال شده است. بعد از تأیید، دوباره /start را بزنید."


class RegistrationApprovalMiddleware(BaseMiddleware):
    def __init__(self, db):
        super().__init__()
        self.db = db

    async def __call__(self, handler, event: TelegramObject, data: dict):
        user = data.get("event_from_user")
        if not user or self.db.is_admin(user.id):
            return await handler(event, data)
        if await asyncio.to_thread(self.db.get_setting, SETTING, "0") != "1":
            return await handler(event, data)
        # /start owns request creation and is deliberately allowed so it can
        # show the right status. ForceJoinMiddleware runs before this gate.
        if isinstance(event, Message):
            parts = (event.text or "").split(maxsplit=1)
            if parts and parts[0].split("@", 1)[0] == "/start":
                return await handler(event, data)

        status = await asyncio.to_thread(self.db.registration_request_status, user.id)
        created = False
        if status is None:
            status, created = await asyncio.to_thread(self.db.create_registration_request, user.id)
        if status == "approved":
            return await handler(event, data)
        if created:
            await notify_admins(data.get("bot"), self.db, user.id)
        if isinstance(event, CallbackQuery):
            await event.answer(user_status_text(status), show_alert=True)
        elif isinstance(event, Message):
            await event.answer(user_status_text(status))
        return


def create_router(db):
    router = Router()

    @router.callback_query(F.data.startswith("regreq:"))
    async def decide_request(call: CallbackQuery):
        if not db.is_admin(call.from_user.id):
            return await call.answer("این عملیات فقط برای ادمین است.", show_alert=True)
        try:
            _, decision, raw_id = call.data.split(":", 2)
            user_id = int(raw_id)
            status = {"approve": "approved", "reject": "rejected"}[decision]
        except (ValueError, KeyError):
            return await call.answer()
        changed = await asyncio.to_thread(db.decide_registration_request, user_id, status, call.from_user.id)
        if not changed:
            return await call.answer("این درخواست قبلاً بررسی شده است.", show_alert=True)
        action = "✅ درخواست ثبت‌نام تأیید شد." if status == "approved" else "❌ درخواست ثبت‌نام رد شد."
        try:
            await call.message.edit_text(call.message.text + "\n\n" + action, reply_markup=None)
        except Exception:
            pass
        try:
            await call.bot.send_message(user_id, user_status_text(status))
        except Exception:
            pass
        await call.answer("انجام شد.")

    return router
