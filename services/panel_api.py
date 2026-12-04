"""
services/panel_api.py
---------------------
ماژول ارتباط با وب‌سرویس و پنل 3X-UI (سنایی / علیرضا / MHSanaei)
شامل توابع لاگین، دریافت توکن CSRF، استخراج و همگام‌سازی سابسکریپشن،
مدیریت کلاینت‌ها (ساخت، حذف، اطلاعات، لینک‌ها، تغییر و روتیشن هویت)،
مدیریت اینباندها (دریافت، فیلتر، اتصال و انفصال)، محاسبه ترافیک و تست وضعیت سرور پنل.
"""

import asyncio
import base64
import ipaddress
import json
import logging
import re
import secrets
import socket
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import quote, unquote, urlparse

import aiohttp
from aiohttp import ClientTimeout, CookieJar
from yarl import URL

from config import (
    SENAI_PANEL_ENABLED,
    SENAI_PANEL_PASSWORD,
    SENAI_PANEL_URL,
    SENAI_PANEL_USERNAME,
    SENAI_SUB_URL,
)
from core.state_stores import (
    CONFIG_LINKS_CACHE,
    USER_INBOUND_SELECTION,
)
from database import (
    DB_FILES,
    READY_PACKAGES,
    configs_pool,
    now_tehran_iso,
    orders,
    save_json,
    update_order,
)
from ping_utils import smart_ping

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════════════════
# تنظیمات، محدودیت‌ها و متغیرهای وضعیت (State)
# ═══════════════════════════════════════════════════════════════════════════

LOGIN_TIMEOUT = ClientTimeout(total=5, connect=3)
API_TIMEOUT = ClientTimeout(total=5, connect=3)

COOKIE_TTL = 3600  # 1 hour
CSRF_TTL = 3600    # 1 hour
INBOUND_CACHE_TTL = 300  # 5 minutes

LOGIN_LOCK = asyncio.Lock()
INBOUND_LOCK = asyncio.Lock()

HTTP_SESSION: Optional[aiohttp.ClientSession] = None
CONNECTOR: Optional[aiohttp.TCPConnector] = None

SENAI_COOKIE: Optional[str] = None
COOKIE_TIME: float = 0.0

SENAI_CSRF: Optional[str] = None
CSRF_TIME: float = 0.0
_CSRF_SUPPORTED: Optional[bool] = None  # None=unknown, True=panel uses CSRF, False=legacy panel without CSRF

INBOUND_CACHE: Dict[str, Any] = {
    "data": [],
    "time": 0.0,
    "loaded": False,
}

PANEL_SUB_PATH: Optional[str] = None
PANEL_SUB_URI: Optional[str] = None
PANEL_COMPUTED_SUB_BASE_URL: Optional[str] = None

panel_semaphore = asyncio.Semaphore(3)  # حداکثر ۳ درخواست همزمان


class PanelRateLimiter:
    """محدود کننده نرخ درخواست به پنل"""

    def __init__(self, requests_per_minute: int = 30):
        self.requests_per_minute = requests_per_minute
        self.interval = 60.0 / requests_per_minute
        self.last_request_time = 0.0
        self._lock = asyncio.Lock()

    async def wait_if_needed(self):
        """اگر لازم باشد، صبر کن تا نرخ درخواست محدود نشود"""
        async with self._lock:
            now = time.time()
            time_since_last = now - self.last_request_time

            if time_since_last < self.interval:
                wait_time = self.interval - time_since_last
                logger.debug(f"⏳ Rate limit: waiting {wait_time:.2f}s before next request")
                await asyncio.sleep(wait_time)

            self.last_request_time = time.time()


panel_rate_limiter = PanelRateLimiter(requests_per_minute=30)

# کش شناسه ساب به ایمیل
_subid_to_email_cache: Dict[str, Tuple[datetime, Optional[str]]] = {}
_subid_cache_ttl = 300            # ۵ دقیقه برای کش مثبت
_subid_cache_negative_ttl = 60    # ۶۰ ثانیه برای کش منفی


# ═══════════════════════════════════════════════════════════════════════════
# توابع آدرس و سابسکریپشن
# ═══════════════════════════════════════════════════════════════════════════

def _is_auto_sub_url(url: Optional[str]) -> bool:
    """بررسی اینکه آیا آدرس ساب روی حالت خودکار یا خالی است"""
    if not url:
        return True
    cleaned = str(url).strip().lower()
    return cleaned in ("auto", "none", "") or "sub.domain.com" in cleaned


def get_sub_base_url() -> str:
    """
    محاسبه آدرس پایه سابسکریپشن همراه با وب‌پث
    - در صورت تنظیم دستی SENAI_SUB_URL (غیر از auto یا خالی)، همان استفاده می‌شود
    - در صورت تنظیم روی auto یا خالی، مقدار به صورت خودکار و دقیق از تنظیمات پنل سنایی (subURI، subPort، subPath، SSL) استخراج می‌شود
    """
    raw_sub = (SENAI_SUB_URL or "").strip()
    if not _is_auto_sub_url(raw_sub):
        try:
            parsed = urlparse(raw_sub)
            path = (parsed.path or "").strip('/')
            if path:
                return raw_sub.rstrip('/')

            sub_path = (PANEL_SUB_PATH or "sub").strip('/')
            return f"{raw_sub.rstrip('/')}/{sub_path}"
        except Exception:
            return raw_sub.rstrip('/')

    # حالت خودکار (auto) با آدرس استخراج شده از پنل سنایی
    if PANEL_COMPUTED_SUB_BASE_URL:
        return PANEL_COMPUTED_SUB_BASE_URL.rstrip('/')

    # در صورت عدم اجرای همگام‌سازی، بازگشت به فال‌بک پنل با /sub
    try:
        panel_parsed = urlparse(SENAI_PANEL_URL)
        scheme = panel_parsed.scheme or "https"
        host = panel_parsed.hostname or "localhost"
        port_str = f":{panel_parsed.port}" if panel_parsed.port else ""
        sub_path = (PANEL_SUB_PATH or "sub").strip('/')
        return f"{scheme}://{host}{port_str}/{sub_path}"
    except Exception:
        return ""


async def ensure_sub_base_url() -> str:
    """اطمینان از دریافت و همگام‌سازی آدرس سابسکریپشن از پنل در صورت قرار داشتن روی حالت auto"""
    global PANEL_COMPUTED_SUB_BASE_URL
    if _is_auto_sub_url(SENAI_SUB_URL) and not PANEL_COMPUTED_SUB_BASE_URL:
        await xui_sync_sub_settings()
    return get_sub_base_url()


def _panel_url_base() -> str:
    """دریافت آدرس پایه پنل سنایی بدون اسلش انتهایی."""
    return str(SENAI_PANEL_URL or "").strip().rstrip("/")


def _get_api_token() -> str:
    """دریافت توکن اختیاری API برای پنل‌های 3X-UI v3.x/3.12 در صورت تنظیم."""
    try:
        import config as _app_config
        return str(getattr(_app_config, "SENAI_API_TOKEN", "") or "").strip()
    except Exception:
        return ""


def _get_base_url() -> URL:
    """دریافت Origin دقیق پنل (بدون حذف/افزودن پورت پیش‌فرض 80/443 در Origin)."""
    panel_base = _panel_url_base()
    panel_url = URL(panel_base)
    try:
        return panel_url.origin()
    except Exception:
        port_part = f":{panel_url.port}" if panel_url.port else ""
        return URL(f"{panel_url.scheme}://{panel_url.host}{port_part}")


