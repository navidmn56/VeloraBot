"""
routers/admin_orders.py
-----------------------
ماژول مدیریت و تایید سفارشات ادمین (فاز ۳.۴)
شامل:
- تایید نهایی بسته آماده و سرویس سفارشی (confirm_approve_package, confirm_approve_with_inbound)
- انتخاب اینباند برای سفارش (select_inbound_for_order)
- رد رسید و سفارش (reject_receipt, reject_direct, reject_order)
- تایید مستقیم سفارش (approve_direct, approve_order, fulfill_vpn_order)
- مشاهده سفارش و فیش واریزی (view_order, view_receipt, admin_orders)
- لغو سفارش توسط ادمین و بازگشت وجه (cancel_order_admin, confirm_cancel_order_admin)
- ابزارهای نام دسته و بک‌فیل (get_order_category_name, backfill_order_category)
"""

import html
import logging
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple

from aiogram import Bot, Router, F
from aiogram.enums import ParseMode
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup

from config import SENAI_PANEL_ENABLED, is_senai_panel_enabled
from core.state_stores import CONFIG_LINKS_CACHE, user_states
from database import (
    orders,
    configs_pool,
    READY_PACKAGES,
    DB_FILES,
    save_json,
    update_order,
    now_tehran,
    now_tehran_iso,
    get_valid_orders,
)
from user_manager import (
    get_user,
    update_user,
    get_admin_id_int,
    consume_coupon,
    COUPONS,
    add_balance,
    release_coupon_on_cancel,
)
from routers.payments import approve_receipt, get_user_display_name
from routers.orders import extend_service, create_client_in_panel
from routers.configs_view import send_config_with_qr_option
from routers.admin_test import save_user_inbound_selection
from routers.support import handle_chat_message
from routers.admin_tools import admin_chat_reply, sync_user_configs
from services.panel_api import (
    xui_create_client_with_inbound,
    xui_get_client_info,
    xui_get_client_traffic,
    xui_reset_client_traffic,
    xui_update_client_fields,
    xui_get_client_online_status,
    xui_get_client_ips,
    xui_clear_client_ips,
    xui_get_client_hwids,
    xui_delete_client_hwid,
    xui_clear_client_hwids,
    get_order_admin_ip_cap,
    get_order_admin_hwid_cap,
    get_order_client_email,
    get_user_inbound,
    filter_valid_inbounds,
    get_client_inbounds,
    normalize_inbound_ids,
    resolve_order_inbounds,
)
from strings import t
from text_utils import (
    format_jalali_datetime,
    format_online_status_line,
    normalize_text,
    parse_tehran_datetime,
)
from utils.filters import IsAdmin
from utils.guards import admin_only
from utils.helpers import (
    premium_emoji,
    safe_answer,
    safe_html,
    safe_edit_message,
    safe_edit_or_send_text,
)
from utils.payment_guard import order_guard, PaymentInProgressError

logger = logging.getLogger(__name__)

router = Router(name="admin_orders")

ADMIN_ID_INT = get_admin_id_int()

# ---------------------------------------------------------------------------
# Bot Reference & Proxy
# ---------------------------------------------------------------------------
_bot: Optional[Bot] = None

def set_bot(b: Bot):
    global _bot
    _bot = b

class _AdminOrdersBotProxy:
    def __getattr__(self, name):
        if _bot is not None:
            return getattr(_bot, name)
        import main
        main_bot = getattr(main, "bot", None)
        if main_bot is not None:
            return getattr(main_bot, name)
        raise RuntimeError("Bot instance not set in routers.admin_orders")

bot = _AdminOrdersBotProxy()

# ---------------------------------------------------------------------------
# Late-binding Proxies for functions still in main.py
# ---------------------------------------------------------------------------
async def send_admin_notification(*args, **kwargs):
    import main
    if hasattr(main, "send_admin_notification"):
        return await main.send_admin_notification(*args, **kwargs)

def build_receipt_text(*args, **kwargs):
    import main
    if hasattr(main, "build_receipt_text"):
        return main.build_receipt_text(*args, **kwargs)

def get_extension_success_keyboard(*args, **kwargs):
    import main
    if hasattr(main, "get_extension_success_keyboard"):
        return main.get_extension_success_keyboard(*args, **kwargs)


def _cancel_sms_reservation_safe(order_id: int) -> None:
    """لغو ایمن رزرو مبلغ یکتای پیامکی برای سفارش در صورت وجود."""
    try:
        from sms_payment_system import sms_payment_manager
        sms_payment_manager.db.cancel_reservation(order_id)
    except Exception as e:
        logger.debug(f"Could not cancel SMS reservation for order #{order_id}: {e}")


def _is_order_already_delivered(order: Optional[dict]) -> bool:
    """بررسی اینکه آیا سفارش واقعاً تحویل داده شده است (جلوگیری از دور زدن تلاش مجدد)."""
    if not isinstance(order, dict):
        return False
    if order.get("delivery_status") == "delivered":
        return True
    if order.get("status") != "approved":
        return False
    if order.get("type") == "balance_charge":
        return True
    is_extend = bool(order.get("is_extend")) or order.get("type") == "extend" or order.get("parent_order_id") is not None
    if is_extend:
        return order.get("new_days") is not None
    return bool(order.get("config_link") or order.get("sub_link") or order.get("wg_config_text"))

def get_feedback_keyboard(*args, **kwargs):
    import main
    if hasattr(main, "get_feedback_keyboard"):
        return main.get_feedback_keyboard(*args, **kwargs)

async def check_referral_bonus(*args, **kwargs):
    import main
    if hasattr(main, "check_referral_bonus"):
        return await main.check_referral_bonus(*args, **kwargs)

async def update_user_receipt_review_status(*args, **kwargs):
    import main
    if hasattr(main, "update_user_receipt_review_status"):
        return await main.update_user_receipt_review_status(*args, **kwargs)

async def send_sticker(*args, **kwargs):
    import main
    if hasattr(main, "send_sticker"):
        return await main.send_sticker(*args, **kwargs)

async def block_unauthorized(*args, **kwargs):
    import main
    if hasattr(main, "block_unauthorized"):
        return await main.block_unauthorized(*args, **kwargs)
    return False

class _CustomLoggerProxy:
    @staticmethod
    def log_event(*args, **kwargs):
        import main
        if hasattr(main, "CustomLogger"):
            return main.CustomLogger.log_event(*args, **kwargs)
        logger.info(f"CustomLogger event: {args} {kwargs}")

CustomLogger = _CustomLoggerProxy()

class _AdminOrdersLogSystemProxy:
    def __getattr__(self, name):
        import main
        ls = getattr(main, "log_system", None)
        if ls is not None:
            return getattr(ls, name)
        async def _noop(*args, **kwargs):
            return None
        return _noop
    def __bool__(self):
        import main
        return bool(getattr(main, "log_system", None))

log_system = _AdminOrdersLogSystemProxy()

# ---------------------------------------------------------------------------
# Admin Orders Handlers & Operations
# ---------------------------------------------------------------------------
@router.callback_query(F.data.startswith("confirm_approve_package_"))
@admin_only
async def confirm_approve_package(callback: CallbackQuery):
    """تایید نهایی بسته آماده - با تشخیص کامل تمدید و فیلتر اینباندها"""
    lang = get_user(callback.from_user.id).get('lang', 'fa')

    try:
        oid = int(callback.data.split("_")[3])
    except Exception:
        await callback.answer(t('i18n_process_error', lang), show_alert=True)
        return

    try:
        async with order_guard.lock_order(oid):
            return await _confirm_approve_package_impl(callback, oid)
    except PaymentInProgressError:
        logger.warning(f"⚠️ Order #{oid} package approval already in progress! Blocking duplicate call.")
        msg = (
            "⏳ این سفارش در حال حاضر در حال پردازش و تایید است..."
            if lang == "fa"
            else "⏳ This order is already being processed and approved..."
        )
        return await callback.answer(msg, show_alert=True)


async def _confirm_approve_package_impl(callback: CallbackQuery, oid: int):
    lang = get_user(callback.from_user.id).get('lang', 'fa')

    order = orders.get(str(oid))
    if not order:
        return await callback.answer(t('i18n_order_not_found', lang), show_alert=True)

    # ✅ بررسی وضعیت قبلی سفارش
    current_status = order.get('status')
    
    if current_status == 'approved':
        logger.warning(f"⚠️ Order #{oid} was already approved!")
        await callback.answer("⚠️ این سفارش قبلاً تایید شده است!", show_alert=True)
        try:
            await callback.message.delete()
        except Exception:
            pass
        return
    
    if current_status in ['rejected', 'cancelled', 'deleted']:
        logger.warning(f"⚠️ Order #{oid} was already rejected/canceled! Status: {current_status}")
        await callback.answer("⚠️ این سفارش قبلاً رد یا لغو شده است!", show_alert=True)
        try:
            await callback.message.delete()
        except Exception:
            pass
        return
    
    if order.get('is_extend'):
        if order.get('new_volume') and order.get('new_days'):
            logger.warning(f"⚠️ Renewal for order #{oid} has already been completed!")
            await callback.answer("⚠️ این تمدید قبلاً انجام شده است!", show_alert=True)
            try:
                await callback.message.delete()
            except Exception:
                pass
            return
    
    if not order.get('is_extend'):
        if order.get('config_link') or order.get('email'):
            logger.warning(f"⚠️ Order #{oid} has already been processed!")
            await callback.answer("⚠️ این سفارش قبلاً پردازش شده است!", show_alert=True)
            try:
                await callback.message.delete()
            except Exception:
                pass
            return
    
    parent_order_id = order.get('parent_order_id')
    if parent_order_id:
        for existing_oid, existing_order in orders.items():
            if str(existing_oid) != str(oid):
                if (existing_order.get('is_extend') and 
                    existing_order.get('parent_order_id') == parent_order_id and
                    existing_order.get('status') == 'approved' and
                    existing_order.get('new_volume')):
                    
                    approved_date_str = existing_order.get('approved_date', '')
                    if approved_date_str:
                        try:
                            approved_date = datetime.strptime(approved_date_str, "%Y-%m-%d %H:%M:%S")
                            ref_now = now_tehran().replace(tzinfo=None)
                            elapsed = (ref_now - approved_date).total_seconds()
                            
                            if 0 <= elapsed < 300:  # 5 دقیقه
                                await callback.answer(
                                    f"⚠️ این سرویس {int(elapsed)} ثانیه پیش تمدید شده است! لطفاً چند لحظه صبر کنید.",
                                    show_alert=True
                                )
                                return
                        except Exception as e:
                            logger.warning(f"Error parsing date: {e}")
    
    # ==================== ادامه کد اصلی ====================
    uid = order['user_id']
    vol = order.get('volume', 0)
    days = order.get('days', 30)
    price = order.get('price', 0)
    ip_limit = order.get('ip_limit', 0)
    is_extend = parent_order_id is not None
    user_state = user_states.get(uid, {})
    
    parent_order_id = order.get('parent_order_id')
    is_extend = order.get('is_extend', False) or (parent_order_id is not None)
    
    if not is_extend:
        user_state = user_states.get(uid, {})
        is_extend = user_state.get('is_extend', False)
        if is_extend and not parent_order_id:
            parent_order_id = user_state.get('extend_order_id')
    
    logger.info(f"🔍 [confirm_approve_package] is_extend={is_extend}, parent_order_id={parent_order_id}")
    
    payment_method = order.get('payment_method', 'unknown')
    order_type = order.get('type', 'purchase')
    
    PAYMENT_METHODS = {
        'card': {'label': '💳 کارت به کارت', 'emoji': '💳', 'type': 'card'},
        'awaiting_payment': {'label': '💳 کارت به کارت', 'emoji': '💳', 'type': 'card'},
        'receipt': {'label': '💳 کارت به کارت', 'emoji': '💳', 'type': 'card'},
        'balance': {'label': '💰 موجودی حساب', 'emoji': '💰', 'type': 'balance'},
        'balance_pool': {'label': '💰 موجودی حساب', 'emoji': '💰', 'type': 'balance'},
        'balance_extend': {'label': '🔄 موجودی (تمدید)', 'emoji': '🔄', 'type': 'balance_extend'},
        'balance_pool_extend': {'label': '🔄 موجودی (تمدید)', 'emoji': '🔄', 'type': 'balance_extend'},
        'free_coupon': {'label': '🎁 کوپن تخفیف', 'emoji': '🎁', 'type': 'free'},
        'free_coupon_extend': {'label': '🎁 کوپن تخفیف (تمدید)', 'emoji': '🎁', 'type': 'free_extend'},
        'test': {'label': '🧪 تست رایگان', 'emoji': '🧪', 'type': 'test'},
    }
    
    payment_info = PAYMENT_METHODS.get(payment_method, {'label': '❓ نامشخص', 'emoji': '❓', 'type': 'unknown'})
    
    if payment_method == 'unknown' or not payment_method:
        user_state_payment = user_states.get(uid, {})
        payment_type_from_state = user_state_payment.get('payment_type', '')
        
        if payment_type_from_state == 'balance':
            payment_info = {'label': '💰 موجودی حساب', 'emoji': '💰', 'type': 'balance'}
        elif payment_type_from_state in ['card', 'awaiting_payment']:
            payment_info = {'label': '💳 کارت به کارت', 'emoji': '💳', 'type': 'card'}
        elif payment_type_from_state == 'ready_package':
            payment_info = {'label': '📦 بسته آماده', 'emoji': '📦', 'type': 'ready_package'}
        elif payment_type_from_state == 'test':
            payment_info = {'label': '🧪 تست رایگان', 'emoji': '🧪', 'type': 'test'}
    
    if is_extend:
        if payment_info['type'] == 'balance':
            payment_info = {'label': '🔄 موجودی (تمدید)', 'emoji': '🔄', 'type': 'balance_extend'}
        elif payment_info['type'] == 'card':
            payment_info = {'label': '💳 کارت (تمدید)', 'emoji': '💳', 'type': 'card_extend'}
        elif payment_info['type'] == 'free':
            payment_info = {'label': '🎁 کوپن (تمدید)', 'emoji': '🎁', 'type': 'free_extend'}
    
    payment_label = payment_info['label']
    payment_emoji = payment_info['emoji']
    payment_type = payment_info['type']
    
    logger.info(f"💳 [confirm_approve_package] payment method: {payment_method} → {payment_type} ({payment_label})")
    
    # ============================================================
    # ✅ جمع‌آوری selected_inbounds با اولویت‌بندی صحیح (ویرایش ادمین → سفارش → دسته → والد → کاربر → پیش‌فرض)
    # ============================================================
    selected_inbounds, _inb_src = resolve_order_inbounds(order)
    logger.info(f"📡 [confirm_approve_package] Resolved inbounds (source={_inb_src}): {selected_inbounds}")

    from services.wg_panel_service import is_wg_panel_order
    _pkg_parent = orders.get(str(order.get('parent_order_id'))) if order.get('parent_order_id') else None
    is_wg_order = is_wg_panel_order(order) or is_wg_panel_order(_pkg_parent)
    if is_wg_order:
        selected_inbounds = []
    else:
        if _inb_src == 'admin_override' and not selected_inbounds:
            await callback.answer(
                "❌ هیچ اینباندی برای این سفارش انتخاب نشده است! لطفاً ابتدا از «انتخاب اینباند» اینباندها را انتخاب کنید.",
                show_alert=True
            )
            return

        # ✅ ✅ ✅ فیلتر اینباندهای نامعتبر
        selected_inbounds = await filter_valid_inbounds(selected_inbounds)

        if not selected_inbounds:
            if _inb_src in ('admin_override', 'category', 'order'):
                await callback.answer(
                    "❌ اینباندهای تعریف‌شده برای این سفارش/دسته روی پنل فعال نیستند! لطفاً از «انتخاب اینباند» بررسی کنید.",
                    show_alert=True
                )
                return
            default_ids = configs_pool.get('default_inbound_ids', [])
            selected_inbounds = await filter_valid_inbounds(default_ids)

            if not selected_inbounds:
                await callback.answer(
                    "❌ هیچ اینباند معتبری یافت نشد! لطفاً ابتدا اینباندها را بررسی کنید.",
                    show_alert=True
                )
                return
    
    logger.info(f"📡 [confirm_approve_package] final filtered inbounds: {selected_inbounds}")
    
    # ✅ category_name با fallback
    category_name = order.get('category_name')
    if not category_name or not str(category_name).strip():
        category_name = get_order_category_name(order, lang)
        if category_name:
            try:
                backfill_order_category(oid)
            except Exception:
                pass

    if not category_name:
        category_name = t('ready_package_272798b27e', lang)

    user_info = get_user(uid)
    user_name = user_info.get('name', f'کاربر_{uid}')
    balance = user_info.get('balance', 0)
    user_name_escaped = html.escape(user_name)
    category_name_escaped = html.escape(category_name)
    
    lang = user_info.get('lang', 'fa')
    
    logger.info(f"📦 [confirm_approve_package] order #{oid} - user: {uid} - renewal: {is_extend} - parent_order_id: {parent_order_id}")
    logger.info(f"📦 [confirm_approve_package] Volume: {vol}GB - Duration: {days}days - price: {price:,}tomans")
    logger.info(f"💳 [confirm_approve_package] payment method: {payment_label}")
    
    await safe_edit_message(
        callback,
        f"⏳ در حال پردازش بسته #{oid}...",
        reply_markup=None
    )
    
    try:
        if order_type in ['ready_package', 'category_purchase']:
            backfill_order_category(oid)
            order = orders.get(str(oid))
    except Exception as e:
        logger.warning(f"Error in backfill: {e}")
    
    # ✅✅✅ اینباندهای فیلترشده رو توی سفارش ذخیره کن
    update_order(
        oid,
        status='approved',
        approved_date=now_tehran().strftime("%Y-%m-%d %H:%M:%S"),
        inbound_id=selected_inbounds
    )
    _cancel_sms_reservation_safe(oid)
    await update_user_receipt_review_status(order, 'approved')
    
    await check_referral_bonus(uid)
    if order.get('discount_source') == 'coupon':
        coupon_consumed = consume_coupon(uid)
    else:
        coupon_consumed = False
        logger.info(f"🏷️ Coupon NOT consumed for order #{oid} (discount_source={order.get('discount_source')})")
    
    if coupon_consumed:
        logger.info(f"🏷️ Coupon for order #{oid} consumed")
    else:
        logger.info(f"ℹ️ No coupon for order #{oid} did not exist or was already consumed")
    
    # ==================== بخش تمدید ====================
    if is_extend and parent_order_id:
        logger.info(f"🔄 [confirm_approve_package] Starting service renewal #{parent_order_id} with package #{oid}")
        
        parent_order = orders.get(str(parent_order_id))
        if parent_order:
            old_volume = parent_order.get('volume', 0)
            old_days = parent_order.get('days', 0)
            old_email = parent_order.get('email', '')
            old_inbound = parent_order.get('inbound_id', [])
            logger.info(f"📊 [confirm_approve_package] Original order: data={old_volume}GB, duration={old_days}days")
        else:
            logger.warning(f"⚠️ [confirm_approve_package] Original order #{parent_order_id} not found!")
            old_volume = 0
            old_days = 0
            old_email = ''
            old_inbound = []
        
        current_inbounds = []
        if old_email:
            current_inbounds = await get_client_inbounds(old_email)
            if not current_inbounds:
                current_inbounds = old_inbound if isinstance(old_inbound, list) else [old_inbound] if old_inbound else []
            logger.info(f"📡 [confirm_approve_package] User\'s current inbounds: {current_inbounds}")
        else:
            current_inbounds = get_user_inbound(uid)
            if not isinstance(current_inbounds, list):
                current_inbounds = [current_inbounds] if current_inbounds else []
            logger.info(f"📡 [confirm_approve_package] Current inbounds from user_inbound_selection: {current_inbounds}")
        
        # ✅ اینباندهای نهایی = همون فیلترشده‌ها
        final_inbounds = selected_inbounds.copy()
        
        logger.info(f"📡 [confirm_approve_package] final filtered inbounds: {final_inbounds}")
        
        if final_inbounds:
            save_user_inbound_selection(uid, final_inbounds)
            logger.info(f"📡 [confirm_approve_package] Final inbounds for user {uid} saved: {final_inbounds}")
        
        _state = user_states.get(uid, {})
        _cat_id = order.get('category_id')
        _cat_name = order.get('category_name')
        _cat_name_en = order.get('category_name_en')
        _pkg_id = order.get('package_id')
        
        if _cat_id is None:
            _cat_id = _state.get('category_id')
        if not _cat_name:
            _cat_name = _state.get('category_name')
        if not _cat_name_en:
            _cat_name_en = _state.get('category_name_en')
        if _pkg_id is None:
            _pkg_id = _state.get('package_id')
        
        if not _cat_name and _cat_id:
            for cat in READY_PACKAGES.get('categories', []):
                if cat.get('id') == _cat_id:
                    _cat_name = cat.get('name')
                    _cat_name_en = cat.get('name_en', _cat_name)
                    logger.info(f"✅ category_name recovered from READY_PACKAGES: {_cat_name}")
                    break
        
        success = await extend_service(
            parent_order_id,
            uid,
            vol,
            days,
            new_inbounds=final_inbounds,      # ✅ اینباندهای فیلترشده
            new_ip_limit=ip_limit,
            new_category_id=_cat_id,
            new_category_name=_cat_name,
            new_category_name_en=_cat_name_en,
            new_package_id=_pkg_id,
        )
        
        if success:
            updated_parent = orders.get(str(parent_order_id))
            new_volume = updated_parent.get('volume', 0) if updated_parent else old_volume + vol
            new_days = updated_parent.get('days', 0) if updated_parent else old_days + days
            
            update_order(oid,
                        new_volume=new_volume,
                        new_days=new_days,
                        old_volume=old_volume,
                        old_days=old_days,
                        parent_volume=old_volume,
                        parent_days=old_days,
                        payment_type=payment_type,
                        payment_label=payment_label,
                        inbound_id=final_inbounds)
            
            if uid in user_states:
                user_states[uid].pop('is_extend', None)
                user_states[uid].pop('extend_order_id', None)
                user_states[uid].pop('current_volume', None)
                user_states[uid].pop('current_days', None)
            
            await send_admin_notification('extend', {
                'user_id': uid,
                'volume': vol,
                'days': days,
                'price': price,
                'order_id': oid,
                'parent_order_id': parent_order_id,
                'old_volume': old_volume,
                'old_days': old_days,
                'new_volume': new_volume,
                'new_days': new_days,
                'payment_type': payment_type,
                'payment_label': payment_label,
                'payment_emoji': payment_emoji,
                'balance_before': balance,
                'balance_after': balance,
                'category_name': category_name,
                'inbound_ids': final_inbounds,
                'is_extend': True,
            })
            
            try:
                await callback.message.delete()
            except Exception:
                pass
            
            await send_sticker(uid, 'order_approved', '✅')
            try:
                from services.conversion_engine import finalize_conversion_on_order_approved
                await finalize_conversion_on_order_approved(bot, uid, oid, paid_price=price)
            except Exception as _conv_err:
                logger.warning(f"Conversion hook warning (confirm_approve_package extend): {_conv_err}")
            
            success_text = t('b_service_extended_successfu_220b88ae9b', lang)
            
            await bot.send_message(
                uid,
                success_text,
                parse_mode=ParseMode.HTML,
                reply_markup=get_extension_success_keyboard(parent_order_id, lang),
            )
            
            await callback.message.answer(
                f"✅ تمدید بسته آماده #{oid} با موفقیت انجام شد!\n{payment_emoji} {payment_label}\n📡 اینباندها: {final_inbounds}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text=t('back_to_orders_d29b01f5a2', lang),
                        callback_data="admin_orders"
                    )],
                    [InlineKeyboardButton(
                        text=t('view_user_686cebfd95', lang),
                        callback_data=f"admin_user_{uid}"
                    )]
                ])
            )
            
            logger.info(f"✅ Ready package renewal #{oid} completed successfully - original order: #{parent_order_id}")
            logger.info(f"   📊 Data: {old_volume}GB → {new_volume}GB (+{vol}GB)")
            logger.info(f"   ⏱ Duration: {old_days}days → {new_days}days (+{days}days)")
            logger.info(f"   💳 Payment method: {payment_label}")
            logger.info(f"   📡 Inbounds: {final_inbounds}")
            
            await callback.answer(t('extended_b750492d02', lang))
            return
        else:
            user = get_user(uid)
            update_user(uid, 'balance', user['balance'] + price)
            
            await safe_edit_message(
                callback,
                t('error_extending_service_bala_b1314a9a0e', lang, fa_parts=lambda: (f"{user['balance'] + price:,}", f'{payment_emoji}', f'{payment_label}'), en_parts=lambda: (f"{user['balance'] + price:,}", f'{payment_emoji}', f'{payment_label}')),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text=t('retry_5550d5f4fa', lang),
                        callback_data=f"confirm_approve_package_{oid}"
                    )],
                    [InlineKeyboardButton(
                        text=t('back_to_orders_d29b01f5a2', lang),
                        callback_data="admin_orders"
                    )]
                ])
            )
            await callback.answer("❌ خطا در تمدید", show_alert=True)
            return
    
    # ==================== بخش خرید جدید ====================
    from services.wg_panel_api import wg_is_enabled as _wg_is_enabled
    from services.wg_panel_service import (
        get_order_wg_config_file as _wg_cfg_for_order,
        wg_create_order_peer as _wg_create_order_peer,
    )
    if (is_wg_order and _wg_is_enabled()) or (not is_wg_order and is_senai_panel_enabled()):
        email = f"user{uid}_{int(datetime.now().timestamp())}"
        
        if is_wg_order:
            ok_wg, sub, wg_err = await _wg_create_order_peer(
                oid, uid, vol, days, category_id=order.get('category_id'), config_file=_wg_cfg_for_order(order)
            )
            if ok_wg:
                email = orders.get(str(oid), {}).get('wg_peer_name') or email
            else:
                logger.error(f"❌ [confirm_approve_package] WG peer create failed for #{oid}: {wg_err}")
                sub = None
        else:
            # ✅ از اینباندهای فیلترشده استفاده کن (نه چیز دیگه)
            sub = await xui_create_client_with_inbound(
                email, vol, days, user_name, uid,
                selected_inbounds,
                ip_limit=ip_limit
            )
        
        if sub:
            if is_wg_order:
                update_order(oid, payment_method=payment_method)
            else:
                update_order(oid, config_link=sub, email=email, payment_method=payment_method, inbound_id=selected_inbounds)
            
            if log_system:
                await log_system.log_config_created(uid, oid, email, vol, days)
                await log_system.log_order_approved(oid, uid, vol, days, price)
            
            try:
                await callback.message.delete()
            except Exception:
                pass
            
            await send_config_with_qr_option(uid, oid, vol, days, price, sub, lang)
            try:
                from services.conversion_engine import finalize_conversion_on_order_approved
                await finalize_conversion_on_order_approved(bot, uid, oid, paid_price=price)
            except Exception as _conv_err:
                logger.warning(f"Conversion hook warning (confirm_approve_package new): {_conv_err}")
            
            try:
                await bot.send_message(
                    uid,
                    f"{premium_emoji('star', '⭐')} {t('please_rate_our_service_e52df3f954', lang)}",
                    reply_markup=get_feedback_keyboard(oid, lang)
                )
            except Exception as e:
                logger.error(f"Error sending feedback request: {e}")
            
            if is_wg_order:
                inbound_info = f"وایرگارد ({_wg_cfg_for_order(order)})"
                link_line = f"🔒 کلاینت WG: <code>{html.escape(str(email))}</code>"
            else:
                inbound_info = f"اینباندها: {selected_inbounds if selected_inbounds else 'پیش‌فرض'}"
                link_line = f"🔗 لینک: {sub[:40]}..."
            
            success_text = f"""
✅ بسته آماده #{oid} با موفقیت تایید شد!
👤 کاربر: {user_name_escaped} ({uid})
📦 {vol}GB / {days} روز
💰 قیمت: {price:,} تومان
{payment_emoji} روش پرداخت: {payment_label}
📡 دسته: {category_name_escaped}
📡 {inbound_info}
{link_line}
"""
            
            await callback.message.answer(
                success_text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text=t('back_to_orders_d29b01f5a2', lang),
                        callback_data="admin_orders"
                    )],
                    [InlineKeyboardButton(
                        text=t('view_user_686cebfd95', lang),
                        callback_data=f"admin_user_{uid}"
                    )]
                ]),
                parse_mode=ParseMode.HTML
            )
            
            logger.info(f"✅ Ready package #{oid} approved successfully - inbounds: {selected_inbounds}")
            logger.info(f"   💳 Payment method: {payment_label}")
            
        else:
            user = get_user(uid)
            update_user(uid, 'balance', user['balance'] + price)
            
            await safe_edit_message(
                callback,
                t('error_creating_client_for_pa_8f60245c0a', lang, fa_parts=lambda: (f'{oid}', f"{user['balance'] + price:,}", f'{payment_emoji}', f'{payment_label}'), en_parts=lambda: (f'{oid}', f"{user['balance'] + price:,}", f'{payment_emoji}', f'{payment_label}')),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text=t('retry_5550d5f4fa', lang),
                        callback_data=f"confirm_approve_package_{oid}"
                    )],
                    [InlineKeyboardButton(
                        text=t('back_14968ad63f', lang),
                        callback_data="admin_orders"
                    )]
                ])
            )
            
            await callback.answer("❌ خطا در ساخت کلاینت", show_alert=True)
            return
    else:  # پنل غیرفعال
        user_states[callback.from_user.id] = {
            'awaiting_config': True,
            'order_id': oid,
            'user_id': uid,
            'volume': vol,
            'days': days,
            'price': price
        }
        
        # ✅ استفاده از safe_edit_message به جای edit_text
        await safe_edit_message(
            callback,
            f"⏳ منتظر کانفیگ از ادمین برای بسته #{oid}...\n"
            f"👤 کاربر: {user_name_escaped} ({uid})\n"
            f"📦 {vol}GB / {days} روز\n"
            f"{payment_emoji} روش پرداخت: {payment_label}\n"
            f"📡 دسته: {category_name_escaped}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=t('cancel_ed04d2e1eb', lang),
                    callback_data="admin_orders"
                )]
            ])
        )
        
        await callback.message.answer("📝 لطفاً لینک کانفیگ را برای این سفارش ارسال کنید:")
        await callback.answer("⏳ منتظر کانفیگ...")
        return
    
    await callback.answer("✅ بسته آماده تایید شد")
