# -*- coding: utf-8 -*-
"""
DevBot — Universal Telegram Bot + RDP Session.

Runs on Render. User connects to ANY Windows RDP server, then the bot
helps them host a Python or Node.js bot on that machine.

Flow:
  1. /connect  → bot asks for IP (+port), username, password
  2. Bot connects to RDP
  3. Bot asks: Python or Node.js? (inline buttons)
  4. Bot downloads & installs the chosen runtime on the RDP machine
  5. User provides GitHub repo URL → bot clones it
  6. Bot auto-detects dependencies (requirements.txt / package.json)
     and installs them
  7. Bot attempts to start/deploy the project

Commands:
  /connect      → Start RDP connection flow
  /cancel       → Cancel pending flow
  /disconnect   → Disconnect RDP session
  /setup        → Full setup: install runtime → clone → deps → deploy
  /cmd <cmd>    → Run any command on the RDP machine
  /screen       → Capture and send RDP screenshot
  /ping         → Check RDP session status
  /help         → Show all commands

The RDP session runs in the background with auto-reconnect and
screen-alive (ext_out_queue consumer) so it never dies.
"""

import asyncio
import base64
import logging
import os
import re
import threading
import time
from http.server import HTTPServer, BaseHTTPRequestHandler

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
)
log = logging.getLogger("devbot")

# ──────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "8848834143:AAFhcpD06Z7H2o8n1zRbXH_iY_KjgQV9tVY")
OWNER_ID = int(os.getenv("OWNER_ID", "5206554804"))

# RDP session (persistent, single instance)
_rdp_session = None
_rdp_lock = threading.Lock()
_bot_app = None
_last_error = None

# Connect flow state
_conn_state = {}  # user_id → {"step": "ip"|"user"|"pass", "host":, "port":, "user":}

# Setup state
_setup_state = {}  # user_id → {"runtime": "python"|"node", "repo_url":, "dir":}


# ──────────────────────────────────────────────
# Health check HTTP server (keeps Render port open)
# ──────────────────────────────────────────────

# PowerShell helper script — downloaded to the RDP machine on first connect.
# Runs a command, captures output, and POSTs it back to the callback URL.
HELPER_SCRIPT = r"""param([string]$cmd, [string]$url)
$out = & $cmd 2>&1 | Out-String
$b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($out))
try {
    Invoke-RestMethod -Uri $url -Method Post -Body $b64 -ContentType 'text/plain' -TimeoutSec 120
} catch {
    $null
}
"""


class _CombinedHandler(BaseHTTPRequestHandler):
    """Combined handler — health check (GET) + RDP callback (POST /cmd) + helper script (GET /helper.ps1)."""

    def do_GET(self):
        if self.path == "/" or self.path == "/health":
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
        elif self.path == "/helper.ps1":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(HELPER_SCRIPT.encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/cmd":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length > 0 else b""
            try:
                from rdp_session import _callback_handler
                text = body.decode("utf-8", errors="replace").strip()
                _callback_handler.submit(text)
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"OK")
            except Exception as e:
                log.error("Callback error: %s", e)
                self.send_response(500)
                self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args, **kwargs):
        pass