def _extract_csrf_from_text(body: str) -> Optional[str]:
    """استخراج توکن CSRF از تگ meta یا اسکریپت HTML در نسخه‌های مختلف 3X-UI."""
    if not body:
        return None
    patterns = (
        r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']csrf-token["\']',
        r'(?:csrf[_-]?token|X-CSRF-Token)["\']?\s*[:=]\s*["\']([^"\']+)["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, body, re.I)
        if match and match.group(1).strip():
            return match.group(1).strip()
    return None


# ═══════════════════════════════════════════════════════════════════════════
# مدیریت Session و لاگین
# ═══════════════════════════════════════════════════════════════════════════

async def _ensure_session():
    """اطمینان از وجود Session فعال"""
    global HTTP_SESSION, CONNECTOR

    needs_new = HTTP_SESSION is None or HTTP_SESSION.closed
    if not needs_new:
        try:
            running_loop = asyncio.get_running_loop()
            session_loop = getattr(HTTP_SESSION, "_loop", None)
            if session_loop is not None and (session_loop is not running_loop or session_loop.is_closed()):
                needs_new = True
        except RuntimeError:
            pass

    if needs_new:
        if HTTP_SESSION is not None and not HTTP_SESSION.closed:
            try:
                old_loop = getattr(HTTP_SESSION, "_loop", None)
                if old_loop is None or not old_loop.is_closed():
                    await HTTP_SESSION.close()
            except Exception:
                pass
        CONNECTOR = aiohttp.TCPConnector(
            ssl=False,
            limit=50,
            limit_per_host=20,
            ttl_dns_cache=300,
            keepalive_timeout=300,
            force_close=False,
        )
        HTTP_SESSION = aiohttp.ClientSession(
            connector=CONNECTOR,
            cookie_jar=CookieJar(unsafe=True),
        )

    return HTTP_SESSION


async def init_http_session():
    """فقط یک بار در startup ربات صدا زده شود"""
    await _ensure_session()
    try:
        await xui_sync_sub_settings()
    except Exception as e:
        logger.warning(f"Error syncing subscription settings: {e}")


async def close_http_session():
    """بستن سشن هنگام خاموش شدن بات"""
    global HTTP_SESSION, CONNECTOR
    global SENAI_COOKIE, COOKIE_TIME
    global SENAI_CSRF, CSRF_TIME, _CSRF_SUPPORTED
    global INBOUND_CACHE
    global PANEL_SUB_PATH, PANEL_SUB_URI, PANEL_COMPUTED_SUB_BASE_URL

    if HTTP_SESSION and not HTTP_SESSION.closed:
        await HTTP_SESSION.close()

    HTTP_SESSION = None
    CONNECTOR = None

    SENAI_COOKIE = None
    COOKIE_TIME = 0.0

    SENAI_CSRF = None
    CSRF_TIME = 0.0
    _CSRF_SUPPORTED = None

    PANEL_SUB_PATH = None
    PANEL_SUB_URI = None
    PANEL_COMPUTED_SUB_BASE_URL = None

    INBOUND_CACHE = {
        "data": [],
        "time": 0.0,
        "loaded": False,
    }


def _clear_auth_cookies(session) -> None:
    """پاکسازی امن کوکی‌های نشست سنایی پیش یا پس از لاگین ناموفق."""
    if session is None or getattr(session, "cookie_jar", None) is None:
        return
    try:
        session.cookie_jar.clear(lambda cookie: cookie.key in ("3x-ui", "session"))
    except TypeError:
        try:
            session.cookie_jar.clear()
        except Exception:
            pass
    except Exception:
        pass


def _get_cookie_from_session(allow_any_cookie: bool = False) -> Optional[str]:
    """استخراج کوکی از CookieJar خود Session - منبع اصلی"""
    if HTTP_SESSION is None or HTTP_SESSION.closed:
        return None

    base_url = _get_base_url()
    jar = HTTP_SESSION.cookie_jar.filter_cookies(base_url)

    for name in ("3x-ui", "session"):
        cookie = jar.get(name)
        if cookie and cookie.value:
            return cookie.value

    if allow_any_cookie:
        for cookie in jar.values():
            if getattr(cookie, "value", None):
                return cookie.value

    return None


def _build_panel_headers(extra_headers: Optional[Dict[str, str]] = None, include_csrf: bool = False) -> Dict[str, str]:
    """ساخت هدرهای استاندارد سازگار با سنایی 3.12 و نسخه‌های قبلی (Origin/Referer/CSRF/Bearer)"""
    origin_str = str(_get_base_url()).rstrip("/")
    panel_url = _panel_url_base() or origin_str

    headers: Dict[str, str] = {
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": origin_str,
        "Referer": f"{panel_url}/",
    }

    api_token = _get_api_token()
    if api_token:
        headers["Authorization"] = f"Bearer {api_token}"
    elif include_csrf and SENAI_CSRF:
        headers["X-CSRF-Token"] = SENAI_CSRF

    if extra_headers:
        headers.update(extra_headers)

    return headers


def _is_login_response_success(status: int, headers: Any, resp_text: str) -> bool:
    if status == 302:
        location = urlparse(headers.get("Location", "")).path.rstrip("/")
        return bool(location) and not location.endswith("/login")
    if status == 200:
        try:
            parsed = json.loads(resp_text)
            if isinstance(parsed, dict):
                return bool(parsed.get("success"))
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass
        return bool(re.search(r'"success"\s*:\s*true', resp_text, re.I))
    return False


def _should_retry_legacy_form_login(status: int, resp_text: str) -> bool:
    """تشخیص خطای عدم پذیرش JSON در نسخه‌های قدیمی‌تر بدون تحریک لیمیتر پسورد اشتباه در 3.12."""
    if status in (400, 415, 422):
        return True
    if status == 200:
        lower = (resp_text or "").lower()
        auth_fail_markers = (
            "incorrect", "invalid username", "invalid password", "wrong",
            "password", "rate", "limit", "too many", "blocked", "2fa", "totp",
        )
        if any(marker in lower for marker in auth_fail_markers):
            return False
        if "json" in lower or "form" in lower or "bind" in lower or "eof" in lower:
            return True
    return False


async def _fetch_csrf_from_login_page(session, panel_url: str, base_headers: Dict[str, str]) -> Optional[str]:
    global SENAI_CSRF, CSRF_TIME, _CSRF_SUPPORTED
    try:
        async with session.get(
            f"{panel_url}/login",
            headers=base_headers,
            allow_redirects=True,
            timeout=LOGIN_TIMEOUT,
        ) as login_page_resp:
            hdr_token = (
                login_page_resp.headers.get("X-CSRF-Token")
                or login_page_resp.headers.get("x-csrf-token")
            )
            if hdr_token and hdr_token.strip():
                SENAI_CSRF = hdr_token.strip()
                CSRF_TIME = time.time()
                _CSRF_SUPPORTED = True
                return SENAI_CSRF
            text = await login_page_resp.text()
            extracted = _extract_csrf_from_text(text)
            if extracted:
                SENAI_CSRF = extracted
                CSRF_TIME = time.time()
                _CSRF_SUPPORTED = True
                return SENAI_CSRF
    except Exception:
        pass
    return None


async def _do_login() -> Optional[str]:
    """عملیات واقعی لاگین سازگار با سنایی 3.12 (JSON + نشست تازه + CSRF جدید) و نسخه‌های قبلی."""
    global SENAI_COOKIE, COOKIE_TIME, SENAI_CSRF, CSRF_TIME, _CSRF_SUPPORTED

    api_token = _get_api_token()
    if api_token:
        SENAI_COOKIE = "api_token"
        COOKIE_TIME = time.time()
        return SENAI_COOKIE

    panel_url = _panel_url_base()
    if not panel_url:
        logger.error("SENAI_PANEL_URL is empty; login aborted")
        return None

    username = str(SENAI_PANEL_USERNAME or "")
    if len(username.encode("utf-8")) > 256:
        logger.error("SENAI_PANEL_USERNAME exceeds 256-byte limit enforced by Sanaei 3.12+")

    try:
        session = await _ensure_session()
        _clear_auth_cookies(session)
        SENAI_COOKIE = None
        COOKIE_TIME = 0.0
        SENAI_CSRF = None
        CSRF_TIME = 0.0
        _CSRF_SUPPORTED = None
        base_headers = _build_panel_headers(include_csrf=False)

        # 1. دریافت توکن CSRF و کوکی‌های پیش‌لاگین (در نسخه‌های قدیمی بدون CSRF بدون خطا رد می‌شود)
        try:
            async with session.get(
                f"{panel_url}/csrf-token",
                headers=base_headers,
                timeout=LOGIN_TIMEOUT,
            ) as resp:
                hdr_token = resp.headers.get("X-CSRF-Token") or resp.headers.get("x-csrf-token")
                if hdr_token and hdr_token.strip():
                    SENAI_CSRF = hdr_token.strip()
                    CSRF_TIME = time.time()
                    _CSRF_SUPPORTED = True
                elif resp.status == 200:
                    try:
                        data = await resp.json(content_type=None)
                        tok = (
                            data.get("obj") or data.get("token") or data.get("csrfToken")
                            if isinstance(data, dict) and data.get("success")
                            else None
                        )
                        if tok:
                            SENAI_CSRF = str(tok).strip()
                            CSRF_TIME = time.time()
                            _CSRF_SUPPORTED = True
                    except Exception:
                        pass
        except Exception:
            pass

        if not SENAI_CSRF or not _get_cookie_from_session(allow_any_cookie=True):
            await _fetch_csrf_from_login_page(session, panel_url, base_headers)

        creds = {"username": username, "password": SENAI_PANEL_PASSWORD}

        # 2. ارسال درخواست لاگین با JSON (استاندارد 3.12) و فال‌بک کنترل‌شده به فرم/CSRF
        async def _post_login_full(use_json: bool):
            login_headers = _build_panel_headers(
                extra_headers={
                    "Content-Type": "application/json" if use_json else "application/x-www-form-urlencoded",
                    "Referer": f"{panel_url}/login",
                },
                include_csrf=True,
            )
            post_kwargs: Dict[str, Any] = {
                "headers": login_headers,
                "allow_redirects": False,
                "timeout": LOGIN_TIMEOUT,
            }
            if use_json:
                post_kwargs["json"] = creds
            else:
                post_kwargs["data"] = creds
            async with session.post(f"{panel_url}/login", **post_kwargs) as resp:
                return resp.status, resp.headers, await resp.text(), resp.cookies

        status, resp_headers, resp_text, resp_cookies = await _post_login_full(use_json=True)
        if status == 403:
            # رفرش توکن CSRF پیش از لاگین در صورت تغییر/انقضا و تلاش مجدد یکباره
            SENAI_CSRF = None
            CSRF_TIME = 0.0
            await _fetch_csrf_from_login_page(session, panel_url, base_headers)
            status, resp_headers, resp_text, resp_cookies = await _post_login_full(use_json=True)

        login_succeeded = _is_login_response_success(status, resp_headers, resp_text)
        if not login_succeeded and _should_retry_legacy_form_login(status, resp_text):
            logger.debug("Retrying login with legacy application/x-www-form-urlencoded payload")
            status, resp_headers, resp_text, resp_cookies = await _post_login_full(use_json=False)
            login_succeeded = _is_login_response_success(status, resp_headers, resp_text)

        if login_succeeded:
            cookie = _get_cookie_from_session(allow_any_cookie=True)
            if not cookie:
                for name in ("3x-ui", "session"):
                    response_cookie = resp_cookies.get(name) if resp_cookies else None
                    if response_cookie and getattr(response_cookie, "value", None):
                        cookie = response_cookie.value
                        break
            if not cookie and resp_cookies:
                for rc in resp_cookies.values():
                    if getattr(rc, "value", None):
                        cookie = rc.value
                        break
            if not cookie:
                cookie = "session_active"

            SENAI_COOKIE = cookie
            COOKIE_TIME = time.time()
            # در سنایی 3.12 بعد از لاگین نشست جدید ساخته شده و CSRF قبلی نامعتبر می‌شود
            SENAI_CSRF = None
            CSRF_TIME = 0.0
            _CSRF_SUPPORTED = None
            try:
                await xui_get_csrf_token(session, force_refresh=True)
            except Exception as e:
                logger.warning(f"Could not refresh CSRF token after login: {e}")
            logger.debug("Login successful")
            return SENAI_COOKIE

        logger.error(f"Login failed with status={status}, body={resp_text[:200]}")
        _clear_auth_cookies(session)
        return None

    except Exception as e:
        logger.error(f"Error logging in: {e}", exc_info=True)
        return None


async def xui_login() -> Optional[str]:
    """ورود به پنل 3X-UI (بدون پذیرش کوکی پیش‌لاگین نامعتبر)."""
    global SENAI_COOKIE, COOKIE_TIME

    if not SENAI_PANEL_ENABLED:
        return None

    api_token = _get_api_token()
    if api_token:
        SENAI_COOKIE = "api_token"
        COOKIE_TIME = time.time()
        return SENAI_COOKIE

    current_time = time.time()
    if SENAI_COOKIE and (current_time - COOKIE_TIME) < COOKIE_TTL:
        jar_cookie = _get_cookie_from_session()
        if jar_cookie:
            SENAI_COOKIE = jar_cookie
        return SENAI_COOKIE

    async with LOGIN_LOCK:
        current_time = time.time()
        if SENAI_COOKIE and (current_time - COOKIE_TIME) < COOKIE_TTL:
            jar_cookie = _get_cookie_from_session()
            if jar_cookie:
                SENAI_COOKIE = jar_cookie
            return SENAI_COOKIE

        return await _do_login()


async def xui_get_csrf_token(session=None, force_refresh: bool = False) -> Optional[str]:
    """دریافت CSRF token با TTL و پشتیبانی از نسخه‌های قدیمی فاقد CSRF."""
    global SENAI_CSRF, CSRF_TIME, _CSRF_SUPPORTED

    if _get_api_token():
        return None

    current_time = time.time()
    if not force_refresh:
        if SENAI_CSRF and (current_time - CSRF_TIME) < CSRF_TTL:
            return SENAI_CSRF
        if _CSRF_SUPPORTED is False:
            return None

    panel_url = _panel_url_base()
    if not panel_url:
        return None

    target_session = session or await _ensure_session()
    headers = _build_panel_headers(include_csrf=False)

    try:
        async with target_session.get(
            f"{panel_url}/csrf-token",
            headers=headers,
            timeout=API_TIMEOUT,
        ) as resp:
            hdr_token = resp.headers.get("X-CSRF-Token") or resp.headers.get("x-csrf-token")
            if hdr_token and hdr_token.strip():
                SENAI_CSRF = hdr_token.strip()
                CSRF_TIME = time.time()
                _CSRF_SUPPORTED = True
                logger.debug(f"CSRF token (header): {SENAI_CSRF[:20]}...")
                return SENAI_CSRF

            if resp.status == 200:
                try:
                    data = await resp.json(content_type=None)
                except Exception:
                    data = None
                tok = (
                    data.get("obj") or data.get("token") or data.get("csrfToken")
                    if isinstance(data, dict) and data.get("success")
                    else None
                )
                if tok:
                    SENAI_CSRF = str(tok).strip()
                    CSRF_TIME = time.time()
                    _CSRF_SUPPORTED = True
                    logger.debug(f"CSRF token: {SENAI_CSRF[:20]}...")
                    return SENAI_CSRF
                if isinstance(data, dict) and data.get("success") is False:
                    _CSRF_SUPPORTED = False
                    SENAI_CSRF = None
                    CSRF_TIME = 0.0
                    return None
            elif resp.status in (404, 405, 501):
                # Fallback به متاتگ صفحه اصلی برای نسخه‌های میانی 3.x که /csrf-token ندارند
                if SENAI_COOKIE:
                    try:
                        async with target_session.get(
                            f"{panel_url}/",
                            headers=headers,
                            allow_redirects=False,
                            timeout=API_TIMEOUT,
                        ) as idx_resp:
                            idx_hdr = idx_resp.headers.get("X-CSRF-Token") or idx_resp.headers.get("x-csrf-token")
                            if idx_hdr and idx_hdr.strip():
                                SENAI_CSRF = idx_hdr.strip()
                                CSRF_TIME = time.time()
                                _CSRF_SUPPORTED = True
                                return SENAI_CSRF
                            if idx_resp.status == 200:
                                extracted = _extract_csrf_from_text(await idx_resp.text())
                                if extracted:
                                    SENAI_CSRF = extracted
                                    CSRF_TIME = time.time()
                                    _CSRF_SUPPORTED = True
                                    return SENAI_CSRF
                    except Exception:
                        pass
                _CSRF_SUPPORTED = False
                SENAI_CSRF = None
                CSRF_TIME = 0.0
                return None
    except Exception as e:
        logger.debug(f"Could not fetch CSRF token: {e}")

    return SENAI_CSRF if not force_refresh else None


async def _api_request_detailed(method: str, path: str, **kwargs) -> Tuple[Optional[int], Optional[dict], bool]:
    """درخواست API مشترک با رفرش خودکار نشست (401) و CSRF (403) و سازگاری کامل با نسخه‌های قبل و 3.12."""
    global SENAI_COOKIE, COOKIE_TIME, SENAI_CSRF, CSRF_TIME, _CSRF_SUPPORTED

    await _ensure_session()
    api_token = _get_api_token()
    if not api_token:
        await xui_login()
        if not SENAI_COOKIE:
            return None, None, True

    extra_headers = kwargs.pop("headers", {})
    request_timeout = kwargs.pop("timeout", API_TIMEOUT)
    needs_csrf = (method.upper() != "GET") and not api_token
    if needs_csrf and _CSRF_SUPPORTED is not False:
        await xui_get_csrf_token(HTTP_SESSION)

    panel_url = _panel_url_base()
    clean_path = path if path.startswith("/") else f"/{path}"
    url = f"{panel_url}{clean_path}"

    async def send_request():
        headers = _build_panel_headers(extra_headers=extra_headers, include_csrf=needs_csrf)
        used_cookie = SENAI_COOKIE
        async with HTTP_SESSION.request(
            method,
            url,
            headers=headers,
            timeout=request_timeout,
            **kwargs,
        ) as resp:
            return resp.status, await resp.text(), used_cookie

    async def _relogin_after_auth_failure(used_cookie: Optional[str]) -> bool:
        global SENAI_COOKIE, COOKIE_TIME, SENAI_CSRF, CSRF_TIME, _CSRF_SUPPORTED
        async with LOGIN_LOCK:
            if (
                SENAI_COOKIE
                and used_cookie
                and SENAI_COOKIE != used_cookie
                and (time.time() - COOKIE_TIME) < COOKIE_TTL
            ):
                logger.debug("Concurrent login already refreshed session")
            else:
                SENAI_COOKIE = None
                COOKIE_TIME = 0.0
                SENAI_CSRF = None
                CSRF_TIME = 0.0
                _CSRF_SUPPORTED = None
                await _do_login()
        if not SENAI_COOKIE:
            return False
        if needs_csrf and _CSRF_SUPPORTED is not False:
            await xui_get_csrf_token(HTTP_SESSION, force_refresh=True)
        return True

    try:
        status, response_text, used_cookie = await send_request()
        if status == 401 and not api_token:
            logger.warning("401 - logging in again...")
            if not await _relogin_after_auth_failure(used_cookie):
                return 401, None, False
            status, response_text, used_cookie = await send_request()

        if status == 403 and not api_token:
            logger.warning("403 - refreshing CSRF token and retrying once")
            SENAI_CSRF = None
            CSRF_TIME = 0.0
            _CSRF_SUPPORTED = None
            await xui_get_csrf_token(HTTP_SESSION, force_refresh=True)
            status, response_text, used_cookie = await send_request()
            if status == 403:
                logger.warning("403 persisted after CSRF refresh - re-authenticating session")
                if await _relogin_after_auth_failure(used_cookie):
                    status, response_text, used_cookie = await send_request()

        parsed_json: Optional[dict] = None
        if response_text:
            try:
                loaded = json.loads(response_text)
                if isinstance(loaded, dict):
                    parsed_json = loaded
            except json.JSONDecodeError:
                parsed_json = None

        if status != 200:
            if status == 404:
                logger.debug(f"API returned 404 for {clean_path}: {response_text[:200]}")
            else:
                logger.error(f"API request failed ({clean_path}) with status={status}, body={response_text[:200]}")
            return status, parsed_json, False

        if parsed_json is None:
            logger.error(f"Invalid JSON response from API ({clean_path}): {response_text[:200]}")
            return status, None, False
        return status, parsed_json, False

    except (asyncio.TimeoutError, aiohttp.ClientError) as e:
        logger.warning(f"API network/timeout error ({clean_path}): {e}")
        return None, None, True
    except Exception as e:
        logger.error(f"API request error ({clean_path}): {e}")
        return None, None, True


async def _api_request(method: str, path: str, **kwargs) -> Optional[dict]:
    """درخواست API با refresh نشست و CSRF در پاسخ‌های 401 و 403"""
    status, data, is_net_err = await _api_request_detailed(method, path, **kwargs)
    if is_net_err or status != 200:
        return None
    return data


# ═══════════════════════════════════════════════════════════════════════════
# همگام‌سازی تنظیمات سابسکریپشن از پنل سنایی
# ═══════════════════════════════════════════════════════════════════════════

async def xui_sync_sub_settings() -> bool:
    """دریافت و استخراج دقیق تنظیمات سابسکریپشن از پنل سنایی (پشتیبانی از http، https، پورت، دامنه‌های مختلف و پث‌های سفارشی)"""
    global PANEL_SUB_PATH, PANEL_SUB_URI, PANEL_COMPUTED_SUB_BASE_URL
    if not SENAI_PANEL_ENABLED:
        return False
    try:
        result = await _api_request("POST", "/panel/setting/all")
        if not result or not result.get("success"):
            result = await _api_request("POST", "/panel/api/setting/all")
        if not result or not result.get("success"):
            result = await _api_request("GET", "/panel/setting/all")
        if not result or not result.get("success"):
            result = await _api_request("GET", "/panel/api/setting/all")

        logger.info(f"📡 request settings result from Sanaei panel: success={bool(result and result.get('success'))}")

        if result and result.get("success"):
            raw_obj = result.get("obj")
            if isinstance(raw_obj, list):
                settings_map = {item.get("key"): item.get("value") for item in raw_obj if isinstance(item, dict)}
            elif isinstance(raw_obj, dict):
                settings_map = raw_obj
            else:
                settings_map = {}

            logger.info(f"📋 Keys received from Sanaei panel settings: {list(settings_map.keys())}")

            # 1. استخراج دامنه سابسکریپشن (بررسی همه کلیدهای ممکن در نسخه‌های مختلف 3X-UI)
            sub_domain = (
                settings_map.get("subDomain") or
                settings_map.get("subURI") or
                settings_map.get("subUrl") or
                settings_map.get("subURL") or
                settings_map.get("sub_domain") or
                settings_map.get("sub_uri") or
                settings_map.get("subscriptionUrl") or
                settings_map.get("domain") or
                ""
            ).strip()

            # 2. استخراج پورت سابسکریپشن
            sub_port_raw = (
                settings_map.get("subPort") or
                settings_map.get("sub_port") or
                settings_map.get("subscriptionPort") or
                ""
            )
            try:
                sub_port = int(str(sub_port_raw).strip()) if str(sub_port_raw).strip() else 0
            except (ValueError, TypeError):
                sub_port = 0

            # 3. استخراج وب‌پث سابسکریپشن
            sub_path = (
                settings_map.get("subPath") or
                settings_map.get("sub_path") or
                settings_map.get("subscriptionPath") or
                "sub"
            ).strip().strip('/')
            if not sub_path:
                sub_path = "sub"

            # 4. استخراج گواهی SSL ساب
            sub_cert = (
                settings_map.get("subCertFile") or
                settings_map.get("sub_cert_file") or
                ""
            ).strip()

            PANEL_SUB_PATH = sub_path
            PANEL_SUB_URI = sub_domain

            panel_parsed = urlparse(SENAI_PANEL_URL)
            panel_host = panel_parsed.hostname or "localhost"

            # اگر sub_domain خالی بود و آدرس پنل 127.0.0.1 یا localhost بود، تلاش برای استخراج دامنه از اینباندها
            if not sub_domain and panel_host in ("127.0.0.1", "localhost", "::1"):
                try:
                    inbounds = await xui_get_inbounds()
                    for ib in inbounds:
                        stream = ib.get("streamSettings") or {}
                        if isinstance(stream, str):
                            try:
                                stream = json.loads(stream)
                            except Exception:
                                stream = {}
                        reality_names = stream.get("realitySettings", {}).get("serverNames") or []
                        for name in reality_names:
                            if name and "." in name and not name.startswith("127."):
                                sub_domain = name.strip()
                                logger.info(f"🔍 Fallback domain extracted from Reality inbound: {sub_domain}")
                                break
                        if sub_domain:
                            break
                        tls_name = stream.get("tlsSettings", {}).get("serverName") or ""
                        if tls_name and "." in tls_name and not tls_name.startswith("127."):
                            sub_domain = tls_name.strip()
                            logger.info(f"🔍 Fallback domain extracted from TLS inbound: {sub_domain}")
                            break
                        ws_host = stream.get("wsSettings", {}).get("headers", {}).get("Host") or ""
                        if ws_host and "." in ws_host and not ws_host.startswith("127."):
                            sub_domain = ws_host.strip()
                            logger.info(f"🔍 Fallback domain extracted from WebSocket inbound: {sub_domain}")
                            break
                except Exception as e:
                    logger.debug(f"Unable to extract domain from inbounds: {e}")

            # تعیین پروتکل (http یا https)
            scheme = "https"
            if sub_domain.startswith("http://"):
                scheme = "http"
            elif sub_domain.startswith("https://"):
                scheme = "https"
            elif sub_cert:
                scheme = "https"
            elif sub_port in (443, 8443, 2053, 2083, 2087, 2096):
                scheme = "https"
            elif sub_port in (80, 8080, 8880, 2052, 2082, 2086, 2095):
                scheme = "http"
            elif panel_parsed.scheme:
                scheme = panel_parsed.scheme

            # ساخت آدرس نهایی با پورت و وب‌پث
            if sub_domain:
                clean_domain = re.sub(r"^https?://", "", sub_domain).strip().strip('/')
                if '/' in clean_domain:
                    parts = clean_domain.split('/', 1)
                    host_part = parts[0]
                    path_part = parts[1].strip('/')
                    if path_part:
                        sub_path = path_part
                else:
                    host_part = clean_domain

                if ':' in host_part:
                    netloc = host_part
                else:
                    if sub_port and sub_port not in (80, 443):
                        netloc = f"{host_part}:{sub_port}"
                    else:
                        netloc = host_part

                PANEL_COMPUTED_SUB_BASE_URL = f"{scheme}://{netloc}/{sub_path}".rstrip('/')
            else:
                host_part = panel_host
                if sub_port and sub_port not in (80, 443):
                    netloc = f"{host_part}:{sub_port}"
                elif not sub_port and panel_parsed.port and panel_parsed.port not in (80, 443):
                    netloc = f"{host_part}:{panel_parsed.port}"
                else:
                    netloc = host_part

                PANEL_COMPUTED_SUB_BASE_URL = f"{scheme}://{netloc}/{sub_path}".rstrip('/')

            logger.info(f"🌐 Final subscription URL extracted from the Sanaei panel: {PANEL_COMPUTED_SUB_BASE_URL}")
            return True
        else:
            logger.warning(f"⚠️ Unsuccessful or empty response from Sanaei panel settings: {result}")
    except Exception as e:
        logger.warning(f"⚠️ Failed to retrieve subscription settings from panel: {e}", exc_info=True)
    return False


# ═══════════════════════════════════════════════════════════════════════════
# مدیریت اینباندها
# ═══════════════════════════════════════════════════════════════════════════

async def xui_get_inbounds(
    force_refresh: bool = False,
    include_disabled: bool = False,
) -> list:
    """دریافت لیست اینباندها با کش و Lock"""
    global INBOUND_CACHE

    if include_disabled:
        async with INBOUND_LOCK:
            result = await _api_request("GET", "/panel/api/inbounds/list")
        if result and result.get("success") and isinstance(result.get("obj"), list):
            return result["obj"]
        logger.error('failed to receive all inbounds from panel')
        return []

    # اگه force_refresh، کش رو باطل کن
    if force_refresh:
        INBOUND_CACHE["loaded"] = False
        INBOUND_CACHE["time"] = 0.0

    current_time = time.time()
    if INBOUND_CACHE["loaded"] and (current_time - INBOUND_CACHE["time"]) < INBOUND_CACHE_TTL:
        logger.debug(f"inbound cache: {len(INBOUND_CACHE['data'])} number")
        return INBOUND_CACHE["data"]

    async with INBOUND_LOCK:
        current_time = time.time()
        if INBOUND_CACHE["loaded"] and (current_time - INBOUND_CACHE["time"]) < INBOUND_CACHE_TTL:
            return INBOUND_CACHE["data"]

        result = await _api_request("GET", "/panel/api/inbounds/list")
        if result and result.get("success"):
            inbounds = [i for i in result.get("obj", []) if i.get("enable", True)]
            INBOUND_CACHE["data"] = inbounds
            INBOUND_CACHE["time"] = current_time
            INBOUND_CACHE["loaded"] = True
            logger.debug(f"{len(inbounds)} active inbound retrieved")
            return inbounds
        if INBOUND_CACHE["loaded"]:
            logger.warning('Error retrieving inbounds; using previous cache')
            return INBOUND_CACHE["data"]

        return []


def normalize_inbound_ids(raw_inbounds: Any) -> List[int]:
    """نرمال‌سازی شناسه اینباندها به لیست یکتا از اعداد صحیح مثبت."""
    if raw_inbounds is None:
        return []
    items = raw_inbounds if isinstance(raw_inbounds, (list, tuple, set)) else [raw_inbounds]
    result: List[int] = []
    seen = set()
    for item in items:
        if item is None or isinstance(item, bool):
            continue
        try:
            ib_id = int(str(item).strip())
        except (TypeError, ValueError):
            continue
        if ib_id > 0 and ib_id not in seen:
            seen.add(ib_id)
            result.append(ib_id)
    return result


def _get_category_inbound_ids(
    category_id: Any,
    ready_packages: Optional[dict] = None,
) -> List[int]:
    """استخراج اینباندهای تعریف‌شده برای یک دسته بسته‌های آماده."""
    if category_id is None:
        return []
    pkgs_store = ready_packages if isinstance(ready_packages, dict) else READY_PACKAGES
    for cat in pkgs_store.get('categories', []) or []:
        if cat.get('id') == category_id:
            cat_ids = normalize_inbound_ids(cat.get('inbound_ids'))
            if cat_ids:
                return cat_ids
            return normalize_inbound_ids(cat.get('inbound_id'))
    return []


def resolve_order_inbounds(
    order: Optional[dict],
    *,
    orders_map: Optional[dict] = None,
    ready_packages: Optional[dict] = None,
    include_user_fallback: bool = True,
    include_default_fallback: bool = True,
) -> Tuple[List[int], str]:
    """تعیین دقیق لیست اینباندهای یک سفارش با اولویت‌بندی صحیح (ویرایش ادمین → سفارش → دسته → سفارش والد → کاربر → پیش‌فرض)."""
    orders_store = orders_map if isinstance(orders_map, dict) else orders
    uid = None

    if isinstance(order, dict):
        uid = order.get('user_id')

        # ۱) اگر ادمین روی این سفارش دستی اینباندها را ویرایش/ذخیره کرده باشد، همان لیست (حتی اگر خالی باشد) معتبر است.
        if order.get('inbound_override'):
            return normalize_inbound_ids(order.get('inbound_id')), 'admin_override'

        # ۲) اینباند ثبت‌شده مستقیم روی خود سفارش
        order_ids = normalize_inbound_ids(order.get('inbound_id'))
        if order_ids:
            return order_ids, 'order'

        # ۳) اینباندهای تعریف‌شده در دسته بسته آماده سفارش
        cat_ids = _get_category_inbound_ids(order.get('category_id'), ready_packages=ready_packages)
        if cat_ids:
            return cat_ids, 'category'

        # ۴) در سفارش‌های تمدیدِ سفارشی، اینباندهای سرویس والد (یا دسته آن)
        parent_oid = order.get('parent_order_id')
        if parent_oid is not None:
            parent_order = orders_store.get(str(parent_oid)) if isinstance(orders_store, dict) else None
            if isinstance(parent_order, dict):
                parent_ids = normalize_inbound_ids(parent_order.get('inbound_id'))
                if parent_ids:
                    return parent_ids, 'parent_order'
                pcat_ids = _get_category_inbound_ids(parent_order.get('category_id'), ready_packages=ready_packages)
                if pcat_ids:
                    return pcat_ids, 'parent_order'

    if include_user_fallback and uid is not None:
        user_ids = normalize_inbound_ids(USER_INBOUND_SELECTION.get(str(uid)))
        if user_ids:
            return user_ids, 'user'

    if include_default_fallback:
        default_ids = normalize_inbound_ids(configs_pool.get('default_inbound_ids', []))
        if default_ids:
            return default_ids, 'default'

    return [], 'none'


def get_order_admin_ip_cap(order: Optional[dict], client_info: Optional[dict] = None) -> int:
    """Return authoritative admin-configured IP ceiling for an order (0 means unlimited)."""
    if not isinstance(order, dict):
        panel_val = (client_info or {}).get("limitIp", 0) if isinstance(client_info, dict) else 0
        try:
            return max(0, int(panel_val or 0))
        except (TypeError, ValueError):
            return 0

    for key in ("admin_ip_limit", "ip_limit"):
        raw = order.get(key)
        if raw is not None and raw != "":
            try:
                val = max(0, int(raw))
                if val > 0 or key == "admin_ip_limit":
                    return val
            except (TypeError, ValueError):
                pass

    if isinstance(client_info, dict):
        try:
            panel_val = max(0, int(client_info.get("limitIp") or 0))
            if panel_val > 0:
                return panel_val
        except (TypeError, ValueError):
            pass
    return 0


def get_order_admin_hwid_cap(order: Optional[dict], client_info: Optional[dict] = None) -> int:
    """Return authoritative admin-configured HWID limit ceiling for an order (0 means unlocked)."""
    if isinstance(order, dict):
        raw = order.get("admin_hwid_limit")
        if raw is not None and raw != "":
            try:
                return max(0, int(raw))
            except (TypeError, ValueError):
                pass
    if isinstance(client_info, dict):
        try:
            return max(0, int(client_info.get("limitHwid") or 0))
        except (TypeError, ValueError):
            pass
    return 0


def _order_matches_category_volume(cat: dict, order: dict) -> bool:
    """Return True if order volume aligns with packages inside a candidate category."""
    packages = cat.get("packages") or []
    if not packages:
        return False
    pkg_id = order.get("package_id")
    if pkg_id is not None and any(isinstance(p, dict) and p.get("id") == pkg_id for p in packages):
        return True
    try:
        vol = float(order.get("volume", 0) or 0)
    except (TypeError, ValueError):
        return False
    has_unlimited = any(isinstance(p, dict) and (float(p.get("volume", 0) or 0) == 0) for p in packages)
    has_limited = any(isinstance(p, dict) and (float(p.get("volume", 0) or 0) > 0) for p in packages)
    if vol == 0:
        return has_unlimited and not has_limited
    return has_limited and not has_unlimited


def match_order_category_by_inbounds(
    order: Optional[dict],
    panel_inbound_ids: Optional[List[int]] = None,
    *,
    ready_packages: Optional[dict] = None,
    allow_volume_disambiguation: bool = True,
) -> Dict[str, Any]:
    """Match an order's exact inbound set against categories without forcing fallback guesses."""
    pkgs_store = ready_packages if isinstance(ready_packages, dict) else READY_PACKAGES
    categories = [c for c in (pkgs_store.get("categories") or []) if isinstance(c, dict)]

    is_wg_order = bool(
        isinstance(order, dict)
        and (
            order.get("panel_type") == "wg_panel"
            or order.get("wg_peer_name")
            or order.get("wg_config_file")
        )
    )

    if is_wg_order:
        wg_file = str((order or {}).get("wg_config_file") or "").strip()
        if not wg_file:
            return {"status": "no_inbounds", "matched_category": None, "candidates": [], "order_inbounds": []}
        wg_matches = [
            c for c in categories
            if c.get("panel_type") == "wg_panel"
            and str(c.get("wg_config_file") or "").strip() == wg_file
        ]
        active_wg = [c for c in wg_matches if c.get("is_active", True)]
        pool = active_wg or wg_matches
        if not pool:
            return {"status": "no_match", "matched_category": None, "candidates": [], "order_inbounds": []}
        if len(pool) == 1:
            return {"status": "matched_unique", "matched_category": pool[0], "candidates": pool, "order_inbounds": []}
        if allow_volume_disambiguation and isinstance(order, dict):
            narrowed = [c for c in pool if _order_matches_category_volume(c, order)]
            if len(narrowed) == 1:
                return {"status": "matched_unique", "matched_category": narrowed[0], "candidates": pool, "order_inbounds": []}
        return {"status": "matched_multiple", "matched_category": None, "candidates": pool, "order_inbounds": []}

    raw_ids = panel_inbound_ids if panel_inbound_ids is not None else (order.get("inbound_id") if isinstance(order, dict) else [])
    order_inbounds = normalize_inbound_ids(raw_ids)
    if not order_inbounds:
        return {"status": "no_inbounds", "matched_category": None, "candidates": [], "order_inbounds": []}

    order_set = set(order_inbounds)
    matches = []
    for cat in categories:
        if cat.get("panel_type") == "wg_panel":
            continue
        cat_ids = normalize_inbound_ids(cat.get("inbound_ids") or cat.get("inbound_id"))
        if cat_ids and set(cat_ids) == order_set:
            matches.append(cat)

    if not matches:
        return {"status": "no_match", "matched_category": None, "candidates": [], "order_inbounds": order_inbounds}

    active_matches = [c for c in matches if c.get("is_active", True)]
    pool = active_matches or matches
    if len(pool) == 1:
        return {
            "status": "matched_unique",
            "matched_category": pool[0],
            "candidates": pool,
            "order_inbounds": order_inbounds,
        }

    if allow_volume_disambiguation and isinstance(order, dict):
        # Exact package_id match wins before volume heuristic
        pkg_id = order.get("package_id")
        if pkg_id is not None:
            pkg_matches = [
                c for c in pool
                if any(isinstance(p, dict) and p.get("id") == pkg_id for p in (c.get("packages") or []))
            ]
            if len(pkg_matches) == 1:
                return {
                    "status": "matched_unique",
                    "matched_category": pkg_matches[0],
                    "candidates": pool,
                    "order_inbounds": order_inbounds,
                }
        vol_matches = [c for c in pool if _order_matches_category_volume(c, order)]
        if len(vol_matches) == 1:
            return {
                "status": "matched_unique",
                "matched_category": vol_matches[0],
                "candidates": pool,
                "order_inbounds": order_inbounds,
            }

    return {
        "status": "matched_multiple",
        "matched_category": None,
        "candidates": pool,
        "order_inbounds": order_inbounds,
    }


def get_user_inbound(user_id: int) -> Optional[Union[int, List[int]]]:
    """دریافت اینباند انتخاب شده برای کاربر (تک یا لیست)"""
    user_inbound = normalize_inbound_ids(USER_INBOUND_SELECTION.get(str(user_id)))
    if user_inbound:
        return user_inbound
    default_ids = normalize_inbound_ids(configs_pool.get('default_inbound_ids', []))
    if default_ids:
        return default_ids
    return None


async def filter_valid_inbounds(inbound_ids) -> list:
    """
    فیلتر کردن اینباندهای نامعتبر
    فقط اینباندهایی که توی پنل وجود دارند و فعال هستند را برمی‌گرداند.
    """
    if not inbound_ids:
        return []

    if not isinstance(inbound_ids, list):
        inbound_ids = [inbound_ids]

    inbound_ids = [ib for ib in inbound_ids if ib]
    if not inbound_ids:
        return []

    try:
        inbounds = await xui_get_inbounds()
        active_inbound_ids = {i.get('id') for i in inbounds if i.get('enable', True)}
    except Exception as e:
        logger.error(f"❌ [filter_valid_inbounds] Error retrieving inbounds: {e}")
        return inbound_ids

    valid = [ib for ib in inbound_ids if ib in active_inbound_ids]
    invalid = [ib for ib in inbound_ids if ib not in active_inbound_ids]

    if invalid:
        logger.warning(f"⚠️ [filter_valid_inbounds] invalid inbounds removed: {invalid}")

    return valid


async def get_inbound_display_names(
    include_disabled: bool = True,
    force_refresh: bool = False,
) -> Dict[int, str]:
    """Build a mapping of inbound_id -> human-readable 'remark - PROTOCOL:port' label."""
    inbounds = await xui_get_inbounds(
        force_refresh=force_refresh,
        include_disabled=include_disabled,
    )
    if not inbounds and include_disabled:
        inbounds = await xui_get_inbounds(force_refresh=force_refresh, include_disabled=False)

    names: Dict[int, str] = {}
    for ib in inbounds or []:
        if not isinstance(ib, dict):
            continue
        raw_id = ib.get("id")
        if raw_id is None:
            continue
        try:
            ib_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        remark = str(ib.get("remark") or f"ID:{ib_id}")
        protocol = str(ib.get("protocol") or "").upper()
        port = ib.get("port", "")
        disabled_tag = "" if ib.get("enable", True) else " (غیرفعال)"
        names[ib_id] = f"{remark} - {protocol}:{port}{disabled_tag}"
    return names


async def reset_panel_rate_limits() -> bool:
    """ریست کردن محدودیت‌های پنل"""
    global panel_semaphore, panel_rate_limiter
    panel_semaphore = asyncio.Semaphore(3)
    panel_rate_limiter = PanelRateLimiter(requests_per_minute=30)
    logger.info('🔄 panel limits reset')
    return True


# ═══════════════════════════════════════════════════════════════════════════
# ساخت کلاینت در پنل
# ═══════════════════════════════════════════════════════════════════════════

async def xui_create_client_with_inbound(
    email: str,
    volume_gb: int,
    days: int,
    user_name: str = None,
    user_id: int = None,
    inbound_id: int = None,
    ip_limit: int = 0,
) -> Optional[str]:
    """ساخت کلاینت با اینباند مشخص (یا پیش‌فرض) - پشتیبانی از چندین اینباند و IP Limit"""
    global SENAI_COOKIE, SENAI_CSRF

    inbound_ids = []
    if inbound_id is not None:
        if isinstance(inbound_id, list):
            inbound_ids = inbound_id
            logger.info(f"📡 Using the specified inbound list: {inbound_ids}")
        else:
            inbound_ids = [inbound_id]
            logger.info(f"📡 Using the specified inbound: {inbound_id}")
    elif user_id:
        user_inbound = get_user_inbound(user_id)
        if user_inbound:
            if isinstance(user_inbound, list):
                inbound_ids = user_inbound
                logger.info(f"👤 Using inbounds for user {user_id}: {inbound_ids}")
            else:
                inbound_ids = [user_inbound]
                logger.info(f"👤 Using inbound selected by user {user_id}: {user_inbound}")
    if not inbound_ids:
        default_ids = configs_pool.get('default_inbound_ids', [])
        if default_ids:
            inbound_ids = default_ids
            logger.info(f"📌 Using default inbounds: {default_ids}")

    for attempt in range(3):  # 3 تلاش برای دریافت اینباندها
        if attempt > 0:
            logger.info(f"🔄 Retrying {attempt+1}/3 to retrieve inbounds")
            await asyncio.sleep(2 * attempt)

        try:
            async with panel_semaphore:
                await panel_rate_limiter.wait_if_needed()

                cookie = await xui_login()
                if not cookie:
                    logger.error('❌ Failed to log in to panel')
                    continue

                inbounds = await xui_get_inbounds()
                if not inbounds:
                    logger.error('❌ No active inbounds found')
                    continue
                if not inbound_ids:
                    inbound_ids = [i.get('id') for i in inbounds if i.get('enable', True)]
                    logger.info(f"📡 Using all active inbounds: {inbound_ids}")
                valid_inbound_ids = []
                invalid_inbounds = []

                for ib_id in inbound_ids:
                    found = False
                    for i in inbounds:
                        if i.get('id') == ib_id and i.get('enable', True):
                            valid_inbound_ids.append(ib_id)
                            found = True
                            break
                    if not found:
                        invalid_inbounds.append(ib_id)

                if invalid_inbounds:
                    logger.warning(f"⚠️ Invalid inbounds: {invalid_inbounds}")

                if not valid_inbound_ids:
                    valid_inbound_ids = [i.get('id') for i in inbounds if i.get('enable', True)]
                    logger.info(f"📡 Using all active inbounds (because the previous inbounds were invalid): {valid_inbound_ids}")

                if not valid_inbound_ids:
                    logger.error('❌ No valid inbounds found')
                    continue

                expiry_time = int(datetime.now().timestamp() * 1000) + (days * 24 * 60 * 60 * 1000)
                if volume_gb == 0:
                    total_bytes = 0  # 0 در پنل به معنی نامحدود است
                    logger.info("📦 Volume: unlimited (0 bytes)")
                else:
                    total_bytes = int(volume_gb * 1024 * 1024 * 1024)
                    logger.info(f"📦 Data: {volume_gb} GB = {total_bytes:,} bytes")

                logger.info(f"⏱ Expiration: {days} days = {expiry_time}")
                comment_parts = []
                if user_name:
                    comment_parts.append(user_name)
                if user_id:
                    comment_parts.append(f"(ID:{user_id})")
                comment_text = " ".join(comment_parts) if comment_parts else email

                if len(comment_text) > 100:
                    comment_text = comment_text[:97] + "..."

                logger.info(f"📝 Comment: {comment_text}")
                sub_id = secrets.token_urlsafe(16)
                bulk_data = [
                    {
                        "client": {
                            "email": email,
                            "enable": True,
                            "expiryTime": expiry_time,
                            "totalGB": total_bytes,
                            "limitIp": ip_limit,
                            "subId": sub_id,
                            "resetStrategy": "no_reset",
                            "comment": comment_text,
                        },
                        "inboundIds": valid_inbound_ids,
                    }
                ]
                logger.info('📤 Client creation request sent to the panel (%s inbounds)', len(valid_inbound_ids))
                logger.info(f"👤 IP limit: {ip_limit if ip_limit > 0 else 'unlimited'}")
                logger.info(f"📦 Data: {'unlimited' if volume_gb == 0 else f'{volume_gb} GB'}")
                data = await _api_request(
                    "POST",
                    "/panel/api/clients/bulkCreate",
                    json=bulk_data,
                    timeout=aiohttp.ClientTimeout(total=30),
                )
                logger.info(f"📥 Panel response: {'success' if data and data.get('success') else 'failed'}")
                if data and data.get("success"):
                    logger.info(f"✅ Client {email} with inbounds {valid_inbound_ids} created!")
                    logger.info(f"   📦 Volume: {'unlimited' if volume_gb == 0 else f'{volume_gb} GB'}")
                    logger.info(f"   👤 IP limit: {ip_limit if ip_limit > 0 else 'unlimited'}")
                    logger.info(f"   📡 Inbounds: {valid_inbound_ids}")
                    logger.info(f"   📝 Comment: {comment_text}")
                    try:
                        actual_client = await xui_get_client_info(email)
                        if actual_client:
                            actual_sub_id = actual_client.get('subId', '') or email
                            logger.info(f"   🔗 Actual subId from panel: {actual_sub_id}")
                            base_sub = await ensure_sub_base_url()
                            return f"{base_sub}/{actual_sub_id}"
                    except Exception as e:
                        logger.warning(f"⚠️ Error retrieving actual subId: {e}")

                    base_sub = await ensure_sub_base_url()
                    return f"{base_sub}/{email}"
                if data:
                    logger.error(f"❌ Error creating client: {data.get('msg', 'Unknown error')}")
                    logger.info(f"📝 Full response: {str(data)[:500]}")

        except asyncio.TimeoutError:
            logger.error(f"⏰ Timeout creating client {email} (attempt {attempt+1}/3)")
            await asyncio.sleep(5 * (attempt + 1))
        except aiohttp.ClientError as e:
            logger.error(f"🌐 Network error creating client {email} (attempt {attempt+1}/3): {e}")
            await asyncio.sleep(3 * (attempt + 1))
        except Exception as e:
            logger.error(f"❌ Unexpected error creating client (attempt {attempt+1}/3): {e}")
            SENAI_COOKIE = None
            SENAI_CSRF = None
            await asyncio.sleep(3 * (attempt + 1))

    logger.error(f"❌ client creation {email} after 3 failed attempts failed")
    return None


# ═══════════════════════════════════════════════════════════════════════════
# اطلاعات، ترافیک، لینک‌ها و حذف کلاینت
# ═══════════════════════════════════════════════════════════════════════════

async def xui_get_client_info(email: str) -> Optional[dict]:
    """دریافت اطلاعات کلاینت از پنل 3X-UI با مدیریت خطا و پشتیبانی کامل از 3.12 و نسخه‌های قبل"""
    encoded_email = quote(str(email or ""), safe='')
    status, data, is_net_err = await _api_request_detailed(
        "GET",
        f"/panel/api/clients/get/{encoded_email}",
        timeout=aiohttp.ClientTimeout(total=10),
    )
    if is_net_err or (status is not None and status >= 500):
        logger.warning(f"⚠️ Transient error retrieving client {email} (status={status}) - preserving order")
        return {}
    if status == 404:
        logger.info(f"ℹ️ Client {email} not found in panel (404)")
        return None
    if not data:
        logger.warning(f"⚠️ Error retrieving client {email}: Status {status}")
        return None
    if data.get("success"):
        obj = data.get("obj", {})
        client = obj.get("client", obj) if isinstance(obj, dict) else obj

        logger.debug('Client retrieved from panel (%s)', type(client).__name__)

        if not isinstance(client, dict):
            logger.warning(f"⚠️ Client for {email} is not a dictionary: {type(client)}")
            return None

        expiry = client.get('expiryTime', 0)
        if isinstance(expiry, (int, float)) and expiry > 0:
            try:
                expiry_date = datetime.fromtimestamp(expiry / 1000)
                logger.debug(f"📅 Expiration date: {expiry_date.strftime('%Y-%m-%d %H:%M:%S')}")
            except Exception:
                pass

        return client

    logger.info(f"ℹ️ Client {email} not found in panel (success: false)")
    return None


async def xui_delete_client(email: str) -> bool:
    """حذف کلاینت از پنل 3X-UI از طریق درخواست مشترک"""
    encoded_email = quote(str(email or ""), safe='')
    data = await _api_request(
        "POST",
        f"/panel/api/clients/del/{encoded_email}",
        timeout=aiohttp.ClientTimeout(total=10),
    )
    if data and data.get("success"):
        logger.info(f"✅ Client {email} deleted from the panel")
        return True
    logger.error(f"❌ Error deleting client {email}: {(data or {}).get('msg', 'request failed')}")
    return False


def extract_email_from_sub_link(sub_link: str) -> Optional[str]:
    """استخراج email از لینک ساب"""
    if not sub_link:
        return None
    parts = sub_link.rstrip('/').split('/')
    if parts:
        return parts[-1]
    return None


def build_sub_link_from_client(email: str, client_data: dict = None) -> str:
    """ساخت لینک ساب با اولویت subId (نه email) و وب‌پث هوشمند"""
    base_sub = get_sub_base_url()
    if not base_sub:
        base_sub = f"{(SENAI_SUB_URL or '').rstrip('/')}/sub"

    if client_data and isinstance(client_data, dict):
        sub_id = client_data.get('subId', '') or ''
        if sub_id.strip():
            return f"{base_sub}/{sub_id.strip()}"

    if email:
        return f"{base_sub}/{email.strip()}"

    return ""


def get_order_client_email(order: dict) -> Optional[str]:
    """دریافت email کلاینت از سفارش"""
    email = order.get('email', '')
    if email and str(email).strip():
        return str(email).strip()

    logger.debug(
        f"⚠️ [get_order_client_email] order #{order.get('order_id')} no direct email"
    )
    return None


def _prune_subid_cache() -> None:
    """Keep _subid_to_email_cache bounded to prevent unbounded memory growth."""
    if len(_subid_to_email_cache) <= 2000:
        return
    now_dt = datetime.now()
    expired_keys = [
        k for k, (ts, val) in list(_subid_to_email_cache.items())
        if (now_dt - ts).total_seconds() >= (_subid_cache_ttl if val else _subid_cache_negative_ttl)
    ]
    for k in expired_keys:
        _subid_to_email_cache.pop(k, None)
    if len(_subid_to_email_cache) > 2000:
        excess = len(_subid_to_email_cache) - 1500
        for k in list(_subid_to_email_cache.keys())[:excess]:
            _subid_to_email_cache.pop(k, None)


async def find_email_by_sub_id(sub_id: str, use_cache: bool = True) -> Optional[str]:
    """پیدا کردن email کلاینت با subId (با کش)"""
    if not sub_id:
        return None

    if use_cache and sub_id in _subid_to_email_cache:
        cache_time, cached_email = _subid_to_email_cache[sub_id]
        age = (datetime.now() - cache_time).total_seconds()

        if cached_email:
            if age < _subid_cache_ttl:
                logger.debug(f"📦 [find_email_by_sub_id] cache hit: {sub_id[:15]}... → {cached_email}")
                return cached_email
        else:
            if age < _subid_cache_negative_ttl:
                logger.debug(f"📦 [find_email_by_sub_id] negative cache: {sub_id[:15]}...")
                return None

    try:
        inbounds = await xui_get_inbounds()
        for inbound in inbounds:
            settings = inbound.get('settings', {})
            if isinstance(settings, str):
                try:
                    settings = json.loads(settings)
                except Exception:
                    settings = {}
            clients = settings.get('clients', [])
            for client in clients:
                if client.get('subId', '') == sub_id:
                    email = client.get('email', '')
                    if email:
                        _prune_subid_cache()
                        _subid_to_email_cache[sub_id] = (datetime.now(), email)
                        logger.info(f"✅ [find_email_by_sub_id] {sub_id[:15]}... → {email}")
                        return email
    except Exception as e:
        logger.error(f"❌ [find_email_by_sub_id] Error: {e}")
        if sub_id in _subid_to_email_cache:
            _, cached_email = _subid_to_email_cache[sub_id]
            if cached_email:
                return cached_email
        return None

    _prune_subid_cache()
    _subid_to_email_cache[sub_id] = (datetime.now(), None)
    logger.debug(f"⏭️ [find_email_by_sub_id] not found: {sub_id[:15]}...")
    return None


async def xui_get_client_traffic(email: str) -> Optional[dict]:
    """دریافت آمار مصرف ترافیک کلاینت از پنل"""
    encoded_email = quote(str(email or ""), safe='')
    status, data, is_net_err = await _api_request_detailed(
        "GET",
        f"/panel/api/clients/traffic/{encoded_email}",
        timeout=aiohttp.ClientTimeout(total=10),
    )
    if is_net_err:
        logger.warning("Traffic API failed for client %s: network/auth error.", email)
        return None
    if status != 200:
        logger.warning("Traffic API returned HTTP %s for client %s.", status, email)
        return None
    if not isinstance(data, dict):
        logger.warning("Traffic API returned invalid JSON/type for client %s (%s).", email, type(data).__name__)
        return None
    if not data.get("success"):
        logger.warning(
            "Traffic API reported failure for client %s (msg=%r).",
            email, data.get("msg") or data.get("message"),
        )
        return None
    traffic = data.get("obj")
    if not isinstance(traffic, dict):
        logger.warning("Traffic API response has no usable obj for client %s (obj_type=%s).", email, type(traffic).__name__)
        return None
    return traffic


async def get_client_inbounds(email: str) -> list:
    """دریافت لیست اینباندهایی که کلاینت به آنها متصل است"""
    try:
        client_info = await xui_get_client_info(email)
        if client_info:
            inbound_ids = client_info.get('inboundIds', [])
            if inbound_ids:
                return inbound_ids if isinstance(inbound_ids, list) else [inbound_ids]

            inbound_id = client_info.get('inboundId')
            if inbound_id:
                return [inbound_id]

        inbounds = await xui_get_inbounds()
        found_inbounds = []
        for inbound in inbounds:
            settings = inbound.get('settings', {})
            if isinstance(settings, str):
                try:
                    settings = json.loads(settings)
                except Exception:
                    settings = {}
            clients = settings.get('clients', [])
            for client in clients:
                if client.get('email') == email:
                    found_inbounds.append(inbound.get('id'))
                    break
        return found_inbounds

    except Exception as e:
        logger.error(f"❌ Error retrieving client inbounds {email}: {e}")
        return []


async def xui_detach_inbounds(email: str, inbound_ids: list) -> bool:
    """حذف یک یا چند اینباند از کلاینت"""
    if not inbound_ids:
        logger.info('ℹ️ no inbounds to detach')
        return True

    try:
        encoded_email = quote(str(email or ""), safe='')
        logger.info('📤 Detach request sent for %s inbounds', len(inbound_ids))
        data = await _api_request(
            "POST",
            f"/panel/api/clients/{encoded_email}/detach",
            json={"inboundIds": inbound_ids},
            timeout=aiohttp.ClientTimeout(total=15),
        )
        if data and data.get("success"):
            invalidate_panel_caches(email=email)
            logger.info(f"✅ Inbounds {inbound_ids} successfully detached from client {email} removed")
            return True
        logger.error(f"❌ detach failed: {(data or {}).get('msg', 'request failed')}")
        return False
    except Exception as e:
        logger.error(f"❌ Error detaching inbounds from client {email}: {e}")
        return False


async def xui_attach_inbounds(email: str, inbound_ids: list) -> bool:
    """اضافه کردن یک یا چند اینباند به کلاینت موجود"""
    if not inbound_ids:
        logger.info('ℹ️ no inbounds to attach')
        return True

    try:
        encoded_email = quote(str(email or ""), safe='')
        logger.info('📤 Attach request sent for %s inbounds', len(inbound_ids))
        data = await _api_request(
            "POST",
            f"/panel/api/clients/{encoded_email}/attach",
            json={"inboundIds": inbound_ids},
            timeout=aiohttp.ClientTimeout(total=15),
        )
        if data and data.get("success"):
            invalidate_panel_caches(email=email)
            logger.info(f"✅ Inbounds {inbound_ids} successfully attached to client {email} added")
            return True
        logger.error(f"❌ attach failed: {(data or {}).get('msg', 'request failed')}")
        return False
    except Exception as e:
        logger.error(f"❌ Error attaching inbounds to client {email}: {e}")
        return False


async def xui_reset_client_traffic(email: str, inbounds: list = None) -> bool:
    """ریست کردن ترافیک مصرفی کلاینت در پنل 3X-UI"""
    if not SENAI_PANEL_ENABLED or not email:
        return False

    success = False
    try:
        encoded_email = quote(str(email), safe='')

        # 1. تلاش از طریق API مستقیم کلاینت
        data = await _api_request(
            "POST",
            f"/panel/api/clients/resetTraffic/{encoded_email}",
            timeout=aiohttp.ClientTimeout(total=10),
        )
        if data and data.get("success"):
            logger.info(f"✅ Client traffic {email} reset via the clients/resetTraffic endpoint")
            success = True

        # 2. ریست روی تک تک اینباندها
        target_inbounds = list(inbounds) if inbounds else []
        if not target_inbounds:
            try:
                target_inbounds = await get_client_inbounds(email)
            except Exception:
                target_inbounds = []

        if target_inbounds:
            for inb_id in target_inbounds:
                if not inb_id:
                    continue
                inb_data = await _api_request(
                    "POST",
                    f"/panel/api/inbounds/{inb_id}/resetClientTraffic/{encoded_email}",
                    timeout=aiohttp.ClientTimeout(total=10),
                )
                if inb_data and inb_data.get("success"):
                    logger.info(f"✅ Client traffic {email} in inbound {inb_id} reset")
                    success = True

        # 3. تلاش با اندپوینت عمومی inbounds/resetClientTraffic/{email}
        if not success:
            alt_data = await _api_request(
                "POST",
                f"/panel/api/inbounds/resetClientTraffic/{encoded_email}",
                timeout=aiohttp.ClientTimeout(total=10),
            )
            if alt_data and alt_data.get("success"):
                logger.info(f"✅ Client traffic {email} reset via the public inbounds endpoint")
                success = True

        return success
    except Exception as e:
        logger.error(f"❌ Error in xui_reset_client_traffic for {email}: {e}")
        return False


async def test_panel_connection() -> dict:
    """تست کامل اتصال به پنل با پینگ هوشمند"""
    result = {
        'login': False,
        'inbounds': 0,
        'ping': None,
        'http_ping': None,
        'error': None,
    }

    if not SENAI_PANEL_ENABLED:
        result['error'] = 'غیرفعال'
        return result

    try:
        parsed = urlparse(SENAI_PANEL_URL)
        host = parsed.hostname

        if host:
            ping_result = await smart_ping(host)
            if ping_result is not None:
                result['ping'] = round(ping_result, 1)
            else:
                result['ping'] = None
                logger.warning(f"⚠️ Ping to {host} failed")
        else:
            result['ping'] = None

        start = time.time()
        await _ensure_session()
        panel_url = _panel_url_base() or SENAI_PANEL_URL
        try:
            async with HTTP_SESSION.get(
                panel_url,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as response:
                result['http_ping'] = int((time.time() - start) * 1000)
                result['http_status'] = response.status
        except asyncio.TimeoutError:
            result['http_ping'] = None
            logger.warning(f"⏰ HTTP timeout to {panel_url}")
        except Exception as e:
            result['http_ping'] = None
            logger.warning(f"⚠️ HTTP error: {e}")

        cookie = await xui_login()
        if cookie:
            result['login'] = True
            inbounds = await xui_get_inbounds()
            if inbounds:
                result['inbounds'] = len(inbounds)

    except Exception as e:
        result['error'] = str(e)[:80]
        logger.error(f"❌ Error testing the panel: {e}")

    return result


async def get_panel_status() -> Optional[dict]:
    """دریافت وضعیت سرور پنل (CPU, RAM, Disk, Uptime)"""
    try:
        data = await _api_request(
            "GET",
            "/panel/api/server/status",
            timeout=aiohttp.ClientTimeout(total=10),
        )
        if data and data.get("success"):
            obj = data.get("obj") or {}
            mem = obj.get("mem") or {}
            mem_total = mem.get("total", 0)
            mem_current = mem.get("current", 0)
            mem_percent = mem.get("percent", 0)
            if mem_total == 0:
                mem_data = await _api_request(
                    "GET",
                    "/panel/api/server/meminfo",
                    timeout=aiohttp.ClientTimeout(total=5),
                )
                if mem_data and mem_data.get("success"):
                    mem_obj = mem_data.get("obj") or {}
                    mem_total = mem_obj.get("total", 0)
                    mem_current = mem_obj.get("current", 0)
                    mem_percent = mem_obj.get("percent", 0)
            net_io = obj.get("netIO") or {}
            public_ip_raw = obj.get("publicIP")
            public_ip = public_ip_raw if isinstance(public_ip_raw, dict) else {}

            return {
                "cpu": obj.get("cpu", 0),
                "mem": {
                    "total": mem_total,
                    "current": mem_current,
                    "percent": mem_percent,
                },
                "disk": obj.get("disk", {}),
                "net": obj.get("net", {}),
                "uptime": obj.get("uptime", 0),
                "net_up": net_io.get("up", 0),
                "net_down": net_io.get("down", 0),
                "public_ip": public_ip,
                "hostname": str(obj.get("hostname") or obj.get("serverName") or "").strip(),
            }
        return None
    except Exception as e:
        logger.error(f"❌ Error retrieving panel status: {e}")
        return None


_LOCAL_PUBLIC_IP_CACHE: Dict[str, Any] = {
    "panel_url": "",
    "ipv4": None,
    "ipv6": None,
    "expires_at": 0.0,
}
_SERVER_GEO_CACHE: Dict[str, Dict[str, Any]] = {}
_LOCAL_IP_TTL = 900.0
_SERVER_GEO_TTL = 21600.0

_COUNTRY_NAMES_FA: Dict[str, str] = {
    "AE": "امارات",
    "AL": "آلبانی",
    "AM": "ارمنستان",
    "AR": "آرژانتین",
    "AT": "اتریش",
    "AU": "استرالیا",
    "AZ": "آذربایجان",
    "BA": "بوسنی و هرزگوین",
    "BE": "بلژیک",
    "BG": "بلغارستان",
    "BH": "بحرین",
    "BR": "برزیل",
    "BY": "بلاروس",
    "CA": "کانادا",
    "CH": "سوئیس",
    "CL": "شیلی",
    "CN": "چین",
    "CO": "کلمبیا",
    "CY": "قبرس",
    "CZ": "جمهوری چک",
    "DE": "آلمان",
    "DK": "دانمارک",
    "EE": "استونی",
    "EG": "مصر",
    "ES": "اسپانیا",
    "FI": "فنلاند",
    "FR": "فرانسه",
    "GB": "انگلستان",
    "GE": "گرجستان",
    "GR": "یونان",
    "HK": "هنگ‌کنگ",
    "HR": "کرواسی",
    "HU": "مجارستان",
    "ID": "اندونزی",
    "IE": "ایرلند",
    "IL": "اسرائیل",
    "IN": "هند",
    "IQ": "عراق",
    "IR": "ایران",
    "IS": "ایسلند",
    "IT": "ایتالیا",
    "JP": "ژاپن",
    "KR": "کره جنوبی",
    "KW": "کویت",
    "KZ": "قزاقستان",
    "LT": "لیتوانی",
    "LU": "لوکزامبورگ",
    "LV": "لتونی",
    "MD": "مولداوی",
    "ME": "مونته‌نگرو",
    "MK": "مقدونیه شمالی",
    "MX": "مکزیک",
    "MY": "مالزی",
    "NL": "هلند",
    "NO": "نروژ",
    "NZ": "نیوزیلند",
    "OM": "عمان",
    "PL": "لهستان",
    "PT": "پرتغال",
    "QA": "قطر",
    "RO": "رومانی",
    "RS": "صربستان",
    "RU": "روسیه",
    "SA": "عربستان سعودی",
    "SE": "سوئد",
    "SG": "سنگاپور",
    "SI": "اسلوونی",
    "SK": "اسلواکی",
    "TH": "تایلند",
    "TR": "ترکیه",
    "TW": "تایوان",
    "UA": "اوکراین",
    "UK": "انگلستان",
    "US": "آمریکا",
    "UZ": "ازبکستان",
    "VN": "ویتنام",
    "ZA": "آفریقای جنوبی",
}

_COUNTRY_NAMES_EN: Dict[str, str] = {
    "GB": "United Kingdom",
    "UK": "United Kingdom",
    "US": "United States",
    "AE": "United Arab Emirates",
    "KR": "South Korea",
    "RU": "Russia",
    "TR": "Turkey",
}


def _country_code_to_flag(code: Optional[str]) -> str:
    if not code or not isinstance(code, str):
        return "🌍"
    cleaned = code.strip().upper()
    if len(cleaned) != 2 or not cleaned.isascii() or not cleaned.isalpha():
        return "🌍"
    return "".join(chr(0x1F1E6 + ord(ch) - ord("A")) for ch in cleaned)


def _parse_public_ip(raw: Any, expected_version: Optional[int] = None) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    candidate = raw.strip().strip("[]").split("%", 1)[0].strip()
    if not candidate or candidate.upper() in {"N/A", "NONE", "NULL", "-", "LOCALHOST"}:
        return None
    try:
        ip_obj = ipaddress.ip_address(candidate)
    except ValueError:
        return None

    if ip_obj.version == 6 and getattr(ip_obj, "ipv4_mapped", None) is not None:
        if expected_version == 6:
            return None
        ip_obj = ip_obj.ipv4_mapped

    if expected_version is not None and ip_obj.version != expected_version:
        return None

    if (
        ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
        or ip_obj.is_private
        or ip_obj.is_reserved
    ):
        return None
    if hasattr(ip_obj, "is_global") and not ip_obj.is_global:
        return None
    return str(ip_obj)


def _get_local_network_ips() -> Tuple[Optional[str], Optional[str], set[str]]:
    """Probe local OS routing/interfaces via stdlib without external calls."""
    all_local: set[str] = set()
    public_v4: Optional[str] = None
    public_v6: Optional[str] = None

    for family, target in ((socket.AF_INET, ("1.1.1.1", 80)), (socket.AF_INET6, ("2606:4700:4700::1111", 80))):
        sock = None
        try:
            sock = socket.socket(family, socket.SOCK_DGRAM)
            sock.settimeout(0.5)
            sock.connect(target)
            addr = sock.getsockname()[0]
            clean_addr = str(addr).split("%", 1)[0]
            all_local.add(clean_addr)
            if family == socket.AF_INET and not public_v4:
                public_v4 = _parse_public_ip(clean_addr, expected_version=4)
            elif family == socket.AF_INET6 and not public_v6:
                public_v6 = _parse_public_ip(clean_addr, expected_version=6)
        except Exception:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None):
            addr = str(info[4][0]).split("%", 1)[0]
            all_local.add(addr)
            if not public_v4:
                public_v4 = _parse_public_ip(addr, expected_version=4)
            if not public_v6:
                public_v6 = _parse_public_ip(addr, expected_version=6)
    except Exception:
        pass

    if not public_v6:
        try:
            with open("/proc/net/if_inet6", "r", encoding="utf-8") as fh:
                for line in fh:
                    parts = line.strip().split()
                    if not parts or len(parts[0]) != 32:
                        continue
                    hex_addr = parts[0]
                    groups = [hex_addr[i:i + 4] for i in range(0, 32, 4)]
                    candidate = str(ipaddress.IPv6Address(":".join(groups)))
                    all_local.add(candidate)
                    parsed = _parse_public_ip(candidate, expected_version=6)
                    if parsed:
                        public_v6 = parsed
                        break
        except Exception:
            pass

    return public_v4, public_v6, all_local


async def _fetch_public_ip_http(version: int) -> Optional[str]:
    family = socket.AF_INET6 if version == 6 else socket.AF_INET
    urls = (
        ("https://api6.ipify.org", "https://ipv6.icanhazip.com")
        if version == 6
        else ("https://api4.ipify.org", "https://ipv4.icanhazip.com")
    )
    timeout = ClientTimeout(total=2.0 if version == 6 else 2.5, connect=1.5)
    connector = aiohttp.TCPConnector(family=family, ssl=False)
    try:
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            for url in urls:
                try:
                    async with session.get(url) as resp:
                        if resp.status == 200:
                            raw = (await resp.text()).strip()
                            parsed = _parse_public_ip(raw, expected_version=version)
                            if parsed:
                                return parsed
                except Exception:
                    continue
    except Exception:
        pass
    return None


async def _resolve_hostname_ips(hostname: str) -> Tuple[Optional[str], Optional[str], set[str]]:
    all_ips: set[str] = set()
    v4: Optional[str] = None
    v6: Optional[str] = None
    if not hostname:
        return None, None, all_ips
    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(
            loop.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP),
            timeout=2.5,
        )
        for info in infos:
            addr = str(info[4][0]).split("%", 1)[0]
            all_ips.add(addr)
            if not v4:
                v4 = _parse_public_ip(addr, expected_version=4)
            if not v6:
                v6 = _parse_public_ip(addr, expected_version=6)
    except Exception:
        pass
    return v4, v6, all_ips