@router.callback_query(F.data.startswith("select_inbound_"))
@admin_only
async def select_inbound_for_order(callback: CallbackQuery):
    """انتخاب اینباند برای یک سفارش خاص"""
    
    parts = callback.data.split("_")
    
    try:
        oid = int(parts[2])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_order_process_error', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    if len(parts) < 4:
        await callback.answer(t('i18n_process_error', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    inbound_value = parts[3]
    
    order = orders.get(str(oid))
    if not order:
        await callback.answer(t('i18n_order_not_found', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    uid = order['user_id']
    
    if inbound_value == "default":
        default_id = configs_pool.get('default_inbound_id') or configs_pool.get('default_inbound_ids', [])
        norm_default = normalize_inbound_ids(default_id)
        if norm_default:
            update_order(oid, inbound_id=norm_default, inbound_override=True)
            save_user_inbound_selection(uid, norm_default)
            await callback.answer(f"✅ اینباند پیش‌فرض ({norm_default}) برای کاربر انتخاب شد", show_alert=True)
        else:
            await callback.answer("❌ اینباند پیش‌فرض تنظیم نشده است", show_alert=True)
            return
    else:
        try:
            inbound_id = int(inbound_value)
            update_order(oid, inbound_id=[inbound_id], inbound_override=True)
            save_user_inbound_selection(uid, [inbound_id])
            await callback.answer(f"✅ اینباند {inbound_id} برای کاربر انتخاب شد", show_alert=True)
        except ValueError:
            await callback.answer("❌ اینباند نامعتبر", show_alert=True)
            return
    await approve_receipt(callback, oid_override=oid)
@router.callback_query(F.data.startswith("confirm_approve_"))
@admin_only
async def confirm_approve_with_inbound(callback: CallbackQuery):
    """تایید نهایی سفارش با اینباند انتخاب شده - با تشخیص تمدید و فیلتر اینباند"""
    lang = get_user(callback.from_user.id).get('lang', 'fa')

    try:
        oid = int(callback.data.split("_")[2])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_order_process_error', lang), show_alert=True)
        return

    try:
        async with order_guard.lock_order(oid):
            return await _confirm_approve_with_inbound_impl(callback, oid)
    except PaymentInProgressError:
        logger.warning(f"⚠️ Order #{oid} inbound approval already in progress! Blocking duplicate call.")
        msg = (
            "⏳ این سفارش در حال حاضر در حال پردازش و تایید است..."
            if lang == "fa"
            else "⏳ This order is already being processed and approved..."
        )
        return await callback.answer(msg, show_alert=True)


async def _confirm_approve_with_inbound_impl(callback: CallbackQuery, oid: int):
    order = orders.get(str(oid))
    if not order:
        return await callback.answer(t('i18n_order_not_found', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)

    # ✅ جلوگیری از تایید مجدد
    if order.get('status') == 'approved':
        await callback.answer("⚠️ این سفارش قبلاً تایید شده است!", show_alert=True)
        return
    if order.get('status') in ['rejected', 'cancelled', 'deleted']:
        await callback.answer("⚠️ این سفارش قبلاً رد یا لغو شده است!", show_alert=True)
        return
    
    uid = order['user_id']
    vol = order.get('volume', 0)
    days = order.get('days', 30)
    price = order.get('price', 0)
    parent_order_id = order.get('parent_order_id')
    is_extend = parent_order_id is not None
    
    user_info = get_user(uid)
    raw_name = user_info.get('name', f'کاربر_{uid}')
    user_name_panel = raw_name          # برای کامنت پنل (خام)
    user_name = html.escape(raw_name)   # برای پیام HTML
    lang = user_info.get('lang', 'fa')
    
    logger.info(f"📝 final approval of order #{oid} - user: {uid} - {vol}GB/{days}days - amount: {price:,}tomans - renewal: {is_extend}")
    
    # ============================================================
    # ✅ فیلتر اینباندها (با اولویت سفارش/دسته/ویرایش ادمین قبل از کاربر و پیش‌فرض)
    # ============================================================
    inbound_id, _inb_src = resolve_order_inbounds(order)
    logger.info(f"📡 [confirm_approve_with_inbound] Resolved inbounds (source={_inb_src}): {inbound_id}")

    from services.wg_panel_service import is_wg_panel_order
    _inb_parent = orders.get(str(order.get('parent_order_id'))) if order.get('parent_order_id') else None
    is_wg_order = is_wg_panel_order(order) or is_wg_panel_order(_inb_parent)
    if is_wg_order:
        inbound_id = []
    else:
        if _inb_src == 'admin_override' and not inbound_id:
            await callback.answer(
                "❌ هیچ اینباندی برای این سفارش انتخاب نشده است! لطفاً ابتدا از «انتخاب اینباند» اینباندها را انتخاب کنید.",
                show_alert=True
            )
            return

        inbound_id = await filter_valid_inbounds(inbound_id)
        
        if not inbound_id:
            if _inb_src in ('admin_override', 'category', 'order'):
                await callback.answer(
                    "❌ اینباندهای تعریف‌شده برای این سفارش/دسته روی پنل فعال نیستند! لطفاً از «انتخاب اینباند» بررسی کنید.",
                    show_alert=True
                )
                return
            default_ids = configs_pool.get('default_inbound_ids', [])
            inbound_id = await filter_valid_inbounds(default_ids)
            
            if not inbound_id:
                await callback.answer(
                    "❌ هیچ اینباند معتبری یافت نشد! لطفاً ابتدا اینباندها را بررسی کنید.",
                    show_alert=True
                )
                return

    await send_sticker(uid, 'order_approved', '✅')
    
    logger.info(f"📡 [confirm_approve_with_inbound] final inbounds: {inbound_id}")
    
    # ============================================================
    # به‌روزرسانی سفارش و کوپن و رفرال
    # ============================================================
    update_order(
        oid,
        status='approved',
        approved_date=now_tehran().strftime("%Y-%m-%d %H:%M:%S"),
        inbound_id=inbound_id,   # ✅ اینباندهای فیلترشده رو ذخیره کن
    )
    _cancel_sms_reservation_safe(oid)
    await update_user_receipt_review_status(order, 'approved')
    
    if order.get('discount_source') == 'coupon':
        coupon_consumed = consume_coupon(uid)
        if coupon_consumed:
            logger.info(f"🏷️ Coupon for order #{oid} consumed")
    else:
        logger.info(f"🏷️ Coupon NOT consumed for order #{oid} (discount_source={order.get('discount_source')})")
    
    if not is_extend:
        referral_result = await check_referral_bonus(uid)
        if referral_result:
            logger.info(f"✅ Referral reward for user {uid} applied")
            if log_system:
                await log_system.log_user_action(
                    uid,
                    "Received referral reward",
                    "For purchasing the first service"
                )
    
    # ============================================================
    # بخش تمدید
    # ============================================================
    if is_extend and parent_order_id:
        await safe_edit_message(
            callback,
            f"⏳ در حال تمدید سرویس #{parent_order_id}..."
        )
        
        _state = user_states.get(uid, {})
        _cat_id = order.get('category_id') or _state.get('category_id')
        _cat_name = order.get('category_name') or _state.get('category_name')
        _cat_name_en = order.get('category_name_en') or _state.get('category_name_en')
        _pkg_id = order.get('package_id') or _state.get('package_id')
        ip_limit = order.get('ip_limit', 0)
        
        try:
            success = await extend_service(
                parent_order_id,
                uid,
                vol,
                days,
                new_inbounds=inbound_id,      # ✅ اینباندهای فیلترشده پاس بده
                new_ip_limit=ip_limit,        # ✅ ip_limit هم پاس بده
                new_category_id=_cat_id,
                new_category_name=_cat_name,
                new_category_name_en=_cat_name_en,
                new_package_id=_pkg_id,
            )
        except Exception as e:
            logger.error(f"❌ Error in extend_service: {e}", exc_info=True)
            success = False
        
        if success:
            try:
                from services.conversion_engine import finalize_conversion_on_order_approved
                await finalize_conversion_on_order_approved(bot, uid, oid, paid_price=price)
            except Exception as _conv_err:
                logger.warning(f"Conversion hook warning (confirm_approve_with_inbound extend): {_conv_err}")
            if uid in user_states:
                user_states[uid].pop('is_extend', None)
                user_states[uid].pop('extend_order_id', None)
                user_states[uid].pop('current_volume', None)
                user_states[uid].pop('current_days', None)
            
            try:
                await bot.send_message(
                    uid,
                    t('your_service_has_been_extend_c243fe1cc2', lang),
                    reply_markup=get_extension_success_keyboard(parent_order_id, lang),
                )
                logger.info(f"📨 Renewal confirmation message to user {uid} sent")
            except Exception as e:
                logger.error(f"❌ Error sending message to user {uid}: {e}")
            
            success_text = t('b_service_extended_successfu_96318ba4a3', lang, fa_parts=lambda: (f'{user_name}', f'{uid}', f'{parent_order_id}', f'{vol}', f'{days}', f'{price:,}', f"{', '.join(map(str, inbound_id))}"), en_parts=lambda: (f'{user_name}', f'{uid}', f'{parent_order_id}', f'{vol}', f'{days}', f'{price:,}', f"{', '.join(map(str, inbound_id))}"))
            
            await safe_edit_message(
                callback,
                success_text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text=t('back_to_orders_d29b01f5a2', lang),
                        callback_data="admin_orders"
                    )]
                ])
            )
            
            logger.info(f"✅ Renewal for order #{oid} completed successfully - original order: #{parent_order_id}")
            await callback.answer(t('extended_b750492d02', lang))
            return
        else:
            user = get_user(uid)
            update_user(uid, 'balance', user['balance'] + price)
            
            try:
                await bot.send_message(
                    uid,
                    t('error_extending_service_amou_50b287b7b6', lang)
                )
            except Exception:
                pass
            
            await safe_edit_message(
                callback,
                t('error_extending_service_bala_295f673b6f', lang),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text=t('back_to_orders_d29b01f5a2', lang),
                        callback_data="admin_orders"
                    )]
                ])
            )
            await callback.answer("❌ خطا در تمدید", show_alert=True)
            return
    
    # ============================================================
    # بخش خرید جدید
    # ============================================================
    from services.wg_panel_api import wg_is_enabled as _wg_is_enabled
    from services.wg_panel_service import (
        get_order_wg_config_file as _wg_cfg_for_order,
        wg_create_order_peer as _wg_create_order_peer,
    )
    if (is_wg_order and _wg_is_enabled()) or (not is_wg_order and is_senai_panel_enabled()):
        await safe_edit_message(
            callback,
            f"⏳ در حال ساخت کلاینت برای سفارش #{oid}..."
        )
        
        email = f"user{uid}_{int(datetime.now().timestamp())}"
        ip_limit = order.get('ip_limit', 0)
        
        if is_wg_order:
            ok_wg, sub, wg_err = await _wg_create_order_peer(
                oid, uid, vol, days, category_id=order.get('category_id'), config_file=_wg_cfg_for_order(order)
            )
            if ok_wg:
                email = orders.get(str(oid), {}).get('wg_peer_name') or email
            else:
                logger.error(f"❌ [confirm_approve_with_inbound] WG peer create failed for #{oid}: {wg_err}")
                sub = None
        else:
            # ✅ دیگه inbound_id رو از get_user_inbound نمی‌گیریم - همون فیلترشده استفاده می‌کنیم
            sub = await xui_create_client_with_inbound(
                email, vol, days, user_name_panel, uid,
                inbound_id, ip_limit=ip_limit
            )
        
        if sub:
            if is_wg_order:
                update_order(oid, payment_method='card')
            else:
                update_order(oid, config_link=sub, email=email, payment_method='card')
            
            if log_system:
                await log_system.log_config_created(uid, oid, email, vol, days)
                await log_system.log_order_approved(oid, uid, vol, days, price)
            
            CustomLogger.log_event(
                'ORDER_APPROVED',
                f'Order #{oid} approved - {vol}GB/{days} days - {price:,} Toman - inbound: {inbound_id or "Default"}',
                uid
            )
            
            await send_config_with_qr_option(uid, oid, vol, days, price, sub, lang)
            try:
                from services.conversion_engine import finalize_conversion_on_order_approved
                await finalize_conversion_on_order_approved(bot, uid, oid, paid_price=price)
            except Exception as _conv_err:
                logger.warning(f"Conversion hook warning (confirm_approve_with_inbound new): {_conv_err}")
            
            try:
                await bot.send_message(
                    uid,
                    f"{premium_emoji('star', '⭐')} {t('please_rate_our_service_e52df3f954', lang)}",
                    reply_markup=get_feedback_keyboard(oid, lang)
                )
            except Exception as e:
                logger.error(f"Error sending feedback request: {e}")
            
            if is_wg_order:
                inbound_info = f"وایرگارد ({_wg_cfg_for_order(order)})"
                link_line = f"🔒 کلاینت WG: <code>{html.escape(str(email))}</code>"
            else:
                inbound_info = f"اینباند: {', '.join(map(str, inbound_id)) or 'پیش‌فرض'}"
                link_line = f"🔗 لینک: {sub[:40]}..."
            
            success_text = f"""
✅ سفارش #{oid} با موفقیت تایید شد!
👤 کاربر: {user_name} ({uid})
📦 {vol}GB / {days} روز
💰 قیمت: {price:,} تومان
📡 {inbound_info}
{link_line}
"""
            
            await safe_edit_message(
                callback,
                success_text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text=t('back_to_orders_d29b01f5a2', lang),
                        callback_data="admin_orders"
                    )]
                ])
            )
            
            logger.info(f"✅ Order #{oid} approved successfully - client created")
        else:
            user = get_user(uid)
            update_user(uid, 'balance', user['balance'] + price)
            
            logger.error(f"❌ Error creating client for order #{oid}")
            if log_system:
                await log_system.log_error(
                    Exception("Failed to create client in panel"),
                    "confirm_approve_with_inbound",
                    uid
                )
            
            await safe_edit_message(
                callback,
                f"❌ خطا در ساخت کلاینت برای سفارش #{oid}\n"
                f"💰 موجودی کاربر برگشت داده شد.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text=t('retry_5550d5f4fa', lang),
                        callback_data=f"confirm_approve_{oid}"
                    )],
                    [InlineKeyboardButton(
                        text=t('back_14968ad63f', lang),
                        callback_data="admin_orders"
                    )]
                ])
            )
            
            await callback.answer("❌ خطا در ساخت کلاینت", show_alert=True)
            return
    else:
        user_states[callback.from_user.id] = {
            'awaiting_config': True,
            'order_id': oid,
            'user_id': uid,
            'volume': vol,
            'days': days,
            'price': price
        }
        
        await safe_edit_message(
            callback,
            f"⏳ منتظر کانفیگ از ادمین برای سفارش #{oid}...\n"
            f"👤 کاربر: {user_name} ({uid})\n"
            f"📦 {vol}GB / {days} روز",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=t('cancel_ed04d2e1eb', lang),
                    callback_data="admin_orders"
                )]
            ])
        )
        
        await callback.message.answer("📝 لطفاً لینک کانفیگ را برای این سفارش ارسال کنید:")
        await callback.answer("⏳ منتظر کانفیگ...")
        return
    
    await callback.answer("✅ سفارش تایید شد")




    
    
    
    
