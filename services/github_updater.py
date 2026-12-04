"""
services/github_updater.py
--------------------------
سرویس پایش کامیت‌های جدید مخزن گیت‌هاب و مدیریت آپدیت خودکار ربات از طریق تلگرام:
- بررسی دوره‌ای آخرین کامیت برنچ main گیت‌هاب (با پشتیبانی ETag جهت جلوگیری از محدودیت نرخ و Atom fallback)
- ارسال اعلان به ادمین از طریق ربات اصلی (نه ربات لاگ) هنگام انتشار کامیت جدید
- آماده‌سازی ایمن قبل از خاموشی ربات و اجرای آپدیت با دسترسی روت از طریق سرویس مستقل systemd
- گزارش نتیجه آپدیت، علت دقیق خطا یا وضعیت ریکاوری نسخه قبلی در تلگرام پس از راه‌اندازی یا شکست
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import sys
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import aiohttp
from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import (
    ADMIN_ID,
    SENAI_PANEL_PASSWORD,
    BOT_TOKEN,
    LOG_BOT_TOKEN,
    GEMINI_API_KEY,
    WG_PANEL_API_KEY,
)
from db_storage import DATA_DIR
from user_manager import get_admin_id_int, get_user
from utils.helpers import safe_html

logger = logging.getLogger(__name__)

GITHUB_OWNER = "navidmn56"
GITHUB_REPO = "VeloraBot"
GITHUB_BRANCH = "main"

REPO_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}"
COMMITS_API_URL = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/commits/{GITHUB_BRANCH}"
COMMITS_ATOM_URL = f"{REPO_URL}/commits/{GITHUB_BRANCH}.atom"
INSTALL_SH_URL = f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/{GITHUB_BRANCH}/install.sh"

TRIGGER_BIN = "/usr/local/sbin/velorabot-trigger-update"
UPDATER_SERVICE = "velorabot-updater.service"
UPDATER_LOG_FILE = "/var/log/velorabot-telegram-update.log"

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_STATE_LOCK = threading.RLock()
_NOTIFY_LOCK = asyncio.Lock()
_LIVE_WATCHER_TASK: Optional[asyncio.Task] = None


def _version_file_path() -> str:
    return os.path.join(BASE_DIR, ".version")


def _state_file_path() -> str:
    return os.path.join(DATA_DIR, "github_update_state.json")


def _pending_file_path() -> str:
    return os.path.join(DATA_DIR, ".update_pending.json")


def _result_file_path() -> str:
    return os.path.join(DATA_DIR, ".update_result.json")


def _read_json_file(path: str) -> Dict[str, Any]:
    try:
        if not os.path.exists(path):
            return {}
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.debug(f"Could not read JSON file {path}: {e}")
        return {}


def _write_json_atomic(path: str, payload: Dict[str, Any]) -> bool:
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)
        with _STATE_LOCK:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(serialized)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        return True
    except Exception as e:
        logger.warning(f"Failed atomic write for {path}: {e}")
        return False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def _remove_file_quiet(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def load_updater_state() -> Dict[str, Any]:
    with _STATE_LOCK:
        return _read_json_file(_state_file_path())


def save_updater_state(state: Dict[str, Any]) -> bool:
    with _STATE_LOCK:
        return _write_json_atomic(_state_file_path(), state)


def _read_git_head_sha(base_dir: str) -> str:
    """خواندن SHA کامیت فعلی از دایرکتوری .git بدون نیاز به اجرای فرآیند خارجی"""
    git_dir = os.path.join(base_dir, ".git")
    head_file = os.path.join(git_dir, "HEAD")
    try:
        if not os.path.exists(head_file):
            return ""
        with open(head_file, "r", encoding="utf-8") as f:
            head_val = f.read().strip()
        if head_val.startswith("ref:"):
            ref_rel = head_val.split(":", 1)[1].strip()
            ref_path = os.path.join(git_dir, ref_rel.replace("/", os.sep))
            if os.path.exists(ref_path):
                with open(ref_path, "r", encoding="utf-8") as rf:
                    sha = rf.read().strip()
                if re.fullmatch(r"[0-9a-fA-F]{7,40}", sha):
                    return sha.lower()
            packed_refs = os.path.join(git_dir, "packed-refs")
            if os.path.exists(packed_refs):
                with open(packed_refs, "r", encoding="utf-8") as pf:
                    for line in pf:
                        line = line.strip()
                        if not line or line.startswith("#") or line.startswith("^"):
                            continue
                        parts = line.split()
                        if len(parts) >= 2 and parts[1] == ref_rel:
                            if re.fullmatch(r"[0-9a-fA-F]{7,40}", parts[0]):
                                return parts[0].lower()
        elif re.fullmatch(r"[0-9a-fA-F]{7,40}", head_val):
            return head_val.lower()
    except Exception as e:
        logger.debug(f"Could not read .git HEAD SHA: {e}")
    return ""


def get_installed_version() -> Tuple[str, str]:
    """
    تشخیص نسخه نصب‌شده فعلی.
    خروجی: (sha_or_version, source) که source یکی از version_file / git / baseline / unknown است.
    """
    ver_file = _version_file_path()
    try:
        if os.path.exists(ver_file):
            with open(ver_file, "r", encoding="utf-8") as f:
                lines = f.read().strip().splitlines()
                val = lines[0].strip() if lines else ""
            if val and val.lower() != "unknown":
                return val.lower(), "version_file"
    except Exception as e:
        logger.debug(f"Failed reading {ver_file}: {e}")

    git_sha = _read_git_head_sha(BASE_DIR)
    if git_sha:
        return git_sha, "git"

    state = load_updater_state()
    baseline = str(state.get("baseline_sha") or "").strip().lower()
    if baseline:
        return baseline, "baseline"

    return "", "unknown"


def _versions_match(installed: str, remote_sha: str) -> bool:
    inst = (installed or "").strip().lower()
    rem = (remote_sha or "").strip().lower()
    if not inst or not rem or inst == "unknown":
        return False
    return rem.startswith(inst) or inst.startswith(rem)


def sanitize_log_text(raw: str, max_len: int = 1200) -> str:
    """پاکسازی توکن‌ها و رمزهای احتمالی از متن لاگ قبل از نمایش در تلگرام"""
    if not raw:
        return ""
    cleaned = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", str(raw))
    cleaned = re.sub(r"\d{6,}:[A-Za-z0-9_-]{20,}", "[BOT_TOKEN_REDACTED]", cleaned)
    for secret in (BOT_TOKEN, LOG_BOT_TOKEN, SENAI_PANEL_PASSWORD, GEMINI_API_KEY, WG_PANEL_API_KEY):
        s_val = str(secret or "").strip()
        if len(s_val) >= 6:
            cleaned = cleaned.replace(s_val, "[REDACTED]")
    cleaned = cleaned.strip()
    if len(cleaned) > max_len:
        cleaned = "...\n" + cleaned[-max_len:]
    return cleaned


def _format_commit_date(iso_str: str) -> str:
    if not iso_str:
        return "نامشخص"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return iso_str


async def _fetch_commit_from_atom(session: aiohttp.ClientSession) -> Optional[Dict[str, Any]]:
    """پشتیبان دریافت آخرین کامیت از فید Atom گیت‌هاب بدون مصرف سقف GitHub API"""
    headers = {
        "User-Agent": "VeloraBot-Updater/1.0",
        "Accept": "application/atom+xml, application/xml, text/xml",
    }
    async with session.get(COMMITS_ATOM_URL, headers=headers) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Atom feed HTTP {resp.status}")
        xml_text = await resp.text()

    root = ET.fromstring(xml_text)
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    entry = root.find("atom:entry", ns)
    if entry is None:
        return None

    id_text = (entry.findtext("atom:id", "", ns) or "").strip()
    sha_match = re.search(r"([0-9a-fA-F]{40})$", id_text)
    sha = sha_match.group(1).lower() if sha_match else ""
    if not sha:
        link_el = entry.find("atom:link", ns)
        href = link_el.attrib.get("href", "") if link_el is not None else ""
        m2 = re.search(r"/commit/([0-9a-fA-F]{7,40})", href)
        if m2:
            sha = m2.group(1).lower()
    if not sha:
        return None

    title = (entry.findtext("atom:title", "", ns) or "").strip()
    updated = (entry.findtext("atom:updated", "", ns) or "").strip()
    author_name = (entry.findtext("atom:author/atom:name", "", ns) or "").strip() or GITHUB_OWNER
    link_el = entry.find("atom:link", ns)
    commit_url = (link_el.attrib.get("href", "") if link_el is not None else "") or f"{REPO_URL}/commit/{sha}"

    return {
        "sha": sha,
        "short_sha": sha[:12],
        "message": title or "(بدون توضیح)",
        "author": author_name,
        "date": updated,
        "url": commit_url,
        "source": "atom",
    }


async def fetch_latest_commit(force: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    دریافت اطلاعات آخرین کامیت برنچ main از گیت‌هاب.
    خروجی: (commit_dict, error_message)
    """
    state = load_updater_state()
    cached_commit = state.get("latest_commit") if isinstance(state.get("latest_commit"), dict) else None
    etag = "" if force else str(state.get("etag") or "").strip()

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "VeloraBot-Updater/1.0",
    }
    if etag:
        headers["If-None-Match"] = etag

    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            try:
                async with session.get(COMMITS_API_URL, headers=headers) as resp:
                    if resp.status == 304 and cached_commit and cached_commit.get("sha"):
                        return cached_commit, None

                    if resp.status == 200:
                        data = await resp.json()
                        sha = str(data.get("sha") or "").strip().lower()
                        if sha:
                            commit_obj = data.get("commit") or {}
                            author_obj = commit_obj.get("author") or {}
                            raw_msg = str(commit_obj.get("message") or "").strip()
                            first_line = raw_msg.splitlines()[0].strip() if raw_msg else ""
                            info = {
                                "sha": sha,
                                "short_sha": sha[:12],
                                "message": raw_msg or first_line or "(بدون توضیح)",
                                "title": first_line or "(بدون توضیح)",
                                "author": str(author_obj.get("name") or GITHUB_OWNER),
                                "date": str(author_obj.get("date") or ""),
                                "url": str(data.get("html_url") or f"{REPO_URL}/commit/{sha}"),
                                "source": "github_api",
                            }
                            new_etag = resp.headers.get("ETag", "").strip()
                            state["latest_commit"] = info
                            if new_etag:
                                state["etag"] = new_etag
                            state["last_checked_at"] = datetime.now(timezone.utc).isoformat() + "Z"
                            save_updater_state(state)
                            return info, None

                    api_status = resp.status
                    logger.debug(f"GitHub API returned status {api_status}; trying Atom feed fallback")
            except Exception as api_err:
                logger.debug(f"GitHub API request failed ({api_err}); trying Atom feed fallback")

            # Fallback به Atom feed (بدون محدودیت ریت گیت‌هاب API)
            try:
                atom_info = await _fetch_commit_from_atom(session)
                if atom_info and atom_info.get("sha"):
                    state["latest_commit"] = atom_info
                    state["last_checked_at"] = datetime.now(timezone.utc).isoformat() + "Z"
                    save_updater_state(state)
                    return atom_info, None
            except Exception as atom_err:
                logger.warning(f"GitHub Atom fallback failed: {atom_err}")
                if cached_commit and not force:
                    return cached_commit, None
                return None, str(atom_err)
    except Exception as outer_err:
        if cached_commit and not force:
            return cached_commit, None
        return None, str(outer_err)

    return None, "Could not fetch latest commit from GitHub."