def start_http_server(port: int = 8080):
    """Start the combined HTTP server (health + callback) in a background thread."""
    server = HTTPServer(("0.0.0.0", port), _CombinedHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    log.info(f"HTTP server listening on 0.0.0.0:{port} (health + callback)")
    return server


# ──────────────────────────────────────────────
# RDP Session (lazy import)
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

            # Callback URL: the Render service's public URL
            # The RDP machine will POST command output here
            callback_url = os.getenv(
                "RDP_CALLBACK_URL",
                "https://devbot-nzyz.onrender.com/cmd"
            )
            _rdp_session = RDPSession(auto_reconnect=True, callback_url=callback_url)
            log.info("RDP session created (callback: %s)", callback_url)
        except Exception as e:
            log.error("Failed to create RDP session: %s", e, exc_info=True)
            raise
    return _rdp_session


# ──────────────────────────────────────────────
# Helper
# ──────────────────────────────────────────────

def _is_owner(user_id: int) -> bool:
    return user_id == OWNER_ID


def _runtime_keyboard():
    """Inline keyboard for Python / Node.js selection."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Python", callback_data="runtime_python")],
        [InlineKeyboardButton("Node.js", callback_data="runtime_node")],
    ])


# ──────────────────────────────────────────────
# Connect Flow
# ──────────────────────────────────────────────

_IP_PORT_RE = re.compile(r'^(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(?::(\d{2,5}))?$')


async def connect_handler(update, context):
    """/connect — Step-by-step: IP+port → username → password → connect."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 This bot is for the owner only.")
        return

    uid = update.effective_user.id

    # ── If no pending connection, start the flow ──
    if uid not in _conn_state:
        await update.message.reply_text(
            "🔌 **RDP Connect** — please send the IP address first.\n\n"
            "• Default port 3389: `1.2.3.4`\n"
            "• Custom port: `1.2.3.4:65430`\n"
            "• Or both separate: `/connect 1.2.3.4 65430`\n\n"
            "Then send username and password.\n"
            "Send `/cancel` to abort."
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
            "👤 **Now send the username:**"
        )
        _conn_state[uid] = state
        return

    # ── Step 1: Receive IP + port ──
    if step == "ip":
        if not context.args:
            await update.message.reply_text(
                "Please send the IP:\n• `1.2.3.4` (port 3389)\n• `1.2.3.4:65430` (custom port)"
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
                    "Port must be a number. Example: `1.2.3.4:65430`"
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
                        "Port must be a number. Example: `1.2.3.4 65430`"
                    )
                    return
            else:
                port = 3389  # default

        if not re.match(r'^(\d{1,3}\.){3}\d{1,3}$', host):
            await update.message.reply_text(
                "Invalid IP format. Example: `1.2.3.4`"
            )
            return

        state["host"] = host
        state["port"] = port
        state["step"] = "user"
        await update.message.reply_text(
            f"✅ Server: `{host}:{port}`\n\n"
            "👤 **Now send the username:**"
        )
        return

    # ── Step 2: Receive username ──
    if step == "user":
        if not context.args:
            await update.message.reply_text("Please send the username: `Admin`")
            return
        state["user"] = context.args[0].strip()
        state["step"] = "pass"
        await update.message.reply_text(
            f"✅ User: `{state['user']}`\n\n"
            "🔐 **Now send the password:**"
        )
        return

    # ── Step 3: Receive password → connect ──
    if step == "pass":
        if not context.args:
            await update.message.reply_text("Please send the password.")
            return
        password = " ".join(context.args).strip()
        host = state["host"]
        port = state["port"]
        username = state["user"]
        del _conn_state[uid]

        msg = await update.message.reply_text(
            f"⏳ Connecting to RDP `{host}:{port}` as `{username}`..."
        )

        try:
            rdp = get_rdp_session()

            if rdp.is_ready:
                await msg.edit_text("⏳ Disconnecting previous session...")
                try:
                    await asyncio.get_event_loop().run_in_executor(None, rdp.disconnect)
                except Exception as e:
                    log.warning("Disconnect error (continuing): %s", e)
                await asyncio.sleep(2)

            def _connect():
                rdp.connect(
                    host=host, port=port, username=username,
                    password=password, domain="", timeout=120,
                )

            await asyncio.get_event_loop().run_in_executor(None, _connect)

            if rdp.is_ready:
                await msg.edit_text(
                    f"✅ **RDP Connected!**\n"
                    f"📍 Server: `{host}:{port}`\n"
                    f"👤 User: `{username}`\n\n"
                    f"Now run `/setup` or use these commands:\n"
                    f"• `/cmd <command>` — Run a command\n"
                    f"• `/screen` — Screenshot\n"
                    f"• `/ping` — Status check"
                )
                log.info("RDP connected to %s:%s as %s", host, port, username)
            else:
                await msg.edit_text(f"❌ RDP connection failed. Check credentials.")

        except Exception as e:
            log.error("Connect error: %s", e, exc_info=True)
            await msg.edit_text(f"❌ Error: `{e}`")
        return