@router.callback_query(F.data.regexp(r"^reject_(?:receipt_)?\d+$"))
@admin_only(message='⛔ محدود!')
async def reject_receipt(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get('lang', 'fa')

    
    parts = callback.data.split("_")
    if len(parts) < 2:
        await callback.answer(t('i18n_invalid_data_format', lang), show_alert=True)
        return
    
    try:
        if parts[1] == 'receipt' and len(parts) > 2:
            order_id = int(parts[2])
        elif len(parts) >= 2 and parts[1].isdigit():
            order_id = int(parts[1])
        else:
            await callback.answer(t('i18n_invalid_order_id', lang), show_alert=True)
            return
    except (ValueError, IndexError):
        await callback.answer(t('i18n_order_process_error', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    order = orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        try:
            await callback.message.delete()
        except Exception:
            pass
        return
    
    # ✅ بررسی وضعیت فعلی سفارش
    current_status = order.get('status')
    
    # اگر سفارش قبلاً تایید شده باشد
    if current_status == 'approved':
        await callback.answer(
            t('i18n_receipt_already_approved_cannot_reject', lang),
            show_alert=True
        )
        try:
            await callback.message.delete()
        except Exception:
            pass
        return
    
    # اگر سفارش قبلاً رد شده باشد
    if current_status in ['rejected', 'cancelled', 'deleted']:
        await callback.answer(t('i18n_order_already_rejected_only', lang), show_alert=True)
        try:
            await callback.message.delete()
        except Exception:
            pass
        return
    
    # ✅ بررسی اینکه آیا کانفیگ ساخته شده است
    if order.get('config_link') or order.get('email'):
        await callback.answer(
            t('i18n_receipt_processed_config_exists', lang),
            show_alert=True
        )
        try:
            await callback.message.delete()
        except Exception:
            pass
        return
    
    # ✅ حالا می‌توانیم رد کنیم
    update_order(order_id, status='rejected')
    _cancel_sms_reservation_safe(order_id)
    await update_user_receipt_review_status(order, 'rejected')
    user_id = order['user_id']
    user_lang = order.get('receipt_status_lang') or get_user(user_id).get('lang', 'fa')
    await send_sticker(user_id, 'order_rejected', '😭')
    rejection_text = (
        t('b_receipt_for_order_was_reje_641b06a5d2', user_lang, fa_parts=lambda: (f'{order_id}',), en_parts=lambda: (f'{order_id}',))
    )
    try:
        await bot.send_message(
            user_id,
            rejection_text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=t('main_menu_0cdd07a7cc', user_lang),
                    callback_data="back_to_main",
                )
            ]]),
        )
    except Exception as e:
        logger.error(
            'Failed to send the receipt-rejection message for order #%s to user %s: %s',
            order_id,
            user_id,
            e,
            exc_info=True,
        )
    
    if log_system:
        await log_system.log_order_rejected(order_id, order['user_id'], "Invalid receipt")
    
    CustomLogger.log_event('ORDER_REJECTED', f'Order #{order_id} was rejected by an admin', order['user_id'])
    
    # ✅ حذف پیام از چت ادمین
    try:
        await callback.message.delete()
    except Exception as e:
        logger.error(f"Error deleting message: {e}")
        try:
            if callback.message.photo:
                await callback.message.edit_caption(
                    caption=t('i18n_receipt_rejected_admin_caption', lang, fa_parts=lambda: (callback.message.caption, now_tehran().strftime('%H:%M:%S')), en_parts=lambda: (callback.message.caption, now_tehran().strftime('%H:%M:%S'))),
                    parse_mode=ParseMode.HTML,
                    reply_markup=None
                )
            else:
                await callback.message.edit_text(
                    t('i18n_receipt_rejected_admin_caption', lang, fa_parts=lambda: (callback.message.text, now_tehran().strftime('%H:%M:%S')), en_parts=lambda: (callback.message.text, now_tehran().strftime('%H:%M:%S'))),
                    parse_mode=ParseMode.HTML,
                    reply_markup=None
                )
        except Exception:
            pass
    
    await callback.answer(t('i18n_order_rejected_and_message_deleted', lang))

@router.callback_query(F.data == "admin_close_msg")
@admin_only(answer_on_denied=False)
async def admin_close_msg(callback: CallbackQuery):
    try:
        await callback.message.delete()
    except Exception:
        pass
    await safe_answer(callback)
    
    
@router.callback_query(F.data.startswith("approve_direct_"))
@admin_only(message='⛔ دسترسی محدود!', return_answer=False)
async def approve_direct(callback: CallbackQuery):
    """تایید مستقیم سفارش از پیام فیش"""
    admin_lang = get_user(callback.from_user.id).get('lang', 'fa')

    try:
        order_id = int(callback.data.split("_")[2])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_order_process_error', admin_lang), show_alert=True)
        return

    try:
        async with order_guard.lock_order(order_id):
            return await _approve_direct_impl(callback, order_id)
    except PaymentInProgressError:
        logger.warning(f"⚠️ Order #{order_id} direct approval already in progress! Blocking duplicate call.")
        msg = (
            "⏳ این سفارش در حال حاضر در حال پردازش و تایید است..."
            if admin_lang == "fa"
            else "⏳ This order is already being processed and approved..."
        )
        return await callback.answer(msg, show_alert=True)


async def _approve_direct_impl(callback: CallbackQuery, order_id: int):
    admin_lang = get_user(callback.from_user.id).get('lang', 'fa')
    order = orders.get(str(order_id))

    if not order:
        await callback.answer(t('i18n_order_not_found', admin_lang), show_alert=True)
        return

    if order.get('status') == 'approved':
        await callback.answer("⚠️ این سفارش قبلاً تایید شده است!", show_alert=True)
        return
    
    user_id = order['user_id']
    volume = order['volume']
    days = order['days']
    price = order['price']
    user_info = get_user(user_id)
    user_name = user_info.get('name', f'کاربر_{user_id}')
    
    await callback.answer(t('i18n_processing_please_wait', admin_lang))
    update_order(order_id, status='approved', approved_date=now_tehran().strftime("%Y-%m-%d %H:%M:%S"))
    _cancel_sms_reservation_safe(order_id)
    await update_user_receipt_review_status(order, 'approved')
    if log_system:
        await log_system.log_order_approved(order_id, user_id)
    await check_referral_bonus(user_id)
    from services.wg_panel_api import wg_is_enabled as _wg_is_enabled
    from services.wg_panel_service import (
        get_order_wg_config_file as _wg_cfg_for_order,
        is_wg_panel_order as _is_wg_panel_order,
        wg_create_order_peer as _wg_create_order_peer,
    )
    is_wg_direct = _is_wg_panel_order(order)
    if (is_wg_direct and _wg_is_enabled()) or (not is_wg_direct and is_senai_panel_enabled()):
        timestamp = int(datetime.now().timestamp())
        email = f"user{user_id}_{timestamp}"
        if is_wg_direct:
            ok_wg, sub_link, wg_err = await _wg_create_order_peer(
                order_id, user_id, volume, days, category_id=order.get('category_id'), config_file=_wg_cfg_for_order(order)
            )
            if ok_wg:
                email = orders.get(str(order_id), {}).get('wg_peer_name') or email
            else:
                logger.error(f"❌ [approve_direct] WG peer create failed for #{order_id}: {wg_err}")
                sub_link = None
        else:
            direct_inbounds, _ = resolve_order_inbounds(order)
            sub_link = await xui_create_client_with_inbound(
                email, volume, days, user_name, user_id,
                direct_inbounds or None,
                ip_limit=order.get('ip_limit', 0),
            )
        
        if sub_link:
            if is_wg_direct:
                update_order(order_id, payment_method='card')
            else:
                update_order(order_id, config_link=sub_link, email=email, payment_method='card', inbound_id=direct_inbounds or order.get('inbound_id'))
            lang = get_user(user_id).get('lang', 'fa')
            
            await send_config_with_qr_option(user_id, order_id, volume, days, price, sub_link, lang)
            try:
                from services.conversion_engine import finalize_conversion_on_order_approved
                await finalize_conversion_on_order_approved(bot, user_id, order_id, paid_price=price)
            except Exception as _conv_err:
                logger.warning(f"Conversion hook warning (approve_direct): {_conv_err}")
            
            try:
                await bot.send_message(user_id,
                    f"{premium_emoji('star', '⭐')} {t('please_rate_our_service_e52df3f954', lang)}",
                    reply_markup=get_feedback_keyboard(order_id, lang)
                )
            except Exception:
                pass
            suffix_info = (
                f"🔒 WireGuard: {email}"
                if is_wg_direct
                else f"🔗 لینک: {sub_link[:40]}..."
            )
            new_text = callback.message.caption + f"\n\n✅ <b>تایید شد!</b>\n👤 {user_name}\n{suffix_info}"
            try:
                await callback.message.edit_caption(caption=new_text, parse_mode=ParseMode.HTML)
            except Exception:
                pass
        else:
            await callback.answer(t('i18n_client_create_error', admin_lang), show_alert=True)
    else:
        await callback.answer(t('i18n_order_approved_send_config_manually', admin_lang), show_alert=True)
        
        
