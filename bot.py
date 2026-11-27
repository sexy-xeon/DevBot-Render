# -*- coding: utf-8 -*-
"""
DevBot — Universal Telegram Bot + RDP Session.

Works with ANY Windows RDP server. Connect with credentials via Telegram,
auto-installs Python + Node.js, then run any command on the remote machine.

Commands:
  /connect <host> <port> <user> <pass>  → Connect to any Windows RDP
  /disconnect                            → Disconnect current RDP session
  /install                              → Auto-install Python + Node.js on RDP
  /screen                               → Capture and send RDP screenshot
  /cmd <command>                        → Run a command on the RDP machine
  /ping                                 → Check RDP session status

The RDP session runs in the background with auto-reconnect and
screen-alive (ext_out_queue consumer) so it never dies.
"""

import asyncio
import logging
import os
import re
import subprocess
import sys
import threading
import time
from http.server import HTTPServer, BaseHTTPRequestHandler

from telegram import Update
from telegram.ext import (
    Application, CommandHandler, ContextTypes,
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
BOT_TOKEN = os.getenv("BOT_TOKEN", "8848834143:AAFhcpD06Z7H2o8n1zRbXH_iY_KjgQV9tVY")
OWNER_ID = int(os.getenv("OWNER_ID", "5206554804"))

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
# Helper: check if owner
# ──────────────────────────────────────────────

def _is_owner(user_id: int) -> bool:
    return user_id == OWNER_ID


# ──────────────────────────────────────────────
# Command handlers
# ──────────────────────────────────────────────

async def connect_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/connect <host> <port> <user> <pass> — Connect to any Windows RDP."""
    user_id = update.effective_user.id
    if not _is_owner(user_id):
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    if not context.args or len(context.args) < 4:
        await update.message.reply_text(
            "**用法:** `/connect <host> <port> <username> <password>`\n\n"
            "**Example:** `/connect 103.127.30.214 3330 sahibabad pass@123`\n"
            "Koi bhi Windows RDP server ho, creds bhej do — bot connect ho jayega."
        )
        return

    host = context.args[0].strip()
    port = int(context.args[1].strip())
    username = context.args[2].strip()
    password = context.args[3].strip()

    msg = await update.message.reply_text(f"⏳ RDP connect ho raha hai `{host}:{port}`...")

    try:
        rdp = get_rdp_session()

        # If already connected to a different host, disconnect first
        if rdp.is_ready:
            log.info("RDP already connected — disconnecting before reconnect")
            await msg.edit_text("⏳ Pehle wale session ko disconnect kar raha...")
            try:
                await asyncio.get_event_loop().run_in_executor(None, rdp.disconnect)
            except Exception as e:
                log.warning("Disconnect error (continuing): %s", e)
            await asyncio.sleep(2)

        def _connect():
            rdp.connect(
                host=host,
                port=port,
                username=username,
                password=password,
                domain="",
                timeout=60,
            )

        await asyncio.get_event_loop().run_in_executor(None, _connect)

        if rdp.is_ready:
            await msg.edit_text(
                f"✅ **RDP Connect ho gaya!**\n"
                f"📍 Server: `{host}:{port}`\n"
                f"👤 User: `{username}`\n\n"
                f"Ab ye commands use karo:\n"
                f"• `/install` — Python + Node.js install karo\n"
                f"• `/screen` — Screenshot\n"
                f"• `/cmd <command>` — Command run karo\n"
                f"• `/ping` — Status check"
            )
            log.info("RDP connected to %s:%s as %s", host, port, username)
        else:
            await msg.edit_text(f"❌ RDP connection failed. Credentials check karo.")

    except Exception as e:
        log.error("Connect error: %s", e)
        await msg.edit_text(f"❌ Error: `{e}`")


async def disconnect_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/disconnect — Disconnect the current RDP session."""
    user_id = update.effective_user.id
    if not _is_owner(user_id):
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    msg = await update.message.reply_text("⏳ RDP disconnect ho raha...")
    try:
        rdp = get_rdp_session()
        if rdp.is_ready:
            await asyncio.get_event_loop().run_in_executor(None, rdp.disconnect)
            await msg.edit_text("✅ RDP session disconnected.")
        else:
            await msg.edit_text("ℹ️ RDP session already disconnected.")
    except Exception as e:
        log.error("Disconnect error: %s", e)
        await msg.edit_text(f"❌ Error: `{e}`")


async def install_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/install — Auto-install Python + Node.js on the RDP Windows machine."""
    user_id = update.effective_user.id
    if not _is_owner(user_id):
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    msg = await update.message.reply_text("⏳ RDP par Python + Node.js install ho rahe hain...")

    try:
        rdp = get_rdp_session()
        if not rdp.is_ready:
            await msg.edit_text("❌ RDP session not ready. Pehle `/connect` karo.")
            return

        # ── Step 1: Check & Install Python ──
        await msg.edit_text("⏳ Python check kar raha...")
        check_py = rdp.run_command("python --version 2>&1", timeout=15)
        if "Python" in check_py:
            await msg.edit_text(f"✅ Python already installed: `{check_py.strip()}`")
        else:
            await msg.edit_text("⏳ Python install ho raha hai (winget)...")
            # Try winget first (Windows 10/11 built-in)
            py_install = (
                'winget install -e --id Python.Python.3.12 --accept-source-agreements '
                '--accept-package-agreements --silent 2>&1'
            )
            result = rdp.run_command(py_install, timeout=600)
            log.info("Python install result: %s", result[:200])

            # Refresh PATH so python is available immediately
            rdp.run_command("setx PATH \"%PATH%;%LOCALAPPDATA%\\Programs\\Python\\Python312\\;%LOCALAPPDATA%\\Programs\\Python\\Python312\\Scripts\\\"", timeout=15)

            check_py2 = rdp.run_command("python --version 2>&1", timeout=15)
            if "Python" in check_py2:
                await msg.edit_text(f"✅ Python installed: `{check_py2.strip()}`")
            else:
                # Fallback: download python installer and install silently
                await msg.edit_text("⏳ Winget fail hua — direct download se install kar raha...")
                download_cmd = (
                    'curl -L -o python_installer.exe '
                    'https://www.python.org/ftp/python/3.12.0/python-3.12.0-amd64.exe 2>&1'
                )
                rdp.run_command(download_cmd, timeout=300)
                install_cmd = (
                    'python_installer.exe /quiet InstallAllUsers=1 PrependPath=1 '
                    'Include_test=0 2>&1'
                )
                rdp.run_command(install_cmd, timeout=600)
                check_py3 = rdp.run_command("python --version 2>&1", timeout=15)
                await msg.edit_text(f"✅ Python install attempt: `{check_py3.strip()}`")

        # ── Step 2: Check & Install Node.js ──
        await msg.edit_text("⏳ Node.js check kar raha...")
        check_node = rdp.run_command("node --version 2>&1", timeout=15)
        if "v" in check_node and "node" in check_node.lower():
            await msg.edit_text(f"✅ Node.js already installed: `{check_node.strip()}`")
        else:
            await msg.edit_text("⏳ Node.js install ho raha hai (winget)...")
            node_install = (
                'winget install -e --id OpenJS.NodeJS.LTS --accept-source-agreements '
                '--accept-package-agreements --silent 2>&1'
            )
            result = rdp.run_command(node_install, timeout=600)
            log.info("Node install result: %s", result[:200])

            check_node2 = rdp.run_command("node --version 2>&1", timeout=15)
            if "v" in check_node2 and "node" in check_node2.lower():
                await msg.edit_text(f"✅ Node.js installed: `{check_node2.strip()}`")
            else:
                # Fallback: download node MSI and install
                await msg.edit_text("⏳ Winget fail hua — direct download se install kar raha...")
                download_cmd = (
                    'curl -L -o node_installer.msi '
                    'https://nodejs.org/dist/v20.11.0/node-v20.11.0-x64.msi 2>&1'
                )
                rdp.run_command(download_cmd, timeout=300)
                install_cmd = 'msiexec /i node_installer.msi /qn 2>&1'
                rdp.run_command(install_cmd, timeout=600)
                check_node3 = rdp.run_command("node --version 2>&1", timeout=15)
                await msg.edit_text(f"✅ Node.js install attempt: `{check_node3.strip()}`")

        # ── Step 3: Verify both ──
        final_py = rdp.run_command("python --version 2>&1", timeout=15)
        final_node = rdp.run_command("node --version 2>&1", timeout=15)
        pip_check = rdp.run_command("pip --version 2>&1", timeout=15)

        await msg.edit_text(
            "✅ **Install complete!**\n"
            f"🐍 Python: `{final_py.strip()}`\n"
            f"📦 Pip: `{pip_check.strip()}`\n"
            f"🟢 Node.js: `{final_node.strip()}`\n\n"
            f"Ab `/cmd npm install <package>` ya `/cmd pip install <package>` use karo."
        )

    except Exception as e:
        log.error("Install error: %s", e)
        await msg.edit_text(f"❌ Error: `{e}`")


async def screen_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/screen — Capture and send RDP screen screenshot."""
    user_id = update.effective_user.id
    if not _is_owner(user_id):
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    msg = await update.message.reply_text("📸 Screenshot le raha...")
    try:
        rdp = get_rdp_session()
        if not rdp.is_ready:
            await msg.edit_text("❌ RDP session not ready. Pehle /connect karo.")
            return

        screenshot_path = "/tmp/screen_live.png"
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
    if not _is_owner(user_id):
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
            await msg.edit_text("❌ RDP session not ready. Pehle /connect karo.")
            return

        result = await asyncio.get_event_loop().run_in_executor(
            None, rdp.run_command, command, 60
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
    if not _is_owner(user_id):
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    rdp = get_rdp_session()
    if rdp.is_ready:
        await update.message.reply_text("✅ RDP session alive — ready")
    else:
        await update.message.reply_text("❌ RDP session not ready — /connect karo")


# ──────────────────────────────────────────────
# Screenshot helper (monkey-patch onto RDPSession)
# ──────────────────────────────────────────────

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
    log.info("BOT_TOKEN set: %s", "yes" if BOT_TOKEN and len(BOT_TOKEN) > 10 else "NO!")
    log.info("OWNER_ID: %s", OWNER_ID)

    # Start health check server first (keeps Render port open)
    health_port = int(os.getenv("PORT", "8080"))
    start_health_server(health_port)
    log.info("Health server started on port %d", health_port)

    try:
        global _bot_app
        _bot_app = Application.builder().token(BOT_TOKEN).build()

        # Add handlers
        _bot_app.add_handler(CommandHandler("connect", connect_handler))
        _bot_app.add_handler(CommandHandler("disconnect", disconnect_handler))
        _bot_app.add_handler(CommandHandler("install", install_handler))
        _bot_app.add_handler(CommandHandler("screen", screen_handler))
        _bot_app.add_handler(CommandHandler("cmd", cmd_handler))
        _bot_app.add_handler(CommandHandler("ping", ping_handler))

        # Set up error handler
        async def _error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, e: Exception):
            log.error("Bot error: %s", e)

        _bot_app.add_error_handler(_error_handler)

        log.info("DevBot started — waiting for commands...")
        _bot_app.run_polling()
    except Exception as e:
        log.error("FATAL: Bot startup failed: %s", e, exc_info=True)
        # Keep health server alive but log the crash clearly
        while True:
            time.sleep(30)
            log.error("Bot still crashed — health server keeping port open")


if __name__ == "__main__":
    main()
