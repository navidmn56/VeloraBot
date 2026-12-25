"""
====================================================================
VeloraBot - SMS Payment Verification System (Hardened & Audited v2)
====================================================================
Architecture & Security Guarantee:
1. Exclusively binds to 127.0.0.1:8088 (Localhost only)
   - Zero exposure to public ports.
   - Zero conflict with Port 443 / Xray Reality / Caddy.
   - Exposed securely to Android SMS Forwarder via Cloudflare Tunnel.
2. Records SMS processing statuses in the database without logging request bodies or credentials.
3. Strict Temporal Validation:
   - Bank SMS transaction time MUST fall strictly between order creation and reservation expiry.
   - Rejects any transaction timestamped prior to order creation (clock skew margin: max 60s).
4. Strict Currency & Digit Validation:
   - Rejects Rial amounts not divisible by 10 (never silently truncates).
   - Supports both 2-digit (05/08/22) and 4-digit (1405/08/22) Jalali years.
5. Concurrency & Database-Level Uniqueness:
   - Atomic SQLite reservations with Partial Unique Indexes.
   - Full IntegrityError handling on duplicate webhook retries (Zero HTTP 500 crashes).
====================================================================
"""

import os
import re
import hmac
import html
import json
import time
import random
import hashlib
import logging
import sqlite3
import secrets
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List, Tuple

from aiohttp import web
from aiogram import F
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from aiogram.enums import ParseMode
from utils.guards import admin_only
from strings import t

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

DB_PATH = os.path.join(DATA_DIR, "sms_payments.db")
logger = logging.getLogger("sms_payment")

# Iran Timezone (UTC +03:30 permanently)
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))


# ══════════════════════════════════════════════════════════════════════
# ۱. اعتبارسنجی و تبدیل دقیق تقویم جلالی با در نظر گرفتن سال‌های کبیسه
# ══════════════════════════════════════════════════════════════════════

def is_jalali_leap_year(jy: int) -> bool:
    """بررسی کبیسه بودن سال جلالی بر اساس چرخه استاندارد ۳۳ ساله"""
    remainder = (jy + 38) % 33
    return remainder in (1, 5, 9, 13, 17, 22, 26, 30)


def validate_jalali_date(jy: int, jm: int, jd: int) -> bool:
    """اعتبارسنجی تقویمی روز و ماه شمسی"""
    if jy < 1300 or jy > 1500:
        return False
    if jm < 1 or jm > 12:
        return False
    if jd < 1:
        return False

    if 1 <= jm <= 6:
        return jd <= 31
    elif 7 <= jm <= 11:
        return jd <= 30
    elif jm == 12:
        return jd <= (30 if is_jalali_leap_year(jy) else 29)
    return False