async def check_for_updates(force: bool = False) -> Dict[str, Any]:
    """
    بررسی کامل وضعیت آپدیت (مقایسه نسخه فعلی سرور با آخرین کامیت گیت‌هاب).
    """
    installed, version_source = get_installed_version()
    commit, err = await fetch_latest_commit(force=force)

    state = load_updater_state()
    if commit and not installed and version_source == "unknown":
        # اولین بار روی سروری که .version و .git ندارد: نسخه فعلی را baseline ثبت کن تا هشدار کاذب ندهد
        state["baseline_sha"] = commit["sha"]
        save_updater_state(state)
        installed = commit["sha"]
        version_source = "baseline"

    remote_sha = (commit or {}).get("sha", "")
    update_available = bool(commit and installed and not _versions_match(installed, remote_sha))

    return {
        "installed_version": installed[:12] if installed else "unknown",
        "installed_full": installed,
        "version_source": version_source,
        "commit": commit,
        "update_available": update_available,
        "error": err,
    }


def has_available_update_cached() -> bool:
    """بررسی سریع بدون تماس شبکه برای نمایش نشانگر آپدیت روی دکمه اول پنل ادمین"""
    try:
        installed, _ = get_installed_version()
        state = load_updater_state()
        cached = state.get("latest_commit") if isinstance(state.get("latest_commit"), dict) else None
        remote_sha = (cached or {}).get("sha", "")
        if not installed or not remote_sha:
            return False
        return not _versions_match(installed, remote_sha)
    except Exception:
        return False