async def _reverse_dns_hostname(ip_addr: str) -> Optional[str]:
    if not ip_addr:
        return None
    try:
        loop = asyncio.get_running_loop()
        host, _, _ = await asyncio.wait_for(
            loop.run_in_executor(None, socket.gethostbyaddr, ip_addr),
            timeout=1.5,
        )
        host = str(host or "").strip().rstrip(".")
        if host and host.lower() != "localhost":
            return host
    except Exception:
        pass
    return None


async def _lookup_ip_country(ip_addr: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Return (country_code, country_name_en) using cached lightweight GeoIP lookup."""
    if not ip_addr:
        return None, None
    now = time.monotonic()
    cached = _SERVER_GEO_CACHE.get(ip_addr)
    if cached and now < cached.get("expires_at", 0.0):
        return cached.get("code"), cached.get("country")

    code: Optional[str] = None
    country: Optional[str] = None
    timeout = ClientTimeout(total=2.5, connect=1.5)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # 1) ip-api.com (no key, fast HTTP JSON)
            try:
                async with session.get(f"http://ip-api.com/json/{ip_addr}?fields=status,country,countryCode") as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        if isinstance(data, dict) and data.get("status") == "success":
                            c_code = str(data.get("countryCode") or "").strip().upper()
                            if len(c_code) == 2 and c_code.isalpha():
                                code = c_code
                                country = str(data.get("country") or "").strip() or None
            except Exception:
                pass

            # 2) ipwho.is fallback
            if not code:
                try:
                    async with session.get(f"https://ipwho.is/{ip_addr}") as resp:
                        if resp.status == 200:
                            data = await resp.json(content_type=None)
                            if isinstance(data, dict) and data.get("success"):
                                c_code = str(data.get("country_code") or "").strip().upper()
                                if len(c_code) == 2 and c_code.isalpha():
                                    code = c_code
                                    country = str(data.get("country") or "").strip() or None
                except Exception:
                    pass

            # 3) api.country.is fallback
            if not code:
                try:
                    async with session.get(f"https://api.country.is/{ip_addr}") as resp:
                        if resp.status == 200:
                            data = await resp.json(content_type=None)
                            if isinstance(data, dict):
                                c_code = str(data.get("country") or "").strip().upper()
                                if len(c_code) == 2 and c_code.isalpha():
                                    code = c_code
                except Exception:
                    pass
    except Exception:
        pass

    if code:
        _SERVER_GEO_CACHE[ip_addr] = {
            "code": code,
            "country": country,
            "expires_at": now + _SERVER_GEO_TTL,
        }
    return code, country


async def resolve_panel_server_info(panel_status: Optional[dict] = None) -> Dict[str, Any]:
    """Resolve panel server name, IPv4/IPv6, and country location with minimal dependencies."""
    panel_url = _panel_url_base()
    parsed_url = urlparse(panel_url)
    panel_host = (parsed_url.hostname or "").strip()
    panel_host_lower = panel_host.lower()

    public_ip_dict = (panel_status or {}).get("public_ip") or {}
    ipv4 = _parse_public_ip(public_ip_dict.get("ipv4"), expected_version=4)
    ipv6 = _parse_public_ip(public_ip_dict.get("ipv6"), expected_version=6)

    local_pub_v4, local_pub_v6, local_all_ips = _get_local_network_ips()

    host_is_ip = False
    host_is_private_or_loopback = panel_host_lower in {"", "localhost", "127.0.0.1", "::1"}
    if panel_host and not host_is_private_or_loopback:
        try:
            host_ip_obj = ipaddress.ip_address(panel_host.strip("[]").split("%", 1)[0])
            host_is_ip = True
            if host_ip_obj.is_loopback or host_ip_obj.is_private or host_ip_obj.is_link_local:
                host_is_private_or_loopback = True
            elif host_ip_obj.version == 4 and not ipv4:
                ipv4 = _parse_public_ip(str(host_ip_obj), expected_version=4)
            elif host_ip_obj.version == 6 and not ipv6:
                ipv6 = _parse_public_ip(str(host_ip_obj), expected_version=6)
        except ValueError:
            pass

    dns_v4 = None
    dns_v6 = None
    dns_all_ips: set[str] = set()
    if panel_host and not host_is_ip and not host_is_private_or_loopback:
        dns_v4, dns_v6, dns_all_ips = await _resolve_hostname_ips(panel_host)
        domain_behind_proxy = bool(ipv4 and dns_all_ips and ipv4 not in dns_all_ips)
        if not ipv4 and dns_v4:
            ipv4 = dns_v4
        if not ipv6 and dns_v6 and not domain_behind_proxy:
            ipv6 = dns_v6

    is_local_panel = bool(
        host_is_private_or_loopback
        or (panel_host and panel_host in local_all_ips)
        or (dns_all_ips and dns_all_ips & local_all_ips)
        or (ipv4 and local_pub_v4 and ipv4 == local_pub_v4)
        or (ipv6 and local_pub_v6 and ipv6 == local_pub_v6)
    )

    if is_local_panel:
        if not ipv4 and local_pub_v4:
            ipv4 = local_pub_v4
        if not ipv6 and local_pub_v6:
            ipv6 = local_pub_v6

        if not ipv4 or not ipv6:
            now = time.monotonic()
            cache_valid = (
                _LOCAL_PUBLIC_IP_CACHE.get("panel_url") == panel_url
                and now < _LOCAL_PUBLIC_IP_CACHE.get("expires_at", 0.0)
            )
            if cache_valid:
                if not ipv4:
                    ipv4 = _LOCAL_PUBLIC_IP_CACHE.get("ipv4")
                if not ipv6:
                    ipv6 = _LOCAL_PUBLIC_IP_CACHE.get("ipv6")
            else:
                v4_task = _fetch_public_ip_http(4) if not ipv4 else asyncio.sleep(0, result=ipv4)
                v6_task = _fetch_public_ip_http(6) if not ipv6 else asyncio.sleep(0, result=ipv6)
                fetched_v4, fetched_v6 = await asyncio.gather(v4_task, v6_task, return_exceptions=True)
                if isinstance(fetched_v4, str) and not ipv4:
                    ipv4 = fetched_v4
                if isinstance(fetched_v6, str) and not ipv6:
                    ipv6 = fetched_v6
                _LOCAL_PUBLIC_IP_CACHE.update({
                    "panel_url": panel_url,
                    "ipv4": ipv4,
                    "ipv6": ipv6,
                    "expires_at": now + _LOCAL_IP_TTL,
                })

    # Determine server name
    panel_reported_name = str((panel_status or {}).get("hostname") or "").strip()
    local_hostname = ""
    try:
        local_hostname = str(socket.gethostname() or "").strip()
    except Exception:
        local_hostname = ""

    server_name = ""
    if panel_reported_name and panel_reported_name.lower() not in {"localhost", "127.0.0.1"}:
        server_name = panel_reported_name
    elif is_local_panel:
        if local_hostname and local_hostname.lower() not in {"localhost", "127.0.0.1"}:
            server_name = local_hostname
        elif panel_host and not host_is_private_or_loopback:
            server_name = panel_host
        elif ipv4:
            server_name = ipv4
    else:
        if panel_host and not host_is_ip and not host_is_private_or_loopback:
            server_name = panel_host
        else:
            ptr = await _reverse_dns_hostname(ipv4 or ipv6 or "")
            server_name = ptr or panel_host or ipv4 or ipv6 or ""

    if not server_name:
        server_name = local_hostname or panel_host or "N/A"

    country_code, api_country_name = await _lookup_ip_country(ipv4 or ipv6)
    flag = _country_code_to_flag(country_code)
    if country_code:
        name_fa = _COUNTRY_NAMES_FA.get(country_code) or api_country_name or country_code
        name_en = _COUNTRY_NAMES_EN.get(country_code) or api_country_name or country_code
        location_fa = f"{flag} {name_fa} ({country_code})"
        location_en = f"{flag} {name_en} ({country_code})"
    else:
        location_fa = f"{flag} نامشخص"
        location_en = f"{flag} Unknown"

    return {
        "server_name": server_name,
        "ipv4": ipv4,
        "ipv6": ipv6,
        "country_code": country_code,
        "flag": flag,
        "location_fa": location_fa,
        "location_en": location_en,
    }


async def xui_get_client_links(email: str) -> Optional[list]:
    """دریافت لینک‌های کانفیگ از پنل"""
    try:
        safe_email = quote(str(email or ""), safe="")
        data = await _api_request(
            "GET",
            f"/panel/api/clients/links/{safe_email}",
            headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
            timeout=aiohttp.ClientTimeout(total=10),
        )
        if data and data.get("success"):
            links = data.get("obj", [])
            logger.debug('Panel links retrieved (%s items)', len(links) if isinstance(links, list) else 0)
            return links
        return None
    except Exception as e:
        logger.error(f"❌ Error retrieving links: {e}")
        return None


# ═══════════════════════════════════════════════════════════════════════════
# توابع روتیشن هویت و تنظیمات کلیدهای کلاینت
# ═══════════════════════════════════════════════════════════════════════════

def _panel_success(response: Optional[dict]) -> bool:
    return bool(response and response.get("success") is True)


async def _panel_generate_uuid() -> str:
    response = await _api_request("GET", "/panel/api/server/getNewUUID")
    value = (response or {}).get("obj", {}).get("uuid")
    if not _panel_success(response) or not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}",
        value,
    ):
        raise RuntimeError("پنل UUID معتبر تولید نکرد")
    return value


async def _panel_generate_wireguard_keypair() -> tuple:
    response = await _api_request("GET", "/panel/api/server/getNewX25519Cert")
    values = (response or {}).get("obj")
    if not _panel_success(response) or not isinstance(values, dict):
        raise RuntimeError("پنل نتوانست کلید X25519 برای WireGuard تولید کند")

    normalized = []
    for name in ("privateKey", "publicKey"):
        value = values.get(name)
        if not isinstance(value, str) or not value.strip():
            raise RuntimeError(f"پنل {name} معتبر برای WireGuard برنگرداند")
        cleaned = value.strip().replace("-", "+").replace("_", "/")
        padded = cleaned + "=" * (-len(cleaned) % 4)
        try:
            raw = base64.b64decode(padded, validate=True)
        except (ValueError, base64.binascii.Error) as e:
            raise RuntimeError(f"کلید {name} برگشتی از پنل Base64 معتبر نیست") from e
        if len(raw) != 32:
            raise RuntimeError(f"کلید {name} برگشتی از پنل ۳۲ بایت نیست")
        normalized.append(base64.b64encode(raw).decode("ascii"))
    return tuple(normalized)


def _subscription_id_from_link(link: Optional[str]) -> Optional[str]:
    if not link:
        return None
    try:
        parsed = URL(link)
        base_sub = get_sub_base_url()
        configured = URL(base_sub) if base_sub else URL(SENAI_SUB_URL)
        if parsed.origin() != configured.origin():
            return None
        parts = parsed.path.rstrip("/").split("/")
        if parts and parts[-1]:
            return parts[-1]
    except (TypeError, ValueError):
        return None
    return None


def _as_allowed_ips(value) -> list:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str) and item.strip()]
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return []


def _build_panel_client_update_payload(client: dict, email: str) -> dict:
    """Map the panel's read model to the complete client update request."""
    required_fields = (
        "email", "security", "password", "flow", "auth", "privateKey",
        "publicKey", "preSharedKey", "keepAlive", "secret", "adTag",
        "limitIp", "limitHwid", "totalGB", "expiryTime", "enable", "tgId",
        "subId", "group", "comment", "reset", "resetDay", "resetWeekday",
        "resetMax", "trafficReset", "trafficResetDay",
    )
    missing_fields = [field for field in required_fields if field not in client]
    if missing_fields:
        raise RuntimeError(
            "اطلاعات کامل کلاینت برای حفظ تنظیمات پنل دریافت نشد: "
            + ", ".join(missing_fields)
        )

    uuid_value = client.get("uuid")
    if not isinstance(uuid_value, str) or not uuid_value:
        candidate = client.get("id")
        uuid_value = candidate if isinstance(candidate, str) else ""

    payload = {
        "id": uuid_value,
        "security": client.get("security", ""),
        "password": client.get("password", ""),
        "flow": client.get("flow", ""),
        "auth": client.get("auth", ""),
        "privateKey": client.get("privateKey", ""),
        "publicKey": client.get("publicKey", ""),
        "allowedIPs": _as_allowed_ips(client.get("allowedIPs")),
        "preSharedKey": client.get("preSharedKey", ""),
        "keepAlive": client.get("keepAlive", 0),
        "forwardedPorts": client.get("forwardedPorts", ""),
        "secret": client.get("secret", ""),
        "adTag": client.get("adTag", ""),
        "email": email,
        "limitIp": client.get("limitIp", 0),
        "limitHwid": client.get("limitHwid", 0),
        "totalGB": client.get("totalGB", 0),
        "expiryTime": client.get("expiryTime", 0),
        "enable": client.get("enable", True),
        "tgId": client.get("tgId", 0),
        "subId": client.get("subId", ""),
        "group": client.get("group", ""),
        "comment": client.get("comment", ""),
        "reset": client.get("reset", 0),
        "resetDay": client.get("resetDay", 0),
        "resetWeekday": client.get("resetWeekday", 0),
        "resetMax": client.get("resetMax", 0),
        "trafficReset": client.get("trafficReset", "never"),
        "trafficResetDay": client.get("trafficResetDay", 1),
        "created_at": client.get("created_at", client.get("createdAt", 0)),
    }

    reverse = client.get("reverse")
    if reverse:
        if isinstance(reverse, str):
            try:
                reverse = json.loads(reverse)
            except json.JSONDecodeError as e:
                raise RuntimeError("تنظیم reverse کلاینت قابل حفظ نیست") from e
        if not isinstance(reverse, dict):
            raise RuntimeError("تنظیم reverse کلاینت قابل حفظ نیست")
        payload["reverse"] = reverse
    return payload


async def _fetch_panel_client(email: str) -> dict:
    response = await _api_request(
        "GET",
        f"/panel/api/clients/get/{quote(email, safe='')}",
    )
    obj = (response or {}).get("obj")
    client = obj.get("client") if isinstance(obj, dict) else None
    if not _panel_success(response) or not isinstance(client, dict):
        raise RuntimeError("کلاینت دقیقاً با این email در پنل پیدا نشد")
    return obj


def _decode_inbound_settings(inbound: dict) -> dict:
    settings = inbound.get("settings", {})
    if isinstance(settings, str):
        try:
            settings = json.loads(settings)
        except json.JSONDecodeError as e:
            raise RuntimeError(
                f"تنظیمات اینباند {inbound.get('id')} قابل خواندن نیست"
            ) from e
    if not isinstance(settings, dict):
        raise RuntimeError(f"تنظیمات اینباند {inbound.get('id')} معتبر نیست")
    return settings


_PROXY_URI_PREFIXES = (
    "vless://",
    "vmess://",
    "trojan://",
    "ss://",
    "hysteria://",
    "hysteria2://",
    "hy2://",
    "tuic://",
    "wireguard://",
    "vpn://",
    "tg://proxy",
    "tg://socks",
    "https://t.me/proxy",
    "https://t.me/socks",
)


def _extract_proxy_uri_links(links: Optional[list]) -> List[str]:
    """استخراج صرفاً لینک‌های URI پروکسی و کنار گذاشتن خطوط متنی کانفیگ (مثل WireGuard .conf)."""
    if not isinstance(links, list):
        return []
    uris: List[str] = []
    for item in links:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if cleaned and cleaned.lower().startswith(_PROXY_URI_PREFIXES):
            uris.append(cleaned)
    return uris


def _decode_link_payloads(link: Any) -> str:
    """استخراج فرم‌های قابل بررسی از لینک (از جمله Base64 در vmess://، ss:// و vpn://) برای بررسی دقیق تغییر کلید."""
    if not isinstance(link, str):
        return ""
    raw = link.strip()
    if not raw:
        return ""
    parts = [raw, unquote(raw)]
    lower = raw.lower()
    if lower.startswith("vmess://"):
        b64_part = raw[8:].split("#", 1)[0].strip()
        try:
            decoded = base64.b64decode(b64_part + "=" * (-len(b64_part) % 4)).decode("utf-8", errors="ignore")
            if decoded:
                parts.append(decoded)
        except Exception:
            pass
    elif lower.startswith("ss://"):
        body = raw[5:].split("#", 1)[0].strip()
        encoded_cred = body.split("@", 1)[0].strip() if "@" in body else body
        if ":" not in encoded_cred:
            try:
                decoded = base64.urlsafe_b64decode(encoded_cred + "=" * (-len(encoded_cred) % 4)).decode("utf-8", errors="ignore")
                if decoded:
                    parts.append(decoded)
            except Exception:
                pass
    elif lower.startswith("vpn://"):
        b64_part = raw[6:].split("#", 1)[0].strip()
        try:
            raw_bytes = base64.urlsafe_b64decode(b64_part + "=" * (-len(b64_part) % 4))
            decoded_text = raw_bytes.decode("utf-8", errors="ignore")
            if decoded_text:
                parts.append(decoded_text)
            if len(raw_bytes) > 4:
                import zlib
                try:
                    unzipped = zlib.decompress(raw_bytes[4:]).decode("utf-8", errors="ignore")
                    if unzipped:
                        parts.append(unzipped)
                except Exception:
                    pass
        except Exception:
            pass
    return "\n".join(parts)


def _link_list_contains_secret(links: Optional[list], secret: Optional[str]) -> bool:
    """بررسی وجود یک کلید/رمز مشخص در میان لینک‌های دریافتی از پنل."""
    if not secret or not isinstance(links, list):
        return False
    for item in links:
        if secret in _decode_link_payloads(item):
            return True
    return False


def _classify_link_scheme(link: Any) -> str:
    """دسته‌بندی ایمن نوع لینک بدون افشای محتوای محرمانه در لاگ."""
    if not isinstance(link, str):
        return "non_str"
    cleaned = link.strip()
    lower = cleaned.lower()
    for prefix in _PROXY_URI_PREFIXES:
        if lower.startswith(prefix):
            return prefix.rstrip(":/?")
    if "[interface]" in lower or lower.startswith(("privatekey =", "address =", "publickey =")):
        return "wireguard_conf"
    if "://" in cleaned:
        return lower.split("://", 1)[0]
    return "text_line"


def _secret_active_in_link(link: Any, old_secret: str, new_secret: Optional[str]) -> bool:
    """تشخیص وجود کلید قدیمی در لینک و جلوگیری از خطای کاذب برای رشته‌های کوتاه داخل remark."""
    payload = _decode_link_payloads(link)
    if not old_secret or old_secret not in payload:
        return False
    if len(old_secret) >= 8 or not new_secret or new_secret == old_secret:
        return True
    if new_secret not in payload:
        return True
    if isinstance(link, str) and "#" in link:
        core_part = link.split("#", 1)[0]
        return old_secret in _decode_link_payloads(core_part)
    return True


def _inspect_links_for_rotation(
    links: Optional[list],
    secret_specs: List[Tuple[str, str, Optional[str]]],
    old_secret_uris: List[str],
) -> Tuple[List[str], List[str], List[str]]:
    """بررسی یکپارچه کلیدهای قدیمی و URIهای قبلی در فهرست لینک‌ها و استخراج دلایل نام‌گذاری‌شده."""
    if not isinstance(links, list):
        return [], [], []
    stale_kinds: List[str] = []
    stale_schemes: List[str] = []
    for kind, old_secret, new_secret in secret_specs:
        if not old_secret:
            continue
        for item in links:
            if _secret_active_in_link(item, old_secret, new_secret):
                if kind not in stale_kinds:
                    stale_kinds.append(kind)
                scheme = _classify_link_scheme(item)
                if scheme not in stale_schemes:
                    stale_schemes.append(scheme)
    new_uris = _extract_proxy_uri_links(links)
    stale_uri_schemes: List[str] = []
    if old_secret_uris and new_uris:
        matched_uris = set(old_secret_uris).intersection(new_uris)
        for uri in matched_uris:
            scheme = _classify_link_scheme(uri)
            if scheme not in stale_uri_schemes:
                stale_uri_schemes.append(scheme)
    return stale_kinds, stale_schemes, stale_uri_schemes


async def _poll_client_links(
    email: str,
    is_settled_fn,
    delays: Tuple[float, ...] = (0.0, 0.5, 0.8, 1.0, 1.5),
) -> Optional[list]:
    """دریافت لینک‌های کلاینت با زمان‌بندی تدریجی تا اتمام ریلود Xray و پاک‌شدن کش پنل."""
    latest: Optional[list] = None
    for idx, wait_seconds in enumerate(delays):
        if idx > 0 and wait_seconds > 0:
            await asyncio.sleep(wait_seconds)
        current = await xui_get_client_links(email)
        if current is not None or latest is None:
            latest = current
        if is_settled_fn(latest):
            return latest
    return latest


def _parse_subscription_payload(raw_text: str) -> List[str]:
    """استخراج لینک‌ها از پاسخ خام یا Base64 لینک اشتراک."""
    cleaned = str(raw_text or "").strip()
    if not cleaned:
        return []
    candidates: List[str] = [cleaned]
    if "://" not in cleaned and "\n" not in cleaned and "[" not in cleaned:
        try:
            b64 = cleaned.replace("-", "+").replace("_", "/")
            decoded = base64.b64decode(b64 + "=" * (-len(b64) % 4)).decode("utf-8", errors="ignore")
            if decoded.strip():
                candidates.insert(0, decoded.strip())
        except Exception:
            pass
    for block in candidates:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if lines:
            return lines
    return []


async def _fetch_fresh_subscription_links(
    new_sub_id: str,
    new_subscription_link: str,
) -> List[str]:
    """خواندن مستقیم لینک‌ها از مسیرهای کلیدخورده با subId جدید هنگام تاخیر کش endpoint ایمیل."""
    if new_sub_id:
        try:
            sub_resp = await _api_request(
                "GET",
                f"/panel/api/clients/subLinks/{quote(new_sub_id, safe='')}",
                timeout=aiohttp.ClientTimeout(total=10),
            )
            if _panel_success(sub_resp) and isinstance(sub_resp.get("obj"), list):
                items = [str(item).strip() for item in sub_resp["obj"] if isinstance(item, str) and item.strip()]
                if items:
                    return items
        except Exception as sub_api_err:
            logger.debug("subLinks lookup unavailable for %s: %s", new_sub_id, sub_api_err)

    if new_subscription_link:
        try:
            session = await _ensure_session()
            async with session.get(
                new_subscription_link,
                timeout=aiohttp.ClientTimeout(total=8),
                headers={"User-Agent": "v2rayNG/1.8.5", "Cache-Control": "no-cache"},
            ) as resp:
                if resp.status == 200:
                    parsed = _parse_subscription_payload(await resp.text())
                    if parsed:
                        return parsed
        except Exception as sub_http_err:
            logger.debug("Direct sub URL lookup unavailable for new subId: %s", sub_http_err)
    return []


async def _fetch_links_with_retry(
    email: str,
    require_nonempty: bool = False,
    retries: int = 2,
    delay: float = 0.4,
) -> Optional[list]:
    """دریافت لینک‌های کلاینت با تلاش مجدد کوتاه برای جلوگیری از تداخل با ریلود لحظه‌ای Xray در 3X-UI."""
    delays = (0.0,) + tuple(delay for _ in range(max(0, retries - 1)))
    return await _poll_client_links(
        email,
        is_settled_fn=lambda links: bool(links) or not require_nonempty,
        delays=delays,
    )


async def _rotate_panel_client_identity(email: str, user_id: int, order_id: int) -> tuple:
    if not SENAI_PANEL_ENABLED:
        raise RuntimeError("اتصال به پنل فعال نیست")

    order = orders.get(str(order_id))
    if (
        not order
        or order.get("user_id") != user_id
        or order.get("status") not in ("approved", "inactive")
        or order.get("email") != email
    ):
        raise RuntimeError("سفارش یا مالکیت کانفیگ با درخواست تطبیق ندارد")

    matching_orders = [
        item for item in orders.values()
        if isinstance(item, dict) and item.get("email") == email
    ]
    if any(item.get("user_id") != user_id for item in matching_orders):
        raise RuntimeError("email کلاینت در سفارش کاربر دیگری هم ثبت شده؛ عملیات متوقف شد")

    panel_obj = await _fetch_panel_client(email)
    panel_client = panel_obj["client"]
    old_sub_id = panel_client.get("subId")
    related_orders = [
        item for item in matching_orders
        if item.get("status") in ("approved", "inactive")
    ]
    if not related_orders or order not in related_orders:
        raise RuntimeError("سفارش فعالی برای ثبت subId جدید در دیتابیس پیدا نشد")
    stored_sub_ids = {
        sub_id
        for item in related_orders
        for sub_id in (
            _subscription_id_from_link(item.get("config_link")),
            _subscription_id_from_link(item.get("sub_link")),
        )
        if sub_id
    }
    if not old_sub_id or stored_sub_ids != {old_sub_id}:
        raise RuntimeError("subId پنل با لینک ذخیره‌شده در سفارش‌ها یکسان نیست")

    comment = str(panel_client.get("comment", ""))
    comment_ids = re.findall(r"\(ID:\s*(\d+)\)", comment)
    panel_tg_id = panel_client.get("tgId", 0)
    try:
        panel_tg_id = int(panel_tg_id or 0)
    except (TypeError, ValueError):
        raise RuntimeError("شناسهٔ تلگرام ذخیره‌شده در پنل معتبر نیست")
    if panel_tg_id and panel_tg_id != user_id:
        raise RuntimeError("شناسهٔ تلگرام کلاینت پنل متعلق به این کاربر نیست")
    if comment_ids and any(int(value) != user_id for value in comment_ids):
        raise RuntimeError("شناسهٔ کاربر در توضیحات پنل با سفارش مطابقت ندارد")
    if panel_tg_id != user_id and str(user_id) not in comment_ids:
        raise RuntimeError("مالکیت کلاینت با tgId یا شناسهٔ داخل comment تأیید نشد")

    inbounds_response = await _api_request("GET", "/panel/api/inbounds/list")
    if not _panel_success(inbounds_response) or not isinstance(
        inbounds_response.get("obj"), list
    ):
        raise RuntimeError("فهرست اینباندها از پنل دریافت نشد")

    targets = []
    protocols = set()
    shadowsocks_key_sizes = set()
    wireguard_ips = {}
    panel_tunnel_ips = panel_obj.get("tunnelAllowedIPs", {})
    if not isinstance(panel_tunnel_ips, dict):
        panel_tunnel_ips = {}
    for inbound in inbounds_response["obj"]:
        if not isinstance(inbound, dict):
            continue
        settings = _decode_inbound_settings(inbound)
        clients = settings.get("clients", [])
        if not isinstance(clients, list):
            raise RuntimeError(f"فهرست کلاینت‌های اینباند {inbound.get('id')} معتبر نیست")
        matches = [
            item for item in clients
            if isinstance(item, dict) and item.get("email") == email
        ]
        if not matches:
            continue
        if len(matches) != 1:
            raise RuntimeError(
                f"کلاینت با email یکسان چندبار در اینباند {inbound.get('id')} وجود دارد"
            )
        inbound_id = inbound.get("id")
        if not isinstance(inbound_id, int):
            raise RuntimeError("شناسهٔ اینباند معتبر نیست")

        protocol = str(inbound.get("protocol", "")).lower()
        if protocol not in {
            "vless", "vmess", "trojan", "shadowsocks",
            "wireguard", "amneziawg", "hysteria", "tuic", "mtproto",
        }:
            raise RuntimeError(f"پروتکل {protocol or 'نامشخص'} پشتیبانی نمی‌شود")

        entry = {
            "id": inbound_id,
            "protocol": protocol,
            "client": matches[0],
            "settings": settings,
        }
        targets.append(entry)
        protocols.add(protocol)
        if protocol == "shadowsocks":
            method = str(settings.get("method", settings.get("cipher", ""))).lower()
            if method.startswith("2022-blake3-"):
                if "aes-128-gcm" in method:
                    shadowsocks_key_sizes.add(16)
                elif "aes-256-gcm" in method or "chacha20-poly1305" in method:
                    shadowsocks_key_sizes.add(32)
                else:
                    raise RuntimeError(f"روش رمزنگاری Shadowsocks پشتیبانی نمی‌شود: {method}")
        if protocol in ("wireguard", "amneziawg"):
            allowed_ips = _as_allowed_ips(matches[0].get("allowedIPs"))
            if allowed_ips:
                wireguard_ips[str(inbound_id)] = allowed_ips

    if not targets:
        raise RuntimeError("هیچ اینباندی با تطبیق دقیق email کلاینت پیدا نشد")
    wireguard_targets = [
        item for item in targets
        if item["protocol"] in ("wireguard", "amneziawg")
    ]
    for target in wireguard_targets:
        inbound_key = str(target["id"])
        if inbound_key not in wireguard_ips:
            allowed_ips = _as_allowed_ips(
                panel_tunnel_ips.get(inbound_key, panel_tunnel_ips.get(target["id"]))
            )
            if not allowed_ips and len(wireguard_targets) == 1:
                allowed_ips = _as_allowed_ips(panel_client.get("allowedIPs"))
            if not allowed_ips:
                raise RuntimeError(
                    f"Allowed IP کلاینت WireGuard در اینباند {target['id']} مشخص نیست"
                )
            wireguard_ips[inbound_key] = allowed_ips
    target_ids = {item["id"] for item in targets}
    attached_ids = panel_obj.get("inboundIds")
    if isinstance(attached_ids, list) and {
        int(value) for value in attached_ids if str(value).isdigit()
    } != target_ids:
        raise RuntimeError("فهرست اینباندهای کلاینت با تنظیمات پنل همخوانی ندارد")

    old_uuid = panel_client.get("uuid")
    if not isinstance(old_uuid, str) or not old_uuid:
        candidate = panel_client.get("id")
        old_uuid = candidate if isinstance(candidate, str) else ""
    if any(protocol in protocols for protocol in ("vless", "vmess", "tuic")) and not old_uuid:
        raise RuntimeError("UUID فعلی کلاینت قابل شناسایی نیست")
    old_password = str(panel_client.get("password") or "")
    if any(protocol in protocols for protocol in ("trojan", "shadowsocks", "tuic")):
        if not old_password:
            raise RuntimeError("رمز فعلی کلاینت قابل شناسایی نیست")
    old_auth = str(panel_client.get("auth") or "")
    old_private_key = str(panel_client.get("privateKey") or "")
    if protocols.intersection({"wireguard", "amneziawg"}):
        if not old_private_key or not panel_client.get("publicKey"):
            raise RuntimeError("کلیدهای فعلی WireGuard قابل شناسایی نیستند")

    old_links = await xui_get_client_links(email)
    url_protocols = protocols.intersection(
        {"vless", "vmess", "trojan", "shadowsocks", "mtproto", "hysteria", "tuic"}
    )
    if url_protocols and not old_links:
        raise RuntimeError("لینک‌های فعلی از پنل قابل دریافت نیستند؛ عملیات متوقف شد")

    old_payload = _build_panel_client_update_payload(panel_client, email)
    if wireguard_ips:
        old_payload["allowedIPsByInbound"] = wireguard_ips
    new_payload = dict(old_payload)
    new_sub_id = await _panel_generate_uuid()
    while new_sub_id == old_sub_id:
        new_sub_id = await _panel_generate_uuid()
    new_payload["subId"] = new_sub_id

    mtproto_targets = [item for item in targets if item["protocol"] == "mtproto"]
    old_mtproto_secret = str(mtproto_targets[0]["client"].get("secret") or "") if mtproto_targets else ""
    new_mtproto_secret = None
    if mtproto_targets:
        mtproto_settings = mtproto_targets[0]["settings"]
        mtproto_domain = str(
            mtproto_settings.get("fakeTlsDomain") or "www.cloudflare.com"
        ).strip()
        new_mtproto_secret = (
            f"ee{secrets.token_hex(16)}{mtproto_domain.encode('utf-8').hex()}"
        )
        new_payload["secret"] = new_mtproto_secret

    if old_uuid or any(protocol in protocols for protocol in ("vless", "vmess", "tuic")):
        new_payload["id"] = await _panel_generate_uuid()
    if any(protocol in protocols for protocol in ("trojan", "shadowsocks", "tuic")):
        if len(shadowsocks_key_sizes) > 1:
            raise RuntimeError("این کلاینت به Shadowsocks با طول کلیدهای متناقض متصل است")
        if shadowsocks_key_sizes:
            key_size = next(iter(shadowsocks_key_sizes))
            new_payload["password"] = base64.b64encode(
                secrets.token_bytes(key_size)
            ).decode("ascii")
        else:
            new_payload["password"] = (await _panel_generate_uuid()).replace("-", "")
    if "hysteria" in protocols:
        new_payload["auth"] = (await _panel_generate_uuid()).replace("-", "")
    if protocols.intersection({"wireguard", "amneziawg"}):
        new_payload["privateKey"], new_payload["publicKey"] = (
            await _panel_generate_wireguard_keypair()
        )
        new_payload["allowedIPsByInbound"] = wireguard_ips

    secret_specs: List[Tuple[str, str, Optional[str]]] = []
    if old_uuid and protocols.intersection({"vless", "vmess", "tuic"}):
        secret_specs.append(("uuid", old_uuid, new_payload.get("id")))
    if old_password and protocols.intersection({"trojan", "shadowsocks", "tuic"}):
        secret_specs.append(("password", old_password, new_payload.get("password")))
    if old_auth and "hysteria" in protocols:
        secret_specs.append(("auth", old_auth, new_payload.get("auth")))
    if old_mtproto_secret and "mtproto" in protocols:
        secret_specs.append(("mtproto_secret", old_mtproto_secret, new_mtproto_secret))
    if old_private_key and protocols.intersection({"wireguard", "amneziawg"}):
        secret_specs.append(("wireguard_private_key", old_private_key, new_payload.get("privateKey")))

    old_secrets_to_clear = [old_val for _, old_val, _ in secret_specs]
    active_secret_specs = [
        (kind, old_val, new_val)
        for kind, old_val, new_val in secret_specs
        if _link_list_contains_secret(old_links, old_val)
    ]
    old_secrets_seen_in_links = [old_val for _, old_val, _ in active_secret_specs]
    old_uris = _extract_proxy_uri_links(old_links)
    old_secret_uris = [
        uri for uri in old_uris
        if any(_link_list_contains_secret([uri], secret) for secret in old_secrets_to_clear)
    ]

    attempted_ids = []
    old_order_values = {
        id(item): {
            "config_link": item.get("config_link"),
            "sub_link": item.get("sub_link"),
            "updated_at": item.get("updated_at"),
        }
        for item in related_orders
    }
    orders_modified = False
    try:
        for inbound_id in sorted(target_ids):
            attempted_ids.append(inbound_id)
            target = next(item for item in targets if item["id"] == inbound_id)
            target_payload = new_payload
            if target["protocol"] == "mtproto":
                target_payload = dict(new_payload)
                target_payload["secret"] = new_mtproto_secret
            response = await _api_request(
                "POST",
                f"/panel/api/clients/update/{quote(email, safe='')}?inboundIds={inbound_id}",
                json=target_payload,
            )
            if not _panel_success(response):
                raise RuntimeError(
                    f"پنل در به‌روزرسانی اینباند {inbound_id} خطا داد: "
                    f"{(response or {}).get('msg', 'پاسخ نامعتبر')}"
                )

        verified_obj = await _fetch_panel_client(email)
        verified_client = verified_obj["client"]
        if verified_client.get("subId") != new_sub_id:
            raise RuntimeError("subId جدید در پنل تأیید نشد")
        if "id" in new_payload:
            actual_uuid = verified_client.get("uuid") or verified_client.get("id")
            if actual_uuid != new_payload["id"]:
                raise RuntimeError("UUID جدید در پنل تأیید نشد")
        if "password" in new_payload and verified_client.get("password") != new_payload["password"]:
            raise RuntimeError("رمز جدید در پنل تأیید نشد")
        if "privateKey" in new_payload and (
            verified_client.get("privateKey") != new_payload["privateKey"]
            or verified_client.get("publicKey") != new_payload["publicKey"]
        ):
            raise RuntimeError("کلیدهای WireGuard جدید در پنل تأیید نشدند")

        fresh_inbounds = await _api_request("GET", "/panel/api/inbounds/list")
        if not _panel_success(fresh_inbounds) or not isinstance(fresh_inbounds.get("obj"), list):
            raise RuntimeError("تأیید نهایی تنظیمات اینباند از پنل ممکن نشد")
        stale_wg_peer_inbounds: List[int] = []
        for inbound in fresh_inbounds["obj"]:
            if inbound.get("id") not in target_ids:
                continue
            settings = _decode_inbound_settings(inbound)
            matched = [
                item for item in settings.get("clients", [])
                if isinstance(item, dict) and item.get("email") == email
            ]
            if len(matched) != 1:
                raise RuntimeError(f"کلاینت در اینباند {inbound.get('id')} تأیید نشد")
            protocol = str(inbound.get("protocol", "")).lower()
            client = matched[0]
            if protocol in ("vless", "vmess", "tuic") and client.get("id") != new_payload["id"]:
                raise RuntimeError(f"UUID جدید در اینباند {inbound.get('id')} تأیید نشد")
            if protocol in ("trojan", "shadowsocks", "tuic") and client.get("password") != new_payload["password"]:
                raise RuntimeError(f"رمز جدید در اینباند {inbound.get('id')} تأیید نشد")
            if protocol == "hysteria" and client.get("auth") != new_payload["auth"]:
                raise RuntimeError(f"کلید auth جدید در اینباند {inbound.get('id')} تأیید نشد")
            if protocol in ("wireguard", "amneziawg"):
                if (
                    client.get("privateKey") != new_payload["privateKey"]
                    or client.get("publicKey") != new_payload["publicKey"]
                ):
                    raise RuntimeError(f"کلید جدید در اینباند {inbound.get('id')} تأیید نشد")
                wg_peers = settings.get("peers")
                if isinstance(wg_peers, list) and any(
                    isinstance(peer, dict)
                    and (
                        (old_private_key and peer.get("privateKey") == old_private_key)
                        or (old_payload.get("publicKey") and peer.get("publicKey") == old_payload.get("publicKey"))
                    )
                    for peer in wg_peers
                ):
                    stale_wg_peer_inbounds.append(inbound.get("id"))
            if protocol == "mtproto" and client.get("secret") != new_mtproto_secret:
                raise RuntimeError(f"MTProto secret جدید در اینباند {inbound.get('id')} تأیید نشد")

        new_subscription_link = build_sub_link_from_client(email, verified_client)
        if (
            not new_subscription_link
            or _subscription_id_from_link(new_subscription_link) != new_sub_id
        ):
            raise RuntimeError("لینک اشتراک جدید از subId تأییدشده ساخته نشد")

        def _forward_links_settled(candidate_links: Optional[list]) -> bool:
            if url_protocols and not candidate_links:
                return False
            stale_k, _, stale_u = _inspect_links_for_rotation(
                candidate_links, active_secret_specs, old_secret_uris
            )
            return not stale_k and not stale_u

        new_links = await _poll_client_links(email, _forward_links_settled)
        stale_kinds, stale_schemes, stale_uri_schemes = _inspect_links_for_rotation(
            new_links, active_secret_specs, old_secret_uris
        )
        if (url_protocols and not new_links) or stale_kinds or stale_uri_schemes:
            # Verify against the brand-new subId endpoints in case email-keyed /clients/links is cached.
            sub_links = await _fetch_fresh_subscription_links(new_sub_id, new_subscription_link)
            sub_stale_kinds, sub_stale_schemes, sub_stale_uri_schemes = _inspect_links_for_rotation(
                sub_links, active_secret_specs, old_secret_uris
            )
            specs_to_confirm = [
                spec for spec in active_secret_specs
                if (url_protocols and not new_links) or spec[0] in stale_kinds
            ]
            if not specs_to_confirm:
                specs_to_confirm = active_secret_specs
            missing_confirm_kinds = [
                kind for kind, _, new_val in specs_to_confirm
                if not new_val or not _link_list_contains_secret(sub_links, new_val)
            ]
            if (
                sub_links
                and not sub_stale_kinds
                and not sub_stale_uri_schemes
                and not missing_confirm_kinds
            ):
                logger.warning(
                    "Panel /clients/links/%s returned stale links after DB update "
                    "(stale_kinds=%s, stale_schemes=%s, stale_uri_schemes=%s); "
                    "fresh subId (%s) links verified rotated (%s links)",
                    email,
                    stale_kinds,
                    stale_schemes,
                    stale_uri_schemes,
                    new_sub_id,
                    len(sub_links),
                )
                new_links = sub_links
            else:
                logger.error(
                    "Link rotation link-check failed for order #%s (%s): protocols=%s target_ids=%s "
                    "old_links_count=%s new_links_count=%s stale_kinds=%s stale_schemes=%s "
                    "stale_uri_schemes=%s stale_wg_peer_inbounds=%s sub_links_count=%s "
                    "sub_stale_kinds=%s sub_stale_schemes=%s sub_missing_confirm=%s",
                    order_id,
                    email,
                    sorted(protocols),
                    sorted(target_ids),
                    len(old_links or []),
                    len(new_links or []),
                    stale_kinds,
                    stale_schemes,
                    stale_uri_schemes,
                    stale_wg_peer_inbounds,
                    len(sub_links),
                    sub_stale_kinds,
                    sub_stale_schemes,
                    missing_confirm_kinds,
                )
                if url_protocols and not new_links:
                    raise RuntimeError("لینک‌های جدید از پنل دریافت نشدند")
                raise RuntimeError("بعضی لینک‌های قبلی هنوز فعال هستند")

        for related_order in related_orders:
            related_order["config_link"] = new_subscription_link
            related_order["sub_link"] = new_subscription_link
            related_order["updated_at"] = now_tehran_iso()
        orders_modified = True
        if not save_json(DB_FILES["orders"], orders):
            raise RuntimeError("لینک جدید پنل ذخیره نشد؛ تغییرات در حال بازگردانی است")

    except Exception as operation_error:
        if orders_modified:
            for related_order in related_orders:
                previous = old_order_values[id(related_order)]
                for field, value in previous.items():
                    if value is None:
                        related_order.pop(field, None)
                    else:
                        related_order[field] = value
            if not save_json(DB_FILES["orders"], orders):
                logger.critical('Failed to save the previous order link after the operation failed')

        rollback_errors = []
        for inbound_id in reversed(attempted_ids):
            target = next(item for item in targets if item["id"] == inbound_id)
            rollback_payload = old_payload
            if target["protocol"] == "mtproto":
                rollback_payload = dict(old_payload)
                rollback_payload["secret"] = target["client"].get("secret", "")
            rollback = await _api_request(
                "POST",
                f"/panel/api/clients/update/{quote(email, safe='')}?inboundIds={inbound_id}",
                json=rollback_payload,
            )
            if not _panel_success(rollback):
                rollback_errors.append(inbound_id)
        if attempted_ids and not rollback_errors:
            try:
                restored_obj = await _fetch_panel_client(email)
                restored_client = restored_obj["client"]
                restored_uuid = restored_client.get("uuid") or restored_client.get("id")
                if (
                    restored_client.get("subId") != old_payload["subId"]
                    or restored_uuid != old_payload["id"]
                    or restored_client.get("password") != old_payload["password"]
                    or restored_client.get("privateKey") != old_payload["privateKey"]
                    or restored_client.get("publicKey") != old_payload["publicKey"]
                ):
                    rollback_errors.append("client-record")

                restored_inbounds = await _api_request("GET", "/panel/api/inbounds/list")
                if not _panel_success(restored_inbounds) or not isinstance(
                    restored_inbounds.get("obj"), list
                ):
                    rollback_errors.append("inbound-verification")
                else:
                    restored_by_id = {
                        inbound.get("id"): inbound
                        for inbound in restored_inbounds["obj"]
                        if isinstance(inbound, dict)
                    }
                    for inbound_id in attempted_ids:
                        inbound = restored_by_id.get(inbound_id)
                        if not inbound:
                            rollback_errors.append(inbound_id)
                            continue
                        settings = _decode_inbound_settings(inbound)
                        restored_matches = [
                            item for item in settings.get("clients", [])
                            if isinstance(item, dict) and item.get("email") == email
                        ]
                        expected = next(
                            item["client"] for item in targets if item["id"] == inbound_id
                        )
                        protocol = next(
                            item["protocol"] for item in targets if item["id"] == inbound_id
                        )
                        if len(restored_matches) != 1:
                            rollback_errors.append(inbound_id)
                            continue
                        restored = restored_matches[0]
                        credential_fields = []
                        if protocol in ("vless", "vmess", "tuic"):
                            credential_fields.append("id")
                        if protocol in ("trojan", "shadowsocks", "tuic"):
                            credential_fields.append("password")
                        if protocol == "hysteria":
                            credential_fields.append("auth")
                        if protocol == "mtproto":
                            credential_fields.append("secret")
                        if protocol in ("wireguard", "amneziawg"):
                            credential_fields.extend(("privateKey", "publicKey"))
                        if any(restored.get(field) != expected.get(field) for field in credential_fields):
                            rollback_errors.append(inbound_id)

                if old_links:
                    new_secrets_generated = [
                        val for val in (
                            new_payload.get("id") if new_payload.get("id") != old_payload.get("id") else None,
                            new_payload.get("password") if new_payload.get("password") != old_payload.get("password") else None,
                            new_payload.get("auth") if new_payload.get("auth") != old_payload.get("auth") else None,
                            new_mtproto_secret if new_mtproto_secret and new_mtproto_secret != old_mtproto_secret else None,
                            new_payload.get("privateKey") if new_payload.get("privateKey") != old_payload.get("privateKey") else None,
                        )
                        if val
                    ]

                    def _rollback_links_settled(candidate_links: Optional[list]) -> bool:
                        if not candidate_links:
                            return False
                        leaked = any(
                            _link_list_contains_secret(candidate_links, secret)
                            for secret in new_secrets_generated
                        )
                        missing_old = any(
                            not _link_list_contains_secret(candidate_links, secret)
                            for secret in old_secrets_seen_in_links
                        )
                        return not leaked and not missing_old

                    restored_links = await _poll_client_links(
                        email, _rollback_links_settled, delays=(0.0, 0.5, 0.9, 1.2)
                    )
                    if not _rollback_links_settled(restored_links):
                        rollback_errors.append("subscription-links")
            except Exception as rollback_verification_error:
                logger.error(
                    'Panel restore confirmation failed for client %s: %s',
                    email,
                    rollback_verification_error,
                    exc_info=True,
                )
                rollback_errors.append("verification-error")
        if rollback_errors:
            logger.critical(
                'Failed to restore client link rotation for %s; inbounds requiring review: %s',
                email,
                rollback_errors,
                exc_info=True,
            )
            raise RuntimeError(
                f"{operation_error}; بازگردانی پنل برای اینباندهای {rollback_errors} ناموفق بود"
            ) from operation_error
        raise RuntimeError(f"{operation_error}; تغییرات پنل بازگردانی شد") from operation_error

    invalidate_client_links_cache(email=email)
    return new_subscription_link, new_links or []


# ═══════════════════════════════════════════════════════════════════════════
# فاز ۱: وضعیت آنلاین، آخرین اتصال، IPهای متصل، HWID و آپدیت کامل کلاینت
# ═══════════════════════════════════════════════════════════════════════════

_ONLINE_CLIENTS_CACHE: Dict[str, Any] = {"data": None, "time": 0.0}
_LAST_ONLINE_CACHE: Dict[str, Any] = {"data": None, "time": 0.0}
_ONLINE_CACHE_TTL = 8.0


def invalidate_client_links_cache(
    email: Optional[str] = None,
    user_id: Optional[int] = None,
) -> None:
    """Clear cached client subscription/config links matching email or user_id."""
    if not email and user_id is None:
        CONFIG_LINKS_CACHE.clear()
        return
    clean_email = str(email or "").strip()
    for cached_order_id in list(CONFIG_LINKS_CACHE):
        entry = CONFIG_LINKS_CACHE.get(cached_order_id) or {}
        cached_email = str(entry.get("email") or "").strip()
        cached_order = orders.get(str(cached_order_id), orders.get(cached_order_id))
        order_email = str((cached_order or {}).get("email") or "").strip()
        order_uid = (cached_order or {}).get("user_id")
        if (
            (clean_email and (cached_email == clean_email or order_email == clean_email))
            or (user_id is not None and order_uid == user_id)
        ):
            CONFIG_LINKS_CACHE.pop(cached_order_id, None)


def invalidate_panel_caches(
    email: Optional[str] = None,
    user_id: Optional[int] = None,
) -> None:
    """Clear short-lived panel caches after mutating client/inbound state."""
    INBOUND_CACHE["loaded"] = False
    INBOUND_CACHE["time"] = 0.0
    _ONLINE_CLIENTS_CACHE["time"] = 0.0
    _LAST_ONLINE_CACHE["time"] = 0.0
    if email or user_id is not None:
        invalidate_client_links_cache(email=email, user_id=user_id)


def _normalize_timestamp_ms(raw: Any) -> int:
    """Convert raw epoch timestamp (seconds or milliseconds) to milliseconds."""
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return 0
    if val <= 0:
        return 0
    if val < 10_000_000_000:
        val *= 1000
    # Ignore invalid pre-2020 timestamps
    if val < 1_577_836_800_000:
        return 0
    return val


async def xui_get_online_clients(force_refresh: bool = False) -> Optional[List[str]]:
    """Fetch currently active online client emails from 3X-UI."""
    if not SENAI_PANEL_ENABLED:
        return None
    now = time.time()
    if (
        not force_refresh
        and _ONLINE_CLIENTS_CACHE["data"] is not None
        and (now - _ONLINE_CLIENTS_CACHE["time"]) < _ONLINE_CACHE_TTL
    ):
        return list(_ONLINE_CLIENTS_CACHE["data"])

    for path in ("/panel/api/clients/onlines", "/panel/api/inbounds/onlines"):
        status, data, is_net_err = await _api_request_detailed(
            "POST",
            path,
            timeout=aiohttp.ClientTimeout(total=8),
        )
        if is_net_err:
            continue
        if status == 200 and isinstance(data, dict) and data.get("success"):
            obj = data.get("obj")
            emails: List[str] = []
            if isinstance(obj, list):
                for item in obj:
                    if isinstance(item, str) and item.strip():
                        emails.append(item.strip())
                    elif isinstance(item, dict):
                        em = str(item.get("email") or "").strip()
                        if em:
                            emails.append(em)
            _ONLINE_CLIENTS_CACHE["data"] = emails
            _ONLINE_CLIENTS_CACHE["time"] = time.time()
            return list(emails)
        if status not in (404, 405):
            break
    return None


async def xui_get_last_online_map(force_refresh: bool = False) -> Optional[Dict[str, int]]:
    """Fetch {email: last_online_ms} map from 3X-UI panel."""
    if not SENAI_PANEL_ENABLED:
        return None
    now = time.time()
    if (
        not force_refresh
        and _LAST_ONLINE_CACHE["data"] is not None
        and (now - _LAST_ONLINE_CACHE["time"]) < _ONLINE_CACHE_TTL
    ):
        return dict(_LAST_ONLINE_CACHE["data"])

    for path in ("/panel/api/inbounds/lastOnline", "/panel/api/clients/lastOnline"):
        status, data, is_net_err = await _api_request_detailed(
            "POST",
            path,
            timeout=aiohttp.ClientTimeout(total=8),
        )
        if is_net_err:
            continue
        if status == 200 and isinstance(data, dict) and data.get("success"):
            obj = data.get("obj")
            result: Dict[str, int] = {}
            if isinstance(obj, dict):
                for em, ts in obj.items():
                    ms = _normalize_timestamp_ms(ts)
                    if em and ms > 0:
                        result[str(em).strip()] = ms
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, dict):
                        em = str(item.get("email") or "").strip()
                        ms = _normalize_timestamp_ms(item.get("lastOnline") or item.get("last_online"))
                        if em and ms > 0:
                            result[em] = ms
            _LAST_ONLINE_CACHE["data"] = result
            _LAST_ONLINE_CACHE["time"] = time.time()
            return dict(result)
        if status not in (404, 405):
            break
    return None


