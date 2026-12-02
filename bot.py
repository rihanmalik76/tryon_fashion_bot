"""
AI Virtual Try-On Telegram Bot
Python 3.11+

Secrets are read only from environment variables:
  TELEGRAM_BOT_TOKEN
  HF_TOKEN

Important:
- Hugging Face Spaces are third-party services; their API names and schemas can change.
- Render Free Web Services sleep after 15 minutes without inbound traffic and have ephemeral storage.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import socket
import tempfile
import threading
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from flask import Flask
from gradio_client import Client, handle_file
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application, CommandHandler, ContextTypes, MessageHandler, filters
)
from werkzeug.utils import secure_filename

# ---------------- Configuration ----------------
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
HF_TOKEN = os.getenv("HF_TOKEN", "").strip()

DATA_DIR = Path(os.getenv("DATA_DIR", "user_data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "user_state.json"

PRIMARY_SPACE = os.getenv("PRIMARY_VTON_SPACE", "yisol/IDM-VTON")
FALLBACK_SPACE = os.getenv("FALLBACK_VTON_SPACE", "zhengchong/CatVTON")
PRIMARY_API = os.getenv("PRIMARY_VTON_API", "/tryon")
FALLBACK_API = os.getenv("FALLBACK_VTON_API", "/run")
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "25"))
MAX_IMAGE_MB = int(os.getenv("MAX_IMAGE_MB", "15"))
MAX_DOWNLOAD_MB = int(os.getenv("MAX_DOWNLOAD_MB", "12"))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("tryon-bot")

# Per-user conversational state. Telegram file_id is retained alongside the local copy.
# On Render Free, DATA_DIR is ephemeral and will be erased on restart/redeploy/spin-down.
_state_lock = threading.Lock()


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text("utf-8")) if STATE_FILE.exists() else {}
    except (OSError, json.JSONDecodeError):
        log.exception("Could not read user state")
        return {}


def _save_state(state: dict) -> None:
    temp = STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), "utf-8")
    temp.replace(STATE_FILE)


def get_user_state(user_id: int) -> dict:
    with _state_lock:
        return _load_state().get(str(user_id), {})


def update_user_state(user_id: int, **values) -> None:
    with _state_lock:
        state = _load_state()
        state.setdefault(str(user_id), {}).update(values)
        _save_state(state)


def clear_user_state(user_id: int) -> None:
    with _state_lock:
        state = _load_state()
        state.pop(str(user_id), None)
        _save_state(state)
    path = DATA_DIR / f"user_{user_id}.jpg"
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("Could not delete saved selfie for user %s", user_id)


def convert_to_affiliate(url: str) -> str:
    """Replace this body later with your Cuelinks/EarnKaro integration."""
    return url


# ---------------- Safe product image scraper ----------------
SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
})


def _is_public_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        if parsed.username or parsed.password:
            return False
        host = parsed.hostname.lower()
        if host in {"localhost", "localhost.localdomain"}:
            return False
        # Resolve DNS and reject private/loopback/link-local/reserved targets (SSRF protection).
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global:
                return False
        return True
    except (ValueError, OSError):
        return False


def _download_image(url: str, destination: Path) -> bool:
    if not _is_public_http_url(url):
        return False
    try:
        with SESSION.get(url, timeout=REQUEST_TIMEOUT, stream=True, allow_redirects=True) as response:
            response.raise_for_status()
            final_url = response.url
            if not _is_public_http_url(final_url):
                return False
            content_type = response.headers.get("Content-Type", "").lower()
            if not content_type.startswith("image/"):
                return False
            length = int(response.headers.get("Content-Length", "0") or 0)
            if length and length > MAX_DOWNLOAD_MB * 1024 * 1024:
                return False
            total = 0
            with destination.open("wb") as out:
                for chunk in response.iter_content(64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_MB * 1024 * 1024:
                        out.close()
                        destination.unlink(missing_ok=True)
                        return False
                    out.write(chunk)
        return destination.exists() and destination.stat().st_size > 0
    except requests.RequestException:
        log.info("Image download failed", exc_info=True)
        return False


def scrape_product_image(product_url: str) -> Path | None:
    """Resolve redirects, then extract OpenGraph/Twitter/product image metadata."""
    url = product_url.strip()
    if not url.startswith(("https://", "http://")):
        url = "https://" + url
    if not _is_public_http_url(url):
        return None

    try:
        response = SESSION.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        response.raise_for_status()
        if not _is_public_http_url(response.url):
            return None
        soup = BeautifulSoup(response.text[:2_000_000], "html.parser")
        candidates = []
        for selector, attr in [
            ('meta[property="og:image"]', "content"),
            ('meta[property="og:image:secure_url"]', "content"),
            ('meta[name="twitter:image"]', "content"),
            ('meta[name="twitter:image:src"]', "content"),
        ]:
            node = soup.select_one(selector)
            if node and node.get(attr):
                candidates.append(urljoin(response.url, node[attr].strip()))

        # Common product image markup fallback.
        for node in soup.select('img[src], img[data-src]')[:15]:
            src = node.get("data-src") or node.get("src")
            if src and not src.startswith("data:"):
                candidates.append(urljoin(response.url, src.strip()))

        for image_url in candidates:
            path = Path(tempfile.mkstemp(suffix=".jpg")[1])
            if _download_image(image_url, path):
                return path
            path.unlink(missing_ok=True)
    except requests.RequestException:
        log.info("Product page scraping failed", exc_info=True)
    return None


# ---------------- Hugging Face inference ----------------
def _first_image_path(result) -> str | None:
    """Gradio output can be a filepath, dict, tuple, or list."""
    if isinstance(result, str):
        return result if Path(result).exists() else None
    if isinstance(result, dict):
        for key in ("path", "name", "url"):
            value = result.get(key)
            if isinstance(value, str) and Path(value).exists():
                return value
        for value in result.values():
            found = _first_image_path(value)
            if found:
                return found
    if isinstance(result, (list, tuple)):
        for value in result:
            found = _first_image_path(value)
            if found:
                return found
    return None


def _call_idm_vton(person_path: Path, garment_path: Path) -> str:
    """
    IDM-VTON's commonly published Gradio interface uses:
    dict (background/layers/composite), garm_img, garment_des,
    is_checked, is_checked_crop, denoise_steps, seed.
    If the Space changes its schema, inspect its 'Use via API' page and
    update PRIMARY_API / this adapter accordingly.
    """
    client = Client(PRIMARY_SPACE, hf_token=HF_TOKEN or None, verbose=False)
    person = handle_file(str(person_path))
    garment = handle_file(str(garment_path))
    result = client.predict(
        {"background": person, "layers": [], "composite": None},
        garment,
        "clothing",
        True,
        False,
        30,
        42,
        api_name=PRIMARY_API,
    )
    output = _first_image_path(result)
    if not output:
        raise RuntimeError("IDM-VTON returned no image file")
    return output


def _call_catvton(person_path: Path, garment_path: Path) -> str:
    """
    CatVTON Space API signatures can change. This adapter targets the common
    human-image / garment-image / category / inference-settings interface.
    Verify FALLBACK_API and argument order using the Space's 'Use via API' page.
    """
    client = Client(FALLBACK_SPACE, hf_token=HF_TOKEN or None, verbose=False)
    result = client.predict(
        handle_file(str(person_path)),
        handle_file(str(garment_path)),
        "upper",
        30,
        2.5,
        42,
        api_name=FALLBACK_API,
    )
    output = _first_image_path(result)
    if not output:
        raise RuntimeError("CatVTON returned no image file")
    return output


def run_tryon(person_path: Path, garment_path: Path) -> Path:
    errors = []
    for name, runner in (
        ("IDM-VTON", _call_idm_vton),
        ("CatVTON", _call_catvton),
    ):
        try:
            log.info("Trying %s", name)
            output = Path(runner(person_path, garment_path))
            if output.exists():
                final_path = DATA_DIR / f"result_{os.getpid()}.png"
                final_path.write_bytes(output.read_bytes())
                return final_path
            raise RuntimeError("Output file not found")
        except Exception as exc:
            log.exception("%s failed", name)
            errors.append(f"{name}: {type(exc).__name__}")
    raise RuntimeError("Both free VTON Spaces failed: " + "; ".join(errors))


# ---------------- Telegram handlers ----------------
START_TEXT = (
    "👋 *Welcome to AI Virtual Try-On!*\n\n"
    "Apne kapdon ko apni photo par virtually try karein.\n\n"
    "1️⃣ Sabse pehle apni ek clear, front-facing selfie bhejein "
    "(poora upper body visible ho to better).\n"
    "2️⃣ Uske baad Myntra, Ajio, Amazon, Meesho ya Flipkart ka product link bhejein, "
    "ya kapde ki photo/screenshot upload karein.\n"
    "3️⃣ Main AI try-on image banane ki koshish karunga.\n\n"
    "🔄 Selfie badalne ke liye `reset` ya `change` likhein.\n"
    "🔒 Aapki selfie bot storage mein save hoti hai aur AI processing ke liye third-party Hugging Face Space ko bheji jaati hai. `reset` se local saved copy delete kar sakte hain."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(START_TEXT, parse_mode="Markdown")


async def reset_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    clear_user_state(update.effective_user.id)
    context.user_data["awaiting_selfie"] = True
    await update.message.reply_text(
        "✅ Purani selfie delete kar di (available bot storage se).\n"
        "Ab apni nayi clear, front-facing selfie bhejein."
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    text = (message.text or "").strip()
    lowered = text.lower()

    if lowered in {"reset", "change", "/reset", "/change"}:
        await reset_photo(update, context)
        return

    state = get_user_state(update.effective_user.id)
    if not state.get("selfie_file_id"):
        await message.reply_text("Pehle apni clear, front-facing selfie bhejein. 📸")
        return

    match = re.search(r"https?://\S+|(?:www\.)?\b(?:myntr\.it|amzn\.to|amazon\.[a-z.]+|myntra\.com|ajio\.com|meesho\.com|flipkart\.com)\S*", text, re.I)
    if not match:
        await message.reply_text("Kapde ka product link ya photo bhejein. Link nahi chal raha ho to screenshot upload karein.")
        return

    url = match.group(0).rstrip(".,);]")
    await message.reply_text("🔎 Product image dhoondh raha hoon. Thoda wait karein...")
    garment_path = await asyncio.to_thread(scrape_product_image, url)
    if not garment_path:
        context.user_data["awaiting_garment"] = True
        context.user_data["pending_url"] = url
        await message.reply_text(
            "Is link se photo nahi mil payi, bas kapde ka screenshot ya photo bhej dein. 📷"
        )
        return
    await process_tryon(update, context, garment_path, url)


async def _telegram_file_to_path(update: Update, context: ContextTypes.DEFAULT_TYPE, file_id: str, suffix: str) -> Path:
    tg_file = await context.bot.get_file(file_id)
    path = DATA_DIR / f"upload_{update.effective_user.id}_{os.getpid()}{suffix}"
    await tg_file.download_to_drive(custom_path=path)
    if path.stat().st_size > MAX_IMAGE_MB * 1024 * 1024:
        path.unlink(missing_ok=True)
        raise ValueError(f"Image is too large. Maximum size is {MAX_IMAGE_MB} MB.")
    return path


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    user_id = update.effective_user.id
    photo = message.photo[-1]
    state = get_user_state(user_id)

    if not state.get("selfie_file_id") or context.user_data.get("awaiting_selfie"):
        try:
            path = await _telegram_file_to_path(update, context, photo.file_id, ".jpg")
        except Exception as exc:
            await message.reply_text(str(exc))
            return
        saved = DATA_DIR / f"user_{user_id}.jpg"
        path.replace(saved)
        update_user_state(user_id, selfie_file_id=photo.file_id, selfie_path=str(saved))
        context.user_data["awaiting_selfie"] = False
        await message.reply_text(
            "✅ Selfie save ho gayi! Ab kapde ka product link ya photo bhejein. 👕"
        )
        return

    try:
        garment_path = await _telegram_file_to_path(update, context, photo.file_id, ".jpg")
    except Exception as exc:
        await message.reply_text(str(exc))
        return

    pending_url = context.user_data.pop("pending_url", "")
    context.user_data["awaiting_garment"] = False
    await process_tryon(update, context, garment_path, pending_url)


async def process_tryon(update: Update, context: ContextTypes.DEFAULT_TYPE, garment_path: Path, source_url: str = "") -> None:
    user_id = update.effective_user.id
    state = get_user_state(user_id)
    selfie_path = DATA_DIR / f"user_{user_id}.jpg"

    # Restore local selfie from Telegram's file_id if ephemeral storage was cleared.
    if not selfie_path.exists() and state.get("selfie_file_id"):
        try:
            selfie_path = await _telegram_file_to_path(
                update, context, state["selfie_file_id"], ".jpg"
            )
        except Exception:
            await update.message.reply_text(
                "Aapki saved selfie ab available nahi hai. Please ek baar dobara selfie bhejein."
            )
            return

    if not selfie_path.exists():
        await update.message.reply_text("Pehle selfie bhejein. 📸")
        return

    await update.message.reply_text("✨ AI try-on start ho gaya hai. Queue ke hisaab se kuch minute lag sakte hain...")
    await context.bot.send_chat_action(update.effective_chat.id, ChatAction.UPLOAD_PHOTO)

    try:
        result_path = await asyncio.to_thread(run_tryon, selfie_path, garment_path)
        buy_url = convert_to_affiliate(source_url) if source_url else ""
        caption = "✨ *Aapka Virtual Try-On ready hai!*"
        keyboard = None
        if buy_url:
            caption += "\n\n🛒 Buy Here"
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🛒 Buy Here", url=buy_url)]])
        with result_path.open("rb") as image_file:
            await update.message.reply_photo(
                photo=image_file, caption=caption, parse_mode="Markdown",
                reply_markup=keyboard
            )
        result_path.unlink(missing_ok=True)
    except Exception:
        log.exception("Try-on failed for user %s", user_id)
        await update.message.reply_text(
            "😕 Abhi AI try-on service busy ya unavailable hai. Thodi der baad dobara try karein. "
            "Aap selfie dobara bhejne ki zaroorat nahi hai."
        )
    finally:
        if garment_path.exists():
            garment_path.unlink(missing_ok=True)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled Telegram error", exc_info=context.error)


# ---------------- Lightweight Flask health server ----------------
flask_app = Flask(__name__)


@flask_app.get("/")
def health():
    return "Bot is Alive", 200


@flask_app.get("/health")
def health_check():
    return {"status": "ok"}, 200


def start_health_server() -> None:
    port = int(os.getenv("PORT", "10000"))
    flask_app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable")
    if not HF_TOKEN:
        log.warning("HF_TOKEN is empty; public Spaces may still work with stricter limits.")

    threading.Thread(target=start_health_server, name="health-server", daemon=True).start()

    application = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("reset", reset_photo))
    application.add_handler(CommandHandler("change", reset_photo))
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    application.add_error_handler(error_handler)

    log.info("Starting Telegram polling")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