def build_update_prompt_view(
    lang: str,
    status_info: Dict[str, Any],
    origin: str = "notify",
) -> Tuple[str, InlineKeyboardMarkup]:
    """
    ساخت متن و کیبورد یکپارچه اعلان آپدیت جدید / منوی آپدیت ربات در پنل ادمین.
    origin:
      - 'notify': اعلان خودکار کامیت جدید (دارای دکمه‌های «آپدیت الان» و «الان نه»)
      - 'panel': بازشده از دکمه اول پنل ادمین
    """
    is_en = lang == "en"
    installed = str(status_info.get("installed_version") or "unknown")
    commit = status_info.get("commit") if isinstance(status_info.get("commit"), dict) else None
    update_available = bool(status_info.get("update_available"))
    err = status_info.get("error")

    installed_disp = html.escape(installed[:12]) if installed != "unknown" else ("Unknown" if is_en else "نامشخص")

    if commit:
        latest_short = html.escape(str(commit.get("short_sha") or commit.get("sha", "")[:12]))
        raw_msg = str(commit.get("message") or "").strip()
        msg_preview = safe_html(raw_msg, fallback="-", max_length=500)
        author = safe_html(commit.get("author") or GITHUB_OWNER, max_length=64)
        commit_date = html.escape(_format_commit_date(str(commit.get("date") or "")))
        commit_url = str(commit.get("url") or REPO_URL)
    else:
        latest_short = "-"
        msg_preview = "-"
        author = "-"
        commit_date = "-"
        commit_url = REPO_URL

    if err and not commit:
        if is_en:
            text = (
                "🔄 <b>Bot Update Manager</b>\n\n"
                f"📦 <b>Installed:</b> <code>{installed_disp}</code>\n"
                f"⚠️ <b>GitHub Error:</b> <code>{safe_html(err, max_length=300)}</code>\n\n"
                "Tap <b>Check Again</b> to retry."
            )
        else:
            text = (
                "🔄 <b>بررسی آپدیت ربات</b>\n\n"
                f"📦 <b>نسخه فعلی:</b> <code>{installed_disp}</code>\n"
                f"⚠️ <b>خطا در بررسی گیت‌هاب:</b>\n<code>{safe_html(err, max_length=300)}</code>\n\n"
                "لطفاً گزینه <b>بررسی مجدد</b> را بزنید."
            )
    elif update_available:
        if is_en:
            text = (
                "🆕 <b>New Bot Update Available!</b>\n\n"
                f"📦 <b>Current:</b> <code>{installed_disp}</code>\n"
                f"✨ <b>Latest:</b> <code>{latest_short}</code>\n"
                f"👤 <b>Author:</b> {author}\n"
                f"🕒 <b>Date:</b> <code>{commit_date}</code>\n\n"
                f"📝 <b>Changes:</b>\n<blockquote>{msg_preview}</blockquote>\n\n"
                "👇 Tap <b>Update Now</b> to apply automatically."
            )
        else:
            text = (
                "🆕 <b>آپدیت جدید ربات منتشر شد!</b>\n\n"
                f"📦 <b>نسخه فعلی:</b> <code>{installed_disp}</code>\n"
                f"✨ <b>نسخه جدید:</b> <code>{latest_short}</code>\n"
                f"👤 <b>توسعه‌دهنده:</b> {author}\n"
                f"🕒 <b>زمان:</b> <code>{commit_date}</code>\n\n"
                f"📝 <b>توضیحات کامیت:</b>\n<blockquote>{msg_preview}</blockquote>\n\n"
                "👇 برای آپدیت خودکار گزینه <b>آپدیت الان</b> را بزنید."
            )
    else:
        if is_en:
            text = (
                "✅ <b>Bot Is Up to Date</b>\n\n"
                f"📦 <b>Current:</b> <code>{installed_disp}</code>\n"
                f"✨ <b>Latest:</b> <code>{latest_short}</code>\n"
                f"👤 <b>Author:</b> {author}\n"
                f"🕒 <b>Date:</b> <code>{commit_date}</code>\n\n"
                f"📝 <b>Last Commit:</b>\n<blockquote>{msg_preview}</blockquote>"
            )
        else:
            text = (
                "✅ <b>ربات روی آخرین نسخه قرار دارد</b>\n\n"
                f"📦 <b>نسخه فعلی:</b> <code>{installed_disp}</code>\n"
                f"✨ <b>آخرین کامیت:</b> <code>{latest_short}</code>\n"
                f"👤 <b>توسعه‌دهنده:</b> {author}\n"
                f"🕒 <b>زمان:</b> <code>{commit_date}</code>\n\n"
                f"📝 <b>آخرین کامیت:</b>\n<blockquote>{msg_preview}</blockquote>"
            )

    rows = []
    if origin == "notify":
        rows.append([
            InlineKeyboardButton(
                text="🚀 Update Now" if is_en else "🚀 آپدیت الان",
                callback_data="bot_update_now",
                style="success",
            ),
            InlineKeyboardButton(
                text="⏳ Not Now" if is_en else "⏳ الان نه",
                callback_data="bot_update_dismiss",
            ),
        ])
        if commit_url and commit_url.startswith("http"):
            rows.append([
                InlineKeyboardButton(
                    text="🔗 View Commit on GitHub" if is_en else "🔗 مشاهده کامیت در گیت‌هاب",
                    url=commit_url,
                )
            ])
    else:
        if update_available:
            rows.append([
                InlineKeyboardButton(
                    text="🚀 Update Now" if is_en else "🚀 آپدیت الان",
                    callback_data="bot_update_now",
                    style="success",
                ),
            ])

        second_row = [
            InlineKeyboardButton(
                text="🔍 Check Again" if is_en else "🔍 بررسی مجدد",
                callback_data="bot_update_menu",
            ),
        ]
        if commit_url and commit_url.startswith("http"):
            second_row.append(
                InlineKeyboardButton(
                    text="🔗 GitHub" if is_en else "🔗 گیت‌هاب",
                    url=commit_url,
                )
            )
        rows.append(second_row)
        rows.append([
            InlineKeyboardButton(
                text="🔙 Admin Panel" if is_en else "🔙 بازگشت به پنل ادمین",
                callback_data="admin_panel",
                style="danger",
            )
        ])

    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def remove_pending_update_notification(message_id: Optional[int]) -> None:
    """حذف شناسه پیام اعلان از لیست پیام‌های در انتظار آپدیت."""
    if not message_id:
        return
    try:
        mid = int(message_id)
    except (TypeError, ValueError):
        return
    state = load_updater_state()
    pending = state.get("pending_notify_messages")
    if not isinstance(pending, list) or not pending:
        return
    filtered = [
        item for item in pending
        if isinstance(item, dict) and item.get("message_id") != mid
    ]
    if len(filtered) != len(pending):
        state["pending_notify_messages"] = filtered
        save_updater_state(state)


