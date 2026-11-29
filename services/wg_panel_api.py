"""
Isolated async HTTP API client for Azumi67/Wireguard-panel.

This module owns its own aiohttp ClientSession, concurrency semaphore,
and data-conversion helpers so it never shares mutable state or failure
modes with `services/panel_api.py` (3X-UI / Sanaei).
"""

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import aiohttp

import config as app_config

logger = logging.getLogger(__name__)

# Isolated session & concurrency state (completely separate from panel_api.py)
_wg_session: Optional[aiohttp.ClientSession] = None
_wg_session_lock: Optional[asyncio.Lock] = None
_WG_SEMAPHORE = asyncio.Semaphore(4)

_VALID_PEER_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_VALID_CONFIG_RE = re.compile(r"^[a-zA-Z0-9_-]+(\.conf)?$")
_LIMIT_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(MiB|GiB|MB|GB|B|KiB|KB)?\s*$", re.IGNORECASE)


def wg_is_enabled() -> bool:
    """Return True when the secondary WireGuard panel is enabled and configured."""
    return bool(app_config.is_wg_panel_enabled())


def _get_base_url() -> str:
    return str(getattr(app_config, "WG_PANEL_URL", "") or "").strip().rstrip("/")


def _get_headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    token = str(getattr(app_config, "WG_PANEL_API_KEY", "") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def wg_normalize_config_file(config_file: Optional[str] = None) -> str:
    """Normalize WireGuard interface config filename (e.g., 'wg0' -> 'wg0.conf')."""
    raw = str(config_file or getattr(app_config, "WG_PANEL_CONFIG_FILE", "") or "wg0.conf").strip()
    if not raw:
        raw = "wg0.conf"
    if not _VALID_CONFIG_RE.match(raw):
        sanitized = re.sub(r"[^a-zA-Z0-9_.-]+", "_", raw)
        raw = sanitized or "wg0.conf"
    if not raw.endswith(".conf"):
        raw = f"{raw}.conf"
    return raw


def wg_sanitize_peer_name(name: str, fallback_prefix: str = "peer") -> str:
    """Ensure peerName matches ^[a-zA-Z0-9_-]+$ required by Azumi67 WireGuard Panel."""
    raw = str(name or "").strip()
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw).strip("_")
    if not cleaned:
        cleaned = f"{fallback_prefix}_{int(time.time())}"
    if len(cleaned) > 64:
        cleaned = cleaned[:64].rstrip("_")
    if not _VALID_PEER_RE.match(cleaned):
        cleaned = f"{fallback_prefix}_{int(time.time())}"
    return cleaned


def wg_format_data_limit(volume_value: float, is_mb: bool = False) -> str:
    """
    Convert package/test volume into Azumi67 API dataLimit string (`<1..1024>(MiB|GiB)`).

    Note: Azumi67 schema strictly requires an integer 1..1024 followed by `MiB` or `GiB`
    and rejects `0`.
    """
    try:
        val = float(volume_value)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid WireGuard volume value: {volume_value}")

    if val <= 0:
        raise ValueError("Azumi67 WireGuard Panel does not allow 0 (unlimited) volume; volume must be > 0.")

    if is_mb:
        if val >= 1024:
            gib = int(round(val / 1024.0))
            gib = max(1, min(1024, gib))
            return f"{gib}GiB"
        mib = max(1, min(1024, int(round(val))))
        return f"{mib}MiB"

    # Standard package volume is in GB
    if val < 1.0:
        mib = max(1, min(1024, int(round(val * 1024.0))))
        return f"{mib}MiB"

    gib = max(1, min(1024, int(round(val))))
    return f"{gib}GiB"


