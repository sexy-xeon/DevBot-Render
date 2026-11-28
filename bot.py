# -*- coding: utf-8 -*-
"""
DevBot — Universal Telegram Bot + RDP Session.

Runs on Render. User connects to ANY Windows RDP server, then the bot
helps them host a Python or Node.js bot on that machine.

Flow:
  1. /connect  → bot asks for IP (+port), username, password
  2. Bot connects to RDP
  3. Bot asks: Python ya Node.js?
  4. Bot downloads & installs the chosen runtime on the RDP machine
  5. User gives commands (git clone, mkdir, cd, ...) — all run on RDP
  6. Bot auto-detects dependencies (requirements.txt / package.json)
     and installs them
  7. Bot attempts to start/deploy the project

Commands:
  /connect      → Start RDP connection flow
  /cancel       → Cancel pending /connect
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

class _HealthHandler(BaseHTTPRequestHandler):
    """Health-check handler — also returns full diagnostics."""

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

            _rdp_session = RDPSession(auto_reconnect=True)
            log.info("RDP session created")
        except Exception as e:
            log.error("Failed to create RDP session: %s", e, exc_info=True)
            raise
    return _rdp_session


# ──────────────────────────────────────────────
# Helper
# ──────────────────────────────────────────────

def _is_owner(user_id: int) -> bool:
    return user_id == OWNER_ID


# ──────────────────────────────────────────────
# Connect Flow
# ──────────────────────────────────────────────

_IP_PORT_RE = re.compile(r'^(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(?::(\d{2,5}))?$')


async def connect_handler(update, context):
    """/connect — Step-by-step: IP+port → username → password → connect."""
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
                    password=password, domain="", timeout=120,
                )

            await asyncio.get_event_loop().run_in_executor(None, _connect)

            if rdp.is_ready:
                await msg.edit_text(
                    f"✅ **RDP Connect ho gaya!**\n"
                    f"📍 Server: `{host}:{port}`\n"
                    f"👤 User: `{username}`\n\n"
                    f"Ab `/setup` karo ya direct commands use karo:\n"
                    f"• `/cmd <command>` — Command run karo\n"
                    f"• `/screen` — Screenshot\n"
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
    cancelled = False
    if uid in _conn_state:
        del _conn_state[uid]
        cancelled = True
    if uid in _setup_state:
        del _setup_state[uid]
        cancelled = True

    if cancelled:
        await update.message.reply_text("✅ Flow cancel kar diya.")
    else:
        await update.message.reply_text("ℹ️ Koi pending flow nahi hai.")


# ──────────────────────────────────────────────
# Auto-detect bare IP:port messages → start connect flow
# ──────────────────────────────────────────────

async def ip_port_message_handler(update, context):
    """Detect bare text → route to /connect flow (IP:port or username/password)."""
    if not _is_owner(update.effective_user.id):
        return

    uid = update.effective_user.id
    text = update.message.text.strip() if update.message and update.message.text else ""

    # If user is in setup flow waiting for runtime choice, treat bare text as runtime
    if uid in _setup_state and _setup_state[uid].get("runtime") == "pending":
        rt = text.lower()
        if rt in ("python", "node"):
            await setup_handler(update, context)
        else:
            await update.message.reply_text(
                "Kuch sahi select karo: `python` ya `node`"
            )
        return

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
                    password=password, domain="", timeout=120,
                )

            await asyncio.get_event_loop().run_in_executor(None, _connect)

            if rdp.is_ready:
                await msg.edit_text(
                    f"✅ **RDP Connect ho gaya!**\n"
                    f"📍 Server: `{host}:{port}`\n"
                    f"👤 User: `{username}`\n\n"
                    f"Ab `/setup` karo ya direct commands use karo:\n"
                    f"• `/cmd <command>` — Command run karo\n"
                    f"• `/screen` — Screenshot\n"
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
        return

    host = m.group(1)
    port = int(m.group(2)) if m.group(2) else 3389

    _conn_state[uid] = {"step": "ip", "host": host, "port": port, "prefilled": True}

    await update.message.reply_text(
        f"✅ Server: `{host}:{port}`\n\n"
        "👤 **Ab username bhej do:**"
    )
    log.info("Auto-detected IP:port %s:%s from message", host, port)


# ──────────────────────────────────────────────
# Setup Flow
# ──────────────────────────────────────────────

async def setup_handler(update, context):
    """/setup — Full setup: select runtime → install → clone → deps → deploy."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    uid = update.effective_user.id

    # ── Step 1: Check RDP connection ──
    rdp = get_rdp_session()
    if not rdp.is_ready:
        await update.message.reply_text("❌ RDP session not ready. Pehle `/connect` karo.")
        return

    # ── Step 2: Ask which runtime ──
    if uid not in _setup_state:
        _setup_state[uid] = {"runtime": None, "repo_url": None, "dir": None}
        _setup_state[uid]["runtime"] = "pending"
        await update.message.reply_text(
            "🤖 **Kis tarika ka bot host karna chahte hain?**\n\n"
            "• `python` — Python bot\n"
            "• `node` — Node.js bot\n\n"
            "Bhej do: `python` ya `node`"
        )
        return

    state = _setup_state[uid]

    # ── Step 2: Receive runtime choice ──
    if state["runtime"] == "pending":
        rt = (context.args[0] if context.args else "").strip().lower()
        if rt in ("python", "node"):
            state["runtime"] = rt
            await update.message.reply_text(
                f"✅ Runtime: **{rt}**\n\n"
                "⏳ Runtime install ho raha hai RDP par..."
            )
            await _install_runtime(rdp, rt, update, context)
            # After install, ask for repo URL
            _setup_state[uid]["runtime"] = rt
            await update.message.reply_text(
                f"✅ **{rt} install ho gaya!**\n\n"
                "🔗 **Ab GitHub repo URL bhej do:**\n"
                "`https://github.com/user/repo.git`"
            )
        else:
            await update.message.reply_text(
                "Kuch sahi select karo: `python` ya `node`"
            )
        return

    # ── Step 3: Receive repo URL ──
    if state["runtime"] in ("python", "node") and state["repo_url"] is None:
        if not context.args:
            await update.message.reply_text(
                "GitHub repo URL bhej do:\n`https://github.com/user/repo.git`"
            )
            return
        repo_url = context.args[0].strip()
        if not repo_url.startswith("http"):
            await update.message.reply_text(
                "URL sahi hona chahiye: `https://github.com/user/repo.git`"
            )
            return
        state["repo_url"] = repo_url

        # Derive directory name from repo
        dir_name = repo_url.rstrip('/').split('/')[-1].replace('.git', '')
        state["dir"] = f"C:\\{dir_name}"

        await update.message.reply_text(
            f"✅ Repo: `{repo_url}`\n📁 Dir: `{state['dir']}`\n\n"
            "⏳ Clone ho raha hai..."
        )

        # Clone repo
        clone_cmd = (
            f'if exist "{state["dir"]}" rmdir /s /q "{state["dir"]}" & '
            f'git clone {repo_url} "{state["dir"]}"'
        )
        clone_result = rdp.run_command(clone_cmd, timeout=300)
        log.info("Clone result: %s", clone_result[:200])

        if state["dir"] in clone_result or "done" in clone_result.lower():
            await update.message.reply_text(
                f"✅ **Repo clone ho gaya!** `{state['dir']}`\n\n"
                "⏳ Dependencies auto-detect ho rahe hain..."
            )
        else:
            await update.message.reply_text(
                f"⚠️ Clone output: `{clone_result[:100]}`\n"
                f"Fir bhi aage badh raha hoon..."
            )

        # Auto-detect and install dependencies
        await _install_deps(rdp, state, update, context)

        # Try to deploy
        await _deploy(rdp, state, update, context)

        del _setup_state[uid]
        return