def jalali_to_gregorian(jy: int, jm: int, jd: int) -> Tuple[int, int, int]:
    """تبدیل تقویم جلالی به گرگوری (میلادی)"""
    if not validate_jalali_date(jy, jm, jd):
        raise ValueError(f"Invalid Jalali date: {jy}/{jm}/{jd}")

    jy += 1595
    days = -355668 + (365 * jy) + ((jy // 33) * 8) + (((jy % 33) + 3) // 4) + jd
    if jm < 7:
        days += (jm - 1) * 31
    else:
        days += ((jm - 7) * 30) + 186
    gy = 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        days -= 1
        gy += 100 * (days // 36524)
        days %= 36524
        if days >= 365:
            days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += ((days - 1) // 365)
        days = (days - 1) % 365
    gd = days + 1
    if (gy % 4 == 0 and gy % 100 != 0) or (gy % 400 == 0):
        sal_a = [0, 31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    else:
        sal_a = [0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    gm = 0
    while gm < 13 and gd > sal_a[gm]:
        gd -= sal_a[gm]
        gm += 1
    return gy, gm, gd


def normalize_digits(text: str) -> str:
    """تبدیل تمام ارقام فارسی و عربی و کاراکترهای مخفی به استاندارد انگلیسی"""
    if not text:
        return ""
    persian_arabic = "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩"
    english = "01234567890123456789"
    res = str(text).translate(str.maketrans(persian_arabic, english))
    # حذف کاراکترهای نیم‌فاصله و جهت‌دهی مخفی یونیکد و تبدیل کامای فارسی
    res = res.replace("٬", ",").replace("،", ",").replace("\u200c", " ").replace("\u200f", "").replace("\u200e", "")
    return res


def normalize_sender(sender: str) -> str:
    """نرمال‌سازی دقیق شناسه فرستنده (شماره یا نام) برای تطبیق قطعی بدون تطبیق جزئی"""
    raw = normalize_digits(sender or "").strip().lower()
    if not raw:
        return ""
    compact = re.sub(r"[\s\-\.\(\)]+", "", raw)
    if re.fullmatch(r"\+?\d+", compact):
        digits = compact.lstrip("+")
        if digits.startswith("0098"):
            digits = digits[2:]
        if digits.startswith("09") and len(digits) == 11:
            return "98" + digits[1:]
        if digits.startswith("98") and not (len(digits) == 12 and digits[2] == "9"):
            stripped = digits[2:]
            if stripped:
                return stripped
        return digits
    return re.sub(r"\s+", " ", raw)


# ══════════════════════════════════════════════════════════════════════
# ۲. پارسر تخصصی و سخت‌گیرانه بلوبانک (Blubank SMS Parser)
# ══════════════════════════════════════════════════════════════════════

class BlubankSMSParser:
    """
    پارسر دقیق و سخت‌گیرانه پیامک واریز بلوبانک با لاگ کامل علت رد شدن هر پیامک
    """

    @classmethod
    def parse(cls, sender: str, raw_text: str, allowed_senders: List[str]) -> Tuple[Optional[Dict[str, Any]], str]:
        """
        خروجی: (parsed_dict_or_None, reason_message)
        """
        clean_text = normalize_digits(raw_text or "").strip()

        # ۱. بررسی لیست فرستندگان مجاز تنظیم‌شده توسط ادمین (بدون لیست پیش‌فرض)
        allowed_set = {normalize_sender(s) for s in (allowed_senders or []) if normalize_sender(s)}
        if not allowed_set:
            return None, "هیچ فرستنده مجازی توسط ادمین تعریف نشده است"

        norm_sender = normalize_sender(sender)
        if not norm_sender or norm_sender not in allowed_set:
            return None, f"فرستنده نامعتبر است: '{sender}'"

        # ۲. بررسی عنوان بلوبانک در متن
        if "بلو" not in clean_text and "blubank" not in clean_text.lower():
            return None, "کلمه 'بلو' یا 'blubank' در متن پیامک یافت نشد"

        # ۳. رد کامل هرگونه تراکنش برداشتی
        if re.search(r"برداشت|خرید|انتقال\s*از\s*حساب|کسر|کارمزد", clean_text):
            return None, "پیامک مربوط به برداشت/کسر از حساب است (واریز نیست)"

        # ۴. وجود کلیدواژه قطعی واریز
        if not re.search(r"واریز\s*پول|به\s*حساب\s*شما\s*نشست|واریز\s*به\s*حساب|واریز\s*شد", clean_text):
            return None, "کلیدواژه واریز وجه در متن پیامک یافت نشد"

        # ۵. استخراج و اعتبارسنجی ساعت (کاملاً اجباری)
        time_match = re.search(r"(?<![0-9])([0-9]{1,2}):([0-9]{2})(?::([0-9]{2}))?(?![0-9])", clean_text)
        if not time_match:
            return None, "فیلد ساعت در پیامک یافت نشد"

        hour = int(time_match.group(1))
        minute = int(time_match.group(2))
        second = int(time_match.group(3)) if time_match.group(3) else 0

        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            return None, f"ساعت استخراج‌شده نامعتبر است: {hour}:{minute}:{second}"

        # ۶. استخراج و اعتبارسنجی تاریخ جلالی (پشتیبانی از سال ۴ رقمی ۱۴0۵ و ۲ رقمی ۰۵)
        date_match = re.search(r"(?<![0-9])(13[0-9]{2}|14[0-9]{2}|0[0-9])[./-]([0-9]{1,2})[./-]([0-9]{1,2})(?![0-9])", clean_text)
        if not date_match:
            return None, "فیلد تاریخ شمسی در پیامک یافت نشد"

        jy = int(date_match.group(1))
        if jy < 100:
            jy += 1400  # تبدیل سال دو رقمی مثل 05 به 1405
        jm = int(date_match.group(2))
        jd = int(date_match.group(3))

        if not validate_jalali_date(jy, jm, jd):
            return None, f"تاریخ شمسی نامعتبر است: {jy}/{jm}/{jd}"

        # تبدیل تاریخ و زمان به شیء زمانی استاندارد در مبنای UTC
        try:
            gy, gm, gd = jalali_to_gregorian(jy, jm, jd)
            tehran_dt = datetime(gy, gm, gd, hour, minute, second, tzinfo=TEHRAN_TZ)
            bank_tx_utc = tehran_dt.astimezone(timezone.utc)
        except Exception as e:
            return None, f"خطا در تبدیل تاریخ به UTC: {e}"

        # ۷. استخراج موجودی باقی‌مانده (قبل از استخراج مبلغ واریز تا با هم اشتباه نشوند)
        balance_rial = None
        bal_match = re.search(r"موجودی\s*[:؛]?\s*([0-9]{1,3}(?:[,.\s][0-9]{3})+|[0-9]+)", clean_text)
        if bal_match:
            try:
                balance_rial = int(re.sub(r"[,.\s]", "", bal_match.group(1)))
            except ValueError:
                pass

        # ۸. استخراج و اعتبارسنجی سخت‌گیرانه مبلغ واریز (با حذف بخش موجودی و تشخیص چندمبلغی)
        text_without_balance = re.sub(r"موجودی\s*[:؛]?[^\n]*", "", clean_text)
        amount_candidates: List[Tuple[int, int, str]] = []
        invalid_rial_reason: Optional[str] = None
        nonpositive_seen = False

        for m in re.finditer(r"([0-9]{1,3}(?:[,.\s][0-9]{3})+|[0-9]+)\s*(ریال|تومان|تومن)", text_without_balance):
            raw_num = re.sub(r"[,.\s]", "", m.group(1))
            unit = m.group(2)
            try:
                parsed_raw = int(raw_num)
            except ValueError:
                continue

            if parsed_raw <= 0:
                nonpositive_seen = True
                continue

            if unit == "ریال":
                if parsed_raw % 10 != 0:
                    invalid_rial_reason = f"مبلغ ریالی ({parsed_raw}) بر ۱۰ بخش‌پذیر نیست"
                    continue
                toman = parsed_raw // 10
                rial = parsed_raw
            else:
                toman = parsed_raw
                rial = toman * 10

            line_start = text_without_balance.rfind("\n", 0, m.start()) + 1
            line_end = text_without_balance.find("\n", m.end())
            line_text = text_without_balance[line_start:(line_end if line_end != -1 else len(text_without_balance))]
            amount_candidates.append((toman, rial, line_text))

        if not amount_candidates:
            if invalid_rial_reason:
                return None, invalid_rial_reason
            if nonpositive_seen:
                return None, "مبلغ پیامک صفر یا منفی است"
            return None, "مبلغ و واحد پول (ریال/تومان) در پیامک یافت نشد"

        distinct_tomans = {c[0] for c in amount_candidates}
        if len(distinct_tomans) > 1:
            deposit_line_re = re.compile(r"واریز\s*پول|به\s*حساب\s*شما\s*نشست|واریز\s*به\s*حساب|واریز\s*شد|مبلغ|\+")
            narrowed = [c for c in amount_candidates if deposit_line_re.search(c[2])]
            if narrowed:
                amount_candidates = narrowed
                distinct_tomans = {c[0] for c in amount_candidates}
            if len(distinct_tomans) > 1:
                return None, "چند مبلغ متناقض در پیامک یافت شد (نیاز به بررسی دستی)"

        amount_toman, amount_rial, _ = amount_candidates[0]

        return {
            "bank_name": "blubank",
            "amount_toman": amount_toman,
            "amount_rial": amount_rial,
            "balance_rial": balance_rial,
            "tracking_ref": None,
            "bank_time_str": f"{hour:02d}:{minute:02d}:{second:02d}",
            "bank_date_shamsi_str": f"{jy}/{jm:02d}/{jd:02d}",
            "bank_tx_utc": bank_tx_utc,
            "bank_tx_utc_iso": bank_tx_utc.isoformat(),
        }, "OK"


# ══════════════════════════════════════════════════════════════════════
# ۳. پایگاه داده اتمیک SQLite با قیدهای یکتایی و مدیریت تراکنش
# ══════════════════════════════════════════════════════════════════════

class SMSPaymentDatabase:
    """
    پایگاه داده مستقل و امن با قیدهای Partial Unique Index و تراکنش‌های اتمیک
    """

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_db(self):
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS amount_reservations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id INTEGER NOT NULL,
                    order_type TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    base_price INTEGER NOT NULL,
                    payable_amount INTEGER NOT NULL,
                    discount_offset INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active', -- 'active', 'claimed', 'expired', 'cancelled'
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    matched_at_utc TEXT,
                    matched_sms_id INTEGER
                );
            """)

            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_active_payable_amount
                ON amount_reservations(payable_amount)
                WHERE status = 'active';
            """)

            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_active_order_reservation
                ON amount_reservations(order_id, order_type)
                WHERE status = 'active';
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS sms_transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sms_hash TEXT UNIQUE NOT NULL,
                    sender TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    parsed_bank TEXT,
                    amount_toman INTEGER,
                    amount_rial INTEGER,
                    balance_rial INTEGER,
                    bank_tx_utc TEXT,
                    device_received_at_utc TEXT,
                    server_received_at_utc TEXT NOT NULL,
                    status TEXT NOT NULL, -- 'test_matched', 'approved', 'unmatched', 'ambiguous', 'duplicate', 'unparsed'
                    matched_order_id INTEGER,
                    matched_order_type TEXT,
                    matched_user_id INTEGER,
                    confidence_notes TEXT,
                    fulfillment_status TEXT NOT NULL DEFAULT 'none',
                    error_message TEXT,
                    created_at_utc TEXT NOT NULL
                );
            """)

            conn.commit()
        finally:
            conn.close()

    def expire_stale_reservations(self) -> int:
        now_utc = datetime.now(timezone.utc).isoformat()
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE amount_reservations
                SET status = 'expired'
                WHERE status = 'active' AND expires_at_utc < ?;
            """, (now_utc,))
            affected = cursor.rowcount
            conn.commit()
            return affected
        finally:
            conn.close()

    def reserve_unique_payable_amount(
        self,
        order_id: int,
        order_type: str,
        user_id: int,
        base_price: int,
        window_minutes: int = 30,
        max_active_per_user: int = 2,
    ) -> Tuple[int, int]:
        if base_price < 1000:
            raise ValueError(f"Base price must be at least 1,000 Toman, got {base_price}")

        now_utc = datetime.now(timezone.utc)
        expires_utc = now_utc + timedelta(minutes=window_minutes)
        now_str = now_utc.isoformat()
        exp_str = expires_utc.isoformat()

        possible_offsets = list(range(10, 1000, 10))
        random.shuffle(possible_offsets)

        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cursor = conn.cursor()

            # ۱. منقضی کردن رزروهای قدیمی در داخل همان تراکنش اتمیک
            cursor.execute("""
                UPDATE amount_reservations
                SET status = 'expired'
                WHERE status = 'active' AND expires_at_utc < ?;
            """, (now_str,))

            # ۲. لغو هرگونه رزرو قبلی برای این سفارش (مستقل از order_type)
            cursor.execute("""
                UPDATE amount_reservations
                SET status = 'cancelled'
                WHERE order_id = ? AND status = 'active';
            """, (order_id,))

            # ۲.۵. محدودیت حداکثر رزرو هم‌زمان هر کاربر (بستن بی‌صدای قدیمی‌ترین رزرو)
            if max_active_per_user > 0:
                cursor.execute("""
                    SELECT id FROM amount_reservations
                    WHERE user_id = ? AND status = 'active'
                    ORDER BY id ASC;
                """, (user_id,))
                user_active_ids = [r["id"] for r in cursor.fetchall()]
                if len(user_active_ids) >= max_active_per_user:
                    excess = len(user_active_ids) - (max_active_per_user - 1)
                    to_cancel = user_active_ids[:excess]
                    placeholders = ",".join("?" for _ in to_cancel)
                    cursor.execute(
                        f"UPDATE amount_reservations SET status = 'cancelled' WHERE id IN ({placeholders});",
                        to_cancel,
                    )

            # ۳. پیدا کردن مبلغی که در ایندکس یکتا قفل نباشد
            for offset in possible_offsets:
                candidate_payable = base_price - offset
                try:
                    cursor.execute("""
                        INSERT INTO amount_reservations (
                            order_id, order_type, user_id, base_price,
                            payable_amount, discount_offset, status,
                            created_at_utc, expires_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?);
                    """, (
                        order_id, order_type, user_id, base_price,
                        candidate_payable, offset, now_str, exp_str
                    ))
                    conn.commit()
                    logger.info(
                        "RESERVE AMOUNT | order_id=#%s | user_id=%s | base=%d | payable=%d | discount=%d",
                        order_id, user_id, base_price, candidate_payable, offset
                    )
                    return candidate_payable, offset
                except sqlite3.IntegrityError:
                    continue

            conn.rollback()
            raise RuntimeError(f"Could not reserve unique amount for base price {base_price} after trying all offsets.")
        finally:
            conn.close()

    def cancel_reservation(self, order_id: int, order_type: Optional[str] = None) -> int:
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE amount_reservations
                SET status = 'cancelled'
                WHERE order_id = ? AND status = 'active';
            """, (order_id,))
            affected = cursor.rowcount
            conn.commit()
            return affected
        finally:
            conn.close()

    def record_unparsed_sms(
        self,
        sms_hash: str,
        sender: str,
        raw_text: str,
        device_received_at_utc: str,
        reason: str
    ) -> Tuple[int, bool]:
        """ثبت پیامک‌های غیربانکی یا ردشده در دیتابیس تا ادمین در لاگ و پنل ببیند"""
        now_utc = datetime.now(timezone.utc).isoformat()
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            try:
                cursor.execute("""
                    INSERT INTO sms_transactions (
                        sms_hash, sender, raw_text, parsed_bank,
                        amount_toman, amount_rial, balance_rial, bank_tx_utc,
                        device_received_at_utc, server_received_at_utc, status,
                        confidence_notes, created_at_utc
                    ) VALUES (?, ?, ?, NULL, 0, 0, NULL, NULL, ?, ?, 'unparsed', ?, ?);
                """, (sms_hash, sender, raw_text, device_received_at_utc, now_utc, reason, now_utc))
                conn.commit()
                return cursor.lastrowid, False
            except sqlite3.IntegrityError:
                cursor.execute("SELECT id FROM sms_transactions WHERE sms_hash = ?;", (sms_hash,))
                row = cursor.fetchone()
                return (row["id"] if row else 0), True
        finally:
            conn.close()

    def find_and_claim_reservation(
        self,
        amount_toman: int,
        bank_tx_utc: datetime,
        sms_hash: str,
        sender: str,
        raw_text: str,
        parsed_bank: str,
        amount_rial: int,
        balance_rial: Optional[int],
        device_received_at_utc: Optional[str],
        test_mode: bool = False
    ) -> Dict[str, Any]:
        """
        یافتن، بررسی تکراری نبودن، اعتبارسنجی زمانی و قفل اتمیک رزرو در یک تراکنش واحد
        """
        now_utc_str = datetime.now(timezone.utc).isoformat()
        bank_tx_iso = bank_tx_utc.isoformat()

        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cursor = conn.cursor()

            # ۰. بررسی تکراری بودن پیامک در ابتدای تراکنش اتمیک (جلوگیری از کرش IntegrityError)
            cursor.execute("SELECT id, status, matched_order_id FROM sms_transactions WHERE sms_hash = ? LIMIT 1;", (sms_hash,))
            existing_tx = cursor.fetchone()
            if existing_tx:
                conn.rollback()
                logger.warning(
                    "SMS DUPLICATE IGNORED | tx_id=#%s | prev_status='%s' | sender='%s' | amount=%d",
                    existing_tx["id"], existing_tx["status"], sender, amount_toman
                )
                return {
                    "status": "duplicate",
                    "tx_id": existing_tx["id"],
                    "previous_status": existing_tx["status"],
                    "matched_order_id": existing_tx["matched_order_id"]
                }

            # ۱. منقضی کردن رزروهای قدیمی در همان تراکنش اتمیک
            cursor.execute("""
                UPDATE amount_reservations
                SET status = 'expired'
                WHERE status = 'active' AND expires_at_utc < ?;
            """, (now_utc_str,))

            # ۲. جستجوی تمام رزروهای فعال با این مبلغ
            cursor.execute("""
                SELECT * FROM amount_reservations
                WHERE payable_amount = ? AND status = 'active';
            """, (amount_toman,))
            rows = [dict(r) for r in cursor.fetchall()]

            if not rows:
                logger.info(
                    "SMS UNMATCHED (No Active Reservation) | sender='%s' | amount=%d Toman | bank_tx=%s",
                    sender, amount_toman, bank_tx_iso
                )
                cursor.execute("""
                    INSERT INTO sms_transactions (
                        sms_hash, sender, raw_text, parsed_bank,
                        amount_toman, amount_rial, balance_rial, bank_tx_utc,
                        device_received_at_utc, server_received_at_utc, status,
                        confidence_notes, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unmatched', ?, ?);
                """, (
                    sms_hash, sender, raw_text, parsed_bank,
                    amount_toman, amount_rial, balance_rial, bank_tx_iso,
                    device_received_at_utc, now_utc_str,
                    "هیچ رزرو فعالی با این مبلغ یافت نشد", now_utc_str
                ))
                conn.commit()
                return {"status": "unmatched", "tx_id": cursor.lastrowid, "reason": "no_active_reservation"}

            # ۳. فیلتر زمانی سخت‌گیرانه
            valid_candidates = []
            for r in rows:
                created_utc = datetime.fromisoformat(r["created_at_utc"])
                expires_utc = datetime.fromisoformat(r["expires_at_utc"])

                if bank_tx_utc < (created_utc - timedelta(seconds=60)):
                    continue
                if bank_tx_utc > expires_utc:
                    continue

                valid_candidates.append(r)

            if len(valid_candidates) == 0:
                logger.info(
                    "SMS TIME OUT OF BOUNDS | sender='%s' | amount=%d Toman | bank_tx=%s",
                    sender, amount_toman, bank_tx_iso
                )
                cursor.execute("""
                    INSERT INTO sms_transactions (
                        sms_hash, sender, raw_text, parsed_bank,
                        amount_toman, amount_rial, balance_rial, bank_tx_utc,
                        device_received_at_utc, server_received_at_utc, status,
                        confidence_notes, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unmatched', ?, ?);
                """, (
                    sms_hash, sender, raw_text, parsed_bank,
                    amount_toman, amount_rial, balance_rial, bank_tx_iso,
                    device_received_at_utc, now_utc_str,
                    "مبلغ با رزرو تطبیق داشت اما زمان تراکنش بانکی خارج از بازه مجاز سفارش بود", now_utc_str
                ))
                conn.commit()
                return {"status": "unmatched", "tx_id": cursor.lastrowid, "reason": "time_out_of_bounds"}

            elif len(valid_candidates) > 1:
                oids = [c["order_id"] for c in valid_candidates]
                logger.warning(
                    "SMS AMBIGUOUS | sender='%s' | amount=%d Toman | candidates=%s",
                    sender, amount_toman, oids
                )
                cursor.execute("""
                    INSERT INTO sms_transactions (
                        sms_hash, sender, raw_text, parsed_bank,
                        amount_toman, amount_rial, balance_rial, bank_tx_utc,
                        device_received_at_utc, server_received_at_utc, status,
                        confidence_notes, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ambiguous', ?, ?);
                """, (
                    sms_hash, sender, raw_text, parsed_bank,
                    amount_toman, amount_rial, balance_rial, bank_tx_iso,
                    device_received_at_utc, now_utc_str,
                    f"تعداد {len(valid_candidates)} کاندید همزمان یافت شد", now_utc_str
                ))
                conn.commit()
                return {
                    "status": "ambiguous",
                    "tx_id": cursor.lastrowid,
                    "candidates": valid_candidates
                }

            chosen = valid_candidates[0]

            if test_mode:
                logger.info(
                    "SMS TEST_MATCHED | sender='%s' | amount=%d Toman | order_id=#%s",
                    sender, amount_toman, chosen["order_id"]
                )
                cursor.execute("""
                    INSERT INTO sms_transactions (
                        sms_hash, sender, raw_text, parsed_bank,
                        amount_toman, amount_rial, balance_rial, bank_tx_utc,
                        device_received_at_utc, server_received_at_utc, status,
                        matched_order_id, matched_order_type, matched_user_id,
                        confidence_notes, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'test_matched', ?, ?, ?, ?, ?);
                """, (
                    sms_hash, sender, raw_text, parsed_bank,
                    amount_toman, amount_rial, balance_rial, bank_tx_iso,
                    device_received_at_utc, now_utc_str,
                    chosen["order_id"], chosen["order_type"], chosen["user_id"],
                    f"تطبیق موفق در حالت تست (تخفیف: {chosen['discount_offset']} تومان)", now_utc_str
                ))
                conn.commit()
                return {
                    "status": "test_matched",
                    "tx_id": cursor.lastrowid,
                    "reservation": chosen
                }

            # حالت زنده: ادعای اتمیک رزرو
            cursor.execute("""
                UPDATE amount_reservations
                SET status = 'claimed', matched_at_utc = ?
                WHERE id = ? AND status = 'active';
            """, (now_utc_str, chosen["id"]))

            if cursor.rowcount != 1:
                logger.warning(
                    "SMS CLAIMED BY CONCURRENT TASK | sender='%s' | amount=%d Toman | order_id=#%s",
                    sender, amount_toman, chosen["order_id"]
                )
                conn.rollback()
                return {"status": "claimed_by_concurrent_task"}

            logger.info(
                "SMS APPROVED | sender='%s' | amount=%d Toman | order_id=#%s | user_id=%s",
                sender, amount_toman, chosen["order_id"], chosen["user_id"]
            )

            cursor.execute("""
                INSERT INTO sms_transactions (
                    sms_hash, sender, raw_text, parsed_bank,
                    amount_toman, amount_rial, balance_rial, bank_tx_utc,
                    device_received_at_utc, server_received_at_utc, status,
                    matched_order_id, matched_order_type, matched_user_id,
                    confidence_notes, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'approved', ?, ?, ?, ?, ?);
            """, (
                sms_hash, sender, raw_text, parsed_bank,
                amount_toman, amount_rial, balance_rial, bank_tx_iso,
                device_received_at_utc, now_utc_str,
                chosen["order_id"], chosen["order_type"], chosen["user_id"],
                f"ادعای اتمیک موفق و تایید پرداخت مبلغ {amount_toman} تومان", now_utc_str
            ))
            tx_id = cursor.lastrowid

            cursor.execute("""
                UPDATE amount_reservations
                SET matched_sms_id = ?
                WHERE id = ?;
            """, (tx_id, chosen["id"]))

            conn.commit()
            return {
                "status": "approved",
                "tx_id": tx_id,
                "reservation": chosen
            }
        finally:
            conn.close()

    def find_and_recover_sms_for_order(self, order_id: int, test_mode: bool = False) -> Dict[str, Any]:
        """
        بررسی وضعیت رزرو سفارش و تطبیق مجدد با پیامک‌های جامانده یا مبهم در بازه مجاز واریز.
        """
        now_utc = datetime.now(timezone.utc)
        now_utc_str = now_utc.isoformat()
        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cursor = conn.cursor()

            cursor.execute("""
                UPDATE amount_reservations
                SET status = 'expired'
                WHERE status = 'active' AND expires_at_utc < ?;
            """, (now_utc_str,))

            cursor.execute("""
                SELECT * FROM amount_reservations
                WHERE order_id = ?
                ORDER BY id DESC
                LIMIT 1;
            """, (order_id,))
            res_row = cursor.fetchone()
            if not res_row:
                conn.commit()
                return {"status": "no_reservation"}

            res = dict(res_row)
            res_status = res.get("status")

            if res_status == "claimed":
                matched_tx_id = res.get("matched_sms_id")
                tx_row = None
                if matched_tx_id:
                    cursor.execute("SELECT * FROM sms_transactions WHERE id = ?;", (matched_tx_id,))
                    r = cursor.fetchone()
                    tx_row = dict(r) if r else None
                conn.commit()
                if tx_row and tx_row.get("fulfillment_status") == "failed_pending_retry":
                    return {
                        "status": "retry_fulfillment",
                        "reservation": res,
                        "tx_id": matched_tx_id,
                        "tx_row": tx_row,
                    }
                return {"status": "already_approved", "reservation": res, "tx_row": tx_row}

            try:
                created_utc = datetime.fromisoformat(res["created_at_utc"])
                expires_utc = datetime.fromisoformat(res["expires_at_utc"])
                if created_utc.tzinfo is None:
                    created_utc = created_utc.replace(tzinfo=timezone.utc)
                if expires_utc.tzinfo is None:
                    expires_utc = expires_utc.replace(tzinfo=timezone.utc)
            except Exception:
                created_utc = now_utc - timedelta(minutes=60)
                expires_utc = now_utc

            if res_status in ("expired", "cancelled") or now_utc > expires_utc:
                if res_status == "active":
                    cursor.execute(
                        "UPDATE amount_reservations SET status = 'expired' WHERE id = ?;",
                        (res["id"],),
                    )
                conn.commit()
                return {"status": "expired", "reservation": res}

            payable_amount = int(res["payable_amount"])
            cursor.execute("""
                SELECT * FROM sms_transactions
                WHERE amount_toman = ?
                  AND status = 'unmatched'
                  AND (matched_order_id IS NULL OR matched_order_id = ?)
                ORDER BY id DESC;
            """, (payable_amount, order_id))
            candidates = [dict(r) for r in cursor.fetchall()]

            chosen_tx = None
            for tx in candidates:
                ts_str = tx.get("bank_tx_utc") or tx.get("device_received_at_utc") or tx.get("server_received_at_utc")
                if not ts_str:
                    continue
                try:
                    tx_dt = datetime.fromisoformat(ts_str)
                    if tx_dt.tzinfo is None:
                        tx_dt = tx_dt.replace(tzinfo=timezone.utc)
                except Exception:
                    continue
                if tx_dt < (created_utc - timedelta(seconds=60)):
                    continue
                if tx_dt > expires_utc:
                    continue
                chosen_tx = tx
                break

            if not chosen_tx:
                conn.commit()
                return {"status": "pending_wait", "reservation": res}

            if test_mode:
                conn.commit()
                return {"status": "test_matched", "reservation": res, "tx_row": chosen_tx}

            cursor.execute("""
                UPDATE amount_reservations
                SET status = 'claimed', matched_at_utc = ?, matched_sms_id = ?
                WHERE id = ? AND status = 'active';
            """, (now_utc_str, chosen_tx["id"], res["id"]))
            if cursor.rowcount != 1:
                conn.rollback()
                return {"status": "already_approved", "reservation": res}

            cursor.execute("""
                UPDATE sms_transactions
                SET status = 'approved',
                    matched_order_id = ?,
                    matched_order_type = ?,
                    matched_user_id = ?,
                    confidence_notes = ?
                WHERE id = ?;
            """, (
                order_id,
                res["order_type"],
                res["user_id"],
                f"تأیید و تطبیق مجدد با بررسی کاربر ({payable_amount:,} تومان)",
                chosen_tx["id"],
            ))
            conn.commit()
            logger.info(
                "SMS MANUAL RECOVERY APPROVED | order_id=#%s | tx_id=%s | amount=%d Toman",
                order_id, chosen_tx["id"], payable_amount
            )
            return {
                "status": "verified_now",
                "reservation": res,
                "tx_id": chosen_tx["id"],
                "tx_row": chosen_tx,
            }
        finally:
            conn.close()

    def admin_claim_ambiguous_sms(self, tx_id: int, order_id: int) -> Dict[str, Any]:
        """تایید دستی پیامک مبهم توسط ادمین برای یک سفارش خاص به‌صورت اتمیک"""
        now_utc = datetime.now(timezone.utc)
        now_utc_str = now_utc.isoformat()
        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cursor = conn.cursor()

            cursor.execute("SELECT * FROM sms_transactions WHERE id = ?;", (tx_id,))
            tx_row = cursor.fetchone()
            if not tx_row:
                conn.rollback()
                return {"status": "error", "reason": "پیامک یافت نشد"}
            tx = dict(tx_row)
            if tx.get("status") != "ambiguous":
                conn.rollback()
                return {"status": "error", "reason": f"وضعیت پیامک دیگر مبهم نیست ({tx.get('status')})"}

            cursor.execute("""
                UPDATE amount_reservations
                SET status = 'expired'
                WHERE status = 'active' AND expires_at_utc < ?;
            """, (now_utc_str,))

            cursor.execute("""
                SELECT * FROM amount_reservations
                WHERE order_id = ? AND status = 'active'
                ORDER BY id DESC LIMIT 1;
            """, (order_id,))
            res_row = cursor.fetchone()
            if not res_row:
                conn.rollback()
                return {"status": "error", "reason": "رزرو فعالی برای این سفارش یافت نشد (ممکن است منقضی یا لغو شده باشد)"}
            res = dict(res_row)

            if int(res["payable_amount"]) != int(tx.get("amount_toman") or 0):
                conn.rollback()
                return {"status": "error", "reason": "مبلغ پیامک با مبلغ رزرو سفارش مطابقت ندارد"}

            cursor.execute("""
                UPDATE amount_reservations
                SET status = 'claimed', matched_at_utc = ?, matched_sms_id = ?
                WHERE id = ? AND status = 'active';
            """, (now_utc_str, tx_id, res["id"]))
            if cursor.rowcount != 1:
                conn.rollback()
                return {"status": "error", "reason": "رزرو هم‌زمان توسط فرایند دیگری ادعا شد"}

            cursor.execute("""
                UPDATE sms_transactions
                SET status = 'approved',
                    matched_order_id = ?,
                    matched_order_type = ?,
                    matched_user_id = ?,
                    confidence_notes = ?
                WHERE id = ? AND status = 'ambiguous';
            """, (
                order_id,
                res["order_type"],
                res["user_id"],
                f"تایید دستی پیامک مبهم توسط ادمین برای سفارش #{order_id}",
                tx_id,
            ))
            if cursor.rowcount != 1:
                conn.rollback()
                return {"status": "error", "reason": "خطا در به‌روزرسانی وضعیت پیامک"}

            conn.commit()
            return {"status": "approved", "tx_id": tx_id, "reservation": res, "tx_row": tx}
        finally:
            conn.close()

    def update_fulfillment_status(self, tx_id: int, status: str, error_message: str = ""):
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE sms_transactions
                SET fulfillment_status = ?, error_message = ?
                WHERE id = ?;
            """, (status, error_message, tx_id))
            conn.commit()
        finally:
            conn.close()

    def get_transaction_by_id(self, tx_id: int) -> Optional[Dict[str, Any]]:
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM sms_transactions WHERE id = ?;", (tx_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_recent_transactions(self, limit: int = 10) -> List[Dict[str, Any]]:
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT * FROM sms_transactions
                ORDER BY id DESC LIMIT ?;
            """, (limit,))
            return [dict(r) for r in cursor.fetchall()]
        finally:
            conn.close()

    def export_backup_data(self) -> Dict[str, List[Dict[str, Any]]]:
        """خروجی گرفتن از تمام جداول پرداخت پیامکی برای بکاپ کامل"""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            backup: Dict[str, List[Dict[str, Any]]] = {}
            for tbl in ("amount_reservations", "sms_transactions"):
                cursor.execute(f"SELECT * FROM {tbl};")
                backup[tbl] = [dict(r) for r in cursor.fetchall()]
            return backup
        finally:
            conn.close()

    ALLOWED_BACKUP_COLUMNS: Dict[str, set] = {
        "amount_reservations": {
            "id", "order_id", "order_type", "user_id", "base_price",
            "payable_amount", "discount_offset", "status",
            "created_at_utc", "expires_at_utc", "matched_at_utc", "matched_sms_id",
        },
        "sms_transactions": {
            "id", "sms_hash", "sender", "raw_text", "parsed_bank",
            "amount_toman", "amount_rial", "balance_rial", "bank_tx_utc",
            "device_received_at_utc", "server_received_at_utc", "status",
            "matched_order_id", "matched_order_type", "matched_user_id",
            "confidence_notes", "fulfillment_status", "error_message",
            "created_at_utc",
        },
    }

    def import_backup_data(self, backup_dict: Dict[str, Any]) -> bool:
        """بازگردانی داده‌های پرداخت پیامکی از فایل بکاپ با اعتبارسنجی ستون‌ها"""
        if not backup_dict or not isinstance(backup_dict, dict):
            return False
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            allowed_tables = ("amount_reservations", "sms_transactions")
            for tbl in allowed_tables:
                cursor.execute(f"DELETE FROM {tbl};")
            for tbl in allowed_tables:
                rows = backup_dict.get(tbl)
                if not isinstance(rows, list) or not rows:
                    continue
                allowed_cols = self.ALLOWED_BACKUP_COLUMNS[tbl]
                for row in rows:
                    if not isinstance(row, dict) or not row:
                        continue
                    cols = [c for c in row.keys() if c in allowed_cols]
                    if not cols:
                        continue
                    placeholders = ",".join("?" for _ in cols)
                    col_names = ",".join(f'"{c}"' for c in cols)
                    values = [row[c] for c in cols]
                    cursor.execute(
                        f"INSERT OR REPLACE INTO {tbl} ({col_names}) VALUES ({placeholders});",
                        values,
                    )
            conn.commit()
            return True
        finally:
            conn.close()

    def clear_all_data(self) -> None:
        """پاکسازی کامل جداول پرداخت پیامکی در دیتابیس"""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            for tbl in ("amount_reservations", "sms_transactions"):
                cursor.execute(f"DELETE FROM {tbl};")
            conn.commit()
        finally:
            conn.close()


# ══════════════════════════════════════════════════════════════════════
# ۴. سرور وب‌هوک ایمن (Secure Localhost Webhook Server)
# ══════════════════════════════════════════════════════════════════════

class SMSWebhookServer:
    """
    وب‌سرور ناهمگام متصل به 127.0.0.1:8088 با لاگ کامل تمام درخواست‌های ورودی از گوشی
    """

    def __init__(self, manager: "SMSPaymentManager"):
        self.manager = manager
        self.app = web.Application(client_max_size=64 * 1024)
        self.runner: Optional[web.AppRunner] = None
        self.site: Optional[web.TCPSite] = None
        self._rate_limits: Dict[str, List[float]] = {}
        self._last_rl_prune: float = 0.0
        self._setup_routes()

    def _setup_routes(self):
        self.app.router.add_post("/api/sms-webhook", self.handle_sms_webhook)
        self.app.router.add_get("/api/sms-webhook/health", self.handle_health)

    def _check_rate_limit(self, client_ip: str, max_per_minute: int = 40) -> bool:
        now = time.time()
        if (now - self._last_rl_prune >= 60.0) or (len(self._rate_limits) > 200):
            stale_ips = []
            for ip, ts_list in self._rate_limits.items():
                fresh = [t for t in ts_list if now - t < 60]
                if fresh:
                    self._rate_limits[ip] = fresh
                else:
                    stale_ips.append(ip)
            for ip in stale_ips:
                self._rate_limits.pop(ip, None)
            if len(self._rate_limits) > 2000:
                overflow = len(self._rate_limits) - 2000
                for old_ip in list(self._rate_limits.keys())[:overflow]:
                    self._rate_limits.pop(old_ip, None)
            self._last_rl_prune = now

        timestamps = [t for t in self._rate_limits.get(client_ip, []) if now - t < 60]
        if len(timestamps) >= max_per_minute:
            self._rate_limits[client_ip] = timestamps
            return False
        timestamps.append(now)
        self._rate_limits[client_ip] = timestamps
        return True

    @staticmethod
    def _extract_client_ip(request: web.Request) -> str:
        remote = (request.remote or "").strip()
        if remote in ("127.0.0.1", "::1"):
            return (
                request.headers.get("CF-Connecting-IP")
                or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                or remote
            )
        return remote or "unknown"

    @staticmethod
    def _parse_device_received_at(raw_rx: str) -> Optional[datetime]:
        val_str = (raw_rx or "").strip()
        if not val_str:
            return None
        if re.fullmatch(r"\d+(?:\.\d+)?", val_str):
            try:
                ts = float(val_str)
            except ValueError:
                return None
            if ts >= 1e12:
                ts /= 1000.0
            elif ts < 1e9:
                return None
            try:
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                return None
        try:
            dt = datetime.fromisoformat(val_str.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TEHRAN_TZ)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _record_security_hit(client_ip: str, path: str, status_code: int) -> None:
        try:
            from services.server_guard import (
                WEBHOOK_AUTH_FAIL_ALERT,
                WEBHOOK_REQ_PER_MIN_ALERT,
                record_http_request,
                report_immediate_security_event,
            )
            req_cnt, fail_cnt = record_http_request("sms_webhook", client_ip, path=path, status_code=status_code)
            safe_ip = html.escape(str(client_ip))
            if status_code == 429 or req_cnt >= WEBHOOK_REQ_PER_MIN_ALERT:
                logger.warning(
                    f"ServerGuard immediate webhook flood: ip={client_ip} path={path} reqs_1m={req_cnt} status={status_code}"
                )
                asyncio.create_task(
                    report_immediate_security_event(
                        f"webhook_flood:{client_ip}",
                        "🛡️ High Webhook Request Rate / Flood Alert",
                        f"• <b>IP:</b> <code>{safe_ip}</code>\n"
                        f"• <b>Path:</b> <code>{html.escape(path)}</code>\n"
                        f"• <b>Requests (1m):</b> <code>{req_cnt}</code> (HTTP {status_code})",
                    )
                )
            elif status_code in (401, 403) and fail_cnt >= WEBHOOK_AUTH_FAIL_ALERT:
                logger.warning(
                    f"ServerGuard immediate webhook auth failures: ip={client_ip} path={path} fails_5m={fail_cnt}"
                )
                asyncio.create_task(
                    report_immediate_security_event(
                        f"webhook_auth:{client_ip}",
                        "🚨 Suspicious Invalid Webhook Auth Attempts",
                        f"• <b>IP:</b> <code>{safe_ip}</code>\n"
                        f"• <b>401/403 Errors (5m):</b> <code>{fail_cnt}</code>",
                    )
                )
        except Exception:
            pass

    async def handle_health(self, request: web.Request) -> web.Response:
        client_ip = self._extract_client_ip(request)
        if not self._check_rate_limit(f"health:{client_ip}", max_per_minute=60):
            self._record_security_hit(client_ip, "/api/sms-webhook/health", 429)
            return web.json_response({"error": "Rate limit exceeded"}, status=429)
        self._record_security_hit(client_ip, "/api/sms-webhook/health", 200)
        return web.json_response({
            "status": "ok",
            "service": "VeloraBot SMS Payment Webhook",
            "time_utc": datetime.now(timezone.utc).isoformat()
        })

    async def handle_sms_webhook(self, request: web.Request) -> web.Response:
        client_ip = self._extract_client_ip(request)

        try:
            raw_body_bytes = await request.read()
            raw_body_text = raw_body_bytes.decode("utf-8", errors="replace").strip()
        except Exception:
            return web.json_response({"error": "Unable to read request"}, status=400)

        if not self._check_rate_limit(client_ip):
            logger.warning(f"Webhook rate limit exceeded from {client_ip}.")
            self._record_security_hit(client_ip, "/api/sms-webhook", 429)
            return web.json_response({"error": "Rate limit exceeded"}, status=429)

        if not self.manager.is_enabled():
            logger.warning("Webhook received but SMS system is disabled in admin settings.")
            self._record_security_hit(client_ip, "/api/sms-webhook", 503)
            return web.json_response({"error": "SMS webhook is disabled by admin"}, status=503)

        # اعتبارسنجی هدر احراز هویت با مقایسه زمان‌ثابت
        auth_header = request.headers.get("X-Secret-Token") or request.headers.get("Authorization") or ""
        token = auth_header.removeprefix("Bearer ").strip()
        expected_token = self.manager.get_secret_token()

        if not expected_token or not hmac.compare_digest(token, expected_token):
            logger.warning(f"Webhook authentication failed from {client_ip}.")
            self._record_security_hit(client_ip, "/api/sms-webhook", 401)
            return web.json_response({"error": "Unauthorized"}, status=401)

        if self.manager.is_hmac_enabled():
            sig_header = (request.headers.get("X-Signature") or "").strip().lower()
            sig_hex = sig_header.removeprefix("sha256=").strip()
            expected_sig = hmac.new(
                self.manager.get_hmac_secret().encode("utf-8"),
                raw_body_bytes,
                hashlib.sha256,
            ).hexdigest().lower()
            if not sig_hex or not hmac.compare_digest(sig_hex, expected_sig):
                logger.warning(f"Webhook HMAC signature verification failed from {client_ip}.")
                self._record_security_hit(client_ip, "/api/sms-webhook", 401)
                return web.json_response({"error": "Invalid HMAC signature"}, status=401)

        self._record_security_hit(client_ip, "/api/sms-webhook", 200)

        try:
            payload = json.loads(raw_body_text)
        except (json.JSONDecodeError, UnicodeDecodeError):
            logger.warning("Webhook request contained invalid JSON.")
            return web.json_response({"error": "Malformed JSON payload"}, status=400)

        if not isinstance(payload, dict):
            logger.warning("Webhook request payload was not an object.")
            return web.json_response({"error": "Payload must be a JSON object"}, status=400)

        # استخراج انعطاف‌پذیر فیلدهای ارسالی از اپلیکیشن‌های مختلف SMS Forwarder
        raw_sender = (
            payload.get("sender")
            or payload.get("from")
            or payload.get("phone")
            or payload.get("address")
            or "UNKNOWN_SENDER"
        )
        raw_message = (
            payload.get("message")
            or payload.get("content")
            or payload.get("text")
            or payload.get("body")
            or payload.get("msg")
        )
        raw_rx = (
            payload.get("received_at")
            or payload.get("timestamp")
            or payload.get("date")
            or payload.get("time")
            or ""
        )

        sender = str(raw_sender).strip()[:50]
        raw_text = str(raw_message).strip() if raw_message is not None else ""
        device_received_at = str(raw_rx).strip()

        if not raw_text:
            logger.warning("Webhook request did not contain an SMS message.")
            return web.json_response({"error": "Missing or empty 'message'"}, status=400)

        if device_received_at:
            rx_dt = self._parse_device_received_at(device_received_at)
            if rx_dt is not None:
                now_utc = datetime.now(timezone.utc)
                max_age_min = max(self.manager.get_window_minutes() + 15, 60)
                if rx_dt > now_utc + timedelta(minutes=5) or rx_dt < now_utc - timedelta(minutes=max_age_min):
                    logger.warning(f"Webhook stale/future timestamp rejected from {client_ip}: {device_received_at}")
                    self._record_security_hit(client_ip, "/api/sms-webhook", 400)
                    return web.json_response({"error": "Stale or invalid request timestamp"}, status=400)
                device_received_at = rx_dt.isoformat()

        result = await self.manager.process_incoming_sms(
            sender=sender,
            raw_text=raw_text,
            device_received_at=device_received_at
        )

        return web.json_response(result)

    async def start(self, host: str = "127.0.0.1", port: int = 8088):
        """راه‌اندازی ایمن سرور (در صورت فعال بودن قبلی، ابتدا متوقف و سپس بازگشایی می‌شود)"""
        if self.runner is not None:
            await self.stop()
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, host, port)
        await self.site.start()
        logger.info("SMS webhook server started on localhost.")

    async def stop(self):
        if self.runner:
            try:
                await self.runner.cleanup()
            except Exception:
                logger.warning("SMS webhook server cleanup failed.")
            finally:
                self.runner = None
                self.site = None
            logger.info("SMS webhook server stopped.")


# ══════════════════════════════════════════════════════════════════════
# ۵. هماهنگ‌کننده پرداخت و تحویل سرویس (SMSPaymentManager)
# ══════════════════════════════════════════════════════════════════════

class SMSPaymentManager:
    """
    مدیریت کل چرخه پیامک، تطبیق، تایید پرداخت و تحویل مجدد
    """

    def __init__(self, main_module=None):
        self._main = main_module
        self.db = SMSPaymentDatabase()
        self.server = SMSWebhookServer(self)

    def set_main_module(self, main_module):
        self._main = main_module

    def _get_settings(self) -> Dict[str, Any]:
        if self._main and hasattr(self._main, "configs_pool"):
            cfg = self._main.configs_pool.setdefault("sms_payment_settings", {})
        else:
            cfg = {}

        cfg.setdefault("enabled", False)
        cfg.setdefault("test_mode", True)
        cfg.setdefault("window_minutes", 30)
        cfg.setdefault("webhook_port", 8088)
        cfg.setdefault("webhook_host", "127.0.0.1")
        cfg.setdefault("public_url", os.getenv("SMS_WEBHOOK_PUBLIC_URL", "").strip())
        cfg.setdefault("allowed_senders", [])
        cfg.setdefault("hmac_secret", "")
        if not cfg.get("secret_token"):
            cfg["secret_token"] = secrets.token_hex(24)
            if self._main is not None:
                self._save_settings()
        return cfg

    def _save_settings(self):
        if self._main and hasattr(self._main, "save_json") and hasattr(self._main, "DB_FILES"):
            self._main.save_json(self._main.DB_FILES["configs"], self._main.configs_pool)

    def is_enabled(self) -> bool:
        return bool(self._get_settings().get("enabled", False))

    def is_test_mode(self) -> bool:
        return bool(self._get_settings().get("test_mode", True))

    def get_secret_token(self) -> str:
        return self._get_settings().get("secret_token", "")

    def get_hmac_secret(self) -> str:
        return str(self._get_settings().get("hmac_secret", "") or "").strip()

    def is_hmac_enabled(self) -> bool:
        return bool(self.get_hmac_secret())

    def get_window_minutes(self) -> int:
        return int(self._get_settings().get("window_minutes", 30))

    def get_webhook_port(self) -> int:
        return int(self._get_settings().get("webhook_port", 8088))

    def get_webhook_host(self) -> str:
        return str(self._get_settings().get("webhook_host", "127.0.0.1"))

    def get_public_url(self) -> str:
        return str(self._get_settings().get("public_url", ""))

    def set_public_url(self, raw_url: str) -> Tuple[bool, str]:
        """Validate, normalize, and persist the public Cloudflare Tunnel webhook URL."""
        cleaned = str(raw_url or "").strip()
        if not cleaned:
            cfg = self._get_settings()
            cfg["public_url"] = ""
            self._save_settings()
            return True, ""

        if not cleaned.startswith(("http://", "https://")):
            return False, "آدرس باید با https:// یا http:// شروع شود."

        from urllib.parse import urlparse, urlunparse
        parsed = urlparse(cleaned)
        if not parsed.netloc or any(ch.isspace() for ch in cleaned):
            return False, "فرمت آدرس وب‌هوک نامعتبر است."

        path = (parsed.path or "").rstrip("/")
        if not path:
            path = "/api/sms-webhook"
        normalized = urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))
        cfg = self._get_settings()
        cfg["public_url"] = normalized
        self._save_settings()
        return True, normalized

    def get_allowed_senders(self) -> List[str]:
        saved = self._get_settings().get("allowed_senders", [])
        if not isinstance(saved, list):
            return []
        return [str(s) for s in saved if str(s).strip()]

    def add_allowed_sender(self, raw_sender: str) -> Tuple[bool, str]:
        cleaned = normalize_digits(str(raw_sender or "")).strip()[:50]
        norm = normalize_sender(cleaned)
        if not norm:
            return False, "فرستنده معتبر نیست."
        cfg = self._get_settings()
        current = list(self.get_allowed_senders())
        if any(normalize_sender(s) == norm for s in current):
            return False, f"فرستنده '{cleaned}' قبلاً ثبت شده است."
        current.append(cleaned)
        cfg["allowed_senders"] = current
        self._save_settings()
        return True, cleaned

    def remove_allowed_sender_at(self, index: int) -> Optional[str]:
        cfg = self._get_settings()
        current = list(self.get_allowed_senders())
        if index < 0 or index >= len(current):
            return None
        removed = current.pop(index)
        cfg["allowed_senders"] = current
        self._save_settings()
        return removed

    async def process_incoming_sms(
        self,
        sender: str,
        raw_text: str,
        device_received_at: str = ""
    ) -> Dict[str, Any]:
        """
        پردازش پیامک ورودی با ثبت کامل تمامی پیامک‌ها (حتی غیربانکی) در لاگ و دیتابیس
        """
        norm_sender = normalize_digits(sender).strip().lower()
        norm_text = normalize_digits(raw_text).strip()
        sms_hash = hashlib.sha256(f"{norm_sender}:{norm_text}".encode("utf-8")).hexdigest()

        allowed_senders = self.get_allowed_senders()
        parsed, parse_reason = BlubankSMSParser.parse(sender, raw_text, allowed_senders)

        if not parsed:
            # ثبت در دیتابیس تا در بخش تاریخچه پیامک‌های ربات هم دیده شود
            tx_id, is_dup = await asyncio.to_thread(
                self.db.record_unparsed_sms,
                sms_hash=sms_hash,
                sender=sender,
                raw_text=raw_text,
                device_received_at_utc=device_received_at,
                reason=parse_reason
            )
            return {
                "status": "duplicate_unparsed" if is_dup else "unparsed",
                "tx_id": tx_id,
                "reason": parse_reason
            }

        amount_toman = parsed["amount_toman"]
        amount_rial = parsed["amount_rial"]
        bank_tx_utc = parsed["bank_tx_utc"]

        test_mode = self.is_test_mode()

        match_result = await asyncio.to_thread(
            self.db.find_and_claim_reservation,
            amount_toman=amount_toman,
            bank_tx_utc=bank_tx_utc,
            sms_hash=sms_hash,
            sender=sender,
            raw_text=raw_text,
            parsed_bank="blubank",
            amount_rial=amount_rial,
            balance_rial=parsed.get("balance_rial"),
            device_received_at_utc=device_received_at,
            test_mode=test_mode
        )

        status = match_result.get("status")

        if status == "duplicate":
            return {
                "status": "duplicate",
                "tx_id": match_result.get("tx_id"),
                "previous_status": match_result.get("previous_status")
            }

        elif status == "test_matched":
            reservation = match_result["reservation"]
            await self._notify_admin_test_match(parsed, reservation)
            return {
                "status": "test_matched",
                "order_id": reservation["order_id"],
                "payable_amount": amount_toman,
                "note": "Payment verified in TEST MODE. No order was approved."
            }

        elif status == "approved":
            reservation = match_result["reservation"]
            tx_id = match_result["tx_id"]
            order_id = reservation["order_id"]
            order_type = reservation["order_type"]

            fulfillment_status, err_msg = await self._execute_fulfillment(
                order_id=order_id,
                order_type=order_type
            )

            await asyncio.to_thread(
                self.db.update_fulfillment_status,
                tx_id=tx_id,
                status=fulfillment_status,
                error_message=err_msg
            )

            if fulfillment_status == "fulfilled":
                await self._update_user_payment_message(reservation)
                await self._notify_admin_approved(parsed, reservation)
            elif fulfillment_status == "failed_pending_retry":
                await self._notify_admin_fulfillment_failed(parsed, reservation, tx_id, err_msg)
            elif fulfillment_status == "manual_fulfillment_required":
                await self._notify_admin_manual_fulfillment(parsed, reservation, tx_id, err_msg)
            elif fulfillment_status == "order_not_payable":
                await asyncio.to_thread(
                    self.db.update_fulfillment_status,
                    tx_id=tx_id,
                    status="blocked_order_status",
                    error_message=err_msg,
                )
                await self._notify_admin_blocked_order(parsed, reservation, err_msg)

            return {
                "status": "approved",
                "order_id": order_id,
                "fulfillment": fulfillment_status
            }

        elif status == "ambiguous":
            candidates = match_result.get("candidates", [])
            await self._notify_admin_ambiguous(parsed, candidates, match_result.get("tx_id", 0))
            return {"status": "ambiguous", "candidates_count": len(candidates)}

        elif status == "claimed_by_concurrent_task":
            return {"status": "duplicate_claimed"}

        else:
            reason = match_result.get("reason", "no_active_reservation")
            await self._notify_admin_unmatched(parsed, reason)
            return {"status": "unmatched", "reason": reason}

    @staticmethod
    def _parsed_summary_from_tx(tx_row: Optional[dict]) -> dict:
        tx = tx_row or {}
        amt = int(tx.get("amount_toman") or 0)
        rial = int(tx.get("amount_rial") or (amt * 10))
        time_str = "--:--"
        ts = tx.get("bank_tx_utc") or tx.get("server_received_at_utc") or ""
        if ts:
            try:
                dt = datetime.fromisoformat(ts)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                time_str = dt.astimezone(TEHRAN_TZ).strftime("%H:%M")
            except Exception:
                pass
        return {
            "amount_toman": amt,
            "amount_rial": rial,
            "bank_time_str": time_str,
            "bank_date_shamsi_str": "-",
        }

    async def verify_payment_by_user_button(self, order_id: int) -> Dict[str, Any]:
        """
        بررسی وضعیت پرداخت از طریق دکمه کاربر و ریکاوری خودکار پیامک جامانده در بازه زمانی معتبر.
        """
        test_mode = self.is_test_mode()
        res_info = await asyncio.to_thread(
            self.db.find_and_recover_sms_for_order,
            order_id=order_id,
            test_mode=test_mode,
        )
        status = res_info.get("status")
        if status not in ("verified_now", "retry_fulfillment"):
            return res_info

        reservation = res_info["reservation"]
        tx_id = res_info["tx_id"]
        tx_row = res_info.get("tx_row")
        order_type = reservation.get("order_type", "purchase")

        if self._main:
            existing_order = self._main.orders.get(str(order_id))
            if existing_order and _is_sms_order_delivered(existing_order):
                await asyncio.to_thread(
                    self.db.update_fulfillment_status,
                    tx_id=tx_id,
                    status="fulfilled",
                    error_message="",
                )
                return {"status": "already_approved", "reservation": reservation}

        fulfillment_status, err_msg = await self._execute_fulfillment(
            order_id=order_id,
            order_type=order_type,
        )
        db_fulfillment_status = (
            "blocked_order_status" if fulfillment_status == "order_not_payable" else fulfillment_status
        )
        await asyncio.to_thread(
            self.db.update_fulfillment_status,
            tx_id=tx_id,
            status=db_fulfillment_status,
            error_message=err_msg,
        )

        parsed_summary = self._parsed_summary_from_tx(tx_row)
        if not parsed_summary.get("amount_toman"):
            parsed_summary["amount_toman"] = int(reservation.get("payable_amount") or 0)
            parsed_summary["amount_rial"] = parsed_summary["amount_toman"] * 10

        if fulfillment_status == "fulfilled":
            await self._update_user_payment_message(reservation)
            await self._notify_admin_approved(parsed_summary, reservation)
        elif fulfillment_status == "failed_pending_retry":
            await self._notify_admin_fulfillment_failed(parsed_summary, reservation, tx_id, err_msg)
        elif fulfillment_status == "manual_fulfillment_required":
            await self._notify_admin_manual_fulfillment(parsed_summary, reservation, tx_id, err_msg)
        elif fulfillment_status == "order_not_payable":
            await self._notify_admin_blocked_order(parsed_summary, reservation, err_msg)
            return {"status": "expired", "reservation": reservation}

        return {
            "status": "verified_now",
            "order_id": order_id,
            "order_type": order_type,
            "fulfillment": fulfillment_status,
        }

    async def _execute_fulfillment(self, order_id: int, order_type: str) -> Tuple[str, str]:
        if not self._main:
            return "failed_pending_retry", "Main bot module not loaded"

        try:
            if order_type == "balance_charge":
                from balance_system import fulfill_balance_order
                success, msg = await fulfill_balance_order(
                    order_id=order_id,
                    approved_by="sms_auto",
                    payment_method="sms_card_auto"
                )
                if success:
                    return "fulfilled", ""
                if str(msg).startswith("order_not_payable:"):
                    return "order_not_payable", str(msg)
                return "failed_pending_retry", msg

            else:
                fulfill_vpn = getattr(self._main, "fulfill_vpn_order", None)
                if not fulfill_vpn:
                    return "failed_pending_retry", "fulfill_vpn_order function not found"

                status_result, msg = await fulfill_vpn(
                    order_id=order_id,
                    approved_by="sms_auto",
                    payment_method="sms_card_auto"
                )
                return status_result, msg

        except Exception as e:
            logger.error("Order fulfillment execution error.")
            return "failed_pending_retry", str(e)

    # ─── نوتیفیکیشن‌های تلگرام برای ادمین ───

    async def _notify_admin_test_match(self, parsed: dict, reservation: dict):
        if not self._main or not hasattr(self._main, "bot"):
            return
        admin_id = self._main.ADMIN_ID_INT
        order = self._main.orders.get(str(reservation["order_id"]))
        if isinstance(order, dict) and order.get("is_shortage_topup"):
            otype_lbl = "پرداخت مابقی سرویس"
        elif reservation.get("order_type") == "balance_charge":
            otype_lbl = "شارژ کیف پول"
        else:
            otype_lbl = str(reservation.get("order_type") or "")
        text = f"""🧪 <b>تست موفق تطبیق پیامک واریز (Test Mode)</b>
━━━━━━━━━━━━━━━━━━━━━━
🏦 <b>بانک:</b> بلوبانک (سامان)
💰 <b>مبلغ شناسایی‌شده:</b> <code>{parsed['amount_toman']:,}</code> تومان (<code>{parsed['amount_rial']:,}</code> ریال)
⏰ <b>زمان پیامک:</b> <code>{parsed['bank_time_str']}</code> (مورخ {parsed['bank_date_shamsi_str']})
🎯 <b>سفارش تطبیق‌یافته:</b> #{reservation['order_id']} ({html.escape(otype_lbl)})
👤 <b>شناسه کاربر:</b> <code>{reservation['user_id']}</code>
📉 <b>تخفیف یکتایی:</b> <code>{reservation['discount_offset']}</code> تومان
━━━━━━━━━━━━━━━━━━━━━━
💡 <i>در حالت تست، تایید سفارش صورت نمی‌گیرد و هیچ کانفیگی ساخته نمی‌شود.</i>"""
        try:
            await self._main.bot.send_message(admin_id, text, parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.warning(f"Failed to send test notification to admin: {e}")

    async def _update_user_payment_message(self, reservation: dict):
        if not self._main or not hasattr(self._main, "bot"):
            return

        order = self._main.orders.get(str(reservation["order_id"]))
        if not order:
            return
        message_id = order.get("payment_message_id")
        if not message_id:
            return

        user_id = order.get("user_id")
        lang = self._main.get_user(user_id).get("lang", "fa")
        text = self._main.build_receipt_text(order, lang, mode="paid")
        try:
            await self._main.bot.edit_message_text(
                chat_id=user_id,
                message_id=message_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
        except Exception as e:
            logger.warning(f"Failed to update payment message for order #{reservation['order_id']}: {e}")

    async def _notify_admin_approved(self, parsed: dict, reservation: dict):
        if not self._main or not hasattr(self._main, "bot"):
            return
        admin_id = self._main.ADMIN_ID_INT
        order = self._main.orders.get(str(reservation["order_id"]))
        uid = reservation["user_id"]
        cur_bal = int((self._main.get_user(uid) or {}).get("balance") or 0)

        if isinstance(order, dict) and order.get("is_shortage_topup"):
            from balance_system import get_shortage_order_summary
            s = get_shortage_order_summary(order, lang="fa") or {}
            if s.get("auto_purchase_completed"):
                auto_oid = s.get("auto_purchase_order_id")
                kind_hdr = "تمدید سرویس (پرداخت مابقی)" if s.get("is_extend") else "خرید سرویس (پرداخت مابقی)"
                cat_esc = html.escape(str(s.get("category_name") or "سرویس"))
                vol_s = html.escape(str(s.get("volume_short") or ""))
                days_v = s.get("days", 0)
                plan_p = int(s.get("expected_price") or 0)
                text = (
                    f"✅ <b>تایید خودکار پیامکی — {kind_hdr}</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🏦 <b>بانک:</b> بلوبانک\n"
                    f"📦 <b>سرویس:</b> {cat_esc} ({vol_s} / {days_v} روز)\n"
                    f"💎 <b>قیمت بسته:</b> <code>{plan_p:,}</code> تومان\n"
                    f"💳 <b>واریزی کارت (مابقی):</b> <code>{parsed['amount_toman']:,}</code> تومان\n"
                    f"💰 <b>موجودی باقی‌مانده کاربر:</b> <code>{cur_bal:,}</code> تومان\n"
                    f"🆔 <b>رسید پرداخت:</b> #{reservation['order_id']} ← <b>سرویس:</b> <code>#{auto_oid}</code>\n"
                    f"👤 <b>کاربر:</b> <code>{uid}</code>\n"
                    f"⏰ <b>زمان:</b> <code>{parsed['bank_time_str']}</code>\n"
                    f"📦 <b>وضعیت تحویل:</b> سرویس به‌صورت خودکار فعال و برای کاربر ارسال شد."
                )
            else:
                outcome_txt = html.escape(str(s.get("outcome_text") or "ذخیره در کیف پول"))
                text = (
                    f"⚠️ <b>تایید پیامکی پرداخت مابقی (ذخیره در کیف پول)</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🏦 <b>بانک:</b> بلوبانک\n"
                    f"💳 <b>مبلغ واریز:</b> <code>{parsed['amount_toman']:,}</code> تومان\n"
                    f"🆔 <b>سفارش:</b> #{reservation['order_id']}\n"
                    f"👤 <b>کاربر:</b> <code>{uid}</code>\n"
                    f"💰 <b>موجودی فعلی کاربر:</b> <code>{cur_bal:,}</code> تومان\n"
                    f"⏰ <b>زمان:</b> <code>{parsed['bank_time_str']}</code>\n"
                    f"📦 <b>وضعیت تحویل:</b> فعال‌سازی خودکار انجام نشد ({outcome_txt}) — مبلغ به کیف پول کاربر اضافه شد."
                )
        elif reservation.get("order_type") == "balance_charge" or (
            isinstance(order, dict) and order.get("type") == "balance_charge"
        ):
            text = (
                f"✅ <b>تایید خودکار پرداخت پیامکی (شارژ کیف پول)</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🏦 <b>بانک:</b> بلوبانک\n"
                f"💰 <b>مبلغ واریز:</b> <code>{parsed['amount_toman']:,}</code> تومان\n"
                f"💰 <b>موجودی فعلی کاربر:</b> <code>{cur_bal:,}</code> تومان\n"
                f"🆔 <b>سفارش:</b> #{reservation['order_id']}\n"
                f"👤 <b>کاربر:</b> <code>{uid}</code>\n"
                f"⏰ <b>زمان:</b> <code>{parsed['bank_time_str']}</code>\n"
                f"📦 <b>وضعیت تحویل:</b> موجودی کیف پول کاربر شارژ شد."
            )
        else:
            text = f"""✅ <b>تایید خودکار پرداخت پیامکی</b>
━━━━━━━━━━━━━━━━━━━━━━
🏦 <b>بانک:</b> بلوبانک
💰 <b>مبلغ واریز:</b> <code>{parsed['amount_toman']:,}</code> تومان
🆔 <b>سفارش:</b> #{reservation['order_id']}
👤 <b>کاربر:</b> <code>{uid}</code>
⏰ <b>زمان:</b> <code>{parsed['bank_time_str']}</code>
📦 <b>وضعیت تحویل:</b> تحویل موفق سرویس."""
        try:
            await self._main.bot.send_message(admin_id, text, parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.warning(f"Failed to send approval notification to admin: {e}")

    async def _notify_admin_fulfillment_failed(self, parsed: dict, reservation: dict, tx_id: int, err_msg: str):
        if not self._main or not hasattr(self._main, "bot"):
            return
        admin_id = self._main.ADMIN_ID_INT
        order_id = reservation["order_id"]
        safe_err = html.escape(str(err_msg or "خطای نامشخص"))
        text = f"""⚠️ <b>پرداخت تایید شد اما تحویل سرویس در پنل با خطا مواجه شد!</b>
━━━━━━━━━━━━━━━━━━━━━━
🆔 <b>سفارش:</b> #{order_id}
💰 <b>مبلغ:</b> <code>{parsed['amount_toman']:,}</code> تومان
👤 <b>کاربر:</b> <code>{reservation['user_id']}</code>
❌ <b>خطای پنل:</b> <code>{safe_err}</code>
━━━━━━━━━━━━━━━━━━━━━━
🔒 <i>پرداخت کاربر قطعی است و گم نمی‌شود. پس از رفع قطعی پنل، دکمه زیر را برای تحویل بزنید.</i>"""
        try:
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔄 تلاش مجدد برای تحویل", callback_data=f"sms_retry_{order_id}_{tx_id}")
            ]])
            await self._main.bot.send_message(admin_id, text, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.warning(f"Failed to send fulfillment alert to admin: {e}")

    async def _notify_admin_manual_fulfillment(self, parsed: dict, reservation: dict, tx_id: int, msg: str):
        if not self._main or not hasattr(self._main, "bot"):
            return
        admin_id = self._main.ADMIN_ID_INT
        order_id = reservation["order_id"]
        text = f"""ℹ️ <b>پرداخت تایید شد (پنل غیرفعال است - نیاز به تحویل دستی)</b>
━━━━━━━━━━━━━━━━━━━━━━
🆔 <b>سفارش:</b> #{order_id}
💰 <b>مبلغ:</b> <code>{parsed['amount_toman']:,}</code> تومان
👤 <b>کاربر:</b> <code>{reservation['user_id']}</code>
━━━━━━━━━━━━━━━━━━━━━━
لطفاً کانفیگ را به صورت دستی در بخش مدیریت سفارشات تحویل دهید."""
        try:
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔍 مشاهده سفارش", callback_data=f"view_order_{order_id}")
            ]])
            await self._main.bot.send_message(admin_id, text, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.warning(f"Failed to send manual fulfillment alert to admin: {e}")

    async def _notify_admin_ambiguous(self, parsed: dict, candidates: list, tx_id: int = 0):
        if not self._main or not hasattr(self._main, "bot"):
            return
        admin_id = self._main.ADMIN_ID_INT
        oids = ", ".join(f"#{c['order_id']}" for c in candidates)
        text = f"""⚠️ <b>هشدار: پیامک واریز با چند سفارش هم‌مبلغ تطبیق یافت (ابهام)!</b>
━━━━━━━━━━━━━━━━━━━━━━
💰 <b>مبلغ پیامک:</b> <code>{parsed['amount_toman']:,}</code> تومان
⏰ <b>زمان پیامک:</b> <code>{parsed['bank_time_str']}</code>
🔍 <b>سفارش‌های کاندید:</b> {oids}
━━━━━━━━━━━━━━━━━━━━━━
⛔ جهت جلوگیری از تایید اشتباه، تایید خودکار لغو شد. در صورت اطمینان می‌توانید از دکمه‌های زیر سفارش صحیح را تایید کنید:"""
        buttons = []
        if tx_id:
            for c in candidates[:6]:
                c_oid = c["order_id"]
                c_uid = c["user_id"]
                buttons.append([InlineKeyboardButton(
                    text=f"✅ تایید برای سفارش #{c_oid} (کاربر {c_uid})",
                    callback_data=f"sms_resolve_amb_{tx_id}_{c_oid}",
                )])
        markup = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
        try:
            await self._main.bot.send_message(admin_id, text, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.warning(f"Failed to send ambiguous alert to admin: {e}")

    async def _notify_admin_blocked_order(self, parsed: dict, reservation: dict, reason: str):
        if not self._main or not hasattr(self._main, "bot"):
            return
        admin_id = self._main.ADMIN_ID_INT
        order_id = reservation["order_id"]
        safe_reason = html.escape(str(reason or ""))
        text = f"""🚨 <b>هشدار: دریافت پیامک واریز برای سفارش رد/لغو شده!</b>
━━━━━━━━━━━━━━━━━━━━━━
🆔 <b>سفارش:</b> #{order_id}
👤 <b>کاربر:</b> <code>{reservation['user_id']}</code>
💰 <b>مبلغ:</b> <code>{parsed['amount_toman']:,}</code> تومان
📌 <b>وضعیت/علت مسدودسازی:</b> <code>{safe_reason}</code>
━━━━━━━━━━━━━━━━━━━━━━
⛔ تحویل خودکار انجام نشد. در صورت نیاز از مدیریت سفارشات بررسی کنید."""
        try:
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔍 مشاهده سفارش", callback_data=f"view_order_{order_id}")
            ]])
            await self._main.bot.send_message(admin_id, text, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.warning(f"Failed to send blocked-order alert to admin: {e}")

    async def _notify_admin_unmatched(self, parsed: dict, reason: str = ""):
        if not self._main or not hasattr(self._main, "bot"):
            return
        admin_id = self._main.ADMIN_ID_INT
        reason_fa = (
            "مبلغ تطبیق داشت اما زمان واریز خارج از بازه سفارش بود"
            if reason == "time_out_of_bounds"
            else "هیچ سفارش فعالی با این مبلغ در انتظار پرداخت نیست"
        )
        text = f"""ℹ️ <b>پیامک واریز بدون سفارش متناظر دریافت شد</b>
━━━━━━━━━━━━━━━━━━━━━━
💰 <b>مبلغ:</b> <code>{parsed['amount_toman']:,}</code> تومان (<code>{parsed['amount_rial']:,}</code> ریال)
⏰ <b>زمان:</b> <code>{parsed['bank_time_str']}</code>
📅 <b>تاریخ:</b> <code>{parsed['bank_date_shamsi_str']}</code>
📌 <b>علت:</b> {reason_fa}
━━━━━━━━━━━━━━━━━━━━━━"""
        try:
            await self._main.bot.send_message(admin_id, text, parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.warning(f"Failed to send unmatched notification to admin: {e}")


def _is_sms_order_delivered(order: Optional[dict]) -> bool:
    """تشخیص تحویل کامل سفارش برای جلوگیری از تایید تکراری اما اجازه تلاش مجدد در خطای پنل"""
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


def _mask_secret(value: str) -> str:
    if not value:
        return "تنظیم نشده"
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}...{value[-4:]}"


# نمونه سراسری
sms_payment_manager = SMSPaymentManager()


# ══════════════════════════════════════════════════════════════════════
# ۶. هندلرهای تلگرام برای پنل ادمین و دکمه‌های Retry
# ══════════════════════════════════════════════════════════════════════

def get_admin_sms_settings_keyboard(lang: str = "fa") -> InlineKeyboardMarkup:
    enabled = sms_payment_manager.is_enabled()
    test_mode = sms_payment_manager.is_test_mode()
    window = sms_payment_manager.get_window_minutes()
    senders_cnt = len(sms_payment_manager.get_allowed_senders())

    status_btn = t(
        'i18n_sms_status_line', lang,
        fa_parts=lambda: (t('i18n_status_active' if enabled else 'i18n_status_inactive', lang),),
        en_parts=lambda: (t('i18n_status_active' if enabled else 'i18n_status_inactive', lang),),
    )
    mode_btn = t('i18n_sms_mode_test' if test_mode else 'i18n_sms_mode_live', lang)
    senders_btn = (
        f"📱 فرستنده‌ها ({senders_cnt})"
        if lang == "fa"
        else f"📱 Senders ({senders_cnt})"
    )
    url_btn = "🌐 آدرس دامنه" if lang == "fa" else "🌐 Webhook URL"

    buttons = [
        [InlineKeyboardButton(text=status_btn, callback_data="sms_toggle_enabled")],
        [InlineKeyboardButton(text=mode_btn, callback_data="sms_toggle_test_mode")],
        [
            InlineKeyboardButton(text=senders_btn, callback_data="sms_senders_menu"),
            InlineKeyboardButton(text=url_btn, callback_data="sms_set_public_url"),
        ],
        [
            InlineKeyboardButton(text=t('i18n_sms_expiry_window', lang, fa_parts=lambda: (f'{window}',), en_parts=lambda: (f'{window}',)), callback_data="sms_cycle_window"),
            InlineKeyboardButton(text=t('i18n_sms_webhook_token', lang), callback_data="sms_view_token")
        ],
        [
            InlineKeyboardButton(text=t('i18n_sms_message_history', lang), callback_data="sms_view_logs"),
            InlineKeyboardButton(text=t('i18n_sms_setup_guide', lang), callback_data="sms_view_guide")
        ],
        [InlineKeyboardButton(text=t('i18n_sms_back_to_admin', lang), callback_data="admin_panel")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def register_sms_payment_handlers(dp, main_module):
    sms_payment_manager.set_main_module(main_module)

    def get_admin_id():
        return main_module.ADMIN_ID_INT

    def _clear_sms_sender_state(admin_id: int) -> None:
        st = main_module.user_states.get(admin_id)
        if isinstance(st, dict):
            st.pop("awaiting_sms_sender_add", None)
            st.pop("awaiting_sms_public_url", None)
            if not st:
                main_module.user_states.pop(admin_id, None)

    def _build_senders_view() -> Tuple[str, InlineKeyboardMarkup]:
        senders = sms_payment_manager.get_allowed_senders()
        if not senders:
            text = (
                "📱 <b>مدیریت فرستنده‌های مجاز پیامک</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "⚠️ <b>هیچ فرستنده‌ای تعریف نشده است!</b>\n"
                "تا زمانی که فرستنده بانک را ثبت نکنید، هیچ پیامکی به‌صورت خودکار تایید نمی‌شود.\n\n"
                "💡 <i>می‌توانید از دکمه زیر فرستنده را وارد کنید، یا در «تاریخچه پیامک‌ها» روی دکمه افزودن سریع کلیک کنید.</i>"
            )
        else:
            lines = [
                "📱 <b>مدیریت فرستنده‌های مجاز پیامک</b>",
                "━━━━━━━━━━━━━━━━━━━━━━",
                f"تعداد فرستنده‌های فعال: <b>{len(senders)}</b>\n",
            ]
            for idx, s in enumerate(senders, start=1):
                lines.append(f"{idx}. <code>{html.escape(s)}</code> (نرمال: <code>{html.escape(normalize_sender(s))}</code>)")
            lines.append("\nبرای حذف هر مورد روی دکمه حذف آن کلیک کنید:")
            text = "\n".join(lines)

        kb_rows = []
        for idx, s in enumerate(senders):
            kb_rows.append([InlineKeyboardButton(
                text=f"🗑 حذف: {s[:30]}",
                callback_data=f"sms_del_sender_{idx}",
            )])
        kb_rows.append([InlineKeyboardButton(text="➕ افزودن فرستنده جدید", callback_data="sms_add_sender")])
        kb_rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="admin_sms_payment")])
        return text, InlineKeyboardMarkup(inline_keyboard=kb_rows)

    def _build_token_security_view(reveal_token: bool = False, reveal_hmac: bool = False) -> Tuple[str, InlineKeyboardMarkup]:
        token = sms_payment_manager.get_secret_token()
        hmac_secret = sms_payment_manager.get_hmac_secret()
        token_disp = token if reveal_token else _mask_secret(token)
        hmac_disp = (hmac_secret if reveal_hmac else _mask_secret(hmac_secret)) if hmac_secret else "غیرفعال (تنظیم نشده)"
        hmac_status = "🟢 فعال (الزامی در X-Signature)" if hmac_secret else "🟡 غیرفعال"

        text = f"""🔑 <b>امنیت و توکن وب‌هوک پیامک</b>
━━━━━━━━━━━━━━━━━━━━━━
🔹 <b>توکن هدر (<code>X-Secret-Token</code>):</b>
<code>{html.escape(token_disp)}</code>

🔹 <b>امضای بدنه (<code>X-Signature</code> / HMAC-SHA256):</b> {hmac_status}
<code>{html.escape(hmac_disp)}</code>

🔒 <i>مقادیر حساس برای امنیت در نمایش پیش‌فرض ماسک شده‌اند. برای مشاهده کامل از دکمه‌های زیر استفاده کنید.</i>"""

        rows = [
            [
                InlineKeyboardButton(
                    text="🙈 مخفی کردن توکن" if reveal_token else "👁 نمایش کامل توکن",
                    callback_data="sms_view_token" if reveal_token else "sms_reveal_token",
                ),
                InlineKeyboardButton(text="🔄 بازتولید توکن", callback_data="sms_regenerate_token"),
            ],
            [
                InlineKeyboardButton(
                    text="🔄 تولید کلید جدید HMAC" if hmac_secret else "🔐 فعال‌سازی و تولید کلید HMAC",
                    callback_data="sms_generate_hmac",
                ),
            ],
        ]
        if hmac_secret:
            rows.append([
                InlineKeyboardButton(
                    text="🙈 مخفی کردن HMAC" if reveal_hmac else "👁 نمایش کامل HMAC",
                    callback_data="sms_view_token" if reveal_hmac else "sms_reveal_hmac",
                ),
                InlineKeyboardButton(text="❌ غیرفعال‌سازی HMAC", callback_data="sms_clear_hmac"),
            ])
        rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="admin_sms_payment")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    @dp.callback_query(F.data == "admin_sms_payment")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def admin_sms_payment_menu(callback: CallbackQuery):
        _clear_sms_sender_state(callback.from_user.id)
        lang = main_module.get_user(callback.from_user.id).get("lang", "fa")
        public_url = sms_payment_manager.get_public_url()
        token = sms_payment_manager.get_secret_token()
        masked_token = _mask_secret(token)
        hmac_secret = sms_payment_manager.get_hmac_secret()
        senders = sms_payment_manager.get_allowed_senders()
        sender_warning = (
            "\n⚠️ <b>هشدار:</b> هنوز هیچ فرستنده مجازی تعریف نشده است!"
            if not senders else ""
        )

        text = f"""💳 <b>تنظیمات تایید خودکار پرداخت پیامکی (بلوبانک)</b>
━━━━━━━━━━━━━━━━━━━━━━
🔹 <b>آدرس وب‌هوک امن:</b>
<code>{html.escape(public_url or 'تنظیم نشده')}</code>

🔹 <b>پورت لوکال سرور:</b> <code>{html.escape(sms_payment_manager.get_webhook_host())}:{sms_payment_manager.get_webhook_port()}</code>
🔹 <b>وضعیت سیستم:</b> {'🟢 فعال' if sms_payment_manager.is_enabled() else '🔴 غیرفعال'}
🔹 <b>حالت کاری:</b> {'🧪 تست (شبیه‌سازی و گزارش بدون تایید)' if sms_payment_manager.is_test_mode() else '⚡ تایید خودکار و تحویل آنی'}
🔹 <b>پنجره مجاز واریز:</b> {sms_payment_manager.get_window_minutes()} دقیقه
🔹 <b>فرستنده‌های مجاز:</b> {len(senders)} مورد
🔹 <b>امضای HMAC-SHA256:</b> {'🟢 فعال' if hmac_secret else '🟡 غیرفعال'}
🔹 <b>توکن جاری:</b> <code>{html.escape(masked_token)}</code>{sender_warning}
━━━━━━━━━━━━━━━━━━━━━━"""

        try:
            await callback.message.edit_text(
                text,
                reply_markup=get_admin_sms_settings_keyboard(lang),
                parse_mode=ParseMode.HTML
            )
        except Exception:
            await callback.message.answer(
                text,
                reply_markup=get_admin_sms_settings_keyboard(lang),
                parse_mode=ParseMode.HTML
            )
        await callback.answer()

    @dp.callback_query(F.data == "sms_senders_menu")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def sms_senders_menu(callback: CallbackQuery):
        _clear_sms_sender_state(callback.from_user.id)
        text, markup = _build_senders_view()
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        await callback.answer()

    @dp.callback_query(F.data == "sms_add_sender")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def sms_add_sender_prompt(callback: CallbackQuery):
        st = main_module.user_states.setdefault(callback.from_user.id, {})
        st["awaiting_sms_sender_add"] = True
        text = (
            "➕ <b>افزودن فرستنده مجاز پیامک</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "لطفاً شماره سرشماره یا نام دقیق فرستنده پیامک بانک را ارسال کنید\n"
            "(مثلاً <code>+9820008080</code> یا <code>blubank</code> یا <code>بلو</code>).\n\n"
            "<i>برای انصراف <code>/cancel</code> بفرستید یا دکمه بازگشت را بزنید.</i>"
        )
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="sms_senders_menu")]
        ])
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        await callback.answer()

    @dp.message(
        F.text,
        lambda m: (
            getattr(m, "from_user", None) is not None
            and m.from_user.id == get_admin_id()
            and bool(main_module.user_states.get(m.from_user.id, {}).get("awaiting_sms_sender_add"))
        ),
    )
    async def handle_sms_sender_input(message):
        admin_id = message.from_user.id
        raw = (message.text or "").strip()
        if raw == "/cancel":
            _clear_sms_sender_state(admin_id)
            text, markup = _build_senders_view()
            await message.reply(f"❌ عملیات لغو شد.\n\n{text}", reply_markup=markup, parse_mode=ParseMode.HTML)
            return

        ok, info = sms_payment_manager.add_allowed_sender(raw)
        if not ok:
            await message.reply(f"⚠️ {html.escape(info)}\nلطفاً دوباره ارسال کنید یا /cancel بزنید.", parse_mode=ParseMode.HTML)
            return

        _clear_sms_sender_state(admin_id)
        text, markup = _build_senders_view()
        await message.reply(
            f"✅ فرستنده <code>{html.escape(info)}</code> اضافه شد.\n\n{text}",
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
        )

    @dp.callback_query(F.data.startswith("sms_del_sender_"))
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def sms_delete_sender(callback: CallbackQuery):
        try:
            idx = int(callback.data.split("_")[3])
        except (IndexError, ValueError):
            await callback.answer("❌ نامعتبر", show_alert=True)
            return
        removed = sms_payment_manager.remove_allowed_sender_at(idx)
        if removed is None:
            await callback.answer("❌ فرستنده یافت نشد", show_alert=True)
        else:
            await callback.answer(f"🗑 فرستنده '{removed}' حذف شد", show_alert=False)
        text, markup = _build_senders_view()
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    @dp.callback_query(F.data.startswith("sms_quick_add_sender_"))
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def sms_quick_add_sender(callback: CallbackQuery):
        try:
            tx_id = int(callback.data.split("_")[4])
        except (IndexError, ValueError):
            await callback.answer("❌ نامعتبر", show_alert=True)
            return
        tx = await asyncio.to_thread(sms_payment_manager.db.get_transaction_by_id, tx_id)
        sender = (tx or {}).get("sender", "").strip()
        if not sender or sender == "UNKNOWN_SENDER":
            await callback.answer("❌ فرستنده معتبر یافت نشد", show_alert=True)
            return
        ok, info = sms_payment_manager.add_allowed_sender(sender)
        await callback.answer(f"✅ '{info}' به فرستنده‌های مجاز اضافه شد." if ok else f"ℹ️ {info}", show_alert=True)
        await view_sms_logs(callback)

    @dp.callback_query(F.data == "sms_toggle_enabled")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def toggle_sms_enabled(callback: CallbackQuery):
        cfg = sms_payment_manager._get_settings()
        cfg["enabled"] = not cfg.get("enabled", False)
        sms_payment_manager._save_settings()

        if cfg["enabled"]:
            try:
                await sms_payment_manager.server.start(
                    host=sms_payment_manager.get_webhook_host(),
                    port=sms_payment_manager.get_webhook_port()
                )
            except Exception:
                logger.error("Failed to start SMS webhook.")
        else:
            try:
                await sms_payment_manager.server.stop()
            except Exception:
                logger.error("Failed to stop SMS webhook.")

        await admin_sms_payment_menu(callback)

    @dp.callback_query(F.data == "sms_toggle_test_mode")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def toggle_sms_test_mode(callback: CallbackQuery):
        cfg = sms_payment_manager._get_settings()
        cfg["test_mode"] = not cfg.get("test_mode", True)
        sms_payment_manager._save_settings()
        await admin_sms_payment_menu(callback)

    @dp.callback_query(F.data == "sms_cycle_window")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def cycle_sms_window(callback: CallbackQuery):
        cfg = sms_payment_manager._get_settings()
        current = cfg.get("window_minutes", 30)
        windows = [15, 20, 30, 45, 60]
        try:
            idx = windows.index(current)
            next_w = windows[(idx + 1) % len(windows)]
        except ValueError:
            next_w = 30
        cfg["window_minutes"] = next_w
        sms_payment_manager._save_settings()
        await admin_sms_payment_menu(callback)

    @dp.callback_query(F.data == "sms_view_token")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def view_sms_token(callback: CallbackQuery):
        text, markup = _build_token_security_view(reveal_token=False, reveal_hmac=False)
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        await callback.answer()

    @dp.callback_query(F.data == "sms_reveal_token")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def reveal_sms_token(callback: CallbackQuery):
        text, markup = _build_token_security_view(reveal_token=True, reveal_hmac=False)
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        await callback.answer()

    @dp.callback_query(F.data == "sms_reveal_hmac")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def reveal_sms_hmac(callback: CallbackQuery):
        text, markup = _build_token_security_view(reveal_token=False, reveal_hmac=True)
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        await callback.answer()

    @dp.callback_query(F.data == "sms_regenerate_token")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def regenerate_sms_token(callback: CallbackQuery):
        cfg = sms_payment_manager._get_settings()
        cfg["secret_token"] = secrets.token_hex(24)
        sms_payment_manager._save_settings()
        await callback.answer("🔄 توکن جدید تولید شد (برای کپی «نمایش کامل» را بزنید)", show_alert=True)
        text, markup = _build_token_security_view(reveal_token=False, reveal_hmac=False)
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    @dp.callback_query(F.data == "sms_generate_hmac")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def generate_sms_hmac(callback: CallbackQuery):
        cfg = sms_payment_manager._get_settings()
        cfg["hmac_secret"] = secrets.token_hex(32)
        sms_payment_manager._save_settings()
        await callback.answer("🔐 کلید HMAC تولید و فعال شد (برای کپی «نمایش کامل HMAC» را بزنید)", show_alert=True)
        text, markup = _build_token_security_view(reveal_token=False, reveal_hmac=False)
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    @dp.callback_query(F.data == "sms_clear_hmac")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def clear_sms_hmac(callback: CallbackQuery):
        cfg = sms_payment_manager._get_settings()
        cfg["hmac_secret"] = ""
        sms_payment_manager._save_settings()
        await callback.answer("❌ امضای HMAC غیرفعال شد", show_alert=True)
        text, markup = _build_token_security_view(reveal_token=False, reveal_hmac=False)
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    def _build_sms_guide_view(tab: str, lang: str) -> Tuple[str, InlineKeyboardMarkup]:
        is_en = lang == "en"
        if tab not in ("overview", "tunnel", "app", "test"):
            tab = "overview"

        host = html.escape(str(sms_payment_manager.get_webhook_host() or "127.0.0.1"))
        port = sms_payment_manager.get_webhook_port()
        public_url = sms_payment_manager.get_public_url().strip()
        example_url = html.escape(public_url or "https://sms.yourdomain.com/api/sms-webhook")
        health_url = (
            html.escape(public_url.rstrip("/") + "/health")
            if public_url.rstrip("/").endswith("/api/sms-webhook")
            else html.escape((public_url.rstrip("/") if public_url else "https://sms.yourdomain.com") + "/api/sms-webhook/health")
        )
        enabled = sms_payment_manager.is_enabled()
        test_mode = sms_payment_manager.is_test_mode()
        hmac_on = sms_payment_manager.is_hmac_enabled()
        senders_cnt = len(sms_payment_manager.get_allowed_senders())
        token_masked = html.escape(_mask_secret(sms_payment_manager.get_secret_token()))

        if tab == "overview":
            if is_en:
                text = (
                    "☁️ <b>SMS Auto-Pay &amp; Cloudflare Tunnel Guide</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "<blockquote>📱 <b>Android Phone</b> ➔ ☁️ <b>Cloudflare Tunnel (HTTPS)</b>\n"
                    f"➔ 🖥️ <code>{host}:{port}</code> ➔ 🤖 <b>VeloraBot</b></blockquote>\n\n"
                    "<b>📋 Live Readiness Checklist:</b>\n"
                    f"• {'🟢' if enabled else '🔴'} <b>Webhook Server:</b> {'Active' if enabled else 'Disabled'}\n"
                    f"• {'🧪' if test_mode else '⚡'} <b>Mode:</b> {'Test (safe simulation)' if test_mode else 'Live auto-approve'}\n"
                    f"• {'🟢' if public_url else '🟡'} <b>Public URL:</b> {f'<code>{html.escape(public_url)}</code>' if public_url else '<i>Not set yet</i>'}\n"
                    f"• {'🟢' if senders_cnt > 0 else '⚠️'} <b>Allowed Senders:</b> {senders_cnt}"
                    + (" <i>(required!)</i>" if senders_cnt == 0 else "")
                    + f"\n• {'🟢' if hmac_on else '🟡'} <b>HMAC-SHA256:</b> {'Enabled' if hmac_on else 'Optional (recommended)'}\n\n"
                    "<b>🚀 Recommended Setup Order:</b>\n"
                    "<b>1.</b> Open <b>☁️ 1. Cloudflare Tunnel</b> and connect your domain to "
                    f"<code>http://{host}:{port}</code>.\n"
                    "<b>2.</b> Save your public URL using <b>🌐 Webhook URL</b>.\n"
                    "<b>3.</b> Add your bank sender ID and configure <b>📱 2. Phone App</b>.\n"
                    "<b>4.</b> Run <b>🧪 3. Test &amp; Fix</b> while in Test mode before going Live."
                )
            else:
                text = (
                    "☁️ <b>راهنمای پرداخت پیامکی و تانل کلادفلر</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "<blockquote>📱 <b>گوشی اندروید</b> ➔ ☁️ <b>تانل کلادفلر (HTTPS)</b>\n"
                    f"➔ 🖥️ <code>{host}:{port}</code> ➔ 🤖 <b>VeloraBot</b></blockquote>\n\n"
                    "<b>📋 چک‌لیست وضعیت فعلی ربات:</b>\n"
                    f"• {'🟢' if enabled else '🔴'} <b>سرور وب‌هوک:</b> {'فعال' if enabled else 'غیرفعال'}\n"
                    f"• {'🧪' if test_mode else '⚡'} <b>حالت کاری:</b> {'آزمایشی (امن)' if test_mode else 'تأیید خودکار زنده'}\n"
                    f"• {'🟢' if public_url else '🟡'} <b>آدرس عمومی:</b> {f'<code>{html.escape(public_url)}</code>' if public_url else '<i>هنوز ثبت نشده</i>'}\n"
                    f"• {'🟢' if senders_cnt > 0 else '⚠️'} <b>فرستنده‌های مجاز:</b> {senders_cnt} مورد"
                    + (" <i>(الزامی!)</i>" if senders_cnt == 0 else "")
                    + f"\n• {'🟢' if hmac_on else '🟡'} <b>امضای HMAC-SHA256:</b> {'فعال' if hmac_on else 'پیشنهادی (غیرفعال)'}\n\n"
                    "<b>🚀 ترتیب راه‌اندازی در ۴ قدم:</b>\n"
                    "<b>۱.</b> از تب <b>☁️ ۱. تانل کلادفلر</b>، دامنه را به "
                    f"<code>http://{host}:{port}</code> وصل کنید.\n"
                    "<b>۲.</b> آدرس نهایی را در <b>🌐 ثبت/تغییر آدرس وب‌هوک</b> ذخیره کنید.\n"
                    "<b>۳.</b> فرستنده پیامک بانک را ثبت و طبق تب <b>📱 ۲. اپ گوشی</b> تنظیم کنید.\n"
                    "<b>۴.</b> در حالت آزمایشی از تب <b>🧪 ۳. تست و عیب‌یابی</b> تست بگیرید."
                )
        elif tab == "tunnel":
            if is_en:
                text = (
                    "☁️ <b>Step 1 — Cloudflare Tunnel Setup</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "<b>1) Create the Tunnel</b>\n"
                    "Open <code>one.dash.cloudflare.com</code> → <b>Networks → Tunnels → Create a tunnel → Cloudflared</b>, name it <code>velorabot-sms</code>, and copy the install token command.\n\n"
                    "<b>2) Install &amp; Run cloudflared on Your Server</b>\n"
                    "<pre><code class=\"language-bash\">curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb -o cloudflared.deb\n"
                    "sudo dpkg -i cloudflared.deb\n"
                    "sudo cloudflared service install YOUR_CF_TUNNEL_TOKEN</code></pre>\n\n"
                    "<b>3) Map Public Hostname</b>\n"
                    "In the tunnel's <b>Public Hostname</b> tab:\n"
                    "• <b>Subdomain / Domain:</b> <code>sms.yourdomain.com</code>\n"
                    "• <b>Service Type:</b> <code>HTTP</code>\n"
                    f"• <b>URL:</b> <code>{host}:{port}</code>\n"
                    "• <b>Path (optional):</b> <code>/api/sms-webhook</code>\n\n"
                    "<blockquote expandable>🔒 <b>ARM64 &amp; Security Note</b>\n"
                    "• On ARM64 servers replace <code>amd64</code> with <code>arm64</code>.\n"
                    "• Check service status: <code>sudo systemctl status cloudflared</code>\n"
                    f"• Keep port <code>{port}</code> closed in your firewall! It listens only on <code>{host}</code>; Cloudflare Tunnel handles HTTPS securely with no open inbound ports.</blockquote>"
                )
            else:
                text = (
                    "☁️ <b>گام ۱ — راه‌اندازی تانل کلادفلر (Cloudflare Tunnel)</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "<b>۱) ساخت تانل در پنل کلادفلر</b>\n"
                    "وارد <code>one.dash.cloudflare.com</code> شوید ← مسیر <b>Networks ← Tunnels ← Create a tunnel ← Cloudflared</b>، نام <code>velorabot-sms</code> را بگذارید و توکن نصب را کپی کنید.\n\n"
                    "<b>۲) نصب و اجرای سرویس روی سرور ربات</b>\n"
                    "<pre><code class=\"language-bash\">curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb -o cloudflared.deb\n"
                    "sudo dpkg -i cloudflared.deb\n"
                    "sudo cloudflared service install YOUR_CF_TUNNEL_TOKEN</code></pre>\n\n"
                    "<b>۳) اتصال دامنه (Public Hostname)</b>\n"
                    "• <b>Subdomain / Domain:</b> مثلاً <code>sms.yourdomain.com</code>\n"
                    "• <b>Service Type:</b> <code>HTTP</code>\n"
                    f"• <b>URL:</b> <code>{host}:{port}</code>\n"
                    "• <b>Path (اختیاری):</b> <code>/api/sms-webhook</code>\n\n"
                    "<blockquote expandable>🔒 <b>نکته سرور ARM64 و امنیت</b>\n"
                    "• در سرورهای ARM64 به‌جای <code>amd64</code> از <code>arm64</code> استفاده کنید.\n"
                    "• بررسی وضعیت سرویس: <code>sudo systemctl status cloudflared</code>\n"
                    f"• پورت <code>{port}</code> را در فایروال باز نکنید! وب‌هوک فقط روی <code>{host}</code> گوش می‌دهد و تانل کلادفلر ارتباط HTTPS امن را برقرار می‌کند.</blockquote>"
                )
        elif tab == "app":
            if is_en:
                text = (
                    "📱 <b>Step 2 — Android SMS Forwarder Setup</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "<b>Before you start:</b>\n"
                    "• Add your bank's exact sender ID under <b>Allowed Senders</b>.\n"
                    "• Enable <b>HMAC-SHA256</b> under <b>Webhook Token</b> (recommended).\n\n"
                    "<b>Webhook Settings in SMS Forwarder:</b>\n"
                    f"• <b>URL:</b> <code>{example_url}</code>\n"
                    "• <b>Method:</b> <code>POST</code>\n"
                    "• <b>Store failed messages for retry:</b> <code>ON</code>\n"
                    "• <b>Sign with HMAC-SHA-256:</b> <code>ON</code> <i>(header: <code>X-Signature</code>)</i>\n\n"
                    "<b>Headers:</b>\n"
                    f"<pre>X-Secret-Token: YOUR_FULL_TOKEN ({token_masked})\n"
                    "Content-Type: application/json</pre>\n"
                    "<b>JSON Body Template:</b>\n"
                    "<pre><code class=\"language-json\">{\"sender\":\"%from%\",\"message\":\"%text%\",\"received_at\":\"%receivedStamp%\"}</code></pre>\n\n"
                    "<blockquote expandable>🔋 <b>Android Background Tip</b>\n"
                    "Set Battery Usage to <b>Unrestricted</b> for SMS Forwarder, allow SMS permission, and lock the app in Recents so Android doesn't kill it while the screen is off.</blockquote>"
                )
            else:
                text = (
                    "📱 <b>گام ۲ — تنظیم اپلیکیشن گوشی (SMS Forwarder)</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "<b>پیش‌نیازها در پنل ادمین:</b>\n"
                    "• شماره یا نام دقیق فرستنده بانک را در <b>فرستنده‌های مجاز</b> ثبت کنید.\n"
                    "• از بخش <b>توکن و HMAC</b>، توکن کامل و کلید HMAC-SHA256 را کپی کنید.\n\n"
                    "<b>تنظیمات وب‌هوک در اپلیکیشن گوشی:</b>\n"
                    f"• <b>آدرس (URL):</b> <code>{example_url}</code>\n"
                    "• <b>متد (Method):</b> <code>POST</code>\n"
                    "• <b>Store failed messages for retry:</b> <code>روشن (ON)</code>\n"
                    "• <b>Sign with HMAC-SHA-256:</b> <code>روشن (ON)</code> <i>(در هدر <code>X-Signature</code>)</i>\n\n"
                    "<b>هدرها (Headers):</b>\n"
                    f"<pre>X-Secret-Token: YOUR_FULL_TOKEN ({token_masked})\n"
                    "Content-Type: application/json</pre>\n"
                    "<b>بدنه پیام (JSON Payload):</b>\n"
                    "<pre><code class=\"language-json\">{\"sender\":\"%from%\",\"message\":\"%text%\",\"received_at\":\"%receivedStamp%\"}</code></pre>\n\n"
                    "<blockquote expandable>🔋 <b>نکته مهم برای جلوگیری از خوابیدن برنامه</b>\n"
                    "در تنظیمات اندروید، مصرف باتری برنامه SMS Forwarder را روی <b>بدون محدودیت (Unrestricted)</b> بگذارید و دسترسی پیامک را دائمی کنید تا در خاموشی صفحه پیامک‌ها فوری ارسال شوند.</blockquote>"
                )
        else:  # test
            if is_en:
                text = (
                    "🧪 <b>Step 3 — Health Check &amp; Troubleshooting</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "<b>1) Local Server Check (on VPS):</b>\n"
                    f"<pre><code class=\"language-bash\">curl -s http://{host}:{port}/api/sms-webhook/health</code></pre>\n"
                    "<b>2) Public Cloudflare Tunnel Check:</b>\n"
                    f"<pre><code class=\"language-bash\">curl -s {health_url}</code></pre>\n"
                    "<i>Expected response:</i> <code>{\"status\": \"ok\", ...}</code>\n\n"
                    "<b>3) Safe Go-Live Checklist:</b>\n"
                    "• Keep <b>Test Mode ON</b> and send a sample bank SMS.\n"
                    "• Check <b>SMS History</b>; if sender was blocked, tap <b>Add Sender</b>.\n"
                    "• Once matched cleanly in Test Mode, switch to <b>Live Mode</b>.\n\n"
                    "<blockquote expandable>🛠️ <b>Common Error Codes</b>\n"
                    "• <b>HTTP 401:</b> Wrong <code>X-Secret-Token</code> or invalid <code>X-Signature</code> (HMAC).\n"
                    "• <b>HTTP 503:</b> SMS Auto-Pay is disabled in this admin menu.\n"
                    "• <b>HTTP 502 / Error 1033:</b> <code>cloudflared</code> is down or wrong local port.\n"
                    "• <b>unparsed:</b> Sender ID not added to Allowed Senders or non-bank SMS.</blockquote>"
                )
            else:
                text = (
                    "🧪 <b>گام ۳ — تست اتصال و عیب‌یابی سریع</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "<b>۱) تست سرور لوکال (داخل SSH سرور):</b>\n"
                    f"<pre><code class=\"language-bash\">curl -s http://{host}:{port}/api/sms-webhook/health</code></pre>\n"
                    "<b>۲) تست عمومی از طریق تانل کلادفلر:</b>\n"
                    f"<pre><code class=\"language-bash\">curl -s {health_url}</code></pre>\n"
                    "<i>پاسخ صحیح:</i> <code>{\"status\": \"ok\", ...}</code>\n\n"
                    "<b>۳) روش ایمن برای فعال‌سازی واقعی:</b>\n"
                    "• روی <b>حالت آزمایشی (Test Mode)</b> یک پیامک بانکی تست بفرستید.\n"
                    "• وارد <b>تاریخچه پیامک‌ها</b> شوید؛ اگر فرستنده رد شده بود با یک کلیک اضافه‌اش کنید.\n"
                    "• بعد از تطبیق موفق، حالت را روی <b>تأیید خودکار زنده</b> بگذارید.\n\n"
                    "<blockquote expandable>🛠️ <b>جدول سریع خطاهای رایج</b>\n"
                    "• <b>HTTP 401:</b> توکن <code>X-Secret-Token</code> یا امضای <code>X-Signature</code> اشتباه است.\n"
                    "• <b>HTTP 503:</b> سیستم پیامکی از همین منوی ادمین خاموش است.\n"
                    "• <b>HTTP 502 / Error 1033:</b> سرویس <code>cloudflared</code> قطع است یا پورت اشتباه وارد شده.\n"
                    "• <b>unparsed:</b> فرستنده در لیست مجاز نیست یا فرمت پیامک بانکی شناخته نشد.</blockquote>"
                )

        def _tab_btn(key: str, fa_lbl: str, en_lbl: str, cb: str) -> InlineKeyboardButton:
            lbl = en_lbl if is_en else fa_lbl
            is_active = tab == key
            return InlineKeyboardButton(
                text=f"● {lbl}" if is_active else lbl,
                callback_data=cb,
                style="primary" if is_active else None,
            )

        rows = [
            [
                _tab_btn("overview", "📋 نمای کلی", "📋 Overview", "sms_guide_overview"),
                _tab_btn("tunnel", "☁️ ۱. تانل کلادفلر", "☁️ 1. Tunnel", "sms_guide_tunnel"),
            ],
            [
                _tab_btn("app", "📱 ۲. اپ گوشی", "📱 2. Phone App", "sms_guide_app"),
                _tab_btn("test", "🧪 ۳. تست و عیب‌یابی", "🧪 3. Test & Fix", "sms_guide_test"),
            ],
            [
                InlineKeyboardButton(
                    text="🌐 Webhook URL" if is_en else "🌐 ثبت آدرس وب‌هوک",
                    callback_data="sms_set_public_url",
                ),
                InlineKeyboardButton(
                    text="🔑 Token & HMAC" if is_en else "🔑 توکن و HMAC",
                    callback_data="sms_view_token",
                ),
            ],
            [
                InlineKeyboardButton(text=main_module.t('back_14968ad63f', lang), callback_data="admin_sms_payment"),
            ],
        ]
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    async def _render_sms_guide(callback: CallbackQuery, tab: str) -> None:
        _clear_sms_sender_state(callback.from_user.id)
        lang = main_module.get_user(callback.from_user.id).get("lang", "fa")
        text, markup = _build_sms_guide_view(tab, lang)
        try:
            await callback.message.edit_text(
                text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                logger.warning(f"Failed to edit SMS guide tab '{tab}': {exc}")
        await callback.answer()

    @dp.callback_query(F.data == "sms_view_guide")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def view_sms_guide(callback: CallbackQuery):
        await _render_sms_guide(callback, "overview")

    @dp.callback_query(F.data == "sms_guide_overview")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def sms_guide_overview(callback: CallbackQuery):
        await _render_sms_guide(callback, "overview")

    @dp.callback_query(F.data == "sms_guide_tunnel")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def sms_guide_tunnel(callback: CallbackQuery):
        await _render_sms_guide(callback, "tunnel")

    @dp.callback_query(F.data == "sms_guide_app")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def sms_guide_app(callback: CallbackQuery):
        await _render_sms_guide(callback, "app")

    @dp.callback_query(F.data == "sms_guide_test")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def sms_guide_test(callback: CallbackQuery):
        await _render_sms_guide(callback, "test")

    @dp.callback_query(F.data == "sms_set_public_url")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def sms_set_public_url_prompt(callback: CallbackQuery):
        lang = main_module.get_user(callback.from_user.id).get("lang", "fa")
        is_en = lang == "en"
        _clear_sms_sender_state(callback.from_user.id)
        st = main_module.user_states.setdefault(callback.from_user.id, {})
        st["awaiting_sms_public_url"] = True
        cur_url = sms_payment_manager.get_public_url()
        cur_disp = f"<code>{html.escape(cur_url)}</code>" if cur_url else ("<i>Not set</i>" if is_en else "<i>تنظیم نشده</i>")
        if is_en:
            text = (
                "🌐 <b>Set Public Webhook URL (Cloudflare Tunnel)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"Current URL: {cur_disp}\n\n"
                "Send your Cloudflare Tunnel domain or full webhook URL:\n"
                "• Example: <code>https://sms.yourdomain.com</code>\n"
                "• Or full: <code>https://sms.yourdomain.com/api/sms-webhook</code>\n\n"
                "<i>If you enter only the domain, <code>/api/sms-webhook</code> is appended automatically.\n"
                "Send <code>clear</code> to remove it, or <code>/cancel</code> to abort.</i>"
            )
            back_lbl = "🔙 Back"
        else:
            text = (
                "🌐 <b>ثبت آدرس عمومی وب‌هوک (دامنه تانل کلادفلر)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"آدرس فعلی: {cur_disp}\n\n"
                "دامنه تانل کلادفلر یا آدرس کامل وب‌هوک را بفرستید:\n"
                "• مثال ساده: <code>https://sms.yourdomain.com</code>\n"
                "• مثال کامل: <code>https://sms.yourdomain.com/api/sms-webhook</code>\n\n"
                "<i>اگر فقط دامنه را بفرستید، مسیر <code>/api/sms-webhook</code> خودکار اضافه می‌شود.\n"
                "برای حذف آدرس <code>حذف</code> یا <code>clear</code> و برای انصراف <code>/cancel</code> بفرستید.</i>"
            )
            back_lbl = "🔙 بازگشت"
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=back_lbl, callback_data="sms_guide_tunnel")]
        ])
        await callback.message.edit_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        await callback.answer()

    @dp.message(
        F.text,
        lambda m: (
            getattr(m, "from_user", None) is not None
            and m.from_user.id == get_admin_id()
            and bool(main_module.user_states.get(m.from_user.id, {}).get("awaiting_sms_public_url"))
        ),
    )
    async def handle_sms_public_url_input(message):
        admin_id = message.from_user.id
        lang = main_module.get_user(admin_id).get("lang", "fa")
        is_en = lang == "en"
        raw = (message.text or "").strip()

        if raw == "/cancel":
            _clear_sms_sender_state(admin_id)
            text, markup = _build_sms_guide_view("tunnel", lang)
            await message.reply(
                ("❌ Cancelled.\n\n" if is_en else "❌ عملیات لغو شد.\n\n") + text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return

        if raw.lower() in ("clear", "none", "حذف"):
            sms_payment_manager.set_public_url("")
            _clear_sms_sender_state(admin_id)
            text, markup = _build_sms_guide_view("overview", lang)
            await message.reply(
                ("🗑 Public webhook URL cleared.\n\n" if is_en else "🗑 آدرس عمومی وب‌هوک پاک شد.\n\n") + text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return

        ok, info = sms_payment_manager.set_public_url(raw)
        if not ok:
            await message.reply(
                (f"⚠️ {html.escape(info)}\nTry again or send /cancel." if is_en else f"⚠️ {html.escape(info)}\nلطفاً دوباره ارسال کنید یا /cancel بزنید."),
                parse_mode=ParseMode.HTML,
            )
            return

        _clear_sms_sender_state(admin_id)
        text, markup = _build_sms_guide_view("app", lang)
        await message.reply(
            (
                f"✅ Webhook URL saved:\n<code>{html.escape(info)}</code>\n\n"
                if is_en
                else f"✅ آدرس وب‌هوک ذخیره شد:\n<code>{html.escape(info)}</code>\n\n"
            ) + text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    @dp.callback_query(F.data == "sms_view_logs")
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def view_sms_logs(callback: CallbackQuery):
        recent = await asyncio.to_thread(sms_payment_manager.db.get_recent_transactions, limit=8)
        allowed_norm = {normalize_sender(s) for s in sms_payment_manager.get_allowed_senders() if normalize_sender(s)}
        quick_add_buttons = []
        seen_quick_norm = set()

        if not recent:
            msg = "📭 تاکنون هیچ پیامکی ثبت نشده است."
        else:
            lines = ["📋 <b>آخرین پیامک‌های دریافتی از گوشی:</b>\n━━━━━━━━━━━━━━━━━━━━━━"]
            for r in recent:
                st = str(r.get("status") or "")
                status_emoji = (
                    "✅" if st == "approved"
                    else "🧪" if "test" in st
                    else "🚫" if st == "unparsed"
                    else "⚠️"
                )
                amt = f"{r.get('amount_toman', 0):,} ت" if r.get("amount_toman") else "غیربانکی/ردشده"
                raw_sender_val = str(r.get("sender") or "N/A")
                sender_str = html.escape(raw_sender_val)
                raw_preview = html.escape((r.get("raw_text") or "").replace("\n", " ")[:45])
                notes = html.escape(str(r.get("confidence_notes") or ""))
                safe_st = html.escape(st)

                lines.append(f"{status_emoji} <b>#{r['id']}</b> | از: <code>{sender_str}</code> | {amt} | <code>{safe_st}</code>")
                lines.append(f"   💬 متن: <i>{raw_preview}...</i>")
                if notes:
                    lines.append(f"   📌 نتیجه: {notes}")
                if r.get("matched_order_id"):
                    lines.append(f"   ↳ سفارش #{r['matched_order_id']}")
                lines.append("")

                if st == "unparsed" and raw_sender_val not in ("", "N/A", "UNKNOWN_SENDER"):
                    snorm = normalize_sender(raw_sender_val)
                    if snorm and snorm not in allowed_norm and snorm not in seen_quick_norm and len(quick_add_buttons) < 3:
                        seen_quick_norm.add(snorm)
                        quick_add_buttons.append([InlineKeyboardButton(
                            text=f"➕ افزودن فرستنده: {raw_sender_val[:28]}",
                            callback_data=f"sms_quick_add_sender_{r['id']}",
                        )])
            msg = "\n".join(lines)

        kb_rows = quick_add_buttons + [
            [InlineKeyboardButton(text="🔄 بروزرسانی لیست", callback_data="sms_view_logs")],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="admin_sms_payment")],
        ]
        markup = InlineKeyboardMarkup(inline_keyboard=kb_rows)
        try:
            await callback.message.edit_text(msg, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        await callback.answer()

    @dp.callback_query(F.data.startswith("sms_resolve_amb_"))
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def resolve_ambiguous_sms(callback: CallbackQuery):
        parts = callback.data.split("_")
        try:
            tx_id = int(parts[3])
            order_id = int(parts[4])
        except (IndexError, ValueError):
            await callback.answer("❌ داده‌های نامعتبر", show_alert=True)
            return

        claim_res = await asyncio.to_thread(
            sms_payment_manager.db.admin_claim_ambiguous_sms,
            tx_id=tx_id,
            order_id=order_id,
        )
        if claim_res.get("status") != "approved":
            await callback.answer(f"❌ {claim_res.get('reason', 'خطا')}", show_alert=True)
            return

        reservation = claim_res["reservation"]
        order_type = reservation.get("order_type", "purchase")
        await callback.answer("⏳ در حال تایید و تحویل سفارش...", show_alert=False)

        status_res, err_msg = await sms_payment_manager._execute_fulfillment(order_id, order_type)
        db_status = "blocked_order_status" if status_res == "order_not_payable" else status_res
        await asyncio.to_thread(
            sms_payment_manager.db.update_fulfillment_status,
            tx_id=tx_id,
            status=db_status,
            error_message=err_msg,
        )

        if status_res == "fulfilled":
            await sms_payment_manager._update_user_payment_message(reservation)
            await callback.message.edit_text(
                f"✅ پیامک #{tx_id} برای سفارش #{order_id} تایید و سرویس با موفقیت تحویل شد.",
                reply_markup=None,
            )
        elif status_res == "manual_fulfillment_required":
            await callback.message.edit_text(
                f"ℹ️ پرداخت سفارش #{order_id} تایید شد اما پنل غیرفعال است. لطفاً دستی تحویل دهید.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="🔍 مشاهده سفارش", callback_data=f"view_order_{order_id}")
                ]]),
            )
        elif status_res == "order_not_payable":
            await callback.message.edit_text(
                f"🚨 سفارش #{order_id} در وضعیت غیرقابل پرداخت است: <code>{html.escape(err_msg)}</code>",
                reply_markup=None,
                parse_mode=ParseMode.HTML,
            )
        else:
            await callback.message.edit_text(
                f"⚠️ پرداخت سفارش #{order_id} تایید شد اما تحویل با خطا مواجه شد: <code>{html.escape(err_msg)}</code>",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="🔄 تلاش مجدد برای تحویل", callback_data=f"sms_retry_{order_id}_{tx_id}")
                ]]),
                parse_mode=ParseMode.HTML,
            )

    @dp.callback_query(F.data.startswith("sms_retry_"))
    @admin_only(answer_on_denied=False, admin_id_getter=get_admin_id)
    async def retry_sms_fulfillment(callback: CallbackQuery):
        parts = callback.data.split("_")
        try:
            order_id = int(parts[2])
            tx_id = int(parts[3])
        except (IndexError, ValueError):
            await callback.answer("❌ داده‌های نامعتبر", show_alert=True)
            return

        order = main_module.orders.get(str(order_id))
        if not order:
            await callback.answer("❌ سفارش یافت نشد", show_alert=True)
            return

        order_type = order.get("type", "purchase")
        await callback.answer("⏳ در حال تلاش مجدد برای تحویل...", show_alert=False)

        status_res, err_msg = await sms_payment_manager._execute_fulfillment(order_id, order_type)
        db_status = "blocked_order_status" if status_res == "order_not_payable" else status_res
        await asyncio.to_thread(
            sms_payment_manager.db.update_fulfillment_status,
            tx_id=tx_id,
            status=db_status,
            error_message=err_msg
        )

        if status_res == "fulfilled":
            await sms_payment_manager._update_user_payment_message({"order_id": order_id})
            await callback.message.edit_text(
                f"✅ تحویل سفارش #{order_id} با موفقیت انجام شد و کانفیگ ارسال گردید.",
                reply_markup=None
            )
        elif status_res == "order_not_payable":
            await callback.message.edit_text(
                f"🚨 سفارش #{order_id} قابل تحویل نیست: <code>{html.escape(err_msg)}</code>",
                reply_markup=None,
                parse_mode=ParseMode.HTML,
            )
        else:
            await callback.answer(f"❌ خطا مجدداً رخ داد: {err_msg[:40]}", show_alert=True)

    _verify_btn_cooldowns: Dict[Tuple[int, int], float] = {}

    @dp.callback_query(F.data.startswith("verify_sms_pay_"))
    async def verify_sms_payment_user_button(callback: CallbackQuery):
        """دکمه «پرداخت کردم بررسی کن» روی رسید کارت به کارت هنگام فعال بودن تایید پیامکی"""
        user_id = callback.from_user.id
        lang = main_module.get_user(user_id).get("lang", "fa")

        try:
            order_id = int(callback.data.replace("verify_sms_pay_", "", 1))
        except (ValueError, TypeError):
            await callback.answer("❌ سفارش نامعتبر است." if lang == "fa" else "❌ Invalid order.", show_alert=True)
            return

        order = main_module.orders.get(str(order_id))
        if not order or (order.get("user_id") != user_id and user_id != get_admin_id()):
            await callback.answer("❌ سفارش یافت نشد." if lang == "fa" else "❌ Order not found.", show_alert=True)
            return

        now_mono = time.monotonic()
        ckey = (user_id, order_id)
        last_ts = _verify_btn_cooldowns.get(ckey, 0.0)
        if (now_mono - last_ts) < 3.0:
            await callback.answer(
                "⏳ لطفاً چند ثانیه صبر کنید..." if lang == "fa" else "⏳ Please wait a few seconds...",
                show_alert=False,
            )
            return
        if len(_verify_btn_cooldowns) > 2000:
            _verify_btn_cooldowns.clear()
        _verify_btn_cooldowns[ckey] = now_mono

        expired_msg = (
            "⏰ رسید منقضی شده! لطفاً رسید جدید ثبت کنید و فیش واریزیتون رو بفرستید."
            if lang == "fa"
            else "⏰ This receipt has expired! Please create a new order and submit a new payment receipt."
        )
        pending_msg = (
            "هنوز واریزیت به دستمون نرسیده. بعد از کارت به کارت یکی دو دقیقه صبر کن، خودکار تایید میشه."
            if lang == "fa"
            else "Your payment hasn't arrived yet. Wait 1–2 minutes after your transfer — it will be verified automatically."
        )

        order_status = order.get("status")
        if _is_sms_order_delivered(order):
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.answer(
                "✅ پرداخت این سفارش قبلاً به صورت خودکار تأیید و فعال شده است!"
                if lang == "fa"
                else "✅ Payment for this order has already been verified and activated!",
                show_alert=True,
            )
            return

        if order_status in ("cancelled", "expired", "rejected", "deleted"):
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.answer(expired_msg, show_alert=True)
            return

        result = await sms_payment_manager.verify_payment_by_user_button(order_id)
        res_status = result.get("status")

        if res_status == "expired":
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.answer(expired_msg, show_alert=True)
            return

        if res_status == "already_approved":
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.answer(
                "✅ پرداخت شما قبلاً به صورت خودکار تأیید و فعال شده است!"
                if lang == "fa"
                else "✅ Your payment has already been verified automatically!",
                show_alert=True,
            )
            return

        if res_status == "verified_now":
            fulfillment = result.get("fulfillment", "")
            otype = result.get("order_type", order.get("type", "purchase"))
            if fulfillment == "fulfilled":
                refreshed = main_module.orders.get(str(order_id)) or order
                if otype == "balance_charge":
                    if refreshed.get("auto_purchase_completed"):
                        ok_msg = (
                            "✅ پرداخت مابقی تأیید و سرویس شما به‌صورت خودکار فعال شد!"
                            if lang == "fa"
                            else "✅ Shortage payment verified and your service is now active!"
                        )
                    elif refreshed.get("is_shortage_topup"):
                        ok_msg = (
                            "✅ پرداخت مابقی به کیف پول شما اضافه شد! جزئیات را در پیام ربات ببینید."
                            if lang == "fa"
                            else "✅ Shortage payment credited to your wallet! See bot message for details."
                        )
                    else:
                        ok_msg = (
                            "✅ پرداخت شما تأیید شد و موجودی حساب شما شارژ گردید!"
                            if lang == "fa"
                            else "✅ Your payment was verified and your wallet balance has been credited!"
                        )
                else:
                    ok_msg = (
                        "✅ پرداخت شما با موفقیت تأیید و سرویس شما فعال شد!"
                        if lang == "fa"
                        else "✅ Your payment has been verified and your service is now active!"
                    )
                await callback.answer(ok_msg, show_alert=True)
            elif fulfillment == "manual_fulfillment_required":
                await callback.answer(
                    "✅ پرداخت شما تأیید شد! سفارش جهت تحویل به ادمین ارسال شد."
                    if lang == "fa"
                    else "✅ Payment verified! Your order has been queued for admin delivery.",
                    show_alert=True,
                )
            else:
                await callback.answer(
                    "✅ پرداخت شما تأیید شد، اما تحویل خودکار با خطای موقت پنل مواجه شد و به ادمین اطلاع داده شد."
                    if lang == "fa"
                    else "✅ Payment verified, but automatic panel delivery hit a temporary error; admin was notified.",
                    show_alert=True,
                )
            return

        if res_status == "test_matched":
            await callback.answer(
                "🧪 حالت تست فعال است: پیامک واریز تطبیق یافت ولی سفارش در حالت تست تایید نهایی نمی‌شود."
                if lang == "fa"
                else "🧪 Test mode is active: SMS matched, but live orders are not finalized in test mode.",
                show_alert=True,
            )
            return

        if res_status == "no_reservation":
            created_raw = order.get("created_at") or order.get("date")
            if created_raw:
                try:
                    created_dt = datetime.fromisoformat(str(created_raw).replace(" ", "T"))
                    if created_dt.tzinfo is None:
                        created_dt = created_dt.replace(tzinfo=TEHRAN_TZ)
                    age_sec = (datetime.now(TEHRAN_TZ) - created_dt).total_seconds()
                    if age_sec > sms_payment_manager.get_window_minutes() * 60:
                        await callback.answer(expired_msg, show_alert=True)
                        return
                except Exception:
                    pass

        await callback.answer(pending_msg, show_alert=True)
