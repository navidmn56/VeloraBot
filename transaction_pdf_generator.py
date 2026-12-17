"""
transaction_pdf_generator.py
----------------------------
تولید صورت‌حساب رسمی تراکنش‌ها در قالب PDF برداری (A4 چندصفحه‌ای)
- طراحی رسمی و مدرن (هدر گرادیانت سرمه‌ای، QR تأیید بات، کارت‌های خلاصه و جدول تراکنش‌ها)
- دریافت نام و آیدی ربات در تلگرام به‌صورت داینامیک
- پشتیبانی کامل دوزبانه (فارسی RTL با تاریخ شمسی + انگلیسی LTR)
- ترد-سیف و ایمن در رندر هم‌زمان (بدون استفاده از pyplot و بدون نشت حافظه)
"""

import io
import itertools
import logging
import math
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import matplotlib as mpl
import matplotlib.font_manager as fm
import matplotlib.ft2font as ft2font
import numpy as np
import qrcode
from matplotlib import _text_helpers
from matplotlib.backends.backend_pdf import (
    PdfPages,
    RendererPdf,
    _get_link_annotation,
)
from matplotlib.figure import Figure
from matplotlib.font_manager import FontPath
from matplotlib.patches import Circle, FancyBboxPatch, Polygon, Rectangle

try:
    from fontTools.ttLib import TTFont
except ImportError:  # pragma: no cover
    TTFont = None

try:
    import arabic_reshaper
    from bidi.algorithm import get_display
except ImportError:  # pragma: no cover
    arabic_reshaper = None
    get_display = None

logger = logging.getLogger(__name__)

mpl.rcParams["pdf.fonttype"] = 42
mpl.rcParams["ps.fonttype"] = 42

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_FONTS_DIR = os.path.join(_BASE_DIR, "assets", "fonts")
_REGULAR_FONT_PATH = os.path.join(_FONTS_DIR, "Vazirmatn-Regular.ttf")
_BOLD_FONT_PATH = os.path.join(_FONTS_DIR, "Vazirmatn-Bold.ttf")

HAS_RAQM = (
    getattr(ft2font, "__libraqm_version__", None) is not None
    and hasattr(ft2font.FT2Font, "_layout")
)

PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
PERSIAN_MONTHS_FA = [
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
]
PERSIAN_MONTHS_EN = [
    "Farvardin", "Ordibehesht", "Khordad", "Tir", "Mordad", "Shahrivar",
    "Mehr", "Aban", "Azar", "Dey", "Bahman", "Esfand",
]
_PERSIAN_CHARS_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")
_CONTROL_ALLOWED = {
    0x200C, 0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
    0x2066, 0x2067, 0x2068, 0x2069, 0x0020,
}

_PDF_RENDER_LOCK = threading.RLock()
_RESHAPER_LOCK = threading.Lock()
_RESHAPER: Any = None