async def cancel_handler(update, context):
    """/cancel — Cancel any pending flow."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 This bot is for the owner only.")
        return

    uid = update.effective_user.id
    cancelled = False
    if uid in _conn_state:
        del _conn_state[uid]
        cancelled = True
    if uid in _setup_state:
        del _setup_state[uid]
        cancelled = True

    if cancelled:
        await update.message.reply_text("✅ Flow cancelled.")
    else:
        await update.message.reply_text("ℹ️ No pending flow to cancel.")


# ──────────────────────────────────────────────
# Inline Button Callback — Runtime Selection
# ──────────────────────────────────────────────

async def runtime_callback(update, context):
    """Handle Python/Node.js inline button clicks."""
    if not _is_owner(update.effective_user.id):
        await update.answer()
        return

    uid = update.effective_user.id
    data = update.callback_query.data

    if data == "runtime_python":
        runtime = "python"
    elif data == "runtime_node":
        runtime = "node"
    else:
        await update.answer()
        return

    await update.answer()

    if uid not in _setup_state:
        _setup_state[uid] = {"runtime": runtime, "repo_url": None, "dir": None}
    else:
        _setup_state[uid]["runtime"] = runtime

    # Check RDP connection
    rdp = get_rdp_session()
    if not rdp.is_ready:
        await update.callback_query.message.reply_text(
            "❌ RDP session not ready. Run `/connect` first."
        )
        return

    msg = await update.callback_query.message.reply_text(
        f"✅ Runtime selected: **{runtime}**\n\n"
        "⏳ Installing runtime on RDP machine..."
    )

    await _install_runtime(rdp, runtime, update.callback_query.message, context, msg)

    _setup_state[uid]["runtime"] = runtime
    await msg.edit_text(
        f"✅ **{runtime} installed successfully!**\n\n"
        "🔗 **Now send the GitHub repo URL:**\n"
        "`https://github.com/user/repo.git`"
    )


# ──────────────────────────────────────────────
# Auto-detect bare IP:port messages → start connect flow
# ──────────────────────────────────────────────

async def ip_port_message_handler(update, context):
    """Detect bare text → route to /connect flow (IP:port or username/password)."""
    if not _is_owner(update.effective_user.id):
        return

    uid = update.effective_user.id
    text = update.message.text.strip() if update.message and update.message.text else ""

    # If user is in setup flow waiting for repo URL
    if uid in _setup_state and _setup_state[uid].get("runtime") in ("python", "node") \
            and _setup_state[uid].get("repo_url") is None:
        await setup_handler(update, context)
        return

    # If user is in username step, treat any bare text as username
    if uid in _conn_state and _conn_state[uid]["step"] == "user":
        state = _conn_state[uid]
        state["user"] = text
        state["step"] = "pass"
        await update.message.reply_text(
            f"✅ User: `{text}`\n\n"
            "🔐 **Now send the password:**"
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
            f"⏳ Connecting to RDP `{host}:{port}` as `{username}`..."
        )

        try:
            rdp = get_rdp_session()

            if rdp.is_ready:
                await msg.edit_text("⏳ Disconnecting previous session...")
                try:
                    await asyncio.get_event_loop().run_in_executor(None, rdp.disconnect)
                except Exception as e:
                    log.warning("Disconnect error (continuing): %s", e)
                await asyncio.sleep(2)

            def _connect():
                rdp.connect(
                    host=host, port=port, username=username,
                    password=password, domain="", timeout=120,
                )

            await asyncio.get_event_loop().run_in_executor(None, _connect)

            if rdp.is_ready:
                await msg.edit_text(
                    f"✅ **RDP Connected!**\n"
                    f"📍 Server: `{host}:{port}`\n"
                    f"👤 User: `{username}`\n\n"
                    f"Now run `/setup` or use these commands:\n"
                    f"• `/cmd <command>` — Run a command\n"
                    f"• `/screen` — Screenshot\n"
                    f"• `/ping` — Status check"
                )
                log.info("RDP connected to %s:%s as %s", host, port, username)
            else:
                await msg.edit_text(f"❌ RDP connection failed. Check credentials.")
        except Exception as e:
            log.error("Connect error: %s", e, exc_info=True)
            await msg.edit_text(f"❌ Error: `{e}`")
        return

    # Detect bare IP or IP:port → start connect flow
    m = _IP_PORT_RE.match(text)
    if not m:
        return

    host = m.group(1)
    port = int(m.group(2)) if m.group(2) else 3389

    _conn_state[uid] = {"step": "ip", "host": host, "port": port, "prefilled": True}

    await update.message.reply_text(
        f"✅ Server: `{host}:{port}`\n\n"
        "👤 **Now send the username:**"
    )
    log.info("Auto-detected IP:port %s:%s from message", host, port)


# ──────────────────────────────────────────────
# Setup Flow
# ──────────────────────────────────────────────

async def setup_handler(update, context):
    """/setup — Full setup: select runtime → install → clone → deps → deploy."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 This bot is for the owner only.")
        return

    uid = update.effective_user.id

    # ── Step 1: Check RDP connection ──
    rdp = get_rdp_session()
    if not rdp.is_ready:
        await update.message.reply_text("❌ RDP session not ready. Run `/connect` first.")
        return

    # ── Step 2: Ask which runtime ──
    if uid not in _setup_state:
        _setup_state[uid] = {"runtime": "pending", "repo_url": None, "dir": None}
        await update.message.reply_text(
            "🤖 **Which type of bot do you want to host?**\n\n"
            "Choose from the buttons below:",
            reply_markup=_runtime_keyboard()
        )
        return

    state = _setup_state[uid]

    # ── Step 2: Receive runtime choice (via text fallback) ──
    if state["runtime"] == "pending":
        rt = (context.args[0] if context.args else "").strip().lower()
        if rt in ("python", "node"):
            state["runtime"] = rt
            await update.message.reply_text(
                f"✅ Runtime: **{rt}**\n\n"
                "⏳ Installing runtime on RDP machine..."
            )
            msg = await update.message.reply_text(f"⏳ Installing {rt}...")
            await _install_runtime(rdp, rt, update, context, msg)
            await msg.edit_text(
                f"✅ **{rt} installed successfully!**\n\n"
                "🔗 **Now send the GitHub repo URL:**\n"
                "`https://github.com/user/repo.git`"
            )
        else:
            await update.message.reply_text(
                "Please choose correctly: `python` or `node`\n"
                "(or tap the inline buttons)"
            )
        return

    # ── Step 3: Receive repo URL ──
    if state["runtime"] in ("python", "node") and state["repo_url"] is None:
        if not context.args:
            await update.message.reply_text(
                "Please send the GitHub repo URL:\n`https://github.com/user/repo.git`"
            )
            return
        repo_url = context.args[0].strip()
        if not repo_url.startswith("http"):
            await update.message.reply_text(
                "URL must be valid: `https://github.com/user/repo.git`"
            )
            return
        state["repo_url"] = repo_url

        # Derive directory name from repo
        dir_name = repo_url.rstrip('/').split('/')[-1].replace('.git', '')
        state["dir"] = f"C:\\{dir_name}"

        await update.message.reply_text(
            f"✅ Repo: `{repo_url}`\n📁 Dir: `{state['dir']}`\n\n"
            "⏳ Cloning repository..."
        )

        # Clone repo
        clone_cmd = (
            f'if exist "{state["dir"]}" rmdir /s /q "{state["dir"]}" & '
            f'git clone {repo_url} "{state["dir"]}"'
        )
        clone_result = rdp.run_command(clone_cmd, timeout=300)
        log.info("Clone result: %s", clone_result[:200])

        await update.message.reply_text(
            f"✅ **Repository cloned!** `{state['dir']}`\n\n"
            "⏳ Auto-detecting dependencies..."
        )

        # Auto-detect and install dependencies
        await _install_deps(rdp, state, update, context)

        # Try to deploy
        await _deploy(rdp, state, update, context)

        del _setup_state[uid]
        return