async def _install_runtime(rdp, runtime: str, update, context):
    """Download and install Python or Node.js on the RDP machine."""
    msg = await update.message.reply_text(f"⏳ {runtime} install ho raha hai...")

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
            await msg.edit_text(f"⏳ Python install ho raha hai... ({elapsed}s)")
            if "Python" in result:
                rdp.run_command(
                    'setx PATH "%PATH%;%LOCALAPPDATA%\\Programs\\Python\\Python312\\;%LOCALAPPDATA%\\Programs\\Python\\Python312\\Scripts\\"',
                    timeout=15
                )
                await msg.edit_text(f"✅ Python installed: `{result.strip()}`")
                return
        await msg.edit_text("⚠️ Python install — manual check karo")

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
            await msg.edit_text(f"⏳ Node.js install ho raha hai... ({elapsed}s)")
            if "v" in result and "node" in result.lower():
                await msg.edit_text(f"✅ Node.js installed: `{result.strip()}`")
                return
        await msg.edit_text("⚠️ Node.js install — manual check karo")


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
            await msg.edit_text("⏳ pip dependencies install ho rahe hain...")
            pip_cmd = (
                f'cd /d "{project_dir}" && '
                f'python -m pip install -r requirements.txt --quiet'
            )
            pip_result = rdp.run_command(pip_cmd, timeout=600)
            log.info("Pip result: %s", pip_result[:200])

            # Also check for setup.py or pyproject.toml
            setup_check = rdp.run_command(
                f'if exist "{project_dir}\\setup.py" echo EXISTS',
                timeout=15
            )
            if "EXISTS" in setup_check:
                rdp.run_command(
                    f'cd /d "{project_dir}" && python setup.py install',
                    timeout=300
                )

            await msg.edit_text("✅ pip dependencies install ho gaye.")
        else:
            # No requirements.txt — check for common Python packages
            await msg.edit_text("⏳ Common Python packages install ho rahe hain...")
            common_pkgs = "telethon requests pyrogram python-telegram-bot aiohttp"
            rdp.run_command(
                f'python -m pip install {common_pkgs} --quiet',
                timeout=300
            )
            await msg.edit_text("✅ Common Python packages install ho gaye.")

    elif runtime == "node":
        # Check for package.json
        dep_check = rdp.run_command(
            f'if exist "{project_dir}\\package.json" echo EXISTS else echo NONE',
            timeout=15
        )
        if "EXISTS" in dep_check:
            await msg.edit_text("⏳ npm dependencies install ho rahe hain...")
            npm_cmd = f'cd /d "{project_dir}" && npm install'
            npm_result = rdp.run_command(npm_cmd, timeout=600)
            log.info("Npm result: %s", npm_result[:200])
            await msg.edit_text("✅ npm dependencies install ho gaye.")
        else:
            await msg.edit_text("⏳ Common Node.js packages install ho rahe hain...")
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
        # Check for common entry points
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
                await msg.edit_text(f"⏳ Deploy: `{entry}` start ho raha hai...")
                # Run in background
                rdp.run_command(
                    f'start "Deploy" /min cmd /c "cd /d {project_dir} && python {entry}"',
                    timeout=15
                )
                await asyncio.sleep(5)
                # Take screenshot to confirm
                screenshot_path = "/tmp/deploy_screen.png"
                rdp.save_screenshot(screenshot_path)

                await msg.edit_text(
                    f"✅ **Deploy complete!**\n"
                    f"📁 Directory: `{project_dir}`\n"
                    f"🚀 Running: `{entry}`\n\n"
                    f"Ab ye commands use karo:\n"
                    f"• `/cmd <command>` — Command run karo\n"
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
                f"Main file identify karke `/cmd python <file>` se run karo."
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
                await msg.edit_text(f"⏳ Deploy: `{entry}` start ho raha hai...")
                rdp.run_command(
                    f'start "Deploy" /min cmd /c "cd /d {project_dir} && node {entry}"',
                    timeout=15
                )
                await asyncio.sleep(5)

                await msg.edit_text(
                    f"✅ **Deploy complete!**\n"
                    f"📁 Directory: `{project_dir}`\n"
                    f"🚀 Running: `{entry}`\n\n"
                    f"Ab ye commands use karo:\n"
                    f"• `/cmd <command>` — Command run karo\n"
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
                f"Main file identify karke `/cmd node <file>` se run karo."
            )


# ──────────────────────────────────────────────
# Other Handlers
# ──────────────────────────────────────────────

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


async def ping_handler(update, context):
    """/ping — Check RDP session status."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
        return

    if _rdp_session is not None and _rdp_session.is_ready:
        await update.message.reply_text("✅ RDP session alive — ready")
    else:
        await update.message.reply_text("ℹ️ RDP session not connected — /connect karo")


async def help_handler(update, context):
    """/help — Show all commands."""
    if not _is_owner(update.effective_user.id):
        await update.message.reply_text("🚫 Ye bot sirf owner ke liye hai.")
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
        "2. `/setup` → select `python` or `node`\n"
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

    # Start health check server FIRST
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
        _bot_app.add_handler(CommandHandler("setup", setup_handler))
        _bot_app.add_handler(CommandHandler("cmd", cmd_handler))
        _bot_app.add_handler(CommandHandler("screen", screen_handler))
        _bot_app.add_handler(CommandHandler("ping", ping_handler))
        _bot_app.add_handler(CommandHandler("help", help_handler))
        # Auto-detect bare IP:port messages
        _bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, ip_port_message_handler))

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
