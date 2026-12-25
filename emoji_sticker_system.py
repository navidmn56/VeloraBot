import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware, NextRequestMiddlewareType
from aiogram.enums import ParseMode
from aiogram.methods import (
    AnswerCallbackQuery,
    CopyMessage,
    EditMessageCaption,
    EditMessageText,
    SendAnimation,
    SendAudio,
    SendDocument,
    SendMessage,
    SendPhoto,
    SendVideo,
    SendVoice,
    TelegramMethod,
)
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    UNSET_PARSE_MODE,
)

logger = logging.getLogger(__name__)


PREMIUM_EMOJI_IDS: Dict[str, Optional[int]] = {
    'warning': 5447644880824181073,
    'danger': 5420323339723881652,
    'success': 5048892927288280410,
    'fail': 5974083768233760323,
    'cancel': 5974083768233760323,
    'check': 6269163801178804220,
    'access_denied': 5445350865776941647,
    'info': 6203791465471022369,
    'wallet': 5215420556089776398,
    'money': 5375296873982604963,
    'card': 5974575468974705730,
    'receipt': 5444856076954520455,
    'shopping_cart': 5431499171045581032,
    'discount': 6098435638527266289,
    'label': 5296348778012361146,
    'config': 5431736674147114227,
    'box': 5472335930549347896,
    'link': 5271604874419647061,
    'qr': 5443021125191739647,
    'user': 5440764424820377609,
    'user1': 5262690351969215936,
    'users': 5453957997418004470,
    'invite': 5251601734253421368,
    'id': 5965485570124681987,
    'order_id': 6323600780783781848,
    'time': 5451732530048802485,
    'timer': 5413704112220949842,
    'calendar': 5834822129425584578,
    'hourglass': 6071317996704370355,
    'loading': 5334675996714999970,
    'reload': 5408891085969700325,
    'cpu': 5431376038628171216,
    'ram': 5237799019329105246,
    'disk': 5462956611033117422,
    'net_up': 5449683594425410231,
    'net_down': 5451675802120764617,
    'upload': 5783105032350076195,
    'download': 5443127283898405358,
    'note': 5334882760735598374,
    'chat': 5440889232275036277,
    'hint': 5472146462362048818,
    'light': 5328175963144466763,
    'star': 5451636889717062286,
    'rocket': 5445284980978621387,
    'gift': 5199749070830197566,
    'globe': 5447410659077661506,
    'language': 4974345716802519903,
    'robot': 5310170944843579391,
    'test': 5411512278740640309,
    'amar': 5231200819986047254,
    'cubes': 5226513232549664618,
    'count': 5226702984204797593,
    'email': 5253742260054409879,
    'anime': 5382310787505221582,
    # ایموجی‌های بدون آیدی اختصاصی (در صورت افزودن ID در آینده به‌صورت خودکار فعال می‌شوند)
    'primary': None,
    'admin': None,
    'back': None,
    'home': None,
    'plus': None,
    'minus': None,
    'next': None,
    'previous': None,
    'lock': None,
    'unlock': None,
    'key': None,
    'bell': None,
    'search': None,
    'fire': None,
    'shield': None,
    'new': None,
    'pin': None,
    'folder': None,
    'trash': None,
    'ban': None,
    'exit': None,
    'renew': None,
    'server': None,
    'ticket': None,
    'target': None,
    'broadcast': None,
    'edit': None,
    'clean': None,
}

