"""
====================================================================
VeloraBot - Daily Internet Usage Statistics & Chart Module
====================================================================
Features:
- Transactional, ACID-compliant SQLite storage for traffic snapshots & daily aggregations.
- Service-level granularity (per unique client/email/uuid, supporting multi-config orders).
- Strict midnight-crossing handling with time-weighted allocation across calendar days.
- Sanaei counter reset detection: avoids negative usage, records reset events, resets baseline.
- On-demand live snapshot recording with duplicate/spam debouncing.
- Counter-baseline recovery that avoids mutating cumulative panel snapshots.
- Daily collection-coverage tracking so missing samples are not mistaken for zero usage.
- Accurate Solar Hijri (Shamsi / Jalali) date conversion for Persian language.
- True Right-to-Left (RTL) chart layout for Persian (reversed X-axis, right-positioned Y-axis).
- Intelligent auto-detection of MB and GB units in charts and captions.
- Full backup and restore support (both in JSON backup archive and SQLite database copy).
- Modern dark-themed dashboard chart generator (Matplotlib, Vazirmatn font, isolated Figure, non-blocking).
- Scheduled background collector using panel inbounds clientStats.
- Transparent notification when history is limited (showing Shamsi start date).
"""

from strings import t
import os
import io
import re
import json
import time
import math
import shutil
import logging
import sqlite3
import asyncio
import threading
from contextlib import closing
from functools import lru_cache
from datetime import datetime, date, timedelta, timezone
from typing import Dict, List, Optional, Tuple, Any

# Data visualization & RTL shaping
import matplotlib
matplotlib.use('Agg')
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg
import matplotlib.font_manager as fm
import matplotlib.ft2font as ft2font
import arabic_reshaper
from bidi.algorithm import get_display

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, BufferedInputFile, CallbackQuery
from aiogram.enums import ParseMode

from config import DATA_DIR

logger = logging.getLogger("daily_usage")

# Local Tehran Timezone (UTC +03:30)
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

DB_PATH = os.path.join(DATA_DIR, "daily_usage.db")

# مسیر فونت‌های فارسی اختصاصی وزیرمتن
FONTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "fonts")
REGULAR_FONT_PATH = os.path.join(FONTS_DIR, "Vazirmatn-Regular.ttf")
BOLD_FONT_PATH = os.path.join(FONTS_DIR, "Vazirmatn-Bold.ttf")

# بررسی وجود موتور چیدمان متن پیشرفته libraqm (HarfBuzz & FriBidi) در Matplotlib
HAS_RAQM = getattr(ft2font, '__libraqm_version__', None) is not None and hasattr(ft2font.FT2Font, '_layout')


@lru_cache(maxsize=4)
def _resolve_font_path(is_bold: bool = False) -> str:
    """بررسی یک‌بار وجود فایل فونت فارسی و بازگشت مسیر آن"""
    font_path = BOLD_FONT_PATH if is_bold else REGULAR_FONT_PATH
    if not os.path.exists(font_path):
        raise FileNotFoundError(
            f"فایل فونت فارسی مورد نیاز یافت نشد: {font_path}\n"
            f"لطفاً مطمئن شوید فونت‌های Vazirmatn-Regular.ttf و Vazirmatn-Bold.ttf در مسیر {FONTS_DIR} قرار دارند."
        )
    return font_path


@lru_cache(maxsize=32)
def get_font_properties(is_bold: bool = False, size: float = 11.0) -> fm.FontProperties:
    """
    دریافت مشخصات فونت اختصاصی وزیرمتن با بررسی دقیق وجود فایل فونت و کش حافظه.
    در صورت عدم وجود فونت، خطای واضح FileNotFoundError ایجاد می‌کند تا از رندر خراب جلوگیری شود.
    """
    font_path = _resolve_font_path(is_bold)
    prop = fm.FontProperties(fname=font_path)
    prop.set_size(size)
    return prop


PERSIAN_WEEKDAYS = {
    0: "دوشنبه",
    1: "سه‌شنبه",
    2: "چهارشنبه",
    3: "پنج‌شنبه",
    4: "جمعه",
    5: "شنبه",
    6: "یک‌شنبه"
}

ENGLISH_WEEKDAYS = {
    0: "Mon",
    1: "Tue",
    2: "Wed",
    3: "Thu",
    4: "Fri",
    5: "Sat",
    6: "Sun"
}


# ====================================================================
# Date & Text Utilities (Shamsi / Jalali, Persian Digits, Auto Units)
# ====================================================================

def to_persian_digits(text: Any) -> str:
    """تبدیل اعداد انگلیسی به فارسی"""
    persian_digits = "۰۱۲۳۴۵۶۷۸۹"
    result = []
    for char in str(text):
        if '0' <= char <= '9':
            result.append(persian_digits[ord(char) - ord('0')])
        else:
            result.append(char)
    return "".join(result)


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> Tuple[int, int, int]:
    """تبدیل تقویم میلادی به هجری شمسی (جلالی) دقیق بدون وابستگی خارجی"""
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


def format_date_persian(date_str: str) -> str:
    """تبدیل رشته تاریخ میلادی YYYY-MM-DD به تاریخ شمسی YYYY/MM/DD با اعداد فارسی"""
    if not date_str:
        return ""
    try:
        parts = [int(p) for p in str(date_str).split("-")]
        if len(parts) == 3:
            jy, jm, jd = gregorian_to_jalali(parts[0], parts[1], parts[2])
            shamsi_str = f"{jy:04d}/{jm:02d}/{jd:02d}"
            return to_persian_digits(shamsi_str)
    except Exception:
        pass
    return to_persian_digits(date_str)


def format_short_date(date_str: str, lang: str = "fa") -> str:
    """تبدیل تاریخ به فرمت کوتاه MM/DD (شمسی برای فارسی، میلادی برای انگلیسی)"""
    if not date_str:
        return ""
    try:
        parts = [int(p) for p in str(date_str).split("-")]
        if len(parts) == 3:
            if lang == "fa":
                _, jm, jd = gregorian_to_jalali(parts[0], parts[1], parts[2])
                return to_persian_digits(f"{jm:02d}/{jd:02d}")
            else:
                return f"{parts[1]:02d}/{parts[2]:02d}"
    except Exception:
        pass
    return to_persian_digits(date_str) if lang == "fa" else date_str


def format_traffic_auto(bytes_val: int, lang: str = "fa") -> str:
    """
    تشخیص و فرمت هوشمند حجم بر اساس مگابایت یا گیگابایت:
    - کمتر از 1 گیگابایت: مگابایت (MB)
    - 1 گیگابایت و بالاتر: گیگابایت (GB)
    """
    bytes_val = max(0, int(bytes_val or 0))
    gb_val = bytes_val / (1024 ** 3)
    mb_val = bytes_val / (1024 ** 2)

    if gb_val >= 1.0:
        return t('gb_54bdf61bdb', lang, fa_parts=lambda: (f"{to_persian_digits(f'{gb_val:.2f}')}",), en_parts=lambda: (f'{gb_val:.2f}',))
    elif mb_val >= 1.0:
        return t('mb_98be6acea4', lang, fa_parts=lambda: (f"{to_persian_digits(f'{mb_val:.1f}')}",), en_parts=lambda: (f'{mb_val:.1f}',))
    elif bytes_val > 0:
        return t('mb_98be6acea4', lang, fa_parts=lambda: (f"{to_persian_digits(f'{mb_val:.2f}')}",), en_parts=lambda: (f'{mb_val:.2f}',))
    else:
        return t('0_mb_6164e7d16c', lang)


_reshaper_instance = None

def _get_reshaper():
    global _reshaper_instance
    if _reshaper_instance is None:
        _reshaper_instance = arabic_reshaper.ArabicReshaper(configuration={
            'delete_harakat': True,
            'support_ligatures': True,
            'language': 'Persian',
        })
    return _reshaper_instance

PERSIAN_CHARS_RE = re.compile(r'[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]')

def is_persian(text: Any) -> bool:
    """بررسی وجود حروف فارسی یا عربی در متن"""
    return bool(PERSIAN_CHARS_RE.search(str(text or "")))


