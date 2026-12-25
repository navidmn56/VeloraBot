"""
routers/admin_emojis.py
-----------------------
پنل مدیریت کامل ایموجی‌های پریمیوم، استیکرها و ری‌اکشن /start از داخل ربات:
- تغییر همه کلیدهای PREMIUM_EMOJI_IDS (با ارسال مستقیم ایموجی پریمیوم، تگ <tg-emoji> یا آیدی عددی)
- غیرفعال‌سازی موقت (بازگشت به ایموجی معمولی) یا بازگردانی تکی/کلی به پیش‌فرض
- جستجوی سریع ایموجی بر اساس کلید، عنوان فارسی/انگلیسی یا ایموجی استاندارد
- تغییر، پیش‌نمایش، خاموش‌سازی، بازگشت به ایموجی جایگزین یا ریست همه استیکرهای STICKER_IDS
- تغییر، غیرفعال‌سازی یا ریست ری‌اکشن پیام /start
- ذخیره آنی در configs_pool['emoji_sticker_overrides'] و data/configs.json بدون نیاز به ویرایش سورس
"""

from __future__ import annotations

import html
import logging
import math
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReactionTypeEmoji,
)

from database import configs_pool
from db_storage import DB_FILES, save_json
from emoji_sticker_system import (
    DEFAULT_PREMIUM_EMOJI_IDS,
    DEFAULT_STICKER_IDS,
    EMOJI_TO_PREMIUM_KEY,
    PREMIUM_EMOJI_CATEGORIES,
    PREMIUM_EMOJI_IDS,
    PREMIUM_EMOJI_LABELS,
    STICKER_DISABLED_SENTINEL,
    STICKER_IDS,
    STICKER_LABELS,
    get_category_emoji_keys,
    get_emoji_sticker_stats,
    get_mapped_standard_emojis,
    get_start_reaction_emoji,
    is_valid_sticker_id,
    premium_emoji,
    reset_all_emoji_sticker_overrides,
    reset_premium_emoji,
    reset_sticker,
    set_premium_emoji_override,
    set_start_reaction_override,
    set_sticker_override,
)
from user_manager import get_user, user_states
from utils.filters import IsAdmin
from utils.guards import admin_only
from utils.helpers import safe_answer, safe_edit_or_send_text

logger = logging.getLogger(__name__)
router = Router(name="admin_emojis")

_bot: Optional[Bot] = None

_ITEMS_PER_PAGE = 10
_EMOJI_INPUT_STATE_KEYS = (
    "awaiting_emoji_edit",
    "awaiting_sticker_edit",
    "awaiting_emoji_search",
    "awaiting_start_reaction_edit",
)
_PERSIAN_ARABIC_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_TG_EMOJI_ID_RE = re.compile(r'<tg-emoji\b[^>]*emoji-id=["\']?(\d{10,25})["\']?', re.IGNORECASE)
_DIGITS_ID_RE = re.compile(r"^\d{10,25}$")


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


def _clear_emoji_states(admin_id: int) -> None:
    st = user_states.get(admin_id)
    if not isinstance(st, dict):
        return
    for key in _EMOJI_INPUT_STATE_KEYS:
        st.pop(key, None)


def _persist_configs() -> bool:
    return bool(save_json(DB_FILES["configs"], configs_pool))


def _emoji_label(key: str, lang: str) -> Tuple[str, str]:
    fallback, fa_lbl, en_lbl = PREMIUM_EMOJI_LABELS.get(key, ("📌", key, key))
    return fallback, (en_lbl if lang == "en" else fa_lbl)


def _sticker_label(key: str, lang: str) -> Tuple[str, str]:
    icon, fa_lbl, en_lbl = STICKER_LABELS.get(key, ("🎭", key, key))
    return icon, (en_lbl if lang == "en" else fa_lbl)


def _short_file_id(fid: str) -> str:
    if len(fid) <= 22:
        return fid
    return f"{fid[:10]}...{fid[-8:]}"


def _cat_title(cat_id: str, lang: str) -> str:
    is_en = lang == "en"
    if cat_id == "all":
        return "All Emojis" if is_en else "همه ایموجی‌ها"
    if cat_id == "unset":
        return "Unset (No ID)" if is_en else "بدون آیدی"
    if cat_id == "custom":
        return "Customized" if is_en else "سفارشی‌شده‌ها"
    if cat_id == "active":
        return "Active" if is_en else "فعال‌ها"
    for cat in PREMIUM_EMOJI_CATEGORIES:
        if cat["id"] == cat_id:
            return f"{cat['icon']} {cat['en'] if is_en else cat['fa']}"
    return cat_id


def _emoji_status_icon(key: str) -> str:
    cur = PREMIUM_EMOJI_IDS.get(key)
    default = DEFAULT_PREMIUM_EMOJI_IDS.get(key)
    if cur != default:
        return "✏️" if cur else "🚫"
    return "✅" if cur else "⚪"


def _sticker_status_icon(key: str) -> str:
    cur = STICKER_IDS.get(key, "")
    default = DEFAULT_STICKER_IDS.get(key, "")
    if cur == STICKER_DISABLED_SENTINEL:
        return "🔕"
    if cur != default:
        return "✏️" if is_valid_sticker_id(cur) else "🚫"
    return "✅" if is_valid_sticker_id(cur) else "⚪"


def _sticker_status_text(key: str, lang: str) -> str:
    is_en = lang == "en"
    cur = STICKER_IDS.get(key, "")
    default = DEFAULT_STICKER_IDS.get(key, "")
    is_custom = cur != default

    if cur == STICKER_DISABLED_SENTINEL:
        return "Off (suppressed)" if is_en else "خاموش (ارسال نمی‌شود)"
    if is_valid_sticker_id(cur):
        if is_custom:
            return "Active (custom)" if is_en else "فعال (سفارشی)"
        return "Active (default)" if is_en else "فعال (پیش‌فرض)"
    if is_custom:
        return "Fallback emoji (custom)" if is_en else "ایموجی جایگزین (سفارشی)"
    return "Unset / placeholder (uses fallback emoji)" if is_en else "تنظیم‌نشده (از ایموجی جایگزین استفاده می‌شود)"


def _extract_custom_emoji_id(message: Message) -> Optional[int]:
    """Extract Telegram custom_emoji_id from entity, <tg-emoji> HTML tag, or raw numeric text."""
    for entities_attr in ("entities", "caption_entities"):
        entities = getattr(message, entities_attr, None) or []
        for ent in entities:
            ent_type = getattr(ent, "type", "")
            type_str = str(getattr(ent_type, "value", ent_type)).lower()
            if type_str == "custom_emoji":
                cid = getattr(ent, "custom_emoji_id", None)
                if cid and str(cid).isdigit():
                    val = int(cid)
                    if val > 0:
                        return val

    raw_text = (message.text or message.caption or "").strip()
    if not raw_text:
        return None
    normalized = raw_text.translate(_PERSIAN_ARABIC_DIGITS)

    m = _TG_EMOJI_ID_RE.search(normalized)
    if m:
        val = int(m.group(1))
        if val > 0:
            return val

    compact = normalized.strip()
    if _DIGITS_ID_RE.match(compact):
        val = int(compact)
        if val > 0:
            return val

    return None