def wg_parse_limit_to_bytes(limit_str: Any) -> int:
    """Parse panel limit value (e.g. '10GiB', '500MiB', int bytes) into integer bytes."""
    if limit_str is None:
        return 0
    if isinstance(limit_str, (int, float)):
        return max(0, int(limit_str))
    s = str(limit_str).strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    m = _LIMIT_RE.match(s)
    if not m:
        return 0
    num = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if unit in ("gib", "gb"):
        return int(round(num * 1024 * 1024 * 1024))
    if unit in ("mib", "mb"):
        return int(round(num * 1024 * 1024))
    if unit in ("kib", "kb"):
        return int(round(num * 1024))
    return int(round(num))


def wg_bytes_to_data_limit(total_bytes: int) -> str:
    """Format an exact byte count into nearest valid `<1..1024>(MiB|GiB)` limit string."""
    total_bytes = max(1024 * 1024, int(total_bytes))
    gib_float = total_bytes / (1024.0 * 1024.0 * 1024.0)
    if gib_float >= 1.0:
        gib = max(1, min(1024, int(round(gib_float))))
        return f"{gib}GiB"
    mib = max(1, min(1024, int(round(total_bytes / (1024.0 * 1024.0)))))
    return f"{mib}MiB"


def wg_minutes_to_expiry_fields(total_minutes: int) -> Dict[str, int]:
    """Convert total positive minutes into exact Azumi67 expiry* integer fields."""
    mins = max(1, int(total_minutes))
    days = mins // 1440
    rem = mins % 1440
    hours = rem // 60
    minutes = rem % 60
    return {
        "expiryMonths": 0,
        "expiryDays": int(days),
        "expiryHours": int(hours),
        "expiryMinutes": int(minutes),
    }


def wg_days_to_expiry_fields(days: int) -> Dict[str, int]:
    """Convert positive days into Azumi67 expiry* integer fields."""
    d = max(1, int(days))
    return {
        "expiryMonths": 0,
        "expiryDays": d,
        "expiryHours": 0,
        "expiryMinutes": 0,
    }


async def _ensure_wg_session() -> aiohttp.ClientSession:
    """Create or return the dedicated aiohttp ClientSession for WG Panel."""
    global _wg_session, _wg_session_lock
    if _wg_session is not None and not _wg_session.closed:
        return _wg_session

    if _wg_session_lock is None:
        _wg_session_lock = asyncio.Lock()

    async with _wg_session_lock:
        if _wg_session is not None and not _wg_session.closed:
            return _wg_session
        connector = aiohttp.TCPConnector(ssl=False, limit=16, limit_per_host=8)
        timeout = aiohttp.ClientTimeout(total=20, connect=8)
        _wg_session = aiohttp.ClientSession(connector=connector, timeout=timeout)
        return _wg_session


async def wg_close_session() -> None:
    """Close the dedicated WG Panel ClientSession cleanly."""
    global _wg_session
    if _wg_session is not None and not _wg_session.closed:
        try:
            await _wg_session.close()
        except Exception:
            pass
    _wg_session = None


