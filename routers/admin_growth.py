"""
routers/admin_growth.py
-----------------------
مرکز رشد و فروش ادمین (Conversion & Growth Hub):
- داشبورد قیف تبدیل (۷ روز، ۳۰ روز، کل) همراه با سگمنت‌های زنده
- کنترل کامل تمام قابلیت‌های تجربه خرید و اعتمادسازی (۱۰ قابلیت بدون هزینه)
- کنترل کامل تمام اتوماسیون‌های تبدیل (تست رایگان، سبد رهاشده، بازدید، بازگشت مشتری)
- کنترل کامل تمام مشوق‌های مالی (۹ مشوق با قانون عدم جمع تخفیف و خاموشی یک‌کلیک)
- راهنمای سریع ادمین و اجرای دستی چرخه بررسی
- سازنده دیپ‌لینک‌های کمپین فروش و تبلیغات
"""

from __future__ import annotations

import html
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.types import (
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from database import READY_PACKAGES, configs_pool, now_tehran_iso
from services.conversion_engine import (
    compute_conversion_funnel_stats,
    get_conversion_settings,
    get_segment_user_ids,
    reset_conversion_settings,
    run_conversion_engine_cycle,
    update_conversion_settings,
)
from strings import t
from user_manager import COUPONS, get_user, user_states
from utils.filters import IsAdmin
from utils.guards import admin_only
from utils.helpers import safe_answer, safe_edit_or_send_text

logger = logging.getLogger(__name__)

router = Router(name="admin_growth")

_bot: Optional[Bot] = None

_PERSIAN_ARABIC_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def set_bot(b: Bot) -> None:
    global _bot
    _bot = b


def get_bot() -> Optional[Bot]:
    global _bot
    if _bot is not None:
        return _bot
    try:
        import main
        return getattr(main, "bot", None)
    except Exception:
        return None


def _on_off(val: Any, lang: str = "fa") -> str:
    if val:
        return "🟢 فعال" if lang == "fa" else "🟢 ON"
    return "🔴 خاموش" if lang == "fa" else "🔴 OFF"


def _normalize_digits(raw: str) -> str:
    return (
        (raw or "")
        .translate(_PERSIAN_ARABIC_DIGITS)
        .replace(",", "")
        .replace("،", "")
        .replace("٬", "")
        .replace("_", "")
        .replace(" ", "")
        .strip()
    )


# ==============================================================================
# Typed Schema for All Toggles & Editable Fields (compact callbacks <= 20 bytes)
# ==============================================================================

GROWTH_TOGGLE_META: Dict[str, Dict[str, Any]] = {
    # Storefront & UX (10 toggles)
    "ux_sp": {
        "section": "root",
        "key": "onboarding_social_proof",
        "back_menu": "storefront",
        "label_fa": "اعتمادسازی ورود",
        "label_en": "Welcome Trust",
    },
    "ux_mp": {
        "section": "root",
        "key": "first_buyer_menu_priority",
        "back_menu": "storefront",
        "label_fa": "اولویت منوی خرید اول",
        "label_en": "1st-Buyer Menu",
    },
    "ux_ap": {
        "section": "root",
        "key": "auto_popular_badge",
        "back_menu": "storefront",
        "label_fa": "نشان پرفروش خودکار",
        "label_en": "Auto Popular 🔥",
    },
    "ux_pa": {
        "section": "root",
        "key": "price_anchoring_hint",
        "back_menu": "storefront",
        "label_fa": "نکته به‌صرفه‌ترین",
        "label_en": "Best Value Hint",
    },
    "ux_ic": {
        "section": "root",
        "key": "checkout_inline_coupon",
        "back_menu": "storefront",
        "label_fa": "کوپن داخل فاکتور",
        "label_en": "Checkout Coupon",
    },
    "ux_sa": {
        "section": "root",
        "key": "shortage_autopay_enabled",
        "back_menu": "storefront",
        "label_fa": "پرداخت فقط کسری",
        "label_en": "Shortage Auto-Pay",
    },
    "ux_tu": {
        "section": "root",
        "key": "trial_config_upgrade_cta",
        "back_menu": "storefront",
        "label_fa": "دکمه خرید زیر تست",
        "label_en": "Trial Config CTA",
    },
    "ux_qr": {
        "section": "root",
        "key": "quick_renew_button",
        "back_menu": "storefront",
        "label_fa": "تمدید ۱-کلیک بسته",
        "label_en": "1-Tap Renew",
    },
    "ux_ai": {
        "section": "root",
        "key": "ai_consultative_sales",
        "back_menu": "storefront",
        "label_fa": "مشاور فروش AI",
        "label_en": "AI Sales Tone",
    },
    "ux_dl": {
        "section": "root",
        "key": "campaign_deeplinks_enabled",
        "back_menu": "storefront",
        "label_fa": "لینک‌های کمپین",
        "label_en": "Campaign Links",
    },
    # Trial conversion (4 toggles)
    "tr_ce": {
        "section": "trial_checkin",
        "key": "enabled",
        "back_menu": "trial",
        "label_fa": "چک اتصال تست",
        "label_en": "Trial Check-in",
    },
    "tr_co": {
        "section": "trial_checkin",
        "key": "offer_enabled",
        "back_menu": "trial",
        "label_fa": "تخفیف بعد تست",
        "label_en": "Check-in Offer",
    },
    "tr_ee": {
        "section": "trial_expired_followup",
        "key": "enabled",
        "back_menu": "trial",
        "label_fa": "پیگیری انقضای تست",
        "label_en": "Expiry Follow-up",
    },
    "tr_eo": {
        "section": "trial_expired_followup",
        "key": "offer_enabled",
        "back_menu": "trial",
        "label_fa": "تخفیف انقضای تست",
        "label_en": "Expiry Offer",
    },
    # Abandoned cart & views (3 toggles)
    "ac_en": {
        "section": "abandoned_cart",
        "key": "enabled",
        "back_menu": "abandoned",
        "label_fa": "یادآور فاکتور رهاشده",
        "label_en": "Cart Reminders",
    },
    "ac_ro": {
        "section": "abandoned_cart",
        "key": "rescue_offer_enabled",
        "back_menu": "abandoned",
        "label_fa": "تخفیف نجات سبد",
        "label_en": "Rescue Offer",
    },
    "vn_en": {
        "section": "viewed_package_nudge",
        "key": "enabled",
        "back_menu": "abandoned",
        "label_fa": "یادآور بازدید بسته",
        "label_en": "View Nudge",
    },
    # Win-Back (2 toggles)
    "wb_en": {
        "section": "winback",
        "key": "enabled",
        "back_menu": "winback",
        "label_fa": "کمپین Win-Back",
        "label_en": "Win-Back Active",
    },
    "wb_of": {
        "section": "winback",
        "key": "offer_enabled",
        "back_menu": "winback",
        "label_fa": "تخفیف بازگشت",
        "label_en": "Win-Back Offer",
    },
    # Financial incentives (4 toggles)
    "fp_en": {
        "section": "first_purchase_offer",
        "key": "enabled",
        "back_menu": "incentives",
        "label_fa": "تخفیف خرید اول",
        "label_en": "First-Purchase",
    },
    "rf_en": {
        "section": "two_sided_referral",
        "key": "enabled",
        "back_menu": "incentives",
        "label_fa": "رفرال دوطرفه",
        "label_en": "2-Sided Referral",
    },
    "tb_en": {
        "section": "wallet_topup_bonus",
        "key": "enabled",
        "back_menu": "incentives",
        "label_fa": "بونوس شارژ",
        "label_en": "Top-Up Bonus",
    },
    "lc_en": {
        "section": "loyalty_cashback",
        "key": "enabled",
        "back_menu": "incentives",
        "label_fa": "کش‌بک وفاداری",
        "label_en": "Loyalty Cashback",
    },
    # Optional channel reward (1 toggle)
    "oc_en": {
        "section": "optional_channel_reward",
        "key": "enabled",
        "back_menu": "channel",
        "label_fa": "پاداش کانال اختیاری",
        "label_en": "Channel Reward",
    },
    # Master / Quiet hours (2 toggles)
    "en_ms": {
        "section": "root",
        "key": "enabled",
        "back_menu": "general",
        "label_fa": "موتور خودکار تبدیل",
        "label_en": "Conversion Engine",
    },
    "qh_en": {
        "section": "root",
        "key": "quiet_hours_enabled",
        "back_menu": "general",
        "label_fa": "ساعات سکوت شب",
        "label_en": "Quiet Hours",
    },
}

GROWTH_FIELD_META: Dict[str, Dict[str, Any]] = {
    # Storefront thresholds
    "sp_mr": {
        "section": "root",
        "key": "social_proof_min_reviews",
        "kind": "int",
        "min": 1,
        "max": 100,
        "back_menu": "storefront",
        "title_fa": "حداقل تعداد نظرات برای نمایش امتیاز",
        "title_en": "Minimum Reviews for Public Rating",
        "help_fa": "تا وقتی تعداد نظرات ثبت‌شده کاربران به این عدد نرسد، خط «⭐ رضایت کاربران» در پیام /start نمایش داده نمی‌شود.",
        "help_en": "Rating line in /start only appears once verified reviews reach this count.",
        "unit_fa": "نظر",
        "unit_en": "reviews",
    },
    "ap_mo": {
        "section": "root",
        "key": "auto_popular_min_orders",
        "kind": "int",
        "min": 1,
        "max": 100,
        "back_menu": "storefront",
        "title_fa": "حداقل خرید برای نشان خودکار پرفروش 🔥",
        "title_en": "Minimum Sales for Auto Popular 🔥 Badge",
        "help_fa": "پرفروش‌ترین بسته هر دسته وقتی حداقل این تعداد خرید موفق داشته باشد به‌صورت خودکار نشان 🔥 می‌گیرد.",
        "help_en": "Minimum approved paid orders required in a category before its top plan gets 🔥.",
        "unit_fa": "سفارش",
        "unit_en": "orders",
    },
    # Trial fields
    "tr_dm": {
        "section": "trial_checkin",
        "key": "delay_minutes",
        "kind": "int",
        "min": 15,
        "max": 1440,
        "back_menu": "trial",
        "title_fa": "تاخیر چک هوشمند بعد از دریافت تست",
        "title_en": "Trial Check-in Delay",
        "help_fa": "چند دقیقه بعد از تحویل اکانت تست، ربات مصرف کاربر را بررسی کند و پیام راهنما یا تبدیل بفرستد.",
        "help_en": "Minutes after trial activation before checking traffic and messaging the user.",
        "unit_fa": "دقیقه",
        "unit_en": "min",
    },
    "tr_mb": {
        "section": "trial_checkin",
        "key": "min_used_mb",
        "kind": "int",
        "min": 1,
        "max": 500,
        "back_menu": "trial",
        "title_fa": "حداقل مصرف برای تشخیص اتصال موفق تست",
        "title_en": "Minimum MB to Detect Connected Trial",
        "help_fa": "اگر مصرف کاربر کمتر از این مقدار باشد، ربات احتمال می‌دهد هنوز وصل نشده و راهنمای اتصال می‌فرستد؛ بیشتر باشد پیام خرید می‌فرستد.",
        "help_en": "Below this MB sends setup help; above sends upgrade CTA.",
        "unit_fa": "مگابایت",
        "unit_en": "MB",
    },
    "tr_op": {
        "section": "trial_checkin",
        "key": "offer_discount_percent",
        "kind": "int",
        "min": 1,
        "max": 80,
        "back_menu": "trial",
        "title_fa": "درصد تخفیف چک تست (در صورت روشن بودن)",
        "title_en": "Trial Check-in Discount %",
        "help_fa": "درصد تخفیف زمان‌دار که هنگام رضایت از تست فعال می‌شود (فقط اگر تخفیف چک روشن باشد و با کدهای دیگر جمع نمی‌شود).",
        "help_en": "Personal flash discount % granted on engaged trial check-in (when offer is ON).",
        "unit_fa": "درصد",
        "unit_en": "%",
    },
    "tr_oh": {
        "section": "trial_checkin",
        "key": "offer_valid_hours",
        "kind": "int",
        "min": 1,
        "max": 720,
        "back_menu": "trial",
        "title_fa": "مدت اعتبار تخفیف چک تست",
        "title_en": "Trial Check-in Offer Validity",
        "help_fa": "تخفیف فعال‌شده روی پیام چک تست تا چند ساعت اعتبار داشته باشد.",
        "help_en": "Hours the check-in personal offer remains valid.",
        "unit_fa": "ساعت",
        "unit_en": "h",
    },
    "te_dh": {
        "section": "trial_expired_followup",
        "key": "delay_hours",
        "kind": "int",
        "min": 1,
        "max": 72,
        "back_menu": "trial",
        "title_fa": "تاخیر پیگیری بعد از انقضای تست",
        "title_en": "Expired Trial Follow-up Delay",
        "help_fa": "چند ساعت پس از تمام شدن حجم یا زمان تست، پیام پیگیری خرید ارسال شود.",
        "help_en": "Hours after trial exhaustion/expiry before sending the follow-up message.",
        "unit_fa": "ساعت",
        "unit_en": "h",
    },
    "te_op": {
        "section": "trial_expired_followup",
        "key": "offer_discount_percent",
        "kind": "int",
        "min": 1,
        "max": 80,
        "back_menu": "trial",
        "title_fa": "درصد تخفیف پیگیری انقضای تست",
        "title_en": "Expired Trial Offer Discount %",
        "help_fa": "درصد تخفیف که همراه پیام بعد از اتمام تست فعال می‌شود (فقط در صورت روشن بودن تخفیف انقضا).",
        "help_en": "Discount % granted with expired-trial follow-up (when offer is ON).",
        "unit_fa": "درصد",
        "unit_en": "%",
    },
    "te_oh": {
        "section": "trial_expired_followup",
        "key": "offer_valid_hours",
        "kind": "int",
        "min": 1,
        "max": 720,
        "back_menu": "trial",
        "title_fa": "مدت اعتبار تخفیف انقضای تست",
        "title_en": "Expired Trial Offer Validity",
        "help_fa": "مدت زمان اعتبار تخفیف فعال‌شده پس از اتمام تست.",
        "help_en": "Hours the expired-trial offer stays active.",
        "unit_fa": "ساعت",
        "unit_en": "h",
    },
    # Abandoned & view nudge fields
    "ac_r1": {
        "section": "abandoned_cart",
        "key": "first_reminder_minutes",
        "kind": "int",
        "min": 5,
        "max": 180,
        "back_menu": "abandoned",
        "title_fa": "تاخیر یادآور اول سبد رهاشده",
        "title_en": "First Cart Reminder Delay",
        "help_fa": "چند دقیقه بعد از ساخت فاکتور بدون ارسال فیش، یادآور اول ارسال شود (معاف از ساعت سکوت شب).",
        "help_en": "Minutes after awaiting_payment invoice creation for Reminder #1 (exempt from quiet hours).",
        "unit_fa": "دقیقه",
        "unit_en": "min",
    },
    "ac_r2": {
        "section": "abandoned_cart",
        "key": "second_reminder_hours",
        "kind": "int",
        "min": 1,
        "max": 48,
        "back_menu": "abandoned",
        "title_fa": "تاخیر یادآور دوم سبد رهاشده",
        "title_en": "Second Cart Reminder Delay",
        "help_fa": "چند ساعت بعد از رها شدن فاکتور، یادآور دوم با گزینه ادامه یا بسته ارزان‌تر ارسال شود.",
        "help_en": "Hours after invoice creation for Reminder #2 (respects quiet hours).",
        "unit_fa": "ساعت",
        "unit_en": "h",
    },
    "ac_rp": {
        "section": "abandoned_cart",
        "key": "rescue_discount_percent",
        "kind": "int",
        "min": 1,
        "max": 80,
        "back_menu": "abandoned",
        "title_fa": "درصد تخفیف نجات در یادآور دوم",
        "title_en": "Abandoned Cart Rescue Discount %",
        "help_fa": "فقط برای کاربرانی که هنوز خریدی نداشته‌اند و در صورت روشن بودن «تخفیف نجات سبد» روی یادآور دوم فعال می‌شود.",
        "help_en": "Discount % granted on R2 for first-time buyers (when Rescue Offer is ON).",
        "unit_fa": "درصد",
        "unit_en": "%",
    },
    "ac_rh": {
        "section": "abandoned_cart",
        "key": "rescue_valid_hours",
        "kind": "int",
        "min": 1,
        "max": 720,
        "back_menu": "abandoned",
        "title_fa": "مدت اعتبار تخفیف نجات سبد",
        "title_en": "Cart Rescue Offer Validity",
        "help_fa": "مدت اعتبار تخفیف فعال‌شده در یادآور دوم سبد رهاشده.",
        "help_en": "Hours the cart-rescue offer remains valid.",
        "unit_fa": "ساعت",
        "unit_en": "h",
    },
    "vn_dm": {
        "section": "viewed_package_nudge",
        "key": "delay_minutes",
        "kind": "int",
        "min": 15,
        "max": 1440,
        "back_menu": "abandoned",
        "title_fa": "تاخیر یادآور بازدید بدون فاکتور",
        "title_en": "Package-View Nudge Delay",
        "help_fa": "اگر کاربر بسته را باز کرد ولی فاکتوری نساخت، پس از این تعداد دقیقه پیام راهنما و بازگشت به بسته دریافت کند.",
        "help_en": "Minutes after viewing a package without creating an order before nudging.",
        "unit_fa": "دقیقه",
        "unit_en": "min",
    },
    "vn_cd": {
        "section": "viewed_package_nudge",
        "key": "cooldown_days",
        "kind": "int",
        "min": 1,
        "max": 30,
        "back_menu": "abandoned",
        "title_fa": "حداقل فاصله بین دو یادآور بازدید (ضداسپم)",
        "title_en": "Package-View Nudge Cooldown",
        "help_fa": "حداقل چند روز بین ارسال پیام یادآور بازدید برای یک کاربر فاصله باشد تا مزاحمت ایجاد نشود.",
        "help_en": "Minimum days between package-view nudges sent to the same user.",
        "unit_fa": "روز",
        "unit_en": "days",
    },
    # Win-Back fields
    "wb_ds": {
        "section": "winback",
        "key": "days_after_expiry",
        "kind": "int_list",
        "min": 1,
        "max": 90,
        "max_items": 5,
        "back_menu": "winback",
        "title_fa": "روزهای یادآوری بعد از انقضای سرویس",
        "title_en": "Win-Back Trigger Days After Expiry",
        "help_fa": "اعداد روز بعد از انقضا را با کاما یا فاصله بنویسید (مثلاً <code>3, 7</code> یعنی روز ۳ و روز ۷ یادآوری برود؛ حداکثر ۵ نوبت).",
        "help_en": "Enter up to 5 day numbers separated by commas (e.g. <code>3, 7</code>; range 1-90).",
        "unit_fa": "روز",
        "unit_en": "days",
    },
    "wb_op": {
        "section": "winback",
        "key": "offer_discount_percent",
        "kind": "int",
        "min": 1,
        "max": 80,
        "back_menu": "winback",
        "title_fa": "درصد تخفیف بازگشت (Win-Back)",
        "title_en": "Win-Back Offer Discount %",
        "help_fa": "درصد تخفیف همراه پیام بازگشت مشتریان منقضی‌شده (فقط در صورت روشن بودن تخفیف بازگشت).",
        "help_en": "Personal discount % attached to win-back messages (when offer is ON).",
        "unit_fa": "درصد",
        "unit_en": "%",
    },
    "wb_oh": {
        "section": "winback",
        "key": "offer_valid_hours",
        "kind": "int",
        "min": 1,
        "max": 720,
        "back_menu": "winback",
        "title_fa": "مدت اعتبار تخفیف بازگشت",
        "title_en": "Win-Back Offer Validity",
        "help_fa": "تخفیف بازگشت تا چند ساعت پس از ارسال پیام معتبر بماند.",
        "help_en": "Hours the win-back discount stays active.",
        "unit_fa": "ساعت",
        "unit_en": "h",
    },
    # Financial incentives fields
    "fp_dp": {
        "section": "first_purchase_offer",
        "key": "discount_percent",
        "kind": "int",
        "min": 1,
        "max": 80,
        "back_menu": "incentives",
        "title_fa": "درصد تخفیف خرید اول",
        "title_en": "First-Purchase Discount %",
        "help_fa": "برای کاربرانی که هنوز خرید موفقی نداشته‌اند، تا پایان مهلت تعیین‌شده روی بسته‌ها اعمال می‌شود (بدون جمع با تخفیف دیگر).",
        "help_en": "Automatic discount % for users with 0 prior purchases within valid hours.",
        "unit_fa": "درصد",
        "unit_en": "%",
    },
    "fp_vh": {
        "section": "first_purchase_offer",
        "key": "valid_hours",
        "kind": "int",
        "min": 1,
        "max": 720,
        "back_menu": "incentives",
        "title_fa": "مهلت استفاده از تخفیف خرید اول",
        "title_en": "First-Purchase Window",
        "help_fa": "کاربر تا چند ساعت پس از عضویت در ربات بتواند از تخفیف خرید اول استفاده کند.",
        "help_en": "Hours after user signup during which the first-purchase offer is valid.",
        "unit_fa": "ساعت",
        "unit_en": "h",
    },
    "rf_dp": {
        "section": "two_sided_referral",
        "key": "invitee_discount_percent",
        "kind": "int",
        "min": 0,
        "max": 80,
        "back_menu": "incentives",
        "title_fa": "درصد تخفیف هدیه به دوستِ دعوت‌شده",
        "title_en": "Invitee Welcome Discount %",
        "help_fa": "تخفیف خرید اولی که بلافاصله برای کاربر جدیدِ واردشده با لینک دعوت ثبت می‌شود (۰ = غیرفعال).",
        "help_en": "First-order personal discount % granted to a referred new user (0 to disable).",
        "unit_fa": "درصد",
        "unit_en": "%",
    },
    "rf_bt": {
        "section": "two_sided_referral",
        "key": "invitee_bonus_toman",
        "kind": "int",
        "min": 0,
        "max": 500000,
        "back_menu": "incentives",
        "title_fa": "هدیه اعتبار کیف پول به دوست دعوت‌شده",
        "title_en": "Invitee Wallet Bonus",
        "help_fa": "مبلغ اعتباری که هنگام ثبت‌نام با لینک دعوت به کیف پول کاربر جدید اضافه می‌شود (۰ = غیرفعال).",
        "help_en": "Instant wallet credit in Toman granted to newly referred users (0 to disable).",
        "unit_fa": "تومان",
        "unit_en": "Toman",
    },
    "rf_vh": {
        "section": "two_sided_referral",
        "key": "valid_hours",
        "kind": "int",
        "min": 1,
        "max": 720,
        "back_menu": "incentives",
        "title_fa": "مدت اعتبار تخفیف رفرال دعوت‌شونده",
        "title_en": "Invitee Discount Validity",
        "help_fa": "کاربر دعوت‌شده تا چند ساعت بعد از ورود فرصت استفاده از تخفیف دعوت را دارد.",
        "help_en": "Hours the invitee referral discount stays valid.",
        "unit_fa": "ساعت",
        "unit_en": "h",
    },
    "tb_ma": {
        "section": "wallet_topup_bonus",
        "key": "min_amount",
        "kind": "int",
        "min": 10000,
        "max": 5000000,
        "back_menu": "incentives",
        "title_fa": "حداقل مبلغ شارژ برای دریافت بونوس کیف پول",
        "title_en": "Top-Up Bonus Minimum Amount",
        "help_fa": "فقط شارژهای عادی کیف پول از این مبلغ به بالا هدیه اضافه می‌گیرند (شارژ کسری خرید شامل بونوس نمی‌شود).",
        "help_en": "Minimum regular wallet top-up needed to earn bonus credit (shortage top-ups excluded).",
        "unit_fa": "تومان",
        "unit_en": "Toman",
    },
    "tb_bp": {
        "section": "wallet_topup_bonus",
        "key": "bonus_percent",
        "kind": "int",
        "min": 1,
        "max": 50,
        "back_menu": "incentives",
        "title_fa": "درصد بونوس شارژ کیف پول",
        "title_en": "Top-Up Bonus %",
        "help_fa": "چند درصد مبلغ شارژ، به‌عنوان هدیه اضافی به موجودی کاربر افزوده شود.",
        "help_en": "Extra % credited on qualifying wallet top-ups.",
        "unit_fa": "درصد",
        "unit_en": "%",
    },
    "lc_cp": {
        "section": "loyalty_cashback",
        "key": "cashback_percent",
        "kind": "int",
        "min": 1,
        "max": 50,
        "back_menu": "incentives",
        "title_fa": "درصد کش‌بک وفاداری بعد از خرید",
        "title_en": "Loyalty Cashback %",
        "help_fa": "چند درصد از مبلغ نهایی هر خرید/تمدید موفق، برای خرید بعدی به کیف پول مشتری برگردد.",
        "help_en": "Percentage of paid VPN order credited back to the user's wallet.",
        "unit_fa": "درصد",
        "unit_en": "%",
    },
    "lc_mo": {
        "section": "loyalty_cashback",
        "key": "min_order_amount",
        "kind": "int",
        "min": 0,
        "max": 5000000,
        "back_menu": "incentives",
        "title_fa": "حداقل مبلغ سفارش برای تعلق کش‌بک",
        "title_en": "Cashback Minimum Order Amount",
        "help_fa": "فقط سفارش‌های از این مبلغ به بالا کش‌بک بگیرند (۰ = برای همه سفارش‌های پولی).",
        "help_en": "Minimum paid order price required to earn cashback (0 = no minimum).",
        "unit_fa": "تومان",
        "unit_en": "Toman",
    },
    # Optional channel reward fields
    "oc_at": {
        "section": "optional_channel_reward",
        "key": "amount_toman",
        "kind": "int",
        "min": 1000,
        "max": 500000,
        "back_menu": "channel",
        "title_fa": "مبلغ اعتبار هدیه عضویت کانال",
        "title_en": "Channel Reward Wallet Amount",
        "help_fa": "وقتی نوع هدیه روی «اعتبار کیف پول» باشد، این مبلغ یک‌بار به کاربر عضو‌شده تعلق می‌گیرد.",
        "help_en": "One-time wallet credit granted when reward type is Wallet Credit.",
        "unit_fa": "تومان",
        "unit_en": "Toman",
    },
    "oc_dp": {
        "section": "optional_channel_reward",
        "key": "discount_percent",
        "kind": "int",
        "min": 1,
        "max": 80,
        "back_menu": "channel",
        "title_fa": "درصد تخفیف هدیه عضویت کانال",
        "title_en": "Channel Reward Discount %",
        "help_fa": "وقتی نوع هدیه روی «کد تخفیف خودکار» باشد، این درصد یک‌بار روی حساب کاربر فعال می‌شود.",
        "help_en": "One-time personal discount % granted when reward type is Auto Discount.",
        "unit_fa": "درصد",
        "unit_en": "%",
    },
    "oc_vh": {
        "section": "optional_channel_reward",
        "key": "valid_hours",
        "kind": "int",
        "min": 1,
        "max": 720,
        "back_menu": "channel",
        "title_fa": "مدت اعتبار تخفیف هدیه کانال",
        "title_en": "Channel Discount Validity",
        "help_fa": "در حالت تخفیف، هدیه عضویت کانال تا چند ساعت اعتبار داشته باشد.",
        "help_en": "Hours the channel-join discount offer stays active.",
        "unit_fa": "ساعت",
        "unit_en": "h",
    },
    # General quiet hours fields
    "qh_sh": {
        "section": "root",
        "key": "quiet_start_hour",
        "kind": "int",
        "min": 0,
        "max": 23,
        "back_menu": "general",
        "title_fa": "ساعت شروع سکوت شب (تهران)",
        "title_en": "Quiet Hours Start (Tehran 0-23)",
        "help_fa": "از این ساعت، پیام‌های خودکار تبلیغاتی/پیگیری (به جز یادآور ۱۵ دقیقه‌ای سبد رهاشده) ارسال نمی‌شوند.",
        "help_en": "Hour (0-23 Tehran) when automated follow-ups pause overnight.",
        "unit_fa": "ساعت",
        "unit_en": "h",
    },
    "qh_eh": {
        "section": "root",
        "key": "quiet_end_hour",
        "kind": "int",
        "min": 0,
        "max": 23,
        "back_menu": "general",
        "title_fa": "ساعت پایان سکوت شب (تهران)",
        "title_en": "Quiet Hours End (Tehran 0-23)",
        "help_fa": "از این ساعت صبح، ارسال پیام‌های خودکار دوباره از سر گرفته می‌شود.",
        "help_en": "Hour (0-23 Tehran) when automated follow-ups resume.",
        "unit_fa": "ساعت",
        "unit_en": "h",
    },
}

_UX_TOGGLE_IDS = (
    "ux_sp", "ux_mp", "ux_ap", "ux_pa", "ux_ic",
    "ux_sa", "ux_tu", "ux_qr", "ux_ai", "ux_dl",
)
_FINANCIAL_TOGGLE_IDS = (
    "tr_co", "tr_eo", "ac_ro", "wb_of", "fp_en",
    "rf_en", "tb_en", "lc_en", "oc_en",
)

_LEGACY_FIELD_MAP: Dict[Tuple[str, str], str] = {
    (meta["section"], meta["key"]): fid
    for fid, meta in GROWTH_FIELD_META.items()
}
_LEGACY_TOGGLE_MAP: Dict[Tuple[str, str], str] = {
    (meta["section"], meta["key"]): tid
    for tid, meta in GROWTH_TOGGLE_META.items()
}


def _get_setting_val(s: dict, section: str, key: str) -> Any:
    if section == "root":
        return s.get(key)
    return (s.get(section) or {}).get(key)


def _toggle_btn(tid: str, s: dict, lang: str) -> InlineKeyboardButton:
    meta = GROWTH_TOGGLE_META[tid]
    val = bool(_get_setting_val(s, meta["section"], meta["key"]))
    lbl = meta["label_fa"] if lang == "fa" else meta["label_en"]
    icon = "🟢" if val else "🔴"
    return InlineKeyboardButton(text=f"{icon} {lbl}", callback_data=f"gt:{tid}")


def _edit_btn(fid: str, s: dict, lang: str, custom_lbl: Optional[str] = None) -> InlineKeyboardButton:
    meta = GROWTH_FIELD_META[fid]
    val = _get_setting_val(s, meta["section"], meta["key"])
    if isinstance(val, list):
        val_txt = ",".join(str(x) for x in val)
    elif isinstance(val, int):
        val_txt = f"{val:,}"
    else:
        val_txt = str(val)
    lbl = custom_lbl or (meta["title_fa"] if lang == "fa" else meta["title_en"])
    # Keep button label tidy
    return InlineKeyboardButton(text=f"✏️ {lbl}: {val_txt}", callback_data=f"ge:{fid}")


# ==============================================================================
# Main Hub, Quick Guide & Funnel Dashboard
# ==============================================================================


async def _render_growth_hub(target, user_id: int, is_edit: bool = True) -> None:
    lang = get_user(user_id).get("lang", "fa")
    s = get_conversion_settings()
    stats30 = compute_conversion_funnel_stats(days=30)

    ux_active = sum(
        1 for tid in _UX_TOGGLE_IDS
        if bool(_get_setting_val(s, GROWTH_TOGGLE_META[tid]["section"], GROWTH_TOGGLE_META[tid]["key"]))
    )
    fin_active = sum(
        1 for tid in _FINANCIAL_TOGGLE_IDS
        if bool(_get_setting_val(s, GROWTH_TOGGLE_META[tid]["section"], GROWTH_TOGGLE_META[tid]["key"]))
    )

    tc = s.get("trial_checkin", {}) or {}
    te = s.get("trial_expired_followup", {}) or {}
    ac = s.get("abandoned_cart", {}) or {}
    vn = s.get("viewed_package_nudge", {}) or {}
    wb = s.get("winback", {}) or {}
    oc = s.get("optional_channel_reward", {}) or {}

    if lang == "fa":
        text = (
            "🚀 <b>مرکز رشد و فروش (Conversion Hub)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⚙️ <b>موتور خودکار:</b> {_on_off(s.get('enabled'), lang)} | "
            f"🌙 <b>سکوت شب ({s.get('quiet_start_hour', 23)}–{s.get('quiet_end_hour', 9)}):</b> {_on_off(s.get('quiet_hours_enabled'), lang)}\n"
            f"🛍 <b>تجربه خرید و UX:</b> <b>{ux_active}</b> از {len(_UX_TOGGLE_IDS)} فعال\n"
            f"🎁 <b>مشوق‌های مالی:</b> <b>{fin_active}</b> از {len(_FINANCIAL_TOGGLE_IDS)} فعال <i>(بدون جمع تخفیف)</i>\n\n"
            "📊 <b>خلاصه ۳۰ روز اخیر:</b>\n"
            f"• نرخ تبدیل ورودی‌های ۳۰ روز: <b>{stats30['overall_conversion_rate']:.1f}%</b> ({stats30['cohort_paid_users']} از {stats30['total_users']} نفر)\n"
            f"• تبدیل تست به خرید: <b>{stats30['trial_to_paid_rate']:.1f}%</b> | خریداران فعال بازه: <b>{stats30['paid_users']}</b>\n"
            f"• نجات سبد رهاشده: <b>{stats30['recovered_count']}</b> سفارش | میانگین سبد: <b>{stats30['aov']:,} ت</b>\n\n"
            "🧩 <b>بخش‌های قابل مدیریت:</b>\n"
            f"• 🛍 <b>تجربه خرید و UX:</b> اعتمادسازی، پرفروش 🔥، کوپن داخل فاکتور، کسری خودکار، تمدید ۱-کلیک\n"
            f"• 🧪 <b>تبدیل تست:</b> {_on_off(tc.get('enabled') or te.get('enabled'), lang)} | "
            f"🛒 <b>سبد و بازدید:</b> {_on_off(ac.get('enabled') or vn.get('enabled'), lang)}\n"
            f"• 🔄 <b>بازگشت مشتری:</b> {_on_off(wb.get('enabled'), lang)} | "
            f"📣 <b>پاداش کانال:</b> {_on_off(oc.get('enabled'), lang)}\n\n"
            "💡 <i>هر دکمه زیر وارد تنظیمات کامل همان بخش (روشن/خاموش + ویرایش اعداد + توضیح فارسی) می‌شود:</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📊 داشبورد کامل قیف فروش", callback_data="growth_funnel_30", style="success")],
            [
                InlineKeyboardButton(text="🛍 تجربه خرید و UX", callback_data="growth_menu_storefront", style="primary"),
                InlineKeyboardButton(text="🎁 مشوق‌های مالی", callback_data="growth_menu_incentives", style="primary"),
            ],
            [
                InlineKeyboardButton(text="🧪 تبدیل تست", callback_data="growth_menu_trial", style="primary"),
                InlineKeyboardButton(text="🛒 سبد و بازدید", callback_data="growth_menu_abandoned", style="primary"),
            ],
            [
                InlineKeyboardButton(text="🔄 بازگشت مشتری", callback_data="growth_menu_winback", style="primary"),
                InlineKeyboardButton(text="📣 پاداش کانال", callback_data="growth_menu_channel", style="primary"),
            ],
            [
                InlineKeyboardButton(text="⚙️ موتور و سکوت شب", callback_data="growth_menu_general", style="primary"),
                InlineKeyboardButton(text="🔗 لینک‌های کمپین", callback_data="growth_deeplink_builder", style="success"),
            ],
            [
                InlineKeyboardButton(text="📢 برودکست هدفمند", callback_data="admin_broadcast", style="primary"),
                InlineKeyboardButton(text="📘 راهنمای سریع", callback_data="growth_help_guide", style="primary"),
            ],
            [InlineKeyboardButton(text=t("back_14968ad63f", lang), callback_data="admin_panel", style="danger")],
        ])
    else:
        text = (
            "🚀 <b>Growth &amp; Conversion Hub</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⚙️ <b>Auto Engine:</b> {_on_off(s.get('enabled'), lang)} | "
            f"🌙 <b>Quiet ({s.get('quiet_start_hour', 23)}–{s.get('quiet_end_hour', 9)}):</b> {_on_off(s.get('quiet_hours_enabled'), lang)}\n"
            f"🛍 <b>Storefront UX:</b> <b>{ux_active}/{len(_UX_TOGGLE_IDS)}</b> active\n"
            f"🎁 <b>Financial Incentives:</b> <b>{fin_active}/{len(_FINANCIAL_TOGGLE_IDS)}</b> active <i>(no stacking)</i>\n\n"
            "📊 <b>Last 30 Days Snapshot:</b>\n"
            f"• Cohort Conversion: <b>{stats30['overall_conversion_rate']:.1f}%</b> ({stats30['cohort_paid_users']}/{stats30['total_users']})\n"
            f"• Trial → Paid: <b>{stats30['trial_to_paid_rate']:.1f}%</b> | Paying in Window: <b>{stats30['paid_users']}</b>\n"
            f"• Recovered Carts: <b>{stats30['recovered_count']}</b> | AOV: <b>{stats30['aov']:,} T</b>\n\n"
            "🧩 <b>Modules:</b>\n"
            f"• 🧪 <b>Trial Engine:</b> {_on_off(tc.get('enabled') or te.get('enabled'), lang)} | "
            f"🛒 <b>Cart &amp; Views:</b> {_on_off(ac.get('enabled') or vn.get('enabled'), lang)}\n"
            f"• 🔄 <b>Win-Back:</b> {_on_off(wb.get('enabled'), lang)} | "
            f"📣 <b>Channel Gift:</b> {_on_off(oc.get('enabled'), lang)}\n\n"
            "💡 <i>Pick any category below to toggle features or edit thresholds with clear descriptions:</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📊 Conversion Funnel Dashboard", callback_data="growth_funnel_30", style="success")],
            [
                InlineKeyboardButton(text="🛍 Storefront UX", callback_data="growth_menu_storefront", style="primary"),
                InlineKeyboardButton(text="🎁 Financial Incentives", callback_data="growth_menu_incentives", style="primary"),
            ],
            [
                InlineKeyboardButton(text="🧪 Trial Engine", callback_data="growth_menu_trial", style="primary"),
                InlineKeyboardButton(text="🛒 Cart & Views", callback_data="growth_menu_abandoned", style="primary"),
            ],
            [
                InlineKeyboardButton(text="🔄 Win-Back", callback_data="growth_menu_winback", style="primary"),
                InlineKeyboardButton(text="📣 Channel Reward", callback_data="growth_menu_channel", style="primary"),
            ],
            [
                InlineKeyboardButton(text="⚙️ Engine & Quiet Hours", callback_data="growth_menu_general", style="primary"),
                InlineKeyboardButton(text="🔗 Deep-Link Builder", callback_data="growth_deeplink_builder", style="success"),
            ],
            [
                InlineKeyboardButton(text="📢 Segmented Broadcast", callback_data="admin_broadcast", style="primary"),
                InlineKeyboardButton(text="📘 Quick Guide", callback_data="growth_help_guide", style="primary"),
            ],
            [InlineKeyboardButton(text=t("back_14968ad63f", lang), callback_data="admin_panel", style="danger")],
        ])

    if is_edit and isinstance(target, CallbackQuery):
        await safe_edit_or_send_text(target, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    elif isinstance(target, Message):
        await target.answer(text, reply_markup=kb, parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "admin_growth_hub")
@admin_only
async def admin_growth_hub(callback: CallbackQuery):
    await _render_growth_hub(callback, callback.from_user.id, is_edit=True)
    await safe_answer(callback)


@router.callback_query(F.data == "growth_help_guide")
@admin_only
async def growth_help_guide(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    if lang == "fa":
        text = (
            "📘 <b>راهنمای سریع مرکز رشد و فروش</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ <b>تجربه خرید و UX (بدون هزینه):</b>\n"
            "• بهبودهایی مثل خوش‌آمدگویی اعتمادساز، نشان 🔥 پرفروش، پرداخت کسری، تمدید ۱-کلیک و کوپن داخل فاکتور.\n"
            "• پیشنهاد می‌شود همگی روشن بمانند.\n\n"
            "2️⃣ <b>اتوماسیون پیگیری (تست / سبد / بازگشت):</b>\n"
            "• هر ۳۰۰ ثانیه بررسی می‌شود. به جز یادآور ۱۵ دقیقه‌ای سبد رهاشده، هیچ پیام خودکاری بین ساعات سکوت (۲۳ تا ۹) ارسال نمی‌شود.\n"
            "• اگر تست کاربر مصرف نداشته باشد، به‌جای تبلیغ خرید، راهنمای اتصال برایش می‌رود.\n\n"
            "3️⃣ <b>مشوق‌های مالی (پیش‌فرض خاموش):</b>\n"
            "• تخفیف‌ها هرگز با هم جمع نمی‌شوند؛ بعد از کوپن اختصاصی ادمین، فقط بیشترین درصد تکی اعمال می‌شود.\n"
            "• از بخش «🎁 مشوق‌های مالی» می‌توانید تک‌تک آن‌ها را روشن و درصد یا حداقل مبلغ را تنظیم کنید یا همه را یک‌جا خاموش نمایید."
        )
    else:
        text = (
            "📘 <b>Growth &amp; Conversion Hub Guide</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ <b>Storefront UX (Zero-cost):</b>\n"
            "• Onboarding trust block, auto 🔥 popular badges, shortage auto-pay, 1-tap renewal, and inline checkout coupons.\n\n"
            "2️⃣ <b>Automated Follow-ups:</b>\n"
            "• Swept every 300s. Respects Tehran quiet hours (except the 15m abandoned-cart R1).\n"
            "• Low-usage trials receive setup guides instead of a hard upsell.\n\n"
            "3️⃣ <b>Financial Incentives (OFF by default):</b>\n"
            "• Discounts never stack; only the single highest valid discount applies (after locked admin coupons)."
        )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="🔙 بازگشت به مرکز رشد" if lang == "fa" else "🔙 Back to Growth Hub",
            callback_data="admin_growth_hub",
            style="danger",
        )
    ]])
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.startswith("growth_funnel_"))
@admin_only
async def growth_funnel_dashboard(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    raw_period = callback.data.replace("growth_funnel_", "", 1)
    days: Optional[int] = None if raw_period == "all" else (7 if raw_period == "7" else 30)

    st = compute_conversion_funnel_stats(days=days)
    leads_cnt = len(get_segment_user_ids("leads"))
    trial_no_buy_cnt = len(get_segment_user_ids("trial_no_buy"))
    churned_cnt = len(get_segment_user_ids("churned"))
    active_cnt = len(get_segment_user_ids("active_buyers"))
    bal_cnt = len(get_segment_user_ids("has_balance"))

    if lang == "fa":
        period_lbl = "کل زمان" if days is None else f"{days} روز اخیر"
        cohort_paid = st.get("cohort_paid_users", st["paid_users"])
        text = (
            f"📊 <b>داشبورد قیف فروش ({period_lbl})</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 کاربران ورودی بازه: <b>{st['total_users']:,}</b>\n"
            f"🧪 دریافت تست: <b>{st['trial_users']:,}</b> ({st['trial_rate']:.1f}%)\n"
            f"💳 خرید از ورودی‌های بازه: <b>{cohort_paid:,}</b> (نرخ تبدیل: <b>{st['overall_conversion_rate']:.1f}%</b>)\n"
            f"🛍 کل خریداران یکتا در بازه: <b>{st['paid_users']:,}</b> | وفادار (≥۲ خرید): <b>{st['repeat_users']:,}</b> ({st['repeat_rate']:.1f}%)\n"
            f"🎯 تبدیل تست به خرید: <b>{st['trial_to_paid_rate']:.1f}%</b> ({st['trial_to_paid_users']:,} نفر)\n\n"
            "🛒 <b>عملکرد ریکاوری و مالی:</b>\n"
            f"• فاکتورهای رهاشده پیگیری‌شده: <b>{st['abandoned_count']:,}</b>\n"
            f"• سفارش‌های نجات‌یافته: <b>{st['recovered_count']:,}</b> ({st['recovery_rate']:.1f}%)\n"
            f"• کل خرید/تمدید موفق بازه: <b>{st['paid_orders_count']:,}</b>\n"
            f"• درآمد فروش سرویس‌ها: <b>{st['total_revenue']:,} تومان</b>\n"
            f"• میانگین ارزش سفارش (AOV): <b>{st['aov']:,} تومان</b>\n\n"
            "🎯 <b>سگمنت‌های زنده برای برودکست:</b>\n"
            f"• نخریده (Leads): <b>{leads_cnt:,}</b> | تست‌گرفته نخریده: <b>{trial_no_buy_cnt:,}</b>\n"
            f"• منقضی/ریزشی: <b>{churned_cnt:,}</b> | مشتریان فعال: <b>{active_cnt:,}</b> | با موجودی: <b>{bal_cnt:,}</b>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text=("✅ ۷ روزه" if days == 7 else "۷ روزه"), callback_data="growth_funnel_7", style="primary"),
                InlineKeyboardButton(text=("✅ ۳۰ روزه" if days == 30 else "۳۰ روزه"), callback_data="growth_funnel_30", style="primary"),
                InlineKeyboardButton(text=("✅ کل" if days is None else "کل"), callback_data="growth_funnel_all", style="primary"),
            ],
            [InlineKeyboardButton(text="📢 برودکست هدفمند به سگمنت‌ها", callback_data="admin_broadcast", style="success")],
            [InlineKeyboardButton(text="🔙 بازگشت به مرکز رشد", callback_data="admin_growth_hub", style="danger")],
        ])
    else:
        period_lbl = "All-Time" if days is None else f"Last {days} Days"
        cohort_paid = st.get("cohort_paid_users", st["paid_users"])
        text = (
            f"📊 <b>Conversion Funnel ({period_lbl})</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 Cohort Signups: <b>{st['total_users']:,}</b>\n"
            f"🧪 Trials Activated: <b>{st['trial_users']:,}</b> ({st['trial_rate']:.1f}%)\n"
            f"💳 Cohort Buyers: <b>{cohort_paid:,}</b> (Conv: <b>{st['overall_conversion_rate']:.1f}%</b>)\n"
            f"🛍 All Paying Users in Window: <b>{st['paid_users']:,}</b> | Repeat (2+): <b>{st['repeat_users']:,}</b> ({st['repeat_rate']:.1f}%)\n"
            f"🎯 Trial → Paid Rate: <b>{st['trial_to_paid_rate']:.1f}%</b> ({st['trial_to_paid_users']:,})\n\n"
            "🛒 <b>Recovery &amp; Revenue:</b>\n"
            f"• Nudged Abandoned Invoices: <b>{st['abandoned_count']:,}</b>\n"
            f"• Recovered Orders: <b>{st['recovered_count']:,}</b> ({st['recovery_rate']:.1f}%)\n"
            f"• Approved Service Orders: <b>{st['paid_orders_count']:,}</b>\n"
            f"• Service Revenue: <b>{st['total_revenue']:,} Toman</b>\n"
            f"• Average Order Value (AOV): <b>{st['aov']:,} Toman</b>\n\n"
            "🎯 <b>Live Broadcast Segments:</b>\n"
            f"• Leads: <b>{leads_cnt:,}</b> | Trial Non-Buyers: <b>{trial_no_buy_cnt:,}</b>\n"
            f"• Churned: <b>{churned_cnt:,}</b> | Active: <b>{active_cnt:,}</b> | Has Balance: <b>{bal_cnt:,}</b>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text=("✅ 7d" if days == 7 else "7d"), callback_data="growth_funnel_7", style="primary"),
                InlineKeyboardButton(text=("✅ 30d" if days == 30 else "30d"), callback_data="growth_funnel_30", style="primary"),
                InlineKeyboardButton(text=("✅ All" if days is None else "All"), callback_data="growth_funnel_all", style="primary"),
            ],
            [InlineKeyboardButton(text="📢 Segmented Broadcast", callback_data="admin_broadcast", style="success")],
            [InlineKeyboardButton(text="🔙 Back to Growth Hub", callback_data="admin_growth_hub", style="danger")],
        ])

    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