def _build_hub_view(lang: str) -> Tuple[str, InlineKeyboardMarkup]:
    is_en = lang == "en"
    stats = get_emoji_sticker_stats(configs_pool)
    react_val = stats["start_reaction"]
    if react_val:
        react_display = f"{react_val}" + (" (custom)" if (is_en and stats["start_reaction_custom"]) else (" (سفارشی)" if stats["start_reaction_custom"] else ""))
    else:
        react_display = "Disabled" if is_en else "غیرفعال"

    if is_en:
        text = (
            "🎨 <b>Emoji &amp; Sticker Manager</b>\n\n"
            "Customize every premium emoji, sticker, and the <code>/start</code> reaction directly from Telegram — no source code edits needed.\n\n"
            f"✨ <b>Premium Emojis:</b> {stats['active_emojis']}/{stats['total_emojis']} active • {stats['custom_emojis']} customized\n"
            f"🎭 <b>Stickers:</b> {stats['active_stickers']}/{stats['total_stickers']} active • {stats['custom_stickers']} customized"
            + (f" • {stats['disabled_stickers']} off" if stats["disabled_stickers"] else "")
            + f"\n⚡ <b>/start Reaction:</b> {html.escape(react_display)}\n\n"
            "<i>All changes take effect immediately and persist across updates and backups.</i>"
        )
    else:
        text = (
            "🎨 <b>مدیریت ایموجی‌های پریمیوم و استیکرها</b>\n\n"
            "همه ایموجی‌های پریمیوم، استیکرها و ری‌اکشن دستور <code>/start</code> را مستقیماً از داخل ربات تغییر دهید؛ بدون نیاز به ویرایش سورس!\n\n"
            f"✨ <b>ایموجی‌های پریمیوم:</b> {stats['active_emojis']}/{stats['total_emojis']} فعال • {stats['custom_emojis']} سفارشی\n"
            f"🎭 <b>استیکرها:</b> {stats['active_stickers']}/{stats['total_stickers']} فعال • {stats['custom_stickers']} سفارشی"
            + (f" • {stats['disabled_stickers']} خاموش" if stats["disabled_stickers"] else "")
            + f"\n⚡ <b>ری‌اکشن /start:</b> {html.escape(react_display)}\n\n"
            "<i>تمامی تغییرات فوراً اعمال می‌شوند و در آپدیت‌ها و بکاپ‌ها حفظ می‌گردند.</i>"
        )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=(
                    f"✨ Premium Emojis ({stats['total_emojis']})"
                    if is_en
                    else f"✨ مدیریت ایموجی‌های پریمیوم ({stats['total_emojis']})"
                ),
                callback_data="emj_cats",
                style="primary",
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    f"🎭 Stickers ({stats['total_stickers']})"
                    if is_en
                    else f"🎭 مدیریت استیکرها ({stats['total_stickers']})"
                ),
                callback_data="stk_list:0",
                style="primary",
            )
        ],
        [
            InlineKeyboardButton(
                text="⚡ /start Reaction" if is_en else "⚡ ری‌اکشن دستور /start",
                callback_data="emj_react_menu",
            ),
            InlineKeyboardButton(
                text="🔍 Quick Search" if is_en else "🔍 جستجوی سریع ایموجی",
                callback_data="emj_search_start",
            ),
        ],
        [
            InlineKeyboardButton(
                text="♻️ Reset All to Default" if is_en else "♻️ بازگردانی همه به پیش‌فرض",
                callback_data="emj_reset_all_confirm",
                style="danger",
            )
        ],
        [
            InlineKeyboardButton(
                text="🔙 Admin Panel" if is_en else "🔙 پنل ادمین",
                callback_data="admin_panel",
                style="danger",
            )
        ],
    ])
    return text, kb


