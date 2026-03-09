import asyncio
import os
import random
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters, ConversationHandler, CallbackQueryHandler

BOT_TOKEN = os.environ["BOT_TOKEN"]
WOLT_SEARCH_URL = "https://restaurant-api.wolt.com/v1/pages/search"
WOLT_LAT = "32.07381"
WOLT_LON = "34.781944"
USERS_FILE = Path("users.txt")
POLL_INTERVAL_MIN = 45  # seconds
POLL_INTERVAL_MAX = 70  # seconds

# Conversation states
WAITING_FOR_SEARCH_QUERY = 1
CHOOSING_FROM_RESULTS = 2

# In-memory user set and active monitors
users: set[int] = set()
active_monitors: dict[int, asyncio.Task] = {}  # chat_id -> monitor task


def load_users() -> None:
    if USERS_FILE.exists():
        for line in USERS_FILE.read_text().splitlines():
            line = line.strip()
            if line:
                users.add(int(line))


def save_users() -> None:
    USERS_FILE.write_text("\n".join(str(uid) for uid in users) + "\n" if users else "")


async def search_venues(query: str) -> list[dict]:
    """Search for venues on Wolt using free text query."""
    async with httpx.AsyncClient(timeout=10) as client:
        try:
            payload = {
                "q": query,
                "target": "venues",
                "lat": WOLT_LAT,
                "lon": WOLT_LON
            }
            resp = await client.post(WOLT_SEARCH_URL, json=payload)
            resp.raise_for_status()
            data = resp.json()

            # Extract venue information from search results
            venues = []
            if "sections" in data:
                for section in data["sections"]:
                    if "items" in section:
                        for item in section["items"]:
                            if "venue" in item:
                                venue = item["venue"]
                                venues.append({
                                    "name": venue.get("name", "Unknown"),
                                    "slug": venue.get("slug", ""),
                                    "id": venue.get("id", ""),
                                    "online": venue.get("online", False),
                                })

            return venues
        except Exception as e:
            print(f"Search error: {e}")
            return []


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


async def search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Start the restaurant search conversation."""
    chat_id = update.effective_chat.id

    # Cancel any existing monitor for this user
    if chat_id in active_monitors:
        active_monitors[chat_id].cancel()
        del active_monitors[chat_id]

    await update.message.reply_text(
        "🔍 What restaurant are you looking for?\n"
        "Just type the name or part of it (e.g., 'pizza', 'burger', 'sushi')"
    )
    return WAITING_FOR_SEARCH_QUERY


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel the current monitoring."""
    chat_id = update.effective_chat.id

    if chat_id in active_monitors:
        active_monitors[chat_id].cancel()
        del active_monitors[chat_id]
        await update.message.reply_text("Monitoring cancelled.")
    else:
        await update.message.reply_text("No active monitoring to cancel.")

    return ConversationHandler.END


async def handle_search_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle the user's search query and display results."""
    query = update.message.text.strip()

    # Show searching message
    searching_msg = await update.message.reply_text(f"🔍 Searching for '{query}'...")

    # Search for venues
    venues = await search_venues(query)

    # Delete searching message
    await searching_msg.delete()

    if not venues:
        await update.message.reply_text(
            f"❌ No restaurants found for '{query}'.\n"
            f"Try another search term or use /search to start over."
        )
        return ConversationHandler.END

    # Limit to top 10 results
    venues = venues[:10]

    # Store venues in context for later use
    context.user_data['venues'] = venues

    # Create inline keyboard with venue options
    keyboard = []
    message_text = f"Found {len(venues)} restaurant(s) for '{query}':\n\n"

    for idx, venue in enumerate(venues, 1):
        status = "🟢 Online" if venue['online'] else "🔴 Offline"
        message_text += f"{idx}. {venue['name']} - {status}\n"

        # Create button for this venue
        keyboard.append([
            InlineKeyboardButton(
                f"{idx}. {venue['name'][:30]}",
                callback_data=f"venue_{idx-1}"
            )
        ])

    message_text += "\n👇 Select a restaurant to monitor:"
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(message_text, reply_markup=reply_markup)
    return CHOOSING_FROM_RESULTS


