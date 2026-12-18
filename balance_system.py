"""
balance_system.py
-----------------
سیستم افزایش موجودی کاربران با پیشنهاد خودکار مبالغ
بر اساس ارزان‌ترین بسته هر دسته
"""

from strings import t
import html as html_module
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List, Tuple

from database import TEHRAN_TZ, now_tehran, now_tehran_iso

from aiogram import F
from aiogram.types import (
    CallbackQuery,
    Message,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    CopyTextButton,
    ReplyKeyboardRemove,
)
from aiogram.enums import ParseMode
from utils.guards import admin_only
from utils.helpers import safe_answer
from utils.payment_guard import order_guard, payment_guard, PaymentInProgressError


def _cancel_balance_sms_reservation_safe(order_id: int) -> None:
    try:
        sms_mgr = getattr(_main, 'sms_payment_manager', None) if _main is not None else None
        if sms_mgr is not None:
            sms_mgr.db.cancel_reservation(order_id)
    except Exception:
        pass


def _shortage_outcome_label(outcome: str, lang: str = "fa") -> str:
    key = str(outcome or "").strip()
    if lang == "fa":
        return {
            "shop_closed": "فروشگاه موقتاً بسته است",
            "package_inactive": "بسته غیرفعال یا تغییر کرده است",
            "extend_target_invalid": "سرویس قبلی برای تمدید در دسترس نبود",
            "insufficient_balance": "موجودی کافی برای قیمت فعلی نبود",
            "manual_required": "نیاز به تحویل دستی (پنل غیرفعال)",
            "panel_failed": "خطای موقت ارتباط با پنل",
            "fulfilled": "سرویس فعال شد",
        }.get(key, "ذخیره در کیف پول")
    return {
        "shop_closed": "shop temporarily closed",
        "package_inactive": "package inactive or changed",
        "extend_target_invalid": "target service unavailable for renewal",
        "insufficient_balance": "insufficient wallet balance for live price",
        "manual_required": "manual delivery required (panel disabled)",
        "panel_failed": "temporary panel error",
        "fulfilled": "service activated",
    }.get(key, "saved in wallet")


def get_shortage_order_summary(order: Optional[dict], lang: str = "fa") -> Optional[Dict[str, Any]]:
    """Return normalized service & financial breakdown for an is_shortage_topup order."""
    if not isinstance(order, dict) or not order.get("is_shortage_topup"):
        return None

    intent = order.get("auto_purchase_intent")
    if not isinstance(intent, dict):
        intent = {}

    is_extend = bool(intent.get("is_extend") and intent.get("extend_order_id"))
    extend_order_id = intent.get("extend_order_id") if is_extend else None

    cat_name = (
        intent.get("category_name") if lang == "fa"
        else (intent.get("category_name_en") or intent.get("category_name"))
    )
    if not cat_name and intent.get("category_id") is not None and _main is not None:
        ready_pkgs = getattr(_main, "READY_PACKAGES", None) or {}
        for cat in ready_pkgs.get("categories", []):
            if cat.get("id") == intent.get("category_id"):
                cat_name = (
                    cat.get("name") if lang == "fa"
                    else (cat.get("name_en") or cat.get("name"))
                )
                break
    if not cat_name:
        if intent.get("is_ready_package"):
            cat_name = "بسته آماده" if lang == "fa" else "Ready Package"
        else:
            cat_name = "سرویس سفارشی" if lang == "fa" else "Custom Plan"

    vol = intent.get("volume", 0)
    try:
        vol_num = float(vol) if vol is not None else 0
    except (TypeError, ValueError):
        vol_num = 0
    if vol_num == 0:
        vol_label = "♾️ نامحدود" if lang == "fa" else "♾️ Unlimited"
        vol_short = "♾️"
    elif vol_num < 1:
        vol_label = f"{vol_num * 1024:.0f} MB"
        vol_short = vol_label
    else:
        vol_label = f"{vol_num:g} GB"
        vol_short = f"{vol_num:g}GB"

    try:
        days = int(intent.get("days") or 0)
    except (TypeError, ValueError):
        days = 0

    expected_price = int(order.get("auto_purchase_paid_price") or intent.get("expected_price") or 0)
    shortage_amt = int(intent.get("shortage_amount") or 0)
    charge_amt = int(order.get("base_price") or intent.get("charge_amount") or order.get("amount") or order.get("price") or 0)
    payable_amt = int(order.get("payable_amount") or order.get("price") or order.get("amount") or charge_amt)
    discount_offset = int(order.get("discount_offset") or 0)
    if shortage_amt > 0:
        surplus_amt = int(intent.get("surplus_amount") or max(0, charge_amt - shortage_amt))
        wallet_share = max(0, expected_price - shortage_amt) if expected_price > 0 else int(intent.get("wallet_balance_snapshot") or 0)
    else:
        surplus_amt = int(intent.get("surplus_amount") or 0)
        wallet_share = int(intent.get("wallet_balance_snapshot") or max(0, expected_price - charge_amt))
    min_charge = int(intent.get("min_charge") or 0)

    done = bool(order.get("auto_purchase_completed"))
    auto_oid = order.get("auto_purchase_order_id")
    outcome = str(order.get("auto_purchase_outcome") or "")

    return {
        "is_extend": is_extend,
        "extend_order_id": extend_order_id,
        "category_name": str(cat_name),
        "volume": vol,
        "volume_label": vol_label,
        "volume_short": vol_short,
        "days": days,
        "expected_price": expected_price,
        "shortage_amount": shortage_amt,
        "charge_amount": charge_amt,
        "payable_amount": payable_amt,
        "discount_offset": discount_offset,
        "surplus_amount": surplus_amt,
        "wallet_share": wallet_share,
        "min_charge": min_charge,
        "auto_purchase_completed": done,
        "auto_purchase_order_id": auto_oid,
        "auto_purchase_outcome": outcome,
        "outcome_text": _shortage_outcome_label(outcome, lang),
    }


def format_shortage_admin_block(order: Optional[dict], lang: str = "fa") -> str:
    """Compact admin summary block for shortage-payment service orders (safe for photo captions)."""
    s = get_shortage_order_summary(order, lang=lang)
    if not s:
        return ""

    target_lbl = html_module.escape(s["category_name"])
    ext_suffix = f" (#{s['extend_order_id']})" if s["is_extend"] and s["extend_order_id"] else ""
    vol_lbl = s["volume_short"]
    days = s["days"]
    expected_price = s["expected_price"]
    wallet_share = s["wallet_share"]
    card_amt = s["payable_amount"] or s["charge_amount"]
    surplus_amt = s["surplus_amount"]
    done = s["auto_purchase_completed"]
    auto_oid = s["auto_purchase_order_id"]

    if lang == "fa":
        kind_str = "تمدید سرویس" if s["is_extend"] else "خرید سرویس"
        surplus_part = f" (+{surplus_amt:,} ت مازاد)" if surplus_amt > 0 else ""
        lines = [
            f"⚡ <b>{kind_str} (پرداخت مابقی):</b> {target_lbl}{ext_suffix} ({vol_lbl} / {days} روز)",
            f"💎 <b>قیمت بسته:</b> {expected_price:,} ت | 💰 <b>سهم کیف پول:</b> {wallet_share:,} ت",
            f"💳 <b>واریزی کارت (مابقی):</b> {card_amt:,} ت{surplus_part}",
        ]
        if done and auto_oid:
            lines.append(f"✅ <b>نتیجه:</b> سرویس <code>#{auto_oid}</code> به‌صورت خودکار فعال شد")
        elif order.get("status") == "approved":
            lines.append(f"ℹ️ <b>نتیجه:</b> ذخیره در کیف پول ({html_module.escape(s['outcome_text'])})")
        else:
            lines.append("⏳ <b>پس از تایید:</b> با موجودی کاربر به‌صورت خودکار فعال و ارسال می‌شود")
        return "\n".join(lines)

    kind_str = "Service Renewal" if s["is_extend"] else "Service Purchase"
    surplus_part = f" (+{surplus_amt:,} T surplus)" if surplus_amt > 0 else ""
    lines = [
        f"⚡ <b>{kind_str} (Shortage Pay):</b> {target_lbl}{ext_suffix} ({vol_lbl} / {days}d)",
        f"💎 <b>Plan Price:</b> {expected_price:,} T | 💰 <b>Wallet Share:</b> {wallet_share:,} T",
        f"💳 <b>Card Transfer (Shortage):</b> {card_amt:,} T{surplus_part}",
    ]
    if done and auto_oid:
        lines.append(f"✅ <b>Result:</b> Service <code>#{auto_oid}</code> auto-activated")
    elif order.get("status") == "approved":
        lines.append(f"ℹ️ <b>Result:</b> Saved to wallet ({html_module.escape(s['outcome_text'])})")
    else:
        lines.append("⏳ <b>On Approval:</b> Will auto-activate with wallet balance")
    return "\n".join(lines)


# ─────────────────────────────────────────────────────
# Context - ماژول اصلی از طریق register تزریق می‌شود
# ─────────────────────────────────────────────────────
_main: Any = None


def _get_current_admin_id() -> int:
    return getattr(_main, "ADMIN_ID_INT", 0)


def register_balance_handlers(dp, main_module):
    """
    ثبت تمام هندلرهای افزایش موجودی در دیسپچر
    
    Args:
        dp: Dispatcher (aiogram)
        main_module: ماژول اصلی ربات (bot.py)
    """
    global _main
    _main = main_module

    # ─── هندلرهای کاربر ───
    dp.callback_query.register(
        increase_balance, F.data == "increase_balance"
    )
    dp.callback_query.register(
        cancel_increase_balance, F.data == "cancel_increase_balance"
    )
    dp.callback_query.register(
        quick_amount_selected, F.data.startswith("quick_amount_")
    )
    dp.callback_query.register(
        custom_amount_input, F.data == "custom_amount_input"
    )
    dp.callback_query.register(
        pay_shortage_card, F.data == "pay_shortage_card"
    )

    # ─── هندلرهای ادمین ───
    dp.callback_query.register(
        admin_balance, F.data == "admin_balance"
    )
    dp.callback_query.register(
        view_balance, F.data.startswith("view_balance_")
    )
    dp.callback_query.register(
        approve_balance, F.data.startswith("approve_balance_")
    )
    dp.callback_query.register(
        reject_balance, F.data.startswith("reject_balance_")
    )

    # ⚠️ نکته: process_balance_amount به صورت دستی از
    # handle_text_messages در فایل اصلی فراخوانی می‌شود.

    logger = getattr(_main, 'logger', None)
    if logger:
        logger.info("Balance handlers registered successfully")

    return True


# ─────────────────────────────────────────────────────
# توابع کمکی داخلی
# ─────────────────────────────────────────────────────

def _get_log_system():
    """دریافت log_system از ماژول اصلی (همیشه مقدار فعلی)"""
    if _main is None:
        return None
    return getattr(_main, 'log_system', None)

def _build_balance_receipt_text(order: dict, lang: str = "fa", mode: str = "card") -> str:
    """
    ساخت متن درخواست رسید برای شارژ حساب
    - اگه تابع اصلی (build_receipt_text) در دسترس باشه، ازش استفاده می‌کنه
    - در غیر این صورت fallback می‌کنه به نسخه داخلی
    """
    # ✅ اولویت: استفاده از تابع اصلی
    if _main is not None:
        main_builder = getattr(_main, 'build_receipt_text', None)
        if callable(main_builder):
            try:
                return main_builder(order, lang, mode)
            except Exception as e:
                logger = getattr(_main, 'logger', None)
                if logger:
                    logger.warning(f"Error in build_receipt_text: {e} - fallback")
    
    # ─── fallback: نسخه داخلی (در صورت نبود تابع اصلی) ───
    return _build_balance_receipt_text_fallback(order, lang, mode)


