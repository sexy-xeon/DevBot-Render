#!/usr/bin/env python3
"""Minimal bot test — no RDP imports, just Telegram polling + health."""
import os
import logging
import threading
import time
from http.server import HTTPServer, BaseHTTPRequestHandler

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger("testbot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "8848834143:AAFhcpD06Z7H2o8n1zRbXH_iY_KjgQV9tVY")
OWNER_ID = int(os.getenv("OWNER_ID", "5206554804"))

log.info("BOT_TOKEN length: %d", len(BOT_TOKEN) if BOT_TOKEN else 0)
log.info("OWNER_ID: %s", OWNER_ID)

class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"OK")
    def log_message(self, *a, **kw):
        pass

port = int(os.getenv("PORT", "8080"))
server = HTTPServer(("0.0.0.0", port), _HealthHandler)
threading.Thread(target=server.serve_forever, daemon=True).start()
log.info("Health server on %d", port)

try:
    from telegram.ext import Application, CommandHandler
    from telegram import Update

    app = Application.builder().token(BOT_TOKEN).build()

    async def ping(update: Update, context):
        await update.message.reply_text("✅ Pong — bot alive!")

    app.add_handler(CommandHandler("ping", ping))
    log.info("Bot app built, starting polling...")
    app.run_polling()
except Exception as e:
    log.error("FATAL: %s", e, exc_info=True)
    while True:
        time.sleep(30)
        log.error("Bot crashed, health server alive")