# نگاشت ایموجی‌های استاندارد به کلیدهای سیستم پریمیوم ایموجی
EMOJI_TO_PREMIUM_KEY: Dict[str, str] = {
    '⚠️': 'warning',
    '⚠': 'warning',
    '🚨': 'danger',
    '✅': 'success',
    '❌': 'fail',
    '☑️': 'check',
    '☑': 'check',
    '✔️': 'check',
    '✔': 'check',
    '⛔': 'access_denied',
    '🚫': 'ban',
    'ℹ️': 'info',
    'ℹ': 'info',
    '👛': 'wallet',
    '💰': 'money',
    '💵': 'money',
    '💳': 'card',
    '🧾': 'receipt',
    '📸': 'receipt',
    '🛒': 'shopping_cart',
    '🏷️': 'discount',
    '🏷': 'discount',
    '🔖': 'label',
    '📦': 'box',
    '🔗': 'link',
    '📱': 'qr',
    '📲': 'qr',
    '👤': 'user',
    '📛': 'user1',
    '👥': 'users',
    '🤝': 'invite',
    '🆔': 'id',
    '🕒': 'time',
    '🕐': 'time',
    '🕑': 'time',
    '🕓': 'time',
    '🕔': 'time',
    '🕕': 'time',
    '🕖': 'time',
    '🕗': 'time',
    '🕘': 'time',
    '🕙': 'time',
    '🕚': 'time',
    '🕛': 'time',
    '⏰': 'time',
    '⏱️': 'timer',
    '⏱': 'timer',
    '⏲️': 'timer',
    '⏲': 'timer',
    '📅': 'calendar',
    '⏳': 'hourglass',
    '⌛': 'hourglass',
    '🔹': 'loading',
    '🔄': 'reload',
    '🔁': 'reload',
    '♻️': 'reload',
    '♻': 'reload',
    '💻': 'cpu',
    '🖥️': 'cpu',
    '🖥': 'cpu',
    '⚙️': 'cpu',
    '⚙': 'cpu',
    '🧠': 'ram',
    '💾': 'disk',
    '💿': 'disk',
    '⬆️': 'net_up',
    '⬆': 'net_up',
    '⬇️': 'net_down',
    '⬇': 'net_down',
    '📤': 'upload',
    '📥': 'download',
    '📝': 'note',
    '📋': 'note',
    '📄': 'note',
    '💬': 'chat',
    '💡': 'hint',
    '✨': 'light',
    '⭐': 'star',
    '🌟': 'star',
    '🚀': 'rocket',
    '🎁': 'gift',
    '🎉': 'gift',
    '🌐': 'globe',
    '📡': 'globe',
    '🤖': 'robot',
    '🧪': 'test',
    '📊': 'amar',
    '📈': 'amar',
    '📉': 'amar',
    '🧊': 'cubes',
    '🔢': 'count',
    '📧': 'email',
    '📨': 'email',
    '✉️': 'email',
    '✉': 'email',
    '📩': 'email',
    '📭': 'email',
    '📬': 'email',
    # کلیدهای فعلاً بدون آیدی (همچنان از فیلتر عبور می‌کنند و در صورت تعریف ID فعال می‌شوند)
    '👑': 'admin',
    '🔙': 'back',
    '🏠': 'home',
    '➕': 'plus',
    '➖': 'minus',
    '➡️': 'next',
    '➡': 'next',
    '⬅️': 'previous',
    '⬅': 'previous',
    '🔒': 'lock',
    '🔓': 'unlock',
    '🔑': 'key',
    '🔔': 'bell',
    '🔍': 'search',
    '🔥': 'fire',
    '🛡️': 'shield',
    '🛡': 'shield',
    '🆕': 'new',
    '📌': 'pin',
    '📂': 'folder',
    '📁': 'folder',
    '🗑️': 'trash',
    '🗑': 'trash',
    '🚪': 'exit',
    '🎫': 'ticket',
    '🎯': 'target',
    '📣': 'broadcast',
    '📢': 'broadcast',
    '✏️': 'edit',
    '✏': 'edit',
    '🧹': 'clean',
}

_TG_EMOJI_TAG_RE = re.compile(r'<tg-emoji\b[^>]*>(.*?)</tg-emoji>', re.IGNORECASE | re.DOTALL)
_HTML_TAG_OR_TEXT_RE = re.compile(r'(<[^>]+>)')
_EMOJI_KEYS_SORTED = sorted(EMOJI_TO_PREMIUM_KEY.keys(), key=len, reverse=True)
_EMOJI_SCAN_RE = re.compile('|'.join(re.escape(e) for e in _EMOJI_KEYS_SORTED))

_MAX_CUSTOM_EMOJI_ENTITIES = 90

STICKER_IDS = {
    'welcome': 'CAACAgQAAxkBAAERYvFqLYSw1e7mqt0LreZQ5iAXYLYgwQACmRIAAnZ5WVFtqjwTk98wTTwE',
    'halloween': 'CAACAgIAAxkBAAESI_Jq5i2BFCUOaY6qP7yuNzGyTU7Y7gACQAEAAladvQps6VtALEnWJT0E',
    'success': 'CAACAgIAAxkBAAERYvNqLYUtRvn80WovxY4pmS_w0Gl4IAAC_gADVp29CtoEYTAu-df_PAQ',
    'error': 'CAACAgIAAxkBAAEB',
    'payment': 'CAACAgQAAxkBAAERYvVqLYW--BzhGTmOkLiUrL0Nqi0IewAC9BMAAkziGVLzMxdaDdc2ojwE',
    'config': 'CAACAgEAAxkBAAERYxpqLZ_BdzW1SHvfF8lclSlkQ2bkDwACEgAD-wn4TyfquP1sDazXPAQ',
    'balance_insufficient': 'CAACAgIAAxkBAAERYxhqLZ-DqmtKnvuOezC6qxlmw3JxrgACQxgAArbIKUh1S6tFvSw1WDwE',
    'balance_added': 'CAACAgQAAxkBAAERYv9qLYkLt5qnysZ7WfDLVK6xvYZvjwACZBEAAtZJ0FFLoFGBKZ7uXzwE',
    'order_created': 'CAACAgIAAxkBAAEB',
    'order_approved': 'CAACAgIAAxkBAAERYvNqLYUtRvn80WovxY4pmS_w0Gl4IAAC_gADVp29CtoEYTAu-df_PAQ',
    'order_rejected': 'CAACAgIAAxkBAAERYtdqLYNgjzOUQi8uRFj-ZxHiOhEZvwACRh4AAvyUOEnTIzZfgD7FIDwE',
    'referral': 'CAACAgQAAxkBAAERYvtqLYdkDe9oPhYCCzd5jRmj9eo-tgAC6xQAAndYgVIvZzhm7RBW9jwE',
    'warning': 'CAACAgIAAxkBAAEB',
    'gift': 'CAACAgIAAxkBAAEB',
    'robot': 'CAACAgQAAxkBAAER3Odqnd93G152g-w4Q6ydGd74vbHRegACyxQAAn7WaFEz_uHI6TxiXz0E',
    'money': 'CAACAgQAAxkBAAERYv1qLYg2VGtarsPxg7UUuJE5cJwsxgACbRIAAkMYUVBj6dJT6kRbJjwE',
    'cart': 'CAACAgIAAxkBAAEB',
}

