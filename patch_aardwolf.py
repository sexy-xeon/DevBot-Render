#!/usr/bin/env python3
"""Patch aardwolf to set AlternateShell='cmd.exe' at import time.

Render (and other cloud environments) need this so the RDP session
starts directly in a command shell without waiting for desktop interaction.
"""
import os
import sys

def patch():
    """Patch the aardwolf connection module in-memory."""
    try:
        import aardwolf.connection as conn_mod
        src = conn_mod.__file__
        # Read the source file
        with open(src, 'r') as f:
            content = f.read()
        # If already patched, skip
        if "AlternateShell = 'cmd.exe'" in content:
            print("[patch] aardwolf already patched")
            return
        # Patch
        old = "info.AlternateShell = '' "
        new = "info.AlternateShell = 'cmd.exe' "
        if old in content:
            content = content.replace(old, new)
            with open(src, 'w') as f:
                f.write(content)
            print("[patch] aardwolf AlternateShell patched to 'cmd.exe'")
            # Clear pycache
            pycache_dir = os.path.join(os.path.dirname(src), '__pycache__')
            if os.path.exists(pycache_dir):
                for fname in os.listdir(pycache_dir):
                    if 'connection' in fname:
                        os.remove(os.path.join(pycache_dir, fname))
                        print(f"[patch] cleared {fname}")
        else:
            print("[patch] AlternateShell line not found — already set?")
    except Exception as e:
        print(f"[patch] Error: {e}")

if __name__ == "__main__":
    patch()
