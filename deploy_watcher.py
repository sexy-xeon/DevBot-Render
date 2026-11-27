#!/usr/bin/env python3
"""Watch Render API rate limit and auto-deploy when it resets."""

import requests
import json
import time
import sys

TOKEN = "rnd_0TU1JacxmF7K7XRc6gjBYt6KZI9I"
OWNER_ID = "tea-dc4qm90u01pc73f1sr6g"

PAYLOAD = {
    "type": "web_service",
    "ownerID": OWNER_ID,
    "name": "DevBot-RDP",
    "repo": "https://github.com/sexy-xeon/DevBot-Render",
    "branch": "main",
    "autoDeploy": True,
    "serviceDetails": {
        "runtime": "python",
        "buildCommand": "pip install -r requirements.txt",
        "startCommand": "python bot.py",
        "healthCheckPath": "/",
        "envSpecificDetails": {
            "envVars": [
                {"key": "BOT_TOKEN", "value": "8848834143:AAFhcpD06Z7H2o8n1zRbXH_iY_KjgQV9tVY"},
                {"key": "OWNER_ID", "value": "5206554804"},
                {"key": "USERBOT_SESSION", "value": "9220893055:AAHtY-a3g6IzB9RlLS9X1ckBqJ6Pkx2F7kQ"},
                {"key": "USERBOT_API_ID", "value": "2040"},
                {"key": "USERBOT_API_HASH", "value": "b18441a1ff607e10a989891a5462e627"},
                {"key": "RDP_HOST", "value": "103.127.30.214"},
                {"key": "RDP_PORT", "value": "3330"},
                {"key": "RDP_USERNAME", "value": "sahibabad"},
                {"key": "RDP_PASSWORD", "value": "pass@123"}
            ]
        }
    }
}

def check_and_deploy():
    """Check rate limit, deploy if available."""
    # Check if service already exists
    resp = requests.get(
        "https://api.render.com/v1/services",
        headers={"Authorization": f"Bearer {TOKEN}"},
        timeout=15
    )
    if resp.status_code == 200:
        services = resp.json()
        for s in services:
            if s.get("name") == "DevBot-RDP":
                print(f"[{time.strftime('%H:%M:%S')}] Service 'DevBot-RDP' already exists!")
                print(f"  URL: {s.get('url', 'N/A')}")
                print(f"  Status: {s.get('status', 'N/A')}")
                return True

    # Try to create
    resp = requests.post(
        "https://api.render.com/v1/services",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json"
        },
        json=PAYLOAD,
        timeout=30
    )

    if resp.status_code == 201:
        result = resp.json()
        print(f"[{time.strftime('%H:%M:%S')}] ✅ SERVICE CREATED!")
        print(f"  Name: {result.get('name')}")
        print(f"  ID: {result.get('id')}")
        print(f"  URL: {result.get('url', 'deploying...')}")
        print(f"  Status: {result.get('status', 'deploying...')}")
        return True
    elif resp.status_code == 429:
        reset_time = int(resp.headers.get('ratelimit-reset', '0'))
        print(f"[{time.strftime('%H:%M:%S')}] ⏳ Rate limited — reset in {reset_time}s ({reset_time//60} min)")
        return False
    else:
        print(f"[{time.strftime('%H:%M:%S')}] Error: {resp.status_code} - {resp.text[:200]}")
        return False


def main():
    print(f"[{time.strftime('%H:%M:%S')}] Deploy watcher started — waiting for Render rate limit...")

    while True:
        deployed = check_and_deploy()
        if deployed:
            print("\n🎉 Deploy complete! Service is live.")
            # Wait a bit then check status
            time.sleep(10)
            resp = requests.get(
                "https://api.render.com/v1/services",
                headers={"Authorization": f"Bearer {TOKEN}"},
                timeout=15
            )
            if resp.status_code == 200:
                for s in resp.json():
                    if s.get("name") == "DevBot-RDP":
                        print(f"\n📊 Final Status:")
                        print(f"  URL: {s.get('url')}")
                        print(f"  Status: {s.get('status')}")
                        print(f"  Auto-deploy: {s.get('autoDeploy')}")
            sys.exit(0)
        else:
            # Wait for the reset time
            resp = requests.post(
                "https://api.render.com/v1/services",
                headers={
                    "Authorization": f"Bearer {TOKEN}",
                    "Content-Type": "application/json"
                },
                json={"type": "web_service", "ownerID": OWNER_ID, "name": "x"},
                timeout=10
            )
            reset_time = int(resp.headers.get('ratelimit-reset', '120'))
            wait = min(reset_time + 2, 300)  # Check every 5 min max
            print(f"  Waiting {wait}s before retry...")
            time.sleep(wait)


if __name__ == "__main__":
    main()
