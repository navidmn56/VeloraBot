"""
Isolated high-level service & UI layer for the secondary Azumi67 WireGuard Panel.

Keeping category/order resolution, traffic/expiry normalization, peer lifecycle
(create, extend, rotate, delete, sync), and Telegram delivery/guides in this
dedicated module guarantees that MHSanaei (3X-UI) flows remain completely untouched.
"""

import asyncio
import html
import logging
import re
import secrets
import sys
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from aiogram.enums import ParseMode
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

import config as app_config
from core.save_scheduler import schedule_save
from database import READY_PACKAGES, configs_pool, now_tehran, orders
from text_utils import format_traffic_info
from wireguard_card_generator import generate_wireguard_qr_code
from services.wg_panel_api import (
    wg_bytes_to_data_limit,
    wg_create_peer,
    wg_days_to_expiry_fields,
    wg_delete_peer,
    wg_download_peer_config,
    wg_edit_peer,
    wg_format_data_limit,
    wg_get_all_peers,
    wg_get_configs,
    wg_get_peer_info,
    wg_get_peer_info_status,
    wg_get_peer_link,
    wg_is_enabled,
    wg_minutes_to_expiry_fields,
    wg_normalize_config_file,
    wg_parse_limit_to_bytes,
    wg_reset_traffic,
    wg_sanitize_peer_name,
    wg_unblock_peer,
)

logger = logging.getLogger(__name__)

PANEL_TYPE_XUI = "xui"
PANEL_TYPE_WG = "wg_panel"


def _wt(fa: str, en: str, lang: str = "fa") -> str:
    """Return bilingual text locally without altering shared i18n tables."""
    return en if str(lang or "fa").lower() == "en" else fa


def get_category_panel_type(category: Optional[dict]) -> str:
    """Return PANEL_TYPE_WG if category targets the WG panel, else PANEL_TYPE_XUI."""
    if isinstance(category, dict) and category.get("panel_type") == PANEL_TYPE_WG:
        return PANEL_TYPE_WG
    return PANEL_TYPE_XUI


def is_wg_panel_category(category: Optional[dict]) -> bool:
    """Return True if a category belongs to the Azumi67 WireGuard panel."""
    return get_category_panel_type(category) == PANEL_TYPE_WG


def find_category_by_id(category_id: Any) -> Optional[dict]:
    """Find a ready-package category dictionary by numeric/string ID."""
    if category_id is None:
        return None
    try:
        target_id = int(category_id)
    except (TypeError, ValueError):
        return None
    for cat in READY_PACKAGES.get("categories", []):
        if isinstance(cat, dict) and cat.get("id") == target_id:
            return cat
    return None


def get_order_panel_type(order: Optional[dict]) -> str:
    """Determine which panel owns `order` (`xui` or `wg_panel`)."""
    if not isinstance(order, dict):
        return PANEL_TYPE_XUI
    explicit = order.get("panel_type")
    if explicit == PANEL_TYPE_WG:
        return PANEL_TYPE_WG
    if explicit == PANEL_TYPE_XUI:
        return PANEL_TYPE_XUI
    if order.get("wg_peer_name") or order.get("wg_config_file"):
        return PANEL_TYPE_WG
    cat = find_category_by_id(order.get("category_id"))
    if cat is not None:
        return get_category_panel_type(cat)
    return PANEL_TYPE_XUI


def is_wg_panel_order(order: Optional[dict]) -> bool:
    """Return True when `order` belongs to the secondary WireGuard panel."""
    return get_order_panel_type(order) == PANEL_TYPE_WG


def get_category_wg_config_file(category: Optional[dict]) -> str:
    """Resolve the WireGuard interface file configured on a category."""
    if isinstance(category, dict):
        cfg = category.get("wg_config_file")
        if cfg:
            return wg_normalize_config_file(cfg)
    return wg_normalize_config_file(None)


def get_order_wg_config_file(order: Optional[dict]) -> str:
    """Resolve the WireGuard interface file for an order."""
    if isinstance(order, dict):
        if order.get("wg_config_file"):
            return wg_normalize_config_file(order.get("wg_config_file"))
        cat = find_category_by_id(order.get("category_id"))
        if cat is not None:
            return get_category_wg_config_file(cat)
    return wg_normalize_config_file(None)


def get_order_wg_peer_name(order: Optional[dict]) -> Optional[str]:
    """Return the Azumi67 peer_name stored for an order."""
    if not isinstance(order, dict):
        return None
    val = order.get("wg_peer_name") or order.get("email")
    return str(val).strip() if val else None


def wg_build_unique_peer_name(
    user_id: Any,
    order_id: Any = None,
    suffix: Optional[str] = None,
) -> str:
    """Build a collision-safe peerName matching Azumi67's ^[a-zA-Z0-9_-]+$ constraint."""
    ts = int(time.time()) % 1000000
    parts = [f"u{user_id}"]
    if order_id is not None:
        parts.append(f"o{order_id}")
    else:
        parts.append(f"t{ts}")
    if suffix:
        parts.append(str(suffix))
    return wg_sanitize_peer_name("_".join(parts))


def wg_build_conf_filename(order_id: Any, order: Optional[dict] = None) -> str:
    """
    Build a clean WireGuard `.conf` filename whose interface stem stays within the
    15-character `[a-zA-Z0-9_-]` limit enforced by Windows/Android/iOS WireGuard apps.
    """
    raw_id = re.sub(r"[^a-zA-Z0-9_-]+", "", str(order_id or "")).strip("_-")
    if not raw_id:
        return "wg-config.conf"
    stem = f"wg-{raw_id}"
    if len(stem) > 15:
        stem = f"wg-{raw_id[-12:]}"
    return f"{stem[:15]}.conf"