async def _wg_request(
    method: str,
    path: str,
    *,
    json_data: Optional[dict] = None,
    params: Optional[dict] = None,
    expect_text: bool = False,
    timeout_total: float = 20.0,
) -> Tuple[int, Any, Optional[str]]:
    """
    Execute an HTTP request against the configured WireGuard Panel.

    Returns `(http_status, parsed_body_or_text, error_message)`.
    When panel is disabled or unreachable, `http_status` is `0`.
    """
    if not wg_is_enabled():
        return 0, None, "WireGuard panel is disabled or WG_PANEL_URL is not configured."

    base_url = _get_base_url()
    if not base_url:
        return 0, None, "WG_PANEL_URL is empty."

    clean_path = path if path.startswith("/") else f"/{path}"
    url = f"{base_url}{clean_path}"
    if params:
        clean_params = {k: v for k, v in params.items() if v is not None}
        if clean_params:
            url = f"{url}?{urlencode(clean_params)}"

    headers = _get_headers()
    if expect_text:
        headers["Accept"] = "text/plain, application/json, */*"

    async with _WG_SEMAPHORE:
        try:
            session = await _ensure_wg_session()
            req_timeout = aiohttp.ClientTimeout(total=timeout_total, connect=8)
            async with session.request(
                method.upper(),
                url,
                json=json_data,
                headers=headers,
                timeout=req_timeout,
            ) as resp:
                status = resp.status
                raw_text = await resp.text(encoding="utf-8", errors="replace")

                if expect_text and 200 <= status < 300:
                    return status, raw_text, None

                parsed: Any = None
                if raw_text:
                    try:
                        parsed = await resp.json(content_type=None)
                    except Exception:
                        parsed = raw_text

                if 200 <= status < 300:
                    return status, parsed, None

                err_msg = None
                if isinstance(parsed, dict):
                    err_msg = parsed.get("error") or parsed.get("message") or str(parsed)
                elif raw_text:
                    err_msg = raw_text[:300]
                else:
                    err_msg = f"HTTP {status}"
                return status, parsed, str(err_msg)
        except asyncio.TimeoutError:
            return 0, None, "WireGuard panel request timed out"
        except aiohttp.ClientError as exc:
            return 0, None, f"WireGuard panel connection error: {exc}"
        except Exception as exc:
            logger.error("Unexpected WG panel request error on %s %s: %s", method, path, exc, exc_info=True)
            return 0, None, f"Unexpected WG panel error: {exc}"


async def wg_health() -> Tuple[bool, Optional[dict], Optional[str]]:
    """Check WG panel `/api/health` endpoint."""
    status, data, err = await _wg_request("GET", "/api/health", timeout_total=8.0)
    if 200 <= status < 300 and isinstance(data, dict):
        return True, data, None
    return False, data if isinstance(data, dict) else None, err or f"HTTP {status}"


async def wg_get_configs() -> List[str]:
    """Fetch list of `.conf` WireGuard interfaces from `/api/configs`."""
    status, data, err = await _wg_request("GET", "/api/configs", timeout_total=10.0)
    if 200 <= status < 300 and isinstance(data, dict):
        cfgs = data.get("configs")
        if isinstance(cfgs, list):
            return [str(c).strip() for c in cfgs if str(c).strip()]
    if err:
        logger.warning("wg_get_configs failed: %s", err)
    return []


async def wg_get_config_details(config_file: Optional[str] = None) -> Optional[dict]:
    """Fetch interface settings via `/api/config-details`."""
    cfg = wg_normalize_config_file(config_file)
    status, data, err = await _wg_request(
        "GET", "/api/config-details", params={"config": cfg}, timeout_total=10.0
    )
    if 200 <= status < 300 and isinstance(data, dict):
        return data
    if err:
        logger.debug("wg_get_config_details(%s) failed: %s", cfg, err)
    return None


async def wg_get_available_ips(config_file: Optional[str] = None) -> List[str]:
    """Fetch available peer IP addresses via `/api/available-ips`."""
    cfg = wg_normalize_config_file(config_file)
    status, data, err = await _wg_request(
        "GET", "/api/available-ips", params={"config": cfg}, timeout_total=10.0
    )
    if 200 <= status < 300 and isinstance(data, dict):
        ips = data.get("availableIps")
        if isinstance(ips, list):
            return [str(ip).strip() for ip in ips if str(ip).strip()]
    if err:
        logger.warning("wg_get_available_ips(%s) failed: %s", cfg, err)
    return []


async def wg_get_all_peers(
    config_file: Optional[str] = None, fetch_all: bool = True
) -> Optional[List[dict]]:
    """
    Fetch peers list from `/api/peers`.

    Returns `None` if request failed/panel unreachable (callers MUST NOT treat `None`
    as empty peer list), or `list` of peer dicts when successful.
    """
    cfg = wg_normalize_config_file(config_file)
    params = {"config": cfg, "fetch_all": "true" if fetch_all else "false"}
    status, data, err = await _wg_request("GET", "/api/peers", params=params, timeout_total=20.0)
    if 200 <= status < 300 and isinstance(data, dict) and isinstance(data.get("peers"), list):
        return data["peers"]
    logger.warning("wg_get_all_peers(%s) failed (status=%s): %s", cfg, status, err)
    return None


