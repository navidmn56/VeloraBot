#!/usr/bin/env bash
# ============================================================
# VeloraBot — Universal Installer / Updater / Repairer
#              + Setup Link (Backup / Restore)
# ============================================================
# Source of truth: https://github.com/navidmn56/VeloraBot (main)
#
# FIXED VERSION — patches applied:
#   #1  --force-update reaches dispatch (no more 'auto' die)
#   #2  rollback restores config.py
#   #3  backup BEFORE venv recreate; .venv.old kept for rollback
#   #4  migrate_config_keys reads keys via env (heredoc/pipe clash)
#   #5  '#' inside string values no longer mistaken for comment
#   #6  warns about unmanaged config.py keys reset by update
#   #7  corrupt config.py fails loudly instead of looking empty
#   #8  service restart is preserved; INT/TERM can't cancel rollback
#   #9  Telegram getMe uses --fail + checks "ok":true
#   #10 systemctl mask removed (it fights unit-file writes)
#   SL  Setup Link: keep encrypted file for manual transfer; env-pass;
#       safe perms; archive validation; data replaced by move; config
#       migrated; split-brain prompt; --backup-link skips heavy steps
#   WD  Watchdog: grace period + precise conflict pattern
#   RB  Preflight (systemd/disk/lock), apt retry, venv support for
#       chosen Python, GitHub API rate-limit fallback, repair stops
#       service, strict useradd/chown, py_compile without __pycache__
# ============================================================

set -Eeuo pipefail
IFS=$'\n\t'

# ============================================================
# Terminal handling (FD 3)
# ============================================================

open_tty() {
    if (( NON_INTERACTIVE == 1 )); then
        return 0
    fi
    if [[ ! -r /dev/tty || ! -w /dev/tty ]]; then
        printf '%s\n' "ERROR: An interactive terminal is required." >&2
        exit 1
    fi
    exec 3< /dev/tty
}

close_tty() {
    { exec 3<&-; } 2>/dev/null || true
    return 0
}

# ============================================================
# Colors (Purple / Violet Theme with ANSI Fallback)
# ============================================================

_detect_256_color() {
    local colors=0
    if command -v tput >/dev/null 2>&1; then
        colors="$(tput colors 2>/dev/null || echo 0)"
    fi
    [[ "${colors}" =~ ^[0-9]+$ ]] && (( colors >= 256 )) && return 0
    [[ "${TERM:-}" == *256color* || "${COLORTERM:-}" == "truecolor" || "${COLORTERM:-}" == "24bit" ]] && return 0
    return 1
}

if _detect_256_color; then
    PURPLE_DEEP='\033[38;5;93m'
    PURPLE_MAIN='\033[38;5;135m'
    PURPLE_LIGHT='\033[38;5;141m'
    LAVENDER='\033[38;5;183m'
    ORCHID='\033[38;5;177m'
else
    PURPLE_DEEP='\033[0;35m'
    PURPLE_MAIN='\033[1;35m'
    PURPLE_LIGHT='\033[1;35m'
    LAVENDER='\033[0;37m'
    ORCHID='\033[1;35m'
fi
readonly PURPLE_DEEP PURPLE_MAIN PURPLE_LIGHT LAVENDER ORCHID

readonly RED='\033[0;31m'
readonly GREEN='\033[0;32m'
readonly YELLOW='\033[1;33m'
readonly BLUE='\033[0;34m'
readonly MAGENTA='\033[0;35m'
readonly CYAN='\033[0;36m'
readonly WHITE='\033[1;37m'
readonly BOLD='\033[1m'
readonly DIM='\033[2m'
readonly NC='\033[0m'

# ============================================================
# Constants
# ============================================================

readonly APP_NAME="VeloraBot"
readonly OWNER="navidmn56"
readonly REPO="VeloraBot"
readonly REPO_FULL="${OWNER}/${REPO}"
readonly BRANCH="main"

readonly REPO_URL="https://github.com/${REPO_FULL}"
readonly COMMITS_API="https://api.github.com/repos/${REPO_FULL}/commits/${BRANCH}"

readonly INSTALL_DIR="/opt/VeloraBot"
readonly VENV_DIR="${INSTALL_DIR}/.venv"
readonly CONFIG_FILE="${INSTALL_DIR}/config.py"
readonly DATA_DIR="${INSTALL_DIR}/data"
readonly VERSION_FILE="${INSTALL_DIR}/.version"

readonly SERVICE_NAME="velorabot"
readonly SERVICE_USER="velorabot"
readonly SERVICE_GROUP="velorabot"
readonly SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
readonly SERVICE_OVERRIDE_DIR="/etc/systemd/system/${SERVICE_NAME}.service.d"
readonly UPDATER_BIN="/usr/local/sbin/velorabot-updater"
readonly UPDATER_TRIGGER_BIN="/usr/local/sbin/velorabot-trigger-update"
readonly UPDATER_SERVICE_NAME="${SERVICE_NAME}-updater"
readonly UPDATER_SERVICE_FILE="/etc/systemd/system/${UPDATER_SERVICE_NAME}.service"
readonly UPDATER_SUDOERS_FILE="/etc/sudoers.d/${SERVICE_NAME}-updater"
readonly UPDATER_LOG_FILE="/var/log/velorabot-telegram-update.log"
readonly CLI_BIN="/usr/local/bin/velorabot"
readonly CLI_ALIAS="/usr/local/bin/velora"

readonly BACKUP_ROOT="/opt/VeloraBot-backups"
readonly BACKUP_KEEP=5

readonly REQUIRED_PYTHON_MAJOR=3
readonly REQUIRED_PYTHON_MINOR=11

LOG_FILE="/var/log/velorabot-installer.log"
LOG_FILE_PRIMARY="/var/log/velorabot-installer.log"

SENSITIVE_PLACEHOLDER_KEYS=(
    "BOT_TOKEN" "ADMIN_ID" "LOG_BOT_TOKEN"
    "BANK_CARD_NUMBER" "BANK_CARD_HOLDER" "BANK_NAME"
    "SENAI_PANEL_URL" "SENAI_PANEL_USERNAME" "SENAI_PANEL_PASSWORD"
    "SUPPORT_USERNAME" "GEMINI_API_KEY"
)

CONFIG_EDITABLE_KEYS=(
    "BOT_TOKEN" "ADMIN_ID" "LOG_BOT_TOKEN" "LOG_CHANNEL_ID"
    "BANK_CARD_NUMBER" "BANK_CARD_HOLDER" "BANK_CARD_HOLDER_EN" "BANK_NAME" "BANK_NAME_EN"
    "SENAI_PANEL_URL" "SENAI_PANEL_USERNAME" "SENAI_PANEL_PASSWORD"
    "SENAI_SUB_URL" "SUPPORT_USERNAME"
    "GEMINI_ENABLED" "GEMINI_API_KEY" "GEMINI_MODEL"
    "GEMINI_TEMPERATURE" "GEMINI_MAX_TOKENS" "GEMINI_DAILY_LIMIT"
    "WG_PANEL_ENABLED" "WG_PANEL_URL" "WG_PANEL_API_KEY" "WG_PANEL_CONFIG_FILE"
    "WG_PANEL_DNS" "WG_PANEL_MTU" "WG_PANEL_KEEPALIVE" "WG_PANEL_ALLOWED_IPS"
    "WG_PANEL_FIRST_USAGE"
)

# ============================================================
# Runtime state
# ============================================================

SCRIPT_MODE="auto"
CURRENT_VERSION="unknown"
LATEST_VERSION="unknown"
LATEST_COMMIT_SHA=""
LATEST_COMMIT_DATE=""
TEMP_ROOT=""
RELEASE_ROOT=""
BACKUP_DIR=""
BACKUP_READY=0
SERVICE_WAS_ACTIVE=0
UPDATE_IN_PROGRESS=0
VENV_CREATED=0
FORCE_UPDATE=0
SKIP_CONFIG=0
REPAIR_ONLY=0
NON_INTERACTIVE=0
ASSUME_YES=0
SERVICE_BACKUP_EXISTS=0
STTY_SAVED_STATE=""
RESTORE_LINK=""

PYTHON_BIN="python3"

# ============================================================
# Configuration state
# ============================================================

BOT_TOKEN=""
ADMIN_ID=""
LOG_BOT_TOKEN=""
LOG_CHANNEL_ID=""
BANK_CARD_NUMBER=""
BANK_CARD_HOLDER=""
BANK_CARD_HOLDER_EN=""
BANK_NAME=""
BANK_NAME_EN=""
SENAI_PANEL_URL=""
SENAI_PANEL_USERNAME=""
SENAI_PANEL_PASSWORD=""
SENAI_SUB_URL="auto"
SUPPORT_USERNAME=""
GEMINI_ENABLED="False"
GEMINI_API_KEY=""
GEMINI_MODEL="gemini-2.5-flash"
GEMINI_TEMPERATURE="0.7"
GEMINI_MAX_TOKENS="90"
GEMINI_DAILY_LIMIT="3"
WG_PANEL_ENABLED="False"
WG_PANEL_URL=""
WG_PANEL_API_KEY=""
WG_PANEL_CONFIG_FILE="wg0.conf"
WG_PANEL_DNS="1.1.1.1, 8.8.8.8"
WG_PANEL_MTU="1280"
WG_PANEL_KEEPALIVE="25"
WG_PANEL_ALLOWED_IPS="0.0.0.0/0, ::/0"
WG_PANEL_FIRST_USAGE="False"

# ============================================================
# Logging  (fix: redirect stderr first so open failures are silenced)
# ============================================================

initialize_logging() {
    local fallback
    fallback="$(mktemp -t velorabot-installer.XXXXXX.log 2>/dev/null \
        || echo "/tmp/velorabot-installer.$$.log")"
    LOG_FILE="${fallback}"
    : 2>/dev/null > "${LOG_FILE}" || true
    chmod 600 "${LOG_FILE}" 2>/dev/null || true

    if [[ "$(id -u)" -eq 0 ]]; then
        local dir
        dir="$(dirname "${LOG_FILE_PRIMARY}")"
        if mkdir -p "${dir}" 2>/dev/null; then
            if [[ -w "${LOG_FILE_PRIMARY}" ]] || \
               touch "${LOG_FILE_PRIMARY}" 2>/dev/null; then
                LOG_FILE="${LOG_FILE_PRIMARY}"
                chmod 600 "${LOG_FILE}" 2>/dev/null || true
            fi
        fi
    fi
}

timestamp() { date '+%Y-%m-%d %H:%M:%S'; }

write_log() {
    local level="$1"; shift
    printf '[%s] [%s] %s\n' "$(timestamp)" "${level}" "$*" \
        >> "${LOG_FILE}" 2>/dev/null || true
}

log_info()    { printf '%b[INFO]%b %s\n' "${PURPLE_LIGHT}" "${NC}" "$*"; write_log "INFO" "$*"; }
log_success() { printf '%b[ OK ]%b %s\n' "${GREEN}"        "${NC}" "$*"; write_log "OK"   "$*"; }
log_warning() { printf '%b[WARN]%b %s\n' "${YELLOW}"       "${NC}" "$*" >&2; write_log "WARN" "$*"; }
log_error()   { printf '%b[FAIL]%b %s\n' "${RED}"          "${NC}" "$*" >&2; write_log "FAIL" "$*"; }
log_command() { printf '%b[CMD ]%b %s\n' "${DIM}"          "${NC}" "$*"; write_log "CMD" "$*"; }

die() {
    log_error "$*"
    printf '\n%bInstaller log:%b\n  %s\n' "${LAVENDER}" "${NC}" "${LOG_FILE}"
    exit 1
}

# ============================================================
# UI (Purple Gradient Banner & Responsive Exact Box Framing)
# ============================================================

_detect_term_cols() {
    if (( NON_INTERACTIVE == 1 )); then
        printf '%s' "60"
        return 0
    fi
    local cols=""
    if [[ -r /dev/tty ]]; then
        cols="$({ stty size < /dev/tty | awk '{print $2}'; } 2>/dev/null || true)"
    fi
    if [[ ! "${cols}" =~ ^[0-9]+$ ]] || (( cols <= 0 )); then
        cols="$(tput cols 2>/dev/null || true)"
    fi
    if [[ ! "${cols}" =~ ^[0-9]+$ ]] || (( cols <= 0 )); then
        cols="${COLUMNS:-80}"
    fi
    if [[ ! "${cols}" =~ ^[0-9]+$ ]] || (( cols <= 0 )); then
        cols=80
    fi
    printf '%s' "${cols}"
}

_ui_inner_width() {
    local cols inner
    cols="$(_detect_term_cols)"
    if (( cols >= 64 )); then
        inner=58
    else
        inner=$(( cols - 4 ))
        (( inner < 32 )) && inner=32
    fi
    printf '%s' "${inner}"
}

_ui_repeat() {
    local ch="$1"
    local count="$2"
    local out="" i=0
    (( count <= 0 )) && { printf '%s' ""; return 0; }
    while (( i < count )); do
        out+="${ch}"
        (( i++ )) || true
    done
    printf '%s' "${out}"
}

_ui_clip() {
    local text="$1"
    local max_len="$2"
    if (( max_len <= 0 )); then
        printf '%s' ""
        return 0
    fi
    if (( ${#text} <= max_len )); then
        printf '%s' "${text}"
        return 0
    fi
    if (( max_len <= 3 )); then
        printf '%s' "${text:0:${max_len}}"
        return 0
    fi
    printf '%s...' "${text:0:$(( max_len - 3 ))}"
}

_ui_box_top() {
    local inner="$1"
    local color="$2"
    printf '  %b╭%s╮%b\n' "${color}" "$(_ui_repeat '─' "${inner}")" "${NC}"
}

_ui_box_mid() {
    local inner="$1"
    local color="$2"
    printf '  %b├%s┤%b\n' "${color}" "$(_ui_repeat '─' "${inner}")" "${NC}"
}

_ui_box_bot() {
    local inner="$1"
    local color="$2"
    printf '  %b╰%s╯%b\n' "${color}" "$(_ui_repeat '─' "${inner}")" "${NC}"
}

_ui_box_empty() {
    local inner="$1"
    local color="$2"
    printf '  %b│%b%s%b│%b\n' "${color}" "${NC}" "$(_ui_repeat ' ' "${inner}")" "${color}" "${NC}"
}

_ui_box_center_raw() {
    local inner="$1"
    local bcolor="$2"
    local tcolor="$3"
    local text="$4"
    local vis_len="$5"
    local pad lpad rpad
    pad=$(( inner - vis_len ))
    (( pad < 0 )) && pad=0
    lpad=$(( pad / 2 ))
    rpad=$(( pad - lpad ))
    printf '  %b│%b%s%b%s%b%s%b│%b\n' \
        "${bcolor}" "${NC}" \
        "$(_ui_repeat ' ' "${lpad}")" \
        "${tcolor}" "${text}" "${NC}" \
        "$(_ui_repeat ' ' "${rpad}")" \
        "${bcolor}" "${NC}"
}

_ui_box_center() {
    local inner="$1"
    local bcolor="$2"
    local tcolor="$3"
    local text="$4"
    local clipped
    clipped="$(_ui_clip "${text}" $(( inner - 2 )))"
    _ui_box_center_raw "${inner}" "${bcolor}" "${tcolor}" "${clipped}" "${#clipped}"
}

_ui_box_left() {
    local inner="$1"
    local bcolor="$2"
    local tcolor="$3"
    local text="$4"
    local clipped rpad
    clipped="$(_ui_clip "${text}" $(( inner - 4 )))"
    rpad=$(( inner - 2 - ${#clipped} ))
    (( rpad < 0 )) && rpad=0
    printf '  %b│%b  %b%s%b%s%b│%b\n' \
        "${bcolor}" "${NC}" \
        "${tcolor}" "${clipped}" "${NC}" \
        "$(_ui_repeat ' ' "${rpad}")" \
        "${bcolor}" "${NC}"
}

_ui_box_kv() {
    local inner="$1"
    local bcolor="$2"
    local label="$3"
    local vcolor="$4"
    local val="$5"
    local key_w=18
    (( inner < 52 )) && key_w=13
    local lbl max_val vclipped kpad rpad
    lbl="$(_ui_clip "${label}" "${key_w}")"
    max_val=$(( inner - 2 - key_w - 3 - 2 ))
    (( max_val < 4 )) && max_val=4
    vclipped="$(_ui_clip "${val}" "${max_val}")"
    kpad=$(( key_w - ${#lbl} ))
    (( kpad < 0 )) && kpad=0
    rpad=$(( inner - 2 - key_w - 3 - ${#vclipped} ))
    (( rpad < 0 )) && rpad=0
    printf '  %b│%b  %s%s : %b%s%b%s%b│%b\n' \
        "${bcolor}" "${NC}" \
        "${lbl}" "$(_ui_repeat ' ' "${kpad}")" \
        "${vcolor}" "${vclipped}" "${NC}" \
        "$(_ui_repeat ' ' "${rpad}")" \
        "${bcolor}" "${NC}"
}

draw_line() {
    local inner
    inner="$(_ui_inner_width)"
    printf '  %b%s%b\n' "${PURPLE_DEEP}" "$(_ui_repeat '━' $(( inner + 2 )))" "${NC}"
}

draw_banner() {
    local inner
    inner="$(_ui_inner_width)"
    printf '\n'
    _ui_box_top "${inner}" "${PURPLE_DEEP}"
    if (( inner >= 54 )); then
        _ui_box_empty "${inner}" "${PURPLE_DEEP}"
        _ui_box_center_raw "${inner}" "${PURPLE_DEEP}" "${PURPLE_MAIN}${BOLD}"  '██╗   ██╗███████╗██╗      ██████╗ ██████╗  █████╗ ' 50
        _ui_box_center_raw "${inner}" "${PURPLE_DEEP}" "${PURPLE_LIGHT}${BOLD}" '██║   ██║██╔════╝██║     ██╔═══██╗██╔══██╗██╔══██╗' 50
        _ui_box_center_raw "${inner}" "${PURPLE_DEEP}" "${ORCHID}${BOLD}"       '██║   ██║█████╗  ██║     ██║   ██║██████╔╝███████║' 50
        _ui_box_center_raw "${inner}" "${PURPLE_DEEP}" "${PURPLE_LIGHT}${BOLD}" '╚██╗ ██╔╝██╔══╝  ██║     ██║   ██║██╔══██╗██╔══██║' 50
        _ui_box_center_raw "${inner}" "${PURPLE_DEEP}" "${PURPLE_MAIN}${BOLD}"  ' ╚████╔╝ ███████╗███████╗╚██████╔╝██║  ██║██║  ██║' 50
        _ui_box_center_raw "${inner}" "${PURPLE_DEEP}" "${PURPLE_DEEP}${BOLD}"  '  ╚═══╝  ╚══════╝╚══════╝ ╚═════╝ ╚═╝  ╚═╝╚═╝  ╚═╝' 50
        _ui_box_empty "${inner}" "${PURPLE_DEEP}"
        _ui_box_center "${inner}" "${PURPLE_DEEP}" "${LAVENDER}${BOLD}" 'B O T  |  Management & Installer CLI'
        _ui_box_center "${inner}" "${PURPLE_DEEP}" "${DIM}${LAVENDER}" 'github.com/navidmn56/VeloraBot | Purple Edition'
    else
        _ui_box_center "${inner}" "${PURPLE_DEEP}" "${ORCHID}${BOLD}" 'VELORABOT'
        _ui_box_center "${inner}" "${PURPLE_DEEP}" "${LAVENDER}" 'Management & Installer CLI'
        _ui_box_center "${inner}" "${PURPLE_DEEP}" "${DIM}${LAVENDER}" 'Purple Edition'
    fi
    _ui_box_bot "${inner}" "${PURPLE_DEEP}"
    printf '\n'
}

draw_header() {
    local inner
    inner="$(_ui_inner_width)"
    printf '\n'
    _ui_box_top "${inner}" "${PURPLE_MAIN}"
    _ui_box_left "${inner}" "${PURPLE_MAIN}" "${BOLD}${LAVENDER}" "> $1"
    _ui_box_bot "${inner}" "${PURPLE_MAIN}"
    printf '\n'
}

draw_step() {
    printf '\n'
    draw_line
    printf '  %b▸ %b%s%b\n' "${ORCHID}${BOLD}" "${WHITE}${BOLD}" "$1" "${NC}"
    draw_line
    printf '\n'
}

# ============================================================
# Cleanup / rollback
# ============================================================

cleanup_temp() {
    if [[ -n "${TEMP_ROOT}" && -d "${TEMP_ROOT}" ]]; then
        rm -rf -- "${TEMP_ROOT}"
    fi
}

rsync_excludes() {
    printf '%s\n' \
        '--exclude=/config.py' \
        '--exclude=/data/' \
        '--exclude=/.venv/' \
        '--exclude=/.venv.old/' \
        '--exclude=/.version' \
        '--exclude=/.git/' \
        '--exclude=/.env' \
        '--exclude=/*.log'
}

rsync_excludes_update() {
    printf '%s\n' \
        '--exclude=/data/' \
        '--exclude=/.venv/' \
        '--exclude=/.venv.old/' \
        '--exclude=/.version' \
        '--exclude=/.git/' \
        '--exclude=/.env' \
        '--exclude=/*.log'
}

restore_application_backup() {
    [[ "${BACKUP_READY}" -eq 1 ]] || return 1
    [[ -n "${BACKUP_DIR}" ]] || return 1
    [[ -f "${BACKUP_DIR}/application.tar.gz" ]] || return 1
    [[ -n "${TEMP_ROOT}" && -d "${TEMP_ROOT}" ]] || return 1   # fix #2

    local rollback_root="${TEMP_ROOT}/rollback"
    rm -rf -- "${rollback_root}"
    mkdir -p "${rollback_root}"

    log_info "Restoring application files from backup..."
    if ! tar -xzf "${BACKUP_DIR}/application.tar.gz" \
        -C "${rollback_root}" 2>>"${LOG_FILE}"; then
        log_error "Failed to extract backup archive."
        return 1
    fi

    if [[ ! -f "${rollback_root}/main.py" ]]; then
        log_error "Backup archive is incomplete (main.py missing)."
        return 1
    fi

    mkdir -p "${INSTALL_DIR}"

    local excludes=()
    while IFS= read -r line; do excludes+=("${line}"); done < <(rsync_excludes)

    rsync -a --delete "${excludes[@]}" \
        "${rollback_root}/" "${INSTALL_DIR}/"

    # ─── FIX #2: restore config.py as well (rsync excludes it) ───
    if [[ -f "${rollback_root}/config.py" ]]; then
        cp -a "${rollback_root}/config.py" "${CONFIG_FILE}"
        chmod 600 "${CONFIG_FILE}"
        log_info "config.py restored from backup."
    fi

    if [[ -f "${BACKUP_DIR}/data.tar.gz" ]]; then
        log_info "Restoring data/ from backup..."
        if ! tar -xzf "${BACKUP_DIR}/data.tar.gz" \
            -C "${INSTALL_DIR}" 2>>"${LOG_FILE}"; then
            log_warning "Could not restore data/ from backup."
        fi
    fi

    # Restore full ownership and permissions safely (no die inside rollback trap)
    mkdir -p "${DATA_DIR}" "${DATA_DIR}/logs" "${DATA_DIR}/backups" 2>/dev/null || true
    touch "${DATA_DIR}/logs/debug.log" 2>/dev/null || true
    chown -R "${SERVICE_USER}:${SERVICE_GROUP}" "${INSTALL_DIR}" 2>/dev/null || true
    chmod 755 "${INSTALL_DIR}" 2>/dev/null || true
    [[ -f "${CONFIG_FILE}" ]] && chmod 600 "${CONFIG_FILE}" 2>/dev/null || true
    [[ -f "${VERSION_FILE}" ]] && chmod 644 "${VERSION_FILE}" 2>/dev/null || true
    if [[ -d "${DATA_DIR}" ]]; then
        find "${DATA_DIR}" -type d -exec chmod 750 {} + 2>/dev/null || true
        find "${DATA_DIR}" -type f -exec chmod 640 {} + 2>/dev/null || true
    fi

    if [[ "${SERVICE_BACKUP_EXISTS}" -eq 1 && -f "${BACKUP_DIR}/service" ]]; then
        cp -a "${BACKUP_DIR}/service" "${SERVICE_FILE}"
    fi

    systemctl daemon-reload >/dev/null 2>&1 || true
    return 0
}

rollback_update() {
    log_warning "Attempting to roll back the failed update..."

    if ! restore_application_backup; then
        log_error "Application rollback failed."
        return 1
    fi

    # ─── FIX #3: prefer .venv.old, then pinned freeze, then reqs ───
    if [[ -d "${VENV_DIR}.old" ]]; then
        log_info "Restoring previous virtual environment (.venv.old)..."
        rm -rf -- "${VENV_DIR}"
        mv -- "${VENV_DIR}.old" "${VENV_DIR}"
    elif [[ -f "${BACKUP_DIR}/freeze.txt" && -x "${VENV_DIR}/bin/python" ]]; then
        log_info "Restoring previous Python dependencies (pinned freeze)..."
        if ! "${VENV_DIR}/bin/python" -m pip install \
            --force-reinstall --no-deps \
            -r "${BACKUP_DIR}/freeze.txt" >>"${LOG_FILE}" 2>&1; then
            log_warning "Previous Python dependencies could not be fully restored."
        fi
    elif [[ -f "${BACKUP_DIR}/requirements.txt" && -x "${VENV_DIR}/bin/python" ]]; then
        log_info "Restoring previous Python dependencies (requirements.txt)..."
        if ! "${VENV_DIR}/bin/python" -m pip install \
            -r "${BACKUP_DIR}/requirements.txt" >>"${LOG_FILE}" 2>&1; then
            log_warning "Previous Python dependencies could not be fully restored."
        fi
    fi

    systemctl daemon-reload >/dev/null 2>&1 || true
    log_success "Application rollback completed."
    return 0
}

on_exit() {
    local exit_code=$?

    # ─── FIX #8: don't let Ctrl+C interrupt rollback ───
    trap '' INT TERM

    if [[ -n "${STTY_SAVED_STATE}" ]]; then
        stty "${STTY_SAVED_STATE}" < /dev/tty 2>/dev/null || \
            stty echo < /dev/tty 2>/dev/null || true
        STTY_SAVED_STATE=""
    fi

    if (( exit_code != 0 )) && \
       (( UPDATE_IN_PROGRESS == 1 )) && \
       (( BACKUP_READY == 1 )); then

        printf '\n'
        log_error "The update failed with exit code ${exit_code}."

        if rollback_update; then
            if (( SERVICE_WAS_ACTIVE == 1 )); then
                log_info "Starting the previous service version..."
                systemctl start "${SERVICE_NAME}" >/dev/null 2>&1 || true
            fi
            log_warning "The previous application version has been restored."
        else
            log_error "Automatic rollback was not fully successful."
            log_error "Manual recovery may be required."
        fi
    fi

    # ─── FIX #8: if installer stopped the service and no rollback ran, restart it ───
    if (( exit_code != 0 )) && (( UPDATE_IN_PROGRESS == 0 )) && \
       (( SERVICE_WAS_ACTIVE == 1 )) && ! service_is_active 2>/dev/null; then
        log_warning "Restarting ${SERVICE_NAME} that the installer had stopped..."
        systemctl start "${SERVICE_NAME}" >/dev/null 2>&1 || true
    fi

    close_tty
    cleanup_temp
    { exec 9>&-; } 2>/dev/null || true
    exit "${exit_code}"
}

trap on_exit EXIT
trap '' HUP

# ============================================================
# Input helpers (FD 3)
# ============================================================

read_tty() {
    local _rt_prompt="$1"
    local _rt_target="$2"
    local _rt_value=""

    if (( NON_INTERACTIVE == 1 )); then
        return 1
    fi

    printf '%s' "${_rt_prompt}" > /dev/tty

    if ! IFS= read -r _rt_value <&3; then
        return 1
    fi

    # Strip carriage return if present (fixes terminal/SSH CRLF issues)
    _rt_value="${_rt_value%$'\r'}"

    printf -v "${_rt_target}" '%s' "${_rt_value}"
}

read_secret_tty() {
    local _rs_prompt="$1"
    local _rs_target="$2"
    local _rs_value=""
    local _rs_stty_state=""
    local _rs_rc=0

    printf '%s' "${_rs_prompt}" > /dev/tty

    _rs_stty_state="$(stty -g < /dev/tty 2>/dev/null || true)"
    STTY_SAVED_STATE="${_rs_stty_state}"
    stty -echo < /dev/tty 2>/dev/null || true

    IFS= read -r _rs_value <&3 || _rs_rc=1

    if [[ -n "${_rs_stty_state}" ]]; then
        stty "${_rs_stty_state}" < /dev/tty 2>/dev/null || true
    else
        stty echo < /dev/tty 2>/dev/null || true
    fi
    STTY_SAVED_STATE=""
    printf '\n' > /dev/tty

    (( _rs_rc == 0 )) || return 1

    # Strip carriage return if present
    _rs_value="${_rs_value%$'\r'}"

    printf -v "${_rs_target}" '%s' "${_rs_value}"
}

ask_yes_no() {
    local prompt="$1"
    local default="$2"
    local answer=""

    if (( NON_INTERACTIVE == 1 )); then
        if (( ASSUME_YES == 1 )) && [[ "${prompt}" == *"Update VeloraBot"* ]]; then
            log_info "Auto-confirming (${prompt}) -> y"
            return 0
        fi
        log_warning "Non-interactive mode: declining (${prompt})"
        return 1
    fi

    while true; do
        if ! read_tty "${prompt}" answer; then
            return 1
        fi

        answer="${answer,,}"
        [[ -z "${answer}" ]] && answer="${default}"

        case "${answer}" in
            y|yes) return 0 ;;
            n|no)  return 1 ;;
            *)     log_warning "Please answer yes or no." ;;
        esac
    done
}

# ============================================================
# Arguments
# ============================================================

show_help() {
    cat <<EOF
VeloraBot Installer / Management CLI (Purple Edition)

Quick launch (Sanaei-style):
  bash <(curl -Ls https://raw.githubusercontent.com/${REPO_FULL}/${BRANCH}/install.sh)

Installed shortcut commands:
  velorabot                         # Open interactive management panel
  velorabot install                 # Fresh install
  velorabot update                  # Update to latest version
  velorabot config                  # Edit config.py keys (local)
  velorabot repair                  # Repair environment
  velorabot backup                  # Create encrypted Setup Link (source)
  velorabot restore [URL#PASS]      # Restore from Setup Link (target)
  velorabot start|stop|restart      # Manage systemd service
  velorabot status                  # Show service status
  velorabot logs                    # Follow live service logs

Flags (automation & backward compatibility):
  --install | --update | --force-update | --skip-config
  --non-interactive | --yes (-y) | --repair
  --backup-link | --create-setup-link | --restore [URL#PASS] | --help (-h)

Source:
  ${REPO_URL} (branch: ${BRANCH})
EOF
}

parse_arguments() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --install|install)                      SCRIPT_MODE="install" ;;
            --update|update)                        SCRIPT_MODE="update" ;;
            --force-update)                         FORCE_UPDATE=1 ;;
            --skip-config)                          SKIP_CONFIG=1 ;;
            --non-interactive)                      NON_INTERACTIVE=1 ;;
            --yes|-y)                               ASSUME_YES=1; NON_INTERACTIVE=1 ;;
            --repair|repair)                        REPAIR_ONLY=1 ;;
            --backup-link|--create-setup-link|backup) SCRIPT_MODE="backup-link" ;;
            config)                                 SCRIPT_MODE="config" ;;
            start|stop|restart|status|log|logs)     SCRIPT_MODE="svc-$1" ;;
            --restore|restore)
                SCRIPT_MODE="restore"
                if [[ -n "${2:-}" && "${2:0:1}" != "-" ]]; then
                    RESTORE_LINK="$2"
                    shift
                fi
                ;;
            --help|-h|help)                         show_help; exit 0 ;;
            *)                                      die "Unknown argument: $1" ;;
        esac
        shift
    done
}