async def cleanup_previous_update_notifications(
    bot: Optional[Bot],
    *,
    keep_message_id: Optional[int] = None,
    remove_kept: bool = True,
    lang: str = "fa",
) -> int:
    """
    حذف تمام اعلان‌های قبلی آپدیت در چت ادمین (برای جلوگیری از اسپم شدن هنگام انتشار چند آپدیت پیاپی).
    اگر پیام قدیمی‌تر از ۴۸ ساعت باشد و تلگرام اجازه حذف ندهد، متن و دکمه‌های آن منقضی می‌شود.
    """
    state = load_updater_state()
    pending = state.get("pending_notify_messages")
    if not isinstance(pending, list) or not pending:
        return 0

    kept_id: Optional[int] = None
    if keep_message_id is not None:
        try:
            kept_id = int(keep_message_id)
        except (TypeError, ValueError):
            kept_id = None

    removed_count = 0
    remaining = []

    for item in pending:
        if not isinstance(item, dict):
            continue
        try:
            cid = int(item.get("chat_id") or 0)
            mid = int(item.get("message_id") or 0)
        except (TypeError, ValueError):
            continue
        if not cid or not mid:
            continue

        if kept_id is not None and mid == kept_id:
            if not remove_kept:
                remaining.append(item)
            continue

        if bot is None:
            remaining.append(item)
            continue

        try:
            await bot.delete_message(chat_id=cid, message_id=mid)
            removed_count += 1
        except Exception as del_err:
            err_l = str(del_err).lower()
            if any(tok in err_l for tok in ("message to delete not found", "message_id_invalid", "chat not found")):
                continue
            if "message can't be deleted" in err_l or "message cant be deleted" in err_l:
                superseded_txt = (
                    "⏭️ This update notice is superseded by a newer update."
                    if lang == "en"
                    else "⏭️ این اعلان آپدیت منقضی شد و نسخهٔ جدیدتر جایگزین گردید."
                )
                try:
                    await bot.edit_message_text(
                        chat_id=cid,
                        message_id=mid,
                        text=superseded_txt,
                        reply_markup=None,
                    )
                except Exception:
                    try:
                        await bot.edit_message_reply_markup(
                            chat_id=cid,
                            message_id=mid,
                            reply_markup=None,
                        )
                    except Exception:
                        pass
                removed_count += 1
                continue
            logger.debug(f"Could not delete previous update notification {mid}: {del_err}")
            remaining.append(item)

    state = load_updater_state()
    state["pending_notify_messages"] = remaining[-20:]
    save_updater_state(state)
    return removed_count