def format_persian_text(text: str) -> str:
    """
    شکل‌دهی متمرکز متون فارسی، انگلیسی و اعداد برای رندر بی‌نقص در Matplotlib.
    
    1. در صورت وجود موتور libraqm در Matplotlib (پشتیبانی استاندارد از HarfBuzz و FriBidi):
       متون با کاراکترهای استاندارد یونیکد باقی می‌مانند تا اتصالات OpenType فونت وزیرمتن
       به صورت طبیعی انجام شوند و متون ترکیبی با نشانگرهای جهت‌دار Bidi تنظیم شوند.
       
    2. در صورت نبود libraqm (محیط‌های فاقد HarfBuzz):
       از arabic_reshaper و python-bidi برای شکل‌دهی اشکال متصل و برعکس‌سازی LTR استفاده می‌شود.
    """
    if text is None:
        return ""
    text = str(text)
    if not text.strip():
        return text

    if HAS_RAQM:
        # مدیریت متون دوزبانه تفکیک‌شده با Pipe (مانند Upload: 2.5 GB | دانلود: 5 GB)
        if is_persian(text) and ' | ' in text:
            parts = text.split(' | ')
            processed = [f"\u202b{p}\u202c" if is_persian(p) else p for p in parts]
            return ' | '.join(processed)
        return text
    else:
        try:
            reshaped = _get_reshaper().reshape(text)
            return get_display(reshaped)
        except Exception:
            logger.exception("Fallback formatting for Persian text failed")
            return text


# ====================================================================
# 1. SQLite Storage Engine (ACID, Transactional, WAL Mode)
# ====================================================================

