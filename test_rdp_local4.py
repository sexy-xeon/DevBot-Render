#!/usr/bin/env python3
"""Local sandbox test: RDP connect → run command → clipboard → file upload."""
import asyncio
import base64
import os
import sys
import time

sys.path.insert(0, "/home/user/render-deploy")

from patch_aardwolf import patch as _patch_aardwolf
_patch_aardwolf()

from rdp_session import RDPSession

HOST = "103.127.30.214"
PORT = 3330
USER = "sahibabad"
PASS = "pass@123"


def main():
    print(f"[TEST] Connecting to {HOST}:{PORT} as {USER}...")
    rdp = RDPSession(auto_reconnect=True)

    t0 = time.time()
    rdp.connect(host=HOST, port=PORT, username=USER, password=PASS,
                timeout=120)
    print(f"[TEST] Connected in {time.time()-t0:.1f}s — is_ready={rdp.is_ready}")

    # ── Test 1: basic echo via clipboard ──
    print("\n[TEST 1] echo via clipboard...")
    r = rdp.run_command("echo HELLO_FROM_TEST", timeout=120)
    print(f"[TEST 1] Result: {r!r}")
    ok1 = "HELLO_FROM_TEST" in r
    print(f"[TEST 1] {'PASS' if ok1 else 'FAIL'}")

    # ── Test 2: python availability ──
    print("\n[TEST 2] python --version...")
    r = rdp.run_command("python --version 2>&1", timeout=120)
    print(f"[TEST 2] Result: {r!r}")
    ok2 = "Python" in r
    print(f"[TEST 2] {'PASS' if ok2 else 'FAIL'}")

    # ── Test 3: pip availability ──
    print("\n[TEST 3] pip --version...")
    r = rdp.run_command("pip --version 2>&1", timeout=120)
    print(f"[TEST 3] Result: {r!r}")
    ok3 = "pip" in r.lower()
    print(f"[TEST 3] {'PASS' if ok3 else 'FAIL'}")

    # ── Test 4: file upload via clipboard chunking ──
    print("\n[TEST 4] file upload via clipboard chunking...")
    test_content = "Line 1: test file content\nLine 2: unicode test ✨\nLine 3: end\n"
    b64 = base64.b64encode(test_content.encode("utf-8")).decode("ascii")
    chunks = [b64[i:i+4096] for i in range(0, len(b64), 4096)]
    print(f"[TEST 4] content={len(test_content)} bytes, b64={len(b64)} chars, {len(chunks)} chunks")

    # Create remote dir
    rdp.run_command("if not exist C:\\test_upload mkdir C:\\test_upload", timeout=15)

    for i, chunk in enumerate(chunks):
        # Push chunk to clipboard
        rdp._run_coro(rdp._conn.set_current_clipboard_text(chunk), timeout=120)
        await_time = time.time()
        # Write clipboard to file on remote
        cmd = (f"powershell -NoProfile -Command \"[IO.File]::WriteAllText('C:\\test_upload\\chunk_{i}.txt', "
               f"(Get-Clipboard))\"")
        rdp.run_command(cmd, timeout=120)
        print(f"[TEST 4] chunk {i}/{len(chunks)} written ({time.time()-await_time:.1f}s)")

    # Combine + decode
    decode_cmd = (
        "powershell -NoProfile -Command \"$c = (Get-Content 'C:\\test_upload\\chunk_*.txt' "
        "| ForEach-Object { Get-Content $_ -Raw }) -join ''; "
        "[IO.File]::WriteAllText('C:\\test_upload\\decoded.b64', $c); "
        "[IO.File]::WriteAllText('C:\\test_upload\\out.txt', "
        "[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($c)))\""
    )
    rdp.run_command(decode_cmd, timeout=60)

    # Verify
    r = rdp.run_command("type C:\\test_upload\\out.txt", timeout=120)
    print(f"[TEST 4] Remote file content: {r!r}")
    ok4 = r.strip() == test_content.strip()
    print(f"[TEST 4] {'PASS' if ok4 else 'FAIL'}")

    # Cleanup
    rdp.run_command("del /f /q C:\\test_upload\\chunk_*.txt C:\\test_upload\\decoded.b64 C:\\test_upload\\out.txt", timeout=15)
    rdp.run_command("rmdir /s /q C:\\test_upload", timeout=15)

    # ── Summary ──
    results = {"echo": ok1, "python": ok2, "pip": ok3, "upload": ok4}
    print(f"\n{'='*50}")
    print("SUMMARY:")
    for k, v in results.items():
        print(f"  {k}: {'PASS' if v else 'FAIL'}")
    all_pass = all(results.values())
    print(f"  OVERALL: {'ALL PASS — safe to push' if all_pass else 'SOME FAIL — fix before push'}")
    print(f"{'='*50}")

    rdp.disconnect()
    return 0 if all_pass else 1


if __name__ == "__main__":
    sys.exit(main())
