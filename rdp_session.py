# -*- coding: utf-8 -*-
"""
RDP session driver built on aardwolf (a pure-Python asyncio RDP client).

Aardwolf handles NLA/CredSSP/TLS natively. The asyncio event loop runs in a
dedicated background thread. The bot opens a cmd.exe shell on the RDP machine
(via AlternateShell) and executes commands.

Command output is captured via an HTTP callback: a local HTTP server receives
a POST from the remote machine's PowerShell, completely bypassing the RDP
clipboard notification chain (which is intermittent and dies after a few
updates on many Windows Server configurations).

Key configuration that makes this work:
  - stype=asyauthSecret.PASSWORD  (plaintext password, not NT hash)
  - autologon_confirm=True        (logon completes and server confirms)
  - clipboard_use_pyperclip=False (pyperclip crashes on headless Linux)
  - AlternateShell='cmd.exe'      (patched into aardwolf source)
  - ext_out_queue consumer        (video frames must be consumed)
  - HTTP callback server          (command output bypasses clipboard)

All public methods are thread-safe (they marshal work onto the asyncio loop).
"""

import asyncio
import logging
import threading
import time
import os
import queue
import socket
import json
import urllib.request
import urllib.error

from aardwolf.commons.factory import RDPConnectionFactory
from aardwolf.commons.target import RDPTarget
from aardwolf.commons.iosettings import RDPIOSettings
from asyauth.common.credentials import UniCredential
from asyauth.common.constants import asyauthSecret, asyauthProtocol
from asyauth.common.subprotocols import SubProtocolNative
from aardwolf.protocol.x224.constants import SUPP_PROTOCOLS

log = logging.getLogger("rdp_session")

# PS/2 scan codes for the keys we need (make codes).
SCANCODES = {
    "ENTER": 0x1C,
    "BACKSPACE": 0x0E,
    "TAB": 0x0F,
    "ESC": 0x1B,
    "SPACE": 0x39,
    "DEL": 0x53,
    "LEFT": 0x4B,
    "RIGHT": 0x4D,
    "UP": 0x48,
    "DOWN": 0x50,
    "WIN_L": 0x5B,
    "WIN_R": 0x5C,
}

EXTENDED_KEYS = {"LEFT", "RIGHT", "UP", "DOWN", "WIN_L", "WIN_R"}


class _CmdCallbackHandler:
    """Thread-safe command output receiver for the HTTP callback server."""

    def __init__(self):
        self._results = queue.Queue()

    def submit(self, output: str):
        """Store a command output for the waiting run_command caller."""
        self._results.put(output)

    def get(self, timeout: float = 60.0) -> str:
        """Get the next command output, blocking up to timeout seconds."""
        try:
            return self._results.get(timeout=timeout)
        except queue.Empty:
            return ""

    def drain(self):
        """Clear any stale results."""
        while not self._results.empty():
            try:
                self._results.get_nowait()
            except queue.Empty:
                break


# Global callback handler (shared between RDPSession and HTTP server)
_callback_handler = _CmdCallbackHandler()