# ============================================================
# Environment checks
# ============================================================

check_root() {
    if [[ "$(id -u)" -ne 0 ]]; then
        die "This installer must be run as root."
    fi
    log_success "Running with root privileges."
}

acquire_lock() {
    local lock_file="/var/lock/velorabot-installer.lock"
    mkdir -p /var/lock 2>/dev/null || true
    exec 9>>"${lock_file}"
    if ! flock -w 15 9; then
        local holder=""
        if [[ -s "${lock_file}" ]]; then
            holder="$(tr '\n' ' ' < "${lock_file}" 2>/dev/null | sed 's/[[:space:]]*$//' || true)"
        fi
        if [[ -n "${holder}" ]]; then
            die "Another VeloraBot installer instance is already running. (holder: ${holder})"
        fi
        die "Another VeloraBot installer instance is already running."
    fi
    printf 'pid=%s mode=%s\n' "$$" "${SCRIPT_MODE}" > "${lock_file}" 2>/dev/null || true
}

# ─── FIX (RB): preflight ───
preflight_checks() {
    if [[ ! -d /run/systemd/system ]]; then
        die "systemd is required (OpenVZ/WSL/containers without systemd are unsupported)."
    fi
    local free_mb
    free_mb="$(df -Pm "$(dirname "${INSTALL_DIR}")" | awk 'NR==2 {print $4}')"
    if [[ -n "${free_mb}" ]] && (( free_mb < 1024 )); then
        die "At least 1 GB free space is required (found ${free_mb} MB)."
    fi
}

check_operating_system() {
    [[ -f /etc/os-release ]] || die "Cannot detect the operating system."
    # shellcheck disable=SC1091
    source /etc/os-release

    printf 'Operating System : %s\n' "${PRETTY_NAME:-Unknown}"
    printf 'Architecture     : %s\n' "$(uname -m)"
    printf 'Kernel           : %s\n' "$(uname -r)"
    printf '\n'

    local id="${ID:-}"
    local id_like="${ID_LIKE:-}"

    if [[ "${id}" == "debian" || "${id}" == "ubuntu" || \
          "${id_like}" == *"debian"* || "${id_like}" == *"ubuntu"* ]]; then
        log_success "Detected an apt-based distribution."
        return 0
    fi

    log_warning "This installer is designed for apt-based distributions."
    log_warning "Detected: ${PRETTY_NAME:-Unknown}"

    if (( NON_INTERACTIVE == 1 )); then
        die "Unsupported operating system for automated update: ${PRETTY_NAME:-Unknown}"
    fi

    if ! ask_yes_no "Continue anyway? [y/N]: " "n"; then
        exit 0
    fi
}

# ─── FIX (RB): apt retry wrapper ───
apt_retry() {
    local attempt
    for attempt in 1 2 3; do
        if apt-get -o DPkg::Lock::Timeout=120 -o Acquire::Retries=3 "$@"; then
            return 0
        fi
        log_warning "apt-get ${1:-?} failed (attempt ${attempt}/3); retrying in 10s..."
        sleep 10
    done
    return 1
}

install_system_dependencies() {
    draw_step "Installing System Dependencies"
    export DEBIAN_FRONTEND=noninteractive

    log_command "apt-get update"
    apt_retry update -qq || log_warning "apt update failed; using cached indexes"

    log_command "Installing required packages"
    apt_retry install -y -qq \
        ca-certificates curl unzip rsync openssl sudo \
        python3 python3-pip \
        python3-venv python3-dev build-essential libssl-dev libffi-dev \
        libjpeg-dev zlib1g-dev \
        || die "Package installation failed."

    for cmd in python3 curl unzip rsync openssl; do
        command -v "${cmd}" >/dev/null 2>&1 || die "${cmd} is not available."
    done

    log_success "System dependencies are installed."
}

# ─── FIX (RB): ensure venv module works for chosen interpreter ───
ensure_python_venv_support() {
    if "${PYTHON_BIN}" -c 'import venv, ensurepip' 2>/dev/null; then
        return 0
    fi
    local pkg="${PYTHON_BIN}-venv"
    [[ "${PYTHON_BIN}" == "python3" ]] && pkg="python3-venv"
    log_info "Installing ${pkg} so ${PYTHON_BIN} can create venvs..."
    apt_retry install -y -qq "${pkg}" >/dev/null 2>&1 || true
    if ! "${PYTHON_BIN}" -c 'import venv, ensurepip' 2>/dev/null; then
        die "Python venv support is missing for ${PYTHON_BIN}."
    fi
}

ensure_modern_python() {
    local py candidate=""

    log_info "Searching for Python ${REQUIRED_PYTHON_MAJOR}.${REQUIRED_PYTHON_MINOR}+ (preferring 3.13/3.12/3.11)..."
    # ─── FIX (RB#3): prefer 3.13/3.12/3.11 first (wheels) then 3.14 ───
    for py in python3.13 python3.12 python3.11 python3.14; do
        if command -v "${py}" >/dev/null 2>&1; then
            if "${py}" -c \
                "import sys; raise SystemExit(0 if sys.version_info >= (${REQUIRED_PYTHON_MAJOR},${REQUIRED_PYTHON_MINOR}) else 1)" \
                2>/dev/null; then
                candidate="${py}"
                log_success "Found installed ${py} ($(${py} --version 2>&1))"
                break
            fi
        fi
    done

    if [[ -z "${candidate}" ]]; then
        if command -v python3 >/dev/null 2>&1 && \
           python3 -c \
               "import sys; raise SystemExit(0 if sys.version_info >= (${REQUIRED_PYTHON_MAJOR},${REQUIRED_PYTHON_MINOR}) else 1)" \
               2>/dev/null; then
            candidate="python3"
            log_success "Using default python3 ($(python3 --version 2>&1))"
        fi
    fi

    if [[ -z "${candidate}" ]]; then
        log_warning "No Python ${REQUIRED_PYTHON_MAJOR}.${REQUIRED_PYTHON_MINOR}+ found. Attempting installation..."

        if [[ "${ID:-}" == "ubuntu" ]]; then
            apt_retry install -y -qq software-properties-common gnupg ca-certificates 2>/dev/null || true
            if command -v add-apt-repository >/dev/null 2>&1; then
                log_info "Adding deadsnakes PPA..."
                add-apt-repository -y ppa:deadsnakes/ppa >/dev/null 2>&1 || true
                apt_retry update -qq 2>/dev/null || true
            fi
        fi

        local ver minor
        for ver in 3.13 3.12 3.11 3.14; do
            minor="${ver#3.}"
            log_info "Attempting to install python${ver}..."
            apt_retry install -y -qq \
                "python${ver}" "python${ver}-venv" "python${ver}-dev" 2>&1 | \
                tee -a "${LOG_FILE}" || true
            if command -v "python${ver}" >/dev/null 2>&1 && \
               "python${ver}" -c "import sys; raise SystemExit(0 if sys.version_info >= (3,${minor}) else 1)" 2>/dev/null; then
                candidate="python${ver}"
                log_success "Python ${ver} installed successfully!"
                break
            fi
        done
    fi

    if [[ -z "${candidate}" ]]; then
        die "Could not install Python ${REQUIRED_PYTHON_MAJOR}.${REQUIRED_PYTHON_MINOR}+. Install it manually and re-run the installer."
    fi

    PYTHON_BIN="${candidate}"
    log_success "Using ${PYTHON_BIN} ($("${PYTHON_BIN}" --version 2>&1))"
}

check_python_version() {
    local version
    version="$("${PYTHON_BIN}" -c 'import sys; print(".".join(map(str, sys.version_info[:2])))')"
    printf 'Python version: %s\n' "${version}"

    if ! "${PYTHON_BIN}" -c \
        "import sys; raise SystemExit(0 if sys.version_info >= (${REQUIRED_PYTHON_MAJOR},${REQUIRED_PYTHON_MINOR}) else 1)"; then
        die "VeloraBot requires Python ${REQUIRED_PYTHON_MAJOR}.${REQUIRED_PYTHON_MINOR} or newer."
    fi
    log_success "Python version is supported."
}

check_github_connectivity() {
    draw_step "Checking GitHub Connectivity"
    if curl --fail --silent --show-error --location \
        --connect-timeout 10 --max-time 30 \
        "https://github.com" >/dev/null; then
        log_success "GitHub is reachable."
    else
        die "Unable to connect to GitHub."
    fi
}

# ============================================================
# GitHub main branch
# ============================================================

fetch_latest_commit_api() {
    draw_step "Checking Latest GitHub Commit (${BRANCH})"
    local metadata_file="${TEMP_ROOT}/commit.json"

    log_info "Requesting latest commit information from GitHub API..."

    if ! curl --fail --silent --show-error --location \
        --retry 4 --retry-delay 2 \
        --connect-timeout 15 --max-time 60 \
        -H "Accept: application/vnd.github+json" \
        -H "X-GitHub-Api-Version: 2022-11-28" \
        "${COMMITS_API}" -o "${metadata_file}" 2>>"${LOG_FILE}"; then
        return 1
    fi

    local parsed
    parsed="$(
        "${PYTHON_BIN}" - "${metadata_file}" <<'PY'
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        data = json.load(f)
except Exception as e:
    print(f"API JSON error: {e}", file=sys.stderr)
    raise SystemExit(1)
if isinstance(data, dict) and data.get("message"):
    print(f"GitHub API error: {data['message']}", file=sys.stderr)
    raise SystemExit(1)
sha = data.get("sha", "") if isinstance(data, dict) else ""
if not sha:
    raise SystemExit("No SHA.")
commit = data.get("commit", {}) or {}
author = commit.get("author", {}) or {}
print(sha)
print(author.get("date", ""))
PY
    )" || return 1

    LATEST_COMMIT_SHA="$(printf '%s\n' "${parsed}" | sed -n '1p')"
    LATEST_COMMIT_DATE="$(printf '%s\n' "${parsed}" | sed -n '2p')"
    [[ -n "${LATEST_COMMIT_SHA}" ]] || return 1

    LATEST_VERSION="${LATEST_COMMIT_SHA:0:12}"
    printf '\nLatest commit : %s\n' "${LATEST_VERSION}"
    printf 'Commit date   : %s\n\n' "${LATEST_COMMIT_DATE}"
    log_success "Latest commit detected (via GitHub API)."
    return 0
}

# ─── FIX (RB#4): fallback when API rate-limits us ───
fetch_latest_commit_from_zip() {
    log_warning "GitHub API unavailable; resolving the commit from the branch archive..."
    local z="${TEMP_ROOT}/branch.zip"
    curl --fail --silent --show-error --location \
        --retry 4 --retry-delay 2 \
        --connect-timeout 15 --max-time 300 \
        "https://codeload.github.com/${REPO_FULL}/zip/refs/heads/${BRANCH}" \
        -o "${z}" 2>>"${LOG_FILE}" || return 1
    LATEST_COMMIT_SHA="$(unzip -z "${z}" 2>/dev/null \
        | grep -Eo '^[0-9a-f]{40}' | head -n1 || true)"
    [[ -n "${LATEST_COMMIT_SHA}" ]] || return 1
    LATEST_VERSION="${LATEST_COMMIT_SHA:0:12}"
    LATEST_COMMIT_DATE="unknown"
    printf '\nLatest commit : %s\n\n' "${LATEST_VERSION}"
    log_success "Latest commit detected (via zip comment)."
    return 0
}

fetch_latest_commit() {
    fetch_latest_commit_api && return 0
    fetch_latest_commit_from_zip && return 0
    die "Could not determine the latest commit (API and archive both failed)."
}

download_latest_commit() {
    draw_step "Downloading ${BRANCH} branch"
    local archive="${TEMP_ROOT}/main.zip"
    local extract_dir="${TEMP_ROOT}/main"
    mkdir -p "${extract_dir}"

    local zip_url="https://codeload.github.com/${REPO_FULL}/zip/${LATEST_COMMIT_SHA}"

    log_info "Downloading commit ${LATEST_VERSION}..."
    log_command "curl ${zip_url}"

    curl --fail --silent --show-error --location \
        --retry 4 --retry-delay 2 \
        --connect-timeout 15 --max-time 300 \
        "${zip_url}" -o "${archive}"

    [[ -s "${archive}" ]] || die "The downloaded archive is empty."

    log_info "Extracting archive..."
    rm -rf -- "${extract_dir}"
    mkdir -p "${extract_dir}"

    if ! unzip -q "${archive}" -d "${extract_dir}"; then
        die "Failed to extract the archive."
    fi

    RELEASE_ROOT=""
    while IFS= read -r -d '' directory; do
        if [[ -f "${directory}/main.py" && \
              -f "${directory}/requirements.txt" ]]; then
            RELEASE_ROOT="${directory}"
            break
        fi
    done < <(find "${extract_dir}" -mindepth 1 -maxdepth 2 -type d -print0)

    [[ -n "${RELEASE_ROOT}" ]] || \
        die "Invalid structure. main.py and requirements.txt were not found."

    log_success "${BRANCH} branch extracted successfully."
}

validate_release_for_install() {
    [[ -f "${RELEASE_ROOT}/main.py" ]] || die "main.py is missing from the release."
    [[ -f "${RELEASE_ROOT}/requirements.txt" ]] || die "requirements.txt is missing."
    [[ -f "${RELEASE_ROOT}/config.py" ]] || die "config.py is missing from the release."
    log_success "Release structure is valid for installation."
}

validate_release_for_update() {
    [[ -f "${RELEASE_ROOT}/main.py" ]] || die "main.py is missing from the release."
    [[ -f "${RELEASE_ROOT}/requirements.txt" ]] || die "requirements.txt is missing."
    log_success "Release structure is valid for update."
}

# ============================================================
# Version
# ============================================================

read_current_version() {
    if [[ -f "${VERSION_FILE}" ]]; then
        CURRENT_VERSION="$(tr -d '\r\n' < "${VERSION_FILE}")"
        [[ -n "${CURRENT_VERSION}" ]] || CURRENT_VERSION="unknown"
    else
        CURRENT_VERSION="unknown"
    fi
}

write_version_file() {
    printf '%s\n' "${LATEST_VERSION}" > "${VERSION_FILE}"
    chown "${SERVICE_USER}:${SERVICE_GROUP}" "${VERSION_FILE}" 2>/dev/null || true
    chmod 644 "${VERSION_FILE}"
}

versions_equal() { [[ "$1" == "$2" ]]; }

# ============================================================
# Backup
# ============================================================

prune_old_backups() {
    [[ -d "${BACKUP_ROOT}" ]] || return 0
    local dirs
    mapfile -t dirs < <(
        find "${BACKUP_ROOT}" -mindepth 1 -maxdepth 1 -type d \
            -printf '%T@ %p\n' 2>/dev/null \
            | sort -rn | awk -v k="${BACKUP_KEEP}" 'NR>k {print $2}'
    )
    local d
    for d in "${dirs[@]}"; do
        [[ -n "${d}" ]] || continue
        log_info "Pruning old backup: ${d}"
        rm -rf -- "${d}"
    done
}

