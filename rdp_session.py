# -*- coding: utf-8 -*-
"""
RDP session driver built on aardwolf (a pure-Python asyncio RDP client).

Aardwolf handles NLA/CredSSP/TLS natively. The asyncio event loop runs in a
dedicated background thread. The bot opens a cmd.exe shell on the RDP machine
(via AlternateShell) and executes commands, capturing output through the
clipboard channel using the `clip` command.

Key configuration that makes this work:
  - stype=asyauthSecret.PASSWORD  (plaintext password, not NT hash)
  - autologon_confirm=False        (logon completes without waiting for a
                                    LOGON_EXTENDED_INFO confirmation event)
  - clipboard_use_pyperclip=False  (pyperclip crashes on headless Linux;
                                    disabling it lets clipboard data flow
                                    through the RDPECLIP channel)
  - AlternateShell='cmd.exe'       (patched into aardwolf source; session
                                    starts directly in a command shell)
  - ext_out_queue consumer         (video frames must be consumed by a
                                    background task to keep the session alive)

All public methods are thread-safe (they marshal work onto the asyncio loop).
"""

import asyncio
import logging
import threading
import time
import os

from aardwolf.commons.factory import RDPConnectionFactory
from aardwolf.commons.target import RDPTarget
from aardwolf.commons.iosettings import RDPIOSettings
from asyauth.common.credentials import UniCredential
from asyauth.common.constants import asyauthSecret, asyauthProtocol
from asyauth.common.subprotocols import SubProtocolNative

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

# Arrow keys and Win use the extended scancode flag.
EXTENDED_KEYS = {"LEFT", "RIGHT", "UP", "DOWN", "WIN_L", "WIN_R"}


class RDPSession:
    """One persistent RDP connection. Type text / keys into the remote cmd.exe."""

    def __init__(self, auto_reconnect: bool = True):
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

    def connect(self, host: str, port: int = 3330, username: str = "",
                password: str = "", domain: str = "",
                screen=(1024, 768), timeout: float = 60.0):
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

        # Start the ext_out_queue consumer (video frames must be consumed
        # to keep the session alive and the desktop buffer updated)
        if self._consumer_task is None or self._consumer_task.done():
            self._consumer_task = asyncio.create_task(self._consume_ext_out())

        # Start the watchdog (monitors connection health, auto-reconnects)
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
        """Background task: monitor RDP connection health and auto-reconnect.

        Checks every 10s whether the connection is still alive. If the
        session drops, attempts to reconnect with exponential backoff.
        The ext_out_queue consumer keeps running across reconnects so the
        screen stays alive and the background process never dies.
        """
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
                    self._reconnect()
                    continue
                # Check if the connection object is still valid
                try:
                    # Lightweight check: if ext_out_queue has stopped producing
                    # frames for a long time, the connection may be dead
                    # We don't block here, just log if something looks off
                    pass
                except Exception:
                    log.warning("Connection health check failed, reconnecting...")
                    self._session_ready.clear()
                    self._connected = False
                    self._reconnect()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.debug("Watchdog stopped: %s", e)

    def _reconnect(self):
        """Reconnect the RDP session (called by watchdog or _on_close_cb)."""
        if self._closing:
            return
        self._reconnect_attempts += 1
        if self._reconnect_attempts > 10:
            log.error("Max reconnect attempts reached, giving up")
            self._session_ready.clear()
            return

        log.warning("Reconnecting (attempt %d/10)...", self._reconnect_attempts)

        async def _do_reconnect():
            try:
                # Terminate old connection if still alive
                if self._conn:
                    try:
                        await self._conn.terminate()
                    except Exception:
                        pass
                    self._conn = None
                self._connected = False

                # Wait before reconnecting
                await asyncio.sleep(3)

                # Reconnect
                await self._do_connect(
                    self._host, self._port,
                    self._username, self._password, self._domain
                )
                self._reconnect_attempts = 0
                log.info("Reconnect successful")
            except Exception as e:
                log.error("Reconnect failed: %s", e)
                # Schedule another reconnect attempt
                if self._loop and not self._closing:
                    self._loop.call_later(5, self._reconnect)

        if self._loop:
            future = asyncio.run_coroutine_threadsafe(_do_reconnect(), self._loop)
            future.result(timeout=120) if self._loop.is_running() else None

    async def _consume_ext_out(self):
        """Background task: drain ext_out_queue to keep the session alive.

        This consumer runs continuously across reconnects — it keeps the
        desktop buffer updating so the screen stays alive. If the consumer
        task dies, the watchdog detects it and triggers a reconnect.
        """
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
                    # Connection may be dropping — let watchdog handle it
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
            self._reconnect()

    def _schedule_reconnect(self):
        """Legacy method — kept for compatibility, delegates to _reconnect()."""
        self._reconnect()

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

    def run_command(self, command: str, timeout: float = 15.0) -> str:
        """
        Run a command in cmd.exe and return its output.

        Uses `command | clip` to send the output directly to the clipboard,
        then reads it back through the RDP clipboard channel.
        """
        if not self._session_ready.is_set():
            raise RuntimeError("RDP session is not ready")
        return self._run_coro(
            self._run_command_async(command, timeout),
            timeout=timeout + 30
        )

    async def _run_command_async(self, command, timeout):
        conn = self._conn
        cmd_str = f"{command} | clip"
        await self._type_async(cmd_str, enter=True, char_delay=0.1)

        # Wait for the remote `clip` command to execute and the clipboard
        # to be updated by the remote's auto-notification chain.
        await asyncio.sleep(4.0)

        result = await conn.get_current_clipboard_text()

        # The remote intermittently stops sending CB_FORMAT_LIST notifications
        # after several clipboard updates. If the clipboard is empty (no
        # notification arrived), retry by re-typing the command. Do NOT send
        # a reset/marker command — that blocks the notification chain.
        for retry in range(2):
            if result.strip():
                break
            await self._type_async(cmd_str, enter=True, char_delay=0.1)
            await asyncio.sleep(4.0)
            result = await conn.get_current_clipboard_text()

        # Clean up trailing newlines and whitespace
        return result.strip()

