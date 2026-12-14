"""
services/conversion_engine.py
-----------------------------
موتور جامع افزایش نرخ تبدیل (CRO) و اتوماسیون رشد فروش:
- نگهداری تنظیمات ماژولار در configs_pool['conversion_settings']
- وضعیت پایدار ضد اسپم در data/conversion_state.json
- قیف تبدیل اکانت تست (بررسی مصرف + کمک اتصال / پیشنهاد تبدیل)
- ریکاوری سبد رهاشده (awaiting_payment و مشاهده بدون فاکتور)
- بازگشت مشتریان منقضی‌شده (Win-Back)
- مشوق‌های شخصی کوتاه‌مدت، خرید اول، کش‌بک وفاداری و پاداش کانال اختیاری
- بخش‌بندی مخاطبان برودکست و محاسبه آمار قیف تبدیل
"""

from __future__ import annotations

import asyncio
import copy
import html
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.save_scheduler import schedule_file_save
from database import (
    BLACKLIST,
    READY_PACKAGES,
    USER_TEST_USAGE,
    configs_pool,
    now_tehran,
    now_tehran_iso,
    orders,
    update_order,
    users,
)
from db_storage import DATA_DIR
from text_utils import parse_tehran_datetime

logger = logging.getLogger(__name__)

CONVERSION_STATE_FILE = os.path.join(DATA_DIR, "conversion_state.json")

DEFAULT_CONVERSION_SETTINGS: Dict[str, Any] = {
    "enabled": True,
    "quiet_hours_enabled": True,
    "quiet_start_hour": 23,
    "quiet_end_hour": 9,
    "onboarding_social_proof": True,
    "social_proof_min_reviews": 5,
    "first_buyer_menu_priority": True,
    "campaign_deeplinks_enabled": True,
    "auto_popular_badge": True,
    "auto_popular_min_orders": 3,
    "price_anchoring_hint": True,
    "checkout_inline_coupon": True,
    "category_descriptions_preview": False,
    "shortage_autopay_enabled": True,
    "trial_config_upgrade_cta": True,
    "quick_renew_button": True,
    "ai_consultative_sales": True,
    "trial_checkin": {
        "enabled": True,
        "delay_minutes": 150,
        "min_used_mb": 20,
        "offer_enabled": False,
        "offer_discount_percent": 10,
        "offer_valid_hours": 6,
    },
    "trial_expired_followup": {
        "enabled": True,
        "delay_hours": 6,
        "offer_enabled": False,
        "offer_discount_percent": 10,
        "offer_valid_hours": 12,
    },
    "abandoned_cart": {
        "enabled": True,
        "first_reminder_minutes": 15,
        "second_reminder_hours": 6,
        "rescue_offer_enabled": False,
        "rescue_discount_percent": 5,
        "rescue_valid_hours": 3,
    },
    "viewed_package_nudge": {
        "enabled": True,
        "delay_minutes": 120,
        "cooldown_days": 7,
    },
    "winback": {
        "enabled": True,
        "days_after_expiry": [3, 7],
        "offer_enabled": False,
        "offer_discount_percent": 10,
        "offer_valid_hours": 24,
    },
    "first_purchase_offer": {
        "enabled": False,
        "discount_percent": 10,
        "valid_hours": 24,
    },
    "two_sided_referral": {
        "enabled": False,
        "invitee_discount_percent": 10,
        "invitee_bonus_toman": 0,
        "valid_hours": 48,
    },
    "wallet_topup_bonus": {
        "enabled": False,
        "min_amount": 200000,
        "bonus_percent": 5,
    },
    "loyalty_cashback": {
        "enabled": False,
        "cashback_percent": 5,
        "min_order_amount": 0,
    },
    "optional_channel_reward": {
        "enabled": False,
        "reward_type": "balance",
        "amount_toman": 10000,
        "discount_percent": 10,
        "valid_hours": 48,
    },
}

_DEFAULT_STATE: Dict[str, Any] = {
    "trial_checkin_sent": {},
    "trial_expired_at": {},
    "trial_expired_followup_sent": {},
    "abandoned_r1_sent": {},
    "abandoned_r2_sent": {},
    "viewed_nudge_sent": {},
    "service_expired_at": {},
    "winback_sent": {},
    "stats": {
        "recovered_orders": [],
        "trial_converted_users": [],
        "winback_orders": [],
    },
}

_conversion_state: Optional[Dict[str, Any]] = None
_popular_cache: Dict[int, Tuple[float, Optional[int]]] = {}
_POPULAR_CACHE_TTL = 300.0


def _deep_merge_defaults(target: dict, defaults: dict) -> bool:
    """Ensure all keys in `defaults` exist inside `target` without clobbering saved values."""
    changed = False
    for key, val in defaults.items():
        if key not in target or not isinstance(target[key], type(val)):
            if isinstance(val, dict):
                existing = target.get(key)
                if isinstance(existing, dict):
                    if _deep_merge_defaults(existing, val):
                        changed = True
                else:
                    target[key] = copy.deepcopy(val)
                    changed = True
            else:
                if key not in target or target[key] is None:
                    target[key] = copy.deepcopy(val)
                    changed = True
        elif isinstance(val, dict):
            if _deep_merge_defaults(target[key], val):
                changed = True
    return changed


def get_conversion_settings() -> Dict[str, Any]:
    """Return merged conversion settings dict backed by configs_pool['conversion_settings']."""
    raw = configs_pool.get("conversion_settings")
    if not isinstance(raw, dict):
        raw = copy.deepcopy(DEFAULT_CONVERSION_SETTINGS)
        configs_pool["conversion_settings"] = raw
    else:
        _deep_merge_defaults(raw, DEFAULT_CONVERSION_SETTINGS)
    return raw


def update_conversion_settings(section: Optional[str] = None, **changes: Any) -> Dict[str, Any]:
    """Update top-level or nested conversion settings and schedule configs persistence."""
    settings = get_conversion_settings()
    if section:
        sub = settings.get(section)
        if not isinstance(sub, dict):
            sub = {}
            settings[section] = sub
        sub.update(changes)
    else:
        settings.update(changes)
    configs_pool["conversion_settings"] = settings
    if section is None:
        if "auto_popular_badge" in changes or "auto_popular_min_orders" in changes:
            _popular_cache.clear()
        if "ai_consultative_sales" in changes:
            try:
                import config as _cfg_mod
                _cfg_mod.refresh_gemini_prompt()
            except Exception:
                pass
    schedule_file_save("configs", delay=1.0)
    return settings


def reset_conversion_settings(mode: str = "incentives_off") -> Dict[str, Any]:
    """Reset financial incentives OFF or restore full safe factory defaults."""
    if mode == "factory":
        configs_pool["conversion_settings"] = copy.deepcopy(DEFAULT_CONVERSION_SETTINGS)
        _popular_cache.clear()
        try:
            import config as _cfg_mod
            _cfg_mod.refresh_gemini_prompt()
        except Exception:
            pass
        schedule_file_save("configs", delay=1.0)
        return configs_pool["conversion_settings"]

    settings = get_conversion_settings()
    for sec, key in (
        ("trial_checkin", "offer_enabled"),
        ("trial_expired_followup", "offer_enabled"),
        ("abandoned_cart", "rescue_offer_enabled"),
        ("winback", "offer_enabled"),
        ("first_purchase_offer", "enabled"),
        ("two_sided_referral", "enabled"),
        ("wallet_topup_bonus", "enabled"),
        ("loyalty_cashback", "enabled"),
        ("optional_channel_reward", "enabled"),
    ):
        if isinstance(settings.get(sec), dict):
            settings[sec][key] = False
    configs_pool["conversion_settings"] = settings
    schedule_file_save("configs", delay=1.0)
    return settings


def compute_shortage_topup_plan(
    user_balance: int,
    final_price: int,
    price_settings: Optional[dict] = None,
) -> Optional[Dict[str, Any]]:
    """Compute safe card-shortage top-up plan or return None if inapplicable."""
    if not get_conversion_settings().get("shortage_autopay_enabled", True):
        return None
    try:
        bal = int(user_balance or 0)
        price = int(final_price or 0)
    except (TypeError, ValueError):
        return None
    if price <= 0 or bal <= 0 or bal >= price:
        return None

    shortage = price - bal
    ps = price_settings if isinstance(price_settings, dict) else (configs_pool.get("price_settings", {}) or {})
    try:
        min_charge = max(1000, int(ps.get("min_charge", 10000) or 10000))
    except (TypeError, ValueError):
        min_charge = 10000
    try:
        max_charge = max(min_charge, int(ps.get("max_charge", 5000000) or 5000000))
    except (TypeError, ValueError):
        max_charge = 5000000

    charge_amount = max(1000, min_charge, shortage)
    if charge_amount >= price or charge_amount > max_charge:
        return None

    return {
        "shortage": shortage,
        "charge_amount": charge_amount,
        "surplus": charge_amount - shortage,
        "min_charge": min_charge,
        "capped_by_min_charge": charge_amount > shortage,
    }


def get_invoice_deadline_minutes() -> int:
    """Return the active awaiting_payment invoice deadline window in minutes."""
    deadline_minutes = 30
    try:
        sms_cfg = configs_pool.get("sms_payment_settings", {}) or {}
        if sms_cfg.get("enabled"):
            deadline_minutes = int(sms_cfg.get("window_minutes") or 30)
        else:
            try:
                import main
                sms_mgr = getattr(main, "sms_payment_manager", None)
            except Exception:
                sms_mgr = None
            if sms_mgr and sms_mgr.is_enabled():
                deadline_minutes = int(sms_mgr.get_window_minutes() or 30)
            elif "default_payment_timeout" in configs_pool:
                deadline_minutes = int(configs_pool.get("default_payment_timeout") or 30)
    except Exception:
        deadline_minutes = 30
    return max(5, min(1440, deadline_minutes))


def _cancel_sms_reservation_safe(order_id: int) -> None:
    """Best-effort cancellation of any SMS unique-amount reservation for order_id."""
    try:
        import main
        sms_mgr = getattr(main, "sms_payment_manager", None)
        if sms_mgr and getattr(sms_mgr, "db", None):
            sms_mgr.db.cancel_reservation(int(order_id))
    except Exception as e:
        logger.debug(f"Could not cancel SMS reservation for order #{order_id}: {e}")


def is_invoice_expired(order: Any, now: Optional[datetime] = None) -> bool:
    """Return True if an awaiting_payment order has passed its payment deadline."""
    if not isinstance(order, dict) or order.get("status") != "awaiting_payment":
        return False
    ref_now = now or now_tehran()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=TEHRAN_TZ)

    exp_dt = parse_tehran_datetime(order.get("expires_at"))
    if exp_dt is None:
        created_dt = _parse_order_dt(order, prefer_approved=False)
        if created_dt is None:
            return False
        try:
            dl_min = int(order.get("deadline_minutes") or get_invoice_deadline_minutes())
        except (TypeError, ValueError):
            dl_min = get_invoice_deadline_minutes()
        dl_min = max(5, min(1440, dl_min))
        exp_dt = created_dt + timedelta(minutes=dl_min)
    return ref_now >= exp_dt


