# AI Virtual Try-On Telegram Bot

Telegram bot: selfie memory + product-link image scraping + Hugging Face Gradio Spaces.

## 1. Important limitations (read before deployment)

- **Rotate the tokens shared in chat.** Create a new Telegram bot token with BotFather and a new Hugging Face READ token. Never paste secrets into `bot.py` or commit them to Git.
- Render Free Web Services **sleep after 15 minutes without inbound traffic**. The Flask endpoint prevents port-binding errors, but it does not guarantee a continuously running Telegram polling process. A ping/cron service is not a reliable 24/7 workaround. Render describes its free services as for hobby/testing, not production.
- Render's free filesystem is **ephemeral**. The bot stores `user_<id>.jpg` and a small JSON state file locally, but files can disappear on restart, redeploy, or spin-down. Telegram's `file_id` is retained as a recovery aid only while the JSON state file survives. For durable photo memory, use persistent object storage/database or a paid persistent disk.
- Hugging Face Spaces may sleep, queue, change their API or impose free GPU quotas. The bot tries IDM-VTON, then CatVTON, but cannot guarantee either Space is available or that free inference is unlimited.
- The two Space adapters use commonly seen API signatures. If either Space changes its Gradio interface, inspect its **Use via API** page and update the API name/argument order in `bot.py` or the Render environment variables.

## 2. Files

- `bot.py` — Telegram handlers, photo storage, scraper, VTON calls, Flask health server.
- `requirements.txt` — Python dependencies.
- `README.md` — setup and deployment.

## 3. Create / rotate API keys

### Telegram
1. Open Telegram and chat with `@BotFather`.
2. Use `/revoke` for the exposed token (or regenerate the token using BotFather).
3. Copy the newly generated bot token.

### Hugging Face
1. Open https://huggingface.co/settings/tokens
2. Revoke the exposed token.
3. Create a new token with **Read** permission.
4. Keep both tokens private.

## 4. Run locally (optional)

Use Python 3.11 or 3.12.

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt
```

Set environment variables (PowerShell):

```powershell
$env:TELEGRAM_BOT_TOKEN="PASTE_NEW_TELEGRAM_TOKEN"
$env:HF_TOKEN="PASTE_NEW_HF_READ_TOKEN"
python bot.py
```

macOS/Linux:

```bash
export TELEGRAM_BOT_TOKEN="PASTE_NEW_TELEGRAM_TOKEN"
export HF_TOKEN="PASTE_NEW_HF_READ_TOKEN"
python bot.py
```

Open `http://127.0.0.1:10000/` and expect `Bot is Alive`.

## 5. Deploy on Render

1. Create a GitHub repository and upload `bot.py`, `requirements.txt`, and `README.md`.
2. Sign in at https://render.com and choose **New → Web Service**.
3. Connect the GitHub repository.
4. Configure:
   - **Runtime:** Python
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python bot.py`
   - **Instance Type:** Free (testing only)
5. Under **Environment**, add:
   - `TELEGRAM_BOT_TOKEN` = your newly rotated BotFather token
   - `HF_TOKEN` = your newly rotated Hugging Face READ token
   - `PYTHON_VERSION` = `3.11.11` (if offered as an environment variable)
   - Optional: `PRIMARY_VTON_SPACE` = `yisol/IDM-VTON`
   - Optional: `FALLBACK_VTON_SPACE` = `zhengchong/CatVTON`
   - Optional: `PRIMARY_VTON_API` = `/tryon`
   - Optional: `FALLBACK_VTON_API` = `/run`
6. Click **Create Web Service** and wait for the deploy to finish.
7. Open the Render service URL. It should display `Bot is Alive`.
8. Open your Telegram bot and send `/start`.

**Important:** Render Free can spin down after 15 minutes without inbound web traffic. While asleep, Telegram long polling stops receiving updates until the service wakes. A free external cron ping can sometimes wake the service, but is not a supported 24/7 guarantee and may be delayed or throttled. For dependable always-on bot operation, use an always-on compute plan or a hosting provider that explicitly supports an always-on free worker.

## 6. Bot usage

1. Send `/start`.
2. Upload a clear, front-facing selfie (preferably upper body visible).
3. Send a shopping product URL or upload a clothing photo/screenshot.
4. If the product site blocks scraping, upload a screenshot/photo of the clothing.
5. Send `reset` or `change` to clear the saved selfie and upload a new one.

## 7. Hugging Face API compatibility check

The Gradio API is not a universal fixed interface. For each Space:

1. Open `https://huggingface.co/spaces/yisol/IDM-VTON` (primary) or `https://huggingface.co/spaces/zhengchong/CatVTON` (fallback).
2. Find **Use via API**.
3. Confirm the endpoint name and argument order.
4. If different, update `PRIMARY_API` / `FALLBACK_API` and the respective `_call_*` adapter in `bot.py`.

Hugging Face's official API documentation: https://huggingface.co/docs/hub/spaces-api-endpoints

## 8. Privacy and safety

- Ask users to upload only photos they have permission to use.
- Tell users their photos are sent to third-party Hugging Face Spaces for processing.
- Do not use the bot to create deceptive, non-consensual, or intimate imagery.
- Add a privacy policy and a proper persistent deletion workflow before making the bot public.
- Local image files are deleted after processing where possible. `reset` removes the locally stored selfie and the user's bot state.