async def notify_admin_new_commit(bot: Bot, status_info: Dict[str, Any]) -> bool:
    """ارسال اعلان کامیت جدید در گیت‌هاب فقط از طریق بات اصلی به ادمین (با حذف اعلان‌های قبلی)"""
    if await is_update_in_progress():
        return False

    admin_id = get_admin_id_int()
    if not admin_id:
        try:
            admin_id = int(ADMIN_ID)
        except Exception:
            admin_id = 0
    if not admin_id:
        logger.warning("ADMIN_ID is not configured; skipping GitHub commit alert.")
        return False

    lang = get_user(admin_id).get("lang", "fa") if get_user(admin_id) else "fa"
    text, kb = build_update_prompt_view(lang, status_info, origin="notify")
    commit = status_info.get("commit") if isinstance(status_info.get("commit"), dict) else {}
    sha = str(commit.get("sha") or "").strip().lower()

    try:
        sent = await bot.send_message(
            chat_id=admin_id,
            text=text,
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        await cleanup_previous_update_notifications(bot, lang=lang)
        state = load_updater_state()
        pending = state.get("pending_notify_messages")
        if not isinstance(pending, list):
            pending = []
        pending.append({
            "chat_id": int(admin_id),
            "message_id": int(sent.message_id),
            "sha": sha,
            "sent_at": datetime.now(timezone.utc).isoformat() + "Z",
        })
        state["pending_notify_messages"] = pending[-20:]
        save_updater_state(state)
        return True
    except Exception as e:
        logger.warning(f"Failed sending GitHub commit alert to admin {admin_id}: {e}")
        return False


def _read_no_new_privs() -> Optional[bool]:
    """بررسی فلگ NoNewPrivs کرنل لینوکس برای اطمینان از امکان اجرای sudo توسط سرویس"""
    try:
        if not os.path.exists("/proc/self/status"):
            return None
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("NoNewPrivs:"):
                    val = line.split(":", 1)[1].strip()
                    return val == "1"
    except Exception:
        pass
    return None


async def _run_exec(cmd: list[str], timeout: float = 10.0) -> Tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return 124, "", "Command timed out"
    return (
        int(proc.returncode if proc.returncode is not None else 1),
        out_b.decode("utf-8", errors="replace").strip(),
        err_b.decode("utf-8", errors="replace").strip(),
    )


async def is_update_in_progress() -> bool:
    pending = _read_json_file(_pending_file_path())
    if pending:
        started_ts = float(pending.get("started_epoch") or 0)
        if started_ts > 0 and (datetime.now(timezone.utc).timestamp() - started_ts) < 1200:
            if not os.path.exists(_result_file_path()):
                return True
    if sys.platform.startswith("linux") and os.path.exists("/run/systemd/system"):
        rc, out, _ = await _run_exec(["systemctl", "is-active", UPDATER_SERVICE], timeout=3.0)
        if rc == 0 and out.strip() == "active":
            return True
    return False


async def check_updater_capabilities() -> Tuple[bool, str]:
    """
    بررسی آماده بودن سرور برای آپدیت خودکار روت از داخل تلگرام.
    """
    if not sys.platform.startswith("linux"):
        return False, "self_update_linux_only"

    if not os.path.isdir("/run/systemd/system"):
        return False, "systemd_unavailable"

    if not os.path.isfile(TRIGGER_BIN):
        return False, "trigger_missing"

    no_new_privs = _read_no_new_privs()
    if no_new_privs is True:
        return False, "no_new_privs"

    euid = os.geteuid() if hasattr(os, "geteuid") else -1
    cmd = [TRIGGER_BIN, "--check"] if euid == 0 else ["sudo", "-n", TRIGGER_BIN, "--check"]
    rc, _, err = await _run_exec(cmd, timeout=6.0)
    if rc != 0:
        return False, f"sudo_failed:{err or f'exit {rc}'}"

    return True, "ok"


def format_capability_error(reason: str, lang: str = "fa") -> str:
    """تبدیل کد خطای دسترسی/محیط به پیام واضح و کاربردی برای ادمین"""
    is_en = lang == "en"
    one_liner = f"<code>curl -fsSL {INSTALL_SH_URL} | sudo bash</code>"

    if reason == "self_update_linux_only":
        return (
            "❌ Self-update is only supported when running on a Linux VPS with systemd."
            if is_en
            else "❌ قابلیت آپدیت خودکار فقط روی سرور لینوکسی با systemd قابل اجراست."
        )
    if reason == "systemd_unavailable":
        return (
            "❌ systemd is not active on this environment; automatic service update cannot run."
            if is_en
            else "❌ سیستم systemd روی این سرور فعال نیست و امکان اجرای سرویس آپدیت وجود ندارد."
        )
    if reason in ("trigger_missing", "no_new_privs") or reason.startswith("sudo_failed"):
        detail = ""
        if reason.startswith("sudo_failed:"):
            raw_err = reason.split(":", 1)[1].strip()
            if raw_err:
                detail = f"\n\n🔍 <b>Detail:</b> <code>{safe_html(raw_err, max_length=250)}</code>" if is_en else f"\n\n🔍 <b>جزئیات:</b> <code>{safe_html(raw_err, max_length=250)}</code>"
        if is_en:
            return (
                "⚠️ <b>Root updater permission is not configured yet</b>\n\n"
                "This bot service was installed with an older <code>install.sh</code> that blocked privilege elevation (<code>NoNewPrivileges=yes</code>) or lacked the scoped updater unit.\n"
                f"Run this command <b>once via SSH</b> to enable one-click Telegram updates permanently:\n\n{one_liner}"
                f"{detail}"
            )
        return (
            "⚠️ <b>دسترسی روت برای آپدیت مستقیم از تلگرام هنوز فعال نیست</b>\n\n"
            "سرویس فعلی ربات با نسخه قدیمی <code>install.sh</code> نصب شده (محدودیت <code>NoNewPrivileges=yes</code> یا نبود سرویس آپدیتر روت).\n"
            f"برای فعال‌سازی دائمی، فقط <b>یک‌بار</b> این دستور را در ترمینال (SSH) سرور اجرا کنید و گزینه <b>1</b> را بزنید:\n\n{one_liner}"
            f"{detail}"
        )

    return safe_html(reason, max_length=300)


async def start_bot_update(
    bot: Bot,
    chat_id: int,
    message_id: Optional[int],
    lang: str = "fa",
    force: bool = False,
    target_version: str = "",
) -> Tuple[bool, str]:
    """
    آماده‌سازی، ذخیره وضعیت دیتابیس قبل از خاموشی ربات، ثبت فایل pending و استارت سرویس روت آپدیتر.
    """
    if await is_update_in_progress():
        return False, "⏳ فرآیند آپدیت از قبل در حال اجراست؛ لطفاً صبر کنید تا نتیجه اعلام شود." if lang != "en" else "⏳ An update is already in progress. Please wait for completion."

    ok, cap_reason = await check_updater_capabilities()
    if not ok:
        return False, format_capability_error(cap_reason, lang=lang)

    before_ver, _ = get_installed_version()
    _remove_file_quiet(_result_file_path())

    pending_payload = {
        "chat_id": int(chat_id),
        "message_id": int(message_id) if message_id else None,
        "lang": lang or "fa",
        "force": bool(force),
        "before_version": before_ver or "unknown",
        "target_version": (target_version or "")[:12],
        "started_epoch": datetime.now(timezone.utc).timestamp(),
        "started_at": datetime.now(timezone.utc).isoformat() + "Z",
    }
    if not _write_json_atomic(_pending_file_path(), pending_payload):
        return False, "❌ امکان ثبت فایل وضعیت آپدیت روی دیسک وجود ندارد." if lang != "en" else "❌ Failed to write update state file."

    # ذخیره‌سازی فوری دیتابیس قبل از خاموش شدن سرویس ربات توسط install.sh
    try:
        from database import save_all
        save_all()
        logger.info("💾 Database saved before triggering root updater.")
    except Exception as save_err:
        logger.warning(f"Database pre-update save warning: {save_err}")

    euid = os.geteuid() if hasattr(os, "geteuid") else -1
    cmd = [TRIGGER_BIN] if euid == 0 else ["sudo", "-n", TRIGGER_BIN]
    rc, out, err = await _run_exec(cmd, timeout=10.0)
    if rc != 0:
        _remove_file_quiet(_pending_file_path())
        err_detail = safe_html(err or out or f"exit code {rc}", max_length=300)
        msg = (
            f"❌ Failed to launch root updater:\n<code>{err_detail}</code>"
            if lang == "en"
            else f"❌ خطا در اجرای سرویس آپدیت روت:\n<code>{err_detail}</code>"
        )
        return False, msg

    # پایش فایل نتیجه در صورت بروز خطا پیش از متوقف شدن سرویس ربات (مثلاً قطعی اینترنت یا curl)
    global _LIVE_WATCHER_TASK
    if _LIVE_WATCHER_TASK is None or _LIVE_WATCHER_TASK.done():
        _LIVE_WATCHER_TASK = asyncio.create_task(
            watch_pending_or_result_update(bot, initial_delay=1.0),
            name="live_update_result_watcher",
        )

    return True, ""


def _format_update_result_message(result: Dict[str, Any]) -> Tuple[str, str]:
    """
    ساخت (متن خلاصه برای ادیت پیام انتظار، متن کامل گزارش نتیجه/خطا برای ارسال به ادمین).
    """
    lang = str(result.get("lang") or "fa")
    is_en = lang == "en"
    status = str(result.get("status") or "failed")
    before_ver = html.escape(str(result.get("before_version") or "unknown")[:12])
    after_ver = html.escape(str(result.get("after_version") or "unknown")[:12])
    target_ver = html.escape(str(result.get("target_version") or "")[:12])
    err_reason = sanitize_log_text(str(result.get("error_reason") or ""), max_len=450)
    log_tail = sanitize_log_text(str(result.get("log_tail") or ""), max_len=1400)

    if status == "success":
        short_status = (
            f"✅ Bot updated cleanly ({before_ver} → {after_ver})"
            if is_en
            else f"✅ آپدیت با موفقیت انجام شد ({before_ver} → {after_ver})"
        )
        if is_en:
            full_text = (
                "✅ <b>Bot Updated Successfully!</b>\n\n"
                f"📦 <b>Previous:</b> <code>{before_ver}</code>\n"
                f"🚀 <b>Active:</b> <code>{after_ver}</code>\n\n"
                "Service restarted and passed health checks."
            )
        else:
            full_text = (
                "✅ <b>آپدیت ربات با موفقیت انجام شد!</b>\n\n"
                f"📦 <b>نسخه قبلی:</b> <code>{before_ver}</code>\n"
                f"🚀 <b>نسخه فعلی:</b> <code>{after_ver}</code>\n\n"
                "سرویس ربات با موفقیت مجدد راه‌اندازی شد و تست سلامت را گذراند."
            )
        return short_status, full_text

    if status == "already_up_to_date":
        short_status = (
            f"✅ Already up to date (<code>{after_ver}</code>)"
            if is_en
            else f"✅ ربات هم‌اکنون روی آخرین نسخه (<code>{after_ver}</code>) قرار دارد."
        )
        return short_status, short_status

    if status == "failed_rolled_back":
        short_status = (
            f"⚠️ Update failed — rolled back to {after_ver}"
            if is_en
            else f"⚠️ آپدیت ناموفق بود — نسخه قبلی ({after_ver}) ریکاوری شد"
        )
        reason_block = f"\n❌ <b>Reason:</b> <code>{html.escape(err_reason)}</code>" if (err_reason and is_en) else (
            f"\n❌ <b>علت خطا:</b> <code>{html.escape(err_reason)}</code>" if err_reason else ""
        )
        log_block = f"\n\n📋 <b>Logs:</b>\n<blockquote><code>{html.escape(log_tail)}</code></blockquote>" if (log_tail and is_en) else (
            f"\n\n📋 <b>جزئیات لاگ:</b>\n<blockquote><code>{html.escape(log_tail)}</code></blockquote>" if log_tail else ""
        )
        target_line = f"🎯 <b>Target:</b> <code>{target_ver}</code>\n" if (target_ver and is_en) else (
            f"🎯 <b>نسخه هدف:</b> <code>{target_ver}</code>\n" if target_ver else ""
        )
        if is_en:
            full_text = (
                "⚠️ <b>Update Failed — Previous Version Restored!</b>\n\n"
                f"{target_line}"
                f"♻️ <b>Recovered Version:</b> <code>{after_ver}</code>"
                f"{reason_block}"
                f"{log_block}"
            )
        else:
            full_text = (
                "⚠️ <b>آپدیت انجام نشد — نسخه قبلی ریکاوری شد!</b>\n\n"
                f"{target_line}"
                f"♻️ <b>نسخه فعال فعلی:</b> <code>{after_ver}</code>"
                f"{reason_block}"
                f"{log_block}"
            )
        return short_status, full_text

    # failed_not_started / failed_not_rolled_back / failed
    short_status = (
        "❌ Bot update failed"
        if is_en
        else "❌ آپدیت ربات با خطا متوقف شد"
    )
    reason_block = f"\n❌ <b>Reason:</b> <code>{html.escape(err_reason)}</code>" if (err_reason and is_en) else (
        f"\n❌ <b>علت خطا:</b> <code>{html.escape(err_reason)}</code>" if err_reason else ""
    )
    log_block = f"\n\n📋 <b>Logs:</b>\n<blockquote><code>{html.escape(log_tail)}</code></blockquote>" if (log_tail and is_en) else (
        f"\n\n📋 <b>جزئیات لاگ:</b>\n<blockquote><code>{html.escape(log_tail)}</code></blockquote>" if log_tail else ""
    )
    if is_en:
        full_text = (
            "❌ <b>Bot Update Failed!</b>\n\n"
            f"📦 <b>Version:</b> <code>{after_ver}</code>"
            f"{reason_block}"
            f"{log_block}"
        )
    else:
        full_text = (
            "❌ <b>آپدیت ربات ناموفق بود!</b>\n\n"
            f"📦 <b>نسخه فعلی:</b> <code>{after_ver}</code>"
            f"{reason_block}"
            f"{log_block}"
        )
    return short_status, full_text


async def _deliver_update_result(bot: Bot, result: Dict[str, Any]) -> None:
    admin_id = get_admin_id_int()
    if not admin_id:
        try:
            admin_id = int(ADMIN_ID)
        except Exception:
            admin_id = 0

    chat_id = int(result.get("chat_id") or admin_id or 0)
    message_id = result.get("message_id")
    if not chat_id:
        return

    lang = str(result.get("lang") or (get_user(chat_id).get("lang", "fa") if get_user(chat_id) else "fa"))
    result["lang"] = lang
    short_status, full_text = _format_update_result_message(result)
    status = str(result.get("status") or "")

    # در نتیجه موفقیت، notified_sha همگام و اعلان‌های قبلی آپدیت پاکسازی می‌شوند
    if status == "success" and result.get("after_version"):
        state = load_updater_state()
        state["last_notified_sha"] = str(result.get("after_version"))
        save_updater_state(state)
    if status in ("success", "already_up_to_date"):
        await cleanup_previous_update_notifications(
            bot,
            keep_message_id=int(message_id) if message_id else None,
            remove_kept=True,
            lang=lang,
        )

    back_kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="🔙 Admin Panel" if lang == "en" else "🔙 بازگشت به پنل ادمین",
            callback_data="admin_panel",
        )
    ]])

    if status == "already_up_to_date":
        if message_id:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=int(message_id),
                    text=full_text,
                    reply_markup=back_kb,
                    parse_mode=ParseMode.HTML,
                )
                return
            except Exception:
                pass
        await bot.send_message(chat_id=chat_id, text=full_text, reply_markup=back_kb, parse_mode=ParseMode.HTML)
        return

    edited_ok = False
    if message_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=int(message_id),
                text=short_status,
                parse_mode=ParseMode.HTML,
            )
            edited_ok = True
        except Exception as e:
            logger.debug(f"Could not edit status message {message_id}: {e}")

    try:
        kwargs: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": full_text,
            "reply_markup": back_kb,
            "parse_mode": ParseMode.HTML,
            "disable_web_page_preview": True,
        }
        if edited_ok and message_id:
            kwargs["reply_to_message_id"] = int(message_id)
        await bot.send_message(**kwargs)
    except Exception as e:
        logger.warning(f"Failed sending update result report to chat {chat_id}: {e}")