def wg_peer_to_xui_models(peer_info: Optional[dict]) -> Tuple[Optional[dict], Optional[dict]]:
    """
    Normalize Azumi67 `peerInfo` dict into `(client_info, traffic_data)` compatible with
    `text_utils.format_traffic_info`, `alert_system`, and `daily_usage_system`.

    Azumi67 notes (verified against `src/app.py`):
    - `used` is cumulative bytes consumed.
    - `limit` is e.g. `"50GiB"` or `"512MiB"`.
    - `remaining_time` is integer remaining minutes.
    - `first_usage` is `True` once timer is active (immediately, or after first handshake),
      and `False` while waiting for first connection.
    """
    if not isinstance(peer_info, dict):
        return None, None

    total_bytes = wg_parse_limit_to_bytes(peer_info.get("limit"))
    used_bytes = max(0, int(peer_info.get("used") or 0))
    remaining_minutes = int(peer_info.get("remaining_time") or 0)
    first_usage_started = bool(peer_info.get("first_usage", True))
    expiry_blocked = bool(peer_info.get("expiry_blocked", False))
    monitor_blocked = bool(peer_info.get("monitor_blocked", False))

    # Floor to minute boundary so synthetic expiry timestamps don't jitter every second across polls
    now_dt = datetime.now().replace(second=0, microsecond=0)
    has_expiry = bool(peer_info.get("expiry_time") or peer_info.get("expiry_date"))
    if expiry_blocked:
        # Use a fixed yesterday midnight epoch so expired peers never creep forward on each check
        expiry_ms = int((now_dt - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    elif not first_usage_started and remaining_minutes > 0:
        # Negative ms matches Sanaei convention for "X days after first connection"
        expiry_ms = -int(remaining_minutes * 60 * 1000)
    elif remaining_minutes > 0:
        expiry_ms = int((now_dt + timedelta(minutes=remaining_minutes)).timestamp() * 1000)
    elif has_expiry:
        expiry_ms = int((now_dt - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    else:
        expiry_ms = 0

    # Azumi67 stores cumulative traffic strictly as `used` while rx/tx kernel counters can
    # fluctuate or reset across interface restarts. Keeping `up=0, down=used_bytes` keeps
    # counters monotonic so daily_usage_system records exact deltas without phantom spikes.
    up_bytes = 0
    down_bytes = used_bytes

    client_info = {
        "email": peer_info.get("peer_name") or "",
        "totalGB": total_bytes,
        "expiryTime": expiry_ms,
        "enable": not (expiry_blocked or monitor_blocked),
        "wg_peer_ip": peer_info.get("peer_ip"),
        "wg_config_file": peer_info.get("config"),
        "wg_dns": peer_info.get("dns"),
        "wg_mtu": peer_info.get("mtu"),
        "wg_keepalive": peer_info.get("persistent_keepalive"),
        "wg_remaining_minutes": remaining_minutes,
        "wg_expiry_blocked": expiry_blocked,
        "wg_monitor_blocked": monitor_blocked,
        "wg_first_usage_started": first_usage_started,
    }
    traffic_data = {
        "up": up_bytes,
        "down": down_bytes,
        "total": used_bytes,
        "limit_bytes": total_bytes,
        "enable": client_info["enable"],
    }
    return client_info, traffic_data


def _persist_wg_fields_on_order(
    order_id: Any,
    *,
    peer_name: str,
    config_file: str,
    conf_text: str,
    peer_ip: Optional[str] = None,
    short_link: Optional[str] = None,
) -> Optional[dict]:
    """Store WireGuard peer metadata onto `orders[str(order_id)]` cleanly."""
    oid_key = str(order_id)
    order = orders.get(oid_key)
    if not isinstance(order, dict):
        return None
    order["panel_type"] = PANEL_TYPE_WG
    order["wg_config_file"] = config_file
    order["wg_peer_name"] = peer_name
    order["email"] = peer_name
    if peer_ip:
        order["wg_peer_ip"] = peer_ip
    if short_link:
        order["wg_short_link"] = short_link
    if conf_text:
        order["wg_config_text"] = conf_text
        order["config_link"] = conf_text
    schedule_save(2.0)
    return order


async def wg_fetch_order_models(
    order: Optional[dict],
) -> Tuple[Optional[dict], Optional[dict], str]:
    """
    Fetch `(client_info, traffic_data, state)` for a WireGuard-panel order.
    `state` is `"ok"`, `"not_found"`, or `"error"`.
    """
    if not isinstance(order, dict) or not wg_is_enabled():
        return None, None, "error"
    peer_name = get_order_wg_peer_name(order)
    if not peer_name:
        return None, None, "not_found"
    cfg_file = get_order_wg_config_file(order)
    state, peer_info, _ = await wg_get_peer_info_status(peer_name, cfg_file)
    if state != "ok" or not peer_info:
        return None, None, state
    client_info, traffic_data = wg_peer_to_xui_models(peer_info)
    return client_info, traffic_data, "ok"


async def wg_get_live_client_and_traffic(order_id: Any) -> Tuple[Optional[dict], Optional[dict]]:
    """Convenience helper for handlers needing normalized client & traffic by order_id."""
    order = orders.get(str(order_id))
    if not order:
        return None, None
    client_info, traffic_data, _ = await wg_fetch_order_models(order)
    return client_info, traffic_data


async def wg_ensure_conf_text(
    order_id: Any,
    order: Optional[dict] = None,
    force_refresh: bool = True,
) -> Optional[str]:
    """
    Obtain the freshest `.conf` text for an order from the WireGuard panel so admin changes
    (Endpoint, MTU, DNS, AllowedIPs) propagate immediately, falling back to cache on network error.
    """
    ord_obj = order if isinstance(order, dict) else orders.get(str(order_id))
    if not isinstance(ord_obj, dict):
        return None

    cached_conf = ord_obj.get("wg_config_text")
    if cached_conf and "[Interface]" in str(cached_conf) and not force_refresh:
        return str(cached_conf).strip()

    peer_name = get_order_wg_peer_name(ord_obj)
    cfg_file = get_order_wg_config_file(ord_obj)
    if peer_name and wg_is_enabled():
        live_conf = await wg_download_peer_config(peer_name, cfg_file)
        if live_conf and "[Interface]" in live_conf:
            live_clean = live_conf.strip()
            cached_clean = str(cached_conf).strip() if cached_conf else ""
            if live_clean != cached_clean or not ord_obj.get("config_link"):
                ord_obj["wg_config_text"] = live_clean
                ord_obj["config_link"] = live_clean
                addr_match = re.search(r"^\s*Address\s*=\s*([^\r\n]+)", live_clean, re.MULTILINE | re.IGNORECASE)
                if addr_match:
                    ord_obj["wg_peer_ip"] = addr_match.group(1).strip()
                schedule_save(2.0)
            return live_clean

    if cached_conf and "[Interface]" in str(cached_conf):
        return str(cached_conf).strip()
    raw_link = ord_obj.get("config_link")
    if isinstance(raw_link, str) and "[Interface]" in raw_link:
        return raw_link.strip()
    return None


async def wg_create_order_peer(
    order_id: Any,
    user_id: Any,
    volume_value: float,
    days: int,
    *,
    category_id: Any = None,
    config_file: Optional[str] = None,
    is_mb: bool = False,
    custom_peer_name: Optional[str] = None,
    dns: Optional[str] = None,
    mtu: Optional[int] = None,
    persistent_keepalive: Optional[int] = None,
    allowed_ips: Optional[str] = None,
    first_usage: Optional[bool] = None,
    meta_out: Optional[dict] = None,
) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Create a WireGuard peer on the Azumi67 panel for an order/test service.

    Returns `(success, conf_text, error_message)`.
    Also saves WG metadata onto `orders[str(order_id)]` when present.
    """
    if not wg_is_enabled():
        return False, None, "WireGuard panel is disabled"

    order = orders.get(str(order_id)) if order_id is not None else None
    cat = find_category_by_id(category_id or (order.get("category_id") if isinstance(order, dict) else None))
    cfg_file = wg_normalize_config_file(
        config_file
        or (order.get("wg_config_file") if isinstance(order, dict) else None)
        or (cat.get("wg_config_file") if isinstance(cat, dict) else None)
    )

    try:
        data_limit = wg_format_data_limit(volume_value, is_mb=is_mb)
    except ValueError as exc:
        return False, None, str(exc)

    expiry_fields = wg_days_to_expiry_fields(days)

    candidate_name = (
        wg_sanitize_peer_name(custom_peer_name)
        if custom_peer_name
        else wg_build_unique_peer_name(user_id, order_id)
    )

    # Because Azumi67 create-peer overwrites/clashes if peer_name already exists, ensure uniqueness
    if wg_is_enabled():
        state, _, _ = await wg_get_peer_info_status(candidate_name, cfg_file)
        if state == "ok":
            candidate_name = wg_build_unique_peer_name(
                user_id, order_id, suffix=f"{int(time.time()) % 10000}_{secrets.token_hex(2)}"
            )

    ok, created, err = await wg_create_peer(
        candidate_name,
        data_limit,
        expiry_months=expiry_fields["expiryMonths"],
        expiry_days=expiry_fields["expiryDays"],
        expiry_hours=expiry_fields["expiryHours"],
        expiry_minutes=expiry_fields["expiryMinutes"],
        config_file=cfg_file,
        dns=dns,
        mtu=mtu,
        persistent_keepalive=persistent_keepalive,
        allowed_ips=allowed_ips,
        first_usage=first_usage,
    )
    if not ok or not created:
        return False, None, err or "Failed to create WireGuard peer"

    final_name = created.get("peer_name") or candidate_name
    final_ip = created.get("peer_ip")
    short_link = created.get("short_link")

    conf_text = await wg_download_peer_config(final_name, cfg_file)
    if not conf_text:
        await asyncio.sleep(0.3)
        conf_text = await wg_download_peer_config(final_name, cfg_file)

    if not conf_text:
        # Roll back orphan peer so user does not stay without working config
        await wg_delete_peer(final_name, cfg_file)
        return False, None, "Created WireGuard peer but failed to download .conf file"

    if not short_link:
        short_link = await wg_get_peer_link(final_name, cfg_file)

    if isinstance(meta_out, dict):
        meta_out.update(
            {
                "panel_type": PANEL_TYPE_WG,
                "wg_config_file": cfg_file,
                "wg_peer_name": final_name,
                "email": final_name,
                "wg_peer_ip": final_ip,
                "wg_short_link": short_link,
                "wg_config_text": conf_text,
            }
        )

    if isinstance(order, dict):
        _persist_wg_fields_on_order(
            order_id,
            peer_name=final_name,
            config_file=cfg_file,
            conf_text=conf_text,
            peer_ip=final_ip,
            short_link=short_link,
        )

    return True, conf_text, None


async def wg_extend_order_peer(
    order_id: Any,
    extra_volume_gb: float,
    extra_days: int,
    *,
    is_same_category: bool = True,
    new_category: Optional[dict] = None,
    reset_on_category_change: bool = True,
) -> Tuple[bool, Optional[str]]:
    """
    Renew/extend an existing WireGuard-panel order accurately on Azumi67.

    Handles:
    - Exact remaining minute preservation (`remaining_time + extra_days * 1440`).
    - Cumulative or reset-backed volume addition within Azumi's 1..1024GiB schema cap.
    - Explicit `/api/unblock-peer` if expired or quota-blocked.
    - Seamless migration if extending into a different `.conf` interface.
    """
    order = orders.get(str(order_id))
    if not isinstance(order, dict):
        return False, "Order not found"

    if not wg_is_enabled():
        return False, "WireGuard panel is disabled"

    old_peer_name = get_order_wg_peer_name(order)
    old_cfg_file = get_order_wg_config_file(order)
    if not old_peer_name:
        return False, "Missing WireGuard peer name on order"

    target_cfg_file = old_cfg_file
    if new_category and isinstance(new_category, dict):
        target_cfg_file = get_category_wg_config_file(new_category)

    state, peer_info, err = await wg_get_peer_info_status(old_peer_name, old_cfg_file)
    if state != "ok" or not peer_info:
        return False, err or "WireGuard peer not found in panel"

    used_bytes = max(0, int(peer_info.get("used") or 0))
    current_limit_bytes = wg_parse_limit_to_bytes(peer_info.get("limit"))
    remaining_bytes = max(0, current_limit_bytes - used_bytes)
    current_rem_min = max(0, int(peer_info.get("remaining_time") or 0))
    is_blocked = bool(peer_info.get("monitor_blocked") or peer_info.get("expiry_blocked"))

    extra_bytes = int(round(max(0.0, float(extra_volume_gb)) * (1024 ** 3)))
    extra_mins = max(1, int(extra_days)) * 1440

    # Cross-interface category switch: create new peer on target interface, then remove old one
    if target_cfg_file != old_cfg_file:
        if reset_on_category_change and not is_same_category:
            new_vol_gb = float(extra_volume_gb)
            total_mins = extra_mins
        else:
            new_vol_gb = max(0.001, (remaining_bytes + extra_bytes) / float(1024 ** 3))
            total_mins = (0 if bool(peer_info.get("expiry_blocked")) else current_rem_min) + extra_mins

        new_peer_name = wg_build_unique_peer_name(
            order.get("user_id"), order_id, suffix=f"c{int(time.time()) % 10000}"
        )
        try:
            new_limit_str = wg_format_data_limit(new_vol_gb, is_mb=False)
        except ValueError as exc:
            return False, str(exc)

        exp_fields = wg_minutes_to_expiry_fields(total_mins)
        ok_c, created, err_c = await wg_create_peer(
            new_peer_name,
            new_limit_str,
            expiry_months=exp_fields["expiryMonths"],
            expiry_days=exp_fields["expiryDays"],
            expiry_hours=exp_fields["expiryHours"],
            expiry_minutes=exp_fields["expiryMinutes"],
            config_file=target_cfg_file,
        )
        if not ok_c or not created:
            return False, err_c or "Failed to create peer on target interface"

        conf_text = await wg_download_peer_config(created["peer_name"], target_cfg_file)
        if not conf_text:
            await wg_delete_peer(created["peer_name"], target_cfg_file)
            return False, "Failed to download config for switched interface"

        _persist_wg_fields_on_order(
            order_id,
            peer_name=created["peer_name"],
            config_file=target_cfg_file,
            conf_text=conf_text,
            peer_ip=created.get("peer_ip"),
            short_link=created.get("short_link"),
        )
        await wg_delete_peer(old_peer_name, old_cfg_file)
    else:
        max_panel_bytes = 1024 * (1024 ** 3)
        should_reset_traffic = False

        if not is_same_category and reset_on_category_change:
            should_reset_traffic = True
            target_limit_bytes = max(1024 * 1024, extra_bytes)
            target_mins = extra_mins
        else:
            # Keep non-expired remaining time and non-exhausted volume
            if peer_info.get("expiry_blocked") or current_rem_min <= 0:
                target_mins = extra_mins
            else:
                target_mins = current_rem_min + extra_mins

            if peer_info.get("monitor_blocked") or remaining_bytes <= 0:
                # Exhausted: reset traffic counter cleanly and grant fresh extra volume
                should_reset_traffic = True
                target_limit_bytes = max(1024 * 1024, extra_bytes)
            else:
                cumulative_bytes = current_limit_bytes + extra_bytes
                if cumulative_bytes <= max_panel_bytes:
                    target_limit_bytes = cumulative_bytes
                else:
                    should_reset_traffic = True
                    target_limit_bytes = min(max_panel_bytes, remaining_bytes + extra_bytes)

        if should_reset_traffic:
            ok_rt, err_rt = await wg_reset_traffic(old_peer_name, old_cfg_file)
            if not ok_rt:
                return False, err_rt or "Failed to reset WireGuard peer traffic"

        new_limit_str = wg_bytes_to_data_limit(target_limit_bytes)
        exp_fields = wg_minutes_to_expiry_fields(target_mins)
        ok_ed, _, err_ed = await wg_edit_peer(
            old_peer_name,
            config_file=old_cfg_file,
            data_limit=new_limit_str,
            expiry_months=exp_fields["expiryMonths"],
            expiry_days=exp_fields["expiryDays"],
            expiry_hours=exp_fields["expiryHours"],
            expiry_minutes=exp_fields["expiryMinutes"],
        )
        if not ok_ed:
            return False, err_ed or "Failed to edit WireGuard peer"

        if is_blocked or should_reset_traffic:
            ok_ub, err_ub = await wg_unblock_peer(old_peer_name, old_cfg_file)
            if not ok_ub:
                logger.warning("wg_unblock_peer(%s) returned warning: %s", old_peer_name, err_ub)

        conf_text = await wg_download_peer_config(old_peer_name, old_cfg_file)
        if conf_text:
            _persist_wg_fields_on_order(
                order_id,
                peer_name=old_peer_name,
                config_file=old_cfg_file,
                conf_text=conf_text,
            )

    # Update local order record cleanly matching Sanaei extend_service fields
    try:
        old_vol = float(order.get("volume") or 0)
    except (TypeError, ValueError):
        old_vol = 0.0
    try:
        old_days = int(order.get("days") or 30)
    except (TypeError, ValueError):
        old_days = 30

    if not is_same_category and reset_on_category_change:
        order["volume"] = float(extra_volume_gb)
        order["days"] = int(extra_days)
    else:
        order["volume"] = (
            float(extra_volume_gb)
            if (peer_info.get("monitor_blocked") or remaining_bytes <= 0)
            else (old_vol + float(extra_volume_gb))
        )
        order["days"] = int(extra_days) if (peer_info.get("expiry_blocked") or current_rem_min <= 0) else (old_days + int(extra_days))

    if new_category and isinstance(new_category, dict):
        order["category_id"] = new_category.get("id")
        order["category_name"] = new_category.get("name")

    order["renewal_count"] = int(order.get("renewal_count") or 0) + 1
    order["last_renewed"] = now_tehran().isoformat()
    order["expiry_date"] = (now_tehran() + timedelta(days=int(order["days"]))).isoformat()
    order["status"] = "approved"
    schedule_save(2.0)

    try:
        main_mod = sys.modules.get("main")
        alert_sys = getattr(main_mod, "alert_system", None) if main_mod else None
        if alert_sys is not None:
            clear_id = int(order_id) if str(order_id).isdigit() else order_id
            alert_sys.clear_cache(clear_id)
    except Exception:
        pass

    return True, None


async def wg_rotate_order_peer(order_id: Any) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Rotate WireGuard keys and assigned peer IP by creating a replacement peer with
    the exact remaining volume and remaining time, updating the order, and removing
    the old peer only after the replacement `.conf` is verified.
    """
    order = orders.get(str(order_id))
    if not isinstance(order, dict):
        return False, None, "Order not found"
    if not wg_is_enabled():
        return False, None, "WireGuard panel is disabled"

    old_peer = get_order_wg_peer_name(order)
    cfg_file = get_order_wg_config_file(order)
    if not old_peer:
        return False, None, "Missing existing WireGuard peer name"

    state, peer_info, err = await wg_get_peer_info_status(old_peer, cfg_file)
    if state != "ok" or not peer_info:
        return False, None, err or "Peer not found in panel"

    used_bytes = max(0, int(peer_info.get("used") or 0))
    limit_bytes = wg_parse_limit_to_bytes(peer_info.get("limit"))
    remaining_bytes = max(1024 * 1024, limit_bytes - used_bytes)
    remaining_mins = max(1, int(peer_info.get("remaining_time") or 0))

    new_limit_str = wg_bytes_to_data_limit(remaining_bytes)
    exp_fields = wg_minutes_to_expiry_fields(remaining_mins)
    first_usage_flag = not bool(peer_info.get("first_usage", True))

    new_peer = wg_build_unique_peer_name(
        order.get("user_id") or 0,
        order_id,
        suffix=f"r{secrets.token_hex(3)}",
    )
    if new_peer == old_peer:
        new_peer = wg_build_unique_peer_name(
            order.get("user_id") or 0,
            order_id,
            suffix=f"r{secrets.token_hex(4)}",
        )

    ok, created, create_err = await wg_create_peer(
        new_peer,
        new_limit_str,
        expiry_months=exp_fields["expiryMonths"],
        expiry_days=exp_fields["expiryDays"],
        expiry_hours=exp_fields["expiryHours"],
        expiry_minutes=exp_fields["expiryMinutes"],
        config_file=cfg_file,
        dns=peer_info.get("dns"),
        mtu=peer_info.get("mtu"),
        persistent_keepalive=peer_info.get("persistent_keepalive"),
        allowed_ips=peer_info.get("allowed_ips"),
        first_usage=first_usage_flag,
    )
    if not ok or not created:
        return False, None, create_err or "Failed to create replacement WireGuard peer"

    final_name = created.get("peer_name") or new_peer
    new_conf = await wg_download_peer_config(final_name, cfg_file)
    if not new_conf:
        await asyncio.sleep(0.3)
        new_conf = await wg_download_peer_config(final_name, cfg_file)

    if not new_conf:
        if final_name and final_name != old_peer:
            await wg_delete_peer(final_name, cfg_file)
        return False, None, "Failed to download replacement .conf file"

    _persist_wg_fields_on_order(
        order_id,
        peer_name=final_name,
        config_file=cfg_file,
        conf_text=new_conf,
        peer_ip=created.get("peer_ip"),
        short_link=created.get("short_link"),
    )

    if old_peer != final_name:
        await wg_delete_peer(old_peer, cfg_file)

    return True, new_conf, None


async def wg_delete_order_peer(order: Optional[dict]) -> bool:
    """Delete an order's WireGuard peer safely."""
    if not isinstance(order, dict) or not wg_is_enabled():
        return False
    peer_name = get_order_wg_peer_name(order)
    if not peer_name:
        return False
    cfg_file = get_order_wg_config_file(order)
    ok, _ = await wg_delete_peer(peer_name, cfg_file)
    return ok


async def wg_sync_user_configs(user_id: int) -> Tuple[int, int]:
    """
    Sync WG-panel orders belonging to `user_id` against live panel peers.
    Returns `(checked_count, marked_deleted_count)`.
    Only marks an order deleted if `/api/get-peer-info` returns HTTP 404 (`not_found`),
    never on network/timeout errors.
    """
    if not wg_is_enabled():
        return 0, 0

    checked = 0
    deleted = 0
    for oid, order in list(orders.items()):
        if not isinstance(order, dict):
            continue
        if order.get("user_id") != user_id:
            continue
        if order.get("status") != "approved" or order.get("deleted_from_panel"):
            continue
        if not is_wg_panel_order(order):
            continue

        peer_name = get_order_wg_peer_name(order)
        if not peer_name:
            continue
        cfg_file = get_order_wg_config_file(order)
        checked += 1
        state, _, _ = await wg_get_peer_info_status(peer_name, cfg_file)
        if state == "not_found":
            order["status"] = "deleted"
            order["deleted_from_panel"] = True
            order["deleted_date"] = datetime.now().isoformat()
            deleted += 1

    if deleted > 0:
        schedule_save(2.0)
    return checked, deleted


async def wg_sync_deleted_configs(
    existing_wg_orders: Optional[List[Tuple[str, dict]]] = None,
) -> Dict[str, int]:
    """
    Global sync helper for WG-panel orders against `/api/peers`.
    Safely skips any interface whose `/api/peers` call returns `None` (panel error).
    """
    stats = {"checked": 0, "active": 0, "deleted": 0, "errors": 0}
    if not wg_is_enabled():
        return stats

    if existing_wg_orders is None:
        existing_wg_orders = [
            (oid, o)
            for oid, o in list(orders.items())
            if isinstance(o, dict)
            and o.get("status") == "approved"
            and not o.get("deleted_from_panel")
            and is_wg_panel_order(o)
        ]

    if not existing_wg_orders:
        return stats

    # Group by interface config file to minimize API calls
    by_cfg: Dict[str, List[Tuple[str, dict]]] = {}
    for oid, o in existing_wg_orders:
        cfg = get_order_wg_config_file(o)
        by_cfg.setdefault(cfg, []).append((oid, o))

    now_iso = datetime.now().isoformat()
    changed = False

    for cfg_file, group in by_cfg.items():
        peers_list = await wg_get_all_peers(cfg_file, fetch_all=True)
        if peers_list is None:
            stats["errors"] += len(group)
            continue

        peer_names = {
            str(p.get("peer_name")).strip()
            for p in peers_list
            if isinstance(p, dict) and p.get("peer_name")
        }

        for oid, o in group:
            peer_name = get_order_wg_peer_name(o)
            if not peer_name:
                continue
            stats["checked"] += 1
            if peer_name in peer_names:
                stats["active"] += 1
            else:
                # Double-check individually to avoid deleting newly-created peers from stale cache
                state, _, _ = await wg_get_peer_info_status(peer_name, cfg_file)
                if state == "not_found":
                    o["status"] = "deleted"
                    o["deleted_from_panel"] = True
                    o["deleted_date"] = now_iso
                    stats["deleted"] += 1
                    changed = True
                elif state == "ok":
                    stats["active"] += 1
                else:
                    stats["errors"] += 1

    if changed:
        schedule_save(2.0)
    return stats


def _format_wg_header_volume(volume: Any, is_test: bool, lang: str = "fa") -> str:
    """Format package/peer volume identically to Sanaei's `get_config_caption`."""
    try:
        vol_num = float(volume or 0)
    except (TypeError, ValueError):
        vol_num = 0.0
    if vol_num <= 0 or (not is_test and vol_num < 0.001):
        return _wt("نامحدود", "Unlimited", lang)

    if is_test:
        mb = vol_num * 1024.0 if vol_num < 50 else vol_num
        if mb >= 1024:
            gb = mb / 1024.0
            raw = f"{gb:.0f} GB" if gb >= 10 else (f"{gb:.1f} GB" if gb >= 1 else f"{gb:.2f} GB")
        elif mb >= 100:
            raw = f"{mb:.0f} MB"
        elif mb >= 10:
            raw = f"{mb:.1f} MB"
        else:
            raw = f"{mb:.2f} MB"
    elif vol_num < 1:
        mb = vol_num * 1024.0
        if mb >= 100:
            raw = f"{mb:.0f} MB"
        elif mb >= 10:
            raw = f"{mb:.1f} MB"
        else:
            raw = f"{mb:.2f} MB"
    elif vol_num >= 10:
        raw = f"{vol_num:.0f} GB"
    elif vol_num >= 1:
        raw = f"{vol_num:.1f} GB"
    else:
        raw = f"{vol_num:.2f} GB"

    if lang == "fa":
        return raw.replace("GB", "گیگ").replace("MB", "مگ")
    return raw


def wg_build_config_title(
    order: dict,
    client_info: Optional[dict] = None,
    *,
    lang: str = "fa",
    premium_emoji_fn: Optional[Callable[[str, str], str]] = None,
) -> Tuple[str, str]:
    """Return `(title, volume_display)` matching Sanaei's `🌐 کانفیگ <نام> (<حجم>)` format."""
    emoji = premium_emoji_fn or (lambda _k, fb="": fb)
    is_test = bool(
        order.get("type") == "test"
        or order.get("is_test")
        or str(order.get("email") or "").startswith("test_")
    )
    if is_test:
        from database import get_test_service_display
        test_emoji, test_name = get_test_service_display(lang)
        title = f"{test_emoji} {html.escape(test_name)}"
    else:
        cat_fa = (order.get("category_name") or "").strip()
        cat_en = (order.get("category_name_en") or "").strip()
        cat_obj = find_category_by_id(order.get("category_id"))
        if not cat_fa and cat_obj:
            cat_fa = (cat_obj.get("name") or "").strip()
        if not cat_en and cat_obj:
            cat_en = (cat_obj.get("name_en") or "").strip()

        globe = emoji("globe", "🌐")
        if lang == "fa":
            clean = cat_fa
            if clean.startswith("کانفیگ"):
                clean = clean[len("کانفیگ"):].strip()
            clean = clean.lstrip(" -—_:").strip()
            title = f"{globe} کانفیگ {html.escape(clean)}" if clean else f"{globe} کانفیگ شما"
        else:
            clean = cat_en or cat_fa
            for prefix in ("Config ", "config ", "Config-", "Config_"):
                if clean.startswith(prefix):
                    clean = clean[len(prefix):]
                    break
            if clean.lower().startswith("config"):
                clean = clean[len("config"):].strip()
            clean = clean.lstrip(" -—_:").strip()
            title = f"{globe} {html.escape(clean)} Config" if clean else f"{globe} Your Config"

    # Prefer live panel quota when available so admin quota changes appear immediately
    vol_val = order.get("volume", 0)
    if isinstance(client_info, dict) and (client_info.get("totalGB") or 0) > 0:
        live_gb = client_info["totalGB"] / float(1024 ** 3)
        vol_val = live_gb
    vol_display = _format_wg_header_volume(vol_val, is_test=is_test, lang=lang)
    return title, vol_display


def wg_build_specs_caption(
    order_id: Any,
    order: dict,
    client_info: Optional[dict] = None,
    traffic_data: Optional[dict] = None,
    *,
    lang: str = "fa",
    premium_emoji_fn: Optional[Callable[[str, str], str]] = None,
) -> str:
    """
    Build clean Sanaei-style service summary (`🌐 کانفیگ <دسته> (<حجم>)` + live usage/expiry),
    without exposing raw peer internals, setup instructions, or Xray subscription links.
    """
    title, vol_display = wg_build_config_title(
        order, client_info, lang=lang, premium_emoji_fn=premium_emoji_fn
    )
    traffic_block = ""
    if client_info:
        traffic_block = format_traffic_info(
            client_info,
            traffic_data,
            lang=lang,
            premium_emoji_fn=premium_emoji_fn,
        )
        if not client_info.get("wg_first_usage_started", True) and int(client_info.get("wg_remaining_minutes") or 0) > 0:
            rem_mins = int(client_info.get("wg_remaining_minutes") or 0)
            d_cnt = rem_mins // 1440
            h_cnt = (rem_mins % 1440) // 60
            wait_str = (
                (f"{d_cnt} روز" if d_cnt else f"{h_cnt} ساعت") + " (شروع پس از اولین اتصال)"
                if lang == "fa"
                else (f"{d_cnt}d" if d_cnt else f"{h_cnt}h") + " (starts on 1st connection)"
            )
            traffic_block = traffic_block.replace("نامحدود", wait_str).replace("Unlimited", wait_str)
        if traffic_block and not traffic_block.startswith("\n"):
            traffic_block = f"\n{traffic_block}"

    return f"{title} ({vol_display}){traffic_block}"


def wg_build_config_view_keyboard(
    order_id: Any,
    lang: str = "fa",
    *,
    is_test: bool = False,
    show_qr_button: bool = True,
    show_back_configs: bool = True,
) -> InlineKeyboardMarkup:
    """Build Sanaei-aligned WireGuard service keyboard (red WG button, daily usage, rotate, guides)."""
    rows: List[List[InlineKeyboardButton]] = []
    if not is_test:
        rows.append(
            [
                InlineKeyboardButton(
                    text=_wt("🔄 تمدید همین سرویس", "🔄 Extend Service", lang),
                    callback_data=f"extend_service_{order_id}",
                    style="success",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text=_wt("🔴 کانفیگ WireGuard", "🔴 WireGuard Config", lang),
                callback_data=f"wireguard_config_{order_id}",
                style="danger",
            ),
            InlineKeyboardButton(
                text=_wt("📊 آمار مصرف روزانه", "📊 Daily Usage", lang),
                callback_data=f"daily_usage_{order_id}_0",
                style="primary",
            ),
        ]
    )

    if not is_test:
        rows.append(
            [
                InlineKeyboardButton(
                    text=_wt("🔑 تغییر کلید و آی‌پی", "🔑 Rotate Key & IP", lang),
                    callback_data=f"change_link_{order_id}_0",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text=_wt("📱 اندروید", "📱 Android", lang),
                callback_data=f"platform_android_{order_id}_0",
            ),
            InlineKeyboardButton(
                text=_wt("🍏 آیفون", "🍏 iPhone", lang),
                callback_data=f"platform_ios_{order_id}_0",
            ),
            InlineKeyboardButton(
                text=_wt("💻 ویندوز", "💻 Windows", lang),
                callback_data=f"platform_windows_{order_id}_0",
            ),
        ]
    )

    bottom_row: List[InlineKeyboardButton] = []
    if show_back_configs:
        bottom_row.append(
            InlineKeyboardButton(
                text=_wt("🔙 کانفیگ‌های من", "🔙 My Configs", lang),
                callback_data="my_configs",
            )
        )
    bottom_row.append(
        InlineKeyboardButton(
            text=_wt("🏠 منوی اصلی", "🏠 Main Menu", lang),
            callback_data="back_to_main",
            style="primary",
        )
    )
    rows.append(bottom_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def wg_deliver_config(
    bot,
    user_id: int,
    order_id: Any,
    *,
    lang: str = "fa",
    premium_emoji_fn: Optional[Callable[[str, str], str]] = None,
) -> bool:
    """
    Deliver a WireGuard-panel service cleanly:
    1. Send ONLY the WireGuard QR card photo (no extra caption).
    2. Send ONLY the `.conf` file (clean short name, no extra caption).
    3. Send the clean Sanaei-style service summary & action keyboard.
    """
    order = orders.get(str(order_id))
    if not isinstance(order, dict):
        return False

    conf_text, models = await asyncio.gather(
        wg_ensure_conf_text(order_id, order=order, force_refresh=True),
        wg_fetch_order_models(order),
    )
    if not conf_text:
        return False

    client_info, traffic_data, _ = models
    is_test = bool(
        order.get("type") == "test"
        or order.get("is_test")
        or str(order.get("email") or "").startswith("test_")
    )
    caption = wg_build_specs_caption(
        order_id,
        order,
        client_info,
        traffic_data,
        lang=lang,
        premium_emoji_fn=premium_emoji_fn,
    )
    keyboard = wg_build_config_view_keyboard(
        order_id, lang=lang, is_test=is_test
    )

    # 1. Clean QR Card photo only
    try:
        qr_photo = await asyncio.to_thread(
            generate_wireguard_qr_code,
            conf_text,
            int(order_id) if str(order_id).isdigit() else 0,
            {"lang": lang, "order_id": order_id},
        )
        await bot.send_photo(user_id, photo=qr_photo)
    except Exception as exc:
        logger.warning("Failed sending WireGuard QR card on delivery #%s: %s", order_id, exc)

    # 2. Clean `.conf` document only
    doc_file = BufferedInputFile(
        conf_text.encode("utf-8"),
        filename=wg_build_conf_filename(order_id, order),
    )
    try:
        await bot.send_document(user_id, document=doc_file)
    except Exception as exc:
        logger.warning("Failed sending WireGuard .conf on delivery #%s: %s", order_id, exc)

    # 3. Clean Sanaei-style summary card + action keyboard
    await bot.send_message(
        user_id,
        caption,
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )
    return True


def wg_get_platform_guide_content(
    order_id: Any, platform: str, lang: str = "fa"
) -> Tuple[str, InlineKeyboardMarkup]:
    """Return official WireGuard app guide text and keyboard for Android / iOS / Windows."""
    if platform == "android":
        app_url = "https://play.google.com/store/apps/details?id=com.wireguard.android"
        if lang == "en":
            text = (
                "📱 <b>WireGuard Setup Guide for Android</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "1️⃣ Install the official <b>WireGuard</b> app from Google Play.\n"
                "2️⃣ Open WireGuard and tap the <b>+</b> button at bottom right.\n"
                "3️⃣ Choose <b>Scan from QR code</b> (for the QR card image) or <b>Import from file or archive</b> and select your <code>.conf</code> file.\n"
                "4️⃣ Toggle the switch ON and approve the VPN permission.\n\n"
                f"🔗 <b>Official App:</b> {app_url}"
            )
            dl_label = "📥 Download WireGuard (Google Play)"
        else:
            text = (
                "📱 <b>راهنمای اتصال وایرگارد در اندروید</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "1️⃣ اپلیکیشن رسمی <b>WireGuard</b> را از گوگل‌پلی نصب کنید.\n"
                "2️⃣ برنامه را باز کرده و روی دکمه <b>+</b> (پایین صفحه) بزنید.\n"
                "3️⃣ یکی از دو روش زیر را انتخاب کنید:\n"
                "   • <b>Scan from QR code:</b> اسکن کارت QR ارسالی ربات\n"
                "   • <b>Import from file or archive:</b> انتخاب فایل <code>.conf</code> ذخیره‌شده\n"
                "4️⃣ کلید اتصال را روشن کنید و مجوز VPN را تایید نمایید.\n\n"
                f"🔗 <b>لینک دانلود رسمی:</b> {app_url}"
            )
            dl_label = "📥 دانلود WireGuard از گوگل‌پلی"
    elif platform == "ios":
        app_url = "https://apps.apple.com/us/app/wireguard/id1441195209"
        if lang == "en":
            text = (
                "🍏 <b>WireGuard Setup Guide for iPhone / iPad</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "1️⃣ Install the official <b>WireGuard</b> app from the App Store.\n"
                "2️⃣ Either save the <code>.conf</code> file → Share → Open in <b>WireGuard</b>,\n"
                "   OR open WireGuard → tap <b>+</b> → <b>Create from QR code</b> and scan the QR card.\n"
                "3️⃣ Allow adding VPN configurations (Face ID / Passcode) and turn the tunnel ON.\n\n"
                f"🔗 <b>Official App:</b> {app_url}"
            )
            dl_label = "📥 Download WireGuard (App Store)"
        else:
            text = (
                "🍏 <b>راهنمای اتصال وایرگارد در آیفون (iOS)</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "1️⃣ اپلیکیشن رسمی <b>WireGuard</b> را از اپ‌استور نصب کنید.\n"
                "2️⃣ یکی از دو روش زیر را انجام دهید:\n"
                "   • روی فایل <code>.conf</code> در تلگرام بزنید، گزینه <b>Share</b> را زده و برنامه <b>WireGuard</b> را انتخاب کنید.\n"
                "   • یا در برنامه روی <b>+</b> بزنید و <b>Create from QR code</b> را انتخاب و کارت QR را اسکن کنید.\n"
                "3️⃣ در پیام سیستم گزینه <b>Allow</b> را بزنید (رمز گوشی/Face ID) و کلید را روشن کنید.\n\n"
                f"🔗 <b>لینک دانلود رسمی:</b> {app_url}"
            )
            dl_label = "📥 دانلود WireGuard از اپ‌استور"
    else:
        app_url = "https://www.wireguard.com/install/"
        if lang == "en":
            text = (
                "💻 <b>WireGuard Setup Guide for Windows</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "1️⃣ Download and install <b>WireGuard for Windows</b> from the official website.\n"
                "2️⃣ Save the <code>.conf</code> file received from this bot to your PC.\n"
                "3️⃣ Open WireGuard → click <b>Import tunnel(s) from file</b> (or Ctrl+O) and select the <code>.conf</code> file.\n"
                "4️⃣ Click <b>Activate</b> to connect immediately.\n\n"
                f"🔗 <b>Official Download:</b> {app_url}"
            )
            dl_label = "📥 Download WireGuard for Windows"
        else:
            text = (
                "💻 <b>راهنمای اتصال وایرگارد در ویندوز</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "1️⃣ نرم‌افزار رسمی <b>WireGuard for Windows</b> را از سایت رسمی دانلود و نصب کنید.\n"
                "2️⃣ فایل <code>.conf</code> ارسال‌شده توسط ربات را در سیستم ذخیره کنید.\n"
                "3️⃣ برنامه WireGuard را باز کرده، روی <b>Import tunnel(s) from file</b> بزنید و فایل <code>.conf</code> را انتخاب کنید.\n"
                "4️⃣ روی دکمه <b>Activate</b> کلیک کنید تا اتصال برقرار شود.\n\n"
                f"🔗 <b>لینک دانلود رسمی:</b> {app_url}"
            )
            dl_label = "📥 دانلود WireGuard برای ویندوز"

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=dl_label, url=app_url, style="success")],
            [
                InlineKeyboardButton(
                    text=_wt("🔴 کانفیگ WireGuard", "🔴 WireGuard Config", lang),
                    callback_data=f"wireguard_config_{order_id}",
                    style="danger",
                ),
                InlineKeyboardButton(
                    text=_wt("📥 دریافت فایل WireGuard", "📥 Download WireGuard File", lang),
                    callback_data=f"wireguard_file_{order_id}",
                    style="primary",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=_wt("🔙 بازگشت به کانفیگ", "🔙 Back to Config", lang),
                    callback_data=f"platform_back_{order_id}_0",
                ),
                InlineKeyboardButton(
                    text=_wt("🏠 منوی اصلی", "🏠 Main Menu", lang),
                    callback_data="back_to_main",
                    style="primary",
                ),
            ],
        ]
    )
    return text, kb


def wg_build_config_text_keyboard(
    order_id: Any, conf_text: str, lang: str = "fa"
) -> InlineKeyboardMarkup:
    """Keyboard shown when viewing raw `.conf` text (supports 1-tap copy & `.conf` file)."""
    rows: List[List[InlineKeyboardButton]] = []
    if len(conf_text or "") <= 256:
        rows.append(
            [
                InlineKeyboardButton(
                    text=_wt("📋 کپی متن کانفیگ", "📋 Copy Config Text", lang),
                    copy_text=CopyTextButton(text=conf_text),
                    style="primary",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text=_wt("📁 دریافت فایل .conf", "📁 Download .conf File", lang),
                callback_data=f"wireguard_file_{order_id}",
                style="primary",
            ),
            InlineKeyboardButton(
                text=_wt("📱 کارت QR وایرگارد", "📱 QR Card", lang),
                callback_data=f"sub_qr_{order_id}",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=_wt("🔙 بازگشت", "🔙 Back", lang),
                callback_data=f"view_config_{order_id}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def wg_send_conf_document(
    bot,
    chat_id: int,
    order_id: Any,
    order: dict,
    lang: str = "fa",
    *,
    include_specs: bool = False,
) -> Any:
    """Send ONLY the clean `.conf` file for a WG-panel order (fresh from panel)."""
    conf_text = await wg_ensure_conf_text(order_id, order=order, force_refresh=True)
    if not conf_text or not bot:
        return None

    doc_file = BufferedInputFile(
        conf_text.encode("utf-8"),
        filename=wg_build_conf_filename(order_id, order),
    )
    return await bot.send_document(
        chat_id,
        document=doc_file,
        caption=None,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=_wt("🔙 بازگشت به کانفیگ", "🔙 Back to Config", lang),
                        callback_data=f"view_config_{order_id}",
                        style="primary",
                    ),
                    InlineKeyboardButton(
                        text=_wt("🏠 منوی اصلی", "🏠 Main Menu", lang),
                        callback_data="back_to_main",
                        style="danger",
                    ),
                ]
            ]
        ),
    )


