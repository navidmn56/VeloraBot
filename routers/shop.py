"""
routers/shop.py
---------------
روتر فروشگاه کاربر: وضعیت باز/بسته بودن فروشگاه، مرور دسته‌بندی‌ها و بسته‌های آماده،
انتخاب بسته و پرداخت بسته‌های آماده از موجودی حساب.
"""

import asyncio
import html
import logging
import re
from datetime import datetime
from typing import Optional, List, Dict, Any, Tuple, Union

from aiogram import Router, F, Bot, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    Message,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from aiogram.enums import ParseMode

from config import ADMIN_ID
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
)
from core.save_scheduler import schedule_save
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
    consume_coupon,
    record_purchase,
    resolve_category_package_discount,
    format_coupon_category_discounts_lines,
)

ADMIN_ID_INT = get_admin_id_int()
from routers.admin_shop import (
    is_shop_open,
    get_shop_status_message,
)
from routers.admin_test import (
    save_user_inbound_selection,
)
from routers.force_join import check_membership
from services.panel_api import (
    xui_get_inbounds,
    xui_create_client_with_inbound,
    xui_get_client_info,
    xui_get_client_traffic,
)
from strings import t
from text_utils import _format_data_size_gb, parse_tehran_datetime
from emoji_sticker_system import premium_emoji
from utils.helpers import safe_answer, safe_edit_message, safe_edit_or_send_text, safe_html
from utils.rate_limiter import buy_rate_limiter
from utils.payment_guard import payment_guard, PaymentInProgressError

logger = logging.getLogger(__name__)

router = Router(name="shop")

bot: Optional[Bot] = None


def set_bot(b: Bot):
    global bot
    bot = b


def get_bot() -> Optional[Bot]:
    return bot


# ==============================================================================
# Late-binding proxies for shared main systems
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


def get_main_keyboard(*args, **kwargs):
    import main
    if hasattr(main, "get_main_keyboard"):
        return main.get_main_keyboard(*args, **kwargs)
    return InlineKeyboardMarkup(inline_keyboard=[])


def get_purchase_keyboard(*args, **kwargs):
    import main
    if hasattr(main, "get_purchase_keyboard"):
        return main.get_purchase_keyboard(*args, **kwargs)
    return InlineKeyboardMarkup(inline_keyboard=[])


def get_back_only_keyboard(*args, **kwargs):
    import main
    if hasattr(main, "get_back_only_keyboard"):
        return main.get_back_only_keyboard(*args, **kwargs)
    return InlineKeyboardMarkup(inline_keyboard=[])


def get_feedback_keyboard(*args, **kwargs):
    import main
    if hasattr(main, "get_feedback_keyboard"):
        return main.get_feedback_keyboard(*args, **kwargs)
    return InlineKeyboardMarkup(inline_keyboard=[])


def to_persian_digits(*args, **kwargs):
    import main
    if hasattr(main, "to_persian_digits"):
        return main.to_persian_digits(*args, **kwargs)
    return str(args[0]) if args else ""


async def notify_blacklisted_user(*args, **kwargs):
    import main
    if hasattr(main, "notify_blacklisted_user"):
        return await main.notify_blacklisted_user(*args, **kwargs)


async def check_referral_bonus(*args, **kwargs):
    import main
    if hasattr(main, "check_referral_bonus"):
        return await main.check_referral_bonus(*args, **kwargs)


def create_order(*args, **kwargs):
    import main
    if hasattr(main, "create_order"):
        return main.create_order(*args, **kwargs)


def record_purchase(*args, **kwargs):
    import main
    if hasattr(main, "record_purchase"):
        return main.record_purchase(*args, **kwargs)


def get_valid_orders(*args, **kwargs):
    import main
    if hasattr(main, "get_valid_orders"):
        return main.get_valid_orders(*args, **kwargs)
    return []


async def send_config_with_qr_option(*args, **kwargs):
    import main
    if hasattr(main, "send_config_with_qr_option"):
        return await main.send_config_with_qr_option(*args, **kwargs)


# ==============================================================================
# Shop Status Check
# ==============================================================================

