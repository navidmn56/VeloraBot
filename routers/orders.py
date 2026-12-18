"""
routers/orders.py
-----------------
روتر سفارشات و فرآیند خرید:
- شروع خرید سرویس، تغییر حجم و روز (buy_service, vol_up/down, day_up/down)
- اعتبارسنجی وضعیت تسویه‌حساب (is_valid_checkout_state)
- شروع پرداخت کارت به کارت و ایجاد سفارش (pay_card)
- یادآوری ارسال رسید (send_receipt_reminder)
- لغو مستقیم سفارش توسط کاربر (cancel_order_direct)
- تمدید سرویس در پنل و دیتابیس (extend_service, extend_service_start)
- ساخت کلاینت در پنل (create_client_in_panel)
"""

import base64
import math
import re
import html
import json
import asyncio
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Optional, List, Dict, Any, Tuple, Union
from urllib.parse import unquote, urlsplit

import aiohttp
from aiogram import Router, F, Bot, types
from aiogram.types import (
    CallbackQuery,
    Message,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    CopyTextButton,
)
from aiogram.enums import ParseMode

from config import (
    SENAI_PANEL_URL,
    SENAI_PANEL_ENABLED,
    is_senai_panel_enabled,
    BANK_CARD_NUMBER,
    BANK_CARD_HOLDER,
    BANK_NAME,
    BANK_CARD_HOLDER_EN,
    BANK_NAME_EN,
    SUPPORT_USERNAME,
    ADMIN_ID,
)
from core.state_stores import (
    user_states,
    USER_INBOUND_SELECTION,
)
from database import (
    users,
    orders,
    READY_PACKAGES,
    configs_pool,
    update_order,
    BLACKLIST,
    save_all,
    now_tehran,
    now_tehran_iso,
    TEHRAN_TZ,
)
from user_manager import (
    get_user,
    get_user_safe,
    get_admin_id_int,
    update_user,
    COUPONS,
    save_coupons,
    save_coupon_to_user_db,
    load_coupon_from_user_db,
    is_coupon_valid_for_user,
    can_user_purchase,
    calculate_price,
    consume_coupon,
    debug_coupon_state,
    record_purchase,
    resolve_category_package_discount,
)
from utils.payment_guard import payment_guard, PaymentInProgressError
from routers.force_join import check_membership
from routers.shop import (
    check_shop_status_and_notify,
    show_ready_categories,
    format_package_volume,
    is_shop_open,
    get_shop_status_message,
)
from routers.admin_test import save_user_inbound_selection
from services.panel_api import (
    _api_request,
    xui_get_client_info,
    get_client_inbounds,
    xui_detach_inbounds,
    xui_attach_inbounds,
    xui_reset_client_traffic,
    xui_create_client_with_inbound,
    get_user_inbound,
    normalize_inbound_ids,
    resolve_order_inbounds,
    find_email_by_sub_id,
    _subscription_id_from_link,
    invalidate_client_links_cache,
)
from sms_payment_system import sms_payment_manager
from strings import t
from emoji_sticker_system import premium_emoji
from utils.helpers import safe_answer, safe_edit_or_send_text, safe_html
from utils.rate_limiter import buy_rate_limiter

logger = logging.getLogger(__name__)

router = Router(name="orders")

ADMIN_ID_INT = get_admin_id_int()

bot: Optional[Bot] = None


def set_bot(b: Bot):
    global bot
    bot = b


def get_bot() -> Optional[Bot]:
    return bot


# ==============================================================================
# Late-binding proxies for shared systems
# ==============================================================================


class _LogSystemProxy:
    def __bool__(self):
        try:
            import main
            return bool(getattr(main, "log_system", None))
        except Exception:
            return False

    def __getattr__(self, name):
        import main
        ls = getattr(main, "log_system", None)
        if ls is not None:
            return getattr(ls, name)
        raise AttributeError(f"'NoneType' object has no attribute '{name}'")


log_system = _LogSystemProxy()


class _AlertSystemProxy:
    def __bool__(self):
        try:
            import main
            return bool(getattr(main, "alert_system", None))
        except Exception:
            return False

    def __getattr__(self, name):
        import main
        als = getattr(main, "alert_system", None)
        if als is not None:
            return getattr(als, name)
        raise AttributeError(f"'NoneType' object has no attribute '{name}'")


alert_system = _AlertSystemProxy()


def create_order(*args, **kwargs):
    import main
    if hasattr(main, "create_order"):
        return main.create_order(*args, **kwargs)
    return 0


def get_purchase_keyboard(*args, **kwargs):
    import main
    if hasattr(main, "get_purchase_keyboard"):
        return main.get_purchase_keyboard(*args, **kwargs)
    return InlineKeyboardMarkup(inline_keyboard=[])


def get_main_keyboard(*args, **kwargs):
    import main
    if hasattr(main, "get_main_keyboard"):
        return main.get_main_keyboard(*args, **kwargs)
    return InlineKeyboardMarkup(inline_keyboard=[])


def get_back_only_keyboard(*args, **kwargs):
    import main
    if hasattr(main, "get_back_only_keyboard"):
        return main.get_back_only_keyboard(*args, **kwargs)
    return InlineKeyboardMarkup(inline_keyboard=[])


def get_extension_success_keyboard(*args, **kwargs):
    import main
    if hasattr(main, "get_extension_success_keyboard"):
        return main.get_extension_success_keyboard(*args, **kwargs)
    return InlineKeyboardMarkup(inline_keyboard=[])


def build_receipt_text(*args, **kwargs):
    import main
    if hasattr(main, "build_receipt_text"):
        return main.build_receipt_text(*args, **kwargs)
    return ""


async def notify_blacklisted_user(*args, **kwargs):
    import main
    if hasattr(main, "notify_blacklisted_user"):
        return await main.notify_blacklisted_user(*args, **kwargs)


async def send_sticker(*args, **kwargs):
    import main
    if hasattr(main, "send_sticker"):
        return await main.send_sticker(*args, **kwargs)


async def send_admin_notification(*args, **kwargs):
    import main
    if hasattr(main, "send_admin_notification"):
        return await main.send_admin_notification(*args, **kwargs)


async def send_config_with_qr_option(*args, **kwargs):
    import main
    if hasattr(main, "send_config_with_qr_option"):
        return await main.send_config_with_qr_option(*args, **kwargs)


async def cancel_order_admin(*args, **kwargs):
    import main
    if hasattr(main, "cancel_order_admin"):
        return await main.cancel_order_admin(*args, **kwargs)


# ==============================================================================
# Helper Functions
# ==============================================================================

def is_valid_checkout_state(state):
    """بررسی معتبر بودن وضعیت پرداخت قبل از ایجاد سفارش"""
    if not isinstance(state, dict) or not state.get('payment_ready'):
        return False

    payment_type = state.get('payment_type')
    if payment_type not in ('purchase', 'ready_package'):
        return False

    try:
        created_at = datetime.fromisoformat(state.get('timestamp', ''))
    except (TypeError, ValueError):
        return False

    ref_now = now_tehran() if created_at.tzinfo is not None else now_tehran().replace(tzinfo=None)
    age_seconds = (ref_now - created_at).total_seconds()
    if age_seconds < 0 or age_seconds > 1800:
        return False

    volume = state.get('volume')
    days = state.get('days')
    price = state.get('price')
    if any(isinstance(value, bool) or not isinstance(value, int) for value in (volume, days, price)):
        return False
    if volume < 0 or days < 0 or price < 0:
        return False

    if payment_type == 'ready_package':
        return (
            state.get('is_ready_package') is True
            and state.get('category_id') is not None
            and state.get('package_id') is not None
        )

    return state.get('is_ready_package') is False


async def reject_expired_checkout(callback: CallbackQuery, lang: str):
    """رد درخواست پرداخت به دلیل انقضای وضعیت یا نامعتبر بودن داده‌ها"""
    message = t('this_checkout_has_expired_or_6ffee4935c', lang)
    await callback.answer(message, show_alert=True)


async def create_client_in_panel(
    user_id: int, 
    email: str, 
    volume_gb: int, 
    days: int, 
    user_name: str = None, 
    ip_limit: int = 0
) -> Optional[str]:
    """ساخت کلاینت در پنل با استفاده از اینباند انتخاب شده کاربر"""
    if not is_senai_panel_enabled():
        logger.warning('⚠️ Panel is disabled')
        return None
    
    if not user_name:
        user_info = get_user(user_id)
        user_name = user_info.get('name', f'user_{user_id}')
    inbound_id = get_user_inbound(user_id)
    
    return await xui_create_client_with_inbound(email, volume_gb, days, user_name, user_id, inbound_id, ip_limit=ip_limit)


# ==============================================================================
# Service Extension (Renewal) Engine
# ==============================================================================