class RDPSession:
    """One persistent RDP connection. Type text / keys into the remote cmd.exe."""

    def __init__(self, auto_reconnect: bool = True, callback_url: str = "http://127.0.0.1:8080/cmd"):
        self._loop = None
        self._thread = None
        self._conn = None
        self._session_ready = threading.Event()
        self._auto_reconnect = auto_reconnect
        self._reconnect_attempts = 0
        self._connected = False
        self._lock = threading.Lock()
        self._consumer_task = None
        self._watchdog_task = None
        self._closing = False
        self._callback_url = callback_url

        # credentials / target, kept for reconnection
        self._host = None
        self._port = 3389
        self._username = ""
        self._password = ""
        self._domain = ""

    # ------------------------------------------------------------------ state

    @property
    def is_ready(self) -> bool:
        return self._session_ready.is_set()

    def wait_ready(self, timeout: float) -> bool:
        return self._session_ready.wait(timeout)

    # ------------------------------------------------------------------ setup

    def _start_loop(self):
        if self._loop is not None:
            return
        self._loop = asyncio.new_event_loop()
        t = threading.Thread(target=self._loop_thread, args=(self._loop,),
                             name="rdp-asyncio", daemon=True)
        t.start()
        self._thread = t

    def _loop_thread(self, loop):
        asyncio.set_event_loop(loop)
        loop.run_forever()

    def _run_coro(self, coro, timeout=None):
        """Run a coroutine on the loop thread and return its result (blocking)."""
        if self._loop is None:
            self._start_loop()
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout if timeout else 60)

    def connect(self, host: str, port: int = 3389, username: str = "",
                password: str = "", domain: str = "",
                screen=(1024, 768), timeout: float = 120.0):
        """Connect and block until the Windows cmd.exe session is ready."""
        self._start_loop()
        self._session_ready.clear()
        self._host, self._port = host, port
        self._username, self._password, self._domain = username, password, domain

        try:
            self._run_coro(self._do_connect(host, port, username, password, domain),
                           timeout=timeout)
            self._session_ready.wait(timeout)
            if not self._session_ready.is_set():
                raise TimeoutError(
                    f"RDP session to {host}:{port} did not become ready. "
                    "Check the IP, port, credentials, and that the RDP port is reachable."
                )
        except Exception:
            self._session_ready.clear()
            raise

        self._reconnect_attempts = 0
        log.info("Connected to RDP %s:%s as %s", host, port, username)

    async def _do_connect(self, host, port, username, password, domain):
        target = RDPTarget(
            ip=host,
            port=port,
            domain=domain,
            autologon=True,
            autologon_confirm=True,
            timeout=30,
        )

        credential = UniCredential(
            secret=password,
            username=username,
            domain=domain,
            stype=asyauthSecret.PASSWORD,
            protocol=asyauthProtocol.NTLM,
            subprotocol=SubProtocolNative(),
        )

        iosettings = RDPIOSettings()
        iosettings.clipboard_use_pyperclip = False
        iosettings.clipboard_store_data = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "clipboard_store.txt"
        )
        iosettings.supported_protocols = SUPP_PROTOCOLS.HYBRID_EX

        factory = RDPConnectionFactory(
            iosettings=iosettings,
            target=target,
            credential=credential,
        )

        conn = factory.get_connection(iosettings=iosettings)
        # Increase autologon/licensing timeout — default 15s is too short
        conn.autologon_timeout = 90
        log.info("Connecting to RDP %s:%s ... (autologon_timeout=90s)", host, port)

        result, err = await conn.connect()
        if err:
            raise RuntimeError(f"RDP connect failed: {err}")

        self._conn = conn
        self._connected = True

        # Start the ext_out_queue consumer (video frames must be consumed)
        if self._consumer_task is None or self._consumer_task.done():
            self._consumer_task = asyncio.create_task(self._consume_ext_out())

        # Start the watchdog
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog())

        # Wait for logon to complete
        for i in range(30):
            await asyncio.sleep(1)
            if conn.logon_info_received.is_set():
                log.info("Logon complete after %ds", i + 1)
                break
        else:
            log.warning("Logon did not complete within 30s, continuing anyway")

        # Wait for the desktop to fully render before accepting input.
        await asyncio.sleep(10)

        self._session_ready.set()
        log.info("RDP session established - cmd.exe ready")

    async def _watchdog(self):
        """Background task: monitor RDP connection health and auto-reconnect."""
        try:
            while True:
                await asyncio.sleep(10)
                if self._closing:
                    break
                if not self._connected or self._conn is None:
                    continue
                # Check if the consumer task died
                if self._consumer_task and self._consumer_task.done():
                    log.warning("Consumer task died, reconnecting...")
                    self._session_ready.clear()
                    self._connected = False
                    await self._reconnect_async()
                    continue
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.debug("Watchdog stopped: %s", e)

    async def _reconnect_async(self):
        """Async reconnect — runs on the loop thread without blocking."""
        if self._closing:
            return False
        self._reconnect_attempts += 1
        if self._reconnect_attempts > 10:
            log.error("Max reconnect attempts reached, giving up")
            self._session_ready.clear()
            return False

        log.warning("Reconnecting (attempt %d/10)...", self._reconnect_attempts)
        try:
            if self._conn:
                try:
                    await self._conn.terminate()
                except Exception:
                    pass
                self._conn = None
            self._connected = False

            await asyncio.sleep(3)

            await self._do_connect(
                self._host, self._port,
                self._username, self._password, self._domain
            )
            self._reconnect_attempts = 0
            log.info("Reconnect successful")
            return True
        except Exception as e:
            log.error("Reconnect failed: %s", e)
            return False

    async def _consume_ext_out(self):
        """Background task: drain ext_out_queue to keep the session alive."""
        try:
            while True:
                if self._conn is None:
                    await asyncio.sleep(1)
                    continue
                try:
                    frame = await self._conn.ext_out_queue.get()
                    if frame is None:
                        break
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await asyncio.sleep(1)
                    continue
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.debug("ext_out consumer stopped: %s", e)

    # ------------------------------------------------------------------ reconnect

    def _on_close_cb(self):
        self._session_ready.clear()
        self._connected = False
        if self._auto_reconnect and self._host:
            log.warning("Connection closed — triggering auto-reconnect")
            if self._loop:
                asyncio.run_coroutine_threadsafe(self._reconnect_async(), self._loop)

    def disconnect(self):
        self._auto_reconnect = False
        self._closing = True
        self._session_ready.clear()
        if self._conn is not None and self._loop is not None:
            try:
                async def _disc():
                    try:
                        if self._consumer_task:
                            self._consumer_task.cancel()
                    except Exception:
                        pass
                    try:
                        if self._watchdog_task:
                            self._watchdog_task.cancel()
                    except Exception:
                        pass
                    try:
                        await self._conn.terminate()
                    except Exception:
                        pass
                    self._connected = False
                    self._conn = None
                self._run_coro(_disc(), timeout=10)
            except Exception:
                pass

    # ------------------------------------------------------------------ input

    def send_text(self, text: str, enter: bool = True, char_delay: float = 0.02):
        """Type ASCII text into the focused cmd.exe window on the RDP machine."""
        if not self._session_ready.is_set():
            raise RuntimeError("RDP session is not ready")
        self._run_coro(self._type_async(text, enter, char_delay), timeout=300)

    async def _type_async(self, text, enter, char_delay):
        conn = self._conn
        for ch in text:
            o = ord(ch)
            if o > 0xFFFF:
                continue
            await conn.send_key_char(ch, True)
            await asyncio.sleep(char_delay)
            await conn.send_key_char(ch, False)
            await asyncio.sleep(char_delay)
        if enter:
            await conn.send_key_scancode(SCANCODES["ENTER"], True, False)
            await asyncio.sleep(0.05)
            await conn.send_key_scancode(SCANCODES["ENTER"], False, False)
            await asyncio.sleep(0.05)

    def send_key(self, name: str, press_and_release: bool = True):
        """Send a special key (ENTER, WIN_L, BACKSPACE, arrows, ...)."""
        if not self._session_ready.is_set():
            raise RuntimeError("RDP session is not ready")
        if name not in SCANCODES:
            raise ValueError(f"unknown key: {name}")
        code = SCANCODES[name]
        extended = name in EXTENDED_KEYS

        async def _do():
            conn = self._conn
            await conn.send_key_scancode(code, True, extended)
            if press_and_release:
                await conn.send_key_scancode(code, False, extended)

        self._run_coro(_do(), timeout=30)

    # ------------------------------------------------------------------ command execution

    def run_command(self, command: str, timeout: float = 60.0) -> str:
        """
        Run a command in cmd.exe and return its output.

        Uses an HTTP callback: a PowerShell one-liner on the remote machine
        runs the command, captures the output, and POSTs it back to the
        local HTTP server. This completely bypasses the RDP clipboard
        notification chain (which is intermittent and dies on many
        Windows Server configurations).
        """
        if not self._session_ready.is_set():
            raise RuntimeError("RDP session is not ready")
        return self._run_coro(
            self._run_command_async(command, timeout),
            timeout=timeout + 30
        )

    async def _prewake(self, timeout: float = 10.0):
        """Hit the health endpoint to wake up the Render service before sending a command."""
        health_url = self._callback_url.rsplit("/", 1)[0] + "/"
        try:
            await asyncio.get_event_loop().run_in_executor(
                None, self._http_get, health_url, timeout
            )
            log.debug("Pre-wake sent to %s", health_url)
        except Exception as e:
            log.debug("Pre-wake failed (will try anyway): %s", e)

    @staticmethod
    def _http_get(url: str, timeout: float):
        import urllib.request
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception:
            return None

    async def _ensure_helper_script(self):
        """Download the helper script to the RDP machine (once per session)."""
        if getattr(self, "_helper_ready", False):
            return
        conn = self._conn
        helper_url = self._callback_url.rsplit("/", 1)[0] + "/helper.ps1"
        helper_path = "C:\\devbot_helper.ps1"

        # Type: curl.exe -s -o C:\devbot_helper.ps1 <helper_url>
        cmd = f'curl.exe -s -o {helper_path} {helper_url}'
        await self._type_async(cmd, enter=True, char_delay=0.05)
        await asyncio.sleep(3)

        # Verify download succeeded
        check = f'if exist {helper_path} echo OK'
        await self._type_async(check, enter=True, char_delay=0.05)
        await asyncio.sleep(2)

        # Read clipboard to check (clipboard works for first command after connect)
        result = await conn.get_current_clipboard_text()
        if "OK" in result:
            self._helper_ready = True
            log.info("Helper script downloaded to RDP machine")
        else:
            log.warning("Helper script download may have failed, will retry per command")
            self._helper_ready = False

    async def _run_command_async(self, command, timeout):
        conn = self._conn
        callback_url = self._callback_url

        # Pre-wake the Render service so the callback can be received
        await self._prewake(timeout=8.0)

        # Ensure helper script is on the RDP machine
        try:
            await self._ensure_helper_script()
        except Exception as e:
            log.debug("Helper script ensure failed: %s", e)

        # Escape the command for PowerShell
        safe_cmd = command.replace("'", "''")

        # Drain any stale results
        _callback_handler.drain()

        # Method 1: Use helper script (preferred)
        if getattr(self, "_helper_ready", False):
            helper_path = "C:\\devbot_helper.ps1"
            full_cmd = (
                f'powershell -NoProfile -ExecutionPolicy Bypass -File {helper_path} '
                f'-cmd "{safe_cmd}" -url "{callback_url}"'
            )
        else:
            # Method 2: Inline PowerShell with curl.exe (fallback)
            temp_file = f"C:\\devbot_tmp_{int(time.time()*1000)}.txt"
            ps_script = (
                f"$out = & {{ {safe_cmd} }} 2>&1 | Out-String; "
                f"[IO.File]::WriteAllText('{temp_file}', $out); "
                f"curl.exe -s -X POST -H 'Content-Type: text/plain' "
                f"--data-binary @'{temp_file}' '{callback_url}'; "
                f"Remove-Item '{temp_file}' -ErrorAction SilentlyContinue"
            )
            full_cmd = f'powershell -NoProfile -Command "{ps_script}"'

        # Type the command
        await self._type_async(full_cmd, enter=True, char_delay=0.05)

        # Wait for the callback to arrive
        result = _callback_handler.get(timeout=timeout)
        if result:
            return result.strip()

        # Callback failed — try clipboard fallback (works for first command after connect/reconnect)
        log.warning("Callback timed out, trying clipboard fallback...")
        return await self._clipboard_fallback(command, timeout)

    async def _clipboard_fallback(self, command, timeout):
        """Fallback: use clipboard for command output (works after fresh connect/reconnect)."""
        conn = self._conn
        cmd_str = f"{command} | clip"

        # Read clipboard before
        before = (await conn.get_current_clipboard_text()).strip()

        for attempt in range(3):
            await self._type_async(cmd_str, enter=True, char_delay=0.1)
            await asyncio.sleep(4.0)
            result = (await conn.get_current_clipboard_text()).strip()
            if result and result != before:
                return result
            await asyncio.sleep(1.0)

        return ""
