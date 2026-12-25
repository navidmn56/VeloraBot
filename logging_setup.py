"""Centralized UTF-8 debug file logging, secret redaction, and safe log maintenance."""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import threading
from collections import deque
from datetime import datetime
from typing import Callable, Iterable, List, Optional, Sequence, Tuple, Union
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
LOGS_DIR = os.path.join(DATA_DIR, "logs")
DEBUG_LOG_FILE = os.path.join(LOGS_DIR, "debug.log")
FALLBACK_DEBUG_LOG_FILE = os.path.join(tempfile.gettempdir(), "velorabot-debug.log")
TEHRAN_TZ = ZoneInfo("Asia/Tehran")

CONSOLE_LOG_FORMAT = "%(asctime)s - %(levelname)s - %(name)s - %(message)s"
FILE_LOG_FORMAT = "%(asctime)s - %(levelname)s - %(name)s - [%(funcName)s:%(lineno)d] - %(message)s"

NOISY_THIRD_PARTY_LOGGERS = (
    "aiogram",
    "aiogram.event",
    "aiogram.dispatcher",
    "aiohttp",
    "aiohttp.client",
    "aiohttp.access",
    "urllib3",
    "httpx",
    "httpcore",
    "PIL",
    "matplotlib",
    "fontTools",
    "reportlab",
    "aiosqlite",
    "asyncio",
)

LEGACY_LOG_NAMES = (
    "bot_debug.log",
    "bot_error.log",
    "bot.log",
    "debug.log",
    "events.log",
)

_SENSITIVE_VALUES: set[str] = set()
_SENSITIVE_LOCK = threading.RLock()

_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]{20,}")
_URL_KEY_RE = re.compile(r"([?&]key=)[^&\s\"']+", re.IGNORECASE)


def register_sensitive_values(*values: Optional[str]) -> None:
    """Register secret values so they are redacted from console and debug log output."""
    with _SENSITIVE_LOCK:
        for val in values:
            if val is None:
                continue
            s = str(val).strip()
            if len(s) >= 6:
                _SENSITIVE_VALUES.add(s)


def redact_sensitive_text(text: str) -> str:
    """Redact bot tokens, API query keys, and registered secret strings from text."""
    if not text:
        return text
    result = _BOT_TOKEN_RE.sub("bot***:REDACTED", str(text))
    result = _URL_KEY_RE.sub(r"\1REDACTED", result)
    with _SENSITIVE_LOCK:
        secrets_snapshot = sorted(_SENSITIVE_VALUES, key=len, reverse=True)
    for secret in secrets_snapshot:
        if secret in result:
            result = result.replace(secret, "[REDACTED]")
    return result


class _SensitiveDataFilter(logging.Filter):
    """Logging filter that redacts tokens and registered secrets on log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = redact_sensitive_text(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
            if record.exc_text:
                record.exc_text = redact_sensitive_text(record.exc_text)
        except Exception:
            pass
        return True


class _ExcludeEventLogsFilter(logging.Filter):
    """Exclude noisy update/event-stream records from debug.log while keeping warnings/errors."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "aiogram.event" and record.levelno < logging.WARNING:
            return False
        if getattr(record, "is_event_log", False) and record.levelno < logging.WARNING:
            return False
        return True


class _TehranFormatter(logging.Formatter):
    """Formatter outputting timestamps in Asia/Tehran and redacting any formatted secrets."""

    def converter(self, timestamp: float):
        return datetime.fromtimestamp(timestamp, TEHRAN_TZ).timetuple()

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        return redact_sensitive_text(formatted)


def ensure_logs_directory(logs_dir: Optional[str] = None) -> str:
    """Ensure the logs directory exists and return its path."""
    target_dir = logs_dir or LOGS_DIR
    os.makedirs(target_dir, exist_ok=True)
    return target_dir


def _has_filter_type(handler: logging.Handler, filter_cls: type) -> bool:
    return any(isinstance(f, filter_cls) for f in handler.filters)