def _build_balance_receipt_text_fallback(order: dict, lang: str = "fa", mode: str = "card") -> str:
    """نسخه fallback داخلی (فقط اگه build_receipt_text در دسترس نباشه)"""
    RLM = "\u200F"
    LRM = "\u200E"
    
    order_id = order.get('order_id', '?')
    amount = order.get('amount', 0) or order.get('price', 0)
    amount_display = t('toman_287614cf02', lang, fa_parts=lambda: (f'{amount:,}',), en_parts=lambda: (f'{amount:,}',))
    
    premium_emoji = getattr(_main, 'premium_emoji', lambda n, f: f)
    card_emoji = premium_emoji('card', '💳')
    money_emoji = premium_emoji('money', '💰')
    id_emoji = premium_emoji('id', '🆔')
    user_emoji = premium_emoji('user', '👤')
    star_emoji = premium_emoji('star', '🏦')
    note_emoji = premium_emoji('note', '📝')
    receipt_emoji = premium_emoji('receipt', '📸')
    info_emoji = premium_emoji('info', 'ℹ️')
    wallet_emoji = premium_emoji('wallet', '💰')
    
    support_username = getattr(_main, 'SUPPORT_USERNAME', '') or "@my_name_is_navid"
    support_display = support_username.strip() if support_username.strip() else "@my_name_is_navid"
    
    bank_card_number = getattr(_main, 'BANK_CARD_NUMBER', '')
    bank_card_holder = getattr(_main, 'BANK_CARD_HOLDER', '')
    bank_card_holder_en = (getattr(_main, 'BANK_CARD_HOLDER_EN', '') or '').strip() or bank_card_holder
    bank_name = getattr(_main, 'BANK_NAME', '')
    bank_name_en = (getattr(_main, 'BANK_NAME_EN', '') or '').strip() or bank_name
    
    clean_card = ''.join(filter(str.isdigit, str(bank_card_number or '')))
    card_num = (
        '-'.join(clean_card[i:i+4] for i in range(0, len(clean_card), 4))
        if clean_card
        else str(bank_card_number or '').strip()
    )
    support_rtl_safe = f"\u200E{support_display}"
    
    shortage_info = get_shortage_order_summary(order, lang=lang)
    if shortage_info:
        cat_esc = html_module.escape(shortage_info["category_name"])
        vol_lbl = shortage_info["volume_label"]
        days_val = shortage_info["days"]
        exp_price = shortage_info["expected_price"]
        wal_share = shortage_info["wallet_share"]
        chg_amt = shortage_info["charge_amount"]
        surplus = shortage_info["surplus_amount"]
        if mode == "paid":
            if shortage_info["auto_purchase_completed"] and shortage_info["auto_purchase_order_id"]:
                aoid = shortage_info["auto_purchase_order_id"]
                if lang == "fa":
                    return (
                        f"{RLM}✅ <b>پرداخت مابقی تأیید و سرویس فعال شد</b>\n\n"
                        f"{RLM}{id_emoji} رسید پرداخت: <code>#{order_id}</code>\n"
                        f"{RLM}📦 سفارش سرویس: <code>#{aoid}</code>\n"
                        f"{RLM}سرویس شما به‌صورت خودکار فعال و ارسال شد."
                    )
                return (
                    f"✅ <b>Shortage payment verified &amp; service activated</b>\n\n"
                    f"{id_emoji} Payment Order: <code>#{order_id}</code>\n"
                    f"📦 Service Order: <code>#{aoid}</code>\n"
                    f"Your service has been automatically activated."
                )
            if lang == "fa":
                return (
                    f"{RLM}✅ <b>پرداخت مابقی تأیید شد</b>\n\n"
                    f"{RLM}{id_emoji} سفارش: <code>#{order_id}</code>\n"
                    f"{RLM}مبلغ واریزی با امنیت به کیف پول شما اضافه شد."
                )
            return (
                f"✅ <b>Shortage payment verified</b>\n\n"
                f"{id_emoji} Order: <code>#{order_id}</code>\n"
                f"Your transfer has been safely added to your wallet."
            )
        if mode == "waiting":
            if lang == "fa":
                return (
                    f"{RLM}{receipt_emoji} <b>فیش پرداخت مابقی دریافت شد</b>\n\n"
                    f"{RLM}{id_emoji} سفارش: <code>#{order_id}</code>\n"
                    f"{RLM}{money_emoji} مبلغ واریزی: <b>{amount_display}</b>\n\n"
                    f"{RLM}⏳ در انتظار تأیید ادمین... پس از تأیید، سرویس شما خودکار فعال می‌شود."
                )
            return (
                f"{receipt_emoji} <b>Shortage Payment Receipt Received</b>\n\n"
                f"{id_emoji} Order: <code>#{order_id}</code>\n"
                f"{money_emoji} Transfer Amount: <b>{amount_display}</b>\n\n"
                f"⏳ Waiting for admin approval... Your service activates automatically once approved."
            )
        if mode == "reminder":
            if lang == "fa":
                title_r = "درخواست ارسال فیش تمدید (پرداخت مابقی)" if shortage_info["is_extend"] else "درخواست ارسال فیش پرداخت مابقی"
                return (
                    f"{RLM}{receipt_emoji} <b>{title_r}</b>\n\n"
                    f"{RLM}{id_emoji} سفارش: <code>#{order_id}</code>\n"
                    f"{RLM}📦 سرویس: {cat_esc} ({vol_lbl} / {days_val} روز)\n"
                    f"{RLM}{money_emoji} مبلغ قابل واریز: <b>{amount_display}</b>\n\n"
                    f"{RLM}{note_emoji} <b>نکات مهم:</b>\n"
                    f"{RLM}1. شماره سفارش <code>#{order_id}</code> را تا زمان تأیید نگه دارید.\n"
                    f"{RLM}2. پس از تأیید واریز، سرویس شما به‌صورت خودکار فعال می‌شود.\n\n"
                    f"{RLM}{receipt_emoji} <b>لطفاً پس از واریز، تصویر رسید پرداخت را همین‌جا ارسال کنید.</b>"
                )
            title_r = "Renewal Shortage Receipt Request" if shortage_info["is_extend"] else "Shortage Payment Receipt Request"
            return (
                f"{receipt_emoji} <b>{title_r}</b>\n\n"
                f"{id_emoji} Order: <code>#{order_id}</code>\n"
                f"📦 Service: {cat_esc} ({vol_lbl} / {days_val} days)\n"
                f"{money_emoji} Amount to transfer: <b>{amount_display}</b>\n\n"
                f"{note_emoji} <b>Important Notes:</b>\n"
                f"1. Keep order <code>#{order_id}</code> until confirmation.\n"
                f"2. Your service activates automatically upon verification.\n\n"
                f"{receipt_emoji} <b>After transfer, please send the receipt photo right here.</b>"
            )
        # mode == "card" — دقیقاً مشابه فاکتور همیشگی + ۲ خط سهم کیف پول و مبلغ قابل واریز نهایی
        exp_price_display = t('toman_287614cf02', lang, fa_parts=lambda: (f'{exp_price:,}',), en_parts=lambda: (f'{exp_price:,}',))
        wal_share_display = t('toman_287614cf02', lang, fa_parts=lambda: (f'{wal_share:,}',), en_parts=lambda: (f'{wal_share:,}',))
        reload_emoji = premium_emoji('reload', '🔄')
        config_emoji = premium_emoji('config', '📦')
        if lang == "fa":
            if shortage_info["is_extend"]:
                hdr_line = f"{RLM}{reload_emoji} <b>پرداخت تمدید سرویس</b>"
                vol_line = f"{RLM}📊 حجم اضافه: {vol_lbl}"
                days_line = f"{RLM}⏱ مدت اضافه: {days_val} روز"
            else:
                hdr_line = f"{RLM}{config_emoji} <b>اطلاعات پرداخت سفارش</b>"
                vol_line = f"{RLM}📊 حجم: {vol_lbl}"
                days_line = f"{RLM}⏱ مدت: {days_val} روز"
            return (
                f"{hdr_line}\n\n"
                f"{RLM}{id_emoji} سفارش: <code>#{order_id}</code>\n"
                f"{RLM}{config_emoji} سرویس: {cat_esc}\n"
                f"{vol_line}\n"
                f"{days_line}\n"
                f"{RLM}{money_emoji} مبلغ: <b>{exp_price_display}</b>\n"
                f"{RLM}{money_emoji} سهم کیف پول: {wal_share_display}\n"
                f"{RLM}{money_emoji} مبلغ قابل واریز نهایی: <b>{amount_display}</b>\n\n"
                f"{RLM}{card_emoji} <b>شماره کارت:</b> <code>{LRM}{card_num}</code>\n"
                f"{RLM}{user_emoji} به نام: {bank_card_holder}\n"
                f"{RLM}{star_emoji} بانک: {bank_name}\n"
                f"{RLM}{info_emoji} پشتیبانی: {support_rtl_safe}\n\n"
                f"{RLM}{note_emoji} <b>نکات مهم:</b>\n"
                f"{RLM}1. مبلغ دقیق سفارش را واریز کنید.\n"
                f"{RLM}2. شماره سفارش <code>#{order_id}</code> را تا زمان تأیید پرداخت نگه دارید.\n"
                f"{RLM}{receipt_emoji} <b>لطفاً پس از واریز، تصویر رسید پرداخت را همین‌جا ارسال کنید.</b>"
            )
        if shortage_info["is_extend"]:
            hdr_line = f"{reload_emoji} <b>Extension Payment</b>"
            vol_line = f"📊 Volume to add: {vol_lbl}"
            days_line = f"⏱ Duration to add: {days_val} days"
        else:
            hdr_line = f"{config_emoji} <b>Payment Details</b>"
            vol_line = f"📊 Volume: {vol_lbl}"
            days_line = f"⏱ Duration: {days_val} days"
        return (
            f"{hdr_line}\n\n"
            f"{id_emoji} Order: <code>#{order_id}</code>\n"
            f"{config_emoji} Service: {cat_esc}\n"
            f"{vol_line}\n"
            f"{days_line}\n"
            f"{money_emoji} Amount: <b>{exp_price_display}</b>\n"
            f"{money_emoji} Wallet Share: {wal_share_display}\n"
            f"{money_emoji} Final Transfer Amount: <b>{amount_display}</b>\n\n"
            f"{card_emoji} <b>Card Number:</b> <code>{card_num}</code>\n"
            f"{user_emoji} Holder: {bank_card_holder_en}\n"
            f"{star_emoji} Bank: {bank_name_en}\n"
            f"{info_emoji} Support: {support_display}\n\n"
            f"{note_emoji} <b>Important Notes:</b>\n"
            f"1. Transfer the exact amount above.\n"
            f"2. Keep order <code>#{order_id}</code> until payment is confirmed.\n"
            f"{receipt_emoji} <b>After payment, please send the receipt right here.</b>"
        )

    if mode == "reminder":
        return t('b_top_up_receipt_request_b_o_b50eff979a', lang, fa_parts=lambda: (f'{RLM}', f'{receipt_emoji}', f'{RLM}', f'{id_emoji}', f'{order_id}', f'{RLM}', f'{money_emoji}', f'{amount_display}', f'{RLM}', f'{note_emoji}', f'{RLM}', f'{order_id}', f'{RLM}', f'{receipt_emoji}'), en_parts=lambda: (f'{receipt_emoji}', f'{id_emoji}', f'{order_id}', f'{money_emoji}', f'{amount_display}', f'{note_emoji}', f'{order_id}', f'{receipt_emoji}'))
    
    # mode == "card"
    return t('b_balance_top_up_payment_b_o_ade33a7207', lang, fa_parts=lambda: (f'{RLM}', f'{wallet_emoji}', f'{RLM}', f'{id_emoji}', f'{order_id}', f'{RLM}', f'{money_emoji}', f'{amount_display}', f'{RLM}', f'{card_emoji}', f'{LRM}', f'{card_num}', f'{RLM}', f'{user_emoji}', f'{bank_card_holder}', f'{RLM}', f'{star_emoji}', f'{bank_name}', f'{RLM}', f'{info_emoji}', f'{support_rtl_safe}', f'{RLM}', f'{note_emoji}', f'{RLM}', f'{RLM}', f'{order_id}', f'{RLM}', f'{receipt_emoji}'), en_parts=lambda: (f'{wallet_emoji}', f'{id_emoji}', f'{order_id}', f'{money_emoji}', f'{amount_display}', f'{card_emoji}', f'{card_num}', f'{user_emoji}', f'{bank_card_holder_en}', f'{star_emoji}', f'{bank_name_en}', f'{info_emoji}', f'{support_display}', f'{note_emoji}', f'{order_id}', f'{receipt_emoji}'))