async def process_pending_update_result(bot: Bot) -> bool:
    """مصرف فوری فایل نتیجه آپدیت در صورت وجود و ارسال گزارش به ادمین"""
    res_path = _result_file_path()
    if not os.path.exists(res_path):
        return False
    result = _read_json_file(res_path)
    _remove_file_quiet(res_path)
    _remove_file_quiet(_pending_file_path())
    if not result:
        return False
    await _deliver_update_result(bot, result)
    return True


async def watch_pending_or_result_update(bot: Bot, initial_delay: float = 0.0) -> None:
    """
    در شروع کار ربات (پس از ری‌استارت توسط install.sh) یا هنگام اجرای زنده آپدیت،
    منتظر می‌ماند تا اسکریپت روت فایل نتیجه را بنویسد و سپس آن را به تلگرام گزارش می‌دهد.
    """
    if initial_delay > 0:
        await asyncio.sleep(initial_delay)

    if await process_pending_update_result(bot):
        return

    pend_path = _pending_file_path()
    if not os.path.exists(pend_path):
        return

    # در حال انتظار برای تکمیل start_service_and_check در install.sh یا پایان curl/apt
    for tick in range(80):  # حداکثر ~۱۲۰ ثانیه
        await asyncio.sleep(1.5)
        if await process_pending_update_result(bot):
            return
        if not os.path.exists(pend_path):
            return
        if tick >= 15 and tick % 5 == 0 and sys.platform.startswith("linux") and os.path.isdir("/run/systemd/system"):
            rc, out, _ = await _run_exec(["systemctl", "is-active", UPDATER_SERVICE], timeout=3.0)
            if rc != 0 and out.strip() not in ("active", "activating", "reloading"):
                # چند ثانیه مهلت نهایی برای flush شدن فایل نتیجه
                await asyncio.sleep(2.0)
                if await process_pending_update_result(bot):
                    return
                pending = _read_json_file(pend_path)
                _remove_file_quiet(pend_path)
                if pending:
                    cur_ver, _ = get_installed_version()
                    before_ver = str(pending.get("before_version") or "unknown")
                    target_ver = str(pending.get("target_version") or "")
                    inferred_status = (
                        "success"
                        if (cur_ver and cur_ver != before_ver and (not target_ver or _versions_match(cur_ver, target_ver)))
                        else "failed"
                    )
                    log_tail = ""
                    if inferred_status != "success" and os.path.exists(UPDATER_LOG_FILE):
                        try:
                            with open(UPDATER_LOG_FILE, "r", encoding="utf-8", errors="replace") as lf:
                                log_tail = lf.read()[-1400:]
                        except Exception:
                            pass
                    await _deliver_update_result(
                        bot,
                        {
                            "status": inferred_status,
                            "before_version": before_ver,
                            "after_version": cur_ver or before_ver,
                            "target_version": target_ver,
                            "error_reason": "سرویس آپدیتر بدون ثبت فایل نتیجه متوقف شد" if inferred_status != "success" else "",
                            "log_tail": log_tail,
                            "chat_id": pending.get("chat_id"),
                            "message_id": pending.get("message_id"),
                            "lang": pending.get("lang", "fa"),
                        },
                    )
                return


async def check_and_notify_new_commit(bot: Optional[Bot] = None) -> None:
    """اجرای یک چرخه بررسی گیت‌هاب و ارسال اعلان در بات اصلی در صورت وجود کامیت جدید"""
    if bot is None:
        from services.background_tasks import get_bot
        bot = get_bot()
    if bot is None:
        return

    async with _NOTIFY_LOCK:
        status_info = await check_for_updates(force=False)
        if not status_info.get("update_available"):
            await cleanup_previous_update_notifications(bot)
            return

        commit = status_info.get("commit") or {}
        sha = str(commit.get("sha") or "").strip().lower()
        if not sha:
            return

        state = load_updater_state()
        last_notified = str(state.get("last_notified_sha") or "").strip().lower()
        if last_notified and _versions_match(last_notified, sha):
            return

        if await notify_admin_new_commit(bot, status_info):
            state = load_updater_state()
            state["last_notified_sha"] = sha
            save_updater_state(state)
            logger.info(f"🆕 Notified admin in main bot about new GitHub commit {sha[:12]}")