async def wg_get_peer_info_status(
    peer_name: str, config_file: Optional[str] = None
) -> Tuple[str, Optional[dict], Optional[str]]:
    """
    Fetch single peer info from `/api/get-peer-info`.

    Returns `(state, peer_info_dict, error_message)` where `state` is one of:
    - `"ok"`: peer exists and returned valid `peerInfo` dict
    - `"not_found"`: HTTP 404 from panel (peer was deleted or does not exist)
    - `"error"`: network/auth/disabled/5xx failure (state unknown)
    """
    if not peer_name:
        return "not_found", None, "Empty peer_name"
    cfg = wg_normalize_config_file(config_file)
    status, data, err = await _wg_request(
        "GET",
        "/api/get-peer-info",
        params={"peerName": peer_name, "configFile": cfg},
        timeout_total=12.0,
    )
    if 200 <= status < 300 and isinstance(data, dict) and isinstance(data.get("peerInfo"), dict):
        return "ok", data["peerInfo"], None
    if status == 404:
        return "not_found", None, err or "Peer not found"
    return "error", None, err or f"HTTP {status}"


async def wg_get_peer_info(peer_name: str, config_file: Optional[str] = None) -> Optional[dict]:
    """Convenience wrapper returning peerInfo dict or None."""
    state, info, _ = await wg_get_peer_info_status(peer_name, config_file)
    return info if state == "ok" else None


async def wg_download_peer_config(
    peer_name: str, config_file: Optional[str] = None
) -> Optional[str]:
    """Download raw WireGuard `.conf` content via `/api/download-peer-config`."""
    if not peer_name:
        return None
    cfg = wg_normalize_config_file(config_file)
    status, text_data, err = await _wg_request(
        "GET",
        "/api/download-peer-config",
        params={"peerName": peer_name, "config": cfg},
        expect_text=True,
        timeout_total=12.0,
    )
    if 200 <= status < 300 and isinstance(text_data, str) and "[Interface]" in text_data:
        return text_data.strip()
    if err:
        logger.warning("wg_download_peer_config(%s, %s) failed: %s", peer_name, cfg, err)
    return None


async def wg_get_peer_link(
    peer_name: str, config_file: Optional[str] = None
) -> Optional[str]:
    """Fetch peer short link via `/api/peer-link` if available."""
    if not peer_name:
        return None
    cfg = wg_normalize_config_file(config_file)
    status, data, _ = await _wg_request(
        "GET",
        "/api/peer-link",
        params={"peerName": peer_name, "configFile": cfg},
        timeout_total=8.0,
    )
    if 200 <= status < 300 and isinstance(data, dict):
        link = data.get("short_link") or data.get("link") or data.get("url")
        if link:
            return str(link).strip()
    return None