# ─── Immutable default snapshots & runtime override configuration ───
DEFAULT_PREMIUM_EMOJI_IDS: Dict[str, Optional[int]] = dict(PREMIUM_EMOJI_IDS)
DEFAULT_STICKER_IDS: Dict[str, str] = dict(STICKER_IDS)

STICKER_DISABLED_SENTINEL = "__OFF__"
PLACEHOLDER_STICKER_IDS = frozenset({"", "CAACAgIAAxkBAAEB"})

_UNSET = object()
_START_REACTION_OVERRIDE: Any = _UNSET

PREMIUM_EMOJI_CATEGORIES: List[Dict[str, Any]] = [
    {
        "id": "status",
        "icon": "🚦",
        "fa": "وضعیت و هشدار",
        "en": "Status & Alerts",
        "keys": [
            "warning", "danger", "success", "fail", "cancel", "check",
            "access_denied", "ban", "info", "shield", "bell", "hint",
        ],
    },
    {
        "id": "finance",
        "icon": "💰",
        "fa": "مالی و خرید",
        "en": "Finance & Shop",
        "keys": [
            "wallet", "money", "card", "receipt", "shopping_cart", "discount",
            "label", "gift", "order_id", "new", "fire",
        ],
    },
    {
        "id": "service",
        "icon": "⚙️",
        "fa": "سرویس و سرور",
        "en": "Services & Server",
        "keys": [
            "config", "box", "link", "qr", "globe", "server", "renew",
            "cpu", "ram", "disk", "net_up", "net_down", "upload", "download",
            "reload", "loading",
        ],
    },
    {
        "id": "users",
        "icon": "👥",
        "fa": "کاربران و ارتباط",
        "en": "Users & Support",
        "keys": [
            "user", "user1", "users", "invite", "id", "admin",
            "robot", "chat", "ticket", "email", "broadcast", "language",
        ],
    },
    {
        "id": "stats",
        "icon": "📊",
        "fa": "زمان و آمار",
        "en": "Time & Stats",
        "keys": [
            "time", "timer", "calendar", "hourglass", "amar",
            "cubes", "count", "test", "target",
        ],
    },
    {
        "id": "ui",
        "icon": "🧭",
        "fa": "ناوبری و عمومی",
        "en": "Navigation & UI",
        "keys": [
            "rocket", "star", "light", "note", "anime", "primary",
            "back", "home", "plus", "minus", "next", "previous",
            "lock", "unlock", "key", "search", "pin", "folder",
            "trash", "exit", "edit", "clean",
        ],
    },
]

