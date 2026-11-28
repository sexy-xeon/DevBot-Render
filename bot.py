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
import threading
import time
from http.server import HTTPServer, BaseHTTPRequestHandler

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

# RDP session (persistent, single instance) — lazy loaded
_rdp_session = None
_rdp_lock = threading.Lock()
_bot_app = None
_last_error = None


# ──────────────────────────────────────────────
# Health check HTTP server (keeps Render port open)
# ──────────────────────────────────────────────

class _HealthHandler(BaseHTTPRequestHandler):
    """Health-check handler — also returns full diagnostics for debugging."""

    def do_GET(self):
        diag = []
        diag.append("STATUS: OK")
        diag.append(f"BOT_TOKEN: {'set' if BOT_TOKEN and len(BOT_TOKEN) > 10 else 'MISSING'}")
        diag.append(f"OWNER_ID: {OWNER_ID}")
        diag.append(f"Bot app: {'built' if _bot_app is not None else 'NOT built'}")
        diag.append(f"RDP session: {'ready' if _rdp_session and _rdp_session.is_ready else 'not connected'}")
        if _last_error:
            diag.append(f"ERROR: {_last_error}")
        body = "\n".join(diag).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args, **kwargs):
        pass


def start_health_server(port: int = 8080):
    """Start a lightweight HTTP server in a background thread."""
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    log.info(f"Health server listening on 0.0.0.0:{port}")
    return server


# ──────────────────────────────────────────────
# RDP Session (lazy import — so bot runs even if aardwolf has issues)
# ──────────────────────────────────────────────

def get_rdp_session():
    """Get or create the persistent RDP session (lazy import)."""
    global _rdp_session
    if _rdp_session is not None:
        return _rdp_session

    with _rdp_lock:
        if _rdp_session is not None:
            return _rdp_session
        try:
            # Patch aardwolf BEFORE importing rdp_session
            from patch_aardwolf import patch as _patch_aardwolf
            _patch_aardwolf()

            from rdp_session import RDPSession

            # Monkey-patch save_screenshot onto RDPSession
            if not hasattr(RDPSession, 'save_screenshot'):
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

            _rdp_session = RDPSession(auto_reconnect=True)
            log.info("RDP session created")
        except Exception as e:
            log.error("Failed to create RDP session: %s", e, exc_info=True)
            raise
    return _rdp_session


# ──────────────────────────────────────────────
# Helper: check if owner
# ──────────────────────────────────────────────

def _is_owner(user_id: int) -> bool:
    return user_id == OWNER_ID


# ──────────────────────────────────────────────
# Command handlers
# ──────────────────────────────────────────────

# ── Connection state for step-by-step /connect ──
_conn_state = {}  # user_id → {"step": "ip"|"user"|"pass", "host":, "port":, "user":}


