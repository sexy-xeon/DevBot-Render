# -*- coding: utf-8 -*-
"""
Sandbox end-to-end test: connect to real RDP, download helper script, run commands.
Callback goes to Render's public URL so the RDP machine can reach it back.
"""

import asyncio
import logging
import sys
import time

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("test")

# Use Render's public callback URL — reachable from the RDP machine
CALLBACK_URL = "https://devbot-nzyz.onrender.com/cmd"

TARGET_IP = "103.127.30.214"
TARGET_PORT = 3330
TARGET_USER = "sahibabad"
TARGET_PASS = "pass@123"


async def main():
    print("=" * 60)
    print(f"Testing RDP connect to {TARGET_IP}:{TARGET_PORT}")
    print(f"Callback URL: {CALLBACK_URL}")
    print("=" * 60)

    # Import RDP session
    sys.path.insert(0, "/home/user/render-deploy")
    from rdp_session import RDPSession

    session = RDPSession(
        callback_url=CALLBACK_URL,
        auto_reconnect=False,
    )

    print("\n[1] Connecting to RDP...")
    session.connect(TARGET_IP, TARGET_PORT, TARGET_USER, TARGET_PASS)
    if not session.is_ready:
        print("❌ CONNECT FAILED — session not ready")
        return
    print("✅ RDP Connected!")
    print(f"   Ready: {session.is_ready}")

    print("\n[2] Test: echo PING_OK")
    t0 = time.time()
    out = session.run_command("echo PING_OK", timeout=45)
    dt = (time.time() - t0) * 1000
    print(f"   Output: {repr(out)}")
    print(f"   Time: {dt:.0f}ms")
    if "PING_OK" in out:
        print("✅ TEST 1 PASSED")
    else:
        print("❌ TEST 1 FAILED")

    # Test 2: python --version
    print("\n[5] Test: python --version")
    t0 = time.time()
    out = session.run_command("python --version", timeout=45)
    dt = (time.time() - t0) * 1000
    print(f"   Output: {repr(out)}")
    print(f"   Time: {dt:.0f}ms")
    if out and "Python" in out:
        print("✅ TEST 2 PASSED")
    else:
        print("⚠️  TEST 2 — Python not found (expected if not installed)")

    # Test 3: dir C:\
    print("\n[6] Test: dir C:\\")
    t0 = time.time()
    out = session.run_command("dir C:\\", timeout=45)
    dt = (time.time() - t0) * 1000
    print(f"   Output (first 200 chars): {repr(out[:200])}")
    print(f"   Time: {dt:.0f}ms")
    if out and len(out) > 10:
        print("✅ TEST 3 PASSED")
    else:
        print("❌ TEST 3 FAILED")

    # Test 4: hostname
    print("\n[7] Test: hostname")
    t0 = time.time()
    out = session.run_command("hostname", timeout=45)
    dt = (time.time() - t0) * 1000
    print(f"   Output: {repr(out)}")
    print(f"   Time: {dt:.0f}ms")
    if out and len(out) > 1:
        print("✅ TEST 4 PASSED")
    else:
        print("❌ TEST 4 FAILED")

    # Test 5: second echo (callback chain durability)
    print("\n[8] Test: echo SECOND_OK (callback durability)")
    t0 = time.time()
    out = session.run_command("echo SECOND_OK", timeout=45)
    dt = (time.time() - t0) * 1000
    print(f"   Output: {repr(out)}")
    print(f"   Time: {dt:.0f}ms")
    if "SECOND_OK" in out:
        print("✅ TEST 5 PASSED")
    else:
        print("❌ TEST 5 FAILED")

    print("\n" + "=" * 60)
    print("ALL TESTS COMPLETE")
    print("=" * 60)

    session.disconnect()
    print("Disconnected.")


if __name__ == "__main__":
    asyncio.run(main())