class DailyUsageStore:
    """
    موتور ذخیره‌سازی داده‌های مصرف و اسنپ‌شات‌ها در SQLite
    """

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._lock = asyncio.Lock()
        self._db_lock = threading.RLock()
        self._init_db()

    def _get_connection(self, init: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        if init:
            conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_db(self):
        """ایجاد جداول و ایندکس‌ها در دیتابیس"""
        dirname = os.path.dirname(self.db_path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        with self._db_lock, closing(self._get_connection(init=True)) as conn, conn:
            cursor = conn.cursor()

            # جدول سرویس‌ها
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS services (
                    service_id TEXT PRIMARY KEY,
                    order_id TEXT,
                    user_id INTEGER,
                    email TEXT,
                    title TEXT,
                    created_at REAL,
                    updated_at REAL
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_services_order ON services(order_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_services_user ON services(user_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_services_email ON services(email);")

            # جدول اسنپ‌شات‌های ترافیک تجمعی
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS traffic_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL,
                    timestamp REAL NOT NULL,
                    recorded_at TEXT NOT NULL,
                    up_bytes INTEGER NOT NULL,
                    down_bytes INTEGER NOT NULL,
                    total_bytes INTEGER NOT NULL,
                    is_reset INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY(service_id) REFERENCES services(service_id) ON DELETE CASCADE
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_service_time ON traffic_snapshots(service_id, timestamp);")

            # جدول مصرف تفکیک‌شده روزانه
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS daily_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL,
                    usage_date TEXT NOT NULL, -- 'YYYY-MM-DD'
                    up_bytes INTEGER NOT NULL DEFAULT 0,
                    down_bytes INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    UNIQUE(service_id, usage_date),
                    FOREIGN KEY(service_id) REFERENCES services(service_id) ON DELETE CASCADE
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_daily_service_date ON daily_usage(service_id, usage_date);")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS usage_coverage (
                    service_id TEXT NOT NULL,
                    usage_date TEXT NOT NULL,
                    first_seen REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    sample_count INTEGER NOT NULL DEFAULT 1,
                    max_gap_seconds REAL NOT NULL DEFAULT 0,
                    expected_interval_seconds INTEGER NOT NULL DEFAULT 300,
                    PRIMARY KEY(service_id, usage_date),
                    FOREIGN KEY(service_id) REFERENCES services(service_id) ON DELETE CASCADE
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_coverage_date_service ON usage_coverage(usage_date, service_id);")

            # جدول ثبت رویدادهای ریست شدن شمارنده‌های پنل
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS reset_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL,
                    timestamp REAL NOT NULL,
                    previous_up INTEGER NOT NULL,
                    previous_down INTEGER NOT NULL,
                    previous_total INTEGER NOT NULL,
                    new_up INTEGER NOT NULL,
                    new_down INTEGER NOT NULL,
                    new_total INTEGER NOT NULL,
                    notes TEXT,
                    created_at TEXT NOT NULL
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_resets_service ON reset_events(service_id);")

            conn.commit()
            logger.info("Daily usage SQLite database initialized successfully: %s", self.db_path)

    def register_service(
        self,
        service_id: str,
        order_id: Optional[str] = None,
        user_id: Optional[int] = None,
        email: Optional[str] = None,
        title: Optional[str] = None
    ):
        """ثبت یا به‌روزرسانی مشخصات یک سرویس"""
        if not service_id:
            return
        now = time.time()
        with self._db_lock, closing(self._get_connection()) as conn, conn:
            conn.execute("""
                INSERT INTO services (service_id, order_id, user_id, email, title, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(service_id) DO UPDATE SET
                    order_id = COALESCE(excluded.order_id, services.order_id),
                    user_id = COALESCE(excluded.user_id, services.user_id),
                    email = COALESCE(excluded.email, services.email),
                    title = COALESCE(excluded.title, services.title),
                    updated_at = excluded.updated_at;
            """, (str(service_id), str(order_id) if order_id else None, user_id, email, title, now, now))

    def get_latest_snapshot(self, service_id: str) -> Optional[dict]:
        """دریافت آخرین اسنپ‌شات ثبت‌شده برای یک سرویس"""
        with self._db_lock, closing(self._get_connection()) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT timestamp, up_bytes, down_bytes, total_bytes, is_reset
                FROM traffic_snapshots
                WHERE service_id = ?
                ORDER BY timestamp DESC, id DESC LIMIT 1;
            """, (str(service_id),))
            row = cursor.fetchone()
            if row:
                return dict(row)
        return None

    def _record_snapshot_with_cursor(
        self,
        cursor: sqlite3.Cursor,
        service_id: str,
        up_bytes: int,
        down_bytes: int,
        now: float,
        now_dt: datetime,
        now_str: str,
        min_interval: float = 30.0,
        collection_interval_seconds: Optional[int] = None,
    ) -> bool:
        """هسته ثبت یک اسنپ‌شات با استفاده از cursor تراکنش فعال"""
        total_bytes = up_bytes + down_bytes

        # بررسی وجود سرویس، در صورت عدم وجود ثبت اولیه
        cursor.execute("SELECT service_id FROM services WHERE service_id = ?;", (service_id,))
        if not cursor.fetchone():
            cursor.execute("""
                INSERT INTO services (service_id, email, created_at, updated_at)
                VALUES (?, ?, ?, ?);
            """, (service_id, service_id, now, now))

        # بررسی آخرین اسنپ‌شات
        cursor.execute("""
            SELECT timestamp, up_bytes, down_bytes, total_bytes
            FROM traffic_snapshots
            WHERE service_id = ?
            ORDER BY timestamp DESC, id DESC LIMIT 1;
        """, (service_id,))
        last = cursor.fetchone()
        if last and now <= last["timestamp"]:
            logger.warning(
                "Older or concurrent snapshot for %s was ignored.",
                service_id,
            )
            return False

        if collection_interval_seconds is not None:
            self._record_collection_observation(
                cursor, service_id, now, collection_interval_seconds
            )

        is_reset = 0
        delta_up = 0
        delta_down = 0
        delta_total = 0
        baseline_up = up_bytes
        baseline_down = down_bytes
        baseline_total = total_bytes
        baseline_repair = False

        if last:
            last_time = last["timestamp"]
            last_up = last["up_bytes"]
            last_down = last["down_bytes"]
            last_total = last["total_bytes"]

            cursor.execute("""
                SELECT
                    COALESCE(SUM(up_bytes), 0) AS up_bytes,
                    COALESCE(SUM(down_bytes), 0) AS down_bytes,
                    COALESCE(SUM(total_bytes), 0) AS total_bytes
                FROM daily_usage
                WHERE service_id = ?;
            """, (service_id,))
            daily_totals = cursor.fetchone()
            cursor.execute("""
                SELECT 1 FROM reset_events
                WHERE service_id = ? LIMIT 1;
            """, (service_id,))
            has_resets = cursor.fetchone() is not None

            # Older versions scaled cumulative snapshots during chart rendering.
            # Daily totals remain the valid baseline when no counter reset occurred.
            if not has_resets and daily_totals["total_bytes"] != last_total:
                baseline_up = daily_totals["up_bytes"]
                baseline_down = daily_totals["down_bytes"]
                baseline_total = baseline_up + baseline_down
                baseline_repair = True
                logger.warning(
                    "Snapshot and daily total mismatch for %s; baseline recovered from daily data.",
                    service_id,
                )
            else:
                baseline_up = last_up
                baseline_down = last_down
                baseline_total = last_up + last_down
                if baseline_total != last_total:
                    baseline_repair = True
                    logger.warning(
                        "Stored snapshot total for %s does not match up/down counters; "
                        "baseline recovered from upload and download counters.",
                        service_id,
                    )

            # شرط 5: جلوگیری از اسنپ‌شات تکراری
            if not baseline_repair and last_up == up_bytes and last_down == down_bytes:
                return False

            if not baseline_repair and (now - last_time) < min_interval:
                return False

            up_reset = up_bytes < baseline_up
            down_reset = down_bytes < baseline_down
            if up_reset or down_reset:
                is_reset = 1
                cursor.execute("""
                    INSERT INTO reset_events (
                        service_id, timestamp, previous_up, previous_down, previous_total,
                        new_up, new_down, new_total, notes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """, (
                    service_id, now, baseline_up, baseline_down, baseline_total,
                    up_bytes, down_bytes, total_bytes, "Counter reset detected in Sanaei panel", now_str
                ))
                logger.warning(
                    "Counter reset recorded for %s: previous=%d, new=%d",
                    service_id, baseline_total, total_bytes
                )
                delta_up = up_bytes if up_reset else up_bytes - baseline_up
                delta_down = down_bytes if down_reset else down_bytes - baseline_down
            else:
                delta_up = max(0, up_bytes - baseline_up)
                delta_down = max(0, down_bytes - baseline_down)
            delta_total = delta_up + delta_down
        else:
            # اولین اسنپ‌شات برای این سرویس:
            # تاریخ دقیق ترافیک قبل از شروع ثبت در دسترس نیست؛ مقدار فعلی را
            # به روز اولین مشاهده نسبت می‌دهیم تا با شمارنده پنل همگام بماند.
            delta_up = up_bytes
            delta_down = down_bytes
            delta_total = total_bytes

        # ثبت اسنپ‌شات جدید
        cursor.execute("""
            INSERT INTO traffic_snapshots (
                service_id, timestamp, recorded_at, up_bytes, down_bytes, total_bytes, is_reset
            ) VALUES (?, ?, ?, ?, ?, ?, ?);
        """, (service_id, now, now_str, up_bytes, down_bytes, total_bytes, is_reset))

        # شرط 3: تخصیص مصرف روزانه با مدیریت عبور از نیمه‌شب
        if delta_total > 0:
            if last:
                last_dt = datetime.fromtimestamp(last["timestamp"], TEHRAN_TZ)
                day_slices = self._split_interval_across_days(last_dt, now_dt)
                total_duration = (now_dt - last_dt).total_seconds()
            else:
                # The first cumulative sample has no known start time.
                day_slices = [(now_dt.strftime("%Y-%m-%d"), 1.0)]
                total_duration = 1.0

            allocated_up = 0
            allocated_down = 0
            elapsed_seconds = 0.0
            for index, (target_date, slice_seconds) in enumerate(day_slices):
                elapsed_seconds += slice_seconds
                if index == len(day_slices) - 1:
                    slice_up = delta_up - allocated_up
                    slice_down = delta_down - allocated_down
                else:
                    target_up = int(round(delta_up * elapsed_seconds / total_duration))
                    target_down = int(round(delta_down * elapsed_seconds / total_duration))
                    slice_up = target_up - allocated_up
                    slice_down = target_down - allocated_down
                slice_tot = slice_up + slice_down
                allocated_up += slice_up
                allocated_down += slice_down

                if slice_tot <= 0 and slice_up <= 0 and slice_down <= 0:
                    continue

                cursor.execute("""
                    INSERT INTO daily_usage (service_id, usage_date, up_bytes, down_bytes, total_bytes, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(service_id, usage_date) DO UPDATE SET
                        up_bytes = daily_usage.up_bytes + excluded.up_bytes,
                        down_bytes = daily_usage.down_bytes + excluded.down_bytes,
                        total_bytes = daily_usage.total_bytes + excluded.total_bytes,
                        updated_at = excluded.updated_at;
                """, (service_id, target_date, slice_up, slice_down, slice_tot, now))

        return True

    def record_snapshot(
        self,
        service_id: str,
        up_bytes: int,
        down_bytes: int,
        timestamp: Optional[float] = None,
        min_interval: float = 30.0,
        collection_interval_seconds: Optional[int] = None,
    ) -> bool:
        """
        ثبت اسنپ‌شات جدید ترافیک به صورت تراکنشی و همگام‌سازی مصرف روزانه
        """
        if not service_id:
            return False

        up_bytes = max(0, int(up_bytes or 0))
        down_bytes = max(0, int(down_bytes or 0))
        now = timestamp if timestamp is not None else time.time()
        now_dt = datetime.fromtimestamp(now, TEHRAN_TZ)
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

        with self._db_lock, closing(self._get_connection()) as conn, conn:
            cursor = conn.cursor()
            return self._record_snapshot_with_cursor(
                cursor,
                str(service_id),
                up_bytes,
                down_bytes,
                now,
                now_dt,
                now_str,
                min_interval=min_interval,
                collection_interval_seconds=collection_interval_seconds,
            )

    def record_snapshots_batch(
        self,
        snapshots: List[Tuple[str, int, int]],
        timestamp: Optional[float] = None,
        min_interval: float = 30.0,
        collection_interval_seconds: Optional[int] = None,
    ) -> int:
        """ثبت دسته‌ای اسنپ‌شات‌ها در یک تراکنش واحد SQLite"""
        if not snapshots:
            return 0

        now = timestamp if timestamp is not None else time.time()
        now_dt = datetime.fromtimestamp(now, TEHRAN_TZ)
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        updated_count = 0

        with self._db_lock, closing(self._get_connection()) as conn, conn:
            cursor = conn.cursor()
            for service_id, up_bytes, down_bytes in snapshots:
                if not service_id:
                    continue
                if self._record_snapshot_with_cursor(
                    cursor,
                    str(service_id),
                    max(0, int(up_bytes or 0)),
                    max(0, int(down_bytes or 0)),
                    now,
                    now_dt,
                    now_str,
                    min_interval=min_interval,
                    collection_interval_seconds=collection_interval_seconds,
                ):
                    updated_count += 1
        return updated_count

    @staticmethod
    def _record_collection_observation(
        cursor: sqlite3.Cursor,
        service_id: str,
        timestamp: float,
        interval_seconds: int,
    ) -> None:
        observed_at = datetime.fromtimestamp(timestamp, TEHRAN_TZ)
        usage_date = observed_at.strftime("%Y-%m-%d")
        expected_interval = max(1, int(interval_seconds))
        cursor.execute("""
            INSERT INTO usage_coverage (
                service_id, usage_date, first_seen, last_seen, sample_count,
                max_gap_seconds, expected_interval_seconds
            ) VALUES (?, ?, ?, ?, 1, 0, ?)
            ON CONFLICT(service_id, usage_date) DO UPDATE SET
                first_seen = MIN(usage_coverage.first_seen, excluded.first_seen),
                last_seen = MAX(usage_coverage.last_seen, excluded.last_seen),
                sample_count = usage_coverage.sample_count
                    + CASE WHEN excluded.last_seen > usage_coverage.last_seen THEN 1 ELSE 0 END,
                max_gap_seconds = MAX(
                    usage_coverage.max_gap_seconds,
                    MAX(0, excluded.last_seen - usage_coverage.last_seen)
                ),
                expected_interval_seconds = MAX(
                    usage_coverage.expected_interval_seconds,
                    excluded.expected_interval_seconds
                );
        """, (service_id, usage_date, timestamp, timestamp, expected_interval))

    @staticmethod
    def _split_interval_across_days(start_dt: datetime, end_dt: datetime) -> List[Tuple[str, float]]:
        """
        تقسیم یک بازه زمانی بین روزهای تقویمی بر اساس نیمه‌شب محلی
        خروجی: لیستی از (تاریخ 'YYYY-MM-DD', ثانیه‌های سپری‌شده در آن روز)
        """
        if end_dt <= start_dt:
            return []

        start_date = start_dt.date()
        end_date = end_dt.date()

        if start_date == end_date:
            duration = (end_dt - start_dt).total_seconds()
            return [(start_date.strftime("%Y-%m-%d"), duration)]

        slices: List[Tuple[str, float]] = []
        curr_dt = start_dt

        while curr_dt < end_dt:
            curr_date = curr_dt.date()
            next_midnight = datetime(
                curr_date.year, curr_date.month, curr_date.day,
                0, 0, 0, tzinfo=TEHRAN_TZ
            ) + timedelta(days=1)

            slice_end = min(end_dt, next_midnight)
            slice_duration = (slice_end - curr_dt).total_seconds()
            if slice_duration > 0:
                slices.append((curr_date.strftime("%Y-%m-%d"), slice_duration))

            curr_dt = slice_end

        return slices

    def get_services_by_order(self, order_id: str) -> List[str]:
        """یافتن تمام شناسه‌های سرویس مرتبط با یک سفارش"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT service_id FROM services WHERE order_id = ?;
            """, (str(order_id),))
            rows = cursor.fetchall()
            return [r["service_id"] for r in rows]

    def get_service_history_info(
        self, service_ids: List[str]
    ) -> Tuple[Optional[str], int, int]:
        """
        دریافت بازهٔ مشاهدهٔ سرویس‌ها و تعداد روزهای پوشش کامل همهٔ سرویس‌ها
        """
        if not service_ids:
            return None, 0, 0

        service_ids = list(dict.fromkeys(str(service_id) for service_id in service_ids if service_id))
        if not service_ids:
            return None, 0, 0

        placeholders = ",".join("?" for _ in service_ids)
        now = time.time()
        today = datetime.fromtimestamp(now, TEHRAN_TZ).date()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"""
                SELECT service_id, MIN(timestamp) AS first_timestamp
                FROM traffic_snapshots
                WHERE service_id IN ({placeholders}) AND timestamp <= ?
                GROUP BY service_id;
            """, service_ids + [now])
            first_seen = {
                row["service_id"]: datetime.fromtimestamp(
                    row["first_timestamp"], TEHRAN_TZ
                ).date()
                for row in cursor.fetchall()
            }

        if not first_seen:
            return None, 0, 0

        first_date = min(first_seen.values())
        latest_service_start = max(first_seen.values())
        if len(first_seen) < len(service_ids):
            latest_service_start = today
        observed_span_days = max(1, (today - first_date).days + 1)
        complete_span_days = max(1, (today - latest_service_start).days + 1)
        return first_date.strftime("%Y-%m-%d"), observed_span_days, complete_span_days

    def get_daily_usage_for_services(
        self,
        service_ids: List[str],
        days: int = 7,
        end_date: Optional[date] = None,
    ) -> Dict[str, Dict[str, int]]:
        """
        دریافت مصرف روزانه تجمیع‌شده برای لیستی از سرویس‌ها
        خروجی دیکشنری بر اساس تاریخ: {'YYYY-MM-DD': {'up': ..., 'down': ..., 'total': ...}}
        """
        if days < 1:
            raise ValueError("days must be at least 1")
        if not service_ids:
            return {}

        service_ids = list(dict.fromkeys(str(service_id) for service_id in service_ids if service_id))
        if not service_ids:
            return {}

        last_date = end_date or datetime.now(TEHRAN_TZ).date()
        start_date = (last_date - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        end_date_str = last_date.strftime("%Y-%m-%d")

        placeholders = ",".join("?" for _ in service_ids)
        query = f"""
            SELECT usage_date,
                   SUM(CASE WHEN up_bytes > 0 THEN up_bytes ELSE 0 END) as total_up,
                   SUM(CASE WHEN down_bytes > 0 THEN down_bytes ELSE 0 END) as total_down,
                   SUM(CASE WHEN total_bytes > 0 THEN total_bytes ELSE 0 END) as total_tot
            FROM daily_usage
            WHERE service_id IN ({placeholders}) AND usage_date BETWEEN ? AND ?
            GROUP BY usage_date
            ORDER BY usage_date ASC;
        """
        params = service_ids + [start_date, end_date_str]

        result = {}
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            for row in cursor.fetchall():
                result[row["usage_date"]] = {
                    "up": row["total_up"] or 0,
                    "down": row["total_down"] or 0,
                    "total": row["total_tot"] or 0,
                }
        return result

    def get_daily_usage_integrity_issues(
        self,
        service_ids: List[str],
        start_date: date,
        end_date: date,
    ) -> int:
        """Count historical daily rows whose stored total disagrees with direction counters."""
        service_ids = list(dict.fromkeys(str(service_id) for service_id in service_ids if service_id))
        if not service_ids:
            return 0

        placeholders = ",".join("?" for _ in service_ids)
        with self._get_connection() as conn:
            row = conn.execute(f"""
                SELECT COUNT(*) AS issue_count
                FROM daily_usage
                WHERE service_id IN ({placeholders})
                  AND usage_date BETWEEN ? AND ?
                  AND (
                      up_bytes < 0 OR down_bytes < 0 OR total_bytes < 0
                      OR total_bytes != up_bytes + down_bytes
                  );
            """, service_ids + [start_date.strftime("%Y-%m-%d"), end_date.strftime("%Y-%m-%d")]).fetchone()
            return row["issue_count"] or 0

    def get_unverified_collection_days(
        self,
        service_ids: List[str],
        start_date: date,
        end_date: date,
        now_dt: datetime,
    ) -> int:
        """Count days without continuous, successful sampling for every requested service."""
        service_ids = list(dict.fromkeys(str(service_id) for service_id in service_ids if service_id))
        if not service_ids:
            return 0

        placeholders = ",".join("?" for _ in service_ids)
        with self._get_connection() as conn:
            rows = conn.execute(f"""
                SELECT service_id, usage_date, first_seen, last_seen,
                       max_gap_seconds, expected_interval_seconds
                FROM usage_coverage
                WHERE service_id IN ({placeholders})
                  AND usage_date BETWEEN ? AND ?;
            """, service_ids + [start_date.strftime("%Y-%m-%d"), end_date.strftime("%Y-%m-%d")]).fetchall()
        coverage = {(row["service_id"], row["usage_date"]): row for row in rows}

        unverified_days = 0
        current_date = start_date
        while current_date <= end_date:
            date_key = current_date.strftime("%Y-%m-%d")
            day_start = datetime.combine(current_date, datetime.min.time(), TEHRAN_TZ)
            day_end = min(day_start + timedelta(days=1), now_dt)
            day_is_verified = True

            for service_id in service_ids:
                row = coverage.get((service_id, date_key))
                if row is None:
                    day_is_verified = False
                    break

                tolerance = max(600, int(row["expected_interval_seconds"]) * 2)
                first_seen = datetime.fromtimestamp(row["first_seen"], TEHRAN_TZ)
                last_seen = datetime.fromtimestamp(row["last_seen"], TEHRAN_TZ)
                if (
                    (first_seen - day_start).total_seconds() > tolerance
                    or (day_end - last_seen).total_seconds() > tolerance
                    or row["max_gap_seconds"] > tolerance
                ):
                    day_is_verified = False
                    break

            if not day_is_verified:
                unverified_days += 1
            current_date += timedelta(days=1)

        return unverified_days

    def get_statistics(self, service_ids: List[str], days: int = 7, lang: str = "fa") -> dict:
        """
        محاسبه آمار کامل ۷ روز اخیر بر اساس داده‌های واقعی
        بدون ساخت داده جعلی!
        """
        if days < 1:
            raise ValueError("days must be at least 1")
        service_ids = list(dict.fromkeys(str(service_id) for service_id in service_ids if service_id))
        now_dt = datetime.now(TEHRAN_TZ)
        today = now_dt.date()

        date_list = [today - timedelta(days=i) for i in reversed(range(days))]
        recorded_map = self.get_daily_usage_for_services(service_ids, days=days, end_date=today)
        first_date, total_historical_days, complete_history_days = self.get_service_history_info(service_ids)
        start_date = date_list[0]
        integrity_issue_count = self.get_daily_usage_integrity_issues(
            service_ids, start_date, today
        )
        unverified_collection_days = self.get_unverified_collection_days(
            service_ids, start_date, today, now_dt
        )

        days_data = []
        total_bytes = 0
        peak_bytes = 0
        peak_date_str = ""
        peak_day_name = ""
        days_with_traffic = 0

        for d in date_list:
            d_str = d.strftime("%Y-%m-%d")
            weekday_idx = d.weekday()
            day_name = PERSIAN_WEEKDAYS.get(weekday_idx, "") if lang == "fa" else ENGLISH_WEEKDAYS.get(weekday_idx, "")

            rec = recorded_map.get(d_str, {"up": 0, "down": 0, "total": 0})
            day_total = rec["total"]
            total_bytes += day_total

            if day_total > 0:
                days_with_traffic += 1

            if day_total > peak_bytes:
                peak_bytes = day_total
                peak_date_str = d_str
                peak_day_name = day_name

            # تبدیل تاریخ به فرمت کوتاه شمسی در صورت زبان فارسی
            short_date = format_short_date(d_str, lang=lang)

            days_data.append({
                "date": d_str,
                "short_date": short_date,
                "day_name": day_name,
                "weekday_idx": weekday_idx,
                "up_bytes": rec["up"],
                "down_bytes": rec["down"],
                "total_bytes": day_total,
                "up_gb": rec["up"] / (1024 ** 3),
                "down_gb": rec["down"] / (1024 ** 3),
                "total_gb": day_total / (1024 ** 3),
                "has_data": d_str in recorded_map
            })

        total_gb = total_bytes / (1024 ** 3)
        peak_gb = peak_bytes / (1024 ** 3)

        # بررسی کافی بودن تاریخچه و محاسبه دقیق تعداد روزهای مؤثر برای میانگین
        has_sufficient_history = True
        history_note = ""
        effective_days = days

        if not first_date:
            has_sufficient_history = False
            effective_days = 1
            history_note = t('stats_collection_just_starte_faa92129a8', lang)
        else:
            first_dt = datetime.strptime(first_date, "%Y-%m-%d").date()
            recorded_span_days = max(1, (today - first_dt).days + 1)
            # در صورتی که عمر سرویس کمتر از ۷ روز باشد، میانگین بر تعداد روزهای واقعی سپری‌شده تقسیم می‌شود نه عدد ۷
            effective_days = min(days, max(1, recorded_span_days))

            if (
                recorded_span_days < days
                or complete_history_days < days
                or unverified_collection_days > 0
            ):
                has_sufficient_history = False
                shamsi_start = format_date_persian(first_date) if lang == "fa" else first_date
                history_parts = [
                    t('collection_has_been_observed_ea983ad0bf', lang, fa_parts=lambda: (f'{shamsi_start}', f'{to_persian_digits(total_historical_days)}'), en_parts=lambda: (f'{total_historical_days}', f'{first_date}'))
                ]
                if complete_history_days < total_historical_days:
                    history_parts.append(
                        t('some_configurations_have_onl_251b9450ce', lang, fa_parts=lambda: (f'{to_persian_digits(complete_history_days)}',), en_parts=lambda: (f'{complete_history_days}',))
                    )
                history_parts.append(
                    t('the_initial_cumulative_count_d4ca9fc276', lang)
                )
                history_note = "".join(history_parts)

        avg_gb = total_gb / effective_days if effective_days > 0 else 0.0
        avg_bytes = int(round(total_bytes / effective_days)) if effective_days > 0 else 0
        sampling_note = (
            t('if_a_sample_interval_crosses_4ef7c45f59', lang)
        )
        history_note = f"{history_note} {sampling_note}".strip()
        if integrity_issue_count:
            integrity_note = (
                t('warning_historical_row_s_dis_66799788ba', lang, fa_parts=lambda: (f'{to_persian_digits(integrity_issue_count)}',), en_parts=lambda: (f'{integrity_issue_count}',))
            )
            history_note = f"{history_note}\n{integrity_note}"
        if unverified_collection_days:
            coverage_note = (
                t('warning_continuous_collectio_9bcb7ccd1f', lang, fa_parts=lambda: (f'{to_persian_digits(unverified_collection_days)}',), en_parts=lambda: (f'{unverified_collection_days}',))
            )
            history_note = f"{history_note}\n{coverage_note}"

        return {
            "days_data": days_data,
            "total_bytes": total_bytes,
            "peak_bytes": peak_bytes,
            "avg_bytes": avg_bytes,
            "effective_days": effective_days,
            "total_gb": total_gb,
            "avg_gb": avg_gb,
            "peak_gb": peak_gb,
            "peak_day_name": peak_day_name or ("-" if lang == "fa" else "-"),
            "peak_date": peak_date_str or ("-" if lang == "fa" else "-"),
            "days_with_traffic": days_with_traffic,
            "has_sufficient_history": has_sufficient_history,
            "history_note": history_note,
            "first_recorded_date": first_date,
            "integrity_issue_count": integrity_issue_count,
            "unverified_collection_days": unverified_collection_days,
        }

    def export_backup_data(self) -> dict:
        """خروجی گرفتن از تمام اطلاعات دیتابیس SQLite برای فایل بکاپ کامل ربات"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            tables = ["services", "traffic_snapshots", "daily_usage", "usage_coverage", "reset_events"]
            backup = {}
            for tbl in tables:
                cursor.execute(f"SELECT * FROM {tbl};")
                rows = cursor.fetchall()
                backup[tbl] = [dict(r) for r in rows]
            return backup

    def import_backup_data(self, backup_dict: dict) -> bool:
        """بازگردانی داده‌های بکاپ به درون دیتابیس SQLite"""
        if not backup_dict or not isinstance(backup_dict, dict):
            return False
        with self._get_connection() as conn:
            cursor = conn.cursor()
            tables = ["services", "traffic_snapshots", "daily_usage", "usage_coverage", "reset_events"]
            for tbl in tables:
                cursor.execute(f"DELETE FROM {tbl};")
            for tbl, rows in backup_dict.items():
                if tbl not in tables or not isinstance(rows, list) or not rows:
                    continue
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    cols = list(row.keys())
                    placeholders = ",".join("?" for _ in cols)
                    col_names = ",".join(cols)
                    cursor.execute(f"""
                        INSERT OR REPLACE INTO {tbl} ({col_names})
                        VALUES ({placeholders});
                    """, list(row.values()))
            conn.commit()
            logger.info("Daily usage database restored successfully from backup.")
            return True

    def clear_all_data(self) -> None:
        """پاکسازی کامل جداول مصرف روزانه در دیتابیس"""
        with self._db_lock, closing(self._get_connection()) as conn, conn:
            cursor = conn.cursor()
            for tbl in ("reset_events", "usage_coverage", "daily_usage", "traffic_snapshots", "services"):
                cursor.execute(f"DELETE FROM {tbl};")
        logger.info("Daily usage SQLite tables cleared.")


# ====================================================================
# 2. Modern Dashboard Chart Generator (Matplotlib, Vazirmatn, RTL)
# ====================================================================

class DailyUsageChartRenderer:
    """
    تولیدکننده نمودار مصرف با ظاهر داشبورد تیره پریمیوم
    طراحی شده برای مشاهده با کیفیت بالا روی موبایل تلگرام
    پشتیبانی کامل از چیدمان راست‌به‌چپ (RTL) و تشخیص خودکار واحدهای مگابایت و گیگابایت
    """

    @classmethod
    def render(cls, stats: dict, lang: str = "fa") -> bytes:
        """
        رسم نمودار در حافظه و بازگرداندن بایت‌های PNG
        """
        days_data = stats.get("days_data", [])
        total_gb = stats.get("total_gb", 0.0)
        avg_gb = stats.get("avg_gb", 0.0)
        peak_gb = stats.get("peak_gb", 0.0)
        peak_day = stats.get("peak_day_name", "-")

        is_rtl = (lang == "fa")

        # تشخیص خودکار مقیاس بر اساس اوج مصرف (اگر کل روزها زیر 1 گیگابایت باشد، بر حسب مگابایت رسم می‌شود)
        max_val_gb = max((d["total_gb"] for d in days_data), default=0.0)
        use_mb = (max_val_gb < 1.0)

        # ساخت شیء ایزوله Figure و Canvas بدون استفاده از وضعیت گلوبال pyplot
        fig = Figure(figsize=(10, 5.8), dpi=140)
        try:
            canvas = FigureCanvasAgg(fig)
            ax = fig.add_subplot(1, 1, 1)

            # اعمال چیدمان راست‌به‌چپ (RTL) در زبان فارسی
            if is_rtl:
                ax.invert_xaxis()
                ax.yaxis.tick_right()
                ax.yaxis.set_label_position("right")

            # رنگ‌بندی تیره مدرن داشبورد
            fig_bg = "#0B0F19"
            card_bg = "#111827"
            grid_color = "#334155"
            text_light = "#F8FAFC"
            text_muted = "#94A3B8"
            cyan_primary = "#06B6D4"
            cyan_accent = "#38BDF8"
            peak_color = "#10B981"  # رنگ سبز زمردی برای اوج مصرف

            fig.patch.set_facecolor(fig_bg)
            ax.set_facecolor(card_bg)

            # خطوط راهنمای افقی
            ax.grid(axis='y', linestyle='--', alpha=0.3, color=grid_color, zorder=1)
            ax.set_axisbelow(True)

            x_indices = list(range(len(days_data)))

            if use_mb:
                usage_values = [d["total_gb"] * 1024 for d in days_data]
                max_val = max(usage_values) if usage_values else 100.0
                y_max = max(max_val * 1.30, 50.0)
                y_unit_label = "مگابایت" if is_rtl else "MB"
            else:
                usage_values = [d["total_gb"] for d in days_data]
                max_val = max_val_gb if max_val_gb else 1.0
                y_max = max(max_val * 1.30, 0.5)
                y_unit_label = "گیگابایت" if is_rtl else "GB"

            # ساخت رنگ میله‌ها (میله اوج مصرف برجسته می‌شود)
            colors = []
            edge_colors = []
            for v in usage_values:
                if v > 0 and math.isclose(v, max_val, rel_tol=1e-3):
                    colors.append(peak_color)
                    edge_colors.append("#34D399")
                else:
                    colors.append(cyan_primary)
                    edge_colors.append(cyan_accent)

            bars = ax.bar(
                x_indices,
                usage_values,
                width=0.48,
                color=colors,
                edgecolor=edge_colors,
                linewidth=1.2,
                zorder=3,
                alpha=0.92
            )

            # برچسب حجم بالای هر میله با تشخیص خودکار MB و GB
            bar_fp = get_font_properties(is_bold=True, size=9.5)
            for bar, d, val in zip(bars, days_data, usage_values):
                height = bar.get_height()
                gb = d["total_gb"]
                if gb <= 0:
                    lbl = "۰" if is_rtl else "0"
                elif gb < 1.0:
                    mb = gb * 1024
                    lbl = f"{to_persian_digits(f'{mb:.0f}')} مگ" if is_rtl else f"{mb:.0f} MB"
                else:
                    lbl = f"{to_persian_digits(f'{gb:.2f}')} گیگ" if is_rtl else f"{gb:.2f} GB"

                ax.text(
                    bar.get_x() + bar.get_width() / 2.0,
                    height + max(y_max * 0.025, 0.03),
                    lbl,
                    fontproperties=bar_fp,
                    ha='center', va='bottom',
                    color=text_light,
                    zorder=4
                )

            # برچسب محور X (روز هفته + تاریخ شمسی در فارسی)
            x_labels = [
                f"{format_persian_text(d['day_name'])}\n{to_persian_digits(d['short_date']) if is_rtl else d['short_date']}"
                for d in days_data
            ]

            xtick_fp = get_font_properties(is_bold=False, size=10.0)
            ax.set_xticks(x_indices)
            ax.set_xticklabels(x_labels, fontproperties=xtick_fp, color=text_muted)
            for tick in ax.get_xticklabels():
                tick.set_fontproperties(xtick_fp)
                tick.set_color(text_muted)

            # محور Y و برچسب واحد خودکار
            ytick_fp = get_font_properties(is_bold=False, size=9.0)
            ax.tick_params(axis='y', colors=text_muted, labelsize=9)
            for tick in ax.get_yticklabels():
                tick.set_fontproperties(ytick_fp)
                tick.set_color(text_muted)

            ylabel_fp = get_font_properties(is_bold=False, size=10.5)
            y_label_text = format_persian_text(f"مصرف اینترنت ({y_unit_label})") if is_rtl else f"Internet Usage ({y_unit_label})"
            ax.set_ylabel(y_label_text, fontproperties=ylabel_fp, color=text_muted, labelpad=12)
            ax.set_ylim(0, y_max)

            # زیباسازی حاشیه‌ها
            for spine in ['top', 'left' if is_rtl else 'right']:
                ax.spines[spine].set_visible(False)
            for spine in ['right' if is_rtl else 'left', 'bottom']:
                ax.spines[spine].set_color(grid_color)
                ax.spines[spine].set_linewidth(1.0)

            # عنوان داشبورد
            title_fp = get_font_properties(is_bold=True, size=14.5)
            title = format_persian_text("نمودار مصرف روزانه اینترنت (۷ روز اخیر)") if is_rtl else "Daily Internet Usage (Last 7 Days)"
            fig.text(0.5, 0.94, title, fontproperties=title_fp, ha='center', va='top', color=text_light)

            # کارت آماری بالای نمودار با تشخیص خودکار مگابایت و گیگابایت
            def _fmt_brief(gb_val):
                if gb_val >= 1.0:
                    return f"{to_persian_digits(f'{gb_val:.2f}')} گیگ" if is_rtl else f"{gb_val:.2f} GB"
                else:
                    mb = gb_val * 1024
                    if mb >= 10:
                        return f"{to_persian_digits(f'{mb:.1f}')} مگ" if is_rtl else f"{mb:.1f} MB"
                    elif mb > 0:
                        return f"{to_persian_digits(f'{mb:.2f}')} مگ" if is_rtl else f"{mb:.2f} MB"
                    else:
                        return "۰ مگ" if is_rtl else "0 MB"

            tot_str = _fmt_brief(total_gb)
            avg_str = _fmt_brief(avg_gb) + ("/روز" if is_rtl else "/day")
            peak_str = _fmt_brief(peak_gb) + (f" ({peak_day})" if peak_day != "-" else "")

            if is_rtl:
                summary_raw = f"مجموع: {tot_str}  •  میانگین: {avg_str}  •  اوج: {peak_str}"
                summary_text = format_persian_text(summary_raw)
            else:
                summary_text = f"Total: {tot_str}  •  Average: {avg_str}  •  Peak: {peak_str}"

            summary_fp = get_font_properties(is_bold=True, size=10.5)
            fig.text(0.5, 0.88, summary_text, fontproperties=summary_fp, ha='center', va='top', color=cyan_accent)

            fig.subplots_adjust(top=0.82, bottom=0.15, left=0.08 if is_rtl else 0.10, right=0.92 if is_rtl else 0.96)

            buf = io.BytesIO()
            fig.savefig(buf, format='png', facecolor=fig.get_facecolor(), edgecolor='none', bbox_inches='tight')

            return buf.getvalue()
        finally:
            fig.clear()


# نمونه یکتای سراسری از استور
usage_store = DailyUsageStore()


# ====================================================================
# 3. Unified Traffic Fetcher & Background Collector
# ====================================================================

async def fetch_client_total_traffic(
    email: str,
    get_inbounds_func=None,
    get_client_traffic_func=None
) -> Optional[Dict[str, int]]:
    """
    دریافت ترافیک دقیق کلاینت از پنل 3X-UI.
    در 3X-UI، جدول client_traffics برای هر ایمیل سراسری و یکتا است.
    این تابع تضمین می‌کند هم تسک پس‌زمینه و هم درخواست لحظه‌ای کاربر،
    دقیقاً از داده همسان استفاده کنند و ترافیک در صورت وجود در چند اینباند ضرب نشود.
    """
    if not email:
        return None

    email_str = str(email).strip()

    # ۱. اولویت اول: استعلام مستقیم از API ترافیک تک کلاینت (/panel/api/clients/traffic/{email})
    # این متد منبع اصلی و معتبر داده در 3X-UI است و مقدار واقعی سراسری را بدون ضرب اینباندی برمی‌گرداند.
    if get_client_traffic_func:
        try:
            live_traff = await get_client_traffic_func(email_str)
            if live_traff and isinstance(live_traff, dict):
                if live_traff.get("up") is not None and live_traff.get("down") is not None:
                    up = int(live_traff["up"])
                    down = int(live_traff["down"])
                    if up >= 0 and down >= 0:
                        result = {'up': up, 'down': down, 'total': up + down}
                        if live_traff.get("total") is not None:
                            try:
                                result['limit_bytes'] = max(0, int(live_traff["total"]))
                            except (TypeError, ValueError):
                                pass
                        return result
                logger.warning("Client traffic API response for %s lacks valid upload/download counters.", email_str)
        except Exception as e:
            logger.debug(f"Error querying traffic for client {email}: {e}")

    # ۲. فال‌بک: در صورت عدم دسترسی به API تک کلاینت، استعلام از لیست اینباندها
    if get_inbounds_func:
        try:
            inbounds = await get_inbounds_func(include_disabled=True)
            if inbounds and isinstance(inbounds, list):
                max_up = 0
                max_down = 0
                max_limit = None
                found = False

                for inbound in inbounds:
                    if not isinstance(inbound, dict):
                        continue
                    client_stats = inbound.get('clientStats', [])
                    if isinstance(client_stats, str):
                        try:
                            client_stats = json.loads(client_stats)
                        except Exception:
                            client_stats = []

                    if isinstance(client_stats, list):
                        for stat in client_stats:
                            if not isinstance(stat, dict):
                                continue
                            if stat.get('email') and str(stat['email']).strip() == email_str:
                                if stat.get('up') is None or stat.get('down') is None:
                                    continue
                                try:
                                    up = int(stat['up'])
                                    down = int(stat['down'])
                                    if up < 0 or down < 0:
                                        continue
                                    max_up = max(max_up, up)
                                    max_down = max(max_down, down)
                                    if stat.get('total') is not None:
                                        stat_total = max(0, int(stat['total']))
                                        max_limit = stat_total if max_limit is None else max(max_limit, stat_total)
                                    found = True
                                except (TypeError, ValueError, OverflowError):
                                    pass

                if found:
                    result = {'up': max_up, 'down': max_down, 'total': max_up + max_down}
                    if max_limit is not None:
                        result['limit_bytes'] = max_limit
                    return result
        except Exception as e:
            logger.debug(f"Error fetching traffic from inbounds for {email}: {e}")

    return None


class DailyUsageCollector:
    """
    تسک پس‌زمینه جمع‌آوری دوره‌ای ترافیک از پنل Sanaei
    با استفاده از یک درخواست بهینه به inbounds
    """

    def __init__(self, store: DailyUsageStore = usage_store):
        self.store = store
        self._running = False
        self._missing_client_cache: Dict[str, float] = {}
        self._missing_cache_warned: set = set()

    async def start(
        self,
        get_inbounds_func,
        get_approved_emails_func,
        interval_seconds: int = 300,
        get_client_traffic_func=None,
    ):
        """
        اجرای تسک دوره‌ای در پس‌زمینه بدون بلاک کردن ربات
        """
        from core.task_manager import (
            consume_force_run,
            get_task_interval,
            record_task_finish,
            record_task_start,
            sleep_interruptible,
            wait_until_task_enabled,
        )

        self._running = True
        cur_interval = get_task_interval("daily_usage_collector") or interval_seconds
        logger.info("Daily usage periodic collection task started (interval: %d seconds)", cur_interval)

        while self._running:
            try:
                await wait_until_task_enabled("daily_usage_collector")
                if not self._running:
                    break
                consume_force_run("daily_usage_collector")
                cur_interval = get_task_interval("daily_usage_collector") or interval_seconds
                started = record_task_start("daily_usage_collector")
                try:
                    await self.collect_all(
                        get_inbounds_func,
                        get_approved_emails_func,
                        get_client_traffic_func=get_client_traffic_func,
                        interval_seconds=cur_interval,
                    )
                    record_task_finish("daily_usage_collector", started)
                except asyncio.CancelledError:
                    record_task_finish("daily_usage_collector", started, "cancelled")
                    raise
                except Exception as e:
                    record_task_finish("daily_usage_collector", started, str(e))
                    raise
            except asyncio.CancelledError:
                logger.info("Daily usage collection task cancelled.")
                break
            except Exception as e:
                logger.error(f"Error in daily usage periodic collection task: {e}", exc_info=True)

            try:
                cur_interval = get_task_interval("daily_usage_collector") or interval_seconds
                await sleep_interruptible("daily_usage_collector", cur_interval)
            except asyncio.CancelledError:
                break

    async def collect_all(
        self,
        get_inbounds_func,
        get_approved_emails_func,
        get_client_traffic_func=None,
        interval_seconds: int = 300,
    ) -> int:
        """
        یک نوبت استعلام از تمام اینباندها و ثبت اسنپ‌شات کلاینت‌ها
        """
        try:
            approved_emails = {
                str(email).strip()
                for email in (get_approved_emails_func() or [])
                if email and str(email).strip()
            }
            if not approved_emails:
                logger.debug("No valid emails for usage collection.")
                return 0

            inbounds_ok = False
            try:
                inbounds = await get_inbounds_func(include_disabled=True)
                if isinstance(inbounds, list):
                    inbounds_ok = True
                else:
                    logger.warning("Inbounds response invalid for usage collection; using client API.")
                    inbounds = []
            except Exception:
                logger.exception("Failed to retrieve inbounds for usage collection.")
                inbounds = []

            # تجمیع مصرف بر اساس email در صورتی که کلاینت در چند اینباند باشد
            client_traffics: Dict[str, Dict[str, int]] = {}
            panel_client_emails = set()

            for inbound in inbounds:
                if not isinstance(inbound, dict):
                    continue

                settings = inbound.get('settings', {})
                if isinstance(settings, str):
                    try:
                        settings = json.loads(settings)
                    except Exception:
                        settings = {}
                if isinstance(settings, dict):
                    for client in settings.get('clients', []) or []:
                        if isinstance(client, dict) and client.get('email'):
                            panel_client_emails.add(str(client['email']).strip())

                client_stats = inbound.get('clientStats', [])
                if isinstance(client_stats, str):
                    try:
                        client_stats = json.loads(client_stats)
                    except Exception:
                        client_stats = []

                if isinstance(client_stats, list):
                    for stat in client_stats:
                        if not isinstance(stat, dict):
                            continue
                        email = stat.get('email')
                        if not email:
                            continue

                        email_str = str(email).strip()
                        if email_str not in approved_emails:
                            continue

                        if stat.get('up') is None or stat.get('down') is None:
                            continue
                        try:
                            up = int(stat['up'])
                            down = int(stat['down'])
                        except (TypeError, ValueError, OverflowError):
                            continue
                        if up < 0 or down < 0:
                            continue

                        self._missing_client_cache.pop(email_str, None)
                        self._missing_cache_warned.discard(email_str)

                        # در 3X-UI هر ایمیل رکورد یکتا در client_traffics دارد.
                        # اگر کلاینت در چند اینباند عضو باشد، نباید ترافیک آن ضرب شود.
                        if email_str not in client_traffics:
                            client_traffics[email_str] = {'up': up, 'down': down}
                        else:
                            client_traffics[email_str]['up'] = max(client_traffics[email_str]['up'], up)
                            client_traffics[email_str]['down'] = max(client_traffics[email_str]['down'], down)

            # جمع‌آوری مصرف کلاینت‌های پنل دوم (وایرگارد Azumi) به صورت ایزوله
            try:
                from database import orders as _all_orders
                from services.wg_panel_api import wg_get_all_peers, wg_is_enabled as _wg_is_enabled
                from services.wg_panel_service import (
                    get_order_wg_config_file,
                    get_order_wg_peer_name,
                    is_wg_panel_order,
                    wg_peer_to_xui_models,
                )
                if _wg_is_enabled():
                    wg_cfgs_needed = set()
                    wg_approved_peers = set()
                    for _o in list(_all_orders.values()):
                        if (
                            isinstance(_o, dict)
                            and _o.get("status") == "approved"
                            and is_wg_panel_order(_o)
                        ):
                            _pname = get_order_wg_peer_name(_o)
                            if _pname and _pname in approved_emails:
                                wg_cfgs_needed.add(get_order_wg_config_file(_o))
                                wg_approved_peers.add(_pname)
                    for _wg_cfg in wg_cfgs_needed:
                        _peers = await wg_get_all_peers(_wg_cfg, fetch_all=True)
                        if not _peers:
                            continue
                        for _p in _peers:
                            if not isinstance(_p, dict):
                                continue
                            _pname = str(_p.get("peer_name") or "").strip()
                            if not _pname or _pname not in wg_approved_peers:
                                continue
                            panel_client_emails.add(_pname)
                            _, _tr = wg_peer_to_xui_models(_p)
                            if _tr:
                                client_traffics[_pname] = {
                                    "up": int(_tr.get("up", 0)),
                                    "down": int(_tr.get("down", 0)),
                                }
            except Exception as _wg_du_err:
                logger.debug(f"WG daily usage collection skipped/error: {_wg_du_err}")

            now_poll = time.time()
            missing_emails = approved_emails.difference(client_traffics)
            for email in missing_emails:
                if not get_client_traffic_func:
                    if email not in self._missing_cache_warned:
                        self._missing_cache_warned.add(email)
                        logger.warning(
                            "No record in clientStats for client %s and fallback API is not configured.",
                            email,
                        )
                    continue
                if self._missing_client_cache.get(email, 0.0) > now_poll:
                    continue
                traffic = await fetch_client_total_traffic(
                    email,
                    get_client_traffic_func=get_client_traffic_func,
                )
                if traffic:
                    self._missing_client_cache.pop(email, None)
                    self._missing_cache_warned.discard(email)
                    client_traffics[email] = {
                        "up": traffic["up"],
                        "down": traffic["down"],
                    }
                else:
                    if inbounds_ok:
                        ttl = 3600.0 if email not in panel_client_emails else 1800.0
                        self._missing_client_cache[email] = now_poll + ttl
                    if email not in self._missing_cache_warned:
                        self._missing_cache_warned.add(email)
                        logger.warning(
                            "Failed to retrieve usage for client %s from clientStats and fallback API.",
                            email,
                        )
                    else:
                        logger.debug(
                            "Client %s still absent from clientStats and fallback API.",
                            email,
                        )

            if len(self._missing_client_cache) > 2000:
                self._missing_client_cache = {
                    k: v for k, v in self._missing_client_cache.items() if v > now_poll
                }
            if len(self._missing_cache_warned) > 2000:
                self._missing_cache_warned.clear()

            now = time.time()
            snapshot_items = [
                (email, traff['up'], traff['down'])
                for email, traff in client_traffics.items()
            ]
            updated_count = await asyncio.to_thread(
                self.store.record_snapshots_batch,
                snapshot_items,
                now,
                30.0,
                interval_seconds,
            )

            if updated_count > 0:
                logger.info("Periodic usage snapshot recorded: %d clients updated.", updated_count)
            return updated_count

        except Exception as e:
            logger.error(f"Error in collect_all for daily usage: {e}", exc_info=True)
            return 0


usage_collector = DailyUsageCollector(usage_store)


# ====================================================================
# 4. Telegram UI & Presentation Handler
# ====================================================================

def _resolve_order_limit_bytes(
    client_info: Optional[dict],
    live_traffic_data: Optional[dict],
    order: Optional[dict],
) -> Optional[int]:
    """Resolve total allocated volume limit in bytes (0 means unlimited)."""
    if isinstance(client_info, dict) and 'totalGB' in client_info:
        try:
            return max(0, int(client_info.get('totalGB') or 0))
        except (TypeError, ValueError):
            pass

    if isinstance(live_traffic_data, dict) and live_traffic_data.get('limit_bytes') is not None:
        try:
            return max(0, int(live_traffic_data.get('limit_bytes') or 0))
        except (TypeError, ValueError):
            pass

    if isinstance(order, dict):
        vol = order.get('volume')
        if isinstance(vol, str) and vol.strip().lower() in ("unlimited", "نامحدود", "0"):
            return 0
        try:
            vol_num = float(vol)
            if vol_num <= 0:
                return 0
            return int(round(vol_num * (1024 ** 3)))
        except (TypeError, ValueError):
            pass

    return None


def _build_remaining_volume_forecast(
    limit_bytes: Optional[int],
    live_traffic_data: Optional[dict],
    avg_bytes: int,
    lang: str = "fa",
) -> str:
    """Build a friendly one-line forecast based on remaining volume and daily average."""
    if limit_bytes == 0:
        return t('daily_usage_forecast_unlimited', lang)

    if limit_bytes is None or not isinstance(live_traffic_data, dict):
        return ""

    used_bytes = max(0, int(live_traffic_data.get('total') or 0))
    remaining_bytes = max(0, limit_bytes - used_bytes)

    if remaining_bytes <= 0:
        return t('daily_usage_forecast_exhausted', lang)

    if avg_bytes <= 0:
        rem_text = format_traffic_auto(remaining_bytes, lang=lang)
        return t(
            'daily_usage_forecast_no_avg',
            lang,
            fa_parts=lambda: (rem_text,),
            en_parts=lambda: (rem_text,),
        )

    est_days = remaining_bytes / avg_bytes
    if est_days < 1.0:
        est_hours = max(1, int(round(est_days * 24)))
        if est_hours >= 24:
            return t('daily_usage_forecast_day_one', lang)
        if est_hours == 1:
            return t('daily_usage_forecast_hour_one', lang)
        hours_str = to_persian_digits(str(est_hours)) if lang == "fa" else str(est_hours)
        return t(
            'daily_usage_forecast_hours',
            lang,
            fa_parts=lambda: (hours_str,),
            en_parts=lambda: (hours_str,),
        )

    days_rounded = max(1, int(round(est_days)))
    if days_rounded > 365:
        return t('daily_usage_forecast_over_year', lang)
    if days_rounded == 1:
        return t('daily_usage_forecast_day_one', lang)

    days_str = to_persian_digits(str(days_rounded)) if lang == "fa" else str(days_rounded)
    return t(
        'daily_usage_forecast_days',
        lang,
        fa_parts=lambda: (days_str,),
        en_parts=lambda: (days_str,),
    )


async def handle_daily_usage_request(
    callback: CallbackQuery,
    order_id: int,
    from_view: int = 0,
    get_order_func=None,
    get_inbounds_func=None,
    get_client_traffic_func=None,
    get_client_info_func=None,
    lang: str = "fa"
):
    """
    هندلر اختصاصی کلیک روی دکمه '📊 آمار مصرف روزانه'
    - دریافت اسنپ‌شات لحظه‌ای با استفاده از تابع تجمیعی همسان
    - ثبت مستقیم شمارنده زنده بدون تغییر داده‌های تاریخی هنگام نمایش نمودار
    - استخراج آمار واقعی ۷ روز اخیر (با تاریخ شمسی برای فارسی)
    - رندر نمودار داشبوردی راست‌به‌چپ با تفکیک هوشمند MB و GB
    - ارسال تصویر همراه با کپشن تفصیلی و راست‌به‌چپ
    """
    user_id = callback.from_user.id

    if not get_order_func:
        await callback.answer("خطا در بازیابی سفارش", show_alert=True)
        return

    order = get_order_func(str(order_id))
    if not order or order.get('user_id') != user_id:
        await callback.answer(
            t('order_not_found_075d800b08', lang),
            show_alert=True
        )
        return

    await callback.answer(
        t('generating_daily_usage_chart_0074b17db6', lang),
        show_alert=False
    )

    # شناسایی سرویس‌ها
    email = (order.get('email') or order.get('wg_peer_name') or '').strip()
    service_ids = []
    if email and str(email).strip():
        service_ids.append(str(email).strip())

    # استخراج سرویس‌های دیگر سفارش در صورت وجود چند کانفیگ
    for ib in order.get('inbound_details', []):
        if isinstance(ib, dict):
            ib_email = ib.get('email')
            if ib_email and str(ib_email).strip() not in service_ids:
                service_ids.append(str(ib_email).strip())

    if not service_ids:
        service_ids = [f"order_{order_id}"]

    # ثبت سرویس‌ها در دیتابیس SQLite (بدون مسدود کردن Event Loop)
    def _register_all_services():
        for s_id in service_ids:
            usage_store.register_service(
                service_id=s_id,
                order_id=str(order_id),
                user_id=user_id,
                email=email or s_id,
                title=f"Order #{order_id}"
            )

    await asyncio.to_thread(_register_all_services)

    # دریافت لحظه‌ای ترافیک دقیق با استفاده از منطق تجمیعی یکپارچه
    live_traffic_data = None
    client_info = None
    if email:
        if get_client_info_func:
            live_traffic_data, client_info = await asyncio.gather(
                fetch_client_total_traffic(
                    email=email,
                    get_inbounds_func=get_inbounds_func,
                    get_client_traffic_func=get_client_traffic_func
                ),
                get_client_info_func(email),
                return_exceptions=True,
            )
            if isinstance(live_traffic_data, Exception):
                logger.debug(f"Error fetching live traffic for {email}: {live_traffic_data}")
                live_traffic_data = None
            if isinstance(client_info, Exception):
                logger.debug(f"Error fetching client info for {email}: {client_info}")
                client_info = None
        else:
            live_traffic_data = await fetch_client_total_traffic(
                email=email,
                get_inbounds_func=get_inbounds_func,
                get_client_traffic_func=get_client_traffic_func
            )
        if live_traffic_data:
            # Rendering the chart must not rewrite historical totals or counter baselines.
            await asyncio.to_thread(
                usage_store.record_snapshot,
                email,
                live_traffic_data['up'],
                live_traffic_data['down'],
            )

    # محاسبه آمار ۷ روز گذشته
    stats = await asyncio.to_thread(usage_store.get_statistics, service_ids, 7, lang)

    # رندر نمودار در ترد مجزا تا Event Loop ربات بلاک نشود
    chart_png = await asyncio.to_thread(DailyUsageChartRenderer.render, stats, lang)

    # ساخت کپشن پیام با تشخیص خودکار مگابایت و گیگابایت و نشانگر جهت راست‌به‌چپ
    total_bytes = stats.get("total_bytes", 0)
    peak_bytes = stats.get("peak_bytes", 0)
    avg_bytes = stats.get("avg_bytes", total_bytes)
    peak_day = stats.get("peak_day_name", "-")

    if lang == "fa":
        tot_text = format_traffic_auto(total_bytes, lang="fa")
        avg_text = format_traffic_auto(avg_bytes, lang="fa")
        peak_text = f"{format_traffic_auto(peak_bytes, lang='fa')} ({peak_day})" if peak_bytes > 0 else t('none_ea28e8d98b', lang)
        
        # استفاده از نشانگر یونیکد RLM (\u200f) در ابتدای هر خط برای تضمین رندر راست‌به‌چپ در تلگرام
        caption = t('b_daily_internet_usage_repor_e03b988112', lang, fa_parts=lambda: (f'{tot_text}', f'{avg_text}', f'{peak_text}'))
    else:
        tot_text = format_traffic_auto(total_bytes, lang="en")
        avg_text = format_traffic_auto(avg_bytes, lang="en")
        peak_text = f"{format_traffic_auto(peak_bytes, lang='en')} ({peak_day})" if peak_bytes > 0 else t('none_ea28e8d98b', lang)

        caption = t('b_daily_internet_usage_repor_e03b988112', lang, en_parts=lambda: (f'{tot_text}', f'{avg_text}', f'{peak_text}'))

    limit_bytes = _resolve_order_limit_bytes(client_info, live_traffic_data, order)
    forecast_line = _build_remaining_volume_forecast(limit_bytes, live_traffic_data, avg_bytes, lang=lang)
    if forecast_line:
        caption = f"{caption.rstrip()}\n{forecast_line}"

    # ساخت کیبورد بازگشت
    back_callback = f"view_config_{order_id}" if from_view != 2 else f"show_text_{order_id}"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t('back_to_config_f15bf8e1cd', lang),
                    callback_data=back_callback,
                    style="primary"
                ),
                InlineKeyboardButton(
                    text=t('main_menu_0cdd07a7cc', lang),
                    callback_data="back_to_main",
                    style="danger"
                ),
            ]
        ]
    )

    photo_file = BufferedInputFile(chart_png, filename=f"daily_usage_{order_id}.png")

    try:
        try:
            await callback.message.delete()
        except Exception:
            pass

        await callback.message.answer_photo(
            photo=photo_file,
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard
        )
    except Exception as e:
        logger.error(f"Error sending daily usage chart: {e}")
        await callback.message.answer(
            caption,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard
        )