async def connect_handler(update, context):
    """/connect — Step-by-step: IP+port → password → connect (username=Admin)."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    uid = update.effective_user.id

    # ── If no pending connection, start the flow ──
    if uid not in _conn_state:
        await update.message.reply_text(
            "🔌 **RDP Connect** — pehle IP address bhejo.\n\n"
            "• Port 3389 hai to sirf IP: `1.2.3.4`\n"
            "• Alag port hai to: `1.2.3.4:65430`\n"
            "• Ya dono alag-alag: `/connect 1.2.3.4 65430`\n\n"
            "Phir username aur password bhej do.\n"
            "`/cancel` bhejo to ruk jayega."
        )
        return

    state = _conn_state[uid]
    step = state["step"]

    # ── If IP already prefilled (user typed bare IP:port), go to username ──
    if state.get("prefilled"):
        del _conn_state[uid]
        state["step"] = "user"
        await update.message.reply_text(
            f"✅ Server: `{state['host']}:{state['port']}`\n\n"
            "👤 **Ab username bhej do:**"
        )
        _conn_state[uid] = state
        return

    # ── Step 1: Receive IP + port ──
    if step == "ip":
        if not context.args:
            await update.message.reply_text(
                "IP bhej do:\n• `1.2.3.4` (port 3389)\n• `1.2.3.4:65430` (custom port)"
            )
            return

        raw = " ".join(context.args)
        host, port = None, None

        if ":" in raw:
            parts = raw.split(":", 1)
            host = parts[0].strip()
            try:
                port = int(parts[1].strip())
            except ValueError:
                await update.message.reply_text(
                    "Port ek number hona chahiye. Example: `1.2.3.4:65430`"
                )
                return
        else:
            parts = raw.split()
            host = parts[0].strip()
            if len(parts) >= 2:
                try:
                    port = int(parts[1].strip())
                except ValueError:
                    await update.message.reply_text(
                        "Port ek number hona chahiye. Example: `1.2.3.4 65430`"
                    )
                    return
            else:
                port = 3389  # default

        # Validate IP format
        import re
        if not re.match(r'^(\d{1,3}\.){3}\d{1,3}$', host):
            await update.message.reply_text(
                "IP address sahi format mein hona chahiye. Example: `1.2.3.4`"
            )
            return

        state["host"] = host
        state["port"] = port
        state["step"] = "user"
        await update.message.reply_text(
            f"✅ Server: `{host}:{port}`\n\n"
            "👤 **Ab username bhej do:**"
        )
        return

    # ── Step 2: Receive username ──
    if step == "user":
        if not context.args:
            await update.message.reply_text("Username bhej do: `Admin`")
            return
        state["user"] = context.args[0].strip()
        state["step"] = "pass"
        await update.message.reply_text(
            f"✅ User: `{state['user']}`\n\n"
            "🔐 **Ab password bhej do:**"
        )
        return

    # ── Step 3: Receive password → connect ──
    if step == "pass":
        if not context.args:
            await update.message.reply_text("Password bhej do.")
            return
        password = " ".join(context.args).strip()
        host = state["host"]
        port = state["port"]
        username = state["user"]
        del _conn_state[uid]  # clear state before connecting

        msg = await update.message.reply_text(
            f"⏳ RDP connect ho raha hai `{host}:{port}` as `{username}`..."
        )

        try:
            rdp = get_rdp_session()

            if rdp.is_ready:
                await msg.edit_text("⏳ Pehle wale session ko disconnect kar raha...")
                try:
                    await asyncio.get_event_loop().run_in_executor(None, rdp.disconnect)
                except Exception as e:
                    log.warning("Disconnect error (continuing): %s", e)
                await asyncio.sleep(2)

            def _connect():
                rdp.connect(
                    host=host, port=port, username=username,
                    password=password, domain="", timeout=60,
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
            log.error("Connect error: %s", e, exc_info=True)
            await msg.edit_text(f"❌ Error: `{e}`")
        return


async def cancel_handler(update, context):
    """/cancel — Cancel any pending /connect flow."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    uid = update.effective_user.id
    if uid in _conn_state:
        del _conn_state[uid]
        await update.message.reply_text("✅ Connect flow cancel kar diya.")
    else:
        await update.message.reply_text("ℹ️ Koi pending connect flow nahi hai.")


async def disconnect_handler(update, context):
    """/disconnect — Disconnect the current RDP session."""
    if not _is_owner(update.effective_user.id):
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
        log.error("Disconnect error: %s", e, exc_info=True)
        await msg.edit_text(f"❌ Error: `{e}`")


async def _run_bg_and_wait(rdp, bg_cmd: str, check_cmd: str, label: str,
                            msg, poll_interval: float = 30, max_wait: float = 600):
    """Launch a command in background on RDP, then poll until check_cmd succeeds."""
    # Start in a minimized background window — returns immediately
    rdp.run_command(f'start "{label}" /min cmd /c "{bg_cmd}"', timeout=15)
    log.info("Started %s in background", label)

    elapsed = 0
    while elapsed < max_wait:
        await asyncio.sleep(poll_interval)
        elapsed += poll_interval
        result = rdp.run_command(check_cmd, timeout=15)
        log.info("[%s] poll %ds: %s", label, int(elapsed), result.strip()[:50])
        # Check if the target is now available
        if label.startswith("Python") and "Python" in result:
            return True, result
        if label.startswith("Node") and "v" in result and "node" in result.lower():
            return True, result
        await msg.edit_text(
            f"⏳ {label} install ho raha hai... ({int(elapsed)}s elapsed)"
        )

    return False, result