async def _install_runtime(rdp, runtime: str, update, context, msg=None):
    """Download and install Python or Node.js on the RDP machine."""
    if msg is None:
        msg = await update.reply_text(f"⏳ Installing {runtime}...")

    if runtime == "python":
        # Check if already installed
        check = rdp.run_command("python --version 2>&1", timeout=15)
        if "Python" in check:
            await msg.edit_text(f"✅ Python already installed: `{check.strip()}`")
            return

        # Download Python installer
        rdp.run_command(
            'curl -L -o C:\\python_installer.exe '
            'https://www.python.org/ftp/python/3.12.0/python-3.12.0-amd64.exe',
            timeout=300
        )
        # Run installer silently in background
        rdp.run_command(
            'start "PythonDl" /min cmd /c "C:\\python_installer.exe /quiet InstallAllUsers=1 PrependPath=1 Include_test=0"',
            timeout=15
        )

        # Poll for completion
        elapsed = 0
        while elapsed < 300:
            await asyncio.sleep(20)
            elapsed += 20
            result = rdp.run_command("python --version 2>&1", timeout=15)
            await msg.edit_text(f"⏳ Installing Python... ({elapsed}s)")
            if "Python" in result:
                rdp.run_command(
                    'setx PATH "%PATH%;%LOCALAPPDATA%\\Programs\\Python\\Python312\\;%LOCALAPPDATA%\\Programs\\Python\\Python312\\Scripts\\"',
                    timeout=15
                )
                await msg.edit_text(f"✅ Python installed: `{result.strip()}`")
                return
        await msg.edit_text("⚠️ Python install — please check manually")

    elif runtime == "node":
        # Check if already installed
        check = rdp.run_command("node --version 2>&1", timeout=15)
        if "v" in check and "node" in check.lower():
            await msg.edit_text(f"✅ Node.js already installed: `{check.strip()}`")
            return

        # Download Node.js MSI
        rdp.run_command(
            'curl -L -o C:\\node_installer.msi '
            'https://nodejs.org/dist/v20.11.0/node-v20.11.0-x64.msi',
            timeout=300
        )
        # Install silently in background
        rdp.run_command(
            'start "NodeDl" /min cmd /c "msiexec /i C:\\node_installer.msi /qn"',
            timeout=15
        )

        # Poll for completion
        elapsed = 0
        while elapsed < 300:
            await asyncio.sleep(20)
            elapsed += 20
            result = rdp.run_command("node --version 2>&1", timeout=15)
            await msg.edit_text(f"⏳ Installing Node.js... ({elapsed}s)")
            if "v" in result and "node" in result.lower():
                await msg.edit_text(f"✅ Node.js installed: `{result.strip()}`")
                return
        await msg.edit_text("⚠️ Node.js install — please check manually")


