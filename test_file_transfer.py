#!/usr/bin/env python3
"""Test file-based command output capture (clipboard file transfer)."""
import asyncio
import logging
import sys
import time
from pathlib import Path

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
REMOTE_FILE = "C:\\devbot_out.txt"
LOCAL_FILE = "/tmp/devbot_out.txt"


async def main():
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
    print(f"✅ Connected in {time.time():.1f}s")

    # Start consumer
    consumer_task = asyncio.create_task(_consume_ext_out(conn))

    # Wait for logon + desktop
    await asyncio.sleep(15)

    # Type a command with output to file
    print("\n[TEST] Typing: echo FILE_BASED_TEST > C:\\devbot_out.txt")
    cmd = f"echo FILE_BASED_TEST > {REMOTE_FILE}"
    for ch in cmd:
        await conn.send_key_char(ch, True)
        await asyncio.sleep(0.05)
        await conn.send_key_char(ch, False)
        await asyncio.sleep(0.05)
    # Enter
    await conn.send_key_scancode(0x1C, True, False)
    await asyncio.sleep(0.05)
    await conn.send_key_scancode(0x1C, False, False)
    await asyncio.sleep(3)

    # Check if file exists on remote
    print("\n[TEST] Checking if remote file exists...")
    # Type: if exist C:\devbot_out.txt echo EXISTS | clip
    check_cmd = f"if exist {REMOTE_FILE} echo EXISTS | clip"
    for ch in check_cmd:
        await conn.send_key_char(ch, True)
        await asyncio.sleep(0.05)
        await conn.send_key_char(ch, False)
        await asyncio.sleep(0.05)
    await conn.send_key_scancode(0x1C, True, False)
    await asyncio.sleep(0.05)
    await conn.send_key_scancode(0x1C, False, False)
    await asyncio.sleep(4)
    clip = await conn.get_current_clipboard_text()
    print(f"  Clipboard: {clip!r}")

    # Try file download via clipboard
    print("\n[TEST] Downloading file via clipboard file transfer...")
    try:
        await conn.set_current_clipboard_files([Path(REMOTE_FILE)])
        await asyncio.sleep(2)
        files = conn.get_remote_file_list()
        print(f"  Remote file list: {files}")
        if files:
            await conn.download_file(files[0], LOCAL_FILE)
            with open(LOCAL_FILE, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            print(f"  Downloaded content: {content!r}")
            ok = "FILE_BASED_TEST" in content
            print(f"  {'PASS' if ok else 'FAIL'}")
        else:
            print("  No files in remote file list")
    except Exception as e:
        print(f"  Download failed: {e}")

    # Cleanup
    print("\n[TEST] Cleaning up remote file...")
    cleanup_cmd = f"del /f {REMOTE_FILE}"
    for ch in cleanup_cmd:
        await conn.send_key_char(ch, True)
        await asyncio.sleep(0.05)
        await conn.send_key_char(ch, False)
        await asyncio.sleep(0.05)
    await conn.send_key_scancode(0x1C, True, False)
    await asyncio.sleep(0.05)
    await conn.send_key_scancode(0x1C, False, False)
    await asyncio.sleep(2)

    consumer_task.cancel()
    await conn.terminate()
    return 0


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