# ==============================================================================
# Sub-menus & Parameterized Toggle / Edit Handlers
# ==============================================================================


async def _render_growth_submenu(target, menu_key: str, user_id: int) -> None:
    lang = get_user(user_id).get("lang", "fa")
    s = get_conversion_settings()

    if menu_key == "storefront":
        if lang == "fa":
            text = (
                "🛍 <b>تجربه خرید، اعتمادسازی و تمدید (UX بدون هزینه)</b>\n"
                "<i>کاهش اصطکاک خرید برای کاربران بدون دادن تخفیف اضافه</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>اعتمادسازی /start:</b> {_on_off(s.get('onboarding_social_proof', True), lang)} — نمایش مزایا و امتیاز از <b>{s.get('social_proof_min_reviews', 5)} نظر</b> به بالا\n"
                f"• <b>اولویت منوی خرید اول:</b> {_on_off(s.get('first_buyer_menu_priority', True), lang)} — قرارگیری تست و مشاور AI در ردیف بالای منو\n"
                f"• <b>نشان پرفروش خودکار 🔥:</b> {_on_off(s.get('auto_popular_badge', True), lang)} — حداقل <b>{s.get('auto_popular_min_orders', 3)} سفارش</b> در دسته\n"
                f"• <b>نکته به‌صرفه‌ترین/گیگ:</b> {_on_off(s.get('price_anchoring_hint', True), lang)} — معرفی اقتصادی‌ترین بسته در لیست\n"
                f"• <b>کوپن داخل فاکتور:</b> {_on_off(s.get('checkout_inline_coupon', True), lang)} — ورود سریع کوپن و بازگشت به همان بسته\n"
                f"• <b>پرداخت فقط کسری موجودی:</b> {_on_off(s.get('shortage_autopay_enabled', True), lang)} — واریز مابقی و تحویل خودکار\n"
                f"• <b>دکمه خرید زیر تست:</b> {_on_off(s.get('trial_config_upgrade_cta', True), lang)} — دکمه تبدیل سریع روی پیام کانفیگ تست\n"
                f"• <b>تمدید ۱-کلیک همان بسته:</b> {_on_off(s.get('quick_renew_button', True), lang)} — دکمه تمدید مستقیم در هشدارها و Win-Back\n"
                f"• <b>لحن مشاور فروش AI:</b> {_on_off(s.get('ai_consultative_sales', True), lang)} — راهنمایی خریدار مردد در چت هوش مصنوعی\n"
                f"• <b>لینک‌های کمپین (?start=):</b> {_on_off(s.get('campaign_deeplinks_enabled', True), lang)} — ورود مستقیم به تست، بسته یا کوپن"
            )
        else:
            text = (
                "🛍 <b>Storefront UX &amp; Frictionless Buying (Zero-cost)</b>\n"
                "<i>Improves buyer trust &amp; conversion without discounts</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Welcome Trust Block:</b> {_on_off(s.get('onboarding_social_proof', True), lang)} (from <b>{s.get('social_proof_min_reviews', 5)}</b> reviews)\n"
                f"• <b>1st-Buyer Menu Priority:</b> {_on_off(s.get('first_buyer_menu_priority', True), lang)}\n"
                f"• <b>Auto Popular 🔥 Badge:</b> {_on_off(s.get('auto_popular_badge', True), lang)} (min <b>{s.get('auto_popular_min_orders', 3)}</b> sales)\n"
                f"• <b>Best Value/GB Hint:</b> {_on_off(s.get('price_anchoring_hint', True), lang)}\n"
                f"• <b>Inline Checkout Coupon:</b> {_on_off(s.get('checkout_inline_coupon', True), lang)}\n"
                f"• <b>Shortage Auto-Pay:</b> {_on_off(s.get('shortage_autopay_enabled', True), lang)}\n"
                f"• <b>Trial Config Buy CTA:</b> {_on_off(s.get('trial_config_upgrade_cta', True), lang)}\n"
                f"• <b>1-Tap Quick Renew:</b> {_on_off(s.get('quick_renew_button', True), lang)}\n"
                f"• <b>AI Sales Guidance:</b> {_on_off(s.get('ai_consultative_sales', True), lang)}\n"
                f"• <b>Campaign Deep Links:</b> {_on_off(s.get('campaign_deeplinks_enabled', True), lang)}"
            )
        rows = [
            [_toggle_btn("ux_sp", s, lang), _toggle_btn("ux_mp", s, lang)],
            [_toggle_btn("ux_ap", s, lang), _toggle_btn("ux_pa", s, lang)],
            [_toggle_btn("ux_ic", s, lang), _toggle_btn("ux_sa", s, lang)],
            [_toggle_btn("ux_tu", s, lang), _toggle_btn("ux_qr", s, lang)],
            [_toggle_btn("ux_ai", s, lang), _toggle_btn("ux_dl", s, lang)],
            [
                _edit_btn("sp_mr", s, lang, "حداقل نظر امتیاز" if lang == "fa" else "Min Reviews"),
                _edit_btn("ap_mo", s, lang, "حداقل فروش 🔥" if lang == "fa" else "Min Popular Sales"),
            ],
            [InlineKeyboardButton(
                text="📦 مدیریت نشان دستی بسته‌ها" if lang == "fa" else "📦 Manage Manual Package Badges",
                callback_data="admin_ready_packages",
                style="primary",
            )],
        ]

    elif menu_key == "trial":
        tc = s["trial_checkin"]
        te = s["trial_expired_followup"]
        if lang == "fa":
            text = (
                "🧪 <b>تبدیل تست رایگان به خرید</b>\n"
                "<i>بررسی اتصال واقعی تست + کمک اتصال یا دعوت به خرید</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"1️⃣ <b>چک هوشمند بعد دریافت تست:</b> {_on_off(tc['enabled'], lang)}\n"
                f"   ⏱ تاخیر: <b>{tc['delay_minutes']} دقیقه</b> | حداقل مصرف اتصال: <b>{tc['min_used_mb']} MB</b>\n"
                f"   🎁 تخفیف بعد رضایت: {_on_off(tc['offer_enabled'], lang)} — <b>{tc['offer_discount_percent']}%</b> تا <b>{tc['offer_valid_hours']} ساعت</b>\n\n"
                f"2️⃣ <b>پیگیری پس از اتمام/انقضای تست:</b> {_on_off(te['enabled'], lang)}\n"
                f"   ⏱ تاخیر بعد انقضا: <b>{te['delay_hours']} ساعت</b>\n"
                f"   🎁 تخفیف بعد انقضا: {_on_off(te['offer_enabled'], lang)} — <b>{te['offer_discount_percent']}%</b> تا <b>{te['offer_valid_hours']} ساعت</b>"
            )
        else:
            text = (
                "🧪 <b>Trial-to-Paid Conversion</b>\n"
                "<i>Checks real usage; sends setup help if unused or upgrade CTA if connected</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"1️⃣ <b>Connection Check-in:</b> {_on_off(tc['enabled'], lang)}\n"
                f"   ⏱ Delay: <b>{tc['delay_minutes']}m</b> | Min usage: <b>{tc['min_used_mb']} MB</b>\n"
                f"   🎁 Check-in Offer: {_on_off(tc['offer_enabled'], lang)} — <b>{tc['offer_discount_percent']}%</b> ({tc['offer_valid_hours']}h)\n\n"
                f"2️⃣ <b>Expired-Trial Follow-up:</b> {_on_off(te['enabled'], lang)}\n"
                f"   ⏱ Delay: <b>{te['delay_hours']}h</b>\n"
                f"   🎁 Expiry Offer: {_on_off(te['offer_enabled'], lang)} — <b>{te['offer_discount_percent']}%</b> ({te['offer_valid_hours']}h)"
            )
        rows = [
            [_toggle_btn("tr_ce", s, lang), _toggle_btn("tr_co", s, lang)],
            [_toggle_btn("tr_ee", s, lang), _toggle_btn("tr_eo", s, lang)],
            [
                _edit_btn("tr_dm", s, lang, "تاخیر چک (دقیقه)" if lang == "fa" else "Check-in Delay"),
                _edit_btn("tr_mb", s, lang, "حداقل مصرف MB" if lang == "fa" else "Min MB"),
            ],
            [
                _edit_btn("tr_op", s, lang, "% تخفیف چک" if lang == "fa" else "Check-in %"),
                _edit_btn("tr_oh", s, lang, "اعتبار چک (ساعت)" if lang == "fa" else "Check-in Hrs"),
            ],
            [
                _edit_btn("te_dh", s, lang, "تاخیر انقضا (ساعت)" if lang == "fa" else "Expiry Delay"),
                _edit_btn("te_op", s, lang, "% تخفیف انقضا" if lang == "fa" else "Expiry %"),
            ],
            [
                _edit_btn("te_oh", s, lang, "اعتبار انقضا (ساعت)" if lang == "fa" else "Expiry Hrs"),
                InlineKeyboardButton(
                    text="🧪 تنظیمات سرویس تست" if lang == "fa" else "🧪 Test Service Settings",
                    callback_data="admin_test_service",
                    style="primary",
                ),
            ],
        ]

    elif menu_key == "abandoned":
        ac = s["abandoned_cart"]
        vn = s["viewed_package_nudge"]
        if lang == "fa":
            text = (
                "🛒 <b>ریکاوری سبد رهاشده و یادآور بازدید</b>\n"
                "<i>پیگیری کاربرانی که فاکتور ساخته‌اند یا بسته را دیده‌اند اما خرید را تمام نکرده‌اند</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"1️⃣ <b>یادآور فاکتورهای رهاشده (awaiting_payment):</b> {_on_off(ac['enabled'], lang)}\n"
                f"   ⏱ یادآور اول: <b>{ac['first_reminder_minutes']} دقیقه</b> | یادآور دوم: <b>{ac['second_reminder_hours']} ساعت</b>\n"
                f"   🎁 تخفیف نجات یادآور ۲: {_on_off(ac['rescue_offer_enabled'], lang)} — <b>{ac['rescue_discount_percent']}%</b> تا <b>{ac['rescue_valid_hours']} ساعت</b>\n\n"
                f"2️⃣ <b>یادآور بازدید بسته بدون ساخت فاکتور:</b> {_on_off(vn['enabled'], lang)}\n"
                f"   ⏱ تاخیر: <b>{vn['delay_minutes']} دقیقه</b> | حداقل فاصله تکرار: <b>{vn['cooldown_days']} روز</b>"
            )
        else:
            text = (
                "🛒 <b>Abandoned Cart &amp; View Recovery</b>\n"
                "<i>Recovers unpaid invoices and guides users who browsed plans without ordering</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"1️⃣ <b>Abandoned Invoice Reminders:</b> {_on_off(ac['enabled'], lang)}\n"
                f"   ⏱ R1: <b>{ac['first_reminder_minutes']}m</b> | R2: <b>{ac['second_reminder_hours']}h</b>\n"
                f"   🎁 Rescue Offer (R2): {_on_off(ac['rescue_offer_enabled'], lang)} — <b>{ac['rescue_discount_percent']}%</b> ({ac['rescue_valid_hours']}h)\n\n"
                f"2️⃣ <b>Viewed-Package Nudge (No Invoice):</b> {_on_off(vn['enabled'], lang)}\n"
                f"   ⏱ Delay: <b>{vn['delay_minutes']}m</b> | Cooldown: <b>{vn['cooldown_days']}d</b>"
            )
        rows = [
            [_toggle_btn("ac_en", s, lang), _toggle_btn("ac_ro", s, lang)],
            [_toggle_btn("vn_en", s, lang)],
            [
                _edit_btn("ac_r1", s, lang, "یادآور ۱ (دقیقه)" if lang == "fa" else "R1 (min)"),
                _edit_btn("ac_r2", s, lang, "یادآور ۲ (ساعت)" if lang == "fa" else "R2 (hr)"),
            ],
            [
                _edit_btn("ac_rp", s, lang, "% تخفیف نجات" if lang == "fa" else "Rescue %"),
                _edit_btn("ac_rh", s, lang, "اعتبار نجات (ساعت)" if lang == "fa" else "Rescue Hrs"),
            ],
            [
                _edit_btn("vn_dm", s, lang, "تاخیر بازدید (دقیقه)" if lang == "fa" else "View Delay"),
                _edit_btn("vn_cd", s, lang, "فاصله تکرار (روز)" if lang == "fa" else "View Cooldown"),
            ],
        ]

    elif menu_key == "winback":
        wb = s["winback"]
        days_list = ", ".join(str(d) for d in (wb.get("days_after_expiry") or [3, 7]))
        if lang == "fa":
            text = (
                "🔄 <b>بازگشت مشتریان منقضی‌شده (Win-Back)</b>\n"
                "<i>یادآوری تمدید با حفظ لینک اشتراک قبلی پس از اتمام سرویس</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>وضعیت کمپین Win-Back:</b> {_on_off(wb['enabled'], lang)}\n"
                f"• <b>روزهای ارسال پس از انقضا:</b> <b>{html.escape(days_list)}</b> روز بعد انقضا\n"
                f"• <b>تخفیف خوش‌آمد بازگشت:</b> {_on_off(wb['offer_enabled'], lang)} — <b>{wb['offer_discount_percent']}%</b> (اعتبار <b>{wb['offer_valid_hours']} ساعت</b>)"
            )
        else:
            text = (
                "🔄 <b>Win-Back Campaigns</b>\n"
                "<i>Re-engages churned buyers after expiry with 1-tap same-link renewal</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Win-Back Status:</b> {_on_off(wb['enabled'], lang)}\n"
                f"• <b>Trigger Days After Expiry:</b> <b>{html.escape(days_list)}</b>d\n"
                f"• <b>Win-Back Discount:</b> {_on_off(wb['offer_enabled'], lang)} — <b>{wb['offer_discount_percent']}%</b> ({wb['offer_valid_hours']}h)"
            )
        rows = [
            [_toggle_btn("wb_en", s, lang), _toggle_btn("wb_of", s, lang)],
            [_edit_btn("wb_ds", s, lang, "روزهای یادآوری بعد انقضا" if lang == "fa" else "Trigger Days After Expiry")],
            [
                _edit_btn("wb_op", s, lang, "% تخفیف بازگشت" if lang == "fa" else "Discount %"),
                _edit_btn("wb_oh", s, lang, "اعتبار (ساعت)" if lang == "fa" else "Valid Hrs"),
            ],
        ]

    elif menu_key == "incentives":
        fp = s["first_purchase_offer"]
        tr = s["two_sided_referral"]
        tb = s["wallet_topup_bonus"]
        lc = s["loyalty_cashback"]
        if lang == "fa":
            text = (
                "🎁 <b>مشوق‌ها و تخفیف‌های مالی (بدون جمع شدن تخفیف)</b>\n"
                "<i>قانون امن: فقط بیشترین تخفیف تکی اعمال می‌شود</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"1️⃣ <b>تخفیف خرید اول:</b> {_on_off(fp['enabled'], lang)} — <b>{fp['discount_percent']}%</b> تا <b>{fp['valid_hours']} ساعت</b> بعد ثبت‌نام\n"
                f"2️⃣ <b>رفرال دوطرفه (هدیه دوست):</b> {_on_off(tr['enabled'], lang)} — <b>{tr['invitee_discount_percent']}%</b> تخفیف + <b>{tr['invitee_bonus_toman']:,} ت</b> (مهلت <b>{tr['valid_hours']} ساعت</b>)\n"
                f"3️⃣ <b>بونوس شارژ کیف پول:</b> {_on_off(tb['enabled'], lang)} — از <b>{tb['min_amount']:,} ت</b> ← <b>+{tb['bonus_percent']}%</b>\n"
                f"4️⃣ <b>کش‌بک وفاداری بعد خرید:</b> {_on_off(lc['enabled'], lang)} — <b>{lc['cashback_percent']}%</b> برگشت (حداقل خرید: <b>{lc.get('min_order_amount', 0):,} ت</b>)"
            )
        else:
            text = (
                "🎁 <b>Financial Incentives (Non-Stacking Safe)</b>\n"
                "<i>Only the single highest valid discount applies</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"1️⃣ <b>First-Purchase Offer:</b> {_on_off(fp['enabled'], lang)} — <b>{fp['discount_percent']}%</b> ({fp['valid_hours']}h)\n"
                f"2️⃣ <b>Two-Sided Referral:</b> {_on_off(tr['enabled'], lang)} — <b>{tr['invitee_discount_percent']}%</b> + <b>{tr['invitee_bonus_toman']:,} T</b> ({tr['valid_hours']}h)\n"
                f"3️⃣ <b>Wallet Top-Up Bonus:</b> {_on_off(tb['enabled'], lang)} — min <b>{tb['min_amount']:,} T</b> → <b>+{tb['bonus_percent']}%</b>\n"
                f"4️⃣ <b>Loyalty Cashback:</b> {_on_off(lc['enabled'], lang)} — <b>{lc['cashback_percent']}%</b> credit (min <b>{lc.get('min_order_amount', 0):,} T</b>)"
            )
        rows = [
            [_toggle_btn("fp_en", s, lang), _toggle_btn("rf_en", s, lang)],
            [_toggle_btn("tb_en", s, lang), _toggle_btn("lc_en", s, lang)],
            [
                _edit_btn("fp_dp", s, lang, "% خرید اول" if lang == "fa" else "1st Buy %"),
                _edit_btn("fp_vh", s, lang, "ساعت خرید اول" if lang == "fa" else "1st Buy Hrs"),
            ],
            [
                _edit_btn("rf_dp", s, lang, "% هدیه دوست" if lang == "fa" else "Ref %"),
                _edit_btn("rf_bt", s, lang, "تومان دوست" if lang == "fa" else "Ref Bonus T"),
            ],
            [
                _edit_btn("rf_vh", s, lang, "اعتبار رفرال (ساعت)" if lang == "fa" else "Ref Hrs"),
                _edit_btn("tb_ma", s, lang, "حداقل شارژ" if lang == "fa" else "Bonus Min T"),
            ],
            [
                _edit_btn("tb_bp", s, lang, "% بونوس شارژ" if lang == "fa" else "Bonus %"),
                _edit_btn("lc_cp", s, lang, "% کش‌بک خرید" if lang == "fa" else "Cashback %"),
            ],
            [_edit_btn("lc_mo", s, lang, "حداقل خرید کش‌بک" if lang == "fa" else "Cashback Min T")],
            [InlineKeyboardButton(
                text="🛑 خاموش کردن همه مشوق‌های مالی" if lang == "fa" else "🛑 Turn OFF All Financial Incentives",
                callback_data="growth_confirm_disable_incentives",
                style="danger",
            )],
        ]

    elif menu_key == "channel":
        oc = s["optional_channel_reward"]
        fj = configs_pool.get("force_join_settings", {}) or {}
        opt_ch = fj.get("optional_channel", {}) or {}
        opt_active = bool(opt_ch.get("enabled") and opt_ch.get("url"))
        rtype = oc.get("reward_type", "balance")
        if lang == "fa":
            rtype_lbl = "💰 اعتبار کیف پول" if rtype == "balance" else "🏷 تخفیف خودکار"
            ch_status = "🟢 تنظیم و فعال" if opt_active else "⚠️ هنوز در «عضویت اجباری ← کانال اختیاری» تنظیم نشده"
            text = (
                "📣 <b>پاداش عضویت در کانال اختیاری</b>\n"
                "<i>تشویق به عضویت در کانال بدون بستن راه کاربر جدید</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>وضعیت کانال اختیاری:</b> <b>{ch_status}</b>\n"
                f"• <b>پاداش عضویت:</b> {_on_off(oc['enabled'], lang)}\n"
                f"• <b>نوع جایزه:</b> <b>{rtype_lbl}</b>\n"
                f"• <b>مبلغ اعتبار هدیه:</b> <b>{oc['amount_toman']:,} تومان</b>\n"
                f"• <b>درصد تخفیف هدیه:</b> <b>{oc['discount_percent']}%</b> (اعتبار <b>{oc['valid_hours']} ساعت</b>)"
            )
        else:
            rtype_lbl = "💰 Wallet Credit" if rtype == "balance" else "🏷 Auto Discount"
            ch_status = "🟢 Active" if opt_active else "⚠️ Not set in Force-Join → Optional Channel"
            text = (
                "📣 <b>Optional Channel Join Reward</b>\n"
                "<i>Incentivizes joining your channel without blocking entry</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Optional Channel:</b> <b>{ch_status}</b>\n"
                f"• <b>Reward Status:</b> {_on_off(oc['enabled'], lang)}\n"
                f"• <b>Reward Type:</b> <b>{rtype_lbl}</b>\n"
                f"• <b>Wallet Credit:</b> <b>{oc['amount_toman']:,} Toman</b>\n"
                f"• <b>Discount Gift:</b> <b>{oc['discount_percent']}%</b> ({oc['valid_hours']}h valid)"
            )
        rows = [
            [_toggle_btn("oc_en", s, lang)],
            [InlineKeyboardButton(
                text=f"نوع جایزه: {rtype_lbl} (تغییر)" if lang == "fa" else f"Type: {rtype_lbl} (Switch)",
                callback_data="growth_cycle_channel_type",
                style="primary",
            )],
            [
                _edit_btn("oc_at", s, lang, "مبلغ اعتبار" if lang == "fa" else "Amount T"),
                _edit_btn("oc_dp", s, lang, "درصد تخفیف" if lang == "fa" else "Discount %"),
            ],
            [
                _edit_btn("oc_vh", s, lang, "اعتبار (ساعت)" if lang == "fa" else "Valid Hrs"),
                InlineKeyboardButton(
                    text="📣 تنظیم کانال اختیاری" if lang == "fa" else "📣 Force-Join Settings",
                    callback_data="admin_force_join",
                    style="primary",
                ),
            ],
        ]

    else:  # general
        if lang == "fa":
            text = (
                "⚙️ <b>تنظیمات موتور خودکار، ساعات سکوت و ابزارها</b>\n"
                "<i>کنترل زمان‌بندی پیام‌های خودکار، اجرای دستی چرخه و بازنشانی امن</i>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>کلید اصلی موتور تبدیل خودکار:</b> {_on_off(s.get('enabled'), lang)}\n"
                f"• <b>ساعات سکوت شب ({s.get('quiet_start_hour', 23)} تا {s.get('quiet_end_hour', 9)} تهران):</b> {_on_off(s.get('quiet_hours_enabled'), lang)}\n\n"
                "💡 <i>برای تنظیم ۱۰ قابلیت تجربه خرید، از بخش «🛍 تجربه خرید و UX» در منوی قبلی استفاده کنید.</i>"
            )
        else:
            text = (
                "⚙️ <b>Engine, Quiet Hours &amp; Admin Tools</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Master Auto Engine:</b> {_on_off(s.get('enabled'), lang)}\n"
                f"• <b>Quiet Hours ({s.get('quiet_start_hour', 23)}-{s.get('quiet_end_hour', 9)} Tehran):</b> {_on_off(s.get('quiet_hours_enabled'), lang)}\n\n"
                "💡 <i>Manage the 10 zero-cost UX features under Storefront UX.</i>"
            )
        rows = [
            [_toggle_btn("en_ms", s, lang), _toggle_btn("qh_en", s, lang)],
            [
                _edit_btn("qh_sh", s, lang, "شروع سکوت" if lang == "fa" else "Quiet Start"),
                _edit_btn("qh_eh", s, lang, "پایان سکوت" if lang == "fa" else "Quiet End"),
            ],
            [InlineKeyboardButton(
                text="▶️ اجرای دستی چرخه بررسی الان" if lang == "fa" else "▶️ Run Conversion Cycle Now",
                callback_data="growth_run_cycle_now",
                style="success",
            )],
            [InlineKeyboardButton(
                text="♻️ بازگشت به پیش‌فرض امن" if lang == "fa" else "♻️ Restore Safe Defaults",
                callback_data="growth_confirm_reset_defaults",
                style="danger",
            )],
        ]

    rows.append([InlineKeyboardButton(
        text="🔙 بازگشت به مرکز رشد" if lang == "fa" else "🔙 Back to Growth Hub",
        callback_data="admin_growth_hub",
        style="danger",
    )])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    if isinstance(target, CallbackQuery):
        await safe_edit_or_send_text(target, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    elif isinstance(target, Message):
        await target.answer(text, reply_markup=kb, parse_mode=ParseMode.HTML)


@router.callback_query(F.data.startswith("growth_menu_"))
@admin_only
async def growth_submenu_handler(callback: CallbackQuery):
    menu_key = callback.data.replace("growth_menu_", "", 1)
    if menu_key not in ("storefront", "trial", "abandoned", "winback", "incentives", "channel", "general"):
        menu_key = "general"
    await _render_growth_submenu(callback, menu_key, callback.from_user.id)
    await safe_answer(callback)


async def _apply_toggle(callback: CallbackQuery, tid: str) -> None:
    meta = GROWTH_TOGGLE_META.get(tid)
    lang = get_user(callback.from_user.id).get("lang", "fa")
    if not meta:
        await safe_answer(callback, "❌", alert=True)
        return
    s = get_conversion_settings()
    sec = meta["section"]
    key = meta["key"]
    cur = bool(_get_setting_val(s, sec, key))
    new_val = not cur
    update_conversion_settings(None if sec == "root" else sec, **{key: new_val})
    lbl = meta["label_fa"] if lang == "fa" else meta["label_en"]
    await safe_answer(callback, f"{lbl}: {_on_off(new_val, lang)}")
    back_menu = meta["back_menu"]
    if back_menu == "hub":
        await _render_growth_hub(callback, callback.from_user.id, is_edit=True)
    else:
        await _render_growth_submenu(callback, back_menu, callback.from_user.id)


@router.callback_query(F.data.startswith("gt:"))
@admin_only
async def growth_compact_toggle(callback: CallbackQuery):
    tid = callback.data.split(":", 1)[1]
    await _apply_toggle(callback, tid)


@router.callback_query(F.data.startswith("growth_toggle:"))
@admin_only
async def growth_toggle_setting(callback: CallbackQuery):
    """Backward-compatible handler for any previously sent inline toggle buttons."""
    parts = callback.data.split(":")
    if len(parts) != 4:
        await safe_answer(callback, "❌", alert=True)
        return
    _, section, key, _ = parts
    tid = _LEGACY_TOGGLE_MAP.get((section, key))
    if tid:
        await _apply_toggle(callback, tid)
        return
    await safe_answer(callback, "❌", alert=True)


@router.callback_query(F.data == "growth_cycle_channel_type")
@admin_only
async def growth_cycle_channel_type(callback: CallbackQuery):
    s = get_conversion_settings()
    cur = (s.get("optional_channel_reward") or {}).get("reward_type", "balance")
    nxt = "discount" if cur == "balance" else "balance"
    update_conversion_settings("optional_channel_reward", reward_type=nxt)
    lang = get_user(callback.from_user.id).get("lang", "fa")
    await safe_answer(callback, "✅ تغییر یافت" if lang == "fa" else "✅ Switched")
    await _render_growth_submenu(callback, "channel", callback.from_user.id)


async def _open_field_edit_prompt(callback: CallbackQuery, fid: str) -> None:
    meta = GROWTH_FIELD_META.get(fid)
    lang = get_user(callback.from_user.id).get("lang", "fa")
    if not meta:
        await safe_answer(callback, "❌", alert=True)
        return

    admin_id = callback.from_user.id
    s = get_conversion_settings()
    cur_val = _get_setting_val(s, meta["section"], meta["key"])
    if isinstance(cur_val, list):
        cur_txt = ", ".join(str(x) for x in cur_val)
    elif isinstance(cur_val, int):
        cur_txt = f"{cur_val:,}"
    else:
        cur_txt = str(cur_val)

    back_menu = meta["back_menu"]
    user_states[admin_id] = {
        "awaiting_growth_setting": {
            "fid": fid,
            "section": meta["section"],
            "key": meta["key"],
            "kind": meta["kind"],
            "min": meta["min"],
            "max": meta["max"],
            "max_items": meta.get("max_items", 5),
            "back_menu": back_menu,
        },
        "timestamp": now_tehran_iso(),
    }

    title = meta["title_fa"] if lang == "fa" else meta["title_en"]
    help_txt = meta["help_fa"] if lang == "fa" else meta["help_en"]
    unit = meta["unit_fa"] if lang == "fa" else meta["unit_en"]
    if meta["kind"] == "int_list":
        hint = (
            f"• بازه هر عدد: <b>{meta['min']}</b> تا <b>{meta['max']}</b> (حداکثر {meta.get('max_items', 5)} عدد با کاما)\n\n"
            f"مقدار جدید را بفرستید (یا /cancel بزنید):"
            if lang == "fa"
            else f"• Range per day: <b>{meta['min']}</b> – <b>{meta['max']}</b> (up to {meta.get('max_items', 5)} numbers)\n\n"
            f"Send new value (or /cancel):"
        )
    else:
        hint = (
            f"• بازه مجاز: <b>{meta['min']:,}</b> تا <b>{meta['max']:,}</b> {unit}\n\n"
            f"لطفاً عدد جدید را ارسال کنید (یا /cancel بزنید):"
            if lang == "fa"
            else f"• Allowed Range: <b>{meta['min']:,}</b> – <b>{meta['max']:,}</b> {unit}\n\n"
            f"Send the new integer value (or /cancel):"
        )

    prompt = (
        f"✏️ <b>{html.escape(title)}</b>\n\n"
        f"ℹ️ <i>{help_txt}</i>\n\n"
        f"• {'مقدار فعلی' if lang == 'fa' else 'Current'}: <code>{html.escape(cur_txt)}</code> {unit}\n"
        f"{hint}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=t("cancel_4197bafba5", lang),
            callback_data=f"growth_cancel_edit_{back_menu}",
            style="danger",
        )
    ]])
    await safe_edit_or_send_text(callback, prompt, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.startswith("ge:"))