def expire_stale_open_invoices(user_id: Optional[int] = None) -> List[int]:
    """Silently cancel awaiting_payment invoices past their deadline (zero user spam)."""
    now = now_tehran()
    expired_ids: List[int] = []
    for oid_str, order in list(orders.items()):
        if not isinstance(order, dict) or order.get("status") != "awaiting_payment":
            continue
        if _is_test_order_obj(order):
            continue
        o_uid = order.get("user_id")
        if user_id is not None and o_uid != user_id:
            continue
        if not is_invoice_expired(order, now=now):
            continue
        try:
            oid_int = int(order.get("order_id") or oid_str)
        except (TypeError, ValueError):
            continue
        update_order(
            oid_int,
            status="cancelled",
            cancelled_reason="timeout_expired",
            expired_at=now.isoformat(),
        )
        _cancel_sms_reservation_safe(oid_int)
        expired_ids.append(oid_int)
    if expired_ids:
        logger.info(f"⌛ [invoice_lifecycle] Silently expired stale awaiting_payment invoices: {expired_ids}")
    return expired_ids


def enforce_max_open_invoices(user_id: int, max_open: int = 2) -> List[int]:
    """Ensure user has fewer than max_open awaiting_payment invoices before opening a new one."""
    expire_stale_open_invoices(user_id)
    now = now_tehran()
    limit = max(1, int(max_open))

    open_orders: List[Tuple[datetime, int, dict]] = []
    for oid_str, order in list(orders.items()):
        if not isinstance(order, dict) or order.get("status") != "awaiting_payment":
            continue
        if order.get("user_id") != user_id or _is_test_order_obj(order):
            continue
        try:
            oid_int = int(order.get("order_id") or oid_str)
        except (TypeError, ValueError):
            continue
        dt = _parse_order_dt(order, prefer_approved=False) or datetime.min.replace(tzinfo=TEHRAN_TZ)
        open_orders.append((dt, oid_int, order))

    open_orders.sort(key=lambda item: (item[0], item[1]))
    closed_ids: List[int] = []
    while len(open_orders) >= limit:
        _, oid_int, _ = open_orders.pop(0)
        update_order(
            oid_int,
            status="cancelled",
            cancelled_reason="max_open_invoices",
            cancelled_at=now.isoformat(),
        )
        _cancel_sms_reservation_safe(oid_int)
        closed_ids.append(oid_int)

    if closed_ids:
        logger.info(
            f"⚠️ [invoice_lifecycle] Closed oldest open invoice(s) {closed_ids} for user {user_id} (max_open={limit})"
        )
    return closed_ids


def format_closed_invoices_alert(
    closed_ids: List[int],
    lang: str = "fa",
    max_open: int = 2,
) -> str:
    """Format yellow-warning notice shown when opening a 3rd invoice closes oldest open one(s)."""
    if not closed_ids:
        return ""
    if len(closed_ids) == 1:
        oid = closed_ids[0]
        if lang == "fa":
            return f"⚠️ رسید #{oid} به دلیل محدودیت حداکثری {max_open} رسید باز برای کاربر بسته شد."
        return f"⚠️ Invoice #{oid} was closed due to the maximum limit of {max_open} open invoices per user."
    if lang == "fa":
        ids_fa = "، ".join(f"#{oid}" for oid in closed_ids)
        return f"⚠️ رسیدهای {ids_fa} به دلیل محدودیت حداکثری {max_open} رسید باز برای کاربر بسته شدند."
    ids_en = ", ".join(f"#{oid}" for oid in closed_ids)
    return f"⚠️ Invoices {ids_en} were closed due to the maximum limit of {max_open} open invoices per user."


def format_expired_invoice_notice(
    order_id: int,
    reason: str = "timeout_expired",
    lang: str = "fa",
    html_bold: bool = False,
) -> str:
    """Format yellow-warning notice for expired or max-open-closed invoices (matches SMS popup style)."""
    if reason == "max_open_invoices":
        if lang == "fa":
            head = f"⚠️ رسید #{order_id} به دلیل محدودیت حداکثری ۲ رسید باز بسته شده!"
            tail = "لطفاً رسید جدید ثبت کنید و فیش واریزیتون رو بفرستید."
        else:
            head = f"⚠️ Invoice #{order_id} was closed due to the 2-open-invoice limit!"
            tail = "Please create a new invoice and submit your payment receipt."
    else:
        if lang == "fa":
            head = f"⚠️ رسید #{order_id} منقضی شده!"
            tail = "لطفاً رسید جدید ثبت کنید و فیش واریزیتون رو بفرستید."
        else:
            head = f"⚠️ Invoice #{order_id} has expired!"
            tail = "Please create a new invoice and submit your payment receipt."

    if html_bold:
        return f"<b>{html.escape(head)}</b>\n\n{html.escape(tail)}"
    return f"{head} {tail}"


def find_recent_expired_invoice(user_id: int, within_hours: int = 48) -> Optional[dict]:
    """Return newest recently-expired/closed invoice for user if no newer active/approved order superseded it."""
    now = now_tehran()
    cutoff = now - timedelta(hours=max(1, int(within_hours)))
    best_expired: Optional[Tuple[datetime, int, dict]] = None
    newest_active_dt: Optional[datetime] = None

    for oid_str, order in orders.items():
        if not isinstance(order, dict) or order.get("user_id") != user_id or _is_test_order_obj(order):
            continue
        status = order.get("status")
        dt = (
            parse_tehran_datetime(order.get("expired_at"))
            or parse_tehran_datetime(order.get("cancelled_at"))
            or _parse_order_dt(order, prefer_approved=False)
        )
        if status in ("awaiting_payment", "pending", "pending_balance_charge", "approved"):
            c_dt = _parse_order_dt(order, prefer_approved=False)
            if c_dt and (newest_active_dt is None or c_dt > newest_active_dt):
                newest_active_dt = c_dt
        elif status == "cancelled" and order.get("cancelled_reason") in ("timeout_expired", "max_open_invoices"):
            if dt and dt >= cutoff:
                try:
                    oid_int = int(order.get("order_id") or oid_str)
                except (TypeError, ValueError):
                    oid_int = 0
                cand_dt = _parse_order_dt(order, prefer_approved=False) or dt
                if best_expired is None or (cand_dt, oid_int) > (best_expired[0], best_expired[1]):
                    best_expired = (cand_dt, oid_int, order)

    if best_expired is None:
        return None
    if newest_active_dt and newest_active_dt > best_expired[0]:
        return None
    return best_expired[2]