async def wg_send_qr_card(
    bot,
    chat_id: int,
    order_id: Any,
    order: dict,
    lang: str = "fa",
) -> bool:
    """Send ONLY the clean WireGuard QR Card photo (`wireguard_card_generator`) for a WG-panel order."""
    conf_text = await wg_ensure_conf_text(order_id, order=order, force_refresh=True)
    if not conf_text or not bot:
        return False

    qr_photo = await asyncio.to_thread(
        generate_wireguard_qr_code,
        conf_text,
        int(order_id) if str(order_id).isdigit() else 0,
        {"lang": lang, "order_id": order_id},
    )
    await bot.send_photo(
        chat_id,
        photo=qr_photo,
        caption=None,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=_wt("📥 دریافت فایل WireGuard", "📥 Download WireGuard File", lang),
                        callback_data=f"wireguard_file_{order_id}",
                        style="success",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=_wt("🔙 بازگشت به کانفیگ", "🔙 Back to Config", lang),
                        callback_data=f"view_config_{order_id}",
                        style="primary",
                    ),
                    InlineKeyboardButton(
                        text=_wt("🏠 منوی اصلی", "🏠 Main Menu", lang),
                        callback_data="back_to_main",
                        style="danger",
                    ),
                ],
            ]
        ),
    )
    return True


