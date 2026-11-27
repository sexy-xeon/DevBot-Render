# -*- coding: utf-8 -*-
"""
DevBot — Telegram Bot + RDP Session integration.

A single Telegram bot that:
  - /start       → Connects to RDP, clones the public repo, starts the userbot
  - /screen      → Captures a screenshot of the RDP screen and sends it
  - /cmd <cmd>   → Runs a command on the RDP machine and returns output
  - /ping        → Checks if RDP session is alive

The RDP session runs in the background with auto-reconnect and
screen-alive (ext_out_queue consumer) so it never dies.
"""

import asyncio
import logging
import os
import subprocess
import sys
import threading
import time
from http.server import HTTPServer, BaseHTTPRequestHandler

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, ContextTypes, MessageHandler,
    filters
)

# Patch aardwolf BEFORE importing rdp_session (sets AlternateShell='cmd.exe')
from patch_aardwolf import patch as _patch_aardwolf
_patch_aardwolf()

# Import our RDP session module
from rdp_session import RDPSession

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
)
log = logging.getLogger("devbot")

# ──────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────
# Telegram hosting bot (receives commands from Telegram)
BOT_TOKEN = "8848834143:AAFhcpD06Z7H2o8n1zRbXH_iY_KjgQV9tVY"
OWNER_ID = 5206554804

# Userbot session string (runs on RDP machine as the actual user account)
USERBOT_SESSION = "9220893055:AAHtY-a3g6IzB9RlLS9X1ckBqJ6Pkx2F7kQ"
USERBOT_API_ID = "2040"
USERBOT_API_HASH = "b18441a1ff607e10a989891a5462e627"

# RDP connection settings (Sahibabad server)
RDP_HOST = "103.127.30.214"
RDP_PORT = 3330
RDP_USERNAME = "sahibabad"
RDP_PASSWORD = "pass@123"
RDP_DOMAIN = ""

# Repo to clone on RDP machine
REPO_URL = "https://github.com/sexy-xeon/DevBot.git"
RDP_CLONE_DIR = "C:\\DevBot"

# RDP session (persistent, single instance)
_rdp_session = None
_rdp_lock = threading.Lock()
_bot_app = None


def get_rdp_session() -> RDPSession:
    """Get or create the persistent RDP session."""
    global _rdp_session
    if _rdp_session is None:
        _rdp_session = RDPSession(auto_reconnect=True)
    return _rdp_session


# ──────────────────────────────────────────────
# Command handlers
# ──────────────────────────────────────────────

async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/start — Connect RDP, clone repo, install deps, start userbot with session string."""
    user_id = update.effective_user.id
    if user_id != OWNER_ID:
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    msg = await update.message.reply_text("⏳ RDP connect ho raha hai...")

    try:
        # Step 1: Connect to RDP
        rdp = get_rdp_session()
        if not rdp.is_ready:
            def _connect():
                rdp.connect(
                    host=RDP_HOST,
                    port=RDP_PORT,
                    username=RDP_USERNAME,
                    password=RDP_PASSWORD,
                    domain=RDP_DOMAIN,
                    timeout=60,
                )

            await asyncio.get_event_loop().run_in_executor(None, _connect)
            await msg.edit_text("✅ RDP connected. Cloning repo...")
        else:
            log.info("RDP already connected")

        # Step 2: Clone the repo on RDP machine
        clone_cmd = (
            f'if exist "{RDP_CLONE_DIR}" rmdir /s /q "{RDP_CLONE_DIR}" & '
            f'git clone {REPO_URL} "{RDP_CLONE_DIR}"'
        )
        clone_result = rdp.run_command(clone_cmd, timeout=120)
        log.info("Clone result: %s", clone_result[:200])

        # Step 3: Install Python dependencies on RDP machine
        await msg.edit_text("⏳ RDP par dependencies install ho rahe hain...")
        pip_cmd = (
            f'cd /d "{RDP_CLONE_DIR}" && '
            f'python -m pip install telethon requests qrcode gtts yt_dlp python-telegram-bot --quiet'
        )
        pip_result = rdp.run_command(pip_cmd, timeout=300)
        log.info("Pip result: %s", pip_result[:200])

        # Step 4: Start the userbot on RDP with session string
        await msg.edit_text("⏳ Userbot start ho raha hai...")

        # Set env vars and start userbot in background
        start_cmd = (
            f'cd /d "{RDP_CLONE_DIR}" && '
            f'set API_ID={USERBOT_API_ID} && '
            f'set API_HASH={USERBOT_API_HASH} && '
            f'set SESSION_STRING={USERBOT_SESSION} && '
            f'set USERBOT_OWNER_ID={OWNER_ID} && '
            f'set USERBOT_MODE=1 && '
            f'start "" python dev_userbot_hoster_fixed.py --userbot'
        )
        start_result = rdp.run_command(start_cmd, timeout=30)
        log.info("Start result: %s", start_result[:200])

        # Step 5: Take screenshot to confirm
        screenshot_path = "/home/user/telegram-rdp-bot/screen_start.png"
        rdp.save_screenshot(screenshot_path)

        await msg.edit_text(
            "✅ **DevBot RDP Userbot start ho gaya!**\n"
            f"📍 RDP: `{RDP_HOST}:{RDP_PORT}`\n"
            f"📁 Repo: `{REPO_URL}`\n"
            f"🔑 Session: Userbot active\n"
            f"🤖 Userbot: chal raha hai\n\n"
            f"Commands:\n"
            f"• `/screen` — Screenshot\n"
            f"• `/cmd <command>` — Command run karo\n"
            f"• `/ping` — Status check"
        )

        # Send screenshot
        if os.path.exists(screenshot_path):
            with open(screenshot_path, 'rb') as f:
                await update.message.reply_photo(photo=f, caption="📸 RDP screen")

    except Exception as e:
        log.error("Start error: %s", e)
        await msg.edit_text(f"❌ Error: `{e}`")


async def screen_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/screen — Capture and send RDP screen screenshot."""
    user_id = update.effective_user.id
    if user_id != OWNER_ID:
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    msg = await update.message.reply_text("📸 Screenshot le raha...")
    try:
        rdp = get_rdp_session()
        if not rdp.is_ready:
            await msg.edit_text("❌ RDP session not ready. Pehle /start karo.")
            return

        screenshot_path = "/home/user/telegram-rdp-bot/screen_live.png"
        rdp.save_screenshot(screenshot_path)

        if os.path.exists(screenshot_path):
            with open(screenshot_path, 'rb') as f:
                await update.message.reply_photo(photo=f, caption="📸 RDP screen")
            await msg.delete()
        else:
            await msg.edit_text("❌ Screenshot nahi mili.")
    except Exception as e:
        log.error("Screen error: %s", e)
        await msg.edit_text(f"❌ Error: `{e}`")