create_backup() {
    local ts
    ts="$(date '+%Y%m%d_%H%M%S')"
    BACKUP_DIR="${BACKUP_ROOT}/${ts}_from-${CURRENT_VERSION}_to-${LATEST_VERSION}"
    mkdir -p "${BACKUP_ROOT}" "${BACKUP_DIR}"
    chmod 700 "${BACKUP_ROOT}" 2>/dev/null || true
    chmod 700 "${BACKUP_DIR}"

    draw_step "Creating Update Backup"

    log_info "Backing up application source (excluding data/, .venv*, *.log)..."
    tar -czf "${BACKUP_DIR}/application.tar.gz" \
        --exclude='./.venv' \
        --exclude='./.venv.old' \
        --exclude='./data' \
        --exclude='./.git' \
        --exclude='./*.log' \
        -C "${INSTALL_DIR}" . 2>>"${LOG_FILE}" || {
        log_error "Failed to create application backup."
        return 1
    }

    if [[ -d "${DATA_DIR}" ]]; then
        log_info "Backing up data/ ..."
        tar -czf "${BACKUP_DIR}/data.tar.gz" \
            -C "${INSTALL_DIR}" data 2>>"${LOG_FILE}" || {
            log_error "Failed to back up data/."
            return 1
        }
    fi

    if [[ -f "${INSTALL_DIR}/requirements.txt" ]]; then
        cp -a "${INSTALL_DIR}/requirements.txt" "${BACKUP_DIR}/requirements.txt"
    fi

    if [[ -x "${VENV_DIR}/bin/python" ]]; then
        "${VENV_DIR}/bin/python" -m pip freeze \
            > "${BACKUP_DIR}/freeze.txt" 2>/dev/null || true
    fi

    if [[ -f "${SERVICE_FILE}" ]]; then
        cp -a "${SERVICE_FILE}" "${BACKUP_DIR}/service"
        SERVICE_BACKUP_EXISTS=1
    else
        SERVICE_BACKUP_EXISTS=0
    fi

    chmod 600 "${BACKUP_DIR}"/*.tar.gz 2>/dev/null || true
    chmod 600 "${BACKUP_DIR}/requirements.txt" 2>/dev/null || true
    chmod 600 "${BACKUP_DIR}/freeze.txt" 2>/dev/null || true
    chmod 600 "${BACKUP_DIR}/service" 2>/dev/null || true

    BACKUP_READY=1
    log_success "Backup created: ${BACKUP_DIR}"

    prune_old_backups
}

# ============================================================
# Service management
# ============================================================

service_is_active() { systemctl is-active --quiet "${SERVICE_NAME}"; }

# ─── FIX #8: don't reset SERVICE_WAS_ACTIVE on every call ───
stop_service_if_active() {
    if service_is_active; then
        SERVICE_WAS_ACTIVE=1
    fi

    log_info "Stopping ${SERVICE_NAME} (if present)..."

    systemctl stop "${SERVICE_NAME}" >/dev/null 2>&1 || true

    local i=0
    while (( i < 15 )) && service_is_active; do
        sleep 1
        (( i++ )) || true
    done

    if service_is_active; then
        log_warning "Service did not stop cleanly, sending SIGKILL..."
        systemctl kill -s SIGKILL "${SERVICE_NAME}" >/dev/null 2>&1 || true
        sleep 2
    fi

    # FIX #10: no mask — it fights unit-file writes
    systemctl reset-failed "${SERVICE_NAME}" >/dev/null 2>&1 || true

    if service_is_active; then
        log_error "❌ Failed to stop ${SERVICE_NAME}!"
        return 1
    fi

    log_success "${SERVICE_NAME} stopped."
    return 0
}

# FIX #10: kept as a no-op for source compatibility
unmask_service_after_update() {
    return 0
}

# ─── FIX (RB#6): strict service-user creation ───
ensure_service_user() {
    if ! getent group "${SERVICE_GROUP}" >/dev/null 2>&1; then
        groupadd --system "${SERVICE_GROUP}" 2>/dev/null || true
    fi
    if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
        useradd --system \
            --gid "${SERVICE_GROUP}" \
            --shell /usr/sbin/nologin \
            --home-dir "${INSTALL_DIR}" \
            --no-create-home \
            "${SERVICE_USER}" 2>/dev/null || true
    fi
    id -u "${SERVICE_USER}" >/dev/null 2>&1 \
        || die "Could not create service user ${SERVICE_USER}."
}

fix_permissions() {
    ensure_service_user

    local parent_dir
    parent_dir="$(dirname "${INSTALL_DIR}")"
    if [[ -d "${parent_dir}" ]]; then
        chmod a+rx "${parent_dir}" 2>/dev/null || true
    fi

    # Pre-create runtime directories and debug log file before applying ownership
    mkdir -p "${DATA_DIR}" "${DATA_DIR}/logs" "${DATA_DIR}/backups"
    touch "${DATA_DIR}/logs/debug.log"

    chown -R "${SERVICE_USER}:${SERVICE_GROUP}" "${INSTALL_DIR}" \
        || die "chown failed on ${INSTALL_DIR}"
    chmod 755 "${INSTALL_DIR}" 2>/dev/null || true
    [[ -f "${CONFIG_FILE}" ]] && chmod 600 "${CONFIG_FILE}" 2>/dev/null || true
    [[ -f "${VERSION_FILE}" ]] && chmod 644 "${VERSION_FILE}" 2>/dev/null || true

    find "${DATA_DIR}" -type d -exec chmod 750 {} + 2>/dev/null || true
    find "${DATA_DIR}" -type f -exec chmod 640 {} + 2>/dev/null || true

    find "${INSTALL_DIR}" -maxdepth 1 -type f -name '*.log' \
        -exec chown "${SERVICE_USER}:${SERVICE_GROUP}" {} + 2>/dev/null || true
    find "${INSTALL_DIR}" -maxdepth 1 -type f -name '*.log' \
        -exec chmod 640 {} + 2>/dev/null || true

    mkdir -p "$(dirname "${UPDATER_LOG_FILE}")" 2>/dev/null || true
    if [[ ! -f "${UPDATER_LOG_FILE}" ]]; then
        touch "${UPDATER_LOG_FILE}" 2>/dev/null || true
    fi
    if [[ -f "${UPDATER_LOG_FILE}" ]]; then
        chown "root:${SERVICE_GROUP}" "${UPDATER_LOG_FILE}" 2>/dev/null || true
        chmod 640 "${UPDATER_LOG_FILE}" 2>/dev/null || true
    fi

    # Active write self-test as the dedicated service user
    local test_cmd="test -w '${DATA_DIR}' && test -w '${DATA_DIR}/logs' && test -w '${DATA_DIR}/logs/debug.log'"
    local write_ok=0
    if command -v runuser >/dev/null 2>&1; then
        runuser -u "${SERVICE_USER}" -- sh -c "${test_cmd}" 2>/dev/null && write_ok=1
    else
        su -s /bin/sh "${SERVICE_USER}" -c "${test_cmd}" 2>/dev/null && write_ok=1
    fi

    if (( write_ok == 0 )); then
        log_error "Write permission check FAILED for user '${SERVICE_USER}' on ${DATA_DIR}/logs/debug.log"
        ls -ld "${parent_dir}" "${INSTALL_DIR}" "${DATA_DIR}" "${DATA_DIR}/logs" "${DATA_DIR}/logs/debug.log" >&2 || true
        die "Service user '${SERVICE_USER}' cannot write to data/logs/debug.log. Check filesystem mount flags/ACLs."
    fi
    log_success "Permissions verified: '${SERVICE_USER}' can write to data/ and data/logs/debug.log."
}

write_service_file() {
    local desired
    desired="$(cat <<EOF
[Unit]
Description=VeloraBot Telegram Bot
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
User=${SERVICE_USER}
Group=${SERVICE_GROUP}
WorkingDirectory=${INSTALL_DIR}
UMask=0027
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=${VENV_DIR}/bin/python ${INSTALL_DIR}/main.py
Restart=always
RestartSec=5
TimeoutStopSec=30
LimitNOFILE=65535

NoNewPrivileges=no
ProtectSystem=full
ReadWritePaths=${INSTALL_DIR} ${DATA_DIR} ${DATA_DIR}/logs ${DATA_DIR}/backups
ProtectHome=no
PrivateTmp=yes
PrivateDevices=no
ProtectKernelTunables=no
ProtectKernelModules=no
ProtectControlGroups=no
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
RestrictNamespaces=no
LockPersonality=no
RestrictRealtime=no
SystemCallArchitectures=native

AmbientCapabilities=CAP_NET_RAW

[Install]
WantedBy=multi-user.target
EOF
)"

    local current=""
    [[ -f "${SERVICE_FILE}" ]] && current="$(cat "${SERVICE_FILE}")"

    if [[ "${current}" != "${desired}" ]]; then
        printf '%s\n' "${desired}" > "${SERVICE_FILE}"
        chmod 644 "${SERVICE_FILE}"
        systemctl daemon-reload
        log_info "systemd unit file updated (overwriting previous version)."
    else
        log_info "systemd unit file unchanged."
    fi

    systemctl enable "${SERVICE_NAME}" >/dev/null 2>&1 || true
    mkdir -p "${SERVICE_OVERRIDE_DIR}" 2>/dev/null || true

    # Warn if a stale drop-in override could block write access or switch User
    if [[ -d "${SERVICE_OVERRIDE_DIR}" ]]; then
        local ov_file
        while IFS= read -r -d '' ov_file; do
            if grep -qE '^[[:space:]]*ProtectSystem=strict' "${ov_file}" 2>/dev/null; then
                log_warning "Drop-in override ${ov_file} sets ProtectSystem=strict — this may block log/data writes!"
            fi
            if grep -qE '^[[:space:]]*User=' "${ov_file}" 2>/dev/null; then
                local ov_user
                ov_user="$(grep -E '^[[:space:]]*User=' "${ov_file}" 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d '[:space:]')"
                if [[ -n "${ov_user}" && "${ov_user}" != "${SERVICE_USER}" ]]; then
                    log_warning "Drop-in override ${ov_file} overrides User=${ov_user} (expected ${SERVICE_USER})!"
                fi
            fi
        done < <(find "${SERVICE_OVERRIDE_DIR}" -maxdepth 1 -type f -name '*.conf' -print0 2>/dev/null)
    fi
}

install_cli_shortcut() {
    local src=""
    if [[ -f "${INSTALL_DIR}/install.sh" ]]; then
        src="${INSTALL_DIR}/install.sh"
    elif [[ -n "${RELEASE_ROOT:-}" && -f "${RELEASE_ROOT}/install.sh" ]]; then
        src="${RELEASE_ROOT}/install.sh"
    elif [[ -f "$0" && "$0" != /dev/fd/* ]]; then
        src="$0"
    fi

    if [[ -z "${src}" ]]; then
        log_warning "Could not locate install.sh source to install ${CLI_BIN} shortcut."
        return 0
    fi

    local cli_dir cli_tmp
    cli_dir="$(dirname "${CLI_BIN}")"
    mkdir -p "${cli_dir}" 2>/dev/null || true
    cli_tmp="$(mktemp "${CLI_BIN}.XXXXXX.tmp" 2>/dev/null || true)"

    if [[ -n "${cli_tmp}" ]] && cp -f "${src}" "${cli_tmp}" 2>/dev/null; then
        chown root:root "${cli_tmp}" 2>/dev/null || true
        chmod 755 "${cli_tmp}" 2>/dev/null || true
        if mv -f "${cli_tmp}" "${CLI_BIN}" 2>/dev/null; then
            ln -sf "${CLI_BIN}" "${CLI_ALIAS}" 2>/dev/null || true
            log_success "CLI shortcut installed: velorabot (alias: velora)"
        else
            rm -f "${cli_tmp}" 2>/dev/null || true
            log_warning "Could not install CLI shortcut at ${CLI_BIN}."
        fi
    else
        [[ -n "${cli_tmp}" ]] && rm -f "${cli_tmp}" 2>/dev/null || true
        log_warning "Could not install CLI shortcut at ${CLI_BIN}."
    fi
}

configure_self_update_permissions() {
    mkdir -p \
        "$(dirname "${UPDATER_BIN}")" \
        "$(dirname "${UPDATER_TRIGGER_BIN}")" \
        "$(dirname "${UPDATER_SERVICE_FILE}")" \
        "$(dirname "${UPDATER_SUDOERS_FILE}")" 2>/dev/null || true

    local updater_tmp
    updater_tmp="$(mktemp "${UPDATER_BIN}.XXXXXX.tmp")" || die "Failed to create temp file for ${UPDATER_BIN}."

    cat > "${updater_tmp}" <<'UPDATER_EOF'
#!/usr/bin/env bash
set -uo pipefail

main() {
    readonly INSTALL_DIR="/opt/VeloraBot"
    readonly DATA_DIR="${INSTALL_DIR}/data"
    readonly CONFIG_FILE="${INSTALL_DIR}/config.py"
    readonly VERSION_FILE="${INSTALL_DIR}/.version"
    readonly PENDING_FILE="${DATA_DIR}/.update_pending.json"
    readonly RESULT_FILE="${DATA_DIR}/.update_result.json"
    readonly LOCK_FILE="/var/lock/velorabot-self-updater.lock"
    readonly UPDATER_LOG="/var/log/velorabot-telegram-update.log"
    readonly SERVICE_NAME="velorabot"
    readonly SERVICE_USER="velorabot"
    readonly SERVICE_GROUP="velorabot"
    readonly INSTALL_SH_URL="https://raw.githubusercontent.com/navidmn56/VeloraBot/main/install.sh"

    mkdir -p "$(dirname "${UPDATER_LOG}")" "${DATA_DIR}" /var/lock 2>/dev/null || true
    exec 9>"${LOCK_FILE}"
    if ! flock -n 9; then
        printf '%s\n' "Another VeloraBot updater instance is already running." >&2
        exit 0
    fi

    read_pending_meta() {
        python3 - "${PENDING_FILE}" "${VERSION_FILE}" <<'PY'
import json, os, sys
pend_path, ver_path = sys.argv[1], sys.argv[2]
meta = {}
if os.path.exists(pend_path):
    try:
        with open(pend_path, "r", encoding="utf-8") as f:
            meta = json.load(f) or {}
    except Exception:
        meta = {}
before = str(meta.get("before_version") or "").strip()
if not before and os.path.exists(ver_path):
    try:
        with open(ver_path, "r", encoding="utf-8") as f:
            before = f.read().strip().splitlines()[0].strip()
    except Exception:
        before = "unknown"
print("1" if meta.get("force") else "0")
print(before or "unknown")
print(str(meta.get("target_version") or ""))
print(str(meta.get("chat_id") or ""))
print(str(meta.get("message_id") or ""))
print(str(meta.get("lang") or "fa"))
PY
    }

    write_result_json() {
        local status="$1"
        local before_ver="$2"
        local after_ver="$3"
        local target_ver="$4"
        local err_reason="$5"
        local log_path="$6"
        local chat_id="$7"
        local msg_id="$8"
        local lang="$9"

        python3 - "${RESULT_FILE}" "${CONFIG_FILE}" "${status}" "${before_ver}" "${after_ver}" "${target_ver}" "${err_reason}" "${log_path}" "${chat_id}" "${msg_id}" "${lang}" <<'PY'
import ast, json, os, re, sys

(
    out_path, cfg_path, status, before_ver, after_ver,
    target_ver, err_reason, log_path, chat_id, msg_id, lang
) = sys.argv[1:12]

secrets = []
if os.path.exists(cfg_path):
    try:
        with open(cfg_path, "r", encoding="utf-8") as cf:
            tree = ast.parse(cf.read())
        secret_keys = {
            "BOT_TOKEN", "LOG_BOT_TOKEN", "SENAI_PANEL_PASSWORD", "GEMINI_API_KEY", "WG_PANEL_API_KEY"
        }
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id in secret_keys:
                        val = ast.literal_eval(node.value)
                        if isinstance(val, str) and len(val) >= 6:
                            secrets.append(val)
    except Exception:
        pass

def clean_text(raw: str, max_len: int) -> str:
    txt = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw or "")
    txt = re.sub(r"\d{6,}:[A-Za-z0-9_-]{20,}", "[BOT_TOKEN_REDACTED]", txt)
    for sec in secrets:
        txt = txt.replace(sec, "[REDACTED]")
    txt = txt.strip()
    if len(txt) > max_len:
        txt = "...\n" + txt[-max_len:]
    return txt

log_text = ""
if log_path and os.path.exists(log_path):
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as lf:
            log_text = lf.read()
    except Exception:
        log_text = ""

if not err_reason and log_text:
    fail_lines = []
    for line in log_text.splitlines():
        clean_l = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
        if "[FAIL]" in clean_l or "ERROR:" in clean_l or "SyntaxError:" in clean_l or "ModuleNotFoundError:" in clean_l:
            fail_lines.append(clean_l.replace("[FAIL]", "").strip())
    if fail_lines:
        err_reason = " | ".join(fail_lines[-3:])

payload = {
    "status": status,
    "before_version": before_ver or "unknown",
    "after_version": after_ver or "unknown",
    "target_version": target_ver or "",
    "error_reason": clean_text(err_reason, 450),
    "log_tail": clean_text(log_text, 1400) if status not in ("success", "already_up_to_date") else "",
    "chat_id": int(chat_id) if str(chat_id).strip().lstrip("-").isdigit() else None,
    "message_id": int(msg_id) if str(msg_id).strip().isdigit() else None,
    "lang": lang or "fa",
}
tmp = f"{out_path}.{os.getpid()}.tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(payload, f, ensure_ascii=False, indent=2)
os.replace(tmp, out_path)
PY
        chown "${SERVICE_USER}:${SERVICE_GROUP}" "${RESULT_FILE}" 2>/dev/null || true
        chmod 600 "${RESULT_FILE}" 2>/dev/null || true
    }

    send_emergency_telegram_notice() {
        local status="$1"
        local before_ver="$2"
        local after_ver="$3"
        local err_reason="$4"
        local chat_id="$5"

        python3 - "${CONFIG_FILE}" "${UPDATER_LOG}" "${status}" "${before_ver}" "${after_ver}" "${err_reason}" "${chat_id}" <<'PY'
import ast, html, json, os, re, sys, urllib.request

cfg_path, log_path, status, before_ver, after_ver, err_reason, chat_arg = sys.argv[1:8]
if not os.path.exists(cfg_path):
    sys.exit(0)
bot_token, admin_id = "", ""
try:
    with open(cfg_path, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    if tgt.id == "BOT_TOKEN":
                        bot_token = str(ast.literal_eval(node.value) or "").strip()
                    elif tgt.id == "ADMIN_ID":
                        admin_id = str(ast.literal_eval(node.value) or "").strip()
except Exception:
    pass

target_chat = chat_arg if (chat_arg and chat_arg.lstrip("-").isdigit()) else admin_id
if not bot_token or not target_chat:
    sys.exit(0)

tail = ""
if os.path.exists(log_path):
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as lf:
            tail = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", lf.read())[-1200:]
    except Exception:
        pass
tail = tail.replace(bot_token, "[REDACTED]")
msg = (
    f"❌ <b>خطا در آپدیت ربات و توقف سرویس</b>\n"
    f"📦 نسخه قبلی: <code>{html.escape(before_ver)}</code> | فعلی: <code>{html.escape(after_ver)}</code>\n"
    f"❌ علت: <code>{html.escape(err_reason or 'سرویس ربات مجدداً بالا نیامد')}</code>\n\n"
    f"<pre>{html.escape(tail)}</pre>"
)
data = json.dumps({"chat_id": int(target_chat), "text": msg, "parse_mode": "HTML"}).encode("utf-8")
req = urllib.request.Request(
    f"https://api.telegram.org/bot{bot_token}/sendMessage",
    data=data,
    headers={"Content-Type": "application/json"},
)
try:
    urllib.request.urlopen(req, timeout=15)
except Exception:
    pass
PY
    }

    mapfile -t META < <(read_pending_meta)
    FORCE_FLAG="${META[0]:-0}"
    BEFORE_VER="${META[1]:-unknown}"
    TARGET_VER="${META[2]:-}"
    CHAT_ID="${META[3]:-}"
    MSG_ID="${META[4]:-}"
    USER_LANG="${META[5]:-fa}"

    TMP_SCRIPT="$(mktemp /tmp/velorabot-install.XXXXXX.sh)"
    RUN_LOG="$(mktemp /tmp/velorabot-update-run.XXXXXX.log)"
    trap 'rm -f -- "${TMP_SCRIPT}" "${RUN_LOG}" 2>/dev/null || true' EXIT

    : > "${UPDATER_LOG}"
    chown "root:${SERVICE_GROUP}" "${UPDATER_LOG}" 2>/dev/null || true
    chmod 640 "${UPDATER_LOG}" 2>/dev/null || true

    if ! curl --fail --silent --show-error --location \
        --retry 3 --retry-delay 2 --connect-timeout 15 --max-time 60 \
        "${INSTALL_SH_URL}" -o "${TMP_SCRIPT}" 2>"${RUN_LOG}"; then
        DL_ERR="$(tail -n 5 "${RUN_LOG}" 2>/dev/null | tr '\n' ' ')"
        cat "${RUN_LOG}" >> "${UPDATER_LOG}" 2>/dev/null || true
        write_result_json "failed_not_started" "${BEFORE_VER}" "${BEFORE_VER}" "${TARGET_VER}" \
            "دانلود install.sh از گیت‌هاب ناموفق بود: ${DL_ERR}" "${RUN_LOG}" "${CHAT_ID}" "${MSG_ID}" "${USER_LANG}"
        rm -f -- "${PENDING_FILE}" 2>/dev/null || true
        exit 0
    fi

    chmod 700 "${TMP_SCRIPT}"
    UPDATE_ARGS=(--update --yes --non-interactive)
    if [[ "${FORCE_FLAG}" == "1" ]]; then
        UPDATE_ARGS=(--force-update --yes --non-interactive)
    fi

    bash "${TMP_SCRIPT}" "${UPDATE_ARGS[@]}" > "${RUN_LOG}" 2>&1
    RC=$?
    cat "${RUN_LOG}" > "${UPDATER_LOG}" 2>/dev/null || true

    AFTER_VER="${BEFORE_VER}"
    if [[ -f "${VERSION_FILE}" ]]; then
        AFTER_VER="$(tr -d '\r\n' < "${VERSION_FILE}" 2>/dev/null || echo "${BEFORE_VER}")"
        [[ -n "${AFTER_VER}" ]] || AFTER_VER="${BEFORE_VER}"
    fi

    if (( RC == 0 )); then
        if grep -q "VeloraBot is already up to date\." "${RUN_LOG}" 2>/dev/null; then
            FINAL_STATUS="already_up_to_date"
        else
            FINAL_STATUS="success"
        fi
        write_result_json "${FINAL_STATUS}" "${BEFORE_VER}" "${AFTER_VER}" "${TARGET_VER}" "" "${RUN_LOG}" "${CHAT_ID}" "${MSG_ID}" "${USER_LANG}"
        rm -f -- "${PENDING_FILE}" 2>/dev/null || true
        exit 0
    fi

    if grep -qE "The previous application version has been restored\.|Application rollback completed\." "${RUN_LOG}" 2>/dev/null && \
       systemctl is-active --quiet "${SERVICE_NAME}"; then
        FINAL_STATUS="failed_rolled_back"
    else
        FINAL_STATUS="failed_not_rolled_back"
    fi

    write_result_json "${FINAL_STATUS}" "${BEFORE_VER}" "${AFTER_VER}" "${TARGET_VER}" "" "${RUN_LOG}" "${CHAT_ID}" "${MSG_ID}" "${USER_LANG}"
    rm -f -- "${PENDING_FILE}" 2>/dev/null || true

    if [[ "${FINAL_STATUS}" != "failed_rolled_back" ]]; then
        sleep 4
        if ! systemctl is-active --quiet "${SERVICE_NAME}"; then
            ERR_SUMMARY="$(grep '\[FAIL\]' "${RUN_LOG}" 2>/dev/null | tail -n 3 | tr '\n' ' ' || true)"
            send_emergency_telegram_notice "${FINAL_STATUS}" "${BEFORE_VER}" "${AFTER_VER}" "${ERR_SUMMARY}" "${CHAT_ID}" || true
        fi
    fi

    exit 0
}

main "$@"
UPDATER_EOF

    if ! bash -n "${updater_tmp}"; then
        rm -f "${updater_tmp}"
        die "Generated ${UPDATER_BIN} failed syntax validation."
    fi
    chown root:root "${updater_tmp}"
    chmod 755 "${updater_tmp}"
    mv -f "${updater_tmp}" "${UPDATER_BIN}"

    local trigger_tmp
    trigger_tmp="$(mktemp "${UPDATER_TRIGGER_BIN}.XXXXXX.tmp")" || die "Failed to create temp file for ${UPDATER_TRIGGER_BIN}."

    cat > "${trigger_tmp}" <<TRIGGER_EOF
#!/usr/bin/env bash
set -euo pipefail
main() {
    if [[ "\${1:-}" == "--check" ]]; then
        printf 'OK\n'
        exit 0
    fi
    if systemctl is-active --quiet ${UPDATER_SERVICE_NAME}.service; then
        printf '%s\n' "Updater service is already running." >&2
        exit 2
    fi
    exec systemctl start --no-block ${UPDATER_SERVICE_NAME}.service
}
main "\$@"
TRIGGER_EOF

    if ! bash -n "${trigger_tmp}"; then
        rm -f "${trigger_tmp}"
        die "Generated ${UPDATER_TRIGGER_BIN} failed syntax validation."
    fi
    chown root:root "${trigger_tmp}"
    chmod 755 "${trigger_tmp}"
    mv -f "${trigger_tmp}" "${UPDATER_TRIGGER_BIN}"

    local service_tmp
    service_tmp="$(mktemp "${UPDATER_SERVICE_FILE}.XXXXXX.tmp")" || die "Failed to create temp file for ${UPDATER_SERVICE_FILE}."

    cat > "${service_tmp}" <<SERVICE_UPDATER_EOF
[Unit]
Description=VeloraBot Telegram Self-Updater
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=root
Group=root
WorkingDirectory=/tmp
ExecStart=${UPDATER_BIN}
TimeoutStartSec=900
KillMode=process

[Install]
WantedBy=multi-user.target
SERVICE_UPDATER_EOF

    chown root:root "${service_tmp}"
    chmod 644 "${service_tmp}"
    mv -f "${service_tmp}" "${UPDATER_SERVICE_FILE}"
    systemctl daemon-reload
    systemctl reset-failed "${UPDATER_SERVICE_NAME}.service" >/dev/null 2>&1 || true

    cat > "${UPDATER_SUDOERS_FILE}.tmp" <<SUDO_EOF
Defaults:${SERVICE_USER} !requiretty
${SERVICE_USER} ALL=(root) NOPASSWD: ${UPDATER_TRIGGER_BIN}
SUDO_EOF
    chown root:root "${UPDATER_SUDOERS_FILE}.tmp"
    chmod 440 "${UPDATER_SUDOERS_FILE}.tmp"
    if command -v visudo >/dev/null 2>&1; then
        if visudo -cf "${UPDATER_SUDOERS_FILE}.tmp" >/dev/null 2>&1; then
            mv -f "${UPDATER_SUDOERS_FILE}.tmp" "${UPDATER_SUDOERS_FILE}"
            chmod 440 "${UPDATER_SUDOERS_FILE}"
        else
            rm -f "${UPDATER_SUDOERS_FILE}.tmp"
            log_warning "Generated sudoers rule failed visudo validation; skipping."
        fi
    else
        mv -f "${UPDATER_SUDOERS_FILE}.tmp" "${UPDATER_SUDOERS_FILE}"
        chmod 440 "${UPDATER_SUDOERS_FILE}"
    fi

    log_success "Telegram root self-updater service and sudoers configured."
}

create_systemd_service() {
    draw_step "Configuring systemd"
    ensure_service_user
    write_service_file
    configure_self_update_permissions
    log_success "systemd service configured."
}

start_service_and_check() {
    draw_step "Starting VeloraBot"

    systemctl daemon-reload
    systemctl enable "${SERVICE_NAME}" >/dev/null 2>&1 || true
    systemctl reset-failed "${SERVICE_NAME}" >/dev/null 2>&1 || true
    systemctl restart "${SERVICE_NAME}"

    log_info "Waiting for service to stabilize..."
    sleep 15

    local restarts
    restarts="$(systemctl show "${SERVICE_NAME}" -p NRestarts --value 2>/dev/null || echo 0)"
    [[ -n "${restarts}" ]] || restarts=0

    if ! service_is_active; then
        log_error "${SERVICE_NAME} failed to start."
        printf '\n%s\n%s\n' "Recent service logs:" "------------------------------------------------------------"
        journalctl -u "${SERVICE_NAME}" -n 100 --no-pager || true
        printf '%s\n' "------------------------------------------------------------"
        return 1
    fi

    if [[ "${restarts}" != "0" ]]; then
        log_error "${SERVICE_NAME} is in a restart loop (NRestarts=${restarts})."
        printf '\n%s\n%s\n' "Recent service logs:" "------------------------------------------------------------"
        journalctl -u "${SERVICE_NAME}" -n 100 --no-pager || true
        printf '%s\n' "------------------------------------------------------------"
        return 1
    fi

    # ─── FIX #9: getMe with --fail + "ok":true check ───
    if [[ -n "${BOT_TOKEN}" && "${BOT_TOKEN}" != "None" ]]; then
        log_info "Verifying Telegram bot token (getMe)..."
        if printf 'url = "https://api.telegram.org/bot%s/getMe"\n' "${BOT_TOKEN}" \
             | curl --silent --fail --max-time 15 --config - 2>/dev/null \
             | grep -q '"ok":true'; then
            log_success "Telegram bot token is valid."
        else
            log_warning "Telegram getMe failed: the token is invalid or api.telegram.org is unreachable."
        fi
    fi

    # ─── FIX #3: successful start → drop the old venv ───
    if [[ -d "${VENV_DIR}.old" ]]; then
        rm -rf -- "${VENV_DIR}.old" 2>/dev/null || true
    fi

    log_success "${SERVICE_NAME} is running (NRestarts=0)."
    return 0
}

# ============================================================
# Python venv
# ============================================================

create_virtual_environment_if_needed() {
    local recreate=0
    local reason=""
    local req_file=""

    if [[ -n "${RELEASE_ROOT:-}" && -f "${RELEASE_ROOT}/requirements.txt" ]]; then
        req_file="${RELEASE_ROOT}/requirements.txt"
    elif [[ -f "${INSTALL_DIR}/requirements.txt" ]]; then
        req_file="${INSTALL_DIR}/requirements.txt"
    fi

    if [[ -x "${VENV_DIR}/bin/python" ]]; then
        local venv_major_minor target_major_minor
        venv_major_minor="$("${VENV_DIR}/bin/python" -c \
            'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' \
            2>/dev/null || echo "unknown")"
        target_major_minor="$("${PYTHON_BIN}" -c \
            'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"

        if [[ "${venv_major_minor}" != "${target_major_minor}" ]]; then
            recreate=1
            reason="Python version changed (${venv_major_minor} → ${target_major_minor})"
        fi
    fi

    if [[ -x "${VENV_DIR}/bin/python" ]] && (( recreate == 0 )) && [[ -n "${req_file}" ]]; then
        local current_hash stored_hash hash_file
        hash_file="${VENV_DIR}/.requirements.hash"
        current_hash="$(sha256sum "${req_file}" 2>/dev/null | awk '{print $1}')"

        if [[ -f "${hash_file}" ]]; then
            stored_hash="$(tr -d '\r\n' < "${hash_file}")"
            if [[ "${current_hash}" != "${stored_hash}" ]]; then
                recreate=1
                reason="requirements.txt content changed"
                log_info "  Requirements hash: ${stored_hash:0:12} → ${current_hash:0:12}"
            else
                log_info "requirements.txt unchanged (hash: ${current_hash:0:12})"
            fi
        else
            recreate=1
            reason="No requirements hash found (legacy installation detected)"
        fi
    fi

    # ─── FIX #3: keep the old venv, don't rm it ───
    if (( recreate == 1 )); then
        log_warning "Recreating virtual environment: ${reason}"
        rm -rf -- "${VENV_DIR}.old"
        if [[ -d "${VENV_DIR}" ]]; then
            mv -- "${VENV_DIR}" "${VENV_DIR}.old"
        fi
    fi

    if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
        draw_step "Creating Python Virtual Environment"
        log_info "Creating ${VENV_DIR} with ${PYTHON_BIN}..."
        mkdir -p "${INSTALL_DIR}"
        "${PYTHON_BIN}" -m venv "${VENV_DIR}"
        VENV_CREATED=1
        log_success "Python virtual environment created."
    else
        log_info "Existing Python virtual environment will be preserved."
    fi

    # NOTE: the requirements hash is now saved by install_requirements()
    #       only after a successful pip install. (fix #3)

    [[ -x "${VENV_DIR}/bin/python" ]] || die "Virtual environment is invalid."
    "${VENV_DIR}/bin/python" --version
    "${VENV_DIR}/bin/python" -m pip --version >/dev/null || die "pip is missing."
}

# ─── FIX #3: hash written only on success ───
install_requirements() {
    local req="${INSTALL_DIR}/requirements.txt"
    [[ -f "${req}" ]] || die "requirements.txt does not exist."

    draw_step "Installing Python Dependencies"
    log_info "Installing dependencies from requirements.txt..."

    local pip_opts=(--disable-pip-version-check --no-input --retries 5 --timeout 30)

    "${VENV_DIR}/bin/python" -m pip install "${pip_opts[@]}" --upgrade pip setuptools wheel
    "${VENV_DIR}/bin/python" -m pip install "${pip_opts[@]}" -r "${req}"
    "${VENV_DIR}/bin/python" -m pip check || \
        log_warning "pip check reported inconsistencies (continuing)."

    sha256sum "${req}" 2>/dev/null | awk '{print $1}' \
        > "${VENV_DIR}/.requirements.hash" || true

    log_success "Python dependencies are installed and verified."
}

ensure_data_configs_file() {
    mkdir -p "${DATA_DIR}"
    if [[ ! -f "${DATA_DIR}/configs.json" ]]; then
        printf '{}\n' > "${DATA_DIR}/configs.json"
        chmod 600 "${DATA_DIR}/configs.json"
        log_info "Created placeholder data/configs.json."
    fi
}

# ============================================================
# Config helpers
# ============================================================

release_default_value() {
    local key="$1"
    [[ -f "${RELEASE_ROOT}/config.py" ]] || return 1
    "${PYTHON_BIN}" - "${RELEASE_ROOT}/config.py" "${key}" <<'PY'
import ast, sys
path, key = sys.argv[1], sys.argv[2]
try:
    with open(path, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == key:
                    try:
                        v = ast.literal_eval(node.value)
                    except Exception:
                        sys.exit(1)
                    if isinstance(v, bool):
                        print("True" if v else "False")
                    elif v is None:
                        print("None")
                    else:
                        print(v)
                    sys.exit(0)
except Exception:
    pass
sys.exit(1)
PY
}

# NOTE (fix #Other-3): "Navid" is treated as a placeholder because it's
# the release default for BANK_CARD_HOLDER. If your real name is
# literally "Navid", this will keep re-prompting — edit
# SENSITIVE_PLACEHOLDER_KEYS / this case-list to remove it.
is_placeholder() {
    local key="$1"
    local value="$2"

    case "${value}" in
        ""|"Main_bot_token"|"Log_bot_token"|"YOUR_TELEGRAM_USER_ID"|\
        "676778785656565656"|"Navid"|"Blue Bank"|"Panel_username"|\
        "Panel_password"|"Gemini_API_Key"|"@your_username_here"|\
        "1234567812345678"|"None")
            return 0
            ;;
    esac

    local sensitive
    for sensitive in "${SENSITIVE_PLACEHOLDER_KEYS[@]}"; do
        if [[ "${key}" == "${sensitive}" ]]; then
            local default
            if default="$(release_default_value "${key}" 2>/dev/null)"; then
                if [[ -n "${default}" && "${value}" == "${default}" ]]; then
                    return 0
                fi
            fi
            break
        fi
    done

    return 1
}

# ─── FIX #7: fail loudly on parse error ───
extract_config_values() {
    [[ -f "${CONFIG_FILE}" ]] || return 1
    local values
    values="$(
        "${PYTHON_BIN}" - "${CONFIG_FILE}" <<'PY'
import ast, json, sys
path = sys.argv[1]
allowed = {
    "BOT_TOKEN","ADMIN_ID","LOG_BOT_TOKEN","LOG_CHANNEL_ID",
    "BANK_CARD_NUMBER","BANK_CARD_HOLDER","BANK_CARD_HOLDER_EN","BANK_NAME","BANK_NAME_EN",
    "SENAI_PANEL_URL","SENAI_PANEL_USERNAME","SENAI_PANEL_PASSWORD",
    "SENAI_SUB_URL","SUPPORT_USERNAME","GEMINI_ENABLED","GEMINI_API_KEY",
    "GEMINI_MODEL","GEMINI_TEMPERATURE","GEMINI_MAX_TOKENS","GEMINI_DAILY_LIMIT",
    "WG_PANEL_ENABLED","WG_PANEL_URL","WG_PANEL_API_KEY","WG_PANEL_CONFIG_FILE",
    "WG_PANEL_DNS","WG_PANEL_MTU","WG_PANEL_KEEPALIVE","WG_PANEL_ALLOWED_IPS",
    "WG_PANEL_FIRST_USAGE",
}
try:
    with open(path, "r", encoding="utf-8") as f:
        source = f.read()
    tree = ast.parse(source)
    result = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            key = target.id
            if key not in allowed:
                continue
            try:
                result[key] = ast.literal_eval(node.value)
            except Exception:
                pass
    print(json.dumps(result))
except Exception as e:
    print(f"config parse error: {e}", file=sys.stderr)
    sys.exit(1)
PY
    )" || { log_error "config.py cannot be parsed."; return 1; }
    [[ -n "${values}" ]] || return 1

    local exported_json="${values}"

    config_value() {
        local key="$1"
        local default="${2:-}"
        CFG_JSON="${exported_json}" CFG_KEY="${key}" CFG_DEFAULT="${default}" \
        "${PYTHON_BIN}" <<'PY'
import json, os
try:
    data = json.loads(os.environ.get("CFG_JSON", "{}"))
    key = os.environ.get("CFG_KEY", "")
    default = os.environ.get("CFG_DEFAULT", "")
    value = data.get(key, default)
    if isinstance(value, bool):
        print("True" if value else "False")
    elif value is None:
        print("None")
    else:
        print(value)
except Exception:
    print(os.environ.get("CFG_DEFAULT", ""))
PY
    }

    BOT_TOKEN="$(config_value "BOT_TOKEN")"
    ADMIN_ID="$(config_value "ADMIN_ID")"
    LOG_BOT_TOKEN="$(config_value "LOG_BOT_TOKEN")"
    LOG_CHANNEL_ID="$(config_value "LOG_CHANNEL_ID")"
    BANK_CARD_NUMBER="$(config_value "BANK_CARD_NUMBER")"
    BANK_CARD_HOLDER="$(config_value "BANK_CARD_HOLDER")"
    BANK_CARD_HOLDER_EN="$(config_value "BANK_CARD_HOLDER_EN")"
    BANK_NAME="$(config_value "BANK_NAME")"
    BANK_NAME_EN="$(config_value "BANK_NAME_EN")"
    SENAI_PANEL_URL="$(config_value "SENAI_PANEL_URL")"
    SENAI_PANEL_USERNAME="$(config_value "SENAI_PANEL_USERNAME")"
    SENAI_PANEL_PASSWORD="$(config_value "SENAI_PANEL_PASSWORD")"
    SENAI_SUB_URL="$(config_value "SENAI_SUB_URL")"
    SUPPORT_USERNAME="$(config_value "SUPPORT_USERNAME")"
    GEMINI_ENABLED="$(config_value "GEMINI_ENABLED" "False")"
    GEMINI_API_KEY="$(config_value "GEMINI_API_KEY")"
    GEMINI_MODEL="$(config_value "GEMINI_MODEL" "gemini-2.5-flash")"
    GEMINI_TEMPERATURE="$(config_value "GEMINI_TEMPERATURE" "0.7")"
    GEMINI_MAX_TOKENS="$(config_value "GEMINI_MAX_TOKENS" "90")"
    GEMINI_DAILY_LIMIT="$(config_value "GEMINI_DAILY_LIMIT" "3")"
    WG_PANEL_ENABLED="$(config_value "WG_PANEL_ENABLED" "False")"
    WG_PANEL_URL="$(config_value "WG_PANEL_URL")"
    WG_PANEL_API_KEY="$(config_value "WG_PANEL_API_KEY")"
    WG_PANEL_CONFIG_FILE="$(config_value "WG_PANEL_CONFIG_FILE" "wg0.conf")"
    WG_PANEL_DNS="$(config_value "WG_PANEL_DNS" "1.1.1.1, 8.8.8.8")"
    WG_PANEL_MTU="$(config_value "WG_PANEL_MTU" "1280")"
    WG_PANEL_KEEPALIVE="$(config_value "WG_PANEL_KEEPALIVE" "25")"
    WG_PANEL_ALLOWED_IPS="$(config_value "WG_PANEL_ALLOWED_IPS" "0.0.0.0/0, ::/0")"
    WG_PANEL_FIRST_USAGE="$(config_value "WG_PANEL_FIRST_USAGE" "False")"
    return 0
}

# ─── FIX #5: tokenize-based comment split, atomic write ───
apply_config_values() {
    local source="$1" target="$2"
    [[ -f "${source}" && -f "${target}" ]] || return 1

    "${PYTHON_BIN}" - "${source}" "${target}" <<'PY'
import ast, io, os, re, sys, tokenize

source_path, target_path = sys.argv[1], sys.argv[2]

ALLOWED = {
    "BOT_TOKEN","ADMIN_ID","LOG_BOT_TOKEN","LOG_CHANNEL_ID",
    "BANK_CARD_NUMBER","BANK_CARD_HOLDER","BANK_CARD_HOLDER_EN","BANK_NAME","BANK_NAME_EN",
    "SENAI_PANEL_URL","SENAI_PANEL_USERNAME","SENAI_PANEL_PASSWORD",
    "SENAI_SUB_URL","SUPPORT_USERNAME","GEMINI_ENABLED","GEMINI_API_KEY",
    "GEMINI_MODEL","GEMINI_TEMPERATURE","GEMINI_MAX_TOKENS","GEMINI_DAILY_LIMIT",
    "WG_PANEL_ENABLED","WG_PANEL_URL","WG_PANEL_API_KEY","WG_PANEL_CONFIG_FILE",
    "WG_PANEL_DNS","WG_PANEL_MTU","WG_PANEL_KEEPALIVE","WG_PANEL_ALLOWED_IPS",
    "WG_PANEL_FIRST_USAGE",
}

with open(source_path, "r", encoding="utf-8") as f:
    src = f.read()
tree = ast.parse(src)
values = {}
for node in tree.body:
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id in ALLOWED:
                try:
                    values[t.id] = ast.literal_eval(node.value)
                except Exception:
                    pass

with open(target_path, "r", encoding="utf-8") as f:
    text = f.read()

def fmt(v):
    if isinstance(v, bool):
        return "True" if v else "False"
    if v is None:
        return "None"
    if isinstance(v, (int, float)):
        return str(v)
    return repr(v)

def split_comment(line):
    try:
        for tok in tokenize.generate_tokens(io.StringIO(line + "\n").readline):
            if tok.type == tokenize.COMMENT:
                return tok.string
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return ""

def atomic_write(path, body):
    st = os.stat(path)
    tmp = path + ".tmp"
    mode = st.st_mode & 0o777
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        if mode != 0o600:
            os.chmod(tmp, mode)
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except PermissionError:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

for key, value in values.items():
    replacement = f"{key} = {fmt(value)}"
    pattern = re.compile(rf"(?m)^([ \t]*){re.escape(key)}([ \t]*=[^\n]*)")

    def repl(match):
        comment = split_comment(match.group(0))
        suffix = f"  {comment}" if comment else ""
        return f"{match.group(1)}{replacement}{suffix}"

    if pattern.search(text):
        text = pattern.sub(repl, text, count=1)

atomic_write(target_path, text)
PY
}

# ─── FIX #6: warn when unmanaged keys differ ───
warn_unmanaged_config_changes() {
    local old_cfg="$1"
    local new_cfg="$2"
    [[ -f "${old_cfg}" && -f "${new_cfg}" ]] || return 0
    "${PYTHON_BIN}" - "${old_cfg}" "${new_cfg}" "${CONFIG_EDITABLE_KEYS[@]}" <<'PY' || true
import ast, sys
old_p, new_p = sys.argv[1], sys.argv[2]
managed = set(sys.argv[3:])

def load(p):
    out = {}
    try:
        with open(p, encoding="utf-8") as f:
            tree = ast.parse(f.read())
    except Exception:
        return out
    for n in tree.body:
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name) and t.id not in managed:
                    out[t.id] = ast.dump(n.value)
    return out

old, new = load(old_p), load(new_p)
changed = sorted(k for k in old if old[k] != new.get(k))
if changed:
    print("WARNING: these customized config.py keys were reset to release defaults:")
    print("         " + ", ".join(changed))
    print("         Old file is preserved in the backup: application.tar.gz -> ./config.py")
PY
}

update_config_file_with_backup() {
    local new_config="$1"
    local saved_config="$2"

    [[ -f "${new_config}" ]] || return 0

    if [[ ! -f "${saved_config}" ]]; then
        cp -a "${new_config}" "${CONFIG_FILE}"
        chmod 600 "${CONFIG_FILE}"
        log_info "Installed new config.py from release."
        return 0
    fi

    log_info "Replacing config.py with release version..."
    cp -a "${new_config}" "${CONFIG_FILE}"
    chmod 600 "${CONFIG_FILE}"

    log_info "Re-applying existing values onto the new config.py..."
    if apply_config_values "${saved_config}" "${CONFIG_FILE}"; then
        log_success "Existing values were re-applied to the new config.py."
    else
        log_warning "Could not re-apply values; manual config review may be needed."
    fi

    warn_unmanaged_config_changes "${saved_config}" "${CONFIG_FILE}"
}

validate_existing_config() {
    local missing=0
    printf '%s\n' "Checking existing configuration..."

    is_placeholder "BOT_TOKEN" "${BOT_TOKEN}" && \
        { printf '  %bMISSING%b BOT_TOKEN\n' "${RED}" "${NC}"; missing=1; }

    if [[ ! "${ADMIN_ID}" =~ ^[0-9]+$ || "${ADMIN_ID}" == "0" ]] || \
       is_placeholder "ADMIN_ID" "${ADMIN_ID}"; then
        printf '  %bINVALID%b ADMIN_ID\n' "${RED}" "${NC}"; missing=1
    fi

    if ! is_placeholder "LOG_BOT_TOKEN" "${LOG_BOT_TOKEN}" && \
       [[ -n "${LOG_BOT_TOKEN}" ]]; then
        if [[ ! "${LOG_CHANNEL_ID}" =~ ^-?[0-9]+$ && "${LOG_CHANNEL_ID}" != "None" ]]; then
            printf '  %bINVALID%b LOG_CHANNEL_ID\n' "${RED}" "${NC}"; missing=1
        fi
    fi

    if ! [[ "${BANK_CARD_NUMBER}" =~ ^[0-9]{16}$ ]] || \
       is_placeholder "BANK_CARD_NUMBER" "${BANK_CARD_NUMBER}"; then
        printf '  %bINVALID%b BANK_CARD_NUMBER\n' "${RED}" "${NC}"; missing=1
    fi

    is_placeholder "BANK_CARD_HOLDER" "${BANK_CARD_HOLDER}" && \
        { printf '  %bMISSING%b BANK_CARD_HOLDER\n' "${RED}" "${NC}"; missing=1; }

    is_placeholder "BANK_NAME" "${BANK_NAME}" && \
        { printf '  %bMISSING%b BANK_NAME\n' "${RED}" "${NC}"; missing=1; }

    if ! [[ "${SENAI_PANEL_URL}" =~ ^https?:// ]] || \
       is_placeholder "SENAI_PANEL_URL" "${SENAI_PANEL_URL}"; then
        printf '  %bINVALID%b SENAI_PANEL_URL\n' "${RED}" "${NC}"; missing=1
    fi

    is_placeholder "SENAI_PANEL_USERNAME" "${SENAI_PANEL_USERNAME}" && \
        { printf '  %bMISSING%b SENAI_PANEL_USERNAME\n' "${RED}" "${NC}"; missing=1; }

    is_placeholder "SENAI_PANEL_PASSWORD" "${SENAI_PANEL_PASSWORD}" && \
        { printf '  %bMISSING%b SENAI_PANEL_PASSWORD\n' "${RED}" "${NC}"; missing=1; }

    if [[ -n "${SENAI_SUB_URL}" && "${SENAI_SUB_URL}" != "auto" ]] && \
       ! [[ "${SENAI_SUB_URL}" =~ ^https?:// ]]; then
        printf '  %bINVALID%b SENAI_SUB_URL (must be "auto" or start with http:// or https://)\n' "${RED}" "${NC}"; missing=1
    fi

    is_placeholder "SUPPORT_USERNAME" "${SUPPORT_USERNAME}" && \
        { printf '  %bMISSING%b SUPPORT_USERNAME\n' "${RED}" "${NC}"; missing=1; }

    if [[ "${GEMINI_ENABLED}" == "True" ]]; then
        is_placeholder "GEMINI_API_KEY" "${GEMINI_API_KEY}" && \
            { printf '  %bMISSING%b GEMINI_API_KEY\n' "${RED}" "${NC}"; missing=1; }

        [[ -n "${GEMINI_MODEL}" ]] || \
            { printf '  %bMISSING%b GEMINI_MODEL\n' "${RED}" "${NC}"; missing=1; }

        if ! [[ "${GEMINI_TEMPERATURE}" =~ ^[0-9]+(\.[0-9]+)?$ ]] || \
           ! awk -v v="${GEMINI_TEMPERATURE}" 'BEGIN{exit !(v>=0 && v<=1)}'; then
            printf '  %bINVALID%b GEMINI_TEMPERATURE\n' "${RED}" "${NC}"; missing=1
        fi

        if ! [[ "${GEMINI_MAX_TOKENS}" =~ ^[0-9]+$ ]] || (( GEMINI_MAX_TOKENS <= 0 )); then
            printf '  %bINVALID%b GEMINI_MAX_TOKENS\n' "${RED}" "${NC}"; missing=1
        fi

        if ! [[ "${GEMINI_DAILY_LIMIT}" =~ ^[0-9]+$ ]] || (( GEMINI_DAILY_LIMIT <= 0 )); then
            printf '  %bINVALID%b GEMINI_DAILY_LIMIT\n' "${RED}" "${NC}"; missing=1
        fi
    fi

    if [[ "${WG_PANEL_ENABLED}" == "True" ]]; then
        if ! [[ "${WG_PANEL_URL}" =~ ^https?:// ]]; then
            printf '  %bINVALID%b WG_PANEL_URL\n' "${RED}" "${NC}"; missing=1
        fi
        [[ -n "${WG_PANEL_CONFIG_FILE}" ]] || \
            { printf '  %bMISSING%b WG_PANEL_CONFIG_FILE\n' "${RED}" "${NC}"; missing=1; }
        if [[ -n "${WG_PANEL_MTU}" ]] && (! [[ "${WG_PANEL_MTU}" =~ ^[0-9]+$ ]] || (( 10#${WG_PANEL_MTU} <= 0 ))); then
            printf '  %bINVALID%b WG_PANEL_MTU\n' "${RED}" "${NC}"; missing=1
        fi
        if [[ -n "${WG_PANEL_KEEPALIVE}" ]] && ! [[ "${WG_PANEL_KEEPALIVE}" =~ ^[0-9]+$ ]]; then
            printf '  %bINVALID%b WG_PANEL_KEEPALIVE\n' "${RED}" "${NC}"; missing=1
        fi
    fi

    return "${missing}"
}

# ============================================================
# Config editors (in place)
# ============================================================

# ─── FIX #5: same tokenize/atomic logic as apply_config_values ───
_set_config_raw() {
    local key="$1"
    local raw="$2"
    CFG_KEY="${key}" CFG_RAW="${raw}" "${PYTHON_BIN}" - "${CONFIG_FILE}" <<'PY'
import io, os, re, sys, tokenize
path = sys.argv[1]
key = os.environ["CFG_KEY"]
raw = os.environ["CFG_RAW"]

with open(path, "r", encoding="utf-8") as f:
    text = f.read()

replacement = f"{key} = {raw}"
pattern = re.compile(rf"(?m)^([ \t]*){re.escape(key)}([ \t]*=[^\n]*)")

def split_comment(line):
    try:
        for tok in tokenize.generate_tokens(io.StringIO(line + "\n").readline):
            if tok.type == tokenize.COMMENT:
                return tok.string
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return ""

def atomic_write(path, body):
    st = os.stat(path)
    tmp = path + ".tmp"
    mode = st.st_mode & 0o777
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        if mode != 0o600:
            os.chmod(tmp, mode)
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except PermissionError:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

def repl(match):
    comment = split_comment(match.group(0))
    suffix = f"  {comment}" if comment else ""
    return f"{match.group(1)}{replacement}{suffix}"

if pattern.search(text):
    text = pattern.sub(repl, text, count=1)
else:
    if text and not text.endswith("\n"):
        text += "\n"
    text += replacement + "\n"

atomic_write(path, text)
PY
}

set_config_value() {
    local key="$1"
    local value="$2"
    local quoted
    quoted="$(CFG_VAL="${value}" "${PYTHON_BIN}" -c 'import os,sys; sys.stdout.write(repr(os.environ["CFG_VAL"]))')"
    _set_config_raw "${key}" "${quoted}"
}

set_config_integer() {
    local key="$1" value="$2"
    [[ "${value}" =~ ^-?[0-9]+$ ]] || die "${key} must be an integer (negative allowed)."
    _set_config_raw "${key}" "${value}"
}

set_config_float() {
    local key="$1" value="$2"
    [[ "${value}" =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "${key} must be a non-negative number."
    _set_config_raw "${key}" "${value}"
}

set_config_boolean() {
    local key="$1" value="$2"
    local normalized="${value,,}"
    local raw
    case "${normalized}" in
        true)  raw="True" ;;
        false) raw="False" ;;
        none)  raw="None" ;;
        *)     die "${key} must be True, False or None." ;;
    esac
    _set_config_raw "${key}" "${raw}"
}

set_config_literal() {
    local key="$1" value="$2"
    _set_config_raw "${key}" "${value}"
}

# ============================================================
# Prompt helpers
# ============================================================

describe() {
    local text="$1"
    local example="${2:-}"
    printf '%b  ℹ %s%b\n' "${CYAN}" "${text}" "${NC}" > /dev/tty
    if [[ -n "${example}" ]]; then
        printf '%b    Example: %b%s%b\n' "${DIM}" "${YELLOW}" "${example}" "${NC}" > /dev/tty
    fi
}

mask_secret() {
    local v="$1"
    if [[ -z "${v}" || "${v}" == "None" ]]; then
        printf '%s' "${v}"
        return
    fi
    if (( ${#v} <= 8 )); then
        printf '***'
    else
        printf '%s...%s' "${v:0:4}" "${v: -4}"
    fi
}

prompt_for_value() {
    local label="$1"
    local result_var="$2"
    local _pfv_value=""

    while true; do
        if ! read_tty "${label}: " _pfv_value; then
            die "Could not read input from the terminal."
        fi
        if [[ -n "${_pfv_value}" ]]; then
            printf -v "${result_var}" '%s' "${_pfv_value}"
            return 0
        fi
        log_warning "${label} cannot be empty."
    done
}

prompt_optional_value() {
    local label="$1"
    local result_var="$2"
    local default_val="${3:-}"
    local _pov_value=""

    if [[ -n "${default_val}" ]]; then
        printf '%s [%s] (press Enter to keep, or type "none" to clear): ' "${label}" "${default_val}" > /dev/tty
    else
        printf '%s (optional, press Enter to skip): ' "${label}" > /dev/tty
    fi

    if ! IFS= read -r _pov_value <&3; then
        die "Could not read input from the terminal."
    fi

    _pov_value="${_pov_value%$'\r'}"
    _pov_value="${_pov_value#"${_pov_value%%[![:space:]]*}"}"
    _pov_value="${_pov_value%"${_pov_value##*[![:space:]]}"}"

    if [[ -z "${_pov_value}" ]]; then
        _pov_value="${default_val}"
    elif [[ "${_pov_value,,}" == "none" ]]; then
        _pov_value=""
    fi

    printf -v "${result_var}" '%s' "${_pov_value}"
}

prompt_for_secret() {
    local label="$1"
    local result_var="$2"
    local _pfs_value=""

    while true; do
        if ! read_secret_tty "${label}: " _pfs_value; then
            die "Could not read input from the terminal."
        fi
        if [[ -n "${_pfs_value}" ]]; then
            printf -v "${result_var}" '%s' "${_pfs_value}"
            return 0
        fi
        log_warning "${label} cannot be empty."
    done
}

prompt_admin_id() {
    local value=""
    while true; do
        if ! read_tty "ADMIN_ID: " value; then
            die "Could not read input from the terminal."
        fi
        if [[ "${value}" =~ ^[0-9]+$ && "${value}" != "0" ]]; then
            ADMIN_ID="${value}"
            return
        fi
        log_warning "ADMIN_ID must contain digits only (and not 0)."
    done
}

prompt_log_channel_id() {
    local value=""
    describe "Numeric group/channel ID for event logs (channels start with -100; leave empty to disable)" "-1001234567890 (or empty)"

    if ! read_tty "LOG_CHANNEL_ID: " value; then
        die "Could not read input from the terminal."
    fi

    value="${value%$'\r'}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"

    if [[ -z "${value}" ]]; then
        LOG_CHANNEL_ID="None"
        return
    fi

    while true; do
        if [[ "${value}" =~ ^-?[0-9]+$ ]]; then
            LOG_CHANNEL_ID="${value}"
            return
        fi
        log_warning "LOG_CHANNEL_ID must be a number (negative allowed) or empty."
        if ! read_tty "LOG_CHANNEL_ID: " value; then
            die "Could not read input from the terminal."
        fi
        value="${value%$'\r'}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        if [[ -z "${value}" ]]; then
            LOG_CHANNEL_ID="None"
            return
        fi
    done
}

prompt_card_number() {
    local value=""
    while true; do
        if ! read_tty "BANK_CARD_NUMBER: " value; then
            die "Could not read input from the terminal."
        fi
        value="${value%$'\r'}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        if [[ "${value}" =~ ^[0-9]{16}$ ]]; then
            BANK_CARD_NUMBER="${value}"
            return
        fi
        log_warning "BANK_CARD_NUMBER must contain exactly 16 digits."
    done
}

prompt_http_url() {
    local label="$1"
    local result_var="$2"
    local value=""
    while true; do
        if ! read_tty "${label}: " value; then
            die "Could not read input from the terminal."
        fi
        value="${value%$'\r'}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        if [[ "${value}" =~ ^https?:// ]]; then
            printf -v "${result_var}" '%s' "${value}"
            return
        fi
        log_warning "${label} must start with http:// or https://."
    done
}

prompt_sub_url() {
    local label="$1"
    local result_var="$2"
    local default_val="${!result_var:-auto}"
    [[ -z "${default_val}" || "${default_val}" == "https://sub.Domain.com"* ]] && default_val="auto"
    local raw_val=""
    while true; do
        if ! read_tty "${label} [${default_val}]: " raw_val; then
            die "Could not read input from the terminal."
        fi
        # Strip carriage returns, leading/trailing whitespace, and enclosing quotes
        local value="${raw_val%$'\r'}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        value="${value#[\'\"]}"
        value="${value%[\'\"]}"

        if [[ -z "${value}" ]]; then
            value="${default_val}"
        fi

        local val_lower="${value,,}"
        if [[ "${val_lower}" == "auto" || "${val_lower}" == "none" ]]; then
            printf -v "${result_var}" '%s' "auto"
            return 0
        elif [[ "${value}" =~ ^https?:// ]]; then
            printf -v "${result_var}" '%s' "${value}"
            return 0
        fi
        log_warning "${label} must be 'auto' or start with http:// or https://."
    done
}

prompt_with_default() {
    local label="$1"
    local default="$2"
    local result_var="$3"
    local _pwd_value=""

    if ! read_tty "${label} [${default}]: " _pwd_value; then
        die "Could not read input from the terminal."
    fi
    _pwd_value="${_pwd_value#"${_pwd_value%%[![:space:]]*}"}"
    _pwd_value="${_pwd_value%"${_pwd_value##*[![:space:]]}"}"
    [[ -z "${_pwd_value}" ]] && _pwd_value="${default}"
    printf -v "${result_var}" '%s' "${_pwd_value}"
}

prompt_float() {
    local label="$1"
    local default="$2"
    local result_var="$3"
    local value=""

    while true; do
        prompt_with_default "${label}" "${default}" value
        if [[ "${value}" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
            if [[ "${label}" == "GEMINI_TEMPERATURE" ]] && \
               ! awk -v v="${value}" 'BEGIN{exit !(v>=0 && v<=1)}'; then
                log_warning "${label} must be between 0.0 and 1.0."
                continue
            fi
            printf -v "${result_var}" '%s' "${value}"
            return
        fi
        log_warning "${label} must be a number."
    done
}

# ─── FIX (Other-1): force base-10 so "08" doesn't trigger octal error ───
prompt_positive_int() {
    local label="$1"
    local default="$2"
    local result_var="$3"
    local value=""

    while true; do
        prompt_with_default "${label}" "${default}" value
        if [[ "${value}" =~ ^[0-9]+$ ]] && (( 10#${value} > 0 )); then
            printf -v "${result_var}" '%s' "${value}"
            return
        fi
        log_warning "${label} must be a positive integer."
    done
}

# ============================================================
# Interactive panel: edit all config keys
# ============================================================

edit_all_config_keys() {
    while true; do
        clear > /dev/tty 2>/dev/null || true
        [[ -f "${CONFIG_FILE}" ]] || { log_error "config.py not found."; return 1; }
        extract_config_values || { log_error "config.py cannot be parsed."; return 1; }

        draw_header "Edit Configuration Keys"

        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}"  1 "${NC}" "BOT_TOKEN"            "$(mask_secret "${BOT_TOKEN}")"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}"  2 "${NC}" "ADMIN_ID"             "${ADMIN_ID}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}"  3 "${NC}" "LOG_BOT_TOKEN"        "$(mask_secret "${LOG_BOT_TOKEN}")"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}"  4 "${NC}" "LOG_CHANNEL_ID"       "${LOG_CHANNEL_ID}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}"  5 "${NC}" "BANK_CARD_NUMBER"     "${BANK_CARD_NUMBER}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}"  6 "${NC}" "BANK_CARD_HOLDER"     "${BANK_CARD_HOLDER}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}"  7 "${NC}" "BANK_CARD_HOLDER_EN"  "${BANK_CARD_HOLDER_EN:-<not set>}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}"  8 "${NC}" "BANK_NAME"            "${BANK_NAME}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}"  9 "${NC}" "BANK_NAME_EN"         "${BANK_NAME_EN:-<not set>}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 10 "${NC}" "SENAI_PANEL_URL"      "${SENAI_PANEL_URL}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 11 "${NC}" "SENAI_PANEL_USERNAME" "${SENAI_PANEL_USERNAME}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 12 "${NC}" "SENAI_PANEL_PASSWORD" "$(mask_secret "${SENAI_PANEL_PASSWORD}")"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 13 "${NC}" "SENAI_SUB_URL"        "${SENAI_SUB_URL}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 14 "${NC}" "SUPPORT_USERNAME"     "${SUPPORT_USERNAME}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 15 "${NC}" "GEMINI_ENABLED"       "${GEMINI_ENABLED}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 16 "${NC}" "GEMINI_API_KEY"       "$(mask_secret "${GEMINI_API_KEY}")"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 17 "${NC}" "GEMINI_MODEL"         "${GEMINI_MODEL}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 18 "${NC}" "GEMINI_TEMPERATURE"   "${GEMINI_TEMPERATURE}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 19 "${NC}" "GEMINI_MAX_TOKENS"    "${GEMINI_MAX_TOKENS}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 20 "${NC}" "GEMINI_DAILY_LIMIT"   "${GEMINI_DAILY_LIMIT}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 21 "${NC}" "WG_PANEL_ENABLED"     "${WG_PANEL_ENABLED}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 22 "${NC}" "WG_PANEL_URL"         "${WG_PANEL_URL:-<not set>}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 23 "${NC}" "WG_PANEL_API_KEY"     "$( [[ -n "${WG_PANEL_API_KEY}" ]] && mask_secret "${WG_PANEL_API_KEY}" || printf '<optional/empty>' )"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 24 "${NC}" "WG_PANEL_CONFIG_FILE" "${WG_PANEL_CONFIG_FILE:-wg0.conf}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 25 "${NC}" "WG_PANEL_DNS"         "${WG_PANEL_DNS:-1.1.1.1, 8.8.8.8}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 26 "${NC}" "WG_PANEL_MTU"         "${WG_PANEL_MTU:-1280}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 27 "${NC}" "WG_PANEL_KEEPALIVE"   "${WG_PANEL_KEEPALIVE:-25}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 28 "${NC}" "WG_PANEL_ALLOWED_IPS" "${WG_PANEL_ALLOWED_IPS:-0.0.0.0/0, ::/0}"
        printf '  %b%2d)%b %-22s : %s\n' "${PURPLE_LIGHT}" 29 "${NC}" "WG_PANEL_FIRST_USAGE" "${WG_PANEL_FIRST_USAGE:-False}"
        printf '\n'
        printf '  %b 0)%b Back to main menu (or b)\n' "${ORCHID}" "${NC}"
        printf '\n'

        local choice=""
        if ! read_tty "Select a key to edit: " choice; then
            return 0
        fi

        case "${choice}" in
            1) describe "Main Telegram Bot Token (obtained from @BotFather)" "1234567890:ABCdefGhIJKlmNoPQRsTUVwxyZ_1234567"
               prompt_for_secret "BOT_TOKEN" BOT_TOKEN
               set_config_value "BOT_TOKEN" "${BOT_TOKEN}"
               log_success "BOT_TOKEN updated." ;;
            2) describe "Admin numeric Telegram User ID (obtained from @myidbot or @userinfobot)" "123456789"
               prompt_admin_id
               set_config_integer "ADMIN_ID" "${ADMIN_ID}"
               log_success "ADMIN_ID updated." ;;
            3) describe "Secondary Log Bot Token for posting logs to channel (from @BotFather)" "9876543210:ZYXwvutsrqPOnmlkjIHGfedcba_7654321"
               prompt_for_secret "LOG_BOT_TOKEN" LOG_BOT_TOKEN
               set_config_value "LOG_BOT_TOKEN" "${LOG_BOT_TOKEN}"
               log_success "LOG_BOT_TOKEN updated." ;;
            4) prompt_log_channel_id
               if [[ "${LOG_CHANNEL_ID}" == "None" ]]; then
                   set_config_literal "LOG_CHANNEL_ID" "None"
               else
                   set_config_integer "LOG_CHANNEL_ID" "${LOG_CHANNEL_ID}"
               fi
               log_success "LOG_CHANNEL_ID updated." ;;
            5) describe "16-digit bank card number for user payments (digits only, no spaces)" "6037997112345678"
               prompt_card_number
               set_config_value "BANK_CARD_NUMBER" "${BANK_CARD_NUMBER}"
               log_success "BANK_CARD_NUMBER updated." ;;
            6) describe "Full name of the bank card holder" "Navid Mohammadi"
               prompt_for_value "BANK_CARD_HOLDER" BANK_CARD_HOLDER
               set_config_value "BANK_CARD_HOLDER" "${BANK_CARD_HOLDER}"
               log_success "BANK_CARD_HOLDER updated." ;;
            7) describe "Full name of the bank card holder in English (optional, for English users; press Enter to keep)" "Navid Mohammadi"
               prompt_optional_value "BANK_CARD_HOLDER_EN" BANK_CARD_HOLDER_EN "${BANK_CARD_HOLDER_EN}"
               set_config_value "BANK_CARD_HOLDER_EN" "${BANK_CARD_HOLDER_EN}"
               log_success "BANK_CARD_HOLDER_EN updated." ;;
            8) describe "Name of the issuing bank" "Blue Bank (or Mellat)"
               prompt_for_value "BANK_NAME" BANK_NAME
               set_config_value "BANK_NAME" "${BANK_NAME}"
               log_success "BANK_NAME updated." ;;
            9) describe "Name of the issuing bank in English (optional, for English users; press Enter to keep)" "Blue Bank (or Mellat)"
               prompt_optional_value "BANK_NAME_EN" BANK_NAME_EN "${BANK_NAME_EN}"
               set_config_value "BANK_NAME_EN" "${BANK_NAME_EN}"
               log_success "BANK_NAME_EN updated." ;;
            10) describe "Full Sanaei 3X-UI panel URL with port and admin web base path" "https://panel.Domain.com:2053/c7UvLu2tMjFjP8BwiW"
               prompt_http_url "SENAI_PANEL_URL" SENAI_PANEL_URL
               set_config_value "SENAI_PANEL_URL" "${SENAI_PANEL_URL}"
               log_success "SENAI_PANEL_URL updated." ;;
            11) describe "Admin username for Sanaei panel login" "admin"
               prompt_for_value "SENAI_PANEL_USERNAME" SENAI_PANEL_USERNAME
               set_config_value "SENAI_PANEL_USERNAME" "${SENAI_PANEL_USERNAME}"
               log_success "SENAI_PANEL_USERNAME updated." ;;
            12) describe "Admin password for Sanaei panel login" "MySecretPassword@123"
                prompt_for_secret "SENAI_PANEL_PASSWORD" SENAI_PANEL_PASSWORD
                set_config_value "SENAI_PANEL_PASSWORD" "${SENAI_PANEL_PASSWORD}"
                log_success "SENAI_PANEL_PASSWORD updated." ;;
            13) describe "Client subscription URL (optional: press Enter for 'auto' to fetch from panel)" "auto (or custom: https://sub.Domain.com:2083/sub)"
                prompt_sub_url "SENAI_SUB_URL" SENAI_SUB_URL
                set_config_value "SENAI_SUB_URL" "${SENAI_SUB_URL}"
                log_success "SENAI_SUB_URL updated." ;;
            14) describe "Telegram support username for user inquiries (must start with @)" "@my_support"
                prompt_for_value "SUPPORT_USERNAME" SUPPORT_USERNAME
                set_config_value "SUPPORT_USERNAME" "${SUPPORT_USERNAME}"
                log_success "SUPPORT_USERNAME updated." ;;
            15) describe "Enable Google Gemini AI assistant feature (true or false)" "true or false"
                local gem=""
                if ! read_tty "Enable Gemini? [true/false/none]: " gem; then
                    die "Could not read input."
                fi
                gem="${gem,,}"
                case "${gem}" in
                    true|false|none) ;;
                    *) log_warning "Must be true, false or none."; continue ;;
                esac
                set_config_boolean "GEMINI_ENABLED" "${gem}"
                GEMINI_ENABLED="True"
                [[ "${gem}" == "false" ]] && GEMINI_ENABLED="False"
                [[ "${gem}" == "none"  ]] && GEMINI_ENABLED="None"
                log_success "GEMINI_ENABLED updated." ;;
            16) describe "Google Gemini API Key (obtained from https://aistudio.google.com/)" "AIzaSyD-1234567890abcdefghijklmnopqrstuv"
                prompt_for_secret "GEMINI_API_KEY" GEMINI_API_KEY
                set_config_value "GEMINI_API_KEY" "${GEMINI_API_KEY}"
                log_success "GEMINI_API_KEY updated." ;;
            17) describe "Google Gemini model name to use" "gemini-2.5-flash (or gemini-1.5-flash)"
                prompt_with_default "GEMINI_MODEL" "${GEMINI_MODEL:-gemini-2.5-flash}" GEMINI_MODEL
                set_config_value "GEMINI_MODEL" "${GEMINI_MODEL}"
                log_success "GEMINI_MODEL updated." ;;
            18) describe "AI response randomness/creativity (float between 0.0 and 1.0)" "0.7"
                prompt_float "GEMINI_TEMPERATURE" "${GEMINI_TEMPERATURE:-0.7}" GEMINI_TEMPERATURE
                set_config_float "GEMINI_TEMPERATURE" "${GEMINI_TEMPERATURE}"
                log_success "GEMINI_TEMPERATURE updated." ;;
            19) describe "Maximum response token length for AI generation" "90 (or 150)"
                prompt_positive_int "GEMINI_MAX_TOKENS" "${GEMINI_MAX_TOKENS:-90}" GEMINI_MAX_TOKENS
                set_config_integer "GEMINI_MAX_TOKENS" "${GEMINI_MAX_TOKENS}"
                log_success "GEMINI_MAX_TOKENS updated." ;;
            20) describe "Daily free AI questions limit per user" "3 (or 5)"
                prompt_positive_int "GEMINI_DAILY_LIMIT" "${GEMINI_DAILY_LIMIT:-3}" GEMINI_DAILY_LIMIT
                set_config_integer "GEMINI_DAILY_LIMIT" "${GEMINI_DAILY_LIMIT}"
                log_success "GEMINI_DAILY_LIMIT updated." ;;
            21) describe "Enable secondary Azumi67 WireGuard Panel (true or false)" "true or false"
                local wg_en=""
                if ! read_tty "Enable WireGuard Panel? [true/false]: " wg_en; then
                    die "Could not read input."
                fi
                wg_en="${wg_en,,}"
                case "${wg_en}" in
                    true|false) ;;
                    *) log_warning "Must be true or false."; continue ;;
                esac
                set_config_boolean "WG_PANEL_ENABLED" "${wg_en}"
                WG_PANEL_ENABLED="False"
                [[ "${wg_en}" == "true" ]] && WG_PANEL_ENABLED="True"
                log_success "WG_PANEL_ENABLED updated." ;;
            22) describe "Secondary WireGuard Panel base URL with port" "http://1.2.3.4:5000 (or https://wg.example.com)"
                prompt_http_url "WG_PANEL_URL" WG_PANEL_URL
                set_config_value "WG_PANEL_URL" "${WG_PANEL_URL}"
                log_success "WG_PANEL_URL updated." ;;
            23) describe "WireGuard Panel API Token (optional/arbitrary — leave empty if panel does not enforce token auth)" "my-wg-api-token"
                prompt_optional_value "WG_PANEL_API_KEY" WG_PANEL_API_KEY "${WG_PANEL_API_KEY}"
                set_config_value "WG_PANEL_API_KEY" "${WG_PANEL_API_KEY}"
                log_success "WG_PANEL_API_KEY updated." ;;
            24) describe "Default WireGuard interface config filename on WG panel" "wg0.conf"
                prompt_with_default "WG_PANEL_CONFIG_FILE" "${WG_PANEL_CONFIG_FILE:-wg0.conf}" WG_PANEL_CONFIG_FILE
                [[ "${WG_PANEL_CONFIG_FILE}" != *.conf ]] && WG_PANEL_CONFIG_FILE="${WG_PANEL_CONFIG_FILE}.conf"
                set_config_value "WG_PANEL_CONFIG_FILE" "${WG_PANEL_CONFIG_FILE}"
                log_success "WG_PANEL_CONFIG_FILE updated." ;;
            25) describe "Default DNS servers written to created WireGuard peers" "1.1.1.1, 8.8.8.8"
                prompt_with_default "WG_PANEL_DNS" "${WG_PANEL_DNS:-1.1.1.1, 8.8.8.8}" WG_PANEL_DNS
                set_config_value "WG_PANEL_DNS" "${WG_PANEL_DNS}"
                log_success "WG_PANEL_DNS updated." ;;
            26) describe "Default MTU value for WireGuard peers" "1280"
                prompt_positive_int "WG_PANEL_MTU" "${WG_PANEL_MTU:-1280}" WG_PANEL_MTU
                set_config_integer "WG_PANEL_MTU" "${WG_PANEL_MTU}"
                log_success "WG_PANEL_MTU updated." ;;
            27) describe "Persistent Keepalive interval in seconds (0 or positive integer)" "25"
                local _ka=""
                while true; do
                    prompt_with_default "WG_PANEL_KEEPALIVE" "${WG_PANEL_KEEPALIVE:-25}" _ka
                    if [[ "${_ka}" =~ ^[0-9]+$ ]]; then
                        WG_PANEL_KEEPALIVE="${_ka}"
                        break
                    fi
                    log_warning "WG_PANEL_KEEPALIVE must be a non-negative integer."
                done
                set_config_integer "WG_PANEL_KEEPALIVE" "${WG_PANEL_KEEPALIVE}"
                log_success "WG_PANEL_KEEPALIVE updated." ;;
            28) describe "Default AllowedIPs written to WireGuard peers" "0.0.0.0/0, ::/0"
                prompt_with_default "WG_PANEL_ALLOWED_IPS" "${WG_PANEL_ALLOWED_IPS:-0.0.0.0/0, ::/0}" WG_PANEL_ALLOWED_IPS
                set_config_value "WG_PANEL_ALLOWED_IPS" "${WG_PANEL_ALLOWED_IPS}"
                log_success "WG_PANEL_ALLOWED_IPS updated." ;;
            29) describe "Start peer expiry countdown after first connection? (true/false)" "false"
                local wg_fu=""
                if ! read_tty "Start countdown on first connection? [true/false]: " wg_fu; then
                    die "Could not read input."
                fi
                wg_fu="${wg_fu,,}"
                case "${wg_fu}" in
                    true|false) ;;
                    *) log_warning "Must be true or false."; continue ;;
                esac
                set_config_boolean "WG_PANEL_FIRST_USAGE" "${wg_fu}"
                WG_PANEL_FIRST_USAGE="False"
                [[ "${wg_fu}" == "true" ]] && WG_PANEL_FIRST_USAGE="True"
                log_success "WG_PANEL_FIRST_USAGE updated." ;;
            0|b|B|back|q|quit) return 0 ;;
            *) log_warning "Invalid option."; continue ;;
        esac

        chmod 600 "${CONFIG_FILE}" 2>/dev/null || true
        log_info "config.py updated in place."

        # ─── FIX (Other-2): offer a restart ───
        if service_is_active; then
            if ask_yes_no "Restart ${SERVICE_NAME} to apply changes now? [Y/n]: " "y"; then
                systemctl restart "${SERVICE_NAME}" >/dev/null 2>&1 || true
                sleep 3
                if service_is_active; then
                    log_success "Service restarted."
                else
                    log_warning "Service failed to restart; check journalctl -u ${SERVICE_NAME}."
                fi
            fi
        fi
    done
}

# ============================================================
# Setup Link — Shared helpers
# ============================================================

parse_setup_link() {
    local link="$1"
    local url_var="$2"
    local pass_var="$3"

    local parsed_url="${link%%#*}"
    local parsed_password="${link##*#}"

    if [[ -z "$parsed_url" || -z "$parsed_password" || "$parsed_url" == "$link" ]]; then
        return 1
    fi

    if [[ ! "$parsed_url" =~ ^(https?|file):// ]]; then
        return 1
    fi

    printf -v "$url_var" '%s' "$parsed_url"
    printf -v "$pass_var" '%s' "$parsed_password"
    return 0
}

read_setup_link_from_tty() {
    local target_var="$1"
    local value=""

    printf '\n' > /dev/tty
    printf '%bPaste the Setup Link from the source server:%b\n' \
        "${BOLD}" "${NC}" > /dev/tty
    printf 'Format: https://host/file#password\n\n' > /dev/tty
    printf 'Setup link: ' > /dev/tty

    if ! IFS= read -r value <&3; then
        return 1
    fi

    value="$(printf '%s' "$value" | tr -d '[:space:]')"

    if [[ -z "$value" ]]; then
        return 1
    fi

    printf -v "$target_var" '%s' "$value"
    return 0
}

# ============================================================
# Setup Link — Create (source server)
# ============================================================

prune_old_setup_archives() {
    local files
    mapfile -t files < <(
        find /root -maxdepth 1 -type f -name 'velorabot-setup-*.enc' \
            -printf '%T@ %p\n' 2>/dev/null \
            | sort -rn | awk -v k="${BACKUP_KEEP}" 'NR>k {print $2}'
    )
    local f
    for f in "${files[@]}"; do
        [[ -n "${f}" ]] || continue
        log_info "Pruning old setup archive: ${f}"
        rm -f -- "${f}"
    done
}

_try_upload_setup() {
    local host_label="$1"
    local url_endpoint="$2"
    shift 2

    log_info "Trying ${host_label}..."
    local raw_resp http_code body
    raw_resp="$(
        curl -sSL --max-time 600 --retry 2 --retry-delay 2 \
            -w $'\n%{http_code}' \
            "$@" \
            "$url_endpoint" \
            2>>"$LOG_FILE" || true
    )"
    http_code="$(printf '%s' "$raw_resp" | tail -n1 | tr -d '\r\n')"
    body="$(printf '%s' "$raw_resp" | sed '$d' | tr -d '\r' | head -n1)"

    if [[ "$http_code" =~ ^2[0-9][0-9]$ ]] && [[ "$body" =~ ^https?:// ]]; then
        log_success "Uploaded to ${host_label}"
        printf '%s' "$body"
        return 0
    fi

    local preview="${body:0:80}"
    log_warning "${host_label} upload failed (HTTP ${http_code:-000}${preview:+, response: ${preview}})"
    return 1
}

_try_upload_bashupload() {
    local enc_file="$1"
    local user_agent="$2"
    log_info "Trying bashupload.com..."
    local raw_resp http_code body url
    raw_resp="$(
        curl -sSL --max-time 600 --retry 2 --retry-delay 2 \
            -w $'\n%{http_code}' \
            -H "User-Agent: ${user_agent}" \
            -T "$enc_file" \
            "https://bashupload.com/setup.enc" \
            2>>"$LOG_FILE" || true
    )"
    http_code="$(printf '%s' "$raw_resp" | tail -n1 | tr -d '\r\n')"
    body="$(printf '%s' "$raw_resp" | sed '$d' | tr -d '\r')"
    url="$(printf '%s\n' "$body" | grep -Eo 'https://bashupload\.com/[^[:space:]"<>]+' | head -n1 || true)"

    if [[ "$http_code" =~ ^2[0-9][0-9]$ ]] && [[ -n "$url" ]]; then
        [[ "$url" != *"?"* ]] && url="${url}?download=1"
        log_success "Uploaded to bashupload.com"
        printf '%s' "$url"
        return 0
    fi

    local preview
    preview="$(printf '%s' "$body" | head -n1 | cut -c1-80)"
    log_warning "bashupload.com upload failed (HTTP ${http_code:-000}${preview:+, response: ${preview}})"
    return 1
}

_try_upload_tmpfiles() {
    local enc_file="$1"
    local user_agent="$2"
    log_info "Trying tmpfiles.org..."
    local raw_resp http_code body dl_url
    raw_resp="$(
        curl -sSL --max-time 600 --retry 2 --retry-delay 2 \
            -w $'\n%{http_code}' \
            -H "User-Agent: ${user_agent}" \
            -F "file=@${enc_file}" \
            "https://tmpfiles.org/api/v1/upload" \
            2>>"$LOG_FILE" || true
    )"
    http_code="$(printf '%s' "$raw_resp" | tail -n1 | tr -d '\r\n')"
    body="$(printf '%s' "$raw_resp" | sed '$d' | tr -d '\r')"
    dl_url="$(
        TMP_BODY="$body" "${PYTHON_BIN}" - <<'PY' 2>/dev/null || true
import json, os
try:
    data = json.loads(os.environ.get("TMP_BODY", ""))
    url = str((data.get("data") or {}).get("url") or "").strip()
    if url.startswith(("http://", "https://")):
        url = url.replace("://tmpfiles.org/", "://tmpfiles.org/dl/", 1)
        if url.startswith("http://tmpfiles.org/"):
            url = "https://" + url[len("http://"):]
        print(url)
except Exception:
    pass
PY
    )"

    if [[ "$http_code" =~ ^2[0-9][0-9]$ ]] && [[ "$dl_url" =~ ^https?:// ]]; then
        log_success "Uploaded to tmpfiles.org"
        printf '%s' "$dl_url"
        return 0
    fi

    local preview
    preview="$(printf '%s' "$body" | head -n1 | cut -c1-80)"
    log_warning "tmpfiles.org upload failed (HTTP ${http_code:-000}${preview:+, response: ${preview}})"
    return 1
}

_compact_staged_sqlite() {
    local stage_data="$1"
    [[ -d "$stage_data" ]] || return 0
    "${PYTHON_BIN}" - "$stage_data" <<'PY'
import os, sqlite3, sys

root = sys.argv[1]
for dirpath, _dirs, files in os.walk(root):
    for fn in files:
        if not fn.endswith(".db"):
            continue
        db_path = os.path.join(dirpath, fn)
        before = os.path.getsize(db_path)
        wal_path = db_path + "-wal"
        shm_path = db_path + "-shm"
        try:
            conn = sqlite3.connect(db_path, timeout=30)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                conn.execute("VACUUM;")
                conn.commit()
            finally:
                conn.close()
            for sidecar in (wal_path, shm_path):
                if os.path.exists(sidecar):
                    try:
                        os.remove(sidecar)
                    except OSError:
                        pass
            after = os.path.getsize(db_path)
            saved = max(0, before - after)
            if saved > 1024:
                print(f"  Compacted {fn}: {before/1024:.1f} KB -> {after/1024:.1f} KB (saved {saved/1024:.1f} KB)")
        except Exception as exc:
            print(f"  Skipped SQLite compact for {fn}: {exc}")
PY
}

serve_setup_link_direct() {
    local enc_file="$1"
    local password="$2"
    [[ -f "$enc_file" ]] || return 1

    local public_ip=""
    public_ip="$(curl -4 -fsSL --max-time 5 https://api.ipify.org 2>/dev/null || true)"
    [[ -z "$public_ip" ]] && public_ip="$(curl -4 -fsSL --max-time 5 https://ifconfig.me 2>/dev/null || true)"
    [[ -z "$public_ip" ]] && public_ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
    public_ip="$(printf '%s' "$public_ip" | tr -d '[:space:]')"
    [[ -z "$public_ip" ]] && public_ip="<THIS_SERVER_IP>"

    local default_port
    default_port="$("${PYTHON_BIN}" -c 'import random; print(random.randint(20000, 55000))' 2>/dev/null || echo 38421)"
    local port="$default_port"
    prompt_with_default "Port for temporary direct transfer server" "$default_port" port
    if ! [[ "$port" =~ ^[0-9]+$ ]] || (( 10#$port < 1024 || 10#$port > 65535 )); then
        log_warning "Invalid port '${port}'; using ${default_port}."
        port="$default_port"
    fi

    local token
    token="$(openssl rand -hex 16)"
    local direct_link="http://${public_ip}:${port}/${token}/setup.enc#${password}"
    local restore_cmd
    restore_cmd="$(_format_restore_command)"

    draw_header "Direct Transfer Server Active (No Size Limit)"
    printf '%b🔒 IMPORTANT:%b Keep this link private. The server auto-stops right after 1 download (or 30 min timeout).\n\n' \
        "${YELLOW}${BOLD}" "${NC}"
    printf '%b🔗 Direct Setup Link:%b\n' "${BOLD}${LAVENDER}" "${NC}"
    printf '%b%s%b\n\n' "${GREEN}${BOLD}" "$direct_link" "${NC}"
    printf '%bOn the target server, run:%b\n' "${BOLD}" "${NC}"
    printf '  %s\n' "$restore_cmd"
    printf '  (then paste the Direct Setup Link above)\n\n'
    printf '%bNOTE:%b If a firewall (e.g. ufw) blocks port %s, temporarily allow it:\n' "${DIM}" "${NC}" "$port"
    printf '  ufw allow %s/tcp   (remove afterwards with: ufw delete allow %s/tcp)\n\n' "$port" "$port"
    log_info "Waiting up to 30 minutes for target server to download (press Ctrl+C to stop)..."

    "${PYTHON_BIN}" - "$enc_file" "$port" "$token" <<'PY'
import http.server, os, socketserver, sys, threading, time

enc_path = sys.argv[1]
port = int(sys.argv[2])
token = sys.argv[3]
allowed_path = f"/{token}/setup.enc"
file_size = os.path.getsize(enc_path)
done_event = threading.Event()
completed = {"ok": False}

class OneShotHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_HEAD(self):
        if self.path != allowed_path:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(file_size))
        self.end_headers()

    def do_GET(self):
        if self.path != allowed_path:
            self.send_response(404)
            self.end_headers()
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(file_size))
            self.send_header("Content-Disposition", 'attachment; filename="setup.enc"')
            self.end_headers()
            sent = 0
            with open(enc_path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    sent += len(chunk)
            if sent == file_size:
                completed["ok"] = True
                print(f"\n[ OK ] Transfer complete ({sent} bytes sent to {self.client_address[0]}). Stopping server.")
                done_event.set()
        except Exception as exc:
            print(f"\n[WARN] Client disconnected or error during transfer: {exc}")

class ReuseTCPServer(socketserver.TCPServer):
    allow_reuse_address = True

try:
    httpd = ReuseTCPServer(("0.0.0.0", port), OneShotHandler)
except OSError as exc:
    print(f"[FAIL] Could not bind port {port}: {exc}", file=sys.stderr)
    sys.exit(1)

httpd.timeout = 1.0
deadline = time.time() + 1800
try:
    while not done_event.is_set() and time.time() < deadline:
        httpd.handle_request()
except KeyboardInterrupt:
    print("\n[INFO] Direct transfer server stopped by user.")
finally:
    httpd.server_close()

if not completed["ok"]:
    sys.exit(2)
PY
    local srv_rc=$?
    if (( srv_rc == 0 )); then
        log_success "Direct transfer finished successfully."
        return 0
    fi
    return 1
}

_format_restore_command() {
    if [[ -x "${CLI_BIN}" ]]; then
        printf 'velorabot restore'
    else
        printf 'bash <(curl -Ls https://raw.githubusercontent.com/%s/%s/install.sh) restore' "${REPO_FULL}" "${BRANCH}"
    fi
}

create_setup_link() {
    draw_step "Creating Setup Link (Large-DB Ready)"

    [[ -d "$INSTALL_DIR" ]] || die "VeloraBot is not installed on this server."
    [[ -f "$CONFIG_FILE" ]] || die "config.py not found."
    [[ -d "$DATA_DIR" ]] || die "data/ folder not found."

    command -v openssl >/dev/null 2>&1 || \
        apt-get -o DPkg::Lock::Timeout=120 install -y -qq openssl >/dev/null 2>&1
    command -v openssl >/dev/null 2>&1 || die "openssl is required."
    command -v rsync >/dev/null 2>&1 || \
        apt-get -o DPkg::Lock::Timeout=120 install -y -qq rsync >/dev/null 2>&1
    command -v rsync >/dev/null 2>&1 || die "rsync is required."

    stop_service_if_active

    local work_dir="$TEMP_ROOT/setup-link"
    local stage_dir="$work_dir/stage"
    rm -rf "$work_dir"
    mkdir -p "$stage_dir/data"

    log_info "Staging data/ and config.py (excluding logs, backups, caches, images)..."
    if ! rsync -a \
        --exclude='/logs/' \
        --exclude='/logs/*' \
        --exclude='/backups/' \
        --exclude='/backups/*' \
        --exclude='/cache/' \
        --exclude='/cache/*' \
        --exclude='*.log' \
        --exclude='*.log.*' \
        --exclude='*.old' \
        --exclude='*.tmp' \
        --exclude='*.bak' \
        --exclude='*.backup' \
        --exclude='index.html' \
        --exclude='qr_*.png' \
        --exclude='*.png' \
        --exclude='__pycache__/' \
        --exclude='*.pyc' \
        "$DATA_DIR/" "$stage_dir/data/" 2>>"$LOG_FILE"; then
        if (( SERVICE_WAS_ACTIVE == 1 )); then
            systemctl start "$SERVICE_NAME" >/dev/null 2>&1 || true
        fi
        die "Failed to stage data/ directory."
    fi
    cp -a "$CONFIG_FILE" "$stage_dir/config.py"

    log_info "Compacting staged SQLite databases (checkpoint + VACUUM)..."
    _compact_staged_sqlite "$stage_dir/data" || true

    local staged_size
    staged_size="$(du -sh "$stage_dir/data" 2>/dev/null | cut -f1)"
    log_info "Staged data size: ${staged_size:-unknown}"
    log_info "Top 5 largest staged files:"
    find "$stage_dir/data" -type f -exec du -h {} + 2>/dev/null | sort -rh | head -n 5 | sed 's/^/    /' || true

    log_info "Compressing archive (gzip -9)..."
    if ! GZIP=-9 tar -czf "$work_dir/setup.tar.gz" -C "$stage_dir" data config.py 2>>"$LOG_FILE"; then
        if (( SERVICE_WAS_ACTIVE == 1 )); then
            systemctl start "$SERVICE_NAME" >/dev/null 2>&1 || true
        fi
        die "Failed to pack files."
    fi

    local raw_bytes
    raw_bytes="$(stat -c%s "$work_dir/setup.tar.gz" 2>/dev/null || wc -c < "$work_dir/setup.tar.gz")"
    if (( NON_INTERACTIVE == 0 )) && (( raw_bytes > 104857600 )) && [[ -f "$stage_dir/data/daily_usage.db" ]]; then
        local du_bytes
        du_bytes="$(stat -c%s "$stage_dir/data/daily_usage.db" 2>/dev/null || wc -c < "$stage_dir/data/daily_usage.db")"
        if (( du_bytes > 52428800 )); then
            local du_hr
            du_hr="$(du -h "$stage_dir/data/daily_usage.db" | cut -f1)"
            log_warning "daily_usage.db is ${du_hr} and the compressed archive exceeds 100 MB."
            if ask_yes_no "Omit daily_usage.db history to shrink the migration archive? [y/N]: " "n"; then
                rm -f -- "$stage_dir/data/daily_usage.db" "$work_dir/setup.tar.gz"
                if ! GZIP=-9 tar -czf "$work_dir/setup.tar.gz" -C "$stage_dir" data config.py 2>>"$LOG_FILE"; then
                    if (( SERVICE_WAS_ACTIVE == 1 )); then
                        systemctl start "$SERVICE_NAME" >/dev/null 2>&1 || true
                    fi
                    die "Failed to repack files."
                fi
                log_info "Repacked without daily_usage.db."
            fi
        fi
    fi

    local raw_size
    raw_size="$(du -h "$work_dir/setup.tar.gz" | cut -f1)"
    log_info "Compressed archive size: $raw_size"

    # ─── FIX (SL#2): hex password, no tr/head trimming ───
    local password
    password="$(openssl rand -hex 24)"

    log_info "Encrypting archive (AES-256-CBC, PBKDF2)..."
    # ─── FIX (SL#2): pass via env so it doesn't show in ps ───
    if ! SETUP_PASS="$password" openssl enc -aes-256-cbc -salt -pbkdf2 -iter 100000 \
        -in "$work_dir/setup.tar.gz" \
        -out "$work_dir/setup.enc" \
        -pass env:SETUP_PASS 2>>"$LOG_FILE"; then
        if (( SERVICE_WAS_ACTIVE == 1 )); then
            systemctl start "$SERVICE_NAME" >/dev/null 2>&1 || true
        fi
        die "Failed to encrypt archive."
    fi

    local enc_size enc_bytes
    enc_size="$(du -h "$work_dir/setup.enc" | cut -f1)"
    enc_bytes="$(stat -c%s "$work_dir/setup.enc" 2>/dev/null || wc -c < "$work_dir/setup.enc")"
    log_info "Encrypted size: $enc_size (${enc_bytes} bytes)"

    # ─── Preserve local copy BEFORE uploading so it is always safe ───
    local keep_file="/root/velorabot-setup-$(date +%Y%m%d_%H%M%S).enc"
    if cp -- "$work_dir/setup.enc" "$keep_file" 2>/dev/null; then
        chmod 600 "$keep_file"
        prune_old_setup_archives
    else
        keep_file=""
    fi

    log_info "Uploading to high-capacity temporary file host..."

    local upload_url=""
    local host_name=""
    local retention="a few days (host-dependent)"
    local user_agent="VeloraBot-Installer/2.0 (https://github.com/navidmn56/VeloraBot)"

    local lim_litterbox=$((1000 * 1024 * 1024))
    local lim_bashupload=$((50 * 1024 * 1024 * 1024))
    local lim_x0=$((500 * 1024 * 1024))
    local lim_uguu=$((125 * 1024 * 1024))
    local lim_tmpfiles=$((95 * 1024 * 1024))
    local lim_beacon=$((20 * 1024 * 1024))

    if (( enc_bytes <= lim_litterbox )) && upload_url="$(_try_upload_setup "litterbox.catbox.moe" "https://litterbox.catbox.moe/resources/internals/api.php" \
        -H "User-Agent: ${user_agent}" -F "reqtype=fileupload" -F "time=72h" -F "fileToUpload=@$work_dir/setup.enc")"; then
        host_name="litterbox.catbox.moe"
        retention="72 hours"
    elif (( enc_bytes <= lim_bashupload )) && upload_url="$(_try_upload_bashupload "$work_dir/setup.enc" "$user_agent")"; then
        host_name="bashupload.com"
        retention="3 days (1 download)"
    elif (( enc_bytes <= lim_x0 )) && upload_url="$(_try_upload_setup "x0.at" "https://x0.at/" \
        -H "User-Agent: ${user_agent}" -F "file=@$work_dir/setup.enc")"; then
        host_name="x0.at"
        retention="3 to 100 days (size-dependent)"
    elif (( enc_bytes <= lim_uguu )) && upload_url="$(_try_upload_setup "uguu.se" "https://uguu.se/upload?output=text" \
        -H "User-Agent: ${user_agent}" -F "files[]=@$work_dir/setup.enc")"; then
        host_name="uguu.se"
        retention="3 hours (uguu.se)"
    elif (( enc_bytes <= lim_tmpfiles )) && upload_url="$(_try_upload_tmpfiles "$work_dir/setup.enc" "$user_agent")"; then
        host_name="tmpfiles.org"
        retention="1 hour (tmpfiles.org)"
    elif (( enc_bytes <= lim_beacon )) && upload_url="$(_try_upload_setup "beacon.host" "https://beacon.host/v1/upload" \
        -H "User-Agent: ${user_agent}" -F "file=@$work_dir/setup.enc")"; then
        host_name="beacon.host"
        retention="a few days (host-dependent)"
    else
        upload_url=""
    fi

    # ─── FIX (SL#7): ask whether to keep source online (split-brain) ───
    local keep_stopped=0
    if (( SERVICE_WAS_ACTIVE == 1 )); then
        if ask_yes_no "Keep the bot STOPPED here (recommended for migration)? [Y/n]: " "y"; then
            keep_stopped=1
            SERVICE_WAS_ACTIVE=0
            systemctl disable "${SERVICE_NAME}" >/dev/null 2>&1 || true
            log_info "Service left stopped and disabled on this server."
        fi
    fi

    if (( keep_stopped == 0 )) && (( SERVICE_WAS_ACTIVE == 1 )); then
        systemctl start "$SERVICE_NAME" >/dev/null 2>&1 || true
    fi

    local keep_name restore_cmd
    keep_name="$(basename "${keep_file:-setup.enc}")"
    restore_cmd="$(_format_restore_command)"

    if [[ -z "$upload_url" ]]; then
        if (( NON_INTERACTIVE == 0 )); then
            log_warning "All external upload hosts failed or rejected this archive size (${enc_size})."
            if ask_yes_no "Start a temporary direct download link from this server? (No size limit, auto-stops after 1 download) [Y/n]: " "y"; then
                if serve_setup_link_direct "${keep_file:-$work_dir/setup.enc}" "$password"; then
                    return 0
                fi
            fi
        fi

        draw_header "Upload Failed — Manual Transfer Required"

        log_error "Could not upload to any host (litterbox / bashupload / x0.at / uguu / tmpfiles / beacon.host)."
        printf '\n'

        printf '%b📦 Manual Transfer Instructions:%b\n\n' "${BOLD}" "${NC}"

        printf '%b1. Archive (encrypted):%b\n' "${BOLD}" "${NC}"
        printf '   %s (%s)\n' "${keep_file:-$work_dir/setup.enc}" "$enc_size"
        printf '   (a copy is preserved under /root/ if available)\n\n'

        printf '%b2. Decryption password:%b\n' "${BOLD}" "${NC}"
        printf '   %b%s%b\n\n' "${GREEN}" "$password" "${NC}"

        printf '%b3. Transfer via scp:%b\n' "${BOLD}" "${NC}"
        printf '   scp root@<this-server>:%s /tmp/\n\n' "${keep_file:-$work_dir/setup.enc}"

        printf '%b4. On the target server, run (interactive — keeps password out of shell history):%b\n' "${BOLD}" "${NC}"
        printf '   %s\n' "${restore_cmd}"
        printf '   Then paste:\n'
        printf '   file:///tmp/%s#%s\n\n' "${keep_name}" "$password"

        return 1
    fi

    local setup_link="${upload_url}#${password}"

    draw_header "Setup Link Ready"

    printf '%b🔒 IMPORTANT:%b This link contains your FULL data + config.\n' \
        "${YELLOW}${BOLD}" "${NC}"
    printf '%bKeep it secret. Anyone with this link can restore your bot.%b\n\n' \
        "${YELLOW}" "${NC}"

    printf '%b🔗 Setup Link:%b\n' "${BOLD}${LAVENDER}" "${NC}"
    printf '%b%s%b\n\n' "${GREEN}${BOLD}" "$setup_link" "${NC}"

    printf '%bDetails:%b\n' "${BOLD}" "${NC}"
    printf '  Host         : %s\n' "$host_name"
    printf '  Encrypted    : %s\n' "$enc_size"
    printf '  Encryption   : AES-256-CBC + PBKDF2\n'
    printf '  Retention    : %s\n' "$retention"
    printf '  Local copy   : %s\n' "${keep_file:-<deleted with TEMP_ROOT>}"
    printf '\n'

    printf '%bHow to restore on another server (recommended — keeps password out of bash history):%b\n' "${BOLD}" "${NC}"
    printf '  %s\n' "${restore_cmd}"
    printf '  (then paste the Setup Link when prompted)\n\n'

    log_success "Setup link created successfully."
    return 0
}

# ============================================================
# Setup Link — Download & Decrypt  (FIX: validate archive, env-pass)
# ============================================================

download_and_decrypt_setup() {
    local url="$1"
    local password="$2"
    local staging="$3"

    command -v openssl >/dev/null 2>&1 || \
        apt-get -o DPkg::Lock::Timeout=120 install -y -qq openssl >/dev/null 2>&1
    command -v openssl >/dev/null 2>&1 || die "openssl is required."

    local work_dir="$TEMP_ROOT/restore"
    rm -rf "$work_dir"
    mkdir -p "$work_dir"

    if [[ "$url" == file://* ]]; then
        local local_path="${url#file://}"
        log_info "Using local file: $local_path"
        [[ -f "$local_path" ]] || die "Local file not found: $local_path"
        if ! cp -a "$local_path" "$work_dir/setup.enc"; then
            die "Failed to copy local archive."
        fi
        log_success "Local archive loaded."
    else
        log_info "Downloading encrypted archive..."
        if ! curl -fsSL --max-time 600 --retry 3 --retry-delay 2 \
            -H "User-Agent: VeloraBot-Installer/2.0" \
            -o "$work_dir/setup.enc" \
            "$url" 2>>"$LOG_FILE"; then
            die "Failed to download the setup archive from: $url"
        fi
        [[ -s "$work_dir/setup.enc" ]] || die "Downloaded archive is empty."
        local enc_size
        enc_size="$(du -h "$work_dir/setup.enc" | cut -f1)"
        log_success "Downloaded: $enc_size"
    fi

    log_info "Decrypting archive..."
    if ! SETUP_PASS="$password" openssl enc -d -aes-256-cbc -salt -pbkdf2 -iter 100000 \
        -in "$work_dir/setup.enc" \
        -out "$work_dir/setup.tar.gz" \
        -pass env:SETUP_PASS 2>>"$LOG_FILE"; then
        die "Failed to decrypt archive. The password or file may be invalid."
    fi
    log_success "Decryption successful."

    # ─── FIX (SL#4): reject links before extraction ───
    if tar -tvzf "$work_dir/setup.tar.gz" 2>/dev/null | awk '{print $1}' \
        | grep -qE '^[lh]'; then
        die "Archive contains symlinks or hardlinks; refusing to extract."
    fi

    # ─── FIX (SL#4): reject unexpected entries ───
    local bad_entries
    bad_entries="$(tar -tzf "$work_dir/setup.tar.gz" 2>/dev/null \
        | sed 's|^\./||' \
        | grep -Ev '^(data/|data$|config\.py$)' || true)"
    if [[ -n "$bad_entries" ]]; then
        die "Archive contains unexpected entries: $(echo "$bad_entries" | head -n5 | tr '\n' ' ')"
    fi

    rm -rf "$staging"
    mkdir -p "$staging"

    if ! tar --no-same-owner -xzf "$work_dir/setup.tar.gz" -C "$staging" 2>>"$LOG_FILE"; then
        die "Failed to extract the archive."
    fi

    [[ -d "$staging/data" ]] || die "Archive is missing data/ folder."
    [[ -f "$staging/config.py" ]] || die "Archive is missing config.py."

    # ─── FIX (SL#4): syntax-check config before touching live files ───
    if ! "${PYTHON_BIN}" -B -c \
        'import sys; compile(open(sys.argv[1], encoding="utf-8").read(), "config.py", "exec")' \
        "$staging/config.py" 2>>"$LOG_FILE"; then
        die "config.py in the archive has a syntax error; nothing was changed."
    fi

    log_success "Archive contents validated."
    return 0
}

# ============================================================
# Setup Link — Restore (target server)
# ============================================================

restore_from_setup_link() {
    local setup_link="$1"

    draw_step "Restoring from Setup Link"

    [[ -n "$setup_link" ]] || die "Setup link was not provided."

    local url=""
    local password=""

    if ! parse_setup_link "$setup_link" url password; then
        die "Invalid setup link. Expected format: https://host/file#password"
    fi

    log_info "URL      : ${url}"
    log_info "Password : (${#password} chars)"
    log_warning "Make sure the SOURCE server's bot is STOPPED before continuing,"
    log_warning "otherwise both servers will fight over the same Telegram token."

    local staging="$TEMP_ROOT/staging-restore"
    download_and_decrypt_setup "$url" "$password" "$staging"

    local has_install=0
    if [[ -d "$INSTALL_DIR" && -f "$INSTALL_DIR/main.py" ]]; then
        has_install=1
    fi

    # ─── FIX (SL#3): secure safety-backup dir ───
    local safety_backup=""
    if (( has_install == 1 )); then
        safety_backup="${BACKUP_ROOT}/pre-restore-$(date +%Y%m%d_%H%M%S)"
        install -d -m 700 "${BACKUP_ROOT}" "${safety_backup}"
        if [[ -d "$DATA_DIR" ]]; then
            tar -czf "$safety_backup/data.tar.gz" -C "$INSTALL_DIR" data 2>>"$LOG_FILE" || true
            chmod 600 "$safety_backup/data.tar.gz" 2>/dev/null || true
        fi
        if [[ -f "$CONFIG_FILE" ]]; then
            cp -a "$CONFIG_FILE" "$safety_backup/config.py" 2>/dev/null || true
            chmod 600 "$safety_backup/config.py" 2>/dev/null || true
        fi
        log_info "Safety backup: $safety_backup"
    fi

    if (( has_install == 0 )); then
        log_warning "VeloraBot is not installed. Deploying fresh files first..."
        prepare_install_directory
        rsync -a "$RELEASE_ROOT/" "$INSTALL_DIR/"
    else
        log_info "Existing installation detected. Updating release files..."
        stop_service_if_active

        local excludes=()
        while IFS= read -r line; do excludes+=("$line"); done < <(rsync_excludes_update)

        rsync -a --delete "${excludes[@]}" \
            "$RELEASE_ROOT/" "$INSTALL_DIR/"
    fi

    create_virtual_environment_if_needed
    install_requirements

    stop_service_if_active

    # ─── FIX (SL#5): move old data instead of rm -rf ───
    log_info "Replacing data/ ..."
    if [[ -d "$DATA_DIR" ]]; then
        local old_data="${safety_backup:-$TEMP_ROOT}/data.before-restore"
        mkdir -p "$(dirname "$old_data")"
        rm -rf "$old_data"
        mv -- "$DATA_DIR" "$old_data"
    fi
    mkdir -p "$DATA_DIR"
    rsync -a "$staging/data/" "$DATA_DIR/"

    log_info "Replacing config.py ..."
    cp -a "$staging/config.py" "$CONFIG_FILE"
    chmod 600 "$CONFIG_FILE"

    ensure_data_configs_file

    # ─── FIX (SL#6): migrate missing keys from release ───
    migrate_config_keys || true

    fix_permissions

    if ! "${VENV_DIR}/bin/python" -B -c \
        'import sys; compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec")' \
        "$CONFIG_FILE" >/dev/null 2>&1; then
        log_warning "config.py contains a syntax error!"
        log_warning "Restore aborted to avoid breaking the service."
        return 1
    fi

    # Load BOT_TOKEN from restored config so start_service_and_check runs getMe
    extract_config_values || true

    create_systemd_service
    install_cli_shortcut

    if ! start_service_and_check; then
        log_error "Restore completed, but the service failed to start."
        log_error "Check the logs with: journalctl -u $SERVICE_NAME -n 100"
        return 1
    fi

    write_version_file
    CURRENT_VERSION="$LATEST_VERSION"

    draw_header "Restore Complete"
    log_success "VeloraBot restored successfully from setup link."
    printf 'URL         : %s\n' "$url"
    printf 'Service     : active\n'
    printf 'Data folder : replaced (old data preserved at %s)\n' "${safety_backup:-${TEMP_ROOT}}"
    printf 'Config      : replaced\n\n'
    return 0
}

# ============================================================
# Migration Watchdog (FIX: grace period + precise pattern)
# ============================================================

readonly WATCHDOG_SCRIPT="/usr/local/bin/velorabot-migration-watch.sh"
readonly WATCHDOG_SERVICE="/etc/systemd/system/velorabot-migration-watch.service"
readonly WATCHDOG_TIMER="/etc/systemd/system/velorabot-migration-watch.timer"

create_watchdog_script() {
    cat > "${WATCHDOG_SCRIPT}" <<'WATCHDOG_EOF'
#!/usr/bin/env bash
# ============================================================
# VeloraBot Migration Watchdog (FIXED)
# Stops velorabot when a *second* instance is detected online.
# Requires the bot to log Telegram errors to journald.
# ============================================================
set -u

SERVICE="velorabot"
LOG_TAG="velorabot-migration-watch"
CHECK_WINDOW="3 minutes ago"
GRACE_SECONDS=180          # ignore conflicts during the first 3 min after start
THRESHOLD=5

systemctl is-active --quiet "${SERVICE}" || exit 0

# ─── FIX (WD#1): skip when the service was just started ───
active_since_us="$(systemctl show "${SERVICE}" -p ActiveEnterTimestampMonotonic --value 2>/dev/null || echo 0)"
uptime_s="$(cut -d. -f1 /proc/uptime)"
if [[ "${active_since_us}" =~ ^[0-9]+$ ]] && (( active_since_us > 0 )); then
    if (( uptime_s - active_since_us / 1000000 < GRACE_SECONDS )); then
        exit 0
    fi
fi

# ─── FIX (WD#1): match only the *real* Telegram conflict message ───
CONFLICTS="$(
    journalctl -u "${SERVICE}" --since "${CHECK_WINDOW}" --no-pager 2>/dev/null \
        | grep -ciE 'terminated by other getUpdates' || true
)"
[[ "${CONFLICTS}" =~ ^[0-9]+$ ]] || CONFLICTS=0

if (( CONFLICTS >= THRESHOLD )); then
    logger -t "${LOG_TAG}" \
        "Detected ${CONFLICTS} Telegram conflicts in ${CHECK_WINDOW} — another instance is online. Stopping ${SERVICE}."

    systemctl stop "${SERVICE}" >/dev/null 2>&1 || true
    systemctl disable "${SERVICE}" >/dev/null 2>&1 || true

    systemctl stop velorabot-migration-watch.timer >/dev/null 2>&1 || true
    systemctl disable velorabot-migration-watch.timer >/dev/null 2>&1 || true

    logger -t "${LOG_TAG}" "VeloraBot stopped and disabled."
fi

exit 0
WATCHDOG_EOF

    chmod 755 "${WATCHDOG_SCRIPT}"
}

create_watchdog_units() {
    cat > "${WATCHDOG_SERVICE}" <<'SERVICE_EOF'
[Unit]
Description=VeloraBot Migration Watchdog
After=velorabot.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/velorabot-migration-watch.sh
User=root
Nice=10

[Install]
WantedBy=multi-user.target
SERVICE_EOF

    cat > "${WATCHDOG_TIMER}" <<'TIMER_EOF'
[Unit]
Description=VeloraBot Migration Watchdog Timer
Requires=velorabot-migration-watch.service

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
Unit=velorabot-migration-watch.service
AccuracySec=10s

[Install]
WantedBy=timers.target
TIMER_EOF

    chmod 644 "${WATCHDOG_SERVICE}" "${WATCHDOG_TIMER}"
}

enable_migration_watchdog() {
    draw_step "Enabling Migration Watchdog"

    if ! systemctl is-active --quiet "${SERVICE_NAME}"; then
        log_warning "VeloraBot service is not running."
        log_warning "Start the service first, then enable the watchdog."
        return 1
    fi

    create_watchdog_script
    create_watchdog_units

    systemctl daemon-reload
    systemctl enable --now velorabot-migration-watch.timer >/dev/null 2>&1

    log_success "Migration watchdog enabled."
    printf '\n'
    printf 'The watchdog checks every minute and runs only after a 3-min grace period.\n'
    printf 'It relies on the bot logging "Terminated by other getUpdates"\n'
    printf 'to journald. If your bot logs only to *.log files, this will not\n'
    printf 'trigger — use "Stop Service (Migration)" instead.\n'
    printf '\n'
    printf 'To monitor:\n'
    printf '  journalctl -t velorabot-migration-watch -f\n\n'
    return 0
}

disable_migration_watchdog() {
    draw_step "Disabling Migration Watchdog"

    systemctl stop velorabot-migration-watch.timer >/dev/null 2>&1 || true
    systemctl disable velorabot-migration-watch.timer >/dev/null 2>&1 || true
    systemctl stop velorabot-migration-watch.service >/dev/null 2>&1 || true

    rm -f "${WATCHDOG_SERVICE}" "${WATCHDOG_TIMER}" "${WATCHDOG_SCRIPT}"

    systemctl daemon-reload
    log_success "Migration watchdog disabled and removed."
    return 0
}

watchdog_status() {
    if systemctl is-active --quiet velorabot-migration-watch.timer 2>/dev/null; then
        return 0
    fi
    return 1
}

# ─── FIX #10: no mask; just stop + disable ───
stop_service_manual() {
    draw_step "Stop VeloraBot Service (Permanent)"

    if ! systemctl is-active --quiet "${SERVICE_NAME}" && \
       ! systemctl is-enabled --quiet "${SERVICE_NAME}" 2>/dev/null; then
        log_warning "${SERVICE_NAME} is already stopped and disabled."
        return 0
    fi

    printf 'This will STOP and DISABLE the VeloraBot service on this server.\n' > /dev/tty
    printf 'Use this after a successful migration to another server.\n\n' > /dev/tty

    if ! ask_yes_no "Stop the service now? [y/N]: " "n"; then
        log_info "Cancelled."
        return 0
    fi

    log_info "Stopping ${SERVICE_NAME}..."
    systemctl stop "${SERVICE_NAME}" >/dev/null 2>&1 || true

    local i=0
    while (( i < 15 )) && systemctl is-active --quiet "${SERVICE_NAME}"; do
        sleep 1
        (( i++ )) || true
    done

    if systemctl is-active --quiet "${SERVICE_NAME}"; then
        log_warning "Forcing stop with SIGKILL..."
        systemctl kill -s SIGKILL "${SERVICE_NAME}" >/dev/null 2>&1 || true
        sleep 2
    fi

    log_info "Disabling auto-start on boot..."
    systemctl disable "${SERVICE_NAME}" >/dev/null 2>&1 || true
    systemctl reset-failed "${SERVICE_NAME}" >/dev/null 2>&1 || true

    if systemctl is-active --quiet "${SERVICE_NAME}"; then
        log_error "❌ Failed to stop the service!"
        return 1
    fi

    log_success "Service stopped and disabled."

    printf '\n' > /dev/tty
    printf '%bStatus:%b\n' "${BOLD}" "${NC}" > /dev/tty
    printf '  Service    : %bSTOPPED%b\n' "${RED}" "${NC}" > /dev/tty
    printf '  Auto-start : %bDISABLED%b\n' "${RED}" "${NC}" > /dev/tty
    printf '\n' > /dev/tty
    printf '%bTo re-enable later:%b\n' "${BOLD}" "${NC}" > /dev/tty
    printf '  sudo systemctl enable %s\n' "${SERVICE_NAME}" > /dev/tty
    printf '  sudo systemctl start  %s\n\n' "${SERVICE_NAME}" > /dev/tty

    return 0
}

# ============================================================
# Interactive management panel
# ============================================================

show_management_panel() {
    while true; do
        clear > /dev/tty 2>/dev/null || true
        draw_banner

        local inner has_install=0
        inner="$(_ui_inner_width)"
        if [[ -d "${INSTALL_DIR}" && -f "${INSTALL_DIR}/main.py" ]]; then
            has_install=1
        fi

        _ui_box_top "${inner}" "${PURPLE_MAIN}"
        if (( has_install == 1 )); then
            read_current_version
            _ui_box_kv "${inner}" "${PURPLE_MAIN}" "Status" "${GREEN}${BOLD}" "* Installed"
            if service_is_active; then
                _ui_box_kv "${inner}" "${PURPLE_MAIN}" "Service" "${GREEN}${BOLD}" "* Active"
            else
                _ui_box_kv "${inner}" "${PURPLE_MAIN}" "Service" "${YELLOW}${BOLD}" "o Inactive"
            fi
            _ui_box_kv "${inner}" "${PURPLE_MAIN}" "Commit / Version" "${LAVENDER}" "${CURRENT_VERSION}"
            if watchdog_status; then
                _ui_box_kv "${inner}" "${PURPLE_MAIN}" "Watchdog" "${GREEN}" "* Enabled"
            else
                _ui_box_kv "${inner}" "${PURPLE_MAIN}" "Watchdog" "${DIM}" "o Disabled"
            fi
            _ui_box_kv "${inner}" "${PURPLE_MAIN}" "Install Path" "${DIM}" "${INSTALL_DIR}"
            _ui_box_kv "${inner}" "${PURPLE_MAIN}" "CLI Shortcut" "${ORCHID}${BOLD}" "velorabot"
            _ui_box_bot "${inner}" "${PURPLE_MAIN}"
            printf '\n'

            printf '  %b-- Bot & Configuration --%b\n' "${PURPLE_LIGHT}${BOLD}" "${NC}"
            printf '  %b 1)%b Update to latest version\n' "${ORCHID}" "${NC}"
            printf '  %b 2)%b Force re-sync current version\n' "${ORCHID}" "${NC}"
            printf '  %b 3)%b Edit configuration keys\n\n' "${ORCHID}" "${NC}"

            printf '  %b-- Service Control --%b\n' "${PURPLE_LIGHT}${BOLD}" "${NC}"
            printf '  %b 4)%b Start / Restart service\n' "${ORCHID}" "${NC}"
            printf '  %b 5)%b Stop service (Migration)\n' "${ORCHID}" "${NC}"
            printf '  %b 6)%b View service logs\n\n' "${ORCHID}" "${NC}"

            printf '  %b-- Backup & Migration --%b\n' "${PURPLE_LIGHT}${BOLD}" "${NC}"
            printf '  %b 7)%b %bCreate Setup Link (Backup)%b\n' "${ORCHID}" "${NC}" "${LAVENDER}" "${NC}"
            printf '  %b 8)%b %bRestore from Setup Link%b\n' "${ORCHID}" "${NC}" "${LAVENDER}" "${NC}"
            printf '  %b 9)%b Enable Migration Watchdog\n' "${ORCHID}" "${NC}"
            printf '  %b10)%b Disable Migration Watchdog\n\n' "${ORCHID}" "${NC}"

            printf '  %b 0)%b Exit\n' "${DIM}" "${NC}"
        else
            _ui_box_kv "${inner}" "${PURPLE_MAIN}" "Status" "${YELLOW}${BOLD}" "o Not Installed"
            _ui_box_kv "${inner}" "${PURPLE_MAIN}" "Install Path" "${DIM}" "${INSTALL_DIR}"
            _ui_box_bot "${inner}" "${PURPLE_MAIN}"
            printf '\n'

            printf '  %b 1)%b %bFresh Install VeloraBot%b\n' "${ORCHID}" "${NC}" "${WHITE}${BOLD}" "${NC}"
            printf '  %b 2)%b %bRestore from Setup Link (Migrate)%b\n\n' "${ORCHID}" "${NC}" "${LAVENDER}" "${NC}"
            printf '  %b 0)%b Exit\n' "${DIM}" "${NC}"
        fi
        printf '\n'

        local choice=""
        if ! read_tty "Select an option: " choice; then
            exit 1
        fi

        case "${choice}" in
            1)
                if (( has_install == 1 )); then SCRIPT_MODE="update"
                else SCRIPT_MODE="install"; fi
                return 0 ;;
            2)
                if (( has_install == 1 )); then
                    FORCE_UPDATE=1
                    SCRIPT_MODE="update"
                    return 0
                else
                    local link=""
                    if read_setup_link_from_tty link; then
                        RESTORE_LINK="$link"; SCRIPT_MODE="restore"
                        return 0
                    else
                        log_warning "No link provided."
                    fi
                fi ;;
            3)
                if (( has_install == 1 )) && [[ -f "${CONFIG_FILE}" ]]; then
                    edit_all_config_keys
                fi ;;
            4)
                if (( has_install == 1 )); then
                    log_info "Starting / restarting ${SERVICE_NAME}..."
                    systemctl restart "${SERVICE_NAME}" >/dev/null 2>&1 || true
                    sleep 3
                    if service_is_active; then log_success "Service is active."
                    else log_error "Service failed to start."; fi
                    local _d=""; read_tty "Press Enter to continue..." _d || true
                fi ;;
            5)
                if (( has_install == 1 )); then
                    stop_service_manual || true
                    local _d=""; read_tty "Press Enter to continue..." _d || true
                fi ;;
            6)
                if (( has_install == 1 )); then
                    journalctl -u "${SERVICE_NAME}" -n 50 --no-pager || true
                    local _d=""; read_tty "Press Enter to continue..." _d || true
                fi ;;
            7)
                if (( has_install == 1 )); then SCRIPT_MODE="backup-link"; return 0; fi ;;
            8)
                if (( has_install == 1 )); then
                    local link=""
                    if read_setup_link_from_tty link; then
                        RESTORE_LINK="$link"; SCRIPT_MODE="restore"
                        return 0
                    else
                        log_warning "No link provided."
                    fi
                fi ;;
            9)
                if (( has_install == 1 )); then
                    enable_migration_watchdog || true
                    local _d=""; read_tty "Press Enter to continue..." _d || true
                fi ;;
            10)
                if (( has_install == 1 )); then
                    disable_migration_watchdog || true
                    local _d=""; read_tty "Press Enter to continue..." _d || true
                fi ;;
            0|q|Q|quit|exit) log_info "Exiting."; exit 0 ;;
            *) log_warning "Invalid option." ;;
        esac
    done
}

# ============================================================
# configure_config_in_place
# ============================================================

configure_config_in_place() {
    draw_step "Configuring VeloraBot (editing config.py in place)"

    [[ -f "${CONFIG_FILE}" ]] || die "config.py does not exist."

    # ─── FIX #7: fail loudly if config.py is corrupt ───
    extract_config_values || die "config.py is unreadable or has a syntax error; fix it manually first."

    printf '%s\n' "The installer will only fill missing or invalid fields."
    printf '%s\n' "Existing valid values will be preserved."
    printf '%s\n' "Press Enter at any prompt to keep the shown default."
    printf '\n'

    local changed=0

    draw_step "Required Settings"

    if is_placeholder "BOT_TOKEN" "${BOT_TOKEN}"; then
        describe "Main Telegram Bot Token (obtained from @BotFather)" "1234567890:ABCdefGhIJKlmNoPQRsTUVwxyZ_1234567"
        prompt_for_secret "BOT_TOKEN" BOT_TOKEN
        set_config_value "BOT_TOKEN" "${BOT_TOKEN}"
        changed=1
    else
        printf 'BOT_TOKEN                : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
    fi

    if [[ ! "${ADMIN_ID}" =~ ^[0-9]+$ || "${ADMIN_ID}" == "0" ]] || \
       is_placeholder "ADMIN_ID" "${ADMIN_ID}"; then
        describe "Admin numeric Telegram User ID (obtained from @myidbot or @userinfobot)" "123456789"
        prompt_admin_id
        set_config_integer "ADMIN_ID" "${ADMIN_ID}"
        changed=1
    else
        printf 'ADMIN_ID                 : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
    fi

    if ! [[ "${BANK_CARD_NUMBER}" =~ ^[0-9]{16}$ ]] || \
       is_placeholder "BANK_CARD_NUMBER" "${BANK_CARD_NUMBER}"; then
        describe "16-digit bank card number for user payments (digits only, no spaces)" "6037997112345678"
        prompt_card_number
        set_config_value "BANK_CARD_NUMBER" "${BANK_CARD_NUMBER}"
        changed=1
    else
        printf 'BANK_CARD_NUMBER         : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
    fi

    if is_placeholder "BANK_CARD_HOLDER" "${BANK_CARD_HOLDER}"; then
        describe "Full name of the bank card holder" "Navid Mohammadi"
        prompt_for_value "BANK_CARD_HOLDER" BANK_CARD_HOLDER
        set_config_value "BANK_CARD_HOLDER" "${BANK_CARD_HOLDER}"
        changed=1

        describe "Full name of the bank card holder in English (optional, for English users; press Enter to skip)" "Navid Mohammadi"
        prompt_optional_value "BANK_CARD_HOLDER_EN" BANK_CARD_HOLDER_EN "${BANK_CARD_HOLDER_EN}"
        set_config_value "BANK_CARD_HOLDER_EN" "${BANK_CARD_HOLDER_EN}"
    else
        printf 'BANK_CARD_HOLDER         : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
        if [[ -n "${BANK_CARD_HOLDER_EN}" ]]; then
            printf 'BANK_CARD_HOLDER_EN      : %b(kept existing value: %s)%b\n' "${GREEN}" "${BANK_CARD_HOLDER_EN}" "${NC}"
        fi
    fi

    if is_placeholder "BANK_NAME" "${BANK_NAME}"; then
        describe "Name of the issuing bank" "Blue Bank (or Mellat)"
        prompt_for_value "BANK_NAME" BANK_NAME
        set_config_value "BANK_NAME" "${BANK_NAME}"
        changed=1

        describe "Name of the issuing bank in English (optional, for English users; press Enter to skip)" "Blue Bank"
        prompt_optional_value "BANK_NAME_EN" BANK_NAME_EN "${BANK_NAME_EN}"
        set_config_value "BANK_NAME_EN" "${BANK_NAME_EN}"
    else
        printf 'BANK_NAME                : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
        if [[ -n "${BANK_NAME_EN}" ]]; then
            printf 'BANK_NAME_EN             : %b(kept existing value: %s)%b\n' "${GREEN}" "${BANK_NAME_EN}" "${NC}"
        fi
    fi

    if ! [[ "${SENAI_PANEL_URL}" =~ ^https?:// ]] || \
       is_placeholder "SENAI_PANEL_URL" "${SENAI_PANEL_URL}"; then
        describe "Full Sanaei 3X-UI panel URL with port and admin web base path" "https://panel.Domain.com:2053/c7UvLu2tMjFjP8BwiW"
        prompt_http_url "SENAI_PANEL_URL" SENAI_PANEL_URL
        set_config_value "SENAI_PANEL_URL" "${SENAI_PANEL_URL}"
        changed=1
    else
        printf 'SENAI_PANEL_URL          : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
    fi

    if is_placeholder "SENAI_PANEL_USERNAME" "${SENAI_PANEL_USERNAME}"; then
        describe "Admin username for Sanaei panel login" "admin"
        prompt_for_value "SENAI_PANEL_USERNAME" SENAI_PANEL_USERNAME
        set_config_value "SENAI_PANEL_USERNAME" "${SENAI_PANEL_USERNAME}"
        changed=1
    else
        printf 'SENAI_PANEL_USERNAME     : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
    fi

    if is_placeholder "SENAI_PANEL_PASSWORD" "${SENAI_PANEL_PASSWORD}"; then
        describe "Admin password for Sanaei panel login" "MySecretPassword@123"
        prompt_for_secret "SENAI_PANEL_PASSWORD" SENAI_PANEL_PASSWORD
        set_config_value "SENAI_PANEL_PASSWORD" "${SENAI_PANEL_PASSWORD}"
        changed=1
    else
        printf 'SENAI_PANEL_PASSWORD     : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
    fi

    if [[ -z "${SENAI_SUB_URL}" ]] || \
       is_placeholder "SENAI_SUB_URL" "${SENAI_SUB_URL}" || \
       [[ "${SENAI_SUB_URL}" == "https://sub.Domain.com"* ]]; then
        describe "Client subscription URL (optional: press Enter for 'auto' to fetch from panel)" "auto (or custom: https://sub.Domain.com:2083/sub)"
        prompt_sub_url "SENAI_SUB_URL" SENAI_SUB_URL
        set_config_value "SENAI_SUB_URL" "${SENAI_SUB_URL}"
        changed=1
    else
        printf 'SENAI_SUB_URL            : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
    fi

    if is_placeholder "SUPPORT_USERNAME" "${SUPPORT_USERNAME}"; then
        describe "Telegram support username for user inquiries (must start with @)" "@my_support"
        prompt_for_value "SUPPORT_USERNAME" SUPPORT_USERNAME
        set_config_value "SUPPORT_USERNAME" "${SUPPORT_USERNAME}"
        changed=1
    else
        printf 'SUPPORT_USERNAME         : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
    fi

    draw_step "Optional: Log Bot Settings"

    local logs_currently_configured=0
    if [[ -n "${LOG_BOT_TOKEN}" && "${LOG_BOT_TOKEN}" != "None" ]] && \
       ! is_placeholder "LOG_BOT_TOKEN" "${LOG_BOT_TOKEN}"; then
        logs_currently_configured=1
    fi

    local configure_logs=0
    if (( logs_currently_configured == 1 )); then
        if ask_yes_no "Log bot is configured. Reconfigure it? [y/N]: " "n"; then
            configure_logs=1
        fi
    else
        if ask_yes_no "Enable log bot now? [y/N]: " "n"; then
            configure_logs=1
        fi
    fi

    if (( configure_logs == 1 )); then
        if ! is_placeholder "LOG_BOT_TOKEN" "${LOG_BOT_TOKEN}" && \
           [[ -n "${LOG_BOT_TOKEN}" ]]; then
            describe "A LOG_BOT_TOKEN is already set. Press Enter to keep it."
            local keep_choice=""
            if ! read_tty "Keep current LOG_BOT_TOKEN? [Y/n]: " keep_choice; then
                die "Could not read input from the terminal."
            fi
            keep_choice="${keep_choice,,}"
            if [[ "${keep_choice}" == "n" || "${keep_choice}" == "no" ]]; then
                prompt_for_secret "LOG_BOT_TOKEN" LOG_BOT_TOKEN
                set_config_value "LOG_BOT_TOKEN" "${LOG_BOT_TOKEN}"
                changed=1
            else
                printf 'LOG_BOT_TOKEN            : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
            fi
        else
            describe "Secondary Log Bot Token for posting logs to channel (from @BotFather)" "9876543210:ZYXwvutsrqPOnmlkjIHGfedcba_7654321"
            prompt_for_secret "LOG_BOT_TOKEN" LOG_BOT_TOKEN
            set_config_value "LOG_BOT_TOKEN" "${LOG_BOT_TOKEN}"
            changed=1
        fi

        if [[ "${LOG_CHANNEL_ID}" =~ ^-?[0-9]+$ ]]; then
            describe "A LOG_CHANNEL_ID is already set (${LOG_CHANNEL_ID}). Press Enter to keep it."
            local keep_cid=""
            if ! read_tty "Keep current LOG_CHANNEL_ID? [Y/n]: " keep_cid; then
                die "Could not read input from the terminal."
            fi
            keep_cid="${keep_cid,,}"
            if [[ "${keep_cid}" == "n" || "${keep_cid}" == "no" ]]; then
                prompt_log_channel_id
                if [[ "${LOG_CHANNEL_ID}" == "None" ]]; then
                    set_config_literal "LOG_CHANNEL_ID" "None"
                else
                    set_config_integer "LOG_CHANNEL_ID" "${LOG_CHANNEL_ID}"
                fi
                changed=1
            else
                printf 'LOG_CHANNEL_ID           : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
            fi
        else
            prompt_log_channel_id
            if [[ "${LOG_CHANNEL_ID}" == "None" ]]; then
                set_config_literal "LOG_CHANNEL_ID" "None"
            else
                set_config_integer "LOG_CHANNEL_ID" "${LOG_CHANNEL_ID}"
            fi
            changed=1
        fi
    else
        if [[ "${LOG_BOT_TOKEN}" != "" ]]; then
            set_config_value "LOG_BOT_TOKEN" ""
            changed=1
        fi
        if [[ "${LOG_CHANNEL_ID}" != "None" ]]; then
            set_config_literal "LOG_CHANNEL_ID" "None"
            changed=1
        fi
        printf 'LOG_BOT_TOKEN            : %b(disabled)%b\n' "${DIM}" "${NC}"
        printf 'LOG_CHANNEL_ID           : %b(disabled)%b\n' "${DIM}" "${NC}"
    fi

    draw_step "Optional: Google Gemini AI"

    local configure_ai=0
    if [[ "${GEMINI_ENABLED}" == "True" ]] && \
       ! is_placeholder "GEMINI_API_KEY" "${GEMINI_API_KEY}"; then
        describe "Currently ENABLED."
        if ask_yes_no "Keep Gemini AI enabled? [Y/n]: " "y"; then
            configure_ai=2
        fi
    else
        if ask_yes_no "Enable Gemini AI now? [y/N]: " "n"; then
            configure_ai=1
        fi
    fi

    if (( configure_ai >= 1 )); then
        set_config_boolean "GEMINI_ENABLED" "True"
        changed=1

        if (( configure_ai == 1 )) || is_placeholder "GEMINI_API_KEY" "${GEMINI_API_KEY}"; then
            describe "Google Gemini API Key (obtained from https://aistudio.google.com/)" "AIzaSyD-1234567890abcdefghijklmnopqrstuv"
            prompt_for_secret "GEMINI_API_KEY" GEMINI_API_KEY
            set_config_value "GEMINI_API_KEY" "${GEMINI_API_KEY}"
            changed=1
        else
            printf 'GEMINI_API_KEY           : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
        fi

        describe "Google Gemini model name to use" "gemini-2.5-flash (or gemini-1.5-flash)"
        prompt_with_default "GEMINI_MODEL" "${GEMINI_MODEL:-gemini-2.5-flash}" GEMINI_MODEL
        set_config_value "GEMINI_MODEL" "${GEMINI_MODEL}"
        changed=1

        describe "AI response randomness/creativity (float between 0.0 and 1.0)" "0.7"
        prompt_float "GEMINI_TEMPERATURE" "${GEMINI_TEMPERATURE:-0.7}" GEMINI_TEMPERATURE
        set_config_float "GEMINI_TEMPERATURE" "${GEMINI_TEMPERATURE}"
        changed=1

        describe "Maximum response token length for AI generation" "90 (or 150)"
        prompt_positive_int "GEMINI_MAX_TOKENS" "${GEMINI_MAX_TOKENS:-90}" GEMINI_MAX_TOKENS
        set_config_integer "GEMINI_MAX_TOKENS" "${GEMINI_MAX_TOKENS}"
        changed=1

        describe "Daily free AI questions limit per user" "3 (or 5)"
        prompt_positive_int "GEMINI_DAILY_LIMIT" "${GEMINI_DAILY_LIMIT:-3}" GEMINI_DAILY_LIMIT
        set_config_integer "GEMINI_DAILY_LIMIT" "${GEMINI_DAILY_LIMIT}"
        changed=1
    else
        if [[ "${GEMINI_ENABLED}" != "False" ]]; then
            set_config_boolean "GEMINI_ENABLED" "False"
            changed=1
        fi
        printf 'GEMINI_ENABLED           : %b(disabled)%b\n' "${DIM}" "${NC}"
    fi

    draw_step "Optional: Secondary WireGuard Panel (Azumi67)"

    local configure_wg=0
    if [[ "${WG_PANEL_ENABLED}" == "True" ]] && [[ "${WG_PANEL_URL}" =~ ^https?:// ]]; then
        describe "Currently ENABLED (${WG_PANEL_URL})."
        if ask_yes_no "Keep Secondary WireGuard Panel enabled? [Y/n]: " "y"; then
            configure_wg=2
        fi
    else
        if ask_yes_no "Enable Secondary WireGuard Panel (Azumi67) now? [y/N]: " "n"; then
            configure_wg=1
        fi
    fi

    if (( configure_wg >= 1 )); then
        set_config_boolean "WG_PANEL_ENABLED" "True"
        changed=1

        if (( configure_wg == 1 )) || ! [[ "${WG_PANEL_URL}" =~ ^https?:// ]]; then
            describe "WireGuard Panel base URL with port (Azumi67/Wireguard-panel)" "http://1.2.3.4:5000 (or https://wg.Domain.com)"
            prompt_http_url "WG_PANEL_URL" WG_PANEL_URL
            set_config_value "WG_PANEL_URL" "${WG_PANEL_URL}"
            changed=1
        else
            printf 'WG_PANEL_URL             : %b(kept existing value)%b\n' "${GREEN}" "${NC}"
        fi

        if (( configure_wg == 1 )) || [[ -z "${WG_PANEL_API_KEY}" ]]; then
            describe "WireGuard Panel API Token (optional/arbitrary — press Enter to leave empty if your panel has no API token)" "my-wg-api-token"
            prompt_optional_value "WG_PANEL_API_KEY" WG_PANEL_API_KEY "${WG_PANEL_API_KEY}"
            set_config_value "WG_PANEL_API_KEY" "${WG_PANEL_API_KEY}"
            changed=1
        else
            describe "A WG_PANEL_API_KEY is already set. Press Enter to keep it or enter a new value."
            prompt_optional_value "WG_PANEL_API_KEY" WG_PANEL_API_KEY "${WG_PANEL_API_KEY}"
            set_config_value "WG_PANEL_API_KEY" "${WG_PANEL_API_KEY}"
            changed=1
        fi

        describe "Default WireGuard interface config file on the panel" "wg0.conf"
        prompt_with_default "WG_PANEL_CONFIG_FILE" "${WG_PANEL_CONFIG_FILE:-wg0.conf}" WG_PANEL_CONFIG_FILE
        [[ "${WG_PANEL_CONFIG_FILE}" != *.conf ]] && WG_PANEL_CONFIG_FILE="${WG_PANEL_CONFIG_FILE}.conf"
        set_config_value "WG_PANEL_CONFIG_FILE" "${WG_PANEL_CONFIG_FILE}"
        changed=1

        describe "Default DNS servers for newly created WireGuard peers" "1.1.1.1, 8.8.8.8"
        prompt_with_default "WG_PANEL_DNS" "${WG_PANEL_DNS:-1.1.1.1, 8.8.8.8}" WG_PANEL_DNS
        set_config_value "WG_PANEL_DNS" "${WG_PANEL_DNS}"
        changed=1

        describe "Default MTU for newly created WireGuard peers" "1280"
        prompt_positive_int "WG_PANEL_MTU" "${WG_PANEL_MTU:-1280}" WG_PANEL_MTU
        set_config_integer "WG_PANEL_MTU" "${WG_PANEL_MTU}"
        changed=1

        describe "Persistent Keepalive in seconds (default: 25)" "25"
        local _wg_ka=""
        while true; do
            prompt_with_default "WG_PANEL_KEEPALIVE" "${WG_PANEL_KEEPALIVE:-25}" _wg_ka
            if [[ "${_wg_ka}" =~ ^[0-9]+$ ]]; then
                WG_PANEL_KEEPALIVE="${_wg_ka}"
                break
            fi
            log_warning "WG_PANEL_KEEPALIVE must be a non-negative integer."
        done
        set_config_integer "WG_PANEL_KEEPALIVE" "${WG_PANEL_KEEPALIVE}"
        changed=1

        describe "Default AllowedIPs for newly created WireGuard peers" "0.0.0.0/0, ::/0"
        prompt_with_default "WG_PANEL_ALLOWED_IPS" "${WG_PANEL_ALLOWED_IPS:-0.0.0.0/0, ::/0}" WG_PANEL_ALLOWED_IPS
        set_config_value "WG_PANEL_ALLOWED_IPS" "${WG_PANEL_ALLOWED_IPS}"
        changed=1

        if ask_yes_no "Start expiry countdown after user's first connection? [y/N]: " "n"; then
            set_config_boolean "WG_PANEL_FIRST_USAGE" "True"
        else
            set_config_boolean "WG_PANEL_FIRST_USAGE" "False"
        fi
        changed=1
    else
        if [[ "${WG_PANEL_ENABLED}" != "False" ]]; then
            set_config_boolean "WG_PANEL_ENABLED" "False"
            changed=1
        fi
        printf 'WG_PANEL_ENABLED         : %b(disabled)%b\n' "${DIM}" "${NC}"
    fi

    chmod 600 "${CONFIG_FILE}"

    if (( changed == 1 )); then
        log_success "config.py was updated in place."
    else
        log_success "config.py needed no changes."
    fi
}

# ============================================================
# Config key migration (AST-based)  — FIX #4
# ============================================================

migrate_config_keys() {
    [[ -f "${CONFIG_FILE}" ]] || return 0
    [[ -f "${RELEASE_ROOT}/config.py" ]] || return 0

    local missing
    missing="$("${PYTHON_BIN}" - "${INSTALL_DIR}" "${CONFIG_FILE}" \
                          "${RELEASE_ROOT}/config.py" \
                          "${VENV_DIR}" "${DATA_DIR}" <<'PY'
import ast, os, sys
install_dir, config_path, release_config, venv_dir, data_dir = sys.argv[1:6]

with open(config_path, "r", encoding="utf-8") as f:
    cfg_tree = ast.parse(f.read())
defined = set()
for node in cfg_tree.body:
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name):
                defined.add(t.id)

with open(release_config, "r", encoding="utf-8") as f:
    rel_src = f.read()
rel_tree = ast.parse(rel_src)
release_keys = set()
for node in rel_tree.body:
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name):
                release_keys.add(t.id)

used = set()
for root, dirs, files in os.walk(install_dir):
    dirs[:] = [d for d in dirs
               if os.path.join(root, d) not in (venv_dir, venv_dir + '.old', data_dir)]
    for fn in files:
        if not fn.endswith(".py"):
            continue
        path = os.path.join(root, fn)
        try:
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read())
        except Exception:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                if isinstance(node.value, ast.Name) and node.value.id == "config":
                    used.add(node.attr)
            elif isinstance(node, ast.ImportFrom):
                if node.module == "config":
                    for alias in node.names:
                        used.add(alias.name)

for key in sorted(used - defined):
    if key in release_keys:
        print(key)
PY
    )" || true

    if [[ -z "${missing}" ]]; then
        return 0
    fi

    log_warning "Missing config.py keys detected: $(echo "${missing}" | tr '\n' ' ')"

    # ─── FIX #4: pass keys via env, not stdin (heredoc uses stdin) ───
    MISSING_KEYS="${missing}" "${PYTHON_BIN}" - \
        "${CONFIG_FILE}" "${RELEASE_ROOT}/config.py" <<'PY'
import ast, os, sys

config_path = sys.argv[1]
release_config = sys.argv[2]
missing = set(os.environ.get("MISSING_KEYS", "").split())

with open(release_config, "r", encoding="utf-8") as f:
    rel_src = f.read()
rel_tree = ast.parse(rel_src)

to_add = []
for node in rel_tree.body:
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id in missing:
                seg = ast.get_source_segment(rel_src, node)
                if seg:
                    to_add.append(seg)

if to_add:
    with open(config_path, "a", encoding="utf-8") as f:
        f.write("\n# === Added by installer (missing keys from release) ===\n")
        for line in to_add:
            f.write(line + "\n")
PY

    log_success "Missing config.py keys were added from release."
}

# ============================================================
# Validation
# ============================================================

# ─── FIX (RB#7): use -B so no __pycache__ is created ───
validate_config_syntax() {
    [[ -f "${CONFIG_FILE}" ]] || die "config.py does not exist."
    if ! "${VENV_DIR}/bin/python" -B -c \
        'import sys; compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec")' \
        "${CONFIG_FILE}" >/dev/null 2>&1; then
        die "config.py contains a Python syntax error."
    fi
    log_success "config.py syntax is valid."
}

validate_python_source() {
    draw_step "Validating Python Source"

    local failed=0 pyfile
    while IFS= read -r -d '' pyfile; do
        if ! "${VENV_DIR}/bin/python" -B -c \
            'import sys; compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec")' \
            "${pyfile}" >/dev/null 2>&1; then
            printf '%b[FAIL]%b Python syntax error: %s\n' \
                "${RED}" "${NC}" "${pyfile}" >&2
            write_log "FAIL" "Python syntax error: ${pyfile}"
            failed=1
        fi
    done < <(
        find "${INSTALL_DIR}" \
            -path "${VENV_DIR}" -prune -o \
            -path "${VENV_DIR}.old" -prune -o \
            -path "${DATA_DIR}" -prune -o \
            -type f -name '*.py' -print0
    )

    (( failed == 0 )) || die "One or more Python files contain syntax errors."
    log_success "All Python source files passed syntax validation."
}

validate_application_layout() {
    draw_step "Validating Application Layout"

    [[ -f "${INSTALL_DIR}/main.py" ]] || die "main.py is missing."
    [[ -f "${INSTALL_DIR}/requirements.txt" ]] || die "requirements.txt is missing."
    [[ -f "${CONFIG_FILE}" ]] || die "config.py is missing."
    [[ -x "${VENV_DIR}/bin/python" ]] || die "Virtual environment is invalid."

    log_success "Application layout is valid."
}

# ============================================================
# Fresh install
# ============================================================

prepare_install_directory() {
    mkdir -p "${INSTALL_DIR}"
    chmod 755 "${INSTALL_DIR}"
}

fresh_install() {
    draw_step "Fresh Installation"

    if [[ -d "${BACKUP_ROOT}" ]]; then
        local count
        count="$(find "${BACKUP_ROOT}" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | wc -l)"
        if (( count > 0 )); then
            log_warning "Existing backups were found in ${BACKUP_ROOT}."
            log_warning "Backup count: ${count}"
            printf '\n%s\n%s\n\n' \
                "A fresh installation will NOT use those backups." \
                "Restore a backup manually if you need it."
            if ! ask_yes_no "Continue with a fresh installation anyway? [y/N]: " "n"; then
                log_warning "Fresh installation cancelled by user."
                exit 0
            fi
        fi
    fi

    validate_release_for_install
    prepare_install_directory

    local saved_config=""
    if [[ -f "${CONFIG_FILE}" ]]; then
        saved_config="${TEMP_ROOT}/config.py.saved"
        cp -a "${CONFIG_FILE}" "${saved_config}"
        log_warning "Existing config.py detected — its values will be preserved."
    fi

    log_info "Cleaning previous application files (data/, .venv*, *.log preserved)..."
    find "${INSTALL_DIR}" -mindepth 1 -maxdepth 1 \
        ! -name 'data' \
        ! -name '.venv' \
        ! -name '.venv.old' \
        ! -name '*.log' \
        -exec rm -rf {} + 2>/dev/null || true

    log_info "Copying release files into ${INSTALL_DIR}..."
    rsync -a "${RELEASE_ROOT}/" "${INSTALL_DIR}/"

    if [[ -n "${saved_config}" && -f "${saved_config}" && -f "${CONFIG_FILE}" ]]; then
        log_info "Re-applying existing values onto the release config.py..."
        apply_config_values "${saved_config}" "${CONFIG_FILE}" || \
            log_warning "Could not re-apply values from the old config.py."
        chmod 600 "${CONFIG_FILE}"
    fi

    mkdir -p "${DATA_DIR}"
    ensure_data_configs_file

    create_virtual_environment_if_needed

    if (( SKIP_CONFIG == 0 )); then
        configure_config_in_place
    else
        log_warning "Configuration prompts were skipped."
        log_warning "Edit ${CONFIG_FILE} manually before starting the service."
    fi

    validate_application_layout
    validate_config_syntax
    install_requirements
    validate_python_source

    fix_permissions
    create_systemd_service
    install_cli_shortcut

    if ! start_service_and_check; then
        die "Fresh installation completed, but the service failed to start."
    fi

    write_version_file
    CURRENT_VERSION="${LATEST_VERSION}"
    log_success "Fresh installation completed successfully."
}

# ============================================================
# Update  — FIX #3 order + FIX #2 rollback + FIX #6 warning
# ============================================================

update_existing() {
    draw_step "Updating Existing VeloraBot"

    [[ -d "${INSTALL_DIR}" ]] || die "${INSTALL_DIR} does not exist."

    validate_release_for_update

    # ─── FIX #3: backup BEFORE recreating the venv ───
    stop_service_if_active

    local saved_config=""
    if [[ -f "${CONFIG_FILE}" ]]; then
        saved_config="${TEMP_ROOT}/config.py.saved"
        cp -a "${CONFIG_FILE}" "${saved_config}"
        log_info "Saved current config.py for value restoration."
    fi

    UPDATE_IN_PROGRESS=1
    if ! create_backup; then
        UPDATE_IN_PROGRESS=0
        if (( SERVICE_WAS_ACTIVE == 1 )); then
            systemctl start "${SERVICE_NAME}" >/dev/null 2>&1 || true
        fi
        die "Backup failed; aborting update."
    fi

    # ─── FIX #3: venv recreate AFTER backup (freeze.txt exists now) ───
    create_virtual_environment_if_needed

    draw_step "Synchronizing Application Files"
    log_info "Synchronizing commit ${LATEST_VERSION} (config.py included)..."

    local excludes=()
    while IFS= read -r line; do excludes+=("${line}"); done < <(rsync_excludes_update)

    rsync -a --delete "${excludes[@]}" \
        "${RELEASE_ROOT}/" "${INSTALL_DIR}/"

    log_success "Application files synchronized."

    if [[ -f "${RELEASE_ROOT}/config.py" ]]; then
        update_config_file_with_backup "${RELEASE_ROOT}/config.py" "${saved_config}"
    fi

    if [[ ! -f "${CONFIG_FILE}" ]]; then
        log_warning "config.py is missing. Restoring from release..."
        if [[ -f "${RELEASE_ROOT}/config.py" ]]; then
            cp -a "${RELEASE_ROOT}/config.py" "${CONFIG_FILE}"
            chmod 600 "${CONFIG_FILE}"
            log_info "config.py restored from release."
        else
            die "config.py is missing from the release as well."
        fi
    fi

    migrate_config_keys

    local config_ok=0
    if extract_config_values && validate_existing_config; then
        config_ok=1
    fi

    if (( config_ok == 0 )); then
        if (( NON_INTERACTIVE == 1 )); then
            die "Existing config.py has invalid or missing required values. Fix it via SSH before updating."
        fi
        log_warning "config.py contains missing or invalid values."
        printf '\n'
        if ask_yes_no "Fix config.py now? [Y/n]: " "y"; then
            configure_config_in_place
        else
            die "Cannot continue without a valid config.py."
        fi
    else
        log_success "Existing configuration appears valid."
    fi

    if [[ -d "${DATA_DIR}" && ! -f "${DATA_DIR}/configs.json" ]]; then
        printf '{}\n' > "${DATA_DIR}/configs.json"
        chmod 600 "${DATA_DIR}/configs.json"
        log_info "Created placeholder data/configs.json."
    fi

    draw_step "Synchronizing Python Dependencies"
    install_requirements

    validate_application_layout
    validate_config_syntax
    validate_python_source

    fix_permissions
    create_systemd_service
    install_cli_shortcut
    unmask_service_after_update

    if ! start_service_and_check; then
        die "Updated application failed the service health check."
    fi

    write_version_file
    UPDATE_IN_PROGRESS=0
    CURRENT_VERSION="${LATEST_VERSION}"
    log_success "VeloraBot was updated successfully."
}

# ============================================================
# Existing install dispatch
# ============================================================

show_existing_status() {
    draw_header "Existing VeloraBot Installation"
    printf 'Installation directory : %s\n' "${INSTALL_DIR}"
    printf 'Installed commit       : %s\n' "${CURRENT_VERSION}"
    printf 'Latest main commit     : %s\n' "${LATEST_VERSION}"
    printf '\n'
}

handle_existing_installation() {
    read_current_version
    show_existing_status

    local config_valid=0
    if [[ -f "${CONFIG_FILE}" ]]; then
        log_info "Validating existing config.py..."
        if extract_config_values && validate_existing_config; then
            log_success "Existing configuration appears valid."
            config_valid=1
        else
            log_warning "Existing configuration contains missing or invalid values."
        fi
    else
        log_warning "config.py is missing from the existing installation."
    fi

    if (( config_valid == 0 )); then
        if (( NON_INTERACTIVE == 1 )); then
            die "Existing config.py is missing or contains invalid values. Fix it via SSH before updating."
        fi
        printf '\n'
        if ask_yes_no "Fix config.py now? [Y/n]: " "y"; then
            if [[ ! -f "${CONFIG_FILE}" ]]; then
                if [[ -f "${RELEASE_ROOT}/config.py" ]]; then
                    cp -a "${RELEASE_ROOT}/config.py" "${CONFIG_FILE}"
                    chmod 600 "${CONFIG_FILE}"
                    log_info "config.py restored from release."
                else
                    die "config.py is missing from the release as well."
                fi
            fi
            configure_config_in_place
        else
            die "Cannot continue without a valid config.py."
        fi
    fi

    if (( FORCE_UPDATE == 0 )) && versions_equal "${CURRENT_VERSION}" "${LATEST_VERSION}"; then
        draw_header "VeloraBot Status"
        log_success "VeloraBot is already up to date."
        printf 'Installed commit : %s\n' "${CURRENT_VERSION}"
        printf 'Latest commit    : %s\n' "${LATEST_VERSION}"
        printf '\n%s\n' "No files were changed."
        return 0
    fi

    printf '\n'
    printf 'Current commit : %s\n' "${CURRENT_VERSION}"
    printf 'Latest commit  : %s\n\n' "${LATEST_VERSION}"

    if (( FORCE_UPDATE == 1 )); then
        log_warning "Force update is enabled."
        update_existing
        return
    fi

    if (( ASSUME_YES == 1 || NON_INTERACTIVE == 1 )); then
        log_info "Proceeding with unattended update (--yes)."
        update_existing
        return
    fi

    if ask_yes_no "Update VeloraBot to ${LATEST_VERSION}? [Y/n]: " "y"; then
        update_existing
    else
        log_warning "Update cancelled by user. No files were changed."
        return 0
    fi
}

# ============================================================
# Repair
# ============================================================

repair_only() {
    draw_step "Repairing Existing VeloraBot"
    [[ -d "${INSTALL_DIR}" ]] || die "${INSTALL_DIR} does not exist."

    # ─── FIX (RB#5): stop the service before touching .venv ───
    stop_service_if_active

    create_virtual_environment_if_needed

    if [[ ! -f "${CONFIG_FILE}" ]]; then
        log_warning "config.py is missing. Restoring from release..."
        if [[ -f "${RELEASE_ROOT}/config.py" ]]; then
            cp -a "${RELEASE_ROOT}/config.py" "${CONFIG_FILE}"
            chmod 600 "${CONFIG_FILE}"
        else
            die "config.py is missing from the release as well."
        fi
    fi

    migrate_config_keys

    local config_ok=0
    if extract_config_values && validate_existing_config; then
        config_ok=1
    fi

    if (( config_ok == 0 )); then
        if ask_yes_no "Fix config.py now? [Y/n]: " "y"; then
            configure_config_in_place
        else
            die "Cannot continue without a valid config.py."
        fi
    fi

    install_requirements
    validate_application_layout
    validate_config_syntax
    validate_python_source
    fix_permissions
    create_systemd_service
    install_cli_shortcut
    unmask_service_after_update

    if ! start_service_and_check; then
        die "Repair failed: service did not start."
    fi

    log_success "Repair completed successfully."
}

# ============================================================
# Summary
# ============================================================

show_final_summary() {
    draw_header "VeloraBot Installation Summary"

    printf 'Repository       : %s\n' "${REPO_URL}"
    printf 'Release          : %s\n' "${CURRENT_VERSION}"
    printf 'Python           : %s (%s)\n' "${PYTHON_BIN}" "$("${PYTHON_BIN}" --version 2>&1)"
    printf 'Install directory: %s\n' "${INSTALL_DIR}"
    printf 'Virtual env      : %s\n' "${VENV_DIR}"
    printf 'Config           : %s\n' "${CONFIG_FILE}"
    printf 'Persistent data  : %s\n' "${DATA_DIR}"
    printf 'Service          : %s\n' "${SERVICE_NAME}"
    printf 'Service user     : %s\n' "${SERVICE_USER}"
    printf 'Installer log    : %s\n\n' "${LOG_FILE}"

    printf '%s\n' "Update protection:"
    printf '  config.py      : release version installed, user values preserved\n'
    printf '  data/          : never touched (backed up on update)\n'
    printf '  *.log          : never touched (excluded from rsync/tar)\n'
    printf '  .venv/         : preserved; old copy kept as .venv.old during update\n'
    printf '  updates        : require explicit user consent\n\n'

    if service_is_active; then
        log_success "Service status: active"
    else
        log_warning "Service status: inactive"
    fi

    printf '\n%bCLI Shortcut & Useful Commands:%b\n' "${PURPLE_LIGHT}${BOLD}" "${NC}"
    printf '  %bvelorabot%b              # Open interactive management panel\n' "${ORCHID}" "${NC}"
    printf '  %bvelorabot update%b       # Update to latest version\n' "${ORCHID}" "${NC}"
    printf '  %bvelorabot config%b       # Edit config.py keys\n' "${ORCHID}" "${NC}"
    printf '  %bvelorabot backup%b       # Create Setup Link (backup/migration)\n' "${ORCHID}" "${NC}"
    printf '  %bvelorabot restore%b      # Restore from Setup Link\n' "${ORCHID}" "${NC}"
    printf '  %bvelorabot repair%b       # Repair environment\n' "${ORCHID}" "${NC}"
    printf '  %bvelorabot logs%b         # Follow live service logs\n' "${ORCHID}" "${NC}"
    printf '  systemctl status|restart|stop %s\n\n' "${SERVICE_NAME}"

    if [[ -n "${BACKUP_DIR}" && -d "${BACKUP_DIR}" ]]; then
        printf 'Latest backup    : %s\n\n' "${BACKUP_DIR}"
    fi

    draw_line
}

# ============================================================
# Main
# ============================================================

main() {
    initialize_logging
    parse_arguments "$@"

    # Quick local service commands (Sanaei-style, no lock/apt/GitHub needed)
    case "${SCRIPT_MODE}" in
        svc-start)
            check_root
            systemctl start "${SERVICE_NAME}" && log_success "${SERVICE_NAME} started." || die "Failed to start ${SERVICE_NAME}."
            return 0 ;;
        svc-stop)
            check_root
            systemctl stop "${SERVICE_NAME}" && log_success "${SERVICE_NAME} stopped." || die "Failed to stop ${SERVICE_NAME}."
            return 0 ;;
        svc-restart)
            check_root
            systemctl restart "${SERVICE_NAME}" && log_success "${SERVICE_NAME} restarted." || die "Failed to restart ${SERVICE_NAME}."
            return 0 ;;
        svc-status)
            systemctl status "${SERVICE_NAME}" --no-pager || true
            return 0 ;;
        svc-log|svc-logs)
            journalctl -u "${SERVICE_NAME}" -n 100 -f
            return 0 ;;
    esac

    open_tty

    if (( NON_INTERACTIVE == 0 )); then
        clear > /dev/tty 2>/dev/null || true
        draw_banner
    else
        draw_header "VeloraBot Installer / Updater"
    fi
    printf '  %bRepository:%b %s\n\n' "${LAVENDER}" "${NC}" "${REPO_URL}"

    log_info "Installer started."
    log_info "Requested mode: ${SCRIPT_MODE}"

    check_root

    # Direct local config editor without GitHub download
    if [[ "${SCRIPT_MODE}" == "config" ]]; then
        [[ -f "${CONFIG_FILE}" ]] || die "config.py not found at ${CONFIG_FILE}."
        edit_all_config_keys
        return 0
    fi

    check_operating_system

    # ─── FIX #1: --force-update becomes an update ───
    if (( FORCE_UPDATE == 1 || NON_INTERACTIVE == 1 )) && [[ "${SCRIPT_MODE}" == "auto" ]]; then
        SCRIPT_MODE="update"
    fi

    # Keep the interactive management panel lock-free so idling in SSH never blocks Telegram auto-updates
    if [[ "${SCRIPT_MODE}" == "auto" ]] && \
       (( FORCE_UPDATE == 0 )) && \
       (( REPAIR_ONLY == 0 )); then
        show_management_panel
    fi

    # Acquire lock only right before mutating operations (install/update/restore/repair/backup-link)
    acquire_lock

    TEMP_ROOT="$(mktemp -d /tmp/velorabot-installer.XXXXXX)"

    # ─── FIX (SL#8): backup-link skips apt/python/github steps ───
    if [[ "${SCRIPT_MODE}" == "backup-link" ]]; then
        command -v openssl >/dev/null 2>&1 || \
            apt-get -o DPkg::Lock::Timeout=120 install -y -qq openssl >/dev/null 2>&1
        command -v openssl >/dev/null 2>&1 || die "openssl is required."
        create_setup_link || die "Failed to create setup link."
        return 0
    fi

    preflight_checks
    install_system_dependencies
    ensure_modern_python
    ensure_python_venv_support
    check_python_version
    check_github_connectivity

    fetch_latest_commit
    download_latest_commit
    read_current_version

    if [[ "${SCRIPT_MODE}" == "restore" ]]; then
        if [[ -z "${RESTORE_LINK}" ]]; then
            if ! read_setup_link_from_tty RESTORE_LINK; then
                die "No setup link provided."
            fi
        fi
        restore_from_setup_link "${RESTORE_LINK}" || die "Restore failed."
        show_final_summary
        log_success "Restore finished successfully."
        return 0
    fi

    if (( REPAIR_ONLY == 1 )); then
        repair_only
        show_final_summary
        log_success "Repair finished successfully."
        return 0
    fi

    local has_install=0
    if [[ -d "${INSTALL_DIR}" && -f "${INSTALL_DIR}/main.py" ]]; then
        has_install=1
    fi

    case "${SCRIPT_MODE}" in
        install)
            if (( has_install == 1 )); then
                die "Cannot perform --install: an installation already exists."
            fi
            fresh_install
            ;;
        update)
            if (( has_install == 0 )); then
                die "Cannot perform --update: no existing installation was found."
            fi
            handle_existing_installation
            ;;
        auto)
            die "Internal error: 'auto' mode reached the dispatch stage."
            ;;
        *)
            die "Internal error: unsupported mode '${SCRIPT_MODE}'."
            ;;
    esac

    show_final_summary
    log_success "Installer finished successfully."
}

main "$@"