def _resolve_balance_package_price(
    cat: Optional[dict],
    raw_price: Any,
    user_id: Optional[int] = None,
    user_state: Optional[dict] = None,
) -> Tuple[int, int]:
    """Compute effective discounted price and discount percent for a category package."""
    try:
        base_price = int(raw_price or 0)
    except (TypeError, ValueError):
        base_price = 0
    if base_price <= 0:
        return 0, 0

    effective_discount = 0
    if user_id is not None:
        try:
            from user_manager import resolve_category_package_discount
            disc_info = resolve_category_package_discount(user_id, cat, user_state)
            effective_discount = max(0, min(100, int(disc_info.get('discount_percent') or 0)))
        except Exception:
            effective_discount = 0
    else:
        try:
            effective_discount = max(0, min(99, int((cat or {}).get('discount_percent') or 0)))
        except (TypeError, ValueError):
            effective_discount = 0

    if effective_discount > 0:
        effective_price = max(0, base_price - (base_price * effective_discount // 100))
    else:
        effective_price = base_price
    return effective_price, effective_discount


def get_balance_quick_amounts(
    user_id: Optional[int] = None,
    user_state: Optional[dict] = None,
) -> List[Dict[str, Any]]:
    """دریافت مبالغ پیشنهادی از ارزان‌ترین بسته هر دسته (با احتساب تخفیف مؤثر)"""
    amounts: List[Dict[str, Any]] = []
    if _main is None:
        return amounts

    ready_packages = getattr(_main, 'READY_PACKAGES', {})
    categories = ready_packages.get('categories', [])

    for cat in categories:
        if not cat.get('is_active', True):
            continue

        priced_packages: List[Tuple[int, int, int, Dict[str, Any]]] = []
        for p in cat.get('packages', []):
            if not p.get('is_active', True):
                continue
            try:
                raw_price = int(p.get('price', 0) or 0)
            except (TypeError, ValueError):
                raw_price = 0
            if raw_price <= 0:
                continue
            eff_price, disc_pct = _resolve_balance_package_price(
                cat,
                raw_price,
                user_id=user_id,
                user_state=user_state,
            )
            if eff_price <= 0:
                continue
            priced_packages.append((eff_price, raw_price, disc_pct, p))

        if not priced_packages:
            continue

        price, raw_price, disc_pct, cheapest = min(
            priced_packages,
            key=lambda item: (item[0], item[1]),
        )

        volume = cheapest.get('volume', 0)
        if volume == 0:
            volume_display = "∞"
        elif volume >= 100:
            volume_display = f"{volume}G"
        else:
            volume_display = f"{volume}GB"

        amounts.append({
            'amount': price,
            'original_amount': raw_price,
            'discount_percent': disc_pct,
            'category_name': cat.get('name', 'بسته'),
            'category_name_en': cat.get('name_en', cat.get('name', 'Package')),  # ✅ جدید
            'category_id': cat.get('id'),
            'package_id': cheapest.get('id'),
            'volume': volume,
            'volume_display': volume_display,
            'days': cheapest.get('days', 30),
        })

    return amounts


def get_most_expensive_package_amount(
    user_id: Optional[int] = None,
    user_state: Optional[dict] = None,
) -> int:
    """گران‌ترین بسته فعال در همه دسته‌ها (با احتساب تخفیف مؤثر)"""
    if _main is None:
        return 0

    max_amount = 0
    ready_packages = getattr(_main, 'READY_PACKAGES', {})

    for cat in ready_packages.get('categories', []):
        if not cat.get('is_active', True):
            continue
        for pkg in cat.get('packages', []):
            if pkg.get('is_active', True):
                price, _ = _resolve_balance_package_price(
                    cat,
                    pkg.get('price', 0),
                    user_id=user_id,
                    user_state=user_state,
                )
                if price > max_amount:
                    max_amount = price

    return max_amount


def create_balance_order(
    user_id: int,
    amount: int,
    auto_purchase_intent: Optional[dict] = None,
) -> int:
    """ایجاد درخواست شارژ حساب"""
    if _main is None:
        return 0

    orders = _main.orders
    now = now_tehran()

    max_id = max(
        [o.get('order_id', 0) for o in orders.values() if isinstance(o, dict)],
        default=0
    )
    order_id = max_id + 1

    base_price = amount
    payable_amount = amount
    discount_offset = 0

    sms_manager = getattr(_main, 'sms_payment_manager', None)
    if sms_manager and sms_manager.is_enabled():
        try:
            window_min = sms_manager.get_window_minutes()
            payable_amount, discount_offset = sms_manager.db.reserve_unique_payable_amount(
                order_id=order_id,
                order_type='balance_charge',
                user_id=user_id,
                base_price=base_price,
                window_minutes=window_min
            )
        except Exception as e:
            logger_inst = getattr(_main, 'logger', None)
            if logger_inst:
                logger_inst.error(f"Error reserving unique top-up amount: {e}")
            raise RuntimeError(f"Could not reserve unique amount: {e}") from e

    from services.conversion_engine import get_invoice_deadline_minutes
    dl_min = get_invoice_deadline_minutes()
    expires_at_iso = (now + timedelta(minutes=dl_min)).isoformat()

    order_payload = {
        'order_id': order_id,
        'user_id': user_id,
        'amount': payable_amount,
        'base_price': base_price,
        'payable_amount': payable_amount,
        'discount_offset': discount_offset,
        'volume': 0,
        'days': 0,
        'price': payable_amount,
        'type': 'balance_charge',
        'status': 'awaiting_payment',
        'date': now.strftime("%Y-%m-%d %H:%M:%S"),
        'receipt_photo_id': None,
        'config_link': None,
        'email': None,
        'payment_method': 'card',
        'rejected_reason': '',
        'deadline_minutes': dl_min,
        'expires_at': expires_at_iso,
        'created_at': now_tehran_iso(),
        'updated_at': now_tehran_iso()
    }
    if isinstance(auto_purchase_intent, dict) and auto_purchase_intent:
        order_payload['auto_purchase_intent'] = auto_purchase_intent
        order_payload['is_shortage_topup'] = True
        locked_amt = int(auto_purchase_intent.get('locked_wallet_amount') or 0)
        if locked_amt <= 0:
            exp_p = int(auto_purchase_intent.get('expected_price') or 0)
            sh_amt = int(auto_purchase_intent.get('shortage_amount') or 0)
            if exp_p > 0 and sh_amt > 0:
                locked_amt = max(0, exp_p - sh_amt)
            else:
                locked_amt = int(auto_purchase_intent.get('wallet_balance_snapshot') or 0)
        if locked_amt > 0:
            order_payload['locked_wallet_amount'] = locked_amt
        if auto_purchase_intent.get('category_id') is not None:
            order_payload['category_id'] = auto_purchase_intent.get('category_id')
        if auto_purchase_intent.get('package_id') is not None:
            order_payload['package_id'] = auto_purchase_intent.get('package_id')

    orders[str(order_id)] = order_payload

    _main.save_json(_main.DB_FILES['orders'], orders)

    logger = getattr(_main, 'logger', None)
    if logger:
        logger.info(f"Top-up request #{order_id} created for user {user_id} with amount {amount}")

    return order_id


# ─────────────────────────────────────────────────────
# هندلرهای کاربر
# ─────────────────────────────────────────────────────

async def increase_balance(callback: CallbackQuery):
    """نمایش صفحه افزایش موجودی با مبالغ پیشنهادی"""
    if _main is None:
        await callback.answer(t('i18n_system_error', 'fa'), show_alert=True)
        return

    user_id = callback.from_user.id

    # ─── چک لیست سیاه ───
    if user_id in _main.BLACKLIST:
        await _main.notify_blacklisted_user(user_id)
        await callback.answer(t('access_blocked_96a5fa848b', _main.get_user(user_id).get('lang', 'fa')), show_alert=True)
        return

    # ─── چک تایید کاربر ───
    can_purchase, msg = _main.can_user_purchase(user_id)
    if not can_purchase:
        lang = _main.get_user(user_id).get('lang', 'fa')
        await callback.answer(
            msg if lang == "fa"
            else t('i18n_pending_admin_approval', lang),
            show_alert=True
        )
        return

    # ─── چک عضویت اجباری ───
    if not await _main.check_membership(user_id):
        lang = _main.get_user(user_id).get('lang', 'fa')
        await callback.answer(
            t('please_verify_your_membershi_28b48b1f0b', lang),
            show_alert=True
        )
        return

    user_state = _main.user_states.get(user_id, {})

    await _main.send_sticker(user_id, 'money', '💰')

    lang = _main.get_user(user_id).get('lang', 'fa')
    settings = _main.configs_pool.get('price_settings', {})
    min_charge = settings.get('min_charge', 10000)
    max_charge = settings.get('max_charge', 5000000)

    quick_amounts = get_balance_quick_amounts(user_id=user_id, user_state=user_state)
    max_package_amount = get_most_expensive_package_amount(user_id=user_id, user_state=user_state)

    refreshed_state = _main.user_states.get(user_id, {})
    coupon_code = refreshed_state.get('coupon_code')
    coupon_discount = refreshed_state.get('coupon_discount')
    coupon_applied = refreshed_state.get('coupon_applied', False)

    # ─── ساخت دکمه‌ها ───
    grouped_amounts: List[Dict[str, Any]] = []
    amount_groups: Dict[int, Dict[str, Any]] = {}
    for item in quick_amounts:
        amount = int(item.get('amount') or 0)
        if amount < min_charge or amount > max_charge:
            continue
        cat_name = item['category_name'] if lang == "fa" else item['category_name_en']
        if amount not in amount_groups:
            group = {
                'amount': amount,
                'names': [cat_name] if cat_name else [],
            }
            amount_groups[amount] = group
            grouped_amounts.append(group)
        elif cat_name and cat_name not in amount_groups[amount]['names']:
            amount_groups[amount]['names'].append(cat_name)

    buttons = []
    seen_amounts = set()

    # ✅ دکمه‌های ارزان‌ترین بسته هر دسته (با احتساب تخفیف)
    for group in grouped_amounts:
        amount = group['amount']
        seen_amounts.add(amount)
        names = group['names']
        if len(names) > 2:
            name = " / ".join(names[:2]) + " ..."
        elif len(names) == 2:
            name = " / ".join(names)
        elif names:
            name = names[0]
        else:
            name = "بسته" if lang == "fa" else "Package"

        if lang == "fa":
            btn_text = t('enough_for_t_8b1a8ebe1b', lang, fa_parts=lambda dn=name, amt=amount: (f'{dn}', f'{amt:,}'))
        else:
            btn_text = t('enough_for_t_8b1a8ebe1b', lang, en_parts=lambda dn=name, amt=amount: (f'{dn}', f'{amt:,}'))

        buttons.append([InlineKeyboardButton(
            text=btn_text,
            callback_data=f"quick_amount_{amount}",
            style="primary"
        )])

    # ✅ گران‌ترین بسته
    if min_charge <= max_package_amount <= max_charge and max_package_amount not in seen_amounts:
        btn_text = t('toman_287614cf02', lang, fa_parts=lambda amt=max_package_amount: (f'{amt:,}',), en_parts=lambda amt=max_package_amount: (f'{amt:,}',))

        buttons.append([InlineKeyboardButton(
            text=btn_text,
            callback_data=f"quick_amount_{max_package_amount}",
            style="success"
        )])

    # ✅ مبلغ دلخواه
    buttons.append([InlineKeyboardButton(
        text=t('custom_amount_d9e883892b', lang),
        callback_data="custom_amount_input",
        style="primary"
    )])

    # ✅ منوی اصلی
    buttons.append([InlineKeyboardButton(
        text=t('main_menu_0cdd07a7cc', lang),
        callback_data="back_to_main",
        style="danger"
    )])

    # ─── متن پیام ───
    text = t('b_increase_balance_b_choose_af9dd9e091', lang, fa_parts=lambda: (f"{_main.premium_emoji('wallet', '💰')}", f"{_main.premium_emoji('note', '📝')}"), en_parts=lambda: (f"{_main.premium_emoji('wallet', '💰')}", f"{_main.premium_emoji('note', '📝')}"))
    try:
        from services.conversion_engine import get_conversion_settings
        tb = get_conversion_settings().get("wallet_topup_bonus", {}) or {}
        if tb.get("enabled") and int(tb.get("bonus_percent") or 0) > 0:
            min_amt = int(tb.get("min_amount") or 0)
            pct = int(tb.get("bonus_percent") or 0)
            if lang == "fa":
                text += f"\n\n🎁 <b>پیشنهاد ویژه کیف پول:</b> با شارژ از <b>{min_amt:,} تومان</b> به بالا، <b>{pct}٪ اعتبار هدیه</b> اضافه بگیرید!"
            else:
                text += f"\n\n🎁 <b>Wallet Bonus:</b> Top up <b>{min_amt:,} Toman</b> or more and get <b>+{pct}% extra credit</b>!"
    except Exception:
        pass

    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)

    try:
        await callback.message.delete()
    except Exception as e:
        logger = getattr(_main, 'logger', None)
        if logger:
            logger.debug(f"Could not delete message: {e}")

    await callback.message.answer(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    # ─── state با حفظ کوپن ───
    _main.user_states[user_id] = {
        'awaiting_balance_selection': True,
        'timestamp': now_tehran_iso()
    }
    if coupon_applied and coupon_code:
        _main.user_states[user_id]['coupon_code'] = coupon_code
        _main.user_states[user_id]['coupon_discount'] = coupon_discount
        _main.user_states[user_id]['coupon_applied'] = True

    await safe_answer(callback)


def _build_balance_card_receipt_keyboard(
    order_id: int,
    payable_num: int,
    card_num_copy: str,
    lang: str,
    cancel_key: str = "cancel_payment_77ac7fd08e",
) -> InlineKeyboardMarkup:
    """Build inline keyboard for balance card receipts, including SMS check button when SMS auto-pay is ON."""
    rows = [
        [InlineKeyboardButton(
            text=f"📋 {t('copy_amount_in_rial_2426b59317', lang)} ({payable_num * 10:,})",
            copy_text=CopyTextButton(text=str(payable_num * 10))
        )],
        [InlineKeyboardButton(
            text=f"💳 {t('copy_card_number_0a73534ca5', lang)}",
            copy_text=CopyTextButton(text=card_num_copy)
        )],
    ]
    sms_mgr = getattr(_main, "sms_payment_manager", None) if _main is not None else None
    if sms_mgr and sms_mgr.is_enabled():
        rows.append([InlineKeyboardButton(
            text="✅ پرداخت کردم بررسی کن" if lang == "fa" else "✅ I Paid, Verify Now",
            callback_data=f"verify_sms_pay_{order_id}",
            style="success"
        )])
    rows.append([InlineKeyboardButton(
        text=f"❌ {t(cancel_key, lang)}",
        callback_data=f"cancel_order_{order_id}",
        style="danger"
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def quick_amount_selected(callback: CallbackQuery):
    """انتخاب مبلغ پیشنهادی از دکمه‌ها"""
    if _main is None:
        await callback.answer(t('i18n_system_error', 'fa'), show_alert=True)
        return

    user_id = callback.from_user.id

    if user_id in _main.BLACKLIST:
        await _main.notify_blacklisted_user(user_id)
        await callback.answer(t('access_blocked_96a5fa848b', _main.get_user(user_id).get('lang', 'fa')), show_alert=True)
        return

    try:
        amount = int(callback.data.split("_")[2])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_process_error', _main.get_user(user_id).get('lang', 'fa')), show_alert=True)
        return

    lang = _main.get_user(user_id).get('lang', 'fa')
    settings = _main.configs_pool.get('price_settings', {})
    min_charge = settings.get('min_charge', 10000)
    max_charge = settings.get('max_charge', 5000000)

    if amount < min_charge or amount > max_charge:
        await callback.answer(
            t('amount_must_be_between_and_t_f29ddc7a2e', lang, fa_parts=lambda: (f'{min_charge:,}', f'{max_charge:,}'), en_parts=lambda: (f'{min_charge:,}', f'{max_charge:,}')),
            show_alert=True
        )
        return

    # ─── حفظ کوپن ───
    user_state = _main.user_states.get(user_id, {})
    coupon_code = user_state.get('coupon_code')
    coupon_discount = user_state.get('coupon_discount')
    coupon_applied = user_state.get('coupon_applied', False)

    # ─── ساخت سفارش ───
    from services.conversion_engine import (
        enforce_max_open_invoices,
        format_closed_invoices_alert,
    )
    closed_ids = enforce_max_open_invoices(user_id, max_open=2)

    try:
        order_id = create_balance_order(user_id, amount)
    except Exception as e:
        err_msg = (
            t('unable_to_issue_payment_invo_287f5f0d00', lang)
        )
        await callback.answer(err_msg, show_alert=True)
        return

    order = _main.orders.get(str(order_id))
    text = _build_balance_receipt_text(order, lang, mode="card")
    payable_num = order.get('payable_amount') or order.get('price') or amount

    # ✅ شماره کارت بدون فاصله برای کپی
    bank_card_number = getattr(_main, 'BANK_CARD_NUMBER', '')
    card_num_copy = bank_card_number.replace(' ', '').replace('-', '')

    keyboard = _build_balance_card_receipt_keyboard(
        order_id=order_id,
        payable_num=payable_num,
        card_num_copy=card_num_copy,
        lang=lang,
        cancel_key="cancel_payment_77ac7fd08e",
    )

    try:
        await callback.message.delete()
    except Exception:
        pass

    payment_message = await callback.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    _main.update_order(order_id, payment_message_id=payment_message.message_id)

    # ─── state ───
    _main.user_states[user_id] = {
        'awaiting_receipt': True,
        'current_order_id': order_id,
        'timestamp': now_tehran_iso()
    }
    if coupon_applied and coupon_code:
        _main.user_states[user_id]['coupon_code'] = coupon_code
        _main.user_states[user_id]['coupon_applied'] = True
        _main.user_states[user_id]['coupon_discount'] = coupon_discount or 0

    if closed_ids:
        await safe_answer(callback, format_closed_invoices_alert(closed_ids, lang, max_open=2), alert=True)
    else:
        await safe_answer(callback, t('order_created_56134af734', lang))


async def pay_shortage_card(callback: CallbackQuery):
    """پرداخت دقیقاً به اندازه کسری موجودی با کارت + فعال‌سازی خودکار بسته پس از تایید"""
    if _main is None:
        await callback.answer(t('i18n_system_error', 'fa'), show_alert=True)
        return

    user_id = callback.from_user.id
    user = _main.get_user(user_id)
    lang = user.get('lang', 'fa')

    if user_id in _main.BLACKLIST:
        await _main.notify_blacklisted_user(user_id)
        await callback.answer(t('access_blocked_96a5fa848b', lang), show_alert=True)
        return

    can_purchase, msg = _main.can_user_purchase(user_id)
    if not can_purchase:
        await callback.answer(msg if lang == "fa" else t('i18n_pending_admin_approval', lang), show_alert=True)
        return

    if not await _main.check_membership(user_id):
        await callback.answer(t('please_verify_your_membershi_28b48b1f0b', lang), show_alert=True)
        return

    try:
        from routers.shop import check_shop_status_and_notify
        if not await check_shop_status_and_notify(user_id, callback):
            return
    except Exception:
        pass

    from services.conversion_engine import compute_shortage_topup_plan
    from user_manager import resolve_category_package_discount

    redirect_to_pay_balance = False
    order_id = 0
    order = None
    charge_amount = 0
    shortage = 0
    final_price = 0
    balance = 0
    plan: Optional[dict] = None
    preserved_coupon: Optional[dict] = None

    try:
        async with payment_guard.lock_user(user_id):
            current_state = _main.user_states.get(user_id, {})
            is_valid_fn = getattr(_main, 'is_valid_checkout_state', None)
            if callable(is_valid_fn) and not is_valid_fn(current_state):
                reject_fn = getattr(_main, 'reject_expired_checkout', None)
                if callable(reject_fn):
                    await reject_fn(callback, lang)
                    return
                await callback.answer(t('i18n_process_error', lang), show_alert=True)
                return

            # Invalidate payment_ready immediately to prevent double-click race
            current_state.pop('payment_ready', None)

            is_ready_package = bool(current_state.get('is_ready_package', False))
            category_id = current_state.get('category_id')
            package_id = current_state.get('package_id')
            disc_info: Dict[str, Any] = {}

            if is_ready_package:
                found_cat = None
                found_pkg = None
                for c in _main.READY_PACKAGES.get('categories', []):
                    if c.get('id') == category_id and c.get('is_active', True):
                        found_cat = c
                        for p in c.get('packages', []):
                            if p.get('id') == package_id and p.get('is_active', True):
                                found_pkg = p
                                break
                        break
                if not found_cat or not found_pkg:
                    await callback.answer(t('package_not_found_1847864740', lang), show_alert=True)
                    return

                vol = found_pkg.get('volume', current_state.get('volume', 1))
                days = found_pkg.get('days', current_state.get('days', 30))
                original_price = int(found_pkg.get('price') or 0)
                disc_info = resolve_category_package_discount(user_id, found_cat, current_state)
                discount_percent = int(disc_info.get('discount_percent') or 0)
                discount_source = disc_info.get('discount_source', 'none')
                final_price = (
                    max(0, original_price - (original_price * discount_percent // 100))
                    if discount_percent > 0
                    else original_price
                )
                category_name = found_cat.get('name') or current_state.get('category_name')
                category_name_en = found_cat.get('name_en') or found_cat.get('name') or current_state.get('category_name_en')
                inbound_ids = found_cat.get('inbound_id') or current_state.get('inbound_ids', [])
                if not isinstance(inbound_ids, list):
                    inbound_ids = [inbound_ids] if inbound_ids else []
                ip_limit = current_state.get('ip_limit', found_pkg.get('ip_limit', found_cat.get('ip_limit', 0)))
                from services.wg_panel_service import get_category_panel_type, get_category_wg_config_file
                panel_type = current_state.get('panel_type') or get_category_panel_type(found_cat)
                wg_config_file = current_state.get('wg_config_file') or (
                    get_category_wg_config_file(found_cat) if panel_type == 'wg_panel' else None
                )
            else:
                vol = user.get('volume', 1)
                days = user.get('days', 30)
                original_price = int(_main.calculate_price(vol, days) or 0)
                disc_info = resolve_category_package_discount(user_id, None, current_state)
                discount_percent = int(disc_info.get('discount_percent') or 0)
                discount_source = disc_info.get('discount_source', 'none')
                final_price = (
                    max(0, original_price - (original_price * discount_percent // 100))
                    if discount_percent > 0
                    else original_price
                )
                category_name = current_state.get('category_name')
                category_name_en = current_state.get('category_name_en')
                inbound_ids = current_state.get('inbound_ids', [])
                ip_limit = current_state.get('ip_limit', 0)
                panel_type = current_state.get('panel_type')
                wg_config_file = current_state.get('wg_config_file')

            from services.conversion_engine import (
                enforce_max_open_invoices,
                expire_stale_open_invoices,
                format_closed_invoices_alert,
            )
            from user_manager import get_locked_balance_details

            expire_stale_open_invoices(user_id)
            total_balance = int(user.get('balance') or 0)
            locked_balance, lock_oids = get_locked_balance_details(user_id)
            balance = max(0, total_balance - locked_balance)

            if final_price <= balance:
                current_state['payment_ready'] = True
                redirect_to_pay_balance = True
            else:
                price_settings = _main.configs_pool.get('price_settings', {}) or {}
                plan = compute_shortage_topup_plan(balance, final_price, price_settings)
                if plan is None:
                    current_state['payment_ready'] = True
                    if locked_balance > 0 and balance == 0:
                        oids_str = "، ".join(f"#{i}" for i in lock_oids) if lock_oids else ""
                        msg_unavail = (
                            f"🔒 موجودی کیف پول شما ({locked_balance:,} تومان) برای سفارش باز {oids_str} قفل شده و قابل استفاده نیست. پس از تکمیل یا لغو آن، آزاد می‌شود."
                            if lang == "fa"
                            else f"🔒 Your wallet balance ({locked_balance:,} Toman) is locked for open order {oids_str}. Complete or cancel it first."
                        )
                    else:
                        msg_unavail = (
                            "⚠️ پرداخت کسری برای این مبلغ مجاز نیست یا غیرفعال است؛ لطفاً از پرداخت کامل با کارت استفاده کنید."
                            if lang == "fa"
                            else "⚠️ Shortage payment is unavailable for this amount; please pay the full amount by card."
                        )
                    await callback.answer(msg_unavail, show_alert=True)
                    return

                shortage = plan['shortage']
                charge_amount = plan['charge_amount']
                locked_wallet_amt = min(balance, max(0, final_price - shortage))

                closed_ids = enforce_max_open_invoices(user_id, max_open=2)

                eff_coupon_code = disc_info.get('coupon_code') or current_state.get('coupon_code')
                intent = {
                    'is_ready_package': is_ready_package,
                    'category_id': category_id,
                    'package_id': package_id,
                    'volume': vol,
                    'days': days,
                    'ip_limit': ip_limit,
                    'inbound_ids': inbound_ids,
                    'panel_type': panel_type,
                    'wg_config_file': wg_config_file,
                    'category_name': category_name,
                    'category_name_en': category_name_en,
                    'is_extend': bool(current_state.get('is_extend', False)),
                    'extend_order_id': current_state.get('extend_order_id'),
                    'current_volume': current_state.get('current_volume', 0),
                    'current_days': current_state.get('current_days', 0),
                    'expected_price': final_price,
                    'original_price': original_price,
                    'discount_percent': discount_percent,
                    'discount_source': discount_source,
                    'coupon_code': eff_coupon_code,
                    'shortage_amount': shortage,
                    'charge_amount': charge_amount,
                    'surplus_amount': plan['surplus'],
                    'min_charge_applied': plan['capped_by_min_charge'],
                    'min_charge': plan['min_charge'],
                    'wallet_balance_snapshot': balance,
                    'locked_wallet_amount': locked_wallet_amt,
                }

                try:
                    order_id = create_balance_order(user_id, charge_amount, auto_purchase_intent=intent)
                except Exception:
                    current_state['payment_ready'] = True
                    await callback.answer(t('unable_to_issue_payment_invo_287f5f0d00', lang), show_alert=True)
                    return

                order = _main.orders.get(str(order_id))
                if disc_info.get('coupon_valid') and disc_info.get('coupon_code'):
                    preserved_coupon = {
                        'coupon_code': disc_info['coupon_code'],
                        'coupon_applied': True,
                        'coupon_discount': disc_info.get('coupon_effective_discount', discount_percent),
                    }
                elif current_state.get('coupon_applied') and current_state.get('coupon_code'):
                    preserved_coupon = {
                        'coupon_code': current_state['coupon_code'],
                        'coupon_applied': True,
                        'coupon_discount': current_state.get('coupon_discount', 0),
                    }
    except PaymentInProgressError:
        wait_msg = (
            "⏳ درخواست پرداخت شما در حال پردازش است، لطفاً شکیبا باشید."
            if lang == "fa"
            else "⏳ Your payment is already being processed, please wait."
        )
        await safe_answer(callback, wait_msg, alert=True)
        return

    if redirect_to_pay_balance:
        from routers.payments import pay_balance
        await pay_balance(callback)
        return

    if not order:
        await callback.answer(t('unable_to_issue_payment_invo_287f5f0d00', lang), show_alert=True)
        return

    text = _build_balance_receipt_text(order, lang, mode="card")

    payable_num = order.get('payable_amount') or order.get('price') or charge_amount
    bank_card_number = getattr(_main, 'BANK_CARD_NUMBER', '')
    card_num_copy = bank_card_number.replace(' ', '').replace('-', '')
    keyboard = _build_balance_card_receipt_keyboard(
        order_id=order_id,
        payable_num=payable_num,
        card_num_copy=card_num_copy,
        lang=lang,
        cancel_key="cancel_payment_77ac7fd08e",
    )

    try:
        await callback.message.delete()
    except Exception:
        pass

    payment_message = await callback.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    _main.update_order(order_id, payment_message_id=payment_message.message_id)

    new_state = {
        'awaiting_receipt': True,
        'current_order_id': order_id,
        'timestamp': now_tehran_iso(),
    }
    if preserved_coupon:
        new_state.update(preserved_coupon)
    _main.user_states[user_id] = new_state

    if closed_ids:
        await safe_answer(callback, format_closed_invoices_alert(closed_ids, lang, max_open=2), alert=True)
    else:
        await safe_answer(callback, t('order_created_56134af734', lang))


async def custom_amount_input(callback: CallbackQuery):
    """درخواست مبلغ دلخواه"""
    if _main is None:
        await callback.answer(t('i18n_system_error', 'fa'), show_alert=True)
        return

    user_id = callback.from_user.id

    if user_id in _main.BLACKLIST:
        await _main.notify_blacklisted_user(user_id)
        await callback.answer(t('access_blocked_96a5fa848b', _main.get_user(user_id).get('lang', 'fa')), show_alert=True)
        return

    lang = _main.get_user(user_id).get('lang', 'fa')
    settings = _main.configs_pool.get('price_settings', {})
    min_charge = settings.get('min_charge', 10000)
    max_charge = settings.get('max_charge', 5000000)

    user_state = _main.user_states.get(user_id, {})
    coupon_code = user_state.get('coupon_code')
    coupon_discount = user_state.get('coupon_discount')
    coupon_applied = user_state.get('coupon_applied', False)

    text = t('b_custom_amount_b_min_max_pl_1d56df4786', lang, fa_parts=lambda: (f"{_main.premium_emoji('wallet', '💰')}", f"{_main.premium_emoji('warning', '⚠️')}", f'{min_charge:,}', f'{max_charge:,}', f"{_main.premium_emoji('note', '📝')}"), en_parts=lambda: (f"{_main.premium_emoji('wallet', '💰')}", f"{_main.premium_emoji('warning', '⚠️')}", f'{min_charge:,}', f'{max_charge:,}', f"{_main.premium_emoji('note', '📝')}"))

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=t('cancel_4197bafba5', lang),
            callback_data="cancel_increase_balance",
            style="danger"
        )]
    ])

    try:
        await callback.message.delete()
    except Exception:
        pass

    await callback.message.answer(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)

    _main.user_states[user_id] = {
        'awaiting_amount': True,
        'timestamp': now_tehran_iso()
    }
    if coupon_applied and coupon_code:
        _main.user_states[user_id]['coupon_code'] = coupon_code
        _main.user_states[user_id]['coupon_discount'] = coupon_discount
        _main.user_states[user_id]['coupon_applied'] = True

    await safe_answer(callback)


async def cancel_increase_balance(callback: CallbackQuery):
    """انصراف از افزایش موجودی - کوپن باقی می‌ماند"""
    if _main is None:
        await callback.answer(t('i18n_system_error', 'fa'), show_alert=True)
        return

    user_id = callback.from_user.id
    lang = _main.get_user(user_id).get('lang', 'fa')

    user_state = _main.user_states.get(user_id, {})
    coupon_code = user_state.get('coupon_code')
    coupon_discount = user_state.get('coupon_discount')
    coupon_applied = user_state.get('coupon_applied', False)

    # ✅ چک واقعی کوپن
    has_real_coupon = bool(coupon_applied and coupon_code)

    if user_id in _main.user_states:
        _main.user_states.pop(user_id, None)

    if has_real_coupon:
        _main.user_states[user_id] = {
            'coupon_code': coupon_code,
            'coupon_discount': coupon_discount,
            'coupon_applied': True
        }

    try:
        await callback.message.delete()
    except Exception:
        pass

    is_admin = (user_id == _main.ADMIN_ID_INT)

    # ✅ ساخت متن - خط کوپن فقط اگه واقعاً کوپن داشت
    text = t('main_menu_c928863059', lang, fa_parts=lambda: (f"{_main.premium_emoji('rocket', '🚀')}",), en_parts=lambda: (f"{_main.premium_emoji('rocket', '🚀')}",))


    await callback.message.answer(
        text,
        reply_markup=_main.get_main_keyboard(is_admin, lang, user_id),
        parse_mode=ParseMode.HTML
    )

    await safe_answer(callback, t('cancelled_8a3eb8aae6', lang))


async def process_balance_amount(message: Message):
    """پردازش مبلغ وارد شده توسط کاربر (دستی از handle_text_messages صدا زده می‌شود)"""
    if _main is None:
        return

    user_id = message.from_user.id
    lang = _main.get_user(user_id).get('lang', 'fa')

    settings = _main.configs_pool.get('price_settings', {})
    min_charge = settings.get('min_charge', 10000)
    max_charge = settings.get('max_charge', 5000000)

    user_state = _main.user_states.get(user_id, {})
    coupon_code = user_state.get('coupon_code')
    coupon_discount = user_state.get('coupon_discount')
    coupon_applied = user_state.get('coupon_applied', False)

    cancel_text = t('cancel_4197bafba5', lang)

    # ─── انصراف ───
    if message.text == cancel_text:
        if user_id in _main.user_states:
            _main.user_states.pop(user_id, None)

        if coupon_applied and coupon_code:
            _main.user_states[user_id] = {
                'coupon_code': coupon_code,
                'coupon_discount': coupon_discount,
                'coupon_applied': True
            }

        await message.reply(
            t('operation_cancelled_718e864eca', lang),
            reply_markup=ReplyKeyboardRemove()
        )

        is_admin = (user_id == _main.ADMIN_ID_INT)
        await message.answer(
            f"{_main.premium_emoji('rocket', '🚀')} "
            f"{t('main_menu_9ae3456442', lang)}",
            reply_markup=_main.get_main_keyboard(is_admin, lang, user_id)
        )
        return

    # ─── پردازش مبلغ ───
    try:
        amount = int(
            message.text.replace(',', '').replace('،', '').replace(' ', '').strip()
        )

        if min_charge <= amount <= max_charge:
            if user_id in _main.user_states:
                _main.user_states.pop(user_id, None)

            if coupon_applied and coupon_code:
                _main.user_states[user_id] = {
                    'coupon_code': coupon_code,
                    'coupon_discount': coupon_discount,
                    'coupon_applied': True
                }

            from services.conversion_engine import (
                enforce_max_open_invoices,
                format_closed_invoices_alert,
            )
            closed_ids = enforce_max_open_invoices(user_id, max_open=2)

            try:
                order_id = create_balance_order(user_id, amount)
            except Exception as e:
                err_msg = (
                    t('unable_to_issue_payment_invo_287f5f0d00', lang)
                )
                await message.reply(err_msg)
                return

            order = _main.orders.get(str(order_id))
            text = _build_balance_receipt_text(order, lang, mode="card")
            if closed_ids:
                text = f"<b>{html_module.escape(format_closed_invoices_alert(closed_ids, lang, max_open=2))}</b>\n\n" + text
            payable_num = order.get('payable_amount') or order.get('price') or amount

            # ✅ شماره کارت بدون فاصله برای کپی
            bank_card_number = getattr(_main, 'BANK_CARD_NUMBER', '')
            card_num_copy = bank_card_number.replace(' ', '').replace('-', '')

            keyboard = _build_balance_card_receipt_keyboard(
                order_id=order_id,
                payable_num=payable_num,
                card_num_copy=card_num_copy,
                lang=lang,
                cancel_key="cancel_payment_cfa1dce634",
            )

            payment_message = await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
            _main.update_order(order_id, payment_message_id=payment_message.message_id)

            _main.user_states[user_id] = {
                'awaiting_receipt': True,
                'current_order_id': order_id,
                'timestamp': now_tehran_iso()
            }
            if coupon_applied and coupon_code:
                _main.user_states[user_id]['coupon_code'] = coupon_code
                _main.user_states[user_id]['coupon_applied'] = True
                _main.user_states[user_id]['coupon_discount'] = coupon_discount

        else:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=f"❌ {t('cancel_charge_bb568a81be', lang)}",
                    callback_data="cancel_increase_balance",
                    style="danger"
                )]
            ])

            await message.reply(
                t('amount_must_be_between_and_t_2da2e919b7', lang, fa_parts=lambda: (f"{_main.premium_emoji('danger', '❌')}", f'{min_charge:,}', f'{max_charge:,}', f"{_main.premium_emoji('note', '📝')}"), en_parts=lambda: (f"{_main.premium_emoji('danger', '❌')}", f'{min_charge:,}', f'{max_charge:,}', f"{_main.premium_emoji('note', '📝')}")),
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML
            )

    except ValueError:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f"❌ {t('cancel_charge_bb568a81be', lang)}",
                callback_data="cancel_increase_balance",
                style="danger"
            )]
        ])

        await message.reply(
            t('please_enter_a_valid_number_aea53232ee', lang, fa_parts=lambda: (f"{_main.premium_emoji('note', '📝')}",), en_parts=lambda: (f"{_main.premium_emoji('note', '📝')}",)),
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML
        )