async def cmd_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/cmd <command> — Run a command on the RDP machine."""
    user_id = update.effective_user.id
    if user_id != OWNER_ID:
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    if not context.args:
        await update.message.reply_text("用法: `/cmd <command>`")
        return

    command = " ".join(context.args)
    msg = await update.message.reply_text(f"⏳ Running: `{command}`...")

    try:
        rdp = get_rdp_session()
        if not rdp.is_ready:
            await msg.edit_text("❌ RDP session not ready. Pehle /start karo.")
            return

        result = await asyncio.get_event_loop().run_in_executor(
            None, rdp.run_command, command, 30
        )

        if result.strip():
            await msg.edit_text(f"✅ **Result:**\n```\n{result[:500]}\n```")
        else:
            await msg.edit_text("❌ Empty output (RDP clipboard notification chain ruk sakti hai).")
    except Exception as e:
        log.error("Cmd error: %s", e)
        await msg.edit_text(f"❌ Error: `{e}`")


async def ping_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/ping — Check RDP session status."""
    user_id = update.effective_user.id
    if user_id != OWNER_ID:
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    rdp = get_rdp_session()
    if rdp.is_ready:
        await update.message.reply_text("✅ RDP session alive — ready")
    else:
        await update.message.reply_text("❌ RDP session not ready — /start karo")


# ──────────────────────────────────────────────
# Screenshot helper (add to RDPSession)
# ──────────────────────────────────────────────

def _screenshot_thread():
    """Take screenshot in a background thread."""
    if _rdp_session and _rdp_session._conn:
        buf = _rdp_session._conn.get_desktop_buffer()
        if buf:
            buf.save("/home/user/telegram-rdp-bot/screen_capture.png")


# Monkey-patch save_screenshot onto RDPSession
def _save_screenshot(self, path):
    """Save RDP screen buffer to a PNG file."""
    if self._conn is None:
        return False
    buf = self._conn.get_desktop_buffer()
    if buf:
        buf.save(path)
        return True
    return False

RDPSession.save_screenshot = _save_screenshot


# ──────────────────────────────────────────────
# Health check HTTP server (keeps Render port open)
# ──────────────────────────────────────────────

class _HealthHandler(BaseHTTPRequestHandler):
    """Simple health-check handler for Render."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, *args, **kwargs):
        # Suppress default HTTP server logging
        pass


def start_health_server(port: int = 8080):
    """Start a lightweight HTTP server in a background thread."""
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    log.info(f"Health server listening on 0.0.0.0:{port}")
    return server


# ──────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────

def main():
    """Start the Telegram bot."""
    log.info("Starting DevBot...")

    # Start health check server first (keeps Render port open)
    health_port = int(os.getenv("PORT", "8080"))
    start_health_server(health_port)

    global _bot_app
    _bot_app = Application.builder().token(BOT_TOKEN).build()

    # Add handlers
    _bot_app.add_handler(CommandHandler("start", start_handler))
    _bot_app.add_handler(CommandHandler("screen", screen_handler))
    _bot_app.add_handler(CommandHandler("cmd", cmd_handler))
    _bot_app.add_handler(CommandHandler("ping", ping_handler))

    # Set up error handler
    async def _error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, e: Exception):
        log.error("Bot error: %s", e)

    _bot_app.add_error_handler(_error_handler)

    log.info("DevBot started — waiting for commands...")
    _bot_app.run_polling()


if __name__ == "__main__":
    main()