@router.callback_query(F.data.startswith("reject_direct_"))
@admin_only(message='⛔ دسترسی محدود!', return_answer=False)
async def reject_direct(callback: CallbackQuery):
    """رد مستقیم سفارش از پیام فیش"""
    
    order_id = int(callback.data.split("_")[2])
    lang = get_user(callback.from_user.id).get('lang', 'fa')

    order = orders.get(str(order_id))
    
    if not order:
        await callback.answer(t('i18n_order_not_found', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    update_order(order_id, status='rejected')
    _cancel_sms_reservation_safe(order_id)
    user_lang = get_user(order['user_id']).get('lang', 'fa')
    
    try:
        await bot.send_message(order['user_id'],
            f"{premium_emoji('danger', '❌')} {t('order_has_been_rejected_0b53a79310', user_lang, fa_format_args=lambda: ((order_id,), {}), en_parts=lambda: (f'{order_id}',))}"
        )
    except Exception:
        pass
    new_text = callback.message.caption + "\n\n❌ <b>رد شد!</b>"
    try:
        await callback.message.edit_caption(caption=new_text, parse_mode=ParseMode.HTML)
    except Exception:
        pass
    
    await callback.answer(t('i18n_order_rejected_short', lang), show_alert=True)
@router.message(F.document)
@router.message(F.video)
@router.message(F.audio)
@router.message(F.voice)
@router.message(F.video_note)
@router.message(F.sticker)
@router.message(F.animation)
async def handle_wrong_file_type(message: Message):
    user_id = message.from_user.id
    user_state = user_states.get(user_id, {})
    if user_state.get('awaiting_chat'):
        await handle_chat_message(message)
        return
    if user_id == ADMIN_ID_INT and user_state.get('awaiting_chat_reply'):
        await admin_chat_reply(message)
        return
    if user_state.get('awaiting_receipt', False):
        lang = get_user(user_id).get('lang', 'fa')
        
        if await block_unauthorized(message, user_id):
            return
        
        await message.reply(
            t('b_only_receipt_photos_are_ac_fe09d74191', lang),
            parse_mode=ParseMode.HTML
        )
            
            
def get_order_category_name(order: dict, lang: str = "fa") -> str:
    """
    دریافت نام دسته برای یک سفارش - با fallback چند مرحله‌ای
    1. از category_name_en / category_name خود سفارش (بر اساس زبان)
    2. از READY_PACKAGES با category_id
    3. رشته خالی
    """
    # 1️⃣ مستقیم از سفارش (بر اساس زبان)
    if lang == "en":
        name_en = order.get('category_name_en')
        if name_en and str(name_en).strip():
            return str(name_en).strip()
        # fallback به فارسی اگه انگلیسی نبود
        name_fa = order.get('category_name')
        if name_fa and str(name_fa).strip():
            return str(name_fa).strip()
    else:
        name_fa = order.get('category_name')
        if name_fa and str(name_fa).strip():
            return str(name_fa).strip()
        # fallback به انگلیسی اگه فارسی نبود
        name_en = order.get('category_name_en')
        if name_en and str(name_en).strip():
            return str(name_en).strip()

    # 2️⃣ از READY_PACKAGES با category_id
    cat_id = order.get('category_id')
    if cat_id:
        for cat in READY_PACKAGES.get('categories', []):
            if cat.get('id') == cat_id:
                if lang == "en":
                    return cat.get('name_en') or cat.get('name') or ""
                return cat.get('name') or ""

    return ""


def backfill_order_category(order_id: int) -> bool:
    """
    پر کردن category_name و category_name_en در سفارش از روی category_id
    برمی‌گرداند True اگه چیزی تغییر کرد
    """
    order = orders.get(str(order_id))
    if not order:
        return False

    category_id = order.get('category_id')
    if not category_id:
        return False

    current_name = order.get('category_name')
    current_name_en = order.get('category_name_en')

    # ✅ اگه هر دو پر باشن → کاری نداریم
    if (current_name and str(current_name).strip()
        and current_name_en and str(current_name_en).strip()):
        return False

    # جستجو در READY_PACKAGES
    for cat in READY_PACKAGES.get('categories', []):
        if cat.get('id') == category_id:
            name_fa = cat.get('name') or ""
            name_en = cat.get('name_en') or name_fa

            changed = False
            if not current_name or not str(current_name).strip():
                order['category_name'] = name_fa
                changed = True
            if not current_name_en or not str(current_name_en).strip():
                order['category_name_en'] = name_en
                changed = True

            if changed:
                order['updated_at'] = now_tehran_iso()
                save_json(DB_FILES['orders'], orders)
                logger.info(
                    f"✅ category_name / name_en for order #{order_id} was filled: "
                    f"{name_fa} / {name_en}"
                )
                return True

            return False

    return False



# [Phase 5] my_configs, show_all_my_configs, view_single_config, my_account, order_status, coupon_status, invite_friends, change_language, and support/ticket handlers moved to routers (configs_view, user_account, support)


@router.callback_query(F.data == "admin_orders")
@admin_only(answer_on_denied=False)
async def admin_orders(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get('lang', 'fa')
    valid_orders = get_valid_orders()
    pending_purchase = [o for o in valid_orders.values() 
                        if o.get('type') == 'purchase' 
                        and o.get('status') == 'pending']
    pending_ready_package = [o for o in valid_orders.values() 
                             if o.get('type') in ['ready_package', 'category_purchase'] 
                             and o.get('status') == 'pending']
    pending_balance = [o for o in valid_orders.values() 
                       if o.get('type') == 'balance_charge' 
                       and o.get('status') == 'pending_balance_charge']
    total_pending = len(pending_purchase) + len(pending_ready_package) + len(pending_balance)
    
    logger.info(f"admin views order list - purchases: {len(pending_purchase)}, ready packages: {len(pending_ready_package)}, recharge: {len(pending_balance)}")
    
    if total_pending == 0:
        text = t('no_pending_orders_f1babe9ec9', lang)
        text += f"\n<code>🕐 {now_tehran().strftime('%H:%M:%S')}</code>"
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('refresh_cda5094083', lang), callback_data="admin_orders")],
            [InlineKeyboardButton(text=t('back_14968ad63f', lang), callback_data="admin_panel")]
        ])
        await safe_edit_message(callback, text, reply_markup=keyboard)
        await safe_answer(callback)
        return
    
    buttons = []
    for o in pending_purchase:
        user_display = await get_user_display_name(o['user_id'])
        buttons.append([InlineKeyboardButton(
            text=f"🛒 📸 #{o['order_id']} - {user_display} - {o.get('price', 0):,}",
            callback_data=f"view_order_{o['order_id']}"
        )])
    for o in pending_ready_package:
        user_display = await get_user_display_name(o['user_id'])
        category_name = o.get('category_name', 'بسته')
        icon = "📦"
        category_id = o.get('category_id')
        if category_id:
            for cat in READY_PACKAGES.get('categories', []):
                if cat.get('id') == category_id:
                    icon = cat.get('icon', '📦')
                    break
        
        buttons.append([InlineKeyboardButton(
            text=f"{icon} 📸 #{o['order_id']} - {user_display} - {category_name} - {o.get('price', 0):,}",
            callback_data=f"view_order_{o['order_id']}"
        )])
    pending_shortage = [o for o in pending_balance if o.get('is_shortage_topup')]
    pending_regular_balance = [o for o in pending_balance if not o.get('is_shortage_topup')]
    for o in pending_shortage:
        user_display = await get_user_display_name(o['user_id'])
        btn_lbl = (
            f"⚡ 📸 #{o['order_id']} - {user_display} - مابقی ({o.get('amount', 0):,})"
            if lang == "fa"
            else f"⚡ 📸 #{o['order_id']} - {user_display} - Shortage ({o.get('amount', 0):,})"
        )
        buttons.append([InlineKeyboardButton(
            text=btn_lbl,
            callback_data=f"view_balance_{o['order_id']}"
        )])
    for o in pending_regular_balance:
        user_display = await get_user_display_name(o['user_id'])
        buttons.append([InlineKeyboardButton(
            text=f"💰 📸 #{o['order_id']} - {user_display} - {o.get('amount', 0):,}",
            callback_data=f"view_balance_{o['order_id']}"
        )])
    buttons.append([InlineKeyboardButton(text=t('refresh_cda5094083', lang), callback_data="admin_orders")])
    buttons.append([InlineKeyboardButton(text=t('back_14968ad63f', lang), callback_data="admin_panel")])
    
    text = t('b_pending_orders_b_eac487c5b8', lang, fa_parts=lambda: (f'{total_pending}',), en_parts=lambda: (f'{total_pending}',))
    text += t('purchase_package_top_up_5f2bc35060', lang, fa_parts=lambda: (f'{len(pending_purchase)}', f'{len(pending_ready_package)}', f'{len(pending_regular_balance)}'), en_parts=lambda: (f'{len(pending_purchase)}', f'{len(pending_ready_package)}', f'{len(pending_regular_balance)}'))
    if pending_shortage:
        text += (
            f"⚡ پرداخت مابقی سرویس: {len(pending_shortage)}\n"
            if lang == "fa"
            else f"⚡ Shortage Service Payments: {len(pending_shortage)}\n"
        )
    text += f"<code>🕐 {now_tehran().strftime('%H:%M:%S')}</code>"
    text += t('only_orders_with_receipt_sen_406fcb7c40', lang)
    
    await safe_edit_message(callback, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await safe_answer(callback)

# ==================== ماژول‌های روتر فاز ۲.۴ (مدیریت بکاپ‌ها و بازگردانی) ====================
@router.callback_query(F.data.startswith("view_order_"))
@admin_only(answer_on_denied=False)
async def view_order(callback: CallbackQuery):
    """مشاهده جزئیات سفارش - همراه با همگام‌سازی خودکار وضعیت کاربر از پنل"""
    order_id = int(callback.data.split("_")[2])
    await _render_view_order(callback, order_id, sync_with_panel=True)


async def _render_view_order(
    callback: CallbackQuery,
    order_id: int,
    sync_with_panel: bool = True,
) -> None:
    """رندر کامل جزئیات سفارش با قابلیت همگام‌سازی خودکار کانفیگ کاربر."""
    lang = get_user(callback.from_user.id).get('lang', 'fa')
    order = orders.get(str(order_id))

    if not order:
        logger.warning(f"Order #{order_id} not found")
        await callback.answer(t('order_not_found_075d800b08', lang), show_alert=True)
        return

    if (
        sync_with_panel
        and order.get("user_id")
        and order.get("type") != "balance_charge"
        and (
            order.get("status") in ("approved", "inactive", "deleted")
            or bool(order.get("email"))
        )
    ):
        try:
            await sync_user_configs(order["user_id"])
            refreshed_order = orders.get(str(order_id))
            if refreshed_order:
                order = refreshed_order
        except Exception as sync_err:
            logger.warning(f"Auto-sync failed while viewing order #{order_id}: {sync_err}")
    
    try:
        u = await bot.get_chat(order['user_id'])
        uname = html.escape(u.first_name or t('i18n_user_fallback_name_noarg', lang))
        username = html.escape(u.username or "")
    except Exception:
        uname = t('user_392d8d9d46', lang)
        username = ""

    logger.info(f"admin viewing order #{order_id}")

    # ✅ اطلاعات پایه
    admin_ip_cap = order.get('admin_ip_limit')
    if admin_ip_cap is None:
        admin_ip_cap = order.get('ip_limit', 0)
    user_ip_val = order.get('user_ip_limit')
    if user_ip_val is not None and admin_ip_cap and int(user_ip_val) != int(admin_ip_cap):
        ip_display = (
            f"\u200f👤 محدودیت \u2066IP\u2069:\u200f {user_ip_val} (سقف ادمین: {admin_ip_cap})"
            if lang == "fa"
            else f"👤 IP limit: {user_ip_val} (admin cap: {admin_ip_cap})"
        )
    else:
        ip_limit = admin_ip_cap or 0
        ip_display = t('i18n_ip_limit_display', lang, fa_parts=lambda: (f'{ip_limit}',), en_parts=lambda: (f'{ip_limit}',)) if ip_limit > 0 else t('i18n_ip_limit_unlimited', lang)
    order_type = order.get('type', 'purchase')
    order_status = order.get('status', t('i18n_unknown', lang))
    category_name = order.get('category_name')
    if not category_name or not str(category_name).strip():
        category_name = get_order_category_name(order, lang)
        if category_name:
            try:
                backfill_order_category(order_id)
            except Exception as e:
                logger.warning(f"Error backfilling category: {e}")
    category_id = order.get('category_id')
    package_id = order.get('package_id')
    payment_method = order.get('payment_method', '')
    payment_label = order.get('payment_label', '')
    created_at = order.get('created_at', '')
    updated_at = order.get('updated_at', '')
    approved_date = order.get('approved_date', '')
    email = order.get('email', '')
    sub_link = order.get('sub_link', '')
    config_link = order.get('config_link', '')
    notes = order.get('notes', '')
    is_active_in_panel = order.get('is_active_in_panel', False)
    is_test = order.get('is_test', False)
    inbound_details = order.get('inbound_details', [])
    inbound_id = order.get('inbound_id', [])
    parent_order_id = order.get('parent_order_id')
    is_extend = order.get('is_extend', False)
    volume_unit = order.get('volume_unit', 'GB')
    
    # ✅ تبدیل لیست اینباند به لیست اگر نیست
    if not isinstance(inbound_id, list):
        inbound_id = [inbound_id] if inbound_id else []
    
    # ✅ آیکون دسته‌بندی
    icon = "📦"
    if category_id:
        for cat in READY_PACKAGES.get('categories', []):
            if cat.get('id') == category_id:
                icon = cat.get('icon', '📦')
                break
    
    # ✅ اطلاعات پکیج
    package_info = ""
    if package_id and category_id:
        for cat in READY_PACKAGES.get('categories', []):
            if cat.get('id') == category_id:
                for pkg in cat.get('packages', []):
                    if pkg.get('id') == package_id:
                        package_info = t('i18n_package_volume_days', lang, fa_parts=lambda: (f"{pkg.get('volume', 0)}", f"{pkg.get('days', 0)}"), en_parts=lambda: (f"{pkg.get('volume', 0)}", f"{pkg.get('days', 0)}"))
                        break
                break
    
    # ✅ وضعیت‌ها
    status_emoji_fa = {
        'awaiting_payment': '⏳ در انتظار پرداخت',
        'pending': '📸 فیش ارسال شده',
        'pending_balance_charge': '📸 فیش ارسال شده (شارژ)',
        'approved': '✅ تایید شده',
        'inactive': '🔴 غیرفعال شده',
        'rejected': '❌ رد شده',
        'cancelled': '🚫 لغو شده',
        'deleted': '🗑️ حذف شده'
    }
    status_emoji_en = {
        'awaiting_payment': '⏳ Waiting for payment',
        'pending': '📸 Receipt sent',
        'pending_balance_charge': '📸 Receipt sent (Top-up)',
        'approved': '✅ Approved',
        'inactive': '🔴 Inactive',
        'rejected': '❌ Rejected',
        'cancelled': '🚫 Cancelled',
        'deleted': '🗑️ Deleted'
    }
    
    is_shortage_order = bool(order_type == 'balance_charge' and order.get('is_shortage_topup'))
    if is_shortage_order and order_status == 'pending_balance_charge':
        status_text = '📸 فیش ارسال شده (پرداخت مابقی)' if lang == 'fa' else '📸 Receipt sent (Shortage Pay)'
    else:
        status_text = status_emoji_fa.get(order_status, f"⚠️ {order_status}") if lang == 'fa' else status_emoji_en.get(order_status, f"⚠️ {order_status}")
    
    # ✅ نمایش حجم
    volume = order.get('volume', 0)
    if volume == 0:
        volume_display = t('unlimited_b72dd6e126', lang)
    elif lang == "fa":
        volume_display = f"\u2066{volume} {volume_unit}\u2069"
    else:
        volume_display = f"{volume} {volume_unit}"
    
    # ✅ نمایش قیمت
    price = order.get('price', 0)
    if order_type == 'balance_charge':
        price = order.get('amount', 0)
    
    # ✅ متن اصلی
    if lang == "fa":
        text = t('b_order_b_b_user_b_467ac0c5fb', lang, fa_parts=lambda: (f"{premium_emoji('order_id', '🆔')}", f'{order_id}', f"{premium_emoji('user', '👤')}", f'{uname}'))
        if username:
            text += t('b_username_b_1bcbaa2361', lang, fa_parts=lambda: (f'{username}',))
        
        text += t('b_user_id_b_code_code_40d1d8fdd6', lang, fa_parts=lambda: (f"{order.get('user_id')}",))
        
        # ✅ نوع سفارش
        if order_type == 'balance_charge':
            if is_shortage_order:
                from balance_system import format_shortage_admin_block
                shortage_block = format_shortage_admin_block(order, 'fa')
                text += f"\n{shortage_block}\n"
            else:
                amount = order.get('amount', 0)
                text += t('b_type_b_balance_top_up_b_am_46bbab34fd', lang, fa_parts=lambda: (f'{amount:,}',))
        elif order_type in ['ready_package', 'category_purchase']:
            text += t('b_type_b_ready_package_b_vol_29c4b2a112', lang, fa_parts=lambda: (f'{icon}', f"{category_name or t('i18n_unknown', lang)}", f'{package_info}', f'{volume_display}', f"{order.get('days', 0)}"))
        elif order_type == 'test':
            text += t('b_type_b_free_test_b_volume_6e4d71cb83', lang, fa_parts=lambda: (f'{volume_display}', f"{order.get('days', 0)}"))
        elif order_type == 'extend':
            text += t('b_type_b_service_extension_b_27afae67a6', lang, fa_parts=lambda: (f'{volume_display}', f"{order.get('days', 0)}"))
            if parent_order_id:
                text += t('b_parent_order_b_025ac7e2d8', lang, fa_parts=lambda: (f'{parent_order_id}',))
        else:
            text += t('b_type_b_regular_purchase_b_f4372d47fb', lang, fa_parts=lambda: (f'{volume_display}', f"{order.get('days', 0)}"))
        
        # ✅ اطلاعات پرداخت
        text += t('b_price_b_toman_105316ef7d', lang, fa_parts=lambda: (f'{price:,}',))
        if order.get('source_shortage_order_id'):
            text += f"\u200f💳 <b>رسید پرداخت مابقی مرتبط:</b> <code>#{order.get('source_shortage_order_id')}</code>\n"
        
        if payment_label:
            text += t('b_payment_label_b_7e2a3ffe0a', lang, fa_parts=lambda: (f'{payment_label}',))
        
        if payment_method:
            text += t('b_payment_method_b_code_code_a57edcc61a', lang, fa_parts=lambda: (f'{payment_method}',))
        
        # ✅ اطلاعات زمانی (شمسی‌سازی کامل و حذف تاریخ تکراری)
        raw_date = order.get('date')
        dt_date = parse_tehran_datetime(raw_date)
        dt_created = parse_tehran_datetime(created_at)
        date_fmt = format_jalali_datetime(raw_date or created_at, lang=lang)
        text += t('b_date_b_079c921011', lang, fa_parts=lambda: (f'{date_fmt}',))

        if approved_date:
            approved_fmt = format_jalali_datetime(approved_date, lang=lang)
            text += t('b_approved_date_b_36134c745a', lang, fa_parts=lambda: (f'{approved_fmt}',))

        if created_at:
            is_duplicate_created = bool(
                dt_date and dt_created and abs((dt_date - dt_created).total_seconds()) < 120
            )
            if not is_duplicate_created:
                created_fmt = format_jalali_datetime(created_at, lang=lang)
                text += t('b_created_b_776cd6d21d', lang, fa_parts=lambda: (f'{created_fmt}',))

        if updated_at and updated_at != created_at:
            dt_updated = parse_tehran_datetime(updated_at)
            ref_dt = dt_created or dt_date
            is_dup_upd = bool(ref_dt and dt_updated and abs((dt_updated - ref_dt).total_seconds()) < 120)
            if not is_dup_upd:
                updated_fmt = format_jalali_datetime(updated_at, lang=lang)
                text += t('b_last_updated_b_977d9738be', lang, fa_parts=lambda: (f'{updated_fmt}',))
        
        # ✅ وضعیت
        text += t('b_status_b_6bee95825a', lang, fa_parts=lambda: (f'{status_text}',))
        
        # ✅ IP Limit
        text += f"{ip_display}\n"
        
        # ✅ اطلاعات پنل
        if is_active_in_panel:
            text += t('b_panel_status_b_active_19c8fe7c10', lang)
        else:
            text += t('b_panel_status_b_inactive_b3f0de9dd2', lang)
        
        if is_test:
            text += t('b_test_b_yes_46b9b32b8f', lang)
        
        # ✅ اطلاعات کانفیگ
        if email:
            text += t('b_email_b_code_code_f6db0db8f1', lang, fa_parts=lambda: (f'{email}',))
        
        if config_link:
            text += t('b_config_b_sent_49488bd30e', lang)
            text += t('b_link_b_code_code_47ea8d4380', lang, fa_parts=lambda: (f'{config_link}',))
        
        if sub_link and sub_link != config_link:
            text += t('b_sub_link_b_code_code_145ba9e280', lang, fa_parts=lambda: (f'{sub_link}',))
        
        # ✅ اطلاعات اینباندها
        if inbound_details:
            text += t('b_inbounds_b_171c2bf755', lang, fa_parts=lambda: (f'{len(inbound_details)}',))
            for idx, inbound in enumerate(inbound_details, 1):
                remark = html.escape(str(inbound.get('remark', t('unknown_e68c579791', lang))))
                protocol = html.escape(str(inbound.get('protocol', '') or ''))
                port = html.escape(str(inbound.get('port', '') or ''))
                detail = remark
                if protocol:
                    detail += f" - {protocol.upper()}"
                if port:
                    detail += f" :{port}"
                text += f"\u200f  {idx}. \u2066{detail}\u2069\n"
        elif inbound_id:
            text += t('b_inbounds_b_2291a4de56', lang, fa_parts=lambda: (f"\u2066{', '.join(map(str, inbound_id))}\u2069",))
        
        # ✅ اطلاعات اضافی
        if notes:
            text += t('b_notes_b_d3697ac0cd', lang, fa_parts=lambda: (f'{notes}',))
        
        if order.get('receipt_photo_id'):
            text += t('b_receipt_b_sent_6560da55c5', lang)
        
        if order.get('rejected_reason'):
            text += t('b_reject_reason_b_072713eba8', lang, fa_parts=lambda: (f"{order.get('rejected_reason')}",))
        
        if is_extend:
            text += t('b_this_is_an_extension_order_c682b9facf', lang)
    
    else:
        text = t('b_order_b_b_user_b_467ac0c5fb', lang, en_parts=lambda: (f"{premium_emoji('order_id', '🆔')}", f'{order_id}', f"{premium_emoji('user', '👤')}", f'{uname}'))
        if username:
            text += t('b_username_b_1bcbaa2361', lang, en_parts=lambda: (f'{username}',))
        
        text += t('b_user_id_b_code_code_40d1d8fdd6', lang, en_parts=lambda: (f"{order.get('user_id')}",))
        
        if order_type == 'balance_charge':
            if is_shortage_order:
                from balance_system import format_shortage_admin_block
                shortage_block = format_shortage_admin_block(order, 'en')
                text += f"\n{shortage_block}\n"
            else:
                amount = order.get('amount', 0)
                text += t('b_type_b_balance_top_up_b_am_46bbab34fd', lang, en_parts=lambda: (f'{amount:,}',))
        elif order_type in ['ready_package', 'category_purchase']:
            text += t('b_type_b_ready_package_b_vol_29c4b2a112', lang, en_parts=lambda: (f'{icon}', f"{category_name or t('i18n_unknown', lang)}", f'{package_info}', f'{volume_display}', f"{order.get('days', 0)}"))
        elif order_type == 'test':
            text += t('b_type_b_free_test_b_volume_6e4d71cb83', lang, en_parts=lambda: (f'{volume_display}', f"{order.get('days', 0)}"))
        elif order_type == 'extend':
            text += t('b_type_b_service_extension_b_27afae67a6', lang, en_parts=lambda: (f'{volume_display}', f"{order.get('days', 0)}"))
            if parent_order_id:
                text += t('b_parent_order_b_025ac7e2d8', lang, en_parts=lambda: (f'{parent_order_id}',))
        else:
            text += t('b_type_b_regular_purchase_b_f4372d47fb', lang, en_parts=lambda: (f'{volume_display}', f"{order.get('days', 0)}"))
        
        text += t('b_price_b_toman_105316ef7d', lang, en_parts=lambda: (f'{price:,}',))
        if order.get('source_shortage_order_id'):
            text += f"💳 <b>Linked Shortage Payment:</b> <code>#{order.get('source_shortage_order_id')}</code>\n"
        
        if payment_label:
            text += t('b_payment_label_b_7e2a3ffe0a', lang, en_parts=lambda: (f'{payment_label}',))
        
        if payment_method:
            text += t('b_payment_method_b_code_code_a57edcc61a', lang, en_parts=lambda: (f'{payment_method}',))
        
        raw_date = order.get('date')
        dt_date = parse_tehran_datetime(raw_date)
        dt_created = parse_tehran_datetime(created_at)
        date_fmt = format_jalali_datetime(raw_date or created_at, lang=lang)
        text += t('b_date_b_079c921011', lang, en_parts=lambda: (f'{date_fmt}',))

        if approved_date:
            approved_fmt = format_jalali_datetime(approved_date, lang=lang)
            text += t('b_approved_date_b_36134c745a', lang, en_parts=lambda: (f'{approved_fmt}',))

        if created_at:
            is_duplicate_created = bool(
                dt_date and dt_created and abs((dt_date - dt_created).total_seconds()) < 120
            )
            if not is_duplicate_created:
                created_fmt = format_jalali_datetime(created_at, lang=lang)
                text += t('b_created_b_776cd6d21d', lang, en_parts=lambda: (f'{created_fmt}',))

        if updated_at and updated_at != created_at:
            dt_updated = parse_tehran_datetime(updated_at)
            ref_dt = dt_created or dt_date
            is_dup_upd = bool(ref_dt and dt_updated and abs((dt_updated - ref_dt).total_seconds()) < 120)
            if not is_dup_upd:
                updated_fmt = format_jalali_datetime(updated_at, lang=lang)
                text += t('b_last_updated_b_977d9738be', lang, en_parts=lambda: (f'{updated_fmt}',))
        
        text += t('b_status_b_6bee95825a', lang, en_parts=lambda: (f'{status_text}',))
        
        text += f"{ip_display}\n"
        
        if is_active_in_panel:
            text += t('b_panel_status_b_active_19c8fe7c10', lang)
        else:
            text += t('b_panel_status_b_inactive_b3f0de9dd2', lang)
        
        if is_test:
            text += t('b_test_b_yes_46b9b32b8f', lang)
        
        if email:
            text += t('b_email_b_code_code_f6db0db8f1', lang, en_parts=lambda: (f'{email}',))
        
        if config_link:
            text += t('b_config_b_sent_49488bd30e', lang)
            text += t('b_link_b_code_code_47ea8d4380', lang, en_parts=lambda: (f'{config_link}',))
        
        if sub_link and sub_link != config_link:
            text += t('b_sub_link_b_code_code_145ba9e280', lang, en_parts=lambda: (f'{sub_link}',))
        
        if inbound_details:
            text += t('b_inbounds_b_171c2bf755', lang, en_parts=lambda: (f'{len(inbound_details)}',))
            for idx, inbound in enumerate(inbound_details, 1):
                remark = inbound.get('remark', t('unknown_e68c579791', lang))
                protocol = inbound.get('protocol', '')
                port = inbound.get('port', '')
                text += f"  {idx}. {remark}"
                if protocol:
                    text += f" - {protocol.upper()}"
                if port:
                    text += f" :{port}"
                text += "\n"
        elif inbound_id:
            text += t('b_inbounds_b_2291a4de56', lang, en_parts=lambda: (f"{', '.join(map(str, inbound_id))}",))
        
        if notes:
            text += t('b_notes_b_d3697ac0cd', lang, en_parts=lambda: (f'{notes}',))
        
        if order.get('receipt_photo_id'):
            text += t('b_receipt_b_sent_6560da55c5', lang)
        
        if order.get('rejected_reason'):
            text += t('b_reject_reason_b_072713eba8', lang, en_parts=lambda: (f"{order.get('rejected_reason')}",))
        
        if is_extend:
            text += t('b_this_is_an_extension_order_c682b9facf', lang)
    
    # ✅ دکمه‌ها
    buttons = []
    if order_status == 'awaiting_payment':
        buttons.append([
            InlineKeyboardButton(
                text=t('request_receipt_b1b52d30f8', lang),
                callback_data=f"request_receipt_{order_id}"
            )
        ])
        buttons.append([
            InlineKeyboardButton(
                text=t('cancel_order_c553bd5588', lang),
                callback_data=f"cancel_order_admin_{order_id}"
            )
        ])
    elif order_status in ['pending', 'pending_balance_charge']:
        approve_vo_text = (
            ("✅ تایید و فعال‌سازی سرویس" if lang == "fa" else "✅ Approve & Activate Service")
            if is_shortage_order
            else t('approve_8e35ad3e33', lang)
        )
        buttons.append([
            InlineKeyboardButton(
                text=approve_vo_text,
                callback_data=f"approve_receipt_{order_id}"
            ),
            InlineKeyboardButton(
                text=t('custom_payment_36f7f89c87', lang),
                callback_data=f"custom_payment_receipt_{order_id}"
            )
        ])
        buttons.append([
            InlineKeyboardButton(
                text=t('reject_6ed3999c19', lang),
                callback_data=f"reject_receipt_{order_id}"
            )
        ])
        if order.get('receipt_photo_id'):
            buttons.append([
                InlineKeyboardButton(
                    text=t('view_receipt_575648cc06', lang),
                    callback_data=f"view_receipt_{order_id}"
                )
            ])
    elif order_status in ('approved', 'inactive'):
        from services.wg_panel_service import is_wg_panel_order as _is_wg_vo
        is_wg_vo = _is_wg_vo(order)
        if order_type != 'balance_charge':
            row1 = []
            if order.get('config_link') or order.get('wg_config_text') or is_wg_vo:
                row1.append(InlineKeyboardButton(
                    text=t('view_config_ad93d47d82', lang),
                    callback_data=f"admin_view_config_{order_id}",
                    style="primary",
                ))
            row1.append(InlineKeyboardButton(
                text=t('admin_ord_extend_btn', lang),
                callback_data=f"admin_ord_ext_{order_id}",
                style="success",
            ))
            buttons.append(row1)

            if email or is_wg_vo:
                toggle_key = 'admin_ord_toggle_disable_btn' if is_active_in_panel else 'admin_ord_toggle_enable_btn'
                buttons.append([
                    InlineKeyboardButton(
                        text=t(toggle_key, lang),
                        callback_data=f"admin_ord_toggle_{order_id}",
                    ),
                    InlineKeyboardButton(
                        text=t('admin_ord_reset_traffic_btn', lang),
                        callback_data=f"admin_ord_reset_{order_id}",
                    ),
                ])

            has_cat = bool(order.get('category_id') or order.get('category_name'))
            cat_btn_label = t('i18n_change_order_category', lang) if has_cat else t('i18n_set_order_category', lang)
            row3 = []
            if not is_wg_vo and email:
                row3.append(InlineKeyboardButton(
                    text=t('admin_ord_net_btn', lang),
                    callback_data=f"admin_ord_net_{order_id}",
                ))
            row3.append(InlineKeyboardButton(
                text=cat_btn_label,
                callback_data=f"admin_set_order_cat_{order_id}",
            ))
            buttons.append(row3)

        buttons.append([
            InlineKeyboardButton(
                text=f"🔙 {t('back_to_user_1b3158f6df', lang)}",
                callback_data=f"admin_user_{order.get('user_id')}_0"
            )
        ])
    else:
        buttons.append([
            InlineKeyboardButton(
                text=f"🔙 {t('back_d35a19b459', lang)}",
                callback_data=f"admin_user_{order.get('user_id')}_0"
            )
        ])
    
    try:
        if callback.message.content_type in ['photo', 'document', 'video', 'audio', 'voice']:
            try:
                await callback.message.delete()
            except Exception:
                pass
            await callback.message.answer(
                text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
                parse_mode=ParseMode.HTML
            )
        else:
            await callback.message.edit_text(
                text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
                parse_mode=ParseMode.HTML
            )
    except Exception as e:
        error_str = str(e)
        if "there is no text in the message to edit" in error_str:
            try:
                await callback.message.delete()
            except Exception:
                pass
            await callback.message.answer(
                text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
                parse_mode=ParseMode.HTML
            )
        else:
            logger.error(f"Error displaying order: {e}")
            await callback.answer(t('error_viewing_order_20f3d01752', lang), show_alert=True)
    
    await safe_answer(callback)
        
@router.callback_query(F.data.startswith("request_receipt_"))
@admin_only
async def request_receipt(callback: CallbackQuery):
    """درخواست ارسال فیش از کاربر توسط ادمین - با استایل یکپارچه"""
    
    order_id = int(callback.data.split("_")[2])
    order = orders.get(str(order_id))
    
    if not order:
        await callback.answer(t('i18n_order_not_found', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return

    # ✅ بررسی قفل همزمانی تایید مستقیم
    if order_guard.is_in_progress(order_id):
        logger.warning(f"⚠️ Order #{order_id} direct approval already in progress! Blocking duplicate call.")
        return await callback.answer("⏳ این سفارش در حال حاضر در حال پردازش و تایید است...", show_alert=True)

    if order.get('status') == 'approved':
        await callback.answer("⚠️ این سفارش قبلاً تایید شده است!", show_alert=True)
        return
    
    user_id = order['user_id']
    lang = get_user(user_id).get('lang', 'fa')
    
    try:
        text = build_receipt_text(order, lang, mode="reminder")
        
        cancel_btn = t('cancel_order_1abd144629', lang)
        
        await bot.send_message(
            user_id,
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=cancel_btn, callback_data=f"cancel_order_{order_id}", style="danger")]
            ])
        )
        
        user_states[user_id] = {
            'awaiting_receipt': True,
            'current_order_id': order_id,
            'timestamp': now_tehran_iso()
        }
        
        await callback.answer(t('receipt_request_sent_ac5c993c2d', lang))
        
    except Exception as e:
        logger.error(f"Error sending receipt request to user {user_id}: {e}")
        await callback.answer("❌ خطا در ارسال پیام", show_alert=True)
    
    await view_order(callback)
    