async def check_shop_status_and_notify(
    user_id: int, 
    callback: CallbackQuery = None,
    short_alert: bool = False
) -> bool:
    """بررسی وضعیت فروش و ارسال پیام در صورت بسته بودن
    
    Args:
        user_id: آیدی کاربر
        callback: کال‌بک کوئری
        short_alert: اگه True باشه، فقط alert کوتاه نشون می‌ده (بدون ادیت/حذف پیام)
    
    Returns:
        True اگر فروش باز است، False اگر بسته است
    """
    if is_shop_open():
        return True
    
    lang = get_user(user_id).get('lang', 'fa')
    message = get_shop_status_message(lang)
    
    # ✅ حالت short_alert: فقط alert، هیچ پیامی ادیت/حذف نمی‌شه
    if callback and short_alert:
        title = t('shop_is_temporarily_closed_a6d66fcfcb', lang)
        
        # اگه پیام ادمین کوتاه بود، نشونش بده
        # محدودیت show_alert = 200 کاراکتر، عنوان ~30 کاراکتر
        if message and len(message) <= 150:
            alert_text = f"{title}\n\n{message}"
        else:
            alert_text = title
        
        try:
            await callback.answer(alert_text, show_alert=True)
        except Exception as e:
            logger.warning(f"Package sales alert error: {e}")
            try:
                await callback.answer(title, show_alert=True)
            except Exception:
                await safe_answer(callback)
        
        return False
    
    # ✅ حالت عادی: پیام کامل
    if callback:
        text = f"🛒 <b>{t('shop_is_temporarily_closed_c2da3aaaf1', lang)}</b>\n\n{message}"
        keyboard = get_back_only_keyboard(lang)
        
        try:
            await safe_edit_or_send_text(
                callback,
                text,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            logger.warning(f"⚠️ Error in check_shop_status: {e}")
        
        await safe_answer(callback)
    
    return False


# ==============================================================================
# Helper Functions
# ==============================================================================

def format_package_volume(volume: Union[int, float], lang: str = "fa") -> str:
    """
    نمایش هوشمند حجم بسته به زبان انتخابی:
    - در زبان فارسی: مگ، گیگ یا ترا را تشخیص می‌دهد.
    - در زبان انگلیسی: به صورت MB، GB یا TB نمایش می‌دهد.
    - مقدار 0 به عنوان نامحدود در نظر گرفته می‌شود.
    """
    if volume is None or volume == 0:
        return t('unlimited_b72dd6e126', lang)
    
    try:
        vol_float = float(volume)
    except (ValueError, TypeError):
        return t('gb_b755d45a80', lang, fa_parts=lambda: (f'{volume}',), en_parts=lambda: (f'{volume}',))
    
    if vol_float < 1:
        mb = vol_float * 1024
        mb_str = f"{int(round(mb))}" if abs(mb - round(mb)) < 0.01 else f"{mb:.1f}"
        return t('mb_4062381407', lang, fa_parts=lambda: (f'{mb_str}',), en_parts=lambda: (f'{mb_str}',))
    elif vol_float >= 1024:
        tb_val = vol_float / 1024
        tb_str = f"{int(tb_val)}" if tb_val == int(tb_val) else f"{tb_val:.2f}".rstrip('0').rstrip('.')
        return t('i18n_volume_tb_format', lang, fa_parts=lambda: (f'{tb_str}',), en_parts=lambda: (f'{tb_str}',))
    else:
        gb_str = f"{int(vol_float)}" if vol_float == int(vol_float) else f"{vol_float:.1f}"
        return t('gb_b755d45a80', lang, fa_parts=lambda: (f'{gb_str}',), en_parts=lambda: (f'{gb_str}',))


def _format_remaining_duration(total_seconds: int, lang: str = "fa") -> str:
    """Format remaining seconds cleanly across days, hours, and minutes."""
    secs = max(0, int(total_seconds or 0))
    days = secs // 86400
    hours = (secs % 86400) // 3600
    minutes = (secs % 3600) // 60

    if lang == "fa":
        if days >= 7 or (days > 0 and hours == 0):
            return f"{days} روز"
        if days > 0 and hours > 0:
            return f"{days} روز و {hours} ساعت"
        if hours > 0 and minutes > 0:
            return f"{hours} ساعت و {minutes} دقیقه"
        if hours > 0:
            return f"{hours} ساعت"
        return f"{max(1, minutes)} دقیقه"

    if days >= 7 or (days > 0 and hours == 0):
        return f"{days}d"
    if days > 0 and hours > 0:
        return f"{days}d {hours}h"
    if hours > 0 and minutes > 0:
        return f"{hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h"
    return f"{max(1, minutes)}m"


def get_user_last_purchased_package(user_id: int, target_order_id: Optional[int] = None):
    """
    یافتن آخرین بسته آماده خریداری شده توسط کاربر برای دکمه «همون همیشگی».
    در صورت مشخص بودن target_order_id (حالت تمدید)، ابتدا بسته همان سفارش بررسی می‌شود.
    تنها سفارش‌های موفق (خریداری شده) بررسی می‌شوند و سفارش‌های در انتظار پرداخت، لغو شده، رد شده یا تست نادیده گرفته می‌شوند.
    اگر کاربر قبلاً بسته‌ای نخریده باشد یا بسته در حال حاضر غیرفعال/حذف شده باشد، None بازمی‌گرداند.
    خروجی: تاپل (دسته_بندی, بسته) یا None
    """
    try:
        valid_orders = get_valid_orders()
        if not valid_orders:
            return None

        categories = READY_PACKAGES.get('categories', [])
        if not categories:
            return None

        def _resolve_order_package(order):
            if not isinstance(order, dict):
                return None
            cat_id = order.get('category_id')
            pkg_id = order.get('package_id')

            # 1) تطبیق مستقیم بر اساس category_id و package_id
            if cat_id is not None and pkg_id is not None:
                try:
                    c_id = int(cat_id)
                    p_id = int(pkg_id)
                    for cat in categories:
                        if cat.get('id') == c_id and cat.get('is_active', True):
                            for pkg in cat.get('packages', []):
                                if pkg.get('id') == p_id and pkg.get('is_active', True):
                                    return cat, pkg
                except (ValueError, TypeError):
                    pass

            # 2) انطباق ثانویه (fallback) بر اساس شناسه/نام دسته، حجم و روز
            order_cat_name = order.get('category_name')
            order_vol = order.get('volume')
            order_days = order.get('days')
            order_ip = order.get('ip_limit', 0)

            target_cats = []
            if cat_id is not None:
                try:
                    c_id = int(cat_id)
                    target_cats = [c for c in categories if c.get('id') == c_id and c.get('is_active', True)]
                except (ValueError, TypeError):
                    pass
            if not target_cats and order_cat_name:
                target_cats = [
                    c for c in categories
                    if c.get('is_active', True)
                    and (c.get('name') == order_cat_name or c.get('name_en') == order_cat_name)
                ]

            if target_cats and order_vol is not None:
                for cat in target_cats:
                    for pkg in cat.get('packages', []):
                        if not pkg.get('is_active', True):
                            continue
                        try:
                            pkg_vol = float(pkg.get('volume', 0))
                            ord_vol = float(order_vol)
                            if abs(pkg_vol - ord_vol) < 0.01:
                                if order_days is not None and int(pkg.get('days', 30)) != int(order_days):
                                    continue
                                if pkg.get('ip_limit', 0) == order_ip:
                                    return cat, pkg
                        except (ValueError, TypeError):
                            continue
                # Relax ip_limit if exact ip_limit didn't match
                for cat in target_cats:
                    for pkg in cat.get('packages', []):
                        if not pkg.get('is_active', True):
                            continue
                        try:
                            pkg_vol = float(pkg.get('volume', 0))
                            ord_vol = float(order_vol)
                            if abs(pkg_vol - ord_vol) < 0.01:
                                if order_days is None or int(pkg.get('days', 30)) == int(order_days):
                                    return cat, pkg
                        except (ValueError, TypeError):
                            continue
            return None

        order_values = list(valid_orders.values()) if isinstance(valid_orders, dict) else list(valid_orders)

        # ─── اولویت ۱: حالت تمدید یک سفارش خاص ───
        if target_order_id is not None:
            target_order = None
            for o in order_values:
                if isinstance(o, dict) and (str(o.get('order_id')) == str(target_order_id) or str(o.get('id')) == str(target_order_id)):
                    target_order = o
                    break
            if target_order:
                res = _resolve_order_package(target_order)
                if res:
                    return res

        # ─── اولویت ۲: آخرین سفارش خریداری شده کاربر ───
        user_orders = []
        for o in order_values:
            if not isinstance(o, dict):
                continue
            if o.get('user_id') == user_id:
                # نادیده گرفتن اکانت‌های تست
                o_type = o.get('type', 'purchase')
                email_val = o.get('email', '') or ''
                if (
                    o_type == 'test'
                    or o.get('is_test', False)
                    or email_val.startswith('test_')
                    or bool(re.match(r'^t\d+_', email_val))
                ):
                    continue
                # نادیده گرفتن سفارش‌های لغو شده یا رد شده
                if o.get('status') in ['cancelled', 'rejected']:
                    continue
                user_orders.append(o)

        if not user_orders:
            return None

        def _get_order_sort_key(o):
            dt_str = o.get('approved_date') or o.get('date') or o.get('created_at') or ''
            try:
                oid = int(o.get('order_id') or o.get('id') or 0)
            except (ValueError, TypeError):
                oid = 0
            return (dt_str, oid)

        user_orders.sort(key=_get_order_sort_key, reverse=True)

        for o in user_orders:
            res = _resolve_order_package(o)
            if res:
                return res

        return None
    except Exception as e:
        logger.error(f"❌ Error in get_user_last_purchased_package: {e}")
        return None


# ==============================================================================
# Shop Catalog & Browsing Handlers
# ==============================================================================

def _resolve_package_badge_prefix(
    pkg: dict,
    auto_popular_pid: Optional[int],
    is_extend: bool = False,
) -> str:
    """Return compact emoji badge prefix for package button."""
    if is_extend:
        return ""
    raw = str(pkg.get('badge') or '').strip()
    if raw == "none":
        return ""
    if raw == "popular":
        return "🔥 "
    if raw == "best_value":
        return "💎 "
    if raw == "recommended":
        return "⭐ "
    if raw:
        return f"{raw[:4]} "
    if auto_popular_pid is not None and pkg.get('id') == auto_popular_pid:
        return "🔥 "
    return ""


@router.callback_query(F.data == "show_ready_categories")
async def show_ready_categories(callback: CallbackQuery):
    """نمایش دسته‌بندی‌های بسته‌های آماده - با پشتیبانی از دو زبان و حالت تمدید"""
    user_id = callback.from_user.id
    
    if user_id in BLACKLIST:
        await notify_blacklisted_user(user_id)
        await callback.answer(
            t('access_blocked_96a5fa848b', get_user(user_id).get('lang', 'fa')),
            show_alert=True
        )
        return
    
    if not await check_membership(user_id):
        lang = get_user(user_id).get('lang', 'fa')
        await callback.answer(
            t('please_verify_your_membershi_28b48b1f0b', lang),
            show_alert=True
        )
        return
    
    if not await check_shop_status_and_notify(user_id, callback):
        return
    
    lang = get_user(user_id).get('lang', 'fa')
    user_state = user_states.get(user_id, {})
    
    # ✅ بررسی حالت تمدید
    is_extend = user_state.get('is_extend', False)
    extend_order_id = user_state.get('extend_order_id')
    
    coupon_code = user_state.get('coupon_code')
    coupon_discount = user_state.get('coupon_discount')
    coupon_applied = user_state.get('coupon_applied', False)
    
    # ✅ بررسی اعتبار کوپن
    if coupon_applied and coupon_code:
        is_valid, reason = is_coupon_valid_for_user(coupon_code, user_id)
        if not is_valid:
            logger.warning(f"⚠️ [show_ready_categories] Coupon {coupon_code} invalid: {reason}")
            coupon_applied = False
            coupon_code = None
            coupon_discount = 0
            if user_id in user_states:
                user_states[user_id].pop('coupon_code', None)
                user_states[user_id].pop('coupon_discount', None)
                user_states[user_id].pop('coupon_applied', None)
        else:
            logger.info(f"✅ [show_ready_categories] Coupon {coupon_code} is valid: {reason}")
    
    logger.info(f"🔍 [show_ready_categories] coupon: code={coupon_code}, applied={coupon_applied}, discount={coupon_discount}")
    logger.info(f"🔄 [show_ready_categories] renewal status: is_extend={is_extend}, extend_order_id={extend_order_id}")
    
    # ✅ اگر حالت تمدید است و محدودیت تمدید فقط در همان دسته فعال است:
    restrict_extend = READY_PACKAGES.get('restrict_extend_to_same_category', False)
    if is_extend and extend_order_id and restrict_extend:
        order = orders.get(str(extend_order_id))
        order_cat_id = order.get('category_id') if order else None
        order_cat_name = order.get('category_name') if order else None
        
        matching_cat = None
        for c in READY_PACKAGES.get('categories', []):
            if not c.get('is_active', True):
                continue
            if order_cat_id and int(c.get('id', -1)) == int(order_cat_id):
                matching_cat = c
                break
            elif order_cat_name and c.get('name') and str(c.get('name')).strip() == str(order_cat_name).strip():
                matching_cat = c
                break
        
        # اگه دسته با تطبیق مستقیم پیدا نشد، تلاش از روی اینباندها
        if not matching_cat and order:
            order_inbound = order.get('inbound_id')
            if order_inbound:
                order_inbounds_set = set(order_inbound if isinstance(order_inbound, list) else [order_inbound])
                for c in READY_PACKAGES.get('categories', []):
                    if not c.get('is_active', True):
                        continue
                    cat_inbounds = c.get('inbound_ids') or ([c.get('inbound_id')] if c.get('inbound_id') else [])
                    if set(cat_inbounds) == order_inbounds_set:
                        matching_cat = c
                        logger.info(f"✅ [show_ready_categories] Service category #{extend_order_id} identified from matching inbounds: {c.get('name')}")
                        break

        if matching_cat:
            active_pkgs = [p for p in matching_cat.get('packages', []) if p.get('is_active', True)]
            if not active_pkgs:
                cancel_text = f"🔙 {t('cancel_extension_904323bdf2', lang)}"
                await safe_edit_or_send_text(
                    callback,
                    t('renewal_category_disabled_msg', lang),
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text=cancel_text, callback_data=f"cancel_extend_{extend_order_id}", style="danger")]
                    ]),
                    parse_mode=ParseMode.HTML,
                )
                await safe_answer(callback)
                return

            new_cb = callback.model_copy(update={'data': f"show_category_packages_{matching_cat['id']}"})
            await show_category_packages(new_cb)
            return

    # ✅ ذخیره وضعیت کوپن در دیتابیس
    if coupon_applied and coupon_code:
        save_coupon_to_user_db(user_id)
        logger.info(f"🏷️ [show_ready_categories] Coupon {coupon_code} in user_states for user {user_id} saved")
    else:
        logger.debug(f"[show_ready_categories] No active coupon for user {user_id}")
    
    # ─── عنوان صفحه ───
    if is_extend and extend_order_id:
        text = t('b_extend_service_b_category_218be0df6a', lang, fa_parts=lambda: (f'{extend_order_id}',), en_parts=lambda: (f'{extend_order_id}',))
    else:
        text = t('b_ready_packages_b_please_se_ad21074e40', lang)
    
    # ─── نمایش اطلاعات کوپن در متن ───
    active_coupon_obj = COUPONS.get(coupon_code) if (coupon_applied and coupon_code) else None
    has_admin_coupon = bool(active_coupon_obj and active_coupon_obj.get('coupon_type') == 'admin_special')
    if coupon_applied and coupon_code and (coupon_discount or (active_coupon_obj and active_coupon_obj.get('category_discounts'))):
        text += f"\n\n🏷️ <b>{t('active_coupon_code_percent_c13a3b5030', lang, fa_parts=lambda: (f'{coupon_code}', f'{coupon_discount or 0}'), en_parts=lambda: (f'{coupon_code}', f'{coupon_discount or 0}'))}</b>"
        cat_override_lines = format_coupon_category_discounts_lines(
            active_coupon_obj, READY_PACKAGES.get('categories', []), lang
        )
        if cat_override_lines:
            hdr = "📂 تخفیف اختصاصی دسته‌ها:" if lang == "fa" else "📂 Per-category discounts:"
            text += f"\n{hdr}\n{cat_override_lines}"
    elif not is_extend:
        try:
            from services.conversion_engine import (
                format_auto_offer_banner,
                get_active_auto_offer_for_user,
            )
            auto_offer = get_active_auto_offer_for_user(user_id)
            banner = format_auto_offer_banner(auto_offer, lang=lang)
            if banner:
                text += f"\n\n{banner}"
        except Exception:
            pass
    
    buttons = []
    
    from services.wg_panel_service import (
        get_category_panel_type,
        get_order_panel_type,
    )
    extend_panel_type = None
    if is_extend and extend_order_id:
        extend_order_obj = orders.get(str(extend_order_id))
        if extend_order_obj:
            extend_panel_type = get_order_panel_type(extend_order_obj)

    # ─── دکمه «همون همیشگی» (سفارش مجدد آخرین بسته خریداری شده) ───
    last_pkg_info = get_user_last_purchased_package(user_id, target_order_id=extend_order_id if is_extend else None)
    if last_pkg_info:
        last_cat, last_pkg = last_pkg_info
        if not extend_panel_type or get_category_panel_type(last_cat) == extend_panel_type:
            last_vol_display = format_package_volume(last_pkg.get('volume', 0), lang)
            last_days = last_pkg.get('days', 30)
            
            repeat_label = (
                f"🟢 همون همیشگی ({last_vol_display} / {last_days} روزه)"
                if lang == "fa"
                else f"🟢 Usual Choice ({last_vol_display} / {last_days}d)"
            )
            buttons.append([
                InlineKeyboardButton(
                    text=repeat_label,
                    callback_data=f"buy_package_{last_cat.get('id')}_{last_pkg.get('id')}",
                    style="success"
                )
            ])
    
    # ─── دکمه‌های دسته‌بندی‌ها ───
    active_categories = []
    for cat in READY_PACKAGES.get('categories', []):
        if cat.get('is_active', True):
            if extend_panel_type and get_category_panel_type(cat) != extend_panel_type:
                continue
            active_packages = [p for p in cat.get('packages', []) if p.get('is_active', True)]
            if active_packages:
                active_categories.append((cat, len(active_packages)))
    
    for cat, pkg_count in active_categories:
        cat_name = cat.get('name') if lang == "fa" else cat.get('name_en', cat.get('name'))
        icon = cat.get('icon', '📦')
        try:
            cat_discount = max(0, min(99, int(cat.get('discount_percent') or 0)))
        except (TypeError, ValueError):
            cat_discount = 0

        if cat_discount > 0 and not has_admin_coupon:
            btn_text = f"{icon} {cat_name} ({pkg_count}) · 🔥 {cat_discount}%"
        else:
            btn_text = f"{icon} {cat_name} ({pkg_count})"

        btn_kwargs = {
            "text": btn_text,
            "callback_data": f"show_category_packages_{cat.get('id')}",
        }
        cat_style = cat['button_style'] if 'button_style' in cat else 'primary'
        if cat_style in ("primary", "success", "danger"):
            btn_kwargs["style"] = cat_style

        buttons.append([InlineKeyboardButton(**btn_kwargs)])

    show_desc_preview = False
    try:
        from services.conversion_engine import get_conversion_settings
        show_desc_preview = bool(get_conversion_settings().get("category_descriptions_preview", False))
    except Exception:
        show_desc_preview = False

    if not is_extend and active_categories and show_desc_preview:
        cat_summary_lines = []
        for cat, _ in active_categories:
            c_name = cat.get('name') if lang == "fa" else (cat.get('name_en') or cat.get('name'))
            c_icon = cat.get('icon', '📦')
            raw_desc = str(
                (cat.get('description_en') or cat.get('description'))
                if lang == "en"
                else (cat.get('description') or cat.get('description_en'))
                or ""
            ).strip()
            plain_desc = re.sub(r"<[^>]+>", " ", raw_desc)
            plain_desc = re.sub(r"\s+", " ", plain_desc).strip()
            if plain_desc:
                if len(plain_desc) > 65:
                    plain_desc = plain_desc[:62].rstrip() + "..."
                cat_summary_lines.append(f"• {c_icon} <b>{html.escape(str(c_name))}</b>: {html.escape(plain_desc)}")
        if cat_summary_lines:
            text += "\n\n" + "\n".join(cat_summary_lines[:6])

    # ✅ دکمه انتخاب هوشمند (فقط در حالت خرید، نه تمدید)
    if not is_extend:
        buttons.append([
            InlineKeyboardButton(
                text=t('smart_choice_5bfca9c5d9', lang),
                callback_data="ai_purchase_advisor_start",
                style="primary"
            )
        ])

    # ─── دکمه بازگشت / انصراف ───
    if is_extend and extend_order_id:
        buttons.append([
            InlineKeyboardButton(
                text=t('back_to_config_f15bf8e1cd', lang),
                callback_data=f"extend_back_to_config_{extend_order_id}",
                style="primary"
            ),
            InlineKeyboardButton(
                text=t('main_menu_0cdd07a7cc', lang),
                callback_data="back_to_main",
                style="danger"
            )
        ])
    else:
        buttons.append([
            InlineKeyboardButton(
                text=f"🔙 {t('back_to_main_menu_67d29ceca0', lang)}",
                callback_data="back_to_main",
                style="danger"
            )
        ])
    
    # ─── بررسی وجود دسته‌بندی ───
    if not active_categories:
        empty_text = (
            t('b_packages_temporarily_unavai_0fba9dbdc4', lang)
        )
        empty_kb = (
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=t('back_to_config_f15bf8e1cd', lang),
                    callback_data=f"extend_back_to_config_{extend_order_id}",
                    style="primary"
                ),
                InlineKeyboardButton(
                    text=t('main_menu_0cdd07a7cc', lang),
                    callback_data="back_to_main",
                    style="danger"
                )
            ]])
            if is_extend and extend_order_id
            else InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=f"🔙 {t('back_to_main_menu_67d29ceca0', lang)}",
                    callback_data="back_to_main",
                    style="danger"
                )
            ]])
        )
        try:
            await safe_edit_or_send_text(
                callback,
                empty_text,
                reply_markup=empty_kb,
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            logger.error(f"Error editing message: {e}")
        await callback.answer()
        return
    
    # ─── ارسال/ویرایش پیام ───
    await safe_edit_or_send_text(
        callback,
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode=ParseMode.HTML,
    )
    
    await callback.answer()


@router.callback_query(F.data.startswith("cancel_extend_"))
async def cancel_extend(callback: CallbackQuery):
    """انصراف از تمدید سرویس - هشدار توست + بازگشت به منوی اصلی"""
    user_id = callback.from_user.id
    lang = get_user(user_id).get('lang', 'fa')
    
    try:
        extend_order_id = int(callback.data.split("_")[2])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_process_error', lang), show_alert=True)
        return
    
    # ─── حفظ کوپن ───
    user_state = user_states.get(user_id, {})
    coupon_code = user_state.get('coupon_code')
    coupon_discount = user_state.get('coupon_discount')
    coupon_applied = user_state.get('coupon_applied', False)
    
    # ─── پاک کردن state تمدید ───
    if user_id in user_states:
        user_states.pop(user_id, None)
    
    # ─── بازیابی کوپن ───
    if coupon_applied and coupon_code:
        user_states[user_id] = {
            'coupon_code': coupon_code,
            'coupon_discount': coupon_discount,
            'coupon_applied': True
        }
        logger.info(f"🏷️ [cancel_extend] Coupon {coupon_code} for user {user_id} preserved")
    
    # ─── هشدار توست ───
    toast_text = t('service_extension_cancelled_9c36ce4a57', lang)
    await safe_answer(callback, toast_text)
    
    # ─── بازگشت به منوی اصلی ───
    is_admin = (user_id == ADMIN_ID_INT)
    text = t('main_menu_c928863059', lang, fa_parts=lambda: (f"{premium_emoji('rocket', '🚀')}",), en_parts=lambda: (f"{premium_emoji('rocket', '🚀')}",))
    keyboard = get_main_keyboard(is_admin, lang, user_id)
    
    try:
        await callback.message.edit_text(
            text,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        if "message is not modified" not in str(e):
            try:
                await callback.message.delete()
            except Exception:
                pass
            await callback.message.answer(
                text,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML
            )


@router.callback_query(F.data.startswith("extend_back_to_config_"))
async def extend_back_to_config(callback: CallbackQuery):
    """بازگشت از فرآیند تمدید به صفحه خود کانفیگ (بدون پیام اضافی)"""
    user_id = callback.from_user.id
    lang = get_user(user_id).get('lang', 'fa')
    try:
        order_id = int(callback.data.split("_")[4])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_process_error', lang), show_alert=True)
        return

    user_state = user_states.get(user_id, {})
    for k in ('is_extend', 'extend_order_id', 'current_volume', 'current_days'):
        user_state.pop(k, None)

    from routers.configs_view import view_single_config
    new_cb = callback.model_copy(update={'data': f"view_config_{order_id}"})
    await view_single_config(new_cb)


@router.callback_query(F.data.startswith("show_category_packages_"))
async def show_category_packages(callback: CallbackQuery):
    """نمایش بسته‌های موجود در یک دسته - با پشتیبانی از حالت تمدید"""
    user_id = callback.from_user.id
    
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
    
    lang = get_user(user_id).get('lang', 'fa')
    
    try:
        category_id = int(callback.data.split("_")[3])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_category_not_found', lang), show_alert=True)
        return
    
    category = None
    for cat in READY_PACKAGES.get('categories', []):
        if cat.get('id') == category_id:
            category = cat
            break
    
    if not category:
        await callback.answer(t('i18n_category_not_found', lang), show_alert=True)
        return
    
    # ✅ بررسی حالت تمدید از user_states
    user_state = user_states.get(user_id, {})
    is_extend = user_state.get('is_extend', False)
    extend_order_id = user_state.get('extend_order_id')
    current_volume = user_state.get('current_volume', 0)
    current_days = user_state.get('current_days', 0)
    
    # ✅ محاسبه تخفیف مؤثر دسته / کوپن ادمین / کوپن عادی
    disc_info = resolve_category_package_discount(user_id, category, user_state)
    effective_discount = disc_info['discount_percent']
    banner_mode = disc_info['banner_mode']
    
    active_packages = [p for p in category.get('packages', []) if p.get('is_active', True)]
    
    if not active_packages:
        await callback.answer(
            t('no_active_packages_category_00e0b355ec', lang),
            show_alert=True
        )
        return
    
    cat_name = category.get('name') if lang == "fa" else category.get('name_en', category.get('name'))
    icon = category.get('icon', '📦')
    
    # ─── عنوان صفحه ───
    if is_extend and extend_order_id:
        safe_cat_name = html.escape(str(cat_name))
        if lang == "fa":
            text = f"🔄 <b>تمدید اشتراک {safe_cat_name}</b>"
        else:
            text = f"🔄 <b>Extend {safe_cat_name} Subscription</b>"
    else:
        text = t('b_packages_b_category_f5d165f126', lang, fa_parts=lambda: (f'{icon}', f'{cat_name}'), en_parts=lambda: (f'{icon}', f'{cat_name}'))
    
    # ─── نمایش کوپن یا پیشنهاد ویژه فعال (در خرید جدید؛ تخفیف دسته کنار قیمت هر بسته نمایش داده می‌شود) ───
    if not is_extend and banner_mode == 'coupon' and disc_info.get('coupon_code'):
        active_code = disc_info['coupon_code']
        eff_coupon_pct = disc_info['coupon_effective_discount']
        if eff_coupon_pct > 0:
            text += f"\n\n🏷️ <b>{t('active_coupon_code_percent_c13a3b5030', lang, fa_parts=lambda: (f'{active_code}', f'{eff_coupon_pct}'), en_parts=lambda: (f'{active_code}', f'{eff_coupon_pct}'))}</b>"
        else:
            if lang == "fa":
                text += f"\n\nℹ️ <b>کوپن <code>{html.escape(str(active_code))}</code> برای این دسته شامل ۰٪ تخفیف است</b>"
            else:
                text += f"\n\nℹ️ <b>Coupon <code>{html.escape(str(active_code))}</code> applies 0% discount for this category</b>"
    elif not is_extend and banner_mode == 'auto_offer' and disc_info.get('auto_offer'):
        try:
            from services.conversion_engine import format_auto_offer_banner
            offer_banner = format_auto_offer_banner(disc_info.get('auto_offer'), lang=lang)
            if offer_banner:
                text += f"\n\n{offer_banner}"
        except Exception:
            pass
    
    # ─── نمایش خلاصه وضعیت فعلی سرویس در حالت تمدید ───
    if is_extend and extend_order_id:
        order = orders.get(str(extend_order_id))
        if order:
            email = order.get('email', '')
            from services.wg_panel_service import is_wg_panel_order, wg_get_live_client_and_traffic
            _is_wg_order = is_wg_panel_order(order)

            total_bytes = None
            used_bytes = 0
            expiry_ms = None
            wg_expiry_blocked = False
            wg_rem_minutes = None

            if _is_wg_order:
                try:
                    wg_client, traffic_info = await wg_get_live_client_and_traffic(extend_order_id)
                    if isinstance(wg_client, dict):
                        total_bytes = wg_client.get('totalGB', 0) or 0
                        expiry_ms = wg_client.get('expiryTime')
                        wg_expiry_blocked = bool(wg_client.get('wg_expiry_blocked'))
                        wg_rem_minutes = wg_client.get('wg_remaining_minutes')
                    if isinstance(traffic_info, dict):
                        up_b = traffic_info.get('up', 0) or 0
                        down_b = traffic_info.get('down', 0) or 0
                        used_bytes = (up_b + down_b) if (up_b or down_b) else (traffic_info.get('total') or 0)
                except Exception as e:
                    logger.warning(f"⚠️ [show_category_packages] Error retrieving WG usage for renewal: {e}")
            elif email:
                try:
                    client_info, traffic_info = await asyncio.gather(
                        xui_get_client_info(email),
                        xui_get_client_traffic(email),
                    )
                    if isinstance(client_info, dict):
                        if 'totalGB' in client_info:
                            total_bytes = client_info.get('totalGB') or 0
                        if 'expiryTime' in client_info:
                            expiry_ms = client_info.get('expiryTime')
                    if isinstance(traffic_info, dict):
                        up_b = traffic_info.get('up', 0) or 0
                        down_b = traffic_info.get('down', 0) or 0
                        used_bytes = up_b + down_b
                        if total_bytes is None and 'total' in traffic_info:
                            total_bytes = traffic_info.get('total') or 0
                        if expiry_ms is None and 'expiryTime' in traffic_info:
                            expiry_ms = traffic_info.get('expiryTime')
                except Exception as e:
                    logger.warning(f"⚠️ [show_category_packages] Error retrieving client usage for renewal: {e}")

            if total_bytes is None:
                total_vol = order.get('volume', 0) or 0
                total_bytes = total_vol * (1024 ** 3)

            is_unlimited_vol = (total_bytes == 0)
            rem_vol_str = ""
            if not is_unlimited_vol:
                rem_vol_gb = max(0.0, (total_bytes - used_bytes) / (1024 ** 3))
                rem_vol_str = _format_data_size_gb(rem_vol_gb, lang)

            is_unlimited_time = False
            is_expired_time = False
            rem_seconds = 0

            if wg_expiry_blocked:
                is_expired_time = True
            elif _is_wg_order and wg_rem_minutes is not None and int(wg_rem_minutes) > 0:
                rem_seconds = int(wg_rem_minutes) * 60
            elif expiry_ms is not None:
                if expiry_ms == 0:
                    is_unlimited_time = True
                elif expiry_ms < 0:
                    rem_seconds = abs(int(expiry_ms)) // 1000
                else:
                    rem_seconds = int((datetime.fromtimestamp(expiry_ms / 1000) - datetime.now()).total_seconds())
                    if rem_seconds <= 0:
                        is_expired_time = True
            else:
                exp_date_str = order.get('expire_date') or order.get('expiry_date') or order.get('expiry_time') or ''
                exp_dt = parse_tehran_datetime(exp_date_str) if exp_date_str else None
                if exp_dt is not None:
                    rem_seconds = int((exp_dt - now_tehran()).total_seconds())
                    if rem_seconds <= 0:
                        is_expired_time = True
                elif current_days:
                    rem_seconds = max(0, int(current_days)) * 86400
                else:
                    is_expired_time = True

            rem_time_str = _format_remaining_duration(rem_seconds, lang) if (not is_unlimited_time and not is_expired_time) else ""

            if lang == "fa":
                if is_expired_time:
                    if is_unlimited_vol:
                        status_line = "اعتبار زمانی سرویس <b>تموم شده</b>."
                    else:
                        status_line = f"الان <b>{rem_vol_str}</b> حجم مونده ولی اعتبار زمانیش <b>تموم شده</b>."
                elif is_unlimited_time and is_unlimited_vol:
                    status_line = "الان حجم و زمان سرویس <b>نامحدوده</b>."
                elif is_unlimited_time:
                    status_line = f"الان <b>{rem_vol_str}</b> حجم مونده براش و زمانش <b>نامحدوده</b>."
                elif is_unlimited_vol:
                    status_line = f"الان حجمش <b>نامحدوده</b> و <b>{rem_time_str}</b> اعتبار مونده براش."
                else:
                    status_line = f"الان <b>{rem_vol_str}</b> حجم و <b>{rem_time_str}</b> اعتبار مونده براش."

                footer_note = (
                    "کانفیگت عوض نمی‌شه، تو اپت هیچ کاری لازم نیست بکنی."
                    if _is_wg_order
                    else "لینک اشتراکت عوض نمی‌شه، تو اپت هیچ کاری لازم نیست بکنی."
                )
                text += f"\n\n📊 {status_line}\nچقدر اضافه کنم؟\n\n<i>{footer_note}</i>"
            else:
                if is_expired_time:
                    if is_unlimited_vol:
                        status_line = "This service has <b>expired</b>."
                    else:
                        status_line = f"Currently <b>{rem_vol_str}</b> data left, but time has <b>expired</b>."
                elif is_unlimited_time and is_unlimited_vol:
                    status_line = "Currently both data and time are <b>Unlimited</b>."
                elif is_unlimited_time:
                    status_line = f"Currently <b>{rem_vol_str}</b> data left with <b>Unlimited</b> time."
                elif is_unlimited_vol:
                    status_line = f"Currently <b>Unlimited</b> data and <b>{rem_time_str}</b> left."
                else:
                    status_line = f"Currently <b>{rem_vol_str}</b> data and <b>{rem_time_str}</b> left."

                footer_note = (
                    "Your WireGuard config won't change — no action needed in your app."
                    if _is_wg_order
                    else "Your subscription link won't change — no action needed in your app."
                )
                text += f"\n\n📊 {status_line}\nHow much should I add?\n\n<i>{footer_note}</i>"

    buttons = []

    # مرتب‌سازی بسته‌ها بر اساس حجم (کم به زیاد؛ نامحدود در انتها)
    sorted_packages = sorted(
        active_packages,
        key=lambda p: (
            float('inf') if (p.get('volume', 0) or 0) == 0 else float(p.get('volume', 0)),
            int(p.get('days', 30) or 30),
            int(p.get('ip_limit', 0) or 0),
            int(p.get('price', 0) or 0),
        )
    )

    from services.wg_panel_service import is_wg_panel_category as _is_wg_cat_fn
    _is_wg_category = _is_wg_cat_fn(category)

    auto_popular_pid = None
    if not is_extend:
        try:
            from services.conversion_engine import get_category_auto_popular_package_id
            auto_popular_pid = get_category_auto_popular_package_id(category_id)
        except Exception:
            auto_popular_pid = None

    best_value_info = None
    for pkg in sorted_packages:
        vol = pkg.get('volume', 0) or 0
        days = pkg.get('days', 30)
        orig_price = pkg.get('price', 0)
        ip_limit = 0 if _is_wg_category else (pkg.get('ip_limit', 0) or 0)

        # محاسبه قیمت با تخفیف
        if effective_discount > 0:
            final_price = max(0, orig_price - (orig_price * effective_discount // 100))
            price_display = (
                f"{final_price:,} {t('toman_06798679d6', lang)} ({effective_discount}%)"
                if lang == "fa"
                else f"{final_price:,} T ({effective_discount}%)"
            )
        else:
            final_price = orig_price
            price_display = (
                f"{orig_price:,} {t('toman_06798679d6', lang)}"
                if lang == "fa"
                else f"{orig_price:,} T"
            )

        if not is_extend and vol and float(vol) > 0 and final_price > 0:
            per_gb = final_price / float(vol)
            if best_value_info is None or per_gb < best_value_info[0]:
                best_value_info = (per_gb, vol, days)

        if vol == 0:
            vol_display = "نامحدود" if lang == "fa" else "Unlimited"
        else:
            vol_display = format_package_volume(vol, lang)

        info_parts = [vol_display]
        if not _is_wg_category and ip_limit > 0:
            if lang == "fa":
                info_parts.append(f"{ip_limit} کاربر")
            else:
                info_parts.append("1 User" if ip_limit == 1 else f"{ip_limit} Users")
        info_parts.append(f"{days} {t('days_931c818b26', lang)}" if lang == "fa" else f"{days}d")

        info_text = " · ".join(info_parts)
        badge_prefix = _resolve_package_badge_prefix(pkg, auto_popular_pid, is_extend=is_extend)
        if is_extend:
            info_text = f"➕ {info_text}"
        elif badge_prefix:
            info_text = f"{badge_prefix}{info_text}"

        pkg_cb = f"buy_package_{category_id}_{pkg.get('id')}"
        btn_style = "success" if is_extend else "primary"

        info_btn = InlineKeyboardButton(text=info_text, callback_data=pkg_cb, style=btn_style)
        price_btn = InlineKeyboardButton(text=price_display, callback_data=pkg_cb, style=btn_style)

        # فارسی: حجم و روز سمت راست (price چپ، info راست) | انگلیسی: حجم و روز سمت چپ (info چپ، price راست)
        if lang == "fa":
            buttons.append([price_btn, info_btn])
        else:
            buttons.append([info_btn, price_btn])

    show_anchoring = True
    try:
        from services.conversion_engine import get_conversion_settings
        show_anchoring = bool(get_conversion_settings().get("price_anchoring_hint", True))
    except Exception:
        show_anchoring = True

    if show_anchoring and not is_extend and best_value_info is not None and len([p for p in sorted_packages if (p.get('volume') or 0) > 0]) >= 2:
        per_gb_val, bv_vol, _ = best_value_info
        bv_vol_disp = format_package_volume(bv_vol, lang)
        if lang == "fa":
            text += f"\n\n💎 <i>به‌صرفه‌ترین انتخاب: بسته <b>{bv_vol_disp}</b> (فقط هر گیگ <b>{int(round(per_gb_val)):,} تومان</b>)</i>"
        else:
            text += f"\n\n💎 <i>Best value: <b>{bv_vol_disp}</b> plan (only <b>{int(round(per_gb_val)):,} T/GB</b>)</i>"

    # ─── دکمه مشخصات فنی این دسته (فقط در خرید جدید، نه تمدید) + دکمه بازگشت ───
    has_specs = bool(
        str(category.get('description') or '').strip()
        or str(category.get('description_en') or '').strip()
        or str(category.get('specs_photo') or '').strip()
    )
    if has_specs and not is_extend:
        buttons.append([
            InlineKeyboardButton(
                text=t('category_tech_specs_btn', lang),
                callback_data=f"category_specs_{category_id}",
            )
        ])

    restrict_extend = READY_PACKAGES.get('restrict_extend_to_same_category', False)
    if is_extend and extend_order_id:
        if not restrict_extend:
            buttons.append([
                InlineKeyboardButton(
                    text=f"🔙 {t('back_to_categories_246adfe129', lang)}",
                    callback_data="show_ready_categories"
                )
            ])
        buttons.append([
            InlineKeyboardButton(
                text=t('back_to_config_f15bf8e1cd', lang),
                callback_data=f"extend_back_to_config_{extend_order_id}",
                style="primary"
            ),
            InlineKeyboardButton(
                text=t('main_menu_0cdd07a7cc', lang),
                callback_data="back_to_main",
                style="danger"
            )
        ])
    else:
        buttons.append([
            InlineKeyboardButton(
                text=f"🔙 {t('back_to_categories_246adfe129', lang)}",
                callback_data="show_ready_categories",
                style="danger"
            )
        ])
    
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    await safe_edit_or_send_text(
        callback,
        text,
        reply_markup=markup,
        parse_mode=ParseMode.HTML,
    )
    
    await safe_answer(callback)


async def send_category_specs_view(callback: CallbackQuery, category: dict, lang: str, back_callback: str, back_text: str) -> bool:
    """Display category HTML technical specs, editing text or replacing message with photo+caption."""
    desc_fa = str(category.get('description') or '').strip()
    desc_en = str(category.get('description_en') or '').strip()
    raw_desc = (desc_en or desc_fa) if lang == "en" else (desc_fa or desc_en)
    photo_id = str(category.get('specs_photo') or '').strip()

    if not raw_desc and not photo_id:
        return False

    cat_name = category.get('name') if lang == "fa" else (category.get('name_en') or category.get('name') or '')
    icon = category.get('icon', '📦')
    display_text = raw_desc or f"{icon} <b>{html.escape(str(cat_name))}</b>"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=back_text,
            callback_data=back_callback,
            style="danger",
        )
    ]])

    if photo_id:
        try:
            await callback.message.delete()
        except Exception:
            pass
        try:
            await callback.message.answer_photo(
                photo=photo_id,
                caption=display_text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
        except TelegramBadRequest as e:
            err_l = str(e).lower()
            if "caption" in err_l or "too long" in err_l:
                await callback.message.answer_photo(photo=photo_id)
                try:
                    await callback.message.answer(
                        display_text,
                        reply_markup=kb,
                        parse_mode=ParseMode.HTML,
                    )
                except TelegramBadRequest:
                    await callback.message.answer(display_text, reply_markup=kb)
            elif "can't parse entities" in err_l:
                await callback.message.answer_photo(
                    photo=photo_id,
                    caption=display_text,
                    reply_markup=kb,
                    parse_mode=None,
                )
            else:
                logger.warning(f"Failed sending category specs photo, falling back to text: {e}")
                try:
                    await callback.message.answer(
                        display_text,
                        reply_markup=kb,
                        parse_mode=ParseMode.HTML,
                    )
                except TelegramBadRequest:
                    await callback.message.answer(display_text, reply_markup=kb)
        return True

    # No photo defined -> edit existing message directly to specs text
    try:
        await callback.message.edit_text(
            display_text,
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
        )
    except TelegramBadRequest as e:
        err_l = str(e).lower()
        if "message is not modified" in err_l:
            pass
        elif "can't parse entities" in err_l:
            await callback.message.edit_text(
                display_text,
                reply_markup=kb,
                parse_mode=None,
            )
        elif "there is no text in the message to edit" in err_l:
            try:
                await callback.message.delete()
            except Exception:
                pass
            await callback.message.answer(
                display_text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
        else:
            raise
    return True


@router.callback_query(F.data.startswith("category_specs_"))
async def show_category_specs(callback: CallbackQuery):
    """نمایش مشخصات فنی دسته (توضیحات HTML فارسی/انگلیسی و تصویر اختیاری)"""
    user_id = callback.from_user.id

    if user_id in BLACKLIST:
        await notify_blacklisted_user(user_id)
        await callback.answer(t('access_blocked_96a5fa848b', get_user(user_id).get('lang', 'fa')), show_alert=True)
        return

    if not await check_membership(user_id):
        lang = get_user(user_id).get('lang', 'fa')
        await callback.answer(t('please_verify_your_membershi_28b48b1f0b', lang), show_alert=True)
        return

    if not await check_shop_status_and_notify(user_id, callback):
        return

    lang = get_user(user_id).get('lang', 'fa')
    try:
        category_id = int(callback.data.split("_")[2])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_category_not_found', lang), show_alert=True)
        return

    category = next(
        (c for c in READY_PACKAGES.get('categories', []) if c.get('id') == category_id),
        None,
    )
    if not category:
        await callback.answer(t('i18n_category_not_found', lang), show_alert=True)
        return

    shown = await send_category_specs_view(
        callback,
        category=category,
        lang=lang,
        back_callback=f"show_category_packages_{category_id}",
        back_text=t('back_to_category_packages_btn', lang),
    )
    if not shown:
        msg = (
            "توضیحات فنی برای این دسته ثبت نشده است."
            if lang == "fa"
            else "No technical specifications have been set for this category."
        )
        await safe_answer(callback, msg, alert=True)
        return

    await safe_answer(callback)


@router.callback_query(F.data.startswith("buy_package_"))
async def buy_specific_package(callback: CallbackQuery):
    """خرید یک بسته مشخص از یک دسته با پشتیبانی از تمدید سرویس"""
    user_id = callback.from_user.id
    if buy_rate_limiter.is_rate_limited(user_id, action="buy_package", cooldown=1.5):
        lang = get_user(user_id).get('lang', 'fa')
        wait_msg = "⏳ لطفاً کمی صبر کنید..." if lang == "fa" else "⏳ Please wait a moment..."
        await safe_answer(callback, wait_msg, alert=False)
        return
    save_coupon_to_user_db(user_id)
    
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
    
    try:
        parts = callback.data.split("_")
        category_id = int(parts[2])
        package_id = int(parts[3])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_package_not_found', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    category = None
    package = None
    
    for c in READY_PACKAGES.get('categories', []):
        if c.get('id') == category_id:
            category = c
            for p in c.get('packages', []):
                if p.get('id') == package_id:
                    package = p
                    break
            break
    
    if not category or not package:
        await callback.answer(t('i18n_package_not_found', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    if not category.get('is_active', True) or not package.get('is_active', True):
        await callback.answer(
            t('package_inactive_choose_another_9b2e0431b8', get_user(callback.from_user.id).get('lang', 'fa')),
            show_alert=True
        )
        return
    
    lang = get_user(user_id).get('lang', 'fa')
    user = get_user(user_id)
    
    # ✅ چک کردن محدودیت تمدید در صورت فعال بودن
    restrict_extend = READY_PACKAGES.get('restrict_extend_to_same_category', False)
    user_state_check = user_states.get(user_id, {})
    if user_state_check.get('is_extend') and user_state_check.get('extend_order_id'):
        extend_order_id = user_state_check.get('extend_order_id')
        logger.info(f"🔄 [buy_specific_package] User {user_id} is in renewal mode - original order: #{extend_order_id}")
        if restrict_extend:
            order = orders.get(str(extend_order_id))
            order_cat_id = order.get('category_id') if order else None
            order_cat_name = order.get('category_name') if order else None
            allowed = False
            if order_cat_id and int(order_cat_id) == int(category_id):
                allowed = True
            elif order_cat_name and category.get('name') and str(category.get('name')).strip() == str(order_cat_name).strip():
                allowed = True
            if not allowed:
                await callback.answer(
                    t('renewal_is_restricted_to_you_73698004e4', lang),
                    show_alert=True
                )
                return
    
    volume = package.get('volume', 0)
    days = package.get('days', 30)
    original_price = package.get('price', 0)
    from services.wg_panel_service import is_wg_panel_category as _is_wg_pkg_cat
    _pkg_is_wg = _is_wg_pkg_cat(category)
    ip_limit = 0 if _pkg_is_wg else package.get('ip_limit', 0)
    volume_display = format_package_volume(volume, lang)
    if _pkg_is_wg:
        ip_line = (
            "🔒 سرویس اختصاصی وایرگارد (WireGuard)\n"
            if lang == "fa"
            else "🔒 Dedicated WireGuard Peer\n"
        )
    elif ip_limit == 0:
        ip_line = ""
    elif ip_limit == 1:
        ip_line = f"{t('users_1_device_f030aff7fa', lang)}\n"
    else:
        ip_line = f"{t('users_devices_6344c0109b', lang, fa_parts=lambda: (f'{ip_limit}',), en_parts=lambda: (f'{ip_limit}',))}\n"
    
    user_state = user_states.get(user_id, {})
    disc_info = resolve_category_package_discount(user_id, category, user_state)
    discount_percent = disc_info['discount_percent']
    discount_source = disc_info['discount_source']
    final_price = original_price
    if discount_percent > 0:
        final_price = max(0, original_price - (original_price * discount_percent // 100))
        logger.info(
            f"🏷️ Discount {discount_percent}% ({discount_source}) on package {package_id} applied: {original_price:,} → {final_price:,}"
        )
            
    category_inbound_ids = category.get('inbound_ids', [])
    
    if not category_inbound_ids:
        old_inbound = category.get('inbound_id')
        if old_inbound:
            category_inbound_ids = [old_inbound]
            category['inbound_ids'] = category_inbound_ids
            category['inbound_id'] = None
            READY_PACKAGES['last_updated'] = now_tehran_iso()
            configs_pool['ready_packages'] = READY_PACKAGES
            schedule_save(2.0)
    
    from services.wg_panel_service import (
        get_category_panel_type,
        get_category_wg_config_file,
        get_order_panel_type,
        is_wg_panel_category,
    )
    cat_panel_type = get_category_panel_type(category)
    is_wg_cat = (cat_panel_type == "wg_panel")
    cat_wg_config_file = get_category_wg_config_file(category) if is_wg_cat else None

    old_state = user_states.get(user_id, {})
    is_extend = old_state.get('is_extend', False)
    extend_order_id = old_state.get('extend_order_id')

    if is_extend and extend_order_id:
        extend_order_obj = orders.get(str(extend_order_id))
        if extend_order_obj and get_order_panel_type(extend_order_obj) != cat_panel_type:
            await safe_answer(
                callback,
                "❌ امکان تمدید بین پنل سنایی و پنل وایرگارد وجود ندارد. لطفاً بسته‌ای از همان پنل سرویس انتخاب کنید."
                if lang == "fa"
                else "❌ Cannot renew across different panels. Please select a package from the same panel.",
                alert=True,
            )
            return

    if is_wg_cat:
        category_inbound_ids = []
    elif not category_inbound_ids:
        default_ids = configs_pool.get('default_inbound_ids', [])
        if default_ids:
            category_inbound_ids = default_ids
            logger.info(f"📌 Using default inbounds for category {category.get('name')}: {category_inbound_ids}")
        else:
            inbounds = await xui_get_inbounds()
            category_inbound_ids = [i.get('id') for i in inbounds if i.get('enable', True)]
            logger.info(f"📡 Using all active inbounds for category {category.get('name')}: {category_inbound_ids}")
    
    logger.info(f"📦 user {user_id} package {package_id} from category {category.get('name')} selected {volume_display}/{days}days - original price: {original_price:,} - final price: {final_price:,}")
    logger.info(f"📡 category inbounds {category.get('name')}: {category_inbound_ids}")
    logger.info(f"User count: {ip_limit if ip_limit > 0 else 'unlimited'}")
    
    update_user(user_id, 'volume', volume if volume > 0 else 1)
    update_user(user_id, 'days', days)
    
    current_volume = old_state.get('current_volume', 0)
    current_days = old_state.get('current_days', 0)
    coupon_code_old = old_state.get('coupon_code')
    coupon_discount_old = old_state.get('coupon_discount')
    coupon_applied_old = old_state.get('coupon_applied', False)
    
    logger.info(f"🔍 [buy_specific_package] previous STATE: is_extend={is_extend}, extend_order_id={extend_order_id}")
    logger.info(f"🔍 [buy_specific_package] previous coupon: code={coupon_code_old}, applied={coupon_applied_old}")
    logger.info(f"🔍 [buy_specific_package] previous volume/days: {current_volume}GB / {current_days}days")
    
    if category_inbound_ids:
        save_user_inbound_selection(user_id, category_inbound_ids)
        logger.info(f"📡 Inbounds for {category_inbound_ids} for user {user_id} set (ready-made package)")
    
    user_states[user_id] = {
        'payment_type': 'ready_package',
        'category_id': category_id,
        'package_id': package_id,
        'volume': volume,
        'days': days,
        'price': final_price,
        'original_price': original_price,
        'discount_percent': discount_percent,
        'discount_source': discount_source,
        'inbound_ids': category_inbound_ids,
        'panel_type': cat_panel_type,
        'wg_config_file': cat_wg_config_file,
        'category_name': category.get('name'),
        'category_name_en': category.get('name_en') or '',
        'is_ready_package': True,
        'category_icon': category.get('icon', '📦'),
        'current_page': 'package_payment',
        'ip_limit': ip_limit,
        'is_extend': is_extend,
        'extend_order_id': extend_order_id,
        'current_volume': current_volume,
        'current_days': current_days,
        'payment_ready': True,
        'timestamp': now_tehran_iso(),
    }
    
    if is_extend and extend_order_id:
        logger.info(f"🔄 [buy_specific_package] Renewal status saved in user_states: order_id={extend_order_id}")
        logger.info(f"   user_states[{user_id}]['is_extend'] = {user_states[user_id].get('is_extend')}")
        logger.info(f"   user_states[{user_id}]['extend_order_id'] = {user_states[user_id].get('extend_order_id')}")
    
    if disc_info.get('coupon_valid') and disc_info.get('coupon_code'):
        kept_code = disc_info['coupon_code']
        kept_base_disc = (COUPONS.get(kept_code) or {}).get('discount', 0)
        user_states[user_id]['coupon_code'] = kept_code
        user_states[user_id]['coupon_applied'] = True
        user_states[user_id]['coupon_discount'] = kept_base_disc
        logger.info(f"🏷️ [buy_specific_package] Coupon {kept_code} preserved (source={discount_source})")
    elif coupon_applied_old and coupon_code_old and is_coupon_valid_for_user(coupon_code_old, user_id)[0]:
        user_states[user_id]['coupon_code'] = coupon_code_old
        user_states[user_id]['coupon_applied'] = True
        user_states[user_id]['coupon_discount'] = coupon_discount_old or 0
        logger.info(f"🏷️ [buy_specific_package] Coupon {coupon_code_old} preserved")
    
    category_icon = category.get('icon', '📦')
    category_name = category.get('name') if lang == "fa" else category.get('name_en', category.get('name'))
    balance = user.get('balance', 0)

    try:
        from services.conversion_engine import record_package_view, format_auto_offer_banner
        record_package_view(user_id, category_id, package_id, is_extend=bool(is_extend))
    except Exception:
        pass

    discount_text = ""
    if discount_percent > 0 and final_price != original_price:
        discount_text = t('b_discounted_price_b_toman_o_17c3cb6633', lang, fa_parts=lambda: (f"{premium_emoji('gift', '🏷️')}", f'{final_price:,}', f'{discount_percent}'), en_parts=lambda: (f"{premium_emoji('gift', '🏷️')}", f'{final_price:,}', f'{discount_percent}'))
    
    if is_extend and extend_order_id:
        text = t('b_extend_service_b_category_c7328a6c0c', lang, fa_parts=lambda: (f'{category_name}', f"{premium_emoji('config', '📦')}", f'{volume_display}', f"{premium_emoji('time', '⏱')}", f'{days}', f'{ip_line}', f"{premium_emoji('money', '💰')}", f'{original_price:,}', f'{discount_text}', f"{premium_emoji('wallet', '💰')}", f'{balance:,}', f"{premium_emoji('info', '💡')}"), en_parts=lambda: (f'{category_name}', f"{premium_emoji('config', '📦')}", f'{volume_display}', f"{premium_emoji('time', '⏱')}", f'{days}', f'{ip_line}', f"{premium_emoji('money', '💰')}", f'{original_price:,}', f'{discount_text}', f"{premium_emoji('wallet', '💰')}", f'{balance:,}', f"{premium_emoji('info', '💡')}"))
    else:
        text = t('b_ready_package_b_volume_dur_3e43cc387f', lang, fa_parts=lambda: (f'{category_icon}', f'{category_name}', f"{premium_emoji('config', '📦')}", f'{volume_display}', f"{premium_emoji('time', '⏱')}", f'{days}', f'{ip_line}', f"{premium_emoji('money', '💰')}", f'{original_price:,}', f'{discount_text}', f"{premium_emoji('wallet', '💰')}", f'{balance:,}', f"{premium_emoji('info', '💡')}"), en_parts=lambda: (f'{category_icon}', f'{category_name}', f"{premium_emoji('config', '📦')}", f'{volume_display}', f"{premium_emoji('time', '⏱')}", f'{days}', f'{ip_line}', f"{premium_emoji('money', '💰')}", f'{original_price:,}', f'{discount_text}', f"{premium_emoji('wallet', '💰')}", f'{balance:,}', f"{premium_emoji('info', '💡')}"))

    if disc_info.get('banner_mode') == 'auto_offer' and disc_info.get('auto_offer'):
        try:
            from services.conversion_engine import format_auto_offer_banner
            offer_banner = format_auto_offer_banner(disc_info.get('auto_offer'), lang=lang)
            if offer_banner:
                text += f"\n{offer_banner}\n"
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
            text += f"\n🔒 <i>{locked_balance:,} تومان از موجودی شما برای سفارش باز ({oids_str}) قفل است (قابل استفاده: {available_balance:,} تومان).</i>\n"
        else:
            text += f"\n🔒 <i>{locked_balance:,} Toman is locked for open order ({oids_str}) — Available: {available_balance:,} Toman.</i>\n"

    shortage_plan = compute_shortage_topup_plan(available_balance, final_price, configs_pool.get('price_settings', {}))

    if shortage_plan and shortage_plan['surplus'] > 0:
        chg_amt = shortage_plan['charge_amount']
        if lang == "fa":
            text += f"\nℹ️ <i>به‌دلیل حداقل واریز، پرداخت کسری <b>{chg_amt:,} تومان</b> است (+{shortage_plan['surplus']:,} تومان مازاد در کیف پول می‌ماند).</i>\n"
        else:
            text += f"\nℹ️ <i>Due to minimum transfer, remaining payment is <b>{chg_amt:,} T</b> (+{shortage_plan['surplus']:,} T saved in wallet).</i>\n"

    buttons = []
    if shortage_plan:
        chg_amt = shortage_plan['charge_amount']
        shortage_btn_txt = (
            f"⚡ پرداخت مابقی ({chg_amt:,} تومان) کارت به کارت"
            if lang == "fa"
            else f"⚡ Pay Remaining ({chg_amt:,} T) by Card"
        )
        buttons.append([
            InlineKeyboardButton(
                text=shortage_btn_txt,
                callback_data="pay_shortage_card",
                style="success"
            )
        ])
        buttons.append([
            InlineKeyboardButton(
                text=f"💳 {t('pay_by_card_8ef3792b24', lang)}",
                callback_data="pay_card",
                style="primary"
            ),
            InlineKeyboardButton(
                text=f"💰 {t('pay_by_balance_782475a04b', lang)}",
                callback_data="pay_balance",
            )
        ])
    else:
        buttons.append([
            InlineKeyboardButton(
                text=f"💳 {t('pay_by_card_8ef3792b24', lang)}",
                callback_data="pay_card",
                style="primary"
            ),
            InlineKeyboardButton(
                text=f"💰 {t('pay_by_balance_782475a04b', lang)}",
                callback_data="pay_balance",
                style="success"
            )
        ])

    show_inline_coupon = True
    try:
        from services.conversion_engine import get_conversion_settings
        show_inline_coupon = bool(get_conversion_settings().get("checkout_inline_coupon", True))
    except Exception:
        show_inline_coupon = True

    if show_inline_coupon and not user_states.get(user_id, {}).get('coupon_applied'):
        buttons.append([
            InlineKeyboardButton(
                text="🏷️ کد تخفیف داری؟" if lang == "fa" else "🏷️ Have a Coupon Code?",
                callback_data=f"apply_coupon_pkg_{category_id}_{package_id}",
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            text=f"🔙 {t('back_to_packages_a33d8b6e6a', lang)}",
            callback_data=f"show_category_packages_{category_id}",
            style="danger"
        )
    ])
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
    
    try:
        await callback.message.edit_text(
            text,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        if "message is not modified" not in str(e):
            logger.error(f"Error editing message: {e}")
    
    await safe_answer(callback)


@router.callback_query(F.data.startswith("apply_coupon_pkg_"))
async def apply_coupon_from_checkout(callback: CallbackQuery):
    """ورود سریع کد تخفیف از صفحه Checkout و بازگشت مستقیم به همان بسته"""
    user_id = callback.from_user.id
    lang = get_user(user_id).get('lang', 'fa')
    parts = callback.data.split("_")
    try:
        category_id = int(parts[3])
        package_id = int(parts[4])
    except (ValueError, IndexError):
        await safe_answer(callback, t('i18n_process_error', lang), alert=True)
        return

    state = user_states.setdefault(user_id, {})
    state['awaiting_coupon_code'] = True
    state['return_to_package'] = [category_id, package_id]
    state['timestamp'] = now_tehran_iso()

    prompt = (
        "🏷️ <b>کد تخفیف خود را وارد کنید:</b>\n\n"
        "پس از تایید، بلافاصله به همین بسته با قیمت جدید برمی‌گردید."
        if lang == "fa"
        else "🏷️ <b>Enter your coupon code:</b>\n\nOnce applied, you can return straight to this package with the updated price."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="🔙 بازگشت به بسته" if lang == "fa" else "🔙 Back to Package",
            callback_data=f"buy_package_{category_id}_{package_id}",
            style="danger",
        )
    ]])
    await safe_edit_or_send_text(callback, prompt, reply_markup=kb, parse_mode=ParseMode.HTML)
    await safe_answer(callback)


@router.callback_query(F.data == "show_ready_categories_keep_coupon")
async def show_ready_categories_keep_coupon(callback: CallbackQuery):
    """نمایش دسته‌بندی بسته‌ها - با حفظ کوپن"""
    user_id = callback.from_user.id
    user_state = user_states.get(user_id, {})
    coupon_code = user_state.get('coupon_code')
    coupon_discount = user_state.get('coupon_discount')
    coupon_applied = user_state.get('coupon_applied')
    if user_id in user_states:
        user_states[user_id].pop('is_ready_package', None)
        user_states[user_id].pop('price', None)
        user_states[user_id].pop('inbound_id', None)
        user_states[user_id].pop('category_id', None)
        user_states[user_id].pop('package_id', None)
        user_states[user_id].pop('category_name', None)
        user_states[user_id].pop('current_page', None)
        if coupon_applied and coupon_code:
            user_states[user_id]['coupon_code'] = coupon_code
            user_states[user_id]['coupon_discount'] = coupon_discount
            user_states[user_id]['coupon_applied'] = True
            logger.info(f"🏷️ coupon {coupon_code} for user {user_id} was preserved when returning to packages")
    await show_ready_categories(callback)


@router.callback_query(F.data.startswith("pay_ready_package_balance_"))
async def pay_ready_package_balance(callback: CallbackQuery):
    """پرداخت از موجودی برای بسته آماده"""
    user_id = callback.from_user.id
    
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

    try:
        async with payment_guard.lock_user(user_id):
            return await _process_pay_ready_package_balance(callback, user_id)
    except PaymentInProgressError:
        lang = get_user(user_id).get('lang', 'fa')
        msg = (
            "⏳ درخواست پرداخت شما در حال پردازش است، لطفاً شکیبا باشید."
            if lang == "fa"
            else "⏳ Your payment is already being processed, please wait."
        )
        await safe_answer(callback, msg, alert=True)
        return


async def _process_pay_ready_package_balance(callback: CallbackQuery, user_id: int):
    try:
        parts = callback.data.split("_")
        if len(parts) >= 6 and parts[3] == "balance":
            category_id = int(parts[4])
            package_id = int(parts[5])
        else:
            category_id = int(parts[3])
            package_id = int(parts[4])
    except (ValueError, IndexError):
        await callback.answer(t('i18n_process_error', get_user(callback.from_user.id).get('lang', 'fa')), show_alert=True)
        return
    
    category = None
    package = None
    
    for c in READY_PACKAGES.get('categories', []):
        if c.get('id') == category_id and c.get('is_active', True):
            category = c
            for p in c.get('packages', []):
                if p.get('id') == package_id and p.get('is_active', True):
                    package = p
                    break
            break
    
    if not category or not package:
        await callback.answer(t('package_not_found_1847864740', get_user(user_id).get('lang', 'fa')), show_alert=True)
        return
    
    lang = get_user(user_id).get('lang', 'fa')
    user = get_user(user_id)
    
    volume = package.get('volume', 0)
    days = package.get('days', 30)
    orig_price = package.get('price', 0)
    disc_info = resolve_category_package_discount(user_id, category)
    discount_percent = disc_info['discount_percent']
    discount_source = disc_info['discount_source']
    price = max(0, orig_price - (orig_price * discount_percent // 100)) if discount_percent > 0 else orig_price
    from services.conversion_engine import expire_stale_open_invoices
    from user_manager import get_locked_balance_details
    expire_stale_open_invoices(user_id)
    balance = int(user.get('balance', 0) or 0)
    locked_balance, lock_oids = get_locked_balance_details(user_id)
    available_balance = max(0, balance - locked_balance)
    inbound_id = category.get('inbound_id')
    
    if available_balance < price:
        if locked_balance > 0:
            oids_str = "، ".join(f"#{i}" for i in lock_oids) if lock_oids else ""
            lock_alert = (
                f"🔒 {locked_balance:,} تومان از موجودی شما برای سفارش باز ({oids_str}) قفل است و قابل استفاده نیست.\n"
                f"موجودی قابل استفاده: {available_balance:,} تومان | مبلغ بسته: {price:,} تومان"
                if lang == "fa"
                else f"🔒 {locked_balance:,} Toman is locked for open order ({oids_str}) and cannot be spent.\n"
                f"Available: {available_balance:,} Toman | Plan Price: {price:,} Toman"
            )
            await callback.answer(lock_alert, show_alert=True)
        else:
            await callback.answer(
                t('insufficient_balance_balance_4c0cf35f27', lang, fa_parts=lambda: (f'{balance:,}', f'{price:,}'), en_parts=lambda: (f'{balance:,}', f'{price:,}')),
                show_alert=True
            )
        return
    
    new_balance = balance - price
    update_user(user_id, 'balance', new_balance)

    await callback.message.edit_text(t('i18n_processing_please_wait', lang))
    
    from services.wg_panel_service import (
        get_category_panel_type,
        get_category_wg_config_file,
        is_wg_panel_category,
        wg_create_order_peer,
    )
    is_wg_cat = is_wg_panel_category(category)
    wg_cfg_file = get_category_wg_config_file(category) if is_wg_cat else None

    order_id = create_order(user_id, volume, days, price, "ready_package")
    update_order(order_id, 
                status='pending',
                delivery_status='pending',
                category_id=category_id,
                category_name=category.get('name'),
                package_id=package_id,
                inbound_id=None if is_wg_cat else inbound_id,
                panel_type=get_category_panel_type(category),
                wg_config_file=wg_cfg_file,
                original_price=orig_price,
                discount_percent=discount_percent,
                discount_source=discount_source,
                payment_method='balance')
    
    await callback.message.edit_text(t('i18n_processing_config_in_panel', lang))
    
    timestamp = int(datetime.now().timestamp())
    email = f"user{user_id}_{timestamp}"
    user_name = user.get('name', f'کاربر_{user_id}')
    
    if is_wg_cat:
        ok_wg, conf_text, wg_err = await wg_create_order_peer(
            order_id, user_id, volume, days, category_id=category_id, config_file=wg_cfg_file
        )
        sub_link = conf_text if ok_wg else None
        if not ok_wg:
            logger.error(f"❌ [pay_ready_package_balance] WG peer creation failed for order #{order_id}: {wg_err}")
    else:
        sub_link = await xui_create_client_with_inbound(email, volume, days, user_name, user_id, inbound_id)
    
    if sub_link:
        approved_updates = {
            'status': 'approved',
            'delivery_status': 'delivered',
            'approved_date': now_tehran().strftime("%Y-%m-%d %H:%M:%S"),
            'purchase_recorded': True,
        }
        if not is_wg_cat:
            approved_updates.update({
                'config_link': sub_link,
                'sub_link': sub_link,
                'email': email,
            })
        update_order(order_id, **approved_updates)

        record_purchase(user_id, price)
        if discount_source == 'coupon':
            consume_coupon(user_id)
        await check_referral_bonus(user_id)
        
        await send_config_with_qr_option(user_id, order_id, volume, days, price, sub_link, lang)
        try:
            from services.conversion_engine import finalize_conversion_on_order_approved
            await finalize_conversion_on_order_approved(bot or get_bot(), user_id, order_id, paid_price=price)
        except Exception as _conv_err:
            logger.warning(f"Conversion hook warning (pay_ready_package_balance): {_conv_err}")
        
        cat_name = category.get('name') if lang == "fa" else category.get('name_en', category.get('name'))
        
        success_text = t('b_purchase_successful_b_b_b_a8c4cea204', lang, fa_parts=lambda: (f"{category.get('icon', '📦')}", f'{cat_name}', f'{volume}', f'{days}', f'{price:,}', f'{new_balance:,}'), en_parts=lambda: (f"{category.get('icon', '📦')}", f'{cat_name}', f'{volume}', f'{days}', f'{price:,}', f'{new_balance:,}'))
        
        await callback.message.answer(
            success_text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=t('view_configs_0ba48783cd', lang),
                    callback_data="my_configs"
                )],
                [InlineKeyboardButton(
                    text=t('main_menu_0cdd07a7cc', lang),
                    callback_data="back_to_main"
                )]
            ])
        )
        
        current_bot = bot or get_bot()
        if current_bot:
            try:
                await current_bot.send_message(
                    user_id,
                    f"{premium_emoji('star', '⭐')} {t('please_rate_our_service_e52df3f954', lang)}",
                    reply_markup=get_feedback_keyboard(order_id, lang)
                )
            except Exception as e:
                logger.error(f"Error sending feedback request: {e}")
        
        logger.info(f"✅ Ready-made package purchased for user {user_id} - order #{order_id} - {volume}GB/{days} days - {price:,}tomans")
        
        if log_system:
            log_cat_name = category.get('name_en') or cat_name
            await log_system.log_purchase(user_id, order_id, volume, days, price, f"Ready package - {log_cat_name}")
        
    else:
        update_user(user_id, 'balance', balance)
        update_order(order_id, status='cancelled', delivery_status='panel_failed_refunded')
        
        error_msg = t('error_creating_config_your_b_3996a20cfc', lang)
        await callback.message.answer(
            error_msg,
            reply_markup=get_back_only_keyboard(lang)
        )
        logger.error(f"❌ Error creating client for user {user_id}")
    
    await safe_answer(callback)