@admin_only
async def growth_compact_edit(callback: CallbackQuery):
    fid = callback.data.split(":", 1)[1]
    await _open_field_edit_prompt(callback, fid)


@router.callback_query(F.data.startswith("growth_edit:"))
@admin_only
async def growth_edit_prompt(callback: CallbackQuery):
    """Backward-compatible handler for any previously sent inline edit buttons."""
    parts = callback.data.split(":")
    if len(parts) != 6:
        await safe_answer(callback, "❌", alert=True)
        return
    _, section, key, _, _, _ = parts
    fid = _LEGACY_FIELD_MAP.get((section, key))
    if fid:
        await _open_field_edit_prompt(callback, fid)
        return
    await safe_answer(callback, "❌", alert=True)


@router.callback_query(F.data.startswith("growth_cancel_edit_"))
@admin_only
async def growth_cancel_edit(callback: CallbackQuery):
    back_menu = callback.data.replace("growth_cancel_edit_", "", 1)
    user_states.pop(callback.from_user.id, None)
    await safe_answer(callback)
    await _render_growth_submenu(callback, back_menu, callback.from_user.id)


def _cancel_edit_kb(back_menu: str, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=t("cancel_4197bafba5", lang),
            callback_data=f"growth_cancel_edit_{back_menu}",
            style="danger",
        )
    ]])


