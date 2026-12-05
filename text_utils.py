from strings import t
import re
import unicodedata
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Any, Callable, Dict, Optional, Tuple, Union


PERSIAN_MONTHS_FA = (
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
)
GREGORIAN_MONTHS_EN = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
try:
    TEHRAN_TZ = ZoneInfo("Asia/Tehran")
except Exception:
    TEHRAN_TZ = None


_DIGIT_MAP = str.maketrans({
    '۰': '0', '۱': '1', '۲': '2', '۳': '3', '۴': '4',
    '۵': '5', '۶': '6', '۷': '7', '۸': '8', '۹': '9',
    '٠': '0', '١': '1', '٢': '2', '٣': '3', '٤': '4',
    '٥': '5', '٦': '6', '٧': '7', '٨': '8', '٩': '9',
})

_LETTER_MAP = str.maketrans({
    'ي': 'ی', 'ى': 'ی', 'ﻯ': 'ی', 'ﻰ': 'ی',
    'ك': 'ک', 'ﻙ': 'ک', 'ﻚ': 'ک',
    'ة': 'ه', 'ۀ': 'ه',
})

_DIACRITICS_RE = re.compile(r'[ً-ٰٟۖ-ۭ]')
PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"


def normalize_text(text: Any) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(_DIGIT_MAP)
    text = text.translate(_LETTER_MAP)
    text = _DIACRITICS_RE.sub("", text)
    text = text.replace("‌", " ").replace("‏", "").replace("‎", "")
    return " ".join(text.split()).strip()


def strip_decorations(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"[^\w\s؀-ۿ‌]", "", text, flags=re.UNICODE)
    cleaned = cleaned.replace("_", " ")
    return " ".join(cleaned.split()).strip()


def clean_username(raw: Any) -> str:
    if raw is None:
        return ""
    value = str(raw).strip()
    if value.startswith("@"):
        value = value[1:]
    return re.sub(r"[^\w]", "", value, flags=re.UNICODE)


def safe_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def extract_numeric_id(query: str) -> Optional[int]:
    normalized = normalize_text(query)
    if not normalized or not normalized.isdigit():
        return None
    try:
        return int(normalized)
    except ValueError:
        return None


def format_size(size_bytes: Union[int, float]) -> str:
    if size_bytes is None or size_bytes == 0:
        return "0 B"
    try:
        size = float(size_bytes)
    except (TypeError, ValueError):
        return "0 B"
    if size < 0:
        return "0 B"
    units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
    for unit in units:
        if size < 1024:
            if unit == 'B':
                return f"{int(size)} {unit}"
            if unit == 'KB':
                return f"{size:.1f} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} PB"


def to_persian_digits(text: Any) -> str:
    return "".join(
        PERSIAN_DIGITS[int(ch)] if ch.isdigit() else ch
        for ch in str(text)
    )