async def wg_create_peer(
    peer_name: str,
    data_limit: str,
    *,
    expiry_months: int = 0,
    expiry_days: int = 30,
    expiry_hours: int = 0,
    expiry_minutes: int = 0,
    config_file: Optional[str] = None,
    peer_ip: Optional[str] = None,
    dns: Optional[str] = None,
    mtu: Optional[int] = None,
    persistent_keepalive: Optional[int] = None,
    allowed_ips: Optional[str] = None,
    first_usage: Optional[bool] = None,
    bulk_count: int = 1,
) -> Tuple[bool, Optional[dict], Optional[str]]:
    """
    Create a WireGuard peer on Azumi67 WireGuard Panel (`/api/create-peer`).

    Automatically picks an IP from `/api/available-ips` when `peer_ip` is omitted
    and retries up to 5 candidate IPs if a race condition causes `already in use`.
    """
    cfg = wg_normalize_config_file(config_file)
    clean_name = wg_sanitize_peer_name(peer_name)

    total_mins = (
        max(0, int(expiry_months)) * 30 * 1440
        + max(0, int(expiry_days)) * 1440
        + max(0, int(expiry_hours)) * 60
        + max(0, int(expiry_minutes))
    )
    if total_mins <= 0:
        expiry_days = 1
        expiry_hours = 0
        expiry_minutes = 0
        expiry_months = 0

    dns_val = str(dns if dns is not None else (getattr(app_config, "WG_PANEL_DNS", "1.1.1.1, 8.8.8.8") or "1.1.1.1, 8.8.8.8")).strip()
    mtu_val = int(mtu if mtu is not None else (getattr(app_config, "WG_PANEL_MTU", 1280) or 1280))
    keepalive_val = int(
        persistent_keepalive
        if persistent_keepalive is not None
        else (getattr(app_config, "WG_PANEL_KEEPALIVE", 25) or 25)
    )
    allowed_ips_val = str(
        allowed_ips
        if allowed_ips is not None
        else (getattr(app_config, "WG_PANEL_ALLOWED_IPS", "0.0.0.0/0, ::/0") or "0.0.0.0/0, ::/0")
    ).strip()
    first_usage_val = bool(
        first_usage
        if first_usage is not None
        else getattr(app_config, "WG_PANEL_FIRST_USAGE", False)
    )

    candidate_ips: List[str]
    if peer_ip:
        candidate_ips = [str(peer_ip).strip()]
    else:
        avail = await wg_get_available_ips(cfg)
        if not avail:
            return False, None, f"No available WireGuard IPs left on interface {cfg}"
        candidate_ips = avail[:5]

    last_err = None
    for idx, ip_choice in enumerate(candidate_ips):
        payload = {
            "peerName": clean_name,
            "peerIp": ip_choice,
            "dataLimit": str(data_limit).strip(),
            "configFile": cfg,
            "dns": dns_val,
            "expiryMonths": int(expiry_months),
            "expiryDays": int(expiry_days),
            "expiryHours": int(expiry_hours),
            "expiryMinutes": int(expiry_minutes),
            "firstUsage": first_usage_val,
            "persistentKeepalive": keepalive_val,
            "mtu": mtu_val,
            "allowedIps": allowed_ips_val,
            "bulkCount": max(1, int(bulk_count)),
        }
        status, resp_data, err = await _wg_request(
            "POST", "/api/create-peer", json_data=payload, timeout_total=20.0
        )
        if 200 <= status < 300:
            short_link = None
            if isinstance(resp_data, dict):
                short_link = resp_data.get("short_link")
            return (
                True,
                {
                    "peer_name": (resp_data.get("peer_name") if isinstance(resp_data, dict) else None) or clean_name,
                    "peer_ip": ip_choice,
                    "config_file": cfg,
                    "short_link": short_link,
                    "data_limit": payload["dataLimit"],
                    "raw": resp_data,
                },
                None,
            )

        last_err = err or f"HTTP {status}"
        err_lower = str(last_err).lower()
        if status == 400 and ("in use" in err_lower or "already" in err_lower or "ip" in err_lower) and idx + 1 < len(candidate_ips):
            logger.warning("WG IP %s already in use on %s, retrying next candidate IP...", ip_choice, cfg)
            continue
        break

    return False, None, last_err or "Failed to create WireGuard peer"