@lru_cache(maxsize=4)
def _resolve_font_path(bold: bool = False) -> str:
    """یافتن بهترین فونت موجود برای رندر فارسی و انگلیسی."""
    candidates = [
        _BOLD_FONT_PATH if bold else _REGULAR_FONT_PATH,
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    raise FileNotFoundError(
        f"Required font not found. Expected Vazirmatn fonts under {_FONTS_DIR}"
    )


@lru_cache(maxsize=64)
def _get_font(bold: bool = False, size: float = 10.0) -> fm.FontProperties:
    prop = fm.FontProperties(fname=_resolve_font_path(bold))
    prop.set_size(size)
    return prop


@lru_cache(maxsize=1)
def _get_font_cmap() -> Optional[Set[int]]:
    if TTFont is None:
        return None
    try:
        font_path = _resolve_font_path(False)
        with TTFont(font_path) as tt:
            cmap = tt.getBestCmap()
            return set(cmap.keys()) if cmap else None
    except Exception as exc:
        logger.debug("Could not load font cmap: %s", exc)
        return None


def _is_persian(text: Any) -> bool:
    return bool(_PERSIAN_CHARS_RE.search(str(text or "")))


def _sanitize_for_font(text: Any, max_len: Optional[int] = None) -> str:
    """حذف کاراکترهای غیرقابل‌رندر (مثل ایموجی‌ها) تا جایگزین □ نشوند."""
    if text is None:
        return ""
    raw = str(text)
    cmap = _get_font_cmap()
    if cmap is not None:
        cleaned = "".join(
            ch for ch in raw if ord(ch) in cmap or ord(ch) in _CONTROL_ALLOWED
        )
    else:
        cleaned = "".join(
            ch for ch in raw if ord(ch) < 0x10000 and (ch.isprintable() or ord(ch) in _CONTROL_ALLOWED)
        )
    normalized = " ".join(cleaned.split())
    if max_len is not None and len(normalized) > max_len:
        normalized = normalized[: max_len - 1].rstrip() + "…"
    return normalized


def _to_persian_digits(text: Any) -> str:
    return "".join(PERSIAN_DIGITS[int(ch)] if ch.isdigit() else ch for ch in str(text))


def _gregorian_to_jalali(gy: int, gm: int, gd: int) -> Tuple[int, int, int]:
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        355666 + (365 * gy)
        + ((gy2 + 3) // 4)
        - ((gy2 + 99) // 100)
        + ((gy2 + 399) // 400)
        + gd
        + g_d_m[gm - 1]
    )
    jy = -1595 + (33 * (days // 12053))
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


def _format_jalali(dt: datetime, lang: str = "fa", with_time: bool = False) -> str:
    jy, jm, jd = _gregorian_to_jalali(dt.year, dt.month, dt.day)
    show_time = with_time and (dt.hour != 0 or dt.minute != 0 or dt.second != 0)
    if lang == "fa":
        d_str = _to_persian_digits(f"{jd} {PERSIAN_MONTHS_FA[jm - 1]} {jy}")
        if show_time:
            t_str = _to_persian_digits(dt.strftime("%H:%M"))
            return f"\u202b{d_str} • {t_str}\u202c"
        return d_str
    d_str = f"{jd} {PERSIAN_MONTHS_EN[jm - 1]} {jy}"
    if show_time:
        return f"{d_str} • {dt.strftime('%H:%M')}"
    return d_str


def _format_jalali_month_year(dt: datetime, lang: str = "fa") -> str:
    jy, jm, _ = _gregorian_to_jalali(dt.year, dt.month, dt.day)
    if lang == "fa":
        return _to_persian_digits(f"{PERSIAN_MONTHS_FA[jm - 1]} {jy}")
    return f"{PERSIAN_MONTHS_EN[jm - 1]} {jy}"


def _format_amount(amount: int, lang: str) -> str:
    s = f"{amount:,}"
    return _to_persian_digits(s) if lang == "fa" else s


def _shape_fallback(text: str, rtl: bool = True) -> str:
    global _RESHAPER
    if not text or arabic_reshaper is None or get_display is None:
        return text
    with _RESHAPER_LOCK:
        if _RESHAPER is None:
            _RESHAPER = arabic_reshaper.ArabicReshaper(configuration={
                "delete_harakat": True,
                "support_ligatures": True,
                "language": "Persian",
            })
        safe_text = text.replace("\u200c", "\u200a")
        reshaped = _RESHAPER.reshape(safe_text)
    return get_display(reshaped, base_dir="R" if rtl else "L")


def _render_text(text: Any, rtl: Optional[bool] = None, max_len: Optional[int] = None) -> str:
    s = _sanitize_for_font(text, max_len=max_len)
    if not s:
        return ""
    effective_rtl = _is_persian(s) if rtl is None else rtl
    if HAS_RAQM:
        if effective_rtl and not (s.startswith("\u202b") or s.startswith("\u2067")):
            # If text mixes Persian and Latin/symbols (e.g. "ربات Velora"), enforce RTL base direction
            if re.search(r"[A-Za-z@#]", s):
                return f"\u202b{s}\u202c"
        return s
    return _shape_fallback(s, rtl=effective_rtl)


@contextmanager
def _fixed_pdf_subset_kerning():
    """
    رفع باگ کرنینگ متون فارسی/نیم‌فاصله در Matplotlib backend_pdf هنگام تغییر subset فونت.
    همیشه زیر قفل _PDF_RENDER_LOCK اجرا می‌شود تا ترد-سیف باشد.
    """
    orig_draw_text = RendererPdf.draw_text
    if getattr(orig_draw_text, "_velora_patched", False):
        yield
        return

    Op = mpl.backends.backend_pdf.Op

    def patched_draw_text(self, gc, x, y, s, prop, angle, ismath=False, mtext=None):
        if ismath or mpl.rcParams["pdf.use14corefonts"]:
            return orig_draw_text(self, gc, x, y, s, prop, angle, ismath=ismath, mtext=mtext)

        self.check_gc(gc, gc._rgb)
        fontsize = prop.get_size_in_points()
        features = mtext.get_fontfeatures() if mtext is not None else None
        language = mtext.get_language() if mtext is not None else None

        font = self._get_font_ttf(prop)
        fonttype = mpl.rcParams["pdf.fonttype"]

        def output_singlebyte_chunk(kerns_or_chars):
            if not kerns_or_chars:
                return
            self.file.output(
                [
                    (-1000 * next(group) / fontsize) if tp == float
                    else self._encode_glyphs(group, fonttype)
                    for tp, group in itertools.groupby(kerns_or_chars, type)
                ],
                Op.showkern,
            )
            kerns_or_chars.clear()

        self.file.output(Op.gsave)
        a = math.radians(angle)
        self.file.output(
            math.cos(a), math.sin(a), -math.sin(a), math.cos(a), x, y, Op.concat_matrix
        )
        singlebyte_chunk: List[Any] = []
        prev_font = None
        prev_start_x = 0.0
        self.file.output(Op.begin_text)
        for item in _text_helpers.layout(s, font, features=features, language=language):
            subset, charcode = self.file._character_tracker.track_glyph(
                item.ft_object, item.char, item.glyph_index
            )
            switched = (item.ft_object, subset) != prev_font
            if switched:
                output_singlebyte_chunk(singlebyte_chunk)
                font_path = FontPath(item.ft_object.fname, item.ft_object.face_index)
                ft_name = self.file.fontName(font_path, subset)
                self.file.output(ft_name, fontsize, Op.selectfont)
                self._setup_textpos(item.x, 0, 0, prev_start_x, 0, 0)
                prev_font = (item.ft_object, subset)
                prev_start_x = item.x
            if item.y:
                output_singlebyte_chunk(singlebyte_chunk)
                self.file.output(item.y, Op.textrise)
            if not switched and item.prev_kern:
                singlebyte_chunk.append(item.prev_kern)
            singlebyte_chunk.append(charcode)
            if item.y:
                output_singlebyte_chunk(singlebyte_chunk)
                self.file.output(0, Op.textrise)
        output_singlebyte_chunk(singlebyte_chunk)
        self.file.output(Op.end_text)
        self.file.output(Op.grestore)

        if gc.get_url() is not None:
            font.set_text(s, features=features, language=language)
            width, height = font.get_width_height()
            self.file._annotations[-1][1].append(
                _get_link_annotation(gc, x, y, width / 64, height / 64, angle)
            )

    patched_draw_text._velora_patched = True  # type: ignore[attr-defined]
    RendererPdf.draw_text = patched_draw_text
    try:
        yield
    finally:
        RendererPdf.draw_text = orig_draw_text


def _make_qr_array(data: str) -> np.ndarray:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0B132B", back_color="#FFFFFF").convert("RGB")
    return np.asarray(img)


def _draw_rounded_box(
    ax, x: float, y: float, w: float, h: float,
    radius: float = 0.08, facecolor: str = "#FFFFFF", edgecolor: str = "none",
    linewidth: float = 0.8, zorder: int = 2, alpha: float = 1.0,
) -> FancyBboxPatch:
    patch = FancyBboxPatch(
        (x, y), w, h,
        boxstyle=f"round,pad=0,rounding_size={radius}",
        facecolor=facecolor,
        edgecolor=edgecolor,
        linewidth=linewidth,
        alpha=alpha,
        zorder=zorder,
    )
    ax.add_patch(patch)
    return patch


def _draw_card(
    ax, x: float, y: float, w: float, h: float,
    radius: float = 0.09, facecolor: str = "#FFFFFF", edgecolor: str = "#E2E8F0",
    linewidth: float = 0.8, zorder: int = 2,
) -> FancyBboxPatch:
    _draw_rounded_box(
        ax, x + 0.012, y - 0.018, w, h,
        radius=radius, facecolor="#0F172A", edgecolor="none",
        alpha=0.05, zorder=zorder - 1,
    )
    return _draw_rounded_box(
        ax, x, y, w, h,
        radius=radius, facecolor=facecolor, edgecolor=edgecolor,
        linewidth=linewidth, zorder=zorder,
    )


def _draw_gradient_banner(ax, x0: float, y0: float, x1: float, y1: float) -> None:
    w_px, h_px = 400, 120
    xv = np.linspace(0.0, 1.0, w_px)[None, :]
    yv = np.linspace(0.0, 1.0, h_px)[:, None]

    c1 = np.array([8, 16, 35], dtype=float) / 255.0
    c2 = np.array([20, 40, 80], dtype=float) / 255.0
    mix = 0.55 * xv + 0.45 * (1.0 - yv)
    rgb = c1[None, None, :] * (1.0 - mix[..., None]) + c2[None, None, :] * mix[..., None]

    glow = np.exp(-(((xv - 0.85) / 0.35) ** 2 + ((yv - 0.78) / 0.45) ** 2))
    rgb = np.clip(rgb + glow[..., None] * np.array([0.04, 0.12, 0.22]), 0.0, 1.0)

    ax.imshow(
        rgb, extent=[x0, x1, y0, y1], origin="lower",
        aspect="auto", interpolation="bicubic", zorder=1,
    )

    for i in range(4):
        offset = i * 0.22
        ax.plot(
            [x1 - 2.6 + offset, x1 - 0.6 + offset], [y0, y1],
            color="#38BDF8", alpha=0.05, linewidth=1.2, zorder=2,
        )

    bar_h = 0.045
    bx = np.linspace(0.0, 1.0, 300)[None, :]
    sky = np.array([14, 165, 233], dtype=float) / 255.0
    em = np.array([16, 185, 129], dtype=float) / 255.0
    bar_rgb = sky[None, None, :] * (1.0 - bx[..., None]) + em[None, None, :] * bx[..., None]
    ax.imshow(
        np.repeat(bar_rgb, 4, axis=0),
        extent=[x0, x1, y0, y0 + bar_h], origin="lower",
        aspect="auto", interpolation="bicubic", zorder=4,
    )


def _draw_bot_emblem(ax, cx: float, cy: float, size: float = 0.66) -> None:
    _draw_rounded_box(
        ax, cx - size / 2, cy - size / 2, size, size, radius=0.12,
        facecolor="#13294B", edgecolor="#38BDF8", linewidth=1.1, zorder=5,
    )
    s = size * 0.30
    shield = Polygon([
        (cx, cy + s * 1.05),
        (cx + s * 0.88, cy + s * 0.65),
        (cx + s * 0.76, cy - s * 0.32),
        (cx, cy - s * 1.02),
        (cx - s * 0.76, cy - s * 0.32),
        (cx - s * 0.88, cy + s * 0.65),
    ], closed=True, facecolor="#0EA5E9", edgecolor="#BAE6FD", linewidth=0.9, alpha=0.92, zorder=6)
    ax.add_patch(shield)
    ax.plot(
        [cx - s * 0.34, cx - s * 0.05, cx + s * 0.40],
        [cy - s * 0.05, cy - s * 0.34, cy + s * 0.30],
        color="#FFFFFF", linewidth=2.2, solid_capstyle="round", solid_joinstyle="round", zorder=7,
    )


def _draw_arrow_badge(ax, cx: float, cy: float, direction: str, radius: float = 0.105) -> None:
    if direction == "in":
        bg, fg = "#10B981", "#FFFFFF"
        pts = [
            (cx, cy + radius * 0.48),
            (cx - radius * 0.42, cy - radius * 0.06),
            (cx - radius * 0.16, cy - radius * 0.06),
            (cx - radius * 0.16, cy - radius * 0.48),
            (cx + radius * 0.16, cy - radius * 0.48),
            (cx + radius * 0.16, cy - radius * 0.06),
            (cx + radius * 0.42, cy - radius * 0.06),
        ]
    elif direction == "out":
        bg, fg = "#EF4444", "#FFFFFF"
        pts = [
            (cx, cy - radius * 0.48),
            (cx + radius * 0.42, cy + radius * 0.06),
            (cx + radius * 0.16, cy + radius * 0.06),
            (cx + radius * 0.16, cy + radius * 0.48),
            (cx - radius * 0.16, cy + radius * 0.48),
            (cx - radius * 0.16, cy + radius * 0.06),
            (cx - radius * 0.42, cy + radius * 0.06),
        ]
    else:
        bg, fg = "#3B82F6", "#FFFFFF"
        pts = None

    ax.add_patch(Circle((cx, cy), radius=radius, facecolor=bg, edgecolor="none", zorder=5))
    if pts:
        ax.add_patch(Polygon(pts, closed=True, facecolor=fg, edgecolor="none", zorder=6))
    else:
        for dy, w_bar in [(0.036, 0.10), (0.0, 0.075), (-0.036, 0.10)]:
            ax.plot(
                [cx - w_bar / 2, cx + w_bar / 2], [cy + dy, cy + dy],
                color=fg, linewidth=1.6, solid_capstyle="round", zorder=6,
            )


def _fit_font_size(text: str, base_size: float, threshold: int, min_size: float) -> float:
    extra = max(0, len(text) - threshold)
    return max(min_size, base_size - extra * 0.45)


def _render_first_page_header(
    ax, page_w: float, mx: float, is_fa: bool,
    bot_name: str, handle_str: Optional[str], bot_url: Optional[str],
    qr_arr: Optional[np.ndarray], doc_ref: str, issued_dt: datetime,
) -> None:
    hdr_y0, hdr_y1 = 9.88, 11.69
    _draw_gradient_banner(ax, 0.0, hdr_y0, page_w, hdr_y1)

    name_size = _fit_font_size(bot_name, 19.0, 16, 13.5)
    title_str = "صورت‌حساب رسمی تراکنش‌ها" if is_fa else "OFFICIAL TRANSACTION STATEMENT"
    emblem_x = 7.45 if is_fa else 0.82
    text_x = 6.95 if is_fa else 1.32
    text_ha = "right" if is_fa else "left"

    _draw_bot_emblem(ax, emblem_x, 10.82, size=0.68)
    ax.text(
        text_x, 11.10, _render_text(bot_name, max_len=28),
        fontproperties=_get_font(True, name_size),
        color="#FFFFFF", ha=text_ha, va="center", zorder=6, url=bot_url,
    )
    ax.text(
        text_x, 10.74, _render_text(title_str, rtl=is_fa),
        fontproperties=_get_font(True, 12.0 if is_fa else 11.0),
        color="#38BDF8", ha=text_ha, va="center", zorder=6,
    )

    if handle_str:
        pill_w = max(1.68, min(2.40, 0.36 + len(handle_str) * 0.088))
        pill_h = 0.27
        pill_x = (text_x - pill_w) if is_fa else text_x
        pill_y = 10.22
        _draw_rounded_box(
            ax, pill_x, pill_y, pill_w, pill_h, radius=0.06,
            facecolor="#0D2345", edgecolor="#38BDF8", linewidth=0.75, zorder=5,
        )
        ax.text(
            pill_x + pill_w / 2, pill_y + pill_h / 2 - 0.005,
            handle_str, fontproperties=_get_font(True, 9.0),
            color="#E0F2FE", ha="center", va="center", zorder=6, url=bot_url,
        )

    qr_sz = 0.96
    qr_x = mx if is_fa else (page_w - mx - qr_sz)
    qr_y = 10.44
    if qr_arr is not None:
        _draw_rounded_box(
            ax, qr_x, qr_y, qr_sz, qr_sz, radius=0.08,
            facecolor="#FFFFFF", edgecolor="#38BDF8", linewidth=0.9, zorder=5,
        )
        ax.imshow(
            qr_arr,
            extent=[qr_x + 0.04, qr_x + qr_sz - 0.04, qr_y + 0.04, qr_y + qr_sz - 0.04],
            interpolation="nearest", zorder=6,
        )
        qr_caption = "اسکن جهت ورود به ربات" if is_fa else "Scan to open Telegram bot"
        ax.text(
            qr_x + qr_sz / 2, qr_y - 0.15,
            _render_text(qr_caption, rtl=is_fa),
            fontproperties=_get_font(False, 7.2),
            color="#94A3B8", ha="center", va="center", zorder=6, url=bot_url,
        )

    meta_w = 2.54 if is_fa else 2.62
    if qr_arr is not None:
        meta_x = (qr_x + qr_sz + 0.18) if is_fa else (qr_x - 0.18 - meta_w)
    else:
        meta_x = mx if is_fa else (page_w - mx - meta_w)

    _draw_rounded_box(
        ax, meta_x, 10.25, meta_w, 1.15, radius=0.08,
        facecolor="#0B1936", edgecolor="#1E3A5F", linewidth=0.7, alpha=0.85, zorder=5,
    )

    if is_fa:
        meta_rows = [
            ("شماره سند:", doc_ref, "#FFFFFF", False),
            ("تاریخ صدور:", _format_jalali(issued_dt, "fa"), "#E2E8F0", True),
            ("ساعت صدور:", _to_persian_digits(issued_dt.strftime("%H:%M")) + " (تهران)", "#CBD5E1", True),
            ("وضعیت گزارش:", "تأییدشده و معتبر", "#34D399", True),
        ]
    else:
        meta_rows = [
            ("Document Ref:", doc_ref, "#FFFFFF", False),
            ("Issued Date:", _format_jalali(issued_dt, "en"), "#E2E8F0", False),
            ("Issued Time:", issued_dt.strftime("%H:%M") + " (IRST)", "#CBD5E1", False),
            ("Status:", "Verified Statement", "#34D399", False),
        ]

    for r_i, (lbl, val, val_c, val_rtl) in enumerate(meta_rows):
        ry = 11.18 - r_i * 0.24
        lbl_x = (meta_x + meta_w - 0.14) if is_fa else (meta_x + 0.14)
        val_x = (meta_x + 0.14) if is_fa else (meta_x + meta_w - 0.14)
        ax.text(
            lbl_x, ry, _render_text(lbl, rtl=is_fa),
            fontproperties=_get_font(False, 7.9),
            color="#94A3B8", ha="right" if is_fa else "left", va="center", zorder=6,
        )
        ax.text(
            val_x, ry, _render_text(val, rtl=val_rtl),
            fontproperties=_get_font(r_i in (0, 3), 8.1),
            color=val_c, ha="left" if is_fa else "right", va="center", zorder=6,
        )


def _render_continuation_header(
    ax, page_w: float, mx: float, is_fa: bool,
    bot_name: str, handle_str: Optional[str], bot_url: Optional[str],
    doc_ref: str, user_name: str, user_id: int,
) -> None:
    _draw_gradient_banner(ax, 0.0, 10.68, page_w, 11.69)
    _draw_bot_emblem(ax, 7.54 if is_fa else 0.73, 11.18, size=0.46)

    title_x = 7.18 if is_fa else 1.09
    side_x = mx if is_fa else (page_w - mx)
    title_ha = "right" if is_fa else "left"
    side_ha = "left" if is_fa else "right"

    sub_txt = "ادامه صورت‌حساب رسمی تراکنش‌ها" if is_fa else "Official Transaction Statement (Continued)"
    ref_line = f"{handle_str} • {doc_ref}" if handle_str else doc_ref
    holder_line = f"کاربر: {user_name} ({user_id})" if is_fa else f"Holder: {user_name} ({user_id})"

    ax.text(
        title_x, 11.27, _render_text(bot_name, max_len=28),
        fontproperties=_get_font(True, 13.0),
        color="#FFFFFF", ha=title_ha, va="center", zorder=6, url=bot_url,
    )
    ax.text(
        title_x, 11.00, _render_text(sub_txt, rtl=is_fa),
        fontproperties=_get_font(False, 9.5),
        color="#38BDF8", ha=title_ha, va="center", zorder=6,
    )
    ax.text(
        side_x, 11.26, ref_line,
        fontproperties=_get_font(True, 8.5),
        color="#E0F2FE", ha=side_ha, va="center", zorder=6, url=bot_url,
    )
    ax.text(
        side_x, 10.99, _render_text(holder_line, rtl=is_fa, max_len=36),
        fontproperties=_get_font(False, 8.3),
        color="#94A3B8", ha=side_ha, va="center", zorder=6,
    )


def _render_account_info_bar(
    ax, mx: float, cw: float, is_fa: bool,
    user_name: str, user_id: int, period_str: str, total_count: int,
) -> None:
    info_y, info_h = 8.95, 0.70
    _draw_card(
        ax, mx, info_y, cw, info_h, radius=0.09,
        facecolor="#F8FAFC", edgecolor="#CBD5E1", linewidth=0.75, zorder=2,
    )
    if is_fa:
        cells = [
            ("تعداد تراکنش‌ها", _to_persian_digits(f"{total_count} تراکنش"), True, "#1D4ED8"),
            ("بازه زمانی گزارش", period_str, True, "#0F172A"),
            ("آیدی عددی تلگرام", str(user_id), False, "#0F172A"),
            ("نام صاحب حساب", user_name, None, "#0F172A"),
        ]
    else:
        cells = [
            ("Account Holder", user_name, None, "#0F172A"),
            ("Telegram ID", str(user_id), False, "#0F172A"),
            ("Statement Period", period_str, False, "#0F172A"),
            ("Total Records", f"{total_count} transaction" if total_count == 1 else f"{total_count} transactions", False, "#1D4ED8"),
        ]

    cell_w = cw / 4.0
    for c_i, (lbl, val, val_rtl, val_col) in enumerate(cells):
        cx_left = mx + c_i * cell_w
        cx_mid = cx_left + cell_w / 2
        if c_i > 0:
            ax.plot(
                [cx_left, cx_left], [info_y + 0.12, info_y + info_h - 0.12],
                color="#E2E8F0", linewidth=0.8, zorder=3,
            )
        ax.text(
            cx_mid, info_y + 0.48, _render_text(lbl, rtl=is_fa),
            fontproperties=_get_font(False, 7.8),
            color="#64748B", ha="center", va="center", zorder=4,
        )
        val_clean = _render_text(val, rtl=val_rtl, max_len=24)
        val_size = _fit_font_size(val_clean, 10.0, 18, 7.8)
        ax.text(
            cx_mid, info_y + 0.22, val_clean,
            fontproperties=_get_font(True, val_size),
            color=val_col, ha="center", va="center", zorder=4,
        )


def _render_kpi_cards(
    ax, mx: float, cw: float, is_fa: bool,
    total_in: int, total_out: int, in_count: int, out_count: int,
    purchase_cnt: int, extend_cnt: int, charge_cnt: int,
) -> None:
    kpi_y, kpi_h = 7.64, 1.10
    gap = 0.18
    card_w = (cw - 2 * gap) / 3.0

    net_flow = total_in - total_out
    net_sign = "+" if net_flow >= 0 else "-"
    net_col = "#1D4ED8" if net_flow >= 0 else "#B45309"

    in_val_fa = _format_amount(total_in, "fa") if total_in == 0 else f"+ {_format_amount(total_in, 'fa')}"
    out_val_fa = _format_amount(total_out, "fa") if total_out == 0 else f"- {_format_amount(total_out, 'fa')}"
    in_val_en = _format_amount(total_in, "en") if total_in == 0 else f"+ {_format_amount(total_in, 'en')}"
    out_val_en = _format_amount(total_out, "en") if total_out == 0 else f"- {_format_amount(total_out, 'en')}"

    if is_fa:
        cards = [
            {
                "title": "خالص گردش و ترکیب",
                "value": f"\u2066{net_sign} {_format_amount(abs(net_flow), 'fa')}\u2069",
                "unit": "تومان",
                "sub": f"{_to_persian_digits(purchase_cnt)} خرید • {_to_persian_digits(extend_cnt)} تمدید • {_to_persian_digits(charge_cnt)} شارژ",
                "bg": "#EFF6FF", "bd": "#BFDBFE", "stripe": "#3B82F6",
                "tc": "#1E40AF", "vc": net_col, "dir": "net",
            },
            {
                "title": "مجموع برداشت‌ها",
                "value": f"\u2066{out_val_fa}\u2069",
                "unit": "تومان",
                "sub": f"{_to_persian_digits(out_count)} تراکنش خرید و تمدید",
                "bg": "#FEF2F2", "bd": "#FECACA", "stripe": "#EF4444",
                "tc": "#991B1B", "vc": "#B91C1C", "dir": "out",
            },
            {
                "title": "مجموع واریزها",
                "value": f"\u2066{in_val_fa}\u2069",
                "unit": "تومان",
                "sub": f"{_to_persian_digits(in_count)} تراکنش واریز موفق",
                "bg": "#ECFDF5", "bd": "#A7F3D0", "stripe": "#10B981",
                "tc": "#065F46", "vc": "#047857", "dir": "in",
            },
        ]
    else:
        cards = [
            {
                "title": "Total Deposits (In)",
                "value": in_val_en,
                "unit": "Toman",
                "sub": f"{in_count} successful top-up" if in_count == 1 else f"{in_count} successful top-ups",
                "bg": "#ECFDF5", "bd": "#A7F3D0", "stripe": "#10B981",
                "tc": "#065F46", "vc": "#047857", "dir": "in",
            },
            {
                "title": "Total Spending (Out)",
                "value": out_val_en,
                "unit": "Toman",
                "sub": f"{out_count} purchase & renewal" if out_count == 1 else f"{out_count} purchases & renewals",
                "bg": "#FEF2F2", "bd": "#FECACA", "stripe": "#EF4444",
                "tc": "#991B1B", "vc": "#B91C1C", "dir": "out",
            },
            {
                "title": "Net Flow & Breakdown",
                "value": f"{net_sign} {_format_amount(abs(net_flow), 'en')}",
                "unit": "Toman",
                "sub": f"{purchase_cnt} Buy • {extend_cnt} Extend • {charge_cnt} Top-up",
                "bg": "#EFF6FF", "bd": "#BFDBFE", "stripe": "#3B82F6",
                "tc": "#1E40AF", "vc": net_col, "dir": "net",
            },
        ]

    for k_i, cd in enumerate(cards):
        kx = mx + k_i * (card_w + gap)
        _draw_card(
            ax, kx, kpi_y, card_w, kpi_h, radius=0.09,
            facecolor=cd["bg"], edgecolor=cd["bd"], linewidth=0.9, zorder=2,
        )
        _draw_rounded_box(
            ax, kx + 0.14, kpi_y + kpi_h - 0.05, card_w - 0.28, 0.045,
            radius=0.02, facecolor=cd["stripe"], edgecolor="none", zorder=4,
        )

        badge_x = (kx + card_w - 0.25) if is_fa else (kx + 0.25)
        title_x = (kx + card_w - 0.42) if is_fa else (kx + 0.42)
        val_x = (kx + card_w - 0.18) if is_fa else (kx + 0.18)
        unit_x = (kx + 0.16) if is_fa else (kx + card_w - 0.16)
        main_ha = "right" if is_fa else "left"
        unit_ha = "left" if is_fa else "right"

        _draw_arrow_badge(ax, badge_x, kpi_y + 0.83, cd["dir"], radius=0.105)
        ax.text(
            title_x, kpi_y + 0.83, _render_text(cd["title"], rtl=is_fa),
            fontproperties=_get_font(True, 8.6),
            color=cd["tc"], ha=main_ha, va="center", zorder=5,
        )

        val_text = _render_text(cd["value"], rtl=False)
        val_size = _fit_font_size(val_text, 14.5, 13, 10.5)
        ax.text(
            val_x, kpi_y + 0.45, val_text,
            fontproperties=_get_font(True, val_size),
            color=cd["vc"], ha=main_ha, va="center", zorder=5,
        )
        ax.text(
            unit_x, kpi_y + 0.44, _render_text(cd["unit"], rtl=is_fa),
            fontproperties=_get_font(False, 8.4 if is_fa else 8.2),
            color=cd["tc"], ha=unit_ha, va="center", zorder=5,
        )
        ax.text(
            val_x, kpi_y + 0.17, _render_text(cd["sub"], rtl=is_fa),
            fontproperties=_get_font(False, 7.6),
            color="#475569", ha=main_ha, va="center", zorder=5,
        )


def _render_ledger_table(
    ax, mx: float, cw: float, sec_y: float, table_top: float, is_fa: bool,
    page_items: List[Tuple[int, Dict[str, Any]]], is_last: bool,
    total_count: int, total_in: int, total_out: int, lang: str,
    en_label_fn: Optional[Callable[[str], str]] = None,
) -> None:
    if is_fa:
        _draw_rounded_box(
            ax, mx + cw - 0.07, sec_y - 0.08, 0.06, 0.21,
            radius=0.02, facecolor="#0F172A", edgecolor="none", zorder=4,
        )
        ax.text(
            mx + cw - 0.15, sec_y + 0.02,
            _render_text("ریز تراکنش‌های ثبت‌شده", rtl=True),
            fontproperties=_get_font(True, 11.5),
            color="#0F172A", ha="right", va="center", zorder=4,
        )
        ax.text(
            mx, sec_y + 0.02,
            _render_text("ترتیب نمایش: جدیدترین به قدیمی‌ترین", rtl=True),
            fontproperties=_get_font(False, 8.0),
            color="#64748B", ha="left", va="center", zorder=4,
        )
    else:
        _draw_rounded_box(
            ax, mx, sec_y - 0.08, 0.06, 0.21,
            radius=0.02, facecolor="#0F172A", edgecolor="none", zorder=4,
        )
        ax.text(
            mx + 0.14, sec_y + 0.02, "Transaction Ledger",
            fontproperties=_get_font(True, 11.5),
            color="#0F172A", ha="left", va="center", zorder=4,
        )
        ax.text(
            mx + cw, sec_y + 0.02, "Sorted: Newest to Oldest",
            fontproperties=_get_font(False, 8.0),
            color="#64748B", ha="right", va="center", zorder=4,
        )

    row_h = 0.405
    hdr_h = 0.40
    totals_h = 0.46 if is_last else 0.0
    n_rows = len(page_items)
    table_h = hdr_h + n_rows * row_h + totals_h
    table_bottom = table_top - table_h

    _draw_card(
        ax, mx, table_bottom, cw, table_h, radius=0.08,
        facecolor="#FFFFFF", edgecolor="#CBD5E1", linewidth=0.85, zorder=2,
    )

    th_y = table_top - hdr_h
    _draw_rounded_box(
        ax, mx, th_y, cw, hdr_h, radius=0.08,
        facecolor="#0F172A", edgecolor="none", zorder=3,
    )
    ax.add_patch(Rectangle((mx, th_y), cw, 0.10, facecolor="#0F172A", edgecolor="none", zorder=3))

    if is_fa:
        cols = [
            ("مبلغ (تومان)", 1.90, "left"),
            ("تاریخ و ساعت ثبت", 2.12, "center"),
            ("شناسه سفارش", 1.15, "center"),
            ("نوع تراکنش", 1.65, "center"),
            ("ردیف", 0.55, "center"),
        ]
    else:
        cols = [
            ("#", 0.55, "center"),
            ("Type", 1.65, "center"),
            ("Order ID", 1.15, "center"),
            ("Date & Time", 2.12, "center"),
            ("Amount (Toman)", 1.90, "right"),
        ]

    col_bounds: List[Tuple[float, float]] = []
    cur_x = mx
    for title, w_c, align in cols:
        col_bounds.append((cur_x, cur_x + w_c))
        if align == "center":
            tx, ha = cur_x + w_c / 2, "center"
        elif align == "left":
            tx, ha = cur_x + 0.20, "left"
        else:
            tx, ha = cur_x + w_c - 0.20, "right"
        ax.text(
            tx, th_y + hdr_h / 2 - 0.005,
            _render_text(title, rtl=is_fa),
            fontproperties=_get_font(True, 8.6),
            color="#F8FAFC", ha=ha, va="center", zorder=4,
        )
        cur_x += w_c

    default_en_map = {
        "خرید کانفیگ": "Config Purchase",
        "تمدید سرویس": "Service Renewal",
        "شارژ حساب": "Balance Top-up",
        "پرداخت مابقی خرید": "Shortage Payment",
        "پرداخت مابقی تمدید": "Shortage Renewal",
        "هدیه شارژ": "Top-up Bonus",
        "کش‌بک وفاداری": "Loyalty Cashback",
    }

    for r_idx, (seq_no, item) in enumerate(page_items):
        ry = th_y - (r_idx + 1) * row_h
        row_bg = "#FFFFFF" if r_idx % 2 == 0 else "#F8FAFC"
        ax.add_patch(Rectangle(
            (mx + 0.01, ry), cw - 0.02, row_h,
            facecolor=row_bg, edgecolor="none", zorder=2,
        ))
        if r_idx < n_rows - 1 or is_last:
            ax.plot(
                [mx + 0.01, mx + cw - 0.01], [ry, ry],
                color="#E2E8F0", linewidth=0.6, zorder=3,
            )

        direction = item.get("direction", "out")
        amount = int(item.get("amount", 0) or 0)
        fa_label = item.get("type_label", "تراکنش")
        if is_fa:
            label_str = fa_label
        else:
            mapped = default_en_map.get(fa_label)
            if mapped:
                label_str = mapped
            elif en_label_fn:
                label_str = en_label_fn(fa_label)
            else:
                label_str = fa_label

        if direction == "in":
            p_bg, p_bd, p_fg, bar_c = "#DCFCE7", "#86EFAC", "#166534", "#10B981"
        elif "تمدید" in fa_label:
            p_bg, p_bd, p_fg, bar_c = "#FEF3C7", "#FCD34D", "#92400E", "#F59E0B"
        else:
            p_bg, p_bd, p_fg, bar_c = "#DBEAFE", "#93C5FD", "#1E40AF", "#3B82F6"

        bar_x = (mx + cw - 0.05) if is_fa else (mx + 0.02)
        _draw_rounded_box(
            ax, bar_x, ry + 0.08, 0.032, row_h - 0.16,
            radius=0.015, facecolor=bar_c, edgecolor="none", alpha=0.85, zorder=4,
        )

        oid = item.get("order_id")
        oid_str = f"#{oid}" if oid not in (None, "—", "") else "—"
        if len(oid_str) > 12:
            oid_str = oid_str[:11] + "…"
        dt = item.get("date")
        date_str = _format_jalali(dt, lang=lang, with_time=True) if dt else "—"
        seq_str = _to_persian_digits(f"{seq_no:02d}") if is_fa else f"{seq_no:02d}"

        if amount == 0:
            amt_txt = "۰ (رایگان)" if is_fa else "0 (Free)"
            amt_col = "#64748B"
            amt_rtl = is_fa
        elif direction == "in":
            amt_txt = f"+ {_format_amount(amount, lang)}"
            amt_col = "#047857"
            amt_rtl = False
        else:
            amt_txt = f"- {_format_amount(amount, lang)}"
            amt_col = "#B91C1C"
            amt_rtl = False

        rcy = ry + row_h / 2
        idx_amt, idx_date, idx_oid, idx_type, idx_seq = (
            (0, 1, 2, 3, 4) if is_fa else (4, 3, 2, 1, 0)
        )

        ax0, ax1 = col_bounds[idx_amt]
        ax.text(
            (ax0 + 0.20) if is_fa else (ax1 - 0.20), rcy,
            _render_text(amt_txt, rtl=amt_rtl),
            fontproperties=_get_font(True, 9.3),
            color=amt_col, ha="left" if is_fa else "right", va="center", zorder=4,
        )

        dx0, dx1 = col_bounds[idx_date]
        ax.text(
            (dx0 + dx1) / 2, rcy, _render_text(date_str, rtl=is_fa),
            fontproperties=_get_font(False, 8.3),
            color="#334155", ha="center", va="center", zorder=4,
        )

        ox0, ox1 = col_bounds[idx_oid]
        ocx = (ox0 + ox1) / 2
        _draw_rounded_box(
            ax, ocx - 0.38, rcy - 0.11, 0.76, 0.22,
            radius=0.05, facecolor="#F1F5F9", edgecolor="#E2E8F0", linewidth=0.6, zorder=3,
        )
        ax.text(
            ocx, rcy - 0.004, oid_str,
            fontproperties=_get_font(True, 8.3),
            color="#334155", ha="center", va="center", zorder=4,
        )

        tx0, tx1 = col_bounds[idx_type]
        tcx = (tx0 + tx1) / 2
        pw, ph = (1.24 if is_fa else 1.30), 0.24
        _draw_rounded_box(
            ax, tcx - pw / 2, rcy - ph / 2, pw, ph,
            radius=0.07, facecolor=p_bg, edgecolor=p_bd, linewidth=0.65, zorder=3,
        )
        dot_x = (tcx + pw / 2 - 0.13) if is_fa else (tcx - pw / 2 + 0.13)
        lbl_x = (tcx - 0.06) if is_fa else (tcx + 0.06)
        ax.add_patch(Circle((dot_x, rcy), radius=0.032, facecolor=bar_c, zorder=4))
        ax.text(
            lbl_x, rcy - 0.004, _render_text(label_str, rtl=is_fa, max_len=20),
            fontproperties=_get_font(True, 8.1 if is_fa else 8.0),
            color=p_fg, ha="center", va="center", zorder=4,
        )

        nx0, nx1 = col_bounds[idx_seq]
        ax.text(
            (nx0 + nx1) / 2, rcy, seq_str,
            fontproperties=_get_font(False, 8.4),
            color="#64748B", ha="center", va="center", zorder=4,
        )

    if is_last:
        _render_totals_bar(ax, mx, cw, table_bottom, totals_h, is_fa, total_count, total_in, total_out)


def _render_totals_bar(
    ax, mx: float, cw: float, tot_y: float, totals_h: float, is_fa: bool,
    total_count: int, total_in: int, total_out: int,
) -> None:
    _draw_rounded_box(
        ax, mx, tot_y, cw, totals_h, radius=0.08,
        facecolor="#F1F5F9", edgecolor="none", zorder=3,
    )
    ax.add_patch(Rectangle(
        (mx + 0.01, tot_y + totals_h - 0.10), cw - 0.02, 0.10,
        facecolor="#F1F5F9", edgecolor="none", zorder=3,
    ))
    ax.plot(
        [mx + 0.01, mx + cw - 0.01], [tot_y + totals_h, tot_y + totals_h],
        color="#CBD5E1", linewidth=0.8, zorder=4,
    )
    tcy = tot_y + totals_h / 2
    if is_fa:
        ax.text(
            mx + cw - 0.20, tcy,
            _render_text(f"جمع کل دوره ({_to_persian_digits(total_count)} تراکنش):", rtl=True),
            fontproperties=_get_font(True, 8.6),
            color="#0F172A", ha="right", va="center", zorder=5,
        )
        in_s = f"\u2067کل واریز: \u2066+{_format_amount(total_in, 'fa')}\u2069 تومان\u2069"
        out_s = f"\u2067کل برداشت: \u2066-{_format_amount(total_out, 'fa')}\u2069 تومان\u2069"
        ax.text(
            mx + 4.40, tcy, _render_text(in_s, rtl=True),
            fontproperties=_get_font(True, 8.5),
            color="#047857", ha="right", va="center", zorder=5,
        )
        ax.text(
            mx + 0.20, tcy, _render_text(out_s, rtl=True),
            fontproperties=_get_font(True, 8.5),
            color="#B91C1C", ha="left", va="center", zorder=5,
        )
    else:
        rec_word = "record" if total_count == 1 else "records"
        in_str = f"In: {_format_amount(total_in, 'en')} T" if total_in == 0 else f"In: +{_format_amount(total_in, 'en')} T"
        out_str = f"Out: {_format_amount(total_out, 'en')} T" if total_out == 0 else f"Out: -{_format_amount(total_out, 'en')} T"
        ax.text(
            mx + 0.20, tcy, f"Period Totals ({total_count} {rec_word}):",
            fontproperties=_get_font(True, 8.6),
            color="#0F172A", ha="left", va="center", zorder=5,
        )
        ax.text(
            mx + cw - 2.35, tcy, in_str,
            fontproperties=_get_font(True, 8.6),
            color="#047857", ha="right", va="center", zorder=5,
        )
        ax.text(
            mx + cw - 0.20, tcy, out_str,
            fontproperties=_get_font(True, 8.6),
            color="#B91C1C", ha="right", va="center", zorder=5,
        )


def _render_page_footer(
    ax, mx: float, cw: float, is_fa: bool,
    bot_name: str, handle_str: Optional[str], bot_url: Optional[str],
    page_num: int, total_pages: int,
) -> None:
    fy = 0.66
    ax.plot([mx, mx + cw], [fy, fy], color="#CBD5E1", linewidth=0.75, zorder=3)
    bot_iso = f"\u2068{bot_name}\u2069"

    if is_fa:
        if handle_str:
            footer_txt = f"\u2067صادر شده به صورت خودکار توسط {bot_iso} (\u2066{handle_str}\u2069) • قابل ارائه به پشتیبانی\u2069"
        else:
            footer_txt = f"\u2067صادر شده به صورت خودکار توسط {bot_iso} • قابل ارائه به پشتیبانی\u2069"
        ax.text(
            mx + cw, fy - 0.22, _render_text(footer_txt, rtl=True),
            fontproperties=_get_font(False, 7.8),
            color="#64748B", ha="right", va="center", zorder=4, url=bot_url,
        )
        pg_str = _to_persian_digits(f"صفحه {page_num} از {total_pages}")
        _draw_rounded_box(
            ax, mx, fy - 0.34, 0.96, 0.24, radius=0.06,
            facecolor="#F1F5F9", edgecolor="#CBD5E1", linewidth=0.6, zorder=3,
        )
        ax.text(
            mx + 0.48, fy - 0.225, _render_text(pg_str, rtl=True),
            fontproperties=_get_font(True, 7.8),
            color="#334155", ha="center", va="center", zorder=4,
        )
    else:
        if handle_str:
            en_footer = f"\u2066Automatically generated by {bot_iso} ({handle_str}) • Valid for support verification\u2069"
        else:
            en_footer = f"\u2066Automatically generated by {bot_iso} • Valid for support verification\u2069"
        ax.text(
            mx, fy - 0.22,
            _render_text(en_footer, rtl=False),
            fontproperties=_get_font(False, 7.8),
            color="#64748B", ha="left", va="center", zorder=4, url=bot_url,
        )
        _draw_rounded_box(
            ax, mx + cw - 0.96, fy - 0.34, 0.96, 0.24, radius=0.06,
            facecolor="#F1F5F9", edgecolor="#CBD5E1", linewidth=0.6, zorder=3,
        )
        ax.text(
            mx + cw - 0.48, fy - 0.225, f"Page {page_num} of {total_pages}",
            fontproperties=_get_font(True, 7.8),
            color="#334155", ha="center", va="center", zorder=4,
        )


def build_transactions_filename(bot_username: Optional[str] = None) -> str:
    """ساخت نام ساده و استاندارد برای فایل PDF خروجی با نام بات."""
    clean = re.sub(r"[^A-Za-z0-9_]", "", (bot_username or "").lstrip("@"))
    if clean:
        return f"transactions_{clean}.pdf"
    return "transactions.pdf"


def generate_transactions_pdf_bytes(
    transactions: List[Dict[str, Any]],
    user_id: int,
    user_name: str,
    lang: str = "fa",
    bot_name: Optional[str] = None,
    bot_username: Optional[str] = None,
    issued_dt: Optional[datetime] = None,
    en_label_fn: Optional[Callable[[str], str]] = None,
) -> bytes:
    """
    تولید بایت‌های فایل PDF رسمی و چندصفحه‌ای صورت‌حساب تراکنش‌ها.
    """
    is_fa = (lang == "fa")
    now_dt = issued_dt or datetime.now()

    clean_username = (bot_username or "").strip().lstrip("@")
    handle_str = f"@{clean_username}" if clean_username else None
    bot_url = f"https://t.me/{clean_username}" if clean_username else None

    safe_bot_name = _sanitize_for_font(bot_name, max_len=28)
    if not safe_bot_name:
        safe_bot_name = clean_username or "VeloraBot"

    safe_user_name = _sanitize_for_font(user_name, max_len=28) or (
        f"کاربر {user_id}" if is_fa else f"User {user_id}"
    )

    doc_ref = f"TXN-{user_id}-{now_dt.strftime('%y%m%d')}"

    total_in = sum(int(t.get("amount", 0) or 0) for t in transactions if t.get("direction") == "in")
    total_out = sum(int(t.get("amount", 0) or 0) for t in transactions if t.get("direction") == "out")
    in_count = sum(1 for t in transactions if t.get("direction") == "in")
    out_count = sum(1 for t in transactions if t.get("direction") == "out")
    purchase_cnt = sum(1 for t in transactions if t.get("type_label") == "خرید کانفیگ")
    extend_cnt = sum(1 for t in transactions if t.get("type_label") == "تمدید سرویس")
    charge_cnt = sum(
        1 for t in transactions
        if t.get("type_label") in ("شارژ حساب", "پرداخت مابقی خرید", "پرداخت مابقی تمدید")
    )

    dates = [t["date"] for t in transactions if t.get("date")]
    if dates:
        m1 = _format_jalali_month_year(min(dates), lang)
        m2 = _format_jalali_month_year(max(dates), lang)
        period_str = m1 if m1 == m2 else (f"{m1} تا {m2}" if is_fa else f"{m1} – {m2}")
    else:
        period_str = "—"

    p1_rows, pn_rows = 13, 21
    indexed = list(enumerate(transactions, 1))
    pages_slices: List[List[Tuple[int, Dict[str, Any]]]] = []
    if not indexed:
        pages_slices.append([])
    else:
        pages_slices.append(indexed[:p1_rows])
        idx = p1_rows
        while idx < len(indexed):
            pages_slices.append(indexed[idx : idx + pn_rows])
            idx += pn_rows
    total_pages = len(pages_slices)

    qr_arr = _make_qr_array(bot_url) if bot_url else None
    wm_raw = f"\u2066{safe_bot_name}\u2069  •  \u2066{handle_str}\u2069" if handle_str else safe_bot_name
    wm_text = _render_text(wm_raw, rtl=False)

    page_w, page_h = 8.27, 11.69
    mx = 0.45
    cw = page_w - 2 * mx

    buf = io.BytesIO()
    pdf_meta = {
        "Title": f"Transaction Statement - {safe_bot_name}",
        "Author": f"{safe_bot_name} ({handle_str})" if handle_str else safe_bot_name,
        "Subject": f"Transactions for user {user_id}",
        "Creator": safe_bot_name,
    }

    with _PDF_RENDER_LOCK, _fixed_pdf_subset_kerning():
        with PdfPages(buf, metadata=pdf_meta) as pdf:
            for p_idx, page_items in enumerate(pages_slices):
                page_num = p_idx + 1
                is_first = (page_num == 1)
                is_last = (page_num == total_pages)

                fig = Figure(figsize=(page_w, page_h), facecolor="#FFFFFF")
                try:
                    ax = fig.add_axes([0.0, 0.0, 1.0, 1.0])
                    ax.set_xlim(0.0, page_w)
                    ax.set_ylim(0.0, page_h)
                    ax.set_aspect("equal")
                    ax.axis("off")

                    ax.text(
                        page_w / 2, 4.3, wm_text,
                        fontproperties=_get_font(True, 32),
                        color="#0F172A", alpha=0.032,
                        ha="center", va="center", rotation=28, zorder=1,
                    )

                    if is_first:
                        _render_first_page_header(
                            ax, page_w, mx, is_fa,
                            safe_bot_name, handle_str, bot_url, qr_arr, doc_ref, now_dt,
                        )
                        _render_account_info_bar(
                            ax, mx, cw, is_fa,
                            safe_user_name, user_id, period_str, len(transactions),
                        )
                        _render_kpi_cards(
                            ax, mx, cw, is_fa,
                            total_in, total_out, in_count, out_count,
                            purchase_cnt, extend_cnt, charge_cnt,
                        )
                        sec_y, table_top = 7.22, 7.06
                    else:
                        _render_continuation_header(
                            ax, page_w, mx, is_fa,
                            safe_bot_name, handle_str, bot_url, doc_ref, safe_user_name, user_id,
                        )
                        sec_y, table_top = 10.30, 10.14

                    _render_ledger_table(
                        ax, mx, cw, sec_y, table_top, is_fa,
                        page_items, is_last, len(transactions), total_in, total_out, lang,
                        en_label_fn=en_label_fn,
                    )
                    _render_page_footer(
                        ax, mx, cw, is_fa,
                        safe_bot_name, handle_str, bot_url, page_num, total_pages,
                    )

                    pdf.savefig(fig, dpi=300)
                finally:
                    fig.clear()

    buf.seek(0)
    return buf.getvalue()
