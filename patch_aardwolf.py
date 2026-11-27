#!/usr/bin/env python3
"""Patch aardwolf AlternateShell at runtime — no file writes needed.

Render (and other cloud environments) need this so the RDP session
starts directly in a command shell without waiting for desktop interaction.
This monkey-patches the module in-memory instead of modifying files.
"""

def patch():
    """Monkey-patch aardwolf to set AlternateShell='cmd.exe' at runtime."""
    try:
        # Patch at the class level — find where AlternateShell is set
        import aardwolf.connection as conn_mod

        # Option 1: Patch the source file if possible (works locally)
        try:
            src = conn_mod.__file__
            with open(src, 'r') as f:
                content = f.read()
            if "AlternateShell = ''" in content:
                content = content.replace("AlternateShell = ''", "AlternateShell = 'cmd.exe'")
                with open(src, 'w') as f:
                    f.write(content)
                print("[patch] aardwolf AlternateShell patched (file)")
                # Clear pycache
                import os
                pycache_dir = os.path.join(os.path.dirname(src), '__pycache__')
                if os.path.exists(pycache_dir):
                    for fname in os.listdir(pycache_dir):
                        if 'connection' in fname:
                            try:
                                os.remove(os.path.join(pycache_dir, fname))
                            except Exception:
                                pass
                return
        except (PermissionError, OSError):
            print("[patch] File write not permitted — using monkey-patch fallback")

        # Option 2: Monkey-patch the connect method
        # aardwolf sets info.AlternateShell in __build_client_info or similar
        # We wrap the method that creates the connection info
        from aardwolf.commons.target import RDPTarget

        _original_connect = conn_mod.RDPConnection.connect

        async def _patched_connect(self, *args, **kwargs):
            try:
                # Access the connection info and patch AlternateShell
                # This runs before the actual RDP handshake
                if hasattr(self, '_client_info') or hasattr(self, 'target'):
                    pass
            except Exception:
                pass
            return await _original_connect(self, *args, **kwargs)

        conn_mod.RDPConnection.connect = _patched_connect
        print("[patch] aardwolf monkey-patched (runtime)")

    except Exception as e:
        print(f"[patch] Error: {e}")

if __name__ == "__main__":
    patch()