# ─────────────────────────────────────────────────────
# هندلرهای ادمین
# ─────────────────────────────────────────────────────

@admin_only(answer_on_denied=False, admin_id_getter=_get_current_admin_id)
async def admin_balance(callback: CallbackQuery):
    """لیست درخواست‌های شارژ برای ادمین"""
    if _main is None:
        return

    lang = _main.get_user(callback.from_user.id).get('lang', 'fa')
    valid_orders = _main.get_valid_orders()

    pending = [
        o for o in valid_orders.values()
        if o.get('type') == 'balance_charge'
        and o.get('status') == 'pending_balance_charge'
    ]

    if not pending:
        text = t('no_pending_balance_requests_17586ef2d6', lang)
        await callback.message.edit_text(
            text, reply_markup=_main.get_admin_keyboard(lang)
        )
        await safe_answer(callback)
        return

    buttons = []
    for o in pending:
        try:
            u = await _main.bot.get_chat(o['user_id'])
            name_raw = u.first_name or f"ID:{o['user_id']}"
            name_escaped = html_module.escape(name_raw[:15])
        except Exception:
            name_escaped = f"ID:{o['user_id']}"

        if o.get('is_shortage_topup'):
            btn_lbl = (
                f"⚡ #{o['order_id']} - {name_escaped} - مابقی سرویس ({o['amount']:,})"
                if lang == "fa"
                else f"⚡ #{o['order_id']} - {name_escaped} - Shortage ({o['amount']:,})"
            )
        else:
            btn_lbl = f"💰 #{o['order_id']} - {name_escaped} - {o['amount']:,}"
        buttons.append([InlineKeyboardButton(
            text=btn_lbl,
            callback_data=f"view_balance_{o['order_id']}"
        )])

    buttons.append([InlineKeyboardButton(
        text=f"🔙 {t('back_d35a19b459', lang)}",
        callback_data="admin_panel"
    )])

    text = t('balance_requests_0db0f10b74', lang)
    await callback.message.edit_text(
        text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )
    await safe_answer(callback)