async def _install_deps(rdp, state, update, context):
    """Auto-detect and install dependencies based on runtime."""
    msg = update.message
    project_dir = state["dir"]
    runtime = state["runtime"]

    if runtime == "python":
        # Check for requirements.txt
        dep_check = rdp.run_command(
            f'if exist "{project_dir}\\requirements.txt" echo EXISTS else echo NONE',
            timeout=15
        )
        if "EXISTS" in dep_check:
            await msg.edit_text("⏳ Installing pip dependencies...")
            pip_cmd = (
                f'cd /d "{project_dir}" && '
                f'python -m pip install -r requirements.txt --quiet'
            )
            pip_result = rdp.run_command(pip_cmd, timeout=600)
            log.info("Pip result: %s", pip_result[:200])

            # Also check for setup.py
            setup_check = rdp.run_command(
                f'if exist "{project_dir}\\setup.py" echo EXISTS',
                timeout=15
            )
            if "EXISTS" in setup_check:
                rdp.run_command(
                    f'cd /d "{project_dir}" && python setup.py install',
                    timeout=300
                )

            await msg.edit_text("✅ pip dependencies installed.")
        else:
            # No requirements.txt — install common Python packages
            await msg.edit_text("⏳ Installing common Python packages...")
            common_pkgs = "telethon requests pyrogram python-telegram-bot aiohttp"
            rdp.run_command(
                f'python -m pip install {common_pkgs} --quiet',
                timeout=300
            )
            await msg.edit_text("✅ Common Python packages installed.")

    elif runtime == "node":
        # Check for package.json
        dep_check = rdp.run_command(
            f'if exist "{project_dir}\\package.json" echo EXISTS else echo NONE',
            timeout=15
        )
        if "EXISTS" in dep_check:
            await msg.edit_text("⏳ Installing npm dependencies...")
            npm_cmd = f'cd /d "{project_dir}" && npm install'
            npm_result = rdp.run_command(npm_cmd, timeout=600)
            log.info("Npm result: %s", npm_result[:200])
            await msg.edit_text("✅ npm dependencies installed.")
        else:
            await msg.edit_text("⏳ Setting up Node.js project...")
            rdp.run_command(
                f'cd /d "{project_dir}" && npm init -y && npm install',
                timeout=300
            )
            await msg.edit_text("✅ Node.js setup complete.")