# Maps each key to (fallback_unicode_emoji, fa_label, en_label)
PREMIUM_EMOJI_LABELS: Dict[str, Tuple[str, str, str]] = {
    # status
    "warning": ("⚠️", "هشدار", "Warning"),
    "danger": ("🚨", "خطر / مهم", "Danger"),
    "success": ("✅", "موفقیت", "Success"),
    "fail": ("❌", "خطا / رد", "Fail"),
    "cancel": ("❌", "لغو", "Cancel"),
    "check": ("✔️", "تأیید", "Check"),
    "access_denied": ("⛔", "دسترسی مسدود", "Access Denied"),
    "ban": ("🚫", "ممنوع / بن", "Ban"),
    "info": ("ℹ️", "اطلاعات", "Info"),
    "shield": ("🛡️", "سپر / امنیت", "Shield"),
    "bell": ("🔔", "اعلان", "Bell"),
    "hint": ("💡", "نکته / راهنما", "Hint"),
    # finance
    "wallet": ("👛", "کیف پول", "Wallet"),
    "money": ("💰", "مبلغ / پول", "Money"),
    "card": ("💳", "کارت بانکی", "Bank Card"),
    "receipt": ("🧾", "رسید / فیش", "Receipt"),
    "shopping_cart": ("🛒", "سبد خرید", "Shopping Cart"),
    "discount": ("🏷️", "تخفیف", "Discount"),
    "label": ("🔖", "برچسب", "Label"),
    "gift": ("🎁", "هدیه", "Gift"),
    "order_id": ("🆔", "شماره سفارش", "Order ID"),
    "new": ("🆕", "جدید", "New"),
    "fire": ("🔥", "داغ / ویژه", "Fire"),
    # service
    "config": ("⚙️", "کانفیگ", "Config"),
    "box": ("📦", "بسته / پکیج", "Box / Package"),
    "link": ("🔗", "لینک", "Link"),
    "qr": ("📱", "کد QR", "QR Code"),
    "globe": ("🌐", "شبکه / لوکیشن", "Globe"),
    "server": ("🖥️", "سرور", "Server"),
    "renew": ("🔄", "تمدید", "Renew"),
    "cpu": ("💻", "پردازنده (CPU)", "CPU"),
    "ram": ("🧠", "حافظه (RAM)", "RAM"),
    "disk": ("💾", "دیسک", "Disk"),
    "net_up": ("⬆️", "آپلود شبکه", "Net Up"),
    "net_down": ("⬇️", "دانلود شبکه", "Net Down"),
    "upload": ("📤", "آپلود", "Upload"),
    "download": ("📥", "دانلود", "Download"),
    "reload": ("🔄", "بازنشانی / رفرش", "Reload"),
    "loading": ("🔹", "در حال بارگذاری", "Loading"),
    # users
    "user": ("👤", "کاربر", "User"),
    "user1": ("📛", "نام کاربر", "User Name"),
    "users": ("👥", "کاربران", "Users"),
    "invite": ("🤝", "دعوت / رفرال", "Invite / Referral"),
    "id": ("🆔", "شناسه (ID)", "ID"),
    "admin": ("👑", "ادمین", "Admin"),
    "robot": ("🤖", "ربات / هوش مصنوعی", "Robot / AI"),
    "chat": ("💬", "چت / پیام", "Chat"),
    "ticket": ("🎫", "تیکت پشتیبانی", "Ticket"),
    "email": ("📧", "ایمیل / نام کاربری", "Email"),
    "broadcast": ("📣", "پیام همگانی", "Broadcast"),
    "language": ("🌐", "زبان", "Language"),
    # stats
    "time": ("🕒", "زمان / ساعت", "Time"),
    "timer": ("⏱️", "تایمر", "Timer"),
    "calendar": ("📅", "تاریخ / تقویم", "Calendar"),
    "hourglass": ("⏳", "انتظار", "Hourglass"),
    "amar": ("📊", "آمار / نمودار", "Stats"),
    "cubes": ("🧊", "حجم / بسته‌ها", "Cubes / Volume"),
    "count": ("🔢", "تعداد", "Count"),
    "test": ("🧪", "سرویس تست", "Test Service"),
    "target": ("🎯", "هدف", "Target"),
    # ui
    "rocket": ("🚀", "موشک / منوی اصلی", "Rocket / Main"),
    "star": ("⭐", "ستاره / امتیاز", "Star"),
    "light": ("✨", "درخشش", "Sparkles"),
    "note": ("📝", "یادداشت / توضیحات", "Note"),
    "anime": ("✨", "انیمه / فانتزی", "Anime"),
    "primary": ("🔹", "اصلی / نشانگر", "Primary"),
    "back": ("🔙", "بازگشت", "Back"),
    "home": ("🏠", "خانه", "Home"),
    "plus": ("➕", "افزودن", "Plus"),
    "minus": ("➖", "کاستن", "Minus"),
    "next": ("➡️", "بعدی", "Next"),
    "previous": ("⬅️", "قبلی", "Previous"),
    "lock": ("🔒", "قفل", "Lock"),
    "unlock": ("🔓", "باز کردن قفل", "Unlock"),
    "key": ("🔑", "کلید", "Key"),
    "search": ("🔍", "جستجو", "Search"),
    "pin": ("📌", "پین", "Pin"),
    "folder": ("📂", "پوشه", "Folder"),
    "trash": ("🗑️", "حذف / سطل", "Trash"),
    "exit": ("🚪", "خروج", "Exit"),
    "edit": ("✏️", "ویرایش", "Edit"),
    "clean": ("🧹", "پاکسازی", "Clean"),
}

# Maps each sticker key to (icon, fa_label, en_label)
STICKER_LABELS: Dict[str, Tuple[str, str, str]] = {
    "welcome": ("👋", "خوش‌آمدگویی (عمومی)", "Welcome (General)"),
    "halloween": ("🚀", "استیکر استارت ربات (/start)", "Start Command Sticker (/start)"),
    "success": ("✅", "موفقیت", "Success"),
    "error": ("❌", "خطا", "Error"),
    "payment": ("💳", "پرداخت / فاکتور", "Payment / Invoice"),
    "config": ("⚙️", "ارسال کانفیگ", "Config Delivery"),
    "balance_insufficient": ("💸", "موجودی ناکافی", "Insufficient Balance"),
    "balance_added": ("💰", "افزایش موجودی", "Balance Added"),
    "order_created": ("🛒", "ثبت سفارش جدید", "Order Created"),
    "order_approved": ("🎉", "تأیید سفارش", "Order Approved"),
    "order_rejected": ("🚫", "رد سفارش", "Order Rejected"),
    "referral": ("🤝", "پاداش معرفی (رفرال)", "Referral Bonus"),
    "warning": ("⚠️", "هشدار", "Warning"),
    "gift": ("🎁", "هدیه", "Gift"),
    "robot": ("🤖", "هوش مصنوعی / پشتیبانی هوشمند", "AI Support Robot"),
    "money": ("💵", "شارژ کیف پول / پول", "Wallet Top-up / Money"),
    "cart": ("🛍️", "سبد خرید", "Shopping Cart"),
}