def configure_logging(debug_log_file: Optional[str] = None) -> logging.Logger:
    """
    Configure idempotent UTF-8 debug file logging (data/logs/debug.log) and console logging.

    Root logger runs at DEBUG so all module loggers propagate DEBUG/INFO/WARNING/ERROR/CRITICAL
    messages (both Persian and English) into debug.log, while event logs are excluded.
    """
    target_path = debug_log_file or DEBUG_LOG_FILE
    target_abs = os.path.abspath(target_path)

    console_level = (
        logging.DEBUG
        if os.getenv("DEBUG_MODE", "").lower() in ("1", "true", "yes")
        else logging.INFO
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    # ─── Console Handler ───
    console_handler = next(
        (
            h for h in root_logger.handlers
            if getattr(h, "_velorabot_console_handler", False)
            or (isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler))
        ),
        None,
    )
    if console_handler is None:
        console_handler = logging.StreamHandler()
        root_logger.addHandler(console_handler)
    setattr(console_handler, "_velorabot_console_handler", True)
    console_handler.setLevel(console_level)
    console_handler.setFormatter(_TehranFormatter(CONSOLE_LOG_FORMAT))
    if not _has_filter_type(console_handler, _SensitiveDataFilter):
        console_handler.addFilter(_SensitiveDataFilter())

    # ─── Debug File Handler (data/logs/debug.log with safe fallback) ───
    existing_file_handlers = [
        h for h in list(root_logger.handlers)
        if getattr(h, "_velorabot_debug_file_handler", False)
    ]
    file_handler = None
    for h in existing_file_handlers:
        h_abs = os.path.abspath(getattr(h, "baseFilename", ""))
        if h_abs == target_abs and file_handler is None:
            file_handler = h
        else:
            root_logger.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass

    if file_handler is None:
        candidate_paths = [target_abs]
        fallback_abs = os.path.abspath(FALLBACK_DEBUG_LOG_FILE)
        if fallback_abs != target_abs:
            candidate_paths.append(fallback_abs)

        for idx, cand_path in enumerate(candidate_paths):
            try:
                os.makedirs(os.path.dirname(cand_path), exist_ok=True)
                file_handler = logging.FileHandler(
                    cand_path,
                    mode="a",
                    encoding="utf-8",
                    delay=False,
                )
                setattr(file_handler, "_velorabot_debug_file_handler", True)
                root_logger.addHandler(file_handler)
                if idx > 0:
                    root_logger.warning(
                        "Cannot open debug log file %s; falling back to %s",
                        target_abs,
                        cand_path,
                    )
                break
            except OSError as exc:
                if idx == 0:
                    root_logger.warning(
                        "Cannot open debug log file %s (%s); trying fallback...",
                        cand_path,
                        exc,
                    )
                else:
                    root_logger.warning(
                        "Cannot open fallback debug log file %s (%s); continuing with console logging only.",
                        cand_path,
                        exc,
                    )

    if file_handler is not None:
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(_TehranFormatter(FILE_LOG_FORMAT))
        if not _has_filter_type(file_handler, _SensitiveDataFilter):
            file_handler.addFilter(_SensitiveDataFilter())
        if not _has_filter_type(file_handler, _ExcludeEventLogsFilter):
            file_handler.addFilter(_ExcludeEventLogsFilter())

    for noisy_name in NOISY_THIRD_PARTY_LOGGERS:
        logging.getLogger(noisy_name).setLevel(logging.WARNING)

    return root_logger


def get_managed_log_files(include_legacy: bool = True) -> List[str]:
    """Return deduplicated absolute paths of managed log files without creating new files."""
    seen: set[str] = set()
    files: List[str] = []

    def _add_if_exists(path: str) -> None:
        abs_p = os.path.abspath(path)
        if abs_p not in seen and os.path.isfile(abs_p):
            seen.add(abs_p)
            files.append(abs_p)

    _add_if_exists(DEBUG_LOG_FILE)
    if os.path.isdir(LOGS_DIR):
        try:
            for entry in sorted(os.listdir(LOGS_DIR)):
                if entry.endswith(".log") and entry != "events.log":
                    _add_if_exists(os.path.join(LOGS_DIR, entry))
        except OSError:
            pass

    if include_legacy:
        for base_dir in (".", DATA_DIR):
            for name in LEGACY_LOG_NAMES:
                _add_if_exists(os.path.join(base_dir, name))

    return files