async def install_handler(update, context):
    """/install — Auto-install Python + Node.js on the RDP Windows machine."""
    if not _is_owner(update.effective_user.id):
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
            await msg.edit_text("⏳ Python install start kar raha hai (background)...")

            # Try winget first — launch in background, poll for completion
            py_winget = (
                'winget install -e --id Python.Python.3.12 '
                '--accept-source-agreements --accept-package-agreements --silent'
            )
            ok, result = await _run_bg_and_wait(
                rdp, py_winget, "python --version 2>&1",
                "Python", msg, poll_interval=30, max_wait=600
            )

            if ok:
                # Refresh PATH
                rdp.run_command(
                    'setx PATH "%PATH%;%LOCALAPPDATA%\\Programs\\Python\\Python312\\;%LOCALAPPDATA%\\Programs\\Python\\Python312\\Scripts\\"',
                    timeout=15
                )
                await msg.edit_text(f"✅ Python installed: `{result.strip()}`")
            else:
                # Fallback: direct download installer
                await msg.edit_text("⏳ Winget fail hua — direct download se install kar raha...")
                rdp.run_command(
                    'curl -L -o C:\\python_installer.exe '
                    'https://www.python.org/ftp/python/3.12.0/python-3.12.0-amd64.exe',
                    timeout=300
                )
                # Run installer in background
                rdp.run_command(
                    'start "PythonDl" /min cmd /c "C:\\python_installer.exe /quiet InstallAllUsers=1 PrependPath=1 Include_test=0"',
                    timeout=15
                )
                ok2, result2 = await _run_bg_and_wait(
                    rdp, 'C:\\python_installer.exe /quiet InstallAllUsers=1 PrependPath=1',
                    "python --version 2>&1", "Python2", msg,
                    poll_interval=30, max_wait=600
                )
                final_py = rdp.run_command("python --version 2>&1", timeout=15)
                await msg.edit_text(f"✅ Python install attempt: `{final_py.strip()}`")

        # ── Step 2: Check & Install Node.js ──
        await msg.edit_text("⏳ Node.js check kar raha...")
        check_node = rdp.run_command("node --version 2>&1", timeout=15)
        if "v" in check_node and "node" in check_node.lower():
            await msg.edit_text(f"✅ Node.js already installed: `{check_node.strip()}`")
        else:
            await msg.edit_text("⏳ Node.js install start kar raha hai (background)...")

            node_winget = (
                'winget install -e --id OpenJS.NodeJS.LTS '
                '--accept-source-agreements --accept-package-agreements --silent'
            )
            ok, result = await _run_bg_and_wait(
                rdp, node_winget, "node --version 2>&1",
                "Node", msg, poll_interval=30, max_wait=600
            )

            if ok:
                await msg.edit_text(f"✅ Node.js installed: `{result.strip()}`")
            else:
                await msg.edit_text("⏳ Winget fail hua — direct download se install kar raha...")
                rdp.run_command(
                    'curl -L -o C:\\node_installer.msi '
                    'https://nodejs.org/dist/v20.11.0/node-v20.11.0-x64.msi',
                    timeout=300
                )
                rdp.run_command(
                    'start "NodeDl" /min cmd /c "msiexec /i C:\\node_installer.msi /qn"',
                    timeout=15
                )
                ok2, result2 = await _run_bg_and_wait(
                    rdp, 'msiexec /i C:\\node_installer.msi /qn',
                    "node --version 2>&1", "Node2", msg,
                    poll_interval=30, max_wait=600
                )
                final_node = rdp.run_command("node --version 2>&1", timeout=15)
                await msg.edit_text(f"✅ Node.js install attempt: `{final_node.strip()}`")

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
        log.error("Install error: %s", e, exc_info=True)
        await msg.edit_text(f"❌ Error: `{e}`")


async def screen_handler(update, context):
    """/screen — Capture and send RDP screen screenshot."""
    if not _is_owner(update.effective_user.id):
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
        log.error("Screen error: %s", e, exc_info=True)
        await msg.edit_text(f"❌ Error: `{e}`")


async def cmd_handler(update, context):
    """/cmd <command> — Run a command on the RDP machine."""
    if not _is_owner(update.effective_user.id):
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
        log.error("Cmd error: %s", e, exc_info=True)
        await msg.edit_text(f"❌ Error: `{e}`")