def get_category_emoji_keys(cat_id: str) -> List[str]:
    """Return ordered premium emoji keys for a category or virtual filter."""
    known_categorized = set()
    cat_map: Dict[str, List[str]] = {}
    for cat in PREMIUM_EMOJI_CATEGORIES:
        valid_keys = [k for k in cat["keys"] if k in PREMIUM_EMOJI_IDS]
        cat_map[cat["id"]] = valid_keys
        known_categorized.update(valid_keys)

    # Ensure any newly added key is always visible under "ui"
    extra_keys = [k for k in PREMIUM_EMOJI_IDS if k not in known_categorized]
    if extra_keys:
        cat_map.setdefault("ui", []).extend(extra_keys)

    if cat_id == "all":
        return list(PREMIUM_EMOJI_IDS.keys())
    if cat_id == "active":
        return [k for k, v in PREMIUM_EMOJI_IDS.items() if v]
    if cat_id == "unset":
        return [k for k, v in PREMIUM_EMOJI_IDS.items() if not v]
    if cat_id == "custom":
        return [k for k, v in PREMIUM_EMOJI_IDS.items() if v != DEFAULT_PREMIUM_EMOJI_IDS.get(k)]
    return list(cat_map.get(cat_id, []))


def get_mapped_standard_emojis(key: str) -> List[str]:
    """Return deduplicated standard emojis mapped to the given premium emoji key."""
    seen_base = set()
    result: List[str] = []
    for em, mapped_key in EMOJI_TO_PREMIUM_KEY.items():
        if mapped_key != key:
            continue
        base = em.replace("\ufe0f", "")
        if base in seen_base:
            continue
        seen_base.add(base)
        result.append(em)
    return result


def is_valid_sticker_id(sticker_id: Optional[str]) -> bool:
    """Return True if sticker_id is a usable Telegram sticker file_id (not empty/placeholder/off)."""
    if not isinstance(sticker_id, str):
        return False
    sid = sticker_id.strip()
    if len(sid) < 20:
        return False
    if sid in PLACEHOLDER_STICKER_IDS or sid == STICKER_DISABLED_SENTINEL:
        return False
    return True


def get_start_reaction_emoji() -> str:
    """Return the active /start reaction emoji (runtime override or config default)."""
    if _START_REACTION_OVERRIDE is not _UNSET:
        return str(_START_REACTION_OVERRIDE or "")
    try:
        from config import START_REACTION_EMOJI
        return str(START_REACTION_EMOJI or "")
    except Exception:
        return ""


def _ensure_overrides_bucket(configs_pool: dict) -> dict:
    bucket = configs_pool.get("emoji_sticker_overrides")
    if not isinstance(bucket, dict):
        bucket = {}
        configs_pool["emoji_sticker_overrides"] = bucket
    if not isinstance(bucket.get("premium_emojis"), dict):
        bucket["premium_emojis"] = {}
    if not isinstance(bucket.get("stickers"), dict):
        bucket["stickers"] = {}
    return bucket


def set_premium_emoji_override(key: str, emoji_id: Optional[int], configs_pool: dict) -> None:
    """Set or disable a premium emoji ID in place and record override in configs_pool."""
    if key not in PREMIUM_EMOJI_IDS:
        raise KeyError(f"Unknown premium emoji key: {key}")
    normalized: Optional[int] = int(emoji_id) if emoji_id is not None else None
    PREMIUM_EMOJI_IDS[key] = normalized
    bucket = _ensure_overrides_bucket(configs_pool)
    if normalized == DEFAULT_PREMIUM_EMOJI_IDS.get(key):
        bucket["premium_emojis"].pop(key, None)
    else:
        bucket["premium_emojis"][key] = normalized


def reset_premium_emoji(key: str, configs_pool: dict) -> None:
    """Restore a single premium emoji key to its default value in place."""
    if key not in PREMIUM_EMOJI_IDS:
        raise KeyError(f"Unknown premium emoji key: {key}")
    PREMIUM_EMOJI_IDS[key] = DEFAULT_PREMIUM_EMOJI_IDS.get(key)
    bucket = _ensure_overrides_bucket(configs_pool)
    bucket["premium_emojis"].pop(key, None)


def set_sticker_override(key: str, sticker_id: str, configs_pool: dict) -> None:
    """Set a sticker file_id (or '', STICKER_DISABLED_SENTINEL) in place and record in configs_pool."""
    if key not in STICKER_IDS:
        raise KeyError(f"Unknown sticker key: {key}")
    val = str(sticker_id)
    STICKER_IDS[key] = val
    bucket = _ensure_overrides_bucket(configs_pool)
    if val == DEFAULT_STICKER_IDS.get(key, ""):
        bucket["stickers"].pop(key, None)
    else:
        bucket["stickers"][key] = val


