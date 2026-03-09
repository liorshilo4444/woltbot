import asyncio
import os
from datetime import datetime
from pathlib import Path

import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

BOT_TOKEN = os.environ["BOT_TOKEN"]
WOLT_URL = (
    "https://consumer-api.wolt.com/order-xp/web/v1/venue/slug/gdb/dynamic/"
    "?lat=32.07381&lon=34.781944&selected_delivery_method=homedelivery"
)
USERS_FILE = Path("users.txt")
POLL_INTERVAL = 60  # seconds

# In-memory user set
users: set[int] = set()


def load_users() -> None:
    if USERS_FILE.exists():
        for line in USERS_FILE.read_text().splitlines():
            line = line.strip()
            if line:
                users.add(int(line))


def save_users() -> None:
    USERS_FILE.write_text("\n".join(str(uid) for uid in users) + "\n" if users else "")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if chat_id not in users:
        users.add(chat_id)
        save_users()
    await update.message.reply_text(
        "You're registered! You'll be notified when GDB's Wolt status changes."
    )


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if chat_id in users:
        users.discard(chat_id)
        save_users()
    await update.message.reply_text("You've been unregistered. Send /start to re-register.")


async def poll_wolt(app: Application) -> None:
    last_status = None
    async with httpx.AsyncClient(timeout=10) as client:
        while True:
            try:
                resp = await client.get(WOLT_URL)
                resp.raise_for_status()
                data = resp.json()
                online: bool = data["venue"]["online"]

                if last_status is not None and online != last_status:
                    if online:
                        msg = "GDB is now ONLINE on Wolt! You can order now."
                    else:
                        msg = "GDB is now OFFLINE on Wolt. Orders are not available."
                    for chat_id in list(users):
                        try:
                            await app.bot.send_message(chat_id=chat_id, text=msg)
                        except Exception as e:
                            print(f"Failed to send to {chat_id}: {e}")

                status_str = "ONLINE" if online else "OFFLINE"
                print(f"[{datetime.now().strftime('%H:%M:%S')}] GDB status: {status_str}")
                last_status = online
            except Exception as e:
                print(f"Poll error: {e}")

            await asyncio.sleep(POLL_INTERVAL)


async def post_init(app: Application) -> None:
    asyncio.create_task(poll_wolt(app))


def main() -> None:
    load_users()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stop", stop))
    print("Bot started. Polling Wolt every 60s...")
    app.run_polling()


if __name__ == "__main__":
    main()
