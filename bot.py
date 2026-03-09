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
USER_LOCATIONS_FILE = Path("user_locations.txt")
POLL_INTERVAL_MIN = 45  # seconds
POLL_INTERVAL_MAX = 70  # seconds

# Conversation states
WAITING_FOR_SEARCH_QUERY = 1
CHOOSING_FROM_RESULTS = 2

# In-memory user set, locations, and active monitors
users: set[int] = set()
user_locations: dict[int, tuple[str, str]] = {}  # chat_id -> (lat, lon)
active_monitors: dict[int, asyncio.Task] = {}  # chat_id -> monitor task


def load_users() -> None:
    if USERS_FILE.exists():
        for line in USERS_FILE.read_text().splitlines():
            line = line.strip()
            if line:
                users.add(int(line))


def save_users() -> None:
    USERS_FILE.write_text("\n".join(str(uid) for uid in users) + "\n" if users else "")


def load_user_locations() -> None:
    """Load user locations from file."""
    if USER_LOCATIONS_FILE.exists():
        for line in USER_LOCATIONS_FILE.read_text().splitlines():
            line = line.strip()
            if line and ":" in line:
                parts = line.split(":")
                if len(parts) == 3:
                    chat_id, lat, lon = parts
                    user_locations[int(chat_id)] = (lat, lon)


def save_user_locations() -> None:
    """Save user locations to file."""
    lines = [f"{chat_id}:{lat}:{lon}" for chat_id, (lat, lon) in user_locations.items()]
    USER_LOCATIONS_FILE.write_text("\n".join(lines) + "\n" if lines else "")


async def search_venues(query: str, lat: str = WOLT_LAT, lon: str = WOLT_LON) -> list[dict]:
    """Search for venues on Wolt using free text query."""
    async with httpx.AsyncClient(timeout=10) as client:
        try:
            payload = {
                "q": query,
                "target": "venues",
                "lat": lat,
                "lon": lon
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


async def setlocation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ask user to share their location."""
    from telegram import KeyboardButton, ReplyKeyboardMarkup

    keyboard = [[KeyboardButton("📍 Share My Location", request_location=True)]]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

    await update.message.reply_text(
        "📍 Please share your location so I can find restaurants near you.\n"
        "Tap the button below to share your location:",
        reply_markup=reply_markup
    )


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle location message from user."""
    from telegram import ReplyKeyboardRemove

    chat_id = update.effective_chat.id
    location = update.message.location

    if location:
        lat = str(location.latitude)
        lon = str(location.longitude)

        user_locations[chat_id] = (lat, lon)
        save_user_locations()

        await update.message.reply_text(
            f"✅ Location saved!\n"
            f"📍 Latitude: {lat}\n"
            f"📍 Longitude: {lon}\n\n"
            f"You can now search for restaurants in your area using /search",
            reply_markup=ReplyKeyboardRemove()
        )


async def mylocation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show user's current saved location."""
    chat_id = update.effective_chat.id

    if chat_id in user_locations:
        lat, lon = user_locations[chat_id]
        await update.message.reply_text(
            f"📍 Your current location:\n"
            f"Latitude: {lat}\n"
            f"Longitude: {lon}\n\n"
            f"Use /setlocation to update your location."
        )
    else:
        await update.message.reply_text(
            f"📍 You haven't set a location yet.\n"
            f"Using default location: Tel Aviv, Israel\n\n"
            f"Use /setlocation to set your location."
        )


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
    chat_id = update.effective_chat.id
    query = update.message.text.strip()

    # Get user's location or use default
    lat, lon = user_locations.get(chat_id, (WOLT_LAT, WOLT_LON))

    # Show searching message
    searching_msg = await update.message.reply_text(f"🔍 Searching for '{query}'...")

    # Search for venues with user's location
    venues = await search_venues(query, lat, lon)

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

    # Store venues and location in context for later use
    context.user_data['venues'] = venues
    context.user_data['location'] = (lat, lon)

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
    location = context.user_data.get('location', (WOLT_LAT, WOLT_LON))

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
    lat, lon = location
    task = asyncio.create_task(
        monitor_restaurant_task(context.application, chat_id, selected_venue['name'], selected_venue['slug'], lat, lon)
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


async def monitor_restaurant_task(app: Application, chat_id: int, venue_name: str, venue_slug: str, lat: str, lon: str) -> None:
    """Task that monitors a restaurant until it's online or 4 hours pass."""
    start_time = datetime.now()
    end_time = start_time + timedelta(hours=4)

    while datetime.now() < end_time:
        try:
            # Use search API to check venue status with user's location
            venues = await search_venues(venue_slug, lat, lon)

            # Find the matching venue by slug
            matching_venue = None
            for venue in venues:
                if venue['slug'] == venue_slug:
                    matching_venue = venue
                    break

            if not matching_venue:
                # Try searching by name as fallback
                venues = await search_venues(venue_name, lat, lon)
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
    load_user_locations()
    app = Application.builder().token(BOT_TOKEN).build()

    # Command handlers
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("setlocation", setlocation))
    app.add_handler(CommandHandler("mylocation", mylocation))

    # Location message handler
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))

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
    print("Commands:")
    print("  /start - Register for notifications")
    print("  /stop - Unregister from notifications")
    print("  /setlocation - Set your location")
    print("  /mylocation - View your current location")
    print("  /search - Search and monitor restaurants")
    print("  /cancel - Cancel current monitoring")
    app.run_polling()


if __name__ == "__main__":
    main()