def reset_sticker(key: str, configs_pool: dict) -> None:
    """Restore a single sticker key to its default file_id in place."""
    if key not in STICKER_IDS:
        raise KeyError(f"Unknown sticker key: {key}")
    STICKER_IDS[key] = DEFAULT_STICKER_IDS.get(key, "")
    bucket = _ensure_overrides_bucket(configs_pool)
    bucket["stickers"].pop(key, None)


def set_start_reaction_override(emoji: Optional[str], configs_pool: dict) -> None:
    """Set, disable (''), or reset (None) the /start reaction emoji."""
    global _START_REACTION_OVERRIDE
    bucket = _ensure_overrides_bucket(configs_pool)
    if emoji is None:
        _START_REACTION_OVERRIDE = _UNSET
        bucket.pop("start_reaction_emoji", None)
    else:
        val = str(emoji)
        _START_REACTION_OVERRIDE = val
        bucket["start_reaction_emoji"] = val


def reset_all_emoji_sticker_overrides(configs_pool: dict) -> None:
    """Restore all premium emojis, stickers, and /start reaction to defaults in place."""
    global _START_REACTION_OVERRIDE
    PREMIUM_EMOJI_IDS.clear()
    PREMIUM_EMOJI_IDS.update(DEFAULT_PREMIUM_EMOJI_IDS)
    STICKER_IDS.clear()
    STICKER_IDS.update(DEFAULT_STICKER_IDS)
    _START_REACTION_OVERRIDE = _UNSET
    configs_pool["emoji_sticker_overrides"] = {"premium_emojis": {}, "stickers": {}}


def apply_emoji_sticker_overrides_from_configs(configs_pool: dict) -> None:
    """Reset runtime dicts to defaults in place, then apply persisted overrides from configs_pool."""
    global _START_REACTION_OVERRIDE
    PREMIUM_EMOJI_IDS.clear()
    PREMIUM_EMOJI_IDS.update(DEFAULT_PREMIUM_EMOJI_IDS)
    STICKER_IDS.clear()
    STICKER_IDS.update(DEFAULT_STICKER_IDS)
    _START_REACTION_OVERRIDE = _UNSET

    if not isinstance(configs_pool, dict):
        return
    bucket = configs_pool.get("emoji_sticker_overrides")
    if not isinstance(bucket, dict):
        return

    pe_overrides = bucket.get("premium_emojis")
    if isinstance(pe_overrides, dict):
        for k, v in pe_overrides.items():
            if k not in PREMIUM_EMOJI_IDS:
                continue
            if v is None:
                PREMIUM_EMOJI_IDS[k] = None
            else:
                try:
                    eid = int(v)
                    if eid > 0:
                        PREMIUM_EMOJI_IDS[k] = eid
                except (TypeError, ValueError):
                    continue

    st_overrides = bucket.get("stickers")
    if isinstance(st_overrides, dict):
        for k, v in st_overrides.items():
            if k not in STICKER_IDS:
                continue
            if isinstance(v, str):
                STICKER_IDS[k] = v

    if "start_reaction_emoji" in bucket and isinstance(bucket["start_reaction_emoji"], str):
        _START_REACTION_OVERRIDE = bucket["start_reaction_emoji"]


def get_emoji_sticker_stats(configs_pool: Optional[dict] = None) -> Dict[str, Any]:
    """Return summary counts for the emoji & sticker admin hub."""
    total_emojis = len(PREMIUM_EMOJI_IDS)
    active_emojis = sum(1 for v in PREMIUM_EMOJI_IDS.values() if v)
    custom_emojis = sum(
        1 for k, v in PREMIUM_EMOJI_IDS.items() if v != DEFAULT_PREMIUM_EMOJI_IDS.get(k)
    )
    total_stickers = len(STICKER_IDS)
    active_stickers = sum(1 for v in STICKER_IDS.values() if is_valid_sticker_id(v))
    custom_stickers = sum(
        1 for k, v in STICKER_IDS.items() if v != DEFAULT_STICKER_IDS.get(k, "")
    )
    disabled_stickers = sum(
        1 for v in STICKER_IDS.values() if v == STICKER_DISABLED_SENTINEL
    )
    return {
        "total_emojis": total_emojis,
        "active_emojis": active_emojis,
        "custom_emojis": custom_emojis,
        "total_stickers": total_stickers,
        "active_stickers": active_stickers,
        "custom_stickers": custom_stickers,
        "disabled_stickers": disabled_stickers,
        "start_reaction": get_start_reaction_emoji(),
        "start_reaction_custom": _START_REACTION_OVERRIDE is not _UNSET,
    }


def premium_emoji(name: str, fallback: str = "📌") -> str:
    """بازگرداندن تگ پریمیوم ایموجی در صورت تعریف شدن ID یا ایموجی استاندارد در غیر این صورت."""
    emoji_id = PREMIUM_EMOJI_IDS.get(name)
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>' if emoji_id else fallback