async def wg_fetch_my_configs_entry(
    order: dict,
    lang: str = "fa",
    *,
    is_test: bool = False,
    format_time_left_fn: Optional[Callable[[datetime], str]] = None,
) -> dict:
    """
    Fetch live status, used percentage, and remaining time for a WG order inside
    `my_configs`, returning the exact same entry schema used by Sanaei configs.
    """
    peer_name = get_order_wg_peer_name(order)
    status = order.get("status", "approved")
    is_active = (status == "approved")

    used_percent = None
    time_left_text = None
    panel_unlimited_time = False
    volume_gb = order.get("volume", 0) or 0
    panel_is_active = None
    is_unlimited = (volume_gb == 0)

    if peer_name and wg_is_enabled() and is_active:
        client_info, traffic_data, state = await wg_fetch_order_models(order)
        if state == "ok" and client_info:
            panel_is_active = client_info.get("enable", True)
            total_bytes = client_info.get("totalGB", 0)
            total_gb = total_bytes / (1024 ** 3) if total_bytes else 0
            if total_gb > 0:
                volume_gb = total_gb
                is_unlimited = False

            if not is_unlimited and total_gb > 0 and traffic_data:
                used_gb = (traffic_data.get("total", 0) or 0) / (1024 ** 3)
                used_percent = min(100, max(0, int((used_gb / total_gb) * 100)))

            expiry = client_info.get("expiryTime", 0)
            if expiry > 0:
                try:
                    expire_dt = datetime.fromtimestamp(expiry / 1000)
                    if format_time_left_fn:
                        time_left_text = format_time_left_fn(expire_dt)
                    else:
                        rem_secs = max(0, int((expire_dt - datetime.now()).total_seconds()))
                        rem_days = rem_secs // 86400
                        rem_hrs = (rem_secs % 86400) // 3600
                        time_left_text = _wt(f"{rem_days} روز", f"{rem_days}d", lang) if rem_days > 0 else _wt(f"{rem_hrs} ساعت", f"{rem_hrs}h", lang)
                except Exception:
                    pass
            elif expiry < 0:
                abs_days = max(1, int(round(abs(expiry) / 86400000)))
                time_left_text = _wt(f"{abs_days}ر (اتصال اول)", f"{abs_days}d (1st conn)", lang)
            else:
                panel_unlimited_time = True

    if time_left_text is None and not panel_unlimited_time and order.get("days"):
        d = order["days"]
        time_left_text = f"{d} روز" if lang == "fa" else f"{d}d"

    return {
        "order": order,
        "is_test": is_test,
        "is_active": is_active and (panel_is_active is not False),
        "used_percent": used_percent,
        "time_left_text": time_left_text,
        "volume_gb": volume_gb,
        "is_unlimited": is_unlimited,
    }