def _find_matching_file_handlers(log_path: str) -> List[logging.FileHandler]:
    target_abs = os.path.abspath(log_path)
    root_logger = logging.getLogger()
    matches: List[logging.FileHandler] = []
    for handler in list(root_logger.handlers):
        if isinstance(handler, logging.FileHandler):
            base = getattr(handler, "baseFilename", "")
            if base and os.path.abspath(base) == target_abs:
                matches.append(handler)
    return matches


def safe_truncate_log_file(
    log_path: str,
    keep_lines: int,
    header_lines: Union[Sequence[str], Callable[[int], Sequence[str]]],
) -> Tuple[int, int, int, int]:
    """
    Safely truncate a log file to its last `keep_lines` lines even when a FileHandler holds it open.

    Returns (lines_before, lines_after, size_before, size_after).
    """
    abs_path = os.path.abspath(log_path)
    if not os.path.exists(abs_path):
        return 0, 0, 0, 0

    handlers = _find_matching_file_handlers(abs_path)
    for h in handlers:
        h.acquire()

    try:
        for h in handlers:
            try:
                h.flush()
            except Exception:
                pass
            try:
                if h.stream is not None:
                    h.close()
            except Exception:
                pass

        size_before = os.path.getsize(abs_path)
        tail: deque[str] = deque(maxlen=max(0, int(keep_lines)))
        lines_before = 0
        with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                lines_before += 1
                tail.append(line)

        last_lines = list(tail)
        lines_after = len(last_lines)
        resolved_headers = (
            list(header_lines(lines_after))
            if callable(header_lines)
            else list(header_lines)
        )

        with open(abs_path, "w", encoding="utf-8") as f:
            f.writelines(resolved_headers)
            f.writelines(last_lines)
            f.flush()

        size_after = os.path.getsize(abs_path)
        return lines_before, lines_after, size_before, size_after
    finally:
        for h in handlers:
            try:
                if not h.delay and h.stream is None:
                    h.stream = h._open()
            except Exception:
                pass
            finally:
                h.release()


def safe_rotate_log_file(log_path: str, backup_path: str) -> bool:
    """
    Safely rotate an active or inactive log file to `backup_path` and reopen FileHandlers.
    """
    abs_path = os.path.abspath(log_path)
    abs_backup = os.path.abspath(backup_path)
    if not os.path.exists(abs_path):
        return False

    os.makedirs(os.path.dirname(abs_backup), exist_ok=True)
    handlers = _find_matching_file_handlers(abs_path)
    for h in handlers:
        h.acquire()

    try:
        for h in handlers:
            try:
                h.flush()
            except Exception:
                pass
            try:
                if h.stream is not None:
                    h.close()
            except Exception:
                pass

        try:
            os.replace(abs_path, abs_backup)
        except PermissionError:
            shutil.copy2(abs_path, abs_backup)
            with open(abs_path, "w", encoding="utf-8"):
                pass

        return True
    finally:
        for h in handlers:
            try:
                if not h.delay and h.stream is None:
                    h.stream = h._open()
            except Exception:
                pass
            finally:
                h.release()


def cleanup_old_rotated_logs(
    max_age_seconds: float,
    directories: Optional[Iterable[str]] = None,
) -> int:
    """Delete archived `*.old` log files older than `max_age_seconds`."""
    import time

    search_dirs: List[str] = []
    seen_dirs: set[str] = set()
    for d in (directories if directories is not None else [LOGS_DIR]):
        abs_d = os.path.abspath(d)
        if abs_d not in seen_dirs:
            seen_dirs.add(abs_d)
            search_dirs.append(abs_d)

    cutoff = time.time() - max(0.0, float(max_age_seconds))
    deleted_count = 0
    logger = logging.getLogger(__name__)

    for directory in search_dirs:
        if not os.path.isdir(directory):
            continue
        try:
            entries = os.listdir(directory)
        except OSError:
            continue
        for entry in entries:
            if not (entry.endswith(".old") and ".log" in entry):
                continue
            file_path = os.path.join(directory, entry)
            if not os.path.isfile(file_path):
                continue
            try:
                if os.path.getmtime(file_path) < cutoff:
                    os.remove(file_path)
                    deleted_count += 1
                    logger.debug(f"🗑 Deleting old log file: {file_path}")
            except Exception as rm_err:
                logger.warning(f"Failed to delete old log file {file_path}: {rm_err}")

    return deleted_count