@router.callback_query(F.data.startswith("view_receipt_"))
@admin_only
async def view_receipt(callback: CallbackQuery):
    """مشاهده فیش ارسال شده"""
    
    order_id = int(callback.data.split("_")[2])
    order = orders.get(str(order_id))
    
    if not order:
        await callback.answer(t('i18n_order_not_found', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return

    # ✅ بررسی قفل همزمانی تایید مستقیم
    if order_guard.is_in_progress(order_id):
        logger.warning(f"⚠️ Order #{order_id} direct approval already in progress! Blocking duplicate call.")
        return await callback.answer("⏳ این سفارش در حال حاضر در حال پردازش و تایید است...", show_alert=True)

    if order.get('status') == 'approved':
        await callback.answer("⚠️ این سفارش قبلاً تایید شده است!", show_alert=True)
        return
    
    photo_id = order.get('receipt_photo_id')
    if not photo_id:
        await callback.answer("❌ فیشی یافت نشد", show_alert=True)
        return
    
    try:
        await bot.send_photo(
            callback.message.chat.id,
            photo_id,
            caption=f"📸 <b>فیش سفارش #{order_id}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=t('back_to_order_756d7fac90', get_user(callback.from_user.id).get('lang', 'fa')),
                    callback_data=f"view_order_{order_id}"
                )]
            ])
        )
        await callback.answer()
    except Exception as e:
        logger.error(f"Error sending receipt: {e}")
        await callback.answer("❌ خطا در نمایش فیش", show_alert=True)
        