@router.message(
    IsAdmin(),
    F.text,
    lambda m: bool((user_states.get(m.from_user.id, {}) or {}).get("awaiting_growth_setting"))
    and (not (m.text or "").strip().startswith("/") or (m.text or "").strip() == "/cancel"),
)
async def growth_save_numeric_setting(message: Message):
    admin_id = message.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    spec = (user_states.get(admin_id, {}) or {}).get("awaiting_growth_setting") or {}
    back_menu = spec.get("back_menu", "general")
    kind = spec.get("kind", "int")

    raw = (message.text or "").strip()
    if raw == "/cancel":
        user_states.pop(admin_id, None)
        await message.reply(t("cancelled_68c51319f6", lang))
        await _render_growth_submenu(message, back_menu, admin_id)
        return

    min_v = int(spec.get("min", 0))
    max_v = int(spec.get("max", 10000000))
    section = spec.get("section")
    key = spec.get("key")

    if kind == "int_list":
        normalized = raw.translate(_PERSIAN_ARABIC_DIGITS)
        tokens = [tok for tok in re.split(r"[\s,،؛/|]+", normalized.strip()) if tok]
        parsed: List[int] = []
        valid = bool(tokens)
        for tok in tokens:
            try:
                num = int(tok)
            except ValueError:
                valid = False
                break
            if num < min_v or num > max_v:
                valid = False
                break
            parsed.append(num)
        max_items = int(spec.get("max_items", 5))
        if not valid or not parsed:
            await message.reply(
                f"❌ لطفاً بین ۱ تا {max_items} عدد معتبر (بین {min_v} تا {max_v}) با کاما بفرستید؛ مثلاً: <code>3, 7</code>"
                if lang == "fa"
                else f"❌ Please enter 1–{max_items} integers between {min_v} and {max_v} separated by commas (e.g. <code>3, 7</code>).",
                parse_mode=ParseMode.HTML,
                reply_markup=_cancel_edit_kb(back_menu, lang),
            )
            return
        deduped = sorted(set(parsed))[:max_items]
        update_conversion_settings(None if section == "root" else section, **{key: deduped})
        user_states.pop(admin_id, None)
        saved_disp = ", ".join(str(x) for x in deduped)
        await message.reply(
            f"✅ مقدار جدید (<code>{html.escape(saved_disp)}</code>) با موفقیت ذخیره شد."
            if lang == "fa"
            else f"✅ New values (<code>{html.escape(saved_disp)}</code>) saved.",
            parse_mode=ParseMode.HTML,
        )
        await _render_growth_submenu(message, back_menu, admin_id)
        return

    try:
        val = int(_normalize_digits(raw))
    except ValueError:
        await message.reply(
            "❌ لطفاً یک عدد صحیح معتبر ارسال کنید." if lang == "fa" else "❌ Please enter a valid integer.",
            reply_markup=_cancel_edit_kb(back_menu, lang),
        )
        return

    if val < min_v or val > max_v:
        await message.reply(
            f"⚠️ عدد باید بین <b>{min_v:,}</b> و <b>{max_v:,}</b> باشد."
            if lang == "fa"
            else f"⚠️ Value must be between <b>{min_v:,}</b> and <b>{max_v:,}</b>.",
            parse_mode=ParseMode.HTML,
            reply_markup=_cancel_edit_kb(back_menu, lang),
        )
        return

    update_conversion_settings(None if section == "root" else section, **{key: val})
    user_states.pop(admin_id, None)

    await message.reply(
        f"✅ مقدار جدید (<code>{val:,}</code>) با موفقیت ذخیره شد."
        if lang == "fa"
        else f"✅ New value (<code>{val:,}</code>) saved.",
        parse_mode=ParseMode.HTML,
    )
    await _render_growth_submenu(message, back_menu, admin_id)


