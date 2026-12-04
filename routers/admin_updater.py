"""
routers/admin_updater.py
------------------------
هندلرهای بخش آپدیت ربات از گیت‌هاب در پنل ادمین و اعلان‌های مستقیم آپدیت:
- دکمه اول پنل ادمین («آپدیت ربات») و دستور /update برای بررسی و نمایش وضعیت آخرین کامیت گیت‌هاب
- دکمه «آپدیت الان» برای آماده‌سازی قبل از خاموشی ربات و اجرای install.sh با دسترسی روت
- دکمه «الان نه» برای حذف پیام اعلان کامیت جدید
"""

from __future__ import annotations

import logging
import sys
from typing import Optional

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from services.github_updater import (
    build_update_prompt_view,
    check_for_updates,
    check_updater_capabilities,
    cleanup_previous_update_notifications,
    format_capability_error,
    is_update_in_progress,
    load_updater_state,
    remove_pending_update_notification,
    start_bot_update,
)
from user_manager import get_user
from utils.filters import IsAdmin
from utils.guards import admin_only
from utils.helpers import safe_answer, safe_edit_message

logger = logging.getLogger(__name__)
router = Router(name="admin_updater")

_bot: Optional[Bot] = None


def set_bot(bot_instance: Bot) -> None:
    global _bot
    _bot = bot_instance


def get_bot() -> Optional[Bot]:
    global _bot
    if _bot is not None:
        return _bot
    main_mod = sys.modules.get("main")
    if main_mod and hasattr(main_mod, "bot"):
        return getattr(main_mod, "bot")
    return None


@router.callback_query(F.data == "bot_update_menu")
@admin_only
async def bot_update_menu(callback: CallbackQuery):
    """هندلر نمایش منو و وضعیت آپدیت ربات (متصل به دکمه اول پنل ادمین)"""
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")

    status_info = await check_for_updates(force=True)
    if not status_info.get("update_available"):
        bot_inst = get_bot() or getattr(callback, "bot", None)
        cur_mid = callback.message.message_id if callback.message else None
        await cleanup_previous_update_notifications(
            bot_inst, keep_message_id=cur_mid, remove_kept=True, lang=lang
        )
    text, kb = build_update_prompt_view(lang, status_info, origin="panel")
    await safe_edit_message(callback, text=text, reply_markup=kb, parse_mode=ParseMode.HTML)

    if status_info.get("error") and not status_info.get("commit"):
        toast = "⚠️ خطا در ارتباط با گیت‌هاب" if lang != "en" else "⚠️ Failed to check GitHub"
    elif status_info.get("update_available"):
        toast = "🆕 آپدیت جدید در گیت‌هاب موجود است!" if lang != "en" else "🆕 New update available!"
    else:
        toast = "✅ ربات روی آخرین نسخه است" if lang != "en" else "✅ Bot is already up to date"
    await safe_answer(callback, toast)


@router.message(Command("update"), IsAdmin())
async def cmd_bot_update(message: Message):
    """دستور /update برای باز کردن مستقیم بخش آپدیت ربات توسط ادمین"""
    if not getattr(message, "from_user", None):
        return
    lang = get_user(message.from_user.id).get("lang", "fa")
    wait_msg = await message.reply(
        "🔍 Checking GitHub..." if lang == "en" else "🔍 در حال بررسی گیت‌هاب..."
    )
    status_info = await check_for_updates(force=True)
    if not status_info.get("update_available"):
        bot_inst = get_bot() or getattr(message, "bot", None)
        cur_mid = wait_msg.message_id if wait_msg else None
        await cleanup_previous_update_notifications(
            bot_inst, keep_message_id=cur_mid, remove_kept=True, lang=lang
        )
    text, kb = build_update_prompt_view(lang, status_info, origin="panel")
    try:
        await wait_msg.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except Exception:
        await message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


