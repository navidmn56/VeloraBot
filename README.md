<div align="center">

<h1>VeloraBot</h1>

<p><strong>Automated Telegram VPN Sales, Billing &amp; Management Bot</strong></p>

<p>
Built with Python &amp; <strong>aiogram 3</strong> for <strong>3X-UI</strong> and <strong>WireGuard</strong> — featuring automated payments, Gemini AI support, growth tools, bilingual PDF statements, and full in-bot emoji &amp; sticker customization.
</p>

[![Version](https://img.shields.io/badge/Version-v1.10.0-7C3AED?style=for-the-badge)](https://github.com/navidmn56/VeloraBot/releases)
[![Python](https://img.shields.io/badge/Python-3.11%2B-8B5CF6?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![aiogram](https://img.shields.io/badge/aiogram-3.x-9333EA?style=for-the-badge&logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![3X-UI](https://img.shields.io/badge/3X--UI-MHSanaei-6D28D9?style=for-the-badge&logo=github&logoColor=white)](https://github.com/MHSanaei/3x-ui)
[![Status](https://img.shields.io/badge/Status-Active-A855F7?style=for-the-badge)](https://github.com/navidmn56/VeloraBot)

<p>
  <a href="#quick-install">Quick Install</a> •
  <a href="#features">Features</a> •
  <a href="#screenshots">Screenshots</a> •
  <a href="#cli--migration">CLI &amp; Migration</a> •
  <a href="#cloudflare-tunnel-sms-auto-pay">Cloudflare Tunnel</a>
</p>

</div>

---

## Screenshots

<div align="center">
  <table>
    <tr>
      <td align="center"><strong>Main Interface</strong></td>
      <td align="center"><strong>AI Support</strong></td>
      <td align="center"><strong>Admin Panel</strong></td>
    </tr>
    <tr>
      <td align="center"><img src="docs/screenshot/Screenshot.standard.png" alt="Main Interface" width="240"></td>
      <td align="center"><img src="docs/screenshot/AiSupport.standard.png" alt="AI Support" width="240"></td>
      <td align="center"><img src="docs/screenshot/Screenshot3.standard.png" alt="Admin Panel" width="240"></td>
    </tr>
  </table>
</div>

---

## Features

- **3X-UI &amp; WireGuard** — Automated provisioning, renewals, live traffic sync, IP/HWID limits, QR codes, and WireGuard `.conf` + visual cards.
- **Shop &amp; Billing** — Ready packages, custom plans, free trials, card-to-card, wallet balance, and smart shortage payments with balance locking.
- **SMS Auto-Pay** — Automatic bank transfer verification with unique-amount reservation and one-tap confirmation.
- **In-Bot Emoji &amp; Sticker Manager** — Replace, preview, disable, or reset every premium emoji, sticker, and the `/start` reaction straight from the Admin Panel (no source edits).
- **AI Support &amp; Tickets** — Google Gemini AI assistant, purchase advisor, and two-way human support tickets.
- **Growth &amp; Analytics** — First-purchase offers, cart recovery, referrals, loyalty cashback, coupons, and bilingual (FA/EN) PDF statements.
- **Operations** — Automatic backups, server monitoring, GitHub one-click auto-updater, and interactive CLI management.

---

## Requirements

- Linux server (Ubuntu / Debian) with `systemd`
- Python 3.11+ *(installed automatically if missing)*
- Telegram Bot Token from `@BotFather`
- **MHSanaei 3X-UI** panel *(optional: Azumi WireGuard panel &amp; Gemini API key)*

---

## Quick Install

Run the purple interactive installer with a single command:

```bash
bash <(curl -Ls https://raw.githubusercontent.com/navidmn56/VeloraBot/main/install.sh)
```

> Always review remote scripts before running them as root.

<details>
<summary><strong>Manual Installation</strong></summary>

```bash
cd /opt
git clone https://github.com/navidmn56/VeloraBot.git
cd VeloraBot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
nano config.py
python main.py
```

</details>

---

## CLI &amp; Migration

After installation, manage your bot anytime using the `velorabot` command:

```bash
velorabot              # Open the interactive management panel
velorabot update       # Update to the latest version
velorabot config       # Edit config.py keys
velorabot backup       # Create an encrypted Setup Link (large-DB ready)
velorabot restore      # Restore & migrate from a Setup Link
velorabot repair       # Repair environment & fix permissions
velorabot logs         # Follow live service logs
```

> Encrypted migration archives automatically strip logs/backups, compact SQLite databases, support high-capacity upload hosts, and fall back to a temporary direct server-to-server link when needed.

<details id="cloudflare-tunnel-sms-auto-pay">
<summary><strong>Cloudflare Tunnel (SMS Auto-Pay)</strong></summary>

Expose the local webhook (`127.0.0.1:8088`) over HTTPS without opening any firewall ports:

```bash
curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb -o cloudflared.deb
sudo dpkg -i cloudflared.deb
sudo cloudflared service install YOUR_CF_TUNNEL_TOKEN
```

Point a Cloudflare **Public Hostname** (e.g. `sms.yourdomain.com`) to `http://127.0.0.1:8088`, then verify:

```bash
curl -s https://sms.yourdomain.com/api/sms-webhook/health
```

See the full step-by-step **[Cloudflare Tunnel &amp; SMS Setup Guide](docs/cloudflare-tunnel-sms.md)**.

</details>

---

## Security &amp; Author

Runtime data and logs stay inside `data/` (excluded from Git). Never commit tokens, passwords, or API keys in `config.py`.

<div align="center">

Built by **[Navid](https://github.com/navidmn56)** • **[VeloraBot Repository](https://github.com/navidmn56/VeloraBot)**

</div>