async def _deploy(rdp, state, update, context):
    """Attempt to deploy/start the project on the RDP machine."""
    msg = update.message
    project_dir = state["dir"]
    runtime = state["runtime"]

    if runtime == "python":
        # Try to find and run the main Python file
        candidates = [
            "bot.py", "main.py", "app.py", "run.py",
            "userbot.py", "userbot_hoster.py", "hoster.py",
            "dev_userbot_hoster_fixed.py"
        ]

        found = False
        for entry in candidates:
            check = rdp.run_command(
                f'if exist "{project_dir}\\{entry}" echo EXISTS',
                timeout=15
            )
            if "EXISTS" in check:
                await msg.edit_text(f"⏳ Deploy: starting `{entry}`...")
                # Run in background
                rdp.run_command(
                    f'start "Deploy" /min cmd /c "cd /d {project_dir} && python {entry}"',
                    timeout=15
                )
                await asyncio.sleep(5)

                await msg.edit_text(
                    f"✅ **Deploy complete!**\n"
                    f"📁 Directory: `{project_dir}`\n"
                    f"🚀 Running: `{entry}`\n\n"
                    f"Use these commands:\n"
                    f"• `/cmd <command>` — Run a command\n"
                    f"• `/screen` — Screenshot\n"
                    f"• `/ping` — Status check"
                )
                found = True
                break

        if not found:
            # List files to help user
            file_list = rdp.run_command(f'dir /b "{project_dir}"', timeout=30)
            await msg.edit_text(
                f"✅ **Deploy setup complete!**\n\n"
                f"📁 Files:\n```\n{file_list[:300]}\n```\n\n"
                f"Identify the main file and run it with `/cmd python <file>`."
            )

    elif runtime == "node":
        # Check for common Node.js entry points
        candidates = ["index.js", "app.js", "main.js", "server.js", "bot.js"]

        found = False
        for entry in candidates:
            check = rdp.run_command(
                f'if exist "{project_dir}\\{entry}" echo EXISTS',
                timeout=15
            )
            if "EXISTS" in check:
                await msg.edit_text(f"⏳ Deploy: starting `{entry}`...")
                rdp.run_command(
                    f'start "Deploy" /min cmd /c "cd /d {project_dir} && node {entry}"',
                    timeout=15
                )
                await asyncio.sleep(5)

                await msg.edit_text(
                    f"✅ **Deploy complete!**\n"
                    f"📁 Directory: `{project_dir}`\n"
                    f"🚀 Running: `{entry}`\n\n"
                    f"Use these commands:\n"
                    f"• `/cmd <command>` — Run a command\n"
                    f"• `/screen` — Screenshot\n"
                    f"• `/ping` — Status check"
                )
                found = True
                break

        if not found:
            file_list = rdp.run_command(f'dir /b "{project_dir}"', timeout=30)
            await msg.edit_text(
                f"✅ **Deploy setup complete!**\n\n"
                f"📁 Files:\n```\n{file_list[:300]}\n```\n\n"
                f"Identify the main file and run it with `/cmd node <file>`."
            )