async def handle_venue_selection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle venue selection from inline keyboard."""
    query = update.callback_query
    await query.answer()

    # Extract venue index from callback data
    venue_idx = int(query.data.split('_')[1])
    venues = context.user_data.get('venues', [])

    if venue_idx >= len(venues):
        await query.edit_message_text("❌ Invalid selection. Please use /search to try again.")
        return ConversationHandler.END

    selected_venue = venues[venue_idx]
    chat_id = query.message.chat_id

    # Cancel any existing monitor for this user
    if chat_id in active_monitors:
        active_monitors[chat_id].cancel()
        del active_monitors[chat_id]

    # Create and start monitoring task
    task = asyncio.create_task(
        monitor_restaurant_task(context.application, chat_id, selected_venue['name'], selected_venue['slug'])
    )
    active_monitors[chat_id] = task

    await query.edit_message_text(
        f"✅ Monitoring '{selected_venue['name']}'...\n"
        f"I'll check every 45-70 seconds for up to 4 hours.\n"
        f"Use /cancel to stop monitoring."
    )

    # Clean up user data
    context.user_data.clear()

    return ConversationHandler.END


async def monitor_restaurant_task(app: Application, chat_id: int, venue_name: str, venue_slug: str) -> None:
    """Task that monitors a restaurant until it's online or 4 hours pass."""
    start_time = datetime.now()
    end_time = start_time + timedelta(hours=4)

    while datetime.now() < end_time:
        try:
            # Use search API to check venue status
            venues = await search_venues(venue_slug)

            # Find the matching venue by slug
            matching_venue = None
            for venue in venues:
                if venue['slug'] == venue_slug:
                    matching_venue = venue
                    break

            if not matching_venue:
                # Try searching by name as fallback
                venues = await search_venues(venue_name)
                for venue in venues:
                    if venue['slug'] == venue_slug or venue['name'].lower() == venue_name.lower():
                        matching_venue = venue
                        break

            if matching_venue:
                online: bool = matching_venue['online']

                if online:
                    await app.bot.send_message(
                        chat_id=chat_id,
                        text=f"🎉 {venue_name} is now ONLINE on Wolt! You can order now."
                    )
                    # Remove from active monitors
                    if chat_id in active_monitors:
                        del active_monitors[chat_id]
                    return

                # Still offline, continue monitoring
                print(f"[{datetime.now().strftime('%H:%M:%S')}] {venue_name} still offline for user {chat_id}")
            else:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] Could not find {venue_name} in search results for user {chat_id}")

        except Exception as e:
            print(f"Monitor error for {chat_id}: {e}")
            await app.bot.send_message(
                chat_id=chat_id,
                text=f"Error checking '{venue_name}': {e}\nMonitoring stopped."
            )
            if chat_id in active_monitors:
                del active_monitors[chat_id]
            return

        # Random interval between 45-70 seconds
        interval = random.randint(POLL_INTERVAL_MIN, POLL_INTERVAL_MAX)
        await asyncio.sleep(interval)

    # Timeout reached
    await app.bot.send_message(
        chat_id=chat_id,
        text=f"⏱️ Monitoring timeout (4 hours) reached for '{venue_name}'. Still offline."
    )
    if chat_id in active_monitors:
        del active_monitors[chat_id]


def main() -> None:
    load_users()
    app = Application.builder().token(BOT_TOKEN).build()

    # Command handlers
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stop", stop))

    # Conversation handler for restaurant search
    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("search", search)],
        states={
            WAITING_FOR_SEARCH_QUERY: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_search_query)],
            CHOOSING_FROM_RESULTS: [CallbackQueryHandler(handle_venue_selection, pattern="^venue_")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        per_message=False,
    )
    app.add_handler(conv_handler)

    print("Bot started!")
    print("Commands: /start, /stop, /search, /cancel")
    print("Use /search to monitor restaurants on-demand.")
    app.run_polling()


if __name__ == "__main__":
    main()