async def extend_service(
    order_id: int, 
    user_id: int, 
    extra_volume: int, 
    extra_days: int,
    new_inbounds: list = None,
    new_ip_limit: int = None,
    new_category_id: int = None,
    new_category_name: str = None,
    new_category_name_en: str = None,
    new_package_id: int = None,
) -> bool:
    """
    تمدید سرویس موجود - افزایش حجم و روز + جایگزینی اینباندها
    + آپدیت اطلاعات دسته در سفارش اصلی
    + ریست ترافیک مصرفی در صورت سرویس نامحدود قبلی یا تغییر پکیج/دسته
    """
    logger.info(f"🔄 [extend_service] starting service extension - order_id={order_id}, user_id={user_id}")
    logger.info(f"   Additional Volume: {extra_volume}GB {'(unlimited)' if extra_volume == 0 else ''}")

    _wg_check_order = orders.get(str(order_id))
    if _wg_check_order:
        from services.wg_panel_service import (
            find_category_by_id,
            get_category_panel_type,
            is_wg_panel_order,
            wg_extend_order_peer,
        )
        if is_wg_panel_order(_wg_check_order):
            old_cat_id = _wg_check_order.get('category_id')
            old_cat_name = _wg_check_order.get('category_name')
            is_category_changed = False
            if new_category_id is not None and old_cat_id is not None:
                try:
                    is_category_changed = (int(new_category_id) != int(old_cat_id))
                except (TypeError, ValueError):
                    is_category_changed = False
            elif new_category_name and old_cat_name:
                is_category_changed = (str(new_category_name).strip() != str(old_cat_name).strip())
            elif new_category_id is not None and old_cat_id is None:
                is_category_changed = True

            new_cat_obj = find_category_by_id(new_category_id)
            if new_cat_obj and get_category_panel_type(new_cat_obj) != "wg_panel":
                logger.error(f"❌ [extend_service] Cross-panel renewal blocked for WG order #{order_id}")
                return False

            ok_wg, err_wg = await wg_extend_order_peer(
                order_id,
                extra_volume,
                extra_days,
                is_same_category=not is_category_changed,
                new_category=new_cat_obj,
                reset_on_category_change=True,
            )
            if ok_wg:
                from core.save_scheduler import schedule_save as _wg_schedule_save
                if new_category_name_en:
                    _wg_check_order['category_name_en'] = new_category_name_en
                if new_package_id is not None:
                    _wg_check_order['package_id'] = new_package_id
                _wg_schedule_save(2.0)
            else:
                logger.error(f"❌ [extend_service] WG extension failed for order #{order_id}: {err_wg}")
            return ok_wg
    logger.info(f"   Additional Days: {extra_days}days")
    logger.info(f"   New IP limit: {new_ip_limit if new_ip_limit is not None else 'no change'}")
    order = orders.get(str(order_id))
    if not order:
        logger.error(f"❌ order #{order_id} not found for renewal")
        return False
    
    email = order.get('email')
    if not email:
        logger.error(f"❌ order # email {order_id} not found")
        return False
    
    if not is_senai_panel_enabled():
        logger.error('❌ panel service renewal not active')
        return False
    try:
        logger.info(f"📡 receiving client info {email} from panel...")
        client_info = await xui_get_client_info(email)
        
        if not client_info:
            logger.error(f"❌ Client {email} not found in the panel")
            return False
        current_inbounds = normalize_inbound_ids(await get_client_inbounds(email))
        
        logger.info(f"📡 current inbounds: {current_inbounds}")
        if new_inbounds:
            selected_inbounds = normalize_inbound_ids(new_inbounds)
        else:
            selected_inbounds = normalize_inbound_ids(order.get('inbound_id'))
            if not selected_inbounds:
                resolved_ext, _ = resolve_order_inbounds(order, include_user_fallback=False, include_default_fallback=False)
                selected_inbounds = resolved_ext or current_inbounds or normalize_inbound_ids(get_user_inbound(user_id))
        
        logger.info(f"📡 new inbounds (selected): {selected_inbounds}")
        inbounds_to_detach = []
        for inbound_id in current_inbounds:
            if inbound_id and inbound_id not in selected_inbounds:
                inbounds_to_detach.append(inbound_id)
                logger.info(f"➖ Inbound {inbound_id} should be removed")
        
        inbounds_to_attach = []
        for inbound_id in selected_inbounds:
            if inbound_id and inbound_id not in current_inbounds:
                inbounds_to_attach.append(inbound_id)
                logger.info(f"➕ Inbound {inbound_id} should be added")
        current_volume_gb = client_info.get('totalGB', 0) / (1024**3)
        current_expiry = client_info.get('expiryTime', 0)
        current_ip_limit = client_info.get('limitIp', 0)
        
        logger.info("📊 Current client information:")
        logger.info(f"   📦 Current volume: {current_volume_gb:.2f} GB")
        logger.info(f"   ⏱ Current expiration: {datetime.fromtimestamp(current_expiry/1000).strftime('%Y-%m-%d %H:%M:%S') if current_expiry > 0 else 'unlimited'}")
        logger.info(f"   👤 Current IP limit: {current_ip_limit if current_ip_limit > 0 else 'unlimited'}")

        # ✅ بررسی سرویس نامحدود
        old_volume = order.get('volume', 0)
        is_old_unlimited = (old_volume == 0) or (client_info.get('totalGB', 0) == 0)
        is_new_unlimited = (extra_volume == 0)

        # ✅ بررسی تغییر دسته (دسته‌بندی سرویس)
        old_cat_id = order.get('category_id')
        old_cat_name = order.get('category_name')

        if old_cat_id is None and old_cat_name:
            for cat in READY_PACKAGES.get('categories', []):
                if cat.get('name') and str(cat.get('name')).strip() == str(old_cat_name).strip():
                    old_cat_id = cat.get('id')
                    break

        is_category_changed = False
        if new_category_id is not None and old_cat_id is not None:
            if int(new_category_id) != int(old_cat_id):
                is_category_changed = True
        elif new_category_name and old_cat_name:
            if str(new_category_name).strip() != str(old_cat_name).strip():
                is_category_changed = True
        elif new_category_id is not None and old_cat_id is None:
            is_category_changed = True

        should_replace_volume = is_old_unlimited or is_new_unlimited or is_category_changed
        should_reset_traffic = is_old_unlimited or is_new_unlimited or is_category_changed

        logger.info(f"🔍 Renewal status: is_old_unlimited={is_old_unlimited}, is_new_unlimited={is_new_unlimited}, is_category_changed={is_category_changed}")
        logger.info(f"   ➡️ should_replace_volume={should_replace_volume}, should_reset_traffic={should_reset_traffic}")

        if is_new_unlimited:
            new_volume_bytes = 0
            new_volume_gb = 0
            new_volume_total = 0
            logger.info("📦 New data limit: Unlimited (0 bytes)")
        elif should_replace_volume:
            new_volume_bytes = int(extra_volume * 1024 * 1024 * 1024)
            new_volume_gb = float(extra_volume)
            new_volume_total = extra_volume
            logger.info(f"📦 New data limit (replaced): {new_volume_gb:.2f} GB")
        else:
            new_volume_bytes = int((current_volume_gb + extra_volume) * 1024 * 1024 * 1024)
            new_volume_gb = current_volume_gb + extra_volume
            new_volume_total = current_volume_gb + extra_volume
            logger.info(f"📦 New data limit (cumulative): {new_volume_gb:.2f} GB")

        now_dt = datetime.now()
        if current_expiry > 0:
            current_expiry_date = datetime.fromtimestamp(current_expiry / 1000)
            base_date = current_expiry_date if current_expiry_date > now_dt else now_dt
            new_expiry_date = base_date + timedelta(days=extra_days)
            new_expiry = int(new_expiry_date.timestamp() * 1000)
        else:
            new_expiry_date = now_dt + timedelta(days=extra_days)
            new_expiry = int(new_expiry_date.timestamp() * 1000)
        
        logger.info(f"⏱ New expiration: {new_expiry_date.strftime('%Y-%m-%d %H:%M:%S')}")
        final_ip_limit = new_ip_limit if new_ip_limit is not None else current_ip_limit
        logger.info(f"👤 New IP limit: {final_ip_limit if final_ip_limit > 0 else 'unlimited'}")
        
        update_data = {
            "email": email,
            "totalGB": new_volume_bytes,
            "expiryTime": new_expiry,
            "enable": True,
            "tgId": client_info.get('tgId', 0),
            "subId": client_info.get('subId', email),
            "flow": client_info.get('flow', ''),
            "limitIp": final_ip_limit,
            "limitHwid": client_info.get('limitHwid', 0),
            "comment": client_info.get('comment', ''),
            "resetStrategy": client_info.get('resetStrategy', 'no_reset')
        }
        client_uuid = client_info.get('uuid') or client_info.get('id')
        if isinstance(client_uuid, str) and client_uuid:
            update_data["id"] = client_uuid

        logger.info("📤 Sending UPDATE request to the panel...")
        logger.info(f"   🌐 URL: {SENAI_PANEL_URL}/panel/api/clients/update/{email}")
        logger.info(f"   📝 Data: {'unlimited' if new_volume_bytes == 0 else f'{new_volume_gb:.2f}GB'}")
        logger.info(f"   👤 IP limit: {final_ip_limit if final_ip_limit > 0 else 'unlimited'}")

        data = await _api_request(
            "POST",
            f"/panel/api/clients/update/{email}",
            json=update_data,
            timeout=aiohttp.ClientTimeout(total=15),
        )
        logger.info(f"📥 UPDATE response: {'success' if data and data.get('success') else 'failed'}")
        if not data or not data.get("success"):
            logger.error(f"❌ UPDATE failed: {(data or {}).get('msg', 'Unknown error')}")
            return False

        logger.info("✅ UPDATE completed successfully")

        # ✅ در صورت تمدید سرویس نامحدود یا تغییر پکیج، ترافیک مصرفی ریست شود
        if should_reset_traffic:
            logger.info(f"🔄 Starting used traffic reset for client {email} in the panel...")
            reset_ok = await xui_reset_client_traffic(email, selected_inbounds)
            if reset_ok:
                logger.info(f"✅ Traffic usage for client {email} successfully reset in the panel")
            else:
                logger.warning(f"⚠️ Traffic reset result for client {email} failed or was unsupported")

        if inbounds_to_detach:
            logger.info(f"📤 Removing inbounds {inbounds_to_detach} from client {email}...")
            detach_success = await xui_detach_inbounds(email, inbounds_to_detach)
            if detach_success:
                logger.info(f"✅ Inbounds {inbounds_to_detach} successfully removed")
            else:
                logger.warning("⚠️ Error detaching inbounds")
        if inbounds_to_attach:
            logger.info(f"📤 Adding inbounds {inbounds_to_attach} to client {email}...")
            attach_success = await xui_attach_inbounds(email, inbounds_to_attach)
            if attach_success:
                logger.info(f"✅ Inbounds {inbounds_to_attach} successfully added")
            else:
                logger.warning("⚠️ Error attaching inbounds")

        new_days_total = order.get('days', 0) + extra_days
        
        logger.info(f"📝 Updating order #{order_id} in the database...")
        logger.info(f"   📦 New volume: {'unlimited' if new_volume_total == 0 else f'{new_volume_total:.2f}GB'}")
        logger.info(f"   ⏱ New days: {new_days_total}")
        logger.info(f"   New IP limit: {final_ip_limit if final_ip_limit > 0 else 'unlimited'}")
        logger.info(f"   📡 Inbounds: {selected_inbounds}")

        preserved_admin_cap = order.get('admin_ip_limit')
        update_data = {
            'volume': new_volume_total,
            'days': new_days_total,
            'inbound_id': selected_inbounds,
            'ip_limit': (new_ip_limit if new_ip_limit is not None else (preserved_admin_cap if preserved_admin_cap is not None else final_ip_limit)),
            'user_ip_limit': final_ip_limit,
            'status': 'approved',
            'updated_at': now_tehran_iso(),
            'is_active_in_panel': True,
            'user_paused': False,
            'admin_disabled': False,
        }
        if new_ip_limit is not None:
            update_data['admin_ip_limit'] = new_ip_limit
        elif preserved_admin_cap is None:
            update_data['admin_ip_limit'] = final_ip_limit

        if new_category_id is not None:
            update_data['category_id'] = new_category_id
            logger.info(f"   🏷️ New category: {new_category_name or new_category_id}")

        if new_category_name:
            update_data['category_name'] = new_category_name

        if new_category_name_en:
            update_data['category_name_en'] = new_category_name_en

        if new_package_id is not None:
            update_data['package_id'] = new_package_id

        update_order(order_id, **update_data)
        invalidate_client_links_cache(email=email)

        if selected_inbounds:
            save_user_inbound_selection(user_id, selected_inbounds)

        if alert_system:
            try:
                await alert_system.record_service_renewal(
                    order,
                    email,
                    client_info,
                    {'totalGB': new_volume_bytes, 'expiryTime': new_expiry}
                )
            except Exception as alert_error:
                logger.error(
                    f"Failed to log service renewal for order #{order_id}: {alert_error}",
                    exc_info=True
                )

        logger.info(f"✅ Service renewal {email} completed successfully!")
        return True
        
    except Exception as e:
        logger.error(f"❌ Error extending service: {e}", exc_info=True)
        return False