def load_conversion_state() -> Dict[str, Any]:
    """Load persistent conversion state from disk into memory."""
    global _conversion_state
    if _conversion_state is not None:
        return _conversion_state

    loaded: Dict[str, Any] = {}
    if os.path.exists(CONVERSION_STATE_FILE):
        try:
            with open(CONVERSION_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    loaded = data
        except Exception as e:
            logger.warning(f"Failed loading conversion_state.json: {e}")

    state = copy.deepcopy(_DEFAULT_STATE)
    for k, default_val in _DEFAULT_STATE.items():
        val = loaded.get(k)
        if isinstance(val, dict):
            if k == "stats":
                for sk, sv in default_val.items():
                    if isinstance(val.get(sk), list):
                        state["stats"][sk] = list(val[sk])
            else:
                state[k] = val
    _conversion_state = state
    return _conversion_state


def save_conversion_state() -> bool:
    """Atomically persist conversion_state.json to disk."""
    state = load_conversion_state()
    tmp_path = f"{CONVERSION_STATE_FILE}.tmp"
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, CONVERSION_STATE_FILE)
        return True
    except Exception as e:
        logger.error(f"Error saving conversion_state.json: {e}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return False


def is_in_quiet_hours(now_dt: Optional[datetime] = None) -> bool:
    """Return True when current Tehran hour falls inside configured quiet hours."""
    settings = get_conversion_settings()
    if not settings.get("quiet_hours_enabled", True):
        return False
    dt = now_dt or now_tehran()
    try:
        start_h = int(settings.get("quiet_start_hour", 23)) % 24
        end_h = int(settings.get("quiet_end_hour", 9)) % 24
    except (TypeError, ValueError):
        start_h, end_h = 23, 9
    h = dt.hour
    if start_h == end_h:
        return False
    if start_h < end_h:
        return start_h <= h < end_h
    return h >= start_h or h < end_h


def _is_test_order_obj(order: Any) -> bool:
    if not isinstance(order, dict):
        return False
    o_type = str(order.get("type", "")).lower()
    email = str(order.get("email") or "")
    return bool(
        o_type == "test"
        or order.get("is_test", False)
        or email.startswith("test_")
        or bool(re.match(r"^t\d+_", email))
    )


def _is_paid_vpn_order_obj(order: Any) -> bool:
    if not isinstance(order, dict):
        return False
    if order.get("status") != "approved":
        return False
    o_type = str(order.get("type", "")).lower()
    if o_type in ("test", "balance_charge") or _is_test_order_obj(order):
        return False
    return True


def _parse_order_dt(order: dict, prefer_approved: bool = False) -> Optional[datetime]:
    keys = (
        ("approved_date", "created_at", "date", "updated_at")
        if prefer_approved
        else ("created_at", "date", "approved_date", "updated_at")
    )
    for key in keys:
        raw = order.get(key)
        if raw:
            dt = parse_tehran_datetime(raw)
            if dt is not None:
                return dt
    return None


def _user_has_paid_purchase(user_id: int) -> bool:
    """Check both user.total_purchases and actual approved paid VPN orders."""
    u = users.get(str(user_id))
    if isinstance(u, dict) and int(u.get("total_purchases") or 0) > 0:
        return True
    for o in orders.values():
        if isinstance(o, dict) and o.get("user_id") == user_id and _is_paid_vpn_order_obj(o):
            return True
    return False


def _user_has_approved_order_after(user_id: int, ref_dt: datetime) -> bool:
    margin_dt = ref_dt - timedelta(seconds=2)
    for o in orders.values():
        if not isinstance(o, dict) or o.get("user_id") != user_id:
            continue
        if not _is_paid_vpn_order_obj(o):
            continue
        odt = _parse_order_dt(o, prefer_approved=True)
        if odt is not None and odt >= margin_dt:
            return True
    return False


def _is_user_eligible_for_nudge(user_id: int) -> bool:
    if not user_id or user_id in BLACKLIST:
        return False
    u = users.get(str(user_id))
    if not isinstance(u, dict):
        return False
    if u.get("is_active") is False:
        return False
    if u.get("registration_status") in ("cancelled", "rejected"):
        return False
    manual = configs_pool.get("manual_approval_settings", {}) or {}
    if manual.get("enabled") and not (u.get("approved_by_admin") or u.get("has_purchased")):
        return False
    return True


def _get_user_lang(user_id: int) -> str:
    u = users.get(str(user_id))
    return (u.get("lang") if isinstance(u, dict) else None) or "fa"


def _format_remaining_short(expires_at_iso: Optional[str], lang: str = "fa") -> str:
    if not expires_at_iso:
        return ""
    exp_dt = parse_tehran_datetime(expires_at_iso)
    if exp_dt is None:
        return ""
    secs = max(0, int((exp_dt - now_tehran()).total_seconds()))
    hours = secs // 3600
    mins = (secs % 3600) // 60
    if lang == "fa":
        if hours >= 24:
            days = hours // 24
            rem_h = hours % 24
            return f"{days} روز" if rem_h == 0 else f"{days} روز و {rem_h} ساعت"
        if hours > 0:
            return f"{hours} ساعت و {mins} دقیقه" if mins > 0 else f"{hours} ساعت"
        return f"{max(1, mins)} دقیقه"
    if hours >= 24:
        days = hours // 24
        rem_h = hours % 24
        return f"{days}d" if rem_h == 0 else f"{days}d {rem_h}h"
    if hours > 0:
        return f"{hours}h {mins}m" if mins > 0 else f"{hours}h"
    return f"{max(1, mins)}m"


# ==============================================================================
# Personal Flash Offers, First-Purchase Offer, Loyalty Cashback & Channel Reward
# ==============================================================================


def grant_personal_flash_offer(
    user_id: int,
    discount_percent: int,
    valid_hours: int,
    reason: str,
) -> Optional[dict]:
    """Attach a time-limited personal discount offer onto users[uid]['personal_offer']."""
    uid = str(user_id)
    if uid not in users or not isinstance(users[uid], dict):
        return None
    try:
        pct = max(0, min(80, int(discount_percent or 0)))
        hrs = max(1, min(720, int(valid_hours or 6)))
    except (TypeError, ValueError):
        return None
    if pct <= 0:
        return None

    now = now_tehran()
    existing = users[uid].get("personal_offer")
    if isinstance(existing, dict) and not existing.get("used"):
        exp_dt = parse_tehran_datetime(existing.get("expires_at"))
        if exp_dt and exp_dt > now and int(existing.get("discount_percent") or 0) >= pct:
            return existing

    offer = {
        "discount_percent": pct,
        "expires_at": (now + timedelta(hours=hrs)).isoformat(),
        "reason": str(reason),
        "used": False,
        "created_at": now.isoformat(),
    }
    users[uid]["personal_offer"] = offer
    users[uid]["updated_at"] = now.isoformat()
    schedule_file_save("users", delay=1.0)
    logger.info(
        f"🎁 [conversion] Granted {pct}% personal offer ({reason}) to user {user_id} for {hrs}h"
    )
    return offer


def get_active_auto_offer_for_user(user_id: int) -> Optional[Dict[str, Any]]:
    """Return the single highest valid automatic discount offer for user_id (or None)."""
    uid = str(user_id)
    user = users.get(uid)
    if not isinstance(user, dict):
        return None

    now = now_tehran()
    candidates: List[Dict[str, Any]] = []

    po = user.get("personal_offer")
    if isinstance(po, dict) and not po.get("used"):
        exp_dt = parse_tehran_datetime(po.get("expires_at"))
        pct = int(po.get("discount_percent") or 0)
        if pct > 0 and exp_dt is not None and exp_dt > now:
            reason = str(po.get("reason") or "personal_offer")
            src = "referral_invitee" if reason == "referral_invitee" else "personal_offer"
            candidates.append(
                {
                    "discount_percent": pct,
                    "source": src,
                    "reason": reason,
                    "expires_at": po.get("expires_at"),
                }
            )

    settings = get_conversion_settings()
    fp = settings.get("first_purchase_offer", {}) or {}
    if fp.get("enabled") and not user.get("first_purchase_offer_used"):
        if not _user_has_paid_purchase(user_id):
            pct = max(0, min(80, int(fp.get("discount_percent") or 0)))
            valid_hours = max(1, int(fp.get("valid_hours") or 24))
            created_dt = parse_tehran_datetime(user.get("created_at"))
            if pct > 0:
                if created_dt is None:
                    exp_dt = now + timedelta(hours=valid_hours)
                    candidates.append(
                        {
                            "discount_percent": pct,
                            "source": "first_purchase",
                            "reason": "first_purchase",
                            "expires_at": exp_dt.isoformat(),
                        }
                    )
                else:
                    exp_dt = created_dt + timedelta(hours=valid_hours)
                    if exp_dt > now:
                        candidates.append(
                            {
                                "discount_percent": pct,
                                "source": "first_purchase",
                                "reason": "first_purchase",
                                "expires_at": exp_dt.isoformat(),
                            }
                        )

    if not candidates:
        return None
    return max(candidates, key=lambda item: item["discount_percent"])


def format_auto_offer_banner(offer: Optional[Dict[str, Any]], lang: str = "fa") -> str:
    """Build a short human-readable HTML banner for an active personal/first-purchase offer."""
    if not offer:
        return ""
    pct = int(offer.get("discount_percent") or 0)
    if pct <= 0:
        return ""
    rem = _format_remaining_short(offer.get("expires_at"), lang=lang)
    reason = offer.get("reason", "")

    if lang == "fa":
        label_map = {
            "first_purchase": "تخفیف ویژه خرید اول",
            "trial_convert": "تخفیف ویژه تبدیل تست به اشتراک",
            "cart_rescue": "تخفیف ویژه تکمیل خرید",
            "winback": "هدیه خوش‌آمدگویی بازگشت",
            "channel_reward": "تخفیف هدیه عضویت کانال",
            "referral_invitee": "تخفیف خوش‌آمدگویی دعوت دوستان",
        }
        title = label_map.get(reason, "پیشنهاد ویژه اختصاصی شما")
        rem_part = f" (اعتبار: {rem})" if rem else ""
        return f"🎁 <b>{title}: {pct}٪ تخفیف فعال</b>{rem_part}"

    label_map_en = {
        "first_purchase": "First-Purchase Welcome Offer",
        "trial_convert": "Special Trial Upgrade Offer",
        "cart_rescue": "Special Checkout Completion Offer",
        "winback": "Welcome-Back Gift",
        "channel_reward": "Channel Join Gift Discount",
        "referral_invitee": "Friend Invite Welcome Discount",
    }
    title = label_map_en.get(reason, "Personal Special Offer")
    rem_part = f" (expires in {rem})" if rem else ""
    return f"🎁 <b>{title}: {pct}% OFF Active</b>{rem_part}"


def consume_personal_offer(user_id: int, order: Optional[dict] = None) -> bool:
    """Consume active personal / first-purchase offer on order approval (idempotent)."""
    if isinstance(order, dict) and order.get("personal_offer_consumed"):
        return False

    uid = str(user_id)
    user = users.get(uid)
    if not isinstance(user, dict):
        return False

    disc_src = (order or {}).get("discount_source", "")
    changed = False

    if disc_src in ("personal_offer", "referral_invitee"):
        po = user.get("personal_offer")
        if isinstance(po, dict) and not po.get("used"):
            po["used"] = True
            po["used_at"] = now_tehran_iso()
            changed = True

    if not user.get("first_purchase_offer_used"):
        user["first_purchase_offer_used"] = True
        changed = True

    if isinstance(order, dict) and order.get("order_id") is not None and changed:
        update_order(int(order["order_id"]), personal_offer_consumed=True)

    if changed:
        user["updated_at"] = now_tehran_iso()
        schedule_file_save("users", delay=0.5)
    return changed


async def apply_loyalty_cashback(
    bot: Optional[Bot],
    user_id: int,
    order_id: int,
    paid_price: int,
) -> int:
    """Grant configured loyalty cashback percentage after a paid VPN purchase/renewal."""
    order = orders.get(str(order_id))
    if not isinstance(order, dict):
        return 0
    if order.get("cashback_granted") or _is_test_order_obj(order):
        return 0
    if str(order.get("type", "")).lower() == "balance_charge":
        return 0

    try:
        price_num = int(paid_price or 0)
    except (TypeError, ValueError):
        price_num = 0
    if price_num <= 0:
        return 0

    settings = get_conversion_settings()
    lc = settings.get("loyalty_cashback", {}) or {}
    if not lc.get("enabled"):
        return 0
    try:
        pct = max(0, min(50, int(lc.get("cashback_percent") or 0)))
    except (TypeError, ValueError):
        pct = 0
    if pct <= 0:
        return 0
    try:
        min_amt = max(0, int(lc.get("min_order_amount") or 0))
    except (TypeError, ValueError):
        min_amt = 0
    if min_amt > 0 and price_num < min_amt:
        return 0

    cashback = (price_num * pct) // 100
    if cashback <= 0:
        return 0

    from user_manager import add_balance

    new_balance = add_balance(user_id, cashback)
    update_order(order_id, cashback_granted=True, cashback_amount=cashback)

    try:
        import main
        ls = getattr(main, "log_system", None)
        if ls:
            await ls.log_balance_change(
                user_id=user_id,
                amount=cashback,
                new_balance=new_balance,
                action="add",
                admin_id=None,
                details=f"Loyalty cashback ({pct}%) for order #{order_id}",
            )
    except Exception:
        pass

    if bot:
        lang = _get_user_lang(user_id)
        if lang == "fa":
            msg = (
                f"💎 <b>پاداش وفاداری خرید!</b>\n\n"
                f"🎁 مبلغ <b>{cashback:,} تومان</b> ({pct}٪ کش‌بک) به کیف پول شما اضافه شد.\n"
                f"💰 موجودی فعلی: <b>{new_balance:,} تومان</b>\n"
                f"<i>می‌توانید در خرید یا تمدید بعدی از آن استفاده کنید.</i>"
            )
        else:
            msg = (
                f"💎 <b>Loyalty Cashback Earned!</b>\n\n"
                f"🎁 <b>{cashback:,} Toman</b> ({pct}% cashback) has been added to your wallet.\n"
                f"💰 New Balance: <b>{new_balance:,} Toman</b>\n"
                f"<i>Use it toward your next purchase or renewal.</i>"
            )
        try:
            await bot.send_message(user_id, msg, parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.debug(f"Could not send cashback notification to {user_id}: {e}")

    return cashback


async def try_grant_optional_channel_reward(
    bot: Optional[Bot],
    user_id: int,
    is_joined: bool,
    notify_user: bool = True,
) -> bool:
    """Grant one-time optional-channel join reward when user joins the channel."""
    if not is_joined or not user_id:
        return False

    settings = get_conversion_settings()
    reward_cfg = settings.get("optional_channel_reward", {}) or {}
    if not reward_cfg.get("enabled"):
        return False

    fj = configs_pool.get("force_join_settings", {}) or {}
    opt = fj.get("optional_channel", {}) or {}
    if not (opt.get("enabled") and opt.get("url")):
        return False

    uid = str(user_id)
    user = users.get(uid)
    if not isinstance(user, dict):
        return False
    if user.get("optional_channel_reward_granted"):
        return False

    reward_type = str(reward_cfg.get("reward_type") or "balance")
    lang = user.get("lang", "fa")

    if reward_type == "discount":
        pct = max(1, min(80, int(reward_cfg.get("discount_percent") or 10)))
        hrs = max(1, min(720, int(reward_cfg.get("valid_hours") or 48)))
        grant_personal_flash_offer(user_id, pct, hrs, reason="channel_reward")
        reward_desc_fa = f"<b>{pct}٪ تخفیف اختصاصی</b> (معتبر تا {hrs} ساعت)"
        reward_desc_en = f"a <b>{pct}% personal discount</b> (valid for {hrs}h)"
    else:
        amt = max(1000, int(reward_cfg.get("amount_toman") or 10000))
        from user_manager import add_balance

        new_bal = add_balance(user_id, amt)
        reward_desc_fa = f"<b>{amt:,} تومان اعتبار هدیه</b> به کیف پول شما (موجودی: {new_bal:,} تومان)"
        reward_desc_en = f"<b>{amt:,} Toman wallet credit</b> (Balance: {new_bal:,} Toman)"

    user["optional_channel_reward_granted"] = True
    user["optional_channel_reward_at"] = now_tehran_iso()
    user["updated_at"] = now_tehran_iso()
    schedule_file_save("users", delay=0.5)

    if notify_user and bot:
        if lang == "fa":
            text = (
                f"🎉 <b>هدیه عضویت در کانال فعال شد!</b>\n\n"
                f"ممنون از همراهی شما 🙏\n"
                f"🎁 {reward_desc_fa} برای شما ثبت شد."
            )
            btn_buy = "🛒 خرید سرویس با هدیه"
        else:
            text = (
                f"🎉 <b>Channel Join Reward Unlocked!</b>\n\n"
                f"Thanks for joining our channel 🙏\n"
                f"🎁 You received {reward_desc_en}."
            )
            btn_buy = "🛒 Buy Service Now"
        try:
            await bot.send_message(
                user_id,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[
                        InlineKeyboardButton(
                            text=btn_buy,
                            callback_data="buy_service",
                            style="success",
                        )
                    ]]
                ),
            )
        except Exception as e:
            logger.debug(f"Could not notify optional channel reward to {user_id}: {e}")

    return True