def progress_bar(percent: float, length: int = 10) -> str:
    percent = max(0, min(100, percent))
    filled = round(length * percent / 100)
    empty = length - filled
    return "█" * filled + "░" * empty


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> Tuple[int, int, int]:
    """Convert Gregorian date to Jalali (Persian) calendar coordinates."""
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621
    gy2 = gy if gm > 2 else gy - 1
    days = (365 * gy) + ((gy2 + 3) // 4) - ((gy2 + 99) // 100) + ((gy2 + 399) // 400) - 80 + gd + g_d_m[gm - 1]
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + (days // 31)
        jd = 1 + (days % 31)
    else:
        jm = 7 + ((days - 186) // 30)
        jd = 1 + ((days - 186) % 30)
    return jy, jm, jd


def parse_tehran_datetime(value: Any) -> Optional[datetime]:
    """Parse ISO string, YYYY-MM-DD HH:MM:SS, or epoch seconds/ms into Tehran datetime."""
    if value is None or value == "":
        return None
    dt: Optional[datetime] = None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts <= 0:
            return None
        if ts > 10_000_000_000:
            ts /= 1000.0
        try:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            return None
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.replace(".", "", 1).isdigit():
            try:
                return parse_tehran_datetime(float(text))
            except ValueError:
                pass
        iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso_candidate)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
                try:
                    dt = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
    if dt is None:
        return None
    if TEHRAN_TZ is not None:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=TEHRAN_TZ)
        return dt.astimezone(TEHRAN_TZ)
    return dt


def format_jalali_datetime(
    value: Any,
    lang: str = "fa",
    *,
    include_time: bool = True,
    persian_digits: bool = True,
) -> str:
    """Format timestamp/ISO datetime into Persian Jalali (e.g. '۲ آذر ۱۴۰۵ ساعت ۲۱:۴۵')."""
    dt = parse_tehran_datetime(value)
    if dt is None:
        fallback = str(value or "").strip()
        return fallback or ("نامشخص" if lang == "fa" else "Unknown")

    if lang == "fa":
        jy, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
        month_name = PERSIAN_MONTHS_FA[jm - 1]
        base = f"{jd} {month_name} {jy}"
        if include_time:
            base += f" ساعت {dt.hour:02d}:{dt.minute:02d}"
        return to_persian_digits(base) if persian_digits else base

    month_en = GREGORIAN_MONTHS_EN[dt.month - 1]
    base = f"{dt.day:02d} {month_en} {dt.year}"
    if include_time:
        base += f", {dt.hour:02d}:{dt.minute:02d}"
    return base


def _format_data_size_gb(gb_val: float, lang: str = "fa") -> str:
    """Format gigabyte float value cleanly into MB, GB, or TB."""
    safe_gb = max(0.0, float(gb_val or 0.0))
    if safe_gb >= 1024:
        tb_val = safe_gb / 1024
        val = f"{tb_val:.2f}".rstrip('0').rstrip('.')
        return t("i18n_volume_tb_format", lang, fa_parts=lambda: (val,), en_parts=lambda: (val,))
    if safe_gb >= 1:
        val = f"{safe_gb:.1f}".rstrip('0').rstrip('.')
        return t("i18n_volume_gig_format", lang, fa_parts=lambda: (val,), en_parts=lambda: (val,))
    value = f"{safe_gb * 1024:.0f}"
    return t("i18n_volume_mb_format", lang, fa_parts=lambda: (value,), en_parts=lambda: (value,))


def format_online_status_line(
    online_status: Optional[Dict[str, Any]],
    lang: str = "fa",
    is_enabled: Optional[bool] = None,
) -> str:
    """Build inline connection status line including on/off state, online state, and lastOnline."""
    last_ms = 0
    if isinstance(online_status, dict):
        try:
            last_ms = int(online_status.get("last_online_ms") or 0)
        except (TypeError, ValueError):
            last_ms = 0

    is_online = bool(isinstance(online_status, dict) and online_status.get("is_online"))

    last_line = ""
    if not is_online and last_ms > 0:
        dt = parse_tehran_datetime(last_ms)
        if dt is not None:
            now_ref = datetime.now(TEHRAN_TZ) if TEHRAN_TZ is not None else datetime.now()
            elapsed_sec = max(0, int((now_ref - dt).total_seconds()))
            if lang == "fa":
                if elapsed_sec < 90:
                    when_str = "چند لحظه پیش"
                elif elapsed_sec < 3600:
                    mins = max(1, elapsed_sec // 60)
                    when_str = f"{to_persian_digits(mins)} دقیقه پیش"
                elif elapsed_sec < 86400:
                    hours = max(1, elapsed_sec // 3600)
                    when_str = f"{to_persian_digits(hours)} ساعت پیش"
                else:
                    jy, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
                    when_str = to_persian_digits(
                        f"{jd} {PERSIAN_MONTHS_FA[jm - 1]} ساعت {dt.hour:02d}:{dt.minute:02d}"
                    )
                last_line = f"\n🕒 آخرین اتصال: {when_str}"
            else:
                if elapsed_sec < 90:
                    when_en = "Just now"
                elif elapsed_sec < 3600:
                    when_en = f"{max(1, elapsed_sec // 60)}m ago"
                elif elapsed_sec < 86400:
                    when_en = f"{max(1, elapsed_sec // 3600)}h ago"
                else:
                    when_en = f"{dt.day:02d} {GREGORIAN_MONTHS_EN[dt.month - 1]} {dt.hour:02d}:{dt.minute:02d}"
                last_line = f"\n🕒 Last online: {when_en}"

    if is_enabled is False:
        head = "\n🔴 وضعیت: خاموش" if lang == "fa" else "\n🔴 Status: Off"
        return head + last_line

    if is_online:
        return "\n🟢 وضعیت: آنلاین" if lang == "fa" else "\n🟢 Status: Online"

    if is_enabled is True:
        head = "\n🟢 وضعیت: روشن" if lang == "fa" else "\n🟢 Status: On"
        return head + last_line

    return last_line


def format_traffic_info(
    client: dict,
    traffic: dict = None,
    lang: str = "fa",
    premium_emoji_fn: Callable[[str, str], str] = None,
    online_status: Optional[Dict[str, Any]] = None,
) -> str:
    if not client:
        return ""

    total_bytes = client.get("totalGB", 0)
    expiry = client.get("expiryTime", 0)
    stats_emoji = premium_emoji_fn('amar', '📊') if premium_emoji_fn else '📊'
    time_emoji = premium_emoji_fn('hourglass', '⏳') if premium_emoji_fn else '⏳'
    download_emoji = premium_emoji_fn('download', '📥') if premium_emoji_fn else '📥'

    time_left_text = t('unlimited_0d936642fc', lang)
    if expiry > 0:
        try:
            expire_dt = datetime.fromtimestamp(expiry / 1000)
            total_seconds = int((expire_dt - datetime.now()).total_seconds())
            if total_seconds <= 0:
                time_left_text = t('expired_756d905f6f', lang)
            else:
                days = total_seconds // 86400
                hours = (total_seconds % 86400) // 3600
                minutes = (total_seconds % 3600) // 60
                if lang == "fa":
                    if days > 0 and hours > 0:
                        time_left_text = t('d_h_left_067f2f1432', lang, fa_parts=lambda: (f'{to_persian_digits(days)}', f'{to_persian_digits(hours)}'))
                    elif days > 0:
                        time_left_text = t('days_left_0d58551cd3', lang, fa_parts=lambda: (f'{to_persian_digits(days)}',))
                    elif hours > 0 and minutes > 0:
                        time_left_text = t('h_m_left_ae486da160', lang, fa_parts=lambda: (f'{to_persian_digits(hours)}', f'{to_persian_digits(minutes)}'))
                    elif hours > 0:
                        time_left_text = t('h_left_1472acfd59', lang, fa_parts=lambda: (f'{to_persian_digits(hours)}',))
                    else:
                        time_left_text = t('min_left_38e6b3a2ae', lang, fa_parts=lambda: (f'{to_persian_digits(minutes)}',))
                elif days > 0 and hours > 0:
                    time_left_text = t('d_h_left_067f2f1432', lang, en_parts=lambda: (f'{days}', f'{hours}'))
                elif days > 0:
                    time_left_text = t('days_left_0d58551cd3', lang, en_parts=lambda: (f'{days}',))
                elif hours > 0:
                    if minutes > 0:
                        time_left_text = t('h_m_left_ae486da160', lang, en_parts=lambda: (f'{hours}', f'{minutes}'))
                    else:
                        time_left_text = t('h_left_1472acfd59', lang, en_parts=lambda: (f'{hours}',))
                else:
                    time_left_text = t('min_left_38e6b3a2ae', lang, en_parts=lambda: (f'{minutes}',))
        except Exception:
            pass

    is_enabled = bool(client.get("enable", True))
    online_line = format_online_status_line(online_status, lang=lang, is_enabled=is_enabled)

    traffic_src = (
        traffic
        if isinstance(traffic, dict)
        else (client if ("up" in client or "down" in client) else None)
    )
    used_bytes = 0
    if isinstance(traffic_src, dict):
        up_b = max(0, traffic_src.get("up", 0) or 0)
        down_b = max(0, traffic_src.get("down", 0) or 0)
        used_bytes = up_b + down_b
        # Normalized WG/daily_usage payloads set total=used alongside limit_bytes,
        # whereas 3X-UI traffic objects use total for quota limit (totalGB), not usage.
        if (
            used_bytes <= 0
            and "limit_bytes" in traffic_src
            and "up" not in traffic_src
            and "down" not in traffic_src
        ):
            used_bytes = max(0, traffic_src.get("total", 0) or 0)
    used_gb = max(0.0, used_bytes / (1024 ** 3))

    if total_bytes == 0:
        if traffic_src is not None:
            used_str = _format_data_size_gb(used_gb, lang)
            return t(
                'i18n_unlimited_usage_summary',
                lang,
                fa_parts=lambda: (f'{download_emoji}', used_str, f'{time_emoji}', f'{time_left_text}'),
                en_parts=lambda: (f'{download_emoji}', used_str, f'{time_emoji}', f'{time_left_text}'),
            ) + online_line
        return t('expiry_cfd17e0b09', lang, fa_parts=lambda: (f'{time_emoji}', f'{time_left_text}'), en_parts=lambda: (f'{time_emoji}', f'{time_left_text}')) + online_line

    total_gb = total_bytes / (1024 ** 3)
    percent = (used_gb / total_gb * 100) if total_gb > 0 else 0
    percent = min(percent, 100)
    percent_int = int(round(percent))
    bar = progress_bar(percent, length=10)

    used_str = _format_data_size_gb(used_gb, lang)
    total_str = _format_data_size_gb(total_gb, lang)
    percent_str = f"{percent_int}{t('i18n_percent_sign', lang)}"
    if lang == "fa":
        percent_str = to_persian_digits(percent_str)
    return t(
        "i18n_usage_progress_summary",
        lang,
        fa_format_args=lambda: ((stats_emoji, bar, percent_str, download_emoji, used_str, total_str, time_emoji, time_left_text), {}),
        en_format_args=lambda: ((stats_emoji, bar, percent_str, download_emoji, used_str, total_str, time_emoji, time_left_text), {}),
    ) + online_line