def _is_test_order_record(order: Optional[dict]) -> bool:
    """تشخیص سفارش تست/خوش‌آمد برای جلوگیری از تمدید آن."""
    if not isinstance(order, dict):
        return False
    order_type = order.get('type', 'purchase')
    email_str = str(order.get('email', '') or '')
    return bool(
        order_type == 'test'
        or order.get('is_test', False)
        or email_str.startswith('test_')
        or bool(re.match(r'^t\d+_', email_str))
    )


def decode_renew_sub_id(payload: Optional[str]) -> Optional[str]:
    """استخراج و رمزگشایی شناسه ساب (subId) از پارامتر دیپ‌لینک تمدید."""
    if not payload or not isinstance(payload, str):
        return None
    cleaned = payload.strip()
    if cleaned.startswith("renew_b64_"):
        encoded = cleaned[len("renew_b64_"):].strip()
        if not encoded:
            return None
        try:
            padded = encoded + "=" * (-len(encoded) % 4)
            decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8").strip()
            return decoded or None
        except Exception:
            return None
    if cleaned.startswith("renew_"):
        raw_sid = cleaned[len("renew_"):].strip()
        return raw_sid or None
    return None


def _extract_sub_id_from_order(order: Optional[dict]) -> Optional[str]:
    """استخراج subId ثبت‌شده در فیلدهای مختلف سفارش (sub_id، sub_link یا config_link)."""
    if not isinstance(order, dict):
        return None
    direct_sid = order.get('sub_id')
    if isinstance(direct_sid, str) and direct_sid.strip():
        return direct_sid.strip()

    for field in ('sub_link', 'config_link'):
        link = order.get(field)
        if not isinstance(link, str):
            continue
        link_str = link.strip()
        if not link_str:
            continue
        parsed_sid = _subscription_id_from_link(link_str)
        if parsed_sid:
            return parsed_sid.strip()
        try:
            parts = urlsplit(link_str)
            if parts.scheme in ('http', 'https'):
                segments = [seg for seg in parts.path.split('/') if seg]
                if segments and (field == 'sub_link' or 'sub' in [s.lower() for s in segments[:-1]]):
                    return unquote(segments[-1]).strip()
        except Exception:
            pass
    return None


def _parse_order_id_int(key: Any, order: dict) -> Optional[int]:
    try:
        oid = order.get('order_id') if order.get('order_id') is not None else key
        return int(oid)
    except (TypeError, ValueError):
        return None


def _resolve_main_order_entry(oid: int, order: dict) -> Tuple[int, dict]:
    """در صورت انتخاب لاگ تمدید، سفارش اصلی والد را در صورت وجود برمی‌گرداند."""
    if order.get('is_extend') or order.get('type') == 'extend':
        parent_id = order.get('parent_order_id')
        if parent_id is not None:
            parent = orders.get(str(parent_id))
            if isinstance(parent, dict):
                try:
                    return int(parent_id), parent
                except (TypeError, ValueError):
                    pass
    return oid, order


async def resolve_order_by_sub_id(
    sub_id: str,
    user_id: int,
) -> Tuple[str, Optional[int], Optional[dict], Optional[str]]:
    """یافتن و اعتبارسنجی مالکیت سفارش بر اساس subId صفحه ساب‌اسکریپشن.

    Returns:
        (status_code, order_id, order_dict, resolved_panel_email)
        status_code in {"ok", "not_registered", "wrong_owner", "test_service", "deleted_or_inactive"}
    """
    target_sid = (sub_id or '').strip()
    if not target_sid:
        return "not_registered", None, None, None

    valid_statuses = {'approved', 'inactive', 'deleted'}
    matched_by_id: Dict[int, dict] = {}
    resolved_panel_email: Optional[str] = None

    for key, raw_order in list(orders.items()):
        if not isinstance(raw_order, dict):
            continue
        oid = _parse_order_id_int(key, raw_order)
        if oid is None:
            continue
        order_sid = _extract_sub_id_from_order(raw_order)
        if order_sid and order_sid == target_sid:
            main_oid, main_order = _resolve_main_order_entry(oid, raw_order)
            if main_order.get('status') in valid_statuses:
                matched_by_id[main_oid] = main_order

    has_active_owner_match = any(
        o.get('user_id') == user_id and o.get('status') in ('approved', 'inactive')
        for o in matched_by_id.values()
    )

    # Fallback: پیدا کردن ایمیل از پنل (برای سفارش‌های قدیمی بدون sub_link یا بعد از تغییر لینک)
    if not has_active_owner_match and is_senai_panel_enabled():
        try:
            resolved_panel_email = await find_email_by_sub_id(target_sid)
        except Exception as e:
            logger.warning(f"⚠️ [resolve_order_by_sub_id] Error looking up email for subId {target_sid}: {e}")
            resolved_panel_email = None

        if resolved_panel_email:
            target_email = resolved_panel_email.strip()
            for key, raw_order in list(orders.items()):
                if not isinstance(raw_order, dict):
                    continue
                if str(raw_order.get('email') or '').strip() != target_email:
                    continue
                oid = _parse_order_id_int(key, raw_order)
                if oid is None:
                    continue
                main_oid, main_order = _resolve_main_order_entry(oid, raw_order)
                if main_order.get('status') in valid_statuses:
                    matched_by_id[main_oid] = main_order

    if not matched_by_id:
        return "not_registered", None, None, resolved_panel_email

    def _sort_key(item: Tuple[int, dict]):
        oid, o = item
        is_main = 0 if (not o.get('is_extend') and o.get('type') != 'extend') else 1
        status_rank = 0 if o.get('status') == 'approved' else (1 if o.get('status') == 'inactive' else 2)
        return (is_main, status_rank, -oid)

    sorted_matches = sorted(matched_by_id.items(), key=_sort_key)
    user_matches = [(oid, o) for oid, o in sorted_matches if o.get('user_id') == user_id]

    if user_matches:
        best_oid, best_order = user_matches[0]
        if _is_test_order_record(best_order):
            return "test_service", best_oid, best_order, resolved_panel_email
        if best_order.get('status') not in ('approved', 'inactive'):
            return "deleted_or_inactive", best_oid, best_order, resolved_panel_email
        return "ok", best_oid, best_order, resolved_panel_email

    # سفارش متعلق به کاربر دیگری است
    other_active = [
        (oid, o) for oid, o in sorted_matches
        if o.get('user_id') and o.get('user_id') != user_id and o.get('status') in ('approved', 'inactive')
    ]
    if other_active:
        return "wrong_owner", None, None, resolved_panel_email

    return "not_registered", None, None, resolved_panel_email


class _MessageCallbackAdapter:
    """آداپتور سبک CallbackQuery روی پیام ارسالی ربات برای شروع جریان تمدید از /start."""

    def __init__(self, message: Message, from_user: Any, data: str):
        self.id = "deeplink_cb"
        self.message = message
        self.from_user = from_user
        self.data = data
        self.chat_instance = str(message.chat.id) if getattr(message, "chat", None) else "0"
        self._answered_with_text = False

    async def answer(self, text: str = None, show_alert: bool = False, **kwargs):
        if text and not self._answered_with_text:
            self._answered_with_text = True
            uid = self.from_user.id if self.from_user else 0
            lang = get_user(uid).get('lang', 'fa') if uid else 'fa'
            try:
                await self.message.edit_text(
                    html.escape(str(text)),
                    parse_mode=ParseMode.HTML,
                    reply_markup=get_back_only_keyboard(lang),
                )
            except Exception:
                pass
        return True

    def model_copy(self, update: Optional[dict] = None, **kwargs):
        new_data = (update or {}).get("data", self.data)
        clone = _MessageCallbackAdapter(
            message=self.message,
            from_user=self.from_user,
            data=new_data,
        )
        clone._answered_with_text = self._answered_with_text
        return clone


