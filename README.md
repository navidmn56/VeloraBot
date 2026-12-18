<div align="center">

<h1>VeloraBot</h1>

<strong>Automated Telegram VPN Sales, Billing &amp; Management Bot</strong>

<p>
Python-based Telegram bot (aiogram 3) for automated VPN configuration sales, 3X-UI &amp; WireGuard panel provisioning, automatic SMS bank verification, smart shortage payments with wallet locking, AI-powered support, growth automation, and bilingual PDF billing statements.
</p>

<br>

[![Version](https://img.shields.io/badge/Version-v1.9.10-0EA5E9?style=for-the-badge)](https://github.com/navidmn56/VeloraBot/releases)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![aiogram](https://img.shields.io/badge/aiogram-3.x-2CA5E0?style=for-the-badge&logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![3X-UI](https://img.shields.io/badge/3X--UI-MHSanaei-181717?style=for-the-badge&logo=github&logoColor=white)](https://github.com/MHSanaei/3x-ui)
[![Status](https://img.shields.io/badge/Status-Active-success?style=for-the-badge)](https://github.com/navidmn56/VeloraBot)

</div>

---

<div align="center">

<img src="docs/screenshot/Screenshot.standard.png" alt="VeloraBot Main Interface" width="360" height="519">

</div>

---

## Overview

**VeloraBot** is a modular, production-ready Telegram bot built with Python and **aiogram 3** to automate the entire lifecycle of VPN configuration sales and customer operations.

It integrates natively with **MHSanaei 3X-UI** (VLESS/VMess/Trojan/Shadowsocks inbounds, subscription links, IP/HWID controls, live traffic sync) and optional **Azumi WireGuard** panels (automated peer provisioning, `.conf` files, QR codes, and visual WireGuard summary cards), paired with a complete billing, conversion, and AI support stack in both **Persian (RTL)** and **English (LTR)**.

---

## Key Features

| Module | Capabilities |
| ------ | ------------ |
| **3X-UI & WireGuard Provisioning** | Automated client/peer creation, multi-inbound category routing, service renewal (extend volume & days), live usage/online status sync, IP & HWID caps, QR codes, subscription links, and WireGuard `.conf` + visual cards |
| **Ready Packages & Custom Plans** | Categorized ready-made packages with badges, icons, per-category discounts, custom volume/duration builder, and free test/trial accounts with per-user limits |
| **Smart Payments & Shortage Pay** | Card-to-card checkout, wallet balance payments, and **Pay Remaining by Card** (shortage payment) that automatically **locks the user's wallet share as read-only** while the invoice is open, prevents double-spending, auto-releases on cancel/expiry/rejection, and auto-activates the service on approval |
| **Automatic SMS Bank Verification** | Automated bank transfer matching (BlueBank / Saman) via unique-amount reservation, one-tap user verification button, test mode, ambiguous-match protection, and admin retry / manual delivery fallback |
| **Invoice Lifecycle & Anti-Spam** | Maximum 2 open invoices per user (oldest automatically closed with yellow warning notice), silent expiration of overdue unpaid invoices, quiet hours, and per-user notification deduplication |
| **Growth & Sales Hub (CRO Engine)** | Unified admin hub controlling first-purchase offers, abandoned-cart reminders & rescue offers, trial check-in & expiry follow-up, win-back campaigns, loyalty cashback, wallet top-up bonuses, two-sided referrals, optional channel reward, and live conversion funnel analytics |
| **Smart Support & Gemini AI** | Choice between **Google Gemini AI Assistant** (read-only user-scoped account/balance/order context, context-aware action buttons, Smart Purchase Advisor with 24h cooldown and live catalog validation) and two-way **Human Support Tickets** with text/media exchange and input pause |
| **Transactions & Official PDF Statements** | Paginated in-bot transaction history and multi-page vector **PDF account statements** (Persian RTL with Jalali dates & English LTR) featuring summary cards, QR bot verification, and exact ledger reconciliation |
| **Security, Operations & Auto-Updater** | Concurrency payment/order guards (`payment_guard`, `order_guard`), rate limiting, server guard monitoring, forced channel join, optional manual user approval, daily usage SQLite tracking, automated backups, Telegram log channel, broadcast messaging, and in-bot **GitHub Auto-Updater** |

---

## Supported Panels

VeloraBot is built and tested specifically for:

* **MHSanaei 3X-UI** — https://github.com/MHSanaei/3x-ui (primary Xray/V2Ray panel)
* **Azumi WireGuard Panel** — optional dedicated WireGuard peer integration (`services/wg_panel_api.py`)

Other third-party VPN panels are not officially supported, and compatibility with future upstream panel releases is verified per update.

---

## Screenshots

### AI Support

<div align="center">

<img src="docs/screenshot/AiSupport.standard.png" alt="VeloraBot AI Support" width="360" height="519">

</div>

### Admin Panel

<div align="center">

<img src="docs/screenshot/Screenshot3.standard.png" alt="VeloraBot Admin Panel" width="360" height="519">

</div>

---

## Requirements

Before installing VeloraBot, make sure your server has:

* Linux server (Ubuntu / Debian recommended)
* Python 3.10+
* Git
* Telegram Bot Token (from `@BotFather`)
* MHSanaei 3X-UI panel & API credentials (and optional WireGuard panel / Gemini API key)

---

## Installation

### Quick Install

On an interactive Linux server, run the installer with root privileges:

```bash
curl -fsSL https://raw.githubusercontent.com/navidmn56/VeloraBot/main/install.sh | sudo bash
```

This downloads and runs the latest installer from the `main` branch. Always review `install.sh` before executing with root privileges.

### Manual Installation

#### 1. Clone the Repository

```bash
cd /opt
git clone https://github.com/navidmn56/VeloraBot.git
cd VeloraBot
```

#### 2. Create a Virtual Environment

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip
python3 -m venv .venv
source .venv/bin/activate
```

#### 3. Install Dependencies

```bash
pip install -r requirements.txt
```

#### 4. Configure the Bot

```bash
nano config.py
```

Set your Telegram bot token, admin ID, bank card details, MHSanaei 3X-UI panel settings, and any optional integrations (Gemini AI, WireGuard, SMS webhook).

#### 5. Run the Bot

```bash
python main.py
```

---

## systemd Service

For production deployments, run VeloraBot as a managed `systemd` service.

Create `/etc/systemd/system/velorabot.service`:

```ini
[Unit]
Description=VeloraBot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/VeloraBot
ExecStart=/opt/VeloraBot/.venv/bin/python /opt/VeloraBot/main.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

Enable and start the service:

```bash
sudo systemctl daemon-reload
sudo systemctl enable velorabot
sudo systemctl start velorabot
```

### Service Commands

```bash
sudo systemctl status velorabot        # Check service status
sudo systemctl restart velorabot       # Restart the bot
sudo systemctl stop velorabot          # Stop the bot
sudo journalctl -u velorabot -f        # Follow live logs
```

---

## Updating

You can update VeloraBot directly from the **Admin Panel → GitHub Updater**, or manually via Git:

```bash
cd /opt/VeloraBot
sudo systemctl stop velorabot

git pull origin main

source .venv/bin/activate
pip install -r requirements.txt

sudo systemctl restart velorabot
```

---

## Versioning

VeloraBot follows **Semantic Versioning (SemVer)**:

```text
vMAJOR.MINOR.PATCH
```

Current release: **`v1.9.10`**

### How Version Numbers Work

| Segment | Example (`v1.9.10`) | Meaning |
| ------- | ------------------- | ------- |
| **MAJOR** | **`1`** | Major architectural milestones, breaking changes, or incompatible platform/storage overhauls |
| **MINOR** | **`9`** | New features and backward-compatible capabilities added to the bot |
| **PATCH** | **`10`** | Bug fixes, UI/UX & copy refinements, and stability or performance improvements |

### Release Progression Examples

```text
v1.9.9  → v1.9.10   # Bug fixes, UI/UX refinements, wallet balance locking polish (PATCH)
v1.9.10 → v1.10.0   # New feature release (MINOR)
v1.x.x  → v2.0.0    # Major breaking architectural release (MAJOR)
```

### Highlights in `v1.9.10`

* Unified **Shortage Payment (Pay Remaining by Card)** flow across user invoices, admin receipts, manual approval, SMS auto-verification, order details, transactions/PDF, and admin statistics
* Clean standard invoice presentation for shortage orders showing only **Wallet Share** and **Final Transfer Amount** without clutter
* **Read-Only Locked Wallet Balance** for open shortage invoices: reserved wallet funds remain visible to the user/admin but cannot be double-spent until the invoice is completed, cancelled, rejected, or expired
* Consolidated Growth & Sales Hub, max-2 open invoice enforcement with silent expiry, anti-spam deduplication, and Gemini AI output/digit normalization

---

## Project Structure

```text
VeloraBot/
├── main.py                        # Bot bootstrap, shared helpers, and core callbacks
├── config.py                      # Environment & bot/panel configuration
├── database.py / db_storage.py    # Atomic JSON persistence & runtime state collections
├── user_manager.py                # Users, coupons, wallet balance & read-only balance locking
├── balance_system.py              # Wallet top-ups, shortage payment & auto-activation engine
├── sms_payment_system.py          # Automatic SMS bank payment verification & reservations
├── transaction_system.py          # User ledger aggregation & pagination
├── transaction_pdf_generator.py   # Bilingual (FA/EN) vector PDF statement generator
├── wireguard_system.py            # WireGuard config helpers & visual card generator
├── daily_usage_system.py          # Daily traffic usage SQLite tracker
├── alert_system.py                # Expiry & quota alert engine
├── logger_system.py               # Telegram log channel & audit events
├── routers/                       # Modular aiogram routers (shop, orders, payments, admin, AI, support, growth)
├── services/                      # Panel APIs (3X-UI, WireGuard), conversion engine, background tasks, updater
├── core/                          # Debounced save scheduler, task manager, state stores
├── utils/                         # Guards, filters, rate limiter, payment concurrency locks
├── strings/                       # Bilingual (FA / EN) localization tables
├── assets/                        # Fonts (Vazirmatn) & visual assets
├── docs/                          # Documentation & screenshots
├── data/                          # Runtime JSON/SQLite data (excluded from Git)
├── install.sh                     # Interactive Linux installer
└── requirements.txt               # Python dependencies
```

---

## Data Storage & Security

* Runtime data (users, orders, coupons, settings, SQLite daily usage) is stored inside `data/` and intentionally excluded from Git via `.gitignore`.
* Never commit private credentials, bot tokens, panel passwords, or API keys in `config.py`.

---

## Contributing

Bug reports, feature ideas, and pull requests are welcome. Please open an issue or submit a PR on GitHub.

---

## Author

<div align="center">

**Navid**

GitHub: https://github.com/navidmn56  
Project: https://github.com/navidmn56/VeloraBot

</div>

---

<div align="center">

**VeloraBot — Automated Telegram VPN Sales & Management**

</div>