def record_service_expiry_event(order_id: int, is_test: bool = False) -> None:
    """Record exact expiry/exhaustion timestamp from AlertSystem for follow-ups & Win-Back."""
    state = load_conversion_state()
    oid_str = str(order_id)
    bucket = "trial_expired_at" if is_test else "service_expired_at"
    if oid_str not in state[bucket]:
        state[bucket][oid_str] = now_tehran_iso()
        save_conversion_state()


def record_package_view(
    user_id: int,
    category_id: int,
    package_id: int,
    is_extend: bool = False,
) -> None:
    """Record the latest viewed package on the user profile for pre-invoice recovery."""
    if is_extend or not user_id:
        return
    uid = str(user_id)
    user = users.get(uid)
    if not isinstance(user, dict):
        return
    user["last_viewed_package"] = {
        "category_id": int(category_id),
        "package_id": int(package_id),
        "viewed_at": now_tehran_iso(),
    }
    schedule_file_save("users", delay=2.0)


def record_order_conversion_attribution(user_id: int, order_id: int) -> None:
    """Attribute an approved paid order to abandoned-cart recovery, trial conversion, or win-back."""
    state = load_conversion_state()
    oid_str = str(order_id)
    uid_str = str(user_id)
    changed = False

    if (
        oid_str in state["abandoned_r1_sent"]
        or oid_str in state["abandoned_r2_sent"]
        or orders.get(oid_str, {}).get("source_shortage_order_id")
    ):
        src_oid = str(orders.get(oid_str, {}).get("source_shortage_order_id") or oid_str)
        if src_oid in state["abandoned_r1_sent"] or src_oid in state["abandoned_r2_sent"] or oid_str in state["abandoned_r1_sent"] or oid_str in state["abandoned_r2_sent"]:
            if order_id not in state["stats"]["recovered_orders"]:
                state["stats"]["recovered_orders"].append(order_id)
                changed = True

    has_trial = (uid_str in USER_TEST_USAGE) or any(
        isinstance(o, dict) and o.get("user_id") == user_id and _is_test_order_obj(o)
        for o in orders.values()
    )
    if has_trial and user_id not in state["stats"]["trial_converted_users"]:
        state["stats"]["trial_converted_users"].append(user_id)
        changed = True

    order = orders.get(oid_str)
    if isinstance(order, dict) and (order.get("is_extend") or order.get("parent_order_id")):
        parent_str = str(order.get("parent_order_id"))
        if parent_str in state["service_expired_at"]:
            if order_id not in state["stats"]["winback_orders"]:
                state["stats"]["winback_orders"].append(order_id)
                changed = True

    if changed:
        save_conversion_state()


async def finalize_conversion_on_order_approved(
    bot: Optional[Bot],
    user_id: int,
    order_id: int,
    paid_price: Optional[int] = None,
) -> None:
    """Unified post-approval conversion hook (idempotent across card, SMS, balance & manual)."""
    order = orders.get(str(order_id))
    if not isinstance(order, dict):
        return
    if _is_test_order_obj(order) or str(order.get("type", "")).lower() == "balance_charge":
        return

    effective_price = int(
        (paid_price if paid_price is not None else order.get("price")) or 0
    )

    if not order.get("purchase_recorded"):
        try:
            from user_manager import record_purchase

            record_purchase(user_id, effective_price)
            update_order(order_id, purchase_recorded=True)
        except Exception as e:
            logger.warning(f"record_purchase hook warning for #{order_id}: {e}")

    try:
        consume_personal_offer(user_id, order)
    except Exception as e:
        logger.warning(f"consume_personal_offer warning for #{order_id}: {e}")

    try:
        await apply_loyalty_cashback(bot, user_id, order_id, effective_price)
    except Exception as e:
        logger.warning(f"apply_loyalty_cashback warning for #{order_id}: {e}")

    try:
        record_order_conversion_attribution(user_id, order_id)
    except Exception as e:
        logger.warning(f"conversion attribution warning for #{order_id}: {e}")


# ==============================================================================
# Package Popularity, Funnel Analytics & Broadcast Segmentation
# ==============================================================================


def get_category_auto_popular_package_id(category_id: int) -> Optional[int]:
    """Return most-purchased active package_id in `category_id` (requires >= 3 orders)."""
    settings = get_conversion_settings()
    if not settings.get("auto_popular_badge", True):
        return None

    now_mono = time.monotonic()
    cached = _popular_cache.get(category_id)
    if cached and (now_mono - cached[0]) < _POPULAR_CACHE_TTL:
        return cached[1]

    counts: Dict[int, int] = {}
    for o in orders.values():
        if not isinstance(o, dict) or not _is_paid_vpn_order_obj(o):
            continue
        if o.get("category_id") != category_id:
            continue
        pid = o.get("package_id")
        if pid is None:
            continue
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            continue
        counts[pid_int] = counts.get(pid_int, 0) + 1

    active_pids = set()
    for cat in READY_PACKAGES.get("categories", []):
        if cat.get("id") == category_id:
            active_pids = {
                int(p["id"])
                for p in cat.get("packages", [])
                if p.get("is_active", True) and p.get("id") is not None
            }
            break

    min_orders = max(1, int(settings.get("auto_popular_min_orders") or 3))
    best_pid: Optional[int] = None
    best_cnt = 0
    for pid, cnt in counts.items():
        if pid in active_pids and cnt >= min_orders and cnt > best_cnt:
            best_pid = pid
            best_cnt = cnt

    _popular_cache[category_id] = (now_mono, best_pid)
    return best_pid


def compute_conversion_funnel_stats(days: Optional[int] = None) -> Dict[str, Any]:
    """Compute funnel metrics for last `days` (7, 30) or all-time (None)."""
    now = now_tehran()
    cutoff = (now - timedelta(days=days)) if days else None

    def _in_window(dt: Optional[datetime]) -> bool:
        if cutoff is None:
            return True
        if dt is None:
            return False
        return dt >= cutoff

    cohort_user_ids = set()
    for uid_str, u in users.items():
        if not isinstance(u, dict):
            continue
        try:
            uid_int = int(uid_str)
        except (TypeError, ValueError):
            continue
        u_dt = parse_tehran_datetime(u.get("created_at") or u.get("join_date"))
        if _in_window(u_dt):
            cohort_user_ids.add(uid_int)

    trial_users_set = set()
    paid_users_orders: Dict[int, int] = {}
    paid_orders_count = 0
    total_revenue = 0
    abandoned_ids = set()

    for oid_str, o in orders.items():
        if not isinstance(o, dict) or "order_id" not in o:
            continue
        uid = o.get("user_id")
        if not uid:
            continue
        odt = _parse_order_dt(o, prefer_approved=True)
        if not _in_window(odt):
            continue

        if _is_test_order_obj(o) and o.get("status") == "approved":
            trial_users_set.add(uid)
            continue

        o_type = str(o.get("type", "")).lower()
        if o_type == "balance_charge":
            continue

        if o.get("status") == "approved":
            paid_orders_count += 1
            total_revenue += int(o.get("price") or 0)
            paid_users_orders[uid] = paid_users_orders.get(uid, 0) + 1
        elif o.get("status") in ("awaiting_payment", "cancelled"):
            abandoned_ids.add(str(o.get("order_id")))

    state = load_conversion_state()
    r_sent_ids = set(state.get("abandoned_r1_sent", {}).keys()) | set(
        state.get("abandoned_r2_sent", {}).keys()
    )
    if cutoff is None:
        abandoned_tracked = len(r_sent_ids) if r_sent_ids else len(abandoned_ids)
        recovered_count = len(state.get("stats", {}).get("recovered_orders", []))
    else:
        abandoned_tracked = 0
        for oid_s in r_sent_ids:
            ts = state["abandoned_r1_sent"].get(oid_s) or state["abandoned_r2_sent"].get(oid_s)
            dt = parse_tehran_datetime(ts)
            if _in_window(dt):
                abandoned_tracked += 1
        recovered_count = 0
        for rec_oid in state.get("stats", {}).get("recovered_orders", []):
            o_rec = orders.get(str(rec_oid))
            if o_rec and _in_window(_parse_order_dt(o_rec, prefer_approved=True)):
                recovered_count += 1

    total_users = len(cohort_user_ids)
    trial_users = len(trial_users_set)
    paid_users = len(paid_users_orders)
    repeat_users = sum(1 for c in paid_users_orders.values() if c >= 2)

    all_trial_users_ever = {
        int(k) for k in USER_TEST_USAGE.keys() if str(k).isdigit()
    } | {
        o.get("user_id")
        for o in orders.values()
        if isinstance(o, dict) and _is_test_order_obj(o) and o.get("status") == "approved"
    }
    trial_scope = trial_users_set if cutoff is not None else all_trial_users_ever
    trial_count = len(trial_scope)
    cohort_paid_users = (
        len(cohort_user_ids & set(paid_users_orders.keys()))
        if cutoff is not None
        else paid_users
    )
    trial_to_paid_users = len(trial_scope & set(paid_users_orders.keys()))

    trial_rate = min(100.0, trial_count / total_users * 100.0) if total_users > 0 else 0.0
    overall_conv = min(100.0, cohort_paid_users / total_users * 100.0) if total_users > 0 else 0.0
    trial_to_paid_rate = (
        min(100.0, trial_to_paid_users / trial_count * 100.0) if trial_count > 0 else 0.0
    )
    repeat_rate = min(100.0, repeat_users / paid_users * 100.0) if paid_users > 0 else 0.0
    recovery_rate = (
        min(100.0, recovered_count / abandoned_tracked * 100.0) if abandoned_tracked > 0 else 0.0
    )
    aov = int(total_revenue / paid_orders_count) if paid_orders_count > 0 else 0

    return {
        "days": days,
        "total_users": total_users,
        "trial_users": trial_count,
        "paid_users": paid_users,
        "active_paying_users": paid_users,
        "cohort_paid_users": cohort_paid_users,
        "repeat_users": repeat_users,
        "trial_to_paid_users": trial_to_paid_users,
        "trial_rate": trial_rate,
        "overall_conversion_rate": overall_conv,
        "trial_to_paid_rate": trial_to_paid_rate,
        "repeat_rate": repeat_rate,
        "abandoned_count": abandoned_tracked,
        "recovered_count": recovered_count,
        "recovery_rate": recovery_rate,
        "paid_orders_count": paid_orders_count,
        "total_revenue": total_revenue,
        "aov": aov,
    }