@router.callback_query(F.data.startswith("cancel_order_admin_"))
@admin_only
async def cancel_order_admin(callback: CallbackQuery):
    """لغو سفارش توسط ادمین - با تاییدیه"""
    
    logger.info(f"🔴 [cancel_order_admin] CALLED: {callback.data}")
    
    lang = get_user(callback.from_user.id).get('lang', 'fa')
    parts = callback.data.split("_")
    if len(parts) < 4:
        await callback.answer(t('i18n_invalid_callback_format', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    try:
        order_id = int(parts[3])
    except ValueError:
        await callback.answer(t('i18n_order_process_error', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    order = orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    user_id = order['user_id']
    user_info = get_user(user_id)
    user_name_raw = user_info.get('name', f'کاربر_{user_id}')
    user_name_escaped = html.escape(user_name_raw)
    text = t('b_cancel_order_by_admin_b_us_78aa3d5d2f', lang, fa_parts=lambda: (f'{order_id}', f'{user_name_escaped}', f'{user_id}', f"{order.get('volume', 0)}", f"{order.get('days', 0)}", f"{order.get('price', 0):,}", f"{order.get('status', 'نامشخص')}"), en_parts=lambda: (f'{order_id}', f'{user_name_escaped}', f'{user_id}', f"{order.get('volume', 0)}", f"{order.get('days', 0)}", f"{order.get('price', 0):,}", f"{order.get('status', 'Unknown')}"))
    will_refund = (order.get('status') == 'approved' and order.get('type') != 'balance_charge')
    if lang == "fa":
        text += (
            f"\n\n💰 <i>پس از تایید لغو، مبلغ <b>{int(order.get('price') or 0):,} تومان</b> به کیف پول کاربر بازگردانده می‌شود.</i>"
            if will_refund
            else "\n\nℹ️ <i>این سفارش هنوز تایید نهایی نشده یا از نوع شارژ است؛ با لغو آن، مبلغی به کیف پول کاربر اضافه <b>نمی‌شود</b>.</i>"
        )
    else:
        text += (
            f"\n\n💰 <i>Confirming cancellation will refund <b>{int(order.get('price') or 0):,} Toman</b> to the user's wallet.</i>"
            if will_refund
            else "\n\nℹ️ <i>No balance will be refunded for unapproved or top-up orders.</i>"
        )
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=t('yes_cancel_ca835a3b81', lang),
                callback_data=f"confirm_cancel_order_admin_{order_id}",  # ✅ تغییر کلید برای جلوگیری از تداخل
                style="danger"
            ),
            InlineKeyboardButton(
                text=t('cancel_4197bafba5', lang),
                callback_data=f"view_order_{order_id}"
            )
        ]
    ])
    try:
        await callback.message.delete()
    except Exception:
        pass
    
    await callback.message.answer(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    
    await safe_answer(callback)

@router.callback_query(F.data.startswith("confirm_cancel_order_admin_"))
@admin_only
async def confirm_cancel_order_admin(callback: CallbackQuery):
    """تایید نهایی لغو سفارش توسط ادمین"""
    
    logger.info(f"🔴 [confirm_cancel_order_admin] CALLED: {callback.data}")
    parts = callback.data.split("_")
    if len(parts) < 5:
        await callback.answer(t('i18n_invalid_callback_format', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    try:
        order_id = int(parts[4])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_order_process_error', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    order = orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    user_id = order['user_id']
    lang = get_user(callback.from_user.id).get('lang', 'fa')
    user_info = get_user(user_id)
    user_name_raw = user_info.get('name', f'کاربر_{user_id}')
    user_name_escaped = html.escape(user_name_raw)
    coupon_code = None
    coupon_applied = False
    user_state = user_states.get(user_id, {})
    if user_state.get('coupon_applied'):
        coupon_code = user_state.get('coupon_code')
        coupon_applied = True
    old_status = order.get('status', 'unknown')
    if old_status in ('cancelled', 'rejected', 'deleted'):
        await callback.answer(
            "⚠️ این سفارش قبلاً لغو یا رد شده است." if lang == "fa" else "⚠️ Order is already cancelled or rejected.",
            show_alert=True,
        )
        return

    price = int(order.get('price', 0) or 0)
    volume = order.get('volume', 0)
    days = order.get('days', 0)
    order_type = order.get('type', 'purchase')
    # Only refund approved paid service orders (never unapproved receipts or balance_charge orders)
    should_refund = bool(old_status == 'approved' and order_type != 'balance_charge' and price > 0)
    refund_amount = price if should_refund else 0
    if should_refund:
        logger.info(f"💰 Order #{order_id} had been approved - returning {refund_amount:,} tomans")
    else:
        logger.info(f"ℹ️ Order #{order_id} cancelled without wallet refund (status={old_status}, type={order_type})")
    update_order(order_id, status='cancelled')
    _cancel_sms_reservation_safe(order_id)
    
    logger.info(f"🗑 order #{order_id} cleared by admin {callback.from_user.id} cancelled (previous status: {old_status})")
    if should_refund and refund_amount > 0:
        old_balance = get_user(user_id).get('balance', 0)
        new_balance = add_balance(user_id, refund_amount)
        logger.info(f"💰 User {user_id} balance refunded: {old_balance} -> {new_balance} ({refund_amount:,} toman)")
        if log_system:
            await log_system.log_balance_change(
                user_id=user_id,
                amount=refund_amount,
                new_balance=new_balance,
                action="add",
                admin_id=callback.from_user.id,
                details=f"Balance refunded because admin cancelled order #{order_id} (previous status: {old_status})"
            )
    else:
        if old_status == 'awaiting_payment':
            logger.info(f"ℹ️ Order #{order_id} was awaiting payment - balance was not refunded")
    if coupon_applied and coupon_code:
        coupon = COUPONS.get(coupon_code)
        coupon_consumed = False
        if coupon and user_id in coupon.get('used_by', []):
            coupon_consumed = True
        
        if not coupon_consumed:
            coupon_released = release_coupon_on_cancel(user_id)
            if coupon_released:
                logger.info(f"🏷️ coupon {coupon_code} for user {user_id} released (order canceled by admin)")
            else:
                logger.warning(f"⚠️ Coupon {coupon_code} for user {user_id} was not released")
        else:
            logger.info(f"ℹ️ Coupon {coupon_code} already used by user {user_id} had been used")
    try:
        user_lang = get_user(user_id).get('lang', 'fa')
        if old_status == 'awaiting_payment':
            await bot.send_message(
                user_id,
                t('order_has_been_expired_volum_a5109f3943', user_lang, fa_parts=lambda: (f"{premium_emoji('cancel', '❌')}", f'{order_id}', f"{premium_emoji('config', '📦')}", f'{volume}', f"{premium_emoji('time', '⏱')}", f'{days}'), en_parts=lambda: (f"{premium_emoji('cancel', '❌')}", f'{order_id}', f"{premium_emoji('config', '📦')}", f'{volume}', f"{premium_emoji('time', '⏱')}", f'{days}'))
            )
        else:
            refund_text = f"💰 مبلغ {refund_amount:,} تومان به حساب شما برگشت داده شد." if should_refund and refund_amount > 0 else ""
            coupon_text = f"🏷️ کوپن شما ({coupon_code}) {'آزاد شد' if coupon_applied and coupon_code else 'ندارد'}"
            
            await bot.send_message(
                user_id,
                t('order_has_been_cancelled_by_4817cb6bb8', user_lang, fa_parts=lambda: (f'{order_id}', f'{volume}', f'{days}', f'{refund_text}', f'{coupon_text}'), en_parts=lambda: (f'{order_id}', f'{volume}', f'{days}', f'{refund_text}', f'{coupon_text}'))
            )
        
        logger.info(f"📨 Order cancellation message sent to user {user_id} sent")
    except Exception as e:
        logger.error(f"Error sending order-cancellation message to user {user_id}: {e}")
    if log_system:
        await log_system.log_admin_action(
            callback.from_user.id,
            f"Cancelled order #{order_id}",
            target_user=user_id,
            details=f"Volume: {volume}GB | Duration: {days} days | Price: {price:,} Toman | Previous status: {old_status} | Balance refunded: {'yes' if should_refund else 'no'}"
        )
    
    CustomLogger.log_event('ORDER_CANCELLED_BY_ADMIN', 
        f'Order #{order_id} cancelled by admin - user: {user_name_escaped} ({user_id}) - previous status: {old_status} - balance refunded: {should_refund}', 
        user_id)
    if old_status == 'awaiting_payment':
        refund_status = "❌ کاربر هنوز پرداختی انجام نداده بود - موجودی برگشت داده نشد"
    elif old_status in ('pending', 'pending_balance_charge'):
        refund_status = "ℹ️ فیش تایید نشده بود - بدون تغییر موجودی"
    elif should_refund:
        refund_status = f"✅ موجودی کاربر برگشت داده شد ({refund_amount:,} تومان)"
    else:
        refund_status = "ℹ️ بدون تغییر موجودی"
    
    text = t('b_order_cancelled_successful_28565bbf37', lang, fa_parts=lambda: (f'{order_id}', f'{user_name_escaped}', f'{user_id}', f'{volume}', f'{days}', f'{price:,}', f'{old_status}', f"{(f'💰 {refund_status}' if should_refund else f'ℹ️ {refund_status}')}", f"{('آزاد شد' if coupon_applied and coupon_code else 'ندارد')}"), en_parts=lambda: (f'{order_id}', f'{user_name_escaped}', f'{user_id}', f'{volume}', f'{days}', f'{price:,}', f'{old_status}', f"{(f'💰 {refund_status}' if should_refund else f'ℹ️ {refund_status}')}", f"{('Released' if coupon_applied and coupon_code else 'None')}"))
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=t('back_to_orders_d29b01f5a2', lang),
            callback_data="admin_orders"
        )],
        [InlineKeyboardButton(
            text=t('view_user_686cebfd95', lang),
            callback_data=f"admin_user_{user_id}"
        )]
    ])
    
    try:
        await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    except Exception as e:
        logger.debug(f"Failed to edit message in cancel_order_admin, sending new: {e}")
        try:
            await callback.message.delete()
        except Exception:
            pass
        await callback.message.answer(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    
    await callback.answer(t('order_cancelled_ca913ee3c6', lang), show_alert=True)
           
async def fulfill_vpn_order(
    order_id: int,
    approved_by: str = "admin",
    payment_method: str = "card"
) -> Tuple[str, str]:
    """
    سرویس مرکزی تایید پرداخت و تحویل کانفیگ VPN (مستقل از CallbackQuery)
    Returns: ('fulfilled' | 'failed_pending_retry' | 'manual_fulfillment_required', error_message)
    """
    try:
        async with order_guard.lock_order(order_id):
            return await _fulfill_vpn_order_impl(order_id, approved_by=approved_by, payment_method=payment_method)
    except PaymentInProgressError:
        return "failed_pending_retry", "Order approval already in progress"


async def _fulfill_vpn_order_impl(
    order_id: int,
    approved_by: str = "admin",
    payment_method: str = "card"
) -> Tuple[str, str]:
    order = orders.get(str(order_id))
    if not order:
        return "failed_pending_retry", f"Order #{order_id} not found"

    # جلوگیری قطعی از تایید سفارش‌های رد، لغو، منقضی یا حذف‌شده
    if order.get("status") in ("rejected", "cancelled", "expired", "deleted"):
        logger.warning(f"⛔ Order #{order_id} has blocked status '{order.get('status')}'; fulfillment refused.")
        return "order_not_payable", f"Order #{order_id} has blocked status: {order.get('status')}"

    # جلوگیری قطعی از تحویل مجدد (اما اجازه تلاش مجدد در صورت خطای قبلی پنل)
    if _is_order_already_delivered(order):
        logger.warning(f"⚠️ Order #{order_id} was already delivered; duplicate operation ignored.")
        return "fulfilled", "Already delivered"

    user_id = order.get("user_id")
    volume = order.get("volume", 0)
    days = order.get("days", 0)
    price = order.get("price", 0)
    user_info = get_user(user_id)
    user_name = user_info.get("name", f"کاربر_{user_id}")
    lang = user_info.get("lang", "fa")

    # ۱. ثبت تایید پرداخت و انتظار تحویل (بدون علامت‌گذاری delivered/approved قبل از تحویل واقعی در پنل)
    update_order(
        order_id,
        payment_method=payment_method,
        payment_verified=True,
        delivery_status="pending",
    )
    if approved_by != "sms_auto":
        _cancel_sms_reservation_safe(order_id)

    def _finalize_coupon_and_referral() -> None:
        if order.get("discount_source") == "coupon" and not order.get("coupon_consumed"):
            if consume_coupon(user_id):
                update_order(order_id, coupon_consumed=True)

    from services.wg_panel_api import wg_is_enabled as _wg_is_enabled
    from services.wg_panel_service import (
        get_order_wg_config_file as _wg_cfg_for_order,
        is_wg_panel_order as _is_wg_panel_order,
        wg_create_order_peer as _wg_create_order_peer,
    )

    # ۲. بررسی و اجرای سفارش تمدید (Extend)
    parent_order_id = order.get("parent_order_id")
    is_extend = bool(order.get("is_extend")) or (order.get("type") == "extend") or (parent_order_id is not None)
    if is_extend:
        parent_order = orders.get(str(parent_order_id)) if parent_order_id is not None else None
        if not parent_order:
            update_order(order_id, delivery_status="failed_pending_retry")
            return "failed_pending_retry", f"Parent order #{parent_order_id} not found"

        is_wg_ext = _is_wg_panel_order(parent_order) or _is_wg_panel_order(order)
        if is_wg_ext and not _wg_is_enabled():
            update_order(order_id, delivery_status="manual_required")
            return "manual_fulfillment_required", "WireGuard panel is disabled; manual fulfillment required"
        if not is_wg_ext and not is_senai_panel_enabled():
            update_order(order_id, delivery_status="manual_required")
            return "manual_fulfillment_required", "Sanaei panel is disabled; manual fulfillment required"

        final_inbounds = None
        if not is_wg_ext:
            final_inbounds, _ = resolve_order_inbounds(order)
            final_inbounds = await filter_valid_inbounds(final_inbounds) if final_inbounds else []

        old_volume = parent_order.get("volume", 0) or 0
        old_days = parent_order.get("days", 0) or 0

        try:
            ext_ok = await extend_service(
                parent_order_id,
                user_id,
                volume,
                days,
                new_inbounds=final_inbounds or None,
                new_ip_limit=order.get("ip_limit", 0),
                new_category_id=order.get("category_id"),
                new_category_name=order.get("category_name"),
                new_category_name_en=order.get("category_name_en"),
                new_package_id=order.get("package_id"),
            )
        except Exception as ext_err:
            logger.error(f"❌ Error extending order #{order_id} (parent #{parent_order_id}): {ext_err}", exc_info=True)
            update_order(order_id, delivery_status="failed_pending_retry")
            return "failed_pending_retry", str(ext_err)

        if not ext_ok:
            update_order(order_id, delivery_status="failed_pending_retry")
            return "failed_pending_retry", f"Failed to extend service #{parent_order_id}"

        updated_parent = orders.get(str(parent_order_id))
        new_volume = updated_parent.get("volume", 0) if updated_parent else (old_volume + volume)
        new_days = updated_parent.get("days", 0) if updated_parent else (old_days + days)
        ext_updates = {
            "status": "approved",
            "delivery_status": "delivered",
            "approved_date": now_tehran().strftime("%Y-%m-%d %H:%M:%S"),
            "payment_method": payment_method,
            "payment_verified": True,
            "old_volume": old_volume,
            "old_days": old_days,
            "parent_volume": old_volume,
            "parent_days": old_days,
            "new_volume": new_volume,
            "new_days": new_days,
        }
        if final_inbounds:
            ext_updates["inbound_id"] = final_inbounds
        update_order(order_id, **ext_updates)

        _finalize_coupon_and_referral()
        await check_referral_bonus(user_id)
        try:
            from services.conversion_engine import finalize_conversion_on_order_approved
            await finalize_conversion_on_order_approved(bot, user_id, order_id, paid_price=price)
        except Exception as _conv_err:
            logger.warning(f"Conversion hook warning (fulfill_vpn_order extend): {_conv_err}")

        if user_id in user_states and isinstance(user_states[user_id], dict):
            for k in ("is_extend", "extend_order_id", "current_volume", "current_days"):
                user_states[user_id].pop(k, None)

        try:
            await send_sticker(user_id, 'order_approved', '✅')
        except Exception:
            pass
        try:
            await bot.send_message(
                user_id,
                t('your_service_has_been_extend_c243fe1cc2', lang),
                reply_markup=get_extension_success_keyboard(parent_order_id, lang),
            )
        except Exception:
            pass
        return "fulfilled", ""

    # ۳. ساخت کانفیگ جدید (WireGuard یا Sanaei)
    if _is_wg_panel_order(order):
        if not _wg_is_enabled():
            logger.info(f"ℹ️ WireGuard panel is disabled; order #{order_id} requires manual fulfillment.")
            update_order(order_id, delivery_status="manual_required")
            return "manual_fulfillment_required", "WireGuard panel is disabled; manual fulfillment required"

        sub_link = order.get("wg_config_text") or order.get("config_link")
        if not sub_link:
            ok_wg, sub_link, wg_err = await _wg_create_order_peer(
                order_id, user_id, volume, days, category_id=order.get("category_id"), config_file=_wg_cfg_for_order(order)
            )
            if not ok_wg or not sub_link:
                logger.error(f"❌ Error creating WG peer for order #{order_id}: {wg_err}")
                update_order(order_id, delivery_status="failed_pending_retry")
                return "failed_pending_retry", wg_err or "Failed to create peer in WireGuard panel"

        update_order(
            order_id,
            status="approved",
            delivery_status="delivered",
            approved_date=now_tehran().strftime("%Y-%m-%d %H:%M:%S"),
            payment_method=payment_method,
            payment_verified=True,
        )
        _finalize_coupon_and_referral()
        await check_referral_bonus(user_id)
        try:
            from services.conversion_engine import finalize_conversion_on_order_approved
            await finalize_conversion_on_order_approved(bot, user_id, order_id, paid_price=price)
        except Exception as _conv_err:
            logger.warning(f"Conversion hook warning (fulfill_vpn_order wg): {_conv_err}")

        await send_config_with_qr_option(user_id, order_id, volume, days, price, sub_link, lang)
        try:
            await bot.send_message(
                user_id,
                f"{premium_emoji('star', '⭐')} {t('please_rate_our_service_e52df3f954', lang)}",
                reply_markup=get_feedback_keyboard(order_id, lang)
            )
        except Exception:
            pass
        return "fulfilled", ""

    # بررسی وضعیت پنل سنایی
    if not is_senai_panel_enabled():
        logger.info(f"ℹ️ Sanaei panel is disabled; order #{order_id} requires manual fulfillment.")
        update_order(order_id, delivery_status="manual_required")
        return "manual_fulfillment_required", "Sanaei panel is disabled; manual fulfillment required"

    # ساخت کلاینت در پنل سنایی به صورت ایدم‌پوتنت
    email = order.get("email")
    if not email:
        timestamp = int(datetime.now().timestamp())
        email = f"user{user_id}_{timestamp}"

    sub_link = order.get("config_link") or order.get("sub_link")
    resolved_inbounds = None
    if not sub_link:
        resolved_inbounds, _ = resolve_order_inbounds(order)
        resolved_inbounds = await filter_valid_inbounds(resolved_inbounds) if resolved_inbounds else []
        sub_link = await xui_create_client_with_inbound(
            email, volume, days, user_name, user_id,
            resolved_inbounds or None,
            ip_limit=order.get("ip_limit", 0),
        )

    if sub_link:
        update_fields = {
            "status": "approved",
            "delivery_status": "delivered",
            "approved_date": now_tehran().strftime("%Y-%m-%d %H:%M:%S"),
            "payment_method": payment_method,
            "payment_verified": True,
            "config_link": sub_link,
            "sub_link": sub_link,
            "email": email,
        }
        if resolved_inbounds:
            update_fields["inbound_id"] = resolved_inbounds
        update_order(order_id, **update_fields)
        _finalize_coupon_and_referral()
        await check_referral_bonus(user_id)
        try:
            from services.conversion_engine import finalize_conversion_on_order_approved
            await finalize_conversion_on_order_approved(bot, user_id, order_id, paid_price=price)
        except Exception as _conv_err:
            logger.warning(f"Conversion hook warning (fulfill_vpn_order xui): {_conv_err}")

        await send_config_with_qr_option(user_id, order_id, volume, days, price, sub_link, lang)
        try:
            await bot.send_message(
                user_id,
                f"{premium_emoji('star', '⭐')} {t('please_rate_our_service_e52df3f954', lang)}",
                reply_markup=get_feedback_keyboard(order_id, lang)
            )
        except Exception:
            pass
        return "fulfilled", ""
    else:
        logger.error(f"❌ Error creating client in the panel for order #{order_id}; payment verified and ready to retry.")
        update_order(order_id, delivery_status="failed_pending_retry")
        return "failed_pending_retry", "Failed to create client in Sanaei panel"


@router.callback_query(F.data.startswith("approve_order_"))
@admin_only(answer_on_denied=False)
async def approve_order(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get('lang', 'fa')

    order_id = int(callback.data.split("_")[2])
    order = orders.get(str(order_id))

    if not order:
        logger.error(f"Order #{order_id} not found for approval")
        await callback.answer(t('i18n_order_not_found', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return

    if order.get("status") in ("rejected", "cancelled", "expired", "deleted"):
        await callback.answer(t('i18n_order_already_rejected', lang), show_alert=True)
        return

    if _is_order_already_delivered(order):
        await callback.answer(t('i18n_order_already_approved', lang), show_alert=True)
        return

    user_id = order['user_id']
    volume = order['volume']
    days = order['days']
    price = order['price']
    user_info = get_user(user_id)
    user_name = user_info.get('name', f'کاربر_{user_id}')
    logger.info(f"admin approved order #{order_id} started")
    await callback.message.edit_text(t('i18n_order_processing', lang, fa_parts=lambda: (order_id,), en_parts=lambda: (order_id,)))

    status_result, err_msg = await fulfill_vpn_order(order_id, approved_by="admin", payment_method="card")

    if status_result == "fulfilled":
        sub_link = orders[str(order_id)].get("config_link", "")
        await callback.message.edit_text(
            t('i18n_order_approved_admin', lang, fa_parts=lambda: (order_id, user_name, user_id, volume, days, sub_link[:40]), en_parts=lambda: (order_id, user_name, user_id, volume, days, sub_link[:40]))
        )
    elif status_result == "order_not_payable":
        await callback.message.edit_text(f"⛔ <code>{html.escape(err_msg)}</code>", parse_mode=ParseMode.HTML)
    elif status_result == "manual_fulfillment_required":
        user_states[callback.from_user.id] = {
            'awaiting_config': True,
            'order_id': order_id,
            'user_id': user_id,
            'volume': volume,
            'days': days,
            'price': price
        }
        await callback.message.answer(t('please_send_the_config_link_294d282898', lang))
    else:
        # خطای پنل سنایی؛ دکمه تلاش مجدد نمایش داده می‌شود
        await callback.message.edit_text(
            t('i18n_order_retry_needed', lang, fa_parts=lambda: (err_msg,), en_parts=lambda: (err_msg,)),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t('i18n_retry_delivery', lang), callback_data=f"sms_retry_{order_id}_0")
            ]]),
            parse_mode=ParseMode.HTML
        )

    await safe_answer(callback)

@router.callback_query(F.data.startswith("reject_order_"))
@admin_only(answer_on_denied=False)
async def reject_order(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get('lang', 'fa')
    order_id = int(callback.data.split("_")[2])
    order = orders.get(str(order_id))
    if order:
        update_order(order_id, status='rejected')
        _cancel_sms_reservation_safe(order_id)
        user_lang = get_user(order['user_id']).get('lang', 'fa')
        try:
            await bot.send_message(order['user_id'], 
                f"{premium_emoji('fail', '❌')} {t('order_has_been_rejected_c2786f4c23', user_lang, fa_parts=lambda: (f'{order_id}',), en_parts=lambda: (f'{order_id}',))}")
            logger.info(f"Order #{order_id} rejected - message sent to user")
        except Exception as e:
            logger.error(f"Error sending order rejection message: {e}")
        await callback.answer(t('order_rejected_4e32e0cc33', lang), show_alert=True)
    await admin_orders(callback)


# ═══════════════════════════════════════════════════════════════════════════
# 👑 مدیریت کامل سفارش توسط ادمین (قطع/وصل، ریست ترافیک، IP/HWID، تمدید دلخواه)
# ═══════════════════════════════════════════════════════════════════════════

async def _rerender_view_order(callback: CallbackQuery, order_id: int) -> None:
    """Re-render `view_order_{order_id}` consistently after an admin mutation."""
    try:
        updated_cb = callback.model_copy(update={"data": f"view_order_{order_id}"})
        await _render_view_order(updated_cb, order_id, sync_with_panel=False)
    except Exception as exc:
        logger.error(f"Error refreshing view_order_{order_id}: {exc}")


@router.callback_query(F.data.regexp(r"^admin_ord_toggle_\d+$"))
@admin_only
async def admin_order_toggle_enable(callback: CallbackQuery):
    """فعال یا غیرفعال کردن فوری سرویس در پنل (سنایی و وایرگارد)."""
    lang = get_user(callback.from_user.id).get("lang", "fa")
    order_id = int(callback.data.split("_")[-1])
    order = orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return

    from services.wg_panel_api import wg_block_peer, wg_is_enabled, wg_unblock_peer
    from services.wg_panel_service import get_order_wg_config_file, get_order_wg_peer_name, is_wg_panel_order

    if is_wg_panel_order(order):
        if not wg_is_enabled():
            await callback.answer(t('i18n_admin_panel_disconnected', lang), show_alert=True)
            return
        peer_name = get_order_wg_peer_name(order)
        cfg_file = get_order_wg_config_file(order)
        if not peer_name:
            await callback.answer(t('i18n_info_unavailable', lang), show_alert=True)
            return
        currently_active = bool(order.get("is_active_in_panel", order.get("status") == "approved"))
        if currently_active:
            ok, err = await wg_block_peer(peer_name, cfg_file)
            new_enable = False
        else:
            ok, err = await wg_unblock_peer(peer_name, cfg_file)
            new_enable = True
        if not ok:
            await callback.answer(f"❌ {err or 'WG error'}", show_alert=True)
            return
    else:
        if not is_senai_panel_enabled():
            await callback.answer(t('i18n_admin_panel_disconnected', lang), show_alert=True)
            return
        email = get_order_client_email(order)
        if not email:
            await callback.answer(t('i18n_info_unavailable', lang), show_alert=True)
            return
        client_info = await xui_get_client_info(email)
        if not client_info:
            await callback.answer("❌ کلاینت در پنل پیدا نشد" if lang == "fa" else "❌ Client not found in panel", show_alert=True)
            return
        new_enable = not bool(client_info.get("enable", True))
        ok, err = await xui_update_client_fields(email, {"enable": new_enable})
        if not ok:
            await callback.answer(f"❌ {err}", show_alert=True)
            return

    new_status = "approved" if new_enable else "inactive"
    update_order(
        order_id,
        is_active_in_panel=new_enable,
        status=new_status,
        admin_disabled=(not new_enable),
        user_paused=False,
        updated_at=now_tehran_iso(),
    )
    msg = (
        ("🟢 سرویس در پنل فعال شد." if new_enable else "🔴 سرویس در پنل غیرفعال شد.")
        if lang == "fa"
        else ("🟢 Service enabled in panel." if new_enable else "🔴 Service disabled in panel.")
    )
    await callback.answer(msg, show_alert=True)
    await _rerender_view_order(callback, order_id)


@router.callback_query(F.data.regexp(r"^admin_ord_reset_\d+$"))
@admin_only
async def admin_order_reset_prompt(callback: CallbackQuery):
    """تاییدیه ریست ترافیک مصرفی سرویس توسط ادمین."""
    lang = get_user(callback.from_user.id).get("lang", "fa")
    order_id = int(callback.data.split("_")[-1])
    order = orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return

    text = (
        f"⚠️ <b>تأیید ریست ترافیک سفارش #{order_id}</b>\n\n"
        f"آیا مطمئن هستید که حجم مصرف‌شده این سرویس در پنل صفر شود؟\n"
        f"<i>(مدت اعتبار و حجم کل دست‌نخورده باقی می‌مانند.)</i>"
        if lang == "fa"
        else
        f"⚠️ <b>Confirm Traffic Reset · Order #{order_id}</b>\n\n"
        f"Reset this client's used traffic counters back to zero?\n"
        f"<i>(Expiry time and total volume remain unchanged.)</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ بله، صفر شود" if lang == "fa" else "✅ Yes, Reset",
            callback_data=f"admin_ord_reset_ok_{order_id}",
            style="danger",
        ),
        InlineKeyboardButton(
            text=t('back_to_order_756d7fac90', lang),
            callback_data=f"view_order_{order_id}",
        ),
    ]])
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.regexp(r"^admin_ord_reset_ok_\d+$"))
@admin_only
async def admin_order_reset_confirm(callback: CallbackQuery):
    """اجرای ریست ترافیک سفارش روی پنل."""
    lang = get_user(callback.from_user.id).get("lang", "fa")
    order_id = int(callback.data.split("_")[-1])
    order = orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return

    from services.wg_panel_api import wg_reset_traffic
    from services.wg_panel_service import get_order_wg_config_file, get_order_wg_peer_name, is_wg_panel_order

    if is_wg_panel_order(order):
        peer_name = get_order_wg_peer_name(order)
        cfg_file = get_order_wg_config_file(order)
        ok, err = await wg_reset_traffic(peer_name or "", cfg_file)
        if not ok:
            await callback.answer(f"❌ {err or 'Reset failed'}", show_alert=True)
            return
    else:
        email = get_order_client_email(order)
        if not email or not is_senai_panel_enabled():
            await callback.answer(t('i18n_info_unavailable', lang), show_alert=True)
            return
        ok = await xui_reset_client_traffic(email, normalize_inbound_ids(order.get("inbound_id")))
        if not ok:
            await callback.answer("❌ خطا در ریست ترافیک روی پنل" if lang == "fa" else "❌ Traffic reset failed", show_alert=True)
            return

    update_order(order_id, updated_at=now_tehran_iso())
    await callback.answer("✅ ترافیک مصرفی با موفقیت صفر شد!" if lang == "fa" else "✅ Traffic reset successfully!", show_alert=True)
    await _rerender_view_order(callback, order_id)