def wg_format_all_configs_item(
    index: int,
    order: dict,
    client_info: Optional[dict],
    traffic_data: Optional[dict],
    lang: str = "fa",
    premium_emoji_fn: Optional[Callable[[str, str], str]] = None,
) -> str:
    """Render one WireGuard order card in `show_all_my_configs` without any subscription URL."""
    emoji = premium_emoji_fn or (lambda _k, fb="": fb)
    order_id = order.get("order_id")
    vol = order.get("volume", 0)
    days = order.get("days", 30)
    cat_name = order.get("category_name") or _wt("وایرگارد", "WireGuard", lang)
    peer_name = get_order_wg_peer_name(order) or "-"
    cfg_file = get_order_wg_config_file(order)
    peer_ip = (client_info or {}).get("wg_peer_ip") or order.get("wg_peer_ip") or "-"

    traffic_str = format_traffic_info(client_info, traffic_data, lang=lang) if client_info else ""
    if lang == "en":
        header = (
            f"<b>{index}. Service #{order_id} 🔒 WireGuard</b> ({html.escape(str(cat_name))})\n"
            f"{emoji('package', '📦')} {vol} GB • {days} days | IP: <code>{html.escape(str(peer_ip))}</code> ({html.escape(cfg_file)})\n"
            f"👤 Peer: <code>{html.escape(peer_name)}</code>\n"
        )
        note = "📁 <i>Open this service from My Configs to download its .conf file or QR card.</i>\n"
    else:
        header = (
            f"<b>{index}. سرویس #{order_id} 🔒 وایرگارد</b> ({html.escape(str(cat_name))})\n"
            f"{emoji('package', '📦')} {vol} گیگ • {days} روز | IP: <code>{html.escape(str(peer_ip))}</code> (<code>{html.escape(cfg_file)}</code>)\n"
            f"👤 کلاینت: <code>{html.escape(peer_name)}</code>\n"
        )
        note = "📁 <i>برای دریافت فایل <code>.conf</code> و کارت QR، از لیست «کانفیگ‌های من» وارد این سرویس شوید.</i>\n"

    return header + (f"{traffic_str}\n" if traffic_str else "") + note + "───────────────\n\n"