def _is_order_still_active_by_dates(order: dict, now: datetime) -> bool:
    """Fast local heuristic for whether a paid VPN order is unexpired."""
    if order.get("status") != "approved":
        return False
    oid_str = str(order.get("order_id"))
    state = load_conversion_state()
    if oid_str in state.get("service_expired_at", {}):
        return False

    exp_str = (
        order.get("expire_date")
        or order.get("expiry_date")
        or order.get("expiry_time")
        or ""
    )
    if exp_str:
        exp_dt = parse_tehran_datetime(exp_str)
        if exp_dt is not None:
            return exp_dt > now

    days = int(order.get("days") or 0)
    if days == 0:
        return True
    base_dt = _parse_order_dt(order, prefer_approved=True)
    if base_dt is None:
        return True
    return (base_dt + timedelta(days=days)) > now


def get_segment_user_ids(segment: str = "all") -> List[int]:
    """Return deduplicated recipient user IDs matching `segment`."""
    now = now_tehran()
    base_ids: List[int] = []
    for stored_id, user_data in users.items():
        try:
            uid = int(stored_id)
        except (TypeError, ValueError):
            continue
        if uid <= 0 or uid in BLACKLIST or str(uid) in BLACKLIST:
            continue
        if isinstance(user_data, dict):
            if user_data.get("is_active") is False:
                continue
            if user_data.get("registration_status") in ("cancelled", "rejected"):
                continue
        base_ids.append(uid)

    base_ids = list(dict.fromkeys(base_ids))
    if segment == "all":
        return base_ids

    paid_users_set = set()
    active_paid_users_set = set()
    trial_users_set = {
        int(k) for k, v in USER_TEST_USAGE.items()
        if str(k).isdigit() and isinstance(v, dict) and int(v.get("count") or 0) > 0
    }

    for o in orders.values():
        if not isinstance(o, dict):
            continue
        uid = o.get("user_id")
        if not uid:
            continue
        if _is_test_order_obj(o) and o.get("status") == "approved":
            trial_users_set.add(uid)
            continue
        if _is_paid_vpn_order_obj(o):
            paid_users_set.add(uid)
            if _is_order_still_active_by_dates(o, now):
                active_paid_users_set.add(uid)

    for uid_str, u in users.items():
        if isinstance(u, dict) and int(u.get("total_purchases") or 0) > 0:
            try:
                paid_users_set.add(int(uid_str))
            except (TypeError, ValueError):
                pass

    if segment == "leads":
        return [uid for uid in base_ids if uid not in paid_users_set]
    if segment == "trial_no_buy":
        return [uid for uid in base_ids if uid in trial_users_set and uid not in paid_users_set]
    if segment == "active_buyers":
        return [uid for uid in base_ids if uid in active_paid_users_set]
    if segment == "churned":
        return [
            uid
            for uid in base_ids
            if uid in paid_users_set and uid not in active_paid_users_set
        ]
    if segment == "has_balance":
        return [
            uid
            for uid in base_ids
            if int((users.get(str(uid)) or {}).get("balance") or 0) > 0
        ]
    return base_ids


# ==============================================================================
# Safe Telegram Send Helper
# ==============================================================================