def _build_categories_view(lang: str) -> Tuple[str, InlineKeyboardMarkup]:
    is_en = lang == "en"
    unset_count = len(get_category_emoji_keys("unset"))
    custom_count = len(get_category_emoji_keys("custom"))
    total_count = len(PREMIUM_EMOJI_IDS)

    if is_en:
        text = (
            "✨ <b>Premium Emojis — Categories</b>\n\n"
            "Select a category or filter to view and edit emojis:\n"
            "<i>Legend: ✅ default • ✏️ custom • ⚪ unset • 🚫 disabled</i>"
        )
    else:
        text = (
            "✨ <b>ایموجی‌های پریمیوم — دسته‌بندی‌ها</b>\n\n"
            "یک دسته یا فیلتر را برای مشاهده و ویرایش ایموجی‌ها انتخاب کنید:\n"
            "<i>راهنما: ✅ پیش‌فرض • ✏️ سفارشی • ⚪ بدون آیدی • 🚫 غیرفعال</i>"
        )

    rows: List[List[InlineKeyboardButton]] = []
    pair: List[InlineKeyboardButton] = []
    for cat in PREMIUM_EMOJI_CATEGORIES:
        keys = get_category_emoji_keys(cat["id"])
        active = sum(1 for k in keys if PREMIUM_EMOJI_IDS.get(k))
        label = f"{cat['icon']} {cat['en'] if is_en else cat['fa']} ({active}/{len(keys)})"
        pair.append(InlineKeyboardButton(text=label, callback_data=f"emj_list:{cat['id']}:0"))
        if len(pair) == 2:
            rows.append(list(reversed(pair)) if not is_en else pair)
            pair = []
    if pair:
        rows.append(pair)

    rows.append([
        InlineKeyboardButton(
            text=f"📋 All ({total_count})" if is_en else f"📋 همه ({total_count})",
            callback_data="emj_list:all:0",
            style="primary",
        ),
        InlineKeyboardButton(
            text=f"⚪ Unset ({unset_count})" if is_en else f"⚪ بدون آیدی ({unset_count})",
            callback_data="emj_list:unset:0",
        ),
    ])
    rows.append([
        InlineKeyboardButton(
            text=f"✏️ Custom ({custom_count})" if is_en else f"✏️ سفارشی‌ها ({custom_count})",
            callback_data="emj_list:custom:0",
        ),
        InlineKeyboardButton(
            text="🔍 Search" if is_en else "🔍 جستجو",
            callback_data="emj_search_start",
        ),
    ])
    rows.append([
        InlineKeyboardButton(
            text="🔙 Back" if is_en else "🔙 بازگشت",
            callback_data="admin_emoji_sticker_menu",
        )
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _build_emoji_list_view(cat_id: str, page: int, lang: str) -> Tuple[str, InlineKeyboardMarkup]:
    is_en = lang == "en"
    keys = get_category_emoji_keys(cat_id)
    total = len(keys)
    total_pages = max(1, math.ceil(total / _ITEMS_PER_PAGE))
    page = max(0, min(page, total_pages - 1))
    start = page * _ITEMS_PER_PAGE
    slice_keys = keys[start:start + _ITEMS_PER_PAGE]
    title = _cat_title(cat_id, lang)

    if not keys:
        empty_text = (
            f"<b>{html.escape(title)}</b>\n\nNo emojis match this filter right now."
            if is_en
            else f"<b>{html.escape(title)}</b>\n\nدر حال حاضر هیچ ایموجی‌ای در این فیلتر وجود ندارد."
        )
        return empty_text, InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔙 Back" if is_en else "🔙 بازگشت", callback_data="emj_cats")]
        ])

    if is_en:
        text = (
            f"✨ <b>{html.escape(title)}</b>\n"
            f"Count: {total} • Page {page + 1}/{total_pages}\n\n"
            "Tap any emoji below to preview, change, disable, or reset it:\n"
            "<i>✅ default • ✏️ custom • ⚪ unset • 🚫 disabled</i>"
        )
    else:
        text = (
            f"✨ <b>{html.escape(title)}</b>\n"
            f"تعداد: {total} • صفحه {page + 1} از {total_pages}\n\n"
            "برای پیش‌نمایش، تغییر، غیرفعال‌سازی یا بازگردانی روی هر مورد بزنید:\n"
            "<i>✅ پیش‌فرض • ✏️ سفارشی • ⚪ بدون آیدی • 🚫 غیرفعال</i>"
        )

    rows: List[List[InlineKeyboardButton]] = []
    pair: List[InlineKeyboardButton] = []
    for k in slice_keys:
        fallback, lbl = _emoji_label(k, lang)
        st_icon = _emoji_status_icon(k)
        btn_text = f"{st_icon} {fallback} {lbl}"
        if len(btn_text) > 34:
            btn_text = btn_text[:33] + "…"
        pair.append(InlineKeyboardButton(text=btn_text, callback_data=f"emj_view:{k}:{cat_id}:{page}"))
        if len(pair) == 2:
            rows.append(list(reversed(pair)) if not is_en else pair)
            pair = []
    if pair:
        rows.append(pair)

    if total_pages > 1:
        nav: List[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(
                text="⬅️ Prev" if is_en else "➡️ قبلی",
                callback_data=f"emj_list:{cat_id}:{page - 1}",
            ))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="emj_noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(
                text="Next ➡️" if is_en else "بعدی ⬅️",
                callback_data=f"emj_list:{cat_id}:{page + 1}",
            ))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton(
            text="🔙 Categories" if is_en else "🔙 دسته‌بندی‌ها",
            callback_data="emj_cats",
        )
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _build_emoji_detail_view(key: str, cat_id: str, page: int, lang: str) -> Tuple[str, InlineKeyboardMarkup]:
    is_en = lang == "en"
    fallback, lbl = _emoji_label(key, lang)
    cur_id = PREMIUM_EMOJI_IDS.get(key)
    default_id = DEFAULT_PREMIUM_EMOJI_IDS.get(key)
    is_custom = cur_id != default_id
    rendered = premium_emoji(key, fallback)
    triggers = get_mapped_standard_emojis(key)
    triggers_html = " ".join(f"<code>{html.escape(em)}</code>" for em in triggers) if triggers else ("<i>direct key only</i>" if is_en else "<i>فقط فراخوانی مستقیم با کلید</i>")

    if cur_id:
        id_text = f"<code>{cur_id}</code>"
    else:
        id_text = "Disabled / standard emoji" if is_en else "غیرفعال / ایموجی معمولی"

    if is_custom:
        status_text = "Customized ✏️" if is_en else "سفارشی ✏️"
    else:
        status_text = "Default" if is_en else "پیش‌فرض"

    if is_en:
        text = (
            f"{rendered} <b>{html.escape(lbl)}</b>\n\n"
            f"🔑 <b>Key:</b> <code>{html.escape(key)}</code>\n"
            f"🆔 <b>Current ID:</b> {id_text}\n"
            f"📌 <b>Status:</b> {status_text}\n"
            f"🔗 <b>Auto-replaced emojis:</b> {triggers_html}\n"
        )
        if default_id and is_custom:
            text += f"↩️ <b>Default ID:</b> <code>{default_id}</code>\n"
    else:
        text = (
            f"{rendered} <b>{html.escape(lbl)}</b>\n\n"
            f"🔑 <b>کلید:</b> <code>{html.escape(key)}</code>\n"
            f"🆔 <b>آیدی فعلی:</b> {id_text}\n"
            f"📌 <b>وضعیت:</b> {status_text}\n"
            f"🔗 <b>ایموجی‌های جایگزین‌شونده:</b> {triggers_html}\n"
        )
        if default_id and is_custom:
            text += f"↩️ <b>آیدی پیش‌فرض:</b> <code>{default_id}</code>\n"

    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="✏️ Change Premium Emoji" if is_en else "✏️ تغییر ایموجی پریمیوم",
                callback_data=f"emj_edit:{key}:{cat_id}:{page}",
                style="primary",
            )
        ],
        [
            InlineKeyboardButton(
                text="🚫 Disable (Standard)" if is_en else "🚫 غیرفعال (ایموجی معمولی)",
                callback_data=f"emj_disable:{key}:{cat_id}:{page}",
            ),
            InlineKeyboardButton(
                text="♻️ Reset Default" if is_en else "♻️ بازگردانی پیش‌فرض",
                callback_data=f"emj_reset:{key}:{cat_id}:{page}",
            ),
        ],
        [
            InlineKeyboardButton(
                text="🔙 Back to List" if is_en else "🔙 بازگشت به لیست",
                callback_data=f"emj_list:{cat_id}:{page}",
            )
        ],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _build_sticker_list_view(page: int, lang: str) -> Tuple[str, InlineKeyboardMarkup]:
    is_en = lang == "en"
    keys = list(STICKER_IDS.keys())
    total = len(keys)
    total_pages = max(1, math.ceil(total / _ITEMS_PER_PAGE))
    page = max(0, min(page, total_pages - 1))
    start = page * _ITEMS_PER_PAGE
    slice_keys = keys[start:start + _ITEMS_PER_PAGE]

    if is_en:
        text = (
            f"🎭 <b>Sticker Manager</b>\n"
            f"Count: {total} • Page {page + 1}/{total_pages}\n\n"
            "Select a sticker slot to preview, replace, turn off, or reset:\n"
            "<i>✅ default • ✏️ custom • 🔕 off • ⚪ fallback emoji</i>"
        )
    else:
        text = (
            f"🎭 <b>مدیریت استیکرها</b>\n"
            f"تعداد: {total} • صفحه {page + 1} از {total_pages}\n\n"
            "یک جایگاه استیکر را برای پیش‌نمایش، تغییر، خاموش‌کردن یا بازگردانی انتخاب کنید:\n"
            "<i>✅ پیش‌فرض • ✏️ سفارشی • 🔕 خاموش • ⚪ ایموجی جایگزین</i>"
        )

    rows: List[List[InlineKeyboardButton]] = []
    for k in slice_keys:
        icon, lbl = _sticker_label(k, lang)
        st_icon = _sticker_status_icon(k)
        rows.append([
            InlineKeyboardButton(
                text=f"{st_icon} {icon} {lbl}",
                callback_data=f"stk_view:{k}:{page}",
            )
        ])

    if total_pages > 1:
        nav: List[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(
                text="⬅️ Prev" if is_en else "➡️ قبلی",
                callback_data=f"stk_list:{page - 1}",
            ))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="emj_noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(
                text="Next ➡️" if is_en else "بعدی ⬅️",
                callback_data=f"stk_list:{page + 1}",
            ))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton(
            text="🔙 Back" if is_en else "🔙 بازگشت",
            callback_data="admin_emoji_sticker_menu",
        )
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _build_sticker_detail_view(key: str, page: int, lang: str) -> Tuple[str, InlineKeyboardMarkup]:
    is_en = lang == "en"
    icon, lbl = _sticker_label(key, lang)
    cur = STICKER_IDS.get(key, "")
    st_text = _sticker_status_text(key, lang)
    if cur == STICKER_DISABLED_SENTINEL:
        id_html = "<code>OFF</code>"
    elif is_valid_sticker_id(cur):
        id_html = f"<code>{html.escape(_short_file_id(cur))}</code>"
    else:
        id_html = ("<i>None (fallback emoji)</i>" if is_en else "<i>خالی (ایموجی جایگزین)</i>")

    if is_en:
        text = (
            f"{icon} <b>{html.escape(lbl)}</b>\n\n"
            f"🔑 <b>Key:</b> <code>{html.escape(key)}</code>\n"
            f"📌 <b>Status:</b> {st_text}\n"
            f"🆔 <b>File ID:</b> {id_html}\n"
        )
    else:
        text = (
            f"{icon} <b>{html.escape(lbl)}</b>\n\n"
            f"🔑 <b>کلید:</b> <code>{html.escape(key)}</code>\n"
            f"📌 <b>وضعیت:</b> {st_text}\n"
            f"🆔 <b>File ID:</b> {id_html}\n"
        )

    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="👁 Preview Current Sticker" if is_en else "👁 پیش‌نمایش استیکر فعلی",
                callback_data=f"stk_preview:{key}:{page}",
            )
        ],
        [
            InlineKeyboardButton(
                text="✏️ Change Sticker" if is_en else "✏️ تغییر استیکر",
                callback_data=f"stk_edit:{key}:{page}",
                style="primary",
            )
        ],
        [
            InlineKeyboardButton(
                text="🔕 Turn Off (No Sticker)" if is_en else "🔕 خاموش (بدون ارسال استیکر)",
                callback_data=f"stk_off:{key}:{page}",
            ),
            InlineKeyboardButton(
                text="🚫 Use Fallback Emoji" if is_en else "🚫 استفاده از ایموجی جایگزین",
                callback_data=f"stk_fallback:{key}:{page}",
            ),
        ],
        [
            InlineKeyboardButton(
                text="♻️ Reset Default" if is_en else "♻️ بازگردانی پیش‌فرض",
                callback_data=f"stk_reset:{key}:{page}",
            )
        ],
        [
            InlineKeyboardButton(
                text="🔙 Back to List" if is_en else "🔙 بازگشت به لیست",
                callback_data=f"stk_list:{page}",
            )
        ],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _build_start_reaction_view(lang: str) -> Tuple[str, InlineKeyboardMarkup]:
    is_en = lang == "en"
    cur = get_start_reaction_emoji()
    cur_display = f"<code>{html.escape(cur)}</code>" if cur else ("Disabled" if is_en else "غیرفعال")

    if is_en:
        text = (
            "⚡ <b>/start Reaction Emoji</b>\n\n"
            f"Current reaction: {cur_display}\n\n"
            "This reaction is added automatically to the user's <code>/start</code> message."
        )
    else:
        text = (
            "⚡ <b>ری‌اکشن دستور /start</b>\n\n"
            f"ری‌اکشن فعلی: {cur_display}\n\n"
            "این ایموجی به صورت خودکار روی پیام <code>/start</code> کاربر ری‌اکشن زده می‌شود."
        )

    rows = [
        [
            InlineKeyboardButton(
                text="✏️ Change Reaction Emoji" if is_en else "✏️ تغییر ایموجی ری‌اکشن",
                callback_data="emj_react_edit",
                style="primary",
            )
        ],
        [
            InlineKeyboardButton(
                text="🔕 Disable" if is_en else "🔕 غیرفعال کردن",
                callback_data="emj_react_off",
            ),
            InlineKeyboardButton(
                text="♻️ Reset Default" if is_en else "♻️ بازگردانی پیش‌فرض",
                callback_data="emj_react_reset",
            ),
        ],
        [
            InlineKeyboardButton(
                text="🔙 Back" if is_en else "🔙 بازگشت",
                callback_data="admin_emoji_sticker_menu",
            )
        ],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# ═══════════════════════════════════════════════════════════
# Hub & No-op
# ═══════════════════════════════════════════════════════════

@router.callback_query(F.data == "emj_noop")
@admin_only
async def emj_noop(callback: CallbackQuery):
    await safe_answer(callback)


@router.callback_query(F.data == "admin_emoji_sticker_menu")
@admin_only
async def admin_emoji_sticker_menu(callback: CallbackQuery):
    admin_id = callback.from_user.id
    _clear_emoji_states(admin_id)
    lang = get_user(admin_id).get("lang", "fa")
    text, kb = _build_hub_view(lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.message(Command("emojis"), IsAdmin())
async def cmd_emojis(message: Message):
    if not getattr(message, "from_user", None):
        return
    admin_id = message.from_user.id
    _clear_emoji_states(admin_id)
    lang = get_user(admin_id).get("lang", "fa")
    text, kb = _build_hub_view(lang)
    await message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "emj_cancel_input")
@admin_only
async def emj_cancel_input(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    st = user_states.get(admin_id) or {}

    if isinstance(st.get("awaiting_emoji_edit"), dict):
        info = st["awaiting_emoji_edit"]
        _clear_emoji_states(admin_id)
        key = info.get("key", "")
        cat = info.get("cat", "all")
        page = int(info.get("page", 0))
        if key in PREMIUM_EMOJI_IDS:
            text, kb = _build_emoji_detail_view(key, cat, page, lang)
            await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
            await safe_answer(callback, "Cancelled" if lang == "en" else "لغو شد")
            return
    elif isinstance(st.get("awaiting_sticker_edit"), dict):
        info = st["awaiting_sticker_edit"]
        _clear_emoji_states(admin_id)
        key = info.get("key", "")
        page = int(info.get("page", 0))
        if key in STICKER_IDS:
            text, kb = _build_sticker_detail_view(key, page, lang)
            await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
            await safe_answer(callback, "Cancelled" if lang == "en" else "لغو شد")
            return
    elif st.get("awaiting_start_reaction_edit"):
        _clear_emoji_states(admin_id)
        text, kb = _build_start_reaction_view(lang)
        await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
        await safe_answer(callback, "Cancelled" if lang == "en" else "لغو شد")
        return

    _clear_emoji_states(admin_id)
    text, kb = _build_hub_view(lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback, "Cancelled" if lang == "en" else "لغو شد")


# ═══════════════════════════════════════════════════════════
# Premium Emojis Handlers
# ═══════════════════════════════════════════════════════════

@router.callback_query(F.data == "emj_cats")
@admin_only
async def emj_cats(callback: CallbackQuery):
    admin_id = callback.from_user.id
    _clear_emoji_states(admin_id)
    lang = get_user(admin_id).get("lang", "fa")
    text, kb = _build_categories_view(lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.startswith("emj_list:"))
@admin_only
async def emj_list(callback: CallbackQuery):
    admin_id = callback.from_user.id
    _clear_emoji_states(admin_id)
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split(":")
    cat_id = parts[1] if len(parts) > 1 else "all"
    try:
        page = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        page = 0
    text, kb = _build_emoji_list_view(cat_id, page, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.startswith("emj_view:"))
@admin_only
async def emj_view(callback: CallbackQuery):
    admin_id = callback.from_user.id
    _clear_emoji_states(admin_id)
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split(":")
    if len(parts) < 2 or parts[1] not in PREMIUM_EMOJI_IDS:
        await safe_answer(callback, "Emoji key not found." if lang == "en" else "کلید ایموجی یافت نشد.", alert=True)
        return
    key = parts[1]
    cat_id = parts[2] if len(parts) > 2 else "all"
    try:
        page = int(parts[3]) if len(parts) > 3 else 0
    except ValueError:
        page = 0
    text, kb = _build_emoji_detail_view(key, cat_id, page, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.startswith("emj_edit:"))
@admin_only
async def emj_edit(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    is_en = lang == "en"
    parts = callback.data.split(":")
    if len(parts) < 2 or parts[1] not in PREMIUM_EMOJI_IDS:
        await safe_answer(callback, "Emoji key not found." if is_en else "کلید ایموجی یافت نشد.", alert=True)
        return
    key = parts[1]
    cat_id = parts[2] if len(parts) > 2 else "all"
    try:
        page = int(parts[3]) if len(parts) > 3 else 0
    except ValueError:
        page = 0

    _clear_emoji_states(admin_id)
    user_states.setdefault(admin_id, {})["awaiting_emoji_edit"] = {
        "key": key,
        "cat": cat_id,
        "page": page,
    }
    fallback, lbl = _emoji_label(key, lang)

    if is_en:
        prompt = (
            f"✏️ <b>Change Premium Emoji:</b> {fallback} {html.escape(lbl)} (<code>{html.escape(key)}</code>)\n\n"
            "Send one of the following:\n"
            "1️⃣ A <b>Telegram Premium Emoji</b> directly from the emoji picker\n"
            "2️⃣ Its numeric <b>custom emoji ID</b> (e.g. <code>5447644880824181073</code>)\n"
            "3️⃣ A tag like <code>&lt;tg-emoji emoji-id=\"...\"&gt;✨&lt;/tg-emoji&gt;</code>\n\n"
            "<i>Send /cancel or tap Cancel below to abort.</i>"
        )
    else:
        prompt = (
            f"✏️ <b>تغییر ایموجی پریمیوم:</b> {fallback} {html.escape(lbl)} (<code>{html.escape(key)}</code>)\n\n"
            "یکی از موارد زیر را ارسال کنید:\n"
            "۱️⃣ خود <b>ایموجی پریمیوم تلگرام</b> را مستقیماً از کیبورد ایموجی بفرستید\n"
            "۲️⃣ <b>آیدی عددی ایموجی</b> را ارسال کنید (مثلاً <code>5447644880824181073</code>)\n"
            "۳️⃣ تگ <code>&lt;tg-emoji emoji-id=\"...\"&gt;✨&lt;/tg-emoji&gt;</code>\n\n"
            "<i>برای لغو /cancel بفرستید یا روی دکمه زیر بزنید.</i>"
        )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="❌ Cancel" if is_en else "❌ لغو",
            callback_data="emj_cancel_input",
            style="danger",
        )]
    ])
    await safe_edit_or_send_text(callback, prompt, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.message(
    IsAdmin(),
    lambda m: bool((user_states.get(m.from_user.id, {}) or {}).get("awaiting_emoji_edit")),
)
async def emj_edit_receive(message: Message):
    admin_id = message.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    is_en = lang == "en"
    spec = (user_states.get(admin_id, {}) or {}).get("awaiting_emoji_edit") or {}
    key = spec.get("key", "")
    cat_id = spec.get("cat", "all")
    page = int(spec.get("page", 0))

    raw = (message.text or "").strip()
    if raw == "/cancel":
        _clear_emoji_states(admin_id)
        if key in PREMIUM_EMOJI_IDS:
            text, kb = _build_emoji_detail_view(key, cat_id, page, lang)
            await message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        else:
            await message.reply("Cancelled." if is_en else "لغو شد.")
        return

    if key not in PREMIUM_EMOJI_IDS:
        _clear_emoji_states(admin_id)
        await message.reply("Emoji key not found." if is_en else "کلید ایموجی یافت نشد.")
        return

    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="❌ Cancel" if is_en else "❌ لغو",
            callback_data="emj_cancel_input",
            style="danger",
        )]
    ])

    new_id = _extract_custom_emoji_id(message)
    if new_id is None:
        err = (
            "❌ No <b>Premium Custom Emoji</b> ID was detected.\n\n"
            "• Regular (non-premium) emojis don't have a custom ID.\n"
            "• Send a <b>Telegram Premium Emoji</b> or its numeric ID (10–25 digits)."
            if is_en
            else "❌ هیچ شناسه <b>ایموجی پریمیوم</b> شناسایی نشد.\n\n"
            "• ایموجی‌های معمولی (غیرپریمیوم) آیدی اختصاصی ندارند.\n"
            "• لطفاً یک <b>ایموجی پریمیوم تلگرام</b> یا آیدی عددی آن (۱۰ تا ۲۵ رقم) را بفرستید."
        )
        await message.reply(err, reply_markup=cancel_kb, parse_mode=ParseMode.HTML)
        return

    prev_val = PREMIUM_EMOJI_IDS.get(key)
    fallback, lbl = _emoji_label(key, lang)
    set_premium_emoji_override(key, new_id, configs_pool)

    # Validate live with Telegram by sending the preview tag
    preview_kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="👁 View Details" if is_en else "👁 مشاهده جزئیات",
                callback_data=f"emj_view:{key}:{cat_id}:{page}",
                style="primary",
            ),
            InlineKeyboardButton(
                text="🔙 Back to List" if is_en else "🔙 بازگشت به لیست",
                callback_data=f"emj_list:{cat_id}:{page}",
            ),
        ]
    ])
    success_text = (
        f"✅ <b>Premium emoji updated!</b>\n\n"
        f"🔑 <code>{html.escape(key)}</code> — {html.escape(lbl)}\n"
        f"🆔 <code>{new_id}</code>\n"
        f"👁 Preview: <tg-emoji emoji-id=\"{new_id}\">{fallback}</tg-emoji>"
        if is_en
        else f"✅ <b>ایموجی پریمیوم با موفقیت تغییر کرد!</b>\n\n"
        f"🔑 <code>{html.escape(key)}</code> — {html.escape(lbl)}\n"
        f"🆔 <code>{new_id}</code>\n"
        f"👁 پیش‌نمایش: <tg-emoji emoji-id=\"{new_id}\">{fallback}</tg-emoji>"
    )
    try:
        await message.reply(success_text, reply_markup=preview_kb, parse_mode=ParseMode.HTML)
    except TelegramBadRequest as exc:
        # Roll back immediately if Telegram rejected the custom emoji ID
        if prev_val == DEFAULT_PREMIUM_EMOJI_IDS.get(key):
            reset_premium_emoji(key, configs_pool)
        else:
            set_premium_emoji_override(key, prev_val, configs_pool)
        logger.warning("Rejected custom emoji ID %s for key %s: %s", new_id, key, exc)
        await message.reply(
            (
                f"❌ Telegram rejected this custom emoji ID (<code>{new_id}</code>).\n"
                f"Previous value was kept.\n\n<i>{html.escape(str(exc))}</i>"
                if is_en
                else f"❌ تلگرام این آیدی ایموجی (<code>{new_id}</code>) را نپذیرفت و تغییر ذخیره نشد.\n"
                f"مقدار قبلی حفظ شد.\n\n<i>{html.escape(str(exc))}</i>"
            ),
            reply_markup=cancel_kb,
            parse_mode=ParseMode.HTML,
        )
        return

    _persist_configs()
    _clear_emoji_states(admin_id)