@admin_only(answer_on_denied=False, admin_id_getter=_get_current_admin_id)
async def view_balance(callback: CallbackQuery):
    """مشاهده درخواست شارژ"""
    if _main is None:
        return

    lang = _main.get_user(callback.from_user.id).get('lang', 'fa')

    try:
        parts = callback.data.split("_")
        order_id = int(parts[2])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_process_error', lang), show_alert=True)
        return

    order = _main.orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return

    try:
        u = await _main.bot.get_chat(order['user_id'])
        uname = u.first_name or t('user_392d8d9d46', lang)
        uname_escaped = html_module.escape(uname)
    except Exception:
        uname_escaped = t('user_392d8d9d46', lang)

    date_escaped = html_module.escape(order.get('date', t('i18n_unknown', lang)))
    amount = order.get('amount', 0)
    status = order.get('status', 'unknown')

    is_shortage = bool(order.get('is_shortage_topup'))
    shortage_info = get_shortage_order_summary(order, lang=lang) if is_shortage else None
    if is_shortage and shortage_info:
        shortage_block = format_shortage_admin_block(order, lang)
        if lang == "fa":
            hdr = "درخواست پرداخت مابقی تمدید" if shortage_info["is_extend"] else "درخواست پرداخت مابقی سرویس"
            text = (
                f"⚡ <b>{hdr} #{order_id}</b>\n\n"
                f"👤 کاربر: {uname_escaped} (ID: <code>{order['user_id']}</code>)\n"
                f"📅 تاریخ: {date_escaped}\n"
                f"📊 وضعیت: {status}\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"{shortage_block}"
            )
        else:
            hdr = "Renewal Shortage Payment" if shortage_info["is_extend"] else "Service Shortage Payment"
            text = (
                f"⚡ <b>{hdr} #{order_id}</b>\n\n"
                f"👤 User: {uname_escaped} (ID: <code>{order['user_id']}</code>)\n"
                f"📅 Date: {date_escaped}\n"
                f"📊 Status: {status}\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"{shortage_block}"
            )
    else:
        text = t('b_balance_request_b_user_id_1f8586653d', lang, fa_parts=lambda: (f'{order_id}', f'{uname_escaped}', f"{order['user_id']}", f'{amount:,}', f'{date_escaped}', f'{status}'), en_parts=lambda: (f'{order_id}', f'{uname_escaped}', f"{order['user_id']}", f'{amount:,}', f'{date_escaped}', f'{status}'))

    buttons = []
    if status in ['pending_balance_charge', 'pending']:
        approve_btn_text = (
            ("✅ تایید و فعال‌سازی سرویس" if lang == "fa" else "✅ Approve & Activate Service")
            if is_shortage
            else t('approve_8e35ad3e33', lang)
        )
        buttons.append([
            InlineKeyboardButton(
                text=approve_btn_text,
                callback_data=f"approve_balance_{order_id}",
                style="success"
            ),
            InlineKeyboardButton(
                text=t('reject_6ed3999c19', lang),
                callback_data=f"reject_balance_{order_id}",
                style="danger"
            )
        ])
        buttons.append([
            InlineKeyboardButton(
                text=t('custom_payment_36f7f89c87', lang),
                callback_data=f"custom_payment_receipt_{order_id}",
                style="primary"
            )
        ])
        if order.get('receipt_photo_id'):
            buttons.append([
                InlineKeyboardButton(
                    text=t('view_receipt_575648cc06', lang),
                    callback_data=f"view_receipt_{order_id}",
                    style="primary"
                )
            ])

    buttons.append([
        InlineKeyboardButton(
            text=f"🔙 {t('back_d35a19b459', lang)}",
            callback_data="admin_balance"
        )
    ])

    await callback.message.edit_text(
        text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode=ParseMode.HTML
    )
    await safe_answer(callback)