async def _render_admin_order_net_panel(callback: CallbackQuery, order_id: int, lang: str) -> None:
    """نمایش کنترل کامل IP و Device ID (HWID) سرویس برای ادمین."""
    order = orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return
    email = get_order_client_email(order)
    if not email or not is_senai_panel_enabled():
        await callback.answer(t('i18n_info_unavailable', lang), show_alert=True)
        return

    client_info = await xui_get_client_info(email)
    if not client_info:
        await callback.answer("❌ کلاینت در پنل یافت نشد" if lang == "fa" else "❌ Client not found", show_alert=True)
        return

    traffic = await xui_get_client_traffic(email)
    online_status = await xui_get_client_online_status(email, traffic, force_refresh=True)
    ips = await xui_get_client_ips(email)
    hwids = await xui_get_client_hwids(email)

    cur_ip = int(client_info.get("limitIp") or 0)
    cur_hwid = int(client_info.get("limitHwid") or 0)
    admin_ip_cap = get_order_admin_ip_cap(order, client_info)
    admin_hwid_cap = get_order_admin_hwid_cap(order, client_info)

    online_txt = format_online_status_line(online_status, lang=lang).strip()
    if not online_txt:
        online_txt = "⚪ وضعیت اتصال: هنوز اتصالی ثبت نشده" if lang == "fa" else "⚪ Connection: No activity logged"

    if ips is None:
        ip_lines = "<i>پشتیبانی نشد یا خطا در دریافت</i>" if lang == "fa" else "<i>Unavailable</i>"
    elif not ips:
        ip_lines = "<i>خالی</i>" if lang == "fa" else "<i>Empty</i>"
    else:
        ip_lines = "\n".join(f"  • <code>{html.escape(x)}</code>" for x in ips[:15])

    if hwids is None:
        hwid_lines = "<i>این نسخه از پنل از HWID پشتیبانی نمی‌کند</i>" if lang == "fa" else "<i>HWID API unsupported</i>"
    elif not hwids:
        hwid_lines = "<i>هیچ دستگاهی ثبت نشده</i>" if lang == "fa" else "<i>None</i>"
    else:
        hwid_parts = []
        for idx, dev in enumerate(hwids[:8], 1):
            dev_id = dev.get("hwid") or str(dev.get("id") or "-")
            model = " · ".join(p for p in (dev.get("deviceModel"), dev.get("deviceOs")) if p)
            seen = format_jalali_datetime(dev.get("lastSeen") or dev.get("firstSeen"), lang=lang) if (dev.get("lastSeen") or dev.get("firstSeen")) else "-"
            hwid_parts.append(f"  {idx}. {html.escape(model) + ' ' if model else ''}<code>{html.escape(dev_id)}</code> ({seen})")
        hwid_lines = "\n".join(hwid_parts)

    if lang == "fa":
        text = (
            f"📱 <b>مدیریت IP و دستگاه‌ها · سفارش #{order_id}</b>\n"
            f"📧 <code>{html.escape(email)}</code>\n"
            f"{online_txt}\n\n"
            f"👤 <b>محدودیت IP پنل:</b> {'♾️ نامحدود' if cur_ip == 0 else cur_ip} | <b>سقف ادمین:</b> {'♾️ نامحدود' if admin_ip_cap == 0 else admin_ip_cap}\n"
            f"📱 <b>محدودیت HWID پنل:</b> {'غیرفعال' if cur_hwid == 0 else cur_hwid} | <b>سقف ادمین:</b> {'آزاد' if admin_hwid_cap == 0 else admin_hwid_cap}\n\n"
            f"🌐 <b>IPهای متصل:</b>\n{ip_lines}\n\n"
            f"🔐 <b>دستگاه‌های HWID ثبت‌شده:</b>\n{hwid_lines}"
        )
    else:
        text = (
            f"📱 <b>IP & Device Manager · Order #{order_id}</b>\n"
            f"📧 <code>{html.escape(email)}</code>\n"
            f"{online_txt}\n\n"
            f"👤 <b>Panel IP Limit:</b> {'♾️ Unlimited' if cur_ip == 0 else cur_ip} | <b>Admin Cap:</b> {'♾️ Unlimited' if admin_ip_cap == 0 else admin_ip_cap}\n"
            f"📱 <b>Panel HWID Limit:</b> {'Off' if cur_hwid == 0 else cur_hwid} | <b>Admin Cap:</b> {'Unlocked' if admin_hwid_cap == 0 else admin_hwid_cap}\n\n"
            f"🌐 <b>Connected IPs:</b>\n{ip_lines}\n\n"
            f"🔐 <b>Registered HWIDs:</b>\n{hwid_lines}"
        )

    rows: List[List[InlineKeyboardButton]] = []
    # Admin IP cap presets
    ip_presets = [0, 1, 2, 3, 4, 5, 10]
    rows.append([
        InlineKeyboardButton(
            text=("✅ " if v == admin_ip_cap else "") + ("IP:∞" if v == 0 else f"IP:{v}"),
            callback_data=f"admin_ord_ipcap_{order_id}_{v}",
        )
        for v in ip_presets[:4]
    ])
    rows.append([
        InlineKeyboardButton(
            text=("✅ " if v == admin_ip_cap else "") + f"IP:{v}",
            callback_data=f"admin_ord_ipcap_{order_id}_{v}",
        )
        for v in ip_presets[4:]
    ])

    rows.append([InlineKeyboardButton(
        text="🔓 پاک‌سازی IPهای متصل" if lang == "fa" else "🔓 Clear Client IPs",
        callback_data=f"admin_ord_ipclear_{order_id}",
        style="primary",
    )])

    if hwids is not None:
        hwid_presets = [0, 1, 2, 3, 4]
        rows.append([
            InlineKeyboardButton(
                text=("✅ " if v == cur_hwid else "") + ("HWID:0" if v == 0 else f"HWID:{v}"),
                callback_data=f"admin_ord_hwidcap_{order_id}_{v}",
            )
            for v in hwid_presets
        ])
        del_row = [
            InlineKeyboardButton(
                text=f"🗑 حذف HWID #{idx}",
                callback_data=f"admin_ord_hwidd_{order_id}_{dev.get('id')}",
            )
            for idx, dev in enumerate(hwids[:6], 1)
            if dev.get("id") is not None
        ]
        for i in range(0, len(del_row), 2):
            rows.append(del_row[i:i + 2])
        if hwids:
            rows.append([InlineKeyboardButton(
                text="🗑 ریست همه HWIDها" if lang == "fa" else "🗑 Clear All HWIDs",
                callback_data=f"admin_ord_hwidclr_{order_id}",
                style="danger",
            )])

    rows.append([
        InlineKeyboardButton(text=t('refresh_cda5094083', lang), callback_data=f"admin_ord_net_{order_id}", style="primary"),
        InlineKeyboardButton(text=t('back_to_order_756d7fac90', lang), callback_data=f"view_order_{order_id}"),
    ])
    await safe_edit_or_send_text(callback, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=ParseMode.HTML)