async def wg_edit_peer(
    peer_name: str,
    *,
    config_file: Optional[str] = None,
    data_limit: Optional[str] = None,
    dns: Optional[str] = None,
    expiry_months: Optional[int] = None,
    expiry_days: Optional[int] = None,
    expiry_hours: Optional[int] = None,
    expiry_minutes: Optional[int] = None,
) -> Tuple[bool, Optional[dict], Optional[str]]:
    """
    Update peer via `/api/edit-peer`.

    Strictly sends only `edit_peer_schema`-allowed fields (`additionalProperties: False`).
    """
    cfg = wg_normalize_config_file(config_file)
    payload: Dict[str, Any] = {
        "peerName": peer_name,
        "configFile": cfg,
    }
    if data_limit is not None:
        payload["dataLimit"] = str(data_limit).strip()
    if dns is not None:
        payload["dns"] = str(dns).strip()
    if expiry_months is not None:
        payload["expiryMonths"] = int(expiry_months)
    if expiry_days is not None:
        payload["expiryDays"] = int(expiry_days)
    if expiry_hours is not None:
        payload["expiryHours"] = int(expiry_hours)
    if expiry_minutes is not None:
        payload["expiryMinutes"] = int(expiry_minutes)

    status, data, err = await _wg_request("POST", "/api/edit-peer", json_data=payload, timeout_total=20.0)
    if 200 <= status < 300:
        return True, data if isinstance(data, dict) else {}, None
    return False, None, err or f"HTTP {status}"


async def wg_unblock_peer(peer_name: str, config_file: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """Unblock a peer cleanly without resetting traffic or expiry (`/api/unblock-peer`)."""
    cfg = wg_normalize_config_file(config_file)
    status, _, err = await _wg_request(
        "POST",
        "/api/unblock-peer",
        json_data={"peerName": peer_name, "config": cfg},
        timeout_total=15.0,
    )
    if 200 <= status < 300:
        return True, None
    return False, err or f"HTTP {status}"


async def wg_block_peer(peer_name: str, config_file: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """Block a peer cleanly via `/api/block-peer`."""
    cfg = wg_normalize_config_file(config_file)
    status, _, err = await _wg_request(
        "POST",
        "/api/block-peer",
        json_data={"peerName": peer_name, "config": cfg},
        timeout_total=15.0,
    )
    if 200 <= status < 300:
        return True, None
    return False, err or f"HTTP {status}"


async def wg_reset_traffic(peer_name: str, config_file: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """Reset traffic counter for a peer (`/api/reset-traffic`)."""
    cfg = wg_normalize_config_file(config_file)
    status, _, err = await _wg_request(
        "POST",
        "/api/reset-traffic",
        json_data={"peerName": peer_name, "config": cfg},
        timeout_total=15.0,
    )
    if 200 <= status < 300:
        return True, None
    return False, err or f"HTTP {status}"


async def wg_reset_expiry(peer_name: str, config_file: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """Reset expiry timer for a peer (`/api/reset-expiry`)."""
    cfg = wg_normalize_config_file(config_file)
    status, _, err = await _wg_request(
        "POST",
        "/api/reset-expiry",
        json_data={"peerName": peer_name, "config": cfg},
        timeout_total=15.0,
    )
    if 200 <= status < 300:
        return True, None
    return False, err or f"HTTP {status}"


async def wg_delete_peer(peer_name: str, config_file: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """Delete a peer from WireGuard Panel (`/api/delete-peer`)."""
    if not peer_name:
        return False, "Empty peer_name"
    cfg = wg_normalize_config_file(config_file)
    status, _, err = await _wg_request(
        "POST",
        "/api/delete-peer",
        json_data={"peerName": peer_name, "configFile": cfg},
        timeout_total=15.0,
    )
    if 200 <= status < 300:
        return True, None
    if status == 404:
        return True, "not_found"
    return False, err or f"HTTP {status}"


async def wg_test_connection() -> Dict[str, Any]:
    """Diagnostic test for WG Panel health, latency, and available interfaces."""
    result: Dict[str, Any] = {
        "enabled": wg_is_enabled(),
        "url": _get_base_url(),
        "ping": None,
        "reachable": False,
        "configs": [],
        "error": None,
    }
    if not result["enabled"]:
        result["error"] = "WireGuard panel is disabled"
        return result

    start = time.monotonic()
    ok, _, err = await wg_health()
    elapsed_ms = int((time.monotonic() - start) * 1000)
    if ok:
        result["reachable"] = True
        result["ping"] = elapsed_ms
        result["configs"] = await wg_get_configs()
    else:
        result["error"] = err or "Health check failed"
    return result