async def ping_handler(update, context):
    """/ping — Check RDP session status."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    if _rdp_session is not None and _rdp_session.is_ready:
        await update.message.reply_text("✅ RDP session alive — ready")
    else:
        await update.message.reply_text("ℹ️ RDP session not connected — /connect karo")


# ── Message handler: auto-detect IP:port → start connect flow ──
_IP_PORT_RE = re.compile(r'^(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(?::(\d{2,5}))?$')

async def ip_port_message_handler(update, context):
    """Detect bare text → route to /connect flow (IP:port or password)."""
    if not _is_owner(update.effective_user.id):
        return

    uid = update.effective_user.id
    text = update.message.text.strip() if update.message and update.message.text else ""

    # If user is in username step, treat any bare text as username
    if uid in _conn_state and _conn_state[uid]["step"] == "user":
        state = _conn_state[uid]
        state["user"] = text
        state["step"] = "pass"
        await update.message.reply_text(
            f"✅ User: `{text}`\n\n"
            "🔐 **Ab password bhej do:**"
        )
        return

    # If user is in password step, treat any bare text as password
    if uid in _conn_state and _conn_state[uid]["step"] == "pass":
        state = _conn_state[uid]
        host = state["host"]
        port = state["port"]
        username = state["user"]
        password = text
        del _conn_state[uid]

        msg = await update.message.reply_text(
            f"⏳ RDP connect ho raha hai `{host}:{port}` as `{username}`..."
        )

        try:
            rdp = get_rdp_session()

            if rdp.is_ready:
                await msg.edit_text("⏳ Pehle wale session ko disconnect kar raha...")
                try:
                    await asyncio.get_event_loop().run_in_executor(None, rdp.disconnect)
                except Exception as e:
                    log.warning("Disconnect error (continuing): %s", e)
                await asyncio.sleep(2)

            def _connect():
                rdp.connect(
                    host=host, port=port, username=username,
                    password=password, domain="", timeout=60,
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
            log.error("Connect error: %s", e, exc_info=True)
            await msg.edit_text(f"❌ Error: `{e}`")
        return

    # Detect bare IP or IP:port → start connect flow
    m = _IP_PORT_RE.match(text)
    if not m:
        return  # not an IP:port message — ignore

    host = m.group(1)
    port = int(m.group(2)) if m.group(2) else 3389

    _conn_state[uid] = {"step": "ip", "host": host, "port": port, "prefilled": True}

    await update.message.reply_text(
        f"✅ Server: `{host}:{port}`\n\n"
        "👤 **Ab username bhej do:**"
    )
    log.info("Auto-detected IP:port %s:%s from message", host, port)


# ──────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────

def main():
    """Start the Telegram bot."""
    log.info("Starting DevBot...")
    log.info("BOT_TOKEN set: %s", "yes" if BOT_TOKEN and len(BOT_TOKEN) > 10 else "NO!")
    log.info("OWNER_ID: %s", OWNER_ID)

    # Start health check server FIRST — before any other imports
    health_port = int(os.getenv("PORT", "8080"))
    start_health_server(health_port)
    log.info("Health server started on port %d", health_port)

    try:
        global _bot_app
        from telegram import Update
        from telegram.ext import Application, CommandHandler, MessageHandler, filters

        _bot_app = Application.builder().token(BOT_TOKEN).build()

        _bot_app.add_handler(CommandHandler("connect", connect_handler))
        _bot_app.add_handler(CommandHandler("cancel", cancel_handler))
        _bot_app.add_handler(CommandHandler("disconnect", disconnect_handler))
        _bot_app.add_handler(CommandHandler("install", install_handler))
        _bot_app.add_handler(CommandHandler("screen", screen_handler))
        _bot_app.add_handler(CommandHandler("cmd", cmd_handler))
        _bot_app.add_handler(CommandHandler("ping", ping_handler))
        # Auto-detect bare IP:port messages → start connect flow
        _bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, ip_port_message_handler))

        async def _error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, e: Exception):
            global _last_error
            _last_error = str(e)
            log.error("Bot error: %s", e, exc_info=True)

        _bot_app.add_error_handler(_error_handler)

        log.info("DevBot started — waiting for commands...")
        _bot_app.run_polling()
    except Exception as e:
        global _last_error
        _last_error = str(e)
        log.error("FATAL: Bot startup failed: %s", e, exc_info=True)
        while True:
            time.sleep(30)
            log.error("Bot crashed — health server still alive")


if __name__ == "__main__":
    main()