@router.callback_query(F.data.startswith("emj_disable:"))
@admin_only
async def emj_disable(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split(":")
    if len(parts) < 2 or parts[1] not in PREMIUM_EMOJI_IDS:
        await safe_answer(callback, "Emoji key not found." if lang == "en" else "کلید ایموجی یافت نشد.", alert=True)
        return
    key = parts[1]
    cat_id = parts[2] if len(parts) > 2 else "all"
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0

    set_premium_emoji_override(key, None, configs_pool)
    _persist_configs()
    text, kb = _build_emoji_detail_view(key, cat_id, page, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(
        callback,
        "Switched to standard emoji." if lang == "en" else "به ایموجی معمولی تغییر کرد.",
    )


@router.callback_query(F.data.startswith("emj_reset:"))
@admin_only
async def emj_reset(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split(":")
    if len(parts) < 2 or parts[1] not in PREMIUM_EMOJI_IDS:
        await safe_answer(callback, "Emoji key not found." if lang == "en" else "کلید ایموجی یافت نشد.", alert=True)
        return
    key = parts[1]
    cat_id = parts[2] if len(parts) > 2 else "all"
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0

    reset_premium_emoji(key, configs_pool)
    _persist_configs()
    text, kb = _build_emoji_detail_view(key, cat_id, page, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(
        callback,
        "Restored to default." if lang == "en" else "به پیش‌فرض بازگردانده شد.",
    )


# ─── Quick Search ───

@router.callback_query(F.data == "emj_search_start")
@admin_only
async def emj_search_start(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    is_en = lang == "en"
    _clear_emoji_states(admin_id)
    user_states.setdefault(admin_id, {})["awaiting_emoji_search"] = True

    prompt = (
        "🔍 <b>Quick Emoji Search</b>\n\n"
        "Send a standard emoji (like <code>💰</code> or <code>🚀</code>) OR a keyword (like <code>wallet</code>, <code>rocket</code>, <code>success</code>).\n\n"
        "<i>Send /cancel to abort.</i>"
        if is_en
        else "🔍 <b>جستجوی سریع ایموجی</b>\n\n"
        "یک ایموجی استاندارد (مثل <code>💰</code> یا <code>🚀</code>) یا یک کلمه کلیدی (مثل <code>wallet</code>، <code>کیف</code>، <code>موفق</code>) بفرستید.\n\n"
        "<i>برای لغو /cancel بفرستید.</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Cancel" if is_en else "❌ لغو", callback_data="emj_cancel_input", style="danger")]
    ])
    await safe_edit_or_send_text(callback, prompt, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.message(
    IsAdmin(),
    lambda m: bool((user_states.get(m.from_user.id, {}) or {}).get("awaiting_emoji_search")),
)
async def emj_search_receive(message: Message):
    admin_id = message.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    is_en = lang == "en"
    query = (message.text or "").strip()

    if query == "/cancel":
        _clear_emoji_states(admin_id)
        text, kb = _build_hub_view(lang)
        await message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        return

    if not query:
        await message.reply(
            "Please send a text keyword or standard emoji."
            if is_en
            else "لطفاً یک کلمه کلیدی یا ایموجی معمولی بفرستید."
        )
        return

    q_lower = query.lower()
    matched: List[str] = []

    def _add(k: str) -> None:
        if k in PREMIUM_EMOJI_IDS and k not in matched:
            matched.append(k)

    # 1. Exact standard emoji match
    if query in EMOJI_TO_PREMIUM_KEY:
        _add(EMOJI_TO_PREMIUM_KEY[query])
    for em, mk in EMOJI_TO_PREMIUM_KEY.items():
        if em in query or em.replace("\ufe0f", "") == query.replace("\ufe0f", ""):
            _add(mk)

    # 2. Key / label substring match
    for k in PREMIUM_EMOJI_IDS:
        fallback, fa_lbl, en_lbl = PREMIUM_EMOJI_LABELS.get(k, ("", k, k))
        if (
            q_lower in k.lower()
            or q_lower in fa_lbl.lower()
            or q_lower in en_lbl.lower()
            or (fallback and fallback in query)
        ):
            _add(k)

    _clear_emoji_states(admin_id)

    if not matched:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔍 Search Again" if is_en else "🔍 جستجوی مجدد", callback_data="emj_search_start")],
            [InlineKeyboardButton(text="🔙 Back" if is_en else "🔙 بازگشت", callback_data="admin_emoji_sticker_menu")],
        ])
        await message.reply(
            f"❌ No emojis matched <code>{html.escape(query)}</code>."
            if is_en
            else f"❌ هیچ ایموجی‌ای با «<code>{html.escape(query)}</code>» پیدا نشد.",
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
        )
        return

    shown = matched[:16]
    rows: List[List[InlineKeyboardButton]] = []
    pair: List[InlineKeyboardButton] = []
    for k in shown:
        fallback, lbl = _emoji_label(k, lang)
        st_icon = _emoji_status_icon(k)
        pair.append(InlineKeyboardButton(
            text=f"{st_icon} {fallback} {lbl}"[:34],
            callback_data=f"emj_view:{k}:all:0",
        ))
        if len(pair) == 2:
            rows.append(list(reversed(pair)) if not is_en else pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([
        InlineKeyboardButton(text="🔍 Search Again" if is_en else "🔍 جستجوی مجدد", callback_data="emj_search_start"),
        InlineKeyboardButton(text="🔙 Back" if is_en else "🔙 بازگشت", callback_data="admin_emoji_sticker_menu"),
    ])

    await message.reply(
        f"🔍 <b>Search results for</b> <code>{html.escape(query)}</code> ({len(matched)}):"
        if is_en
        else f"🔍 <b>نتایج جستجو برای</b> <code>{html.escape(query)}</code> ({len(matched)} مورد):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )


# ═══════════════════════════════════════════════════════════
# Stickers Handlers
# ═══════════════════════════════════════════════════════════

@router.callback_query(F.data.startswith("stk_list:"))
@admin_only
async def stk_list(callback: CallbackQuery):
    admin_id = callback.from_user.id
    _clear_emoji_states(admin_id)
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split(":")
    try:
        page = int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        page = 0
    text, kb = _build_sticker_list_view(page, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.startswith("stk_view:"))
@admin_only
async def stk_view(callback: CallbackQuery):
    admin_id = callback.from_user.id
    _clear_emoji_states(admin_id)
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split(":")
    if len(parts) < 2 or parts[1] not in STICKER_IDS:
        await safe_answer(callback, "Sticker key not found." if lang == "en" else "کلید استیکر یافت نشد.", alert=True)
        return
    key = parts[1]
    try:
        page = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        page = 0
    text, kb = _build_sticker_detail_view(key, page, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.startswith("stk_preview:"))
@admin_only
async def stk_preview(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    is_en = lang == "en"
    parts = callback.data.split(":")
    if len(parts) < 2 or parts[1] not in STICKER_IDS:
        await safe_answer(callback, "Sticker key not found." if is_en else "کلید استیکر یافت نشد.", alert=True)
        return
    key = parts[1]
    fid = STICKER_IDS.get(key, "")
    if fid == STICKER_DISABLED_SENTINEL:
        await safe_answer(
            callback,
            "This sticker slot is turned off." if is_en else "این استیکر خاموش است.",
            alert=True,
        )
        return
    if not is_valid_sticker_id(fid):
        await safe_answer(
            callback,
            "No valid sticker is set (fallback emoji will be sent)."
            if is_en
            else "استیکر معتبری تنظیم نشده (از ایموجی جایگزین استفاده می‌شود).",
            alert=True,
        )
        return

    bot_inst = get_bot() or getattr(callback, "bot", None)
    try:
        chat_id = callback.message.chat.id if callback.message and callback.message.chat else admin_id
        await bot_inst.send_sticker(chat_id, fid)
        await safe_answer(callback, "Preview sent." if is_en else "پیش‌نمایش ارسال شد.")
    except Exception as exc:
        await safe_answer(
            callback,
            (f"Failed to send sticker: {exc}" if is_en else f"خطا در ارسال استیکر: {exc}")[:180],
            alert=True,
        )


@router.callback_query(F.data.startswith("stk_edit:"))
@admin_only
async def stk_edit(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    is_en = lang == "en"
    parts = callback.data.split(":")
    if len(parts) < 2 or parts[1] not in STICKER_IDS:
        await safe_answer(callback, "Sticker key not found." if is_en else "کلید استیکر یافت نشد.", alert=True)
        return
    key = parts[1]
    try:
        page = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        page = 0

    _clear_emoji_states(admin_id)
    user_states.setdefault(admin_id, {})["awaiting_sticker_edit"] = {"key": key, "page": page}
    icon, lbl = _sticker_label(key, lang)

    prompt = (
        f"✏️ <b>Change Sticker:</b> {icon} {html.escape(lbl)} (<code>{html.escape(key)}</code>)\n\n"
        "Send any <b>Telegram Sticker</b> directly right now, OR paste a valid sticker <code>file_id</code>.\n\n"
        "<i>Send /cancel or tap Cancel below to abort.</i>"
        if is_en
        else f"✏️ <b>تغییر استیکر:</b> {icon} {html.escape(lbl)} (<code>{html.escape(key)}</code>)\n\n"
        "هر <b>استیکر تلگرام</b> را همین الان مستقیماً ارسال کنید، یا <code>file_id</code> معتبر آن را بفرستید.\n\n"
        "<i>برای لغو /cancel بفرستید یا روی دکمه زیر بزنید.</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Cancel" if is_en else "❌ لغو", callback_data="emj_cancel_input", style="danger")]
    ])
    await safe_edit_or_send_text(callback, prompt, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.message(
    IsAdmin(),
    lambda m: bool((user_states.get(m.from_user.id, {}) or {}).get("awaiting_sticker_edit")),
)
async def stk_edit_receive(message: Message):
    """Accepts stickers, file_id text, /cancel, and rejects unsupported media cleanly."""
    admin_id = message.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    is_en = lang == "en"
    spec = (user_states.get(admin_id, {}) or {}).get("awaiting_sticker_edit") or {}
    key = spec.get("key", "")
    page = int(spec.get("page", 0))

    raw_text = (message.text or "").strip()
    if raw_text == "/cancel":
        _clear_emoji_states(admin_id)
        if key in STICKER_IDS:
            text, kb = _build_sticker_detail_view(key, page, lang)
            await message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        else:
            await message.reply("Cancelled." if is_en else "لغو شد.")
        return

    if key not in STICKER_IDS:
        _clear_emoji_states(admin_id)
        await message.reply("Sticker key not found." if is_en else "کلید استیکر یافت نشد.")
        return

    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Cancel" if is_en else "❌ لغو", callback_data="emj_cancel_input", style="danger")]
    ])

    new_fid: Optional[str] = None
    if message.sticker and getattr(message.sticker, "file_id", None):
        new_fid = message.sticker.file_id
    elif raw_text:
        candidate = raw_text.strip()
        if any(ch.isspace() for ch in candidate) or not is_valid_sticker_id(candidate):
            await message.reply(
                "❌ Invalid sticker <code>file_id</code>. Please send a real Telegram sticker directly."
                if is_en
                else "❌ <code>file_id</code> استیکر نامعتبر است. لطفاً یک استیکر واقعی تلگرام ارسال کنید.",
                reply_markup=cancel_kb,
                parse_mode=ParseMode.HTML,
            )
            return
        bot_inst = get_bot() or getattr(message, "bot", None)
        try:
            await bot_inst.send_sticker(message.chat.id, candidate)
            new_fid = candidate
        except Exception as exc:
            await message.reply(
                (
                    f"❌ Telegram rejected this sticker <code>file_id</code>.\n<i>{html.escape(str(exc))}</i>"
                    if is_en
                    else f"❌ تلگرام این <code>file_id</code> را نپذیرفت.\n<i>{html.escape(str(exc))}</i>"
                ),
                reply_markup=cancel_kb,
                parse_mode=ParseMode.HTML,
            )
            return
    else:
        await message.reply(
            "❌ Please send a Telegram sticker or a valid sticker <code>file_id</code>."
            if is_en
            else "❌ لطفاً یک استیکر تلگرام یا <code>file_id</code> معتبر ارسال کنید.",
            reply_markup=cancel_kb,
            parse_mode=ParseMode.HTML,
        )
        return

    set_sticker_override(key, new_fid, configs_pool)
    _persist_configs()
    _clear_emoji_states(admin_id)
    icon, lbl = _sticker_label(key, lang)
    done_kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="👁 View Details" if is_en else "👁 مشاهده جزئیات",
                callback_data=f"stk_view:{key}:{page}",
                style="primary",
            ),
            InlineKeyboardButton(
                text="🔙 Back to List" if is_en else "🔙 بازگشت به لیست",
                callback_data=f"stk_list:{page}",
            ),
        ]
    ])
    await message.reply(
        f"✅ <b>Sticker updated!</b>\n\n{icon} {html.escape(lbl)} (<code>{html.escape(key)}</code>)\n🆔 <code>{html.escape(_short_file_id(new_fid))}</code>"
        if is_en
        else f"✅ <b>استیکر با موفقیت تغییر کرد!</b>\n\n{icon} {html.escape(lbl)} (<code>{html.escape(key)}</code>)\n🆔 <code>{html.escape(_short_file_id(new_fid))}</code>",
        reply_markup=done_kb,
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("stk_off:"))
@admin_only
async def stk_off(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split(":")
    if len(parts) < 2 or parts[1] not in STICKER_IDS:
        await safe_answer(callback, "Sticker key not found." if lang == "en" else "کلید استیکر یافت نشد.", alert=True)
        return
    key = parts[1]
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0

    set_sticker_override(key, STICKER_DISABLED_SENTINEL, configs_pool)
    _persist_configs()
    text, kb = _build_sticker_detail_view(key, page, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback, "Sticker turned off." if lang == "en" else "استیکر خاموش شد.")


@router.callback_query(F.data.startswith("stk_fallback:"))
@admin_only
async def stk_fallback(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split(":")
    if len(parts) < 2 or parts[1] not in STICKER_IDS:
        await safe_answer(callback, "Sticker key not found." if lang == "en" else "کلید استیکر یافت نشد.", alert=True)
        return
    key = parts[1]
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0

    set_sticker_override(key, "", configs_pool)
    _persist_configs()
    text, kb = _build_sticker_detail_view(key, page, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(
        callback,
        "Now using fallback emoji." if lang == "en" else "از ایموجی جایگزین استفاده می‌شود.",
    )


@router.callback_query(F.data.startswith("stk_reset:"))
@admin_only
async def stk_reset(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split(":")
    if len(parts) < 2 or parts[1] not in STICKER_IDS:
        await safe_answer(callback, "Sticker key not found." if lang == "en" else "کلید استیکر یافت نشد.", alert=True)
        return
    key = parts[1]
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0

    reset_sticker(key, configs_pool)
    _persist_configs()
    text, kb = _build_sticker_detail_view(key, page, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(
        callback,
        "Restored to default." if lang == "en" else "به پیش‌فرض بازگردانده شد.",
    )


# ═══════════════════════════════════════════════════════════
# /start Reaction Handlers
# ═══════════════════════════════════════════════════════════

@router.callback_query(F.data == "emj_react_menu")
@admin_only
async def emj_react_menu(callback: CallbackQuery):
    admin_id = callback.from_user.id
    _clear_emoji_states(admin_id)
    lang = get_user(admin_id).get("lang", "fa")
    text, kb = _build_start_reaction_view(lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data == "emj_react_edit")
@admin_only
async def emj_react_edit(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    is_en = lang == "en"
    _clear_emoji_states(admin_id)
    user_states.setdefault(admin_id, {})["awaiting_start_reaction_edit"] = True

    prompt = (
        "⚡ <b>Change /start Reaction</b>\n\n"
        "Send a single standard Telegram reaction emoji (e.g. <code>⚡</code>, <code>🔥</code>, <code>❤️</code>, <code>👍</code>, <code>🎉</code>).\n\n"
        "<i>Send /cancel to abort.</i>"
        if is_en
        else "⚡ <b>تغییر ری‌اکشن دستور /start</b>\n\n"
        "یک ایموجی استاندارد مجاز برای ری‌اکشن تلگرام بفرستید (مثلاً <code>⚡</code>، <code>🔥</code>، <code>❤️</code>، <code>👍</code>، <code>🎉</code>).\n\n"
        "<i>برای لغو /cancel بفرستید.</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Cancel" if is_en else "❌ لغو", callback_data="emj_cancel_input", style="danger")]
    ])
    await safe_edit_or_send_text(callback, prompt, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.message(
    IsAdmin(),
    lambda m: bool((user_states.get(m.from_user.id, {}) or {}).get("awaiting_start_reaction_edit")),
)
async def emj_react_receive(message: Message):
    admin_id = message.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    is_en = lang == "en"
    val = (message.text or "").strip()

    if val == "/cancel":
        _clear_emoji_states(admin_id)
        text, kb = _build_start_reaction_view(lang)
        await message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        return

    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Cancel" if is_en else "❌ لغو", callback_data="emj_cancel_input", style="danger")]
    ])
    if not val or any(ch.isspace() for ch in val):
        await message.reply(
            "❌ Send a single standard reaction emoji (no spaces)."
            if is_en
            else "❌ لطفاً فقط یک ایموجی استاندارد ری‌اکشن (بدون فاصله) بفرستید.",
            reply_markup=cancel_kb,
        )
        return

    try:
        await message.react([ReactionTypeEmoji(emoji=val)])
    except Exception as exc:
        await message.reply(
            (
                f"❌ Telegram rejected <code>{html.escape(val)}</code> as a reaction emoji.\n<i>{html.escape(str(exc))}</i>"
                if is_en
                else f"❌ تلگرام <code>{html.escape(val)}</code> را به عنوان ری‌اکشن نپذیرفت.\n<i>{html.escape(str(exc))}</i>"
            ),
            reply_markup=cancel_kb,
            parse_mode=ParseMode.HTML,
        )
        return

    set_start_reaction_override(val, configs_pool)
    _persist_configs()
    _clear_emoji_states(admin_id)
    text, kb = _build_start_reaction_view(lang)
    await message.reply(
        (f"✅ /start reaction set to {html.escape(val)}.\n\n" if is_en else f"✅ ری‌اکشن /start به {html.escape(val)} تغییر کرد.\n\n") + text,
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data == "emj_react_off")
@admin_only
async def emj_react_off(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    set_start_reaction_override("", configs_pool)
    _persist_configs()
    text, kb = _build_start_reaction_view(lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback, "Reaction disabled." if lang == "en" else "ری‌اکشن غیرفعال شد.")


@router.callback_query(F.data == "emj_react_reset")
@admin_only
async def emj_react_reset(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    set_start_reaction_override(None, configs_pool)
    _persist_configs()
    text, kb = _build_start_reaction_view(lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback, "Restored to default." if lang == "en" else "به پیش‌فرض بازگردانده شد.")


# ═══════════════════════════════════════════════════════════
# Reset All
# ═══════════════════════════════════════════════════════════

@router.callback_query(F.data == "emj_reset_all_confirm")
@admin_only
async def emj_reset_all_confirm(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    is_en = lang == "en"
    text = (
        "⚠️ <b>Reset All Emojis &amp; Stickers?</b>\n\n"
        "This will restore every premium emoji, sticker, and the <code>/start</code> reaction back to their built-in defaults."
        if is_en
        else "⚠️ <b>بازگردانی همه ایموجی‌ها و استیکرها؟</b>\n\n"
        "با تأیید این گزینه، همه ایموجی‌های پریمیوم، استیکرها و ری‌اکشن <code>/start</code> به حالت پیش‌فرض بازگردانده می‌شوند."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Yes, Reset All" if is_en else "✅ بله، بازگردانی همه",
                callback_data="emj_reset_all_exec",
                style="danger",
            ),
            InlineKeyboardButton(
                text="❌ Cancel" if is_en else "❌ لغو",
                callback_data="admin_emoji_sticker_menu",
            ),
        ]
    ])
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data == "emj_reset_all_exec")
@admin_only
async def emj_reset_all_exec(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    reset_all_emoji_sticker_overrides(configs_pool)
    _persist_configs()
    text, kb = _build_hub_view(lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(
        callback,
        "All defaults restored." if lang == "en" else "همه موارد به پیش‌فرض بازگردانده شدند.",
        alert=True,
    )
