# -*- coding: utf-8 -*-
"""Test if RDP machine can reach Render, and test clipboard for first command."""

import asyncio
import logging
import sys
import time

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

TARGET_IP = "103.127.30.214"
TARGET_PORT = 3330
TARGET_USER = "sahibabad"
TARGET_PASS = "pass@123"


async def main():
    print("=" * 60)
    print(f"RDP: {TARGET_IP}:{TARGET_PORT}")
    print("=" * 60)

    sys.path.insert(0, "/home/user/render-deploy")
    from rdp_session import RDPSession

    session = RDPSession(callback_url="https://devbot-nzyz.onrender.com/cmd", auto_reconnect=False)

    print("\n[1] Connecting...")
    session.connect(TARGET_IP, TARGET_PORT, TARGET_USER, TARGET_PASS)
    print("✅ Connected!")

    # Test 1: Can RDP machine reach Render? Type curl and read clipboard
    print("\n[2] Testing RDP machine -> Render reachability")
    cmd = "curl.exe -s -o NUL -w \"%{http_code}\" https://devbot-nzyz.onrender.com/ | clip"
    print(f"    Typing: {cmd}")
    conn = session._conn

    # Read clipboard before
    before = (await conn.get_current_clipboard_text()).strip()
    print(f"    Clipboard before: {repr(before[:50])}")

    await session._type_async(cmd, enter=True, char_delay=0.1)
    await asyncio.sleep(5)
    result = (await conn.get_current_clipboard_text()).strip()
    print(f"    Clipboard after: {repr(result[:100])}")
    if result and result != before:
        print(f"    ✅ RDP machine CAN reach Render! HTTP code: {result}")
    else:
        print("    ❌ Clipboard empty — RDP machine may not reach Render, or clipboard chain dead")

    # Test 2: Simple echo via clipboard (first command after connect should work)
    print("\n[3] Testing echo via clipboard")
    cmd2 = "echo HELLO_FROM_RDP | clip"
    print(f"    Typing: {cmd2}")
    before2 = (await conn.get_current_clipboard_text()).strip()

    await session._type_async(cmd2, enter=True, char_delay=0.1)
    await asyncio.sleep(4)
    result2 = (await conn.get_current_clipboard_text()).strip()
    print(f"    Clipboard: {repr(result2[:100])}")
    if "HELLO_FROM_RDP" in result2:
        print("    ✅ Clipboard works for first command!")
    else:
        print("    ❌ Clipboard not working")

    # Test 3: Try curl to Render again (second clipboard use — may fail)
    print("\n[4] Testing curl again (second clipboard use)")
    cmd3 = "curl.exe -s https://devbot-nzyz.onrender.com/ | clip"
    await session._type_async(cmd3, enter=True, char_delay=0.1)
    await asyncio.sleep(5)
    result3 = (await conn.get_current_clipboard_text()).strip()
    print(f"    Clipboard: {repr(result3[:200])}")
    if result3 and "STATUS" in result3:
        print("    ✅ Second clipboard use works!")
    else:
        print("    ❌ Second clipboard use failed (chain dead as expected)")

    # Test 4: Try ping command via clipboard
    print("\n[5] Testing ping via clipboard")
    cmd4 = "ping -n 1 8.8.8.8 | clip"
    before4 = (await conn.get_current_clipboard_text()).strip()
    await session._type_async(cmd4, enter=True, char_delay=0.1)
    await asyncio.sleep(6)
    result4 = (await conn.get_current_clipboard_text()).strip()
    print(f"    Clipboard: {repr(result4[:200])}")
    if "8.8.8.8" in result4:
        print("    ✅ Ping via clipboard works!")
    else:
        print("    ❌ Ping via clipboard failed")

    print("\n" + "=" * 60)
    session.disconnect()
    print("Done.")


if __name__ == "__main__":
    asyncio.run(main())