def strip_tg_emoji_tags(text: Optional[str]) -> Optional[str]:
    """حذف ایمن تگ‌های <tg-emoji> و حفظ ایموجی جایگزین برای دکمه‌ها، الرت‌ها و متن ساده."""
    if not text or "<tg-emoji" not in text.lower():
        return text
    return _TG_EMOJI_TAG_RE.sub(r"\1", text)


def apply_premium_emojis(text: Optional[str], max_entities: int = _MAX_CUSTOM_EMOJI_ENTITIES) -> Optional[str]:
    """
    فیلتر سراسری پریمیوم‌سازی ایموجی‌ها در پیام‌های HTML:
    - تگ‌های <tg-emoji> موجود را دست‌نخورده نگه می‌دارد (بدون دوباره‌پیچیدن).
    - محتوای داخل <code> و <pre> و اتریبیوت تگ‌های HTML را تغییر نمی‌دهد.
    - همه ایموجی‌ها را از فیلتر premium_emoji عبور می‌دهد؛ اگر در PREMIUM_EMOJI_IDS آیدی داشته باشند
      تبدیل به <tg-emoji> می‌شوند و اگر نداشته باشند (یا None باشند) همان ایموجی اصلی باقی می‌ماند.
    - سقف موجودیت‌های تلگرام (max_entities) را رعایت می‌کند.
    """
    if not text:
        return text

    existing_count = len(re.findall(r'<tg-emoji\b', text, flags=re.IGNORECASE))
    budget = max(0, max_entities - existing_count)

    parts = _HTML_TAG_OR_TEXT_RE.split(text)
    out: List[str] = []
    code_depth = 0
    pre_depth = 0
    tg_emoji_depth = 0

    for part in parts:
        if not part:
            continue
        if part.startswith("<") and part.endswith(">"):
            tag_lower = part.lower()
            if tag_lower.startswith("<code") and (len(tag_lower) == 5 or tag_lower[5] in (" ", ">", "/")):
                if not tag_lower.endswith("/>"):
                    code_depth += 1
            elif tag_lower.startswith("</code"):
                code_depth = max(0, code_depth - 1)
            elif tag_lower.startswith("<pre") and (len(tag_lower) == 4 or tag_lower[4] in (" ", ">", "/")):
                if not tag_lower.endswith("/>"):
                    pre_depth += 1
            elif tag_lower.startswith("</pre"):
                pre_depth = max(0, pre_depth - 1)
            elif tag_lower.startswith("<tg-emoji") and (len(tag_lower) == 9 or tag_lower[9] in (" ", ">", "/")):
                if not tag_lower.endswith("/>"):
                    tg_emoji_depth += 1
            elif tag_lower.startswith("</tg-emoji"):
                tg_emoji_depth = max(0, tg_emoji_depth - 1)
            out.append(part)
            continue

        if code_depth > 0 or pre_depth > 0 or tg_emoji_depth > 0 or budget <= 0:
            out.append(part)
            continue

        def _replace_match(m: re.Match) -> str:
            nonlocal budget
            if budget <= 0:
                return m.group(0)
            start, end = m.span()
            # پرهیز از دستکاری دنباله‌های ترکیبی ZWJ یا کلیدی keycap
            if (start > 0 and part[start - 1] == "\u200d") or (
                end < len(part) and part[end] in ("\u200d", "\u20e3")
            ):
                return m.group(0)
            em = m.group(0)
            key = EMOJI_TO_PREMIUM_KEY.get(em)
            if not key:
                return em
            rendered = premium_emoji(key, em)
            if rendered != em:
                budget -= 1
            return rendered

        out.append(_EMOJI_SCAN_RE.sub(_replace_match, part))

    return "".join(out)


def sanitize_reply_markup_emojis(reply_markup: Any) -> Any:
    """اطمینان از نبود تگ‌های <tg-emoji> در متن دکمه‌های شیشه‌ای و ریپلای کیبورد."""
    if isinstance(reply_markup, InlineKeyboardMarkup):
        changed = False
        new_rows: List[List[InlineKeyboardButton]] = []
        for row in reply_markup.inline_keyboard:
            new_row: List[InlineKeyboardButton] = []
            for btn in row:
                btn_text = getattr(btn, "text", None)
                if isinstance(btn_text, str) and "<tg-emoji" in btn_text.lower():
                    cleaned = strip_tg_emoji_tags(btn_text) or btn_text
                    new_row.append(btn.model_copy(update={"text": cleaned}))
                    changed = True
                else:
                    new_row.append(btn)
            new_rows.append(new_row)
        return InlineKeyboardMarkup(inline_keyboard=new_rows) if changed else reply_markup

    if isinstance(reply_markup, ReplyKeyboardMarkup):
        changed = False
        new_rows_r: List[List[KeyboardButton]] = []
        for row in reply_markup.keyboard:
            new_row_r: List[KeyboardButton] = []
            for btn in row:
                btn_text = getattr(btn, "text", None)
                if isinstance(btn_text, str) and "<tg-emoji" in btn_text.lower():
                    cleaned = strip_tg_emoji_tags(btn_text) or btn_text
                    new_row_r.append(btn.model_copy(update={"text": cleaned}))
                    changed = True
                else:
                    new_row_r.append(btn)
            new_rows_r.append(new_row_r)
        return reply_markup.model_copy(update={"keyboard": new_rows_r}) if changed else reply_markup

    return reply_markup