def _build_deeplink_error_keyboard(lang: str, include_buy: bool = True, include_support: bool = True) -> InlineKeyboardMarkup:
    buttons = []
    if include_buy:
        buttons.append([InlineKeyboardButton(
            text=t('deeplink_btn_buy_service', lang),
            callback_data="buy_service",
            style="success",
        )])
    if include_support:
        buttons.append([InlineKeyboardButton(
            text=t('deeplink_btn_smart_support', lang),
            callback_data="ai_chat",
            style="primary",
        )])
    buttons.append([InlineKeyboardButton(
        text=f"🏠 {t('main_menu_9ae3456442', lang)}",
        callback_data="back_to_main",
        style="danger",
    )])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def _prepare_extend_order_in_panel(
    order_id: int,
    order: dict,
    known_email: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """بررسی وجود کلاینت در پنل سنایی و بروزرسانی ایمیل در صورت یافتن با subId."""
    from services.wg_panel_service import (
        get_order_wg_config_file,
        get_order_wg_peer_name,
        is_wg_panel_order,
    )
    from services.wg_panel_api import wg_get_peer_info_status, wg_is_enabled
    if is_wg_panel_order(order):
        peer_name = get_order_wg_peer_name(order)
        if not peer_name or not wg_is_enabled():
            return False, peer_name
        cfg_file = get_order_wg_config_file(order)
        state, _, _ = await wg_get_peer_info_status(peer_name, cfg_file)
        return (state == "ok"), peer_name

    email = order.get('email') or known_email
    resolved_email = email
    client_info = None

    if email and is_senai_panel_enabled():
        try:
            client_info = await xui_get_client_info(email)
        except Exception as e:
            logger.warning(f"Error checking client info for renewal: {e}")

    # Fallback به پیدا کردن ایمیل از ساب‌لینک
    if not client_info and is_senai_panel_enabled():
        found_email = known_email if (known_email and known_email != email) else None
        if not found_email:
            sub_id = _extract_sub_id_from_order(order)
            if sub_id:
                found_email = await find_email_by_sub_id(sub_id)
        if found_email:
            resolved_email = found_email
            order['email'] = found_email
            update_order(order_id, email=found_email)
            try:
                client_info = await xui_get_client_info(found_email)
            except Exception as e:
                logger.warning(f"Error checking resolved client info for renewal: {e}")

    if is_senai_panel_enabled() and not client_info:
        return False, resolved_email
    return True, resolved_email


async def handle_renew_deep_link(
    message: Message,
    user_id: int,
    payload: str,
    from_user: Any = None,
) -> None:
    """هدایت کاربر از لینک تمدید صفحه ساب به بخش تمدید همان کانفیگ."""
    lang = get_user(user_id).get('lang', 'fa')

    if user_id in BLACKLIST:
        await notify_blacklisted_user(user_id, message)
        return

    can_purchase, msg = can_user_purchase(user_id)
    if not can_purchase:
        await message.answer(
            msg if lang == "fa" else t('i18n_pending_admin_approval', lang),
            reply_markup=get_back_only_keyboard(lang),
        )
        return

    if not is_shop_open():
        shop_msg = get_shop_status_message(lang)
        await message.answer(
            f"🛒 <b>{t('shop_is_temporarily_closed_c2da3aaaf1', lang)}</b>\n\n{shop_msg}",
            parse_mode=ParseMode.HTML,
            reply_markup=get_back_only_keyboard(lang),
        )
        return

    sub_id = decode_renew_sub_id(payload)
    if not sub_id:
        await message.answer(
            t('deeplink_config_not_registered', lang),
            parse_mode=ParseMode.HTML,
            reply_markup=_build_deeplink_error_keyboard(lang, include_buy=True, include_support=True),
        )
        return

    status_msg = await message.answer(
        t('deeplink_renew_preparing', lang),
        parse_mode=ParseMode.HTML,
    )

    status_code, order_id, order, known_email = await resolve_order_by_sub_id(sub_id, user_id)

    if status_code == "not_registered":
        await status_msg.edit_text(
            t('deeplink_config_not_registered', lang),
            parse_mode=ParseMode.HTML,
            reply_markup=_build_deeplink_error_keyboard(lang, include_buy=True, include_support=True),
        )
        return

    if status_code == "wrong_owner":
        await status_msg.edit_text(
            t('deeplink_config_wrong_owner', lang),
            parse_mode=ParseMode.HTML,
            reply_markup=_build_deeplink_error_keyboard(lang, include_buy=False, include_support=True),
        )
        return

    if status_code == "test_service":
        await status_msg.edit_text(
            t('cannot_extend_trial_service_a01c6c06a4', lang),
            parse_mode=ParseMode.HTML,
            reply_markup=_build_deeplink_error_keyboard(lang, include_buy=True, include_support=True),
        )
        return

    if status_code != "ok" or not order or order_id is None:
        await status_msg.edit_text(
            t('deeplink_config_deleted', lang),
            parse_mode=ParseMode.HTML,
            reply_markup=_build_deeplink_error_keyboard(lang, include_buy=True, include_support=True),
        )
        return

    panel_ok, resolved_email = await _prepare_extend_order_in_panel(
        order_id,
        order,
        known_email=known_email,
    )
    if not panel_ok:
        logger.warning(
            f"❌ [handle_renew_deep_link] Order #{order_id} (subId={sub_id}, email={resolved_email}) was not found in panel"
        )
        await status_msg.edit_text(
            t('deeplink_config_not_in_panel', lang),
            parse_mode=ParseMode.HTML,
            reply_markup=_build_deeplink_error_keyboard(lang, include_buy=True, include_support=True),
        )
        return

    user_states[user_id] = {
        'extend_order_id': order_id,
        'current_volume': order.get('volume', 0),
        'current_days': order.get('days', 0),
        'email': resolved_email,
        'is_extend': True,
        'timestamp': now_tehran_iso(),
    }

    logger.info(
        f"🔄 [handle_renew_deep_link] user {user_id} extending order #{order_id} via subId={sub_id}"
    )

    update_user(user_id, 'volume', 1)
    update_user(user_id, 'days', 30)

    effective_user = from_user
    if not effective_user or getattr(effective_user, 'id', None) != user_id:
        effective_user = SimpleNamespace(id=user_id)

    adapter = _MessageCallbackAdapter(
        message=status_msg,
        from_user=effective_user,
        data=f"extend_service_{order_id}",
    )
    await buy_service(adapter)


@router.callback_query(F.data.startswith("extend_service_"))
async def extend_service_start(callback: CallbackQuery):
    """شروع فرآیند تمدید سرویس - با بررسی وجود کانفیگ در پنل"""
    user_id = callback.from_user.id
    
    try:
        order_id = int(callback.data.split("_")[2])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_process_error', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    lang = get_user(user_id).get('lang', 'fa')
    
    # ✅ چک لیست سیاه
    if user_id in BLACKLIST:
        await notify_blacklisted_user(user_id)
        await callback.answer(t('access_blocked_96a5fa848b', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    # ✅ چک عضویت اجباری
    if not await check_membership(user_id):
        await callback.answer(
            t('please_verify_your_membershi_28b48b1f0b', lang),
            show_alert=True
        )
        return
    
    # ✅ چک باز بودن فروشگاه
    if not await check_shop_status_and_notify(user_id, callback, short_alert=True):
        return
    
    # ✅ چک اجازه خرید/تمدید
    can_purchase, msg = can_user_purchase(user_id)
    if not can_purchase:
        await callback.answer(
            msg if lang == "fa" else t('i18n_pending_admin_approval', lang),
            show_alert=True
        )
        return
    
    # ✅ بررسی سفارش
    order = orders.get(str(order_id))
    if not order or order.get('user_id') != user_id:
        await callback.answer(
            t('order_not_found_075d800b08', lang),
            show_alert=True
        )
        return
    
    if order.get('status') not in ['approved', 'inactive']:
        await callback.answer(
            t('this_service_cannot_be_exten_b6a29e23a8', lang),
            show_alert=True
        )
        return
    
    # ✅ جلوگیری از تمدید سرویس تست
    if _is_test_order_record(order):
        await callback.answer(
            t('cannot_extend_trial_service_a01c6c06a4', lang),
            show_alert=True
        )
        return
    
    # ✅ بررسی وجود کانفیگ در پنل
    panel_ok, resolved_email = await _prepare_extend_order_in_panel(order_id, order)

    if not panel_ok:
        logger.warning(
            f"❌ [extend_service_start] Order #{order_id} (email: {order.get('email')}) was not found in the panel! Renewal canceled."
        )
        await callback.answer(
            t('this_service_cannot_be_exten_9962a37f5b', lang),
            show_alert=True
        )
        return

    # ✅ ذخیره حالت تمدید در user_states
    user_states[user_id] = {
        'extend_order_id': order_id,
        'current_volume': order.get('volume', 0),
        'current_days': order.get('days', 0),
        'email': resolved_email,
        'is_extend': True,
        'timestamp': now_tehran_iso()
    }
    
    logger.info(
        f"🔄 [extend_service_start] user {user_id} extending order #{order_id} started"
    )
    
    # ✅ ریست حجم و روز
    update_user(user_id, 'volume', 1)
    update_user(user_id, 'days', 30)
    
    # ✅ فراخوانی buy_service
    await buy_service(callback)


@router.callback_query(F.data.startswith("quick_extend_same_"))
async def quick_extend_same(callback: CallbackQuery):
    """تمدید ۱-کلیک همان بسته قبلی از پیام هشدار یا بازگشت"""
    user_id = callback.from_user.id
    lang = get_user(user_id).get('lang', 'fa')
    parts = callback.data.split("_")
    try:
        order_id = int(parts[3])
        category_id = int(parts[4])
        package_id = int(parts[5])
    except (ValueError, IndexError):
        await safe_answer(callback, t('i18n_process_error', lang), alert=True)
        return

    if user_id in BLACKLIST:
        await notify_blacklisted_user(user_id)
        await callback.answer(t('access_blocked_96a5fa848b', lang), show_alert=True)
        return
    if not await check_membership(user_id):
        await callback.answer(t('please_verify_your_membershi_28b48b1f0b', lang), show_alert=True)
        return
    if not await check_shop_status_and_notify(user_id, callback, short_alert=True):
        return

    can_purchase, msg = can_user_purchase(user_id)
    if not can_purchase:
        await callback.answer(msg if lang == "fa" else t('i18n_pending_admin_approval', lang), show_alert=True)
        return

    order = orders.get(str(order_id))
    if not order or order.get('user_id') != user_id:
        await callback.answer(t('order_not_found_075d800b08', lang), show_alert=True)
        return
    if order.get('status') not in ['approved', 'inactive']:
        await callback.answer(t('this_service_cannot_be_exten_b6a29e23a8', lang), show_alert=True)
        return
    if _is_test_order_record(order):
        await callback.answer(t('cannot_extend_trial_service_a01c6c06a4', lang), show_alert=True)
        return

    panel_ok, resolved_email = await _prepare_extend_order_in_panel(order_id, order)
    if not panel_ok:
        await callback.answer(t('this_service_cannot_be_exten_9962a37f5b', lang), show_alert=True)
        return

    old_state = user_states.get(user_id, {})
    new_state = {
        'extend_order_id': order_id,
        'current_volume': order.get('volume', 0),
        'current_days': order.get('days', 0),
        'email': resolved_email,
        'is_extend': True,
        'timestamp': now_tehran_iso(),
    }
    if old_state.get('coupon_applied') and old_state.get('coupon_code'):
        new_state['coupon_code'] = old_state['coupon_code']
        new_state['coupon_discount'] = old_state.get('coupon_discount', 0)
        new_state['coupon_applied'] = True
    user_states[user_id] = new_state

    from routers.shop import buy_specific_package
    pkg_cb = callback.model_copy(update={'data': f"buy_package_{category_id}_{package_id}"})
    await buy_specific_package(pkg_cb)


# ==============================================================================
# Service Purchase & Checkout Handlers
# ==============================================================================

@router.callback_query(F.data == "buy_service")
async def buy_service(callback: CallbackQuery):
    """خرید سرویس - نسخه نهایی با حفظ کوپن و پشتیبانی از تمدید"""
    user_id = callback.from_user.id
    if buy_rate_limiter.is_rate_limited(user_id, action="buy_service", cooldown=1.5):
        lang = get_user(user_id).get('lang', 'fa')
        wait_msg = "⏳ لطفاً کمی صبر کنید..." if lang == "fa" else "⏳ Please wait a moment..."
        await safe_answer(callback, wait_msg, alert=False)
        return
    if user_id in BLACKLIST:
        await notify_blacklisted_user(user_id)
        await callback.answer(t('access_blocked_96a5fa848b', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    can_purchase, msg = can_user_purchase(user_id)
    if not can_purchase:
        lang = get_user(user_id).get('lang', 'fa')
        await callback.answer(msg if lang == "fa" else t('i18n_pending_admin_approval', lang), show_alert=True)
        return
    if not await check_membership(user_id):
        lang = get_user(user_id).get('lang', 'fa')
        await callback.answer(t('please_verify_your_membershi_28b48b1f0b', lang), show_alert=True)
        return
    if not await check_shop_status_and_notify(user_id, callback):
        return
    user = get_user(user_id)
    lang = user.get('lang', 'fa')

    # ✅ buy_service = شروع خرید جدید
    old_state = user_states.get(user_id, {})
    logger.info(f"🔍 [buy_service] previous state: {old_state}")

    # ✅ فقط اطلاعات ضروری حفظ میشن
    preserved_state = {
        key: old_state[key]
        for key in (
            'coupon_code',
            'coupon_discount',
            'coupon_applied',
            'is_extend',
            'extend_order_id',
            'current_volume',
            'current_days',
        )
        if key in old_state
    }

    # ✅ اگه کوپن توی user_states نبود، از دیتابیس بازیابی کن
    if not preserved_state.get('coupon_applied') or not preserved_state.get('coupon_code'):
        coupon_data = load_coupon_from_user_db(user_id)
        if coupon_data.get('coupon_applied') and coupon_data.get('coupon_code'):
            preserved_state['coupon_code'] = coupon_data.get('coupon_code')
            preserved_state['coupon_discount'] = coupon_data.get('coupon_discount', 0)
            preserved_state['coupon_applied'] = True
            logger.info(f"🏷️ [buy_service] Coupon {coupon_data.get('coupon_code')} restored from the database")

    # ✅ state رو با preserved جایگزین کن
    user_states[user_id] = preserved_state
    full_state = user_states[user_id]

    logger.info(f"🔄 [buy_service] cleared - preserved: {preserved_state}")

    coupon_code = full_state.get('coupon_code')
    coupon_discount = full_state.get('coupon_discount')
    coupon_applied = full_state.get('coupon_applied', False)

    is_extend = full_state.get('is_extend', False)
    extend_order_id = full_state.get('extend_order_id')

    vol = user.get('volume', 1)
    days = user.get('days', 30)
    original_price = calculate_price(vol, days)

    logger.info(f"🔍 [buy_service] coupon: code={coupon_code}, applied={coupon_applied}, discount={coupon_discount}")
    logger.info(f"🔍 [buy_service] renewal: is_extend={is_extend}, extend_order_id={extend_order_id}")
    logger.info(f"🔍 [buy_service] volume/days: {vol}GB / {days}days")
    disc_info = resolve_category_package_discount(user_id, None, full_state)
    discount_percent = int(disc_info.get('discount_percent') or 0)
    discount_source = disc_info.get('discount_source', 'none')
    final_price = (
        max(0, original_price - (original_price * discount_percent // 100))
        if discount_percent > 0
        else original_price
    )
    if disc_info.get('coupon_valid') and disc_info.get('coupon_code'):
        coupon_code = disc_info['coupon_code']
        coupon_applied = True
        coupon_discount = disc_info.get('coupon_effective_discount', discount_percent)
        user_states[user_id]['coupon_code'] = coupon_code
        user_states[user_id]['coupon_applied'] = True
        user_states[user_id]['coupon_discount'] = coupon_discount
        logger.info(f"🏷️ [buy_service] Coupon {coupon_code} in user_states for user {user_id} preserved")
    else:
        coupon_applied = False
    
    balance = user.get('balance', 0)
    ready_enabled = READY_PACKAGES.get('enabled', True)
    has_active_packages = False
    
    if ready_enabled:
        for cat in READY_PACKAGES.get('categories', []):
            if cat.get('is_active', True):
                active_packages = [p for p in cat.get('packages', []) if p.get('is_active', True)]
                if active_packages:
                    has_active_packages = True
                    break
    is_ready_package = full_state.get('is_ready_package', False)
    package_price = full_state.get('price', 0)
    category_name = full_state.get('category_name', 'بسته آماده')
    category_icon = full_state.get('category_icon', '📦')
    category_id = full_state.get('category_id')
    package_id = full_state.get('package_id')
    inbound_ids = full_state.get('inbound_ids', [])
    if is_ready_package and package_price > 0:
        final_price = package_price
        logger.info(f"📦 [buy_service] Ready-made package: {category_name} - fixed price: {final_price:,}tomans")
        
        discount_text = ""
        
        if discount_percent > 0 and final_price != original_price:
            discount_text = t('b_discounted_price_b_toman_o_17c3cb6633', lang, fa_parts=lambda: (f"{premium_emoji('gift', '🏷️')}", f'{final_price:,}', f'{discount_percent}'), en_parts=lambda: (f"{premium_emoji('gift', '🏷️')}", f'{final_price:,}', f'{discount_percent}'))
        user_states[user_id] = {
            'payment_type': 'ready_package',
            'category_id': category_id,
            'package_id': package_id,
            'volume': vol,
            'days': days,
            'price': final_price,
            'original_price': original_price,
            'discount_percent': discount_percent,
            'inbound_ids': inbound_ids,
            'category_name': category_name,
            'is_ready_package': True,
            'category_icon': category_icon,
            'current_page': 'package_payment',
            'payment_ready': True,
            'timestamp': now_tehran_iso()
        }
        
        if coupon_applied and coupon_code and discount_percent > 0:
            user_states[user_id]['coupon_code'] = coupon_code
            user_states[user_id]['coupon_applied'] = True
            user_states[user_id]['coupon_discount'] = discount_percent
            logger.info(f"🏷️ [buy_service] Coupon {coupon_code} in user_states for user {user_id} preserved")
        if is_extend and extend_order_id:
            user_states[user_id]['is_extend'] = True
            user_states[user_id]['extend_order_id'] = extend_order_id
            user_states[user_id]['current_volume'] = full_state.get('current_volume', 0)
            user_states[user_id]['current_days'] = full_state.get('current_days', 0)
            logger.info(f"🔄 [buy_service] Renewal mode enabled - order_id: {extend_order_id}")
        
        text = t('b_ready_package_b_volume_gb_99d385e64e', lang, fa_parts=lambda: (f'{category_icon}', f'{category_name}', f"{premium_emoji('config', '📦')}", f'{vol}', f"{premium_emoji('time', '⏱')}", f'{days}', f"{premium_emoji('money', '💰')}", f'{final_price:,}', f'{discount_text}', f"{premium_emoji('wallet', '💰')}", f'{balance:,}', f"{premium_emoji('info', '💡')}"), en_parts=lambda: (f'{category_icon}', f'{category_name}', f"{premium_emoji('config', '📦')}", f'{vol}', f"{premium_emoji('time', '⏱')}", f'{days}', f"{premium_emoji('money', '💰')}", f'{final_price:,}', f'{discount_text}', f"{premium_emoji('wallet', '💰')}", f'{balance:,}', f"{premium_emoji('info', '💡')}"))
        
        buttons = [
            [
                InlineKeyboardButton(
                    text=f"💳 {t('pay_by_card_8ef3792b24', lang)}",
                    callback_data="pay_card",
                    style="success"
                ),
                InlineKeyboardButton(
                    text=f"💰 {t('pay_by_balance_782475a04b', lang)}",
                    callback_data="pay_balance",
                    style="success"
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🔙 {t('back_to_packages_a33d8b6e6a', lang)}",
                    callback_data="show_ready_categories",
                    style="danger"
                )
            ]
        ]
        
        keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
        
        await safe_edit_or_send_text(
            callback,
            text,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
        )
        
        await safe_answer(callback)
        return
    if ready_enabled and has_active_packages:
        logger.info(f"📦 Ready-made packages are enabled - user {user_id} redirected to the category page")
        
        user_states[user_id] = {
            'payment_type': 'purchase',
            'volume': vol,
            'days': days,
            'price': final_price,
            'original_price': original_price,
            'discount_percent': discount_percent,
            'is_ready_package': False,
            'current_page': 'purchase',
            'timestamp': now_tehran_iso()
        }
        
        if coupon_applied and coupon_code and discount_percent > 0:
            user_states[user_id]['coupon_code'] = coupon_code
            user_states[user_id]['coupon_applied'] = True
            user_states[user_id]['coupon_discount'] = discount_percent
            logger.info(f"🏷️ [buy_service] Coupon {coupon_code} in user_states for user {user_id} preserved")
        if is_extend and extend_order_id:
            user_states[user_id]['is_extend'] = True
            user_states[user_id]['extend_order_id'] = extend_order_id
            user_states[user_id]['current_volume'] = full_state.get('current_volume', 0)
            user_states[user_id]['current_days'] = full_state.get('current_days', 0)
            logger.info(f"🔄 [buy_service] Renewal mode enabled - order_id: {extend_order_id}")
        
        await show_ready_categories(callback)
        return
    logger.info(f"🛒 [buy_service] custom purchase: {vol}GB/{days}days - price: {final_price:,}tomans")
    user_states[user_id] = {
        'payment_type': 'purchase',
        'volume': vol,
        'days': days,
        'price': final_price,
        'original_price': original_price,
        'discount_percent': discount_percent,
        'discount_source': discount_source,
        'is_ready_package': False,
        'current_page': 'purchase',
        'payment_ready': True,
        'timestamp': now_tehran_iso()
    }
    
    if coupon_applied and coupon_code and discount_percent > 0:
        user_states[user_id]['coupon_code'] = coupon_code
        user_states[user_id]['coupon_applied'] = True
        user_states[user_id]['coupon_discount'] = coupon_discount
        logger.info(f"🏷️ [buy_service] Coupon {coupon_code} in user_states for user {user_id} preserved")
    if is_extend and extend_order_id:
        user_states[user_id]['is_extend'] = True
        user_states[user_id]['extend_order_id'] = extend_order_id
        user_states[user_id]['current_volume'] = full_state.get('current_volume', 0)
        user_states[user_id]['current_days'] = full_state.get('current_days', 0)
        logger.info(f"🔄 [buy_service] Renewal mode enabled - order_id: {extend_order_id}")
    discount_text = ""
    if discount_percent > 0 and final_price != original_price:
        discount_text = t('b_discounted_price_b_toman_o_17c3cb6633', lang, fa_parts=lambda: (f"{premium_emoji('gift', '🏷️')}", f'{final_price:,}', f'{discount_percent}'), en_parts=lambda: (f"{premium_emoji('gift', '🏷️')}", f'{final_price:,}', f'{discount_percent}'))
    text = t('purchase_service_volume_gb_d_d95d0909aa', lang, fa_parts=lambda: (f"{premium_emoji('rocket', '🛒')}", f"{premium_emoji('config', '📦')}", f'{vol}', f"{premium_emoji('time', '⏱')}", f'{days}', f"{premium_emoji('money', '💰')}", f'{original_price:,}', f'{discount_text}', f"{premium_emoji('wallet', '💰')}", f'{balance:,}'), en_parts=lambda: (f"{premium_emoji('rocket', '🛒')}", f"{premium_emoji('config', '📦')}", f'{vol}', f"{premium_emoji('time', '⏱')}", f'{days}', f"{premium_emoji('money', '💰')}", f'{original_price:,}', f'{discount_text}', f"{premium_emoji('wallet', '💰')}", f'{balance:,}'))
    if disc_info.get('banner_mode') == 'auto_offer' and disc_info.get('auto_offer'):
        try:
            from services.conversion_engine import format_auto_offer_banner
            offer_banner = format_auto_offer_banner(disc_info.get('auto_offer'), lang=lang)
            if offer_banner:
                text += f"\n{offer_banner}"
        except Exception:
            pass

    from services.conversion_engine import compute_shortage_topup_plan, expire_stale_open_invoices
    from user_manager import get_locked_balance_details
    expire_stale_open_invoices(user_id)
    locked_balance, lock_oids = get_locked_balance_details(user_id)
    available_balance = max(0, int(balance or 0) - locked_balance)
    if locked_balance > 0:
        oids_str = "، ".join(f"#{i}" for i in lock_oids) if lock_oids else ""
        if lang == "fa":
            text += f"\n🔒 <i>{locked_balance:,} تومان از موجودی شما برای سفارش باز ({oids_str}) قفل است (قابل استفاده: {available_balance:,} تومان).</i>"
        else:
            text += f"\n🔒 <i>{locked_balance:,} Toman is locked for open order ({oids_str}) — Available: {available_balance:,} Toman.</i>"

    shortage_plan = compute_shortage_topup_plan(available_balance, final_price, configs_pool.get('price_settings', {}))
    keyboard = get_purchase_keyboard(vol, days, lang)
    if shortage_plan:
        chg_amt = shortage_plan['charge_amount']
        shortage_btn_txt = (
            f"⚡ پرداخت مابقی ({chg_amt:,} تومان) کارت به کارت"
            if lang == "fa"
            else f"⚡ Pay Remaining ({chg_amt:,} T) by Card"
        )
        if shortage_plan['surplus'] > 0:
            if lang == "fa":
                text += f"\nℹ️ <i>به‌دلیل حداقل واریز، پرداخت کسری <b>{chg_amt:,} تومان</b> است (+{shortage_plan['surplus']:,} تومان مازاد در کیف پول می‌ماند).</i>"
            else:
                text += f"\nℹ️ <i>Due to minimum transfer, remaining payment is <b>{chg_amt:,} T</b> (+{shortage_plan['surplus']:,} T saved in wallet).</i>"
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(
                text=shortage_btn_txt,
                callback_data="pay_shortage_card",
                style="success",
            )]] + list(keyboard.inline_keyboard)
        )
    
    await safe_edit_or_send_text(
        callback,
        text,
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )
    
    debug_coupon_state(user_id, "buy_service_end")
    
    await safe_answer(callback)


@router.callback_query(F.data == "vol_down")
async def vol_down(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = get_user(user_id)
    lang = user.get('lang', 'fa')
    vol = user.get('volume', 1)
    if vol > 1:
        update_user(user_id, 'volume', vol - 1)
        logger.debug(f"User {user_id} reduced the volume: {vol} -> {vol-1}")
        await buy_service(callback)
    else:
        await callback.answer(t('minimum_volume_is_1_gb_9c04cdccbc', lang), show_alert=True)


@router.callback_query(F.data == "vol_up")
async def vol_up(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = get_user(user_id)
    lang = user.get('lang', 'fa')
    vol = user.get('volume', 1)
    if vol < 100:
        update_user(user_id, 'volume', vol + 1)
        logger.debug(f"User {user_id} increased the volume: {vol} -> {vol+1}")
        await buy_service(callback)
    else:
        await callback.answer(t('maximum_volume_is_100_gb_e526281e2a', lang), show_alert=True)


@router.callback_query(F.data == "day_down")
async def day_down(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = get_user(user_id)
    lang = user.get('lang', 'fa')
    days = user.get('days', 30)
    if days > 30:
        update_user(user_id, 'days', days - 15)
        logger.debug(f"User {user_id} reduced the days: {days} -> {days-15}")
        await buy_service(callback)
    else:
        await callback.answer(t('minimum_duration_is_30_days_ec62f2c52e', lang), show_alert=True)


@router.callback_query(F.data == "day_up")
async def day_up(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = get_user(user_id)
    lang = user.get('lang', 'fa')
    days = user.get('days', 30)
    if days < 365:
        update_user(user_id, 'days', days + 15)
        logger.debug(f"User {user_id} increased the days: {days} -> {days+15}")
        await buy_service(callback)
    else:
        await callback.answer(t('maximum_duration_is_365_days_ecb47da82a', lang), show_alert=True)


@router.callback_query(F.data == "pay_card")
async def pay_card(callback: CallbackQuery):
    """پرداخت با کارت بانکی - نسخه کامل با پشتیبانی از تمدید"""
    user_id = callback.from_user.id
    logger.info(f"🔍 [pay_card] starting for user {user_id}")
    debug_coupon_state(user_id, "pay_card_start")
    if user_id in BLACKLIST:
        await notify_blacklisted_user(user_id)
        await callback.answer(t('access_blocked_96a5fa848b', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    if not await check_membership(user_id):
        lang = get_user(user_id).get('lang', 'fa')
        await callback.answer(t('please_verify_your_membershi_28b48b1f0b', lang), show_alert=True)
        return
    if not await check_shop_status_and_notify(user_id, callback):
        return
    user = get_user(user_id)
    lang = user.get('lang', 'fa')

    order_id = 0
    order = None
    final_price = 0
    new_state: Optional[dict] = None
    handled_free = False
    closed_ids: List[int] = []

    try:
        async with payment_guard.lock_user(user_id):
            current_user_state = user_states.get(user_id, {})
            if not is_valid_checkout_state(current_user_state):
                logger.warning(f"⚠️ [pay_card] Payment rejected; purchase state is invalid or stale (user {user_id})")
                await reject_expired_checkout(callback, lang)
                return

            # Invalidate payment_ready immediately to eliminate double-click duplicates
            current_user_state.pop('payment_ready', None)
            save_coupon_to_user_db(user_id)

            is_extend = current_user_state.get('is_extend', False)
            extend_order_id = current_user_state.get('extend_order_id')
            current_volume = current_user_state.get('current_volume', 0)
            current_days = current_user_state.get('current_days', 0)

            full_state = current_user_state

            logger.info(f"🔍 [pay_card] complete STATE: {current_user_state}")
            logger.info(f"🔍 [pay_card] is_extend={is_extend}, extend_order_id={extend_order_id}")

            coupon_code = full_state.get('coupon_code')
            coupon_discount = full_state.get('coupon_discount')
            coupon_applied = full_state.get('coupon_applied', False)

            logger.info(f"🔍 [pay_card] extracted coupon: code={coupon_code}, applied={coupon_applied}, discount={coupon_discount}")
            is_ready_package = full_state.get('is_ready_package', False)
            if is_ready_package:
                vol = full_state.get('volume', 1)
                days = full_state.get('days', 30)
                final_price = full_state.get('price', 0)
                original_price = full_state.get('original_price', 0)
                discount_percent = full_state.get('discount_percent', 0)
                discount_source = full_state.get(
                    'discount_source',
                    'coupon' if (coupon_applied and coupon_code and discount_percent > 0) else 'none'
                )
                inbound_ids = full_state.get('inbound_ids', [])
                if not isinstance(inbound_ids, list):
                    inbound_ids = [inbound_ids] if inbound_ids else []
                category_id = full_state.get('category_id')
                package_id = full_state.get('package_id')

                category_name = full_state.get('category_name', '') or ''
                category_name_en = full_state.get('category_name_en', '') or ''

                if (not category_name or not category_name_en) and category_id:
                    for cat in READY_PACKAGES.get('categories', []):
                        if cat.get('id') == category_id:
                            if not category_name:
                                category_name = cat.get('name') or ''
                            if not category_name_en:
                                category_name_en = cat.get('name_en') or cat.get('name') or ''
                            break

                if not category_name:
                    category_name = "بسته آماده"
                if not category_name_en:
                    category_name_en = "Ready Package"

                category_display = category_name if lang == 'fa' else category_name_en
                ip_limit = full_state.get('ip_limit', 0)
                order_type = "ready_package"

                volume_display = (t('unlimited_b72dd6e126', lang)) if vol == 0 else f"{vol} GB"
                logger.info(f"📦 [pay_card] Ready-made package: {category_name} - Volume: {volume_display} - price: {final_price:,}tomans")
            else:
                vol = user.get('volume', 1)
                days = user.get('days', 30)
                original_price = calculate_price(vol, days)
                disc_info = resolve_category_package_discount(user_id, None, full_state)
                discount_percent = int(disc_info.get('discount_percent') or 0)
                discount_source = disc_info.get('discount_source', 'none')
                final_price = (
                    max(0, original_price - (original_price * discount_percent // 100))
                    if discount_percent > 0
                    else original_price
                )
                if disc_info.get('coupon_valid') and disc_info.get('coupon_code'):
                    coupon_code = disc_info['coupon_code']
                    coupon_applied = True
                    coupon_discount = disc_info.get('coupon_effective_discount', discount_percent)
                else:
                    coupon_applied = False
                order_type = "purchase"
                inbound_ids = []
                category_name = None
                category_id = None
                package_id = None
                ip_limit = 0
                if discount_percent > 0:
                    logger.info(f"🏷️ [pay_card] Discount {discount_percent}% ({discount_source}) applied: {original_price:,} → {final_price:,}")

                volume_display = (t('unlimited_b72dd6e126', lang)) if vol == 0 else f"{vol} GB"
                logger.info(f"🛒 [pay_card] Custom purchase: {vol}GB/{days}days - price: {final_price:,}tomans")

            if final_price == 0:
                handled_free = True
                logger.info(f"💰 [pay_card] Free payment for user {user_id}")
                await callback.message.edit_text(t('i18n_activating_free_service', lang))
                if is_extend and extend_order_id:
                    logger.info(f"🔄 [pay_card] Starting free renewal for order #{extend_order_id}")
                    parent_order = orders.get(str(extend_order_id))
                    if not parent_order:
                        logger.error(f"❌ [pay_card] Original order #{extend_order_id} not found")
                        await callback.message.edit_text(
                            t('error_original_order_not_fou_26c4727bb4', lang),
                            reply_markup=get_back_only_keyboard(lang)
                        )
                        return

                    _state = user_states.get(user_id, {})
                    _cat_id = _state.get('category_id') or full_state.get('category_id')
                    _cat_name = _state.get('category_name') or full_state.get('category_name')
                    _cat_name_en = _state.get('category_name_en') or full_state.get('category_name_en')
                    _pkg_id = _state.get('package_id') or full_state.get('package_id')

                    if not isinstance(inbound_ids, list):
                        inbound_ids = [inbound_ids] if inbound_ids else []

                    success = await extend_service(
                        extend_order_id, user_id, vol, days,
                        new_inbounds=inbound_ids,
                        new_ip_limit=ip_limit,
                        new_category_id=_cat_id,
                        new_category_name=_cat_name,
                        new_category_name_en=_cat_name_en,
                        new_package_id=_pkg_id,
                    )
                    if success:
                        order_id = create_order(user_id, vol, days, 0, "extend", ip_limit=ip_limit)
                        update_order(order_id,
                                    status='approved',
                                    approved_date=now_tehran().strftime("%Y-%m-%d %H:%M:%S"),
                                    payment_method='free_coupon_extend',
                                    payment_label='🎁 رایگان (تخفیف دسته)' if discount_source == 'category' else '🎁 رایگان (تمدید)',
                                    original_price=original_price,
                                    discount_percent=discount_percent,
                                    discount_source=discount_source,
                                    parent_order_id=extend_order_id,
                                    is_extend=True)
                        if is_ready_package:
                            from services.wg_panel_service import (
                                find_category_by_id as _find_cat_ext,
                                get_category_panel_type as _get_cat_panel_ext,
                                get_category_wg_config_file as _get_cat_wg_ext,
                            )
                            _ext_cat_obj = _find_cat_ext(category_id)
                            _ext_panel = full_state.get('panel_type') or (_get_cat_panel_ext(_ext_cat_obj) if _ext_cat_obj else 'xui')
                            _ext_wg_cfg = full_state.get('wg_config_file') or (_get_cat_wg_ext(_ext_cat_obj) if _ext_panel == 'wg_panel' else None)
                            update_order(order_id,
                                        category_id=category_id,
                                        category_name=category_name,
                                        category_name_en=category_name_en,
                                        package_id=package_id,
                                        inbound_id=None if _ext_panel == 'wg_panel' else inbound_ids,
                                        panel_type=_ext_panel,
                                        wg_config_file=_ext_wg_cfg)

                        if discount_source == 'coupon':
                            consume_coupon(user_id)
                        try:
                            from services.conversion_engine import finalize_conversion_on_order_approved
                            await finalize_conversion_on_order_approved(callback.bot or bot, user_id, order_id, paid_price=0)
                        except Exception as _conv_err:
                            logger.warning(f"Conversion hook warning (pay_card free extend): {_conv_err}")
                        if user_id in user_states:
                            user_states[user_id].pop('is_extend', None)
                            user_states[user_id].pop('extend_order_id', None)
                            user_states[user_id].pop('current_volume', None)
                            user_states[user_id].pop('current_days', None)
                        updated_parent = orders.get(str(extend_order_id))
                        new_volume = updated_parent.get('volume', 0) if updated_parent else current_volume + vol
                        new_days = updated_parent.get('days', 0) if updated_parent else current_days + days
                        await send_admin_notification('extend', {
                            'user_id': user_id,
                            'volume': vol,
                            'days': days,
                            'price': 0,
                            'discount_percent': discount_percent,
                            'balance_before': user.get('balance', 0),
                            'balance_after': user.get('balance', 0),
                            'order_id': order_id,
                            'payment_type': 'free_extend',
                            'payment_label': '🎁 رایگان (تمدید)',
                            'payment_emoji': '🎁',
                            'is_extend': True,
                            'parent_order_id': extend_order_id,
                            'old_volume': current_volume,
                            'old_days': current_days,
                            'new_volume': new_volume,
                            'new_days': new_days,
                            'category_name': category_name
                        })
                        try:
                            await callback.message.delete()
                        except Exception:
                            pass

                        RLM = "\u200F"
                        if lang == "fa":
                            if vol == 0:
                                vol_line = t('b_traffic_b_unlimited_e5a9561386', lang, fa_parts=lambda: (f'{RLM}',))
                            else:
                                vol_line = t('b_added_volume_b_gb_7f1d65c8dd', lang, fa_parts=lambda: (f'{RLM}', f'{vol}'))

                            text = (
                                t('b_service_extended_successfu_80e47c2bbe', lang, fa_parts=lambda: (f'{RLM}', f'{RLM}', f'{RLM}', f'{extend_order_id}', f'{vol_line}', f'{RLM}', f'{days}', f'{RLM}'))
                            )
                        else:
                            vol_line = t('b_traffic_b_unlimited_e5a9561386', lang) if vol == 0 else t('b_added_volume_b_gb_7f1d65c8dd', lang, en_parts=lambda: (f'{vol}',))
                            text = (
                                t('b_service_extended_successfu_80e47c2bbe', lang, en_parts=lambda: (f'{extend_order_id}', f'{vol_line}', f'{days}'))
                            )

                        await callback.message.answer(
                            text,
                            parse_mode=ParseMode.HTML,
                            reply_markup=get_extension_success_keyboard(extend_order_id, lang)
                        )
                        logger.info(f"✅ [pay_card] Free renewal for user {user_id} - order #{order_id}")
                        await callback.answer(t('service_extended_36fc3cd187', lang))
                        return
                    else:
                        await callback.message.edit_text(
                            t('error_extending_service_plea_855d6546d7', lang),
                            reply_markup=get_back_only_keyboard(lang)
                        )
                        return

                order_id = create_order(user_id, vol, days, 0, order_type, ip_limit=ip_limit)
                update_order(order_id,
                            status='approved',
                            approved_date=now_tehran().strftime("%Y-%m-%d %H:%M:%S"),
                            payment_method='free_coupon',
                            payment_label='🎁 رایگان (تخفیف دسته)' if discount_source == 'category' else '🎁 رایگان (کوپن)',
                            original_price=original_price,
                            discount_percent=discount_percent,
                            discount_source=discount_source)

                from services.wg_panel_service import (
                    find_category_by_id,
                    get_category_panel_type,
                    get_category_wg_config_file,
                    wg_create_order_peer,
                )
                _cat_obj = find_category_by_id(category_id) if is_ready_package else None
                _panel_type = full_state.get('panel_type') or (get_category_panel_type(_cat_obj) if _cat_obj else 'xui')
                _wg_cfg = full_state.get('wg_config_file') or (get_category_wg_config_file(_cat_obj) if _panel_type == 'wg_panel' else None)

                if is_ready_package:
                    update_order(order_id,
                                category_id=category_id,
                                category_name=category_name,
                                category_name_en=category_name_en,
                                package_id=package_id,
                                inbound_id=None if _panel_type == 'wg_panel' else inbound_ids,
                                panel_type=_panel_type,
                                wg_config_file=_wg_cfg)

                timestamp = int(datetime.now().timestamp())
                email = f"user{user_id}_{timestamp}"
                user_name = user.get('name', f'کاربر_{user_id}')

                if _panel_type == 'wg_panel':
                    ok_wg, conf_text, _ = await wg_create_order_peer(
                        order_id, user_id, vol, days, category_id=category_id, config_file=_wg_cfg
                    )
                    sub_link = conf_text if ok_wg else None
                else:
                    if is_ready_package and inbound_ids:
                        inbound_to_use = inbound_ids
                    else:
                        inbound_to_use = get_user_inbound(user_id)

                    sub_link = await xui_create_client_with_inbound(email, vol, days, user_name, user_id, inbound_to_use, ip_limit=ip_limit)

                if sub_link:
                    if _panel_type != 'wg_panel':
                        update_order(order_id, config_link=sub_link, sub_link=sub_link, email=email)
                    record_purchase(user_id, 0)
                    update_order(order_id, purchase_recorded=True)
                    if discount_source == 'coupon':
                        consume_coupon(user_id)
                    try:
                        from services.conversion_engine import finalize_conversion_on_order_approved
                        await finalize_conversion_on_order_approved(callback.bot or bot, user_id, order_id, paid_price=0)
                    except Exception as _conv_err:
                        logger.warning(f"Conversion hook warning (pay_card free new): {_conv_err}")

                    await send_config_with_qr_option(user_id, order_id, vol, days, 0, sub_link, lang)

                    if is_ready_package:
                        category_display_final = f"{category_display} - "
                    else:
                        category_display_final = ""
                    volume_display_text = format_package_volume(vol, lang)

                    text = t('b_free_service_activated_suc_6742be6139', lang, fa_parts=lambda: (f'{category_display_final}', f'{volume_display_text}', f'{days}'), en_parts=lambda: (f'{category_display_final}', f'{volume_display_text}', f'{days}'))

                    await callback.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=get_back_only_keyboard(lang))
                    logger.info(f"✅ [pay_card] Free service activated for user {user_id} activated - order #{order_id}")
                    await callback.answer(t('free_service_activated_f728c97970', lang))
                    return
                else:
                    update_order(order_id, status='cancelled', delivery_status='panel_failed')
                    await callback.message.edit_text(
                        t('error_creating_service_pleas_7adc93c4dd', lang),
                        reply_markup=get_back_only_keyboard(lang)
                    )
                    return

            logger.info(f"💰 [pay_card] user {user_id} starting card payment - price: {final_price:,}tomans")

            from services.conversion_engine import (
                enforce_max_open_invoices,
                format_closed_invoices_alert,
                get_invoice_deadline_minutes,
            )
            closed_ids = enforce_max_open_invoices(user_id, max_open=2)

            if log_system:
                await log_system.log_user_action(
                    user_id,
                    "Started card payment",
                    f"Price: {final_price:,} Toman | Volume: {vol}GB | Duration: {days} days"
                )
            order_id = create_order(user_id, vol, days, final_price, order_type, ip_limit=ip_limit)

            base_order_price = final_price
            payable_amount = final_price
            discount_offset = 0

            if sms_payment_manager.is_enabled():
                try:
                    window_min = sms_payment_manager.get_window_minutes()
                    payable_amount, discount_offset = sms_payment_manager.db.reserve_unique_payable_amount(
                        order_id=order_id,
                        order_type=order_type if not is_extend else "extend",
                        user_id=user_id,
                        base_price=base_order_price,
                        window_minutes=window_min
                    )
                    final_price = payable_amount
                except Exception as e:
                    logger.error(f"❌ Error reserving custom card amount: {e}")
                    update_order(order_id, status='cancelled')
                    err_msg = (
                        t('unable_to_reserve_a_unique_p_a66aedad8b', lang)
                    )
                    await callback.answer(err_msg, show_alert=True)
                    return

            final_price = payable_amount
            dl_min = get_invoice_deadline_minutes()
            expires_iso = (now_tehran() + timedelta(minutes=dl_min)).isoformat()

            if is_ready_package:
                from services.wg_panel_service import (
                    find_category_by_id,
                    get_category_panel_type,
                    get_category_wg_config_file,
                )
                _card_cat = find_category_by_id(category_id)
                _card_panel = full_state.get('panel_type') or (get_category_panel_type(_card_cat) if _card_cat else 'xui')
                _card_wg_cfg = full_state.get('wg_config_file') or (get_category_wg_config_file(_card_cat) if _card_panel == 'wg_panel' else None)
                update_order(order_id,
                            category_id=category_id,
                            category_name=category_name,
                            category_name_en=category_name_en,
                            package_id=package_id,
                            inbound_id=None if _card_panel == 'wg_panel' else inbound_ids,
                            panel_type=_card_panel,
                            wg_config_file=_card_wg_cfg,
                            original_price=original_price,
                            discount_percent=discount_percent,
                            discount_source=discount_source,
                            base_price=base_order_price,
                            payable_amount=payable_amount,
                            discount_offset=discount_offset,
                            price=payable_amount,
                            amount=payable_amount,
                            deadline_minutes=dl_min,
                            expires_at=expires_iso,
                            status='awaiting_payment',
                            payment_method='card',
                            payment_label='💳 کارت به کارت')
            else:
                update_order(order_id,
                            original_price=original_price,
                            discount_percent=discount_percent,
                            discount_source=discount_source,
                            base_price=base_order_price,
                            payable_amount=payable_amount,
                            discount_offset=discount_offset,
                            price=payable_amount,
                            amount=payable_amount,
                            deadline_minutes=dl_min,
                            expires_at=expires_iso,
                            status='awaiting_payment',
                            payment_method='card',
                            payment_label='💳 کارت به کارت')
            if is_extend and extend_order_id:
                parent_order = orders.get(str(extend_order_id))
                if parent_order:
                    extend_kwargs = {
                        'parent_order_id': extend_order_id,
                        'is_extend': True,
                    }
                    if not is_ready_package and not inbound_ids:
                        parent_inbounds = normalize_inbound_ids(parent_order.get('inbound_id'))
                        if parent_inbounds:
                            extend_kwargs['inbound_id'] = parent_inbounds
                    update_order(order_id, **extend_kwargs)
                    logger.info(f"🔄 [pay_card] Order #{order_id} for renewal of order #{extend_order_id} created")
                else:
                    logger.warning(f"⚠️ [pay_card] Original order #{extend_order_id} not found; renewal canceled")
                    is_extend = False
                    extend_order_id = None

            logger.info(f"📝 [pay_card] order #{order_id} created - type: {order_type} - Volume: {vol}GB")
            logger.info("💳 [pay_card] payment method: card-to-card")

            order = orders.get(str(order_id))
            new_state = {
                'awaiting_receipt': True,
                'current_order_id': order_id,
                'timestamp': now_tehran_iso(),
                'payment_type': order_type,
                'final_price': final_price,
                'original_price': original_price,
                'discount_percent': discount_percent,
                'payment_method': 'card',
                'payment_label': '💳 کارت به کارت'
            }
            if coupon_applied and coupon_code:
                new_state['coupon_code'] = coupon_code
                new_state['coupon_applied'] = True
                new_state['coupon_discount'] = coupon_discount if coupon_discount else 0
                logger.info(f"🏷️ [pay_card] Coupon {coupon_code} transferred to the new state")
            if is_ready_package:
                new_state['is_ready_package'] = True
                new_state['category_id'] = category_id
                new_state['package_id'] = package_id
                new_state['inbound_id'] = inbound_ids
                new_state['category_name'] = category_name
            if is_extend and extend_order_id:
                new_state['is_extend'] = True
                new_state['extend_order_id'] = extend_order_id
                new_state['current_volume'] = current_volume
                new_state['current_days'] = current_days
                logger.info(f"🔄 [pay_card] Renewal information transferred to the new state: order_id={extend_order_id}")
            elif full_state.get('is_extend', False) and full_state.get('extend_order_id'):
                new_state['is_extend'] = full_state.get('is_extend')
                new_state['extend_order_id'] = full_state.get('extend_order_id')
                new_state['current_volume'] = full_state.get('current_volume', 0)
                new_state['current_days'] = full_state.get('current_days', 0)
                logger.info(f"🔄 [pay_card] Renewal information transferred from full_state to new_state: order_id={full_state.get('extend_order_id')}")
            user_states[user_id] = new_state
    except PaymentInProgressError:
        wait_msg = (
            "⏳ درخواست پرداخت شما در حال پردازش است، لطفاً شکیبا باشید."
            if lang == "fa"
            else "⏳ Your payment is already being processed, please wait."
        )
        await safe_answer(callback, wait_msg, alert=True)
        return

    if handled_free or not order:
        return

    try:
        await send_sticker(user_id, 'payment', '💳')
    except Exception as e:
        logger.warning(f"Error sending sticker: {e}")
        await callback.message.answer(premium_emoji('card', '💳'))

    text = build_receipt_text(order, lang, mode="card")
    card_num_copy = BANK_CARD_NUMBER.replace(' ', '').replace('-', '')

    kb_rows = [
        [InlineKeyboardButton(
            text=f"📋 {t('copy_amount_in_rial_2426b59317', lang)} ({final_price * 10:,})",
            copy_text=CopyTextButton(text=str(final_price * 10))
        )],
        [InlineKeyboardButton(
            text=f"💳 {t('copy_card_number_0a73534ca5', lang)}",
            copy_text=CopyTextButton(text=card_num_copy)
        )],
    ]
    if sms_payment_manager.is_enabled():
        kb_rows.append([InlineKeyboardButton(
            text="✅ پرداخت کردم بررسی کن" if lang == "fa" else "✅ I Paid, Verify Now",
            callback_data=f"verify_sms_pay_{order_id}",
            style="success"
        )])
    kb_rows.append([InlineKeyboardButton(
        text=f"❌ {t('cancel_payment_77ac7fd08e', lang)}",
        callback_data=f"cancel_order_{order_id}",
        style="danger"
    )])
    keyboard = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    
    payment_message = await callback.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    update_order(order_id, payment_message_id=payment_message.message_id)

    try:
        await callback.message.delete()
    except Exception:
        pass
    
    logger.info(f"✅ [pay_card] user status {user_id} set to awaiting_receipt for order #{order_id}")
    logger.info(f"🔍 [pay_card] new_state: {new_state}")
    debug_coupon_state(user_id, "pay_card_end")

    if closed_ids:
        await safe_answer(callback, format_closed_invoices_alert(closed_ids, lang, max_open=2), alert=True)
    else:
        await safe_answer(callback)


@router.callback_query(F.data.startswith("send_receipt_"))
async def send_receipt_reminder(callback: CallbackQuery):
    """آماده دریافت فیش - با استایل یکپارچه"""
    user_id = callback.from_user.id
    lang = get_user(user_id).get('lang', 'fa')
    try:
        order_id = int(callback.data.split("_")[2])
    except (ValueError, IndexError):
        await callback.answer(t('invalid_order_77d8e07d6d', lang), show_alert=True)
        return
    
    from services.conversion_engine import (
        expire_stale_open_invoices,
        format_expired_invoice_notice,
    )
    expire_stale_open_invoices(user_id)

    full_state = user_states.get(user_id, {})
    coupon_code = full_state.get('coupon_code')
    coupon_discount = full_state.get('coupon_discount')
    coupon_applied = full_state.get('coupon_applied', False)
    
    order = orders.get(str(order_id))
    if order and (order.get('user_id') == user_id or user_id == ADMIN_ID_INT):
        c_reason = order.get('cancelled_reason')
        if order.get('status') == 'cancelled' and c_reason in ('timeout_expired', 'max_open_invoices'):
            await callback.answer(
                format_expired_invoice_notice(order_id, c_reason, lang, html_bold=False),
                show_alert=True,
            )
            return
    if not order or (order.get('user_id') != user_id and user_id != ADMIN_ID_INT) or order.get('status') != 'awaiting_payment':
        await callback.answer(t('invalid_order_77d8e07d6d', lang), show_alert=True)
        return
    
    user_states[user_id] = {
        'awaiting_receipt': True,
        'current_order_id': order_id,
        'timestamp': now_tehran_iso()
    }
    
    if coupon_applied and coupon_code:
        user_states[user_id]['coupon_code'] = coupon_code
        user_states[user_id]['coupon_applied'] = True
        user_states[user_id]['coupon_discount'] = coupon_discount if coupon_discount else 0
    
    try:
        await callback.message.delete()
    except Exception:
        pass
    
    text = build_receipt_text(order, lang, mode="reminder")
    
    cancel_btn = t('cancel_4197bafba5', lang)
    kb_rows = []
    if sms_payment_manager.is_enabled():
        kb_rows.append([InlineKeyboardButton(
            text="✅ پرداخت کردم بررسی کن" if lang == "fa" else "✅ I Paid, Verify Now",
            callback_data=f"verify_sms_pay_{order_id}",
            style="success",
        )])
    kb_rows.append([InlineKeyboardButton(text=cancel_btn, callback_data=f"cancel_order_{order_id}", style="danger")])
    
    current_bot = bot or get_bot() or callback.bot
    await current_bot.send_message(
        user_id,
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows)
    )
    
    await safe_answer(callback)


@router.callback_query(F.data.startswith("cancel_order_"))
async def cancel_order_direct(callback: CallbackQuery):
    """انصراف مستقیم از سفارش توسط کاربر - کوپن باقی می‌ماند"""
    if callback.data.startswith("cancel_order_admin_"):
        logger.debug(f"⏩ Callback cancel_order_admin routed to the admin handler: {callback.data}")
        await cancel_order_admin(callback)
        return
    
    user_id = callback.from_user.id
    lang = get_user(user_id).get('lang', 'fa')
    parts = callback.data.split("_")
    
    if len(parts) < 3:
        await callback.answer(t('i18n_invalid_callback_format', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    try:
        order_id = int(parts[2])
    except ValueError:
        await callback.answer(t('i18n_order_process_error', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    user_state = user_states.get(user_id, {})
    coupon_code = user_state.get('coupon_code')
    coupon_discount = user_state.get('coupon_discount')
    coupon_applied = user_state.get('coupon_applied', False)
    
    has_real_coupon = bool(coupon_applied and coupon_code)
    
    logger.info(f"🔍 [cancel_order_direct] coupon: code={coupon_code}, applied={coupon_applied}, has_real={has_real_coupon}")
    
    order = orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_process_error', lang), show_alert=True)
        return

    if order.get('user_id') != user_id and user_id != ADMIN_ID_INT:
        logger.warning(f"Unauthorized cancel_order attempt: user {user_id} tried to cancel order #{order_id} of user {order.get('user_id')}")
        await callback.answer("⛔", show_alert=True)
        return

    if order.get('status') in ['pending', 'pending_balance_charge']:
        await callback.answer(t('your_receipt_has_been_submit_8f52c3371d', lang), show_alert=True)
        return
    
    if order.get('status') == 'awaiting_payment':
        update_order(order_id, status='cancelled')
        try:
            sms_payment_manager.db.cancel_reservation(order_id, order.get('type', 'purchase'))
        except Exception:
            pass
        logger.info(f"Order #{order_id} canceled by the user")
        
        if log_system:
            await log_system.log_user_action(
                user_id,
                "Cancelled order",
                f"Order #{order_id} was cancelled"
            )
        
        await callback.answer(t('order_cancelled_successfully_2dcc7269f4', lang, fa_parts=lambda: (f'{order_id}',), en_parts=lambda: (f'{order_id}',)), show_alert=True)
    else:
        await callback.answer(t('this_order_cannot_be_cancell_8b13c665bb', lang), show_alert=True)
        return
    
    # ✅ پاک کردن state
    if user_id in user_states:
        user_states.pop(user_id, None)
    
    # ✅ بازیابی کوپن فقط اگه واقعاً وجود داشت
    if has_real_coupon:
        user_states[user_id] = {
            'coupon_code': coupon_code,
            'coupon_discount': coupon_discount if coupon_discount else 0,
            'coupon_applied': True
        }
        logger.info(f"🏷️ [cancel_order_direct] Coupon {coupon_code} for user {user_id} preserved")
        save_coupon_to_user_db(user_id)
    
    is_admin = (user_id == ADMIN_ID_INT)
    
    text = (
        t('payment_cancelled_54c880919a', lang, fa_parts=lambda: (f"{premium_emoji('danger', '❌')}",), en_parts=lambda: (f"{premium_emoji('danger', '❌')}",))
    )

    try:
        await callback.message.edit_text(
            text,
            reply_markup=get_main_keyboard(is_admin, lang, user_id)
        )
    except Exception as e:
        logger.debug(f"Failed to edit message in cancel_order_direct, sending new: {e}")
        try:
            await callback.message.delete()
        except Exception:
            pass
        await callback.message.answer(
            text,
            reply_markup=get_main_keyboard(is_admin, lang, user_id)
        )
    
    await safe_answer(callback)