# ==============================================================================
# Safe Batch Actions & Manual Cycle Runner
# ==============================================================================


@router.callback_query(F.data == "growth_run_cycle_now")
@admin_only
async def growth_run_cycle_now(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    bot_inst = callback.bot or get_bot()
    res = await run_conversion_engine_cycle(bot_inst)
    if res.get("skipped"):
        skip_reason = html.escape(str(res["skipped"]))
        alert_txt = (
            f"ℹ️ چرخه اجرا نشد (وضعیت: {skip_reason})"
            if lang == "fa"
            else f"ℹ️ Cycle skipped ({skip_reason})"
        )
    elif res.get("changed"):
        alert_txt = (
            "✅ چرخه بررسی و پیگیری با موفقیت اجرا شد و پیام‌های واجدشرایط ارسال شدند."
            if lang == "fa"
            else "✅ Conversion cycle ran and processed eligible nudges."
        )
    else:
        alert_txt = (
            "✅ چرخه بررسی انجام شد؛ مورد جدیدی برای ارسال در این لحظه نبود."
            if lang == "fa"
            else "✅ Conversion cycle finished; no new nudges due right now."
        )
    await safe_answer(callback, alert_txt, alert=True)


@router.callback_query(F.data == "growth_confirm_disable_incentives")
@admin_only
async def growth_confirm_disable_incentives(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    text = (
        "⚠️ <b>خاموش کردن همه مشوق‌های مالی</b>\n\n"
        "با تایید این گزینه، تمام ۹ مشوق مالی و تخفیف خودکار (تخفیف خرید اول، تخفیف تست، نجات سبد، بازگشت، بونوس شارژ، کش‌بک، رفرال دوطرفه و جایزه کانال) خاموش می‌شوند.\n"
        "تنظیمات UX و زمان‌بندی‌ها دست‌نخورده باقی می‌مانند."
        if lang == "fa"
        else "⚠️ <b>Disable All Financial Incentives</b>\n\n"
        "This turns OFF all 9 financial incentives and discount offers while keeping storefront UX and timings intact."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ بله، همه خاموش شوند" if lang == "fa" else "✅ Yes, Turn All OFF", callback_data="growth_do_disable_incentives", style="danger"),
            InlineKeyboardButton(text=t("cancel_4197bafba5", lang), callback_data="growth_menu_incentives", style="primary"),
        ]
    ])
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data == "growth_do_disable_incentives")
@admin_only
async def growth_do_disable_incentives(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    reset_conversion_settings("incentives_off")
    await safe_answer(
        callback,
        "✅ تمام مشوق‌های مالی خاموش شدند." if lang == "fa" else "✅ All financial incentives disabled.",
        alert=True,
    )
    await _render_growth_submenu(callback, "incentives", callback.from_user.id)


@router.callback_query(F.data == "growth_confirm_reset_defaults")
@admin_only
async def growth_confirm_reset_defaults(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    text = (
        "♻️ <b>بازنشانی مرکز رشد به پیش‌فرض امن</b>\n\n"
        "تمامی اعداد و وضعیت‌های مرکز رشد به حالت کارخانه برمی‌گردند (تجربه خرید UX روشن، مشوق‌های مالی خاموش، ساعات سکوت ۲۳ تا ۹)."
        if lang == "fa"
        else "♻️ <b>Restore Safe Factory Defaults</b>\n\n"
        "Resets all Conversion Hub settings to factory defaults (UX ON, financial incentives OFF, quiet hours 23-9)."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="♻️ تایید بازنشانی" if lang == "fa" else "♻️ Confirm Reset", callback_data="growth_do_reset_defaults", style="danger"),
            InlineKeyboardButton(text=t("cancel_4197bafba5", lang), callback_data="growth_menu_general", style="primary"),
        ]
    ])
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data == "growth_do_reset_defaults")
@admin_only
async def growth_do_reset_defaults(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    reset_conversion_settings("factory")
    await safe_answer(
        callback,
        "♻️ تنظیمات مرکز رشد به پیش‌فرض امن بازگشت." if lang == "fa" else "♻️ Safe defaults restored.",
        alert=True,
    )
    await _render_growth_submenu(callback, "general", callback.from_user.id)


# ==============================================================================
# Campaign Deep-Link Builder
# ==============================================================================


async def _get_bot_username(bot_inst: Optional[Bot]) -> str:
    if not bot_inst:
        return "YourBot"
    try:
        me = await bot_inst.get_me()
        return me.username or "YourBot"
    except Exception:
        return "YourBot"


@router.callback_query(F.data == "growth_deeplink_builder")
@admin_only
async def growth_deeplink_builder(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    s = get_conversion_settings()
    dl_enabled = bool(s.get("campaign_deeplinks_enabled", True))
    bot_inst = callback.bot or get_bot()
    uname = await _get_bot_username(bot_inst)

    trial_url = f"https://t.me/{uname}?start=trial"
    buy_url = f"https://t.me/{uname}?start=buy"

    rows = [
        [
            InlineKeyboardButton(text="🎁 کپی لینک تست مستقیم" if lang == "fa" else "🎁 Copy Trial Link", copy_text=CopyTextButton(text=trial_url), style="success"),
            InlineKeyboardButton(text="🛒 کپی لینک فروشگاه" if lang == "fa" else "🛒 Copy Shop Link", copy_text=CopyTextButton(text=buy_url), style="primary"),
        ]
    ]

    for cat in READY_PACKAGES.get("categories", []):
        if not cat.get("is_active", True):
            continue
        cid = cat.get("id")
        if cid is None:
            continue
        icon = cat.get("icon", "📦")
        cname = cat.get("name") if lang == "fa" else (cat.get("name_en") or cat.get("name"))
        rows.append([InlineKeyboardButton(
            text=f"{icon} لینک دسته‌بندی {cname}" if lang == "fa" else f"{icon} Category: {cname}",
            callback_data=f"growth_dl_cat_{cid}",
        )])
        if len(rows) >= 22:
            break

    public_coupons = [
        c for c in COUPONS.values()
        if isinstance(c, dict) and c.get("status") == "active" and c.get("coupon_type", "normal") != "admin_special"
    ]
    if public_coupons:
        rows.append([InlineKeyboardButton(
            text="🏷️ لینک‌های کوپن تخفیف فعال" if lang == "fa" else "🏷️ Active Coupon Deep Links",
            callback_data="growth_dl_coupons",
            style="primary",
        )])

    rows.append([InlineKeyboardButton(
        text="🔙 بازگشت به مرکز رشد" if lang == "fa" else "🔙 Back to Growth Hub",
        callback_data="admin_growth_hub",
        style="danger",
    )])

    warn_line = ""
    if not dl_enabled:
        warn_line = (
            "\n⚠️ <i>توجه: هم‌اکنون قابلیت «لینک‌های کمپین» در تجربه خرید خاموش است؛ برای کارکرد لینک‌ها آن را روشن کنید.</i>\n"
            if lang == "fa"
            else "\n⚠️ <i>Note: Campaign Deep Links are currently OFF in Storefront UX settings.</i>\n"
        )

    text = (
        "🔗 <b>سازنده لینک‌های کمپین و تبلیغات (Deep Link)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• 🎁 <b>تست مستقیم:</b> <code>{html.escape(trial_url)}</code>\n"
        f"• 🛒 <b>فروشگاه:</b> <code>{html.escape(buy_url)}</code>{warn_line}\n\n"
        "برای ساخت لینک مستقیم برای هر دسته، بسته یا کد تخفیف، از دکمه‌های زیر انتخاب کنید:"
        if lang == "fa"
        else "🔗 <b>Campaign Deep-Link Builder</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• 🎁 <b>Direct Trial:</b> <code>{html.escape(trial_url)}</code>\n"
        f"• 🛒 <b>Shop:</b> <code>{html.escape(buy_url)}</code>{warn_line}\n\n"
        "Select a category or active public coupon below to generate direct links:"
    )
    await safe_edit_or_send_text(callback, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.startswith("growth_dl_cat_"))
@admin_only
async def growth_deeplink_category(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    try:
        cid = int(callback.data.replace("growth_dl_cat_", "", 1))
    except ValueError:
        await safe_answer(callback, "❌", alert=True)
        return

    cat = next((c for c in READY_PACKAGES.get("categories", []) if c.get("id") == cid), None)
    if not cat:
        await safe_answer(callback, "❌", alert=True)
        return

    uname = await _get_bot_username(callback.bot or get_bot())
    cat_url = f"https://t.me/{uname}?start=cat_{cid}"
    cname = cat.get("name") if lang == "fa" else (cat.get("name_en") or cat.get("name"))

    lines = [f"🔗 <b>{html.escape(str(cname))}</b>", f"• دسته: <code>{html.escape(cat_url)}</code>"]
    rows = [[InlineKeyboardButton(
        text="📋 کپی لینک کل دسته" if lang == "fa" else "📋 Copy Category Link",
        copy_text=CopyTextButton(text=cat_url),
        style="success",
    )]]

    active_pkgs = [p for p in cat.get("packages", []) if p.get("is_active", True)][:25]
    for pkg in active_pkgs:
        pid = pkg.get("id")
        if pid is None:
            continue
        vol = pkg.get("volume") or 0
        days = pkg.get("days") or 30
        price = pkg.get("price") or 0
        vol_txt = ("نامحدود" if vol == 0 else f"{vol}G") if lang == "fa" else ("Unlimited" if vol == 0 else f"{vol}GB")
        pkg_url = f"https://t.me/{uname}?start=pkg_{cid}_{pid}"
        candidate = f"• {vol_txt}/{days}d ({price:,}): <code>{html.escape(pkg_url)}</code>"
        if sum(len(l) + 1 for l in lines) + len(candidate) < 3800:
            lines.append(candidate)
        rows.append([InlineKeyboardButton(
            text=f"📋 {vol_txt} / {days}d — {price:,}",
            copy_text=CopyTextButton(text=pkg_url),
            style="primary",
        )])

    rows.append([InlineKeyboardButton(
        text="🔙 بازگشت" if lang == "fa" else "🔙 Back",
        callback_data="growth_deeplink_builder",
        style="danger",
    )])

    await safe_edit_or_send_text(
        callback,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )
    await safe_answer(callback)


@router.callback_query(F.data == "growth_dl_coupons")
@admin_only
async def growth_deeplink_coupons(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    uname = await _get_bot_username(callback.bot or get_bot())
    active_coupons = [
        (code, c)
        for code, c in COUPONS.items()
        if isinstance(c, dict)
        and c.get("status") == "active"
        and c.get("coupon_type", "normal") != "admin_special"
    ]
    lines = ["🏷️ <b>لینک‌های مستقیم کوپن‌های عمومی فعال:</b>" if lang == "fa" else "🏷️ <b>Active Public Coupon Deep Links:</b>"]
    rows = []
    if not active_coupons:
        lines.append(
            "ℹ️ هیچ کوپن عمومی فعالی یافت نشد (کوپن‌های قفل‌شده اختصاصی ادمین در کمپین عمومی نمایش داده نمی‌شوند)."
            if lang == "fa"
            else "ℹ️ No active public coupons found (locked admin coupons are excluded)."
        )
    else:
        for code, c in active_coupons[:15]:
            url = f"https://t.me/{uname}?start=coupon_{code}"
            disc = c.get("discount", 0)
            lines.append(f"• <code>{html.escape(str(code))}</code> ({disc}%): <code>{html.escape(url)}</code>")
            rows.append([InlineKeyboardButton(
                text=f"📋 {str(code)[:24]} ({disc}%)",
                copy_text=CopyTextButton(text=url),
                style="primary",
            )])

    rows.append([InlineKeyboardButton(
        text="🔙 بازگشت" if lang == "fa" else "🔙 Back",
        callback_data="growth_deeplink_builder",
        style="danger",
    )])
    await safe_edit_or_send_text(
        callback,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode=ParseMode.HTML,
    )
    await safe_answer(callback)