def _is_html_parse_mode(bot: Bot, method: TelegramMethod[Any]) -> bool:
    pm = getattr(method, "parse_mode", None)
    if pm == UNSET_PARSE_MODE:
        pm = getattr(getattr(bot, "default", None), "parse_mode", None)
    if pm == ParseMode.HTML:
        return True
    if isinstance(pm, str) and pm.strip().upper() == "HTML":
        return True
    return False


_TEXT_METHOD_TYPES = (SendMessage, EditMessageText)
_CAPTION_METHOD_TYPES = (
    EditMessageCaption,
    SendPhoto,
    SendDocument,
    SendVideo,
    SendAnimation,
    SendAudio,
    SendVoice,
    CopyMessage,
)


class PremiumEmojiMiddleware(BaseRequestMiddleware):
    """
    میدل‌ویر سطح سشن Aiogram برای اعمال یکپارچه فیلتر پریمیوم ایموجی روی پیام‌های HTML
    و پاکسازی قطعی تگ‌های <tg-emoji> در پیام‌های غیر-HTML، دکمه‌ها و الرت‌ها (callback.answer).
    """

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[Any],
        bot: Bot,
        method: TelegramMethod[Any],
    ) -> Any:
        try:
            updates: Dict[str, Any] = {}

            if isinstance(method, AnswerCallbackQuery):
                if isinstance(method.text, str) and "<tg-emoji" in method.text.lower():
                    updates["text"] = strip_tg_emoji_tags(method.text)
            else:
                markup = getattr(method, "reply_markup", None)
                if markup is not None:
                    clean_markup = sanitize_reply_markup_emojis(markup)
                    if clean_markup is not markup:
                        updates["reply_markup"] = clean_markup

                is_html = _is_html_parse_mode(bot, method)

                if isinstance(method, _TEXT_METHOD_TYPES) and isinstance(method.text, str):
                    has_entities = bool(getattr(method, "entities", None))
                    if is_html and not has_entities:
                        transformed = apply_premium_emojis(method.text)
                        if transformed != method.text:
                            updates["text"] = transformed
                    elif not is_html and "<tg-emoji" in method.text.lower():
                        updates["text"] = strip_tg_emoji_tags(method.text)

                elif isinstance(method, _CAPTION_METHOD_TYPES) and isinstance(method.caption, str):
                    has_entities = bool(getattr(method, "caption_entities", None))
                    if is_html and not has_entities:
                        transformed = apply_premium_emojis(method.caption)
                        if transformed != method.caption:
                            updates["caption"] = transformed
                    elif not is_html and "<tg-emoji" in method.caption.lower():
                        updates["caption"] = strip_tg_emoji_tags(method.caption)

            if updates:
                method = method.model_copy(update=updates)
        except Exception as exc:
            logger.debug("PremiumEmojiMiddleware skipped transform due to error: %s", exc)

        return await make_request(bot, method)


def install_premium_emoji_middleware(bot: Optional[Bot]) -> bool:
    """نصب امن میدل‌ویر فیلتر پریمیوم ایموجی روی سشن بات بدون تکرار."""
    if bot is None or getattr(bot, "session", None) is None:
        return False
    mw_list = getattr(bot.session, "middleware", None)
    if mw_list is None:
        return False
    for existing in mw_list:
        if isinstance(existing, PremiumEmojiMiddleware):
            return False
    bot.session.middleware(PremiumEmojiMiddleware())
    return True


async def send_sticker(
    bot: Any,
    chat_id: int,
    sticker_key: str,
    fallback_emoji: str = "📌",
    reply_markup: Any = None,
    logger: Any = None,
) -> bool:
    sticker_id = STICKER_IDS.get(sticker_key)

    if sticker_id == STICKER_DISABLED_SENTINEL:
        if reply_markup is not None:
            await bot.send_message(chat_id, fallback_emoji, reply_markup=reply_markup)
        return False

    if is_valid_sticker_id(sticker_id):
        try:
            if reply_markup is not None:
                await bot.send_sticker(chat_id, sticker_id, reply_markup=reply_markup)
            else:
                await bot.send_sticker(chat_id, sticker_id)
            return True
        except Exception as e:
            if logger is not None:
                logger.warning(f"Error sending sticker {sticker_key}: {e}")

    if reply_markup is not None:
        await bot.send_message(chat_id, fallback_emoji, reply_markup=reply_markup)
    else:
        await bot.send_message(chat_id, fallback_emoji)
    return False
