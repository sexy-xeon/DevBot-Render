#!/usr/bin/env python3
"""Test HTTP callback approach for RDP command execution."""
import asyncio
import base64
import logging
import sys
import threading
import time
import urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler

sys.path.insert(0, "/home/user/render-deploy")
from patch_aardwolf import patch as _patch
_patch()

from aardwolf.commons.factory import RDPConnectionFactory
from aardwolf.commons.target import RDPTarget
from aardwolf.commons.iosettings import RDPIOSettings
from aardwolf.protocol.x224.constants import SUPP_PROTOCOLS
from asyauth.common.credentials import UniCredential
from asyauth.common.constants import asyauthSecret, asyauthProtocol
from asyauth.common.subprotocols import SubProtocolNative

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')

HOST, PORT, USER, PASS = "103.127.30.214", 3330, "sahibabad", "pass@123"

# ── Local HTTP callback server ──
received = []

class CallbackHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path == "/cmd":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length > 0 else b""
            text = body.decode("utf-8", errors="replace").strip()
            received.append(text)
            print(f"\n✅ CALLBACK RECEIVED: {text[:80]}...")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"OK")
        else:
            self.send_response(404)
            self.end_headers()
    def log_message(self, *args, **kwargs):
        pass

def start_callback_server(port=8080):
    server = HTTPServer(("0.0.0.0", port), CallbackHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server

# Get public IP
public_ip = "136.67.240.191"
try:
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect(("8.8.8.8", 80))
    public_ip = s.getsockname()[0]
    s.close()
except:
    pass

callback_url = f"http://{public_ip}:8080/cmd"
print(f"[TEST] Callback URL: {callback_url}")

# ── Main test ──
async def main():
    srv = start_callback_server(8080)
    print(f"[TEST] Callback server on 0.0.0.0:8080")

    print(f"[TEST] Connecting to {HOST}:{PORT} as {USER}...")
    target = RDPTarget(ip=HOST, port=PORT, domain="", autologon=True,
                       autologon_confirm=True, timeout=30)
    cred = UniCredential(secret=PASS, username=USER, domain="",
                        stype=asyauthSecret.PASSWORD, protocol=asyauthProtocol.NTLM,
                        subprotocol=SubProtocolNative())
    ios = RDPIOSettings()
    ios.clipboard_use_pyperclip = False
    ios.clipboard_store_data = "/tmp/clip_store.txt"
    ios.supported_protocols = SUPP_PROTOCOLS.HYBRID_EX
    factory = RDPConnectionFactory(iosettings=ios, target=target, credential=cred)
    conn = factory.get_connection(iosettings=ios)
    conn.autologon_timeout = 90

    result, err = await conn.connect()
    if err:
        print(f"❌ Connect failed: {err}")
        return 1
    print(f"✅ Connected")

    # Start consumer
    consumer_task = asyncio.create_task(_consume_ext_out(conn))

    # Wait for logon + desktop
    await asyncio.sleep(15)

    # ── Test 1: echo via PowerShell callback ──
    print("\n[TEST 1] echo via PowerShell callback...")
    safe_cmd = "echo CALLBACK_TEST_1"
    ps_script = (
        f"$out = & {{ {safe_cmd} }} 2>&1 | Out-String; "
        f"$b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($out)); "
        f"try {{ Invoke-RestMethod -Uri '{callback_url}' -Method Post "
        f"-Body $b64 -ContentType 'text/plain' -TimeoutSec 30 }} catch {{}}"
    )
    full_cmd = f"powershell -NoProfile -Command \"{ps_script}\""
    print(f"  Typing: {full_cmd[:100]}...")

    for ch in full_cmd:
        await conn.send_key_char(ch, True)
        await asyncio.sleep(0.03)
        await conn.send_key_char(ch, False)
        await asyncio.sleep(0.03)
    await conn.send_key_scancode(0x1C, True, False)
    await asyncio.sleep(0.05)
    await conn.send_key_scancode(0x1C, False, False)

    # Wait for callback
    for i in range(30):
        await asyncio.sleep(1)
        if received:
            break
        print(f"  Waiting for callback... ({i+1}s)")

    if received:
        raw = received.pop(0)
        decoded = base64.b64decode(raw).decode("utf-8", errors="replace").strip()
        print(f"  Result: {decoded!r}")
        print(f"  {'PASS' if 'CALLBACK_TEST_1' in decoded else 'FAIL'}")
        ok1 = "CALLBACK_TEST_1" in decoded
    else:
        print("  No callback received — FAIL")
        ok1 = False

    # ── Test 2: python --version ──
    print("\n[TEST 2] python --version via callback...")
    safe_cmd = "python --version 2>&1"
    ps_script = (
        f"$out = & {{ {safe_cmd} }} 2>&1 | Out-String; "
        f"$b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($out)); "
        f"try {{ Invoke-RestMethod -Uri '{callback_url}' -Method Post "
        f"-Body $b64 -ContentType 'text/plain' -TimeoutSec 30 }} catch {{}}"
    )
    full_cmd = f"powershell -NoProfile -Command \"{ps_script}\""

    for ch in full_cmd:
        await conn.send_key_char(ch, True)
        await asyncio.sleep(0.03)
        await conn.send_key_char(ch, False)
        await asyncio.sleep(0.03)
    await conn.send_key_scancode(0x1C, True, False)
    await asyncio.sleep(0.05)
    await conn.send_key_scancode(0x1C, False, False)

    for i in range(30):
        await asyncio.sleep(1)
        if received:
            break
        print(f"  Waiting for callback... ({i+1}s)")

    if received:
        raw = received.pop(0)
        decoded = base64.b64decode(raw).decode("utf-8", errors="replace").strip()
        print(f"  Result: {decoded!r}")
        print(f"  {'PASS' if 'Python' in decoded else 'FAIL'}")
        ok2 = "Python" in decoded
    else:
        print("  No callback received — FAIL")
        ok2 = False

    # ── Test 3: dir ──
    print("\n[TEST 3] dir C:\\ via callback...")
    safe_cmd = "dir C:\\ 2>&1"
    ps_script = (
        f"$out = & {{ {safe_cmd} }} 2>&1 | Out-String; "
        f"$b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($out)); "
        f"try {{ Invoke-RestMethod -Uri '{callback_url}' -Method Post "
        f"-Body $b64 -ContentType 'text/plain' -TimeoutSec 30 }} catch {{}}"
    )
    full_cmd = f"powershell -NoProfile -Command \"{ps_script}\""

    for ch in full_cmd:
        await conn.send_key_char(ch, True)
        await asyncio.sleep(0.03)
        await conn.send_key_char(ch, False)
        await asyncio.sleep(0.03)
    await conn.send_key_scancode(0x1C, True, False)
    await asyncio.sleep(0.05)
    await conn.send_key_scancode(0x1C, False, False)

    for i in range(30):
        await asyncio.sleep(1)
        if received:
            break
        print(f"  Waiting for callback... ({i+1}s)")

    if received:
        raw = received.pop(0)
        decoded = base64.b64decode(raw).decode("utf-8", errors="replace").strip()
        print(f"  Result: {decoded[:200]}...")
        print(f"  {'PASS' if len(decoded) > 10 else 'FAIL'}")
        ok3 = len(decoded) > 10
    else:
        print("  No callback received — FAIL")
        ok3 = False

    # ── Summary ──
    print(f"\n{'='*50}")
    print("SUMMARY:")
    print(f"  echo test: {'PASS' if ok1 else 'FAIL'}")
    print(f"  python: {'PASS' if ok2 else 'FAIL'}")
    print(f"  dir: {'PASS' if ok3 else 'FAIL'}")
    all_pass = ok1 and ok2 and ok3
    print(f"  OVERALL: {'ALL PASS' if all_pass else 'SOME FAIL'}")
    print(f"{'='*50}")

    consumer_task.cancel()
    await conn.terminate()
    return 0 if all_pass else 1


async def _consume_ext_out(conn):
    try:
        while True:
            frame = await conn.ext_out_queue.get()
            if frame is None:
                break
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"Consumer stopped: {e}")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
