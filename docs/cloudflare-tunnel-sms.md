# Cloudflare Tunnel Setup for SMS Auto-Pay

VeloraBot listens for bank SMS webhooks **locally on `127.0.0.1:8088`**. Use a **Cloudflare Tunnel** (`cloudflared`) to expose it securely over HTTPS without opening any inbound ports on your server.

```text
Android SMS Forwarder ──(HTTPS)──▶ Cloudflare Tunnel ──▶ 127.0.0.1:8088 ──▶ VeloraBot
```

---

## 1. Create a Tunnel in Cloudflare

1. Open [Cloudflare Zero Trust](https://one.dash.cloudflare.com/).
2. Go to **Networks → Tunnels → Create a tunnel**.
3. Choose **Cloudflared**, name it `velorabot-sms`, and save.
4. Copy the `cloudflared service install ...` token command shown on screen.

---

## 2. Install `cloudflared` on Your Server

### Ubuntu / Debian (`amd64`)

```bash
curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb -o cloudflared.deb
sudo dpkg -i cloudflared.deb
sudo cloudflared service install YOUR_CF_TUNNEL_TOKEN
```

> On **ARM64** servers, replace `amd64` with `arm64`.

Check that the tunnel service is running:

```bash
sudo systemctl status cloudflared
```

---

## 3. Add a Public Hostname

Inside your tunnel's **Public Hostname** tab, add a route:

| Field | Value |
| ----- | ----- |
| **Subdomain / Domain** | `sms.yourdomain.com` |
| **Path** *(optional)* | `/api/sms-webhook` |
| **Service Type** | `HTTP` |
| **URL** | `127.0.0.1:8088` |

> Keep port `8088` closed in `ufw`/firewall — `cloudflared` connects locally inside the server.

---

## 4. Configure VeloraBot Admin Panel

Open **Admin Panel → SMS Auto-Pay**:

1. **Webhook URL:** Enter `https://sms.yourdomain.com` (the bot automatically appends `/api/sms-webhook`).
2. **Allowed Senders:** Add your bank's exact sender ID or number (an empty list blocks all auto-approvals).
3. **Webhook Token:** Reveal your `X-Secret-Token` and enable **HMAC-SHA256** (`X-Signature`) — recommended.
4. **Enable** the SMS system and keep **Test Mode** on until your first test passes.

---

## 5. Configure Android SMS Forwarder

| Setting | Value |
| ------- | ----- |
| **Request URL** | `https://sms.yourdomain.com/api/sms-webhook` |
| **Method** | `POST` |
| **Store failed messages for retry** | `ON` |
| **Sign with HMAC-SHA-256** | `ON` (paste your HMAC secret → sent as `X-Signature`) |

**Headers:**

```http
X-Secret-Token: YOUR_FULL_TOKEN
Content-Type: application/json
```

**JSON Payload Template:**

```json
{"sender":"%from%","message":"%text%","received_at":"%receivedStamp%"}
```

> Set Android battery optimization for SMS Forwarder to **Unrestricted** so forwarding stays active with the screen off.

---

## 6. Verify & Troubleshoot

```bash
# 1) Local check (on VPS)
curl -s http://127.0.0.1:8088/api/sms-webhook/health

# 2) Public Cloudflare Tunnel check
curl -s https://sms.yourdomain.com/api/sms-webhook/health
```

Expected response: `{"status": "ok", ...}`

Once confirmed, send a test SMS while **Test Mode** is on, review it in **SMS History** (one-tap **Add Sender** is available if rejected), and then switch to **Live Mode**.

| Error | Cause / Fix |
| ----- | ----------- |
| `HTTP 401` | Wrong `X-Secret-Token` or invalid `X-Signature` (HMAC secret mismatch). |
| `HTTP 503` | SMS Auto-Pay is disabled in the Admin Panel. |
| `HTTP 502` / `Error 1033` | `cloudflared` service is stopped or Public Hostname port doesn't match `webhook_port`. |
| `unparsed` | Sender ID is missing from **Allowed Senders** or the message is not a recognized bank SMS. |