async def fulfill_balance_order(
    order_id: int,
    approved_by: str = "admin",
    payment_method: str = "card"
) -> Tuple[bool, str]:
    """
    سرویس مستقل تایید و افزایش موجودی کاربر (مستقل از CallbackQuery)
    با قفل هم‌زمانی و جلوگیری قطعی از شارژ مضاعف یا تایید سفارش مسدودشده
    """
    if _main is None:
        return False, "Main module not initialized"

    try:
        async with order_guard.lock_order(order_id):
            return await _fulfill_balance_order_impl(
                order_id=order_id,
                approved_by=approved_by,
                payment_method=payment_method,
            )
    except PaymentInProgressError:
        return False, "Balance approval already in progress"


async def _fulfill_balance_order_impl(
    order_id: int,
    approved_by: str = "admin",
    payment_method: str = "card"
) -> Tuple[bool, str]:
    order = _main.orders.get(str(order_id))
    if not order:
        return False, f"Order #{order_id} not found"

    if order.get('status') in ('rejected', 'cancelled', 'expired', 'deleted'):
        logger_inst = getattr(_main, "logger", None)
        if logger_inst:
            logger_inst.warning(
                f"Blocked balance order #{order_id} (status={order.get('status')}); fulfillment rejected."
            )
        return False, f"order_not_payable:{order.get('status')}"

    if order.get('status') == 'approved':
        logger_inst = getattr(_main, "logger", None)
        if logger_inst:
            logger_inst.warning(f"Top-up order #{order_id} was already approved; duplicate operation rejected.")
        return True, "Already approved"

    user_id = order.get('user_id')
    amount = order.get('base_price') or order.get('amount', 0)
    lang = _main.get_user(user_id).get('lang', 'fa')

    # ─── مدیریت کوپن ───
    user_state = _main.user_states.get(user_id, {})
    coupon_code = user_state.get('coupon_code')
    coupon_discount = user_state.get('coupon_discount')
    coupon_applied = user_state.get('coupon_applied', False)

    if not coupon_applied or not coupon_code:
        coupon_data = _main.load_coupon_from_user_db(user_id)
        if coupon_data.get('coupon_applied'):
            coupon_code = coupon_data.get('coupon_code')
            coupon_discount = coupon_data.get('coupon_discount')
            coupon_applied = True
            _main.user_states[user_id] = {
                'coupon_code': coupon_code,
                'coupon_discount': coupon_discount,
                'coupon_applied': True
            }

    try:
        _main.update_order(
            order_id,
            status='approved',
            delivery_status='delivered',
            approved_date=now_tehran().strftime("%Y-%m-%d %H:%M:%S"),
            payment_method=payment_method,
            payment_verified=True,
        )
        if approved_by != "sms_auto":
            _cancel_balance_sms_reservation_safe(order_id)

        new_balance = _main.add_balance(user_id, amount)

        topup_bonus = 0
        if not order.get('is_shortage_topup'):
            try:
                from services.conversion_engine import get_conversion_settings
                tb = get_conversion_settings().get("wallet_topup_bonus", {}) or {}
                if tb.get("enabled"):
                    min_amt = int(tb.get("min_amount") or 0)
                    pct = max(0, min(50, int(tb.get("bonus_percent") or 0)))
                    if pct > 0 and amount >= min_amt:
                        topup_bonus = (amount * pct) // 100
                        if topup_bonus > 0:
                            new_balance = _main.add_balance(user_id, topup_bonus)
                            _main.update_order(order_id, topup_bonus=topup_bonus)
            except Exception as tb_err:
                logger_inst = getattr(_main, 'logger', None)
                if logger_inst:
                    logger_inst.warning(f"Wallet top-up bonus error for #{order_id}: {tb_err}")

        if coupon_applied and coupon_code:
            is_valid, reason = _main.is_coupon_valid_for_user(coupon_code, user_id)
            if is_valid:
                _main.save_coupon_to_user_db(user_id)
            else:
                _main.clear_coupon_from_user_db(user_id)
                if user_id in _main.user_states:
                    _main.user_states[user_id].pop('coupon_code', None)
                    _main.user_states[user_id].pop('coupon_discount', None)
                    _main.user_states[user_id].pop('coupon_applied', None)
        else:
            _main.clear_coupon_from_user_db(user_id)

        log_sys = _get_log_system()
        auto_purchase_completed = False
        auto_outcome = ""
        auto_detail: Dict[str, Any] = {}
        intent = order.get('auto_purchase_intent')
        if isinstance(intent, dict) and intent and not order.get('auto_purchase_completed'):
            auto_purchase_completed, auto_outcome, auto_detail = await _complete_auto_purchase_intent(
                user_id=user_id,
                balance_order_id=order_id,
                intent=intent,
            )

        if log_sys:
            try:
                if order.get('is_shortage_topup') and auto_purchase_completed:
                    auto_oid_log = auto_detail.get("order_id") or order.get("auto_purchase_order_id") or order_id
                    paid_p_log = int(auto_detail.get("paid_price") or (intent or {}).get("expected_price") or amount)
                    vol_log = (intent or {}).get("volume", 0)
                    days_log = (intent or {}).get("days", 0)
                    await log_sys.log_order_approved(auto_oid_log, user_id, vol_log, days_log, paid_p_log)
                else:
                    await log_sys.log_balance_charge_approved(order_id, user_id, amount)
            except Exception:
                pass

        try:
            if order.get('is_shortage_topup') and auto_purchase_completed:
                auto_oid_log = auto_detail.get("order_id") or order.get("auto_purchase_order_id")
                _main.CustomLogger.log_event(
                    'SHORTAGE_ORDER_APPROVED',
                    f'Shortage payment #{order_id} approved ({approved_by}) -> service #{auto_oid_log} activated - user: {user_id} - card: {amount:,} Toman',
                    user_id
                )
            else:
                _main.CustomLogger.log_event(
                    'BALANCE_CHARGE_APPROVED',
                    f'Top-up #{order_id} approved ({approved_by}) - user: {user_id} - {amount:,} Toman',
                    user_id
                )
        except Exception:
            pass

        if not auto_purchase_completed:
            try:
                await _main.send_sticker(user_id, 'balance_added', '💰')
            except Exception:
                pass

            # ─── پیام به کاربر (یک پیام یکپارچه برای شارژ عادی یا عدم امکان فعال‌سازی خودکار) ───
            user_lang = _main.get_user(user_id).get('lang', 'fa')
            cur_bal = int(_main.get_user(user_id).get('balance') or new_balance)
            try:
                if isinstance(intent, dict) and intent:
                    retry_cb = str(auto_detail.get("retry_cb") or "buy_service")
                    if user_lang == "fa":
                        reason_map = {
                            "shop_closed": "فروشگاه در این لحظه موقتاً بسته است.",
                            "package_inactive": "بسته انتخاب‌شده در حال حاضر غیرفعال یا تغییر کرده است.",
                            "extend_target_invalid": "سرویس قبلی برای تمدید خودکار یافت نشد یا غیرفعال است.",
                            "insufficient_balance": (
                                f"قیمت فعلی بسته ({int(auto_detail.get('required') or 0):,} تومان) "
                                f"بیشتر از موجودی فعلی ({cur_bal:,} تومان) است."
                            ),
                            "manual_required": "تحویل این پنل به‌صورت دستی انجام می‌شود و توسط ادمین انجام خواهد شد.",
                            "panel_failed": "ارتباط با سرور/پنل موقتاً با خطا مواجه شد.",
                        }
                        reason_txt = reason_map.get(auto_outcome, "تکمیل خودکار سفارش امکان‌پذیر نبود.")
                        msg_text = (
                            f"✅ <b>واریز تایید و {amount:,} تومان به کیف پول شما اضافه شد!</b>\n\n"
                            f"💰 <b>موجودی فعلی:</b> {cur_bal:,} تومان\n"
                            f"⚠️ <b>علت عدم فعال‌سازی خودکار بسته:</b> {reason_txt}\n\n"
                            f"🔒 <i>مبلغ شما با امنیت کامل در کیف پول نگهداری می‌شود؛ با دکمه زیر می‌توانید ادامه دهید:</i>"
                        )
                        retry_label = "🔄 ادامه خرید / تلاش مجدد"
                    else:
                        reason_map_en = {
                            "shop_closed": "The shop is temporarily closed right now.",
                            "package_inactive": "The selected package is no longer active.",
                            "extend_target_invalid": "The target service for renewal is unavailable.",
                            "insufficient_balance": (
                                f"Current package price ({int(auto_detail.get('required') or 0):,} Toman) "
                                f"exceeds your wallet balance ({cur_bal:,} Toman)."
                            ),
                            "manual_required": "This panel requires manual delivery.",
                            "panel_failed": "The VPN panel hit a temporary error during activation.",
                        }
                        reason_txt = reason_map_en.get(auto_outcome, "Automatic activation could not proceed.")
                        msg_text = (
                            f"✅ <b>Top-up verified! {amount:,} Toman added to your wallet.</b>\n\n"
                            f"💰 <b>Current Balance:</b> {cur_bal:,} Toman\n"
                            f"⚠️ <b>Auto-activation note:</b> {reason_txt}\n\n"
                            f"🔒 <i>Your funds are safely stored in your wallet. Tap below to continue:</i>"
                        )
                        retry_label = "🔄 Retry / Continue Purchase"
                    reply_kb = InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text=retry_label, callback_data=retry_cb, style="success")],
                        [InlineKeyboardButton(text=t('main_menu_0cdd07a7cc', user_lang), callback_data="back_to_main")],
                    ])
                    await _main.bot.send_message(
                        user_id,
                        msg_text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=reply_kb,
                    )
                else:
                    bonus_msg = ""
                    if topup_bonus > 0:
                        if user_lang == "fa":
                            bonus_msg = f"\n🎁 هدیه شارژ کیف پول: <b>+{topup_bonus:,} تومان</b>"
                        else:
                            bonus_msg = f"\n🎁 Wallet Bonus: <b>+{topup_bonus:,} Toman</b>"
                    await _main.bot.send_message(
                        user_id,
                        f"{_main.premium_emoji('success', '✅')} "
                        f"{t('balance_request_approved_7d3ee8eb96', user_lang)}\n"
                        f"{_main.premium_emoji('wallet', '💰')} {amount:,} "
                        f"{t('toman_added_ad20fe0868', user_lang)}\n"
                        f"{_main.premium_emoji('wallet', '💰')} "
                        f"{t('new_balance_2b9f0edb74', user_lang)}: "
                        f"{cur_bal:,} {t('toman_94d5eb7aad', user_lang)}"
                        f"{bonus_msg}",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(
                                text=t('main_menu_0cdd07a7cc', user_lang),
                                callback_data="back_to_main",
                            )
                        ]]),
                    )
            except Exception as e:
                logger_inst = getattr(_main, 'logger', None)
                if logger_inst:
                    logger_inst.error(f"Error sending top-up approval message: {e}")

        if log_sys:
            try:
                bal_after_final = int(_main.get_user(user_id).get('balance') or new_balance)
                if order.get('is_shortage_topup') and auto_purchase_completed:
                    auto_oid_log = auto_detail.get("order_id") or order.get("auto_purchase_order_id")
                    detail_str = f"Shortage payment #{order_id} auto-activated service #{auto_oid_log} (by {approved_by})"
                else:
                    detail_str = f"Balance top-up (order #{order_id}) by {approved_by}"
                await log_sys.log_balance_change(
                    user_id, amount + topup_bonus, bal_after_final, "add",
                    admin_id=_main.ADMIN_ID_INT if approved_by == "admin" else None,
                    details=detail_str
                )
            except Exception:
                pass

        return True, ""
    except Exception as e:
        logger_inst = getattr(_main, 'logger', None)
        if logger_inst:
            logger_inst.error(f"Error approving top-up #{order_id}: {e}", exc_info=True)
        return False, str(e)