async def xui_get_client_online_status(
    email: str,
    traffic_data: Optional[dict] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Return {'is_online': bool, 'last_online_ms': int} without failing callers."""
    clean_email = str(email or "").strip()
    if not clean_email or not SENAI_PANEL_ENABLED:
        return {"is_online": False, "last_online_ms": 0}

    is_online = False
    last_online_ms = 0
    if isinstance(traffic_data, dict):
        last_online_ms = _normalize_timestamp_ms(
            traffic_data.get("lastOnline") or traffic_data.get("last_online")
        )

    try:
        onlines = await xui_get_online_clients(force_refresh=force_refresh)
        if isinstance(onlines, list):
            lower_target = clean_email.lower()
            is_online = any(em.lower() == lower_target for em in onlines)
    except Exception as e:
        logger.debug(f"Online client check skipped for {clean_email}: {e}")

    if not is_online and last_online_ms <= 0:
        try:
            last_map = await xui_get_last_online_map(force_refresh=force_refresh)
            if isinstance(last_map, dict):
                last_online_ms = _normalize_timestamp_ms(last_map.get(clean_email))
                if last_online_ms <= 0:
                    lower_target = clean_email.lower()
                    for k, v in last_map.items():
                        if k.lower() == lower_target:
                            last_online_ms = v
                            break
        except Exception as e:
            logger.debug(f"lastOnline check skipped for {clean_email}: {e}")

    return {"is_online": is_online, "last_online_ms": last_online_ms}


def _parse_client_ips_obj(obj: Any) -> List[str]:
    """Normalize clientIps API payload (string, JSON string, or list) into clean unique items."""
    if obj is None:
        return []
    raw_items: List[str] = []
    if isinstance(obj, str):
        text = obj.strip()
        if not text or text.lower() == "no ip record":
            return []
        if text.startswith("[") and text.endswith("]"):
            try:
                loaded = json.loads(text)
                if isinstance(loaded, list):
                    return _parse_client_ips_obj(loaded)
            except Exception:
                pass
        for part in text.replace("\r", "\n").replace(",", "\n").split("\n"):
            cleaned = part.strip()
            if cleaned and cleaned.lower() != "no ip record":
                raw_items.append(cleaned)
    elif isinstance(obj, list):
        for entry in obj:
            if isinstance(entry, str):
                cleaned = entry.strip()
                if cleaned and cleaned.lower() != "no ip record":
                    raw_items.append(cleaned)
            elif isinstance(entry, dict):
                ip_val = str(entry.get("ip") or entry.get("addr") or entry.get("address") or "").strip()
                if ip_val:
                    raw_items.append(ip_val)
    elif isinstance(obj, dict):
        return _parse_client_ips_obj(obj.get("ips") or list(obj.values()))

    seen = set()
    unique: List[str] = []
    for item in raw_items:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


async def xui_get_client_ips(email: str) -> Optional[List[str]]:
    """Fetch logged IP addresses connected to `email`, or None if unsupported/error."""
    clean_email = str(email or "").strip()
    if not clean_email or not SENAI_PANEL_ENABLED:
        return None
    encoded_email = quote(clean_email, safe="")
    candidates = (
        ("POST", f"/panel/api/inbounds/clientIps/{encoded_email}"),
        ("POST", f"/panel/api/clients/ips/{encoded_email}"),
        ("GET", f"/panel/api/inbounds/clientIps/{encoded_email}"),
    )
    for method, path in candidates:
        status, data, is_net_err = await _api_request_detailed(
            method,
            path,
            timeout=aiohttp.ClientTimeout(total=10),
        )
        if is_net_err:
            return None
        if status == 200 and isinstance(data, dict) and data.get("success"):
            return _parse_client_ips_obj(data.get("obj"))
        if status not in (404, 405):
            return None
    return None


async def xui_clear_client_ips(email: str) -> bool:
    """Clear stored IP connection logs for `email` to unlock IP limit."""
    clean_email = str(email or "").strip()
    if not clean_email or not SENAI_PANEL_ENABLED:
        return False
    encoded_email = quote(clean_email, safe="")
    for path in (
        f"/panel/api/inbounds/clearClientIps/{encoded_email}",
        f"/panel/api/clients/clearIps/{encoded_email}",
    ):
        status, data, is_net_err = await _api_request_detailed(
            "POST",
            path,
            timeout=aiohttp.ClientTimeout(total=10),
        )
        if is_net_err:
            return False
        if status == 200 and isinstance(data, dict) and data.get("success"):
            return True
        if status not in (404, 405):
            return False
    return False


async def xui_get_client_hwids(email: str) -> Optional[List[dict]]:
    """List registered HWID devices for a client, or None if panel does not support HWID API."""
    clean_email = str(email or "").strip()
    if not clean_email or not SENAI_PANEL_ENABLED:
        return None
    encoded_email = quote(clean_email, safe="")
    status, data, is_net_err = await _api_request_detailed(
        "POST",
        f"/panel/api/clients/hwids/{encoded_email}",
        timeout=aiohttp.ClientTimeout(total=10),
    )
    if is_net_err or status in (404, 405) or status != 200:
        return None
    if not isinstance(data, dict) or not data.get("success"):
        return None
    obj = data.get("obj")
    if not obj:
        return []
    if not isinstance(obj, list):
        return []

    devices: List[dict] = []
    for entry in obj:
        if not isinstance(entry, dict):
            continue
        device_id_val = str(
            entry.get("hwid")
            or entry.get("fingerprint")
            or entry.get("deviceId")
            or entry.get("id")
            or ""
        ).strip()
        devices.append({
            "id": entry.get("id"),
            "hwid": device_id_val,
            "userAgent": str(entry.get("userAgent") or "").strip(),
            "deviceOs": str(entry.get("deviceOs") or "").strip(),
            "osVersion": str(entry.get("osVersion") or "").strip(),
            "deviceModel": str(entry.get("deviceModel") or "").strip(),
            "firstSeen": _normalize_timestamp_ms(entry.get("firstSeen")),
            "lastSeen": _normalize_timestamp_ms(entry.get("lastSeen")),
        })
    return devices


async def xui_delete_client_hwid(email: str, hwid_id: Any) -> bool:
    """Delete a single registered HWID entry for `email`."""
    clean_email = str(email or "").strip()
    if not clean_email or hwid_id is None or not SENAI_PANEL_ENABLED:
        return False
    encoded_email = quote(clean_email, safe="")
    safe_hwid = quote(str(hwid_id), safe="")
    status, data, is_net_err = await _api_request_detailed(
        "DELETE",
        f"/panel/api/clients/hwids/{encoded_email}/{safe_hwid}",
        timeout=aiohttp.ClientTimeout(total=10),
    )
    if is_net_err or status != 200:
        return False
    return bool(isinstance(data, dict) and data.get("success"))


async def xui_clear_client_hwids(email: str) -> bool:
    """Clear all registered HWID device bindings for `email`."""
    clean_email = str(email or "").strip()
    if not clean_email or not SENAI_PANEL_ENABLED:
        return False
    encoded_email = quote(clean_email, safe="")
    status, data, is_net_err = await _api_request_detailed(
        "DELETE",
        f"/panel/api/clients/hwids/{encoded_email}",
        timeout=aiohttp.ClientTimeout(total=10),
    )
    if is_net_err or status != 200:
        return False
    return bool(isinstance(data, dict) and data.get("success"))


def _build_resilient_client_payload(client: dict, email: str) -> dict:
    """Build complete client update payload while tolerating older 3X-UI schemas."""
    try:
        return _build_panel_client_update_payload(client, email)
    except RuntimeError:
        uuid_value = client.get("uuid")
        if not isinstance(uuid_value, str) or not uuid_value:
            candidate = client.get("id")
            uuid_value = candidate if isinstance(candidate, str) else ""
        payload = {
            "id": uuid_value,
            "security": client.get("security", ""),
            "password": client.get("password", ""),
            "flow": client.get("flow", ""),
            "auth": client.get("auth", ""),
            "privateKey": client.get("privateKey", ""),
            "publicKey": client.get("publicKey", ""),
            "allowedIPs": _as_allowed_ips(client.get("allowedIPs")),
            "preSharedKey": client.get("preSharedKey", ""),
            "keepAlive": client.get("keepAlive", 0),
            "forwardedPorts": client.get("forwardedPorts", ""),
            "secret": client.get("secret", ""),
            "adTag": client.get("adTag", ""),
            "email": email,
            "limitIp": client.get("limitIp", 0),
            "limitHwid": client.get("limitHwid", 0),
            "totalGB": client.get("totalGB", 0),
            "expiryTime": client.get("expiryTime", 0),
            "enable": client.get("enable", True),
            "tgId": client.get("tgId", 0),
            "subId": client.get("subId", "") or email,
            "group": client.get("group", ""),
            "comment": client.get("comment", ""),
            "reset": client.get("reset", 0),
            "resetDay": client.get("resetDay", 0),
            "resetWeekday": client.get("resetWeekday", 0),
            "resetMax": client.get("resetMax", 0),
            "trafficReset": client.get("trafficReset", "never"),
            "trafficResetDay": client.get("trafficResetDay", 1),
            "resetStrategy": client.get("resetStrategy", "no_reset"),
        }
        if "created_at" in client or "createdAt" in client:
            payload["created_at"] = client.get("created_at", client.get("createdAt", 0))
        reverse = client.get("reverse")
        if isinstance(reverse, str):
            try:
                reverse = json.loads(reverse)
            except Exception:
                reverse = None
        if isinstance(reverse, dict):
            payload["reverse"] = reverse
        return payload


async def xui_update_client_fields(email: str, updates: Dict[str, Any]) -> Tuple[bool, str]:
    """Safely update specific client fields while preserving all existing panel credentials."""
    clean_email = str(email or "").strip()
    if not clean_email or not SENAI_PANEL_ENABLED:
        return False, "Panel is disabled or email is empty"

    try:
        try:
            obj = await _fetch_panel_client(clean_email)
            client = obj["client"]
        except RuntimeError:
            client = await xui_get_client_info(clean_email)
            if not isinstance(client, dict) or not client:
                return False, "کلاینت در پنل یافت نشد"

        payload = _build_resilient_client_payload(client, clean_email)
        for key, value in (updates or {}).items():
            payload[key] = value

        response = await _api_request(
            "POST",
            f"/panel/api/clients/update/{quote(clean_email, safe='')}",
            json=payload,
            timeout=aiohttp.ClientTimeout(total=15),
        )
        if _panel_success(response):
            invalidate_panel_caches()
            return True, ""
        err_msg = str((response or {}).get("msg") or "پاسخ نامعتبر از پنل")
        return False, err_msg
    except Exception as e:
        logger.error(f"❌ Error in xui_update_client_fields for {clean_email}: {e}")
        return False, str(e)


__all__ = [
    # State & Timers
    "LOGIN_TIMEOUT",
    "API_TIMEOUT",
    "COOKIE_TTL",
    "CSRF_TTL",
    "INBOUND_CACHE_TTL",
    "LOGIN_LOCK",
    "INBOUND_LOCK",
    "HTTP_SESSION",
    "CONNECTOR",
    "SENAI_COOKIE",
    "COOKIE_TIME",
    "SENAI_CSRF",
    "CSRF_TIME",
    "INBOUND_CACHE",
    "PANEL_SUB_PATH",
    "PANEL_SUB_URI",
    "PANEL_COMPUTED_SUB_BASE_URL",
    "panel_semaphore",
    "PanelRateLimiter",
    "panel_rate_limiter",
    # Sub URL helpers
    "_is_auto_sub_url",
    "get_sub_base_url",
    "ensure_sub_base_url",
    "_get_base_url",
    # Session & Auth
    "_ensure_session",
    "init_http_session",
    "close_http_session",
    "_get_cookie_from_session",
    "_do_login",
    "xui_login",
    "xui_get_csrf_token",
    "_api_request",
    # Sub Settings & Inbounds
    "xui_sync_sub_settings",
    "xui_get_inbounds",
    "get_inbound_display_names",
    "get_user_inbound",
    "filter_valid_inbounds",
    "normalize_inbound_ids",
    "resolve_order_inbounds",
    "get_order_admin_ip_cap",
    "get_order_admin_hwid_cap",
    "match_order_category_by_inbounds",
    "invalidate_client_links_cache",
    "invalidate_panel_caches",
    "reset_panel_rate_limits",
    # Client CRUD & Traffic
    "xui_create_client_with_inbound",
    "xui_get_client_info",
    "xui_delete_client",
    "extract_email_from_sub_link",
    "build_sub_link_from_client",
    "get_order_client_email",
    "find_email_by_sub_id",
    "xui_get_client_traffic",
    "get_client_inbounds",
    "xui_detach_inbounds",
    "xui_attach_inbounds",
    "xui_reset_client_traffic",
    "xui_get_online_clients",
    "xui_get_last_online_map",
    "xui_get_client_online_status",
    "xui_get_client_ips",
    "xui_clear_client_ips",
    "xui_get_client_hwids",
    "xui_delete_client_hwid",
    "xui_clear_client_hwids",
    "xui_update_client_fields",
    "test_panel_connection",
    "get_panel_status",
    "xui_get_client_links",
    # Identity Rotation
    "_panel_success",
    "_panel_generate_uuid",
    "_panel_generate_wireguard_keypair",
    "_subscription_id_from_link",
    "_as_allowed_ips",
    "_build_panel_client_update_payload",
    "_fetch_panel_client",
    "_decode_inbound_settings",
    "_rotate_panel_client_identity",
]
