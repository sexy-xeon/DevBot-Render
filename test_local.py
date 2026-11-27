#!/usr/bin/env python3
"""Local test script — runs bot in main thread, tests flow."""
import os
import sys
import time
import requests

os.environ['BOT_TOKEN'] = '8848834143:AAFhcpD06Z7H2o8n1zRbXH_iY_KjgQV9tVY'
os.environ['OWNER_ID'] = '5206554804'
os.environ['PORT'] = '8099'

# Import bot module
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot

# Start health server
bot.start_health_server(8099)
print('✅ Health server started on 8099')

# Build bot app
from telegram.ext import Application, CommandHandler, MessageHandler, filters
from telegram import Update

app = Application.builder().token(bot.BOT_TOKEN).build()
app.add_handler(CommandHandler('connect', bot.connect_handler))
app.add_handler(CommandHandler('cancel', bot.cancel_handler))
app.add_handler(CommandHandler('disconnect', bot.disconnect_handler))
app.add_handler(CommandHandler('install', bot.install_handler))
app.add_handler(CommandHandler('screen', bot.screen_handler))
app.add_handler(CommandHandler('cmd', bot.cmd_handler))
app.add_handler(CommandHandler('ping', bot.ping_handler))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.ip_port_message_handler))

async def err_handler(update: Update, context, e: Exception):
    print(f'❌ Bot error: {e}')
app.add_error_handler(err_handler)

print('✅ Bot app built')

# Test health endpoint
resp = requests.get('http://127.0.0.1:8099/', timeout=10)
print(f'✅ Health: {resp.status_code} - {resp.text}')

# Test Telegram getMe
resp2 = requests.get(f'https://api.telegram.org/bot{bot.BOT_TOKEN}/getMe', timeout=10)
data = resp2.json()
if data.get('ok'):
    print(f'✅ Telegram getMe: {data["result"]["first_name"]} (@{data["result"]["username"]})')
else:
    print(f'❌ getMe failed: {data}')
    sys.exit(1)

# Start polling in main thread
print('\n🟢 Starting polling...')
app.run_polling()