@router.callback_query(F.data.regexp(r"^admin_ord_net_\d+$"))
@admin_only
async def admin_order_net_panel(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    order_id = int(callback.data.split("_")[-1])
    await _render_admin_order_net_panel(callback, order_id, lang)
    await safe_answer(callback)


@router.callback_query(F.data.regexp(r"^admin_ord_ipcap_\d+_\d+$"))
@admin_only
async def admin_order_set_ip_cap(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    parts = callback.data.split("_")
    order_id, new_val = int(parts[3]), int(parts[4])
    order = orders.get(str(order_id))
    email = get_order_client_email(order) if order else None
    if not order or not email:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return
    ok, err = await xui_update_client_fields(email, {"limitIp": new_val})
    if not ok:
        await callback.answer(f"❌ {err}", show_alert=True)
        return
    update_order(order_id, ip_limit=new_val, admin_ip_limit=new_val, user_ip_limit=new_val, updated_at=now_tehran_iso())
    await callback.answer(f"✅ سقف IP روی {'نامحدود' if new_val == 0 else new_val} تنظیم شد", show_alert=True)
    await _render_admin_order_net_panel(callback, order_id, lang)


@router.callback_query(F.data.regexp(r"^admin_ord_ipclear_\d+$"))
@admin_only
async def admin_order_ip_clear(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    order_id = int(callback.data.split("_")[-1])
    order = orders.get(str(order_id))
    email = get_order_client_email(order) if order else None
    if not email:
        await callback.answer(t('i18n_info_unavailable', lang), show_alert=True)
        return
    ok = await xui_clear_client_ips(email)
    await callback.answer("✅ IPهای متصل پاک شدند" if ok else "❌ خطا در پاک‌سازی IP", show_alert=True)
    await _render_admin_order_net_panel(callback, order_id, lang)


@router.callback_query(F.data.regexp(r"^admin_ord_hwidcap_\d+_\d+$"))
@admin_only
async def admin_order_set_hwid_cap(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    parts = callback.data.split("_")
    order_id, new_val = int(parts[3]), int(parts[4])
    order = orders.get(str(order_id))
    email = get_order_client_email(order) if order else None
    if not order or not email:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return
    ok, err = await xui_update_client_fields(email, {"limitHwid": new_val})
    if not ok:
        await callback.answer(f"❌ {err}", show_alert=True)
        return
    update_order(order_id, admin_hwid_limit=new_val, updated_at=now_tehran_iso())
    await callback.answer(f"✅ سقف HWID روی {new_val} تنظیم شد", show_alert=True)
    await _render_admin_order_net_panel(callback, order_id, lang)


@router.callback_query(F.data.regexp(r"^admin_ord_hwidd_\d+_.+$"))
@admin_only
async def admin_order_hwid_delete(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    raw = callback.data[len("admin_ord_hwidd_"):]
    oid_s, hwid_id = raw.split("_", 1)
    order_id = int(oid_s)
    order = orders.get(str(order_id))
    email = get_order_client_email(order) if order else None
    if not email:
        await callback.answer(t('i18n_info_unavailable', lang), show_alert=True)
        return
    ok = await xui_delete_client_hwid(email, hwid_id)
    await callback.answer("✅ HWID حذف شد" if ok else "❌ خطا در حذف HWID", show_alert=True)
    await _render_admin_order_net_panel(callback, order_id, lang)


@router.callback_query(F.data.regexp(r"^admin_ord_hwidclr_\d+$"))
@admin_only
async def admin_order_hwid_clear(callback: CallbackQuery):
    lang = get_user(callback.from_user.id).get("lang", "fa")
    order_id = int(callback.data.split("_")[-1])
    order = orders.get(str(order_id))
    email = get_order_client_email(order) if order else None
    if not email:
        await callback.answer(t('i18n_info_unavailable', lang), show_alert=True)
        return
    ok = await xui_clear_client_hwids(email)
    await callback.answer("✅ همه HWIDها پاک شدند" if ok else "❌ خطا در پاک‌سازی HWIDها", show_alert=True)
    await _render_admin_order_net_panel(callback, order_id, lang)


# ─── ویزارد تمدید / ویرایش دلخواه سفارش توسط ادمین (سنایی و وایرگارد) ───

async def _fetch_order_live_summary(order: dict, lang: str) -> Dict[str, Any]:
    """Fetch current live panel snapshot for admin custom extend wizard."""
    from services.wg_panel_service import is_wg_panel_order, wg_fetch_order_models
    if is_wg_panel_order(order):
        wg_client, wg_traffic, _ = await wg_fetch_order_models(order)
        if not wg_client:
            return {"ok": False, "is_wg": True, "error": "پیر در پنل وایرگارد پیدا نشد"}
        tot_b = int(wg_client.get("totalGB") or 0)
        used_b = int((wg_traffic or {}).get("total") or 0)
        rem_mins = int(wg_client.get("wg_remaining_minutes") or 0)
        return {
            "ok": True,
            "is_wg": True,
            "total_gb": tot_b / (1024 ** 3),
            "used_gb": used_b / (1024 ** 3),
            "is_unlimited": False,
            "expiry_ms": int(wg_client.get("expiryTime") or 0),
            "remaining_days": round(rem_mins / 1440.0, 1),
            "limit_ip": 0,
            "enable": bool(wg_client.get("enable", True)),
        }

    email = get_order_client_email(order)
    if not email or not is_senai_panel_enabled():
        return {"ok": False, "is_wg": False, "error": "پنل سنایی متصل نیست یا ایمیل نامعتبر است"}
    client_info = await xui_get_client_info(email)
    if not client_info:
        return {"ok": False, "is_wg": False, "error": "کلاینت در پنل پیدا نشد"}
    traffic = await xui_get_client_traffic(email)
    tot_b = int(client_info.get("totalGB") or 0)
    up_b = int((traffic or {}).get("up") or 0)
    down_b = int((traffic or {}).get("down") or 0)
    return {
        "ok": True,
        "is_wg": False,
        "email": email,
        "client": client_info,
        "total_gb": tot_b / (1024 ** 3) if tot_b > 0 else 0.0,
        "used_gb": (up_b + down_b) / (1024 ** 3),
        "is_unlimited": (tot_b == 0),
        "expiry_ms": int(client_info.get("expiryTime") or 0),
        "limit_ip": int(client_info.get("limitIp") or 0),
        "enable": bool(client_info.get("enable", True)),
    }


def _build_admin_ext_prompt(order_id: int, draft: dict, live: dict, lang: str) -> Tuple[str, InlineKeyboardMarkup]:
    """Build step prompt card for admin custom extend/edit."""
    is_wg = bool(live.get("is_wg"))
    mode = draft.get("mode", "add")
    mode_label = (
        ("➕ افزودن به سرویس فعلی (تجمعی)" if mode == "add" else "🔄 جایگزینی از صفر (تنظیم جدید)")
        if lang == "fa"
        else ("➕ Add to Current (Cumulative)" if mode == "add" else "🔄 Replace From Scratch")
    )
    cur_vol_str = "♾️ نامحدود" if live.get("is_unlimited") else f"{live.get('total_gb', 0):.1f} GB"
    cur_used_str = f"{live.get('used_gb', 0):.2f} GB"
    exp_ms = int(live.get("expiry_ms") or 0)
    cur_exp_str = format_jalali_datetime(exp_ms, lang=lang) if exp_ms > 0 else ("نامحدود" if lang == "fa" else "Unlimited")
    cur_ip = int(live.get("limit_ip") or 0)
    step = draft.get("step", "input")

    if lang == "fa":
        step_hint = (
            "📝 <b>تعداد روز تمدید</b> را وارد کنید (مثلاً <code>30</code>):"
            if step == "days"
            else (
                "📝 <b>تعداد IP مجاز جدید</b> را بفرستید (<code>0</code> = نامحدود):"
                if step == "ip"
                else (
                    "📝 مقدار <b>حجم (GB)</b> و <b>زمان (روز)</b> دلخواه خود را بفرستید:\n"
                    "• <b>یکجا:</b> <code>50 30</code> (۵۰ گیگ / ۳۰ روز)"
                    + ("" if is_wg else " یا <code>0 30</code> (نامحدود / ۳۰ روز) یا <code>0 30 4</code> (همراه ۴ کاربره)")
                    + "\n• <b>گام‌به‌گام:</b> ابتدا فقط حجم را بفرستید، سپس تعداد روز را وارد کنید."
                    + ("\n<i>(در وایرگارد حجم باید بین ۰.۱ تا ۱۰۲۴ گیگ باشد.)</i>" if is_wg else "\n<i>(عدد 0 برای حجم به معنی نامحدود است.)</i>")
                )
            )
        )
        vol_entered = ""
        if draft.get("volume") is not None and step == "days":
            v_disp = "♾️ نامحدود" if draft["volume"] == 0 else f"{draft['volume']:g} GB"
            vol_entered = f"\n✅ <b>حجم انتخابی:</b> {v_disp}"
        text = (
            f"🔄 <b>تمدید / ویرایش دلخواه سفارش #{order_id}</b>\n\n"
            f"⚙️ <b>حالت فعلی:</b> {mode_label}\n"
            f"📦 <b>حجم فعلی پنل:</b> {cur_vol_str} (مصرف: {cur_used_str})\n"
            f"⏳ <b>انقضای فعلی:</b> {cur_exp_str}\n"
            + ("" if is_wg else f"👤 <b>IP Limit فعلی:</b> {'♾️ نامحدود' if cur_ip == 0 else cur_ip}\n")
            + f"{vol_entered}\n\n{step_hint}"
        )
    else:
        step_hint = (
            "📝 Enter <b>days</b> to add/set (e.g. <code>30</code>):"
            if step == "days"
            else (
                "📝 Enter new <b>IP limit</b> (<code>0</code> = unlimited):"
                if step == "ip"
                else (
                    "📝 Send custom <b>volume (GB)</b> and <b>days</b>:\n"
                    "• <b>One-line:</b> <code>50 30</code>"
                    + ("" if is_wg else " or <code>0 30</code> (unlimited) or <code>0 30 4</code> (with IP cap)")
                    + "\n• <b>Step-by-step:</b> send volume first, then days."
                )
            )
        )
        text = (
            f"🔄 <b>Custom Extend / Edit · Order #{order_id}</b>\n\n"
            f"⚙️ <b>Mode:</b> {mode_label}\n"
            f"📦 <b>Current Volume:</b> {cur_vol_str} (Used: {cur_used_str})\n"
            f"⏳ <b>Current Expiry:</b> {cur_exp_str}\n\n{step_hint}"
        )

    rows = [
        [
            InlineKeyboardButton(
                text=("✅ " if mode == "add" else "") + ("➕ افزودن (تجمعی)" if lang == "fa" else "➕ Add (Cumulative)"),
                callback_data=f"admin_ext_mode_{order_id}_add",
                style="primary" if mode == "add" else None,
            ),
            InlineKeyboardButton(
                text=("✅ " if mode == "replace" else "") + ("🔄 جایگزینی از صفر" if lang == "fa" else "🔄 Replace New"),
                callback_data=f"admin_ext_mode_{order_id}_replace",
                style="primary" if mode == "replace" else None,
            ),
        ],
    ]
    if step == "input":
        presets = [(30, 30), (50, 30), (100, 30), (200, 30)] if is_wg else [(0, 30), (20, 30), (50, 30), (100, 30)]
        rows.append([
            InlineKeyboardButton(
                text=("♾️ 30d" if v == 0 else f"{v}G/{d}d"),
                callback_data=f"admin_ext_preset_{order_id}_{v}_{d}",
            )
            for v, d in presets
        ])
    rows.append([InlineKeyboardButton(
        text="❌ انصراف" if lang == "fa" else "❌ Cancel",
        callback_data=f"admin_ext_cancel_{order_id}",
        style="danger",
    )])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _build_admin_ext_preview(order_id: int, draft: dict, live: dict, lang: str) -> Tuple[str, InlineKeyboardMarkup]:
    """Build confirmation preview showing exact before/after metrics."""
    is_wg = bool(live.get("is_wg"))
    mode = draft.get("mode", "add")
    vol = float(draft.get("volume") or 0.0)
    days = int(draft.get("days") or 30)
    reset_traffic = bool(draft.get("reset_traffic", False))
    notify_user = bool(draft.get("notify_user", True))

    cur_exp_ms = int(live.get("expiry_ms") or 0)
    now_dt = datetime.now()
    if mode == "replace":
        target_vol = vol
        target_exp_dt = now_dt + timedelta(days=days)
    else:
        if vol == 0 or live.get("is_unlimited"):
            target_vol = 0.0
        else:
            target_vol = float(live.get("total_gb") or 0.0) + vol
        base_dt = datetime.fromtimestamp(cur_exp_ms / 1000) if cur_exp_ms > 0 else now_dt
        if base_dt < now_dt:
            base_dt = now_dt
        target_exp_dt = base_dt + timedelta(days=days)

    vol_txt = "♾️ نامحدود" if target_vol == 0 else f"{target_vol:g} GB"
    exp_txt = format_jalali_datetime(target_exp_dt, lang=lang)
    cur_ip = int(live.get("limit_ip") or 0)
    new_ip = draft.get("ip_limit")
    final_ip = cur_ip if new_ip is None else int(new_ip)
    ip_txt = "♾️ نامحدود" if final_ip == 0 else f"{final_ip} کاربر"

    if lang == "fa":
        text = (
            f"📋 <b>پیش‌نمایش تمدید / ویرایش سفارش #{order_id}</b>\n\n"
            f"⚙️ <b>حالت:</b> {'➕ تمدید تجمعی' if mode == 'add' else '🔄 جایگزینی از صفر'}\n"
            f"📦 <b>حجم نهایی پنل:</b> {vol_txt}\n"
            f"⏳ <b>انقضای نهایی:</b> {exp_txt}\n"
            + ("" if is_wg else f"👤 <b>محدودیت IP:</b> {ip_txt}\n")
            + f"🔄 <b>ریست مصرف فعلی:</b> {'✅ بله' if reset_traffic else '❌ خیر'}\n"
            + f"📢 <b>اطلاع به کاربر:</b> {'✅ ارسال پیام' if notify_user else '🔕 اعمال بی‌صدا'}\n\n"
            f"آیا اعمال شود؟"
        )
    else:
        text = (
            f"📋 <b>Preview Custom Extend · Order #{order_id}</b>\n\n"
            f"⚙️ <b>Mode:</b> {'➕ Cumulative' if mode == 'add' else '🔄 Replace'}\n"
            f"📦 <b>Final Volume:</b> {'♾️ Unlimited' if target_vol == 0 else f'{target_vol:g} GB'}\n"
            f"⏳ <b>Final Expiry:</b> {exp_txt}\n"
            + ("" if is_wg else f"👤 <b>IP Limit:</b> {'♾️ Unlimited' if final_ip == 0 else final_ip}\n")
            + f"🔄 <b>Reset Traffic:</b> {'✅ Yes' if reset_traffic else '❌ No'}\n"
            + f"📢 <b>Notify User:</b> {'✅ Yes' if notify_user else '🔕 Silent'}\n\n"
            f"Proceed?"
        )

    rows = [
        [
            InlineKeyboardButton(
                text=("🔄 ریست مصرف: ✅" if reset_traffic else "🔄 ریست مصرف: ❌") if lang == "fa" else ("🔄 Reset: ✅" if reset_traffic else "🔄 Reset: ❌"),
                callback_data=f"admin_ext_tog_{order_id}_reset",
            ),
            InlineKeyboardButton(
                text=("📢 پیام کاربر: ✅" if notify_user else "🔕 بی‌صدا") if lang == "fa" else ("📢 Notify: ✅" if notify_user else "🔕 Silent"),
                callback_data=f"admin_ext_tog_{order_id}_notify",
            ),
        ],
    ]
    if not is_wg:
        rows.append([InlineKeyboardButton(
            text="👤 تغییر سقف IP" if lang == "fa" else "👤 Edit IP Limit",
            callback_data=f"admin_ext_ip_{order_id}",
        )])
    rows.append([
        InlineKeyboardButton(
            text="✅ تایید و اعمال روی پنل" if lang == "fa" else "✅ Apply to Panel",
            callback_data=f"admin_ext_apply_{order_id}",
            style="success",
        ),
        InlineKeyboardButton(
            text="❌ انصراف" if lang == "fa" else "❌ Cancel",
            callback_data=f"admin_ext_cancel_{order_id}",
            style="danger",
        ),
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.regexp(r"^admin_ord_ext_\d+$"))
@admin_only
async def admin_order_extend_start(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    order_id = int(callback.data.split("_")[-1])
    order = orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return

    live = await _fetch_order_live_summary(order, lang)
    if not live.get("ok"):
        await callback.answer(f"❌ {live.get('error', 'Panel error')}", show_alert=True)
        return

    draft = {
        "order_id": order_id,
        "step": "input",
        "mode": "add",
        "volume": None,
        "days": None,
        "ip_limit": None,
        "reset_traffic": False,
        "notify_user": True,
    }
    user_states[admin_id] = {"admin_edit_svc": draft}
    text, kb = _build_admin_ext_prompt(order_id, draft, live, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.regexp(r"^admin_ext_mode_\d+_(add|replace)$"))
@admin_only
async def admin_order_extend_mode(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split("_")
    order_id, mode = int(parts[3]), parts[4]
    order = orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return
    draft = (user_states.get(admin_id) or {}).get("admin_edit_svc")
    if not draft or draft.get("order_id") != order_id:
        draft = {"order_id": order_id, "step": "input", "volume": None, "days": None, "ip_limit": None, "notify_user": True}
    draft["mode"] = mode
    draft["reset_traffic"] = (mode == "replace")
    user_states[admin_id] = {"admin_edit_svc": draft}
    live = await _fetch_order_live_summary(order, lang)
    if not live.get("ok"):
        await callback.answer(f"❌ {live.get('error')}", show_alert=True)
        return
    if draft.get("step") == "confirm":
        text, kb = _build_admin_ext_preview(order_id, draft, live, lang)
    else:
        text, kb = _build_admin_ext_prompt(order_id, draft, live, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.regexp(r"^admin_ext_preset_\d+_\d+_\d+$"))
@admin_only
async def admin_order_extend_preset(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split("_")
    order_id, vol, days = int(parts[3]), float(parts[4]), int(parts[5])
    order = orders.get(str(order_id))
    if not order:
        await callback.answer(t('i18n_order_not_found', lang), show_alert=True)
        return
    draft = (user_states.get(admin_id) or {}).get("admin_edit_svc")
    if not draft or draft.get("order_id") != order_id:
        draft = {"order_id": order_id, "mode": "add", "ip_limit": None, "reset_traffic": False, "notify_user": True}
    draft["volume"] = vol
    draft["days"] = days
    draft["step"] = "confirm"
    if vol == 0:
        draft["reset_traffic"] = True
    user_states[admin_id] = {"admin_edit_svc": draft}
    live = await _fetch_order_live_summary(order, lang)
    if not live.get("ok"):
        await callback.answer(f"❌ {live.get('error')}", show_alert=True)
        return
    text, kb = _build_admin_ext_preview(order_id, draft, live, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.regexp(r"^admin_ext_tog_\d+_(reset|notify)$"))
@admin_only
async def admin_order_extend_toggle_opt(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split("_")
    order_id, opt = int(parts[3]), parts[4]
    draft = (user_states.get(admin_id) or {}).get("admin_edit_svc")
    if not draft or draft.get("order_id") != order_id:
        await callback.answer(t('i18n_order_process_error', lang), show_alert=True)
        return
    if opt == "reset":
        draft["reset_traffic"] = not bool(draft.get("reset_traffic"))
    else:
        draft["notify_user"] = not bool(draft.get("notify_user"))
    live = await _fetch_order_live_summary(orders[str(order_id)], lang)
    if not live.get("ok"):
        await callback.answer(f"❌ {live.get('error')}", show_alert=True)
        return
    text, kb = _build_admin_ext_preview(order_id, draft, live, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.regexp(r"^admin_ext_ip_\d+$"))
@admin_only
async def admin_order_extend_ip_prompt(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    order_id = int(callback.data.split("_")[-1])
    draft = (user_states.get(admin_id) or {}).get("admin_edit_svc")
    if not draft or draft.get("order_id") != order_id:
        await callback.answer(t('i18n_order_process_error', lang), show_alert=True)
        return
    draft["step"] = "ip"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="♾️ 0", callback_data=f"admin_ext_ipset_{order_id}_0"),
            InlineKeyboardButton(text="1", callback_data=f"admin_ext_ipset_{order_id}_1"),
            InlineKeyboardButton(text="2", callback_data=f"admin_ext_ipset_{order_id}_2"),
            InlineKeyboardButton(text="3", callback_data=f"admin_ext_ipset_{order_id}_3"),
        ],
        [
            InlineKeyboardButton(text="4", callback_data=f"admin_ext_ipset_{order_id}_4"),
            InlineKeyboardButton(text="5", callback_data=f"admin_ext_ipset_{order_id}_5"),
            InlineKeyboardButton(text="10", callback_data=f"admin_ext_ipset_{order_id}_10"),
        ],
        [InlineKeyboardButton(text="🔙 بازگشت" if lang == "fa" else "🔙 Back", callback_data=f"admin_ext_ipset_{order_id}_keep")],
    ])
    msg_txt = (
        "👤 <b>تنظیم تعداد IP مجاز (سقف ادمین)</b>\n\nیک عدد انتخاب کنید یا عدد دلخواه بفرستید (<code>0</code> = نامحدود):"
        if lang == "fa"
        else "👤 <b>Set Concurrent IP Limit</b>\n\nChoose a preset or send an integer (<code>0</code> = unlimited):"
    )
    await safe_edit_or_send_text(callback, msg_txt, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.regexp(r"^admin_ext_ipset_\d+_(\d+|keep)$"))
@admin_only
async def admin_order_extend_ip_set(callback: CallbackQuery):
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    parts = callback.data.split("_")
    order_id, raw_val = int(parts[3]), parts[4]
    draft = (user_states.get(admin_id) or {}).get("admin_edit_svc")
    if not draft or draft.get("order_id") != order_id:
        await callback.answer(t('i18n_order_process_error', lang), show_alert=True)
        return
    if raw_val != "keep":
        draft["ip_limit"] = int(raw_val)
    draft["step"] = "confirm"
    live = await _fetch_order_live_summary(orders[str(order_id)], lang)
    if not live.get("ok"):
        await callback.answer(f"❌ {live.get('error')}", show_alert=True)
        return
    text, kb = _build_admin_ext_preview(order_id, draft, live, lang)
    await safe_edit_or_send_text(callback, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data.regexp(r"^admin_ext_cancel_\d+$"))
@admin_only
async def admin_order_extend_cancel(callback: CallbackQuery):
    admin_id = callback.from_user.id
    order_id = int(callback.data.split("_")[-1])
    if admin_id in user_states:
        user_states[admin_id].pop("admin_edit_svc", None)
    await callback.answer("❌ لغو شد", show_alert=False)
    await _rerender_view_order(callback, order_id)


@router.message(IsAdmin(), lambda m: bool(user_states.get(m.from_user.id, {}).get("admin_edit_svc")))
async def admin_order_extend_text_input(message: Message):
    """پردازش ورود متنی حجم/روز/IP توسط ادمین در ویزارد تمدید دلخواه."""
    admin_id = message.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    state = user_states.get(admin_id, {})
    draft = state.get("admin_edit_svc")
    if not draft:
        return
    order_id = int(draft["order_id"])
    order = orders.get(str(order_id))
    if not order:
        user_states.pop(admin_id, None)
        await message.reply(t('i18n_order_not_found', lang))
        return

    raw_text = normalize_text(message.text or "")
    if raw_text == "/cancel":
        state.pop("admin_edit_svc", None)
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('back_to_order_756d7fac90', lang), callback_data=f"view_order_{order_id}")
        ]])
        await message.reply(t('cancelled_68c51319f6', lang), reply_markup=kb)
        return

    from services.wg_panel_service import is_wg_panel_order
    is_wg = is_wg_panel_order(order)
    tokens = [tok for tok in raw_text.replace(",", " ").replace("/", " ").split() if tok]
    step = draft.get("step", "input")

    if step == "ip":
        try:
            ip_val = int(tokens[0])
            if ip_val < 0:
                raise ValueError
        except Exception:
            await message.reply("❌ لطفاً یک عدد صحیح `>= 0` برای محدودیت IP وارد کنید:" if lang == "fa" else "❌ Enter integer >= 0:")
            return
        draft["ip_limit"] = ip_val
        draft["step"] = "confirm"
    elif step == "days":
        try:
            days_val = int(tokens[0])
            if days_val <= 0 or days_val > 3650:
                raise ValueError
        except Exception:
            await message.reply("❌ تعداد روز باید عدد صحیح بین ۱ تا ۳۶۵۰ باشد:" if lang == "fa" else "❌ Days must be between 1 and 3650:")
            return
        draft["days"] = days_val
        draft["step"] = "confirm"
    else:
        if len(tokens) == 1:
            try:
                vol_val = float(tokens[0])
                if vol_val < 0 or (is_wg and (vol_val <= 0 or vol_val > 1024)):
                    raise ValueError
            except Exception:
                err_txt = (
                    "❌ حجم در وایرگارد باید بین ۰.۱ تا ۱۰۲۴ گیگ باشد:"
                    if is_wg
                    else "❌ لطفاً حجم معتبر (`0` برای نامحدود یا عدد مثبت گیگابایت) وارد کنید:"
                )
                await message.reply(err_txt)
                return
            draft["volume"] = vol_val
            if vol_val == 0:
                draft["reset_traffic"] = True
            draft["step"] = "days"
            live = await _fetch_order_live_summary(order, lang)
            if not live.get("ok"):
                await message.reply(f"❌ {live.get('error')}")
                return
            text, kb = _build_admin_ext_prompt(order_id, draft, live, lang)
            await message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return
        elif len(tokens) in (2, 3):
            try:
                vol_val = float(tokens[0])
                days_val = int(tokens[1])
                ip_val = int(tokens[2]) if len(tokens) == 3 else None
                if vol_val < 0 or days_val <= 0 or days_val > 3650:
                    raise ValueError
                if is_wg and (vol_val <= 0 or vol_val > 1024):
                    raise ValueError
                if ip_val is not None and ip_val < 0:
                    raise ValueError
            except Exception:
                await message.reply(
                    "❌ فرمت نامعتبر! مثال صحیح: `50 30` (حجم و روز)" + ("" if is_wg else " یا `0 30` یا `0 30 4`")
                    if lang == "fa"
                    else "❌ Invalid input! Example: `50 30`",
                )
                return
            draft["volume"] = vol_val
            draft["days"] = days_val
            if ip_val is not None and not is_wg:
                draft["ip_limit"] = ip_val
            if vol_val == 0:
                draft["reset_traffic"] = True
            draft["step"] = "confirm"
        else:
            await message.reply("❌ لطفاً فقط حجم و روز را ارسال کنید (مثال: `50 30`)" if lang == "fa" else "❌ Send volume and days (e.g. `50 30`).")
            return

    live = await _fetch_order_live_summary(order, lang)
    if not live.get("ok"):
        await message.reply(f"❌ {live.get('error')}")
        return
    text, kb = _build_admin_ext_preview(order_id, draft, live, lang)
    await message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)


@router.callback_query(F.data.regexp(r"^admin_ext_apply_\d+$"))
@admin_only
async def admin_order_extend_apply(callback: CallbackQuery):
    """اعمال نهایی تمدید/ویرایش دلخواه روی پنل سنایی یا وایرگارد."""
    admin_id = callback.from_user.id
    lang = get_user(admin_id).get("lang", "fa")
    order_id = int(callback.data.split("_")[-1])
    order = orders.get(str(order_id))
    draft = (user_states.get(admin_id) or {}).get("admin_edit_svc")
    if not order or not draft or draft.get("order_id") != order_id:
        await callback.answer(t('i18n_order_process_error', lang), show_alert=True)
        return

    mode = draft.get("mode", "add")
    vol_gb = float(draft.get("volume") or 0.0)
    days = int(draft.get("days") or 30)
    new_ip_opt = draft.get("ip_limit")
    reset_traffic = bool(draft.get("reset_traffic", False))
    notify_user = bool(draft.get("notify_user", True))

    from services.wg_panel_service import is_wg_panel_order, wg_extend_order_peer

    if is_wg_panel_order(order):
        ok_wg, err_wg = await wg_extend_order_peer(
            order_id,
            vol_gb,
            days,
            is_same_category=(mode == "add"),
            reset_on_category_change=(mode == "replace" or reset_traffic),
        )
        if not ok_wg:
            await callback.answer(f"❌ {err_wg or 'WG update failed'}", show_alert=True)
            return
        update_order(order_id, is_active_in_panel=True, status="approved", updated_at=now_tehran_iso())
        final_vol_disp = float(orders[str(order_id)].get("volume", vol_gb))
        final_days_disp = int(orders[str(order_id)].get("days", days))
    else:
        email = get_order_client_email(order)
        if not email or not is_senai_panel_enabled():
            await callback.answer(t('i18n_admin_panel_disconnected', lang), show_alert=True)
            return
        client_info = await xui_get_client_info(email)
        if not client_info:
            await callback.answer("❌ کلاینت در پنل پیدا نشد", show_alert=True)
            return

        cur_tot_bytes = int(client_info.get("totalGB") or 0)
        cur_tot_gb = cur_tot_bytes / (1024 ** 3)
        cur_exp_ms = int(client_info.get("expiryTime") or 0)
        cur_ip = int(client_info.get("limitIp") or 0)
        now_dt = datetime.now()

        if mode == "replace":
            final_vol = vol_gb
            final_exp_dt = now_dt + timedelta(days=days)
            final_days_disp = days
        else:
            if vol_gb == 0 or cur_tot_bytes == 0:
                final_vol = 0.0
            else:
                final_vol = cur_tot_gb + vol_gb
            base_dt = datetime.fromtimestamp(cur_exp_ms / 1000) if cur_exp_ms > 0 else now_dt
            if base_dt < now_dt:
                base_dt = now_dt
            final_exp_dt = base_dt + timedelta(days=days)
            final_days_disp = int(order.get("days") or 0) + days

        final_vol_bytes = 0 if final_vol == 0 else int(round(final_vol * (1024 ** 3)))
        final_exp_ms = int(final_exp_dt.timestamp() * 1000)
        final_ip = cur_ip if new_ip_opt is None else int(new_ip_opt)

        ok_upd, err_upd = await xui_update_client_fields(
            email,
            {
                "totalGB": final_vol_bytes,
                "expiryTime": final_exp_ms,
                "limitIp": final_ip,
                "enable": True,
            },
        )
        if not ok_upd:
            await callback.answer(f"❌ {err_upd}", show_alert=True)
            return

        if reset_traffic:
            await xui_reset_client_traffic(email, normalize_inbound_ids(order.get("inbound_id")))

        order_updates: Dict[str, Any] = {
            "volume": round(final_vol, 2) if final_vol > 0 else 0,
            "days": final_days_disp,
            "status": "approved",
            "is_active_in_panel": True,
            "user_paused": False,
            "admin_disabled": False,
            "renewal_count": int(order.get("renewal_count") or 0) + 1,
            "last_renewed": now_tehran().isoformat(),
            "expiry_date": (now_tehran() + timedelta(days=final_days_disp)).isoformat(),
            "updated_at": now_tehran_iso(),
        }
        if new_ip_opt is not None:
            order_updates["ip_limit"] = final_ip
            order_updates["admin_ip_limit"] = final_ip
            order_updates["user_ip_limit"] = final_ip
        update_order(order_id, **order_updates)
        final_vol_disp = order_updates["volume"]

    CONFIG_LINKS_CACHE.pop(order_id, None)
    try:
        import main as _main_mod
        alert_sys = getattr(_main_mod, "alert_system", None)
        if alert_sys is not None:
            alert_sys.clear_cache(order_id)
    except Exception:
        pass

    user_states.get(admin_id, {}).pop("admin_edit_svc", None)

    target_uid = order.get("user_id")
    if notify_user and target_uid:
        u_lang = get_user(target_uid).get("lang", "fa")
        vol_label_u = ("♾️ نامحدود" if u_lang == "fa" else "♾️ Unlimited") if final_vol_disp == 0 else f"{final_vol_disp:g} GB"
        user_msg = (
            f"🎁 <b>سرویس #{order_id} توسط پشتیبانی به‌روزرسانی شد!</b>\n\n"
            f"📦 <b>حجم کل:</b> {vol_label_u}\n"
            f"⏳ <b>مدت جدید افزوده‌شده/تنظیمی:</b> {days} روز\n\n"
            f"برای مشاهده جزئیات روی دکمه زیر بزنید 👇"
            if u_lang == "fa"
            else
            f"🎁 <b>Service #{order_id} Updated by Admin!</b>\n\n"
            f"📦 <b>Volume:</b> {vol_label_u}\n"
            f"⏳ <b>Added/Set Duration:</b> {days} day(s)\n\n"
            f"Tap below to view your updated config 👇"
        )
        try:
            await bot.send_message(
                target_uid,
                user_msg,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text="📱 مشاهده سرویس" if u_lang == "fa" else "📱 View Service",
                        callback_data=f"view_config_{order_id}",
                        style="primary",
                    )
                ]]),
            )
        except Exception as notify_err:
            logger.warning(f"Failed notifying user {target_uid} about admin extend #{order_id}: {notify_err}")

    CustomLogger.log_event("ADMIN_CUSTOM_EXTEND", f"Order #{order_id} mode={mode} vol={vol_gb} days={days}", admin_id)
    await callback.answer("✅ تغییرات روی پنل و سفارش با موفقیت اعمال شد!" if lang == "fa" else "✅ Applied successfully!", show_alert=True)
    await _rerender_view_order(callback, order_id)