async def _safe_send_nudge(
    bot: Bot,
    user_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> bool:
    try:
        await bot.send_message(
            user_id,
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
        return True
    except TelegramForbiddenError:
        logger.debug(f"[conversion] User {user_id} blocked the bot; skipping nudge")
        return False
    except TelegramBadRequest as e:
        logger.debug(f"[conversion] TelegramBadRequest sending nudge to {user_id}: {e}")
        return False
    except Exception as e:
        logger.warning(f"[conversion] Failed sending nudge to {user_id}: {e}")
        return False


def _is_shop_currently_open() -> bool:
    try:
        from routers.admin_shop import is_shop_open
        return bool(is_shop_open())
    except Exception:
        return True


def _pick_starter_package() -> Optional[Tuple[dict, dict]]:
    """Pick a good active starter package (smallest non-zero priced package) for trial CTA."""
    candidates: List[Tuple[int, dict, dict]] = []
    for cat in READY_PACKAGES.get("categories", []):
        if not cat.get("is_active", True):
            continue
        for pkg in cat.get("packages", []):
            if not pkg.get("is_active", True):
                continue
            price = int(pkg.get("price") or 0)
            if price > 0:
                candidates.append((price, cat, pkg))
    if not candidates:
        return None
    _, cat, pkg = min(candidates, key=lambda x: x[0])
    return cat, pkg


# ==============================================================================
# Automated Funnel Workers
# ==============================================================================


async def _process_trial_conversions(
    bot: Bot,
    settings: dict,
    state: dict,
    sent_users: Optional[set] = None,
) -> bool:
    """Phase 2: Check trial usage after delay & follow up expired trials (1 nudge/user)."""
    changed = False
    now = now_tehran()
    if is_in_quiet_hours(now):
        return False

    # 1. Expired/exhausted trials FIRST (so an already-expired trial won't receive active check-in)
    exp_cfg = settings.get("trial_expired_followup", {}) or {}
    if exp_cfg.get("enabled", True):
        delay_h = max(1, int(exp_cfg.get("delay_hours") or 6))
        offer_enabled = bool(exp_cfg.get("offer_enabled", False))
        offer_pct = int(exp_cfg.get("offer_discount_percent") or 10)
        offer_hrs = int(exp_cfg.get("offer_valid_hours") or 12)
        starter = _pick_starter_package()

        exp_by_uid: Dict[int, List[Tuple[datetime, int, str, dict]]] = {}
        for oid_str, exp_iso in list(state.get("trial_expired_at", {}).items()):
            if oid_str in state["trial_expired_followup_sent"]:
                continue
            order = orders.get(oid_str)
            if not isinstance(order, dict):
                state["trial_expired_followup_sent"][oid_str] = now.isoformat()
                changed = True
                continue
            uid = order.get("user_id")
            if not uid or not _is_user_eligible_for_nudge(uid):
                continue
            if _user_has_paid_purchase(uid):
                state["trial_expired_followup_sent"][oid_str] = now.isoformat()
                state["trial_checkin_sent"].setdefault(oid_str, "superseded_by_purchase")
                changed = True
                continue

            exp_dt = parse_tehran_datetime(exp_iso)
            if exp_dt is None:
                continue
            elapsed_h = (now - exp_dt).total_seconds() / 3600.0
            if elapsed_h < delay_h or elapsed_h > 96:
                continue

            # Never let checkin fire later for an already-expired trial
            if oid_str not in state["trial_checkin_sent"]:
                state["trial_checkin_sent"][oid_str] = "superseded_by_expiry"
                changed = True
            try:
                oid_int = int(order.get("order_id") or oid_str)
            except (TypeError, ValueError):
                oid_int = 0
            exp_by_uid.setdefault(uid, []).append((exp_dt, oid_int, oid_str, order))

        for uid, cands in exp_by_uid.items():
            if sent_users is not None and uid in sent_users:
                continue
            cands.sort(key=lambda item: (item[0], item[1]), reverse=True)
            _, _, best_oid_str, _ = cands[0]
            for _, _, old_oid_str, _ in cands[1:]:
                state["trial_expired_followup_sent"][old_oid_str] = "superseded"
                changed = True

            lang = _get_user_lang(uid)
            offer_line = ""
            if offer_enabled and offer_pct > 0:
                offer = grant_personal_flash_offer(uid, offer_pct, offer_hrs, reason="trial_convert")
                if offer:
                    actual_pct = int(offer.get("discount_percent") or offer_pct)
                    rem_txt = _format_remaining_short(offer.get("expires_at"), lang=lang) or (f"{offer_hrs} ساعت" if lang == "fa" else f"{offer_hrs}h")
                    if lang == "fa":
                        offer_line = f"\n🎁 <b>{actual_pct}٪ تخفیف اختصاصی</b> برای اولین خریدت فعال شد (معتبر تا {rem_txt})."
                    else:
                        offer_line = f"\n🎁 <b>{actual_pct}% personal discount</b> unlocked for your first plan (valid {rem_txt})."

            rows = [
                [InlineKeyboardButton(
                    text="🛒 مشاهده بسته‌ها و خرید فوری" if lang == "fa" else "🛒 View Plans & Buy Now",
                    callback_data="buy_service",
                    style="success",
                )]
            ]
            if starter:
                s_cat, s_pkg = starter
                s_price = int(s_pkg.get("price") or 0)
                s_vol = s_pkg.get("volume") or 0
                vol_lbl = ("نامحدود" if s_vol == 0 else f"{s_vol} گیگ") if lang == "fa" else ("Unlimited" if s_vol == 0 else f"{s_vol} GB")
                rows.append([
                    InlineKeyboardButton(
                        text=(f"⚡ شروع سریع: {vol_lbl} ({s_price:,} ت)" if lang == "fa" else f"⚡ Quick Start: {vol_lbl} ({s_price:,} T)"),
                        callback_data=f"buy_package_{s_cat['id']}_{s_pkg['id']}",
                        style="primary",
                    )
                ])

            if lang == "fa":
                text = (
                    f"⏳ <b>تست رایگان شما به پایان رسید!</b>\n\n"
                    f"اگر دنبال اینترنت پرسرعت و پایدار برای استفاده روزانه هستی، می‌تونی همین الان اشتراک اصلی رو تو کمتر از ۱ دقیقه فعال کنی.{offer_line}"
                )
            else:
                text = (
                    f"⏳ <b>Your free trial has ended!</b>\n\n"
                    f"Ready for fast, uninterrupted internet? Activate your full plan in under a minute.{offer_line}"
                )

            sent_ok = await _safe_send_nudge(bot, uid, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
            state["trial_expired_followup_sent"][best_oid_str] = now.isoformat()
            changed = True
            if sent_ok and sent_users is not None:
                sent_users.add(uid)

    # 2. Active trial usage check-in (1 newest active trial per user)
    checkin_cfg = settings.get("trial_checkin", {}) or {}
    if checkin_cfg.get("enabled", True):
        delay_min = max(15, int(checkin_cfg.get("delay_minutes") or 150))
        min_used_mb = max(1, int(checkin_cfg.get("min_used_mb") or 20))
        offer_enabled = bool(checkin_cfg.get("offer_enabled", False))
        offer_pct = int(checkin_cfg.get("offer_discount_percent") or 10)
        offer_hrs = int(checkin_cfg.get("offer_valid_hours") or 6)

        from config import is_senai_panel_enabled
        from services.panel_api import xui_get_client_traffic
        from services.wg_panel_api import wg_get_peer_info_status, wg_is_enabled
        from services.wg_panel_service import (
            get_order_wg_config_file,
            get_order_wg_peer_name,
            is_wg_panel_order,
        )

        active_by_uid: Dict[int, List[Tuple[datetime, int, str, dict]]] = {}
        for oid_str, order in list(orders.items()):
            if not isinstance(order, dict) or not _is_test_order_obj(order):
                continue
            if order.get("status") != "approved":
                continue
            if oid_str in state["trial_checkin_sent"]:
                continue

            uid = order.get("user_id")
            if not uid or not _is_user_eligible_for_nudge(uid):
                continue
            if _user_has_paid_purchase(uid):
                state["trial_checkin_sent"][oid_str] = now.isoformat()
                changed = True
                continue
            if oid_str in state.get("trial_expired_at", {}):
                state["trial_checkin_sent"][oid_str] = "superseded_by_expiry"
                changed = True
                continue

            created_dt = _parse_order_dt(order, prefer_approved=True)
            if created_dt is None:
                continue
            elapsed_min = (now - created_dt).total_seconds() / 60.0
            if elapsed_min < delay_min or elapsed_min > 72 * 60:
                continue

            try:
                oid_int = int(order.get("order_id") or oid_str)
            except (TypeError, ValueError):
                oid_int = 0
            active_by_uid.setdefault(uid, []).append((created_dt, oid_int, oid_str, order))

        for uid, cands in active_by_uid.items():
            if sent_users is not None and uid in sent_users:
                continue
            cands.sort(key=lambda item: (item[0], item[1]), reverse=True)
            _, oid_int, oid_str, order = cands[0]
            for _, _, old_oid_str, _ in cands[1:]:
                state["trial_checkin_sent"][old_oid_str] = "superseded"
                changed = True

            is_wg_trial = is_wg_panel_order(order)
            email = order.get("email") or ""
            used_mb: Optional[float] = None
            if is_wg_trial:
                if wg_is_enabled():
                    peer_name = get_order_wg_peer_name(order)
                    cfg_file = get_order_wg_config_file(order)
                    if peer_name:
                        try:
                            wg_st, peer_info, _ = await wg_get_peer_info_status(peer_name, cfg_file)
                            if wg_st == "ok" and isinstance(peer_info, dict):
                                used_mb = max(0, int(peer_info.get("used") or 0)) / (1024 * 1024)
                        except Exception as e:
                            logger.debug(f"[trial_checkin] WG traffic check failed for #{oid_str}: {e}")
            elif email and is_senai_panel_enabled():
                try:
                    traffic = await xui_get_client_traffic(email)
                    if isinstance(traffic, dict):
                        up_b = int(traffic.get("up") or 0)
                        down_b = int(traffic.get("down") or 0)
                        used_mb = (up_b + down_b) / (1024 * 1024)
                except Exception as e:
                    logger.debug(f"[trial_checkin] traffic check failed for #{oid_str}: {e}")

            lang = _get_user_lang(uid)

            if used_mb is not None and used_mb < min_used_mb:
                if is_wg_trial:
                    if lang == "fa":
                        text = (
                            f"👋 <b>سلام! تونستی فایل وایرگارد تست #{oid_int} رو وصل کنی؟</b>\n\n"
                            f"متوجه شدم هنوز مصرف قابل‌توجهی روی تستت ثبت نشده.\n"
                            f"کافیه فایل یا QR کد کانفیگ رو داخل برنامه WireGuard ایمپورت کنی یا از پشتیبانی هوشمند کمک بگیری 👇"
                        )
                        kb = InlineKeyboardMarkup(
                            inline_keyboard=[
                                [InlineKeyboardButton(text="📥 مشاهده فایل و QR کانفیگ", callback_data=f"view_config_{oid_int}", style="primary")],
                                [
                                    InlineKeyboardButton(text="🤖 پشتیبانی هوشمند", callback_data="ai_chat", style="primary"),
                                    InlineKeyboardButton(text="🛒 خرید اشتراک اصلی", callback_data="buy_service", style="success"),
                                ],
                            ]
                        )
                    else:
                        text = (
                            f"👋 <b>Hi! Were you able to connect WireGuard trial #{oid_int}?</b>\n\n"
                            f"We noticed almost no traffic yet on your trial.\n"
                            f"Import the config/QR inside WireGuard app or ask Smart Support below 👇"
                        )
                        kb = InlineKeyboardMarkup(
                            inline_keyboard=[
                                [InlineKeyboardButton(text="📥 View Config / QR", callback_data=f"view_config_{oid_int}", style="primary")],
                                [
                                    InlineKeyboardButton(text="🤖 Smart Support", callback_data="ai_chat", style="primary"),
                                    InlineKeyboardButton(text="🛒 Buy Full Plan", callback_data="buy_service", style="success"),
                                ],
                            ]
                        )
                elif lang == "fa":
                    text = (
                        f"👋 <b>سلام! تونستی به سرویس تستت وصل بشی؟</b>\n\n"
                        f"متوجه شدم هنوز مصرف قابل‌توجهی روی تست #{oid_int} ثبت نشده.\n"
                        f"اگر تو نصب برنامه یا اتصال سوالی داری، از دکمه‌های راهنمای زیر استفاده کن یا با پشتیبانی هوشمند بپرس تا همین الان وصلت کنیم 👇"
                    )
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(text="📱 راهنمای اندروید", callback_data=f"platform_android_{oid_int}_0"),
                                InlineKeyboardButton(text="🍏 راهنمای آیفون", callback_data=f"platform_ios_{oid_int}_0"),
                            ],
                            [
                                InlineKeyboardButton(text="💻 راهنمای ویندوز", callback_data=f"platform_windows_{oid_int}_0"),
                                InlineKeyboardButton(text="🤖 پشتیبانی هوشمند", callback_data="ai_chat", style="primary"),
                            ],
                            [
                                InlineKeyboardButton(text="🛒 خرید اشتراک اصلی", callback_data="buy_service", style="success"),
                            ],
                        ]
                    )
                else:
                    text = (
                        f"👋 <b>Hi! Were you able to connect to your trial?</b>\n\n"
                        f"We noticed almost no traffic yet on trial #{oid_int}.\n"
                        f"Need help setting up? Pick your device guide below or ask Smart Support 👇"
                    )
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(text="📱 Android Guide", callback_data=f"platform_android_{oid_int}_0"),
                                InlineKeyboardButton(text="🍏 iPhone Guide", callback_data=f"platform_ios_{oid_int}_0"),
                            ],
                            [
                                InlineKeyboardButton(text="💻 Windows Guide", callback_data=f"platform_windows_{oid_int}_0"),
                                InlineKeyboardButton(text="🤖 Smart Support", callback_data="ai_chat", style="primary"),
                            ],
                            [
                                InlineKeyboardButton(text="🛒 Buy Full Plan", callback_data="buy_service", style="success"),
                            ],
                        ]
                    )
            else:
                offer_line = ""
                if offer_enabled and offer_pct > 0:
                    offer = grant_personal_flash_offer(uid, offer_pct, offer_hrs, reason="trial_convert")
                    if offer:
                        actual_pct = int(offer.get("discount_percent") or offer_pct)
                        rem_txt = _format_remaining_short(offer.get("expires_at"), lang=lang)
                        if lang == "fa":
                            win_txt = rem_txt or f"{offer_hrs} ساعت آینده"
                            offer_line = f"\n\n🎁 <b>هدیه ویژه شما:</b> اگر تا <b>{win_txt}</b> اشتراک بگیری، <b>{actual_pct}٪ تخفیف خودکار</b> روی حسابت فعاله!"
                        else:
                            win_txt = rem_txt or f"{offer_hrs} hours"
                            offer_line = f"\n\n🎁 <b>Special Gift:</b> Get <b>{actual_pct}% OFF</b> automatically if you upgrade within <b>{win_txt}</b>!"

                if lang == "fa":
                    text = (
                        f"🚀 <b>سرعت و کیفیت سرویس تست چطور بود؟</b>\n\n"
                        f"اگر از اتصال تست راضی بودی، می‌تونی همین الان اشتراک کاملت رو با <b>تحویل فوری و خودکار</b> فعال کنی تا بدون قطع‌شدن ادامه بدی.{offer_line}"
                    )
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [InlineKeyboardButton(text="🚀 عالی بود! خرید اشتراک", callback_data="buy_service", style="success")],
                            [
                                InlineKeyboardButton(text="✨ پیشنهاد بسته مناسب من", callback_data="ai_purchase_advisor_start", style="primary"),
                                InlineKeyboardButton(text="🛠 مشکل داشتم", callback_data="support_create_ticket"),
                            ],
                        ]
                    )
                else:
                    text = (
                        f"🚀 <b>How was your free trial speed & stability?</b>\n\n"
                        f"If everything ran smoothly, upgrade to a full plan with <b>instant automatic delivery</b> right now.{offer_line}"
                    )
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [InlineKeyboardButton(text="🚀 Loved it! Buy Plan", callback_data="buy_service", style="success")],
                            [
                                InlineKeyboardButton(text="✨ Smart Plan Advisor", callback_data="ai_purchase_advisor_start", style="primary"),
                                InlineKeyboardButton(text="🛠 Had an issue", callback_data="support_create_ticket"),
                            ],
                        ]
                    )

            sent_ok = await _safe_send_nudge(bot, uid, text, reply_markup=kb)
            state["trial_checkin_sent"][oid_str] = now.isoformat()
            changed = True
            if sent_ok and sent_users is not None:
                sent_users.add(uid)

    return changed