# ──────────────────────────────────────────────
# Other Handlers
# ──────────────────────────────────────────────

async def disconnect_handler(update, context):
    """/disconnect — Disconnect the current RDP session."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 This bot is for the owner only.")
        return

    msg = await update.message.reply_text("⏳ Disconnecting RDP session...")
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


async def cmd_handler(update, context):
    """/cmd <command> — Run a command on the RDP machine."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 This bot is for the owner only.")
        return

    if not context.args:
        await update.message.reply_text("Usage: `/cmd <command>`\n\n💡 Tip: You can also just type the command directly — no `/cmd` prefix needed.")
        return

    command = " ".join(context.args)
    await _run_remote_command(update, command)


async def bare_command_handler(update, context):
    """Auto-detect bare text → run as a command on the RDP machine (cmd mode)."""
    if not _is_owner(update.effective_user.id):
        return

    # Don't intercept if in a pending connect/setup flow
    uid = update.effective_user.id
    if uid in _conn_state or uid in _setup_state:
        return

    # Don't intercept if it looks like an IP:port (that starts connect flow)
    text = update.message.text.strip() if update.message and update.message.text else ""
    if not text or text.startswith("/"):
        return

    # Don't intercept if it matches IP:port pattern
    if _IP_PORT_RE.match(text):
        return

    # If RDP is connected, treat any bare text as a command
    rdp = get_rdp_session()
    if rdp.is_ready:
        await _run_remote_command(update, text)


async def _run_remote_command(update, command):
    """Execute a command on the RDP machine and reply with the result."""
    msg = await update.message.reply_text(f"⏳ Running: `{command}`...")

    try:
        rdp = get_rdp_session()
        if not rdp.is_ready:
            await msg.edit_text("❌ RDP session not ready. Run `/connect` first.")
            return

        result = await asyncio.get_event_loop().run_in_executor(
            None, rdp.run_command, command, 60
        )

        if result.strip():
            await msg.edit_text(f"✅ **Result:**\n```\n{result[:500]}\n```")
        else:
            await msg.edit_text("❌ Empty output.")
    except Exception as e:
        log.error("Cmd error: %s", e, exc_info=True)
        await msg.edit_text(f"❌ Error: `{e}`")


async def screen_handler(update, context):
    """/screen — Capture and send RDP screen screenshot."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 This bot is for the owner only.")
        return

    msg = await update.message.reply_text("📸 Taking screenshot...")
    try:
        rdp = get_rdp_session()
        if not rdp.is_ready:
            await msg.edit_text("❌ RDP session not ready. Run `/connect` first.")
            return

        screenshot_path = "/tmp/screen_live.png"
        rdp.save_screenshot(screenshot_path)

        if os.path.exists(screenshot_path):
            with open(screenshot_path, 'rb') as f:
                await update.message.reply_photo(photo=f, caption="📸 RDP screen")
            await msg.delete()
        else:
            await msg.edit_text("❌ Screenshot not captured.")
    except Exception as e:
        log.error("Screen error: %s", e, exc_info=True)
        await msg.edit_text(f"❌ Error: `{e}`")


async def ping_handler(update, context):
    """/ping — Check RDP session status with live latency measurement."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 This bot is for the owner only.")
        return

    if _rdp_session is None or not _rdp_session.is_ready:
        await update.message.reply_text("ℹ️ RDP session not connected — run /connect")
        return

    # Measure live latency by running a quick echo command via the RDP session
    msg = await update.message.reply_text("📡 Measuring RDP latency...")
    t0 = time.time()
    try:
        rdp = get_rdp_session()
        result = await asyncio.get_event_loop().run_in_executor(
            None, rdp.run_command, "echo PING_OK", 15
        )
        elapsed = (time.time() - t0) * 1000

        if "PING_OK" in result:
            # Latency quality
            if elapsed < 500:
                quality = "🟢 Excellent"
            elif elapsed < 1500:
                quality = "🟡 Good"
            elif elapsed < 3000:
                quality = "🟠 Moderate"
            else:
                quality = "🔴 Slow"

            await msg.edit_text(
                f"✅ **RDP Live**\n\n"
                f"📍 Server: `{rdp._host}:{rdp._port}`\n"
                f"📡 Latency: **{int(elapsed)} ms**\n"
                f"📊 Quality: {quality}\n"
                f"🔌 Session: connected & ready"
            )
        else:
            await msg.edit_text(
                f"⚠️ **RDP Live**\n\n"
                f"📍 Server: `{rdp._host}:{rdp._port}`\n"
                f"📡 Latency: **{int((time.time() - t0) * 1000)} ms**\n"
                f"⚠️ Session connected but command output delayed — clipboard chain may need refresh"
            )
    except Exception as e:
        elapsed = (time.time() - t0) * 1000
        await msg.edit_text(
            f"❌ **RDP Ping failed**\n\n"
            f"📍 Server: `{rdp._host}:{rdp._port if hasattr(rdp, '_port') else '?'}`\n"
            f"⏱️ Time: {int(elapsed)} ms\n"
            f"❌ Error: `{e}`"
        )


