"""
services/ai_service.py
----------------------
سرویس هوش مصنوعی گوگل جیمینای (Gemini)، حافظه مکالمه کاربران و مدیریت محدودیت‌های استفاده
"""

import os
import json
import time
import hashlib
import asyncio
import logging
from datetime import datetime
from typing import Optional, List, Dict, Any, Tuple, Union

import aiohttp

from config import (
    GEMINI_API_KEY,
    GEMINI_ENABLED,
    GEMINI_MODEL,
    GEMINI_TEMPERATURE,
    GEMINI_MAX_TOKENS,
    GEMINI_DAILY_LIMIT,
)
from db_storage import DATA_DIR, DB_FILES, save_json
from database import users, configs_pool, save_all, TEHRAN_TZ, now_tehran, now_tehran_iso
from core.save_scheduler import schedule_save, schedule_file_save
from user_manager import get_user

logger = logging.getLogger(__name__)

gemini_client = None
gemini_error_message = None
AI_FEATURE_ENABLED = True
user_ai_requests: Dict[Any, Any] = {}
_gemini_http_session: Optional[aiohttp.ClientSession] = None


async def get_gemini_http_session() -> aiohttp.ClientSession:
    """دریافت یا ساخت ClientSession مشترک و ترد/لوپ-ایمن برای درخواست‌های Gemini"""
    global _gemini_http_session
    current_loop = asyncio.get_running_loop()
    if _gemini_http_session is not None:
        session_loop = getattr(_gemini_http_session, "_loop", None)
        if _gemini_http_session.closed or (session_loop is not None and session_loop is not current_loop):
            if not _gemini_http_session.closed:
                try:
                    await _gemini_http_session.close()
                except Exception:
                    pass
            _gemini_http_session = None

    if _gemini_http_session is None:
        connector = aiohttp.TCPConnector(limit=15, limit_per_host=10, ttl_dns_cache=300)
        _gemini_http_session = aiohttp.ClientSession(connector=connector)
    return _gemini_http_session


async def close_gemini_http_session() -> None:
    """بستن تمیز ClientSession مشترک Gemini هنگام خاموشی ربات"""
    global _gemini_http_session
    if _gemini_http_session is not None:
        try:
            if not _gemini_http_session.closed:
                await _gemini_http_session.close()
        except Exception:
            pass
        finally:
            _gemini_http_session = None

MIN_GEMINI_CACHE_CHARS = 4096
GEMINI_PROMPT_CACHE = {
    "fingerprint": None,
    "name": None,
    "expires_at": 0.0,
    "retry_after": 0.0,
    "disabled": False,
    "entries": {},
}
GEMINI_PROMPT_CACHE_LOCK = asyncio.Lock()


def _normalize_tehran_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TEHRAN_TZ)
    return dt


def get_gemini_client():
    global gemini_client
    return gemini_client


def set_gemini_client(client):
    global gemini_client
    gemini_client = client


def get_ai_button_enabled() -> bool:
    global AI_FEATURE_ENABLED
    return AI_FEATURE_ENABLED


def set_ai_button_enabled(enabled: bool):
    global AI_FEATURE_ENABLED
    AI_FEATURE_ENABLED = bool(enabled)
    import sys
    for mod_name in ("main", "routers.admin_ai", "routers.ai_assistant", "routers.ai_purchase_advisor"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "AI_FEATURE_ENABLED"):
            setattr(mod, "AI_FEATURE_ENABLED", AI_FEATURE_ENABLED)