@router.callback_query(F.data == "bot_update_dismiss")
@admin_only
async def bot_update_dismiss(callback: CallbackQuery):
    """دکمه «الان نه» روی اعلان کامیت جدید: حذف پیام اعلان (امکان آپدیت همیشه در پنل ادمین موجود است)"""
    lang = get_user(callback.from_user.id).get("lang", "fa")
    if callback.message:
        remove_pending_update_notification(callback.message.message_id)
    try:
        await callback.message.delete()
    except Exception:
        try:
            dismissed_text = (
                "⏳ Dismissed. You can always check updates from the first button in the Admin Panel."
                if lang == "en"
                else "⏳ اعلان بسته شد. هر زمان خواستید از اولین دکمه در پنل ادمین («بررسی آپدیت») اقدام کنید."
            )
            await callback.message.edit_text(dismissed_text)
        except Exception:
            pass
    await safe_answer(callback)


async def _execute_update_flow(callback: CallbackQuery, force: bool = False) -> None:
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    is_en = lang == "en"
    bot_inst = get_bot() or getattr(callback, "bot", None)

    back_kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🔄 Retry Check" if is_en else "🔄 بررسی مجدد",
                callback_data="bot_update_menu",
            ),
            InlineKeyboardButton(
                text="🔙 Admin Panel" if is_en else "🔙 پنل ادمین",
                callback_data="admin_panel",
                style="danger",
            ),
        ]
    ])

    if await is_update_in_progress():
        await safe_answer(
            callback,
            "⏳ An update is already in progress." if is_en else "⏳ آپدیت از قبل در حال اجراست.",
            alert=True,
        )
        return

    ok, cap_reason = await check_updater_capabilities()
    if not ok:
        err_text = format_capability_error(cap_reason, lang=lang)
        await safe_answer(callback)
        await safe_edit_message(callback, text=err_text, reply_markup=back_kb, parse_mode=ParseMode.HTML)
        return

    cached_commit = load_updater_state().get("latest_commit") or {}
    target_sha = str(cached_commit.get("short_sha") or cached_commit.get("sha") or "")[:12]

    await safe_answer(
        callback,
        "🚀 Starting update..." if is_en else "🚀 در حال شروع فرآیند آپدیت...",
    )

    progress_text = (
        "⏳ <b>Starting Automated Bot Update...</b>\n\n"
        "1️⃣ Saving database before shutdown\n"
        "2️⃣ Downloading latest <code>install.sh</code> from GitHub\n"
        "3️⃣ Running root updater, restart & health check\n\n"
        "🔔 <i>The result or any error / rollback info will appear right here.</i>"
        if is_en
        else "⏳ <b>در حال شروع آپدیت خودکار ربات...</b>\n\n"
        "1️⃣ ذخیره دیتابیس قبل از خاموشی ربات\n"
        "2️⃣ دریافت آخرین <code>install.sh</code> از گیت‌هاب\n"
        "3️⃣ اجرای آپدیت روت، ری‌استارت و تست سلامت\n\n"
        "🔔 <i>نتیجه نهایی یا خطای احتمالی و وضعیت ریکاوری همین‌جا اعلام می‌شود.</i>"
    )
    await safe_edit_message(callback, text=progress_text, reply_markup=None, parse_mode=ParseMode.HTML)

    chat_id = callback.message.chat.id if callback.message and callback.message.chat else admin_id
    message_id = callback.message.message_id if callback.message else None

    await cleanup_previous_update_notifications(
        bot_inst, keep_message_id=message_id, remove_kept=True, lang=lang
    )

    started, start_err = await start_bot_update(
        bot=bot_inst,
        chat_id=chat_id,
        message_id=message_id,
        lang=lang,
        force=force,
        target_version=target_sha,
    )
    if not started:
        await safe_edit_message(callback, text=start_err, reply_markup=back_kb, parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "bot_update_now")
@admin_only
async def bot_update_now(callback: CallbackQuery):
    """دکمه «آپدیت الان» برای اجرای فوری آپدیت از تلگرام"""
    await _execute_update_flow(callback, force=False)


@router.callback_query(F.data == "bot_update_force")
@admin_only
async def bot_update_force(callback: CallbackQuery):
    """دکمه «آپدیت / همگام‌سازی مجدد» برای همگام‌سازی کامل با آخرین کامیت"""
    await _execute_update_flow(callback, force=True)