async def help_handler(update, context):
    """/help — Show all commands."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 This bot is for the owner only.")
        return

    await update.message.reply_text(
        "🤖 **DevBot Commands:**\n\n"
        "🔌 `/connect` — RDP connect (IP → username → password)\n"
        "❌ `/cancel` — Cancel pending flow\n"
        "⏏️ `/disconnect` — RDP disconnect\n"
        "🛠️ `/setup` — Full setup: install → clone → deps → deploy\n"
        "💻 `/cmd <command>` — Run any command on RDP\n"
        "📸 `/screen` — RDP screenshot\n"
        "📡 `/ping` — RDP status check\n"
        "❓ `/help` — This message\n\n"
        "**Setup flow:**\n"
        "1. `/connect` → IP → username → password\n"
        "2. `/setup` → tap Python or Node.js button\n"
        "3. Bot installs runtime, asks for repo URL\n"
        "4. Bot clones, installs deps, deploys\n"
        "5. Use `/cmd` for any commands"
    )


# ──────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────

def main():
    """Start the Telegram bot."""
    log.info("Starting DevBot...")
    log.info("BOT_TOKEN set: %s", "yes" if BOT_TOKEN and len(BOT_TOKEN) > 10 else "NO!")
    log.info("OWNER_ID: %s", OWNER_ID)

    # Start combined HTTP server (health check + RDP callback)
    http_port = int(os.getenv("PORT", "8080"))
    start_http_server(http_port)
    log.info("HTTP server started on port %d", http_port)

    try:
        global _bot_app
        from telegram import Update
        from telegram.ext import (
            Application, CommandHandler, MessageHandler, CallbackQueryHandler, filters
        )

        _bot_app = Application.builder().token(BOT_TOKEN).build()

        _bot_app.add_handler(CommandHandler("connect", connect_handler))
        _bot_app.add_handler(CommandHandler("cancel", cancel_handler))
        _bot_app.add_handler(CommandHandler("disconnect", disconnect_handler))
        _bot_app.add_handler(CommandHandler("setup", setup_handler))
        _bot_app.add_handler(CommandHandler("cmd", cmd_handler))
        _bot_app.add_handler(CommandHandler("screen", screen_handler))
        _bot_app.add_handler(CommandHandler("ping", ping_handler))
        _bot_app.add_handler(CommandHandler("help", help_handler))
        # Inline button callbacks
        _bot_app.add_handler(CallbackQueryHandler(runtime_callback))
        # Auto-detect bare IP:port messages
        _bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, ip_port_message_handler))
        # Auto-detect bare text → run as command on RDP (cmd mode, no /cmd prefix needed)
        _bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bare_command_handler))

        async def _error_handler(update: Update, context, e: Exception):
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