async def _process_abandoned_orders(
    bot: Bot,
    settings: dict,
    state: dict,
    sent_users: Optional[set] = None,
) -> bool:
    """Phase 3: Recover abandoned/timed-out orders (max 1 reminder per user per cycle)."""
    changed = False
    now = now_tehran()
    cfg = settings.get("abandoned_cart", {}) or {}
    if not cfg.get("enabled", True):
        return False

    r1_min = max(5, int(cfg.get("first_reminder_minutes") or 15))
    r2_hours = max(1, int(cfg.get("second_reminder_hours") or 6))
    rescue_enabled = bool(cfg.get("rescue_offer_enabled", False))
    rescue_pct = int(cfg.get("rescue_discount_percent") or 5)
    rescue_hrs = int(cfg.get("rescue_valid_hours") or 3)

    sms_enabled = False
    sms_window_min = 30
    try:
        import main
        sms_mgr = getattr(main, "sms_payment_manager", None)
        if sms_mgr and sms_mgr.is_enabled():
            sms_enabled = True
            sms_window_min = int(sms_mgr.get_window_minutes() or 30)
    except Exception:
        pass

    r1_by_uid: Dict[int, List[Tuple[datetime, int, str, dict, float]]] = {}
    r2_by_uid: Dict[int, List[Tuple[datetime, int, str, dict]]] = {}

    for oid_str, order in list(orders.items()):
        if not isinstance(order, dict) or _is_test_order_obj(order):
            continue
        status = order.get("status")
        is_timed_out = status == "cancelled" and order.get("cancelled_reason") == "timeout_expired"
        if status != "awaiting_payment" and not is_timed_out:
            continue
        o_type = str(order.get("type", "")).lower()
        if o_type == "test":
            continue
        if o_type == "balance_charge" and not order.get("is_shortage_topup"):
            continue

        uid = order.get("user_id")
        if not uid or not _is_user_eligible_for_nudge(uid):
            continue

        created_dt = _parse_order_dt(order, prefer_approved=False)
        if created_dt is None:
            continue

        if _user_has_approved_order_after(uid, created_dt):
            state["abandoned_r1_sent"].setdefault(oid_str, now.isoformat())
            state["abandoned_r2_sent"].setdefault(oid_str, now.isoformat())
            changed = True
            continue

        elapsed_min = (now - created_dt).total_seconds() / 60.0
        elapsed_h = elapsed_min / 60.0
        if elapsed_h > 48:
            continue

        try:
            oid_int = int(order.get("order_id") or oid_str)
        except (TypeError, ValueError):
            oid_int = 0

        if status == "awaiting_payment" and not is_invoice_expired(order, now=now):
            if oid_str not in state["abandoned_r1_sent"] and elapsed_min >= r1_min:
                r1_by_uid.setdefault(uid, []).append((created_dt, oid_int, oid_str, order, elapsed_min))
                continue

        if oid_str not in state["abandoned_r2_sent"] and elapsed_h >= r2_hours and not is_in_quiet_hours(now):
            r2_by_uid.setdefault(uid, []).append((created_dt, oid_int, oid_str, order))

    # Reminder 1 (shortly after invoice creation — exempt from quiet hours, 1 per user)
    for uid, cands in r1_by_uid.items():
        cands.sort(key=lambda item: (item[0], item[1]), reverse=True)
        _, oid_int, oid_str, order, elapsed_min = cands[0]
        for _, _, old_oid_str, _, _ in cands[1:]:
            state["abandoned_r1_sent"][old_oid_str] = "superseded"
            changed = True
        if sent_users is not None and uid in sent_users:
            continue

        lang = _get_user_lang(uid)
        price = int(order.get("payable_amount") or order.get("price") or order.get("amount") or 0)
        is_shortage_topup = bool(order.get("is_shortage_topup"))
        rem_sms_min = max(0, int(sms_window_min - elapsed_min))

        if lang == "fa":
            sms_note = (
                f"\n⏳ <i>مهلت رزرو مبلغ منحصربه‌فرد شما حدود {rem_sms_min} دقیقه دیگر باقی مانده است.</i>"
                if (sms_enabled and rem_sms_min > 0)
                else ""
            )
            shortage_note = (
                "\n⚡ <i>این سفارش برای پرداخت کسری موجودی و فعال‌سازی خودکار بسته است.</i>"
                if is_shortage_topup
                else ""
            )
            text = (
                f"🛒 <b>سفارش #{oid_int} هنوز منتظر تکمیل پرداخت است!</b>\n\n"
                f"💳 مبلغ قابل پرداخت: <b>{price:,} تومان</b>{sms_note}{shortage_note}\n"
                f"اگر واریز را انجام داده‌اید کافیست رسید را بفرستید یا دکمه بررسی را بزنید:"
            )
            rows = [[
                InlineKeyboardButton(text="📸 ارسال رسید / ادامه پرداخت", callback_data=f"send_receipt_{oid_int}", style="success")
            ]]
            if sms_enabled:
                rows.append([InlineKeyboardButton(text="✅ پرداخت کردم بررسی کن", callback_data=f"verify_sms_pay_{oid_int}", style="primary")])
            rows.append([
                InlineKeyboardButton(text="🔄 تغییر بسته", callback_data="buy_service"),
                InlineKeyboardButton(text="💬 سوالی دارم", callback_data="ai_chat"),
            ])
        else:
            sms_note = (
                f"\n⏳ <i>Your unique payment reservation expires in ~{rem_sms_min} min.</i>"
                if (sms_enabled and rem_sms_min > 0)
                else ""
            )
            shortage_note = (
                "\n⚡ <i>This invoice tops up your balance shortage and activates your plan automatically.</i>"
                if is_shortage_topup
                else ""
            )
            text = (
                f"🛒 <b>Order #{oid_int} is still waiting for payment!</b>\n\n"
                f"💳 Amount due: <b>{price:,} Toman</b>{sms_note}{shortage_note}\n"
                f"If you already transferred, send your receipt or tap verify below:"
            )
            rows = [[
                InlineKeyboardButton(text="📸 Send Receipt / Continue", callback_data=f"send_receipt_{oid_int}", style="success")
            ]]
            if sms_enabled:
                rows.append([InlineKeyboardButton(text="✅ I Paid, Verify Now", callback_data=f"verify_sms_pay_{oid_int}", style="primary")])
            rows.append([
                InlineKeyboardButton(text="🔄 Change Package", callback_data="buy_service"),
                InlineKeyboardButton(text="💬 Ask Support", callback_data="ai_chat"),
            ])

        sent_ok = await _safe_send_nudge(bot, uid, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        state["abandoned_r1_sent"][oid_str] = now.isoformat()
        changed = True
        if sent_ok and sent_users is not None:
            sent_users.add(uid)

    # Reminder 2 (respects quiet hours, 1 per user)
    for uid, cands in r2_by_uid.items():
        if sent_users is not None and uid in sent_users:
            continue
        cands.sort(key=lambda item: (item[0], item[1]), reverse=True)
        _, oid_int, oid_str, order = cands[0]
        for _, _, old_oid_str, _ in cands[1:]:
            state["abandoned_r2_sent"][old_oid_str] = "superseded"
            changed = True

        lang = _get_user_lang(uid)
        offer_line = ""
        if rescue_enabled and rescue_pct > 0 and not _user_has_paid_purchase(uid):
            offer = grant_personal_flash_offer(uid, rescue_pct, rescue_hrs, reason="cart_rescue")
            if offer:
                actual_pct = int(offer.get("discount_percent") or rescue_pct)
                rem_txt = _format_remaining_short(offer.get("expires_at"), lang=lang) or (f"{rescue_hrs} ساعت" if lang == "fa" else f"{rescue_hrs} hours")
                if lang == "fa":
                    offer_line = f"\n\n🎁 <b>هدیه تکمیل خرید:</b> <b>{actual_pct}٪ تخفیف ویژه</b> به مدت {rem_txt} روی حسابت فعال شد!"
                else:
                    offer_line = f"\n\n🎁 <b>Checkout Bonus:</b> <b>{actual_pct}% OFF</b> activated on your account for {rem_txt}!"

        intent_obj = order.get("auto_purchase_intent") if isinstance(order.get("auto_purchase_intent"), dict) else {}
        cat_id = order.get("category_id") or intent_obj.get("category_id")
        pkg_id = order.get("package_id") or intent_obj.get("package_id")
        parent_oid = order.get("parent_order_id") or intent_obj.get("extend_order_id")
        if parent_oid and cat_id and pkg_id:
            cta_cb = f"quick_extend_same_{parent_oid}_{cat_id}_{pkg_id}"
        elif parent_oid:
            cta_cb = f"extend_service_{parent_oid}"
        elif cat_id and pkg_id:
            cta_cb = f"buy_package_{cat_id}_{pkg_id}"
        elif order.get("status") == "awaiting_payment":
            cta_cb = f"send_receipt_{oid_int}"
        else:
            cta_cb = "buy_service"

        if lang == "fa":
            text = (
                f"👋 <b>هنوز به سرویس نیاز داری؟</b>\n\n"
                f"سفارش #{oid_int} نیمه‌کاره مانده بود. هر زمان آماده بودی می‌تونی با یک کلیک ادامه بدی و فوری کانفیگت رو تحویل بگیری.{offer_line}"
            )
            rows = [
                [InlineKeyboardButton(text="⚡ ادامه و تکمیل خرید", callback_data=cta_cb, style="success")],
                [
                    InlineKeyboardButton(text="✨ پیشنهاد بسته ارزان‌تر", callback_data="ai_purchase_advisor_start", style="primary"),
                    InlineKeyboardButton(text="❌ لغو سفارش", callback_data=f"cancel_order_{oid_int}", style="danger"),
                ],
            ]
        else:
            text = (
                f"👋 <b>Still looking to get connected?</b>\n\n"
                f"Your order #{oid_int} wasn't completed yet. Tap below to resume and get instant delivery.{offer_line}"
            )
            rows = [
                [InlineKeyboardButton(text="⚡ Resume Checkout", callback_data=cta_cb, style="success")],
                [
                    InlineKeyboardButton(text="✨ Smart Advisor", callback_data="ai_purchase_advisor_start", style="primary"),
                    InlineKeyboardButton(text="❌ Cancel Order", callback_data=f"cancel_order_{oid_int}", style="danger"),
                ],
            ]

        sent_ok = await _safe_send_nudge(bot, uid, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        state["abandoned_r2_sent"][oid_str] = now.isoformat()
        changed = True
        if sent_ok and sent_users is not None:
            sent_users.add(uid)

    return changed


async def _process_viewed_package_nudges(
    bot: Bot,
    settings: dict,
    state: dict,
    sent_users: Optional[set] = None,
) -> bool:
    """Phase 3: Gentle nudge for users who inspected a package without issuing an invoice."""
    changed = False
    now = now_tehran()
    if is_in_quiet_hours(now):
        return False

    cfg = settings.get("viewed_package_nudge", {}) or {}
    if not cfg.get("enabled", True):
        return False

    delay_min = max(15, int(cfg.get("delay_minutes") or 120))
    cooldown_days = max(1, int(cfg.get("cooldown_days") or 7))

    from database import TEST_SERVICE_STATUS

    for uid_str, user in list(users.items()):
        if not isinstance(user, dict):
            continue
        viewed = user.get("last_viewed_package")
        if not isinstance(viewed, dict):
            continue
        try:
            uid = int(uid_str)
        except (TypeError, ValueError):
            continue

        if sent_users is not None and uid in sent_users:
            continue
        if not _is_user_eligible_for_nudge(uid):
            continue

        viewed_dt = parse_tehran_datetime(viewed.get("viewed_at"))
        if viewed_dt is None:
            continue
        elapsed_min = (now - viewed_dt).total_seconds() / 60.0
        if elapsed_min < delay_min or elapsed_min > 24 * 60:
            continue

        last_sent_dt = parse_tehran_datetime(state["viewed_nudge_sent"].get(uid_str))
        if last_sent_dt and (now - last_sent_dt).total_seconds() < cooldown_days * 86400:
            continue

        created_order_after = any(
            isinstance(o, dict)
            and o.get("user_id") == uid
            and not _is_test_order_obj(o)
            and (_parse_order_dt(o) or now) >= viewed_dt
            for o in orders.values()
        )
        if created_order_after:
            user.pop("last_viewed_package", None)
            schedule_file_save("users", delay=2.0)
            continue

        cat_id = viewed.get("category_id")
        pkg_id = viewed.get("package_id")
        if not cat_id or not pkg_id:
            continue

        lang = user.get("lang", "fa")
        can_take_test = False
        if TEST_SERVICE_STATUS.get("enabled", False) and not _user_has_paid_purchase(uid):
            used_cnt = int((USER_TEST_USAGE.get(uid_str) or {}).get("count") or 0)
            max_tests = int(TEST_SERVICE_STATUS.get("max_tests") or 1)
            can_take_test = used_cnt < max_tests

        if lang == "fa":
            text = (
                "👀 <b>برای انتخاب بسته نیاز به راهنمایی داری؟</b>\n\n"
                "دیدی داشتی بسته‌ها رو بررسی می‌کردی؛ اگر برای انتخاب سرعت، حجم یا دستگاهت مطمئن نیستی، می‌تونی برگردی به همون بسته یا از مشاور هوشمند کمک بگیری:"
            )
            rows = [
                [InlineKeyboardButton(text="📦 بازگشت به همون بسته", callback_data=f"buy_package_{cat_id}_{pkg_id}", style="success")],
                [InlineKeyboardButton(text="✨ مشاور هوشمند انتخاب بسته", callback_data="ai_purchase_advisor_start", style="primary")],
            ]
            if can_take_test:
                rows.append([InlineKeyboardButton(text="🎁 اول تست رایگان بگیرم", callback_data="get_test_service", style="primary")])
        else:
            text = (
                "👀 <b>Need a hand picking the right plan?</b>\n\n"
                "You checked a package earlier—jump right back to it or ask our Smart Advisor:"
            )
            rows = [
                [InlineKeyboardButton(text="📦 Return to Package", callback_data=f"buy_package_{cat_id}_{pkg_id}", style="success")],
                [InlineKeyboardButton(text="✨ Smart Plan Advisor", callback_data="ai_purchase_advisor_start", style="primary")],
            ]
            if can_take_test:
                rows.append([InlineKeyboardButton(text="🎁 Try Free Trial First", callback_data="get_test_service", style="primary")])

        sent_ok = await _safe_send_nudge(bot, uid, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        state["viewed_nudge_sent"][uid_str] = now.isoformat()
        user.pop("last_viewed_package", None)
        schedule_file_save("users", delay=2.0)
        changed = True
        if sent_ok and sent_users is not None:
            sent_users.add(uid)

    return changed


async def _process_winback_campaigns(
    bot: Bot,
    settings: dict,
    state: dict,
    sent_users: Optional[set] = None,
) -> bool:
    """Phase 3: Win-back reminders after paid service expiry (1 newest expired service/user)."""
    changed = False
    now = now_tehran()
    if is_in_quiet_hours(now):
        return False

    cfg = settings.get("winback", {}) or {}
    if not cfg.get("enabled", True):
        return False

    milestones = sorted(
        {max(1, int(d)) for d in (cfg.get("days_after_expiry") or [3, 7])}
    )
    offer_enabled = bool(cfg.get("offer_enabled", False))
    offer_pct = int(cfg.get("offer_discount_percent") or 10)
    offer_hrs = int(cfg.get("offer_valid_hours") or 24)

    winback_by_uid: Dict[int, List[Tuple[datetime, int, str, dict, int, str]]] = {}

    for oid_str, exp_iso in list(state.get("service_expired_at", {}).items()):
        order = orders.get(oid_str)
        if not isinstance(order, dict) or _is_test_order_obj(order):
            continue
        uid = order.get("user_id")
        if not uid or not _is_user_eligible_for_nudge(uid):
            continue

        exp_dt = parse_tehran_datetime(exp_iso)
        if exp_dt is None:
            continue

        if _user_has_approved_order_after(uid, exp_dt):
            continue

        elapsed_days = (now - exp_dt).total_seconds() / 86400.0
        if elapsed_days > max(milestones) + 14:
            continue

        try:
            oid_int = int(order.get("order_id") or oid_str)
        except (TypeError, ValueError):
            oid_int = 0

        for day in milestones:
            mark_key = f"{oid_str}_{day}"
            if mark_key in state["winback_sent"]:
                continue
            if elapsed_days < day:
                continue
            winback_by_uid.setdefault(uid, []).append((exp_dt, oid_int, oid_str, order, day, mark_key))
            break

    for uid, cands in winback_by_uid.items():
        if sent_users is not None and uid in sent_users:
            continue
        cands.sort(key=lambda item: (item[0], item[1]), reverse=True)
        _, oid_int, _, order, _, best_mark_key = cands[0]
        for _, _, _, _, _, old_mark_key in cands[1:]:
            state["winback_sent"][old_mark_key] = "superseded"
            changed = True

        lang = _get_user_lang(uid)
        offer_line = ""
        if offer_enabled and offer_pct > 0:
            offer = grant_personal_flash_offer(uid, offer_pct, offer_hrs, reason="winback")
            if offer:
                actual_pct = int(offer.get("discount_percent") or offer_pct)
                rem_txt = _format_remaining_short(offer.get("expires_at"), lang=lang) or (f"{offer_hrs} ساعت" if lang == "fa" else f"{offer_hrs} hours")
                if lang == "fa":
                    offer_line = f"\n\n🎁 <b>هدیه بازگشت شما:</b> <b>{actual_pct}٪ تخفیف ویژه</b> به مدت {rem_txt} برای تمدید یا خرید جدید فعال شد!"
                else:
                    offer_line = f"\n\n🎁 <b>Welcome-Back Gift:</b> <b>{actual_pct}% OFF</b> active for {rem_txt}!"

        winback_cb = f"extend_service_{oid_int}"
        if settings.get("quick_renew_button", True):
            w_cat_id = order.get("category_id")
            w_pkg_id = order.get("package_id")
            if w_cat_id is not None and w_pkg_id is not None:
                is_pkg_active = any(
                    c.get("id") == w_cat_id and c.get("is_active", True)
                    and any(p.get("id") == w_pkg_id and p.get("is_active", True) for p in c.get("packages", []))
                    for c in READY_PACKAGES.get("categories", [])
                )
                if is_pkg_active:
                    winback_cb = f"quick_extend_same_{oid_int}_{w_cat_id}_{w_pkg_id}"

        if lang == "fa":
            text = (
                f"🔄 <b>دلمون برات تنگ شده بود!</b>\n\n"
                f"سرویس #{oid_int} مدتیه که منقضی شده. خبر خوب اینکه با تمدید همین سرویس، <b>لینک اشتراکت بدون تغییر می‌مونه</b> و داخل برنامه نیاز به هیچ تنظیم جدیدی نداری.{offer_line}"
            )
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="⚡ تمدید فوری همین سرویس", callback_data=winback_cb, style="success")],
                    [InlineKeyboardButton(text="🛒 خرید اشتراک جدید", callback_data="buy_service", style="primary")],
                ]
            )
        else:
            text = (
                f"🔄 <b>We miss having you connected!</b>\n\n"
                f"Your service #{oid_int} expired recently. Renewing keeps your <b>exact same subscription link</b>—zero reconfiguration needed in your app.{offer_line}"
            )
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="⚡ Renew Same Service", callback_data=winback_cb, style="success")],
                    [InlineKeyboardButton(text="🛒 Buy New Plan", callback_data="buy_service", style="primary")],
                ]
            )

        sent_ok = await _safe_send_nudge(bot, uid, text, reply_markup=kb)
        state["winback_sent"][best_mark_key] = now.isoformat()
        changed = True
        if sent_ok and sent_users is not None:
            sent_users.add(uid)

    return changed


async def run_conversion_engine_cycle(bot: Optional[Bot]) -> Dict[str, Any]:
    """Run one periodic sweep of all automated conversion & recovery processors."""
    expire_stale_open_invoices()
    if bot is None:
        return {"skipped": "no_bot"}
    settings = get_conversion_settings()
    if not settings.get("enabled", True):
        return {"skipped": "disabled"}
    if not _is_shop_currently_open():
        return {"skipped": "shop_closed"}

    state = load_conversion_state()
    changed = False
    sent_users: set = set()

    for name, fn in (
        ("abandoned", _process_abandoned_orders),
        ("trial", _process_trial_conversions),
        ("winback", _process_winback_campaigns),
        ("viewed", _process_viewed_package_nudges),
    ):
        try:
            if await fn(bot, settings, state, sent_users=sent_users):
                changed = True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[conversion_engine:{name}] cycle error: {e}", exc_info=True)

    if changed:
        save_conversion_state()

    return {"ok": True, "changed": changed}