async def get_gemini_prompt_cache(session: aiohttp.ClientSession, system_prompt: str) -> Optional[str]:
    """Create and reuse Gemini's server-side cache when the system prompt meets the size threshold."""
    if not system_prompt or len(system_prompt) < MIN_GEMINI_CACHE_CHARS:
        return None

    fingerprint = hashlib.sha256(
        f"{GEMINI_MODEL}\0{system_prompt}".encode("utf-8")
    ).hexdigest()
    entries = GEMINI_PROMPT_CACHE.setdefault("entries", {})
    now = time.monotonic()
    cached_entry = entries.get(fingerprint)
    if isinstance(cached_entry, dict):
        if cached_entry.get("name") and cached_entry.get("expires_at", 0.0) > now:
            return cached_entry["name"]
        if cached_entry.get("disabled") or cached_entry.get("retry_after", 0.0) > now:
            return None

    async with GEMINI_PROMPT_CACHE_LOCK:
        entries = GEMINI_PROMPT_CACHE.setdefault("entries", {})
        now = time.monotonic()
        cached_entry = entries.get(fingerprint)
        if isinstance(cached_entry, dict):
            if cached_entry.get("name") and cached_entry.get("expires_at", 0.0) > now:
                return cached_entry["name"]
            if cached_entry.get("disabled") or cached_entry.get("retry_after", 0.0) > now:
                return None

        cache_url = "https://generativelanguage.googleapis.com/v1beta/cachedContents"
        headers = {"x-goog-api-key": GEMINI_API_KEY}

        def _store_entry(entry_data: dict) -> None:
            if len(entries) >= 8 and fingerprint not in entries:
                oldest_key = next(iter(entries))
                entries.pop(oldest_key, None)
            entries[fingerprint] = entry_data
            GEMINI_PROMPT_CACHE.update({
                "fingerprint": fingerprint,
                "name": entry_data.get("name"),
                "expires_at": entry_data.get("expires_at", 0.0),
                "retry_after": entry_data.get("retry_after", 0.0),
                "disabled": entry_data.get("disabled", False),
            })

        try:
            async with session.post(
                cache_url,
                headers=headers,
                json={
                    "model": f"models/{GEMINI_MODEL}",
                    "displayName": "velorabot-system-prompt",
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "ttl": "3600s",
                },
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if 200 <= response.status < 300:
                    cache_data = await response.json()
                    cache_name = cache_data.get("name") if isinstance(cache_data, dict) else None
                    if cache_name:
                        _store_entry({
                            "name": cache_name,
                            "expires_at": time.monotonic() + 3500,
                            "retry_after": 0.0,
                            "disabled": False,
                        })
                        logger.info('✅ Server-side caching for the main Gemini prompt enabled')
                        return cache_name
                    logger.warning('⚠️ Gemini cache was created, but the response contained no cache ID')
                    _store_entry({
                        "name": None,
                        "expires_at": 0.0,
                        "retry_after": time.monotonic() + 300,
                        "disabled": False,
                    })
                else:
                    logger.warning(
                        '⚠️ Failed to create Gemini prompt cache (HTTP %s); continuing this request with a regular prompt',
                        response.status,
                    )
                    _store_entry({
                        "name": None,
                        "expires_at": 0.0,
                        "retry_after": time.monotonic() + 300,
                        "disabled": response.status in (400, 401, 403, 404, 422),
                    })
        except (asyncio.TimeoutError, aiohttp.ClientError, json.JSONDecodeError) as error:
            logger.warning('⚠️ Failed to create prompt cache: %s', error)
            _store_entry({
                "name": None,
                "expires_at": 0.0,
                "retry_after": time.monotonic() + 60,
                "disabled": False,
            })
    return None


class GeminiClient:
    
    def __init__(self, api_key: str, model: str):
        self.api_key = api_key
        self.model = model
        self.base_url = "https://generativelanguage.googleapis.com/v1beta"
    
    async def test_connection(self) -> Dict:
        """تست اتصال به Gemini API"""
        try:
            url = f"{self.base_url}/models"
            headers = {"x-goog-api-key": self.api_key}
            session = await get_gemini_http_session()
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as response:
                if response.status == 200:
                    data = await response.json()
                    models = data.get('models', [])
                    gemini_models = [m['name'].split('/')[-1] for m in models if 'gemini' in m['name']]
                    
                    if self.model in gemini_models:
                        return {'success': True, 'message': 'مدل موجود است'}
                    else:
                        return {'success': False, 'error': f'مدل {self.model} یافت نشد', 'available': gemini_models[:5]}
                else:
                    text = await response.text()
                    return {'success': False, 'error': f"HTTP {response.status}: {text[:100]}"}
        except Exception as e:
            return {'success': False, 'error': str(e)}
    
    async def chat(
        self,
        user_message: str,
        user_id: int = None,
        username: str = None,
        retry: int = 2,
        lang: Optional[str] = None,
    ) -> str:
        """ارسال درخواست از مسیر مشترک AI با cache و ردکردن پاسخ ناقص."""
        from routers.ai_assistant import get_ai_response, build_ai_user_database_context
        user_context = ""
        if user_id:
            user_context = build_ai_user_database_context(user_id, user_message)
        return await get_ai_response(
            user_message,
            user_id,
            username,
            user_context=user_context,
            lang=lang,
        )


class ConversationMemory:
    """مدیریت حافظه مکالمه برای هر کاربر با محدودیت کانتکس و انقضای روزانه"""

    STORAGE_KEY = "ai_conversation_memory"
    DATE_KEY = "ai_conversation_memory_date"
    MAX_HISTORY_MESSAGES = 4
    MAX_MESSAGE_CHARS = 350
    MAX_CONTEXT_CHARS = 1200

    def __init__(self):
        self.memories = {}
        self.last_activity = {}

    @staticmethod
    def _today_str() -> str:
        return now_tehran().date().isoformat()

    def _history_date(self, user: Any, history: list) -> Optional[str]:
        if isinstance(user, dict) and user.get(self.DATE_KEY):
            return str(user.get(self.DATE_KEY))[:10]
        if history and isinstance(history[-1], dict):
            ts = str(history[-1].get('timestamp') or '').strip()
            if len(ts) >= 10 and ts[4:5] == '-' and ts[7:8] == '-':
                return ts[:10]
        return None

    def _load_history(self, user_id: int) -> list:
        today = self._today_str()
        user = users.get(str(user_id), {})
        if user_id not in self.memories:
            history = user.get(self.STORAGE_KEY, []) if isinstance(user, dict) else []
            self.memories[user_id] = history if isinstance(history, list) else []

        history = self.memories[user_id]
        if history:
            mem_date = self._history_date(user, history)
            if mem_date and mem_date != today:
                self.clear(user_id)
                return []
        return history

    def _persist_history(self, user_id: int) -> bool:
        user = users.get(str(user_id))
        if not isinstance(user, dict):
            user = get_user(user_id)
        history = self.memories.get(user_id, [])[-20:]
        self.memories[user_id] = history
        if history:
            user[self.STORAGE_KEY] = history
            user[self.DATE_KEY] = self._today_str()
        else:
            user.pop(self.STORAGE_KEY, None)
            user.pop(self.DATE_KEY, None)
        schedule_file_save('users', delay=2.0)
        return True
    
    def add_message(self, user_id: int, role: str, content: str):
        """اضافه کردن و ذخیره دائمی پیام مکالمه کاربر"""
        history = self._load_history(user_id)
        trimmed = str(content or "").strip()
        if len(trimmed) > self.MAX_MESSAGE_CHARS:
            trimmed = trimmed[:self.MAX_MESSAGE_CHARS - 3].rstrip() + "..."
        history.append({
            'role': role,  # 'user' یا 'assistant'
            'content': trimmed,
            'timestamp': now_tehran_iso()
        })
        if len(history) > 20:
            del history[:-20]
        self.last_activity[user_id] = now_tehran()
        self._persist_history(user_id)
    
    def get_history(self, user_id: int) -> list:
        """دریافت تاریخچه کامل و ماندگار مکالمه کاربر"""
        history = self._load_history(user_id)
        if history and user_id not in self.last_activity:
            try:
                self.last_activity[user_id] = _normalize_tehran_dt(
                    datetime.fromisoformat(str(history[-1].get('timestamp')))
                )
            except (TypeError, ValueError):
                self.last_activity[user_id] = now_tehran()
        return history

    def get_turns(self, user_id: int, max_messages: Optional[int] = None) -> List[Dict[str, str]]:
        """Return bounded chronological multi-turn history formatted as Gemini user/model turns."""
        history = self.get_history(user_id)
        if not history:
            return []
        limit = max_messages if max_messages is not None else self.MAX_HISTORY_MESSAGES
        recent = history[-limit:] if limit > 0 else history

        total_len = 0
        selected_rev: List[Dict[str, str]] = []
        for msg in reversed(recent):
            if not isinstance(msg, dict):
                continue
            role = "user" if msg.get('role') == 'user' else "model"
            msg_text = str(msg.get('content', '')).strip()
            if not msg_text:
                continue
            if len(msg_text) > self.MAX_MESSAGE_CHARS:
                msg_text = msg_text[:self.MAX_MESSAGE_CHARS - 3].rstrip() + "..."
            if selected_rev and total_len + len(msg_text) > self.MAX_CONTEXT_CHARS:
                break
            selected_rev.append({"role": role, "text": msg_text})
            total_len += len(msg_text)

        merged: List[Dict[str, str]] = []
        for turn in reversed(selected_rev):
            if merged and merged[-1]["role"] == turn["role"]:
                merged[-1]["text"] += "\n" + turn["text"]
            else:
                merged.append(turn)
        return merged
    
    def get_context(self, user_id: int, max_messages: Optional[int] = None) -> str:
        """دریافت متن کوتاه مکالمه برای ارسال به AI با اولویت جدیدترین پیام‌ها"""
        history = self.get_history(user_id)
        if not history:
            return ""
        limit = max_messages if max_messages is not None else self.MAX_HISTORY_MESSAGES
        recent = history[-limit:] if limit > 0 else history

        header = "تاریخچه مکالمه:"
        total_len = len(header)
        selected_rev = []
        for msg in reversed(recent):
            role = "کاربر" if msg.get('role') == 'user' else "دستیار"
            msg_text = str(msg.get('content', '')).strip()
            if len(msg_text) > self.MAX_MESSAGE_CHARS:
                msg_text = msg_text[:self.MAX_MESSAGE_CHARS - 3].rstrip() + "..."
            line = f"{role}: {msg_text}"
            if selected_rev and total_len + len(line) + 1 > self.MAX_CONTEXT_CHARS:
                break
            selected_rev.append(line)
            total_len += len(line) + 1

        if not selected_rev:
            return ""
        return "\n".join([header] + list(reversed(selected_rev)))
    
    def has_history(self, user_id: int) -> bool:
        """آیا کاربر تاریخچه دارد؟"""
        return bool(self.get_history(user_id))
    
    def clear(self, user_id: int):
        """پاک کردن حافظه کاربر"""
        self.memories.pop(user_id, None)
        self.last_activity.pop(user_id, None)
        user = users.get(str(user_id))
        if isinstance(user, dict):
            had_data = self.STORAGE_KEY in user or self.DATE_KEY in user
            user.pop(self.STORAGE_KEY, None)
            user.pop(self.DATE_KEY, None)
            if had_data:
                schedule_file_save('users', delay=2.0)

    def clear_all(self):
        """پاک کردن حافظه مکالمه همه کاربران"""
        self.memories.clear()
        self.last_activity.clear()
        for user in users.values():
            if isinstance(user, dict):
                user.pop(self.STORAGE_KEY, None)
                user.pop(self.DATE_KEY, None)
        schedule_file_save('users', delay=2.0)
    
    def get_stats(self) -> dict:
        """دریافت آمار حافظه"""
        histories = [
            (int(user_id), user.get(self.STORAGE_KEY, []))
            for user_id, user in users.items()
            if str(user_id).isdigit()
            and isinstance(user, dict)
            and isinstance(user.get(self.STORAGE_KEY), list)
            and user.get(self.STORAGE_KEY)
        ]
        now = now_tehran()
        active_users = 0
        for user_id, history in histories:
            try:
                last_activity = _normalize_tehran_dt(
                    datetime.fromisoformat(str(history[-1].get('timestamp')))
                )
            except (AttributeError, TypeError, ValueError):
                fallback_dt = self.last_activity.get(user_id, now)
                last_activity = _normalize_tehran_dt(fallback_dt) if isinstance(fallback_dt, datetime) else now
            if (now - last_activity).total_seconds() < 600:
                active_users += 1
        return {
            'total_users': len(histories),
            'total_messages': sum(len(messages) for _, messages in histories),
            'active_users': active_users,
        }
conversation_memory = ConversationMemory()


def persist_ai_usage() -> None:
    """Persist today's AI request counters into configs_pool for restart survival."""
    today = now_tehran().date().isoformat()
    snapshot: Dict[str, Dict[str, Any]] = {}
    for uid, entry in list(user_ai_requests.items()):
        if isinstance(entry, dict) and entry.get('date') == today:
            try:
                cnt = max(0, int(entry.get('count', 0)))
            except (TypeError, ValueError):
                cnt = 0
            snapshot[str(uid)] = {'date': today, 'count': cnt}
    configs_pool['user_ai_requests'] = snapshot
    schedule_file_save('configs', delay=2.0)


def load_ai_usage_from_configs() -> int:
    """Restore today's AI request counters from configs_pool in-place after DB load."""
    today = now_tehran().date().isoformat()
    stored = configs_pool.get('user_ai_requests')
    loaded: Dict[Any, Any] = {}
    if isinstance(stored, dict):
        for raw_uid, entry in stored.items():
            if not isinstance(entry, dict) or entry.get('date') != today:
                continue
            try:
                cnt = max(0, int(entry.get('count', 0)))
            except (TypeError, ValueError):
                continue
            uid_key: Any = int(raw_uid) if str(raw_uid).isdigit() else raw_uid
            loaded[uid_key] = {'date': today, 'count': cnt}
    user_ai_requests.clear()
    user_ai_requests.update(loaded)
    return len(loaded)


def check_ai_limit(user_id: int, lang: Optional[str] = None) -> tuple:
    """بررسی محدودیت روزانه کاربر برای استفاده از AI
    
    Returns:
        (can_use: bool, remaining: int, message: str)
    """
    today = now_tehran().date().isoformat()
    daily_limit = GEMINI_DAILY_LIMIT
    
    if user_id not in user_ai_requests:
        user_ai_requests[user_id] = {'date': today, 'count': 0}
    
    if user_ai_requests[user_id].get('date') != today:
        user_ai_requests[user_id] = {'date': today, 'count': 0}
        conversation_memory.clear(user_id)
    
    used = user_ai_requests[user_id]['count']
    remaining = daily_limit - used
    
    if remaining <= 0:
        eff_lang = lang or (get_user(user_id).get('lang', 'fa') if user_id else 'fa')
        msg = (
            f"⚠️ You have reached the daily limit of {daily_limit} questions. Please try again tomorrow."
            if eff_lang == "en"
            else f"⚠️ شما به سقف {daily_limit} سوال در روز رسیده‌اید. فردا دوباره امتحان کنید."
        )
        return False, 0, msg
    
    return True, remaining, None


def increment_ai_usage(user_id: int):
    """افزایش شمارش استفاده کاربر از AI"""
    today = now_tehran().date().isoformat()
    
    if user_id not in user_ai_requests or user_ai_requests[user_id].get('date') != today:
        if user_id in user_ai_requests and user_ai_requests[user_id].get('date') != today:
            conversation_memory.clear(user_id)
        user_ai_requests[user_id] = {'date': today, 'count': 0}
    
    user_ai_requests[user_id]['count'] += 1
    persist_ai_usage()


def reset_ai_limits():
    """ریست محدودیت‌های روزانه و پاکسازی تاریخچه روز قبل"""
    today = now_tehran().date().isoformat()
    before_count = sum(u['count'] for u in user_ai_requests.values() if u.get('date') == today)
    before_users = len([u for u in user_ai_requests.values() if u.get('date') == today])
    user_ai_requests.clear()
    persist_ai_usage()
    conversation_memory.clear_all()
    schedule_save(2.0)
    
    logger.info(f"🔄 AI limits & conversation memory reset - {before_users} user with {before_count} question reset")
    
    return before_users, before_count




async def init_ai():
    """راه‌اندازی کلاینت هوش مصنوعی - فقط Google Gemini"""
    global gemini_client, gemini_error_message

    gemini_error_message = None
    gemini_client = None

    logger.info("=" * 70)
    logger.info('🤖 initializing AI...')
    logger.info("-" * 70)

    logger.info('📡 checking Google Gemini service:')
    logger.info(f"   ├─ GEMINI_ENABLED: {GEMINI_ENABLED}")
    logger.info(f"   ├─ GEMINI_API_KEY: {'SET' if GEMINI_API_KEY and GEMINI_API_KEY != 'AIzaSyDxxxxxxxxxxxxxxxxxx' and len(GEMINI_API_KEY) >= 30 else 'NOT SET'}")
    logger.info(f"   ├─ GEMINI_MODEL: {GEMINI_MODEL}")
    logger.info(f"   ├─ GEMINI_MAX_TOKENS: {GEMINI_MAX_TOKENS}")
    logger.info(f"   └─ GEMINI_DAILY_LIMIT: {GEMINI_DAILY_LIMIT}")

    if GEMINI_ENABLED:
        # بررسی کلید API
        if not GEMINI_API_KEY or GEMINI_API_KEY == "AIzaSyDxxxxxxxxxxxxxxxxxx" or len(GEMINI_API_KEY) < 30:
            gemini_error_message = "❌ کلید API در config.py تنظیم نشده یا نامعتبر است"
            logger.error(f"   ❌ {gemini_error_message}")
            logger.info('   💡 Solution: get a new key from https://aistudio.google.com/apikey')
        else:
            logger.info('   ✅ API key exists (testing connection...)')

            try:
                test_url = "https://generativelanguage.googleapis.com/v1beta/models"
                logger.info(f"   🌐 Sending test request to: {test_url}")

                session = await get_gemini_http_session()
                async with session.get(
                    test_url,
                    headers={"x-goog-api-key": GEMINI_API_KEY},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                        response_text = await response.text()
                        logger.info(f"   📥 Response received - Status: {response.status}")

                        if response.status == 200:
                            try:
                                data = json.loads(response_text)
                                models = data.get('models', [])
                                gemini_models = [m['name'].split('/')[-1] for m in models if 'gemini' in m['name']]

                                logger.info("   ✅ Connected to Gemini!")
                                logger.info(f"   📋 Available models: {gemini_models}")

                                if GEMINI_MODEL in gemini_models:
                                    logger.info(f"   ✅ Model \'{GEMINI_MODEL}\' is available")
                                    gemini_client = GeminiClient(GEMINI_API_KEY, GEMINI_MODEL)
                                    gemini_error_message = None
                                    logger.info('   🎉 Gemini started successfully!')
                                else:
                                    suggested_models = [m for m in gemini_models if 'flash' in m or 'pro' in m]
                                    if not suggested_models:
                                        suggested_models = gemini_models[:3]

                                    gemini_error_message = f"❌ مدل '{GEMINI_MODEL}' موجود نیست. مدل‌های پیشنهادی: {', '.join(suggested_models)}"
                                    logger.error(f"   ❌ {gemini_error_message}")
                                    gemini_client = None

                            except json.JSONDecodeError as e:
                                gemini_error_message = f"❌ پاسخ JSON نامعتبر: {str(e)[:50]}"
                                logger.error(f"   ❌ {gemini_error_message}")
                                logger.error(f"   📄 Response: {response_text[:200]}")
                                gemini_client = None

                        elif response.status == 400:
                            try:
                                error_data = json.loads(response_text)
                                error_msg = error_data.get('error', {}).get('message', response_text[:100])

                                if "User location is not supported" in error_msg:
                                    gemini_error_message = "🌍 موقعیت جغرافیایی پشتیبانی نمی‌شود - از VPN روی سرور استفاده کنید"
                                elif "API key not valid" in error_msg or "invalid" in error_msg.lower():
                                    gemini_error_message = "❌ کلید API نامعتبر است - یک کلید جدید بگیرید"
                                elif "quota" in error_msg.lower():
                                    gemini_error_message = "⚠️ سهمیه روزانه تمام شده - فردا امتحان کنید"
                                else:
                                    gemini_error_message = f"❌ خطای 400: {error_msg[:100]}"

                                logger.error(f"   ❌ {gemini_error_message}")
                                logger.error(f"   📄 Full response: {response_text[:300]}")

                            except Exception:
                                gemini_error_message = f"❌ خطای 400: {response_text[:100]}"
                                logger.error(f"   ❌ {gemini_error_message}")
                            gemini_client = None

                        elif response.status == 403:
                            gemini_error_message = "❌ دسترسی ممنوع (403) - کلید API نامعتبر یا پروژه فعال نیست"
                            logger.error(f"   ❌ {gemini_error_message}")
                            logger.info('   💡 Solution: Enable the API in Google Cloud Console')
                            gemini_client = None

                        elif response.status == 404:
                            gemini_error_message = f"❌ مدل '{GEMINI_MODEL}' یافت نشد (404)"
                            logger.error(f"   ❌ {gemini_error_message}")
                            logger.info('   💡 Solution: Try a valid model such as gemini-1.5-flash')
                            gemini_client = None

                        elif response.status == 429:
                            gemini_error_message = "⚠️ محدودیت درخواست (429) - چند لحظه صبر کنید"
                            logger.warning(f"   ⚠️ {gemini_error_message}")
                            gemini_client = None

                        else:
                            gemini_error_message = f"❌ خطای ناشناخته: {response.status} - {response_text[:100]}"
                            logger.error(f"   ❌ {gemini_error_message}")
                            gemini_client = None

            except asyncio.TimeoutError:
                gemini_error_message = "⏰ زمان اتصال به Google API به پایان رسید (Timeout)"
                logger.error(f"   ❌ {gemini_error_message}")
                logger.info("   💡 Solution: Check the server's internet connection")
                gemini_client = None

            except aiohttp.ClientConnectorError as e:
                gemini_error_message = f"🌐 خطای اتصال شبکه: {str(e)[:80]}"
                logger.error(f"   ❌ {gemini_error_message}")
                logger.info("   💡 Solution: Check DNS or the server's internet connection")
                gemini_client = None

            except aiohttp.ClientError as e:
                gemini_error_message = f"🌐 خطای شبکه: {str(e)[:80]}"
                logger.error(f"   ❌ {gemini_error_message}")
                gemini_client = None

            except Exception as e:
                gemini_error_message = f"⚠️ خطای غیرمنتظره: {str(e)[:100]}"
                logger.error(f"   ❌ {gemini_error_message}")
                import traceback
                logger.error(f"   📄 {traceback.format_exc()[:200]}")
                gemini_client = None
    else:
        gemini_error_message = "ℹ️ Gemini در config.py غیرفعال شده است (GEMINI_ENABLED = False)"
        logger.info(f"   ℹ️ {gemini_error_message}")

    logger.info("-" * 70)
    logger.info('📊 final summary:')

    if gemini_client:
        logger.info('   ✅ Google Gemini: Enabled')
        logger.info(f"      └─ Model: {GEMINI_MODEL}")
        logger.info('   🎉 AI service started successfully!')
        logger.info('   📌 Active service: Google Gemini')
    else:
        logger.info('   ❌ Google Gemini: Disabled')