async def _complete_auto_purchase_intent(
    user_id: int,
    balance_order_id: int,
    intent: dict,
) -> Tuple[bool, str, Dict[str, Any]]:
    """پس از شارژ کسری، خرید/تمدید بسته انتخابی را با اعتبارسنجی زنده و قفل کاربر انجام می‌دهد."""
    if _main is None or not isinstance(intent, dict):
        return False, "invalid_intent", {}

    from routers.admin_shop import is_shop_open
    from user_manager import resolve_category_package_discount

    logger_inst = getattr(_main, 'logger', None)
    user = _main.get_user(user_id)

    is_ready = bool(intent.get('is_ready_package', False))
    category_id = intent.get('category_id')
    package_id = intent.get('package_id')
    is_extend = bool(intent.get('is_extend') and intent.get('extend_order_id'))
    extend_order_id = intent.get('extend_order_id')

    if is_extend and extend_order_id:
        default_retry_cb = (
            f"quick_extend_same_{extend_order_id}_{category_id}_{package_id}"
            if (is_ready and category_id is not None and package_id is not None)
            else f"extend_service_{extend_order_id}"
        )
    elif is_ready and category_id is not None and package_id is not None:
        default_retry_cb = f"buy_package_{category_id}_{package_id}"
    else:
        default_retry_cb = "buy_service"

    try:
        async with payment_guard.lock_user(user_id):
            bal_order = _main.orders.get(str(balance_order_id))
            if not bal_order or bal_order.get('auto_purchase_completed'):
                return False, "already_completed", {"retry_cb": default_retry_cb}

            if not is_shop_open():
                _main.update_order(balance_order_id, auto_purchase_outcome="shop_closed")
                return False, "shop_closed", {"retry_cb": default_retry_cb}

            if is_extend and extend_order_id:
                parent_order = _main.orders.get(str(extend_order_id))
                if not parent_order or parent_order.get('status') not in ('approved', 'inactive'):
                    _main.update_order(balance_order_id, auto_purchase_outcome="extend_target_invalid")
                    return False, "extend_target_invalid", {"retry_cb": "buy_service"}

            # Live coupon re-validation
            cand_code = intent.get('coupon_code') or (_main.user_states.get(user_id, {}) or {}).get('coupon_code')
            live_coupon_state: Dict[str, Any] = {}
            if cand_code:
                is_cvalid, _ = _main.is_coupon_valid_for_user(cand_code, user_id)
                if is_cvalid:
                    live_coupon_state = {
                        'coupon_code': cand_code,
                        'coupon_applied': True,
                        'coupon_discount': (_main.COUPONS.get(cand_code) or {}).get('discount', 0),
                    }

            panel_type = intent.get('panel_type', 'xui')
            wg_config_file = intent.get('wg_config_file')
            inbound_ids = intent.get('inbound_ids', [])
            cat_name = intent.get('category_name') or ''
            cat_name_en = intent.get('category_name_en') or ''
            ip_limit = int(intent.get('ip_limit') or 0)

            if is_ready and category_id is not None and package_id is not None:
                found_cat = None
                found_pkg = None
                for c in _main.READY_PACKAGES.get('categories', []):
                    if c.get('id') == category_id and c.get('is_active', True):
                        found_cat = c
                        for p in c.get('packages', []):
                            if p.get('id') == package_id and p.get('is_active', True):
                                found_pkg = p
                                break
                        break
                if not found_cat or not found_pkg:
                    _main.update_order(balance_order_id, auto_purchase_outcome="package_inactive")
                    return False, "package_inactive", {"retry_cb": "buy_service"}

                vol = found_pkg.get('volume', intent.get('volume', 1))
                days = found_pkg.get('days', intent.get('days', 30))
                orig_price = int(found_pkg.get('price') or 0)
                disc_info = resolve_category_package_discount(user_id, found_cat, live_coupon_state)
                disc_pct = int(disc_info.get('discount_percent') or 0)
                disc_src = disc_info.get('discount_source', 'none')
                live_price = (
                    max(0, orig_price - (orig_price * disc_pct // 100))
                    if disc_pct > 0
                    else orig_price
                )
                cat_name = found_cat.get('name') or cat_name
                cat_name_en = found_cat.get('name_en') or cat_name_en
                if not inbound_ids:
                    inbound_ids = found_cat.get('inbound_id') or []
                ip_limit = int(intent.get('ip_limit') or found_pkg.get('ip_limit', found_cat.get('ip_limit', 0)) or 0)
                try:
                    from services.wg_panel_service import get_category_panel_type, get_category_wg_config_file
                    panel_type = get_category_panel_type(found_cat)
                    if panel_type == 'wg_panel':
                        wg_config_file = get_category_wg_config_file(found_cat)
                except Exception:
                    pass
            else:
                vol = intent.get('volume', 1)
                days = intent.get('days', 30)
                orig_price = int(_main.calculate_price(vol, days) or 0)
                disc_info = resolve_category_package_discount(user_id, None, live_coupon_state)
                disc_pct = int(disc_info.get('discount_percent') or 0)
                disc_src = disc_info.get('discount_source', 'none')
                live_price = (
                    max(0, orig_price - (orig_price * disc_pct // 100))
                    if disc_pct > 0
                    else orig_price
                )

            from user_manager import get_available_balance

            current_balance = int(user.get('balance') or 0)
            available_for_auto = get_available_balance(user_id, exclude_order_id=balance_order_id)
            if live_price > 0 and available_for_auto < live_price:
                _main.update_order(balance_order_id, auto_purchase_outcome="insufficient_balance")
                return False, "insufficient_balance", {
                    "required": live_price,
                    "balance": available_for_auto,
                    "retry_cb": default_retry_cb,
                }

            order_type = (
                "extend"
                if is_extend
                else ("ready_package" if is_ready else "purchase")
            )

            # Ensure coupon state matches resolved coupon before fulfill_vpn_order consumes it
            live_coupon_code = disc_info.get('coupon_code')
            if disc_src == 'coupon' and live_coupon_code:
                st_user = _main.user_states.setdefault(user_id, {})
                st_user['coupon_code'] = live_coupon_code
                st_user['coupon_applied'] = True
                st_user['coupon_discount'] = disc_info.get('coupon_effective_discount', disc_pct)

            if live_price > 0:
                _main.update_user(user_id, 'balance', current_balance - live_price)

            new_order_id = _main.create_order(
                user_id, vol, days, live_price, order_type, ip_limit=ip_limit
            )
            order_updates = {
                'inbound_id': None if panel_type == 'wg_panel' else inbound_ids,
                'ip_limit': ip_limit,
                'original_price': orig_price,
                'discount_percent': disc_pct,
                'discount_source': disc_src,
                'panel_type': panel_type,
                'wg_config_file': wg_config_file,
                'payment_method': 'balance_shortage_auto',
                'payment_label': '⚡ تکمیل کسری خودکار',
                'source_shortage_order_id': balance_order_id,
            }
            if disc_src == 'coupon' and live_coupon_code:
                order_updates['coupon_code'] = live_coupon_code
                order_updates['coupon_discount'] = disc_info.get('coupon_effective_discount', disc_pct)
            if is_ready:
                order_updates.update({
                    'category_id': category_id,
                    'package_id': package_id,
                    'category_name': cat_name,
                    'category_name_en': cat_name_en,
                })
            if is_extend:
                order_updates.update({
                    'parent_order_id': extend_order_id,
                    'is_extend': True,
                })
            _main.update_order(new_order_id, **order_updates)

            from routers.admin_orders import fulfill_vpn_order
            status_res, err_msg = await fulfill_vpn_order(
                new_order_id,
                approved_by="balance_auto",
                payment_method="balance_shortage_auto",
            )

            if status_res == "fulfilled":
                _main.update_order(
                    balance_order_id,
                    auto_purchase_completed=True,
                    auto_purchase_order_id=new_order_id,
                    auto_purchase_outcome="fulfilled",
                    auto_purchase_paid_price=live_price,
                )
                if user_id in _main.user_states and isinstance(_main.user_states[user_id], dict):
                    st = _main.user_states[user_id]
                    for k in ('is_ready_package', 'price', 'discount_source', 'inbound_id', 'inbound_ids', 'ip_limit', 'is_extend', 'extend_order_id'):
                        st.pop(k, None)
                    if disc_src == 'coupon':
                        for k in ('coupon_code', 'coupon_applied', 'coupon_discount'):
                            st.pop(k, None)
                return True, "fulfilled", {"order_id": new_order_id, "paid_price": live_price}

            # Refund deducted price back into wallet cleanly when panel doesn't fulfill
            if live_price > 0:
                _main.add_balance(user_id, live_price)
            outcome = "manual_required" if status_res == "manual_fulfillment_required" else "panel_failed"
            _main.update_order(
                new_order_id,
                status='cancelled',
                delivery_status=f'refunded_to_balance:{status_res}',
            )
            _main.update_order(balance_order_id, auto_purchase_outcome=outcome)
            if logger_inst:
                logger_inst.warning(
                    f"Auto-purchase stopped after shortage top-up #{balance_order_id}: {status_res} ({err_msg}); refunded to wallet."
                )
            return False, outcome, {"retry_cb": default_retry_cb, "err": err_msg}
    except PaymentInProgressError:
        return False, "locked", {"retry_cb": default_retry_cb}
    except Exception as e:
        if logger_inst:
            logger_inst.error(f"Error in _complete_auto_purchase_intent: {e}", exc_info=True)
        return False, "error", {"retry_cb": default_retry_cb, "err": str(e)}


@admin_only(answer_on_denied=False, admin_id_getter=_get_current_admin_id)
async def approve_balance(callback: CallbackQuery, order_id: int = None):
    """تایید شارژ حساب (قابل فراخوانی از ادمین در تلگرام)"""
    if _main is None:
        return

    lang = _main.get_user(callback.from_user.id).get('lang', 'fa')

    if order_id is None:
        try:
            order_id = int(callback.data.split("_")[2])
        except (ValueError, IndexError):
            await callback.answer(t('i18n_order_process_error', lang), show_alert=True)
            return

    order = _main.orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return

    if order.get('status') == 'approved':
        await callback.answer(t('i18n_order_already_approved', lang), show_alert=True)
        try:
            await callback.message.delete()
        except Exception:
            pass
        return

    if order.get('status') in ['rejected', 'cancelled', 'deleted']:
        await callback.answer(t('i18n_order_already_rejected', lang), show_alert=True)
        try:
            await callback.message.delete()
        except Exception:
            pass
        return

    user_id = order['user_id']
    amount = order.get('base_price') or order.get('amount', 0)

    success, msg = await fulfill_balance_order(order_id, approved_by="admin", payment_method="card")

    if not success:
        await callback.answer(t('i18n_balance_approve_error', lang, fa_parts=lambda: (f'{msg[:40]}',), en_parts=lambda: (f'{msg[:40]}',)), show_alert=True)
        return

    # ─── ویرایش پیام ادمین ───
    refreshed_order = _main.orders.get(str(order_id)) or order
    user_info = _main.get_user(user_id)
    new_balance = user_info.get('balance', 0)
    now_str = now_tehran().strftime('%Y-%m-%d %H:%M:%S')
    is_shortage = bool(refreshed_order.get('is_shortage_topup'))
    shortage_info = get_shortage_order_summary(refreshed_order, lang=lang) if is_shortage else None

    if is_shortage and shortage_info:
        if shortage_info['auto_purchase_completed']:
            auto_oid = shortage_info['auto_purchase_order_id']
            cat_esc = html_module.escape(shortage_info['category_name'])
            vol_s = shortage_info['volume_short']
            days_v = shortage_info['days']
            plan_p = shortage_info['expected_price']
            if lang == "fa":
                act_lbl = "تمدید" if shortage_info['is_extend'] else "فعال"
                success_text = (
                    f"✅ <b>پرداخت مابقی #{order_id} تأیید و سرویس #{auto_oid} {act_lbl} شد!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📦 سرویس: {cat_esc} ({vol_s} / {days_v} روز)\n"
                    f"💎 قیمت بسته: {plan_p:,} تومان\n"
                    f"💳 واریزی کارت: {amount:,} تومان\n"
                    f"💰 موجودی باقی‌مانده کاربر: {new_balance:,} تومان\n"
                    f"👤 کاربر: <code>{user_id}</code>\n"
                    f"🕐 زمان: {now_str}"
                )
                toast_text = f"✅ پرداخت مابقی تأیید و سرویس #{auto_oid} {act_lbl} شد!"
            else:
                act_lbl = "renewed" if shortage_info['is_extend'] else "activated"
                success_text = (
                    f"✅ <b>Shortage payment #{order_id} approved &amp; service #{auto_oid} {act_lbl}!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📦 Service: {cat_esc} ({vol_s} / {days_v}d)\n"
                    f"💎 Plan Price: {plan_p:,} Toman\n"
                    f"💳 Card Transfer: {amount:,} Toman\n"
                    f"💰 Remaining Wallet Balance: {new_balance:,} Toman\n"
                    f"👤 User: <code>{user_id}</code>\n"
                    f"🕐 Time: {now_str}"
                )
                toast_text = f"✅ Shortage payment approved & service #{auto_oid} {act_lbl}!"
        else:
            outcome_txt = html_module.escape(shortage_info['outcome_text'])
            if lang == "fa":
                success_text = (
                    f"⚠️ <b>پرداخت مابقی #{order_id} تأیید شد (ذخیره در کیف پول)</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"💳 مبلغ واریزی: {amount:,} تومان\n"
                    f"👤 کاربر: <code>{user_id}</code>\n"
                    f"💰 موجودی فعلی کاربر: {new_balance:,} تومان\n"
                    f"ℹ️ علت عدم فعال‌سازی خودکار: {outcome_txt}\n"
                    f"🕐 زمان: {now_str}"
                )
                toast_text = "⚠️ پرداخت تأیید شد؛ فعال‌سازی خودکار انجام نشد و مبلغ در کیف پول ذخیره شد."
            else:
                success_text = (
                    f"⚠️ <b>Shortage payment #{order_id} approved (saved to wallet)</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"💳 Card Transfer: {amount:,} Toman\n"
                    f"👤 User: <code>{user_id}</code>\n"
                    f"💰 User Wallet Balance: {new_balance:,} Toman\n"
                    f"ℹ️ Auto-activation note: {outcome_txt}\n"
                    f"🕐 Time: {now_str}"
                )
                toast_text = "⚠️ Payment approved; auto-activation skipped and funds saved to wallet."
    else:
        success_text = t('i18n_balance_approved_admin', lang, fa_parts=lambda: (f'{order_id}', f'{amount:,}', f'{user_id}', f'{new_balance:,}', now_str), en_parts=lambda: (f'{order_id}', f'{amount:,}', f'{user_id}', f'{new_balance:,}', now_str))
        toast_text = t('balance_added_34c9e9c47c', lang)

    try:
        if callback.message.photo:
            await callback.message.edit_caption(
                caption=success_text, parse_mode=ParseMode.HTML, reply_markup=None
            )
        elif callback.message.document:
            await callback.message.edit_caption(
                caption=success_text, parse_mode=ParseMode.HTML, reply_markup=None
            )
        elif callback.message.text:
            await callback.message.edit_text(
                success_text, parse_mode=ParseMode.HTML, reply_markup=None
            )
        else:
            await callback.message.delete()
            await _main.bot.send_message(
                callback.message.chat.id, success_text, parse_mode=ParseMode.HTML
            )
    except Exception as e:
        logger = getattr(_main, 'logger', None)
        if logger:
            logger.warning(f"Error editing admin message: {e}")
        try:
            await callback.message.delete()
        except Exception:
            pass

    await callback.answer(
        toast_text,
        show_alert=True
    )


@admin_only(answer_on_denied=False, admin_id_getter=_get_current_admin_id)
async def reject_balance(callback: CallbackQuery):
    """رد درخواست شارژ"""
    if _main is None:
        return

    lang = _main.get_user(callback.from_user.id).get('lang', 'fa')

    try:
        parts = callback.data.split("_")
        order_id = int(parts[2])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_invalid_callback_format', lang), show_alert=True)
        return

    order = _main.orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return

    _main.update_order(order_id, status='rejected')
    _cancel_balance_sms_reservation_safe(order_id)
    is_shortage = bool(order.get('is_shortage_topup'))

    if order.get('receipt_status_message_id') and hasattr(_main, 'update_user_receipt_review_status'):
        try:
            await _main.update_user_receipt_review_status(order, 'rejected')
        except Exception:
            pass

    try:
        user_lang = _main.get_user(order['user_id']).get('lang', 'fa')
        amount = order.get('amount', 0)

        if is_shortage:
            if user_lang == "fa":
                rej_msg = (
                    f"{_main.premium_emoji('fail', '❌')} <b>فیش پرداخت مابقی شما رد شد!</b>\n\n"
                    f"{_main.premium_emoji('id', '🆔')} سفارش: <code>#{order_id}</code>\n"
                    f"{_main.premium_emoji('wallet', '💳')} مبلغ: {amount:,} تومان"
                )
            else:
                rej_msg = (
                    f"{_main.premium_emoji('fail', '❌')} <b>Your shortage payment receipt was rejected!</b>\n\n"
                    f"{_main.premium_emoji('id', '🆔')} Order: <code>#{order_id}</code>\n"
                    f"{_main.premium_emoji('wallet', '💳')} Amount: {amount:,} Toman"
                )
            await _main.bot.send_message(order['user_id'], rej_msg, parse_mode=ParseMode.HTML)
        else:
            await _main.bot.send_message(
                order['user_id'],
                t('b_your_balance_request_was_r_14ccca2768', user_lang, fa_parts=lambda: (f"{_main.premium_emoji('fail', '❌')}", f"{_main.premium_emoji('id', '🆔')}", f'{order_id}', f"{_main.premium_emoji('wallet', '💰')}", f'{amount:,}'), en_parts=lambda: (f"{_main.premium_emoji('fail', '❌')}", f"{_main.premium_emoji('id', '🆔')}", f'{order_id}', f"{_main.premium_emoji('wallet', '💰')}", f'{amount:,}')),
                parse_mode=ParseMode.HTML,
            )
    except Exception as e:
        logger = getattr(_main, 'logger', None)
        if logger:
            logger.error(f"Error sending rejection message: {e}")

    log_sys = _get_log_system()
    if log_sys:
        try:
            await log_sys.log_admin_action(
                callback.from_user.id,
                f"Rejected {'shortage payment' if is_shortage else 'top-up request'} #{order_id}",
                target_user=order['user_id'],
                details=f"Amount: {order.get('amount', 0):,} Toman"
            )
        except Exception:
            pass

    try:
        _main.CustomLogger.log_event(
            'BALANCE_REJECTED',
            f"{'Shortage payment' if is_shortage else 'Top-up'} #{order_id} rejected - user: {order['user_id']}",
            order['user_id']
        )
    except Exception:
        pass

    await callback.answer(
        ("✅ فیش پرداخت مابقی رد شد" if lang == "fa" else "✅ Shortage payment rejected")
        if is_shortage
        else t('balance_request_rejected_41a1cb90f2', lang),
        show_alert=True
    )

    await admin_balance(callback)


# ─────────────────────────────────────────────────────
# exports
# ─────────────────────────────────────────────────────
__all__ = [
    'register_balance_handlers',
    'approve_balance',
    'fulfill_balance_order',
    'process_balance_amount',
    'create_balance_order',
    'pay_shortage_card',
    'get_shortage_order_summary',
    'format_shortage_admin_block',
    'get_balance_quick_amounts',
    'get_most_expensive_package_amount',
]